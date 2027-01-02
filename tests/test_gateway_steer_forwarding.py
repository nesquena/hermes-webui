"""Gateway-owned Steer is forwarded to POST /v1/runs/{run_id}/steer.

Before this, every Gateway-backend steer returned ``gateway_steer_queued`` and
the browser queued the text as a new turn instead of steering the live run.
"""
import json
import queue
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from api import config, gateway_chat, streaming
from tests.test_real_steer import _captured_response, _make_handler, _post_chat_steer


class _GatewayStub(BaseHTTPRequestHandler):
    status = 200
    body = {"object": "hermes.run.steer", "run_id": "run_1", "accepted": True}
    calls: list = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        type(self).calls.append((self.path, json.loads(self.rfile.read(length) or b"{}"),
                                 self.headers.get("Authorization")))
        raw = json.dumps(type(self).body).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


@pytest.fixture
def gateway(monkeypatch):
    _GatewayStub.calls = []
    _GatewayStub.status = 200
    _GatewayStub.body = {"object": "hermes.run.steer", "run_id": "run_1", "accepted": True}
    srv = HTTPServer(("127.0.0.1", 0), _GatewayStub)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_port}"
    gateway_chat._STREAM_ENDPOINTS["run"] = (base, "k3y")
    monkeypatch.setattr(config, "SESSION_AGENT_CACHE", {})
    monkeypatch.setattr(config, "STREAMS", {"run": queue.Queue()})
    monkeypatch.setattr(config, "AGENT_INSTANCES", {})
    monkeypatch.setattr(config, "STREAM_SESSION_OWNERS", {"run": "sid"})
    monkeypatch.setattr(config, "ACTIVE_RUNS", {
        "run": {"session_id": "sid", "phase": "running", "backend": "gateway"}})
    monkeypatch.setattr(streaming, "get_session", lambda sid: SimpleNamespace(active_stream_id="run"))
    gateway_chat._mark_gateway_run_starting("run")
    gateway_chat._publish_gateway_run_id("run", "run_1")
    yield _GatewayStub
    gateway_chat._STREAM_RUN_IDS.pop("run", None)
    gateway_chat._STREAM_RUN_LIFECYCLE.pop("run", None)
    gateway_chat._STREAM_ENDPOINTS.pop("run", None)
    srv.shutdown()


def steer():
    h = _make_handler()
    _post_chat_steer(h, {"session_id": "sid", "text": "go left"})
    return _captured_response(h)


def test_gateway_steer_is_delivered_to_the_live_run(gateway):
    assert steer() == {"accepted": True, "fallback": None, "stream_id": "run"}
    assert gateway.calls == [(
        "/v1/runs/run_1/steer",
        {"input": "go left", "session_id": "sid", "steer_id": "steer-test"},
        "Bearer k3y",
    )]


def test_gateway_steer_forwards_composite_identity(gateway):
    assert steer() == {"accepted": True, "fallback": None, "stream_id": "run"}
    assert gateway.calls == [(
        "/v1/runs/run_1/steer",
        {"input": "go left", "session_id": "sid", "steer_id": "steer-test"},
        "Bearer k3y",
    )]


def test_socket_steer_forwards_composite_identity_and_refuses_incomplete_identity(monkeypatch):
    from api import gateway_sessions

    calls = []

    def control(run_id, action, **params):
        calls.append((run_id, action, params))
        return {"status": "queued"}

    monkeypatch.setattr(gateway_sessions, "control", control)
    accepted = gateway_chat.steer_gateway_run(
        "session:run_123", "go left", "http://gateway", "k3y",
        session_id="sid", steer_id="steer-test",
    )
    assert accepted == gateway_chat.GATEWAY_STEER_ACCEPTED
    assert calls == [(
        "session:run_123", "steer",
        {"text": "go left", "session_id": "sid", "steer_id": "steer-test"},
    )]

    for identity in ({"session_id": "sid"}, {"steer_id": "steer-test"}):
        assert gateway_chat.steer_gateway_run(
            "session:run_123", "go left", "http://gateway", "k3y", **identity
        ) == gateway_chat.GATEWAY_STEER_REFUSED
    assert len(calls) == 1


def test_gateway_relay_requires_complete_composite_identity():
    events = []
    gateway_chat._relay_gateway_pending_steer(
        "sid",
        {
            "event": "run.completed",
            "pending_steer": "go left",
            "pending_steer_session_id": "sid",
            "pending_steer_id": "steer-42",
        },
        lambda e, d: events.append((e, d)),
    )
    assert events == [(
        "pending_steer_leftover",
        {"session_id": "sid", "steer_id": "steer-42", "text": "go left"},
    )]


def test_gateway_relay_fails_closed_without_complete_identity():
    events = []
    for payload in (
        {"pending_steer": "go left"},
        {"pending_steer": "go left", "pending_steer_id": "steer-42"},
        {"pending_steer": "go left", "pending_steer_session_id": "sid"},
        {
            "pending_steer": "go left",
            "pending_steer_session_id": "other",
            "pending_steer_id": "steer-42",
        },
    ):
        gateway_chat._relay_gateway_pending_steer(
            "sid", payload, lambda e, d: events.append((e, d))
        )
    assert events == []


