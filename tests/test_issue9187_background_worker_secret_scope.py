"""#9187: a background worker's body must not resolve another profile's credential.

``profile_env_for_background_worker`` mirrors the session profile's env into
``os.environ`` for the worker body (agent readers still call ``os.getenv()``)
and scrubs the credential names it knows out of that mirror through
``_apply_profile_env_to_process``. The scrub set was the CURRENT profile's
``secret_env_names``: the provider-registry names, the agent-registry names and
the credential env names that profile's own ``config.yaml`` declares. A name only
ANOTHER profile's ``config.yaml`` declares — a custom provider's ``key_env`` —
is in neither set, so a concurrent worker's mirror left it in ``os.environ`` and
this profile's credential reads resolved it as its own (#9187: work for one
profile authorised with another profile's key).

WebUI runs the Agent with multiplexing off, so ``agent.secret_scope.get_secret``
falls through to ``os.environ`` on a scope miss; the scrub therefore has to cover
the credential env names every profile on the server declares, not only the body
profile's. The secret SCOPE itself stays per-profile — built from the profile's
own runtime env, as #9188 established — and the two scope paths
(``profile_env_for_background_worker`` and
``profile_env_for_active_request_readonly``) must keep installing the same
mapping for the same profile.

Agent-free: ``agent.secret_scope`` is a stand-in that records what each path
installs (the ``tests/test_issue9084_secret_scope_profile_stamp.py`` pattern);
``DUMMY``-free synthetic homes under ``tmp_path`` only.
"""

from __future__ import annotations

import contextlib
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from api import profiles


ALPHA = "alpha"
BETA = "beta"
SECRET_A = "secret-A"
SECRET_B = "secret-B"
OPERATOR_TOKEN = "operator-token-value"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _setup_server(monkeypatch, tmp_path) -> Path:
    """A synthetic server home: root + ``alpha`` + ``beta``, each with its own credentials.

    ``alpha`` declares a custom provider whose credential env name (``ALPHA_CUSTOM_KEY``)
    only ITS ``config.yaml`` mentions; ``beta`` declares ``BETA_CUSTOM_KEY`` the same way.
    """
    base = tmp_path / ".hermes"
    alpha = base / "profiles" / ALPHA
    beta = base / "profiles" / BETA
    _write(alpha / ".env", f"ALPHA_CUSTOM_KEY={SECRET_A}\nALPHA_OWN_KEY=alpha-own\n")
    _write(
        alpha / "config.yaml",
        "model:\n  default: dummy-model\n"
        "custom_providers:\n"
        "  - name: alpha-provider\n"
        "    key_env: ALPHA_CUSTOM_KEY\n",
    )
    _write(beta / ".env", f"BETA_CUSTOM_KEY={SECRET_B}\nBETA_OWN_KEY=beta-own\n")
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
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", base)
    monkeypatch.setattr(profiles, "_is_isolated_profile_mode", lambda: False)
    monkeypatch.setattr(profiles, "_is_root_profile", lambda name: name in ("", "default"))
    monkeypatch.setattr(profiles, "_secret_scope_available", None)
    monkeypatch.setattr(profiles, "_hermes_home_override_available", None)
    # operator_env() reads the launch snapshot and the launch-home .env recorded at
    # import; pin both so the test never depends on the host interpreter's env.
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", "")
    from api import paths as _paths

    monkeypatch.setattr(_paths, "STARTUP_ENV", {"OPERATOR_TOKEN": OPERATOR_TOKEN})
    return base


def _install_fake_secret_scope(monkeypatch, calls) -> None:
    """Model the Agent's ``agent.secret_scope`` with a recording setter (agent-free)."""
    agent_pkg: Any = types.ModuleType("agent")
    agent_pkg.__path__ = []
    module: Any = types.ModuleType("agent.secret_scope")

    def set_secret_scope(secrets, *, profile_home=None):
        calls.append((dict(secrets), profile_home))
        return "scope-token"

    module.set_secret_scope = set_secret_scope
    module.reset_secret_scope = lambda token: calls.append(("reset", token))
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", module)


@contextlib.contextmanager
def _enter_background_worker(profile: str):
    with profiles.profile_env_for_background_worker(
        profile, "issue 9187", scope_skill_modules=False
    ):
        yield


@contextlib.contextmanager
def _enter_active_request_readonly(profile: str):
    profiles.set_request_profile(profile)
    try:
        with profiles.profile_env_for_active_request_readonly("issue 9187"):
            yield
    finally:
        profiles.clear_request_profile()


