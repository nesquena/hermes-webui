"""Regression coverage for the WebUI streaming TPS meter.

Three defects this file pins (all reproduced on the pre-fix tree):

1. The settled per-turn figure divided the cached agent's CUMULATIVE session
   completion tokens by THIS turn's duration, so every turn after the first
   was inflated by all earlier turns.  It must use the turn's own tokens.
2. The settled denominator stopped at the last streamed text delta, omitting
   unstreamed tool-argument tails and inflating tool-heavy turns.  It must run
   from each API call's first delta through API completion.
3. The live numerator counted SSE delta EVENTS as tokens, and the old global
   ceiling rejected Step 5's large reasoning samples.  Live TPS now measures
   the current API call's own window with separate reasoning/content ratios
   (preferring the reasoning ratio on reasoning-only windows), suppresses
   under-sampled windows instead of publishing collapsed-denominator spikes,
   accepts large reasoning batches, hides the per-stream header chip during
   tool pauses, and exposes the exact per-call rate on global telemetry.
"""
import json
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

    _stream(meter, clock, "s", 10)      # 10 content deltas over 1.0s
    meter.pause("s")
    assert meter.get_stats("s")["tps_available"] is False
    clock.advance(30.0)                 # a tool runs for half a minute
    _stream(meter, clock, "s", 10, start=10)   # 10 more content deltas over 1.0s

    stats = meter.get_stats("s")
    # Current API-call window: 10 deltas * 2 tokens / 0.9s == 22.2 tok/s.
    # Earlier calls, tool time, and whole-turn wall-clock stay out of the live window.
    assert stats["tps_available"] is True
    assert stats["tps_calibrated"] is True
    assert stats["tps"] == pytest.approx(22.2, abs=0.05)

    meter.pause("s")
    meter.set_exact_tps("s", 123.4)
    # Per-stream header hides the live chip during tool execution; global
    # telemetry retains the exact rate of the just-finished API call.
    assert meter.get_stats("s")["tps_available"] is False
    assert meter.get_stats("s")["tps"] is None
    assert meter.get_stats()["tps"] == pytest.approx(123.4)


def test_generation_span_sums_closed_and_open_spans(clock):
    meter = GlobalMeter()
    meter.begin_session("s", model_key="m")

    _stream(meter, clock, "s", 10)      # span 1: 0.9s, still open
    assert meter.generation_span("s") == pytest.approx(0.9)
    meter.pause("s")
    assert meter.generation_span("s") == pytest.approx(1.0)
    clock.advance(45.0)                 # gap: counted nowhere
    assert meter.generation_span("s") == pytest.approx(1.0)

    _stream(meter, clock, "s", 5, start=10)      # span 2 opens: 0.4s
    assert meter.generation_span("s") == pytest.approx(1.4)
    meter.pause("s")
    meter.pause("s")                    # idempotent
    assert meter.generation_span("s") == pytest.approx(1.5)

    _stream(meter, clock, "s", 1)       # a single delta opens no measurable span
    assert meter.generation_span("s") == pytest.approx(1.5)
    assert meter.generation_span("unknown") == 0.0


def test_finish_generation_includes_unstreamed_tool_argument_tail(clock):
    meter = GlobalMeter()
    meter.begin_session("s", model_key="m")
    _stream(meter, clock, "s", 10)      # text deltas over 0.9s
    clock.advance(2.0)                 # unstreamed tool-argument generation tail
    assert meter.generation_span("s") == pytest.approx(0.9)
    meter.finish_generation("s")
    assert meter.generation_span("s") == pytest.approx(3.0)
    assert settle_turn_tps(600, meter.generation_span("s"), 30.0) == 200.0


