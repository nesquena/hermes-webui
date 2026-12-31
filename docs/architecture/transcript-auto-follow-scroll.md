# Transcript Auto-Follow Scroll Contract

- **Status:** Implemented
- **Applies to:** `static/ui.js` scroll-follow state machine, `static/style.css`
  `.messages` scroller, and the queued live-render restore paths.
- **Regression coverage:** `tests/test_basic_composer_flow.py`,
  `tests/test_reader_direction_gate.py`,
  `tests/test_streaming_vibration_clamp_recovery.py`,
  `tests/test_fast_stream_shrink_clamp_unpin.py`,
  `tests/test_issue5637_stale_anchor_guard.py`,
  `tests/test_issue3319_pinned_scroll_jump.py`,
  `tests/test_pinned_restore_stale_bottom_gap.py`,
  `tests/test_scroll_collapse_clamp_keeps_follow.py`,
  `tests/test_2111_ios_pwa_bottom_scroll_stutter.py`, and
  `tests/test_mobile_layout.py`.

This document is the authority for how the transcript decides to stay glued to
the live tail, when reader input releases that glue, and how a reader regains
it. The scroll listener, the settle writer, and the queued live-render restore
all consult this same state, so a change here must keep all three consistent.

## CRITICAL: never assume scroll state survives an event boundary

Scroll state is **not a stable snapshot across event-changing boundaries**.
Tool-call events, DOM renders, scroll events, ResizeObserver notifications,
`requestAnimationFrame`, `setTimeout`, and `await` can all allow another callback
to run before a deferred scroll operation resumes.

After every such boundary, re-read the current `#messages` state from scratch
before deciding or writing: `scrollTop`, `scrollHeight`, `clientHeight`, pin/unpin
flags, and scroll ownership/generation state. Values captured before the boundary
are historical input only; do not reuse them as if they were still current.

Do not add a wait or mutex to preserve an old snapshot. Keep the variables
consistent so the next party can read fresh state and act on it. Any change to
scrolling or tool-call/render event handling must preserve this rule.

## State model

Three pieces of state own the outcome, all inside `static/ui.js`:

- `_scrollPinned` — the live-tail follow latch. While true, streamed writes arm
  or continue a gradual chase toward the live tail; they do not re-anchor the
  viewport on every write. Ordinary growth is left to the active chase, while
  displaced or clamped rebuilds still schedule post-layout recovery.
- `_messageUserUnpinned` — the sticky reader-takeover flag. Reader input sets
  it; only a genuine return to the tail (or the bottom jump control) clears it.
- `_messageScrollInputGeneration` — a monotonic ownership token bumped by every
  real reader input (wheel, touch, keyboard, scrollbar drag). Delayed restores
  compare their captured generation against it to distinguish "input happened
  after the snapshot" from "input merely happened recently". The wheel/touch
  bump additionally requires the event to target the transcript scroll surface
  (see the capture rule below) so input consumed by a nested scroll surface
  never becomes transcript re-pin authority.

## Input-tail capture and reader-resume re-pinning (catch-tail contract)

During a fast stream (200+ tok/s) the true bottom moves DOWN between the
reader's wheel event and the scroll handler running. Distance measured against
the freshly-grown `scrollHeight` chronically reads far from the tail, so an
unpinned reader chasing the tail could never satisfy a "reach bottom" re-pin
gate.

The contract that closes that race:

