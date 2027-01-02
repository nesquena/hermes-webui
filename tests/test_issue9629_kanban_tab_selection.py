"""Real production pages with deterministic Kanban API fixtures, no Agent.

Two same-origin pages share real localStorage. Native Chromium EventSource
consumes fixture SSE bytes; the polling case calls the real poll callback.
These checks establish browser selection/request behavior, not Agent behavior.
"""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from tests._pytest_port import BASE
from tests.js_source_extract import extract_function


ROOT = Path(__file__).resolve().parents[1]
PANELS = (ROOT / "static" / "panels.js").read_text(encoding="utf-8")


def _board_loader_case(body):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the production-function checks")
    functions = "\n".join(
        extract_function(PANELS, name, prefix=prefix)
        for name, prefix in (
            ("loadKanbanBoards", "async function"),
            ("switchKanbanBoard", "async function"),
            ("_kanbanGetSavedBoard", "function"),
            ("_kanbanSetSavedBoard", "function"),
            ("_kanbanBoardQuery", "function"),
        )
    )
    script = (
        functions
        + """
let _kanbanCurrentBoard = null, _kanbanBoardsList, _kanbanLatestEventId = 0;
let _kanbanBoardMenuOpen = false, saved = '', serverCurrent = 'default';
let slugs = ['default', 'a', 'b'];
const KANBAN_BOARD_LS_KEY = 'hermes-kanban-active-board';
const elements = new Map();
const document = {getElementById(id) {
  if (!elements.has(id)) elements.set(id, {hidden: false, textContent: '', style: {}});
  return elements.get(id);
}};
const localStorage = {getItem: () => saved, setItem: (key, value) => {saved = value;},
  removeItem: () => {saved = '';}};
const _renderKanbanBoardMenu = () => {};
const _kanbanStopPolling = () => {}, _kanbanStartPolling = () => {};
const loadKanban = async () => loadKanbanBoards();
let api = async path => path === '/api/kanban/boards'
  ? {boards: slugs.map(slug => ({slug, name: slug})), current: serverCurrent} : {};
(async () => {
"""
        + body
        + """
})().then(result => console.log(JSON.stringify(result))).catch(error => {
  console.error(error.stack); process.exit(1);
});
"""
    )
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "board-loader.cjs"
        path.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [node, str(path)], capture_output=True, text=True, check=True, timeout=30
        )
    return json.loads(result.stdout)


@pytest.mark.parametrize("initial", ["a", "default"])
def test_board_loader_keeps_resolved_selection(initial):
    result = _board_loader_case(
        """
        saved = INITIAL;
        await loadKanbanBoards();
        saved = serverCurrent = 'b';
        await loadKanbanBoards();
        return {board: _kanbanCurrentBoard, query: _kanbanBoardQuery({since: 7})};
    """.replace("INITIAL", json.dumps(initial))
    )
    assert result == {"board": initial, "query": "?since=7&board=" + initial}


def test_board_loader_retries_initial_hint_and_keeps_missing_board_fallback():
    result = _board_loader_case("""
        saved = 'a';
        const workingApi = api;
        api = async () => {throw new Error('temporary listing failure');};
        await loadKanbanBoards();
        api = workingApi;
        await loadKanbanBoards();
        const initial = _kanbanCurrentBoard;
        slugs = ['default', 'b'];
        await loadKanbanBoards();
        saved = serverCurrent = 'b';
        await loadKanbanBoards();
        return {initial, board: _kanbanCurrentBoard, query: _kanbanBoardQuery()};
    """)
    assert result == {"initial": "a", "board": "default", "query": "?board=default"}


def test_explicit_default_switch_survives_a_later_shared_hint():
    result = _board_loader_case("""
        saved = 'b';
        await loadKanbanBoards();
        const workingApi = api;
        api = async path => {
          if (path.endsWith('/default/switch')) saved = serverCurrent = 'b';
          return workingApi(path);
        };
        await switchKanbanBoard('default');
        return {board: _kanbanCurrentBoard, query: _kanbanBoardQuery()};
    """)
    assert result == {"board": "default", "query": "?board=default"}


