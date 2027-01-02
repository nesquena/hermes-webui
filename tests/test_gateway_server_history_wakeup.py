"""Pure-WebUI server-history /v1/runs turns and sidecar-tracked delegation wakeups.

Covers upstream hermes-agent main (no reserve/commit/release lease API on
SessionDB or MessageRepository):
- normal non-diverged /v1/runs turns omit ``conversation_history`` so Turn 2+
  keeps ``session_history_delivery = True`` and Gateway loads ``state.db``
  (including persisted ``async_delegation_complete`` delivery rows);
- local WebUI history mutations (clear, truncate, retry, undo, regenerate,
  fork, duplicate, manual compress, in-process turns) and non-system prefill
  fall back to sending ``conversation_history`` so deleted rows never resurrect;
- the delegation wakeup poller tracks consumed delivery row IDs in the WebUI
  sidecar and checks ``state.db`` (read-only) for newer active assistant turns
  across the compression lineage so human turns and pre-startup answered rows
  never double-wake.
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import api.background_process as bp
import api.config as cfg
import api.gateway_chat as gateway_chat
import api.gateway_delegation_wakeup as gdw
import api.models as models
import api.session_ops as session_ops
import api.streaming as streaming
from api.models import Session, get_session


def _create_agent_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE sessions ("
        "id TEXT PRIMARY KEY, parent_session_id TEXT, end_reason TEXT)"
    )
    conn.execute(
        "CREATE TABLE messages ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "session_id TEXT NOT NULL, "
        "role TEXT NOT NULL, "
        "content TEXT, "
        "display_kind TEXT, "
        "display_metadata TEXT, "
        "timestamp REAL NOT NULL, "
        "active INTEGER NOT NULL DEFAULT 1)"
    )
    conn.execute("CREATE INDEX idx_messages_session ON messages(session_id, timestamp)")
    conn.execute("CREATE INDEX idx_messages_session_id ON messages(session_id, id)")
    conn.commit()
    return conn


def _insert_session(conn: sqlite3.Connection, sid: str, *, parent: str | None = None, end_reason: str | None = None):
    conn.execute(
        "INSERT OR REPLACE INTO sessions (id, parent_session_id, end_reason) VALUES (?, ?, ?)",
        (sid, parent, end_reason),
    )
    conn.commit()


def _insert_delivery(
    conn: sqlite3.Connection,
    sid: str,
    deleg_id: str,
    *,
    content: str | None = None,
    ts: float | None = None,
    display_kind: str = "async_delegation_complete",
    active: int = 1,
    consumed: int | None = None,
) -> int:
    meta = {"delegation_id": deleg_id}
    if consumed is not None:
        meta["caller_history_consumed"] = consumed
    text = f"[ASYNC DELEGATION COMPLETE — {deleg_id}]\nresult for {deleg_id}" if content is None else content
    cur = conn.execute(
        "INSERT INTO messages (session_id, role, content, display_kind, display_metadata, timestamp, active) "
        "VALUES (?, 'user', ?, ?, ?, ?, ?)",
        (sid, text, display_kind, json.dumps(meta), float(time.time() if ts is None else ts), active),
    )
    conn.commit()
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _insert_assistant(
    conn: sqlite3.Connection,
    sid: str,
    content: str = "answered",
    *,
    ts: float | None = None,
    display_kind: str | None = None,
    active: int = 1,
) -> int:
    cur = conn.execute(
        "INSERT INTO messages (session_id, role, content, display_kind, display_metadata, timestamp, active) "
        "VALUES (?, 'assistant', ?, ?, NULL, ?, ?)",
        (sid, content, display_kind, float(time.time() if ts is None else ts), active),
    )
    conn.commit()
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


class _JsonResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self, _n=None):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return None


class _SseResp:
    def __init__(self, output: str = "ok"):
        self._output = output

    def __iter__(self):
        payload = json.dumps({"event": "run.completed", "output": self._output, "usage": {"input_tokens": 1, "output_tokens": 1}})
        return iter([f"data: {payload}\n\n".encode("utf-8"), b"data: [DONE]\n\n"])

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return None


class _UpstreamMainSessionDB:
    """Upstream hermes-agent main shape: append_delegation_delivery, no lease API."""

    def append_delegation_delivery(self, *_a, **_k):
        raise AssertionError("poller never writes deliveries")

    def _execute_write(self, *_a, **_k):
        raise AssertionError("sidecar-tracked poller must never write to state.db")


def _install_storage_interface(monkeypatch, *, with_delivery_api: bool, with_lease_api: bool = False):
    pkg: Any = types.ModuleType("persistence")
    conv: Any = types.ModuleType("persistence.conversation")
    msgs: Any = types.ModuleType("persistence.conversation.messages")
    assembly: Any = types.ModuleType("persistence_assembly")

    class _MessageRepository:
        if with_delivery_api:
            def append_delegation_delivery(self, *a, **k):
                raise AssertionError("poller never writes deliveries")
        if with_lease_api:
            def reserve_caller_history_deliveries(self, *a, **k): ...
            def commit_caller_history_deliveries(self, *a, **k): ...
            def release_caller_history_deliveries(self, *a, **k): ...

    msgs.MessageRepository = _MessageRepository
    conv.messages = msgs
    pkg.conversation = conv
    assembly.open_persistence = lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not open writable persistence"))
    assembly.profile_scope = lambda **_k: None
    monkeypatch.setitem(sys.modules, "persistence", pkg)
    monkeypatch.setitem(sys.modules, "persistence.conversation", conv)
    monkeypatch.setitem(sys.modules, "persistence.conversation.messages", msgs)
    monkeypatch.setitem(sys.modules, "persistence_assembly", assembly)


def _drive_runs_turn(session_id: str, msg_text: str, stream_id: str, captured: list[dict], *, output: str = "reply", regeneration: bool = False, prefill_messages=None, reattach_run=None):
    def fake_urlopen(req, *, timeout=None):
        url = req.full_url
        if url.endswith("/v1/runs"):
            body = json.loads(req.data.decode("utf-8"))
            captured.append(body)
            return _JsonResp({"run_id": f"run-{len(captured)}"})
        if "/events" in url:
            return _SseResp(output)
        if "/v1/runs/" in url:
            return _JsonResp({"status": "completed", "output": output, "usage": {"input_tokens": 1, "output_tokens": 1}})
        raise AssertionError(f"unexpected url: {url}")

    s = get_session(session_id)
    s.active_stream_id = stream_id
    s.pending_user_message = msg_text
    s.pending_attachments = []
    if not regeneration or not getattr(s, "pending_started_at", None):
        s.pending_started_at = time.time()
    s.pending_user_source = "webui"
    s.save()
    with cfg.STREAMS_LOCK:
        cfg.STREAMS[stream_id] = cfg.create_stream_channel()
    cfg.register_session_writeback_owner(session_id, stream_id)
    env_patch = {
        "HERMES_WEBUI_CHAT_BACKEND": "gateway",
        "HERMES_WEBUI_GATEWAY_USE_RUNS_API": "1",
        "HERMES_WEBUI_GATEWAY_BASE_URL": "http://gw:8642",
        "HERMES_WEBUI_GATEWAY_API_KEY": "test-key",
    }
    prefill_list = list(prefill_messages or [])
    with patch.dict(os.environ, env_patch), \
            patch.object(gateway_chat, "gateway_supports_approval", lambda *a, **k: True), \
            patch.object(gateway_chat, "_gateway_reasoning_effort_for_request", lambda *a, **k: None), \
            patch.object(streaming, "_load_webui_prefill_context", lambda _cfg: {"status": "not_configured", "source": "none", "label": "", "message_count": 0, "messages": []}), \
            patch.object(streaming, "_prefill_messages_with_webui_context", lambda _ctx, _cfg: prefill_list), \
            patch.object(gateway_chat.urllib.request, "urlopen", side_effect=fake_urlopen):
        gateway_chat._run_gateway_chat_streaming(
            session_id, msg_text, "test-model", "/tmp", stream_id, [],
            regeneration=regeneration,
            reattach_run=reattach_run,
        )


@pytest.fixture
def isolated_sessions(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", sessions)
    monkeypatch.setattr(cfg, "SESSION_DIR", sessions)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", sessions / "_index.json")
    models.SESSIONS.clear()
    yield sessions
    models.SESSIONS.clear()


@pytest.fixture
def sidecar_poller_env(isolated_sessions, tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    conn = _create_agent_db(db_path)
    _insert_session(conn, "sid1")
    Session(
        session_id="sid1",
        messages=[{"role": "user", "content": "go"}, {"role": "assistant", "content": "spawned"}],
        context_messages=[{"role": "user", "content": "go"}, {"role": "assistant", "content": "spawned"}],
        gateway_history_synced=True,
    ).save()
    monkeypatch.setattr(gdw, "_session_db_cls", lambda: _UpstreamMainSessionDB)
    monkeypatch.setattr(gdw, "_profile_state_dbs", lambda: [("default", db_path)])
    monkeypatch.setattr(gdw, "_profile_uses_gateway", lambda _p: True)
    monkeypatch.setattr(bp, "_session_has_active_turn", lambda _sid: False)
    gdw._BACKOFF.clear()
    gdw._FLOOR.clear()
    gdw._UNOWNED.clear()
    if hasattr(gdw, "_SIDECAR_SESSION_FLOOR"):
        gdw._SIDECAR_SESSION_FLOOR.clear()

    calls = []
    state: dict[str, Any] = {"status": 200, "accept": True, "stream_seq": 0, "before_admit": None}

    def fake_start(sid, prompt, source="process_wakeup", on_admitted=None):
        state["stream_seq"] += 1
        stream_id = f"wake-{state['stream_seq']}"
        calls.append({"sid": sid, "prompt": prompt, "source": source, "stream_id": stream_id})
        if state["status"] >= 400:
            return {"_status": state["status"], "stream_id": None}
        if callable(state["before_admit"]):
            state["before_admit"](sid)
        with cfg._get_session_agent_lock(sid):
            s = get_session(sid)
            if on_admitted is not None:
                on_admitted(s, stream_id)
            s.active_stream_id = stream_id
            s.save()
        if state["accept"]:
            gdw.settle_reservation(sid, stream_id, accepted=True)
        return {"_status": state["status"], "stream_id": stream_id}

    monkeypatch.setattr("api.routes.start_session_turn", fake_start)
    yield conn, db_path, calls, state
    conn.close()
    gdw._BACKOFF.clear()
    gdw._FLOOR.clear()
    gdw._UNOWNED.clear()
    if hasattr(gdw, "_SIDECAR_SESSION_FLOOR"):
        gdw._SIDECAR_SESSION_FLOOR.clear()


# ── Part 1: Server-history /v1/runs turns & divergence fallbacks ─────────────


def test_runs_api_turn2_omits_conversation_history_after_synced_turn1(isolated_sessions):
    Session(session_id="srv1").save()
    captured: list[dict] = []

    _drive_runs_turn("srv1", "turn 1", "st-1", captured, output="answer 1")
    assert "conversation_history" not in captured[0]
    assert captured[0]["session_id"] == "srv1"
    assert captured[0]["input"] == "turn 1"
    assert captured[0].get("instructions")

    models.SESSIONS.clear()
    reloaded = Session.load("srv1")
    assert reloaded.gateway_history_synced is True

    _drive_runs_turn("srv1", "turn 2", "st-2", captured, output="answer 2")
    assert len(captured) == 2
    assert "conversation_history" not in captured[1]
    assert captured[1]["session_id"] == "srv1"
    assert captured[1]["input"] == "turn 2"
    assert captured[1].get("instructions")
    assert Session.load("srv1").gateway_history_synced is True


def test_imported_cli_session_promotes_to_server_history_after_first_gateway_turn(isolated_sessions):
    Session(
        session_id="cli1",
        messages=[{"role": "user", "content": "old q"}, {"role": "assistant", "content": "old a"}],
        context_messages=[],
    ).save()
    captured: list[dict] = []

    _drive_runs_turn("cli1", "continue", "st-cli-1", captured, output="ok 1")
    assert "conversation_history" not in captured[0]
    assert Session.load("cli1").gateway_history_synced is True

    _drive_runs_turn("cli1", "next", "st-cli-2", captured, output="ok 2")
    assert "conversation_history" not in captured[1]


def test_clear_resets_server_history_and_sends_empty_sentinel(isolated_sessions):
    Session(session_id="clr1").save()
    captured: list[dict] = []
    _drive_runs_turn("clr1", "turn 1", "st-clr-1", captured, output="answer 1")
    assert Session.load("clr1").gateway_history_synced is True

    s = get_session("clr1")
    session_ops.truncate_session_at_keep(s, 0)
    s.save()
    assert Session.load("clr1").gateway_history_synced is False

    _drive_runs_turn("clr1", "fresh", "st-clr-2", captured, output="answer 2")
    assert captured[1]["conversation_history"] == [{"role": "user", "content": "No earlier conversation turns."}]
    assert Session.load("clr1").gateway_history_synced is False


@pytest.mark.parametrize("mutation", ["truncate", "retry", "undo", "regenerate"])
def test_local_history_mutations_reset_server_history_and_send_history(isolated_sessions, mutation):
    Session(session_id="mut1").save()
    captured: list[dict] = []
    _drive_runs_turn("mut1", "q1", "st-m1", captured, output="a1")
    _drive_runs_turn("mut1", "q2", "st-m2", captured, output="a2")
    assert Session.load("mut1").gateway_history_synced is True

    s = get_session("mut1")
    if mutation == "truncate":
        session_ops.truncate_session_at_keep(s, 2)
        s.save()
    elif mutation == "retry":
        session_ops.retry_last("mut1")
    elif mutation == "undo":
        session_ops.undo_last("mut1")
    elif mutation == "regenerate":
        from api.process_event_utils import build_active_turn_token

        plan = session_ops.plan_regeneration(s, lock_held=True)
        ok, retained_ctx = session_ops.apply_regeneration_plan(s, plan, return_context_user=True)
        assert ok
        s.save()

    mutated = Session.load("mut1")
    assert mutated.gateway_history_synced is False
    assert mutated.delegation_cutoff_ts is not None

    if mutation == "regenerate":
        s = get_session("mut1")
        started_at = time.time()
        s.pending_started_at = started_at
        tok = build_active_turn_token("st-m3", started_at)
        for row in reversed(s.context_messages):
            if isinstance(row, dict) and row.get("role") == "user":
                row["_active_turn_token"] = tok
                row["timestamp"] = started_at
                break
        s.save()

    _drive_runs_turn(
        "mut1", "q2" if mutation == "regenerate" else "q3", "st-m3", captured,
        output="a3", regeneration=(mutation == "regenerate"),
    )
    assert "conversation_history" in captured[2]
    assert [(m["role"], m["content"]) for m in captured[2]["conversation_history"]] == [
        ("user", "q1"), ("assistant", "a1"),
    ]
    assert Session.load("mut1").gateway_history_synced is False


def test_non_system_prefill_falls_back_to_conversation_history(isolated_sessions):
    Session(session_id="pf1").save()
    captured: list[dict] = []
    _drive_runs_turn("pf1", "q1", "st-pf-1", captured, output="a1")
    assert Session.load("pf1").gateway_history_synced is True

    _drive_runs_turn(
        "pf1", "q2", "st-pf-2", captured, output="a2",
        prefill_messages=[{"role": "user", "content": "prefill u"}, {"role": "assistant", "content": "prefill a"}],
    )
    assert "conversation_history" in captured[1]
    assert [(m["role"], m["content"]) for m in captured[1]["conversation_history"]] == [
        ("user", "q1"), ("assistant", "a1"), ("user", "prefill u"), ("assistant", "prefill a"),
    ]
    assert Session.load("pf1").gateway_history_synced is False


def test_reattach_preserves_server_history_state_from_saved_request(isolated_sessions):
    Session(session_id="ra1").save()
    captured: list[dict] = []
    _drive_runs_turn(
        "ra1", "q1", "st-ra-1", captured, output="reattached ok",
        reattach_run={"run_id": "run-existing", "request": {"session_id": "ra1", "input": "q1"}},
    )
    assert Session.load("ra1").gateway_history_synced is True

    _drive_runs_turn(
        "ra1", "q2", "st-ra-2", captured, output="reattached caller",
        reattach_run={"run_id": "run-existing-2", "request": {"session_id": "ra1", "input": "q2", "conversation_history": [{"role": "user", "content": "x"}]}},
    )
    assert Session.load("ra1").gateway_history_synced is False


def test_in_process_writeback_clears_gateway_history_synced(isolated_sessions):
    s = Session(
        session_id="loc1",
        messages=[{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}],
        context_messages=[{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}],
        gateway_history_synced=True,
    )
    s.save()
    streaming._settle_result_messages(
        s,
        list(s.messages),
        list(s.context_messages),
        [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}, {"role": "user", "content": "q2"}, {"role": "assistant", "content": "a2"}],
        "q2",
        source="webui",
        active_turn_identity={"text": "q2", "token": None},
    )
    assert s.gateway_history_synced is False


def test_fork_and_duplicate_start_unsynced_and_send_parent_prefix(isolated_sessions):
    import api.routes as routes

    Session(session_id="par1").save()
    captured: list[dict] = []
    _drive_runs_turn("par1", "parent q1", "st-p1", captured, output="parent a1")
    assert Session.load("par1").gateway_history_synced is True

    class _DummyHandler:
        def __init__(self, body):
            self._body = json.dumps(body).encode("utf-8")
            self.headers = {"Content-Length": str(len(self._body))}
            self.rfile = io.BytesIO(self._body)
            self.wfile = io.BytesIO()
            self.status = None

        def send_response(self, status):
            self.status = status

        def send_header(self, _k, _v):
            pass

        def end_headers(self):
            pass

    def post(path, body):
        from urllib.parse import urlparse

        h = _DummyHandler(body)
        routes.handle_post(h, urlparse(path))
        assert h.status == 200, h.wfile.getvalue()
        return json.loads(h.wfile.getvalue().decode("utf-8"))

    fork_resp = post("/api/session/branch", {"session_id": "par1"})
    fork_id = fork_resp["session_id"]
    assert Session.load(fork_id).gateway_history_synced is False
    fork_captured: list[dict] = []
    _drive_runs_turn(fork_id, "fork q1", "st-f1", fork_captured, output="fork a1")
    assert [(m["role"], m["content"]) for m in fork_captured[0]["conversation_history"]] == [
        ("user", "parent q1"), ("assistant", "parent a1"),
    ]
    assert Session.load(fork_id).gateway_history_synced is False

    dup_resp = post("/api/session/duplicate", {"session_id": "par1"})
    dup_id = dup_resp["session"]["session_id"]
    assert Session.load(dup_id).gateway_history_synced is False
    dup_captured: list[dict] = []
    _drive_runs_turn(dup_id, "dup q1", "st-d1", dup_captured, output="dup a1")
    assert [(m["role"], m["content"]) for m in dup_captured[0]["conversation_history"]] == [
        ("user", "parent q1"), ("assistant", "parent a1"),
    ]
    assert Session.load(dup_id).gateway_history_synced is False


def test_cancel_after_synced_turn_resets_server_history_and_sends_partial(isolated_sessions):
    Session(session_id="can1").save()
    captured: list[dict] = []
    _drive_runs_turn("can1", "q1", "st-c1", captured, output="a1")
    assert Session.load("can1").gateway_history_synced is True

    s = get_session("can1")
    s.active_stream_id = "st-c2"
    s.pending_user_message = "q2"
    s.pending_started_at = time.time()
    s.pending_user_source = "webui"
    assert gateway_chat._reconcile_gateway_cancelled_context(s, "st-c2", partial_text="partial a2") is True
    s.pending_user_message = None
    s.pending_started_at = None
    s.active_stream_id = None
    s.save()
    assert Session.load("can1").gateway_history_synced is False

    _drive_runs_turn("can1", "q3", "st-c3", captured, output="a3")
    assert [(m["role"], m["content"]) for m in captured[1]["conversation_history"]] == [
        ("user", "q1"), ("assistant", "a1"), ("user", "q2"), ("assistant", "partial a2"),
    ]
    assert Session.load("can1").gateway_history_synced is False


def test_legacy_chat_completions_never_resyncs_diverged_session(isolated_sessions):
    s = Session(
        session_id="leg1",
        messages=[{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}],
        context_messages=[{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}],
        truncation_watermark=123.0,
        gateway_history_synced=False,
    )
    s.save()
    s = get_session("leg1")
    s.active_stream_id = "st-leg1"
    s.pending_user_message = "q2"
    s.pending_attachments = []
    s.pending_started_at = time.time()
    s.pending_user_source = "webui"
    s.save()
    with cfg.STREAMS_LOCK:
        cfg.STREAMS["st-leg1"] = cfg.create_stream_channel()
    cfg.register_session_writeback_owner("leg1", "st-leg1")

    sse_lines = [
        b'data: {"choices":[{"delta":{"content":"a2"}}]}\n\n',
        b'data: [DONE]\n\n',
    ]

    class _FakeResp:
        def __iter__(self):
            return iter(sse_lines)

        def __enter__(self):
            return self

        def __exit__(self, _exc_type, _exc, _tb):
            return False

    env_patch = {
        "HERMES_WEBUI_CHAT_BACKEND": "gateway",
        "HERMES_WEBUI_GATEWAY_USE_RUNS_API": "0",
        "HERMES_WEBUI_GATEWAY_BASE_URL": "http://gw:8642",
        "HERMES_WEBUI_GATEWAY_API_KEY": "test-key",
    }
    with patch.dict(os.environ, env_patch), \
            patch.object(gateway_chat, "gateway_approval_unavailable_reason", lambda *_a, **_kw: None), \
            patch.object(gateway_chat, "_gateway_reasoning_effort_for_request", lambda *_a, **_kw: None), \
            patch.object(gateway_chat, "_iter_sse_lines_cancellable", lambda resp, _ce: iter(resp)), \
            patch.object(streaming, "_load_webui_prefill_context", lambda _cfg: {"status": "not_configured", "source": "none", "label": "", "message_count": 0, "messages": []}), \
            patch.object(streaming, "_prefill_messages_with_webui_context", lambda _ctx, _cfg: []), \
            patch.object(gateway_chat.urllib.request, "urlopen", lambda *_a, **_kw: _FakeResp()):
        gateway_chat._run_gateway_chat_streaming(
            "leg1", "q2", "test-model", "/tmp", "st-leg1", [],
        )
    assert Session.load("leg1").gateway_history_synced is False


def test_lease_api_mode_retires_row_already_answered_by_server_history_human_turn(
    sidecar_poller_env, monkeypatch,
):
    conn, _db_path, calls, _state = sidecar_poller_env
    Session(session_id="s-lease", profile="default", messages=[], context_messages=[], gateway_history_synced=True).save()
    _insert_session(conn, "s-lease")
    row_id = _insert_delivery(conn, "s-lease", "deleg-lease", content="subagent finished")
    _insert_assistant(conn, "s-lease", "Human follow-up saw the delivery via server history")

    committed = []

    class _LeaseDB:
        def __init__(self, _path):
            pass

        def reserve_caller_history_deliveries(self, sid, owner, ttl, limit=None):
            return [{"id": row_id, "session_id": sid, "content": "subagent finished", "reservation_token": "tok1"}]

        def commit_caller_history_deliveries(self, token_or_ids, owner):
            committed.append((token_or_ids, owner))
            return 1

        def release_caller_history_deliveries(self, **_kw):
            return 0

        def close(self):
            pass

    monkeypatch.setattr(gdw, "_session_db_cls", lambda: _LeaseDB)
    assert gdw._claim_api_available() is True
    assert gdw.poll_once(time.time() - 3600) == 0
    assert calls == []
    assert committed == [([row_id], gdw.RESERVATION_OWNER)]


def test_hidden_interrupt_placeholder_assistant_does_not_suppress_wakeup(sidecar_poller_env):
    conn, _db_path, calls, _state = sidecar_poller_env
    Session(session_id="s-hid", profile="default", messages=[], context_messages=[], gateway_history_synced=True).save()
    _insert_session(conn, "s-hid")
    _insert_delivery(conn, "s-hid", "deleg-hid")
    _insert_assistant(conn, "s-hid", "", display_kind="hidden")
    assert gdw.poll_once(time.time() - 3600) == 1
    assert [c["sid"] for c in calls] == ["s-hid"]


def test_fork_of_compressed_parent_does_not_suppress_parent_wakeup(sidecar_poller_env):
    conn, _db_path, calls, _state = sidecar_poller_env
    conn.execute("ALTER TABLE sessions ADD COLUMN model_config TEXT")
    conn.execute("ALTER TABLE sessions ADD COLUMN source TEXT")
    conn.execute(
        "INSERT OR REPLACE INTO sessions (id, parent_session_id, end_reason, model_config, source) "
        "VALUES ('s-par', NULL, 'compression', NULL, 'api_server')"
    )
    conn.execute(
        "INSERT OR REPLACE INTO sessions (id, parent_session_id, end_reason, model_config, source) "
        "VALUES ('s-fork', 's-par', NULL, ?, 'api_server')",
        (json.dumps({"_branched_from": "s-par"}),),
    )
    conn.commit()
    Session(session_id="s-par", profile="default", messages=[], context_messages=[], gateway_history_synced=True).save()
    _insert_delivery(conn, "s-par", "deleg-par")
    _insert_assistant(conn, "s-fork", "Unrelated reply in a branched fork")
    assert gdw.poll_once(time.time() - 3600) == 1
    assert [c["sid"] for c in calls] == ["s-par"]


# ── Part 2: Sidecar-tracked wakeup poller (upstream main, no lease API) ──────


def test_poller_starts_with_delivery_only_agent_and_stays_inert_without_delivery_api(monkeypatch):
    monkeypatch.setattr("api.gateway_chat.webui_gateway_chat_enabled", lambda _cfg: True)
    monkeypatch.setattr(gdw, "_loop", lambda: gdw._STOP.wait(5))

    # Legacy SessionDB with append_delegation_delivery only (no lease API).
    monkeypatch.setattr(gdw, "_session_db_cls", lambda: _UpstreamMainSessionDB)
    assert gdw._claim_api_available() is False
    assert gdw._delivery_rows_api_available() is True
    try:
        assert gdw.start_gateway_delegation_poller() is True
    finally:
        gdw.stop_gateway_delegation_poller()

    # Storage-interface MessageRepository with append_delegation_delivery only.
    monkeypatch.setitem(sys.modules, "hermes_state", None)
    monkeypatch.setattr(gdw, "_session_db_cls", lambda: (_ for _ in ()).throw(ImportError("hermes_state")))
    _install_storage_interface(monkeypatch, with_delivery_api=True, with_lease_api=False)
    assert gdw._claim_api_available() is False
    assert gdw._delivery_rows_api_available() is True
    try:
        assert gdw.start_gateway_delegation_poller() is True
    finally:
        gdw.stop_gateway_delegation_poller()

    # Storage-interface MessageRepository without even append_delegation_delivery -> stays inert.
    _install_storage_interface(monkeypatch, with_delivery_api=False, with_lease_api=False)
    assert gdw._claim_api_available() is False
    assert gdw._delivery_rows_api_available() is False
    assert gdw.start_gateway_delegation_poller() is False


def test_sidecar_wakeup_delivers_once_commits_sidecar_and_survives_restart(sidecar_poller_env):
    conn, db_path, calls, _state = sidecar_poller_env
    rid = _insert_delivery(conn, "sid1", "deleg_once")

    # Make state.db read-only to prove sidecar-tracked mode never writes to SQLite.
    db_path.chmod(0o444)
    try:
        assert gdw.poll_once(0) == 1
        assert len(calls) == 1
        assert calls[0]["sid"] == "sid1"
        assert calls[0]["prompt"] == gdw.WAKE_PROMPT
        assert calls[0]["source"] == "process_wakeup"

        saved = Session.load("sid1")
        assert rid in saved.delegation_consumed_ids
        assert saved.delegation_reservation is None
        assert sum("deleg_once" in str(m.get("content")) for m in saved.context_messages) == 1

        # Second poll does not re-wake and advances the scan floor past rid.
        assert gdw.poll_once(0) == 0
        assert len(calls) == 1
        assert gdw._FLOOR[str(db_path)] == rid + 1

        # Simulated restart: clearing in-memory floors still never re-wakes rid.
        gdw._FLOOR.clear()
        gdw._SIDECAR_SESSION_FLOOR.clear()
        assert gdw.poll_once(0) == 0
        assert len(calls) == 1
    finally:
        db_path.chmod(0o644)


def test_human_turn_beating_poller_suppresses_double_wake_via_assistant_row(sidecar_poller_env):
    conn, db_path, calls, _state = sidecar_poller_env
    rid = _insert_delivery(conn, "sid1", "deleg_human")
    _insert_assistant(conn, "sid1", "human turn already saw the subagent result")

    assert gdw.poll_once(0) == 0
    assert calls == []
    assert gdw.poll_once(0) == 0
    assert gdw._FLOOR[str(db_path)] > rid


def test_failed_turn_assistant_row_does_not_suppress_pending_delivery(sidecar_poller_env):
    conn, _db_path, calls, _state = sidecar_poller_env
    rid = _insert_delivery(conn, "sid1", "deleg_failed_notice")
    _insert_assistant(conn, "sid1", "This turn did not complete.", display_kind="failed_turn")

    assert gdw.poll_once(0) == 1
    assert len(calls) == 1
    assert rid in Session.load("sid1").delegation_consumed_ids


def test_pre_startup_answered_rows_never_wake_while_recent_unanswered_wakes(sidecar_poller_env):
    conn, _db_path, calls, _state = sidecar_poller_env
    now = time.time()
    for sid in ("sid_answered", "sid_unanswered", "sid_old"):
        _insert_session(conn, sid)
        Session(session_id=sid, messages=[{"role": "user", "content": "hi"}], gateway_history_synced=True).save()

    _insert_delivery(conn, "sid_answered", "d_ans", ts=now - 1800)
    _insert_assistant(conn, "sid_answered", "already handled", ts=now - 1700)
    _insert_delivery(conn, "sid_old", "d_old", ts=now - gdw.MAX_ROW_AGE_S - 600)
    unanswered_rid = _insert_delivery(conn, "sid_unanswered", "d_new", ts=now - 30)

    assert gdw.poll_once(now - gdw.MAX_ROW_AGE_S) == 1
    assert [c["sid"] for c in calls] == ["sid_unanswered"]
    assert unanswered_rid in Session.load("sid_unanswered").delegation_consumed_ids


def test_race_human_turn_completing_before_on_admitted_aborts_wake(sidecar_poller_env):
    conn, db_path, calls, state = sidecar_poller_env
    _insert_delivery(conn, "sid1", "deleg_race_done")

    def human_finishes_in_gap(sid):
        _insert_assistant(conn, sid, "fast human turn finished before on_admitted")

    state["before_admit"] = human_finishes_in_gap
    assert gdw.poll_once(0) == 0
    assert len(calls) == 1
    saved = Session.load("sid1")
    assert saved.delegation_reservation is None
    assert not any(m.get("_delegation_delivery_id") for m in saved.context_messages)
    assert (str(db_path), "sid1") not in gdw._BACKOFF


def test_compression_lineage_assistant_suppresses_parent_row_but_fork_child_does_not(sidecar_poller_env):
    conn, _db_path, calls, _state = sidecar_poller_env
    _insert_session(conn, "comp_parent", end_reason="compression")
    _insert_session(conn, "comp_child", parent="comp_parent")
    Session(session_id="comp_parent", messages=[{"role": "user", "content": "u"}], gateway_history_synced=True).save()
    _insert_delivery(conn, "comp_parent", "d_comp")
    _insert_assistant(conn, "comp_child", "answered after compression")

    _insert_session(conn, "fork_parent", end_reason="branched")
    _insert_session(conn, "fork_child", parent="fork_parent")
    Session(session_id="fork_parent", messages=[{"role": "user", "content": "u"}], gateway_history_synced=True).save()
    fork_rid = _insert_delivery(conn, "fork_parent", "d_fork")
    _insert_assistant(conn, "fork_child", "fork child reply must not silence parent")

    assert gdw.poll_once(0) == 1
    assert [c["sid"] for c in calls] == ["fork_parent"]
    assert fork_rid in Session.load("fork_parent").delegation_consumed_ids


def test_sidecar_unaccepted_wake_releases_without_consuming_and_retries(sidecar_poller_env):
    conn, _db_path, calls, state = sidecar_poller_env
    rid = _insert_delivery(conn, "sid1", "deleg_retry")
    state["accept"] = False

    assert gdw.poll_once(0) == 1
    assert Session.load("sid1").delegation_consumed_ids == []
    res = Session.load("sid1").delegation_reservation
    assert res and res["mode"] == "sidecar" and res["row_ids"] == [rid]

    # A different stream cannot commit or release this reservation.
    gdw.settle_reservation("sid1", "other-human-stream", accepted=True)
    assert Session.load("sid1").delegation_consumed_ids == []
    assert Session.load("sid1").delegation_reservation is not None

    # Worker teardown reports Gateway never accepted -> release without consuming, back off.
    gdw.settle_reservation("sid1", calls[0]["stream_id"], accepted=False)
    assert Session.load("sid1").delegation_consumed_ids == []
    assert Session.load("sid1").delegation_reservation is None
    assert gdw.poll_once(0) == 0  # backed off

    # After backoff clears, retry succeeds and commits without duplicating context row.
    gdw._BACKOFF.clear()
    state["accept"] = True
    assert gdw.poll_once(0) == 1
    saved = Session.load("sid1")
    assert saved.delegation_consumed_ids == [rid]
    assert sum("deleg_retry" in str(m.get("content")) for m in saved.context_messages) == 1


def test_sidecar_clear_cutoff_rewound_and_blank_rows_are_retired(sidecar_poller_env):
    conn, _db_path, calls, _state = sidecar_poller_env
    now = time.time()
    _insert_delivery(conn, "sid1", "d_old_clear", ts=now - 10)
    _insert_delivery(conn, "sid1", "d_rewound", ts=now + 5, active=0)
    _insert_delivery(conn, "sid1", "d_blank", content="   ", ts=now + 5)

    s = get_session("sid1")
    session_ops.truncate_session_at_keep(s, 0)
    s.save()

    assert gdw.poll_once(0) == 0
    assert calls == []

    fresh_rid = _insert_delivery(conn, "sid1", "d_after_clear", ts=now + 20)
    assert gdw.poll_once(0) == 1
    assert fresh_rid in Session.load("sid1").delegation_consumed_ids


def test_sidecar_swapped_body_retries_quietly_and_delivers_after_repair(sidecar_poller_env, isolated_sessions, caplog):
    import logging

    conn, db_path, calls, _state = sidecar_poller_env
    path = isolated_sessions / "sid1.json"
    original = path.read_text()
    swapped = json.loads(original)
    swapped["session_id"] = "victim-sidecar"
    path.write_text(json.dumps(swapped))
    models.SESSIONS.clear()
    rid = _insert_delivery(conn, "sid1", "d_swapped")

    with caplog.at_level(logging.DEBUG, logger=gdw.logger.name):
        assert gdw.poll_once(0) == 0
        assert gdw.poll_once(0) == 0
    assert calls == []
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "sid1" not in gdw._UNOWNED.get(str(db_path), set())

    path.write_text(original)
    models.SESSIONS.clear()
    assert gdw.poll_once(0) == 1
    assert rid in Session.load("sid1").delegation_consumed_ids


def test_pending_rows_sql_uses_rowid_range_plan(tmp_path):
    conn = _create_agent_db(tmp_path / "plan.db")
    plan = " ".join(r[-1] for r in conn.execute("EXPLAIN QUERY PLAN " + gdw._PENDING_ROWS_SQL, (10, 0.0)))
    conn.close()
    assert "INTEGER PRIMARY KEY" in plan and "SCAN" not in plan, plan


def test_multi_wave_upstream_main_runs_api_end_to_end(isolated_sessions, tmp_path, monkeypatch):
    """End-to-end simulation of upstream hermes-agent main /v1/runs contract:
    - session_history_delivery = not conversation_history (api_server_runs.py:887)
    - when conversation_history is omitted, Gateway reads state.db (including delivery rows)
    - Wave 1 -> poller wake -> Wave 2 -> poller wake -> human turn beats poller -> zero double-wake.
    """
    db_path = tmp_path / "state.db"
    conn = _create_agent_db(db_path)
    _insert_session(conn, "e2e")
    Session(session_id="e2e").save()

    monkeypatch.setattr(gdw, "_session_db_cls", lambda: _UpstreamMainSessionDB)
    monkeypatch.setattr(gdw, "_profile_state_dbs", lambda: [("default", db_path)])
    monkeypatch.setattr(gdw, "_profile_uses_gateway", lambda _p: True)
    monkeypatch.setattr(bp, "_session_has_active_turn", lambda _sid: False)
    gdw._BACKOFF.clear()
    gdw._FLOOR.clear()
    gdw._UNOWNED.clear()
    if hasattr(gdw, "_SIDECAR_SESSION_FLOOR"):
        gdw._SIDECAR_SESSION_FLOOR.clear()

    gateway_runs: list[dict] = []

    def upstream_main_urlopen(req, *, timeout=None):
        url = req.full_url
        if url.endswith("/v1/runs"):
            body = json.loads(req.data.decode("utf-8"))
            caller_history = body.get("conversation_history")
            session_history_delivery = not bool(caller_history)
            sid = body["session_id"]
            if session_history_delivery:
                loaded = [
                    {"role": r[0], "content": r[1], "display_kind": r[2]}
                    for r in conn.execute(
                        "SELECT role, content, display_kind FROM messages WHERE session_id = ? AND active = 1 ORDER BY id",
                        (sid,),
                    ).fetchall()
                ]
            else:
                loaded = list(caller_history)
            run_id = f"run-{len(gateway_runs) + 1}"
            gateway_runs.append({
                "run_id": run_id,
                "body": body,
                "session_history_delivery": session_history_delivery,
                "loaded_history": loaded,
            })
            # Persist this turn's user + assistant rows into state.db as upstream Gateway does.
            now = time.time()
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, active) VALUES (?, 'user', ?, ?, 1)",
                (sid, str(body["input"]), now),
            )
            reply = f"reply-{len(gateway_runs)} saw {len(loaded)} rows"
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, active) VALUES (?, 'assistant', ?, ?, 1)",
                (sid, reply, now + 0.001),
            )
            conn.commit()
            return _JsonResp({"run_id": run_id})
        if "/events" in url:
            run_id = url.split("/v1/runs/", 1)[1].split("/events", 1)[0]
            idx = int(run_id.split("-")[1])
            return _SseResp(f"reply-{idx}")
        raise AssertionError(f"unexpected url: {url}")

    env_patch = {
        "HERMES_WEBUI_CHAT_BACKEND": "gateway",
        "HERMES_WEBUI_GATEWAY_USE_RUNS_API": "1",
        "HERMES_WEBUI_GATEWAY_BASE_URL": "http://gw:8642",
        "HERMES_WEBUI_GATEWAY_API_KEY": "test-key",
    }

    def run_turn(msg_text: str, stream_id: str, *, source: str = "webui", on_admitted=None):
        with cfg._get_session_agent_lock("e2e"):
            s = get_session("e2e")
            if on_admitted is not None:
                on_admitted(s, stream_id)
            s.active_stream_id = stream_id
            s.pending_user_message = msg_text
            s.pending_attachments = []
            s.pending_started_at = time.time()
            s.pending_user_source = source
            s.save()
        with cfg.STREAMS_LOCK:
            cfg.STREAMS[stream_id] = cfg.create_stream_channel()
        cfg.register_session_writeback_owner("e2e", stream_id)
        with patch.dict(os.environ, env_patch), \
                patch.object(gateway_chat, "gateway_supports_approval", lambda *a, **k: True), \
                patch.object(gateway_chat, "_gateway_reasoning_effort_for_request", lambda *a, **k: None), \
                patch.object(streaming, "_load_webui_prefill_context", lambda _cfg: {"status": "not_configured", "source": "none", "label": "", "message_count": 0, "messages": []}), \
                patch.object(streaming, "_prefill_messages_with_webui_context", lambda _ctx, _cfg: []), \
                patch.object(gateway_chat.urllib.request, "urlopen", side_effect=upstream_main_urlopen):
            gateway_chat._run_gateway_chat_streaming("e2e", msg_text, "test-model", "/tmp", stream_id, [])

    wake_seq = [0]

    def real_wake_start(sid, prompt, source="process_wakeup", on_admitted=None):
        wake_seq[0] += 1
        stream_id = f"wake-e2e-{wake_seq[0]}"
        run_turn(prompt, stream_id, source=source, on_admitted=on_admitted)
        return {"_status": 200, "stream_id": stream_id}

    monkeypatch.setattr("api.routes.start_session_turn", real_wake_start)

    try:
        # Turn 1: initial human prompt spawns Wave 1 async subagent.
        run_turn("spawn wave 1", "st-t1")
        assert gateway_runs[0]["session_history_delivery"] is True
        assert Session.load("e2e").gateway_history_synced is True

        # Wave 1 completes -> persisted to state.db -> poller wakes parent.
        w1_rid = _insert_delivery(conn, "e2e", "deleg_wave1", content="[WAVE 1 RESULT]")
        assert gdw.poll_once(0) == 1
        assert gateway_runs[1]["session_history_delivery"] is True  # Turn 2 can detach Wave 2!
        assert any("[WAVE 1 RESULT]" in r["content"] for r in gateway_runs[1]["loaded_history"])
        assert w1_rid in Session.load("e2e").delegation_consumed_ids
        assert gdw.poll_once(0) == 0

        # Wave 2 completes -> persisted to state.db -> poller wakes parent again.
        w2_rid = _insert_delivery(conn, "e2e", "deleg_wave2", content="[WAVE 2 RESULT]")
        assert gdw.poll_once(0) == 1
        assert gateway_runs[2]["session_history_delivery"] is True
        assert any("[WAVE 2 RESULT]" in r["content"] for r in gateway_runs[2]["loaded_history"])
        assert w2_rid in Session.load("e2e").delegation_consumed_ids
        assert gdw.poll_once(0) == 0

        # Wave 3 completes, but human sends a follow-up BEFORE the poller ticks.
        _insert_delivery(conn, "e2e", "deleg_wave3", content="[WAVE 3 RESULT]")
        run_turn("what did wave 3 find?", "st-t4")
        assert gateway_runs[3]["session_history_delivery"] is True
        assert any("[WAVE 3 RESULT]" in r["content"] for r in gateway_runs[3]["loaded_history"])
        # Poller sees the newer assistant turn in state.db -> zero double-wake.
        assert gdw.poll_once(0) == 0
        assert len(gateway_runs) == 4
    finally:
        conn.close()


# ── Part 3: Greptile P1 regressions (caller-history unseen, inherited lineage, rewind race) ──


def test_caller_history_turn_after_local_edit_does_not_skip_unseen_delivery_sidecar_mode(sidecar_poller_env):
    conn, _db_path, calls, _state = sidecar_poller_env
    s = get_session("sid1")
    assert s.gateway_history_synced is True
    session_ops.truncate_session_at_keep(s, 2)
    s.save()
    assert Session.load("sid1").gateway_history_synced is False
    cutoff = float(Session.load("sid1").delegation_cutoff_ts or 0.0)

    # Outstanding delegation finishes AFTER the local edit, then a caller-history human turn
    # writes an assistant row without reading state.db.
    rid = _insert_delivery(conn, "sid1", "deleg_after_edit", ts=cutoff + 5.0)
    _insert_assistant(conn, "sid1", "caller-history reply that never saw deleg_after_edit", ts=cutoff + 6.0)

    assert gdw.poll_once(0) == 1
    assert [c["sid"] for c in calls] == ["sid1"]
    saved = Session.load("sid1")
    assert rid in saved.delegation_consumed_ids
    assert any(m.get("_delegation_delivery_id") == rid for m in saved.context_messages)
    assert gdw.poll_once(0) == 0


def test_caller_history_turn_after_local_edit_does_not_commit_unseen_delivery_lease_mode(
    sidecar_poller_env, monkeypatch,
):
    conn, _db_path, calls, _state = sidecar_poller_env
    s = get_session("sid1")
    session_ops.truncate_session_at_keep(s, 2)
    s.save()
    cutoff = float(Session.load("sid1").delegation_cutoff_ts or 0.0)
    rid = _insert_delivery(conn, "sid1", "deleg_lease_after_edit", content="unseen lease result", ts=cutoff + 5.0)
    _insert_assistant(conn, "sid1", "caller-history reply", ts=cutoff + 6.0)

    committed = []

    class _LeaseDB:
        def __init__(self, _path):
            pass

        def reserve_caller_history_deliveries(self, sid, owner, ttl, limit=None):
            return [{"id": rid, "session_id": sid, "content": "unseen lease result", "reservation_token": "tok-edit"}]

        def commit_caller_history_deliveries(self, token_or_ids, owner):
            committed.append((token_or_ids, owner))
            return 1

        def release_caller_history_deliveries(self, **_kw):
            return 0

        def close(self):
            pass

    monkeypatch.setattr(gdw, "_session_db_cls", lambda: _LeaseDB)
    assert gdw.poll_once(0) == 1
    assert [c["sid"] for c in calls] == ["sid1"]
    assert committed == [("tok-edit", gdw.RESERVATION_OWNER)]
    assert any(m.get("_delegation_delivery_id") == rid for m in Session.load("sid1").context_messages)


def test_synced_prefill_caller_history_turn_clears_sync_at_record_and_keeps_delivery(sidecar_poller_env):
    conn, _db_path, calls, _state = sidecar_poller_env
    rid = _insert_delivery(conn, "sid1", "deleg_prefill_err")

    def failing_caller_history_urlopen(req, *, timeout=None):
        url = req.full_url
        if url.endswith("/v1/runs"):
            body = json.loads(req.data.decode("utf-8"))
            assert "conversation_history" in body
            # Gateway executes the caller-history turn and persists an assistant row, then stream fails.
            _insert_assistant(conn, "sid1", "caller-history prefill reply")
            return _JsonResp({"run_id": "run-prefill-err"})
        raise RuntimeError("stream dropped before success writeback")

    s = get_session("sid1")
    s.active_stream_id = "st-pf-err"
    s.pending_user_message = "prefill ask"
    s.pending_attachments = []
    s.pending_started_at = time.time()
    s.pending_user_source = "webui"
    s.save()
    with cfg.STREAMS_LOCK:
        cfg.STREAMS["st-pf-err"] = cfg.create_stream_channel()
    cfg.register_session_writeback_owner("sid1", "st-pf-err")
    env_patch = {
        "HERMES_WEBUI_CHAT_BACKEND": "gateway",
        "HERMES_WEBUI_GATEWAY_USE_RUNS_API": "1",
        "HERMES_WEBUI_GATEWAY_BASE_URL": "http://gw:8642",
        "HERMES_WEBUI_GATEWAY_API_KEY": "test-key",
    }
    with patch.dict(os.environ, env_patch), \
            patch.object(gateway_chat, "gateway_supports_approval", lambda *a, **k: True), \
            patch.object(gateway_chat, "_gateway_reasoning_effort_for_request", lambda *a, **k: None), \
            patch.object(streaming, "_load_webui_prefill_context", lambda _cfg: {"status": "not_configured", "source": "none", "label": "", "message_count": 0, "messages": []}), \
            patch.object(streaming, "_prefill_messages_with_webui_context", lambda _ctx, _cfg: [{"role": "user", "content": "pf"}, {"role": "assistant", "content": "pa"}]), \
            patch.object(gateway_chat.urllib.request, "urlopen", side_effect=failing_caller_history_urlopen):
        gateway_chat._run_gateway_chat_streaming("sid1", "prefill ask", "test-model", "/tmp", "st-pf-err", [])

    assert Session.load("sid1").gateway_history_synced is False
    assert gdw.poll_once(0) == 1
    assert [c["sid"] for c in calls] == ["sid1"]
    assert rid in Session.load("sid1").delegation_consumed_ids


@pytest.mark.parametrize("marker", ["_branched_from", "_reset_from", "_delegate_from"])
def test_inherited_lineage_marker_on_compression_continuation_retires_answered_delivery(sidecar_poller_env, marker):
    conn, _db_path, calls, _state = sidecar_poller_env
    conn.execute("ALTER TABLE sessions ADD COLUMN model_config TEXT")
    conn.execute("ALTER TABLE sessions ADD COLUMN source TEXT")
    # root -> branch (direct marker naming root) -> comp_cont (inherits marker naming root verbatim)
    # branch -> direct_fork (direct marker naming branch) and bad_child (corrupt JSON)
    conn.execute(
        "INSERT OR REPLACE INTO sessions (id, parent_session_id, end_reason, model_config, source) "
        "VALUES ('root', NULL, 'compression', NULL, 'api_server')"
    )
    conn.execute(
        "INSERT OR REPLACE INTO sessions (id, parent_session_id, end_reason, model_config, source) "
        "VALUES ('branch', 'root', 'compression', ?, 'api_server')",
        (json.dumps({marker: "root"}),),
    )
    conn.execute(
        "INSERT OR REPLACE INTO sessions (id, parent_session_id, end_reason, model_config, source) "
        "VALUES ('comp_cont', 'branch', NULL, ?, 'api_server')",
        (json.dumps({marker: "root"}),),
    )
    conn.execute(
        "INSERT OR REPLACE INTO sessions (id, parent_session_id, end_reason, model_config, source) "
        "VALUES ('direct_fork', 'branch', NULL, ?, 'api_server')",
        (json.dumps({marker: "branch"}),),
    )
    conn.execute(
        "INSERT OR REPLACE INTO sessions (id, parent_session_id, end_reason, model_config, source) "
        "VALUES ('bad_child', 'branch', NULL, '{malformed-json', 'api_server')"
    )
    conn.commit()

    Session(session_id="root", messages=[], context_messages=[], gateway_history_synced=True).save()
    Session(session_id="branch", messages=[], context_messages=[], gateway_history_synced=True).save()

    # Delivery on branch answered in comp_cont (inherited ancestor marker) must NOT wake branch again.
    _insert_delivery(conn, "branch", f"d_branch_{marker}")
    _insert_assistant(conn, "comp_cont", "answered in compression continuation")
    # Delivery on root must NOT be suppressed by comp_cont or branch (direct boundary from root).
    root_rid = _insert_delivery(conn, "root", f"d_root_{marker}")
    # Assistant replies on direct_fork and bad_child do not belong to branch or root.
    _insert_assistant(conn, "direct_fork", "fork reply")
    _insert_assistant(conn, "bad_child", "corrupt sibling reply")

    assert set(gdw._compression_lineage_ids(conn, "branch")) == {"branch", "comp_cont"}
    assert set(gdw._compression_lineage_ids(conn, "comp_cont")) == {"comp_cont", "branch"}
    assert set(gdw._compression_lineage_ids(conn, "root")) == {"root"}

    assert gdw.poll_once(0) == 1
    assert [c["sid"] for c in calls] == ["root"]
    assert root_rid in Session.load("root").delegation_consumed_ids


def test_direct_marker_and_corrupt_model_config_do_not_suppress_parent_wakeup(sidecar_poller_env):
    conn, _db_path, calls, _state = sidecar_poller_env
    conn.execute("ALTER TABLE sessions ADD COLUMN model_config TEXT")
    conn.execute("ALTER TABLE sessions ADD COLUMN source TEXT")
    conn.execute(
        "INSERT OR REPLACE INTO sessions (id, parent_session_id, end_reason, model_config, source) "
        "VALUES ('p_chk', NULL, 'compression', NULL, 'api_server')"
    )
    conn.execute(
        "INSERT OR REPLACE INTO sessions (id, parent_session_id, end_reason, model_config, source) "
        "VALUES ('c_reset', 'p_chk', NULL, ?, 'api_server')",
        (json.dumps({"_reset_from": "p_chk"}),),
    )
    conn.execute(
        "INSERT OR REPLACE INTO sessions (id, parent_session_id, end_reason, model_config, source) "
        "VALUES ('c_bad', 'p_chk', NULL, '{not-json', 'api_server')"
    )
    conn.commit()
    Session(session_id="p_chk", messages=[], context_messages=[], gateway_history_synced=True).save()
    rid = _insert_delivery(conn, "p_chk", "d_p_chk")
    _insert_assistant(conn, "c_reset", "reset child reply")
    _insert_assistant(conn, "c_bad", "bad json child reply")

    assert gdw.poll_once(0) == 1
    assert [c["sid"] for c in calls] == ["p_chk"]
    assert rid in Session.load("p_chk").delegation_consumed_ids


def test_sidecar_rewound_delivery_between_read_and_admit_publishes_nothing(sidecar_poller_env):
    conn, db_path, calls, state = sidecar_poller_env
    rid = _insert_delivery(conn, "sid1", "deleg_rewound_in_gap")

    def agent_rewinds_row(_sid):
        conn.execute("UPDATE messages SET active = 0 WHERE id = ?", (rid,))
        conn.commit()

    state["before_admit"] = agent_rewinds_row
    assert gdw.poll_once(0) == 0
    assert len(calls) == 1
    saved = Session.load("sid1")
    assert saved.delegation_reservation is None
    assert saved.delegation_consumed_ids == []
    assert not any(m.get("_delegation_delivery_id") == rid for m in saved.context_messages)
    assert (str(db_path), "sid1") not in gdw._BACKOFF


def test_sidecar_partial_rewind_between_read_and_admit_publishes_only_active_row(sidecar_poller_env):
    conn, _db_path, calls, state = sidecar_poller_env
    rid1 = _insert_delivery(conn, "sid1", "deleg_rewound_1")
    rid2 = _insert_delivery(conn, "sid1", "deleg_kept_2")

    def agent_rewinds_first(_sid):
        conn.execute("UPDATE messages SET active = 0 WHERE id = ?", (rid1,))
        conn.commit()

    state["before_admit"] = agent_rewinds_first
    assert gdw.poll_once(0) == 1
    assert len(calls) == 1
    saved = Session.load("sid1")
    assert saved.delegation_consumed_ids == [rid2]
    published = [m.get("_delegation_delivery_id") for m in saved.context_messages if m.get("_source") == "process_wakeup"]
    assert published == [rid2]


def test_lease_mode_rewound_delivery_between_reserve_and_admit_publishes_nothing(
    sidecar_poller_env, monkeypatch,
):
    conn, db_path, calls, state = sidecar_poller_env
    rid = _insert_delivery(conn, "sid1", "deleg_lease_rewound", content="rewound lease result")

    def agent_rewinds_row(_sid):
        conn.execute("UPDATE messages SET active = 0 WHERE id = ?", (rid,))
        conn.commit()

    state["before_admit"] = agent_rewinds_row
    committed = []
    released = []

    class _LeaseDB:
        def __init__(self, _path):
            pass

        def reserve_caller_history_deliveries(self, sid, owner, ttl, limit=None):
            return [{"id": rid, "session_id": sid, "content": "rewound lease result", "reservation_token": "tok-rw"}]

        def commit_caller_history_deliveries(self, token_or_ids, owner):
            committed.append((token_or_ids, owner))
            return 1

        def release_caller_history_deliveries(self, **kw):
            released.append(kw)
            return 1

        def close(self):
            pass

    monkeypatch.setattr(gdw, "_session_db_cls", lambda: _LeaseDB)
    assert gdw.poll_once(0) == 0
    assert len(calls) == 1
    saved = Session.load("sid1")
    assert saved.delegation_reservation is None
    assert not any(m.get("_delegation_delivery_id") == rid for m in saved.context_messages)
    assert committed == [([rid], gdw.RESERVATION_OWNER)]
    assert released == [{"reservation_token": "tok-rw", "owner": gdw.RESERVATION_OWNER}]
    assert (str(db_path), "sid1") not in gdw._BACKOFF


def test_server_history_answered_delivery_stays_retired_after_later_unsync_and_restart(sidecar_poller_env):
    conn, _db_path, calls, _state = sidecar_poller_env
    rid = _insert_delivery(conn, "sid1", "deleg_answered_before_compress")
    _insert_assistant(conn, "sid1", "server-history turn saw this delivery")

    assert gdw.poll_once(0) == 0
    assert calls == []
    assert rid in Session.load("sid1").delegation_consumed_ids

    # Later manual compression or prefill switches session to caller-history without bumping cutoff,
    # followed by WebUI restart clearing in-memory floors: the answered row must never wake again.
    s = get_session("sid1")
    s.gateway_history_synced = False
    s.save()
    gdw._FLOOR.clear()
    gdw._SIDECAR_SESSION_FLOOR.clear()

    assert gdw.poll_once(0) == 0
    assert calls == []


def test_answered_delivery_before_prefill_unsync_stays_retired_while_post_unsync_wakes_sidecar(sidecar_poller_env):
    conn, _db_path, calls, _state = sidecar_poller_env
    # Delivery 1 arrives and is answered by a server-history human turn BEFORE any poll runs.
    rid_answered = _insert_delivery(conn, "sid1", "deleg_answered_before_prefill")
    _insert_assistant(conn, "sid1", "server-history turn saw deleg_answered_before_prefill")

    def prefill_caller_history_urlopen(req, *, timeout=None):
        url = req.full_url
        if url.endswith("/v1/runs"):
            body = json.loads(req.data.decode("utf-8"))
            assert "conversation_history" in body
            return _JsonResp({"run_id": "run-pf-unsync"})
        if url.endswith("/events"):
            return _SseResp("prefill answer")
        raise AssertionError(f"unexpected url: {url}")

    s = get_session("sid1")
    s.active_stream_id = "st-pf-unsync"
    s.pending_user_message = "prefill follow-up"
    s.pending_attachments = []
    s.pending_started_at = time.time()
    s.pending_user_source = "webui"
    s.save()
    with cfg.STREAMS_LOCK:
        cfg.STREAMS["st-pf-unsync"] = cfg.create_stream_channel()
    cfg.register_session_writeback_owner("sid1", "st-pf-unsync")
    env_patch = {
        "HERMES_WEBUI_CHAT_BACKEND": "gateway",
        "HERMES_WEBUI_GATEWAY_USE_RUNS_API": "1",
        "HERMES_WEBUI_GATEWAY_BASE_URL": "http://gw:8642",
        "HERMES_WEBUI_GATEWAY_API_KEY": "test-key",
    }
    with patch.dict(os.environ, env_patch), \
            patch.object(gateway_chat, "gateway_supports_approval", lambda *a, **k: True), \
            patch.object(gateway_chat, "_gateway_reasoning_effort_for_request", lambda *a, **k: None), \
            patch.object(streaming, "_load_webui_prefill_context", lambda _cfg: {"status": "not_configured", "source": "none", "label": "", "message_count": 0, "messages": []}), \
            patch.object(streaming, "_prefill_messages_with_webui_context", lambda _ctx, _cfg: [{"role": "user", "content": "pf"}, {"role": "assistant", "content": "pa"}]), \
            patch.object(gateway_chat.urllib.request, "urlopen", side_effect=prefill_caller_history_urlopen):
        gateway_chat._run_gateway_chat_streaming("sid1", "prefill follow-up", "test-model", "/tmp", "st-pf-unsync", [])

    saved = Session.load("sid1")
    assert saved.gateway_history_synced is False
    assert saved.delegation_consumed_ids == []

    # Poll after prefill cleared sync: rid_answered must stay retired (never double-wake).
    assert gdw.poll_once(0) == 0
    assert calls == []

    # A NEW delivery arriving after unsync, followed by another caller-history assistant row,
    # must STILL wake because it is strictly newer than the frozen server-history boundary.
    rid_new = _insert_delivery(conn, "sid1", "deleg_after_prefill_unsync")
    _insert_assistant(conn, "sid1", "caller-history reply that never saw deleg_after_prefill_unsync")
    assert gdw.poll_once(0) == 1
    assert [c["sid"] for c in calls] == ["sid1"]
    final = Session.load("sid1")
    assert rid_new in final.delegation_consumed_ids
    assert rid_answered not in final.delegation_consumed_ids
    assert any(m.get("_delegation_delivery_id") == rid_new for m in final.context_messages)
    assert not any(m.get("_delegation_delivery_id") == rid_answered for m in final.context_messages)


def test_answered_delivery_before_prefill_unsync_stays_retired_lease_mode(sidecar_poller_env, monkeypatch):
    conn, _db_path, calls, _state = sidecar_poller_env
    rid_answered = _insert_delivery(conn, "sid1", "deleg_lease_answered_before_unsync", content="already seen")
    _insert_assistant(conn, "sid1", "server-history reply")

    s = get_session("sid1")
    gdw.mark_gateway_history_unsynced(s)
    s.save()
    assert Session.load("sid1").gateway_history_synced is False

    rid_unseen = _insert_delivery(conn, "sid1", "deleg_lease_after_unsync", content="must deliver")
    _insert_assistant(conn, "sid1", "caller-history reply that missed rid_unseen")

    committed = []

    class _LeaseDB:
        def __init__(self, _path):
            pass

        def reserve_caller_history_deliveries(self, sid, owner, ttl, limit=None):
            return [
                {"id": rid_answered, "session_id": sid, "content": "already seen", "reservation_token": "tok-b"},
                {"id": rid_unseen, "session_id": sid, "content": "must deliver", "reservation_token": "tok-b"},
            ]

        def commit_caller_history_deliveries(self, token_or_ids, owner):
            committed.append((token_or_ids, owner))
            return 1

        def release_caller_history_deliveries(self, **_kw):
            return 0

        def close(self):
            pass

    monkeypatch.setattr(gdw, "_session_db_cls", lambda: _LeaseDB)
    assert gdw.poll_once(0) == 1
    assert [c["sid"] for c in calls] == ["sid1"]
    assert ([rid_answered], gdw.RESERVATION_OWNER) in committed
    assert ("tok-b", gdw.RESERVATION_OWNER) in committed
    ctx_ids = [m.get("_delegation_delivery_id") for m in Session.load("sid1").context_messages]
    assert rid_unseen in ctx_ids
    assert rid_answered not in ctx_ids


def test_answered_delivery_before_unsync_stays_retired_across_restart_without_prior_poll(sidecar_poller_env):
    conn, _db_path, calls, _state = sidecar_poller_env
    _insert_delivery(conn, "sid1", "deleg_answered_before_compress_no_poll")
    _insert_assistant(conn, "sid1", "server-history answer before compress")

    # Manual compression or cancel reconciliation clears gateway_history_synced without bumping delegation_cutoff_ts.
    s = get_session("sid1")
    gateway_chat._reconcile_gateway_cancelled_context(s, "st-cancel-boundary")
    s.save()
    assert Session.load("sid1").delegation_cutoff_ts is None
    assert Session.load("sid1").gateway_history_synced is False

    # Even after simulated restart (floors cleared), the already-answered delivery never wakes.
    gdw._FLOOR.clear()
    gdw._SIDECAR_SESSION_FLOOR.clear()
    assert gdw.poll_once(0) == 0
    assert calls == []
