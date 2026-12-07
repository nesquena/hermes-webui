"""
Hermes Web UI -- Streaming performance metering.

Tracks Tokens Per Second (TPS) across active WebUI streams.  Metering data is
emitted via SSE events so a streaming assistant message can update its own
header while the turn is running.

Architecture
────────────
Each streaming session is tracked independently.  While the model streams,
the live value is a calibrated estimate built from ONE API-call window:

    live_tps = window_tokens / window_seconds

The window is the API call that is currently streaming: its own deltas paired
with its own elapsed time.  A window that is too short -- or too thinly
sampled to form a span -- publishes NO reading instead of a guess, because a
collapsed denominator turned two deltas one millisecond apart into a
100k+ t/s artefact.  Reasoning and content use independent tokens-per-delta
ratios.  During tool execution only global telemetry receives the exact rate
of the last completed API call.  The per-stream header hides its live chip.

The settled per-turn value is authoritative and uses the turn's OWN completion
tokens over full generation spans -- each API call's first delta through API
completion, including unstreamed tool-argument tails.  Tool execution and the
next call's first-token wait remain outside the denominator.

For HIGH/LOW tracking, every stats snapshot records the current global tps
(only when > 0 -- idle periods are skipped) into a rolling 60-minute history.
The max/min of that history gives the peak throughput observed over the past hour.

The ticker in streaming.py calls get_interval() -- it returns 1.0 when streams
are actively receiving output deltas so message headers update at 1 Hz, and 10.0
when idle so the ticker exits and no idle readings are emitted.

Usage from api/streaming.py
────────────────────────────
  from api.metering import meter, settle_turn_tps

  meter().begin_session(stream_id, model_key=model)   # stream starts
  meter().set_calibration_scope(stream_id, resolved_model, resolved_base_url)
  meter().record_token(stream_id, running_output_deltas)
  meter().record_reasoning(stream_id, running_reasoning_deltas)
  meter().pause(stream_id)                            # a tool starts executing
  ...
  meter().finish_generation(stream_id)               # final API call completed
  span = meter().generation_span(stream_id)           # at settlement
  meter().record_calibration(
      model_key, turn_completion_tokens, total_deltas, route_key=route,
      has_tool_calls=bool(tool_calls), reasoning_tokens=turn_reasoning_tokens,
      reasoning_deltas=reasoning_deltas, content_deltas=content_deltas,
  )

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

import hashlib
import json
import math
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from statistics import median

_HOUR_SECS = 3600.0   # rolling window for HIGH/LOW tracking
_STALE_SECS = 60.0    # consider a session inactive after this (unless paused mid-turn)

# Calibration samples are tokens per streamed delta, not tokens per character.
# The wide sanity band rejects impossible reports; the median/MAD gate below
# rejects turn-specific outliers once a stable history exists.
_MIN_TOKENS_PER_DELTA = 0.02
_MAX_CONTENT_TOKENS_PER_DELTA = 8.0
_MAX_REASONING_TOKENS_PER_DELTA = 128.0
_MAX_CALIBRATION_SAMPLES = 9
_MAX_CALIBRATED_MODELS = 256
_CALIBRATION_VERSION = 3

# A live reading is only published when the CURRENT API call's window can
# carry it.  Two deltas one millisecond apart are not a generation rate: the
# old session-cumulative numerator over that collapsed denominator produced
# 100k+ t/s artefacts.  There is deliberately NO upper bound on the value and
# NO upper bound on the window duration -- a genuinely fast call must still
# report its real rate, and a long call must not be clamped.
_MIN_LIVE_WINDOW_SECONDS = 0.25
_MIN_LIVE_WINDOW_DELTAS = 2


def _max_tokens_per_delta(kind: str) -> float:
    return _MAX_REASONING_TOKENS_PER_DELTA if kind == "reasoning" else _MAX_CONTENT_TOKENS_PER_DELTA


def _scope_key(model_key: str | None, route_key: str | None = None) -> str | None:
    if not model_key:
        return None
    # Model ids reach this function with inconsistent spelling: the runtime
    # observer binds the provider's original casing ("MiniMax-M2.7") while the
    # calibration sites read the lowercased identity tuple.  Normalizing here --
    # the single point BOTH learning and lookup pass through -- keeps one scope
    # per model, so a calibrated mixed-case model can actually show a reading.
    key = str(model_key).strip().lower()
    if not key:
        return None
    if not route_key:
        return key
    # Route URLs can contain private hostnames.  Persist only a stable digest.
    normalized_route = str(route_key).strip().rstrip('/')
    digest = hashlib.sha256(f"{key}\0{normalized_route}".encode("utf-8")).hexdigest()
    return f"route:{digest}"


@dataclass
class _SessionMeter:
    output_tokens: int = 0
    reasoning_tokens: int = 0
    first_token_ts: float = 0.0   # time.monotonic() of first token received
    last_token_ts: float = 0.0    # time.monotonic() of last token received
    pending_started_at: float | None = None
    ttft_ms: int | None = None
    model_key: str | None = None
    route_key: str | None = None
    span_start_ts: float = 0.0    # first delta of the CURRENT generation span
    generation_span_seconds: float = 0.0   # sum of closed generation spans
    phase: str | None = None              # reasoning | content | paused | complete
    exact_tps: float | None = None         # authoritative rate for the last completed API call
    paused: bool = False          # a tool is executing; no model deltas expected
    # Live-sampling window -- the API call that is streaming RIGHT NOW.  The
    # window's deltas and the window's elapsed time belong together: pairing
    # the window's time with a *previous* call's deltas is what produced
    # 100k+ t/s readings.
    window_start_ts: float = 0.0
    window_output_base: int = 0
    window_reasoning_base: int = 0

    def total_tokens(self) -> int:
        return self.output_tokens + self.reasoning_tokens

    def generation_span(self) -> float:
        """Seconds during which the model was emitting deltas (closed + open span)."""
        open_span = 0.0
        if self.span_start_ts > 0.0 and self.last_token_ts > self.span_start_ts:
            open_span = self.last_token_ts - self.span_start_ts
        return max(0.0, self.generation_span_seconds + open_span)

    def window_deltas(self) -> tuple[int, int]:
        """(content_deltas, reasoning_deltas) observed inside the current window."""
        content = max(0, self.output_tokens - self.window_output_base)
        reasoning = max(0, self.reasoning_tokens - self.window_reasoning_base)
        return content, reasoning

    def window_seconds(self) -> float:
        """Duration of the current window's generation span.

        Measured from the window's first delta to its last delta -- the same
        span the settled rate uses, and never clamped: a genuinely long call
        must report its real duration.
        """
        if self.window_start_ts <= 0.0:
            return 0.0
        if self.last_token_ts <= self.window_start_ts:
            return 0.0
        return self.last_token_ts - self.window_start_ts

    def live_tps(self, calibration: float | dict | None = None) -> float | None:
        """Tokens per second of the CURRENT API call's window.

        Reasoning and content use independent tokens-per-delta ratios.  Tool
        phases do not call this estimator; they expose only the exact rate to
        the global telemetry view.

        Returns ``None`` -- never a guess -- when the window cannot carry a
        reliable reading: too few deltas to form a span, or a span too short
        to be measured.
        """
        content_deltas, reasoning_deltas = self.window_deltas()
        total_deltas = content_deltas + reasoning_deltas
        if total_deltas < _MIN_LIVE_WINDOW_DELTAS:
            return None
        seconds = self.window_seconds()
        if seconds < _MIN_LIVE_WINDOW_SECONDS:
            return None
        if isinstance(calibration, dict):
            # A reasoning-ONLY window must not fall through to the blended
            # `total` ratio: one reasoning delta carries an order of magnitude
            # more tokens than one content delta (measured 24-39 vs 1-3), so
            # the blend would under-report a thinking phase by ~10x. Use the
            # reasoning ratio directly whenever the window has no content.
            _reasoning_ratio = calibration.get("reasoning")
            if content_deltas == 0 and reasoning_deltas > 0 and _reasoning_ratio is not None:
                tokens = reasoning_deltas * float(_reasoning_ratio)
            else:
                # Prefer the per-channel sum whenever every channel this window
                # actually observed has its own ratio.  A scope can keep a
                # `total` blend learned from a call whose usage omitted the
                # reasoning breakdown; applying that stale blend after accurate
                # channel ratios arrived makes a reasoning-heavy window drop by
                # an order of magnitude the moment content shows up.  `total`
                # stays the fallback for windows a channel ratio cannot serve.
                _needs_reasoning = reasoning_deltas > 0
                _needs_content = content_deltas > 0
                _channels_covered = (
                    (not _needs_reasoning or calibration.get("reasoning") is not None)
                    and (not _needs_content or calibration.get("content") is not None)
                )
                if _channels_covered and (_needs_reasoning or _needs_content):
                    tokens = 0.0
                    for count, name in (
                        (reasoning_deltas, "reasoning"),
                        (content_deltas, "content"),
                    ):
                        if count <= 0:
                            continue
                        ratio = calibration.get(name)
                        if ratio is None:
                            return None
                        tokens += count * float(ratio)
                elif calibration.get("total") is not None:
                    tokens = total_deltas * float(calibration["total"])
                else:
                    return None
        else:
            tokens = total_deltas * float(calibration or 1.0)
        if tokens <= 0.0:
            return None
        return tokens / seconds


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
        '_calibration',       # scope -> {reasoning/content/total: [samples]}
        '_calibration_rejected',  # scope -> kind -> recent agreeing outliers
        '_persistence_path',
    )

    def __init__(self, persistence_path: str | Path | None = None) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, _SessionMeter] = {}
        self._readings: list[tuple[float, float]] = []
        self._window_start = time.monotonic()
        self._calibration: OrderedDict[str, dict[str, list[float]]] = OrderedDict()
        self._calibration_rejected: dict[str, dict[str, list[float]]] = {}
        self._persistence_path = Path(persistence_path) if persistence_path else None
        if self._persistence_path is not None:
            self._load_calibration()

    # ── Public API ────────────────────────────────────────────────────────────

    def begin_session(self, stream_id: str, model_key: str | None = None) -> None:
        with self._lock:
            self._sessions[stream_id] = _SessionMeter(
                model_key=str(model_key) if model_key else None
            )

    def set_calibration_scope(
        self, stream_id: str, model_key: str | None, route_key: str | None = None,
    ) -> None:
        """Bind the resolved model/route before the first streamed delta."""
        with self._lock:
            session = self._sessions.get(stream_id)
            if session is not None:
                session.model_key = str(model_key) if model_key else None
                session.route_key = str(route_key) if route_key else None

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
            # Only the content phase publishes a live reading (see get_stats).
            s.phase = "content"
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
            # Reasoning now publishes a live reading too (see _live_reading),
            # so mark the phase explicitly. Content wins when both stream, so a
            # reasoning delta never downgrades an active content phase.
            if s.phase != "content":
                s.phase = "reasoning"

    def pause(self, stream_id: str) -> None:
        """Close the current generation span before tool execution.

        The span ends now, not at the last text delta: the tail can contain
        tool-call argument tokens that never reach the text callback.
        """
        now = time.monotonic()
        with self._lock:
            s = self._sessions.get(stream_id)
            if s is None or s.paused:
                return
            self._close_span(s, now)
            s.phase = "paused"
            s.paused = True

    def set_exact_tps(self, stream_id: str, value: float | None) -> None:
        """Publish the authoritative rate for the last completed API call."""
        with self._lock:
            session = self._sessions.get(stream_id)
            if session is not None:
                session.exact_tps = float(value) if value is not None and value > 0 else None

    def finish_generation(self, stream_id: str) -> None:
        """Close the final API call's generation span at turn settlement."""
        now = time.monotonic()
        with self._lock:
            s = self._sessions.get(stream_id)
            if s is None:
                return
            self._close_span(s, now)
            s.phase = "complete"
            s.paused = True

    def generation_span(self, stream_id: str) -> float:
        """Generation seconds accumulated for ``stream_id`` so far (0 if unknown)."""
        with self._lock:
            s = self._sessions.get(stream_id)
            return s.generation_span() if s is not None else 0.0

    def record_calibration(
        self,
        model_key: str | None,
        completion_tokens: int | None,
        delta_events: int | None,
        *,
        route_key: str | None = None,
        has_tool_calls: bool = False,
        reasoning_tokens: int | None = None,
        reasoning_deltas: int = 0,
        content_deltas: int = 0,
    ) -> None:
        """Learn robust tokens-per-delta ratios from one settled turn.

        Tool-call argument tokens are counted in ``completion_tokens`` but do
        not pass through text/reasoning callbacks.  Therefore a tool turn may
        teach an explicitly reported reasoning ratio, never a content/total
        ratio.  Pure-text turns teach separate channels when usage includes a
        reasoning breakdown; otherwise they teach the legacy total ratio.
        """
        scope = _scope_key(model_key, route_key)
        if scope is None:
            return
        total_deltas = int(reasoning_deltas or 0) + int(content_deltas or 0)
        if not total_deltas:
            total_deltas = int(delta_events or 0)
        completion = int(completion_tokens or 0)
        if completion <= 0 or total_deltas <= 0:
            return

        samples: list[tuple[str, float]] = []
        if has_tool_calls:
            if (
                reasoning_tokens is not None and int(reasoning_tokens) > 0
                and int(reasoning_deltas or 0) > 0
            ):
                samples.append(("reasoning", int(reasoning_tokens) / int(reasoning_deltas)))
        elif reasoning_tokens is not None and int(reasoning_tokens) > 0:
            reasoning_count = int(reasoning_deltas or 0)
            content_count = int(content_deltas or 0)
            if reasoning_count > 0:
                samples.append(("reasoning", int(reasoning_tokens) / reasoning_count))
            visible_tokens = completion - int(reasoning_tokens)
            if content_count > 0 and visible_tokens >= 0:
                samples.append(("content", visible_tokens / content_count))
        elif int(reasoning_deltas or 0) > 0:
            # Usage omitted the reasoning breakdown: only a total ratio is safe.
            samples.append(("total", completion / total_deltas))
        elif int(content_deltas or 0) > 0:
            samples.append(("content", completion / int(content_deltas)))
        else:
            samples.append(("total", completion / total_deltas))

        with self._lock:
            changed = False
            for kind, observed in samples:
                if self._accept_sample(scope, kind, observed):
                    changed = True
            if changed:
                self._trim_calibration_locked()
                self._save_calibration_locked()

    def calibration_ratios(
        self, model_key: str | None, route_key: str | None = None,
    ) -> dict[str, float | None]:
        scope = _scope_key(model_key, route_key)
        with self._lock:
            groups = self._calibration.get(scope, {}) if scope else {}
            if scope in self._calibration:
                self._calibration.move_to_end(scope)
            return {
                kind: (round(float(median(groups[kind])), 6) if groups.get(kind) else None)
                for kind in ("reasoning", "content", "total")
            }

    def tokens_per_delta(
        self, model_key: str | None, route_key: str | None = None,
    ) -> float | None:
        """Backward-compatible single-ratio view of the current calibration."""
        ratios = self.calibration_ratios(model_key, route_key=route_key)
        return ratios["total"] or ratios["content"] or ratios["reasoning"]

    def end_session(self, stream_id: str, final_output_tokens: int, input_tokens: int = 0) -> None:
        with self._lock:
            self._sessions.pop(stream_id, None)

    def get_ttft_ms(self, stream_id: str) -> int | None:
        with self._lock:
            session = self._sessions.get(stream_id)
            return session.ttft_ms if session is not None else None

    def _live_reading(self, s: _SessionMeter) -> tuple[float, bool] | None:
        """(value, calibrated) for a session that is streaming model output.

        Returns ``None`` when the session must not publish a live reading:
        it is paused (a tool is executing), the turn is settled, or its window
        cannot carry a reliable rate.
        """
        # The live chip shows a rate while the model streams EITHER reasoning
        # or visible content. A thinking phase is real generation and users ask
        # for its speed, so it publishes a reading too; the window math below
        # picks the reasoning ratio for a reasoning-only window so the blended
        # average cannot under-report it. Tool pauses and settled turns stay
        # silent -- nothing is generating there, so any number would be a lie.
        if s.phase not in ("content", "reasoning"):
            return None
        if s.model_key is None:
            calibration, calibrated = 1.0, False
        else:
            scope = _scope_key(s.model_key, s.route_key)
            groups = self._calibration.get(scope or "", {})
            if scope in self._calibration:
                self._calibration.move_to_end(scope)
            calibration = {
                kind: (float(median(groups[kind])) if groups.get(kind) else None)
                for kind in ("reasoning", "content", "total")
            }
            if not any(value is not None for value in calibration.values()):
                return None
            calibrated = True
        value = s.live_tps(calibration)
        if value is None or value <= 0:
            return None
        return (value, calibrated)

    def get_stats(self, stream_id: str | None = None) -> dict:
        now = time.monotonic()
        with self._lock:
            stale = [
                sid for sid, s in self._sessions.items()
                if s.first_token_ts > 0 and not s.paused
                and (now - s.last_token_ts) > _STALE_SECS
            ]
            for sid in stale:
                self._sessions.pop(sid, None)
            if not self._sessions:
                self._window_start = now

            active = [s for s in self._sessions.values() if s.first_token_ts > 0]
            readings = []
            for s in active:
                if s.paused:
                    # The tool phase keeps its exact per-call rate available to
                    # the global telemetry view; it is NOT a header reading.
                    if s.exact_tps is not None and s.exact_tps > 0:
                        readings.append((s.exact_tps, True))
                    continue
                reading = self._live_reading(s)
                if reading is not None:
                    readings.append(reading)
            active_tps = [v for v, _ in readings]
            global_tps = sum(active_tps) / len(active_tps) if active_tps else None

            cutoff = now - _HOUR_SECS
            self._readings = [(ts, v) for ts, v in self._readings if ts > cutoff]
            if global_tps is not None and global_tps > 0:
                self._readings.append((now, global_tps))

            active_readings = [v for _, v in self._readings if v >= 1.0]
            high = max(active_readings) if active_readings else 0.0
            low = min(active_readings) if active_readings else 0.0

            if stream_id is None:
                # Global telemetry: the average over every active stream.
                tps = global_tps
                calibrated = bool(readings) and all(c for _, c in readings)
            else:
                # Header view: THIS stream only.  It must never borrow another
                # stream's rate, a tool phase's exact rate, or a settled
                # turn's value.
                tps = None
                calibrated = False
                session = self._sessions.get(stream_id)
                if session is not None and not session.paused:
                    reading = self._live_reading(session)
                    if reading is not None:
                        tps, calibrated = reading

            stats = {
                'tps': round(tps, 1) if tps is not None else None,
                'tps_available': tps is not None,
                'tps_calibrated': bool(calibrated),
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
        delta after a pause), then advance the span end.

        A new span is a new API call, so the live-sampling window restarts
        with it: the window's deltas and the window's elapsed time must come
        from the SAME call.  Keeping the previous call's deltas in the
        numerator while the denominator only covered the new call is what
        produced the 100k+ t/s readings.
        """
        if s.span_start_ts == 0.0 or s.paused:
            s.span_start_ts = now
            s.paused = False
            s.window_start_ts = now
            s.window_output_base = s.output_tokens
            s.window_reasoning_base = s.reasoning_tokens
        s.exact_tps = None
        s.last_token_ts = now

    @staticmethod
    def _close_span(s: _SessionMeter, ended_at: float | None = None) -> None:
        end = float(ended_at if ended_at is not None else s.last_token_ts)
        if s.span_start_ts > 0.0 and end > s.span_start_ts:
            s.generation_span_seconds += end - s.span_start_ts
        s.span_start_ts = 0.0

    def _accept_sample(self, scope: str, kind: str, observed: float) -> bool:
        maximum = _max_tokens_per_delta(kind)
        if not math.isfinite(observed) or not (_MIN_TOKENS_PER_DELTA <= observed <= maximum):
            return False
        groups = self._calibration.setdefault(scope, {})
        self._calibration.move_to_end(scope)
        values = groups.setdefault(kind, [])
        rejected = self._calibration_rejected.setdefault(scope, {}).setdefault(kind, [])
        if len(values) >= 3:
            center = median(values)
            mad = median(abs(value - center) for value in values)
            tolerance = max(3.0 * 1.4826 * mad, center * 0.25, 0.05)
            if abs(observed - center) > tolerance:
                rejected.append(observed)
                del rejected[:-3]
                if len(rejected) >= 3:
                    new_center = median(rejected)
                    new_mad = median(abs(value - new_center) for value in rejected)
                    new_tolerance = max(3.0 * 1.4826 * new_mad, new_center * 0.25, 0.05)
                    if max(rejected) - min(rejected) <= new_tolerance:
                        values[:] = rejected[-3:]
                        rejected.clear()
                        del values[:-_MAX_CALIBRATION_SAMPLES]
                        return True
                return False
        rejected.clear()
        values.append(observed)
        del values[:-_MAX_CALIBRATION_SAMPLES]
        return True

    def _trim_calibration_locked(self) -> None:
        while len(self._calibration) > _MAX_CALIBRATED_MODELS:
            scope, _ = self._calibration.popitem(last=False)
            self._calibration_rejected.pop(scope, None)

    def _load_calibration(self) -> None:
        if self._persistence_path is None:
            return
        try:
            payload = json.loads(self._persistence_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(payload, dict) or payload.get("version") not in (2, _CALIBRATION_VERSION):
            return
        cache_version = payload.get("version")
        profiles = payload.get("profiles")
        if not isinstance(profiles, dict):
            return
        for scope, groups in list(profiles.items())[-_MAX_CALIBRATED_MODELS:]:
            if not isinstance(scope, str) or not isinstance(groups, dict):
                continue
            cleaned: dict[str, list[float]] = {}
            for kind in ("reasoning", "content", "total"):
                # v2 rejected every large reasoning sample at the old global
                # ceiling, so its persisted reasoning median is selection-biased.
                if cache_version == 2 and kind == "reasoning":
                    continue
                values = groups.get(kind)
                if not isinstance(values, list):
                    continue
                maximum = _max_tokens_per_delta(kind)
                valid = [
                    float(value) for value in values[-_MAX_CALIBRATION_SAMPLES:]
                    if isinstance(value, (int, float)) and math.isfinite(value)
                    and _MIN_TOKENS_PER_DELTA <= value <= maximum
                ]
                if valid:
                    cleaned[kind] = valid
            if cleaned:
                self._calibration[scope] = cleaned

    def _save_calibration_locked(self) -> None:
        if self._persistence_path is None:
            return
        payload = {"version": _CALIBRATION_VERSION, "profiles": self._calibration}
        try:
            self._persistence_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._persistence_path.with_name(
                self._persistence_path.name + f".tmp.{os.getpid()}"
            )
            temporary.write_text(
                json.dumps(payload, ensure_ascii=True, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(temporary, self._persistence_path)
        except OSError:
            # Cache persistence is an optimization; live metering must continue.
            return


# ── Module-level singleton ───────────────────────────────────────────────────

_meter: GlobalMeter | None = None
_meter_lock = threading.Lock()


def _default_calibration_path() -> Path:
    from api.config import STATE_DIR
    return STATE_DIR / "tps-calibration.json"


def meter() -> GlobalMeter:
    global _meter
    if _meter is None:
        with _meter_lock:
            if _meter is None:
                _meter = GlobalMeter(persistence_path=_default_calibration_path())
    return _meter
