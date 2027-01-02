"""The deferred live-anchor restore must abandon a stale pinned snapshot when
the reader has unpinned before the rAF runs.
"""
import json
import subprocess

import pytest

from pathlib import Path
from tests._jsfn import function_body as extract_fn, node_config

ROOT = Path(__file__).resolve().parents[1]
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
NODE, NODE_AVAILABLE = node_config()


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_deferred_live_anchor_restore_rechecks_reader_state():
    restore_fn = extract_fn(UI_JS, "_restoreLiveAnchorScrollSnapshotAfterRebuild")
    script = f"""
const callbacks = [];
const requestAnimationFrame = (cb) => callbacks.push(cb);
const messagesEl = {{ scrollTop: 500, scrollHeight: 1000, clientHeight: 200 }};
const document = {{ getElementById: (id) => id === 'messages' ? messagesEl : null }};
let _messageUserUnpinned = true;
let _scrollPinned = false;
let _messageScrollInputGeneration = 0;
let restoreCalls = 0;
function _restoreMessageScrollSnapshotSameFrame(snapshot) {{ restoreCalls += 1; }}
function _abandonMessageScrollSnapshot() {{}}
{restore_fn}
const snapshot = {{ pinned: true, top: 900, bottom: 100, scrollHeight: 1000, inputGeneration: 0 }};
_restoreLiveAnchorScrollSnapshotAfterRebuild(snapshot, {{ release: () => {{}} }});
if (callbacks.length) callbacks.shift()();
console.log(JSON.stringify({{ restoreCalls, scrollTop: messagesEl.scrollTop }}));
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout.strip().splitlines()[-1])
    assert output["restoreCalls"] == 0, (
        "the deferred restore must not reuse a pinned snapshot after the reader unpinned; "
        f"got {output}"
    )
    assert output["scrollTop"] == 500, output
