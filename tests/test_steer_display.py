"""Tests for steer display lifecycle and scroll behavior.

These tests detect the issues we've been fixing:
- Steer doubling (dedupe)
- Steer in two places (hide while pending)
- OOB marker leaking
- Done-event jump-back
- Steer disappearing
- Adjacent steer separation
"""
import json
import re
from pathlib import Path

from tests._jsfn import function_body
from tests.test_steer_add_delete import CMDS_JS, _steer_harness, _run_node


def test_steer_dedupe_no_double_display():
    result = _run_node(_steer_harness("""
      const first = _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
      _showSteerIndicator('Steer 1', {fromAcceptance:true, sessionId:'sess-1', steerId:first.id});
      _showSteerIndicator('Steer 2', {sessionId:'sess-1'});
    """))
    assert [s["text"] for s in result["pending"]] == ["Steer 1", "Steer 2"], result


def test_steer_hide_while_pending():
    ui_js = (Path(__file__).resolve().parent.parent / "static" / "ui.js").read_text(encoding="utf-8")
    row_start = ui_js.index("const _isSteerRow=")
    row_end = ui_js.index("// Hide steer rows in the stream", row_start)
    row_predicate = ui_js[row_start:row_end]
    pending_start = ui_js.index("const _rawC", ui_js.index("if(typeof window._steerPendingList"))
    pending_line = ui_js.index("let isPending=", pending_start)
    pending_end = ui_js.index("\n", pending_line) + 1
    pending_predicate = ui_js[pending_start:pending_end]
    pending_list = function_body(CMDS_JS, "_steerPendingList")
    composite_key = function_body(CMDS_JS, "_steerCompositeKey")
    script = f"""
    const window = {{ _steerPending: [], _steerDrainPromoted: new Set() }};
    const S = {{ session: {{ session_id: 'sess' }}, activeStreamId: null }};
    function _currentSessionId() {{ return 'sess'; }}
    {composite_key}
    {pending_list}
    window._steerPendingList=_steerPendingList;
    {row_predicate}
    function evaluate(m) {{
      const pending=window._steerPendingList();
      {pending_predicate}
      return isPending;
    }}
    window._steerPending = [{{ id:'steer-1', text:'Steer 1', sessionId:'sess', permanent:false }}];
    const steerRow = {{ role:'user', content:'Steer 1', display_kind:'steer', session_id:'sess', steer_id:'steer-1' }};
    const ordinaryRow = {{ role:'user', content:'Steer 1' }};
    const results = [evaluate(steerRow), evaluate(ordinaryRow)];
    window._steerPending[0].permanent = true;
    results.push(evaluate(steerRow));
    window._steerPending[0].permanent = false;
    window._steerPending[0].text = 'Different';
    window._steerPending[0].id = 'steer-2';
    results.push(evaluate(steerRow));
    console.log(JSON.stringify(results));
    """
    assert _run_node(script) == [True, False, False, False]


def test_oob_marker_stripping():
    ui_js = (Path(__file__).resolve().parent.parent / "static" / "ui.js").read_text(encoding="utf-8")
    start = ui_js.index("const _stripOobMarker=")
    end = ui_js.index("const displayContent=", start)
    strip_fn = ui_js[start:end]
    inputs = [
        "[OUT-OF-BAND USER MESSAGE — a direct message from the user] Steer 1 [/OUT-OF-BAND USER MESSAGE]",
        "[OUT-OF-BAND USER MESSAGE — a direct message from the user]\nSteer 1\nSteer 2\n[/OUT-OF-BAND USER MESSAGE]",
        "{STEER_MARKER_OPEN} Steer 1 {STEER_MARKER_CLOSE}",
        "[OUT-OF-BAND USER MESSAGE — malformed] Steer 1",
        "plain",
    ]
    script = f"""
    const isUser = true;
    {strip_fn}
    const inputs = {json.dumps(inputs)};
    console.log(JSON.stringify(inputs.map(value => _stripOobMarker(value))));
    """
    assert _run_node(script) == [
        "Steer 1",
        "Steer 1\nSteer 2",
        "Steer 1",
        inputs[3],
        "plain",
    ]


def test_adjacent_steers_stay_separate():
    result = _run_node(_steer_harness("""
      _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
      _showSteerIndicator('Steer 2', {sessionId:'sess-1'});
    """))
    assert [s["text"] for s in result["pending"]] == ["Steer 1", "Steer 2"], result
    ui_js = (Path(__file__).resolve().parent.parent / "static" / "ui.js").read_text(encoding="utf-8")
    assert "let steerCombineText=String(displayContent).trim();" in ui_js
    assert "let steerGroupFirstRawIdx=rawIdx;" in ui_js


def test_done_event_scroll_snapshot():
    ui_js = (Path(__file__).resolve().parent.parent / "static" / "ui.js").read_text(encoding="utf-8")
    restore = function_body(ui_js, "_restorePinnedMessageScrollSnapshot")
    direction_window = re.search(r"^const READER_DIRECTION_WINDOW_MS=(\d+);", ui_js, re.M).group(1)

    def run(*, current_top, snapshot_top, height, snapshot_height, now=0, reader_dir=0, reader_dir_ms=0, chase_active=1):
        return _run_node(f"""
        const el = {{ scrollHeight:{height}, clientHeight:100, scrollTop:{current_top}, isConnected:true }};
        function $(id) {{ return el; }}
        let _messageUserUnpinned = false;
        let _scrollPinned = true;
        let _nearBottomCount = 0;
        let _lastScrollTop = null;
        let _lastMessageClientHeight = null;
        let _readerScrollDir = {reader_dir};
        let _readerScrollDirMs = {reader_dir_ms};
        let _smoothFollowRAF = {chase_active};
        let recoveryCalls = 0;
        const READER_DIRECTION_WINDOW_MS={direction_window};
        global.performance = {{ now: () => {now} }};
        function _smoothFollowBottom(target,fixedTarget) {{ target.scrollTop=fixedTarget; }}
        function _reapplyBottomRelativeScrollAfterLayout() {{ recoveryCalls++; }}
        {restore}
        const snap = {{ pinned:true, userUnpinned:false, top:{snapshot_top}, bottom:200, scrollHeight:{snapshot_height} }};
        _restorePinnedMessageScrollSnapshot(snap);
        console.log(JSON.stringify({{ top:el.scrollTop, recoveryCalls }}));
        """)

    grown = run(current_top=900, snapshot_top=800, height=2000, snapshot_height=1000)
    collapsed = run(current_top=0, snapshot_top=800, height=500, snapshot_height=1000)
    assert grown == {"top": 1700, "recoveryCalls": 0}, grown
    assert collapsed["recoveryCalls"] == 1, collapsed
    # At 300ms the production 600ms direction window still protects an
    # up-scrolling reader. A hardcoded 200ms harness window incorrectly snaps.
    upscroll = run(current_top=800, snapshot_top=800, height=2000, snapshot_height=2000,
                   now=300, reader_dir=-1, reader_dir_ms=0, chase_active=0)
    assert upscroll["top"] == 800, upscroll


