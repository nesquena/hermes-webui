"""#7435 / #9501: the browser sends one Idempotency-Key per Send and reuses it on retries.

``api()`` (static/workspace.js) retries a POST after a network ``TypeError``. The
server can only recognise that retry as the same Send when every attempt carries
the same ``Idempotency-Key``. These tests run the real browser code in Node:

* the exact ``api('/api/chat/start', …)`` call expression from ``send()``,
* the real ``startRegeneration()`` function,

against a fake ``fetch`` that loses the first response, and check that both
attempts carry one identical key and keep ``Content-Type: application/json``.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MESSAGES_JS = ROOT / "static" / "messages.js"
WORKSPACE_JS = ROOT / "static" / "workspace.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is required")

# Server-side key grammar (api/chat_start_idempotency.py): 1..200 printable ASCII, no spaces.
KEY_RE = re.compile(r"^[\x21-\x7e]{1,200}$")


def _src(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _balanced(src: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    """Index of the bracket closing ``src[open_idx]`` (skips strings/comments)."""
    depth = 0
    in_str = None
    escaped = False
    line_comment = block_comment = False
    i = open_idx
    while i < len(src):
        ch = src[i]
        nxt = src[i + 1] if i + 1 < len(src) else ""
        if line_comment:
            line_comment = ch != "\n"
        elif block_comment:
            if ch == "*" and nxt == "/":
                block_comment = False
                i += 1
        elif in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
        elif ch == "/" and nxt == "/":
            line_comment = True
        elif ch == "/" and nxt == "*":
            block_comment = True
        elif ch in "'\"`":
            in_str = ch
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise AssertionError("unbalanced source")


def _function(src: str, header: str) -> str:
    start = src.index(header)
    params_open = src.index("(", start)
    params_close = _balanced(src, params_open, "(", ")")
    body_open = src.index("{", params_close)
    return src[start : _balanced(src, body_open, "{", "}") + 1]


def _chat_start_calls(src: str) -> list[tuple[int, str]]:
    calls = []
    for m in re.finditer(r"api\('/api/chat/start',", src):
        close = _balanced(src, m.start() + 3, "(", ")")
        calls.append((m.start(), src[m.start() : close + 1]))
    return calls


def _node(script: str, timeout: float = 5.0) -> dict:
    result = subprocess.run(
        ["node", "-e", script], cwd=ROOT, text=True, capture_output=True, timeout=timeout, check=False
    )
    assert result.returncode == 0, result.stderr or result.stdout
    return json.loads(result.stdout.strip().splitlines()[-1])


_PRELUDE = """
global.document={baseURI:'http://example.test/'};
global.location={href:'http://example.test/',pathname:'/',search:''};
global.window={location:global.location};
global.showToast=()=>{};
const calls=[];
// Lose the first response (the fetch rejects with a network TypeError after the
// server has already admitted the turn), then answer the retry.
global.fetch=async(url,opts)=>{
  calls.push({url:String(url),headers:Object.assign({},opts&&opts.headers),body:opts&&opts.body});
  if(calls.length===1) throw new TypeError('Failed to fetch');
  return {ok:true,status:200,headers:{get:()=> 'application/json'},
          json:async()=>({stream_id:'stream-1',session_id:'s1'}),text:async()=>''};
};
"""


def _helpers() -> str:
    src = _src(MESSAGES_JS)
    return "\n".join(
        _function(src, header)
        for header in ("function _newChatStartIdempotencyKey(", "function _chatStartRequestHeaders(")
    )


def _api() -> str:
    return _function(_src(WORKSPACE_JS), "async function api(")


_GUARDED_MINT = (
    r"const {var}=\(typeof _chatStartRequestHeaders==='function'&&typeof _newChatStartIdempotencyKey==='function'\)"
    r"\s*\?_chatStartRequestHeaders\(_newChatStartIdempotencyKey\(\)\):null;"
)
_HEADERS_SPREAD = r"\.\.\.\((\w+)\?\{headers:\1\}:\{\}\)"


def test_both_chat_start_call_sites_send_a_key_minted_once_per_invocation():
    src = _src(MESSAGES_JS)
    calls = _chat_start_calls(src)
    assert len(calls) == 2, "expected the send() and startRegeneration() chat/start calls"
    for header in ("async function send(", "async function startRegeneration("):
        fn = _function(src, header)
        fn_start = src.index(header)
        inside = [c for pos, c in calls if fn_start <= pos < fn_start + len(fn)]
        assert len(inside) == 1, header
        call = inside[0]
        m = re.search(_HEADERS_SPREAD, call)
        assert m, f"{header} must send the Idempotency-Key header: {call[:80]}"
        var = m.group(1)
        mints = [x.group(0) for x in re.finditer(_GUARDED_MINT.replace("{var}", var), fn)]
        assert len(mints) == 1, f"{header} must mint exactly one key per invocation"
        assert fn.index(mints[0]) < fn.index(call), "the key is minted before the request"
        assert "retries:" not in call, "api()'s default retries are what this key makes safe"


def test_send_chat_start_call_reuses_one_key_across_api_retries():
    src = _src(MESSAGES_JS)
    send_fn = _function(src, "async function send(")
    call = [c for _pos, c in _chat_start_calls(send_fn)][0]
    m = re.search(_HEADERS_SPREAD, call)
    assert m, "send() must pass the Idempotency-Key header to api()"
    var = m.group(1)
    # Evaluate the real call expression with send()'s locals supplied by a
    # permissive scope, so the test follows the call as it evolves.
    run_body = json.dumps(
        f"with(scope){{ const {var}=_chatStartRequestHeaders(_newChatStartIdempotencyKey()); return {call}; }}"
    )
    script = (
        _PRELUDE
        + _api()
        + "\n"
        + _helpers()
        + textwrap.dedent(
            f"""
            Object.assign(globalThis,{{api,_newChatStartIdempotencyKey,_chatStartRequestHeaders}});
            const locals={{
              activeSid:'s1', msgText:'hello', uploaded:[], S:{{session:{{workspace:'/w',profile:'default'}},activeProfile:'default'}},
              _modelState:{{model:'m',model_provider:'p'}}, _ownerOnScreenBeforeStart:true,
              _ownerWorkspace:'/w', _ownerProfile:'default', _explicitPick:false,
              _pendingMoaConfig:null, _goalContinuationId:'',
            }};
            const scope=new Proxy(locals,{{has:()=>true,get:(t,k)=>k===Symbol.unscopables?undefined:(k in t?t[k]:globalThis[k])}});
            const run=new Function('scope',{run_body});
            run(scope).then(data=>{{
              console.log(JSON.stringify({{data,calls}}));
            }}).catch(err=>{{console.error(String(err&&err.stack||err));process.exit(2);}});
            """
        )
    )
    out = _node(script)
    assert out["data"]["stream_id"] == "stream-1"
    assert len(out["calls"]) == 2, "the lost first response must be retried by api()"
    keys = [c["headers"].get("Idempotency-Key") for c in out["calls"]]
    assert keys[0] and keys[0] == keys[1], keys
    assert KEY_RE.match(keys[0]), keys[0]
    for c in out["calls"]:
        assert c["headers"].get("Content-Type") == "application/json"
        assert json.loads(c["body"])["message"] == "hello"


def test_regeneration_start_reuses_one_key_across_api_retries():
    src = _src(MESSAGES_JS)
    script = (
        _PRELUDE
        + _api()
        + "\n"
        + _helpers()
        + "\n"
        + _function(src, "async function startRegeneration(")
        + textwrap.dedent(
            """
            global.S={session:{session_id:'s1'},messages:[{role:'user',content:'q'},{role:'assistant',content:'a'}]};
            global.INFLIGHT={};
            global.renderMessages=()=>{};global.setBusy=()=>{};global.markInflight=()=>{};
            global.attachLiveStream=()=>{};global.removeThinking=()=>{};global.setComposerStatus=()=>{};
            startRegeneration('s1','rev-1').then(()=>{
              console.log(JSON.stringify({calls,active:S.activeStreamId}));
            }).catch(err=>{console.error(String(err&&err.stack||err));process.exit(2);});
            """
        )
    )
    out = _node(script)
    assert out["active"] == "stream-1"
    assert len(out["calls"]) == 2
    keys = [c["headers"].get("Idempotency-Key") for c in out["calls"]]
    assert keys[0] and keys[0] == keys[1], keys
    assert all(c["headers"].get("Content-Type") == "application/json" for c in out["calls"])
    assert json.loads(out["calls"][0]["body"])["regenerate"] is True


@pytest.mark.parametrize(
    "crypto_setup",
    [
        "",  # Node's own crypto.randomUUID
        "Object.defineProperty(globalThis,'crypto',{value:{getRandomValues:(a)=>require('crypto').webcrypto.getRandomValues(a)},configurable:true});",
        "Object.defineProperty(globalThis,'crypto',{value:undefined,configurable:true});",
    ],
    ids=["randomUUID", "getRandomValues-only (plain-HTTP LAN origin)", "no-crypto"],
)
def test_key_generator_is_unique_and_server_valid_without_secure_context(crypto_setup):
    script = (
        crypto_setup
        + "\n"
        + _helpers()
        + "\nconst keys=[];for(let i=0;i<200;i++)keys.push(_newChatStartIdempotencyKey());"
        + "console.log(JSON.stringify({keys}));"
    )
    keys = _node(script)["keys"]
    assert len(set(keys)) == len(keys) == 200
    assert all(KEY_RE.match(k) for k in keys), keys[:3]


def test_guarded_helpers_are_defined_top_level_so_the_guard_always_sends_the_key():
    """send()/startRegeneration() guard the helpers (so JS harnesses that cut send() alone still run);
    in the shipped file both helpers are top-level functions, so the real app always sends the key."""
    src = _src(MESSAGES_JS)
    for header in ("\nfunction _newChatStartIdempotencyKey(", "\nfunction _chatStartRequestHeaders("):
        assert src.count(header) == 1, header
        assert src.index(header) < src.index("\nasync function send(){"), header
