"""#9244: the process-home worker must not resolve another profile's credentials.

The Agent's ``get_secret`` falls back to ``os.environ`` when a bound scope is
not routed.  A overlapping worker's visible mirror claim must therefore not
make a foreign credential readable to the process-home profile.  This suite
uses the installed Agent's real ``agent.secret_scope`` and WebUI's real
``_save_streaming_checkpoint`` caller; it skips when that Agent is unavailable.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

secret_scope = pytest.importorskip("agent.secret_scope")
hermes_constants = pytest.importorskip("hermes_constants")

from api import profiles  # noqa: E402


ALPHA = "alpha"
BETA = "beta"
SECRET_A = "secret-A"
SECRET_B = "secret-B"
STANDARD_A = "standard-A"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _setup_server(monkeypatch, tmp_path) -> tuple[Path, Path, Path]:
    base = tmp_path / ".hermes"
    alpha = base / "profiles" / ALPHA
    beta = base / "profiles" / BETA
    _write(
        alpha / ".env",
        f"ALPHA_CUSTOM_KEY={SECRET_A}\nOPENAI_API_KEY={STANDARD_A}\n",
    )
    _write(
        alpha / "config.yaml",
        "model:\n  default: dummy-model\n"
        "custom_providers:\n"
        "  - name: alpha-provider\n"
        "    key_env: ALPHA_CUSTOM_KEY\n",
    )
    _write(beta / ".env", f"BETA_CUSTOM_KEY={SECRET_B}\n")
    _write(
        beta / "config.yaml",
        "model:\n  default: dummy-model\n"
        "custom_providers:\n"
        "  - name: beta-provider\n"
        "    key_env: BETA_CUSTOM_KEY\n",
    )
    _write(base / ".env", "")
    _write(base / "config.yaml", "model:\n  default: dummy-model\n")

    monkeypatch.setenv("HERMES_HOME", str(base))
    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    for name in ("ALPHA_CUSTOM_KEY", "OPENAI_API_KEY", "BETA_CUSTOM_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", base)
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", "")
    monkeypatch.setattr(profiles, "_is_isolated_profile_mode", lambda: False)
    monkeypatch.setattr(profiles, "_is_root_profile", lambda name: name in ("", "default"))
    monkeypatch.setattr(profiles, "_secret_scope_available", None)
    monkeypatch.setattr(profiles, "_hermes_home_override_available", None)
    from api import paths

    monkeypatch.setattr(paths, "STARTUP_ENV", {})
    return base, alpha, beta


@pytest.fixture
def isolated_process_state(monkeypatch):
    """Keep the suite from leaking process-env or mirror state into other tests."""
    baseline_env = dict(os.environ)
    with profiles._ENV_MIRROR_LOCK:
        saved = (
            dict(profiles._ENV_MIRROR_OWNERS),
            dict(profiles._ENV_MIRROR_BASELINE),
            dict(profiles._ENV_MIRROR_CLAIMS),
        )
        profiles._ENV_MIRROR_OWNERS.clear()
        profiles._ENV_MIRROR_BASELINE.clear()
        profiles._ENV_MIRROR_CLAIMS.clear()
    monkeypatch.setattr(profiles, "_PROCESS_PROFILE_HOME", None)
    monkeypatch.setattr(hermes_constants, "_PINNED_PROCESS_HERMES_HOME", None)
    monkeypatch.setattr(profiles, "_AGENT_LAUNCH_ENV_RESOLVER", None, raising=False)
    from tui_gateway import launch_profile_policy as _lpp

    monkeypatch.setattr(_lpp, "_launch_env", _lpp._launch_env)
    try:
        yield
    finally:
        with profiles._ENV_MIRROR_LOCK:
            profiles._ENV_MIRROR_OWNERS.clear()
            profiles._ENV_MIRROR_BASELINE.clear()
            profiles._ENV_MIRROR_CLAIMS.clear()
            profiles._ENV_MIRROR_OWNERS.update(saved[0])
            profiles._ENV_MIRROR_BASELINE.update(saved[1])
            profiles._ENV_MIRROR_CLAIMS.update(saved[2])
        os.environ.clear()
        os.environ.update(baseline_env)


@pytest.mark.parametrize("process_home", [BETA, ALPHA], ids=["home-beta", "home-alpha"])
@pytest.mark.parametrize("alpha_exits_first", [True, False], ids=["alpha-first", "beta-first"])
@pytest.mark.parametrize(
    "operator_standard",
    [None, "operator-B"],
    ids=["no-operator-standard", "operator-standard"],
)
def test_process_home_worker_cannot_read_a_live_foreign_mirror(
    monkeypatch,
    tmp_path,
    isolated_process_state,
    process_home,
    alpha_exits_first,
    operator_standard,
):
    from api import streaming

    base, alpha_home, beta_home = _setup_server(monkeypatch, tmp_path)
    if operator_standard is not None:
        from api import paths

        monkeypatch.setattr(paths, "STARTUP_ENV", {"OPENAI_API_KEY": operator_standard})
        monkeypatch.setenv("OPENAI_API_KEY", operator_standard)
    homes = {ALPHA: alpha_home, BETA: beta_home}
    profiles._pin_process_profile_home(homes[process_home])
    profiles._install_operator_env_as_agent_launch_env()

    baseline_env = dict(os.environ)
    baseline_registry = (
        dict(profiles._ENV_MIRROR_OWNERS),
        dict(profiles._ENV_MIRROR_BASELINE),
        dict(profiles._ENV_MIRROR_CLAIMS),
    )

    alpha_entered = threading.Event()
    beta_read = threading.Event()
    alpha_read = threading.Event()
    release_alpha = threading.Event()
    release_beta = threading.Event()
    alpha_exited = threading.Event()
    beta_exited = threading.Event()
    exit_log: list[str] = []
    exit_lock = threading.Lock()
    observed: dict[str, object] = {}
    errors: list[BaseException] = []

    def alpha_body() -> None:
        try:
            with profiles.profile_env_for_background_worker(
                ALPHA, "issue 9244 alpha", scope_skill_modules=False
            ):
                alpha_entered.set()
                if not beta_read.wait(30):
                    raise TimeoutError("beta never read")
                observed["alpha_custom"] = secret_scope.get_secret("ALPHA_CUSTOM_KEY")
                observed["alpha_standard"] = secret_scope.get_secret("OPENAI_API_KEY")
                alpha_read.set()
                release_alpha.wait(30)
        except BaseException as exc:
            errors.append(exc)
            alpha_read.set()
        finally:
            with exit_lock:
                exit_log.append(ALPHA)
            alpha_exited.set()

    class BetaSession:
        profile = BETA

        def save(self, skip_index: bool = False) -> None:
            assert skip_index is True
            observed["beta_alpha_custom"] = secret_scope.get_secret("ALPHA_CUSTOM_KEY")
            observed["beta_alpha_standard"] = secret_scope.get_secret("OPENAI_API_KEY")
            observed["beta_own"] = secret_scope.get_secret("BETA_CUSTOM_KEY")
            observed["beta_home"] = secret_scope.get_secret("HERMES_HOME")
            beta_read.set()
            # Keep the real checkpoint scope live until the driver releases
            # beta; otherwise _save_streaming_checkpoint would close it before
            # the test could observe beta-first scope exit.
            release_beta.wait(30)

    def beta_body() -> None:
        try:
            if not alpha_entered.wait(30):
                raise TimeoutError("alpha never entered")
            streaming._save_streaming_checkpoint(BetaSession())
        except BaseException as exc:
            errors.append(exc)
            beta_read.set()
        finally:
            with exit_lock:
                exit_log.append(BETA)
            beta_exited.set()

    alpha_thread = threading.Thread(target=alpha_body, daemon=True)
    beta_thread = threading.Thread(target=beta_body, daemon=True)
    alpha_thread.start()
    beta_thread.start()

    assert beta_read.wait(30), "beta never reached its real checkpoint save"
    assert alpha_read.wait(30), "alpha never completed its native reads"

    if alpha_exits_first:
        release_alpha.set()
        assert alpha_exited.wait(30), "alpha never exited"
        release_beta.set()
        assert beta_exited.wait(30), "beta never exited"
        expected_order = [ALPHA, BETA]
    else:
        release_beta.set()
        assert beta_exited.wait(30), "beta never exited"
        release_alpha.set()
        assert alpha_exited.wait(30), "alpha never exited"
        expected_order = [BETA, ALPHA]

    alpha_thread.join(10)
    beta_thread.join(10)
    assert not alpha_thread.is_alive(), "alpha thread did not terminate"
    assert not beta_thread.is_alive(), "beta thread did not terminate"
    assert not errors, errors
    assert exit_log == expected_order

    assert observed["beta_alpha_custom"] is None, (
        f"process-home {process_home} resolved alpha's custom credential through "
        f"the live mirror: {observed['beta_alpha_custom']!r}"
    )
    expected_beta_standard = operator_standard if process_home == BETA else None
    assert observed["beta_alpha_standard"] == expected_beta_standard, (
        f"process-home {process_home} resolved alpha's standard provider credential "
        f"instead of its own trusted launch value: {observed['beta_alpha_standard']!r}"
    )
    assert observed["beta_own"] == SECRET_B
    assert observed["beta_home"] == str(beta_home)
    assert observed["alpha_custom"] == SECRET_A
    assert observed["alpha_standard"] == STANDARD_A

    final_registry = (
        dict(profiles._ENV_MIRROR_OWNERS),
        dict(profiles._ENV_MIRROR_BASELINE),
        dict(profiles._ENV_MIRROR_CLAIMS),
    )
    assert final_registry == baseline_registry
    assert dict(os.environ) == baseline_env
    assert os.environ.get("HERMES_HOME") == str(base)


def test_process_home_worker_does_not_adopt_untracked_chat_values(
    monkeypatch,
    tmp_path,
    isolated_process_state,
):
    """A chat's direct os.environ write is not a process-home ownership proof."""
    from api import streaming

    base, _alpha_home, beta_home = _setup_server(monkeypatch, tmp_path)
    profiles._pin_process_profile_home(beta_home)
    profiles._install_operator_env_as_agent_launch_env()
    # Simulate a streaming chat for alpha writing directly to os.environ before
    # any mirror claim exists. The process-home beta worker must not copy these
    # untracked values into its own installed secret scope.
    monkeypatch.setenv("ALPHA_CUSTOM_KEY", SECRET_A)
    monkeypatch.setenv("OPENAI_API_KEY", STANDARD_A)
    baseline_env = dict(os.environ)
    observed: dict[str, object] = {}

    class BetaSession:
        profile = BETA

        def save(self, skip_index: bool = False) -> None:
            assert skip_index is True
            scope = secret_scope.current_secret_scope() or {}
            assert "ALPHA_CUSTOM_KEY" not in scope
            assert "OPENAI_API_KEY" not in scope
            observed["alpha_custom"] = secret_scope.get_secret("ALPHA_CUSTOM_KEY")
            observed["alpha_standard"] = secret_scope.get_secret("OPENAI_API_KEY")
            observed["beta_own"] = secret_scope.get_secret("BETA_CUSTOM_KEY")

    streaming._save_streaming_checkpoint(BetaSession())
    assert observed["alpha_custom"] is None
    assert observed["alpha_standard"] is None
    assert observed["beta_own"] == SECRET_B
    assert not profiles._ENV_MIRROR_OWNERS
    assert not profiles._ENV_MIRROR_BASELINE
    assert not profiles._ENV_MIRROR_CLAIMS
    assert dict(os.environ) == baseline_env
    assert os.environ.get("HERMES_HOME") == str(base)


