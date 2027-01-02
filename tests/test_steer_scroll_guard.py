"""Steer delivery must not override a reader who has taken manual control."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import node_config

ROOT = Path(__file__).resolve().parent.parent
NODE, NODE_AVAILABLE = node_config()


def _listener_script(before_emit: str = "", after_emit: str = "") -> str:
    source = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
    start = source.index("source.addEventListener('steer_delivered',")
    start = source.index("e=>{", start)
    end = source.index("\n    });", start)
    listener = source[start:end] + "}"
    commands = (ROOT / "static" / "commands.js").read_text(encoding="utf-8")
    key_start = commands.index("function _steerCompositeKey(")
    key_end = commands.index("function _newSteerId(", key_start)
    key_fn = commands[key_start:key_end]
    return f"""
const window = {{ _autoScrollFollow: true }};
{key_fn}
const el = {{ scrollHeight: 1000, scrollTop: 800, clientHeight: 100 }};
const document = {{ getElementById(id) {{ return id === 'messages' ? el : null; }} }};
let _scrollPinned = true;
let _messageUserUnpinned = false;
let _steerProcessingCount = 0;
const S = {{ messages: [], activeStreamId: 'stream', busy: true,
  session: {{ session_id: 'sess' }} }};
const activeSid = 'sess';
const streamId = 'stream';
let _loadSessionGeneration = 1;
function _scrollContentOwnerIsCurrent(owner) {{
  return !!(owner && S.session && S.session.session_id === owner.sessionId &&
    _loadSessionGeneration === owner.loadGeneration);
}}
// The listener is extracted without attachLiveStream's closure. Provide its
// segment state and helpers so the new flush boundary cannot abort silently.
let segmentStart = 0;
let assistantText = '';
let assistantRow = null;
let assistantBody = null;
function _parseStreamState() {{ return {{ displayText: '' }}; }}
function _stripXmlToolCalls(value) {{ return value; }}
function ensureAssistantRow() {{}}
function _flushPendingSegmentRender() {{}}
const raf = [];
const moves = [];
let frames = 0;
function requestAnimationFrame(fn) {{ raf.push(fn); return raf.length; }}
function _moveMessages(...args) {{ moves.push(args); }}
function _scheduleBottomRecheck() {{}}
function _reappendSteerIndicator() {{}}
function _startSteerProcessing() {{}}
function _applyToAnchor() {{}}
function _steerIsDeleted() {{ return false; }}
function _steerIsRendered() {{ return false; }}
let listener;
const source = {{ addEventListener(name, fn) {{ if (name === 'steer_delivered') listener = fn; }} }};
listener = {listener};
{before_emit}
listener({{ data: JSON.stringify({{ text: 'guidance', session_id: 'sess', steer_id: 'steer-1',
  stream_id: 'stream', phase: 'drain' }}) }});
{after_emit}
while (raf.length) {{ frames++; raf.shift()(); }}
console.log(JSON.stringify({{ moves: moves.length, frames, messages: S.messages.length, scrollTop: el.scrollTop,
  apiCalls: window.__apiCalls || 0, directAppends: window.__directAppends || 0,
  inlineRows: typeof blocks !== 'undefined' ? blocks.children.length : 0,
  moveOptions: moves.length ? moves[0][1] : null,
  apiFollow: window.__apiOpts ? window.__apiOpts.follow : null,
  apiReveal: window.__apiOpts ? !!window.__apiOpts.reveal : null,
  apiOwner: window.__apiOpts ? window.__apiOpts.owner : null,
  moveOwner: moves.length ? moves[0][1].owner : null }}));
