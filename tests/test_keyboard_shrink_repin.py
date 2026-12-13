"""Regression test: a soft-keyboard viewport shrink must hand the bottom reader to
the composer-resize re-pin.

Every pre-existing re-pin path is gated on the composer box growing, so when the
Android Firefox soft keyboard shrinks the layout viewport nothing fires and a
reader pinned to the transcript tail is stranded above it. The fix under test is
one ResizeObserver on the #messages pane whose callback makes exactly four
decisions before delegating: a pane the document no longer holds returns, a
tracked element that is not the live pane is re-observed and returns without
measuring, the freshly read clientWidth/clientHeight pair is stored, and the
delivery is discarded when the width moved, when the height did not move, or
when the height grew. Everything past that point, including whether this reader
is a follower at all, belongs to _repinMessagesAfterComposerResize(), which is
the shipped function the harness runs rather than a stub.

The observer is attached at module scope where the pane's own scroll listener is
wired up, and re-seeded from _resetScrollDirectionTracker() so a session switch
that left the observer bound to a detached node recovers.

Executed Node VM tests run the shipped static/ui.js block verbatim against a fake
scroller, a fake document and a fake ResizeObserver, so no browser and no device
is involved. Geometry is the measured fold transition: scrollHeight 14625,
clientHeight 698 to 336, scrollTop 13927. The fake scroller floors scrollHeight
at clientHeight the way the CSSOM does and applies a step's geometry as one
layout with a native offset clamp, and the fake observer keeps a registered
target set, so a delivery is a changed observed box rather than a hard-coded
callback: a layout nobody observed cannot wake it, and observe() queues the one
initial notification the specification requires.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
UI_JS = (REPO / "static" / "ui.js").read_text(encoding="utf-8")

NODE_BIN = shutil.which("node") or str(pathlib.Path.home() / ".local/bin/node")
_node_available = pathlib.Path(NODE_BIN).exists()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")

# Reader exactly at the tail of a 14625px transcript in a 698px viewport.
BOTTOM = {"scrollHeight": 14625, "clientHeight": 698, "scrollTop": 13927}
# The same transcript already folded to the 336px keyboard height, at its bottom.
BOTTOM_FOLDED = {"scrollHeight": 14625, "clientHeight": 336, "scrollTop": 14289}

_SHRINK_BLOCK_START = "// Android Firefox's soft keyboard shrinks the layout viewport"
_SHRINK_BLOCK_END = "\n_attachKeyboardShrinkObserver();"


def _function_source(name: str) -> str:
    """The shipped definition of `name`, braces and all, sliced out of static/ui.js."""
    start = UI_JS.index(f"function {name}(")
    open_brace = UI_JS.index("{", start)
    depth = 0
    for index in range(open_brace, len(UI_JS)):
        char = UI_JS[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return UI_JS[start:index + 1]
    raise AssertionError(f"{name} is not balanced")


def _extract_keyboard_shrink_block() -> str:
    """The shipped observer state, both callbacks and the module-scope mount."""
    start = UI_JS.index(_SHRINK_BLOCK_START)
    end = UI_JS.index(_SHRINK_BLOCK_END, start) + len(_SHRINK_BLOCK_END)
    source = UI_JS[start:end]
    for name in ("_onKeyboardShrinkResize", "_attachKeyboardShrinkObserver",
                 "_keyboardShrinkEl", "_keyboardShrinkObserver",
                 "_keyboardShrinkLastWidth", "_keyboardShrinkLastHeight"):
        assert name in source, f"Missing actual identifier {name}"
    return source


# The shipped scroll listener's own verdict for a reader who scrolled away. The
# harness reproduces these assignments rather than inventing an unpin, and
# test_unpin_assignments_the_harness_reproduces_are_the_shipped_ones pins them.
_SHIPPED_UNPIN = "_cancelBottomSettle();\n        _nearBottomCount=0;\n" \
                 "        _scrollPinned=false;\n        _messageUserUnpinned=true;"

SANDBOX = r"""
const payload = __PAYLOAD__;
const DEFAULT_CLIENT_WIDTH = 360;
let paneSeq = 0;
let mounted = null;
let held = null;

