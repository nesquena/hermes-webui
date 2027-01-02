# Goal-continuation durability and recovery contract

Current runtime contract for pending goal continuations across chat starts, worker admission, restarts, `/goal clear`, Clear conversation (`/api/session/clear`), and session deletion. Start here before changing `api/goal_continuation_store.py`, continuation admission in `api/routes.py`, or takeover refusal in `api/streaming.py`.

## State layers and ownership

| Layer | Key | Authoritative writer | Purpose |
|---|---|---|---|
| `pending_goal_continuations.json` | one record per `session_id`, plus handoffs keyed by `(session_id, attempt_id)` | `api.goal_continuation_store` | Durable intent, retirement tombstones, admission handoffs, and spend ledger |
| `pending_goal_continuations.lock` | one state directory | `api.goal_continuation_store` | Cross-process transaction lock on POSIX; survives payload replacement |
| `PENDING_GOAL_CONTINUATION` | `session_id` | `api.goal_continuation_store` | Live marker mirror used by the goal loop |
| `PENDING_GOAL_CONTINUATION_RECORDS` | `session_id` | `api.goal_continuation_store` | Live canonical prompt, token, generation, and lifecycle metadata |
| `PENDING_GOAL_CONTINUATION_PROMPTS` | `session_id` | `api.goals` via the store's publish helper | Prompt/token mirror used by resume and orphan reconciliation |
| Session sidecar and `_index.json` | `session_id` | `api.models` | Conversation transcript, pending-turn fields, and sidebar projection; not the continuation registry |

The registry file is the authority for continuation ownership. The in-memory sets are mirrors, not independent sources of truth. Every registry transaction reloads and reconciles durable state before deciding whether an intent may be armed, consumed, restored, or retired.

## Registry transaction and file format

A mutation takes the module `RLock` and, on POSIX, the dedicated `flock` file. It then merges the current disk payload into memory, applies the mutation, and publishes one complete snapshot through a unique same-directory temporary file, `fsync`, and `os.replace`.

The versioned payload contains:

- `generation`: the persisted global generation counter;
- `records`: claimable continuation records;
- `tombstones`: the latest retirement generation per session;
- `continuation_handoffs`: durable evidence that a start attempt consumed an intent;
- `spent_generations`: which attempt spent each intent generation.

A failed `os.replace` means the mutation did not become durable. Public mutators return a refused/failed result rather than acknowledging success. An unreadable or malformed payload is not treated as an empty registry: recovery keeps live state untouched and records a diagnostic instead of overwriting the evidence.

The lock file is separate from the payload because `os.replace` swaps the payload inode. Locking the payload inode would not serialize cooperating processes across replacements.

## Admission and worker ownership

1. **Arm.** A goal continuation records its canonical prompt, token, and generation.
2. **Consume.** `chat/start` admits only the matching continuation. A matching request removes the record and creates an attempt handoff in the same snapshot. A non-matching turn leaves the intent pending.
3. **Bind and accept.** The route binds the attempt to its stream and records durable acceptance before worker execution.
4. **Prove at launch.** The worker calls `confirm_goal_continuation_worker_launch()` before reporting `worker_started`. The proof revalidates custody against the durable registry and discharges the handoff in the same snapshot. A worker that lost custody must refuse instead of running.
5. **Rollback.** A rejected start may restore the intent only for the attempt that created the rollback receipt and only if no newer retirement or successor spend invalidates it.

An ordinary turn that consumed no continuation does not take the cross-process registry lock.

## Restart recovery

`restore_goal_continuations()` runs at startup and may also run when a deferred handoff window ends. Under one registry transaction it:

1. loads records, tombstones, handoffs, and spend history;
2. refuses to restore records or handoffs for deleted sessions;
3. refuses records and handoffs covered by a retirement tombstone;
4. drops handoffs whose worker has durable execution evidence;
5. leaves a handoff untouched while its 15-minute ownership or acceptance window is still fresh, and schedules a re-check for that window's end;
6. converts an abandoned, unexecuted handoff into a claimable record and removes its durable handoff copy in the same snapshot;
7. publishes the live marker and prompt/token mirror together.

Adoption is a conversion, not a copy. Publishing both the restored record and the original handoff would let the next restart adopt the same spent intent again. If the batch snapshot fails, every token converted during that restore is restored to its pre-adoption state and every adopted-session marker is cleared.

A valid pending continuation has **no wall-clock expiry**. It remains claimable across refreshes and restarts until it is consumed or explicitly retired by `/goal clear`, Clear conversation, or session deletion.

## Execution evidence and takeover refusal

Recovery must distinguish a worker that ran from a worker that never started:

- `worker_started`, `completed`, and worker-written `interrupted` rows in the turn journal are execution evidence;
- route-generated compensation interruptions are not execution evidence;
- worker-emitted run-journal rows are execution evidence;
- a `goal_continuation_takeover` `apperror` is terminal refusal evidence, not execution evidence;
- a `stream_end` following only that refusal is not execution evidence;
- a lone `stream_end` is execution evidence, because the worker reached the transport close even if its `worker_started` write failed.

A takeover refusal journals its terminal frame, settles the session only if the refused stream still owns `active_stream_id`, and refreshes both the session sidecar and sidebar index. A late refusal must not clear a newer turn's stream, pending prompt, or error timeline.

## Clear, delete, and late-rollback semantics

`/goal clear`, Clear conversation (`/api/session/clear`), and session deletion retire the record, handoffs, and rollback receipts for the session and write a monotonic tombstone in the same snapshot. Clear conversation performs the durable retirement before truncating the transcript; if the retirement snapshot fails, the route returns an error and does not acknowledge the clear. A session with no continuation state does not write a registry snapshot.

Restore compares record and handoff generations against that tombstone, so a late rejected-start rollback cannot resurrect a cleared intent.

Session deletion also writes the WebUI deleted-session tombstone. Startup recovery checks it even if the continuation registry's own retirement write failed, preventing a deleted session's intent from returning after a restart.

The spend ledger survives a successor's successful launch. It prevents an older attempt's late rollback from restoring a generation that a newer attempt already spent.

## Bounds and platform limits

- The rollback-receipt TTL and handoff reclaim window are 15 minutes.
- The retired-log ring is bounded to 64 entries.
- Retirement tombstones are bounded to 512 sessions.
- Continuation handoffs are bounded to 64 entries.
- Spend history is bounded to 512 sessions and eight generations per session.
- POSIX uses `flock` for cross-process exclusion. Native Windows currently falls back to in-process locking only; concurrent WebUI processes on Windows are not protected by this registry's cross-process lock.
- Lock-acquisition failure fails closed for continuation mutations; it never falls back to an unlocked registry write.
- The worker-launch discharge and the turn-journal `worker_started` row are separate files and are not one atomic transaction. The current ordering narrows, but does not eliminate, that crash window.
- The snapshot protocol provides atomic replacement and file `fsync`; it does not certify physical power-loss behavior or recovery from a filesystem that cannot complete `os.replace`.

## Verification map

- `tests/test_issue7862_*.py` covers admission, rollback, cold restore, handoff conversion, batch rollback, worker fencing, refusal settlement, and sidebar projection.
- `tests/test_issue7862_round9_handoff_lifecycle.py` is Python-only and must run without Node.
- `tests/test_issue7862_round27_clear_conversation.py` proves Clear conversation retires intent before cold restore, skips registry writes for ordinary sessions, and refuses the clear when durable retirement fails.
- Cross-process cases use independent interpreters over shared temporary state; same-interpreter reset tests are useful controls but do not replace fresh-process recovery evidence.
