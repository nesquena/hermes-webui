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
