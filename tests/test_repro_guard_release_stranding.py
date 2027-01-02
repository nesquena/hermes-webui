"""REGRESSION: the live-anchor rebuild guard must hold #msgInner minHeight
at the pre-rebuild height through the sync stack, so a transient content
shrink cannot clamp a pinned reader's scrollTop (the visible jump). The
guard releases by restoring the previous minHeight — the browser never
sees the shrunk height because the release lands before paint.

Fails if the guard stops arming minHeight (the original bug: guard
release dropped minHeight, scrollHeight fell below scrollTop+clientHeight,
and the browser clamped the stranded scrollTop with no JS write)."""
import json
import subprocess

import pytest

from pathlib import Path

from tests._jsfn import function_body as _extract_fn, node_config

ROOT = Path(__file__).resolve().parents[1]
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")

NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _run_guard_release(*, pre_height: int, post_height: int, client_height: int,
                       reader_top: int, early_restore: bool = False) -> dict:
    """Drive the REAL first-frame release with the shrink at guard release.

    The write log records whether each write happened after the release and at
    the post-shrink height. The optional early-restore mode models the invalid
    case Greptile identified: an old-height write followed by release-only
    callback work and a browser clamp.
    """
    guard_fn = _extract_fn(UI_JS, "_prepareLiveAnchorScrollRebuildGuard")
    restore_fn = _extract_fn(UI_JS, "_restoreLiveAnchorScrollSnapshotAfterRebuild")
    restore_same_fn = _extract_fn(UI_JS, "_restoreMessageScrollSnapshotSameFrame")
    early_restore_js = ""
    early_restore_call = ""
    if early_restore:
        early_restore_js = """
const _realRestoreSameFrame = _restoreMessageScrollSnapshotSameFrame;
let _earlyRestorePending = true;
_restoreMessageScrollSnapshotSameFrame = (snapshot) => {
  if (!_earlyRestorePending) return;
  _earlyRestorePending = false;
  _realRestoreSameFrame(snapshot);
};
"""
        early_restore_call = "_restoreMessageScrollSnapshotSameFrame(scrollSnapshot);"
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
let _scrollTopWrites = [];
let _releaseSeen = false;
Object.defineProperty(messagesEl, 'scrollTop', {{
  get() {{ return this._scrollTop; }},
  // A real browser caps scrollTop at scrollHeight - clientHeight. A
  // plain-object stub that accepts 725 on a 900px content is
  // impossible — the cap is what makes the test honest.
  set(v) {{
    _scrollTopWrites.push({{atHeight:this.scrollHeight,releaseSeen:_releaseSeen,value:v}});
    this._scrollTop = Math.min(v, Math.max(0, this.scrollHeight - this.clientHeight));
  }},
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
{early_restore_js}

const scrollSnapshot = {{
  scrollHeight: {pre_height}, top: {reader_top}, bottom: {pre_height} - {reader_top} - {client_height},
  pinned: true, userUnpinned: false,
}};
const guard = _prepareLiveAnchorScrollRebuildGuard(scrollSnapshot);
const armedMinHeight = msgInner.style.minHeight;
const _productionRelease = guard.release;
guard.release = () => {{
  if (_productionRelease) _productionRelease();
  // Releasing the min-height lets the rebuilt content reach its real height.
  // Model the resulting layout and browser clamp separately from JS writes.
  messagesEl.scrollHeight = {post_height};
  _releaseSeen = true;
  messagesEl._scrollTop = Math.min(messagesEl._scrollTop, Math.max(0, messagesEl.scrollHeight - messagesEl.clientHeight));
}};

{early_restore_call}
// The real outer callback releases first, then restores at the new height.
_restoreLiveAnchorScrollSnapshotAfterRebuild(scrollSnapshot, guard);
const _firstFrame = _rafQueue.shift();
if (_firstFrame) _firstFrame();
const _newMaxTop = Math.max(0, messagesEl.scrollHeight - messagesEl.clientHeight);
// A browser clamp is not a JS restore write and must not satisfy restoreWrote.
messagesEl._scrollTop = Math.min(messagesEl._scrollTop, _newMaxTop);
const newMaxTop = Math.max(0, messagesEl.scrollHeight - messagesEl.clientHeight);

console.log(JSON.stringify({{
  armedMinHeight,
  minHeightAfterRelease: msgInner.style.minHeight,
  scrollTopAfterRelease: messagesEl.scrollTop,
  newMaxTop,
  atNewTail: messagesEl.scrollTop === Math.max(0, messagesEl.scrollHeight - messagesEl.clientHeight),
  repinned: _scrollPinned === true && _nearBottomCount === 2,
  restoreWrote: _scrollTopWrites.some(w => w.releaseSeen && w.atHeight === {post_height}),
  restoreWrites: _scrollTopWrites,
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
    assert out["atNewTail"] is True, f"reader must be at the new tail after the first-frame release: {out}"
    assert out["repinned"] is True, f"restore must re-pin the reader so the chase resumes: {out}"
    assert out["restoreWrote"] is True, f"restore must WRITE scrollTop after release at the new height, not rely on the browser clamp: {out}"


@_node_tests
def test_early_restore_does_not_satisfy_release_write_check():
    """The old false-positive is red-capable: an early old-height write plus
    a browser clamp may reach the tail, but it is not a post-release restore."""
    out = _run_guard_release(pre_height=1000, post_height=900, client_height=272,
                             reader_top=725, early_restore=True)
    print("EARLY GUARD OUT:", out)
    assert out["atNewTail"] is True, out
    assert out["restoreWrote"] is False, f"early write must not count as the first-frame restore: {out}"