"""Regression coverage for PR #9481 Greptile P2: sharing a cleared WebUI
session must not republish pre-clear messages through the state.db fallback.

Background: ``_share_snapshot_messages_for_session`` falls back to
``get_cli_session_messages`` (state.db) whenever a session sidecar is empty
and carries no CLI truncation markers. ``/api/session/clear`` truncates the
sidecar to ``[]`` and stamps ``truncation_watermark == 0.0`` (the #2914
truncate-to-empty sentinel) but leaves the WebUI session's state.db rows in
place, so a share published the cleared history. The fix: a non-messaging
session whose ``truncation_watermark`` is exactly ``0.0`` must not consult
state.db — an empty sidecar cut-to-empty is authoritative. Marked CLI
copies still take the marked admission path first; messaging sessions keep
the display-merge fallback.

Driven through the real ``/api/session/clear``, ``/api/session/truncate``
and ``/api/share/create`` handlers with tmp_path-isolated sessions, share
snapshots and a real SQLite state.db.
"""

from __future__ import annotations

import json
import sqlite3
import urllib.parse
from collections import OrderedDict
from io import BytesIO

import pytest

import api.config as config
import api.models as models
import api.profiles as profiles
import api.routes as routes
import api.shares as shares

ROWS = [
    ("user", "secret pre-clear message #1", 100.0),
    ("assistant", "secret pre-clear reply #1", 101.0),
    ("user", "secret pre-clear message #2", 102.0),
]


class _FakeHandler:
    """Minimal BaseHTTPRequestHandler stand-in for ``handle_post``."""

    def __init__(self, body_bytes: bytes = b""):
        self.status = None
        self.sent_headers = []
        self.body = bytearray()
        self.wfile = self
        self.rfile = BytesIO(body_bytes)
        self.headers = {"Content-Length": str(len(body_bytes))}
        self.request = None
        self.client_address = ("127.0.0.1", 12345)

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.sent_headers.append((name, value))

    def end_headers(self):
        pass

    def write(self, data):
        self.body.extend(data)

    def json_body(self):
        return json.loads(bytes(self.body).decode("utf-8"))


def _post(path, body):
    handler = _FakeHandler(json.dumps(body).encode())
    routes.handle_post(handler, urllib.parse.urlparse(path))
    return handler.status, handler.json_body()


