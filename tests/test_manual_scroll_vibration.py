"""Regression tests for the manual-scroll vibration (Joe, 2026-12-20).

When the reader scrolls away from the bottom by their own action
(`_messageUserUnpinned=true`) but is still within 250px of the tail mid-stream,
`_captureMessageScrollSnapshot` used to classify them as `pinned:true` — because
`readerAwayFromBottom` requires `bottom>250` and `_shouldFollowMessagesOnDomReplace()`
is true during streaming. That made every live-turn rebuild take the
`target=maxTop` branch in `_restoreMessageScrollSnapshotSameFrame` and snap the
reader to the tail, then re-pin them (`_messageUserUnpinned=false`) — the
"code is fighting me and jumping around" vibration: scroll up, the next rebuild
yanks them back to the bottom, repeat.

Fix: classify an explicitly-unpinned reader as `pinned:false` regardless of
distance, so the restore preserves their position (snapshot.top + anchor
realign) and leaves them unpinned. Only their own scrolling moves the view.

Both tests run the real extracted function through node, so they fail on the
pre-fix tree and pass only on the fixed tree.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node") or str(Path.home() / ".local/bin/node")
_node_available = Path(NODE).exists()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")

from tests._jsfn import function_body

REPO = Path(__file__).resolve().parents[1]
UI_JS = (REPO / "static" / "ui.js").read_text(encoding="utf-8")


def _run_node(source: str) -> dict:
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed:\n{proc.stderr}")
    return json.loads(proc.stdout.strip())


@_node_tests
def test_unpinned_near_bottom_reader_is_not_classified_as_pinned():
    """A reader who scrolled away but is still near the bottom mid-stream must be
    pinned:false so rebuilds preserve their position instead of snapping to tail."""
    capture = function_body(UI_JS, "_captureMessageScrollSnapshot")
    source = f"""
    const el = {{ scrollHeight: 1000, scrollTop: 888, clientHeight: 100 }};
    function $(id) {{ return el; }}
    let _messageUserUnpinned = true;
    let _scrollPinned = false;
    let _nearBottomCount = 0;
    let _messageScrollInputGeneration = 0;
    function _shouldFollowMessagesOnDomReplace() {{ return true; }}
    function _recentMessageScrollIntent() {{ return false; }}
    function _captureMessageViewportAnchor() {{ return null; }}
    {capture}
    const snap = _captureMessageScrollSnapshot();
    console.log(JSON.stringify({{
      pinned: snap.pinned,
      userUnpinned: snap.userUnpinned,
      bottom: snap.bottom
    }}));
    """
    metrics = _run_node(source)
    assert metrics["bottom"] == 12, (
        f"reader should be near the bottom (12px away), got bottom={metrics['bottom']}"
    )
    assert metrics["userUnpinned"] is True, "reader scrolled away -> userUnpinned must be true"
    assert metrics["pinned"] is False, (
        "An unpinned reader within 250px of the bottom mid-stream must be pinned:false; "
        "pinned:true made every rebuild snap them to the tail and re-pin them "
        "(manual-scroll vibration)."
    )


@_node_tests
def test_pinned_follower_at_bottom_still_follows_tail():
    """The fix must not break the normal tail-follower: a reader AT the bottom who has
    NOT scrolled away (_messageUserUnpinned=false) stays pinned during streaming."""
    capture = function_body(UI_JS, "_captureMessageScrollSnapshot")
    source = f"""
    const el = {{ scrollHeight: 1000, scrollTop: 900, clientHeight: 100 }};
    function $(id) {{ return el; }}
    let _messageUserUnpinned = false;
    let _scrollPinned = true;
    let _nearBottomCount = 2;
    let _messageScrollInputGeneration = 0;
    function _shouldFollowMessagesOnDomReplace() {{ return true; }}
    function _recentMessageScrollIntent() {{ return false; }}
    function _captureMessageViewportAnchor() {{ return null; }}
    {capture}
    const snap = _captureMessageScrollSnapshot();
    console.log(JSON.stringify({{ pinned: snap.pinned, userUnpinned: snap.userUnpinned }}));
    """
    metrics = _run_node(source)
    assert metrics["pinned"] is True, "a tail-follower at the bottom must stay pinned"
    assert metrics["userUnpinned"] is False, "a follower who has not scrolled away stays pinned"