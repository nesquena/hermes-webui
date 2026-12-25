"""Per-tab Kanban board ownership (#9629).

``_kanbanCurrentBoard`` used to be re-resolved on every ``loadKanbanBoards()``
call from the origin-wide ``hermes-kanban-active-board`` localStorage hint.
Because ``loadKanban()`` calls ``loadKanbanBoards()`` on every refresh, both the
SSE push path and the 30s poll re-read that shared hint: a tab that had already
settled on board A adopted board B as soon as *another* tab switched, and every
board-scoped request (``?board=``) followed.

These tests execute the real ``loadKanbanBoards()`` / ``switchKanbanBoard()``
sources from ``static/panels.js`` in node against fake ``localStorage`` /
``sessionStorage`` / ``document`` objects, so the assertions are behavioural
rather than textual. ``sessionStorage.clear()`` between cases simulates a brand
new tab; leaving it populated simulates a background refresh of the same tab.
"""

import json
import subprocess
from functools import lru_cache
from pathlib import Path

from tests.js_source_extract import extract_function


ROOT = Path(__file__).resolve().parents[1]
PANELS_JS = (ROOT / "static" / "panels.js").read_text(encoding="utf-8")


def _line_of(needle: str) -> str:
    """1-based line number of the first source line containing `needle`."""
    for number, line in enumerate(PANELS_JS.splitlines(), start=1):
        if needle in line:
            return str(number)
    return "<missing>"


def _board_state_source() -> str:
    """Everything between the localStorage key and the loader.

    Sliced by markers instead of by function name so the harness follows the
    real per-tab helpers without pinning their names here.
    """
    start = PANELS_JS.find("const KANBAN_BOARD_LS_KEY")
    end = PANELS_JS.find("async function loadKanbanBoards")
    assert start != -1, "static/panels.js: KANBAN_BOARD_LS_KEY constant not found"
    assert end != -1 and start < end, "static/panels.js: loadKanbanBoards not found after the board keys"
    return PANELS_JS[start:end]


_HARNESS_HEAD = """
let _kanbanCurrentBoard = null;
let _kanbanBoardsList = null;
let _kanbanLatestEventId = 0;
let _kanbanBoardMenuOpen = false;

function _makeStorage(){
  const map = new Map();
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)); },
    removeItem: (k) => { map.delete(k); },
    clear: () => map.clear(),
  };
}
const localStorage = _makeStorage();
const sessionStorage = _makeStorage();

const _elements = {};
function _element(id){
  if (!_elements[id]) _elements[id] = {hidden: true, textContent: '', style: {}, setAttribute(){}};
  return _elements[id];
}
const document = {
  getElementById: (id) => _element(id),
  addEventListener(){},
  querySelector: () => null,
};

let BOARDS = [];
let SERVER_CURRENT = 'default';
const API_CALLS = [];
async function api(url, opts){
  API_CALLS.push(url);
  if (url === '/api/kanban/boards') return {boards: BOARDS, current: SERVER_CURRENT};
  return {};
}
function _renderKanbanBoardMenu(){}
async function loadKanban(){}
function _kanbanStartPolling(){}
function _kanbanStopPolling(){}
function t(key){ return key; }
function showToast(){}

function setBoards(slugs, current){
  BOARDS = slugs.map((slug) => ({slug, name: slug}));
  SERVER_CURRENT = current;
}
"""

