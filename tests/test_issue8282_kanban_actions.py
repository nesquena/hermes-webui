"""Behavioural tests for the #8282 Kanban follow-ups.

``tests/test_kanban_board_ui.py`` only greps the source and CSS, so it cannot
prove *which* task actions a card actually offers, whether cancelling the note
prompt leaves the server alone, or whether a refresh resets the reader's
horizontal position. These tests extract the real functions from
``static/panels.js`` and execute them under node with stubbed bridge calls, so
each guarantee below is pinned to observed behaviour rather than to source
shape.

Covered:
  * the offered action set follows the card's current status (a move the
    Agent's verb refuses is not rendered);
  * cancelling the note prompt sends no request at all (detail / drag / bulk);
  * a submitted note reaches the bridge verbatim as ``reason``;
  * an omitted note leaves the request without a ``reason`` field;
  * the initial Ready anchor runs once and a refresh keeps the reader's
    horizontal position — including a deliberate scroll back to 0, which must
    not be mistaken for "no saved position" and replaced by the anchor.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.js_source_extract import extract_function

REPO_ROOT = Path(__file__).parent.parent.resolve()
PANELS_JS = REPO_ROOT / "static" / "panels.js"

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _extract_kanban_consts(js: str) -> str:
    """Lift every top-level ``const KANBAN_* = ...`` declaration verbatim.

    Handles both one-line arrays and the multi-line guard table, so the same
    driver builder works for the intermediate commit states (where only some of
    these constants exist yet) without hard-coding a marker pair.
    """
    lines = js.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        if re.match(r"^const KANBAN_[A-Z_]+ = ", lines[i]):
            chunk = [lines[i]]
            depth = lines[i].count("{") + lines[i].count("[") - lines[i].count("}") - lines[i].count("]")
            i += 1
            while depth > 0 and i < len(lines):
                chunk.append(lines[i])
                depth += lines[i].count("{") + lines[i].count("[") - lines[i].count("}") - lines[i].count("]")
                i += 1
            out.append("\n".join(chunk))
        else:
            i += 1
    assert out, "no top-level KANBAN_* constants found in static/panels.js"
    return "\n\n".join(out)

EXTRACTED_FUNCTIONS = [
    "_kanbanTransitionNeedsNote",
    "_kanbanMoveHint",
    "_kanbanStatusActionsFor",
    "_kanbanTransitionBody",
    "_kanbanReasonOnlyBody",
    "_kanbanNotePrompt",
    "_kanbanRenderColumn",
    "_kanbanScrollTargets",
    "_kanbanAllScrollHosts",
    "_kanbanLaneScrollHosts",
    "_kanbanBoardScrollPositions",
    "_kanbanAnchorScrollHost",
    "_kanbanBoardScrollPosition",
    "_kanbanRememberBoardScroll",
    "_kanbanRenderBoard",
    "_kanbanRenderTaskDetail",
    "_kanbanApplyBoardScroll",
]

# extract_function() returns the slice starting at its marker, so an async
# function must be lifted with the "async function" prefix or the `await`
# bodies land outside an async scope.
EXTRACTED_ASYNC_FUNCTIONS = [
    "updateKanbanTask",
    "blockKanbanTask",
    "bulkUpdateKanban",
    "dropKanbanTask",
]

STUBS = r"""
let _kanbanCurrentBoard = null;
const __calls = [];
const __state = {bulkStatus: 'scheduled', renderBoard: null};

