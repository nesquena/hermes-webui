"""Subscribe-recovery turn pairing for the session live-view stream (#9563).

The per-session SSE on-subscribe self-heal replays a synthetic
``server_turn_started`` so a tab that missed the fire-and-forget fan-out can
re-attach its live renderer. Building that frame used to take ``stream_id``
from one lookup (``ACTIVE_RUNS``) and ``pending_started_at`` from a *separate*
``get_session`` read. A server turn can end and its successor be admitted
between those two reads, so the replayed frame paired turn A's ``stream_id``
with turn B's ``pending_started_at``.

These tests model that turn boundary deterministically (no live server): the
session record reflects the successor while the live-registry read still names
the previous turn. The correct behaviour is to emit no recovery frame at all
and let the existing completed-during-gap ``session-updated`` branch run.
"""

from __future__ import annotations

import io
import json
import queue
import threading
from types import SimpleNamespace
from urllib.parse import urlparse

import api.background_process as background_process
import api.config as config
import api.routes as routes


class _Writer:
    def __init__(self) -> None:
        self.body = bytearray()
        self.first_write = threading.Event()

    def write(self, data: bytes) -> int:
        self.body.extend(data)
        self.first_write.set()
        return len(data)

    def flush(self) -> None:
        pass


class _FakeHandler:
    def __init__(self) -> None:
        self.status = None
        self.sent_headers: list[tuple[str, str]] = []
        self.headers: dict[str, str] = {}
        self.wfile = _Writer()
        self.rfile = io.BytesIO()
        self.close_connection = False

    def send_response(self, status: int) -> None:
        self.status = status

    def send_header(self, name: str, value: str) -> None:
        self.sent_headers.append((name, value))

    def end_headers(self) -> None:
        pass


class _FakeChannel:
    def __init__(self) -> None:
        self.unsubscribed: list[queue.Queue] = []

    def unsubscribe(self, sub: queue.Queue) -> None:
        self.unsubscribed.append(sub)

    def note_subscriber_write_ok(self, _q: queue.Queue) -> None:
        pass