def test_live_tps_includes_reasoning_and_content(clock):
    meter = GlobalMeter()
    meter.record_calibration(
        "m", 1600, 1000, has_tool_calls=False,
        reasoning_tokens=1000, reasoning_deltas=500, content_deltas=500,
    )
    meter.begin_session("s", model_key="m")
    for i in range(1, 11):
        meter.record_reasoning("s", i)
        clock.advance(0.1)
    for i in range(1, 11):
        meter.record_token("s", i)
        clock.advance(0.1)
    # (10 reasoning * 2 + 10 content * 1.2) / 1.9s == 16.8 tok/s.
    assert meter.get_stats("s")["tps"] == pytest.approx(16.8, abs=0.1)
    meter.pause("s")
    meter.set_exact_tps("s", 99.1)
    assert meter.get_stats("s")["tps_available"] is False
    assert meter.get_stats("s")["tps"] is None
    assert meter.get_stats()["tps"] == pytest.approx(99.1)


# ── live reading: numerator (tokens, not delta events) ────────────────────────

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


def test_calibrated_live_rate_is_estimated_but_completed_call_rate_is_exact(clock):
    meter = GlobalMeter()
    meter.record_calibration("m", 500, 100)
    meter.begin_session("s", model_key="m")
    _stream(meter, clock, "s", 10)

    live = meter.get_stats("s")
    assert live["tps"] == pytest.approx(55.6, abs=0.05)
    assert live["tps_calibrated"] is True
    assert live["estimated"] is True
    assert meter.get_stats()["estimated"] is True

    meter.pause("s")
    meter.set_exact_tps("s", 80.0)
    assert meter.get_stats("s")["tps"] is None
    completed = meter.get_stats()
    assert completed["tps"] == 80.0
    assert completed["estimated"] is False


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

    meter.record_calibration("c", 1, 1000)         # impossible -> rejected, not clamped
    assert meter.tokens_per_delta("c") is None
    meter.record_calibration("d", 100000, 1)      # impossible -> rejected, not clamped
    assert meter.tokens_per_delta("d") is None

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
    assert meter.generation_span("paused") == pytest.approx(1.0)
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
    # Settlement uses the turn delta from the agent's pre-run counter, never
    # the cumulative session counter, and derives the rate from the span.
    assert "_turn_tps = settle_turn_tps(" in STREAMING_PY
    settle_start = STREAMING_PY.find("_turn_tps = settle_turn_tps(")
    settle_call = STREAMING_PY[settle_start:settle_start + 200]
    assert "calibration_output_tokens, _generation_span_seconds, _turn_duration_seconds" in settle_call
    assert "turn_output_tokens = max(0, output_tokens - prev_output_tokens)" in STREAMING_PY, (
        "persisted _turnUsage must stay relative to the session's saved totals"
    )
    assert "float(output_tokens) / _turn_duration_seconds" not in STREAMING_PY, (
        "cumulative session tokens must not be divided by one turn's duration"
    )
    assert "meter().finish_generation(stream_id)" in STREAMING_PY
    assert "meter().generation_span(stream_id)" in STREAMING_PY
    assert "meter().record_calibration(" in STREAMING_PY
    assert "meter().begin_session(stream_id, model_key=model)" in STREAMING_PY

    tool_start = STREAMING_PY.find("def on_tool_start(tool_call_id, name, args):")
    assert tool_start != -1
    # The boundary metering moved into a helper shared with the legacy on_tool
    # path, so the invariants are asserted against that helper's body.
    boundary = STREAMING_PY.find("def _on_metering_tool_boundary(")
    assert boundary != -1
    assert "_on_metering_tool_boundary()" in STREAMING_PY[tool_start:tool_start + 400], (
        "the structured tool_start path must delegate to the shared boundary helper"
    )
    boundary_body = STREAMING_PY[boundary:boundary + 3000]
    assert "meter().pause(stream_id)" in boundary_body, (
        "a tool starting must close the live generation span"
    )
    assert "meter().set_exact_tps(stream_id" in boundary_body
    assert "has_tool_calls=True" in boundary_body
    assert "_final_call_completion" in STREAMING_PY
    assert "has_tool_calls=False" in STREAMING_PY


