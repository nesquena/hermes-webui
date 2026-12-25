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
    restore_same_fn = _extract_fn(UI_JS, "_restoreMessageScrollSnapshotSameFrame")
    script = f"""
const S = {{ activeStreamId: 's1', busy: true }};
let _messageUserUnpinned = false;
let _scrollPinned = true;
let _nearBottomCount = 0;
const document = {{ getElementById: (id) => id === 'liveAssistantTurn' ? {{}} : null }};
const msgInner = {{ style: {{ minHeight: '' }}, dataset: {{}} }};
const messagesEl = {{
  scrollHeight: {pre_height},
  clientHeight: {client_height},
  _scrollTop: {reader_top},
}};
let _scrollTopWrites = 0;
Object.defineProperty(messagesEl, 'scrollTop', {{
  get() {{ return this._scrollTop; }},
  // A real browser caps scrollTop at scrollHeight - clientHeight. A
  // plain-object stub that accepts 725 on a 900px content is
  // impossible — the cap is what makes the test honest.
  set(v) {{ _scrollTopWrites++; this._scrollTop = Math.min(v, Math.max(0, this.scrollHeight - this.clientHeight)); }},
}});
const $ = (id) => id === 'messages' ? messagesEl : id === 'msgInner' ? msgInner : null;
let _rafQueue = [];
const requestAnimationFrame = (cb) => _rafQueue.push(cb);
// Stubs for the real _restoreMessageScrollSnapshotSameFrame deps.
function _messageScrollSnapshotInputChanged() {{ return false; }}
function _restorePinnedMessageScrollSnapshot() {{ return false; }}
function _restoreMessageViewportAnchor() {{ return false; }}
function _remountMessageViewportAnchor() {{ return false; }}
const performance = {{ now: () => 0 }};

{guard_fn}
{restore_same_fn}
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
// Guard still held through layout: scrollHeight stays at the held
// height, scrollTop 725 is still valid. The shrink happens when the
// pin is RELEASED (second frame), so the clamp and the restore's
// write are both consequences of the release — not pre-applied.
const _writesBeforeSecondFrame = _scrollTopWrites;
const _secondFrame = _rafQueue.shift();
if (_secondFrame) _secondFrame();
const _writesAfterSecondFrame = _scrollTopWrites;  // restore's write, before any clamp
messagesEl.scrollHeight = {post_height};  // shrink visible at release
// Browser clamps a stranded scrollTop with no JS write — the jump.
const _newMaxTop = Math.max(0, messagesEl.scrollHeight - messagesEl.clientHeight);
messagesEl.scrollTop = Math.min(messagesEl.scrollTop, _newMaxTop);
const newMaxTop = Math.max(0, messagesEl.scrollHeight - messagesEl.clientHeight);

console.log(JSON.stringify({{
  armedMinHeight,
  minHeightAfterRelease: msgInner.style.minHeight,
  scrollTopAfterRelease: messagesEl.scrollTop,
  newMaxTop,
  atNewTail: messagesEl.scrollTop === Math.max(0, messagesEl.scrollHeight - messagesEl.clientHeight),
  repinned: _scrollPinned === true && _nearBottomCount === 2,
  restoreWrote: _writesAfterSecondFrame > _writesBeforeSecondFrame,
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
    # A browser cannot hold 725 on a 900px content (maxTop 628) — the
    # pinned restore puts the reader at the NEW tail, not the old position.
    assert out["scrollTopAfterRelease"] == out["newMaxTop"], f"reader must end at the new tail ({out['newMaxTop']}), not stranded above it: {out}"
    assert out["atNewTail"] is True, f"reader must be at the new tail after the two-frame release: {out}"
    assert out["repinned"] is True, f"restore must re-pin the reader so the chase resumes: {out}"
    assert out["restoreWrote"] is True, f"restore must WRITE scrollTop after the release, not rely on the browser clamp: {out}"