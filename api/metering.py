"""
Hermes Web UI -- Streaming performance metering.

Tracks Tokens Per Second (TPS) across active WebUI streams.  Metering data is
emitted via SSE events so a streaming assistant message can update its own
header while the turn is running.

Architecture
────────────
Each streaming session is tracked independently.  TPS per stream is:

    stream_tps = (stream_delta_events * tokens_per_delta) / generation_span_seconds

``generation_span_seconds`` is the SUM of the spans during which the model was
actually emitting deltas -- first delta to last delta of each model API call.
Time the turn spends executing tools (``pause()``) and waiting for the next
call's first token is not part of the denominator, so a tool-heavy turn does not
drag the live number toward zero.

``tokens_per_delta`` is NOT assumed to be 1.  Providers batch several tokens into
one SSE delta (4-16 characters per chunk is common through gateways), so
counting delta events as tokens under-reports by the batch factor -- and the
ratio differs per model.  The meter learns it per model from the authoritative
``completion_tokens`` the turn reports at settlement (``record_calibration``)
and reports ``tps_calibrated`` so consumers can withhold a reading until a real
ratio is known instead of presenting the raw delta rate as tokens.

The settled per-turn value (``settle_turn_tps``) uses the turn's OWN completion
tokens -- not the agent's cumulative session counter, which keeps growing
across the turns of a cached agent -- over the same generation span, so it is
the model's generation speed for that turn rather than a figure inflated by
earlier turns or deflated by tool time.

For HIGH/LOW tracking, every stats snapshot records the current global tps
(only when > 0 -- idle periods are skipped) into a rolling 60-minute history.
The max/min of that history gives the peak throughput observed over the past hour.

The ticker in streaming.py calls get_interval() -- it returns 1.0 when streams
are actively receiving output deltas so message headers update at 1 Hz, and 10.0
when idle so the ticker exits and no idle readings are emitted.

Usage from api/streaming.py
─────────────────────────────
  from api.metering import meter, settle_turn_tps

  meter().begin_session(stream_id, model_key=model)   # stream starts
  meter().record_token(stream_id, running_output_deltas)
  meter().record_reasoning(stream_id, running_reasoning_deltas)
  meter().pause(stream_id)                            # a tool starts executing
  ...
  span = meter().generation_span(stream_id)           # at settlement
  meter().record_calibration(model_key, turn_completion_tokens, delta_events)

The SSE `metering` event payload:
  {
    "tps": 47.3,              # omitted/null until a calibrated reading exists
    "tps_available": true,    # frontend must hide TPS when false
    "tps_calibrated": true,   # false = no tokens-per-delta ratio for this model yet
    "estimated": false,       # never show byte/character-size estimates
    "high": 52.1,
    "low":  31.4,
    "active": 1,
  }
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass

_HOUR_SECS = 3600.0   # rolling window for HIGH/LOW tracking
_STALE_SECS = 60.0    # consider a session inactive after this (unless paused mid-turn)

# Tokens-per-delta learning: exponential moving average over settled turns, with
# sanity bounds so one malformed usage report cannot poison every later reading.
_CALIBRATION_ALPHA = 0.5
_MIN_TOKENS_PER_DELTA = 0.1
_MAX_TOKENS_PER_DELTA = 50.0
_MAX_CALIBRATED_MODELS = 256


@dataclass
class _SessionMeter:
    output_tokens: int = 0
    reasoning_tokens: int = 0
    first_token_ts: float = 0.0   # time.monotonic() of first token received
    last_token_ts: float = 0.0    # time.monotonic() of last token received
    pending_started_at: float | None = None
    ttft_ms: int | None = None
    model_key: str | None = None
    span_start_ts: float = 0.0    # first delta of the CURRENT generation span
    generation_span_seconds: float = 0.0   # sum of closed generation spans
    paused: bool = False          # a tool is executing; no model deltas expected

    def total_tokens(self) -> int:
        return self.output_tokens + self.reasoning_tokens

    def generation_span(self) -> float:
        """Seconds during which the model was emitting deltas (closed + open span)."""
        open_span = 0.0
        if self.span_start_ts > 0.0 and self.last_token_ts > self.span_start_ts:
            open_span = self.last_token_ts - self.span_start_ts
        return max(0.0, self.generation_span_seconds + open_span)

    def tps(self, tokens_per_delta: float | None = None) -> float | None:
        """Delta events (scaled to tokens when calibrated) per generation second."""
        span = self.generation_span()
        if span <= 0.0:
            return None
        return (self.total_tokens() * (tokens_per_delta or 1.0)) / span


def settle_turn_tps(
    turn_output_tokens: int | None,
    generation_span_seconds: float | None,
    turn_duration_seconds: float | None,
) -> float | None:
    """Tokens-per-second for a finished turn.

    Primary: this turn's completion tokens over the summed spans in which the
    model was emitting deltas -- generation speed, independent of how many tool
    calls or model round-trips the turn needed and of earlier turns.

    Fallback (``generation_span_seconds`` unusable -- a backend that streams no
    live deltas): the turn's tokens over its whole wall-clock duration, which is
    end-to-end throughput rather than generation speed.
    """
    tokens = float(turn_output_tokens or 0)
    if tokens <= 0.0:
        return None
    if generation_span_seconds and generation_span_seconds > 0.0:
        return round(tokens / float(generation_span_seconds), 1)
    if turn_duration_seconds and float(turn_duration_seconds) > 0.0:
        return round(tokens / float(turn_duration_seconds), 1)
    return None


class GlobalMeter:
    """Thread-safe global streaming meter.

    Tracks per-session TPS, averages them for a global tps, and maintains a
    60-minute rolling history of global tps snapshots for HIGH/LOW reporting.
    """

    __slots__ = (
        '_lock',
        '_sessions',          # stream_id -> _SessionMeter
        '_readings',          # [(monotonic_ts, tps), ...] rolling 60-minute history
        '_window_start',      # monotonic ts of current window
        '_tokens_per_delta',  # model_key -> learned tokens per delta event
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, _SessionMeter] = {}
        self._readings: list[tuple[float, float]] = []
        self._window_start: float = time.monotonic()
        self._tokens_per_delta: dict[str, float] = {}

    # ── Public API ────────────────────────────────────────────────────────────

    def begin_session(self, stream_id: str, model_key: str | None = None) -> None:
        with self._lock:
            self._sessions[stream_id] = _SessionMeter(
                model_key=str(model_key) if model_key else None
            )

    def set_pending_started_at(self, stream_id: str, pending_started_at) -> None:
        try:
            value = float(pending_started_at)
        except (TypeError, ValueError):
            return
        if not math.isfinite(value) or value <= 0:
            return
        with self._lock:
            session = self._sessions.get(stream_id)
            if session is not None:
                session.pending_started_at = value

    def get_interval(self) -> float:
        """Return 1.0 when sessions are actively receiving tokens, 10.0 when idle.

        Used by the streaming ticker to run at 1 Hz during work and exit when
        there is nothing to measure.
        """
        now = time.monotonic()
        with self._lock:
            # Only count sessions that have received at least one token recently.
            active_sids = {
                sid for sid, s in self._sessions.items()
                if s.first_token_ts > 0 and (now - s.last_token_ts) <= _STALE_SECS
            }
            return 1.0 if active_sids else 10.0

    def record_token(self, stream_id: str, running_output_tokens: int) -> None:
        now = time.monotonic()
        with self._lock:
            s = self._sessions.get(stream_id)
            if s is None:
                return
            if s.first_token_ts == 0.0:
                s.first_token_ts = now
            self._touch(s, now)
            s.output_tokens = running_output_tokens
            if s.ttft_ms is None and s.pending_started_at is not None:
                s.ttft_ms = max(0, round((time.time() - s.pending_started_at) * 1000))

    def record_reasoning(self, stream_id: str, running_reasoning_tokens: int) -> None:
        now = time.monotonic()
        with self._lock:
            s = self._sessions.get(stream_id)
            if s is None:
                return
            if s.first_token_ts == 0.0:
                s.first_token_ts = now
            self._touch(s, now)
            s.reasoning_tokens = running_reasoning_tokens

    def pause(self, stream_id: str) -> None:
        """Close the current generation span: the model stopped emitting and the
        turn is now doing something else (executing a tool).  The next delta opens
        a new span, so the gap never enters the TPS denominator."""
        with self._lock:
            s = self._sessions.get(stream_id)
            if s is None or s.paused:
                return
            self._close_span(s)
            s.paused = True

    def generation_span(self, stream_id: str) -> float:
        """Generation seconds accumulated for ``stream_id`` so far (0 if unknown)."""
        with self._lock:
            s = self._sessions.get(stream_id)
            return s.generation_span() if s is not None else 0.0

    def record_calibration(
        self, model_key: str | None, completion_tokens: int, delta_events: int,
    ) -> None:
        """Learn tokens-per-delta for ``model_key`` from a settled turn.

        ``completion_tokens`` is the provider-reported count for THAT turn and
        ``delta_events`` the number of content+reasoning deltas streamed during
        it; their ratio is the batch factor the live reading was missing."""
        if not model_key or delta_events <= 0 or completion_tokens <= 0:
            return
        observed = float(completion_tokens) / float(delta_events)
        if not math.isfinite(observed) or observed <= 0.0:
            return
        key = str(model_key)
        with self._lock:
            previous = self._tokens_per_delta.get(key)
            if previous is None:
                if len(self._tokens_per_delta) >= _MAX_CALIBRATED_MODELS:
                    self._tokens_per_delta.pop(next(iter(self._tokens_per_delta)))
                learned = observed
            else:
                learned = previous + _CALIBRATION_ALPHA * (observed - previous)
            self._tokens_per_delta[key] = min(
                max(learned, _MIN_TOKENS_PER_DELTA), _MAX_TOKENS_PER_DELTA
            )

    def tokens_per_delta(self, model_key: str | None) -> float | None:
        if not model_key:
            return None
        with self._lock:
            return self._tokens_per_delta.get(str(model_key))

    def end_session(self, stream_id: str, final_output_tokens: int, input_tokens: int = 0) -> None:
        with self._lock:
            self._sessions.pop(stream_id, None)

    def get_ttft_ms(self, stream_id: str) -> int | None:
        with self._lock:
            session = self._sessions.get(stream_id)
            return session.ttft_ms if session is not None else None

    def get_stats(self, stream_id: str | None = None) -> dict:
        now = time.monotonic()
        with self._lock:
            # Prune stale sessions.  A paused session (tool executing mid-turn) is
            # expected to stay silent for as long as the tool runs, and its
            # owner pops it at settlement, so it is not stale.
            stale = [
                sid for sid, s in self._sessions.items()
                if s.first_token_ts > 0 and not s.paused
                and (now - s.last_token_ts) > _STALE_SECS
            ]
            for sid in stale:
                self._sessions.pop(sid, None)

            # Reset window if everything went stale
            if not self._sessions:
                self._window_start = now

            # Compute global tps: average only streams with a real reading.  A
            # stream whose model has no tokens-per-delta ratio yet yields no
            # reading: the UI hides TPS rather than presenting the raw delta
            # rate as tokens.
            active = [s for s in self._sessions.values() if s.first_token_ts > 0]
            readings = []
            for s in active:
                if s.model_key is None:
                    # Keyless caller: no model to learn a ratio for. Report the
                    # raw delta rate, flagged uncalibrated, as before.
                    ratio, calibrated = 1.0, False
                else:
                    ratio = self._tokens_per_delta.get(s.model_key)
                    if ratio is None:
                        # No tokens-per-delta known for this model yet: the raw
                        # delta rate must not pass as tokens/second.
                        continue
                    calibrated = True
                value = s.tps(ratio)
                if value is not None and value > 0:
                    readings.append((value, calibrated))
            active_tps = [v for v, _ in readings]
            if active_tps:
                global_tps = sum(active_tps) / len(active_tps)
            else:
                global_tps = None

            # Prune readings older than 1 hour
            cutoff = now - _HOUR_SECS
            self._readings = [(ts, v) for ts, v in self._readings if ts > cutoff]

            # Only record this snapshot for HIGH/LOW if there is active work.
            # This prevents idle periods from flooding the history and keeps
            # HIGH/LOW meaningful for the past hour of actual throughput.
            if global_tps is not None and global_tps > 0:
                self._readings.append((now, global_tps))

            # HIGH/LOW from the past hour (skip near-zero idle readings)
            active_readings = [v for _, v in self._readings if v >= 1.0]
            high = max(active_readings) if active_readings else 0.0
            low = min(active_readings) if active_readings else 0.0

            stats = {
                'tps': round(global_tps, 1) if global_tps is not None else None,
                'tps_available': global_tps is not None,
                'tps_calibrated': bool(readings) and all(c for _, c in readings),
                'estimated': False,
                'high': round(high, 1) if high else None,
                'low': round(low, 1) if low else None,
                'active': len(self._sessions),
            }
            if stream_id is not None:
                session = self._sessions.get(stream_id)
                if session is not None and session.ttft_ms is not None:
                    stats['ttft_ms'] = session.ttft_ms
            return stats

    # ── Internals (caller holds the lock) ─────────────────────────────────────

    @staticmethod
    def _touch(s: _SessionMeter, now: float) -> None:
        """Record a delta arrival: open a span on the first delta (or the first
        delta after a pause), then advance the span end."""
        if s.span_start_ts == 0.0 or s.paused:
            s.span_start_ts = now
            s.paused = False
        s.last_token_ts = now

    @staticmethod
    def _close_span(s: _SessionMeter) -> None:
        if s.span_start_ts > 0.0 and s.last_token_ts > s.span_start_ts:
            s.generation_span_seconds += s.last_token_ts - s.span_start_ts
        s.span_start_ts = 0.0


# ── Module-level singleton ─────────────────────────────────────────────────────

_meter = GlobalMeter()


def meter() -> GlobalMeter:
    return _meter
