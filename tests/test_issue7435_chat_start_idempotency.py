"""#7435 / #9501: opt-in, process-local Idempotency-Key dedupe for POST /api/chat/start.

A retried ``/api/chat/start`` (the browser's api() helper retries a POST after a
network ``TypeError``; native and automation clients retry too) must not start a
second turn when it carries the same ``Idempotency-Key`` as an admitted request.

The store tests drive ``api.chat_start_idempotency`` directly. The route tests go
through the real ``routes.handle_post`` dispatch and the real ``_handle_chat_start``
with only the turn launcher (``_start_run``) and session loading stubbed, and count
how many turns were actually started.
"""

from __future__ import annotations

import io
import json
import threading
import time
from http.client import parse_headers
from urllib.parse import urlparse

import pytest

import api.routes as routes

try:  # absent before the fix: the store tests then fail and the no-key control still runs
    import api.chat_start_idempotency as idem
except ImportError:  # pragma: no cover - only on a pre-fix tree
    idem = None


# ---------------------------------------------------------------------------
# Store unit tests
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _store(**kw):
    kw.setdefault("clock", _Clock())
    return idem.ChatStartIdempotencyStore(**kw)


def test_first_claim_owns_and_matching_retry_replays_the_recorded_response():
    store = _store()
    first = store.claim(("p", "s1", "k1"), "fp-a")
    assert first.outcome == "owner"
    store.complete(first.token, {"stream_id": "st-1", "session_id": "s1"}, 200)

    retry = store.claim(("p", "s1", "k1"), "fp-a")
    assert retry.outcome == "replay"
    assert retry.response == {"stream_id": "st-1", "session_id": "s1"}
    assert retry.status == 200


def test_replayed_response_is_a_copy_not_the_stored_object():
    store = _store()
    first = store.claim(("p", "s1", "k1"), "fp-a")
    store.complete(first.token, {"stream_id": "st-1"}, 200)
    store.claim(("p", "s1", "k1"), "fp-a").response["stream_id"] = "mutated"
    assert store.claim(("p", "s1", "k1"), "fp-a").response == {"stream_id": "st-1"}


def test_same_key_with_a_different_body_is_a_conflict():
    store = _store()
    first = store.claim(("p", "s1", "k1"), "fp-a")
    store.complete(first.token, {"stream_id": "st-1"}, 200)
    assert store.claim(("p", "s1", "k1"), "fp-b").outcome == "conflict"
    # The recorded admission is untouched by the conflicting attempt.
    assert store.claim(("p", "s1", "k1"), "fp-a").outcome == "replay"


def test_conflict_is_reported_while_the_first_request_is_still_pending():
    store = _store()
    assert store.claim(("p", "s1", "k1"), "fp-a").outcome == "owner"
    assert store.claim(("p", "s1", "k1"), "fp-b", wait_seconds=5).outcome == "conflict"


def test_key_is_scoped_per_session_and_profile():
    store = _store()
    first = store.claim(("p", "s1", "k1"), "fp-a")
    store.complete(first.token, {"stream_id": "st-1"}, 200)
    assert store.claim(("p", "s2", "k1"), "fp-a").outcome == "owner"
    assert store.claim(("q", "s1", "k1"), "fp-a").outcome == "owner"


def test_released_claim_lets_the_next_request_run_as_new():
    store = _store()
    first = store.claim(("p", "s1", "k1"), "fp-a")
    store.release(first.token)
    assert store.claim(("p", "s1", "k1"), "fp-a").outcome == "owner"


def test_expired_entry_behaves_as_a_new_key():
    clock = _Clock()
    store = _store(ttl_seconds=60, clock=clock)
    first = store.claim(("p", "s1", "k1"), "fp-a")
    store.complete(first.token, {"stream_id": "st-1"}, 200)
    clock.now += 59
    assert store.claim(("p", "s1", "k1"), "fp-a").outcome == "replay"
    clock.now += 2
    assert store.claim(("p", "s1", "k1"), "fp-a").outcome == "owner"


def test_expiry_also_drops_the_body_binding():
    clock = _Clock()
    store = _store(ttl_seconds=60, clock=clock)
    first = store.claim(("p", "s1", "k1"), "fp-a")
    store.complete(first.token, {"stream_id": "st-1"}, 200)
    clock.now += 61
    assert store.claim(("p", "s1", "k1"), "fp-b").outcome == "owner"


