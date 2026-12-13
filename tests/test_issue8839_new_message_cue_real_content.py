"""Regression gate for #8839: the scroll pill must tell "new content" apart
from "layout grew" when transcript virtualization is on.

Master inferred "a reply arrived" from transcript height growth alone
(`el.scrollHeight > snapshot.scrollHeight + 24`, more than 80px from the
bottom). Every render that mounts old history or re-measures rows grows the
transcript the same way, so a far search/outline/jump-to-question landed on a
pill reading "New message" with nothing new in the session. #5106 cleared the
mis-report only for renders it wrapped (`_renderTranscriptForJump`); the
virtualized jump's own `renderMessages({preserveScroll:true})`, the internal
measurement render and the blank-viewport recovery's nested render bypass it.

The fix judges REAL content, not render type: the transcript tail is the only
place a reply can appear (the newest stored message, or the live streamed
turn's text before persistence), so a render that leaves the tail untouched
cannot raise the cue. Deliberately NOT `_geometryOnly`-style render marking —
the Codex gate proved that swallows a token that arrives during a measurement
render and leaves the pill on "End" through completion; the streaming tests
below pin that lesson.

The composed harness runs the REAL `_captureMessageScrollSnapshot`,
`_scrollAfterMessageRender`, `_maybeShowNewMessageScrollCue` (+ pill sync),
`jumpToTurnQuestion`, `_renderTranscriptForJump` and
`_maybeRecoverVirtualizedBlankViewport` from static/ui.js and static/outline.js
against a deterministic DOM whose scrollHeight can grow without the content
changing. Only viewport restore itself is stubbed (it has its own tests); the
cue decision under test is the real code path.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent.resolve()
UI_JS = REPO_ROOT / "static" / "ui.js"
OUTLINE_JS = REPO_ROOT / "static" / "outline.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _run_node(source: str) -> dict:
    result = subprocess.run(
        [NODE, "-e", source, str(UI_JS), str(OUTLINE_JS)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout.strip())


# --------------------------------------------------------------------------- #
# Shared node world: extraction, DOM stub, module state, dependency stubs.
# Each test appends its own scenario + actions after this prelude.
# --------------------------------------------------------------------------- #
_PRELUDE = r"""
const fs = require('fs');
const uiSrc = fs.readFileSync(process.argv[1], 'utf8');
const outlineSrc = fs.readFileSync(process.argv[2], 'utf8');
function extractFunc(src, name){
  const re = new RegExp('(?:async\\s+)?function\\s+' + name + '\\s*\\(');
  const m = re.exec(src);
  if(!m) throw new Error('missing function ' + name);
  const start = m.index;
  let i = src.indexOf('{', start);
  if(i < 0) throw new Error('missing body for ' + name);
  let depth = 1; i++;
  while(depth > 0 && i < src.length){
    if(src[i] === '{') depth++;
    else if(src[i] === '}') depth--;
    i++;
  }
  return src.slice(start, i);
}

// ── DOM stub ──────────────────────────────────────────────────────────────
// scrollHeight/top/clientHeight are mutable so a scenario can model "the
// render mounted more rows" (height grows, content identical) or "a token
// landed" (height and live text both grow).
const container = {
  scrollTop: 3000,
  clientHeight: 600,
  scrollHeight: 5000,
  classList: { toggle(){}, remove(){}, add(){}, contains(){ return false; } },
  style: {},
  getBoundingClientRect(){ return { top: 0, bottom: this.clientHeight }; },
  querySelectorAll(){ return []; },
  querySelector(){ return null; },
  scrollIntoView(){},
};
const inner = { innerHTML: '' };
const pillLabel = { textContent: 'End', setAttribute(){}, };
const pill = {
  classList: {
    _classes: new Set(),
    toggle(cls, on){ if(on) this._classes.add(cls); else this._classes.delete(cls); },
    contains(cls){ return this._classes.has(cls); },
  },
  style: {},
  attrs: {},
  setAttribute(k, v){ this.attrs[k] = v; },
  getAttribute(k){ return this.attrs[k] === undefined ? null : this.attrs[k]; },
  querySelector(sel){ return String(sel).indexOf('session-jump-btn__text') >= 0 ? pillLabel : null; },
};
const liveTurn = { present: false, textContent: '' };
let userRowPresent = false;
const userRow = {
  scrollIntoView(){},
  getBoundingClientRect(){ return { top: 100, bottom: 400 }; },
  getClientRects(){ return [{ width: 10, height: 10 }]; },
};
const document = {
  getElementById(id){
    if(id === 'messages') return container;
    if(id === 'msgInner') return inner;
    if(id === 'scrollToBottomBtn') return pill;
    if(id === 'liveAssistantTurn') return liveTurn.present ? liveTurn : null;
    if(userRowPresent && id === 'msg-user-5') return userRow;
    return null;
  },
  querySelector(){ return null; },
  addEventListener(){},
};
function $(id){ return document.getElementById(id); }
const window = {};
const performance = { now(){ return 1000; } };
function t(key){
  return ({
    session_new_message: 'New message',
    session_jump_end: 'End',
    session_new_message_label: 'New message available, jump to end',
    session_jump_end_label: 'Jump to end',
  })[key] || key;
}
let setTimeoutCalls = 0;
const realSetTimeout = setTimeout;
function setTimeoutStub(fn){ setTimeoutCalls++; return 0; }

