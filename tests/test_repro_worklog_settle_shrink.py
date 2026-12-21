"""REPRODUCTION (investigation-stage, may be reshaped into the final regression test).

Scenario: a pinned tail-follower mid-stream, chase ACTIVE, when the live-worklog
rebuild SHRINKS the content above the viewport (a tool row settling tall-spinner ->
compact). scrollHeight drops; the valid tail (maxTop) drops with it.

Question under test: does _restorePinnedMessageScrollSnapshot re-anchor the reader's
bottom gap to the NEW maxTop in the chaseActive branch, or does it leave scrollTop
stranded at a value that is now below the (smaller) tail?

Today's code (chaseActive branch, ui.js:21889) writes NO scrollTop at all, on the
assumption the rebuild GREW scrollHeight. For a shrink that assumption is false.
"""
import json
import shutil
import subprocess

import pytest

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")

NODE = shutil.which("node") or str(Path.home() / ".local/bin/node")
_node_available = Path(NODE).exists()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _extract_fn(src: str, name: str) -> str:
    marker = f"function {name}"
    start = src.find(marker)
    assert start >= 0, f"{name} not found"
    brace = src.find("{", start)
    assert brace >= 0, f"{name} body not found"
    depth = 0
    for i in range(brace, len(src)):
        ch = src[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start : i + 1]
    raise AssertionError(f"{name} body did not close")


def _run_restore(*, before_scroll_height: int, after_scroll_height: int,
                 client_height: int, chase_active: bool) -> dict:
    """Run the real _restorePinnedMessageScrollSnapshot body against mocks.

    The reader was pinned at the very bottom before the rebuild:
      scrollTop = before_scroll_height - client_height, snapshot.bottom = 0.
    The rebuild then changes scrollHeight to after_scroll_height.
    """
    fn_src = _extract_fn(UI_JS, "_restorePinnedMessageScrollSnapshot")
    before_top = before_scroll_height - client_height
    script = f"""
let _smoothFollowRAF = {('1' if chase_active else '0')};
let _lastScrollTop = 0;
let _lastMessageClientHeight = 0;
let _messageUserUnpinned = false;
let _scrollPinned = true;
let _nearBottomCount = 0;
const S = {{ activeStreamId: 's1', busy: true }};
const document = {{ getElementById: () => ({{}}) }};
const _messagesEl = {{
  scrollHeight: {after_scroll_height},   // AFTER the shrink
  _scrollTop: {before_top},              // reader was pinned at the old bottom
  clientHeight: {client_height},
}};
// Browser-faithful scroller: the scrollTop setter clamps to [0, scrollHeight -
// clientHeight], exactly like a real element. A plain object does not clamp,
// which is what left the pinned reader stranded at the old 728 in the first
// repro run — the production write (min(prevTop, effMaxTop) = 728) is clamped
// to the new tail (628) by the DOM itself.
Object.defineProperty(_messagesEl, 'scrollTop', {{
  get() {{ return this._scrollTop; }},
  set(v) {{
    const maxTop = Math.max(0, this.scrollHeight - this.clientHeight);
    this._scrollTop = Math.max(0, Math.min(v, maxTop));
  }},
}});
const messagesEl = _messagesEl;
const $ = (id) => id === 'messages' ? messagesEl : null;
function _smoothFollowBottom(el) {{ /* no-op in repro */ }}
{fn_src}
const snapshot = {{
  scrollHeight: {before_scroll_height},
  top: {before_top},
  bottom: 0,                 // pinned flush to the old tail
  pinned: true,
  userUnpinned: false,
}};
const ret = _restorePinnedMessageScrollSnapshot(snapshot);
const newMaxTop = Math.max(0, {after_scroll_height} - {client_height});
console.log(JSON.stringify({{
  ret,
  scrollTopAfter: messagesEl.scrollTop,
  newMaxTop,
  strandedBelowTail: messagesEl.scrollTop > newMaxTop,
}}));
"""
    r = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


@_node_tests
def test_repro_pinned_chase_active_on_shrink():
    """Characterize today's behavior: pinned follower, chase active, content above
    SHRINKS 1000 -> 900 (a worklog row settling). The valid tail drops 728 -> 628,
    but scrollTop is left at 728 — stranded 100px below the new tail."""
    out = _run_restore(before_scroll_height=1000, after_scroll_height=900,
                       client_height=272, chase_active=True)
    print("REPRO OUT:", out)
    # The reader was pinned flush to the old bottom (bottom=0). After a shrink the
    # bottom gap must be preserved against the NEW maxTop, i.e. scrollTop should
    # land back at newMaxTop (628), not stay stranded at the old 728.
    assert not out["strandedBelowTail"], (
        f"pinned reader left stranded below the shrunken tail: {out}"
    )
    assert out["scrollTopAfter"] == out["newMaxTop"], (
        f"bottom gap not re-anchored to new maxTop: {out}"
    )