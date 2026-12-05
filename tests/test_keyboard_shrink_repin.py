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


# Include the observer's mount call and document wiring, not the scroll listener.
_PANE_IIFE = ("(function(){\n  const el=document.getElementById('messages');\n"
              "  if(!el) return;\n  el.addEventListener('pointerdown',(e)=>{")


def _extract_keyboard_shrink_source() -> str:
    """Extract the shipped observer state, event wiring and initial mount."""
    start = UI_JS.index("let _keyboardShrinkRepinObserver=null;")
    end = UI_JS.index(_PANE_IIFE, start)
    source = UI_JS[start:end]
    for name in ("_keyboardShrinkRepinObserver", "_attachKeyboardShrinkRepinObserver"):
        assert name in source, f"Missing actual identifier {name}"
    return source


def _run_shrink_sequence(initial, steps, *, pinned=True, unpinned=False,
                         touch_active=False, intents=None,
                         auto_follow=True, jump_owner=False):
    """Drive the shipped ResizeObserver callback over clientHeight transitions.

    initial: {scrollHeight, clientHeight, scrollTop} at attach time.
    steps: list of {clientHeight, scrollTop?, scrollHeight?, fling?,
      focusComposer?, replaceMessages?, restoreInitialPane?, winResize?}; pane
      swaps and scrollTop/scrollHeight changes occur outside the callback, modelling the browser
      clamp, stream growth and a re-render rather than an observer write.
    Returns one record per step: the live element's scrollTop writes plus the
    latch and re-stamped baselines the observer left behind.

    jump_owner: hold the pane through an in-flight jump-to-question scroll.
    """
    payload = json.dumps({
        "initial": initial, "steps": steps,
        "pinned": pinned, "unpinned": unpinned,
        "touchActive": touch_active, "intents": intents or {},
        "autoFollow": auto_follow, "jumpOwner": jump_owner,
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
const initialPane = makeEl(payload.initial, 'paneA');
let current = initialPane;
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
// The jump owner and the helper the shipped callback calls, mirroring static/ui.js.
let _messageJumpScrollOwner = payload.jumpOwner ? { kind: 'outline', targetId: 'q3' } : null;
const _messageJumpScrollOwnsViewport = () => !!_messageJumpScrollOwner;
// Production keyboard-shrink block, injected verbatim from static/ui.js.
%s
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
  if (s.restoreInitialPane) current = initialPane;
  if (s.winResize) {
    // The keyboard closed and the grow observation never arrived, so only the
    // window resize runs: the baseline has to recover from it.
    if (typeof s.clientHeight === 'number') current.clientHeight = s.clientHeight;
    (winHandlers['resize'] || []).forEach((f) => f());
    steps.push({ element: current.id, clientHeight: current.clientHeight,
      writes: [], scrollEvents: current.scrollEvents,
      lastHeight: _keyboardShrinkRepinObserver
        ? _keyboardShrinkRepinObserver._lastHeight : null,
      lastScrollHeight: _keyboardShrinkRepinObserver
        ? _keyboardShrinkRepinObserver._lastScrollHeight : null });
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
    lastScrollHeight: _keyboardShrinkRepinObserver._lastScrollHeight,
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
    re-observes the live pane, so a shrink of the swapped-in node writes that
    node rather than the detached one."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"clientHeight": 336},
        {"clientHeight": 698, "scrollHeight": 15000, "scrollTop": 14302},
        {"replaceMessages": {"scrollHeight": 15000, "clientHeight": 698, "scrollTop": 14302}},
        # The first shrink discovers the replacement and samples its geometry.
        # Two callbacks follow: the grow, then the shrink that writes.
        {"clientHeight": 336},
        {"clientHeight": 698},
        {"clientHeight": 336},
    ])
    assert observed["attached"] is True, observed
    assert observed["observedElement"] == "pane1", observed
    assert observed["steps"][0]["element"] == "paneA", observed
    assert observed["steps"][3]["element"] == "pane1", observed
    assert [s.get("writes") for s in observed["steps"]] == [[14289], [], [], [], [], [14664]], observed
    assert observed["steps"][5]["scrollTop"] == 14664, observed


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


# ── The two Codex P2 findings: mixed geometry, and the jump-to-question owner ──

@_node_tests
def test_codex_mixed_geometry_shrink_writes_nothing():
    """Codex's worked example verbatim: (2000, 600, 1000) resized to
    (1500, 200, 1000). The reader sits 400px above the bottom of the pre-shrink
    viewport and the content height fell with the box, so the tail check has to
    be evaluated against the sampled pair. Read against the post-reflow
    scrollHeight it becomes 1500 - 1000 - 600 = -100, clears the 80px band and
    drags a scrolled-away reader down to the new bottom."""
    observed = _run_shrink_sequence(
        {"scrollHeight": 2000, "clientHeight": 600, "scrollTop": 1000},
        [{"clientHeight": 200, "scrollHeight": 1500}],
    )
    step = observed["steps"][0]
    assert step["writes"] == [], observed
    assert step["scrollTop"] == 1000, step
    assert step["programmatic"] is False, step
    assert step["deferClearCalls"] == 0, step
    assert step["why"] == "gate", observed
    assert step["lastHeight"] == 200, step
    assert step["lastScrollHeight"] == 1500, step


@_node_tests
def test_jump_to_question_owner_holds_the_pane_through_a_shrink():
    """An outline jump owns the scroller mid-smooth-scroll, so a write here
    interrupts it and the landing check then mistakes the resulting position for
    a bottom arrival and restores follow. The fixture is the measured at-tail
    viewport-only shrink, so the content heights match and only the owner yield
    can keep the observer from writing."""
    observed = _run_shrink_sequence(BOTTOM, [{"clientHeight": 336}],
                                    jump_owner=True)
    step = observed["steps"][0]
    assert step["writes"] == [], observed
    assert step["scrollTop"] == 13927, step
    assert step["programmatic"] is False, step
    assert step["programmaticSetAt"] == 0, step
    assert step["deferClearCalls"] == 0, step
    assert step["why"] == "gate", observed
    assert step["lastHeight"] == 336, step
    assert step["lastScrollHeight"] == 14625, step


@_node_tests
def test_content_growth_between_box_observations_is_decided_by_the_tail_test():
    """A ResizeObserver fires on a box change only, so transcript growth while
    the keyboard is open never refreshes the sampled content height. Growth is
    not by itself a reason to suppress the re-pin, because a reader may have
    followed the tail down, so the directional bail lets it through and the
    live tail test decides. This reader was left 15625 - 13927 - 698 = 1000px
    above the tail of the grown transcript, so the tail test still refuses the
    write."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"scrollHeight": 15625},
        {"clientHeight": 336},
    ])
    step = observed["steps"][1]
    assert step["writes"] == [], observed
    assert step["scrollTop"] == 13927, step
    assert step["programmatic"] is False, step
    assert step["deferClearCalls"] == 0, step
    assert step["why"] == "gate", observed
    assert step["lastScrollHeight"] == 15625, step


@_node_tests
def test_replacement_with_large_content_loss_skips_first_write_then_repins():
    """The replacement has 2625px less content, well past the 80px loss gate.
    Its first shrink writes nothing; after a grow, the next shrink restores
    the bottom reader on that pane."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"replaceMessages": {"scrollHeight": 12000, "clientHeight": 698,
                             "scrollTop": 11302}},
        {"clientHeight": 336},
        {"clientHeight": 698},
        {"clientHeight": 336},
    ])
    assert observed["attached"] is True, observed
    assert observed["observedElement"] == "pane1", observed
    bail = observed["steps"][1]
    assert bail["element"] == "pane1", bail
    assert bail["writes"] == [], observed
    assert bail["scrollTop"] == 11302, bail
    assert bail["programmatic"] is False, bail
    assert bail["deferClearCalls"] == 0, bail
    assert bail["why"] == "gate", observed
    assert bail["lastHeight"] == 336, bail
    assert bail["lastScrollHeight"] == 12000, bail
    final = observed["steps"][3]
    assert final["writes"] == [11664], observed
    assert final["scrollTop"] == 11664, final
    assert final["programmatic"] is True, final
    assert final["deferClearCalls"] == 1, final


