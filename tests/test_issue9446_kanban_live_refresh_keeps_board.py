"""#9446: a live Kanban update must not blank the board or reset its scroll."""

import json
import subprocess
from pathlib import Path

from tests.js_source_extract import extract_function

REPO_ROOT = Path(__file__).resolve().parents[1]
PANELS = (REPO_ROOT / "static" / "panels.js").read_text(encoding="utf-8")


def _body(name, prefix="function"):
    return extract_function(PANELS, name, prefix=prefix)


def test_live_refresh_paths_reload_without_loading_placeholder():
    for src in (
        _body("refreshKanbanEvents", prefix="async function"),
        _body("_scheduleKanbanRefresh"),
    ):
        assert "loadKanban(true)" not in src
        assert "await loadKanban();" in src


def test_board_switch_still_shows_loading_placeholder():
    assert "if (animate && board) board.innerHTML" in _body("loadKanban", prefix="async function")
    switch_src = _body("switchKanbanBoard", prefix="async function")
    assert "await loadKanban(true);" in switch_src


def test_render_brackets_markup_swap_with_scroll_snapshot():
    render = _body("_kanbanRenderBoard")
    snap = render.index("_kanbanScrollSnapshot(board)")
    swap = render.index("board.innerHTML = _kanbanLanesByProfile")
    restore = render.index("_kanbanRestoreScroll(board, scroll)")
    assert snap < swap < restore


# Minimal DOM: innerHTML builds fresh element objects (scroll 0), like a real swap.
FAKE_DOM = r"""
const VOID = new Set(['br','img','input','hr','meta','link']);
function mkEl(tag, attrs, parent){
  const el = {tagName: tag, parent, children: [], scrollLeft: 0, scrollTop: 0, dataset: {}, className: ''};
  for (const m of attrs.matchAll(/([\w-]+)="([^"]*)"/g)) {
    if (m[1] === 'class') el.className = m[2];
    else if (m[1].startsWith('data-')) el.dataset[m[1].slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = m[2];
  }
  el.classList = {contains: c => el.className.split(/\s+/).includes(c), toggle(){}};
  el.closest = sel => {
    const attr = sel.match(/^\[([\w-]+)\]$/)[1].slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    for (let n = el; n; n = n.parent) if (n.dataset && attr in n.dataset) return n;
    return null;
  };
  return el;
}
function all(root){ const out = []; (function walk(n){ n.children.forEach(c => { out.push(c); walk(c); }); })(root); return out; }
function matches(el, sel){ return sel.split(',').some(s => s.trim().slice(1).split('.').every(c => el.classList.contains(c))); }
const board = mkEl('div', 'class="kanban-board" id="kanbanBoard"', null);
board.querySelectorAll = sel => all(board).filter(el => matches(el, sel));
Object.defineProperty(board, 'innerHTML', {set(html){
  board.children = []; let cur = board;
  for (const m of html.matchAll(/<(\/?)([a-zA-Z]+)([^>]*)>/g)) {
    if (m[1]) { cur = cur.parent || board; continue; }
    const el = mkEl(m[2], m[3], cur); cur.children.push(el);
    if (!VOID.has(m[2]) && !m[3].endsWith('/')) cur = el;
  }
}});
"""


def _run(script):
    out = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
    return json.loads(out.stdout)


