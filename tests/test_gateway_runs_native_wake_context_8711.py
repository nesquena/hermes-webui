"""Gateway Runs follow-up must include a native completion visible through reconciliation (#8711)."""
from collections import OrderedDict
import copy
import io
import json

import pytest

import api.gateway_chat as gateway_chat
import api.models as models
import api.streaming as streaming
from api.config import STREAMS, STREAMS_LOCK, create_stream_channel
from api.models import new_session

_REAL_OPEN_EVENTS = gateway_chat._open_gateway_run_events


@pytest.fixture
def isolated_sessions(tmp_path, monkeypatch):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(models, "SESSIONS", OrderedDict())
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")
    monkeypatch.setenv("HERMES_WEBUI_GATEWAY_USE_RUNS_API", "1")
    monkeypatch.setenv("HERMES_WEBUI_GATEWAY_BASE_URL", "http://gateway.local")
    monkeypatch.setattr(gateway_chat, "_gateway_reasoning_effort_for_request", lambda *a, **k: None)
    monkeypatch.setattr(streaming, "_load_webui_prefill_context", lambda cfg: {
        "status": "not_configured", "source": "none", "label": "", "message_count": 0, "messages": [],
    })
    monkeypatch.setattr(streaming, "_prefill_messages_with_webui_context", lambda ctx, cfg: [])
    return session_dir


