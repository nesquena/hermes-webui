"""Regression tests for the accepted/drained/leftover steer sequence contract."""
import json
import re
from tests._jsfn import function_body, node_config
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from api import streaming
from tests import test_steer_worker_boundaries as boundaries

worker_scene = boundaries.worker_scene
REPO_ROOT = Path(__file__).resolve().parent.parent
NODE, NODE_AVAILABLE = node_config()


def _sequence_agent(texts=(), session_id="session-1", steer_ids=None):
    SteerPart = pytest.importorskip("agent.interrupt_control").SteerPart

    ids = list(steer_ids or [f"steer-{i + 1}" for i in range(len(texts))])
    parts = [
        SteerPart(None, text, steer_id=steer_id, session_id=session_id)
        for text, steer_id in zip(texts, ids)
    ]
    agent = SimpleNamespace(
        session_id=session_id,
        _pending_steer_parts=parts,
        _pending_steer="\n".join(texts) or None,
        _pending_steer_lock=threading.Lock(),
    )

    def drain():
        with agent._pending_steer_lock:
            remaining = list(agent._pending_steer_parts)
            if not remaining:
                return None
            part = remaining.pop(0)
            agent._pending_steer_parts = remaining
            agent._pending_steer = "\n".join(p.text for p in remaining) or None
            agent._steer_last_drain = (part.text, [part])
            return part.text

    agent._drain_pending_steer = drain
    return agent


def _set_sequence_drain(agent, text, steer_id, session_id="session-1"):
    SteerPart = pytest.importorskip("agent.interrupt_control").SteerPart

    part = SteerPart(None, text, steer_id=steer_id, session_id=session_id)
    agent._steer_last_drain = (text, [part])


def test_acceptance_is_not_a_drain_promotion():
    events = []
    agent = SimpleNamespace(
        _webui_steer_emit=lambda text, phase="drain", steer_id=None, session_id=None: events.append(
            (text, phase, steer_id, session_id)
        ),
        _webui_steer_emitted=set(),
    )

    streaming._emit_acceptance(
        agent, "a whole sentence of guidance", "session-1", "steer-1"
    )

    assert events == [("a whole sentence of guidance", "acceptance", "steer-1", "session-1")]
    assert agent._webui_steer_emitted == set(), (
        "acceptance must not claim the steer was already drained"
    )


def test_activation_is_required_for_stream_promotion():
    """A drain return value is not visible activation; the callback is required."""
    events = []
    agent = _sequence_agent(["guidance"], session_id="session")
    streaming._install_webui_steer_hooks(
        agent, lambda event, data: events.append((event, data)), "session"
    )

    assert agent._drain_pending_steer() == "guidance"
    assert events == []

    agent._webui_steer_activated("guidance", "session")
    assert [(event, data["phase"]) for event, data in events] == [
        ("steer_delivered", "drain")
    ]
    assert events[0][1]["text"] == "guidance"
    assert events[0][1]["session_id"] == "session"
    assert events[0][1]["steer_id"] == "steer-1"


def test_real_agent_row_append_emits_webui_activation():
    """The installed agent, not a test callback, drives WebUI promotion."""
    pytest.importorskip("agent.interrupt_control")
    run_agent = pytest.importorskip("run_agent")
    from agent.agent_runtime_helpers import apply_pending_steer_to_tool_results

    agent = object.__new__(run_agent.AIAgent)
    agent._pending_steer = None
    agent._pending_steer_lock = threading.Lock()
    agent._pending_steer_parts = []
    agent.steer("applied guidance", steer_id="steer-applied", session_id="integration-session")
    events = []
    streaming._install_webui_steer_hooks(
        agent, lambda event, data: events.append((event, data)), "integration-session"
    )
    messages = [{"role": "tool", "content": "tool output", "tool_call_id": "1"}]

    apply_pending_steer_to_tool_results(agent, messages, num_tool_msgs=1)

    assert messages[-1]["role"] == "user"
    assert [(event, data["phase"]) for event, data in events] == [
        ("steer_delivered", "drain")
    ]
    assert events[0][1]["text"] == "applied guidance"
    assert events[0][1]["session_id"] == "integration-session"
    assert agent._pending_steer is None


