"""POST /api/chat/start retags an empty chat to the requested profile.

The handler resolves the session outside the session lock, retags it (profile
claim), and later the admission re-resolves the canonical object under that
lock. If the LRU evicted the outside object in between, the canonical object
loaded from disk still carries the previous owner -- saving it reverts the
retag. The claim must travel as an admission intent applied to the canonical
object, exactly like the explicit-pick signature.

Real code: _handle_chat_start, _retag_empty_session_profile, the session store
(Session.save / Session.load) and the admission re-resolve. Stand-ins: CSRF,
the worker launch (captured, never run), and the cache cap.
"""
import io
import json
from collections import OrderedDict

import pytest

SID = "conv-retag"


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
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "beta")
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "beta")
    monkeypatch.setattr(routes, "_check_csrf", lambda handler: True)
    monkeypatch.setattr(config, "get_sessions_cache_max", lambda *a, **k: 1)
    s = models.Session(session_id=SID, title="Untitled", profile="alpha")
    s.messages = []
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


def _disk_profile(directory):
    data = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    return data.get("profile")


@pytest.mark.parametrize("evicted", [True, False], ids=["evicted-in-gap", "resident"])
def test_chat_start_retag_reaches_the_persisted_session(store, monkeypatch, evicted):
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_resolve = routes._get_or_materialize_session

    def resolve_then_gap(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and evicted:
            # LRU eviction (cap 1): the outside object leaves the cache before
            # admission re-resolves the canonical one under the session lock.
            sessions.pop(sid, None)
        return s

    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)

    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": "hello", "profile": "beta"})
    assert h.status == 200, bytes(h.body)
    assert _disk_profile(directory) == "beta", (
        "the requested profile claim was lost: the persisted session reverted to "
        f"{_disk_profile(directory)!r}"
    )


@pytest.mark.parametrize("evicted", [True, False], ids=["evicted-in-gap", "resident"])
@pytest.mark.parametrize(
    "blocker",
    ["pending_user_message", "pinned"],
    ids=["concurrent-writer-pending", "concurrent-writer-pinned"],
)
def test_chat_start_refuses_retag_when_session_becomes_nonempty_or_pinned(
    store, monkeypatch, evicted, blocker
):
    """A concurrent writer filling/pinning the session after the eligibility
    check must refuse the retag (409) instead of overwriting the owner.

    The handler retags the outside object, then the admission re-resolves the
    canonical object under the session lock and re-applies the claim. Between
    the two, a concurrent writer can write a pending message or pin the
    session: the re-apply must re-run the emptiness/pin checks under the lock
    (no same_owner short-circuit -- with no eviction the admitted object IS
    the outside one, already carrying the new profile) and refuse, leaving the
    persisted owner, the canonical object and the pending message untouched.
    """
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_resolve = routes._get_or_materialize_session

    def resolve_then_gap(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and evicted:
            # LRU eviction (cap 1): the outside object leaves the cache before
            # admission re-resolves the canonical one under the session lock.
            sessions.pop(sid, None)
        return s

    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)

    injected = {}
    real_under_lock = routes._resolve_session_under_lock

    def resolve_under_lock_then_blocker(sid, outside=None):
        canonical = real_under_lock(sid, outside)
        if sid == SID and not injected:
            injected["done"] = True
            if blocker == "pending_user_message":
                canonical.pending_user_message = "concurrent writer prompt"
            else:
                canonical.pinned = True
        return canonical

    monkeypatch.setattr(routes, "_resolve_session_under_lock", resolve_under_lock_then_blocker)

    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": "hello", "profile": "beta"})
    assert h.status == 409, bytes(h.body)
    assert b"session_profile_mismatch" in bytes(h.body), bytes(h.body)
    assert _disk_profile(directory) == "alpha", (
        "the retag overwrote a session a concurrent writer had just filled/pinned: "
        f"persisted profile is {_disk_profile(directory)!r}"
    )
    # The canonical object must not carry the lock-outside retag residue.
    resident = sessions.get(SID)
    if resident is not None:
        assert getattr(resident, "profile", None) == "alpha", (
            f"canonical profile is {getattr(resident, 'profile', None)!r}, not alpha"
        )
    assert calls == [], "a turn worker was launched for a refused retag"
    if blocker == "pending_user_message":
        if resident is not None:
            assert getattr(resident, "pending_user_message", None) == "concurrent writer prompt", (
                "the refused turn overwrote the concurrent writer's pending message"
            )
        disk = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
        assert disk.get("pending_user_message") != "hello", (
            "the refused turn's message leaked into the persisted pending state"
        )


@pytest.mark.parametrize("evicted", [True, False], ids=["evicted-in-gap", "resident"])
def test_chat_start_refusal_restores_a_session_pinned_in_the_gap(store, monkeypatch, evicted):
    """A pin save in the gap must not make the refused profile stick.

    The retag changes the in-cache profile before admission. A concurrent pin
    (``Session.save`` from ``/api/session/pin``) persists that transient
    profile to the sidecar, so "sidecar already carries the requested owner"
    is not evidence of another start's admitted claim here: a refused start
    must still restore the previous owner instead of moving a pinned session.
    """
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_resolve = routes._get_or_materialize_session

    def resolve_then_gap(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and evicted:
            sessions.pop(sid, None)
        return s

    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)

    injected = {}
    real_under_lock = routes._resolve_session_under_lock

    def resolve_under_lock_then_pin(sid, outside=None):
        canonical = real_under_lock(sid, outside)
        if sid == SID and not injected:
            injected["done"] = True
            canonical.pinned = True
            # Session.save carries the in-cache profile to the sidecar: the
            # disk now says ``beta`` although the start is refused.
            canonical.save(touch_updated_at=False)
        return canonical

    monkeypatch.setattr(routes, "_resolve_session_under_lock", resolve_under_lock_then_pin)

    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": "hello", "profile": "beta"})
    assert h.status == 409, bytes(h.body)
    assert _disk_profile(directory) == "alpha", (
        "the pin save persisted the refused retag's profile into the sidecar: "
        f"persisted profile is {_disk_profile(directory)!r}"
    )
    resident = sessions.get(SID)
    if resident is not None:
        assert getattr(resident, "profile", None) == "alpha", (
            f"canonical profile is {getattr(resident, 'profile', None)!r}, not alpha"
        )
    assert calls == [], "a turn worker was launched for a refused retag"