ENTER = {
    "background_worker": _enter_background_worker,
    "active_request_readonly": _enter_active_request_readonly,
}


# 1 ── the worker body must not resolve another profile's declared credential ──


def test_worker_body_drops_another_profiles_declared_credential(monkeypatch, tmp_path):
    """A name only alpha's config.yaml declares must not stay readable in beta's worker body."""
    _setup_server(monkeypatch, tmp_path)
    # alpha's worker (or a Settings save) mirrored its .env into the process env.
    monkeypatch.setenv("ALPHA_CUSTOM_KEY", SECRET_A)
    monkeypatch.setenv("ALPHA_OWN_KEY", "alpha-own")

    import os

    with _enter_background_worker(BETA):
        assert os.environ.get("ALPHA_CUSTOM_KEY") is None, (
            "beta's background-worker body can still read alpha's credential from the "
            f"process env: {os.environ.get('ALPHA_CUSTOM_KEY')!r}"
        )


def test_worker_body_drops_the_root_profiles_declared_credential(monkeypatch, tmp_path):
    """The same scrub covers the root profile's declared credential names."""
    base = _setup_server(monkeypatch, tmp_path)
    _write(
        base / "config.yaml",
        "model:\n  default: dummy-model\n"
        "custom_providers:\n"
        "  - name: root-provider\n"
        "    key_env: ROOT_CUSTOM_KEY\n",
    )
    _write(base / ".env", "ROOT_CUSTOM_KEY=root-secret\n")
    monkeypatch.setenv("ROOT_CUSTOM_KEY", "root-secret")

    import os

    with _enter_background_worker(BETA):
        assert os.environ.get("ROOT_CUSTOM_KEY") is None


def test_worker_body_keeps_the_profiles_own_credentials(monkeypatch, tmp_path):
    """The scrub must not strip the body profile's own declared credential."""
    _setup_server(monkeypatch, tmp_path)

    import os

    with _enter_background_worker(BETA):
        assert os.environ.get("BETA_CUSTOM_KEY") == SECRET_B
        assert os.environ.get("BETA_OWN_KEY") == "beta-own"


def test_worker_body_keeps_operator_env_values(monkeypatch, tmp_path):
    """A deployment value no profile declares is not a credential and survives the mirror."""
    _setup_server(monkeypatch, tmp_path)
    monkeypatch.setenv("OPERATOR_TOKEN", OPERATOR_TOKEN)

    import os

    with _enter_background_worker(BETA):
        assert os.environ.get("OPERATOR_TOKEN") == OPERATOR_TOKEN


def test_worker_exit_restores_the_other_profiles_value(monkeypatch, tmp_path):
    """The wider scrub is a body-scoped blindfold: the value returns on exit."""
    _setup_server(monkeypatch, tmp_path)
    monkeypatch.setenv("ALPHA_CUSTOM_KEY", SECRET_A)

    import os

    with _enter_background_worker(BETA):
        assert os.environ.get("ALPHA_CUSTOM_KEY") is None
    assert os.environ.get("ALPHA_CUSTOM_KEY") == SECRET_A


# 2 ── the secret scope itself stays the body profile's own, on both paths ──────


@pytest.mark.parametrize("which", ["background_worker", "active_request_readonly"])
def test_secret_scope_holds_only_the_profiles_own_values(monkeypatch, tmp_path, which):
    _setup_server(monkeypatch, tmp_path)
    # Both another profile's credential and an operator value sit in the process env.
    monkeypatch.setenv("ALPHA_CUSTOM_KEY", SECRET_A)
    monkeypatch.setenv("OPERATOR_TOKEN", OPERATOR_TOKEN)
    calls: list = []
    _install_fake_secret_scope(monkeypatch, calls)

    with ENTER[which](BETA):
        assert len(calls) == 1, f"{which} installed no secret scope"
        secrets, stamped = calls[0]
        assert SECRET_A not in secrets.values(), (
            f"{which} put alpha's credential in beta's secret scope: {secrets}"
        )
        assert secrets.get("BETA_CUSTOM_KEY") == SECRET_B
        assert secrets.get("HERMES_HOME") == stamped
        assert Path(stamped).name == BETA


