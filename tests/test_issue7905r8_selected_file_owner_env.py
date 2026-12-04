"""#7905 round 8 — the selected authoritative file expands under the owner's env.

Review 2026-12-04T10:59:17Z:

* With a named profile process-active and a generic-only ``config.yaml``, a
  ``HERMES_CONFIG_PATH`` YAML file inside that same profile directory is the
  authoritative config. ``get_config_for_profile_home(..., own_environment=True)``
  aliased the selected file to its ambient source and then read
  ``<home>/config.yaml`` through ``load_profile_config``, so an identity
  declared only in the selected file was lost and ``@custom:omni:latest`` was
  peeled into the generic lane.
* The generic persistence cases configured ``providers.custom``, so the
  normalizer returned through its existing early arm before the changed
  qualified-model splits. The qualified case without that entry is covered here
  next to the present-entry and named-provider controls.

Every gateway case runs the real resolvers and loaders on a NEW worker thread
with no request profile context.``own_environment`` must keep honouring
in-memory overrides, root/external-override authority and named-profile
isolation — those are the controls, not optional extras.
"""
from __future__ import annotations

import threading
from pathlib import Path
from urllib.parse import urlparse
from unittest.mock import MagicMock

import api.config as config
import api.models as models
import api.profiles as profiles
import api.routes as routes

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
# No ``providers.custom`` entry at all: the normalizer cannot take the
# configured-generic early arm for this document.
NO_GENERIC_ENTRY = (
    "model:\n"
    "  provider: deepseek\n"
    "  default: deepseek-chat\n"
    "providers:\n"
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
# The identity travels through the profile's OWN .env: the selected file keeps
# the ``${VAR}`` reference on disk, exactly as the Agent's launcher writes it.
OMNI_FROM_ENV = (
    "custom_providers:\n"
    "  - name: ${OMNI_SLUG}\n"
    "    base_url: https://omni.example/v1\n"
    "    models: [latest]\n"
)


def _homes(tmp_path, monkeypatch, active="default"):
    """Disposable root home; ``work`` is a named profile under it."""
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

    thread = threading.Thread(target=run, name="7905-round8-worker")
    thread.start()
    thread.join(60)
    assert not thread.is_alive(), "worker thread did not finish"
    if "error" in box:
        raise box["error"]
    return box["value"]


def _gateway_field(model, provider, profile):
    from api.gateway_chat import _gateway_model_field

    return _gateway_model_field(model, session_provider=provider, profile=profile)


# ── defect: the SELECTED file of the active owner ───────────────────────────
def test_selected_file_in_the_owner_directory_expands_under_the_owner_env(tmp_path, monkeypatch):
    """``work`` is active; the authoritative file is the selected one.

    Only the selected YAML declares ``custom:omni``; only ``work``'s own ``.env``
    binds ``${OMNI_SLUG}``. Reading ``<home>/config.yaml`` (as the ambient arm
    did) loses the identity entirely, so the slug is peeled and the field comes
    back as ``omni:latest``. The selected authoritative file must be read AND
    expanded under the owner's environment.
    """
    _root, work = _homes(tmp_path, monkeypatch, active="work")
    (work / "config.yaml").write_text(GENERIC_ONLY, encoding="utf-8")
    selected = work / "selected-config.yaml"
    selected.write_text(OMNI_FROM_ENV, encoding="utf-8")
    (work / ".env").write_text("OMNI_SLUG=omni\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(selected))
    # The live env belongs to whichever profile mirrored into it last.
    monkeypatch.setenv("OMNI_SLUG", "otherbox")
    config.reload_config()
    config.get_config()  # a normal refresh leaves the ambient cache warm

    def probe():
        assert profiles.get_active_profile_name() == "work"
        assert getattr(profiles._tls, "profile", None) is None
        return _gateway_field("@custom:omni:latest", "custom", "work")

    assert _in_worker(probe) == "latest"


# ── controls: forms that must keep their current behaviour ─────────────────
def test_selected_file_with_a_literal_identity_is_read(tmp_path, monkeypatch):
    """A literal identity in the selected file needs no expansion.

    Same root cause as the first case: the ambient arm reads the profile's own
    YAML document, so the selected document is ignored even when it holds a
    literal ``custom:omni`` — no environment is involved here.
    """
    _root, work = _homes(tmp_path, monkeypatch, active="work")
    (work / "config.yaml").write_text(GENERIC_ONLY, encoding="utf-8")
    selected = work / "selected-config.yaml"
    selected.write_text(OMNI_LITERAL, encoding="utf-8")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(selected))
    config.reload_config()
    config.get_config()

    assert _in_worker(lambda: _gateway_field("@custom:omni:latest", "custom", "work")) == "latest"


def test_control_selected_file_does_not_use_the_live_process_env(tmp_path, monkeypatch):
    """The owner's binding decides: a live-env-only value must stay unresolved."""
    _root, work = _homes(tmp_path, monkeypatch, active="work")
    (work / "config.yaml").write_text(GENERIC_ONLY, encoding="utf-8")
    selected = work / "selected-config.yaml"
    selected.write_text(OMNI_FROM_ENV, encoding="utf-8")
    # No ``.env`` for ``work``: ``${OMNI_SLUG}`` is bound only by the live env,
    # which does not belong to this profile on a detached worker.
    monkeypatch.setenv("OMNI_SLUG", "omni")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(selected))
    config.reload_config()
    config.get_config()

    assert _in_worker(lambda: _gateway_field("@custom:omni:latest", "custom", "work")) == "omni:latest"