@pytest.mark.parametrize("status,body", [
    (409, {"error": {"code": "run_not_accepting_steer"}}),
    (200, {"accepted": False}),
    (404, {"error": {"code": "not_found"}}),
])
def test_gateway_refusal_keeps_the_queue_fallback(gateway, status, body):
    gateway.status, gateway.body = status, body
    assert steer() == {"accepted": False, "fallback": "gateway_steer_queued", "stream_id": "run"}
    assert len(gateway.calls) == 1


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_gateway_server_error_is_uncertain_not_queued(gateway, status):
    """Greptile 4237625017: a proxy 502/504 may follow an accepted steer; re-queueing could deliver it twice."""
    gateway.status, gateway.body = status, {"error": "bad gateway"}
    assert steer() == {"accepted": False, "fallback": "gateway_steer_uncertain", "stream_id": "run"}
    assert len(gateway.calls) == 1


def test_steer_is_not_sent_to_process_gateway_when_owner_endpoint_is_gone(gateway, monkeypatch):
    """Greptile 4237625023: worker cleanup removed the reattached run's endpoint; the
    steer must not fall back to the process Gateway (which does not own the run)."""
    base, _ = gateway_chat._STREAM_ENDPOINTS.pop("run")
    # The process Gateway is reachable (the stub), so any fallback would record a call.
    monkeypatch.setattr(gateway_chat, "_gateway_base_url", lambda cfg: base)
    assert steer() == {"accepted": False, "fallback": "gateway_steer_queued", "stream_id": "run"}
    assert gateway.calls == []


def test_steer_target_reads_run_id_and_endpoint_atomically(gateway):
    assert gateway_chat.gateway_stream_steer_target("run")[0] == "run_1"
    gateway_chat._STREAM_ENDPOINTS.pop("run", None)
    assert gateway_chat.gateway_stream_steer_target("run") is None


def test_unknown_run_id_is_not_forwarded(gateway):
    gateway_chat._STREAM_RUN_IDS.pop("run", None)
    gateway_chat._STREAM_RUN_LIFECYCLE.pop("run", None)
    assert steer() == {"accepted": False, "fallback": "gateway_steer_queued", "stream_id": "run"}
    assert gateway.calls == []


def test_accept_that_answers_late_is_uncertain_not_queued(gateway, monkeypatch):
    """The Gateway took the text but replied after the timeout: re-queueing would deliver it twice."""
    release = threading.Event()
    real_post = _GatewayStub.do_POST

    def slow_post(self):
        release.wait(5)
        real_post(self)

    monkeypatch.setattr(_GatewayStub, "do_POST", slow_post)
    monkeypatch.setattr(gateway_chat, "GATEWAY_STEER_TIMEOUT_SECS", 0.3)
    try:
        assert steer() == {"accepted": False, "fallback": "gateway_steer_uncertain", "stream_id": "run"}
    finally:
        release.set()


def test_connect_failure_before_sending_keeps_the_queue_fallback(gateway, monkeypatch):
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens: refused before any byte is sent
    monkeypatch.setitem(gateway_chat._STREAM_ENDPOINTS, "run", (f"http://127.0.0.1:{port}", ""))
    assert steer() == {"accepted": False, "fallback": "gateway_steer_queued", "stream_id": "run"}


@pytest.mark.parametrize("exc", [ConnectionResetError(104, "reset"), TimeoutError("timed out")])
def test_send_phase_failure_wrapped_in_urlerror_is_uncertain(gateway, monkeypatch, exc):
    """urllib wraps errors raised while WRITING the request in URLError; the Gateway may
    already have the steer, so it must not be re-queued as a new turn."""
    import http.client

    real_request = http.client.HTTPConnection.request

    def request_then_fail(self, *a, **kw):
        real_request(self, *a, **kw)  # the full POST reaches the Gateway ...
        raise exc  # ... then the socket fails before the reply is read

    monkeypatch.setattr(http.client.HTTPConnection, "request", request_then_fail)
    assert steer() == {"accepted": False, "fallback": "gateway_steer_uncertain", "stream_id": "run"}
    import time
    deadline = time.monotonic() + 5
    while not gateway.calls and time.monotonic() < deadline:  # stub thread records asynchronously
        time.sleep(0.01)
    assert gateway.calls[0][1] == {
        "input": "go left", "session_id": "sid", "steer_id": "steer-test"
    }


def test_dns_failure_keeps_the_queue_fallback(gateway, monkeypatch):
    monkeypatch.setitem(gateway_chat._STREAM_ENDPOINTS, "run", ("http://no-such-host.invalid", ""))
    assert steer() == {"accepted": False, "fallback": "gateway_steer_queued", "stream_id": "run"}


