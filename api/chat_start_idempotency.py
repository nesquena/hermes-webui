"""Idempotency-Key admission/replay for ``POST /api/chat/start`` (#7435/#9658/#7782).

The public entry point is :func:`run_chat_start`.  It owns the client-visible
contract introduced by #9658: one claim per (profile, session, key), a
whole-body fingerprint, replay marking, conflict/in-flight responses, and a
bounded wait for a concurrent duplicate.  The production store is the durable
WAL-backed store from :mod:`api.idempotency`; the in-memory store remains for
isolated tests and for callers that explicitly install it.

Keeping admission and replay in this module is deliberate.  ``api.routes``
must not grow a second claim path inside ``_handle_chat_start``: both local
and Gateway-backed starts pass through this one wrapper.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from collections import OrderedDict
from typing import NamedTuple

from api.helpers import j

logger = logging.getLogger(__name__)

IDEMPOTENCY_HEADER = "Idempotency-Key"
TTL_SECONDS = 15 * 60
MAX_ENTRIES = 1024
IN_FLIGHT_WAIT_SECONDS = 10.0
MAX_KEY_LENGTH = 200
REPLAY_MARKER = "replayed_from_idempotency_key"

_POLL_SECONDS = 0.05
_BODY_KEY_ABSENT = object()


class Claim(NamedTuple):
    outcome: str  # owner | replay | conflict | in_flight | expired | outcome_unknown | unavailable
    token: object = None
    response: dict | None = None
    status: int | None = None


class ChatStartPersistenceError(Exception):
    """A turn was admitted, but its acceptance could not be made replayable."""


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


class _PersistentClaim:
    __slots__ = ("scope", "storage_key", "profile", "session_id", "raw_key", "provisional_stream", "admitted")

    def __init__(self, scope, storage_key, profile, session_id, raw_key, provisional_stream):
        self.scope = scope
        self.storage_key = storage_key
        self.profile = profile
        self.session_id = session_id
        self.raw_key = raw_key
        self.provisional_stream = provisional_stream
        self.admitted = False


class PersistentChatStartIdempotencyStore:
    """Adapt the durable store to #9658's ``claim/complete/release`` contract.

    The durable store keys records by ``(profile, raw_key)``.  #9658 scopes a
    key by ``(profile, session_id, raw_key)``, so the adapter encodes the
    session into an internal storage key with an unambiguous length prefix.
    The caller's raw key is never replaced in responses or errors.
    """

    def __init__(self, backend_factory=None):
        self._backend_factory = backend_factory

    def _get_backend(self):
        # Resolve on every operation.  ``set_idempotency_store`` is the
        # supported injection/restart hook; caching the first backend here
        # would keep using a detached store after a reload or test swap.
        if self._backend_factory is None:
            from api import idempotency

            return idempotency.get_idempotency_store()
        return self._backend_factory()

    def __len__(self):
        # A diagnostic len() before the first keyed request must not create
        # the operator's durable store as a side effect.
        if self._backend_factory is not None:
            backend = self._backend_factory()
        else:
            from api import idempotency

            backend = idempotency._store
        if backend is None:
            return 0
        return sum(1 for _ in backend.keys())

    @staticmethod
    def _storage_key(scope):
        _profile, session_id, raw_key = scope
        session = str(session_id)
        return f"{len(session)}:{session}:{raw_key}"

    def claim(self, scope, fingerprint, *, wait_seconds=0.0) -> Claim:
        from api.idempotency import (
            IdempotencyConflict,
            IdempotencyInFlight,
            IdempotencyKeyExpired,
            IdempotencyOutcomeUnknown,
            IdempotencyStoreUnavailable,
            build_response_payload,
        )

        profile, session_id, raw_key = scope
        storage_key = self._storage_key(scope)
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        provisional_stream = f"stream-{uuid.uuid4().hex}"
        provisional_turn = f"turn-{uuid.uuid4().hex}"
        while True:
            try:
                backend = self._get_backend()
                record = backend.claim_with_identity(
                    storage_key,
                    fingerprint,
                    profile=profile,
                    session_id=str(session_id),
                    stream_id=provisional_stream,
                    turn_id=provisional_turn,
                )
            except IdempotencyConflict:
                return Claim("conflict")
            except IdempotencyKeyExpired:
                return Claim("expired")
            except IdempotencyOutcomeUnknown:
                return Claim("outcome_unknown")
            except IdempotencyStoreUnavailable:
                return Claim("unavailable")
            except IdempotencyInFlight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return Claim("in_flight")
                time.sleep(min(_POLL_SECONDS, remaining))
                continue
            except Exception:
                logger.warning("idempotency: durable claim failed", exc_info=True)
                return Claim("unavailable")

            if record.status == "complete" or (record.status == "pending" and record.stream_id):
                return Claim(
                    "replay",
                    response=build_response_payload(record),
                    status=int(record.response_status or 200),
                )
            return Claim(
                "owner",
                token=_PersistentClaim(
                    scope,
                    storage_key,
                    str(profile),
                    str(session_id),
                    str(raw_key),
                    provisional_stream,
                ),
            )

    def _token_matches(self, token):
        try:
            record = self._get_backend().lookup(token.storage_key, profile=token.profile)
        except Exception:
            return False
        return bool(
            record is not None
            and record.status == "pending"
            and record.owner_pid == os.getpid()
            and record.pending_stream_id == token.provisional_stream
        )

    def complete(self, token, response, status) -> None:
        """Persist an admitted response, reconciling identity if completion fails."""
        if not isinstance(token, _PersistentClaim):
            raise TypeError("persistent store requires a persistent claim token")
        token.admitted = True
        if not self._token_matches(token):
            raise ChatStartPersistenceError("idempotency claim changed before completion")
        backend = self._get_backend()
        session_id = response.get("session_id") or token.session_id
        stream_id = response.get("stream_id") or ""
        turn_id = response.get("turn_id") or ""
        try:
            backend.complete(
                token.storage_key,
                profile=token.profile,
                session_id=session_id,
                stream_id=stream_id,
                turn_id=turn_id,
                response_status=int(status),
                response_payload=response,
            )
        except Exception as exc:
            # The turn is already real.  Never release its guard: bind the
            # proven identity onto the pending record so a retry replays it.
            logger.warning(
                "idempotency: complete() failed for key %r; reconciling admitted identity: %s",
                token.raw_key,
                exc,
            )
            try:
                backend.reconcile(
                    token.storage_key,
                    profile=token.profile,
                    session_id=session_id,
                    stream_id=stream_id,
                    turn_id=turn_id,
                )
            except Exception as reconcile_exc:
                logger.warning(
                    "idempotency: reconcile() failed for key %r: %s",
                    token.raw_key,
                    reconcile_exc,
                )
            raise ChatStartPersistenceError(
                "turn started but could not be recorded for replay"
            ) from exc

    def release(self, token) -> None:
        """Drop a refused claim, but never drop one whose turn was admitted."""
        if not isinstance(token, _PersistentClaim):
            raise TypeError("persistent store requires a persistent claim token")
        if token.admitted or not self._token_matches(token):
            return
        try:
            self._get_backend().release(token.storage_key, profile=token.profile)
        except Exception as exc:
            # The response (or original exception) is already being handled.
            # release() restores the pending guard on a failed durable drop,
            # so retain it and never mask that outcome with a second error.
            logger.warning(
                "idempotency: release() could not durably drop key %r: %s",
                token.raw_key,
                exc,
            )


CHAT_START_IDEMPOTENCY = PersistentChatStartIdempotencyStore()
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
    # Keep #9658's whole-body, lossless fingerprint.  ensure_ascii=True maps a
    # non-BMP character and the same code point sent as two lone surrogates to
    # the same escape text; surrogatepass keeps those requests distinct.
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
    if isinstance(store, PersistentChatStartIdempotencyStore):
        # Keep _CURRENT.claim set on failure.  run_chat_start's finally calls
        # release(), which is a no-op after token.admitted is set.
        store.complete(token, response, status)
        _CURRENT.claim = None
        return
    _CURRENT.claim = None
    store.complete(token, response, status)


def _extract_raw_key(handler, body):
    headers = getattr(handler, "headers", None)
    header_value = headers.get(IDEMPOTENCY_HEADER) if headers is not None else None
    # Real HTTP header values are strings.  Preserve #9658's treatment of a
    # non-string test double as no header while still honoring the PR's body
    # transport when it is explicitly present.
    if not isinstance(header_value, str):
        header_value = _BODY_KEY_ABSENT
    body_value = body.get("idempotency_key", _BODY_KEY_ABSENT) if isinstance(body, dict) else _BODY_KEY_ABSENT
    if body_value is not _BODY_KEY_ABSENT:
        return body_value
    return header_value


def run_chat_start(handler, body, start, *, profile=None, diag=None, authorize_replay=None):
    """Run ``start()`` under the single Idempotency-Key admission/replay path."""
    raw_key = _extract_raw_key(handler, body)
    if raw_key is _BODY_KEY_ABSENT:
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
        if isinstance(store, PersistentChatStartIdempotencyStore) and not profile_name:
            return j(handler, {
                "error": "idempotency store unavailable; retry",
                "code": "idempotency_store_unavailable",
                "idempotency_key": key,
            }, status=503)
        try:
            fingerprint = request_fingerprint(body)
        except (RecursionError, ValueError, TypeError):
            # A keyed request must never fall through to the unkeyed path when
            # its identity cannot be computed: a retry could admit the same
            # turn twice. Refuse before claim/start so no worker is launched.
            return j(handler, {
                "error": "Unable to fingerprint the request body for idempotency; retry with a smaller body.",
                "code": "idempotency_fingerprint_invalid",
                "idempotency_key": key,
            }, status=400)
        if diag:
            diag.stage("idempotency_claim")
        claim = store.claim((profile_name, sid, key), fingerprint, wait_seconds=IN_FLIGHT_WAIT_SECONDS)
        if claim.outcome == "replay":
            if authorize_replay is not None and isinstance(store, PersistentChatStartIdempotencyStore):
                stored_sid = (claim.response or {}).get("session_id")
                if not authorize_replay(stored_sid):
                    return None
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
        if claim.outcome == "expired":
            return j(handler, {
                "error": f"The {IDEMPOTENCY_HEADER} has expired; use a new key.",
                "code": "idempotency_key_expired",
                "idempotency_key": key,
            }, status=410)
        if claim.outcome == "outcome_unknown":
            return j(handler, {
                "error": "A previous attempt may have run; check the session before retrying or use a new key.",
                "code": "idempotency_outcome_unknown",
                "idempotency_key": key,
            }, status=409)
        if claim.outcome == "unavailable":
            return j(handler, {
                "error": "idempotency store unavailable; retry",
                "code": "idempotency_store_unavailable",
                "idempotency_key": key,
            }, status=503)
        _CURRENT.claim = (store, claim.token)
        try:
            return start()
        except ChatStartPersistenceError as exc:
            return j(handler, {
                "error": str(exc),
                "code": "idempotency_store_unavailable",
                "idempotency_key": key,
            }, status=503)
        finally:
            # Still set: the request admitted no turn (refused, failed or raised).
            if getattr(_CURRENT, "claim", None) is not None:
                _CURRENT.claim = None
                store.release(claim.token)
    finally:
        if diag:
            diag.finish()