def test_process_home_worker_does_not_resurrect_a_deleted_root_launch_key(
    monkeypatch,
    tmp_path,
    isolated_process_state,
):
    """The launch policy follows root .env deletions made by Settings."""
    from api import paths
    from api import streaming

    base, _alpha_home, beta_home = _setup_server(monkeypatch, tmp_path)
    _write(base / ".env", "OPENAI_API_KEY=root-old\n")
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(base))
    monkeypatch.setattr(paths, "STARTUP_ENV", {"OPENAI_API_KEY": "root-old"})
    monkeypatch.setenv("OPENAI_API_KEY", "root-old")
    profiles._pin_process_profile_home(beta_home)
    profiles._install_operator_env_as_agent_launch_env()

    # Settings removes the key from the root file and the live process env.
    _write(base / ".env", "")
    monkeypatch.delenv("OPENAI_API_KEY")
    baseline_env = dict(os.environ)
    observed: dict[str, object] = {}

    class BetaSession:
        profile = BETA

        def save(self, skip_index: bool = False) -> None:
            assert skip_index is True
            scope = secret_scope.current_secret_scope() or {}
            assert "OPENAI_API_KEY" not in scope
            observed["deleted_root_key"] = secret_scope.get_secret("OPENAI_API_KEY")
            observed["beta_own"] = secret_scope.get_secret("BETA_CUSTOM_KEY")

    streaming._save_streaming_checkpoint(BetaSession())
    assert observed["deleted_root_key"] is None
    assert observed["beta_own"] == SECRET_B
    assert not profiles._ENV_MIRROR_OWNERS
    assert not profiles._ENV_MIRROR_BASELINE
    assert not profiles._ENV_MIRROR_CLAIMS
    assert dict(os.environ) == baseline_env
    assert os.environ.get("HERMES_HOME") == str(base)


