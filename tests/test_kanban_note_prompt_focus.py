"""Behavioural focus contract for the Kanban note dialog."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.js_source_extract import extract_function

REPO_ROOT = Path(__file__).parent.parent.resolve()
PANELS_JS = REPO_ROOT / "static" / "panels.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def test_note_prompt_traps_tab_and_returns_focus_on_close():
    js = PANELS_JS.read_text(encoding="utf-8")
    script = (
        extract_function(js, "_trapModalFocus")
        + "\n"
        + extract_function(js, "_kanbanNotePrompt")
        + r"""
function t(key){ return key; }
function esc(value){ return value == null ? '' : String(value); }
function _kanbanColumnLabel(name){ return name; }

function makeElement(name){
  const el = {
    name, disabled: false, hidden: false, tabIndex: 0, isConnected: true,
    parentNode: null, listeners: {},
    addEventListener(type, fn){ (this.listeners[type] ||= []).push(fn); },
    removeEventListener(type, fn){
      this.listeners[type] = (this.listeners[type] || []).filter(item => item !== fn);
    },
    focus(){ document.activeElement = this; },
    querySelector(){ return null; },
    querySelectorAll(){ return []; },
  };
  return el;
}

const opener = makeElement('opener');
const input = makeElement('input');
const cancel = makeElement('cancel');
const submit = makeElement('submit');
const overlay = makeElement('overlay');
overlay.querySelector = selector => {
  if (selector === '#kanbanNoteInput') return input;
  if (selector === '.kanban-note-cancel') return cancel;
  if (selector === '.kanban-note-submit') return submit;
  return null;
};
overlay.querySelectorAll = () => [input, cancel, submit];

const body = makeElement('body');
body.children = [];
body.appendChild = el => { el.parentNode = body; el.isConnected = true; body.children.push(el); };
body.removeChild = el => { el.parentNode = null; el.isConnected = false; body.children = body.children.filter(item => item !== el); };

const docListeners = {};
global.document = {
  body,
  activeElement: opener,
  createElement(){ return overlay; },
  addEventListener(type, fn){ (docListeners[type] ||= []).push(fn); },
  removeEventListener(type, fn){ docListeners[type] = (docListeners[type] || []).filter(item => item !== fn); },
};
global.getComputedStyle = () => ({display: 'block', visibility: 'visible'});

(async () => {
  const pending = _kanbanNotePrompt({status: 'blocked'});
  const initiallyFocused = document.activeElement === input;

  document.activeElement = submit;
  let prevented = false;
  const tabHandlers = overlay.listeners.keydown || [];
  if (tabHandlers.length) {
    tabHandlers[0]({key: 'Tab', shiftKey: false, preventDefault(){ prevented = true; }});
  }
  const tabStayedInside = document.activeElement === input;

  input.value = 'note';
  submit.listeners.click[0]();
  const result = await pending;
  console.log(JSON.stringify({
    initiallyFocused,
    tabStayedInside,
    prevented,
    result,
    overlayRemoved: overlay.parentNode === null,
    trapRemoved: (overlay.listeners.keydown || []).length === 0,
    escapeRemoved: (docListeners.keydown || []).length === 0,
    openerFocused: document.activeElement === opener,
  }));
})().catch(error => { console.error(error); process.exit(1); });
"""
    )
    assert NODE is not None
    proc = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    observed = json.loads(proc.stdout.strip().splitlines()[-1])
    assert observed == {
        "initiallyFocused": True,
        "tabStayedInside": True,
        "prevented": True,
        "result": "note",
        "overlayRemoved": True,
        "trapRemoved": True,
        "escapeRemoved": True,
        "openerFocused": True,
    }, observed
