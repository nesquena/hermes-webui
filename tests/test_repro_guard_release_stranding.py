"""REPRODUCTION (investigation-stage).

Scenario: pinned tail-follower mid-stream, chase ACTIVE. The live-worklog rebuild
ARM the #msgInner minHeight guard (held pre-rebuild height) through the sync stack,
then the guard's rAF RELEASE drops minHeight -> #msgInner snaps to the shrunk real
height -> scrollHeight falls below scrollTop+clientHeight -> the BROWSER clamps the
stranded scrollTop with no JS write. That clamp is the visible jump.

This repro models the PRODUCTION sequence faithfully:
  1. guard armed at the pre-rebuild height (1000)
  2. worklog row settles above the viewport -> real content shrinks to 900
  3. guard still held -> scrollHeight stays 1000, scrollTop preserved (728)
  4. guard RELEASED -> minHeight dropped, scrollHeight becomes 900, maxTop 628
  5. reader was pinned a few px behind the exact tail, so scrollTop is now stranded
     above the new maxTop and gets clamped -> visible forward jump of the content.

The question: after release, is the reader left stranded above the new tail (the
bug), or re-anchored to the new tail / correct bottom gap (the fix)?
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


def _run_guard_release(*, pre_height: int, post_height: int, client_height: int,
                       reader_top: int) -> dict:
    """Model guard-arm -> shrink -> guard-release against mocks.

    reader_top is where the pinned reader's scrollTop sits BEFORE the shrink
    (the chase keeps them a few px behind the exact old tail).
    """
    guard_fn = _extract_fn(UI_JS, "_prepareLiveAnchorScrollRebuildGuard")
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

{guard_fn}

// 1. Guard armed at the pre-rebuild height.
const scrollSnapshot = {{
  scrollHeight: {pre_height}, top: {reader_top}, bottom: {pre_height} - {reader_top} - {client_height},
  pinned: true, userUnpinned: false,
}};
const guard = _prepareLiveAnchorScrollRebuildGuard(scrollSnapshot);
const armedMinHeight = msgInner.style.minHeight;

// 2. Worklog row settles: real content shrinks, but the guard still holds it.
//    (scrollHeight stays at the held height; nothing to do here.)
const heldHeight = messagesEl.scrollHeight;

// 3. Guard RELEASED: minHeight dropped -> #msgInner snaps to the real (shrunk)
//    height -> scrollHeight becomes post_height.
guard.release();
messagesEl.scrollHeight = {post_height};   // browser now sees the shrunk content

// 4. The browser clamps a stranded scrollTop with no JS write.
const newMaxTop = Math.max(0, messagesEl.scrollHeight - messagesEl.clientHeight);
const strandedBeforeClamp = messagesEl.scrollTop > newMaxTop;
messagesEl.scrollTop = Math.min(messagesEl.scrollTop, newMaxTop);  // emulate the clamp

console.log(JSON.stringify({{
  armedMinHeight,
  heldHeight,
  newMaxTop,
  readerTopBeforeRelease: {reader_top},
  scrollTopAfterClamp: messagesEl.scrollTop,
  strandedBeforeClamp,
  clampDelta: {reader_top} - messagesEl.scrollTop,
}}));
"""
    r = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


@_node_tests
def test_repro_guard_release_strands_reader():
    """Pinned reader a few px behind the old tail (725 vs tail 728). Content above
    shrinks 1000 -> 900. After the guard release the new tail is 628, so scrollTop
    725 is stranded and the browser clamps it to 628 — a 97px forward jump."""
    out = _run_guard_release(pre_height=1000, post_height=900, client_height=272,
                             reader_top=725)
    print("REPRO OUT:", out)
    assert out["armedMinHeight"], "guard did not arm minHeight"
    assert out["strandedBeforeClamp"], (
        f"expected the reader to be stranded above the shrunken tail: {out}"
    )
    # The bug: the clamp moves the reader a large distance with no compensation.
    assert out["clampDelta"] > 50, (
        f"expected a large visible clamp jump, got {out}"
    )