@pytest.fixture(scope="module")
def kanban_browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        try:
            yield browser
        finally:
            browser.close()


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
@pytest.mark.parametrize("refresh", ["sse", "poll"])
@pytest.mark.parametrize("initial", ["a", "default"])
def test_refresh_keeps_each_tabs_board(kanban_browser, width, height, refresh, initial):
    state = {"current": "default", "slugs": ["default", "a", "b"], "emit": False}
    requests = []
    context = kanban_browser.new_context(viewport={"width": width, "height": height})
    if refresh == "poll":
        context.add_init_script("window.EventSource = undefined;")

    def serve(route):
        url = urlparse(route.request.url)
        query = parse_qs(url.query)
        selected = query.get("board", [state["current"]])[0]
        requests.append((url.path, selected))
        if url.path.endswith("/events/stream"):
            body = "event: hello\ndata: {}\n\n"
            if state["emit"]:
                state["emit"] = False
                body += 'event: events\ndata: {"cursor":2,"events":[{"task_id":"fixture"}]}\n\n'
            route.fulfill(content_type="text/event-stream", body=body)
            return
        if url.path == "/api/kanban/boards":
            data = {
                "boards": [{"slug": s, "name": "Board " + s} for s in state["slugs"]],
                "current": state["current"],
            }
        elif url.path.endswith("/switch"):
            state["current"] = url.path.split("/")[-2]
            data = {"ok": True}
        elif url.path.endswith("/config"):
            data = {"columns": ["todo"], "lane_by_profile": False}
        elif url.path.endswith("/board"):
            data = {
                "columns": [
                    {
                        "name": "todo",
                        "tasks": [
                            {
                                "id": selected + "-task",
                                "title": "Work belonging to " + selected,
                                "status": "todo",
                                "priority": "normal",
                            }
                        ],
                    }
                ],
                "latest_event_id": 1,
            }
        elif url.path.endswith("/events"):
            data = {"events": [{"task_id": "fixture"}], "latest_event_id": 2}
        elif url.path.endswith("/assignees"):
            data = {"assignees": []}
        elif url.path.endswith("/stats"):
            data = {"by_status": {"todo": 1}}
        else:
            raise AssertionError("unexpected fixture endpoint: " + url.path)
        route.fulfill(json=data)

    context.route("**/api/kanban/**", serve)
    context.route(
        "**/api/onboarding/status",
        lambda route: route.fulfill(json={"completed": True}),
    )

    def open_page():
        page = context.new_page()
        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_function(
            "() => typeof S !== 'undefined' && S._bootReady === true"
        )
        return page

    def choose(page, slug):
        page.locator("#kanbanBoardSwitcherToggle").click()
        page.locator(f'.kanban-board-switcher-item[data-board-slug="{slug}"]').click()
        page.wait_for_function(
            "slug => document.getElementById('kanbanBoardSwitcherName').textContent === 'Board ' + slug",
            arg=slug,
        )
        page.wait_for_function(
            "slug => document.getElementById('kanbanBoard').textContent.includes('Work belonging to ' + slug)",
            arg=slug,
        )

    try:
        first = open_page()
        first.evaluate(
            "slug => localStorage.setItem('hermes-kanban-active-board', slug)", initial
        )
        first.evaluate("switchPanel('kanban')")
        first.wait_for_function(
            "slug => document.getElementById('kanbanBoardSwitcherName').textContent === 'Board ' + slug",
            arg=initial,
        )
        other = open_page()
        other.evaluate("switchPanel('kanban')")
        choose(other, "b")
        assert (
            first.evaluate("localStorage.getItem('hermes-kanban-active-board')") == "b"
        )
        requests.clear()
        with first.expect_response(
            lambda response: urlparse(response.url).path == "/api/kanban/stats"
        ):
            if refresh == "sse":
                state["emit"] = True
                first.evaluate("_kanbanStartEventStream()")
            else:
                first.evaluate("refreshKanbanEvents()")
        first.wait_for_function("() => _kanbanRefreshScheduled === false")
        evidence = os.environ.get("HERMES_KANBAN_EVIDENCE_DIR")
        if evidence:
            target = Path(evidence)
            target.mkdir(parents=True, exist_ok=True)
            first.screenshot(path=str(target / f"{initial}-{refresh}-{width}.png"))
        assert (
            first.locator("#kanbanBoardSwitcherName").text_content()
            == "Board " + initial
        )
        assert (
            "Work belonging to " + initial
            in first.locator("#kanbanBoard").text_content()
        )
        scoped = [
            board
            for path, board in requests
            if path
            in (
                "/api/kanban/config",
                "/api/kanban/assignees",
                "/api/kanban/board",
                "/api/kanban/stats",
            )
        ]
        assert scoped and set(scoped) == {initial}, requests

        # Missing/archived boards still fall back safely, including explicit
        # default requests when another tab/server subsequently selects B.
        if initial == "default":
            choose(first, "a")
        state["slugs"].remove("a")
        state["current"] = "default"
        first.evaluate("loadKanban(false)")
        assert (
            first.locator("#kanbanBoardSwitcherName").text_content() == "Board default"
        )
        state["current"] = "b"
        first.evaluate("loadKanban(false)")
        assert (
            "Work belonging to default" in first.locator("#kanbanBoard").text_content()
        )
        choose(first, "b")
        other.evaluate("loadKanban(false)")
        assert "Work belonging to b" in other.locator("#kanbanBoard").text_content()
    finally:
        context.close()
