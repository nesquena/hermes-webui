# RFC: WebUI Turn Journal for Crash-Safe Chat Submissions

- **Status:** Proposed
- **Author:** @ai-ag2026
- **Created:** 2026-05-11

## Problem

A WebUI chat turn crosses several durability boundaries:

1. browser submits a user message,
2. WebUI creates or updates session runtime metadata,
3. the agent worker starts streaming,
4. assistant output is appended,
5. the JSON sidecar and derived index are saved.

If the server crashes between submission and the final sidecar save, recovery has to infer what happened from `pending_user_message`, `active_stream_id`, `.json.bak`, `_index.json`, and `state.db`. Those safeguards are useful, but they are still reconstructing intent after the fact.

The missing primitive is a small write-ahead journal for turns: record the submitted user turn durably before the worker starts, then advance the journal as the turn progresses.

## Goals

- Preserve the exact user-submitted turn, including attachments metadata, before any provider or worker work starts.
- Make crash recovery deterministic: a submitted-but-unfinished turn can be reported or reconstructed without guessing.
- Keep the journal append/update format simple enough for startup recovery, CLI audit, and future API repair endpoints.
- Avoid turning recovery into a background daemon. This is storage hygiene, not a long-running service.

## Non-goals

- Replacing `state.db.sessions` or WebUI JSON sidecars.
- Journaling every token or every SSE event.
- Replaying tool calls or provider streams.
- Automatically inventing assistant messages after ambiguous crashes.

## Proposed storage

Use one JSONL file per session under the existing WebUI state area:

```text
<SESSION_DIR>/_turn_journal/<session_id>.jsonl
```

Each line is an immutable event. Recovery can scan by `turn_id` and choose the latest status.

### Event shape

```json
{
  "version": 1,
  "event": "submitted",
  "turn_id": "20260511T001122Z-abcdef",
  "session_id": "abc123",
  "stream_id": "stream-xyz",
  "created_at": 1778458282.123,
  "role": "user",
  "content": "...",
  "attachments": [],
  "workspace": "/workspace",
  "model": "openai/gpt-5",
  "model_provider": "openai"
}
```

Later events for the same `turn_id`:

```json
{"version":1,"event":"worker_started","turn_id":"...","created_at":1778458283.0}
{"version":1,"event":"assistant_started","turn_id":"...","created_at":1778458284.0}
{"version":1,"event":"completed","turn_id":"...","created_at":1778458299.0,"assistant_message_index":12}
{"version":1,"event":"interrupted","turn_id":"...","created_at":1778458301.0,"reason":"server_startup_recovery"}
```

## Turn state machine

```text
submitted -> worker_started -> assistant_started -> completed
submitted -> interrupted
worker_started -> interrupted
assistant_started -> interrupted
```

`completed` is terminal. `interrupted` is terminal unless a later explicit repair creates a new turn. Recovery should not silently resume a provider call.

## Write rules

1. On `/api/chat/start` or equivalent turn-submission path:
   - generate `turn_id`,
   - append `submitted`,
   - fsync the journal file,
   - only then start the worker.
2. When worker thread enters `_run_agent_streaming`, append `worker_started`.
3. When assistant output is first persisted or clearly begins, append `assistant_started`.
4. After the sidecar save that includes the assistant answer succeeds, append `completed`.
5. On cancellation or known worker exception, append `interrupted` with a reason.

## Synchronous durability design rationale

The `submitted` event uses synchronous `fsync` on every write today. This is a deliberate tradeoff between latency and crash-safety guarantees:

### Why synchronous for submitted events

The `submitted` event is the durability anchor for the entire recovery story. If the server crashes before the worker starts, the journal must reflect that the user message was received. Async writes risk losing that guarantee: a crash shortly after a non-fsync'd write could leave the journal silent while `pending_user_message` still exists, creating ambiguity during recovery. The current design avoids that ambiguity at the cost of one extra disk round-trip per turn submission.

### Latency expectations by storage type

Reported fsync latency varies significantly across storage backends. Approximate qualitative ranges to keep in mind:

- **SSD (NVM/NVMe)**: Single-digit milliseconds; p99 typically well under 10 ms on modern hardware. Most turn submissions will see sub-5 ms overhead.
- **Rotational disk (HDD)**: Seek time dominates; p50 ~5–15 ms, p99 can reach 50–100 ms under load. A busy server with many concurrent submissions may see queueing effects.
- **Docker/overlay filesystems**: fsync latency depends on the container storage driver and the backing host filesystem. Write-through and copy-on-write semantics can introduce additional overhead; p95 may be 10–50 ms in typical containerized deployments, though exact figures vary by configuration and host load.

