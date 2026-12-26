from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
UI_JS = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
SESSIONS_JS = (REPO / "static" / "sessions.js").read_text(encoding="utf-8")


def _function_body(src: str, signature: str) -> str:
    start = src.index(signature)
    brace = src.index("{", start)
    depth = 0
    for i in range(brace, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start : i + 1]
    raise AssertionError(f"function body not found: {signature}")


def _function_body_top_level(src: str, signature: str) -> str:
    """Extract a top-level function's body by cutting at the next top-level
    ``function`` declaration.

    The brace-walk ``_function_body`` miscounts braces inside string/template
    literals (e.g. renderMessages, whose body drifted past depth 0), so large
    functions need the column-0 boundary instead. Top-level functions in the
    static JS files all start at column 0, so ``\\nfunction `` is a safe cut.
    """
    start = src.index(signature)
    nxt = src.find("\nfunction ", start + len(signature))
    if nxt < 0:
        raise AssertionError(f"no top-level boundary after: {signature}")
    return src[start:nxt]


def _scroll_listener_block() -> str:
    start = UI_JS.index("el.addEventListener('scroll'")
    return UI_JS[start : UI_JS.index("})();", start)]


def test_clicking_current_session_is_noop_before_load_session_side_effects():
    load_session = _function_body(SESSIONS_JS, "async function loadSession")

    current_idx = load_session.index("const currentSid = S.session ? S.session.session_id : null")
    noop_idx = load_session.index("if(currentSid===sid && !forceReload) return")
    loading_idx = load_session.index("_loadingSessionId = sid")
    stop_idx = load_session.index("stopApprovalPolling")

    assert current_idx < noop_idx < loading_idx < stop_idx, (
        "clicking the already-open sidebar row must be a no-op before loadSession() "
        "mutates loading/runtime state or scroll-affecting UI"
    )


def test_scroll_to_bottom_settles_across_late_markdown_layout_growth():
    settle = _function_body(UI_JS, "function _settleMessageScrollToBottom")
    scroll = _function_body(UI_JS, "function scrollToBottom")
    pinned = _function_body(UI_JS, "function scrollIfPinned")

    # The settle survives late markdown layout growth (Prism/KaTeX/Mermaid/images)
    # via a ResizeObserver on the growing content node (#msgInner) plus a 2s
    # static-content fallback — this replaced the old [0,16,80,180]ms setTimeout
    # fan-out + double-rAF scrollHeight polling (#3920, Firefox reflow jitter).
    assert "requestAnimationFrame" in settle
    assert "setTimeout" in settle
    assert "new ResizeObserver" in settle
    assert "getElementById('msgInner')" in settle, (
        "the ResizeObserver must observe the growing content node (#msgInner), "
        "not the fixed #messages scroll container"
    )
    assert "2000" in settle, "a 2s fallback must cover fully-static content that never resizes"
    # scrollToBottom uses force=false so the observer runs, and explicit=true so the
    # settle still runs even when Auto-follow is off (explicit user jump). The
    # automatic scrollIfPinned() path passes no explicit flag (stays auto-gated).
    assert "_settleMessageScrollToBottom(false, true)" in scroll
    assert "_settleMessageScrollToBottom(false)" in pinned
    assert "!_scrollPinned" in settle
    assert "const token=++_bottomSettleToken" in settle
    assert "token!==_bottomSettleToken" in settle


def test_scroll_to_bottom_writes_scroll_position_immediately_before_delayed_settle():
    scroll = _function_body(UI_JS, "function scrollToBottom")

    # The Glide refactor (bfd9456a6) replaced the direct _setMessageScrollToBottom(true)
    # write with the named Glide API: jumpToBottom() (instant hard snap) in the
    # instant / Auto-follow-off branch, glideToBottom() (smooth chase) in the smooth
    # branch. Both write the scroll position synchronously BEFORE the delayed
    # ResizeObserver settle is scheduled in the same branch.
    jump_idx = scroll.index("jumpToBottom();")
    settle_true_idx = scroll.index("_settleMessageScrollToBottom(false, true)")
    glide_idx = scroll.index("glideToBottom();")
    settle_false_idx = scroll.index("_settleMessageScrollToBottom(false, false)")

    assert jump_idx < settle_true_idx, (
        "scrollToBottom() must write scrollTop synchronously (jumpToBottom) before "
        "scheduling the ResizeObserver settle; otherwise a DOM-rebuild scroll event "
        "can cancel the delayed settle and strand the viewport at the top"
    )
    assert glide_idx < settle_false_idx, (
        "the smooth branch must glide to the tail before scheduling its delayed settle"
    )