# ── calibrated live TPS: tool tokens must not poison the ratio ────────────────

def test_tool_heavy_total_usage_is_rejected_as_calibration(clock):
    meter = GlobalMeter()
    meter.begin_session("s", model_key="m")
    _stream(meter, clock, "s", 20)
    # 3800 tokens were tool-call arguments that never streamed as text/reasoning.
    meter.record_calibration("m", 4000, 20, has_tool_calls=True)
    assert meter.tokens_per_delta("m") is None
    assert meter.get_stats("s")["tps_available"] is False


def test_tool_turn_can_teach_reasoning_but_never_content_ratio(clock):
    meter = GlobalMeter()
    meter.record_calibration(
        "m", 4000, 210, has_tool_calls=True,
        reasoning_tokens=1000, reasoning_deltas=200, content_deltas=10,
    )
    ratios = meter.calibration_ratios("m")
    assert ratios["reasoning"] == pytest.approx(5.0)
    assert ratios["content"] is None
    assert ratios["total"] is None


def test_live_tps_uses_separate_reasoning_and_content_ratios(clock):
    meter = GlobalMeter()
    meter.record_calibration(
        "m", 1600, 1000, has_tool_calls=False,
        reasoning_tokens=1000, reasoning_deltas=500, content_deltas=500,
    )
    meter.begin_session("s", model_key="m")
    for i in range(1, 11):
        meter.record_reasoning("s", i)
        clock.advance(0.1)
    assert meter.get_stats("s")["tps_available"] is True
    for i in range(1, 11):
        meter.record_token("s", i)
        clock.advance(0.1)
    # 10 reasoning deltas * 2 + 10 content deltas * 1.2 = 32 tokens / 1.9s.
    assert meter.get_stats("s")["tps"] == pytest.approx(16.8, abs=0.1)


def test_tool_heavy_live_turn_stays_near_true_rate_after_clean_calibration(clock):
    meter = GlobalMeter()
    meter.record_calibration(
        "m", 1600, 1000, has_tool_calls=False,
        reasoning_tokens=1000, reasoning_deltas=500, content_deltas=500,
    )
    meter.begin_session("tool-heavy", model_key="m")
    for i in range(1, 21):
        meter.record_reasoning("tool-heavy", i)
        clock.advance(0.1)
    for i in range(1, 11):
        meter.record_token("tool-heavy", i)
        clock.advance(0.1)
    assert meter.get_stats("tool-heavy")["tps"] == pytest.approx(17.9, abs=0.1)
    meter.pause("tool-heavy")
    assert meter.get_stats("tool-heavy")["tps_available"] is False
    meter.set_exact_tps("tool-heavy", 143.2)
    assert meter.get_stats("tool-heavy")["tps_available"] is False
    assert meter.get_stats("tool-heavy")["tps"] is None
    assert meter.get_stats()["tps"] == pytest.approx(143.2)


def test_missing_channel_ratio_withholds_live_reading(clock):
    meter = GlobalMeter()
    meter.record_calibration(
        "m", 1000, 500, has_tool_calls=True,
        reasoning_tokens=1000, reasoning_deltas=500, content_deltas=0,
    )
    meter.begin_session("s", model_key="m")
    _stream(meter, clock, "s", 10)
    assert meter.get_stats("s")["tps_available"] is False


def test_calibration_is_isolated_by_route():
    meter = GlobalMeter()
    meter.record_calibration("m", 200, 100, route_key="route-a")
    meter.record_calibration("m", 800, 100, route_key="route-b")
    assert meter.calibration_ratios("m", route_key="route-a/")["total"] == pytest.approx(2.0)
    assert meter.calibration_ratios("m", route_key="route-b")["total"] == pytest.approx(8.0)
    assert meter.calibration_ratios("m")["total"] is None


