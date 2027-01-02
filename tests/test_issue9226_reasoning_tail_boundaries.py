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
import copy
import json
import threading
import uuid

import pytest

from api import config as config_mod
from api import gateway_chat, gateway_sessions, streaming
from api.helpers import StreamDeltaRedactor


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
        self.gateway_run = None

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


def test_session_rpc_tool_boundary_flushes_token_tail_before_tool(outer_worker):
    """The session-RPC emit wrapper must close visible prose before a tool row."""
    session, run, emitted = outer_worker
    run(
        [_frame("message.delta", text=SPLIT_HEAD), _frame("tool.start")],
        fail=False,
    )
    names = [name for name, _ in emitted]
    assert "tool" in names, f"the session-RPC tool frame must surface: {emitted!r}"
    idx = names.index("tool")
    before_tool = "".join(
        data.get("text", "")
        for name, data in emitted[:idx]
        if name == "token" and isinstance(data, dict)
    )
    assert SPLIT_HEAD in before_tool, (
        "the held token tail must be flushed BEFORE the session-RPC tool row, "
        f"got {before_tool!r}"
    )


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
    assert before_cancel == REASONING, (
        "the whole reasoning delta must stream before Stop (its tail is not a "
        f"marker opening at a word start), got {before_cancel!r}"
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


# ── 4. Round-3 review: direct & Runs reasoning feeds must refresh Stop's ─────
#    held-tail projection (STREAM_REASONING_CANCEL_TAIL).
#
# cancel_stream() snapshots STREAM_REASONING_TEXT + STREAM_REASONING_CANCEL_TAIL
# under STREAMS_LOCK. Every reasoning feed that can precede a Stop must keep
# that projection current, or the persisted partial loses the held marker
# prefix: the direct chat-completions branch and the Runs relay fed
# reasoning_redactor.feed() directly (no projection refresh), so a real Stop
# after "Let me think" saved "Let me thin". These tests drive the REAL worker,
# the REAL Stop (streaming.cancel_stream from the test thread) and the REAL
# session-save seam; only the Gateway transport (SSE response) is a double.


class _PauseSseResponse:
    """Yield the first frame, then pause until ``resume`` fires.

    The worker consumes frame 1 (feeding the reasoning redactor) and blocks
    on the next read; ``processed`` then tells the test thread the feed is
    done, so the REAL cancel_stream() snapshot happens strictly after the
    reasoning feed and before any flush. After ``resume``, a blank line +
    [DONE] let the worker's cancel check run deterministically.
    """

    def __init__(self, lines, processed, resume):
        self._lines = list(lines)
        self._processed = processed
        self._resume = resume

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        for line in self._lines:
            yield line
        if self._processed is not None:
            # The worker consumed every supplied frame (the last feed is done)
            # and is now blocked on the next read.
            self._processed.set()
        if self._resume is not None:
            if not self._resume.wait(30):
                raise AssertionError("resume signal timed out")
        yield b"\n"
        yield b"data: [DONE]\n\n"


def _sse_lines(frames):
    return [b"data: " + json.dumps(frame).encode("utf-8") + b"\n\n" for frame in frames]


def _assistant_reasoning(messages):
    return "".join(
        msg.get("reasoning") or ""
        for msg in messages
        if isinstance(msg, dict) and msg.get("role") == "assistant"
    )


@pytest.fixture
def gateway_stop_worker(monkeypatch, tmp_path):
    """Real _run_gateway_chat_streaming (direct or Runs branch) + real Stop.

    The worker runs on its own thread; the test thread calls the REAL
    streaming.cancel_stream() after the first reasoning frame is consumed,
    then joins the worker. Session.save() writes a real sidecar under
    ``tmp_path`` and ``saved`` collects fresh Session.load() reads from disk.
    """
    import api.models as models

    session_id = "issue9226sw_" + uuid.uuid4().hex[:8]
    stream_id = "stream-" + uuid.uuid4().hex[:8]
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    saved = []

    class ReloadingSession(models.Session):
        def save(self, *args, **kwargs):
            super().save(*args, **kwargs)
            reloaded = models.Session.load(self.session_id)
            assert reloaded is not None, "Session.save() must write a reloadable sidecar"
            saved.append(copy.deepcopy(reloaded.messages))

    session = ReloadingSession(
        session_id=session_id,
        title="boundary",
        workspace="/tmp",
        model="gpt-test",
        active_stream_id=stream_id,
        pending_user_message="hello",
        context_length=0,
        threshold_tokens=0,
        last_prompt_tokens=0,
        llm_title_generated=True,
    )

    queue = config_mod.create_stream_channel()
    with config_mod.STREAMS_LOCK:
        config_mod.STREAMS[stream_id] = queue
        config_mod.CANCEL_FLAGS[stream_id] = threading.Event()
        config_mod.STREAM_PARTIAL_TEXT[stream_id] = ""
        config_mod.STREAM_REASONING_TEXT[stream_id] = ""
        getattr(config_mod, "STREAM_REASONING_CANCEL_TAIL", {})[stream_id] = ""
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
    monkeypatch.setattr(gateway_sessions, "config_for_session", lambda d: {})
    monkeypatch.setattr(
        gateway_chat, "_gateway_endpoint_for_profile", lambda p: ("http://gw.invalid", "")
    )
    monkeypatch.setattr(
        gateway_chat, "_gateway_reasoning_effort_for_request", lambda *a, **k: None
    )
    monkeypatch.setattr(gateway_chat, "_gateway_reasoning_body_fields", lambda *a, **k: {})
    monkeypatch.setattr(gateway_chat, "gateway_approval_unavailable_reason", lambda *a, **k: None)
    monkeypatch.setattr(gateway_chat, "release_stream_owned_registries", lambda *a, **k: None)
    monkeypatch.setattr(gateway_chat, "release_gateway_stream_state", lambda *a, **k: None)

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

    def run(lines, mode):
        processed = threading.Event()
        resume = threading.Event()
        resp = _PauseSseResponse(lines, processed, resume)
        if mode == "direct":
            # Legacy /v1/chat/completions lane: `configured` False and Runs
            # opt-in False route the worker to the direct SSE loop.
            monkeypatch.setattr(gateway_sessions, "configured", lambda *a, **k: False)
            monkeypatch.setattr(gateway_chat, "_gateway_use_runs_api_enabled", lambda cfg: False)
            monkeypatch.setattr(gateway_chat, "gateway_supports_approval", lambda *a, **k: False)

            def fake_urlopen(req, timeout=0):
                return resp

            monkeypatch.setattr(gateway_chat.urllib.request, "urlopen", fake_urlopen)
        elif mode == "runs":
            # Runs lane: `configured` False but the Runs opt-in True routes the
            # worker through _run_gateway_runs_api_streaming -> the REAL
            # _relay_gateway_run_events. Only the transport (POST admit and the
            # events socket) is replaced; the relay, redactors and Stop are real.
            monkeypatch.setattr(gateway_sessions, "configured", lambda *a, **k: False)
            monkeypatch.setattr(gateway_chat, "_gateway_use_runs_api_enabled", lambda cfg: True)
            monkeypatch.setattr(gateway_chat, "gateway_supports_approval", lambda *a, **k: True)
            monkeypatch.setattr(gateway_chat, "_admit_gateway_run", lambda *a, **k: "run-1")
            monkeypatch.setattr(gateway_chat, "_open_gateway_run_events", lambda *a, **k: resp)
        else:
            raise AssertionError(f"unknown mode {mode!r}")

        thread = threading.Thread(
            target=gateway_chat._run_gateway_chat_streaming,
            args=(session_id, "hello", "gpt-test", "/tmp", stream_id),
            kwargs={"model_provider": None},
            daemon=True,
        )
        thread.start()
        assert processed.wait(20), (
            "worker must consume the first reasoning frame within the timeout"
        )
        # Real Stop: sets the cancel Event, snapshots the buffers under
        # STREAMS_LOCK and persists the partial via the session save seam.
        assert streaming.cancel_stream(stream_id) is True, "real Stop must cancel"
        resume.set()
        thread.join(20)
        assert not thread.is_alive(), "worker must exit after Stop"

    yield session, run, emitted, saved

    with config_mod.STREAMS_LOCK:
        config_mod.STREAMS.pop(stream_id, None)
        config_mod.CANCEL_FLAGS.pop(stream_id, None)
        config_mod.STREAM_PARTIAL_TEXT.pop(stream_id, None)
        config_mod.STREAM_REASONING_TEXT.pop(stream_id, None)
        getattr(config_mod, "STREAM_REASONING_CANCEL_TAIL", {}).pop(stream_id, None)
        config_mod.STREAM_LIVE_TOOL_CALLS.pop(stream_id, None)
        config_mod.AGENT_INSTANCES.pop(stream_id, None)
        config_mod.STREAM_LAST_EVENT_ID.pop(stream_id, None)


def _saved_snapshots_reasoning(saved):
    """Reasoning text from the LAST save snapshot (the persisted session)."""
    assert saved, "the cancel path must persist the session"
    return _assistant_reasoning(saved[-1])


def test_direct_reasoning_content_chunk_real_stop_persists_complete_reasoning(gateway_stop_worker):
    """Direct chat-completions choices[].delta.reasoning_content + real Stop.

    One chunk carries BOTH reasoning_content='Let me think' and content='hel';
    the stream is still open when a separate thread calls the real
    cancel_stream(). The persisted session must carry the whole reasoning, not
    the held-tail-truncated 'Let me thin'.
    """
    _session, run, _emitted, saved = gateway_stop_worker
    run(
        _sse_lines(
            [
                {
                    "choices": [
                        {"delta": {"reasoning_content": REASONING, "content": "hel"}}
                    ]
                }
            ]
        ),
        mode="direct",
    )
    assert _saved_snapshots_reasoning(saved) == REASONING, (
        "a real Stop after a direct reasoning_content chunk must persist the "
        f"COMPLETE reasoning, got {_saved_snapshots_reasoning(saved)!r}"
    )


def test_direct_reasoning_available_real_stop_persists_complete_reasoning(gateway_stop_worker):
    """Control: the direct lane's reasoning.available producer is complete too.

    The direct branch already routes reasoning.available through
    feed_reasoning(); with a real Stop the persisted reasoning must be whole.
    """
    _session, run, _emitted, saved = gateway_stop_worker
    run(
        [
            b"event: reasoning.available\n",
            b'data: {"text": "Let me think"}\n\n',
        ],
        mode="direct",
    )
    assert _saved_snapshots_reasoning(saved) == REASONING, (
        "a real Stop after direct reasoning.available must persist the "
        f"COMPLETE reasoning, got {_saved_snapshots_reasoning(saved)!r}"
    )


def test_runs_reasoning_available_real_stop_persists_complete_reasoning(gateway_stop_worker):
    """Runs relay reasoning.available producer + real Stop.

    The relay translates reasoning.available into a reasoning frame by feeding
    the shared reasoning redactor; the feed must refresh Stop's held-tail
    projection or the persisted partial truncates ('Let me thin').
    """
    _session, run, _emitted, saved = gateway_stop_worker
    run(
        _sse_lines([{"event": "reasoning.available", "text": REASONING}]),
        mode="runs",
    )
    assert _saved_snapshots_reasoning(saved) == REASONING, (
        "a real Stop after a Runs reasoning.available frame must persist the "
        f"COMPLETE reasoning, got {_saved_snapshots_reasoning(saved)!r}"
    )


def test_runs_reasoning_delta_real_stop_persists_complete_reasoning(gateway_stop_worker):
    """Runs relay OpenAI-chunk reasoning producer + real Stop.

    A choices[].delta.reasoning_content chunk inside the Runs events stream
    feeds the generic reasoning-delta branch; that feed must refresh Stop's
    held-tail projection or the persisted partial truncates.
    """
    _session, run, _emitted, saved = gateway_stop_worker
    run(
        _sse_lines(
            [
                {
                    "choices": [
                        {"delta": {"reasoning_content": REASONING}}
                    ]
                }
            ]
        ),
        mode="runs",
    )
    assert _saved_snapshots_reasoning(saved) == REASONING, (
        "a real Stop after a Runs reasoning.delta chunk must persist the "
        f"COMPLETE reasoning, got {_saved_snapshots_reasoning(saved)!r}"
    )


@pytest.mark.parametrize(
    ("mode", "frames"),
    [
        (
            "direct",
            [
                {"choices": [{"delta": {"reasoning_content": SPLIT_HEAD}}]},
                {"choices": [{"delta": {"reasoning_content": SPLIT_BODY}}]},
            ],
        ),
        (
            "runs-available",
            [
                {"event": "reasoning.available", "text": SPLIT_HEAD},
                {"event": "reasoning.available", "text": SPLIT_BODY},
            ],
        ),
        (
            "runs-delta",
            [
                {"choices": [{"delta": {"reasoning_content": SPLIT_HEAD}}]},
                {"choices": [{"delta": {"reasoning_content": SPLIT_BODY}}]},
            ],
        ),
    ],
)
def test_gateway_stop_projection_keeps_split_reasoning_masked(
    gateway_stop_worker, mode, frames
):
    """Every refreshed projection is redacted, and Stop emits no late reasoning."""
    _session, run, emitted, saved = gateway_stop_worker
    run(_sse_lines(frames), mode="runs" if mode.startswith("runs") else "direct")

    persisted = _saved_snapshots_reasoning(saved)
    assert SPLIT_BODY not in persisted, (
        f"Stop's held-tail projection leaked the key body: {persisted!r}"
    )
    assert not (SPLIT_HEAD.split()[-1] in persisted and SPLIT_BODY in persisted), (
        f"Stop's projection reassembled the split key: {persisted!r}"
    )
    live_reasoning = "".join(
        data.get("text", "")
        for name, data in emitted
        if name == "reasoning" and isinstance(data, dict)
    )
    assert SPLIT_BODY not in live_reasoning, (
        f"Stop must not permit a late reasoning frame carrying the body: {live_reasoning!r}"
    )
    names = [name for name, _data in emitted]
    cancel_index = names.index("cancel")
    assert "reasoning" not in names[cancel_index + 1 :], (
        f"Stop must keep the guard against late reasoning events: {emitted!r}"
    )


# ── 5. Greptile round-4: feed + projection + mirror share STREAMS_LOCK ─────
#
# cancel_stream() snapshots STREAM_REASONING_TEXT + STREAM_REASONING_CANCEL_TAIL
# under STREAMS_LOCK. Before the fix the reasoning producer advanced the
# redactor, refreshed the projection, and only later appended the released
# text to the mirror — three steps outside that lock. A Stop interleaving
# between them could snapshot a pair from different moments (old mirror + new
# held tail drops the text just released) and persist truncated reasoning.
#
# The tests below pause INSIDE that producer section, between redactor.feed()
# and the projection/mirror writes, by hooking StreamDeltaRedactor.snapshot_tail
# (called by the shared feed helper after feed() and before either write).
# With the shared synchronization boundary the REAL Stop blocks on STREAMS_LOCK
# until the whole update lands, then snapshots the complete reasoning.


class _GatedSseResponse:
    """Yield the first frame, then wait on ``gate`` before the next line.

    After ``resume`` lets the paused producer finish, the worker must not race
    ahead to a successful-terminal writeback before Stop returns; the gate
    holds the socket read open until the Stop has completed.
    """

    def __init__(self, lines, gate):
        self._lines = list(lines)
        self._gate = gate

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        for index, line in enumerate(self._lines):
            if index == 1 and self._gate is not None:
                if not self._gate.wait(30):
                    raise AssertionError("SSE gate timed out")
            yield line


@pytest.fixture
def gateway_stop_snapshot_race(monkeypatch, tmp_path):
    """Real _run_gateway_chat_streaming + real Stop with a mid-feed pause."""
    import api.models as models

    session_id = "issue9226race_" + uuid.uuid4().hex[:8]
    stream_id = "stream-" + uuid.uuid4().hex[:8]
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    saved = []

    class ReloadingSession(models.Session):
        def save(self, *args, **kwargs):
            super().save(*args, **kwargs)
            reloaded = models.Session.load(self.session_id)
            assert reloaded is not None, "Session.save() must write a reloadable sidecar"
            saved.append(copy.deepcopy(reloaded.messages))

    session = ReloadingSession(
        session_id=session_id,
        title="race",
        workspace="/tmp",
        model="gpt-test",
        active_stream_id=stream_id,
        pending_user_message="hello",
        context_length=0,
        threshold_tokens=0,
        last_prompt_tokens=0,
        llm_title_generated=True,
    )

    queue = config_mod.create_stream_channel()
    with config_mod.STREAMS_LOCK:
        config_mod.STREAMS[stream_id] = queue
        config_mod.CANCEL_FLAGS[stream_id] = threading.Event()
        config_mod.STREAM_PARTIAL_TEXT[stream_id] = ""
        config_mod.STREAM_REASONING_TEXT[stream_id] = ""
        getattr(config_mod, "STREAM_REASONING_CANCEL_TAIL", {})[stream_id] = ""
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
    monkeypatch.setattr(gateway_sessions, "config_for_session", lambda d: {})
    monkeypatch.setattr(
        gateway_chat, "_gateway_endpoint_for_profile", lambda p: ("http://gw.invalid", "")
    )
    monkeypatch.setattr(
        gateway_chat, "_gateway_reasoning_effort_for_request", lambda *a, **k: None
    )
    monkeypatch.setattr(gateway_chat, "_gateway_reasoning_body_fields", lambda *a, **k: {})
    monkeypatch.setattr(gateway_chat, "release_stream_owned_registries", lambda *a, **k: None)
    monkeypatch.setattr(gateway_chat, "release_gateway_stream_state", lambda *a, **k: None)

    def run(lines, mode):
        entered = threading.Event()
        resume = threading.Event()
        gate = threading.Event()
        original_snapshot_tail = gateway_chat.StreamDeltaRedactor.snapshot_tail
        paused = {"hit": False}

        def paused_snapshot_tail(self):
            value = original_snapshot_tail(self)
            if not paused["hit"]:
                paused["hit"] = True
                entered.set()
                assert resume.wait(30), "snapshot_tail pause timed out"
            return value

        # Patch the class bound in api.gateway_chat, not the module-level
        # import from helpers: another test reloads api.helpers, which swaps
        # the module attribute while gateway_chat keeps its imported class.
        monkeypatch.setattr(
            gateway_chat.StreamDeltaRedactor, "snapshot_tail", paused_snapshot_tail
        )
        resp = _GatedSseResponse(lines, gate)
        if mode == "direct":
            monkeypatch.setattr(gateway_sessions, "configured", lambda *a, **k: False)
            monkeypatch.setattr(gateway_chat, "_gateway_use_runs_api_enabled", lambda cfg: False)
            monkeypatch.setattr(gateway_chat, "gateway_supports_approval", lambda *a, **k: False)
            monkeypatch.setattr(
                gateway_chat.urllib.request, "urlopen", lambda req, timeout=0: resp
            )
        elif mode == "runs":
            monkeypatch.setattr(gateway_sessions, "configured", lambda *a, **k: False)
            monkeypatch.setattr(gateway_chat, "_gateway_use_runs_api_enabled", lambda cfg: True)
            monkeypatch.setattr(gateway_chat, "gateway_supports_approval", lambda *a, **k: True)
            monkeypatch.setattr(gateway_chat, "_admit_gateway_run", lambda *a, **k: "run-1")
            monkeypatch.setattr(gateway_chat, "_open_gateway_run_events", lambda *a, **k: resp)
        else:
            raise AssertionError(f"unknown mode {mode!r}")

        thread = threading.Thread(
            target=gateway_chat._run_gateway_chat_streaming,
            args=(session_id, "hello", "gpt-test", "/tmp", stream_id),
            kwargs={"model_provider": None},
            daemon=True,
        )
        thread.start()
        return thread, entered, resume, gate

    yield session, stream_id, run, saved

    with config_mod.STREAMS_LOCK:
        config_mod.STREAMS.pop(stream_id, None)
        config_mod.CANCEL_FLAGS.pop(stream_id, None)
        config_mod.STREAM_PARTIAL_TEXT.pop(stream_id, None)
        config_mod.STREAM_REASONING_TEXT.pop(stream_id, None)
        getattr(config_mod, "STREAM_REASONING_CANCEL_TAIL", {}).pop(stream_id, None)
        config_mod.STREAM_LIVE_TOOL_CALLS.pop(stream_id, None)
        config_mod.AGENT_INSTANCES.pop(stream_id, None)
        config_mod.STREAM_LAST_EVENT_ID.pop(stream_id, None)


@pytest.mark.parametrize(
    ("mode", "lines"),
    [
        (
            "direct",
            _sse_lines([{"choices": [{"delta": {"reasoning_content": REASONING}}]}])
            + [b"data: [DONE]\n\n"],
        ),
        (
            "runs",
            _sse_lines(
                [
                    {"event": "reasoning.available", "text": REASONING},
                    {"event": "run.completed", "output": "done"},
                ]
            ),
        ),
    ],
)
def test_stop_cannot_snapshot_between_feed_and_snapshot_input_updates(
    gateway_stop_snapshot_race, mode, lines
):
    """Stop must share the producer's STREAMS_LOCK boundary (Greptile round-4).

    Pause the reasoning feed right after redactor.feed() advances the tail and
    before the held-tail projection / released mirror are updated, then have a
    real Stop try to snapshot. With the old unsynchronised code Stop completed
    immediately and persisted the pre-feed pair (missing the feed's text); with
    the shared lock Stop blocks until the feed's whole critical section lands
    and persists the complete reasoning.
    """
    _session, stream_id, run, saved = gateway_stop_snapshot_race
    thread, entered, resume, gate = run(lines, mode)
    assert entered.wait(20), "worker must reach the reasoning feed's snapshot_tail call"

    stop_started = threading.Event()
    stop_done = threading.Event()
    stop_result = []

    def _stop():
        stop_started.set()
        stop_result.append(streaming.cancel_stream(stream_id))
        stop_done.set()

    stopper = threading.Thread(target=_stop, daemon=True)
    stopper.start()
    assert stop_started.wait(10), "Stop thread must start"
    assert not stop_done.wait(0.5), (
        "Stop returned while the reasoning feed sat between the redactor "
        "advance and the projection/mirror updates"
    )

    resume.set()
    assert stop_done.wait(20), "Stop must complete after the feed critical section"
    assert stop_result == [True], "real Stop must cancel the live stream"
    gate.set()
    thread.join(20)
    assert not thread.is_alive(), "worker must exit after Stop"
    assert _saved_snapshots_reasoning(saved) == REASONING, (
        "Stop interleaving must persist the COMPLETE reasoning, got "
        f"{_saved_snapshots_reasoning(saved)!r}"
    )
