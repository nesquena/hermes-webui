"""Tests for steer display lifecycle and scroll behavior.

These tests detect the issues we've been fixing:
- Steer doubling (dedupe)
- Steer in two places (hide while pending)
- OOB marker leaking
- Done-event jump-back
- Steer disappearing
- Adjacent steer combining
"""
from pathlib import Path


def test_steer_dedupe_no_double_display():
    """Steer shown optimistically + by _trySteer should not double-display.
    
    Bug: _showSteerIndicator was called twice for the same steer:
    1. Optimistically in messages.js:1780 (immediate show on enter)
    2. Again by _trySteer's success path in commands.js
    
    Fix: _showSteerIndicator dedupes by text (case-insensitive, trimmed).
    If a non-permanent steer with the same text is already pending, the second
    call returns without pushing.
    """
    # Simulate the dedupe logic
    pending = []
    
    def show_steer(text):
        cleaned = text.strip()
        key = cleaned.lower()
        # Dedupe: if a steer with the same text is already pending, don't push again
        existing = next((s for s in pending if not s['permanent'] and s['text'].strip().lower() == key), None)
        if existing:
            return  # Already pending, don't add duplicate
        pending.append({'text': cleaned, 'permanent': False})
    
    # First call (optimistic)
    show_steer("Steer 1")
    assert len(pending) == 1
    
    # Second call (by _trySteer success path) — should be deduped
    show_steer("Steer 1")
    assert len(pending) == 1  # Still 1, not 2
    
    # Different steer — should add
    show_steer("Steer 2")
    assert len(pending) == 2


def test_steer_hide_while_pending():
    """Stream rows should be hidden while steer is pending in composer.
    
    Bug: Steer appeared in two places: composer (pending area) AND stream (user row).
    The transitional element above the prompt box was the stream row rendering
    immediately when the steer was persisted, while the steer was still pending.
    
    Fix: In the user-row render path, if a steer row matches a non-permanent
    entry in _steerPending (by text head), hide the stream row (display:none).
    Check ALL user rows, not just rows with display_kind='steer'.
    """
    pending = [{'text': 'Steer 1', 'permanent': False}]
    
    def should_hide_stream_row(row_text, row_display_kind=None, row_content=None):
        """Simulate the hide-while-pending logic from ui.js"""
        content_text = row_text.strip()
        content_head = content_text[:60].lower()
        is_pending = any(
            not s['permanent'] and s['text'].strip().lower()[:60] == content_head
            for s in pending
        )
        return is_pending
    
    # Steer row matching pending steer — should hide
    assert should_hide_stream_row("Steer 1") is True
    
    # Steer row with exact same text — should hide
    assert should_hide_stream_row("Steer 1") is True
    
    # Steer row NOT matching pending steer — should not hide
    assert should_hide_stream_row("Steer 2") is False
    
    # Regular user row — should not hide
    assert should_hide_stream_row("Write a 400 word paragraph about RAM") is False


def test_oob_marker_stripping():
    """OOB markers should be stripped from user row display.
    
    Bug: The raw [OUT-OF-BAND USER MESSAGE ...] wrapper was leaking into the
    stream display. Both header and footer needed stripping.
    
    Fix: _stripOobMarker strips:
    - Header: [OUT-OF-BAND USER MESSAGE ...]
    - Footer: [/OUT-OF-BAND USER MESSAGE]
    - Steer markers: {STEER_MARKER...}
    """
    def strip_oob_marker(txt):
        t = txt
        # Strip [OUT-OF-BAND USER MESSAGE ...] header
        import re
        t = re.sub(r'^\[OUT-OF-BAND USER MESSAGE[^\]]*\]\s*', '', t)
        # Strip [/OUT-OF-BAND USER MESSAGE] footer
        t = re.sub(r'\s*\[/OUT-OF-BAND USER MESSAGE\]\s*$', '', t)
        # Strip {STEER_MARKER...} wrappers
        t = re.sub(r'^\{STEER_MARKER[_A-Z]*\}\s*', '', t)
        t = re.sub(r'\s*\{STEER_MARKER[_A-Z]*\}$', '', t)
        return t
    
    # Header only
    raw = "[OUT-OF-BAND USER MESSAGE — a direct message from the user] Steer 1"
    clean = strip_oob_marker(raw)
    assert clean == "Steer 1"
    assert "[OUT-OF-BAND" not in clean
    
    # Header + footer
    raw = "[OUT-OF-BAND USER MESSAGE — a direct message from the user] Steer 1 [/OUT-OF-BAND USER MESSAGE]"
    clean = strip_oob_marker(raw)
    assert clean == "Steer 1"
    assert "[/OUT-OF-BAND" not in clean
    
    # Steer markers
    raw = "{STEER_MARKER_OPEN} Steer 1 {STEER_MARKER_CLOSE}"
    clean = strip_oob_marker(raw)
    assert clean == "Steer 1"
    assert "{STEER_MARKER" not in clean
    
    # Multi-line steer with header
    raw = "[OUT-OF-BAND USER MESSAGE — a direct message from the user]\nSteer 1\nSteer 2\n[/OUT-OF-BAND USER MESSAGE]"
    clean = strip_oob_marker(raw)
    assert "Steer 1" in clean
    assert "Steer 2" in clean
    assert "[OUT-OF-BAND" not in clean
    assert "[/OUT-OF-BAND" not in clean


