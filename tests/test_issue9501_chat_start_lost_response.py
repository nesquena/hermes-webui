"""Regression coverage for #9501: a lost chat-start response must not replay one Send.

The harness runs the production ``send()`` from ``static/messages.js`` together
with the production ``api()`` retry helper from ``static/workspace.js``.  The
mocked transport models the uncertain outcome described in the issue: the first
POST is accepted by the server, then the connection is lost before the response
arrives and fetch rejects with ``TypeError``.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests import test_issue9237_forced_skill_retry as send_harness


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")


def _workspace_api_src() -> str:
    src = (ROOT / "static" / "workspace.js").read_text(encoding="utf-8")
    start = src.index("async function api(path,opts={}){")
    end = src.index("\nfunction recordClientSSEError", start)
    return src[start:end]


def _production_api_harness() -> str:
    harness = send_harness.HARNESS
    harness = harness.replace(
        "const document = {querySelector(){ return null; }};",
        "const document = {baseURI:'http://localhost/', querySelector(){ return null; }};",
    )
    start = harness.index("let plan = [];")
    end = harness.index("\n__DEFAULT_TITLE__", start)
    production_transport = r"""
let plan = [];
const fetchCalls = [];
const admissions = [];
const MODE = __MODE__;
function jsonResponse(status, payload){
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: '',
    headers: {get(name){ return String(name).toLowerCase() === 'content-type' ? 'application/json' : null; }},
    text: async() => JSON.stringify(payload),
    json: async() => payload,
  };
}
async function fetch(url, opts){
  if(!String(url).includes('/api/chat/start')) throw new Error('unexpected fetch ' + url);
  const body = JSON.parse(opts.body);
  fetchCalls.push({session_id: body.session_id, message: body.message});
  if(fetchCalls.length === 1){
    admissions.push({session_id: body.session_id, message: body.message});
    if(MODE === 'success') return jsonResponse(200, {stream_id: 'stream-' + fetchCalls.length});
    // The server admitted POST 1, but the connection reset before its response
    // reached the browser. Fetch surfaces that uncertainty as a TypeError.
    throw new TypeError('network connection lost');
  }
  if(MODE === 'active'){
    return jsonResponse(409, {error: 'session already has an active stream'});
  }
  admissions.push({session_id: body.session_id, message: body.message});
  return jsonResponse(200, {stream_id: 'stream-' + fetchCalls.length});
}

""" + _workspace_api_src()
    return harness[:start] + production_transport + harness[end:]


def _run_browser_send(mode, *steps):
    harness = _production_api_harness().replace("__MODE__", json.dumps(mode))
    script = (
        harness.replace("__STEPS__", json.dumps(list(steps)))
        .replace("__EDITOR__", json.dumps(send_harness.EDITOR))
        .replace("__DEFAULT_TITLE__", send_harness.DEFAULT_TITLE_SRC)
        .replace("__CURRENT_PANE__", send_harness.CURRENT_PANE_SRC)
        .replace("__DRAFT_HELPERS__", send_harness.DRAFT_HELPERS_SRC)
        .replace("__RECOVER_AND_RESTORE__", send_harness.RECOVER_AND_RESTORE_SRC)
        .replace("__SEND__", send_harness.SEND_SRC)
    )
    # Include the transport observations in the harness result.
    script = script.replace(
        "console.log(JSON.stringify({calls, starts, drafts: DRAFTS, composer: input.value, snaps: SNAPS,\n                              session: S.session && S.session.session_id}));",
        "console.log(JSON.stringify({calls, starts, drafts: DRAFTS, composer: input.value, snaps: SNAPS,\n                              session: S.session && S.session.session_id, fetchCalls, admissions}));",
    )
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _queue_texts(result):
    return [call["args"][1] for call in result["calls"] if call["name"] == "queueSessionMessage"]


def test_lost_response_while_original_run_is_active_does_not_queue_a_duplicate():
    result = _run_browser_send("active", {"type": "hello"}, {"send": True})

    assert len(result["admissions"]) == 1
    assert len(result["fetchCalls"]) == 1
    assert _queue_texts(result) == []
    assert result["composer"] == "hello"


def test_lost_response_after_original_run_finished_does_not_admit_a_second_turn():
    result = _run_browser_send("finished", {"type": "hello"}, {"send": True})

    assert len(result["admissions"]) == 1
    assert len(result["fetchCalls"]) == 1
    assert _queue_texts(result) == []
    assert result["composer"] == "hello"


def test_two_deliberate_sends_remain_distinct_user_intents():
    result = _run_browser_send(
        "success",
        {"type": "first"}, {"send": True},
        {"type": "second"}, {"send": True},
    )

    assert [call["message"] for call in result["admissions"]] == ["first", "second"]
    assert len(result["fetchCalls"]) == 2
