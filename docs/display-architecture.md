# WebUI Display Architecture

## Overview

The WebUI is a browser frontend for the Hermes agent, not the model itself. The runtime uses standard-library Python HTTP, JSON session persistence, deferred classic JavaScript and SSE:

```text
Browser (static/index.html + vanilla JS)
  -> server.py (ThreadingHTTPServer + auth/profile context)
  -> api/routes.py (flat HTTP dispatcher)
       -> api/models.py       durable sessions
       -> api/streaming.py   agent worker and SSE
       -> api/workspace.py   files/workspaces/terminals
```

The central invariant is: **server session state is durable truth; SSE events, live DOM rows and frontend state are ephemeral projections.**

### End-to-end turn flow

1. The browser sends `POST /api/chat/start`.
2. The route validates the session, profile, workspace and model context and starts local execution or a gateway adapter.
3. The server returns a `stream_id`; `api/streaming.py` runs the Hermes agent in a background thread.
4. The browser connects to `/api/chat/stream` and applies token/tool/reasoning events to the live UI.
5. Reconnects replay the run journal using the stream resume cursor.
6. `done`, `cancel` or error settles the turn and restores the durable session projection.

Sessions normally live in `~/.hermes/webui/sessions/<session_id>.json`, with an in-memory cache, atomic saves, metadata-only loading, bounded transcript windows and `state.db` reconciliation for CLI/imported sessions. `POST /api/chat` is a synchronous fallback not used by the frontend.

The steer lifecycle and scroll system below are the most complex parts; the durable-versus-ephemeral distinction is the key rule for maintaining them.

## Visual diagrams

![General WebUI architecture](architecture/webui-architecture.svg)

![Steer lifecycle + smooth scroll changes](architecture/webui-steer-scroll-changes.svg)

## Layers

### Backend (Python)

- `api/routes.py` — HTTP endpoints: `/api/session` (message list), `/api/sessions` (list), `/api/chat` (send), `/api/chat/steer` (mid-turn steer injection), `/api/session/delete-steer` (persist a steer deletion in `session.deleted_steers`), `/api/session/import-pending-steers` (convert only one explicitly owned current-stream pending occurrence; return `ambiguous` without mutation for multiple entries, missing ownership, or queue/stream drift), `/api/session/heartbeat` (persist the steer-test `processing_log`)
- `api/streaming.py` — SSE streaming, steer delivery to the agent, OOB marker unwrapping; emits `steer_delivered` (acceptance and post-append activation phases) and `pending_steer_leftover` (one per unhandled steer at terminal settlement)
- SQLite session store — messages persisted with `role`, `content`, `display_kind`, `display_content`, and `display_metadata`; steer rows store `steer_id` and `session_id` in `display_metadata` and are projected back as a complete pair on reads

### Frontend State (JS)

- `static/sessions.js` — loads a session, populates `S.messages` from `/api/session`
- `static/messages.js` — `send()`, done handler, steer lifecycle orchestration
- `static/commands.js` — steer engine: pending list, pending-area rendering, promotion, dedupe
- `static/ui.js` — render engine: builds DOM from `S.messages`, scroll management

### Global State

```javascript
S = {
  session: { session_id, title },
  messages: [...],        // message objects from the backend
  busy: false,            // true during streaming
  activeStreamId: null,
}
window._steerPending = []  // steers waiting in the composer
```

`S.messages` is the single source of truth for what's displayed. The render function reads it and builds DOM rows.

### Send ownership across awaits

`send()` captures the issuing session ID and owner snapshots for the transcript, model, workspace, and profile before any upload or paint await. After `_yieldToPaint()`, it rechecks whether that session is still on screen. If the reader switched chats, composer, provisional-row, cache, polling, and other pane writes are skipped; `INFLIGHT[activeSid]` and `POST /api/chat/start` still use the originating chat's messages and payload context. The post-start UI path applies the same ownership check again. Regression: `tests/test_issue9237_send_pane_owner.py::test_switch_during_paint_keeps_b_pane_and_owner_payload`.

## The Render Pipeline

```
renderMessages()  (ui.js)
  ↓
Build renderVisWithIdx = window of S.messages (last ~50, truncated by backend)
  ↓
For each message {m, rawIdx}:
  ├─ USER ROW (ui.js renderMessages(), user-row branch)
  │   1. Steer hiding: if steer matches a non-permanent entry in _steerPending
  │      → hide stream row (display:none)
  │      (steer only visible in composer until promoted)
  │   2. OOB marker stripping: [OUT-OF-BAND USER MESSAGE...] header/footer,
  │      {STEER_MARKER...} wrappers → clean text
  │   3. Strip attached-files marker, workspace prefix
  │   4. Steer separation: each activated steer keeps its own row and response boundary;
  │   5. Build msg-user-{rawIdx} div with body + footer
  │
  └─ ASSISTANT TURN (ui.js renderMessages(), assistant-turn branch)
      1. Create/reuse .assistant-turn container
      2. Build segments (text, tool cards, thinking)
      3. Append to container
  ↓
Scroll management (pinned/follow/chase)
```

