"""Regression tests for #9486 — ownership of the delayed 'terminal_closed' close.

The terminal pane schedules ``closeComposerTerminal(null,{skipApi:true})`` 260 ms
after the shell's SSE stream reports ``terminal_closed``. That callback carried no
identity, so if the user restarted the terminal inside the window
(``restartComposerTerminal``) the stale timer closed the *replacement* shell and
left ``TERMINAL_UI.open === false``.

Same defect class as #1694 (an event may not mutate a pane it no longer owns):
the scheduled close must be tied to the source that ended, and a restart must
cancel the queued timer. The legitimate path (shell exited, nobody restarted)
must still close after 260 ms.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TERMINAL_JS = (REPO_ROOT / "static" / "terminal.js").read_text(encoding="utf-8")
HARNESS_JS = REPO_ROOT / "tests" / "_terminal_closed_timer_harness.js"
NODE = shutil.which("node")


def _body_from_brace(src: str, brace: int, label: str) -> str:
    assert brace >= 0, f"body opening brace not found for: {label}"
    depth = 1
    i = brace + 1
    while i < len(src) and depth:
        ch = src[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        i += 1
    assert depth == 0, f"body did not close for: {label}"
    return src[brace + 1 : i - 1]


def _brace_body_after(src: str, marker: str) -> str:
    start = src.find(marker)
    assert start >= 0, f"marker not found: {marker}"
    brace = src.find("{", start)
    return _body_from_brace(src, brace, marker)


def _event_body(event_name: str) -> str:
    return _brace_body_after(TERMINAL_JS, f"source.addEventListener('{event_name}'")


def _function_body(name: str) -> str:
    marker = f"function {name}("
    start = TERMINAL_JS.find(marker)
    assert start >= 0, f"function not found: {name}"
    signature_end = TERMINAL_JS.find("){", start)
    assert signature_end >= 0, f"function body not found: {name}"
    return _body_from_brace(TERMINAL_JS, signature_end + 1, name)


def test_terminal_closed_timer_is_owner_guarded_and_keeps_the_delay():
    """The 260 ms close must check stream ownership before closing the pane."""
    body = _event_body("terminal_closed")
    timeout_at = body.find("setTimeout(")
    assert timeout_at != -1, "terminal_closed handler must still schedule the delayed close"
    scheduled = body[timeout_at:]
    close_at = scheduled.find("closeComposerTerminal(null,{skipApi:true})")
    assert close_at != -1, "delayed close call disappeared from the terminal_closed path"
    # A bare substring search is vacuous here: "TERMINAL_UI.sourceCloseTimer"
    # also contains "TERMINAL_UI.source". Match the actual guard statement.
    guard = re.search(r"if\s*\(\s*TERMINAL_UI\.source\s*\)\s*return\s*;?", scheduled)
    assert guard, (
        "delayed close callback must re-check stream ownership "
        "(if(TERMINAL_UI.source)return;) before closing the pane"
    )
    assert guard.start() < close_at, "ownership guard must run before the delayed close"
    assert "},260)" in scheduled or ",260)" in scheduled, "legit close delay must stay 260 ms"
    # The closed banner is user-visible behaviour and must not change.
    assert "[terminal closed]" in body


def test_terminal_closed_timer_is_tracked_and_cancelled_on_restart():
    """A restart inside the window must cancel the queued close, not inherit it."""
    assert "sourceCloseTimer:null," in TERMINAL_JS
    assert "function _cancelScheduledTerminalClose()" in TERMINAL_JS
    helper = _function_body("_cancelScheduledTerminalClose")
    assert "clearTimeout(TERMINAL_UI.sourceCloseTimer)" in helper
    assert "TERMINAL_UI.sourceCloseTimer=null" in helper

    restart_body = _function_body("restartComposerTerminal")
    assert "_cancelScheduledTerminalClose();" in restart_body

    close_body = _function_body("closeComposerTerminal")
    assert "_cancelScheduledTerminalClose();" in close_body

    # The terminal_closed handler stores the timer so it can be cancelled.
    assert "TERMINAL_UI.sourceCloseTimer=setTimeout(" in _event_body("terminal_closed")


def _run_harness(terminal_js: Path) -> tuple[int, dict]:
    result = subprocess.run(
        [NODE, str(HARNESS_JS), str(terminal_js)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    payload = {}
    for line in result.stdout.strip().splitlines():
        if line.startswith("{"):
            payload = json.loads(line)
    return result.returncode, payload


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_restart_inside_close_delay_keeps_replacement_terminal_open():
    """Event -> restart -> retained callback: the new stream must survive."""
    rc, result = _run_harness(REPO_ROOT / "static" / "terminal.js")
    restart = result.get("restart", {})
    assert rc == 0, f"harness crashed: {result}"
    assert restart["scheduledBeforeRestart"] == 1
    assert restart["timerClearedOnRestart"] is True
    assert restart["replacedStream"] is True
    assert restart["openAfterDelay"] is True
    assert restart["replacementStreamOpen"] is True
    assert restart["closedBannerWritten"] is True


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_close_without_restart_still_closes_after_the_delay():
    """The legitimate path (shell exited, no restart) must still close the pane."""
    rc, result = _run_harness(REPO_ROOT / "static" / "terminal.js")
    legit = result.get("legitClose", {})
    assert rc == 0, f"harness crashed: {result}"
    assert legit["openBeforeDelay"] is True
    assert legit["openAfterDelay"] is False
    assert legit["sourceAfterDelay"] is True
    assert legit["closedBannerWritten"] is True


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_retained_callback_guard_spares_a_replacement_stream():
    """Behavioural proof of the callback guard itself.

    Here the replacement stream is installed through ``_startComposerTerminal``
    directly (a path that does not cancel the queued close), so the timer still
    fires. Only the ownership re-check inside the retained callback can keep the
    new stream alive; without it this scenario reproduces #9486 exactly.
    """
    rc, result = _run_harness(REPO_ROOT / "static" / "terminal.js")
    guard = result.get("guard", {})
    assert rc == 0, f"harness crashed: {result}"
    assert guard, "harness did not report the guard scenario"
    assert guard["scheduledBeforeDelay"] == 1
    assert guard["replacedStream"] is True
    assert guard["openAfterDelay"] is True
    assert guard["replacementStreamOpen"] is True
