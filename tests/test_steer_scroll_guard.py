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
    return f"""
const window = {{ _autoScrollFollow: true }};
const el = {{ scrollHeight: 1000, scrollTop: 800, clientHeight: 100 }};
const document = {{ getElementById(id) {{ return id === 'messages' ? el : null; }} }};
let _scrollPinned = true;
let _messageUserUnpinned = false;
let _steerProcessingCount = 0;
const S = {{ messages: [], activeStreamId: 'stream', busy: true,
  session: {{ session_id: 'sess' }} }};
const activeSid = 'sess';
const streamId = 'stream';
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
listener({{ data: JSON.stringify({{ text: 'guidance', session_id: 'sess',
  stream_id: 'stream', phase: 'drain' }}) }});
{after_emit}
while (raf.length) {{ frames++; raf.shift()(); }}
console.log(JSON.stringify({{ moves: moves.length, frames, messages: S.messages.length, scrollTop: el.scrollTop }}));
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
