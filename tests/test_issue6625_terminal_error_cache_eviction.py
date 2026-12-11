"""Regression coverage for #6625 — a non-retryable provider error must not
leave a poisoned agent behind in ``SESSION_AGENT_CACHE``.

The cached ``AIAgent`` keeps provider-facing state alive across turns of the
same session. When the provider answers a non-retryable error (the Agent's own
``❌ Non-retryable error (HTTP 400): ...`` lifecycle status, e.g. "invalid model
/ no credentials"), reusing that cached agent on the next turn reproduces the
same failure forever. Master evicts cached entries on credential self-heal,
signature changes and identity mismatches, but not on a terminal provider
failure, so the loop only breaks when the session is forked.

Each case drives the real ``_run_agent_streaming`` turn with a fake agent that
emits the same lifecycle status the installed Agent emits, and inspects the
real ``SESSION_AGENT_CACHE`` afterwards. Nothing here re-implements the cache:
the assertions read the production mapping.
"""

import queue
import sys
import types

from api import config, models, streaming
from api.models import Session


def _reset_turn_state():
    models.SESSIONS.clear()
    streaming.SESSIONS.clear()
    streaming.STREAMS.clear()
    streaming.AGENT_INSTANCES.clear()
    with streaming.SESSION_AGENT_LOCKS_LOCK:
        streaming.SESSION_AGENT_LOCKS.clear()
    with config.SESSION_AGENT_CACHE_LOCK:
        config.SESSION_AGENT_CACHE.clear()


def _run_single_turn(tmp_path, monkeypatch, make_agent, sid="sid-6625", stream_id="stream-6625"):
    """Drive one real turn of ``_run_agent_streaming`` and return its SSE events."""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(streaming, "SESSION_DIR", session_dir)
    _reset_turn_state()

    session = Session(
        session_id=sid,
        title="Stale cached agent",
        workspace=str(tmp_path),
        model="gpt-4o",
        messages=[],
        context_messages=[],
    )
    session.active_stream_id = stream_id
    session.pending_user_message = "Try again."
    session.pending_started_at = 1.0
    session.save()
    models.SESSIONS[sid] = session
    streaming.SESSIONS[sid] = session
    events = queue.Queue()
    streaming.STREAMS[stream_id] = events

    FakeAgent = make_agent()

    fake_hermes_state = types.ModuleType("hermes_state")
    fake_hermes_state.SessionDB = lambda *_args, **_kwargs: object()

    with monkeypatch.context() as m:
        m.setattr(streaming, "get_session", lambda _sid: session)
        m.setattr(streaming, "_get_ai_agent", lambda: FakeAgent)
        m.setattr(
            streaming,
            "resolve_model_provider",
            lambda *_args, **_kwargs: ("gpt-4o", "openai", None),
        )
        m.setattr("api.config.get_config", lambda *_args, **_kwargs: {})
        m.setattr("api.config._resolve_cli_toolsets", lambda *_args, **_kwargs: [])
        m.setitem(sys.modules, "hermes_state", fake_hermes_state)
        streaming._run_agent_streaming(
            session_id=sid,
            msg_text="Try again.",
            model="gpt-4o",
            workspace=str(tmp_path),
            stream_id=stream_id,
        )

    collected = []
    while not events.empty():
        collected.append(events.get_nowait())
    return collected, session


_NON_RETRYABLE_400 = (
    "\u274c Non-retryable error (HTTP 400): HTTP 400: "
    '{"detail":"Invalid Request: Invalid model format or no credentials for provider: x"}'
)


def _terminal_failure_agent(cache_after_emit=None):
    """Fake agent whose run aborts with the Agent's non-retryable status."""

    def factory():
        class FakeAgent:
            def __init__(self, session_id=None, status_callback=None, **kwargs):
                self.session_id = session_id
                self.status_callback = status_callback
                self.stream_delta_callback = kwargs.get("stream_delta_callback")
                self.context_compressor = None
                self.session_prompt_tokens = 0
                self.session_completion_tokens = 0
                self.session_estimated_cost_usd = None
                self.session_cache_read_tokens = 0
                self.session_cache_write_tokens = 0
                self.reasoning_config = None
                self.ephemeral_system_prompt = None
                self._last_error = None

            def run_conversation(self, **_kwargs):
                if self.status_callback is not None:
                    self.status_callback("status", _NON_RETRYABLE_400)
                if cache_after_emit is not None:
                    cache_after_emit(self.session_id)
                return {"messages": []}

            def interrupt(self, _message):
                return None

        return FakeAgent

    return factory


def _successful_agent(sid="sid-6625"):
    def factory():
        class FakeAgent:
            def __init__(self, session_id=None, status_callback=None, **kwargs):
                self.session_id = session_id
                self.status_callback = status_callback
                self.stream_delta_callback = kwargs.get("stream_delta_callback")
                self.context_compressor = None
                self.session_prompt_tokens = 0
                self.session_completion_tokens = 0
                self.session_estimated_cost_usd = None
                self.session_cache_read_tokens = 0
                self.session_cache_write_tokens = 0
                self.reasoning_config = None
                self.ephemeral_system_prompt = None
                self._last_error = None

            def run_conversation(self, **kwargs):
                if self.stream_delta_callback:
                    self.stream_delta_callback("Done.")
                return {
                    "messages": [
                        {"role": "user", "content": kwargs.get("persist_user_message", "")},
                        {"role": "assistant", "content": "Done."},
                    ],
                }

            def interrupt(self, _message):
                return None

        return FakeAgent

    return factory


def test_non_retryable_provider_error_evicts_the_cached_agent(tmp_path, monkeypatch):
    """The turn that ended on the 400 must not keep its poisoned agent cached:
    the next retry has to build a fresh AIAgent instead of replaying the error."""
    try:
        events, _session = _run_single_turn(
            tmp_path, monkeypatch, _terminal_failure_agent()
        )
        apperrors = [payload for event, payload in events if event == "apperror"]
        assert apperrors, "the turn must end on the terminal apperror path"
        assert apperrors[-1]["type"] == "model_not_found", apperrors[-1]
        assert "sid-6625" not in config.SESSION_AGENT_CACHE, (
            "a non-retryable provider error must evict the poisoned cached agent "
            "so the next turn rebuilds it (#6625)"
        )
    finally:
        _reset_turn_state()


def test_successful_turn_keeps_the_cached_agent(tmp_path, monkeypatch):
    """Control: a healthy turn still leaves its agent cached for reuse."""
    try:
        events, _session = _run_single_turn(tmp_path, monkeypatch, _successful_agent())
        assert not [payload for event, payload in events if event == "apperror"]
        assert "sid-6625" in config.SESSION_AGENT_CACHE, (
            "a completed turn must keep reusing its cached agent"
        )
    finally:
        _reset_turn_state()


def test_eviction_does_not_drop_a_successor_entry(tmp_path, monkeypatch):
    """Control (successor isolation): when the entry was replaced by a different
    agent while the turn ran, the failure must not evict that successor."""
    successor = object()

    def install_successor(sid):
        with config.SESSION_AGENT_CACHE_LOCK:
            config.SESSION_AGENT_CACHE[sid] = (successor, ("successor-signature",))

    try:
        _events, _session = _run_single_turn(
            tmp_path, monkeypatch, _terminal_failure_agent(install_successor)
        )
        entry = config.SESSION_AGENT_CACHE.get("sid-6625")
        assert entry is not None, "the successor entry must survive the failed turn"
        assert entry[0] is successor, (
            "eviction is scoped to the agent that ran the failed turn"
        )
    finally:
        _reset_turn_state()