def test_cap_evicts_the_least_recently_used_completed_entry():
    store = _store(max_entries=2)
    for key in ("a", "b"):
        claim = store.claim(("p", "s", key), "fp")
        store.complete(claim.token, {"stream_id": key}, 200)
    # Touch "a" so "b" becomes least recently used.
    assert store.claim(("p", "s", "a"), "fp").outcome == "replay"
    claim = store.claim(("p", "s", "c"), "fp")
    store.complete(claim.token, {"stream_id": "c"}, 200)
    assert len(store) == 2
    assert store.claim(("p", "s", "a"), "fp").outcome == "replay"
    assert store.claim(("p", "s", "c"), "fp").outcome == "replay"
    assert store.claim(("p", "s", "b"), "fp").outcome == "owner"


def test_cap_never_evicts_a_pending_claim():
    store = _store(max_entries=1)
    pending = store.claim(("p", "s", "pending"), "fp")
    claim = store.claim(("p", "s", "done"), "fp")
    store.complete(claim.token, {"stream_id": "done"}, 200)
    # The pending claim is still held: a duplicate must not become an owner.
    assert store.claim(("p", "s", "pending"), "fp", wait_seconds=0).outcome == "in_flight"
    store.complete(pending.token, {"stream_id": "pending"}, 200)
    assert len(store) == 1
    assert store.claim(("p", "s", "pending"), "fp").outcome == "replay"


def test_stale_token_cannot_complete_or_release_a_newer_claim():
    clock = _Clock()
    store = _store(ttl_seconds=10, clock=clock)
    old = store.claim(("p", "s1", "k1"), "fp-a")
    store.complete(old.token, {"stream_id": "st-old"}, 200)
    clock.now += 11
    new = store.claim(("p", "s1", "k1"), "fp-a")
    assert new.outcome == "owner"
    store.release(old.token)
    store.complete(old.token, {"stream_id": "st-stale"}, 200)
    assert store.claim(("p", "s1", "k1"), "fp-a", wait_seconds=0).outcome == "in_flight"
    store.complete(new.token, {"stream_id": "st-new"}, 200)
    assert store.claim(("p", "s1", "k1"), "fp-a").response == {"stream_id": "st-new"}


def test_concurrent_duplicate_waits_for_the_first_result_and_replays_it():
    store = _store()
    owner = store.claim(("p", "s1", "k1"), "fp-a")
    results = []
    waiter = threading.Thread(
        target=lambda: results.append(store.claim(("p", "s1", "k1"), "fp-a", wait_seconds=5))
    )
    waiter.start()
    time.sleep(0.05)
    assert waiter.is_alive(), "the duplicate must wait while the first claim is pending"
    store.complete(owner.token, {"stream_id": "st-1"}, 200)
    waiter.join(5)
    assert [r.outcome for r in results] == ["replay"]
    assert results[0].response == {"stream_id": "st-1"}


def test_concurrent_duplicate_becomes_owner_when_the_first_is_not_admitted():
    store = _store()
    owner = store.claim(("p", "s1", "k1"), "fp-a")
    results = []
    waiter = threading.Thread(
        target=lambda: results.append(store.claim(("p", "s1", "k1"), "fp-a", wait_seconds=5))
    )
    waiter.start()
    time.sleep(0.05)
    store.release(owner.token)
    waiter.join(5)
    assert [r.outcome for r in results] == ["owner"]


def test_concurrent_duplicate_gives_up_with_in_flight_after_the_wait_budget():
    store = _store()
    store.claim(("p", "s1", "k1"), "fp-a")
    started = time.monotonic()
    result = store.claim(("p", "s1", "k1"), "fp-a", wait_seconds=0.1)
    assert result.outcome == "in_flight"
    assert time.monotonic() - started < 2


def test_racing_same_key_claims_produce_exactly_one_owner():
    store = _store()
    barrier = threading.Barrier(8)
    outcomes = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        claim = store.claim(("p", "s1", "k1"), "fp-a", wait_seconds=5)
        with lock:
            outcomes.append(claim.outcome)
        if claim.outcome == "owner":
            time.sleep(0.05)
            store.complete(claim.token, {"stream_id": "st-1"}, 200)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(outcomes) == ["owner"] + ["replay"] * 7


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "has space", "x" * 201, "tab\there", "caf\u00e9", 123, None],
    ids=["empty", "blank", "space", "too-long", "tab", "non-ascii", "int", "none"],
)
def test_malformed_keys_are_rejected(raw):
    with pytest.raises(ValueError):
        idem.validate_key(raw)