@_node_tests
def test_first_shrink_of_a_replaced_pane_rebaselines_instead_of_using_the_old_pair():
    """The replacement viewport is 98px shorter and its content only 25px
    shorter, within the 80px loss band. Using the detached node's height
    would request a 362px delta, clamped to a 304px move from 13960 to 14264.
    Re-baselining instead leaves the reader at 13960. After a grow, the next
    shrink restores this pane's own 264px loss, still 40px above bottom."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"replaceMessages": {"scrollHeight": 14600, "clientHeight": 600,
                             "scrollTop": 13960}},
        {"clientHeight": 336},
        {"clientHeight": 600},
        {"clientHeight": 336},
    ])
    assert observed["attached"] is True, observed
    assert observed["observedElement"] == "pane1", observed
    rebaseline = observed["steps"][1]
    assert rebaseline["element"] == "pane1", rebaseline
    assert rebaseline["writes"] == [], observed
    assert rebaseline["scrollTop"] == 13960, rebaseline
    assert rebaseline["programmatic"] is False, rebaseline
    assert rebaseline["deferClearCalls"] == 0, rebaseline
    assert rebaseline["why"] == "gate", observed
    # Both halves now describe the node the observer follows, sampled here.
    assert rebaseline["lastHeight"] == 336, rebaseline
    assert rebaseline["lastScrollHeight"] == 14600, rebaseline
    final = observed["steps"][3]
    assert final["element"] == "pane1", final
    assert final["writes"] == [14224], observed
    assert final["scrollTop"] == 14224, final
    assert final["programmatic"] is True, final
    assert final["deferClearCalls"] == 1, final
    assert final["why"] == "write", observed
    assert final["lastHeight"] == 336, final
    assert final["lastScrollHeight"] == 14600, final


@_node_tests
def test_window_resize_refreshes_both_halves_of_the_pair():
    """The grow observation never arrived and the stream reached 15000 while the
    box was still at 272, so the pair is left describing the shrunken layout.
    The resize listener raises the client height and the content height
    together, which is what keeps the pair one snapshot: the next shrink
    measures its 310px loss and the tail distance against the recovered 582
    viewport and lands this reader at 14663. The net-loss bail only refuses a
    content loss, so a stale 14625 sample would not by itself have kept that
    write from happening."""
    observed = _run_shrink_sequence(
        {"scrollHeight": 14625, "clientHeight": 582, "scrollTop": 14043}, [
            {"clientHeight": 272},
            {"scrollHeight": 15000},
            {"clientHeight": 582, "winResize": True},
            {"clientHeight": 272},
        ])
    assert observed["resizeListenerCount"] == 1, observed
    assert observed["steps"][0]["writes"] == [14353], observed
    resize = observed["steps"][2]
    assert resize["writes"] == [], observed
    assert resize["lastHeight"] == 582, resize
    assert resize["lastScrollHeight"] == 15000, resize
    final = observed["steps"][3]
    assert final["writes"] == [14663], observed
    assert final["scrollTop"] == 14663, final
    assert final["programmatic"] is True, final
    assert final["deferClearCalls"] == 2, final
    assert final["why"] == "write", observed


@_node_tests
def test_window_resize_ignores_temporary_replacement_before_observed_pane_returns():
    """A taller pane appears only for the window resize. Its geometry must
    not suppress the original pane's tail restore when that same node returns."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"replaceMessages": {"scrollHeight": 16000, "clientHeight": 800,
                             "scrollTop": 15200}, "winResize": True},
        {"restoreInitialPane": True, "clientHeight": 336},
    ])
    resize, shrink = observed["steps"]
    assert resize["element"] == "pane1", resize
    assert shrink["element"] == observed["observedElement"] == "paneA", observed
    assert shrink["writes"] == [14289], shrink
    assert resize["lastHeight"] == BOTTOM["clientHeight"], resize
    assert resize["lastScrollHeight"] == BOTTOM["scrollHeight"], resize


