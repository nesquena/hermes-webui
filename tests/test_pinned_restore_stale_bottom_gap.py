"""Regression tests for the hybrid pinned snapshot restore contract.

Live activity-scene rebuilds (`renderLiveAnchorActivityScene`, compact and
transparent paths) capture a snapshot before rebuilding rows and restore it
afterward. The historical single `maxTop - snapshot.bottom` restore was stale
when content grew: it could land short of the tail and race the follow writer,
producing the September 6 up-then-snap bounce.

The current contract has two paths. Cold restores target the monotonic
`effMaxTop` tail floor exactly. Mid-stream restores preserve smooth GREW motion
when a chase is active, while clamped/shrink and large-expansion cases restore
a tail-relative position. The tail floor is `max(live tail, snapshot tail,
remembered floor)`, so collapsed virtualized measurements cannot teleport a
reader to the top. Reader input and explicit unpin intent outrank an older
snapshot. These tests cover both paths; they do not describe every pinned
restore as one unconditional snap to `maxTop`.

Executed node-VM tests (behavioral) + source guards on the pinned restore sites
(`_restorePinnedMessageScrollSnapshot`, `_restoreMessageScrollSnapshot`, and
`_restoreMessageScrollSnapshotSameFrame`).
"""
import json
import pathlib
import subprocess

import pytest

from tests._jsfn import function_body as _extract_fn, node_config

REPO = pathlib.Path(__file__).resolve().parent.parent
UI_JS = (REPO / "static" / "ui.js").read_text(encoding="utf-8")

NODE_BIN, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


_PINNED_RESTORE_HARNESS = """
const assert = require('assert');
const writes = [];
let stTop = {initial_top};
const el = {{
  get scrollTop(){{ return stTop; }},
  set scrollTop(v){{ writes.push(Math.round(v)); stTop = v; }},
  scrollHeight: {live_scroll_height},
  clientHeight: {client_height},
}};
function $(id){{ return id === 'messages' ? el : null; }}
let _programmaticScroll = false;
let _programmaticScrollSetAt = 0;
let _messageUserUnpinned = false;
let _scrollPinned = true;
let _nearBottomCount = 0;
let _lastScrollTop = 0;
let _lastMessageClientHeight = 0;
const performance = {{ now(){{ return 1234; }} }};
function _deferClearProgrammaticScroll(){{ _programmaticScroll = false; }}
{fn_source}
const snapshot = {{
  anchor: null,
  top: {snapshot_top},
  bottom: {snapshot_bottom},
  scrollHeight: {snapshot_scroll_height},
  inputGeneration: 0,
  pinned: true,
  userUnpinned: false,
}};
const restored = _restorePinnedMessageScrollSnapshot(snapshot);
console.log(JSON.stringify({{ restored, writes, finalTop: stTop,
  maxTop: Math.max(0, el.scrollHeight - el.clientHeight) }}));
"""


