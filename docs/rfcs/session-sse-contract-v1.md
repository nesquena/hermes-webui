# Session SSE Contract v1

- **Status:** Proposed
- **Author:** @rodboev
- **Created:** 2026-07-04
- **Tracking:** #4812

Refs #4812

---

## Problem

hermes-webui has no stable, cross-client contract for observing the lifecycle
of an individual session over SSE. Five or more future consumers — WebUI
reconnect/multi-tab, Android wrapper, iOS/PWA wrapper, desktop/TWA wrapper, and
test/CLI observers — each need a resumable, dedupe-safe event stream. Without a
shared contract, every client invents its own cursor, heartbeat, and event-type
semantics, multiplying coordination cost as new producers are added.

The maintainer asked for a docs-only RFC first, holding implementation until
sequence and replay semantics are settled (comment 2026-06-24T17:14:05Z,
2026-06-25T04:50:06Z on #4812). This document settles the contract vocabulary
against current source before any route is added.

## Goals

- Define the SSE envelope and event-type vocabulary for a proposed per-session
  stream `GET /api/sessions/{session_id}/events`.
- Specify replay identity using the existing run-journal cursor model.
- Specify the snapshot fallback for stale or evicted cursors.
- Document the distinction from the existing global session-list stream.
- Record open implementation gates that must be resolved before the endpoint
  ships.

## Non-goals

- This RFC does **not** implement `GET /api/sessions/{session_id}/events`. No
  route, handler, or related code is added in this PR.
- This RFC does **not** modify `GET /api/sessions/events` (the existing global
  session-list invalidation stream routed in `api/routes.py` and
  implemented by `_handle_session_events_stream()` in `api/routes.py`).
- This RFC does **not** replace or modify existing streams: `/api/chat/stream`,
  `/api/approval/stream`, or `/api/clarify/stream`.
- This RFC does **not** introduce Android, iOS, or PWA client code.
- This RFC does **not** claim Android/iOS background reconnect behavior or
  production proxy delivery; those require owner-reaching proof in a later
  implementation PR.
- This RFC does **not** promise a new session-global sequence counter in Phase 1.

## Current source inventory

### Existing global session-list stream

`GET /api/sessions/events` is a **different endpoint** from the one this RFC
proposes. It is routed in `api/routes.py` and implemented by
`_handle_session_events_stream()` in `api/routes.py`. It emits bare
`sessions_changed` events and keepalives for any change to the session list. It
is a global invalidation signal, not a per-session lifecycle stream. The proposed
`GET /api/sessions/{session_id}/events` is per-session and path-distinct.

### Hidden-tab observation and recovery (implemented client behavior)

The browser closes its persistent per-session SSE while hidden and uses
`_startHiddenActiveStreamPoll()` in `static/messages.js` to poll
`GET /api/session/status?session_id=...` immediately and then every six seconds,
subject to browser timer throttling. An active stream can be attached through
the existing replay path; successful attachment stops the poll.

HTTP `404` is ambiguous: older profile-visibility guards and the legacy
unknown-profile path can return it for a live session. Current master returns
`409 session_profile_mismatch` for a known foreign profile; that response
remains retryable when another tab changes the browser-wide profile cookie.
A single `404` therefore keeps polling and retains the hidden-resume owner.
After three consecutive `404` responses, the poll pauses to bound repeated
missing-session requests, but retains that owner so returning to the visible
tab can reopen SSE. Any other response or network error resets this budget;
a newly started poll also starts with a fresh budget.

HTTP `410` is terminal: it stops the interval and clears the matching
hidden-resume session ID. Returning to the visible tab then does not reopen
SSE through that owner. Responses and queued ticks belong to one poll timer,
not merely a session ID: they cannot stop or attach a replacement poll, even
when the replacement observes the same session. The budget counts responses
received by the current poll. Cleanup affects browser observation state only;
it does not delete a session or cancel an agent run.

Successful idle responses with no `active_stream_id`, network failures, and
other non-success HTTP responses (including `401`, `403`, `429`, and `5xx`)
remain retryable. Visibility return normally restores per-session SSE when a
resume owner still exists, including after repeated `404` responses. Only a
terminal `410` removes that automatic recovery path. A profile restored before
the three-miss limit can recover through the next hidden poll; after the limit,
recovery waits for visibility return or explicit session loading. Behavior coverage lives in
`tests/test_hidden_tab_server_initiated_turn.py`.

### Heartbeat

`_SSE_HEARTBEAT_INTERVAL_SECONDS = 5` (defined in `api/routes.py`) is the current
heartbeat interval for SSE streams. Phase 1 reuses this constant rather than
adding a separate configurable knob.

### Implemented browser-subscriber lifetime and replay

The existing browser-facing subscription streams are not one unbounded HTTP
generation. `_SSE_SUBSCRIBER_LEASE_SECONDS = 300` caps each generation for:

- `GET /api/session/stream` (per-session background-completion/live-turn bridge),
- `GET /api/sessions/events` (global session-list invalidation), and
- `GET /api/sessions/gateway/stream` (gateway session snapshots).

At the lease boundary the handler sets `BaseHTTPRequestHandler.close_connection`
and returns; it does **not** emit a `Connection: close` response header. A live
`EventSource` treats the resulting EOF as reconnectable and opens a replacement
generation. If only an upstream proxy remains, no browser reconnect arrives, so
the old handler releases its exact subscriber queue and the channel reaper can
collect it. Active tabs therefore incur one reconnect plus the endpoint's normal
refresh/snapshot work every five minutes.

`GET /api/session/stream` also uses the native `Last-Event-ID` request header to
bridge the reconnect gap. `SessionChannel` retains at most 32 copied events that
carry stable payload `event_id` values, each stamped with a channel-monotonic
sequence number. The SSE `id:` line of every retained frame is that frame's own
replay cursor (`session-channel:<token>@<seq>`), **not** the payload `event_id`:
the dual-name completion emit (`bg_task_complete` plus the legacy
`process_complete` alias) repeats one `event_id` across two frames, so an
`event_id` cannot name a unique replay position. The payload `event_id` is kept
for the browser's `(session_id, event_id)` dedupe. Every first `initial` frame
establishes a synthetic cursor in the same grammar; a known cursor replays only
the retained frames recorded after its sequence number, in order. The `<token>`
names the channel incarnation: a cursor minted by a channel the reaper has since
collected, or by a pre-restart process, is rejected rather than read in the new
channel's sequence space. A fresh, unknown, evicted, or foreign-incarnation
cursor replays no old completion toast and falls back to the existing
active-turn and persisted-message-count recovery. The channel's
subscriber-drop grace is preserved for the full reconnect interval even when the
channel itself is older than its idle TTL.

A channel that has been explicitly closed (`SessionChannel.close()`, the #7302
end-of-channel protocol) never replays: a late subscriber receives only the
`None` close sentinel, so the sentinel always fits its queue, the response ends,
and the browser reconnects onto the replacement channel, where the old
channel's cursor is a foreign incarnation and fails closed. A sentinel met
while the handler is still draining the replay prefix ends the response the same
way. Every completed frame write, replayed or live, also counts as writer-side
subscriber liveness for the reaper.

This lifecycle applies only to the three endpoints above. Approval/clarify SSE,
run-journal observers, the proposed `GET /api/sessions/{session_id}/events`, and
other event streams keep their own documented contracts.

### Run-journal cursor and replay

Current replay identity is run/stream-scoped:

Symbols in this inventory were verified against WebUI `master` when this RFC
was written. Function, constant, and endpoint **names** are the stable anchors:
this RFC deliberately cites them by name (not by line number) so a source-layout
shift in `api/routes.py` cannot invalidate the doc or its contract test.

- `_parse_run_journal_event_id()` and `_parse_run_journal_after_seq()` (both in
  `api/routes.py`) parse the replay cursor from the `after_event_id` /
  `after_seq` **query params** (not the
  `Last-Event-ID` header used by `GET /api/session/stream` above and proposed for
  the new endpoint below, §Reconnect).
- `_runner_event_id()` (in `api/routes.py`) constructs the event `id`
  field as `stream_id:seq`.
- SSE frames carry their `id:` via the `_sse_with_id()` helper, emitted on the
  live `/api/chat/stream` path, on the runner-observe path, and during journal
  replay — all in `api/routes.py`.
- `_replay_run_journal()` (in `api/routes.py`) reads events by
  `(session_id, stream_id)`.
- `api/streaming.py` writes current live agent streams to
  `STREAMS[stream_id]`.
- `api/streaming.py` appends SSE events to the run journal and carries
  per-item `event_id` into the live queue.

The existing run journal represents `session_id`, `stream_id`, `seq`, and
`event_id`, but **not** a session-global monotonic sequence. Phase 1 must not
promise a session-global counter because current source does not provide one.

## Proposed endpoint

```
GET /api/sessions/{session_id}/events
```

This endpoint is **path-distinct** from `GET /api/sessions/events`. The
`{session_id}` path segment is required; the global endpoint has no such segment.

Response: `Content-Type: text/event-stream`. Authentication and session
visibility checks reuse existing mechanisms.

## Envelope

Each SSE event carries a JSON payload with this structure:

```json
{
  "schema_version": 1,
  "session_id": "<session_id>",
  "event_type": "<string>",
  "event_id": "<opaque cursor>",
  "stream_id": "<stream_id>",
  "seq": <integer>,
  "emitted_at": "<ISO-8601 UTC>",
  "payload": { ... },
  "meta": { ... }
}
```

- `schema_version`: integer, always `1` for Phase 1 events.
- `session_id`: the session this event belongs to.
- `event_type`: one of the event types listed in the taxonomy below.
- `event_id`: opaque client cursor (see Cursor and resume semantics).
- `stream_id`: the run journal stream this event came from, if applicable.
- `seq`: monotonic within a stream/run (see Cursor and resume semantics).
- `emitted_at`: server-side emission timestamp in ISO-8601 UTC.
- `payload`: event-type-specific data.
- `meta`: optional; reserved for tracing and debug metadata.

Server-generated events that do not originate in the run journal, currently
`heartbeat` and `session_snapshot`, need an explicit `event_id` / `stream_id` /
`seq` rule before implementation. This RFC records that as an implementation
gate rather than inventing values without source support.

## Event taxonomy (Phase 1 draft)

> **Semantic names below are aspirational for the per-session endpoint.** Live
> `/api/chat/stream` wire names are listed in **Authoritative emitted events**
> immediately after this table — use those when writing clients against current
> source.

| event_type | Source | Description |
|---|---|---|
| `chat_delta` | run journal / live stream | Token or chunk from an assistant reply. |
| `tool_call` | run journal / live stream | Tool invocation record. |
| `tool_result` | run journal / live stream | Tool result record. |
| `approval_request` | run journal | Approval prompt sent to the user. |
| `clarify_request` | run journal | Clarification prompt sent to the user. |
| `run_started` | run journal | Run entered active state. |
| `run_finished` | run journal | Run reached a terminal state (complete, cancelled, error). |
| `session_snapshot` | server fallback | Current session projection; emitted when replay is unavailable. |
| `heartbeat` | server | Keepalive emitted on the `_SSE_HEARTBEAT_INTERVAL_SECONDS` cadence. |

## Authoritative emitted events (`/api/chat/stream`)

These are the **real wire `event:` names** emitted by `api/streaming.py` today
(25 names). Clients and docs must use this table — not the semantic draft above —
when integrating with the live chat SSE relay.

| Wire name | Role |
|---|---|
| `token` | Assistant text delta |
| `reasoning` | Model reasoning / thinking delta |
| `tool` | Tool call started |
| `tool_complete` | Tool call finished (result or error) |
| `interim_assistant` | Mid-turn assistant prose (pre-final) |
| `approval` | Destructive-command approval prompt |
| `clarify` | Structured clarification prompt |
| `compressing` | Context compression started |
| `compressed` | Context compression finished |
| `title` | Session title update (often after `done`) |
| `title_status` | Title generation status / skip reason |
| `warning` | Non-fatal provider/fallback warning |
| `runtime_model` | Local Agent serving identity observed at output or successful completion |
| `apperror` | Terminal application error (no trailing `stream_end`) |
| `cancel` | Run cancelled |
| `done` | Turn finalized (session payload); title/`stream_end` may follow |
| `stream_end` | SSE fence — close the client EventSource |
| `metering` | Best-effort live token/cost metering snapshot; not journal-replayed |
| `context_status` | Context window / usage status |
| `goal` | Goal / plan card update |
| `goal_continue` | Goal continuation signal |
| `pending_steer_leftover` | Leftover steer text after terminal settlement — **one event per unhandled steer** (completion, cancel, and error preserve each remaining pending steer). The required browser payload is `{session_id, steer_id, text}`; consumers use `sessionId:steerId`, so a leftover or delete in one chat never affects another chat's steer. A payload missing either identity half is invalid for matching and must not be resolved by text. Gateway terminal/status payloads instead use `{pending_steer, pending_steer_session_id, pending_steer_id}`; the relay requires that complete pair to match the owning session before emitting the browser event. Ticketed transfers remain owned by their callers. |
| `steer_delivered` | Steer accepted (`phase='acceptance'`, remains pending) or activated after the agent appends its standalone row (`phase='drain'`, promotes into the stream). The payload carries `session_id`, `steer_id`, `text`, and `phase`; a drain return value alone does not promote. |
| `state_saved` | Durable state write acknowledgment |
| `todo_state` | Todo / checklist panel update |

Relay close set (stop draining the live queue): `stream_end`, `cancel`,
`apperror`, and legacy `error` — see `api.run_journal.SSE_RELAY_CLOSE_EVENTS`.
`done` is **not** a relay-close event because `title` and `stream_end` follow it.

#### `goal_continue` admission semantics

`goal_continue` tells the client the standing goal wants another turn and
carries the continuation prompt (`continuation_prompt` / `text`) plus a
server-issued `continuation_id`. The client queues that prompt as a normal
next user message, so the queued turn and a genuine user message race on the
same session.

Server-side admission (`api.goals.register/consume_pending_goal_continuation`,
wired into `/api/chat/start` by `routes.py`):

- When the turn fires, the server records **one** entry per session — marker,
  prompt, and a `uuid4().hex` `continuation_id`. The `goal_continue` SSE event
  is emitted only after the record lands, so the browser queue and the server
  record cannot disagree.
- The **next** `/chat/start` is treated as goal-related only when it carries
  the matching `continuation_id` (`goal_continuation_id` field, normalized to
  a compact 32-char hex token by `routes.py`, compared with
  `secrets.compare_digest`). Any turn without it — a genuine user message, or
  a queued turn whose entry lost its ID — keeps normal user priority and the
  record stays for the browser's real dispatch.
- Admission is by ID rather than prompt text: the browser queue lets the user
  edit or combine a queued continuation, and an exact-text comparison silently
  turned those into ordinary turns, ending the goal loop.
- The ID travels with the browser's queued entry through inline edits and
  combines (`static/ui.js`), through refresh-restore into the composer
  (`static/sessions.js`), and through the requeue path when a user send
  interrupts an in-flight drain (`static/messages.js`). It is sent on
  `/api/chat/start` by `send()` and cleared immediately after.
- The record is single-use on a match. There is no wall-clock expiry: the
  browser deliberately keeps a queued continuation — it survives a refresh
  and is restored for the user to send later — so a TTL retired continuations
  that were still perfectly usable. A record ends when it is consumed
  (admitted-and-consumed by its ID) or explicitly retired: `goal clear`,
  session retirement, and the orphan sweep inside the `/goal` command handler,
  which also collapses a marker without a record (or vice versa) so the two
  halves cannot drift apart. Pause does NOT retire a record: the resume path
  restores the active goal with the same pending continuation, so clearing it
  on pause silently stopped the goal loop (#7855 regate CORE 2).

The semantic taxonomy table remains a draft for the proposed per-session
endpoint vocabulary and must be confirmed during maintainer review before that
endpoint claims parity.

### Observed local runtime model

The local worker emits `runtime_model` with
`{session_id, stream_id, model, provider?, fallback_active, phase}`. The IDs
refer to the original run-journal owner even if compression rotates the Agent's
session. `phase="observed_output"` means the Agent's own model was read at a
nonempty token/reasoning callback or after successful completion (including a
non-streaming reply or credential self-heal). It does not promise that a turn
which emitted partial output will finish successfully. Missing Agent model
sends no observation; the configured selection is not used as serving proof.
`fallback_active` is true only when the Agent explicitly reports its fallback
flag. Consecutive identical observations are deduplicated within the turn.

Fallback lifecycle warnings invalidate older serving evidence and reset the
deduplication; status text alone never establishes the replacement model. A
fresh observation after the warning reestablishes it, including when a buffered
success notice arrives after output. Durable replay retains the event IDs.
The journal summary and HTTP `runtime_journal_snapshot.runtime_model` project
the latest valid observation from the same session/stream event window, or null
if a warning or malformed latest observation invalidated it. No previous run's
footer or selected route fills an unknown current run. This is a local-worker
producer; gateway attribution and frontend presentation are separate concerns
(see #6272 and #7181). `route_observed` remains reserved for route-only data,
not successful output.

## Cursor and resume semantics

`Last-Event-ID` is the standard SSE reconnect header. Clients send the last
`event_id` value seen on reconnect; the server uses it to resume replay from that
position.

**`event_id` is opaque to clients.** Its current source-compatible form is
`stream_id:seq`, as constructed by `_runner_event_id()` in `api/routes.py`.
Clients must treat it as an opaque string and must
not parse or construct cursor values.

**`seq` is monotonic within a stream/run.** It is not a session-global counter
and is not promised to increase monotonically across streams or runs. Phase 1
does not claim a pre-existing session-global sequence because current source does
not provide one.

**Clients dedupe by `event_id`.** If a reconnect causes overlap with already-seen
events, clients use `event_id` to detect and skip duplicates.

## Replay source

Phase 1 uses the **durable run journal** as the replay source for replayable
events. The live `STREAMS[stream_id]` queue (in `api/streaming.py`) is
not a reliable replay source because it holds only recent in-memory state.

A future implementation must replay from the run journal via the existing
`_replay_run_journal()` path (in `api/routes.py`) and fall back to the
snapshot mechanism when journal entries are unavailable for a given cursor.

### Live-only metering (implemented replay behavior)

`metering` is best-effort live telemetry, not durable recovery content.
`RunJournalWriter.append_sse_event()` returns `None` for metering without
writing a row or allocating a sequence number. Other journaled events retain
contiguous sequence numbers. Local-agent and gateway producers carry an
explicit per-frame event ID, including `None`, through `StreamChannel`;
an unjournaled metering frame emits no new SSE `id:` and must not borrow the
previous frame's journal ID. The last-ID fallback is limited to legacy
two-element queue entries.

Existing journals are not rewritten. Direct readers (`read_run_events()` and
`read_session_run_events()`) retain legacy metering rows for cursor validation
and gap/coverage checks. Both run-level and per-session journal replay emitters
apply `journal_replay_visible()` to omit those rows from reconnect delivery.
Consequently, replayed legacy event IDs can have gaps where metering was
filtered; clients must not infer missing durable content from those gaps.
Metering missed while disconnected is not recovered from the journal; fresh
live updates remain available. This exception does not remove token, reasoning,
tool, or terminal events from durable replay.

A second replay-only omission covers settled prompts (#8533). Both emitters apply
`journal_replay_prompt_visible()` and skip
a `clarify` or `approval` row that is already settled, so a reconnecting tab does
not re-show a card the user can no longer answer:

- a `clarify` row is settled by a later `tool_complete` row of the same run whose
  payload names a blocking prompt tool (`settled_prompt_events()`);
- any prompt row, including `approval`, is settled when the same run later writes
  a terminal row with `terminal: true` (`terminal_settled_prompt_events()`).

A clarify completion is never evidence for an approval: approvals are a queue and
the respond path writes no journal row, so an approval only settles through its
run's terminal row. Prompt rows after the terminal row stay visible. Direct
readers still return every prompt row, and the omission creates event-ID gaps in
replay just like the metering exception.

Coverage: `tests/test_run_journal.py`, `tests/test_run_journal_routes.py`,
`tests/test_issue4812_session_sse_stream.py`, and
`tests/test_stage364_opus_live_sse_event_id.py`.

## Snapshot fallback

When the `Last-Event-ID` cursor is evicted, expired, unknown, or refers to a
stream that is no longer replayable, the server must:

1. Emit a `session_snapshot` event containing the current session projection.
2. Continue the live stream from the present without pretending that missed
   events were replayed.

`session_snapshot` is a recovery boundary, not proof of exact missed-event
replay. Clients receiving a snapshot must treat prior cursor state as invalid and
resync from the snapshot payload.

## Heartbeat

Phase 1 reuses `_SSE_HEARTBEAT_INTERVAL_SECONDS` (defined in `api/routes.py`) for
heartbeat cadence. A new per-session configurable heartbeat knob is **not** added
in Phase 1. The implementation PR must follow whatever value the constant holds
at implementation time; it must not hard-code a separate interval.

## Security and privacy

- Reuse existing auth and session visibility checks. A client must not be able to
  subscribe to events for a session it does not own.
- Payloads must not include credentials, raw provider API keys, or unsanitized
  internal error details.
- `meta` fields are for tracing and debug metadata and must not carry
  security-sensitive values in production.

## Implementation gates (open questions)

The following decisions must be resolved before any implementation PR for this
endpoint is accepted:

1. **Sequence semantics**: Maintainer must confirm that stream/run-scoped `seq`
   (not session-global) is acceptable for Phase 1 clients.
2. **Retention policy**: How long are run journal entries retained for replay?
   What is the eviction boundary that triggers the snapshot fallback?
3. **Event-type table**: The taxonomy above is a draft. The complete event-type
   list must be confirmed during review of this RFC.
4. **Auth behavior on reconnect**: Does `Last-Event-ID` replay require the same
   auth token, or can it continue across token refresh?
5. **Client proof**: At least one browser-based client (WebUI) and at least one
   non-browser client (Android wrapper or CLI) must provide owner-reaching
   reconnect proof before implementation closes #4812.
6. **Proxy and keepalive**: The 5 s heartbeat choice must survive real proxy
   deployments. This requires manual-owner-proof or standards-doc evidence in the
   implementation PR.
7. **Server-generated event identity**: Maintainer must confirm how
   `heartbeat` and `session_snapshot` populate `event_id`, `stream_id`, and
   `seq`, because those events do not originate in the run journal.

## Bypass risks

Future implementation work must not:

- Introduce an in-memory-only cursor that bypasses the run journal.
- Conflate `GET /api/sessions/events` (global session-list invalidation) with
  `GET /api/sessions/{session_id}/events` (per-session lifecycle).
- Promise a session-global monotonic sequence without defining a migration from
  the current stream/run-scoped model.

Tests in `tests/test_issue4812_session_sse_contract_rfc.py` assert these
boundaries so review catches regressions against this contract.

## Rollout plan

1. This RFC is accepted by maintainer review on #4812.
2. Retention and event-type decisions are confirmed.
3. Client proof (browser + non-browser) is provided.
4. An implementation PR adds `GET /api/sessions/{session_id}/events` following
   this contract vocabulary.
5. Implementation PR closes #4812.