1. **Capture at input.** Every real reader input captures the tail height at
   the moment of the event (`_captureMessageScrollInputTail`), BEFORE the
   browser applies that input, and stamps it with the input generation. Event
   values are the only authority for "the tail the reader was aiming at";
   `scrollHeight` observed later by a scroll callback is not, because streaming
   can add arbitrary height between the event and the callback. The capture
   fires only when the input actually targets the transcript scroll surface:
   wheel/touch events aimed at a nested scroll surface (tool output pane, code
   block, approval command view) are consumed by that surface — they never move
   the transcript — so they must not mint re-pin authority
   (`_isTranscriptScrollTarget` walks the target's ancestor chain; any vertical
   scroller between the target and `.messages` consumes the gesture). The one
   exception is boundary chaining: a nested scroller pinned at the boundary in
   the gesture's direction (deltaY>0 wheel at the pane's bottom edge, or a
   dy<0 touchmove — finger moving up — there) cannot scroll that pane, so the
   browser passes the gesture on to the transcript itself and the capture
   survives unless the nested pane sets `overscroll-behavior-y: contain` or
   `none` (both block chaining even at the boundary). The opposite direction
   still consumes (the pane can scroll that way), and the keyboard path passes
   an explicit direction (`keyDir`, `-1` for PageUp/ArrowUp/Home/Shift+Space,
   else `+1`) so its boundary chaining is evaluated with the key's real
   direction. The transcript's own scrollbar is exempt from the nested check
   because it belongs to `.messages`. The keydown path applies the check to the
   focused element, falling back to `.messages` itself when focus is outside
   the transcript (for example on `<body>` with the pointer over it).
2. **Consume once.** Each captured input tail authorizes exactly one scroll
   event (`_messageScrollInputTailConsumedGeneration`). A later programmatic or
   layout scroll cannot reuse stale authority — this is what prevents the
   false re-pins that earlier per-callback-height versions reintroduced.
3. **Arrive → re-pin.** If a downward scroll carries the viewport to within
   80px of the INPUT-CAPTURED tail, that arrival is decisive re-pin intent: the
   reader re-pins immediately (no debounce — at fast stream rates a second
   qualifying event may never come). The settle/chase path then follows the tail
   gradually rather than hard-snapping on every streamed write.
