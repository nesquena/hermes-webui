"""Busy intercept must retire the raw draft it consumed, and /steer owns its own (#6597).

Review of 2026-12-10T03:13:42Z (``nesquena-hermes``) names two bugs in the busy
intercept of ``static/messages.js``:

1. ``/steer`` is intercepted like every other busy action, so the intercept
   retires the session draft *before* ``_trySteer`` runs. ``_trySteer`` owns its
   own draft lifecycle and, on a refused steer, restores the composer without
   re-posting the draft (the server still holds it on ``master``). Retiring it
   first loses the restored ``/steer …`` text on the next reload.
2. The retire step compares the *trimmed* command text with the stored draft,
   while the keystroke autosave stores the raw composer value. A trailing space,
   or an earlier autosave of a shorter prefix, therefore returns
   ``{mismatch: true}`` and restores an already-dispatched ``/background …``.

The harness drives the product's own busy intercept block (extracted from
``static/messages.js``), the shipped draft store (``static/sessions.js``), the
shipped ``parseCommand``/``cmdSteer``/``cmdBackground`` and the shipped
``_trySteer`` failure path. Only the seams are stubbed: the DOM, ``api``, the
upload step of ``_trySteer`` and the toast/indicator rendering.
"""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from tests.test_issue6597_busy_command_draft_cleared import (
    COMMANDS_JS,
    MESSAGES_JS,
    SESSIONS_JS,
    _block,
    _busy_intercept_block,
    _function,
)

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

STEER_TEXT = "/steer keep the draft"
STEER_RESTORE = "/steer keep the draft"
BG_RAW = "/background run tests "
BG_TRIMMED = "/background run tests"
BG_PREFIX = "/background run"
NEWER = "a newer draft"


def _draft_helpers() -> str:
    return _block(SESSIONS_JS, "let _draftSaveTimer = null;", "const SESSION_VIEWED_COUNTS_KEY")


def _steer_helpers() -> str:
    """The small, dependency-free pieces of ``_trySteer``'s failure path."""
    return "\n".join(
        [
            _function(COMMANDS_JS, "_steerOwnerIsCurrent"),
            _function(COMMANDS_JS, "_steerFallbackIsDeadRun"),
            _function(COMMANDS_JS, "_steerOwnerStreamIsCurrent"),
            _function(COMMANDS_JS, "_steerRestoreText"),
            _function(COMMANDS_JS, "_steerDraftRevision"),
            "let _steerUploadCache = null;",
            "const _steerUncertainBySid = new Map();",
            "const _steerAcceptedBySid = new Map();",
            _function(COMMANDS_JS, "_steerUncertainDrop"),
        ]
    )


RUNNER = r"""
__DRAFT_HELPERS__

__CONSUMED_CLEAR__

__STEER_HELPERS__

__TRY_STEER__

__CMD_STEER__

__CMD_BACKGROUND__

__PARSE_COMMAND__

const state = {draftWrites: [], draftClears: 0, calls: [], toasts: []};
const server = {};
let composer = {value: ''};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const S = {
  busy: true,
  session: {session_id: 'A', active_stream_id: 'st1'},
  activeStreamId: 'st1',
  pendingFiles: [],
  activeProfile: 'default',
};
function $(sel){ return sel === 'msg' ? composer : null; }
function autoResize(){}
function renderTray(){}
function updateQueueBadge(){}
function t(key){ return key; }
function showToast(msg){ state.toasts.push(String(msg)); }
function _clearPendingSelections(){}
function setComposerStatus(){}
const localStorage = {getItem(){ return null; }, setItem(){}, removeItem(){}};

// Seams: DOM rendering, the upload step, and the draft persist of a steer whose
// owner is no longer the visible session (never on these paths).
function _showSteerIndicator(){}
function _steerIndicatorText(){ return ''; }
function _showSteerRecovery(){}
function _steerSetComposerStatusForOwner(){}
function _steerFailureMessageKey(){ return 'steer_fail_network_error'; }
async function _steerTextWithPendingFiles(msg){ return msg; }
function _steerPersistDraftForOwner(){ return Promise.resolve(); }
function _noteComposerDraftPayload(sid, text, files){ return undefined; }

async function api(path, opts){
  const body = (opts && typeof opts.body === 'string') ? JSON.parse(opts.body) : {};
  state.calls.push(path);
  if (path === '/api/session/draft') {
    await sleep(30);
    if (Object.prototype.hasOwnProperty.call(body, 'if_text')) {
      const cur = server[body.session_id] || {text: '', files: []};
      if (cur.text !== body.if_text) {
        state.draftWrites.push({sid: body.session_id, text: 'mismatch'});
        return {mismatch: true};
      }
    }
    if (String(body.text || '') === '') state.draftClears += 1;
    server[body.session_id] = {text: body.text || '', files: body.files || []};
    state.draftWrites.push({sid: body.session_id, text: body.text || ''});
    return {ok: true, session_id: body.session_id};
  }
  if (path === '/api/chat/steer') {
    await sleep(20);
    if (__STEER_MODE__ === 'reject') throw new Error('network down');
    return {accepted: true};
  }
  if (path === '/api/background') {
    await sleep(__BG_MS__);
    return {task_id: 'task_1'};
  }
  throw new Error('unexpected api call ' + path);
}

const COMMANDS = [
  {name: 'steer', fn: (args) => cmdSteer(args)},
  {name: 'background', fn: (args) => cmdBackground(args)},
];

async function runIntercept(text){
  const literalSlash = false;
__INTERCEPT_BLOCK__
}

(async () => {
  __SETUP__
  await sleep(1400);
  console.log(JSON.stringify({
    composer: composer.value,
    draftA: server['A'] ? server['A'].text : null,
    draftClears: state.draftClears,
    draftWrites: state.draftWrites,
    calls: state.calls,
  }));
})().catch((error) => {
  console.log(JSON.stringify({error: String((error && error.message) || error),
                              draftA: server['A'] ? server['A'].text : null}));
});
"""

