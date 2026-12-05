"""Regression test: a soft-keyboard viewport shrink must re-pin the bottom reader.

Every composer-side re-pin path is gated on the composer box growing, so when
the soft keyboard shrinks the layout viewport none of them fire and a reader
pinned to the transcript tail is left stranded above it. The fix observes the
messages scroller with a ResizeObserver: on a clientHeight loss, while the
reader is at the tail and has no live scroll intent, it moves them down by the
lost height, clamped to the new bottom, and latches the write as programmatic
so the resulting native scroll is not read back as a scroll-up.

The observer is attached where the pane's own scroll listener is wired up and
lives as long as the pane does: no focus event creates or destroys it, and a
re-rendered pane node is re-observed from inside the callback. Tying the
lifetime to composer focus left the observer disconnected after a fling moved
focus out of the composer, because nothing focused it again.

Tail membership is decided from the pre-shrink geometry (scrollHeight minus
scrollTop minus the baseline height), not from the sticky pin flags: a fling
that Chrome Android coalesces leaves a reader at the true bottom holding
_scrollPinned=false and _messageUserUnpinned=true, and a post-shrink distance
reading counts the keyboard's own height loss and can never clear the tail
band. A finger still on the pane defers to the reader; a released fling does
not suppress the restore.

Executed Node VM tests run the shipped static/ui.js block verbatim against a
fake scroller, a fake document and a fake ResizeObserver, so no browser and no
device is involved. Geometry is the measured fold transition: scrollHeight
14625, clientHeight 698 to 336, scrollTop 13927.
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
# The same transcript with the reader parked 400px above that tail.
ABOVE_TAIL = {"scrollHeight": 14625, "clientHeight": 698, "scrollTop": 13527}


# The keyboard-shrink section runs from its observer state up to the pane IIFE
# that owns the attach call, so document-level wiring cannot hide from the test.
_PANE_IIFE = ("(function(){\n  const el=document.getElementById('messages');\n"
              "  if(!el) return;\n  el.addEventListener('pointerdown',(e)=>{")


def _extract_keyboard_shrink_source() -> str:
    """Extract the shipped observer state, attach function and any document
    wiring between them."""
    start = UI_JS.index("let _keyboardShrinkRepinObserver=null;")
    end = UI_JS.index(_PANE_IIFE, start)
    source = UI_JS[start:end]
    for name in ("_keyboardShrinkRepinObserver", "_attachKeyboardShrinkRepinObserver"):
        assert name in source, f"Missing actual identifier {name}"
    return source


def _run_shrink_sequence(initial, steps, *, pinned=True, unpinned=False,
                         touch_active=False, intents=None, attach=True,
                         auto_follow=True):
    """Drive the shipped ResizeObserver callback over clientHeight transitions.

    initial: {scrollHeight, clientHeight, scrollTop} at attach time.
    steps: list of {clientHeight, scrollTop?, scrollHeight?, fling?,
      focusComposer?, replaceMessages?, winResize?}; scrollTop/scrollHeight and
      replacement are applied outside the callback, modelling the browser
      clamp, stream growth and a re-render rather than an observer write.
    Returns one record per step: the live element's scrollTop writes plus the
    latch and re-stamped baselines the observer left behind.
    """
    payload = json.dumps({
        "initial": initial, "steps": steps,
        "pinned": pinned, "unpinned": unpinned,
        "touchActive": touch_active, "intents": intents or {},
        "attach": attach, "autoFollow": auto_follow,
    })
    script = """
const payload = %s;
const intents = payload.intents;
let paneSeq = 0;
function makeEl(geo, id){
  const e = {
    id,
    scrollHeight: geo.scrollHeight,
    clientHeight: geo.clientHeight,
    _scrollTop: geo.scrollTop,
    writes: [],
    scrollEvents: 0,
  };
  Object.defineProperty(e, 'scrollTop', {
    get(){ return e._scrollTop; },
    set(v){ e.writes.push(v); e._scrollTop = v; },
  });
  return e;
}
let current = makeEl(payload.initial, 'paneA');
const composerInput = { tagName: 'TEXTAREA' };
const composerWrap = { contains: (n) => n === composerInput };
const docHandlers = {};
const document = {
  getElementById: (id) => (id === 'messages' ? current
    : (id === 'composerWrap' ? composerWrap : null)),
  addEventListener: (type, fn) => {
    (docHandlers[type] = docHandlers[type] || []).push(fn);
  },
};
const winHandlers = {};
const window = {
  _autoScrollFollow: payload.autoFollow,
  addEventListener: (type, fn) => {
    (winHandlers[type] = winHandlers[type] || []).push(fn);
  },
};