// ── module state production writes ────────────────────────────────────────
const S = {
  session: { session_id: 'sid-1' },
  messages: [
    { role: 'user', content: 'Question 1' },
    { role: 'assistant', content: 'Answer 1' },
  ],
  busy: false,
  activeStreamId: null,
};
let _messageUserUnpinned = true;
let _scrollPinned = false;
let _nearBottomCount = 0;
let _newMessageCueVisible = false;
let _messageTailStateSeen = null;
let _programmaticScroll = false;
let _programmaticScrollSetAt = 0;
let _lastScrollTop = 3000;
let _lastMessageClientHeight = 600;
let _lastMessageScrollHeight = 5000;
let _messageScrollInputGeneration = 0;
let _messageScrollInputTailHeight = null;
let _messageScrollInputTailConsumedGeneration = 0;
let _messageScrollInputTailGeneration = 0;
let _lastMessageWheelIntentMs = -Infinity;
let _lastMessageScrollIntentMs = -Infinity;
let _lastMessageKeyScrollIntentMs = -Infinity;
let _messageVirtualWindowKey = '';
let _messageJumpScrollOwner = null;
let _messageJumpScrollSettleTimer = 0;
let _messageJumpScrollGeneration = 0;
let _messageVirtualBlankClampAttempts = 0;
let _blankViewportRecoveryToken = 0;
let _blankViewportRecoveryApplied = 0;
let _messageRenderWindowSize = 100;
let _renderCallCount = 0;
const INFLIGHT = {};
const _sessionHtmlCacheSid = 'sid-1';
const _sessionHtmlCache = {
  _d: new Map(),
  get(s){ return this._d.get(s); },
  set(s, v){ this._d.set(s, v); },
  delete(s){ this._d.delete(s); },
  keys(){ return this._d.keys(); },
  get size(){ return this._d.size; },
};
let frames = [];
function requestAnimationFrame(fn){ frames.push(fn); return frames.length; }
function runFrames(limit){
  let n = 0;
  while(frames.length && n++ < (limit || 12)){ const fn = frames.shift(); fn(); }
}

// ── dependency stubs (each has its own dedicated test elsewhere) ──────────
function _shouldFollowMessagesOnDomReplace(){ return !_messageUserUnpinned; }
function _followMessagesAfterDomReplace(){ return !_messageUserUnpinned; }
function _recentMessageScrollIntent(){ return false; }
function _restoreMessageScrollSnapshot(){ /* viewport restore has its own tests */ }
function _deferClearProgrammaticScroll(){}
function _captureMessageViewportAnchor(){ return null; }
function _restoreMessageViewportAnchor(){ return false; }
function _remountMessageViewportAnchor(){ return false; }
function _messageViewportIntersectsRenderedRow(){ return false; }
function _freshProgrammaticScrollActive(){ return false; }
function _cancelBottomSettle(){}
function _highlightQuestionRow(){}
function _messageVisibleIndexForRawIdx(){ return -1; }
function _messageVirtualScrollTopForVisibleIdx(){ return 0; }
function _messageHiddenBeforeCount(){ return 2; }
function _currentMessageRenderWindowSize(){ return 100; }
function _messageRenderableMessageCount(){ return 100; }
function _scheduleMessageJumpScrollReconcile(){ return 0; }
function _cancelMessageJumpScroll(){ _messageJumpScrollOwner = null; }
function _getVisibleMessagesWithIdx(){ return []; }
function _resetMessageVirtualMeasurementBurst(){}
function _compensateScrollForMeasurementDelta(fn){ fn(); }
function _clampVirtualizedBlankViewportToRenderedEdge(){ return true; }
function _messageJumpSessionId(){ return 'sid-1'; }

