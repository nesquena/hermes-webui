"""#9226 round-2 review: reasoning-tail lifecycle at the session transport.

The round-1 work released the reasoning tail before every *snapshot read* and
before the runs-relay tool boundary. Two gaps remained in the session
transport path (SessionRelay -> outer chat worker):

1. A held reasoning tail crosses a tool boundary. ``SessionRelay.event``
   forwards ``tool.start`` / ``tool.complete`` without releasing the held
   reasoning tail first, so the reasoning before the tool arrives incomplete
   and the missing characters land after the tool row.
2. Terminal-error persistence runs before that tail is released. The outer
   ``except`` calls ``_settle_gateway_terminal_error`` (which snapshots and
   persists the partial turn) before ``put_gateway_event("apperror", ...)``
   releases the tail, so a failed turn saves the truncated reasoning although
   the subsequent live flush completes it.

These tests drive the REAL SessionRelay.event and the REAL outer session
worker; only the Gateway transport (connector / RPC) is a test double.
"""

import contextlib
import threading
import uuid

import pytest

from api import config as config_mod
from api import gateway_chat, gateway_sessions, streaming
from api.helpers import StreamDeltaRedactor


def _repo_path(*parts):
    import pathlib

    return pathlib.Path(__file__).resolve().parent.parent.joinpath(*parts)


REASONING = "Let me think"
SECRET_HEAD = "Authorization: Bearer sk-"


# ── 1. SessionRelay.event: a tool boundary closes the reasoning stream ──────


def _relay(emit, *, session_id="same-session", stream_id="stream-1"):
    relay = gateway_sessions.SessionRelay(
        session_id,
        stream_id,
        "/tmp/fake-home",
        {"session_id": session_id},
        emit,
        threading.Event(),
        lambda *a, **k: None,
        connector=lambda: None,
    )
    relay.receipt = {"admission_id": "adm-1"}
    return relay


def _frame(kind, *, seq=1, text=None):
    payload = {"text": text} if text is not None else {
        "name": "read_file",
        "tool_call_id": "t1",
        "args": {"path": "README.md"},
    }
    return {
        "session_id": "same-session",
        "admission_id": "adm-1",
        "seq": seq,
        "type": kind,
        "payload": payload,
    }


def _emit_wrapper(events, reasoning_redactor):
    """The production emit wrapper: redacts reasoning, forwards the rest."""

    def put_gateway_event(event_name, data):
        events.append((event_name, dict(data) if isinstance(data, dict) else data))

    def emit(event_name, data):
        redactor = reasoning_redactor if event_name == "reasoning" else None
        if (
            redactor is not None
            and isinstance(data, dict)
            and isinstance(data.get("text"), str)
        ):
            safe = redactor.feed(data["text"])
            if not safe:
                return
            data = {**data, "text": safe}
        put_gateway_event(event_name, data)

    return emit


def _reasoning_texts(events, *, before=None, after=None):
    out = []
    for name, data in events:
        if name != "reasoning" or not isinstance(data, dict):
            continue
        if before is not None and name == before:
            break
        out.append(data.get("text", ""))
    return out


def _tool_index(events, tool_event):
    names = [name for name, _ in events]
    return names.index(tool_event) if tool_event in names else None


def _drive_tool_boundary(kind, *, reasoning=REASONING):
    events = []
    red = StreamDeltaRedactor()
    relay = _relay(_emit_wrapper(events, red))
    relay.event(_frame("reasoning.delta", seq=1, text=reasoning))
    relay.event(_frame(kind, seq=2))
    return events, red


def test_tool_boundary_releases_the_reasoning_tail_before_the_tool_frame(outer_worker):
    """Through the REAL outer worker: reasoning completes before the tool row."""
    session, run, emitted = outer_worker
    run(
        [_frame("reasoning.delta", text=REASONING), _frame("tool.start")],
        fail=False,
    )
    # The live snapshot the reconnect path replays must hold the whole
    # reasoning by the time the tool row exists.
    assert _persisted_reasoning(session) == REASONING
    before_tool = _reasoning_before_tool(emitted)
    assert before_tool == REASONING, (
        "the reasoning frames the worker emitted BEFORE the tool row must carry "
        f"the whole text, got {before_tool!r}"
    )


