"""Regression tests for the accepted/drained/leftover steer sequence contract."""
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from api import streaming
from tests import test_steer_worker_boundaries as boundaries

worker_scene = boundaries.worker_scene
REPO_ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")


def test_acceptance_is_not_a_drain_promotion():
    events = []
    agent = SimpleNamespace(
        _webui_steer_emit=lambda text, phase="drain": events.append((text, phase)),
        _webui_steer_emitted=set(),
        _webui_steer_first_acceptance=True,
    )

    streaming._emit_acceptance(agent, "a whole sentence of guidance")

    assert events == [("a whole sentence of guidance", "acceptance")]
    assert agent._webui_steer_emitted == set(), (
        "acceptance must not claim the steer was already drained"
    )


def test_activation_is_required_for_stream_promotion():
    """A drain return value is not visible activation; the callback is required."""
    events = []
    agent = SimpleNamespace(pending=["guidance"])

    def drain():
        text = "\n".join(agent.pending) or None
        agent.pending.clear()
        return text

    agent._drain_pending_steer = drain
    streaming._install_webui_steer_hooks(
        agent, lambda event, data: events.append((event, data)), "session"
    )

    agent._drain_pending_steer()
    assert events == []

    agent._webui_steer_activated("guidance")
    assert [(event, data["phase"]) for event, data in events] == [
        ("steer_delivered", "drain")
    ]
    assert events[0][1]["text"] == "guidance"


def test_completion_returns_never_drained_steer_as_leftover(worker_scene):
    scene = worker_scene

    def running():
        scene.agent.session_id = "compressed-child"
        scene.agent.steer("a whole sentence that was never processed")

    scene.on_run = running
    scene.run()

    events = list(scene.events.queue)
    delivered = [data["text"] for event, data in events if event == "steer_delivered"]
    leftovers = [data["text"] for event, data in events if event == "pending_steer_leftover"]
    assert delivered == [], delivered
    assert leftovers == ["a whole sentence that was never processed"], leftovers


def _javascript_function(source, name):
    start = source.index(f"function {name}(")
    end = source.find("\nfunction ", start + 1)
    return source[start:end if end >= 0 else len(source)]


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_leftover_cannot_be_promoted_by_stale_drain_flag():
    commands = (REPO_ROOT / "static" / "commands.js").read_text(encoding="utf-8")
    names = [
        "_steerPendingList",
        "_showSteerIndicator",
        "_reappendSteerIndicator",
    ]
    functions = "\n".join(_javascript_function(commands, name) for name in names)
    driver = r"""
global.window = { _steerPending: [], _steerDrainPromoted: new Set() };
global.S = { session: { session_id: 'sess' }, activeStreamId: 'stream', busy: true, messages: [] };
global.document = { getElementById: () => null };
global._steerSegCount = () => 0;
global._currentSessionId = () => 'sess';
global._currentStreamId = () => 'stream';
global._setupSteerResponseWatch = () => {};
global._stripSteerOobWrapper = (text) => text;
global._steerDeletedTombstones = new Set();
global._renderPendingSteerArea = () => {};
global._steerIsRendered = () => true;
global._steerInlineBoxPresent = () => true;
global.requestAnimationFrame = () => {};
global.setTimeout = () => 0;
""" + functions + r"""
const text = 'a whole sentence of guidance';
_showSteerIndicator(text, { fromAcceptance: true, sessionId: 'sess', streamId: 'stream' });
_showSteerIndicator(text, { fromAcceptance: true, sessionId: 'sess', streamId: 'stream', leftover: true });
window._steerDrainPromoted.add('sess|' + text.trim().toLowerCase());
_reappendSteerIndicator();
const entry = _steerPendingList()[0];
process.stdout.write(JSON.stringify({
  pending: _steerPendingList().map(s => s.text),
  permanent: entry ? !!entry.permanent : null,
  leftover: entry ? !!entry.leftover : null,
  drainFlags: Array.from(window._steerDrainPromoted),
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


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_leftover_reconciliation_preserves_owned_draft():
    commands = (REPO_ROOT / "static" / "commands.js").read_text(encoding="utf-8")
    function = _javascript_function(commands, "_steerReconcileLeftover")
    driver = r"""
const _steerUncertainBySid = new Map();
const _steerAcceptedBySid = new Map();
const retired = [];
const entry = { text: 'guidance', settled: true, delivered: false, owned: { text: 'guidance' } };
const entries = new Set([entry]);
_steerUncertainBySid.set('A', entries);
const _steerUncertainDrop = (sid, value) => entries.delete(value);
const _steerRetireOwnedDraft = (sid, owned) => retired.push(owned);
const _steerLeftoverContains = (leftover, text) => leftover === text;
""" + function + r"""
_steerReconcileLeftover('A', 'guidance');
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