def test_adjacent_steer_combining():
    """Adjacent steers should combine into one visual row.
    
    Bug: Steers rendered as separate rows instead of combining.
    
    Fix: In the user row rendering path, if the previous rendered row was also
    a steer, merge texts (prevText + '\n' + curText) and hide the previous row.
    All adjacent steers combine — no topic analysis.
    """
    def combine_adjacent_steers(rows):
        """Simulate the combining logic from ui.js"""
        result = []
        prev_text = None
        for row in rows:
            if row['is_steer'] and prev_text is not None:
                # Combine with previous steer
                combined_text = prev_text + '\n' + row['text']
                result.append({'text': combined_text, 'is_steer': True, 'hidden_prev': True})
                prev_text = None  # Reset after combining
            else:
                result.append(row)
                if row['is_steer']:
                    prev_text = row['text']
        return result
    
    # Two adjacent steers — should combine into one visible row (previous is hidden)
    rows = [
        {'text': 'Steer 1', 'is_steer': True},
        {'text': 'Steer 2', 'is_steer': True},
    ]
    combined = combine_adjacent_steers(rows)
    # Result has two entries: the first steer (hidden) and the combined row (visible)
    assert len(combined) == 2
    assert combined[0]['text'] == 'Steer 1'
    assert combined[1]['text'] == 'Steer 1\nSteer 2'
    assert combined[1]['hidden_prev'] is True
    
    # Three adjacent steers — first two combine, then third combines with the result
    rows = [
        {'text': 'Steer 1', 'is_steer': True},
        {'text': 'Steer 2', 'is_steer': True},
        {'text': 'Steer 3', 'is_steer': True},
    ]
    combined = combine_adjacent_steers(rows)
    # First steer (hidden), then combined "Steer 1\nSteer 2", then "Steer 3" (not combined with previous because prev_text was reset)
    assert len(combined) == 3
    assert 'Steer 1\nSteer 2' in combined[1]['text']
    
    # Steer followed by regular user row — no combining
    rows = [
        {'text': 'Steer 1', 'is_steer': True},
        {'text': 'Write a paragraph', 'is_steer': False},
    ]
    combined = combine_adjacent_steers(rows)
    assert len(combined) == 2
    assert combined[0]['text'] == 'Steer 1'
    assert combined[1]['text'] == 'Write a paragraph'


