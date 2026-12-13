"""A busy action command must not leave its own text behind as a draft (#6597).

The busy intercept in ``static/messages.js`` runs action-only slash commands
while the agent is streaming. The debounced keystroke autosave
(``_saveComposerDraft``, 400 ms) has already stored the typed command as that
session's draft, and the intercepted command consumes the composer without ever
reaching the queue/steer branches that retire a consumed draft. The draft then
survives on the server and a reload restores ``/background …`` — a command that
already ran — into the composer.

This module drives the shipped client functions with real timers: the shipped
debounced autosave, the shipped draft store (``static/sessions.js``), the shipped
busy-intercept clear helper and the shipped command handler. The routing decision
is read from the product's own allowlist literal (``static/messages.js``) instead
of being restated here: while ``/background`` is intercepted the intercept path is
driven, and while it is not, the production queue path
(``_clearComposerAfterQueuedSelectionSend``) is driven — the path every busy
message takes in its place.

Cases: a draft already autosaved before the command, a debounced autosave still
pending when the command is consumed, and a newer draft typed right after the
command as the control that must survive.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MESSAGES_JS = ROOT.joinpath("static", "messages.js").read_text(encoding="utf-8")
SESSIONS_JS = ROOT.joinpath("static", "sessions.js").read_text(encoding="utf-8")
COMMANDS_JS = ROOT.joinpath("static", "commands.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

COMMAND = "/background run the deep tests"
PROMPT = "run the deep tests"
NEWER = "a newer draft"


def _block(source: str, start_marker: str, end_marker: str) -> str:
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


def _function(source: str, name: str) -> str:
    marker = f"function {name}("
    start = source.find(marker)
    if start < 0:
        return ""
    if source[max(0, start - 6):start] == "async ":
        start -= 6
    brace = source.index("{", start)
    depth = 1
    i = brace + 1
    while i < len(source) and depth > 0:
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
        i += 1
    assert depth == 0, f"{name} braces unbalanced"
    return source[start:i]


def _busy_intercept_block() -> str:
    return _block(
        MESSAGES_JS,
        "      if(text.startsWith('/')&&!literalSlash){",
        "    const defaultMessageMode=",
    )


def _busy_allowlist() -> list[str]:
    """The product's own busy-path action dump: no copy of the rule here."""
    match = re.search(r"\[(\s*'[a-z]+'\s*(?:,\s*'[a-z]+'\s*)*)\]\.includes\(_pc\.name\)",
                      _busy_intercept_block())
    assert match, "busy-path allowlist literal not found in static/messages.js"
    return re.findall(r"'([a-z]+)'", match.group(1))


def _draft_helpers() -> str:
    return _block(SESSIONS_JS, "let _draftSaveTimer = null;", "const SESSION_VIEWED_COUNTS_KEY")


RUNNER = r"""
const vm = require('vm');
__DRAFT_HELPERS__

__QUEUE_CLEAR__

__CONSUMED_CLEAR__

__CMD_BACKGROUND__

const state = {drafts: [], toasts: [], calls: []};
const server = {};
let composer = {value: ''};
const T0 = Date.now();
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const S = {busy: true, session: {session_id: 'A'}, pendingFiles: [], activeProfile: 'default'};
function $(sel){ return sel === 'msg' ? composer : null; }
function autoResize(){}
function updateSendBtn(){}
function renderTray(){}
function t(k){ return k; }
function showToast(m){ state.toasts.push(String(m)); }
function showBackgroundBadge(){}
function startBackgroundPolling(){}
function _clearPendingSelections(){}
const localStorage = {getItem(){ return null; }, setItem(){}, removeItem(){}};

async function api(path, opts){
  const body = (opts && typeof opts.body === 'string') ? JSON.parse(opts.body) : {};
  state.calls.push({path: path, body: body, at: Date.now() - T0});
  if (path === '/api/session/draft') {
    await sleep(30);
    if (Object.prototype.hasOwnProperty.call(body, 'if_text')) {
      const cur = server[body.session_id] || {text: '', files: []};
      if (cur.text !== body.if_text) {
        state.drafts.push({sid: body.session_id, text: 'mismatch', at: Date.now() - T0});
        return {mismatch: true};
      }
    }
    server[body.session_id] = {text: body.text || '', files: body.files || []};
    state.drafts.push({sid: body.session_id, text: body.text || '', at: Date.now() - T0});
    return {ok: true, session_id: body.session_id};
  }
  if (path === '/api/background') {
    await sleep(__BG_MS__);
    return {task_id: 'task_1'};
  }
  throw new Error('unexpected api call ' + path);
}

(async () => {
  // The keystroke autosave of the command the user typed while busy.
  composer.value = __COMMAND__;
  _saveComposerDraft('A', composer.value, []);
  if (__AWAIT_AUTOSAVE__) await sleep(500);

  if (__INTERCEPTED__) {
    const consumed = composer.value;
    composer.value = ''; autoResize();          // the intercept clears the composer
    // The shipped intercept's retire step: the compare-and-clear helper (#6597
    // round 4) or the submit-time clear it was replaced with (#6597 round 5).
    if (typeof _clearConsumedBusyCommandDraft === 'function') {
      _clearConsumedBusyCommandDraft('A', consumed, []);
    } else if (typeof _clearComposerDraft === 'function') {
      _clearComposerDraft('A', consumed, []);
    } else {
      state.consumedDraftCleared = false;
    }
    const pending = cmdBackground(__PROMPT__);
    if (__TYPE_NEWER__) {
      await sleep(5);
      composer.value = __NEWER__;
      _saveComposerDraft('A', composer.value, []);
    }
    await pending;
  } else {
    _clearComposerAfterQueuedSelectionSend('A');  // production busy queue path
    if (__TYPE_NEWER__) {
      await sleep(5);
      composer.value = __NEWER__;
      _saveComposerDraft('A', composer.value, []);
    }
  }
  await sleep(1200);                             // let every debounce/latency land
  console.log(JSON.stringify({
    composer: composer.value,
    draftA: server['A'] ? server['A'].text : null,
    draftWrites: state.drafts,
    consumedDraftCleared: state.consumedDraftCleared !== false,
    calls: state.calls.map((c) => c.path),
  }));
})().catch((error) => {
  console.log(JSON.stringify({error: String(error && error.message || error),
                              draftA: server['A'] ? server['A'].text : null,
                              draftWrites: state.drafts}));
});
"""