@_node_tests
def test_streaming_reader_at_the_tail_is_repinned_across_content_growth():
    """The case an equality bail suppressed: a response streams in, the
    transcript grows 14625 to 15625 while the box stays at 698, and the reader
    follows the tail down to 14927. The keyboard then opens and the box loses
    the measured 362px. The sampled content height is stale by that growth, so
    the tail test decides: this reader is 15625 - 14927 - 698 = 0 from the
    tail, and the write lands on the true bottom, min(15625 - 336, 14927 + 362)
    = 15289."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"scrollHeight": 15625, "scrollTop": 14927},
        {"clientHeight": 336},
    ])
    step = observed["steps"][1]
    assert step["writes"] == [15289], observed
    assert step["scrollTop"] == 15289, step
    assert step["programmatic"] is True, step
    assert step["deferClearCalls"] == 1, step
    assert step["why"] == "write", observed
    assert step["lastScrollTop"] == 15289, step
    assert step["lastClientHeight"] == 336, step
    assert step["lastHeight"] == 336, step
    assert step["lastScrollHeight"] == 15625, step


@_node_tests
def test_mixed_reflow_content_shrink_still_bails_the_keyboard_shrink_write():
    """The mixed reflow the bail exists for: content height falls 2000 to 1500
    while the box shrinks 600 to 200, Codex's worked geometry. The reader sits
    400px above the pre-shrink tail, but measured against the post-reflow
    content height the tail distance is 1500 - 1000 - 600 = -100, inside the
    80px band, so only the directional bail keeps the observer from dragging a
    scrolled-away reader down to the new bottom."""
    observed = _run_shrink_sequence(
        {"scrollHeight": 2000, "clientHeight": 600, "scrollTop": 1000},
        [{"clientHeight": 200, "scrollHeight": 1500}],
    )
    step = observed["steps"][0]
    assert step["writes"] == [], observed
    assert step["scrollTop"] == 1000, step
    assert step["programmatic"] is False, step
    assert step["deferClearCalls"] == 0, step
    assert step["why"] == "gate", observed
    assert step["lastHeight"] == 200, step
    assert step["lastScrollHeight"] == 1500, step


@_node_tests
def test_consecutive_shrinks_without_a_reader_scroll_both_write():
    """Two box losses with no reader scroll between them, the keyboard opening
    and then a tray collapsing. The callback refreshes both halves of the pair
    ahead of its gates, so the second shrink measures against the first
    observation instead of a stale content height and restores each delta in
    turn: 13927 to 14289 (14625 - 336), then 14289 to 14425 (14625 - 200)."""
    observed = _run_shrink_sequence(BOTTOM, [
        {"clientHeight": 336},
        {"clientHeight": 200},
    ])
    assert [s["writes"] for s in observed["steps"]] == [[14289], [14425]], observed
    assert observed["steps"][0]["why"] == "write", observed
    assert observed["steps"][1]["why"] == "write", observed
    assert observed["steps"][1]["scrollTop"] == 14425, observed["steps"][1]
    assert observed["steps"][1]["programmatic"] is True, observed["steps"][1]
    assert observed["steps"][1]["deferClearCalls"] == 2, observed["steps"][1]
    assert observed["steps"][1]["lastScrollHeight"] == 14625, observed["steps"][1]


@_node_tests
def test_net_content_loss_bails_at_81px_and_writes_at_80px():
    """The tolerance on the net content loss bail, pinned from both sides.

    A bottom reader (scrollTop clamped to scrollHeight - clientHeight by the
    browser as the transcript collapses) loses content between the sampled
    observation and the box observation. 81px of net loss is more than the
    true-bottom band, so the loss cannot be attributed to the viewport and the
    observer writes nothing. 80px is inside the band, so the same reader is
    re-pinned. Both halves sit in one case because deleting the bail kills the
    first and widening it to any loss kills the second.
    """
    # 14625 - 81, reader clamped to the new bottom: 14544 - 698 = 13846.
    lost_81 = _run_shrink_sequence(BOTTOM, [
        {"clientHeight": 336, "scrollHeight": 14544, "scrollTop": 13846},
    ])
    bail = lost_81["steps"][0]
    assert bail["writes"] == [], lost_81
    assert bail["scrollTop"] == 13846, bail
    assert bail["programmatic"] is False, bail
    assert bail["deferClearCalls"] == 0, bail
    assert bail["why"] == "gate", lost_81
    # The pair is re-stamped ahead of the gates, so the bail leaves the sample
    # describing the pane it refused to scroll.
    assert bail["lastHeight"] == 336, bail
    assert bail["lastScrollHeight"] == 14544, bail

    # 14625 - 80, reader clamped to the new bottom: 14545 - 698 = 13847.
    lost_80 = _run_shrink_sequence(BOTTOM, [
        {"clientHeight": 336, "scrollHeight": 14545, "scrollTop": 13847},
    ])
    pinned = lost_80["steps"][0]
    assert pinned["writes"] == [14209], lost_80
    assert pinned["scrollTop"] == 14209, pinned
    assert pinned["programmatic"] is True, pinned
    assert pinned["deferClearCalls"] == 1, pinned
    assert pinned["why"] == "write", lost_80
    assert pinned["lastScrollHeight"] == 14545, pinned


@_node_tests
def test_transcript_churn_netting_to_zero_between_observations_is_repinned():
    """The bail measures net loss between two observations, not the churn in
    between. A streamed answer grows the transcript 14625 to 15625 and the
    reader follows it down, then a reflow collapses it back to 14625 and the
    browser clamps the reader to 13927. Neither change touches the box, so no
    observation samples them: the shrink still compares against the pair it last
    sampled and restores the 362px delta."""
    observed = _run_shrink_sequence(BOTTOM, [
        # A box observation with no box change: the pair is re-stamped here and
        # the grow edge returns, so the sample the shrink compares against is
        # this observation's, not the attach seed.
        {"clientHeight": 698},
        {"scrollHeight": 15625, "scrollTop": 14927},
        {"scrollHeight": 14625, "scrollTop": 13927},
        {"clientHeight": 336},
    ])
    assert observed["steps"][0]["writes"] == [], observed
    step = observed["steps"][3]
    assert step["writes"] == [14289], observed
    assert step["scrollTop"] == 14289, step
    assert step["programmatic"] is True, step
    assert step["deferClearCalls"] == 1, step
    assert step["why"] == "write", observed
    assert step["lastHeight"] == 336, step
    assert step["lastScrollHeight"] == 14625, step


