"""POST /api/chat/start fails closed when the session is gone before admission.

The handler resolves ``s`` outside the session lock. If a real delete commits
before the locked admission re-resolves ``_resolve_session_under_lock`` -- or
if a cached metadata-only stub cannot be upgraded and that helper raises
KeyError -- the stale outside object must NOT be saved. Saving it recreates the
deleted sidecar (and in eager save mode clears its deleted-session tombstone).
AGENTS.md requires fail-closed for identity checks in check-then-use races.

A never-persisted New Conversation shell (no sidecar, no messages, never
deleted) is NOT gone: ``_resolve_session_under_lock`` returns that shell itself
and admission must keep working.

Real code: _handle_chat_start, /api/session/delete via handle_post, admission
under the session lock, _prepare_chat_start_session_for_stream and the real
Session store. Stand-ins: CSRF and the worker target (captured, never run).
"""
import io
import json
import urllib.parse
from collections import OrderedDict

import pytest

SID = "conv-delete-race"


class _Handler:
    def __init__(self, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        self.status, self.body, self.wfile = None, bytearray(), self
        self.rfile = io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Content-Type": "application/json"}
        self.client_address, self.command, self.request = ("127.0.0.1", 1), "POST", None

    def send_response(self, status):
        self.status = status

    def send_header(self, *_):
        pass

    def end_headers(self):
        pass

    def write(self, data):
        self.body.extend(data)

    def flush(self):
        pass

    def _safe_webui_print(self, *_a, **_k):
        pass


def _post(path, body):
    import api.routes as routes

    h = _Handler(body)
    routes.handle_post(h, urllib.parse.urlparse(path))
    return h


@pytest.fixture
def store(tmp_path, monkeypatch):
    import api.config as config
    import api.models as models
    import api.profiles as profiles
    import api.routes as routes

    sessions = OrderedDict()
    directory = tmp_path / "sessions"
    directory.mkdir()
    for module in (models, routes):
        monkeypatch.setattr(module, "SESSION_DIR", directory)
        monkeypatch.setattr(module, "SESSIONS", sessions)
    for module in (config, models, routes):
        if hasattr(module, "SESSION_INDEX_FILE"):
            monkeypatch.setattr(module, "SESSION_INDEX_FILE", directory / "_index.json")
    routes._session_list_cache_clear()
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "default")
    monkeypatch.setattr(routes, "_check_csrf", lambda handler: True)
    monkeypatch.setattr(config, "get_sessions_cache_max", lambda *a, **k: 1)

    # Keep deleted-id memory and stream registries isolated across tests.
    deleted_ids = set(routes._DELETED_SESSION_IDS)
    deleted_gen = dict(routes._DELETED_SESSION_GENERATION)
    for registry in (config.STREAMS, config.ACTIVE_RUNS, config.STREAM_SESSION_OWNERS):
        registry.clear()
    config.SESSION_AGENT_CACHE.clear()

    yield directory, sessions

    config.STREAMS.clear()
    config.ACTIVE_RUNS.clear()
    config.STREAM_SESSION_OWNERS.clear()
    models.STREAMS.clear()
    routes._DELETED_SESSION_IDS.clear()
    routes._DELETED_SESSION_IDS.update(deleted_ids)
    routes._DELETED_SESSION_GENERATION.clear()
    routes._DELETED_SESSION_GENERATION.update(deleted_gen)
    config.SESSION_AGENT_CACHE.clear()
    routes._session_list_cache_clear()


def _seed_persisted(directory, sessions, *, recovery=False):
    import api.models as models

    s = models.Session(session_id=SID, title="Budget", profile="default")
    s.messages = [
        {"role": "user", "content": "q1", "timestamp": 1},
        {"role": "assistant", "content": "a1", "timestamp": 2},
    ]
    if recovery:
        s.compression_recovery = {
            "terminal_state": "compression_exhausted",
            "recommended_action": "start_focused_continuation",
        }
        s.recommended_recovery_action = "start_focused_continuation"
    s.save(touch_updated_at=False)
    sessions.clear()
    return directory / f"{SID}.json"


@pytest.mark.parametrize("adapter_mode", ["legacy-direct", "legacy-journal"], ids=["default-start", "runtime-adapter"])
def test_chat_start_deleted_in_gap_fails_closed_without_recreating_sidecar(store, monkeypatch, adapter_mode):
    import api.models as models
    import api.routes as routes

    monkeypatch.setenv("HERMES_WEBUI_RUNTIME_ADAPTER", adapter_mode)

    directory, sessions = store
    sidecar = _seed_persisted(directory, sessions)
    worker_calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: worker_calls.append((a, k)))

    real_resolve = routes._get_or_materialize_session
    delete_seen = {}

    def resolve_then_delete(sid, **kw):
        outside = real_resolve(sid, **kw)
        if sid == SID and not delete_seen:
            # Real delete route runs under the same session lock, removes the
            # sidecar and records _DELETED_SESSION_IDS + the durable tombstone.
            hd = _post("/api/session/delete", {"session_id": SID})
            delete_seen["status"] = hd.status
            delete_seen["sidecar_existed_after_delete"] = sidecar.exists()
            # Deletion happened BEFORE chat/start acquires the session lock.
        return outside

    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_delete)
    streams_before = set(routes.STREAMS)

    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": "a brand new question", "profile": "default"})

    assert delete_seen.get("status") == 200, delete_seen
    assert delete_seen.get("sidecar_existed_after_delete") is False, delete_seen
    assert h.status == 404, bytes(h.body)
    assert b"Session not found" in bytes(h.body)
    assert not sidecar.exists(), "deleted session sidecar was recreated by chat/start"
    assert worker_calls == [], "a turn worker was launched for a deleted session"
    assert not (set(routes.STREAMS) - streams_before), "a stream channel was registered for a deleted session"
    assert SID in models._load_webui_deleted_session_tombstone()


