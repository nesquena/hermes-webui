"""Steer persistence + steer-loss regression tests.

Covers the two defects found in session 9661b053f890:

DOUBLE-PERSIST
  Writer 1 — _cancel_stream_impl already-persisted check (api/streaming.py
             ~20400). A mid-turn steer is also a role==user row; when it is the
             newest user row it shadows the turn's real prompt, so the check saw
             the steer's text, found it did not match the pending prompt, and
             re-appended the prompt even though the prompt row already carried
             the same _active_turn_token. Fix: prefer the turn's own row by token.
  Writer 2 — _merge_display_messages_after_agent_result (api/streaming.py
             ~12508). The settlement merge only de-duped compression markers and
             adjacent assistant replays, so a steer already in the display was
             re-appended (idx963 -> idx968). Fix: steer dedup gate on `seen`.

STEER LOSS
  Path A — _renderPendingSteerArea stream-ownership filter (static/commands.js
           ~1837). After Stop the stream changes, so a steer owned by the now-dead
           stream was filtered out of the composer. Fix: session check is the real
           cross-chat guard; stream ownership no longer hides a steer.
  Path B — idle-turn wipe (static/messages.js ~1825). `window._steerPending=[]`
           cleared every pending steer whenever a new turn was sent while idle.
           Fix: only other sessions' steers are cleared; the current session's
           undelivered steers survive until handled or deleted.
"""

import json
import subprocess
import threading
from pathlib import Path

import pytest

from api.process_event_utils import build_active_turn_token
from api.streaming import (
    _handoff_pending_steers,
    _merge_display_messages_after_agent_result,
    _recover_cancel_pending_user_turn,
)
from tests._jsfn import function_body, node_config


ROOT = Path(__file__).resolve().parent.parent
NODE, NODE_AVAILABLE = node_config()


class _FakePart:
    def __init__(self, text, ticket=None, voice=None, steer_id=None, session_id=None):
        self.text = text
        self.ticket = ticket
        self.voice = voice
        self.steer_id = steer_id
        self.session_id = session_id

    def _replace(self, **changes):
        values = {
            "text": self.text, "ticket": self.ticket, "voice": self.voice,
            "steer_id": self.steer_id, "session_id": self.session_id,
        }
        values.update(changes)
        return _FakePart(**values)


class _FakeAgent:
    def __init__(self):
        self._pending_steer_parts = []
        self._pending_steer = None
        self._pending_steer_lock = threading.Lock()
        self.received = []

    def steer(self, text, *, ticket=None, voice=None, steer_id=None, session_id=None):
        if steer_id is not None and session_id is None:
            raise ValueError("session_id is required")
        self.received.append(text)
        self._pending_steer_parts.append(
            _FakePart(text, ticket, voice, steer_id, session_id)
        )
        self._pending_steer = "\n".join(p.text for p in self._pending_steer_parts) or None
        return True


def test_steer_handoff_moves_pending_to_new_agent():
    # Exercise the REAL _handoff_pending_steers: copy-before-clear, so a
    # clear-first regression loses the queue and fails here.
    old = _FakeAgent()
    old.steer("what time is it pacific time?")
    new = _FakeAgent()
    assert _handoff_pending_steers(old, new, "sess-1") == 1
    assert new.received == ["what time is it pacific time?"]
    assert old._pending_steer_parts == [] and old._pending_steer is None
    # Same-agent and empty-queue cases are no-ops.
    assert _handoff_pending_steers(new, new, "sess-1") == 0
    assert _handoff_pending_steers(_FakeAgent(), new, "sess-1") == 0
    # _register_agent_if_current must call the real function with its owner.
    import pathlib
    src = pathlib.Path(__file__).parent.parent.joinpath("api/streaming.py").read_text()
    reg = src[src.index("def _register_agent_if_current"):src.index("def _agent_can_invoke")]
    assert "_handoff_pending_steers(_old_agent, candidate, session_id)" in reg


def _steer_row(content, timestamp, steer_id, session_id="sess-1"):
    return {
        "role": "user", "content": content, "display_kind": "steer",
        "timestamp": timestamp, "session_id": session_id, "steer_id": steer_id,
    }


def test_merge_stamps_steer_id_and_drops_by_id():
    previous = [
        {"role": "user", "content": "prompt one", "timestamp": 1},
        _steer_row("continue  now", 3, "steer-1"),
    ]
    result = list(previous) + [{"role": "assistant", "content": "answer", "timestamp": 4}]
    merged = _merge_display_messages_after_agent_result(
        previous, previous, result, "prompt one",
        deleted_steers=["sess-1:steer-1"], session_id="sess-1",
    )
    assert not [m for m in merged if m.get("display_kind") == "steer"]

    # The same bare ID in another session must not match this deletion.
    merged_other = _merge_display_messages_after_agent_result(
        list(previous), list(previous), list(result), "prompt one",
        deleted_steers=["other-sess:steer-1"], session_id="sess-1",
    )
    assert len([m for m in merged_other if m.get("display_kind") == "steer"]) == 1


