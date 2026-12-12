"""Regression tests for #9568 — ``GET /api/session/status`` 404'd for
state.db-only CLI/Desktop/gateway sessions.

A CLI/Desktop/gateway conversation (``local-<64hex>``) that lives only in
``state.db`` has no WebUI sidecar. ``GET /api/session`` serves it through the
shared foreign-session synthesizer, but ``GET /api/session/status`` called
``get_session(metadata_only=True)``, hit the sidecar-only ``KeyError`` branch,
and answered 404. With no ``active_stream_id`` reaching the hidden-tab poller,
a background tab could never attach its renderer to a server-initiated turn.

These tests exercise the real route (``routes.handle_get``) with the real
``get_session`` resolver — only the disk sources are stubbed:
``Session.load_metadata_only`` (no sidecar), the CLI metadata lookup, the
state.db message read, and the state.db path. No double simulates the fix
itself, so the pre-fix handler answers 404 and the assertions below fail.

The three negative contracts are pinned too:

* unknown sid -> 404 (self-heal);
* foreign session owned by a KNOWN other profile -> 409 (#5419);
* deleted WebUI session (index marks ``was_webui``) -> 404 (#2782).
"""
from __future__ import annotations

import io
import json
from urllib.parse import urlparse

import pytest

import api.models as models
import api.routes as routes
from api.models import Session


_SID = "local-" + "a" * 64


