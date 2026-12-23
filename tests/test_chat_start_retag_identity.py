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
    yield directory, sessions
    config.SESSION_AGENT_CACHE.clear()
    routes._session_list_cache_clear()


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
