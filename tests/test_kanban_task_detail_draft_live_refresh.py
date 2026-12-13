"""Kanban task detail keeps the reader's unsent draft across same-task re-renders.

A live worker event for the open task (SSE `_scheduleKanbanRefresh` or the poll
fallback `refreshKanbanEvents`) calls `loadKanbanTask(_kanbanCurrentTaskId)`,
which rebuilds `#kanbanTaskPreview` with `innerHTML`. That used to replace the
comment textarea and dependency input with empty ones, erasing whatever the
reader was typing and dropping focus.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.js_source_extract import extract_function

ROOT = Path(__file__).resolve().parents[1]
PANELS = (ROOT / "static" / "panels.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is required")


def _draft_fields_const() -> str:
    match = re.search(r"^const KANBAN_DETAIL_DRAFT_FIELDS = \[[^\]]*\];$", PANELS, re.M)
    assert match, "KANBAN_DETAIL_DRAFT_FIELDS not found in static/panels.js"
    return match.group(0)


HARNESS = r"""
let active = null;
function makeField(id, tag) {
  return {
    id, tag, value: '', style: {}, selectionStart: 0, selectionEnd: 0,
    focus() { active = this; },
    setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; },
  };
}
let fields = {};
const preview = {
  style: {display: 'none'},
  _html: '',
  get innerHTML() { return this._html; },
  // Every render creates fresh, empty form controls, like the real DOM does.
  set innerHTML(html) {
    this._html = html;
    if (active && fields[active.id] === active) active = null;
    fields = {};
    if (html.includes('kanbanCommentInput')) fields.kanbanCommentInput = makeField('kanbanCommentInput', 'textarea');
    if (html.includes('kanbanDependencyInput')) fields.kanbanDependencyInput = makeField('kanbanDependencyInput', 'input');
  },
};
global.document = {
  get activeElement() { return active; },
  getElementById(id) { return fields[id] || null; },
};
function $(id) { return id === 'kanbanTaskPreview' ? preview : null; }
function t(k) { return k; }
function showToast() {}
function _closeMobileSidebarAfterPanelSelection() {}
let board = 'ops';
function _kanbanBoardQuery() { return '?board=' + board; }
function _kanbanTaskTitle(task) { return task.title || task.id; }
function _kanbanRenderTaskDetail(data) {
  return `<div data-task="${data.task.id}"><input id="kanbanDependencyInput"><textarea id="kanbanCommentInput"></textarea></div>`;
}
let finishPost;
const posted = [];
async function api(url, opts) {
  if (opts && opts.method === 'POST') { posted.push(JSON.parse(opts.body));
    if (finishPost) return new Promise((resolve, reject) => { finishPost = {resolve, reject}; });
    return {ok: true}; }
  const m = url.match(/\/api\/kanban\/tasks\/([^/?]+)/);
  return {task: {id: decodeURIComponent(m[1]), title: 'Task'}};
}
let _kanbanCurrentTaskId = null;
__SOURCE__
function snap() {
  const c = fields.kanbanCommentInput, d = fields.kanbanDependencyInput;
  return {
    comment: c.value, dependency: d.value,
    focused: active ? active.id : null,
    selection: c.selectionStart + ':' + c.selectionEnd,
    height: c.style.height || '',
  };
}
(async () => {
  const out = {};
  await loadKanbanTask('t_a');
  const c = fields.kanbanCommentInput;
  c.value = 'half-typed review note';
  c.focus();
  c.setSelectionRange(4, 9);
  c.style.height = '96px';
  fields.kanbanDependencyInput.value = 't_parent';
  // Live refresh for the open task (what the SSE / poll paths call).
  await loadKanbanTask(_kanbanCurrentTaskId);
  out.liveRefresh = snap();
  await loadKanbanTask(_kanbanCurrentTaskId);
  out.secondRefresh = snap();
  // Posting the comment clears it before the reload; the reload must not resurrect it.
  await addKanbanComment('t_a');
  out.afterPost = snap();
  out.posted = posted;
  // Opening a different task must not carry the previous task's draft over.
  fields.kanbanCommentInput.value = 'note for A only';
  fields.kanbanCommentInput.focus();
  await loadKanbanTask('t_b');
  out.otherTask = snap();
  console.log(JSON.stringify(out));
})().catch(e => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
"""


def _run(harness=HARNESS):
    source = "\n".join([
        _draft_fields_const(),
        extract_function(PANELS, "_kanbanCaptureDetailDrafts"),
        extract_function(PANELS, "_kanbanRestoreDetailDrafts"),
        extract_function(PANELS, "loadKanbanTask", prefix="async function"),
        extract_function(PANELS, "addKanbanDependency", prefix="async function"),
        extract_function(PANELS, "addKanbanComment", prefix="async function"),
    ])
    result = subprocess.run(
        [NODE, "-e", harness.replace("__SOURCE__", source)],
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip())


def test_same_task_live_refresh_keeps_draft_focus_and_selection():
    out = _run()
    assert out["liveRefresh"] == {
        "comment": "half-typed review note",
        "dependency": "t_parent",
        "focused": "kanbanCommentInput",
        "selection": "4:9",
        "height": "96px",
    }
    assert out["secondRefresh"] == out["liveRefresh"]


def test_posted_comment_is_not_restored_by_the_follow_up_reload():
    out = _run()
    assert out["posted"] == [{"body": "half-typed review note"}]
    assert out["afterPost"]["comment"] == ""
    assert out["afterPost"]["dependency"] == "t_parent"


def test_opening_another_task_does_not_carry_the_draft_over():
    out = _run()
    assert out["otherTask"]["comment"] == ""
    assert out["otherTask"]["dependency"] == ""
    assert out["otherTask"]["focused"] is None


@pytest.mark.parametrize("field", ["kanbanCommentInput", "kanbanDependencyInput"])
@pytest.mark.parametrize("action", ["refresh-first", "success-first", "edited", "failed", "other-task", "other-board"])
def test_post_completion_only_clears_matching_draft(field, action):
    scenario = HARNESS.split("  const out = {};")[0] + """
      const field = __FIELD__, action = __ACTION__;
      await loadKanbanTask('t_a');
      fields[field].value = 't_parent';
      finishPost = true;
      const pending = field === 'kanbanCommentInput' ? addKanbanComment('t_a') : addKanbanDependency('t_a');
      if (action !== 'success-first') await loadKanbanTask('t_a');
      if (action === 'other-task') await loadKanbanTask('t_b');
      if (action === 'other-board') board = 'new';
      if (action.startsWith('other-')) fields[field].value = 't_parent';
      if (action === 'edited') fields[field].value = 'new text';
      if (action === 'failed') finishPost.reject(new Error('failed'));
      else finishPost.resolve({});
      await pending;
      if (action === 'success-first') await loadKanbanTask('t_a');
      console.log(JSON.stringify({value: fields[field].value, task: _kanbanCurrentTaskId}));
    })();
    """
    result = _run(scenario.replace("__FIELD__", json.dumps(field)).replace("__ACTION__", json.dumps(action)))
    expected = {"refresh-first": "", "success-first": "", "edited": "new text"}
    assert result["value"] == expected.get(action, "t_parent")
    assert result["task"] == ("t_b" if action == "other-task" else "t_a")