// ── the REAL functions under test ─────────────────────────────────────────
// #8839 helpers are optional so this same harness can also drive the
// pre-fix source and record the RED baseline it is built to catch.
try { eval(extractFunc(uiSrc, '_messageScrollTailIdentity')); } catch (_) {}
try { eval(extractFunc(uiSrc, '_messageScrollTailState')); } catch (_) {}
try { eval(extractFunc(uiSrc, '_messageScrollTailStateAdvanced')); } catch (_) {}
try { eval(extractFunc(uiSrc, '_messageScrollContentAdvanced')); } catch (_) {}
eval(extractFunc(uiSrc, '_captureMessageScrollSnapshot'));
eval(extractFunc(uiSrc, '_setScrollToBottomCueText'));
eval(extractFunc(uiSrc, '_syncScrollToBottomCue'));
eval(extractFunc(uiSrc, '_showNewMessageScrollCue'));
eval(extractFunc(uiSrc, '_clearNewMessageScrollCue'));
try { eval(extractFunc(uiSrc, '_markMessageTailCaughtUp')); } catch (_) {}
eval(extractFunc(uiSrc, '_maybeShowNewMessageScrollCue'));
eval(extractFunc(uiSrc, '_scrollAfterMessageRender'));
try { eval(extractFunc(uiSrc, '_advanceMessageTailStateSeen')); } catch (_) {}
try { eval(extractFunc(uiSrc, '_resetStreamScrollFollow')); } catch (_) {}
eval(extractFunc(uiSrc, '_captureMessageRecoveryOwnership'));
eval(extractFunc(uiSrc, '_maybeRecoverVirtualizedBlankViewport'));
eval(extractFunc(uiSrc, '_beginMessageJumpScroll'));
eval(extractFunc(uiSrc, '_userMessageDomId'));
eval(extractFunc(uiSrc, '_messageJumpScrollBehavior'));
eval(extractFunc(uiSrc, 'jumpToTurnQuestion'));
eval(extractFunc(outlineSrc, '_renderTranscriptForJump'));

function cueState(){
  return {
    visible: _newMessageCueVisible,
    label: pillLabel.textContent,
    pillDisplay: pill.style.display === undefined ? null : pill.style.display,
    newMessageClass: pill.classList.contains('scroll-to-bottom-btn--new-message'),
  };
}
// #8839 helpers for the scenarios: plant the "reader has seen this tail"
// baseline the way production does after a render, and mimic a real render's
// post-settle advance (a no-op on the pre-fix source).
function plantSeen(){
  if(typeof _messageScrollTailState === 'function') _messageTailStateSeen = _messageScrollTailState();
}
function advanceSeen(){
  if(typeof _advanceMessageTailStateSeen === 'function') _advanceMessageTailStateSeen();
}
"""


def _harness(scenario: str) -> str:
    return _PRELUDE + "\n" + scenario


# --------------------------------------------------------------------------- #
# 1. Cheap virtualized jump: the jump's OWN preserve-scroll render mounts the
#    target into the virtual window. It bypasses _renderTranscriptForJump(),
#    so before the fix it raised the cue on pure geometry.
# --------------------------------------------------------------------------- #
def test_virtualized_jump_own_render_does_not_raise_cue():
    source = _harness(
        r"""
function renderMessages(options){
  // The virtualized jump render: capture the pre-render viewport, mount the
  // target row plus its neighbours into the window, done. Tail untouched.
  _renderCallCount++;
  const snap = _captureMessageScrollSnapshot();
  container.scrollHeight += 1200;
  userRowPresent = true;
  _scrollAfterMessageRender(!!(options && options.preserveScroll), snap);
  advanceSeen();
}
(async () => {
  plantSeen();
  await jumpToTurnQuestion(5, -1, {});
  runFrames();
  console.log(JSON.stringify({ cue: cueState(), renders: _renderCallCount, framesLeft: frames.length }));
})().catch((err) => { console.error(err && err.stack || err); process.exit(1); });
"""
    )
    result = _run_node(source)
    assert result["renders"] == 1, "the jump must have run its own preserve-scroll render"
    assert result["cue"]["label"] == "End", (
        "mounting older history into the virtual window is not a new reply; "
        f"the pill must stay on End, got {result['cue']}"
    )
    assert result["cue"]["visible"] is False


# --------------------------------------------------------------------------- #
# 2. Internal measurement render: re-measuring rows grows the transcript with
#    no content change (the `_internalMeasurement` render stays unwrapped).
# --------------------------------------------------------------------------- #
def test_internal_measurement_render_does_not_raise_cue():
    source = _harness(
        r"""
