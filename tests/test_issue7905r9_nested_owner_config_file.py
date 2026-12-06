"""#7905 round 9 — a selected config file in a SUBDIRECTORY of the named owner.

Review 2026-12-06T00:50:55Z (owner-environment, still open):

``_profile_home_config_source(..., isolate_config_override=True)`` accepts any
configuration path inside the named profile's directory tree, but
``_is_ambient_config_named_owner()`` (``api/config.py:1001``) accepts only a
direct-parent equality. With ``work`` process-active and ``HERMES_CONFIG_PATH``
selecting ``configs/selected.yaml`` inside ``work``'s home, the real isolated
selector still aliases that file to ``_AMBIENT_CONFIG``, and the direct-parent
check is then false, so ``get_config_for_profile_home(..., own_environment=True)``
returns ``get_config()`` and expands the file's ``${VAR}`` under the LIVE env.
The Gateway model field comes back ``omni:latest`` instead of ``latest``.

Every gateway case runs the real resolvers and loaders on a NEW worker thread
with no request profile context. The controls are paired — they must pass with
and without the repair — so a green control never stands in for the assertion
being measured: direct-directory selected file, literal identity, a live-env
value the owner never binds, root exclusion, in-memory override and named-profile
isolation.
"""
from __future__ import annotations

import threading

import api.config as config
import api.profiles as profiles

GENERIC_ROOT = (
    "model:\n"
    "  provider: deepseek\n"
    "  default: deepseek-chat\n"
    "providers:\n"
    "  custom:\n"
    "    base_url: https://generic.example/v1\n"
    "  deepseek:\n"
    "    base_url: https://api.deepseek.com/v1\n"
)
GENERIC_ONLY = "providers:\n  custom:\n    base_url: https://generic.example/v1\n"
OMNI_LITERAL = (
    "providers:\n"
    "  custom:omni:\n"
    "    base_url: https://omni.example/v1\n"
    "    models: [latest]\n"
)
# The identity travels through the profile's OWN .env: the file on disk keeps
# the ``${VAR}`` reference, exactly as the Agent's launcher writes it.
OMNI_FROM_ENV = (
    "custom_providers:\n"
    "  - name: ${OMNI_SLUG}\n"
    "    base_url: https://omni.example/v1\n"
    "    models: [latest]\n"
)


def _homes(tmp_path, monkeypatch, active="default"):
    """Disposable root home; ``work``/``other`` are named profiles under it."""
    root = tmp_path / "root"
    work = root / "profiles" / "work"
    work.mkdir(parents=True)
    (root / "config.yaml").write_text(GENERIC_ROOT, encoding="utf-8")
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root)
    monkeypatch.setattr(profiles, "_active_profile", active)
    monkeypatch.setattr(profiles._tls, "profile", None, raising=False)
    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    return root, work


def _in_worker(fn):
    """Run *fn* on a fresh thread with no profile context; return its value."""
    box = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the test thread
            box["error"] = exc

    thread = threading.Thread(target=run, name="7905-round9-worker")
    thread.start()
    thread.join(60)
    assert not thread.is_alive(), "worker thread did not finish"
    if "error" in box:
        raise box["error"]
    return box["value"]


def _gateway_field(model, provider, profile):
    from api.gateway_chat import _gateway_model_field

    return _gateway_model_field(model, session_provider=provider, profile=profile)