def test_merge_stamps_candidate_steer_before_deleted_id_filter():
    previous = [{"role": "user", "content": "prompt", "timestamp": 1}]
    candidate = _steer_row("continue", 3, "steer-1")
    result = previous + [candidate, dict(candidate), {"role": "assistant", "content": "answer", "timestamp": 4}]
    merged = _merge_display_messages_after_agent_result(
        previous, previous, result, "prompt",
        deleted_steers=["sess-1:steer-1"], session_id="sess-1",
    )
    assert not [m for m in merged if m.get("display_kind") == "steer"], merged


def test_merge_consumes_duplicate_steer_ids_in_transcript_order():
    previous = [
        _steer_row("continue", 3, "steer-1"),
        _steer_row("continue", 5, "steer-2"),
        _steer_row("continue", 7, "steer-3"),
    ]
    result = previous + [{"role": "assistant", "content": "answer", "timestamp": 6}]
    merged = _merge_display_messages_after_agent_result(
        previous, previous, result, "prompt",
        deleted_steers=["sess-1:steer-2"], session_id="sess-1",
    )
    steers = [m for m in merged if m.get("display_kind") == "steer"]
    assert [m["timestamp"] for m in steers] == [3, 7], merged
    assert [m["steer_id"] for m in steers] == ["steer-1", "steer-3"], merged


def test_delete_drops_only_the_matching_composite_identity():
    previous = [
        {"role": "user", "content": "prompt one", "timestamp": 1},
        {"role": "assistant", "content": "answer one", "timestamp": 2},
        _steer_row("continue", 3, "steer-1"),
        {"role": "assistant", "content": "answer two", "timestamp": 4},
        _steer_row("continue", 5, "steer-2"),
    ]
    result = list(previous) + [{"role": "assistant", "content": "answer three", "timestamp": 6}]
    merged = _merge_display_messages_after_agent_result(
        previous, previous, result, "prompt two",
        deleted_steers=["sess-1:steer-2"], session_id="sess-1",
    )
    steers = [m for m in merged if m.get("display_kind") == "steer"]
    assert len(steers) == 1, steers
    assert steers[0]["timestamp"] == 3
    assert steers[0]["steer_id"] == "steer-1"


def test_production_merge_dedupes_steer_and_keeps_order():
    steer = _steer_row("steer one", 3, "steer-1")
    previous = [
        {"role": "user", "content": "prompt one", "timestamp": 1},
        {"role": "assistant", "content": "answer one", "timestamp": 2},
        steer,
    ]
    # A non-replayed assistant delta keeps the duplicate steer in the real
    # append loop; a bare replayed prefix is stripped before dedup runs.
    result = previous + [
        {"role": "assistant", "content": "new answer", "timestamp": 4},
        dict(steer),
    ]
    merged = _merge_display_messages_after_agent_result(
        previous, previous, result, "next prompt", session_id="sess-1"
    )
    steers = [m for m in merged if m.get("display_kind") == "steer"]
    assert len(steers) == 1
    assert steers[0]["steer_id"] == "steer-1"
    contents = [m.get("content") for m in merged]
    assert contents.index("steer one") < contents.index("new answer")


# ── Writer 1: cancel-side already-persisted check ────────────────────────────

def test_real_cancel_recovery_prefers_turn_token_row():
    started = 1797669505.2426479
    token = build_active_turn_token("0e0843", started)
    prompt = "I don't think I did anything."
    msgs = [
        {"role": "assistant", "content": "earlier reply"},
        {"role": "user", "content": prompt, "timestamp": started,
         "_active_turn_token": token},
        {"role": "assistant", "content": "response to prompt"},
        {"role": "user", "content": "mid-turn steer", "timestamp": started + 1,
         "_active_turn_token": None},
    ]

    idx = _recover_cancel_pending_user_turn(
        msgs, prompt, started, turn_token=token,
    )

    assert idx == 1
    assert sum(m.get("content") == prompt for m in msgs) == 1


def test_cancel_side_falls_back_to_latest_user_row_without_token():
    """When no row carries the turn token, the check still uses the latest user row.

    Legacy/token-less sessions must keep working: if the latest user row IS the
    pending prompt, it is treated as already-persisted and not re-appended.
    """
    started = 1000.0
    prompt = "keep going"
    msgs = [
        {'role': 'assistant', 'content': 'ok'},
        {'role': 'user', 'content': prompt, 'timestamp': started + 5.0},
    ]
    token = build_active_turn_token("streamX", started)
    idx = _recover_cancel_pending_user_turn(
        msgs, prompt, started, turn_token=token,
    )
    assert idx == 1
    assert sum(1 for m in msgs if m.get('content') == prompt) == 1


def test_cancel_side_re_appends_when_prompt_genuinely_missing():
    """If the prompt truly is not persisted, Stop synthesizes it (#1298 data-loss guard)."""
    started = 1000.0
    prompt = "a brand new message"
    msgs = [
        {'role': 'assistant', 'content': 'ok'},
        {'role': 'user', 'content': 'an earlier unrelated turn', 'timestamp': started - 50.0},
    ]
    token = build_active_turn_token("streamY", started)
    idx = _recover_cancel_pending_user_turn(
        msgs, prompt, started, turn_token=token,
    )
    assert idx == len(msgs) - 1
    assert msgs[-1]['content'] == prompt
    assert sum(1 for m in msgs if m.get('content') == prompt) == 1