plantSeen();
const snap = _captureMessageScrollSnapshot();
// Re-measurement of the mounted rows: taller rows, same content.
container.scrollHeight += 300;
_scrollAfterMessageRender(true, snap);
advanceSeen();
console.log(JSON.stringify({ cue: cueState() }));
"""
    )
    result = _run_node(source)
    assert result["cue"]["label"] == "End", (
        "a measurement render that only re-measures rows must not read as a "
        f"new reply, got {result['cue']}"
    )
    assert result["cue"]["visible"] is False


# --------------------------------------------------------------------------- #
# 3. Blank-viewport recovery: the nested renderMessages() runs after the jump
#    released the pin, and its re-window grows the transcript.
# --------------------------------------------------------------------------- #
def test_blank_viewport_recovery_nested_render_does_not_raise_cue():
    source = _harness(
        r"""
function renderMessages(options){
  _renderCallCount++;
  const snap = _captureMessageScrollSnapshot();
  // Recovery re-mounts the window after the blank detection.
  container.scrollHeight += 2400;
  _scrollAfterMessageRender(!!(options && options.preserveScroll), snap);
  advanceSeen();
}
const virtualWindow = { virtualized: true, start: 0, end: 40, topPad: 0, bottomPad: 8000, total: 300, tailStart: 40 };
plantSeen();
const recovered = _maybeRecoverVirtualizedBlankViewport({}, true, virtualWindow, _captureMessageRecoveryOwnership());
console.log(JSON.stringify({ cue: cueState(), recovered, renders: _renderCallCount }));
"""
    )
    result = _run_node(source)
    assert result["recovered"] is True
    assert result["renders"] == 1, "recovery must have run its nested render"
    assert result["cue"]["label"] == "End", (
        "the blank-viewport recovery render mounts existing rows; it must not "
        f"raise the cue, got {result['cue']}"
    )
    assert result["cue"]["visible"] is False


# --------------------------------------------------------------------------- #
# 4. `_ensureAllMessagesLoaded()` prepends older history and shifts the last
#    message's raw index. The tail identity must survive that wholesale
#    replace: no id on imported rows, same newest message.
# --------------------------------------------------------------------------- #
def test_older_history_prepend_does_not_raise_cue():
    source = _harness(
        r"""
function plain(i, role, text){ return { role, content: text }; }
const tailUser = plain(29, 'user', 'Question 30');
const tailReply = plain(30, 'assistant', 'Answer 30: the tail of the transcript.');
S.messages = [];
for(let i = 1; i <= 29; i++) S.messages.push(plain(i, i % 2 ? 'user' : 'assistant', 'row ' + i));
S.messages.push(tailUser, tailReply);
plantSeen();
const snap = _captureMessageScrollSnapshot();
// _ensureAllMessagesLoaded(): wholesale replace, older history prepended,
// newest message untouched (its raw index moves 30 -> 230).
const older = [];
for(let i = 1; i <= 200; i++) older.push(plain(i, i % 2 ? 'user' : 'assistant', 'prepended ' + i));
S.messages = older.concat(S.messages);
container.scrollHeight += 4000;
_scrollAfterMessageRender(true, snap);
console.log(JSON.stringify({ cue: cueState(), prepended: S.messages.length, tail: S.messages[S.messages.length - 1].content }));
"""
    )
    result = _run_node(source)
    assert result["prepended"] == 231, "scenario must have prepended older history"
    assert result["tail"].startswith("Answer 30"), "the newest message must be the same row"
    assert result["cue"]["label"] == "End", (
        "prepending older history is not a new reply; the pill must stay on "
        f"End, got {result['cue']}"
    )
    assert result["cue"]["visible"] is False


# --------------------------------------------------------------------------- #
# 5. STREAMING GATE (the case that killed _geometryOnly): a token lands while
#    a measurement render is in flight. The growth must still raise the cue.
# --------------------------------------------------------------------------- #
def test_streaming_measurement_render_coinciding_with_token_raises_cue():
    source = _harness(
        r"""
