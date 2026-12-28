"""Done cleanup must be scoped to the completed stream's inline steers."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

ROOT = Path(__file__).resolve().parent.parent
NODE, NODE_AVAILABLE = node_config()


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_done_removes_only_completed_stream_inline_boxes():
    source = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
    if "try{ document.querySelectorAll('.steer-inline-box')" in source:
        start = source.index("try{ document.querySelectorAll('.steer-inline-box')")
    else:
        start = source.index("try{ _removeSteerInlineBoxesForStream(")
    end = source.index("const isActiveSession", start)
    cleanup = source[start:end]
    helper = ""
    if "function _removeSteerInlineBoxesForStream" in source:
        helper = function_body(source, "_removeSteerInlineBoxesForStream")
    script = helper + r"""
const removed = [];
const document = {
  querySelectorAll(selector) {
    return [
      { getAttribute(name) { return name === 'data-steer-inline' ? 'stream-A|steer' : null; }, remove() { removed.push('A'); } },
      { getAttribute(name) { return name === 'data-steer-inline' ? 'stream-B|steer' : null; }, remove() { removed.push('B'); } },
    ];
  },
};
const _doneStreamId = 'stream-A';
""" + cleanup + "\nconsole.log(JSON.stringify(removed));"
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1]) == ["A"]