# ── Writer 2: settlement-merge steer dedup gate ──────────────────────────────

def test_merge_side_does_not_reappend_existing_steer():
    steer = _steer_row("existing steer", 3, "steer-existing")
    previous = [
        {"role": "user", "content": "earlier prompt", "timestamp": 1},
        steer,
    ]
    # A non-replayed assistant delta keeps the duplicate steer in the real
    # append loop; a bare replayed prefix is stripped before dedup runs.
    result = previous + [
        {"role": "assistant", "content": "new answer", "timestamp": 4},
        dict(steer),
    ]

    merged = _merge_display_messages_after_agent_result(
        previous, previous, result, "next prompt", session_id="sess-1",
    )

    assert sum(m.get("display_kind") == "steer" for m in merged) == 1


def test_merge_side_still_appends_first_time_steer():
    previous = [{"role": "user", "content": "earlier prompt", "timestamp": 1}]
    new_steer = _steer_row("fresh steer", 2, "steer-fresh")
    result = previous + [
        new_steer,
        {"role": "user", "content": "next prompt", "timestamp": 3},
    ]

    merged = _merge_display_messages_after_agent_result(
        previous, previous, result, "next prompt", session_id="sess-1",
    )

    assert sum(m.get("display_kind") == "steer" for m in merged) == 1


def test_merge_side_regular_user_rows_not_suppressed():
    previous = [{"role": "user", "content": "same text", "timestamp": 1}]
    result = [
        {"role": "user", "content": "next prompt", "timestamp": 2},
        {"role": "user", "content": "same text", "timestamp": 3},
    ]

    merged = _merge_display_messages_after_agent_result(
        previous, previous, result, "next prompt", session_id="sess-1",
    )

    assert sum(m.get("content") == "same text" for m in merged) == 2


# ── Loss Path A: pending-steer render filter ─────────────────────────────────

def _run_js(script):
    result = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_render_filter_keeps_steer_across_stream_change():
    commands = (ROOT / "static" / "commands.js").read_text(encoding="utf-8")
    functions = "\n".join(
        function_body(commands, name)
        for name in (
            "_currentSessionId",
            "_steerCompositeKey",
            "_steerPendingList",
            "_renderPendingSteerArea",
        )
    )
    script = r"""
let area;
let box;
function makeElement() {
  return {
    children: [], dataset: {},
    appendChild(child) { this.children.push(child); },
    setAttribute() {}, addEventListener() {}, remove() {}, insertBefore() {},
  };
}
function resetDom() { area = makeElement(); box = makeElement(); }
global.window = { _steerPending: [], _steerDrainPromotedIds: new Set(), _steerBadgeState: null };
global.S = { session: { session_id: 'chatA' }, activeStreamId: 'stream-NEW' };
global.document = {
  getElementById(id) {
    if (id === 'steerPendingArea') return area;
    if (id === 'composerBox') return box;
    return null;
  },
  createElement() { return makeElement(); },
};
""" + functions + r"""
function renderRows(pending, sid, stream) {
  window._steerPending = pending;
  window._steerDrainPromotedIds = new Set();
  window._steerBadgeState = null;
  S.session.session_id = sid;
  S.activeStreamId = stream;
  resetDom();
  _renderPendingSteerArea();
  return area.children.map(row => row.children[2] ? row.children[2].textContent : null);
}
const current = {id:'s1', text:'steer one', sessionId:'chatA', streamId:'stream-OLD', permanent:false};
const promoted = {id:'s2', text:'steer two', sessionId:'chatA', streamId:'stream-OLD', permanent:true};
process.stdout.write(JSON.stringify({
  acrossStream: renderRows([current], 'chatA', 'stream-NEW'),
  otherSession: renderRows([current], 'chatB', 'stream-NEW'),
  promotedOnly: renderRows([promoted], 'chatA', 'stream-NEW'),
}));
"""
    assert _run_js(script) == {
        "acrossStream": ["steer one"],
        "otherSession": [],
        "promotedOnly": [],
    }


# ── Loss Path B: idle-turn wipe ──────────────────────────────────────────────

@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_idle_turn_wipe_preserves_all_steers_across_sessions():
    messages = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
    anchor = messages.index("// A NEW user turn")
    start = messages.index("  if(typeof window!=='undefined'){", anchor)
    end = messages.index("  if(S.session&&(S.session.read_only", start)
    production_block = messages[start:end]
    pending = [
        {"id": "a", "text": "mine", "sessionId": "chatA"},
        {"id": "b", "text": "other chat", "sessionId": "chatB"},
        {"id": "c", "text": "legacy no owner"},
    ]
    script = (
        "global.window = { _steerPending: " + json.dumps(pending) + " };\n"
        + production_block
        + "\nprocess.stdout.write(JSON.stringify(window._steerPending.map(s => s.id)));"
    )

    assert _run_js(script) == ["a", "b", "c"]