S.busy = true;
S.activeStreamId = 'stream-1';
S.messages = [{ role: 'user', content: 'Question 1' }];
liveTurn.present = true;
liveTurn.textContent = 'partial answer';
plantSeen();
const snap = _captureMessageScrollSnapshot();
// The next streamed token arrives while the measurement render runs: the
// live turn grows and the rebuilt transcript is taller.
liveTurn.textContent += ' and a much longer continuation of the streamed answer. '.repeat(40);
container.scrollHeight += 400;
_scrollAfterMessageRender(true, snap);
advanceSeen();
console.log(JSON.stringify({ cue: cueState() }));
"""
    )
    result = _run_node(source)
    assert result["cue"]["label"] == "New message", (
        "a real token that lands during a measurement render must still raise "
        f"the cue, got {result['cue']}"
    )
    assert result["cue"]["newMessageClass"] is True


# --------------------------------------------------------------------------- #
# 6. STREAMING GATE: a pinned follower sees the reply at the tail; no cue.
# --------------------------------------------------------------------------- #
def test_pinned_follow_new_reply_does_not_show_new_message_cue():
    source = _harness(
        r"""
_messageUserUnpinned = false;
_scrollPinned = true;
container.scrollHeight = 5000;
container.scrollTop = 4400; // bottom gap 0: pinned at the tail
S.busy = true;
S.activeStreamId = 'stream-1';
liveTurn.present = true;
liveTurn.textContent = 'streaming';
const snap = _captureMessageScrollSnapshot();
liveTurn.textContent += ' more tokens arriving now';
container.scrollHeight += 300;
_scrollAfterMessageRender(true, snap);
console.log(JSON.stringify({ cue: cueState() }));
"""
    )
    result = _run_node(source)
    assert result["cue"]["visible"] is False
    assert result["cue"]["label"] == "End"


# --------------------------------------------------------------------------- #
# 7. STREAMING GATE: the terminal render shrinks the transcript when the live
#    turn is swapped for the settled row. A cue already showing must survive.
# --------------------------------------------------------------------------- #
def test_terminal_shrink_render_keeps_an_already_raised_cue():
    source = _harness(
        r"""
_showNewMessageScrollCue();
const before = cueState();
S.busy = false;
S.activeStreamId = null;
liveTurn.present = true;
liveTurn.textContent = 'the full streamed reply';
S.messages = [{ role: 'user', content: 'Question 1' }, { role: 'assistant', content: 'the full streamed reply' }];
plantSeen();
const snap = _captureMessageScrollSnapshot();
// Terminal render: the live turn is replaced by the settled row and the
// transcript comes out SHORTER than the pre-wipe height.
liveTurn.present = false;
container.scrollHeight = 3800;
_scrollAfterMessageRender(true, snap);
advanceSeen();
console.log(JSON.stringify({ before, cue: cueState() }));
"""
    )
    result = _run_node(source)
    assert result["before"]["label"] == "New message"
    assert result["cue"]["label"] == "New message", (
        "a shrink must not clear (or falsely re-judge) an already raised cue, "
        f"got {result['cue']}"
    )
    assert result["cue"]["visible"] is True


# --------------------------------------------------------------------------- #
# 8. STREAMING GATE: after the stream settles, an unpinned reader's cue is
#    still showing (settle render grows below the restored viewport).
# --------------------------------------------------------------------------- #
def test_settled_stream_keeps_new_message_cue_for_unpinned_reader():
    source = _harness(
        r"""
S.busy = true;
S.activeStreamId = 'stream-1';
_showNewMessageScrollCue();
plantSeen();
const snap = _captureMessageScrollSnapshot();
// Settle: the live turn becomes a stored message, live text drains out of the
// DOM, and the transcript grows slightly below the reader.
liveTurn.present = false;
S.messages = [{ role: 'user', content: 'Question 1' }, { role: 'assistant', content: 'the settled reply' }];
S.activeStreamId = null;
S.busy = false;
container.scrollHeight += 12; // under the 24px growth threshold
_scrollAfterMessageRender(true, snap);
advanceSeen();
console.log(JSON.stringify({ cue: cueState() }));
"""
    )
    result = _run_node(source)
    assert result["cue"]["label"] == "New message", (
        "a real reply that settles under an unpinned reader must keep the cue, "
        f"got {result['cue']}"
    )


# --------------------------------------------------------------------------- #
# 9. Acceptance: a cue already showing BEFORE a jump survives the jump.
# --------------------------------------------------------------------------- #
def test_cue_shown_before_jump_survives_the_jump():
    source = _harness(
        r"""
