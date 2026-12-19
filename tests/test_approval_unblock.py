"""
Tests for fix/approval-stuck-thinking:
Verify that /api/approval/respond correctly unblocks gateway approval queues
and that the approval module exports the symbols streaming.py and routes.py
need to prevent the UI getting stuck in "Thinking…" during dangerous commands.
"""

import json
import threading
import uuid
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

import pytest

# Import approval internals — shared module-level state within this process.
# The HTTP tests use the test server (port 8788, separate process).
# The unit tests operate directly on the module.
try:
    from tools.approval import (
        register_gateway_notify,
        unregister_gateway_notify,
        resolve_gateway_approval,
        _gateway_queues,
        _gateway_notify_cbs,
        _lock,
    )
    # _ApprovalEntry moved out of tools.approval into tools.approval_gateway_wait
    # (#9008). Import it from the new home and fall back to the old one so the
    # module still imports against older agent checkouts.
    # Agent v0.23.6 moved it again, to approval.gateway_wait.
    from api.agent_compat import agent_attr
    _ApprovalEntry = agent_attr(
        "tools.approval", "_ApprovalEntry", ("tools.approval_gateway_wait", "approval.gateway_wait")
    )
    # has_pending and pop_pending were removed from tools.approval when the
    # agent renamed has_pending -> has_blocking_approval (gateway queue check)
    # and removed the polling-mode pop_pending. Routes now check _pending
    # directly. These symbols are no longer part of the public API.
    APPROVAL_AVAILABLE = True
except ImportError:
    APPROVAL_AVAILABLE = False

pytestmark = pytest.mark.skipif(
    not APPROVAL_AVAILABLE,
    reason="tools.approval not available in this environment"
)

from tests._pytest_port import BASE


REPO_ROOT = Path(__file__).resolve().parents[1]
STREAMING_SRC = (REPO_ROOT / "api" / "streaming.py").read_text(encoding="utf-8")


def get(path):
    url = BASE + path
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())


def post(path, body=None):
    url = BASE + path
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(url, data=data,
          headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read()), r.status
    except urllib.error.HTTPError as e:
        return json.loads(e.read()), e.code


# ── Unit tests (in-process, no HTTP server needed) ──────────────────────────

