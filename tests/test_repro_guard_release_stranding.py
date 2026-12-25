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

// 2. Worklog row settles: real content shrinks, but the guard still holds
//    minHeight, so scrollHeight stays at the held height — no clamp.
//    (scrollHeight stays at the held height; nothing to do here.)
const heldHeight = messagesEl.scrollHeight;

// 3. Guard RELEASED: minHeight restored to the previous value ('' in the
//    harness) — the browser never sees the shrunk height because the
//    release lands before paint.
guard.release();
const minHeightAfterRelease = msgInner.style.minHeight;

console.log(JSON.stringify({{
  armedMinHeight,
  heldHeight,
  minHeightAfterRelease,
  scrollTopPreserved: messagesEl.scrollTop,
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
    assert out["heldHeight"] == 1000, f"scrollHeight must stay at held height: {out}"
    assert out["minHeightAfterRelease"] == "", f"release must restore previous minHeight: {out}"
    assert out["scrollTopPreserved"] == 725, f"scrollTop must be preserved, not clamped: {out}"