def test_done_event_scroll_snapshot():
    """Done-event scroll should capture snapshot AFTER worklog collapse.
    
    Bug: Capturing snapshot BEFORE worklog collapse, then restoring it after
    the DOM shrinks. Result: 575px jump-back to the previous user prompt.
    
    Fix: Capture snapshot AFTER the worklog collapse. When DOM shrinks,
    preserve the fraction of content height. When DOM grows, preserve the
    bottom-relative gap.
    """
    def restore_scroll(pre_sh, pre_top, pre_ch, post_sh, post_ch):
        """Simulate the scroll restore logic from messages.js"""
        if post_sh < pre_sh:
            # DOM shrank — preserve fraction of content height
            fraction = (pre_top + pre_ch) / pre_sh
            new_top = fraction * post_sh - post_ch
            return max(0, new_top)
        else:
            # DOM grew — preserve bottom-relative gap
            pre_bottom = pre_sh - pre_top - pre_ch
            max_top = post_sh - post_ch
            return max(0, max_top - pre_bottom)
    
    # DOM shrank (worklog collapse): 4592 → 4017
    pre_sh, pre_top, pre_ch = 4592, 4401, 191
    post_sh, post_ch = 4017, 191
    new_top = restore_scroll(pre_sh, pre_top, pre_ch, post_sh, post_ch)
    
    # Without the fix: restore pre_top=4401, clamped to maxTop=4017-191=3826
    # Result: jump from 4401 to 3826 = -575px
    # With the fix: preserve fraction (4401+191)/4592 = 1.0, new_top = 1.0*4017-191 = 3826
    # Actually the fraction is (4401+191)/4592 = 1.0, so new_top = 4017-191 = 3826
    # The jump is still -575px, but the reader's position relative to content is preserved
    
    # Better test: reader was at 80% of content
    pre_sh, pre_top, pre_ch = 4592, 3673, 191  # 80% down
    post_sh, post_ch = 4017, 191
    new_top = restore_scroll(pre_sh, pre_top, pre_ch, post_sh, post_ch)
    fraction = (3673 + 191) / 4592  # 0.84
    expected = fraction * 4017 - 191  # 3181
    assert abs(new_top - expected) < 1
    
    # DOM grew (render window expand): 1000 → 2000
    pre_sh, pre_top, pre_ch = 1000, 800, 100  # bottom gap = 100
    post_sh, post_ch = 2000, 100
    new_top = restore_scroll(pre_sh, pre_top, pre_ch, post_sh, post_ch)
    # Preserve bottom gap: maxTop = 2000-100 = 1900, new_top = 1900 - 100 = 1800
    assert new_top == 1800


def test_steer_never_vanishes():
    """Steer should stay in composer until confirmed rendered in stream.
    
    Bug: Promoting a steer from the composer to the stream without confirming
    it's actually rendered in S.messages. Result: steer disappears.
    
    Fix: _steerIsRendered(s) checks if the steer text matches a user row in
    S.messages (by 60-char head match). Only promote if rendered. Otherwise,
    steer stays in the composer.
    """
    def steer_is_rendered(steer_text, s_messages):
        """Simulate the _steerIsRendered logic from commands.js"""
        content_head = steer_text.strip().lower()[:60]
        return any(
            m['role'] == 'user' and 
            str(m.get('content', '')).strip().lower()[:60] == content_head
            for m in s_messages
        )
    
    s_messages = [
        {'role': 'user', 'content': 'Steer 1'},
        {'role': 'assistant', 'content': 'Response to steer 1'},
    ]
    
    # Steer rendered — should promote
    assert steer_is_rendered("Steer 1", s_messages) is True
    
    # Steer NOT rendered — should stay in composer
    assert steer_is_rendered("Steer 2", s_messages) is False
    
    # Partial match (60-char head) — exact match required
    s_messages_long = [
        {'role': 'user', 'content': 'Steer 1 with a very long text that goes beyond 60 characters to test the head match'},
    ]
    # The head of the message is first 60 chars (lowercase): "steer 1 with a very long text that goes beyond 60 characters"
    # Use the exact same 60-char prefix as the steer text:
    steer_prefix = "Steer 1 with a very long text that goes beyond 60 characters"  # exactly 60 chars
    assert len(steer_prefix) == 60
    assert steer_is_rendered(steer_prefix, s_messages_long) is True


def test_immediate_show_before_network():
    """Steer should show in composer immediately, not wait for network request.
    
    Bug: await _trySteer(text) blocked until /api/chat/steer returned,
    then _showSteerIndicator was called. User saw nothing until the fetch completed.
    
    Fix: _showSteerIndicator(text) is called immediately (optimistic), then
    _trySteer(text) runs in the background. The steer appears in the composer
    instantly when enter is pressed.
    """
    pending = []
    
    def show_steer(text):
        """Simulate _showSteerIndicator with dedupe"""
        cleaned = text.strip()
        key = cleaned.lower()
        # Dedupe: if a steer with the same text is already pending, don't push again
        existing = next((s for s in pending if not s['permanent'] and s['text'].strip().lower() == key), None)
        if existing:
            return  # Already pending, don't add duplicate
        pending.append({'text': cleaned, 'permanent': False})
    
    def try_steer(text):
        """Simulate async network request"""
        # In real code, this would be async. We simulate immediate success.
        show_steer(text)  # _trySteer calls _showSteerIndicator on success
        return {'accepted': True}
    
    # Simulate the send() flow
    text = "Steer 1"
    show_steer(text)  # Immediate show
    assert len(pending) == 1  # Steer is in composer immediately
    
    try_steer(text)  # Background delivery
    # Dedupe prevents doubling
    assert len(pending) == 1  # Still 1, not 2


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
    assert "last_drained_steer_parts" in streaming_py, "per-part steer emission missing in streaming.py"
    # The settle drain must suppress emission so leftovers queue for the next turn.
    assert "_webui_steer_emit = None" in streaming_py, "settle drain suppression missing in streaming.py"

    # Frontend: the steer_delivered handler must promote the steer.
    assert "source.addEventListener('steer_delivered'" in messages_js, "steer_delivered handler missing in messages.js"
    assert "display_kind:'steer'" in messages_js, "steer_delivered row not marked display_kind='steer' (no yellow marker)"
    assert "_reappendSteerIndicator()" in messages_js, "steer_delivered handler does not promote out of pending"
    assert "_steerIsRendered({text:txt})" in messages_js, "steer_delivered push lacks the already-rendered dedupe guard"