def test_released_tail_is_not_fed_through_the_redactor_again(outer_worker):
    """The released text is already redacted: it must not re-enter feed().

    Re-feeding the flushed tail would re-open a tail window and hold the very
    text just released, so the reasoning before the tool row would arrive
    short (or duplicated) a second time.
    """
    session, run, emitted = outer_worker
    run(
        [_frame("reasoning.delta", text=REASONING), _frame("tool.start")],
        fail=False,
    )
    texts = [
        data.get("text", "")
        for name, data in emitted
        if name == "reasoning" and isinstance(data, dict)
    ]
    assert "".join(texts) == REASONING, (
        f"a double feed would duplicate or drop characters: {texts!r}"
    )


def test_released_tail_keeps_the_secret_masked(outer_worker):
    """A tail released at a tool boundary must still be masked."""
    session, run, emitted = outer_worker
    run(
        [_frame("reasoning.delta", text=SECRET_HEAD), _frame("tool.start")],
        fail=False,
    )
    joined = "".join(
        data.get("text", "")
        for name, data in emitted
        if name == "reasoning" and isinstance(data, dict)
    )
    assert "sk-" not in joined, f"a released tail leaked the marker prefix: {joined!r}"


def test_nonterminal_reconnect_keeps_the_tail_held(outer_worker):
    """A tool boundary closes the prose, but a plain stream does not.

    Releasing the tail on a non-boundary path would put a marker prefix in the
    clear while the rest arrives on the next connection.
    """
    session, run, emitted = outer_worker
    run([_frame("reasoning.delta", text=SECRET_HEAD)], fail=False)
    joined = "".join(
        data.get("text", "")
        for name, data in emitted
        if name == "reasoning" and isinstance(data, dict)
    )
    assert "sk-" not in joined, f"the prefix must stay held, got {joined!r}"


# ── 2. Outer worker: terminal-error persistence ────────────────────────────


class _FakeSession:
    def __init__(self, session_id, stream_id):
        self.session_id = session_id
        self.title = "boundary"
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
        self.pending_user_message = "hello"
        self.pending_attachments = []
        self.pending_started_at = None
        self.pending_user_source = None
        self.context_length = 0
        self.threshold_tokens = 0
        self.last_prompt_tokens = 0
        self.llm_title_generated = True
        self.reasoning_effort = None
        self.delegation_reservation = None

    def save(self, *args, **kwargs):
        pass

    def compact(self):
        return {"session_id": self.session_id}


