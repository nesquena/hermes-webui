"""Regression: a stale-anchor realign must never slam a mid-transcript reader
to the top of the transcript (the "jumps all the way to the top" scroll fight).

The live activity-scene rebuild can remount the anchor row — or the
key/sessionIdx tier can resolve to a different message — between capture and
restore. The resulting realign delta is then bogus: writing it clamps scrollTop
to 0 and yanks a reader who scrolled up into history to the top of the output.
Both desktop write sites must refuse a slam-to-top for an unpinned,
mid-transcript reader:

  1. ``_restoreMessageViewportAnchor`` — the relative realign write
     ``scrollTop += (currentOffset - capturedOffset)``.
  2. ``_restoreMessageScrollSnapshotSameFrame`` — the desktop fallback that
     realigns from the live scrollTop via ``_desktopAnchorRealignDelta``.

A legitimate above-viewport compensation moves the reader DOWN with growing
content; only a slam to ~0 from mid-transcript is always a stale-anchor
artifact, so the guards are deliberately narrow.
"""

from pathlib import Path

REPO = Path(__file__).parent.parent
UI_JS = (REPO / "static" / "ui.js").read_text(encoding="utf-8")


def _extract_function(src: str, name: str) -> str:
    marker = f"function {name}("
    idx = src.find(marker)
    assert idx != -1, f"{name} not found"
    depth = 0
    for i, ch in enumerate(src[idx:], idx):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[idx:i + 1]
    raise AssertionError(f"Could not extract {name}")


def test_anchor_restore_refuses_top_slam():
    fn = _extract_function(UI_JS, "_restoreMessageViewportAnchor")
    guard_idx = fn.find("container.scrollTop>2&&container.scrollTop+_realignDelta<=2")
    assert guard_idx != -1, (
        "_restoreMessageViewportAnchor must refuse a realign that would slam a "
        "mid-transcript reader (scrollTop > 2) to the top of the transcript "
        "(proposed scrollTop <= 2) — the stale-anchor desktop top-slam."
    )
    write_idx = fn.find(
        "container.scrollTop+=(rect.top-containerRect.top)-targetTop")
    assert write_idx != -1, "relative realign write not found"
    assert guard_idx < write_idx, (
        "the top-slam guard must precede the relative realign write it protects"
    )


def test_snapshot_fallback_refuses_anchor_top_slam():
    fn = _extract_function(UI_JS, "_restoreMessageScrollSnapshotSameFrame")
    assert "_fbFromAnchorRealign" in fn, (
        "the desktop fallback must flag when its target came from the anchor "
        "realign (the only source a stale delta can slam the reader with)"
    )
    guard_idx = fn.find("_topSlamHold")
    write_idx = fn.find("el.scrollTop=_fbTarget")
    assert guard_idx != -1, "top-slam hold not found in the desktop fallback"
    assert write_idx != -1, "fallback write not found"
    assert guard_idx < write_idx, (
        "the top-slam hold must precede the fallback write it protects"
    )
    # The hold is narrow on purpose: anchor-realign-sourced target, unpinned
    # reader, currently mid-transcript, write would land at the top.
    assert "snapshot.pinned!==true" in fn
    assert "snapshot.userUnpinned===true" in fn
    assert "el.scrollTop>2&&_fbTarget<=2" in fn