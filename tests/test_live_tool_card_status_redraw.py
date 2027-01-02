"""Regression coverage for live tool-card status transitions without DOM detach."""

import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

ROOT = Path(__file__).resolve().parent.parent
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
NODE, _node_available = node_config()
pytestmark = pytest.mark.skipif(not _node_available, reason="Node.js is required for the live DOM harness")


HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
let replaceWithCalls = 0;

class FakeClassList {
  constructor() { this.names = new Set(); }
  add(...names) { names.forEach(name => this.names.add(name)); }
  contains(name) { return this.names.has(name); }
}

class FakeElement {
  constructor() {
    this.dataset = {};
    this.attributes = [];
    this.classList = new FakeClassList();
    this._innerHTML = '';
    this.card = null;
    this.isConnected = true;
    this._tcData = null;
  }
  set innerHTML(value) {
    this._innerHTML = String(value);
    if (this._innerHTML.includes('tool-card')) {
      const card = new FakeElement();
      card.classList.add('tool-card');
      if (this._innerHTML.includes('open')) card.classList.add('open');
      this.card = card;
    }
  }
  get innerHTML() { return this._innerHTML; }
  querySelector(selector) { return selector === '.tool-card' ? this.card : null; }
  getAttributeNames() { return this.attributes.map(attr => attr.name); }
  getAttribute(name) {
    const attr = this.attributes.find(attr => attr.name === name);
    return attr ? attr.value : null;
  }
  setAttribute(name, value) {
    const attr = this.attributes.find(attr => attr.name === name);
    if (attr) attr.value = String(value);
    else this.attributes.push({name, value: String(value)});
  }
  hasAttribute(name) { return this.attributes.some(attr => attr.name === name); }
  removeAttribute(name) { this.attributes = this.attributes.filter(attr => attr.name !== name); }
  replaceWith(replacement) {
    replaceWithCalls += 1;
    this.isConnected = false;
    replacement.isConnected = true;
  }
}

const existing = new FakeElement();
existing.classList.add('tool-card-row');
existing.dataset = {liveTid: 'tool-1', old: 'x'};
existing.attributes = [
  {name: 'data-live-tid', value: 'tool-1'},
  {name: 'data-old', value: '1'},
];
existing.innerHTML = '<div class="tool-card open">old</div>';

const replacement = new FakeElement();
replacement.dataset = {liveTid: 'tool-1', toolDone: 'true'};
replacement.attributes = [
  {name: 'data-live-tid', value: 'tool-1'},
  {name: 'data-tool-done', value: 'true'},
];
replacement.innerHTML = '<div class="tool-card">new</div>';
replacement._tcData = {done: true};

const group = {querySelector: () => existing};
const inner = {children: []};
const turn = {};
const list = {};
const sandbox = {
  S: {session: {session_id: 'sid'}, activeStreamId: 'stream'},
  window: {},
  CSS: {escape: value => value},
  isFinalAnswerOnlyMode: () => false,
  isLiveAnchorActivitySceneOwner: () => false,
  $: id => id === 'liveAssistantTurn' ? turn : null,
  _assistantTurnBlocks: () => inner,
  isTransparentStream: () => false,
  ensureLiveWorklogContainer: () => group,
  _activityKeyForLiveTurn: () => '',
  _liveToolStepEl: () => list,
  buildToolCard: () => replacement,
  _syncToolCallGroupSummary: () => {},
  _moveLiveRunStatusToTurnEnd: () => {},
  scrollIfPinned: () => {},
  _findLiveAssistantAnchorForSegment: () => null,
  _findLatestVisibleLiveAssistantByBurst: () => null,
  _findLatestVisibleLiveAssistant: () => null,
};

vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), sandbox);
sandbox.appendLiveToolCard({tid: 'tool-1', done: true, name: 'read_file'});
console.log(JSON.stringify({
  replaceWithCalls,
  rowConnected: existing.isConnected,
  html: existing.innerHTML,
  open: existing.card && existing.card.classList.contains('open'),
  tcDone: existing._tcData && existing._tcData.done,
  attrDone: existing.getAttribute('data-tool-done'),
  oldAttr: existing.hasAttribute('data-old'),
}));
"""


def _append_source() -> str:
    return function_body(UI_JS, "appendLiveToolCard")


def _run_probe(tmp_path: Path) -> dict:
    (tmp_path / "append.js").write_text(_append_source(), encoding="utf-8")
    (tmp_path / "harness.js").write_text(HARNESS, encoding="utf-8")
    result = subprocess.run(
        [NODE, str(tmp_path / "harness.js"), str(tmp_path / "append.js")],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    return json.loads(result.stdout)


def test_tool_completion_updates_live_row_without_detaching_it(tmp_path):
    result = _run_probe(tmp_path)
    assert result["replaceWithCalls"] == 0, result
    assert result["rowConnected"] is True, result
    assert result["html"] == '<div class="tool-card">new</div>', result
    assert result["open"] is True, result
    assert result["tcDone"] is True, result
    assert result["attrDone"] == "true", result
    assert result["oldAttr"] is False, result


TRANSPARENT_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
let replaceWithCalls = 0;

class FakeClassList {
  constructor() { this.names = new Set(); }
  add(...names) { names.forEach(name => this.names.add(name)); }
  contains(name) { return this.names.has(name); }
}

class FakeElement {
  constructor() {
    this.dataset = {};
    this.attributes = [];
    this.classList = new FakeClassList();
    this._innerHTML = '';
    this.card = null;
    this.isConnected = true;
    this._tcData = null;
  }
  set innerHTML(value) {
    this._innerHTML = String(value);
    if (this._innerHTML.includes('tool-card')) {
      const card = new FakeElement();
      card.classList.add('tool-card');
      if (this._innerHTML.includes('open')) card.classList.add('open');
      this.card = card;
    }
  }
  get innerHTML() { return this._innerHTML; }
  querySelector(selector) {
    if (selector === '.tool-card' || selector === '.tool-card,.thinking-card') return this.card;
    return null;
  }
  getAttributeNames() { return this.attributes.map(attr => attr.name); }
  getAttribute(name) {
    const attr = this.attributes.find(attr => attr.name === name);
    return attr ? attr.value : null;
  }
  setAttribute(name, value) {
    const attr = this.attributes.find(attr => attr.name === name);
    if (attr) attr.value = String(value);
    else this.attributes.push({name, value: String(value)});
  }
  hasAttribute(name) { return this.attributes.some(attr => attr.name === name); }
  removeAttribute(name) { this.attributes = this.attributes.filter(attr => attr.name !== name); }
  replaceWith(replacement) {
    replaceWithCalls += 1;
    this.isConnected = false;
    replacement.isConnected = true;
  }
}

const existing = new FakeElement();
existing.classList.add('tool-card-row', 'transparent-event-row');
existing.dataset = {liveTid: 'tool-1', old: 'x'};
existing.attributes = [
  {name: 'data-live-tid', value: 'tool-1'},
  {name: 'data-old', value: '1'},
];
existing.innerHTML = '<div class="tool-card open">old</div>';

const replacement = new FakeElement();
replacement.dataset = {liveTid: 'tool-1', toolDone: 'true'};
replacement.attributes = [
  {name: 'data-live-tid', value: 'tool-1'},
  {name: 'data-tool-done', value: 'true'},
];
replacement.innerHTML = '<div class="tool-card">new</div>';
replacement._tcData = {done: true};

const inner = {
  children: [],
  querySelector: selector => (selector.includes('transparent-event-row') || selector.includes('tool-card-row')) ? existing : null,
};
const turn = {};
const sandbox = {
  S: {session: {session_id: 'sid'}, activeStreamId: 'stream'},
  window: {},
  CSS: {escape: value => value},
  isFinalAnswerOnlyMode: () => false,
  isLiveAnchorActivitySceneOwner: () => false,
  $: id => id === 'liveAssistantTurn' ? turn : null,
  _assistantTurnBlocks: () => inner,
  _findLiveAssistantAnchorForSegment: () => null,
  _findLatestVisibleLiveAssistantByBurst: () => null,
  _findLatestVisibleLiveAssistant: () => null,
  isTransparentStream: () => true,
  _transparentEventTimestampSeconds: () => 1,
  _transparentToolStatus: () => 'done',
  buildToolCard: () => replacement,
  _decorateTransparentEventRow: row => row,
  _syncTransparentEventControls: () => {},
  _moveLiveRunStatusToTurnEnd: () => {},
  scrollIfPinned: () => {},
  _setTransparentDetailMode: () => {},
  _setTransparentCardOpen: (card, open) => { if (open) card.classList.add('open'); },
};

vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), sandbox);
sandbox.appendLiveToolCard({tid: 'tool-1', done: true, name: 'terminal'});
console.log(JSON.stringify({
  replaceWithCalls,
  rowConnected: existing.isConnected,
  html: existing.innerHTML,
  open: existing.card && existing.card.classList.contains('open'),
  tcDone: existing._tcData && existing._tcData.done,
  attrDone: existing.getAttribute('data-tool-done'),
  oldAttr: existing.hasAttribute('data-old'),
}));
"""


def _run_transparent_probe(tmp_path: Path) -> dict:
    (tmp_path / "append.js").write_text(_append_source(), encoding="utf-8")
    (tmp_path / "transparent_harness.js").write_text(TRANSPARENT_HARNESS, encoding="utf-8")
    result = subprocess.run(
        [NODE, str(tmp_path / "transparent_harness.js"), str(tmp_path / "append.js")],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    return json.loads(result.stdout)


def test_transparent_tool_completion_updates_row_without_detaching_it(tmp_path):
    result = _run_transparent_probe(tmp_path)
    assert result["replaceWithCalls"] == 0, result
    assert result["rowConnected"] is True, result
    assert result["html"] == '<div class="tool-card">new</div>', result
    assert result["open"] is True, result
    assert result["tcDone"] is True, result
    assert result["attrDone"] == "true", result
    assert result["oldAttr"] is False, result


def test_compact_live_completion_reconciles_before_legacy_html_fallback():
    """The Running/Ran path must not rely on a whole-row innerHTML replacement."""
    source = _append_source()
    compact_start = source.index("  if(anchor) _removeEmptyLiveWorklogShells")
    compact = source[compact_start:]
    refresh = compact.index("_refreshToolCardRowInPlace(existing,replacement)")
    fallback = compact.index("existing.innerHTML=replacement.innerHTML")
    assert refresh < fallback, "fine-grained reconciliation must precede the legacy fallback"


def test_transparent_live_completion_reconciles_before_legacy_html_fallback():
    """Transparent Running/Ran updates must also avoid whole-row redraws."""
    source = _append_source()
    transparent_start = source.index("  if(isTransparentStream()){")
    transparent_end = source.index("  if(anchor) _removeEmptyLiveWorklogShells", transparent_start)
    transparent = source[transparent_start:transparent_end]
    refresh = transparent.index("_refreshToolCardRowInPlace(existing,replacement)")
    fallback = transparent.index("existing.innerHTML=replacement.innerHTML")
    assert refresh < fallback, "fine-grained reconciliation must precede the legacy fallback"
