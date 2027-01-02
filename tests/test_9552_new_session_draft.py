"""Regression coverage for #9552: New Chat must save the departing composer.

The debounced draft autosave is global, so a keystroke in the new chat cancels
a pending save for the chat we just left. `loadSession()` already saves the
outgoing composer immediately; `newSession()` did not.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SESSIONS_JS = ROOT / "static" / "sessions.js"
COMMANDS_JS = ROOT / "static" / "commands.js"
BOOT_JS = ROOT / "static" / "boot.js"
NODE = shutil.which("node")

_DRIVER = r"""
const fs = require('fs');
const [path, argsJson] = process.argv.slice(-2);
const args = JSON.parse(argsJson);
const src = fs.readFileSync(path, 'utf8');

function extractAsyncFunction(source, name) {
  const marker = `async function ${name}(`;
  const start = source.indexOf(marker);
  if (start < 0) throw new Error(name + ' not found');
  const brace = source.indexOf('{', source.indexOf(')', start));
  let depth = 0;
  for (let i = brace; i < source.length; i++) {
    if (source[i] === '{') depth += 1;
    else if (source[i] === '}') {
      depth -= 1;
      if (depth === 0) return source.slice(start, i + 1);
    }
  }
  throw new Error('function body not closed for ' + name);
}

const newSessionSrc = extractAsyncFunction(src, 'newSession');

globalThis.window = globalThis;
globalThis.document = {
  baseURI: 'http://example.test/',
  createElement() {
    return { children: [], appendChild() {}, textContent: '', value: '', dataset: {} };
  },
};
globalThis.localStorage = { getItem: () => null, setItem: () => {} };
globalThis.history = { replaceState: () => {} };
globalThis.NO_PROJECT_FILTER = '__none__';
globalThis._activeProject = globalThis.NO_PROJECT_FILTER;
globalThis._allProjects = [];
globalThis._sessionSourceFilter = 'webui';
globalThis._newSessionInFlight = null;
globalThis._loadingSessionId = null;
globalThis._loadSessionGeneration = 0;
globalThis._messagesTruncated = false;
globalThis._oldestIdx = 0;
globalThis.INFLIGHT = {};
globalThis.S = {
  session: args.session,
  pendingFiles: args.files || [],
  messages: [],
  activeProfile: 'default',
  _pendingSessionToolsets: null,
  _profileSwitchWorkspace: null,
  _profileDefaultWorkspace: null,
};
globalThis._defaultModel = null;
globalThis._activeProvider = 'openai';
globalThis._emptyComposerModelOverride = null;
globalThis._readPersistedModelState = () => null;
globalThis._readEmptyComposerModelOverride = () => null;
globalThis._clearEmptyComposerModelOverride = () => {};
globalThis.$ = (id) => {
  if (id === 'msg') return { value: args.text || '' };
  if (id === 'modelSelect') return { value: 'gpt-4', selectedOptions: [{ dataset: { provider: 'openai' } }] };
  return null;
};
globalThis.getModelLabel = (v) => v || '';
globalThis.t = (key) => String(key);
for (const name of [
  '_setNewSessionPending', 'updateQueueBadge', '_clearPendingSelections',
  'clearLiveToolCards', 'setComposerStatus', 'setStatus', 'updateSendBtn',
  'syncTopbar', 'renderMessages', 'startSessionStream', '_setSessionViewedCount',
  '_setActiveSessionUrl', '_rememberNewChatDraftSession', '_hydrateTodosFromSession',
  '_setLiveAssistantTps', '_syncCtxIndicator', 'showToast', 'renderTray',
  '_clearRestoredGoalContinuationDraft', '_applyYoloState', '_applyModelToDropdown',
]) {
  globalThis[name] = () => {};
}
globalThis.loadDir = async () => null;
globalThis._modelStateForSelect = () => ({ model: 'gpt-4', model_provider: 'openai' });
globalThis._peekRestoredGoalContinuationDraft = () => args.cont || null;
globalThis._handleComposerDraftPostFailure = () => {};