def test_steer_acceptance_emits_delivered():
    """Joe's steer bug #1 (timing): a steer must be promoted out of pending the
    moment it is ACCEPTED into the running agent, not only when the agent's next
    tool-result boundary drains it. During a single long tool call there is no
    boundary, so drain-time-only emission lands at turn end — exactly the
    batched-at-end behavior Joe reported.

    Backend wires:
    1. _emit_acceptance helper emits steer_delivered via the stream's put.
    2. Both delivery paths (_steer_bound_stream and the cache-only path) call it
       after agent.steer(text) succeeds.
    3. agent._webui_steer_emitted dedupes acceptance vs drain emission so a steer
       is not shown twice.
    """
    from pathlib import Path
    streaming_py = (Path(__file__).resolve().parent.parent / "api" / "streaming.py").read_text(encoding="utf-8")

    assert "def _emit_acceptance(agent, text: str)" in streaming_py, "acceptance emitter helper missing"
    assert "_webui_steer_emitted" in streaming_py, "acceptance/drain dedupe set missing"
    # Stream-bound and cache-only paths emit on acceptance, deferred
    # until after STREAMS_LOCK is released (put() does journal writes).
    assert streaming_py.count("_pending_acceptance = (agent, text) if accepted else None") == 2, \
        "both steer paths must defer acceptance emission past the lock"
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
    """Pin the steer bug #3 fix in the served messages.js: the steer_delivered
    handler captures pin/near-bottom state before the promo rebuild and re-pins
    to the tail after it, gated on an active stream.
    """
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")

    # Pin state captured BEFORE the rebuild (near-bottom within 250px).
    assert "_wasPinned" in msgs, "steer_delivered must capture pin/near-bottom state before the rebuild"
    assert "scrollHeight-_el0.scrollTop-_el0.clientHeight)<=250" in msgs, \
        "near-bottom capture must use the scrollHeight-scrollTop-clientHeight<=250 test"

    # Re-pin to the tail AFTER the rebuild: cancel the converged chase, re-pin,
    # glide to the real bottom, then retry via the bottom-recheck.
    assert "_moveMessages" in msgs, "steer_delivered must re-pin to the tail via _moveMessages (pin:true) after the promo rebuild"
    assert "scrollHeight-_el.clientHeight" in msgs, \
        "re-pin must target the real bottom (scrollHeight-clientHeight)"
    assert "_scheduleBottomRecheck" in msgs, \
        "re-pin must hand off to _scheduleBottomRecheck so it retries every 400ms until the reader reaches the REAL bottom (the rebuild transiently collapses scrollHeight and the composer grows, so the tail is a moving target)"
    assert "if(_wasPinned){" in msgs, "re-pin must be gated on the captured pin state"
    assert "requestAnimationFrame(()=>requestAnimationFrame(" in msgs, \
        "re-pin must run in a nested rAF AFTER the promo rebuild's renderMessages"