def test_real_agent_and_webui_activate_one_steer_per_boundary():
    """Two queued steers require two real agent/WebUI activation boundaries."""
    pytest.importorskip("agent.interrupt_control")
    run_agent = pytest.importorskip("run_agent")
    from agent.agent_runtime_helpers import apply_pending_steer_to_tool_results

    agent = object.__new__(run_agent.AIAgent)
    agent._pending_steer = None
    agent._pending_steer_lock = threading.Lock()
    agent._pending_steer_parts = []
    agent.steer("first steer", steer_id="steer-first", session_id="integration-session")
    agent.steer("second steer", steer_id="steer-second", session_id="integration-session")
    events = []
    streaming._install_webui_steer_hooks(
        agent, lambda event, data: events.append((event, data)), "integration-session"
    )

    first_messages = [{"role": "tool", "content": "first tool", "tool_call_id": "1"}]
    apply_pending_steer_to_tool_results(agent, first_messages, num_tool_msgs=1)
    assert "first steer" in first_messages[-1]["content"]
    assert agent._pending_steer == "second steer"

    second_messages = [{"role": "tool", "content": "second tool", "tool_call_id": "2"}]
    apply_pending_steer_to_tool_results(agent, second_messages, num_tool_msgs=1)
    assert "second steer" in second_messages[-1]["content"]
    assert agent._pending_steer is None
    assert [data["text"] for event, data in events if event == "steer_delivered"] == [
        "first steer", "second steer"
    ]


def test_steer_events_carry_attempt_id_through_acceptance_and_drain():
    events = []
    agent = _sequence_agent()
    streaming._install_webui_steer_hooks(
        agent, lambda event, data: events.append((event, data)), "session-1"
    )
    text = "inspect\n\n[Attached files: /uploads/a.txt]"
    _set_sequence_drain(agent, text, "41")
    streaming._emit_acceptance(agent, text, "session-1", "41")
    agent._webui_steer_activated(text, "session-1")
    assert [data.get("steer_id") for event, data in events] == ["41", "41"], events
    assert [data["phase"] for event, data in events] == ["acceptance", "drain"], events
    assert all(data["session_id"] == "session-1" for event, data in events)


def test_same_text_steer_activations_use_distinct_attempt_ids():
    events = []
    agent = _sequence_agent()
    streaming._install_webui_steer_hooks(
        agent, lambda event, data: events.append((event, data)), "session-1"
    )
    for steer_id in ("1", "2"):
        _set_sequence_drain(agent, "inspect", steer_id)
        streaming._emit_acceptance(agent, "inspect", "session-1", steer_id)
        agent._webui_steer_activated("inspect", "session-1")
    assert [data.get("steer_id") for event, data in events if data["phase"] == "drain"] == [
        "1", "2"
    ], events


def test_reinstall_does_not_reuse_an_old_same_text_acceptance_id():
    events = []
    agent = _sequence_agent()
    streaming._install_webui_steer_hooks(
        agent, lambda event, data: events.append((event, data)), "session-1"
    )
    streaming._emit_acceptance(agent, "inspect", "session-1", "1")

    # A cached agent can be reinstalled for a later turn with a new attempt.
    streaming._install_webui_steer_hooks(
        agent, lambda event, data: events.append((event, data)), "session-1"
    )
    _set_sequence_drain(agent, "inspect", "2")
    streaming._emit_acceptance(agent, "inspect", "session-1", "2")
    agent._webui_steer_activated("inspect", "session-1")

    assert [data.get("steer_id") for event, data in events if data["phase"] == "drain"] == [
        "2"
    ], events