#### Steer inline-row ownership

While a matching `[data-steer-inline]` box exists in either the current or preserved live turn, the persisted `S.messages` copy must remain hidden regardless of `S.busy`. A render can observe `busy=false` during a live-turn handoff; showing both copies then paints the saved row before the live turn for one frame and the inline box is restored afterward. Terminal settlement removes the inline boxes before rebuilding, so the persisted row takes over there. Cleanup requires the exact `sessionId:steerId` key and a matching `data-steer-stream-id` ownership guard; stream IDs are never substitutes for the composite key, and missing or ambiguous identity is preserved. Both inline-box creation paths tag that guard. Regression: `tests/test_steer_transient_order.py` and `tests/test_steer_cross_chat_cleanup.py`.

### Steer pending and permanent states

A pending steer appears immediately in `#steerPendingArea`, above the composer
textarea, and remains non-permanent while it is waiting for an agent handling
attempt. After the standalone row is appended and `_webui_steer_activated`
emits `phase='drain'`, that steer is promoted into the live transcript with its
inline box and response boundary; settlement leaves the durable displayed row.
At a WebUI final text response, a permitted follow-up call drains one ticketless
steer after the current answer, appends and activates its row, and continues the
loop; repeat until no ticketless steers remain. An unhandled steer returns through
`pending_steer_leftover` to the composer at terminal settlement. Short-lived in-flight race deletion markers expire after
30 seconds, while database-backed/server-confirmed deletion markers remain
authoritative for the page lifecycle. Regressions are in
`tests/test_steer_tombstone_ttl.py`, `tests/test_steer_transient_order.py`, and
`tests/test_steer_terminal_settlement.py`.

When a steer request captured an owner stream ID but the server rejects it with
`not_running` because that run is finalizing or has ended, the restored text stays
in the composer. `_trySteer` suppresses both the toast and recovery bar for this
late-run case; other fallback codes retain their existing recovery UI. If a newer
composer draft wins while the request is in flight, the newer textarea text is
preserved and the rejected original remains as a leftover pending row in the
composer pending area, editable and deletable without a toast or recovery bar.
If the user dismisses the optimistic row while the request is in flight, the
late response does not recreate it or clear its deletion tombstones. Regressions:
`tests/test_steer_terminal_settlement.py::test_finalizing_response_preserves_browser_live_stream_without_popup`,
`tests/test_steer_add_delete.py::test_late_rejection_keeps_original_pending_when_newer_draft_wins`,
and `tests/test_steer_add_delete.py::test_late_rejection_does_not_recreate_dismissed_steer`.

Durable `state.db` order, not wall-clock timestamp order, defines a steer's
response boundary during reconciliation. If a sidecar response and steer row have
sub-second timestamp skew, `_repair_steer_durable_order` moves an unambiguous
steer (or one shared-steer duplicate group) before its immediate next durable
non-tool row, processing durable rows from the end so adjacent steers retain
their SQLite order even when the response sorts first. Ambiguous duplicates and
tool-call/result blocks are left unchanged. Regressions:
`tests/test_steer_order_merge.py`, including
`test_adjacent_steers_keep_durable_order_when_response_is_first`.

Steer replay copies are identified by the composite `session_id:steer_id`
key, never by a bare `steer_id`, timestamp, or normalized text. Both halves must
be present; an unidentified row is preserved as ambiguous rather than matched by
its label. The append-only display merge and `Session.save` apply that composite
identity guard, so rows with different composite identities remain unchanged. The
existing deep-snapshot save guard runs first so concurrent alias appends retain
their current behavior. Regression: `tests/test_steer_duplicate_rows.py`.

### Steer-created live segments

At `steer_delivered` activation, any current segment with text or a rendered row is first materialized and synchronously flushed with `_flushPendingSegmentRender({force:true})`. This must happen before the inline box is appended and `_resetAssistantSegment()` sets `segmentStart` to the current `assistantText.length`: a token can arrive in the same event turn as the steer, and resetting first would cancel its deferred render and lose the pre-steer paragraph from both the live DOM and the anchor registry. The box then records the eagerly created fresh segment as `data-steer-segment-seq`; later response tokens fill that segment rather than waiting for a rebuild to create it. Regression: `tests/test_steer_transient_order.py::test_token_before_steer_is_not_lost_when_steer_precedes_render`.

Compact Worklog rendering must preserve this boundary. `_liveSteerCompactSections` divides scene rows by each box's `data-steer-order-index` and paints pre-steer rows into the original group and later rows into activity groups anchored to the fresh segment(s). These are intentional segment groups, not duplicates: rebuild retention and deduplication preserve them, while stale scene groups are removed. Transparent Stream continues to order rows and boxes directly by their order metadata. The no-steer path remains the original single-group renderer, and extracted-function harnesses use that fallback when the new helper is not declared. Regressions cover immediate insertion, compact and transparent ordering, two separate steer boundaries, transient rebuilds, idle handoff, and Cancel preservation in `tests/test_steer_transient_order.py`.

