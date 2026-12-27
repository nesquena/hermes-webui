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

- `api/routes.py` — HTTP endpoints: `/api/session` (message list), `/api/sessions` (list), `/api/chat` (send), `/api/chat/steer` (mid-turn steer injection), `/api/session/delete-steer` (persist a steer deletion in `session.deleted_steers`), `/api/session/heartbeat` (persist the steer-test `processing_log`)
- `api/streaming.py` — SSE streaming, steer delivery to the agent, OOB marker unwrapping; emits `steer_delivered` (acceptance and drain phases) and `pending_steer_leftover` (per steer on cancel/error)
- SQLite session store — messages persisted with `role`, `content`, `display_kind`, `display_content`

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

## The Render Pipeline

```
renderMessages()  (ui.js)
  ↓
Build renderVisWithIdx = window of S.messages (last ~50, truncated by backend)
  ↓
For each message {m, rawIdx}:
  ├─ USER ROW (ui.js:23383+)
  │   1. Steer hiding: if steer matches a non-permanent entry in _steerPending
  │      → hide stream row (display:none)
  │      (steer only visible in composer until promoted)
  │   2. OOB marker stripping: [OUT-OF-BAND USER MESSAGE...] header/footer,
  │      {STEER_MARKER...} wrappers → clean text
  │   3. Strip attached-files marker, workspace prefix
  │   4. Steer combining: if previous row was also a steer →
  │      merge texts (prevText + '\n' + curText), hide previous row
  │   5. Build msg-user-{rawIdx} div with body + footer
  │
  └─ ASSISTANT TURN (ui.js:23412+)
      1. Create/reuse .assistant-turn container
      2. Build segments (text, tool cards, thinking)
      3. Append to container
  ↓
Scroll management (pinned/follow/chase)
```

### Live tool-card status updates

In the live Worklog path, `appendLiveToolCard` keys completion by `data-live-tid` and must keep the existing `.tool-card-row` attached while it updates the card. Replacing that row with `replaceWith` detaches and reinserts the layout unit, producing a blank/redraw around `Reading a file` → `Read {n} files` and the other single-row `Running`/`Ran`/`Updated` transitions. Update the row's contents, dataset, attributes, and `_tcData` in place, preserve its open state, and return early when `_syncToolRowsContainer` already has the desired direct layout. The branch-level regression is `tests/test_live_tool_card_status_redraw.py`.

## The Steer Lifecycle

### State Machine

```
                    ┌──────────┐
         send steer │          │
         ──────────►│ PENDING  │◄── dedupe (same session + text)
                    │(composer)│
                    └────┬─────┘
                         │ backend persists
                         │ stream row created but HIDDEN
                         ▼
                    ┌──────────┐
         done event │          │
         ──────────►│PROMOTED  │
                    │(stream)  │
                    └──────────┘
                         │
                    adjacent steers combine
                    into one visual row
```

### Identity: durable dual key + session-scoped pending matching

Every steer carries a `steer_id` — a **simple per-session integer starting at
1** (`window._steerSeqBySid[sid]`), generated at `_showSteerIndicator`. The
backend records it on acceptance (`session.steer_ids`, capped at 50) and the
settlement merge stamps it once onto the persisted steer row. Where an ID is
available, durable deletion and ID-aware settlement matching use the **dual
primary key `sessionId:steerId`**.

Pending UI matching is intentionally different. Before acceptance, pending
entries and drain events are correlated by `sessionId` plus a normalized text
head. `_steerIsRendered` and `_steerInlineBoxPresent` perform text-head checks
against the current visible session, while `_steerDrainPromoted` includes
`sessionId` in its key; none requires a `steer_id`. Legacy rows without an ID
use the same text-head fallback for display/settlement.

Why the session half matters: a `steer_id` alone must never match across
chats, and text alone is not sufficient either. Each session can safely index
its own steers starting at 1, and two chats can hold identical steer text
(e.g. "continue"). Session scoping makes delete, promotion, and pending dedupe
isolated by construction; the dual ID key remains the durable identity when it
is available.

### Flow

1. **SEND (while busy)**
   - `messages.js:1780`: `_showSteerIndicator(text)` [IMMEDIATE] + `_trySteer(text)` [BACKGROUND]
   - Dedupe: if same text already pending, second call is no-op
   - Steer appears in composer's pending area (`#steerPendingArea`) immediately

2. **PENDING (in composer)**
   - `commands.js`: `_steerPendingList()` holds `{id, text, segsAtDelivery, permanent}`
   - `_renderPendingSteerArea()` draws rows in `#steerPendingArea` (first child of `#composerBox`, above textarea)

3. **DELIVERY (backend)**
   - `/api/chat/steer` → `agent.steer(text)` → `_pending_steer` buffer
   - At next tool-result boundary → `steer_user_row(text)` appended to conversation with `display_kind='steer'` → persisted to session store

4. **STREAM ROW (hidden while pending)**
   - Next `/api/session` load includes the steer as a user row
   - `ui.js` render: if a steer in the current session matches a non-permanent
    entry in `_steerPending` by normalized text head → hide stream row
    (`display:none`)
   - Steer is ONLY visible in the composer

