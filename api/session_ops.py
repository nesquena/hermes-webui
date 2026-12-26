"""Session-mutation operations for slash commands (/retry, /undo) and
read-only aggregators (/status, /usage). Operates on the webui's own
JSON Session store (api/models.py), not on hermes-agent's SQLite.

Behavior parity reference: gateway/run.py:_handle_*_command in
the hermes-agent repo.
"""
from __future__ import annotations
import json
import logging
import uuid
import time
import copy
import hashlib
import math
from dataclasses import dataclass
from contextlib import nullcontext
from bisect import bisect_left
from typing import Any

from api.config import LOCK, _get_session_agent_lock
from api.models import get_session, SESSIONS, _session_message_merge_key, _state_db_row_identity
from api.agent_sessions import normalize_agent_session_source
from api.process_event_utils import is_hidden_transcript_row

logger = logging.getLogger(__name__)

AUTO_TITLE_LABELS = {'untitled', 'new chat'}


class RegenerationUnavailable(Exception):
    def __init__(self, code: str, status: int = 409, message: str | None = None):
        super().__init__(message or code)
        self.code = code
        self.status = status


def _regeneration_source_class(value):
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    if raw == "fork":
        return "fork"
    normalized = normalize_agent_session_source(raw).get("session_source")
    return str(normalized or raw).strip().lower()


def _regeneration_source_allowed(value):
    return _regeneration_source_class(value) in {"webui", "fork"}


def _selected_regeneration_turn_owned(session, row) -> bool:
    """Accept only a final row whose provenance proves WebUI ownership."""
    if getattr(session, "read_only", False) or not isinstance(row, dict):
        return False
    session_source = _regeneration_source_class(getattr(session, "session_source", None))
    imported_session = bool(
        getattr(session, "is_cli_session", False)
        or session_source not in {"", "webui", "fork"}
    )
    raw_sources = (
        getattr(session, "raw_source", None),
        getattr(session, "source_tag", None),
    )
    row_source = row.get("_source") or row.get("source")
    if session_source == "fork":
        if any(source and not _regeneration_source_allowed(source) for source in raw_sources):
            return False
        # A delegation wakeup INSIDE a fork session carries
        # ``_source: delegation_wakeup`` (the hidden-row predicate keys on it)
        # plus ``_fork_child_turn`` (the fork ownership proof this gate reads).
        # Rejecting the row on its source alone — before the ownership proof
        # is consulted — made regeneration after an async delegation in a fork
        # return regeneration_read_only in both save modes (#7882 re-gate
        # must-fix 1). Accept the wakeup source ONLY when the row proves fork
        # ownership below (parent session + matching child turn); the proof
        # itself is unchanged.
        if (
            row_source
            and row_source != "delegation_wakeup"
            and not _regeneration_source_allowed(row_source)
        ):
            return False
        return bool(
            getattr(session, "parent_session_id", None)
            and row.get("_fork_child_turn") == getattr(session, "session_id", None)
        )
    if imported_session:
        token = row.get("_active_turn_token")
        if not isinstance(token, str) or not token.strip() or ":" not in token:
            return False
        stream_id, started_at = token.rsplit(":", 1)
        try:
            started = float(started_at)
        except (TypeError, ValueError):
            return False
        from api.process_event_utils import build_active_turn_token
        if not math.isfinite(started) or started <= 0:
            return False
        if build_active_turn_token(stream_id, started) != token:
            return False
    else:
        if any(source and not _regeneration_source_allowed(source) for source in raw_sources):
            return False
        if row_source and not _regeneration_source_allowed(row_source):
            return False
    return True


@dataclass(frozen=True)
class RegenerationTurn:
    user_index: int
    assistant_index: int
    message: dict
    message_text: str
    attachments: list
    source: str
    message_count: int
    revision: str
    row_digest: str


@dataclass(frozen=True)
class RegenerationPlan:
    canonical_rows: list
    canonical_context: list
    turn: RegenerationTurn
    revision: str
    row_digest: str
    message_count: int
    truncation_boundary: int


def plan_regeneration(session, *, expected_revision=None, lock_held=False):
    """Prepare one canonical display/context pair for a locked regeneration."""
    lock_context = nullcontext() if lock_held else _get_session_agent_lock(session.session_id)
    with lock_context:
        rows, context = regeneration_state(session, use_sidecar=True)
        revision = regeneration_revision_for(rows, session=session, context=context)
        if expected_revision is not None and expected_revision != revision:
            raise RegenerationUnavailable("stale_regeneration_revision")
        turn = resolve_regeneration_turn(
            rows, session=session, expected_revision=revision,
            lock_held=True, context=context,
        )
        return RegenerationPlan(
            canonical_rows=copy.deepcopy(rows),
            canonical_context=copy.deepcopy(context),
            turn=turn,
            revision=revision,
            row_digest=turn.row_digest,
            message_count=len(rows),
            truncation_boundary=turn.user_index + 1,
        )


def apply_regeneration_plan(
    session,
    plan: RegenerationPlan,
    *,
    return_context_user: bool = False,
):
    """Install the prepared pair and truncate it without a second authority read."""
    def _result(success, context_user=None):
        return (success, context_user) if return_context_user else success

    if not isinstance(plan, RegenerationPlan):
        return _result(False)
    rows = copy.deepcopy(plan.canonical_rows)
    context = copy.deepcopy(plan.canonical_context)
    if len(rows) != plan.message_count or plan.truncation_boundary != plan.turn.user_index + 1:
        return _result(False)
    if regeneration_revision_for(rows, session=session, context=context) != plan.revision:
        return _result(False)
    session.messages = rows
    session.context_messages = context
    current = session.messages[plan.turn.user_index]
    if not isinstance(current, dict) or current.get("role") != "user":
        return _result(False)
    truncate_session_at_keep(session, plan.truncation_boundary)
    prepared_context, context_boundary_index = truncate_context_for_display_keep(
        context,
        rows,
        plan.truncation_boundary,
        return_boundary_index=True,
    )
    session.context_messages = prepared_context if prepared_context or not context else context[: plan.truncation_boundary]
    retained_context_user = None
    if context_boundary_index is not None:
        for context_row in reversed(session.context_messages[: context_boundary_index + 1]):
            if isinstance(context_row, dict) and context_row.get("role") == "user":
                retained_context_user = context_row
                break
    return _result(True, retained_context_user)


def snapshot_session_state(session):
    return copy.deepcopy(session.__dict__)


def restore_session_state(session, snapshot):
    session.__dict__.clear()
    session.__dict__.update(copy.deepcopy(snapshot))


def snapshot_regeneration_state(session):
    return snapshot_session_state(session)


def restore_regeneration_state(session, snapshot):
    restore_session_state(session, snapshot)


