"""Opt-in, process-local ``Idempotency-Key`` dedupe for ``POST /api/chat/start`` (#7435).

A client that loses the response to ``/api/chat/start`` cannot tell whether its
turn was admitted. The browser's ``api()`` helper retries a POST after a network
error, and native or automation clients retry too, so one Send could start two
turns. A client that sends the same ``Idempotency-Key`` header on every attempt
of one Send gets the original admission replayed instead of a second turn.

Contract (see docs/advanced-chat-setup.md):

* The key is scoped to (active profile, ``session_id``, key) and bound to a
  fingerprint of the whole JSON request body.
* The first request is admitted normally. Only an admitted turn (a 2xx response
  with a ``stream_id``) is recorded. A refused or failed request releases the key,
  so a retry runs as a fresh request.
* A matching retry gets the recorded JSON and status back, marked
  ``"replayed_from_idempotency_key": true``, and starts no turn.
* The same key with a different body is ``409 idempotency_conflict``.
* A duplicate that arrives while the first request is still being admitted waits
  up to ``IN_FLIGHT_WAIT_SECONDS`` for its result, then gets
  ``409 idempotency_in_flight`` with ``Retry-After: 1``.
* Recorded admissions expire after ``TTL_SECONDS``. After that, or after a WebUI
  restart (the store is in memory only), the key behaves as new. The store keeps
  at most ``MAX_ENTRIES`` recorded admissions and evicts the least recently used.
* A present but malformed key is ``400 idempotency_key_invalid``. A request with
  no key keeps exactly the previous behaviour.
* A body whose fingerprint cannot be computed (nested too deeply for
  ``json.dumps``) runs as a plain request, as if it had no key.

The header name, error codes and replay marker follow the durable design proposed
in PR #7782 by @chhxbchhxb, so that store can later replace this one without a
client-visible change.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
from collections import OrderedDict
from typing import NamedTuple

from api.helpers import j

IDEMPOTENCY_HEADER = "Idempotency-Key"
TTL_SECONDS = 15 * 60
MAX_ENTRIES = 1024
IN_FLIGHT_WAIT_SECONDS = 10.0
MAX_KEY_LENGTH = 200
REPLAY_MARKER = "replayed_from_idempotency_key"


class Claim(NamedTuple):
    outcome: str  # "owner" | "replay" | "conflict" | "in_flight"
    token: object = None
    response: dict | None = None
    status: int | None = None


class _Entry:
    __slots__ = ("scope", "fingerprint", "done", "response", "status", "expires_at")

    def __init__(self, scope, fingerprint):
        self.scope = scope
        self.fingerprint = fingerprint
        self.done = False
        self.response = None
        self.status = None
        self.expires_at = None


class ChatStartIdempotencyStore:
    """Bounded in-memory map of (profile, session_id, key) -> admitted response."""

    def __init__(self, *, ttl_seconds=TTL_SECONDS, max_entries=MAX_ENTRIES, clock=time.monotonic):
        self._ttl = float(ttl_seconds)
        self._max = max(1, int(max_entries))
        self._clock = clock
        self._cond = threading.Condition(threading.Lock())
        self._entries: OrderedDict = OrderedDict()

    def __len__(self):
        with self._cond:
            return len(self._entries)

    def claim(self, scope, fingerprint, *, wait_seconds=0.0) -> Claim:
        """Claim ``scope`` for a new request, or report what an earlier one left."""
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        with self._cond:
            while True:
                self._purge_expired_locked()
                entry = self._entries.get(scope)
                if entry is None:
                    entry = self._entries[scope] = _Entry(scope, fingerprint)
                    return Claim("owner", token=entry)
                if entry.fingerprint != fingerprint:
                    return Claim("conflict")
                if entry.done:
                    self._entries.move_to_end(scope)
                    return Claim("replay", response=copy.deepcopy(entry.response), status=entry.status)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return Claim("in_flight")
                self._cond.wait(remaining)

    def complete(self, token, response, status) -> None:
        """Record the admitted response for the claim ``token`` and wake waiters."""
        with self._cond:
            if self._entries.get(getattr(token, "scope", None)) is token and not token.done:
                token.done = True
                token.response = copy.deepcopy(response)
                token.status = int(status)
                token.expires_at = self._clock() + self._ttl
                self._entries.move_to_end(token.scope)
                self._evict_locked()
            self._cond.notify_all()

    def release(self, token) -> None:
        """Forget a claim whose request admitted no turn, and wake waiters."""
        with self._cond:
            scope = getattr(token, "scope", None)
            if self._entries.get(scope) is token and not token.done:
                del self._entries[scope]
            self._cond.notify_all()

    def _purge_expired_locked(self):
        now = self._clock()
        expired = [k for k, e in self._entries.items() if e.done and e.expires_at <= now]
        for scope in expired:
            del self._entries[scope]

    def _evict_locked(self):
        # Pending claims are never evicted: their request is still deciding.
        excess = len(self._entries) - self._max
        if excess <= 0:
            return
        for scope in [k for k, e in self._entries.items() if e.done][:excess]:
            del self._entries[scope]


CHAT_START_IDEMPOTENCY = ChatStartIdempotencyStore()
_CURRENT = threading.local()


def validate_key(raw) -> str:
    """Return the trimmed key, or raise ``ValueError`` for a malformed one."""
    if not isinstance(raw, str):
        raise ValueError(f"{IDEMPOTENCY_HEADER} must be a string")
    key = raw.strip()
    if not key or len(key) > MAX_KEY_LENGTH or any(not ("!" <= ch <= "~") for ch in key):
        raise ValueError(
            f"{IDEMPOTENCY_HEADER} must be 1-{MAX_KEY_LENGTH} printable ASCII characters without spaces"
        )
    return key


def request_fingerprint(body) -> str:
    # The canonical JSON keeps every code point as itself (ensure_ascii=False) and
    # "surrogatepass" encodes a lone UTF-16 surrogate too. read_body() decodes raw
    # bytes with surrogatepass, so a body can hold lone surrogates in any value or
    # object key, and the route accepts it without a key: the fingerprint must not
    # raise on one. It must also stay injective: with ensure_ascii=True a character
    # outside the BMP and the same pair sent as two lone surrogates both became
    # "\ud800\udc00", so two different bodies shared a fingerprint. Generalized UTF-8
    # (surrogatepass) maps every code point to its own bytes, so they stay apart.
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()


def record_admission(response, status) -> None:
    """Record this thread's keyed chat/start as admitted (no-op without a key).

    ``_handle_chat_start`` calls this just before it writes the response, so the
    admission is replayable even if writing to a dropped connection fails.
    """
    current = getattr(_CURRENT, "claim", None)
    if current is None or int(status) >= 400 or not isinstance(response, dict):
        return
    if not response.get("stream_id"):
        return
    store, token = current
    _CURRENT.claim = None
    store.complete(token, response, status)


def run_chat_start(handler, body, start, *, profile=None, diag=None):
    """Run ``start()`` (the chat/start handler) under the Idempotency-Key contract."""
    headers = getattr(handler, "headers", None)
    raw_key = headers.get(IDEMPOTENCY_HEADER) if headers is not None else None
    if not isinstance(raw_key, str):
        # Absent. Real HTTP header values are always strings; anything else (a
        # handler without real headers) is treated as no key: a plain call.
        return start()
    try:
        try:
            key = validate_key(raw_key)
        except ValueError as exc:
            return j(handler, {"error": str(exc), "code": "idempotency_key_invalid"}, status=400)
        sid = body.get("session_id") if isinstance(body, dict) else None
        if not isinstance(sid, str) or not sid.strip():
            return start()  # the handler answers the missing session_id; no turn can start
        try:
            profile_name = str((profile() if callable(profile) else profile) or "")
        except Exception:
            profile_name = ""
        store = CHAT_START_IDEMPOTENCY
        try:
            fingerprint = request_fingerprint(body)
        except (RecursionError, ValueError, TypeError):
            # A body json.loads() accepted that json.dumps() cannot serialize: on
            # Python 3.11 the encoder reaches the recursion limit one nesting level
            # before the decoder. Run it as a plain request, exactly as without a key.
            return start()
        if diag:
            diag.stage("idempotency_claim")
        claim = store.claim((profile_name, sid, key), fingerprint, wait_seconds=IN_FLIGHT_WAIT_SECONDS)
        if claim.outcome == "replay":
            return j(handler, {**(claim.response or {}), REPLAY_MARKER: True}, status=int(claim.status or 200))
        if claim.outcome == "conflict":
            return j(handler, {
                "error": f"This {IDEMPOTENCY_HEADER} was already used for a different request in this session.",
                "code": "idempotency_conflict",
                "idempotency_key": key,
            }, status=409)
        if claim.outcome == "in_flight":
            return j(handler, {
                "error": f"A request with this {IDEMPOTENCY_HEADER} is still being processed. Retry shortly.",
                "code": "idempotency_in_flight",
                "idempotency_key": key,
                "retry_after_seconds": 1,
            }, status=409, extra_headers={"Retry-After": "1"})
        _CURRENT.claim = (store, claim.token)
        try:
            return start()
        finally:
            # Still set: the request admitted no turn (refused, failed or raised).
            if getattr(_CURRENT, "claim", None) is not None:
                _CURRENT.claim = None
                store.release(claim.token)
    finally:
        if diag:
            diag.finish()
