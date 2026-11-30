"""Regression coverage for the WebUI streaming TPS meter.

Three defects this file pins (all reproduced on the pre-fix tree):

1. The settled per-turn figure divided the cached agent's CUMULATIVE session
   completion tokens by THIS turn's duration, so every turn after the first
   was inflated by all earlier turns.  It must use the turn's own tokens.
2. Both the live and the settled figure divided by wall-clock that included
   tool execution and every model round-trip's first-token wait, so a
   tool-heavy turn read far below the model's real generation speed.  The
   denominator must be the summed spans in which the model was emitting.
3. The live numerator counted SSE delta EVENTS as tokens, but providers batch
   several tokens per delta (and the batch size differs per model), so the
   live reading under-reported by that factor.  The meter learns
   tokens-per-delta per model from the settled turn's authoritative usage and
   withholds an uncalibrated reading instead of presenting a raw delta rate.
"""
from pathlib import Path

import pytest

from api import metering
from api.metering import GlobalMeter, settle_turn_tps

REPO = Path(__file__).resolve().parent.parent
STREAMING_PY = (REPO / "api" / "streaming.py").read_text(encoding="utf-8")


class _Clock:
    """Deterministic replacement for the ``time`` module inside api.metering."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return 1_700_000_000.0 + (self.now - 1000.0)

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(metering, "time", clock)
    return clock


def _stream(meter_instance, clock, stream_id, count, step=0.1, start=0):
    """Emit ``count`` content deltas spaced ``step`` seconds apart.

    ``start`` is the running delta count the stream already carries."""
    for i in range(start + 1, start + count + 1):
        meter_instance.record_token(stream_id, i)
        clock.advance(step)


# ── live reading: denominator ─────────────────────────────────────────────────

def test_live_tps_denominator_excludes_tool_gap(clock):
    meter = GlobalMeter()
    meter.begin_session("s", model_key="m")
    # tokens-per-delta for "m" learned from an earlier settled turn: 2.0
    meter.record_calibration("m", 200, 100)

    _stream(meter, clock, "s", 10)      # 10 deltas, first->last 0.9s
    meter.pause("s")
    clock.advance(30.0)                 # a tool runs for half a minute
    _stream(meter, clock, "s", 10, start=10)   # 10 more deltas, first->last 0.9s

    stats = meter.get_stats("s")
    # 20 deltas * 2 tokens / 1.8 generation seconds == 22.2 tok/s.
    # Whole-turn wall-clock (31.8s) would have reported 1.3 tok/s.
    assert stats["tps_available"] is True
    assert stats["tps_calibrated"] is True
    assert stats["tps"] == pytest.approx(22.2, abs=0.05)


def test_generation_span_sums_closed_and_open_spans(clock):
    meter = GlobalMeter()
    meter.begin_session("s", model_key="m")

    _stream(meter, clock, "s", 10)      # span 1: 0.9s, still open
    assert meter.generation_span("s") == pytest.approx(0.9)
    meter.pause("s")
    assert meter.generation_span("s") == pytest.approx(0.9)
    clock.advance(45.0)                 # gap: counted nowhere
    assert meter.generation_span("s") == pytest.approx(0.9)

    _stream(meter, clock, "s", 5, start=10)      # span 2 opens: 0.4s
    assert meter.generation_span("s") == pytest.approx(1.3)
    meter.pause("s")
    meter.pause("s")                    # idempotent
    assert meter.generation_span("s") == pytest.approx(1.3)

    _stream(meter, clock, "s", 1)       # a single delta opens no measurable span
    assert meter.generation_span("s") == pytest.approx(1.3)
    assert meter.generation_span("unknown") == 0.0


# ── live reading: numerator (tokens, not delta events) ───────────────────────

def test_uncalibrated_model_withholds_live_reading_until_a_turn_settles(clock):
    meter = GlobalMeter()
    meter.begin_session("s", model_key="m")
    _stream(meter, clock, "s", 10)

    # No tokens-per-delta known for "m" yet: a raw delta rate must not be
    # presented as tokens/second.
    stats = meter.get_stats("s")
    assert stats["tps"] is None
    assert stats["tps_available"] is False
    assert stats["tps_calibrated"] is False
    assert stats["estimated"] is False

    # The turn settles: the provider reported 500 completion tokens for the
    # 100 deltas it streamed => 5 tokens per delta.
    meter.record_calibration("m", 500, 100)
    meter.begin_session("s2", model_key="m")
    _stream(meter, clock, "s2", 10)    # 10 deltas over 0.9s

    stats = meter.get_stats("s2")
    assert stats["tps_available"] is True
    assert stats["tps_calibrated"] is True
    # 10 deltas * 5 tokens / 0.9s == 55.6 tok/s, not the raw 11.1 deltas/s.
    assert stats["tps"] == pytest.approx(55.6, abs=0.05)


def test_keyless_stream_still_reports_raw_rate_flagged_uncalibrated(clock):
    # Callers that register without a model keep the previous raw-rate reading,
    # but it is flagged so no consumer mistakes it for tokens/second.
    meter = GlobalMeter()
    meter.begin_session("k")
    _stream(meter, clock, "k", 10)
    stats = meter.get_stats("k")
    assert stats["tps_available"] is True
    assert stats["tps_calibrated"] is False
    assert stats["tps"] == pytest.approx(11.1, abs=0.05)


def test_calibration_is_per_model_smoothed_and_bounded():
    meter = GlobalMeter()
    meter.record_calibration("a", 100, 50)
    assert meter.tokens_per_delta("a") == pytest.approx(2.0)
    meter.record_calibration("a", 300, 50)       # observed 6.0 -> EMA 4.0
    assert meter.tokens_per_delta("a") == pytest.approx(4.0)
    assert meter.tokens_per_delta("b") is None, "the ratio is per model"
    assert meter.tokens_per_delta(None) is None

    meter.record_calibration("c", 1, 1000)         # 0.001 -> clamped to the floor
    assert meter.tokens_per_delta("c") == pytest.approx(metering._MIN_TOKENS_PER_DELTA)
    meter.record_calibration("d", 100000, 1)      # 100000 -> clamped to the ceiling
    assert meter.tokens_per_delta("d") == pytest.approx(metering._MAX_TOKENS_PER_DELTA)

    # Malformed / uninformative reports teach nothing.
    meter.record_calibration("e", 0, 10)
    meter.record_calibration("f", 10, 0)
    meter.record_calibration(None, 10, 10)
    assert meter.tokens_per_delta("e") is None
    assert meter.tokens_per_delta("f") is None


# ── paused sessions are not "stale" ──────────────────────────────────────────

def test_paused_session_survives_a_tool_longer_than_the_stale_window(clock):
    meter = GlobalMeter()
    meter.begin_session("paused", model_key="m")
    meter.begin_session("silent", model_key="m")
    _stream(meter, clock, "paused", 5)
    _stream(meter, clock, "silent", 5)
    meter.pause("paused")

    clock.advance(metering._STALE_SECS + 60.0)
    meter.get_stats()

    # A silent stream is pruned; a paused one is mid-turn and must survive so
    # the settled figure still has its generation span.
    assert meter.generation_span("silent") == 0.0
    assert meter.generation_span("paused") == pytest.approx(0.4)
    meter.end_session("paused", 0)
    assert meter.generation_span("paused") == 0.0


# ── settled figure ───────────────────────────────────────────────────────────

def test_settled_tps_is_this_turn_tokens_over_generation_span():
    # 600 tokens while the model emitted for 12s of a 120s turn (the rest was
    # tool time and first-token waits): 50 tok/s, not the 5 tok/s end-to-end.
    assert settle_turn_tps(600, 12.0, 120.0) == 50.0
    assert settle_turn_tps(600, 12.0, 120.0) != round(600 / 120.0, 1)


def test_settled_tps_falls_back_to_wall_clock_only_without_live_deltas():
    assert settle_turn_tps(600, 0.0, 120.0) == 5.0
    assert settle_turn_tps(600, None, 120.0) == 5.0
    assert settle_turn_tps(600, 0.0, 0.0) is None
    assert settle_turn_tps(0, 12.0, 120.0) is None
    assert settle_turn_tps(None, 12.0, 120.0) is None


def test_streaming_settles_on_the_turns_own_tokens_and_generation_span():
    # The settlement site must feed the TURN's token delta, never the agent's
    # cumulative session counter, and derive the rate from the generation span.
    assert "_turn_tps = settle_turn_tps(" in STREAMING_PY
    settle_start = STREAMING_PY.find("_turn_tps = settle_turn_tps(")
    settle_call = STREAMING_PY[settle_start:settle_start + 200]
    assert "turn_output_tokens, _generation_span_seconds, _turn_duration_seconds" in settle_call
    assert "float(output_tokens) / _turn_duration_seconds" not in STREAMING_PY, (
        "cumulative session tokens must not be divided by one turn's duration"
    )
    assert "meter().generation_span(stream_id)" in STREAMING_PY
    assert "meter().record_calibration(" in STREAMING_PY
    assert "meter().begin_session(stream_id, model_key=model)" in STREAMING_PY

    tool_start = STREAMING_PY.find("def on_tool_start(tool_call_id, name, args):")
    assert tool_start != -1
    tool_start_body = STREAMING_PY[tool_start:tool_start + 600]
    assert "meter().pause(stream_id)" in tool_start_body, (
        "a tool starting must close the live generation span"
    )