const calls = [];
globalThis._saveComposerDraftNow = async (...saveArgs) => {
  calls.push({ kind: 'save', args: saveArgs });
  if (args.throwOnSave) throw new Error('draft POST failed');
};
globalThis.api = async (url) => {
  calls.push({ kind: 'api', url });
  return {
    session: {
      session_id: 's-new', messages: [], model: 'gpt-4', model_provider: 'openai',
      workspace: null, message_count: 0, last_usage: {},
    },
  };
};

eval(newSessionSrc);

(async () => {
  try {
    await newSession(false, {});
  } catch (error) {
    console.error(String(error && error.stack ? error.stack : error));
    process.exit(1);
  }
  console.log(JSON.stringify({ calls }));
})();
"""


def _run_case(**kwargs):
    result = subprocess.run(
        [NODE, "-e", _DRIVER, str(SESSIONS_JS), json.dumps(kwargs)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"node driver failed:\nSTDOUT={result.stdout}\nSTDERR={result.stderr}"
        )
    return json.loads(result.stdout.strip().splitlines()[-1])["calls"]


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_new_session_saves_departing_composer_before_creating_session():
    """A draft typed just before New Chat must be persisted before the old
    session is replaced and the new chat's keystrokes cancel the timer."""
    calls = _run_case(
        session={"session_id": "s-old"},
        text="typed just before New Chat",
        files=["file-1"],
        cont={"id": "goal-1", "text": "typed just before New Chat"},
    )

    saves = [c["args"] for c in calls if c["kind"] == "save"]
    assert saves == [["s-old", "typed just before New Chat", ["file-1"], "goal-1"]]
    kinds = [c["kind"] for c in calls]
    assert kinds.index("save") < kinds.index("api"), calls


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_new_session_does_not_save_without_a_departing_session():
    calls = _run_case(session=None, text="first draft")
    assert not [c for c in calls if c["kind"] == "save"]


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_new_session_does_not_carry_a_stale_continuation_token():
    calls = _run_case(
        session={"session_id": "s-old"},
        text="edited draft",
        cont={"id": "goal-old", "text": "original text"},
    )
    saves = [c["args"] for c in calls if c["kind"] == "save"]
    assert saves == [["s-old", "edited draft", [], ""]]


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_new_session_still_opens_when_the_draft_save_fails():
    calls = _run_case(
        session={"session_id": "s-old"},
        text="draft",
        throwOnSave=True,
    )
    assert [c for c in calls if c["kind"] == "save"]
    assert [c["url"] for c in calls if c["kind"] == "api"] == ["/api/session/new"]


def _slice(src, start, end):
    return src[src.index(start):src.index(end)]


