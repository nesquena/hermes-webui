"""Regression for atomic same-session transcript swaps (#1).

The existing keepStaleUntilLoaded option defers clearing S.messages, but the
final renderMessages() call still wipes #msgInner. These tests lock the missing
behavior: render into a detached container, then replace the host children in
one operation before scroll restoration and post-processing.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node") or str(Path.home() / ".local/bin/node")
NODE_AVAILABLE = Path(NODE).exists()
pytestmark = pytest.mark.skipif(not NODE_AVAILABLE, reason="Node.js is required for the DOM swap harness")


def _render_source() -> str:
    return (ROOT / "static" / "ui.js").read_text(encoding="utf-8")


def _sessions_source() -> str:
    return (ROOT / "static" / "sessions.js").read_text(encoding="utf-8")


def test_commit_helper_replaces_rows_without_an_empty_intermediate():
    source = _render_source()
    start = source.find("function _commitMessageRenderSwap(")
    assert start >= 0, "atomic render-swap helper is missing"
    end = source.find("\nfunction renderMessages(", start)
    assert end > start, "renderMessages boundary not found"
    helper = source[start:end]
    script = f"""
const assert = require('assert');
{helper}
const oldRow = {{name: 'old', isConnected: true}};
const newRow = {{name: 'new', isConnected: true}};
const host = {{
  childNodes: [oldRow],
  replaceChildren(...nodes) {{
    for (const node of this.childNodes) node.isConnected = false;
    this.childNodes = nodes;
    for (const node of nodes) node.isConnected = true;
  }}
}};
const next = {{childNodes: [newRow]}};
const result = _commitMessageRenderSwap(host, next);
assert.strictEqual(result, host);
assert.strictEqual(host.childNodes.length, 1);
assert.strictEqual(host.childNodes[0], newRow);
assert.strictEqual(oldRow.isConnected, false);
assert.strictEqual(newRow.isConnected, true);
console.log('OK');
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "OK" in result.stdout


def test_idle_keep_stale_refresh_requests_atomic_swap():
    source = _sessions_source()
    marker = "updateQueueBadge(sid);\n      syncTopbar();renderMessages("
    start = source.find(marker)
    assert start >= 0, "idle loadSession render call not found"
    end = source.find("\n      startApprovalPolling(sid);", start)
    assert end > start, "idle render call boundary not found"
    block = source[start:end]
    assert "_swapInPlace:_keepStaleUntilLoaded" in block, (
        "only the idle keep-stale refresh should request the atomic swap"
    )


def test_render_commits_detached_rows_before_scroll_and_postprocessing():
    source = _render_source()
    start = source.find("function renderMessages(")
    assert start >= 0
    end = source.find("\nfunction ", start + 1)
    body = source[start:end]
    assert "let inner=_swapInPlace?document.createElement('div'):_msgInnerHost;" in body
    assert "_msgInnerHost.replaceChildren" not in body, "swap should be encapsulated in the tested helper"
    assert "inner=_commitMessageRenderSwap(_msgInnerHost,inner);" in body
    assert body.count("_commitSwapInPlace();") >= 2, "both cache and normal render exits must commit"
    scroll_call = "_scrollAfterMessageRender(preserveScroll, scrollSnapshot);"
    scroll_indexes = [i for i in range(len(body)) if body.startswith(scroll_call, i)]
    assert len(scroll_indexes) == 2, "both cache and normal render exits must restore scroll"
    for scroll_index in scroll_indexes:
        assert body.rfind("_commitSwapInPlace();", 0, scroll_index) >= 0, (
            "the host must be swapped before scroll restoration"
        )