### Live tool-card status updates

In the live Worklog path, `appendLiveToolCard` keys completion by `data-live-tid` and must keep the existing `.tool-card-row` attached while it updates the card. Replacing that row with `replaceWith` detaches and reinserts the layout unit, producing a blank/redraw around `Reading a file` → `Read {n} files` and the other single-row `Running`/`Ran`/`Updated` transitions. Update the row's contents, dataset, attributes, and `_tcData` in place, preserve its open state, and return early when `_syncToolRowsContainer` already has the desired direct layout. For same-shaped card markup, `_refreshToolCardRowInPlace` reconciles text and attributes node-by-node instead of assigning the row's whole `innerHTML`; the legacy write remains only as a fallback for structural changes and extracted-function harnesses. The branch-level regression is `tests/test_live_tool_card_status_redraw.py`.

### Transparent-stream tool completion

`appendLiveToolCard` must not use `existing.replaceWith(replacement)` in the
transparent-stream branch. For same-shaped card markup it uses
`_refreshToolCardRowInPlace` to reconcile text and attributes node-by-node; the
legacy whole-row `innerHTML` write is only a fallback for structural changes and
extracted-function harnesses. It then updates dataset, attributes, and `_tcData`,
restores open state and detail mode, and rebinds controls. Regressions:
`tests/test_live_tool_card_status_redraw.py::test_transparent_tool_completion_updates_row_without_detaching_it`
and `test_transparent_live_completion_reconciles_before_legacy_html_fallback`.

### Compact anchor tool row identity

When `_renderAnchorSceneRowsIntoWorklog` receives the same keyed tool row with a
changed payload, refresh the existing row's dataset and `_tcData` in place and
preserve its open state. For same-shaped card markup, use
`_refreshToolCardRowInPlace` to update text and attributes node-by-node rather
than replacing the row's whole `innerHTML`; structural changes still use the
legacy fallback. Do not build a replacement and then detach the old row during
`_anchorScenePlaceChildren`. Mark the row set non-stable after an in-place
refresh so `_syncToolRowsContainer` still recalculates the group summary; rows
that are genuinely added, removed, reordered, or structurally changed still
follow the rebuild path. Regressions:
`tests/test_anchor_tool_status_reuse.py::test_compact_tool_status_update_reuses_row_without_detaching`
and `test_compact_anchor_status_update_reconciles_before_legacy_html_fallback`.

Unchanged prose in a live compact scene is also retained. The renderer stores
exact text and status on each prose node and reuses it only for `opts.live &&
!opts.settled`; changed text, status changes, and settled renders still use the
full build. This prevents a tool-only status update from detaching surrounding
prose. The first regression above covers both the tool row and prose identity.

### Live thinking row identity

`_renderAnchorSceneRowsIntoWorklog` must use the same stream scope for existing
DOM rows and incoming activity rows. A row carrying `data-anchor-stream-id`
must not miss the cache merely because the incoming key used an empty scope;
that forced detach/reappend on every reasoning delta and caused the up/down
vibration. Reuse compatible rows in place, refresh thinking text without
replacing the node, and never reuse a row explicitly owned by another stream.
Regression: `tests/test_issue5720_reasoning_owner.py::test_compact_reasoning_reuses_row_with_stream_attribute`.

### Same-session external refresh

`session-updated`, visibility, and focus recovery use `keepStaleUntilLoaded` so the
current `S.messages` and transcript remain mounted while the new transcript is
fetched. For a settled idle refresh, `renderMessages({_swapInPlace:true})` builds
the new rows in a detached container and `_commitMessageRenderSwap` replaces
`#msgInner` children once, before scroll restoration and post-processing. Normal
renders and live-turn preservation keep their existing paths; `poll` and
`idle-reconcile` do not enable this recovery mode.

Regression coverage: `tests/test_session_updated_atomic_swap.py`,
`tests/test_issue6999_session_updated_coalesce.py`, and
`tests/test_issue5177_hidden_tab_blank_gap.py`.

## The Steer Lifecycle

### State Machine

```
                    ┌──────────┐
         send steer │          │
         ──────────►│ PENDING  │◄── fresh attempt (session + steer_id)
                    │(composer)│
                    └────┬─────┘
                         │ backend persists
                         │ stream row created but HIDDEN
                         ▼
                    ┌──────────┐
  activation callback │          │
  ──────────────────►│PROMOTED  │
                    │(stream)  │
                    └──────────┘
                         │
                    one steer per activation;
                    adjacent steers stay separate
```

### Identity: durable dual key + session-scoped pending matching

