"""Route-level tests: foreign (CLI/TUI/Desktop) sessions honour msg_limit (#6491).

``GET /api/session`` serves foreign sessions from the ``except KeyError`` arm
of the handler (no WebUI sidecar). That branch used to return the full
synthesized transcript on every load: it ignored ``msg_limit``/``msg_before``,
never bounded large tool-result payloads via ``_messages_for_limited_payload``
and omitted ``_messages_truncated`` / ``_messages_offset`` / ``_msg_limit_max``,
so the frontend's "Load earlier messages" affordance never appeared.

Contract pinned here (matching the native WebUI path and master's foreign
branch):

* a limited window returns the tail page, ``_messages_offset`` is the index of
  the first returned row, ``message_count`` stays the full count, and
  ``_messages_truncated`` is true when the cursor is above zero;
* ``msg_before`` pages older windows with the same cursor semantics;
* a limited window bounds oversized tool-result rows
  (``_content_truncated`` + preview), while an unbounded request leaves them intact;
* ``?messages=0`` keeps the legacy full-transcript foreign shape and still
  attaches ``todo_state``;
* ``todo_state`` is derived from the full transcript even when the latest todo
  write sits outside the returned window.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import api.routes as routes
from api.models import Session

FOREIGN_SID = "cli_6491_foreign_route_session"
BIG_TOOL_CHARS = 6000
FULL_MESSAGE_COUNT = 12


def _foreign_row():
    """A row shaped like a CLI/foreign sidebar entry (no WebUI sidecar)."""
    return {
        "session_id": FOREIGN_SID,
        "title": "Foreign CLI transcript",
        "workspace": "/home/user/project",
        "model": "cli-model",
        "message_count": FULL_MESSAGE_COUNT,
        "created_at": 1.0,
        "updated_at": 2.0,
        "last_message_at": 2.0,
        "pinned": False,
        "archived": False,
        "project_id": None,
        "profile": None,
        "source_tag": "cli",
        "raw_source": "cli",
        "session_source": "cli",
        "source_label": "CLI",
        "is_cli_session": True,
        "read_only": True,
    }


def _foreign_messages():
    todo_payload = {
        "todos": [
            {
                "id": "t1",
                "content": "ship foreign paging",
                "status": "in_progress",
            }
        ],
        "summary": {
            "total": 1,
            "pending": 0,
            "in_progress": 1,
            "completed": 0,
            "cancelled": 0,
        },
    }
    return [
        {"role": "user", "content": "start the plan"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_todo_1",
                    "type": "function",
                    "function": {"name": "todo", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_todo_1",
            "name": "todo",
            "content": json.dumps(todo_payload),
        },
        {"role": "assistant", "content": "working"},
        {"role": "user", "content": "m4"},
        {"role": "assistant", "content": "m5"},
        {"role": "user", "content": "m6"},
        {"role": "assistant", "content": "m7"},
        {"role": "user", "content": "m8"},
        {
            "role": "assistant",
            "content": "m9",
            "tool_calls": [
                {
                    "id": "call_big_1",
                    "type": "function",
                    "function": {"name": "shell", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_big_1",
            "name": "shell",
            "content": "Z" * BIG_TOOL_CHARS,
        },
        {"role": "assistant", "content": "m11"},
    ]


def _synth_for(row):
    return Session(
        session_id=row["session_id"],
        title=row["title"],
        workspace=row["workspace"],
        model=row["model"],
        messages=_foreign_messages(),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        profile=row["profile"],
        is_cli_session=True,
        source_tag=row["source_tag"],
        raw_source=row["raw_source"],
        session_source=row["session_source"],
        source_label=row["source_label"],
        read_only=True,
    )


def _capture(monkeypatch):
    cap = {}

    def fake_j(handler, data, status=200, extra_headers=None):
        cap["data"] = data
        cap["status"] = status
        return True

    def fake_bad(handler, msg, status=400, extra_headers=None):
        cap["error"] = msg
        cap["status"] = status
        return True

    monkeypatch.setattr(routes, "j", fake_j)
    monkeypatch.setattr(routes, "bad", fake_bad)
    return cap


def _drive(monkeypatch, query_tail):
    row = _foreign_row()
    cap = _capture(monkeypatch)
    synth = _synth_for(row)
    handler = MagicMock()
    parsed = urlparse(
        "/api/session?session_id=%s&resolve_model=0%s" % (FOREIGN_SID, query_tail)
    )
    with patch("api.routes.get_session", side_effect=KeyError(FOREIGN_SID)), \
         patch("api.routes._get_active_profile_name", return_value="default"), \
         patch("api.routes._lookup_cli_session_metadata", return_value=row), \
         patch(
             "api.routes._claim_or_synthesize_cli_session",
             return_value=(synth, "not_claimable"),
         ):
        assert routes.handle_get(handler, parsed) is True
    assert cap.get("error") is None, cap
    assert cap["status"] == 200, cap
    return cap["data"]["session"]


def test_limited_foreign_payload_returns_tail_window_and_cursor(monkeypatch):
    sess = _drive(monkeypatch, "&messages=1&msg_limit=3")

    contents = [m.get("content") for m in sess["messages"]]
    assert len(contents) == 4, contents
    assert contents[0] == "m8"
    assert contents[1] == "m9"
    assert sess["messages"][2]["role"] == "tool"
    assert contents[3] == "m11"
    assert sess["message_count"] == FULL_MESSAGE_COUNT
    assert sess["_messages_offset"] == 8
    assert sess["_messages_truncated"] is True
    assert sess["_msg_limit_max"] == routes._MAX_MSG_LIMIT


def test_msg_before_pages_older_window(monkeypatch):
    sess = _drive(monkeypatch, "&messages=1&msg_limit=2&msg_before=6")

    contents = [m.get("content") for m in sess["messages"]]
    assert contents == ["m4", "m5"], contents
    assert sess["message_count"] == FULL_MESSAGE_COUNT
    assert sess["_messages_offset"] == 4
    assert sess["_messages_truncated"] is True


def test_messages_zero_keeps_full_transcript_and_todo(monkeypatch):
    """Control: the ?messages=0 legacy foreign shape must not be emptied."""
    sess = _drive(monkeypatch, "&messages=0")

    assert len(sess["messages"]) == FULL_MESSAGE_COUNT
    assert sess["message_count"] == FULL_MESSAGE_COUNT
    todo = sess.get("todo_state")
    assert todo and todo["todos"][0]["content"] == "ship foreign paging", todo


def test_limited_window_bounds_large_tool_result(monkeypatch):
    sess = _drive(monkeypatch, "&messages=1&msg_limit=3")

    tool_rows = [m for m in sess["messages"] if m.get("role") == "tool"]
    assert len(tool_rows) == 1, tool_rows
    row = tool_rows[0]
    assert row.get("_content_truncated") is True
    assert row.get("_content_original_chars") == BIG_TOOL_CHARS
    assert len(row["content"]) < BIG_TOOL_CHARS
    assert "load the full transcript" in row["content"]


def test_todo_state_derives_from_full_transcript_outside_window(monkeypatch):
    """Control: the latest todo write predates the window and must still project."""
    sess = _drive(monkeypatch, "&messages=1&msg_limit=3")

    todo = sess.get("todo_state")
    assert todo is not None, sess.keys()
    assert todo["todos"][0]["content"] == "ship foreign paging"
    assert todo["summary"]["in_progress"] == 1


def test_unbounded_foreign_load_returns_full_transcript(monkeypatch):
    sess = _drive(monkeypatch, "&messages=1")

    assert len(sess["messages"]) == FULL_MESSAGE_COUNT
    assert sess["message_count"] == FULL_MESSAGE_COUNT
    tool_rows = [m for m in sess["messages"] if m.get("role") == "tool"]
    big = [m for m in tool_rows if m.get("name") == "shell"]
    assert big and len(big[0]["content"]) == BIG_TOOL_CHARS
    assert sess["_messages_truncated"] is False
    assert sess["_messages_offset"] == 0
    assert sess["_msg_limit_max"] == routes._MAX_MSG_LIMIT


def test_explicit_all_matches_unbounded_foreign_load(monkeypatch):
    sess = _drive(monkeypatch, "&messages=1&msg_limit=all")

    assert len(sess["messages"]) == FULL_MESSAGE_COUNT
    assert sess["_messages_truncated"] is False
    assert sess["_messages_offset"] == 0
    big = [m for m in sess["messages"] if m.get("name") == "shell"]
    assert big and len(big[0]["content"]) == BIG_TOOL_CHARS
