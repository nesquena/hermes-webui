"""GET /api/approval/pending/all lists every pending approval across sessions (#9111).

The aggregate is a read-only projection of the shared approval queues
(``_pending`` plus ``_gateway_queues``) taken under ``_lock`` after the same
per-session reconciliation the existing per-session lookup runs. These tests
run with or without hermes-agent installed: ``api.route_approvals`` binds the
agent's queues when present and keeps local ones otherwise.
"""

from __future__ import annotations

import json
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

import pytest

from api import models
from api import route_approvals as ra
from api import routes


class _FakeHandler:
    def __init__(self):
        self.status = None
        self._body = b""
        self.client_address = ("127.0.0.1", 0)
        self.headers = {}
        outer = self

        class _W:
            def write(self, b):
                outer._body += b

        self.wfile = _W()

    def send_response(self, code):
        self.status = code

    def send_header(self, k, v):
        pass

    def end_headers(self):
        pass

    def json(self):
        return json.loads(self._body.decode("utf-8"))


@pytest.fixture
def queues():
    """Run each test against empty shared queues and restore them afterwards."""
    with ra._lock:
        saved_pending = dict(ra._pending)
        saved_gateway = dict(ra._gateway_queues)
        ra._pending.clear()
        ra._gateway_queues.clear()
    sids: list[str] = []
    with patch.object(routes, "_get_active_profile_name", return_value="default"):
        yield sids
    with ra._lock:
        ra._pending.clear()
        ra._gateway_queues.clear()
        ra._pending.update(saved_pending)
        ra._gateway_queues.update(saved_gateway)
    with models.LOCK:
        for sid in sids:
            models.SESSIONS.pop(sid, None)


def _session(sids, profile="default"):
    sid = f"agg9111-{uuid.uuid4().hex[:10]}"
    s = models.Session(session_id=sid, title="issue 9111", profile=profile)
    with models.LOCK:
        models.SESSIONS[sid] = s
    sids.append(sid)
    return sid


def _producer(payload):
    try:
        from tools.approval import _ApprovalEntry
    except Exception:
        _ApprovalEntry = None
    if _ApprovalEntry is not None:
        return _ApprovalEntry(dict(payload))
    return SimpleNamespace(data=dict(payload), event=threading.Event(), result=None, reason=None)


def _list_all() -> dict:
    h = _FakeHandler()
    routes.handle_get(h, urlparse("/api/approval/pending/all"))
    assert h.status == 200, (h.status, h._body)
    return h.json()


def _poll_pending(sid: str) -> dict:
    h = _FakeHandler()
    routes._handle_approval_pending(h, urlparse(f"/api/approval/pending?session_id={sid}"))
    assert h.status == 200
    return h.json()


def _respond(body: dict) -> _FakeHandler:
    h = _FakeHandler()
    routes._handle_approval_respond(h, body)
    return h


def _cmd(n):
    return {"command": f"rm -rf /tmp/agg-{n}", "description": f"delete {n}",
            "pattern_key": "recursive delete", "pattern_keys": ["recursive delete"]}


def test_aggregate_route_is_dispatched_and_empty_without_pending(queues):
    assert _list_all() == {"approvals": [], "count": 0}


def test_aggregate_lists_every_entry_across_sessions_in_queue_order(queues):
    a = _session(queues)
    b = _session(queues)
    ra.submit_pending(a, _cmd("a1"))
    ra.submit_pending(a, _cmd("a2"))
    ra.submit_pending(b, _cmd("b1"))

    data = _list_all()
    assert data["count"] == 3
    assert [(r["session_id"], r["command"]) for r in data["approvals"]] == [
        (a, "rm -rf /tmp/agg-a1"), (a, "rm -rf /tmp/agg-a2"), (b, "rm -rf /tmp/agg-b1"),
    ]
    for row in data["approvals"]:
        assert row["approval_id"]
        assert row["description"].startswith("delete ")
        assert row["pattern_keys"] == ["recursive delete"]
        assert row["respond"] == {"session_id": row["session_id"], "approval_id": row["approval_id"]}


def test_aggregate_is_stable_and_does_not_consume_entries(queues):
    a = _session(queues)
    ra.submit_pending(a, _cmd("a1"))
    ra.submit_pending(a, _cmd("a2"))
    before = _poll_pending(a)

    first = _list_all()
    second = _list_all()
    assert first == second
    assert _poll_pending(a) == before
    assert before["pending_count"] == 2
    assert before["pending"]["approval_id"] == first["approvals"][0]["approval_id"]


def test_legacy_single_dict_entry_is_listed_with_a_minted_stable_id(queues):
    a = _session(queues)
    with ra._lock:
        ra._pending[a] = _cmd("legacy")

    rows = _list_all()["approvals"]
    assert len(rows) == 1
    assert rows[0]["approval_id"]
    assert _list_all()["approvals"][0]["approval_id"] == rows[0]["approval_id"]
    assert _poll_pending(a)["pending"]["approval_id"] == rows[0]["approval_id"]