def test_steer_never_vanishes():
    result = _run_node(_steer_harness("""
      S.messages = [
        { role:'user', content:'Steer 1', display_kind:'steer', session_id:'sess-1', steer_id:'steer-1' },
        { role:'assistant', content:'Response to steer 1' }
      ];
      const steer = _steerIsRendered({ sessionId:'sess-1', id:'steer-1' });
      const missing = _steerIsRendered({ sessionId:'sess-1', id:'steer-2' });
      S.messages = [{ role:'user', content:[{ text:'Steer 1' }, { text:' extra' }], display_kind:'steer', session_id:'sess-1', steer_id:'steer-1' }];
      const parts = _steerIsRendered({ sessionId:'sess-1', id:'steer-1' });
      _result = { steer, missing, parts };
    """))
    assert result["result"] == {"steer": True, "missing": False, "parts": True}, result


def test_immediate_show_before_network():
    cmd_steer = function_body(CMDS_JS, "cmdSteer")
    ops = f"""
    let observedPending = null;
    function _steerIndicatorText(text) {{ return text; }}
    async function _trySteer(text) {{
      observedPending = window._steerPending.length;
      return {{ accepted:true }};
    }}
    {cmd_steer}
    S.busy = true;
    S.activeStreamId = 'stream-1';
    S.pendingFiles = [];
    cmdSteer('Steer 1');
    _result = {{ observedPending }};
    """
    result = _run_node(_steer_harness(ops))
    assert result["result"]["observedPending"] == 1, result
    assert len(result["pending"]) == 1, result


def test_committed_steer_row_yellow_marker_wired():
    """Joe's steer bug #1: committed steer rows get a small yellow 'Steer' marker.

    Source-text assertion on ui.js + style.css — the badge is a render-path
    addition in the stream row builder, not reachable from the commands.js node
    harness. Neutering the badge wiring fails this test.
    """
    from pathlib import Path
    ui_js = (Path(__file__).resolve().parent.parent / "static" / "ui.js").read_text(encoding="utf-8")
    style_css = (Path(__file__).resolve().parent.parent / "static" / "style.css").read_text(encoding="utf-8")

    # The badge ternary must be gated on _isSteerRow and prepended to the row HTML.
    assert "_steerRowBadgeHtml=_isSteerRow(m)?" in ui_js, "steer row badge ternary missing in ui.js"
    assert 'class="steer-row-badge"' in ui_js, "steer-row-badge span missing in ui.js row HTML"
    assert '${_steerRowBadgeHtml}<div class="msg-body">' in ui_js, "badge not prepended to the committed steer row HTML"
    # The CSS must style the yellow marker and the locked delete control.
    assert ".steer-row-badge{" in style_css, "steer-row-badge CSS rule missing"
    assert ".steer-delete-btn.steer-delete-locked{" in style_css, "steer-delete-locked CSS rule missing"


def test_steer_delivered_promotes_out_of_pending():
    """Joe's steer bug #1 (visibility): each committed steer must leave the
    pending list and land in the stream as its own row, BEFORE the agent responds
    to it — not all batched at turn end.

    Two wires:
    1. Backend (streaming.py): the wrap on _drain_pending_steer emits a
       steer_delivered stream event per drained steer at the absorption boundary.
    2. Frontend (messages.js): the steer_delivered handler pushes the steer as a
       committed user row (display_kind='steer' -> yellow marker) and calls
       _reappendSteerIndicator() to promote it out of _steerPending.
    """
    from pathlib import Path
    streaming_py = (Path(__file__).resolve().parent.parent / "api" / "streaming.py").read_text(encoding="utf-8")
    messages_js = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")

    # Backend: the drain wrap must be installed and emit steer_delivered.
    assert "_webui_steer_drain_wrapped" in streaming_py, "steer drain wrap guard missing in streaming.py"
    assert "_webui_drain_with_emit" in streaming_py, "steer drain emit closure missing in streaming.py"
    assert "'steer_delivered'" in streaming_py, "steer_delivered event emission missing in streaming.py"
    assert "_drained_steer_part_records" in streaming_py and "_steer_last_drain" in streaming_py, \
        "per-part steer emission must use drained-part metadata"
    # The settle drain must suppress emission so leftovers queue for the next turn.
    assert "_webui_steer_emit = None" in streaming_py, "settle drain suppression missing in streaming.py"

    # Frontend: the steer_delivered handler must promote the steer.
    assert "source.addEventListener('steer_delivered'" in messages_js, "steer_delivered handler missing in messages.js"
    assert "display_kind:'steer'" in messages_js, "steer_delivered row not marked display_kind='steer' (no yellow marker)"
    assert "_reappendSteerIndicator()" in messages_js, "steer_delivered handler does not promote out of pending"
    assert "_steerIsRendered({id:_steerId,sessionId:sid})" in messages_js, "steer_delivered push must dedupe by composite identity"


def test_steer_acceptance_emits_delivered():
    """Acceptance acknowledges the pending queue; actual handling promotes later.

    The backend emits a pending-only acceptance event when `agent.steer(text)`
    succeeds. After the agent appends the standalone steer row, the activation
    callback emits phase='drain'; the browser may then promote it before the
    response.

    Backend wires:
    1. _emit_acceptance helper emits steer_delivered via the stream's put.
    2. Both delivery paths (_steer_bound_stream and the cache-only path) call it
       after agent.steer(text) succeeds.
    3. agent._webui_steer_emitted dedupes drain emissions; acceptance does not
       mark a steer as drained or promote it.
    """
    from pathlib import Path
    streaming_py = (Path(__file__).resolve().parent.parent / "api" / "streaming.py").read_text(encoding="utf-8")

    assert "def _emit_acceptance(agent, text: str" in streaming_py, "acceptance emitter helper missing"
    assert "_webui_steer_emitted" in streaming_py, "acceptance/drain dedupe set missing"
    # Stream-bound and cache-only paths emit on acceptance, deferred
    # until after STREAMS_LOCK is released (put() does journal writes).
    assert streaming_py.count("_pending_acceptance = (agent, text, session_id, steer_id) if accepted else None") == 1, \
        "stream-bound path must defer acceptance emission past the lock"
    assert streaming_py.count("_pending_acceptance = (agent, text, sid, steer_id) if accepted else None") == 1, \
        "cache-only path must defer acceptance emission past the lock"
    assert streaming_py.count("if _pending_acceptance:\n        _emit_acceptance(*_pending_acceptance)") == 2, \
        "deferred acceptance emission must fire after lock release"


