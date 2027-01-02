"""POST /api/chat/start clears compression recovery on the session object it
resolved OUTSIDE the session lock. The admission re-resolves the canonical
object under that lock, so the clear has to be applied to THAT object -- with
the eviction in between, clearing the outside object clears a session nobody
saves, and the accepted turn persists the stale recovery record again.

Real code: _handle_chat_start, _start_chat_stream_for_session, the eviction
that loading another conversation runs, and the session store. Stand-ins: the
AIAgent (never run -- the worker launch is captured), CSRF, and
webui.sessions_cache_max = 1.
"""
import copy
import io
import json
import time
import urllib.parse
from collections import OrderedDict

import pytest

SID, OTHER = "conv-a", "conv-b"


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
    for sid in (SID, OTHER):
        s = models.Session(session_id=sid, title=f"Title {sid}", profile="default")
        s.messages = [{"role": "user", "content": "q", "timestamp": 1},
                      {"role": "assistant", "content": "a", "timestamp": 2}]
        s.save(touch_updated_at=False)
    sessions.clear()
    config.SESSION_AGENT_CACHE.clear()
    _clear_stream_state(config, routes)
    yield directory, sessions
    config.SESSION_AGENT_CACHE.clear()
    routes._session_list_cache_clear()
    _clear_stream_state(config, routes)


def _clear_stream_state(config, routes):
    """Drop every stream/run registration this module's turns leave behind.

    ``_active_stream_ids()`` unions ``models.STREAMS`` with ``config.ACTIVE_RUNS``.
    A turn that launches a worker leaves entries in both (plus the owner map), so
    ``_cli_sessions_streaming_freeze_marker()`` keeps answering a marker for the
    rest of the process -- and that bypasses the ``_CLI_SESSIONS_CACHE_TTL_SECONDS``
    gate, which makes an unrelated test asserting a disabled cache defers fail.
    Clearing the real registries here keeps this module from leaking into its
    neighbours.
    """
    import api.models as models

    for registry in (
        getattr(models, "STREAMS", None),
        getattr(config, "ACTIVE_RUNS", None),
        getattr(config, "STREAM_SESSION_OWNERS", None),
        getattr(config, "STREAM_GOAL_RELATED", None),
        getattr(config, "SESSION_WRITEBACK_OWNERS", None),
        getattr(routes, "STREAMS", None),
    ):
        if registry is not None:
            registry.clear()


def _stamp_recovery(models, directory):
    """Persist a compression-exhausted recovery record for SID."""
    from api.compression_recovery import stamp_compression_exhausted_recovery

    s = models.Session.load(SID)
    payload = stamp_compression_exhausted_recovery(
        s, message="compression exhausted", details="could not shrink"
    )
    s.save(touch_updated_at=False)
    return payload


def _disk_recovery(directory):
    d = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    return d.get("compression_recovery"), d.get("recommended_recovery_action"), d.get("pending_user_message")


def _start(routes, calls, message="a substantive new task"):
    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": message, "profile": "default"})
    return h


def _await_launch(calls, timeout=5.0):
    """Block until the captured worker launch has actually run.

    ``Thread.start()`` does not wait for the target, so reading ``calls``
    immediately races the worker. Waiting here keeps the assertions about the
    launch deterministic instead of timing-dependent.
    """
    deadline = time.monotonic() + timeout
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    return bool(calls)


def _evict_in_gap(models, routes, monkeypatch, *, evict):
    """Resolve SID, then optionally evict it before the admission lock.

    Installed through ``monkeypatch`` so each test restores the real resolver;
    assigning the module attribute directly would leave this wrapper installed
    for the rest of the process and wrap every later test's wrapper.
    """
    real_resolve = routes._get_or_materialize_session
    seen = {}

    def resolve_then_gap(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and "held" not in seen:
            seen["held"] = True
            if evict:
                models.get_session(OTHER)  # another conversation is opened: cache miss, cap 1
        return s
    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)
    return seen


def test_recovery_clear_survives_eviction_in_the_gap(store, monkeypatch):
    """The accepted start must persist the CLEARED recovery record."""
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    payload = _stamp_recovery(models, directory)
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))
    _evict_in_gap(models, routes, monkeypatch, evict=True)

    h = _start(routes, calls)

    assert h.status == 200, bytes(h.body)
    _await_launch(calls)
    assert len(calls) == 1, "chat/start must launch exactly one worker"
    recovery, action, pending = _disk_recovery(directory)
    assert pending == "a substantive new task", pending
    assert recovery in ({}, None), (
        "the accepted start re-saved the stale compression recovery record: "
        f"{recovery!r}"
    )
    assert action in (None, ""), (
        f"the accepted start re-saved the stale recommended_recovery_action: {action!r}"
    )
    # The clear must not have been applied by copying the whole stale object
    # over the canonical one: the turn is admitted on the canonical object.
    resident = sessions.get(SID)
    assert resident is not None
    assert getattr(resident, "compression_recovery", None) in ({}, None)
    assert getattr(resident, "recommended_recovery_action", None) in (None, "")
    assert payload["terminal_state"] == "compression_exhausted"