def test_process_home_overlay_survives_agent_without_launch_hook(
    monkeypatch,
    tmp_path,
    isolated_process_state,
):
    """Older Agents still get trusted operator keys through WebUI's resolver."""
    from api import paths
    from api import streaming
    from tui_gateway import launch_profile_policy as _lpp

    base, _alpha_home, beta_home = _setup_server(monkeypatch, tmp_path)
    monkeypatch.setattr(paths, "STARTUP_ENV", {"OPENAI_API_KEY": "operator-A"})
    monkeypatch.setenv("OPENAI_API_KEY", "operator-A")
    profiles._pin_process_profile_home(beta_home)
    monkeypatch.delattr(_lpp, "_launch_env", raising=False)
    profiles._install_operator_env_as_agent_launch_env()
    baseline_env = dict(os.environ)
    observed: dict[str, object] = {}

    class BetaSession:
        profile = BETA

        def save(self, skip_index: bool = False) -> None:
            assert skip_index is True
            scope = secret_scope.current_secret_scope() or {}
            assert scope.get("OPENAI_API_KEY") == "operator-A"
            observed["operator_key"] = secret_scope.get_secret("OPENAI_API_KEY")
            observed["beta_own"] = secret_scope.get_secret("BETA_CUSTOM_KEY")

    streaming._save_streaming_checkpoint(BetaSession())
    assert observed["operator_key"] == "operator-A"
    assert observed["beta_own"] == SECRET_B
    assert not profiles._ENV_MIRROR_OWNERS
    assert not profiles._ENV_MIRROR_BASELINE
    assert not profiles._ENV_MIRROR_CLAIMS
    assert dict(os.environ) == baseline_env
    assert os.environ.get("HERMES_HOME") == str(base)