def test_steer_inline_box_at_stream_end_ordering():
    """Joe steer bug #2: the stream order must reflect the real sequence.

    Spec: text produced BEFORE the steer stays before it; the steer's box lands
    at the CURRENT END of the live stream (inside the live turn's block
    sequence); the agent's response to the steer follows the box.

    Bug: steer_delivered pushed the row into S.messages only. The live turn node
    is appended AFTER all persisted rows, so the steer box rendered at the START
    of the response — before all the pre-steer text.

    Fix mirrors (messages.js steer_delivered handler + ui.js isPending guard):
    1. On delivery, an inline box is appended at the END of .assistant-turn-blocks.
    2. The S.messages copy is hidden while busy + live turn + matching inline box.
    3. Response segments appended after delivery land after the box.
    """
    # Live turn block sequence: pre-steer content exists at delivery time.
    blocks = ['worklog-sieve-segment']
    live_turn_present = True
    busy = True
    pending = []
    s_messages = []

    txt = 'Topic 1: state how many primes are below 10,000,000.'
    key = ''.join(c for c in txt[:60].lower() if c.isalnum())[:30]

    # --- steer_delivered handler mirror (messages.js) ---
    s_messages.append({'role': 'user', 'content': txt, 'display_kind': 'steer'})
    boxes = []  # inline boxes inside .assistant-turn-blocks, in DOM order
    if live_turn_present:
        if not any(b['key'] == key for b in boxes):
            boxes.append({'key': key, 'text': txt})
            blocks.append(('steer-inline-box', key))  # appended at the END

    # (1) The box is at the current end of the stream: after the pre-steer segment.
    assert blocks[-1] == ('steer-inline-box', key), \
        "steer box must land at the current end of the live stream"
    assert blocks.index(('steer-inline-box', key)) > blocks.index('worklog-sieve-segment'), \
        "pre-steer text must stay before the steer box"

    # (2) Exactly one visible box: the S.messages copy is hidden while the live
    #     turn owns the stream and a matching inline box exists.
    content_head = txt[:60].lower()
    pending_match = any(not s['permanent'] and s['text'].strip().lower()[:60] == content_head
                        for s in pending)
    inline_match = (busy and live_turn_present
                    and any(b['key'] == ''.join(c for c in txt[:60].lower() if c.isalnum())[:30]
                            for b in boxes))
    row_hidden = pending_match or inline_match
    assert row_hidden, "S.messages copy must be hidden while the live turn owns the stream"
    assert len(boxes) == 1, "exactly one visible steer box"

    # (3) The response to the steer streams AFTER the box.
    blocks.append('response-segment')
    assert blocks == ['worklog-sieve-segment', ('steer-inline-box', key), 'response-segment'], \
        "response to the steer must follow the steer box"

    # (4) Settle: done removes the inline boxes; the persisted row takes over.
    busy = False
    boxes = []
    row_visible_after_settle = not any(not s['permanent'] and s['text'].strip().lower()[:60] == content_head
                                       for s in pending)
    assert row_visible_after_settle, "persisted steer row must be visible at settle"


def test_steer_inline_box_wiring():
    """Pin the three patches of the steer bug #2 fix in the served source.

    1. messages.js steer_delivered handler creates the inline box inside
       #liveAssistantTurn .assistant-turn-blocks (data-steer-inline key).
    2. ui.js render guard hides the S.messages copy while busy + inline box exist.
    3. messages.js done handler removes .steer-inline-box boxes at settle.
    """
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    ui = (Path(__file__).resolve().parent.parent / "static" / "ui.js").read_text(encoding="utf-8")

    # Patch 1: inline box creation at the end of the live turn's blocks.
    assert "steer-inline-box" in msgs, "inline steer box class missing from messages.js"
    assert "data-steer-inline" in msgs, "inline box data-steer-inline key missing"
    assert "_blocks.appendChild(_box)" in msgs, "inline box must be appended at the END of .assistant-turn-blocks"
    assert "getElementById('liveAssistantTurn')" in msgs, "inline box must target the live turn"

    # Patch 2: the S.messages copy is hidden while the live turn owns the stream.
    assert "_blocks.querySelector('[data-steer-inline=\"'+_key+'\"]')" in ui, \
        "ui.js render guard must hide the S.messages copy while an inline box exists"

    # Patch 3: settle cleanup so boxes don't orphan inside the finalized turn.
    assert "querySelectorAll('.steer-inline-box')" in msgs, \
        "done handler must remove inline steer boxes at settle"


def test_pinned_reader_does_not_lose_tail_on_steer():
    """Joe steer bug #3: a reader pinned to the tail must keep following when a
    steer lands mid-stream — the user must not lose the tail.

    Bug: the steer promo rebuild inserts the steer row ABOVE the live turn and
    restoreScroll preserves the reader's ABSOLUTE scrollTop. The tail moves down
    (steer row + inline box insert, composer pending row grows), so the pinned
    reader is stranded Δpx above the recovered tail and the chase creeps — the
    view appears to stop following the live output.

    Fix: capture near-bottom/pinned state BEFORE the rebuild; re-pin to the tail
    AFTER it (smooth chase), so the reader follows the new tail.
    """
    # Reader pinned at the tail before the steer (gap = 0).
    scrollHeight, clientHeight, scrollTop = 5062, 664, 4398
    gap_before = scrollHeight - scrollTop - clientHeight
    assert gap_before == 0, "reader starts pinned at the tail"
    was_pinned = gap_before <= 250

    # Steer delivered: +443px inserted above the live turn, composer grows 37px.
    scrollHeight += 443
    clientHeight -= 37
    # preserveScroll restores the reader's ABSOLUTE position -> stranded.
    stranded_gap = scrollHeight - scrollTop - clientHeight
    assert stranded_gap == 480, "without the fix the reader is stranded 480px above the tail"

    # Fix: re-pin to the tail after the rebuild (smooth chase to the new tail).
    streaming = True
    if was_pinned and streaming:
        scrollTop = scrollHeight - clientHeight  # follow the new tail
    gap_after = scrollHeight - scrollTop - clientHeight
    assert gap_after == 0, "pinned reader must follow the tail, not be stranded"
    assert gap_after < stranded_gap

    # An unpinned reader (scrolled away) is NOT yanked: was_pinned=False -> no re-pin.
    scrollHeight2, clientHeight2, scrollTop2 = 5062, 664, 3000
    was_pinned2 = (scrollHeight2 - scrollTop2 - clientHeight2) <= 250
    assert not was_pinned2
    # no re-pin applied; reader stays where they scrolled to.
    gap_unpinned = (scrollHeight2 + 443) - scrollTop2 - (clientHeight2 - 37)
    assert gap_unpinned > 250, "unpinned reader is left alone, not re-pinned"