@pytest.fixture
def outer_worker(monkeypatch):
    """Drive the REAL _run_gateway_chat_streaming with a fake transport."""
    import api.models as models

    session_id = "issue9226_" + uuid.uuid4().hex[:8]
    stream_id = "stream-" + uuid.uuid4().hex[:8]
    session = _FakeSession(session_id, stream_id)

    # A real stream channel so the worker is admitted (not the q-is-None path).
    queue = config_mod.create_stream_channel()
    with config_mod.STREAMS_LOCK:
        config_mod.STREAMS[stream_id] = queue
        config_mod.CANCEL_FLAGS[stream_id] = threading.Event()
        config_mod.STREAM_PARTIAL_TEXT[stream_id] = ""
        config_mod.STREAM_REASONING_TEXT[stream_id] = ""
        config_mod.STREAM_LIVE_TOOL_CALLS[stream_id] = []

    monkeypatch.setattr(models, "get_session", lambda sid, **kw: session)
    monkeypatch.setattr(gateway_chat, "get_session", lambda sid: session)
    monkeypatch.setattr(streaming, "get_session", lambda sid, **kw: session)
    monkeypatch.setattr(
        gateway_chat, "_get_session_agent_lock", lambda sid: contextlib.nullcontext()
    )
    monkeypatch.setattr(
        streaming, "_get_session_agent_lock", lambda sid: contextlib.nullcontext()
    )
    # The worker imports these from api.gateway_sessions at call time.
    monkeypatch.setattr(gateway_sessions, "config_for_session", lambda d: {})
    monkeypatch.setattr(gateway_sessions, "configured", lambda *a, **k: True)
    monkeypatch.setattr(
        gateway_chat, "_gateway_endpoint_for_profile", lambda p: ("http://gw.invalid", "")
    )
    monkeypatch.setattr(
        gateway_chat, "_gateway_reasoning_effort_for_request", lambda *a, **k: None
    )
    monkeypatch.setattr(gateway_chat, "_gateway_reasoning_body_fields", lambda *a, **k: {})
    monkeypatch.setattr(gateway_chat, "_gateway_use_runs_api_enabled", lambda cfg: True)
    monkeypatch.setattr(gateway_chat, "gateway_supports_approval", lambda *a, **k: True)
    monkeypatch.setattr(gateway_chat, "release_stream_owned_registries", lambda *a, **k: None)
    monkeypatch.setattr(gateway_chat, "release_gateway_stream_state", lambda *a, **k: None)

    # Capture what the worker actually puts on the stream queue, in order.
    emitted = []
    original_put = queue.put_nowait

    def _capture(item):
        try:
            event_name, data = item[0], item[1]
        except (TypeError, IndexError):
            return original_put(item)
        emitted.append((event_name, dict(data) if isinstance(data, dict) else data))
        return original_put(item)

    monkeypatch.setattr(queue, "put_nowait", _capture)

    def run(frames, *, fail, cancelled=False, stop_after=None):
        def fake_run_session(s, sid, text, *, emit, cancel, record, saved=None):
            relay = gateway_sessions.SessionRelay(
                s.session_id, sid, "/tmp/fake-home", {"session_id": s.session_id},
                emit, cancel, lambda *a, **k: None, connector=lambda: None,
            )
            relay.receipt = {"admission_id": "adm-1"}
            for index, frame in enumerate(frames, start=1):
                relay.event({**frame, "session_id": s.session_id, "seq": index})
                if stop_after == index:
                    assert streaming.cancel_stream(sid) is True
            if cancelled:
                # A cancelled run resolves with no final text; the worker then
                # settles through _settle_gateway_cancelled_turn.
                return None, {}, None
            if fail:
                raise gateway_sessions.SessionTransportError("boom")
            return "done", {}, None

        monkeypatch.setattr(gateway_sessions, "run_session", fake_run_session)
        gateway_chat._run_gateway_chat_streaming(
            session_id, "hello", "gpt-test", "/tmp", stream_id, model_provider=None,
        )

    yield session, run, emitted

    with config_mod.STREAMS_LOCK:
        config_mod.STREAMS.pop(stream_id, None)
        config_mod.CANCEL_FLAGS.pop(stream_id, None)
        config_mod.STREAM_PARTIAL_TEXT.pop(stream_id, None)
        config_mod.STREAM_REASONING_TEXT.pop(stream_id, None)
        getattr(config_mod, "STREAM_REASONING_CANCEL_TAIL", {}).pop(stream_id, None)
        config_mod.STREAM_LIVE_TOOL_CALLS.pop(stream_id, None)



def _reasoning_before_tool(emitted):
    """Join the reasoning frames the worker emitted BEFORE the tool row."""
    names = [name for name, _ in emitted]
    idx = next((i for i, n in enumerate(names) if n in ("tool", "tool_complete")), None)
    if idx is None:
        return ""
    return "".join(
        data.get("text", "")
        for name, data in emitted[:idx]
        if name == "reasoning" and isinstance(data, dict)
    )


def _persisted_reasoning(session):
    return "".join(
        msg.get("reasoning") or ""
        for msg in session.messages
        if isinstance(msg, dict) and msg.get("role") == "assistant"
    )


def test_failed_turn_persists_complete_reasoning_without_a_tool(outer_worker):
    session, run, _emitted = outer_worker
    run([_frame("reasoning.delta", text=REASONING)], fail=True)
    assert _persisted_reasoning(session) == REASONING, (
        "a terminal transport failure must persist the COMPLETE reasoning, got "
        f"{_persisted_reasoning(session)!r}"
    )