const observers = [];
function ResizeObserver(cb){
  this._cb = cb;
  this.observe = (t) => { this.observed = t; };
  this.disconnect = () => { this.disconnected = true; this.observed = null; };
  observers.push(this);
}
let _scrollPinned = payload.pinned;
let _messageUserUnpinned = payload.unpinned;
let _messageTouchScrollActive = payload.touchActive;
let _lastScrollTop = null;
let _lastMessageClientHeight = null;
let _lastMessageScrollHeight = null;
let _nearBottomCount = 0;
let _programmaticScroll = false;
let _programmaticScrollSetAt = 0;
let deferClearCalls = 0;
const performance = { now: () => 4242 };
const $ = (id) => document.getElementById(id);
const _deferClearProgrammaticScroll = () => { deferClearCalls += 1; };
const _recentMessageTouchScrollIntent = () => !!intents.touch;
const _recentMessageWheelIntent = () => !!intents.wheel;
const _recentMessageKeyScrollIntent = () => !!intents.key;
const _recentNonMessageScrollIntent = () => !!intents.nonMessage;
// Production keyboard-shrink block, injected verbatim from static/ui.js.
%s
// The pane's own wiring attaches the observer once, at scroll-listener setup.
if (payload.attach) _attachKeyboardShrinkRepinObserver(current);
function fire(type, ev){ (docHandlers[type] || []).forEach((f) => f(ev)); }
const steps = [];
for (const s of payload.steps) {
  if (typeof s.scrollHeight === 'number') current.scrollHeight = s.scrollHeight;
  if (typeof s.scrollTop === 'number') current._scrollTop = s.scrollTop;
  if (s.focusComposer) fire('focusin', { target: composerInput });
  if (s.fling) {
    // The reader drags the transcript: native scroll events, focus leaves the
    // composer, and nothing focuses the composer again.
    current.scrollEvents += 1;
    fire('focusout', { target: composerInput, relatedTarget: null });
  }
  if (s.replaceMessages) current = makeEl(s.replaceMessages, 'pane' + (++paneSeq));
  if (s.winResize) {
    // The keyboard closed and the grow observation never arrived, so only the
    // window resize runs: the baseline has to recover from it.
    if (typeof s.clientHeight === 'number') current.clientHeight = s.clientHeight;
    (winHandlers['resize'] || []).forEach((f) => f());
    steps.push({ element: current.id, clientHeight: current.clientHeight,
      writes: [], scrollEvents: current.scrollEvents,
      lastHeight: _keyboardShrinkRepinObserver
        ? _keyboardShrinkRepinObserver._lastHeight : null });
    continue;
  }

  const isObserverStep = typeof s.clientHeight === 'number';
  if (!isObserverStep) {
    steps.push({ element: current.id, clientHeight: current.clientHeight,
      writes: [], scrollEvents: current.scrollEvents });
    continue;
  }
  if (!_keyboardShrinkRepinObserver) { steps.push({error: 'observer not attached'}); break; }
  const first = current.writes.length;
  current.clientHeight = s.clientHeight;
  _keyboardShrinkRepinObserver._cb();
  steps.push({
    element: current.id,
    clientHeight: s.clientHeight,
    writes: current.writes.slice(first),
    scrollTop: current._scrollTop,
    programmatic: _programmaticScroll,
    programmaticSetAt: _programmaticScrollSetAt,
    deferClearCalls: deferClearCalls,
    lastScrollTop: _lastScrollTop,
    lastClientHeight: _lastMessageClientHeight,
    // Branch outcome observed from outside: the shipped callback carries no instrumentation.
    why: current.writes.length > first ? 'write' : 'gate',
    lastHeight: _keyboardShrinkRepinObserver._lastHeight,
  });
}
console.log(JSON.stringify({
  attached: !!_keyboardShrinkRepinObserver, observerCount: observers.length,
  docListenerTypes: Object.keys(docHandlers),
  resizeListenerCount: (winHandlers['resize'] || []).length,
  observedElement: _keyboardShrinkRepinObserver && _keyboardShrinkRepinObserver.observed
    ? _keyboardShrinkRepinObserver.observed.id : null,
  steps,
}));
""" % (payload, _extract_keyboard_shrink_source())
    result = subprocess.run([NODE_BIN, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@_node_tests
def test_keyboard_shrink_restores_bottom_reader_by_the_viewport_delta():
    """698 to 336 at the tail: the reader lands on the new bottom
    (13927 + 362 = 14289 = 14625 - 336), and the write is latched
    programmatic with _lastScrollTop/_lastMessageClientHeight re-stamped."""
    observed = _run_shrink_sequence(BOTTOM, [{"clientHeight": 336}])
    assert observed["attached"] is True, observed
    step = observed["steps"][0]
    assert step["writes"] == [14289], observed
    assert step["scrollTop"] == 14289, step
    assert step["programmatic"] is True, step
    assert step["programmaticSetAt"] == 4242, step
    assert step["deferClearCalls"] == 1, step
    assert step["lastScrollTop"] == 14289, step
    assert step["lastClientHeight"] == 336, step


@_node_tests
def test_keyboard_grow_edge_writes_nothing():
    """336 back to 698: the composer-side re-pin owns the grow edge, so the
    observer must leave scrollTop alone and claim nothing as programmatic."""
    observed = _run_shrink_sequence(
        {"scrollHeight": 14625, "clientHeight": 336, "scrollTop": 14289},
        [{"clientHeight": 698}],
    )
    step = observed["steps"][0]
    assert step["writes"] == [], observed
    assert step["scrollTop"] == 14289, step
    assert step["programmatic"] is False, step
    assert step["deferClearCalls"] == 0, step


@_node_tests
def test_chrome_fling_reader_at_the_bottom_is_repinned_despite_sticky_unpin():
    """The Chrome Android case: a coalesced fling back to the tail leaves the
    sticky flags false/true, so position, not pin history, decides the restore.
    A reader within the 80px tail band of the pre-shrink viewport is written."""
    observed = _run_shrink_sequence(
        BOTTOM, [{"clientHeight": 336}], pinned=False, unpinned=True,
    )
    step = observed["steps"][0]
    assert step["writes"] == [14289], observed
    assert step["scrollTop"] == 14289, step
    assert step["programmatic"] is True, step
    assert step["lastClientHeight"] == 336, step


@_node_tests
def test_reader_parked_above_the_tail_gets_no_keyboard_shrink_write():
    """400px above the tail is a reading position, not a fold artifact, so the
    shrink must leave scrollTop and the programmatic latch alone."""
    observed = _run_shrink_sequence(
        ABOVE_TAIL, [{"clientHeight": 336}], pinned=False, unpinned=True,
    )
    step = observed["steps"][0]
    assert step["writes"] == [], observed
    assert step["scrollTop"] == 13527, step
    assert step["programmatic"] is False, step
    assert step["lastClientHeight"] is None, step


@_node_tests
def test_finger_down_on_the_pane_defers_the_keyboard_shrink_write():
    """A shrink while a finger is still on the scroller belongs to the reader,
    so the live touch state suppresses the restore."""
    observed = _run_shrink_sequence(
        BOTTOM, [{"clientHeight": 336}], touch_active=True,
    )
    step = observed["steps"][0]
    assert step["writes"] == [], observed
    assert step["scrollTop"] == 13927, step
    assert step["programmatic"] is False, step
    assert step["lastClientHeight"] is None, step


@_node_tests
def test_released_fling_with_a_warm_touch_timestamp_still_writes():
    """A fling that has already lifted its finger leaves the 1200ms touch
    recency window warm; only a live finger defers, so the restore runs."""
    observed = _run_shrink_sequence(
        BOTTOM, [{"clientHeight": 336}], touch_active=False,
        intents={"touch": True},
    )
    step = observed["steps"][0]
    assert step["writes"] == [14289], observed
    assert step["scrollTop"] == 14289, step
    assert step["programmatic"] is True, step
    assert step["deferClearCalls"] == 1, step


@_node_tests
@pytest.mark.parametrize("intent", ["wheel", "key"],
                         ids=lambda v: v)
def test_other_live_scroll_intent_suppresses_the_keyboard_shrink_write(intent):
    """Wheel and key recency are reader input, so they defer the restore."""
    observed = _run_shrink_sequence(
        BOTTOM, [{"clientHeight": 336}], intents={intent: True},
    )
    step = observed["steps"][0]
    assert step["writes"] == [], observed
    assert step["scrollTop"] == 13927, step
    assert step["programmatic"] is False, step


@_node_tests
def test_composer_tap_non_message_intent_does_not_suppress_the_keyboard_shrink_write():
    """Raising the soft keyboard taps the composer, which stamps the
    non-message scroll recency window. A composer tap is not a reader
    scrolling the transcript, so the shrink still writes the delta."""
    observed = _run_shrink_sequence(
        BOTTOM, [{"clientHeight": 336}], intents={"nonMessage": True},
    )
    step = observed["steps"][0]
    assert step["writes"] == [14289], observed
    assert step["scrollTop"] == 14289, step
    assert step["programmatic"] is True, step
    assert step["deferClearCalls"] == 1, step


@_node_tests
def test_finger_down_still_defers_even_with_a_composer_tap_non_message_intent():
    """The live-finger term must survive dropping the non-message term: a
    finger still on the pane defers the restore however the keyboard was
    raised."""
    observed = _run_shrink_sequence(
        BOTTOM, [{"clientHeight": 336}], touch_active=True,
        intents={"nonMessage": True},
    )
    step = observed["steps"][0]
    assert step["writes"] == [], observed
    assert step["scrollTop"] == 13927, step
    assert step["programmatic"] is False, step


@_node_tests
def test_shrink_grow_shrink_cycle_still_restores_the_delta():
    """The grow edge leaves the observer baseline advancing, so the second
    shrink measures the full delta again and restores 362px."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"clientHeight": 336},
        # Keyboard dismissed after the stream grew while it was open: the
        # reader is back at the bottom of a taller transcript.
        {"clientHeight": 698, "scrollHeight": 15000, "scrollTop": 14302},
        {"clientHeight": 336},
    ])
    assert observed["attached"] is True, observed
    assert [s["writes"] for s in observed["steps"]] == [[14289], [], [14664]], observed
    assert observed["steps"][2]["scrollTop"] == 14664, observed
    assert observed["steps"][2]["deferClearCalls"] == 2, observed