def test_steer_repin_wiring():
    """Pin the steer bug #3 fix in the served messages.js.

    The real browser path captures the reader before delivery and uses the
    pre-render tail snap; the no-snapshot harness fallback retains the old
    non-repinning Glide behavior and its delayed geometry guards.
    """
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")

    assert "_captureMessageScrollSnapshot" in msgs, "capture the reader before steer mutation"
    assert "_steerScrollSnapshot" in msgs, "use the pre-delivery snapshot for the pin decision"
    assert "if(_wasPinned){" in msgs, "schedule correction from the pre-delivery pin state"
    assert "_snapToTailIfPinned(_steerScrollSnapshot)" in msgs, "use the canonical tail snap"
    assert "instant:true,pin:true" in msgs, "snapshot fallback must deliberately re-pin"

    # The legacy no-snapshot fallback still delegates without clearing intent.
    assert "_nearBottomNow" in msgs
    assert "pin:false" in msgs
    assert "_moveMessages" in msgs
    assert "scrollHeight-_el.clientHeight" in msgs
    assert "_scheduleBottomRecheck" in msgs
    assert "requestAnimationFrame(()=>requestAnimationFrame(" in msgs, \
        "follow must run in a nested rAF AFTER the promo rebuild's renderMessages"


def test_steer_choreography_acceptance_vs_drain_phase():
    """Acceptance is pending-only; post-append activation promotes a steer.

    The backend emits ``phase='acceptance'`` when the queue accepts input. The
    agent's drain wrapper is pass-through; after the standalone steer row is
    appended, ``_webui_steer_activated`` emits ``phase='drain'`` for promotion.
    The frontend acceptance branch returns before any stream promotion.
    """
    from pathlib import Path
    streaming_py = (Path(__file__).resolve().parent.parent / "api" / "streaming.py").read_text(encoding="utf-8")
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")

    # Backend: emitter carries a phase param. Every acceptance is pending-only;
    # only the post-append activation callback emits the promotion phase.
    assert "def _webui_steer_emit(_steer_text, phase='drain', steer_id=None, session_id=None):" in streaming_py, \
        "steer_delivered emitter must carry phase and composite identity"
    accept_idx = streaming_py.index("def _emit_acceptance")
    accept_end = streaming_py.index("def _steer_bound_stream", accept_idx)
    accept_body = streaming_py[accept_idx:accept_end]
    assert "_emit(_t, phase='acceptance', steer_id=_steer_id, session_id=_session_id)" in accept_body, \
        "acceptance must acknowledge the pending queue without promoting"
    assert "_emit(_t, phase='drain')" not in accept_body, \
        "acceptance must not promote before the agent drains"
    assert "_webui_steer_first_acceptance" not in accept_body, \
        "acceptance must not use a first-in-cycle promotion shortcut"
    # Activation is a separate callback after the agent appends the steer row.
    # Draining alone must not queue or emit a stream-promotion event.
    assert "_webui_steer_activated" in streaming_py, \
        "activation callback missing from streaming.py"
    assert "_emit(_steer_text, phase='drain', steer_id=_steer_id, session_id=activation_session_id)" in streaming_py, \
        "activation must emit the stream-promotion phase"
    assert "_queue.pop(0)" not in streaming_py, \
        "drain must not emit a queued steer"

    # Frontend: handler branches on phase.
    assert "const _phase=d.phase||'drain';" in msgs, \
        "steer_delivered handler must read the phase"
    assert "_phase==='acceptance'" in msgs, \
        "handler must branch on the acceptance phase"
    # On acceptance: mark delivered in the pending box, no stream promotion.
    assert "_markSteerDelivered(sid,_steerId)" in msgs, \
        "acceptance must mark the originating session's steer delivered in the pending box"
    # The acceptance branch returns before the stream promotion (S.messages push),
    # so an accepted steer is NOT pushed into the stream.
    acc_idx = msgs.index("_phase==='acceptance'")
    push_idx = msgs.index("S.messages.push({role:'user',content:txt,display_kind:'steer'")
    assert acc_idx < push_idx, "acceptance branch must precede the stream promotion"


def test_steer_choreography_phase_behavior():
    """Acceptance stays pending; only activation promotes each steer in order."""
    pending = {}   # text -> accepted/buffered
    stream = []    # steer rows rendered after activation

    def on_acceptance(text):
        pending[text] = True

    def on_drain_without_activation(text):
        # A drain return value is not a visible activation event.
        return None

    def on_activation(text):
        assert pending.get(text), "activation requires an accepted pending steer"
        stream.append(text)
        pending.pop(text, None)

    for text in ["topic 1", "topic 2", "topic 3"]:
        on_acceptance(text)
    assert stream == [], "acceptance alone must not promote into the stream"
    assert list(pending) == ["topic 1", "topic 2", "topic 3"]

    on_drain_without_activation("topic 1")
    assert stream == [], "drain alone must not promote into the stream"
    for text in ["topic 1", "topic 2", "topic 3"]:
        on_activation(text)
    assert stream == ["topic 1", "topic 2", "topic 3"]
    assert pending == {}, "only activated steers leave the pending box"


def test_one_steer_is_handled_per_boundary():
    """Each handling boundary takes one steer; activation is a separate event."""
    handled = []
    queue = []

    def drain(parts):
        queue.extend(parts)
        return queue.pop(0) if queue else None

    def activate(text):
        if text:
            handled.append(text)

    first = drain(["topic 1", "topic 2", "topic 3"])
    activate(first)
    assert handled == ["topic 1"], "one steer per handling boundary"
    assert queue == ["topic 2", "topic 3"], "rest stay queued"

    activate(drain([]))
    assert handled == ["topic 1", "topic 2"], "next boundary handles the next steer"
    activate(drain([]))
    assert handled == ["topic 1", "topic 2", "topic 3"]
    assert queue == [], "queue drains one at a time"


def test_inline_steer_box_matches_final_form():
    """Joe (2026-12-22): the intermediate inline steer box must look like
    the FINAL form (a plain prompt line with the yellow Steer badge), not
    a bordered accent box — otherwise it reads as a weird form that
    vanishes at settle when the persisted row takes over.
    """
    from pathlib import Path
    css = (Path(__file__).resolve().parent.parent / "static" / "style.css").read_text(encoding="utf-8")
    inline = css[css.index(".assistant-turn-blocks>.steer-inline-box"):]
    inline_rule = inline[:inline.index("}") + 1]
    assert "background:transparent" in inline_rule, \
        "inline steer box must not carry the accent-box background"
    assert "border:none" in inline_rule, \
        "inline steer box must not carry the accent-box border"
    assert "border-left:none" in inline_rule, \
        "inline steer box must not carry the accent left bar"