def test_failed_turn_persists_complete_reasoning_with_a_tool(outer_worker):
    session, run, _emitted = outer_worker
    run(
        [_frame("reasoning.delta", text=REASONING), _frame("tool.start")],
        fail=True,
    )
    assert _persisted_reasoning(session) == REASONING, (
        "with a tool boundary the failed turn must still persist the complete "
        f"reasoning, got {_persisted_reasoning(session)!r}"
    )


def test_successful_turn_orders_reasoning_before_the_tool(outer_worker):
    session, run, _emitted = outer_worker
    run(
        [_frame("reasoning.delta", text=REASONING), _frame("tool.start")],
        fail=False,
    )
    # A successful turn must settle with the reasoning intact too.
    assert _persisted_reasoning(session) == REASONING, (
        f"successful tool ordering must keep the reasoning whole, got "
        f"{_persisted_reasoning(session)!r}"
    )


# ── 3. Greptile round: split reasoning keys, cancellation, direct path ─────
#
# A tool boundary closes the reasoning stream; a reasoning delta CONTINUES it.
# Flushing before another reasoning delta releases a held marker prefix in the
# clear, and the key body that follows has no marker left to key on, so the
# browser and the replay journal reconstruct the whole key.

SPLIT_HEAD = "the key is sk-"
SPLIT_BODY = "ABCDEF1234567890abcdef"


