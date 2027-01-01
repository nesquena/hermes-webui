"""Real session GET, merge, redaction and serialized JSON coverage (#9789).

All sidecars, SQLite rows and settings are disposable. No excerpt algorithm or
source grep is duplicated here; production JSON output is the oracle.
"""

import copy
import io
import json
import sqlite3
from collections import OrderedDict
from urllib.parse import urlencode, urlparse

import pytest

import api.config as config
import api.models as models
import api.routes as routes

SID = "20261201_120000_outline"
KEY_BODY = "outlineSyntheticKeyBody" * 24
TOKEN = "ghp_OutlineSyntheticCredential0123456789"


class _Response:
    """HTTP output boundary only; production j() serializes the response."""

    def __init__(self):
        self.wfile = io.BytesIO()
        self.headers = {}
        self.response_headers = {}
        self.status = None

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.response_headers[name] = value

    def end_headers(self):
        pass


@pytest.fixture
def session_get(monkeypatch, tmp_path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    for module in (config, models, routes):
        monkeypatch.setattr(module, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    sessions = OrderedDict()
    monkeypatch.setattr(models, "SESSIONS", sessions)
    monkeypatch.setattr(routes, "SESSIONS", sessions)
    monkeypatch.setattr(routes, "_display_merge_cache", OrderedDict())
    monkeypatch.setattr(routes, "_lookup_cli_session_metadata", lambda *_a, **_k: {})
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", settings_file)
    db_path = tmp_path / "state.db"
    monkeypatch.setattr(models, "_active_state_db_path", lambda: db_path)
    monkeypatch.setattr(models, "_get_profile_home", lambda _profile: tmp_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, title TEXT, "
                     "model TEXT, started_at REAL, message_count INTEGER)")
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, "
                     "content TEXT, timestamp REAL, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT)")
        conn.execute("INSERT INTO sessions VALUES (?, 'webui', 'outline', 'test-model', 1, 0)", (SID,))

    def get(rows, *, redact=True, outline=True, db_rows=(), **query):
        settings = {} if redact is None else {"api_redact_enabled": redact}
        settings_file.write_text(json.dumps(settings), encoding="utf-8")
        session = models.Session(
            session_id=SID, profile="default", model="test-model", context_length=128_000,
            messages=copy.deepcopy(rows), context_messages=copy.deepcopy(rows),
        )
        session.save(skip_index=True)
        sessions.clear()  # real cold get_session + sidecar load
        with sqlite3.connect(db_path) as conn:
            conn.execute("DELETE FROM messages")
            for i, row in enumerate(db_rows, 1):
                conn.execute("INSERT INTO messages VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL)",
                             (i, SID, row["role"], row["content"], row["timestamp"]))
        params = {"session_id": SID, "messages": "1", "resolve_model": "0", **query}
        if outline:
            params["outline"] = "1"
        handler = _Response()
        routes._handle_session_get(handler, urlparse("/api/session?" + urlencode(params)))
        assert handler.status == 200, handler.wfile.getvalue()
        assert handler.response_headers["Content-Type"] == "application/json; charset=utf-8"
        body = handler.wfile.getvalue()
        assert int(handler.response_headers["Content-Length"]) == len(body)
        return json.loads(body)

    return get


@pytest.mark.parametrize("redact", [None, True, False], ids=["default-on", "enabled", "disabled"])
@pytest.mark.parametrize("key_type", ["OPENSSH", "RSA", "EC"])
def test_outline_get_redacts_complete_long_blocks_before_excerpt(session_get, redact, key_type):
    key = f"-----BEGIN {key_type} PRIVATE KEY-----\n{KEY_BODY}\n-----END {key_type} PRIVATE KEY-----"
    payload = session_get([
        {"role": "user", "content": key, "timestamp": 1},
        {"role": "assistant", "content": "not an outline entry", "timestamp": 2},
        {"role": "user", "content": TOKEN, "timestamp": 3},
    ], redact=redact)
    entries = payload["session"]["outline"]
    assert [(e["idx"], e["label"]) for e in entries] == [(0, 1), (2, 2)]
    if redact is False:
        assert entries[0]["excerpt"] == key.replace("\n", " ")[:60] + "…"
        assert entries[1]["excerpt"] == TOKEN
    else:
        assert entries[0]["excerpt"] == "[REDACTED PRIVATE KEY]"
        assert TOKEN not in entries[1]["excerpt"]
        assert "SyntheticCredential" not in entries[1]["excerpt"]
        assert KEY_BODY[:20] not in json.dumps(payload)
        assert "BEGIN" not in entries[0]["excerpt"]
    assert payload["session"]["message_count"] == 3
    assert set(payload) == {"session"}
    assert set(payload["session"]) == {"session_id", "outline", "message_count"}


def test_outline_json_uses_full_merged_transcript_indices_not_tail_or_sidecar(session_get):
    rows = [
        {"role": "system", "content": "system", "timestamp": 1},
        {"role": "user", "content": "  first\n question\t here  ", "timestamp": 2},
        {"role": "assistant", "content": "answer", "timestamp": 3},
        {"role": "tool", "content": "hidden result", "timestamp": 4},
        {"role": "user", "content": "\n\t ", "timestamp": 5},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "ignored"}}], "timestamp": 6},
        {"role": "user", "content": [
            {"type": "text", "text": "  multi\npart "},
            {"type": "image_url", "image_url": {"url": "not excerpt text"}},
            {"type": "text", "content": "question"},
        ], "timestamp": 7},
        {"role": "assistant", "content": "large tool history " * 500, "timestamp": 8},
        {"role": "user", "content": "x" * 60, "timestamp": 9},
        {"role": "user", "content": "y" * 61, "timestamp": 10},
    ]
    appended = [
        {"role": "user", "content": "database question", "timestamp": 11},
    ]
    expected = [
        {"idx": 1, "label": 1, "excerpt": "first question here"},
        {"idx": 6, "label": 2, "excerpt": "multi part question"},
        {"idx": 8, "label": 3, "excerpt": "x" * 60},
        {"idx": 9, "label": 4, "excerpt": "y" * 60 + "…"},
        {"idx": 10, "label": 5, "excerpt": "database question"},
    ]
    # A small requested tail must not truncate the full outline's jump targets.
    compact = session_get(rows, db_rows=appended, msg_limit="2")
    assert compact == {"session": {"session_id": SID, "outline": expected, "message_count": 11}}
    full = session_get(rows, db_rows=appended, outline=False, msg_limit="all")["session"]
    assert len(full["messages"]) == 11
    assert [full["messages"][e["idx"]]["content"] for e in expected] == [
        rows[1]["content"], rows[6]["content"], rows[8]["content"], rows[9]["content"], appended[0]["content"],
    ]
    assert len(json.dumps(compact)) < len(json.dumps(full)) / 5


@pytest.mark.parametrize("rows", [[], [{"role": "assistant", "content": "answer", "timestamp": 1}]])
def test_outline_empty_is_a_valid_compact_response(session_get, rows):
    assert session_get(rows) == {"session": {
        "session_id": SID, "outline": [], "message_count": len(rows),
    }}