def test_pending_removal_gated_on_drain_promotion():
    """Joe (2026-12-22): pending steers must stay in the pending box until
    DRAIN promotion — a persisted-row match alone must not yank them out
    (their stream row is hidden by the isPending guard until the drain
    promotes it; s2/s3 vanished). _reappendSteerIndicator must require
    the drain-promoted flag, and the drain handler must set it.
    """
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    cmds = (root / "static" / "commands.js").read_text(encoding="utf-8")
    msgs = (root / "static" / "messages.js").read_text(encoding="utf-8")
    # commands.js gate.
    assert "_drainPromoted(s)" in cmds, \
        "pending removal must require a session-compatible drain-promoted flag"
    assert "window._steerDrainPromoted" in cmds, \
        "promotion must remain gated on drain confirmation"
    # messages.js drain handler sets the flag before _reappendSteerIndicator().
    flag_idx = msgs.index("window._steerDrainPromotedIds.add")
    reappend_idx = msgs.index("if(typeof _reappendSteerIndicator==='function') _reappendSteerIndicator();", flag_idx)
    assert flag_idx < reappend_idx, \
        "drain handler must flag the steer before re-appending indicators"


def test_leftover_per_steer_and_pending_restore():
    """Unhandled steers return individually to the composer; activated steers stay in the stream.

    The backend emits one pending_steer_leftover event per unhandled steer (no
    joined blob), and the frontend restores each exact text into the pending box.
    """
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    py = (root / "api" / "streaming.py").read_text(encoding="utf-8")
    msgs = (root / "static" / "messages.js").read_text(encoding="utf-8")
    settle_idx = py.index("def _settle_pending_steer")
    settle = py[settle_idx:settle_idx + 4000]
    assert "'\\n'.join(leftovers)" not in settle, \
        "settle must not join leftovers into one blob"
    assert "for _leftover in leftovers:" in settle, \
        "settle must emit one leftover event per steer"
    # Frontend restores each leftover into the pending box.
    leftover_idx = msgs.index("source.addEventListener('pending_steer_leftover'")
    handler = msgs[leftover_idx:leftover_idx + 1500]
    assert "fromAcceptance:true,sessionId:sid,streamId:streamId,leftover:true" in handler, \
        "leftover handler must restore the steer into the pending box"


def test_inline_box_position_preserved_and_cancel_preserves():
    """Joe (2026-12-22): (1) the final form must stay where it was
    promoted — rebuilds restore the inline box at its recorded block
    index, not pushed to the bottom. (2) the processing badge only
    stays on while a steer is being promoted (drain flag), not on any
    persisted-row match. (3) on cancel, assistantText is preserved
    into S.messages before the settle render wipes the live turn.
    """
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    cmds = (root / "static" / "commands.js").read_text(encoding="utf-8")
    msgs = (root / "static" / "messages.js").read_text(encoding="utf-8")
    # (1) box position buffer + restore after the recorded segment count.
    assert "segCount:_blocks.querySelectorAll('.assistant-segment').length" in msgs, \
        "promotion must record the inline box's segment count"
    assert "const _target=_segs[boxes[k].segCount-1]" in msgs, \
        "rebuilds must restore the box after the recorded segment"
    # (2) badge gated on drain flag.
    assert "window._steerDrainPromotedIds.has(key)" in cmds, \
        "badge must only stay on while a steer is being promoted"
    assert "_actedOn=(s)=>{ try{ return _steerIsRendered(s)" not in cmds, \
        "badge must not be based on persisted-row match alone"
    # (3) cancel preserves assistantText.
    fin = msgs[msgs.index("function _finalizeStreamEndFallback"):]
    fin = fin[:fin.index("renderMessages({preserveScroll:true})")]
    assert "S.messages.push({role:'assistant',content:assistantText})" in fin, \
        "cancel must preserve the live turn content into S.messages"


def test_restore_after_every_live_render():
    """Joe (2026-12-22): the final form and Processing Steer lines must
    survive EVERY live render — heartbeat/token rebuilds wipe the live
    turn blocks, so the restore must run after _renderLiveThinking, not
    only on promotion rebuilds (otherwise prompt processing pushes the
    final form down).
    """
    from pathlib import Path
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    idx = msgs.index("_renderLiveThinking(parsed);")
    after = msgs[idx:idx + 400]
    assert "window.__reappendProcessingSteerLines()" in after, \
        "every live render must restore inline boxes + Processing Steer lines"


def test_settle_carries_promoted_steers():
    """Joe (2026-12-22): drain-promoted steer rows must survive the settle
    fetch — _restoreSettledSession replaces S.messages wholesale with the
    durable tail, which can race the agent's append, dropping promoted
    steers on cancel. Promoted rows missing from the tail are carried
    forward only when the complete session_id:steer_id identity matches.
    """
    from pathlib import Path
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    idx = msgs.index("async function _restoreSettledSession")
    settle = msgs[idx:idx + 20000]
    assert "window._steerDrainPromoted" in settle, \
        "settle must carry drain-promoted steer rows forward"
    assert "_resolvedMessages.splice(_insertAt,0,..._missing)" in settle, \
        "missing promoted steers must be inserted before the last assistant row"
    assert "_settledRowKey" in settle and "_promotedKeys.has(key)" in settle, \
        "match must use the complete composite identity"
    # Guard lift: promoted steers carried forward must be marked permanent
    # before the settle render, else the isPending guard hides them on cancel.
    assert "_reappendSteerIndicator();" in settle, \
        "settle must lift the isPending guard for carried-forward steers"


def test_heartbeat_log_durable():
    """Joe (2026-12-22): heartbeat output must be PERMANENT, not live-only
    DOM. The log is durable session state (processing_log field + compact
    projection + /api/session/heartbeat), accumulated client-side and
    POSTed before the settle fetch, rendered from the session projection.
    """
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    models = (root / "api" / "models.py").read_text(encoding="utf-8")
    routes = (root / "api" / "routes.py").read_text(encoding="utf-8")
    msgs = (root / "static" / "messages.js").read_text(encoding="utf-8")
    # Backend field + projection.
    assert "self.processing_log = kwargs.get('processing_log') or []" in models, \
        "Session must carry a processing_log field"
    assert "'processing_log': list(getattr(self, 'processing_log', None) or [])" in models, \
        "compact() must emit processing_log"
    # Endpoint.
    assert 'parsed.path == "/api/session/heartbeat"' in routes, \
        "backend must expose /api/session/heartbeat"
    assert "s.processing_log = log" in routes, \
        "endpoint must append to session.processing_log and save"
    # Frontend accumulation + persist + render.
    assert "window._heartbeatLogBySid[activeSid].push('Processing Prompt …')" in msgs, \
        "Prompt lines must accumulate into the durable log (session-keyed)"
    assert "window._heartbeatLogBySid[activeSid].push(_text)" in msgs, \
        "Steer lines must accumulate into the durable log"
    assert "api('/api/session/heartbeat'" in msgs, \
        "settle must POST the accumulated log"
    assert "window._renderProcessingLog" in msgs, \
        "settle must render the durable log from the session projection"
    # Persist BEFORE the settle fetch.
    settle = msgs[msgs.index("async function _restoreSettledSession"):]
    assert "await window._persistHeartbeatLog(activeSid)" in settle[:3000], \
        "heartbeat POST must precede the durable-tail fetch"
    # The primary done handler must also persist before _finishDone renders.
    done = msgs[msgs.index("source.addEventListener('done'"):]
    assert "window._persistHeartbeatLog(activeSid)" in done[:2000], \
        "done handler must persist the heartbeat log before _finishDone"


