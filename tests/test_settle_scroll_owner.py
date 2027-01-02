"""Real-JS regression for deferred settle writes after ownership changes."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

ROOT = Path(__file__).resolve().parents[1]
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


@_node_tests
def test_settle_observer_rechecks_owner_before_deferred_writes():
    settle = function_body(UI_JS, "_settleMessageScrollToBottom")
    validator = function_body(UI_JS, "_scrollContentOwnerIsCurrent")
    template = r"""
const S = {session:{session_id:'sess'}};
let _loadSessionGeneration = 1;
let _messagesGeneration = 1;
let _messageScrollInputGeneration = 0;
let _messageJumpScrollGeneration = 0;
const el = {scrollHeight:1000,clientHeight:100,scrollTop:900};
const inner = {};
let currentMessagesElement = el;
const document = {getElementById(id){return id==='messages'?currentMessagesElement:id==='msgInner'?inner:null;}};
const window = {_autoScrollFollow:true};
let _bottomSettleToken = 0;
let _settleRAF = 0;
let _settleRO = null;
let _settleTimer = 0;
let _settleFinalTimer = 0;
let _programmaticScroll = false;
let _scrollPinned = true;
let _messageUserUnpinned = false;
let rafQueue = [];
let timerQueue = [];
let observers = [];
let writes = 0;
function requestAnimationFrame(cb){rafQueue.push(cb);return rafQueue.length;}
function cancelAnimationFrame(){}
function setTimeout(cb, ms){timerQueue.push({cb,ms});return timerQueue.length;}
function clearTimeout(){}
class ResizeObserver {
  constructor(cb){this.cb=cb;this.disconnected=false;observers.push(this);}
  observe(){}
  disconnect(){this.disconnected=true;}
}
function _setMessageScrollToBottom(){writes++;}
function _settleFinalScroll(){}
function _recentNonMessageScrollIntent(){return false;}
function _recentMessageScrollIntent(){return false;}
function _recentMessageTouchScrollIntent(){return false;}
function _recentMessageWheelIntent(){return false;}
function _recentMessageKeyScrollIntent(){return false;}
__VALIDATOR__
__SETTLE__
__SETUP__
_settleMessageScrollToBottom(false, false);
const initialWrites = writes;
const observer = observers[0];
if (!observer) throw new Error('settle observer not registered');
observer.cb();
const callback = rafQueue.shift();
__MUTATION__
if (callback) callback();
console.log(JSON.stringify({
  scenario:'__SCENARIO__',
  deferredWrites:writes-initialWrites,
  callbackRan:!!callback,
  observerDisconnected:observer.disconnected,
  programmaticScroll:_programmaticScroll
}));
"""
    mutations = {
        "session": "S.session.session_id='other';",
        "load": "_loadSessionGeneration=2;",
        "messages": "_messagesGeneration=2;",
        "container": "currentMessagesElement={scrollHeight:1000,clientHeight:100,scrollTop:900};",
        "input": "_messageScrollInputGeneration=1;",
        "jump": "_messageJumpScrollGeneration=1;",
    }
    setups = {
        "empty-session": "S.session.session_id='';",
        "null-load": "_loadSessionGeneration=null;",
    }
    results = {}
    for scenario in ["control", *mutations, *setups]:
        script = (template.replace("__VALIDATOR__", validator)
                  .replace("__SETTLE__", settle)
                  .replace("__MUTATION__", mutations.get(scenario, ""))
                  .replace("__SETUP__", setups.get(scenario, ""))
                  .replace("__SCENARIO__", scenario))
        proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        results[scenario] = json.loads(proc.stdout.strip().splitlines()[-1])
    assert results["control"]["deferredWrites"] == 1, results["control"]
    for scenario in [*mutations, *setups]:
        assert results[scenario]["deferredWrites"] == 0, (scenario, results[scenario])


@_node_tests
def test_settle_final_forwards_owner_through_jump_to_bottom():
    final = function_body(UI_JS, "_settleFinalScroll")
    jump = function_body(UI_JS, "jumpToBottom")
    script = r"""
const owner = {sessionId:'sess',loadGeneration:1};
const validateOwner = () => true;
let _bottomSettleToken = 1;
let _smoothFollowRAF = 0;
let _messageUserUnpinned = false;
let _scrollPinned = true;
const el = {scrollHeight:1000,clientHeight:100,scrollTop:900};
const document = {getElementById(id){return id==='messages'?el:null;}};
function _recentNonMessageScrollIntent(){return false;}
function _recentMessageTouchScrollIntent(){return false;}
let captured = null;
function _moveMessages(target, opts){captured={target,opts};}
__JUMP__
__FINAL__
_settleFinalScroll(1, owner, validateOwner);
console.log(JSON.stringify({
  ownerForwarded:!!captured && captured.opts.owner===owner,
  validatorForwarded:!!captured && captured.opts.ownerIsCurrent===validateOwner,
  target:captured ? captured.target : null
}));
"""
    script = script.replace("__JUMP__", jump).replace("__FINAL__", final)
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["ownerForwarded"] is True, result
    assert result["validatorForwarded"] is True, result
    assert result["target"] == 900, result