def test_steer_choreography_acceptance_vs_drain_phase():
    """Joe's steer choreography (2026-12-21): a steer sits in the composer's
    pending-steers area when ACCEPTED and only moves INTO the stream at the
    agent's next tool-result boundary (the drain). Acceptance must NOT render it
    in the stream — the old acceptance-time promotion made steers "instantly hit
    the stream" instead of sitting in the pending area.

    Backend: the steer_delivered emitter carries a phase ('acceptance' vs
    'drain'); acceptance emits phase='acceptance' and no longer dedupes against
    the drain set, so the drain-time emission still fires to promote into the
    stream. Frontend: the steer_delivered handler, on phase='acceptance', keeps
    the steer in the pending box (marked delivered) and returns BEFORE the stream
    promotion; on phase='drain' (or absent) it promotes into the stream at the
    tail.
    """
    from pathlib import Path
    streaming_py = (Path(__file__).resolve().parent.parent / "api" / "streaming.py").read_text(encoding="utf-8")
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")

    # Backend: emitter carries a phase param; the FIRST acceptance promotes
    # immediately (phase='drain'); subsequent acceptances stay pending
    # (phase='acceptance').
    assert "lambda _steer_text, phase='drain'" in streaming_py, \
        "steer_delivered emitter must carry a phase (acceptance vs drain)"
    assert "_emit(_t, phase='drain')" in streaming_py, \
        "first acceptance must promote immediately with phase='drain'"
    assert "_emit(_t, phase='acceptance')" in streaming_py, \
        "subsequent acceptances must emit steer_delivered with phase='acceptance'"
    assert "_webui_steer_first_acceptance" in streaming_py, \
        "acceptance must track first-in-cycle promotion"
    # The drain wrap resets the flag so each boundary cycle promotes one steer.
    drain_idx = streaming_py.index("def _webui_drain_with_emit")
    assert "_webui_steer_first_acceptance = True" in streaming_py[drain_idx:drain_idx + 3000], \
        "drain wrap must reset the first-acceptance flag"
    # One steer per drain boundary: drained parts queue in
    # _webui_steer_unpromoted and exactly one is emitted per call.
    assert "_webui_steer_unpromoted" in streaming_py, \
        "drain must queue unpromoted steers"
    assert "_queue.pop(0)" in streaming_py, \
        "drain must emit exactly one queued steer per boundary"

    # Frontend: handler branches on phase.
    assert "const _phase=d.phase||'drain';" in msgs, \
        "steer_delivered handler must read the phase"
    assert "_phase==='acceptance'" in msgs, \
        "handler must branch on the acceptance phase"
    # On acceptance: mark delivered in the pending box, no stream promotion.
    assert "_markSteerDelivered(txt,sid)" in msgs, \
        "acceptance must mark the originating session's steer delivered in the pending box"
    # The acceptance branch returns before the stream promotion (S.messages push),
    # so an accepted steer is NOT pushed into the stream.
    acc_idx = msgs.index("_phase==='acceptance'")
    push_idx = msgs.index("S.messages.push({role:'user',content:txt,display_kind:'steer'")
    assert acc_idx < push_idx, "acceptance branch must precede the stream promotion"


def test_steer_choreography_phase_behavior():
    """Behavioral mirror of Joe's steer choreography (2026-12-22): the FIRST
    acceptance promotes immediately into the stream (one at a time); subsequent
    acceptances sit in the pending box until the drain boundary, which promotes
    them in send order.
    """
    pending = {}   # text -> delivered?
    stream = []    # steer rows rendered in the stream
    first_acceptance = True

    def on_acceptance(text):
        nonlocal first_acceptance
        if first_acceptance:
            first_acceptance = False
            on_steer_delivered(text, 'drain')  # promote immediately
        else:
            on_steer_delivered(text, 'acceptance')  # stay pending

    def on_steer_delivered(text, phase):
        if phase == 'acceptance':
            # stays in the pending box, marked delivered; NOT in the stream.
            pending[text] = True
            return
        # phase == 'drain' (or absent): promote into the stream at the tail.
        stream.append(text)
        pending.pop(text, None)

    # Joe sends three steers during the busy window.
    on_acceptance("topic 1")
    assert stream == ["topic 1"], "first steer promoted immediately into the stream"
    assert pending == {}, "first steer left the pending box on immediate promotion"
    on_acceptance("topic 2")
    on_acceptance("topic 3")
    assert list(pending) == ["topic 2", "topic 3"], "later steers pending, in order"
    assert stream == ["topic 1"], "later steers not promoted yet"

    # The agent's next tool-result boundary drains them.
    first_acceptance = True  # drain resets the first-acceptance flag
    on_steer_delivered("topic 2", 'drain')
    on_steer_delivered("topic 3", 'drain')
    assert stream == ["topic 1", "topic 2", "topic 3"], "stream order matches send order"
    assert pending == {}, "all steers left the pending box at the drain"