**`steer_id` is unique only within one session; it is not a global identifier.**
Every cross-record identity, comparison, deletion marker, replay key, and DOM
identity must use **`session_id:steer_id`** (written `sessionId:steerId` in
JavaScript). A payload may carry `session_id` and `steer_id` as separate fields,
but the pair must be used together. If either half is missing, there is no valid
composite identity: preserve the row and do not fall back to text matching.

Fresh sends use UUID attempt IDs (with a random fallback) so independent tabs do
not allocate the same attempt ID from a shared counter. That does not make a bare
ID globally unique: legacy numeric IDs can restart at 1 in another session, and
fresh UUIDs still need their session context when records are compared. A pending
legacy entry is converted only when the browser and Agent each have one explicitly
owned current-stream occurrence; all other index/ownership shapes remain ambiguous
and unchanged. Handled transcript rows are not rewritten or matched through legacy text.

Every **fresh send** creates a new pending entry with its own attempt `steer_id`,
even when its normalized prompt text matches an earlier send. Acceptance and
drain notifications for that attempt are deduped by `sessionId:steerId`; they do
not create another pending row. Acceptance supplies the explicit ID and records it in
`session.steer_ids` (capped at 50). Settlement preserves an identity already present on the
durable row (`display_metadata.steer_id`); it never infers an ID from transcript text.
Durable deletion, settlement/replay matching, ordering, and pending-row hiding all require
the same composite identity. Identical text or a different row with a bare matching ID never
satisfies the lookup.

Inline DOM and stream ownership keys may additionally carry `streamId` for
cleanup, but `streamId` is not a substitute for the session half of steer
identity. Drain flags likewise use the composite session/steer key;
`_steerPendingList()` prunes flags when their matching pending entry is gone,
including reload, deletion, and other-tab delivery. `_reappendSteerIndicator`
applies the same ownership rule to cleanup: an owned entry removes only its own
session's flags. Regression:
`tests/test_steer_add_delete.py::test_leftover_cleanup_preserves_other_session_drain_flags`.
Runtime acceptance records are reset at each steer-hook installation so a cached
agent cannot reuse an old ID for a later same-text attempt; durable
`session.steer_ids` metadata is retained separately.
Same-text and cross-tab regression coverage includes
`test_fresh_steer_ids_are_unique_across_tabs`,
`test_same_text_steer_events_keep_attempt_ids`,
`test_pending_hiding_uses_row_attempt_id`,
`test_settlement_does_not_promote_wrong_same_text_attempt`,
`test_composite_drain_claims_only_matching_same_text_attempt`,
`test_failed_steer_removes_only_its_attempt`,
`test_unmatched_drain_id_flag_is_pruned_without_reusing_another_attempt`, and
`test_reinstall_does_not_reuse_an_old_same_text_acceptance_id`.

### Flow

1. **SEND (while busy)**
   - `messages.js:send()`: `_showSteerIndicator(...,{freshSend:true,sessionId:sid})` [IMMEDIATE]
     returns the new entry; `_trySteer(text, /*explicitSteer=*/false, attemptId)` [BACKGROUND]
     uses that ID and the captured session.
   - Fresh sends are independent attempts, including same-text sends. Acceptance
     notifications for the same attempt resolve by `sessionId:steerId`, not text.
   - The optimistic attempt is captured before attachment upload rewrites the
     payload with server paths; `/api/chat/steer` uses that same attempt ID.
   - Steer appears in composer's pending area (`#steerPendingArea`) immediately

2. **PENDING (in composer)**
   - `commands.js`: `_steerPendingList()` holds entries with `id`, `sessionId`, `text`,
     `streamId`, `segsAtDelivery`, `permanent`, and `leftover` (plus delivery state when accepted)
   - `_renderPendingSteerArea()` draws rows in `#steerPendingArea` (first child of `#composerBox`, above textarea)

3. **DELIVERY (backend)**
   - `/api/chat/steer` → `_enqueue_webui_steer(...)` → `agent.steer(text, steer_id=..., session_id=...)` → pending buffer
   - At the next tool-result boundary, the standalone steer row is appended with
     `display_kind='steer'` and the same `session_id`/`steer_id` metadata, then persisted;
     `_webui_steer_activated` emits the browser promotion signal with the matching session identity.

4. **STREAM ROW (hidden while pending)**
   - Next `/api/session` load includes the steer as a user row
   - `ui.js` render: require the row and pending entry to have the same complete
     `sessionId:steerId` pair. If either half is missing, preserve the row as
     ambiguous; never use normalized text as a substitute identity. A matching
     non-permanent entry hides the stream row (`display:none`).
   - Steer is ONLY visible in the composer