def test_message_scroll_listener_does_not_downgrade_explicit_bottom_pin_on_first_near_bottom_event():
    listener_block = _scroll_listener_block()
    set_bottom = _function_body(UI_JS, "function _setMessageScrollToBottom")
    move = _function_body(UI_JS, "function _moveMessages")

    # The Glide refactor moved the pin-state seeding out of the thin
    # _setMessageScrollToBottom wrapper into _moveMessages (the shared Glide core it
    # delegates to): a pinned explicit bottom write seeds _nearBottomCount=2 so the
    # first near-bottom scroll event doesn't downgrade the pin.
    assert "asBottom:true" in set_bottom, (
        "_setMessageScrollToBottom must route through the Glide core aimed at the tail"
    )
    assert "if(pin) _nearBottomCount=2;" in move
    assert "_scrollPinned=_nearBottomCount>=2" not in listener_block
    assert "if(_nearBottomCount>=2){" in listener_block
    assert "_scrollPinned=false" in listener_block


def test_user_scroll_cancels_delayed_bottom_settling():
    listener_block = _scroll_listener_block()
    record = _function_body(UI_JS, "function _recordNonMessageScrollIntent")
    pinned = _function_body(UI_JS, "function scrollIfPinned")
    final = _function_body(UI_JS, "function _settleFinalScroll")

    assert "function _cancelBottomSettle" in UI_JS
    assert "_cancelBottomSettle();" in listener_block
    assert "e.deltaY< -30" in record
    assert "_cancelBottomSettle();" in record
    assert "_lastNonMessageScrollIntentMs=performance.now();" in record
    assert "_scrollPinned=false" in record
    # scrollIfPinned() may now re-pin auto-follow (#5544), but ONLY when the
    # reader has genuinely returned to the true bottom tail AND no recent
    # scroll intent is active — it must never fight a manual scroll-up. Since
    # the manual-scroll detach-shake fix (c8459dab9) the threshold is dynamic:
    # an explicitly-detached reader (wheel/touch/keyboard-up or jump takeover)
    # must return to <=20px to re-pin; a reader who merely lost the pin
    # re-pins at <=80px. Assert both halves of that contract.
    _pinned_compact = pinned.replace(" ", "")
    assert "rePinThreshold=_messageExplicitDetach?20:80" in _pinned_compact, (
        "scrollIfPinned() re-pin threshold must be dynamic: <=20px for an "
        "explicitly-detached reader, <=80px for a reader who merely lost the pin"
    )
    assert "_messageBottomDistance()>rePinThreshold" in _pinned_compact, (
        "scrollIfPinned() re-pin must bail beyond the dynamic threshold, not mere proximity"
    )
    assert "_recentMessageWheelIntent()" in _pinned_compact and "_recentMessageKeyScrollIntent()" in _pinned_compact, (
        "scrollIfPinned() re-pin must bail on recent wheel/key scroll intent so it can't fight a reader"
    )
    assert "_messageUserUnpinned" in final and "return" in final
    assert "_recentMessageUpwardIntent()" not in pinned


def test_external_active_refresh_defers_while_reader_is_manually_unpinned():
    refresh = _function_body(SESSIONS_JS, "async function refreshActiveSessionIfExternallyUpdated")

    assert "_isMessageReaderUnpinned" in UI_JS
    assert "_deferActiveSessionExternalRefresh" in SESSIONS_JS
    assert "typeof _isMessageReaderUnpinned==='function'&&_isMessageReaderUnpinned()" in refresh
    assert "_deferActiveSessionExternalRefresh(reason||'poll');" in refresh
    assert "await loadSession(sid, {force:true, externalRefreshReason:reason||'poll', keepStaleUntilLoaded:_keepStaleUntilLoaded});" in refresh


def test_session_switch_clears_deferred_active_refresh_reason():
    load = _function_body(SESSIONS_JS, "async function loadSession")
    assert "function _clearDeferredActiveSessionExternalRefresh()" in SESSIONS_JS
    assert "_deferredActiveSessionExternalRefreshReason = '';" in SESSIONS_JS
    assert "if (currentSid !== sid) {\n    _clearDeferredActiveSessionExternalRefresh();\n  }" in load


def test_deferred_active_refresh_keeps_idle_reconcile_over_poll():
    defer = _function_body(SESSIONS_JS, "function _deferActiveSessionExternalRefresh")
    assert "const nextReason = reason || 'poll';" in defer
    assert "_deferredActiveSessionExternalRefreshReason==='idle-reconcile'&&nextReason==='poll'" in defer
    assert "_deferredActiveSessionExternalRefreshReason = nextReason;" in defer