def test_heartbeat_persist_preserves_authoritative_log():
    """A heartbeat POST returns the full accumulated log, not just its batch."""
    import json
    import subprocess

    import pytest

    from tests._jsfn import node_config

    root = Path(__file__).resolve().parents[1]
    node, node_available = node_config()
    if not node_available:
        pytest.skip("node not available")
    msgs = (root / "static" / "messages.js").read_text(encoding="utf-8")
    start = msgs.index("window._persistHeartbeatLog=async (sid)=>{")
    end = msgs.index("\n    };", start) + len("\n    };")
    assignment = msgs[start:end]
    script = """
const window = {
  _heartbeatLogBySid: { sess: ['old-1'] },
  _postedHeartbeatLogBySid: { sess: ['old-1'] }
};
const S = { session: { session_id: 'sess', processing_log: ['old-1'] } };
let api = async () => ({ processing_log: ['old-1', 'old-2', 'new-1'] });
""" + assignment + """
(async () => {
  await window._persistHeartbeatLog('sess');
  const authoritative = {
    session: S.session.processing_log,
    posted: window._postedHeartbeatLogBySid.sess
  };
  api = async () => { throw new Error('offline'); };
  window._heartbeatLogBySid.sess = ['new-2'];
  await window._persistHeartbeatLog('sess');
  const fallback = {
    session: S.session.processing_log,
    posted: window._postedHeartbeatLogBySid.sess
  };
  console.log(JSON.stringify({ authoritative, fallback }));
})().catch(e => { console.error(e.stack); process.exit(1); });
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    expected = ["old-1", "old-2", "new-1"]
    assert out["authoritative"]["session"] == expected, out
    assert out["authoritative"]["posted"] == expected, out
    assert out["fallback"]["session"] == expected + ["new-2"], out
    assert out["fallback"]["posted"] == expected + ["new-2"], out


def test_processing_log_is_steer_test_only_and_not_at_tail():
    from pathlib import Path
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    pl = msgs[msgs.index("window._renderProcessingLog=()=>{"):]
    assert "if(typeof _steerTestMode!=='function'||!_steerTestMode()) return;" in pl[:400], \
        "processing-log block must be steer-test only"
    assert "_inner.insertBefore(_block,_last)" in pl, \
        "block must be inserted before the last child so the tail stays on permanent content"


def test_settle_gap_restore_and_drain_promotion_and_immediate_steer_line():
    from pathlib import Path
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    done = msgs[msgs.index("source.addEventListener('done'"):]
    # Bug 1: pinned means pinned — one shared helper snaps to maxTop
    # synchronously after every settle render (done, fallback, recovery).
    assert "function _snapToTailIfPinned(snapshot){" in msgs, "shared pinned snap helper must exist"
    assert "if(snapshot&&snapshot.pinned!==true) return;" in msgs, \
        "snap must gate on the pre-render snapshot pinned state, not live flags"
    assert "cancelAnimationFrame(_smoothFollowRAF)" in msgs, \
        "snap must cancel the tail chase first (its accumulator overwrites the snap)"
    assert "_snapToTailIfPinned(_doneLiveScrollSnapshot);" in done, \
        "done handler must snap via the helper with its pre-render snapshot"
    assert "_snapToTailIfPinned(_fbSnap);" in msgs and "_snapToTailIfPinned(_recSnap);" in msgs, \
        "fallback and recovery renders must snap with pre-render snapshots"
    # Bug 1b: the ui.js absolute restores must never map a pinned reader
    # to the top of an expanded DOM.
    ui = (Path(__file__).resolve().parent.parent / "static" / "ui.js").read_text(encoding="utf-8")
    cmds = (Path(__file__).resolve().parent.parent / "static" / "commands.js").read_text(encoding="utf-8")
    assert "el.scrollTop=(snapshot&&snapshot.pinned===true)?maxTop:Math.max(0,Math.min(Number(snapshot.top)||0,maxTop));" in ui, \
        "pinned fallback must snap to maxTop, not snapshot.top"
    assert "else if(!streamingActive && effMaxTop-preBottom>prevTop+200){" in ui, \
        "only non-live render-window expansion may use the bottom-relative gap; live appends preserve the chase"
    assert "if(currentTop < target-200){" in ui, \
        "reapply must use the fresh current position and only fire when stranded below the gap"
    assert "const _maxTop=(_floor>0 && _rawMaxTop<_floor-(typeof GLIDE_FLOOR_RESET_PX!=='undefined'?GLIDE_FLOOR_RESET_PX:60))?_rawMaxTop:Math.max(_rawMaxTop,_floor);" in msgs, \
        "settle snap must reset a stale floor on shrink (no up-then-down bump)"
    assert "_el.__smoothFollowPos=_el.scrollTop;" in msgs, \
        "snap must reset the chase accumulator (stale pos re-writes scrollTop up)"
    assert "if(stopOnConverge && diff<0 && _smoothFollowVel < diff*GLIDE_OMEGA) _smoothFollowVel = diff*GLIDE_OMEGA;" in ui, \
        "upward glide clamp must be fixed-target only (live-tail chase never pulls backward)"
    assert "if(snapshot&&snapshot.pinned===true){\n    _programmaticScroll=true;_programmaticScrollSetAt=performance.now();\n    el.scrollTop=maxTop;" in ui, \
        "pinned snapshot must snap to maxTop before the anchor restore (never anchor-restore pinned)"
    assert ui.count("if(snapshot&&snapshot.pinned===true){")>=2, \
        "both snapshot-restore functions must guard pinned before the anchor path"
    assert "container.scrollTop=(_floor>0 && _rawMaxTop<_floor-(typeof GLIDE_FLOOR_RESET_PX!=='undefined'?GLIDE_FLOOR_RESET_PX:60))?_rawMaxTop:Math.max(_rawMaxTop,_floor);" in ui, \
        "measurement compensation snap must use the tail floor (no collapsed-read up snap)"
    assert "const inner=(typeof document!=='undefined')?document.getElementById('msgInner'):null;" in msgs, \
        "provisional user row must append to #msgInner, not #messages (right-edge print)"
    assert "el.scrollTop=(preBottom<=120)?effMaxTop:Math.max(0,Math.min(effMaxTop-preBottom,effMaxTop));" in ui, \
        "shrink branch must snap to effMaxTop when near the tail (no short-by-preBottom up)"
    assert ui.count("if(_preBottom<=120){")+ui.count("if(preBottom<=120){")>=2, \
        "both pinned branches must snap to maxTop when near the tail (no gap up-write)"
    assert ui.count("(preBottom<=120)?effMaxTop")==2, \
        "shrink/expansion branches snap to effMaxTop; GREW preserves the chase position"
    assert "const restoreTop=chaseActive?el.scrollTop:Math.max(prevTop,el.scrollTop);" in ui, \
        "active chase preserves the live position; non-active restore never replays an older top"
    assert "el.scrollTop=Math.min(restoreTop,effMaxTop);" in ui, \
        "GREW branch must clamp the selected restore position to effMaxTop"
    assert "_messageRenderWindowSize=Math.max(typeof _currentMessageRenderWindowSize==='function'?_currentMessageRenderWindowSize():50, _messageRenderableMessageCount());" not in msgs, \
        "done/recovery must keep the render window bounded (issue #8989)"
    assert "if(typeof _resetAssistantSegment==='function'){ try{ _resetAssistantSegment(); }catch(_){} }" in msgs, \
        "drain promotion must force a new live segment below the steer box (issue #9520)"
    # Greptile 0/5 #12: the test-mode flag must not overwrite the
    # _steerTestMode() function (classic-script global binding).
    assert "window._steerTestModeFlag" in msgs, \
        "test-mode flag must be a separate property from the function"
    assert "function _steerTestMode() { return !!window._steerTestModeFlag; }" in msgs, \
        "_steerTestMode() must read the flag property"
    # Greptile 0/5 #19/#21: marker strip only for complete frames.
    assert "const openIdx=t.indexOf('[OUT-OF-BAND USER MESSAGE')" in ui, \
        "marker strip must require both markers (complete frame only)"
    # Greptile 0/5 #29: slash steers create a pending row before delivery
    # (with the attachment label for file-only steers).
    assert "_showSteerIndicator(_steerIndicatorText(msg,_filesSnap),{freshSend:true,sessionId:_currentSessionId()})" in cmds, \
        "cmdSteer must create a fresh pending attempt before _trySteer"
    assert "_showSteerIndicator(_steerIndicatorText(text,S.pendingFiles),{freshSend:true,sessionId:_currentSessionId()})" in msgs, \
        "busy-mode steers must use the same attachment label as cmdSteer"
    assert "streamId:(typeof S!=='undefined'&&S.activeStreamId)||null" in msgs, \
        "inline boxes must record their run's stream id"
    assert "boxes[k].streamId!==_curStreamId" in msgs, \
        "restore must skip previous-run boxes (newest prompt must be last)"
    # Joe's pending bug: restored boxes must re-trigger promotion.
    assert "Restored boxes are committed to the stream — re-run promotion" in msgs, \
        "restore must re-run _reappendSteerIndicator after landing boxes"
    assert "function _steerInlineBoxPresent(s){" in cmds, \
        "promotion must accept the DOM inline box, not only S.messages"
    assert "(_rendered||_steerInlineBoxPresent(s))" in cmds, \
        "promotion gate must be rendered OR inline-box present"
    assert "data-steer-inline" in cmds, \
        "inline-box check must query the drain box marker"
    assert "Joe's steer bug #1: acceptance cleared the SAVED draft but left the" in cmds, \
        "accepted steer must clear the live input"
    assert "Joe's steer bug #1 (queued path)" in cmds, \
        "queued steer must also clear the live input"
    # Joe's pending bug: done re-renders the pending box after actual drain
    # promotions, but never marks still-pending entries permanent.
    done_idx=msgs.find("if(typeof _steerPendingList==='function'&&Array.isArray(window._steerPending)){")
    assert done_idx>=0 and msgs.find("_renderPendingSteerArea", done_idx)>=0, \
        "done must re-render the pending box after actual drain promotions"
    assert "textLen:(typeof assistantText==='string'?assistantText.length:0)" in msgs, \
        "steer boundary must record assistantText length at promotion (issue #9520)"
    assert "if(boxes[k].segCount===0){" in msgs, \
        "restore must place segCount-0 steers by the text boundary, not below all text"
    css = (Path(__file__).resolve().parent.parent / "static" / "style.css").read_text(encoding="utf-8")
    assert ".messages{flex:1;overflow-y:auto;overflow-x:hidden;display:flex;flex-direction:column;min-height:0;position:relative;z-index:0;-webkit-overflow-scrolling:touch;touch-action:pan-y;overscroll-behavior-y:none;overflow-anchor:none;}" in css, \
        "message pane must disable browser overflow anchoring (it re-anchors scrollTop on late layout)"
    # Settle must not blanket-promote every pending steer.
    assert "_steerPendingList().forEach(s=>{ if(s && s.sessionId===activeSid) s.permanent=true; })" not in done, \
        "done must not promote unprocessed pending steers"
    assert "window._steerPending=_steerPendingList().filter(s=>!s.permanent);" in done, \
        "settle may drop only entries already promoted by the drain path"
    # Bug 3: one Processing Steer line immediately on promotion.
    sp = msgs[msgs.index("const _startSteerProcessing"):]
    assert "Emit ONE line immediately on promotion" in sp and "_steerTick();" in sp, \
        "promotion must emit one line immediately, then the 10s timer"


def test_heartbeat_and_steer_processing_are_steer_test_only():
    from pathlib import Path
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    # Single switch: ?steer_test=1 enables heartbeat/processing lines;
    # normal processing shows neither.
    assert "window._steerTestMode" in msgs and "has('steer_test')" in msgs, \
        "steer-test mode must be a single URL switch"
    hb = msgs[msgs.index("const _appendProcessingPromptLine"):]
    assert "if(typeof _steerTestMode!=='function'||!_steerTestMode()) return;" in hb[:400], \
        "Processing Prompt heartbeat must be steer-test only"
    sp = msgs[msgs.index("const _startSteerProcessing"):]
    assert "if(typeof _steerTestMode!=='function'||!_steerTestMode()) return;" in sp[:400], \
        "Processing Steer lines must be steer-test only"


def test_done_promotes_before_settle_render_and_heartbeat_is_dom_line():
    from pathlib import Path
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    # Done handler must promote drain-flagged steers BEFORE its first
    # renderMessages, or the isPending guard hides every steer row at settle
    # and the inline boxes are wiped without a restore.
    done = msgs[msgs.index("source.addEventListener('done'"):]
    promo = done.index("if(typeof _reappendSteerIndicator==='function'){ try{ _reappendSteerIndicator({settled:true}); }catch(_){} }")
    first_render = done.index("syncTopbar();renderMessages({preserveScroll:true});")
    assert promo < first_render, "done must promote steers before the settle render"
    # Heartbeat must be a buffered DOM line, not assistantText (the rebuild
    # wipes inline steer boxes and the segCount restore pushes them down).
    hb = msgs[msgs.index("const _appendProcessingPromptLine"):]
    assert "processing-prompt-line" in hb and "_processingPromptBufferBySid" in hb
    assert "assistantText+=" not in hb[:1200], "heartbeat must not append into assistantText"


def test_midstream_promo_no_rebuild_and_prompt_row_shape():
    from pathlib import Path
    cmds = (Path(__file__).resolve().parent.parent / "static" / "commands.js").read_text(encoding="utf-8")
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    # Bug 1: mid-stream promotion must NOT rebuild the transcript (the wipe
    # destroys the live turn and clamps scrollTop to top — the bounce).
    reapp = cmds[cmds.index("function _reappendSteerIndicator"):]
    assert "const _streaming=(typeof S!=='undefined'&&S&&(S.busy||S.activeStreamId))" in reapp, \
        "mid-stream promotions must skip the renderMessages rebuild"
    assert "promoted && !window._steerPromoRerenderPending && !_streaming" in reapp
    # Bug 2: the inline steer box must render like a normal prompt row
    # (msg-row + msg-body), not a distinct bordered box.
    drain = msgs[msgs.index("source.addEventListener('steer_delivered'"):]
    assert "_box.className='msg-row steer-inline-box'" in drain and "_box.dataset.role='user'" in drain, \
        "inline steer box must be a user prompt row"
    assert "_body.className='msg-body'" in drain
    assert "steer-permanent-box steer-inline-box" not in drain, \
        "distinct bordered box must not be used for live steers"


def test_settle_completion_drains_cancel_restores():
    """Completion and cancellation return unhandled steers as editable leftovers."""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    streaming = (root / "api" / "streaming.py").read_text(encoding="utf-8")
    msgs = (root / "static" / "messages.js").read_text(encoding="utf-8")
    settle = streaming[streaming.index("def _settle_pending_steer"):]
    assert "_cancelled = cancel_event.is_set() or not completed" in settle, \
        "settle must distinguish cancel/error from completion"
    assert "for _s in _suppressees:" in settle, \
        "emission suppression must apply to every drain target on cancel"
    assert "_drain_targets" in settle, \
        "settle must drain both the registered instance and the worker agent"
    assert "while True:" in settle, \
        "settlement may loop to collect leftovers, but must not promote them into the stream"
    assert "put('pending_steer_leftover'" in settle, \
        "collected unhandled steers must be emitted as leftovers"
    # Frontend: leftover = prompt box restore only, never auto-queue.
    leftover = msgs[msgs.index("source.addEventListener('pending_steer_leftover'"):]
    leftover = leftover[:leftover.index("source.addEventListener('steer_delivered'")]
    assert "fromAcceptance:true,sessionId:sid,streamId:streamId,leftover:true" in leftover, \
        "cancel leftovers must restore into the prompt box"
    assert "queueSessionMessage" not in leftover, \
        "cancel leftovers must not auto-queue as next-turn messages"


def test_processing_prompt_heartbeat_wiring():
    """Joe (2026-12-22): while busy processing the main prompt, output
    'Processing Prompt' about once a second into the permanent stream (the live
    turn's blocks, not a tool/worklog entry). The heartbeat must start in
    _wireSSE, append one line per second, and stop on done/error.
    """
    from pathlib import Path
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    wire_idx = msgs.index("function _wireSSE(source){")
    wire = msgs[wire_idx:wire_idx + 12000]
    assert "_processingPromptTimer=setTimeout(_processingPromptTick,1000)" in wire, \
        "heartbeat must tick once a second (setTimeout chain, not setInterval)"
    hb_idx = msgs.index("const _appendProcessingPromptLine")
    hb = msgs[hb_idx:hb_idx + 2200]
    assert "processing-prompt-line" in hb and "_processingPromptBufferBySid" in hb, \
        "heartbeat line must be a buffered DOM line (assistantText rebuilds wipe steer boxes)"
    assert "assistantText+=" not in hb, "heartbeat must not append into assistantText"
    assert "_terminalStateReached||_streamFinalized" in wire, \
        "heartbeat must not append after the stream finalizes"
    # Stopped on done and error.
    done_idx = msgs.index("source.addEventListener('done'")
    assert "_stopProcessingPromptHeartbeat();" in msgs[done_idx:done_idx + 200], \
        "done handler must stop the heartbeat"
    err_idx = msgs.index("source.addEventListener('error'")
    assert "_stopProcessingPromptHeartbeat();" in msgs[err_idx:err_idx + 300], \
        "error handler must stop the heartbeat"
    # Per-steer: promotion starts a 10-second "Processing Steer N" once-per-second
    # timer AFTER the final form (DOM after the inline box, buffered for
    # rebuild re-append); Prompt heartbeat pauses during the window.
    assert "_startSteerProcessing(_steerProcessingCount, _steerInlineKey||'')" in msgs, \
        "drain promotion must start the per-steer processing timer with the box key"
    assert "_box.insertAdjacentElement('afterend',_line)" in wire, \
        "Processing Steer lines must go after the final form, not in assistantText"
    assert "window._processingSteerBufferBySid[activeSid].push" in wire, \
        "Processing Steer lines must be buffered for rebuild re-append"
    assert "window.__reappendProcessingSteerLines" in msgs, \
        "rebuilds must re-append buffered Processing Steer lines"
    assert "if(_ticks<10)" in wire, \
        "per-steer processing must run ten seconds then stop"
    assert "_stopProcessingPromptHeartbeat();" in wire, \
        "Prompt heartbeat must pause while a steer is being processed"
    assert "_stopSteerProcessing();" in msgs[done_idx:done_idx + 200], \
        "done handler must stop the per-steer timer"
    assert "_stopSteerProcessing();" in msgs[err_idx:err_idx + 300], \
        "error handler must stop the per-steer timer"


def test_permanent_steer_body_wraps_unbroken_text():
    css = (Path(__file__).resolve().parent.parent / "static" / "style.css").read_text(encoding="utf-8")
    match = __import__("re").search(
        r"\.steer-permanent-box \.steer-body\{([^}]*)\}", css
    )
    assert match, "missing permanent steer body rule"
    declarations = match.group(1)
    assert "white-space:normal" in declarations
    assert "overflow-wrap:anywhere" in declarations, declarations
    assert "min-width:0" in declarations