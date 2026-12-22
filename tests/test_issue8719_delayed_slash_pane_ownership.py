"""#8719: delayed slash-command rows and newSession ownership stay on the issuing chat.

Exercises the REAL ``send()`` and ``_setComposerAfterCliOnlyExplainer()`` from
``static/messages.js``, the REAL ``newSession()`` from ``static/sessions.js``,
and the REAL ``COMMANDS`` / ``resolveBundleCommand()`` from ``static/commands.js``
in a Node ``vm`` context with controllable deferred promises.

Covers:
1. Both CLI-only explainer branches (``cli_only: true`` and non-dispatchable)
   when switching chats during metadata lookup.
2. Mid-switch ``_loadingSessionId`` targeting another chat while ``S.session``
   still points at the issuing chat.
3. Empty-pane start when another chat is opened before metadata resolves.
4. Comment 1: joining an in-flight ``newSession(false, {awaitWorkspaceLoad: true})``
   and switching to another chat carrying identical command text before
   ``loadDir('.')`` finishes.
5. Backend-exec (``_AGENT_COMMANDS_RUN_ON_WEBUI``), plugin commands, ``/pet``,
   ``/sessions`` + ``/resume``, ``/moa`` usage & error, skill-bundle error
   (including empty-pane ``resolveBundleCommand`` calling real ``newSession()``),
   fail-closed registry-unavailable notice, built-in echo/noEcho commands, and
   the switch-away-and-return positive control.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
COMMANDS_JS = (REPO_ROOT / "static" / "commands.js").read_text(encoding="utf-8")
MESSAGES_JS = (REPO_ROOT / "static" / "messages.js").read_text(encoding="utf-8")
SESSIONS_JS = (REPO_ROOT / "static" / "sessions.js").read_text(encoding="utf-8")

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _extract_new_session() -> str:
    start = SESSIONS_JS.index("async function newSession(flash, options={}){")
    end = SESSIONS_JS.index("\n// #2971 ", start)
    return SESSIONS_JS[start:end]


NEW_SESSION_SRC = _extract_new_session()

_REGISTRY = [
    {
        "name": "plan",
        "description": "Write a plan",
        "category": "Session",
        "aliases": [],
        "cli_only": True,
        "args_hint": "<prompt>",
    },
    {
        "name": "agents",
        "description": "Manage background agents",
        "category": "Session",
        "aliases": ["tasks"],
        "cli_only": False,
    },
    {
        "name": "reload-mcp",
        "description": "Reload MCP servers",
        "category": "MCP",
        "aliases": [],
        "cli_only": False,
    },
    {
        "name": "myplugin",
        "description": "Run plugin command",
        "category": "Plugin",
        "aliases": [],
        "cli_only": False,
    },
]


def _run_vm(
    command: str,
    script_body: str,
    *,
    start_session: str | None = "sid-A",
    registry: list[dict] | None = None,
    registry_error: bool = False,
    use_real_new_session: bool = False,
    bundle_entries: list[dict] | None = None,
    extra_setup: str = "",
) -> dict:
    init_session = (
        f"{{ session_id: {json.dumps(start_session)}, title: 'A', workspace: '/ws', profile: 'default' }}"
        if start_session
        else "null"
    )
    reg_json = json.dumps(_REGISTRY if registry is None else registry)
    bundles_json = json.dumps(bundle_entries or [])
    new_session_setup = (
        f"""
        let _newSessionInFlight = null;
        let _loadingSessionId = null;
        let _loadSessionGeneration = 0;
        let _activeProject = null;
        const NO_PROJECT_FILTER = '__none__';
        let _sessionSourceFilter = 'webui';
        let _messagesTruncated = false;
        let _oldestIdx = 0;
        let _projectPickerOpenEpoch = 0;
        function _newSessionPendingText() {{ return 'Creating...'; }}
        function _setNewSessionPending() {{}}
        function _rememberNewChatDraftSession() {{}}
        function _setActiveSessionUrl() {{}}
        function _setSessionViewedCount() {{}}
        function _announceNewSessionWorkspace() {{}}
        function _retireProjectPickerForExplicitRepaint() {{}}
        function _deferWorkspaceRefreshForSession() {{}}
        function refreshSessionList() {{ return Promise.resolve(); }}
        {NEW_SESSION_SRC}
        """
        if use_real_new_session
        else """
        let _loadingSessionId = null;
        let _loadSessionGeneration = 0;
        async function newSession() {
          __calls.push('newSession');
          const created = { session_id: 'sid-new', title: 'New', workspace: '/ws', profile: 'default', messages: [] };
          S.session = created;
          S.messages = [];
          return created;
        }
        """
    )

    script = textwrap.dedent(
        f"""
        const vm = require('vm');
        const msgInput = {{
          value: {json.dumps(command)},
          style: {{}},
          scrollHeight: 0,
          addEventListener() {{}},
          removeEventListener() {{}},
          focus() {{}},
          blur() {{}},
          setSelectionRange() {{}},
        }};
        const genericEl = {{
          value: '',
          textContent: '',
          innerHTML: '',
          style: {{}},
          dataset: {{}},
          addEventListener() {{}},
          removeEventListener() {{}},
          setAttribute() {{}},
          removeAttribute() {{}},
          classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains() {{ return false; }} }},
          appendChild() {{}},
          querySelectorAll() {{ return []; }},
        }};
        const calls = [];
        const saves = [];
        const renderCounts = {{ messages: 0, hideCmdDropdown: 0, dismissDropdown: 0 }};
        const apiCalls = [];
        let releaseCommands = null;
        const commandsGate = new Promise(resolve => {{ releaseCommands = resolve; }});
        let releaseLoadDir = null;
        const loadDirGate = new Promise(resolve => {{ releaseLoadDir = resolve; }});
        let holdLoadDir = false;
        let failMoaResolve = false;
        let failBundleResolve = false;
        let releaseBundleResolve = null;
        let holdBundleResolve = false;
        const bundleResolveGate = new Promise(resolve => {{ releaseBundleResolve = resolve; }});
        let releaseMoaResolve = null;
        let holdMoaResolve = false;
        const moaResolveGate = new Promise(resolve => {{ releaseMoaResolve = resolve; }});
        let releaseRenderSessionList = null;
        let holdRenderSessionList = false;
        const renderSessionListGate = new Promise(resolve => {{ releaseRenderSessionList = resolve; }});
        let releaseAgentExec = null;
        let holdAgentExec = false;
        const agentExecGate = new Promise(resolve => {{ releaseAgentExec = resolve; }});
        let releasePluginExec = null;
        let holdPluginExec = false;
        const pluginExecGate = new Promise(resolve => {{ releasePluginExec = resolve; }});
        let releasePetExec = null;
        let holdPetExec = false;
        const petExecGate = new Promise(resolve => {{ releasePetExec = resolve; }});
        let releaseSkills = null;
        let holdSkills = false;
        const skillsGate = new Promise(resolve => {{ releaseSkills = resolve; }});
        let sessionCounter = 0;

        const ctx = {{
          console,
          window: {{
            addEventListener() {{}},
            requestAnimationFrame() {{ return 1; }},
          }},
          document: {{
            addEventListener() {{}},
            getElementById(id) {{ return id === 'msg' ? msgInput : genericEl; }},
            querySelector() {{ return null; }},
            createElement() {{ return {{ ...genericEl, dataset: {{}} }}; }},
          }},
          localStorage: {{ getItem() {{ return null; }}, setItem() {{}}, removeItem() {{}} }},
          t: key => key,
          S: {{
            busy: false,
            session: {init_session},
            pendingFiles: [],
            messages: [],
            activeProfile: 'default',
            activeStreamId: null,
            toolCalls: [],
          }},
          INFLIGHT: {{}},
          _pendingSelections: [],
          _sendInProgress: false,
          _sendInProgressSid: null,
          _composerTextWithPendingSelections() {{ return msgInput.value; }},
          _flushSelectionBlocksToComposer() {{}},
          _dismissHandoffHint() {{}},
          _clearStaleBusyStateBeforeSend() {{ return false; }},
          _clearComposerAfterQueuedSelectionSend() {{}},
          _chatPayloadModelState() {{ return {{ model: '', model_provider: '' }}; }},
          queueSessionMessage() {{}},
          updateQueueBadge() {{}},
          renderTray() {{}},
          showToast() {{}},
          renderMessages() {{ renderCounts.messages++; }},
          renderSessionList: async () => {{
            calls.push('renderSessionList');
            if (holdRenderSessionList) await renderSessionListGate;
          }},
          loadDir: async (p) => {{
            calls.push('loadDir:' + p);
            if (holdLoadDir) await loadDirGate;
          }},
          autoResize() {{}},
          hideCmdDropdown() {{ renderCounts.hideCmdDropdown++; }},
          syncTopbar() {{}},
          setBusy() {{}},
          setComposerStatus() {{}},
          setStatus() {{}},
          updateSendBtn() {{}},
          clearOptimisticSessionStreaming() {{}},
          clearLiveToolCards() {{}},
          appendThinking() {{}},
          markInflight() {{}},
          saveInflightState() {{}},
          startApprovalPolling() {{}},
          startClarifyPolling() {{}},
          _fetchYoloState() {{}},
          attachLiveStream() {{}},
          renderSessionListFromCache() {{}},
          $: id => id === 'msg' ? msgInput : genericEl,
          EventSource: function() {{ this.addEventListener = () => {{}}; this.close = () => {{}}; }},
          URL: function() {{ this.href = ''; }},
          location: {{ href: 'http://localhost/', protocol: 'http:', host: 'localhost' }},
          setInterval: () => 0,
          clearInterval: () => 0,
          setTimeout: () => 0,
          clearTimeout: () => 0,
          api: async (path, options) => {{
            apiCalls.push(path);
            if (path === '/api/commands') {{
              await commandsGate;
              if ({json.dumps(registry_error)}) throw new Error('registry unavailable');
              return {{ commands: {reg_json} }};
            }}
            if (path === '/api/commands/bundles') return {{ bundles: {bundles_json} }};
            if (path === '/api/commands/bundles/resolve') {{
              if (holdBundleResolve) await bundleResolveGate;
              if (failBundleResolve) throw new Error('bundle boom');
              return {{ message: 'expanded bundle prompt' }};
            }}
            if (path === '/api/commands/moa/resolve') {{
              if (holdMoaResolve) await moaResolveGate;
              if (failMoaResolve) throw new Error('moa boom');
              return {{ usage: '/moa <prompt>' }};
            }}
            if (path === '/api/commands/exec') {{
              const body = JSON.parse((options && options.body) || '{{}}');
              calls.push('exec:' + body.command);
              if (body.command.startsWith('/myplugin')) {{
                if (holdPluginExec) await pluginExecGate;
              }} else {{
                if (holdAgentExec) await agentExecGate;
              }}
              return {{ output: 'ok:' + body.command }};
            }}
            if (path === '/api/skills') {{
              if (holdSkills) await skillsGate;
              return {{ skills: [] }};
            }}
            if (path === '/api/session/new') {{
              sessionCounter++;
              const sid = 'sid-created-' + sessionCounter;
              calls.push('api:new:' + sid);
              return {{ session: {{ session_id: sid, title: 'Created ' + sessionCounter, workspace: '/ws', profile: 'default', messages: [] }} }};
            }}
            if (path === '/api/chat/start') return {{ stream_id: 's1' }};
            if (path === '/api/extensions/status') {{
              if (holdPetExec) await petExecGate;
              return {{ enabled: true, extensions: [] }};
            }}
            throw new Error('unexpected api path: ' + path);
          }},
          __msgInput: msgInput,
          __calls: calls,
          __saves: saves,
          __renderCounts: renderCounts,
          __apiCalls: apiCalls,
          __releaseCommands: () => releaseCommands(),
          __holdLoadDir: (v) => {{ holdLoadDir = !!v; }},
          __releaseLoadDir: () => releaseLoadDir(),
          __failMoaResolve: (v) => {{ failMoaResolve = !!v; }},
          __holdMoaResolve: (v) => {{ holdMoaResolve = !!v; }},
          __releaseMoaResolve: () => releaseMoaResolve(),
          __failBundleResolve: (v) => {{ failBundleResolve = !!v; }},
          __holdBundleResolve: (v) => {{ holdBundleResolve = !!v; }},
          __releaseBundleResolve: () => releaseBundleResolve(),
          __holdRenderSessionList: (v) => {{ holdRenderSessionList = !!v; }},
          __releaseRenderSessionList: () => releaseRenderSessionList(),
          __holdAgentExec: (v) => {{ holdAgentExec = !!v; }},
          __releaseAgentExec: () => releaseAgentExec(),
          __holdPluginExec: (v) => {{ holdPluginExec = !!v; }},
          __releasePluginExec: () => releasePluginExec(),
          __holdPetExec: (v) => {{ holdPetExec = !!v; }},
          __releasePetExec: () => releasePetExec(),
          __holdSkills: (v) => {{ holdSkills = !!v; }},
          __releaseSkills: () => releaseSkills(),
        }};
        ctx.window.window = ctx.window;
        vm.createContext(ctx);
        vm.runInContext({json.dumps(COMMANDS_JS)}, ctx);
        vm.runInContext({json.dumps(MESSAGES_JS)}, ctx);
        vm.runInContext({json.dumps(new_session_setup)}, ctx);
        vm.runInContext(`
          _handleComposerDraftPostFailure = () => {{}};
          _saveComposerDraftNow = (sid, text, files) => {{ __saves.push({{ sid, text }}); return Promise.resolve(); }};
          const _origMarkDismissed = typeof markSlashDropdownDismissed === 'function' ? markSlashDropdownDismissed : () => {{}};
          markSlashDropdownDismissed = () => {{ __renderCounts.dismissDropdown++; return _origMarkDismissed(); }};
          const _origHideCmdDropdown = typeof hideCmdDropdown === 'function' ? hideCmdDropdown : () => {{}};
          hideCmdDropdown = () => {{ __renderCounts.hideCmdDropdown++; return _origHideCmdDropdown(); }};
          {extra_setup}
        `, ctx);
        (async () => {{
          const result = await vm.runInContext(`(async () => {{
            const tick = async () => {{ for (let i = 0; i < 20; i++) await Promise.resolve(); }};
            const switchTo = (sid, value, msgs) => {{
              S.session = sid ? {{ session_id: sid, title: sid, workspace: '/ws', profile: 'default' }} : null;
              S.messages = Array.isArray(msgs) ? msgs : [];
              if (typeof value === 'string') __msgInput.value = value;
            }};
            {script_body}
          }})()`, ctx);
          process.stdout.write(JSON.stringify({{
            result,
            calls,
            saves,
            renderCounts,
            apiCalls,
            messages: ctx.S.messages.map(m => ({{ role: m.role, content: String(m.content) }})),
            composer: msgInput.value,
            sid: ctx.S.session && ctx.S.session.session_id,
          }}));
        }})().catch(err => {{
          console.error(err && err.stack || err);
          process.exit(1);
        }});
        """
    )
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as handle:
        handle.write(script)
        path = Path(handle.name)
    try:
        proc = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=30)
    finally:
        path.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise RuntimeError(f"node VM failed:\n{proc.stderr}")
    return json.loads(proc.stdout)


@pytest.mark.parametrize("command", ["/plan A migration", "/agents"])
def test_cli_only_branches_skip_rows_and_composer_writes_after_switch(command):
    """Both cli_only=true (/plan) and non-dispatchable (/agents) branches must
    not push explainer rows, re-render, hide the dropdown, or touch chat B's
    composer/draft when the user switches away during metadata lookup."""
    out = _run_vm(
        command,
        """
        const p = send();
        await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseCommands();
        await p; await tick();
        return {};
        """,
    )
    assert out["sid"] == "sid-B"
    assert out["messages"] == [], out["messages"]
    assert out["renderCounts"]["messages"] == 0, out["renderCounts"]
    assert out["renderCounts"]["hideCmdDropdown"] == 0, out["renderCounts"]
    assert out["composer"] == "B draft", out["composer"]
    assert out["saves"] == [], out["saves"]


@pytest.mark.parametrize("command", ["/plan A migration", "/agents"])
def test_cli_only_branches_skip_when_another_chat_is_loading_over_owner(command):
    """During a session switch, S.session still points at sid-A while
    _loadingSessionId already targets sid-B. Neither explainer rows nor
    composer/draft writes may fire over the departing pane."""
    out = _run_vm(
        command,
        """
        const p = send();
        await tick();
        _loadingSessionId = 'sid-B';
        __releaseCommands();
        await p; await tick();
        return {};
        """,
    )
    assert out["messages"] == [], out["messages"]
    assert out["renderCounts"]["messages"] == 0, out["renderCounts"]
    assert out["renderCounts"]["hideCmdDropdown"] == 0, out["renderCounts"]
    assert out["composer"] == command, out["composer"]
    assert out["saves"] == [], out["saves"]


@pytest.mark.parametrize("command", ["/plan A migration", "/agents"])
def test_empty_pane_cli_only_does_not_create_or_pollute_opened_chat(command):
    """Sending from an empty pane and opening chat B (even with identical
    command text) before metadata resolves must not call newSession() or write
    rows/drafts into B."""
    out = _run_vm(
        command,
        """
        const p = send();
        await tick();
        switchTo('sid-B', __msgInput.value, []);
        __releaseCommands();
        await p; await tick();
        return {};
        """,
        start_session=None,
    )
    assert out["sid"] == "sid-B"
    assert not [c for c in out["calls"] if c == "newSession"], out["calls"]
    assert out["messages"] == [], out["messages"]
    assert out["renderCounts"]["messages"] == 0, out["renderCounts"]
    assert out["renderCounts"]["hideCmdDropdown"] == 0, out["renderCounts"]
    assert out["composer"] == command, out["composer"]
    assert out["saves"] == [], out["saves"]


@pytest.mark.parametrize("command", ["/agents", "/plan A migration"])
def test_joining_in_flight_new_session_await_workspace_load_does_not_hijack_chat_b(command):
    """#8719 comment 1: joining an in-flight newSession({awaitWorkspaceLoad:true})
    and switching to chat B with identical command text before loadDir('.')
    settles must bind ownership to the created session, never to chat B."""
    out = _run_vm(
        command,
        """
        __holdLoadDir(true);
        const createPromise = newSession(false, { awaitWorkspaceLoad: true });
        await tick();
        // Simulate empty-pane send() joining _newSessionInFlight after the
        // session was created on the server while loadDir('.') is still pending.
        S.session = null;
        S.messages = [];
        const sendPromise = send();
        await tick();
        __releaseCommands();
        await tick();
        // Now switch to chat B carrying the exact same command text.
        __renderCounts.messages = 0;
        switchTo('sid-B', __msgInput.value, []);
        __releaseLoadDir();
        const created = await createPromise;
        await sendPromise;
        await tick();
        return { createdSid: created && created.session_id };
        """,
        start_session=None,
        use_real_new_session=True,
    )
    assert out["result"]["createdSid"] == "sid-created-1", out["result"]
    assert out["sid"] == "sid-B"
    assert out["messages"] == [], out["messages"]
    assert out["renderCounts"]["messages"] == 0, out["renderCounts"]
    assert out["renderCounts"]["hideCmdDropdown"] == 0, out["renderCounts"]
    assert out["composer"] == command, out["composer"]
    assert out["saves"] == [], out["saves"]


def test_joining_in_flight_new_session_delivers_explainer_when_staying_on_created_chat():
    """Positive control for #8719 comment 1: staying on the newly created chat
    through loadDir('.') delivers the explainer rows and updates its composer/draft."""
    out = _run_vm(
        "/plan A migration",
        """
        __holdLoadDir(true);
        const createPromise = newSession(false, { awaitWorkspaceLoad: true });
        await tick();
        const sendPromise = send();
        await tick();
        __releaseCommands();
        await tick();
        __releaseLoadDir();
        const created = await createPromise;
        await sendPromise;
        await tick();
        return { createdSid: created && created.session_id };
        """,
        start_session=None,
        use_real_new_session=True,
    )
    want = "Without executing anything yet, write an implementation plan for: A migration"
    assert out["result"]["createdSid"] == "sid-created-1"
    assert out["sid"] == "sid-created-1"
    assert [m["role"] for m in out["messages"]] == ["user", "assistant"], out["messages"]
    assert out["composer"] == want, out["composer"]
    assert out["saves"] == [{"sid": "sid-created-1", "text": want}], out["saves"]
    assert out["renderCounts"]["hideCmdDropdown"] == 1


def test_backend_exec_skips_after_switch_during_metadata_and_during_exec():
    """Switching during metadata lookup must not execute the backend command;
    switching during execution must not push output rows into chat B."""
    during_meta = _run_vm(
        "/reload-mcp",
        """
        const p = send();
        await tick();
        switchTo('sid-B', '/reload-mcp', []);
        __releaseCommands();
        await p; await tick();
        return {};
        """,
    )
    assert not [c for c in during_meta["calls"] if c.startswith("exec:")], during_meta["calls"]
    assert during_meta["messages"] == []
    assert during_meta["composer"] == "/reload-mcp"
    assert during_meta["renderCounts"]["hideCmdDropdown"] == 0

    during_exec = _run_vm(
        "/reload-mcp",
        """
        __holdAgentExec(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        switchTo('sid-B', 'B note', []);
        __releaseAgentExec();
        await p; await tick();
        return {};
        """,
    )
    assert "exec:/reload-mcp" in during_exec["calls"]
    assert during_exec["messages"] == []
    assert during_exec["renderCounts"]["messages"] == 0
    assert during_exec["composer"] == "B note"
    assert during_exec["renderCounts"]["hideCmdDropdown"] == 0


def test_backend_exec_delivers_both_rows_when_returning_to_issuing_chat():
    """Switch A -> B -> A during backend exec: A receives [user, assistant] in order."""
    out = _run_vm(
        "/reload-mcp",
        """
        __holdAgentExec(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        const savedAMessages = S.messages;
        switchTo('sid-B', 'B note', []);
        switchTo('sid-A', '/reload-mcp', savedAMessages);
        __releaseAgentExec();
        await p; await tick();
        return {};
        """,
    )
    assert [m["role"] for m in out["messages"]] == ["user", "assistant"], out["messages"]
    assert out["messages"][1]["content"] == "ok:/reload-mcp"
    assert out["composer"] == ""
    assert out["renderCounts"]["hideCmdDropdown"] == 1


def test_plugin_command_skips_after_switch_during_metadata_and_exec():
    """Plugin commands obey the same ownership guard across metadata and exec awaits."""
    during_meta = _run_vm(
        "/myplugin run",
        """
        const p = send();
        await tick();
        switchTo('sid-B', 'B note', []);
        __releaseCommands();
        await p; await tick();
        return {};
        """,
    )
    assert not [c for c in during_meta["calls"] if c.startswith("exec:")], during_meta["calls"]
    assert during_meta["messages"] == []
    assert during_meta["composer"] == "B note"

    during_exec = _run_vm(
        "/myplugin run",
        """
        __holdPluginExec(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        switchTo('sid-B', 'B note', []);
        __releasePluginExec();
        await p; await tick();
        return {};
        """,
    )
    assert "exec:/myplugin run" in during_exec["calls"]
    assert during_exec["messages"] == []
    assert during_exec["renderCounts"]["messages"] == 0
    assert during_exec["composer"] == "B note"
    assert during_exec["renderCounts"]["hideCmdDropdown"] == 0


def test_pet_command_skips_after_switch_and_delivers_when_current():
    """Delayed /pet output never leaks into another chat."""
    switched = _run_vm(
        "/pet feed",
        """
        __holdPetExec(true);
        const p = send();
        await tick();
        switchTo('sid-B', 'B note', []);
        __releasePetExec();
        await p; await tick();
        return {};
        """,
    )
    assert switched["messages"] == []
    assert switched["renderCounts"]["messages"] == 0
    assert switched["composer"] == "B note"
    assert switched["renderCounts"]["hideCmdDropdown"] == 0

    same = _run_vm(
        "/pet feed",
        """
        __holdPetExec(true);
        const p = send();
        await tick();
        __releasePetExec();
        await p; await tick();
        return {};
        """,
    )
    assert [m["role"] for m in same["messages"]] == ["user", "assistant"], same["messages"]
    assert same["composer"] == ""
    assert same["renderCounts"]["hideCmdDropdown"] == 1


@pytest.mark.parametrize("command", ["/sessions", "/resume"])
def test_sessions_and_resume_respect_switch_and_composer_edits(command):
    """/sessions and /resume clear the composer only when the issuing view is
    still active and its composer still holds the command text."""
    switched = _run_vm(
        command,
        """
        __holdRenderSessionList(true);
        const p = send();
        await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseRenderSessionList();
        await p; await tick();
        return {};
        """,
    )
    assert switched["composer"] == "B draft"
    assert switched["renderCounts"]["hideCmdDropdown"] == 0

    edited = _run_vm(
        command,
        """
        __holdRenderSessionList(true);
        const p = send();
        await tick();
        __msgInput.value = 'new text typed meanwhile';
        __releaseRenderSessionList();
        await p; await tick();
        return {};
        """,
    )
    assert edited["composer"] == "new text typed meanwhile"
    assert edited["renderCounts"]["hideCmdDropdown"] == 0

    unchanged = _run_vm(
        command,
        """
        __holdRenderSessionList(true);
        const p = send();
        await tick();
        __releaseRenderSessionList();
        await p; await tick();
        return {};
        """,
    )
    assert unchanged["composer"] == ""
    assert unchanged["renderCounts"]["hideCmdDropdown"] == 1

    empty_unchanged = _run_vm(
        command,
        """
        __holdRenderSessionList(true);
        const p = send();
        await tick();
        __releaseRenderSessionList();
        await p; await tick();
        return {};
        """,
        start_session=None,
    )
    assert empty_unchanged["composer"] == ""
    assert empty_unchanged["renderCounts"]["hideCmdDropdown"] == 1


def test_moa_usage_and_error_skip_after_switch():
    """Both bare /moa usage output and /moa <args> error rows stay off chat B."""
    usage_switched = _run_vm(
        "/moa",
        """
        __holdMoaResolve(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseMoaResolve();
        await p; await tick();
        return {};
        """,
    )
    assert usage_switched["messages"] == []
    assert usage_switched["renderCounts"]["messages"] == 0
    assert usage_switched["composer"] == "B draft"
    assert usage_switched["renderCounts"]["hideCmdDropdown"] == 0

    error_switched = _run_vm(
        "/moa compare options",
        """
        __failMoaResolve(true);
        __holdMoaResolve(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseMoaResolve();
        await p; await tick();
        return {};
        """,
    )
    assert error_switched["messages"] == []
    assert error_switched["renderCounts"]["messages"] == 0
    assert error_switched["composer"] == "B draft"
    assert error_switched["renderCounts"]["hideCmdDropdown"] == 0

    error_same = _run_vm(
        "/moa compare options",
        """
        __failMoaResolve(true);
        const p = send();
        await tick();
        __releaseCommands();
        await p; await tick();
        return {};
        """,
    )
    assert [m["role"] for m in error_same["messages"]] == ["user", "assistant"]
    assert "MoA unavailable" in error_same["messages"][1]["content"]
    assert error_same["composer"] == ""
    assert error_same["renderCounts"]["hideCmdDropdown"] == 1


def test_bundle_error_skips_after_switch_including_empty_pane_real_new_session():
    """Skill-bundle errors stay off chat B both when switching from A and when
    resolveBundleCommand() created a session from an empty pane."""
    bundles = [{"name": "mybundle", "description": "Test bundle"}]

    switched_from_a = _run_vm(
        "/mybundle arg",
        """
        __failBundleResolve(true);
        __holdBundleResolve(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseBundleResolve();
        await p; await tick();
        return {};
        """,
        bundle_entries=bundles,
    )
    assert switched_from_a["messages"] == []
    assert switched_from_a["renderCounts"]["messages"] == 0
    assert switched_from_a["composer"] == "B draft"
    assert switched_from_a["renderCounts"]["hideCmdDropdown"] == 0

    empty_switched = _run_vm(
        "/mybundle arg",
        """
        __failBundleResolve(true);
        __holdBundleResolve(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        __renderCounts.messages = 0;
        switchTo('sid-B', 'B draft', []);
        __releaseBundleResolve();
        await p; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        bundle_entries=bundles,
    )
    assert empty_switched["sid"] == "sid-B"
    assert empty_switched["messages"] == []
    assert empty_switched["renderCounts"]["messages"] == 0
    assert empty_switched["composer"] == "B draft"
    assert empty_switched["renderCounts"]["hideCmdDropdown"] == 0

    empty_same = _run_vm(
        "/mybundle arg",
        """
        __failBundleResolve(true);
        const p = send();
        await tick();
        __releaseCommands();
        await p; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        bundle_entries=bundles,
    )
    assert empty_same["sid"] == "sid-created-1"
    assert [m["role"] for m in empty_same["messages"]] == ["user", "assistant"]
    assert "Bundle command error" in empty_same["messages"][1]["content"]
    assert empty_same["composer"] == ""
    assert empty_same["renderCounts"]["hideCmdDropdown"] == 1


def test_fail_closed_registry_unavailable_respects_switch_and_edits():
    """Fail-closed notice skips switched chats and does not dismiss/hide the
    dropdown over a newer composer edit in the same chat."""
    switched = _run_vm(
        "/agents",
        """
        __holdSkills(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseSkills();
        await p; await tick();
        return {};
        """,
        registry_error=True,
    )
    assert switched["messages"] == []
    assert switched["renderCounts"]["messages"] == 0
    assert switched["renderCounts"]["dismissDropdown"] == 0
    assert switched["renderCounts"]["hideCmdDropdown"] == 0
    assert switched["composer"] == "B draft"

    edited = _run_vm(
        "/agents",
        """
        __holdSkills(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        __msgInput.value = '/new draft edit';
        __releaseSkills();
        await p; await tick();
        return {};
        """,
        registry_error=True,
    )
    assert [m["role"] for m in edited["messages"]] == ["user", "assistant"]
    assert "temporarily unavailable" in edited["messages"][1]["content"]
    assert edited["renderCounts"]["dismissDropdown"] == 0
    assert edited["renderCounts"]["hideCmdDropdown"] == 0
    assert edited["composer"] == "/new draft edit"

    unchanged = _run_vm(
        "/agents",
        """
        const p = send();
        await tick();
        __releaseCommands();
        await p; await tick();
        return {};
        """,
        registry_error=True,
    )
    assert [m["role"] for m in unchanged["messages"]] == ["user", "assistant"]
    assert unchanged["composer"] == "/agents"
    assert unchanged["renderCounts"]["dismissDropdown"] == 1
    assert unchanged["renderCounts"]["hideCmdDropdown"] == 1


def test_builtin_echo_command_joining_slow_new_session_skips_after_switch():
    """A built-in echo command started from an empty pane that joins an
    in-flight newSession() must not push or run on chat B after switching away;
    a noEcho command (/new) still clears its composer."""
    echo_switched = _run_vm(
        "/echo-test",
        """
        __holdLoadDir(true);
        const createPromise = newSession(false, { awaitWorkspaceLoad: true });
        await tick();
        S.session = null;
        S.messages = [];
        const sendPromise = send();
        await tick();
        switchTo('sid-B', '/echo-test', []);
        __releaseLoadDir();
        await createPromise;
        await sendPromise;
        await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        extra_setup="""
          COMMANDS.push({
            name: 'echo-test',
            noEcho: false,
            fn: () => { __calls.push('builtin-ran'); },
          });
        """,
    )
    assert "builtin-ran" not in echo_switched["calls"]
    assert echo_switched["messages"] == []
    assert echo_switched["composer"] == "/echo-test"

    no_echo = _run_vm(
        "/noecho-test",
        """
        const p = send();
        await p; await tick();
        return {};
        """,
        extra_setup="""
          COMMANDS.push({
            name: 'noecho-test',
            noEcho: true,
            fn: () => { __calls.push('noecho-ran'); },
          });
        """,
    )
    assert "noecho-ran" in no_echo["calls"]
    assert no_echo["composer"] == ""
    assert no_echo["renderCounts"]["hideCmdDropdown"] == 1


def test_return_to_issuing_chat_before_metadata_resolves_still_delivers():
    """Switching A -> B -> A before metadata resolves still delivers the
    explainer rows and rewrites A's composer/draft."""
    out = _run_vm(
        "/plan A migration",
        """
        const p = send();
        await tick();
        switchTo('sid-B', 'B draft', []);
        switchTo('sid-A', '/plan A migration', []);
        __releaseCommands();
        await p; await tick();
        return {};
        """,
    )
    want = "Without executing anything yet, write an implementation plan for: A migration"
    assert out["sid"] == "sid-A"
    assert [m["role"] for m in out["messages"]] == ["user", "assistant"]
    assert out["composer"] == want
    assert out["saves"] == [{"sid": "sid-A", "text": want}]
    assert out["renderCounts"]["hideCmdDropdown"] == 1


def test_bundle_created_session_id_is_cleared_from_cached_metadata():
    """A failing empty-pane bundle call must not leave _createdSessionId on the
    cached object returned by getBundleCommandMetadata() across later runs."""
    bundles = [{"name": "mybundle", "description": "Test bundle"}]
    out = _run_vm(
        "/mybundle arg",
        """
        __failBundleResolve(true);
        const first = send();
        await tick();
        __releaseCommands();
        await first;
        await tick();
        const metaAfterFail = await getBundleCommandMetadata('mybundle');
        const leakedAfterFail = Object.prototype.hasOwnProperty.call(metaAfterFail, '_createdSessionId');

        // Seed a stale _createdSessionId directly and verify resolveBundleCommand clears it
        // before running when a session is already active.
        metaAfterFail._createdSessionId = 'stale-sid';
        __failBundleResolve(false);
        switchTo('sid-A', '/mybundle arg', []);
        await resolveBundleCommand('/mybundle arg', metaAfterFail);
        const leakedAfterResolve = Object.prototype.hasOwnProperty.call(metaAfterFail, '_createdSessionId');
        return { leakedAfterFail, leakedAfterResolve };
        """,
        start_session=None,
        use_real_new_session=True,
        bundle_entries=bundles,
    )
    assert out["result"]["leakedAfterFail"] is False
    assert out["result"]["leakedAfterResolve"] is False


def test_set_composer_after_cli_only_explainer_skips_while_switching_over_owner():
    """Direct call to _setComposerAfterCliOnlyExplainer must consult
    _isSessionCurrentPane(owner.sid), not just S.session.session_id, so a
    pending switch to chat B cannot rewrite or save chat A's draft."""
    out = _run_vm(
        "/plan x",
        """
        _loadingSessionId = 'sid-B';
        _setComposerAfterCliOnlyExplainer('REWRITTEN', { sid: 'sid-A', text: '/plan x' });
        return {};
        """,
        start_session="sid-A",
    )
    assert out["composer"] == "/plan x"
    assert out["saves"] == []


def test_empty_pane_cli_only_skips_new_session_when_another_chat_starts_loading():
    """When sending /agents from an empty pane and loadSession('sid-B') starts
    while metadata is in flight (S.session still null), send() must not create
    an orphan session."""
    out = _run_vm(
        "/agents",
        """
        const p = send();
        await tick();
        _loadingSessionId = 'sid-B';
        _loadSessionGeneration++;
        __releaseCommands();
        await p;
        await tick();
        return {};
        """,
        start_session=None,
    )
    assert not [c for c in out["calls"] if c == "newSession"], out["calls"]
    assert out["sid"] is None
    assert out["messages"] == []
    assert out["composer"] == "/agents"


def test_get_bundle_command_metadata_returns_fresh_copy_for_concurrent_calls():
    """Concurrent calls to getBundleCommandMetadata() must not share a mutable
    cached object where one call's _createdSessionId can clobber another's."""
    bundles = [{"name": "mybundle", "description": "Test bundle"}]
    out = _run_vm(
        "/mybundle arg",
        """
        __releaseCommands();
        const a = await getBundleCommandMetadata('mybundle');
        const b = await getBundleCommandMetadata('mybundle');
        a._createdSessionId = 'sid-1';
        return { sameRef: a === b, bHasId: Object.prototype.hasOwnProperty.call(b, '_createdSessionId') };
        """,
        bundle_entries=bundles,
    )
    assert out["result"]["sameRef"] is False
    assert out["result"]["bHasId"] is False


def test_empty_pane_bundle_skips_resolve_and_success_post_after_switching_to_idle_chat():
    """From an empty pane: switching to chat B during metadata lookup must not
    call /api/commands/bundles/resolve with B's session_id; switching to idle
    chat B while /api/commands/bundles/resolve succeeds must not post into B."""
    bundles = [{"name": "mybundle", "description": "Test bundle"}]
    during_meta = _run_vm(
        "/mybundle arg",
        """
        const p = send();
        await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseCommands();
        await p;
        await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        bundle_entries=bundles,
    )
    assert "/api/commands/bundles/resolve" not in during_meta["apiCalls"]
    assert "/api/chat/start" not in during_meta["apiCalls"]
    assert during_meta["composer"] == "B draft"

    during_resolve = _run_vm(
        "/mybundle arg",
        """
        __holdBundleResolve(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseBundleResolve();
        await p;
        await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        bundle_entries=bundles,
    )
    assert "/api/commands/bundles/resolve" in during_resolve["apiCalls"]
    assert "/api/chat/start" not in during_resolve["apiCalls"]
    assert during_resolve["sid"] == "sid-B"
    assert during_resolve["composer"] == "B draft"


_GATE_SESSION_NEW = """
  const __origApi = api;
  let __releaseNew = null;
  const __newGate = new Promise(r => { __releaseNew = r; });
  api = async (p, o) => { if (p === '/api/session/new') await __newGate; return __origApi(p, o); };
"""


@pytest.mark.parametrize("command", ["/plan A migration", "/reload-mcp"])
def test_empty_pane_slash_command_survives_own_pending_creation(command):
    """Empty-pane slash command must deliver into the pane's own pending
    newSession() even when /api/session/new answers before /api/commands."""
    out = _run_vm(
        command,
        """
        const createPromise = newSession(false, {awaitWorkspaceLoad: true, worktree: false});
        await tick();
        const sendPromise = send();
        await tick();
        __releaseNew(); await tick();
        __releaseCommands(); await tick();
        await createPromise; await sendPromise; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        extra_setup=_GATE_SESSION_NEW,
    )
    assert out["sid"] == "sid-created-1", out
    assert [m["role"] for m in out["messages"]] == ["user", "assistant"], out


@pytest.mark.parametrize("command", ["/plan A migration", "/reload-mcp"])
def test_empty_pane_slash_command_reverse_order_and_pending_load_dir(command):
    """Empty-pane slash command delivers into sid-created-1 both when
    /api/commands resolves before /api/session/new and when loadDir('.') is
    still pending after /api/session/new installed S.session."""
    rev = _run_vm(
        command,
        """
        const createPromise = newSession(false, {awaitWorkspaceLoad: true, worktree: false});
        await tick();
        const sendPromise = send();
        await tick();
        __releaseCommands(); await tick();
        __releaseNew(); await tick();
        await createPromise; await sendPromise; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        extra_setup=_GATE_SESSION_NEW,
    )
    assert rev["sid"] == "sid-created-1", rev
    assert [m["role"] for m in rev["messages"]] == ["user", "assistant"], rev

    pending_dir = _run_vm(
        command,
        """
        __holdLoadDir(true);
        const createPromise = newSession(false, {awaitWorkspaceLoad: true, worktree: false});
        await tick();
        const sendPromise = send();
        await tick();
        __releaseNew(); await tick();
        __releaseCommands(); await tick();
        await sendPromise; await tick();
        const beforeDirDone = { sid: S.session && S.session.session_id, roles: S.messages.map(m => m.role) };
        __releaseLoadDir();
        await createPromise; await tick();
        return beforeDirDone;
        """,
        start_session=None,
        use_real_new_session=True,
        extra_setup=_GATE_SESSION_NEW,
    )
    assert pending_dir["result"] == {"sid": "sid-created-1", "roles": ["user", "assistant"]}, pending_dir


@pytest.mark.parametrize("command", ["/plan A migration", "/reload-mcp"])
def test_empty_pane_slash_command_drops_after_switching_past_own_created_chat(command):
    """If the user switches to chat B after the empty pane's own newSession()
    creates sid-created-1 and before /api/commands returns, the command drops."""
    out = _run_vm(
        command,
        """
        const createPromise = newSession(false, {awaitWorkspaceLoad: true, worktree: false});
        await tick();
        const sendPromise = send();
        await tick();
        __releaseNew(); await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseCommands(); await tick();
        await createPromise; await sendPromise; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        extra_setup=_GATE_SESSION_NEW,
    )
    assert out["sid"] == "sid-B", out
    assert out["messages"] == [], out
    assert out["composer"] == "B draft", out
    assert not [c for c in out["calls"] if c.startswith("exec:")], out["calls"]


def test_empty_pane_slash_command_preexisting_load_session_restore():
    """Preexisting loadSession('sid-restored') on an empty pane: landing before
    /api/commands adopts and delivers; switching to B afterward drops; remaining
    pending allows execution."""
    landed = _run_vm(
        "/reload-mcp",
        """
        _loadingSessionId = 'sid-restored';
        _loadSessionGeneration = 1;
        const p = send();
        await tick();
        S.session = { session_id: 'sid-restored', title: 'Restored', workspace: '/ws', profile: 'default' };
        _loadingSessionId = null;
        __releaseCommands();
        await p; await tick();
        return {};
        """,
        start_session=None,
    )
    assert landed["sid"] == "sid-restored", landed
    assert [m["role"] for m in landed["messages"]] == ["user", "assistant"], landed
    assert "exec:/reload-mcp" in landed["calls"], landed["calls"]

    switched = _run_vm(
        "/reload-mcp",
        """
        _loadingSessionId = 'sid-restored';
        _loadSessionGeneration = 1;
        const p = send();
        await tick();
        S.session = { session_id: 'sid-restored', title: 'Restored', workspace: '/ws', profile: 'default' };
        _loadingSessionId = null;
        switchTo('sid-B', 'B draft', []);
        _loadSessionGeneration++;
        __releaseCommands();
        await p; await tick();
        return {};
        """,
        start_session=None,
    )
    assert switched["sid"] == "sid-B", switched
    assert switched["messages"] == [], switched
    assert switched["composer"] == "B draft", switched
    assert not [c for c in switched["calls"] if c.startswith("exec:")], switched["calls"]

    still_pending = _run_vm(
        "/reload-mcp",
        """
        _loadingSessionId = 'sid-restored';
        _loadSessionGeneration = 1;
        const p = send();
        await tick();
        __releaseCommands();
        await p; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
    )
    assert still_pending["sid"] == "sid-created-1", still_pending
    assert "api:new:sid-created-1" in still_pending["calls"], still_pending["calls"]
    assert "exec:/reload-mcp" in still_pending["calls"], still_pending["calls"]

    phase2_still_loading = _run_vm(
        "/reload-mcp",
        """
        _loadingSessionId = 'sid-restored';
        _loadSessionGeneration = 1;
        const p = send();
        await tick();
        S.session = { session_id: 'sid-restored', title: 'Restored', workspace: '/ws', profile: 'default' };
        __releaseCommands();
        await p; await tick();
        return {};
        """,
        start_session=None,
    )
    assert phase2_still_loading["sid"] == "sid-restored", phase2_still_loading
    assert phase2_still_loading["messages"] == [], phase2_still_loading
    assert phase2_still_loading["composer"] == "/reload-mcp", phase2_still_loading
    assert not [c for c in phase2_still_loading["calls"] if c.startswith("exec:")], phase2_still_loading["calls"]


def test_pet_command_both_gates_block_handler_after_switch():
    """Both /pet gates prevent handlePetSlashCommand from running after a switch:
    gate 1 blocks a pending switch on an existing chat; gate 2 blocks after newSession."""
    gate1_existing = _run_vm(
        "/pet feed",
        """
        _loadingSessionId = 'sid-B';
        _loadSessionGeneration++;
        const p = send();
        await p; await tick();
        return {};
        """,
        extra_setup="""
          handlePetSlashCommand = async () => { __calls.push('pet-ran'); return { handled: true, message: 'fed' }; };
        """,
    )
    assert "pet-ran" not in gate1_existing["calls"], gate1_existing["calls"]
    assert gate1_existing["messages"] == [], gate1_existing

    gate2_after_new = _run_vm(
        "/pet feed",
        """
        __holdLoadDir(true);
        const createPromise = newSession(false, { awaitWorkspaceLoad: true, worktree: false });
        await tick();
        const sendPromise = send();
        await tick();
        __releaseNew(); await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseLoadDir();
        await createPromise; await sendPromise; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        extra_setup=_GATE_SESSION_NEW
        + "\n  handlePetSlashCommand = async () => { __calls.push('pet-ran'); return { handled: true, message: 'fed' }; };",
    )
    assert "pet-ran" not in gate2_after_new["calls"], gate2_after_new["calls"]
    assert gate2_after_new["messages"] == [], gate2_after_new
    assert gate2_after_new["composer"] == "B draft", gate2_after_new


def test_moa_gates_without_and_with_args_and_empty_pane_error_adoption():
    """Pins /moa gates with and without args plus empty-pane /moa error session adoption."""
    no_args_during_meta = _run_vm(
        "/moa",
        """
        const p = send();
        await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseCommands();
        await p; await tick();
        return {};
        """,
    )
    assert "/api/commands/moa/resolve" not in no_args_during_meta["apiCalls"], no_args_during_meta["apiCalls"]
    assert no_args_during_meta["composer"] == "B draft"

    no_args_during_new = _run_vm(
        "/moa",
        """
        __holdLoadDir(true);
        const createPromise = newSession(false, { awaitWorkspaceLoad: true, worktree: false });
        await tick();
        const sendPromise = send();
        await tick();
        __releaseCommands(); await tick();
        __releaseNew(); await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseLoadDir();
        await createPromise; await sendPromise; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        extra_setup=_GATE_SESSION_NEW,
    )
    assert "/api/commands/moa/resolve" not in no_args_during_new["apiCalls"], no_args_during_new["apiCalls"]
    assert no_args_during_new["sid"] == "sid-B"
    assert no_args_during_new["messages"] == []
    assert no_args_during_new["composer"] == "B draft"

    args_during_meta = _run_vm(
        "/moa compare options",
        """
        const p = send();
        await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseCommands();
        await p; await tick();
        return {};
        """,
    )
    assert "/api/commands/moa/resolve" not in args_during_meta["apiCalls"], args_during_meta["apiCalls"]
    assert "/api/chat/start" not in args_during_meta["apiCalls"], args_during_meta["apiCalls"]

    args_during_resolve = _run_vm(
        "/moa compare options",
        """
        __holdMoaResolve(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseMoaResolve();
        await p; await tick();
        return {};
        """,
    )
    assert "/api/commands/moa/resolve" in args_during_resolve["apiCalls"]
    assert "/api/chat/start" not in args_during_resolve["apiCalls"], args_during_resolve["apiCalls"]
    assert args_during_resolve["messages"] == []
    assert args_during_resolve["composer"] == "B draft"

    args_empty_pending_load = _run_vm(
        "/moa compare options",
        """
        const p = send();
        await tick();
        _loadingSessionId = 'sid-B';
        _loadSessionGeneration++;
        __releaseCommands();
        await p; await tick();
        return {};
        """,
        start_session=None,
    )
    assert "newSession" not in args_empty_pending_load["calls"], args_empty_pending_load["calls"]
    assert "/api/commands/moa/resolve" not in args_empty_pending_load["apiCalls"], args_empty_pending_load["apiCalls"]

    empty_error_switched = _run_vm(
        "/moa compare options",
        """
        __failMoaResolve(true);
        __holdMoaResolve(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseMoaResolve();
        await p; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
    )
    assert "/api/commands/moa/resolve" in empty_error_switched["apiCalls"]
    assert empty_error_switched["sid"] == "sid-B"
    assert empty_error_switched["messages"] == [], empty_error_switched["messages"]
    assert empty_error_switched["composer"] == "B draft", empty_error_switched["composer"]

    empty_error_stay = _run_vm(
        "/moa compare options",
        """
        __failMoaResolve(true);
        const p = send();
        await tick();
        __releaseCommands();
        await p; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
    )
    assert empty_error_stay["sid"] == "sid-created-1"
    assert [m["role"] for m in empty_error_stay["messages"]] == ["user", "assistant"]
    assert "MoA unavailable" in empty_error_stay["messages"][1]["content"]
    assert empty_error_stay["composer"] == ""

    pre_new_args_stay = _run_vm(
        "/moa compare options",
        """
        const createPromise = newSession(false, { awaitWorkspaceLoad: true, worktree: false });
        await tick();
        const sendPromise = send();
        await tick();
        __releaseNew(); await tick();
        __releaseCommands(); await tick();
        await createPromise; await sendPromise; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        extra_setup=_GATE_SESSION_NEW,
    )
    assert pre_new_args_stay["sid"] == "sid-created-1"
    assert "/api/commands/moa/resolve" in pre_new_args_stay["apiCalls"]
    assert "/api/chat/start" in pre_new_args_stay["apiCalls"]

    pre_new_args_switch = _run_vm(
        "/moa compare options",
        """
        const createPromise = newSession(false, { awaitWorkspaceLoad: true, worktree: false });
        await tick();
        const sendPromise = send();
        await tick();
        __releaseNew(); await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseCommands(); await tick();
        await createPromise; await sendPromise; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        extra_setup=_GATE_SESSION_NEW,
    )
    assert pre_new_args_switch["sid"] == "sid-B"
    assert "/api/commands/moa/resolve" not in pre_new_args_switch["apiCalls"]
    assert "/api/chat/start" not in pre_new_args_switch["apiCalls"]
    assert pre_new_args_switch["composer"] == "B draft"


def test_sessions_command_with_preexisting_new_session_adopts_owner_only():
    """/sessions clears composer when staying on the pane's own newly created chat
    and preserves chat B's composer when switching away during renderSessionList."""
    stay = _run_vm(
        "/sessions",
        """
        __holdRenderSessionList(true);
        const createPromise = newSession(false, { awaitWorkspaceLoad: true, worktree: false });
        await tick();
        const sendPromise = send();
        await tick();
        __releaseNew(); await tick();
        __releaseRenderSessionList(); await tick();
        await createPromise; await sendPromise; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        extra_setup=_GATE_SESSION_NEW,
    )
    assert stay["sid"] == "sid-created-1"
    assert stay["composer"] == ""

    switched = _run_vm(
        "/sessions",
        """
        __holdRenderSessionList(true);
        const createPromise = newSession(false, { awaitWorkspaceLoad: true, worktree: false });
        await tick();
        const sendPromise = send();
        await tick();
        __releaseNew(); await tick();
        switchTo('sid-B', '/sessions', []);
        __releaseRenderSessionList(); await tick();
        await createPromise; await sendPromise; await tick();
        return {};
        """,
        start_session=None,
        use_real_new_session=True,
        extra_setup=_GATE_SESSION_NEW,
    )
    assert switched["sid"] == "sid-B"
    assert switched["composer"] == "/sessions"


def test_builtin_composer_clear_and_typing_during_async_command():
    """Built-in echo commands clear only on owner, and async commands preserve
    newer composer edits typed while executing."""
    cleared = _run_vm(
        "/echo-test",
        """
        const p = send();
        await p; await tick();
        return {};
        """,
        extra_setup="""
          COMMANDS.push({ name: 'echo-test', noEcho: false, fn: () => { __calls.push('builtin-ran'); } });
        """,
    )
    assert "builtin-ran" in cleared["calls"]
    assert cleared["composer"] == ""
    assert cleared["renderCounts"]["hideCmdDropdown"] == 1

    not_cleared_on_switch = _run_vm(
        "/echo-test",
        """
        const p = send();
        await p; await tick();
        return {};
        """,
        extra_setup="""
          COMMANDS.push({ name: 'echo-test', noEcho: false, fn: () => { _loadingSessionId = 'sid-B'; } });
        """,
    )
    assert not_cleared_on_switch["composer"] == "/echo-test"
    assert not_cleared_on_switch["renderCounts"]["hideCmdDropdown"] == 0

    typed_during_async = _run_vm(
        "/reload-mcp",
        """
        __holdAgentExec(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        __msgInput.value = 'still typing';
        __releaseAgentExec();
        await p; await tick();
        return {};
        """,
    )
    assert [m["role"] for m in typed_during_async["messages"]] == ["user", "assistant"]
    assert typed_during_async["composer"] == "still typing"
    assert typed_during_async["renderCounts"]["hideCmdDropdown"] == 0


def test_bundle_resolve_posts_created_session_id_after_switch_during_render_list():
    """resolveBundleCommand must send the newly created session_id in its POST
    body (not chat B after switching during renderSessionList), and skip posting
    /api/chat/start into B."""
    bundles = [{"name": "mybundle", "description": "Test bundle"}]
    out = _run_vm(
        "/mybundle arg",
        """
        __holdRenderSessionList(true);
        const p = send();
        await tick();
        __releaseCommands();
        await tick();
        switchTo('sid-B', 'B draft', []);
        __releaseRenderSessionList();
        await p; await tick();
        return { bundleBody: __bundleBody };
        """,
        start_session=None,
        use_real_new_session=True,
        bundle_entries=bundles,
        extra_setup="""
          let __bundleBody = null;
          const __origApi = api;
          api = async (p, o) => {
            if (p === '/api/commands/bundles/resolve') __bundleBody = JSON.parse((o && o.body) || '{}');
            return __origApi(p, o);
          };
        """,
    )
    assert out["result"]["bundleBody"] == {"command": "/mybundle arg", "session_id": "sid-created-1"}, out["result"]
    assert "/api/chat/start" not in out["apiCalls"], out["apiCalls"]
    assert out["sid"] == "sid-B"
    assert out["composer"] == "B draft"