class TestGatewayApprovalUnblocking:
    """Unit tests for the gateway queue unblocking mechanism."""

    def test_resolve_gateway_approval_sets_event(self):
        """resolve_gateway_approval() must set the entry's event and store the result."""
        sid = f"unit-resolve-{uuid.uuid4().hex[:8]}"
        data = {"command": "rm -rf /tmp/x", "description": "recursive delete"}
        entry = _ApprovalEntry(data)
        with _lock:
            _gateway_queues.setdefault(sid, []).append(entry)

        resolved = resolve_gateway_approval(sid, "once", resolve_all=False)
        assert resolved == 1
        assert entry.event.is_set()
        assert entry.result == "once"

        # Queue should be cleaned up
        with _lock:
            assert sid not in _gateway_queues

    def test_resolve_gateway_approval_deny(self):
        """Deny choice is propagated correctly."""
        sid = f"unit-deny-{uuid.uuid4().hex[:8]}"
        entry = _ApprovalEntry({"command": "pkill -9 x", "description": "force kill"})
        with _lock:
            _gateway_queues.setdefault(sid, []).append(entry)

        resolve_gateway_approval(sid, "deny")
        assert entry.result == "deny"

    def test_resolve_gateway_approval_no_queue_is_harmless(self):
        """resolve_gateway_approval with no queue entry returns 0, no crash."""
        sid = f"unit-no-queue-{uuid.uuid4().hex[:8]}"
        result = resolve_gateway_approval(sid, "once")
        assert result == 0

    def test_resolve_all_unblocks_multiple_entries(self):
        """resolve_all=True unblocks every pending entry in the queue."""
        sid = f"unit-resolve-all-{uuid.uuid4().hex[:8]}"
        entries = [_ApprovalEntry({"command": f"cmd{i}"}) for i in range(3)]
        with _lock:
            _gateway_queues[sid] = list(entries)

        resolved = resolve_gateway_approval(sid, "session", resolve_all=True)
        assert resolved == 3
        for e in entries:
            assert e.event.is_set()
            assert e.result == "session"

    def test_register_and_fire_notify_cb(self):
        """register_gateway_notify stores the cb; calling it delivers approval data."""
        sid = f"unit-notify-{uuid.uuid4().hex[:8]}"
        fired = []
        register_gateway_notify(sid, lambda d: fired.append(d))

        with _lock:
            cb = _gateway_notify_cbs.get(sid)
        assert cb is not None

        data = {"command": "test", "description": "test"}
        cb(data)
        assert fired == [data]

        unregister_gateway_notify(sid)

    def test_unregister_clears_cb_and_signals_entries(self):
        """unregister_gateway_notify removes cb and unblocks any queued entries."""
        sid = f"unit-unreg-{uuid.uuid4().hex[:8]}"
        register_gateway_notify(sid, lambda d: None)

        entry = _ApprovalEntry({"command": "x"})
        with _lock:
            _gateway_queues.setdefault(sid, []).append(entry)

        unregister_gateway_notify(sid)

        assert entry.event.is_set(), "unregister should signal blocked entries"
        with _lock:
            assert sid not in _gateway_notify_cbs
            assert sid not in _gateway_queues

    def test_streaming_approval_integration(self):
        """
        End-to-end unit simulation of the streaming.py fix:
        1. streaming.py registers notify_cb
        2. check_all_command_guards fires notify_cb (pushing approval SSE)
        3. User responds — resolve_gateway_approval unblocks agent thread
        4. Agent thread sees choice and continues
        """
        sid = f"unit-e2e-{uuid.uuid4().hex[:8]}"
        approval_events_sent = []

        # Step 1: streaming.py registers the notify callback
        def _approval_notify_cb(approval_data):
            approval_events_sent.append(approval_data)  # would be put('approval', ...)
        register_gateway_notify(sid, _approval_notify_cb)

        # Step 2: check_all_command_guards fires the callback and queues an entry
        approval_data = {
            "command": "rm -rf /tmp/test",
            "pattern_key": "recursive delete",
            "pattern_keys": ["recursive delete"],
            "description": "recursive delete",
        }
        entry = _ApprovalEntry(approval_data)
        with _lock:
            _gateway_queues.setdefault(sid, []).append(entry)
        # notify_cb fires synchronously (gateway notifies user)
        with _lock:
            cb = _gateway_notify_cbs.get(sid)
        cb(approval_data)

        assert len(approval_events_sent) == 1, "approval SSE event should have been queued"

        # Step 3: user responds via /api/approval/respond → resolve_gateway_approval
        resolved = resolve_gateway_approval(sid, "once")
        assert resolved == 1

        # Step 4: agent thread is unblocked with the correct choice
        assert entry.event.is_set()
        assert entry.result == "once"

        # Cleanup
        unregister_gateway_notify(sid)


# ── Symbol existence tests ───────────────────────────────────────────────────