4. **Resume auto-follow.** Re-pinning clears `_messageUserUnpinned` and sets
   `_scrollPinned=true`, so the next streamed write follows again. A reader who
   does not reach the captured tail stays unpinned; proximity inside the
   ~250px near-bottom band alone never re-pins (the #4295 invariant).
5. **Reader input wins over queued restores.** A queued live-render restore
   (rAF after an activity-scene rebuild) re-checks the input generation at rAF
   time. If the reader provided input between capture and frame, the restore
   abandons the stale snapshot instead of writing it — real input outranks the
   captured tail position.

The surrounding restore path first rejects snapshots whose input generation is
stale. The pinned restore helper then has an explicit hybrid contract:

1. **Reader intent wins.** An explicit unpin or a recent upward reader scroll
   preserves the current position and leaves the reader unpinned; an older
   pinned snapshot must not overwrite that intent.
2. **Establish a safe tail floor.** `effMaxTop` is the maximum of the
   post-rebuild `maxTop`, the snapshot's recorded tail, and the session-scoped
   remembered tail floor. This prevents a collapsed virtualized `scrollHeight`
   read from teleporting the reader to the top or oscillating with layout
   measurement.
3. **MID-STREAM** (an active chase or a live turn): preserve smooth motion for
   the normal GREW case. With an active chase, retain the live position; without
   one, retain the captured `top`, bounded by `effMaxTop`, and let the chase
   glide. Do not snap every rebuild to `effMaxTop`, which defeats the glide.
   For a CLAMPED/SHRINK or large render-window expansion, restore a
   tail-relative position instead: near-tail readers (`preBottom <= 120`) go to
   `effMaxTop`, while readers farther behind use `effMaxTop - preBottom`.
4. **COLD** (no active chase and no live turn): target `effMaxTop` exactly via
   `_smoothFollowBottom`, with the `scrollTop` fallback. This avoids restoring
   a stale pre-rebuild bottom gap and the completion bounce.
5. **Post-layout correction:** `_reapplyBottomRelativeScrollAfterLayout`
   corrects only a reader still more than 200px below the bottom-relative
   target. It must not pull an already-gliding reader upward.

## Why the transcript scroller suppresses elastic overscroll

`.messages` sets `overscroll-behavior-y: none` rather than `contain`:

- `contain` prevents scroll chaining but deliberately keeps the platform's
  elastic overscroll effect at the boundary.
- While live-tail follow is active, the chase and restore writers move the
  viewport as content grows instead of hard-writing the bottom on every streamed
  update; that gradual motion avoids repeatedly cancelling and restarting the
  platform's elastic transform, which reads as a bottom-edge vibration on touch
  devices during streaming.
- `none` preserves the isolated scroll surface (gestures still do not chain
  into the app body) while also suppressing the boundary effect, so the follow
  writer and the platform rubber-band never fight for the same pixels.

This only applies to the transcript scroller. Other scroll surfaces (session
list, clarify card, kanban columns) keep `contain`/default because nothing
writes to them continuously.

## SSE recovery ownership

`_wireSSE` attaches `__streamScrollOwner` to each source with its session ID,
load generation, stream ID, and source identity before any event callback or
recovery await. `_handleStreamError` uses that token when deciding whether its
post-recovery `_moveMessages()` is allowed. It captures the transcript, container,
reader-input, and jump generations after its own error-marker mutation, then
revalidates them and reads sticky follower intent immediately before movement.
The resulting full owner and closure-aware validator are also checked by Glide's deferred retries. A
same-session reload, replacement stream/container/transcript, or newer reader
action suppresses only the stale re-follow; terminal error finalization still runs.

## History-load continuation ownership

`_loadOlderMessages` captures the session ID, `_loadSessionGeneration`,
`_messagesGeneration`, the current `S.messages` array, `_messageScrollInputGeneration`,
and `_messageJumpScrollGeneration` before its first await. After every await it
revalidates the session/load generation, transcript generation, and array identity
before replacing the transcript. After its own replacement it establishes a scroll
owner containing the current container, array identity/length/tail, and reader/jump
generations. The post-render viewport restore, final unpin, and deferred rAF cleanup
all revalidate that owner immediately before writing. A new reader input, a newer
jump, a same-session reload, a replacement container, or a replacement transcript
makes the continuation skip those writes rather than overwrite the newer state.
Reader input does not discard the fetched page itself; it only revokes the stale
scroll continuation.

## Glide content-append API

`appendScrollContent(target, node, opts)` is the first caller-facing content-addition API. It requires `opts.owner` with at least `{sessionId, loadGeneration}`, captured before any await. Immediately before appending, it validates the current `S.session.session_id` and `_loadSessionGeneration`, and rejects a missing/stale owner or a detached/non-transcript target. It then appends one node synchronously and re-reads current `#messages` pin/unpin, Auto-follow, and reader-intent state. If following is allowed, it delegates to `_moveMessages` with fresh post-append geometry, `pin:false`, and the same owner, so it does not re-pin or clear reader intent; Auto-follow off, an unpinned reader, or recent reader input leaves the reader's position unchanged for ordinary appends while the node is still appended. The explicit `reveal:true` option is a documented exception for a newly appended row that is partially visible at an edge and fits within the viewport: it makes only the minimal same-frame edge correction with `pin:false`. Fully offscreen rows, rows taller than the viewport, and recent reader intent remain unchanged. A content-generation token invalidates pre-reveal snapshot restores without changing reader pin state. Deferred movement remains owned by `_moveMessages` and, for chases, `_smoothFollowBottom`: each retry re-reads ownership, current element, geometry, pin state, and intent before writing. `_smoothFollowBottom` fails closed for unknown session/DOM identity; ownerless legacy calls are allowed only with a known current session and matching current `#messages`. `_followMessagesAfterDomReplace` and the cold pinned-snapshot restore forward `{sessionId, loadGeneration, container}` plus a validator. Callers must not duplicate those writes. `_scheduleBottomRecheck` accepts the same optional owner/validator and revalidates them at scheduling and every timer tick. Ownerless legacy rechecks are allowed only when the current session ID is nonempty and the current `#messages` element matches; missing or empty identity fails closed. A supplied owner with an empty session or null load generation is rejected before any custom validator runs.

The `steer_delivered` path uses `appendScrollContent` for inline steer rows and passes the same owner to `_moveMessages` for deferred tail following. Its fallback uses `{pin:false, owner}`; the pinned-snapshot correction uses `{asBottom:true, instant:true, pin:true, owner, ownerIsCurrent}` as described below. Inline steer appends opt into `reveal:true` only for a partially visible edge row that fits; tall rows and fully offscreen rows stay untouched. `_showSteerRecovery` receives the owner captured when `_trySteer` starts. Inline append/reveal decisions re-read current element, ownership, pin/intent, and near-bottom geometry. The deferred pinned-tail recheck is the deliberate exception: it uses `_wasPinned` and `_steerScrollSnapshot` captured before any steer mutation, then revalidates ownership, source/stream identity, and newer reader input before snapping to the real tail. If no snapshot exists, it re-reads current pin/near-bottom state and uses a chase without re-pinning. The deferred steer recheck also carries a fresh session/stream/source validator.

## Message-pane listener ownership

The native `#messages` scroll listener captures the session ID, load generation, transcript generation, container, reader-input generation, and jump generation at each scroll event, before scheduling its rAF. The deferred callback revalidates that owner and the current `#messages` element before pin/unpin, geometry, cue, and history-prefetch work. Missing DOM, an empty session ID, or a null load generation fails closed rather than bypassing ownership validation. Its bottom-follow calls pass the same owner and validator through the optional `_setMessageScrollToBottom(instant, owner, validateOwner)` parameters into Glide, so later chase/recheck retries cannot outlive the listener's ownership. Other callers remain ownerless legacy calls with their existing behavior. Regression: `tests/test_message_scroll_listener_owner.py`.

## Bottom-settle ownership

`_settleMessageScrollToBottom` captures the same session/load/transcript/container/reader/jump owner before creating its `ResizeObserver`. Its shared `canWrite` guard revalidates that owner in addition to the current element, pin state, Auto-follow setting, and reader intent. The observer rAF, 300ms quiet timer, and 2s final fallback all use that guard; their deferred movement forwards the owner and validator through the optional `_setMessageScrollToBottom` and `jumpToBottom` parameters into Glide. An empty captured session ID or null load generation fails closed rather than being treated as a valid ownerless call. Valid ownerless legacy movement elsewhere retains its prior behavior only when current session and DOM identity are known.

## Manual verification checklist

Desktop, narrow/mobile width, and long streaming content per the UI/UX guide:

1. Start a long streaming response on desktop: the tail stays glued; wheel up
   (any amount, even a small trackpad gesture) releases follow immediately.
2. While unpinned mid-stream, wheel down toward the tail: arriving within a
   small distance of the tail you were aiming at re-pins and follows again.
3. Same on a narrow/mobile viewport with touch: swipe up releases, swipe down
   to the tail re-pins, and there is no bottom-edge vibration while pinned
   during streaming (the overscroll suppression above).
4. During a live stream, open a jump/queue/compression card that shrinks or
   grows the transcript while pinned: no up-then-snap bounce.
5. While unpinned mid-stream, wheel inside a nested scrollable pane (tool
   output, code block, approval command view) and then let the stream grow the
   transcript: the reader must NOT be yanked back to the tail — input consumed
   by a nested surface leaves no re-pin authority. Wheeling over a bare
   transcript message still enables a catch-tail re-pin.
6. While unpinned mid-stream, wheel DOWN over a nested pane that is already
   scrolled to its bottom edge during a fast stream: the gesture chains to the
   transcript, so arriving at the tail you were aiming at still re-pins. Wheel
   UP over that same bottom-pinned pane (consumed by the pane) must not.

7. While unpinned mid-stream, deliver a steer straddling the bottom edge. A row that fits gets only the minimal edge correction; a row taller than the pane leaves the reader's position unchanged. Confirm no later snapshot restore undoes the correction.

Regression suites: run the files listed at the top with `./scripts/test.sh`.