def test_gateway_only_producers_are_listed_once_each(queues):
    """A session known only to _gateway_queues is listed; the head producer's
    reconciled mirror and the producer itself are one row, not two."""
    a = _session(queues)
    with ra._lock:
        ra._gateway_queues[a] = [_producer(_cmd("gw1")), _producer(_cmd("gw2"))]

    rows = _list_all()["approvals"]
    assert [r["command"] for r in rows] == ["rm -rf /tmp/agg-gw1", "rm -rf /tmp/agg-gw2"]
    ids = [r["approval_id"] for r in rows]
    assert all(ids) and len(set(ids)) == 2
    assert _poll_pending(a)["pending"]["approval_id"] == ids[0]
    assert _list_all()["approvals"] == rows


def test_run_backed_mirror_and_producer_are_deduplicated_with_respond_identity(queues):
    a = _session(queues)
    payload = dict(_cmd("run"), approval_id="appr-run-1", run_id="run-9111")
    with ra._lock:
        ra._gateway_queues[a] = [_producer(payload)]
    ra.submit_gateway_pending_mirror(a, dict(payload))

    rows = _list_all()["approvals"]
    assert len(rows) == 1
    row = rows[0]
    pending = _poll_pending(a)["pending"]
    assert row["approval_id"] == pending["approval_id"] == "appr-run-1"
    assert row["run_id"] == "run-9111"
    # The internal _gateway_mirror_token is what /api/approval/respond takes as mirror_token.
    assert row["mirror_token"] and row["mirror_token"] == pending["_gateway_mirror_token"]
    assert row["respond"] == {
        "session_id": a, "approval_id": "appr-run-1",
        "run_id": "run-9111", "mirror_token": pending["_gateway_mirror_token"],
    }
    assert "_gateway_mirror_token" not in row


def test_out_of_profile_and_unknown_sessions_are_hidden(queues):
    mine = _session(queues)
    other = _session(queues, profile="work")
    unknown = f"agg9111-unknown-{uuid.uuid4().hex[:8]}"
    ra.submit_pending(mine, _cmd("mine"))
    ra.submit_pending(other, _cmd("secret-other-profile"))
    ra.submit_pending(unknown, _cmd("secret-unknown"))
    with ra._lock:
        ra._pending["../not-a-session"] = [dict(_cmd("secret-unsafe"), approval_id="x")]

    data = _list_all()
    assert [r["session_id"] for r in data["approvals"]] == [mine]
    assert "secret" not in json.dumps(data)

    with patch.object(routes, "_get_active_profile_name", return_value="work"):
        assert [r["session_id"] for r in _list_all()["approvals"]] == [other]


def test_responding_to_a_listed_row_resolves_only_that_entry(queues):
    a = _session(queues)
    ra.submit_pending(a, _cmd("a1"))
    ra.submit_pending(a, _cmd("a2"))
    ra.submit_pending(a, _cmd("a3"))
    target = _list_all()["approvals"][1]

    h = _respond(dict(target["respond"], choice="deny"))
    assert h.status == 200 and h.json().get("ok") is True, h.json()
    assert [r["command"] for r in _list_all()["approvals"]] == [
        "rm -rf /tmp/agg-a1", "rm -rf /tmp/agg-a3",
    ]


def test_stale_local_snapshot_cannot_resolve_successor(queues):
    a = _session(queues)
    ra.submit_pending(a, _cmd("first"))
    stale = _list_all()["approvals"][0]
    assert _respond(dict(stale["respond"], choice="deny")).json().get("ok") is True

    ra.submit_pending(a, _cmd("successor"))
    replay = _respond(dict(stale["respond"], choice="once"))
    assert replay.json().get("ok") is not True, replay.json()
    rows = _list_all()["approvals"]
    assert [r["command"] for r in rows] == ["rm -rf /tmp/agg-successor"]
    assert rows[0]["approval_id"] != stale["approval_id"]


def test_stale_gateway_snapshot_cannot_resolve_successor_on_same_run(queues):
    """Once the listed Gateway approval is replaced by a successor on the same
    run, the snapshot's exact approval_id + run_id + mirror_token names nothing
    live and is rejected before any relay to the Gateway run."""
    a = _session(queues)
    payload = dict(_cmd("gw-first"), approval_id="appr-first", run_id="run-9111")
    with ra._lock:
        ra._gateway_queues[a] = [_producer(payload)]
    ra.submit_gateway_pending_mirror(a, dict(payload))
    stale = _list_all()["approvals"][0]

    successor = dict(_cmd("gw-successor"), approval_id="appr-successor", run_id="run-9111")
    with ra._lock:
        ra._gateway_queues[a] = [_producer(successor)]
    ra.submit_gateway_pending_mirror(a, dict(successor))
    live = _list_all()["approvals"]
    assert [r["command"] for r in live] == ["rm -rf /tmp/agg-gw-successor"]
    assert live[0]["mirror_token"] != stale["mirror_token"]

    relayed = []
    with patch.object(routes, "_relay_gateway_run_approval",
                      side_effect=lambda *a, **k: relayed.append((a, k))):
        replay = _respond(dict(stale["respond"], choice="once"))
    assert replay.json().get("ok") is not True, replay.json()
    assert relayed == []
    assert _list_all()["approvals"] == live
