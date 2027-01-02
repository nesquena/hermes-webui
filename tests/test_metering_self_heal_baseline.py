"""Credential self-heal must keep this turn's usage baselines on the Agent
instance that actually produces the counters.

Schedule pinned here (the defect is a producer-identity mismatch):

1. A cached Agent finishes an earlier turn, leaving its cumulative completion
   counter at 500 (and its reasoning counter at 400).
2. That same Agent is reused for the next turn, which returns an
   authentication error.
3. The existing healing path constructs a replacement Agent whose counters
   restart at zero and retries successfully, emitting 100 completion tokens
   over two generation seconds.

Before the fix the settlement subtracted the original Agent's baseline (500)
from the replacement's counter (100), so ``done.usage.tps`` was omitted and
the final call taught no calibration.  Each producer's delta must be measured
against its own starting counter, and a finished instance's contribution is
carried into the turn total separately rather than mixed into the next
instance's arithmetic.

Runs the real streaming worker with a synthetic Agent and a deterministic
clock.  Bounded sandboxed worker evidence: no provider or tool calls.
"""
import queue

import pytest

from api import config, metering, streaming
from tests.test_steer_worker_boundaries import worker_scene as worker_scene


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return 1_700_000_000.0 + (self.now - 1000.0)

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _drain(queue_obj, name):
    matches, names = [], []
    while True:
        try:
            item = queue_obj.get_nowait()
        except queue.Empty:
            break
        names.append(item[0])
        if item[0] == name:
            matches.append(item[1])
    return matches, names


def _restart_stream(scene):
    """Re-register the stream for a second worker turn in the same fixture."""
    with config.STREAMS_LOCK:
        config.STREAMS["run"] = scene.events
        config.STREAM_SESSION_OWNERS["run"] = "original"
    scene.session.active_stream_id = "run"


def _run_cached_then_heal(worker_scene, monkeypatch, *, early_tokens=0):
    """Run a cached-Agent turn, then a 401 turn healed onto a replacement.

    ``early_tokens`` is how many valid completion tokens the cached Agent
    streamed before its authentication failure.
    """
    scene = worker_scene
    clock = _Clock()
    monkeypatch.setattr(metering, "time", clock)
    monkeypatch.setattr(streaming, "get_state_db_session_messages", lambda *a, **k: None)
    monkeypatch.setattr(streaming, "_attempt_credential_self_heal", lambda *a, **k: {
        "provider": "openai",
        "api_key": "synthetic-heal-metering-fixture",
        "base_url": "http://127.0.0.1:1/v1",
    })

    constructed, runs = [], [0]
    original_init = scene.on_init

    def on_init():
        constructed.append(scene.agent)
        original_init()
        assert getattr(scene.agent, "stream_delta_callback", None) is not None

    def emit(text, reasoning=False):
        name = "reasoning_callback" if reasoning else "stream_delta_callback"
        callback = getattr(scene.agent, name, None)
        assert callback is not None, f"worker did not install {name}"
        callback(text)

    def on_run():
        runs[0] += 1
        if runs[0] == 1:
            # Earlier turn on the cacheable Agent: cumulative counters already
            # stand at 500 completion / 400 reasoning.
            scene.agent.session_completion_tokens = 500
            scene.agent.session_reasoning_tokens = 400
            return
        if runs[0] == 2:
            # Valid deltas before the auth failure still belong to this turn.
            if early_tokens:
                emit("early")
                emit("think", reasoning=True)
                clock.advance(1.0)
                emit("early2")
                emit("think2", reasoning=True)
            scene.agent.session_completion_tokens = 500 + early_tokens
            scene.agent.session_reasoning_tokens = 400 + early_tokens
            scene.result = {"error": "401 unauthorized", "messages": []}
            return
        # Heal retry on the replacement Agent: two deltas one second apart and
        # a one-second unstreamed tail, so its generation span is two seconds.
        scene.result = {"messages": list(scene.session.messages) + [
            {"role": "assistant", "content": "Recovered."},
        ]}
        emit("retry")
        emit("retry-think", reasoning=True)
        clock.advance(1.0)
        emit("retry2")
        emit("retry-think2", reasoning=True)
        clock.advance(1.0)
        scene.agent.session_completion_tokens = 100
        scene.agent.session_reasoning_tokens = 50

    scene.on_init, scene.on_run = on_init, on_run
    return scene, runs, constructed


def _calibration_samples(monkeypatch):
    captured = []
    original = metering.GlobalMeter.record_calibration

    def spy(self, model, tokens, deltas, **kwargs):
        captured.append({"model": model, "tokens": tokens, "deltas": deltas,
                         "kwargs": dict(kwargs)})
        return original(self, model, tokens, deltas, **kwargs)

    monkeypatch.setattr(metering.GlobalMeter, "record_calibration", spy)
    return captured


def test_cached_agent_heal_retry_settles_retry_tokens(worker_scene, monkeypatch):
    captured = _calibration_samples(monkeypatch)
    scene, runs, constructed = _run_cached_then_heal(worker_scene, monkeypatch)

    scene.run()
    assert runs[0] == 1
    assert len(constructed) == 1
    _drain(scene.events, "done")

    _restart_stream(scene)
    scene.run()

    assert runs[0] == 3, "the cached Agent failed once and the replacement retried once"
    assert len(constructed) == 2, "the heal path must construct a replacement Agent"

    done, names = _drain(scene.events, "done")
    assert done, f"successful retry must finish the turn; events={names}"
    usage = done[-1]["usage"]
    assert usage.get("tps") == pytest.approx(50.0), (
        "100 retry tokens over the replacement's two-second generation span"
    )

    # Final-call calibration must describe the replacement alone; the original
    # Agent's 500/400 counters are not part of this call's ratio.
    final = [s for s in captured if s["kwargs"].get("has_tool_calls") is False]
    assert final, "the final API call must teach calibration"
    sample = final[-1]
    assert sample["tokens"] == 100
    assert sample["kwargs"]["reasoning_tokens"] == 50, (
        "reasoning calibration must be measured against the replacement's own baseline"
    )
    assert sample["kwargs"]["reasoning_deltas"] == 2
    assert sample["kwargs"]["content_deltas"] == 2


def test_heal_keeps_earlier_valid_tokens_in_this_turn(worker_scene, monkeypatch):
    """Tokens the original Agent streamed before the 401 are this turn's too.

    They are banked separately and added to the replacement's own delta rather
    than subtracted through one instance's counter.
    """
    scene, runs, constructed = _run_cached_then_heal(worker_scene, monkeypatch, early_tokens=30)

    scene.run()
    _drain(scene.events, "done")
    _restart_stream(scene)
    scene.run()

    assert runs[0] == 3
    assert len(constructed) == 2
    done, names = _drain(scene.events, "done")
    assert done, f"successful retry must finish the turn; events={names}"
    # 30 tokens streamed before the heal + 100 after it over a three-second span.
    assert done[-1]["usage"].get("tps") == pytest.approx(130 / 3.0, abs=0.1)