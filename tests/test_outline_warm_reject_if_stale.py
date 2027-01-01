"""Execute the shipped outline IIFE and real full-load freshness guards in Node.

The fixture stubs DOM/network boundaries, not fetch/cache/fallback or warm-load
logic. These are JS behavior checks, not native-browser or live-service proof.
"""

from pathlib import Path
import shutil
import subprocess

import pytest

DRIVER = Path(__file__).parent / "fixtures" / "outline_compact_behavior.cjs"


def _run_node(scenario):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for outline behavior coverage")
    proc = subprocess.run(
        [node, str(DRIVER), scenario], capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.strip() == "PASS " + scenario


@pytest.mark.parametrize("scenario", [
    "success", "empty", "session-switch", "closed", "cache-identity",
    "fallback-missing", "fallback-null", "fallback-root", "fallback-session",
    "fallback-object", "fallback-string", "fallback-entry", "fallback-failure",
])
def test_outline_fetch_cache_and_fallback(scenario):
    _run_node(scenario)


@pytest.mark.parametrize("change", ["append", "replace", "generation", "busy", "stream"])
def test_warm_stale_response_is_a_noop(change):
    _run_node("warm-stale-" + change)


def test_warm_request_failure_preserves_compact_panel_and_releases_lock():
    _run_node("warm-failure")