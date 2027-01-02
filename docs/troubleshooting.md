# Troubleshooting

Concrete diagnostic flows for the most common failure modes when running Hermes WebUI. Each entry has the symptom, the diagnostic commands you should run *before* opening an issue, and the fix that has worked for past reporters.

If your symptom isn't listed and the diagnostics don't narrow it down, file a bug at https://github.com/nesquena/hermes-webui/issues — include the relevant command output after redacting secrets, private paths, full `.env` files, full `auth.json` files, cookies, tokens, and password hashes.

---

## Requests succeed but access records disappear during agent work

The server emits `[webui]` JSON access records to its original process stdout,
using a private duplicate captured before agent imports. This keeps request and
HTTP error logs visible when an in-process tool redirects or closes `sys.stdout`.
Logging failures still must not interrupt HTTP responses.

Check the service's captured stdout (for example, `docker logs <container>` or
the journal for your WebUI unit). Verify successful `POST /api/chat/start` and
`GET /api/chat/stream` records, not only health probes or rejected requests.
Records include `method`, `path`, `status`, and `ms`: elapsed time until response
headers, **not** the lifetime of an SSE stream or the agent turn. A missing record
before response headers does not distinguish a pending request from a logging
failure. Keep the launcher's output destination open for the process lifetime.

Scheduled cron execution belongs to the Hermes Agent gateway scheduler, not the
WebUI HTTP server. Investigate cron outcomes in the gateway's logs and the
active Hermes home's `cron/executions.db`; WebUI access records show HTTP cron
management requests, not every scheduled execution.

## "AIAgent not available -- check that hermes-agent is on sys.path"

**Symptom.** WebUI starts, shows the chat interface, but every chat request fails immediately with this error in the response or the server log. As of v0.51.6 the error includes a diagnostic block with the running Python interpreter, the relevant `sys.path` entries, and the most-common fix; on older versions the message is bare.

**Why it happens.** The WebUI imports the agent class at chat time via `from run_agent import AIAgent`. That import only succeeds if the running Python's `sys.path` contains either the hermes-agent checkout or a pip-installed copy of the agent. Four common failure modes:

1. **Agent installed but not on `sys.path`.** Most common. The agent is checked out somewhere (e.g. `~/Programmes/hermes-agent`), the WebUI was launched with a Python that doesn't know about it, and there's no `pip install -e .` linking the two.
2. **Symlink with a typo or wrong target.** A symlink to the agent looks correct on `ls`, but `readlink` resolves to a path that doesn't exist or doesn't contain `agent/__init__.py`.
3. **`HERMES_WEBUI_AGENT_DIR` set to the wrong directory.** Override env var beats auto-discovery and points at a directory that has no agent code.
4. **Agent installed as root, under the FHS layout.** When the Hermes Agent installer runs as root on Linux it places the agent at `/usr/local/lib/hermes-agent` (CLI linked into `/usr/local/bin`), not `~/.hermes/hermes-agent`. Older `bootstrap.py` didn't probe that path, so it built a WebUI-only `.venv` and failed at launch with **"Python environment cannot import both WebUI dependencies and Hermes Agent."** `git pull` to update the WebUI (current `bootstrap.py` auto-discovers the FHS layout and follows the `hermes` launcher to the agent), and let the launcher pick the interpreter: when relaunch is enabled (the default: `HERMES_DISABLE_LAZY_INSTALLS` unset, `updateMechanism=self`, checkout with `.git`/`pyproject.toml`), launch preparation re-exec's a non-store interpreter into the store python before activation, so leaving `HERMES_WEBUI_PYTHON` unset lands on the managed interpreter. When the service suppresses relaunch instead, no re-exec corrects the seed interpreter, and an unset override falls through `discover_launcher_python()` to whatever non-managed python it finds (`agent_dir/venv/bin/python` if it exists, else the WebUI `.venv`, else system `python3`) — every turn then fails while the pre-flight check still passes. Those services must resolve the store python fresh at every start and export it as `HERMES_WEBUI_PYTHON` (see step 2) — never the in-tree venv, and never a saved path of any kind — see [Hermes package-managed runtime bootstrap order](#hermes-package-managed-runtime-bootstrap-order).

### Step 1 — confirm the agent location

```bash
# If you have ~/hermes-agent (the default location):
ls -la ~/hermes-agent
readlink ~/hermes-agent          # if it's a symlink, where does it resolve?
ls ~/hermes-agent/agent/__init__.py 2>&1
```

The third command must succeed (the file must exist). If it fails, your symlink is broken or pointing at a directory that's missing the agent module — fix that first.

### Step 2 — confirm the WebUI is using the right Python

```bash
cd ~/hermes-webui && ./start.sh 2>&1 | grep -iE 'agent|python|hermes_webui_python' | head -20
```

The startup log shows how the launch resolved. If the agent dir is empty or the Python is the wrong one, set the override:

```bash
export HERMES_WEBUI_AGENT_DIR=/absolute/path/to/hermes-agent
export HERMES_WEBUI_PYTHON=/absolute/path/to/working/python
./start.sh
```

For a source checkout that path is the agent venv python (`.../hermes-agent/venv/bin/python`). For a package-managed install with relaunch enabled (the default: `HERMES_DISABLE_LAZY_INSTALLS` unset, `updateMechanism=self`, checkout with `.git`/`pyproject.toml`), leave `HERMES_WEBUI_PYTHON` unset whenever the launcher discovers the agent on its own — managed activation selects and leases the committed generation on every launch. Never persist a resolved path — neither a generation path (`installs/<key>/environments/<hash>/venv/bin/python`, garbage-collected once unselected) nor a store path (`tools/python-*`, superseded on managed-python updates): both stop being the interpreter the Agent runs on. If the service suppresses relaunch (e.g. it sets `HERMES_DISABLE_LAZY_INSTALLS=1`), leaving the override unset re-selects a non-managed python — `discover_launcher_python()` prefers `agent_dir/venv/bin/python` when it exists (else the WebUI `.venv`, else system `python3`) and the pre-flight's pure-Python check passes on it while every turn fails. Those services must resolve the store python fresh at every start instead: `hermes --print-runtime-command` prints a JSON array whose element zero is the store python, so decode it in the service's own launch step (a systemd `ExecStart` wrapper or `EnvironmentFile` generator) and export it as `HERMES_WEBUI_PYTHON` (Python 3 is already required, so its standard library does the decoding):

```bash
HERMES_WEBUI_PYTHON="$(hermes --print-runtime-command \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)[0])')" || exit 1
[ -x "$HERMES_WEBUI_PYTHON" ] || exit 1
export HERMES_WEBUI_PYTHON
```

Assign, check, then export: `export VAR="$(…)"` succeeds even when the command
substitution fails, so a launcher that can't find `hermes` would otherwise start
with an empty `HERMES_WEBUI_PYTHON` instead of stopping.

A wrong extraction (e.g. `cut -d, -f1`) yields a JSON-quoted fragment instead of a path that fails loudly when the launcher execs it — never a saved path, never the pre-PM in-tree venv — see [Hermes package-managed runtime bootstrap order](#hermes-package-managed-runtime-bootstrap-order).

### Step 3 — install the agent in editable mode

This is the most common fix and resolves the original issue #1695:

```bash
cd /path/to/hermes-agent          # the directory holding pyproject.toml + the agent/ module
pip install -e .                  # use the same python that runs the WebUI
```

Then restart the WebUI:

```bash
cd ~/hermes-webui
./start.sh
```

### Step 4 — verify by importing manually

If steps 1-3 still don't work, check whether the WebUI's Python can import the agent at all:

```bash
$HERMES_WEBUI_PYTHON -c "from run_agent import AIAgent; print('ok')" 2>&1
```

(Replace `$HERMES_WEBUI_PYTHON` with the actual Python path from step 2 if the env var isn't set.) If this prints `ok`, the agent IS on `sys.path` for that Python. It does **not** prove the WebUI will serve a turn: a bare `run_agent` import pulls in no compiled extensions, so this probe passes on an interpreter the server cannot run on — see [Hermes package-managed runtime bootstrap order](#hermes-package-managed-runtime-bootstrap-order). On installs whose agent ships `hermes_bootstrap.py`, check the activated layer too by importing a compiled extension after the bootstrap import:

```bash
PYTHONPATH=/path/to/hermes-agent $HERMES_WEBUI_PYTHON -c "
import sys
import hermes_bootstrap                                        # activates the committed dependency environment
print(sys.executable)
from run_agent import AIAgent
from pydantic_core._pydantic_core import SchemaValidator        # compiled: fails on an ABI mismatch
print('ok')"
```

(On agents without `hermes_bootstrap.py` the bare probe above is the whole check — server startup supports those legacy checkouts, so don't gate them on the compiled import.) The agent's launch preparation re-exec's a non-store interpreter into the store python before activation, so run this probe the way the service runs: with the service's `HERMES_HOME`, and with `HERMES_DISABLE_LAZY_INSTALLS=1` only if the service itself sets it. That variable (plus a non-`self` update mechanism, a checkout without `.git`/`pyproject.toml`, or a failed launch preparation) suppresses the re-exec — under those conditions the probe tests the launcher's interpreter directly, which is exactly the mismatch detector. If the bare probe printed `ok` but this one fails with `No module named 'pydantic_core._pydantic_core'`, the interpreter is on the wrong side of an ABI mismatch: fix the launcher's interpreter — `HERMES_WEBUI_PYTHON` unset when relaunch is enabled, otherwise the store python resolved fresh at every start (see step 2). Reinstalling or repairing `pydantic` changes nothing, because both environments are complete in isolation.

If this fails, `import run_agent` itself is broken — check that the agent's pyproject.toml lists `run_agent` as a top-level module or that the agent dir is on PYTHONPATH:

```bash
PYTHONPATH=/path/to/hermes-agent $HERMES_WEBUI_PYTHON -c "from run_agent import AIAgent; print('ok')"
```

If adding PYTHONPATH fixes it, persist the path either via `pip install -e .` (preferred) or by setting `HERMES_WEBUI_AGENT_DIR` to that directory.

### When to file a bug

If after running steps 1-4 the import still fails *and* `pip install -e .` succeeded *and* `PYTHONPATH=... python -c "from run_agent import AIAgent"` succeeds — that's a real WebUI bug. File at https://github.com/nesquena/hermes-webui/issues with:

- The output of every command in steps 1-4
- The full diagnostic block printed by the WebUI's `ImportError` (v0.51.6+)
- Your OS, Python version, and how the agent was installed
- The interpreter your launcher resolved (or `readlink /proc/<pid>/exe` for a systemd unit)

---

### Hermes package-managed runtime bootstrap order

For package-managed Hermes installs, the server activates the discovered Agent's
`hermes_bootstrap` dependency layer before importing WebUI modules that need
third-party packages. It must **not** import `run_agent` at that point:
`api.config` first selects the active profile, then profile-sensitive Agent
application modules can be imported. Importing skills under the launch/base home
before selecting a named profile can disable their context-local home resolution
and force turns and model-catalog scopes into the legacy whole-turn lock.

The dependency layer retains Agent-owned activation and re-exec behavior; WebUI
does not choose generation directories or install into an obsolete Agent venv.
Legacy Agents and browser-only fixtures without `hermes_bootstrap.py` skip this
early activation. A failure inside a present bootstrap is logged as a warning
and startup continues, as it did when the Agent import was lazy, so the UI,
diagnostics and updater stay reachable; the Agent's own relaunch or repair exit
still stops the process. The interpreter compatibility probe may still import
`run_agent` in its disposable subprocess; that import must not leak into server
startup. If a restart fails, inspect the current service journal and selected
interpreter. This ordering repair does not remove the static fallback lock or
change cross-profile credential handling.

The launcher must still hand `bootstrap.py` an interpreter on the same side of the
Python ABI as the committed dependency generation — for example, the pre-PM
in-tree `venv` (3.11) beside a 3.14 generation. WebUI does not choose the
generation, but the interpreter it starts with decides whether that generation can
load: `activate_dependencies()` replaces `sys.path` with the generation's
`site-packages`, so a process built for another minor version starts, serves `/health`,
and then fails on **every** turn, with every MCP server reporting a connect failure
in the same breath:

```
Failed to initialize OpenAI client: No module named 'pydantic_core._pydantic_core'
module 'tools.mcp_tool' has no attribute 'StdioServerParameters'
MCP server '<name>' requires HTTP transport but mcp.client.streamable_http is not available
```

Those are the same ABI failure re-wrapped several modules deep, not a broken `mcp`
package and not broken MCP servers — do not upgrade or disable MCP servers over
them. This is also the false-negative in step 4's probe above: the bare probe's
`run_agent` import pulls in no compiled extensions, so it passes on an interpreter
the server cannot run on.

For a package-managed install the fix is to stop pinning an interpreter, not to
pin a better one — provided relaunch is enabled (the default:
`HERMES_DISABLE_LAZY_INSTALLS` unset, `updateMechanism=self`, checkout with
`.git`/`pyproject.toml`). Leave `HERMES_WEBUI_PYTHON` unset whenever the launcher
discovers the agent on its own: the agent's launch preparation re-exec's a
non-store interpreter into the store python (`~/.hermes/tools/python-*`) before
activation, and activation then selects and leases the committed generation —
the generation python itself is re-exec'd into the store python, so a saved
generation path is neither the interpreter the Agent runs on nor stable across
updates. Never persist a resolved path: saved generation paths
(`installs/<key>/environments/<hash>/venv/bin/python`) are garbage-collected
once unselected, and a saved store path (`tools/python-*`) is superseded on the
next managed-python update — in both cases the next `start.sh` launches an
interpreter the Agent no longer runs on. If an override is unavoidable — or the
service suppresses relaunch (e.g. it sets `HERMES_DISABLE_LAZY_INSTALLS=1`, in
which case an unset override falls through `discover_launcher_python()` to a
non-managed python) — resolve the store python fresh at every start and export
it as `HERMES_WEBUI_PYTHON`. `hermes --print-runtime-command` prints a JSON
array whose element zero is the store python; decode it in the service's own
launch step (a systemd `ExecStart` wrapper or `EnvironmentFile` generator):

```bash
HERMES_WEBUI_PYTHON="$(hermes --print-runtime-command \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)[0])')" || exit 1
[ -x "$HERMES_WEBUI_PYTHON" ] || exit 1
export HERMES_WEBUI_PYTHON
```

Assign, check, then export: `export VAR="$(…)"` succeeds even when the command
substitution fails, so a launcher that can't find `hermes` would otherwise start
with an empty `HERMES_WEBUI_PYTHON` instead of stopping.

That resolves per-launch instead of persisting a versioned path. Run it with
the service's `HERMES_HOME` when the install uses a non-default home (per-user
installs live at `~/.hermes/hermes-agent`; the FHS path above is the
root-on-Linux layout only), and with the service's `HERMES_RUNTIME_DIR` when it
sets one — the runtime override also steers `store_root()`, so a resolver run
without it can point at a different store than the service uses.

The bare store python needs no workaround either: run through `bootstrap.py`'s
pre-flight `_python_can_run_webui_and_agent()` probe it behaves like any managed
interpreter, because that probe itself triggers the same launch preparation and
activation. From the outside, `/health` and `/api/health/agent` both return `200`
while this is broken; only a real turn (`POST /api/chat`, or
`POST /api/chat/start` + `GET /api/chat/stream`) constructs the OpenAI client
and surfaces the mismatch.

The native Windows launcher also decides *which* Agent root that bootstrap runs
from, so the two have to agree. `start.ps1` normally keeps the source-first
order from `api.config._discover_agent_dir`, but it repairs a few displaced
layouts: a bare source checkout, the repo sibling, an Agent root (source or
pip-style) at the repo parent, or `%USERPROFILE%\hermes-agent`, when that selection has no in-root
venv and a later master-order install exists. For the layout-fallback cases the
install may win even without its own venv (deps already importable); otherwise
the install needs a `venv\Scripts\python.exe`. A source checkout that has its
own venv keeps priority, since it is launchable on its own.
`HERMES_WEBUI_AGENT_DIR` remains authoritative over both.

Current Hermes managed environments ship `ruamel.yaml` and may not include
PyYAML. WebUI reads and writes YAML through `api/yaml_compat.py`, which uses
PyYAML when it is importable and falls back to `ruamel.yaml` otherwise, and the
bootstrap probe accepts either backend.

---

## Browser becomes unresponsive while switching running conversations

If `/health` is healthy and `active_runs` still contains the tasks, a frozen browser does not mean the backend workers have crashed. Reconnecting to a long reasoning stream can replay many chunks at once; repainting the activity scene for every chunk can block the browser main thread.

Reasoning deltas remain in each conversation's `INFLIGHT` state. Display updates share the answer's coalesced render scheduler, with synchronous tail flushes at interim-answer, tool, and terminal boundaries. Queued renders check the current conversation and stream ownership before updating the pane. Transport recovery paints pending assistant prose before cancelling the queued frame, so already received text stays visible while reconnecting. Reloading the page reconnects to existing tasks; the backend does not need to restart just because the browser froze.

## "Response interrupted." marker keeps saying "no agent output was recovered"

**Symptom.** After a live response stream stops before a turn completes (manual restart, OOM, crash, browser/SSE disconnect, lost worker bookkeeping, …), the affected chat shows an `**Response interrupted.**` marker. If the run-journal for that turn is already visible on disk, the marker says the partial output was recovered; if not, it preserves the user turn and says no agent output was recovered yet.

**Why.** Sidecar repair re-checks the run-journal after it detects a stale stream and uses the result as a one-shot signal. On WSL2 (9p / DrvFs) and on some network-backed setups, the run-journal `.jsonl` is written by the stopped worker but the WebUI process reads it through a page-cache state that has not yet seen those writes — recovery returns "empty" and the marker would otherwise be baked permanently. The fix introduces a *lazy* retry path: when sidecar repair cannot read visible output but knows the stream id, it stores a `_pending_journal_recovery` flag on the marker and re-attempts recovery from `get_session()` until the journal becomes readable (or the retry budget is exhausted).

**Interruption classes.** The WebUI now keeps the user-facing cases separate instead of implying every stale stream was a restart:

- **Browser/SSE connection interrupted** — the live browser `EventSource` transport dropped. The UI reports `Connection interrupted` and tries status/replay/session restore before showing the final browser-side notice. Chat and gateway SSE errors also POST a small sanitized diagnostic event to `/api/client-events/log` (source, session id, stream id, readyState, visibility, online state, path without query string) so server logs can distinguish browser transport loss from backend worker loss.
- **Lost worker bookkeeping** — the stream id is gone and the worker registry no longer has an active run. Recovery markers carry `interruption_cause: "lost_worker_bookkeeping"` and `/api/chat/stream/status` reports `terminal_state: "lost-worker-bookkeeping"` for non-terminal journals that are no longer active.
- **Stream/run split-brain** — the stream is gone but `ACTIVE_RUNS` still lists the worker. Recovery markers carry `interruption_cause: "stream_run_split_brain"` so the transcript says this is a bookkeeping split-brain rather than a restart.
- **Process crash/restart** — `SERVER_START_TIME` is newer than `pending_started_at`, meaning the WebUI process started after the turn began. Recovery markers carry `interruption_cause: "process_restart"` and explicitly say the process-start evidence points to a crash or restart.

**Diagnostic.**

The on-disk locations below assume the default `~/.hermes/webui` state directory. If you override it via `HERMES_WEBUI_STATE_DIR`, substitute that path for `~/.hermes/webui` in every step.

1. Identify the affected session id and stream id from the marker. The marker JSON lives at `~/.hermes/webui/sessions/<sid>.json`; after the fix it shows them on the `_journal_retry_stream_id` key. Pre-fix sessions only carry the legacy wording, with no retry meta.
2. Check whether the run-journal contains real events:
   ```bash
   ls -la ~/.hermes/webui/sessions/_run_journal/<sid>/<stream_id>.jsonl
   head -2 ~/.hermes/webui/sessions/_run_journal/<sid>/<stream_id>.jsonl
   ```
   If the file exists and contains `token` / `tool` events, the lazy-retry path will pick them up the next time the session is opened.

**Fix.** Reload the session in the browser. On the next `get_session()` call the marker is re-evaluated; if the journaled events are visible on disk the marker promotes to *"The partial output above was recovered from the run journal …"* wording and the journaled assistant text + tool cards land above the marker in chronological order. No manual sidecar editing is required.

**Trigger.** Sidebar metadata polling is intentionally not enough to run this self-heal. Requests such as `/api/session?messages=0&resolve_model=0` load the session with `metadata_only=True`, skip the full messages array, and therefore skip the lazy journal retry helper. Click/open the affected conversation so the message panel performs a full `messages=1` load; that full render is what re-checks the journal and can promote the marker.

**Caps.** The lazy retry path gives up after 12 failed attempts or 24h of wall-clock age, at which point the marker is demoted to a neutral *"Partial output may have been lost."* wording so the "reload to retry" prompt doesn't linger forever for genuinely lost journals.

**When to file a bug.** If, after the fix, you see the lazy-retry wording (*"Recovering the partial output from the run journal — reload this session to retry."*) but reloading the session never promotes it to the recovered wording even though the `.jsonl` clearly contains `token` events, capture the marker JSON and the run-journal file and file a bug.

---

## "Storage on the server is full" (HTTP 507) (#9167)

**Symptom.** Sending a message, or another request that saves to the WebUI state, fails with "Storage on the server is full. Free up space and try again." The request returns HTTP 507. Some requests still report the full disk their own way: uploads answer with their own error, a few routes return their own 500, and a save that fails while a reply is streaming shows up as a stream error.

**Cause.** A write hit `ENOSPC` (no space left on device) or `EDQUOT` (disk quota exceeded) on the filesystem that holds the WebUI state. Before this change it surfaced as a generic "Internal server error".

**Recovery.** Free space on that filesystem and retry; no restart is needed.

```bash
df -h ~/.hermes/webui
du -sh ~/.hermes/webui/sessions ~/.hermes/webui/sessions/_run_journal*
```

In a container the state usually lives on a volume: check that path, not `/`. If the run journal is what grew, see the next section.

**Note.** The error and the message that failed to save exist only in the browser; reloading the session removes them, and the typed text stays in the composer.

## Run journal is large / disk keeps filling (#7613)

**Symptom.** `sessions/_run_journal/` grows without bound — hundreds of MB to several GB on installs with long-lived sessions or many long runs. Every run appends one `{run_id}.jsonl` and nothing removes them, so the directory only ever grows.

**What runs now.** An hourly sweep (on the existing maintenance tick, never on a request path) **archives** runs past the retention caps — it does *not* delete them:

```bash
du -sh ~/.hermes/webui/sessions/_run_journal          # live run files
du -sh ~/.hermes/webui/sessions/_run_journal_archive  # compressed archives
```

Archived runs live at `_run_journal_archive/<session_id>/<run_id>.jsonl.gz` and every read path (run status, session reload, replay after reconnect) falls back to them transparently, so recovery still works for archived runs.

**Caps** (env var > `settings.json` > default; `0` disables an individual cap):

| Cap | Default | Meaning |
| --- | --- | --- |
| `run_journal_retention_ttl_days` | `14` | Archive runs older than N days |
| `run_journal_retention_max_runs_per_session` | `40` | Keep at most N newest runs live per session |
| `run_journal_retention_max_bytes_per_session` | `256 MiB` | Per-session budget for live run-journal bytes |
| `run_journal_archive_ttl_days` | `0` (never) | **Only destructive knob** — delete archives older than N days (an archive a session still needs to recover an interrupted answer is kept until the session no longer references it or is deleted) |

An explicitly supplied but invalid or out-of-range value **disables** that cap
instead of falling back to `settings.json` or the default, so a typo can never
silently re-enable the operation you were trying to change.

**Notes.**

- Runs without a complete terminal row (including a journal truncated mid-write) are **never** archived — a crashed run stays in place, readable, exactly as before.
- A run the session still needs to recover an interrupted answer (its active stream, or the run an interrupted-turn marker names) stays live, so rolling back to a release that predates the archive format (such as v0.52.492) can still recover it.
- An archived run's compressed copy is verified byte-exact before the live file is dropped; a failure at any step leaves the live file untouched (a missed archive is always safe).
- Deleting a session deletes its archives too.
- Set `HERMES_WEBUI_RUN_JOURNAL_SWEEP=0` to turn the sweep off entirely.
- On Windows (no `dir_fd` support) the sweep disables itself; retention is POSIX-only until the move can be made race-safe there.
- To manually reclaim live journal bytes immediately, run a sweep in-process (the hourly schedule otherwise applies):

  ```bash
  python3 -c "from api.run_journal import sweep_run_journal; print(sweep_run_journal())"
  ```

  (Run from the repo root with the same Python/venv the server uses.)

---

## "Context compression exhausted" after a long-running turn

**Symptom.** A long-running session, often with many tool calls or a small
context-window model, ends with a `Context compression exhausted` error instead
of a final answer. The message includes a recovery action labeled `Start focused
continuation`.

**Why.** Automatic compression could not shrink the current conversation enough
to continue safely in the same model-facing context. The exhausted session is
terminal: sending a bare "continue", "go on", or "继续" would usually replay the
same oversized state and fail again, so the WebUI points the user to a focused
linked continuation instead.

**Diagnostic.**

1. Open the session JSON under your WebUI state directory, for example:
   ```bash
   jq '.recommended_recovery_action, .compression_recovery' \
     ~/.hermes/webui/sessions/<session_id>.json
   ```
2. A recoverable exhausted turn should report:
   - `recommended_recovery_action: "start_focused_continuation"`
   - `compression_recovery.terminal_state: "compression_exhausted"`
   - the final assistant error message carrying `_compressionRecovery`

**Fix.** Use the `Start focused continuation` action in the exhausted message.
The new linked session preserves the workspace, model, profile, project, and
toolset lane, but intentionally starts with an empty model-facing transcript so
the oversized exhausted tail is not replayed. After the new session opens,
describe the next narrow task explicitly instead of sending a bare continuation.

**When to file a bug.** File a bug if the exhausted message has no recovery
action, the action creates a session with the old oversized context/messages
replayed into the model-facing transcript, or a bare "continue" starts another
turn in the exhausted session instead of being blocked with recovery guidance.

---

## Installed PWA opens to a blank screen after an update

**Symptom.** The installed PWA or home-screen app opens to a blank screen after a WebUI update, while the same URL often works again in a normal browser tab.

**Why.** Reverse proxies are supported, but proxy basic auth can challenge the same-origin `sw.js`, manifest, or versioned `static/*` fetches the installed app needs while its service worker updates the shell.

**Diagnostic.**

1. Open the same WebUI URL in a regular browser tab and confirm whether it loads there.
2. Check reverse-proxy logs for `401` responses on `/sw.js`, `/manifest.json`, or versioned `/static/*` assets during the update.
3. Temporarily remove proxy basic auth and use WebUI's built-in password. If the blank screen stops after the next update, the proxy auth challenge was the trigger.

**Fix.** Prefer WebUI's own password for installed PWAs. If you keep proxy basic auth, configure it so the same-origin service-worker and shell update fetches can complete. If the installed shell is already blank, clear site data for the Hermes origin, then reopen or reinstall the PWA after that site-scoped cleanup.

**When to file a bug.** File a WebUI bug if the blank screen still reproduces without proxy basic auth, or after the proxy allows the same-origin service-worker and shell update fetches through.

---

## "Hermes Agent was updated while Hermes WebUI was running"

**Symptom.** An action that uses the in-process Agent runtime stops with a message telling you to restart Hermes WebUI manually. This can happen after `hermes update`, a Git checkout/pull in the Agent source tree, or another tool updates Hermes Agent without restarting the already-running WebUI backend.

**Why.** WebUI imports `run_agent.AIAgent` into its long-lived Python process. Continuing after a known Agent Git revision changes could combine cached modules from the old revision with source read from the new revision. Local Agent-backed actions return a retryable `409 agent_runtime_stale` with `restart_scheduled: false` before accepting a new turn. Gateway- and runner-owned chat keep their existing runtime ownership. Non-Git Agent installs preserve their existing behavior because there is no revision identity to compare; losing a previously known revision remains fail-closed.

Revision checks allow up to 10 seconds total across the three local Git reads
(worktree root, tracked module, and HEAD). Each read receives only the time
remaining before one monotonic deadline, so slow reads that finish within the
total budget do not falsely look like a changed runtime. An exhausted budget or
failed read still blocks a previously identified Git runtime; this does not
bypass the revision guard or schedule an automatic restart. This is a per-check
budget, not an end-to-end chat-request timeout; chat admission can check twice.

**Diagnostic.** The stale-runtime response includes `agent_update_state`, also preserved in asynchronous compression error status:

| Value | Observation |
| --- | --- |
| `active` | A recent Agent update marker names a live PID. |
| `incomplete` | An Agent recovery marker exists in the loaded checkout or configured venv installation. |
| `stale` | The update marker names a dead PID or is older than the diagnostic age limit. |
| `unknown` | Marker contents, PID liveness, or recovery-marker presence cannot be read or classified. |
| `unverified` | No active or recovery marker was found. Update completion and environment health remain unverified. |

These are observations, not success receipts. Hermes Agent removes `.hermes-update-in-progress` on failed and interrupted exits too. A missing or stale marker, or a readable Git revision, does not prove a completed update or a healthy environment. WebUI only reads these markers; it does not remove or repair them.

**Fix.** Check the Agent updater's outcome and resolve any failed or incomplete Agent update first. Once the Agent checkout and environment are healthy and no updater is running, restart WebUI using the same launch method that started it:

```bash
./ctl.sh restart
# Or, for a user systemd service:
systemctl --user restart hermes-webui.service
```

For a foreground `python3 bootstrap.py`, stop it with Ctrl-C and start it again. Restarting the whole computer or WSL is not required when restarting the WebUI backend succeeds. Retry the action after restarting the backend; refreshing the browser alone does not replace its imported Agent modules.

**Automatic restart prerequisite.** Revision mismatch does not schedule a WebUI restart. Safe automation requires an Agent-owned terminal success receipt bound to the exact update transaction, final revision, and healthy environment, plus an Agent-owned atomic handoff or lease that excludes new mutations across process replacement (or an Agent updater that performs the restart itself). No such public contract is verified for this integration. Repeated readiness checks followed by `os.execv()` leave a race; WebUI's own update lock does not exclude an external Agent updater. Explicit updates initiated through WebUI retain their existing behavior and are outside this revision-mismatch guard.

**When to file a bug.** File a WebUI bug if the restart-required message appears even though the Agent revision did not change or become unreadable, or if a clean WebUI restart still produces the same import error. Include the launch method, WebUI and Agent revisions, the marker diagnostic, and sanitized error text.

---

## Agent sessions list slowly (or the `state.db` read index is missing)

**Symptom.** The sidebar's imported/CLI session list takes seconds per refresh on a large Hermes profile, or a log line says a `state.db` read failed. Sessions still appear; nothing is lost.

**Why.** Every WebUI reader of the agent's `state.db` (session listing, transcript reads, lineage, gateway watcher, cron sidebar, insights, health) opens it strictly read-only (`file:...?mode=ro`). A reader never upgrades to a write-capable handle and never creates an index: on a multi-GiB `messages` table `CREATE INDEX` holds the SQLite writer lock for minutes and stalls the agent streaming into the same WAL database. When the agent's standard `idx_messages_session` index is missing (older agent, hand-rebuilt or re-imported DB), listings degrade to a bounded one-pass pre-aggregation — slower than the indexed seek, but read-only. A read-only open failure propagates to the caller's existing error boundary instead of silently reopening the file writable.

A primary `state.db` read failure keeps the existing availability behavior: a complete same-generation stale snapshot wins when available, then the independently bounded eight-entry last-known-good cache keyed without the volatile database fingerprint preserves rows across idle and streaming-frozen refreshes. In the all-profiles view, a profile whose primary read fails makes the aggregate non-authoritative, so it is never published to either cache.

The additive cron, webhook, and kanban passes, and the project-assigned recovery and unassigned refill passes, have a different failure boundary. If one of those later reads is temporarily unavailable, WebUI serves the primary rows it already loaded as an explicitly incomplete, fresh projection for that request and does not cache it; the next poll retries the optional pass. Errors while creating project metadata or building an optional row are debug-logged and skipped without misclassifying `projects.json` as an unavailable `state.db`. In all-profiles mode, an optional-pass failure therefore keeps both the affected profile's primary rows and healthy profiles' rows instead of replacing them with a stale aggregate. Claude Code discovery remains one global scan, independent of profile database availability, and runs only for unfiltered or explicit `claude-code` requests.

**Diagnostic.**

```bash
sqlite3 "file:$HOME/.hermes/state.db?mode=ro" "PRAGMA index_list(messages)"
```

`idx_messages_session` should be listed. If it is not, the agent has not created it and WebUI will not create it for you.

**Fix.** Create the covering read indexes in an explicit drained maintenance window: stop the agent (and any gateway/cron runner) writing to that `state.db`, then run:

```bash
python3 scripts/ensure_state_db_read_indexes.py --db ~/.hermes/state.db --confirm-drained
```

- `--confirm-drained` is mandatory: it is your assertion that no agent turn is running against the database. The tool does not verify it.
- `--lock-file PATH` (optional) additionally holds an exclusive non-blocking lock on `PATH` (`flock` on POSIX, `msvcrt.locking` on Windows) for deployments that serialise agent turns on a lock file; a held lock makes the tool exit without touching the database. Without `--lock-file` no lock primitive is required, so the script runs on native Windows as well. On Windows the lock covers byte 0 of `PATH`; a new or empty lock file is initialised with one byte first (an existing lock file is never rewritten).
- The tool opens the database `mode=rw` (never `rwc`): a mistyped path raises instead of creating an empty database. Indexes are created inside one `BEGIN IMMEDIATE` transaction and rolled back on any error.
- It is idempotent and prints a JSON status per index (`created` / `existing` / `skipped`). `skipped` means this database's schema lacks a column that index keys on (an older agent); the indexes the schema does support are still created. An existing index with a different table, key shape or collation is reported as `Incompatible index` and never replaced; an index that is not covering (`EXPLAIN QUERY PLAN`) is reported as `Index is not covering`.
- Windows UNC profiles (`HERMES_HOME=\\server\share\...`) are supported: readers and this tool build the empty-authority URI `file:////server/share/state.db` that the bundled SQLite accepts.

**When to file a bug.** File a WebUI bug if the listing stays slow after the tool reports `existing` for `idx_messages_session`, if the tool reports `Incompatible index` on an untouched agent-created database, or if a read-only open fails on a local path. Include the tool's JSON output, the `PRAGMA index_list(messages)` result, and the sanitized error text.

---

## 404 after login when password auth is enabled

**Symptom.** After enabling password authentication (`HERMES_WEBUI_PASSWORD`), logging in redirects to `/sessions` and the browser shows a `404 not found` error instead of the chat interface.

**Why.** The server-side redirect after login targets `/sessions` (plural), but that path was missing from the explicit SPA-shell allowlist in `handle_get()`. Without auth the bug is invisible because the SPA handles `/sessions` client-side and the server route is never hit — only the server-side post-login redirect exposes it.

**Fix.** `/sessions` is now included alongside `/` and `/index.html` in the set of paths that serve the SPA shell. No configuration change is needed.

---

## Update fetch cannot create a remote-tracking ref

**Symptom.** After a remote branch rename, Git reports that
`refs/remotes/origin/onboarding` exists and it cannot create
`refs/remotes/origin/onboarding/next` (Git older than 2.51), or only
`some local refs could not be updated; try running 'git remote prune origin'`
(Git 2.51 and newer, which batches fetch ref updates).

**Recovery.** For the updater's `fetch origin` commands and the default clone
mapping (`+refs/heads/*:refs/remotes/origin/*`), the runner retries this collision
once with `--prune --no-prune-tags` and an explicit remote-tracking-only
mapping, so config changes during recovery cannot widen the prune destinations.
Git removes stale remote-tracking refs before fetching their replacements;
local branches, local-only tags, and
working-tree edits remain intact. Custom mappings (including mappings into
local tags or branches), explicit refspecs, and other failures retain their
normal diagnostics and require manual inspection instead of automatic pruning.

## Update fetch is cancelled before it completes

**Symptom.** Update check or apply reports that a fetch was cancelled at its
deadline, although a manual fetch eventually succeeds.

**Why.** A fetch can spend time waiting for the remote and then start automatic
Git maintenance. In a partial clone, maintenance can itself download missing
historical objects. The updater gives each fetch/pull 60 seconds and disables
automatic maintenance for that command only; repository configuration is not
changed. Ref-collision recovery retains its one bounded retry. Check, apply,
force-update, and lock-recovery retry requests allow five minutes for the
sequential operations and cleanup.

**Recovery.** On timeout the updater kills the command's process group on POSIX.
On Windows it runs the command inside a per-call Job Object and terminates the
job, which stops the whole tree even when the direct child has already exited.
It never deletes Git lock files.
Existing maintenance started outside this command is not cancelled.
Run repository maintenance separately while the Agent is idle if needed.

**When to file a bug.** Include sanitized Git stderr, Git version, whether this
is a partial clone, and whether child processes survive the cancelled command.
A remote can still exceed the deadline; a timeout does not by itself prove an
authentication failure or a merge conflict.

## Update check reports a Git authentication or fetch failure

**Symptom.** The update status is stale or reports `fetch failed`, `Authentication failed`, or
`could not read Username`, or `unable to get password from user` (Git 2.47+).
Git's own prompts are disabled; credential-helper UI depends on the helper.

**Why.** Update checks are unattended. WebUI removes inherited askpass, SSH-command, proxy, and Git
config injection settings; disables checkout-controlled askpass and credential helpers; and forces
SSH batch mode. Generic and URL-scoped credential helpers from trusted user and system Git config
remain available when declared directly in the primary system/global files.
Git Credential Manager also receives `GCM_INTERACTIVE=never` and
`credential.interactive=false`: cached credentials may authenticate a check, but a GCM cache miss
must fail without opening its GUI or browser login. Git itself honors
`credential.interactive` starting in 2.47; other credential helpers may ignore
these controls and still open a browser or GUI. These controls follow
[GCM's environment contract](https://github.com/git-ecosystem/git-credential-manager/blob/main/docs/environment.md#gcm_interactive)
and [configuration contract](https://github.com/git-ecosystem/git-credential-manager/blob/main/docs/configuration.md#credentialinteractive). `include` and
`includeIf` are not followed for credential helpers, `core.sshCommand`, or `ssh.variant`:
included files may be checkout-controlled even when Git labels their scope global. Move these
settings into the main user/system config if needed. The explicit scope reads also work on
Git versions before 2.26. A trusted user/system `core.sshCommand` is retained with the batch option for
its trusted or detected SSH variant (`-oBatchMode=yes` for OpenSSH, `-batch` for PuTTY/Plink),
as is an inherited `SSH_AUTH_SOCK`. A checkout-controlled `core.gitProxy` is rejected only when it applies
to the active `git://` remote's host; ordinary `git://` remotes without an applicable override remain
supported. Push checks follow `branch.<name>.pushRemote`, `remote.pushDefault`,
`branch.<name>.remote`, then `origin`. Checks cover every selected remote `pushurl`,
or every `url` when no `pushurl` exists; fetch/pull use only the first fetch URL.
Any applicable checkout-controlled proxy blocks the entire push before it starts.
A trusted SSH command is preserved/probed when any actual push destination uses SSH.
Remote-helper forms such as `ext::`, `ssh::`, and `https::` are rejected because the
transport prefix names a helper command.

**Diagnostic.** Run the project diagnostic for each checkout named by the update status:

```bash
python3 scripts/diagnose_update_git.py /path/to/checkout
```

The diagnostic reads the origin, accepts built-in HTTP(S), SSH, and `git://` remote forms,
applies the update runner's proxy guard in the original checkout, then probes the captured
URL outside the checkout so repository-controlled remote helpers and URL rewrites cannot run. It
reports fixed failure categories instead of relaying Git or credential-helper output, and redacts
checkout paths, origin paths, URL credentials, tokens, and secret query values.

**Fix.** Configure a non-interactive user/system credential helper for a private HTTPS origin, or use
an SSH origin with a key already loaded in the SSH agent seen by WebUI. Restart WebUI if necessary so
it inherits the correct `SSH_AUTH_SOCK`, then rerun the diagnostic and update check. Custom SSH
commands must declare or auto-detect as OpenSSH, Plink, PuTTY, or TortoisePlink; Git's `simple` variant
fails closed. Only SSH destinations trigger the five-second, stdin-disabled `-G`
configuration probe for custom-named commands; local paths and HTTP(S) never invoke
the SSH wrapper. The probe uses Git's resolved shell rather than requiring `sh` on PATH;
only a successful probe enables OpenSSH batch mode. Explicit interactive `BatchMode` options
(including whitespace forms such as `-o 'BatchMode no'`) fail closed rather than relying on
a later option to override OpenSSH's first-value semantics. Failed/unknown probes fail closed.

**When to file a bug.** File a WebUI bug if the diagnostic succeeds under the same user and
environment but the update check still fails, or if either path opens a credential prompt. Include
only sanitized hosts and errors; do not include credential-bearing URLs, tokens, or private paths.

---

## "OpenCode Go model picker shows a model that errors when you send" (or is missing newly released models)

**Symptom.** One of two directions:

1. A model selected from the OpenCode Go group fails on the first message (`model not found`, `Model is unavailable`, or a region error), even though the picker offered it.
2. A newly released OpenCode Go model does not appear in the picker at all, and must be typed into the Custom Model ID box.

**Why.** The Go picker follows the **live** Go-tier catalog (`https://opencode.ai/zen/go/v1/models`) whenever the installed Hermes Agent is v0.20.5 or newer. That endpoint advertises a superset of what a given tier, key, or region can actually serve — an id can be listed and still fail on send. Conversely, an id the endpoint serves but the WebUI's static fallback list predates is missing when the live path is unavailable (Agent older than v0.20.5, probe failure, or offline); the static list mirrors Hermes core's curated Go catalog and can lag new releases by design.

**Diagnostic.** Check which path is feeding your picker:

```bash
hermes --version          # live path requires >= 0.20.5
curl -sS https://opencode.ai/zen/go/v1/models \
  -H "Authorization: Bearer $OPENCODE_GO_API_KEY" | head -50
```

Interpret the two together:

- **Failing model absent from the `curl` output** → it was delisted upstream (for example `ox-alpha-free`, removed from the relay on 2026-09-09). A picker can still offer it from a **stale catalog merge**: Hermes core merges its own curated Go list into the live result, and every Agent release *through v0.21.1 (tag `v2026.9.7`)* still carries the delisted id in that list — verified at runtime against v0.21.0, where the live path serves 37 ids including `ox-alpha-free`. The removal is committed on core `main` (2026-09-09 sync) but **no released Agent version includes it yet** — and `main` reports the same `0.21.1` version string as the stale tag, so a version number alone cannot tell you whether the fix is in. Until a release notes the 2026-09-09 catalog sync, the **verified workaround is the config allowlist** (below); selecting the dead entry is harmless to other models (it errors on send, nothing else).
- **Failing model present in the `curl` output** → the relay lists it but your tier/region cannot serve it; the picker is behaving correctly. Pin the models you actually use with an explicit allowlist in `config.yaml`, which takes precedence over both the live catalog and the fallback:

  ```yaml
  providers:
    opencode-go:
      models:
        - kimi-k3
        - glm-5.3
  ```

  A lighter per-provider exclude capability is tracked in #7507.
- **Missing new model, Agent ≥ v0.20.5** → the live catalog is the source; refresh or check the endpoint with the `curl` above (cold rebuilds are also bounded by a 4-second foreground budget — the first picker open after a restart can serve the last-known list while the live rebuild finishes in the background, so re-open the picker once before concluding it's stale).
- **Missing new model, Agent older than v0.20.5** → the static fallback is serving by design; upgrade the Agent to ≥ v0.20.5 so the picker reads the live catalog.

**When to file a bug.** File a WebUI bug if a model fails on send *and* appears in the `curl` output for your key (a routing problem), or if a model is missing with Agent ≥ v0.20.5 and the live catalog reachable (fallback used when it should not be).

---

## MCP panel shows another profile's servers, or "Live status for this profile is unavailable"

**Symptom.** With several profiles, the MCP settings panel of profile A shows a server as *Active* with a tool count while the tool inventory is empty (or lists profile B's tools); `/reload-mcp` on one profile stops the other profile's servers; or the MCP panel and the external Notes drawer show the notice *"Live status for this profile is unavailable right now"* and `/reload-mcp` answers *"MCP runtime scope could not be confirmed"*.

**Why.** Hermes Agent keeps one in-process MCP ledger per WebUI process and keys a connection by profile only when it can tell the request serves a profile other than the process's own. The WebUI binds every MCP status read and `/reload-mcp` to the request profile (`ARCHITECTURE.md` §4.10). While a chat turn is streaming, the WebUI mirrors that turn's profile into `HERMES_HOME`; Agents that predate `hermes_constants.pin_process_hermes_home` cannot distinguish that mirror from the process profile, so the WebUI withholds runtime data and refuses the reload instead of showing or resetting another profile's connection.

**Diagnostic commands.**

```bash
# runtime_scope: "profile" (bound), "legacy_process" (Agent without profile-scoped MCP),
# "unavailable" (scope could not be confirmed right now)
curl -s -b "hermes_profile=<profile>" http://127.0.0.1:8787/api/mcp/servers | python3 -m json.tool | grep -E '"(name|status|tool_count|runtime_scope)"'
python3 -c "import hermes_constants; print(hasattr(hermes_constants, 'pin_process_hermes_home'))"
```

**Fix.** `unavailable` while a turn is running is expected: refresh once the turn finishes. If it persists with no turn running, the Agent predates the process-home pin; upgrade Hermes Agent. `legacy_process` means the Agent has no profile-scoped MCP ledger at all; its `/reload-mcp` stays process-wide by design. After changing a profile's `mcp_servers`, run `/reload-mcp` **from that profile**: it only resets that profile's own connections and retries its failed servers.

**When to file a bug.** File a WebUI bug if `runtime_scope` is `"profile"` and a server is still reported *Active* with tools you cannot see in the inventory, or if `/reload-mcp` from one profile changes another profile's `tool_count`.

---

## Memory is off, or a memory provider is disabled for a profile (#8517)

**Symptom.** Agents stop recalling or saving memory (the built-in MEMORY.md/USER.md, an external provider such as Hindsight or Mnemosyne, or both), on some profiles or once more than one profile is in use. The WebUI server log has a `[webui] #8517:` warning.

**Why.** WebUI holds every agent to the memory of its own session's profile and fails closed (#8517): when it cannot prove that, the profile runs without that memory instead of reading or writing another profile's. Each is logged once per WebUI process (the shared-instance one once per pair of profiles):

| Log text | Cause | Effect |
|---|---|---|
| `has no context-local home override (older than v0.18.0)` | Hermes Agent older than v0.18.0 | All memory (external and built-in) is off for every agent. |
| `claim_instance seam was not found (Agents older than 2026-10-17 have none)` | No callable `claim_instance` in the module that defines the Agent's `MemoryManager` (`agent.memory_manager`, or `agent.memory_manager.manager` on Agents where it is a package), and this WebUI serves several profiles (a named profile directory exists, or two profile homes were used) | External providers are off for every agent; built-in memory still works. A single-profile install keeps them. |
| `returned the same shared provider instance that already serves profile home` | The provider plugin hands every agent one shared instance | The first profile that used it keeps it until the WebUI restarts; the others run without it. |

If Hermes Agent declines to claim an external provider while building a session agent, WebUI includes that provider in the session memory status. Built-in memory remains available when otherwise enabled. This status reports the refusal; recording it does not change whether the constructed agent is cached.

Session boundaries (cache eviction, a new chat, shutdown) commit memory as the session's owner. A commit that cannot run as the owner is logged as `not run` (`The work stays pending`); one the Agent refuses logs `It is NOT counted as committed; the work stays pending`. Both are retried at the next boundary. WebUI notices the Agent's refusal at the Agent's own refusal function (`agent.memory_caller_scope._refuse`), before anything is logged, so the refusal is detected whatever the logging configuration (levels above WARNING, disabled loggers, `logging.disable`) and that configuration is never changed (#8613). An Agent without that function has no caller-scope check and never refuses. An evicted agent whose owner cannot be resolved (its session file was removed outside the WebUI) gets no session end — an unknown owner never commits — but its provider is no longer left running for that alone (#8613): the WebUI releases it without a session end, and only once it can prove the evicted agent is the LAST holder of every provider instance it serves. A provider instance shared with a live agent of the same profile therefore keeps running for that agent, and a construction or a queued save that is still using the instance holds the release back until it is done. While it waits, the log says the provider `was NOT released` and names the reason. A release that only queued memory work holds back is kept, and runs on its own once that work has drained, without another session boundary.
**Diagnostic commands.** Run the Python lines with the Agent's interpreter (the one the WebUI uses).

```bash
grep -E '\[webui\] #(8517|8613|8804)' <webui-server-log>
python3 -c "import hermes_constants as h; print('v0.18.0 home override:', callable(getattr(h, 'set_hermes_home_override', None)))"
python3 -c "import sys, agent.memory_manager as m; s = sys.modules[m.MemoryManager.__module__]; print('claim_instance:', callable(getattr(s, 'claim_instance', None)))"
```

**Fix.** Upgrade Hermes Agent and restart the WebUI. For the shared-instance warning, the provider plugin must return a new instance per agent (the documented provider contract); until it does, only the first profile keeps it.

**When to file a bug.** File a WebUI bug if memory is off while every diagnostic prints `True` and there is no shared-instance warning, or if one profile's memory shows another profile's entries.

---

## Memoryless turns on an older Hermes Agent, or a background summary left running after an eviction (#8804)

**Symptom.** On a Hermes Agent from before 2026-10-19 (for example v0.22.2), a turn sometimes runs without memory right after another session of the same profile was evicted, and the WebUI server log has a `[webui] #8804:` warning. Or, with `compression.prepare_ahead` turned on, the log says a background summary pass `runs to completion unused`.

**Why.** Two cleanups run when the WebUI evicts an agent. Both fail closed.

- **Old-Agent memory release (#8806).** An Agent whose memory manager has neither `release_soft` nor `claim_teardown` (before 2026-10-19) is released with its own `shutdown_all`. The evicted agent is then marked shut down, so a later close can't commit memory or close the provider a second time. On an Agent without `claim_instance` (before 2026-10-17), the WebUI can't keep a new agent off a provider instance that is being closed. So a construction for the same profile waits up to 30 seconds for that teardown to settle. If it is still running after that, the agent is built without memory for that turn and is not cached, and the next turn constructs it again.
- **Background summary of an evicted agent (#8808).** When the session's owner can't be resolved (#8613), the WebUI refuses the evicted agent's shutdown, and with it the context engine's session end: a plugin engine's `on_session_end` may write session data. The one part that still runs is the Agent's own cancel of a pending background summary pass (`compression.prepare_ahead`, off by default, Agent v0.22.6 or later), with the reason `agent_released`, the same call the Agent makes when it releases an agent itself. It runs only when the engine is exactly the Agent's built-in compressor holding the Agent's own prepared-summary state, and only inside the profile home the agent was built under. In every other case the pass is left running and completes unused: one model call whose result nobody reads.

| Log text | Level | Cause | Effect |
|---|---|---|---|
| `a teardown of the memory provider of profile home ... is still running` | WARNING | Agent without `claim_instance`; a same-profile teardown outlasted the 30 s wait | That session's agent runs without memory for this turn and is rebuilt on the next. |
| `context engine is not the Agent's built-in compressor, so it is left alone` | WARNING, once per process | A plugin context engine on an evicted agent whose owner is unresolved | Its session end doesn't run (fail closed); a summary pass it started runs on. |
| `was not cancelled (...); it runs to completion unused` | WARNING, once per process | The profile home the agent was built under couldn't be entered (the reason is in the parentheses) | The background summary pass completes, and its result is discarded. |
| `holds prepared-summary state that is not the Agent's own` | DEBUG | The built-in compressor carries prepared-summary state that isn't the Agent's own object | Left alone; the pass runs on. |
| `cancelling the prepared summary failed` | DEBUG | The Agent's cancel raised (the traceback follows) | The agent is still marked shut down. |

The other `#8804` DEBUG lines (`could not record the build home`, `could not mark ... shut down`) mean a write to an attribute of the agent failed; they are diagnostic only. DEBUG lines appear only when the WebUI logs at DEBUG.

**Diagnostic commands.** Run the Python lines with the Agent's interpreter (the one the WebUI uses).

```bash
grep -E '\[webui\] #8804' <webui-server-log>
python3 -c "import agent.memory_manager as m; print('release_soft:', callable(getattr(m.MemoryManager, 'release_soft', None)))"
python3 -c "import sys, agent.memory_manager as m; s = sys.modules[m.MemoryManager.__module__]; print('claim_instance:', callable(getattr(s, 'claim_instance', None)))"
```

**Fix.** Upgrade Hermes Agent and restart the WebUI. From 2026-10-19 on, the Agent's own soft release takes over and no construction waits. Leave `compression.prepare_ahead` off unless you use it; with it on, an eviction whose owner can't be resolved can cost one unused background model call.

**When to file a bug.** File a WebUI bug if the memoryless-turn warning repeats for the same profile on turn after turn (a teardown that never settles), or if memory is off on an Agent that prints `True` for both diagnostics and there is no `#8804` or `#8517` warning.

---

## Credentials appear masked (or unmasked) in the server log (#8984)

**Symptom.** The server log shows a provider `base_url` whose userinfo is replaced by asterisks — `https://***:***@host/v1` — instead of the `user:<password>@host` form. A credential in clear is not expected behaviour: the WebUI masks the credential shapes at its own log boundary (see Why), so a clear credential points at the redaction opt-out or a bug.

**Why.** The WebUI installs one root log handler on stderr at WARNING so that Agent library warnings are masked instead of falling through to Python's last-resort handler. The handler owns the boundary, and it enforces the credential-output guarantee itself — it does not delegate it to the Agent:

- **The boundary mask** runs on the handler's output in every dependency state — no Agent installed, an Agent build whose formatter does not mask a shape, or a formatter that raises. It masks the URL userinfo pair (`user:<password>@` becomes `***:***@`), a credential-named query parameter, a credential-named JSON/YAML field, a credential-named assignment (`OPENAI_API_KEY=<value>`), a `Bearer` token, and the token shapes the WebUI's own patterns carry. The scheme and the host stay readable, so a diagnostic line keeps its value. A key is classified by its words: a setting suffix after a credential word (`TOKEN_LIMIT`, `AUTH_METHOD`, `SECRET_NAME`, `PASSWORD_MIN_LENGTH`) or an ordinary word that merely starts with one (`TOKENIZER`, `AUTHOR`, `prompt_tokens`) keeps its plain value, while a key that is itself a credential name (`PASSWORD`, `OPENAI_API_KEY`, `SERVICE_PASSWORD`) is masked whatever the value looks like — a short or numeric value under an actual credential name is still a credential.
- **The Agent's own `agent.redact.RedactingFormatter`** is the primary, richer policy whenever it is importable — it masks far more than the shapes above (API keys, tokens, headers, private keys). The handler resolves it **when a record is formatted**, not when the handler is installed, because the Agent can become importable after startup (the bootstrap transition that installs missing Agent dependencies runs later in the process's life).
- **When a shape still cannot be masked**, the record is REFUSED, not written: the line is replaced with `[credential redacted: masking unavailable]` instead of the credential. This is the fail-closed case — the log loses that line's detail, but the credential does not reach the log. A non-secret diagnostic line is never refused or rewritten: the refusal marker is reserved for a line that still carries a credential shape the boundary could not mask.

The WebUI's own mask exists because the Agent's coverage depends on its version: `RedactingFormatter.format` only started masking the whole userinfo pair in Agent v0.23.2 (via `redact_log_urls`); builds from v0.23.0/v0.23.1 mask the password alone, and v0.22.0 masks neither. Both layers produce the same shape, so the line looks identical whichever layer masked it.

The boundary covers the credential shapes it recognises. It is a pattern-based mask, not a complete secret scanner: a credential in a shape no pattern matches (a bare, unlabelled secret in free text, for instance) is not covered, and a shape it cannot mask is refused rather than written — but a shape it does not recognise at all cannot be detected. Treat the server log as sensitive and redact it before sharing.

One legitimate clear case: redaction follows the Agent's `security.redact_secrets` policy, so an Agent explicitly configured to allow raw credentials in logs is honoured — the WebUI does not override the operator's policy. Without an Agent there is no policy to honour, so the built-in mask applies.

Masking applies to the server's own stdout/stderr stream only. The Logs panel (`agent.log`, `errors.log`, `gateway.log` under the Hermes home) is written by the Agent with its own handlers and is unaffected.

**Diagnostic commands.** Use the interpreter the server actually runs on — the shell's `python3` may be a different one, and the Agent directory is only on `sys.path` for that interpreter. The startup banner names both the Agent directory and the selected Python:

```
  agent dir   : /path/to/hermes-agent
  python      : /path/to/python
```

Read that banner from wherever your server's output went — it is not always on the terminal:

```bash
# The server log: $HERMES_WEBUI_STATE_DIR (default: $HERMES_HOME/webui, else ~/.hermes/webui).
grep -iE 'agent dir|python' "${HERMES_WEBUI_STATE_DIR:-${HERMES_HOME:-$HOME/.hermes}/webui}"/bootstrap-*.log | tail -5
```

On a POSIX launch from a terminal the server inherits your shell's stdout, so the same two lines are in the terminal output; on Windows, and when the launcher starts the server as a detached child, stdout/stderr are redirected into `bootstrap-<port>.log` instead. If the server is already running, read the banner from its log — starting it again is not required.

Then run the check with that interpreter, and with the Agent directory importable:

```bash
# The server's selected Python (from the banner, or $HERMES_WEBUI_PYTHON).
PY=/path/to/python

# Confirm the Agent's formatter is reachable from that interpreter.
"$PY" -c "import sys; sys.path.insert(0, '/path/to/hermes-agent'); \
from agent.redact import RedactingFormatter; print(RedactingFormatter)"

# Or, with the Agent already on the path (the venv that has it installed):
"$PY" -c "from agent.redact import RedactingFormatter; print(RedactingFormatter)"
```

A failure here means the Agent is not importable for the server's interpreter — the Agent venv (`<agent dir>/venv/bin/python`) is the one that normally has it. The credential shapes the boundary knows are still masked by the WebUI's own mask, but the Agent's broader policy (private keys, database connection strings, platform-specific token formats) is only active when the formatter is importable, so fix that; see "AIAgent not available -- check that hermes-agent is on sys.path" above for the full recovery flow.

**Fix.** Nothing to fix if the userinfo is masked — that is the intended behavior. If a credential is in clear, check the opt-out first: an Agent configured with `security.redact_secrets: false` (or `HERMES_REDACT_SECRETS=false`) deliberately logs raw credentials, and the WebUI honours that policy. With redaction not opted out, a clear credential is a bug — install the Hermes Agent (or its dependencies) and restart the WebUI, then file it if it persists.

**When to file a bug.** File a WebUI bug if a credential is in clear in the server log while redaction is not opted out (the Agent's formatter being importable is no longer required — the WebUI masks the recognised shapes itself), if a line was refused with `[credential redacted: masking unavailable]` while the credential was in a shape the boundary should recognise, or if masking changes the shape of a non-secret log line.

---

## Other troubleshooting

This document grows over time. If a recurring failure mode isn't covered here yet, add it via PR. The format for each entry: **Symptom → Why → Diagnostic commands → Fix → When to file a bug**.

Related references:

- [`docs/supervisor.md`](supervisor.md) — process-supervisor setup (launchd, systemd, supervisord, runit/s6) including the bootstrap supervisor-foreground flag.
- [`docs/docker.md`](docker.md) — Docker compose setup, common failure modes, bind-mount migration.
- [`docs/wsl-autostart.md`](wsl-autostart.md) — WSL2 auto-start at login on Windows.
- [`docs/EXTENSIONS.md`](EXTENSIONS.md) — WebUI extension injection, security model, examples.