function api(path, opts){
  __calls.push({path: path, opts: opts || null});
  if (path.indexOf('/bulk') >= 0) return Promise.resolve({results: []});
  return Promise.resolve({task: {id: 't_1', status: 'ready'}});
}
function loadKanban(){ return Promise.resolve(); }
function loadKanbanTask(){ return Promise.resolve(); }
function showToast(){}
function t(key){ return key; }
function esc(v){ return v == null ? '' : String(v); }
function jsArg(v){ return JSON.stringify(v); }
function _kanbanBoardQuery(){ return _kanbanCurrentBoard ? '?board=' + encodeURIComponent(_kanbanCurrentBoard) : ''; }
function _kanbanColumnLabel(name){ return name; }
function _kanbanCard(){ return '<article class="kanban-card"></article>'; }
function _kanbanSuppressNextCardClick(){}
function clearKanbanDrop(){}
function _kanbanSelectedTaskIds(){ return ['t_1', 't_2']; }
function $(id){
  if (id === 'kanbanBoard') return __state.renderBoard;
  if (id === 'kanbanSummary') return null;
  return id === 'kanbanBulkStatus' ? {value: __state.bulkStatus} : null;
}
function _kanbanVisibleTasks(){ return (_kanbanBoard && _kanbanBoard.columns) || []; }
function _kanbanRenderSidebar(){}
function _kanbanEmptyBoardHtml(){ return '<div class="main-view-empty"></div>'; }
function _kanbanHiddenByFiltersHtml(){ return '<div class="main-view-empty"></div>'; }
function _kanbanRenderProfileLanes(columns){ return columns.map(_kanbanRenderColumn).join(''); }
function _kanbanTaskTitle(task){ return (task && task.title) || 'x'; }
function _kanbanTaskBody(task){ return (task && task.body) || ''; }
function _kanbanTaskMeta(){ return []; }
function _kanbanCommentHtml(){ return ''; }
function _kanbanEventHtml(){ return ''; }
function _kanbanLinksHtml(){ return ''; }
function _kanbanRunHtml(){ return ''; }
function _kanbanDetailSection(){ return ''; }
function _kanbanRenderMarkdown(v){ return esc(v); }