def test_well_formed_key_is_accepted_and_trimmed():
    assert idem.validate_key("  webui-0f9c:abc_DEF.1  ") == "webui-0f9c:abc_DEF.1"
    assert idem.validate_key("x" * 200) == "x" * 200


def test_fingerprint_is_order_insensitive_and_body_sensitive():
    a = idem.request_fingerprint({"session_id": "s", "message": "hi", "model": "m"})
    b = idem.request_fingerprint({"model": "m", "message": "hi", "session_id": "s"})
    c = idem.request_fingerprint({"session_id": "s", "message": "hi!", "model": "m"})
    assert a == b
    assert a != c


@pytest.mark.parametrize(
    "extra",
    [{"ignored_metadata": "\ud800"}, {"ignored_metadata": {"\ud800": "x"}}, {"message": "a\udfffb"}],
    ids=["surrogate-value", "surrogate-object-key", "surrogate-in-message"],
)
def test_fingerprint_accepts_a_lone_surrogate_and_stays_lossless(extra):
    # json.loads() turns a "\ud800" escape into a lone surrogate str; the fingerprint
    # must not raise on it (that broke keyed requests master accepts, #9658 RM first gate).
    body = {"session_id": "s", "message": "hi", **extra}
    fp = idem.request_fingerprint(body)
    assert fp == idem.request_fingerprint(json.loads(json.dumps(body)))
    other = {**body, "session_id": "s2"}
    assert fp != idem.request_fingerprint(other)
    # Lossless: a different lone surrogate is a different body.
    swapped = json.loads(json.dumps(body).replace("\\ud800", "\\ud801").replace("\\udfff", "\\udffe"))
    assert swapped != body and fp != idem.request_fingerprint(swapped)


def test_fingerprint_keeps_a_non_bmp_character_apart_from_the_same_pair_as_lone_surrogates():
    # read_body() decodes raw bytes with surrogatepass, so "\xed\xa0\x80\xed\xb0\x80" in a
    # body is two lone surrogates, a different body from U+10000 ("\xf0\x90\x80\x80").
    # ASCII escaping wrote both as "\ud800\udc00" (#9658 review 6318646052).
    astral = {"session_id": "s", "message": "hi", "note": "\U00010000"}
    pair = {"session_id": "s", "message": "hi", "note": "\ud800\udc00"}
    assert astral != pair and len(pair["note"]) == 2
    assert idem.request_fingerprint(astral) != idem.request_fingerprint(pair)


# ---------------------------------------------------------------------------
# Route-level tests through routes.handle_post -> _handle_chat_start
# ---------------------------------------------------------------------------


