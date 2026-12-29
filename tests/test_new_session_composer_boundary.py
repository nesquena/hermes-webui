"""Behavioral regression coverage for the New Session composer boundary."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap

import pytest


ROOT = Path(__file__).parents[1]
SESSIONS_JS = ROOT.joinpath("static", "sessions.js").read_text(encoding="utf-8")
UI_JS = ROOT.joinpath("static", "ui.js").read_text(encoding="utf-8")
BOOT_JS = ROOT.joinpath("static", "boot.js").read_text(encoding="utf-8")
MESSAGES_JS = ROOT.joinpath("static", "messages.js").read_text(encoding="utf-8")
PANELS_JS = ROOT.joinpath("static", "panels.js").read_text(encoding="utf-8")
WORKSPACE_JS = ROOT.joinpath("static", "workspace.js").read_text(encoding="utf-8")
COMMANDS_JS = ROOT.joinpath("static", "commands.js").read_text(encoding="utf-8")
I18N_JS = ROOT.joinpath("static", "i18n.js").read_text(encoding="utf-8")


def _run_node_script(script: str, *, timeout: int = 30):
    """Run a generated harness from a temp file instead of ``node -e``.

    Each harness carries the whole module prelude, which no longer fits in a
    single argv entry: Linux rejects it with E2BIG (MAX_ARG_STRLEN) and Windows
    with WinError 206. A ``.cjs`` file has no such limit and runs identically.
    """
    handle = tempfile.NamedTemporaryFile(
        "w", suffix=".cjs", delete=False, encoding="utf-8", newline=chr(10)
    )
    try:
        handle.write(script)
        handle.close()
        return subprocess.run(
            [shutil.which("node"), handle.name],
            cwd=ROOT,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    finally:
        try:
            os.unlink(handle.name)
        except OSError:
            pass


def _function(source: str, name: str, next_marker: str) -> str:
    start = source.find(f"function {name}(")
    end = source.find(next_marker, start)
    assert start != -1 and end != -1, f"{name} function not found"
    return source[start:end].strip()


def _set_new_session_pending_function() -> str:
    return _function(SESSIONS_JS, "_setNewSessionPending", "\n\nasync function newSession(")


def _add_files_function() -> str:
    # addFiles() routes through the collision-safe pending-file helpers, so the
    # harness needs them too (the merged addFiles keeps master's rename logic).
    return "\n".join([
        _function(UI_JS, "_pendingFileUniqueName", "\n// A pending file's identity"),
        _function(UI_JS, "_pendingFileOrigName", "\nfunction addFiles"),
        _function(UI_JS, "addFiles", "\nconst _uploadPendingFilesProgressBySession"),
    ])


# Module-scope state the extracted newSession()/draft helpers touch. Declared
# with `var` here (and normalised to `var` everywhere else in this file) so a
# harness that also declares one of them stays legal, and the merged layer's
# bindings exist even when a test's own prelude predates them.
_NEW_SESSION_STATE = (
    "var _newSessionInFlight=null;\n"
    "var _newSessionRequest=null;\n"
    "var _loadingSessionId=null;\n"
    "var _loadSessionGeneration=0;\n"
)

_DRAFT_STATE = (
    "var _composerDraftLocalFallbackBySid=new Map();\n"
    "var _composerDraftLatestIntentSequenceBySid=new Map();\n"
    "var _composerDraftIntentSequence=0;\n"
    "var _composerDraftRevBySid=new Map();\n"
    "var _composerDraftLastPayloadBySid=new Map();\n"
)


def _new_session_function() -> str:
    start = SESSIONS_JS.find("async function newSession(")
    end = SESSIONS_JS.find("\n\n/**", start)
    assert start != -1 and end != -1, "newSession function not found"
    # The merged newSession() invalidates a superseded load at the pane hand-off
    # (#8356); a harness must declare that module state to run the source.
    return "var _loadingSessionId=null;\nvar _loadSessionGeneration=0;\n" + SESSIONS_JS[start:end]


def _wait_for_new_session_navigation_function() -> str:
    start = SESSIONS_JS.find("let _contextTransitionGeneration=0;")
    end = SESSIONS_JS.find("\nconst _newSessionPendingText", start)
    assert start != -1 and end != -1, "context-transition helper block not found"
    return SESSIONS_JS[start:end]


def _async_function(source: str, name: str, next_marker: str) -> str:
    start = source.find(f"async function {name}(")
    end = source.find(next_marker, start)
    assert start != -1 and end != -1, f"{name} function not found"
    return source[start:end].strip()


def _blank_page_mint_function(name: str) -> str:
    sources = {
        "promptWorkspacePath": (
            PANELS_JS,
            "\n\nasync function switchToWorkspace(",
        ),
        "switchToWorkspace": (
            PANELS_JS,
            "\n\n// ── Profile panel + dropdown",
        ),
        "promptNewFile": (
            UI_JS,
            "\n\nasync function promptNewFolder(",
        ),
        "promptNewFolder": (
            UI_JS,
            "\n\nfunction _syncComposerFiles(",
        ),
    }
    source, marker = sources[name]
    return _async_function(source, name, marker)


def _switch_to_profile_function() -> str:
    return _async_function(
        PANELS_JS,
        "switchToProfile",
        "\n\nfunction openProfileCreate(",
    )


def _load_dir_function() -> str:
    return _async_function(
        WORKSPACE_JS,
        "loadDir",
        "\n\nfunction refreshWorkspacePanel(",
    )


def _load_session_function() -> str:
    start = SESSIONS_JS.find("async function loadSession(")
    end = SESSIONS_JS.find("\n\n// ── Handoff hint logic", start)
    assert start != -1 and end != -1, "loadSession function not found"
    return SESSIONS_JS[start:end]


def _open_sidebar_session_function() -> str:
    start = SESSIONS_JS.find("async function _openSidebarSession(")
    end = SESSIONS_JS.find("\n\nfunction _isReadOnlySession", start)
    assert start != -1 and end != -1, "_openSidebarSession function not found"
    return SESSIONS_JS[start:end]


def _restore_composer_draft_function() -> str:
    return _function(
        SESSIONS_JS, "_restoreComposerDraft", "\n\n// Clear the saved draft"
    )


def _composer_draft_helpers() -> str:
    start = SESSIONS_JS.find("// ── Composer draft persistence")
    end = SESSIONS_JS.find("const SESSION_VIEWED_COUNTS_KEY", start)
    assert start != -1 and end != -1, "composer draft helper block not found"
    return SESSIONS_JS[start:end]


def _composer_authority_helpers() -> str:
    start = UI_JS.index("let _composerOwnershipTransition=null;")
    end = UI_JS.index("const OFFLINE_RECHECK_MS", start)
    return UI_JS[start:end]


def _voice_mode_block() -> str:
    sr = BOOT_JS.rindex("const SpeechRecognition=window.SpeechRecognition")
    start = BOOT_JS.rindex("(function(){", 0, sr)
    end = BOOT_JS.index("\n})();", BOOT_JS.index(
        "window._voiceModeImmediateSend=_voiceModeSend;")) + len("\n})();")
    owner_start = BOOT_JS.index("function _composerProducerOwnerState(")
    owner_end = BOOT_JS.index("\n\n(function(){", owner_start)
    return BOOT_JS[owner_start:owner_end] + "\n" + BOOT_JS[start:end]


def _voice_send_block() -> str:
    """The send function plus the adoption helper it resolves handles through."""
    adopt_start = BOOT_JS.index("function _adoptedVoiceProducerHandle(")
    adopt_end = BOOT_JS.index("\n\n  function _startListening(){", adopt_start)
    start = BOOT_JS.index("function _voiceModeSend(")
    end = BOOT_JS.index("\n\n  function _speakResponse", start)
    return BOOT_JS[adopt_start:adopt_end] + "\n" + BOOT_JS[start:end]


def _review_race_production_helpers() -> str:
    names_and_markers = (
        ("_appendComposerText", "\n\nfunction insertSavedPromptIntoComposer"),
        ("insertSavedPromptIntoComposer", "\n\nfunction _seedSelectedTextRefineDraft"),
        ("_restoreComposerDraftAfterFailedSend", "\n\nasync function send("),
        ("_stashClarifyDraft", "\n\nfunction _resetClarifyCardState("),
    )
    return "\n\n".join(
        _function(MESSAGES_JS, name, marker) for name, marker in names_and_markers
    )


def _run_review_race_harness(schedule: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    script = textwrap.dedent(
        f"""
        const assert = require('assert');
        {_composer_authority_helpers()}
        {_review_race_production_helpers()}
        {_wait_for_new_session_navigation_function()}
        {_new_session_function()}

        let _sessionSourceFilter = 'webui';
        let _activeProject = null;
        const NO_PROJECT_FILTER = '__none__';
        let _messagesTruncated = false;
        let _oldestIdx = 0;
        let _clarifySessionId = 'old-session';
        let _clarifySignature = 'sig';
        let resolveClear;
        const clearPromise = new Promise(resolve => {{ resolveClear = resolve; }});
        const saves = [];
        const sourceFile = {{name:'source.txt',size:1,type:'text/plain'}};
        const restoredFile = {{name:'restored.txt',size:2,type:'text/plain'}};
        const msg = {{
          value:'source draft', focus(){{}}, setSelectionRange(){{}}, dispatchEvent(){{}}
        }};
        const clarifyInput = {{value:'clarify answer'}};
        const elements = {{
          msg,
          clarifyInput,
          clarifySubmit: {{classList:{{contains(){{return false;}}}}}},
          btnNewChat: {{disabled:false,setAttribute(){{}}}},
          btnTitlebarNewChat: {{disabled:false,setAttribute(){{}}}},
          composerStatus: {{textContent:''}},
          modelSelect: {{value:''}},
        }};
        const $ = id => elements[id] || null;
        const S = {{
          session:{{session_id:'old-session',profile:'default',workspace:'/workspace',message_count:1}},
          messages:[{{role:'user',content:'existing'}}], pendingFiles:[sourceFile],
          toolCalls:[],activeProfile:'default',_profileSwitchWorkspace:null,
          _profileDefaultWorkspace:null,_pendingSessionToolsets:null,busy:false,activeStreamId:null,
        }};
        const window = {{_defaultModel:null}};
        const localStorage = {{setItem(){{}},getItem(){{return null;}},removeItem(){{}}}};
        const sessionStorage = {{setItem(){{}}}};
        const document = {{createElement(){{return {{dataset:{{}}}};}},getElementById:id=>elements[id]||null}};
        class Event {{ constructor(type,opts){{this.type=type;this.opts=opts;}} }}

        function _setNewSessionPending(){{}}
        function _newSessionPendingText(){{return 'Starting';}}
        function showToast(){{}}
        function setComposerStatus(){{}}
        function updateQueueBadge(){{}}
        function clearLiveToolCards(){{}}
        function autoResize(){{}}
        function updateSendBtn(){{}}
        function renderTray(){{}}
        function _rememberComposerPendingFiles(){{}}
        function _saveComposerDraftNow(sid,text,files,_contId,opts){{
          const profile=(opts&&opts.ownerProfile)||null;
          saves.push({{sid,text,files:[...(files||[])].map(f=>f.name),profile}});
          return Promise.resolve();
        }}
        function _restoreComposerDraft(draft){{
          msg.value=draft&&typeof draft.text==='string'?draft.text:'';
          S.pendingFiles=[];
        }}
        async function api(path){{
          assert.strictEqual(path,'/api/session/new');
          const schedule={json.dumps(schedule)};
          if(schedule==='failed-send'){{
            msg.value='';
            S.pendingFiles=[];
            _restoreComposerDraftAfterFailedSend('failed restore',[restoredFile],'old-session',clearPromise);
          }}else if(schedule==='failed-send-newer-source'){{
            msg.value='';
            S.pendingFiles=[];
            _restoreComposerDraftAfterFailedSend('failed restore',[restoredFile],'old-session',clearPromise);
            _composerAppendText('newer clarify','old-session','clarify-newer','default','block');
          }}else if(schedule==='clarify'||schedule==='clarify-terminal'||schedule==='clarify-abort'){{
            _stashClarifyDraft(schedule==='clarify-terminal'?'terminal':'expired');
            if(schedule==='clarify-abort')throw new Error('create failed');
          }}else if(schedule==='voice-clarify-abort'){{
            _composerSetText('source draft voice','source draft voice',null,'voice-producer');
            _stashClarifyDraft('expired');
            throw new Error('create failed');
          }}else if(schedule==='voice-then-prompt'){{
            _composerSetText('source draft voice','voice');
            insertSavedPromptIntoComposer('saved prompt');
          }}else if(schedule==='prompt-then-voice'){{
            insertSavedPromptIntoComposer('saved prompt');
            _composerSetText('source draft voice','voice');
          }}else if(schedule==='voice-prompt-voice'){{
            _composerSetText('source draft interim','interim',null,'voice-producer');
            insertSavedPromptIntoComposer('saved prompt');
            _composerSetText('source draft final','final',null,'voice-producer');
          }}else if(schedule==='voice-prompt-voice-abort'){{
            _composerSetText('source draft interim','interim',null,'voice-producer');
            insertSavedPromptIntoComposer('saved prompt');
            _composerSetText('source draft final','final',null,'voice-producer');
            throw new Error('create failed');
          }}
          return {{session:{{session_id:'new-session',profile:'default',workspace:'/workspace',
            messages:[],composer_draft:{{text:'',files:[]}},message_count:0}}}};
        }}
        function _hydrateTodosFromSession(){{}}
        function _rememberNewChatDraftSession(){{}}
        function _setActiveSessionUrl(){{}}
        function startSessionStream(){{}}
        function _setSessionViewedCount(){{}}
        function setStatus(){{}}
        function syncTopbar(){{}}
        function renderMessages(){{}}
        function loadDir(){{return Promise.resolve();}}
        function refreshSessionList(){{return Promise.resolve();}}

        (async()=>{{
          let error=null;
          try{{await newSession();}}catch(err){{error=err.message;}}
          if({json.dumps(schedule)}==='failed-send-after-swap'){{
            _restoreComposerDraftAfterFailedSend('failed restore',[restoredFile],'old-session',clearPromise);
          }}
          if({json.dumps(schedule)}==='failed-send'||{json.dumps(schedule)}==='failed-send-after-swap'||{json.dumps(schedule)}==='failed-send-newer-source'){{
            resolveClear();
            await Promise.resolve();await Promise.resolve();await Promise.resolve();
          }}
          if({json.dumps(schedule)}==='late-clarify-after-swap'){{
            _clarifySessionId='old-session';
            _stashClarifyDraft('expired');
            await Promise.resolve();await Promise.resolve();
          }}
          process.stdout.write(JSON.stringify({{
            error,
            activeSid:S.session&&S.session.session_id,
            text:msg.value,
            files:S.pendingFiles.map(f=>f.name),
            saves,
          }}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def _run_pending_file_ownership_harness() -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    helper_source = _composer_draft_helpers()
    script = textwrap.dedent(
        f"""
        {_composer_authority_helpers()}
        var _loadingSessionId = null;
        let trayRenders = 0;
        const apiCalls = [];
        const oldFile = {{
          name:'private.pdf', size:42, type:'application/pdf', lastModified:1, slice(){{}}
        }};
        const msg = {{value:'old draft'}};
        const S = {{
          activeProfile:'default',
          activeProfileIsDefault:true,
          session:{{session_id:'old-session', composer_draft:{{text:'', files:[]}}}},
          pendingFiles:[oldFile],
        }};
        const $ = id => id === 'msg' ? msg : null;
        const localStorage = {{getItem(){{return null;}}, setItem(){{}}, removeItem(){{}}}};
        function api(path) {{ apiCalls.push(path); return Promise.resolve({{}}); }}
        function _isReadOnlySession(session) {{
          return !!(session && (session.read_only || session.is_read_only));
        }}
        function autoResize() {{}}
        function updateSendBtn() {{}}
        function renderTray() {{ trayRenders += 1; }}
        {helper_source}

        (async () => {{
          await _saveComposerDraftNow('old-session', msg.value, S.pendingFiles);

          S.session = {{session_id:'new-session', composer_draft:{{text:'', files:[]}}}};
          _restoreComposerDraft(S.session.composer_draft);
          const fresh = {{text:msg.value, files:S.pendingFiles.map(file => file.name)}};

          S.session = {{session_id:'old-session', composer_draft:{{
            text:'old draft', files:[{{name:'private.pdf', size:42, type:'application/pdf'}}]
          }}}};
          _restoreComposerDraft(S.session.composer_draft, 'old-session');
          const restored = {{text:msg.value, files:S.pendingFiles.map(file => file.name)}};

          S.activeProfile = 'other-profile';
          S.session = {{session_id:'old-session', composer_draft:{{text:'', files:[]}}}};
          _restoreComposerDraft(S.session.composer_draft, 'old-session');
          const otherProfile = S.pendingFiles.map(file => file.name);

          S.activeProfile = 'visible-profile';
          S.session = {{session_id:'visible-session', profile:'visible-profile'}};
          _rememberComposerPendingFiles('background-session', [oldFile], 'source-profile');
          S.activeProfile = 'source-profile';
          S.session = {{
            session_id:'background-session', profile:'source-profile',
            composer_draft:{{text:'background draft', files:[]}}
          }};
          S.pendingFiles = [];
          _restoreComposerDraft(S.session.composer_draft, 'background-session');
          const backgroundRestored = S.pendingFiles.map(file => file.name);

          S.activeProfile = 'default';
          S.session = {{session_id:'old-session', profile:'default', composer_draft:{{text:'', files:[]}}}};
          _forgetComposerPendingFiles('old-session');
          S.pendingFiles = [];
          _restoreComposerDraft(S.session.composer_draft, 'old-session');
          const afterForget = S.pendingFiles.map(file => file.name);

          S.session = {{
            session_id:'read-only-session', profile:'default', read_only:true,
            composer_draft:{{text:'', files:[]}}
          }};
          _rememberComposerOwnerState('read-only-session','default',{{
            text:'browser-only draft',files:[oldFile],revision:1,
          }},1);
          S.pendingFiles = [];
          _restoreComposerDraft(S.session.composer_draft, 'read-only-session');
          const readOnlyRestored = {{
            text:msg.value,
            files:S.pendingFiles.map(file => file.name),
            exactFile:S.pendingFiles[0] === oldFile,
          }};
          const callsBeforeDebounce = apiCalls.length;
          _saveComposerDraft('read-only-session','edited browser-only draft',[oldFile]);
          await new Promise(resolve => setTimeout(resolve, _DRAFT_SAVE_DELAY_MS + 20));
          const readOnlyDraftPosts = apiCalls.slice(callsBeforeDebounce)
            .filter(path => path === '/api/session/draft').length;

          process.stdout.write(JSON.stringify({{
            fresh, restored, otherProfile, backgroundRestored, afterForget,
            readOnlyRestored,readOnlyDraftPosts,trayRenders
          }}));
        }})().catch(err => {{console.error(err); process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _run_owner_state_eviction_harness() -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    script = textwrap.dedent(
        f"""
        {_composer_authority_helpers()}
        const browserOnlyFile={{
          name:'browser-only.pdf', size:4, type:'application/pdf'
        }};
        _rememberComposerOwnerState('read-only-session','default',{{
          text:'browser-only draft',files:[browserOnlyFile],revision:1,
        }},1);
        for(let index=0;index<400;index+=1){{
          _rememberComposerOwnerState(`session-${{index}}`,'default',{{
            text:'',files:[],revision:0,
          }},0);
        }}
        const kept=_composerRememberedOwnerSnapshot('read-only-session','default');
        const oldestEmpty=_composerRememberedOwnerSnapshot('session-0','default');
        const newest=_composerRememberedOwnerSnapshot('session-399','default');
        process.stdout.write(JSON.stringify({{
          kept:kept?{{
            text:kept.text,files:kept.files.map(file=>file.name),
            exactFile:kept.files[0]===browserOnlyFile,
          }}:null,
          oldestEmpty:!!oldestEmpty,
          newest:!!newest,
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_owner_state_churn_keeps_browser_only_drafts():
    result = _run_owner_state_eviction_harness()

    assert result["kept"] == {
        "text": "browser-only draft",
        "files": ["browser-only.pdf"],
        "exactFile": True,
    }
    # Empty snapshots only mirror server-persisted state, so they still churn.
    assert result["oldestEmpty"] is False
    assert result["newest"] is True


def _run_owner_state_recency_harness() -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    script = textwrap.dedent(
        f"""
        {_composer_authority_helpers()}
        for(let index=0;index<160;index+=1){{
          _rememberComposerOwnerState(`draft-${{index}}`,'default',{{
            text:`draft ${{index}}`,files:[],revision:1,
          }},0);
        }}
        // The New Chat source may be empty, but a dictation that started before
        // the handoff still looks its owner up after the handoff settles.
        _rememberComposerOwnerState('handoff-source','default',{{
          text:'',files:[],revision:0,
        }},1);
        for(let index=0;index<4;index+=1){{
          _rememberComposerOwnerState(`after-${{index}}`,'default',{{
            text:'',files:[],revision:0,
          }},0);
        }}
        const source=_composerRememberedOwnerSnapshot('handoff-source','default');
        const oldDraft=_composerRememberedOwnerSnapshot('draft-0','default');
        process.stdout.write(JSON.stringify({{
          sourceFound:!!source,
          sourceText:source?source.text:null,
          oldDraftStillThere:!!oldDraft,
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_owner_state_churn_keeps_empty_source_for_late_producers():
    result = _run_owner_state_recency_harness()

    assert result["sourceFound"] is True
    assert result["sourceText"] == ""
    # The unsent drafts that pushed the map over the limit still stay put.
    assert result["oldDraftStillThere"] is True


def _run_new_session_harness(
    *,
    fail_create: bool,
    late_text: str | None = None,
    late_file: bool = False,
    has_session: bool = True,
    fail_save_on_call: int | None = None,
    read_only_source: bool = False,
) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    function_source = _new_session_function()
    authority_source = _composer_authority_helpers()
    add_files_source = _add_files_function()
    initial_session = json.dumps(
        {
            "session_id": "old-session",
            "workspace": "/workspace",
            "message_count": 2,
            "read_only": read_only_source,
        }
        if has_session
        else None
    )
    script = textwrap.dedent(
        f"""
        const assert = require('assert');
        {authority_source}
        {add_files_source}
        {_wait_for_new_session_navigation_function()}
        {function_source}

        let _sessionSourceFilter = 'webui';
        let _activeProject = null;
        const NO_PROJECT_FILTER = '__none__';
        let _messagesTruncated = false;
        let _oldestIdx = 0;
        const saves = [];
        let createCalls = 0;
        let trayRenders = 0;
        let sendButtonUpdates = 0;
        let autoResizeCalls = 0;
        const MAX_UPLOAD_BYTES = 1024;
        const pendingFile = {{ name: 'private.pdf', size: 42, type: 'application/pdf' }};
        const lateFile = {{ name: 'late-audio.webm', size: 7, type: 'audio/webm' }};
        const msg = {{ value: 'draft owned by the old session', focus() {{}} }};
        const elements = {{
          msg,
          btnNewChat: {{ disabled: false, setAttribute() {{}} }},
          btnTitlebarNewChat: {{ disabled: false, setAttribute() {{}} }},
          composerStatus: {{ textContent: '' }},
          modelSelect: {{ value: '' }},
        }};
        const $ = id => elements[id] || null;
        const S = {{
          session: {initial_session},
          messages: [{{ role: 'user', content: 'existing conversation' }}],
          pendingFiles: [pendingFile],
          toolCalls: [],
          activeProfile: 'default',
          _profileSwitchWorkspace: null,
          _profileDefaultWorkspace: null,
          _pendingSessionToolsets: null,
          busy: false,
          activeStreamId: null,
        }};
        let visibleTray = S.pendingFiles.map(file => file.name);
        const window = {{ _defaultModel: null }};
        const localStorage = {{ setItem() {{}}, getItem() {{ return null; }}, removeItem() {{}} }};
        const document = {{ createElement() {{ return {{ dataset: {{}} }}; }} }};

        function _setNewSessionPending() {{}}
        function _newSessionPendingText() {{ return 'Starting'; }}
        function showToast() {{}}
        function setComposerStatus() {{}}
        function updateQueueBadge() {{}}
        function clearLiveToolCards() {{}}
        function _isReadOnlySession(session) {{
          return !!(session && (session.read_only || session.is_read_only));
        }}
        function _saveComposerDraftNow(sid, text, files, _profile, opts) {{
          saves.push({{ sid, text, files }});
          if(saves.length === {json.dumps(fail_save_on_call)}) {{
            const failed=Promise.reject(new Error('draft save failed'));
            return opts&&opts.rejectOnError?failed:failed.catch(()=>{{}});
          }}
          return Promise.resolve();
        }}
        function _restoreComposerDraft(draft) {{
          const text = draft && typeof draft.text === 'string' ? draft.text : '';
          msg.value = text;
          S.pendingFiles = [];
        }}
        async function api(path) {{
          assert.strictEqual(path, '/api/session/new');
          createCalls += 1;
          const lateText = {json.dumps(late_text)};
          if(lateText !== null) {{
            const destinationText = lateText.replace('draft owned by the old session', '');
            _composerSetText(lateText, destinationText);
          }}
          if({str(late_file).lower()}) addFiles([lateFile]);
          if ({str(fail_create).lower()}) throw new Error('create failed');
          return {{ session: {{
            session_id: 'new-session', profile:'default', workspace: '/workspace', messages: [],
            composer_draft: {{ text: '', files: [] }}, message_count: 0,
          }} }};
        }}
        function _hydrateTodosFromSession() {{}}
        function _rememberNewChatDraftSession() {{}}
        function _setActiveSessionUrl() {{}}
        function startSessionStream() {{}}
        function _setSessionViewedCount() {{}}
        function autoResize() {{ autoResizeCalls += 1; }}
        function renderTray() {{
          trayRenders += 1;
          visibleTray = S.pendingFiles.map(file => file.name);
        }}
        function updateSendBtn() {{ sendButtonUpdates += 1; }}
        function setStatus() {{}}
        function syncTopbar() {{}}
        function renderMessages() {{}}
        function loadDir() {{ return Promise.resolve(); }}
        function refreshSessionList() {{ return Promise.resolve(); }}

        (async () => {{
          let error = null;
          try {{ await newSession(); }} catch (err) {{ error = err.message; }}
          process.stdout.write(JSON.stringify({{
            error,
            value: msg.value,
            activeSid: S.session && S.session.session_id,
            pendingFileNames: S.pendingFiles.map(file => file.name),
            lateFileIdentity: S.pendingFiles.includes(lateFile),
            sourceFileIdentity: S.pendingFiles.includes(pendingFile),
            visibleTray,
            trayRenders,
            sendButtonUpdates,
            autoResizeCalls,
            createCalls,
            saves,
            rememberedSource: _composerRememberedOwnerSnapshot('old-session','default'),
          }}));
        }})().catch(err => {{ console.error(err); process.exit(1); }});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _run_blank_page_settlement_harness(entry: str, *, reject_pending: bool) -> dict:
    """Settle the held New Chat, then let the real blank-page caller continue."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    calls = {
        "promptWorkspacePath": "promptWorkspacePath()",
        "switchToWorkspace": "switchToWorkspace('/workspace-b', 'Workspace B')",
        "promptNewFile": "promptNewFile('.')",
        "promptNewFolder": "promptNewFolder('.')",
    }
    script = textwrap.dedent(
        f"""
        {_wait_for_new_session_navigation_function()}
        {_blank_page_mint_function(entry)}

        function deferred(){{
          let resolve,reject;
          const promise=new Promise((res,rej)=>{{resolve=res;reject=rej;}});
          return {{promise,resolve,reject}};
        }}
        const pending=deferred();
        const heldIntent=_claimContextTransition('held-new-session');
        _newSessionInFlight=(async()=>{{
          await heldIntent.previous;
          try{{return await pending.promise;}}
          finally{{_newSessionInFlight=null;heldIntent.release();}}
        }})();
        _newSessionInFlight.catch(()=>{{}});
        let newSessionCalls=0;
        const apiCalls=[];
        const S={{
          session:null,messages:[],pendingFiles:[],activeProfile:'default',
          _profileDefaultWorkspace:'/workspace-a',_profileSwitchWorkspace:null,
          _pendingSessionToolsets:['tools'],currentDir:'.',busy:false,_dirCache:{{}},
        }};
        const window={{_newChatOnWorkspaceSwitch:false}};
        function t(key){{return key;}}
        function showToast(){{}}
        function setStatus(){{}}
        function syncTopbar(){{}}
        function renderMessages(){{}}
        function renderSessionList(){{return Promise.resolve();}}
        function showPromptDialog(){{return Promise.resolve(null);}}
        function _workspacePathIsReadOnly(){{return false;}}
        function _workspaceCreateTargetLabel(value){{return value;}}
        function _workspaceJoinTargetPath(dir,name){{return `${{dir}}/${{name}}`;}}
        function closeWsDropdown(){{}}
        function bumpWorkspaceTreeGen(){{}}
        function loadDir(){{return Promise.resolve();}}
        function getWorkspaceFriendlyName(path){{return path;}}
        let _currentPanel='chat';
        async function newSession(){{
          newSessionCalls+=1;
          S.session={{
            session_id:'recovery-session',profile:S.activeProfile,
            workspace:S._profileSwitchWorkspace||S._profileDefaultWorkspace,
            messages:[],composer_draft:{{text:'',files:[]}},message_count:0,
          }};
          S.messages=[];
          S._profileSwitchWorkspace=null;
          return S.session;
        }}
        function api(path,options){{
          apiCalls.push(path);
          if(path==='/api/session/update')return Promise.resolve({{}});
          throw new Error(`unexpected API call: ${{path}}`);
        }}

        (async()=>{{
          const action=Promise.resolve({calls[entry]});
          for(let i=0;i<20;i++)await Promise.resolve();
          const before=[...apiCalls];
          if({str(reject_pending).lower()})pending.reject(new Error('create failed'));
          else{{
            S.session={{
              session_id:'settled-session',profile:'default',workspace:'/workspace-a',
              messages:[],composer_draft:{{text:'',files:[]}},message_count:0,
            }};
            pending.resolve();
          }}
          await action;
          process.stdout.write(JSON.stringify({{
            before,apiCalls,newSessionCalls,
            activeSid:S.session&&S.session.session_id,
            activeProfile:S.session&&S.session.profile,
            workspace:S.session&&S.session.workspace,
            newSessionInFlight:_newSessionInFlight!==null,
            blankMintInFlight:_blankPageSessionInFlight!==null,
          }}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_read_only_source_new_chat_keeps_browser_draft_without_server_post():
    result = _run_new_session_harness(
        fail_create=False,
        read_only_source=True,
    )

    assert result["error"] is None
    assert result["createCalls"] == 1
    assert result["activeSid"] == "new-session"
    assert result["saves"] == []
    assert result["rememberedSource"]["text"] == "draft owned by the old session"
    assert [file["name"] for file in result["rememberedSource"]["files"]] == [
        "private.pdf"
    ]


@pytest.mark.parametrize(
    "entry",
    ["promptWorkspacePath", "switchToWorkspace", "promptNewFile", "promptNewFolder"],
)
@pytest.mark.parametrize("reject_pending", [False, True])
def test_blank_page_callers_resume_safely_after_new_session_settlement(
    entry, reject_pending
):
    result = _run_blank_page_settlement_harness(
        entry, reject_pending=reject_pending
    )
    assert result["before"] == []
    assert "/api/session/new" not in result["apiCalls"]
    assert result["newSessionCalls"] == (1 if reject_pending else 0)
    assert result["activeSid"] == (
        "recovery-session" if reject_pending else "settled-session"
    )
    assert result["activeProfile"] == "default"
    assert result["newSessionInFlight"] is False
    assert result["blankMintInFlight"] is False


def _run_existing_session_workspace_interleave_harness(*, reject_create: bool) -> dict:
    """Compose real New Chat and workspace switching around held API responses."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    script = textwrap.dedent(
        f"""
        const assert = require('assert');
        {_composer_authority_helpers()}
        {_wait_for_new_session_navigation_function()}
        {_new_session_function()}
        {_blank_page_mint_function("switchToWorkspace")}

        function deferred(){{
          let resolve,reject;
          const promise=new Promise((res,rej)=>{{resolve=res;reject=rej;}});
          return {{promise,resolve,reject}};
        }}
        async function spinUntil(predicate){{
          for(let i=0;i<200;i++){{
            if(predicate())return;
            await Promise.resolve();
          }}
          throw new Error('timed out waiting for controlled schedule');
        }}

        let _sessionSourceFilter='webui';
        let _activeProject=null;
        const NO_PROJECT_FILTER='__none__';
        let _messagesTruncated=false;
        let _oldestIdx=0;
        const create=deferred();
        const update=deferred();
        const apiCalls=[];
        const updateBodies=[];
        const backend={{'source-session':'/workspace-a'}};
        const msg={{value:'source draft',focus(){{}}}};
        const elements={{
          msg,
          btnNewChat:{{disabled:false,setAttribute(){{}}}},
          btnTitlebarNewChat:{{disabled:false,setAttribute(){{}}}},
          composerStatus:{{textContent:''}},
          modelSelect:{{value:''}},
        }};
        const $=id=>elements[id]||null;
        const S={{
          session:{{
            session_id:'source-session',profile:'default',workspace:'/workspace-a',
            message_count:1,composer_draft:{{text:'source draft',files:[]}},
          }},
          messages:[{{role:'user',content:'A'}}],pendingFiles:[],toolCalls:[],
          activeProfile:'default',_profileSwitchWorkspace:null,
          _profileDefaultWorkspace:'/workspace-a',_pendingSessionToolsets:null,
          busy:false,activeStreamId:null,_dirCache:{{}},currentDir:'.',
        }};
        const window={{_defaultModel:null,_newChatOnWorkspaceSwitch:false}};
        const localStorage={{setItem(){{}},getItem(){{return null;}},removeItem(){{}}}};
        const document={{createElement(){{return {{dataset:{{}}}};}}}};

        function api(path,options){{
          apiCalls.push(path);
          if(path==='/api/session/new')return create.promise;
          if(path==='/api/session/update'){{
            const body=JSON.parse(options.body);
            updateBodies.push(body);
            return update.promise.then(()=>{{backend[body.session_id]=body.workspace;return {{}};}});
          }}
          throw new Error(`unexpected API call: ${{path}}`);
        }}
        function _setNewSessionPending(){{}}
        function _newSessionPendingText(){{return 'Starting';}}
        function showToast(){{}}
        function setComposerStatus(){{}}
        function updateQueueBadge(){{}}
        function clearLiveToolCards(){{}}
        function _saveComposerDraftNow(){{return Promise.resolve();}}
        function _restoreComposerDraft(draft){{msg.value=(draft&&draft.text)||'';S.pendingFiles=[];}}
        function _hydrateTodosFromSession(){{}}
        function _rememberNewChatDraftSession(){{}}
        function _setActiveSessionUrl(){{}}
        function startSessionStream(){{}}
        function _setSessionViewedCount(){{}}
        function autoResize(){{}}
        function renderTray(){{}}
        function updateSendBtn(){{}}
        function setStatus(){{}}
        function syncTopbar(){{}}
        function renderMessages(){{}}
        function loadDir(){{return Promise.resolve();}}
        function refreshSessionList(){{return Promise.resolve();}}
        function closeWsDropdown(){{}}
        function bumpWorkspaceTreeGen(){{}}
        function t(key){{return key;}}
        function getWorkspaceFriendlyName(path){{return path;}}
        let _currentPanel='chat';

        (async()=>{{
          const creating=newSession(false);
          await spinUntil(()=>apiCalls.includes('/api/session/new'));
          const switching=switchToWorkspace('/workspace-b','Workspace B');
          for(let i=0;i<20;i++)await Promise.resolve();
          const updateStartedBeforeCreateSettled=updateBodies.length>0;

          let creationError=null;
          if({str(reject_create).lower()}){{
            create.reject(new Error('create failed'));
            try{{await creating;}}catch(error){{creationError=error.message;}}
          }}else{{
            backend['new-session']='/workspace-a';
            create.resolve({{session:{{
              session_id:'new-session',profile:'default',workspace:'/workspace-a',
              messages:[],composer_draft:{{text:'',files:[]}},message_count:0,
            }}}});
            await creating;
          }}
          await spinUntil(()=>updateBodies.length===1);
          update.resolve();
          await switching;

          process.stdout.write(JSON.stringify({{
            updateStartedBeforeCreateSettled,
            updateBodies,
            creationError,
            activeSid:S.session&&S.session.session_id,
            clientWorkspace:S.session&&S.session.workspace,
            backend,
            newSessionInFlight:_newSessionInFlight!==null,
          }}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


@pytest.mark.parametrize("reject_create", [False, True])
def test_existing_session_workspace_waits_for_new_chat_owner_before_update(
    reject_create,
):
    result = _run_existing_session_workspace_interleave_harness(
        reject_create=reject_create
    )

    assert result["updateStartedBeforeCreateSettled"] is False
    expected_sid = "source-session" if reject_create else "new-session"
    assert [body["session_id"] for body in result["updateBodies"]] == [expected_sid]
    assert result["creationError"] == ("create failed" if reject_create else None)
    assert result["activeSid"] == expected_sid
    assert result["clientWorkspace"] == "/workspace-b"
    assert result["backend"][expected_sid] == "/workspace-b"
    other_sid = "new-session" if reject_create else "source-session"
    assert result["backend"].get(other_sid) in (None, "/workspace-a")
    assert result["newSessionInFlight"] is False


def _run_workspace_opt_in_new_chat_harness() -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    script = textwrap.dedent(
        f"""
        {_wait_for_new_session_navigation_function()}
        {_new_session_function()}
        {_blank_page_mint_function("switchToWorkspace")}
        let _activeProject=null;const NO_PROJECT_FILTER='__none__';let _sessionSourceFilter='webui';let _messagesTruncated=false;let _oldestIdx=0;
        const apiCalls=[];let newBody=null;
        const S={{session:{{session_id:'source-session',profile:'default',workspace:'/workspace-a',message_count:1}},messages:[{{role:'user',content:'A'}}],pendingFiles:[],toolCalls:[],activeProfile:'default',_profileDefaultWorkspace:'/workspace-a',_profileSwitchWorkspace:null,_pendingSessionToolsets:null,busy:false,activeStreamId:null,currentDir:'.',_dirCache:{{}}}};
        const window={{_defaultModel:null,_newChatOnWorkspaceSwitch:true}};
        const elements={{msg:{{value:'',focus(){{}}}},btnNewChat:{{disabled:false,setAttribute(){{}}}},btnTitlebarNewChat:{{disabled:false,setAttribute(){{}}}},composerStatus:{{textContent:''}},modelSelect:{{value:''}}}};const $=id=>elements[id]||null;
        const localStorage={{setItem(){{}},getItem(){{return null;}},removeItem(){{}}}};const document={{createElement(){{return {{dataset:{{}}}};}}}};
        function api(path,options){{
          apiCalls.push(path);
          if(path!=='/api/session/new')throw new Error(`unexpected ${{path}}`);
          newBody=JSON.parse(options.body);
          return Promise.resolve({{session:{{session_id:'new-session',profile:'default',workspace:newBody.workspace,messages:[],composer_draft:{{text:'',files:[]}},message_count:0}}}});
        }}
        function _setNewSessionPending(){{}} function _newSessionPendingText(){{return 'Starting';}}
        function showToast(){{}} function setComposerStatus(){{}} function updateQueueBadge(){{}}
        function clearLiveToolCards(){{}} function _saveComposerDraftNow(){{return Promise.resolve();}}
        function _restoreComposerDraft(){{S.pendingFiles=[];}} function _hydrateTodosFromSession(){{}}
        function _rememberNewChatDraftSession(){{}} function _setActiveSessionUrl(){{}}
        function startSessionStream(){{}} function _setSessionViewedCount(){{}} function autoResize(){{}}
        function renderTray(){{}} function updateSendBtn(){{}} function setStatus(){{}}
        function syncTopbar(){{}} function renderMessages(){{}} function loadDir(){{return Promise.resolve();}}
        function refreshSessionList(){{return Promise.resolve();}} function closeWsDropdown(){{}}
        function bumpWorkspaceTreeGen(){{}} function t(k){{return k;}} function getWorkspaceFriendlyName(p){{return p;}}
        let _currentPanel='chat';
        (async()=>{{
          await switchToWorkspace('/workspace-b','B');
          await _waitForContextTransitionSettlement();
          process.stdout.write(JSON.stringify({{apiCalls,newBody,activeSid:S.session.session_id,workspace:S.session.workspace,newSessionInFlight:_newSessionInFlight!==null}}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc=_run_node_script(script, timeout=30)
    assert proc.returncode==0,proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_opt_in_workspace_switch_joins_canonical_new_session_transaction():
    result = _run_workspace_opt_in_new_chat_harness()
    assert result["apiCalls"] == ["/api/session/new"]
    assert result["newBody"]["workspace"] == "/workspace-b"
    assert result["newBody"]["prev_session_id"] == "source-session"
    assert result["activeSid"] == "new-session"
    assert result["workspace"] == "/workspace-b"
    assert result["newSessionInFlight"] is False


def _run_queued_workspace_supersession_harness() -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    script = textwrap.dedent(
        f"""
        {_wait_for_new_session_navigation_function()}
        {_blank_page_mint_function("switchToWorkspace")}
        function deferred(){{let resolve;const promise=new Promise(r=>{{resolve=r;}});return {{promise,resolve}};}}
        const pending=deferred();
        const heldIntent=_claimContextTransition('held-new-session');
        _newSessionInFlight=(async()=>{{
          await heldIntent.previous;
          try{{return await pending.promise;}}
          finally{{_newSessionInFlight=null;heldIntent.release();}}
        }})();
        const S={{session:{{session_id:'source',workspace:'/workspace-a'}},messages:[{{role:'user'}}],busy:false,_profileSwitchWorkspace:null}};
        const window={{_newChatOnWorkspaceSwitch:true}};
        const $=()=>null;
        let newSessionCalls=0;
        async function newSession(){{newSessionCalls+=1;S.session={{session_id:'workspace-b',workspace:S._profileSwitchWorkspace}};}}
        function closeWsDropdown(){{}} function showToast(){{}} function setStatus(){{}}
        function t(k){{return k;}} function getWorkspaceFriendlyName(p){{return p;}}
        (async()=>{{
          const switching=switchToWorkspace('/workspace-b','B');
          const workspaceClaim=_paneNavigationGeneration;
          const sidebarClaim=_claimPaneNavigation();
          S.session={{session_id:'sidebar-c',workspace:'/workspace-c'}};S.messages=[{{role:'user'}}];
          pending.resolve({{superseded:true}});
          await switching;
          process.stdout.write(JSON.stringify({{workspaceClaim,sidebarClaim,newSessionCalls,activeSid:S.session.session_id,workspace:S.session.workspace}}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_queued_workspace_switch_cannot_replace_newer_sidebar_navigation():
    result = _run_queued_workspace_supersession_harness()
    assert result["sidebarClaim"] > result["workspaceClaim"]
    assert result["newSessionCalls"] == 0
    assert result["activeSid"] == "sidebar-c"
    assert result["workspace"] == "/workspace-c"


def _run_queued_workspace_path_supersession_harness(*, supersede: bool) -> dict:
    """A blank-page workspace-path action queued behind a held switch must not
    mint a session after the user has picked a sidebar conversation."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    script = textwrap.dedent(
        f"""
        {_wait_for_new_session_navigation_function()}
        {_blank_page_mint_function("promptWorkspacePath")}
        function deferred(){{let resolve;const promise=new Promise(r=>{{resolve=r;}});return {{promise,resolve}};}}
        async function spinUntil(predicate){{for(let i=0;i<200;i++){{if(predicate())return;await Promise.resolve();}}throw new Error('timeout');}}
        const held=_claimContextTransition('held-profile-switch');
        const S={{session:null,messages:[],activeProfile:'default',_profileDefaultWorkspace:'/workspace-a',busy:false}};
        const window={{}};
        let newSessionCalls=0;let promptCalls=0;
        async function newSession(){{newSessionCalls+=1;S.session={{session_id:'unwanted',workspace:'/workspace-a'}};}}
        function showPromptDialog(){{promptCalls+=1;return Promise.resolve(null);}}
        function showToast(){{}} function setStatus(){{}} function t(k){{return k;}}
        (async()=>{{
          const action=promptWorkspacePath();
          for(let i=0;i<5;i++)await Promise.resolve();
          let sidebarClaim=null;
          if({str(supersede).lower()}){{
            // The user picks a sidebar conversation while the held switch is
            // still running. Its load is still in flight (S.session has not
            // moved yet), so only the newer pane claim can protect it from a
            // queued mint that would install a fresh chat over it.
            sidebarClaim=_claimPaneNavigation();
          }}
          held.release();
          await action;
          process.stdout.write(JSON.stringify({{
            pinnedWorkspaceClaim:_paneNavigationGeneration,
            sidebarClaim,newSessionCalls,promptCalls,
            activeSid:S.session&&S.session.session_id,
          }}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_queued_workspace_path_cannot_replace_newer_sidebar_navigation():
    result = _run_queued_workspace_path_supersession_harness(supersede=True)
    assert result["sidebarClaim"] > 0
    assert result["newSessionCalls"] == 0, (
        "a queued blank-page workspace action must not mint a session once a "
        "newer sidebar navigation owns the pane"
    )
    assert result["activeSid"] is None
    assert result["promptCalls"] == 0


def test_workspace_path_still_mints_when_nothing_superseded():
    result = _run_queued_workspace_path_supersession_harness(supersede=False)
    assert result["newSessionCalls"] == 1, (
        "the click-time pane claim must not block the blank-page mint when no "
        "newer navigation happened"
    )
    assert result["activeSid"] == "unwanted"



def _run_double_workspace_context_harness() -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    script = textwrap.dedent(
        f"""
        {_wait_for_new_session_navigation_function()}
        {_blank_page_mint_function("switchToWorkspace")}
        function deferred(){{let resolve;const promise=new Promise(r=>{{resolve=r;}});return {{promise,resolve}};}}
        async function spinUntil(predicate){{for(let i=0;i<200;i++){{if(predicate())return;await Promise.resolve();}}throw new Error('timeout');}}
        const updates=[];const backend={{'source-session':'/workspace-a'}};
        const S={{session:{{session_id:'source-session',profile:'default',workspace:'/workspace-a'}},messages:[],busy:false,currentDir:'.',_dirCache:{{}},_profileSwitchWorkspace:null}};
        const window={{_newChatOnWorkspaceSwitch:false}};
        const elements={{composerWsDropdown:null}};const $=id=>elements[id]||null;
        function api(path,options){{
          if(path!=='/api/session/update')throw new Error(`unexpected ${{path}}`);
          const body=JSON.parse(options.body);const d=deferred();updates.push({{body,d}});
          return d.promise.then(()=>{{backend[body.session_id]=body.workspace;return {{}};}});
        }}
        function closeWsDropdown(){{}} function bumpWorkspaceTreeGen(){{}} function loadDir(){{return Promise.resolve();}}
        function syncTopbar(){{}} function showToast(){{}} function setStatus(){{}} function t(k){{return k;}}
        function getWorkspaceFriendlyName(p){{return p;}} function renderMessages(){{}}
        (async()=>{{
          const first=switchToWorkspace('/workspace-b','B');
          await spinUntil(()=>updates.length===1);
          const second=switchToWorkspace('/workspace-c','C');
          for(let i=0;i<20;i++)await Promise.resolve();
          const beforeFirstSettle=updates.map(x=>x.body.workspace);
          updates[0].d.resolve();
          await spinUntil(()=>updates.length===2);
          const betweenSettles=updates.map(x=>x.body.workspace);
          updates[1].d.resolve();
          await Promise.all([first,second]);
          process.stdout.write(JSON.stringify({{beforeFirstSettle,betweenSettles,finalWorkspace:S.session.workspace,backend,updates:updates.map(x=>x.body)}}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc=_run_node_script(script, timeout=30)
    assert proc.returncode==0,proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_two_workspace_intents_are_serialized_and_latest_wins():
    result = _run_double_workspace_context_harness()
    assert result["beforeFirstSettle"] == ["/workspace-b"]
    assert result["betweenSettles"] == ["/workspace-b", "/workspace-c"]
    assert result["finalWorkspace"] == "/workspace-c"
    assert [item["workspace"] for item in result["updates"]] == [
        "/workspace-b", "/workspace-c"
    ]
    assert result["backend"]["source-session"] == "/workspace-c"


def _run_profile_double_context_harness(*, reject_second: bool = False) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    script = textwrap.dedent(
        f"""
        {_wait_for_new_session_navigation_function()}
        {_switch_to_profile_function()}
        function deferred(){{let resolve,reject;const promise=new Promise((r,j)=>{{resolve=r;reject=j;}});return {{promise,resolve,reject}};}}
        async function spinUntil(predicate){{for(let i=0;i<200;i++){{if(predicate())return;await Promise.resolve();}}throw new Error('timeout');}}
        const switches=[];const S={{session:{{session_id:'source-session',profile:'default',workspace:'/workspace-a'}},messages:[],activeProfile:'default',activeProfileIsDefault:true,_pendingSessionToolsets:null}};
        let _profileSwitchGeneration=0;let _profileSwitchOpeningExistingSession=false;let _workspacePanelMode='closed';
        let _renamingSid=null;let _skillsData=null;let _workspaceList=null;let _sessionListSkeletonActive=false;
        const window={{}};const localStorage={{removeItem(){{}}}};
        const elements={{profileChip:{{classList:{{add(){{}},remove(){{}}}},disabled:false}},profileChipLabel:{{textContent:'default'}},titlebarProfileBtn:{{classList:{{add(){{}},remove(){{}}}},disabled:false}},titlebarProfileLabel:{{textContent:'default'}}}};
        const $=id=>elements[id]||null;
        function api(path,options){{
          if(path!=='/api/profile/switch')throw new Error(`unexpected ${{path}}`);
          const name=JSON.parse(options.body).name;const d=deferred();switches.push({{name,d}});
          if(name==='default')d.resolve({{active:'default',is_default:true,default_model:null,default_workspace:null}});
          return d.promise;
        }}
        function closeSessionActionMenu(){{}} function _invalidateSessionListRenders(){{}}
        function _setProfileSwitchListEmbargo(){{}} function showSessionListSkeleton(){{}}
        function bumpWorkspaceTreeGen(){{}} function t(k){{return k;}} function startGatewaySSE(){{}}
        function applyBotName(){{}} function _clearPersistedModelState(){{}}
        function refreshProfileTransitionReasoningChip(){{}} function animateNextSessionListRefresh(){{}}
        function renderSessionList(){{return Promise.resolve();}} function _openProfileSwitchSessionBrowser(){{}}
        function syncTopbar(){{}} function clearWorkspaceTreeSkeleton(){{}}
        function showToast(){{}} function _profileSwitchPanelLoad(){{return Promise.resolve();}}
        function _refreshProfileSwitchBackground(){{}} function renderSessionListFromCache(){{}}
        function _newSessionResultWasSuperseded(){{return false;}}
        async function newSession(){{
          S.session={{session_id:'replacement',profile:S.activeProfile,workspace:null}};
          S.messages=[];
          return {{status:'committed',session:S.session}};
        }}
        (async()=>{{
          const first=switchToProfile('beta');
          await spinUntil(()=>switches.length===1);
          const second=switchToProfile('gamma');
          for(let i=0;i<20;i++)await Promise.resolve();
          const beforeFirstSettle=switches.map(x=>x.name);
          switches[0].d.resolve({{active:'beta',is_default:false,default_model:null,default_workspace:null}});
          await spinUntil(()=>switches.length===3);
          const betweenSettles=switches.map(x=>x.name);
          if({str(reject_second).lower()})switches[2].d.reject(new Error('gamma failed'));
          else switches[2].d.resolve({{active:'gamma',is_default:false,default_model:null,default_workspace:null}});
          await Promise.all([first,second]);
          process.stdout.write(JSON.stringify({{beforeFirstSettle,betweenSettles,finalProfile:S.activeProfile,sessionProfile:S.session.profile,switches:switches.map(x=>x.name)}}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc=_run_node_script(script, timeout=30)
    assert proc.returncode==0,proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_two_profile_intents_are_serialized_and_latest_wins():
    result = _run_profile_double_context_harness()
    assert result["beforeFirstSettle"] == ["beta"]
    assert result["betweenSettles"] == ["beta", "default", "gamma"]
    assert result["finalProfile"] == "gamma"
    assert result["switches"] == ["beta", "default", "gamma"]


def test_failed_newer_profile_intent_restores_original_profile():
    result = _run_profile_double_context_harness(reject_second=True)
    assert result["beforeFirstSettle"] == ["beta"]
    assert result["betweenSettles"] == ["beta", "default", "gamma"]
    assert result["finalProfile"] == "default"
    assert result["sessionProfile"] == "default"
    assert result["switches"] == ["beta", "default", "gamma"]


def _run_sidebar_then_direct_profile_claim_harness() -> dict:
    """A sidebar open holds a pane claim across an await. A direct profile
    choice made meanwhile must mint a NEW claim and retire the sidebar's, so
    the older click cannot reopen its conversation afterwards."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    script = textwrap.dedent(
        f"""
        {_wait_for_new_session_navigation_function()}
        {_switch_to_profile_function()}
        function deferred(){{let resolve,reject;const promise=new Promise((r,j)=>{{resolve=r;reject=j;}});return {{promise,resolve,reject}};}}
        async function spinUntil(predicate){{for(let i=0;i<200;i++){{if(predicate())return;await Promise.resolve();}}throw new Error('timeout');}}
        const switches=[];const S={{session:{{session_id:'source-session',profile:'default',workspace:'/workspace-a'}},messages:[],activeProfile:'default',activeProfileIsDefault:true,_pendingSessionToolsets:null}};
        let _profileSwitchOpeningExistingSession=false;
        let _profileSwitchGeneration=0;let _workspacePanelMode='closed';
        let _renamingSid=null;let _skillsData=null;let _workspaceList=null;let _sessionListSkeletonActive=false;
        const window={{}};const localStorage={{removeItem(){{}}}};
        const elements={{profileChip:{{classList:{{add(){{}},remove(){{}}}},disabled:false}},profileChipLabel:{{textContent:'default'}},titlebarProfileBtn:{{classList:{{add(){{}},remove(){{}}}},disabled:false}},titlebarProfileLabel:{{textContent:'default'}}}};
        const $=id=>elements[id]||null;
        function api(path,options){{
          if(path!=='/api/profile/switch')throw new Error(`unexpected ${{path}}`);
          const name=JSON.parse(options.body).name;const d=deferred();switches.push({{name,d}});
          return d.promise;
        }}
        function closeSessionActionMenu(){{}} function _invalidateSessionListRenders(){{}}
        function _setProfileSwitchListEmbargo(){{}} function showSessionListSkeleton(){{}}
        function bumpWorkspaceTreeGen(){{}} function t(k){{return k;}} function startGatewaySSE(){{}}
        function applyBotName(){{}} function _clearPersistedModelState(){{}}
        function refreshProfileTransitionReasoningChip(){{}} function animateNextSessionListRefresh(){{}}
        function renderSessionList(){{return Promise.resolve();}} function _openProfileSwitchSessionBrowser(){{}}
        function syncTopbar(){{}} function clearWorkspaceTreeSkeleton(){{}}
        function showToast(){{}} function _profileSwitchPanelLoad(){{return Promise.resolve();}}
        function _refreshProfileSwitchBackground(){{}} function renderSessionListFromCache(){{}}
        function _newSessionResultWasSuperseded(){{return false;}}
        async function newSession(){{
          S.session={{session_id:'replacement',profile:S.activeProfile,workspace:null}};
          S.messages=[];
          return {{status:'committed',session:S.session}};
        }}
        (async()=>{{
          const sidebarGeneration=_claimPaneNavigation();
          // The legacy flow held a module flag across the await; keep it true
          // here so a regression to that shared flag fails this test.
          _profileSwitchOpeningExistingSession=true;
          const sidebar=switchToProfile('beta',undefined,sidebarGeneration,{{openingExistingSession:true}});
          await spinUntil(()=>switches.length===1);
          const direct=switchToProfile('gamma');
          _profileSwitchOpeningExistingSession=false;
          const sidebarClaimRetired=!_paneNavigationClaimIsCurrent(sidebarGeneration);
          switches[0].d.resolve({{active:'beta',is_default:false,default_model:null,default_workspace:null}});
          await spinUntil(()=>switches.length===2);
          if(switches[1].name==='default')switches[1].d.resolve({{active:'default',is_default:true,default_model:null,default_workspace:null}});
          else switches[1].d.resolve({{active:'gamma',is_default:false,default_model:null,default_workspace:null}});
          await spinUntil(()=>switches.length===3);
          switches[2].d.resolve({{active:'gamma',is_default:false,default_model:null,default_workspace:null}});
          await Promise.all([sidebar,direct]);
          process.stdout.write(JSON.stringify({{sidebarClaimRetired,finalProfile:S.activeProfile,switches:switches.map(x=>x.name)}}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_direct_profile_choice_retires_a_sidebar_open_claim():
    result = _run_sidebar_then_direct_profile_claim_harness()
    assert result["sidebarClaimRetired"] is True, (
        "the direct choice borrowed the sidebar's claim; the older sidebar "
        "click could still reopen its conversation after the switch"
    )
    assert result["finalProfile"] == "gamma"
    assert result["switches"] == ["beta", "default", "gamma"], (
        "the abandoned sidebar switch rolls back to the previous profile "
        "before the direct choice applies"
    )


def _run_stale_context_repaint_harness(
    entry: str, *, navigate_directory: bool = False, advance_tree_generation: bool = False
) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    calls = {
        "promptWorkspacePath": "promptWorkspacePath()",
        "promptNewFile": "promptNewFile('.')",
        "promptNewFolder": "promptNewFolder('.')",
    }
    prompt_value = "/workspace-added" if entry == "promptWorkspacePath" else "created-item"
    response = (
        "{workspaces:[{path:'/workspace-added',name:'Added'}]}"
        if entry == "promptWorkspacePath"
        else "{}"
    )
    script = textwrap.dedent(
        f"""
        {_wait_for_new_session_navigation_function()}
        {_blank_page_mint_function(entry)}
        function deferred(){{let resolve;const promise=new Promise(r=>{{resolve=r;}});return {{promise,resolve}};}}
        async function spinUntil(predicate){{for(let i=0;i<200;i++){{if(predicate())return;await Promise.resolve();}}throw new Error('timeout');}}
        const held=deferred();let apiCall=null;const toasts=[];const statuses=[];const loads=[];const opens=[];const switches=[];let confirms=0;let _wsTreeGen=0;
        let _workspaceList=[];
        const S={{session:{{session_id:'source-session',profile:'default',workspace:'/workspace-a'}},messages:[],activeProfile:'default',_profileDefaultWorkspace:'/workspace-a',currentDir:'.',_dirCache:{{}},busy:false}};
        function api(path,options){{apiCall={{path,body:options&&options.body?JSON.parse(options.body):{{}}}};return held.promise;}}
        function showPromptDialog(){{return Promise.resolve('{prompt_value}');}}
        function showConfirmDialog(){{confirms+=1;return Promise.resolve(false);}}
        function showToast(...args){{toasts.push(args.join(' '));}} function setStatus(value){{statuses.push(value);}}
        function t(k){{return k;}} function _workspacePathIsReadOnly(){{return false;}}
        function _workspaceCreateTargetLabel(v){{return v;}} function _workspaceJoinTargetPath(d,n){{return d==='.'?n:`${{d}}/${{n}}`;}}
        function loadDir(path){{loads.push(path);return Promise.resolve();}} function openFile(path){{opens.push(path);}}
        function renderWorkspacesPanel(){{}} function getWorkspaceFriendlyName(p){{return p;}}
        async function switchToWorkspace(path,name){{switches.push([path,name]);}}
        (async()=>{{
          const action={calls[entry]};
          await spinUntil(()=>apiCall!==null);
          if({str(navigate_directory).lower()}) S.currentDir='replacement-dir';
          else if({str(advance_tree_generation).lower()}) _wsTreeGen+=1;
          else S.session={{session_id:'replacement-session',profile:'default',workspace:'/workspace-z'}};
          held.resolve({response});
          await action;
          process.stdout.write(JSON.stringify({{apiCall,toasts,statuses,loads,opens,switches,confirms,activeSid:S.session.session_id,workspaceList:_workspaceList}}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc=_run_node_script(script, timeout=30)
    assert proc.returncode==0,proc.stderr or proc.stdout
    return json.loads(proc.stdout)


@pytest.mark.parametrize("entry", ["promptWorkspacePath", "promptNewFile", "promptNewFolder"])
def test_stale_context_response_never_repaints_replacement_owner(entry):
    result = _run_stale_context_repaint_harness(entry)
    assert result["activeSid"] == "replacement-session"
    assert result["toasts"] == []
    assert result["statuses"] == []
    assert result["loads"] == []
    assert result["opens"] == []
    assert result["switches"] == []
    assert result["confirms"] == 0
    assert result["workspaceList"] == []
    if entry != "promptWorkspacePath":
        assert result["apiCall"]["body"]["session_id"] == "source-session"


@pytest.mark.parametrize("entry", ["promptNewFile", "promptNewFolder"])
@pytest.mark.parametrize("stale_boundary", ["directory", "tree-generation"])
def test_file_create_completion_never_repaints_newer_workspace_state(
    entry, stale_boundary
):
    result = _run_stale_context_repaint_harness(
        entry,
        navigate_directory=stale_boundary == "directory",
        advance_tree_generation=stale_boundary == "tree-generation",
    )

    assert result["activeSid"] == "source-session"
    assert result["apiCall"]["body"]["session_id"] == "source-session"
    assert result["loads"] == [], "the completed request must not reload the old directory"
    assert result["opens"] == [], "the completed request must not open into the new directory"
    assert result["confirms"] == 0, "a stale folder completion must not ask a follow-up"


def _run_held_directory_reload_harness(entry: str, response_order: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    calls = {
        "promptNewFile": "promptNewFile('.')",
        "promptNewFolder": "promptNewFolder('.')",
    }
    script = textwrap.dedent(
        f"""
        {_wait_for_new_session_navigation_function()}
        {_blank_page_mint_function(entry)}
        {_load_dir_function()}
        function deferred(){{let resolve;const promise=new Promise(r=>{{resolve=r;}});return {{promise,resolve}};}}
        async function spinUntil(predicate){{for(let i=0;i<200;i++){{if(predicate())return;await Promise.resolve();}}throw new Error('timeout');}}
        const listA1=deferred();const listA2=deferred();const listB=deferred();const listRequests=[];const projections=[];const opens=[];let confirms=0;let _wsTreeGen=0;let _wsNavigationGen=0;let aRequests=0;
        const S={{session:{{session_id:'source-session',profile:'default',workspace:'/workspace-a'}},messages:[],activeProfile:'default',_profileDefaultWorkspace:'/workspace-a',currentDir:'A',entries:[],_dirCache:{{}},_expandedDirs:new Set(),busy:false}};
        function api(path,options){{
          if(path==='/api/file/create'||path==='/api/file/create-dir')return Promise.resolve({{}});
          const requested=new URL(path,'http://localhost').searchParams.get('path');
          listRequests.push(requested);
          if(requested==='A'){{aRequests+=1;return aRequests===1?listA1.promise:listA2.promise;}}
          if(requested==='B')return listB.promise;
          throw new Error(`unexpected API path: ${{path}}`);
        }}
        function showPromptDialog(){{return Promise.resolve('created-item');}}
        function showConfirmDialog(){{confirms+=1;return Promise.resolve(false);}}
        function showToast(){{}} function setStatus(value){{throw new Error(value);}}
        function t(k){{return k;}} function _workspacePathIsReadOnly(){{return false;}}
        function _workspaceCreateTargetLabel(v){{return v;}} function _workspaceJoinTargetPath(d,n){{return d==='.'?n:`${{d}}/${{n}}`;}}
        function _workspaceRouteForPath(){{return null;}} function _restoreExpandedDirs(){{}}
        function renderBreadcrumb(){{projections.push(`breadcrumb:${{S.currentDir}}:${{S.entries.map(x=>x.name).join(',')}}`);}}
        function renderFileTree(){{projections.push(`tree:${{S.currentDir}}:${{S.entries.map(x=>x.name).join(',')}}`);}}
        function renderSessionArtifacts(){{projections.push(`artifacts:${{S.currentDir}}:${{S.entries.map(x=>x.name).join(',')}}`);}}
        function clearPreview(){{projections.push(`preview:${{S.currentDir}}`);}}
        function refreshOpenPreviewIfMutated(){{return Promise.resolve();}} function _refreshGitBadge(){{}}
        function _workspaceEscapeGrantForPath(){{return null;}} function openFile(path){{opens.push(path);}}
        function renderWorkspacesPanel(){{}} let _workspaceList=[];
        (async()=>{{
          const action={calls[entry]};
          await spinUntil(()=>listRequests.includes('A'));
          if('{response_order}'==='current'){{
            listA1.resolve({{entries:[{{name:'from-A'}}]}});
            await action;
            process.stdout.write(JSON.stringify({{currentDir:S.currentDir,entries:S.entries.map(x=>x.name),projections,opens,confirms}}));
            return;
          }}
          if('{response_order}'==='same-folder-refresh'){{
            // A user refresh of the SAME folder finishes before the create's
            // own reload. The newer listing must win the paint, but the create
            // follow-up still belongs to the current navigation.
            const refresh=loadDir('A');
            await spinUntil(()=>aRequests===2);
            listA2.resolve({{entries:[{{name:'from-newer-A'}}]}});
            await refresh;
            listA1.resolve({{entries:[{{name:'from-stale-A'}}]}});
            await action;
            process.stdout.write(JSON.stringify({{currentDir:S.currentDir,entries:S.entries.map(x=>x.name),projections,opens,confirms}}));
            return;
          }}
          const navigationB=loadDir('B');
          await spinUntil(()=>S.currentDir==='B');
          if('{response_order}'==='A-then-B'){{
            listA1.resolve({{entries:[{{name:'from-A'}}]}});
            await Promise.resolve();await Promise.resolve();
            listB.resolve({{entries:[{{name:'from-B'}}]}});
          }}else{{
            listB.resolve({{entries:[{{name:'from-B'}}]}});
            await navigationB;
            listA1.resolve({{entries:[{{name:'from-A'}}]}});
          }}
          await Promise.all([action,navigationB]);
          process.stdout.write(JSON.stringify({{currentDir:S.currentDir,entries:S.entries.map(x=>x.name),projections,opens,confirms}}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


@pytest.mark.parametrize("entry", ["promptNewFile", "promptNewFolder"])
@pytest.mark.parametrize("response_order", ["A-then-B", "B-then-A"])
def test_held_create_reload_cannot_overwrite_newer_directory(entry, response_order):
    result = _run_held_directory_reload_harness(entry, response_order)
    assert result["currentDir"] == "B"
    assert result["entries"] == ["from-B"]
    assert not any("from-A" in projection for projection in result["projections"])
    assert result["opens"] == []
    assert result["confirms"] == 0


@pytest.mark.parametrize(
    ("entry", "expected_opens", "expected_confirms"),
    [
        ("promptNewFile", ["created-item"], 0),
        ("promptNewFolder", [], 1),
    ],
)
def test_current_create_reload_commits_and_runs_follow_up(
    entry, expected_opens, expected_confirms
):
    result = _run_held_directory_reload_harness(entry, "current")
    assert result["currentDir"] == "A"
    assert result["entries"] == ["from-A"]
    assert any("from-A" in projection for projection in result["projections"])
    assert result["opens"] == expected_opens
    assert result["confirms"] == expected_confirms


@pytest.mark.parametrize(
    ("entry", "expected_opens", "expected_confirms"),
    [
        ("promptNewFile", ["created-item"], 0),
        ("promptNewFolder", [], 1),
    ],
)
def test_create_follow_up_survives_a_newer_refresh_of_the_same_folder(
    entry, expected_opens, expected_confirms
):
    """A user refresh of the same directory may paint before the create's own
    reload. The newer listing wins the paint, but the create follow-up still
    belongs to the current navigation and must run."""
    result = _run_held_directory_reload_harness(entry, "same-folder-refresh")
    assert result["currentDir"] == "A"
    assert result["entries"] == ["from-newer-A"]
    assert not any("from-stale-A" in projection for projection in result["projections"])
    assert result["opens"] == expected_opens, (
        "a same-folder refresh must not drop the created file's open"
    )
    assert result["confirms"] == expected_confirms


def test_profile_owned_new_chat_cannot_deadlock_with_a_queued_new_chat():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    script = textwrap.dedent(
        f"""
        {_wait_for_new_session_navigation_function()}
        {_new_session_function()}
        {_switch_to_profile_function()}

        function deferred(){{
          let resolve;
          const promise=new Promise(res=>{{resolve=res;}});
          return {{promise,resolve}};
        }}
        async function spinUntil(predicate){{
          for(let i=0;i<200;i++){{if(predicate())return;await Promise.resolve();}}
          throw new Error('timed out waiting for controlled schedule');
        }}

        let _sessionSourceFilter='webui';
        let _activeProject=null;
        const NO_PROJECT_FILTER='__none__';
        let _messagesTruncated=false;
        let _oldestIdx=0;
        let _profileSwitchGeneration=0;
        let _profileSwitchOpeningExistingSession=false;
        let _workspacePanelMode='closed';
        let _renamingSid=null;
        let _skillsData=null;
        let _workspaceList=null;
        let _sessionListSkeletonActive=false;
        const profileSwitch=deferred();
        const apiCalls=[];
        let createCalls=0;
        const msg={{value:'source draft',focus(){{}}}};
        const elements={{
          msg,
          btnNewChat:{{disabled:false,setAttribute(){{}}}},
          btnTitlebarNewChat:{{disabled:false,setAttribute(){{}}}},
          composerStatus:{{textContent:''}},
          modelSelect:{{value:''}},
          profileChip:{{classList:{{add(){{}},remove(){{}}}},disabled:false}},
          profileChipLabel:{{textContent:'default'}},
          titlebarProfileBtn:{{classList:{{add(){{}},remove(){{}}}},disabled:false}},
          titlebarProfileLabel:{{textContent:'default'}},
        }};
        const $=id=>elements[id]||null;
        const S={{
          session:{{
            session_id:'source-session',profile:'default',workspace:'/workspace-a',
            message_count:1,composer_draft:{{text:'source draft',files:[]}},
          }},
          messages:[{{role:'user',content:'A'}}],pendingFiles:[],toolCalls:[],
          activeProfile:'default',activeProfileIsDefault:true,
          _profileSwitchWorkspace:null,_profileDefaultWorkspace:'/workspace-a',
          _pendingSessionToolsets:null,busy:false,activeStreamId:null,
          _dirCache:{{}},currentDir:'.',
        }};
        const window={{_defaultModel:null}};
        const localStorage={{setItem(){{}},getItem(){{return null;}},removeItem(){{}}}};
        const document={{createElement(){{return {{dataset:{{}}}};}}}};

        function api(path,options){{
          apiCalls.push(path);
          if(path==='/api/profile/switch')return profileSwitch.promise;
          if(path==='/api/session/new'){{
            createCalls+=1;
            const body=JSON.parse(options.body);
            return Promise.resolve({{session:{{
              session_id:'new-session',profile:body.profile,workspace:body.workspace,
              messages:[],composer_draft:{{text:'',files:[]}},message_count:0,
            }}}});
          }}
          throw new Error(`unexpected API call: ${{path}}`);
        }}
        function _setNewSessionPending(){{}}
        function _newSessionPendingText(){{return 'Starting';}}
        function showToast(){{}}
        function setComposerStatus(){{}}
        function updateQueueBadge(){{}}
        function clearLiveToolCards(){{}}
        function _saveComposerDraftNow(){{return Promise.resolve();}}
        function _restoreComposerDraft(draft){{msg.value=(draft&&draft.text)||'';S.pendingFiles=[];}}
        function _hydrateTodosFromSession(){{}}
        function _rememberNewChatDraftSession(){{}}
        function _setActiveSessionUrl(){{}}
        function startSessionStream(){{}}
        function _setSessionViewedCount(){{}}
        function autoResize(){{}}
        function renderTray(){{}}
        function updateSendBtn(){{}}
        function setStatus(){{}}
        function syncTopbar(){{}}
        function renderMessages(){{}}
        function loadDir(){{return Promise.resolve();}}
        function refreshSessionList(){{return Promise.resolve();}}
        function closeSessionActionMenu(){{}}
        function _invalidateSessionListRenders(){{}}
        function _setProfileSwitchListEmbargo(){{}}
        function showSessionListSkeleton(){{}}
        function bumpWorkspaceTreeGen(){{}}
        function t(key){{return key;}}
        function startGatewaySSE(){{}}
        function applyBotName(){{}}
        function _clearPersistedModelState(){{}}
        function refreshProfileTransitionReasoningChip(){{}}
        function animateNextSessionListRefresh(){{}}
        function renderSessionList(){{return Promise.resolve();}}
        function _openProfileSwitchSessionBrowser(){{}}
        function clearWorkspaceTreeSkeleton(){{}}
        function _profileSwitchPanelLoad(){{return Promise.resolve();}}
        function _refreshProfileSwitchBackground(){{}}
        function renderSessionListFromCache(){{}}

        (async()=>{{
          const switching=switchToProfile('beta');
          await spinUntil(()=>apiCalls.includes('/api/profile/switch'));
          const queuedNewChat=newSession(false);
          for(let i=0;i<20;i++)await Promise.resolve();
          const createStartedBeforeProfileSettled=createCalls>0;
          profileSwitch.resolve({{
            active:'beta',is_default:false,default_model:null,default_workspace:null,
          }});
          const completed=await Promise.race([
            Promise.all([switching,queuedNewChat]).then(()=>true),
            new Promise(resolve=>setTimeout(()=>resolve(false),100)),
          ]);
          process.stdout.write(JSON.stringify({{
            completed,createStartedBeforeProfileSettled,createCalls,
            activeSid:S.session&&S.session.session_id,
            activeProfile:S.activeProfile,
          }}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    result = json.loads(proc.stdout)
    assert result["createStartedBeforeProfileSettled"] is False
    assert result["completed"] is True, "queued New Chat and its parent intent deadlocked"
    assert result["createCalls"] == 1
    assert result["activeSid"] == "new-session"
    assert result["activeProfile"] == "beta"


def test_profile_owned_new_chat_takeover_forwards_explicit_worktree_opt_out():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    script = textwrap.dedent(
        f"""
        {_wait_for_new_session_navigation_function()}
        {_new_session_function()}
        {_switch_to_profile_function()}

        function deferred(){{
          let resolve;
          const promise=new Promise(res=>{{resolve=res;}});
          return {{promise,resolve}};
        }}
        async function spinUntil(predicate){{
          for(let i=0;i<200;i++){{if(predicate())return;await Promise.resolve();}}
          throw new Error('timed out waiting for controlled schedule');
        }}

        let _sessionSourceFilter='webui';
        let _activeProject=null;
        const NO_PROJECT_FILTER='__none__';
        let _messagesTruncated=false;
        let _oldestIdx=0;
        let _profileSwitchGeneration=0;
        let _profileSwitchOpeningExistingSession=false;
        let _workspacePanelMode='closed';
        let _renamingSid=null;
        let _skillsData=null;
        let _workspaceList=null;
        let _sessionListSkeletonActive=false;
        const profileSwitch=deferred();
        const apiCalls=[];
        let createCalls=0;
        const createBodies=[];
        const msg={{value:'source draft',focus(){{}}}};
        const elements={{
          msg,
          btnNewChat:{{disabled:false,setAttribute(){{}}}},
          btnTitlebarNewChat:{{disabled:false,setAttribute(){{}}}},
          composerStatus:{{textContent:''}},
          modelSelect:{{value:''}},
          profileChip:{{classList:{{add(){{}},remove(){{}}}},disabled:false}},
          profileChipLabel:{{textContent:'default'}},
          titlebarProfileBtn:{{classList:{{add(){{}},remove(){{}}}},disabled:false}},
          titlebarProfileLabel:{{textContent:'default'}},
        }};
        const $=id=>elements[id]||null;
        const S={{
          session:{{
            session_id:'source-session',profile:'default',workspace:'/workspace-a',
            message_count:1,composer_draft:{{text:'source draft',files:[]}},
          }},
          messages:[{{role:'user',content:'A'}}],pendingFiles:[],toolCalls:[],
          activeProfile:'default',activeProfileIsDefault:true,
          _profileSwitchWorkspace:null,_profileDefaultWorkspace:'/workspace-a',
          _pendingSessionToolsets:null,busy:false,activeStreamId:null,
          _dirCache:{{}},currentDir:'.',
        }};
        const window={{_defaultModel:null}};
        const localStorage={{setItem(){{}},getItem(){{return null;}},removeItem(){{}}}};
        const document={{createElement(){{return {{dataset:{{}}}};}}}};

        function api(path,options){{
          apiCalls.push(path);
          if(path==='/api/profile/switch')return profileSwitch.promise;
          if(path==='/api/session/new'){{
            createCalls+=1;
            const body=JSON.parse(options.body);
            createBodies.push(body);
            return Promise.resolve({{session:{{
              session_id:'new-session',profile:body.profile,workspace:body.workspace,
              messages:[],composer_draft:{{text:'',files:[]}},message_count:0,
            }}}});
          }}
          throw new Error(`unexpected API call: ${{path}}`);
        }}
        function _setNewSessionPending(){{}}
        function _newSessionPendingText(){{return 'Starting';}}
        function showToast(){{}}
        function setComposerStatus(){{}}
        function updateQueueBadge(){{}}
        function clearLiveToolCards(){{}}
        function _saveComposerDraftNow(){{return Promise.resolve();}}
        function _restoreComposerDraft(draft){{msg.value=(draft&&draft.text)||'';S.pendingFiles=[];}}
        function _hydrateTodosFromSession(){{}}
        function _rememberNewChatDraftSession(){{}}
        function _setActiveSessionUrl(){{}}
        function startSessionStream(){{}}
        function _setSessionViewedCount(){{}}
        function autoResize(){{}}
        function renderTray(){{}}
        function updateSendBtn(){{}}
        function setStatus(){{}}
        function syncTopbar(){{}}
        function renderMessages(){{}}
        function loadDir(){{return Promise.resolve();}}
        function refreshSessionList(){{return Promise.resolve();}}
        function closeSessionActionMenu(){{}}
        function _invalidateSessionListRenders(){{}}
        function _setProfileSwitchListEmbargo(){{}}
        function showSessionListSkeleton(){{}}
        function bumpWorkspaceTreeGen(){{}}
        function t(key){{return key;}}
        function startGatewaySSE(){{}}
        function applyBotName(){{}}
        function _clearPersistedModelState(){{}}
        function refreshProfileTransitionReasoningChip(){{}}
        function animateNextSessionListRefresh(){{}}
        function renderSessionList(){{return Promise.resolve();}}
        function _openProfileSwitchSessionBrowser(){{}}
        function clearWorkspaceTreeSkeleton(){{}}
        function _profileSwitchPanelLoad(){{return Promise.resolve();}}
        function _refreshProfileSwitchBackground(){{}}
        function renderSessionListFromCache(){{}}

        (async()=>{{
          const switching=switchToProfile('beta');
          await spinUntil(()=>apiCalls.includes('/api/profile/switch'));
          // Join the existing profile intent without claiming a newer pane.
          const queuedNewChat=newSession(false, {{
            _paneNavigationGeneration:_paneNavigationGeneration,
          }});
          for(let i=0;i<20;i++)await Promise.resolve();
          const createStartedBeforeProfileSettled=createCalls>0;
          profileSwitch.resolve({{
            active:'beta',is_default:false,default_model:null,default_workspace:null,
          }});
          const completed=await Promise.race([
            Promise.all([switching,queuedNewChat]).then(()=>true),
            new Promise(resolve=>setTimeout(()=>resolve(false),100)),
          ]);
          process.stdout.write(JSON.stringify({{
            completed,createStartedBeforeProfileSettled,createCalls,createBodies,
            activeSid:S.session&&S.session.session_id,
            activeProfile:S.activeProfile,
          }}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    result = json.loads(proc.stdout)
    assert result["createStartedBeforeProfileSettled"] is False
    assert result["completed"] is True, "queued New Chat and its parent intent deadlocked"
    assert result["createCalls"] == 1
    assert result["activeSid"] == "new-session"
    assert result["activeProfile"] == "beta"
    # The take-over must forward the owning intent's explicit create options
    # (Greptile P1: the queued New Chat's empty options dropped `worktree:false`,
    # so a worktree-default agent could mint an unintended worktree+branch).
    bodies = result["createBodies"]
    assert len(bodies) == 1, bodies
    assert "worktree" in bodies[0], (
        "profile-switch take-over dropped the explicit worktree flag: %r" % (bodies[0],)
    )
    assert bodies[0]["worktree"] is False, bodies[0]


def test_voice_mode_send_preserves_buffered_transcript_across_new_session_handoff():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    script = textwrap.dedent(
        f"""
        const assert = require('assert');
        {_composer_authority_helpers()}

        var _newSessionInFlight = null;
        let resolveInflight;
        const sendCalls = [];
        const S = {{
          activeProfile:'default',
          session:{{session_id:'old-session',profile:'default'}},
          pendingFiles:[],
          busy:false,
        }};
        const ta = {{value:''}};
        function makeEl(){{
          return {{
            style:{{}}, disabled:false, textContent:'', className:'', innerHTML:'',
            classList:{{add(){{}},remove(){{}},toggle(){{}},contains(){{return false;}}}},
            setAttribute(){{}}, getAttribute(){{return null;}},
            addEventListener(){{}}, removeEventListener(){{}},
          }};
        }}
        const elements = {{
          msg: ta, btnVoiceMode: makeEl(), voiceModeBar: makeEl(),
          voiceModeIndicator: makeEl(), voiceModeLabel: makeEl(), btnMic: makeEl(),
        }};
        const $ = id => elements[id] || null;
        const srInstances = [];
        class FakeSpeechRecognition {{
          constructor(){{ srInstances.push(this); }}
          start(){{}} stop(){{}} abort(){{}}
        }}
        const window = {{
          SpeechRecognition: FakeSpeechRecognition,
          speechSynthesis: {{}},
          autoReadLastAssistant: null,
        }};
        const localStorage = {{
          store: {{'hermes-voice-mode-button':'true'}},
          getItem(k){{ return Object.prototype.hasOwnProperty.call(this.store,k)?this.store[k]:null; }},
          setItem(k,v){{ this.store[k]=String(v); }},
          removeItem(k){{ delete this.store[k]; }},
        }};
        const _locale = {{_speech:'en-US'}};
        const document = {{
          addEventListener(){{}}, removeEventListener(){{}},
          querySelectorAll(){{ return []; }}, querySelector(){{ return null; }},
          getElementById(){{ return null; }}, createElement(){{ return makeEl(); }},
          baseURI:'http://localhost/',
        }};
        function t(key){{ return key; }}
        function showToast(){{}}
        function stopTTS(){{}}
        function autoResize(){{}}
        function clearTimeout(){{}}
        function setTimeout(){{ return 0; }}
        function _micOriginNeedsSecureContext(){{ return false; }}
        function _micToastKeyForRecognitionError(){{ return null; }}
        function _clearBrowserTtsRecovery(){{}}
        function _setButtonTooltip(){{}}
        function send(){{ sendCalls.push({{value:ta.value, sid:S.session&&S.session.session_id}}); }}
        {_voice_mode_block()}

        (async()=>{{
          const flush = async()=>{{ for(let i=0;i<8;i++) await Promise.resolve(); }};

          // A New Session ownership handoff is pending while the visible
          // composer is empty.
          _newSessionInFlight = new Promise(resolve => {{ resolveInflight = resolve; }});
          const transition = _beginComposerOwnershipTransition('old-session','default');

          // Voice Mode starts listening during the pending handoff, so its
          // lifecycle producer token resolves to the destination owner.
          elements.btnVoiceMode.onclick();
          const recognition = srInstances[srInstances.length-1];
          assert.ok(recognition, 'voice mode did not start listening');

          // The recogniser finalises a transcript while the handoff is still
          // pending; programmatic producers buffer it for the destination.
          const results = [{{0:{{transcript:'hello world'}}, isFinal:true}}];
          results.length = 1;
          recognition.onresult({{ resultIndex:0, results }});
          const afterRecognize = ta.value;
          const buffered = (typeof _composerPendingText==='function')
            ? _composerPendingText() : null;

          // Silence fires the auto-send path while the handoff is still pending.
          window._voiceModeImmediateSend();
          const sendCallsAfterSend = sendCalls.slice();
          const pendingAfterSend = (typeof _composerPendingText==='function')
            ? _composerPendingText() : null;

          // The handoff settles the way newSession() settles it: the
          // destination binds, its draft restores, buffered text drains, and
          // only then may send() capture the spoken prompt.
          _bindComposerOwnershipDestination(transition,'new-session','default');
          S.session = {{session_id:'new-session',profile:'default'}};
          ta.value = '';
          _drainComposerOwnershipTransition(transition);
          const drainedValue = ta.value;
          resolveInflight();
          await flush();

          process.stdout.write(JSON.stringify({{
            buffered,
            pendingAfterSend,
            drainedValue,
            afterRecognize,
            sendCallsAfterSend,
            sendCalls,
          }}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    result = json.loads(proc.stdout)

    assert result["sendCallsAfterSend"] == [], result
    assert result["drainedValue"] == "hello world", result
    assert result["sendCalls"] == [
        {"value": "hello world", "sid": "new-session"}
    ], result
    assert result["pendingAfterSend"] == "hello world", (
        "voice auto-send cleared the buffered transcript instead of preserving it"
    )
    assert result["buffered"] == "hello world"
    assert result["afterRecognize"] == ""



def _run_profile_switch_settlement_harness(
    *, reject_pending: bool, reject_replacement: bool = False,
    supersede_pane: bool = False, reject_rollback: bool = False,
    supersede_after_switch: bool = False, send_during_settle: bool = False,
    focus_moved_elsewhere: bool = False,
) -> dict:
    """Run real switchToProfile through success/failure settlement to completion."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    script = textwrap.dedent(
        f"""
        {_wait_for_new_session_navigation_function()}
        {_switch_to_profile_function()}

        function deferred(){{
          let resolve,reject;
          const promise=new Promise((res,rej)=>{{resolve=res;reject=rej;}});
          return {{promise,resolve,reject}};
        }}
        const pending=deferred();
        const heldIntent=_claimContextTransition('held-new-session');
        _newSessionInFlight=(async()=>{{
          await heldIntent.previous;
          try{{return await pending.promise;}}
          finally{{_newSessionInFlight=null;heldIntent.release();}}
        }})();
        _newSessionInFlight.catch(()=>{{}});
        let _profileSwitchGeneration=0;
        let _profileSwitchOpeningExistingSession=false;
        let _workspacePanelMode='closed';
        let _renamingSid=null;
        let _skillsData=null;
        let _workspaceList=null;
        let _sessionListSkeletonActive=false;
        const apiCalls=[];
        const toasts=[];
        let newSessionCalls=0;
        let serverProfile='default';
        const S={{
          session:{{session_id:'source-session',profile:'default',workspace:'/workspace-a'}},
          messages:[{{role:'user',content:'A'}}],activeProfile:'default',
          activeProfileIsDefault:true,_pendingSessionToolsets:['tools'],
          _pendingProfileModel:'prior-model',_pendingProfileModelProvider:'prior-provider',
          _profileDefaultWorkspace:'/prior-workspace',_profileSwitchWorkspace:'/prior-override',
        }};
        const focusEvents=[];
        let sendButtonUpdates=0;
        let _sendInProgress=false;
        const otherInput={{focus(){{focusEvents.push('other');}}}};
        const document={{activeElement:null,querySelectorAll(){{return [];}}}};
        const msg={{
          value:'source draft',_disabled:false,
          get disabled(){{return this._disabled;}},
          set disabled(value){{
            this._disabled=value;
            // Disabling a focused textarea blurs it; the browser parks focus on
            // <body> (null here) until something else claims it.
            if(value&&document.activeElement===this)document.activeElement=null;
          }},
          focus(){{focusEvents.push('msg');document.activeElement=this;}},
        }};
        document.activeElement=msg;
        const window={{
          _defaultModel:'prior-default',_activeProvider:'prior-provider',
          _stopAndSettleComposerDictation(){{
            if({str(send_during_settle).lower()}){{_sendInProgress=true;}}
            return Promise.resolve();
          }},
        }};
        let pickedModel='prior-model';
        let reasoningModel='prior-model';
        let cachedRenders=0;
        const localStorage={{removeItem(){{}}}};
        const elements={{
          msg,
          fileInput:{{disabled:false}},btnAttach:{{disabled:false}},
          btnSavedPrompts:{{disabled:false}},btnMic:{{disabled:false}},
          btnVoiceMode:{{disabled:false}},
          profileChip:{{classList:{{add(){{}},remove(){{}}}},disabled:false}},
          profileChipLabel:{{textContent:'default'}},
          titlebarProfileBtn:{{classList:{{add(){{}},remove(){{}}}},disabled:false}},
          titlebarProfileLabel:{{textContent:'default'}},
        }};
        const $=id=>elements[id]||null;
        function updateSendBtn(){{sendButtonUpdates+=1;}}
        function closeSessionActionMenu(){{}}
        function _invalidateSessionListRenders(){{}}
        function _setProfileSwitchListEmbargo(){{}}
        function showSessionListSkeleton(){{_sessionListSkeletonActive=true;}}
        function bumpWorkspaceTreeGen(){{}}
        function t(key){{return key;}}
        function startGatewaySSE(){{}}
        function applyBotName(){{}}
        function _clearPersistedModelState(){{}}
        function _applyModelToDropdown(model){{pickedModel=model;return model;}}
        function refreshProfileTransitionReasoningChip(model){{reasoningModel=model;}}
        function animateNextSessionListRefresh(){{}}
        function renderSessionList(){{return Promise.resolve();}}
        function _openProfileSwitchSessionBrowser(){{}}
        function syncTopbar(){{}}
        function clearWorkspaceTreeSkeleton(){{}}
        function showToast(...args){{toasts.push(args.map(String).join(' '));}}
        function _profileSwitchPanelLoad(){{return Promise.resolve();}}
        function _refreshProfileSwitchBackground(){{}}
        function renderSessionListFromCache(){{if(!_sessionListSkeletonActive)cachedRenders+=1;}}
        async function newSession(){{
          newSessionCalls+=1;
          if({str(reject_replacement).lower()}){{
            if({str(supersede_pane).lower()})_claimPaneNavigation();
            throw new Error('replacement failed');
          }}
          S.session={{
            session_id:'profile-session',profile:S.activeProfile,
            workspace:'/workspace-a',messages:[],message_count:0,
          }};
          S.messages=[];
          return S.session;
        }}
        function api(path,options){{
          apiCalls.push(path);
          if(path==='/api/profile/switch'){{
            // A user who moves to another input while the switch is in flight must
            // keep that focus once the frozen composer is released.
            if({str(focus_moved_elsewhere).lower()})document.activeElement=otherInput;
            const requested=JSON.parse(options.body).name;
            if(requested==='default'&&{str(reject_rollback).lower()}){{
              return Promise.reject(new Error('rollback failed'));
            }}
            serverProfile=requested;
            if(requested==='beta'&&{str(supersede_after_switch).lower()})_claimPaneNavigation();
            return Promise.resolve({{
              active:requested,is_default:requested==='default',
              default_model:requested==='beta'?'beta-model':'prior-default',
              default_model_provider:requested==='beta'?'beta-provider':'prior-provider',
              default_workspace:requested==='beta'?'/beta-workspace':'/prior-workspace',
            }});
          }}
          throw new Error(`unexpected API call: ${{path}}`);
        }}

        (async()=>{{
          const switching=switchToProfile('beta');
          for(let i=0;i<20;i++)await Promise.resolve();
          const before={{
            apiCalls:[...apiCalls],generation:_profileSwitchGeneration,
            pending:S._pendingSessionToolsets,
          }};
          if({str(reject_pending).lower()})pending.reject(new Error('create failed'));
          else{{
            S.session={{
              session_id:'settled-session',profile:'default',workspace:'/workspace-a',
              messages:[],message_count:0,
            }};
            S.messages=[];
            pending.resolve();
          }}
          const switched=await switching;
          process.stdout.write(JSON.stringify({{
            before,switched,apiCalls,generation:_profileSwitchGeneration,
            activeProfile:S.activeProfile,sessionProfile:S.session&&S.session.profile,
            activeSid:S.session&&S.session.session_id,
            serverProfile,paneGeneration:_paneNavigationGeneration,
            newSessionInFlight:_newSessionInFlight!==null,toasts,newSessionCalls,
            defaults:[window._defaultModel,window._activeProvider,S._profileDefaultWorkspace],
            pendingOverrides:[S._pendingProfileModel,S._pendingProfileModelProvider,S._profileSwitchWorkspace,S._pendingSessionToolsets],
            pickedModel,reasoningModel,cachedRenders,skeleton:_sessionListSkeletonActive,
            focusEvents,sendButtonUpdates,msgDisabled:msg.disabled,
          }}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


@pytest.mark.parametrize("reject_pending", [False, True])
def test_profile_switch_resumes_with_consistent_profile_session_ownership(
    reject_pending,
):
    result = _run_profile_switch_settlement_harness(
        reject_pending=reject_pending
    )
    assert result["before"] == {
        "apiCalls": [], "generation": 0, "pending": ["tools"]
    }
    assert result["switched"] is True
    assert result["apiCalls"] == ["/api/profile/switch"]
    assert result["generation"] == 1
    assert result["activeProfile"] == "beta"
    assert result["sessionProfile"] == "beta"
    assert result["activeSid"] == "profile-session"
    assert result["newSessionCalls"] == 1
    assert result["toasts"] == ["profile_switched_new_conversation"]
    assert result["newSessionInFlight"] is False


def test_failed_profile_replacement_rolls_server_and_client_profile_back():
    result = _run_profile_switch_settlement_harness(
        reject_pending=False,
        reject_replacement=True,
    )

    assert result["switched"] is False
    assert result["apiCalls"] == [
        "/api/profile/switch",
        "/api/profile/switch",
    ]
    assert result["activeProfile"] == "default"
    assert result["sessionProfile"] == "default"
    assert result["activeSid"] == "settled-session"
    assert result["newSessionCalls"] == 1


def test_failed_profile_replacement_rolls_back_after_newer_pane_claim():
    result = _run_profile_switch_settlement_harness(
        reject_pending=False,
        reject_replacement=True,
        supersede_pane=True,
    )

    assert result["switched"] is False
    assert result["paneGeneration"] == 2
    assert result["serverProfile"] == "default"
    assert result["activeProfile"] == "default"
    assert result["sessionProfile"] == "default"


def test_profile_switch_rolls_back_when_newer_pane_claim_arrives_after_post():
    result = _run_profile_switch_settlement_harness(
        reject_pending=False,
        supersede_after_switch=True,
    )

    assert result["switched"] is False
    assert result["apiCalls"] == ["/api/profile/switch", "/api/profile/switch"]
    assert result["serverProfile"] == "default"
    assert result["activeProfile"] == "default"
    assert result["newSessionCalls"] == 0


def test_failed_profile_rollback_keeps_committed_authority_and_surfaces_error():
    result = _run_profile_switch_settlement_harness(
        reject_pending=False,
        reject_replacement=True,
        reject_rollback=True,
    )

    assert result["switched"] is False
    assert result["serverProfile"] == "beta"
    assert result["activeProfile"] == "beta"
    assert any("rollback failed" in toast for toast in result["toasts"])


@pytest.mark.parametrize("supersede_pane", [False, True])
def test_profile_rollback_restores_defaults_and_pending_overrides(supersede_pane):
    result = _run_profile_switch_settlement_harness(
        reject_pending=False, reject_replacement=True, supersede_pane=supersede_pane,
    )
    assert result["defaults"] == ["prior-default", "prior-provider", "/prior-workspace"]
    assert result["pendingOverrides"] == [
        "prior-model", "prior-provider", "/prior-override", ["tools"]
    ]
    assert result["pickedModel"] == "prior-model"
    assert result["reasoningModel"] == "prior-model"


def test_abandoned_profile_switch_restores_sidebar_cache():
    result = _run_profile_switch_settlement_harness(
        reject_pending=False, supersede_after_switch=True,
    )
    assert result["cachedRenders"] == 1
    assert result["skeleton"] is False


def _run_new_session_load_interleave_harness(
    *, fail_create: bool, clarify_block: bool = False,
    revisit_read_only_source: bool = False,
) -> dict:
    """Run production newSession/loadSession with a controllable create promise."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    script = textwrap.dedent(
        f"""
        const assert = require('assert');
        {_composer_authority_helpers()}
        {_set_new_session_pending_function()}
        {_restore_composer_draft_function()}
        {_wait_for_new_session_navigation_function()}
        {_new_session_function()}
        {_load_session_function()}
        {_open_sidebar_session_function()}

        var _loadingSessionId = null;
        var _loadSessionGeneration = 0;
        var _composerDraftLocalFallbackBySid = new Map();
        let _sessionSourceFilter = 'webui';
        let _activeProject = null;
        const NO_PROJECT_FILTER = '__none__';
        let _messagesTruncated = false;
        let _oldestIdx = 0;
        let _loadingOlder = false;
        let _pendingCarryForwardSnapshot = null;
        let _messageUserUnpinned = false;
        let _scrollPinned = true;
        const INFLIGHT = {{}};

        function deferred() {{
          let resolve;
          let reject;
          const promise = new Promise((res, rej) => {{ resolve = res; reject = rej; }});
          return {{promise, resolve, reject}};
        }}
        async function spinUntil(predicate) {{
          for(let i=0;i<200;i++){{
            if(predicate()) return;
            await Promise.resolve();
          }}
          throw new Error('timed out waiting for controlled schedule');
        }}

        const create = deferred();
        const metadata = deferred();
        const messages = deferred();
        const apiCalls = [];
        const saves = [];
        const focusEvents = [];
        const sidebarProfileCalls = [];
        const sourceFile = {{name:'source-a.txt',size:1,type:'text/plain'}};
        const targetSid = {json.dumps('session-a' if revisit_read_only_source else 'session-b')};
        const controls = {{}};
        const msg = controls.msg = {{
          value:'draft A', disabled:false,
          focus(){{
            focusEvents.push({{
              sid:S.session&&S.session.session_id,
              disabled:this.disabled===true,
              reasons:this._composerDisabledReasons
                ? [...this._composerDisabledReasons].sort()
                : [],
            }});
          }},
          setSelectionRange(){{}}, dispatchEvent(){{}},
        }};
        for(const id of [
          'fileInput','btnAttach','btnSavedPrompts','btnMic','btnVoiceMode',
          'btnNewChat','btnTitlebarNewChat'
        ]) controls[id]={{disabled:false,setAttribute(){{}}}};
        controls.composerStatus={{textContent:''}};
        controls.modelSelect={{value:''}};
        controls.msgInner={{innerHTML:''}};
        const $ = id => controls[id] || null;
        const document = {{
          getElementById:id=>controls[id]||null,
          createElement(){{return {{dataset:{{}},appendChild(){{}}}};}},
          querySelectorAll(){{return [];}}
        }};
        const S = {{
          session:{{
            session_id:'session-a',profile:'default',workspace:'/workspace-a',
            message_count:1,read_only:{str(revisit_read_only_source).lower()},
            composer_draft:{{text:'draft A',files:[]}}
          }},
          messages:[{{role:'user',content:'A'}}],pendingFiles:[sourceFile],toolCalls:[],
          activeProfile:'default',activeProfileIsDefault:true,
          _profileSwitchWorkspace:null,_profileDefaultWorkspace:null,
          _pendingSessionToolsets:null,busy:false,activeStreamId:null,lastUsage:{{}},
        }};
        const window={{_defaultModel:null}};
        const localStorage={{setItem(){{}},getItem(){{return null;}},removeItem(){{}}}};
        const history={{replaceState(){{}}}};

        function api(path) {{
          apiCalls.push(String(path));
          if(path==='/api/session/new') return create.promise;
          if(path===`/api/session?session_id=${{targetSid}}&messages=0&resolve_model=0`){{
            return metadata.promise;
          }}
          if(path===`/controlled/messages/${{targetSid}}`) return messages.promise;
          throw new Error(`unexpected API call: ${{path}}`);
        }}
        function _saveComposerDraftNow(sid,text,files,_contId,opts){{
          const profile=(opts&&opts.ownerProfile)||null;
          saves.push({{sid,text,files:[...(files||[])].map(file=>file.name),profile}});
          return Promise.resolve();
        }}
        async function _ensureMessagesLoaded(sid){{
          const data=await api(`/controlled/messages/${{sid}}`);
          S.messages=data.session.messages||[];
          S.toolCalls=data.session.tool_calls||[];
        }}
        function _composerDraftHasPayload(text,files){{return !!(text||(files&&files.length));}}
        function _isReadOnlySession(session){{return !!(session&&(session.read_only||session.is_read_only));}}
        function _isComposerDraftRestoreSuppressed(){{return false;}}
        function _clearComposerDraftRestoreSuppression(){{}}
        function _restoreComposerPendingFiles(){{S.pendingFiles=[];}}
        function _newSessionPendingText(){{return 'Starting';}}
        function setComposerStatus(text){{controls.composerStatus.textContent=text;}}
        function showToast(){{}}
        function updateQueueBadge(){{}}
        function clearLiveToolCards(){{}}
        function autoResize(){{}}
        function renderTray(){{}}
        function updateSendBtn(){{}}
        function _rememberNewChatDraftSession(){{}}
        function _setActiveSessionUrl(){{}}
        function startSessionStream(){{}}
        function _setSessionViewedCount(){{}}
        function setStatus(){{}}
        function syncTopbar(){{}}
        function renderMessages(){{}}
        function loadDir(){{return Promise.resolve();}}
        function refreshSessionList(){{return Promise.resolve();}}
        function _rearmActiveSessionStream(){{}}
        function stopApprovalPolling(){{}}
        function hideApprovalCard(){{}}
        function stopSessionStream(){{}}
        let _yoloEnabled=false;
        function _updateYoloPill(){{}}
        function stopClarifyPolling(){{}}
        function hideClarifyCard(){{}}
        function _clearSameSessionForceReloadHint(){{}}
        function closeOtherLiveStreams(){{}}
        function _clearEmptyComposerModelOverride(){{}}
        function _hydrateTodosFromSession(){{}}
        function _resolveSessionModelForDisplaySoon(){{}}
        function _applyPendingSessionModelForSession(){{}}
        function _acknowledgeSessionVisit(){{}}
        function _serverLiveSnapshotInflight(){{return null;}}
        function _selectLiveRecoveryInflight(){{return null;}}
        function _mergePendingSessionMessage(){{return false;}}
        function startApprovalPolling(){{}}
        function _deferWorkspaceRefreshForSession(){{}}
        function _renderPendingPromptsForActiveSession(){{}}
        function renderSessionArtifacts(){{}}
        function _isMessagingSession(){{return false;}}
        function _hideHandoffHint(){{}}
        function _sessionVisitHasUnreadState(){{return false;}}
        function _clearDeferredActiveSessionExternalRefresh(){{}}
        function _isExternalSession(){{return false;}}
        function _ensureSidebarSessionProfile(session){{
          sidebarProfileCalls.push(session&&session.session_id);
          return Promise.resolve(false);
        }}
        function renderSessionListFromCache(){{}}

        const createdSession={{
          session_id:'new-session',profile:'default',workspace:'/workspace-new',
          messages:[],composer_draft:{{text:'',files:[]}},message_count:0,
        }};
        const sessionB={{
          session_id:targetSid,profile:'default',workspace:'/workspace-b',
          read_only:{str(revisit_read_only_source).lower()},messages:[],
          composer_draft:{'{text:"",files:[]}' if revisit_read_only_source else '{text:"draft B",files:[]}'},message_count:1,
          active_stream_id:null,
        }};

        (async()=>{{
          let newError=null;
          const creating=newSession().catch(error=>{{newError=error.message;}});
          await spinUntil(()=>apiCalls.includes('/api/session/new'));
          let loading={str(revisit_read_only_source).lower()}?null:_openSidebarSession(sessionB);
          for(let i=0;i<12;i++) await Promise.resolve();
          const loadStartedBeforeCreateSettled=apiCalls.includes(
            `/api/session?session_id=${{targetSid}}&messages=0&resolve_model=0`
          );
          const sidebarProfileStartedBeforeCreateSettled=sidebarProfileCalls.length>0;

          if(loadStartedBeforeCreateSettled){{
            metadata.resolve({{session:sessionB}});
            await spinUntil(()=>apiCalls.includes(`/controlled/messages/${{targetSid}}`));
            messages.resolve({{session:{{...sessionB,messages:[{{role:'assistant',content:'B'}}]}}}});
            await loading;
          }}

          if({str(clarify_block).lower()}){{
            _composerControlSetDisabledReason(msg,'clarify',true);
          }}
          if({str(fail_create).lower()}) create.reject(new Error('create failed'));
          else create.resolve({{session:createdSession}});
          await creating;

          if({str(revisit_read_only_source).lower()}){{
            loading=_openSidebarSession(sessionB);
          }}

          if(!loadStartedBeforeCreateSettled){{
            await spinUntil(()=>apiCalls.includes(
              `/api/session?session_id=${{targetSid}}&messages=0&resolve_model=0`
            ));
            metadata.resolve({{session:sessionB}});
            await spinUntil(()=>apiCalls.includes(`/controlled/messages/${{targetSid}}`));
            messages.resolve({{session:{{...sessionB,messages:[{{role:'assistant',content:'B'}}]}}}});
            await loading;
          }}

          process.stdout.write(JSON.stringify({{
            newError,loadStartedBeforeCreateSettled,sidebarProfileStartedBeforeCreateSettled,
            activeSid:S.session&&S.session.session_id,
            text:msg.value,files:S.pendingFiles.map(file=>file.name),
            disabled:msg.disabled===true,
            reasons:msg._composerDisabledReasons?[...msg._composerDisabledReasons].sort():[],
            focusEvents,apiCalls,saves,
          }}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = subprocess.run(
        [node], input=script, cwd=ROOT, text=True, capture_output=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


@pytest.mark.parametrize("fail_create", [False, True])
def test_sidebar_navigation_waits_for_new_session_settlement(fail_create):
    result = _run_new_session_load_interleave_harness(fail_create=fail_create)

    assert result["loadStartedBeforeCreateSettled"] is False, (
        "loadSession must not start switching composer ownership while New Chat owns it"
    )
    assert result["sidebarProfileStartedBeforeCreateSettled"] is False, (
        "the sidebar wrapper must wait before profile/import navigation side effects"
    )
    assert result["activeSid"] == "session-b"
    assert result["text"] == "draft B"
    assert result["files"] == []
    assert result["newError"] == ("create failed" if fail_create else None)


def test_read_only_source_revisit_restores_exact_browser_owned_composer():
    result = _run_new_session_load_interleave_harness(
        fail_create=False,
        revisit_read_only_source=True,
    )

    assert result["activeSid"] == "session-a"
    assert result["text"] == "draft A"
    assert result["files"] == ["source-a.txt"]
    assert not any(
        save["sid"] == "session-a" for save in result["saves"]
    ), "a read-only source must remain browser-owned across New Chat and revisit"


def test_failed_create_focuses_restored_owner_after_new_session_reason_is_released():
    result = _run_new_session_load_interleave_harness(fail_create=True)

    assert result["focusEvents"] == [
        {"sid": "session-a", "disabled": False, "reasons": []}
    ]


def test_failed_create_does_not_focus_when_clarify_reason_still_disables_composer():
    result = _run_new_session_load_interleave_harness(
        fail_create=True, clarify_block=True
    )

    assert result["focusEvents"] == []
    assert result["disabled"] is True
    assert result["reasons"] == ["clarify"]


def test_pending_files_follow_their_session_owner_across_new_session_boundary():
    result = _run_pending_file_ownership_harness()

    assert result["fresh"] == {"text": "", "files": []}
    assert result["restored"] == {
        "text": "old draft",
        "files": ["private.pdf"],
    }
    assert result["otherProfile"] == []
    assert result["backgroundRestored"] == ["private.pdf"]
    assert result["afterForget"] == []
    assert result["readOnlyRestored"] == {
        "text": "browser-only draft",
        "files": ["private.pdf"],
        "exactFile": True,
    }
    assert result["readOnlyDraftPosts"] == 0
    assert result["trayRenders"] >= 3


def test_successful_new_session_saves_old_draft_and_starts_with_blank_composer():
    result = _run_new_session_harness(fail_create=False)

    assert result["error"] is None
    assert result["activeSid"] == "new-session"
    assert result["saves"] == [
        {
            "sid": "old-session",
            "text": "draft owned by the old session",
            "files": [
                {"name": "private.pdf", "size": 42, "type": "application/pdf"}
            ],
        }
    ]
    assert result["value"] == "", (
        "a newly created session must not inherit the previous session's unsent prompt"
    )
    assert result["pendingFileNames"] == []


def test_source_draft_rejection_aborts_before_session_creation():
    result = _run_new_session_harness(
        fail_create=False,
        fail_save_on_call=1,
    )

    assert result["error"] == "draft save failed"
    assert result["createCalls"] == 0
    assert result["activeSid"] == "old-session"
    assert result["value"] == "draft owned by the old session"
    assert result["pendingFileNames"] == ["private.pdf"]


def test_destination_draft_failure_does_not_orphan_created_session_or_drop_input():
    source_text = "draft owned by the old session"
    result = _run_new_session_harness(
        fail_create=False,
        late_text=f"{source_text} voice addition",
        late_file=True,
        fail_save_on_call=2,
    )

    assert result["error"] is None
    assert result["createCalls"] == 1
    assert result["activeSid"] == "new-session"
    assert result["value"] == " voice addition"
    assert result["pendingFileNames"] == ["late-audio.webm"]
    assert result["lateFileIdentity"] is True
    assert [save["sid"] for save in result["saves"]] == [
        "old-session",
        "new-session",
    ]


def test_first_send_without_previous_session_transfers_entire_composer():
    result = _run_new_session_harness(fail_create=False, has_session=False)

    assert result["activeSid"] == "new-session"
    assert result["value"] == "draft owned by the old session"
    assert result["pendingFileNames"] == ["private.pdf"]
    assert result["sourceFileIdentity"] is True
    assert result["saves"] == [
        {
            "sid": "new-session",
            "text": "draft owned by the old session",
            "files": [
                {"name": "private.pdf", "size": 42, "type": "application/pdf"}
            ],
        }
    ]


def test_programmatic_input_arriving_in_flight_moves_only_the_delta_to_new_session():
    source_text = "draft owned by the old session"
    result = _run_new_session_harness(
        fail_create=False,
        late_text=f"{source_text} voice addition",
        late_file=True,
    )

    assert result["activeSid"] == "new-session"
    assert result["value"] == " voice addition"
    assert source_text not in result["value"]
    assert result["pendingFileNames"] == ["late-audio.webm"]
    assert result["lateFileIdentity"] is True
    assert result["saves"][0]["sid"] == "old-session"
    assert result["saves"][0]["text"] == source_text
    assert result["saves"][1] == {
        "sid": "new-session",
        "text": " voice addition",
        "files": [
            {"name": "late-audio.webm", "size": 7, "type": "audio/webm"}
        ],
    }


def test_new_session_pending_freezes_and_restores_composer_controls():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    assert node is not None

    source = _set_new_session_pending_function()
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        {authority}
        {source}
        const ids = [
          'btnNewChat','btnTitlebarNewChat','msg','fileInput','btnAttach',
          'btnSavedPrompts','btnMic','btnVoiceMode'
        ];
        const elements = Object.fromEntries(ids.map(id => [id, {{
          disabled: id === 'btnMic', setAttribute() {{}}
        }}]));
        elements.composerStatus = {{textContent:''}};
        const $ = id => elements[id] || null;
        function _newSessionPendingText() {{ return 'Starting'; }}
        function setComposerStatus(text) {{ elements.composerStatus.textContent = text; }}

        _setNewSessionPending(true);
        const during = Object.fromEntries(ids.map(id => [id, elements[id].disabled]));
        _setNewSessionPending(false);
        const after = Object.fromEntries(ids.map(id => [id, elements[id].disabled]));
        process.stdout.write(JSON.stringify({{during, after}}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)

    assert all(result["during"].values())
    assert result["after"]["msg"] is False
    assert result["after"]["fileInput"] is False
    assert result["after"]["btnAttach"] is False
    assert result["after"]["btnMic"] is True, "pre-existing disabled state must survive"


def test_files_dropped_while_new_session_is_pending_are_replayed_after_settlement():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    assert node is not None

    source = _add_files_function()
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const S = {{pendingFiles:[]}};
        const MAX_UPLOAD_BYTES = 1024;
        let trayRenders = 0;
        const elements = {{msg:{{value:''}}}};
        const $ = id => elements[id] || null;
        function renderTray() {{ trayRenders += 1; }}
        function _showUploadTooLarge() {{ throw new Error('unexpected large file'); }}
        {authority}
        {source}
        const file = {{name:'late.txt', size:4}};

        const token=_beginComposerOwnershipTransition('old-session','default');
        addFiles([file]);
        const immediate = S.pendingFiles.map(item => item.name);
        _drainComposerOwnershipTransition(token);
        renderTray();
        process.stdout.write(JSON.stringify({{
          immediate,
          after: S.pendingFiles.map(item => item.name),
          trayRenders,
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)

    assert result["immediate"] == []
    assert result["after"] == ["late.txt"]
    assert result["trayRenders"] == 1


def test_hidden_owner_callback_cannot_cancel_visible_owner_pending_draft_save():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    draft_helpers = _composer_draft_helpers()
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const msg = {{value:'foreground-unsaved'}};
        const S = {{
          session:{{
            session_id:'owner-b',profile:'beta',
            composer_draft:{{text:'baseline-b',files:[]}}
          }},
          activeProfile:'beta',activeProfileIsDefault:false,pendingFiles:[]
        }};
        const $ = id => id === 'msg' ? msg : null;
        const localStorage = {{getItem(){{return null;}},setItem(){{}},removeItem(){{}}}};
        const posts = [];
        function api(path, options) {{
          if(path !== '/api/session/draft') throw new Error(`unexpected path: ${{path}}`);
          posts.push(JSON.parse(options.body));
          return Promise.resolve({{ok:true}});
        }}
        function renderTray() {{}}
        function autoResize() {{}}
        function updateSendBtn() {{}}
        {draft_helpers}
        {authority}

        _rememberComposerOwnerState('owner-a','alpha',{{
          text:'baseline-a',files:[],revision:1,
        }},1);
        _saveComposerDraft('owner-b','foreground-unsaved',[],'beta');
        _composerSetText('background-a','background-a','owner-a','late-a','alpha');

        setTimeout(() => {{
          process.stdout.write(JSON.stringify(posts));
        }}, _DRAFT_SAVE_DELAY_MS + 100);
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    posts = json.loads(proc.stdout)
    assert [(post["session_id"], post["text"]) for post in posts] == [
        ("owner-a", "background-a"),
        ("owner-b", "foreground-unsaved"),
    ]


def test_draft_debounce_is_scoped_by_profile_and_session_id():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    draft_helpers = _composer_draft_helpers()
    script = textwrap.dedent(
        f"""
        var _loadingSessionId=null;
        const S = {{
          session:{{session_id:'shared',profile:'beta',composer_draft:{{text:'',files:[]}}}},
          activeProfile:'beta',activeProfileIsDefault:false,pendingFiles:[]
        }};
        const $ = () => null;
        const localStorage = {{getItem(){{return null;}},setItem(){{}},removeItem(){{}}}};
        const posts = [];
        function api(_path, options) {{
          posts.push(JSON.parse(options.body));
          return Promise.resolve({{ok:true}});
        }}
        {draft_helpers}

        _saveComposerDraft('shared','alpha-draft',[],'alpha');
        _saveComposerDraft('shared','beta-draft',[],'beta');
        setTimeout(() => {{
          process.stdout.write(JSON.stringify(posts));
        }}, _DRAFT_SAVE_DELAY_MS + 100);
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert [post["text"] for post in json.loads(proc.stdout)] == [
        "alpha-draft",
        "beta-draft",
    ]


def test_clearing_hidden_owner_draft_cannot_cancel_visible_owner_pending_save():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    draft_helpers = _composer_draft_helpers()
    script = textwrap.dedent(
        f"""
        const S = {{
          session:{{
            session_id:'owner-b',profile:'beta',
            composer_draft:{{text:'baseline-b',files:[]}}
          }},
          activeProfile:'beta',activeProfileIsDefault:false,pendingFiles:[]
        }};
        const $ = () => null;
        const localStorage = {{getItem(){{return null;}},setItem(){{}},removeItem(){{}}}};
        const posts = [];
        function api(_path, options) {{
          posts.push(JSON.parse(options.body));
          return Promise.resolve({{ok:true}});
        }}
        {draft_helpers}

        _saveComposerDraft('owner-b','foreground-unsaved',[],'beta');
        _clearComposerDraft('owner-a','background-a',[],'alpha');
        setTimeout(() => {{
          process.stdout.write(JSON.stringify(posts));
        }}, _DRAFT_SAVE_DELAY_MS + 100);
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert [
        (post["session_id"], post.get("text")) for post in json.loads(proc.stdout)
    ] == [
        ("owner-a", ""),
        ("owner-b", "foreground-unsaved"),
    ]


def test_draft_writes_for_one_session_are_serialized():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    assert node is not None

    source = _function(
        SESSIONS_JS,
        "_queueComposerDraftWrite",
        "\n\nfunction _composerPendingFilesOwnerKey(",
    )
    script = textwrap.dedent(
        f"""
        const _composerDraftPostPromisesBySid = new Map();
        {source}
        const order = [];
        let releaseFirst;
        const first = _queueComposerDraftWrite('sid-1', () => {{
          order.push('first-start');
          return new Promise(resolve => {{
            releaseFirst = () => {{ order.push('first-finish'); resolve(); }};
          }});
        }});
        const second = _queueComposerDraftWrite('sid-1', async () => {{ order.push('second-start'); }});
        (async () => {{
          await Promise.resolve();
          await Promise.resolve();
          const beforeRelease = [...order];
          releaseFirst();
          await Promise.all([first, second]);
          process.stdout.write(JSON.stringify({{beforeRelease, after:order}}));
        }})().catch(error => {{ console.error(error); process.exit(1); }});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    result = json.loads(proc.stdout)
    assert result["beforeRelease"] == ["first-start"]
    assert result["after"] == ["first-start", "first-finish", "second-start"]


def test_draft_write_queue_recovers_after_rejection_and_cleans_up():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    assert node is not None

    source = _function(
        SESSIONS_JS,
        "_queueComposerDraftWrite",
        "\n\nfunction _composerPendingFilesOwnerKey(",
    )
    script = textwrap.dedent(
        f"""
        const _composerDraftPostPromisesBySid = new Map();
        {source}
        const order = [];
        const first = _queueComposerDraftWrite('sid-1', async () => {{
          order.push('first');
          throw new Error('write failed');
        }});
        const second = _queueComposerDraftWrite('sid-1', async () => {{ order.push('second'); }});
        (async () => {{
          let firstRejected = false;
          try {{ await first; }} catch (_) {{ firstRejected = true; }}
          await second;
          await Promise.resolve();
          process.stdout.write(JSON.stringify({{
            firstRejected,
            order,
            queueSize: _composerDraftPostPromisesBySid.size,
          }}));
        }})().catch(error => {{ console.error(error); process.exit(1); }});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    result = json.loads(proc.stdout)
    assert result == {
        "firstRejected": True,
        "order": ["first", "second"],
        "queueSize": 0,
    }


def test_immediate_draft_save_can_fail_closed_at_owner_boundary():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    assert node is not None

    source = _function(
        SESSIONS_JS,
        "_saveComposerDraftNow",
        "\n\n// Restore composer draft from server",
    )
    script = textwrap.dedent(
        f"""
        function _setComposerDraftLocalIntent(t,f){{return {{text:String(t||''),files:Array.isArray(f)?f:[],sequence:1}};}}
        var _composerDraftLocalFallbackBySid=new Map();
        {source}
        const S = {{session:null}};
        function _clearComposerDraftSaveTimer() {{}}
        const _composerDraftKnownPayloadSessions = new Set();
        function _rememberComposerPendingFiles() {{}}
        function _composerDraftFilesForPersist(files) {{ return files; }}
        function _composerDraftHasPayload(text, files) {{ return !!(text || files.length); }}
        function _clearComposerDraftRestoreSuppression() {{}}
        function _sessionComposerDraftHasPayload() {{ return false; }}
        function _rememberComposerDraftPayloadState() {{}}
        function _syncComposerOwnerStateFromDraft() {{}}
        function _bumpComposerDraftRevision() {{}}
        function _noteComposerDraftPayload() {{}}
        function _bumpComposerDraftRevision() {{}}
        function _noteComposerDraftPayload() {{}}
        function _queueComposerDraftWrite(_sid, write) {{ return Promise.resolve().then(write); }}
        function api() {{ return Promise.reject(new Error('draft endpoint unavailable')); }}
        function _postComposerDraftPayload() {{ return Promise.reject(new Error('draft endpoint unavailable')); }}
        (async () => {{
          let strictRejected = false;
          try {{
            await _saveComposerDraftNow('strict-sid', 'draft', [], 'default', {{rejectOnError:true}});
          }} catch (_) {{ strictRejected = true; }}
          let softResolved = false;
          await _saveComposerDraftNow('soft-sid', 'draft', [], 'default', {{}}).then(() => {{ softResolved = true; }});
          process.stdout.write(JSON.stringify({{strictRejected, softResolved}}));
        }})().catch(error => {{ console.error(error); process.exit(1); }});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert json.loads(proc.stdout) == {"strictRejected": True, "softResolved": True}


def test_all_draft_post_paths_use_the_per_session_write_queue():
    """Every draft POST joins one per-session chain.

    The merged draft layer funnels the autosave, the immediate save, the
    submit-clear and the compare-and-clear through the single
    ``_queueComposerDraftWrite`` primitive, so the invariant is stronger than
    counting individual call sites.
    """
    assert SESSIONS_JS.count("function _queueComposerDraftWrite(") == 1
    assert "_queueComposerDraftWrite(targetSid, () =>" in SESSIONS_JS
    assert "_queueComposerDraftWrite(sid, () => api('/api/session/draft'" in SESSIONS_JS
    assert "_composerDraftPostPromisesBySid" in SESSIONS_JS
    assert "enqueue(sid,()=>api('/api/session/draft'" not in SESSIONS_JS


def test_owner_swap_restore_and_mutation_drain_have_no_await_gap():
    start = SESSIONS_JS.index("S.session=data.session;")
    adopt = SESSIONS_JS.index("_adoptRegenerationRevision(data.session)", start)
    messages = SESSIONS_JS.index("S.messages=data.session.messages||[]", adopt)
    restore = SESSIONS_JS.index("_restoreComposerDraft(S.session.composer_draft)", start)
    drain = SESSIONS_JS.index("_drainComposerOwnershipTransition(composerTransition)", restore)
    first_await = SESSIONS_JS.index("await _saveComposerDraftNow(", drain)

    assert start < adopt < messages < restore < drain < first_await
    executable = "\n".join(
        line.split("//", 1)[0] for line in SESSIONS_JS[start:drain].splitlines()
    )
    assert "await " not in executable


def test_ordered_programmatic_callbacks_preserve_latest_replacement_and_raw_file():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const msg={{value:'source text'}};
        const S={{pendingFiles:[]}};
        const $=id=>id==='msg'?msg:null;
        {authority}
        const raw={{name:'voice-input.webm'}};
        const token=_beginComposerOwnershipTransition('old-session','default');
        _composerSetText('Hello world','Hello world');
        _composerSetText('Hello','Hello');
        _composerAddFiles([raw]);
        msg.value='';
        S.pendingFiles=[];
        _drainComposerOwnershipTransition(token);
        process.stdout.write(JSON.stringify({{text:msg.value,files:S.pendingFiles.map(f=>f.name)}}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"text": "Hello", "files": ["voice-input.webm"]}


def test_failed_send_restore_during_create_survives_late_clear_settlement():
    result = _run_review_race_harness("failed-send")

    assert result["activeSid"] == "new-session"
    assert result["text"] == ""
    assert result["files"] == []
    source_saves = [save for save in result["saves"] if save["sid"] == "old-session"]
    assert source_saves[-1] == {
        "sid": "old-session",
        "text": "failed restore",
        "files": ["restored.txt"],
        "profile": "default",
    }


def test_failed_send_restore_after_owner_swap_stays_with_source_session():
    result = _run_review_race_harness("failed-send-after-swap")

    assert result["activeSid"] == "new-session"
    assert result["text"] == ""
    assert result["files"] == []
    source_saves = [save for save in result["saves"] if save["sid"] == "old-session"]
    assert source_saves[-1]["text"] == "failed restore"
    assert source_saves[-1]["files"] == ["restored.txt"]


def test_late_failed_send_persist_does_not_overwrite_newer_source_revision():
    result = _run_review_race_harness("failed-send-newer-source")

    assert result["activeSid"] == "new-session"
    assert result["text"] == ""
    source_saves = [save for save in result["saves"] if save["sid"] == "old-session"]
    assert source_saves[-1]["text"] == "failed restore\n\nnewer clarify"
    assert source_saves[-1]["files"] == ["restored.txt"]


def test_clarify_rescue_during_create_is_persisted_to_its_source_owner():
    result = _run_review_race_harness("clarify")

    assert result["activeSid"] == "new-session"
    assert result["text"] == ""
    source_saves = [save for save in result["saves"] if save["sid"] == "old-session"]
    assert source_saves[-1]["text"] == "source draft\n\nclarify answer"
    assert source_saves[-1]["files"] == ["source.txt"]


def test_clarify_terminal_rescue_during_create_is_persisted_to_source_owner():
    result = _run_review_race_harness("clarify-terminal")

    assert result["activeSid"] == "new-session"
    source_saves = [save for save in result["saves"] if save["sid"] == "old-session"]
    assert source_saves[-1]["text"] == "source draft\n\nclarify answer"


def test_late_clarify_rescue_after_owner_swap_never_mutates_new_session():
    result = _run_review_race_harness("late-clarify-after-swap")

    assert result["activeSid"] == "new-session"
    assert result["text"] == ""
    source_saves = [save for save in result["saves"] if save["sid"] == "old-session"]
    assert source_saves[-1]["text"] == "source draft\n\nclarify answer"


def test_clarify_409_after_owner_swap_keeps_captured_old_session_owner():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    stash = _function(MESSAGES_JS, "_stashClarifyDraft", "\n\nfunction _resetClarifyCardState(")
    hide = _function(MESSAGES_JS, "hideClarifyCard", "\n\nfunction _clarifySetControlsDisabled(")
    respond_start = MESSAGES_JS.index("async function respondClarify(")
    respond_end = MESSAGES_JS.index("\n\nvar _clarifyEventSource", respond_start)
    respond = MESSAGES_JS[respond_start:respond_end]
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const msg={{value:'old draft'}};
        const clarifyInput={{value:'late answer',focus(){{}}}};
        const classList={{contains(){{return false;}},remove(){{}}}};
        const elements={{
          msg,clarifyInput,clarifySubmit:{{classList}},clarifyCard:{{classList}},
          clarifyQuestion:{{textContent:''}},clarifyChoices:{{innerHTML:''}}
        }};
        const $=id=>elements[id]||null;
        const S={{
          session:{{session_id:'old-session',profile:'default'}},
          activeProfile:'default',pendingFiles:[]
        }};
        const sessionStorage={{setItem(){{}}}};
        const saves=[];
        let _clarifySessionId='old-session';
        let _clarifyOwnerProfile='default';
        let _clarifySignature='sig';
        let _clarifyId='clarify-1';
        function _saveComposerDraftNow(sid,text,files,_contId,opts){{
          const profile=(opts&&opts.ownerProfile)||null;
          saves.push({{sid,text,files:[...(files||[])],profile}});return Promise.resolve();
        }}
        function _clarifySetControlsDisabled(){{}}
        function _clearClarifyPendingForSession(){{}}
        function _resetClarifyCardState(){{
          _clarifySignature='';_clarifyOwnerProfile=null;_clarifyId=null;
        }}
        function _setPromptFlyoutHidden(){{}}
        function _syncClarifyTranscriptSpace(){{}}
        function unlockComposerForClarify(){{}}
        function autoResize(){{}}
        function updateSendBtn(){{}}
        function setComposerStatus(){{}}
        function setStatus(){{}}
        function showToast(){{}}
        let rejectClarify;
        function api(){{
          return new Promise((_resolve,reject)=>{{rejectClarify=reject;}});
        }}
        {authority}
        {stash}
        {hide}
        {respond}

        const pendingResponse=respondClarify();
        const transition=_beginComposerOwnershipTransition('old-session','default');
        _bindComposerOwnershipDestination(transition,'new-session','default');
        S.session={{session_id:'new-session',profile:'default'}};
        msg.value='';
        _drainComposerOwnershipTransition(transition);
        const clarifyError=new Error('expired');
        clarifyError.status=409;
        rejectClarify(clarifyError);

        pendingResponse.then(()=>Promise.resolve()).then(()=>{{
          process.stdout.write(JSON.stringify({{text:msg.value,saves}}));
        }}).catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["text"] == ""
    assert result["saves"][-1]["sid"] == "old-session"
    assert result["saves"][-1]["text"] == "old draft\n\nlate answer"


def test_clarify_rescue_survives_aborted_session_creation():
    result = _run_review_race_harness("clarify-abort")

    assert result["error"] == "create failed"
    assert result["activeSid"] == "old-session"
    assert result["text"] == "source draft\n\nclarify answer"
    assert result["files"] == ["source.txt"]
    source_saves = [save for save in result["saves"] if save["sid"] == "old-session"]
    assert source_saves[-1]["text"] == "source draft\n\nclarify answer"


def test_abort_shadow_preserves_destination_voice_then_source_clarify_order():
    result = _run_review_race_harness("voice-clarify-abort")

    assert result["error"] == "create failed"
    assert result["activeSid"] == "old-session"
    assert result["text"] == "source draft voice\n\nclarify answer"


@pytest.mark.parametrize(
    ("schedule", "expected"),
    [
        ("voice-then-prompt", "voice\n\nsaved prompt\n\n"),
        ("prompt-then-voice", "saved prompt\n\nvoice"),
    ],
)
def test_saved_prompt_and_voice_producers_compose_in_arrival_order(schedule, expected):
    result = _run_review_race_harness(schedule)

    assert result["activeSid"] == "new-session"
    assert result["text"] == expected


def test_voice_final_replaces_its_interim_slot_without_dropping_saved_prompt():
    result = _run_review_race_harness("voice-prompt-voice")

    assert result["activeSid"] == "new-session"
    assert result["text"] == "final\n\nsaved prompt\n\n"


def test_aborted_create_preserves_voice_final_and_interleaved_saved_prompt():
    result = _run_review_race_harness("voice-prompt-voice-abort")

    assert result["error"] == "create failed"
    assert result["activeSid"] == "old-session"
    assert result["text"] == "source draft final\n\nsaved prompt\n\n"


def test_abort_after_owner_change_persists_source_without_mutating_visible_composer():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const sourceFile={{name:'source.txt'}};
        const visibleFile={{name:'visible.txt'}};
        const msg={{value:'source draft'}};
        const S={{
          session:{{session_id:'session-a',profile:'default'}},
          activeProfile:'default',pendingFiles:[sourceFile]
        }};
        const $=id=>id==='msg'?msg:null;
        const saves=[];
        function _saveComposerDraftNow(sid,text,files,_contId,opts){{
          const profile=(opts&&opts.ownerProfile)||null;
          saves.push({{sid,text,files:files.map(file=>file.name),profile}});
          return Promise.resolve();
        }}
        function renderTray(){{throw new Error('hidden abort must not render');}}
        function autoResize(){{throw new Error('hidden abort must not resize');}}
        function updateSendBtn(){{throw new Error('hidden abort must not repaint send');}}
        {authority}

        const token=_beginComposerOwnershipTransition('session-a','default');
        _composerSetText('source draft plus late input','late input');
        S.session={{session_id:'session-b',profile:'default'}};
        msg.value='visible B';
        S.pendingFiles=[visibleFile];
        const restoredVisible=_abortComposerOwnershipTransition(token);
        Promise.resolve().then(()=>Promise.resolve()).then(()=>{{
          process.stdout.write(JSON.stringify({{
            restoredVisible,text:msg.value,
            files:S.pendingFiles.map(file=>file.name),saves,
          }}));
        }});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert json.loads(proc.stdout) == {
        "restoredVisible": False,
        "text": "visible B",
        "files": ["visible.txt"],
        "saves": [
            {
                "sid": "session-a",
                "text": "source draft plus late input",
                "files": ["source.txt"],
                "profile": "default",
            }
        ],
    }


def test_failed_handoff_replays_full_source_form_not_destination_delta():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const msg={{value:'source draft'}};
        const S={{
          session:{{session_id:'old-session',profile:'default'}},
          activeProfile:'default',pendingFiles:[]
        }};
        const $=id=>id==='msg'?msg:null;
        {authority}
        const token=_beginComposerOwnershipTransition('old-session','default');
        _composerSetText('source draft voice addition','voice addition');
        _abortComposerOwnershipTransition(token);
        process.stdout.write(msg.value);
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "source draft voice addition"


def test_new_session_and_clarify_disabled_reasons_do_not_unlock_each_other():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const input={{disabled:false}};
        {authority}
        _composerControlSetDisabledReason(input,'new-session',true);
        _composerControlSetDisabledReason(input,'clarify',true);
        _composerControlSetDisabledReason(input,'new-session',false);
        const afterNewSession=input.disabled;
        _composerControlSetDisabledReason(input,'clarify',false);
        const afterClarify=input.disabled;
        process.stdout.write(JSON.stringify({{afterNewSession,afterClarify}}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"afterNewSession": True, "afterClarify": False}


def test_async_composer_producers_route_through_ownership_authority():
    assert "_composerAddFiles([file],null,producerHandle)" in BOOT_JS
    assert BOOT_JS.count("_composerSetText(") >= 5
    assert "_composerAppendText(text,null,producer,null,'block')" in MESSAGES_JS
    assert "_composerAddFiles(accepted)" in UI_JS
    assert "_composerRemoveFile(f,S.session&&S.session.session_id)" in UI_JS
    assert "const captureProducerHandle=_micComposerProducerToken" in BOOT_JS
    assert "const capturePrefixSnapshot=_prefix" in BOOT_JS
    assert "if(isCurrentProducer)_applyDeferredServerSttFlip()" in BOOT_JS
    assert "_transcribeBlob(blob,prefixSnapshot,captureProducerHandle)" in BOOT_JS


def test_superseded_media_callbacks_drop_payload_before_composer_mutation():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = BOOT_JS.index("function _micProducerIsCurrent(")
    end = BOOT_JS.index("\n\n  function _isServerSttUnavailable", start)
    helpers = BOOT_JS[start:end]
    script = textwrap.dedent(
        f"""
        const handleA={{producerToken:'A'}};
        const handleB={{producerToken:'B'}};
        let _micComposerProducerToken=handleB;
        let _dictationAppend=false;
        let _prefix='B prefix';
        const ta={{value:'seed'}};
        const S={{pendingFiles:[]}};
        const window={{_micPendingSend:false}};
        let sends=0;
        let resizes=0;
        let trayRenders=0;
        let toasts=0;
        let composerText=ta.value;
        const composerFiles=[];
        const routed=[];
        class File {{
          constructor(_parts,name,options){{this.name=name;this.type=options.type;}}
        }}
        function _composerAddFiles(files,_sid,handle){{
          composerFiles.push(...files.map(file=>file.name));
          routed.push({{kind:'file',name:files[0].name,handle}});
        }}
        function _composerSetText(value,transition,_sid,handle){{
          composerText=value;
          ta.value=value;
          routed.push({{kind:'text',value,transition,handle}});
        }}
        function _composerProducerOwnerState(){{
          return {{sid:null,profile:'default',text:ta.value,visible:true}};
        }}
        function renderTray(){{trayRenders++;}}
        function send(){{sends++;}}
        function autoResize(){{resizes++;}}
        function showToast(){{toasts++;}}
        function t(value){{return value;}}
        {helpers}
        (async()=>{{
          _commitTranscript('live-b',undefined,handleB);
          await _sendRawAudio({{type:'audio/webm'}},handleB);
          const beforeLateA={{
            composerText,
            composerFiles:[...composerFiles],
            routed:JSON.parse(JSON.stringify(routed)),
          }};
          await _sendRawAudio({{type:'audio/webm'}},handleA);
          _commitTranscript('late transcript',undefined,handleA);
          process.stdout.write(JSON.stringify({{
            beforeLateA,
            afterLateA:{{composerText,composerFiles,routed}},
            sends,resizes,trayRenders,toasts,pendingSend:window._micPendingSend
          }}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["beforeLateA"] == result["afterLateA"]
    assert result["afterLateA"]["composerText"] == "live-b"
    assert len(result["afterLateA"]["composerFiles"]) == 1
    assert result["afterLateA"]["routed"][0] == {
        "kind": "text",
        "value": "live-b",
        "transition": "live-b",
        "handle": {"producerToken": "B"},
    }
    assert result["afterLateA"]["routed"][1]["kind"] == "file"
    assert result["afterLateA"]["routed"][1]["handle"] == {"producerToken": "B"}
    assert result["sends"] == 0
    assert result["resizes"] == 1
    assert result["trayRenders"] == 1
    assert result["toasts"] == 1
    assert result["pendingSend"] is False


def test_superseded_get_user_media_completion_cannot_clear_new_recording_state():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = BOOT_JS.index("async function _startMicCapture(")
    end = BOOT_JS.index("\n\n  async function _toggleMicCapture", start)
    start_capture = BOOT_JS[start:end]
    script = textwrap.dedent(
        f"""
        let resolveA,resolveB;
        const streamA={{getTracks(){{return [{{stop(){{}}}}];}}}};
        const streamB={{getTracks(){{return [{{stop(){{}}}}];}}}};
        const pending=[
          new Promise(resolve=>{{resolveA=()=>resolve(streamA);}}),
          new Promise(resolve=>{{resolveB=()=>resolve(streamB);}}),
        ];
        const navigator={{mediaDevices:{{getUserMedia(){{return pending.shift();}}}}}};
        class FakeRecorder {{
          constructor(stream){{this.stream=stream;this.mimeType='audio/webm';this.state='inactive';}}
          start(){{this.state='recording';}}
        }}
        FakeRecorder.isTypeSupported=()=>true;
        const window={{MediaRecorder:FakeRecorder,_micActive:false,_micPendingSend:false}};
        const MediaRecorder=FakeRecorder;
        let _micStartSeq=0;
        let _isRecording=false;
        let _finalText='';
        let _prefix='';
        let _micComposerProducerToken=null;
        let _forceMediaRecorder=true;
        let _rawAudioMode=false;
        let _canRecordAudio=true;
        let _micHoldActive=false;
        let recognition=null;
        let mediaStream=null;
        let mediaRecorder=null;
        let audioChunks=[];
        let _activeCaptureMode=null;
        const ta={{value:''}};
        let producerSequence=0;
        function _newComposerProducerHandle(){{
          producerSequence++;
          return Object.freeze({{producerToken:String(producerSequence)}});
        }}
        function _micProducerIsCurrent(handle){{return handle===_micComposerProducerToken;}}
        function _micButtonAvailable(){{return true;}}
        function _stopMic(){{_micStartSeq++;_isRecording=false;window._micActive=false;}}
        function _micOriginNeedsSecureContext(){{return false;}}
        function _stopTracks(stream){{if(stream)stream.getTracks().forEach(track=>track.stop());}}
        function _setRecording(active){{window._micActive=active;}}
        function _applyDeferredServerSttFlip(){{}}
        function _sendRawAudio(){{return Promise.resolve();}}
        function _transcribeBlob(){{return Promise.resolve();}}
        function showToast(){{}}
        function t(value){{return value;}}
        {start_capture}

        (async()=>{{
          const a=_startMicCapture();
          _micStartSeq++;
          _isRecording=false;
          window._micActive=false;
          const b=_startMicCapture();
          resolveB();
          await b;
          const beforeLateA={{isRecording:_isRecording,micActive:window._micActive}};
          resolveA();
          await a;
          process.stdout.write(JSON.stringify({{
            beforeLateA,
            afterLateA:{{isRecording:_isRecording,micActive:window._micActive}},
            currentProducer:_micComposerProducerToken.producerToken,
          }}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "beforeLateA": {"isRecording": True, "micActive": True},
        "afterLateA": {"isRecording": True, "micActive": True},
        "currentProducer": "2",
    }


def test_superseded_recorder_callbacks_drop_payload_before_buffer_mutation():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = BOOT_JS.index("      const captureChunks=audioChunks;")
    end = BOOT_JS.index("      _activeCaptureMode=captureMode;", start)
    recorder_callbacks = BOOT_JS[start:end]
    script = textwrap.dedent(
        f"""
        const handleA={{producerToken:'A'}};
        const handleB={{producerToken:'B'}};
        let _micComposerProducerToken=handleB;
        let audioChunks=[];
        let _isRecording=true;
        const window={{_micPendingSend:false}};
        const streamA={{getTracks(){{return [{{stop(){{}}}}];}}}};
        const streamB={{getTracks(){{return [{{stop(){{}}}}];}}}};
        const captureStream=streamA;
        let mediaStream=streamB;
        const recorder={{mimeType:'audio/webm'}};
        let mediaRecorder={{mimeType:'audio/webm'}};
        const captureProducerHandle=handleA;
        const capturePrefixSnapshot='A prefix';
        const captureMode='media-raw';
        const mimeType='audio/webm';
        const blobs=[];
        const downstream=[];
        class Blob {{
          constructor(parts,options){{
            this.size=parts.length;
            this.type=options.type;
            blobs.push(parts.map(part=>part.label));
          }}
        }}
        function _micProducerIsCurrent(handle){{return handle===_micComposerProducerToken;}}
        function _setRecording(){{}}
        function _stopTracks(stream){{if(stream)stream.getTracks().forEach(track=>track.stop());}}
        function _sendRawAudio(blob,handle){{
          downstream.push({{kind:'raw',size:blob.size,handle}});
          return Promise.resolve();
        }}
        function _transcribeBlob(blob,_prefix,handle){{
          downstream.push({{kind:'transcribe',size:blob.size,handle}});
          return Promise.resolve();
        }}
        function _applyDeferredServerSttFlip(){{}}
        function showToast(){{}}
        function t(value){{return value;}}
        {recorder_callbacks}

        (async()=>{{
          recorder.ondataavailable({{data:{{size:1,label:'late-a'}}}});
          await recorder.onstop();
          process.stdout.write(JSON.stringify({{
            buffered:captureChunks.length,
            blobs,
            downstream,
          }}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "buffered": 0,
        "blobs": [],
        "downstream": [],
    }


def test_voice_mode_callback_uses_immutable_lifecycle_producer_token():
    start = BOOT_JS.index("function _startListening(){")
    end = BOOT_JS.index("\n  function _voiceModeSend(", start)
    lifecycle = BOOT_JS[start:end]

    assert "const lifecycleProducerToken=" in lifecycle
    assert "let lifecycleAdoptedHandle=lifecycleProducerToken" in lifecycle
    assert "current.adoptedFrom===lifecycleAdoptedHandle" in lifecycle
    assert "null,lifecycleVoiceHandle()" in lifecycle
    assert "_recognition=new SpeechRecognition()" in lifecycle
    assert "const lifecycleRecognition=_recognition" in lifecycle
    assert lifecycle.count("_recognition!==lifecycleRecognition") >= 3


def test_voice_mode_lifecycle_b_text_survives_late_a_callback():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = BOOT_JS.index("function _startListening(){")
    end = BOOT_JS.index("\n  function _voiceModeSend(", start)
    adopt_start = BOOT_JS.index("function _adoptedVoiceProducerHandle(")
    adopt_end = BOOT_JS.index("\n\n  function _startListening(){", adopt_start)
    start_listening = BOOT_JS[adopt_start:adopt_end] + "\n" + BOOT_JS[start:end]
    script = textwrap.dedent(
        f"""
        class FakeSpeechRecognition {{ start(){{}} }}
        const SpeechRecognition=FakeSpeechRecognition;
        const localStorage={{getItem(){{return 'false';}}}};
        const _locale={{_speech:'en-US'}};
        const ta={{value:''}};
        let _voiceModeActive=true;
        let _voiceModeState='idle';
        let _recognition=null;
        let _voiceComposerProducerToken='voice-mode';
        let _silenceTimer=null;
        let producerSequence=0;
        let composerText='';
        let resizes=0;
        const calls=[];
        function _newComposerProducerHandle(){{
          producerSequence++;
          return Object.freeze({{producerToken:String(producerSequence)}});
        }}
        function _micOriginNeedsSecureContext(){{return false;}}
        function _clearBrowserTtsRecovery(){{}}
        function _setState(state){{_voiceModeState=state;}}
        function _deactivate(){{_voiceModeActive=false;}}
        function _voiceModeSend(){{}}
        function _voiceSilenceMs(){{return 1800;}}
        function _micToastKeyForRecognitionError(){{return null;}}
        function showToast(){{}}
        function t(value){{return value;}}
        function clearTimeout(){{}}
        function setTimeout(){{return 1;}}
        function autoResize(){{resizes++;}}
        function _composerSetText(value,transition,_owner,handle){{
          composerText=value;
          ta.value=value;
          calls.push({{value,transition,handle}});
        }}
        {start_listening}

        _startListening();
        const lifecycleA=_recognition;
        lifecycleA.onstart();
        _startListening();
        const lifecycleB=_recognition;
        lifecycleB.onstart();

        const result=text=>({{resultIndex:0,results:[Object.assign([{{transcript:text}}],{{isFinal:true}})]}});
        lifecycleB.onresult(result('live-b'));
        const beforeLateA={{composerText,calls:JSON.parse(JSON.stringify(calls)),resizes}};
        lifecycleA.onresult(result('late-a'));
        process.stdout.write(JSON.stringify({{
          beforeLateA,
          afterLateA:{{composerText,calls,resizes}},
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["beforeLateA"] == result["afterLateA"]
    assert result["afterLateA"] == {
        "composerText": "live-b",
        "calls": [{
            "value": "live-b",
            "transition": "live-b",
            "handle": {"producerToken": "2"},
        }],
        "resizes": 1,
    }


def test_dictation_callback_keeps_lifecycle_local_text_and_handle():
    start = BOOT_JS.index("function _ensureSpeechRecognition(")
    end = BOOT_JS.index("\n\n  if(!_forceMediaRecorder)", start)
    lifecycle = BOOT_JS[start:end]

    assert "const lifecycleProducerHandle=" in lifecycle
    assert "let lifecycleFinalText=''" in lifecycle
    assert "let _prefixForLifecycle=_prefix" in lifecycle
    assert "if(recognition!==sr)return" in lifecycle


def test_late_dictation_lifecycle_a_callbacks_are_dropped_after_b_starts():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = BOOT_JS.index("function _ensureSpeechRecognition(")
    end = BOOT_JS.index("\n\n  if(!_forceMediaRecorder)", start)
    ensure_speech = BOOT_JS[start:end]
    script = textwrap.dedent(
        f"""
        class FakeSpeechRecognition {{ start(){{}} }}
        const SpeechRecognition=FakeSpeechRecognition;
        let recognition=null;
        let _micComposerProducerToken='initial';
        let _prefix='A: ';
        let _finalText='';
        let _micRestartCount=0;
        const _micMaxRestarts=20;
        let _speechStopRequested=false;
        let _isRecording=true;
        let _activeCaptureMode='speech';
        const window={{_micActive:true,_micPendingSend:false}};
        const ta={{value:''}};
        let composerText='';
        const calls=[];
        function _micDictationContinuous(){{return false;}}
        function _micShouldRestartDictation(){{return false;}}
        function _releaseMicWakeLock(){{return Promise.resolve();}}
        function _setRecording(){{}}
        function _applyDeferredServerSttFlip(){{}}
        function _micToastKeyForRecognitionError(){{return null;}}
        function showToast(){{}}
        function t(value){{return value;}}
        function send(){{}}
        let resizes=0;
        function autoResize(){{resizes++;}}
        function _composerSetText(value,transition,owner,handle){{
          composerText=value;
          ta.value=value;
          calls.push({{value,transition,handle}});
        }}
        {ensure_speech}

        const handleA={{producerToken:'A'}};
        recognition=_ensureSpeechRecognition(handleA);
        const lifecycleA=recognition;
        lifecycleA.onstart();

        _prefix='B: ';
        const handleB={{producerToken:'B'}};
        recognition=_ensureSpeechRecognition(handleB);
        const lifecycleB=recognition;
        lifecycleB.onstart();

        const result=text=>({{resultIndex:0,results:[Object.assign([{{transcript:text}}],{{isFinal:true}})]}});
        lifecycleB.onresult(result('live-b'));
        const beforeLateA={{composerText,calls:JSON.parse(JSON.stringify(calls)),finalText:_finalText,resizes}};
        lifecycleA.onresult(result('late-a'));
        lifecycleA.onend();
        process.stdout.write(JSON.stringify({{
          beforeLateA,
          afterLateA:{{composerText,calls,finalText:_finalText,resizes}},
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["beforeLateA"] == result["afterLateA"]
    assert result["afterLateA"] == {
        "composerText": "B: live-b",
        "calls": [{
            "value": "B: live-b",
            "transition": "live-b",
            "handle": {"producerToken": "B"},
        }],
        "finalText": "live-b",
        "resizes": 1,
    }


def test_immediate_draft_save_refreshes_owner_authority_with_profile_and_revision():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    sync_owner = _function(
        SESSIONS_JS,
        "_syncComposerOwnerStateFromDraft",
        "\n\nfunction _sessionComposerDraftHasPayload",
    )
    save_now = _function(
        SESSIONS_JS,
        "_saveComposerDraftNow",
        "\n\n// Restore composer draft from server",
    )
    script = textwrap.dedent(
        f"""
        function _setComposerDraftLocalIntent(t,f){{return {{text:String(t||''),files:Array.isArray(f)?f:[],sequence:1}};}}
        var _composerDraftLocalFallbackBySid=new Map();
        const S={{session:{{session_id:'sid-a',profile:'work'}},activeProfile:'work'}};
        function _clearComposerDraftSaveTimer(){{}}
        function _bumpComposerDraftRevision(){{}}
        function _noteComposerDraftPayload(){{}}
        const remembered=[];
        function _rememberComposerPendingFiles(){{}}
        function _composerDraftFilesForPersist(files){{return files.map(file=>file.name);}}
        function _composerDraftHasPayload(text,files){{return !!(text||files.length);}}
        function _clearComposerDraftRestoreSuppression(){{}}
        function _sessionComposerDraftHasPayload(){{return false;}}
        const _composerDraftKnownPayloadSessions=new Set();
        function _queueComposerDraftWrite(_sid,write){{return Promise.resolve().then(write);}}
        function _postComposerDraftPayload(){{return Promise.resolve();}}
        function api(){{return Promise.resolve({{ok:true}});}}
        function _rememberComposerDraftPayloadState(){{}}
        function _composerRememberedOwnerSnapshot(){{
          return {{generation:7,revision:3,text:'older',files:[],profile:'work',session_id:'sid-a'}};
        }}
        function _rememberComposerOwnerState(sid,profile,state,generation){{
          remembered.push({{sid,profile,state,generation}});
        }}
        {sync_owner}
        {save_now}

        _saveComposerDraftNow('sid-a','draft A',[{{name:'a.txt'}}]).then(()=>{{
          process.stdout.write(JSON.stringify(remembered));
        }});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    remembered = json.loads(proc.stdout)
    assert remembered == [{
        "sid": "sid-a",
        "profile": "work",
        "state": {"text": "draft A", "files": [{"name": "a.txt"}], "revision": 4},
        "generation": 7,
    }]


def test_ordinary_switch_save_r2_invalidates_deferred_failed_send_r1_snapshot():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    sync_owner = _function(
        SESSIONS_JS,
        "_syncComposerOwnerStateFromDraft",
        "\n\nfunction _sessionComposerDraftHasPayload",
    )
    save_now = _function(
        SESSIONS_JS,
        "_saveComposerDraftNow",
        "\n\n// Restore composer draft from server",
    )
    script = textwrap.dedent(
        f"""
        function _setComposerDraftLocalIntent(t,f){{return {{text:String(t||''),files:Array.isArray(f)?f:[],sequence:1}};}}
        var _composerDraftLocalFallbackBySid=new Map();
        const msg={{value:''}};
        const S={{
          session:{{session_id:'old-session',profile:'default',composer_draft:{{}}}},
          activeProfile:'default',pendingFiles:[]
        }};
        const $=id=>id==='msg'?msg:null;
        function _clearComposerDraftSaveTimer(){{}}
        function _bumpComposerDraftRevision(){{}}
        function _noteComposerDraftPayload(){{}}
        const _composerDraftKnownPayloadSessions=new Set();
        const writes=[];
        function _rememberComposerPendingFiles(){{}}
        function _composerDraftFilesForPersist(files){{return files.map(f=>f.name||f);}}
        function _composerDraftHasPayload(text,files){{return !!(text||files.length);}}
        function _clearComposerDraftRestoreSuppression(){{}}
        function _sessionComposerDraftHasPayload(){{return false;}}
        function _rememberComposerDraftPayloadState(){{}}
        function _queueComposerDraftWrite(_sid,write){{return Promise.resolve().then(write);}}
        function _postComposerDraftPayload(sid,draft,intent,contId){{
          return _queueComposerDraftWrite(sid,()=>api('/api/session/draft',{{
            method:'POST',
            body:JSON.stringify({{
              session_id:sid,text:(draft&&draft.text)||'',files:(draft&&draft.files)||[],
              goal_continuation_id:contId||''
            }})
          }}));
        }}
        function api(_path,options){{
          writes.push(JSON.parse(options.body));return Promise.resolve({{ok:true}});
        }}
        {authority}
        {sync_owner}
        {save_now}

        const tx=_beginComposerOwnershipTransition('old-session','default');
        const producer=_newComposerProducerToken('failed-send');
        _composerSetText('r1','r1','old-session',producer,'default');
        const r1Snapshot=_composerOwnerSnapshot('old-session','default');
        _bindComposerOwnershipDestination(tx,'new-session','default');
        S.session={{session_id:'new-session',profile:'default',composer_draft:{{}}}};
        msg.value='';
        _drainComposerOwnershipTransition(tx);

        S.session={{session_id:'old-session',profile:'default',composer_draft:{{}}}};
        msg.value='r2';
        _saveComposerDraftNow('old-session','r2',[],'',{{ownerProfile:'default'}}).then(()=>{{
          S.session={{session_id:'new-session',profile:'default',composer_draft:{{}}}};
          msg.value='';
          if(_composerOwnerSnapshotIsCurrent(r1Snapshot)){{
            return _saveComposerDraftNow(
              'old-session',r1Snapshot.text,r1Snapshot.files,'',{{ownerProfile:r1Snapshot.profile}}
            );
          }}
        }}).then(()=>{{
          process.stdout.write(JSON.stringify({{
            writes,current:_composerRememberedOwnerSnapshot('old-session','default')
          }}));
        }}).catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["writes"][-1]["text"] == "r2"
    assert [write["text"] for write in result["writes"]].count("r1") == 1
    assert result["current"]["text"] == "r2"
    assert result["current"]["revision"] > 1


def test_owner_snapshot_fails_closed_when_authority_is_missing_or_revision_changed():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const S={{session:null,activeProfile:'default',pendingFiles:[]}};
        const $=()=>null;
        {authority}
        const snapshot={{
          session_id:'sid-a',profile:'default',generation:4,revision:2,text:'r2',files:[]
        }};
        const missing=_composerOwnerSnapshotIsCurrent(snapshot);
        _rememberComposerOwnerState('sid-a','default',snapshot,4);
        const exact=_composerOwnerSnapshotIsCurrent(snapshot);
        _rememberComposerOwnerState('sid-a','default',{{
          text:'r3',files:[],revision:3,
        }},4);
        const newer=_composerOwnerSnapshotIsCurrent(snapshot);
        process.stdout.write(JSON.stringify({{missing,exact,newer}}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"missing": False, "exact": True, "newer": False}


def test_foreign_owner_cannot_join_null_source_transition():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const msg={{value:''}};
        const S={{session:null,activeProfile:'beta',pendingFiles:[]}};
        const $=id=>id==='msg'?msg:null;
        const saves=[];
        function _saveComposerDraftNow(sid,text,files,_contId,opts){{
          const profile=(opts&&opts.ownerProfile)||null;
          saves.push({{sid,text,files:[...(files||[])].map(f=>f.name),profile}});
          return Promise.resolve();
        }}
        {authority}
        _rememberComposerOwnerState('owner-a','alpha',{{
          text:'A text',files:[{{name:'a.txt'}}],revision:1,
        }},1);
        const lifecycleA=Object.freeze({{
          producerToken:'voice-a',generation:null,ownerRole:'owner',
          ownerSid:'owner-a',ownerProfile:'alpha',
        }});
        const transitionB=_beginComposerOwnershipTransition(null,'beta');
        _composerSetText('late A','late A',null,lifecycleA);
        _bindComposerOwnershipDestination(transitionB,'owner-b','beta');
        S.session={{session_id:'owner-b',profile:'beta'}};
        _drainComposerOwnershipTransition(transitionB);
        Promise.resolve().then(()=>Promise.resolve()).then(()=>{{
          process.stdout.write(JSON.stringify({{text:msg.value,saves}}));
        }});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["text"] == ""
    assert result["saves"][-1] == {
        "sid": "owner-a", "text": "late A", "files": ["a.txt"], "profile": "alpha"
    }


def test_non_visible_owner_uses_full_remembered_baseline_for_late_file():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const msg={{value:'B text'}};
        const original={{name:'original.txt'}};
        const late={{name:'late.webm'}};
        const S={{session:{{session_id:'owner-b',profile:'beta'}},activeProfile:'beta',pendingFiles:[]}};
        const $=id=>id==='msg'?msg:null;
        const saves=[];
        function _saveComposerDraftNow(sid,text,files,_contId,opts){{
          const profile=(opts&&opts.ownerProfile)||null;
          saves.push({{sid,text,files:[...(files||[])].map(f=>f.name),profile}});
          return Promise.resolve();
        }}
        {authority}
        _rememberComposerOwnerState('owner-a','alpha',{{
          text:'A text',files:[original],revision:4,
        }},2);
        _composerAddFiles([late],'owner-a','raw-a','alpha');
        Promise.resolve().then(()=>Promise.resolve()).then(()=>{{
          process.stdout.write(JSON.stringify({{text:msg.value,saves}}));
        }});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["text"] == "B text"
    assert result["saves"][-1] == {
        "sid": "owner-a",
        "text": "A text",
        "files": ["original.txt", "late.webm"],
        "profile": "alpha",
    }


def test_non_visible_owner_without_authoritative_baseline_fails_closed():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const msg={{value:'visible draft'}};
        const S={{
          session:{{session_id:'visible',profile:'beta'}},activeProfile:'beta',pendingFiles:[]
        }};
        const $=id=>id==='msg'?msg:null;
        const saves=[];
        function _saveComposerDraftNow(sid,text,files,_contId,opts){{
          const profile=(opts&&opts.ownerProfile)||null;
          saves.push({{sid,text,files:files.map(file=>file.name),profile}});
          return Promise.resolve();
        }}
        {authority}
        const late={{name:'late.webm'}};
        _composerAddFiles([late],'forgotten-owner','raw-a','alpha');
        process.stdout.write(JSON.stringify({{
          visibleText:msg.value,
          visibleFiles:S.pendingFiles.map(file=>file.name),
          remembered:_composerRememberedOwnerSnapshot('forgotten-owner','alpha'),
          saves,
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "visibleText": "visible draft",
        "visibleFiles": [],
        "remembered": None,
        "saves": [],
    }


def test_same_session_id_different_profile_is_non_visible_owner():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const msg={{value:'beta text'}};
        const S={{
          session:{{session_id:'shared',profile:'work'}},
          activeProfile:'work',activeProfileIsDefault:true,pendingFiles:[]
        }};
        const $=id=>id==='msg'?msg:null;
        const saves=[];
        function _saveComposerDraftNow(sid,text,files,_contId,opts){{
          const profile=(opts&&opts.ownerProfile)||null;
          saves.push({{sid,text,profile}});return Promise.resolve();
        }}
        {authority}
        _rememberComposerOwnerState('shared','default',{{text:'default text',files:[],revision:1}},1);
        _composerAppendText(' late','shared','default-producer','default');
        Promise.resolve().then(()=>Promise.resolve()).then(()=>{{
          process.stdout.write(JSON.stringify({{text:msg.value,saves}}));
        }});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["text"] == "beta text"
    assert result["saves"][-1] == {
        "sid": "shared", "text": "default text late", "profile": "default"
    }


def test_unresolved_generation_callback_is_dropped_instead_of_using_visible_owner():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const msg={{value:'visible'}};
        const S={{session:{{session_id:'visible',profile:'default'}},activeProfile:'default',pendingFiles:[]}};
        const $=id=>id==='msg'?msg:null;
        {authority}
        const stale=Object.freeze({{
          producerToken:'stale',generation:999,ownerRole:'destination',
          ownerSid:null,ownerProfile:'default',
        }});
        _composerSetText('stale text','stale text',null,stale);
        process.stdout.write(msg.value);
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "visible"


def test_owner_file_references_release_on_clear_and_forget_on_delete():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const S={{session:null,activeProfile:'default',pendingFiles:[]}};
        const $=()=>null;
        {authority}
        const file={{name:'private.bin'}};
        _rememberComposerOwnerState('sid-a','default',{{text:'draft',files:[file],revision:1}},1);
        _rememberComposerSettledOwners(1,{{sourceSid:'sid-a',destinationSid:'sid-b'}});
        _releaseComposerOwnerFiles('sid-a');
        const afterRelease=_composerRememberedOwnerSnapshot('sid-a','default');
        _rememberComposerOwnerState('sid-a','default',{{text:'draft',files:[file],revision:2}},1);
        _forgetComposerOwnerState('sid-a');
        process.stdout.write(JSON.stringify({{
          releasedFiles:afterRelease.files.length,
          ownerExists:!!_composerRememberedOwnerSnapshot('sid-a','default'),
          generationExists:_composerSettledOwnersByGeneration.has(1),
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "releasedFiles": 0, "ownerExists": False, "generationExists": False
    }
    assert "_releaseComposerOwnerFiles(sid)" in _function(
        SESSIONS_JS, "_clearComposerDraft", "\n\nconst SESSION_VIEWED_COUNTS_KEY"
    )
    assert "_forgetComposerOwnerState(sid)" in _function(
        SESSIONS_JS, "deleteSession", "\n\n// ── Project helpers"
    )
    assert "deletedIds.forEach(_forgetComposerOwnerState)" in SESSIONS_JS


def test_all_ordinary_draft_saves_refresh_owner_revision_authority():
    debounced = _function(SESSIONS_JS, "_saveComposerDraft", "\n\nfunction _composerDraftHasPayload")
    immediate = _function(
        SESSIONS_JS, "_saveComposerDraftNow", "\n\n// Restore composer draft from server"
    )
    assert "_syncComposerOwnerStateFromDraft" in debounced
    assert "_syncComposerOwnerStateFromDraft" in immediate


def test_late_lifecycle_a_callback_cannot_join_transition_b():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const msg={{value:'owner A'}};
        const S={{
          session:{{session_id:'owner-a',profile:'default'}},
          activeProfile:'default',pendingFiles:[]
        }};
        const $=id=>id==='msg'?msg:null;
        const saves=[];
        function _saveComposerDraftNow(sid,text,files,_contId,opts){{
          const profile=(opts&&opts.ownerProfile)||null;
          saves.push({{sid,text,files:[...(files||[])],profile}});
          return Promise.resolve();
        }}
        {authority}

        const lifecycleA=_newComposerProducerHandle('voice-a');
        _rememberComposerOwnerState('owner-a','default',{{
          text:'owner A',files:[],revision:0,
        }},0);
        S.session={{session_id:'owner-b',profile:'default'}};
        msg.value='owner B';
        const transitionB=_beginComposerOwnershipTransition('owner-b','default');
        const lifecycleB=_newComposerProducerHandle('voice-b');

        _composerSetText('late A','late A',null,lifecycleA);
        _bindComposerOwnershipDestination(transitionB,'owner-b-new','default');
        S.session={{session_id:'owner-b-new',profile:'default'}};
        msg.value='';
        _drainComposerOwnershipTransition(transitionB);
        _composerSetText('late B','late B',null,lifecycleB);

        Promise.resolve().then(()=>Promise.resolve()).then(()=>{{
          process.stdout.write(JSON.stringify({{text:msg.value,saves}}));
        }});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["text"] == "late B"
    assert result["saves"][-1]["sid"] == "owner-a"
    assert result["saves"][-1]["text"] == "late A"


def test_behavior_harness_uses_fixed_literal_source_only():
    forbidden = "ev" + "al("  # keep the scanner token out of this harness too
    assert forbidden not in Path(__file__).read_text()


def test_programmatic_send_waits_for_new_session_owner_before_capturing_payload():
    start = MESSAGES_JS.index("async function send(){")
    duplicate_guard = MESSAGES_JS.index(
        "if(typeof _sendInProgress!=='undefined'&&_sendInProgress", start
    )
    transition_wait = MESSAGES_JS.index("await _newSessionInFlight", start)
    capture = MESSAGES_JS.index("_sendInProgress = true", start)

    assert duplicate_guard < transition_wait < capture, (
        "a duplicate Voice Mode callback must stop before waiting, while the owning "
        "send must wait for the session transition before capturing payload"
    )


def test_programmatic_send_stops_when_new_session_creation_rejects():
    start = MESSAGES_JS.index("async function send(){")
    wait = MESSAGES_JS.index("await _newSessionInFlight", start)
    capture = MESSAGES_JS.index("_sendInProgress = true", wait)
    boundary = MESSAGES_JS[wait:capture].replace(" ", "")
    assert "catch(_){return;}" in boundary, (
        "a failed New Chat must not let Send continue into the restored old session"
    )


def test_failed_new_session_keeps_old_session_composer_visible():
    result = _run_new_session_harness(fail_create=True)

    assert result["error"] == "create failed"
    assert result["activeSid"] == "old-session"
    assert result["saves"] == [
        {
            "sid": "old-session",
            "text": "draft owned by the old session",
            "files": [
                {"name": "private.pdf", "size": 42, "type": "application/pdf"}
            ],
        }
    ]
    assert result["value"] == "draft owned by the old session"
    assert result["pendingFileNames"] == ["private.pdf"]


def test_failed_new_session_reconciles_file_dropped_during_create_with_visible_tray():
    result = _run_new_session_harness(fail_create=True, late_file=True)

    assert result["error"] == "create failed"
    assert result["activeSid"] == "old-session"
    assert result["pendingFileNames"] == ["private.pdf", "late-audio.webm"]
    assert result["lateFileIdentity"] is True
    assert result["visibleTray"] == ["private.pdf", "late-audio.webm"], (
        "a retained staged file must be visible after New Chat creation aborts"
    )
    assert result["trayRenders"] >= 1
    assert result["sendButtonUpdates"] >= 1
    assert result["autoResizeCalls"] >= 1


def test_profile_switch_settles_dictation_before_saving_every_writable_source():
    switch = _function(PANELS_JS, "switchToProfile", "\n\nfunction openProfileCreate")
    settle = switch.index("window._stopAndSettleComposerDictation()")
    save = switch.index("await _saveComposerDraftNow(")
    cookie_switch = switch.index("await api('/api/profile/switch'")

    assert settle < save < cookie_switch
    assert "if (S.session" in switch
    assert "if (!_openingExistingSidebarSession && S.session" not in switch
    assert "if (sessionInProgress && !_openingExistingSidebarSession" not in switch
    assert "setProfileSwitchComposerPending(true)" in switch
    assert "setProfileSwitchComposerPending(false)" in switch


def test_dictation_settlement_waits_for_server_transcription_completion():
    stop_start = BOOT_JS.index("async function _stopAndSettleComposerDictation()")
    stop_end = BOOT_JS.index("\n  window._stopAndSettleComposerDictation", stop_start)
    stop = BOOT_JS[stop_start:stop_end]
    recorder_start = BOOT_JS.index("recorder.onstop=async()=>")
    recorder_end = BOOT_JS.index("\n      _activeCaptureMode=captureMode", recorder_start)
    recorder = BOOT_JS[recorder_start:recorder_end]

    assert "const settlements=[..._pendingMicSettlements]" in stop, (
        "the switch waits only for the newest recording; an older "
        "transcription can land after the source draft was saved"
    )
    assert "await Promise.all(settlements)" in stop
    assert "_pendingMicSettlements.add(promise)" in BOOT_JS, (
        "each capture's settlement must be tracked until it resolves"
    )
    assert "window._micPendingSend=false" not in stop
    switch = _function(PANELS_JS, "switchToProfile", "\n\nfunction openProfileCreate")
    assert "Promise.race([" in switch
    assert "setTimeout(" in switch
    assert ",10000)" in switch
    assert recorder.index("await _transcribeBlob(") < recorder.index(
        "settle()", recorder.index("await _transcribeBlob(")
    )


def test_profile_switch_suspends_voice_mode_before_saving_the_draft():
    """Voice Mode keeps writing the composer while the switch awaits the draft
    save. It must stop before the snapshot, and stopping it must not clear the
    words that snapshot is about to persist."""
    switch = _function(PANELS_JS, "switchToProfile", "\n\nfunction openProfileCreate")
    suspend = switch.index("window._voiceModeSuspendForContextSwitch()")
    settle = switch.index("window._stopAndSettleComposerDictation()")
    save = switch.index("await _saveComposerDraftNow(")
    assert suspend < settle < save, (
        "Voice Mode must be suspended before the dictation settle and the "
        "source draft snapshot"
    )
    suspend_body = _function(
        BOOT_JS, "_suspendForContextSwitch", "\n\n  modeBtn.onclick=()=>{"
    )
    assert "_composerSetText" not in suspend_body, (
        "the context-switch suspend must keep the dictated text; the full "
        "deactivate path clears the textarea"
    )
    assert "_recognition.abort()" in suspend_body
    assert "window._voiceModeSuspendForContextSwitch=_suspendForContextSwitch" in BOOT_JS


def test_voice_mode_completion_hook_survives_suspend_and_reactivation():
    """A context switch only suspends recognition; it must not strip the
    response-completion hook. Otherwise enabling Voice Mode afterwards leaves
    the next reply in 'thinking' with no listen restart."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = BOOT_JS.index("const _origAutoRead=")
    end = BOOT_JS.index("  function _activate(){", start)
    hook_install = BOOT_JS[start:end]
    activate = _function(BOOT_JS, "_activate", "\n\n  function _deactivate")
    deactivate = _function(
        BOOT_JS, "_deactivate", "\n\n  // A profile/chat switch persists"
    )
    suspend = _function(
        BOOT_JS, "_suspendForContextSwitch", "\n\n  modeBtn.onclick=()=>{"
    )

    # Static guards: the suspend path must keep the hook, and activation must
    # reinstall it defensively.
    assert "_origAutoRead" not in suspend, (
        "the context-switch suspend must not restore the original "
        "autoReadLastAssistant; the completion hook has to stay installed"
    )
    assert "_installAutoReadHook()" in suspend
    assert "_installAutoReadHook()" in activate

    script = textwrap.dedent(
        f"""
        global.window={{}};
        let _voiceModeActive=false;
        let _voiceModeState='idle';
        let _voiceModeThinkingSid=null;
        let _browserTtsSuppressNextErrorRearm=false;
        let _recognition=null;
        let _silenceTimer=null;
        const _voiceComposerProducerToken={{producerToken:'voice'}};
        const ta={{value:''}};
        const modeBtn={{classList:{{add(){{}},remove(){{}}}},onclick:null}};
        const bar={{style:{{}}}};
        const S={{busy:false,session:{{session_id:'s'}}}};
        let baseReads=0,speaks=0,listens=0;
        function autoReadLastAssistant(){{baseReads++;}}
        function _speakResponse(){{speaks++;}}
        function _micOriginNeedsSecureContext(){{return false;}}
        function _startListening(){{listens++;_voiceModeState='listening';}}
        function _setState(value){{_voiceModeState=value;}}
        function showToast(){{}}
        function t(value){{return value;}}
        function _setButtonTooltip(){{}}
        function _clearBrowserTtsRecovery(){{}}
        function _clearVoiceMicRearm(){{}}
        function stopTTS(){{}}
        function _composerSetText(){{}}
        function autoResize(){{}}
        function _voiceModeSend(){{}}
        {hook_install}
        {activate}
        {deactivate}
        {suspend}
        _activate();
        const listensOnActivate=listens;
        _suspendForContextSwitch();
        const afterSuspend=window.autoReadLastAssistant;
        window.autoReadLastAssistant();
        const baseAfterSuspend=baseReads;
        _activate();
        _voiceModeState='thinking';
        window.autoReadLastAssistant();
        process.stdout.write(JSON.stringify({{
          listensOnActivate,
          afterSuspendIsBase:afterSuspend===autoReadLastAssistant,
          baseAfterSuspend,
          speaks,
          speaksCalledBase:baseReads,
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "listensOnActivate": 1,
        "afterSuspendIsBase": False,
        "baseAfterSuspend": 1,
        "speaks": 1,
        "speaksCalledBase": 1,
    }


@pytest.mark.parametrize("reject_replacement", [False, True])
def test_profile_switch_restores_send_state_and_prior_focus(reject_replacement):
    result = _run_profile_switch_settlement_harness(
        reject_pending=False, reject_replacement=reject_replacement
    )

    assert result["msgDisabled"] is False
    assert result["sendButtonUpdates"] == 1
    assert result["focusEvents"] == ["msg"]


def test_failed_new_session_requeues_drained_item_at_front_without_restamping():
    start = UI_JS.index("function setBusy(v){")
    end = UI_JS.index("\n\n// ── Queue chip display", start)
    settle = UI_JS[start:end]

    # Five requeue paths: session switched away, session-owner handoff, send
    # still in flight, profile switch holding the composer lock, and newer
    # composer content during the settle window.
    assert settle.count("_getSessionQueue(sid,true).unshift(next)") == 5
    assert "queueSessionMessage(sid,next)" not in settle
    assert settle.count("_persistSessionQueueStorage(sid,_getSessionQueue(sid,false))") == 5


def test_late_server_transcription_updates_source_owner_not_visible_destination():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    owner_start = BOOT_JS.index("function _composerProducerOwnerState(")
    owner_end = BOOT_JS.index("\n\n(function(){", owner_start)
    mic_start = BOOT_JS.index("function _micProducerIsCurrent(")
    mic_end = BOOT_JS.index("\n\n  function _isServerSttUnavailable", mic_start)
    mic_helpers = BOOT_JS[owner_start:owner_end] + "\n" + BOOT_JS[mic_start:mic_end]
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const msg={{value:'original draft'}};
        const ta=msg;
        const S={{
          session:{{session_id:'source',profile:'default'}},activeProfile:'default',
          pendingFiles:[]
        }};
        const $=id=>id==='msg'?msg:null;
        const saves=[];
        function _saveComposerDraftNow(sid,text,files,_contId,opts){{
          const profile=(opts&&opts.ownerProfile)||null;
          saves.push({{sid,text,files:[...(files||[])],profile}});
          return Promise.resolve();
        }}
        {authority}
        _rememberComposerOwnerState('source','default',{{
          text:'original draft',files:[],revision:0
        }},1);
        S.session={{session_id:'destination',profile:'default'}};
        msg.value='destination private draft';
        const handle=Object.freeze({{
          producerToken:'mic:1',generation:null,ownerRole:'owner',
          ownerSid:'source',ownerProfile:'default'
        }});
        let _micComposerProducerToken=handle;
        let _dictationAppend=true;
        let _prefix='original draft';
        const window={{_micPendingSend:false}};
        let resizes=0,sends=0;
        function autoResize(){{resizes++;}}
        function send(){{sends++;}}
        function renderTray(){{}}
        function showToast(){{}}
        function t(value){{return value;}}
        class File{{}}
        {mic_helpers}
        _commitTranscript('spoken addition','original draft',handle);
        const source=_composerRememberedOwnerSnapshot('source','default');
        process.stdout.write(JSON.stringify({{
          visible:msg.value,source:source&&source.text,resizes,sends,saves
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["visible"] == "destination private draft"
    assert result["source"] == "original draft spoken addition"
    assert result["resizes"] == 0
    assert result["sends"] == 0
    assert result["saves"][-1]["sid"] == "source"
    assert result["saves"][-1]["text"] == "original draft spoken addition"


def test_late_raw_audio_attaches_to_owner_without_sending_visible_draft():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = BOOT_JS.index("async function _sendRawAudio(")
    end = BOOT_JS.index("\n\n  function _commitTranscript", start)
    send_raw = BOOT_JS[start:end]
    script = textwrap.dedent(
        f"""
        const handle={{producerToken:'mic:source'}};
        let _micComposerProducerToken=handle;
        let _composerOwnershipTransition=null;
        const ta={{value:'destination private draft'}};
        const S={{pendingFiles:[]}};
        const window={{_micPendingSend:true}};
        let sends=0,attachments=0,toasts=0;
        class File{{constructor(_parts,name,options){{this.name=name;this.type=options.type;}}}}
        function _micProducerIsCurrent(value){{return value===handle;}}
        function _composerProducerOwnerState(){{
          return {{sid:'source',profile:'default',text:'source draft',visible:false}};
        }}
        function _composerAddFiles(_files,_sid,value){{if(value===handle)attachments++;}}
        function renderTray(){{}}
        function send(){{sends++;}}
        function showToast(){{toasts++;}}
        function t(value){{return value;}}
        {send_raw}
        _sendRawAudio({{type:'audio/webm'}},handle).then(()=>{{
          process.stdout.write(JSON.stringify({{
            sends,attachments,toasts,pendingSend:window._micPendingSend,
            visible:ta.value,
          }}));
        }});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "sends": 0, "attachments": 1, "toasts": 0,
        "pendingSend": False, "visible": "destination private draft",
    }


def test_late_voice_mode_completion_retires_before_reading_destination_draft():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    voice_send = _voice_send_block()
    script = textwrap.dedent(
        f"""
        const ta={{value:'destination private draft'}};
        const oldHandle={{producerToken:'voice:old'}};
        let _voiceComposerProducerToken=oldHandle;
        let _voiceModeActive=true;
        let _voiceModeState='listening';
        let _voiceModeThinkingSid=null;
        let _recognition={{abort(){{}}}};
        var _newSessionInFlight=null;
        const S={{session:{{session_id:'destination'}}}};
        let sends=0,restarts=0;
        function send(){{sends++;}}
        function _startListening(){{restarts++;_voiceModeState='listening';}}
        function _setState(value){{_voiceModeState=value;}}
        function _composerPendingText(){{return '';}}
        function _newSessionResultWasSuperseded(){{return false;}}
        function _composerSetText(){{}}
        function _composerProducerOwnerState(handle){{
          return handle===oldHandle
            ? {{sid:'source',profile:'default',text:'spoken prompt',visible:false}}
            : null;
        }}
        {voice_send}
        _voiceModeSend();
        process.stdout.write(JSON.stringify({{sends,restarts,state:_voiceModeState}}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "sends": 0, "restarts": 1, "state": "listening"
    }


def test_voice_mode_retires_pending_send_when_new_session_rejects():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    voice_send = _voice_send_block()
    script = textwrap.dedent(
        f"""
        const handle={{producerToken:'voice:source',generation:1,ownerRole:'destination'}};
        let _voiceComposerProducerToken=handle;
        let _voiceModeActive=true;
        let _voiceModeState='listening';
        let _voiceModeThinkingSid=null;
        let _recognition={{abort(){{}}}};
        let rejectCreation;
        var _newSessionInFlight=new Promise((_resolve,reject)=>{{rejectCreation=reject;}});
        const S={{session:{{session_id:'source'}}}};
        let sends=0,restarts=0;
        function send(){{sends++;}}
        function _startListening(){{restarts++;_voiceModeState='listening';}}
        function _setState(value){{_voiceModeState=value;}}
        function _composerPendingText(){{return 'spoken prompt';}}
        function _newSessionResultWasSuperseded(){{return false;}}
        function _composerSetText(){{}}
        function _composerProducerOwnerState(){{
          return {{sid:null,profile:'default',text:'spoken prompt',visible:false}};
        }}
        {voice_send}
        _voiceModeSend();
        rejectCreation(new Error('create failed'));
        setTimeout(()=>process.stdout.write(JSON.stringify({{
          sends,restarts,state:_voiceModeState,thinking:_voiceModeThinkingSid,
        }})),0);
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "sends": 0, "restarts": 1, "state": "listening", "thinking": None,
    }


def test_failed_new_session_resumes_queue_after_clearing_inflight_guard():
    new_session = _new_session_function()
    clear = new_session.index("_newSessionInFlight=null")
    resume = new_session.index("\n        setBusy(false);", clear)

    assert clear < resume
    boundary = new_session[clear:resume]
    assert "focusRestoredComposerAfterAbort" in boundary
    assert "_composerOwnerIsVisible" in boundary
    assert "!S.busy" in boundary


def test_queue_drain_does_not_replace_a_restored_unsent_composer():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = UI_JS.index("function setBusy(v){")
    end = UI_JS.index("\n\n// ── Queue chip display", start)
    set_busy = UI_JS[start:end]
    script = textwrap.dedent(
        f"""
        const msg={{value:'restored source draft'}};
        const S={{busy:true,session:{{session_id:'source'}},pendingFiles:[]}};
        let _queueDrainSid='source';
        let shifts=0;
        function $(id){{return id==='msg'?msg:null;}}
        function updateSendBtn(){{}}
        function setStatus(){{}}
        function setComposerStatus(){{}}
        function updateQueueBadge(){{}}
        function shiftQueuedSessionMessage(){{shifts++;return {{text:'queued turn'}};}}
        {set_busy}
        setBusy(false);
        process.stdout.write(JSON.stringify({{shifts,text:msg.value,drainSid:_queueDrainSid}}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "shifts": 0, "text": "restored source draft", "drainSid": None,
    }


def test_queue_drain_resumes_once_after_restored_composer_is_cleared():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = UI_JS.index("function setBusy(v){")
    end = UI_JS.index("\n\n// ── Queue chip display", start)
    queue_settlement = UI_JS[start:end]
    script = textwrap.dedent(
        f"""
        const msg={{value:'restored source draft'}};
        const S={{busy:true,session:{{session_id:'source'}},pendingFiles:[]}};
        let _queueDrainSid='source';
        const queued=[{{text:'queued turn'}}];
        let shifts=0,sends=0,timers=[];
        function $(id){{return id==='msg'?msg:null;}}
        function updateSendBtn(){{}}
        function setStatus(){{}}
        function setComposerStatus(){{}}
        function updateQueueBadge(){{}}
        function _getSessionQueue(){{return queued;}}
        function _persistSessionQueueStorage(){{}}
        function shiftQueuedSessionMessage(){{shifts++;return queued.shift()||null;}}
        function setTimeout(fn){{timers.push(fn);}}
        function _composerSetText(text){{msg.value=text;}}
        function _composerReplaceFiles(files){{S.pendingFiles=files;}}
        function autoResize(){{}}
        function renderTray(){{}}
        function send(){{sends++;S.busy=true;}}
        {queue_settlement}
        setBusy(false);
        msg.value='';
        _resumeQueuedSessionMessageIfComposerEmpty();
        _resumeQueuedSessionMessageIfComposerEmpty();
        const scheduled=timers.length;
        timers.shift()();
        process.stdout.write(JSON.stringify({{shifts,sends,scheduled,text:msg.value}}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "shifts": 1, "sends": 1, "scheduled": 1, "text": "queued turn",
    }


def test_queue_resume_is_wired_to_text_and_attachment_clearing():
    input_listener = BOOT_JS[BOOT_JS.index("$('msg').addEventListener('input',()=>{"):]
    input_listener = input_listener[:input_listener.index("\n});")]
    assert "_resumeQueuedSessionMessageIfComposerEmpty()" in input_listener

    tray = _function(UI_JS, "renderTray", "\nfunction _uploadTooLargeMessage")
    remove = tray[tray.index("chip.querySelector('button').onclick"):]
    assert remove.index("_composerRemoveFile(") < remove.index(
        "_resumeQueuedSessionMessageIfComposerEmpty()"
    )


def test_queue_drain_requeues_if_user_types_during_settle_window():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = UI_JS.index("function setBusy(v){")
    end = UI_JS.index("\n\n// ── Queue chip display", start)
    queue_settlement = UI_JS[start:end]
    script = textwrap.dedent(
        f"""
        const msg={{value:''}};
        const S={{busy:false,session:{{session_id:'source'}},pendingFiles:[]}};
        let _queueDrainSid='source';
        const queued=[{{text:'queued turn'}}];
        let sends=0,timers=[];
        function $(id){{return id==='msg'?msg:null;}}
        function updateSendBtn(){{}}
        function setStatus(){{}}
        function setComposerStatus(){{}}
        function updateQueueBadge(){{}}
        function _getSessionQueue(){{return queued;}}
        function _persistSessionQueueStorage(){{}}
        function shiftQueuedSessionMessage(){{return queued.shift()||null;}}
        function setTimeout(fn){{timers.push(fn);}}
        function _composerSetText(text){{msg.value=text;}}
        function _composerReplaceFiles(files){{S.pendingFiles=files;}}
        function autoResize(){{}}
        function renderTray(){{}}
        function send(){{sends++;}}
        {queue_settlement}
        setBusy(false);
        msg.value='newer draft';
        timers.shift()();
        process.stdout.write(JSON.stringify({{sends,text:msg.value,queue:queued.map(x=>x.text)}}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "sends": 0, "text": "newer draft", "queue": ["queued turn"],
    }


def test_queue_resume_stays_paused_for_unsent_context_cards():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = UI_JS.index("function setBusy(v){")
    end = UI_JS.index("\n\n// ── Queue chip display", start)
    queue_settlement = UI_JS[start:end]
    script = textwrap.dedent(
        f"""
        const msg={{value:''}};
        const S={{busy:false,session:{{session_id:'source'}},pendingFiles:[]}};
        const window={{_hasPendingSelections:()=>true}};
        let _queueDrainSid='source',_sendInProgress=false;
        const queued=[{{text:'queued turn'}}];
        let shifts=0,sends=0,timers=[];
        function $(id){{return id==='msg'?msg:null;}}
        function _composerHasContent(){{
          return !!(msg.value.trim()||S.pendingFiles.length||window._hasPendingSelections());
        }}
        function updateSendBtn(){{}}
        function setStatus(){{}}
        function setComposerStatus(){{}}
        function updateQueueBadge(){{}}
        function _getSessionQueue(){{return queued;}}
        function _persistSessionQueueStorage(){{}}
        function shiftQueuedSessionMessage(){{shifts++;return queued.shift()||null;}}
        function setTimeout(fn){{timers.push(fn);}}
        function send(){{sends++;}}
        {queue_settlement}
        _resumeQueuedSessionMessageIfComposerEmpty();
        process.stdout.write(JSON.stringify({{shifts,sends,timers:timers.length,queue:queued.length}}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "shifts": 0, "sends": 0, "timers": 0, "queue": 1,
    }


def test_queue_drain_requeues_if_file_upload_starts_during_settle_window():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = UI_JS.index("function setBusy(v){")
    end = UI_JS.index("\n\n// ── Queue chip display", start)
    queue_settlement = UI_JS[start:end]
    script = textwrap.dedent(
        f"""
        const msg={{value:''}};
        const S={{busy:false,session:{{session_id:'source'}},pendingFiles:[]}};
        let _queueDrainSid='source',_sendInProgress=false;
        const queued=[{{text:'queued turn'}},{{text:'second turn'}}];
        let sends=0,timers=[];
        function $(id){{return id==='msg'?msg:null;}}
        function _composerHasContent(){{return false;}}
        function updateSendBtn(){{}}
        function setStatus(){{}}
        function setComposerStatus(){{}}
        function updateQueueBadge(){{}}
        function _getSessionQueue(){{return queued;}}
        function _persistSessionQueueStorage(){{}}
        function shiftQueuedSessionMessage(){{return queued.shift()||null;}}
        function setTimeout(fn){{timers.push(fn);}}
        function send(){{sends++;}}
        {queue_settlement}
        setBusy(false);
        _sendInProgress=true;
        timers.shift()();
        process.stdout.write(JSON.stringify({{sends,queue:queued.map(x=>x.text)}}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "sends": 0, "queue": ["queued turn", "second turn"],
    }


def test_queue_drain_pauses_while_profile_switch_lock_is_held():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = UI_JS.index("function setBusy(v){")
    end = UI_JS.index("\n\n// ── Queue chip display", start)
    queue_settlement = UI_JS[start:end]
    script = textwrap.dedent(
        f"""
        const msg={{value:'',_composerDisabledReasons:new Set(['profile-switch'])}};
        const S={{busy:false,session:{{session_id:'source'}},pendingFiles:[]}};
        let _queueDrainSid='source';
        const queued=[{{text:'queued turn'}}];
        let shifts=0,sends=0,timers=[];
        function $(id){{return id==='msg'?msg:null;}}
        function _composerHasContent(){{return false;}}
        function updateSendBtn(){{}}
        function setStatus(){{}}
        function setComposerStatus(){{}}
        function updateQueueBadge(){{}}
        function _getSessionQueue(){{return queued;}}
        function _persistSessionQueueStorage(){{}}
        function shiftQueuedSessionMessage(){{shifts++;return queued.shift()||null;}}
        function setTimeout(fn){{timers.push(fn);}}
        function _composerSetText(text){{msg.value=text;}}
        function _composerReplaceFiles(files){{S.pendingFiles=files;}}
        function autoResize(){{}}
        function renderTray(){{}}
        function send(){{sends++;}}
        {queue_settlement}
        _resumeQueuedSessionMessageIfComposerEmpty();
        setBusy(false);
        const whileLocked={{shifts,sends,timers:timers.length,queue:queued.length}};
        delete msg._composerDisabledReasons;
        _resumeQueuedSessionMessageIfComposerEmpty();
        const scheduled=timers.length;
        timers.shift()();
        process.stdout.write(JSON.stringify({{
          whileLocked,scheduled,shifts,sends,queue:queued.length
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "whileLocked": {"shifts": 0, "sends": 0, "timers": 0, "queue": 1},
        "scheduled": 1,
        "shifts": 1,
        "sends": 1,
        "queue": 0,
    }


def test_queue_drain_stays_paused_when_session_and_profile_disagree():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = UI_JS.index("function setBusy(v){")
    end = UI_JS.index("\n\n// ── Queue chip display", start)
    queue_settlement = UI_JS[start:end]
    script = textwrap.dedent(
        f"""
        const msg={{value:''}};
        const S={{
          busy:false,
          session:{{session_id:'source',profile:'source-profile'}},
          activeProfile:'target-profile',pendingFiles:[]
        }};
        let _queueDrainSid='source';
        const queued=[{{text:'queued turn'}}];
        let shifts=0,sends=0,timers=[];
        function $(id){{return id==='msg'?msg:null;}}
        function _composerHasContent(){{return false;}}
        function updateSendBtn(){{}}
        function setStatus(){{}}
        function setComposerStatus(){{}}
        function updateQueueBadge(){{}}
        function _getSessionQueue(){{return queued;}}
        function _persistSessionQueueStorage(){{}}
        function shiftQueuedSessionMessage(){{shifts++;return queued.shift()||null;}}
        function setTimeout(fn){{timers.push(fn);}}
        function _composerSetText(text){{msg.value=text;}}
        function _composerReplaceFiles(files){{S.pendingFiles=files;}}
        function autoResize(){{}}
        function renderTray(){{}}
        function send(){{sends++;}}
        {queue_settlement}
        _resumeQueuedSessionMessageIfComposerEmpty();
        const whileApart={{shifts,sends,timers:timers.length,queue:queued.length}};
        S.activeProfile='source-profile';
        _resumeQueuedSessionMessageIfComposerEmpty();
        const scheduled=timers.length;
        timers.shift()();
        process.stdout.write(JSON.stringify({{
          whileApart,scheduled,shifts,sends,queue:queued.length
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "whileApart": {"shifts": 0, "sends": 0, "timers": 0, "queue": 1},
        "scheduled": 1,
        "shifts": 1,
        "sends": 1,
        "queue": 0,
    }
    # The mismatch guard is what keeps a failed rollback from draining the
    # source queue under the committed target profile.
    assert "function _queueDrainBlockedByProfileMismatch()" in UI_JS


def test_queue_drain_uses_root_alias_when_comparing_profiles():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    match_helper = _function(
        SESSIONS_JS, "_profileMatchesActiveProfile", "\n\nfunction _sessionEventProfilesMatch"
    )
    start = UI_JS.index("function setBusy(v){")
    end = UI_JS.index("\n\n// ── Queue chip display", start)
    queue_settlement = UI_JS[start:end]
    script = textwrap.dedent(
        f"""
        const msg={{value:''}};
        const S={{
          busy:false,
          session:{{session_id:'source',profile:'default'}},
          activeProfile:'renamed-root',activeProfileIsDefault:true,pendingFiles:[]
        }};
        function $(id){{return id==='msg'?msg:null;}}
        {match_helper}
        {queue_settlement}
        const renamedRootBlocked=_queueDrainBlockedByProfileMismatch();
        S.session.profile='other-profile';
        const otherProfileBlocked=_queueDrainBlockedByProfileMismatch();
        S.session.profile='default';
        S.activeProfileIsDefault=false;
        const staleDefaultBlocked=_queueDrainBlockedByProfileMismatch();
        process.stdout.write(JSON.stringify({{
          renamedRootBlocked,otherProfileBlocked,staleDefaultBlocked
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        # 'default' and a renamed root are the same profile: keep draining.
        "renamedRootBlocked": False,
        # A genuinely different profile still pauses the queue.
        "otherProfileBlocked": True,
        # A literal 'default' session is only the root while the root flag says so.
        "staleDefaultBlocked": True,
    }


def test_queue_drain_requeues_if_profile_switch_starts_during_settle_window():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = UI_JS.index("function setBusy(v){")
    end = UI_JS.index("\n\n// ── Queue chip display", start)
    queue_settlement = UI_JS[start:end]
    script = textwrap.dedent(
        f"""
        const msg={{value:''}};
        const S={{busy:false,session:{{session_id:'source'}},pendingFiles:[]}};
        let _queueDrainSid='source';
        const queued=[{{text:'queued turn'}}];
        let sends=0,timers=[];
        function $(id){{return id==='msg'?msg:null;}}
        function _composerHasContent(){{return false;}}
        function updateSendBtn(){{}}
        function setStatus(){{}}
        function setComposerStatus(){{}}
        function updateQueueBadge(){{}}
        function _getSessionQueue(){{return queued;}}
        function _persistSessionQueueStorage(){{}}
        function shiftQueuedSessionMessage(){{return queued.shift()||null;}}
        function setTimeout(fn){{timers.push(fn);}}
        function _composerSetText(text){{msg.value=text;}}
        function _composerReplaceFiles(files){{S.pendingFiles=files;}}
        function autoResize(){{}}
        function renderTray(){{}}
        function send(){{sends++;}}
        {queue_settlement}
        setBusy(false);
        msg._composerDisabledReasons=new Set(['profile-switch']);
        timers.shift()();
        process.stdout.write(JSON.stringify({{sends,queue:queued.map(x=>x.text)}}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "sends": 0, "queue": ["queued turn"],
    }


def test_profile_switch_releases_composer_lock_before_resuming_queue():
    switch = _function(PANELS_JS, "switchToProfile", "\n\nfunction openProfileCreate")
    unlock = switch.index("setProfileSwitchComposerPending(false);")
    button = switch.index("updateSendBtn();", unlock)
    resume = switch.index("_resumeQueuedSessionMessageIfComposerEmpty();", button)
    assert unlock < button < resume
    # The pause must key off the same lock the switch releases, so a queued
    # prompt cannot start while the source draft save or profile POST is pending.
    assert "msg._composerDisabledReasons" in UI_JS
    assert ".has('profile-switch')" in UI_JS


def test_new_profile_switch_copy_uses_english_locale_fallback():
    assert I18N_JS.count(
        "profile_switch_dictation_pending: 'Dictation is still finishing — "
        "try the profile switch again in a moment.'"
    ) == 1
    assert I18N_JS.count(
        "composer_disabled_profile_switch: 'Switching profile…'"
    ) == 1


def test_removing_last_context_card_rechecks_paused_queue():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    remove_context = _function(
        MESSAGES_JS, "_removeNamedContextBlock", "\n\nfunction _clearPendingSelections"
    )
    script = textwrap.dedent(
        f"""
        let _pendingSelections=[{{id:'ctx-1'}}];
        let _selectionIdCounter=1;
        let renders=0,resumes=0;
        function _renderSelectionChips(){{renders++;}}
        function _resumeQueuedSessionMessageIfComposerEmpty(){{resumes++;}}
        {remove_context}
        _removeNamedContextBlock('ctx-1');
        process.stdout.write(JSON.stringify({{
          remaining:_pendingSelections.length,counter:_selectionIdCounter,renders,resumes
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "remaining": 0, "counter": 0, "renders": 1, "resumes": 1,
    }


def test_send_finally_releases_guard_before_resuming_owned_queue():
    send = _function(MESSAGES_JS, "send", "\n\nasync function startRegeneration")
    capture = send.index("const _completedSendSid=_sendLockSid;")
    release = send.index("_sendInProgress=false;", capture)
    clear_owner = send.index("_sendInProgressSid=null;", release)
    owner_guard = send.index("S.session.session_id===_completedSendSid", clear_owner)
    resume = send.index("_resumeQueuedSessionMessageIfComposerEmpty();", owner_guard)

    # #9498: the lock stays unbound until its chat is known (_sendLockSid). If
    # it were bound to the on-screen chat here, that same chat's own start would
    # read as another chat's pending lock and every send would queue instead of
    # post.
    assert "_sendInProgressSid=S.session&&S.session.session_id||null;" not in send
    assert "_sendLockSid=activeSid;" in send
    assert capture < release < clear_owner < owner_guard < resume


def test_profile_switch_settlement_timeout_aborts_with_visible_error():
    switch = _function(PANELS_JS, "switchToProfile", "\n\nfunction openProfileCreate")
    settle = switch.index("window._stopAndSettleComposerDictation()")
    guard = switch.index("_sendInProgress&&!_sendInProgressAtSettle")
    save = switch.index("await _saveComposerDraftNow(")
    cookie_switch = switch.index("await api('/api/profile/switch'")

    assert "reject(new Error(t('profile_switch_dictation_pending')))" in switch
    # The bound must surface a visible error instead of silently resolving, and it
    # must fire before the draft snapshot and the cookie change so a late
    # transcription can never write under the new profile.
    assert switch.index("_sendInProgressAtSettle") < settle < guard < save < cookie_switch


def test_dictation_owned_send_during_settlement_blocks_the_profile_switch():
    result = _run_profile_switch_settlement_harness(
        reject_pending=False, send_during_settle=True,
    )

    assert result["switched"] is False
    assert result["apiCalls"] == []
    assert result["activeProfile"] == "default"
    assert result["newSessionCalls"] == 0
    assert any(
        "profile_switch_dictation_pending" in toast for toast in result["toasts"]
    ), result["toasts"]
    assert result["msgDisabled"] is False
    assert result["focusEvents"] == ["msg"]


def test_profile_switch_release_does_not_steal_focus_from_another_input():
    result = _run_profile_switch_settlement_harness(
        reject_pending=False, focus_moved_elsewhere=True,
    )

    assert result["switched"] is True
    assert result["focusEvents"] == []


def test_superseded_append_transcript_still_updates_its_own_owner():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = BOOT_JS.index("function _micProducerIsCurrent(")
    end = BOOT_JS.index("\n\n  function _isServerSttUnavailable", start)
    helpers = BOOT_JS[start:end]
    script = textwrap.dedent(
        f"""
        const handleA={{producerToken:'A'}};
        const handleB={{producerToken:'B'}};
        let _micComposerProducerToken=handleB;
        let _dictationAppend=true;
        let _prefix='B prefix';
        const ta={{value:'destination draft'}};
        const S={{pendingFiles:[]}};
        const window={{_micPendingSend:true}};
        let sends=0,resizes=0;
        const routed=[];
        function renderTray(){{}}
        function send(){{sends++;}}
        function autoResize(){{resizes++;}}
        function showToast(){{}}
        function t(value){{return value;}}
        class File{{constructor(_parts,name,options){{this.name=name;this.type=options.type;}}}}
        function _composerAddFiles(){{}}
        function _composerSetText(value,transition,_sid,handle){{
          routed.push({{value,transition,handle}});
        }}
        function _composerProducerOwnerState(handle){{
          return handle===handleA
            ? {{sid:'source',profile:'default',text:'original draft',visible:false}}
            : {{sid:'destination',profile:'default',text:ta.value,visible:true}};
        }}
        {helpers}
        _commitTranscript('spoken addition','original draft',handleA);
        const appended=routed.slice();
        routed.length=0;
        _dictationAppend=false;
        _commitTranscript('replace-mode late text','original draft',handleA);
        process.stdout.write(JSON.stringify({{
          appended,replaceMode:routed,sends,resizes,pendingSend:window._micPendingSend,
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    result = json.loads(proc.stdout)

    assert result["appended"] == [{
        "value": "original draft spoken addition",
        "transition": "spoken addition",
        "handle": {"producerToken": "A"},
    }]
    # Replace mode stays current-producer only: a superseded recording is dropped.
    assert result["replaceMode"] == []
    # A superseded producer must not consume the visible composer's pending send.
    assert result["sends"] == 0
    assert result["pendingSend"] is True


def test_dictation_end_without_final_text_keeps_the_owner_snapshot():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = BOOT_JS.index("function _ensureSpeechRecognition(")
    end = BOOT_JS.index("\n\n  if(!_forceMediaRecorder)", start)
    ensure_speech = BOOT_JS[start:end]
    script = textwrap.dedent(
        f"""
        class FakeSpeechRecognition {{ start(){{}} }}
        const SpeechRecognition=FakeSpeechRecognition;
        let recognition=null;
        let _micComposerProducerToken='initial';
        let _prefix='original draft';
        let _finalText='';
        let _micRestartCount=0;
        const _micMaxRestarts=20;
        let _speechStopRequested=true;
        let _isRecording=true;
        let _activeCaptureMode='speech';
        const window={{_micActive:true,_micPendingSend:true}};
        const ta={{value:'destination private draft'}};
        const calls=[];
        let resizes=0,recordingStops=0,ownerResolved=true;
        function _micDictationContinuous(){{return false;}}
        function _micShouldRestartDictation(){{return false;}}
        function _releaseMicWakeLock(){{return Promise.resolve();}}
        function _setRecording(){{recordingStops++;}}
        function _applyDeferredServerSttFlip(){{}}
        function _micToastKeyForRecognitionError(){{return null;}}
        function showToast(){{}}
        function t(value){{return value;}}
        let sends=0;
        function send(){{sends++;}}
        function autoResize(){{resizes++;}}
        function _micProducerIsCurrent(){{return true;}}
        function _composerProducerOwnerState(){{
          return ownerResolved
            ? {{sid:'source',profile:'default',text:'original draft',visible:false}}
            : null;
        }}
        function _composerSetText(value,transition,_owner,handle){{
          calls.push({{value,transition,handle}});
        }}
        {ensure_speech}

        const handle={{producerToken:'A'}};
        recognition=_ensureSpeechRecognition(handle);
        recognition.onstart();
        recognition.onend();
        const resolvedCalls=calls.slice();
        calls.length=0;
        ownerResolved=false;
        _speechStopRequested=true;
        _isRecording=true;
        recognition=_ensureSpeechRecognition(handle);
        recognition.onstart();
        recognition.onend();
        process.stdout.write(JSON.stringify({{
          resolvedCalls,droppedCalls:calls,visible:ta.value,resizes,recordingStops,sends,
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    result = json.loads(proc.stdout)

    # The dictation wrote its own owner's snapshot, never the destination draft the
    # visible composer now shows.
    assert result["resolvedCalls"] == [{
        "value": "original draft",
        "transition": "original draft",
        "handle": {"producerToken": "A"},
    }]
    # An unresolvable owner skips the text mutation but still finishes cleanup.
    assert result["droppedCalls"] == []
    assert result["recordingStops"] == 2
    assert result["visible"] == "destination private draft"
    assert result["resizes"] == 1
    assert result["sends"] == 0


def _run_queued_file_action_supersession_harness(
    entry: str, *, supersede: bool = True
) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    calls = {
        "promptNewFile": "promptNewFile('.')",
        "promptNewFolder": "promptNewFolder('.')",
    }
    script = textwrap.dedent(
        f"""
        {_wait_for_new_session_navigation_function()}
        {_blank_page_mint_function(entry)}
        let newSessionCalls=0;const apiCalls=[];let prompts=0;let toasts=0;
        const S={{session:null,messages:[],activeProfile:'default',_profileDefaultWorkspace:'/workspace-a',currentDir:'.',_dirCache:{{}},busy:false}};
        const $=()=>null;
        function api(path,options){{apiCalls.push(path);return Promise.resolve({{}});}}
        function showPromptDialog(){{prompts+=1;return Promise.resolve('created-item');}}
        function showConfirmDialog(){{return Promise.resolve(false);}}
        function showToast(){{toasts+=1;}} function setStatus(){{}} function t(k){{return k;}}
        function _workspacePathIsReadOnly(){{return false;}}
        function _workspaceCreateTargetLabel(v){{return v;}}
        function _workspaceJoinTargetPath(d,n){{return d==='.'?n:`${{d}}/${{n}}`;}}
        function loadDir(){{return Promise.resolve(true);}} function openFile(){{}}
        async function newSession(){{newSessionCalls+=1;S.session={{session_id:'minted',profile:'default',workspace:'/workspace-a'}};}}
        (async()=>{{
          if({str(supersede).lower()}){{
            // Hold the queue the way a profile switch does, then pick a sidebar
            // conversation while the file action is still waiting for its turn.
            const held=_claimContextTransition('held-switch');
            const action={calls[entry]};
            await Promise.resolve();await Promise.resolve();
            const actionClaim=_paneNavigationGeneration;
            const sidebarClaim=_claimPaneNavigation();
            S.session={{session_id:'sidebar-c',profile:'default',workspace:'/workspace-c'}};
            held.release();
            await action;
            process.stdout.write(JSON.stringify({{actionClaim,sidebarClaim,newSessionCalls,apiCalls,prompts,toasts,activeSid:S.session&&S.session.session_id}}));
            return;
          }}
          await {calls[entry]};
          process.stdout.write(JSON.stringify({{actionClaim:null,sidebarClaim:null,newSessionCalls,apiCalls,prompts,toasts,activeSid:S.session&&S.session.session_id}}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


@pytest.mark.parametrize("entry", ["promptNewFile", "promptNewFolder"])
def test_queued_file_action_cannot_replace_newer_sidebar_navigation(entry):
    """A blank-page create queued behind a held transition must not take over
    the conversation the user picked while it waited."""
    result = _run_queued_file_action_supersession_harness(entry)

    assert result["sidebarClaim"] > result["actionClaim"]
    assert result["newSessionCalls"] == 0
    assert result["apiCalls"] == []
    assert result["prompts"] == 0
    assert result["toasts"] == 0
    assert result["activeSid"] == "sidebar-c"


@pytest.mark.parametrize("entry", ["promptNewFile", "promptNewFolder"])
def test_blank_page_file_action_still_mints_the_session_when_uncontested(entry):
    """The click-time claim must not stop the ordinary blank-page create."""
    result = _run_queued_file_action_supersession_harness(entry, supersede=False)

    assert result["newSessionCalls"] == 1
    assert result["prompts"] == 1
    assert result["activeSid"] == "minted"
    assert result["apiCalls"] == (
        ["/api/file/create"] if entry == "promptNewFile" else ["/api/file/create-dir"]
    )


def _run_bundle_resolve_harness(new_session_body: str, pane_after: str) -> dict:
    """Run the real resolveBundleCommand() against a stubbed newSession()."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    script = "\n".join([
        _function(
            SESSIONS_JS,
            "_newSessionResultWasSuperseded",
            "\n\nfunction _claimContextTransition(",
        ),
        _async_function(
            COMMANDS_JS,
            "resolveBundleCommand",
            "\nfunction _activeSlashCommandOffset(",
        ),
        "const calls=[];",
        "const S={session:null};",
        "async function renderSessionList(){}",
        "const api=async (url,options={})=>{calls.push({url,body:options.body?JSON.parse(options.body):null});return {message:'resolved'};};",
        "async function newSession(){",
        f"  {pane_after}",
        f"  {new_session_body}",
        "}",
        "(async()=>{",
        "  const result=await resolveBundleCommand('/bundle request');",
        "  process.stdout.write(JSON.stringify({result,calls,paneSid:S.session&&S.session.session_id}));",
        "})().catch(error=>{console.error(error);process.exit(1);});",
    ])
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_bundle_resolve_stops_when_the_new_session_was_superseded():
    """newSession() reports supersession as status:'superseded'; the old guard
    read a `superseded` boolean that never exists, so the bundle resolve ran
    against the pane that had replaced the abandoned create."""
    result = _run_bundle_resolve_harness(
        "return {status:'superseded',session:null};",
        "S.session={session_id:'sidebar-session'};",
    )

    assert result["result"] == {"superseded": True}
    assert result["calls"] == []
    assert result["paneSid"] == "sidebar-session"


def test_bundle_resolve_keeps_the_session_it_created():
    """The resolve must name the session this call created, not a newer pane."""
    result = _run_bundle_resolve_harness(
        "return {status:'committed',session:{session_id:'created-owner'}};",
        "S.session={session_id:'newer-pane'};",
    )

    assert result["result"] == {"message": "resolved"}
    assert result["calls"] == [
        {
            "url": "/api/commands/bundles/resolve",
            "body": {"command": "/bundle request", "session_id": "created-owner"},
        }
    ]
    assert result["paneSid"] == "newer-pane"


def _run_switch_file_detach_harness() -> dict:
    """Compose the real tray repaint and owner-file helpers to prove a chat
    switch keeps the departing chat's staged files restorable."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    script = "\n".join([
        "const _composerPendingFilesByOwner = new Map();",
        "const S={session:{session_id:'session-a',profile:'default'},activeProfile:'default',pendingFiles:[]};",
        "function $(id){return {innerHTML:'',classList:{add(){},remove(){}},appendChild(){}};}",
        "function updateSendBtn(){}",
        "function esc(value){return String(value);}",
        "function li(){return '';}",
        "function t(key){return key;}",
        "function _mediaKindForName(){return null;}",
        "const _IMAGE_EXTS=/\\.(png|jpe?g)$/i;",
        "const _SVG_EXTS=/\\.svg$/i;",
        "const URL={createObjectURL(){return 'blob:test';},revokeObjectURL(){}};",
        "const document={createElement(){return {className:'',dataset:{},innerHTML:'',appendChild(){},querySelector(){return {onclick:null};}};},querySelectorAll(){return [];}};",
        "function _composerRemoveFile(){}",
        "function _resumeQueuedSessionMessageIfComposerEmpty(){}",
        _function(SESSIONS_JS, "_composerPendingFileIsLive", "\nfunction _rememberComposerPendingFiles("),
        _function(SESSIONS_JS, "_composerPendingFilesOwnerKey", "\nfunction _clearComposerDraftSaveTimer("),
        _function(SESSIONS_JS, "_rememberComposerPendingFiles", "\nfunction _forgetComposerPendingFiles("),
        _function(SESSIONS_JS, "_detachComposerPendingFilesForSwitch", "\n\nasync function loadSession("),
        _function(SESSIONS_JS, "_restoreComposerPendingFiles", "\n// Bumped when a non-empty draft"),
        _function(UI_JS, "_syncComposerFiles", "\nfunction renderTray("),
        _function(UI_JS, "renderTray", "\nfunction _uploadTooLargeMessage("),
        "const staged=new File(['A'],'A.txt');",
        "S.pendingFiles=[staged];",
        "_rememberComposerPendingFiles('session-a',[staged]);",
        "_detachComposerPendingFilesForSwitch('session-a');",
        "const afterDetach=S.pendingFiles.length;",
        "const remembered=(_composerPendingFilesByOwner.get(_composerPendingFilesOwnerKey('session-a'))||[]).length;",
        "_restoreComposerPendingFiles('session-a');",
        "process.stdout.write(JSON.stringify({afterDetach,remembered,restored:S.pendingFiles.map(file=>file.name),sameObject:S.pendingFiles[0]===staged}));",
    ])
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_staged_files_survive_a_chat_switch_repaint():
    """Returning to a chat must restore the File objects staged there. The
    pre-switch clear repaints the tray while the old chat is still visible, and
    that repaint used to record the temporary empty list as its own files."""
    result = _run_switch_file_detach_harness()

    assert result["afterDetach"] == 0, (
        "the destination composer must not inherit the departing chat's chips"
    )
    assert result["remembered"] == 1, (
        "the departing chat must keep owning its staged files across the repaint"
    )
    assert result["restored"] == ["A.txt"]
    assert result["sameObject"] is True


def test_profile_switch_buffers_composer_input_until_it_settles():
    """#6423 (greptile P1): the profile switch persists the source draft before
    its awaits, so a file or workspace reference dropped while the composer is
    frozen must not mutate the tray/textarea that the hand-off later clears.
    It is held and attached once the switch releases the lock."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    helpers = "\n".join([
        _function(
            PANELS_JS,
            "_profileSwitchComposerHoldActive",
            "\nfunction _bufferComposerInputForProfileSwitch",
        ),
        _function(
            PANELS_JS,
            "_bufferComposerInputForProfileSwitch",
            "\nfunction _insertWorkspaceReferenceAtCaret",
        ),
        _function(
            PANELS_JS,
            "_insertWorkspaceReferenceAtCaret",
            "\nfunction _flushComposerInputBufferForProfileSwitch",
        ),
        _function(
            PANELS_JS,
            "_flushComposerInputBufferForProfileSwitch",
            "\n\n// ── Settings panel",
        ),
    ])
    script = textwrap.dedent(
        f"""
        let _profileSwitchComposerInputBuffer=null;
        const msg={{
          value:'existing',selectionStart:8,selectionEnd:8,
          _composerDisabledReasons:new Set(['profile-switch']),
        }};
        function $(id){{return id==='msg'?msg:null;}}
        const attached=[];
        function addFiles(files){{attached.push(...files.map(file=>file.name));}}
        function autoResize(){{}}
        {helpers}
        const bufferedFile=_bufferComposerInputForProfileSwitch([{{name:'late.pdf'}}],'/ws/late.py');
        const whileHeld=_flushComposerInputBufferForProfileSwitch();
        const heldState={{attached:[...attached],text:msg.value}};
        msg._composerDisabledReasons.delete('profile-switch');
        const afterRelease=_flushComposerInputBufferForProfileSwitch();
        process.stdout.write(JSON.stringify({{
          bufferedFile,whileHeld,heldState,afterRelease,
          attached,text:msg.value,
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    result = json.loads(proc.stdout)
    assert result["bufferedFile"] is True
    assert result["whileHeld"] == 0, "a held composer must not flush mid-switch"
    assert result["heldState"] == {"attached": [], "text": "existing"}, (
        "a drop during the switch must not mutate the source tray or textarea"
    )
    assert result["afterRelease"] == 2
    assert result["attached"] == ["late.pdf"]
    assert result["text"] == "existing @/ws/late.py ", (
        "a buffered workspace reference must land at the settled caret"
    )

    # The drop listener must consult the hold before either mutation path, and
    # switchToProfile must flush only after it releases the composer lock.
    drop_start = PANELS_JS.index("document.addEventListener('drop'")
    drop_end = PANELS_JS.index("\n\n// ── Settings panel", drop_start)
    drop_handler = PANELS_JS[drop_start:drop_end]
    assert drop_handler.index("_profileSwitchComposerHoldActive()") < drop_handler.index(
        "addFiles("
    )
    assert "_insertWorkspaceReferenceAtCaret(wsPath)" in drop_handler
    switch = _function(PANELS_JS, "switchToProfile", "\n\nfunction openProfileCreate")
    release = switch.index("setProfileSwitchComposerPending(false)")
    flush = switch.index("_flushComposerInputBufferForProfileSwitch()")
    assert release < flush


def test_blank_page_voice_handle_is_adopted_by_the_first_transition():
    """#6423 (greptile P1): a Voice Mode handle minted on the blank page carries
    generation:null and ownerSid:null, so the first New Chat can never attach it
    and the buffered utterance is left unsent. The transition must re-issue the
    handle for its destination."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    adopt = _function(
        BOOT_JS, "_adoptForBlankPageTransition", "\n\n  modeBtn.onclick"
    )
    script = textwrap.dedent(
        f"""
        let _voiceComposerProducerToken={{
          producerToken:'voice-mode',generation:null,ownerRole:'owner',ownerSid:null,
        }};
        let minted=0;
        function _newComposerProducerHandle(prefix){{
          minted++;
          return {{
            producerToken:prefix+':1',generation:7,
            ownerRole:'destination',ownerSid:null,
          }};
        }}
        {adopt}
        _adoptForBlankPageTransition();
        const adopted=_voiceComposerProducerToken;
        _adoptForBlankPageTransition();
        const stable=_voiceComposerProducerToken;
        const sessionHandle={{
          producerToken:'voice-mode',generation:null,ownerRole:'owner',ownerSid:'s1',
        }};
        _voiceComposerProducerToken=sessionHandle;
        _adoptForBlankPageTransition();
        process.stdout.write(JSON.stringify({{
          minted,adoptedGeneration:adopted.generation,adoptedRole:adopted.ownerRole,
          stable:stable===adopted,sessionHandleUntouched:_voiceComposerProducerToken===sessionHandle,
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    result = json.loads(proc.stdout)
    assert result["minted"] == 1, "only the blank-page handle gets re-issued"
    assert result["adoptedGeneration"] == 7
    assert result["adoptedRole"] == "destination"
    assert result["stable"] is True, "an already adopted handle stays stable"
    assert result["sessionHandleUntouched"] is True, (
        "a handle that owns a session must never be re-issued"
    )

    begin = _function(
        UI_JS, "_beginComposerOwnershipTransition", "\nfunction _bindComposerOwnershipDestination"
    )
    assert "!sourceSid" in begin
    assert "_adoptBlankPageComposerProducers" in begin
    assert "window._adoptBlankPageComposerProducers=_adoptForBlankPageTransition;" in BOOT_JS
    voice_send = _function(BOOT_JS, "_voiceModeSend", "\n\n  function _speakResponse")
    assert "_adoptedVoiceProducerHandle(capturedHandle)" in voice_send, (
        "a send that started before the adoption must resolve the adopted handle"
    )
    assert "adoptedFrom" in BOOT_JS


def test_voice_send_retires_instead_of_sending_the_new_lifecycles_text():
    """#6423 review 2026-12-14: a send that awaited `_newSessionInFlight` must
    keep its own producer handle. Following whichever token is currently global
    would let an older send pick up session B's text and send it."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    script = textwrap.dedent(
        f"""
        const assert = require('assert');
        {_voice_send_block()}

        const ta={{value:'A words'}};
        const handleA={{producerToken:'voice:A',generation:null,ownerRole:'owner',ownerSid:'session-a'}};
        const handleB={{producerToken:'voice:B',generation:null,ownerRole:'owner',ownerSid:'session-b'}};
        let _voiceComposerProducerToken=handleA;
        let _voiceModeActive=true;
        let _voiceModeState='listening';
        let _voiceModeThinkingSid=null;
        let _recognition={{abort(){{}}}};
        let resolveInflight;
        var _newSessionInFlight=new Promise(resolve=>{{resolveInflight=resolve;}});
        const S={{session:{{session_id:'session-a',profile:'default'}}}};
        let visibleSid='session-a';
        const sends=[];
        let restarts=0;
        function send(){{sends.push({{value:ta.value,sid:S.session.session_id}});}}
        function _startListening(){{restarts++;_voiceModeState='listening';}}
        function _setState(value){{_voiceModeState=value;}}
        function _composerPendingText(){{return '';}}
        function _newSessionResultWasSuperseded(){{return false;}}
        function _composerSetText(){{}}
        function _composerProducerOwnerState(handle){{
          const sid=handle&&handle.ownerSid;
          return {{sid,profile:'default',text:ta.value,visible:sid===visibleSid}};
        }}

        (async()=>{{
          _voiceModeSend(handleA);
          // A second listening lifecycle mints its own token and owns the
          // composer before A's awaited create settles.
          _voiceComposerProducerToken=handleB;
          visibleSid='session-b';
          S.session={{session_id:'session-b',profile:'default'}};
          ta.value='B words';
          resolveInflight({{status:'committed'}});
          for(let i=0;i<8;i++)await Promise.resolve();
          process.stdout.write(JSON.stringify({{sends,restarts,state:_voiceModeState}}));
        }})().catch(error=>{{console.error(error);process.exit(1);}});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert json.loads(proc.stdout) == {
        "sends": [],
        "restarts": 1,
        "state": "listening",
    }, "the stale send must retire instead of sending session B's text"


def test_voice_mode_onresult_follows_only_its_own_adopted_handle():
    """#6423 review 2026-12-14: a blank-page recognition is re-issued for the
    first New Chat. Late `onresult` chunks must resolve that adopted handle, not
    the pre-adoption token or a newer lifecycle's token."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    start = BOOT_JS.index("function _adoptedVoiceProducerHandle(")
    end = BOOT_JS.index("\n  function _voiceModeSend(", BOOT_JS.index("function _startListening(){"))
    listening = BOOT_JS[start:end]
    adopt_start = BOOT_JS.index("function _adoptForBlankPageTransition(")
    adopt_end = BOOT_JS.index("\n\n  modeBtn.onclick", adopt_start)
    adopt = BOOT_JS[adopt_start:adopt_end]
    script = textwrap.dedent(
        f"""
        const assert = require('assert');
        class FakeSpeechRecognition {{ start(){{}} }}
        const SpeechRecognition=FakeSpeechRecognition;
        const localStorage={{getItem(){{return 'false';}}}};
        const _locale={{_speech:'en-US'}};
        const ta={{value:''}};
        let _voiceModeActive=true;
        let _voiceModeState='idle';
        let _recognition=null;
        let _voiceComposerProducerToken={{producerToken:'voice-mode',generation:null,ownerRole:'owner',ownerSid:null,ownerProfile:'default'}};
        let _silenceTimer=null;
        let sequence=0;
        let transition=null;
        const S={{session:null}};
        const calls=[];
        function _newComposerProducerHandle(prefix){{
          sequence++;
          return Object.freeze({{
            producerToken:prefix+':'+sequence,
            generation:transition?transition.generation:null,
            ownerRole:transition?'destination':'owner',
            ownerSid:transition?null:((S.session&&S.session.session_id)||null),
            ownerProfile:'default',
          }});
        }}
        function _micOriginNeedsSecureContext(){{return false;}}
        function _clearBrowserTtsRecovery(){{}}
        function _setState(state){{_voiceModeState=state;}}
        function _deactivate(){{_voiceModeActive=false;}}
        function _voiceSilenceMs(){{return 1800;}}
        function _micToastKeyForRecognitionError(){{return null;}}
        function showToast(){{}}
        function t(value){{return value;}}
        function clearTimeout(){{}}
        function setTimeout(){{return 1;}}
        function autoResize(){{}}
        function _composerSetText(value,transitionValue,owner,handle){{
          calls.push({{value,handle}});
        }}
        {listening}
        {adopt}

        _startListening();
        const lifecycleA=_recognition;
        lifecycleA.onstart();
        transition={{generation:7}};
        _adoptForBlankPageTransition();
        const adopted=_voiceComposerProducerToken;

        const result=text=>({{resultIndex:0,results:[Object.assign([{{transcript:text}}],{{isFinal:true}})]}});
        lifecycleA.onresult(result('blank-page words'));

        // Another lifecycle mints its own token before a late chunk from A.
        _voiceComposerProducerToken={{producerToken:'voice:B',generation:null,ownerRole:'owner',ownerSid:'session-b',ownerProfile:'default'}};
        lifecycleA.onstart();
        lifecycleA.onresult(result('late-a words'));

        process.stdout.write(JSON.stringify({{
          adoptedGeneration:adopted.generation,
          adoptedFromRecorded:adopted.adoptedFrom===calls[0].handle||adopted.adoptedFrom!=null,
          values:calls.map(call=>call.value),
          handledAdoption:calls.map(call=>call.handle&&call.handle.generation),
          stillAdopted:adopted.producerToken,
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    result = json.loads(proc.stdout)
    assert result["values"] == ["blank-page words", "late-a words"]
    assert result["handledAdoption"] == [7, 7], (
        f"late blank-page chunks must resolve the adopted destination handle: {result}"
    )
    assert result["adoptedFromRecorded"] is True
    assert result["stillAdopted"] == "voice-mode:2"


def test_profile_switch_flush_skips_read_only_composer_and_keeps_current_focus():
    """#6423 review 2026-12-14: buffered drops must not be written into a
    read-only or disabled composer, and the flush must not steal focus from an
    element the user moved to during the switch."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    helpers = "\n".join([
        _function(
            PANELS_JS,
            "_profileSwitchComposerHoldActive",
            "\nfunction _bufferComposerInputForProfileSwitch",
        ),
        _function(
            PANELS_JS,
            "_bufferComposerInputForProfileSwitch",
            "\nfunction _insertWorkspaceReferenceAtCaret",
        ),
        _function(
            PANELS_JS,
            "_insertWorkspaceReferenceAtCaret",
            "\nfunction _flushComposerInputBufferForProfileSwitch",
        ),
        _function(
            PANELS_JS,
            "_flushComposerInputBufferForProfileSwitch",
            "\n\n// ── Settings panel",
        ),
    ])
    script = textwrap.dedent(
        f"""
        let _profileSwitchComposerInputBuffer=null;
        let focusCalls=0;
        const msg={{
          value:'existing',selectionStart:8,selectionEnd:8,
          _composerDisabledReasons:new Set(['profile-switch']),
          readOnly:false,disabled:false,
          focus(){{focusCalls++;}},
        }};
        function $(id){{return id==='msg'?msg:null;}}
        const attached=[];
        function addFiles(files){{attached.push(...files.map(file=>file.name));}}
        function autoResize(){{}}
        const document={{activeElement:{{id:'other-input'}},body:{{}}}};
        {helpers}

        _bufferComposerInputForProfileSwitch([{{name:'late.pdf'}}],'/ws/late.py');
        msg._composerDisabledReasons.delete('profile-switch');
        msg.readOnly=true;
        const readOnlyFlush=_flushComposerInputBufferForProfileSwitch();
        const afterReadOnly={{attached:[...attached],text:msg.value,focusCalls}};

        msg.readOnly=false;
        _bufferComposerInputForProfileSwitch([{{name:'next.pdf'}}],'/ws/next.py');
        const focusHeldFlush=_flushComposerInputBufferForProfileSwitch();
        process.stdout.write(JSON.stringify({{
          readOnlyFlush,afterReadOnly,focusHeldFlush,
          attached,text:msg.value,focusCalls,
        }}));
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    result = json.loads(proc.stdout)
    assert result["readOnlyFlush"] == 0
    assert result["afterReadOnly"] == {
        "attached": [], "text": "existing", "focusCalls": 0,
    }, "buffered drops must not be written into a read-only composer"
    assert result["focusHeldFlush"] == 2
    assert result["attached"] == ["next.pdf"]
    assert result["text"] == "existing @/ws/next.py "
    assert result["focusCalls"] == 0, (
        "the flush must not steal focus from another active element"
    )

    switch = _function(PANELS_JS, "switchToProfile", "\n\nfunction openProfileCreate")
    flush = switch.index("_flushComposerInputBufferForProfileSwitch()")
    update = switch.index("updateSendBtn()")
    assert flush < update, (
        "Send availability must be recomputed after the buffered reference lands"
    )


def test_compare_and_clear_cancels_only_its_own_profiles_pending_save():
    """#6423 review 2026-12-29: two profiles can share a session id. Retiring
    the visible owner's draft must cancel only that owner's pending debounce —
    not the other profile's armed save — and must leave nothing armed that
    would resurrect the retired payload after the clear."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")

    draft_helpers = _composer_draft_helpers()
    script = textwrap.dedent(
        f"""
        const S = {{
          session:{{session_id:'shared',profile:'alpha',composer_draft:{{text:'',files:[]}}}},
          activeProfile:'alpha',activeProfileIsDefault:false,pendingFiles:[]
        }};
        const $ = () => null;
        const localStorage = {{getItem(){{return null;}},setItem(){{}},removeItem(){{}}}};
        const posts = [];
        function api(_path, options) {{
          posts.push(JSON.parse(options.body));
          return Promise.resolve({{ok:true}});
        }}
        {draft_helpers}

        _saveComposerDraft('shared','alpha-draft',[],'alpha');
        const alphaRev = _composerDraftRevision('shared');
        _saveComposerDraft('shared','beta-draft',[],'beta');
        _clearComposerDraftIfUnchanged('shared','alpha-draft',[],alphaRev)
          .then(() => new Promise(resolve => setTimeout(resolve, _DRAFT_SAVE_DELAY_MS + 100)))
          .then(() => {{ process.stdout.write(JSON.stringify(posts)); }})
          .catch(error => {{ console.error(error); process.exit(1); }});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    posts = json.loads(proc.stdout)
    assert all(post.get("text") != "alpha-draft" for post in posts), (
        "the retired owner's debounced save must be cancelled, not land after the clear"
    )
    assert [post.get("text") for post in posts].count("beta-draft") == 1, (
        "the other profile's pending save must not be cancelled by this owner's clear"
    )
    assert any(post.get("if_text") == "alpha-draft" for post in posts), (
        "the compare-and-clear request itself must still be sent"
    )


def test_late_update_for_view_only_owner_does_not_post_a_draft():
    """#6423 review 2026-12-29: after New Chat replaces S.session, a late
    producer update for the read-only session it left must stay in the owner
    map (view-only drafts are browser-owned) instead of POSTing a draft the
    server rejects."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the browser behavior harness")
    authority = _composer_authority_helpers()
    script = textwrap.dedent(
        f"""
        const msg={{value:''}};
        const S={{
          session:{{session_id:'view-only',profile:'default',read_only:true}},
          activeProfile:'default',pendingFiles:[]
        }};
        const $=id=>id==='msg'?msg:null;
        const saves=[];
        function _saveComposerDraftNow(sid,text,files,_contId,opts){{
          saves.push({{sid,text,files:[...(files||[])].map(f=>f.name),profile:(opts&&opts.ownerProfile)||null}});
          return Promise.resolve();
        }}
        function _isReadOnlySession(session){{
          return !!(session&&(session.read_only||session.is_read_only));
        }}
        {authority}
        _rememberComposerOwnerState('view-only','default',{{
          text:'browser-only draft',files:[],revision:1,
        }},1);
        S.session={{session_id:'new-session',profile:'default'}};
        _composerSetText('late voice text','late voice text','view-only','voice:1','default');
        Promise.resolve().then(()=>Promise.resolve()).then(()=>{{
          const snapshot=_composerRememberedOwnerSnapshot('view-only','default');
          process.stdout.write(JSON.stringify({{
            saves,text:snapshot&&snapshot.text,readOnly:snapshot&&snapshot.readOnly,
            visibleText:msg.value,visibleSid:S.session.session_id,
          }}));
        }});
        """
    )
    proc = _run_node_script(script, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    result = json.loads(proc.stdout)
    assert result["saves"] == [], (
        "a late mutation for a view-only owner must not POST a draft"
    )
    assert result["text"] == "late voice text"
    assert result["readOnly"] is True
    assert result["visibleText"] == ""
    assert result["visibleSid"] == "new-session"