_showNewMessageScrollCue();
plantSeen();
const before = cueState();
function renderMessages(options){
  _renderCallCount++;
  const snap = _captureMessageScrollSnapshot();
  // _renderTranscriptForJump(): full render that mounts older history.
  container.scrollHeight += 3000;
  _scrollAfterMessageRender(!!(options && options.preserveScroll), snap);
  advanceSeen();
}
_renderTranscriptForJump();
console.log(JSON.stringify({ before, after: cueState() }));
"""
    )
    result = _run_node(source)
    assert result["before"]["label"] == "New message"
    assert result["after"]["label"] == "New message", (
        "a cue that was already showing before the jump must be kept, got "
        f"{result['after']}"
    )
    assert result["after"]["visible"] is True


# --------------------------------------------------------------------------- #
# 10. GATE: an idle append renders AFTER the push, so the render's own snapshot
#     already contains the new tail. The seen-baseline must still detect it —
#     a snapshot-only judge (the geometry-marking family of fixes) swallows it.
# --------------------------------------------------------------------------- #
def test_idle_append_under_unpinned_reader_raises_cue():
    source = _harness(
        r"""
plantSeen();
S.messages.push({ role: 'assistant', content: 'A reply that arrived while the reader was away.' });
function renderMessages(options){
  _renderCallCount++;
  const snap = _captureMessageScrollSnapshot();
  // The appended row mounts: the transcript grows below the reader. The
  // snapshot was captured AFTER the push, so it and the post-render tail are
  // identical — only the seen-baseline can tell this from geometry.
  container.scrollHeight += 160;
  _scrollAfterMessageRender(!!(options && options.preserveScroll), snap);
  advanceSeen();
}
renderMessages({ preserveScroll: true });
console.log(JSON.stringify({ cue: cueState(), renders: _renderCallCount }));
"""
    )
    result = _run_node(source)
    assert result["renders"] == 1
    assert result["cue"]["label"] == "New message", (
        "a real reply that landed just before a render must raise the cue "
        f"(snapshot-only judges swallow it), got {result['cue']}"
    )
    assert result["cue"]["newMessageClass"] is True


# --------------------------------------------------------------------------- #
# 11. Boot/restore: an unpinned session's first full render mounts the whole
#     history (huge growth, no reply arriving). Must stay on End.
# --------------------------------------------------------------------------- #
def test_boot_mount_of_full_history_does_not_raise_cue():
    source = _harness(
        r"""
// Fresh page: no render has advanced the seen-baseline yet.
const snap = _captureMessageScrollSnapshot();
container.scrollHeight += 9000; // the whole history mounts below the reader
_scrollAfterMessageRender(true, snap);
advanceSeen();
console.log(JSON.stringify({ cue: cueState() }));
"""
    )
    result = _run_node(source)
    assert result["cue"]["label"] == "End", (
        "restoring an unpinned session mounts history below the reader; that "
        f"is not a reply, got {result['cue']}"
    )
    assert result["cue"]["visible"] is False


# --------------------------------------------------------------------------- #
# 12. STREAM→TERMINAL HANDOFF (review round on #9429): the pre-arrival witness
#     adopted when the stream STARTS must survive into the terminal render.
#     Lazy adoption after the render (the null-baseline branch) marked the
#     unseen completed reply as seen, so both the render snapshot and the
#     witness described the arrived tail and the cue was suppressed — the
#     reviewer's phone touch flow with virtualization off.
# --------------------------------------------------------------------------- #
def test_stream_to_terminal_handoff_raises_cue_for_unpinned_reader():
    source = _harness(
        r"""
