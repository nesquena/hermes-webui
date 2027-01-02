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
const vm = require('vm');

function makeScenarioRunner(source){
  return async function runScenario(fn, opts){
    const o = opts || {};
    const context = {
      URLSearchParams,
      Map,
      encodeURIComponent,
      JSON,
      console,
      setTimeout,
      clearTimeout,
    };
    vm.createContext(context);
    const setup = `
      let _kanbanCurrentBoard = null;
      let _kanbanBoardsList = null;
      let _kanbanLatestEventId = 0;
      let _kanbanBoardMenuOpen = false;
      let _kanbanBoard = null;
      let _kanbanIsDispatching = false;

      function _makeStorage(overrides){
        const map = new Map();
        const ov = overrides || {};
        return {
          getItem: ov.getItem ? ((k) => ov.getItem(k, map)) : ((k) => (map.has(k) ? map.get(k) : null)),
          setItem: ov.setItem ? ((k, v) => ov.setItem(k, v, map)) : ((k, v) => { map.set(k, String(v)); }),
          removeItem: ov.removeItem ? ((k) => ov.removeItem(k, map)) : ((k) => { map.delete(k); }),
          clear: () => map.clear(),
        };
      }
      const localStorage = _makeStorage(globalThis.__lsOverrides);
      const sessionStorage = _makeStorage(globalThis.__ssOverrides);

      const _elements = {};
      function _element(id){
        if (!_elements[id]) _elements[id] = {hidden: true, textContent: '', innerHTML: '', style: {}, setAttribute(){}};
        return _elements[id];
      }
      function $(id){ return _element(id); }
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
      function _kanbanApplyConfigDefaults(){}
      function _kanbanCurrentFilters(){ return {}; }
      function _kanbanSetSelectOptions(){}
      async function loadKanbanStats(){}
      function _kanbanRenderBoard(){}
      function _kanbanUnavailableHtml(e){ throw e; }
      function _kanbanStartPolling(){}
      function _kanbanStopPolling(){}
      function _setKanbanDispatcherButtonsDisabled(){}
      function _kanbanFormatDispatchResult(){ return ''; }
      async function showConfirmDialog(){ return true; }
      function esc(s){ return String(s); }
      function t(key){ return key; }
      function showToast(){}

      function setBoards(slugs, current){
        BOARDS = slugs.map((slug) => ({slug, name: slug}));
        SERVER_CURRENT = current;
      }
    ` + source + `
      globalThis.__run = async (fnStr) => {
        const runner = eval('(' + fnStr + ')');
        return await runner();
      };
    `;
    context.__lsOverrides = o.lsOverrides || null;
    context.__ssOverrides = o.ssOverrides || null;
    vm.runInContext(setup, context);
    return await context.__run(fn.toString());
  };
}
"""

_HARNESS_TAIL = """
(async () => {
  const runScenario = makeScenarioRunner(__SOURCE__);
  const out = {};

  // (a) This tab already resolved its board; another tab then switches.
  Object.assign(out, await runScenario(async () => {
    setBoards(['alpha', 'beta'], 'default');
    localStorage.setItem(KANBAN_BOARD_LS_KEY, 'alpha');
    await loadKanbanBoards();
    const resolved_first = _kanbanCurrentBoard;
    const resolved_query = _kanbanBoardQuery();
    localStorage.setItem(KANBAN_BOARD_LS_KEY, 'beta');   // the other tab switches
    await loadKanbanBoards();
    return {
      resolved_first,
      resolved_query,
      resolved_after_foreign_hint: _kanbanCurrentBoard,
      resolved_query_after: _kanbanBoardQuery(),
    };
  }));

  // (b) Brand new tab, shared hint points at a live board.
  Object.assign(out, await runScenario(async () => {
    setBoards(['alpha', 'beta'], 'default');
    localStorage.setItem(KANBAN_BOARD_LS_KEY, 'beta');
    await loadKanbanBoards();
    return {new_tab: _kanbanCurrentBoard};
  }));

  // (c1) Brand new tab, shared hint points at a board that no longer exists.
  Object.assign(out, await runScenario(async () => {
    setBoards(['alpha', 'beta'], 'alpha');
    localStorage.setItem(KANBAN_BOARD_LS_KEY, 'ghost');
    await loadKanbanBoards();
    return {
      stale_hint_board: _kanbanCurrentBoard,
      stale_hint_leftover: localStorage.getItem(KANBAN_BOARD_LS_KEY),
    };
  }));

  // (c2) Resolved tab whose own board disappeared server-side.
  Object.assign(out, await runScenario(async () => {
    setBoards(['alpha', 'beta'], 'default');
    localStorage.setItem(KANBAN_BOARD_LS_KEY, 'beta');
    await loadKanbanBoards();
    const vanished_before = _kanbanCurrentBoard;
    setBoards(['alpha'], 'alpha');
    await loadKanbanBoards();
    return {
      vanished_before,
      vanished_after: _kanbanCurrentBoard,
      vanished_hint: localStorage.getItem(KANBAN_BOARD_LS_KEY),
    };
  }));

  // (d) Explicit switch: publishes the shared hint and pins this tab.
  Object.assign(out, await runScenario(async () => {
    setBoards(['alpha', 'beta'], 'default');
    await switchKanbanBoard('beta');
    const switched = _kanbanCurrentBoard;
    const switched_hint = localStorage.getItem(KANBAN_BOARD_LS_KEY);
    localStorage.setItem(KANBAN_BOARD_LS_KEY, 'alpha');  // the other tab switches back
    await loadKanbanBoards();
    return {
      switched,
      switched_hint,
      switched_after_foreign_hint: _kanbanCurrentBoard,
    };
  }));

  // (e1) Failed initial pin write: sessionStorage.setItem throws; tab still keeps alpha.
  out.failed_initial_write = await runScenario(async () => {
    setBoards(['alpha', 'beta'], 'default');
    localStorage.setItem(KANBAN_BOARD_LS_KEY, 'alpha');
    await loadKanbanBoards();
    localStorage.setItem(KANBAN_BOARD_LS_KEY, 'beta');
    SERVER_CURRENT = 'beta';
    await loadKanbanBoards();
    return {
      board: _kanbanCurrentBoard,
      query: _kanbanBoardQuery(),
    };
  }, {
    ssOverrides: {
      setItem: () => { throw new Error('QuotaExceededError'); },
    },
  });

  // (e2) Failed pin read: sessionStorage.getItem throws on every call; tab still keeps alpha.
  out.failed_pin_read = await runScenario(async () => {
    setBoards(['alpha', 'beta'], 'default');
    localStorage.setItem(KANBAN_BOARD_LS_KEY, 'alpha');
    await loadKanbanBoards();
    localStorage.setItem(KANBAN_BOARD_LS_KEY, 'beta');
    await loadKanbanBoards();
    return {
      board: _kanbanCurrentBoard,
      query: _kanbanBoardQuery(),
    };
  }, {
    ssOverrides: {
      getItem: () => { throw new Error('SecurityError'); },
    },
  });

  // (e3) Failed replacement write: stored pin is alpha, switchKanbanBoard('beta') runs while setItem throws.
  out.failed_replacement_write = await runScenario(async () => {
    setBoards(['alpha', 'beta'], 'default');
    sessionStorage.setItem(KANBAN_BOARD_TAB_KEY, 'alpha');
    // Now make setItem throw for the switch.
    sessionStorage.setItem = () => { throw new Error('QuotaExceededError'); };
    await switchKanbanBoard('beta');
    await loadKanbanBoards();
    return {
      board: _kanbanCurrentBoard,
      query: _kanbanBoardQuery(),
      hint: localStorage.getItem(KANBAN_BOARD_LS_KEY),
    };
  });

  // (f1) Tab pinned to default emits board=default explicitly in _kanbanBoardQuery and loadKanban().
  out.default_pin_requests = await runScenario(async () => {
    setBoards(['default', 'beta'], 'default');
    await loadKanban();
    return {
      current_board: _kanbanCurrentBoard,
      query: _kanbanBoardQuery(),
      api_calls: API_CALLS.slice(),
    };
  });

  // (f2) Tab pinned to beta still emits ?board=beta.
  out.named_pin_query = await runScenario(async () => {
    setBoards(['default', 'beta'], 'default');
    localStorage.setItem(KANBAN_BOARD_LS_KEY, 'beta');
    await loadKanbanBoards();
    return {
      current_board: _kanbanCurrentBoard,
      query: _kanbanBoardQuery(),
    };
  });

  // (f3) Before any resolution, _kanbanBoardQuery() is empty string.
  out.before_resolution_query = await runScenario(async () => {
    return _kanbanBoardQuery();
  });

  // (f4) nudgeKanbanDispatcher and runKanbanDispatcher carry board=default when pinned to default,
  // and board=beta when pinned to beta.
  out.dispatcher_default = await runScenario(async () => {
    setBoards(['default', 'beta'], 'default');
    await loadKanbanBoards();
    API_CALLS.length = 0;
    await nudgeKanbanDispatcher();
    await runKanbanDispatcher();
    return API_CALLS.filter((u) => u.startsWith('/api/kanban/dispatch'));
  });

  out.dispatcher_beta = await runScenario(async () => {
    setBoards(['default', 'beta'], 'default');
    localStorage.setItem(KANBAN_BOARD_LS_KEY, 'beta');
    await loadKanbanBoards();
    API_CALLS.length = 0;
    await nudgeKanbanDispatcher();
    await runKanbanDispatcher();
    return API_CALLS.filter((u) => u.startsWith('/api/kanban/dispatch'));
  });

  console.log(JSON.stringify(out));
})().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""