class _FakeHandler:
    """Minimal request handler for the route (same shape as #2157's)."""

    def __init__(self):
        self.status = None
        self.headers = {"Accept-Encoding": "identity"}
        self.wfile = io.BytesIO()
        self.path = "/api/session/status"
        self.command = "GET"
        self.client_address = ("127.0.0.1", 0)
        self.requestline = "GET /api/session/status HTTP/1.1"

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.headers[key] = value

    def end_headers(self):
        pass

    def json_body(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def _status(handler, sid=_SID):
    handled = routes.handle_get(
        handler,
        urlparse(f"http://example.test/api/session/status?session_id={sid}"),
    )
    assert handled is not False, "route did not match /api/session/status"
    assert handler.status is not None
    return handler.status, handler.json_body()


@pytest.fixture
def sidecarless_env(monkeypatch, tmp_path):
    """Wire the route to a session that exists ONLY in state.db.

    * the real ``get_session`` resolver finds no sidecar
      (``Session.load_metadata_only`` returns None, as it does for an absent
      file);
    * the CLI metadata lookup reports the row;
    * state.db message read returns the transcript;
    * the index file does not mark the id as a deleted WebUI session.
    """

    def no_sidecar(cls, _sid, **_kwargs):
        return None

    messages = [
        {"role": "user", "content": "hello from the CLI"},
        {"role": "assistant", "content": "hi from the agent"},
        {"role": "user", "content": "third turn"},
    ]
    cli_meta = {
        "session_id": _SID,
        "profile": "default",
        "title": "CLI Session",
        "model": "openai/gpt-5.4-mini",
        "workspace": str(tmp_path / "workspace"),
        "source_tag": "cli",
        "raw_source": "cli",
        "created_at": 1_760_000_000,
        "updated_at": 1_760_000_100,
    }

    monkeypatch.setattr(Session, "load_metadata_only", classmethod(no_sidecar))
    monkeypatch.setattr(
        routes, "_lookup_cli_session_metadata",
        lambda _sid, **_kwargs: dict(cli_meta),
    )
    monkeypatch.setattr(
        routes, "get_cli_session_messages",
        lambda _sid, **_kwargs: [dict(m) for m in messages],
    )
    # No real state.db: inside _claim_or_synthesize_cli_session the source
    # column probe is skipped and cli_meta's tags drive the claim gate.
    monkeypatch.setattr(
        models, "_active_state_db_path",
        lambda: tmp_path / "no-state.db",
    )
    # Not in the WebUI session index -> not a deleted WebUI session (#2782).
    monkeypatch.setattr(
        routes, "SESSION_INDEX_FILE",
        tmp_path / "session-index.json",
    )
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")

    return {"cli_meta": cli_meta, "messages": messages}


# -- Positive: state.db-only session resolves instead of 404 -----------------

def test_status_serves_sidecarless_state_db_session(monkeypatch, tmp_path, sidecarless_env):
    handler = _FakeHandler()
    status, payload = _status(handler)

    assert status == 200, payload
    assert payload["session_id"] == _SID
    # Real message count from state.db, not a synthesized 0.
    assert payload["message_count"] == len(sidecarless_env["messages"])
    assert payload["visible_message_count"] == len(sidecarless_env["messages"])
    assert payload["title"] == "CLI Session"
    assert payload["profile"] == "default"
    # Same payload shape as the sidecar branch.
    for key in ("hermes_home", "workspace", "created_at", "updated_at",
                "agent_running", "active_stream_id", "input_tokens",
                "output_tokens", "total_tokens", "estimated_cost"):
        assert key in payload, key
    # No live stream for a state.db-only row: the id is never invented.
    assert payload["active_stream_id"] is None
    assert payload["agent_running"] is False


def test_status_surfaces_live_stream_for_sidecarless_session(
    monkeypatch, tmp_path, sidecarless_env
):
    """A live stream on the synthesized session must reach the poller.

    The hidden-tab poller only attaches when ``active_stream_id`` is present;
    the synthesized branch must use the same live-stream check as the sidecar
    branch, and derive ``agent_running`` from it rather than inventing it.
    """
    import api.session_ops as session_ops

    monkeypatch.setattr(
        session_ops,
        "_live_active_stream_id",
        lambda _s: "stream-live-9568",
    )

    handler = _FakeHandler()
    status, payload = _status(handler)

    assert status == 200, payload
    assert payload["session_id"] == _SID
    assert payload["active_stream_id"] == "stream-live-9568"
    assert payload["agent_running"] is True


def test_status_and_content_agree_on_sidecarless_session(monkeypatch, tmp_path, sidecarless_env):
    """Both endpoints resolve the same conversation at the same boundary."""
    handler = _FakeHandler()
    status, payload = _status(handler)
    assert status == 200, payload

    # Content route over the same stubbed sources.
    content_handler = _FakeHandler()
    routes.handle_get(
        content_handler,
        urlparse(f"http://example.test/api/session?session_id={_SID}&messages=0"),
    )
    assert content_handler.status == 200
    content = content_handler.json_body()["session"]
    assert content["session_id"] == payload["session_id"]
    assert content["message_count"] == payload["message_count"]


# -- Negative contracts ------------------------------------------------------

def test_status_unknown_sid_stays_404(monkeypatch, tmp_path):
    monkeypatch.setattr(
        Session, "load_metadata_only",
        classmethod(lambda cls, _sid, **_kwargs: None),
    )
    monkeypatch.setattr(
        routes, "_lookup_cli_session_metadata",
        lambda _sid, **_kwargs: {},
    )
    monkeypatch.setattr(
        routes, "get_cli_session_messages",
        lambda _sid, **_kwargs: [],
    )
    monkeypatch.setattr(
        models, "_active_state_db_path",
        lambda: tmp_path / "no-state.db",
    )
    monkeypatch.setattr(
        routes, "SESSION_INDEX_FILE",
        tmp_path / "session-index.json",
    )
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")

    handler = _FakeHandler()
    status, payload = _status(handler, sid="local-" + "f" * 64)
    assert status == 404, payload
    assert payload.get("error")


def test_status_foreign_session_other_profile_is_409(monkeypatch, tmp_path, sidecarless_env):
    monkeypatch.setattr(
        routes, "_lookup_cli_session_metadata",
        lambda _sid, **_kwargs: dict(sidecarless_env["cli_meta"], profile="research"),
    )
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")

    handler = _FakeHandler()
    status, payload = _status(handler)
    assert status == 409, payload
    assert payload["code"] == "session_profile_mismatch"
    assert payload["profile"] == "research"


def test_status_deleted_webui_session_is_404(monkeypatch, tmp_path, sidecarless_env):
    index = tmp_path / "session-index.json"
    index.write_text(
        json.dumps([
            {"session_id": _SID, "source_tag": "webui", "title": "Gone"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", index)

    handler = _FakeHandler()
    status, payload = _status(handler)
    assert status == 404, payload
    assert payload.get("error")