def regeneration_revision_for(rows, *, session=None, context=None) -> str:
    """Hash the canonical writable transcript and its aligned context."""
    payload = json.dumps(
        {
            "session_id": str(getattr(session, "session_id", "") or "") if session is not None else "",
            "messages": list(rows or []),
            "context_messages": list(context or []),
            "truncation_watermark": getattr(session, "truncation_watermark", None) if session is not None else None,
            "truncation_boundary": getattr(session, "truncation_boundary", None) if session is not None else None,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def regeneration_transcript(session, *, state_messages=None):
    """Return the state.db-reconciled transcript used by every authority consumer."""
    if state_messages is None:
        return regeneration_state(session)[0]
    from api.models import reconciled_state_db_messages_for_session
    return reconciled_state_db_messages_for_session(session, state_messages=state_messages)


def regeneration_context(session):
    return regeneration_state(session)[1]


_REGENERATION_SIDECAR_ANCHOR_BUDGET = 200


def _sidecar_regeneration_read_floor(session):
    """Return a state.db tail-read floor anchored by the already-loaded sidecar.

    #6826: regenerating a large session must not re-materialize the full
    state.db transcript (a >1min stall on big sessions).  When the in-memory
    sidecar is a usable reconciliation base — append-only session with no
    active truncation markers and timestamped rows — return the timestamp
    floor for a bounded ``since_timestamp`` tail read.  Rows at/after the
    floor (including any gateway/server-applied tail the sidecar has not seen
    yet) are re-read and merged, and rows the sidecar already carries are
    deduplicated by the append-only merge, so the #6611 reconciliation
    authority is preserved on the fast path.

    Returns ``None`` when the sidecar cannot anchor a tail read; callers then
    fall back to the full state.db read (unchanged behavior).
    """
    if getattr(session, "truncation_watermark", None) not in (None, ""):
        return None
    if getattr(session, "truncation_boundary", None) not in (None, ""):
        return None
    messages = getattr(session, "messages", None)
    if not isinstance(messages, list) or not messages:
        return None
    from api.models import _message_timestamp_as_float

    timestamps = [_message_timestamp_as_float(message) for message in messages]
    if any(timestamp is None for timestamp in timestamps):
        return None
    # Conservative anchor: re-read a bounded tip window so sub-second/clock
    # drift near the sidecar tip cannot hide a concurrently appended state.db
    # row, while the raw read stays tiny for huge sessions.
    return min(timestamps[-_REGENERATION_SIDECAR_ANCHOR_BUDGET:])


def _bounded_tail_snapshot_if_safe(session, read_floor):
    """Return the bounded tail rows ONLY when it is provably identical to the
    full read; otherwise None (caller must fall back to the full read).

    #6826 r3: the skipped state.db prefix (rows older than the floor) must be
    represented identically in the sidecar — same count AND same ordered
    visible identity — and the bounded tail must not repeat any skipped key
    (occurrence-count collision: a new tail turn repeating an older prompt
    would be mistaken for the old sidecar duplicate and dropped). The prefix
    proof and the tail data come from ONE read transaction (no TOCTOU).

    Any mismatch, missing database, or uncertainty returns None, so the #6611
    regeneration authority never operates on an unreconciled view.
    """
    sid = getattr(session, "session_id", None)
    if not sid:
        return None
    profile = getattr(session, "profile", None)
    from api.models import (
        _session_message_visible_key,
        get_state_db_regeneration_tail_snapshot,
    )

    snap = get_state_db_regeneration_tail_snapshot(sid, read_floor, profile=profile)
    if snap is None:
        return None  # cannot obtain a stable single-snapshot → full read
    # Compression-anchor coverage: if the anchor predates the floor the bounded
    # read can drop compacted-tail context rows (display may still match).
    anchor = getattr(session, "compression_anchor_message_key", None)
    if isinstance(anchor, dict):
        try:
            anchor_ts = float(anchor.get("ts"))
        except (TypeError, ValueError):
            anchor_ts = None
        if anchor_ts is None or anchor_ts < read_floor:
            return None
    prefix = snap["prefix"]
    if prefix.get("count") == 0 and prefix.get("null_timestamp_count") == 0:
        # Empty skipped prefix: the bounded read already covers every row.
        return snap["tail"]
    # Non-empty skipped prefix: prove identical ordered visible identity.
    sidecar_keys = []
    for message in getattr(session, "messages", None) or []:
        if not isinstance(message, dict):
            continue
        try:
            ts = float(message.get("timestamp"))
        except (TypeError, ValueError):
            ts = None
        if ts is not None and ts < read_floor:
            key = _session_message_visible_key(message)
            if key is None:
                return None
            sidecar_keys.append(key)
    if list(snap["prefix_keys"]) != sidecar_keys:
        return None  # mismatch → full read
    # Occurrence-count collision (#6826 r3 #1): if any bounded-tail key ALSO
    # occurs in the skipped prefix, the reconciler may drop the repeated tail
    # row — fall back conservatively.
    prefix_key_set = set(snap["prefix_keys"])
    for key in snap["tail_keys"]:
        if key in prefix_key_set:
            return None
    # In-tail duplicates (#6826 r5): a repeated message wholly inside the
    # bounded tail makes the reconciler's context dedup diverge from the full
    # read (display may still match) → refuse the bounded path.
    if len(snap["tail_keys"]) != len(set(snap["tail_keys"])):
        return None
    return snap["tail"]


def regeneration_state(session, *, use_sidecar=False):
    """Read one immutable state.db snapshot and reconcile both transcript views.

    ``use_sidecar=True`` (#6826) anchors the state.db read to the already
    loaded in-memory sidecar: only a bounded tail (``since_timestamp`` floor)
    is re-read instead of the full transcript, and both views still route
    through :func:`reconciled_state_db_messages_for_session`, so the #6611
    reconciliation authority (recovered display/context pair survives local
    and gateway apply) is preserved on the fast path.

    The bounded tail is only trusted when
    :func:`_bounded_tail_snapshot_if_safe` proves the skipped state.db prefix
    is identical in the sidecar (count + ordered visible identity + no
    occurrence collision + compression anchor coverage), and the tail rows
    come from the SAME single read transaction as the proof (no TOCTOU);
    otherwise the read falls back to the full transcript.
    """
    from api.models import (
        _cancelled_journal_turn_owner,
        get_state_db_session_messages,
        reconciled_state_db_messages_for_session,
    )

    bounded_tail = None
    cancelled_owner = _cancelled_journal_turn_owner(getattr(session, 'messages', None) or [], include_live_partial=True)
    if use_sidecar and not cancelled_owner:
        read_floor = _sidecar_regeneration_read_floor(session)
        if read_floor is not None:
            bounded_tail = _bounded_tail_snapshot_if_safe(session, read_floor)
    if bounded_tail is not None:
        state_messages = bounded_tail
    else:
        state_messages = get_state_db_session_messages(
            getattr(session, "session_id", None),
            profile=getattr(session, "profile", None),
            **({'include_row_identity': True} if cancelled_owner else {}),
        )
    return (
        reconciled_state_db_messages_for_session(
            session,
            state_messages=state_messages,
        ),
        reconciled_state_db_messages_for_session(
            session,
            prefer_context=True,
            state_messages=state_messages,
        ),
    )


def regeneration_revision(session) -> str:
    rows, context = regeneration_state(session, use_sidecar=True)
    return regeneration_revision_for(
        rows,
        session=session,
        context=context,
    )


def regeneration_authority(
    session,
    rows=None,
    *,
    context=None,
    full_transcript=True,
    canonical_state=None,
):
    """Mint a revision only for a complete, writable, canonical transcript."""
    if not full_transcript:
        return None
    if getattr(session, "active_stream_id", None) or getattr(session, "pending_user_message", None):
        return None
    canonical_rows, canonical_context = canonical_state or regeneration_state(session)
    rows = list(canonical_rows if rows is None else rows)
    if not rows:
        return None
    if rows != canonical_rows:
        return None
    if context is not None and list(context or []) != canonical_context:
        return None
    try:
        resolve_regeneration_turn(
            canonical_rows,
            session=session,
            context=canonical_context,
        )
    except RegenerationUnavailable:
        return None
    return regeneration_revision_for(
        canonical_rows,
        session=session,
        context=canonical_context,
    )


def resolve_regeneration_turn(
    rows,
    *,
    session=None,
    expected_revision=None,
    lock_held=False,
    context=None,
):
    """Select the current session's final complete local exchange under its lock."""
    legacy_session_call = session is None and not isinstance(rows, (list, tuple))
    legacy_context = None
    if legacy_session_call:
        session = rows
        rows, legacy_context = regeneration_state(session)
    lock_context = (
        _get_session_agent_lock(session.session_id)
        if legacy_session_call and not lock_held
        else nullcontext()
    )
    with lock_context:
        rows = list(rows or [])
        if context is None:
            context = legacy_context
        if context is None:
            _, context = regeneration_state(session)
        context = list(context)
        revision = regeneration_revision_for(rows, session=session, context=context)
        if expected_revision is not None and expected_revision != revision:
            raise RegenerationUnavailable("stale_regeneration_revision")
        if getattr(session, "active_stream_id", None):
            raise RegenerationUnavailable("session_active")
        if getattr(session, "pending_user_message", None):
            raise RegenerationUnavailable("session_active")
        assistant_index = next(
            (
                index
                for index in range(len(rows) - 1, -1, -1)
                if isinstance(rows[index], dict)
                and rows[index].get("role") == "assistant"
                and _assistant_message_has_final_visible_text(rows[index])
            ),
            None,
        )
        if assistant_index is not None:
            index = next(
                (
                    candidate
                    for candidate in range(assistant_index - 1, -1, -1)
                    if isinstance(rows[candidate], dict)
                    and rows[candidate].get("role") == "user"
                ),
                None,
            )
        else:
            index = None
        if index is not None:
            if any(
                isinstance(row, dict) and row.get("role") == "user"
                for row in rows[assistant_index + 1:]
            ):
                raise RegenerationUnavailable("no_regenerable_turn", 400)
            if any(
                isinstance(row, dict) and row.get("role") in {"assistant", "tool"}
                for row in rows[assistant_index + 1:]
            ):
                raise RegenerationUnavailable("no_regenerable_turn", 400)
            row = rows[index]
            if not _selected_regeneration_turn_owned(session, row):
                raise RegenerationUnavailable("regeneration_read_only", 403)
            content = _extract_text(row.get("content", ""))
            if content:
                row_digest = hashlib.sha256(
                    json.dumps(
                        row,
                        sort_keys=True,
                        separators=(",", ":"),
                        default=str,
                    ).encode("utf-8")
                ).hexdigest()
                return RegenerationTurn(
                    index,
                    assistant_index,
                    copy.deepcopy(row),
                    content,
                    copy.deepcopy(row.get("attachments") or []),
                    str(row.get("_source") or "webui"),
                    len(rows),
                    revision,
                    row_digest,
                )
    raise RegenerationUnavailable("no_regenerable_turn", 400)


def _assistant_message_has_final_visible_text(message) -> bool:
    from api.streaming import _assistant_message_has_final_visible_text as _has_final_text

    return _has_final_text(message)


def _live_active_stream_id(session) -> str | None:
    """Return session.active_stream_id ONLY if that stream is live in THIS
    process; else None.

    After a restart/crash the persisted active_stream_id survives in the
    session JSON but the in-memory STREAMS / ACTIVE_RUNS that actually drive a
    live turn were wiped. Exposing that dead id (e.g. via /api/session/status to
    the hidden-tab poller) would make a client attach its renderer to a stream
    that never emits — a permanent fake "thinking" state. Liveness test mirrors
    routes._clear_stale_stream_state: live iff present in STREAMS (open SSE
    channel) or ACTIVE_RUNS (worker bookkeeping) — except that a
    ``phase="cancelling"`` run is excluded on both paths, because the worker may
    still be unwinding while the client already reached a terminal state for
    that stream.
    """
    stream_id = getattr(session, 'active_stream_id', None)
    if not stream_id:
        return None
    try:
        from api import config as _cfg
        with _cfg.ACTIVE_RUNS_LOCK:
            _active_run_present = stream_id in (_cfg.ACTIVE_RUNS or {})
            _active_run_entry = (_cfg.ACTIVE_RUNS or {}).get(stream_id)
        if _active_run_present and not _cfg.active_run_is_attachable(_active_run_entry):
            return None
        with _cfg.STREAMS_LOCK:
            if stream_id in _cfg.STREAMS:
                return stream_id
        if _active_run_present:
            return stream_id
    except Exception:
        # On any introspection failure, fail SAFE (report no live stream) rather
        # than surfacing a possibly-stale id.
        return None
    return None


def session_has_manual_title(session) -> bool:
    """Return whether adaptive title refresh should leave this title alone."""
    return getattr(session, 'manual_title', False) is True


def apply_session_title_rename(session, raw_title) -> str:
    """Apply user-driven rename semantics to a Session object.

    Non-empty custom titles are protected from adaptive refresh. Clearing the
    title, or resetting it to an automatic label, removes that protection so the
    normal auto-title path can run again.
    """
    title = str(raw_title or '').strip()[:80]
    if not title:
        title = 'Untitled'
    manual_title = title.strip().casefold() not in AUTO_TITLE_LABELS
    session.title = title
    session.manual_title = manual_title
    session.llm_title_generated = False
    return title


def mark_session_title_generated(session) -> None:
    """Mark a session title as generated by the title model."""
    session.llm_title_generated = True
    session.manual_title = False


_MERGED_SUMMARY_DELIMITER = "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]"


def _is_merged_compression_carrier(row):
    """True when a user row is a merged compression carrier.

    The Agent compressor folds a summary into a retained user row when role
    alternation demands it: the row's content keeps the live text, then the
    merged-prior-context header, the summary body, and the delimiter suffix
    ("[PRIOR CONTEXT — for reference only…]…[END OF PRIOR CONTEXT — COMPACTION
    SUMMARY BELOW]…"). Content-equality matching against such a row is
    meaningless (the live text rides inside a much larger blob), and its
    presence makes earlier id-less rows identity-ambiguous.
    """
    if not isinstance(row, dict) or row.get('role') != 'user':
        return False
    if row.get('_compressed_summary'):
        return True
    content = row.get('content')
    text = content if isinstance(content, str) else ''
    if not text and isinstance(content, list):
        text = ' '.join(
            str(p.get('text') or p.get('content') or '')
            for p in content
            if isinstance(p, dict)
        )
    return _MERGED_SUMMARY_DELIMITER in text


def _truncate_context_before_row(context_messages, target_row):
    """Cut model context before the exact canonical identity of ``target_row``.

    Retry/undo select the last visible human turn in the display transcript.
    The model context must be cut at that SAME turn — not at the context's own
    last user row, which after compression can be an unrelated summary user
    while the hidden delegation handoff and its reply survive after it
    (#quiet-delegation gate review). Matching is identity-first (message id),
    then content, then timestamp — never content alone when both rows carry a
    timestamp that disagrees.

    Returns the truncated list, or None when the selected turn cannot be
    proved present in context (compression already dropped it or everything
    after it): the caller then cuts before the context's own last user row
    so the removed suffix cannot reach the next send.

    Matching is identity-first (message id), then content, then timestamp.
    Two rows that BOTH carry ids are different turns when the ids differ —
    a later user row that repeats the selected turn's text must never
    capture the cut (greptile P1). Rows with NO id are the sanitized copies
    manual compression stores: their id/timestamp identity is gone (the
    sanitize key set drops both, and the writeback re-stamps fresh
    wall-clock times), so content is the only surviving identity and a
    content match is accepted even when timestamps disagree (#7882 re-gate
    must-fix 1) — EXCEPT when a merged compression carrier makes the
    identity ambiguous (#7882 re-gate round-3 must-fix 1): when a newer
    merged carrier exists, a text-only match against an EARLIER id-less
    row is rejected (return None) so the caller's last-user fallback
    applies. The carrier folds the selected turn's text into the latest
    user row ("[PRIOR CONTEXT…|continue|END OF PRIOR CONTEXT…]"), so a
    repeated prompt ("continue") leaves several id-less same-text
    candidates and the earlier one would cut away rows master keeps.
    """
    history = context_messages if isinstance(context_messages, list) else []
    if not isinstance(target_row, dict):
        return None
    target_text = _extract_text(target_row.get('content', ''))
    target_id = target_row.get('id') or target_row.get('message_id')
    target_ts = target_row.get('timestamp')
    # Locate the newest merged compression carrier (a user row that folded a
    # summary into retained content — the delimiter suffix marks it). When one
    # exists, every id-less row BEFORE it is identity-ambiguous: the carrier
    # carries the selected turn's text inside its merged prior-content, and
    # manual-compression copies are id-less, so content cannot distinguish
    # "the selected turn" from "an earlier same-text turn the summary quoted".
    # Repeated prompts ("continue") hit exactly this shape; picking the earlier
    # occurrence drops retained rows master keeps. The id/veto paths below are
    # unaffected (an id match is proof, not an inference).
    newest_merged_carrier_idx = None
    for j in range(len(history) - 1, -1, -1):
        row_j = history[j]
        if (
            isinstance(row_j, dict)
            and row_j.get('role') == 'user'
            and _is_merged_compression_carrier(row_j)
        ):
            newest_merged_carrier_idx = j
            break
    for i in range(len(history) - 1, -1, -1):
        row = history[i]
        if not isinstance(row, dict) or row.get('role') != 'user':
            continue
        row_id = row.get('id') or row.get('message_id')
        if target_id is not None and row_id is not None and row_id != target_id:
            continue
        if target_id is not None and row_id == target_id:
            return history[:i]
        if _extract_text(row.get('content', '')) != target_text:
            continue
        if row_id is None:
            # Id-less context row (sanitized compression copy, #7882 re-gate
            # must-fix 1): content is the only surviving identity; the fresh
            # re-stamped timestamp must not veto the match. The different-id
            # veto above still applies whenever BOTH rows carry ids.
            #
            # Round-3 must-fix 1: with a newer merged carrier in the context,
            # this text-only match is ambiguous (the carrier may quote the
            # same text and the sanitized copy may be an EARLIER turn, not
            # the selected one). Reject so the caller's last-user fallback
            # cuts at the carrier instead of dropping retained history.
            if (
                newest_merged_carrier_idx is not None
                and i < newest_merged_carrier_idx
            ):
                return None
            return history[:i]
        row_ts = row.get('timestamp')
        if target_ts is not None and row_ts is not None:
            if row_ts == target_ts:
                return history[:i]
            continue
        return history[:i]
    return None


def _context_prefix_before_last_user(context_messages):
    """Cut before the context's own last user row (fallback truncation).

    The retry/undo fallback for a selected turn that cannot be proved
    present in context. Cutting before the LAST user row — hidden
    delegation rows included — keeps earlier context (e.g. the compression
    summary user) instead of clearing everything, while still removing the
    tail that could carry the hidden handoff's reply (the earlier request
    was to clear the removed suffix, not the whole context).
    """
    history = context_messages if isinstance(context_messages, list) else []
    for i in range(len(history) - 1, -1, -1):
        row = history[i]
        if isinstance(row, dict) and row.get('role') == 'user':
            return history[:i]
    return []


def _truncation_watermark_for(messages):
    history = list(messages or [])
    if not history:
        return 0.0
    try:
        return float(history[-1].get('timestamp') or 0)
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _read_cli_session_messages_with_row_identity(sid, *, profile=None, reader=None):
    """Read an origin transcript with durable row identity when supported.

    This is the single compatibility fallback for both refresh and truncation
    boundary recording.  ``reader`` lets route-level integrations keep their
    existing substituted reader while sharing the same keyword fallback.
    Non-``TypeError`` read failures propagate to the caller.
    """
    if reader is None:
        import api.models as models
        reader = models.get_cli_session_messages
    try:
        return reader(
            sid,
            profile=profile,
            include_row_identity=True,
        )
    except TypeError:
        return reader(sid, profile=profile)


def _state_db_rows_for_session(sid, *, profile=None):
    """Return the origin transcript with durable row identity when available.

    ``None`` means the origin could not be read at all, while an empty list is
    a proven empty transcript.  The shared reader owns the keyword fallback;
    this wrapper only supplies the count helper's historical error semantics.
    """
    try:
        return _read_cli_session_messages_with_row_identity(sid, profile=profile)
    except Exception:
        return None


def _state_db_row_count_for_session(sid, *, profile=None):
    """Return the number of state.db rows for *sid* at truncation time.

    The count is recorded as ``truncation_state_db_row_count`` so the next
    chat-start refresh can append only rows after that position.  Returns
    ``None`` when the count cannot be determined.
    """
    rows = _state_db_rows_for_session(sid, profile=profile)
    if rows is not None:
        return len(rows)
    return None


def _truncation_state_db_row_frontier(messages, origin_messages=None):
    """Return the durable state.db row id the copy had reached before the cut.

    #9369: the frontier is the boundary the COPY had reached in the origin
    transcript — the last origin row the copy held before the user truncated
    it.  It must be read from the copy's OWN rows before the truncation, not
    from the origin transcript's tail: the origin may already have moved
    further ahead than the copy, and the tail would swallow genuinely new
    rows.

    When the origin transcript is available, match the copy's rows against it
    in order.  Durable row id is authoritative when present; otherwise the
    existing message merge key identifies the corresponding origin row.  This
    handles both historically partial default-reader identities and a trailing
    WebUI-owned row with no origin identity: the frontier is the last MATCHED
    origin row, not simply the copy's last row or maximum stamped id.

    Returns ``None`` when no origin row can be matched and the copy's last row
    also has no proven identity, in which case the caller keeps the legacy
    count-based marker.
    """
    if not messages:
        return None
    if origin_messages:
        origin_rows = list(origin_messages)
        last_row_id = None
        pointer = 0
        for copy_message in messages:
            copy_row_id = _state_db_row_identity(copy_message)
            matched_index = None
            for index in range(pointer, len(origin_rows)):
                origin_message = origin_rows[index]
                if copy_row_id is not None:
                    if _state_db_row_identity(origin_message) == copy_row_id:
                        matched_index = index
                        break
                elif _session_message_merge_key(copy_message) == _session_message_merge_key(origin_message):
                    matched_index = index
                    break
            if matched_index is None:
                # A WebUI-owned row, or an origin row removed by compression,
                # does not move the boundary.  Keep scanning from the same
                # origin position so later copy rows can still match.
                continue
            pointer = matched_index + 1
            origin_row_id = _state_db_row_identity(origin_rows[matched_index])
            if origin_row_id is not None:
                try:
                    last_row_id = int(origin_row_id)
                except (TypeError, ValueError):
                    pass
        if last_row_id is not None:
            return last_row_id
    return _state_db_row_identity(messages[-1])


def _merge_truncation_state_db_row_frontier(prior_frontier, cut_frontier):
    """Keep the higher of the previously recorded frontier and this cut's.

    #9369 second cut: truncating the same claimed copy again sees an
    already-shortened transcript, so the last matched origin row can sit
    BELOW the frontier the first cut recorded.  Replacing the marker with
    that lower value would move the boundary backwards and let the rows
    removed by the first cut resurrect on the next refresh, so the frontier
    only ever moves forward.  Either side may be ``None`` (no proven origin
    row identity on that cut); the other one still stands.
    """
    candidates: list[int] = []
    for candidate in (prior_frontier, cut_frontier):
        if candidate is None:
            continue
        try:
            candidates.append(int(candidate))
        except (TypeError, ValueError):
            continue
    return max(candidates) if candidates else None


def _stamp_intentional_shrink_generation(session, old_message_count: int, new_message_count: int) -> bool:
    """Stamp a new generation only when the visible message list shrinks."""
    if new_message_count >= old_message_count:
        return False
    session.intentional_shrink_generation = uuid.uuid4().hex
    session.transcript_generation = max(0, int(getattr(session, 'transcript_generation', 0) or 0)) + 1
    session.transcript_generation_baseline = max(0, int(new_message_count))
    return True


def truncate_context_for_display_keep(
    context_messages: list | None,
    full_messages: list | None,
    keep: int,
    *,
    return_boundary_index: bool = False,
) -> list:
    """Align model context with display prefix ``full_messages[:keep]``."""
    def _result(rows, boundary_index=None):
        return (rows, boundary_index) if return_boundary_index else rows

    if keep <= 0:
        return _result([])
    ctx = context_messages if isinstance(context_messages, list) else []
    msgs = full_messages if isinstance(full_messages, list) else []
    if not ctx:
        return _result([])
    if len(msgs) == 0:
        return _result([])
    # Only the perfectly-parallel case (display and context row-for-row) can be
    # sliced at the raw display index. When the two arrays differ in length —
    # in EITHER direction — they have diverged and need alignment:
    #   * context LONGER than display  → an injected summary/system prefix, etc.
    #   * context SHORTER than display → large-session context trimming dropped
    #     turns from the model context that the display still shows.
    # The shorter-context case is the one that broke forked large sessions: the
    # old ``len(ctx) <= len(msgs)`` guard short-circuited to ``ctx[:keep]``,
    # slicing the shorter context at the display index (landing mid-turn, e.g.
    # on an assistant tool_call whose result was past the cut). Fall through to
    # the signature matcher for both divergent cases so the cut lands on a real
    # turn boundary. Any residual dangling tool_use in the persisted context is
    # made wire-safe on the send path (streaming: ``_sanitize_messages_for_api``
    # strips unanswered tool_calls; gateway: it forwards no tool_calls/tool rows
    # at all), so we do not re-do that trimming here.
    if len(ctx) == len(msgs):
        return _result(ctx[:keep], min(keep, len(ctx)) - 1)

    def _row_signature(row: Any) -> tuple[str, ...] | None:
        if not isinstance(row, dict):
            return None
        tool_calls = row.get('tool_calls')
        tool_calls_sig = json.dumps(tool_calls, sort_keys=True, default=str) if tool_calls else ''
        return (
            str(row.get('role') or ''),
            str(row.get('content') or ''),
            str(row.get('tool_call_id') or ''),
            str(row.get('tool_use_id') or ''),
            str(row.get('tool_name') or row.get('name') or ''),
            tool_calls_sig,
        )

    # Materialize signatures once.  The matcher deliberately keeps the original
    # rows in ``ctx``; these records are only an alignment index. A signature
    # failure is deferred because the old matcher may return before reaching it.
    context_records = []
    deferred_signature_positions: list[int] = []
    for idx, row in enumerate(ctx):
        try:
            row_signature = _row_signature(row)
        except Exception:
            row_signature = None
            deferred_signature_positions.append(idx)
        context_records.append((row, row_signature))
    message_signatures = [_row_signature(message) for message in msgs]
    id_positions: dict[Any, list[int]] = {}
    signature_positions: dict[tuple[str, ...], list[int]] = {}
    signature_no_id_positions: dict[tuple[str, ...], list[int]] = {}
    signature_no_timestamp_positions: dict[tuple[str, ...], list[int]] = {}
    signature_no_id_no_timestamp_positions: dict[tuple[str, ...], list[int]] = {}
    signature_timestamp_positions: dict[
        tuple[tuple[str, ...], Any], list[int]
    ] = {}
    signature_timestamp_no_id_positions: dict[
        tuple[tuple[str, ...], Any], list[int]
    ] = {}
    unsafe_id_positions: list[int] = []
    unsafe_timestamp_positions: dict[tuple[str, ...], list[int]] = {}
    unsafe_timestamp_no_id_positions: dict[tuple[str, ...], list[int]] = {}

    def _safe_raw_value(value: Any) -> bool:
        # Keep dict lookup semantics aligned with the old explicit ``==`` scan:
        # only ordinary built-in metadata values may use the raw-value indexes.
        # In particular, custom objects and non-reflexive NaN values can make a
        # dict find a key that the old equality check rejected.
        if value is None:
            return True
        if type(value) not in (str, int, float):
            return False
        try:
            hash(value)
            return value == value
        except Exception:
            return False

    for idx, (context_row, context_sig) in enumerate(context_records):
        if context_sig is not None:
            signature_positions.setdefault(context_sig, []).append(idx)
        if not isinstance(context_row, dict):
            continue
        context_id = context_row.get('id')
        context_ts = context_row.get('timestamp')
        if context_sig is not None:
            if context_id is None:
                signature_no_id_positions.setdefault(context_sig, []).append(idx)
            if context_ts is None:
                signature_no_timestamp_positions.setdefault(context_sig, []).append(idx)
            if context_id is None and context_ts is None:
                signature_no_id_no_timestamp_positions.setdefault(
                    context_sig, []
                ).append(idx)
        if context_id is not None and _safe_raw_value(context_id):
            id_positions.setdefault(context_id, []).append(idx)
        elif context_id is not None:
            unsafe_id_positions.append(idx)
        if (
            context_sig is not None
            and context_ts is not None
            and _safe_raw_value(context_ts)
        ):
            timestamp_key = (context_sig, context_ts)
            signature_timestamp_positions.setdefault(timestamp_key, []).append(idx)
            if context_id is None:
                signature_timestamp_no_id_positions.setdefault(
                    timestamp_key, []
                ).append(idx)
        elif context_sig is not None and context_ts is not None:
            unsafe_timestamp_positions.setdefault(context_sig, []).append(idx)
            if context_id is None:
                unsafe_timestamp_no_id_positions.setdefault(
                    context_sig, []
                ).append(idx)

    def _first_at_or_after(positions: list[int] | None, start_idx: int) -> int | None:
        if not positions:
            return None
        offset = bisect_left(positions, start_idx)
        return positions[offset] if offset < len(positions) else None

    def _lazy_first_match_from(
        message: Any,
        start_idx: int,
    ) -> tuple[int | None, int | None]:
        """Match exactly as the original ordered scan did."""
        msg_sig = _row_signature(message)
        if msg_sig is None:
            return None, None
        weak_matches: list[int] = []
        for idx in range(start_idx, len(ctx)):
            context_row = ctx[idx]
            context_sig = _row_signature(context_row)
            if context_sig is None or not isinstance(context_row, dict):
                continue
            context_id = context_row.get('id')
            msg_id = message.get('id')
            if context_id is not None and msg_id is not None:
                if context_id == msg_id:
                    return idx, None
                continue
            if context_sig != msg_sig:
                continue
            context_ts = context_row.get('timestamp')
            msg_ts = message.get('timestamp')
            if context_ts is not None and msg_ts is not None:
                if context_ts == msg_ts:
                    return idx, None
                continue
            weak_matches.append(idx)
            if len(weak_matches) > 1:
                return None, weak_matches[0]
        return (weak_matches[0], None) if len(weak_matches) == 1 else (None, None)

    def _first_match_from(
        message_idx: int,
        message: Any,
        start_idx: int,
    ) -> tuple[int | None, int | None]:
        msg_sig = message_signatures[message_idx]
        if msg_sig is None:
            return None, None
        msg_id = message.get('id')
        msg_ts = message.get('timestamp')
        deferred_reachable = _first_at_or_after(
            deferred_signature_positions, start_idx
        ) is not None
        unsafe_id_reachable = (
            msg_id is not None
            and _first_at_or_after(unsafe_id_positions, start_idx) is not None
        )
        unsafe_timestamp_candidates = (
            unsafe_timestamp_no_id_positions.get(msg_sig, [])
            if msg_id is not None
            else unsafe_timestamp_positions.get(msg_sig, [])
        )
        unsafe_timestamp_reachable = (
            msg_ts is not None
            and _first_at_or_after(unsafe_timestamp_candidates, start_idx) is not None
        )
        if not _safe_raw_value(msg_id) or not _safe_raw_value(msg_ts):
            return _lazy_first_match_from(message, start_idx)
        if deferred_reachable or unsafe_id_reachable or unsafe_timestamp_reachable:
            return _lazy_first_match_from(message, start_idx)

        exact_positions: list[int] = []
        if msg_id is not None:
            id_idx = _first_at_or_after(id_positions.get(msg_id), start_idx)
            if id_idx is not None:
                exact_positions.append(id_idx)
        if msg_ts is not None:
            timestamp_key = (msg_sig, msg_ts)
            if msg_id is not None:
                timestamp_positions = signature_timestamp_no_id_positions.get(
                    timestamp_key, []
                )
            else:
                timestamp_positions = signature_timestamp_positions.get(
                    timestamp_key, []
                )
            timestamp_idx = _first_at_or_after(timestamp_positions, start_idx)
            if timestamp_idx is not None:
                exact_positions.append(timestamp_idx)
        exact_idx = min(exact_positions, default=None)

        if msg_id is not None and msg_ts is not None:
            weak_candidates = signature_no_id_no_timestamp_positions.get(msg_sig)
        elif msg_id is not None:
            weak_candidates = signature_no_id_positions.get(msg_sig)
        elif msg_ts is not None:
            weak_candidates = signature_no_timestamp_positions.get(msg_sig)
        else:
            weak_candidates = signature_positions.get(msg_sig)
        weak_start = bisect_left(weak_candidates, start_idx) if weak_candidates else 0
        weak_positions = weak_candidates[weak_start:weak_start + 2] if weak_candidates else []
        second_weak_idx = weak_positions[1] if len(weak_positions) > 1 else None
        if second_weak_idx is not None and (
            exact_idx is None or second_weak_idx < exact_idx
        ):
            return None, weak_positions[0]
        if exact_idx is not None:
            return exact_idx, None
        return (weak_positions[0], None) if len(weak_positions) == 1 else (None, None)

    matches = [None] * len(msgs)
    ambiguous_matches = [None] * len(msgs)
    next_ctx_idx = 0
    for msg_idx, message in enumerate(msgs):
        match_idx, ambiguous_idx = _first_match_from(msg_idx, message, next_ctx_idx)
        matches[msg_idx] = match_idx
        ambiguous_matches[msg_idx] = ambiguous_idx
        if match_idx is not None:
            next_ctx_idx = match_idx + 1

    # Cut at the first unkept display turn, or fallback to the last kept turn
    # if the boundary is not directly alignable.
    if keep < len(msgs):
        last_kept = None
        if keep > 0:
            last_kept = matches[keep - 1]
        first_unkept = matches[keep]
        if first_unkept is not None:
            if (
                last_kept is not None
                and isinstance(msgs[keep - 1], dict)
                and msgs[keep - 1].get('role') == 'user'
            ):
                return _result(ctx[:last_kept + 1], last_kept)
            return _result(ctx[:first_unkept], first_unkept - 1)
        if last_kept is not None:
            ambiguous_first_unkept = ambiguous_matches[keep]
            if (
                ambiguous_first_unkept is not None
                and isinstance(msgs[keep - 1], dict)
                and msgs[keep - 1].get('role') != 'user'
            ):
                return _result(ctx[:ambiguous_first_unkept], ambiguous_first_unkept - 1)
            return _result(ctx[:last_kept + 1], last_kept)

        # Both boundary rows were ambiguous/unmatched (common in large sessions
        # where context rows have lost their id/timestamp so the matcher can't
        # disambiguate structurally-identical rows). Only for the shorter-context
        # case: cut just past the LAST display row in the kept prefix that
        # resolved to a context index — preferring an exact match but accepting
        # an ambiguous (weak) one, mirroring how the sibling branches above fold
        # ``ambiguous_matches`` into the boundary. Accepting the weak match keeps
        # the forked boundary turn's own context (often exactly that ambiguous
        # row) instead of dropping back to an earlier exact match. It still errs
        # toward UNDER-keeping rather than slicing at the raw display index,
        # which would over-keep and mis-attribute later context rows to the kept
        # display turns. The context-longer case (injected summary prefix) is
        # left to the #5096 fallback below, which preserves that prefix.
        if len(ctx) < len(msgs):
            for i in range(keep - 1, -1, -1):
                resolved = matches[i] if matches[i] is not None else ambiguous_matches[i]
                if resolved is not None:
                    return _result(ctx[:resolved + 1], resolved)

    # Final fallback preserves #5096 behavior when alignment is unreliable
    # (no display row resolved to a context index, or keep >= len(msgs)).
    prefix_len = max(0, len(ctx) - len(msgs))
    prefix = ctx[:prefix_len]
    suffix = ctx[prefix_len:]
    result = prefix + suffix[:keep]
    return _result(result, len(result) - 1 if result else None)


def _record_cli_truncation_boundary(session, full_messages):
    """Record the origin boundary before any display-history shrink.

    Truncate, retry, and undo all remove a suffix from a claimed CLI/TUI copy.
    They must leave the same durable frontier, otherwise the next refresh
    cannot distinguish the removed suffix from genuinely newer origin rows.
    """
    # #9369: read the identity-bearing origin once.  The same snapshot supplies
    # the legacy count and the evidence needed to match the copy's last
    # consumed origin row.
    origin_rows = _state_db_rows_for_session(
        session.session_id, profile=getattr(session, "profile", None),
    )
    session.truncation_state_db_row_count = (
        len(origin_rows)
        if origin_rows is not None
        else _state_db_row_count_for_session(
            session.session_id, profile=getattr(session, "profile", None),
        )
    )
    # The frontier is the last origin row the pre-cut copy held.  A repeated
    # cut can derive a lower value from the already-shortened copy, so the
    # prior frontier remains a monotonic lower bound.
    session.truncation_state_db_row_frontier = (
        _merge_truncation_state_db_row_frontier(
            getattr(session, "truncation_state_db_row_frontier", None),
            _truncation_state_db_row_frontier(full_messages, origin_rows),
        )
    )


def truncate_session_at_keep(session, keep: int) -> tuple[int, int]:
    """Truncate display + context; set watermark/boundary. Returns old counts."""
    full_messages = list(session.messages or [])
    old_msg_count = len(full_messages)
    old_ctx_count = len(getattr(session, 'context_messages', None) or [])
    session.messages = full_messages[:keep]
    # The live array is now the whole transcript. The load-time sidecar counts
    # describe the pre-truncation file, and compact() prefers them over the
    # live array, so the clear route (keep=0, save, return s.compact()) used to
    # answer with the old total. Drop them: compact() then counts the live
    # array, exactly as for a session that was never loaded. Nothing is
    # re-assigned at save time, so concurrent saves cannot race a stale value
    # back in (#8310 /status "Total messages" row).
    session._metadata_message_count = None
    session._metadata_visible_message_count = None
    _stamp_intentional_shrink_generation(session, old_msg_count, len(session.messages))
    if isinstance(getattr(session, 'context_messages', None), list):
        session.context_messages = truncate_context_for_display_keep(
            session.context_messages,
            full_messages,
            keep,
        )
    session.truncation_watermark = _truncation_watermark_for(session.messages)
    session.truncation_boundary = session.truncation_watermark
    if getattr(session, "is_cli_session", False):
        _record_cli_truncation_boundary(session, full_messages)
    # Gateway delegation results delivered before this point are cleared away with the transcript.
    session.delegation_cutoff_ts = time.time()
    return old_msg_count, old_ctx_count


def retry_last(session_id: str) -> dict[str, Any]:
    """Truncate the session to before the last user message, return its text.

    Mirrors gateway/run.py:_handle_retry_command. Caller (webui frontend)
    is expected to put the returned text back in the composer and call
    send() to resume the conversation -- the agent's gateway calls its own
    _handle_message; the webui has no equivalent in-process pipeline.

    Raises:
        KeyError: session not found
        ValueError: no user message in transcript
    """
    # Acquire the per-session agent lock as the outermost lock so that the
    # read-modify-write of s.messages is serialised with the periodic
    # checkpoint thread, cancel_stream, and all other session writers.
    # Lock ordering: _agent_lock → LOCK → _write_session_index (LOCK).
    with _get_session_agent_lock(session_id):
        # get_session() and Session.save() both acquire the module-level LOCK
        # internally (the latter via _write_session_index()), and LOCK is a
        # non-reentrant threading.Lock — so they MUST be called outside our
        # own `with LOCK:` block to avoid self-deadlocking.
        #
        # The race we close is the read-modify-write of s.messages: two
        # concurrent /api/session/retry calls could otherwise both compute the
        # same last_user_idx from the same history and double-truncate. We
        # serialize just the in-memory mutation; persistence happens inside
        # the per-session lock so the checkpoint thread cannot race us.
        #
        # Stale-object guard: on a cache miss, two concurrent get_session()
        # calls can each load and cache a *different* Session instance for the
        # same session_id (the second store clobbers the first). Re-bind to
        # the canonical cached instance inside the lock so the mutation lands
        # on the object the next reader will see, not a stale parallel copy.
        s = get_session(session_id)  # raises KeyError if missing
        with LOCK:
            s = SESSIONS.get(session_id, s)
            history = s.messages or []
            last_user_idx = None
            for i in range(len(history) - 1, -1, -1):
                if history[i].get('role') == 'user':
                    # Hidden internal rows (delegation_wakeup) are not user
                    # turns: retrying "past" one would resubmit the internal
                    # handoff prompt as an ordinary human turn
                    # (#quiet-delegation gate review).
                    if is_hidden_transcript_row(history[i]):
                        continue
                    last_user_idx = i
                    break
            if last_user_idx is None:
                raise ValueError('No previous message to retry.')

            last_user_text = _extract_text(history[last_user_idx].get('content', ''))
            removed_count = len(history) - last_user_idx
            s.messages = history[:last_user_idx]
            _stamp_intentional_shrink_generation(s, len(history), len(s.messages))
            s.truncation_watermark = _truncation_watermark_for(s.messages)
            # Persist the original truncate cutoff so empty-sidecar recovery
            # can distinguish legitimate prefix from deleted suffix.
            s.truncation_boundary = s.truncation_watermark
            if getattr(s, "is_cli_session", False):
                _record_cli_truncation_boundary(s, history)
            if isinstance(getattr(s, 'context_messages', None), list) and s.context_messages:
                truncated_context = _truncate_context_before_row(
                    s.context_messages, history[last_user_idx]
                )
                if truncated_context is not None:
                    s.context_messages = truncated_context
                else:
                    # The selected visible human turn is not in model context
                    # any more (e.g. a manual compression stored sanitized
                    # id-less copies and re-stamped fresh timestamps, and
                    # nothing matched). Cutting only at the context's own last
                    # user row would LEAVE the hidden delegation handoff and
                    # its reply in context while the display transcript lost
                    # them (gate review finding 2). Cut before the context's
                    # own last user row — hidden rows included — so the removed
                    # suffix (handoff + reply) cannot reach the next send while
                    # the earlier summary context survives (#7882 re-gate).
                    s.context_messages = _context_prefix_before_last_user(
                        s.context_messages
                    )
        s.save()
    return {'last_user_text': last_user_text, 'removed_count': removed_count}


def undo_last(session_id: str) -> dict[str, Any]:
    """Remove the most recent user message and everything after it.

    Mirrors gateway/run.py:_handle_undo_command. Returns a preview of the
    removed text so the UI can confirm to the user.

    Raises:
        KeyError: session not found
        ValueError: no user message in transcript
    """
    # Acquire the per-session agent lock as the outermost lock so that the
    # read-modify-write of s.messages is serialised with the periodic
    # checkpoint thread, cancel_stream, and all other session writers.
    # Lock ordering: _agent_lock → LOCK → _write_session_index (LOCK).
    with _get_session_agent_lock(session_id):
        s = get_session(session_id)  # acquires LOCK transiently
        with LOCK:
            # Stale-object guard — see retry_last for the rationale.
            s = SESSIONS.get(session_id, s)
            history = s.messages or []
            last_user_idx = None
            for i in range(len(history) - 1, -1, -1):
                if history[i].get('role') == 'user':
                    # Hidden internal rows (delegation_wakeup) are not user
                    # turns: undo must remove the last VISIBLE human turn and
                    # everything after it, not the internal handoff
                    # (#quiet-delegation gate review).
                    if is_hidden_transcript_row(history[i]):
                        continue
                    last_user_idx = i
                    break
            if last_user_idx is None:
                raise ValueError('Nothing to undo.')

            removed_text = _extract_text(history[last_user_idx].get('content', ''))
            removed_count = len(history) - last_user_idx
            s.messages = history[:last_user_idx]
            _stamp_intentional_shrink_generation(s, len(history), len(s.messages))
            s.truncation_watermark = _truncation_watermark_for(s.messages)
            # Persist the original truncate cutoff.
            s.truncation_boundary = s.truncation_watermark
            if getattr(s, "is_cli_session", False):
                _record_cli_truncation_boundary(s, history)
            if isinstance(getattr(s, 'context_messages', None), list) and s.context_messages:
                truncated_context = _truncate_context_before_row(
                    s.context_messages, history[last_user_idx]
                )
                if truncated_context is not None:
                    s.context_messages = truncated_context
                else:
                    # Same compressed-history fallback as retry_last: the
                    # removed visible turn cannot be proved present in model
                    # context, so cutting before the context's own last user
                    # row — hidden rows included — is the way to keep the
                    # hidden delegation handoff out of the next send without
                    # discarding the surviving summary context (#7882 re-gate).
                    s.context_messages = _context_prefix_before_last_user(
                        s.context_messages
                    )
        s.save()  # outside LOCK -- save() re-acquires LOCK via _write_session_index()
    preview = (removed_text[:40] + '...') if len(removed_text) > 40 else removed_text
    return {
        'removed_count': removed_count,
        'removed_preview': preview,
    }


def session_status(session_id: str) -> dict[str, Any]:
    """Return a snapshot of session state for /status.

    Webui equivalent of gateway/run.py:_handle_status_command. The agent's
    "agent_running" comes from `session_key in self._running_agents`; the
    webui equivalent is whether the session has an active stream
    (active_stream_id is set).
    """
    s = get_session(session_id)
    inp = int(s.input_tokens or 0)
    out = int(s.output_tokens or 0)
    profile = getattr(s, 'profile', None) or 'default'
    try:
        from api.profiles import get_hermes_home_for_profile
        hermes_home = str(get_hermes_home_for_profile(profile))
    except Exception:
        hermes_home = ''
    return {
        'session_id': s.session_id,
        'title': s.title,
        'model': s.model,
        'profile': profile,
        'hermes_home': hermes_home,
        'workspace': s.workspace,
        'personality': s.personality,
        'message_count': len(s.messages or []),
        # #quiet-delegation: /status "messages" must not count hidden internal
        # rows (delegation_wakeup handoffs). The client (static/commands.js)
        # prefers this visible count and falls back to message_count.
        'visible_message_count': sum(
            1 for m in (s.messages or [])
            if not is_hidden_transcript_row(m)
        ),
        'created_at': s.created_at,
        'updated_at': s.updated_at,
        'agent_running': bool(getattr(s, 'active_stream_id', None)),
        # Expose the stream id itself (not just the agent_running bool) so a
        # hidden-tab poller can attach the live renderer to a server-initiated
        # turn (self-wake / cron / restart hook) without opening the persistent
        # per-session SSE while the tab is hidden. See messages.js hidden-tab
        # active-stream poll. Additive field — existing consumers ignore it.
        #
        # CRITICAL: only expose a stream id that is actually LIVE in this
        # process. After a restart/crash the persisted active_stream_id is stale
        # (the in-memory STREAMS/ACTIVE_RUNS were wiped) — handing that dead id
        # to the poller would make it attach a renderer to a stream that never
        # produces tokens (a permanent fake "thinking" state). Mirror
        # _clear_stale_stream_state's liveness test: a stream counts as live
        # only if it's in STREAMS (SSE channel open) or ACTIVE_RUNS (worker
        # bookkeeping). Otherwise report None so the poller waits for a REAL
        # server_turn_started instead of latching a ghost.
        'active_stream_id': _live_active_stream_id(s),
        'input_tokens': inp,
        'output_tokens': out,
        'total_tokens': inp + out,
        'estimated_cost': s.estimated_cost,
    }


def session_usage(session_id: str) -> dict[str, Any]:
    """Return token usage and cost for /usage.

    Mirrors gateway/run.py:_handle_usage_command's basic counters. The
    agent shows additional fields (rate-limit headroom etc.) that depend
    on provider API responses we don't have in webui -- those are deferred.
    """
    s = get_session(session_id)
    inp = int(s.input_tokens or 0)
    out = int(s.output_tokens or 0)
    return {
        'input_tokens': inp,
        'output_tokens': out,
        'total_tokens': inp + out,
        'estimated_cost': s.estimated_cost,
        'model': s.model,
    }


def _extract_text(content: Any) -> str:
    """Flatten message content to plain text. Agent stores either a string
    or a list of {type, text|...} parts; webui needs the user-typed text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if not isinstance(p, dict):
                continue
            part_type = str(p.get('type') or '').lower()
            if part_type not in ('', 'text', 'input_text', 'output_text'):
                continue
            part_text = (
                p.get('text')
                or p.get('content')
                or p.get('input_text')
                or p.get('output_text')
                or ''
            )
            parts.append(str(part_text))
        return ' '.join(parts)
    return str(content)
