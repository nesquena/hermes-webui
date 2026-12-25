"""REGRESSION: the live-anchor rebuild guard must hold #msgInner minHeight
at the pre-rebuild height through the sync stack, so a transient content
shrink cannot clamp a pinned reader's scrollTop (the visible jump). The
guard releases by restoring the previous minHeight — the browser never
sees the shrunk height because the release lands before paint.

Fails if the guard stops arming minHeight (the original bug: guard
release dropped minHeight, scrollHeight fell below scrollTop+clientHeight,
and the browser clamped the stranded scrollTop with no JS write)."""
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


def _run_guard_release(*, pre_height: int, post_height: int, client_height: int,
                       reader_top: int) -> dict:
    """Drive the REAL two-frame release: arm the guard, let layout settle
    (first rAF), shrink the content (the browser sees post_height), then
    the second rAF releases the pin and restores the snapshot. Asserts the
    reader ends at the captured scrollTop, not clamped to the new tail."""
    guard_fn = _extract_fn(UI_JS, "_prepareLiveAnchorScrollRebuildGuard")
    restore_fn = _extract_fn(UI_JS, "_restoreLiveAnchorScrollSnapshotAfterRebuild")
    script = f"""
const S = {{ activeStreamId: 's1', busy: true }};
let _messageUserUnpinned = false;
let _scrollPinned = true;
let _nearBottomCount = 0;
const document = {{ getElementById: (id) => id === 'liveAssistantTurn' ? {{}} : null }};
const msgInner = {{ style: {{ minHeight: '' }}, dataset: {{}} }};
const messagesEl = {{
  scrollHeight: {pre_height},
  scrollTop: {reader_top},
  clientHeight: {client_height},
}};
const $ = (id) => id === 'messages' ? messagesEl : id === 'msgInner' ? msgInner : null;
let _rafQueue = [];
const requestAnimationFrame = (cb) => _rafQueue.push(cb);
function _restoreMessageScrollSnapshotSameFrame(snapshot) {{
  // Pinned restore: put scrollTop back to the captured position.
  messagesEl.scrollTop = snapshot.top;
}}

{guard_fn}
{restore_fn}

const scrollSnapshot = {{
  scrollHeight: {pre_height}, top: {reader_top}, bottom: {pre_height} - {reader_top} - {client_height},
  pinned: true, userUnpinned: false,
}};
const guard = _prepareLiveAnchorScrollRebuildGuard(scrollSnapshot);
const armedMinHeight = msgInner.style.minHeight;

// Production two-frame release: first frame lets layout settle, then the
// content shrinks (browser sees post_height); second frame releases the
// pin and restores the snapshot.
_restoreLiveAnchorScrollSnapshotAfterRebuild(scrollSnapshot, guard);
const _firstFrame = _rafQueue.shift();
if (_firstFrame) _firstFrame();
messagesEl.scrollHeight = {post_height};  // shrink visible after layout
// Browser clamps a stranded scrollTop with no JS write — the jump.
const _newMaxTop = Math.max(0, messagesEl.scrollHeight - messagesEl.clientHeight);
messagesEl.scrollTop = Math.min(messagesEl.scrollTop, _newMaxTop);
const _secondFrame = _rafQueue.shift();
if (_secondFrame) _secondFrame();
const newMaxTop = Math.max(0, messagesEl.scrollHeight - messagesEl.clientHeight);

console.log(JSON.stringify({{
  armedMinHeight,
  minHeightAfterRelease: msgInner.style.minHeight,
  scrollTopAfterRelease: messagesEl.scrollTop,
  newMaxTop,
  scrollTopPreserved: messagesEl.scrollTop === {reader_top},
}}));
"""
    r = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


@_node_tests
def test_guard_holds_minheight_and_releases_cleanly():
    """Pinned reader (725, tail 728). The guard must arm minHeight at the
    pre-rebuild height (1000) and hold it through the sync stack, then
    release by restoring the previous minHeight — scrollTop is preserved,
    never clamped. Fails if the guard stops arming (the original bug)."""
    out = _run_guard_release(pre_height=1000, post_height=900, client_height=272,
                             reader_top=725)
    print("GUARD OUT:", out)
    assert out["armedMinHeight"] == "1000px", f"guard did not arm minHeight: {out}"
    assert out["minHeightAfterRelease"] == "", f"release must restore previous minHeight: {out}"
    assert out["scrollTopAfterRelease"] == 725, f"snapshot restore must put scrollTop back to 725, not clamp to {out['newMaxTop']}: {out}"
    assert out["scrollTopPreserved"] is True, f"scrollTop must be preserved through the two-frame release: {out}"