def test_scroll_to_bottom_flushes_deferred_active_refresh_after_explicit_repin():
    scroll = _function_body(UI_JS, "function scrollToBottom")

    assert "_flushDeferredActiveSessionExternalRefresh" in SESSIONS_JS
    assert "_flushDeferredActiveSessionExternalRefresh" in scroll


def test_preserve_scroll_restores_unpinned_viewport_after_dom_rebuild():
    # renderMessages is huge and its body contains braces inside string/template
    # literals, so the brace-walk extractor drifts; use the top-level boundary.
    render = _function_body_top_level(UI_JS, "function renderMessages")
    after_render = _function_body(UI_JS, "function _scrollAfterMessageRender")
    follow = _function_body(UI_JS, "function _followMessagesAfterDomReplace")
    capture = _function_body(UI_JS, "function _captureMessageScrollSnapshot")
    restore = _function_body(UI_JS, "function _restoreMessageScrollSnapshot")

    snapshot_idx = render.index("const scrollSnapshot=(preserveScroll||_messageUserUnpinned||_scrollPinned)?_captureMessageScrollSnapshot():null")
    inner_idx = render.index("const inner=$('msgInner')")
    final_scroll_idx = render.rindex("_scrollAfterMessageRender(preserveScroll, scrollSnapshot)")

    assert snapshot_idx < inner_idx < final_scroll_idx, (
        "renderMessages({preserveScroll:true}) must capture #messages.scrollTop before "
        "replacing transcript DOM, then pass that snapshot to the post-render scroll helper"
    )
    assert "if(!readerAwayFromBottom && !_messageUserUnpinned && _followMessagesAfterDomReplace()) return;" in after_render
    assert "_restoreMessageScrollSnapshot(scrollSnapshot);\n    _maybeShowNewMessageScrollCue(scrollSnapshot);" in after_render
    assert "_shouldFollowMessagesOnDomReplace()" in follow
    assert "scrollToBottom();" in follow
    assert "anchor:(typeof _captureMessageViewportAnchor==='function')?_captureMessageViewportAnchor():null" in capture
    assert "sessionIdx:Number.isFinite(sessionIdx)?sessionIdx:_messageSessionIndexForRawIdx(rawIdx)" in UI_JS
    assert "key:row&&row.dataset?String(row.dataset.messageAnchorKey||''):''" in UI_JS
    assert "row.dataset.sessionMsgIdx=_messageSessionIndexForRawIdx(rawIdx);" in UI_JS
    assert "seg.dataset.sessionMsgIdx=_messageSessionIndexForRawIdx(rawIdx);" in UI_JS
    assert "row.dataset.messageAnchorKey=_messageViewportAnchorKeyForMessage(m);" in UI_JS
    assert "seg.dataset.messageAnchorKey=_messageViewportAnchorKeyForMessage(m);" in UI_JS
    assert "container.querySelector(`[data-session-msg-idx=\"${sessionIdx}\"]`)" in UI_JS
    # Desktop scroll jump-back root fix: a stale content-derived anchor key must NOT
    # dead-end before the sessionIdx fallback (the old `if(!row&&anchorKey) return false;`
    # sat before sessionIdx was consulted, so a live-stream stale key could never reach
    # the session-index recovery and the caller fell back to an absolute jump). The
    # concede now requires BOTH key and sessionIdx lookups to have failed.
    assert "if(!row&&anchorKey) return false;" not in UI_JS
    assert "if(!row&&(anchorKey||hasSessionIdx)) return false;" in UI_JS
    assert "_restoreMessageViewportAnchor(snapshot.anchor,0)" in restore
    assert "if(!restoredViaAnchor){" in restore
    assert "el.scrollTop=Math.max(0,Math.min(Number(snapshot.top)||0,maxTop))" in restore
    assert "_programmaticScroll=true" in restore