def _post_body_of_next_turn(session, monkeypatch, native_rows, prompt="next", stream_id="stream-next", output="ok"):
    captured = {}

    def fake_urlopen(req, timeout=None):
        if req.get_method() == "POST":
            captured["body"] = json.loads(req.data.decode("utf-8"))
            live = models.SESSIONS.get(session.session_id, session)
            captured["context_at_admission"] = copy.deepcopy(live.context_messages)
            return io.BytesIO(b'{"run_id":"run_next"}')
        return io.BytesIO(
            b'data: {"event":"run.completed","output":' + json.dumps(output).encode() + b'}\n'
            b"data: [DONE]\n"
        )

    reader = native_rows if callable(native_rows) else (lambda *a, **k: [dict(row) for row in native_rows])
    monkeypatch.setattr(models, "get_state_db_session_messages", reader)
    monkeypatch.setattr(gateway_chat, "gateway_supports_approval", lambda *a, **k: True)
    monkeypatch.setattr(gateway_chat.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(gateway_chat, "_open_gateway_run_events", _REAL_OPEN_EVENTS)
    session.active_stream_id = stream_id
    session.pending_user_message = prompt
    session.pending_attachments = []
    session.pending_started_at = 300.0
    session.save()
    with STREAMS_LOCK:
        STREAMS[stream_id] = create_stream_channel()
    gateway_chat._run_gateway_chat_streaming(session.session_id, prompt, "test-model", "/tmp", stream_id, [])
    return captured


def test_runs_follow_up_includes_native_wake_completion(isolated_sessions, monkeypatch):
    """A native completion appended to state.db after the idle sidecar reaches the next Runs body."""
    s = new_session()
    s.messages = [
        {"role": "user", "content": "start work", "timestamp": 100},
        {"role": "assistant", "content": "started", "timestamp": 101},
    ]
    s.context_messages = [dict(m) for m in s.messages]
    native_rows = [
        {"role": "user", "content": "start work", "timestamp": 100},
        {"role": "assistant", "content": "started", "timestamp": 101},
        {"role": "user", "content": "[native wake notification]", "timestamp": 200},
        {"role": "assistant", "content": "NATIVE-WAKE-DONE", "timestamp": 201},
    ]

    body = _post_body_of_next_turn(s, monkeypatch, native_rows)["body"]

    contents = [m["content"] for m in body["conversation_history"]]
    assert "NATIVE-WAKE-DONE" in contents
    assert contents[:2] == ["start work", "started"]


def test_runs_follow_up_leaves_accepted_context_rows_unmutated(isolated_sessions, monkeypatch):
    """Reconciling a field-bearing native prefix must not enrich the sidecar's accepted rows."""
    s = new_session()
    first_user = {"role": "user", "content": "start work", "timestamp": 100}
    first_reply = {"role": "assistant", "content": "started", "timestamp": 101}
    s.messages = [first_user, first_reply]
    s.context_messages = [first_user, first_reply]
    before = [dict(m) for m in s.context_messages]
    native_rows = [
        {"role": "user", "content": "start work", "timestamp": 100,
         "api_content": "start work [expanded]", "_state_db_row_id": 101},
        {"role": "assistant", "content": "started", "timestamp": 101, "_state_db_row_id": 102},
        {"role": "user", "content": "[native wake notification]", "timestamp": 200, "_state_db_row_id": 103},
        {"role": "assistant", "content": "NATIVE-WAKE-DONE", "timestamp": 201, "_state_db_row_id": 104},
    ]
    captured = _post_body_of_next_turn(s, monkeypatch, native_rows)
    body = captured["body"]

    assert "NATIVE-WAKE-DONE" in [m["content"] for m in body["conversation_history"]]
    assert captured["context_at_admission"][:2] == before
    assert "api_content" not in captured["context_at_admission"][0]
    # The request snapshot is never written back: the saved context is the
    # accepted rows plus this turn, with no native rows or row-id markers.
    # (The existing done-payload reconciliation still attaches state.db
    # ``api_content`` to the accepted row, as it does without this fix.)
    live = models.SESSIONS.get(s.session_id, s)
    saved = json.loads((models.SESSION_DIR / f"{s.session_id}.json").read_text())
    for context in (live.context_messages, saved["context_messages"]):
        assert [(m["role"], m["content"], m["timestamp"]) for m in context[:2]] == [
            (m["role"], m["content"], m["timestamp"]) for m in before
        ]
        assert [m["content"] for m in context[2:]] == ["next", "ok"]
        assert not any("_state_db_row_id" in m for m in context)


def test_runs_follow_up_reads_state_db_under_the_session_profile(isolated_sessions, monkeypatch):
    """The native rows are read from the session's own profile."""
    s = new_session()
    s.profile = "work"
    s.messages = [
        {"role": "user", "content": "start work", "timestamp": 100},
        {"role": "assistant", "content": "started", "timestamp": 101},
    ]
    s.context_messages = [dict(m) for m in s.messages]
    native_rows = s.messages + [{"role": "assistant", "content": "NATIVE-WAKE-DONE", "timestamp": 201}]
    profiles_seen = []

    def profile_reader(*args, **kwargs):
        profiles_seen.append(kwargs.get("profile"))
        return [dict(row) for row in native_rows]

    body = _post_body_of_next_turn(s, monkeypatch, profile_reader)["body"]

    assert "NATIVE-WAKE-DONE" in [m["content"] for m in body["conversation_history"]]
    assert "work" in profiles_seen


def test_cleared_session_keeps_the_empty_history_sentinel(isolated_sessions, monkeypatch):
    """/clear's empty context must not resurrect native rows into the request."""
    s = new_session()
    s.messages = []
    s.context_messages = []
    s.truncation_watermark = 0.0
    native_rows = [
        {"role": "user", "content": "deleted", "timestamp": 100},
        {"role": "assistant", "content": "DELETED-REPLY", "timestamp": 101},
    ]

    body = _post_body_of_next_turn(s, monkeypatch, native_rows)["body"]

    assert body["conversation_history"] == [{"role": "user", "content": "No earlier conversation turns."}]


def test_request_view_keeps_rows_shared_between_messages_and_context(isolated_sessions, monkeypatch):
    """Detached view rows stay aliased across messages/context_messages and never alias the sidecar."""
    s = new_session()
    first_user = {"role": "user", "content": "start work", "timestamp": 100}
    first_reply = {"role": "assistant", "content": "started", "timestamp": 101}
    s.messages = [first_user, first_reply]
    s.context_messages = [first_user, first_reply]
    native_rows = [
        dict(first_user), dict(first_reply),
        {"role": "assistant", "content": "NATIVE-WAKE-DONE", "timestamp": 201},
    ]
    views = []
    original = models.reconciled_state_db_messages_for_session

    def spy(session, **kwargs):
        views.append((session, list(session.messages), list(session.context_messages)))
        return original(session, **kwargs)

    monkeypatch.setattr(models, "reconciled_state_db_messages_for_session", spy)
    _post_body_of_next_turn(s, monkeypatch, native_rows)

    view, view_messages, view_context = views[0]
    assert view is not s
    for display_row, context_row, sidecar_row in zip(view_messages, view_context, (first_user, first_reply), strict=True):
        assert display_row is context_row
        assert context_row is not sidecar_row
        assert context_row == sidecar_row


def test_fork_with_partial_native_prefix_keeps_the_rich_webui_prefix(isolated_sessions, monkeypatch):
    """A fork whose fresh state.db holds only part of its WebUI prefix still sends the whole prefix in order."""
    s = new_session()
    s.messages = [
        {"role": "user", "content": "parent question", "timestamp": 100},
        {"role": "assistant", "content": "parent answer", "timestamp": 101},
        {"role": "user", "content": "fork question", "timestamp": 150},
        {"role": "assistant", "content": "fork answer", "timestamp": 151},
    ]
    s.context_messages = [dict(m) for m in s.messages]
    native_rows = [
        {"role": "user", "content": "fork question", "timestamp": 150},
        {"role": "assistant", "content": "fork answer", "timestamp": 151},
        {"role": "user", "content": "[native wake notification]", "timestamp": 200},
        {"role": "assistant", "content": "NATIVE-WAKE-DONE", "timestamp": 201},
    ]

    body = _post_body_of_next_turn(s, monkeypatch, native_rows)["body"]

    assert [m["content"] for m in body["conversation_history"]] == [
        "parent question", "parent answer", "fork question", "fork answer",
        "[native wake notification]", "NATIVE-WAKE-DONE",
    ]
