"""Regression coverage for the four 2026-11-18 #8668 review findings.

1. `_restoreSettledSession()` painted the recovered transcript while `S.busy`
   was still true, hiding Edit/Regenerate.
2. A machine with Playwright but no Chromium exited 1 (driver error) instead
   of the documented skip (exit 2).
3. The apperror gate never asserted the previous answer survived and let the
   error-frame wait expire silently.
4. Both DOM-outcome tests launched the full browser suite.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MESSAGES_JS = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
DRIVER_PATH = REPO / "tests" / "browser_8643_busy_message_actions.py"
DRIVER_SOURCE = DRIVER_PATH.read_text(encoding="utf-8")
TEST_SOURCE = (REPO / "tests" / "test_issue8643_busy_message_actions.py").read_text(
    encoding="utf-8"
)


def _load_driver():
    spec = importlib.util.spec_from_file_location(
        "browser_8643_busy_message_actions_under_test", DRIVER_PATH
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_recovered_session_render_clears_busy_first():
    start = MESSAGES_JS.index("async function _restoreSettledSession")
    end = MESSAGES_JS.index("\n  function _handleStreamError", start)
    body = MESSAGES_JS[start:end]
    busy_at = body.index("S.busy=false;")
    render_at = body.index("renderMessages({preserveScroll:true})")
    assert busy_at < render_at, (
        "the recovery render must paint from the idle state; S.busy is still "
        "true here and renderMessages derives Edit/Regenerate from it"
    )


@pytest.mark.parametrize(
    ("message", "exit_code"),
    [
        ("BrowserType.launch: Executable doesn't exist at /example/chromium", 2),
        ("BrowserType.launch: Timeout 30000ms exceeded", 1),
        ("BrowserType.launch: Chromium crashed at startup", 1),
    ],
)
def test_chromium_launch_errors_distinguish_missing_executable(monkeypatch, capsys, message, exit_code):
    from contextlib import nullcontext

    driver = _load_driver()

    def fail_launch(**_kwargs):
        raise RuntimeError(message)

    fake_api = types.ModuleType("playwright.sync_api")
    browser = types.SimpleNamespace(launch=fail_launch)
    fake_api.sync_playwright = lambda: nullcontext(types.SimpleNamespace(chromium=browser))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_api)
    monkeypatch.setattr(driver, "_start_webui_server", lambda *_: (None, None, None, ""))

    assert driver.main() == exit_code
    stderr = capsys.readouterr().err
    if exit_code == 2:
        assert "chromium executable is unavailable" in stderr
    else:
        assert message in stderr and "GATE FAILED" in stderr


@pytest.mark.parametrize(
    ("row", "unexpected"), [("errorText", "wait expired"), ("previousAnswerText", "previous answer is gone")],
)
def test_apperror_gate_requires_the_text_in_each_owning_row(row, unexpected):
    driver = _load_driver()
    state = {
        "previousAnswerText": driver.APPERROR_PREVIOUS_ANSWER_PROSE,
        "errorText": driver.APPERROR_FRAME["message"],
        "copyCount": 2,
        "busy": False,
        "regenerate": [driver.APPERROR_ERROR_ASSISTANT_IDX],
        "edit": [driver.APPERROR_PENDING_USER_IDX],
    }
    result = {"renderBusy": [True, False], "afterError": state}
    assert driver._failures_apperror_terminal(result) == []
    # The wrong row is still nonempty and the controls (including Copy) are
    # unchanged. A page-wide text or button-count check would not catch this.
    state[row] = "Unrelated assistant prose"
    problems = driver._failures_apperror_terminal(result)
    assert len(problems) == 1 and unexpected in problems[0], problems


def test_browser_suite_is_launched_once():
    assert TEST_SOURCE.count("result = _run_driver()") == 1, (
        "the browser suite must run once, from the module-scoped fixture; the "
        "per-test calls repeated the whole server + Chromium run"
    )
    assert "@pytest.fixture(scope=\"module\")" in TEST_SOURCE
    assert "def test_busy_turn_paints_no_dead_action_buttons(driver_result)" in TEST_SOURCE
    assert (
        "def test_rejected_regeneration_restores_the_action_buttons(driver_result)"
        in TEST_SOURCE
    )


# ── 2026-12-08 gate review: cancellation must repaint the idled transcript ──
#
# The #8643 predicate derives Edit/Regenerate from S.busy. Every cancellation
# path that idles the pane without a terminal SSE event therefore has to
# repaint from the idled state; setBusy(false) alone only touches the composer.

BOOT_JS = (REPO / "static" / "boot.js").read_text(encoding="utf-8")


def _boot_function_body(start: str, end: str) -> str:
    begin = BOOT_JS.index(start)
    return BOOT_JS[begin:BOOT_JS.index(end, begin)]


def test_cancel_stream_adopts_snapshot_before_idling_repaint():
    branch = _boot_function_body(
        "if(respOk && respBody && respBody.cancelled===false && S.activeStreamId===streamId){",
        "\n  return respOk;",
    )
    idle_at = branch.index("setBusy(false);")
    adopt_at = branch.index("adoptCancelledSessionSnapshotThenRepaint(sid)")
    assert idle_at < adopt_at, (
        "the pane must be idle before the snapshot adopt/repaint; "
        "adoptCancelledSessionSnapshotThenRepaint() refuses to run while S.busy"
    )
    assert adopt_at < branch.index("_clearPendingPromptsForSession"), (
        "the adopt/repaint belongs with the idle transition, before the prompt cleanup"
    )
    # A cancelled:false race can settle the run before the browser sees the
    # final transcript. Adopting the persisted cancel_stream() snapshot first
    # is what keeps that answer; a bare repaint may only remain as the
    # missing-helper fallback and must never run before the adopt.
    fallback_at = branch.index("renderMessages({preserveScroll:true})")
    assert fallback_at > adopt_at, (
        "renderMessages() from the stale S.messages would erase the live answer; "
        "the persist-first path must come before any bare repaint"
    )


def test_cancel_session_stream_repaints_after_idling():
    body = _boot_function_body(
        "async function cancelSessionStream", "async function _savedSessionShouldStaySidebarOnly"
    )
    block = body[body.index("if(S.session&&S.session.session_id===sid){"):]
    idle_at = block.index("setBusy(false);")
    adopt_at = block.index("adoptCancelledSessionSnapshotThenRepaint(sid)")
    assert idle_at < adopt_at, (
        "the sidebar Stop path must adopt the persisted snapshot after idling"
    )


# ── 2026-12-10 gate review: manual /compress must paint its last render idle ──
#
# _applyManualCompressionResult() performs the command's final render. It ran
# while S.busy was still true (the caller cleared busy afterwards without a
# repaint), so the #8643 gate hid Edit/Regenerate on an idle composer.

COMMANDS_JS = (REPO / "static" / "commands.js").read_text(encoding="utf-8")


def _commands_function_body(start: str, end: str) -> str:
    begin = COMMANDS_JS.index(start)
    return COMMANDS_JS[begin:COMMANDS_JS.index(end, begin)]


def _code_only(js: str) -> str:
    """Drop `//` comments so prose that names a call is not counted as one."""
    return "\n".join(line.split("//", 1)[0] for line in js.splitlines())


def test_manual_compression_clears_busy_before_final_render():
    body = _commands_function_body(
        "async function _applyManualCompressionResult",
        "async function resumeManualCompressionForSession",
    )
    busy_at = body.rindex("S.busy=false;")
    render_at = body.rindex("renderMessages();")
    assert busy_at < render_at, (
        "the final compression render must paint from the idle state; "
        "renderMessages() derives Edit/Regenerate from S.busy"
    )
    # Clear ONLY the flag here. setBusy(false) drains a queued message and is
    # not idempotent — the callers own the single release after this render.
    assert "setBusy(false)" not in _code_only(body), (
        "the apply path must not release the pane via setBusy(false); "
        "the caller's single release owns the queue drain"
    )


def test_manual_compression_callers_release_exactly_once():
    resume_body = _code_only(_commands_function_body(
        "async function resumeManualCompressionForSession",
        "async function _runManualCompression",
    ))
    run_body = _code_only(_commands_function_body(
        "async function _runManualCompression", "async function cmdCompress"
    ))
    # resume: the finally-block is the single release (the error card clears
    # the flag directly before its render). run: preflight failure, catch and
    # the success tail each hold one release — every path takes exactly one.
    assert resume_body.count("setBusy(false)") == 1, (
        "the resumed-compression finally-block must be the only release; a "
        "second setBusy(false) would drain a second queued message"
    )
    assert run_body.count("setBusy(false)") == 3, (
        "each manual-compression path releases exactly once (preflight error, "
        "failure catch, success tail); any more per path drains extra messages"
    )
    # The resumed failure path renders its error card before the finally-block;
    # that render must already be idle or the actions stay hidden behind busy.
    assert len(resume_body.split("phase:'error'", 1)) == 2
    error_render_at = resume_body.index("renderMessages();", resume_body.index("phase:'error'"))
    error_busy_at = resume_body.rindex("S.busy=false;", 0, error_render_at)
    assert error_busy_at < error_render_at