def test_pinned_preserve_scroll_uses_bottom_distance_before_viewport_anchor():
    """Pinned/following streams must not remount an older viewport anchor.

    Live Worklog/activity rebuilds call the same snapshot helpers as reader
    preservation. For pinned followers, the stable invariant is tail-relative
    bottom distance, not the first visible row. Restoring the semantic anchor in
    that state can yank a long streaming transcript upward/topward.
    """
    helper = _function_body(UI_JS, "function _restorePinnedMessageScrollSnapshot")
    restore = _function_body(UI_JS, "function _restoreMessageScrollSnapshot")
    same_frame = _function_body(UI_JS, "function _restoreMessageScrollSnapshotSameFrame")

    assert "snapshot.pinned!==true||snapshot.userUnpinned===true" in helper
    # Hybrid restore contract (option C): a pinned follower restores its
    # BOTTOM-RELATIVE gap (maxTop - preBottom) against the NEW maxTop in the
    # mid-stream branch — the tail-relative invariant, not the viewport anchor.
    # The old explicit shrink detection (`if(el.scrollHeight < prevHeight)`) was
    # merged into this single mid-stream write: on a SHRINK — content above the
    # viewport settling, e.g. a tall tool row compacting — scrollHeight drops and
    # the browser clamps scrollTop down, stranding the pinned reader below the new
    # tail; this write re-anchors them to newMaxTop-preBottom in the same frame. On
    # a GROW it puts a pinned flush reader back at the tail the innerHTML wipe
    # clamped away, and the chase eases it toward the new tail between rebuilds.
    assert "const preBottom=Number(snapshot.bottom)||0;" in helper
    # Mid-stream is a two-branch write (staccato fix + monotonic tail floor):
    # CLAMPED (prevTop past the new effMaxTop — the innerHTML wipe collapsed
    # scrollHeight and the browser clamped the reader up): restore the
    # bottom-relative gap effMaxTop-preBottom against the tail floor. GREW (the
    # normal streaming case): leave scrollTop where it is and let the velocity
    # chase glide — hard-writing the gap on every chunk moves a flush reader in
    # discrete chunk-height steps (the residual staccato). effMaxTop is the
    # monotonic tail floor (max of current, snapshot, and remembered tail) so a
    # collapsed virtualized scrollHeight cannot teleport the reader to the top.
    assert "if(prevTop>effMaxTop){" in helper
    assert "el.scrollTop=Math.max(0,Math.min(effMaxTop-preBottom,effMaxTop));" in helper
    assert "el.scrollTop=Math.min(prevTop,effMaxTop);" in helper
    assert "const effMaxTop=Math.max(maxTop,snapMaxTop,tailFloor);" in helper
    # Pin state kept + near-bottom counter seeded so the first near-bottom scroll
    # event doesn't downgrade the pin.
    assert "_messageUserUnpinned=false;" in helper
    assert "_scrollPinned=true;" in helper
    assert "_nearBottomCount=2;" in helper

    regular_guard_idx = restore.index("_restorePinnedMessageScrollSnapshot(snapshot)")
    regular_anchor_idx = restore.index("_restoreMessageViewportAnchor(snapshot.anchor,0)")
    same_guard_idx = same_frame.index("_restorePinnedMessageScrollSnapshot(snapshot)")
    same_anchor_idx = same_frame.index("_restoreMessageViewportAnchor(snapshot.anchor,0)")

    assert regular_guard_idx < regular_anchor_idx
    assert same_guard_idx < same_anchor_idx


def test_same_session_reload_anchor_uses_absolute_session_message_index():
    assert "function _messageSessionIndexBase()" in UI_JS
    assert "return _messageSessionIndexBase()+n;" in UI_JS
    assert "return n-_messageSessionIndexBase();" in UI_JS
    assert "data-session-msg-idx" in UI_JS
    assert "data-message-anchor-key" in UI_JS
    assert "function _messageViewportAnchorKeyForMessage" in UI_JS
    assert "function _messageVisibleIndexForAnchorKey" in UI_JS
    assert "function _remountMessageViewportAnchor" in UI_JS
    assert "visibleKeyNode=anchorKey" in UI_JS
    assert "visIdx=anchorKey?_messageVisibleIndexForAnchorKey(anchorKey,visWithIdx):-1" in UI_JS
    assert "if(!restoredViaAnchor&&typeof _remountMessageViewportAnchor==='function'&&_remountMessageViewportAnchor(snapshot.anchor))" in UI_JS
    assert "const rawFromSession=_messageRawIdxForSessionIndex(sessionIdx);" in UI_JS


def test_refresh_session_updates_message_window_offset_before_rerender():
    refresh = _function_body(UI_JS, "function refreshSession")
    messages_idx = refresh.index("S.messages = data.session.messages || [];")
    truncated_idx = refresh.index("_messagesTruncated = !!data.session._messages_truncated;")
    offset_idx = refresh.index("_oldestIdx = data.session._messages_offset || 0;")
    render_idx = refresh.index("_renderMessagesWithScrollSnapshot();")

    assert messages_idx < truncated_idx < offset_idx < render_idx