function makeEl(geo, id){
  const e = {
    id,
    _content: geo.scrollHeight,
    clientHeight: geo.clientHeight,
    _w: (typeof geo.clientWidth === 'number' ? geo.clientWidth : DEFAULT_CLIENT_WIDTH),
    _scrollTop: geo.scrollTop,
    writes: [],
    _detached: false,
  };
  Object.defineProperty(e, 'clientWidth', { get(){ return e._w; }, set(v){ e._w = v; } });
  // The CSSOM floors scrollHeight at the box, so a non-overflowing pane reports
  // its own scrollport rather than the height of its content.
  Object.defineProperty(e, 'scrollHeight', {
    get(){ return Math.max(e._content, e.clientHeight); },
  });
  Object.defineProperty(e, 'scrollTop', {
    get(){ return e._scrollTop; },
    // The setter is the native clamp: a write past the maximum lands on it, so
    // the recorded value is what JS asked for and _scrollTop is where the
    // reader ended up.
    set(v){
      e.writes.push(v);
      e._scrollTop = Math.min(Math.max(v, 0),
                              Math.max(e.scrollHeight - e.clientHeight, 0));
    },
  });
  return e;
}
function boxOf(t){
  // A node the document no longer holds is not rendered, and the browser reports
  // an observed box that stopped rendering at zero.
  if (t._detached) return [0, 0];
  // The shipped observer registers {box:'border-box'} and reasons in
  // clientHeight/clientWidth, so the scrollport is the box that has to move to
  // notify it.
  return [t.clientHeight, t._w];
}
// The browser clamps the offset once the whole layout is applied, and that clamp
// is native: it never shows up as a JS write.
function clampNative(e){
  e._scrollTop = Math.min(Math.max(e._scrollTop, 0),
                          Math.max(e.scrollHeight - e.clientHeight, 0));
}

const initialPane = makeEl(payload.initial, 'paneA');
clampNative(initialPane);
mounted = initialPane;

const document = { getElementById: (id) => (id === 'messages' ? mounted : null) };
const $ = (id) => document.getElementById(id);
const window = {};
const observers = [];
let callbackRuns = 0;
function ResizeObserver(cb){
  this._cb = cb;
  this._targets = new Map();
  this._seen = new Map();
  this.observe = (t, opts) => {
    this._targets.set(t, (opts && opts.box) || 'content-box');
    // observe() queues an initial notification, so a freshly registered target
    // is delivered exactly once even when its box never moved.
    this._seen.delete(t);
  };
  this.disconnect = () => { this._targets.clear(); this._seen.clear(); };
  observers.push(this);
}
if (payload.hasResizeObserver) window.ResizeObserver = ResizeObserver;
// At most one delivery per layout, and only for boxes this observer actually
// registered: a node it never observed cannot notify it.
function deliver(recordOnly){
  const ro = _keyboardShrinkObserver;
  if (!ro) return 0;
  const changed = [];
  for (const t of ro._targets.keys()) {
    const now = boxOf(t);
    const prev = ro._seen.get(t);
    if (!prev || prev[0] !== now[0] || prev[1] !== now[1]) changed.push(t);
    ro._seen.set(t, now);
  }
  if (recordOnly || !changed.length) return 0;
  callbackRuns += 1;
  ro._cb(changed.map((t) => ({
    target: t,
    contentRect: { width: t._w, height: t.clientHeight },
  })));
  return 1;
}