def test_recovery_clear_without_eviction_is_unchanged(store, monkeypatch):
    """Control: with no eviction the clear has always worked; it must keep working."""
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    _stamp_recovery(models, directory)
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))
    _evict_in_gap(models, routes, monkeypatch, evict=False)

    h = _start(routes, calls)

    assert h.status == 200, bytes(h.body)
    _await_launch(calls)
    assert len(calls) == 1
    recovery, action, pending = _disk_recovery(directory)
    assert pending == "a substantive new task", pending
    assert recovery in ({}, None), recovery
    assert action in (None, ""), action


def test_recovery_clear_keeps_the_concurrent_write_that_landed_in_the_gap(store, monkeypatch):
    """Applying the clear must not copy the stale object over concurrent metadata."""
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    _stamp_recovery(models, directory)
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_resolve = routes._get_or_materialize_session
    seen = {}

    def resolve_then_gap(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and "held" not in seen:
            seen["held"] = True
            with models.LOCK:
                sessions.pop(SID, None)
            h = _Handler({"session_id": SID, "title": "New title"})
            routes.handle_post(h, urllib.parse.urlparse("/api/session/rename"))
            assert h.status == 200, bytes(h.body)
        return s
    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)

    h = _start(routes, calls)

    assert h.status == 200, bytes(h.body)
    d = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    assert d["title"] == "New title", d["title"]
    assert d.get("compression_recovery") in ({}, None), d.get("compression_recovery")
    assert d.get("recommended_recovery_action") in (None, ""), d.get("recommended_recovery_action")
    assert d.get("pending_user_message") == "a substantive new task"


def test_rejected_start_restores_recovery_on_the_canonical_object(store, monkeypatch):
    """A refused admission must leave the recovery record on disk, not drop it."""
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    payload = _stamp_recovery(models, directory)
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))
    _evict_in_gap(models, routes, monkeypatch, evict=True)

    # A second stream is already active, so the admission refuses with 409.
    def refuse(s, stream_id):
        s.active_stream_id = "other-stream"

    monkeypatch.setattr(routes, "_active_stream_blocks_chat_start", lambda *a, **k: True)
    real_resolve_under_lock = routes._resolve_session_under_lock

    def resolve_then_hold(sid, outside=None):
        canonical = real_resolve_under_lock(sid, outside)
        if canonical is not None:
            canonical.active_stream_id = "other-stream"
        return canonical
    monkeypatch.setattr(routes, "_resolve_session_under_lock", resolve_then_hold)

    h = _start(routes, calls)

    assert h.status == 409, bytes(h.body)
    assert not calls, "a refused admission must not launch a worker"
    recovery, action, _pending = _disk_recovery(directory)
    assert isinstance(recovery, dict) and recovery, (
        f"the refused start dropped the compression recovery record: {recovery!r}"
    )
    assert recovery.get("terminal_state") == payload["terminal_state"]
    assert action == payload["recommended_action"], action


def test_recovery_clear_reaches_a_materialized_session(store, monkeypatch):
    """The clear must also land when the admission materializes a fresh object.

    The canonical object is loaded from disk inside the lock, so it carries the
    recovery record the outside object never saw cleared.
    """
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    _stamp_recovery(models, directory)
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_resolve = routes._get_or_materialize_session
    seen = {}

    def resolve_then_drop(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and "held" not in seen:
            seen["held"] = True
            # The outside object is dropped outright; the admission must
            # materialize a fresh canonical object from disk.
            with models.LOCK:
                sessions.pop(SID, None)
            seen["outside"] = s
        return s
    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_drop)

    h = _start(routes, calls)

    assert h.status == 200, bytes(h.body)
    _await_launch(calls)
    assert len(calls) == 1
    # The outside object was cleared; the canonical one is the one saved.
    assert getattr(seen["outside"], "compression_recovery", None) in ({}, None)
    recovery, action, pending = _disk_recovery(directory)
    assert pending == "a substantive new task", pending
    assert recovery in ({}, None), recovery
    assert action in (None, ""), action


def test_recovery_clear_copy_does_not_clobber_canonical_metadata(store, monkeypatch):
    """The clear must be a targeted field clear, never a whole-object copy."""
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    _stamp_recovery(models, directory)
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_resolve = routes._get_or_materialize_session
    seen = {}

    def resolve_then_gap(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and "held" not in seen:
            seen["held"] = True
            with models.LOCK:
                sessions.pop(SID, None)
            h = _Handler({"session_id": SID, "text": "half-typed"})
            routes.handle_post(h, urllib.parse.urlparse("/api/session/draft"))
            assert h.status == 200, bytes(h.body)
        return s
    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)

    h = _start(routes, calls)

    assert h.status == 200, bytes(h.body)
    d = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    assert (d.get("composer_draft") or {}).get("text") == "half-typed", d.get("composer_draft")
    assert d.get("compression_recovery") in ({}, None), d.get("compression_recovery")
    assert d.get("recommended_recovery_action") in (None, "")


