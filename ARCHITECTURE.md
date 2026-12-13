# Hermes Web UI: Developer and Architecture Guide

> This document is the canonical reference for anyone (human or agent) working on the
> Hermes Web UI. It covers the exact current state of the code, every design decision and
> quirk discovered during development, and a phased architecture improvement roadmap that
> runs in parallel with the feature roadmap in ROADMAP.md.
>
> Keep this document updated as architecture changes are made.

> Current shipped build: `v0.51.792` (July 1, 2026).
> Automated coverage: ~11,500 tests via `pytest tests/ --collect-only -q`. CI runs on
> Python 3.11, 3.12, and 3.13 (3 parallel shards each) against every PR, plus a ruff
> lint gate, a headless browser smoke test, and a Docker smoke test.
>
> Notable architecture state: the bootstrap and first-run onboarding flow own setup discovery; the default WebUI state directory is `~/.hermes/webui`; `ctl.sh` provides a daemon wrapper for homelab installs; chat streaming is still WebUI-owned SSE with stream-ownership guards, cancellation, async manual compression, and turn-journal audit plumbing; provider/model discovery is profile-aware with live-model cache invalidation and custom-provider scoping. (Version/test-count numbers above are a periodic snapshot — the authoritative source is the latest git tag and `pytest --collect-only`.)

---

## 1. Overview and Purpose

The Hermes Web UI is a lightweight web application that gives you a browser-based
interface to the Hermes agent that is functionally equivalent to the CLI. It is modeled on
the Claude-style interface: a sidebar for session management, a central chat area,
and a demand-driven right panel used for workspace browsing and preview surfaces.
The right panel is closed by default on desktop and opens only when it is actively
being used for browsing or previewing content.

To prevent a visible first-paint mismatch on refresh, `static/index.html` preloads the
saved workspace panel state into `document.documentElement.dataset.workspacePanel`
before the main stylesheet loads. Desktop CSS honors that preload marker immediately,
and `static/boot.js` keeps the dataset synchronized with the runtime panel state machine.

The design philosophy is deliberately minimal. There is no build step, no bundler, no
frontend framework. The Python server is split into a routing shell (server.py) and
business logic modules (api/). The frontend is seven vanilla JS modules loaded from static/.
This makes the code easy to modify from a terminal or by an agent.

Hermes-level chrome is intentionally consolidated: the sidebar has no dedicated brand header.
Instead, the footer exposes a single "Hermes WebUI" launch button that opens one tabbed
control-center modal for global preferences, conversation import/export, and clear-conversation
actions. The topbar remains focused on conversation context and the workspace/files toggle.

---

## 2. File Inventory

    <repo>/
    server.py              Thin routing shell + HTTP Handler + auth middleware.
                           Delegates all route handling to api/routes.py.
    bootstrap.py           One-shot launcher: optional agent install, deps, health wait, browser open.
    start.sh               Thin wrapper around bootstrap.py for shell-based startup.
    ctl.sh                 Daemon lifecycle wrapper (start/stop/restart/status/logs) for homelab installs.
    pyproject.toml         Standard build metadata plus the Ruff lint gate; source-checkout launch surface still centers on bootstrap.py / start.sh / ctl.sh.
    Dockerfile             python:3.12-slim container image
    docker-compose.yml     Compose config with named volume and optional auth
    .dockerignore          Excludes .git, tests/, .env* from Docker builds
    api/
      __init__.py          Package marker
      agent_compat.py      Resolver for Hermes Agent names moved to sibling modules (compatibility-only)
      auth.py              Optional password authentication, signed cookies, passkeys/WebAuthn
      config.py            Discovery, globals, model detection, reloadable config
      helpers.py           HTTP helpers: j(), bad(), require(), safe_resolve(), security headers
      goals.py             Persistent-goal commands and profile-scoped native GoalManager bridge
      models.py            Session model + CRUD, per-session profile/model/reasoning tracking, CLI/state.db bridge
      profiles.py          Profile state management, hermes_cli wrapper
      onboarding.py        First-run onboarding status, real provider config writes, OAuth linking, readiness detection
      routes.py            All GET + POST route handlers (if/elif dispatch, no decorators)
      startup.py           Startup helpers: auto_install_agent_deps()
      state_sync.py        state.db bridge — opt-in /insights usage/title sync; always mirrors the session workspace into sessions.cwd
      streaming.py         SSE engine, run_agent, cancel, compression, HERMES_HOME save/restore
      updates.py           Self-update check and release notes
      upload.py            Multipart parser, file upload handler
      workspace.py         File ops: list_dir, read_file_content, git detection, workspace helpers
    static/
      index.html           HTML template
      style.css            All CSS incl. mobile responsive, themes + skins, KaTeX
      ui.js                DOM helpers, renderMd, tool cards, context indicator, file tree
      workspace.js         File preview, file ops, git badge, central api() fetch wrapper
      sessions.js          Session CRUD, list rendering, collapsible groups, search, SSE sync
      messages.js          send(), SSE event handlers, approval/clarify, transcript, recovery
      panels.js            Cron, skills, memory, profiles, todo, settings (Control Center)
      commands.js          Slash command registry, parser, autocomplete dropdown
      boot.js              Event wiring, mobile nav, voice input, theme/skin boot, bfcache handler
      onboarding.js        First-run wizard overlay, provider setup flow
      i18n.js              Localization catalog (en, es, de, zh, zh-Hant, ru, …)
      login.js             Login page + open-redirect guard
      icons.js             Lucide icon path registry
      sw.js                Service worker: offline shell cache, version-pinned assets
    tests/
      conftest.py          Isolated test server/state fixtures
      ~1,150 test files    ~11,500 tests collected via pytest (run `pytest --collect-only -q` for exact)
      test_regressions.py  Permanent regression gate
    CONTRIBUTING.md        Contributor workflow and PR expectations.
    ROADMAP.md             Feature and product roadmap document.
    SPRINTS.md             Forward sprint plan with CLI + Claude parity targets.
    ARCHITECTURE.md        THIS FILE.
    TESTING.md             Manual browser test plan and automated coverage reference.
    CHANGELOG.md           Release notes per version.
    CONTRIBUTORS.md        Community credit roll (regenerated via the maintainer workspace script).
    requirements.txt       Python dependencies.
    .env.example           Sample environment variable overrides.

> Per-file line counts intentionally omitted — they drift every release. Use
> `git ls-files | xargs wc -l` (or your editor) for current sizes; the role of
> each file above is the durable part.

State directory (runtime data, separate from source):

    ~/.hermes/webui/
    sessions/          One JSON file per session: {session_id}.json
    workspaces.json    Registered workspaces list
    last_workspace.txt Last-used workspace path
    settings.json      User settings (default model, workspace, send key, password hash)
    projects.json      Session project groups (name, color, id)

Log file:

    ~/.hermes/webui/bootstrap-8787.log   start.sh/bootstrap background server log
    ~/.hermes/webui.log                  ctl.sh daemon log

---

## 3. Runtime Environment

### Context replay matching

`api/streaming.py::_strip_replayed_context_items` filters replayed model-context
blocks using longest-match statistics from a suffix automaton over reversed
replay keys. Its greedy walk still removes only blocks of at least three rows;
short repeats, row order, and provider-facing `api_content` identity are preserved.
Long arc-summary identity is normalized once per row and indexed by role, provider
payload and the existing 1,500-character prefix rule. Malformed unhashable roles
retain an equality-scan fallback. For ordinary hashable roles/keys, matching uses
O(existing + candidate) key operations and auxiliary space, in addition to payload
normalization. All indexes are call-local; no session cache, durable schema, writer
ownership, or SSE contract changes. Inputs are not mutated and retained rows are
returned unchanged. All three context-reconciliation branches share this helper.

