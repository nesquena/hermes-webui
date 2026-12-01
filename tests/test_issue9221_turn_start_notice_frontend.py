"""PR #9221 round 3: the turn-start warning must not outlive the stall.

The watchdog fires only while the worker has not started its agent call. If a
healthy but slow start crosses the deadline and then begins streaming, the
"Restart the WebUI process to recover" notice used to stay in the composer
status until `done` (the generic warning handler gives non-`fallback` types no
timeout). These tests pin the frontend half of the fix:

* ``_createTurnStartTimeoutNotice`` shows once, clears on the first output
  signal, and drops the warning entirely when output already exists;
* every output-producing SSE handler is wired to that clear;
* the warning handler routes ``turn_start_timeout`` before the generic
  ``setComposerStatus`` fallback.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MESSAGES_JS_PATH = REPO_ROOT / "static" / "messages.js"

NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


_DRIVER_SRC = r"""
const fs = require('fs');
const src = fs.readFileSync(process.env.MESSAGES_JS, 'utf8');

// The notice state machine lives inside _wireSSE (upstream tests eval that
// function alone, so it cannot depend on module-level helpers). Extract the
// inline block between its two stable anchors.
const START = 'let _turnStartNoticeShown = false;';
const END = 'const _turnStreamHasOutput = () => {';
const start = src.indexOf(START);
if (start < 0) throw new Error('notice block start not found');
const end = src.indexOf(END, start);
if (end < 0) throw new Error('notice block end not found');
const block = src.slice(start, end);

global.__statusCalls = [];
global.setComposerStatus = (text) => { global.__statusCalls.push(text); };
eval(block + '\n;globalThis.__notice = _turnStartNotice;');
const notice = globalThis.__notice;
const calls = global.__statusCalls;
const scenario = JSON.parse(process.env.SCENARIO);

if (scenario.flow === 'timeout-then-progress') {
  notice.timeout('blocked before the agent call', false);
  notice.progress();
  notice.progress();
} else if (scenario.flow === 'already-output') {
  notice.timeout('blocked before the agent call', true);
} else if (scenario.flow === 'duplicate-timeout') {
  notice.timeout('first warning', false);
  notice.timeout('second warning', false);
} else if (scenario.flow === 'progress-without-timeout') {
  notice.progress();
} else {
  throw new Error('unknown flow: ' + scenario.flow);
}

process.stdout.write(JSON.stringify({calls, showing: notice.showing}));
"""


def _run_notice_flow(flow):
    env = dict(os.environ)
    env["MESSAGES_JS"] = str(MESSAGES_JS_PATH)
    env["SCENARIO"] = json.dumps({"flow": flow})
    proc = subprocess.run(
        [NODE, "-e", _DRIVER_SRC],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_notice_shows_once_and_clears_on_output():
    result = _run_notice_flow("timeout-then-progress")
    assert result["calls"] == ["blocked before the agent call", ""]
    assert result["showing"] is False


def test_notice_is_dropped_when_output_already_exists():
    result = _run_notice_flow("already-output")
    assert result["calls"] == []
    assert result["showing"] is False


def test_notice_does_not_repeat_on_late_duplicate_frames():
    result = _run_notice_flow("duplicate-timeout")
    assert result["calls"] == ["first warning"]
    assert result["showing"] is True


def test_notice_progress_without_notice_is_a_noop():
    result = _run_notice_flow("progress-without-timeout")
    assert result["calls"] == []
    assert result["showing"] is False


def _source():
    return MESSAGES_JS_PATH.read_text(encoding="utf-8")


def _handler_window(event, width=900):
    src = _source()
    start = src.index(f"source.addEventListener('{event}',")
    return src[start:start + width]


@pytest.mark.parametrize("event", ["token", "interim_assistant", "reasoning", "tool"])
def test_every_output_handler_clears_the_notice(event):
    window = _handler_window(event)
    assert "_turnStartNotice.progress()" in window, (
        f"{event} produces output but does not clear the turn-start notice; "
        "the restart advice would stay until `done`"
    )


def test_warning_handler_routes_turn_start_timeout_before_generic_status():
    window = _handler_window("warning", width=3000)
    branch = "d.type==='turn_start_timeout'"
    assert branch in window
    routed = window.index("_turnStartNotice.timeout(")
    generic = window.index("setComposerStatus(`${d.message||'Warning'}`")
    assert routed < generic, (
        "turn_start_timeout must be handled before the generic warning path, "
        "which never expires non-fallback notices"
    )
    assert "_turnStreamHasOutput()" in window[routed:routed + 120]
