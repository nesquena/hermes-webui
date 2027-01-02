"""#9226 (Greptile P1): reasoning events must not flush the TOKEN tail window.

The Runs relay (api/gateway_chat.py ``_relay_gateway_run_events``) and the
direct local-Agent bridge (api/streaming.py ``on_tool``) both flushed the
delta redactor's held tail BEFORE translating the frame. A
``reasoning.available`` / ``_thinking`` frame therefore released a held token
marker prefix (``sk-``) into the clear; the key body that followed on the
next token delta had no marker left for the redactor to key on, and the
browser (and a journal replay) reassembled the whole key.

A REAL tool frame still closes the paragraph, so the tail must keep flushing
before it — the fix is to flush only after translation proves the frame is a
real tool frame, not a reasoning frame.

These tests drive the REAL relay and the REAL streaming bridge end to end;
only the transport (SSE response / agent SDK) is a double. The RED cases fail
on the unfixed head because the unconditional flush emits ``sk-`` and then
the body verbatim.
"""

import functools
import json
import queue
import sys
import threading
import types
import uuid
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import helpers  # noqa: E402

_MISSING = object()

# Same split shape as the #8901 suite: a marker prefix held at a word start,
# then the key body on a later delta. Prefix and body are concatenated at
# import time so no contiguous token-shaped literal sits in this source file.
SPLIT_HEAD = "the key is " + "sk" + "-"
SPLIT_BODY = ("Ab3xY9" * 7)[:42]
REASON_TEXT = "checking the auth header"

# The reasoning frame that must NOT flush the token tail.
REASONING_FRAME = {"event": "reasoning.available", "text": REASON_TEXT}


@pytest.fixture(autouse=True)
def _isolate_memos():
    helpers._redact_fn_lru.cache_clear()
    helpers._might_contain_sensitive_text_lru.cache_clear()
    yield
    helpers._redact_fn_lru.cache_clear()
    helpers._might_contain_sensitive_text_lru.cache_clear()


@pytest.fixture
def fallback_redaction(monkeypatch):
    """Force the no-Agent fallback redactor — the path hosted CI runs.

    Mirrors the #8901 suite's fixture so this file pins the same masking path
    regardless of whether hermes-agent is installed on the host.
    """
    with mock.patch.dict(sys.modules, {"agent.redact": None}):
        fallback = helpers._build_redact_fn()
    assert fallback is not helpers._redact_fn_uncached, (
        "expected the fallback redactor, got the Agent-backed one"
    )
    lru = functools.lru_cache(maxsize=helpers._REDACT_CACHE_MAXSIZE)(fallback)
    monkeypatch.setattr(helpers, "_redact_fn_uncached", fallback)
    monkeypatch.setattr(helpers, "_redact_fn_lru", lru)
    monkeypatch.setattr(
        helpers, "_redaction_policy_state",
        helpers._redaction_policy_state_for(lru),
    )
    helpers._might_contain_sensitive_text_lru.cache_clear()
    yield
    helpers._might_contain_sensitive_text_lru.cache_clear()


def _joined(emitted, name):
    return "".join(
        data.get("text", "")
        for event_name, data in emitted
        if event_name == name and isinstance(data, dict)
    )


def _assert_key_not_reconstructable(emitted):
    """The split key must never leak a STANDALONE marker frame.

    The RED discrimination is the marker PREFIX leaving as its own token frame
    before the reasoning frame: on the unfixed head the unconditional flush
    emits exactly ``sk-`` into the clear, and a journal replay reconstructs
    the browser-visible prefix even though the #8901 cross-frame defence
    later masks the body. The fix must keep that prefix held inside the
    redactor window across the reasoning frame — only a REAL tool frame (or
    the terminal) may release it, and the terminal releases it only inside
    the whole-secret mask (``sk-Ab3...3xY9``), never as a bare ``sk-`` frame.
    """
    marker = SPLIT_HEAD.split()[-1]
    for name in ("token", "reasoning"):
        for event_name, data in emitted:
            if event_name != name or not isinstance(data, dict):
                continue
            text = data.get("text") or ""
            assert text != marker, (
                f"{name} events released the held marker prefix as a standalone "
                f"frame: {text!r}"
            )
            assert SPLIT_BODY not in text, (
                f"{name} events leaked the key body: {text!r}"
            )


# ── Gateway Runs relay ──────────────────────────────────────────────────────


