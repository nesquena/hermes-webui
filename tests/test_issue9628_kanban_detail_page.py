"""Real isolated app pages; Kanban responses are deterministic API fixtures."""

import os
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from tests._pytest_port import BASE


@pytest.fixture(scope="module")
def detail_browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        try:
            yield browser
        finally:
            browser.close()


def fixture_page(browser, width, initial):
    context = browser.new_context(
        viewport={"width": width, "height": 900 if width > 600 else 844}
    )
    state = {"current": initial, "writes": {"a": [], "b": [], "default": []}}

    def serve(route):
        url = urlparse(route.request.url)
        board = parse_qs(url.query).get("board", [state["current"]])[0]
        method = route.request.method
        task = {
            "id": "shared",
            "title": "Task from " + board,
            "body": "Board-owned work",
            "status": "todo",
        }
        if url.path.endswith("/events/stream"):
            route.fulfill(
                content_type="text/event-stream", body="event: hello\ndata: {}\n\n"
            )
            return
        if url.path == "/api/kanban/boards":
            data = {
                "boards": [
                    {"slug": slug, "name": "Board " + slug}
                    for slug in ("default", "a", "b")
                ],
                "current": state["current"],
            }
        elif url.path.endswith("/switch"):
            state["current"] = url.path.split("/")[-2]
            data = {"ok": True}
        elif method != "GET":
            state["writes"][board].append(url.path)
            data = {"task": task, "ok": True}
        elif url.path.endswith("/config"):
            data = {"columns": ["todo"], "lane_by_profile": False}
        elif url.path.endswith("/board"):
            data = {
                "columns": [{"name": "todo", "tasks": [task]}],
                "latest_event_id": 1,
            }
        elif url.path.endswith("/events"):
            data = {"events": [], "latest_event_id": 1}
        elif url.path.endswith("/assignees"):
            data = {"assignees": []}
        elif url.path.endswith("/stats"):
            data = {"by_status": {"todo": 1}}
        elif url.path.endswith("/log"):
            data = {"content": ""}
        elif url.path.endswith("/tasks/shared"):
            data = {"task": task, "comments": [], "events": [], "links": {}, "runs": []}
        else:
            raise AssertionError("Unexpected Kanban endpoint " + url.path)
        route.fulfill(json=data)

    context.route("**/api/kanban/**", serve)
    context.route(
        "**/api/onboarding/status",
        lambda route: route.fulfill(json={"completed": True}),
    )
    page = context.new_page()
    page.goto(BASE, wait_until="domcontentloaded")
    page.wait_for_function("() => typeof S !== 'undefined' && S._bootReady === true")
    page.evaluate(
        "slug => localStorage.setItem('hermes-kanban-active-board', slug)", initial
    )
    page.evaluate("switchPanel('kanban')")
    page.wait_for_function(
        "slug => document.getElementById('kanbanBoard').textContent.includes('Task from ' + slug)",
        arg=initial,
    )
    page.locator('.kanban-card[data-kanban-task-id="shared"]').click()
    page.locator("#kanbanCommentInput").wait_for(state="visible")
    return context, page, state


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.parametrize("initial", ["a", "default"])
@pytest.mark.parametrize("change", ["refresh", "explicit"])
def test_changed_board_cannot_submit_old_drawer(detail_browser, width, initial, change):
    context, page, state = fixture_page(detail_browser, width, initial)
    try:
        page.locator("#kanbanCommentInput").fill("Comment belonging to " + initial)
        if change == "explicit":
            page.locator("#kanbanBoardSwitcherToggle").click()
            page.locator('.kanban-board-switcher-item[data-board-slug="b"]').click()
        else:
            state["current"] = "b"
            page.evaluate(
                "localStorage.setItem('hermes-kanban-active-board', 'b'); loadKanban(false)"
            )
        page.wait_for_function(
            "() => document.getElementById('kanbanBoardSwitcherName').textContent === 'Board b'"
        )
        evidence = os.environ.get("HERMES_KANBAN_EVIDENCE_DIR")
        if evidence:
            target = Path(evidence)
            target.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(target / f"{initial}-{change}-{width}.png"))
        # On the original code this clicks the still-visible A/default form
        # and the fixture accepts the comment against B's overlapping task ID.
        if page.locator("#kanbanCommentInput").is_visible():
            page.locator("#kanbanTaskPreview .kanban-comment-form button").click()
            page.wait_for_function(
                "() => document.querySelector('#kanbanCommentInput').value === ''"
            )
        assert state["writes"]["b"] == []
        assert page.locator("#kanbanTaskPreview").is_hidden()
        assert page.locator("#kanbanBoard").is_visible()
    finally:
        context.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_open_editor_saves_only_its_original_board(detail_browser, width):
    context, page, state = fixture_page(detail_browser, width, "a")
    try:
        page.locator("#kanbanTaskPreview .kanban-edit-btn").click()
        page.locator("#kanbanTaskModalTitleInput").wait_for(state="visible")
        state["current"] = "b"
        page.evaluate(
            "localStorage.setItem('hermes-kanban-active-board', 'b'); loadKanban(false)"
        )
        page.locator("#kanbanTaskModalTitleInput").fill("Edited task A")
        page.locator("#kanbanTaskModalSubmit").click()
        page.locator("#kanbanTaskModal").wait_for(state="hidden")
        assert state["writes"]["a"] == ["/api/kanban/tasks/shared"]
        assert state["writes"]["b"] == []
    finally:
        context.close()
