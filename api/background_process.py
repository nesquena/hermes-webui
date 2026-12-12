"""Drain thread for terminal(notify_on_complete=true) agent wakeup.

The hermes-agent ``tools.process_registry.ProcessRegistry`` exposes a thread-safe
``completion_queue`` (a ``queue.Queue``) that any background process pushes onto
when it exits or matches a ``watch_patterns`` rule. In the CLI and in the
gateway adapter this queue is drained by the host's main loop; in WebUI the
queue was never read, so the agent never woke up from a ``notify_on_complete``
finish. This module restores that behavior.

The drain thread:
    1. blocks on ``completion_queue.get()`` in a worker thread,
    2. looks up the WebUI session_id from ``PROCESS_SESSION_INDEX`` (keyed on
       the per-process ``session_key`` env var captured at spawn time),
    3. formats a synthetic ``[IMPORTANT: ...]`` wakeup prompt, identical in
       intent to ``cli._format_process_notification`` and
       ``gateway.run._format_gateway_process_notification`` so the agent sees
       the same payload regardless of host,
    4. emits a canonical ``bg_task_complete`` SSE event (plus a temporary
       ``process_complete`` alias for the migration window) on the active
       stream(s) for that session (DEMOTED to pure live-view — an open tab
       streams the turn live), records a server-side marker in
       ``PENDING_BG_TASK_COMPLETIONS``,
       and — Option Z PIVOT — starts the agent wakeup turn **directly
       server-side** when the session is idle (``_start_server_side_wakeup_turn``
       → ``routes.start_session_turn``). This needs NO browser round-trip, so
       the closed-tab case works exactly like CLI / Telegram / gateway
       self-wake. When a turn is already active the wakeup is NOT started here;
       the ``PENDING_BG_TASK_COMPLETIONS`` marker is left for PR #2279's
       next-turn drain (``api/streaming._drain_webui_process_notifications``).

The marker is *not* required for delivery — it's a telemetry-style flag the
turn handler can read to know "this stream is a process_complete wakeup, not a
human-typed prompt". It also lets the PR #2279 next-turn drain deliver the
wakeup when a turn was active at completion time; the marker drains harmlessly
on the next turn for the session.

Watch-pattern events share the same queue but produce a different SSE payload;
this module routes them to the same listener so the frontend's single
``process_complete`` handler can re-POST either flavor verbatim.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
import uuid
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any, Optional

from api.process_event_utils import (
    ASYNC_DELIVERY_ROUTING_RETRY_SECONDS,
    claim_async_delegation_delivery,
    complete_async_delegation_delivery,
    completion_delivery_id,
    release_async_delegation_delivery,
    requeue_async_delegation_event,
    restore_durable_process_completions,
    schedule_async_delegation_claim_retry,
)

logger = logging.getLogger(__name__)

# ── display.background_process_notifications gate (local patch, 2026-11-05;
#    session-owned profile + resolved-config repair, 2026-12-05;
#    owning-profile .env binding repair, 2026-12-08) ──
# Honour the hermes-agent profile setting so a profile that opted out of
# process-driven agent wakes (``off``) is respected in WebUI sessions too.
# Mirrors tui_gateway/session_notifications._background_notifications_off: the
# SSE completion card stays (display layer), only the agent wake is suppressed.
#
# Three repairs over the first form, all from review:
#   * The setting is resolved for the profile that OWNS the completed job's
#     session, not the process-launch profile. WebUI profile switches are
#     per-browser and never move ``get_process_profile_home()``, so a launch
#     profile with ``off`` used to silence other profiles' wakeups while a
#     named profile's own opt-out was ignored.
#   * Reading goes through the per-profile config readers rather than raw YAML
#     or a private cache, so an authoritative ``HERMES_CONFIG_PATH`` is honoured.
#   * A config file that belongs to the OWNING profile is read raw and its
#     ``${VAR}`` references are resolved under THAT profile's ``.env`` binding
#     (``api.profiles.load_profile_config`` — the same binding
#     ``profile_env_binding`` gives a named profile: its own ``.env`` only,
#     never the process env, #3961). The completion-drain thread never carries
#     a named profile's ``.env``, so routing that file through the ambient
#     resolver read a profile-local ``${BG_NOTIFICATIONS}`` as unresolved (or
#     worse, as a conflicting process value) instead of the profile's own
#     ``off`` (#9540 review). An already process-resolved ambient dict is
#     used as-is and never re-expanded: its references' owner is lost.
# Fail-open on any resolution or read error.


def _gate_config_view(profile_home) -> dict:
    """The config dict the notifications gate reads for ``profile_home``.

    Two sources, one owner each:
      * No profile home: ``get_config_for_profile_home`` unchanged (the
        ambient/in-memory view, with its in-memory overrides and the
        process-bound ``${VAR}`` view, never re-expanded here).
      * A known owning profile: the file the supported resolution rules pick
        for it (``api.config.isolated_profile_config_path``, so the
        ``HERMES_CONFIG_PATH`` rules still apply), parsed fresh and expanded
        under the owning profile's env-file binding with no process-env
        fallback. This holds even when that file is the one the server
        process itself loaded: the in-memory view is process-bound, so an
        owner read through it could resolve a ``${VAR}`` against the
        server's environment instead of the owner's (#9540).
    A nonexistent home is ``{}`` — profiles are islands, never an ambient
    fallback. So is a known owner whose file cannot be read (fail open).
    """
    from api.config import get_config_for_profile_home

    if profile_home:
        try:
            from api.config import _load_yaml_config_file_raw, isolated_profile_config_path
            from api.profiles import expand_profile_config

            source = isolated_profile_config_path(profile_home)
            if source is None:
                return {}
            raw = _load_yaml_config_file_raw(Path(source))
            if not isinstance(raw, dict) or not raw:
                return {}
            expanded = expand_profile_config(profile_home, raw)
            if isinstance(expanded, dict):
                return expanded
        except Exception:
            # Fail open like master: an owner whose config cannot be read
            # keeps its wake. Never substitute the process-wide config: it is
            # not the owner's view and can say ``off`` where the owner's
            # own file says on (#9540).
            logger.debug(
                "owning-profile config view unavailable; assuming on",
                exc_info=True,
            )
        return {}
    return get_config_for_profile_home(profile_home, isolate_config_override=True) or {}


def _background_notifications_off(session_id: Optional[str] = None) -> bool:
    """Whether the session's owning profile set ``display.background_process_notifications: off``.

    Without a session (or for a session that cannot be read) this falls back
    to the ambient/process profile, matching every other server-default config
    reader. A session that IS known resolves to its owning profile; an empty
    ``profile`` on a known row is a legacy root-profile row
    (``api.profiles._profiles_match`` treats ``None`` as ``'default'``), so it
    reads the root profile, never the ambient one. When a named profile owns the
    session, its own config file — and its own ``.env`` binding — decides.
    """
    try:
        profile_home = None
        if session_id:
            try:
                from api.models import get_session

                session = get_session(session_id, metadata_only=True)
                if session is not None:
                    from api.profiles import get_hermes_home_for_profile

                    profile_home = get_hermes_home_for_profile(
                        getattr(session, "profile", None) or "default"
                    )
            except Exception:
                # Unknown/unreadable session: keep the ambient resolver
                # rather than guessing.
                profile_home = None
        cfg = _gate_config_view(profile_home) or {}
        raw = (cfg.get("display") or {}).get("background_process_notifications")
        return raw is False or str(raw or "").strip().lower() == "off"
    except Exception:
        logger.debug(
            "background_process_notifications unreadable; assuming on", exc_info=True
        )
        return False


_DRAIN_THREAD: Optional[threading.Thread] = None
_DRAIN_STOP = threading.Event()
_PROCESS_RECOVERY_DONE = False
_PROCESS_CHECKPOINT_RECOVERED = False
_PROCESS_RECOVERY_LOCK = threading.Lock()

_REAPER_THREAD: Optional[threading.Thread] = None
_REAPER_STOP = threading.Event()
_REAPER_INTERVAL_SECS = 60.0

# Serializes the check-then-start of the module's daemon threads
# (``start_drain_thread`` / ``start_session_channel_reaper``). Without it two
# concurrent callers can both observe ``is_alive() == False`` and each spawn a
# thread; the loser's thread is never referenced by the module global and runs
# forever, un-joinable. A dedicated lock (not the purpose-bound
# ``SESSION_CHANNELS_LOCK`` / ``_EMIT_COALESCE_LOCK``) keeps this narrow.
_THREAD_LIFECYCLE_LOCK = threading.Lock()

# T3: per-session coalesce gate for the public bg_task_complete SSE emit.
# The server-side wakeup path remains immediate; only the browser-observation
# frame is throttled so a burst of background task completions does not flood an
# open tab. The first emit for a session fires immediately, then any further
# emits inside the 1s window are payload-replaced and flushed after 1s of quiet.
_EMIT_COALESCE_WINDOW_SECS = 1.0
_EMIT_COALESCE_LOCK = threading.Lock()
_LAST_EMIT_TS: dict[str, float] = {}
_PENDING_EMIT_PAYLOADS: dict[str, dict] = {}
_PENDING_EMIT_TIMERS: dict[str, threading.Timer] = {}


# ── Persistent per-session SSE channel (Option X) ──────────────────────────
# SESSION_CHANNELS maps WebUI session_id -> SessionChannel. Each channel owns
# zero or more queue.Queue subscribers (one per active EventSource tab) and
# is collected by ``_reaper_loop`` after the last subscriber drops + a grace
# period, or after the session has been idle for SESSION_CHANNEL_IDLE_TTL_SECS.
#
# Why a sibling registry to STREAMS:
#   STREAMS is keyed on stream_id (one per agent turn) and is torn down by
#   /api/chat/stream's `finally` when the turn ends. process_complete events
#   from background processes that exit BETWEEN turns therefore have no live
#   STREAMS channel to ride. SESSION_CHANNELS is keyed on session_id, lives
#   across turns, and gives the frontend a stable subscription that survives
#   stream_end / cancel / reconnect.
SESSION_CHANNELS: dict[str, "SessionChannel"] = {}
SESSION_CHANNELS_LOCK = threading.Lock()
# Keepalive interval of the session SSE writer (api/routes.py:
# ``_SSE_HEARTBEAT_INTERVAL_SECONDS``). Mirrored here as a plain number on purpose:
# routes imports this module, so importing back would be circular. It bounds how
# often a HEALTHY idle subscriber proves itself to the writer-liveness signal.
SESSION_CHANNEL_KEEPALIVE_SECS = 5.0
_SESSION_CHANNEL_REPLAY_LIMIT = 32


def _parse_channel_cursor_watermark(cursor: str | None) -> int | None:
    """Extract the replay watermark from a channel cursor.

    A cursor has the shape ``session-channel:<token>@<seq>`` where ``<seq>`` is
    the channel's monotonic replay counter (the value observed at connect time
    for the synthetic ``initial`` cursor, or the frame's own position for a
    delivered frame). Returns the integer watermark, or ``None`` when ``cursor``
    is not a watermarked cursor (a payload event id, a legacy marker without an
    ``@seq`` suffix, or anything malformed) so the caller fails closed. This
    parses the grammar only; ``SessionChannel._cursor_watermark`` additionally
    binds ``<token>`` to the minting channel incarnation.
    """
    if not cursor or not isinstance(cursor, str):
        return None
    if not cursor.startswith("session-channel:"):
        return None
    marker, sep, seq_text = cursor.rpartition("@")
    if not sep or not marker.startswith("session-channel:"):
        return None
    try:
        return int(seq_text)
    except (TypeError, ValueError):
        return None


class _SessionChannelFrame(tuple):
    """An ``(event, data)`` subscriber payload that also knows its wire cursor.

    Consumers keep unpacking/comparing it as a plain two-tuple. ``cursor`` is
    the SSE ``id:`` the route writes for this frame: a per-frame replay cursor
    in the same ``session-channel:<token>@<seq>`` grammar as the synthetic
    subscribe cursor, NOT the payload ``event_id``. The dual-name completion
    emit (``bg_task_complete`` + legacy ``process_complete`` alias) repeats one
    ``event_id`` across two retained frames, so an ``event_id`` cannot address
    a unique replay position; the monotonic ``seq`` can. Frames without a
    replayable ``event_id`` carry an empty cursor and are written without an
    ``id:`` line. The payload itself is untouched, so the browser's
    ``(session_id, event_id)`` dedupe is unaffected.
    """

    cursor: str

    def __new__(cls, event: str, data: Any, cursor: str = ""):
        frame = tuple.__new__(cls, (event, data))
        frame.cursor = cursor
        return frame


class SessionChannel:
    """A long-lived multi-subscriber SSE channel for one WebUI session.

    Subscribers are ``queue.Queue`` instances owned by the SSE route
    handler — one per active EventSource (tab). ``emit`` broadcasts to every
    live subscriber. Events carrying a stable ``event_id`` also enter a small
    bounded replay history so EventSource reconnect can bridge a connection-
    generation gap. A fresh tab with no cursor never receives old history.

    Lifecycle:
      - Created on demand by ``get_or_create_session_channel`` when the first
        tab subscribes.
      - ``subscribe`` / ``unsubscribe`` are refcount-style: zero subscribers
        does NOT immediately collect the channel; the reaper waits a 60s
        grace so a quick navigation away/back doesn't churn the registry.
      - After a subscriber drops, the reaper always preserves the full grace
        period for EventSource reconnect and cursor replay. A never-subscribed
        empty channel is capped by SESSION_CHANNEL_IDLE_TTL_SECS.
    """

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue] = []
        # Only events with stable event_id values are replayable. This closes the
        # tiny gap between a bounded SSE generation reaching EOF and EventSource
        # opening its replacement without replaying old toasts on a fresh tab.
        # Each retained event carries a monotonic ``seq`` so a fresh/reconnecting
        # subscriber's cursor can point at a replay watermark WITHOUT occupying a
        # slot in this bounded deque — fresh-connection churn from other tabs must
        # never evict another subscriber's still-replayable events (#7105 gate).
        self._history: deque[tuple[str, dict, str, int]] = deque(
            maxlen=_SESSION_CHANNEL_REPLAY_LIMIT
        )
        # Monotonic counter over replayable events. A subscribe cursor encodes the
        # value observed at connect time; reconnect replays only events past it.
        self._event_seq: int = 0
        # Opaque prefix for the per-frame wire cursors this channel mints.
        self._cursor_token = uuid.uuid4().hex
        now = time.time()
        self.created_at = now
        self.last_event_at = now
        self.last_subscriber_drop_at: float | None = None
        # Explicit-close protocol (#7302). ``_closed`` latches once
        # ``close()`` has signalled every subscriber, so the registry entry is
        # collectible on the next reaper tick and a late ``subscribe()`` can be
        # told to reconnect immediately instead of hanging on keepalives.
        self._closed = False
        self.closed_at: float | None = None
        self.close_reason: str | None = None
        # Positive dead-subscriber signal: per-queue timestamp of the FIRST
        # consecutive ``queue.Full`` in the current stall run. Cleared the
        # moment that subscriber drains. A healthy tab drains on every event,
        # so it never accumulates a stall run — only a genuinely stuck/ghost
        # subscriber does.
        self._stalled_since: dict[queue.Queue, float] = {}
        # Writer-side liveness (re-gate finding 1): per-queue timestamp of the last
        # write/flush that COMPLETED for that subscriber, whatever it carried --
        # event frame or keepalive. This is the signal the queue can never give:
        # an idle session never fills a 64-slot queue, so a half-open socket (the
        # client vanished without a FIN reaching us) is invisible to the
        # ``queue.Full`` evidence and its channel would zombie indefinitely.
        self._last_write_ok_at: dict[queue.Queue, float] = {}

    def subscribe(
        self,
        maxsize: int = 16,
        after_event_id: str | None = None,
    ) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=maxsize)
        with self._lock:
            matched_cursor = False
            replay_count = 0
            # A closed channel (#7302) never replays: the late subscriber only
            # gets the close sentinel below, which must always fit its queue,
            # and the browser reconnects onto the replacement channel.
            if after_event_id and not self._closed:
                history = list(self._history)
                oldest_seq = history[0][3] if history else None
                # Every cursor a client can hold — the `initial` frame's
                # synthetic cursor or a delivered frame's own cursor — carries
                # an ``@<seq>`` watermark. Replay the retained frames recorded
                # strictly after it, but only when the watermark is provably
                # contiguous with retained history; a watermark older than the
                # oldest retained event means an intervening event was evicted,
                # so fail closed (fresh marker, replay nothing). A payload
                # ``event_id`` is deliberately NOT a cursor: the dual-name
                # completion emit records it on two frames, so matching it is
                # ambiguous (it would land on the newest alias and skip every
                # completion between the original and that alias).
                watermark = self._cursor_watermark(after_event_id)
                pending: list[tuple[str, dict, str, int]] = []
                if watermark is not None and (
                    oldest_seq is None or watermark >= oldest_seq - 1
                ):
                    matched_cursor = True
                    pending = [
                        item
                        for item in history
                        if item[3] > watermark and item[0]
                    ]
                if matched_cursor and pending and len(pending) <= maxsize:
                    for event, data, _event_id, seq in pending:
                        q.put_nowait(
                            _SessionChannelFrame(
                                event, dict(data), self._frame_cursor(seq)
                            )
                        )
                    replay_count = len(pending)
            if matched_cursor and replay_count > 0:
                # A synthetic reconnect WITH queued replay: keep advertising the
                # client's INCOMING watermark cursor, not the post-replay one.
                # The replay events are delivered AFTER this `initial` frame; if
                # the connection drops between the initial frame and replay
                # delivery, the next reconnect must still re-replay them. (Once a
                # replay frame is actually delivered, its own frame cursor
                # advances the client's Last-Event-ID past it, so resumption is
                # correct on either side of the drop.)
                initial_event_id = str(after_event_id)
            else:
                # A first connection, a fail-closed reconnect, or a synthetic
                # reconnect with nothing pending: issue a cursor encoding the
                # CURRENT replay watermark so an event emitted during the later
                # EOF/reconnect gap can still replay — without appending anything
                # to the bounded replay history. Unknown/evicted cursors fall
                # here too and never replay stale data (fail-closed). The cursor
                # is minted with THIS channel's token so a reaped-and-recreated
                # (or pre-restart) channel, whose ``seq`` space restarts at 0,
                # rejects it instead of misreading the watermark as its own.
                initial_event_id = self._frame_cursor(self._event_seq)
            q._session_channel_initial_event_id = initial_event_id
            q._session_channel_replay_count = replay_count
            self._subscribers.append(q)
            # NO seed here: a brand-new subscriber has not COMPLETED a write yet, and
            # absence of write evidence is not death evidence. The upstream contract
            # (tests/test_session_channel_option_x.py::test_session_channel_reaper_keeps_live_subscriber)
            # asserts an attached subscriber survives a far-future now, and the mark
            # starts at the first completed write (note_subscriber_write_ok) so that
            # "no completed write for a whole window" stays POSITIVE evidence of death.
            # Cancel any pending subscribers-empty grace timer.
            self.last_subscriber_drop_at = None
            already_closed = self._closed
        if already_closed:
            # Late-subscriber race (mirrors gateway_watcher.subscribe): the
            # channel was closed between the caller resolving it and appending
            # here, so it will never receive a broadcast. Enqueue the sentinel
            # ourselves so the SSE handler breaks out, calls unsubscribe(), and
            # the browser reconnects onto the replacement channel instead of
            # hanging open on keepalives forever.
            try:
                q.put_nowait(None)
            except Exception:
                logger.debug("Failed to send close sentinel to late subscriber")
        return q

    def _frame_cursor(self, seq: int) -> str:
        """Wire ``id:`` for the retained frame stamped with ``seq``."""
        return f"session-channel:{self._cursor_token}@{seq}"

    def _cursor_watermark(self, cursor: str | None) -> int | None:
        """``seq`` encoded in a cursor THIS channel minted, else ``None``.

        The ``<token>`` half of ``session-channel:<token>@<seq>`` identifies the
        channel incarnation. ``seq`` restarts at 0 on every new ``SessionChannel``
        (reaper collected the old one during a long tab absence, or the server
        restarted), so a cursor from another incarnation must not be read in
        this channel's sequence space: the contiguity check would pass and
        frames the client never saw would be skipped or partially replayed.
        Rejecting it makes the caller fail closed (fresh cursor, no replay).
        """
        if not isinstance(cursor, str):
            return None
        prefix = f"session-channel:{self._cursor_token}@"
        if not cursor.startswith(prefix):
            return None
        return _parse_channel_cursor_watermark(cursor)

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass
            self._stalled_since.pop(q, None)
            self._last_write_ok_at.pop(q, None)
            if not self._subscribers:
                self.last_subscriber_drop_at = time.time()

    def note_subscriber_write_ok(self, q: queue.Queue) -> None:
        """Record that a write/flush to this subscriber's socket COMPLETED.

        The SSE writer calls this after every successful write -- event frames and
        keepalives alike. It is the only positive proof of life for a subscriber
        that is idle: ``emit()`` cannot provide it (an idle session never fills the
        queue, so no ``queue.Full`` is ever recorded) and the client's own
        disappearance never reaches us (a half-open socket sends no FIN). A healthy
        idle subscriber proves itself once per keepalive interval, which is exactly
        what makes "no completed write for a whole window" positive evidence of
        death rather than of quiet.

        A write that FAILS is stronger, immediate evidence and needs no mark: the
        handler's error path unsubscribes in its ``finally``.

        Same clock as the reaper's ``now`` (``time.time()``), so the two are
        directly comparable.
        """
        with self._lock:
            if q in self._subscribers:
                self._last_write_ok_at[q] = time.time()
            else:
                # Already unsubscribed: never keep a mark for a detached queue.
                self._last_write_ok_at.pop(q, None)

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def emit(self, event: str, data: Any) -> int:
        """Broadcast (event, data) to all live subscribers. Returns delivered count.

        The broadcast and its stall bookkeeping are ONE ``self._lock`` transition
        (re-gate finding 4). ``put_nowait`` never blocks, so holding the lock
        across it cannot park the channel -- what it buys is that the reaper,
        which revalidates eligibility and claims the collection under this same
        lock, can only observe the pre-put state or the state where the record is
        already cleared by the put that revived the subscriber. Taking the lock
        again after the put left a window where a subscriber that had just
        drained, and was refilled by this very put, looked full again with a
        stale stall record, and the reaper evicted the completion it had just
        accepted to make room for the close sentinel.
        """
        delivered = 0
        now = time.time()
        with self._lock:
            event_id = (
                str(data.get("event_id") or "").strip()
                if isinstance(data, dict)
                else ""
            )
            cursor = ""
            if event_id:
                self._event_seq += 1
                self._history.append((event, dict(data), event_id, self._event_seq))
                cursor = self._frame_cursor(self._event_seq)
            frame = _SessionChannelFrame(event, data, cursor)
            self.last_event_at = time.time()
            # Deliver to live subscribers INSIDE the lock so history ordering and
            # subscriber-queue ordering are one atomic serialized operation.
            # Concurrent emits must never record A-before-B in history yet
            # deliver B-before-A: a drop after B would then resume replay past B
            # and permanently lose A. The same critical section keeps the stall
            # bookkeeping current for the reaper (see the docstring above).
            for q in list(self._subscribers):
                try:
                    q.put_nowait(frame)
                    delivered += 1
                    # Drained — any previous stall run is over. A live tab lands
                    # here on every event, which is exactly why the stall window
                    # below can never be reached by a healthy connection.
                    self._stalled_since.pop(q, None)
                except queue.Full:
                    # Slow tab: drop this event for that tab. If the payload
                    # carries an event_id, a reconnect can replay it from the
                    # bounded history; process_complete is also intrinsically
                    # idempotent (frontend dedupes by ``(session_id, event_id)``
                    # using a small ring-buffer in static/messages.js — see the
                    # bg_task_complete consumer-side dedupe introduced in PR #2971).
                    #
                    # Record the START of the stall run. If this queue
                    # keeps rejecting for the whole stall window it becomes positive
                    # evidence that the subscriber is dead rather than merely slow,
                    # which is the only signal allowed to evict a subscribed channel.
                    self._stalled_since.setdefault(q, now)
                    logger.debug("SessionChannel emit: subscriber buffer full, dropping")
                except Exception:
                    logger.debug("SessionChannel emit failed", exc_info=True)
        return delivered

    def close(self, reason: str = "") -> int:
        """Explicitly close the channel and unblock every subscriber.

        This is the ONLY supported way to end a channel that still has
        subscribers. Merely dropping the registry entry leaves the live
        ``_handle_session_sse_stream()`` loop holding local references to the
        channel and its queue: it keeps `q.get(timeout=...)`-ing and writing
        keepalives forever, and the tab is stranded on an orphaned channel that
        receives no further events.

        Contract:
          1. Latch ``_closed`` and detach all subscribers under ``self._lock``
             (lock order: ``SESSION_CHANNELS_LOCK`` -> ``self._lock``, the same
             order ``subscribe_to_session_channel`` documents).
          2. Put the ``None`` sentinel into EVERY detached queue. The handler
             already treats ``None`` as end-of-stream (``api/routes.py``), so it
             breaks the loop, runs ``unsubscribe()`` in its ``finally``, closes
             the response, and the browser's ``EventSource`` auto-reconnects.
          3. Idempotent: a second call signals nobody and returns 0.

        Signals are sent OUTSIDE ``self._lock`` -- unlike ``emit()``, which holds
        the lock across each subscriber's ``put_nowait`` so its stall record
        cannot go stale (re-gate finding 4) -- so a queue whose ``put_nowait``
        blocks on a slow consumer can never hold the channel lock. A saturated
        queue cannot accept the sentinel, so one stale entry is evicted first to
        guarantee the sentinel lands.

        Returns the number of subscribers that received the sentinel.
        """
        with self._lock:
            subs = self._latch_close_locked(reason)
            if subs is None:
                return 0

        return self._signal_close_sentinels(subs)

    def _latch_close_locked(self, reason: str):
        """Latch ``_closed`` and detach every subscriber; caller holds ``self._lock``.

        Returns the detached queues, or ``None`` when the channel was already
        closed (idempotent no-op). Detaching here rather than in :meth:`close` is
        what allows the reaper to revalidate eligibility, claim the close and
        detach subscribers as one transition -- see :meth:`collect_if_eligible`.
        """
        if self._closed:
            return None
        self._closed = True
        self.closed_at = time.time()
        self.close_reason = reason or "close"
        subs = list(self._subscribers)
        self._subscribers.clear()
        self._stalled_since.clear()
        return subs

    def _signal_close_sentinels(self, subs) -> int:
        """Hand the ``None`` end-of-stream sentinel to every detached queue."""
        signalled = 0
        for q in subs:
            try:
                q.put_nowait(None)
                signalled += 1
                continue
            except queue.Full:
                pass
            except Exception:
                logger.debug("SessionChannel close: sentinel failed", exc_info=True)
                continue
            # Buffer saturated: make room for the sentinel, otherwise the
            # handler would never see it and the connection would stay open.
            try:
                q.get_nowait()
            except Exception:
                pass
            try:
                q.put_nowait(None)
                signalled += 1
            except Exception:
                logger.debug("SessionChannel close: sentinel dropped (queue full)")
        logger.debug(
            "SessionChannel close(%s) for %s signalled %d subscriber(s)",
            self.close_reason, self.session_id, signalled,
        )
        return signalled

    def collect_if_eligible(self, now: float, reason: str = "reaper") -> bool:
        """Revalidate eligibility, claim the close and detach subscribers atomically.

        Called by ``_reaper_loop`` with ``SESSION_CHANNELS_LOCK`` held (lock order
        ``SESSION_CHANNELS_LOCK`` -> ``self._lock``, the order
        ``subscribe_to_session_channel`` documents). The reaper's registry entry is
        removed by the caller in the same ``SESSION_CHANNELS_LOCK`` transition.

        Deciding collectability in one lock acquisition and acting on it in
        another IS the race the review flagged: a stalled subscriber can drain and
        accept a completion in that gap -- which clears its stall evidence in
        ``emit()`` -- and the stale decision would still close the channel,
        evicting the just-delivered event to make room for the sentinel. Because
        the revalidation runs under the same ``self._lock`` that ``emit()`` uses to
        clear stall evidence, either the drain lands first (no longer eligible, so
        nothing is collected) or this claim lands first (subscribers detached, and
        the later drain is no longer evidence of liveness).

        Returns True when this call collected the channel.
        """
        with self._lock:
            if not self._reaper_should_collect_locked(now):
                return False
            subs = self._latch_close_locked(reason)
        # Sentinels go out with ``self._lock`` released (same shape as ``close``).
        self._signal_close_sentinels(subs or [])
        return True

    @property
    def closed(self) -> bool:
        """True once :meth:`close` has latched."""
        with self._lock:
            return self._closed

    @staticmethod
    def _queue_has_capacity(q: queue.Queue) -> bool:
        """True when ``q`` has a free slot, i.e. its consumer drained something.

        Only the consumer ever removes items, so a queue that is no longer full
        proves the subscriber dequeued at least one event after the ``queue.Full``
        that opened its stall run. ``maxsize <= 0`` is unbounded and can never be
        full, so it always counts as draining.
        """
        maxsize = int(getattr(q, "maxsize", 0) or 0)
        if maxsize <= 0:
            return True
        try:
            return q.qsize() < maxsize
        except Exception:
            return False

    def _dead_subscriber_signal(self, now: float) -> bool:
        """Positive evidence that EVERY attached subscriber is dead/stuck.

        Two independent signals, either one is enough per subscriber:

        1. Queue pressure: the subscriber's queue has rejected a broadcast
           (``queue.Full``) continuously for ``SESSION_CHANNEL_SUBSCRIBER_STALL_SECS``
           — it has not drained a single event in that whole window. A live tab
           drains on each event, so a healthy connection can never accumulate one.
        2. Writer staleness (re-gate finding 1): no write to that subscriber has
           COMPLETED for ``max(STALL_SECS, 3 x keepalive)``. Signal 1 is blind to a
           half-open socket on an idle session, because a 64-slot queue never fills
           up when nothing is emitted; the keepalive write is the only thing that
           proves such a subscriber is still there.

        Returns False when there is no subscriber or when any one of them is still
        alive (a single live subscriber protects the channel, per the Option X
        contract).
        """
        with self._lock:
            return self._dead_subscriber_signal_locked(now)

    def _dead_subscriber_signal_locked(self, now: float) -> bool:
        """``_dead_subscriber_signal`` body; the caller holds ``self._lock``."""
        from api import config as _cfg

        sub_count = len(self._subscribers)
        # A dequeue is progress (review #7302, finding 1). ``_handle_session_sse_stream``
        # drains with ``q.get()``, which cannot clear the run that ``emit()`` opened on
        # ``queue.Full``: a subscriber that drained its whole backlog after a burst and
        # then received no further event -- a quiet session, the normal case -- kept the
        # run and was reaped as dead. Free space in the queue is the proof the emit path
        # cannot see, so sample it here, under the same ``self._lock`` the emit path
        # records the run with.
        for q in self._subscribers:
            if q in self._stalled_since and self._queue_has_capacity(q):
                self._stalled_since.pop(q, None)
        window = float(getattr(_cfg, "SESSION_CHANNEL_SUBSCRIBER_STALL_SECS", 300))
        # Writer staleness window: max(stall window, 3 keepalive ticks). The
        # multiplier buys tolerance for a couple of missed keepalive ticks
        # (scheduler jitter, one slow flush), which is why 3 and not 1: a live but
        # quiet subscriber must never be called dead. With the current 5 s
        # keepalive the stall window dominates (300 s), so this only tightens if
        # the keepalive interval is ever raised past 100 s.
        stale_after = max(window, 3.0 * SESSION_CHANNEL_KEEPALIVE_SECS)
        dead = 0
        for q in self._subscribers:
            queue_stalled = (
                q in self._stalled_since
                and (now - self._stalled_since[q]) >= window
            )
            last_ok = self._last_write_ok_at.get(q)
            # Absent write evidence is NOT death evidence. A subscriber that has not
            # recorded a successful write is the normal state of a quiet session whose
            # handler has not flushed yet, and the upstream contract
            # (tests/test_session_channel_option_x.py::test_session_channel_reaper_keeps_live_subscriber)
            # requires a channel with an attached subscriber to survive a far-future now.
            # Death still needs POSITIVE proof: a stalled queue (queue_stalled above) or
            # a write that succeeded and then aged past the window.
            write_stale = last_ok is not None and (now - last_ok) >= stale_after
            if queue_stalled or write_stale:
                dead += 1
        if sub_count == 0 or dead != sub_count:
            return False
        return True

    def reaper_should_collect(self, now: float) -> bool:
        """True when the reaper should remove this channel.

        Two collection conditions (per Option X spec):
          1. Subscribers empty AND last_subscriber_drop_at is older than
             SESSION_CHANNEL_SUBSCRIBER_GRACE_SECS (normal teardown).
          2. A never-subscribed empty channel is older than
             SESSION_CHANNEL_IDLE_TTL_SECS (zombie cap). Once a subscriber has
             dropped, condition 1 alone applies, so a bounded SSE generation
             expiring on an aged channel still gets the full reconnect grace
             (#7105).
          3. ``close()`` was called on a channel that still had subscribers
             (explicit-close protocol — collectible on the next tick).
          4. POSITIVE dead-subscriber evidence: every attached subscriber has
             been stalled past SESSION_CHANNEL_SUBSCRIBER_STALL_SECS. This is
             the only path that may collect a channel with ``sub_count > 0``
             without an explicit ``close()`` — age alone never does.

        The live-subscriber invariant is deliberately unchanged: an attached,
        draining subscriber keeps the channel alive regardless of age. Age is
        not evidence of death; a saturated queue that never drains is.
        """
        with self._lock:
            return self._reaper_should_collect_locked(now)

    def _reaper_should_collect_locked(self, now: float) -> bool:
        """``reaper_should_collect`` body; the caller holds ``self._lock``.

        Split out so :meth:`collect_if_eligible` can revalidate eligibility and
        claim the close as ONE transition, which is what removes the window the
        review flagged.
        """
        from api import config as _cfg

        sub_count = len(self._subscribers)
        drop_at = self.last_subscriber_drop_at
        created_at = self.created_at
        closed = self._closed

        if closed:
            # Explicitly closed with subscribers still attached: the reaper has
            # already signalled them, so the entry is now collectible.
            return True
        if sub_count > 0:
            # Live (or at least draining) subscriber — NOT collectible by age.
            # Only a positive dead-subscriber signal may evict it, and the
            # caller must close() first so the handler actually unblocks.
            return self._dead_subscriber_signal_locked(now)
        # No subscribers — check grace period.
        grace = float(getattr(_cfg, "SESSION_CHANNEL_SUBSCRIBER_GRACE_SECS", 60))
        if drop_at is not None:
            # A bounded SSE generation may expire after the channel itself is
            # older than the idle TTL. Preserve the complete reconnect grace;
            # otherwise the reaper can delete its replay history during the
            # browser's normal ~3s EventSource gap (#7105).
            return (now - drop_at) >= grace
        # Hard cap for a channel that was created but never acquired a viewer.
        ttl = float(getattr(_cfg, "SESSION_CHANNEL_IDLE_TTL_SECS", 14400))
        if (now - created_at) >= ttl:
            return True
        return False


def get_or_create_session_channel(session_id: str) -> SessionChannel:
    """Return the channel for ``session_id``, creating it on first access."""
    with SESSION_CHANNELS_LOCK:
        ch = SESSION_CHANNELS.get(session_id)
        if ch is None:
            ch = SessionChannel(session_id)
            SESSION_CHANNELS[session_id] = ch
        return ch


def get_session_channel(session_id: str) -> Optional[SessionChannel]:
    """Return an existing channel or None — does NOT auto-create."""
    with SESSION_CHANNELS_LOCK:
        return SESSION_CHANNELS.get(session_id)


def subscribe_to_session_channel(
    session_id: str,
    maxsize: int = 16,
    after_event_id: str | None = None,
) -> tuple["SessionChannel", "queue.Queue"]:
    """Atomically get-or-create the channel for ``session_id`` AND register a
    subscriber on it, both under ``SESSION_CHANNELS_LOCK``.

    Closes a TOCTOU race flagged on PR #2971: callers that did
    ``ch = get_or_create_session_channel(sid); q = ch.subscribe()`` released
    ``SESSION_CHANNELS_LOCK`` between the two steps. The reaper acquires that
    same lock and evaluates+collects channels entirely within it
    (``_reaper_loop``), so a previously-idle channel with 0 subscribers past
    the grace/TTL window could be collected in the gap — leaving the SSE
    handler subscribed to a channel no longer in ``SESSION_CHANNELS``. Future
    ``bg_task_complete`` emits resolve the session via ``get_session_channel``
    and reach a different (or absent) channel, so the orphaned subscriber's
    queue never fills: keepalives keep flowing, ``onerror`` never fires, no
    auto-reconnect, and only a manual refresh recovers.

    Holding ``SESSION_CHANNELS_LOCK`` across both the get-or-create and the
    ``subscribe`` makes the two steps indivisible w.r.t. the reaper: the reaper
    cannot run its critical section concurrently, and the next time it does the
    channel already has ``sub_count >= 1`` so ``reaper_should_collect`` refuses
    to collect it.

    Lock order is ``SESSION_CHANNELS_LOCK`` → ``SessionChannel._lock`` (taken
    inside ``subscribe``), identical to the order the reaper uses
    (``SESSION_CHANNELS_LOCK`` → ``reaper_should_collect`` → ``_lock``), so no
    new lock-ordering hazard is introduced. ``emit`` only takes ``_lock``.

    Returns ``(channel, queue)``. The caller still owns the subscriber slot and
    MUST ``channel.unsubscribe(queue)`` on every exit path.
    """
    with SESSION_CHANNELS_LOCK:
        ch = SESSION_CHANNELS.get(session_id)
        if ch is None:
            ch = SessionChannel(session_id)
            SESSION_CHANNELS[session_id] = ch
        return ch, ch.subscribe(
            maxsize=maxsize,
            after_event_id=after_event_id,
        )


# Bounded window a cancelling worker may stay lifecycle-busy before an entry
# with no live SSE channel is treated as an orphan. Matches the unwind ceiling
# used by the chat-start successor guard in ``api.routes``.
_ACTIVE_RUN_CANCEL_UNWIND_SECONDS = 180.0


def _active_run_ids_for_session(
    session_id: str,
    *,
    attachable_only: bool,
) -> list[str]:
    """Return this session's run stream ids under the requested semantics.

    ``attachable_only`` selects browser-recovery semantics and drops every
    ``phase="cancelling"`` row: cancellation is already terminal for the client
    even while the worker unwinds. Busy checks pass ``False`` so a freshly
    cancelled run still blocks a successor for its bounded unwind window.

    A cancelling row past that window with no live ``STREAMS`` channel is an
    orphan: it is dropped from ``ACTIVE_RUNS`` and its stream-owner entry is
    released, so a wedged worker cannot suppress background wakeups forever.
    """
    from api import config as _cfg

    sid = str(session_id or "").strip()
    if not sid:
        return []
    try:
        with _cfg.STREAMS_LOCK:
            live_stream_ids = set((_cfg.STREAMS or {}).keys())
        now = time.time()
        matches: list[str] = []
        stale_keys: list[str] = []
        with _cfg.ACTIVE_RUNS_LOCK:
            for run_key, meta in list((_cfg.ACTIVE_RUNS or {}).items()):
                if not isinstance(meta, dict) or meta.get("session_id") != sid:
                    continue
                stream_id = str(meta.get("stream_id") or run_key or "").strip()
                if not stream_id:
                    continue
                cancelling = not _cfg.active_run_is_attachable(meta)
                stale_cancel = (
                    cancelling
                    and _cfg.active_run_cancel_is_stale(
                        meta,
                        grace_seconds=_ACTIVE_RUN_CANCEL_UNWIND_SECONDS,
                        now=now,
                    )
                    and run_key not in live_stream_ids
                    and stream_id not in live_stream_ids
                )
                if stale_cancel:
                    stale_keys.append(run_key)
                    continue
                if attachable_only and cancelling:
                    continue
                matches.append(stream_id)
            for run_key in stale_keys:
                (_cfg.ACTIVE_RUNS or {}).pop(run_key, None)
        for run_key in stale_keys:
            _cfg.unregister_stream_owner(run_key)
        return matches
    except Exception:
        logger.debug(
            "ACTIVE_RUNS lookup failed for %s",
            sid,
            exc_info=True,
        )
        return []


def active_stream_id_for_session(session_id: str) -> Optional[str]:
    """Return the stream_id of the live run for *session_id*, or None.

    Used by the per-session SSE handler's on-subscribe recovery: the
    ``server_turn_started`` fan-out in ``routes.start_session_turn`` is a
    fire-and-forget broadcast with NO replay buffer (SessionChannel.emit
    drops to whoever is subscribed *at that instant*). A tab whose
    ``/api/session/stream`` EventSource is momentarily absent at the emit
    instant — a transient SSE drop, a reverse-proxy idle-timeout, or browser
    connection-pool starvation — misses the frame permanently and the
    server-initiated wakeup turn never renders live (the user must hard-
    refresh). The server-side wakeup itself still ran and persisted; only the
    live-view was lost. The handler replays a synthetic ``server_turn_started``
    to a freshly-subscribed tab using this lookup so the open tab self-heals.

    Keys on ACTIVE_RUNS (worker-lifecycle registry) — the same source
    ``_session_has_active_turn`` / ``_emit_to_session_streams`` already trust
    to map a stream back to its owning session — but returns only rows that
    are still ATTACHABLE. A ``phase="cancelling"`` row stays lifecycle-busy
    while its worker unwinds, yet the client already reached a terminal state
    for that run, so replaying ``server_turn_started`` for it makes the tab
    attach, receive the terminal event, resubscribe, and loop forever.
    """
    matches = _active_run_ids_for_session(session_id, attachable_only=True)
    return matches[0] if matches else None


# Bounded per-file-version memo for persisted_message_count_for_session().
_PERSISTED_COUNT_MEMO: "OrderedDict[tuple, Optional[int]]" = OrderedDict()
_PERSISTED_COUNT_MEMO_LOCK = threading.Lock()
_PERSISTED_COUNT_MEMO_MAX = 512
_PERSISTED_COUNT_MEMO_MIN_AGE_S = 2.0


def persisted_message_count_for_session(session_id: str) -> Optional[int]:
    """Cheap, metadata-only persisted ``message_count`` for *session_id*, or None.

    Companion to ``active_stream_id_for_session`` for the per-session SSE
    on-subscribe self-heal. ``active_stream_id_for_session`` recovers a turn
    that is live RIGHT NOW (replay ``server_turn_started``). But a
    SERVER-initiated turn (self-wake / cron / restart hook) can start AND
    finish entirely inside an SSE gap: the fire-and-forget
    ``server_turn_started`` reached no subscriber AND the run already cleared
    from ``ACTIVE_RUNS`` by the time the tab reconnects, so the replay finds
    nothing (returns None) and the tab's transcript stays stale until a hard
    refresh — the reported visible-tab defect. To detect that case the handler
    compares the freshly-(re)subscribed tab's last-known count against this
    persisted count; a server that is AHEAD means a turn landed during the gap.

    Reads the CURRENT on-disk sidecar instead of the generic ``get_session``
    resolver.  The generic resolver may return a cached metadata stub whose
    count predates a gateway-backed sidecar rewrite; comparing that stale count
    with the fresh ``/api/session`` response creates an endless
    ``session-updated`` reconnect/reload loop (#7672).

    The read is bounded and count-only (``_prefix_message_count``: a 64 KiB
    first stage, 1 MiB hard cap, never a full transcript parse).  This runs on
    every per-session SSE (re)connect, so it must not fall back to
    ``Session.load()`` the way ``Session.load_metadata_only()`` does for an
    oversized metadata prefix: on a ~30 MiB sidecar that fallback costs ~0.9 s
    per subscribe, multiplied by every reconnecting tab.

    The count is trusted only when the writer marker (``_mc_v``) vouches that
    the same atomic write produced both the count and the messages array; an
    unvouched count can be stale against its rows, which is exactly the shape
    that drives the reload loop.  The persisted count is written by
    ``Session.save`` as ``meta['message_count'] = len(messages)`` -- the SAME
    basis the frontend's ``S.session.message_count`` is built from.

    Returns None whenever the count cannot be cheaply established (missing,
    legacy/unmarked, corrupt or oversized metadata); the caller treats None as
    "cannot tell, do nothing", never as a trigger.
    """
    try:
        import api.models as _models

        if not _models.is_safe_session_id(session_id):
            return None
        path = _models.SESSION_DIR / f"{session_id}.json"
        try:
            st = os.stat(path)
        except OSError:
            return None
        # Memoize per file version so a legacy sidecar whose metadata overflows
        # the 64 KiB first stage does not pay the bounded 1 MiB scan on every
        # reconnect (#7673 gate). Sidecar writers publish through tmp +
        # os.replace, so (path, inode, size, mtime_ns) changes on every write in
        # practice. The one theoretical collision -- several same-size rewrites
        # inside one mtime tick -- could serve a stale-HIGH count and re-emit
        # session-updated on each reconnect until the next write (the #7672
        # shape), so a version younger than _PERSISTED_COUNT_MEMO_MIN_AGE_S is
        # never memoized: the mtime must be settled before its count is cached.
        key = (str(path), st.st_ino, st.st_size, st.st_mtime_ns)
        with _PERSISTED_COUNT_MEMO_LOCK:
            if key in _PERSISTED_COUNT_MEMO:
                _PERSISTED_COUNT_MEMO.move_to_end(key)
                return _PERSISTED_COUNT_MEMO[key]
        count = _models._prefix_message_count(path)
        if time.time() - st.st_mtime >= _PERSISTED_COUNT_MEMO_MIN_AGE_S:
            with _PERSISTED_COUNT_MEMO_LOCK:
                _PERSISTED_COUNT_MEMO[key] = count
                _PERSISTED_COUNT_MEMO.move_to_end(key)
                while len(_PERSISTED_COUNT_MEMO) > _PERSISTED_COUNT_MEMO_MAX:
                    _PERSISTED_COUNT_MEMO.popitem(last=False)
        return count
    except Exception:
        logger.debug(
            "persisted_message_count_for_session lookup failed for %s",
            session_id,
            exc_info=True,
        )
        return None


def should_emit_session_updated(
    subscriber_known_count: Optional[int],
    persisted_count: Optional[int],
) -> bool:
    """Gate for the per-session SSE "finished during the gap" self-heal emit.

    Single source of truth shared by the SSE handler and its tests so the two
    cannot drift (the handler MUST call this, not inline the comparison).
    Emit a ``session-updated`` frame ONLY when:
      * the (re)subscribing tab reported a last-known count (``?known_count``),
        AND
      * the persisted server-side count is known, AND
      * the server is STRICTLY ahead (a turn landed during the gap).
    A missing known count (tab didn't report), an unknown persisted count
    (legacy sidecar), or an equal/behind count all return False — never a
    spurious reload.
    """
    if subscriber_known_count is None:
        return False
    if persisted_count is None:
        return False
    return persisted_count > subscriber_known_count


def _reaper_loop() -> None:
    logger.info("SessionChannel reaper thread started")
    while not _REAPER_STOP.is_set():
        try:
            now = time.time()
            collected: list[str] = []
            with SESSION_CHANNELS_LOCK:
                for sid, ch in list(SESSION_CHANNELS.items()):
                    # One atomic transition per channel: revalidate eligibility,
                    # claim the close and detach subscribers under ch._lock, then
                    # drop the registry entry -- all inside this same
                    # SESSION_CHANNELS_LOCK acquisition (explicit-close protocol,
                    # #7302). Lock order: SESSION_CHANNELS_LOCK -> ch._lock, the
                    # order subscribe_to_session_channel documents. Deciding
                    # outside the lock and closing after it is what let a
                    # subscriber's drain in that gap be overwritten by the
                    # sentinel. collect_if_eligible() signals every still-attached
                    # subscriber BEFORE the registry entry is dropped, otherwise
                    # the live SSE handler keeps looping on keepalives forever and
                    # the tab is stranded on an orphan channel.
                    try:
                        collect = ch.collect_if_eligible(now, "reaper")
                    except Exception:
                        logger.debug(
                            "SessionChannel reaper collect failed for %s",
                            sid, exc_info=True,
                        )
                        collect = False
                    if collect:
                        SESSION_CHANNELS.pop(sid, None)
                        collected.append(sid)
            if collected:
                # Prune the per-session coalesce timestamp map for any collected
                # session so _LAST_EMIT_TS does not grow one permanent entry per
                # session that ever fired a bg task (greptile flag). The pending
                # payload/timer maps self-clean when their timers fire, but
                # _LAST_EMIT_TS is only ever written, never deleted — sweep it
                # here alongside the channel it belongs to. A session that fires
                # again after collection simply re-seeds its entry (first emit in
                # the new window fires immediately, which is correct).
                with _EMIT_COALESCE_LOCK:
                    for sid in collected:
                        _LAST_EMIT_TS.pop(sid, None)
                logger.debug("SessionChannel reaper collected: %s", collected)

            # Orphan streams (re-gate, greptile finding 2): a STREAMS entry whose
            # worker died before running its teardown is never reclaimed by
            # anything -- this loop only ever looked at SESSION_CHANNELS -- so it
            # holds its stream-owned rows and keeps the session reporting busy
            # (see _session_has_active_turn) for the life of the process. Reclaim
            # it with the SAME orphan definition chat/start's guard uses, so there
            # is one notion of "orphan" in the codebase.
            #
            # Lock order: snapshot ACTIVE_RUNS under ACTIVE_RUNS_LOCK BEFORE taking
            # STREAMS_LOCK, so this sweep never takes them in the reverse order.
            # ``STREAMS_LOCK`` -> ``ACTIVE_RUNS_LOCK`` is the documented one
            # (docs/architecture/session-channel-lifecycle.md); the two locks are
            # not "independent" any more. is_orphaned_stream() then
            # re-validates, including the launch-phase claim -- without that check
            # this sweep would reap a stream that is still launching and
            # reintroduce finding 5 through the back door.
            try:
                from api import config as _cfg

                with _cfg.ACTIVE_RUNS_LOCK:
                    _active_runs_snapshot = dict(_cfg.ACTIVE_RUNS or {})
                with _cfg.STREAMS_LOCK:
                    _claimed = set((_cfg.PRE_ADMISSION_CLAIMS or {}).keys())
                    _stream_candidates = [
                        _sid
                        for _sid in list((_cfg.STREAMS or {}).keys())
                        if _sid not in _active_runs_snapshot and _sid not in _claimed
                    ]
            except Exception:
                _stream_candidates = []
                logger.debug("orphan-stream sweep snapshot failed", exc_info=True)
            for _orphan_sid in _stream_candidates:
                try:
                    # Decide AND release on ONE STREAMS_LOCK edge (re-gate finding A):
                    # deciding here and releasing in a separate acquisition let a
                    # worker publish its ACTIVE_RUNS row (or its launch claim) in the
                    # gap, and the release then dropped a stream that was live. The
                    # candidate list above is only a prefiltro.
                    if not _cfg.release_orphaned_stream_if_still_orphaned(_orphan_sid):
                        continue
                    # Gateway-owned rows live in api/gateway_chat.py and must be
                    # released outside STREAMS_LOCK, exactly as the guard does.
                    from api.gateway_chat import release_gateway_stream_state

                    release_gateway_stream_state(_orphan_sid)
                    logger.info(
                        "reaper reclaimed orphaned stream %s (no worker, no "
                        "launch claim, no pending turn)",
                        _orphan_sid,
                    )
                except Exception:
                    logger.debug(
                        "reaper failed to reclaim orphaned stream %s",
                        _orphan_sid,
                        exc_info=True,
                    )
            # Sweep the per-session completion-dedup map by DELIVERY lifecycle,
            # not channel collection. ``BG_TASK_COMPLETE_EVENTS_SEEN`` gains a
            # ``session_id -> set[process_id]`` entry the first time a bg task
            # completes for a session — in ``_process_one``, whether or not any
            # tab/SSE channel ever existed — and is otherwise never deleted, so it
            # grows unbounded. Coupling the prune to channel collection (an
            # earlier version of this fix) missed the dominant case: a headless
            # completion (task fires, tab closed or never opened) has no channel
            # to collect. Instead, once a completion has been drained (its
            # ``session_id`` removed from ``PENDING_BG_TASK_COMPLETIONS``), the
            # short ``_move_to_finished`` dedup window is closed and the entry is
            # pure leak — so sweep every delivered (not-pending) session here,
            # every tick. The registry's own per-``process_id``
            # ``_completion_consumed`` gate remains the primary idempotency
            # backstop, so sweeping a delivered session's set can never resurrect
            # an already-delivered completion (even in the tiny window between
            # this module's ``SEEN.add`` and ``PENDING.add`` in ``_process_one``).
            from api import config as _cfg

            with _cfg.BG_TASK_COMPLETE_EVENTS_SEEN_LOCK:
                for sid in [
                    s
                    for s in _cfg.BG_TASK_COMPLETE_EVENTS_SEEN
                    if s not in _cfg.PENDING_BG_TASK_COMPLETIONS
                ]:
                    _cfg.BG_TASK_COMPLETE_EVENTS_SEEN.pop(sid, None)
            # Run-journal archival retention (#7613): archive runs past the age /
            # count / size caps so an unbounded journal cannot grow forever. The
            # sweep is hourly and gated inside `maybe_sweep_run_journal` (this
            # tick fires far more often); it never runs on a request path, and
            # its first pass is delayed past boot. Errors are swallowed there so
            # a retention failure can never take the reaper down with it.
            from api.run_journal import maybe_sweep_run_journal

            maybe_sweep_run_journal()
        except Exception:
            logger.warning("SessionChannel reaper iteration failed", exc_info=True)
        # Wait but wake up promptly on stop.
        if _REAPER_STOP.wait(_REAPER_INTERVAL_SECS):
            break


def start_session_channel_reaper() -> bool:
    """Start the SessionChannel reaper thread. Idempotent; returns True on first start."""
    global _REAPER_THREAD
    with _THREAD_LIFECYCLE_LOCK:
        if _REAPER_THREAD is not None and _REAPER_THREAD.is_alive():
            return False
        _REAPER_STOP.clear()
        _REAPER_THREAD = threading.Thread(
            target=_reaper_loop,
            name="hermes-webui-session-channel-reaper",
            daemon=True,
        )
        _REAPER_THREAD.start()
        return True


def stop_session_channel_reaper(timeout: float = 2.0) -> None:
    _REAPER_STOP.set()
    th = _REAPER_THREAD
    if th is not None and th.is_alive():
        th.join(timeout=timeout)


def _truncate(text: str, limit: int) -> str:
    if text is None:
        return ""
    s = str(text)
    if len(s) <= limit:
        return s
    return s[:limit] + "\n…(truncated)"


def format_wakeup_prompt(evt: object) -> str | None:
    """Build the synthetic [IMPORTANT: …] message the agent will see.

    Mirrors ``cli._format_process_notification`` so wakeup payloads look the
    same in CLI and WebUI sessions.
    """
    if not isinstance(evt, dict) or not evt:
        return None

    evt_type = evt.get("type", "completion")
    sid = str(evt.get("session_id") or "").strip()
    cmd = str(evt.get("command") or "").strip()
    # The current server-side wakeup drain drops global watch-overflow events
    # before this formatter because they intentionally carry no session_key.
    # Keep this branch defensive so any future routable overflow summary is not
    # mis-rendered as a fake process completion.
    if evt_type in {"watch_overflow_tripped", "watch_overflow_released"}:
        msg = str(evt.get("message") or "").strip()
        return f"[IMPORTANT: {msg}]" if msg else None
    if evt_type == "watch_disabled":
        msg = str(evt.get("message") or "").strip()
        return f"[IMPORTANT: {msg}]" if msg else None
    if evt_type == "watch_match":
        pat = evt.get("pattern", "?")
        out = _truncate(evt.get("output", ""), 4000)
        sup = evt.get("suppressed", 0)
        body = (
            f"[IMPORTANT: Background process {sid} matched watch pattern \"{pat}\".\n"
            f"Command: {cmd}\n"
            f"Matched output:\n{out}"
        )
        if sup:
            body += f"\n({sup} earlier matches were suppressed by rate limit)"
        return body + "]"
    if evt_type == "async_delegation":
        # A background ``delegate_task`` completion. The agent-side formatter
        # renders these; delegate to it so the subagent result re-enters the
        # parent conversation instead of being silently dropped (#4912).
        try:
            from tools.process_registry import (
                format_process_notification as _agent_fmt,
            )
            result = _agent_fmt(evt)
            if result:
                return result
        except Exception:
            logger.debug(
                "agent-side format_process_notification fallback failed for "
                "evt_type=%s",
                evt_type,
                exc_info=True,
            )
        return None
    if evt_type != "completion":
        return None

    if not (sid or cmd or "exit_code" in evt or evt.get("output")):
        return None

    # Default: completion event
    exit_code = evt.get("exit_code", "?")
    out = _truncate(evt.get("output", ""), 4000)
    return (
        f"[IMPORTANT: Background process {sid} completed (exit_code={exit_code}).\n"
        f"Command: {cmd}\n"
        f"Output:\n{out}]"
    )


def _build_payload(evt: dict, session_id: str) -> dict:
    """Build the SSE data payload.

    Shape per maintainer decision on PR #2242 (R2 §Q1):
        ``{session_id, task_id, completed_at, summary?, event_id}``
    Minimal by design — consumers re-fetch task detail by ``task_id`` if
    they need ``command`` / ``exit_code`` / ``stdout_preview`` etc.

    - ``task_id``: the background process id (registry uuid). Stable across
      the process's lifetime; was previously surfaced as ``process_id``.
    - ``completed_at``: float wall-clock seconds; was ``emitted_at``.
    - ``summary``: optional one-liner derived from the completion event when
      available (e.g. ``[IMPORTANT: …]`` synthetic body's first line); omitted
      otherwise to honour "keep the payload minimal".
    - ``event_id``: server-generated uuid hex — per-emit, so a re-emit for the
      same ``task_id`` (shouldn't happen today, but the spec is forward-looking)
      still produces a distinct id. The cross-A/B dedupe stays keyed on
      ``task_id`` (it prevents double-emit at the source, which is the right
      layer); the WebUI consumer-side ring buffer (PR (b)) keys on
      ``(session_id, event_id)`` to dedupe across reconnects.
    """
    # ProcessRegistry completion events use the field name ``session_id`` for
    # the process id. Async delegation completions carry ``delegation_id``
    # instead; expose either stable delivery id as payload ``task_id``.
    process_id = completion_delivery_id(evt)
    payload: dict[str, Any] = {
        "session_id": str(session_id),
        "task_id": process_id,
        "completed_at": time.time(),
        "event_id": uuid.uuid4().hex,
    }
    # Source provenance is explicit: the browser can quiet child report-backs
    # without muting ordinary process completion notifications.
    if evt.get("type") == "async_delegation":
        payload["kind"] = "async_delegation"
    # Best-effort optional summary: the first non-empty line of the synthetic
    # wakeup body, trimmed. Omitted entirely when nothing useful is available.
    try:
        wakeup_body = format_wakeup_prompt(evt)
        if wakeup_body:
            # Strip leading "[IMPORTANT: " marker noise — take the first
            # informative line, cap length.
            first_line = next(
                (
                    ln.strip().lstrip("[").rstrip("]").strip()
                    for ln in wakeup_body.splitlines()
                    if ln.strip()
                ),
                "",
            )
            if first_line:
                payload["summary"] = _truncate(first_line, 200)
    except Exception:
        # Summary is optional; never let its derivation block the emit.
        logger.debug("summary derivation failed", exc_info=True)
    return payload


def _emit_to_session_streams(session_id: str, event: str, data: dict) -> int:
    """Push (event, data) to every active SSE channel for *session_id*.

    Streams in WebUI are keyed by ``stream_id`` (not session_id) — a single
    session can have at most one active stream at a time, but cancel/reconnect
    flows can briefly hold two. We push to every channel whose tracked
    ``session_id`` matches; the channel implementation broadcasts to all live
    subscribers and buffers when offline.
    """
    from api import config as _cfg

    emitted = 0
    # Snapshot ACTIVE_RUNS under its lock before STREAMS_LOCK so owner_sid
    # lookups are consistent without nesting the two independent locks.
    if hasattr(_cfg, "ACTIVE_RUNS") and hasattr(_cfg, "ACTIVE_RUNS_LOCK"):
        with _cfg.ACTIVE_RUNS_LOCK:
            active_runs_snapshot: dict = dict(_cfg.ACTIVE_RUNS)
    elif hasattr(_cfg, "ACTIVE_RUNS"):
        active_runs_snapshot = dict(_cfg.ACTIVE_RUNS)
    else:
        active_runs_snapshot = {}
    with _cfg.STREAMS_LOCK:
        items = list(_cfg.STREAMS.items())
    for stream_id, channel in items:
        meta = active_runs_snapshot.get(stream_id)
        owner_sid = (meta or {}).get("session_id") if isinstance(meta, dict) else None
        # Copilot review #3: skip non-matching and owner-unknown STREAMS
        # channels. Cross-turn delivery is handled by SESSION_CHANNELS below.
        if owner_sid != session_id:
            continue
        try:
            channel.put_nowait((event, data))
            emitted += 1
        except Exception:
            logger.debug("process_complete emit failed for stream %s", stream_id, exc_info=True)
    # Option X: also emit to the persistent per-session SSE channel. This is
    # the path that survives between turns (when STREAMS is torn down). We
    # keep the STREAMS emit above as defense-in-depth — if a turn IS active
    # the frontend dedupes by process_id, so a double-delivery is harmless.
    ch = get_session_channel(session_id)
    if ch is not None:
        try:
            delivered = ch.emit(event, data)
            emitted += delivered
        except Exception:
            logger.debug("SessionChannel emit failed for session %s", session_id, exc_info=True)
    return emitted


def _emit_bg_task_complete_events_now(session_id: str, payload: dict) -> int:
    """Emit the canonical bg_task_complete event and temporary legacy alias."""
    # T1 emit rename: the canonical event name is now ``bg_task_complete``
    # (per maintainer decision on PR #2242). Until PR (b) lands the new
    # consumer-side listener, we ALSO emit the legacy ``process_complete``
    # name so any in-flight WebUI build (subscribed to the old listener)
    # still receives the wakeup. PR (b) will:
    #   1. Add `bg_task_complete` listeners on the WebUI side.
    #   2. Remove this dual-emit shim (drop the legacy alias).
    # Both emits carry the SAME trimmed payload + the SAME event_id, so a
    # consumer that ever sees both can dedupe by ``event_id``.
    #
    # Greptile P2: hand each emit its OWN shallow copy of the payload. The
    # same dict object would otherwise be referenced by every subscriber queue
    # across STREAMS and SESSION_CHANNELS for BOTH event names; a downstream
    # consumer that mutates it in place would silently corrupt all other
    # concurrent consumers' views. Shallow copies are sufficient — the payload
    # is a flat trimmed dict of scalars.
    return (
        _emit_to_session_streams(session_id, "bg_task_complete", dict(payload))
        + _emit_to_session_streams(session_id, "process_complete", dict(payload))
    )


def _flush_coalesced_bg_task_complete(session_id: str) -> None:
    """Timer callback: flush the latest pending payload for one session."""
    payload: dict | None = None
    with _EMIT_COALESCE_LOCK:
        payload = _PENDING_EMIT_PAYLOADS.pop(session_id, None)
        _PENDING_EMIT_TIMERS.pop(session_id, None)
        if payload is not None:
            _LAST_EMIT_TS[session_id] = time.time()
    if payload is None:
        return
    try:
        _emit_bg_task_complete_events_now(session_id, payload)
    except Exception:
        logger.debug(
            "coalesced bg_task_complete flush failed for session %s",
            session_id,
            exc_info=True,
        )


def _emit_bg_task_complete_events_coalesced(session_id: str, payload: dict) -> int:
    """Per-session 1s coalesce gate around the bg_task_complete dual emit.

    The first payload for a session emits immediately. If another payload for
    that session arrives within ``_EMIT_COALESCE_WINDOW_SECS`` of the last emit,
    replace the pending payload and reset the quiet timer. The deferred flush
    therefore uses the latest payload from a burst.
    """
    if not session_id:
        return 0
    should_emit_now = False
    now = time.time()
    with _EMIT_COALESCE_LOCK:
        last = _LAST_EMIT_TS.get(session_id)
        has_pending = session_id in _PENDING_EMIT_TIMERS
        if last is None or (now - last) >= _EMIT_COALESCE_WINDOW_SECS:
            _LAST_EMIT_TS[session_id] = now
            should_emit_now = True
            if has_pending:
                _PENDING_EMIT_PAYLOADS.pop(session_id, None)
                old_timer = _PENDING_EMIT_TIMERS.pop(session_id, None)
                if old_timer is not None:
                    try:
                        old_timer.cancel()
                    except Exception:
                        logger.debug(
                            "coalesced bg_task_complete timer cancel failed for session %s",
                            session_id,
                            exc_info=True,
                        )
        else:
            _PENDING_EMIT_PAYLOADS[session_id] = payload

        if not should_emit_now:
            old_timer = _PENDING_EMIT_TIMERS.get(session_id)
            if old_timer is not None:
                try:
                    old_timer.cancel()
                except Exception:
                    logger.debug(
                        "coalesced bg_task_complete timer cancel failed for session %s",
                        session_id,
                        exc_info=True,
                    )
            timer = threading.Timer(
                _EMIT_COALESCE_WINDOW_SECS,
                _flush_coalesced_bg_task_complete,
                args=(session_id,),
            )
            timer.daemon = True
            _PENDING_EMIT_TIMERS[session_id] = timer
            timer.start()

    if should_emit_now:
        return _emit_bg_task_complete_events_now(session_id, payload)
    return 0


# ── Coupling contract: agent ProcessRegistry cross-A/B dedupe key ──────────
# This WebUI drain (B) and the merged upstream PR #2279 next-turn drain (A)
# dedupe a process_id against a SINGLE shared key inside the agent's
# ``tools.process_registry.ProcessRegistry``:
#
#   * READ  side: the PUBLIC ``is_completion_consumed(process_id)`` method
#     (used in ``_process_one`` above) — stable public API.
#   * WRITE side: there is NO public ``mark_completion_consumed`` upstream, so
#     B must reach into the registry's private ``_completion_consumed`` set
#     (guarded by its private ``_lock``) to set the shared marker A reads.
#
# That private WRITE coupling is what Copilot review #2242 comment #4 flagged.
# The long-term fix is an upstream PUBLIC ``mark_completion_consumed`` — see
# the test ``test_registry_completion_consumed_contract`` which fails CI LOUD
# the moment ``_completion_consumed`` / ``_lock`` / ``is_completion_consumed``
# is renamed or retyped upstream, instead of a future rename silently
# reintroducing the double-wakeup bug. ``_mark_registry_completion_consumed``
# narrows the exception handling so a rename is logged at ERROR (visible in
# errors.log + monitoring) rather than swallowed by a broad ``except`` at
# DEBUG. ImportError stays best-effort (the registry is legitimately absent in
# non-agent unit-test contexts; this module's own locked
# ``BG_TASK_COMPLETE_EVENTS_SEEN`` gate still dedupes B's own duplicates there).
_REGISTRY_CONSUMED_CONTRACT = ("_lock", "_completion_consumed", "is_completion_consumed")


def _mark_registry_completion_consumed(process_id: str) -> None:
    """Set the shared cross-A/B dedupe marker on the agent ProcessRegistry.

    Couples to ``ProcessRegistry`` privates (``_lock`` /
    ``_completion_consumed``) because no public ``mark_completion_consumed``
    exists upstream (the read side uses the public
    ``is_completion_consumed``). A future upstream rename must FAIL LOUD, not
    silently reintroduce the double-wakeup: an ``AttributeError`` / ``TypeError``
    from the private access is logged at ERROR with a contract-violation
    message (and ``test_registry_completion_consumed_contract`` breaks CI at
    test time). Only ``ImportError`` is treated as best-effort/expected (the
    registry is absent in pure unit-test contexts).
    """
    try:
        from tools.process_registry import process_registry as _pr
    except ImportError:
        # Agent registry not importable (e.g. isolated unit test) — B's own
        # locked BG_TASK_COMPLETE_EVENTS_SEEN gate still prevents this module's
        # duplicates; cross-A/B dedupe is moot when A isn't running either.
        logger.debug(
            "tools.process_registry not importable; skipping shared "
            "completion-consumed marker (best-effort, expected off-agent)",
            exc_info=True,
        )
        return
    try:
        lock = _pr._lock
        consumed = _pr._completion_consumed
    except AttributeError:
        logger.error(
            "ProcessRegistry coupling contract VIOLATED: expected private "
            "attrs %s for cross-A/B wakeup dedupe are missing — an upstream "
            "rename has broken the shared marker; process_complete wakeups may "
            "now double-fire. A public mark_completion_consumed() upstream is "
            "the durable fix (Copilot #2242 review #4).",
            _REGISTRY_CONSUMED_CONTRACT,
            exc_info=True,
        )
        return
    try:
        with lock:
            consumed.add(process_id)
    except (AttributeError, TypeError):
        logger.error(
            "ProcessRegistry coupling contract VIOLATED: _lock/"
            "_completion_consumed changed shape (not a Lock / not a set) — "
            "cross-A/B wakeup dedupe is broken; wakeups may double-fire. "
            "Upstream public mark_completion_consumed() is the durable fix "
            "(Copilot #2242 review #4).",
            exc_info=True,
        )


def _completion_consumed_by_agent(process_id: str) -> bool:
    """True when the agent genuinely CONSUMED this completion in the running turn.

    The producer exposes exactly one consumption contract on
    ``tools.process_registry.ProcessRegistry``: the public
    ``is_completion_consumed()`` (backed by ``_completion_consumed``). It is set
    only by the reads that hand the agent the result itself:

      * ``process(action="wait")`` once the process exited, and
      * ``process(action="log")`` when the log view covers the completion
        output.

    A read-only ``process(action="poll")`` deliberately does NOT set it. Poll
    returns only ``_output_tail(session, 1000)`` — the final 1000 characters —
    and records the private ``_poll_observed`` set instead, whose own upstream
    comment says a status check "must not suppress the watcher's autonomous
    delivery turn". The producer's own autonomous watcher therefore drains with
    ``skip_poll_observed=False``: a preview is not consumption, and suppressing
    the full notification on it would silently omit whatever lies beyond the
    preview (a result longer than 1000 characters). This WebUI wakeup IS that
    autonomous delivery, so it follows the same rule (#8363 review) and never
    treats a poll as a read.

    Best-effort and fail-open: an absent registry (pure WebUI unit-test
    contexts), a renamed public method, or any registry error means "not
    consumed", which keeps the previous deliver-once behaviour. The mark is
    read at DELIVERY time (turn teardown) and the defer branch never writes it,
    so a mark found here is a real read or a delivery claim owned by the
    next-turn drain. A mark claimed by THIS module's own rejected dispatch is
    handled per-entry by ``_deferred_entry_already_consumed`` instead.
    """
    if not process_id:
        return False
    try:
        from tools.process_registry import process_registry as _pr
    except Exception:
        return False
    try:
        return bool(_pr.is_completion_consumed(process_id))
    except Exception:
        logger.debug(
            "is_completion_consumed read failed for %r while checking a "
            "deferred wakeup",
            process_id,
            exc_info=True,
        )
        return False


def _deferred_entry_already_consumed(entry: dict) -> bool:
    """Whether the finished turn already consumed this deferred completion.

    ``record_deferred_wakeup`` may persist an entry after a REJECTED dispatch
    from the idle branch (409 race, 5xx, raised launch). That dispatch claims
    the shared registry key BEFORE it knows the outcome — that is the cross-A/B
    transport dedupe, not an observation — so a later ``is_completion_consumed``
    read would report our own claim as if the agent had read the result and the
    retry would be dropped (#8363 review: dispatch-in-flight/transport dedupe
    must stay distinct from actual agent observation). The entry carries that
    provenance, so the retry stays eligible.

    The registry key itself is never cleared on rejection: it may simultaneously
    be a legitimate ``wait``/``log`` mark for the same process_id, and clearing
    it would let the next-turn drain re-deliver a completion the agent already
    has.
    """
    process_id = str((entry or {}).get("process_id") or "")
    if not process_id:
        return False
    if (entry or {}).get("consumed_claimed_by_dispatch"):
        return False
    return _completion_consumed_by_agent(process_id)


# ── xsession wakeup misroute defense-in-depth (Option 3) ───────────────────
# Option 1 (api/streaming._set_turn_session_identity) is the ROOT fix: it binds
# the per-turn session identity to a contextvar so a notify_on_complete spawn
# can no longer capture a concurrent turn's process-global env. Option 3 is an
# INDEPENDENT completion-time safety net at the wakeup-routing layer: even if
# some future regression reintroduces a capture race, a positively-detected
# mismatch must not wake the wrong session.
#
# The proc->owner link the WebUI drain trusts is ProcessSession.session_key,
# which the terminal tool captured from the (historically racy) env at spawn.
# An env-IMMUNE spawn-time owner would be the authoritative cross-check, but
# adding such a field to the core ProcessSession is out of scope for this
# WebUI-only change. So this resolver is forward-compatible by DUCK-TYPING:
# if a future core grows an env-immune spawn-owner attribute (any of the
# names below) AND it positively disagrees with the session_key-resolved
# target, re-route to the env-immune owner and log ERROR. When the owner is
# absent/empty/unknown (today's core, cron/CLI processes sharing the
# registry, pre-Option-1 spawns) it is a PURE PASS-THROUGH — it never
# suppresses a legitimate Option Z wakeup on uncertainty (Option Z must keep
# working).
_ENV_IMMUNE_OWNER_ATTRS = (
    "origin_ui_session_id",  # modern hermes-agent exact browser-tab return address
    "spawn_session_id",
    "owner_session_id",
    "turn_session_id",
)


def _env_immune_spawn_owner(proc_session) -> str:
    """Return the env-immune spawn-time owner sid from the ProcessSession, or
    "" when none is available (the only contract today; forward-compatible)."""
    if proc_session is None:
        return ""
    for attr in _ENV_IMMUNE_OWNER_ATTRS:
        try:
            val = getattr(proc_session, attr, "")
        except Exception:
            val = ""
        if val:
            return str(val)
    return ""


def _resolve_wakeup_target(
    *,
    process_id: str,
    session_key_resolved_sid: str,
    proc_session,
) -> str:
    """Cross-check the session_key-resolved wakeup target against the
    env-immune spawn owner. Returns the sid the server-side wakeup turn should
    actually target.

    - Owner unknown/empty  -> pass-through (return session_key_resolved_sid).
    - Owner == resolved    -> pass-through (the normal + post-Option-1 case).
    - Owner != resolved    -> POSITIVE mismatch: log ERROR and RE-ROUTE to the
      env-immune owner (do NOT wake the wrong session — this is the exact
      agent.log:6632 cross-session misroute).
    """
    resolved = str(session_key_resolved_sid or "")
    owner = _env_immune_spawn_owner(proc_session)
    if not owner or owner == resolved:
        return resolved
    logger.error(
        "xsession wakeup misroute BLOCKED (Option 3 safety net): process %r "
        "session_key resolved to session %r but the env-immune spawn owner "
        "is %r — re-routing the server-side wakeup to the true owner. This "
        "means a per-turn session-identity capture race occurred upstream "
        "(Option 1 should have prevented it); investigate streaming.py "
        "_set_turn_session_identity coverage.",
        process_id, resolved, owner,
    )
    return owner


def _requeue_async_delegation_event(
    process_registry,
    evt: dict,
    *,
    claim=None,
    delay: float = 0.5,
) -> bool:
    """Retry without enqueueing new work once drain shutdown has started."""
    completion_queue = getattr(process_registry, "completion_queue", None)
    return requeue_async_delegation_event(
        evt,
        completion_queue,
        delay=delay,
        stop_event=_DRAIN_STOP,
        durable=(bool(getattr(claim, "durable", False)) if claim is not None else None),
        claim=claim,
    )


def _retry_unclaimed_async_delegation_event(
    process_registry,
    evt: dict,
    *,
    keep_legacy_retrying: bool = False,
    claim=None,
) -> None:
    """Retry from durable state, or make a bounded legacy routing pass.

    ``keep_legacy_retrying`` is reserved for a completion whose target session
    is known but currently busy. That wait state is neither an unroutable event
    nor a failed delivery attempt, so compatibility-mode delivery must keep
    backing off until the session becomes idle.
    """
    completion_queue = getattr(process_registry, "completion_queue", None)
    if schedule_async_delegation_claim_retry(
        evt,
        completion_queue,
        delay=ASYNC_DELIVERY_ROUTING_RETRY_SECONDS,
        claim=claim,
    ):
        return
    if not keep_legacy_retrying and evt.get("_webui_routing_retry_attempted"):
        return
    retry_evt = dict(evt)
    if not keep_legacy_retrying:
        retry_evt["_webui_routing_retry_attempted"] = True
    _requeue_async_delegation_event(
        process_registry,
        retry_evt,
        claim=claim,
        delay=ASYNC_DELIVERY_ROUTING_RETRY_SECONDS,
    )


def _record_async_delegation_accepted(
    evt: dict,
    *,
    session_id: str,
    claim,
) -> None:
    """ACK durable delivery and publish live-view state after turn acceptance."""

    complete_async_delegation_delivery(evt, claim)
    payload = _build_payload(evt, session_id)
    try:
        _emit_bg_task_complete_events_coalesced(session_id, payload)
    except Exception:
        logger.debug(
            "async delegation live-view emit failed for session %s",
            session_id,
            exc_info=True,
        )


def _wakeup_refusal_is_transient(resp: dict | None, status: int) -> bool:
    """True when the target refused the wake-up for a reason it will recover from.

    Such refusals are not delivery failures of the completion itself, so they
    must not consume its bounded durable delivery budget. Otherwise a burst of
    refusals (e.g. ``agent_runtime_stale`` answers while the Agent runtime is
    being replaced) terminally drops a completion whose origin session is alive:

    * any payload that explicitly says ``retryable: True`` (stale runtime);
    * the paused-wakeup contract (``process_wakeup_paused``);
    * a session busy with another turn (``active_stream_id`` on a 409).
    """
    if not isinstance(resp, dict):
        return False
    if resp.get("retryable") is True:
        return True
    if status != 409:
        return False
    if resp.get("error") == "process_wakeup_paused":
        return True
    return bool(resp.get("active_stream_id"))


def _start_async_delegation_wakeup_turn(
    session_id: str,
    wakeup_prompt: str,
    *,
    delegation_id: str,
    evt: dict,
    claim,
    process_registry,
) -> None:
    """Start one autonomous delegation turn and ACK only after acceptance."""

    def _runner() -> None:
        try:
            from api.routes import start_session_turn

            resp = start_session_turn(
                session_id,
                wakeup_prompt,
                source="delegation_wakeup",
            )
            raw_status = (resp or {}).get("_status")
            if raw_status is None:
                status = 200 if (resp or {}).get("stream_id") else 500
            else:
                status = int(raw_status)
            if 200 <= status < 300:
                _record_async_delegation_accepted(
                    evt,
                    session_id=session_id,
                    claim=claim,
                )
                logger.info(
                    "async delegation wakeup turn accepted for session %s "
                    "(stream_id=%s)",
                    session_id,
                    (resp or {}).get("stream_id"),
                )
                return

            transient = _wakeup_refusal_is_transient(resp, status)
            if transient:
                release_async_delegation_delivery(evt, claim, retryable=True)
            else:
                release_async_delegation_delivery(evt, claim)
            _retry_unclaimed_async_delegation_event(
                process_registry, evt, keep_legacy_retrying=True, claim=claim
            )
            if status == 409 and (resp or {}).get("error") == "process_wakeup_paused":
                logger.info(
                    "async delegation wakeup paused for session %s; delivery remains retryable",
                    session_id,
                )
            elif transient:
                logger.info(
                    "async delegation wakeup refused transiently for session %s "
                    "(status=%s err=%r); attempt refunded, durable retry scheduled",
                    session_id,
                    status,
                    (resp or {}).get("error"),
                )
            else:
                logger.debug(
                    "async delegation wakeup not accepted for session %s: "
                    "status=%s err=%r; durable retry scheduled",
                    session_id,
                    status,
                    (resp or {}).get("error"),
                )
        except Exception:
            release_async_delegation_delivery(evt, claim)
            _retry_unclaimed_async_delegation_event(
                process_registry, evt, keep_legacy_retrying=True, claim=claim
            )
            logger.warning(
                "async delegation wakeup turn failed for session %s; durable retry scheduled",
                session_id,
                exc_info=True,
            )
        finally:
            # The wakeup turn has resolved (accepted, rejected, or raised): the
            # per-origin admission slot is free for the next backlogged
            # completion. Never release earlier — the slot must stay reserved
            # for the whole claim→turn window so siblings defer without
            # consuming the finite delivery budget (#6959).
            _release_async_delegation_wakeup_admission(session_id)

    threading.Thread(
        target=_runner,
        name=f"hermes-webui-delegation-wakeup-{str(session_id)[:8]}",
        daemon=True,
    ).start()


# ── Per-origin wakeup admission reservation (#6959) ────────────────────────
# A durable claim has a finite delivery-attempt budget, and the pre-claim busy
# check is NOT atomic with turn publication: several completed delegations for
# one idle origin can all pass it, each obtain a durable claim, then race for a
# single ``start_session_turn`` admission slot. The losers' transient 409s
# release already-counted claims, and repeated rounds can drive completed rows
# to the terminal ``dropped`` state. Reserve the per-origin admission slot
# ATOMICALLY before claiming so at most one async-delegation wakeup per session
# is in flight at a time; siblings that lose the reservation defer WITHOUT
# claiming (no delivery attempt consumed). The reservation is in-process only:
# the wakeup thread releases it on every exit path and it vanishes on restart,
# so it can never strand a durable claim.
_ASYNC_DELEGATION_WAKEUP_ADMISSION_LOCK = threading.Lock()
_ASYNC_DELEGATION_WAKEUP_ADMISSION_INFLIGHT: set[str] = set()


def _try_reserve_async_delegation_wakeup_admission(session_id: str) -> bool:
    """Atomically reserve the single in-flight wakeup slot for *session_id*.

    Returns False when another async-delegation wakeup for the same origin is
    already in flight (claimed but not yet resolved), so the caller can defer
    without touching the finite delivery budget.
    """
    with _ASYNC_DELEGATION_WAKEUP_ADMISSION_LOCK:
        if session_id in _ASYNC_DELEGATION_WAKEUP_ADMISSION_INFLIGHT:
            return False
        _ASYNC_DELEGATION_WAKEUP_ADMISSION_INFLIGHT.add(session_id)
        return True


def _release_async_delegation_wakeup_admission(session_id: str) -> None:
    """Release the in-flight wakeup slot for *session_id* (idempotent)."""
    with _ASYNC_DELEGATION_WAKEUP_ADMISSION_LOCK:
        _ASYNC_DELEGATION_WAKEUP_ADMISSION_INFLIGHT.discard(session_id)


def _process_async_delegation_event(
    evt: dict,
    *,
    session_id: str,
    delegation_id: str,
    process_registry,
) -> None:
    """Claim and route one async completion without private registry markers."""

    # A durable claim has a finite attempt budget. A busy foreground turn is
    # not a delivery attempt, so leave the record unclaimed and let the shared
    # restore sweep retry after the session can accept a wakeup.
    if _session_has_active_turn(session_id):
        _retry_unclaimed_async_delegation_event(
            process_registry,
            evt,
            keep_legacy_retrying=True,
        )
        return

    # Atomic per-origin wakeup admission (#6959): the busy check above is a
    # pre-check, not a reservation — several idle completions for one origin
    # can all pass it together. Only one may own the in-flight wakeup slot; a
    # sibling that loses this reservation must NOT claim, because a claim
    # released by a transient 409 would count against the finite delivery
    # budget. The admitted wakeup releases the slot when its turn resolves.
    if not _try_reserve_async_delegation_wakeup_admission(session_id):
        _retry_unclaimed_async_delegation_event(
            process_registry,
            evt,
            keep_legacy_retrying=True,
        )
        return

    # Ownership-transfer guard (#6959 gate): the outer finally releases the
    # per-origin reservation on EVERY exit below — claim exception, claim-None,
    # formatting failure, dispatch failure, or any exception raised by the
    # retry helpers themselves — UNLESS the wakeup thread successfully started,
    # in which case the thread's own finally now owns the release. No raisable
    # call can therefore strand the reservation (a stranded slot would defer
    # every later completion for this origin forever, without delivery).
    transfer_owned = False
    try:
        try:
            claim = claim_async_delegation_delivery(evt, "webui-background")
        except Exception:
            _requeue_async_delegation_event(process_registry, evt)
            return
        if claim is None:
            completion_queue = getattr(process_registry, "completion_queue", None)
            schedule_async_delegation_claim_retry(evt, completion_queue)
            return

        try:
            wakeup_prompt_raw = format_wakeup_prompt(evt)
            wakeup_prompt = wakeup_prompt_raw.strip() if wakeup_prompt_raw else ""
            if not wakeup_prompt:
                raise RuntimeError("async delegation completion could not be formatted")
        except Exception:
            # A formatting failure is a permanent, non-retryable defect (a malformed
            # event will never format correctly), so it must stay on the bounded
            # one-shot path — never keep_legacy_retrying, or it would loop forever.
            release_async_delegation_delivery(evt, claim)
            _retry_unclaimed_async_delegation_event(process_registry, evt, claim=claim)
            logger.warning(
                "async delegation completion could not be formatted for session %s",
                session_id,
                exc_info=True,
            )
            return

        try:
            _start_async_delegation_wakeup_turn(
                session_id,
                wakeup_prompt,
                delegation_id=delegation_id,
                evt=evt,
                claim=claim,
                process_registry=process_registry,
            )
        except Exception:
            # A post-format dispatch failure against a resolved target is transient
            # (the target may accept on a later pass), so keep the legacy completion
            # retrying rather than dropping it after one bounded attempt.
            release_async_delegation_delivery(evt, claim)
            _retry_unclaimed_async_delegation_event(
                process_registry, evt, keep_legacy_retrying=True, claim=claim
            )
            logger.warning(
                "server-side async delegation dispatch failed for session %s",
                session_id,
                exc_info=True,
            )
            return
        # The wakeup thread is running: its own finally owns the release from
        # here on (set only after Thread.start() returns, so a mid-start
        # failure still releases here).
        transfer_owned = True
    finally:
        if not transfer_owned:
            _release_async_delegation_wakeup_admission(session_id)


def _resolve_completion_target(
    *,
    session_key_resolved_sid: str,
    origin_ui_session_id: str,
) -> str:
    """Return the WebUI session that owns a detached completion event.

    Modern Hermes Agent events carry ``origin_ui_session_id`` as an exact,
    immutable return address captured from the commissioning browser turn.
    It is authoritative over the mutable/legacy session-key index. Older
    Agent events omit it and retain the existing session-key fallback.
    """
    resolved = str(session_key_resolved_sid or "")
    owner = str(origin_ui_session_id or "")
    if not owner:
        return resolved
    if resolved and resolved != owner:
        logger.error(
            "cross-session completion route BLOCKED: session_key resolved to %r "
            "but exact origin_ui_session_id is %r; routing to the exact owner",
            resolved,
            owner,
        )
    return owner


def emit_completion_card_for_dropped_wakeup(session_id: str, evt: dict) -> None:
    """Display half of a completion whose agent wake is suppressed by
    ``display.background_process_notifications: off`` but which a delivery path
    OTHER than ``_process_one`` consumed (the next-turn drain in api/streaming).

    ``_process_one`` emits the SSE completion card before its off-gate, so a
    completion claimed by the next-turn drain must still get that card:
    ``off`` suppresses the agent wake, never the result UI. Shares the
    ``BG_TASK_COMPLETE_EVENTS_SEEN`` gate with ``_process_one`` so a completion
    already carded by the B-drain is never emitted twice. Best-effort by
    contract — the caller consumes the event regardless of the card outcome.
    """
    if not session_id:
        return
    from api import config as _cfg

    process_id = completion_delivery_id(evt)
    if process_id:
        with _cfg.BG_TASK_COMPLETE_EVENTS_SEEN_LOCK:
            seen = _cfg.BG_TASK_COMPLETE_EVENTS_SEEN.setdefault(session_id, set())
            if process_id in seen:
                return
            seen.add(process_id)
    _emit_bg_task_complete_events_coalesced(session_id, _build_payload(evt, session_id))


def _process_one(evt: dict) -> None:
    """Route a single completion_queue event to the matching WebUI session."""
    from api import config as _cfg

    # Hoist the process-registry import once per event: it was imported in
    # three separate blocks below (session_key recovery, env-immune owner
    # cross-check, upstream is_completion_consumed dedupe) on every completion
    # event, paying repeated import-system overhead. Single local rebind keeps
    # the ImportError fallback contract (process_registry may be missing in
    # cut-down vendoring) while collapsing to one lookup per call.
    try:
        from tools.process_registry import process_registry as _process_registry
    except Exception:
        _process_registry = None

    process_id = completion_delivery_id(evt)
    session_key = str(evt.get("session_key") or "")
    origin_ui_session_id = str(evt.get("origin_ui_session_id") or "")
    # Root-cause fix (t_0f447014): the notify_on_complete completion event
    # enqueued by ProcessRegistry._move_to_finished() historically carried NO
    # "session_key" field — only the watch_match enqueue included one. Without
    # it the old `evt.get("session_key") or process_id` fell back to the
    # process id ("proc_xxxx"), which is never a PROCESS_SESSION_INDEX key.
    # Recover spawn-time routing metadata from the process registry.
    if process_id and (not session_key or not origin_ui_session_id):
        try:
            if _process_registry is not None:
                _ps = _process_registry.get(process_id)
                if _ps is not None:
                    if not session_key and getattr(_ps, "session_key", ""):
                        session_key = str(_ps.session_key)
                    if not origin_ui_session_id:
                        origin_ui_session_id = (
                            str(getattr(_ps, "origin_ui_session_id", "") or "")
                            or str(getattr(_ps, "spawn_session_id", "") or "")
                        )
        except Exception:
            logger.debug(
                "session ownership recovery from process registry failed for %r",
                process_id,
                exc_info=True,
            )
    if not session_key and not origin_ui_session_id:
        logger.debug(
            "process_complete drop: no recoverable session_key or exact UI owner "
            "for process_id=%r",
            process_id,
        )
        if evt.get("type") == "async_delegation":
            _retry_unclaimed_async_delegation_event(_process_registry, evt)
        return
    session_id = ""
    if session_key:
        with _cfg.PROCESS_SESSION_INDEX_LOCK:
            session_id = _cfg.PROCESS_SESSION_INDEX.get(session_key) or ""
    if not session_id and not origin_ui_session_id:
        # No mapping — could be a cron/gateway process that uses the same
        # registry but a non-WebUI session_key. Durable delegation events stay
        # pending and are retried because their WebUI ownership mapping can be
        # registered shortly after process restore.
        logger.debug("process_complete drop: no session mapping for key=%r", session_key)
        if evt.get("type") == "async_delegation":
            _retry_unclaimed_async_delegation_event(_process_registry, evt)
        return
    # ── xsession wakeup misroute defense-in-depth (Option 3) ──────────────
    # First retain the process-registry spawn-owner cross-check for legacy
    # terminal events. Then apply origin_ui_session_id as the final authority;
    # that exact owner is shared by process and async-delegation completions.
    try:
        _ps_xs = _process_registry.get(process_id) if (_process_registry is not None and process_id) else None
    except Exception:
        _ps_xs = None
    session_id = _resolve_wakeup_target(
        process_id=process_id,
        session_key_resolved_sid=session_id,
        proc_session=_ps_xs,
    )
    # origin_ui_session_id is the exact, immutable return address; it is the
    # FINAL routing authority over the (mutable) session-key/Option-3 result.
    session_id = _resolve_completion_target(
        session_key_resolved_sid=session_id,
        origin_ui_session_id=origin_ui_session_id,
    )
    if not session_id:
        logger.debug("process_complete drop: completion target resolved empty")
        # An async delegation event that resolves empty here must NOT silently
        # return: no durable claim was taken, so the core row stays pending and
        # the restart-restore sweep would re-deliver it forever. Route it into
        # the bounded retry instead (arms a durable retry / one best-effort
        # legacy requeue), so it stays retryable without a spurious ACK.
        if evt.get("type") == "async_delegation":
            _retry_unclaimed_async_delegation_event(_process_registry, evt)
        return
    # ── THE SEAM: async delegations take the durable-claim delivery path,
    # routed to the origin-resolved session. The claim/complete/release
    # lifecycle (keyed on the immutable delegation_id) is the sole dedupe +
    # restart-safety authority for async events, so they early-return before
    # the terminal-process idempotency/emit/Option-Z machinery below. ──
    if evt.get("type") == "async_delegation":
        _process_async_delegation_event(
            evt,
            session_id=session_id,
            delegation_id=process_id,
            process_registry=_process_registry,
        )
        return
    # ── Idempotency vs the REAL merged upstream #2279 (shared dedupe key) ──
    # The real merged #2279 next-turn drain
    # (api/streaming._drain_webui_process_notifications) dedupes ONLY via
    # process_registry.is_completion_consumed() / _completion_consumed — it
    # does NOT populate BG_TASK_COMPLETE_EVENTS_SEEN (that set is ours-original
    # and private to this module). So the cross-A/B shared dedupe contract is
    # process_registry._completion_consumed, NOT BG_TASK_COMPLETE_EVENTS_SEEN.
    # If the upstream A-drain already delivered this process_id (A-first
    # order), it marked _completion_consumed; B must early-return here or it
    # would double-fire a wakeup. This guard aligns our B-drain to the real
    # upstream key (verified against origin/master streaming.py).
    if process_id:
        try:
            if _process_registry is not None and _process_registry.is_completion_consumed(process_id):
                return
        except Exception:
            logger.debug(
                "is_completion_consumed check failed on B drain; "
                "falling back to BG_TASK_COMPLETE_EVENTS_SEEN gate",
                exc_info=True,
            )
    # Secondary (ours-original) idempotency: if we've already emitted for this
    # (session_id, process_id) pair via THIS module, skip the duplicate. Two
    # _move_to_finished() callers (kill_process racing the reader thread) can
    # occasionally enqueue twice despite the process_registry guard.
    with _cfg.BG_TASK_COMPLETE_EVENTS_SEEN_LOCK:
        seen = _cfg.BG_TASK_COMPLETE_EVENTS_SEEN.setdefault(session_id, set())
        if process_id and process_id in seen:
            return
        if process_id:
            seen.add(process_id)
    payload = _build_payload(evt, session_id)
    _emit_bg_task_complete_events_coalesced(session_id, payload)
    # ``off`` = the SSE card above is the whole delivery (mirrors the TUI
    # poller, where the status row precedes the off-gate): skip the PENDING
    # marker and the Option Z wakeup below (local patch, 2026-11-05).
    _wake_suppressed = _background_notifications_off(session_id)
    if not _wake_suppressed:
        _cfg.PENDING_BG_TASK_COMPLETIONS.add(session_id)
    # NOTE: the registry consumed-marker is NOT set here any more. Whether the
    # completion is delivered NOW (idle branch) or later (defer branch) is
    # decided below, and only the branch that actually delivers may set the
    # shared key: pre-marking the defer path made a genuine wait/log/poll read
    # indistinguishable from the drain's own bookkeeping, so a completion the
    # agent had already read still woke it again at turn teardown (#8363).
    # See _mark_registry_completion_consumed for the coupling contract.
    # Under ``off`` the early-return below takes the delivering role, so the
    # suppressed branch does the marking itself (see off-gate further down).

    # ── Option Z (PRIMARY): server-side wakeup, NO browser round-trip ──────
    # The SSE emit above is now demoted to a pure live-view layer (an open tab
    # streams the turn live via the per-session SSE channel). The ACTUAL agent
    # wakeup is started HERE, server-side, so a CLOSED tab still gets the turn
    # — parity with how CLI / Telegram / gateway self-wake from a
    # notify_on_complete completion. This is the fix for the structural flaw:
    # "fire a long background task, close the tab, come back later" is THE
    # primary background-task use case and browser-mediated wakeup could never
    # serve it.
    #
    #   - turn ACTIVE → do NOT start a turn. Leave the PENDING_PROCESS_
    #     COMPLETIONS marker so PR #2279's next-turn drain
    #     (api/streaming._drain_webui_process_notifications) injects the wakeup
    #     when the active turn ends. (That path already works when a turn is
    #     active — it was never the gap.)
    #   - turn IDLE → start a new server-side turn directly with wakeup_prompt
    #     as the user message (the real gap Option Z closes).
    #
    # Idempotency is already guaranteed above: BG_TASK_COMPLETE_EVENTS_SEEN +
    # the registry _completion_consumed marker mean this process_id reached
    # here at most once, so the wakeup turn starts at most once.
    if _wake_suppressed:
        # ``off``: this branch is the consumer, so claim the shared registry
        # key here (the delivering-branch contract above); the next-turn drain
        # and the agent-side poller then both stay silent for this process_id.
        if process_id:
            try:
                _mark_registry_completion_consumed(process_id)
            except Exception:
                logger.debug(
                    "off-gate registry mark failed for %s", process_id, exc_info=True
                )
        logger.info(
            "server-side wakeup suppressed for session %s "
            "(display.background_process_notifications: off)",
            session_id,
        )
        return
    wakeup_prompt = ""
    consumed_claimed_by_dispatch = False
    try:
        # ``wakeup_prompt`` is server-internal state used only by the
        # Option Z server-side wakeup; it was previously surfaced on the
        # SSE payload but T1 trimmed the payload to the minimal shape
        # `{session_id, task_id, completed_at, summary?, event_id}`, so
        # we derive the prompt directly from the evt here (same source the
        # prior _build_payload used).
        wakeup_prompt_raw = format_wakeup_prompt(evt)
        wakeup_prompt = wakeup_prompt_raw.strip() if wakeup_prompt_raw else ""
        if wakeup_prompt and _session_has_active_turn(session_id):
            # Defer-path fix: persist the prompt so a turn-teardown
            # idle-hook can redeliver it once the session goes idle.
            # The OLD behavior only logged + left a bare
            # PENDING_BG_TASK_COMPLETIONS session flag; the prompt was
            # discarded and the next-turn drain reads completion_queue
            # (already emptied by THIS drain thread), so for an
            # autonomous agent with no next user turn the wakeup was
            # lost forever.
            #
            # #8363: the shared registry consumed-marker is deliberately NOT
            # set on this branch. The agent may still read the completion in
            # the turn that is running right now (``process(action="wait")``
            # or ``log``; a ``poll`` is only a preview and consumes nothing);
            # pre-marking made that real read look like this drain's own
            # bookkeeping, so the teardown hook could not tell it apart and
            # woke the agent again for a completion it had already acted on.
            # The event was already popped from the shared completion_queue by
            # this drain, so the next-turn drain has no copy to re-deliver; a
            # duplicate enqueue it does deliver marks itself. The atomic claim
            # in ``claim_deferred_wakeups`` still guarantees exactly one
            # delivery of the persisted prompt.
            record_deferred_wakeup(session_id, process_id, wakeup_prompt)
            logger.debug(
                "server-side wakeup deferred: turn active for session %s "
                "(persisted for turn-teardown idle-hook redelivery)",
                session_id,
            )
        else:
            # Delivered now: the idle branch (Option Z) starts the turn, and a
            # completion with no wakeup body is never redelivered by us. Both
            # claim the SHARED upstream dedupe key the merged PR #2279
            # next-turn drain reads (B-first order) — see
            # _mark_registry_completion_consumed for the coupling contract.
            #
            # That claim is a TRANSPORT dedupe, not an observation: the start
            # is asynchronous and can still be rejected (409 race, 5xx,
            # raised launch). Those re-defer paths tag the entry with
            # ``consumed_claimed_by_dispatch`` so the teardown hook does not
            # read this key back as "the agent already read it" and drop the
            # retry (#8363 review).
            if process_id:
                _mark_registry_completion_consumed(process_id)
                consumed_claimed_by_dispatch = True
            if wakeup_prompt:
                # Idle-path sibling of the F1 (409/teardown) fix: pass
                # ``process_id`` so that if this idle wakeup's daemon thread
                # loses the per-session lock race and 409s, the re-defer in
                # ``_start_server_side_wakeup_turn`` records the entry WITH its
                # process_id — keeping the ``record_deferred_wakeup`` dedup
                # guard (``if process_id and any(...)``) live on that re-defer
                # path so a second 409 race cannot accumulate a duplicate
                # deferred entry (which would deliver the same wakeup twice).
                _start_server_side_wakeup_turn(
                    session_id,
                    wakeup_prompt,
                    process_id=process_id,
                    consumed_claimed_by_dispatch=consumed_claimed_by_dispatch,
                )
    except Exception:
        logger.warning(
            "server-side wakeup dispatch failed for session %s", session_id, exc_info=True
        )
        # The dispatch never reached the agent, so do not let the prompt die
        # here: re-defer it (idempotent per process_id, atomic claim) so a
        # later turn teardown still delivers it. The provenance flag keeps this
        # module's own transport claim from being mistaken for an agent read.
        try:
            if wakeup_prompt:
                record_deferred_wakeup(
                    session_id,
                    process_id,
                    wakeup_prompt,
                    consumed_claimed_by_dispatch=consumed_claimed_by_dispatch,
                )
        except Exception:
            logger.debug(
                "re-defer after failed wakeup dispatch failed for session %s",
                session_id,
                exc_info=True,
            )


def record_deferred_wakeup(
    session_id: str,
    process_id: str,
    wakeup_prompt: str,
    *,
    consumed_claimed_by_dispatch: bool = False,
) -> bool:
    """Persist a deferred process-completion wakeup for later redelivery.

    Called from ``_process_one`` when a completion arrives while a turn is
    active (the Option Z drain branch cannot start a turn — it would 409).
    The turn-teardown idle-hook (``drain_deferred_wakeups_for_session``)
    redelivers it once the session goes idle, OR the PR #2279 next-turn drain
    claims it if a user turn comes first. Whoever claims first wins (atomic
    pop in ``claim_deferred_wakeups``); the other finds nothing.

    ``consumed_claimed_by_dispatch`` records provenance for a retry created by a
    REJECTED dispatch: the idle branch claims the shared registry key before the
    turn start is accepted (the cross-A/B transport dedupe), so that key must
    not later be mistaken for an agent read at turn teardown (#8363 review).
    Only the rejected-dispatch re-defer paths set it; a plain defer (turn was
    active) and the next-turn drain leave it False.

    Idempotent per process_id: if the same process_id is already queued for
    this session (kill_process racing the reader thread), it is not appended
    twice. Returns whether the prompt is safely queued; never raises into the
    drain loop.
    """
    if not session_id or not wakeup_prompt:
        return False
    from api import config as _cfg

    try:
        with _cfg.DEFERRED_PROCESS_WAKEUPS_LOCK:
            entries = _cfg.DEFERRED_PROCESS_WAKEUPS.setdefault(session_id, [])
            # Idempotent per (process_id, wakeup_prompt).
            #
            # A non-empty ``process_id`` is the authoritative, immutable
            # identity of its background completion — assigned once by the
            # registry and already deduped upstream by
            # ``BG_TASK_COMPLETE_EVENTS_SEEN`` / the ``_completion_consumed``
            # marker — so two deferred entries for the SAME non-empty id can
            # never represent two DIFFERENT wakeups: collapsing on the id is
            # exact, not over-broad.
            #
            # An EMPTY process_id is NOT "no identity": it is what a
            # multi-line (heredoc) command's display text parses to, and there
            # are genuine callers that must still dedup (the launch-abort
            # re-arm, whose best-effort id recovery yields ""). Such entries
            # key on the prompt text instead: two DIFFERENT id-less wakeups
            # necessarily differ in ``wakeup_prompt``, so both survive, while
            # an exact duplicate recorded twice by a race collapses.
            for existing in entries:
                if existing.get("process_id") == process_id and (
                    bool(process_id)
                    or str(existing.get("wakeup_prompt") or "") == wakeup_prompt
                ):
                    # Keep the strongest retry provenance: a later rejected
                    # dispatch re-defer for the same id upgrades a plain entry
                    # (and never downgrades it).
                    if consumed_claimed_by_dispatch and not existing.get(
                        "consumed_claimed_by_dispatch"
                    ):
                        existing["consumed_claimed_by_dispatch"] = True
                    return True
            entry = {"process_id": process_id, "wakeup_prompt": wakeup_prompt}
            if consumed_claimed_by_dispatch:
                entry["consumed_claimed_by_dispatch"] = True
            entries.append(entry)
        return True
    except Exception:
        logger.debug(
            "record_deferred_wakeup failed for session %s", session_id, exc_info=True
        )
        return False


def claim_deferred_wakeups(session_id: str) -> list[dict]:
    """Atomically remove and return all deferred wakeups for *session_id*.

    The single-delivery guarantee for the defer path: the dict ``pop`` under
    ``DEFERRED_PROCESS_WAKEUPS_LOCK`` means whichever caller runs first
    (turn-teardown idle-hook OR PR #2279 next-turn drain) gets the entries and
    delivers them; every subsequent caller gets ``[]``. This is what makes the
    teardown hook idempotent with the next-turn drain (no double-fire) AND
    prevents a wakeup loop (the wakeup turn's own teardown re-runs the hook,
    finds nothing already-claimed → no re-fire).
    """
    if not session_id:
        return []
    from api import config as _cfg

    try:
        with _cfg.DEFERRED_PROCESS_WAKEUPS_LOCK:
            return _cfg.DEFERRED_PROCESS_WAKEUPS.pop(session_id, []) or []
    except Exception:
        logger.debug(
            "claim_deferred_wakeups failed for session %s", session_id, exc_info=True
        )
        return []


def discard_deferred_wakeups_for_session(session_id: str) -> None:
    """Drop any queued process-wakeup state for *session_id* (terminal path).

    Used when a wakeup resolves a session that was DELETED (``start_session_turn``
    returns 404). Treating the missing session as TERMINAL rather than
    retryable means any prompt recorded for it — whether already in
    ``DEFERRED_PROCESS_WAKEUPS`` before the in-flight wakeup resolved, or left
    over from a prior failed re-queue — is removed, so a deleted session never
    retains wakeup state until process restart. The bare
    ``PENDING_BG_TASK_COMPLETIONS`` telemetry marker is dropped too, so no
    drain / next-turn path can re-fire a wakeup for the removed session.

    Terminal-side effect only (pop / discard) — never re-queues; idempotent.
    """
    if not session_id:
        return
    from api import config as _cfg

    try:
        with _cfg.DEFERRED_PROCESS_WAKEUPS_LOCK:
            _cfg.DEFERRED_PROCESS_WAKEUPS.pop(session_id, None)
    except Exception:
        logger.debug(
            "discard_deferred_wakeups_for_session failed for %s",
            session_id,
            exc_info=True,
        )
        return
    try:
        _cfg.PENDING_BG_TASK_COMPLETIONS.discard(session_id)
    except Exception:
        logger.debug(
            "PENDING_BG_TASK_COMPLETIONS discard failed for %s",
            session_id,
            exc_info=True,
        )


def drain_deferred_wakeups_for_session(
    session_id: str, *, retry_attempt: int = 0
) -> int:
    """Turn-teardown idle-hook: redeliver deferred wakeups once idle.

    Called from ``api/streaming`` right AFTER ``unregister_active_run`` so
    ``_session_has_active_turn`` no longer counts the just-ended stream. This
    makes the active-at-completion case symmetric with the idle-at-completion
    case: idle now → fire now (Option Z idle branch); busy now → fire here
    when the turn ends and the session goes idle.

    ``retry_attempt`` is the per-delivery attempt marker threaded in by the
    bounded retry timer (``api.routes._run_deferred_wakeup_retry``). A value
    >= 1 means this drain IS the retry, so a launch failure during it must be
    treated as final by the abort cleanup: the prompt stays queued, no new
    retry is scheduled. Without it the retry reschedules itself every
    ``_DEFERRED_WAKEUP_RETRY_DELAY_SECS`` forever under a persistent launch
    failure (#7680 CORE).

    Multi-stream / cancel-reconnect guard: if ANY other ACTIVE_RUNS row still
    exists for this session (a second stream from cancel/reconnect), the
    session is NOT yet idle — leave the deferred entries untouched so a later
    teardown (or the next-turn drain) delivers them. Only the teardown of the
    LAST active stream for the session claims + fires.

    Read-at-delivery check (#8363): an entry whose completion the finished turn
    already consumed (``wait``/``log`` — the producer's public
    ``is_completion_consumed`` contract) is dropped instead of redelivered —
    the agent acted on it, a second wakeup would only cost an empty turn. A
    read-only ``poll`` is a truncated preview, not consumption, so it never
    suppresses the full autonomous notification.

    Returns the number of wakeup turns started (0 when nothing pending or the
    session is still busy). Best-effort — never raises into the streaming
    teardown thread; the actual turn is started on the same throwaway daemon
    thread the idle branch uses, so this never blocks teardown.
    """
    if not session_id:
        return 0
    from api import config as _cfg

    if _background_notifications_off(session_id):
        # ``off``: drop anything deferred before the opt-out took effect —
        # those completions were already registry-consumed on the B-drain, so
        # no other consumer can re-fire them.
        try:
            claim_deferred_wakeups(session_id)
            _cfg.PENDING_BG_TASK_COMPLETIONS.discard(session_id)
        except Exception:
            logger.debug(
                "deferred-wakeup drop under off failed", exc_info=True
            )
        return 0

    try:
        # Multi-stream guard: only fire when the session is TRULY idle.
        if _session_has_active_turn(session_id):
            return 0
        # Peek without claiming: avoid taking the entries then discovering
        # there is nothing to do under contention.
        with _cfg.DEFERRED_PROCESS_WAKEUPS_LOCK:
            if not _cfg.DEFERRED_PROCESS_WAKEUPS.get(session_id):
                return 0
        # Atomic claim — exactly one caller gets the entries.
        entries = claim_deferred_wakeups(session_id)
        if not entries:
            return 0
        # The session-level PENDING marker is server-internal telemetry; the
        # real delivery is the prompt(s) we just claimed. Discard it now that
        # the deferred wakeups are owned by this teardown.
        try:
            _cfg.PENDING_BG_TASK_COMPLETIONS.discard(session_id)
        except Exception:
            logger.debug(
                "PENDING discard failed for session %s", session_id, exc_info=True
            )
        started = 0
        # #8363: only a completion the agent has NOT already consumed may wake
        # it. The turn that just ended may have read this completion itself
        # (``process(action="wait")`` / ``log`` → the producer's public
        # ``is_completion_consumed`` contract). The mark is read at DELIVERY
        # time, and the defer branch never writes it, so a mark here means a
        # real read (or a duplicate copy the next-turn drain actually
        # delivered) — except for an entry whose own rejected dispatch claimed
        # the key as a transport dedupe: ``_deferred_entry_already_consumed``
        # keeps that retry eligible without clearing the shared key.
        unread = [e for e in entries if not _deferred_entry_already_consumed(e)]
        if len(unread) != len(entries):
            logger.debug(
                "turn-teardown idle-hook dropped %d deferred wakeup(s) for "
                "session %s already read in the finished turn",
                len(entries) - len(unread),
                session_id,
            )
        # Greptile P1 fix: do NOT fire one daemon-threaded wakeup per entry in
        # a tight loop. Each ``_start_server_side_wakeup_turn`` spawns a daemon
        # thread that races for the per-session agent lock; only ONE can win,
        # the rest 409. Since we already claimed + popped every entry (line
        # ~938) and discarded the PENDING marker, the losers' prompts would be
        # permanently lost. Instead: start exactly the FIRST prompt, and
        # re-defer the remaining entries so each subsequent turn-teardown
        # (or next-turn drain) delivers the next one — one wakeup per turn,
        # which matches the single-prompt-per-turn design and the
        # BG_TASK_COMPLETE_EVENTS_SEEN dedup (no double-fire).
        leftover = [e for e in unread if str((e or {}).get("wakeup_prompt") or "").strip()]
        if leftover:
            first = leftover[0]
            # Re-defer entries 2..N BEFORE starting the first turn, so they are
            # already persisted if the first wakeup's own teardown re-runs this
            # hook and tries to claim them. Preserve each entry's dispatch-claim
            # provenance so a retry is never re-classified as an agent read.
            for entry in leftover[1:]:
                record_deferred_wakeup(
                    session_id,
                    str((entry or {}).get("process_id") or ""),
                    str((entry or {}).get("wakeup_prompt") or "").strip(),
                    consumed_claimed_by_dispatch=bool(
                        (entry or {}).get("consumed_claimed_by_dispatch")
                    ),
                )
            _start_server_side_wakeup_turn(
                session_id,
                str((first or {}).get("wakeup_prompt") or "").strip(),
                process_id=str((first or {}).get("process_id") or ""),
                retry_attempt=retry_attempt,
                consumed_claimed_by_dispatch=bool(
                    (first or {}).get("consumed_claimed_by_dispatch")
                ),
            )
            started = 1
        if started:
            logger.info(
                "turn-teardown idle-hook redelivered %d deferred wakeup(s) "
                "for session %s (retry_attempt=%d)",
                started,
                session_id,
                retry_attempt,
            )
        return started
    except Exception:
        logger.warning(
            "drain_deferred_wakeups_for_session failed for session %s",
            session_id,
            exc_info=True,
        )
        return 0


def _session_has_active_turn(session_id: str) -> bool:
    """True if a foreground/streaming agent turn is currently active for *session_id*.

    The drain thread has no Session object, so we key on ACTIVE_RUNS — the
    worker-lifecycle registry that this module already uses (see
    ``_emit_to_session_streams``) to map a stream back to its owning session.
    ACTIVE_RUNS is registered at agent-worker start and removed in the worker's
    outer ``finally``, so it survives cancel/reconnect races better than
    STREAMS. We ALSO count a same-session live STREAMS entry (via the
    synchronously-populated STREAM_SESSION_OWNERS registry): the worker
    publishes its stream BEFORE it registers in ACTIVE_RUNS, and that
    pre-registration window must not look idle to a sibling completion
    (#6959 gate — see the STREAMS check below). For how long that entry counts,
    ask ``api.config.is_orphaned_stream()``: it stays busy while it is still
    launching (its ``PRE_ADMISSION_CLAIMS`` claim) or worker-backed, and a
    worker-less, claim-less entry — a turn that died before admission — reads
    idle, so an orphan cannot defer a sibling completion until the reaper's
    sweep. ``_start_chat_stream_for_session``'s
    own active-stream guard remains the authoritative 409 backstop for any
    residual race.
    """
    # ACTIVE_RUNS rows (including a bounded cancelling-run unwind window,
    # per _active_run_ids_for_session).
    if _active_run_ids_for_session(session_id, attachable_only=False):
        return True

    # Pre-ACTIVE_RUNS publication window (#6959 gate): the agent worker
    # publishes its stream — register_stream_owner() first, then the live
    # STREAMS channel, with its launch-phase claim published in that same
    # STREAMS_LOCK section — BEFORE it registers in ACTIVE_RUNS. In that window a
    # same-session live STREAMS entry means a turn is already (or about to be)
    # active, so it must count here: otherwise a sibling async-delegation
    # completion would pass the busy pre-check, reserve the per-origin
    # admission, claim, and then 409 against the already-published stream —
    # burning the finite delivery-attempt budget on every retry round. The
    # worker's teardown finally pops STREAMS (and unregisters the stream owner)
    # before the turn-teardown idle-hook drain runs, so the just-ended turn
    # does not keep the session busy.
    from api import config as _cfg

    try:
        with _cfg.STREAMS_LOCK:
            live_stream_ids = list((_cfg.STREAMS or {}).keys())
        with _cfg.STREAM_SESSION_OWNERS_LOCK:
            stream_owners = dict(_cfg.STREAM_SESSION_OWNERS or {})
    except Exception:
        logger.debug("STREAMS active-turn check failed", exc_info=True)
        return False
    for _stream_id in live_stream_ids:
        if str(stream_owners.get(_stream_id) or "") != str(session_id or ""):
            continue
        # A registered stream is BUSY while it is still launching OR owned by a
        # live worker: membership alone is not liveness. The launch-phase claim
        # covers the publication window (upstream contract, #6959 gate) and this
        # pre-check only DEFERS a sibling completion — it never claims and never
        # spends a delivery attempt — so deferring on a launching stream is the
        # safe side. An entry left behind by a worker that died before admission
        # has no claim and no ACTIVE_RUNS row, though: counting it busy kept the
        # session looking active until the channel reaper's sweep collected the
        # orphan, deferring an otherwise idle session's async-delegation wakeup by
        # up to ``_REAPER_INTERVAL_SECS`` (greptile P2, 06-oct). Ask the ONE
        # shared orphan predicate instead of reading membership here. This loop
        # already runs outside STREAMS_LOCK (both registries were snapshotted
        # above), so the locking wrapper is the right entry point; the chat/start
        # orphan path and the reaper keep their own responsibilities.
        if not _cfg.is_orphaned_stream(_stream_id):
            return True
    return False


def _start_server_side_wakeup_turn(
    session_id: str,
    wakeup_prompt: str,
    *,
    process_id: str = "",
    retry_attempt: int = 0,
    consumed_claimed_by_dispatch: bool = False,
) -> None:
    """Start an agent turn server-side for a process_complete wakeup (Option Z).

    Runs on a short-lived daemon thread so the drain loop NEVER blocks:
    ``start_session_turn`` itself spawns the agent worker thread, but does
    synchronous session-load / workspace / model resolution first, which must
    not stall the single drain thread shared by every WebUI session.

    ``retry_attempt`` is the per-delivery attempt marker from the bounded
    retry timer. It is forwarded to ``start_session_turn`` and from there into
    the launch-abort cleanup, so a launch failure on this already-retried
    attempt keeps the prompt queued WITHOUT scheduling another retry
    (#7680 CORE).

    ``consumed_claimed_by_dispatch`` is carried into every re-defer below AND
    into ``start_session_turn``: the idle branch of ``_process_one`` claims the
    shared registry consumed key before this dispatch (transport dedupe for the
    A/B contract). A rejected start must stay retryable, so the re-deferred
    entry remembers that the key was claimed by our own dispatch rather than by
    an agent read (#8363 review). The launch-abort re-arm inside
    ``_start_chat_stream_for_session`` gets the same provenance; without it, a
    retry timer that fires before this abort's exception reaches the handler
    below drains an untagged entry, reads the dispatch's own claim as an agent
    read, and drops the only retry (#8363 review, stalled-unwind ordering).

    This is the ONLY caller that opts into the deferred-wakeup re-arm
    (``rearm_deferred_wakeup=True``): an async-delegation completion starts its
    turn with the same ``source="process_wakeup"`` but owns a durable
    claim/retry, so re-arming for it too would deliver one completion twice
    (#7680 CORE, maintainer 2026-10-01).

    Concurrency + idempotency are enforced by the layers below, not here:
      - ``start_session_turn`` → ``_start_chat_stream_for_session`` serializes
        on the per-session agent lock and returns ``_status=409`` if a turn is
        already active. A human ``/api/chat/start`` racing this wakeup wins
        (one starts, the other 409s). On 409 we re-queue the prompt via
        ``record_deferred_wakeup`` (see below) so the racing turn's own
        teardown idle-hook — or PR #2279's next-turn drain — redelivers it.
      - ``BG_TASK_COMPLETE_EVENTS_SEEN`` already deduped this process_id in
        ``_process_one`` before we were called, so a process wakes at most once.

    Why re-queue on 409 instead of trusting the PENDING marker: this helper is
    called from two sites. The idle branch of ``_process_one`` leaves the
    PENDING_BG_TASK_COMPLETIONS marker intact, but the teardown-hook caller
    ``drain_deferred_wakeups_for_session`` has ALREADY atomically claimed the
    deferred entry and discarded the marker before spawning this thread. So in
    the teardown path a 409 would otherwise lose the wakeup permanently —
    nothing is left to drain. Re-queuing here is uniformly correct: it is
    idempotent per ``process_id`` (``record_deferred_wakeup`` dedupes) and the
    claim in ``claim_deferred_wakeups`` is atomic, so re-queue can never cause
    a double delivery.
    """

    def _runner() -> None:
        try:
            from api.routes import start_session_turn

            resp = start_session_turn(
                session_id,
                wakeup_prompt,
                source="process_wakeup",
                process_id=process_id,
                retry_attempt=retry_attempt,
                rearm_deferred_wakeup=True,
                # Thread the transport-claim provenance into the launch-abort
                # re-arm (#8363 review). The one-shot retry timer can fire
                # before this abort's exception reaches our ``except`` below;
                # the drain it triggers must already see an entry tagged as
                # dispatch-claimed instead of reading it as an agent read.
                consumed_claimed_by_dispatch=consumed_claimed_by_dispatch,
            )
            status = int((resp or {}).get("_status", 200) or 200)
            if status == 404 and (resp or {}).get("error") == "Session not found":
                # Terminal, NOT retryable: the session was deleted while this
                # wakeup was in flight. Re-queuing the prompt here would
                # recreate DEFERRED_PROCESS_WAKEUPS[sid] with no expiry for a
                # session that no longer exists — an orphaned prompt that
                # survives until process restart. Drop any queued wakeup state
                # for the removed session (including a pre-existing entry from
                # before the deletion) and do NOT re-queue.
                discard_deferred_wakeups_for_session(session_id)
                logger.info(
                    "server-side wakeup dropped for deleted session %s "
                    "(404 session-not-found): queued wakeup state cleared",
                    session_id,
                )
            elif status == 409 and (resp or {}).get("error") == "process_wakeup_paused":
                logger.info(
                    "server-side wakeup suppressed for session %s: provider credential state is paused",
                    session_id,
                )
                # Deliberate suppression: re-queuing here would recreate the
                # same provider-unavailable 409 on every subsequent teardown,
                # so the prompt is intentionally dropped.
            elif status == 409:
                # Raced an active turn (e.g. a human /api/chat/start, or a
                # sibling deferred-wakeup thread). Re-defer this prompt so it
                # is delivered by the winning turn's teardown / next-turn drain
                # instead of being lost. The atomic claim in
                # ``claim_deferred_wakeups`` still guarantees exactly-once
                # delivery, and BG_TASK_COMPLETE_EVENTS_SEEN already deduped
                # this process_id, so re-recording cannot double-fire.
                if wakeup_prompt:
                    record_deferred_wakeup(
                        session_id,
                        process_id,
                        wakeup_prompt,
                        consumed_claimed_by_dispatch=consumed_claimed_by_dispatch,
                    )
                logger.debug(
                    "server-side wakeup raced an active turn for session %s; "
                    "re-deferred for redelivery on next teardown/turn",
                    session_id,
                )
            elif status >= 400:
                # The turn never started, and whoever called us
                # (``drain_deferred_wakeups_for_session``) already popped this
                # prompt from DEFERRED_PROCESS_WAKEUPS — so dropping it here
                # loses the wakeup permanently. Keep it queued so a later turn
                # teardown (or the next-turn drain) still delivers it. This is
                # the "launch-abort retry's own launch failed" case: the prompt
                # must survive, and it must NOT loop — the retry timer is
                # one-shot and nothing here reschedules it.
                if wakeup_prompt:
                    record_deferred_wakeup(
                        session_id,
                        process_id,
                        wakeup_prompt,
                        consumed_claimed_by_dispatch=consumed_claimed_by_dispatch,
                    )
                logger.warning(
                    "server-side wakeup failed for session %s: status=%s err=%r; "
                    "prompt kept queued for later delivery",
                    session_id,
                    status,
                    (resp or {}).get("error"),
                )
            else:
                logger.info(
                    "server-side wakeup turn started for session %s (stream_id=%s)",
                    session_id,
                    (resp or {}).get("stream_id"),
                )
        except Exception:
            # A launch that RAISED (worker-thread construction/``start()``
            # failure, session-load throw, model-resolution blow-up, …) is the
            # same loss case as a 5xx: the entry was already claimed, so
            # without a re-defer the prompt is gone with no retry. Re-defer it
            # — idempotent per process_id, atomic claim, no reschedule. (The
            # launch-abort re-arm inside ``start_session_turn`` handles the
            # narrower worker-start failure; this covers everything that
            # escapes before/around it.)
            if wakeup_prompt:
                record_deferred_wakeup(
                    session_id,
                    process_id,
                    wakeup_prompt,
                    consumed_claimed_by_dispatch=consumed_claimed_by_dispatch,
                )
            logger.warning(
                "server-side wakeup turn raised for session %s; prompt kept "
                "queued for later delivery",
                session_id,
                exc_info=True,
            )

    threading.Thread(
        target=_runner,
        name=f"hermes-webui-process-wakeup-{str(session_id)[:8]}",
        daemon=True,
    ).start()


def _drain_loop() -> None:
    try:
        from tools import process_registry as _pr_mod  # noqa: F401
        from tools.process_registry import process_registry
    except Exception as exc:
        logger.warning("bg_task_complete drain unavailable: %s", exc)
        return
    logger.info("bg_task_complete drain thread started")
    restore_durable_process_completions(process_registry)
    while not _DRAIN_STOP.is_set():
        # Read the queue defensively: a rebuilt/partially-initialized registry
        # may not expose ``completion_queue`` (mirrors streaming.py's
        # ``getattr(process_registry, 'completion_queue', None)`` guard). Direct
        # attribute access here would raise AttributeError, which the old broad
        # ``except Exception: continue`` swallowed silently and re-tried with no
        # backoff — a 100%-CPU tight loop. Back off on the stop event instead.
        q = getattr(process_registry, "completion_queue", None)
        if q is None:
            _DRAIN_STOP.wait(1.0)
            continue
        try:
            evt = q.get(timeout=1.0)
        except queue.Empty:
            # Nothing to drain this second — re-check the stop flag and loop.
            continue
        except Exception:
            # Unexpected queue failure: log it (not silent) and back off on the
            # stop event so a persistent error can't spin the thread hot.
            logger.warning(
                "bg_task_complete drain queue read failed", exc_info=True
            )
            _DRAIN_STOP.wait(1.0)
            continue
        if not isinstance(evt, dict):
            continue
        try:
            _process_one(evt)
        except Exception:
            logger.warning("bg_task_complete event handling failed", exc_info=True)


def recover_processes_for_webui(process_registry=None, get_session_fn=None) -> int:
    """Recover core background processes and restore WebUI routing metadata.

    The core gateway performs this during gateway startup, but this WebUI host
    previously started only the queue drain. That left checkpointed processes
    invisible after a WebUI restart.
    """
    global _PROCESS_CHECKPOINT_RECOVERED, _PROCESS_RECOVERY_DONE
    if process_registry is None:
        try:
            from tools.process_registry import process_registry
        except ImportError:
            # Hermes Agent is optional in isolated WebUI/test environments.
            # The drain loop already treats a missing registry as unavailable;
            # startup recovery must preserve that fail-soft contract.
            logger.debug("process recovery unavailable: Hermes Agent is not installed")
            return 0
    if get_session_fn is None:
        from api.models import get_session as get_session_fn

    with _PROCESS_RECOVERY_LOCK:
        if _PROCESS_RECOVERY_DONE:
            return 0

        recovered = 0
        if not _PROCESS_CHECKPOINT_RECOVERED:
            recovered = process_registry.recover_from_checkpoint()
            _PROCESS_CHECKPOINT_RECOVERED = True

        for row in process_registry.list_sessions():
            process_id = str(row.get("session_id") or "")
            if not process_id:
                continue
            try:
                proc_session = process_registry.get(process_id)
                session_key = str(getattr(proc_session, "session_key", "") or "")
                if not session_key:
                    continue
                # The session resolver (``api.models._resolve_session_once``)
                # raises ``KeyError(sid)`` for a missing session — that is its
                # documented contract for the "owner gone" outcome, not a
                # fault. Treat it identically to a ``None`` return: skip the
                # process without logging, and let a neighbouring live
                # process still rebind. The narrow ``except KeyError`` lives
                # INSIDE the outer try so an unrelated ``KeyError`` from
                # ``process_registry.get()`` (or any routing-index work) still
                # surfaces in the existing warning path.
                try:
                    resolved = get_session_fn(session_key, metadata_only=True)
                except KeyError:
                    continue
                if resolved is None:
                    continue
            except Exception:
                logger.warning(
                    "Could not resolve recovered WebUI process %r",
                    process_id,
                    exc_info=True,
                )
                continue
            register_process_session(session_key, session_key)
        _PROCESS_RECOVERY_DONE = True
        if recovered:
            logger.info("Recovered %d background process(es) for WebUI", recovered)
        return recovered


def register_process_session(session_key: str, session_id: str) -> None:
    """Bind a process-registry session_key to a WebUI session_id.

    Called at chat-start time, before the agent thread spawns any background
    processes. The same ``session_key`` is exported to the child via
    ``HERMES_SESSION_KEY`` (already done by streaming.py), so when the child
    pushes onto ``completion_queue`` it carries the key we registered.
    """
    if not session_key or not session_id:
        return
    from api import config as _cfg

    with _cfg.PROCESS_SESSION_INDEX_LOCK:
        _cfg.PROCESS_SESSION_INDEX[str(session_key)] = str(session_id)


def unregister_process_session(session_key: str) -> None:
    if not session_key:
        return
    from api import config as _cfg

    with _cfg.PROCESS_SESSION_INDEX_LOCK:
        _cfg.PROCESS_SESSION_INDEX.pop(str(session_key), None)


def forget_bg_task_completion_dedup(session_id: str) -> None:
    """Drop a session's ``BG_TASK_COMPLETE_EVENTS_SEEN`` entry.

    Called on session deletion so a session deleted while a completion is still
    pending (undelivered) — which the reaper's delivery-gated sweep deliberately
    keeps — can't leak its dedup set forever. Safe for unknown ids (no-op).
    """
    if not session_id:
        return
    from api import config as _cfg

    with _cfg.BG_TASK_COMPLETE_EVENTS_SEEN_LOCK:
        _cfg.BG_TASK_COMPLETE_EVENTS_SEEN.pop(str(session_id), None)


def start_drain_thread() -> bool:
    """Start the background drain thread idempotently. Returns True on first start."""
    global _DRAIN_THREAD
    with _THREAD_LIFECYCLE_LOCK:
        if _DRAIN_THREAD is not None and _DRAIN_THREAD.is_alive():
            return False
        try:
            recover_processes_for_webui()
        except Exception:
            # Recovery is best-effort. A corrupt checkpoint or transient I/O
            # error must not disable notifications for newly spawned tasks.
            logger.warning("background process recovery failed", exc_info=True)
        _DRAIN_STOP.clear()
        _DRAIN_THREAD = threading.Thread(
            target=_drain_loop,
            name="hermes-webui-bg-task-complete-drain",
            daemon=True,
        )
        _DRAIN_THREAD.start()
        return True


def stop_drain_thread(timeout: float = 2.0) -> None:
    _DRAIN_STOP.set()
    th = _DRAIN_THREAD
    if th is not None and th.is_alive():
        th.join(timeout=timeout)