@lru_cache(maxsize=1)
def _cases() -> dict:
    source = "".join(
        [
            _board_state_source(),
            extract_function(PANELS_JS, "loadKanbanBoards", prefix="async function"),
            extract_function(PANELS_JS, "switchKanbanBoard", prefix="async function"),
            extract_function(PANELS_JS, "_kanbanBoardQuery"),
            extract_function(PANELS_JS, "loadKanban", prefix="async function"),
            extract_function(PANELS_JS, "nudgeKanbanDispatcher", prefix="async function"),
            extract_function(PANELS_JS, "runKanbanDispatcher", prefix="async function"),
        ]
    )
    tail = _HARNESS_TAIL.replace("__SOURCE__", json.dumps(source))
    script = _HARNESS_HEAD + tail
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


def test_failed_initial_pin_write_keeps_tab_ownership_in_memory():
    """4a: sessionStorage.setItem throws during initial resolution; tab keeps alpha."""
    case = _cases()["failed_initial_write"]
    assert case["board"] == "alpha"
    assert case["query"] == "?board=alpha"


def test_failed_pin_read_keeps_tab_ownership_in_memory():
    """4b: sessionStorage.getItem throws on every call; tab still keeps alpha."""
    case = _cases()["failed_pin_read"]
    assert case["board"] == "alpha"
    assert case["query"] == "?board=alpha"