def _short_lease(monkeypatch) -> None:
    monkeypatch.setattr(routes, "_SSE_SUBSCRIBER_LEASE_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(routes, "_SSE_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(routes, "_sse_set_write_deadline", lambda handler: None)


def _run_bounded(target, *, timeout: float = 0.9) -> None:
    finished = threading.Event()
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            target()
        except BaseException as exc:  # surfaced on the test thread below
            errors.append(exc)
        finally:
            finished.set()

    threading.Thread(target=worker, daemon=True).start()
    assert finished.wait(timeout), "session-stream handler outlived its subscriber lease"
    assert not errors, errors


def _run_stream(monkeypatch, sid: str, query: str = ""):
    _short_lease(monkeypatch)
    channel = _FakeChannel()
    q: queue.Queue = queue.Queue()
    monkeypatch.setattr(
        background_process,
        "subscribe_to_session_channel",
        lambda _sid, maxsize=64, after_event_id=None: (channel, q),
    )
    handler = _FakeHandler()
    suffix = f"&{query}" if query else ""
    _run_bounded(
        lambda: routes._handle_session_sse_stream(
            handler,
            urlparse(f"http://example.test/api/session/stream?session_id={sid}{suffix}"),
        )
    )
    return handler, channel


def _events(body: bytes) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in bytes(body).split(b"\n\n"):
        event = None
        data = None
        for line in block.splitlines():
            if line.startswith(b"event: "):
                event = line[len(b"event: "):].decode("utf-8")
            elif line.startswith(b"data: "):
                data = json.loads(line[len(b"data: "):].decode("utf-8"))
        if event is not None:
            events.append((event, data or {}))
    return events


def _server_turn_started(events):
    return [data for event, data in events if event == "server_turn_started"]


def _session_updated(events):
    return [data for event, data in events if event == "session-updated"]


def _patch_session(monkeypatch, session) -> None:
    monkeypatch.setattr(
        routes,
        "get_session",
        lambda _sid, metadata_only=False: session,
    )


def _patch_live(monkeypatch, stream_id) -> None:
    monkeypatch.setattr(
        background_process,
        "active_stream_id_for_session",
        lambda _sid: stream_id,
    )


def _patch_gap_counts(monkeypatch, persisted: int = 2) -> None:
    monkeypatch.setattr(
        background_process,
        "persisted_message_count_for_session",
        lambda _sid: persisted,
    )
    monkeypatch.setattr(
        background_process,
        "should_emit_session_updated",
        lambda known, current: current is not None and current > known,
    )


def test_coherent_snapshot_emits_one_server_turn_started(monkeypatch):
    """(a) A coherent snapshot emits exactly one frame with the SAME turn's pair."""
    _patch_session(
        monkeypatch,
        SimpleNamespace(active_stream_id="stream-A", pending_started_at=111.0),
    )
    _patch_live(monkeypatch, "stream-A")
    _patch_gap_counts(monkeypatch)

    handler, _channel = _run_stream(monkeypatch, "s-coherent")

    frames = _server_turn_started(_events(handler.wfile.body))
    assert len(frames) == 1, frames
    assert frames[0]["session_id"] == "s-coherent"
    assert frames[0]["stream_id"] == "stream-A"
    assert frames[0]["pending_started_at"] == 111.0
    assert frames[0]["source"] == "subscribe_recovery"
    assert frames[0]["recovered"] is True
    assert _session_updated(_events(handler.wfile.body)) == []


def test_successor_admitted_between_reads_skips_recovery_frame(monkeypatch):
    """(b) A successor admitted between the reads must not be paired with A.

    ``stream-A`` was the live turn when recovery first looked; by the time it
    read ``pending_started_at`` the successor ``stream-B`` owned the session
    record. Pairing A's ``stream_id`` with B's ``pending_started_at`` is the
    defect. The recovery frame must be omitted and the completed-during-gap
    branch must emit ``session-updated`` instead.
    """

    class _CrossGeneration:
        """The live lookup still names A; the session record already moved to B."""

        def __init__(self) -> None:
            self.successor_admitted = False

        def live_stream(self, _sid: str):
            return "stream-A"

        def session(self, _sid: str, metadata_only: bool = False):
            self.successor_admitted = True
            return SimpleNamespace(
                active_stream_id="stream-B",
                pending_started_at=222.0,
            )

    store = _CrossGeneration()
    monkeypatch.setattr(routes, "get_session", store.session)
    monkeypatch.setattr(
        background_process, "active_stream_id_for_session", store.live_stream
    )
    _patch_gap_counts(monkeypatch)

    handler, _channel = _run_stream(monkeypatch, "s-gap", query="known_count=0")

    events = _events(handler.wfile.body)
    frames = _server_turn_started(events)
    assert frames == [], (
        "subscribe recovery emitted a server_turn_started across a turn "
        f"boundary (stream-A paired with the successor's pending state): {frames}"
    )
    updated = _session_updated(events)
    assert len(updated) == 1, events
    assert updated[0]["message_count"] == 2
    assert store.successor_admitted is True


def test_no_live_stream_still_falls_back_to_gap_branch(monkeypatch):
    """(c) An empty live lookup keeps today's completed-during-gap behaviour."""
    _patch_session(
        monkeypatch,
        SimpleNamespace(active_stream_id=None, pending_started_at=None),
    )
    _patch_live(monkeypatch, None)
    _patch_gap_counts(monkeypatch)

    handler, _channel = _run_stream(monkeypatch, "s-finished", query="known_count=0")

    events = _events(handler.wfile.body)
    assert _server_turn_started(events) == []
    updated = _session_updated(events)
    assert len(updated) == 1, events
    assert updated[0]["message_count"] == 2


def test_recovery_does_not_start_or_cancel_a_turn(monkeypatch):
    """(d) The recovery path only reads and emits: no turn start/cancel/save."""
    saved: list[int] = []
    session = SimpleNamespace(
        active_stream_id="stream-A",
        pending_started_at=333.0,
        save=lambda: saved.append(1),
    )
    _patch_session(monkeypatch, session)
    _patch_live(monkeypatch, "stream-A")
    _patch_gap_counts(monkeypatch)
    monkeypatch.setattr(
        routes,
        "start_session_turn",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("recovery started a turn")),
    )

    active_before = set(config.ACTIVE_RUNS)
    cancel_before = set(config.CANCEL_FLAGS)

    handler, _channel = _run_stream(monkeypatch, "s-readonly")

    assert len(_server_turn_started(_events(handler.wfile.body))) == 1
    assert saved == []
    assert set(config.ACTIVE_RUNS) == active_before
    assert set(config.CANCEL_FLAGS) == cancel_before


def test_subscribe_recovery_never_waits_for_a_held_session_lock(monkeypatch):
    """(e) A busy per-session agent lock must not stall the subscription.

    The agent lock is held by a live worker across slow work (the
    returned-error credential retry runs the provider call under it, and the
    periodic checkpoint writes the sidecar under it). The (re)subscribing SSE
    handler runs on a request thread with a subscriber lease, so waiting on
    that lock stalls the subscription past its lease. The handler must stay
    responsive; without the lock the recovery cannot prove one turn's pair,
    so no mixed frame may be emitted (the pre-#9563 read is unlocked and
    emits the frame from the session stub).
    """
    _patch_session(
        monkeypatch,
        SimpleNamespace(active_stream_id="stream-A", pending_started_at=111.0),
    )
    _patch_live(monkeypatch, "stream-A")
    _patch_gap_counts(monkeypatch)

    held = config._get_session_agent_lock("s-busy-lock")
    assert held.acquire(blocking=False), "fixture lock already held"
    try:
        handler, _channel = _run_stream(monkeypatch, "s-busy-lock")
    finally:
        held.release()

    events = _events(handler.wfile.body)
    assert events and events[0][0] == "initial"
    # Any recovery frame that is emitted must carry one turn's own pair; the
    # fail-closed omission is also acceptable while the lock is held.
    for frame in _server_turn_started(events):
        assert frame["stream_id"] == "stream-A"
        assert frame["pending_started_at"] == 111.0