def test_chat_start_deleted_with_compression_recovery_is_not_restored_on_disk(store, monkeypatch):
    """The handler's >=400 recovery restore must not recreate a deleted session.

    _handle_chat_start cleared compression_recovery on the outside object and
    restores it on status >= 400. Its restore helper falls back to saving the
    caller object when the session no longer resolves -- so a 404 refusal must
    skip that restore or the sidecar is written right back.
    """
    import api.routes as routes

    directory, sessions = store
    sidecar = _seed_persisted(directory, sessions, recovery=True)
    worker_calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: worker_calls.append((a, k)))

    real_resolve = routes._get_or_materialize_session
    delete_seen = {}

    def resolve_then_delete(sid, **kw):
        outside = real_resolve(sid, **kw)
        if sid == SID and not delete_seen:
            hd = _post("/api/session/delete", {"session_id": SID})
            delete_seen["status"] = hd.status
        return outside

    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_delete)

    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": "rewrite the budget table for Q3", "profile": "default"})

    assert delete_seen.get("status") == 200, delete_seen
    assert h.status == 404, bytes(h.body)
    assert not sidecar.exists(), "recovery restore recreated the deleted sidecar"
    assert worker_calls == []


def test_chat_start_metadata_only_stub_that_cannot_upgrade_fails_closed(store, monkeypatch):
    """KeyError from _resolve_session_under_lock is also a fail-closed refusal."""
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    sidecar = _seed_persisted(directory, sessions)
    worker_calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: worker_calls.append((a, k)))

    real_resolve = routes._get_or_materialize_session

    def resolve_then_orphan_stub(sid, **kw):
        outside = real_resolve(sid, **kw)
        if sid == SID:
            # Sidecar vanishes while a metadata-only stub sits in SESSIONS:
            # _ensure_full_session_before_mutation raises KeyError(sid).
            sidecar.unlink()
            stub = models.Session(session_id=SID, title="Budget", profile="default")
            stub.messages = []
            stub._loaded_metadata_only = True
            sessions[sid] = stub
        return outside

    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_orphan_stub)

    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": "hello again", "profile": "default"})

    assert h.status == 404, bytes(h.body)
    assert not sidecar.exists()
    assert worker_calls == []


def test_chat_start_never_persisted_empty_shell_still_admits(store, monkeypatch):
    """Positive control: the empty-shell fallback is NOT a deleted session.

    _resolve_session_under_lock deliberately returns ``outside`` for a
    never-persisted New Conversation shell (no sidecar, no messages, never
    deleted). Chat start on it must still succeed and persist the turn.
    """
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: None)
    s = models.Session(session_id=SID, title="Untitled", profile="default")
    s.messages = []
    # Never saved: no sidecar on disk. Published in SESSIONS so get_session finds it.
    sessions[SID] = s
    sidecar = directory / f"{SID}.json"
    assert not sidecar.exists()

    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": "hello", "profile": "default"})

    assert h.status == 200, bytes(h.body)
    assert sidecar.exists(), "never-persisted shell was wrongly refused or not persisted"


def test_start_session_turn_deleted_before_admission_fails_closed(store, monkeypatch):
    """Sibling caller: start_session_turn shares _start_run's admission."""
    import api.routes as routes

    directory, sessions = store
    sidecar = _seed_persisted(directory, sessions)
    worker_calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: worker_calls.append((a, k)))

    real_start_run = routes._start_run
    seen = {}

    def delete_before_start_run(s, *a, **kw):
        seen["start_run_called"] = True
        if s.session_id == SID and not seen.get("deleted"):
            # All lock-outside setup is done; the delete commits before
            # _start_run enters the session lock for admission.
            hd = _post("/api/session/delete", {"session_id": SID})
            seen["delete_status"] = hd.status
            seen["deleted"] = True
        return real_start_run(s, *a, **kw)

    monkeypatch.setattr(routes, "_start_run", delete_before_start_run)

    resp = routes.start_session_turn(SID, "wake up for a follow-up")

    assert seen.get("start_run_called") is True, "start_session_turn never reached _start_run"
    assert seen.get("delete_status") == 200, seen
    assert int((resp or {}).get("_status", 200) or 200) == 404, resp
    assert not sidecar.exists(), "deleted session sidecar was recreated by start_session_turn"
    assert worker_calls == [], "a turn worker was launched for a deleted session"