def test_control_named_owner_never_reads_an_override_outside_its_home(tmp_path, monkeypatch):
    """An override outside ``work``'s home must not become ``work``'s config."""
    _root, work = _homes(tmp_path, monkeypatch, active="work")
    (work / "config.yaml").write_text(GENERIC_ONLY, encoding="utf-8")
    external = tmp_path / "mounted" / "config.yaml"
    external.parent.mkdir()
    external.write_text(OMNI_LITERAL, encoding="utf-8")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(external))
    config.reload_config()

    assert _in_worker(lambda: _gateway_field("@custom:omni:latest", "custom", "work")) == "omni:latest"


def test_control_in_memory_override_survives_for_the_active_owner(tmp_path, monkeypatch):
    """A rebound ``config.cfg`` override still wins over the selected file."""
    _root, work = _homes(tmp_path, monkeypatch, active="work")
    (work / "config.yaml").write_text(GENERIC_ONLY, encoding="utf-8")
    selected = work / "selected-config.yaml"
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


# ── request producers: a qualified pick WITHOUT a configured generic entry ──
def _post(path, body, monkeypatch):
    """POST *path* through the real dispatcher; return the captured response."""
    cap = {}

    def _j(_handler, payload, *_, **__):
        cap["ok"] = payload
        return True

    def _bad(_handler, msg, code=400):
        cap["bad"] = (msg, code)
        return True

    handler = MagicMock()
    handler.command = "POST"
    handler.headers = {}
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda value, **_kw: Path(value))
    monkeypatch.setattr(routes, "read_body", lambda _h: body)
    monkeypatch.setattr(routes, "_check_csrf", lambda _h: True)
    monkeypatch.setattr(routes, "_csrf_exempt_path", lambda _p: False)
    monkeypatch.setattr(routes, "_guard_request_session_visibility", lambda *_a, **_k: True)
    monkeypatch.setattr(routes, "j", _j)
    monkeypatch.setattr(routes, "bad", _bad)
    routes.handle_post(handler, urlparse(path))
    return cap


def test_session_creation_keeps_the_generic_lane_without_a_configured_generic_entry(tmp_path, monkeypatch):
    """``POST /api/session/new`` stores ``custom`` with no ``providers.custom``.

    Without the configured entry the normalizer cannot return through its
    generic early arm, so the qualified split itself decides the lane. A
    ``@custom:<seg>:<tag>`` pick carrying the stored ``custom`` provider must
    persist the generic lane, not a ``custom:omni`` identity that exists
    nowhere.
    """
    root, _work = _homes(tmp_path, monkeypatch)
    (root / "config.yaml").write_text(NO_GENERIC_ENTRY, encoding="utf-8")
    config.reload_config()
    workspace = tmp_path / "ws"
    workspace.mkdir()

    cap = _post(
        "/api/session/new",
        {"model": "@custom:omni:latest", "model_provider": "custom", "workspace": str(workspace)},
        monkeypatch,
    )
    assert "bad" not in cap, cap.get("bad")
    session_id = cap["ok"]["session"]["session_id"]
    live = models.SESSIONS.get(session_id)
    assert live is not None
    assert live.model_provider == "custom"
    assert str(live.model or "").endswith("latest")
    live.save()
    reloaded = models.Session.load(session_id)
    assert reloaded.model_provider == "custom"
    assert str(reloaded.model or "").endswith("latest")


def test_control_named_provider_pick_without_a_generic_entry_is_stored_verbatim(tmp_path, monkeypatch):
    """An explicit ``custom:omni`` pick keeps its slug with no generic entry."""
    root, _work = _homes(tmp_path, monkeypatch)
    (root / "config.yaml").write_text(NO_GENERIC_ENTRY + OMNI_LITERAL, encoding="utf-8")
    config.reload_config()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    session = models.new_session(
        workspace=str(workspace), model="omni:latest", model_provider="custom", profile=None
    )
    session.save()

    cap = _post(
        "/api/session/update",
        {
            "session_id": session.session_id,
            "model": "@custom:omni:latest",
            "model_provider": "custom:omni",
        },
        monkeypatch,
    )
    assert "bad" not in cap, cap.get("bad")

    reloaded = models.Session.load(session.session_id)
    assert reloaded.model_provider == "custom:omni"