5. **PROMOTION (drain, not done)**
   - The backend emits `steer_delivered` at acceptance and at drain. The
     FIRST acceptance in a drain cycle emits phase='drain' and promotes
     immediately (one at a time); subsequent acceptances emit
     phase='acceptance' and stay in the pending box. Promotion is
     ONE PER DRAIN BOUNDARY by design (Joe, 2026-12-22: each steer gets
     its own turn, with prompt output between steers, not merged into
     one prompt). A steer accepted alongside others (e.g. C after A and
     B) waits for the NEXT boundary or the successful settle, which
     drains everything. The drain wrap resets the first-acceptance flag,
     so each boundary cycle promotes exactly one steer immediately.
   - The drain handler appends a DOM inline box in the live turn and flags
     the entry in `window._steerDrainPromoted`.
   - `_reappendSteerIndicator()` promotes only entries flagged in
     `window._steerDrainPromoted` AND rendered (`_steerIsRendered` or an
     inline box present). It marks `s.permanent = true` and removes the entry
     from the pending box.
   - On `done`, `_reappendSteerIndicator()` runs BEFORE the settle render so
     actual drain-flagged steers are promoted before the `isPending` hide guard
     can wipe them. It must not mark every remaining pending entry permanent.
   - A `pending_steer_leftover` event restores the exact text with
     `leftover:true`: it stays editable and deletable in the composer and is
     never auto-queued. On cancel/error, the backend emits one event per
     unprocessed steer.

6. **STREAM DISPLAY**
   - User row renders with clean text (OOB markers stripped)
   - Adjacent steers combine into one visual row (render: `static/ui.js`
     joins consecutive steer rows with `steerCombineText` and hides the
     previous row)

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

### Smooth Chase (rAF loop)

```
omega = 2              — velocity constant
maxAccel = 200         — inertia cap (prevents instant snap on big dumps)
Each frame:
  vel += (target - current) * omega
  vel = clamp(vel, -maxAccel, maxAccel)
  scrollTop += vel
Converges when |diff| <= 1 and |vel| < 1
```

### Done-Event Scroll

The render window stays **bounded** (default ~50) on `done` — completion
does NOT expand it to the full session (issue #8989; older messages load
only via the "Load earlier messages" button when the user scrolls up).

1. Promote only actual drain-flagged steers BEFORE the settle render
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
3. **No duplicates** — dedupe by session-scoped, case-insensitive, trimmed text
   in the pending list.
4. **Clean display** — OOB markers (header + footer + steer markers) stripped at render time.
5. **Adjacent steers combine** — `prevText + '\n' + curText` into one row, previous hidden.
6. **No done-jump** — retain the live snapshot through settlement/collapse;
   pinned readers use the synchronous tail snap, and unpinned readers keep their
   position.
7. **Steers never vanish — and never change sequence** — promotion is
   drain-gated (`window._steerDrainPromoted`, plus inline-box presence via
   `_steerInlineBoxPresent`); a leftover restored before `done` stays pending
   and deletable and is never blanket-promoted at settle.
8. **Render window** — backend caps message list (~50). Steers outside the window stay in composer until confirmed rendered.

## Common Mistakes to Avoid

### 1. Steer in Two Places

**Mistake:** Rendering the steer both in the composer (pending area) and in the stream (user row) simultaneously.

**Fix:** Hide stream rows while the steer is pending. Check ALL user rows against `_steerPending`, not just rows with `display_kind='steer'`.

### 2. Steer Doubling

**Mistake:** Calling `_showSteerIndicator` twice for the same steer (once optimistically, once by `_trySteer`'s success path).

**Fix:** Dedupe in `_showSteerIndicator` — if a non-permanent steer in the same
session with the same normalized text is already pending, return without pushing.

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

**Fix:** Promotion is drain-gated: `_reappendSteerIndicator` promotes only
entries flagged by the drain (`window._steerDrainPromoted`) and confirmed
present (`_steerIsRendered` or `_steerInlineBoxPresent`). A
`pending_steer_leftover` restored before `done` remains editable and is excluded
from settle promotion; never mark all pending entries permanent.

### 6. Adjacent Steers Not Combining

**Mistake:** Rendering adjacent steers as separate rows instead of combining them into one visual row.

**Fix:** In the user row rendering path, if the previous rendered row was also a steer, merge texts (`prevText + '\n' + curText`) and hide the previous row.

## Testing

Tests live in:
- `tests/test_real_steer.py` — steer delivery, persistence, display_kind
- `tests/test_gateway_steer_uncertain_leftover.py` — leftover preserves editable composer text and drafts
- `tests/test_gateway_steer_owner_draft_retire.py` — session ownership and leftover draft lifecycle
- `tests/test_steer_active_run_identity.py` — steer delivery to the active run
- `tests/test_steer_cancel_ordering.py` — steer cancellation ordering
- `tests/test_steer_terminal_settlement.py` — steer terminal settlement
- `tests/test_steer_worker_boundaries.py` — steer worker boundaries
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
- `92ec67e52` — simplify: combine all adjacent steers into one row — no topic analysis
- `c7304b997` — eliminate done-event jump-back, airtight steer lifecycle, marker-aware display_kind
- `9f7404b9b` — eliminate done-event jump-back and stuck busy composer button
- `b7a5cb7c7` — eliminate jump-back-to-old-lines on steer processing