def test_outlier_is_rejected_and_median_survives_one_bad_sample():
    meter = GlobalMeter()
    for value in (2.0, 2.1, 1.9, 2.0, 7.9):
        meter.record_calibration("m", int(value * 100), 100)
    assert meter.tokens_per_delta("m") == pytest.approx(2.0, abs=0.01)


def test_large_reasoning_batches_are_accepted():
    meter = GlobalMeter()
    meter.record_calibration(
        "m", 3300, 100, has_tool_calls=True,
        reasoning_tokens=3300, reasoning_deltas=100, content_deltas=0,
    )
    assert meter.calibration_ratios("m")["reasoning"] == pytest.approx(33.0)


def test_three_agreeing_outliers_reset_a_stale_calibration():
    meter = GlobalMeter()
    for value in (2.0, 2.1, 1.9):
        meter.record_calibration("m", int(value * 100), 100)
    for _ in range(3):
        meter.record_calibration("m", 600, 100)
    assert meter.tokens_per_delta("m") == pytest.approx(6.0)


def test_v2_cache_migration_drops_biased_reasoning_but_keeps_content(tmp_path):
    path = tmp_path / "calibration.json"
    path.write_text(json.dumps({
        "version": 2,
        "profiles": {"m": {"reasoning": [2.4], "content": [1.9], "total": [2.0]}},
    }), encoding="utf-8")
    meter = GlobalMeter(persistence_path=path)
    ratios = meter.calibration_ratios("m")
    assert ratios["reasoning"] is None
    assert ratios["content"] == pytest.approx(1.9)
    assert ratios["total"] == pytest.approx(2.0)


def test_calibration_trim_evicts_least_recently_used_route(monkeypatch):
    monkeypatch.setattr(metering, "_MAX_CALIBRATED_MODELS", 2)
    meter = GlobalMeter()
    meter.record_calibration("a", 200, 100)
    meter.record_calibration("b", 200, 100)
    assert meter.tokens_per_delta("a") == pytest.approx(2.0)
    meter.record_calibration("c", 200, 100)
    assert meter.tokens_per_delta("a") == pytest.approx(2.0)
    assert meter.tokens_per_delta("b") is None
    assert meter.tokens_per_delta("c") == pytest.approx(2.0)


def test_calibration_persists_across_meter_instances(tmp_path):
    path = tmp_path / "calibration.json"
    first = GlobalMeter(persistence_path=path)
    first.record_calibration(
        "m", 1600, 1000, route_key="route-a", has_tool_calls=False,
        reasoning_tokens=1000, reasoning_deltas=500, content_deltas=500,
    )
    assert path.exists()
    assert "route-a" not in path.read_text(encoding="utf-8")
    second = GlobalMeter(persistence_path=path)
    ratios = second.calibration_ratios("m", route_key="route-a")
    assert ratios["reasoning"] == pytest.approx(2.0)
    assert ratios["content"] == pytest.approx(1.2)


def test_corrupt_calibration_cache_fails_closed(tmp_path):
    path = tmp_path / "calibration.json"
    path.write_text("{not-json", encoding="utf-8")
    meter = GlobalMeter(persistence_path=path)
    assert meter.calibration_ratios("m")["total"] is None


def test_streaming_wires_route_and_separate_calibration_inputs():
    assert "meter().set_calibration_scope(" in STREAMING_PY
    assert "stream_id, resolved_model, resolved_base_url or resolved_provider" in STREAMING_PY
    calibration_start = STREAMING_PY.find("meter().record_calibration(")
    calibration_call = STREAMING_PY[calibration_start:calibration_start + 500]
    assert "has_tool_calls=" in calibration_call
    assert "reasoning_tokens=" in calibration_call
    assert "reasoning_deltas=" in calibration_call
    assert "content_deltas=" in calibration_call
    assert "_metering_turn_output_base" in STREAMING_PY
    assert "_metering_turn_reasoning_base" in STREAMING_PY