"""


def _run(before_emit: str = "", after_emit: str = "") -> dict:
    if not NODE_AVAILABLE:
        pytest.skip("node is required for the steer listener harness")
    result = subprocess.run(
        [NODE, "-e", _listener_script(before_emit, after_emit)],
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_steer_delivery_does_not_move_already_unpinned_reader():
    # Near the tail geometrically, but the reader has explicitly disabled follow.
    result = _run(before_emit="window._autoScrollFollow = false; _scrollPinned = false; _messageUserUnpinned = true;")
    assert result["messages"] == 1, result
    assert result["moves"] == 0, result


def test_delayed_steer_scroll_does_not_move_new_chat():
    # A's callback is still queued after the visible pane switches to B.
    result = _run(after_emit="S.session.session_id='other'; S.activeStreamId='other-stream'; S.busy=true;")
    assert result["messages"] == 1, result
    assert result["frames"] > 0, result
    assert result["moves"] == 0, result


def test_delayed_steer_scroll_does_not_move_same_session_reload():
    # The session ID stays constant, but the transcript load generation changes.
    result = _run(after_emit="_loadSessionGeneration=2;")
    assert result["messages"] == 1, result
    assert result["frames"] > 0, result
    assert result["moves"] == 0, result


def test_steer_delivery_rechecks_pin_when_delayed_callback_runs():
    # The reader scrolls after the event but before its nested animation frames.
    result = _run(after_emit="window._autoScrollFollow = false; _scrollPinned = false; _messageUserUnpinned = true;")
    assert result["messages"] == 1, result
    assert result["frames"] > 0, result
    assert result["moves"] == 0, result


def test_steer_delivery_moves_pinned_reader_when_guards_allow():
    # Positive control: the extracted listener must reach its scheduled guard,
    # not silently abort before row insertion or frame scheduling.
    result = _run()
    assert result["messages"] == 1, result
    assert result["frames"] > 0, result
    assert result["moves"] == 1, result


INLINE_STUB = r"""
const blocks = {
  children: [],
  querySelector() { return null; },
  querySelectorAll() { return []; },
  appendChild(node) { this.children.push(node); window.__directAppends++; }
};
const liveTurn = { querySelector(selector) { return selector === '.assistant-turn-blocks' ? blocks : null; } };
document.getElementById = (id) => id === 'messages' ? el : id === 'liveAssistantTurn' ? liveTurn : null;
document.createElement = (tag) => ({
  tag, dataset: {}, children: [],
  appendChild(node) { this.children.push(node); },
  setAttribute() {}
});
window.__apiCalls = 0;
window.__directAppends = 0;
function appendScrollContent(target, node, opts) {
  window.__apiCalls++;
  window.__apiOpts = opts;
  target.children.push(node);
}
"""


def test_steer_inline_row_uses_scroll_content_api():
    result = _run(before_emit=INLINE_STUB)
    assert result["messages"] == 1, result
    assert result["apiCalls"] == 1, result
    assert result["apiOwner"] == {"sessionId": "sess", "loadGeneration": 1}, result
    assert result["directAppends"] == 0, result
    assert result["inlineRows"] == 1, result


def test_steer_inline_append_requests_edge_reveal():
    result = _run(before_emit=INLINE_STUB)
    assert result["apiCalls"] == 1, result
    assert result["apiReveal"] is True, result


def test_steer_inline_append_rechecks_distance_before_follow():
    stub = INLINE_STUB + r"""
    const originalPush = S.messages.push.bind(S.messages);
    S.messages.push = (...args) => { el.scrollTop = 0; return originalPush(...args); };
    """
    result = _run(before_emit=stub)
    assert result["apiCalls"] == 1, result
    assert result["apiFollow"] is False, result


def test_steer_delivery_rechecks_distance_when_delayed_callback_runs():
    # The reader moves far away from the tail before the nested callbacks run.
    result = _run(after_emit="el.scrollTop = 0;")
    assert result["messages"] == 1, result
    assert result["moves"] == 0, result


def test_steer_delivery_delegates_without_repinning():
    result = _run()
    assert result["moveOptions"]["pin"] is False, result
    assert result["moveOptions"]["chase"] is True, result
    assert result["moveOptions"]["asBottom"] is True, result
    assert result["moveOwner"] == {"sessionId": "sess", "loadGeneration": 1}, result


def test_steer_recheck_forwards_fresh_owner_validator():
    source = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
    assert "ownerIsCurrent:_scrollOwnerIsCurrent" in source
    assert "_scheduleBottomRecheck(_el,_scrollOwner,_scrollOwnerIsCurrent)" in source
    assert "_scheduleBottomRecheck(_el);" not in source
