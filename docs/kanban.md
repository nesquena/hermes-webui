# Kanban board status flow

The Kanban panel (`static/panels.js`) is a view over the Hermes Agent's
`hermes_cli.kanban_db`; `api/kanban_bridge.py` handles WebUI task writes.
Structured transitions use the Agent's own verbs; the claim-aware direct
write `_set_status_direct()` (`api/kanban_bridge.py:281`) still covers `triage`,
`todo` and some moves to `ready`. Scheduled (#7900) is covered in detail below.

## Columns

`BOARD_COLUMNS` (`api/kanban_bridge.py:32`) fixes the board order:

```
triage → todo → scheduled → ready → running → blocked → review → done
```

`archived` is also accepted as a status by `_validate_status`
(`api/kanban_bridge.py:272`) but is rendered as a terminal flag rather than a
column.

`running` is never entered from the UI: the bridge rejects
`PATCH {"status": "running"}` with HTTP 400 (`api/kanban_bridge.py:431`)
because the dispatcher/`claim_task` protocol owns `claim_lock`,
`claim_expires` and `worker_pid`.

## Where status can be changed

| Surface | Location | Statuses offered |
| --- | --- | --- |
| Drag a card between columns (desktop only — HTML5 drag, no touch drag) | `static/panels.js` | any column |
| Detail-view status buttons (the touch path: phone/tablet) | `static/panels.js` | only the moves the current status can legally make (see below), plus a contextual Block / Unblock |
| Sidebar bulk status select | `static/index.html:237` | scheduled, ready, blocked, review, done, archived |
| Task editor modal | `static/panels.js:3484` | triage, todo, ready |
| Dispatcher (claim) | Hermes Agent | ready → running |

All of those funnel into `_patch_task()` (`api/kanban_bridge.py:380`), which
switches on the target status and calls the matching Agent verb. The bulk
endpoint does the same per id (`api/kanban_bridge.py:719`), so a multi-select
move to Scheduled is refused exactly like a single-card move would be.

### What the detail view offers

`_kanbanStatusActionsFor()` (`static/panels.js`) mirrors — it never replaces —
the Agent's guards when choosing which buttons to render:

| Target | Offered from |
| --- | --- |
| triage / todo / ready | any status (bridge direct write) |
| archived | any status (`archive_task`) |
| scheduled | todo, ready, running, blocked (`schedule_task`) |
| review | ready, running (`request_review`) |
| done | running, ready, blocked, review (`complete_task`) |
| Block (contextual) | ready, running (`block_task`) |
| Unblock (contextual) | blocked, scheduled (`unblock_task`, parent re-gated) |

The card's current status is never offered as a target. A move the Agent would
refuse is not rendered at all, so there is no dead button; the server-side
guards remain authoritative for every other client. Moving into Scheduled or
Blocked asks for an optional note first — cancelling it sends **no** request at
all, and an empty note leaves `reason` out of the payload entirely (the bridge
never synthesizes one). The note is context for the next reader, not a wake
timer: nothing in the UI schedules or resumes a run. Detail buttons, drag-drop
and the bulk select share that policy.

## Scheduled

A Scheduled card is a time-delayed task: it is visible in its column but the
dispatcher does not claim it while it stays there.

### Entering Scheduled

`PATCH /api/kanban/tasks/<id>` with `{"status": "scheduled"}` — what the
detail-view button, a drag onto the Scheduled column and the bulk select all
send. The `scheduled` branch (`api/kanban_bridge.py:458`) then:

1. raises `scheduling requires a newer Hermes Agent` when the installed Agent
   exposes no `schedule_task` — HTTP 409, with **no** mutation, so an Agent
   that cannot schedule never ends up with a raw status write;
2. delegates to `kb.schedule_task(conn, task_id, reason=...)`, the Agent's own
   verb, which accepts `todo` / `ready` / `running` / `blocked` → `scheduled`.
   A Done → Scheduled move is refused by the Agent and surfaces here as HTTP
   400 `cannot schedule task from status: done`, and an active run is settled
   by the Agent with `outcome="scheduled"` rather than left orphaned;
3. passes `reason` only when the caller actually sent one, so a plain status
   move never synthesizes a run record that never happened and never
   overwrites the task's latest worker summary. The UI asks for that reason as
   an optional note before writing (cancelling sends nothing); the same policy
   applies to Block. A note is context for the next reader — it does not set a
   wake-up time and does not resume the card.

### Leaving Scheduled

- **→ ready** (`api/kanban_bridge.py:443`): when the current status is
  `blocked` **or** `scheduled`, the bridge calls `kb.unblock_task()` instead of
  a direct write. `unblock_task` re-gates on parent completion — a child whose
  parent is still unfinished lands in `todo` (not `ready`) and emits an
  `unblocked` event, while a child with all parents complete lands in `ready`.
- **→ triage / todo**: `_set_status_direct()` (`api/kanban_bridge.py:281`),
  the claim-aware direct write.
- **→ done / blocked / archived**: the Agent's `complete_task` / `block_task`
  / `archive_task`.
- **Unblock button** on the detail view (`api/kanban_bridge.py:768`): also
  calls `kb.unblock_task()`, so it applies the same parent re-gating.

### The task editor follows the Blocked precedent

`scheduled` is deliberately **not** in the modal's status `<select>`.
`_kanbanEditableStatusFor()` (`static/panels.js:3484`) maps it to `triage` for
display exactly like `blocked` / `running` / `done` / `archived`, so opening a
Scheduled card shows Triage together with the
`Actual status: Scheduled` hint (`static/panels.js:3541`), and an untouched
save omits `status` from the PATCH payload entirely
(`static/panels.js:3711`) — saving without touching the field keeps the card
Scheduled instead of silently demoting it to Triage.

Changing status on a Scheduled card from the modal is therefore explicit: the
payload carries `status` only when the user picked a value different from the
displayed default, and that value still goes through `_patch_task()` and the
Agent's verb for the target status.

## Review

A Review card is a finished implementer handoff waiting for a reviewer. It
renders in its own column between Blocked and Done and is never entered with a
raw status write.

### Entering Review

`PATCH /api/kanban/tasks/<id>` with `{"status": "review"}` — what the
detail-view Review button, the bulk select and a drag onto the Review column
send. The `review` branch (`api/kanban_bridge.py:472`) then:

1. raises `review requires a newer Hermes Agent` when the installed Agent
   exposes no `request_review` — HTTP 409. The status handoff itself performs
   no write on that failure path, so an Agent that cannot hand off to review
   never falls back to a direct status write. Other fields carried by the same
   PATCH (for example `title`) may already have been applied and evented before
   the capability check;
2. delegates to `kb.request_review(conn, task_id, summary=..., metadata=...,
   reviewer=..., force=True)`, the Agent's own handoff verb. It accepts
   `running` / `ready` → `review`, records the implementer before reassigning
   the reviewer, emits `review_requested`, and clears a live claim because a
   dashboard action is an explicit human override. Any other source status is
   refused with HTTP 400 `cannot request review from status: <status>`;
   running/ready sources can still be refused for other reasons (e.g.
   unfinished dependencies), and the native reason is returned when the Agent
   supports it;
3. when the same PATCH carries the `assignee` key, the assignee write is
   deferred until after `request_review` so the event keeps the original
   implementer (the Agent dashboard plugin orders the two the same way). An
   explicit `null` or `""` assignee clears the reviewer after the handoff is
   recorded; an omitted key leaves the card's assignee unchanged.

The task editor modal keeps its triage/todo/ready status list: entering Review
is implementer scope, not an edit-field concern.