# ── live sampling window: denominator collapse, reasoning-only, isolation ────

def test_live_tps_rejects_collapsed_denominator_after_tool_pause(clock):
    """A new API call must pair its own deltas with its own elapsed time.

    Previously, pairing session-cumulative deltas from an earlier call with a
    1ms open span on the next call produced 100k+ tok/s spikes.
    """
    meter = GlobalMeter()
    meter.record_calibration("m", 200, 100)  # 2.0 tokens/delta
    meter.begin_session("s", model_key="m")

    # Call 1: 100 deltas over 5.0s, then tool pause.
    _stream(meter, clock, "s", 100, step=0.05)
    meter.pause("s")
    clock.advance(5.0)

    # Call 2: two deltas arriving 1ms apart must stay silent (under floor).
    meter.record_token("s", 101)
    clock.advance(0.001)
    meter.record_token("s", 102)
    stats = meter.get_stats("s")
    assert stats["tps_available"] is False
    assert stats["tps"] is None

    # Once Call 2's own window crosses the floor, only Call 2's deltas count
    # (3 deltas * 2.0 / 0.301s == 19.9 tok/s, NOT 103 deltas / 0.301s).
    clock.advance(0.300)
    meter.record_token("s", 103)
    stats = meter.get_stats("s")
    assert stats["tps_available"] is True
    assert stats["tps"] == pytest.approx(6.0 / 0.301, abs=0.1)


def test_live_tps_withholds_under_sampled_window(clock):
    meter = GlobalMeter()
    meter.record_calibration("m", 200, 100)
    meter.begin_session("s", model_key="m")

    # Single delta: below _MIN_LIVE_WINDOW_DELTAS.
    meter.record_token("s", 1)
    assert meter.get_stats("s")["tps_available"] is False

    # Two deltas inside _MIN_LIVE_WINDOW_SECONDS (0.25s): still withheld.
    clock.advance(0.1)
    meter.record_token("s", 2)
    assert meter.get_stats("s")["tps_available"] is False

    # Crossing the time floor unlocks the reading.
    clock.advance(0.2)
    meter.record_token("s", 3)
    stats = meter.get_stats("s")
    assert stats["tps_available"] is True
    assert stats["tps"] == pytest.approx(6.0 / 0.3, abs=0.1)


def test_reasoning_only_window_uses_reasoning_ratio_over_blended_total(clock):
    """Reasoning-only windows must use the reasoning ratio, not blended total."""
    meter = GlobalMeter()
    # Teach both a blended `total` (5.0) and a high `reasoning` ratio (30.0).
    meter.record_calibration("m", 500, 100, has_tool_calls=False)
    meter.record_calibration(
        "m", 3000, 100, has_tool_calls=True,
        reasoning_tokens=3000, reasoning_deltas=100, content_deltas=0,
    )
    ratios = meter.calibration_ratios("m")
    assert ratios["total"] == pytest.approx(5.0)
    assert ratios["reasoning"] == pytest.approx(30.0)

    meter.begin_session("s", model_key="m")
    meter.record_reasoning("s", 1)
    clock.advance(0.5)
    meter.record_reasoning("s", 2)
    stats = meter.get_stats("s")
    assert stats["tps_available"] is True
    # 2 reasoning deltas * 30.0 / 0.5s == 120.0 tok/s (blended total would be 20.0).
    assert stats["tps"] == pytest.approx(120.0, abs=0.1)