class _Handler:
    """Minimal BaseHTTPRequestHandler stand-in fed through handle_post's read path.

    Headers are parsed with ``http.client.parse_headers`` — the same
    case-insensitive message type the real server hands to the routes.
    """

    def __init__(self, body: dict | bytes, headers: dict | None = None):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        lines = [f"Content-Length: {len(raw)}", "Content-Type: application/json"]
        for name, value in (headers or {}).items():
            lines.append(f"{name}: {value}")
        self.headers = parse_headers(io.BytesIO(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")))
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.command = "POST"
        self.path = "/api/chat/start"
        self.client_address = ("127.0.0.1", 12345)
        self.status = None
        self.response_headers = {}

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass

    def payload(self):
        raw = self.wfile.getvalue()
        return json.loads(raw.decode("utf-8")) if raw else {}


class _Session:
    def __init__(self, sid, workspace):
        self.session_id = sid
        self.workspace = workspace
        self.model = "gpt-test"
        self.model_provider = "openai"
        self.profile = "default"
        self.messages = []
        self.context_messages = []
        self.pending_user_message = None


@pytest.fixture
def chat_start_world(monkeypatch, tmp_path):
    """Real dispatch + real _handle_chat_start; only the turn launcher is fake."""
    if idem is not None:
        monkeypatch.setattr(idem, "CHAT_START_IDEMPOTENCY", idem.ChatStartIdempotencyStore())
    starts = []
    gate = {"event": None}
    start_lock = threading.Lock()

    def start_run(session, **kwargs):
        if gate["event"] is not None:
            gate["event"].wait(5)
        with start_lock:
            starts.append({"session_id": session.session_id, **kwargs})
            n = len(starts)
        return {
            "stream_id": f"stream-{n}",
            "session_id": session.session_id,
            "turn_id": f"turn-{n}",
            "pending_started_at": 1700000000.0 + n,
            "_status": 200,
        }

    sessions = {}

    def get_session(sid, *a, **k):
        if sid not in sessions:
            sessions[sid] = _Session(sid, str(tmp_path))
        return sessions[sid]

    monkeypatch.setattr(routes, "get_session", get_session)
    monkeypatch.setattr(routes, "_resolve_chat_workspace_with_recovery", lambda _s, _w: str(tmp_path))
    monkeypatch.setattr(routes, "_start_run", start_run)
    monkeypatch.setattr(routes, "get_config_snapshot", lambda: {})
    monkeypatch.setattr(routes, "webui_gateway_chat_enabled", lambda _cfg: False)

    def post(body, headers=None):
        handler = _Handler(body, headers)
        routes.handle_post(handler, urlparse("/api/chat/start"))
        return handler

    return {"post": post, "starts": starts, "gate": gate, "monkeypatch": monkeypatch}


def _body(sid="sess-7435", message="hello there"):
    return {"session_id": sid, "message": message, "goal_continuation_id": ""}


def test_no_key_control_every_post_starts_a_turn(chat_start_world):
    """Without a key the route behaves exactly as before: a resend is a new turn."""
    post, starts = chat_start_world["post"], chat_start_world["starts"]
    first = post(_body())
    second = post(_body())
    assert (first.status, second.status) == (200, 200)
    assert len(starts) == 2
    assert first.payload()["stream_id"] == "stream-1"
    assert second.payload()["stream_id"] == "stream-2"
    assert "replayed_from_idempotency_key" not in second.payload()


def test_keyed_retry_replays_the_admitted_response_and_starts_no_turn(chat_start_world):
    post, starts = chat_start_world["post"], chat_start_world["starts"]
    first = post(_body(), {"Idempotency-Key": "webui-retry-1"})
    retry = post(_body(), {"idempotency-key": "webui-retry-1"})  # header names are case-insensitive
    assert len(starts) == 1, "a keyed retry must not start a second turn"
    assert first.status == retry.status == 200
    original = first.payload()
    replayed = retry.payload()
    assert replayed.pop("replayed_from_idempotency_key") is True
    assert replayed == original
    assert original["stream_id"] == "stream-1" and original["turn_id"] == "turn-1"


@pytest.mark.parametrize(
    "extra",
    [{"ignored_metadata": "\ud800"}, {"ignored_metadata": {"\ud800": "ordinary"}}],
    ids=["surrogate-in-ignored-value", "surrogate-in-ignored-object-key"],
)
def test_keyed_body_with_a_lone_surrogate_starts_and_replays_like_master(chat_start_world, extra):
    """A body master accepts must not become a 500 just because it carries a key (#9658 RM first gate).

    The wire body holds an escaped surrogate ("\\ud800"); json.loads() makes it a lone
    surrogate str in a field _handle_chat_start ignores.
    """
    post, starts = chat_start_world["post"], chat_start_world["starts"]
    body = {**_body(), **extra}
    unkeyed = post(body)
    assert unkeyed.status == 200 and len(starts) == 1
    first = post(body, {"Idempotency-Key": "webui-surrogate-1"})
    retry = post(body, {"Idempotency-Key": "webui-surrogate-1"})
    assert first.status == retry.status == 200
    assert len(starts) == 2, "the keyed request starts once; its retry replays"
    assert retry.payload().pop("replayed_from_idempotency_key") is True
    assert first.payload()["stream_id"] == "stream-2"


_RAW_PREFIX = b'{"session_id":"sess-7435","message":"hello there","goal_continuation_id":"","note":'


def test_same_key_with_a_non_bmp_character_then_the_raw_surrogate_pair_is_a_conflict(chat_start_world):
    """Two different raw bodies must not share a key's replay (#9658 review 6318646052)."""
    post, starts = chat_start_world["post"], chat_start_world["starts"]
    astral = _RAW_PREFIX + b'"\xf0\x90\x80\x80"}'
    pair = _RAW_PREFIX + b'"\xed\xa0\x80\xed\xb0\x80"}'
    assert (post(astral).status, post(pair).status) == (200, 200), "both accepted without a key"
    first = post(astral, {"Idempotency-Key": "webui-astral-1"})
    second = post(pair, {"Idempotency-Key": "webui-astral-1"})
    assert first.status == 200
    assert second.status == 409 and second.payload()["code"] == "idempotency_conflict", second.payload()
    assert len(starts) == 3


def test_keyed_deep_nesting_fails_closed_when_fingerprinting_fails(chat_start_world):
    """Unkeyed requests keep the legacy decoder boundary; a keyed request that
    cannot be fingerprinted must fail closed instead of entering that path."""
    post = chat_start_world["post"]
    starts = chat_start_world["starts"]

    def raw(depth):
        return _RAW_PREFIX + b"[" * depth + b"]" * depth + b"}"

    lo, hi = 1, 20000  # unkeyed: 200 at lo, 400 (decoder recursion) at hi
    assert post(raw(lo)).status == 200 and post(raw(hi)).status == 400
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if post(raw(mid)).status == 200 else (lo, mid)
    for depth in range(lo - 2, lo + 2):
        before = len(starts)
        unkeyed = post(raw(depth)).status
        keyed_response = post(raw(depth), {"Idempotency-Key": f"webui-deep-{depth}"})
        keyed = keyed_response.status
        assert unkeyed == (200 if depth <= lo else 400)
        if keyed != unkeyed:
            assert (unkeyed, keyed) == (200, 400), (depth, lo, unkeyed, keyed)
            assert keyed_response.payload()["code"] == "idempotency_fingerprint_invalid"
            assert len(starts) == before + 1, "only the unkeyed request may start"
        else:
            assert keyed == unkeyed


def test_distinct_keys_are_distinct_sends(chat_start_world):
    post, starts = chat_start_world["post"], chat_start_world["starts"]
    a = post(_body(), {"Idempotency-Key": "send-a"})
    b = post(_body(), {"Idempotency-Key": "send-b"})
    assert len(starts) == 2
    assert a.payload()["stream_id"] != b.payload()["stream_id"]


def test_same_key_different_body_is_a_409_and_starts_no_turn(chat_start_world):
    post, starts = chat_start_world["post"], chat_start_world["starts"]
    post(_body(message="first"), {"Idempotency-Key": "reused"})
    conflict = post(_body(message="second"), {"Idempotency-Key": "reused"})
    assert conflict.status == 409
    payload = conflict.payload()
    assert payload["code"] == "idempotency_conflict"
    assert payload["idempotency_key"] == "reused"
    assert len(starts) == 1


def test_same_key_in_another_session_is_independent(chat_start_world):
    post, starts = chat_start_world["post"], chat_start_world["starts"]
    post(_body(sid="sess-a"), {"Idempotency-Key": "shared"})
    other = post(_body(sid="sess-b"), {"Idempotency-Key": "shared"})
    assert other.status == 200
    assert len(starts) == 2


def test_malformed_key_is_a_400_and_starts_no_turn(chat_start_world):
    post, starts = chat_start_world["post"], chat_start_world["starts"]
    resp = post(_body(), {"Idempotency-Key": "x" * 201})
    assert resp.status == 400
    assert resp.payload()["code"] == "idempotency_key_invalid"
    assert starts == []


def test_refused_first_attempt_is_not_recorded(chat_start_world):
    """A request that never admitted a turn leaves nothing to replay."""
    post, starts = chat_start_world["post"], chat_start_world["starts"]
    refused = post({"session_id": "sess-7435", "message": "   "}, {"Idempotency-Key": "k-empty"})
    assert refused.status == 400
    assert starts == []
    ok = post({"session_id": "sess-7435", "message": "   "}, {"Idempotency-Key": "k-empty"})
    assert ok.status == 400
    assert "replayed_from_idempotency_key" not in ok.payload()


def test_failed_launch_is_not_recorded_and_the_retry_runs(chat_start_world):
    post, mp = chat_start_world["post"], chat_start_world["monkeypatch"]
    calls = []

    def flaky_start_run(session, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {"error": "session already has an active stream", "active_stream_id": "x", "_status": 409}
        return {"stream_id": "stream-ok", "session_id": session.session_id, "_status": 200}

    mp.setattr(routes, "_start_run", flaky_start_run)
    first = post(_body(), {"Idempotency-Key": "k-flaky"})
    retry = post(_body(), {"Idempotency-Key": "k-flaky"})
    assert first.status == 409
    assert retry.status == 200
    assert retry.payload()["stream_id"] == "stream-ok"
    assert "replayed_from_idempotency_key" not in retry.payload()
    assert len(calls) == 2


def test_concurrent_duplicate_starts_exactly_one_turn(chat_start_world):
    post, starts, gate = chat_start_world["post"], chat_start_world["starts"], chat_start_world["gate"]
    gate["event"] = threading.Event()
    results = []

    def send():
        results.append(post(_body(), {"Idempotency-Key": "k-race"}))

    first = threading.Thread(target=send)
    first.start()
    time.sleep(0.1)  # the first request is now parked inside _start_run
    second = threading.Thread(target=send)
    second.start()
    time.sleep(0.1)
    assert second.is_alive(), "the duplicate must wait for the first admission"
    gate["event"].set()
    first.join(5)
    second.join(5)
    assert len(starts) == 1
    assert [r.status for r in results] == [200, 200]
    ids = {r.payload()["stream_id"] for r in results}
    assert ids == {"stream-1"}


def test_concurrent_duplicate_past_the_wait_budget_gets_in_flight_409(chat_start_world):
    post, starts, gate, mp = (
        chat_start_world["post"],
        chat_start_world["starts"],
        chat_start_world["gate"],
        chat_start_world["monkeypatch"],
    )
    mp.setattr(idem, "IN_FLIGHT_WAIT_SECONDS", 0.1)
    gate["event"] = threading.Event()
    results = []
    first = threading.Thread(target=lambda: results.append(post(_body(), {"Idempotency-Key": "k-slow"})))
    first.start()
    time.sleep(0.1)
    duplicate = post(_body(), {"Idempotency-Key": "k-slow"})
    gate["event"].set()
    first.join(5)
    assert duplicate.status == 409
    payload = duplicate.payload()
    assert payload["code"] == "idempotency_in_flight"
    assert payload["retry_after_seconds"] == 1
    assert duplicate.response_headers.get("Retry-After") == "1"
    assert len(starts) == 1
    assert results[0].status == 200


def test_gateway_backed_duplicate_never_reaches_the_launcher(chat_start_world):
    """The WebUI dedupe sits before _start_run, which is what forwards to the gateway."""
    post, starts, mp = chat_start_world["post"], chat_start_world["starts"], chat_start_world["monkeypatch"]
    mp.setattr(routes, "webui_gateway_chat_enabled", lambda _cfg: True)
    first = post(_body(), {"Idempotency-Key": "k-gw"})
    retry = post(_body(), {"Idempotency-Key": "k-gw"})
    assert first.status == retry.status == 200
    assert len(starts) == 1
    assert starts[0]["gateway_chat_enabled"] is True
    assert retry.payload()["stream_id"] == first.payload()["stream_id"]


def test_expired_key_runs_as_a_new_request(chat_start_world):
    post, starts, mp = chat_start_world["post"], chat_start_world["starts"], chat_start_world["monkeypatch"]
    clock = _Clock()
    mp.setattr(idem, "CHAT_START_IDEMPOTENCY", idem.ChatStartIdempotencyStore(ttl_seconds=60, clock=clock))
    post(_body(), {"Idempotency-Key": "k-ttl"})
    clock.now += 61
    later = post(_body(), {"Idempotency-Key": "k-ttl"})
    assert later.status == 200
    assert "replayed_from_idempotency_key" not in later.payload()
    assert len(starts) == 2


def test_non_string_header_value_is_treated_as_no_key():
    """Real HTTP header values are strings; a handler whose headers yield anything else
    (e.g. a test double) gets today's plain call, not a 400 and not a claim."""
    from api import chat_start_idempotency as cs

    class _Headers:
        def get(self, name, default=None):
            return object()

    class _Handler:
        headers = _Headers()

    sentinel = object()
    before = len(cs.CHAT_START_IDEMPOTENCY)
    assert cs.run_chat_start(_Handler(), {"session_id": "s1", "message": "m"}, lambda: sentinel) is sentinel
    assert len(cs.CHAT_START_IDEMPOTENCY) == before