# ── defect: a SELECTED file in a subdirectory of the active owner ───────────
def test_nested_selected_file_in_the_owner_tree_expands_under_the_owner_env(tmp_path, monkeypatch):
    """``work`` is active; the authoritative file lives in ``work/configs``.

    The isolated selector accepts descendant paths, so the file is aliased to
    the ambient source. The direct-parent ownership check then says "not the
    owner's", the ambient ``get_config()`` is returned, and ``${OMNI_SLUG}``
    expands under the live env (``otherbox``) instead of ``work``'s ``.env``.
    Reading the selected file under the owner's environment keeps ``latest``.
    """
    _root, work = _homes(tmp_path, monkeypatch, active="work")
    (work / "config.yaml").write_text(GENERIC_ONLY, encoding="utf-8")
    selected = work / "configs" / "selected.yaml"
    selected.parent.mkdir()
    selected.write_text(OMNI_FROM_ENV, encoding="utf-8")
    (work / ".env").write_text("OMNI_SLUG=omni\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(selected))
    # The live env belongs to whichever profile mirrored into it last.
    monkeypatch.setenv("OMNI_SLUG", "otherbox")
    config.reload_config()
    config.get_config()

    def probe():
        assert profiles.get_active_profile_name() == "work"
        assert getattr(profiles._tls, "profile", None) is None
        return _gateway_field("@custom:omni:latest", "custom", "work")

    assert _in_worker(probe) == "latest"


def test_nested_selected_file_of_a_non_active_owner_expands_under_its_own_env(tmp_path, monkeypatch):
    """``default`` is active, ``work`` owns ``work/configs/selected.yaml``.

    Same predicate, different process-active profile: the owner's file and
    environment must still decide the identity.
    """
    _root, work = _homes(tmp_path, monkeypatch, active="default")
    (work / "config.yaml").write_text(GENERIC_ONLY, encoding="utf-8")
    selected = work / "configs" / "selected.yaml"
    selected.parent.mkdir()
    selected.write_text(OMNI_FROM_ENV, encoding="utf-8")
    (work / ".env").write_text("OMNI_SLUG=omni\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(selected))
    monkeypatch.setenv("OMNI_SLUG", "otherbox")
    config.reload_config()

    assert _in_worker(lambda: _gateway_field("@custom:omni:latest", "custom", "work")) == "latest"


# ── controls: forms that keep their behaviour with and without the repair ───
def test_control_direct_directory_selected_file_still_expands_under_the_owner_env(tmp_path, monkeypatch):
    """The round-8 repair: a selected file directly in the owner's directory."""
    _root, work = _homes(tmp_path, monkeypatch, active="work")
    (work / "config.yaml").write_text(GENERIC_ONLY, encoding="utf-8")
    selected = work / "selected-config.yaml"
    selected.write_text(OMNI_FROM_ENV, encoding="utf-8")
    (work / ".env").write_text("OMNI_SLUG=omni\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(selected))
    monkeypatch.setenv("OMNI_SLUG", "otherbox")
    config.reload_config()
    config.get_config()

    assert _in_worker(lambda: _gateway_field("@custom:omni:latest", "custom", "work")) == "latest"


def test_control_nested_selected_file_with_a_literal_identity(tmp_path, monkeypatch):
    """A literal ``custom:omni`` in the nested file needs no expansion."""
    _root, work = _homes(tmp_path, monkeypatch, active="work")
    (work / "config.yaml").write_text(GENERIC_ONLY, encoding="utf-8")
    selected = work / "configs" / "selected.yaml"
    selected.parent.mkdir()
    selected.write_text(OMNI_LITERAL, encoding="utf-8")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(selected))
    config.reload_config()
    config.get_config()

    assert _in_worker(lambda: _gateway_field("@custom:omni:latest", "custom", "work")) == "latest"


def test_nested_selected_file_does_not_use_the_live_process_env(tmp_path, monkeypatch):
    """No ``.env`` for ``work``: the owner's binding decides, so the live value
    must stay unresolved. Pre-fix the live env (``omni``) expands the reference
    and the identity matches; post-fix the selected file is read under ``work``'s
    own binding and ``${OMNI_SLUG}`` stays literal."""
    _root, work = _homes(tmp_path, monkeypatch, active="work")
    (work / "config.yaml").write_text(GENERIC_ONLY, encoding="utf-8")
    selected = work / "configs" / "selected.yaml"
    selected.parent.mkdir()
    selected.write_text(OMNI_FROM_ENV, encoding="utf-8")
    monkeypatch.setenv("OMNI_SLUG", "omni")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(selected))
    config.reload_config()
    config.get_config()

    assert _in_worker(lambda: _gateway_field("@custom:omni:latest", "custom", "work")) == "omni:latest"


def test_control_root_descendant_is_not_a_named_owner(tmp_path, monkeypatch):
    """The root profile is excluded even when the file sits in a subdirectory.

    Root keeps ambient authority: the live env expands the reference, so the
    identity is ``omni`` and the slug survives.
    """
    root, _work = _homes(tmp_path, monkeypatch, active="default")
    selected = root / "configs" / "selected.yaml"
    selected.parent.mkdir()
    selected.write_text(OMNI_FROM_ENV, encoding="utf-8")
    monkeypatch.setenv("OMNI_SLUG", "omni")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(selected))
    config.reload_config()
    config.get_config()

    assert _in_worker(lambda: _gateway_field("@custom:omni:latest", "custom", None)) == "latest"


def test_control_sibling_profile_does_not_claim_the_nested_file(tmp_path, monkeypatch):
    """``work``'s nested file is not ``other``'s config (islands stay islands)."""
    _root, work = _homes(tmp_path, monkeypatch, active="work")
    other = work.parent / "other"
    other.mkdir()
    (work / "config.yaml").write_text(GENERIC_ONLY, encoding="utf-8")
    selected = work / "configs" / "selected.yaml"
    selected.parent.mkdir()
    selected.write_text(OMNI_FROM_ENV, encoding="utf-8")
    (work / ".env").write_text("OMNI_SLUG=omni\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(selected))
    monkeypatch.setenv("OMNI_SLUG", "otherbox")
    config.reload_config()
    config.get_config()

    assert _in_worker(lambda: _gateway_field("@custom:omni:latest", "custom", "other")) == "omni:latest"


def test_control_in_memory_override_survives_for_the_nested_owner(tmp_path, monkeypatch):
    """A rebound ``config.cfg`` override still wins over the selected file."""
    _root, work = _homes(tmp_path, monkeypatch, active="work")
    (work / "config.yaml").write_text(GENERIC_ONLY, encoding="utf-8")
    selected = work / "configs" / "selected.yaml"
    selected.parent.mkdir()
    selected.write_text(OMNI_LITERAL, encoding="utf-8")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(selected))
    config.reload_config()
    override = {
        "model": {"provider": "deepseek", "default": "deepseek-chat"},
        "providers": {"custom": {"base_url": "https://generic.example/v1"},
                      "custom:omni": {"base_url": "https://override.example/v1"}},
    }
    monkeypatch.setattr(config, "cfg", override)

    returned = config.get_config_for_profile_home(
        profiles.get_hermes_home_for_profile("work"), own_environment=True
    )
    assert returned is override
    assert "custom:omni" in returned["providers"]


def test_control_nested_override_outside_the_owner_home_is_never_read(tmp_path, monkeypatch):
    """An override outside ``work``'s home must not become ``work``'s config."""
    _root, work = _homes(tmp_path, monkeypatch, active="work")
    (work / "config.yaml").write_text(GENERIC_ONLY, encoding="utf-8")
    external = tmp_path / "mounted" / "config.yaml"
    external.parent.mkdir()
    external.write_text(OMNI_LITERAL, encoding="utf-8")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(external))
    config.reload_config()

    assert _in_worker(lambda: _gateway_field("@custom:omni:latest", "custom", "work")) == "omni:latest"