SETUP_AUTOSAVE = """composer.value = __RAW__;
  _saveComposerDraft('A', composer.value, []);
  await sleep(500);"""


def _run(setup: str, steer_mode: str = "reject", background_ms: int = 40) -> dict:
    script = (
        RUNNER.replace("__DRAFT_HELPERS__", _draft_helpers())
        .replace("__CONSUMED_CLEAR__", _function(MESSAGES_JS, "_clearConsumedBusyCommandDraft"))
        .replace("__STEER_HELPERS__", _steer_helpers())
        .replace("__TRY_STEER__", _function(COMMANDS_JS, "_trySteer"))
        .replace("__CMD_STEER__", _function(COMMANDS_JS, "cmdSteer"))
        .replace("__CMD_BACKGROUND__", _function(COMMANDS_JS, "cmdBackground"))
        .replace("__PARSE_COMMAND__", _function(COMMANDS_JS, "parseCommand"))
        .replace("__INTERCEPT_BLOCK__", _busy_intercept_block())
        .replace("__SETUP__", setup)
        .replace("__STEER_MODE__", json.dumps(steer_mode))
        .replace("__BG_MS__", str(background_ms))
    )
    # ``node -e`` dies with WinError 206 on this host for scripts of this size;
    # feeding the program on stdin runs the same harness on every platform.
    proc = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=90)
    assert proc.returncode == 0, f"node harness failed: {proc.stderr}"
    return json.loads(proc.stdout.strip())


def test_refused_steer_keeps_the_server_draft():
    """The intercept must not retire /steer: _trySteer owns that draft."""
    setup = (
        SETUP_AUTOSAVE.replace("__RAW__", json.dumps(STEER_TEXT))
        + "\n  await runIntercept(%s);" % json.dumps(STEER_TEXT)
    )
    out = _run(setup)
    assert "error" not in out, out["error"]
    assert out["draftA"] == STEER_TEXT, (
        "the intercept retired the /steer draft before the steer ran, so the "
        f"refused steer cannot survive a reload: {out['draftA']!r}")
    assert out["draftClears"] == 0, out["draftWrites"]
    assert out["composer"] == STEER_RESTORE, out["composer"]


def test_accepted_steer_still_retires_the_draft():
    """Control: _trySteer keeps owning the clear when the steer is accepted."""
    setup = (
        SETUP_AUTOSAVE.replace("__RAW__", json.dumps(STEER_TEXT))
        + "\n  await runIntercept(%s);" % json.dumps(STEER_TEXT)
    )
    out = _run(setup, steer_mode="accept")
    assert "error" not in out, out["error"]
    assert out["draftA"] == "", out["draftA"]
    assert out["composer"] == ""


def test_trailing_whitespace_draft_is_retired():
    """The autosave stores the raw value; the retire must use that same text."""
    setup = (
        SETUP_AUTOSAVE.replace("__RAW__", json.dumps(BG_RAW))
        + "\n  await runIntercept(%s);" % json.dumps(BG_TRIMMED)
    )
    out = _run(setup)
    assert "error" not in out, out["error"]
    assert out["composer"] == ""
    assert out["draftA"] == "", (
        "a command whose autosaved draft carried a trailing space was restored "
        f"after it already ran: {out['draftA']!r}")


def test_prefix_autosave_is_retired():
    """An earlier, shorter autosave of the same command must not survive either."""
    setup = (
        "composer.value = %s;\n  _saveComposerDraft('A', composer.value, []);\n  await sleep(500);\n"
        "  composer.value = %s;\n  _saveComposerDraft('A', composer.value, []);\n  await runIntercept(%s);"
        % (json.dumps(BG_PREFIX), json.dumps(BG_TRIMMED), json.dumps(BG_TRIMMED))
    )
    out = _run(setup)
    assert "error" not in out, out["error"]
    assert out["composer"] == ""
    assert out["draftA"] == "", (
        f"the stored prefix survived the consumed command: {out['draftA']!r}")


def test_newer_draft_typed_after_submit_survives():
    """Control: whatever retires the consumed draft must not touch a newer one."""
    setup = (
        SETUP_AUTOSAVE.replace("__RAW__", json.dumps(BG_TRIMMED))
        + """
  const pending = runIntercept(%s);
  await sleep(5);
  composer.value = %s;
  _saveComposerDraft('A', composer.value, []);
  await pending;"""
        % (json.dumps(BG_TRIMMED), json.dumps(NEWER))
    )
    out = _run(setup, background_ms=120)
    assert "error" not in out, out["error"]
    assert out["composer"] == NEWER
    assert out["draftA"] == NEWER, out["draftWrites"]