// Long transcript, reader parked at the tail.
S.messages = [];
for(let i = 1; i <= 60; i++){
  S.messages.push({ role: 'user', content: 'Question ' + i });
  S.messages.push({ role: 'assistant', content: 'Answer ' + i + ': ' + 'tall row text '.repeat(40) });
}
container.scrollHeight = 5000;
container.scrollTop = 4400; // distance 0
// Stream start: the user message is pushed, then messages.js calls
// _resetStreamScrollFollow(). The pre-arrival witness is adopted HERE.
S.messages.push({ role: 'user', content: 'A new question from the reader' });
_resetStreamScrollFollow();
// Reader drags away (>1300px from the bottom) while the reply streams.
container.scrollTop = 300; // distance = 5000 - 300 - 600 = 4100
_scrollPinned = false;
_messageUserUnpinned = true;
// Tokens land in the live turn; live DOM updates do not run renderMessages.
liveTurn.present = true;
liveTurn.textContent = 'streaming partial answer that keeps growing with every token… ';
// Reply completes: the completed tail is already in S.messages when the
// terminal render runs (idle/settle push order), and the rebuild grows 48px.
liveTurn.present = false;
S.messages.push({ role: 'assistant', content: 'The completed final reply, long enough to settle at the tail.' });
const snap = _captureMessageScrollSnapshot();
container.scrollHeight = 5048;
container.scrollTop = 300;
_scrollAfterMessageRender(true, snap);
advanceSeen();
console.log(JSON.stringify({ cue: cueState() }));
"""
    )
    result = _run_node(source)
    assert result["cue"]["label"] == "New message", (
        "a reply that completed before the terminal render must still raise "
        "the cue for an away reader (the stream-to-terminal handoff must keep "
        f"the pre-arrival witness), got {result['cue']}"
    )
    assert result["cue"]["newMessageClass"] is True


# --------------------------------------------------------------------------- #
# 13. STREAM→TERMINAL HANDOFF control: a pinned follower is at the tail when
#     the reply settles, so the same handoff must NOT raise the cue.
# --------------------------------------------------------------------------- #
def test_stream_to_terminal_handoff_pinned_reader_stays_on_end():
    source = _harness(
        r"""
S.messages = [
  { role: 'user', content: 'Question 1' },
  { role: 'assistant', content: 'Answer 1' },
];
container.scrollHeight = 5000;
container.scrollTop = 4400; // distance 0: pinned follower
S.messages.push({ role: 'user', content: 'Follow-up question' });
_resetStreamScrollFollow();
// The follower stays pinned: the app keeps scrollTop at the bottom.
_scrollPinned = true;
_messageUserUnpinned = false;
liveTurn.present = true;
liveTurn.textContent = 'streaming answer for a reader who never left the tail… ';
liveTurn.present = false;
S.messages.push({ role: 'assistant', content: 'The settled reply.' });
const snap = _captureMessageScrollSnapshot();
container.scrollHeight = 5048;
container.scrollTop = 4448; // still at the tail (5048 - 600)
_scrollAfterMessageRender(true, snap);
advanceSeen();
console.log(JSON.stringify({ cue: cueState() }));
"""
    )
    result = _run_node(source)
    assert result["cue"]["label"] == "End", (
        "a pinned follower sees the settled reply in view; the handoff must "
        f"not raise a new-message cue, got {result['cue']}"
    )
    assert result["cue"]["visible"] is False


# --------------------------------------------------------------------------- #
# 14. Manual scroll to the tail (review round on #9429): the scroll handler's
#     near-tail branch clears the arrival cue; it must also adopt the tail as
#     seen. Otherwise a later measurement render compares against a stale
#     baseline and raises "New message" for text the reader already read.
# --------------------------------------------------------------------------- #
def test_manual_scroll_to_tail_rebaselines_and_does_not_raise_cue():
    source = _harness(
        r"""