class _FakeSseResponse:
    def __init__(self, lines):
        self._lines = list(lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter([line.encode() for line in self._lines])


def _relay_frames(frames, emitted):
    import json

    def put(event_name, data):
        emitted.append(
            (event_name, (data or {}).get("text", "") if isinstance(data, dict) else "")
        )

    lines = ["data: " + json.dumps(frame) for frame in frames]
    gateway_chat._relay_gateway_run_events(
        _FakeSseResponse(lines),
        "same-session",
        "stream-1",
        "run-1",
        "http://gw.invalid",
        "",
        put_gateway_event=put,
        cancel_event=threading.Event(),
    )


def test_consecutive_reasoning_frames_never_reassemble_a_split_key():
    """Two reasoning.available frames keep ONE tail window."""
    emitted = []
    _relay_frames(
        [
            {"event": "reasoning.available", "text": SPLIT_HEAD},
            {"event": "reasoning.available", "text": SPLIT_BODY},
            {"event": "run.completed", "output": "done"},
        ],
        emitted,
    )

    joined = "".join(text for name, text in emitted if name == "reasoning")
    assert SPLIT_BODY not in joined, (
        f"the key body must stay masked behind its marker, got {joined!r}"
    )
    assert not (SPLIT_HEAD.split()[-1] in joined and SPLIT_BODY in joined), (
        f"the split key must not be reconstructable, got {joined!r}"
    )


def test_real_tool_frame_still_releases_the_reasoning_tail():
    """The tool boundary must keep closing the reasoning stream."""
    emitted = []
    _relay_frames(
        [
            {"event": "reasoning.available", "text": REASONING},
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
    assert "tool" in names, f"the relay must surface the tool frame, got {emitted!r}"
    idx = names.index("tool")
    before_tool = "".join(
        text for name, text in emitted[:idx] if name == "reasoning"
    )
    assert before_tool == REASONING, (
        f"reasoning must be complete before the tool row, got {before_tool!r}"
    )


def test_cancelled_turn_persists_the_complete_reasoning(outer_worker):
    """An interruption after a held tail must not truncate the saved reasoning."""
    session, run, _emitted = outer_worker
    run([_frame("reasoning.delta", text=REASONING)], fail=False, cancelled=True)
    assert _persisted_reasoning(session) == REASONING, (
        "a cancelled turn must persist the complete reasoning, got "
        f"{_persisted_reasoning(session)!r}"
    )


def test_real_stop_persists_the_complete_reasoning(outer_worker):
    """Real Stop snapshots the held tail before the worker's later release."""
    session, run, emitted = outer_worker
    run(
        [_frame("reasoning.delta", text=REASONING)],
        fail=False,
        cancelled=True,
        stop_after=1,
    )
    assert _persisted_reasoning(session) == REASONING, (
        "Stop must persist the complete already-received reasoning, got "
        f"{_persisted_reasoning(session)!r}"
    )
    names = [name for name, _data in emitted]
    cancel_index = names.index("cancel")
    before_cancel = "".join(
        data.get("text", "")
        for name, data in emitted[:cancel_index]
        if name == "reasoning" and isinstance(data, dict)
    )
    assert before_cancel == "Let me thin", (
        "reading Stop's snapshot must not release the live tail early, got "
        f"{before_cancel!r}"
    )
    assert "reasoning" not in names[cancel_index + 1 :], (
        "Stop must keep the existing guard against late reasoning events, got "
        f"{emitted!r}"
    )


def test_real_stop_keeps_a_split_key_masked(outer_worker):
    """Stop's held-tail snapshot is redacted before it is persisted."""
    session, run, emitted = outer_worker
    run(
        [
            _frame("reasoning.delta", text=SPLIT_HEAD),
            _frame("reasoning.delta", text=SPLIT_BODY),
        ],
        fail=False,
        cancelled=True,
        stop_after=2,
    )
    persisted = _persisted_reasoning(session)
    assert SPLIT_BODY not in persisted, (
        f"Stop's cancellation snapshot leaked the key body: {persisted!r}"
    )
    assert not (SPLIT_HEAD.split()[-1] in persisted and SPLIT_BODY in persisted), (
        f"Stop's cancellation snapshot reassembled the split key: {persisted!r}"
    )
    live_reasoning = "".join(
        data.get("text", "")
        for name, data in emitted
        if name == "reasoning" and isinstance(data, dict)
    )
    assert SPLIT_BODY not in live_reasoning, (
        f"Stop must not permit a late reasoning frame carrying the body: {live_reasoning!r}"
    )


def test_cancelled_turn_keeps_a_split_key_masked(outer_worker):
    """Releasing for cancellation must not expose a secret body.

    A bare marker prefix ("sk-") has no key body, so releasing it is not a
    disclosure; what must never happen is the body leaving the stream, or the
    prefix and body being reassembled into the whole key.
    """
    session, run, emitted = outer_worker
    run(
        [
            _frame("reasoning.delta", text=SPLIT_HEAD),
            _frame("reasoning.delta", text=SPLIT_BODY),
        ],
        fail=False,
        cancelled=True,
    )
    joined = "".join(
        data.get("text", "")
        for name, data in emitted
        if name == "reasoning" and isinstance(data, dict)
    )
    assert SPLIT_BODY not in joined, (
        f"the cancellation release leaked the key body: {joined!r}"
    )
    assert not (SPLIT_HEAD.split()[-1] in joined and SPLIT_BODY in joined), (
        f"the split key must not be reconstructable after cancellation: {joined!r}"
    )


def test_direct_path_releases_the_reasoning_tail_before_a_real_tool_frame():
    """The direct chat-completions path has the same boundary contract.

    Its ``hermes.tool.progress`` branch emits REAL tool frames; without a
    release the reasoning that produced the tool reaches the page truncated
    and the missing characters land after the tool row (replay keeps that
    order). A reasoning frame translated out of that branch must NOT flush —
    it continues the same prose.
    """
    src = _repo_path("api", "gateway_chat.py").read_text(encoding="utf-8")
    branch = src.split('if sse_event == "hermes.tool.progress":', 1)
    assert len(branch) == 2, "the direct tool-progress branch must exist"
    body = branch[1].split('if sse_event == "reasoning.available":', 1)[0]

    assert "release_reasoning_tail()" in body, (
        "the direct path must release the held reasoning tail before a real "
        "tool frame, as the session and runs paths do"
    )
    # The release must sit in the REAL-tool arm, after the reasoning arm's
    # early `continue`, so a reasoning delta never flushes its own window.
    reasoning_arm, tool_arm = body.split("elif stream_id in STREAM_LIVE_TOOL_CALLS:", 1)
    assert "release_reasoning_tail()" not in reasoning_arm, (
        "a reasoning delta must not flush the tail before feeding the next "
        "delta — that reassembles a split key"
    )
    assert "release_reasoning_tail()" in tool_arm, (
        "the real tool arm must release the tail before the tool row"
    )
