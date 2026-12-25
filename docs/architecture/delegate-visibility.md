# Delegate visibility contract

Current contract for the read-only view of a session's delegated subagents:
the "Delegates" strip above the composer and `GET /api/session/delegates`.
Start here before changing `api/delegation_live.py`, `static/delegates.js`, or
the hooks that refresh the strip.

## Behaviour

- While a session has delegates, a collapsible strip above the composer lists
  each child: goal, status, elapsed time, the profile or route it ran as, and
  a tail of its live log (the last 40 lines of at most 16 KB). Running
  children show their tail open; finished ones keep it behind "Show log".
- "Open transcript" opens the child's stored session (view-only, as in the
  sidebar's nested children). It is offered only once the child has a stored
  message: the Agent reserves the child row before its first turn persists,
  and an empty row cannot be opened yet.
- The strip is **read-only**: no stop, steer or retry. Live control needs the
  Agent's in-process registry or gateway RPC authority and is out of scope.
- It polls every 3 s only while a child is running, or for up to 60 s after a
  `delegate_task` call starts in this window's stream (until the children
  appear). It refreshes once when that call completes, and the turn's `done`
  event ends the watch. The hooks in `static/messages.js` are plain calls
  (`delegatesWatchStarted`, `refreshDelegatesStrip`, `delegatesTurnEnded`). It stops when nothing runs,
  and it only ever polls the session open in this window.

## Linking a delegation to its parent

A delegation is shown under a session only when one of these sources names
that session. Live log directories are never listed, and goals or timing are
never matched.

| Source | Where | What it gives |
|---|---|---|
| `registry` | Agent in-process subagent registry, records whose `owner_agent_session_id` is the session | Live status, start time, tool count, child session id, the exact profile the child runs as (`_delegate_profile_home`), route label. Only when the run executes inside this WebUI process. |
| `ledger` | the profile's `state.db` `async_delegations` (read-only URI), same selectors as `/api/session/delegations` | Background delegations: state, delivery state, dispatch and completion times, per-task results. |
| `transcript` | `delegate_task` tool results in the session's messages (last 600) | `delegation_id` (and `units[]`), per-task status, route label, `subagent_id`. |

Stored child sessions (`source='subagent'`, `parent_session_id`) map a
`subagent_id` to the child session id. `live_registry` in the response is
`true`/`null`: `null` means the registry is not reachable from this process
(for example a gateway-owned run), so live status is unknown, not absent.

A sync `delegate_task` returns its `delegation_id` only when it finishes. While
it runs, it is visible only through the registry. A run that executes outside
this WebUI process (gateway, CLI) is therefore listed only once it finishes or,
for background runs, through the ledger.

## Profile and route

- `profile` is set only from an exact source: the live registry's
  `_delegate_profile_home`, resolved to a WebUI profile whose home path matches
  exactly. `profile_source` is then `live`.
- `route_label` is the route's `label` (from the registry or the task result).
  It often names a profile, but is not one, so the UI shows it as
  "route: <label>", never as a profile.
- The Agent does not persist the routed profile: once a run finishes, only the
  label remains. Stamping `_delegate_profile` (or `profile` in the route
  report) in the Agent would let the WebUI show the exact profile for finished
  runs too.

## Paths and bounds (fail closed)

- Ownership: unknown or unverifiable session → `404`; a session of another
  profile → `409 session_profile_mismatch`. Logs are read from the owning
  profile's home only.
- The live root mirrors the Agent's `live_transcript_root`:
  `<home>/cache/delegation/live`, or a populated legacy `delegation_cache/live`.
- Delegation ids must match `^[A-Za-z0-9_-]{1,96}$`; task indexes are
  integers `0..15`. Paths are built as `<root>/<id>/manifest.json` and
  `<root>/<id>/task-<n>.log` and must resolve inside the root, so a symlink
  cannot leave it. The manifest's own `log` paths are ignored.
- At most 10 delegations, 16 tasks each, 16 KB of tail per task, tails only for
  the 3 most recent delegations, manifests up to 256 KB, tool results up to
  512 KB.
- The Agent redacts the logs when it writes them; tails and goals go through
  the WebUI's redaction again before they are returned.
- A manifest that still says `running`, with no live source confirming it and
  no log write for 15 minutes, is reported as `stale` so the strip stops
  polling.

## Tests

`tests/test_delegate_visibility.py` covers each linking source, unlinked live
directories staying hidden, the exact profile vs. route label, stale
detection, path-like ids and indexes, symlink escape, tail bounds, redaction,
degraded sources, the route's ownership checks (including a live server), and
the client through Node: rendering, polling start and stop, the watch after a
`delegate_task` call, scoping to the open session, and the hooks.