class TestApprovalModuleExports:
    """Verify the module exports all symbols that streaming.py and routes.py need."""

    def test_register_gateway_notify_exported(self):
        import tools.approval as ap
        assert hasattr(ap, "register_gateway_notify"), \
            "tools.approval must export register_gateway_notify"

    def test_unregister_gateway_notify_exported(self):
        import tools.approval as ap
        assert hasattr(ap, "unregister_gateway_notify"), \
            "tools.approval must export unregister_gateway_notify"

    def test_resolve_gateway_approval_exported(self):
        import tools.approval as ap
        assert hasattr(ap, "resolve_gateway_approval"), \
            "tools.approval must export resolve_gateway_approval"

    def test_approval_entry_exported(self):
        import tools.approval as ap
        assert hasattr(ap, "_ApprovalEntry"), \
            "tools.approval must export _ApprovalEntry"

    def test_streaming_fallback_uses_blocking_approval_contract(self):
        assert "has_blocking_approval as _has_blocking_approval" in STREAMING_SRC, \
            "streaming fallback must use has_blocking_approval from tools.approval"
        assert "has_pending as _has_pending" not in STREAMING_SRC, \
            "streaming fallback must not import removed has_pending"

    def test_notify_callback_mirrors_polling_state_before_sse(self):
        cb_start = STREAMING_SRC.find("def _approval_notify_cb(approval_data):")
        assert cb_start != -1, "_approval_notify_cb must exist"
        cb_end = STREAMING_SRC.find("_reg_notify(session_id, _approval_notify_cb)", cb_start)
        cb_body = STREAMING_SRC[cb_start:cb_end]
        assert "auto_resolved, head, total = _settle_pending_for_polling(" in cb_body, \
            "approval notify callback must settle admission at the YOLO handoff boundary"
        assert "if auto_resolved and head is None:" in cb_body, \
            "an auto-resolved local approval must not publish a stale card"
        assert '"pending_count": total' in cb_body, \
            "approval notify callback must publish the reconciled pending count"
        assert "put('approval', approval_data)" in cb_body, \
            "approval notify callback must still push the SSE event"

    def test_reversed_local_callbacks_publish_all_parked_entries(self):
        """The local producer must count every exact parked entry, not only its head."""
        import api.route_approvals as ra
        from api import routes

        sid = f"unit-reversed-local-{uuid.uuid4().hex[:8]}"
        entry_a = _ApprovalEntry({
            "command": "same-command",
            "description": "same-description",
            "pattern_key": "same-pattern",
            "pattern_keys": ["same-pattern"],
        })
        entry_b = _ApprovalEntry(dict(entry_a.data))
        events = []
        with _lock:
            _gateway_queues[sid] = [entry_a, entry_b]
            ra._pending.pop(sid, None)

        def local_producer(approval_data):
            head, total = ra.submit_gateway_pending_mirror(sid, approval_data)
            events.append((head, total))

        try:
            local_producer(entry_b.data)
            local_producer(entry_a.data)

            assert [total for _head, total in events] == [2, 2]
            assert all(head["command"] == "same-command" for head, _total in events)
            head_id = events[0][0]["approval_id"]
            assert head_id == events[1][0]["approval_id"]
            assert routes._resolve_approval_legacy(sid, head_id, "once") is True
            assert entry_a.event.is_set()
            assert not entry_b.event.is_set()
            with _lock:
                successor = ra._pending[sid][0]
            assert successor["approval_id"] != head_id
            with _lock:
                assert ra.reconcile_gateway_pending_mirror_locked(sid)[1] == 1
        finally:
            with _lock:
                ra._pending.pop(sid, None)
                _gateway_queues.pop(sid, None)
                ra._pending.pop(sid, None)


# ── HTTP regression tests (test server, port 8788) ───────────────────────────

