"""#8994 Gate RED — the settle window's origin must index the GET display array.

Two arrays exist and they are not the same array:

* the `done` payload embeds `session.messages` — the RAW persisted transcript,
  with `message_count = len(that array)`
  (`api/streaming.py::_session_payload_with_full_messages`);
* GET /api/session indexes `msg_before` / reports `_messages_offset` against
  `_all_msgs`, the DISPLAY merge array, with `message_count = len(_all_msgs)`
  (`api/routes.py` ~18031/18054, `_message_window_for_display`).

`_boundedDoneTailWindow()` slices the done payload's own array and reports
`offset = settled.length - width`. That offset is a coordinate in the done
array; paging then hands it to the server as `msg_before`, which is a
coordinate in the display array. When the two arrays differ in length, the
client's resident window and the server's page are measured from different
origins, and rows between them are skipped.

This module composes the REAL done-listener statements with the REAL
`_loadOlderMessages()` over a server-faithful display array, and asserts the
retained history is contiguous.
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import textwrap

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
MESSAGES_JS = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
SESSIONS_JS = (REPO / "static" / "sessions.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is required to run the real listener")


def _extract_function(src: str, name: str) -> str:
    start = src.find(f"function {name}(")
    assert start >= 0, f"{name} not found in source JavaScript"
    if start >= 6 and src[start - 6:start] == "async ":
        start -= 6
    brace = src.find("{", start)
    depth = 1
    i = brace + 1
    while i < len(src) and depth:
        depth += (src[i] == "{") - (src[i] == "}")
        i += 1
    assert depth == 0, f"{name} braces unbalanced"
    return src[start:i]


def _optional_function(src: str, name: str) -> str:
    return _extract_function(src, name) if f"function {name}(" in src else ""


def _done_listener_statements() -> str:
    start = MESSAGES_JS.find("let _doneFinalAnswer=")
    end = MESSAGES_JS.find("if(typeof _hydrateTodosFromSession", start)
    assert start >= 0 and end > start, "real done settle statements not found"
    return MESSAGES_JS[start:end]


def _pieces() -> list[str]:
    names = (
        "_messageIdentityKey",
        "_carryForwardEphemeralTurnFields",
        "_finalAnswerIsInTranscript",
        "_snapshotHasUsableFinalAssistantRow",
        "_streamRecoveryControlMessageText",
        "_streamRecoveryControlMessage",
        "_isMarkerOnlyAssistantMessage",
        "_filterRecoveryControlMessages",
        "_adoptDoneSnapshotMessages",
    )
    pieces = [*[_extract_function(MESSAGES_JS, n) for n in names]]
    for name in (
        "_residentMergeIdentityKey",
        "_remapDoneToolCallsToResident",
        "_settledPayloadAbsOrigin",
        "_stampDoneSettledProvenance",
        "_settledRowAbsIdx",
        "_mergeResidentPrefix",
        "_doneResidentMergeOptions",
        "_mergeSettledToolCallsWithLiveMetadata",
        # The fix under test. Absent on master -> the listener's `typeof` guard
        # keeps the legacy adoption, which is the behavioural RED control.
        "_boundedDoneTailWindow",
        # #8994 — the paging-cursor decision, kept out of the done handler so
        # the #4970 fixed-window regression test stays inside its slice.
        "_adoptDonePagingCursor",
    ):
        pieces.append(_optional_function(MESSAGES_JS, name))
    pieces.append("let _settledProvenanceSource=null;")
    pieces.append("const _SETTLED_PROVENANCE_KEY='_settledAbsIdx';")
    pieces.append(_extract_function(SESSIONS_JS, "_loadOlderMessages"))
    pieces.append(_extract_function(SESSIONS_JS, "_messageReloadLimitForSession"))
    pieces.append(
        "const _EPHEMERAL_TURN_FIELDS=['_turnUsage','_turnDuration','_turnTps',"
        "'_gatewayRouting','_statusCard','_anchor_stream_id','_anchor_activity_scene'];"
    )
    pieces.append(_extract_function(MESSAGES_JS, "_isHistoricalAnchorActivityScene"))
    pieces.append("function msgContent(m){return (m && m.content)||'';}")
    pieces.append(
        "function _isPreservedCompressionTaskListMarkerOnlyText(t){"
        "return /active task list was preserved/i.test(String(t||''));}"
    )
    return [p for p in pieces if p]


def _run_node(case: str) -> dict:
    script = "\n".join([*_pieces(), textwrap.dedent(case)])
    result = subprocess.run(
        [NODE, "-e", "(async()=>{\n" + script + "\n})().catch(err=>{console.error(err);process.exit(1);});"],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip())


# --- server-faithful display window, mirrored from api/routes.py ------------- #
SERVER_HELPERS = r"""
function isHiddenRow(m){return !!(m&&m._source==='delegation_wakeup');}
function countsAsRenderable(m){
  if(!m||typeof m!=='object') return false;
  if(isHiddenRow(m)) return false;
  const role=String(m.role||'').trim().toLowerCase();
  return !!(role&&role!=='tool');
}
function messageWindowForDisplay(messages,msgLimit,msgBefore){
  messages=messages.slice();
  const beforeIdx=(msgBefore!==null&&msgBefore!==undefined)
    ? Math.max(0,Math.min(Math.trunc(msgBefore),messages.length))
    : messages.length;
  const source=messages.slice(0,beforeIdx);
  if(!source.length) return {window:[],offset:0};
  if(!msgLimit) return {window:source,offset:0};
  const limit=Math.max(1,Math.trunc(msgLimit));
  let endIdx=source.length;
  let lastRenderableIdx=null;
  for(let idx=endIdx-1;idx>=0;idx--){
    if(countsAsRenderable(source[idx])){lastRenderableIdx=idx;break;}
  }
  if(lastRenderableIdx===null){
    const startIdx=Math.max(0,endIdx-limit);
    return {window:source.slice(startIdx,endIdx),offset:startIdx};
  }
  endIdx=lastRenderableIdx+1;
  let startIdx=0,renderableCount=0;
  for(let idx=lastRenderableIdx;idx>=0;idx--){
    if(!countsAsRenderable(source[idx])) continue;
    renderableCount++;
    if(renderableCount>=limit){startIdx=idx;break;}
  }
  return {window:source.slice(startIdx,endIdx),offset:startIdx};
}
"""

RUNTIME_STUBS = [
    "const _INITIAL_MSG_LIMIT=30;",
    "const _MSG_LIMIT_MAX=500;",
    "let _msgLimitMax=_MSG_LIMIT_MAX;",
    "const MESSAGE_RENDER_WINDOW_DEFAULT=50;",
    "let _messageRenderWindowSize=50;",
    "let _loadingOlder=false;",
    "let _loadingSessionId=null;",
    "let _messagesGeneration=0;",
    "let _scrollPinned=false;",
    "let _programmaticScroll=false;",
    "let _programmaticScrollSetAt=0;",
    "const window={};",
    "window._carryForwardEphemeralTurnFields=_carryForwardEphemeralTurnFields;",
    "const _syncToolCallsForLoadedMessages=()=>{};",
    "const _advanceVisibleBaselineForServerKnownRows=()=>{};",
    "const _bumpMessagesGeneration=()=>{};",
    "const _currentMessageRenderWindowSize=()=>_messageRenderWindowSize;",
    "function renderMessages(){}",
    "function $(sel){return null;}",
    "const _sameTranscriptMessage=(a,b)=>!!(a&&b)&&String(a._ts)===String(b._ts);",
    "const performance={now:()=>0};",
    "const requestAnimationFrame=()=>{};",
    "const requests=[];",
]

STREAMED_ANSWER = "The streamed final answer for the new turn."


def _row(i: int) -> dict:
    return {
        "role": "user" if i % 2 == 0 else "assistant",
        "content": f"transcript row {i}",
        "_ts": str(1 + i),
    }


def _turn() -> list[dict]:
    return [
        {"role": "user", "content": "the new question", "_ts": "9001"},
        {"role": "assistant", "content": "", "_ts": "9002",
         "tool_calls": [{"id": "call-1", "function": {"name": "grep"}}]},
        {"role": "tool", "content": "grep output", "_ts": "9003", "tool_call_id": "call-1"},
        {"role": "assistant", "content": STREAMED_ANSWER, "_ts": "9004"},
    ]


def _settle(
    *,
    raw_total: int = 200,
    display_extra: int = 0,
    resident_rows: int = 53,
    force_before_paging: bool = True,
) -> dict:
    """Settle a bounded session whose raw and display arrays differ in length.

    `display_extra` rows are display-only rows (lineage parent rows the raw
    session object never held) that the GET path merges into `_all_msgs`. They
    sit at the HEAD of the display array, so the display array is longer than
    the raw array by exactly that many rows.

    The resident window is opened through the GET path, so its `_oldestIdx` is
    the server-issued DISPLAY coordinate — the coordinate `msg_before` accepts.
    That is the value a real client holds at settle time.
    """
    raw = [_row(i) for i in range(raw_total)]
    display_only = [
        {"role": "user" if k % 2 == 0 else "assistant",
         "content": f"display-only row {k}", "_ts": f"5000{k}"}
        for k in range(display_extra)
    ]
    turn = _turn()
    settled = raw + turn
    display_all = display_only + settled

    # The window a GET open returns: the last `resident_rows` RAW rows, whose
    # origin in the DISPLAY array is offset by the display-only head rows.
    resident_raw_origin = raw_total - resident_rows
    resident = raw[resident_raw_origin:]
    resident_display_origin = display_extra + resident_raw_origin

    resident_session = {
        "session_id": "A", "title": "long session",
        "message_count": raw_total, "transcript_generation": 5, "tool_calls": [],
    }
    done_session = {
        "session_id": "A", "title": "long session",
        "messages": settled, "message_count": len(settled),
        "transcript_generation": 5, "tool_calls": [],
    }

    case = "\n".join([
        *RUNTIME_STUBS,
        ("_msgLimitMax=0;" if force_before_paging else "_msgLimitMax=500;"),
        SERVER_HELPERS,
        "const displayAll=" + json.dumps(display_all) + ";",
        "async function api(path){",
        "  requests.push(path);",
        "  const u=new URL(path,'http://x');",
        "  const mb=u.searchParams.get('msg_before');",
        "  const ml=u.searchParams.get('msg_limit');",
        "  const r=messageWindowForDisplay(displayAll,",
        "    ml===null?null:Number(ml), mb===null?null:Number(mb));",
        "  return {session:{session_id:'A',messages:r.window,",
        "    message_count:displayAll.length,",
        "    _messages_truncated:r.offset>0,_messages_offset:r.offset,tool_calls:[]}};",
        "}",
        "const residentSession=" + json.dumps(resident_session) + ";",
        "const residentMessages=" + json.dumps(resident) + ";",
        "const S={session:residentSession,messages:residentMessages,activeStreamId:'stream-one'};",
        "const d={session:" + json.dumps(done_session) + ",stream_id:'stream-one'};",
        "const activeSid='A',completedSid='A';",
        "const _settledStreamId='stream-one';",
        "const _pendingTitleUpdates=new Map();",
        "const _pendingTitleExpectedCurrent=new Map();",
        "function applySessionTitleUpdate(){}",
        "let _oldestIdx=" + json.dumps(resident_display_origin) + ";",
        "let _messagesTruncated=true;",
        "const _streamDisplay=()=>" + json.dumps(STREAMED_ANSWER) + ";",
        _done_listener_statements(),
        "const afterDone={count:S.messages.length,oldestIdx:_oldestIdx,",
        "  messagesTruncated:_messagesTruncated,ts:S.messages.map(m=>m._ts)};",
        "await _loadOlderMessages();",
        "const afterLoad={requests:requests.slice(),count:S.messages.length,",
        "  oldestIdx:_oldestIdx,messagesTruncated:_messagesTruncated,",
        "  ts:S.messages.map(m=>m._ts)};",
        "console.log(JSON.stringify({afterDone:afterDone,afterLoad:afterLoad,",
        "  settledCount:" + json.dumps(len(settled)) + ",",
        "  displayAllTs:displayAll.map(m=>m._ts)}));",
    ])
    return _run_node(case)


def _skipped_display_rows(ts: list[str], display_all_ts: list[str]) -> list[str]:
    """Rows of the display array sitting between the retained segments."""
    pos = {t: i for i, t in enumerate(display_all_ts)}
    idxs = sorted(pos[t] for t in ts if t in pos)
    if not idxs:
        return []
    kept = set(ts)
    return [
        display_all_ts[i]
        for i in range(idxs[0], idxs[-1] + 1)
        if display_all_ts[i] not in kept
    ]


def test_settle_then_page_keeps_display_history_contiguous() -> None:
    """Rows skipped between retained segments must be zero.

    Two ways the defect can surface, and both must stay closed:

    * the cursor becomes a coordinate in the payload's own (raw) array, so the
      server's page starts from a different origin than the resident window and
      rows between them are skipped;
    * the cursor is collapsed to 0, which closes the Load-earlier gate outright
      and strands the reader with no way to reach the skipped rows.

    The assertions are BEHAVIOURAL, not symbol-based: they read what the real
    done listener and the real `_loadOlderMessages()` did to the resident array
    and the cursor. A tree without `_boundedDoneTailWindow()` therefore fails
    because it adopts the full transcript and closes the gate — the measured
    behaviour — not because a new field is missing.
    """
    res = _settle(display_extra=80)
    after_done, after_load = res["afterDone"], res["afterLoad"]
    skipped = _skipped_display_rows(after_load["ts"], res["displayAllTs"])
    print(json.dumps({
        "afterDone": {k: v for k, v in after_done.items() if k != "ts"},
        "afterLoad": {k: v for k, v in after_load.items() if k != "ts"},
        "skipped": skipped[:10],
        "skippedCount": len(skipped),
    }, indent=2))
    # The settle must not publish a paging coordinate of its own.
    assert after_done["oldestIdx"] == 227, after_done
    assert after_done["messagesTruncated"] is True, after_done
    # The resident array must stay bounded, not the whole settled transcript.
    assert after_done["count"] < res["settledCount"], after_done
    # Load earlier must still reach the server, keyed off the server coordinate.
    assert after_load["requests"], "Load earlier must still issue a paging request"
    assert "msg_before=227" in after_load["requests"][0], after_load["requests"]
    assert after_load["oldestIdx"] < 227, after_load
    assert len(skipped) == 0, f"history paging left a gap of {len(skipped)} rows"


def test_same_length_arrays_are_unaffected() -> None:
    """Control: when the arrays match, the retained history stays contiguous."""
    res = _settle(display_extra=0)
    after_done, after_load = res["afterDone"], res["afterLoad"]
    skipped = _skipped_display_rows(after_load["ts"], res["displayAllTs"])
    assert len(skipped) == 0, skipped
    # Same contract with no display-only head rows: origin is 147.
    assert after_done["oldestIdx"] == 147, after_done
    assert after_done["count"] < res["settledCount"], after_done
    assert after_load["requests"], after_load
    assert "msg_before=147" in after_load["requests"][0], after_load["requests"]