// Pin state the delegated function reads, and the module-scope scratch the
// shipped helpers assign.
let _scrollPinned = payload.pinned;
let _messageUserUnpinned = payload.unpinned;
let _lastScrollTop = null;
let _lastMessageClientHeight = null;
let _lastMessageScrollHeight = null;
let _nearBottomCount = 0;
let _programmaticScroll = false;
let _programmaticScrollSetAt = 0;
let _messageScrollInputTailHeight = null;
let _messageScrollInputTailConsumedGeneration = 0;
let _messageScrollInputTailGeneration = 0;
let _touchStartY = null;
let _messageTouchScrollActive = false;
let _lastMessageTouchScrollIntentMs = -Infinity;
let _lastMessageWheelIntentMs = -Infinity;
let _lastMessageScrollIntentMs = -Infinity;
let _lastMessageKeyScrollIntentMs = -Infinity;
let _deferredOlderMessagesTimer = 0;
const performance = { now: () => 4242 };
const frames = [];
function requestAnimationFrame(cb){ frames.push(cb); return frames.length; }
function _deferClearProgrammaticScroll(){}
function _recentNonMessageScrollIntent(){ return false; }
function _cancelMessageJumpScroll(){}
function _cancelBottomSettle(){}
function _clearNewMessageScrollCue(){}
function clearTimeout(){}

// Production re-pin path, injected verbatim from static/ui.js: the callback
// under test owns the trigger, this owns the decision.
__BOTTOM_DISTANCE__
__REPIN__
__SET_MESSAGE_SCROLL_TO_BOTTOM__
__RESET_TRACKER__

// Production keyboard-shrink block, injected verbatim from static/ui.js.
__SHRINK_BLOCK__

// Entry counters for the two delegated helpers, so a bail inside them is told
// apart from a bail inside the callback under test.
let _repinEntries = 0;
let _setToBottomEntries = 0;
const _shippedRepin = _repinMessagesAfterComposerResize;
const _shippedSetToBottom = _setMessageScrollToBottom;
_repinMessagesAfterComposerResize = function _repinMessagesAfterComposerResize(){
  _repinEntries += 1;
  return _shippedRepin();
};
_setMessageScrollToBottom = function _setMessageScrollToBottom(){
  _setToBottomEntries += 1;
  return _shippedSetToBottom();
};