5. **PROMOTION (post-append activation; one steer per boundary)**
   - The backend emits `steer_delivered` at acceptance and at activation. Every
     acceptance emits phase='acceptance' and stays in the pending box. Acceptance
     is not processing.
   - The agent drains one buffered steer per handling opportunity. The WebUI drain
     hook is pass-through: a drain return value alone does not emit a stream event.
     After the agent appends the standalone steer row for the next response,
     `_webui_steer_activated` emits phase='drain' and promotes that one steer.
   - If no standalone row is appended, the steer is requeued and remains pending.
   - The activation handler appends a DOM inline box in the live turn and flags
     the entry in `window._steerDrainPromotedIds` using `sessionId:steerId`.
     An event without a complete pair is not promoted or matched by text.
   - `_reappendSteerIndicator()` promotes only entries flagged for that attempt
     AND rendered (`_steerIsRendered` or an inline box present). It marks
     `s.permanent = true` and removes the entry from the pending box.
   - On `done`, `_reappendSteerIndicator()` runs BEFORE the settle render so
     actual activation-flagged steers are promoted before the `isPending` hide guard
     can wipe them. It must not mark every remaining pending entry permanent.
   - On completion, cancel, or error, the backend uses the ticket-aware leftover
     drain when available and emits one `pending_steer_leftover` event per
     unhandled steer before the terminal event. Already promoted steers are not
     re-emitted; ticketed transfers remain buffered for their owning caller.
   - A browser `pending_steer_leftover` event carries `session_id`, `steer_id`, and `text`.
     The browser requires both identity halves and restores the exact text with
     `leftover:true`: it stays editable and deletable in the composer and is
     never auto-queued. Completion does not drain unhandled steers into the stream.
     Gateway terminal/status payloads use `pending_steer`, `pending_steer_session_id`,
     and `pending_steer_id`; the Gateway relay emits a browser event only when the
     complete pair matches its owning session. A text-only or incomplete Gateway
     payload is not relayed or resolved by text.

6. **STREAM DISPLAY**
   - User row renders with clean text (OOB markers stripped)
   - Each activated steer has its own visual row and response boundary. Adjacent
     steers do not combine from adjacency alone; related-steer classification is
     deferred, and no new object type is needed for the current behavior.

## The Scroll System

### DOM Structure

```
#messages              ← scroll container (overflow: hidden auto)
  #msgInner            ← content wrapper (overflow: visible)
    .msg-row           ← user message row
    .assistant-turn    ← assistant turn container
      .assistant-segment
      .tool-card
      .thinking-card
      .worklog

#composerWrap
  #composerBox
    #steerPendingArea  ← pending steers (first child, above textarea)
    #cmdDropdown
    #attachTray
    #msg               ← composer textarea
  #btnSend
```

### Scroll States

- `_scrollPinned` — reader at/near bottom, following stream
- `_messageUserUnpinned` — reader scrolled up, follow suspended
- `_nearBottomCount` — consecutive frames near bottom (re-pin trigger)

### Steer pin across composer reflow

A reader pinned when `steer_delivered` starts remains pinned through both
transcript growth and composer/pending-row layout changes. `static/messages.js`
captures the pre-delivery scroll snapshot and uses the canonical tail-snap path
after the deferred rebuild; manual input after that snapshot still takes over.
The `static/boot.js` composer observer handles either height direction, and
`static/ui.js` provides the deliberate Glide re-pin only for that observer;
other callers retain eased streaming follow. Both boundaries are required:
transcript-only growth has no composer resize, while pending-row/badge removal
can shrink the composer after the handler's correction. Regressions:
`tests/test_steer_composer_shrink_scroll_pin.py` (five real Playwright cases,
including unpinned and post-delivery manual-scroll controls).

### Live-anchor height guard

A rebuild's temporary `#msgInner` min-height is released in the first animation
frame, with the scroll snapshot restored in the same callback. The restore reads
the resulting layout before paint; no second-frame hold leaves a blank-height
paint or a stale chase target. Regression:
`tests/test_live_to_final_anchor_visible_order.py::test_live_anchor_height_guard_releases_in_first_frame`.

### Live append versus render-window expansion

`_restorePinnedMessageScrollSnapshot` treats large growth as render-window
expansion only when no live stream owns the viewport. During live streaming,
even an append larger than 200 px preserves the current position for the chase;
non-live expansion retains the bottom-relative tail correction. Regressions:
`tests/test_pinned_restore_stale_bottom_gap.py::test_large_live_append_preserves_position_instead_of_expansion_snap` and
`test_nonlive_expansion_keeps_tail_relative_correction`.

### Opt-in edge reveal for inline steers

`appendScrollContent` normally leaves an unpinned reader in place. The steer path's explicit `reveal:true` is the documented exception: after appending, it re-reads the current owner, element, reader intent, and geometry. Only a newly appended row that is partially visible at an edge and fits within the viewport receives the smallest same-frame edge correction, with `pin:false`. Tall rows, fully offscreen rows, Auto-follow off, and recent reader intent do not move. A content generation invalidates pre-reveal snapshot restores in both same-frame and tail-snap paths without changing reader pin state. Regressions: `tests/test_scroll_content_api.py::test_append_scroll_content_reveal_leaves_tall_row_position_unchanged`, `test_reveal_generation_and_restore_use_real_ownership`, and `test_snap_to_tail_skips_pre_reveal_snapshot_with_real_guard`.

