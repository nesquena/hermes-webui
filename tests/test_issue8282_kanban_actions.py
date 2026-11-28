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
    horizontal position.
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
    "_kanbanBoardScrollPosition",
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
const __state = {bulkStatus: 'scheduled'};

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
function _kanbanBoardQuery(){ return ''; }
function _kanbanColumnLabel(name){ return name; }
function _kanbanCard(){ return '<article class="kanban-card"></article>'; }
function _kanbanSuppressNextCardClick(){}
function clearKanbanDrop(){}
function _kanbanSelectedTaskIds(){ return ['t_1', 't_2']; }
function $(id){ return id === 'kanbanBulkStatus' ? {value: __state.bulkStatus} : null; }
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

    state_decls = re.findall(r"^let _(?:kanbanAnchoredBoard|kanbanLastScrollLeft)\s*=\s*[^;]+;$", js, re.MULTILINE)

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
    assert "done" in matrix["review"]["moves"]
    assert "review" not in matrix["review"]["moves"]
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