const steps = [];
for (const s of payload.steps) {
  let error = null;
  if (s.replaceMessages) {
    if (mounted) mounted._detached = true;
    paneSeq += 1;
    mounted = makeEl(s.replaceMessages, 'pane' + String.fromCharCode(65 + paneSeq));
  }
  const node = mounted || held;
  const firstWrite = node ? node.writes.length : 0;
  const runsBefore = callbackRuns;
  const repinBefore = _repinEntries;
  const setBottomBefore = _setToBottomEntries;
  if (node) {
    if (typeof s.scrollHeight === 'number') node._content = s.scrollHeight;
    if (typeof s.clientWidth === 'number') node.clientWidth = s.clientWidth;
    if (typeof s.clientHeight === 'number') node.clientHeight = s.clientHeight;
    if (typeof s.scrollTop === 'number') node._scrollTop = s.scrollTop;
    // Every geometry field lands atomically before the clamp, so a step is one
    // layout rather than a sequence of writes.
    clampNative(node);
  }
  if (s.unpinReader) {
    // The shipped scroll listener's movedUp branch, assignment for assignment.
    _cancelBottomSettle();
    _nearBottomCount = 0;
    _scrollPinned = false;
    _messageUserUnpinned = true;
  }
  if (s.repinReader) { _scrollPinned = true; _messageUserUnpinned = false; }
  if (s.paneAbsent && mounted) { held = mounted; mounted = null; }
  if (s.panePresent && held) { mounted = held; held = null; }
  let delivered = 0;
  try {
    if (s.attach) _attachKeyboardShrinkObserver();
    if (s.resetTracker) _resetScrollDirectionTracker();
    delivered = deliver(!!s.missedObservation);
  } catch (err) {
    error = String((err && err.stack) || err);
  }
  const observed = _keyboardShrinkObserver
    ? [..._keyboardShrinkObserver._targets.keys()].map((t) => t.id) : [];
  steps.push({
    pane: node ? node.id : null,
    mounted: mounted ? mounted.id : null,
    boundElement: _keyboardShrinkEl ? _keyboardShrinkEl.id : null,
    observed,
    delivered,
    callbackRuns: callbackRuns - runsBefore,
    writes: node ? node.writes.slice(firstWrite) : [],
    scrollTop: node ? node._scrollTop : null,
    clientHeight: node ? node.clientHeight : null,
    clientWidth: node ? node._w : null,
    distance: node ? (node.scrollHeight - node._scrollTop - node.clientHeight) : null,
    repinEntries: _repinEntries - repinBefore,
    setToBottomEntries: _setToBottomEntries - setBottomBefore,
    pinned: _scrollPinned,
    unpinned: _messageUserUnpinned,
    framesPending: frames.length,
    error,
  });
}
console.log(JSON.stringify({
  attached: !!_keyboardShrinkObserver,
  observerCount: observers.length,
  liveTargets: _keyboardShrinkObserver
    ? [..._keyboardShrinkObserver._targets.keys()].filter((t) => !t._detached).length : 0,
  seedWidth: _keyboardShrinkLastWidth,
  seedHeight: _keyboardShrinkLastHeight,
  steps,
}));
"""


def _run_shrink_sequence(initial, steps, *, pinned=True, unpinned=False,
                         has_resize_observer=True):
    """Drive the shipped ResizeObserver callback over observed-box transitions.

    initial: {scrollHeight, clientHeight, scrollTop, clientWidth?} at attach time.
    steps: list of {clientHeight?, clientWidth?, scrollTop?, scrollHeight?,
      replaceMessages?, paneAbsent?, panePresent?, missedObservation?, attach?,
      resetTracker?, unpinReader?, repinReader?}. Every geometry field lands
      atomically before the native clamp, so a step is one layout;
      missedObservation records the layout without notifying the observer, which
      is how a coalesced delivery is modelled.
    Returns the module state plus one record per step: the live element's
    scrollTop writes and resulting distance to the bottom, whether the observer
    delivered at all, and how many times the callback entered the delegated
    re-pin.
    """
    payload = json.dumps({
        "initial": initial,
        "steps": steps,
        "pinned": pinned,
        "unpinned": unpinned,
        "hasResizeObserver": has_resize_observer,
    })
    script = (SANDBOX
              .replace("__PAYLOAD__", payload)
              .replace("__BOTTOM_DISTANCE__", _function_source("_messageBottomDistance"))
              .replace("__REPIN__", _function_source("_repinMessagesAfterComposerResize"))
              .replace("__SET_MESSAGE_SCROLL_TO_BOTTOM__",
                       _function_source("_setMessageScrollToBottom"))
              .replace("__RESET_TRACKER__", _function_source("_resetScrollDirectionTracker"))
              .replace("__SHRINK_BLOCK__", _extract_keyboard_shrink_block()))
    result = subprocess.run([NODE_BIN, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@_node_tests
def test_keyboard_shrink_delegates_the_repin_and_lands_the_reader_on_the_new_bottom():
    """698 to 336 at the tail: the callback clears all four gates, enters the
    re-pin once, and the reader ends at 14625 - 336 = 14289 with nothing left
    below the fold."""
    observed = _run_shrink_sequence(BOTTOM, [{"clientHeight": 336}])
    assert observed["attached"] is True, observed
    step = observed["steps"][0]
    assert step["error"] is None, step
    assert step["delivered"] == 1, step
    assert step["repinEntries"] == 1, step
    assert step["writes"] == [14625], step
    assert step["scrollTop"] == 14289, step
    assert step["distance"] == 0, step


@_node_tests
def test_viewport_growth_delegates_nothing_and_leaves_the_clamp_to_the_engine():
    """336 back to 698: a grow is not the keyboard taking height, and the engine
    clamps scrollTop to the smaller maximum on its own, so the callback must
    return before the re-pin and no JS write may appear. The reader sat at
    14289, the bottom of the 336px box, and lands at 14625 - 698 = 13927
    without the callback touching it."""
    observed = _run_shrink_sequence(BOTTOM_FOLDED, [{"clientHeight": 698}])
    step = observed["steps"][0]
    assert step["delivered"] == 1, step
    assert step["callbackRuns"] == 1, step
    assert step["repinEntries"] == 0, step
    assert step["writes"] == [], step
    assert step["scrollTop"] == 13927, step
    # The pair still moved with the layout, so the next shrink is measured here.
    assert observed["seedHeight"] == 698, observed


@_node_tests
def test_width_change_delegates_nothing_even_with_a_height_change():
    """A rotation or a panel reflow moves clientWidth with clientHeight in one
    layout. Keyboard, composer and IME take height only, so the width gate owns
    this delivery: no re-pin, no write. The pair is still re-stamped, so the
    following pure height loss is judged against 336 and does delegate."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"clientWidth": 780, "clientHeight": 336},
        {"clientHeight": 200},
    ])
    reflow, shrink = observed["steps"]
    assert reflow["delivered"] == 1, reflow
    assert reflow["repinEntries"] == 0, reflow
    assert reflow["writes"] == [], reflow
    assert reflow["scrollTop"] == 13927, reflow
    assert shrink["repinEntries"] == 1, observed
    assert shrink["writes"] == [14625], shrink
    assert shrink["scrollTop"] == 14425, shrink
    assert shrink["distance"] == 0, shrink