_HARNESS_TAIL = """
(async () => {
  const out = {};

  // (a) This tab already resolved its board; another tab then switches.
  localStorage.clear(); sessionStorage.clear();
  setBoards(['alpha', 'beta'], 'default');
  localStorage.setItem(KANBAN_BOARD_LS_KEY, 'alpha');
  await loadKanbanBoards();
  out.resolved_first = _kanbanCurrentBoard;
  out.resolved_query = _kanbanBoardQuery();
  localStorage.setItem(KANBAN_BOARD_LS_KEY, 'beta');   // the other tab switches
  await loadKanbanBoards();
  out.resolved_after_foreign_hint = _kanbanCurrentBoard;
  out.resolved_query_after = _kanbanBoardQuery();

  // (b) Brand new tab, shared hint points at a live board.
  sessionStorage.clear();
  localStorage.clear();
  setBoards(['alpha', 'beta'], 'default');
  localStorage.setItem(KANBAN_BOARD_LS_KEY, 'beta');
  await loadKanbanBoards();
  out.new_tab = _kanbanCurrentBoard;

  // (c1) Brand new tab, shared hint points at a board that no longer exists.
  sessionStorage.clear();
  localStorage.clear();
  setBoards(['alpha', 'beta'], 'alpha');
  localStorage.setItem(KANBAN_BOARD_LS_KEY, 'ghost');
  await loadKanbanBoards();
  out.stale_hint_board = _kanbanCurrentBoard;
  out.stale_hint_leftover = localStorage.getItem(KANBAN_BOARD_LS_KEY);

  // (c2) Resolved tab whose own board disappeared server-side.
  sessionStorage.clear();
  localStorage.clear();
  setBoards(['alpha', 'beta'], 'default');
  localStorage.setItem(KANBAN_BOARD_LS_KEY, 'beta');
  await loadKanbanBoards();
  out.vanished_before = _kanbanCurrentBoard;
  setBoards(['alpha'], 'alpha');
  await loadKanbanBoards();
  out.vanished_after = _kanbanCurrentBoard;
  out.vanished_hint = localStorage.getItem(KANBAN_BOARD_LS_KEY);

  // (d) Explicit switch: publishes the shared hint and pins this tab.
  sessionStorage.clear();
  localStorage.clear();
  setBoards(['alpha', 'beta'], 'default');
  await switchKanbanBoard('beta');
  out.switched = _kanbanCurrentBoard;
  out.switched_hint = localStorage.getItem(KANBAN_BOARD_LS_KEY);
  localStorage.setItem(KANBAN_BOARD_LS_KEY, 'alpha');  // the other tab switches back
  await loadKanbanBoards();
  out.switched_after_foreign_hint = _kanbanCurrentBoard;

  console.log(JSON.stringify(out));
})().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""


@lru_cache(maxsize=1)
def _cases() -> dict:
    script = "".join(
        [
            _HARNESS_HEAD,
            _board_state_source(),
            extract_function(PANELS_JS, "loadKanbanBoards", prefix="async function"),
            extract_function(PANELS_JS, "switchKanbanBoard", prefix="async function"),
            extract_function(PANELS_JS, "_kanbanBoardQuery"),
            _HARNESS_TAIL,
        ]
    )
    result = subprocess.run(
        ["node", "-e", script], text=True, capture_output=True
    )
    assert result.returncode == 0, f"node harness failed:\n{result.stderr}"
    return json.loads(result.stdout)


def _shared_hint_lines() -> str:
    saved = _line_of("const saved = _kanbanGetSavedBoard();")
    assign = _line_of("_kanbanCurrentBoard = (active === 'default') ? null : active;")
    return f"static/panels.js:{saved} (reads the shared hint) and static/panels.js:{assign} (assigns _kanbanCurrentBoard)"


def test_resolved_tab_ignores_another_tabs_board_on_background_refresh():
    """The background refresh paths (SSE and the 30s poll) both land in
    loadKanban(); it must not re-point a tab that already resolved a board.
    """
    cases = _cases()
    assert cases["resolved_first"] == "alpha", f"this tab did not resolve its own board first: {cases!r}"
    assert cases["resolved_after_foreign_hint"] == "alpha", (
        "a background refresh re-pointed this tab at another tab's board: it read "
        f"{cases['resolved_after_foreign_hint']!r} from the origin-wide localStorage hint at "
        f"{_shared_hint_lines()}; this tab had already resolved 'alpha'"
    )
    assert cases["resolved_query_after"] == "?board=alpha", (
        "board-scoped requests followed the hijacked board: _kanbanBoardQuery() returned "
        f"{cases['resolved_query_after']!r} after the refresh"
    )
    assert cases["resolved_query"] == "?board=alpha"


def test_new_tab_adopts_valid_shared_board_hint():
    """A tab without its own pin still inherits the last board chosen anywhere."""
    assert _cases()["new_tab"] == "beta"


def test_stale_shared_board_hint_falls_back_to_server_current():
    """A hint pointing at an archived board falls back and is cleared again."""
    cases = _cases()
    assert cases["stale_hint_board"] == "alpha"
    assert cases["stale_hint_leftover"] is None


def test_resolved_tab_falls_back_when_its_board_disappears():
    """Losing the pinned board is the one thing that may re-resolve this tab."""
    cases = _cases()
    assert cases["vanished_before"] == "beta"
    assert cases["vanished_after"] == "alpha"
    assert cases["vanished_hint"] != "beta"


def test_explicit_switch_publishes_shared_hint_and_pins_the_tab():
    """switchKanbanBoard is a local choice: it still publishes the shared hint,
    and afterwards another tab's switch cannot pull this tab away.
    """
    cases = _cases()
    assert cases["switched"] == "beta"
    assert cases["switched_hint"] == "beta", (
        "switchKanbanBoard must keep publishing the shared hint so a new tab is "
        f"born on the last chosen board (got {cases['switched_hint']!r})"
    )
    assert cases["switched_after_foreign_hint"] == "beta"


def test_board_pin_is_per_tab_while_the_shared_hint_stays_on_local_storage():
    """Structural guard: the pin is tab-scoped, the new-tab hint stays shared."""
    state = _board_state_source()
    assert "localStorage.setItem(KANBAN_BOARD_LS_KEY" in state
    assert "sessionStorage" in state