@_node_tests
def test_fling_after_a_shrink_grow_cycle_leaves_the_observer_attached():
    """The device sequence: open the keyboard, dismiss it, fling the transcript
    (scroll events, and focus leaving the composer with no focus back), then
    open the keyboard again. The second shrink must still write the delta, so
    the observer's lifetime cannot depend on a focus event re-creating it."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"focusComposer": True},
        {"clientHeight": 336},
        {"clientHeight": 698, "scrollHeight": 15000, "scrollTop": 14302},
        {"fling": True},
        {"clientHeight": 336},
    ])
    assert "focusin" not in observed["docListenerTypes"], observed
    assert "focusout" not in observed["docListenerTypes"], observed
    assert observed["attached"] is True, observed
    assert observed["steps"][3]["scrollEvents"] == 1, observed
    assert [s.get("writes") for s in observed["steps"]] == [[], [14289], [], [], [14664]], observed
    assert observed["steps"][4]["scrollTop"] == 14664, observed
    assert observed["steps"][4]["programmatic"] is True, observed


@_node_tests
def test_replaced_messages_pane_is_re_observed_and_still_repins():
    """A re-render swaps the scroller node under the observer. The callback
    re-observes the live pane, so the shrink after the swap writes the new
    node rather than the detached one."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"clientHeight": 336},
        {"clientHeight": 698, "scrollHeight": 15000, "scrollTop": 14302},
        {"replaceMessages": {"scrollHeight": 15000, "clientHeight": 698, "scrollTop": 14302}},
        {"clientHeight": 336},
    ])
    assert observed["attached"] is True, observed
    assert observed["observedElement"] == "pane1", observed
    assert observed["steps"][0]["element"] == "paneA", observed
    assert observed["steps"][3]["element"] == "pane1", observed
    assert [s.get("writes") for s in observed["steps"]] == [[14289], [], [], [14664]], observed
    assert observed["steps"][3]["scrollTop"] == 14664, observed