@_node_tests
def test_a_delivery_with_unchanged_geometry_delegates_nothing():
    """observe() queues one initial notification for a box that never moved, and
    a later layout can hand the callback the same pair it just stored. Neither
    is a shrink: the height gate holds, and once the box is recorded the
    observer stops delivering unchanged layouts at all. A layout whose
    notification never reached the callback is not a baseline either, so the
    next delivery is still judged against the pair the callback itself stored."""
    observed = _run_shrink_sequence(BOTTOM, [
        {},
        {},
        {"clientHeight": 500, "missedObservation": True},
        {"clientHeight": 336},
    ])
    initial, quiet, missed, shrink = observed["steps"]
    assert initial["delivered"] == 1, initial
    assert initial["callbackRuns"] == 1, initial
    assert initial["repinEntries"] == 0, initial
    assert initial["writes"] == [], initial
    assert quiet["delivered"] == 0, quiet
    assert quiet["callbackRuns"] == 0, quiet
    assert quiet["repinEntries"] == 0, quiet
    assert missed["delivered"] == 0, missed
    assert missed["callbackRuns"] == 0, missed
    assert missed["repinEntries"] == 0, missed
    assert shrink["delivered"] == 1, shrink
    assert shrink["repinEntries"] == 1, observed
    assert shrink["scrollTop"] == 14289, shrink
    assert shrink["distance"] == 0, shrink