@pytest.fixture
def share_env(tmp_path, monkeypatch):
    """Isolated sessions, share snapshots, profile and a real state.db."""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    share_dir = tmp_path / "shares"
    share_dir.mkdir()
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, source TEXT, started_at REAL, ended_at REAL,
            parent_session_id TEXT, end_reason TEXT, session_source TEXT,
            model_config TEXT, message_count INTEGER, last_message_at REAL
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT, role TEXT, content TEXT, timestamp REAL,
            active INTEGER DEFAULT 1
        );
        """
    )
    conn.commit()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(routes, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSIONS", OrderedDict())
    monkeypatch.setattr(routes, "SESSIONS", models.SESSIONS)
    for module in (config, models, routes):
        if hasattr(module, "SESSION_INDEX_FILE"):
            monkeypatch.setattr(module, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(shares, "SHARES_DIR", share_dir)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: db_path)
    monkeypatch.setattr(routes, "_active_state_db_path", lambda: db_path)
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "default")
    monkeypatch.setattr(routes, "_lookup_cli_session_metadata", lambda sid, **kw: {})
    monkeypatch.setattr(routes, "_DELETED_SESSION_IDS", set())
    monkeypatch.setattr(models, "delete_cli_session", lambda sid: True)
    routes._session_list_cache_clear()
    yield tmp_path, session_dir, share_dir, db_path, conn
    routes._session_list_cache_clear()


def _seed_state_db_rows(conn, sid, rows):
    for role, content, ts in rows:
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active) "
            "VALUES (?,?,?,?,1)",
            (sid, role, content, ts),
        )
    conn.commit()


def _seed_webui_session(sid, title, messages, env, conn):
    """WebUI-native sidecar plus matching state.db rows."""
    session = models.Session(session_id=sid, title=title, workspace=str(env))
    session.messages = list(messages)
    session.is_cli_session = False
    session.session_source = "webui"
    session.source_tag = "webui"
    session.raw_source = "webui"
    session.save(touch_updated_at=False)
    _seed_state_db_rows(
        conn,
        sid,
        [(m["role"], m["content"], m["timestamp"]) for m in messages],
    )
    models.SESSIONS.clear()
    return session


def _share(share_env, sid):
    _, _sd, share_dir, _db, _c = share_env
    status, reply = _post("/api/share/create", {"session_id": sid})
    token = reply.get("share", {}).get("token") if isinstance(reply, dict) else None
    return status, reply, token, share_dir


def _snapshot_messages(share_dir, token):
    payload = json.loads((share_dir / f"{token}.json").read_text(encoding="utf-8"))
    return payload.get("messages") or []


def _sidecar_state(session_dir, sid):
    data = json.loads((session_dir / f"{sid}.json").read_text(encoding="utf-8"))
    return {
        "messages": data.get("messages"),
        "truncation_watermark": data.get("truncation_watermark"),
        "truncation_state_db_row_frontier": data.get("truncation_state_db_row_frontier"),
        "truncation_state_db_row_count": data.get("truncation_state_db_row_count"),
        "is_cli_session": data.get("is_cli_session"),
        "session_source": data.get("session_source"),
    }


def _contents(msgs):
    return [m.get("content") for m in msgs]


# ── A: cleared WebUI session with stale state.db rows must not publish ──
# Both real cut entry points (/clear and /session/truncate keep=0) route
# through truncate_session_at_keep(s, 0) and must behave identically.


@pytest.mark.parametrize(
    "cut_route",
    ["/api/session/clear", "/api/session/truncate"],
)
def test_cleared_webui_share_does_not_publish_state_db_rows(share_env, cut_route):
    env, _sd, share_dir, _db, conn = share_env
    sid = "webui_cleared_a"
    _seed_webui_session(
        sid,
        "webui convo A",
        [{"role": r, "content": c, "timestamp": t} for r, c, t in ROWS],
        env,
        conn,
    )
    body = {"session_id": sid}
    if cut_route == "/api/session/truncate":
        body["keep_count"] = 0
    status, reply = _post(cut_route, body)
    assert status == 200, reply
    sidecar = _sidecar_state(_sd, sid)
    assert sidecar["messages"] == []
    assert sidecar["truncation_watermark"] == 0.0
    # 98c851960: WebUI cuts never record CLI truncation markers.
    assert sidecar["truncation_state_db_row_frontier"] is None
    assert sidecar["truncation_state_db_row_count"] is None
    # state.db still holds the pre-clear rows (Hermes Agent owns that store).
    rows = conn.execute(
        "SELECT id FROM messages WHERE session_id = ?", (sid,)
    ).fetchall()
    assert len(rows) == len(ROWS)

    status, reply, _token, share_dir = _share(share_env, sid)
    # Empty snapshot is refused, never published: no token, no snapshot file.
    assert status == 400, reply
    assert "share" not in (reply or {})
    assert not list(share_dir.glob("*.json")), "a snapshot was written for a cleared session"


# ── B: an uncleared WebUI session still publishes its sidecar transcript ──


def test_uncleared_webui_share_publishes_sidecar_messages(share_env):
    env, _sd, share_dir, _db, conn = share_env
    sid = "webui_uncleared_b"
    _seed_webui_session(
        sid,
        "webui convo B",
        [{"role": r, "content": c, "timestamp": t} for r, c, t in ROWS],
        env,
        conn,
    )
    status, reply, token, share_dir = _share(share_env, sid)
    assert status == 200, reply
    assert reply["share"]["message_count"] == len(ROWS)
    msgs = _snapshot_messages(share_dir, token)
    assert _contents(msgs) == [row[1] for row in ROWS]


# ── C: cleared session with no state.db rows stays empty / refused ──


def test_cleared_webui_without_db_rows_share_refused(share_env):
    env, _sd, share_dir, _db, conn = share_env
    sid = "webui_cleared_no_db_c"
    _seed_webui_session(
        sid,
        "webui convo C",
        [{"role": r, "content": c, "timestamp": t} for r, c, t in ROWS],
        env,
        conn,
    )
    conn.execute("DELETE FROM messages WHERE session_id = ?", (sid,))
    conn.commit()
    _post("/api/session/clear", {"session_id": sid})
    status, reply, _token, share_dir = _share(share_env, sid)
    assert status == 400, reply
    assert "share" not in (reply or {})
    assert not list(share_dir.glob("*.json"))


# ── D: a marked CLI copy still takes the fail-closed marked admission ──


def test_marked_cli_copy_share_stays_fail_closed(share_env):
    env, _sd, share_dir, _db, conn = share_env
    sid = "cli_marked_d"
    session = models.Session(session_id=sid, title="claimed cli", workspace=str(env))
    session.messages = []  # truncated to empty
    session.is_cli_session = True
    session.source_tag = "hermes-tui"
    session.raw_source = "hermes-tui"
    session.session_source = "tui"
    session.truncation_state_db_row_frontier = 3
    session.truncation_state_db_row_count = 3
    # A real truncated-to-empty claimed copy also carries the 0.0 watermark;
    # the marked admission path must run BEFORE the empty-sidecar guard, so
    # setting this proves the guard cannot short-circuit marked copies.
    session.truncation_watermark = 0.0
    session.save(touch_updated_at=False)
    _seed_state_db_rows(conn, sid, ROWS)
    models.SESSIONS.clear()

    status, reply, _token, share_dir = _share(share_env, sid)
    assert status == 400, reply
    assert "share" not in (reply or {})
    assert not list(share_dir.glob("*.json"))


# ── E: WebUI truncate keep=1 publishes only the retained message ──


def test_webui_truncate_keep1_share_publishes_retained_only(share_env):
    env, _sd, share_dir, _db, conn = share_env
    sid = "webui_truncate_keep1_e"
    _seed_webui_session(
        sid,
        "webui convo E",
        [{"role": r, "content": c, "timestamp": t} for r, c, t in ROWS],
        env,
        conn,
    )
    status, reply = _post("/api/session/truncate", {"session_id": sid, "keep_count": 1})
    assert status == 200, reply
    sidecar = _sidecar_state(_sd, sid)
    assert len(sidecar["messages"]) == 1
    assert sidecar["truncation_watermark"] == 100.0

    status, reply, token, share_dir = _share(share_env, sid)
    assert status == 200, reply
    assert reply["share"]["message_count"] == 1
    msgs = _snapshot_messages(share_dir, token)
    assert _contents(msgs) == [ROWS[0][1]]


# ── F: unmarked external CLI session still falls back to state.db ──


def test_unmarked_external_cli_share_still_reads_state_db(share_env):
    env, _sd, share_dir, _db, conn = share_env
    sid = "cli_unmarked_f"
    session = models.Session(session_id=sid, title="cli session", workspace=str(env))
    session.messages = []  # metadata-only sidecar; no truncation markers
    session.is_cli_session = True
    session.source_tag = "hermes-tui"
    session.raw_source = "hermes-tui"
    session.session_source = "tui"
    session.save(touch_updated_at=False)
    _seed_state_db_rows(conn, sid, ROWS)
    models.SESSIONS.clear()

    status, reply, token, share_dir = _share(share_env, sid)
    assert status == 200, reply
    assert reply["share"]["message_count"] == len(ROWS)
    msgs = _snapshot_messages(share_dir, token)
    assert _contents(msgs) == [row[1] for row in ROWS]


# ── G: messaging session keeps the display-merge state.db fallback ──


def test_messaging_session_share_keeps_display_merge(share_env):
    env, _sd, share_dir, _db, conn = share_env
    sid = "msg_telegram_g"
    session = models.Session(session_id=sid, title="telegram", workspace=str(env))
    session.messages = []
    session.session_source = "messaging"
    session.source_tag = "telegram"
    session.raw_source = "telegram"
    session.save(touch_updated_at=False)
    _seed_state_db_rows(conn, sid, ROWS)
    models.SESSIONS.clear()

    status, reply, token, share_dir = _share(share_env, sid)
    assert status == 200, reply
    assert reply["share"]["message_count"] == len(ROWS)
    msgs = _snapshot_messages(share_dir, token)
    assert _contents(msgs) == [row[1] for row in ROWS]