@_node_tests
def test_missed_grow_observation_is_recovered_by_the_window_resize():
    """The Chrome Android case: the keyboard closed, the window resize fired,
    but the ResizeObserver never delivered the grow, so the baseline stayed at
    the shrunken 272. The next open measured after 272 against before 272,
    took the grow edge and wrote nothing, leaving a bottom reader stranded.
    The resize listener raises the baseline and never lowers it, so the second
    shrink still restores the 310px delta."""
    observed = _run_shrink_sequence(
        {"scrollHeight": 14625, "clientHeight": 582, "scrollTop": 14043}, [
            {"clientHeight": 272},
            {"clientHeight": 582, "scrollTop": 14043, "winResize": True},
            {"clientHeight": 272},
        ])
    assert observed["attached"] is True, observed
    assert observed["resizeListenerCount"] == 1, observed
    assert observed["steps"][0]["writes"] == [14353], observed
    assert observed["steps"][0]["why"] == "write", observed
    assert observed["steps"][1]["writes"] == [], observed
    assert observed["steps"][1]["lastHeight"] == 582, observed
    assert observed["steps"][2]["writes"] == [14353], observed
    assert observed["steps"][2]["scrollTop"] == 14353, observed
    assert observed["steps"][2]["why"] == "write", observed


@_node_tests
def test_disabled_auto_follow_suppresses_the_keyboard_shrink_write():
    """window._autoScrollFollow is the reader's own switch for following the
    transcript, so a shrink with follow turned off must not scroll them, and
    must not claim a write as programmatic."""
    observed = _run_shrink_sequence(BOTTOM, [{"clientHeight": 336}],
                                    auto_follow=False)
    step = observed["steps"][0]
    assert step["writes"] == [], observed
    assert step["scrollTop"] == 13927, step
    assert step["programmatic"] is False, step
    assert step["deferClearCalls"] == 0, step
    assert step["why"] == "gate", observed
    assert step["lastHeight"] == 336, step