@_node_tests
def test_a_swapped_pane_is_re_observed_before_it_is_measured():
    """A re-render hands the document a new #messages that is already folded to
    336 while the tracked pair still describes the old 698 node. The swap
    delivery re-observes the live pane and returns without measuring, so the
    362px the old node never saw is not read as a keyboard shrink. The first
    notification for the new pane, whose box moved not at all, is likewise
    judged against the new pane's own 336, and only the next real loss of
    height reaches the re-pin."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"replaceMessages": {"scrollHeight": 14625, "clientHeight": 336,
                             "scrollTop": 14289}},
        {},
        {"clientHeight": 200},
    ])
    swap, seeded, shrink = observed["steps"]
    assert swap["delivered"] == 1, swap
    assert swap["boundElement"] == "paneB", swap
    assert swap["repinEntries"] == 0, swap
    assert swap["writes"] == [], swap
    assert swap["scrollTop"] == 14289, swap
    assert seeded["delivered"] == 1, seeded
    assert seeded["repinEntries"] == 0, seeded
    assert seeded["writes"] == [], seeded
    assert shrink["delivered"] == 1, shrink
    assert shrink["repinEntries"] == 1, observed
    assert shrink["writes"] == [14625], shrink
    assert shrink["scrollTop"] == 14425, shrink
    assert shrink["distance"] == 0, shrink


@_node_tests
def test_a_delivery_while_the_pane_is_gone_neither_throws_nor_delegates():
    """A notification can arrive after the re-render took #messages out of the
    document. The null-pane gate returns before anything is read, so the
    delivery is silent and the module survives; the observer keeps the pane it
    was following, and once the document holds it again the next height loss is
    judged against the pair that survived the gap."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"clientHeight": 500, "paneAbsent": True},
        {"panePresent": True},
        {"clientHeight": 336},
    ])
    absent, returned, shrink = observed["steps"]
    assert absent["error"] is None, absent
    assert absent["delivered"] == 1, absent
    assert absent["mounted"] is None, absent
    assert absent["repinEntries"] == 0, absent
    assert absent["writes"] == [], absent
    assert absent["boundElement"] == "paneA", absent
    assert returned["mounted"] == "paneA", returned
    assert returned["repinEntries"] == 0, returned
    assert shrink["repinEntries"] == 1, observed
    assert shrink["writes"] == [14625], shrink
    assert shrink["scrollTop"] == 14289, shrink


@_node_tests
def test_the_session_switch_hook_reseeds_the_pair_a_dead_target_left_behind():
    """loadSession() replaces the transcript while the pane is out of the
    document, so the notification for the detached node is consumed by the
    null-pane gate and the observer is never told about the new pane. Nothing it
    is registered for can change again, so without the re-seed the next
    keyboard shrink is never delivered at all. _resetScrollDirectionTracker()
    is the shipped hook that recovers, and after it the shrink is measured
    against the new pane's own box."""
    stranded = _run_shrink_sequence(BOTTOM, [
        {"replaceMessages": dict(BOTTOM), "paneAbsent": True},
        {"panePresent": True},
        {"clientHeight": 336},
    ])
    assert [s["repinEntries"] for s in stranded["steps"]] == [0, 0, 0], stranded
    assert stranded["steps"][2]["boundElement"] == "paneA", stranded["steps"][2]
    assert stranded["liveTargets"] == 0, stranded
    assert stranded["steps"][2]["scrollTop"] == 13927, stranded["steps"][2]

    observed = _run_shrink_sequence(BOTTOM, [
        {"replaceMessages": dict(BOTTOM), "paneAbsent": True},
        {"panePresent": True},
        {"resetTracker": True},
        {"clientHeight": 336},
    ])
    swap, remounted, hooked, shrink = observed["steps"]
    assert swap["delivered"] == 1, swap
    assert swap["boundElement"] == "paneA", swap
    assert remounted["delivered"] == 0, remounted
    assert hooked["boundElement"] == "paneB", hooked
    assert hooked["observed"] == ["paneB"], hooked
    assert hooked["repinEntries"] == 0, hooked
    assert shrink["repinEntries"] == 1, observed
    assert shrink["writes"] == [14625], shrink
    assert shrink["scrollTop"] == 14289, shrink
    assert shrink["distance"] == 0, shrink


@_node_tests
def test_a_browser_without_resizeobserver_attaches_no_observer():
    """window.ResizeObserver is not a given. The mount has to degrade to no
    observer and no exception rather than a half-built one: nothing is
    constructed, nothing is registered, and a shrink simply never arrives."""
    observed = _run_shrink_sequence(BOTTOM, [{"clientHeight": 336}],
                                    has_resize_observer=False)
    assert observed["attached"] is False, observed
    assert observed["observerCount"] == 0, observed
    assert observed["liveTargets"] == 0, observed
    step = observed["steps"][0]
    assert step["error"] is None, step
    assert step["delivered"] == 0, step
    assert step["repinEntries"] == 0, step
    assert step["writes"] == [], step
    assert step["scrollTop"] == 13927, step


