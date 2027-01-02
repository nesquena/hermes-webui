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
    commands = (ROOT / "static" / "commands.js").read_text(encoding="utf-8")
    # Both DOM producers must provide the ownership metadata used by cleanup.
    assert "_box.dataset.steerStreamId=boxes[k].streamId" in source
    assert "_box.dataset.steerStreamId=streamId" in source
    if "try{ document.querySelectorAll('.steer-inline-box')" in source:
        start = source.index("try{ document.querySelectorAll('.steer-inline-box')")
    else:
        start = source.index("try{ _removeSteerInlineBoxesForStream(")
    end = source.index("const isActiveSession", start)
    cleanup = source[start:end]
    helper = ""
    if "function _removeSteerInlineBoxesForStream" in source:
        helper = function_body(source, "_removeSteerInlineBoxesForStream")
    composite = function_body(commands, "_steerCompositeKey")
    script = helper + composite + r"""
const removed = [];
const box = (key, stream, id, label) => ({
  getAttribute(name) {
    if (name === 'data-steer-inline') return key;
    if (name === 'data-steer-stream-id') return stream;
    if (name === 'data-steer-id') return id;
    return null;
  },
  remove() { removed.push(label); },
});
const document = {
  querySelectorAll(selector) {
    return [
      box('session-A:steer-1', 'stream-A', 'steer-1', 'A'),
      box('session-B:steer-1', 'stream-B', 'steer-1', 'B'),
      box('session-A:steer-2', 'stream-other', 'steer-2', 'OTHER_STREAM'),
      box('session-A:steer-3', 'stream-A', '', 'AMBIGUOUS'),
    ];
  },
};
const _doneStreamId = 'stream-A';
const activeSid = 'session-A';
""" + cleanup + "\nconsole.log(JSON.stringify(removed));"
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1]) == ["A"]