### Pinned idle-render late layout

After a pinned, no-active-stream rebuild, `_scrollAfterMessageRender` arms the
existing `_settleMessageScrollToBottom(false,false)` observer for both the
near-tail snap and mid-glide restore. The settle's `chase:true` move preserves an
active glide, while later image/deferred-row growth continues to follow without
a hard snap. Regression:
`tests/test_wipe_rows0_streaming_unpinned_restore.py::test_pinned_idle_render_arms_late_layout_settle_without_losing_chase`.

### Android viewport anchor ownership

`_isTouchLikeMessageViewport` probes the resting stylesheet `overflow-anchor`
value when a realign has temporarily written inline `none`, then restores that
inline value synchronously. A CSS-declared `none` therefore disables the native
hold assumption on Android/coarse pointers, while an inline `none` over a resting
`auto` still counts as touch-like. Regression:
`tests/test_issue5637_stale_anchor_guard.py::test_predicate_false_on_android_css_none_even_with_inline_clobber`.

### Creep accumulator ownership

The live-stream creep reconciles `__smoothFollowPos` with an externally restored
`scrollTop` when drift exceeds browser rounding (`0.5 px`), preventing a stale
accumulator from undoing the restore. Smaller rounding-only differences preserve
the fractional accumulator. Regression:
`tests/test_streaming_vibration_clamp_recovery.py::test_creep_reconciles_external_restore_and_preserves_rounding_fraction`.

### Direction watchdog expiry and ownership

`_watchScrollDirection` uses the reader direction only while its timestamp is
inside `READER_DIRECTION_WINDOW_MS`; expired direction produces no warnings.
`_scrollDirWatchRAF` and `_scrollDirWatchActive` own the frame loop. Page exit
and hidden visibility cancel it; visible/page-show restarts it. Session switches
use `_restartScrollDirectionWatch` to cancel/reschedule the frame and clear
`_watchLastTop`, both diagnostic buffers, and their `window` references,
preventing cross-chat comparisons. Regressions:
`tests/test_reader_direction_gate.py::test_watchdog_expires_direction_and_resets_on_session_switch` and
`tests/test_scroll_direction_watchdog_lifecycle.py`.

### Manual-intent chase retry

When wheel, touch, or keyboard intent pauses `_smoothFollowBottom`, the chase is
stopped and a deduplicated retry is scheduled after the intent window. The retry
rechecks pin state, session/element ownership, still-recent intent, and
`_autoScrollFollow`; an explicit unpin suppresses it. A tap therefore cannot
leave a pinned reader stranded after release. Regression:
`tests/test_reader_direction_gate.py::test_touch_intent_stops_chase_then_schedules_guarded_retry`.

### Keyboard scroll ownership

Keyboard transcript scrolling is admitted only when `_isTranscriptScrollTarget`
accepts the key target in the key's direction. A nested tool/code pane that
consumes `PageUp`, arrows, Home, or Space must not cancel settle, stamp keyboard
or tail intent, capture re-pin authority, or unpin the transcript. Direction-aware
boundary chaining still allows a key that actually reaches the transcript to
retain its normal intent and unpin behavior. Regression:
`tests/test_issue4856_android_scroll_regression.py::test_nested_tool_key_up_does_not_unpin_transcript`.

### Smooth Chase (rAF loop)

```
dt = (ts - lastTs) / 1000; if non-finite or <= 0, use 1/60; cap dt at 0.1
diff = target - current
targetVel = diff * GLIDE_OMEGA
accel = (targetVel - velocity) * GLIDE_OMEGA
accel = clamp(accel, -accelCap, accelCap)       // gap-dependent cap
jerk = (accel - previousAccel) * GLIDE_OMEGA
jerk = clamp(jerk, -jerkCap, jerkCap)           // jerkCap = accelCap/GLIDE_ACCEL_RAMP
accel += jerk * dt
velocity += accel * dt
velocity = clamp(velocity, -GLIDE_MAX_VEL, GLIDE_MAX_VEL)
if diff >= 0: velocity = min(velocity, max(0, diff) / dt)
else:          velocity = max(velocity, diff / dt)
scrollTop = current + velocity * dt
```
The small-gap live-stream creep path uses its constant velocity instead; fixed-target
glides may move upward, while the live-tail chase never pulls backward.
Converges when the target/diff and velocity stability checks pass.

### Off-screen paragraph/toolcall blank-redraw regressions