def test_both_scope_paths_install_the_same_secret_scope(monkeypatch, tmp_path):
    """The background-worker path and the streaming path must agree for one profile."""
    _setup_server(monkeypatch, tmp_path)
    monkeypatch.setenv("ALPHA_CUSTOM_KEY", SECRET_A)
    installed = {}
    for which in ("background_worker", "active_request_readonly"):
        calls: list = []
        _install_fake_secret_scope(monkeypatch, calls)
        with ENTER[which](BETA):
            installed[which] = calls[0][0]
    assert installed["background_worker"] == installed["active_request_readonly"], (
        "the two scope paths disagree for the same profile: "
        f"{installed['background_worker']} vs {installed['active_request_readonly']}"
    )


# 3 ── overlapping worker lifetimes must not blindfold the live owner ───────────


def _observe_overlap(monkeypatch, tmp_path, *, alpha_exits_first: bool) -> dict:
    """Run alpha's worker and beta's checkpoint scope concurrently on real threads.

    Alpha reads its own custom key *after* beta is inside its body, which is the
    window the wider scrub used to black out. The caller releases the exit order
    under test; both workers then report the process env they left behind.

    #9244: the exit order under test is enforced by OBSERVING it, not by the
    order the release signals were sent in. Each worker raises its ``*_exited``
    event only after it has left its scope, and the first worker is not
    released until the second one has actually left — so the case proves which
    worker exited first instead of assuming it.

    The setup also snapshots the WHOLE process env before either worker enters.
    #9244 asks for the "true baseline, nothing more and nothing less": the
    single-key assertions below would miss a stray restore of a name no case
    names, so the caller can compare the complete mapping afterwards.
    """
    _setup_server(monkeypatch, tmp_path)
    calls: list = []
    _install_fake_secret_scope(monkeypatch, calls)

    import os
    import threading

    # An operator value no profile declares as a credential: the scrub must
    # only remove names a profile config declares, so this value has to stay
    # readable for the whole overlap. Set before the baseline so the complete
    # restore check below also covers it.
    monkeypatch.setenv("OPERATOR_TOKEN", OPERATOR_TOKEN)

    # The complete process env before any scope claims a name. Restoring the
    # "true baseline" means every key here keeps its value and no other key
    # appears (or disappears).
    baseline = dict(os.environ)

    observed: dict = {}
    alpha_entered = threading.Event()
    beta_entered = threading.Event()
    alpha_exited = threading.Event()
    beta_exited = threading.Event()
    release_alpha = threading.Event()
    release_beta = threading.Event()
    # The OBSERVED exit order: each worker appends its name once it has really
    # left its scope. Appending under the lock keeps the order unambiguous.
    exit_log: list[str] = []
    exit_log_lock = threading.Lock()

    def alpha_body() -> None:
        try:
            with _enter_background_worker(ALPHA):
                alpha_entered.set()
                # Only meaningful once beta's context is live.
                beta_entered.wait(60)
                observed["alpha_read"] = os.environ.get("ALPHA_CUSTOM_KEY")
                release_alpha.wait(60)
            # Raised only after the scope is really gone.
            with exit_log_lock:
                exit_log.append(ALPHA)
            alpha_exited.set()
        except BaseException as exc:  # pragma: no cover - surfaced below
            observed["alpha_error"] = exc
            alpha_entered.set()
            with exit_log_lock:
                exit_log.append(ALPHA)
            alpha_exited.set()

    def beta_body() -> None:
        try:
            alpha_entered.wait(60)
            with _enter_background_worker(BETA):
                beta_entered.set()
                release_beta.wait(60)
            with exit_log_lock:
                exit_log.append(BETA)
            beta_exited.set()
        except BaseException as exc:  # pragma: no cover - surfaced below
            observed["beta_error"] = exc
            beta_entered.set()
            with exit_log_lock:
                exit_log.append(BETA)
            beta_exited.set()

    workers = [
        threading.Thread(target=alpha_body, daemon=True),
        threading.Thread(target=beta_body, daemon=True),
    ]
    for worker in workers:
        worker.start()
    assert beta_entered.wait(120), "beta never entered its worker scope"

    # Drive the exit order under test only after alpha has read inside beta's body.
    deadline = 20.0
    for _ in range(int(deadline / 0.01)):
        if "alpha_read" in observed or "alpha_error" in observed:
            break
        threading.Event().wait(0.01)

    # Release ONE worker, wait until it has really left its scope, and only
    # then release the other one — so the exit order is the order that was
    # observed, not the order the signals were sent in.
    first, second = (
        (release_alpha, release_beta) if alpha_exits_first else (release_beta, release_alpha)
    )
    first_exited, second_exited = (
        (alpha_exited, beta_exited) if alpha_exits_first else (beta_exited, alpha_exited)
    )
    still_running = BETA if alpha_exits_first else ALPHA

    first.set()
    assert first_exited.wait(60), "the first worker never left its scope"
    observed["second_still_live"] = still_running
    observed["second_live_read"] = os.environ.get(f"{still_running.upper()}_CUSTOM_KEY")
    # The operator value must survive even while only ONE worker remains live
    # (it is not a declared credential name for any profile).
    observed["operator_while_second_live"] = os.environ.get("OPERATOR_TOKEN")

    second.set()
    assert second_exited.wait(60), "the second worker never left its scope"

    for worker in workers:
        worker.join(10)
        assert not worker.is_alive(), "a worker thread did not terminate"

    assert "alpha_error" not in observed, observed.get("alpha_error")
    assert "beta_error" not in observed, observed.get("beta_error")
    observed["final"] = os.environ.get("ALPHA_CUSTOM_KEY")
    observed["baseline_env"] = baseline
    observed["final_env"] = dict(os.environ)
    observed["alpha_exited"] = alpha_exited.is_set()
    observed["beta_exited"] = beta_exited.is_set()
    observed["exit_order"] = list(exit_log)
    # Each scope installed its own secret mapping (context-local). Record the
    # mappings so the isolation assertions can prove the overlap never made one
    # profile's declared key visible inside the other worker's scope.
    observed["secret_scope_calls"] = list(calls)
    return observed


