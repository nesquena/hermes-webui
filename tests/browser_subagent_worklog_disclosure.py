#!/usr/bin/env python3
"""Headless browser gate: explicit worklog disclosure choices on delegated
subagent transcripts survive navigation, cache restores, updates and reload,
and default expansion never leaks as an explicit user choice.

Boots the real server.py with isolated state (via browser_child_env), loads
the real production page in headless Chromium, serves controlled subagent
session fixtures over /api/sessions and /api/session, and drives trusted mouse
clicks plus the real loadSession() navigation entrypoint.

Run:
    python tests/browser_subagent_worklog_disclosure.py
    python tests/browser_subagent_worklog_disclosure.py --screenshots /path/to/dir

Exits 0 on success, 1 on a failed check, 2 on a setup problem.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlparse

if __package__:  # python -m tests.<gate> (package import); else run as a script from tests/
    from ._browser_child_env import browser_child_env
else:
    from _browser_child_env import browser_child_env


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_health(base: str, proc: subprocess.Popen, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(base + "/health", timeout=2) as r:
                if r.status == 200:
                    return proc.poll() is None
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.25)
    return False


def _tool_call(idx: int, *, reasoning: str = "", content: str = "") -> dict:
    return {
        "role": "assistant",
        "content": content,
        "reasoning": reasoning,
        "tool_calls": [
            {
                "id": f"tc_{idx}",
                "type": "function",
                "function": {
                    "name": "terminal",
                    "arguments": json.dumps({"command": f"echo step {idx}"}),
                },
            }
        ],
    }


def _tool_result(idx: int) -> dict:
    return {
        "role": "tool",
        "tool_call_id": f"tc_{idx}",
        "content": json.dumps({"output": f"ok {idx}"}),
    }


THREE_TOOL_ONLY = [
    {"role": "user", "content": "Run checks"},
    _tool_call(1), _tool_result(1),
    _tool_call(2), _tool_result(2),
    _tool_call(3), _tool_result(3),
]
FINAL_ANSWER = {"role": "assistant", "content": "All checks passed."}


def _build_fixtures() -> dict[str, dict]:
    return {
        "child-running": {
            "session": {
                "session_id": "child-running",
                "title": "Subagent running",
                "parent_session_id": "parent-1",
                "relationship_type": "child_session",
                "source_tag": "subagent",
                "raw_source": "subagent",
                "read_only": True,
                "is_cli_session": False,
                "active": True,
                "message_count": len(THREE_TOOL_ONLY),
                "updated_at": 1700000100.0,
                "model": "test-model",
            },
            "messages": list(THREE_TOOL_ONLY),
        },
        "child-ended": {
            "session": {
                "session_id": "child-ended",
                "title": "Subagent ended unanswered",
                "parent_session_id": "parent-1",
                "relationship_type": "child_session",
                "source_tag": "subagent",
                "raw_source": "subagent",
                "read_only": True,
                "is_cli_session": False,
                "active": False,
                "message_count": len(THREE_TOOL_ONLY),
                "updated_at": 1700000200.0,
                "model": "test-model",
            },
            "messages": list(THREE_TOOL_ONLY),
        },
        "other-webui": {
            "session": {
                "session_id": "other-webui",
                "title": "Other WebUI",
                "source_tag": "webui",
                "raw_source": "webui",
                "read_only": False,
                "message_count": 2,
                "updated_at": 1700000300.0,
                "model": "test-model",
            },
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"},
            ],
        },
    }


def _wait_until(page, expr: str, arg=None, timeout_ms: int = 5000) -> bool:
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        if page.evaluate(expr, arg):
            return True
        page.wait_for_timeout(50)
    return False


def _run_checks(page, fixtures: dict[str, dict], screenshot_dir: Path | None) -> list[str]:
    failures: list[str] = []

    def nav(sid: str, force: bool = False) -> None:
        page.evaluate("([s, f]) => loadSession(s, f ? {force: true} : {})", [sid, force])
        ok = _wait_until(
            page,
            "s => !!(typeof S !== 'undefined' && S.session && S.session.session_id === s && document.querySelector('#msgInner .msg, #msgInner .assistant-turn'))",
            sid,
        )
        if not ok:
            raise RuntimeError(f"Timed out waiting for session {sid} to render")
        page.wait_for_timeout(200)

    def inspect_first() -> dict:
        return page.evaluate("""() => {
          const wg = document.querySelector('#msgInner .tool-worklog-group');
          const tg = wg ? wg.querySelector('.tool-group[data-tool-worklog-tool-group="1"]') : null;
          const wgHead = wg ? wg.querySelector('.tool-worklog-summary,.tool-call-group-summary') : null;
          const tgHead = tg ? tg.querySelector('.tool-group-head,.tool-worklog-tool-group-head') : null;
          return {
            outerCollapsed: wg ? wg.classList.contains('tool-call-group-collapsed') : null,
            outerAria: wgHead ? wgHead.getAttribute('aria-expanded') : null,
            innerOpen: tg ? tg.classList.contains('open') : null,
            innerCollapsed: tg ? tg.classList.contains('tool-worklog-tool-group-collapsed') : null,
            innerAria: tgHead ? tgHead.getAttribute('aria-expanded') : null,
          };
        }""")

    def dismiss_setup() -> None:
        for sel in ("#setupSkipBtn", "#onboardingSkipBtn", "button:has-text('Skip')", ".setup-close"):
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible():
                loc.first.click()
                page.wait_for_timeout(200)

    def explicitly_close_inner() -> dict:
        st = inspect_first()
        head = page.locator("#msgInner .tool-group-head").first
        if st["innerOpen"]:
            head.click()
        else:
            head.click()
            page.wait_for_timeout(100)
            head.click()
        page.wait_for_timeout(150)
        return inspect_first()

    def reset_browser_state() -> None:
        page.evaluate("() => { localStorage.clear(); if (typeof _sessionHtmlCache !== 'undefined') _sessionHtmlCache.clear(); }")

    dismiss_setup()

    # Check 1: Running tool-only subagent — explicit inner collapse survives
    # session switch-away/back (both unchanged-session and cache-miss update) and reload.
    reset_browser_state()
    nav("child-running")
    after_click = explicitly_close_inner()
    if after_click["innerOpen"] is not False or after_click["innerAria"] != "false":
        failures.append(f"check1: explicit click did not close inner tool group: {after_click}")

    nav("other-webui")
    nav("child-running")
    after_switch = inspect_first()
    if after_switch["innerOpen"] is not False or after_switch["innerCollapsed"] is not True or after_switch["innerAria"] != "false":
        failures.append(f"check1: explicit inner close lost after session switch-back: {after_switch}")
    if screenshot_dir is not None:
        page.screenshot(path=str(screenshot_dir / "check1_running_inner_closed_after_switch.png"))

    nav("other-webui")
    fixtures["child-running"]["messages"] = [*THREE_TOOL_ONLY, _tool_call(4), _tool_result(4)]
    fixtures["child-running"]["session"]["message_count"] = len(fixtures["child-running"]["messages"])
    fixtures["child-running"]["session"]["updated_at"] = 1700000150.0
    nav("child-running")
    after_miss = inspect_first()
    if after_miss["innerOpen"] is not False or after_miss["innerCollapsed"] is not True or after_miss["innerAria"] != "false":
        failures.append(f"check1: explicit inner close lost after cache-miss switch-back: {after_miss}")

    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#msgInner", timeout=10000)
    page.wait_for_timeout(400)
    dismiss_setup()
    nav("child-running")
    after_reload = inspect_first()
    if after_reload["innerOpen"] is not False or after_reload["innerAria"] != "false":
        failures.append(f"check1: explicit inner close lost after full page reload: {after_reload}")

    # Restore child-running fixture
    fixtures["child-running"]["messages"] = list(THREE_TOOL_ONLY)
    fixtures["child-running"]["session"]["message_count"] = len(THREE_TOOL_ONLY)
    fixtures["child-running"]["session"]["updated_at"] = 1700000100.0

    # Check 2: Ended-unanswered tool-only subagent — explicit inner collapse survives
    # session switch-away/back and full reload.
    reset_browser_state()
    nav("other-webui")
    nav("child-ended")
    after_ended_click = explicitly_close_inner()
    if after_ended_click["innerOpen"] is not False:
        failures.append(f"check2: explicit click did not close ended inner tool group: {after_ended_click}")
    nav("other-webui")
    nav("child-ended")
    after_ended_switch = inspect_first()
    if after_ended_switch["innerOpen"] is not False or after_ended_switch["innerAria"] != "false":
        failures.append(f"check2: ended-unanswered explicit inner close lost after switch-back: {after_ended_switch}")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#msgInner", timeout=10000)
    page.wait_for_timeout(400)
    dismiss_setup()
    nav("child-ended")
    after_ended_reload = inspect_first()
    if after_ended_reload["innerOpen"] is not False or after_ended_reload["innerAria"] != "false":
        failures.append(f"check2: ended-unanswered explicit inner close lost after reload: {after_ended_reload}")

    # Check 3: Default auto-open must NOT leak as an explicit user open when
    # thinking arrives in-place (worklog is no longer tool-only).
    reset_browser_state()
    nav("other-webui")
    nav("child-running")
    fixtures["child-running"]["messages"] = [
        *THREE_TOOL_ONLY,
        _tool_call(4, reasoning="evaluating next step"),
        _tool_result(4),
    ]
    fixtures["child-running"]["session"]["message_count"] = len(fixtures["child-running"]["messages"])
    fixtures["child-running"]["session"]["updated_at"] = 1700000190.0
    nav("child-running", force=True)
    after_thinking = inspect_first()
    if after_thinking["innerOpen"] is not False or after_thinking["innerAria"] != "false":
        failures.append(f"check3: default auto-open leaked onto thinking worklog: {after_thinking}")
    if screenshot_dir is not None:
        page.screenshot(path=str(screenshot_dir / "check3_thinking_keeps_inner_closed.png"))

    # Restore child-running fixture
    fixtures["child-running"]["messages"] = list(THREE_TOOL_ONLY)
    fixtures["child-running"]["session"]["message_count"] = len(THREE_TOOL_ONLY)
    fixtures["child-running"]["session"]["updated_at"] = 1700000100.0

    # Check 4: Explicit outer worklog collapse on running subagent survives switch-back and reload.
    reset_browser_state()
    nav("other-webui")
    nav("child-running")
    page.locator("#msgInner .tool-worklog-summary").first.click()
    page.wait_for_timeout(150)
    nav("other-webui")
    nav("child-running")
    outer_switch = inspect_first()
    if outer_switch["outerCollapsed"] is not True or outer_switch["outerAria"] != "false":
        failures.append(f"check4: explicit outer close lost after switch-back: {outer_switch}")

    # Check 5: Loading earlier messages and a sliding window on a later visit must not
    # reopen a collapsed running tool group or swap state onto another group.
    turn1 = [
        {"role": "user", "content": "First pass"},
        _tool_call(11), _tool_result(11),
        _tool_call(12), _tool_result(12),
        FINAL_ANSWER,
    ]
    turn2 = [
        {"role": "user", "content": "Second pass"},
        _tool_call(13), _tool_result(13),
        _tool_call(14), _tool_result(14),
    ]
    turn3 = [
        {"role": "user", "content": "Third pass"},
        _tool_call(15), _tool_result(15),
        _tool_call(16), _tool_result(16),
    ]

    def inspect_all_inner() -> list[dict]:
        return page.evaluate("""() =>
          Array.from(document.querySelectorAll('#msgInner .tool-group[data-tool-worklog-tool-group="1"]')).map(tg => ({
            open: tg.classList.contains('open'),
            collapsed: tg.classList.contains('tool-worklog-tool-group-collapsed'),
            aria: tg.querySelector('.tool-group-head,.tool-worklog-tool-group-head')?.getAttribute('aria-expanded'),
          }))
        """)

    reset_browser_state()
    fixtures["child-running"]["messages"] = list(turn2)
    fixtures["child-running"]["all_messages"] = list(turn1 + turn2)
    fixtures["child-running"]["messages_truncated"] = True
    fixtures["child-running"]["messages_offset"] = len(turn1)
    fixtures["child-running"]["session"]["message_count"] = len(turn1 + turn2)
    fixtures["child-running"]["session"]["updated_at"] = 1700000210.0
    nav("other-webui")
    nav("child-running", force=True)
    after_collapse_t2 = explicitly_close_inner()
    if after_collapse_t2["innerOpen"] is not False:
        failures.append(f"check5: failed to collapse Turn 2 inner group: {after_collapse_t2}")

    # Trigger real _loadOlderMessages() to prepend Turn 1 in-place.
    page.evaluate("() => _loadOlderMessages()")
    ok_prep = _wait_until(
        page,
        "() => document.querySelectorAll('#msgInner .tool-worklog-group').length === 2",
    )
    if not ok_prep:
        failures.append("check5: _loadOlderMessages did not render both worklog groups")
    else:
        page.wait_for_timeout(150)
        # Expand Turn 1's outer worklog if deferred so both inner tool groups can be inspected.
        if page.locator("#msgInner .tool-worklog-group").first.evaluate("el => el.classList.contains('tool-call-group-collapsed')"):
            page.locator("#msgInner .tool-worklog-summary").first.click()
            page.wait_for_timeout(150)
        after_prepend = inspect_all_inner()
        if len(after_prepend) != 2 or after_prepend[0]["open"] is not False or after_prepend[1]["open"] is not False:
            failures.append(f"check5: prepending earlier messages reopened collapsed Turn 2 or leaked state: {after_prepend}")

        # Explicitly open Turn 1 inner group (saved 'open') and ensure Turn 2 inner group is explicitly closed.
        page.locator("#msgInner .tool-group-head").first.click()
        page.wait_for_timeout(120)
        t2_now = inspect_all_inner()
        if len(t2_now) == 2 and t2_now[1]["open"]:
            page.locator("#msgInner .tool-group-head").nth(1).click()
            page.wait_for_timeout(120)

        # Slide the loaded window forward on a later visit: [Turn 2 settled, Turn 3 running].
        nav("other-webui")
        fixtures["child-running"]["messages"] = list(turn2 + [FINAL_ANSWER] + turn3)
        fixtures["child-running"].pop("all_messages", None)
        fixtures["child-running"]["messages_truncated"] = True
        fixtures["child-running"]["messages_offset"] = len(turn1)
        fixtures["child-running"]["session"]["message_count"] = len(turn1 + turn2 + [FINAL_ANSWER] + turn3)
        fixtures["child-running"]["session"]["updated_at"] = 1700000250.0
        nav("child-running", force=True)
        if page.locator("#msgInner .tool-worklog-group").first.evaluate("el => el.classList.contains('tool-call-group-collapsed')"):
            page.locator("#msgInner .tool-worklog-summary").first.click()
            page.wait_for_timeout(150)
        after_slide = inspect_all_inner()
        if len(after_slide) != 2 or after_slide[0]["open"] is not False or after_slide[1]["open"] is not True:
            failures.append(f"check5: sliding window swapped saved disclosure across groups: {after_slide}")

    # Check 6: the loaded window can start mid-turn. Earlier calls that join the same tool
    # group, or a later visit that loads only its tail, must keep the explicit collapse.
    earlier_calls = [
        {"role": "user", "content": "Long pass"},
        _tool_call(21), _tool_result(21),
        _tool_call(22), _tool_result(22),
    ]
    later_calls = [_tool_call(23), _tool_result(23), _tool_call(24), _tool_result(24)]

    def load_mid_turn_window(updated_at: float) -> None:
        nav("other-webui")
        fixtures["child-running"]["messages"] = list(later_calls)
        fixtures["child-running"]["all_messages"] = list(earlier_calls + later_calls)
        fixtures["child-running"]["messages_truncated"] = True
        fixtures["child-running"]["messages_offset"] = len(earlier_calls)
        fixtures["child-running"]["session"]["message_count"] = len(earlier_calls + later_calls)
        fixtures["child-running"]["session"]["updated_at"] = updated_at
        nav("child-running", force=True)

    def load_earlier_calls() -> bool:
        page.evaluate("() => _loadOlderMessages()")
        ok = _wait_until(
            page,
            "() => document.querySelectorAll('#msgInner .tool-group .tool-card-row').length === 4",
        )
        page.wait_for_timeout(150)
        return ok

    reset_browser_state()
    load_mid_turn_window(1700000310.0)
    if explicitly_close_inner()["innerOpen"] is not False:
        failures.append("check6: failed to collapse the mid-turn tool group")
    if not load_earlier_calls():
        failures.append("check6: _loadOlderMessages did not add the earlier calls to the group")
    after_join = inspect_all_inner()
    if len(after_join) != 1 or after_join[0]["open"] is not False or after_join[0]["aria"] != "false":
        failures.append(f"check6: loading earlier calls reopened the collapsed group: {after_join}")

    reset_browser_state()
    load_mid_turn_window(1700000320.0)
    if not load_earlier_calls():
        failures.append("check6: _loadOlderMessages did not add the earlier calls before the collapse")
    if explicitly_close_inner()["innerOpen"] is not False:
        failures.append("check6: failed to collapse the fully loaded tool group")
    load_mid_turn_window(1700000330.0)
    after_tail = inspect_all_inner()
    if len(after_tail) != 1 or after_tail[0]["open"] is not False or after_tail[0]["aria"] != "false":
        failures.append(f"check6: a later mid-turn window reopened the collapsed group: {after_tail}")

    # The group outgrows the window: none of the calls on screen at the click are loaded.
    nav("other-webui")
    fixtures["child-running"]["messages"] = [_tool_call(35), _tool_result(35), _tool_call(36), _tool_result(36)]
    fixtures["child-running"].pop("all_messages", None)
    fixtures["child-running"]["messages_offset"] = 29
    fixtures["child-running"]["session"]["message_count"] = 33
    fixtures["child-running"]["session"]["updated_at"] = 1700000340.0
    nav("child-running", force=True)
    after_outgrown = inspect_all_inner()
    if len(after_outgrown) != 1 or after_outgrown[0]["open"] is not False:
        failures.append(f"check6: the collapsed group reopened after outgrowing the window: {after_outgrown}")

    # Restore child-running fixture
    fixtures["child-running"].pop("all_messages", None)
    fixtures["child-running"].pop("messages_truncated", None)
    fixtures["child-running"].pop("messages_offset", None)
    fixtures["child-running"]["messages"] = list(THREE_TOOL_ONLY)
    fixtures["child-running"]["session"]["message_count"] = len(THREE_TOOL_ONLY)
    fixtures["child-running"]["session"]["updated_at"] = 1700000100.0

    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", default=None, help="Repo checkout to launch server.py from")
    parser.add_argument("--screenshots", default=None, help="Directory to save diagnostic screenshots")
    parser.add_argument("--viewport", default="1920x1080", help="Viewport WxH (default 1920x1080)")
    args = parser.parse_args(argv)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: playwright not installed", file=sys.stderr)
        return 2

    vw, vh = (int(part) for part in args.viewport.lower().split("x", 1))
    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path(__file__).resolve().parents[1]
    server_py = repo_root / "server.py"
    if not server_py.is_file():
        print(f"SETUP FAIL: server.py not found at {server_py}", file=sys.stderr)
        return 2

    port = int(os.environ.get("SUBAGENT_WORKLOG_GATE_PORT") or _free_port())
    base = f"http://127.0.0.1:{port}"
    state_dir = Path(tempfile.mkdtemp(prefix="hermes-subagent-worklog-gate-"))
    screenshot_dir = Path(args.screenshots) if args.screenshots else None
    if screenshot_dir is not None:
        screenshot_dir.mkdir(parents=True, exist_ok=True)

    env = browser_child_env(
        state_dir,
        extra={
            "HERMES_WEBUI_PORT": str(port),
            "HERMES_WEBUI_HOST": "127.0.0.1",
            "HERMES_WEBUI_STATE_DIR": state_dir,
            "HERMES_HOME": state_dir,
            "HERMES_BASE_HOME": state_dir,
            "HERMES_WEBUI_SKIP_ONBOARDING": "1",
            "HERMES_WEBUI_AGENT_DIR": state_dir / "no-agent",
        },
    )
    server_python = os.environ.get("SUBAGENT_WORKLOG_SERVER_PYTHON") or sys.executable
    log_path = state_dir / "server.log"
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [server_python, str(server_py)],
        cwd=str(repo_root),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}),
    )
    try:
        if not _wait_for_health(base, proc, timeout=30.0):
            log_file.flush()
            print("SETUP FAIL: server did not become healthy", file=sys.stderr)
            print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:], file=sys.stderr)
            return 2

        fixtures = _build_fixtures()
        page_errors: list[str] = []
        launch_kwargs: dict = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage"],
        }
        exe = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
        if exe:
            launch_kwargs["executable_path"] = exe

        with sync_playwright() as pw:
            browser = pw.chromium.launch(**launch_kwargs)
            ctx = browser.new_context(viewport={"width": vw, "height": vh}, base_url=base)
            page = ctx.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            def handle_session(route):
                qs = parse_qs(urlparse(route.request.url).query)
                sid = (qs.get("session_id") or [""])[0]
                if sid in fixtures:
                    fx = fixtures[sid]
                    sess = dict(fx["session"])
                    if (qs.get("messages") or ["0"])[0] == "1":
                        all_msgs = fx.get("all_messages")
                        msg_limit = int((qs.get("msg_limit") or ["0"])[0] or 0)
                        has_before = "msg_before" in qs
                        if all_msgs and (has_before or msg_limit > 30):
                            sess["messages"] = list(all_msgs)
                            sess["_messages_truncated"] = False
                            sess["_messages_offset"] = 0
                        else:
                            sess["messages"] = list(fx["messages"])
                            sess["_messages_truncated"] = bool(fx.get("messages_truncated", False))
                            sess["_messages_offset"] = int(fx.get("messages_offset", 0))
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"session": sess}))
                    return
                route.continue_()

            def handle_sessions(route):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"sessions": [dict(fx["session"]) for fx in fixtures.values()]}),
                )

            page.route("**/api/session?*", handle_session)
            page.route("**/api/sessions*", handle_sessions)

            page.goto("/", wait_until="domcontentloaded")
            page.wait_for_selector("#msgInner", timeout=10000)
            page.wait_for_timeout(500)

            failures = _run_checks(page, fixtures, screenshot_dir)
            if page_errors:
                failures.append(f"uncaught page errors: {page_errors}")
            ctx.close()
            browser.close()

        if failures:
            print("SUBAGENT WORKLOG DISCLOSURE GATE FAILED:", file=sys.stderr)
            for msg in failures:
                print(f"  - {msg}", file=sys.stderr)
            return 1
        print(f"SUBAGENT WORKLOG DISCLOSURE GATE PASSED ({vw}x{vh})")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()
        shutil.rmtree(state_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
