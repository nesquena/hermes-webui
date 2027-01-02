"""Regressions for #6065 cache freshness fixes in api/streaming.py and api/routes.py.

Covers the three correctness defects raised in review:
1. Named profiles must fingerprint their own config.yaml rather than the
   process-global active profile's config path.
2. _CONFIG_DERIVATIONS_CACHE must store _prefill_context only, resolve
   _resolve_cli_toolsets(_cfg) per turn, track prefill file stat (or missing)
   in its fingerprint, and never cache prefill script runs.
3. Session enabled_toolsets must come from the already-loaded Session object
   (no per-session stat-keyed cache), be reflected immediately after
   POST /api/session/toolsets, and avoid reloading metadata from disk on every
   turn.
4. The prefill derivation fingerprint must include the prefill context budget
   override so changing it re-derives without touching any file.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import urllib.parse
from collections import OrderedDict
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_issue6006_caches():
    import api.streaming as streaming

    with streaming._CONFIG_DERIVATIONS_CACHE_LOCK:
        cfg_snap = dict(streaming._CONFIG_DERIVATIONS_CACHE)
        streaming._CONFIG_DERIVATIONS_CACHE.clear()
    try:
        yield
    finally:
        with streaming._CONFIG_DERIVATIONS_CACHE_LOCK:
            streaming._CONFIG_DERIVATIONS_CACHE.clear()
            streaming._CONFIG_DERIVATIONS_CACHE.update(cfg_snap)


def _setup_streaming_env(monkeypatch, tmp_path, *, profile_homes=None):
    """Wire isolated session store and minimal non-network seams for _run_agent_streaming."""
    import api.config as config
    import api.models as models
    import api.profiles as profiles
    import api.streaming as streaming

    session_dir = tmp_path / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    index_file = session_dir / "_index.json"
    monkeypatch.setattr(models, "SESSIONS", OrderedDict(), raising=False)
    monkeypatch.setattr(config, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(config, "SESSION_INDEX_FILE", index_file, raising=False)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file, raising=False)
    monkeypatch.setattr(streaming, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(
        models,
        "_active_state_db_path",
        lambda: tmp_path / "state.db",
        raising=False,
    )
    config.STREAMS.clear()
    config.CANCEL_FLAGS.clear()

    if profile_homes is not None:
        monkeypatch.setattr(
            profiles,
            "get_hermes_home_for_profile",
            lambda name: profile_homes[name or "default"],
        )

    captured = []

    class FakeAgent:
        def __init__(self, prefill_messages=None, **kwargs):
            kwargs["prefill_messages"] = prefill_messages
            captured.append(kwargs)
            self.context_compressor = None
            self.ephemeral_system_prompt = None

        def run_conversation(self, **kwargs):
            return {
                "completed": True,
                "final_response": "ok",
                "messages": [
                    {"role": "user", "content": kwargs.get("persist_user_message", "")},
                    {"role": "assistant", "content": "ok"},
                ],
            }

    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: FakeAgent)
    # The fake Agent ignores session_db; without this the real worker opens hermes_state.SessionDB in the
    # shared test state dir, and its unique title index breaks later fixtures (see #8277).
    monkeypatch.setattr(streaming, "_build_session_db_for_stream", lambda _: None)
    monkeypatch.setattr(
        streaming,
        "resolve_model_provider",
        lambda *args, **kwargs: ("test-model", None, None),
    )
    return session_dir, captured


def _run_turn(session_id: str, profile: str, workspace: Path, stream_id: str):
    import api.config as config
    import api.models as models
    import api.streaming as streaming
    from api.models import Session

    s = Session(
        session_id=session_id,
        workspace=str(workspace),
        profile=profile,
        active_stream_id=stream_id,
        pending_user_message="hello",
        pending_started_at=0.0,
    )
    s.save(touch_updated_at=False)
    models.SESSIONS[session_id] = s
    config.STREAMS[stream_id] = queue.Queue()
    try:
        streaming._run_agent_streaming(
            session_id=session_id,
            msg_text="hello",
            model="test-model",
            workspace=str(workspace),
            stream_id=stream_id,
            attachments=[],
        )
    finally:
        config.STREAMS.pop(stream_id, None)


def _drive_resident_turn(session_id: str, workspace: Path, stream_id: str):
    """Drive one turn for an already-resident session without recreating it."""
    import api.config as config
    import api.streaming as streaming

    config.STREAMS[stream_id] = queue.Queue()
    try:
        streaming._run_agent_streaming(
            session_id=session_id,
            msg_text="hello",
            model="test-model",
            workspace=str(workspace),
            stream_id=stream_id,
            attachments=[],
        )
    finally:
        config.STREAMS.pop(stream_id, None)


def _bump_file(path: Path, content: str) -> None:
    """Write new content and guarantee a distinct (st_mtime_ns, st_size)."""
    old_st = path.stat() if path.exists() else None
    path.write_text(content, encoding="utf-8")
    if old_st is not None:
        new_st = path.stat()
        if new_st.st_mtime_ns == old_st.st_mtime_ns and new_st.st_size == old_st.st_size:
            os.utime(path, ns=(new_st.st_atime_ns, old_st.st_mtime_ns + 1_000_000))


# ── Defect 1: named profiles fingerprint their own config.yaml ──────────────


def test_named_profile_config_edit_invalidates_derivation_cache(monkeypatch, tmp_path):
    """Editing a named profile's config.yaml must re-derive even when root's is untouched."""
    import api.config as config
    import api.profiles as profiles
    import api.streaming as streaming

    root_home = tmp_path / "root"
    work_home = tmp_path / "work"
    root_home.mkdir()
    work_home.mkdir()
    (root_home / "config.yaml").write_text("model:\n  default: root-model\n", encoding="utf-8")
    work_cfg = work_home / "config.yaml"
    work_cfg.write_text("model:\n  default: work-v1\n", encoding="utf-8")

    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: root_home)
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *a, **k: [])

    _setup_streaming_env(
        monkeypatch,
        tmp_path,
        profile_homes={"default": root_home, "work": work_home},
    )

    prefill_loads = []

    def fake_prefill(cfg):
        prefill_loads.append((cfg.get("model") or {}).get("default"))
        return {"status": "not_configured", "source": "none", "label": "", "messages": [], "message_count": 0}

    monkeypatch.setattr(streaming, "_load_webui_prefill_context", fake_prefill)

    _run_turn("sess-named-1", "work", tmp_path, "stream-named-1")
    _run_turn("sess-named-2", "work", tmp_path, "stream-named-2")
    assert prefill_loads == ["work-v1"], "Turn 2 should hit named profile cache"

    # Edit ONLY the named profile's config.yaml; root_home/config.yaml stays untouched.
    _bump_file(work_cfg, "model:\n  default: work-v2-updated\n")

    _run_turn("sess-named-3", "work", tmp_path, "stream-named-3")
    assert prefill_loads == ["work-v1", "work-v2-updated"], (
        "Editing the named profile's config.yaml must invalidate its derivation cache"
    )


# ── Defect 2: dynamic prefill file, prefill script, and per-turn toolsets ───


def test_prefill_file_edit_is_reloaded_on_next_turn(monkeypatch, tmp_path):
    """Changing a configured prefill file on disk must be picked up on the next turn."""
    import api.config as config
    import api.profiles as profiles

    home = tmp_path / "default"
    home.mkdir()
    cfg_file = home / "config.yaml"
    prefill_file = home / "prefill.json"
    prefill_file.write_text(json.dumps([{"role": "assistant", "content": "prefill-v1"}]), encoding="utf-8")
    cfg_file.write_text(
        f"model:\n  default: test-model\nprefill_messages_file: {prefill_file.as_posix()}\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.delenv("HERMES_PREFILL_MESSAGES_FILE", raising=False)
    monkeypatch.delenv("HERMES_WEBUI_PREFILL_MESSAGES_SCRIPT", raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: home)
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *a, **k: [])

    _, captured = _setup_streaming_env(monkeypatch, tmp_path, profile_homes={"default": home})

    _run_turn("sess-pf-1", "default", tmp_path, "stream-pf-1")
    assert captured[0]["prefill_messages"] == [{"role": "assistant", "content": "prefill-v1"}]

    # Edit only the prefill file; config.yaml itself is untouched.
    _bump_file(prefill_file, json.dumps([{"role": "assistant", "content": "prefill-v2-changed"}]))

    _run_turn("sess-pf-2", "default", tmp_path, "stream-pf-2")
    assert captured[1]["prefill_messages"] == [{"role": "assistant", "content": "prefill-v2-changed"}]


def test_prefill_budget_env_change_invalidates_derivation_cache(monkeypatch, tmp_path):
    """Changing the prefill budget override with unchanged files must re-derive the prefill."""
    import api.config as config
    import api.profiles as profiles
    import api.streaming as streaming

    home = tmp_path / "default"
    home.mkdir()
    cfg_file = home / "config.yaml"
    prefill_file = home / "prefill.json"
    body = "x" * 400
    prefill_file.write_text(json.dumps([{"role": "assistant", "content": body}]), encoding="utf-8")
    cfg_file.write_text(
        f"model:\n  default: test-model\nprefill_messages_file: {prefill_file.as_posix()}\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.delenv("HERMES_PREFILL_MESSAGES_FILE", raising=False)
    monkeypatch.delenv("HERMES_WEBUI_PREFILL_MESSAGES_SCRIPT", raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: home)
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *a, **k: [])
    monkeypatch.setenv("HERMES_WEBUI_PREFILL_CONTEXT_MAX_CHARS", "2000")

    _, captured = _setup_streaming_env(monkeypatch, tmp_path, profile_homes={"default": home})

    prefill_loads = []
    real_prefill_loads = streaming._load_webui_prefill_context

    def counting_prefill_loads(cfg):
        prefill_loads.append(1)
        return real_prefill_loads(cfg)

    monkeypatch.setattr(streaming, "_load_webui_prefill_context", counting_prefill_loads)

    _run_turn("sess-bud-1", "default", tmp_path, "stream-bud-1")
    assert captured[0]["prefill_messages"] == [{"role": "assistant", "content": body}]
    assert len(prefill_loads) == 1

    # Only the budget env changes; config.yaml and the prefill file stay untouched.
    monkeypatch.setenv("HERMES_WEBUI_PREFILL_CONTEXT_MAX_CHARS", "50")

    _run_turn("sess-bud-2", "default", tmp_path, "stream-bud-2")
    assert len(prefill_loads) == 2, "budget override change must invalidate the derivation cache"
    assert body not in json.dumps(captured[1]["prefill_messages"])


def test_prefill_script_is_never_served_from_cache(monkeypatch, tmp_path):
    """When a prefill script is configured, _load_webui_prefill_context runs every turn."""
    import api.config as config
    import api.profiles as profiles
    import api.streaming as streaming

    home = tmp_path / "default"
    home.mkdir()
    (home / "config.yaml").write_text(
        "model:\n  default: test-model\nwebui_prefill_messages_script: /bin/true\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.delenv("HERMES_WEBUI_PREFILL_MESSAGES_SCRIPT", raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: home)
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *a, **k: [])

    _, captured = _setup_streaming_env(monkeypatch, tmp_path, profile_homes={"default": home})

    script_calls = []

    def fake_script_prefill(cfg):
        idx = len(script_calls) + 1
        script_calls.append(idx)
        return {
            "status": "loaded",
            "source": "script",
            "label": "dynamic.sh",
            "messages": [{"role": "assistant", "content": f"dynamic-{idx}"}],
            "message_count": 1,
        }

    monkeypatch.setattr(streaming, "_load_webui_prefill_context", fake_script_prefill)

    _run_turn("sess-sc-1", "default", tmp_path, "stream-sc-1")
    _run_turn("sess-sc-2", "default", tmp_path, "stream-sc-2")

    assert script_calls == [1, 2], "Prefill script must execute on every turn without caching"
    assert captured[0]["prefill_messages"] == [{"role": "assistant", "content": "dynamic-1"}]
    assert captured[1]["prefill_messages"] == [{"role": "assistant", "content": "dynamic-2"}]


def test_cli_toolsets_resolved_per_turn_for_new_mcp_discoveries(monkeypatch, tmp_path):
    """Newly discovered MCP/plugin toolsets must reach the next turn even when config.yaml is unchanged."""
    import api.config as config
    import api.profiles as profiles
    import api.streaming as streaming

    home = tmp_path / "default"
    home.mkdir()
    (home / "config.yaml").write_text("model:\n  default: test-model\n", encoding="utf-8")

    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: home)
    monkeypatch.setattr(
        streaming,
        "_load_webui_prefill_context",
        lambda cfg: {"status": "not_configured", "source": "none", "label": "", "messages": [], "message_count": 0},
    )

    toolset_batches = iter([["core"], ["core", "mcp-github"]])
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *a, **k: next(toolset_batches))

    _, captured = _setup_streaming_env(monkeypatch, tmp_path, profile_homes={"default": home})

    _run_turn("sess-ts-1", "default", tmp_path, "stream-ts-1")
    _run_turn("sess-ts-2", "default", tmp_path, "stream-ts-2")

    assert captured[0]["enabled_toolsets"] == ["core"]
    assert captured[1]["enabled_toolsets"] == ["core", "mcp-github"]


# ── Follow-up: per-session toolsets come from the loaded Session object ──────


def test_session_toolsets_come_from_loaded_session_without_metadata_reads(monkeypatch, tmp_path):
    """Two real turns with real saves must serve the resident override without disk metadata reads."""
    import api.config as config
    import api.models as models
    import api.profiles as profiles

    home = tmp_path / "default"
    home.mkdir()
    (home / "config.yaml").write_text("model:\n  default: test-model\n", encoding="utf-8")

    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: home)
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *a, **k: ["core"])
    monkeypatch.setattr(config, "SESSION_AGENT_CACHE", OrderedDict())

    _, captured = _setup_streaming_env(monkeypatch, tmp_path, profile_homes={"default": home})

    load_calls = []
    real_load_meta = models.Session.load_metadata_only

    def counting_load_meta(sid):
        caller_file = sys._getframe(1).f_code.co_filename
        if caller_file.endswith("streaming.py"):
            load_calls.append(sid)
        return real_load_meta(sid)

    monkeypatch.setattr(models.Session, "load_metadata_only", staticmethod(counting_load_meta))

    seed = models.Session(
        session_id="sess-live-1",
        workspace=str(tmp_path),
        profile="default",
        enabled_toolsets=["core"],
        pending_user_message="hello",
        pending_started_at=0.0,
    )
    seed.save(touch_updated_at=False)
    models.SESSIONS["sess-live-1"] = seed

    # Real Session.save runs in both turns (it is NOT monkeypatched away): the
    # override must still come from the loaded session, not a stat-keyed cache.
    _drive_resident_turn("sess-live-1", tmp_path, "stream-live-1")
    config.SESSION_AGENT_CACHE.clear()  # force a fresh agent so turn 2 is observed
    _drive_resident_turn("sess-live-1", tmp_path, "stream-live-2")

    assert captured[0]["enabled_toolsets"] == ["core"]
    assert captured[1]["enabled_toolsets"] == ["core"]
    assert load_calls == [], "streaming must not re-read session metadata from disk for a loaded session"


def test_in_memory_toolset_override_reflected_on_next_turn(monkeypatch, tmp_path):
    """A resident session whose enabled_toolsets changed in memory must apply on the very next turn."""
    import api.config as config
    import api.models as models
    import api.profiles as profiles

    home = tmp_path / "default"
    home.mkdir()
    (home / "config.yaml").write_text("model:\n  default: test-model\n", encoding="utf-8")

    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: home)
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *a, **k: ["core"])
    monkeypatch.setattr(config, "SESSION_AGENT_CACHE", OrderedDict())

    _, captured = _setup_streaming_env(monkeypatch, tmp_path, profile_homes={"default": home})

    seed = models.Session(
        session_id="sess-mem-1",
        workspace=str(tmp_path),
        profile="default",
        enabled_toolsets=["core"],
        pending_user_message="hello",
        pending_started_at=0.0,
    )
    seed.save(touch_updated_at=False)
    models.SESSIONS["sess-mem-1"] = seed

    _drive_resident_turn("sess-mem-1", tmp_path, "stream-mem-1")
    assert captured[0]["enabled_toolsets"] == ["core"]

    # Simulate an update to the resident object (as POST /api/session/toolsets
    # does under the session lock) without waiting on TTL or a file signature.
    seed.enabled_toolsets = ["terminal", "web"]
    config.SESSION_AGENT_CACHE.clear()  # force a fresh agent so turn 2 is observed
    _drive_resident_turn("sess-mem-1", tmp_path, "stream-mem-2")

    assert captured[1]["enabled_toolsets"] == ["terminal", "web"]


def test_post_session_toolsets_reflected_on_immediate_next_turn(monkeypatch, tmp_path):
    """POST /api/session/toolsets must be visible on the very next turn."""
    import api.config as config
    import api.models as models
    import api.profiles as profiles
    import api.routes as routes

    home = tmp_path / "default"
    home.mkdir()
    (home / "config.yaml").write_text("model:\n  default: test-model\n", encoding="utf-8")

    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: home)
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *a, **k: ["core"])

    session_dir, captured = _setup_streaming_env(monkeypatch, tmp_path, profile_homes={"default": home})
    monkeypatch.setattr(routes, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", session_dir / "_index.json", raising=False)
    # Keep the route module's SESSIONS pointing at the isolated store (in
    # production both modules share the same dict).
    monkeypatch.setattr(routes, "SESSIONS", models.SESSIONS, raising=False)

    seed = models.Session(
        session_id="sess-ep-1",
        workspace=str(tmp_path),
        profile="default",
        enabled_toolsets=["core"],
        pending_user_message="hello",
        pending_started_at=0.0,
    )
    seed.save(touch_updated_at=False)
    models.SESSIONS["sess-ep-1"] = seed

    _drive_resident_turn("sess-ep-1", tmp_path, "stream-ep-1")
    assert captured[0]["enabled_toolsets"] == ["core"]

    # Call the real POST /api/session/toolsets handler.
    responses = []
    monkeypatch.setattr(routes, "_check_csrf", lambda handler: True)
    monkeypatch.setattr(routes, "read_body", lambda handler: {"session_id": "sess-ep-1", "toolsets": ["terminal", "web"]})
    monkeypatch.setattr(routes, "j", lambda handler, data, status=200: responses.append((status, data)))
    monkeypatch.setattr(routes, "bad", lambda handler, msg, status=400: responses.append((status, {"error": msg})))
    monkeypatch.setattr(routes, "publish_session_list_changed", lambda *a, **k: None)
    monkeypatch.setattr(routes, "_publish_session_list_changed", lambda *a, **k: None)

    class _FakeHandler:
        command = "POST"
        headers = {}

    routes.handle_post(_FakeHandler(), urllib.parse.urlparse("/api/session/toolsets"))
    assert responses == [(200, {"ok": True, "enabled_toolsets": ["terminal", "web"]})]

    # The next turn must reflect the new override immediately.
    seed = models.SESSIONS["sess-ep-1"]
    _drive_resident_turn("sess-ep-1", tmp_path, "stream-ep-2")
    assert captured[1]["enabled_toolsets"] == ["terminal", "web"]
