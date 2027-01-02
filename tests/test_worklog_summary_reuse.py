"""Behavioral regressions for grouped worklog summary updates."""

import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

ROOT = Path(__file__).resolve().parent.parent
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _run_sync_scenarios():
    names = [
        "_worklogDetailsExpandedDefault",
        "_toolWorklogSummaryLine",
        "_toolWorklogJoin",
        "_toolWorklogActionParts",
        "_toolWorklogSummary",
        "_directWorklogToolRows",
        "_unwrapNestedToolGroups",
        "_toolGroupPrimaryKind",
        "_toolKindIcon",
        "_toolGroupIcon",
        "_syncToolRowsContainer",
    ]
    production = "\n".join(function_body(UI_JS, name) for name in names)
    script = r"""
function classList(names) {
  return { contains(name) { return names.includes(name); } };
}
function makeRow(kind, done, label) {
  return {
    nodeType: 1,
    classList: classList(['tool-card-row']),
    dataset: { toolKind: kind, toolDone: done ? 'true' : 'false', toolActionLabel: label },
    parentElement: null,
    removed: false,
    remove() {
      if (this.parentElement && this.parentElement.children) {
        this.parentElement.children = this.parentElement.children.filter(child => child !== this);
        this.parentElement.firstElementChild = this.parentElement.children[0] || null;
      }
      this.parentElement = null;
      this.removed = true;
    },
    querySelector() { return null; },
    closest() { return null; }
  };
}
function makeGroup(rows, open) {
  const group = {
    classList: classList(['tool-group', ...(open ? ['open'] : ['tool-worklog-tool-group-collapsed'])]),
    attrs: { 'data-tool-group-disclosure-key': 'old-key' },
    label: { textContent: 'stale-label' },
    icon: { innerHTML: 'stale-icon' },
    body: null,
    removed: false,
    querySelector(selector) {
      if (selector === '.tool-worklog-tool-group-label') return this.label;
      if (selector === '.tool-worklog-tool-group-icon') return this.icon;
      if (selector === '.tool-group,.tool-worklog-tool-group') return null;
      if (selector === '.tg-rows') return this.body;
      return null;
    },
    querySelectorAll(selector) {
      return selector === '.tool-card-row' ? rows : [];
    },
    getAttribute(name) { return this.attrs[name] || null; },
    setAttribute(name, value) { this.attrs[name] = value; },
    remove() { this.removed = true; },
    appendChild(child) { this.body.appendChild(child); }
  };
  group.body = {
    children: [],
    appendChild(row) { row.parentElement = this; this.children.push(row); }
  };
  rows.forEach(row => { row.parentElement = group; });
  return group;
}
function makeTools(children) {
  const tools = {
    children: [...children],
    firstElementChild: children[0] || null,
    parentElement: null,
    classList: classList(['wl-step-tools']),
    appendCalls: 0,
    querySelector(selector) {
      if (!selector.startsWith(':scope')) return null;
      if (this.children.length === 1 && this.children[0].classList.contains('tool-group')) return this.children[0];
      return null;
    },
    querySelectorAll(selector) {
      if (selector.includes('.tool-card-row')) {
        return this.children.filter(child => child.classList.contains('tool-card-row'));
      }
      if (selector.includes('.tool-group')) {
        return this.children.filter(child => child.classList.contains('tool-group'));
      }
      return [];
    },
    appendChild(child) {
      this.appendCalls += 1;
      this.children.push(child);
      this.firstElementChild = this.children[0] || null;
      child.parentElement = this;
    }
  };
  children.forEach(child => { child.parentElement = tools; });
  return tools;
}
const document = {
  createElement() {
    const group = {
      className: '',
      classList: classList([]),
      attrs: {},
      body: null,
      innerHTML: '',
      setAttribute(name, value) { this.attrs[name] = value; },
      getAttribute(name) { return this.attrs[name] || null; },
      querySelector(selector) { return selector === '.tg-rows' ? this.body : null; },
      querySelectorAll() { return []; },
      appendChild(child) { this.body.appendChild(child); },
      remove() {}
    };
    group.body = {
      children: [],
      appendChild(row) { row.parentElement = this; this.children.push(row); }
    };
    return group;
  }
};
const window = { _worklogDetailsExpandedByDefault: false };
function _toolI18n(key, fallback, ...args) { return fallback(...args); }
function li(name) { return `<i data-icon="${name}"></i>`; }
function esc(value) { return String(value).replace(/&/g, '&amp;').replace(/</g, '&lt;'); }
function _toolActionLabel() { return 'tool'; }
""" + production + r"""
const reuseRows = [makeRow('shell', true, 'shell'), makeRow('read', true, 'read')];
const existingGroup = makeGroup(reuseRows, true);
const reuseTools = makeTools([existingGroup]);
_syncToolRowsContainer(reuseTools, false);
const reuseSummary = _toolWorklogSummary(reuseRows, { live: false, toolCount: reuseRows.length });
const reuse = {
  sameGroup: reuseTools.firstElementChild === existingGroup,
  sameRows: existingGroup.querySelectorAll('.tool-card-row').every((row, i) => row === reuseRows[i]),
  label: existingGroup.label.textContent,
  expectedSummary: reuseSummary,
  icon: existingGroup.icon.innerHTML,
  expectedIcon: _toolGroupIcon(reuseRows),
  disclosure: existingGroup.getAttribute('data-tool-group-disclosure-key'),
  appendCalls: reuseTools.appendCalls
};
const rebuildRows = [makeRow('shell', false, 'shell'), makeRow('write', true, 'write')];
const rebuildTools = makeTools(rebuildRows);
_syncToolRowsContainer(rebuildTools, false);
const newGroup = rebuildTools.firstElementChild;
const rebuildSummary = _toolWorklogSummary(rebuildRows, { live: false, toolCount: rebuildRows.length });
const rebuild = {
  createdGroup: newGroup !== rebuildRows[0] && newGroup.className.includes('tool-group'),
  rowsMoved: newGroup.body.children.length === 2 && newGroup.body.children.every((row, i) => row === rebuildRows[i]),
  summaryRendered: newGroup.innerHTML.includes(esc(rebuildSummary)),
  disclosure: newGroup.getAttribute('data-tool-group-disclosure-key'),
  appendCalls: rebuildTools.appendCalls
};
const singleRow=makeRow('shell',false,'shell');
const singleTools=makeTools([singleRow]);
_syncToolRowsContainer(singleTools,false);
const single={
  detached:singleRow.removed,
  sameNode:singleTools.firstElementChild===singleRow,
  childCount:singleTools.children.length,
};
console.log(JSON.stringify({ reuse, rebuild, single }));
"""
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@_node_tests
def test_unchanged_tool_group_summary_is_reused_in_place():
    result = _run_sync_scenarios()
    reuse = result["reuse"]
    assert reuse["sameGroup"], reuse
    assert reuse["sameRows"], reuse
    assert reuse["label"] == reuse["expectedSummary"], reuse
    assert reuse["icon"] == reuse["expectedIcon"], reuse
    assert reuse["disclosure"] == "group", reuse
    assert reuse["appendCalls"] == 0, reuse


@_node_tests
def test_changed_tool_group_is_rebuilt_with_current_summary():
    result = _run_sync_scenarios()
    rebuild = result["rebuild"]
    assert rebuild["createdGroup"], rebuild
    assert rebuild["rowsMoved"], rebuild
    assert rebuild["summaryRendered"], rebuild
    assert rebuild["disclosure"] == "group", rebuild
    assert rebuild["appendCalls"] == 1, rebuild


@_node_tests
def test_already_direct_single_tool_row_is_not_detached():
    result = _run_sync_scenarios()
    assert result["single"] == {
        "detached": False,
        "sameNode": True,
        "childCount": 1,
    }, result["single"]