def test_failed_replacement_write_keeps_new_choice_and_publishes_hint():
    """4c: switchKanbanBoard('beta') while setItem throws; next load keeps beta."""
    case = _cases()["failed_replacement_write"]
    assert case["board"] == "beta"
    assert case["query"] == "?board=beta"
    assert case["hint"] == "beta"


def test_default_pin_carries_explicit_board_default_in_queries_and_load_kanban():
    """8(i): a tab pinned to default sends board=default on config and board fetches."""
    case = _cases()["default_pin_requests"]
    assert case["current_board"] is None
    assert case["query"] == "?board=default"
    assert "/api/kanban/config?board=default" in case["api_calls"]
    board_calls = [u for u in case["api_calls"] if u.startswith("/api/kanban/board?")]
    assert board_calls and "board=default" in board_calls[0], case["api_calls"]


def test_named_pin_still_emits_board_slug():
    """8(ii): a tab pinned to beta still gives ?board=beta."""
    case = _cases()["named_pin_query"]
    assert case["current_board"] == "beta"
    assert case["query"] == "?board=beta"


def test_before_resolution_board_query_is_empty():
    """8(iii): before any resolution _kanbanBoardQuery() is the empty string."""
    assert _cases()["before_resolution_query"] == ""


def test_dispatchers_carry_resolved_board_including_default():
    """8(iv): nudgeKanbanDispatcher and runKanbanDispatcher carry board=default and board=beta."""
    cases = _cases()
    assert cases["dispatcher_default"] == [
        "/api/kanban/dispatch?dry_run=1&max=8&board=default",
        "/api/kanban/dispatch?max=8&board=default",
    ]
    assert cases["dispatcher_beta"] == [
        "/api/kanban/dispatch?dry_run=1&max=8&board=beta",
        "/api/kanban/dispatch?max=8&board=beta",
    ]