class TestApprovalHTTPEndpoints:
    """
    Regression tests for /api/approval/respond against the live test server.
    These verify that the HTTP layer behaves correctly — they don't rely on
    in-process module state shared with the server subprocess.
    """

    def test_respond_returns_ok_no_pending(self):
        """respond with no pending entry returns ok (no crash, no 500)."""
        sid = f"http-no-pending-{uuid.uuid4().hex[:8]}"
        result, status = post("/api/approval/respond", {
            "session_id": sid,
            "choice": "deny",
        })
        assert status == 200
        assert result["ok"] is True

    def test_respond_clears_injected_pending(self):
        """Inject a pending entry, respond, verify it's cleared."""
        sid = f"http-clear-{uuid.uuid4().hex[:8]}"
        cmd = "rm -rf /tmp/testdir"

        inject = get(f"/api/approval/inject_test?session_id={urllib.parse.quote(sid)}"
                     f"&pattern_key=recursive+delete&command={urllib.parse.quote(cmd)}")
        assert inject["ok"] is True

        data = get(f"/api/approval/pending?session_id={urllib.parse.quote(sid)}")
        assert data["pending"] is not None

        result, status = post("/api/approval/respond", {
            "session_id": sid,
            "choice": "deny",
        })
        assert status == 200
        assert result["ok"] is True

        data2 = get(f"/api/approval/pending?session_id={urllib.parse.quote(sid)}")
        assert data2["pending"] is None, "pending should be cleared after respond"

    def test_respond_rejects_invalid_choice(self):
        """respond with an unknown choice returns 400."""
        result, status = post("/api/approval/respond", {
            "session_id": "some-session",
            "choice": "INVALID",
        })
        assert status == 400

    def test_respond_requires_session_id(self):
        """respond without session_id returns 400."""
        result, status = post("/api/approval/respond", {"choice": "deny"})
        assert status == 400

    def test_respond_session_choice_clears_pending(self):
        """Inject pending, respond with 'session', verify cleared."""
        sid = f"http-session-{uuid.uuid4().hex[:8]}"
        inject = get(f"/api/approval/inject_test?session_id={urllib.parse.quote(sid)}"
                     f"&pattern_key=force+kill+processes&command=pkill+-9+something")
        assert inject["ok"] is True

        result, status = post("/api/approval/respond", {
            "session_id": sid,
            "choice": "session",
        })
        assert status == 200
        assert result["choice"] == "session"

        data = get(f"/api/approval/pending?session_id={urllib.parse.quote(sid)}")
        assert data["pending"] is None

    def test_pending_route_falls_back_to_gateway_queue(self, monkeypatch):
        """GET /api/approval/pending must surface gateway-only approvals when _pending is empty."""
        from api import routes as r

        sid = f"http-gateway-fallback-{uuid.uuid4().hex[:8]}"
        payload = {
            "command": "rm -rf /tmp/gateway-only",
            "pattern_key": "recursive delete",
            "pattern_keys": ["recursive delete"],
            "description": "recursive delete",
        }
        captured = {}

        def fake_j(handler, data, status=200, extra_headers=None):
            captured["payload"] = data
            captured["status"] = status
            return data

        monkeypatch.setattr(r, "j", fake_j)
        with _lock:
            r._pending.pop(sid, None)
            r._gateway_queues[sid] = [_ApprovalEntry(payload)]

        try:
            parsed = urllib.parse.urlparse(f"/api/approval/pending?session_id={urllib.parse.quote(sid)}")
            r._handle_approval_pending(object(), parsed)
            assert captured["status"] == 200
            assert captured["payload"]["pending"]["command"] == payload["command"]
            assert captured["payload"]["pending_count"] == 1
        finally:
            with _lock:
                r._pending.pop(sid, None)
                r._gateway_queues.pop(sid, None)

    def test_stale_gateway_mirror_does_not_mask_next_live_approval(self, monkeypatch):
        """A stale mirrored gateway approval must not outlive its live queue head."""
        from api import routes as r
        from api import route_approvals as ra

        sid = f"http-gateway-stale-{uuid.uuid4().hex[:8]}"
        approval_a = {
            "command": "rm -rf /tmp/stale-a",
            "pattern_key": "recursive delete",
            "pattern_keys": ["recursive delete"],
            "description": "recursive delete",
        }
        approval_b = {
            "command": "rm -rf /tmp/live-b",
            "pattern_key": "recursive delete",
            "pattern_keys": ["recursive delete"],
            "description": "recursive delete",
        }
        captured = {}

        def fake_j(handler, data, status=200, extra_headers=None):
            captured["payload"] = data
            captured["status"] = status
            return data

        monkeypatch.setattr(r, "j", fake_j)
        with _lock:
            r._pending.pop(sid, None)
            r._gateway_queues.pop(sid, None)
            entry_a = _ApprovalEntry(approval_a)
            r._gateway_queues[sid] = [entry_a]
        try:
            # Production notifies WebUI with a COPY of the entry payload
            # (core: notify_cb(dict(entry.data))), which carries the entry's
            # stamped request_id — pass that faithful copy, not the pre-stamp
            # source dict, so the mirror matches its producer the way it does
            # in production.
            ra.submit_gateway_pending_mirror(sid, dict(entry_a.data))
            with _lock:
                r._gateway_queues.pop(sid, None)
                entry_b = _ApprovalEntry(approval_b)
                r._gateway_queues[sid] = [entry_b]
            ra.submit_gateway_pending_mirror(sid, dict(entry_b.data))

            parsed = urllib.parse.urlparse(f"/api/approval/pending?session_id={urllib.parse.quote(sid)}")
            r._handle_approval_pending(object(), parsed)
            assert captured["status"] == 200
            assert captured["payload"]["pending"]["command"] == approval_b["command"]
            assert captured["payload"]["pending_count"] == 1

            with _lock:
                queue = r._pending.get(sid)
                assert isinstance(queue, list)
                assert len(queue) == 1
                assert queue[0]["command"] == approval_b["command"]

            assert r._resolve_approval_legacy(sid, "", "once") is True
            with _lock:
                assert sid not in r._pending
                assert sid not in r._gateway_queues
        finally:
            with _lock:
                r._pending.pop(sid, None)
                r._gateway_queues.pop(sid, None)

    def test_gateway_mirror_token_stable_across_reconciles(self, monkeypatch):
        """Two reconciles of the same _ApprovalEntry must keep the same approval_id."""
        from api import routes as r
        from api import route_approvals as ra

        sid = f"http-token-stable-{uuid.uuid4().hex[:8]}"
        approval = {
            "command": "rm -rf /tmp/token-test",
            "pattern_key": "recursive delete",
            "pattern_keys": ["recursive delete"],
            "description": "recursive delete",
        }

        entry = _ApprovalEntry(approval)
        with _lock:
            r._pending.pop(sid, None)
            r._gateway_queues[sid] = [entry]
        try:
            with _lock:
                head1, total1, _ = ra.reconcile_gateway_pending_mirror_locked(sid)
            aid1 = head1["approval_id"]
            token1 = head1[ra._GATEWAY_MIRROR_TOKEN]

            with _lock:
                head2, total2, _ = ra.reconcile_gateway_pending_mirror_locked(sid)
            aid2 = head2["approval_id"]
            token2 = head2[ra._GATEWAY_MIRROR_TOKEN]

            assert token1 == token2, "token must be stable across reconciles"
            assert aid1 == aid2, "approval_id must be stable across reconciles"
        finally:
            with _lock:
                r._pending.pop(sid, None)
                r._gateway_queues.pop(sid, None)
                pass  # no external token state to clean

    def test_stale_explicit_approval_id_does_not_resolve_live_gateway_head(self, monkeypatch):
        """A stale explicit approval_id must not resolve the next live gateway head."""
        from api import routes as r
        from api import route_approvals as ra

        sid = f"http-stale-id-{uuid.uuid4().hex[:8]}"
        approval_a = {
            "command": "rm -rf /tmp/stale-a",
            "pattern_key": "recursive delete",
            "pattern_keys": ["recursive delete"],
            "description": "recursive delete",
        }
        approval_b = {
            "command": "rm -rf /tmp/live-b",
            "pattern_key": "recursive delete",
            "pattern_keys": ["recursive delete"],
            "description": "recursive delete",
        }

        entry_a = _ApprovalEntry(approval_a)
        with _lock:
            r._pending.pop(sid, None)
            r._gateway_queues[sid] = [entry_a]
        try:
            # Faithful to production: submit the stamped copy (see note above).
            ra.submit_gateway_pending_mirror(sid, dict(entry_a.data))
            with _lock:
                mirror_aid_a = r._pending[sid][0]["approval_id"]

            with _lock:
                r._gateway_queues.pop(sid, None)
            entry_b = _ApprovalEntry(approval_b)
            with _lock:
                r._gateway_queues[sid] = [entry_b]
            ra.submit_gateway_pending_mirror(sid, dict(entry_b.data))

            resolved = r._resolve_approval_legacy(sid, mirror_aid_a, "once")
            assert resolved is False, "stale approval_id must not resolve live B"
            assert not entry_b.event.is_set(), "live B must not be unblocked by stale A"
        finally:
            with _lock:
                r._pending.pop(sid, None)
                r._gateway_queues.pop(sid, None)
                pass  # no external token state to clean

    def test_gateway_mirror_without_run_id_and_no_producer_returns_explicit_conflict(self, monkeypatch):
        """A no-run mirror stays actionable when no local producer is parked."""
        from api import routes as r
        from api import route_approvals as ra
        from api.gateway_chat import _STREAM_RUN_IDS

        sid = f"http-gateway-no-run-{uuid.uuid4().hex[:8]}"
        stream_id = f"stream-no-run-{uuid.uuid4().hex[:8]}"
        approval = {
            "command": "rm -rf /tmp/no-run",
            "pattern_key": "recursive delete",
            "pattern_keys": ["recursive delete"],
            "description": "recursive delete",
        }
        captured = {}

        def fake_j(handler, data, status=200, extra_headers=None):
            captured["payload"] = data
            captured["status"] = status
            return data

        monkeypatch.setattr(r, "j", fake_j)
        monkeypatch.setattr(r, "get_session", lambda _sid: SimpleNamespace(active_stream_id=stream_id))
        # The relay-unavailable 409 is gateway-deployment behaviour: it only
        # fires when the WebUI actually runs the gateway chat backend. On the
        # default local backend a mirrored approval is resolved locally
        # instead (see test_issue4771_local_approval_regression.py). Pin the
        # gateway backend so this test exercises the intended 409 path.
        monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")

        with _lock:
            r._pending.pop(sid, None)
            r._gateway_queues.pop(sid, None)
            _STREAM_RUN_IDS.pop(stream_id, None)
        try:
            ra.submit_gateway_pending_mirror(sid, approval)
            with _lock:
                approval_id = r._pending[sid][0]["approval_id"]

            r._handle_approval_respond(
                object(),
                {"session_id": sid, "choice": "once", "approval_id": approval_id},
            )

            assert captured["status"] == 409
            assert captured["payload"] == {
                "ok": False,
                "choice": "once",
                "relayed": False,
                "code": "gateway_run_unavailable",
                "error": r._GATEWAY_APPROVAL_RELAY_UNAVAILABLE,
            }
            with _lock:
                pending_queue = r._pending.get(sid)
                assert isinstance(pending_queue, list)
                assert len(pending_queue) == 1
                assert pending_queue[0]["approval_id"] == approval_id
                assert sid not in r._gateway_queues
        finally:
            with _lock:
                r._pending.pop(sid, None)
                r._gateway_queues.pop(sid, None)
                _STREAM_RUN_IDS.pop(stream_id, None)

    def test_identity_v1_non_head_run_approval_settles_exact_producer(self, monkeypatch):
        """A relayed non-head run approval must wake only its own parked waiter."""
        from api import route_approvals as ra
        from api import routes as r

        sid = f"identity-v1-non-head-{uuid.uuid4().hex[:8]}"
        run_id = f"run-identity-v1-{uuid.uuid4().hex[:8]}"
        head = {
            "approval_id": "head-approval",
            "run_id": run_id,
            "command": "head command",
            "_gateway_agent_identity_v1": True,
        }
        target = {
            "approval_id": "target-approval",
            "run_id": run_id,
            "command": "target command",
            "_gateway_agent_identity_v1": True,
        }
        head_entry = _ApprovalEntry(dict(head))
        target_entry = _ApprovalEntry(dict(target))
        captured = {}
        relays = []

        def fake_j(_handler, data, status=200, extra_headers=None):
            captured.update(payload=data, status=status)
            return data

        def fake_respond(_self, got_run_id, got_approval_id, choice):
            relays.append((got_run_id, got_approval_id, choice))
            return {"resolved": 1}

        monkeypatch.setattr(r, "j", fake_j)
        monkeypatch.setattr("api.runner_client.HttpRunnerClient.respond_approval", fake_respond)
        monkeypatch.setattr(
            "api.config.gateway_supports_approval_identity_v1", lambda *_args: True
        )
        with _lock:
            r._pending.pop(sid, None)
            r._gateway_queues[sid] = [head_entry, target_entry]
        try:
            ra.submit_gateway_pending_mirror(sid, dict(target_entry.data))
            mirror = ra.gateway_pending_mirror(
                sid, approval_id=target["approval_id"], run_id=run_id
            )
            assert mirror is not None

            r._handle_approval_respond(
                object(),
                {
                    "session_id": sid,
                    "choice": "deny",
                    "approval_id": target["approval_id"],
                    "run_id": run_id,
                    "mirror_token": mirror[ra._GATEWAY_MIRROR_TOKEN],
                },
            )

            assert captured == {
                "payload": {"ok": True, "choice": "deny", "relayed": True},
                "status": 200,
            }
            assert relays == [(run_id, target["approval_id"], "deny")]
            assert target_entry.event.is_set()
            assert target_entry.result == "deny"
            assert not head_entry.event.is_set()
            with _lock:
                assert r._gateway_queues[sid] == [head_entry]
            for _ in range(2):
                with _lock:
                    ra.reconcile_gateway_pending_mirror_locked(sid)
                assert ra.gateway_pending_mirror(
                    sid, approval_id=target["approval_id"], run_id=run_id
                ) is None
        finally:
            with _lock:
                r._pending.pop(sid, None)
                r._gateway_queues.pop(sid, None)

    def test_gateway_mirror_without_run_id_with_one_producer_resolves_exactly(self, monkeypatch):
        """A no-run mirror retires only after its exact local producer resolves."""
        from api import routes as r
        from api import route_approvals as ra
        from api.gateway_chat import _STREAM_RUN_IDS

        sid = f"http-gateway-local-{uuid.uuid4().hex[:8]}"
        stream_id = f"stream-local-{uuid.uuid4().hex[:8]}"
        approval = {"command": "rm -rf /tmp/local", "description": "local"}
        sibling = {"command": "rm -rf /tmp/sibling", "description": "sibling"}
        captured = {}

        def fake_j(handler, data, status=200, extra_headers=None):
            captured["payload"] = data
            captured["status"] = status
            return data

        monkeypatch.setattr(r, "j", fake_j)
        monkeypatch.setattr(r, "get_session", lambda _sid: SimpleNamespace(active_stream_id=stream_id))
        monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")
        entry = _ApprovalEntry(approval)
        sibling_entry = _ApprovalEntry(sibling)
        with _lock:
            r._pending.pop(sid, None)
            r._gateway_queues[sid] = [entry, sibling_entry]
        try:
            # Faithful to production: submit the stamped copy (see note above).
            ra.submit_gateway_pending_mirror(sid, dict(entry.data))
            with _lock:
                approval_id = r._pending[sid][0]["approval_id"]

            r._handle_approval_respond(
                object(), {"session_id": sid, "choice": "once", "approval_id": approval_id}
            )

            assert captured["status"] == 200
            assert captured["payload"] == {"ok": True, "choice": "once", "local_retired": True}
            assert entry.event.is_set()
            assert entry.result == "once"
            assert not sibling_entry.event.is_set()
            with _lock:
                assert r._pending[sid][0]["command"] == sibling["command"]
        finally:
            with _lock:
                r._pending.pop(sid, None)
                r._gateway_queues.pop(sid, None)
                _STREAM_RUN_IDS.pop(stream_id, None)

    def test_gateway_no_run_mirror_survives_pending_and_attention_reads_until_explicit_teardown(self, monkeypatch):
        """A missing-producer 409 stays visible until a real teardown retires it."""
        from api import routes as r
        from api import route_approvals as ra
        from api.gateway_chat import _STREAM_RUN_IDS, _cleanup_gateway_pending_mirror

        sid = f"http-gateway-race-{uuid.uuid4().hex[:8]}"
        stream_id = f"stream-race-{uuid.uuid4().hex[:8]}"
        approval = {"command": "rm -rf /tmp/race", "description": "race"}
        captured = {}

        def fake_j(handler, data, status=200, extra_headers=None):
            captured["payload"] = data
            captured["status"] = status
            return data

        monkeypatch.setattr(r, "j", fake_j)
        monkeypatch.setattr(r, "get_session", lambda _sid: SimpleNamespace(active_stream_id=stream_id))
        monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")
        entry = _ApprovalEntry(approval)
        with _lock:
            r._pending.pop(sid, None)
            r._gateway_queues[sid] = [entry]
        try:
            ra.submit_gateway_pending_mirror(sid, approval)
            with _lock:
                approval_id = r._pending[sid][0]["approval_id"]
                r._gateway_queues.pop(sid, None)

            r._handle_approval_respond(
                object(), {"session_id": sid, "choice": "once", "approval_id": approval_id}
            )

            assert captured["status"] == 409
            assert captured["payload"] == {
                "ok": False,
                "choice": "once",
                "relayed": False,
                "code": "gateway_run_unavailable",
                "error": r._GATEWAY_APPROVAL_RELAY_UNAVAILABLE,
            }
            assert not entry.event.is_set()
            pending = r._handle_approval_pending(
                object(), urllib.parse.urlparse(
                    f"/api/approval/pending?session_id={urllib.parse.quote(sid)}"
                )
            )
            assert pending["pending"]["approval_id"] == approval_id
            assert pending["pending_count"] == 1
            assert r._session_attention_summary(sid) == {
                "kind": "approval", "count": 1, "severity": "critical"
            }
            _cleanup_gateway_pending_mirror(sid)
            pending = r._handle_approval_pending(
                object(), urllib.parse.urlparse(
                    f"/api/approval/pending?session_id={urllib.parse.quote(sid)}"
                )
            )
            assert pending == {"pending": None, "pending_count": 0}
            assert r._session_attention_summary(sid) is None
        finally:
            with _lock:
                r._pending.pop(sid, None)
                r._gateway_queues.pop(sid, None)
                _STREAM_RUN_IDS.pop(stream_id, None)

    def test_gateway_no_run_non_head_response_resolves_only_exact_producer(self, monkeypatch):
        """An exact non-head response wakes only its matching producer."""
        from api import routes as r
        from api import route_approvals as ra

        sid = f"http-gateway-non-head-{uuid.uuid4().hex[:8]}"
        approval_a = {"command": "rm -rf /tmp/a", "description": "a"}
        approval_b = {"command": "rm -rf /tmp/b", "description": "b"}
        entry_a = _ApprovalEntry(approval_a)
        entry_b = _ApprovalEntry(approval_b)
        captured = {}

        def fake_j(handler, data, status=200, extra_headers=None):
            captured["payload"] = data
            captured["status"] = status
            return data

        monkeypatch.setattr(r, "j", fake_j)
        monkeypatch.setattr(r, "get_session", lambda _sid: SimpleNamespace(active_stream_id=None))
        monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")
        with _lock:
            r._pending.pop(sid, None)
            r._gateway_queues[sid] = [entry_a, entry_b]
        try:
            # Faithful to production: submit the stamped copies (see note above).
            ra.submit_gateway_pending_mirror(sid, dict(entry_a.data))
            ra.submit_gateway_pending_mirror(sid, dict(entry_b.data))
            with _lock:
                approval_b_id = next(
                    item["approval_id"] for item in r._pending[sid]
                    if item["command"] == approval_b["command"]
                )
            r._handle_approval_respond(
                object(), {"session_id": sid, "choice": "once", "approval_id": approval_b_id}
            )
            assert captured["status"] == 200
            assert entry_b.event.is_set()
            assert entry_b.result == "once"
            assert not entry_a.event.is_set()
            pending = r._handle_approval_pending(
                object(), urllib.parse.urlparse(
                    f"/api/approval/pending?session_id={urllib.parse.quote(sid)}"
                )
            )
            assert pending["pending"]["command"] == approval_a["command"]
            assert pending["pending_count"] == 1
        finally:
            with _lock:
                r._pending.pop(sid, None)
                r._gateway_queues.pop(sid, None)