@pytest.mark.parametrize("alpha_exits_first", [True, False], ids=["alpha-first", "beta-first"])
def test_overlapping_workers_keep_the_live_owner_readable(
    monkeypatch, tmp_path, alpha_exits_first
):
    """Alpha still reads its own credential while beta's checkpoint scope is live."""
    observed = _observe_overlap(monkeypatch, tmp_path, alpha_exits_first=alpha_exits_first)
    assert observed["alpha_read"] == SECRET_A, (
        "beta's checkpoint scope removed alpha's credential from the process env "
        f"while alpha was still inside its body (exit order: "
        f"{'alpha-first' if alpha_exits_first else 'beta-first'}): "
        f"{observed['alpha_read']!r}"
    )


@pytest.mark.parametrize("alpha_exits_first", [True, False], ids=["alpha-first", "beta-first"])
def test_overlapping_workers_restore_the_true_baseline(
    monkeypatch, tmp_path, alpha_exits_first
):
    """Neither exit order may leave a finished worker's credential behind."""
    observed = _observe_overlap(monkeypatch, tmp_path, alpha_exits_first=alpha_exits_first)
    assert observed["final"] is None, (
        "a finished worker's credential survived both scopes (exit order: "
        f"{'alpha-first' if alpha_exits_first else 'beta-first'}): {observed['final']!r}"
    )


@pytest.mark.parametrize("alpha_exits_first", [True, False], ids=["alpha-first", "beta-first"])
def test_overlapping_workers_restore_the_complete_baseline(
    monkeypatch, tmp_path, alpha_exits_first
):
    """The WHOLE process env comes back — nothing more and nothing less.

    #9244's wording is "restore the true baseline in both exit orders". The
    single-key assertions above only prove that one named credential is gone;
    they cannot see a stray restore of a name no case mentions, or a key the
    workers put back with the wrong value. This case compares the complete
    mapping captured before either worker entered with the mapping after both
    have left, so a name that is missing, extra or changed is reported by name.
    """
    observed = _observe_overlap(monkeypatch, tmp_path, alpha_exits_first=alpha_exits_first)
    baseline = observed["baseline_env"]
    final = observed["final_env"]
    order = "alpha-first" if alpha_exits_first else "beta-first"

    missing = sorted(set(baseline) - set(final))
    extra = sorted(set(final) - set(baseline))
    changed = {
        name: (baseline[name], final[name])
        for name in sorted(set(baseline) & set(final))
        if baseline[name] != final[name]
    }

    assert not missing, (
        f"[{order}] the completed overlap dropped process-env keys it found: {missing}"
    )
    assert not extra, (
        f"[{order}] the completed overlap left process-env keys that were not "
        f"there before: {extra}"
    )
    assert not changed, (
        f"[{order}] the completed overlap restored wrong values: {changed}"
    )


