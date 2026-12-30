"""Regression for compact anchor-scene tool status updates without row detach."""

import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

ROOT = Path(__file__).resolve().parents[1]
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _run_node(source: str) -> dict:
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed:\n{proc.stderr}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


@_node_tests
def test_compact_tool_status_update_reuses_row_without_detaching():
    """A write_file Running -> Updated transition must refresh the same row.

    The compact anchor renderer must not build a replacement and then remove the
    old row while reconciling the live scene. The summary reconciliation must
    still run, so the stable shortcut is not allowed to hide the new status.
    """
    names = [
        "_anchorSceneDataRowKey",
        "_anchorSceneToolRenderSignature",
        "_anchorScenePlaceChildren",
        "_renderAnchorSceneRowsIntoWorklog",
    ]
    production = "\n".join(function_body(UI_JS, name) for name in names)
    script = r"""
class FakeClassList {
  constructor() { this.names = new Set(); }
  add(...names) { names.forEach(name => this.names.add(name)); }
  contains(name) { return this.names.has(name); }
}
class FakeElement {
  constructor() {
    this.attributes = Object.create(null);
    this.dataset = {};
    this.children = [];
    this.parentNode = null;
    this.parentElement = null;
    this.nextSibling = null;
    this.isConnected = true;
    this.removeCalls = 0;
    this.classList = new FakeClassList();
    this.className = '';
    this._innerHTML = '';
  }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
  }
  _sync() {
    for (let i = 0; i < this.children.length; i += 1) {
      const child = this.children[i];
      child.parentNode = this;
      child.parentElement = this;
      child.isConnected = true;
      child.nextSibling = this.children[i + 1] || null;
    }
  }
  appendChild(child) {
    if (child.parentNode) child.parentNode.removeChild(child);
    this.children.push(child);
    this._sync();
    return child;
  }
  insertBefore(node, next) {
    if (node.parentNode) node.parentNode.removeChild(node);
    let index = next ? this.children.indexOf(next) : this.children.length;
    if (index < 0) index = this.children.length;
    this.children.splice(index, 0, node);
    this._sync();
    return node;
  }
  removeChild(child) {
    const index = this.children.indexOf(child);
    if (index >= 0) this.children.splice(index, 1);
    child.parentNode = null;
    child.parentElement = null;
    child.nextSibling = null;
    child.isConnected = false;
    this._sync();
    return child;
  }
  remove() {
    this.removeCalls += 1;
    if (this.parentNode) this.parentNode.removeChild(this);
    else this.isConnected = false;
  }
  _walk(out) {
    for (const child of this.children) {
      out.push(child);
      child._walk(out);
    }
  }
  querySelectorAll(selector) {
    const all = [];
    this._walk(all);
    if (selector === '[data-anchor-scene-row="1"]') {
      return all.filter(node => node.getAttribute('data-anchor-scene-row') === '1');
    }
    if (selector === '[data-anchor-row-role="tool"]') {
      return all.filter(node => node.getAttribute('data-anchor-row-role') === 'tool');
    }
    return [];
  }
  closest(selector) {
    if (!selector.includes('wl-step-tools')) return null;
    let parent = this.parentElement;
    while (parent) {
      if (String(parent.className).includes('wl-step-tools')) return parent;
      parent = parent.parentElement;
    }
    return null;
  }
}
const document = {
  documentElement: {lang: 'en'},
  createElement() { return new FakeElement(); },
};
const window = {};
const S = {activeStreamId: 'stream'};
function isSimplifiedToolCalling() { return false; }
function _transparentLiveRowKey(node, streamId) {
  const id = node.getAttribute('data-anchor-row-id') || '';
  if (!id) return '';
  const role = node.getAttribute('data-anchor-row-role') || 'activity';
  const source = role === 'tool' ? '' : (node.getAttribute('data-anchor-source-event-type') || '');
  return `${String(streamId || '')}\u0000${id}\u0000${role}\u0000${source}`;
}
function _toolWorklogListEl(group) { return group.list; }
function _syncToolCallGroupSummary(group) {}
function _anchorSceneNodeForRow(row, opts) {
  const node = document.createElement('div');
  node.className = 'tool-card-row';
  node.dataset.toolKind = row.toolKind || 'unknown';
  node.dataset.toolDone = String(row.done !== false);
  node.innerHTML = `<div class="tool-card ${row.done === false ? 'running' : ''}">${row.text || ''}</div>`;
  node.setAttribute('data-anchor-scene-row', '1');
  node.setAttribute('data-anchor-row-id', String(row.row_id || row.local_id || ''));
  if (row.local_id) node.setAttribute('data-anchor-local-id', String(row.local_id));
  node.setAttribute('data-anchor-row-role', String(row.role || 'activity'));
  node.setAttribute('data-anchor-source-event-type', String(row.source_event_type || ''));
  return node;
}
""" + production + r"""
const group = new FakeElement();
group.setAttribute('data-anchor-stream-id', 'stream');
group.list = new FakeElement();
const running = {
  row_id: 'tool-1', local_id: 'tool-1', role: 'tool', source_event_type: 'tool',
  status: 'running', done: false, text: 'Updating a file', toolKind: 'write',
};
const completed = {
  row_id: 'tool-1', local_id: 'tool-1', role: 'tool', source_event_type: 'tool',
  status: 'completed', done: true, text: 'Updated a file', toolKind: 'write',
};
const proseRunning = {
  row_id: 'prose-1', local_id: 'prose-1', role: 'prose', source_event_type: 'assistant',
  status: 'completed', text: 'Before the update.',
};
const proseCompleted = {
  row_id: 'prose-1', local_id: 'prose-1', role: 'prose', source_event_type: 'assistant',
  status: 'completed', text: 'Before the update.',
};
_renderAnchorSceneRowsIntoWorklog(group, [running, proseRunning], {live: true, settled: false, streamId: 'stream'});
const tools = group.list.children[0];
const oldRow = tools.children[0];
const oldProse = group.list.children[1];
_renderAnchorSceneRowsIntoWorklog(group, [completed, proseCompleted], {live: true, settled: false, streamId: 'stream'});
console.log(JSON.stringify({
  sameNode: tools.children[0] === oldRow,
  oldConnected: oldRow.isConnected,
  oldRemoveCalls: oldRow.removeCalls,
  stable: tools._anchorSceneToolsStable,
  html: oldRow.innerHTML,
  done: oldRow.dataset.toolDone,
  proseSameNode: group.list.children[1] === oldProse,
  proseConnected: oldProse.isConnected,
  proseRemoveCalls: oldProse.removeCalls,
}));
"""
    result = _run_node(script)
    assert result["sameNode"] is True, result
    assert result["oldConnected"] is True, result
    assert result["oldRemoveCalls"] == 0, result
    assert result["stable"] is False, result
    assert "Updated a file" in result["html"], result
    assert result["done"] == "true", result
    assert result["proseSameNode"] is True, result
    assert result["proseConnected"] is True, result
    assert result["proseRemoveCalls"] == 0, result


def test_compact_anchor_status_update_reconciles_before_legacy_html_fallback():
    """Anchor-owned live scenes must use the same fine-grained card refresh."""
    render = function_body(UI_JS, "_renderAnchorSceneRowsIntoWorklog")
    refresh = render.index("_refreshToolCardRowInPlace(previous,replacement)")
    fallback = render.index("previous.innerHTML=replacement.innerHTML")
    assert refresh < fallback, "fine-grained reconciliation must precede the legacy fallback"