def test_completion_returns_never_drained_steer_as_leftover(worker_scene):
    pytest.importorskip("agent.interrupt_control")
    scene = worker_scene

    def running():
        scene.agent.session_id = "compressed-child"
        scene.agent.steer("a whole sentence that was never processed", steer_id="steer-unprocessed", session_id="original")

    scene.on_run = running
    scene.run()

    events = list(scene.events.queue)
    delivered = [data["text"] for event, data in events if event == "steer_delivered"]
    leftovers = [data["text"] for event, data in events if event == "pending_steer_leftover"]
    assert delivered == [], delivered
    assert leftovers == ["a whole sentence that was never processed"], leftovers


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_leftover_cannot_be_promoted_by_stale_drain_flag():
    commands = (REPO_ROOT / "static" / "commands.js").read_text(encoding="utf-8")
    names = [
        "_steerCompositeKey",
        "_newSteerId",
        "_steerPendingList",
        "_showSteerIndicator",
        "_reappendSteerIndicator",
    ]
    functions = "\n".join(function_body(commands, name) for name in names)
    driver = r"""
global.window = { _steerPending: [], _steerDrainPromotedIds: new Set() };
global.S = { session: { session_id: 'sess' }, activeStreamId: 'stream', busy: true, messages: [] };
global.document = { getElementById: () => null };
global._steerSegCount = () => 0;
global._currentSessionId = () => 'sess';
global._currentStreamId = () => 'stream';
global._setupSteerResponseWatch = () => {};
global._stripSteerOobWrapper = (text) => text;
global._steerDeletedTombstones = new Set();
global._steerIsDeleted = () => false;
global._renderPendingSteerArea = () => {};
global._steerIsRendered = () => true;
global._steerInlineBoxPresent = () => true;
global.requestAnimationFrame = () => {};
global.setTimeout = () => 0;
""" + functions + r"""
const text = 'a whole sentence of guidance';
_showSteerIndicator(text, { fromAcceptance: true, sessionId: 'sess', streamId: 'stream', steerId: 'steer-1' });
_showSteerIndicator(text, { fromAcceptance: true, sessionId: 'sess', streamId: 'stream', steerId: 'steer-1', leftover: true });
window._steerDrainPromotedIds.add('sess:steer-1');
_reappendSteerIndicator();
const entry = _steerPendingList()[0];
process.stdout.write(JSON.stringify({
  pending: _steerPendingList().map(s => s.text),
  permanent: entry ? !!entry.permanent : null,
  leftover: entry ? !!entry.leftover : null,
  drainFlags: Array.from(window._steerDrainPromotedIds),
}));
"""
    result = subprocess.run(
        [NODE, "-e", driver],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["pending"] == ["a whole sentence of guidance"], output
    assert output["permanent"] is False, output
    assert output["leftover"] is True, output
    assert output["drainFlags"] == [], output


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_leftover_reconciliation_preserves_owned_draft():
    commands = (REPO_ROOT / "static" / "commands.js").read_text(encoding="utf-8")
    function = function_body(commands, "_steerReconcileLeftover")
    driver = r"""
const _steerUncertainBySid = new Map();
const _steerAcceptedBySid = new Map();
const retired = [];
const entry = { id: 'steer-1', text: 'guidance', settled: true, delivered: false, owned: { text: 'guidance' } };
const entries = new Set([entry]);
_steerUncertainBySid.set('A', entries);
const _steerUncertainDrop = (sid, value) => entries.delete(value);
const _steerRetireOwnedDraft = (sid, owned) => retired.push(owned);
const _steerLeftoverContains = (leftover, text) => leftover === text;
""" + function + r"""
_steerReconcileLeftover('A', 'steer-1');
process.stdout.write(JSON.stringify({
  leftover: !!entry.leftover,
  delivered: !!entry.delivered,
  retired: retired.length,
  remaining: entries.size,
}));
"""
    result = subprocess.run([NODE, "-e", driver], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output == {"leftover": True, "delivered": False, "retired": 0, "remaining": 0}, output


def test_repeated_prompt_keeps_previous_steer_in_its_original_turn():
    from copy import deepcopy

    previous_display = [
        {"role": "user", "content": "Continue", "id": "old-prompt"},
        {"role": "assistant", "content": "old response", "id": "old-response"},
        {"role": "user", "content": "use python", "display_kind": "steer", "id": "old-steer", "timestamp": 3},
    ]
    previous_context = deepcopy(previous_display)
    result_messages = deepcopy(previous_context) + [
        {"role": "user", "content": "Continue", "id": "new-prompt"},
        {"role": "assistant", "content": "new response", "id": "new-response"},
    ]

    merged = streaming._merge_display_messages_after_agent_result(
        previous_display,
        previous_context,
        result_messages,
        "Continue",
        deleted_steers=[],
        session_id="session",
    )

    assert [m.get("id") for m in merged] == [
        "old-prompt", "old-response", "old-steer", "new-prompt", "new-response"
    ], [m.get("id") for m in merged]


def test_settlement_merge_callers_do_not_forward_acceptance_ids():
    import ast

    for relative in ("api/routes.py", "api/gateway_chat.py", "api/streaming.py"):
        source = (REPO_ROOT / relative).read_text(encoding="utf-8")
        tree = ast.parse(source)
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_merge_display_messages_after_agent_result"
        ]
        assert calls, relative
        keywords = {kw.arg for kw in calls[0].keywords}
        assert {"deleted_steers", "session_id"} <= keywords, (relative, keywords)
        assert "steer_ids" not in keywords, (relative, keywords)


def test_done_does_not_blanket_promote_restored_leftovers():
    messages = (REPO_ROOT / "static" / "messages.js").read_text(encoding="utf-8")
    done_start = messages.index("source.addEventListener('done'")
    done_end = messages.index("source.addEventListener('stream_end'", done_start)
    done = messages[done_start:done_end]
    assert not re.search(r"s\.permanent\s*=\s*true", done), (
        "done must not mark any still-pending steer permanent"
    )
    assert "_reappendSteerIndicator" in done, (
        "actual activation-promoted entries still need settlement reconciliation"
    )