These ranges are order-of-magnitude guidance, not benchmarks. Exact figures depend on hardware, kernel version, filesystem mount options, and concurrent load. Do not commit specific millisecond claims to documentation without measured evidence.

### Benchmark guidance for maintainers

If evidence suggests the synchronous write is a bottleneck, measure before changing anything:

1. Instrument the `append_turn_journal_event` helper to record wall-clock time for each event type (submitted, worker_started, etc.).
2. Capture p50/p95/p99 append/fsync latency over a representative workload (e.g., at least 1,000 submitted turns under realistic concurrency).
3. Isolate the fsync component: on Linux, use `strace -e fsync` or kernel tracing (`ftrace`, `perf`) to confirm where time is spent.
4. Check for patterns: if most submissions are under 5 ms but the p99 is 200 ms due to occasional disk contention, async writes help the tail but not the median. The tradeoff must be evaluated in context of your recovery guarantees.

### Future follow-up: async lifecycle-event journaling

Making journal writes asynchronous is a valid future optimization, but it requires:

- A reliable flush strategy (e.g., time-bounded flush every N seconds, flush on session close, flush after K pending events).
- Recovery logic that handles partial flush windows: if a crash occurs before the flush, the last few submitted events may be missing from the journal. Recovery must account for that ambiguity.
- Tests that verify the flush correctness under crash injection.

Async journal writes are **not** part of the initial implementation. They belong in a follow-up RFC once the synchronous baseline is proven stable and the recovery semantics are well-understood.

## Startup recovery semantics

On startup, for each journal file:

- Latest event is `completed`: no action.
- Latest event is `submitted` or `worker_started` and no matching user message exists in sidecar:
  - append/recover the user message into the session sidecar with a recovery marker.
- Latest event is `submitted`, `worker_started`, or `assistant_started` and no completed assistant turn exists:
  - add a visible interruption marker, not a fake assistant answer.
- Existing `.json.bak` and `state.db` recovery still run first so the sidecar is as complete as possible before journal reconciliation.

## Recovery repair identity and dedupe contract

Repair paths that replay journaled output into an existing transcript
(`_recover_journaled_output_and_terminal_error`) must pass
`dedupe_existing=True` whenever the repair can run more than once for the same
stream (stale-pending repair, lazy retry, completed-stream repair). Every
`get_session()` cache-miss repair that replays without dedupe appends a fresh
batch of recovered rows; repeated repairs then grow the transcript
exponentially (observed: 1024 duplicate empty `_recovered_from_run_journal`
rows after 10 repair triggers).

When dedupe is enabled, the repair reuses an existing transcript row instead of
appending a duplicate. The matching rules are identity-scoped, not content-only:

- **Turn identity is token-first.** The authoritative owner of the current turn
  is the active-turn token built from `(stream_id, pending_started_at)`
  (`build_active_turn_token()`), stamped by `stamp_message_source()` on
  materialized rows as `_active_turn_token`. A message belongs to the current
  turn when its token equals the session's current token. Full-precision
  `pending_started_at` is preserved end-to-end; callers must not truncate it
  (`int()`, whole-second rounding) before ownership checks.
- **Checkpoint fallback is full identity, not text.** When the token is
  unavailable (legacy sidecars, pre-stamping rows), ownership falls back to the
  pending checkpoint: normalized text + exact full-precision timestamp +
  source + attachments, all equal. A missing, non-finite, or imprecise
  timestamp fails closed toward appending the row; a duplicate row is
  recoverable, a lost user prompt is not.
- **Pure text equality is never ownership evidence.** An earlier turn with an
  identical prompt must not be treated as the current turn, and
  `_pending_user_row_already_materialized()` may skip appending the pending
  user turn only on token identity or full checkpoint identity — never on text
  alone.
- **Content dedupe is stream- and turn-scoped.** Assistant content lookup
  (`_find_existing_assistant_for_journal_content`) only matches rows recovered
  from the same stream (`_recovered_stream_id`/`_stream_id`) and only rows at
  or after the current-turn boundary (`current_turn_min_idx`), so a stale
  stream's journal output cannot suppress or relocate the current turn's
  recovered output.
- **Core provenance is not turn ownership.** The core-sync repair may reuse a
  `_from_core_transcript` assistant row only inside a proven current-user ->
  end window. The context projection applies the same owner window (or an
  explicit matching stream/token identity); equal assistant text before that
  owner is historical and must not suppress the current turn's answer.