def test_per_stream_header_is_isolated_from_other_streams_and_tool_pauses(clock):
    meter = GlobalMeter()
    meter.record_calibration("m", 200, 100)  # 2.0 tokens/delta
    meter.begin_session("a", model_key="m")
    meter.begin_session("b", model_key="m")

    _stream(meter, clock, "a", 5, step=0.1)
    meter.pause("a")
    meter.set_exact_tps("a", 88.0)

    _stream(meter, clock, "b", 5, step=0.1)  # 5 * 2 / 0.4s == 25.0 tok/s

    # Stream A is paused: its header must stay blank (neither exact nor B's rate).
    stats_a = meter.get_stats("a")
    assert stats_a["tps_available"] is False
    assert stats_a["tps"] is None

    # Stream B reports only its own live window.
    stats_b = meter.get_stats("b")
    assert stats_b["tps_available"] is True
    assert stats_b["tps"] == pytest.approx(25.0, abs=0.1)

    # Global telemetry combines paused exact rate (88.0) and active B (25.0).
    stats_global = meter.get_stats()
    assert stats_global["tps_available"] is True
    assert stats_global["tps"] == pytest.approx((88.0 + 25.0) / 2.0, abs=0.1)


# ── review round: mixed-case models, settlement timing, legacy tool path ─────

def test_mixed_case_model_calibration_and_lookup_share_one_scope(clock):
    """A mixed-case model must learn and read its ratios under the SAME key.

    _observe_runtime_model() binds the original spelling (e.g. "MiniMax-M2.7")
    for the live lookup, while the calibration sites used the lowercased
    identity.  _scope_key() does not normalize, so learning and lookup
    addressed two different scopes and the model never showed a live reading.
    """
    meter = GlobalMeter()
    # What streaming.py teaches at settlement today: the lowercased identity.
    meter.record_calibration("minimax-m2.7", 200, 100)
    assert meter.tokens_per_delta("minimax-m2.7") == pytest.approx(2.0)

    # What streaming.py binds for the live lookup: the original spelling.
    meter.begin_session("s", model_key="MiniMax-M2.7")
    _stream(meter, clock, "s", 10)

    stats = meter.get_stats("s")
    assert stats["tps_available"] is True, (
        "a calibrated mixed-case model must publish a live reading"
    )
    assert stats["tps_calibrated"] is True
    assert stats["tps"] == pytest.approx(20.0 / 0.9, abs=0.1)


def test_mixed_case_model_survives_a_fresh_meter_instance(tmp_path):
    """The persisted cache must serve the same scope after a restart."""
    path = tmp_path / "calibration.json"
    first = GlobalMeter(persistence_path=path)
    first.record_calibration("MiniMax-M2.7", 200, 100)
    assert first.tokens_per_delta("MiniMax-M2.7") == pytest.approx(2.0)

    second = GlobalMeter(persistence_path=path)
    assert second.tokens_per_delta("MiniMax-M2.7") == pytest.approx(2.0)
    assert second.tokens_per_delta("minimax-m2.7") == pytest.approx(2.0)


def test_channel_ratios_win_over_a_stale_total_ratio(clock):
    """Once every observed channel has a ratio, the blend must not override it.

    A scope may first learn a `total` ratio from a call whose usage omitted the
    reasoning breakdown, then learn accurate per-channel ratios later.  The
    old branch applied the stale blend to every delta, so a reasoning-heavy
    window dropped by ~10x as soon as content arrived.
    """
    meter = GlobalMeter()
    # 1) An early call without a reasoning breakdown teaches only `total`.
    meter.record_calibration("m", 500, 100, has_tool_calls=False)
    # 2) A later call teaches accurate reasoning (30.0) and content (1.2).
    meter.record_calibration(
        "m", 3120, 200, has_tool_calls=False,
        reasoning_tokens=3000, reasoning_deltas=100, content_deltas=100,
    )
    ratios = meter.calibration_ratios("m")
    assert ratios["total"] == pytest.approx(5.0)
    assert ratios["reasoning"] == pytest.approx(30.0)
    assert ratios["content"] == pytest.approx(1.2)

    meter.begin_session("s", model_key="m")
    for i in range(1, 11):
        meter.record_reasoning("s", i)
        clock.advance(0.1)
    for i in range(1, 11):
        meter.record_token("s", i)
        clock.advance(0.1)

    # Per-channel: (10 * 30.0 + 10 * 1.2) / 1.9s == 164.2 tok/s.
    # The stale blend would report 20 * 5.0 / 1.9 == 52.6 tok/s.
    stats = meter.get_stats("s")
    assert stats["tps_available"] is True
    assert stats["tps"] == pytest.approx(164.2, abs=0.5)


