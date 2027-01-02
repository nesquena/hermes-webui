"""Route-level regressions for deleting unsaved and repeated steers."""

from contextlib import nullcontext
from types import SimpleNamespace

import api.routes as routes


class _Session:
    def __init__(self, messages):
        self.messages = list(messages)
        self.deleted_steers = []

    def save(self):
        pass

    def compact(self):
        return {}


def _post_delete(monkeypatch, session, body):
    monkeypatch.setattr(routes.RequestDiagnostics, "maybe_start", lambda *a, **k: None)
    monkeypatch.setattr(routes, "_check_csrf", lambda handler: True)
    monkeypatch.setattr(routes, "_handle_extension_sidecar_proxy", lambda *a, **k: False)
    monkeypatch.setattr(routes, "_guard_request_session_visibility", lambda *a, **k: True)
    monkeypatch.setattr(routes, "read_body", lambda handler: body)
    monkeypatch.setattr(routes, "get_session", lambda sid: session)
    monkeypatch.setattr(routes, "_resolve_session_under_lock", lambda sid, current: current)
    monkeypatch.setattr(routes, "_get_session_agent_lock", lambda sid: nullcontext())
    monkeypatch.setattr(routes, "_session_is_subagent_view_only", lambda sid: False)
    monkeypatch.setattr(routes, "_publish_saved_session", lambda *a, **k: None)
    monkeypatch.setattr(routes, "public_session_projection", lambda value: value)

    def respond(handler, payload, status=200, **kwargs):
        handler.status = status
        handler.payload = payload
        return True

    def fail(handler, message, status=400, **kwargs):
        handler.status = status
        handler.payload = {"error": message}
        return True

    monkeypatch.setattr(routes, "j", respond)
    monkeypatch.setattr(routes, "bad", fail)
    handler = SimpleNamespace()
    handled = routes.handle_post(
        handler, SimpleNamespace(path="/api/session/delete-steer")
    )
    assert handled is True
    return handler


def test_delete_unsaved_steer_does_not_remove_completed_duplicate(monkeypatch):
    older = {
        "role": "user", "content": "continue", "display_kind": "steer",
        "session_id": "sess-1", "steer_id": "old", "timestamp": 1,
    }
    session = _Session([older])
    response = _post_delete(
        monkeypatch,
        session,
        {"session_id": "sess-1", "text": "continue", "steer_id": "new"},
    )
    assert response.status == 200, response.payload
    assert response.payload["removed"] == 0, response.payload
    assert session.messages == [older], session.messages
    assert session.deleted_steers == ["sess-1:new"], session.deleted_steers


def test_delete_retry_does_not_remove_next_older_duplicate(monkeypatch):
    older = {
        "role": "user", "content": "continue", "display_kind": "steer",
        "session_id": "sess-1", "steer_id": "old", "timestamp": 1,
    }
    pending = {
        "role": "user", "content": "continue", "display_kind": "steer",
        "session_id": "sess-1", "steer_id": "new", "timestamp": 2,
    }
    session = _Session([older, pending])
    body = {"session_id": "sess-1", "text": "continue", "steer_id": "new"}
    first = _post_delete(monkeypatch, session, body)
    assert first.payload["removed"] == 1, first.payload
    assert session.messages == [older], session.messages

    second = _post_delete(monkeypatch, session, body)
    assert second.payload["removed"] == 0, second.payload
    assert session.messages == [older], session.messages
