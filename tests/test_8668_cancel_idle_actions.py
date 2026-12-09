"""#8668 gate regression — a cancelled turn must repaint an idle transcript.

`renderMessages()` derives Edit/Regenerate from `S.busy` (#8643). Cancellation
paths that idle the pane without a terminal SSE event — `/api/chat/cancel`
answering `cancelled:false`, and the sidebar Stop path — used to clear the flag
and never repaint, so the last user row lost its working Edit until an
unrelated re-render.

`tests/browser_8668_cancel_idle_actions.py` drives the real page for both
paths: it paints the running-turn state with the production renderer, drives
the production cancellation entry with only the HTTP boundary controlled, and
asserts the settled idle transcript still carries Edit (which opens the prompt)
and drains the queue exactly once.

The driver passes on frozen master (master never hides Edit) and fails on the
busy-state gate when a cancellation path forgets the repaint — the gate's
requested differential.

If playwright or a browser is unavailable the driver exits 2 and this module
reports a skip rather than a pass — the gate must never go green having
checked nothing.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DRIVER = Path(__file__).resolve().parent / "browser_8668_cancel_idle_actions.py"


def test_cancelled_turn_repaints_idle_action_controls():
    env = os.environ.copy()
    env.setdefault("HERMES_DISABLE_LAZY_INSTALLS", "1")
    env.setdefault("TMPDIR", "/tmp")
    result = subprocess.run(
        [sys.executable, str(DRIVER)],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    if result.returncode == 2:
        pytest.skip("playwright chromium unavailable: " + result.stderr[-500:])
    assert result.returncode == 0, result.stdout + result.stderr