def test_uncertain_steer_keeps_the_draft_in_the_browser():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    js = (root / "static" / "commands.js").read_text(encoding="utf-8")
    fn = js[js.index("async function _trySteer("):js.index("async function cmdTitle(")]
    queue_guard = fn[:fn.index("queueSessionMessage(ownerSid")].rsplit("if(", 1)[1]
    assert "gateway_steer_queued" in queue_guard and "uncertain" not in queue_guard  # never auto-queued
    assert "steer_fail_gateway_steer_uncertain:" in (root / "static" / "i18n.js").read_text(encoding="utf-8")


@pytest.mark.parametrize("event", ["run.completed", "run.failed", "run.cancelled"])
def test_live_relay_replays_unconsumed_gateway_steer(event):
    events = []
    gateway_chat._relay_gateway_pending_steer(
        "sid",
        {
            "event": event,
            "pending_steer": "go left",
            "pending_steer_session_id": "sid",
            "pending_steer_id": "steer-test",
        },
        lambda e, d: events.append((e, d)),
    )
    gateway_chat._relay_gateway_pending_steer("sid", {"event": event}, lambda e, d: events.append((e, d)))
    assert events == [(
        "pending_steer_leftover",
        {"session_id": "sid", "steer_id": "steer-test", "text": "go left"},
    )]
    src = __import__("inspect").getsource(gateway_chat._relay_gateway_run_events)
    block = src[src.index(f'if payload_event == "{event}":'):]
    assert block.split("\n")[1].strip() == "_relay_gateway_pending_steer(session_id, payload, put_gateway_event)"


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled"])
def test_reattach_status_replays_unconsumed_gateway_steer(monkeypatch, state):
    events = []
    monkeypatch.setattr(gateway_chat, "_get_gateway_run_status",
                        lambda *a: {
                            "status": state, "output": "ok", "pending_steer": "go left",
                            "pending_steer_session_id": "sid", "pending_steer_id": "steer-test",
                        })
    monkeypatch.setattr(gateway_chat, "update_active_run", lambda *a, **k: None)
    monkeypatch.setattr("api.route_approvals.settle_gateway_pending_run", lambda *a, **k: None)
    # The cancelled lane also persists the turn (covered by test_gateway_events_watchdog_7978).
    monkeypatch.setattr(gateway_chat, "_settle_gateway_cancelled_turn", lambda *a, **k: None)
    try:
        gateway_chat._await_gateway_run_result(
            "sid", "rs", "run_9", "http://x", "", put_gateway_event=lambda e, d: events.append((e, d)),
            cancel_event=threading.Event())
    except RuntimeError:
        assert state == "failed"
    finally:
        gateway_chat._STREAM_RUN_IDS.pop("rs", None)
        gateway_chat._STREAM_RUN_LIFECYCLE.pop("rs", None)
    assert events[0] == (
        "pending_steer_leftover",
        {"session_id": "sid", "steer_id": "steer-test", "text": "go left"},
    )


def test_uncertain_steer_warning_is_translated_in_every_non_english_locale():
    import re
    from pathlib import Path
    src = (Path(__file__).parents[1] / "static" / "i18n.js").read_text(encoding="utf-8")
    english = "Steer may have reached the agent (no reply from Gateway); your text is kept in the composer"
    locales = {}
    current = None
    for line in src.splitlines():
        m = re.match(r"^  '?([A-Za-z-]+)'?: \{", line)
        if m:
            current = m.group(1)
        m = re.match(r"^\s+steer_fail_gateway_steer_uncertain: '(.*)',$", line)
        if m:
            locales[current] = m.group(1)
    assert locales.pop("en") == english
    assert len(locales) >= 14
    assert {k: v for k, v in locales.items() if v == english} == {}


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled"])
def test_status_settle_after_events_eof_replays_unconsumed_gateway_steer(state):
    """Maintainer fold (Codex re-gate): when the events stream ends without a terminal frame, the streaming relay
    settles the turn from the durable run status. That path settled without replaying ``pending_steer``, so steer
    text the Gateway accepted but the run never consumed was lost (the browser had already cleared it)."""
    from tests.test_gateway_events_watchdog_7978 import partial_delta, run_turn

    harness = run_turn(
        urlopen_script=[partial_delta("Hello", seq=0)],
        status_script=[{
            "status": state, "output": "done", "pending_steer": "go left",
            "pending_steer_session_id": "sess-watchdog-harness", "pending_steer_id": "steer-test",
        }],
    )
    leftovers = [d for e, d in harness["events"] if e == "pending_steer_leftover"]
    assert leftovers == [{
        "session_id": "sess-watchdog-harness", "steer_id": "steer-test", "text": "go left"
    }], harness["events"]


def test_status_settle_without_pending_steer_emits_no_leftover():
    from tests.test_gateway_events_watchdog_7978 import partial_delta, run_turn

    harness = run_turn(
        urlopen_script=[partial_delta("Hello", seq=0)],
        status_script=[{"status": "completed", "output": "done"}],
    )
    assert not [e for e, _ in harness["events"] if e == "pending_steer_leftover"]