S.messages = [
  { role: 'user', content: 'Question 1' },
  { role: 'assistant', content: 'Answer 1' },
];
container.scrollHeight = 5000;
container.scrollTop = 3000; // distance 1400: the reader is away from the tail
plantSeen(); // seen-baseline = the tail the reader had in view earlier
// A reply arrives while the reader is away, but its own render stayed under
// the growth gate (virtual window re-derivation), so the cue was never shown
// and the baseline was NOT advanced — the documented shrink-under-gate case.
S.messages.push({ role: 'assistant', content: 'A reply that landed while the reader was away.' });
// The reader manually scrolls back to the tail and sees that reply. This is
// what the scroll handler's near-tail branch runs; the pre-fix handler only
// cleared the cue.
if(typeof _markMessageTailCaughtUp === 'function') _markMessageTailCaughtUp(0);
else _clearNewMessageScrollCue();
// The reader drifts away again (>80px), then a MEASUREMENT render grows the
// transcript with no content change.
container.scrollTop = 3000;
const snap = _captureMessageScrollSnapshot();
container.scrollHeight += 200;
_scrollAfterMessageRender(false, snap);
advanceSeen();
console.log(JSON.stringify({ cue: cueState() }));
"""
    )
    result = _run_node(source)
    assert result["cue"]["label"] == "End", (
        "text the reader already scrolled to must not come back as 'New "
        f"message' after a geometry-only render, got {result['cue']}"
    )
    assert result["cue"]["visible"] is False


# --------------------------------------------------------------------------- #
# 15. Wiring: the scroll listener is an anonymous callback the node harness
#     cannot extract by name, so pin the near-tail branch at the source-shape
#     level. Case 14 covers the helper's behaviour.
# --------------------------------------------------------------------------- #
def test_scroll_listener_near_tail_branch_marks_tail_caught_up():
    src = UI_JS.read_text(encoding="utf-8")
    assert "if(typeof _markMessageTailCaughtUp==='function') _markMessageTailCaughtUp(bottomDistance);" in src, (
        "the scroll handler's near-tail branch must clear the cue AND adopt "
        "the tail as seen; otherwise a later render re-raises it"
    )


# --------------------------------------------------------------------------- #
# 16. Control for case 14: adopting the tail when the reader is AT it must not
#     swallow a GENUINE reply that arrives afterwards.
# --------------------------------------------------------------------------- #
def test_reply_arriving_after_manual_scroll_to_tail_still_raises_cue():
    source = _harness(
        r"""
S.messages = [
  { role: 'user', content: 'Question 1' },
  { role: 'assistant', content: 'Answer 1' },
];
container.scrollHeight = 5000;
container.scrollTop = 3000;
plantSeen();
// Reply T1 arrives while the reader is away (its render stayed under the gate).
S.messages.push({ role: 'assistant', content: 'Reply T1 that the reader will scroll to.' });
// The reader scrolls to the tail and reads T1; the handler adopts T1.
container.scrollTop = 4400; // distance 0
if(typeof _markMessageTailCaughtUp === 'function') _markMessageTailCaughtUp(0);
// The reader drifts away again, then a GENUINE new reply T2 arrives.
container.scrollTop = 3000;
S.messages.push({ role: 'assistant', content: 'A genuinely new reply T2.' });
const snap = _captureMessageScrollSnapshot();
container.scrollHeight += 160;
_scrollAfterMessageRender(false, snap);
advanceSeen();
console.log(JSON.stringify({ cue: cueState() }));
"""
    )
    result = _run_node(source)
    assert result["cue"]["label"] == "New message", (
        "adopting the tail the reader already saw must not swallow a reply "
        f"that arrives afterwards, got {result['cue']}"
    )
    assert result["cue"]["visible"] is True


# --------------------------------------------------------------------------- #
# 17. Band control (Greptile round 2): the cue is cleared across the whole
#     near-tail band, but the seen-baseline may only advance within 80px.
#     A reader at 81-249px who never saw an arrival must still get its cue
#     when a later geometry-only render grows the transcript.
# --------------------------------------------------------------------------- #
def test_near_band_scroll_does_not_consume_an_unseen_reply():
    source = _harness(
        r"""
S.messages = [
  { role: 'user', content: 'Question 1' },
  { role: 'assistant', content: 'Answer 1' },
];
container.scrollHeight = 5000;
container.scrollTop = 4200; // distance 200: inside the near band, past 80px
plantSeen();
// A reply arrives while the reader is 200px away; its own render stayed under
// the growth gate, so no cue was shown and the baseline stayed behind.
S.messages.push({ role: 'assistant', content: 'A reply the reader has not seen yet.' });
// The reader scrolls within the band (still 200px). The handler clears the cue
// but must NOT consume the unseen reply as seen.
if(typeof _markMessageTailCaughtUp === 'function') _markMessageTailCaughtUp(200);
else _clearNewMessageScrollCue();
// The reader drifts away, then a MEASUREMENT render grows without new content.
container.scrollTop = 3000;
const snap = _captureMessageScrollSnapshot();
container.scrollHeight += 200;
_scrollAfterMessageRender(false, snap);
advanceSeen();
console.log(JSON.stringify({ cue: cueState() }));
"""
    )
    result = _run_node(source)
    assert result["cue"]["label"] == "New message", (
        "a reader inside the 81-249px band has not seen the reply; the cue "
        f"must still raise, got {result['cue']}"
    )
    assert result["cue"]["visible"] is True