- **Tool-card dedupe proves ownership.** `_journal_tool_already_present()`
  matches tagged cards only within the same stream. Untagged cards must prove
  current-turn ownership through a valid integer `assistant_msg_idx` anchor at
  or after the turn boundary that resolves to an assistant row owning the
  current turn; an invalid, out-of-bounds, or unprovable anchor fails closed
  toward appending the recovered card. Legacy replay mode (no authoritative
  token, no pending metadata — e.g. lazy retry after reopen) accepts the
  boundary-bounds check as proof so a retry does not re-append the persisted
  card.
- **Tool-card matches are consumed one-to-one.** `_find_journal_tool_match()`
  (`_journal_tool_already_present()` is its bool wrapper) returns the index of
  the single existing card one journal event consumes, and the replay loop
  records every index it consumed
  (`consumed_tool_card_indexes`). A consumed card is skipped by later events on
  the same pass, so N identical journaled tool calls require N distinct
  persisted cards; the surplus appends. Without that bookkeeping one persisted
  card absorbed every identical journal event (observed with a persisted
  `terminal: running` card) and the surplus journaled calls vanished.
- **Tagged legacy tool completions follow live settlement order.** With no
  tool ID or nonempty arguments, a `tool_complete` payload marked
  `event_type: tool.completed` consumes the newest unconsumed matching start.
  An existing card's completion is still consumed without rewriting a saved
  result. New versus reused card state does not change this producer's order.
  Journals without the producer marker retain their compatibility fallback.
- **A tokenless row that fully matches the checkpoint IS the current turn.**
  `_pending_recovery_turn_start()` routes every row — tokened or not — through
  the shared `_message_owns_current_turn()` predicate (active-turn token first,
  then the full pending checkpoint: text + exact full-precision timestamp +
  source + attachments). An explicit token conflict remains authoritative
  negative evidence, but a checkpoint-identical tokenless row must not be
  rejected merely because the session carries a token; rejecting it made
  `_materialize_unsaved_gateway_terminal_error()` duplicate the current turn.
- **Only an explicitly same-stream marker may be reused.** When repair decides
  whether an existing interruption marker can stand in for the one it is about
  to write, `_marker_reuse_index()` requires the marker's recorded stream id
  (`_journal_retry_stream_id` or `_recovered_stream_id`) to equal
  `str(stream_id)`. Durable ownership is the `_journal_marker_stream_id`
  contract: written unconditionally on every marker and kept after resolution,
  so the marker's stream identity survives promotion — `_recovered_stream_id`
  is a recovered-ROW provenance tag and must never appear on a marker. An
  identity-less marker — a legacy marker written before stream tagging, or a
  demoted retry marker whose retry meta was stripped — proves nothing about
  ownership, so reusing it for the current stream appended no notice of its own
  and the user lost the only signal for THIS stream's interruption.

These rules exist to keep one assistant-turn owner per recovered turn: dedupe
must never consume the current turn's recovered content, and failure to prove
ownership must append, not suppress.

## Audit additions

`audit_session_recovery()` can report:

- `turn_journal_pending_turn` — repairable if the user message is absent from sidecar.
- `turn_journal_interrupted_turn` — ok/warn depending on whether a visible marker exists.
- `turn_journal_malformed_event` — manual review.

Safe repair should only materialize submitted user messages and interruption markers when the journal event content is valid JSON and the target message is absent.

## API surface

Initial read-only endpoint can be folded into the existing recovery audit:

```text
GET /api/session/recovery/audit
```

Later, if needed:

```text
GET /api/session/turn-journal?session_id=<id>
```

The latter should be diagnostic-only and redact or omit large attachment payloads.

## Rollout plan

1. Land backup/sidecar recovery and audit primitives.
2. Add this journal writer in the turn-submission path behind no config flag; it is local-only and append-only.
3. Add read-only audit reporting for pending journal turns.
4. Add safe repair for missing user messages and interruption markers.
5. Once stable, consider pruning completed journal entries older than a retention window, but only after sidecar/index recovery has no findings.

## Open questions

- Exact place to define `turn_id` so browser retry and server retry do not duplicate the same user message.
- Whether attachment files need their own durable manifest entry or whether metadata-only is enough for v1.
- How much of the assistant partial output, if any, should be recoverable after `assistant_started` but before `completed`.
- Whether completed journal entries should be compacted into a per-session checkpoint file.

## Minimal implementation slice

The first implementation PR should be deliberately small:

- helper: `append_turn_journal_event(session_id, event)`
- helper: `read_turn_journal(session_id)`
- unit tests for atomic append, malformed-line tolerance, and state derivation
- one call site: append `submitted` before worker start
- audit-only report of pending journal turns

Do **not** combine the first implementation with replay/repair. Replay is where most of the bugs in WAL systems live; ship the writer and audit first, prove the format, then add repair.
