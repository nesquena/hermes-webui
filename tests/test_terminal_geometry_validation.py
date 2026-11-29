"""Malformed embedded-terminal geometry is a 400, not a 500 (input validation)."""

import io
import json
from types import SimpleNamespace

import pytest

import api.routes as routes
import api.terminal as terminal


class _RouteHandler:
    def __init__(self):
        self.headers = {}
        self.client_address = ("127.0.0.1", 12345)
        self.wfile = io.BytesIO()
        self.responses = []

    def send_response(self, status):
        self.responses.append(status)

    def send_header(self, _name, _value):
        pass

    def end_headers(self):
        pass

    def payload(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


MALFORMED = ["abc", "12.5", float("inf"), float("nan"), {"a": 1}, [30], True]


@pytest.fixture
def calls(monkeypatch, tmp_path):
    recorded = []
    monkeypatch.setattr(routes, "_embedded_terminal_gate_allows", lambda _h: True)
    monkeypatch.setattr(routes, "get_session", lambda sid: SimpleNamespace(session_id=sid, workspace=str(tmp_path), profile=None))
    monkeypatch.setattr(routes, "get_config", lambda: {"terminal": {"backend": "local"}})
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda ws, profile=None: tmp_path)

    def fake_start(sid, workspace, rows=24, cols=80, restart=False):
        recorded.append(("start", rows, cols))
        return SimpleNamespace(workspace=str(workspace), is_alive=lambda: True)

    monkeypatch.setattr(terminal, "start_terminal", fake_start)
    monkeypatch.setattr(terminal, "resize_terminal", lambda sid, rows, cols: recorded.append(("resize", rows, cols)))
    return recorded


@pytest.mark.parametrize("route", [routes._handle_terminal_start, routes._handle_terminal_resize])
@pytest.mark.parametrize("field", ["rows", "cols"])
@pytest.mark.parametrize("value", MALFORMED, ids=repr)
def test_malformed_terminal_geometry_is_rejected_with_400(calls, route, field, value):
    body = {"session_id": "s1", "rows": 30, "cols": 100, field: value}
    handler = _RouteHandler()
    route(handler, body)
    assert handler.responses == [400]
    assert handler.payload() == {"error": f"{field} must be an integer"}
    assert calls == []


@pytest.mark.parametrize("route,kind", [(routes._handle_terminal_start, "start"), (routes._handle_terminal_resize, "resize")])
def test_valid_terminal_geometry_still_reaches_the_terminal(calls, route, kind):
    for rows, cols, expected in [
        (30, 100, (30, 100)),
        ("40", " 120 ", (40, 120)),
        (33.0, 90.7, (33, 90)),
        (None, None, (24, 80)),
        (0, "", (24, 80)),
    ]:
        handler = _RouteHandler()
        route(handler, {"session_id": "s1", "rows": rows, "cols": cols})
        assert handler.responses == [200]
        assert calls[-1] == (kind, *expected)