Every actual viewport write in `_smoothFollowBottom` must refresh the shared
programmatic-scroll ownership timestamp. The real scroll listener is then driven
after each chase frame while three toolcall growth events arrive close together;
a chase event must not schedule a virtualized transcript rebuild after the initial
150 ms latch window. Regression:
`tests/test_latch_bypass_reader_intent.py::test_offscreen_paragraph_toolcall_burst_does_not_schedule_virtualized_redraw`.

The compact live-scene renderer has a separate blank-shell boundary: during an
empty tool gap it keeps previous scene rows and the turn's temporary footprint;
when real rows arrive, any shrink is transferred into an `aria-hidden`
off-screen sibling reserve immediately before the live turn. The reserve plus
the current turn floor preserves the old total footprint, preventing the browser
from clamping `scrollTop` upward while the normal downward chase can continue
as real rows grow. When a newly created live turn follows a prior turn removal,
a tail-floor spacer can sit between that reserve and the turn; the local lookup
skips those spacers only for the new turn so the orphan reserve is included in
the footprint and transferred into the new content. Existing-turn renders keep
the immediate-sibling behavior. Regression:
`tests/test_live_anchor_blank_shell_hold.py::test_shorter_rows_transfer_shrink_to_offscreen_reserve` and
`tests/browser_offscreen_toolcall_jump.py` (three cumulative bursts plus a
20-row expanded handoff: latest row fully visible, reserve reaches zero, content
bottom stays anchored, and no upward jump). A second painted regression,
`tests/browser_short_paragraph_reserve.py`, covers the spacer-separated orphan
reserve and verifies that the next short paragraph is fully visible promptly. These are behavioral regressions, not
visual closure; Joe's live observation remains required.

### Snapshot restore during live turns

In `_restorePinnedMessageScrollSnapshot`'s mid-stream GREW branch, never replay
an older `snapshot.top` above the current live `scrollTop`, even when the chase
is temporarily idle. This prevents an upward write followed by the next chase
write from reading as a damped bounce after a tool/search status settles. If the
live position is behind the snapshot, the existing downward correction remains
available. Regression:
`tests/test_reader_direction_gate.py::test_live_stream_idle_chase_does_not_replay_stale_snapshot_top`.

Post-layout recovery is scheduled only when the rebuild actually displaced the
viewport: the live top clamped below the pre-rebuild top, or the pre-rebuild top
is above the effective tail. Ordinary GREW growth leaves the current position to
the active chase instead of scheduling a second full-gap snap. Both recovery
callers use this displacement guard. Regression:
`tests/test_reader_direction_gate.py::test_restore_schedules_layout_recovery_only_for_displacement`.

### Done-Event Scroll

The render window stays **bounded** (default ~50) on `done` — completion
does NOT expand it to the full session (issue #8989; older messages load
only via the "Load earlier messages" button when the user scrolls up).

1. Promote only actual activation-flagged steers BEFORE the settle render
   (`_reappendSteerIndicator`). A leftover restored by `pending_steer_leftover`
   remains pending and deletable; `done` must never mark every remaining entry
   `permanent=true`.
2. Capture `_doneLiveScrollSnapshot` from the live DOM before inline-steer-box
   removal, keep-open arming, and the first settled render. Retain that snapshot
   through the collapse; do not recapture from the intermediate expanded-worklog
   DOM.
3. Render the settled transcript with the worklog kept open, then disarm keep-open
   and collapse the worklog in place.
4. Restore the retained snapshot through `_renderMessagesWithScrollSnapshot` for
   a fallback rebuild, or directly through `_restoreMessageScrollSnapshotSameFrame`
   for an in-place finalize. The render-window restoration runs afterward.
5. For a pinned follower, `_snapToTailIfPinned` synchronously cancels stale chase /
   settle animation frames and targets the established tail floor. An unpinned
   reader keeps their position; do not apply fraction or bottom-gap math to both
   pin states.

**Result:** The retained live snapshot avoids the old 575px jump-back to the
previous user prompt, while pinned followers finish at the current tail.

## Key Invariants

1. **Steer in ONE place** — composer while pending, stream after promotion. Never both.
2. **Steers show immediately** — optimistic render on enter, delivery in background.
3. **No duplicate attempts or notifications** — fresh sends get distinct
   session-scoped IDs; acceptance/drain notifications dedupe by the complete
   `sessionId:steerId` pair, never by bare ID or normalized text.
4. **Clean display** — OOB markers (header + footer + steer markers) stripped at render time.
5. **Adjacent steers stay separate** — no adjacency-based merge; related-steer classification is deferred.
6. **No done-jump** — retain the live snapshot through settlement/collapse;
   pinned readers use the synchronous tail snap, and unpinned readers keep their
   position.
7. **Steers never vanish — and never change sequence** — promotion is
   activation-gated by `window._steerDrainPromotedIds` using the complete
   `sessionId:steerId` pair, set by `_webui_steer_activated`, plus inline-box
   presence via `_steerInlineBoxPresent`; a leftover restored
   before `done` stays pending and deletable and is never blanket-promoted at settle.