def _run_roundtrip(scenario, steer=False):
    """Compose the real draft helpers + newSession() against a fake HTTP layer.

    Unlike _run_case (which stubs _saveComposerDraftNow and stops at call
    order), this exercises the actual debounce/persistence schedule: type,
    New Chat before the debounce fires, type again in the new chat, then
    reload the departing draft.

    With ``steer=True`` the real steer ownership helpers, ``_trySteer()``
    and the real composer input listener from ``boot.js`` are composed in as
    well, so the departing save runs through the actual
    ``_steerOwnsDepartingDraft`` predicate and edits go through the real
    autosave listener rather than a stubbed call.
    """
    ses = SESSIONS_JS.read_text(encoding="utf-8")
    parts = [
        _slice(ses, "let _draftSaveTimer = null;", "function _composerDraftFileSignature("),
        _slice(ses, "function _composerDraftFileSignature(", "function _profileMatchesActiveProfile("),
        _slice(ses, "function _isRestorableNewChatDraftSession(", "function _adoptRegenerationRevision("),
        _slice(ses, "function _saveComposerDraft(", "const SESSION_VIEWED_COUNTS_KEY"),
        _slice(ses, "let _newSessionInFlight=null;", "const _emptyComposerModelOverrideHost"),
        _slice(ses, "function _setNewSessionPending(", "// #2971 (Greptile P1"),
    ]
    steer_prelude = ""
    listener_setup = ""
    if steer:
        cmd = COMMANDS_JS.read_text(encoding="utf-8")
        boot = BOOT_JS.read_text(encoding="utf-8")
        marker = "$('msg').addEventListener('input',"
        at = boot.index(marker)
        cb_start = boot.index("(", at + len(marker))
        brace = boot.index("{", cb_start)
        depth = 0
        for i in range(brace, len(boot)):
            if boot[i] == "{":
                depth += 1
            elif boot[i] == "}":
                depth -= 1
                if depth == 0:
                    cb_src = boot[cb_start : i + 1]
                    break
        else:
            raise RuntimeError("composer input listener body not closed")
        steer_prelude = "\n".join(
            [
                _slice(cmd, "function _steerOwnerIsCurrent(", "function _steerIndicatorText("),
                _slice(cmd, "async function _steerPersistDraftForOwner(", "// #5459 gate"),
                _slice(cmd, "let _steerUploadCache = null;", "function _steerFilesSignature("),
                _slice(cmd, "async function _trySteer(", "async function cmdTitle("),
                "const _steerTextWithPendingFiles=async(x)=>x;",
                "const _showSteerRecovery=()=>{};",
                "const _showSteerIndicator=()=>{};",
                "const _steerFailureMessageKey=x=>x;",
            ]
        )
        listener_setup = f"$('msg').addEventListener('input',{cb_src});\n"
    harness = r"""
const assert=require('node:assert/strict');
const store={localStorage:{}};
const localStorage={getItem:k=>store.localStorage[k]??null,setItem:(k,v)=>{store.localStorage[k]=String(v)},removeItem:k=>{delete store.localStorage[k]}};
const window={};const NO_PROJECT_FILTER='__none__';let _activeProject=null,_sessionSourceFilter='all',_messagesTruncated=false,_oldestIdx=0;
const inp={value:'',addEventListener(type,fn){if(type==='input')__inputListener=fn;}},el={disabled:false,setAttribute(){},focus(){}};
const document={getElementById:()=>null};
const $=id=>id==='msg'?inp:el,t=x=>x,showToast=()=>{};
const S={session:null,activeStreamId:null,pendingFiles:[],messages:[],activeProfile:'default'};
const drafts={};let nextSid=0;const sessions={};
async function api(path,opts){
  const body=JSON.parse(opts&&opts.body||'{}');
  if(path==='/api/session/new'){const sid='B'+(++nextSid);sessions[sid]={session_id:sid,messages:[],composer_draft:{}};return {session:{...sessions[sid]}};}
  if(path==='/api/session/draft'){
    const cur=drafts[body.session_id]||{text:'',files:[]};
    const next={...cur};if(body.text!==undefined)next.text=body.text;if(body.files!==undefined)next.files=body.files;
    drafts[body.session_id]=next;return {ok:true,draft:next};
  }
  if(path==='/api/chat/steer')return {accepted:false,fallback:'gateway_steer_uncertain',stream_id:'runA'};
  throw new Error('unexpected '+path);
}
let __inputListener=null;
let _loadingSessionId=null;let _loadSessionGeneration=0;
const noop=()=>{};
const updateQueueBadge=noop,clearLiveToolCards=noop,updateSendBtn=noop,setStatus=noop,setComposerStatus=noop,syncTopbar=noop,renderMessages=noop,
  _setActiveSessionUrl=noop,_setSessionViewedCount=noop,scheduleComposerAutoResize=noop,hideCmdDropdown=noop,
  loadDir=async()=>{},startSessionStream=noop,_applyToAnchor=noop,_chatPayloadModelState=()=>({model:'m',model_provider:'p'});
const _profileMatchesActiveProfile=()=>true;
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
"""
    src = "\n".join(parts) + steer_prelude + harness + listener_setup + scenario
    # Run from a temp file rather than `node -e`: the composed source exceeds
    # Windows' command-line limit when passed as an argument.
    import tempfile

    with tempfile.NamedTemporaryFile(
        "w", suffix=".js", delete=False, encoding="utf-8"
    ) as handle:
        handle.write("(async()=>{\n" + src + "\n})().catch(e=>{console.error(e);process.exit(1)});\n")
        path = handle.name
    try:
        args = [NODE, path]
        subprocess.run(args, check=True, timeout=30,
                       capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"node round-trip driver failed:\nSTDOUT={exc.stdout}\nSTDERR={exc.stderr}"
        ) from exc
    finally:
        Path(path).unlink(missing_ok=True)


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_new_session_debounced_draft_round_trip():
    """Type -> New Chat (before the debounce fires) -> type in the new chat ->
    reload the departing draft: the typed text must survive the whole cycle."""
    _run_roundtrip(r"""
S.session={session_id:'A',messages:[],composer_draft:{}};
inp.value='departing draft';
_saveComposerDraft('A',inp.value,[]);
// New Chat before the 400ms debounce fires: _saveComposerDraftNow must persist
// the departing draft now, because the new chat's first keystroke schedules a
// new autosave through the same global timer handle.
await newSession();
assert.equal(S.session.session_id,'B1');
assert.equal(drafts.A.text,'departing draft','departing draft persisted by New Chat');
inp.value='b draft';
_saveComposerDraft(S.session.session_id,inp.value,[]);
await sleep(550);
assert.equal(drafts.B1.text,'b draft');
assert.equal(drafts.A.text,'departing draft','new-chat typing did not lose the departing draft');
// Reload the departing draft.
S.session={session_id:'A',composer_draft:{...drafts.A}};
inp.value='';
_restoreComposerDraft(drafts.A,'A');
assert.equal(inp.value,'departing draft','reload restored the departing draft');
""")


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_new_session_does_not_skip_an_owned_draft_that_was_edited_since():
    """A durable steer-owned payload still has to be current to be skipped.

    The uncertain entry comes from a real ``_trySteer()`` submission, and every
    composer edit goes through the real input listener from boot.js and the
    shared debounce. After the restore, edit the text and let that autosave
    land, then undo back to the owned text and click New Chat before the undo
    autosave fires. Typing in the new chat cancels the pending timer, so New
    Chat must flush the visible final text instead of treating the older owned
    payload as its own.
    """
    _run_roundtrip(r"""
const dispatchInput=(v)=>{inp.value=v;__inputListener();};
S.session={session_id:'A',active_stream_id:'runA',messages:[],composer_draft:{}};
S.activeStreamId='runA';S.busy=true;
// Type the text, then submit it as a Steer: submission clears the composer
// and the Gateway reports the outcome as uncertain.
dispatchInput('hi');
const beforeSteerRev=_composerDraftRevision('A');
inp.value='';
assert.equal(await _trySteer('hi',false),false,'uncertain steer returns false');
assert.equal(inp.value,'hi','uncertain steer restored the composer');
const entries=[...(_steerUncertainBySid.get('A')||[])];
assert.equal(entries.length,1,'real _trySteer recorded one uncertain entry');
const owned=entries[0].owned;
assert.ok(owned&&owned.saved===true,'restored payload was durably persisted');
assert.equal(owned.text,'hi');
assert.equal(owned.rev,beforeSteerRev,'restoring the same text did not bump the revision');
assert.equal(drafts.A.text,'hi');
// Edit through the input listener and let the debounce autosave land.
dispatchInput('hi!');
await sleep(550);
assert.equal(drafts.A.text,'hi!','the intermediate edit autosaved');
assert.ok(_composerDraftRevision('A')>owned.rev,'the edit is a newer revision');
// Undo back to the owned text through the input listener. This autosave is
// still on the shared debounce when New Chat runs.
dispatchInput('hi');
assert.ok(_composerDraftRevision('A')>owned.rev,'the undo is a newer revision');
await newSession();
assert.equal(S.session.session_id,'B1');
// Typing in the new chat through the same listener cancels the pending undo
// autosave; only New Chat's departing flush can store the visible final text.
dispatchInput('b draft');
await sleep(550);
assert.equal(drafts.B1&&drafts.B1.text,'b draft');
assert.equal(drafts.A.text,'hi','New Chat stored the visible undone text, not the edit');
""", steer=True)