@pytest.mark.parametrize("evicted", [True, False], ids=["evicted-in-gap", "resident"])
def test_chat_start_preserves_a_concurrent_owner_claim(store, monkeypatch, evicted):
    """A third-party profile claim in the resolve/admission gap must win.

    The requested retag is allowed to fail closed on the repaired head, but it
    must never replace the concurrent writer's owner. Frozen master admits the
    turn and preserves that owner, so the assertion deliberately checks the
    ownership invariant rather than requiring the new refusal status.
    """
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))
    real_retag = routes._retag_empty_session_profile
    injected = {}

    def retag_then_concurrent_claim(session, requested_profile):
        result = real_retag(session, requested_profile)
        if session.session_id == SID and result[1] == "retagged" and not injected:
            injected["done"] = True
            session.profile = "gamma"
            session.save(touch_updated_at=False)
            if evicted:
                sessions.pop(SID, None)
        return result

    monkeypatch.setattr(routes, "_retag_empty_session_profile", retag_then_concurrent_claim)

    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": "hello", "profile": "beta"})

    assert _disk_profile(directory) == "gamma", (
        "chat/start overwrote the concurrent owner claim: "
        f"status={h.status}, persisted profile={_disk_profile(directory)!r}"
    )
    resident = sessions.get(SID)
    if resident is not None:
        assert getattr(resident, "profile", None) == "gamma"
    if h.status is not None and int(h.status) >= 400:
        assert calls == [], "a worker was launched for the refused retag"


@pytest.mark.parametrize("evicted", [True, False], ids=["evicted-in-gap", "resident"])
def test_chat_start_external_refusal_leaves_no_retag_residue(store, monkeypatch, evicted):
    """A retag refused after the session turns external must not stay persisted.

    The concurrent writer saves the lock-outside retag along with its external
    marker. If admission then refuses, the repair must restore the previous
    owner; frozen master has no refusal branch and remains a valid control.
    """
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))
    real_retag = routes._retag_empty_session_profile
    injected = {}

    def retag_then_externalise(session, requested_profile):
        result = real_retag(session, requested_profile)
        if session.session_id == SID and result[1] == "retagged" and not injected:
            injected["done"] = True
            session.raw_source = "cli"
            session.save(touch_updated_at=False)
            if evicted:
                sessions.pop(SID, None)
        return result

    monkeypatch.setattr(routes, "_retag_empty_session_profile", retag_then_externalise)

    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": "hello", "profile": "beta"})

    if h.status is not None and int(h.status) >= 400:
        assert _disk_profile(directory) == "alpha", (
            "a refused retag left its lock-outside profile on disk: "
            f"status={h.status}, persisted profile={_disk_profile(directory)!r}"
        )
        resident = sessions.get(SID)
        if resident is not None:
            assert getattr(resident, "profile", None) == "alpha"
        assert calls == [], "a worker was launched for the refused external retag"


@pytest.mark.parametrize("evicted", [True, False], ids=["evicted-in-gap", "resident"])
def test_chat_start_refusal_does_not_revert_an_other_starts_admitted_claim(store, monkeypatch, evicted):
    """Two starts claim the same empty session for the same profile (beta).

    The first start's admitted claim saves the first turn under beta; the
    second, refused start must not mistake that matching profile for its own
    lock-outside write and save the conversation back under the old profile
    (alpha) (#9418 review).
    """
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))
    real_retag = routes._retag_empty_session_profile
    injected = {}

    def retag_then_competing_start(session, requested_profile):
        result = real_retag(session, requested_profile)
        if session.session_id == SID and result[1] == "retagged" and not injected:
            injected["done"] = True
            # The competing start claims the same profile and saves its first
            # turn (pending state) under beta.
            h_other = _Handler()
            routes._handle_chat_start(
                h_other, {"session_id": SID, "message": "first", "profile": "beta"}
            )
            assert h_other.status == 200, bytes(h_other.body)
            # The competing start's turn ran to completion: its stream is gone
            # and the first turn is in the transcript, saved under beta.
            canonical = sessions.get(SID) or routes._resolve_session_under_lock(SID)
            canonical.active_stream_id = None
            canonical.pending_user_message = None
            canonical.messages = [{"role": "user", "content": "first"}]
            canonical.save(touch_updated_at=False)
            assert _disk_profile(directory) == "beta"
            if evicted:
                sessions.pop(SID, None)
        return result

    monkeypatch.setattr(routes, "_retag_empty_session_profile", retag_then_competing_start)

    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": "second", "profile": "beta"})

    assert int(h.status) >= 400, "the second start should have been refused"
    assert _disk_profile(directory) == "beta", (
        "a refused start reverted the conversation to the old profile after another "
        f"start had already saved its first turn: persisted profile is {_disk_profile(directory)!r}"
    )