def test_total_ratio_still_serves_a_window_with_no_channel_ratios(clock):
    """`total` remains the fallback when a channel has no ratio of its own."""
    meter = GlobalMeter()
    meter.record_calibration("m", 500, 100, has_tool_calls=False)
    ratios = meter.calibration_ratios("m")
    assert ratios["reasoning"] is None and ratios["content"] is None

    meter.begin_session("s", model_key="m")
    _stream(meter, clock, "s", 10)
    # 10 deltas * 5.0 / 0.9s == 55.6 tok/s.
    assert meter.get_stats("s")["tps"] == pytest.approx(55.6, abs=0.1)


def test_streaming_closes_the_generation_span_at_run_conversation_return():
    """The final span must close when the model stops, not after the join.

    finish_generation() closes the span with the current time.  Calling it
    after the checkpoint-thread join (up to 15s), the agent lock and the
    transcript writeback charged all of that waiting to generation and
    lowered the settled rate.
    """
    run_call = STREAMING_PY.find("result = agent.run_conversation(**_run_conversation_kwargs)")
    assert run_call != -1
    settle_call = STREAMING_PY.find("_turn_tps = settle_turn_tps(")
    assert settle_call != -1

    finish_calls = []
    cursor = 0
    while True:
        found = STREAMING_PY.find("meter().finish_generation(stream_id)", cursor)
        if found == -1:
            break
        finish_calls.append(found)
        cursor = found + 1
    assert finish_calls, "the final generation span must be closed somewhere"

    first_finish = min(finish_calls)
    assert run_call < first_finish < settle_call, (
        "the generation span must close right after run_conversation() returns "
        "and before the checkpoint join / agent lock / writeback"
    )
    # The join and the lock are what previously landed INSIDE the span.  The
    # span is closed at first_finish, so both must appear after it -- and the
    # settle must read the already-closed span rather than closing it again.
    join_call = STREAMING_PY.find("_ckpt_thread.join(", first_finish)
    lock_call = STREAMING_PY.find("with _agent_lock:", first_finish)
    assert join_call != -1 and join_call > first_finish, (
        "the checkpoint-thread join must happen after the span is closed"
    )
    assert lock_call != -1 and lock_call > first_finish, (
        "the agent lock must be taken after the span is closed"
    )
    settle_region = STREAMING_PY[settle_call - 600:settle_call]
    assert "meter().finish_generation(stream_id)" not in settle_region, (
        "settlement must not re-close the span after the join / lock / writeback"
    )


def test_legacy_tool_path_shares_the_tool_boundary_logic():
    """Agents without tool_start_callback must get the same boundary handling.

    Older agents report tools through on_tool(), which never paused the meter
    or advanced the per-call baselines, so their saved rate still included
    tool execution and settlement taught ratios from a tool-free assumption.
    """
    legacy = STREAMING_PY.find("def on_tool(*cb_args, **cb_kwargs):")
    assert legacy != -1
    modern = STREAMING_PY.find("def on_tool_start(tool_call_id, name, args):")
    assert modern != -1

    # Both paths must delegate to one shared boundary helper.
    helper_def = STREAMING_PY.find("def _on_metering_tool_boundary(")
    assert helper_def != -1, (
        "the tool-boundary metering logic must live in one shared helper"
    )
    assert "_on_metering_tool_boundary(" in STREAMING_PY[modern:modern + 2200], (
        "the structured tool_start path must use the shared helper"
    )
    legacy_body = STREAMING_PY[legacy:modern]
    assert "_on_metering_tool_boundary(" in legacy_body, (
        "the legacy on_tool path must use the same shared helper"
    )
