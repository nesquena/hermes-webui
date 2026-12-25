"""Keyboard and ARIA contract for the composer reasoning-effort picker.

The effort menu used to be a stack of plain ``<div>`` rows: no listbox/option
roles, no way to move focus into it from the chip, no arrow/Enter handling,
no ``aria-expanded`` on the trigger, and focus fell to ``<body>`` when it
closed. These tests drive the real ``static/ui.js`` functions against a small
fake DOM so the keyboard lifecycle cannot silently regress.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent.resolve()
UI_JS_PATH = REPO_ROOT / "static" / "ui.js"
INDEX_HTML = (REPO_ROOT / "static" / "index.html").read_text(encoding="utf-8")

NODE = shutil.which("node")

_DRIVER_SRC = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');

function makeEl(id) {
  const el = {
    id, style: {}, _attrs: {}, dataset: {}, children: [], _listeners: {}, visible: true,
    setAttribute(k, v){ this._attrs[k] = String(v); },
    getAttribute(k){ return this._attrs[k] === undefined ? null : this._attrs[k]; },
    classList: {
      _set: new Set(),
      add(c){ this._set.add(c); }, remove(c){ this._set.delete(c); },
      toggle(c, on){ const w = on === undefined ? !this._set.has(c) : !!on; if (w) this._set.add(c); else this._set.delete(c); },
      contains(c){ return this._set.has(c); },
    },
    querySelectorAll(){ return this.children; },
    contains(n){ return n === this || this.children.includes(n); },
    addEventListener(t, fn){ (this._listeners[t] = this._listeners[t] || []).push(fn); },
    getClientRects(){ return this.visible ? [1] : []; },
    focus(){ document.activeElement = this; },
    click(){ clicks.push(this.dataset.effort); closeReasoningDropdown(); },
  };
  return el;
}

const clicks = [];
const dd = makeEl('composerReasoningDropdown');
['', 'none', 'low', 'medium', 'high'].forEach(e => {
  const o = makeEl('opt-' + e); o.dataset.effort = e; dd.children.push(o);
});
dd.children[1].style.display = 'none';  // unsupported level is hidden
const chip = makeEl('composerReasoningChip');
const mobile = makeEl('composerMobileReasoningAction');
mobile.visible = false;
const els = { composerReasoningDropdown: dd, composerReasoningChip: chip, composerMobileReasoningAction: mobile };
const body = makeEl('body');

global.window = {};
global.document = { activeElement: body, addEventListener(){}, querySelectorAll: () => [] };
global.$ = id => els[id] || null;
global.closeModelDropdown = () => {};
var _reasoningSavesFrozen = 0;
var _currentReasoningEffort = 'medium';

function extractFunc(name) {
  const start = src.search(new RegExp('function\\s+' + name + '\\s*\\('));
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{', start), depth = 1; i++;
  while (depth > 0 && i < src.length) { if (src[i] === '{') depth++; else if (src[i] === '}') depth--; i++; }
  return src.slice(start, i);
}
eval(['_returnModelPickerFocus', '_highlightReasoningOption', '_setReasoningPickerExpanded',
 '_visibleReasoningOptions', '_reasoningPickerKeydown', 'toggleReasoningDropdown',
 'closeReasoningDropdown'].map(extractFunc).join('\n'));
global._positionReasoningDropdown = () => {};

function key(k) {
  const ev = { key: k, currentTarget: dd, prevented: false, stopped: false,
    preventDefault(){ this.prevented = true; }, stopPropagation(){ this.stopped = true; } };
  (dd._listeners.keydown || []).forEach(fn => fn(ev));
  return ev;
}
const focused = () => document.activeElement.dataset.effort !== undefined ? document.activeElement.dataset.effort : document.activeElement.id;
const out = {};

chip.focus();
toggleReasoningDropdown();
out.openFocus = focused();
out.openExpanded = chip.getAttribute('aria-expanded');
out.selected = dd.children.map(o => o.getAttribute('aria-selected'));
out.roles = dd.children.map(o => o.getAttribute('role') + '/' + o.getAttribute('tabindex'));
key('ArrowDown'); out.down = focused();
key('ArrowDown'); out.wrapDown = focused();
key('ArrowUp'); out.wrapUp = focused();
key('Home'); out.home = focused();
key('ArrowDown'); out.skipsHidden = focused();
key('End'); out.end = focused();
const j = key('j'); out.jStopped = j.stopped;
const esc = key('Escape');
out.escStopped = esc.stopped && esc.prevented;
out.escOpen = dd.classList.contains('open');
out.escFocus = focused();
out.escExpanded = chip.getAttribute('aria-expanded');

toggleReasoningDropdown();
key('Home');
const enter = key('Enter');
out.enterPrevented = enter.prevented;
out.clicks = clicks.slice();
out.enterFocus = focused();
out.enterOpen = dd.classList.contains('open');

toggleReasoningDropdown();
const tab = key('Tab');
out.tabPrevented = tab.prevented;
out.tabOpen = dd.classList.contains('open');
out.tabFocus = focused();

process.stdout.write(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    if NODE is None:
        pytest.skip("node not on PATH")
    driver = tmp_path_factory.mktemp("reasoning_picker") / "driver.js"
    driver.write_text(_DRIVER_SRC, encoding="utf-8")
    proc = subprocess.run([NODE, str(driver), str(UI_JS_PATH)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_opening_moves_focus_to_selected_level_and_marks_trigger_expanded(result):
    assert result["openFocus"] == "medium"
    assert result["openExpanded"] == "true"
    assert result["selected"] == ["false", "false", "false", "true", "false"]
    assert result["roles"] == ["option/-1"] * 5


def test_arrows_home_end_move_focus_and_skip_hidden_levels(result):
    assert result["down"] == "high"
    assert result["wrapDown"] == ""
    assert result["wrapUp"] == "high"
    assert result["home"] == ""
    assert result["skipsHidden"] == "low"
    assert result["end"] == "high"


def test_printable_keys_do_not_reach_global_shortcuts(result):
    assert result["jStopped"] is True


def test_escape_closes_and_returns_focus_to_visible_trigger(result):
    assert result["escStopped"] is True
    assert result["escOpen"] is False
    assert result["escFocus"] == "composerReasoningChip"
    assert result["escExpanded"] == "false"


def test_enter_picks_focused_level_and_returns_focus(result):
    assert result["enterPrevented"] is True
    assert result["clicks"] == [""]
    assert result["enterOpen"] is False
    assert result["enterFocus"] == "composerReasoningChip"


def test_tab_closes_from_the_trigger_without_trapping_focus(result):
    # Focus is handed back to the trigger and the default Tab moves on from it.
    assert result["tabPrevented"] is False
    assert result["tabOpen"] is False
    assert result["tabFocus"] == "composerReasoningChip"


def test_markup_exposes_listbox_option_semantics():
    dd = re.search(r'<div class="composer-reasoning-dropdown"[^>]*>', INDEX_HTML).group(0)
    assert 'role="listbox"' in dd
    assert 'aria-label=' in dd
    for trigger_id in ("composerReasoningChip", "composerMobileReasoningAction"):
        tag = re.search(r'<button[^>]*id="%s"[^>]*>' % trigger_id, INDEX_HTML).group(0)
        assert 'aria-haspopup="listbox"' in tag
        assert 'aria-expanded="false"' in tag
        assert 'aria-controls="composerReasoningDropdown"' in tag