- Python interpreter: <agent-dir>/venv/bin/python
- The venv has all Hermes agent dependencies (run_agent, tools/*, cron/*)
- Server binds to 127.0.0.1:8787 (localhost only, not public internet)
- Access from Mac: SSH tunnel: ssh -N -L 8787:127.0.0.1:8787 <user>@<your-server>
- The server imports Hermes modules via sys.path.insert(0, parent_dir)

Suffix/prefix replay matching uses a linear prefix-function scan and constructs
each comparison key once, preserving the existing replay equality contract.
Read-side stale-stream maintenance defers when the session writer lock is busy;
it leaves stream ownership and pending input intact for a later repair pass.

Environment variables controlling behavior:

    HERMES_WEBUI_HOST              Bind address (default: 127.0.0.1)
    HERMES_WEBUI_PORT              Port (default: 8787)
    HERMES_WEBUI_DEFAULT_WORKSPACE Default workspace path for new sessions
    HERMES_WEBUI_STATE_DIR         Where sessions/ folder lives
    HERMES_CONFIG_PATH             Path to ~/.hermes/config.yaml
    HERMES_WEBUI_DEFAULT_MODEL     Optional model override; unset means provider default
    HERMES_WEBUI_PASSWORD          Optional: enable password auth (off by default)
    HERMES_WEBUI_SKIP_ONBOARDING   Optional: bypass the first-run onboarding wizard
    HERMES_PREFILL_MESSAGES_FILE   Optional JSON message list for browser-turn prefill context
    HERMES_WEBUI_PREFILL_MESSAGES_SCRIPT Optional command that prints JSON messages or plain-text user prefill context
    HERMES_WEBUI_PREFILL_MESSAGES_SCRIPT_TIMEOUT Optional script timeout in seconds (default 5, max 30)
    HERMES_WEBUI_PREFILL_CONTEXT_MAX_CHARS Optional parsed prefill budget in characters (default 12000, 0 disables)
    HERMES_HOME                    Base directory for Hermes state (~/.hermes by default)

Test isolation environment variables (set by conftest.py):

    HERMES_WEBUI_TEST_PORT=...                         Optional pinned test port
    HERMES_WEBUI_TEST_STATE_DIR=/tmp/hermes-webui-tests/* Optional pinned test state (default: OS temp dir; must be outside ~/.hermes)
    HERMES_WEBUI_DEFAULT_WORKSPACE=.../test-workspace  Isolated test workspace

Tests NEVER talk to the production server (port 8787).
The test state dir is wiped before each test session and deleted after.
See: <repo>/tests/conftest.py

Per-request environment variables (set by chat handler, restored after):

    TERMINAL_CWD         Set to session.workspace before running agent.
                         The terminal tool reads this to default cwd.
    HERMES_EXEC_ASK      Set to "1" to enable approval gate for dangerous commands.
    HERMES_SESSION_KEY   Set to session_id. The approval tool keys pending entries
                         by this value, enabling per-session approval state.
    HERMES_HOME          Set to the active profile's directory before running agent.
                         Saved and restored around each agent run.

WARNING: These env vars are process-global. Two concurrent chat requests will clobber
each other. This is safe only for single-user, single-concurrent-request use.
See Architecture Phase B for the fix.

---

## 4. Server Architecture: Current State

### 4.1 HTTP Server Layer

Python stdlib ThreadingHTTPServer (from http.server). Each HTTP request runs in its own
thread. The Handler class subclasses BaseHTTPRequestHandler with two methods:

    do_GET    Routes: /, /health, /api/session, /api/sessions, /api/list,
                      /api/chat/stream, /api/file, /api/approval/pending,
                      /api/session/worktree/status
    do_POST   Routes: /api/upload, /api/session/new, /api/session/update,
                      /api/session/delete, /api/chat/start, /api/chat,
                      /api/approval/respond, /api/session/worktree/remove

Routing is a flat if/elif chain inside each method. No routing framework.

Helper functions used by all handlers:

    j(handler, payload, status=200)     Sends JSON response with correct headers
    t(handler, payload, status=200, ct) Sends plain text or HTML response
    read_body(handler)                  Reads and JSON-parses the POST body

CRITICAL ORDERING RULE in do_POST:
The /api/upload check MUST appear BEFORE calling read_body(). read_body() calls
handler.rfile.read() which consumes the HTTP body stream. The upload handler also
needs rfile (to read the multipart payload). If read_body() runs first on a multipart
request, the upload handler receives an empty body and the upload silently fails.

### 4.2 Session Model

Session is a plain Python class (not a dataclass, not SQLAlchemy):

    Fields:
      session_id    hex string, 12 chars (uuid4().hex[:12])
      title         string, auto-set from first user message
      workspace     absolute path string, resolved at creation
      model         model ID string (e.g. "anthropic/claude-sonnet-4.6")
      messages      list of OpenAI-format message dicts
      created_at    float Unix timestamp
      updated_at    float Unix timestamp, updated on every save()
      pinned        bool, default False (Sprint 12)
      archived      bool, default False (Sprint 14)
      project_id    string or null, FK to projects.json (Sprint 15)
      tool_calls    list of tool call dicts (Sprint 10)

    Key methods:
      path (property)  Returns SESSION_DIR/{session_id}.json
      save()           Writes __dict__ as pretty JSON to path, updates updated_at
      load(cls, sid)   Class method: reads JSON from disk, returns Session or None
      compact()        Returns metadata-only dict (no messages) for the session list

    In-memory cache:
      SESSIONS = {}    dict: session_id -> Session object
      LOCK = threading.Lock()   defined but NOT currently used around SESSIONS access

    get_session(sid): checks SESSIONS cache, loads from disk on miss, raises KeyError
    new_session(workspace, model): creates Session, caches in SESSIONS, saves, returns
    all_sessions(): scans SESSION_DIR/*.json + SESSIONS, deduplicates, sorts by updated_at,
                    returns list of compact() dicts

    all_sessions() does a full directory scan on every call.
    With 10 sessions: negligible. With 1000+: will be slow.
    See Architecture Phase C for the index file fix.

title_from(): takes messages list, finds first user message, returns first 64 chars.
Called after run_conversation() completes to set the session title retroactively.

#### Session transcript reconciliation with `state.db`

`reconciled_state_db_messages_for_session()` uses
`merge_session_messages_append_only()` to combine a WebUI sidecar or context
projection with active Agent `state.db` rows. Its explicit
`incoming_provenance="state_db"` fence permits a state-only row whose timestamp
predates the sidecar tail to use a safe chronological slot. Paginated
`msg_limit` consumers rely on this merged order directly rather than applying a
later timestamp sort.

The same merge helper also stitches ordered child sidecars onto archived
compression parents. Those calls leave incoming provenance unverified, so their
stable message sequence remains append-only even when parent rows carry later,
restamped timestamps. Timestamp alone is never authority to move a continuation
inside its parent transcript.

If an older row could only be placed before the first surviving sidecar/context
row, the insertion helper declines it to avoid resurrecting compacted history.
Reconciliation then appends that row instead of dropping it; rows without a
usable timestamp and rows at or after the sidecar tail also append normally.
The fallback therefore preserves an accepted state-only row when exact ordering
is ambiguous, while safely placeable recovery rows remain chronological.

#### Imported `state.db` sidebar projection

`api.models.get_cli_sessions()` projects conversations from the active Hermes
profile's `state.db` into sidebar-shaped rows. The default projection keeps
interactive sources (CLI, TUI, ACP, messaging, and similar user-facing sessions)
in a bounded 20-row candidate window. Background sources use independent recovery
passes so a high-volume worker source cannot consume that interactive window:

- Cron: up to `CRON_PROJECT_CHIP_LIMIT` rows.
- Webhook: up to `WEBHOOK_PROJECT_CHIP_LIMIT` rows.
- Kanban: up to `KANBAN_PROJECT_CHIP_LIMIT` rows.
- One-shot (`hermes -z`): kept out of the interactive window and its
  unassigned refill, with no default pass of its own. They keep normal project
  chips, so the assigned recovery pass still reaches one filed under a project.
  An explicit `source_filter="oneshot"` lists the newest ones, and a session
  the user opens by id resolves through `get_cli_session_by_id()`.
- Tool (`--source tool`): handled like one-shot runs. Hermes Agent uses this
  tag for integration sessions that should stay out of user session lists.

Source-specific views still use their dedicated bounds, and the later sidebar
visibility stage decides whether recovered background rows are shown. In
`all_profiles=True` mode the per-profile source bounds are disabled before rows
are merged; cross-profile scoping, visibility, deduplication, and final route
limits remain downstream responsibilities.

#### Compression lineage and session-list invalidation

`api.agent_sessions._is_continuation_session()` is the shared classifier for
sidebar projection, lineage metadata/reporting, and `state.db` transcript
stitching. It uses the direct parent link, no conflicting non-empty source,
`compression` or `cli_close` parent end reason, and the existing two-second
`started_at` overlap allowance. A `source="tool"` child is always a separate
conversation, even when its parent is also a tool session or has no source.
A direct `_branched_from`, `_delegate_from`, or `_reset_from` marker in the
child's `model_config` also makes a boundary; inherited ancestor markers do
not. Malformed or unverifiable marker evidence fails closed as a boundary.
The overlap allowance is the existing master policy, not a new window set by
this change.

The gateway watcher's cheap database fingerprint includes `model_config`, so
a marker-only update causes a fresh projection. Its published-payload hash
covers every emitted session field, not just ID, activity time and message
count; a changed projected title or lineage field can therefore emit
`sessions_changed` even without message-row churn.

### 4.3 SSE Streaming Engine

This is the most architecturally interesting part. Two endpoints cooperate:

    POST /api/chat/start     Receives the user message. Creates a queue.Queue, stores it
                             in STREAMS[stream_id], spawns a daemon thread running
                             _run_agent_streaming(), returns {stream_id} immediately.

    GET  /api/chat/stream    Long-lived SSE connection. Reads from STREAMS[stream_id]
                             and forwards events to the browser until 'done' or 'error'.

Queue registry:

    STREAMS = {}               dict: stream_id -> queue.Queue
    STREAMS_LOCK = threading.Lock()

SSE event types and their data shapes:

    token       {"text": "..."}                         LLM token delta
    tool        {"name": "...", "preview": "..."}       Tool invocation started
    approval    {"command": "...", "description": "...", "pattern_keys": [...]}
    done        {"session": {compact_fields + messages}} Agent finished successfully
    error       {"message": "...", "trace": "..."}       Agent threw exception

The SSE handler loop:
    - Blocks on queue.get(timeout=30)
    - On timeout (no events in 30s): sends a heartbeat comment (": heartbeat

")
      to keep the connection alive through proxies and firewalls
    - On 'done' or 'error' event: breaks the loop and returns
    - Catches BrokenPipeError and ConnectionResetError silently (browser disconnected)

Stream cleanup: _run_agent_streaming() pops its stream_id from STREAMS in a finally
block. If the browser disconnects mid-stream, the daemon thread runs to completion and
then cleans up. The queue fills and the put_nowait() calls fail silently (queue.Full
is caught).

Fallback sync endpoint: POST /api/chat still exists and holds the connection open until
the agent finishes. The frontend never uses it but it can be useful for debugging.

### 4.4 Agent Invocation (_run_agent_streaming)

    def _run_agent_streaming(session_id, msg_text, model, workspace, stream_id):

1. Fetches session from SESSIONS (not from disk -- session was just updated by /api/chat/start)
2. Sets TERMINAL_CWD, HERMES_EXEC_ASK, HERMES_SESSION_KEY env vars
3. Creates AIAgent with:
   - model=model, platform='cli', quiet_mode=True
   - enabled_toolsets=CLI_TOOLSETS (from config.yaml or hardcoded default)
   - session_id=session_id
   - stream_delta_callback=on_token (fires per token)
   - tool_progress_callback=on_tool (fires per tool invocation)
4. Calls agent.run_conversation(user_message=msg_text, conversation_history=s.messages,
                                 task_id=session_id)
   NOTE: keyword is task_id NOT session_id (common mistake, documented in skill)
5. On return: updates s.messages, calls title_from(), saves session
6. Puts ('done', {session: ...}) into queue
7. Finally block: restores env vars, pops stream_id from STREAMS

on_token callback:
    if text is None: return  # end-of-stream sentinel from AIAgent
    put('token', {'text': text})

on_tool callback:
    put('tool', {'name': name, 'preview': preview})
    # Also immediately surface any pending approval:
    if has_pending(session_id):
        with _lock: p = dict(_pending.get(session_id, {}))
        if p: put('approval', p)

The approval surface-on-tool logic means approvals appear immediately after the tool
fires (within the same SSE stream), without waiting for the next poll cycle.

### 4.5 Approval System Integration

The approval system uses the existing Hermes gateway module at tools/approval.py.
All state lives in module-level variables in that file:

    _pending = {}        dict: session_key -> pending_entry_dict
    _lock = Lock()       protects _pending
    _permanent_approved  set of permanently approved pattern keys

Because server.py imports tools.approval at module load time and everything runs in the
same process, this state IS shared between HTTP threads and agent daemon threads.

Important: this only works because Python imports are cached (sys.modules). The same
module object is used everywhere. If the approval module were ever imported in a subprocess
or via importlib.reload(), this would break.

GET /api/approval/pending:
    - Peeks at _pending[sid] without removing it
    - Returns {pending: entry} or {pending: null}
    - Called by the browser every 1500ms while S.busy is true (polling fallback)

POST /api/approval/respond:
    - Pops _pending[sid] (removes it)
    - For choice "once" or "session": calls approve_session(sid, pattern_key) for each key
    - For choice "always": calls approve_session + approve_permanent + save_permanent_allowlist
    - For choice "deny": just pops, does nothing (agent gets denied result)
    - Returns {ok: true, choice: choice}

### 4.6 File Upload Parser

parse_multipart(rfile, content_type, content_length):
    - Reads all content_length bytes from rfile into memory (up to MAX_UPLOAD_BYTES, default 20MB, env-overridable via HERMES_WEBUI_MAX_UPLOAD_MB)
    - Extracts boundary from Content-Type header
    - Splits raw bytes on b'--' + boundary
    - For each part: parses MIME headers via email.parser.HeaderParser
    - Returns (fields, files) where fields is {name: value} and files is {name: (filename, bytes)}

handle_upload(handler):
    - Calls parse_multipart()
    - Validates: file field present, filename present, session exists
    - Sanitizes filename: replaces non-word chars with _, truncates to 200 chars
    - Writes bytes to session.workspace / safe_name
    - Returns {filename, path, size}

Why not cgi.FieldStorage:
    - Deprecated in Python 3.11+
    - Broken for binary files (silently corrupts or throws)
    - The manual parser handles all file types correctly

### 4.7 File System Operations

safe_resolve(root, requested):
    - Resolves requested path relative to root
    - Calls .relative_to(root) to assert the result is inside root
    - Raises ValueError on path traversal (../../etc/passwd)

list_dir(workspace, rel='.'):
    - Calls safe_resolve, then iterdir()
    - Sorts: directories first, then files, case-insensitive alpha within each group
    - Returns up to 200 entries with {name, path, type, size}

read_file_content(workspace, rel):
    - Calls safe_resolve
    - Enforces MAX_FILE_BYTES = 200KB size limit
    - Reads as UTF-8 with errors='replace' (binary files show replacement chars)
    - Returns {path, content, size, lines}

### 4.8 Persistent Goal Profile Boundary

`api/goals.py` exposes the WebUI `/goal` command payloads and post-turn evaluation hook.
Hermes Agent's native `GoalManager` is the authoritative owner of goal evaluation,
continuation decisions, wait barriers, failure counters, contracts, subgoals, and
`state.db` persistence.

For a profile-scoped WebUI session, the bridge delegates only when the Agent exposes
both the context-local `set_hermes_home_override()` API and call-time default
`SessionDB` path resolution. The bridge probes the resolved default path under the
selected context before constructing the native manager, then binds that profile's
Hermes home before every native call. The override is reset in a `finally` block after
every operation, so concurrent sessions using the same session ID under different
profiles cannot cross-read or cross-write goal state. Goal snapshot rollback uses the
same scoped native persistence path.

Older Hermes Agent versions that lack either capability continue through
`_LegacyProfileGoalManager`, which pins persistence to the selected profile's explicit
`state.db` path. This includes intermediate versions whose context API is present but
whose default `SessionDB()` path remains frozen at module import. Keep this fallback
compatibility-only: new goal semantics belong in Hermes Agent's native manager rather
than a second WebUI implementation.


### 4.9 Hermes Agent Moved-Name Compatibility

Hermes Agent owns its module layout. Its September 2026 decomposition moved names the
WebUI uses (for example `tools.approval.set_current_session_key` to
`tools.approval_context`) into `<stem>_<topic>` sibling modules. The old paths resolve
only through temporary PLUGIN-COMPAT `__getattr__` pointers that emit
`HermesPluginCompatWarning` and are removed on schedule. The Agent's
`compat_manifest.json` is the authoritative map of what moved where.

WebUI code reaches a moved name only through
`api.agent_compat.agent_attr(owner, name, home, default=...)`, which resolves in this
order:

1. the owner module's own namespace: pre-split Agents, and tests that stub the original
   module in `sys.modules` or patch the name onto it;
2. the `home` module: split Agents, with or without the old-path pointer (no warning);
3. plain attribute access on the owner: non-module test doubles.

It raises like the import it replaces (or returns `default`), so each call site keeps its
existing fallback. Current users: approval session identity and MCP discovery
(`streaming.py`), `/reload-mcp` (`commands.py`), MCP runtime status (`routes.py`), Claude
Code credential linking (`oauth.py`), LM Studio reasoning options (`config.py`), and
kanban connections and dispatch (`kanban_bridge.py`).

Import names that are still native to their module directly. Never
`from <old module> import <moved name>`, and never feature-detect a moved name with
`hasattr`/`getattr` on the old module: once the pointers are removed those silently turn
"moved" into "missing" behind the call sites' broad `except` blocks. When a later Agent
split moves another name, route it through `agent_attr` and add pre-split and
pointer-removed cases to `tests/test_agent_compat.py`. The resolver is
compatibility-only: delete it, and import directly from the new homes, once the WebUI
stops supporting Agents that predate the split.

### 4.10 MCP Runtime Profile Boundary

Hermes Agent owns the in-process MCP ledger. It keys a connection by
`(profile_home_key, name)` and registers its tools in that profile's registry overlay
only when the calling task serves a *routed* profile: the context-local Hermes-home
override differs from the process home. Otherwise the connection uses the bare server
name and the global registry slot, which belong to the process profile.

- `api.profiles._set_hermes_home()` is the single writer of the process-profile home:
  startup (`init_profile_state()`) and `switch_profile(process_wide=True)` both go
  through it, so `get_process_profile_home()` and the Agent pin
  (`hermes_constants.pin_process_hermes_home()`, when the Agent provides it) are updated
  in the same step as `HERMES_HOME`. Streaming turns still mirror their profile into
  `os.environ['HERMES_HOME']` for legacy readers; without the pin, that mirror makes a
  turn's own profile look like the process profile, so same-named servers of different
  profiles share one bare-name connection.
- `/api/mcp/servers`, `/api/mcp/tools`, `/api/notes/sources` and `/reload-mcp` run
  their Agent calls inside `api.mcp_runtime.mcp_runtime_scope()`, which binds the
  request profile's home and secret scope (root profile included) without touching
  `os.environ`. Status, tool count and inventory are read from one scope; the inventory
  lists only tools in that profile's own registry slot for servers it configures.
- A connection *serves* a profile when that profile owns it (`_server_scope_keys`, else
  the scope in the key) or adopted it (`_server_tool_scopes`, an identical shared
  connection). `api.mcp_runtime.ledger_key_serves_view()` is the one predicate for
  status, inventory and the reload summary. The Agent's launch-profile view (scope
  `None`) is process-wide, so `filter_runtime_status_to_view()` downgrades
  `get_mcp_status()` rows of servers the root profile does not serve to `configured`
  rather than showing a routed profile's connection, tool count or connect error.
- The scope is trusted only when the Agent's routing decision matches the profile WebUI
  resolved. When it cannot be confirmed (for example a same-profile turn's mirror on an
  Agent without the pin), status and inventory withhold runtime data
  (`runtime_scope: "unavailable"`, shown as a notice in the MCP panel) and
  `/reload-mcp` refuses instead of resetting another owner's connection.
- `/reload-mcp` calls `shutdown_mcp_servers(scope=..., names=...)` with the profile's
  own scope and the names of its live connections; `scope=None` without `names` is the
  process-wide wildcard and is used only with Agents that predate profile-scoped MCP
  (`runtime_scope: "legacy_process"`). A scoped shutdown only clears connect backoff for
  the live keys it tears down, so WebUI also drops the profile's own cooldown/error
  entries (`clear_profile_connect_cooldowns()`) before rediscovery: a server that failed
  to spawn is retried by the reload, as the wildcard did, without touching another
  owner's backoff.

Status and inventory stay passive: they never start or probe an MCP server. Ledger key
helpers resolve to Hermes Agent's `tools.mcp_tool_scope` when present so the key shape
has one owner; the local fallbacks only cover Agents that predate that module.

#### MCP configuration writes

MCP create/update, toggle and delete are separate from Agent runtime ownership.
Each edit resolves the existing `_get_config_path()` once under `_cfg_lock`,
reads a private raw YAML mapping, and commits to that same path with the existing
atomic writer. `HERMES_CONFIG_PATH` keeps its documented precedence; this does
not redirect operator-configured files or change profile resolution.

Raw `${ENV_VAR}` references, unrelated configuration and masked credentials keep
their original stored values. YAML-aliased containers and the selected server
entry are detached before mutation so an edit cannot change a sibling or template. Runtime-expanded cache dictionaries are never the
write source. An unreadable, malformed or non-mapping existing document aborts
without overwriting it; a missing/empty document can be initialized. Failed disk
writes do not publish uncommitted mutations into the runtime cache. Reloading
that cache and sending HTTP responses happen after the lock is released.

This transaction serializes cooperating writes/reloads in one WebUI process.
It does not lock out other processes or provide Agent status/schema/dispatch
isolation; those remain the runtime boundary described above.

### 4.11 Model Catalog Rebuild Budget and Probe Scheduling

The model picker's catalog (`GET /api/models`) is produced by one cold rebuild that
live-probes providers. A probe is a network call to a provider the WebUI may not be able
to reach — a LAN LM Studio/Ollama host is the usual case, because the probe runs in the
server process rather than the browser — so the rebuild runs on a daemon worker under a
wall-clock budget:

| Knob | Default | Meaning |
| --- | --- | --- |
| `HERMES_WEBUI_MODELS_REBUILD_BUDGET` | `4` (seconds) | Window a foreground caller waits for a cold rebuild. `0` restores the legacy synchronous unbounded rebuild. |
| `CUSTOM_MODELS_ENDPOINT_TIMEOUT_SECONDS` | `5.0` | Per-endpoint cap for a custom provider `/v1/models` probe. |
| `CUSTOM_MODELS_ATTEMPT_ONLY_TIMEOUT_SECONDS` | `0.01` | Attempt-only timeout for a probe reached after the window is already spent while the caller is still waiting. Not a per-probe minimum and not a slice — see below. |

Within the window the rebuild behaves normally; past it the caller is served a fallback
(last-known disk cache, else a network-free static catalog) while the worker keeps going so
the refresh lands out-of-band for the next caller.

Custom endpoints are probed **serially**: the active `model.base_url` first, then each
named `custom_providers` entry in config order, then the LM Studio provider-group
fallback. `_CustomProbeSchedule` in `api/config.py` hands each of those probes a fair
slice of the *remaining* window instead of letting one probe take the whole per-endpoint
cap, so an unreachable endpoint cannot leave the reachable providers behind it with no
in-band probe at all (#7481).

- Each slice is `min(cap, left / (remaining + 0.1))`, with **no lower bound**. The fractional
  slot reserves headroom without halving a lone target's window. Unused time is lent to
  later probes; the matching active/LM Studio target does not reserve a duplicate slot.
  Wall-clock overhead can still cross the foreground deadline. A floor would make
  the chain's cumulative spend grow with the endpoint count, and `custom_providers` has no
  count limit, so a long enough chain of dead endpoints could again outspend the window and
  push the reachable providers behind it out of the in-band rebuild.
- The window belongs to the **caller, not to the chain**. One absolute deadline is captured
  before the worker and the foreground wait start and is handed to `_CustomProbeSchedule`;
  the foreground waits only `max(0, deadline - now)`. A schedule that minted its own deadline
  at construction — deep inside the worker, after provider detection, the live id lookups and
  the profile rebind — charged that discovery work to the caller's wait *and* granted it to
  the chain again, so the chain could still be probing after the caller had already been
  served the over-budget fallback, and the reachable provider landed out-of-band at best.
- The two states that keep the unthrottled per-endpoint cap are stated explicitly rather
  than inferred from the clock, because a spent window says nothing about whether anyone is
  still waiting:
  - the legacy unbounded path (budget `0`), which has no window to share;
  - the out-of-band continuation — the worker still probing after the foreground caller
    gave up and served its fallback. It is recognised through an explicit signal (the
    caller sets the event when it stops waiting) and is the only in-process state allowed
    to spend past the window. The narrow race where a probe finds the window spent while
    the caller *is* still waiting is not that state: it gets the attempt-only timeout
    above, never the cap.
- A slice can truncate healthy endpoints even in short chains. Such timeouts are not
  reported as unreachable and the partial catalog is never cached in memory or on disk.
  The same worker retries truncated targets once at the full endpoint cap after the
  foreground returns, retaining successful probes and publishing the complete catalog
  through the existing generation, source-identity, ownership and durable fences.
- An endpoint is probed **once per rebuild, except for that full-cap retry**. The three live-probe consumers
  (active `model.base_url`, named `custom_providers`, LM Studio provider-group fallback)
  share a per-rebuild memo keyed by the complete request URL (path slashes and query
  preserved) plus the Authorization header sent, so the
  common config where the active endpoint and `providers.lmstudio.base_url` are the same
  LAN host no longer pays that host's connect timeout twice, and two named entries on one
  endpoint probe it once. A different URL — or the same URL with a different key, which can
  change the outcome — is still its own probe, and the memo is consulted only after the
  per-endpoint SSRF/authentication checks, so a call that would have been refused still is.
- Probe order, per-endpoint SSRF and authentication rules, and the per-endpoint cap are
  preserved.

Publication is ordered by **generation, not by wall clock**. Each cold rebuild takes the
next sequence number (`_allocate_models_rebuild_seq`), and a result is dropped when it is
older than the newest *allocated* generation (`_models_rebuild_seq`) — in which case it also
leaves the build flag alone rather than clearing it, because that flag now belongs to the
newer rebuild. This matters for the out-of-band publisher, which outlives the
foreground caller: without the guard it could resurrect a superseded
catalog over a newer one. A timestamp comparison cannot express the ordering, because an
older build can publish *after* a newer build has already started.

The fence is the latest **allocated** generation rather than the latest *published* one
because `invalidate_models_cache()` clears `_cache_build_in_progress` without cancelling an
in-flight worker: a newer rebuild can be allocated while an older one is still running. If
the older worker finishes first, a published-sequence comparison would let it publish the
invalidated catalog and release the flag that now belongs to the newer rebuild. Comparing
against the allocated generation rejects it, so invalidation is a real freshness boundary,
and a newer rebuild that then fails leaves the cache empty instead of resurrecting the
invalidated catalog.

Both `invalidate_models_cache()` and the provider-scoped invalidator used by
`/api/models/refresh` share one epoch/owner reset. They advance the allocated generation,
clear memory and provenance, evict the relevant credential pools before admission reopens,
retire the in-flight owner, and delete the durable cache.
Every build already running becomes superseded *even when no successor rebuild is ever
allocated*; otherwise a delayed worker could repopulate the cleared catalog under a
fresh-looking fingerprint. Disk snapshots read before taking the catalog lock (including
the session-visit warmer) are published only if their captured epoch still matches: a
preloaded fresh candidate whose epoch moved is dropped rather than published under the
current fingerprint. The *degraded* stale fallback is deliberately not fenced — it is
returned to a caller that already stopped waiting and is never published to memory, so
discarding it would only swap a stale-but-real answer for a static catalog.

A build's **identity is captured when it starts and re-validated when it publishes**, in
memory and at the durable commit: the source fingerprint (`_models_cache_source_fingerprint`
— config, auth store and provider catalog; its `config_yaml` axis is the profile-specific
config path, so it fences a foreign profile too) plus the profile name. A build that outlives
a config edit describes sources that no longer exist, so its result is dropped instead of
being published under the *current* fingerprint. The check fails closed — an identity that
cannot be read is not a match — and disk publication records the fingerprint the build READ,
never a recomputed one.

Ownership of the single-flight slot is explicit too: the completion path clears
`_cache_build_in_progress` only when the completing build is still the newest allocated
generation, including on the error paths and after the disk I/O. A superseded publisher
therefore cannot admit a third rebuild beside the newer one it lost to.

The **durable commit is fenced separately from the in-memory one**, because the file write
runs with the catalog lock released (a disk write must not hold it). Each build writes its
own temp file — unique per build and thread, in the destination directory so the commit stays
a same-filesystem atomic rename — and the rename is serialized by
`_models_cache_disk_commit_lock` after re-checking the accepted generation, the last
committed generation (`_models_disk_committed_seq`) and the build's source identity.
The catalog lock remains held from that check **through** rename; invalidation takes the
same fixed order (disk-commit lock, then catalog lock) through deletion, so an admitted
writer cannot restore a file after invalidation returns. A superseded or re-sourced
commit discards its temp file and leaves the durable catalog to the build that won.

**The two locks have one order everywhere: disk-commit then catalog.** The writer and the
invalidator both take them that way, so a caller that takes them in the opposite order is a
deadlock, not a latency bug — and both acquisitions are unbounded in production. A foreground
publisher used to: `get_available_models` owns the catalog lock across its whole cold path,
and its synchronous, within-budget and budget-boundary winners called
`_save_models_cache_to_disk` from inside that ownership, i.e. catalog → commit. A publisher
blocked on the commit mutex an invalidator held, with that invalidator then blocked on the
catalog lock the publisher owned, waited on each other forever, so a `/api/models` load and a
config-save/`/api/models/refresh` invalidation could each hang (#7481 review). The foreground
paths therefore do not commit inline: the catalog lock still spans the whole cold path,
including the foreground wait and memory publication (owner, source identity and the
absolute deadline are read there too). Only the durable commit moves outside: it is
**queued** and run by
`_DeferredCatalogPublication` on its way out — after the catalog lock has been released — by
`_commit_models_cache_to_disk_after_lock`. The caller still gets the cache and the durable
file populated before `get_available_models` returns, and the single-flight release rides
with the queued commit, so ownership still spans the durable write. The out-of-band worker
commits directly, which is correct because it holds no catalog lock by then.

### 4.12 Insights Period Endpoint (`/api/insights`)

`GET /api/insights` reports usage analytics for one time window. The window is
selected by query parameters, and the response echoes the window it actually
served through `mode` (`"trailing"` or `"custom"`). Totals and the daily series
are always computed over the same resolved interval. Data comes from the WebUI
session index plus non-WebUI rows in the active profile's `state.db`, when that
database exists. The optional `sync_to_insights` setting mirrors WebUI usage
into `state.db`; it does not control whether this endpoint includes CLI rows.

Window selection:

- `days=N` — trailing window of the last `N` days. This is what the panel's
  7/30/90/365 presets send, and the fallback when no absolute bound is usable.
- `start=…` / `end=…` — an absolute window. Each bound is either an exact Unix
  epoch timestamp in seconds or a `YYYY-MM-DD` calendar date. A supplied
  `start` with no `end` runs to the server clock. A supplied `end` with no
  `start` back-steps the start by 30 days using the bound's own arithmetic: a
  `YYYY-MM-DD` end subtracts 30 calendar days (local midnight to local
  midnight, DST-safe), while a numeric end subtracts exactly `30 * 86400`
  seconds — so across a daylight-saving change a numeric end's default start can
  land on a different local date than the calendar one would.
- The **Custom range…** selection sends the two `<input type=date>` values as
  raw `YYYY-MM-DD` strings, not epoch seconds, so the server reads them in its
  own timezone and a browser in another timezone cannot shift the selected
  calendar day. The panel defaults the inputs to the last 30 calendar days only
  when no range has been picked yet, so preset → Custom never erases a chosen
  range.

Bounds and fallbacks:

- A `YYYY-MM-DD` bound selects a whole local calendar day (start = that day's
  local midnight; an end date's exclusive stop is the next local midnight,
  except a date equal to today, which clamps to the server clock because that
  day is not over). An epoch bound keeps its exact `[start, end)` precision.
  Bounds are swapped if supplied reversed.
- The window never extends into the future: an `end` beyond the server clock
  is clamped to `now`.
- Windows are clamped to five calendar years so the daily series cannot grow
  unbounded.
- The request fails closed to the trailing `days` window (`mode: "trailing"`)
  when an absolute bound cannot be served faithfully: a supplied bound that is
  unparseable (e.g. `2026-02-31`) or out of the supported epoch range, a
  pre-epoch date (Chromium's date input accepts `0001-…`, and no session
  predates 1970), or a strictly-future start. A supplied-but-invalid bound is
  never treated as an omitted one, so a rejected request cannot fabricate an
  interval the caller did not ask for. An explicit zero-length window pinned to
  the clock itself (`start == now`) stays an empty custom interval rather than
  silently serving the trailing window.

### 4.12 Project Bindings (`/api/projects/bind`)

A session project can carry **bindings**: a set of workspaces (one of them the
default), a model, and — API-only since the dialog row is hidden and no session
applies it yet — a stored reasoning effort. The chip's quick-create (`+`) button, and the top-level New Chat button
while that project filter is active, open a new session already configured for
the project's context. Right-click
a project chip and pick **Project settings…** to edit them: one row in the chip
menu (no inline summary, no per-axis unbind rows), a dialog built on the shared
`.app-dialog*` classes (skins, Escape, focus trap) that stays below the shared
app dialog's z-index so a prompt it opens stacks on top, and a menu clamped to
the viewport.

`POST /api/projects/bind` updates a single project by `project_id`. Every body
field is optional and only the supplied ones are touched:

- `workspaces: [str]` — replaces the full bound list. Each entry passes the
  same trusted-path check as `/api/session/new` (`validate_workspace_to_add`
  then `resolve_trusted_workspace`) and is auto-registered in the saved
  workspace list, so a path outside the default root can be bound in one step.
  Entries are de-duplicated, keeping first-seen order. `null` clears the list
  (and the default with it).
- `default_workspace: str` — the workspace a new session starts in. It must be
  a member of `workspaces`; a value outside the list is auto-added so the
  invariant "`default_workspace` ∈ `workspaces`" always holds. Removing the
  workspace that was the default also drops the default.
- `workspace: str` — the legacy single-workspace field from before
  multi-workspace bindings. It is still accepted and kept in sync as
  `workspaces: [w]`, so pre-existing rows that only set `workspace` keep
  working; `_project_workspaces` reads the list first and falls back to it.
- `auto_assign: bool` — accepted and **stored but dormant**. The backfill
  sweep it used to drive, the dialog toggle that set it and the
  workspace-keyed filing of new sessions were split out into a follow-up PR, so
  this build reads the stored value nowhere. It is shape-checked (a JSON
  boolean) in the request pre-flight, like `reasoning_effort`, and `null`/`false`
  still clears it.
- `model` / `model_provider` / `reasoning_effort` — single-value bindings per
  project; `null` clears that axis (the project is then unbound on it). The
  dialog renders the model row only: it never submits `reasoning_effort`, so
  saving a binding PRESERVES an existing effort value instead of clearing it —
  and, since the UX re-gate of 2026-10-08, no session applies that stored value
  either (see below).

`reasoning_effort` is **stored but dormant**. `/api/projects/bind` still accepts
it (and `null` still clears it), and the dialog still renders no row for it
(re-gate 2026-10-07) — but since the UX re-gate of 2026-10-08 nothing forwards
it into a new session, so creating a project-bound session no longer changes
anything effort-related. The only mechanism it could use is the **profile-wide**
preference: `POST /api/reasoning` persists one shared `agent.reasoning_effort`
value in the active profile's `config.yaml` — the same key the CLI `/reasoning`
and the composer's effort chip use. The bound `model` / `model_provider` only
*interpret* that single value (they select which ladder applies); they do not
get separately stored effort preferences, so two projects bound to different
models still share one effort setting. Applying a project's stored effort
therefore moved the effective effort of every other session and project in that
profile, while the dialog offered no way to see or clear the value — it read as
a silent profile-wide change behind a chip that says *Default* — so
`_projectBindingsForNewSession` stopped forwarding it (UX re-gate
2026-10-08T23:39:33Z, item A). The apply branch in `newSession` stays in place,
dormant, for per-session effort (#7881), which will re-supply the option; the
stored binding itself is still what that future mechanism will read.

The endpoint only binds a project its own profile owns (`_profiles_match`,
otherwise 404), mirroring the `/api/session/new` profile boundary. The stored
fields ride along in the plain `/api/projects` payload (the raw project rows),
so the sidebar can render the chip menu row and the dialog without a second
request.

Where the bindings take effect:

- **Quick-create and New Chat with an active project filter** —
  `_projectBindingsForNewSession` forwards the default workspace (falling back
  to the first bound workspace, then the legacy `workspace`) plus `model` and
  `model_provider` as `newSession` options — deliberately NOT `reasoning_effort`
  (see above). Only bound
  axes are forwarded, and only when the caller did not pass an explicit value,
  so the chip's own `+` click (which passes its own `project_id`) is never
  double-applied.
- **Profile boundary** — a NAMED-profile project only claims sessions from its
  own profile; the root/default project claims default-profile (and unprofiled
  legacy) rows. `_profiles_match` handles the renamed-root alias for the bind.

### 4.13 External Skill Directories per Profile

The Agent's `get_external_skills_dirs()` reads `skills.external_dirs` from the
process profile's `config.yaml`. Skills API lookups are per request, so
`_active_skill_search_dirs()` in `api/routes.py` calls
`api.skill_runtime.profile_external_skill_dirs()` for the profile that owns the
request's local skills dir instead. It reads the request profile's own config and resolves each entry as the
Agent does: `$VAR`/`${VAR}` in one pass (an unknown variable stays literal), `~`,
relative paths from the profile home, the local `skills/` dir and missing
directories skipped. Variables come from `profile_env_binding()` (§8.1), with
`HOME` set to the WebUI's shell home. The live process environment is never read.


---

## 5. Frontend Architecture: Current State

### 5.1 Structure

The frontend is served from static/ as separate files: one HTML template, one CSS file,
and multiple JavaScript modules. External dependencies include Prism.js (syntax
highlighting), Mermaid.js (diagrams), xterm.js, and KaTeX assets loaded with the
current static template's integrity/CSP assumptions.

Core JS modules loaded by the app include:
  1. ui.js         (~7216 lines) DOM helpers, renderMd, tool card rendering, global state
  2. workspace.js  (~369 lines) File tree, preview, file operations
  3. sessions.js  (~3517 lines) Session CRUD, list rendering, search, SVG icons, dropdown actions, project picker
  4. messages.js  (~2301 lines) send(), SSE event handlers, approval, transcript
  5. panels.js    (~6480 lines) Cron, skills, memory, workspace, profiles, todo, settings
  6. commands.js  (~1302 lines) Slash command registry, parser, autocomplete dropdown
  7. boot.js      (~1607 lines) Event wiring + boot IIFE

sessions.js defines an `ICONS` constant at module level with hardcoded SVG strings for all
session action buttons (pin, unpin, folder, archive, unarchive, duplicate, trash). All icons
inherit `currentColor` for consistent theming.

Three-panel layout (in static/index.html):

    <aside class="sidebar">    Left panel: session list, nav tabs, sidebar-footer Hermes WebUI trigger
    <main class="main">        Center: topbar, messages area, approval card, composer
    <aside class="rightpanel"> Right panel: workspace file tree and file preview

Composer footer layout (current):

    left cluster   attach button, mic button, per-conversation model selector
    right cluster  compact circular context-usage badge, send button

The model selector is still the authoritative control for new-session creation
and session updates; it was moved out of the sidebar so model choice feels scoped
to the active conversation rather than a global app setting.

### 5.2 Global State

    const S = {
      session:      null,   // current Session compact dict (includes model, workspace, title)
      messages:     [],     // full messages array for current session
      entries:      [],     // current directory listing
      busy:         false,  // true while agent is running (disables Send button)
      pendingFiles: []      // File objects queued for upload with next message
    }

    const INFLIGHT = {}
    // keyed by session_id while a request is in-flight for that session
    // value: {messages: [...snapshot...], uploaded: [...filenames...]}
    // Purpose: if user switches sessions while a request is pending,
    //   switching back shows the in-progress state instead of the saved state

### 5.3 Key Functions Reference

Session management:
    newSession()          POST /api/session/new, update S.session, save to localStorage
    loadSession(sid)      GET /api/session?session_id=X (initial load uses the
                          bounded tail `msg_limit=30`; jump-to-start and outline
                          jump pass `msg_limit=all`), check INFLIGHT first, update S
    deleteSession(sid)    POST /api/session/delete, handle active/inactive cases correctly
    renderSessionList()   GET /api/sessions, rebuild #sessionList DOM

Chat:
    send()                Main action: upload files, POST /api/chat/start, open EventSource
    uploadPendingFiles()  Upload each file in S.pendingFiles, return filenames array
    appendThinking()      Adds three-dot animation to message list
    removeThinking()      Removes thinking dots (called on first token or on error)

Rendering:
    renderMessages()      Full rebuild of #msgInner from S.messages
    renderMd(raw)         Homegrown markdown renderer (see 5.4 for known gaps)
    syncTopbar()          Updates topbar title, meta, model chip, workspace chip
    renderTray()          Updates attach tray showing pending files

Approval:
    showApprovalCard(p)   Shows the approval card with command/description text
    hideApprovalCard()    Hides approval card, clears text
    respondApproval(ch)   POST /api/approval/respond, hide card
    startApprovalPolling  setInterval 1500ms GET /api/approval/pending
    stopApprovalPolling   clearInterval

UI helpers:
    setStatus(t)          Fallback helper: shows a toast for non-chat status/error messages
    setComposerStatus(t)  Updates the inline composer status label for turn-scoped states
    setBusy(v)            Sets S.busy, disables/enables Send button, clears status on false
    showToast(msg, ms)    Bottom-center fade toast (default 2800ms)
    showConfirmDialog(o)  Shared in-app confirmation modal, resolves true/false
    showPromptDialog(o)   Shared in-app input modal, resolves string/null
    autoResize()          Auto-resize #msg textarea up to 200px

Dialog policy:
    Native browser confirm()/prompt() are not used in the Web UI.
    Destructive actions use showConfirmDialog(...), then a toast on success.
    Lightweight naming flows (new file/folder/project) use showPromptDialog(...).

Files:
    loadDir(path)         GET /api/list, rebuild #fileTree
    openFile(path)        GET /api/file, show in #previewArea

Transcript:
    transcript()          Builds markdown string from S.messages for download

Boot IIFE:
    localStorage key 'hermes-webui-session' stores last session_id
    On load: try to loadSession(saved), fall back to empty state if missing or fails
    NEVER auto-creates a session on boot

### 5.4 Markdown Renderer (renderMd)

A hand-rolled regex chain with HTML safety. Processes in this order:

Pre-pass (v0.18.1):
0a. Stash fenced code blocks and backtick spans (fence_stash array)
0b. Convert safe HTML tags to markdown equivalents:
    <strong>/<b> -> **text**, <em>/<i> -> *text*, <code> -> `text`, <br> -> newline
0c. Restore stashed code blocks

Pipeline:
1. Mermaid blocks (```mermaid ... ```) -> <div class="mermaid-block">
2. Code blocks (``` lang ... ```) -> <pre><code> with language header
3. Inline code (`...`) -> <code>
4. Bold+italic (***..***) -> <strong><em>
5. Bold (**...**) -> <strong>
6. Italic (*...*) -> <em>
7. Headings (# ## ###) -> <h1> <h2> <h3> (uses inlineMd() for content)
8. Horizontal rules (---+) -> <hr>
9. Blockquotes (> ...) -> <blockquote> (uses inlineMd() for content)
10. Unordered lists (- or * or + at line start) -> <ul><li> (uses inlineMd())
11. Ordered lists (N. at line start) -> <ol><li> (uses inlineMd())
12. Links ([text](https://...)) -> <a href target=_blank>
13. Tables (| col | col |) -> <table>
14. Safety net: escape any HTML tag not in SAFE_TAGS allowlist via esc()
15. Paragraph wrapping: remaining double-newline-separated blocks -> <p>

inlineMd() helper (v0.18.1):
    Processes inline bold/italic/code/links within list items, blockquotes,
    and headings. Escapes unknown tags via SAFE_INLINE allowlist. Replaces
    the old direct esc() calls which would double-escape pre-pass output.

SAFE_TAGS allowlist:
    strong, em, code, pre, h1-6, ul, ol, li, table, thead, tbody, tr, th,
    td, hr, blockquote, p, br, a, div. Everything else is escaped.

Known gaps:
- Nested lists: single regex pass, multi-level indentation not handled
- Mixed bold+link in same line: may produce garbled output

### 5.5 Model Label Resolution (Fixed in Sprint 1, reused by composer selector)

B3 was resolved in Sprint 1. Current code uses a MODEL_LABELS dict:

    const MODEL_LABELS = {
      'openai/gpt-5.4-mini': 'GPT-5.4 Mini', 'openai/gpt-4o': 'GPT-4o',
      'openai/o3': 'o3', 'openai/o4-mini': 'o4-mini',
      'anthropic/claude-sonnet-4.6': 'Sonnet 4.6', 'anthropic/claude-sonnet-4-5': 'Sonnet 4.5',
      'anthropic/claude-haiku-3-5': 'Haiku 3.5', 'google/gemini-2.5-pro': 'Gemini 2.5 Pro',
      'deepseek/deepseek-chat-v3-0324': 'DeepSeek V3', 'meta-llama/llama-4-scout': 'Llama 4 Scout',
    };
    getModelLabel(m) => MODEL_LABELS[m] || (m.split('/').pop() || 'Unknown');

Fallback: any unlisted model shows its short ID (after the last /) rather than a wrong label.
To add a new model: add an entry to MODEL_LABELS and add an <option> to the composer footer <select>.

### 5.6 Session Delete Rules (from skill)

These rules are critical. GPT-5.4-mini has repeatedly re-introduced broken versions.

1. deleteSession() NEVER calls newSession(). Deleting does not create.
2. If deleted session was active AND other sessions exist: load sessions[0] (most recent).
3. If deleted session was active AND no sessions remain: show empty state.
4. If deleted session was not active: just re-render the list.
5. Always show toast("Conversation deleted") after any delete.

### 5.7 Send() Session Guard

Before any async operations in send():
    const activeSid = S.session.session_id;

After the agent completes:
    if (S.session && S.session.session_id === activeSid) {
      // apply result, re-render
      setBusy(false);
    } else {
      // user switched sessions mid-flight
      // only refresh sidebar, do NOT call setBusy(false) on the new session
      await renderSessionList();
    }

This prevents a session switch mid-flight from either clobbering the new session's state
or unlocking the Send button on the wrong session.

---

## 6. Data Flow: Full Chat Round Trip

Step-by-step trace of what happens when you type a message and press Send:

1.  User types, presses Enter. send() is called.
2.  Guard: return if (!text && !pendingFiles) || S.busy
3.  If S.session is null: await newSession(), await renderSessionList()
4.  Capture activeSid = S.session.session_id (before any awaits)
5.  uploadPendingFiles(): POST each file in S.pendingFiles to /api/upload
    - Shows upload progress bar
    - Clears S.pendingFiles on completion
    - Returns array of uploaded filenames
6.  Build msgText from text + file note
7.  Build userMsg {role:'user', content: displayText, attachments?: filenames}
8.  Push userMsg to S.messages, call renderMessages(), appendThinking()
9.  setBusy(true), setStatus('Hermes is thinking...')
10. INFLIGHT[activeSid] = {messages: [...S.messages], uploaded}
11. startApprovalPolling(activeSid)
12. POST /api/chat/start {session_id, message, model, workspace}
    Server: saves session, creates queue.Queue, starts daemon thread, returns {stream_id}
13. Browser opens EventSource('/api/chat/stream?stream_id=X')
14. In the SSE loop:
    - 'token': assistantText += d.text, ensureAssistantRow(), render markdown
    - 'tool': setStatus('tool name...')
    - 'approval': showApprovalCard(d)
    - 'done': sync S from d.session, renderMessages(), loadDir, renderSessionList,
               setBusy(false), delete INFLIGHT[activeSid]
    - 'error': show error message, setBusy(false)
    - es.onerror: handle network drops (show error, setBusy(false))
15. If approval needed: user clicks a button, respondApproval() fires
    POST /api/approval/respond -> server pops _pending, calls approve_*
    Agent retries the command (now is_approved() returns True) and continues

---

## 7. Dependency Map

server.py imports from api/ modules (config, helpers, models, workspace, upload, streaming).
The api/ modules in turn import Hermes internals:

    api/streaming.py imports:
      run_agent.AIAgent              Main agent class. Wraps LLM + tool execution.
    api/config.py imports:
      yaml                           Config loading.
    server.py imports:
      tools.approval.*               Module-level approval state (with graceful fallback).
    Standard library across all modules: json, os, re, sys, threading, time, traceback,
      uuid, http.server, pathlib, urllib.parse, email.parser, queue, collections

AIAgent constructor parameters used:

    model=               OpenRouter model ID string
    platform='cli'       Sets the platform context for tool selection
    quiet_mode=True      Suppresses agent's own stdout output
    enabled_toolsets=    List of toolset names from config.yaml
    session_id=          Used for tool state keying (memory, todos, etc.)
    stream_delta_callback=   Called per token delta (or None as sentinel)
    tool_progress_callback=  Called per tool invocation (name, preview, args)

AIAgent.run_conversation() parameters:

    user_message=           The human turn text
    conversation_history=   Prior messages list (OpenAI format)
    task_id=                Session ID (NOTE: NOT session_id=, it is task_id=)

Return value:

    {
      'messages': [...],          Full conversation including new turns
      'final_response': '...',    Last assistant text response
      'completed': True/False,    Whether the conversation completed normally
      ...other fields
    }

---

## 8. Configuration Loading

On startup, server.py reads ~/.hermes/config.yaml:

    cfg = yaml.safe_load(CONFIG_PATH.read_text())
    CLI_TOOLSETS = cfg.get('platform_toolsets', {}).get('cli', [...default...])

Default toolset list (hardcoded fallback):
    browser, clarify, code_execution, cronjob, delegation, file,
    image_gen, memory, session_search, skills, terminal, todo, tts, vision, web

The web UI always runs with the full CLI toolset. There is no per-session toolset
restriction from the UI yet (see ROADMAP.md Wave 4 for the plan).

### 8.1 `${VAR}` references: raw writes, bound reads (#8032, #8129)

`config.yaml` may hold `${VAR}` / `${env:VAR}` references to secrets (API keys,
base URLs, MCP headers). Two rules keep them references:

- **Writes go through the raw document.** A config writer loads the raw YAML
  (`_load_yaml_config_file_raw`), changes the keys it owns and saves that. It
  never saves a dict that came from the env-expanding reader, or a resolved
  secret ends up on disk in place of its reference. Re-submitting a displayed
  (resolved) value unchanged keeps the reference; a changed value is written as
  given.
- **Reads of a profile's raw document expand under that profile's binding.**
  Use `api.profiles.load_profile_config()` / `expand_profile_config()`. A named
  profile resolves against its own `.env` only. Root resolves against the
  launch-time snapshot `api.paths.STARTUP_ENV` under root's own `.env`, without
  the values a shell launcher sourced from a named launch home's `.env`
  (`_INITIAL_HERMES_HOME_DOTENV`). It never reads the live `os.environ`, which
  streaming turns and background workers overwrite with their own profile's
  values. A reference the binding cannot resolve stays literal and reads as
  absent.

`tests/test_issue8032_profile_env_binding.py` fails on any new raw config load
in `api/` that is not an allowlisted writer or loader internal.

### 8.2 Custom provider identity (slug)

A `custom_providers[]` entry is keyed by a slug minted from its `name`. That slug
is the identity handed to the agent (`custom:<slug>`) and the id the model picker
emits for the entry, so the two must agree or selecting a model does not reach its
endpoint. Two rules:

- **A name with ASCII identifier characters** (`[a-z0-9._-]`) is slugified by
  `_custom_provider_slug_from_name()`: lowercase, every run of other characters
  folded to `-`, so `Proxy Main` -> `custom:proxy-main` and `Foo (Bar)` ->
  `custom:foo-bar`. A name that has any of those characters is slugified this
  way even when some of them are stripped in the process. `_` and `.` ARE
  identifier characters, so `_` -> `custom:_` and `.` -> `custom:.`.
- **A name with none of them** (e.g. a pure-CJK name such as `晨光鑫遇专用`)
  keeps its own characters, because the agent's `custom_provider_slug()` does
  (`_agent_custom_provider_slug` mirrors it). Folding them away emptied the slug,
  and an empty slug is read as "no provider", so the whole entry vanished from
  the picker while the CLI kept using it (#8017). The fallback reproduces the
  agent vocabulary character for character, so a name whose spaces would
  normalize differently still resolves to the id the agent minted for it. The
  one exception is `:`: the qualified-model hint is `@custom:<name>:<model>`, and
  a name carrying one gives that string a segment the parser cannot attribute,
  so the endpoint vanishes and sending fails. A name with a `:` therefore takes
  the ASCII fold, and for a name whose fold is empty that is no identity at all:
  `晨光:鑫遇` mints nothing and stays uncatalogued, exactly as it does today.
  Nothing that routes before stops routing; the name simply is not advertised.
  The fallback also requires the name to carry a non-ASCII character: an
  all-ASCII name reaches it exactly when its fold was empty (`-`, `()`), and
  those minted nothing before either, so their behaviour is unchanged.
- **Existing owners come first.** A fallback-derived identity is admitted only
  when no pre-existing entry, `providers:` record or connection-owning `model:`
  block already owns that slug. A `providers:` record other than the generic
  `providers['custom']` owns one only through its own config key or its display
  `name`, the pair the selector matches that record by (`_unique_raw_provider_record`).
  Counting its other identity fields claimed a route the selector could never serve:
  the fallback entry was shadowed and no record served the slug at all, so both the
  catalog group and the named route disappeared.
  A record also reserves a slug only while selection could actually serve it
  (`_provider_record_may_own_slug`): non-empty, `enabled`, and declaring a connection
  field, the three checks `_select_custom_provider_record` applies to every candidate.
  An empty or switched-off `providers:` record still reserved its slug, which hid a
  complete fallback entry and left the named route with no endpoint at all. Each
  record is judged in the SPELLING selection judges it in, so a raw
  `providers:<key>` record that spells its endpoint `api` / `url` or its credential
  `api_key_env` (`_normalized_raw_provider_record`) reserves its slug the same way a
  record spelled `base_url` / `key_env` does, instead of leaving the slug free for a
  same-slug fallback entry to mint over it. The generic `providers['custom']` record
  reserves the slug the ACTIVE `model.provider` names, through the selector's last rung:
  master resolved such a route from that record, so an EXISTING configuration keeps its
  endpoint and account instead of moving, on upgrade, to a same-slug fallback entry's
  (maintainer MUST-FIX, r36). The one exception is the entry the picker's Save recorded:
  `set_hermes_default_model` writes `model.custom_provider_selection` = the provider it
  persisted plus the endpoint that entry declared, and while both still match
  (`_recorded_selection_covers_entry`) the record reserves nothing and the picked entry
  mints its identity, so the click is not sent back to the route it just left. Only a Save
  that MOVED the route records a selection: the provider it persists differs from the one
  the block was already on. An options-only Save posts the provider it found, selects no
  entry, and must leave the route exactly as it was, so the record is written for a pick and
  never for one of those; writing it anyway handed the slug to the entry on the next reload
  and the chat authenticated at that entry's endpoint where the route had been the record's
  (greptile P1, r37). The record
  is scoped to that one route: another provider, an entry whose own endpoint has been
  edited since, or no same-slug entry at all leaves the record owning the slug, and a Save
  naming no fallback entry drops the record. The record still owns the
  slug its own key or display name spells. A
  `model:` block reserves EVERY slug it names through any identity field
  (`provider_key`, `custom_provider`), not only the first, because selection accepts
  them all; and a block that authenticates through the resolved
  `CUSTOM_<SLUG>_API_KEY`, or through the host-paired credential the runtime accepts for
  its endpoint (`OPENAI_BASE_URL` / `OPENAI_API_KEY`), counts as credential-owning
  although it declares no credential source, so a same-endpoint entry cannot take over a
  credential the route already uses. The one
  exception is the slug's own keyed route `providers["custom:<slug>"]`, which keeps
  reserving its slug even when switched off, because selection answers that route with
  a terminal `missing` rather than falling through to another record.
  A config holding both `custom:晨光` and `晨光` (or a `providers: {"custom:晨光":
  ...}` record plus a legacy `晨光` list entry) keeps resolving the record it
  always did: the legacy name owns `晨光`, so the fallback entry mints nothing
  and is excluded from routing, catalog ownership and collision detection
  (`_unique_custom_provider_entry`). Without this, the new identity would turn a
  working config into `AmbiguousCustomProviderError` and silently re-point an
  existing keyed route at the other entry's endpoint and key. The `model:` arm
  counts only when it owns a real connection, and does NOT count while it is the
  route OF the entry rather than an authority of its own
  (`_model_block_mirrors_fallback_entry`). The Save path no longer copies a
  fallback entry's connection onto the `model:` block, on ANY save including a
  repeat save of the same selection, so the block it leaves behind declares no
  connection of its own and the entry keeps the identity, the
  endpoint and the credential: counting the block hid the entry the moment it was
  selected, and the next send used the keyless placeholder (401 against an
  authenticated endpoint). A block that declares a connection at a DIFFERENT
  endpoint is an authority of its own and the entry stays shadowed behind it.
  Endpoint equality is evidence only while at least one side declares no
  credential: two credentialed records at one URL can be two accounts, and URL
  equality cannot say which account a request should use, so a block with its own
  credential is never demoted behind a credentialed entry.

The connection a named route resolves and the slug it routes under are separate
answers. An EXACT fallback entry that declares no credential of its own and either
shares the configured model connection's endpoint or declares none keeps that
connection (`model.base_url` and `key_env`): before #8017 the entry minted nothing,
so `model:` served its declared model, and the exact-row rule returning the bare
entry instead sent `dummy-key` (401) or left the route
`custom_provider_endpoint_unresolved`.

The fallback is name-derived, not endpoint-derived: two providers sharing one
`base_url` are two identities and must stay two entries. The same rule governs
the API-key env var, and it is decided per RECORD rather than per id:
`_api_key_env_name()` keeps master's whole-id rule (so `custom:foo` and
`custom:custom_foo` stay distinct), while
`_custom_provider_record_may_take_convention_key()` refuses the shared
`CUSTOM_<SLUG>_API_KEY` lookup for a newly admitted fallback entry, whose id
sanitizes to the constant `CUSTOM` and so would otherwise read a variable that
belongs to another provider. An id cannot carry that distinction on its own: the
id `custom:晨光` is the same whether the user typed it or the fallback minted it,
and an ASCII id such as `custom:_` sanitizes to that same constant while being a
variable nobody else shares. A `model:` block that only serves a fallback entry is
refused on the same terms, and "only serves" covers the block the Save RETAINS: the
picker keeps the endpoint the block already served, so the block it leaves behind can be
a bare URL that repeats a keyless entry's own and holds no credential of its own, which
looks exactly like a user-authored named route. Reading the block as an authority there
handed the route another provider's `CUSTOM_CUSTOM_API_KEY` (every Unicode id sanitizes
to that one name) the moment the picker rewrote `model.provider` to the entry's id. That
one shared name is also why a **non-ASCII-named custom provider must declare its own
credential** on its `custom_providers[]` entry, through `api_key`, `key_env`, `key_cmd` or
a pool: every Unicode slug sanitizes to the same variable, so reading it is how one
provider's key reached another's endpoint. Such a route now resolves exactly as the
agent's own named-custom resolver does (entry key, then `key_env`, then a host-gated
credential), and a setup that relied on the shared variable fails closed with an
authentication error instead of sending another provider's key. A
block that supplies the endpoint the entry does NOT declare, or that sits beside an entry
holding its own credential, is an authority of its own and keeps master's lookup. The
Save path also treats a BLANK `advanced.base_url` (what the Settings panel posts when the
field is empty, rather than omitting the key) as "no URL of my own", so a key-only save
keeps the endpoint the ROUTE serves instead of persisting a keyed block with none. That
endpoint is resolved through `_select_custom_provider_record()` via
`_selected_route_endpoint()`, not by looking a `custom_providers[]` entry up by name: when
another record already owns the slug the entry mints no identity, is never served, and
writing its URL onto the block sent an explicit override key to an endpoint the route had
never used.

---

## 9. Known Bugs and Technical Debt Summary

| ID  | Severity | Description                                          | Status           | Fix              |
|-----|----------|------------------------------------------------------|------------------|------------------|
| B1  | Critical | Approval wiring untested; pattern_keys not shown     | FIXED Sprint 1   | Card shows keys; inject_test endpoint added for verification |
| B2  | High     | File input no accept attribute                       | FIXED Sprint 1   | accept= added with image/*, text/*, pdf, code extensions |
| B3  | High     | Model chip label hardcodes sonnet substring check    | FIXED Sprint 1   | MODEL_LABELS map; fallback to short model ID |
| B4  | High     | Reload mid-stream: stream_id lost, no reconnect      | FIXED Sprint 1   | stream/status endpoint; reconnect banner via localStorage |
| B5  | High     | INFLIGHT in-memory only, lost on reload              | FIXED Sprint 1   | markInflight/clearInflight in localStorage |
| B6  | Medium   | New sessions always use DEFAULT_WORKSPACE            | FIXED Sprint 3   | newSession() passes S.session.workspace to /api/session/new |
| B7  | Medium   | Sidebar title overflow: missing min-width:0          | FIXED Sprint 1   | min-width:0 on .session-item |
| B8  | Medium   | renderMd missing tables, nested lists                | PARTIAL Sprint 4 | Tables Sprint 2; nested lists improved Sprint 4; full fix still Phase E |
| B9  | Medium   | Empty assistant messages can render                  | FIXED Sprint 1   | loadSession() filters empty-text assistant messages |
| B10 | Low      | Thinking dots stay during tool-running               | FIXED Sprint 3   | removeThinking() on first tool event; compact 'Running X...' row shown |
| B11 | Low      | GET /api/session no-ID silently creates session      | FIXED Sprint 1   | Returns 400 with error message |
| B12 | Low      | Preview panel display:none to flex layout jump       | FIXED Sprint 4   | visibility/opacity transition replaces display:none toggle |
| B13 | Low      | No CORS headers                                      | Open             | Phase H |
| B14 | Low      | No keyboard shortcut for new chat                    | FIXED Sprint 3   | Cmd/Ctrl+K triggers newSession() from anywhere |
| TD1 | Critical | Env vars are process-global (concurrent request bug) | PARTIAL Sprint 5 | Thread-local _set_thread_env() added. Per-session lock from Sprint 4. Process-level env still written as fallback. Full fix needs terminal tool to read thread-local. |
| TD2 | High     | SESSIONS cache: no eviction, locking missing         | FIXED Sprint 5   | OrderedDict + LRU cap 100 + move_to_end on access. LOCK from Sprint 1. Complete. |
| TD3 | High     | No test coverage                                     | PARTIAL Sprint 1 | 19 HTTP integration tests added; unit tests pending Phase A split |
| TD4 | Medium   | All code in one file (HTML/CSS/JS/Python mingled)    | FIXED Sprint 5   | JS extracted to static/app.js in Sprint 5 (Sprint 9: app.js deleted, replaced by 6 modules). Phase A complete. |
| TD5 | Medium   | No request validation (KeyError -> 500 + traceback)  | FIXED Sprint 4   | All endpoints hardened: /api/list, /api/file, /api/crons/* all return clean 400/404 |
| TD6 | Low      | all_sessions() full directory scan every call        | FIXED Sprint 5   | Session index file (_index.json) built on every save. all_sessions() reads index O(1). Phase C partial. |
| TD7 | Low      | No structured logging                                | FIXED Sprint 1   | log_request() override emits JSON per request |

---

## 10. Architecture Improvement Roadmap

These phases run in parallel with the feature roadmap. Each phase targets software
quality: testability, resilience, maintainability, and modularity.

### Phase A: File Separation -- COMPLETE

Split server.py into a proper package. Completed across Sprints 4-10.

Current structure:

    <repo>/
      server.py               Entry point + HTTP Handler dispatch (~446 lines)
      api/
        __init__.py
        routes.py             All GET + POST route handlers (~9772 lines)
        config.py             Configuration, constants, global state, model discovery (~4139 lines)
        helpers.py            HTTP helpers: j(), bad(), require(), safe_resolve() (~302 lines)
        models.py             Session model + CRUD (~1927 lines)
        workspace.py          File ops, workspace management (~810 lines)
        upload.py             Multipart parser, file upload handler (~284 lines)
        streaming.py          SSE engine, run_agent, cancel support (~4420 lines)
      static/
        index.html            HTML document (served from disk)
        style.css             All CSS (~3767 lines)
        ui.js, workspace.js, sessions.js, messages.js, panels.js, commands.js, boot.js
      tests/
        conftest.py           Isolated test server/state fixtures
        ~1,150 test files     ~11,500 tests collected
        test_regressions.py   Permanent regression gate

Route extraction to api/routes.py completed in Sprint 11. server.py remains a
thin shell relative to the rest of the app: Handler class with headers,
structured logging, dispatch to routes, TLS wrapping, and main().

### Phase B: Thread-Safe Request Context (Priority: Critical, Effort: Medium)

Replace process-global env vars with thread-local or explicit parameter passing.

Root cause: TERMINAL_CWD, HERMES_EXEC_ASK, HERMES_SESSION_KEY are set via os.environ
in _run_agent_streaming(). Two concurrent sessions clobber each other.

Fix options (in order of preference):

Option 1 (best): Check if AIAgent constructor accepts a context dict. Pass workspace,
exec_ask, and session_key directly. Zero env var usage in server code.

Option 2: Use threading.local():
    _ctx = threading.local()
    # In _run_agent_streaming:
    _ctx.workspace = str(workspace)
    _ctx.session_key = session_id
    # In tools that read env vars: check _ctx first, fall back to os.environ

Option 3 (interim, safe for single-user): Wrap the env var block in a per-session lock:
    SESSION_AGENT_LOCKS = {}  # session_id -> Lock
    # Only one agent run per session at a time
    with SESSION_AGENT_LOCKS.setdefault(session_id, threading.Lock()):
        os.environ[...] = ...
        result = agent.run_conversation(...)

Phase B also includes: review all other os.environ reads/writes in the codebase for
similar thread-safety issues.

### Phase C: Session Store Improvements -- COMPLETE

All three problems fixed in Sprint 5:

1. SESSIONS cache: OrderedDict with LRU cap of 100, oldest evicted automatically.
2. LOCK: all SESSIONS dict reads/writes wrapped with LOCK (from Sprint 1).
3. Session index: `sessions/_index.json` maintained on every save/delete.
   `all_sessions()` reads the index file (O(1)) instead of scanning all JSONs.

### Phase D: Input Validation and Error Handling -- COMPLETE

Completed in Sprint 4-6:

1. `require()` and `bad()` helpers in `api/helpers.py` for parameter validation.
2. All endpoints return clean 400/404 responses instead of tracebacks.
3. Structured JSON request logging via `log_request()` override (Sprint 1).

### Phase E: Frontend Modularization -- COMPLETE

Completed across Sprints 5, 6, and 9:

1. HTML extracted to `static/index.html` (Sprint 6).
2. CSS extracted to `static/style.css` (Sprint 4).
3. `app.js` deleted Sprint 9, replaced by 6 focused modules:
   `ui.js`, `workspace.js`, `sessions.js`, `messages.js`, `panels.js`, `boot.js`.
   Loaded as standard `<script>` tags (not ES modules) in dependency order.
4. Prism.js added for syntax highlighting (Sprint 8) via CDN, deferred load.

Remaining: renderMd() is still a hand-rolled regex chain. Tables partially supported.
Replacing with marked.js + DOMPurify is a future improvement (not blocking).

### Phase F: API Design Cleanup (Priority: Low, Effort: Medium)

1. Version prefix: add /api/v1/ to all new endpoints.
   Keep /api/* as aliases for backward compatibility.

2. Standard response envelope:
   Success: {"ok": true, "data": {...}}
   Error: {"ok": false, "error": "message", "code": "ERROR_CODE"}

3. Session list pagination:
   GET /api/v1/sessions?limit=30&offset=0
   Response: {"ok": true, "data": {"sessions": [...], "total": N, "has_more": false}}

4. Consistent naming: use snake_case for all JSON keys.

### Phase G: Observability -- MOSTLY COMPLETE

1. Structured JSON logging: COMPLETE (Sprint 1). Per-request JSON is printed to the active launcher log (`~/.hermes/webui/bootstrap-8787.log` for `start.sh`, `~/.hermes/webui.log` for `ctl.sh`).
2. Enhanced /health: COMPLETE (Sprint 7). Returns `active_streams`, `uptime_seconds`.
3. GET /api/debug/stats: NOT YET IMPLEMENTED. Low priority.

### Phase H: Authentication (Priority: Low, Effort: Medium)

Optional password gate for non-SSH-tunnel deployments.

1. HERMES_WEBUI_PASSWORD env var enables auth
2. Login page: minimal dark form, POST /api/auth/login
3. Server sets HttpOnly + SameSite=Strict cookie on successful login
4. All API endpoints check cookie if HERMES_WEBUI_PASSWORD is set
5. Cookie validity: 30 days from last activity

### Phase I: Test Infrastructure -- COMPLETE

~11,500 tests across ~1,150 test files + regression gates. The pytest fixture derives
an isolated port and state directory from the repo path unless
`HERMES_WEBUI_TEST_PORT` / `HERMES_WEBUI_TEST_STATE_DIR` pin them explicitly.
Production data never touched.

Fixtures in `conftest.py`: auto-cleanup, profile/config isolation, cron
isolation, workspace reset, and test-server lifecycle.

### Phase J: Performance (Priority: Low, Effort: High)

For scale beyond single-user casual use.

1. Session index (Phase C prerequisite): O(1) session list loads
2. Message pagination: /api/session returns last 50 messages, paginate older ones
3. Frontend virtual scroll: IntersectionObserver for both message list and session list
4. Stream cleanup background thread: evict STREAMS entries older than 5 minutes
5. File tree lazy loading: expand-on-click fetches subdirectory contents

---

## 11. How To Add a New API Endpoint

Follow this exact pattern. Review existing handlers in do_GET/do_POST for reference.

### Backend (server.py -> future: api/handlers.py)

GET endpoint:

    # Inside do_GET, before the 404 fallback line:
    if parsed.path == '/api/your/endpoint':
        qs = parse_qs(parsed.query)
        param = qs.get('param', [''])[0]
        if not param:
            return j(self, {'error': 'param is required'}, status=400)
        # do work
        return j(self, {'result': value})

POST endpoint (AFTER /api/upload check, body already parsed):

    if parsed.path == '/api/your/endpoint':
        value = body.get('field', '')
        if not value:
            return j(self, {'error': 'field is required'}, status=400)
        # do work
        return j(self, {'ok': True, 'data': result})

Endpoint requiring a valid session:

    sid = body.get('session_id', '')
    try:
        s = get_session(sid)
    except KeyError:
        return j(self, {'error': 'Session not found'}, status=404)

Endpoint that calls Hermes Python modules:

    # Example: calling cron.jobs
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent))
    from cron.jobs import list_jobs
    jobs = list_jobs(include_disabled=True)
    return j(self, {'jobs': jobs})

### Frontend (6 static JS modules: ui.js, workspace.js, sessions.js, messages.js, panels.js, boot.js)

Simple GET fetch:

    const data = await api('/api/your/endpoint?param=' + encodeURIComponent(value));
    // data is parsed JSON response, throws on error

POST:

    const data = await api('/api/your/endpoint', {
      method: 'POST',
      body: JSON.stringify({field: value})
    });

The api() helper:

    async function api(path, opts={}) {
      const r = await fetch(path, {headers:{'Content-Type':'application/json'},...opts});
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || r.statusText);
      return d;
    }

---

## 12. Common Debugging Commands

    # Server health and session count
    curl -s http://127.0.0.1:8787/health | python3 -m json.tool

    # Tail the server log live
    tail -f ~/.hermes/webui/bootstrap-8787.log
    tail -f ~/.hermes/webui.log  # when launched through ctl.sh

    # List all sessions (metadata only)
    curl -s http://127.0.0.1:8787/api/sessions | python3 -m json.tool

    # Inspect a full session with messages
    SID=your_session_id_here
    curl -s "http://127.0.0.1:8787/api/session?session_id=$SID" | python3 -m json.tool

    # Kill and restart server cleanly
    pkill -f "python.*server.py"
    <repo>/start.sh

    # Check if server process is running
    ps aux | grep "server.py"

    # Inspect session files on disk
    ls -lt ~/.hermes/webui/sessions/
    cat ~/.hermes/webui/sessions/SESSION_ID.json | python3 -m json.tool

    # Count messages in a session
    python3 -c "import json; d=json.load(open('sessions/SID.json')); print(len(d['messages']))"

    # Check approval module state
    cd <agent-dir>
    venv/bin/python -c "from tools.approval import _pending; print(_pending)"

    # Check active SSE streams (requires server access)
    curl -s http://127.0.0.1:8787/health  # streams not exposed yet, add in Phase G

    # Find all sessions with messages (not Untitled empty)
    ls ~/.hermes/webui/sessions/ | xargs -I{} python3 -c "
    import json, sys
    d = json.load(open('~/.hermes/webui/sessions/{}'))
    if d['messages']: print('{}', d['title'][:50])
    " 2>/dev/null

---

## 13. Architecture Decision Records

### ADR-001: Single-File Server
Decision: All code in server.py
Rationale: No build step, easy agent modification, zero deployment complexity.
Trade-off: Maintenance burden grows with file size.
Resolution: Phase A splits the file.

### ADR-002: HTML as Python Raw String
Decision: Frontend embedded in server.py as r"""..."""
Rationale: Simplest way to serve frontend without static file server or build system.
Trade-off: No editor syntax highlighting, complex patching, base64 gymnastics for large edits.
Resolution: Phase A moves to static/index.html served from disk.

### ADR-003: ThreadingHTTPServer
Decision: Python stdlib, synchronous threads, not asyncio.
Rationale: No dependencies, synchronous agent calls fit naturally in threads.
Trade-off: Memory scales linearly with concurrent users. Thread pool is unbounded.
Resolution: Acceptable for single-user. Phase J adds concurrency limits if needed.

### ADR-004: SSE over WebSockets
Decision: Server-Sent Events for streaming.
Rationale: Simpler than WebSockets, unidirectional, no upgrade handshake, EventSource is
standard browser API.
Trade-off: Server-to-client only. Approval events use SSE from agent thread + polling fallback.
Resolution: No plan to switch. SSE is sufficient.

### ADR-005: Module-Level Approval State
Decision: tools/approval.py uses module-level _pending dict shared across all threads.
Rationale: The approval system was pre-existing; sharing state via same Python process works.
Trade-off: Breaks if ever moved to multi-process (gunicorn workers) or subprocess.
Resolution: Document the constraint. Move to SQLite if scaling is ever needed.

### ADR-006: No Authentication
Decision: No auth initially.
Rationale: Localhost-only via SSH tunnel. Auth adds complexity without security benefit
when the transport layer (SSH) is already authenticated.
Trade-off: Anyone on the VPS with localhost access can use the server.
Resolution: Phase H adds optional password gate for direct-access deployments.

### ADR-007: Approval State via Environment Variables
Decision: HERMES_EXEC_ASK and HERMES_SESSION_KEY passed via os.environ.
Rationale: tools/approval.py and terminal_tool.py already read these env vars.
Trade-off: Process-global. Two concurrent chat requests clobber each other.
Resolution: Phase B replaces with thread-local or explicit parameter passing.

---

## 14. Version History

    v0.1  Initial MVP: single-file server, sync /api/chat, no streaming
    v0.2  SSE streaming via /api/chat/start + /api/chat/stream
    v0.2  INFLIGHT session guard, session delete rules, toast UI
    v0.2  Binary file upload fixed (replaced cgi.FieldStorage with parse_multipart)
    v0.2  Approval card UI wired to tools/approval.py
    v0.2  Approval SSE event (immediate surface on tool invocation)
    v0.3  Sprint 1 (March 30, 2026):
            Bug fixes: B1 B2 B3 B4/B5 B7 B9 B11 all resolved
            Architecture: LOCK on SESSIONS, section headers, structured JSON logging
            Tests: 19/19 HTTP integration tests passing
            Features: 10-model dropdown with provider groups, reconnect banner,
                       GET /api/chat/stream/status, GET /api/approval/inject_test
    v0.4  Sprint 2 (March 30, 2026):
            Features: image preview via /api/file/raw, rendered markdown in right panel,
                       table support in renderMd(), smart file icons, type badge in path bar
            Tests: 8 new tests, 27/27 total passing
    v0.5  [Planned] Wave 1 features: cron viewer, skills viewer, memory viewer
    v0.5  Sprint 3 (March 30, 2026):
            Features: sidebar nav tabs (Chat/Tasks/Skills/Memory), cron viewer,
                       skills viewer (search + SKILL.md preview), memory viewer
            Bug fixes: B6, B10, B14
            Arch: Phase D partial (require()/bad() validation helpers)
            New endpoints: /api/crons, /api/crons/output, /api/crons/run, /api/crons/pause,
                           /api/crons/resume, /api/skills, /api/skills/content, /api/memory
            Tests: 21 new tests, 48/48 total
    v0.6  Sprint 4 (March 30, 2026):
            Relocation: source moved to <repo>/, symlink back
            Phase A partial: CSS extracted to static/style.css, served from disk
            Phase B partial: per-session agent lock (SESSION_AGENT_LOCKS)
            Features: session rename (inline), session search, file delete, file create
            Bug fixes: B12, B8 improved, TD5 completed
            New endpoints: /api/session/rename, /api/sessions/search, /api/file/delete, /api/file/create, GET /static/*
            Tests: 20 new tests, 68/68 total
    v0.7  Sprint 5 (March 30, 2026):
            Arch: Phase A complete (JS -> static/app.js), TD2 LRU cache, TD1 thread-local, Phase C index
            Features: workspace management panel + topbar quick-switch, copy message, inline file editor
            New endpoints: /api/workspaces, /api/workspaces/add, /api/workspaces/remove, /api/workspaces/rename, /api/file/save
            New state files: workspaces.json, last_workspace.txt, sessions/_index.json
            Tests: 18 new tests, 86/86 total
    v0.8  Sprint 6 (March 31, 2026):
            Phase E complete: HTML to static/index.html (server.py now 903 lines, pure Python)
            Phase D complete: all endpoints validated
            Features: resizable panels (localStorage), cron create from UI, session JSON export
            Bug fix: Escape from file editor now cancels edits
            New endpoints: POST /api/crons/create, GET /api/session/export
            Tests: 16 new, 106/106 total
    v0.10  Sprint 8 (March 31, 2026):
            Features: edit+regenerate messages, regenerate last response, clear conversation,
                       Prism.js syntax highlighting, message queue (MSG_QUEUE + drain on idle),
                       INFLIGHT-first loadSession (message persists on switch-away/back)
            Bug fixes: A1 (reconnect banner false positive), A2 (session list scroll clip)
            New endpoints: POST /api/session/clear, POST /api/session/truncate
            Tests: 14 new, 139/139 total
            JS: MSG_QUEUE global, updateQueueBadge(), setBusy drain logic, send() queues when busy,
                loadSession checks INFLIGHT before server fetch
    v0.12.2 Concurrency sweeps (March 31, 2026):
            R10-R15: approval cross-session, activity bar per-session, live card
            restore on switch-back, settled cards after done, model source,
            newSession card clear. 190/190 tests.
    v0.12  Sprint 10 (March 31, 2026):
            Arch: server.py split into api/ modules (config, helpers, models, workspace, upload, streaming)
            Features: background task cancel, cron run history, tool card UX polish
            Post-sprint fixes: SSE cancel event breaks loop, Cancel button always hidden on setBusy(false),
              S.activeStreamId initialized, tool-card show-more uses data attributes, version label v0.12,
              Session.__init__ **kwargs forward-compat, test cron isolation via HERMES_HOME,
              last_workspace reset in conftest between tests, tool cards grouped by assistant turn
            Tests: 18 new, 167/167 total
            Regressions fixed: uuid, AIAgent, has_pending, SSE cancel loop, Session.__init__ tool_calls
            test_regressions.py: 10 tests -- one per introduced bug, permanent regression gate
            Total after fixes: 177/177
    v0.11  Sprint 9 (March 31, 2026):
            Arch: app.js deleted; replaced by ui.js, workspace.js, sessions.js, messages.js, panels.js, boot.js
            Features: tool call cards (inline collapsible, live + history), attachment persistence,
                       todo list panel (parses tool results from session history)
            Tests: 10 new, 149/149 total
    v0.9  Sprint 7 (March 31, 2026):
            Features: cron edit+delete, skill create/edit/delete, memory write, session content search
            Arch: Phase G partial (active_streams+uptime in /health), git init
            Bug fixes: A1 (activity bar min-height), A2 (model chip sync), A3 (cron output overflow)
            New endpoints: /api/crons/update, /api/crons/delete, /api/skills/save, /api/skills/delete,
                           /api/memory/write, /api/sessions/search (extended)
            Tests: 19 new, 125/125 total


---

## 15. Sprint Log

This section records what was actually built and changed in each sprint. It is the
permanent history of the codebase. Update it at the end of every sprint.

### Sprint 1 (March 30, 2026): Bug Fixes, Arch Foundations, First Tests

**Tracks:** Bug fixes (7), Architecture (3), Tests (1)
**Test result:** 19/19 passing
**Backup:** server.py.sprint1.bak

#### Bug Fixes Applied

| ID  | Description                          | Change                                                                 |
|-----|--------------------------------------|------------------------------------------------------------------------|
| B3  | Model chip label wrong for new models | Replaced substring check with MODEL_LABELS dict; 10 models supported  |
| B7  | Sidebar title overflow                | Added min-width:0 to .session-item                                     |
| B11 | /api/session GET creates session silently | Returns 400 with error message when session_id is missing          |
| B2  | File input no accept attribute        | Added accept= with image/*, text/*, pdf, json, common code extensions  |
| B9  | Empty assistant messages render       | loadSession() filters out empty-text assistant messages before render  |
| B1  | Approval card missing pattern context | showApprovalCard() now appends pattern_keys to description text        |
| B4/B5 | Reload mid-stream loses context     | markInflight/clearInflight in localStorage; checkInflightOnBoot() shows gold reconnect banner; GET /api/chat/stream/status endpoint added |

Model dropdown also expanded from 2 options to 10, grouped by provider in <optgroup>.

#### Architecture Improvements Applied

| Item   | Description                          | Change                                                                    |
|--------|--------------------------------------|---------------------------------------------------------------------------|
| Arch-1 | Section headers                      | 8 clear # === SECTION === banners dividing server.py into logical zones   |
| Arch-2 | LOCK around SESSIONS dict            | get_session, new_session, delete now hold LOCK; eliminates race condition |
| Arch-3 | Structured request logging           | log_request() override emits JSON per request to /tmp/webui-mvp.log      |

Request log format:
    {"ts": "2026-03-30T17:30:08Z", "method": "GET", "path": "/health", "status": 200, "ms": 0.1}

#### Test Suite Added

File: webui-mvp/tests/test_sprint1.py (19 tests)
File: webui-mvp/tests/__init__.py

Test categories:
    Health check (1)
    Session CRUD: create, load, update, delete, sort, B11 footgun (6)
    Multipart parser unit tests: text file, binary/PNG (2)
    HTTP upload: success, too large, no file, bad session (4)
    Approval API: pending/none, inject+deny, inject+session-approve (3)
    Stream status endpoint (1)
    File browser: list dir, path traversal block (2)

Run tests:
    cd <agent-dir>
    venv/bin/python -m pytest webui-mvp/tests/test_sprint1.py -v

#### Section 5.5 Update (B3 resolved)

The model chip label bug is now fixed. The MODEL_LABELS object in syncTopbar():

    const MODEL_LABELS = {
      'openai/gpt-5.4-mini':             'GPT-5.4 Mini',
      'openai/gpt-4o':                   'GPT-4o',
      'openai/o3':                       'o3',
      'openai/o4-mini':                  'o4-mini',
      'anthropic/claude-sonnet-4.6':     'Sonnet 4.6',
      'anthropic/claude-sonnet-4-5':     'Sonnet 4.5',
      'anthropic/claude-haiku-3-5':      'Haiku 3.5',
      'google/gemini-2.5-pro':           'Gemini 2.5 Pro',
      'deepseek/deepseek-chat-v3-0324':  'DeepSeek V3',
      'meta-llama/llama-4-scout':        'Llama 4 Scout',
    };
    getModelLabel(m) => MODEL_LABELS[m] || (m.split('/').pop() || 'Unknown');

Fallback: splits on '/' and uses the last segment, so any unlisted model shows its
short identifier rather than a wrong hardcoded label.

#### Version History Update

    v0.3  Sprint 1: B3/B7/B11/B2/B9/B1/B4/B5 bug fixes
    v0.3  Sprint 1: Model dropdown expanded to 10 models in provider groups
    v0.3  Sprint 1: LOCK added around SESSIONS dict (thread safety)
    v0.3  Sprint 1: Section headers added throughout server.py
    v0.3  Sprint 1: Structured JSON request logging via log_request() override
    v0.3  Sprint 1: GET /api/chat/stream/status endpoint
    v0.3  Sprint 1: Reconnect banner (markInflight/clearInflight/checkInflightOnBoot)
    v0.3  Sprint 1: GET /api/approval/inject_test endpoint (test-only)
    v0.3  Sprint 1: First pytest suite, 19 tests, all passing

---

## 16. Architecture Phase Priority Matrix

Quick-reference table for prioritizing architecture work. Phases are from Section 10.

| Phase | Name                        | Priority | Effort | Blocks         | Status     |
|-------|-----------------------------|----------|--------|----------------|------------|
| A+E   | File Separation + Frontend  | High     | Medium | F              | COMPLETE Sprint 6+9 (HTML->index.html, JS->6 modules, app.js deleted; server.py pure Python ~1150 lines) |
| B     | Thread-Safe Request Context | Critical | Medium | nothing        | PARTIAL (Sprint 4: per-session lock added; global env vars still used) |
| C     | Session Store Improvements  | Medium   | Medium | J              | PARTIAL Sprint 5 (index file + LRU cache; LRU eviction policy and pagination still open) |
| D     | Input Validation            | Medium   | Low    | nothing        | COMPLETE Sprint 6 (approval/respond + file/raw hardened; all endpoints validated) |
| E     | Frontend Modularization     | Medium   | High   | requires A     | Pending    |
| F     | API Design Cleanup          | Low      | Medium | requires A     | Pending    |
| G     | Observability               | Low      | Low    | nothing        | Partial (Sprint 7: active_streams+uptime added to /health; log rotation still pending) |
| H     | Authentication              | Low      | Medium | nothing        | Pending    |
| I     | Test Infrastructure         | High     | High   | requires A,D   | Partial(*) |
| J     | Performance                 | Low      | High   | requires C     | Pending    |

(*) Phase G is partial: structured request logging done in Sprint 1. Full observability
    (health detail, debug/stats endpoint, log rotation) remains.
(*) Phase I is partial: HTTP integration test suite started in Sprint 1. Unit tests for
    isolated modules require Phase A file split first.

Recommended execution order:
    1. Phase B (thread safety): critical, low risk, no file changes needed
    2. Phase D (input validation): low effort, improves error messages immediately
    3. Phase A (file split): enables E, F, and full Phase I
    4. Phase G remainder (health detail, debug endpoint): 1-2 hours
    5. Phase C (session index): needed as session count grows
    6. Phase E (frontend modules + marked.js): biggest UX improvement
    7. Phase I (full test suite): after A gives us importable modules
    8. Phase F, H, J: lower priority, tackle when needed

---

## 17. Working Conventions for Agent Contributors

This section is specifically for agents (Hermes instances, subagents, Codex, etc.) that
will be working on this codebase. Read this before touching any file.

### Before Making Any Change

1. Read this document (ARCHITECTURE.md) fully. Especially sections 4, 5, and the ADRs.
2. Inspect the relevant module under `api/` or `static/`; `server.py` is only the routing shell.
3. Check the Sprint Log (Section 15) to understand what was recently changed.
4. Run the relevant test slice first to confirm baseline, for example:
   venv/bin/python -m pytest tests/test_regressions.py -q
5. Check server health: curl -s http://127.0.0.1:8787/health

### Making Changes

Keep edits scoped to the module that owns the behavior. Use exact string
matching when making mechanical patches and verify that the intended old string
was found before replacing it.

After any change:
    venv/bin/python -m py_compile server.py             # syntax check
    curl -s http://127.0.0.1:8787/health                # server still alive
    venv/bin/python -m pytest tests/ -v                 # tests still pass

### Critical Rules (do NOT regress these)

These patterns have been broken and fixed multiple times. Do not re-introduce them.

RULE-1: deleteSession() must NEVER call newSession().
    Deleting does not create. If the deleted session was active and others remain,
    load sessions[0]. If none remain, show empty state. See Section 5.6.

RULE-2: /api/upload must be checked BEFORE read_body() in do_POST.
    read_body() consumes the request body. Upload parsing also needs the body.
    Order matters. See Section 4.1.

RULE-3: run_conversation() takes task_id=, NOT session_id=.
    task_id is the correct keyword argument. session_id= raises TypeError silently.

RULE-4: stream_delta_callback receives None as end-of-stream sentinel.
    The on_token callback must guard: if text is None: return

RULE-5: send() must capture activeSid BEFORE any await.
    The active session can change while awaits are pending. Capture first, guard on return.

RULE-6: Boot IIFE must never auto-create a session.
    Only two places create sessions: the + button and send() when S.session is null.

RULE-7: All SESSIONS dict accesses must hold LOCK.
    LOCK is a module-level threading.Lock(). Use: with LOCK: ...

RULE-8: do NOT expose tracebacks to API clients.
    500 responses should return {"error": "Internal server error"}, not the full traceback.
    (Currently traceback is exposed; fix in Phase D. Do not make it worse.)

RULE-9: Pattern_keys, not pattern_key, for multi-pattern approvals.
    The approval module may include both pattern_key (singular, legacy) and pattern_keys
    (plural, all matched patterns). Always iterate pattern_keys when approving.

### Adding New API Endpoints

See Section 11 for the exact code pattern. Short version:
- GET: add before the 404 fallback in do_GET
- POST: add after /api/upload check and after read_body(), before 404 fallback in do_POST
- Always validate required fields, return 400 for missing/invalid input
- Always use get_session(sid) with try/except KeyError -> 400 or 404
- Add a test in test_sprint1.py or a new test file

### Updating This Document

Update ARCHITECTURE.md whenever you:
- Fix a bug listed in Section 9 (update its row, mark resolved)
- Complete an architecture phase (update Section 16 matrix)
- Add a new endpoint (add to Section 4.1 routing table)
- Discover a new pitfall or rule (add to Section 17)
- Complete a sprint (add a new entry to Section 15)

This document is the memory of the codebase. If it is not updated, future agents will
make the same mistakes again.

---

## 18. Endpoint Reference (Current)

Complete list of all HTTP endpoints as of Sprint 1 (v0.3).

### GET Endpoints

    /                          Returns full HTML app (index page)
    /index.html                Same as /
    /health                    {"status":"ok","sessions":N}
    /api/session               ?session_id=X -> session + messages. 400 if no ID.
                               Bare (no msg_limit) keeps the historical full-transcript
                               contract. Recovery paths request a bounded tail
                               (`msg_limit=30`) and restore `_messages_truncated` /
                               `_messages_offset` before persisting anchor-scene
                               metadata. Outline jump and jump-to-start opt in to the
                               full transcript via the explicit `msg_limit=all`
                               escape hatch. See #7310 / #7625 / #7628.
                               `messages=0` returns metadata without constructing
                               canonical regeneration state or emitting
                               `regeneration_revision`. Existing summary reads
                               still detect external transcript growth. Clients
                               obtain regeneration authority on the message-load
                               path before regenerating. Existing read-only,
                               `_messages_truncated`, and imported-turn ownership
                               gates remain in force. Cached messages bypass a load
                               only with current same-session authority. A returning
                               navigation snapshots resident width and message count
                               before replacing metadata. If an interrupted forced
                               refresh temporarily cleared the rows, it retains the
                               existing same-session hint instead of recapturing an
                               empty window. Authority refetches reuse the existing
                               bounded/full reload-width policy, not the initial
                               tail. Hints remain session-scoped and superseded load
                               generations cannot overwrite the winning transcript.
                               Missing authority never creates an automatic refetch
                               loop.
    /api/sessions              List of all session compact() dicts, sorted by updated_at
    /api/list                  ?session_id=X&path=. -> directory listing for session workspace
    /api/file                  ?session_id=X&path=rel -> file content (text, 200KB limit)
    /share/<token>             Public read-only HTML shell for a sanitized shared transcript snapshot
    /api/share/<token>         Public JSON payload for a sanitized shared transcript snapshot
    /api/chat/stream           ?stream_id=X -> SSE stream. Long-lived. Emits token/tool/
                               approval/done/error events.
    /api/chat/stream/status    ?stream_id=X -> {"active": true/false, "stream_id": X}
    /api/approval/pending      ?session_id=X -> {"pending": entry_or_null}. The approval/clarify
                               fallback pollers stop on a 409 session_profile_mismatch.
    /api/git-info              ?session_id=X -> {"git": status_or_null}. State.db-only sessions
                               (CLI, subagents) use their stored workspace if it resolves via
                               resolve_trusted_workspace; missing/untrusted -> {"git": null}.
    /api/approval/inject_test  ?session_id=X&pattern_key=K&command=C -> test-only endpoint.
                               Injects a pending approval entry into the server process.
    /api/file/raw              ?session_id=X&path=P -> raw file bytes with correct MIME type.
                               Used for image preview. Path traversal protected via safe_resolve.
                               Returns 404 JSON if file not found.

### POST Endpoints

    /api/upload                multipart/form-data. Fields: session_id, file. Returns filename.
    /api/session/new           {"model"?, "workspace"?} -> new session
    /api/session/update        {"session_id", "workspace"?, "model"?} -> updated session
    /api/session/delete        {"session_id"} -> {"ok": true}
                               -> 409 {"ok": false, "error": <code>} when the gateway
                                  ledger refuses (session_busy / unknown_execution /
                                  runtime_ledger_unavailable); files and rows are kept.
                               -> 500 {"ok": false, "error": "state_db_cleanup_failed"}
                                  when the state.db delete fails; files are kept.
                               -> 500 {"ok": false, "error": "delete_tombstone_failed",
                                  "action": "session_delete", "tombstone_persist_failed": true}
                                  when the durable "this WebUI session was deleted" marker
                                  cannot be written. Every other step of that delete has already
                                  run at that point (sidecar, state.db rows, attachments,
                                  journals), so the error does not mean the transcript was left
                                  intact — it means the marker that keeps the id from coming
                                  back as a recoverable foreign session is missing; retrying
                                  the same delete records the marker and answers {"ok": true}.
    /api/chat/start            {"session_id", "message", "model"?, "workspace"?}
                               -> {"stream_id", "session_id"}. Starts agent daemon thread.
    /api/chat                  (fallback, sync) {"session_id", "message", "model"?, "workspace"?}
                               -> blocks until agent finishes. Returns full result.
    /api/share/create          {"session_id"} -> creates or refreshes a public read-only snapshot link.
                               A recorded token is reused only while its snapshot is live: a
                               revoked token is never republished (the handler checks it, and
                               the snapshot writer leaves a revoked file untouched and mints a
                               new token), so an old URL stays dead for anyone who kept it.
    /api/share/revoke          {"session_id"} -> revokes the current public snapshot link.
                               The token is resolved from the durable session sidecar under a
                               per-session *share* lock (create/revoke only — never the agent
                               turn lock) and not from the LRU-cached session, whose share
                               fields are not part of the cache freshness check. The session is
                               re-read inside that lock, so a concurrent writer's save is not
                               reverted. The call fails with an error if the snapshot still
                               resolves afterwards, and a session with no share revokes
                               idempotently with {"ok": true}.
                               Both calls patch only the two share fields in the sidecar, and a
                               whole-session save made from a copy loaded before that patch
                               keeps the persisted share pair instead of writing back its own
                               stale one.
    /api/approval/respond      {"session_id", "choice": once|session|always|deny}
                               -> {"ok": true, "choice": choice}

### GET Endpoints Added in Sprint 3

    /api/crons                 All cron jobs. Returns {jobs: [...]}.
    /api/crons/output          ?job_id=X&limit=N -> {outputs: [{filename, content}]}
    /api/skills                All skills. Returns {skills: [{name, description, category}]}
    /api/skills/content        ?name=X -> full skill data including SKILL.md content
    /api/memory                MEMORY.md + USER.md + SOUL.md. Returns {memory, user, soul, *_path, *_mtime}

### POST Endpoints Added in Sprint 3

    /api/crons/run             {job_id} -> triggers run in daemon thread. Returns {ok, status}.
    /api/crons/pause           {job_id} -> {ok, job} or 404.
    /api/crons/resume          {job_id} -> {ok, job} or 404.

---

## Sprint 2 Log Entry (March 30, 2026)

Added to Section 15 Sprint Log.

### Sprint 2: Rich File Preview (March 30, 2026)

**Tracks:** Features (4 sub-features), Tests (8 new)
**Test result:** 27/27 passing (19 Sprint 1 + 8 Sprint 2)
**Backup:** server.py.sprint1.bak (Sprint 1 backup; Sprint 2 is incremental)

#### Features Implemented

**Image Preview (GET /api/file/raw)**

New endpoint in do_GET:

    GET /api/file/raw?session_id=X&path=relative/path

- Reads raw bytes from workspace file via safe_resolve() (path traversal protected)
- Looks up MIME type from MIME_MAP constant keyed by lowercase extension
- Falls back to 'application/octet-stream' for unknown types
- Serves bytes directly with correct Content-Type header
- No MAX_FILE_BYTES size limit (images can be large; the browser handles progressive load)
- Returns JSON 404 if file not found or not a file

Frontend: openFile() checks IMAGE_EXTS set. If image, sets <img src="/api/file/raw?...">
and calls showPreview('image'). The browser loads the image natively. onerror handler
shows a status message if load fails.

**Rendered Markdown Preview**

Frontend only -- uses existing GET /api/file endpoint for text content.
openFile() checks MD_EXTS set. If markdown, fetches text then calls:

    $('previewMd').innerHTML = renderMd(data.content);

Preview renders in .preview-md container with full typography CSS separate from the
chat bubble .msg-body CSS (allows different sizing/spacing for the narrower side panel).

**Table Support in renderMd()**

Added a regex pass before paragraph wrapping:
- Detects blocks of pipe-delimited rows where row[1] is a separator (|---|---|)
- Converts to <table><thead><tbody> HTML
- Handles any number of columns
- This partially resolves B8 (renderMd missing tables)

**Smart File Icons in renderFileTree()**

New fileIcon(name, type) function maps extensions to emoji icons:
- Directories: folder icon
- Images: camera icon
- Markdown: notepad icon
- Python: snake icon
- JS/TS/JSX/TSX: circuit icon
- JSON/YAML/TOML: gear icon
- Shell scripts: terminal icon
- Everything else: document icon

**Preview Path Bar with Type Badge**

previewPath bar now has two elements:
- #previewPathText: the relative file path
- #previewBadge: colored badge with type label (image/md/extension)
  Blue for images, gold for markdown, gray for code

#### New Constants Added

    IMAGE_EXTS   set of image extensions: .png .jpg .jpeg .gif .svg .webp .ico .bmp
    MD_EXTS      set of markdown extensions: .md .markdown .mdown
    CODE_EXTS    set of code/text extensions for reference
    MIME_MAP     dict: extension -> MIME type string

#### New HTML Elements

    #previewPathText   span inside preview path bar (was direct textContent on #previewPath)
    #previewBadge      colored type badge span
    #previewImgWrap    div centering the preview image
    #previewImg        <img> element for image preview
    #previewMd         div for rendered markdown HTML

#### Endpoint Reference Update

Added to Section 18:

    GET /api/file/raw   ?session_id=X&path=P -> raw file bytes with correct MIME type.
                        Path traversal protected. 404 JSON if not found.

#### B8 Status Update (Section 9)

B8 (renderMd missing tables) is now PARTIAL: table parsing added in Sprint 2.
Nested lists and complex inline HTML still not handled. Full fix remains Phase E
(replace renderMd with marked.js).


### Sprint 3 (March 30, 2026): Panel Navigation + Feature Viewers

**Tracks:** Bug fixes (3), Features (3 panels + 8 API endpoints), Arch Phase D (partial)
**Tests:** 48/48 passing
**Backup:** server.py.sprint2.bak

#### New Sidebar Navigation

Four tabs at the top of the sidebar: Chat (default), Tasks, Skills, Memory.
Implemented via `.nav-tab` / `.panel-view` CSS classes. `switchPanel(name)` activates
the correct tab and panel-view, then lazy-loads panel data on first open.

#### Tasks Panel (Cron viewer)

`loadCrons()` fetches GET /api/crons, renders each job as a collapsible `.cron-item`.
`toggleCron(id)` expands/collapses the body. `loadCronOutput(jobId)` auto-loads the last
output file from GET /api/crons/output for each job.

Run Now: POST /api/crons/run starts the job in a daemon thread, returns immediately.
Pause/Resume: POST /api/crons/pause and /api/crons/resume call the cron.jobs functions.

#### Skills Panel

`loadSkills()` fetches GET /api/skills, caches in `_skillsData`. `renderSkills()` groups
by category, filters by search input. Clicking a skill calls `openSkill(name)` which
fetches GET /api/skills/content and renders in the right panel using `showPreview('md')`.

#### Memory Panel

`loadMemory()` fetches GET /api/memory (reads MEMORY.md + USER.md from
~/.hermes/memories/, and SOUL.md from ~/.hermes/), renders both as markdown via renderMd() with timestamps.

#### New API Endpoints (Section 18 update)

    GET  /api/crons              All jobs from cron.jobs.list_jobs(include_disabled=True)
    GET  /api/crons/output       ?job_id=X&limit=N -> last N output .md files for a job
    POST /api/crons/run          {job_id} -> triggers run_job() in daemon thread
    POST /api/crons/pause        {job_id} -> pause_job(job_id)
    POST /api/crons/resume       {job_id} -> resume_job(job_id)
    GET  /api/skills             All skills via tools.skills_tool.skills_list()
    GET  /api/skills/content     ?name=X -> full skill data via skill_view(name)
    GET  /api/memory             MEMORY.md + USER.md + SOUL.md content and mtimes

#### Phase D Input Validation Applied

    require(body, *fields)   raises ValueError with clean message on missing fields
    bad(handler, msg, status=400)  returns clean JSON error response

Endpoints hardened: /api/session/update, /api/session/delete, /api/chat/start.
Unknown session ID on /api/session/update now returns 404 instead of 500.

#### Bug Fix Details

B6: `newSession()` now passes `inheritWs = S.session?.workspace` to /api/session/new.
    Backend already accepted `workspace` param in session/new but it was never sent.

B10: `es.addEventListener('tool', ...)` now calls `removeThinking()` before updating
     status and shows a compact `.msg-role + .msg-body` tool-running row. `ensureAssistantRow()`
     also removes `#toolRunningRow` when first token arrives.

B14: `document.addEventListener('keydown', ...)` at global scope catches Cmd/Ctrl+K
     and calls `newSession()` if not busy.


### Sprint 4 (March 30, 2026): Relocation + Session Power Features + Phase A/B

**Tracks:** Bugs (B12, B8, TD5), Features (rename, search, file ops), Arch (Phase A/B start), Relocation
**Tests:** 68/68 passing
**Backup:** server.py.sprint2.bak (last full backup; Sprint 3 and 4 are incremental)

#### Source Relocation

Moved <agent-dir>/webui-mvp/ to <repo>/.
Symlink: <agent-dir>/webui-mvp -> <repo>
The symlink means all existing import paths (sys.path.insert for hermes-agent modules)
continue working unchanged. start.sh updated to reference new canonical path.

Safe from: git pull, git reset --hard, git stash on hermes-agent repo.
NOT safe from: git clean -fd (would delete symlink but not the target).
Disk failure: still a single-copy risk. Use git init + push when ready.

#### Phase A: CSS Extracted

<repo>/static/style.css: the 23KB CSS block from the Python raw string.
server.py no longer contains any CSS. GET /static/* handler serves disk files.
server.py shrunk by ~200 lines.

#### Phase B: Per-Session Agent Lock

SESSION_AGENT_LOCKS = {} keyed by session_id, each value is a threading.Lock().
_get_session_agent_lock(sid) returns the lock, creating it if needed.
_run_agent_streaming() wraps the env var block with: with _agent_lock: ...
This prevents two concurrent requests for the same session from overwriting env vars
mid-execution. Two concurrent requests for DIFFERENT sessions are still unsafe (env vars
are process-global). Full fix requires removing env var usage entirely (Phase B complete).

#### New Endpoints

    GET  /static/*             Serves files from <repo>/static/ with
                               correct Content-Type. Currently serves style.css.
    POST /api/session/rename   {session_id, title} -> {session: compact}. Truncates to 80 chars.
    GET  /api/sessions/search  ?q=X -> sessions whose title contains q (case-insensitive).
                               Empty q returns all sessions (same as /api/sessions).
    POST /api/file/delete      {session_id, path} -> {ok: true}. Path traversal protected.
    POST /api/file/create      {session_id, path, content?} -> {ok, path}. Errors if exists.


### Sprint 5 (March 30, 2026): Phase A Complete + Workspace + Edit + Copy

**Tracks:** Arch (Phase A complete, TD1/TD2/TD6/Phase C), Features (3), Tests (18)
**Tests:** 86/86 passing

#### Phase A Complete: static/app.js

Extracted 902-line JavaScript from server.py HTML string to <repo>/static/app.js.
server.py now: Python code + thin HTML skeleton (~875 lines, down from 1778).
Layout: server.py imports nothing from static/; the HTML just has <link> and <script src>.
Served via GET /static/* handler added in Sprint 4.
node --check validates app.js on every sprint.

#### TD2: LRU SESSIONS Cache

SESSIONS changed to collections.OrderedDict.
get_session(): SESSIONS.move_to_end(sid) on hit; on miss: load from disk, add, move_to_end, evict if over SESSIONS_MAX=100.
new_session(): same eviction logic on insert.
Result: memory usage capped regardless of session count.

#### TD1: Thread-Local Env Context

_thread_ctx = threading.local() added to Server Globals.
_set_thread_env(**kwargs) and _clear_thread_env() set/clear _thread_ctx.env.
_run_agent_streaming() calls _set_thread_env() before env var writes, _clear_thread_env() in outer finally.
Process-level os.environ writes still exist as fallback (needed until terminal tool reads thread-local).

#### Phase C: Session Index File

SESSION_INDEX_FILE = SESSION_DIR / '_index.json'.
_write_session_index(): builds compact() list from SESSIONS + disk files, writes JSON.
Called in Session.save() -- keeps index always current.
all_sessions(): reads index JSON first (one file read); overlays in-memory SESSIONS; falls back to full glob scan on error.
Index files starting with '_' are skipped during full scan to avoid recursion.

#### New Workspace Infrastructure

WORKSPACES_FILE = ~/.hermes/webui-mvp/workspaces.json
LAST_WORKSPACE_FILE = ~/.hermes/webui-mvp/last_workspace.txt
load_workspaces() / save_workspaces() / get_last_workspace() / set_last_workspace() helpers.
new_session() now calls get_last_workspace() as default instead of DEFAULT_WORKSPACE.
set_last_workspace() called in /api/session/update and /api/chat/start.

#### New Endpoints (Sprint 5)

    GET  /api/workspaces           {workspaces: [...], last: path}
    POST /api/workspaces/add       {path, name?} -- validates exists+dir, no duplicates
    POST /api/workspaces/remove    {path} -- removes from list, ok even if not present
    POST /api/workspaces/rename    {path, name} -- updates display name, 404 if not found
    POST /api/file/save            {session_id, path, content} -- write text to existing file


### Sprint 6 (March 31, 2026): Polish + Resize + Cron Create + Phase E

**Tests:** 106/106 passing
**Backup:** server.py.sprint5.bak

#### Phase E Complete: static/index.html

The HTML = r triple-quoted string (197 lines, 12682 chars) was extracted to
<repo>/static/index.html and served via disk read on each request.
server.py is now pure Python: zero HTML/CSS/JS inline. All static content is in static/.

Static file layout (final):
  static/index.html  (Sprint 6)  -- HTML template
  static/style.css   (Sprint 4)  -- all CSS
  static/app.js      (Sprint 5)  -- all JavaScript

server.py line count progression: 1778 (S1) -> 1042 (S5) -> 903 (S6)

#### Phase D Complete

/api/approval/respond: validates session_id present; choice must be one of
(once, session, always, deny); returns 400 on invalid.
/api/file/raw: validates session_id present; try/except KeyError returns 404.

#### New Endpoints

    POST /api/crons/create   {prompt, schedule, name?, deliver?, skills?, model?, enabled?}
                             -> {ok: true, job: {...}} or 400 on invalid schedule/missing fields.
                             Uses cron.jobs.create_job() directly. enabled: false (sent by
                             Duplicate) stores the job paused; any other value creates it active.
    GET  /api/session/export ?session_id=X
                             -> full session JSON with Content-Disposition: attachment header.
                             Includes all messages, workspace, model, timestamps.

#### Resizable Panels

_initResizePanels() called from boot IIFE. Creates mousedown listeners on #sidebarResize
and #rightpanelResize. On mousemove: computes delta and clamps to min/max. On mouseup:
saves width to localStorage. Widths restored at boot via localStorage.getItem().
CSS: .resize-handle with position:absolute, width:5px, cursor:col-resize.
body.resizing added during drag to suppress text selection.


## Workspace path trust levels

`api/workspace.py` has two distinct trust functions — do not collapse them:

**`validate_workspace_to_add(path)`** — used by `/api/workspaces/add` (explicit user registration).
Permissive: blocks only non-existent, non-directory, and system root paths. The user is
consciously registering an external path (e.g. `/mnt/d/Projects` in WSL), so we trust intent.

**`resolve_trusted_workspace(path)`** — used for actual file read/write operations inside
an existing workspace. Strict: path must be under home, in the saved workspace list, or under
`BOOT_DEFAULT_WORKSPACE`. Prevents path traversal and unauthorized file access.

The distinction matters because add uses permissive validation to avoid the circular
dependency: you cannot get a path into the saved list if you need the saved list to add it.
