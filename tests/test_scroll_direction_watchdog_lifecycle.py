"""Lifecycle regression for the diagnostic scroll-direction watchdog."""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

REPO = Path(__file__).resolve().parents[1]
UI_JS = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _run_node(source: str) -> dict:
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed:\n{proc.stderr}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _reader_direction_window():
    """Read the production direction window instead of duplicating its value."""
    match = re.search(r"^const READER_DIRECTION_WINDOW_MS=[\d.]+;", UI_JS, re.M)
    assert match, "production READER_DIRECTION_WINDOW_MS declaration not found"
    return match.group(0)


@_node_tests
def test_watchdog_stop_restart_and_session_reset_clean_up_state():
    names = [
        "_watchScrollDirection",
        "_clearScrollDirectionDiagnostics",
        "_startScrollDirectionWatch",
        "_stopScrollDirectionWatch",
        "_restartScrollDirectionWatch",
        "_resetScrollDirectionTracker",
    ]
    sources = {name: function_body(UI_JS, name) for name in names}
    script = f"""
let nextRaf=0;
const pending=new Map();
function requestAnimationFrame(cb){{const id=++nextRaf;pending.set(id,cb);return id;}}
function cancelAnimationFrame(id){{pending.delete(id);}}
let now=1000;
const performance={{now:()=>now}};
const el={{scrollTop:100}};
const document={{hidden:false,getElementById:(id)=>id==='messages'?el:null}};
const window={{}};
function clearTimeout(){{}}
function _cancelMessageJumpScroll(){{}}
function _clearNewMessageScrollCue(){{}}
{_reader_direction_window()}
let _readerScrollDir=-1,_readerScrollDirMs=1000;
let _watchLastTop=null;
const _scrollDirWatch=[];
const _opposingDirLog=[];
let _scrollDirWatchRAF=0,_scrollDirWatchActive=false;
let _lastScrollTop=null,_lastMessageClientHeight=null,_lastMessageScrollHeight=null;
let _messageScrollInputTailHeight=null,_messageScrollInputTailConsumedGeneration=0,_messageScrollInputTailGeneration=0;
let _messageUserUnpinned=false,_scrollPinned=true,_nearBottomCount=0;
let _touchStartY=null,_messageTouchScrollActive=false,_lastMessageTouchScrollIntentMs=-Infinity;
let _lastMessageWheelIntentMs=-Infinity,_lastMessageScrollIntentMs=-Infinity,_lastMessageKeyScrollIntentMs=-Infinity;
let _deferredOlderMessagesTimer=0,_bottomRecheckTimer=0;
{sources['_clearScrollDirectionDiagnostics']}
{sources['_watchScrollDirection']}
{sources['_startScrollDirectionWatch']}
{sources['_stopScrollDirectionWatch']}
{sources['_restartScrollDirectionWatch']}
{sources['_resetScrollDirectionTracker']}
function runNextFrame(){{
  const entry=pending.entries().next().value;
  if(!entry) return false;
  pending.delete(entry[0]);
  entry[1]();
  return true;
}}
_startScrollDirectionWatch();
const started=_scrollDirWatchActive&&pending.size===1;
runNextFrame();
el.scrollTop=200;
runNextFrame();
const warningObserved=_scrollDirWatch.length===1;
_opposingDirLog.push({{kind:'test'}});
window.__scrollDirLog=_opposingDirLog;
_stopScrollDirectionWatch();
const stopped=!_scrollDirWatchActive&&pending.size===0&&_scrollDirWatchRAF===0&&_watchLastTop===null&&_scrollDirWatch.length===0&&_opposingDirLog.length===0&&window.__scrollDirWatch===null&&window.__scrollDirLog===null;
_startScrollDirectionWatch();
_restartScrollDirectionWatch();
const restarted=_scrollDirWatchActive&&pending.size===1&&_scrollDirWatch.length===0&&_opposingDirLog.length===0;
_scrollDirWatch.push({{kind:'old-session'}});
_opposingDirLog.push({{kind:'old-session'}});
window.__scrollDirWatch=_scrollDirWatch;
window.__scrollDirLog=_opposingDirLog;
_resetScrollDirectionTracker();
const resetCleared=_watchLastTop===null&&_scrollDirWatch.length===0&&_opposingDirLog.length===0&&window.__scrollDirWatch===null&&window.__scrollDirLog===null;
const resetPending=pending.size===1;
_stopScrollDirectionWatch();
const finalStopped=!_scrollDirWatchActive&&pending.size===0&&window.__scrollDirWatch===null&&window.__scrollDirLog===null;
console.log(JSON.stringify({{started,warningObserved,stopped,restarted,resetCleared,resetPending,finalStopped}}));
"""
    result = _run_node(script)
    assert result["started"], result
    assert result["warningObserved"], result
    assert result["stopped"], result
    assert result["restarted"], result
    assert result["resetCleared"], result
    assert result["resetPending"], result
    assert result["finalStopped"], result


def test_watchdog_has_page_exit_and_visibility_cleanup_wiring():
    assert "window.addEventListener('pagehide',_stopScrollDirectionWatch)" in UI_JS
    assert "document.addEventListener('visibilitychange'" in UI_JS
    assert "_stopScrollDirectionWatch();" in UI_JS
    assert "_startScrollDirectionWatch();" in UI_JS


def test_watchdog_harness_inherits_production_direction_window(monkeypatch):
    changed = re.sub(
        r"const READER_DIRECTION_WINDOW_MS=[\d.]+;",
        "const READER_DIRECTION_WINDOW_MS=250;",
        UI_JS,
        count=1,
    )
    assert changed != UI_JS
    monkeypatch.setattr(sys.modules[__name__], "UI_JS", changed)
    assert _reader_direction_window() == "const READER_DIRECTION_WINDOW_MS=250;"
