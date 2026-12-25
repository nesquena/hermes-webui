"""Exercise shipped task handlers against two boards with overlapping IDs."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.js_source_extract import extract_function


ROOT = Path(__file__).resolve().parents[1]


def run_case(tmp_path, body):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for production handler checks")
    source = (ROOT / "static/panels.js").read_text(encoding="utf-8")
    names = [
        "loadKanbanBoards",
        "switchKanbanBoard",
        "closeKanbanTaskDetail",
        "loadKanbanTask",
        "addKanbanComment",
        "addKanbanDependency",
        "removeKanbanDependency",
        "blockKanbanTask",
        "unblockKanbanTask",
        "updateKanbanTask",
        "openKanbanEdit",
        "submitKanbanTaskModal",
        "closeKanbanTaskModal",
        "_kanbanBoardQuery",
        "_kanbanSelectBoard",
        "_kanbanCaptureTaskAction",
        "_kanbanTaskActionCurrent",
        "refreshKanbanEvents",
        "_scheduleKanbanRefresh",
        "_kanbanSelectedTaskIds",
        "bulkUpdateKanban",
    ]
    functions = []
    for name in names:
        prefix = (
            "async function" if "async function " + name + "(" in source else "function"
        )
        if prefix + " " + name + "(" in source:
            functions.append(extract_function(source, name, prefix=prefix))
    script = (
        "\n".join(functions)
        + r"""
let _kanbanCurrentBoard = 'a', _kanbanCurrentTaskId = null, _kanbanTaskView = null;
let _kanbanBoardsList, _kanbanLatestEventId = 0, _kanbanBoardMenuOpen = false;
let _kanbanTaskModalContext = null, _kanbanTaskModalMode = 'create';
let _kanbanTaskModalEditingId = null, _kanbanTaskModalInitialDisplayedStatus = null;
let _kanbanTaskModalFocusCleanup = null, _currentPanel = 'kanban';
let _kanbanRefreshScheduled = false, _kanbanRefreshPendingTaskIds = new Set();
let saved = 'a', serverCurrent = 'a', requests = [], pending = null;
const elements = new Map(), toasts = [];
function element(id) {
  if (!elements.has(id)) elements.set(id, {value: '', hidden: false, style: {}, dataset: {},
    textContent: '', disabled: false, focus(){}, select(){},
    querySelectorAll(){return id === 'kanbanBoard' ? cards : [];}, classList:{remove(){}}});
  return elements.get(id);
}
const cards = [];
const document = {getElementById: element, removeEventListener(){}, addEventListener(){},
  querySelectorAll(){return cards.filter(card => card.selected);}};