@_node_tests
def test_repeated_attaches_reuse_one_observer_and_one_target():
    """The pane's scroll listener, every session switch and the module body all
    reach for the same mount. Re-attaching an already-tracked pane must not
    stack observer instances, targets or callback invocations: one layout is
    one entry into the callback, however many attaches came before it."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"attach": True},
        {"attach": True},
        {"resetTracker": True},
        {"resetTracker": True},
        {"clientHeight": 336},
    ])
    assert observed["observerCount"] == 1, observed
    assert observed["liveTargets"] == 1, observed
    assert observed["steps"][3]["observed"] == ["paneA"], observed["steps"][3]
    step = observed["steps"][4]
    assert step["callbackRuns"] == 1, step
    assert step["repinEntries"] == 1, step
    assert step["writes"] == [14625], step


@_node_tests
def test_a_reader_who_parked_above_the_tail_is_left_where_they_are():
    """The callback's promise stops at the delegation: whether this reader is a
    follower is the re-pin's call, so a shrink that a reader earned by scrolling
    up must still reach it and still move nobody. The unpin is the shipped
    scroll listener's own state transition, not a flag the harness invents."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"unpinReader": True},
        {"clientHeight": 336},
    ])
    swap, shrink = observed["steps"]
    assert swap["pinned"] is False and swap["unpinned"] is True, swap
    assert shrink["delivered"] == 1, shrink
    assert shrink["repinEntries"] == 1, shrink
    assert shrink["setToBottomEntries"] == 0, shrink
    assert shrink["writes"] == [], shrink
    assert shrink["scrollTop"] == 13927, shrink
    # And a reader who came back to the tail is handed to the re-pin as usual.
    followed = _run_shrink_sequence(BOTTOM, [
        {"unpinReader": True},
        {"repinReader": True},
        {"clientHeight": 336},
    ])
    assert followed["steps"][2]["repinEntries"] == 1, followed
    assert followed["steps"][2]["writes"] == [14625], followed["steps"][2]
    assert followed["steps"][2]["distance"] == 0, followed["steps"][2]


def test_the_observer_is_mounted_at_module_scope_after_the_scroll_listener():
    """The trigger lives beside the pane's own scroll listener, not inside a
    focus path that can leave it disconnected: the block sits at module scope
    between that IIFE and the next top-level function, mounts itself once, and
    is the only ResizeObserver in it."""
    start = UI_JS.index(_SHRINK_BLOCK_START)
    end = UI_JS.index(_SHRINK_BLOCK_END, start) + len(_SHRINK_BLOCK_END)
    assert UI_JS[start - len("})();\n"):start] == "})();\n", "not mounted after the IIFE"
    assert UI_JS[end:end + len("\nfunction _fmtTokens(")] == "\nfunction _fmtTokens("
    block = UI_JS[start:end]
    assert block.count("new ResizeObserver(") == 1, block
    assert block.count(_SHRINK_BLOCK_END) == 1, block
    assert "window.ResizeObserver" in block, block
    # The session-switch hook re-seeds through the same mount, last in its body.
    tracker = _function_source("_resetScrollDirectionTracker")
    assert tracker.rstrip().endswith("}"), tracker
    assert "_attachKeyboardShrinkObserver();\n}" in tracker, tracker


def test_unpin_assignments_the_harness_reproduces_are_the_shipped_ones():
    """The unpin step replays the scroll listener's movedUp branch, so that
    branch's four assignments are part of this file's contract with ui.js."""
    assert _SHIPPED_UNPIN in UI_JS, _SHIPPED_UNPIN
    assert "function _repinMessagesAfterComposerResize(){\n" \
        "  if(_messageUserUnpinned || !_scrollPinned) return;" in UI_JS