def _run(await_autosave: bool, type_newer: bool, background_ms: int = 40) -> dict:
    intercepted = "background" in _busy_allowlist()
    script = (
        RUNNER.replace("__DRAFT_HELPERS__", _draft_helpers())
        .replace("__QUEUE_CLEAR__", _function(MESSAGES_JS, "_clearComposerAfterQueuedSelectionSend"))
        .replace("__CONSUMED_CLEAR__", _function(MESSAGES_JS, "_clearConsumedBusyCommandDraft"))
        .replace("__CMD_BACKGROUND__", _function(COMMANDS_JS, "cmdBackground"))
        .replace("__INTERCEPTED__", "true" if intercepted else "false")
        .replace("__AWAIT_AUTOSAVE__", "true" if await_autosave else "false")
        .replace("__TYPE_NEWER__", "true" if type_newer else "false")
        .replace("__COMMAND__", json.dumps(COMMAND))
        .replace("__PROMPT__", json.dumps(PROMPT))
        .replace("__NEWER__", json.dumps(NEWER))
        .replace("__BG_MS__", str(background_ms))
    )
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, f"node harness failed: {proc.stderr}"
    return json.loads(proc.stdout.strip())


def test_consumed_busy_command_draft_is_not_left_behind():
    """The autosaved command draft must be retired by the path that consumes it."""
    out = _run(await_autosave=True, type_newer=False)
    assert "error" not in out, out["error"]
    assert out["composer"] == ""
    assert out["draftA"] in ("", None), (
        "the consumed command is still the stored draft: " f"{out['draftA']!r}")


def test_pending_busy_command_autosave_does_not_resurrect_the_draft():
    """Entered inside the 400 ms autosave window, the debounced write must not land."""
    out = _run(await_autosave=False, type_newer=False)
    assert "error" not in out, out["error"]
    assert out["composer"] == ""
    assert out["draftA"] in ("", None), (
        "a debounced autosave of the consumed command was written: " f"{out['draftA']!r}")


def test_newer_draft_typed_after_the_command_survives():
    """Control: the compare-and-clear must never touch a draft typed afterwards."""
    out = _run(await_autosave=True, type_newer=True, background_ms=120)
    assert "error" not in out, out["error"]
    assert out["composer"] == NEWER
    assert out["draftA"] == NEWER


def test_busy_intercept_retires_the_draft_it_consumed():
    """Wiring: the shipped intercept must clear what it consumed, not just the DOM.

    While the allowlist does not carry ``/background`` the busy message is never
    consumed by the intercept at all — it goes through the queue path, which the
    first assertion pins. While it is carried, the intercept must retire the
    consumed draft between clearing the composer and running the command, from
    the raw text it read (the /steer exemption and the raw-vs-trimmed behaviour
    are driven in ``tests/test_issue6597_busy_draft_raw_and_steer.py``).
    """
    queue_clear = _function(MESSAGES_JS, "_clearComposerAfterQueuedSelectionSend")
    assert "_clearComposerDraft(" in queue_clear, "the busy queue path stopped clearing the draft"
    if "background" not in _busy_allowlist():
        return
    block = _busy_intercept_block()
    clear = block.find("_clearComposerDraft(")
    assert clear >= 0, (
        "the busy intercept takes /background but never retires the draft it consumed")
    assert block.index("$('msg').value=''") < clear, (
        "the draft must be retired from the text the command consumed")
    assert clear < block.index("await _bc.fn("), (
        "the consumed draft must be retired before the command runs")