const $ = element;
const t = key => key, showToast = (...args) => toasts.push(args);
const _kanbanGetSavedBoard = () => saved, _kanbanSetSavedBoard = value => {saved = value;};
const _renderKanbanBoardMenu = () => {}, _kanbanStopPolling = () => {}, _kanbanStartPolling = () => {};
const _closeMobileSidebarAfterPanelSelection = () => {}, _kanbanTaskTitle = task => task.title;
const _kanbanRenderTaskDetail = data => data.task.title;
const _kanbanEditableStatusFor = () => 'todo', _kanbanSetTaskModalStatusHint = () => {};
const _kanbanSetTaskModalLabels = () => {}, _kanbanPopulateTenantDatalist = () => {};
const _kanbanPopulateAssigneeSelect = async () => {}, _trapModalFocus = () => () => {};
const _kanbanTaskModalKey = () => {};
const _kanbanResetTaskModalFields = values => {
  element('kanbanTaskModalTitleInput').value = values.title || '';
  element('kanbanTaskModalStatus').value = values.status || '';
};
let holdReload = false, reloadPending = null, reloadAction = null;
const loadKanban = async () => {
  if (reloadAction) {const action = reloadAction; reloadAction = null; await action();}
  if (holdReload) await new Promise(resolve => {reloadPending = resolve;});
};
const timers = [];
const setTimeout = callback => {timers.push(callback); return timers.length;};
let hold = null, rejectWrite = false;
const writes = {a: [], b: [], default: []};
async function api(path, options = {}) {
  const url = new URL(path, 'http://fixture');
  const board = url.searchParams.get('board') || serverCurrent;
  requests.push([url.pathname, board, options.method || 'GET']);
  if (hold && hold(path, options)) await new Promise(resolve => {pending = resolve;});
  if (options.method && options.method !== 'GET' && !url.pathname.endsWith('/switch')) {
    if (rejectWrite) throw new Error('fixture write refused');
    writes[board].push(url.pathname);
  }
  if (url.pathname === '/api/kanban/boards') return {
    boards: ['default','a','b'].map(slug => ({slug, name: slug})), current: serverCurrent};
  if (url.pathname === '/api/kanban/events') return {
    events: [{task_id: 'shared'}], latest_event_id: 2};
  if (url.pathname.endsWith('/switch')) {serverCurrent = url.pathname.split('/')[4]; return {};}
  const id = url.pathname.match(/\/tasks\/([^/]+)/)?.[1] || 'shared';
  return {task: {id, title: 'Task from ' + board, status: 'todo'}};
}
async function changeBoard(board) {
  saved = serverCurrent = board;
  await loadKanbanBoards();
}
(async () => {
"""
        + body
        + r"""
})().then(result => console.log(JSON.stringify(result))).catch(error => {
  console.error(error.stack); process.exit(1);
});
"""
    )
    path = tmp_path / "task-board.cjs"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run(
        [node, str(path)], capture_output=True, text=True, timeout=30, check=True
    )
    return json.loads(result.stdout)


@pytest.mark.parametrize("initial", ["a", "default"])
@pytest.mark.parametrize("change", ["refresh", "explicit"])
def test_board_change_invalidates_open_detail(tmp_path, initial, change):
    result = run_case(
        tmp_path,
        """
      _kanbanCurrentBoard = saved = serverCurrent = INITIAL;
      await loadKanbanTask('shared');
      if (CHANGE === 'explicit') await switchKanbanBoard('b');
      else await changeBoard('b');
      return {task: _kanbanCurrentTaskId, visible: element('kanbanTaskPreview').style.display};
    """.replace("INITIAL", json.dumps(initial)).replace("CHANGE", json.dumps(change)),
    )
    assert result == {"task": None, "visible": "none"}


@pytest.mark.parametrize("stage", ["task", "log"])
def test_late_detail_response_cannot_reopen_other_board(tmp_path, stage):
    result = run_case(
        tmp_path,
        """
      hold = path => STAGE === 'log' ? path.includes('/log') : path.startsWith('/api/kanban/tasks/');
      const loading = loadKanbanTask('shared');
      while (!pending) await Promise.resolve();
      await changeBoard('b');
      hold = null; pending(); await loading;
      return {task: _kanbanCurrentTaskId, visible: element('kanbanTaskPreview').style.display,
        wrongReads: requests.filter(([path, board]) => path.includes('/tasks/') && board === 'b')};
    """.replace("STAGE", json.dumps(stage)),
    )
    assert result == {"task": None, "visible": "none", "wrongReads": []}


@pytest.mark.parametrize(
    "action",
    [
        "addKanbanComment('shared')",
        "addKanbanDependency('shared')",
        "removeKanbanDependency('parent','shared')",
        "blockKanbanTask('shared')",
        "unblockKanbanTask('shared')",
        "updateKanbanTask('shared',{status:'done'})",
    ],
)
@pytest.mark.parametrize("initial", ["a", "default"])
def test_late_action_keeps_write_owner_and_new_detail(tmp_path, action, initial):
    result = run_case(
        tmp_path,
        """
      _kanbanCurrentBoard = saved = serverCurrent = INITIAL;
      await loadKanbanTask('shared');
      element('kanbanCommentInput').value = 'original comment';
      element('kanbanDependencyInput').value = 'parent';
      hold = (path, options) => !!options.method;
      const writing = ACTION;
      while (!pending) await Promise.resolve();
      await changeBoard('b');
      await loadKanbanTask('shared');
      element('kanbanCommentInput').value = 'new B draft';
      requests = []; hold = null; pending(); await writing;
      return {writes, reads: requests, draft: element('kanbanCommentInput').value};
    """.replace("INITIAL", json.dumps(initial)).replace("ACTION", action),
    )
    assert len(result["writes"][initial]) == 1
    assert result["writes"]["b"] == []
    assert result["reads"] == []
    assert result["draft"] == "new B draft"


def test_task_editor_keeps_originating_board(tmp_path):
    result = run_case(
        tmp_path,
        """
      await openKanbanEdit('shared');
      await changeBoard('b');
      element('kanbanTaskModalTitleInput').value = 'edited A';
      await submitKanbanTaskModal();
      return {writes, wrongReads: requests.filter(([path, board, method]) =>
        path.includes('/tasks/') && board === 'b')};
    """,
    )
    assert result["writes"]["a"] == ["/api/kanban/tasks/shared"]
    assert result["writes"]["b"] == []
    assert result["wrongReads"] == []


@pytest.mark.parametrize(
    "action", ["addKanbanComment('shared')", "addKanbanDependency('shared')"]
)
def test_failed_write_preserves_input_and_error(tmp_path, action):
    result = run_case(
        tmp_path,
        """
      await loadKanbanTask('shared');
      element('kanbanCommentInput').value = 'unsent comment';
      element('kanbanDependencyInput').value = 'parent';
      rejectWrite = true;
      await ACTION;
      return {comment: element('kanbanCommentInput').value,
        dependency: element('kanbanDependencyInput').value, toasts, writes};
    """.replace("ACTION", action),
    )
    assert result["comment"] == "unsent comment"
    assert result["dependency"] == "parent"
    assert "fixture write refused" in result["toasts"][-1][0]
    assert result["writes"] == {"a": [], "b": [], "default": []}


def test_action_started_while_other_task_loads_cannot_steal_detail(tmp_path):
    result = run_case(
        tmp_path,
        """
      await loadKanbanTask('shared');
      hold = (path, options) => !options.method && path.includes('/tasks/other');
      const loading = loadKanbanTask('other');
      while (!pending) await Promise.resolve();
      await blockKanbanTask('shared');
      hold = null; pending(); await loading;
      return {task: _kanbanCurrentTaskId, text: element('kanbanTaskPreview').innerHTML};
    """,
    )
    assert result == {"task": "other", "text": "Task from a"}


def test_late_editor_save_cannot_close_replacement_editor(tmp_path):
    result = run_case(
        tmp_path,
        """
      await openKanbanEdit('shared');
      hold = (path, options) => !!options.method;
      const saving = submitKanbanTaskModal();
      while (!pending) await Promise.resolve();
      await openKanbanEdit('other');
      element('kanbanTaskModalTitleInput').value = 'newer unsent edit';
      hold = null; pending(); await saving;
      return {id: _kanbanTaskModalEditingId, title: element('kanbanTaskModalTitleInput').value,
        hidden: element('kanbanTaskModal').hidden};
    """,
    )
    assert result == {"id": "other", "title": "newer unsent edit", "hidden": False}


@pytest.mark.parametrize("initial", ["detail", "empty"])
@pytest.mark.parametrize(
    "new_intent", ["select", "dismiss", "select-dismiss", "editor"]
)
def test_save_reload_cannot_replace_newer_intent(tmp_path, initial, new_intent):
    result = run_case(
        tmp_path,
        """
      if (INITIAL === 'detail') await loadKanbanTask('shared');
      await openKanbanEdit('shared');
      holdReload = true;
      const saving = submitKanbanTaskModal();
      while (!reloadPending) await Promise.resolve();
      if (INTENT.startsWith('select')) await loadKanbanTask('other');
      if (INTENT.includes('dismiss')) closeKanbanTaskDetail();
      if (INTENT === 'editor') await openKanbanEdit('other');
      const expectedId = _kanbanCurrentTaskId;
      requests = [];
      holdReload = false; reloadPending(); await saving;
      return {id: _kanbanCurrentTaskId, expectedId,
        reads: requests.filter(([path]) => path.includes('/tasks/')),
        editing: _kanbanTaskModalEditingId, hidden: element('kanbanTaskModal').hidden};
    """.replace("INITIAL", json.dumps(initial)).replace(
            "INTENT", json.dumps(new_intent)
        ),
    )
    assert result["id"] == result["expectedId"]
    assert result["reads"] == []
    if new_intent == "editor":
        assert result["editing"] == "other"
        assert result["hidden"] is False


def test_save_without_new_intent_still_opens_saved_task(tmp_path):
    result = run_case(
        tmp_path,
        """
      await openKanbanEdit('shared');
      await submitKanbanTaskModal();
      return {id: _kanbanCurrentTaskId, hidden: element('kanbanTaskModal').hidden};
    """,
    )
    assert result == {"id": "shared", "hidden": True}


@pytest.mark.parametrize("initial", ["a", "default"])
@pytest.mark.parametrize("channel", ["poll", "sse"])
@pytest.mark.parametrize("change", ["refresh", "explicit"])
def test_maintainer_live_refresh_cannot_reopen_old_board(
    tmp_path, initial, channel, change
):
    result = run_case(
        tmp_path,
        """
      _kanbanCurrentBoard = saved = serverCurrent = INITIAL;
      await loadKanbanTask('shared');
      _kanbanLatestEventId = 1;
      requests = [];
      reloadAction = async () => {
        if (CHANGE === 'explicit') await switchKanbanBoard('b');
        else await changeBoard('b');
      };
      if (CHANNEL === 'poll') await refreshKanbanEvents();
      else {
        _scheduleKanbanRefresh([{task_id: 'shared'}]);
        await timers.pop()();
      }
      return {id: _kanbanCurrentTaskId,
        taskReads: requests.filter(([path]) => path.includes('/tasks/'))};
    """.replace("INITIAL", json.dumps(initial))
        .replace("CHANNEL", json.dumps(channel))
        .replace("CHANGE", json.dumps(change)),
    )
    assert result == {"id": None, "taskReads": []}


@pytest.mark.parametrize("initial", ["a", "default"])
@pytest.mark.parametrize("selected_card", [False, True])
def test_maintainer_bulk_fallback_drops_old_board_selection(
    tmp_path, initial, selected_card
):
    result = run_case(
        tmp_path,
        """
      _kanbanCurrentBoard = saved = serverCurrent = INITIAL;
      await loadKanbanTask('shared');
      if (SELECTED) {
        const card = {selected: true, dataset: {kanbanTaskId: 'shared'}};
        card.classList = {remove(){card.selected = false;}};
        cards.push(card);
      }
      await changeBoard('b');
      element('kanbanBulkStatus').value = 'done';
      await bulkUpdateKanban();
      return {id: _kanbanCurrentTaskId, selected: _kanbanSelectedTaskIds(), writes};
    """.replace("INITIAL", json.dumps(initial)).replace(
            "SELECTED", json.dumps(selected_card)
        ),
    )
    assert result == {
        "id": None,
        "selected": [],
        "writes": {"a": [], "b": [], "default": []},
    }


@pytest.mark.parametrize("initial", ["a", "default"])
def test_maintainer_bulk_fallback_still_updates_current_task(tmp_path, initial):
    result = run_case(
        tmp_path,
        """
      _kanbanCurrentBoard = saved = serverCurrent = INITIAL;
      await loadKanbanTask('shared');
      element('kanbanBulkStatus').value = 'done';
      await bulkUpdateKanban();
      return writes;
    """.replace("INITIAL", json.dumps(initial)),
    )
    assert result[initial] == ["/api/kanban/tasks/bulk"]
    assert result["b"] == []