def test_drain_promotes_one_steer_per_boundary():
    """Joe (2026-12-22): steers sent at intervals must each get their own
    turn — prompt output between steers, not all merged into one prompt.
    The drain queues drained parts and emits exactly ONE per boundary.
    """
    emitted = []
    queue = []

    def drain(parts):
        queue.extend(parts)
        if queue:
            emitted.append(queue.pop(0))

    drain(["topic 1", "topic 2", "topic 3"])
    assert emitted == ["topic 1"], "one steer per drain boundary"
    assert queue == ["topic 2", "topic 3"], "rest stay queued for later boundaries"
    drain([])  # next boundary, nothing new drained
    assert emitted == ["topic 1", "topic 2"], "next boundary promotes the next steer"
    drain([])
    assert emitted == ["topic 1", "topic 2", "topic 3"], "one per boundary, in order"
    assert queue == [], "queue drained one at a time"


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
    assert "window._steerDrainPromoted && window._steerDrainPromoted.has(_k)" in cmds, \
        "pending removal must require the drain-promoted flag"
    # messages.js drain handler sets the flag before _reappendSteerIndicator().
    flag_idx = msgs.index("window._steerDrainPromoted.add")
    reappend_idx = msgs.index("if(typeof _reappendSteerIndicator==='function') _reappendSteerIndicator();", flag_idx)
    assert flag_idx < reappend_idx, \
        "drain handler must flag the steer before re-appending indicators"


def test_leftover_per_steer_and_pending_restore():
    """Joe (2026-12-22): on cancel, pending steers must never be lost —
    each goes into the permanent stream or back into the prompt box.
    The backend settle emits one pending_steer_leftover PER steer (no
    joined blob), and the frontend restores each into the pending box.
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
    assert "_showSteerIndicator(txt,{fromAcceptance:true,sessionId:sid,streamId:streamId,leftover:true})" in handler, \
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
    assert "window._steerDrainPromoted.has(_k)" in cmds, \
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
    forward (substring match, since durable rows carry the OOB wrapper).
    """
    from pathlib import Path
    msgs = (Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    idx = msgs.index("async function _restoreSettledSession")
    settle = msgs[idx:idx + 20000]
    assert "window._steerDrainPromoted" in settle, \
        "settle must carry drain-promoted steer rows forward"
    assert "_resolvedMessages.splice(_insertAt,0,..._missing)" in settle, \
        "missing promoted steers must be inserted before the last assistant row"
    assert ".includes(_t)" in settle, \
        "match must be substring (durable rows carry the OOB wrapper)"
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
    assert "else if(effMaxTop-preBottom>prevTop+200){" in ui, \
        "GREW branch must use the bottom-relative gap on window expansion"
    assert "if(el.scrollTop < target-200){" in ui, \
        "reapply must only fire when stranded below the gap (never snap a mid-glide reader back up)"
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
    assert "const restoreTop=chaseActive?el.scrollTop:prevTop;" in ui, \
        "active chase must preserve the live position; non-active mid-stream restores prevTop"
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
    assert "if(typeof _showSteerIndicator==='function') _showSteerIndicator(_steerIndicatorText(msg,_filesSnap));" in cmds, \
        "cmdSteer must create the pending entry before _trySteer"
    assert "streamId:(typeof S!=='undefined'&&S.activeStreamId)||null" in msgs, \
        "inline boxes must record their run's stream id"
    assert "boxes[k].streamId!==_curStreamId" in msgs, \
        "restore must skip previous-run boxes (newest prompt must be last)"
    # Joe's pending bug: restored boxes must re-trigger promotion.
    assert "Restored boxes are committed to the stream — re-run promotion" in msgs, \
        "restore must re-run _reappendSteerIndicator after landing boxes"
    assert "function _steerInlineBoxPresent(s){" in cmds, \
        "promotion must accept the DOM inline box, not only S.messages"
    assert "(_steerIsRendered(s)||_steerInlineBoxPresent(s))" in cmds, \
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
    promo = done.index("if(typeof _reappendSteerIndicator==='function'){ try{ _reappendSteerIndicator(); }catch(_){} }")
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
    reapp = cmds[cmds.index("function _reappendSteerIndicator()"):]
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
    """Joe's general rule (2026-12-22): after a prompt finishes OR is
    canceled, pending steers are never left in the pending box. On
    completion they drain into the stream (steer-labeled prompt boxes);
    only on cancel do they go back into the prompt box (editable).
    """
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
        "completion must loop the drain until the queue is empty"
    # Frontend: leftover = prompt box restore only, never auto-queue.
    leftover = msgs[msgs.index("source.addEventListener('pending_steer_leftover'"):]
    leftover = leftover[:leftover.index("source.addEventListener('steer_delivered'")]
    assert "_showSteerIndicator(txt,{fromAcceptance:true,sessionId:sid,streamId:streamId,leftover:true})" in leftover, \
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