function __dragEvent(taskId){
  return {
    prevented: false,
    preventDefault(){ this.prevented = true; },
    stopPropagation(){},
    dataTransfer: {getData(){ return taskId; }},
  };
}
"""

SCENARIOS = r"""
(async () => {
  const out = {};
  const STATUSES = ['triage', 'todo', 'scheduled', 'ready', 'running',
                    'blocked', 'review', 'done', 'archived'];

  out.matrix = {};
  STATUSES.forEach(s => {
    out.matrix[s] = typeof _kanbanStatusActionsFor === 'function'
      ? _kanbanStatusActionsFor({status: s}) : null;
  });

  out.render = {};
  STATUSES.forEach(s => {
    out.render[s] = typeof _kanbanRenderTaskDetail === 'function'
      ? _kanbanRenderTaskDetail({task: {id: 't_1', status: s}}) : '';
  });

  const run = async (label, fn) => {
    __calls.length = 0;
    await fn();
    out[label] = __calls.map(c => ({
      path: c.path,
      method: c.opts && c.opts.method,
      body: c.opts && c.opts.body,
    }));
  };

  // detail entry point (the status-move button)
  _kanbanNotePrompt = async () => 'waiting on upstream release';
  await run('detail_note', () => updateKanbanTask('t_1', {status: 'scheduled'}));
  _kanbanNotePrompt = async () => '';
  await run('detail_empty', () => updateKanbanTask('t_1', {status: 'scheduled'}));
  _kanbanNotePrompt = async () => null;
  await run('detail_cancel', () => updateKanbanTask('t_1', {status: 'scheduled'}));

  // drag entry point
  _kanbanNotePrompt = async () => 'hold until the release lands';
  await run('drag_note', () => dropKanbanTask(__dragEvent('t_1'), 'scheduled'));
  _kanbanNotePrompt = async () => '  ';
  await run('drag_blank', () => dropKanbanTask(__dragEvent('t_1'), 'scheduled'));
  _kanbanNotePrompt = async () => null;
  await run('drag_cancel', () => dropKanbanTask(__dragEvent('t_1'), 'scheduled'));

  // bulk entry point
  _kanbanNotePrompt = async () => 'freeze while we triage';
  await run('bulk_note', () => bulkUpdateKanban());
  _kanbanNotePrompt = async () => '';
  await run('bulk_empty', () => bulkUpdateKanban());
  _kanbanNotePrompt = async () => null;
  await run('bulk_cancel', () => bulkUpdateKanban());

  // contextual Block button
  _kanbanNotePrompt = async () => 'needs credentials';
  await run('block_note', () => blockKanbanTask('t_1'));
  _kanbanNotePrompt = async () => '';
  await run('block_empty', () => blockKanbanTask('t_1'));
  _kanbanNotePrompt = async () => null;
  await run('block_cancel', () => blockKanbanTask('t_1'));

  // A live refresh may switch boards while the note dialog is open. The
  // original task id belongs to the board that opened the dialog; submitting
  // against the new board must be refused rather than sending a cross-board id.
  const boardSwitch = async (label, fn) => {
    __calls.length = 0;
    _kanbanCurrentBoard = 'board-a';
    _kanbanNotePrompt = async () => { _kanbanCurrentBoard = 'board-b'; return 'note'; };
    await fn();
    out[label] = __calls.map(c => ({path: c.path, method: c.opts && c.opts.method, body: c.opts && c.opts.body}));
  };
  await boardSwitch('detail_board_switch', () => updateKanbanTask('t_1', {status: 'scheduled'}));
  await boardSwitch('bulk_board_switch', () => bulkUpdateKanban());
  await boardSwitch('block_board_switch', () => blockKanbanTask('t_1'));

  // Control: when the board did not change, the request is pinned to it.
  __calls.length = 0;
  _kanbanCurrentBoard = 'board-a';
  _kanbanNotePrompt = async () => 'note';
  await updateKanbanTask('t_1', {status: 'scheduled'});
  out.detail_same_board = __calls.map(c => c.path);

  // initial Ready anchor + refresh behaviour
  const makeBoard = () => ({
    scrollLeft: 0,
    scrollWidth: 2000,
    clientWidth: 900,
    querySelector: () => ({getBoundingClientRect: () => ({left: 800, right: 1060})}),
    getBoundingClientRect: () => ({left: 0, right: 900}),
  });
  if (typeof _kanbanApplyBoardScroll === 'function') {
    _kanbanCurrentBoard = null;
    const board = makeBoard();
    _kanbanApplyBoardScroll(board, 0);
    out.anchor_first = board.scrollLeft;

    const anchored = board.scrollLeft;
    board.scrollLeft = 0; // an innerHTML swap can clamp it back
    _kanbanApplyBoardScroll(board, anchored);
    out.anchor_after_refresh = board.scrollLeft;

    board.scrollLeft = 300; // the reader scrolled somewhere else
    const readerPos = board.scrollLeft;
    board.scrollLeft = 0;
    _kanbanApplyBoardScroll(board, readerPos);
    out.anchor_after_reader_refresh = board.scrollLeft;

    const noOverflow = {
      scrollLeft: 0, scrollWidth: 800, clientWidth: 900,
      querySelector: () => null,
      getBoundingClientRect: () => ({left: 0, right: 900}),
    };
    _kanbanCurrentBoard = 'another-board';
    _kanbanApplyBoardScroll(noOverflow, 0);
    out.no_overflow_scroll = noOverflow.scrollLeft;
  } else {
    out.anchor_first = null;
    out.anchor_after_refresh = null;
    out.anchor_after_reader_refresh = null;
    out.no_overflow_scroll = null;
  }

  // ── refresh/render path (#9427 review) ─────────────────────────────────
  // The block above calls _kanbanApplyBoardScroll directly, which is how the
  // "0 is treated as absent" bug slipped through: the || fallback lives in
  // _kanbanRenderBoard and the snapshot lives in loadKanban. These cases drive
  // the real renderer so a deliberate 0 and a positive offset are both pinned
  // through the path a refresh actually takes.
  const renderPath = {};
  if (typeof _kanbanRenderBoard === 'function') {
    // Fake #kanbanBoard: innerHTML swaps drop the old tree and clamp
    // scrollLeft, exactly like the browser does.
    const makeRenderBoard = (hasColumns) => {
      const state = {
        html: hasColumns
          ? '<section class="kanban-column" data-status="triage"></section>'
          : '',
        scrollLeft: 0,
      };
      const board = {
        classList: {toggle(){}},
        get scrollLeft(){ return state.scrollLeft; },
        set scrollLeft(v){ state.scrollLeft = v; },
        scrollWidth: 2000,
        clientWidth: 900,
        get innerHTML(){ return state.html; },
        set innerHTML(v){ state.html = v; state.scrollLeft = 0; },
        querySelector(sel){
          if (!/kanban-column/.test(state.html)) return null;
          if (sel === '.kanban-column[data-status="ready"]') {
            return {getBoundingClientRect: () => ({left: 800, right: 1060})};
          }
          if (sel === '.kanban-column') {
            return {getBoundingClientRect: () => ({left: 0, right: 120})};
          }
          return null;
        },
        querySelectorAll(){ return []; },
        getBoundingClientRect: () => ({left: 0, right: 900}),
      };
      return {board, state};
    };

    _kanbanBoard = {columns: [
      {name: 'triage', tasks: [{id: 't_1', status: 'triage'}]},
      {name: 'ready', tasks: [{id: 't_2', status: 'ready'}]},
    ]};
    _kanbanLanesByProfile = false;
    _kanbanAnchoredBoard = null;
    _kanbanCurrentBoard = null;
    _kanbanLastScrollLeft = null;

    // First paint: no columns rendered yet, the anchor runs once.
    const paint = makeRenderBoard(false);
    __state.renderBoard = paint.board;
    _kanbanRenderBoard();
    renderPath.first_paint = paint.board.scrollLeft;

    // A reader-scrolled positive offset survives the refresh.
    paint.state.scrollLeft = 120;
    _kanbanRenderBoard();
    renderPath.positive_after_refresh = paint.board.scrollLeft;

    // Reviewer's exact repro: the anchor parked the board at its offset, the
    // reader scrolls all the way left, then a refresh arrives.
    paint.state.scrollLeft = 0;
    _kanbanLastScrollLeft = renderPath.first_paint;
    _kanbanRenderBoard();
    renderPath.zero_after_refresh = paint.board.scrollLeft;
    renderPath.remembered_after_zero = _kanbanLastScrollLeft;

    // loadKanban(true)'s pre-blank snapshot must keep a deliberate 0 too.
    _kanbanLastScrollLeft = 804;
    const snapshot = makeRenderBoard(true);
    snapshot.state.scrollLeft = 0;
    renderPath.snapshot_zero = _kanbanRememberBoardScroll(snapshot.board);
    renderPath.snapshot_remembered = _kanbanLastScrollLeft;

    // A board switch starts from a fresh anchor; the previous board's 0 or
    // offset must not be inherited.
    const switched = makeRenderBoard(true);
    _kanbanCurrentBoard = 'another-board';
    __state.renderBoard = switched.board;
    _kanbanRenderBoard();
    renderPath.board_switch = switched.board.scrollLeft;

    // Same tree, second render after a switch: the new anchor is stable.
    switched.state.scrollLeft = 788;
    _kanbanRenderBoard();
    renderPath.board_switch_refresh = switched.board.scrollLeft;
  } else {
    renderPath.first_paint = null;
    renderPath.positive_after_refresh = null;
    renderPath.zero_after_refresh = null;
    renderPath.remembered_after_zero = null;
    renderPath.snapshot_zero = null;
    renderPath.snapshot_remembered = null;
    renderPath.board_switch = null;
    renderPath.board_switch_refresh = null;
  }
  out.render_path = renderPath;

  // Profile lanes are independent scroll hosts. The first lane's positive
  // offset must not become every lane's position, and each lane's initial
  // Ready anchor must be measured from that lane's own geometry.
  const lanePath = {};
  if (typeof _kanbanRenderBoard === 'function') {
    const laneSpecs = [
      {key: 'lane-a', readyLeft: 800},
      {key: 'lane-b', readyLeft: 1200},
    ];
    const makeHost = readyLeft => ({
      scrollLeft: 0, scrollWidth: 2000, clientWidth: 900,
      querySelector(sel){
        if (String(sel).indexOf('data-status="ready"') >= 0) {
          return {getBoundingClientRect: () => ({left: readyLeft, right: readyLeft + 260})};
        }
        return {};
      },
      getBoundingClientRect: () => ({left: 0, right: 900}),
    });
    const makeLaneBoard = () => {
      const state = {html: '', laneHosts: []};
      const board = {
        classList: {toggle(){}},
        scrollLeft: 0, scrollWidth: 2000, clientWidth: 900,
        get innerHTML(){ return state.html; },
        set innerHTML(v){
          state.html = v;
          state.laneHosts = laneSpecs.map(spec => makeHost(spec.readyLeft));
        },
        querySelector(sel){
          if (String(sel).indexOf('kanban-column') >= 0 || String(sel).indexOf('kanban-profile-lane') >= 0) {
            return state.laneHosts.length ? {} : null;
          }
          return null;
        },
        querySelectorAll(sel){
          if (sel === '.kanban-board') return state.laneHosts;
          if (sel === '.kanban-profile-lane') {
            return state.laneHosts.map((host, index) => ({
              dataset: {kanbanLane: laneSpecs[index].key},
              querySelector: () => host,
            }));
          }
          return [];
        },
        getBoundingClientRect: () => ({left: 0, right: 900}),
      };
      return {board, state};
    };
    _kanbanBoard = {columns: [
      {name: 'triage', tasks: [{id: 't_1', status: 'triage'}]},
      {name: 'ready', tasks: [{id: 't_2', status: 'ready'}]},
    ]};
    _kanbanLanesByProfile = true;
    _kanbanAnchoredBoard = null;
    _kanbanCurrentBoard = null;
    _kanbanLastScrollLeft = null;
    const paint = makeLaneBoard();
    __state.renderBoard = paint.board;
    _kanbanRenderBoard();
    lanePath.first_anchor = paint.state.laneHosts.map(host => host.scrollLeft);

    paint.state.laneHosts[0].scrollLeft = 0;
    paint.state.laneHosts[1].scrollLeft = 240;
    _kanbanRenderBoard();
    lanePath.after_refresh = paint.state.laneHosts.map(host => host.scrollLeft);
  }
  out.lane_path = lanePath;

  console.log(JSON.stringify(out));
})();
"""


def _try_extract(js: str, name: str, prefix: str = "function") -> str:
    """Extract a function if this tree still has it (intermediate commits don't)."""
    try:
        return extract_function(js, name, prefix=prefix)
    except AssertionError:
        return ""


def _build_driver() -> str:
    js = PANELS_JS.read_text(encoding="utf-8")
    const_block = _extract_kanban_consts(js)

    state_decls = re.findall(
        r"^let _(?:kanbanAnchoredBoard|kanbanLastScrollLeft|kanbanLastScrollPositions|kanbanBoard|kanbanLanesByProfile)\s*=\s*[^;]+;$",
        js,
        re.MULTILINE,
    )

    parts = [const_block, ""]
    if state_decls:
        parts.insert(0, "\n".join(state_decls))
    parts.extend(_try_extract(js, name) for name in EXTRACTED_FUNCTIONS)
    parts.extend(_try_extract(js, name, prefix="async function") for name in EXTRACTED_ASYNC_FUNCTIONS)
    return "\n\n".join(p for p in parts if p) + "\n" + STUBS + "\n" + SCENARIOS


@pytest.fixture(scope="module")
def behaviour(tmp_path_factory):
    driver = tmp_path_factory.mktemp("kanban8282") / "driver.cjs"
    driver.write_text(_build_driver(), encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(driver)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"driver failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ── 1. Only transitions the Agent's verb accepts are offered ───────────────

def test_offered_actions_follow_current_status(behaviour):
    matrix = behaviour["matrix"]

    # ready: everything except running, blocked is contextual (Block only)
    assert matrix["ready"]["moves"] == ["triage", "todo", "scheduled", "review", "done", "archived"]
    assert matrix["ready"]["block"] is True
    assert matrix["ready"]["unblock"] is False

    # done: the terminal statuses are gone from the move list
    assert matrix["done"]["moves"] == ["triage", "todo", "ready", "archived"]
    assert matrix["done"]["block"] is False
    assert matrix["done"]["unblock"] is False

    # blocked: Scheduled is still reachable, Unblock replaces Block
    assert "scheduled" in matrix["blocked"]["moves"]
    assert "review" not in matrix["blocked"]["moves"]
    assert matrix["blocked"]["block"] is False
    assert matrix["blocked"]["unblock"] is True

    # scheduled: Unblock is the way out, Review/Done are refused there
    assert matrix["scheduled"]["moves"] == ["triage", "todo", "ready", "archived"]
    assert matrix["scheduled"]["block"] is False
    assert matrix["scheduled"]["unblock"] is True

    # todo: Complete and Review are not legal from To do
    assert matrix["todo"]["moves"] == ["triage", "scheduled", "ready", "archived"]
    assert matrix["todo"]["block"] is False
    assert matrix["todo"]["unblock"] is False

    # running: Block is legal, Unblock is not
    assert matrix["running"]["block"] is True
    assert matrix["running"]["unblock"] is False
    assert "scheduled" in matrix["running"]["moves"]

    # review: approve (done) is offered, Review itself is not re-offered
    assert matrix["review"]["moves"] == ["done", "archived"]
    assert matrix["review"]["block"] is False

    # archived: only the recovery moves survive
    assert matrix["archived"]["moves"] == ["triage", "todo", "ready"]


def test_detail_renders_only_offered_actions(behaviour):
    html = behaviour["render"]

    # blocked: Scheduled button present, Review button absent, Unblock present
    assert 'data-kanban-target="scheduled"' in html["blocked"]
    assert 'data-kanban-target="review"' not in html["blocked"]
    assert 'data-kanban-action="unblock"' in html["blocked"]
    assert 'data-kanban-action="block"' not in html["blocked"]

    # ready: Block present, Unblock absent
    assert 'data-kanban-action="block"' in html["ready"]
    assert 'data-kanban-action="unblock"' not in html["ready"]

    # done: no contextual buttons at all
    assert 'data-kanban-action="block"' not in html["done"]
    assert 'data-kanban-action="unblock"' not in html["done"]
    assert 'data-kanban-target="scheduled"' not in html["done"]

    # the two groups stay siblings in one action container
    assert 'role="group" aria-label="kanban_status_moves"' in html["blocked"]
    assert 'role="group" aria-label="kanban_contextual_actions"' in html["blocked"]


# ── 2. Cancelling the note sends no request ───────────────────────────────

@pytest.mark.parametrize("label", ["detail_cancel", "drag_cancel", "bulk_cancel", "block_cancel"])
def test_cancelling_note_sends_no_request(behaviour, label):
    assert behaviour[label] == [], f"{label} issued a request after the note prompt was cancelled"


# ── 3. A submitted note reaches the bridge verbatim ───────────────────────

def test_detail_note_is_forwarded_verbatim(behaviour):
    calls = behaviour["detail_note"]
    assert len(calls) == 1
    body = json.loads(calls[0]["body"])
    assert calls[0]["method"] == "PATCH"
    assert body == {"status": "scheduled", "reason": "waiting on upstream release"}


def test_drag_note_is_forwarded_verbatim(behaviour):
    calls = behaviour["drag_note"]
    assert len(calls) == 1
    body = json.loads(calls[0]["body"])
    assert calls[0]["method"] == "PATCH"
    assert body == {"status": "scheduled", "reason": "hold until the release lands"}


def test_bulk_note_is_forwarded_verbatim(behaviour):
    calls = behaviour["bulk_note"]
    assert len(calls) == 1
    assert calls[0]["path"].startswith("/api/kanban/tasks/bulk")
    body = json.loads(calls[0]["body"])
    assert body == {
        "ids": ["t_1", "t_2"],
        "status": "scheduled",
        "reason": "freeze while we triage",
    }


def test_block_button_note_is_forwarded_verbatim(behaviour):
    calls = behaviour["block_note"]
    assert len(calls) == 1
    assert calls[0]["path"].endswith("/block")
    assert json.loads(calls[0]["body"]) == {"reason": "needs credentials"}


# ── 4. An omitted note stays absent ──────────────────────────────────────

def test_omitted_note_sends_no_reason_field(behaviour):
    for label in ("detail_empty", "drag_blank", "bulk_empty", "block_empty"):
        calls = behaviour[label]
        assert len(calls) == 1, f"{label} should still send the transition"
        body = json.loads(calls[0]["body"])
        assert "reason" not in body, f"{label} invented a reason: {body!r}"


def test_omitted_note_keeps_status_only_body(behaviour):
    detail = json.loads(behaviour["detail_empty"][0]["body"])
    assert detail == {"status": "scheduled"}
    bulk = json.loads(behaviour["bulk_empty"][0]["body"])
    assert bulk == {"ids": ["t_1", "t_2"], "status": "scheduled"}
    block = json.loads(behaviour["block_empty"][0]["body"])
    assert block == {}


# ── 5. The initial Ready anchor runs once; refreshes keep the scroll ──────

def test_ready_anchor_scrolls_ready_into_view_on_first_paint(behaviour):
    # Ready starts 800px right of the viewport edge; the anchor parks it at the
    # leading edge minus the 12px board gap rather than leaving it off-screen.
    assert behaviour["anchor_first"] == 788


def test_refresh_does_not_reset_horizontal_position(behaviour):
    # Anchor the expectation to a real number first: comparing two nulls would
    # also "pass" on a tree whose anchor never ran at all.
    assert behaviour["anchor_first"] == 788
    assert behaviour["anchor_after_refresh"] == behaviour["anchor_first"]


def test_refresh_keeps_a_reader_scrolled_elsewhere(behaviour):
    assert behaviour["anchor_after_reader_refresh"] == 300


def test_no_overflow_leaves_scroll_untouched(behaviour):
    # Paired with the overflow case on purpose: "0 here" only means something
    # if a board that DOES overflow was actually moved. Without this the
    # assertion passes on a tree that never scrolls at all.
    assert behaviour["anchor_first"] == 788
    assert behaviour["no_overflow_scroll"] == 0


# ── 6. Refresh/render path: a saved 0 is a position, not an absence ───────

def test_render_path_first_paint_still_anchors(behaviour):
    path = behaviour["render_path"]
    assert path["first_paint"] == 788, "the first paint must still park Ready in view"


def test_render_path_keeps_a_positive_saved_offset(behaviour):
    path = behaviour["render_path"]
    assert path["first_paint"] == 788
    assert path["positive_after_refresh"] == 120


def test_render_path_keeps_a_deliberate_zero(behaviour):
    # Reviewer's repro: anchored position saved, reader scrolls to 0, refresh
    # used to restore the anchor because `0` fell through the || fallback.
    path = behaviour["render_path"]
    assert path["zero_after_refresh"] == 0
    assert path["remembered_after_zero"] == 0


def test_blank_snapshot_keeps_a_deliberate_zero(behaviour):
    # loadKanban(true) snapshots before blanking the board; a 0 there must
    # overwrite the stale remember value rather than be skipped.
    path = behaviour["render_path"]
    assert path["snapshot_zero"] == 0
    assert path["snapshot_remembered"] == 0


def test_render_path_board_switch_reanchors(behaviour):
    path = behaviour["render_path"]
    assert path["board_switch"] == 788, "a board switch must run the anchor again"
    assert path["board_switch_refresh"] == 788, "the new anchor must then be stable"


# ── 7. A board switch while the note dialog is open cancels the move ──────

@pytest.mark.parametrize("label", ["detail_board_switch", "bulk_board_switch", "block_board_switch"])
def test_note_submit_after_board_switch_sends_no_request(behaviour, label):
    assert behaviour[label] == [], f"{label} used the new board with the old task id"


def test_note_submit_on_the_same_board_keeps_the_board_pin(behaviour):
    assert behaviour["detail_same_board"] == ["/api/kanban/tasks/t_1?board=board-a"]


# ── 8. Profile lanes keep independent anchors and scroll positions ────────

def test_profile_lanes_anchor_independently(behaviour):
    assert behaviour["lane_path"]["first_anchor"] == [788, 1188], behaviour["lane_path"]


def test_profile_lanes_restore_independent_positions(behaviour):
    assert behaviour["lane_path"]["after_refresh"] == [0, 240], behaviour["lane_path"]