def test_rerender_keeps_board_lane_and_column_scroll():
    fns = "\n".join(
        _body(n)
        for n in (
            "_kanbanLaneKey", "_kanbanLaneLabel", "_kanbanLaneNames", "_kanbanRenderColumn",
            "_kanbanRenderProfileLanes", "_kanbanRenderBoard", "_kanbanScrollKey",
            "_kanbanScrollScope", "_kanbanScrollSnapshot", "_kanbanRestoreScroll",
        )
    )
    script = FAKE_DOM + r"""
const KANBAN_UNASSIGNED_LANE = '__unassigned__';
const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const jsArg = v => esc(JSON.stringify(String(v)));
const t = k => k;
const $ = id => id === 'kanbanBoard' ? board : null;
const _kanbanColumnLabel = n => n;
const _kanbanCard = task => `<article class="kanban-card" data-task-id="${esc(task.id)}">${esc(task.id)}</article>`;
const _kanbanRenderSidebar = () => {};
let _kanbanLanesByProfile = true;
let _kanbanBoard;
let _kanbanCurrentBoard = null;
const S = {activeProfile: 'default'};
const _kanbanVisibleTasks = () => _kanbanBoard.columns;
""" + fns + r"""
const cards = (n, assignee, p) => Array.from({length: n}, (_, i) => ({id: p + i, assignee}));
_kanbanBoard = {columns: [
  {name: 'triage', tasks: cards(3, 'alice', 't')},
  {name: 'ready', tasks: cards(8, 'alice', 'r').concat(cards(2, 'bob', 'b'))},
  {name: 'blocked', tasks: []},
]};
const find = (lane, status) => {
  const laneEl = board.querySelectorAll('.kanban-board-in-lane').find(el => el.parent.dataset.kanbanLane === lane);
  if (!status) return laneEl;
  return board.querySelectorAll('.kanban-column-body').find(el => el.parent.dataset.kanbanStatus === status && el.closest('[data-kanban-lane]') === laneEl.parent);
};
const result = {};
_kanbanRenderBoard();
board.scrollTop = 40;
find('alice').scrollLeft = 500;
find('alice', 'ready').scrollTop = 200;
const oldReady = find('alice', 'ready');
// Live update: one Ready card moves to Blocked.
_kanbanBoard.columns[1].tasks.shift();
_kanbanBoard.columns[2].tasks.push({id: 'r0', assignee: 'alice'});
_kanbanRenderBoard();
result.lanes = {
  replaced: find('alice', 'ready') !== oldReady,
  boardTop: board.scrollTop,
  aliceLeft: find('alice').scrollLeft,
  aliceReadyTop: find('alice', 'ready').scrollTop,
  bobLeft: find('bob').scrollLeft,
  bobReadyTop: find('bob', 'ready').scrollTop,
};
_kanbanLanesByProfile = false;
_kanbanRenderBoard();
board.scrollLeft = 808;
board.querySelectorAll('.kanban-column-body').find(el => el.parent.dataset.kanbanStatus === 'ready').scrollTop = 120;
_kanbanBoard.columns[1].tasks.shift();
_kanbanRenderBoard();
result.consolidated = {
  boardLeft: board.scrollLeft,
  readyTop: board.querySelectorAll('.kanban-column-body').find(el => el.parent.dataset.kanbanStatus === 'ready').scrollTop,
  triageTop: board.querySelectorAll('.kanban-column-body').find(el => el.parent.dataset.kanbanStatus === 'triage').scrollTop,
};
const readyBody = () => board.querySelectorAll('.kanban-column-body').find(el => el.parent.dataset.kanbanStatus === 'ready');
const scrolled = () => ({boardLeft: board.scrollLeft, readyTop: readyBody().scrollTop});
// Another profile (same board slug) or another board must not inherit offsets.
S.activeProfile = 'work';
_kanbanRenderBoard();
result.profileSwitch = scrolled();
board.scrollLeft = 300; readyBody().scrollTop = 90;
_kanbanCurrentBoard = 'ops';
_kanbanRenderBoard();
result.boardSwitch = scrolled();
process.stdout.write(JSON.stringify(result));
"""
    result = _run(script)
    assert result["lanes"] == {
        "replaced": True, "boardTop": 40, "aliceLeft": 500, "aliceReadyTop": 200,
        "bobLeft": 0, "bobReadyTop": 0,
    }
    assert result["consolidated"] == {"boardLeft": 808, "readyTop": 120, "triageTop": 0}
    assert result["profileSwitch"] == {"boardLeft": 0, "readyTop": 0}
    assert result["boardSwitch"] == {"boardLeft": 0, "readyTop": 0}


def test_live_refresh_never_sends_an_old_card_action_to_a_new_board():
    source = "\n".join([
        _body("_scheduleKanbanRefresh"), _body("_kanbanBoardQuery"),
        _body("closeKanbanTaskDetail"),
        *(_body(name, "async function") for name in ("loadKanban", "loadKanbanBoards", "blockKanbanTask")),
    ])
    if "function _kanbanScrollScope(" in PANELS:
        source += "\n" + _body("_kanbanScrollScope")
    result = _run(source + r"""
const board = {innerHTML: 'alpha-task', dataset: {kanbanScrollScope:'default\u0000alpha'}, querySelectorAll:()=>[]};
const $ = id => id === 'kanbanBoard' ? board : null;
const document = {getElementById: id => id === 'kanbanBoardSwitcher' ? {} : null};
let _kanbanCurrentBoard = 'alpha', _kanbanBoard = {columns:[]}, _kanbanBoardsList;
let _kanbanLatestEventId = 1, _kanbanCurrentTaskId = null;
let _kanbanRefreshScheduled = false, _kanbanRefreshPendingTaskIds = new Set();
let _currentPanel = 'kanban', refresh;
const setTimeout = fn => { refresh = fn; };
const esc = s => s, t = s => s;
const _kanbanGetSavedBoard = () => 'alpha', _kanbanSetSavedBoard = () => {};
const _renderKanbanBoardMenu = () => {};
const actions = [];
const showToast = () => {};
async function api(url, opts) {
  if (url === '/api/kanban/boards') return {boards:[{slug:'beta'}], current:'beta'};
  if (opts && opts.method === 'POST') { actions.push(url); return; }
  if (url !== '/api/kanban/config?board=beta') throw Error(url);
  // The board list resolved before beta's data. Click the old card if still offered.
  if (board.innerHTML === 'alpha-task') blockKanbanTask('alpha-task');
  console.log(JSON.stringify({board:_kanbanCurrentBoard, actions}));
  return new Promise(()=>{});
}
_scheduleKanbanRefresh([{task_id:'alpha-task'}]);
refresh();
""")
    assert result == {"board": "beta", "actions": []}
