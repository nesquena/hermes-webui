"""Regression coverage: pinned tail-follower must not be clamped upward when a
live worklog row settles above the viewport mid-stream.

Root cause (traced live, 2026-12-18): on every tool iteration the live-turn
rebuild transiently SHRINKS the content above a pinned reader's viewport (a
worklog row collapsing tall-spinner -> compact). #msgInner collapses toward the
shrunk content height, #messages scrollHeight drops below scrollTop+clientHeight,
and the browser CLAMPS scrollTop down (no JS write involved) — a visible
scroll-up jump equal to the settled rows' height. The chase then glides back
from the clamped position ("jump back"), repeating per tool call.

_prepareLiveAnchorScrollRebuildGuard already arms a #msgInner minHeight guard
that prevents exactly this clamp — but only for readers classified as AWAY from
the bottom. A pinned follower mid-stream got no guard. The fix arms the same
guard for pinned followers while a stream/live turn is on screen; the rAF
release lands before paint, so the held height is never seen.

Assertions execute the REAL production function body in node against mocked
DOM collaborators (same harness pattern as test_issue3319_pinned_scroll_jump).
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


def _run_guard(*, bottom_scroll_top: int, unpinned: bool, streaming: bool, live_turn: bool) -> dict:
    """Run the real _prepareLiveAnchorScrollRebuildGuard body against mocks.

    #messages: scrollHeight=7050, clientHeight=272. bottom_scroll_top sets the
    reader's scrollTop, so beforeBottomDistance = 7050 - top - 272.
    """
    fn_src = _extract_fn(UI_JS, "_prepareLiveAnchorScrollRebuildGuard")
    live_js = "{'id':'liveAssistantTurn'}" if live_turn else "null"
    s_js = "{'activeStreamId':'s1', busy:true}" if streaming else "{'activeStreamId':null, busy:false}"
    unpinned_js = "true" if unpinned else "false"
    scroll_pinned_js = "false" if unpinned else "true"
    script = f"""
const messagesEl={{ scrollHeight:7050, scrollTop:{bottom_scroll_top}, clientHeight:272 }};
const msgInner={{ style:{{ minHeight:'' }}, dataset:{{}} }};
const liveTurnEl={live_js};
const S={s_js};
let _messageUserUnpinned={unpinned_js};
let _scrollPinned={scroll_pinned_js};
let _nearBottomCount=0;
const $=(id)=> id==='messages'?messagesEl : id==='msgInner'?msgInner : null;
const document={{ getElementById:(id)=> id==='liveAssistantTurn'?liveTurnEl : null }};
{fn_src}
const snapshot={{ scrollHeight:7050, top:{bottom_scroll_top}, bottom:Math.max(0,7050-{bottom_scroll_top}-272), pinned:true, userUnpinned:false }};
const guard=_prepareLiveAnchorScrollRebuildGuard(snapshot);
console.log(JSON.stringify({{
  readerAwayFromBottom: guard.readerAwayFromBottom,
  hasRelease: typeof guard.release==='function',
  minHeight: msgInner.style.minHeight,
  snapshotPinned: snapshot.pinned,
  snapshotUserUnpinned: snapshot.userUnpinned,
  unpinnedFlag: _messageUserUnpinned,
}}));
"""
    r = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


@_node_tests
def test_pinned_follower_midstream_gets_height_guard():
    """A pinned tail-follower (gap ~63px) during a live turn must get the
    #msgInner minHeight guard so the transient worklog-collapse clamp cannot
    displace scrollTop upward. Before the fix this returned release:null and
    armed nothing — the browser clamped the reader up by the settled row
    height on every tool iteration."""
    out = _run_guard(bottom_scroll_top=6715, unpinned=False, streaming=True, live_turn=True)
    assert out["readerAwayFromBottom"] is False, out
    assert out["hasRelease"], f"pinned follower mid-stream must arm a guard with a release: {out}"
    assert out["minHeight"] == "7050px", f"guard must hold #msgInner at the pre-rebuild height: {out}"
    # Pin state must be untouched for a follower.
    assert out["snapshotPinned"] is True, out
    assert out["snapshotUserUnpinned"] is False, out
    assert out["unpinnedFlag"] is False, out


@_node_tests
def test_away_reader_behavior_unchanged():
    """A reader genuinely away from the bottom (unpinned, gap 778px) keeps the
    existing away-path: snapshot reclassified unpinned, minHeight armed,
    release returned."""
    out = _run_guard(bottom_scroll_top=6000, unpinned=True, streaming=True, live_turn=True)
    assert out["readerAwayFromBottom"] is True, out
    assert out["hasRelease"], out
    assert out["minHeight"] == "7050px", out
    assert out["snapshotPinned"] is False, out
    assert out["snapshotUserUnpinned"] is True, out
    assert out["unpinnedFlag"] is True, out


@_node_tests
def test_pinned_reader_without_stream_gets_no_guard():
    """With no active stream and no live turn on screen, a pinned reader keeps
    the old no-guard behavior (cold DOM replaces handle their own restore)."""
    out = _run_guard(bottom_scroll_top=6715, unpinned=False, streaming=False, live_turn=False)
    assert out["readerAwayFromBottom"] is False, out
    assert out["hasRelease"] is False, out
    assert out["minHeight"] == "", f"no guard height expected without a stream: {out}"


@_node_tests
def test_live_turn_on_screen_counts_as_streaming():
    """A live assistant turn on screen means mid-stream even if S.busy flickers
    false between chunks — the guard must still arm (same liveness rule the
    restore path uses)."""
    out = _run_guard(bottom_scroll_top=6715, unpinned=False, streaming=False, live_turn=True)
    assert out["hasRelease"], f"live turn on screen must arm the guard: {out}"
    assert out["minHeight"] == "7050px", out