def test_generic_continuation_still_refuses_while_recovery_is_pending(store, monkeypatch):
    """Control: the pre-lock gate is unchanged -- a generic continuation is refused."""
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    _stamp_recovery(models, directory)
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    h = _start(routes, calls, message="continue")

    assert h.status == 409, bytes(h.body)
    assert not calls
    payload = json.loads(bytes(h.body))
    assert payload.get("type") == "compression_recovery_required", payload
    recovery, action, _pending = _disk_recovery(directory)
    assert isinstance(recovery, dict) and recovery
    assert action == "start_focused_continuation", action


def test_recovery_payload_is_not_mutated_by_the_clear(store, monkeypatch):
    """The restored copy must stay byte-identical to what the handler captured."""
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    payload = _stamp_recovery(models, directory)
    before = copy.deepcopy(payload)
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))
    _evict_in_gap(models, routes, monkeypatch, evict=True)

    h = _start(routes, calls)

    assert h.status == 200, bytes(h.body)
    after, _action, _pending = _disk_recovery(directory)
    assert after in ({}, None), after
    assert payload == before, "the clear must not mutate the captured payload in place"


def test_failed_launch_restores_recovery_on_the_canonical_object(store, monkeypatch):
    """A launch that fails AFTER the intents ran must restore on the admitted object.

    The intents are applied under the lock on the canonical object; when the
    worker launch then raises, the handler restores the recovery record. It has
    to restore onto that same object -- restoring onto the outside-resolved one
    leaves the record the admission cleared (and may have saved) untouched.
    """
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    payload = _stamp_recovery(models, directory)
    calls = []

    # The launch itself fails: Thread.start() raises before any worker runs, so
    # the admission compensates and the handler restores the recovery record.
    # (An exception raised INSIDE the already-started worker thread is a
    # different path -- the launch succeeded -- and is not this contract.)
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_thread = routes.threading.Thread

    class _BoomThread(real_thread):
        def __init__(self, *a, **k):
            if k.get("target") is routes._run_agent_streaming:
                raise RuntimeError("worker launch failed")
            super().__init__(*a, **k)

    monkeypatch.setattr(routes.threading, "Thread", _BoomThread)
    _evict_in_gap(models, routes, monkeypatch, evict=True)

    # A launch failure propagates out of the handler (the route has no 500
    # mapping for it); what matters is the state it leaves behind.
    with pytest.raises(RuntimeError, match="worker launch failed"):
        _start(routes, calls)

    assert not calls, "no worker may run when the launch itself failed"
    recovery, action, _pending = _disk_recovery(directory)
    assert isinstance(recovery, dict) and recovery, (
        f"the failed launch dropped the compression recovery record: {recovery!r}"
    )
    assert recovery.get("terminal_state") == payload["terminal_state"]
    assert action == payload["recommended_action"], action
    # The admitted object is the one the cache holds, and it carries the record.
    resident = sessions.get(SID)
    assert resident is not None
    assert isinstance(getattr(resident, "compression_recovery", None), dict)
    assert getattr(resident, "recommended_recovery_action", None) == payload["recommended_action"]


def test_greptile_p1_failed_launch_with_rename_keeps_the_rename(store, monkeypatch):
    """P1 repro: eviction + rename in the gap, then the launch fails.

    The launch-failure cleanup restores the renamed canonical object; the
    handler's recovery restore must not then save the handler's stale object
    over it and drop the rename.
    """
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    _stamp_recovery(models, directory)
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_thread = routes.threading.Thread

    class _BoomThread(real_thread):
        def __init__(self, *a, **k):
            if k.get("target") is routes._run_agent_streaming:
                raise RuntimeError("worker launch failed")
            super().__init__(*a, **k)

    monkeypatch.setattr(routes.threading, "Thread", _BoomThread)

    real_resolve = routes._get_or_materialize_session
    seen = {}

    def resolve_then_gap(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and "held" not in seen:
            seen["held"] = True
            with models.LOCK:
                sessions.pop(SID, None)
            h = _Handler({"session_id": SID, "title": "New title"})
            routes.handle_post(h, urllib.parse.urlparse("/api/session/rename"))
            assert h.status == 200, bytes(h.body)
        return s
    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)

    with pytest.raises(RuntimeError, match="worker launch failed"):
        _start(routes, calls)

    d = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    assert d["title"] == "New title", (
        f"the failed launch's recovery restore dropped the concurrent rename: {d['title']!r}"
    )
    assert isinstance(d.get("compression_recovery"), dict) and d["compression_recovery"], (
        f"the failed launch dropped the recovery record: {d.get('compression_recovery')!r}"
    )