@pytest.mark.parametrize("alpha_exits_first", [True, False], ids=["alpha-first", "beta-first"])
def test_overlapping_workers_keep_undeclared_operator_values_readable(
    monkeypatch, tmp_path, alpha_exits_first
):
    """A value no profile declares is not a credential and survives the overlap.

    The scrub is fail-closed over *declared* credential names only. Adding a
    foreign profile's key to the scrub set must not turn an operator value
    (``OPERATOR_TOKEN``, which no ``config.yaml`` here declares) into collateral
    damage while one worker is still live.
    """
    observed = _observe_overlap(monkeypatch, tmp_path, alpha_exits_first=alpha_exits_first)
    assert observed["operator_while_second_live"] == OPERATOR_TOKEN, (
        "an undeclared operator value was scrubbed while one worker was still "
        f"live: {observed['operator_while_second_live']!r}"
    )


@pytest.mark.parametrize("alpha_exits_first", [True, False], ids=["alpha-first", "beta-first"])
def test_overlapping_workers_keep_the_secret_scopes_isolated(
    monkeypatch, tmp_path, alpha_exits_first
):
    """The context-local secret scope stays per-profile even under overlap.

    ``agent.secret_scope`` is a contextvar mapping installed per worker; the
    whole isolation guarantee for credential RESOLUTION lives there, not in the
    shared ``os.environ`` (which is process-wide and deliberately readable by
    every live worker, per the documented compatibility contract). This case
    proves the overlap did not leak one profile's declared key into the other
    worker's installed mapping: alpha's scope holds alpha's values only, and
    beta's scope holds beta's values only.
    """
    observed = _observe_overlap(monkeypatch, tmp_path, alpha_exits_first=alpha_exits_first)
    scopes = {
        profile: mapping
        for (mapping, _stamp) in observed["secret_scope_calls"]
        if isinstance(mapping, dict)
        for profile in (str(Path(mapping.get("HERMES_HOME", "")).name),)
        if profile in (ALPHA, BETA)
    }
    assert set(scopes) == {ALPHA, BETA}, (
        "the overlap did not install one secret scope per worker: "
        f"{list(scopes)}"
    )
    assert scopes[ALPHA].get("ALPHA_CUSTOM_KEY") == SECRET_A
    assert "BETA_CUSTOM_KEY" not in scopes[ALPHA], (
        "alpha's secret scope resolved beta's declared credential: "
        f"{scopes[ALPHA]}"
    )
    assert scopes[BETA].get("BETA_CUSTOM_KEY") == SECRET_B
    assert "ALPHA_CUSTOM_KEY" not in scopes[BETA], (
        "beta's secret scope resolved alpha's declared credential: "
        f"{scopes[BETA]}"
    )


# ── #9244: the exit order under test must be OBSERVED, not assumed ──────────


@pytest.mark.parametrize("alpha_exits_first", [True, False], ids=["alpha-first", "beta-first"])
def test_overlapping_workers_exit_in_the_observed_order(
    monkeypatch, tmp_path, alpha_exits_first
):
    """The workers must really leave their scopes in the order under test.

    The release signals used to be sent back-to-back, so either worker could
    finish first in BOTH parameter cases — the cases could not tell an
    order-sensitive bug from an order-insensitive one. Each worker now reports
    the moment it has left its scope, and the case asserts the observed order.
    """
    observed = _observe_overlap(monkeypatch, tmp_path, alpha_exits_first=alpha_exits_first)
    expected_order = [ALPHA, BETA] if alpha_exits_first else [BETA, ALPHA]
    assert observed["exit_order"] == expected_order, (
        "the workers did not leave their scopes in the order under test "
        f"(expected {expected_order}, observed {observed['exit_order']})"
    )
    assert observed["alpha_exited"], "alpha never reported that it left its scope"
    assert observed["beta_exited"], "beta never reported that it left its scope"


@pytest.mark.parametrize("alpha_exits_first", [True, False], ids=["alpha-first", "beta-first"])
def test_the_still_running_worker_keeps_its_own_credential(
    monkeypatch, tmp_path, alpha_exits_first
):
    """While the second worker is still live, it keeps reading its own key."""
    observed = _observe_overlap(monkeypatch, tmp_path, alpha_exits_first=alpha_exits_first)
    still_running = observed["second_still_live"]
    expected = SECRET_A if still_running == ALPHA else SECRET_B
    assert observed["second_live_read"] == expected, (
        f"the still-running worker ({still_running}) lost its own credential "
        f"after the other worker exited: {observed['second_live_read']!r}"
    )