class _FakeSseResponse:
    def __init__(self, lines):
        self._lines = list(lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter([line.encode() for line in self._lines])


def _relay_gateway_frames(frames, emitted):
    """Drive the REAL Runs relay; collect emitted (event_name, payload)."""
    from api import gateway_chat

    red = gateway_chat.StreamDeltaRedactor()

    def put_gateway_event(event_name, data):
        emitted.append(
            (event_name, dict(data) if isinstance(data, dict) else data)
        )

    lines = ["data: " + json.dumps(frame) for frame in frames]
    lines.append("data: [DONE]")
    gateway_chat._relay_gateway_run_events(
        _FakeSseResponse(lines),
        "same-session",
        "stream-1",
        "run-1",
        "http://gw.invalid",
        "",
        put_gateway_event=put_gateway_event,
        cancel_event=threading.Event(),
        delta_redactor=red,
    )
    return red


def test_gateway_reasoning_frame_keeps_the_token_tail_window(
    fallback_redaction,
):
    """A reasoning.available frame must not release a held token marker.

    Token delta ``"the key is sk-"`` holds ``sk-`` in the delta tail; the
    reasoning frame must keep that window so the body on the NEXT token delta
    is still pinned behind the marker. Unfixed head flushes ``sk-`` in the
    clear before the reasoning frame, so the body streams raw afterwards.
    """
    emitted = []
    _relay_gateway_frames(
        [
            {"event": "message.delta", "delta": SPLIT_HEAD},
            REASONING_FRAME,
            {"event": "message.delta", "delta": SPLIT_BODY},
            {"event": "run.completed", "output": "done"},
        ],
        emitted,
    )

    _assert_key_not_reconstructable(emitted)
    # The prose before the key must still stream whole.
    assert SPLIT_HEAD.split("sk")[0] in _joined(emitted, "token")
    # The reasoning frame must still surface.
    assert REASON_TEXT in _joined(emitted, "reasoning")


def test_gateway_real_tool_frame_flushes_the_token_tail_before_the_tool_row(
    fallback_redaction,
):
    """A REAL tool frame still closes the prose: the tail flushes pre-tool."""
    emitted = []
    _relay_gateway_frames(
        [
            {"event": "message.delta", "delta": SPLIT_HEAD},
            {
                "event": "tool.started",
                "tool": "read_file",
                "tool_call_id": "t1",
                "status": "running",
                "args": {"path": "README.md"},
            },
            {"event": "run.completed", "output": "done"},
        ],
        emitted,
    )

    names = [name for name, _ in emitted]
    assert "tool" in names, f"the relay must surface the tool frame: {emitted!r}"
    idx = names.index("tool")
    before_tool = _joined(emitted[:idx], "token")
    assert SPLIT_HEAD in before_tool, (
        f"the prose (with its tail) must complete before the tool row, got "
        f"{before_tool!r}"
    )


# ── Direct local-Agent bridge (on_tool) ─────────────────────────────────────


class _FakeSession:
    def __init__(self, session_id, stream_id):
        self.session_id = session_id
        self.title = "reasoning event boundary"
        self.workspace = "/tmp"
        self.model = "gpt-test"
        self.model_provider = None
        self.profile = None
        self.personality = None
        self.messages = []
        self.context_messages = []
        self.input_tokens = 0
        self.output_tokens = 0
        self.estimated_cost_usd = 0.0
        self.cache_read_tokens = 0
        self.cache_write_tokens = 0
        self.tool_calls = []
        self.gateway_routing = None
        self.gateway_routing_history = []
        self.active_stream_id = stream_id
        self.pending_user_message = "scan"
        self.pending_attachments = []
        self.pending_started_at = None
        self.context_length = 0
        self.threshold_tokens = 0
        self.last_prompt_tokens = 0
        self.llm_title_generated = True

    def save(self, *args, **kwargs):
        pass

    def compact(self):
        return {"session_id": self.session_id}


class _ScriptedAgent:
    """Fake SDK agent whose run_conversation replays a callback script.

    ``script`` items are ``("token", text)`` for stream_delta_callback,
    ``("tool", args_tuple)`` for tool_progress_callback (the SAME call shape
    the Hermes Agent SDK delivers to ``on_tool``), and ``("reasoning", text)``
    for reasoning_callback. The order is the test's: a token delta, then a
    reasoning frame, then the key body.
    """

    def __init__(
        self,
        model=None,
        provider=None,
        base_url=None,
        platform=None,
        quiet_mode=False,
        enabled_toolsets=None,
        fallback_model=None,
        session_id=None,
        session_db=None,
        prefill_messages=None,
        stream_delta_callback=None,
        reasoning_callback=None,
        tool_progress_callback=None,
        clarify_callback=None,
        interim_assistant_callback=None,
        script=None,
        **_kwargs,
    ):
        self.stream_delta_callback = stream_delta_callback
        self.reasoning_callback = reasoning_callback
        self.tool_progress_callback = tool_progress_callback
        self.interim_assistant_callback = interim_assistant_callback
        self.context_compressor = None
        self.session_prompt_tokens = 0
        self.session_completion_tokens = 0
        self.session_estimated_cost_usd = 0
        self.session_cache_read_tokens = 0
        self.session_cache_write_tokens = 0
        self.reasoning_config = None
        self.ephemeral_system_prompt = None
        self._last_error = None
        self.script = script or []

    def run_conversation(self, **kwargs):
        assert self.stream_delta_callback is not None
        for kind, payload in self.script:
            if kind == "token":
                self.stream_delta_callback(payload)
            elif kind == "tool":
                assert self.tool_progress_callback is not None
                self.tool_progress_callback(*payload)
            elif kind == "reasoning":
                assert self.reasoning_callback is not None
                self.reasoning_callback(payload)
        return {
            "messages": [
                {"role": "user", "content": kwargs.get("persist_user_message", "scan")},
                {"role": "assistant", "content": "done"},
            ]
        }

    def interrupt(self, _message):
        pass


def _drive_direct_stream(monkeypatch, script):
    """Drive the REAL api.streaming._run_agent_streaming with a scripted agent."""
    import api.streaming as streaming

    run_suffix = uuid.uuid4().hex[:8]
    fake_session = _FakeSession(
        "issue9226ev_" + run_suffix, "stream_issue9226ev_" + run_suffix
    )
    fake_stream_id = fake_session.active_stream_id
    fake_queue = queue.Queue()

    # Defined here so run_conversation closes over the test's script, exactly
    # like the #8901 suite's TokenAgent closes over its deltas.
    class ScriptedAgent(_ScriptedAgent):
        def run_conversation(self, **kwargs):
            assert self.stream_delta_callback is not None
            for kind, payload in script:
                if kind == "token":
                    self.stream_delta_callback(payload)
                elif kind == "tool":
                    assert self.tool_progress_callback is not None
                    self.tool_progress_callback(*payload)
                elif kind == "reasoning":
                    assert self.reasoning_callback is not None
                    self.reasoning_callback(payload)
            return {
                "messages": [
                    {"role": "user", "content": kwargs.get("persist_user_message", "scan")},
                    {"role": "assistant", "content": "done"},
                ]
            }

    fake_runtime_module = types.ModuleType("hermes_cli.runtime_provider")
    runtime_payload = {"provider": "openai", "base_url": None, "platform": None}
    runtime_payload["api_" + "key"] = "***"
    fake_runtime_module.__dict__["resolve_runtime_provider"] = mock.Mock(
        return_value=runtime_payload
    )
    fake_hermes_cli = types.ModuleType("hermes_cli")
    fake_hermes_cli.__dict__["runtime_provider"] = fake_runtime_module
    fake_hermes_state = types.ModuleType("hermes_state")
    fake_hermes_state.__dict__["SessionDB"] = mock.Mock(return_value=None)
    injected = {
        "hermes_cli": fake_hermes_cli,
        "hermes_cli.runtime_provider": fake_runtime_module,
        "hermes_state": fake_hermes_state,
    }
    saved = {k: sys.modules.get(k, _MISSING) for k in injected}
    sys.modules.update(injected)
    try:
        with mock.patch.multiple(
            "api.streaming",
            get_session=mock.Mock(return_value=fake_session),
            _get_ai_agent=mock.Mock(return_value=ScriptedAgent),
            resolve_model_provider=mock.Mock(
                return_value=("gpt-test", "openai", None)
            ),
        ), mock.patch("api.config.get_config", return_value={}), mock.patch(
            "api.config._resolve_cli_toolsets", return_value=[]
        ):
            streaming.STREAMS[fake_stream_id] = fake_queue
            streaming._run_agent_streaming(
                session_id=fake_session.session_id,
                msg_text="scan",
                model="gpt-test",
                workspace="/tmp",
                stream_id=fake_stream_id,
            )
    finally:
        streaming.STREAMS.pop(fake_stream_id, None)
        for k, prev in saved.items():
            if prev is _MISSING:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = prev

    return list(fake_queue.queue)


def test_direct_reasoning_frame_keeps_the_token_tail_window(
    fallback_redaction, monkeypatch
):
    """on_tool must not flush the delta tail before translating a reasoning frame.

    A token delta holds ``sk-``; the reasoning.available tool-progress frame
    must keep that window so the body on the next token delta is still pinned
    behind the marker. Unfixed head flushes at the top of on_tool, emitting
    ``sk-`` in the clear, so the body streams raw afterwards.
    """
    events = _drive_direct_stream(
        monkeypatch,
        [
            ("token", SPLIT_HEAD),
            ("tool", ("reasoning.available", None, REASON_TEXT, None)),
            ("token", SPLIT_BODY),
        ],
    )

    _assert_key_not_reconstructable(events)
    assert SPLIT_HEAD.split("sk")[0] in _joined(events, "token")
    assert REASON_TEXT in _joined(events, "reasoning")


def test_direct_real_tool_frame_flushes_the_token_tail_before_the_tool_row(
    fallback_redaction, monkeypatch
):
    """A REAL tool frame still closes the prose: the tail flushes pre-tool."""
    events = _drive_direct_stream(
        monkeypatch,
        [
            ("token", SPLIT_HEAD),
            (
                "tool",
                (
                    "tool.started",
                    "read_file",
                    "Reading README",
                    {"path": "README.md"},
                ),
            ),
        ],
    )

    names = [name for name, _ in events]
    assert "tool" in names, f"the bridge must surface the tool frame: {events!r}"
    idx = names.index("tool")
    before_tool = _joined(events[:idx], "token")
    assert SPLIT_HEAD in before_tool, (
        f"the prose (with its tail) must complete before the tool row, got "
        f"{before_tool!r}"
    )