8. **Render window** — backend caps message list (~50). Steers outside the window stay in composer until confirmed rendered.

## Common Mistakes to Avoid

### 1. Steer in Two Places

**Mistake:** Rendering the steer both in the composer (pending area) and in the stream (user row) simultaneously.

**Fix:** Hide a stream row only when its complete `sessionId:steerId` matches a
non-permanent entry in `_steerPending`. Do not match by normalized text or
`display_kind` alone; a row missing either identity half remains ambiguous and visible.

### 2. Steer Doubling

**Mistake:** Calling `_showSteerIndicator` twice for the same attempt (once optimistically, once by an acceptance/drain notification).

**Fix:** Fresh sends use `{freshSend:true}` and receive distinct IDs. Acceptance
and drain notifications resolve the existing entry by the complete
`sessionId:steerId` pair instead of pushing another row; normalized text is not
an identity fallback after pending-legacy conversion.

### 3. OOB Marker Leaking

**Mistake:** The raw `[OUT-OF-BAND USER MESSAGE ...]` wrapper showing in the stream instead of the clean steer text.

**Fix:** Strip OOB markers at render time (header, footer, steer markers) in the user row rendering path.

### 4. Done-Event Jump-Back

**Mistake:** Recapturing from the intermediate expanded-worklog DOM, or applying
stale fraction/bottom-gap math after the collapse, can restore the wrong
position and produce the 575px jump-back to the previous user prompt.

**Fix:** Capture the live snapshot before the first settled render and before
keep-open/collapse, retain it through the collapse, and restore through the
snapshot path. Do not recapture from the intermediate expanded-worklog DOM or
apply one fraction/gap formula to both pin states.

### 5. Steer Disappearing

**Mistake:** Promoting a steer from the composer to the stream without confirming it's actually rendered in `S.messages`.

**Fix:** Promotion is activation-gated: `_reappendSteerIndicator` promotes only
entries flagged by `_webui_steer_activated` in `window._steerDrainPromotedIds`
using `sessionId:steerId`, and confirmed present for that same composite attempt
(`_steerIsRendered` or `_steerInlineBoxPresent`). A
`pending_steer_leftover` restored before `done` remains editable and is excluded
from settle promotion; never mark all pending entries permanent.

### 6. Adjacent Steers Combining

**Mistake:** Merging adjacent steers from adjacency alone or hiding the previous row.

**Fix:** Keep each activated steer as its own row and response boundary. Relatedness
classification is deferred; do not combine unrelated topics or add a new object type.

## Testing

Tests live in:
- `tests/test_real_steer.py` — steer delivery, persistence, display_kind
- `tests/test_gateway_steer_uncertain_leftover.py` — leftover preserves editable composer text and drafts
- `tests/test_gateway_steer_owner_draft_retire.py` — session ownership and leftover draft lifecycle
- `tests/test_steer_active_run_identity.py` — steer delivery to the active run
- `tests/test_steer_cancel_ordering.py` — steer cancellation ordering
- `tests/test_steer_terminal_settlement.py` — steer terminal settlement
- `tests/test_steer_combine.py` — one-at-a-time separation of adjacent steers
- `tests/test_steer_sequence_pending_until_drain.py` — no drain-time promotion
- `tests/test_steer_worker_boundaries.py` — steer worker boundaries
- `tests/test_steer_composite_identity.py` — session-scoped identity and pending import
- `tests/test_steer_transient_order.py` — composite same-text attempt behavior
- `tests/test_pinned_restore_stale_bottom_gap.py` — hybrid pinned restore
- `tests/test_issue3319_pinned_scroll_jump.py` — pinned scroll jump
- `tests/test_jump_to_answer_scroll_settle.py` — jump-to-answer scroll settle

The complete scroll regression set and manual checklist are in
`architecture/transcript-auto-follow-scroll.md`. Run the affected files with
`./scripts/test.sh` and an isolated writable `HERMES_WEBUI_TEST_STATE_DIR`;
set `HERMES_WEBUI_TEST_PYTHON` to a supported Python 3.11–3.13 interpreter if
the runner cannot find one. The exact test count depends on the selected files.

## Commit History

Recent commits (steer/scroll work):
- `dc5e249c4` — hide ALL user rows matching pending steers, not just display_kind='steer'
- `6c68b53ce` — hide stream rows while steer is pending in composer
- `6134b24bd` — dedupe pending steers — prevent double-display
- `fde9f400b` — strip OOB marker header AND footer from user row display
- `d156344c3` — show steer in composer immediately on enter, not after network round-trip
- `92ec67e52` — historical adjacent-steer combining commit; superseded by the current one-at-a-time contract
- `c7304b997` — eliminate done-event jump-back, airtight steer lifecycle, marker-aware display_kind
- `9f7404b9b` — eliminate done-event jump-back and stuck busy composer button
- `b7a5cb7c7` — eliminate jump-back-to-old-lines on steer processing