#!/usr/bin/env python3
"""#8668 gate regression: a cancelled turn's idle transcript must offer Edit.

WHY THIS EXISTS
  renderMessages() derives Edit/Regenerate from `S.busy` (the #8643 busy-state
  gate). A cancellation that idles the pane WITHOUT a terminal SSE event —
  `/api/chat/cancel` answering `cancelled:false` because the run settled first,
  or the sidebar Stop path — used to call `setBusy(false)` and stop there. That
  clear only touches the composer; the transcript kept the running-turn paint,
  which omits Edit on the last user row, until an unrelated re-render. This
  driver reproduces both cancellation paths on the real page and asserts the
  settled idle transcript still opens the correct prompt.

WHY IT PASSES ON FROZEN MASTER AND FAILS ON THE #8643 BUSY GATE
  Frozen master never hides Edit, so both cancellation paths leave it on
  screen. The #8643 change hides it while `S.busy`; only a cancellation path
  that forgets to repaint after idling loses it. That makes this the exact
  differential the gate asked for: master 1/1, broken integration 0/1,
  repaired head 1/1 again.

WHAT THIS CHECKS
  Per scenario, on a fresh page:
    - import a two-turn transcript through the public /api/session/import;
    - paint the state a running turn leaves (S.busy, owned stream, INFLIGHT,
      one more user row) with the production renderMessages();
    - drive the production cancellation entry with ONLY the
      /api/chat/cancel HTTP boundary controlled;
    - after the pane reports idle, the last user row must carry Edit, tapping
      it must open that turn's prompt, Copy must still be there, and the
      queue-drain hook must have fired exactly once for this session.
  Scenario "cancel-stream": cancelStream() with `{cancelled:false}`.
  Scenario "sidebar-stop": cancelSessionStream() on the current session.

SCOPE
  Agent-free, like tests/browser_smoke.py: the real server.py on an ephemeral
  port with isolated temp state. `HERMES_DISABLE_LAZY_INSTALLS=1` is forced
  because there is no agent here.

USAGE
  python tests/browser_8668_cancel_idle_actions.py

EXIT CODES
  0 — every check passed
  1 — a check failed (regression)
  2 — Playwright or its Chromium executable is unavailable
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from browser_conversation_lifecycle import (  # noqa: E402
    _capture_page_errors,
    _start_webui_server,
    _terminate_process,
)

FINAL_TEXT = "Final answer for the running-turn action buttons."
MESSAGES = [
    {"role": "user", "content": "Run the two-step job."},
    {
        "role": "assistant",
        "content": "Interim answer: checking the workspace first.",
        "tool_calls": [
            {
                "id": "busy-actions-tool-1",
                "type": "function",
                "function": {"name": "terminal", "arguments": '{"command":"pwd"}'},
            }
        ],
    },
    {"role": "tool", "tool_call_id": "busy-actions-tool-1", "content": "/workspace"},
    {"role": "assistant", "content": FINAL_TEXT},
]
PROBE_USER_TEXT = "Probe message for the cancellation path."
LAST_USER_IDX = str(len(MESSAGES))

IMPORT_AND_LOAD_JS = """async ({messages, finalText}) => {
  const response = await fetch('/api/session/import', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({title: 'Cancellation idle actions', messages}),
  });
  const data = await response.json();
  if (!response.ok || !data.session || !data.session.session_id) {
    throw new Error(`session import failed: ${JSON.stringify(data)}`);
  }
  // The import response seeds S.messages, so a plain loadSession treats the
  // transcript as already resident. Drop the local copy so the load renders it.
  S.session = null;
  S.messages = [];
  await loadSession(data.session.session_id, {force: true});
  await new Promise((resolve, reject) => {
    const deadline = Date.now() + 15000;
    const check = () => {
      const text = (document.querySelector('#msgInner') || {}).innerText || '';
      if (text.includes(finalText)) return resolve();
      if (Date.now() >= deadline) return reject(new Error('loaded session never rendered the final answer'));
      setTimeout(check, 50);
    };
    check();
  });
  return data.session.session_id;
}
"""

ACTION_BUTTONS_JS = """() => {
  const rowsWith = (selector, needle) => Array.from(document.querySelectorAll(selector))
    .filter(row => row.querySelector('.msg-foot'))
    .map(row => ({
      idx: row.dataset.msgIdx,
      has: !!row.querySelector(`button[onclick*="${needle}"]`),
    }));
  const assistant = rowsWith('.assistant-segment[data-msg-idx]', 'regenerateResponse(this)');
  const users = rowsWith('.msg-row[data-role="user"]', 'editMessage(this)');
  const copy = Array.from(document.querySelectorAll('.assistant-segment[data-msg-idx] .msg-foot'))
    .filter(foot => foot.querySelector('button[onclick*="copyMsg(this)"]')).length;
  return {
    busy: !!S.busy,
    regenerate: assistant.filter(row => row.has).map(row => row.idx),
    assistantRows: assistant.map(row => row.idx),
    edit: users.filter(row => row.has).map(row => row.idx),
    copyCount: copy,
    renderedText: ((document.querySelector('#msgInner') || {}).innerText || '').slice(0, 200),
  };
}
"""

# The exact state a running turn leaves behind: the owned stream id, the busy
# flag, an INFLIGHT snapshot, one more user row, and a render that ran while
# busy (which is what omits Edit on the #8643 gate). The queue-drain hook is
# wrapped so the single-drain contract is observable.
SETUP_JS = """({sid, streamId, userText}) => {
  S.session.active_stream_id = streamId;
  S.activeStreamId = streamId;
  S.messages.push({role: 'user', content: userText});
  S.busy = true;
  INFLIGHT[sid] = {messages: S.messages.slice(), uploaded: [], toolCalls: []};
  window.__drains = [];
  const realShift = window.shiftQueuedSessionMessage;
  window.shiftQueuedSessionMessage = function (owner) {
    window.__drains.push(owner);
    return realShift.apply(this, arguments);
  };
  window.__renderLog = [];
  const realRender = window.renderMessages;
  window.renderMessages = function () {
    window.__renderLog.push(!!S.busy);
    return realRender.apply(this, arguments);
  };
  renderMessages();
  const probe = %s;
  return probe();
}""" % ACTION_BUTTONS_JS

EDIT_BUTTON = '#msgInner button[onclick="editMessage(this)"]'


def _exercise(page, mode: str) -> list[str]:
    """Drive one cancellation path on a fresh page and return its problems."""
    sid = page.evaluate(IMPORT_AND_LOAD_JS, {"messages": MESSAGES, "finalText": FINAL_TEXT})
    stream_id = f"probe-{mode}-stream"
    cancel_hits: list[str] = []

    def boundary(route):
        url = urlsplit(route.request.url)
        if url.path == "/api/chat/cancel":
            cancel_hits.append(url.query)
            route.fulfill(json={"cancelled": False} if mode == "cancel-stream"
                          else {"ok": True, "cancelled": True})
        else:
            route.fallback()

    pattern = "**/api/chat/cancel*"
    page.route(pattern, boundary)
    try:
        busy = page.evaluate(SETUP_JS, {"sid": sid, "streamId": stream_id, "userText": PROBE_USER_TEXT})
        problems: list[str] = []
        if not busy["busy"] or busy["copyCount"] < 1 or FINAL_TEXT not in busy["renderedText"]:
            problems.append(f"{mode}: could not paint the running-turn state: {busy}")
        if mode == "cancel-stream":
            accepted = page.evaluate("() => cancelStream('probe-cancel')")
        else:
            accepted = page.evaluate("() => cancelSessionStream(S.session)")
        if not accepted:
            problems.append(f"{mode}: the cancellation entry reported failure")
        page.wait_for_function("() => !S.busy && !S.activeStreamId", timeout=10000)
        idle = page.evaluate(ACTION_BUTTONS_JS)
        drains = page.evaluate("() => window.__drains")
        renders = page.evaluate("() => window.__renderLog")
        if len(cancel_hits) != 1:
            problems.append(f"{mode}: expected exactly one /api/chat/cancel, saw {len(cancel_hits)}")
        if idle["busy"]:
            problems.append(f"{mode}: the pane never reported idle: {idle}")
        if not idle["copyCount"] or FINAL_TEXT not in idle["renderedText"]:
            problems.append(f"{mode}: the transcript itself did not render: {idle}")
        if idle["edit"] != [LAST_USER_IDX]:
            problems.append(
                f"{mode}: Edit sits on rows {idle['edit']}, expected the last user row"
                f" [{LAST_USER_IDX}] after the pane went idle (renders recorded: {renders})"
            )
        if drains != [sid]:
            problems.append(f"{mode}: queue drain fired {drains}, expected exactly [{sid!r}]")
        if not problems:
            page.locator(EDIT_BUTTON).first.click(timeout=10000)
            draft = page.locator("#msgInner .msg-edit-area").input_value(timeout=5000)
            if draft != PROBE_USER_TEXT:
                problems.append(f"{mode}: Edit opened {draft!r}, expected {PROBE_USER_TEXT!r}")
        if not problems:
            print(f"OK  {mode} — cancelled turn repaints an idle transcript with working Edit")
        return problems
    finally:
        page.unroute(pattern, boundary)


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SETUP FAIL: playwright is not installed", file=sys.stderr)
        return 2

    repo_root = Path(__file__).resolve().parent.parent
    state_tmp = tempfile.TemporaryDirectory(prefix="hermes-8668-cancel-")
    state_dir = Path(state_tmp.name)
    agent_dir = state_dir / "no-agent"
    workspace_dir = state_dir / "workspace"
    agent_dir.mkdir()
    workspace_dir.mkdir()
    (agent_dir / "run_agent.py").write_text('"""Test-only agent stub."""\n', encoding="utf-8")

    env = os.environ.copy()
    for key in list(env):
        if key.endswith("_API_KEY"):
            env.pop(key, None)
    for key in ("API_SERVER_KEY", "HERMES_WEBUI_PASSWORD"):
        env.pop(key, None)
    env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    env.update({
        "HERMES_WEBUI_HOST": "127.0.0.1",
        "HERMES_WEBUI_TEST_NETWORK_BLOCK": "1",
        "HERMES_WEBUI_STATE_DIR": str(state_dir / "webui-state"),
        "HERMES_HOME": str(state_dir / "hermes-home"),
        "HERMES_BASE_HOME": str(state_dir / "hermes-home"),
        "HERMES_CONFIG_PATH": str(state_dir / "hermes-home" / "config.yaml"),
        "HERMES_WEBUI_SKIP_ONBOARDING": "1",
        "HERMES_WEBUI_AGENT_DIR": str(agent_dir),
        "HERMES_WEBUI_DEFAULT_WORKSPACE": str(workspace_dir),
    })

    failures: list[str] = []
    proc = log = log_path = None
    try:
        proc, log, log_path, base_url = _start_webui_server(repo_root, env, state_dir)
        with sync_playwright() as playwright:
            for mode in ("cancel-stream", "sidebar-stop"):
                try:
                    browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
                except Exception as launch_error:  # noqa: BLE001
                    if "Executable doesn't exist at" in str(launch_error):
                        print(
                            "SKIP: playwright chromium executable is unavailable;"
                            " run `playwright install chromium`",
                            file=sys.stderr,
                        )
                        return 2
                    raise
                context = browser.new_context(
                    base_url=base_url, viewport={"width": 1440, "height": 900},
                    locale="en-US", reduced_motion="reduce", service_workers="block",
                )
                page = context.new_page()
                errors = _capture_page_errors(page)
                page.set_default_timeout(60000)
                page.goto("/", wait_until="domcontentloaded", timeout=60000)
                page.wait_for_selector("#msg", state="visible", timeout=15000)
                page.wait_for_function("() => typeof window._autoScrollFollow === 'boolean'", timeout=15000)
                try:
                    failures.extend(_exercise(page, mode))
                    failures.extend(f"{mode} pageerror: {kind} {text}" for kind, text in errors)
                finally:
                    context.close()
                    browser.close()
    except Exception as error:  # noqa: BLE001 — reported as a gate failure
        failures.append(f"driver error: {type(error).__name__}: {error}")
        if log_path is not None and Path(log_path).exists():
            failures.append("last server log tail:\n"
                            + Path(log_path).read_text(encoding="utf-8", errors="replace")[-2000:])
    finally:
        if proc is not None:
            _terminate_process(proc)
        if log is not None:
            log.close()
        state_tmp.cleanup()

    if failures:
        print("\nCANCELLED-TURN IDLE ACTIONS GATE FAILED:", file=sys.stderr)
        for failure in failures:
            print(f"  {failure}", file=sys.stderr)
        return 1
    print("\nCANCELLED-TURN IDLE ACTIONS GATE PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