def _run_pinned_restore(snapshot_bottom, snapshot_scroll_height, live_scroll_height,
                        client_height=1040, snapshot_top=0, initial_top=9000):
    source = _PINNED_RESTORE_HARNESS.format(
        fn_source=_extract_fn(UI_JS, "_restorePinnedMessageScrollSnapshot"),
        snapshot_bottom=snapshot_bottom,
        snapshot_scroll_height=snapshot_scroll_height,
        live_scroll_height=live_scroll_height,
        client_height=client_height,
        snapshot_top=snapshot_top,
        initial_top=initial_top,
    )
    result = subprocess.run([NODE_BIN, "-e", source], capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return json.loads(result.stdout.strip())


def _run_pinned_restore_streaming(snapshot_bottom, snapshot_scroll_height, live_scroll_height,
                                 client_height=1040, snapshot_top=0, initial_top=9000):
    """Streaming-active variant: chase/streaming on, so the GREW branch
    must preserve prevTop and let the chase glide (no snap to effMaxTop)."""
    harness = _PINNED_RESTORE_HARNESS.format(
        fn_source=_extract_fn(UI_JS, "_restorePinnedMessageScrollSnapshot"),
        snapshot_bottom=snapshot_bottom,
        snapshot_scroll_height=snapshot_scroll_height,
        live_scroll_height=live_scroll_height,
        client_height=client_height,
        snapshot_top=snapshot_top,
        initial_top=initial_top,
    )
    harness = harness.replace(
        "const performance = { now(){ return 1234; } };",
        "const S = { busy: true, activeStreamId: 'turn-1' };\n"
        "let _smoothFollowRAF = 1;\n"
        "const performance = { now(){ return 1234; } };",
    )
    result = subprocess.run([NODE_BIN, "-e", harness], capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return json.loads(result.stdout.strip())


@_node_tests
def test_grew_branch_preserves_prevtop_for_chase_glide():
    """Mid-stream GREW (content grew, reader not clamped, preBottom=80
    within the 120px window): with an active chase, restore must preserve the
    live position (prevTop in this harness) and let the chase glide — snapping
    to effMaxTop covers the 60-110px gap in one write, defeating the smooth glide."""
    # Flush reader: prevTop = snapMaxTop(9410) - preBottom(80) = 9330.
    # effMaxTop = max(live 10560-1040=9520, snap 10450-1040=9410) = 9520.
    # Growth (9520-9410=110px) is within the 200px expansion guard → GREW.
    m = _run_pinned_restore_streaming(snapshot_bottom=80, snapshot_scroll_height=10450,
                                      live_scroll_height=10560, client_height=1040,
                                      snapshot_top=9330, initial_top=9330)
    assert m["writes"] == [9330], f"GREW must preserve prevTop 9330, got {m['writes']}"
    assert m["restored"] is True

@_node_tests
def test_large_live_append_preserves_position_instead_of_expansion_snap():
    """A large append below a live reader is still GREW, not render-window
    expansion. Preserve the current position and let the active chase glide."""
    m = _run_pinned_restore_streaming(
        snapshot_bottom=0, snapshot_scroll_height=10000,
        live_scroll_height=10300, client_height=1040,
        snapshot_top=9000, initial_top=9000,
    )
    assert m["writes"] == [9000], (
        f"live append must not snap to the new tail; got {m['writes']}"
    )

@_node_tests
def test_nonlive_expansion_keeps_tail_relative_correction():
    """With no live stream but a chase still active, a large render-window
    expansion must retain the existing tail-relative correction."""
    source = _PINNED_RESTORE_HARNESS.format(
        fn_source=_extract_fn(UI_JS, "_restorePinnedMessageScrollSnapshot"),
        snapshot_bottom=0, snapshot_scroll_height=10000,
        live_scroll_height=10300, client_height=1040,
        snapshot_top=9000, initial_top=9000,
    ).replace(
        "const performance = { now(){ return 1234; } };",
        "const S = { busy:false, activeStreamId:null };\n"
        "let _smoothFollowRAF=1;\n"
        "const performance = { now(){ return 1234; } };",
    )
    result = subprocess.run([NODE_BIN, "-e", source], capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    m = json.loads(result.stdout.strip())
    assert m["writes"] == [9260], m

@_node_tests
def test_pinned_restore_targets_post_rebuild_tail_not_stale_gap():
    """snapshot.bottom=40 captured pre-rebuild is stale. The cold-path restore
    must land at the monotonic tail floor effMaxTop = max(live tail 10290-1040
    =9250, snapshot tail 10450-1040=9410) = 9410 — never the stale
    maxTop-bottom=9210, never short of the tail."""
    m = _run_pinned_restore(snapshot_bottom=40, snapshot_scroll_height=10450,
                            live_scroll_height=10290, client_height=1040)
    assert m["writes"] == [9410], f"expected single write to tail floor 9410, got {m['writes']}"
    assert m["restored"] is True


@_node_tests
def test_pinned_restore_zero_bottom_unchanged():
    """bottom=0 snapshots (nothing grew) keep restoring to the tail exactly."""
    m = _run_pinned_restore(snapshot_bottom=0, snapshot_scroll_height=10290,
                            live_scroll_height=10290, client_height=1040)
    assert m["writes"] == [9250]
    assert m["restored"] is True


@_node_tests
def test_pinned_restore_targets_tail_even_when_stale_gap_exceeds_maxtop():
    """Pathological shrink (stale bottom 5000 > new maxTop 1000): the ORIGINAL
    code computed maxTop-bottom = -4000, clamped by the outer Math.max(0,...)
    into a JUMP TO THE TOP (scrollTop 0). The restore targets effMaxTop — the
    monotonic tail floor, here the snapshot's own tail (10000-1000=9000) — so
    the reader never jumps to the top; the write is idempotent from initial_top."""
    m = _run_pinned_restore(snapshot_bottom=5000, snapshot_scroll_height=10000,
                            live_scroll_height=2000, client_height=1000)
    assert m["writes"] == [9000], f"expected tail floor 9000, got {m['writes']}"
    assert m["restored"] is True


@_node_tests
def test_unpinned_snapshot_still_refused():
    """userUnpinned snapshots must not be restored by the pinned path."""
    source = _PINNED_RESTORE_HARNESS.format(
        fn_source=_extract_fn(UI_JS, "_restorePinnedMessageScrollSnapshot"),
        snapshot_bottom=40, snapshot_scroll_height=10450,
        live_scroll_height=10290, client_height=1040,
        snapshot_top=0, initial_top=9000,
    ).replace("pinned: true,", "pinned: true,").replace("userUnpinned: false,", "userUnpinned: true,")
    result = subprocess.run([NODE_BIN, "-e", source], capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    m = json.loads(result.stdout.strip())
    assert m["restored"] is False
    assert m["writes"] == []


# ── Source guards: pinned delegation and tail-floor safeguards ──

def test_all_pinned_restore_sites_target_post_rebuild_tail():
    """Pinned snapshots must keep delegating to the pinned helper, and the
    helper must retain its effMaxTop cold-path guard. The mid-stream GREW path
    intentionally preserves the live position instead of snapping to the tail."""
    for fn in ("_restorePinnedMessageScrollSnapshot",
               "_restoreMessageScrollSnapshotSameFrame"):
        body = _extract_fn(UI_JS, fn)
        assert "maxTop-Math.max(0,bottom)" not in body, (
            f"{fn} still restores to the stale pre-rebuild bottom gap"
        )
    pinned = _extract_fn(UI_JS, "_restorePinnedMessageScrollSnapshot")
    assert "const target=effMaxTop;" in pinned, (
        "_restorePinnedMessageScrollSnapshot must target the post-rebuild tail floor exactly"
    )
    same_frame = _extract_fn(UI_JS, "_restoreMessageScrollSnapshotSameFrame")
    assert "?maxTop" in same_frame.replace(" ", ""), (
        "_restoreMessageScrollSnapshotSameFrame pinned branch must target the tail"
    )
    delegate = _extract_fn(UI_JS, "_restoreMessageScrollSnapshot")
    assert "_restorePinnedMessageScrollSnapshot(snapshot))return;" in delegate.replace(" ", ""), (
        "_restoreMessageScrollSnapshot must delegate pinned snapshots to the pinned helper"
    )


def test_pinned_restore_comment_documents_bounce_contract():
    pinned = _extract_fn(UI_JS, "_restorePinnedMessageScrollSnapshot")
    assert "POST-rebuild tail (maxTop)" in pinned, "restore must document why it targets maxTop"
    same_frame = _extract_fn(UI_JS, "_restoreMessageScrollSnapshotSameFrame")
    assert "target the tail exactly" in same_frame, "same-frame site must document the same contract"


# ── Mutation bite: the old formula must fail the executed test ──────────────

@_node_tests
def test_bite_old_formula_fails_executed_contract():
    """Bite check: reinject the OLD stale-gap formula into the extracted source
    and confirm the executed harness detects the regression. If this 'bite'
    ever passes, the oracle is not actually sensitive to the bug."""
    fn = _extract_fn(UI_JS, "_restorePinnedMessageScrollSnapshot")
    assert "const target=effMaxTop;" in fn, (
        "production source must have the fix before the bite can be meaningful"
    )
    mutated = fn.replace(
        "const target=effMaxTop;",
        "const bottom=Number(snapshot.bottom);"
        "const target=Number.isFinite(bottom)?effMaxTop-Math.max(0,bottom):effMaxTop;",
    )
    assert mutated != fn, "bite mutation did not change the source"
    harness = _PINNED_RESTORE_HARNESS.format(
        fn_source=mutated,
        snapshot_bottom=40, snapshot_scroll_height=10450,
        live_scroll_height=10290, client_height=1040,
        snapshot_top=0, initial_top=9000,
    )
    result = subprocess.run([NODE_BIN, "-e", harness], capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    m = json.loads(result.stdout.strip())
    assert m["writes"] != [9410], (
        "bite failed: old formula reproduced the regression but the harness did not detect it"
    )
