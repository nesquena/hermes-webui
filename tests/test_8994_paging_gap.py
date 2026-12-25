"""#8994 — paging safety and bounded residency are two separate contracts.

Two arrays exist and they are not the same array:

* the `done` payload embeds `session.messages` — the RAW persisted transcript,
  with `message_count = len(that array)`
  (`api/streaming.py::_session_payload_with_full_messages`);
* GET /api/session indexes `msg_before` / reports `_messages_offset` against
  `_all_msgs`, the DISPLAY merge array, with `message_count = len(_all_msgs)`
  (`api/routes.py::_message_window_for_display`).

The settle window bounds MEMORY only and must never publish its own
raw-array offset as a paging coordinate. This module drives the REAL
done-listener statements and the REAL `_loadOlderMessages()`; the page
responses are produced by the REAL backend helper
(`api.routes._message_window_for_display`), not by a mirrored copy.

Two tests, two contracts:

* `test_paging_safety_never_skips_or_duplicates_a_display_row` — the
  producer-faithful safety regression. Gap, duplicate-row and final-answer
  assertions live here. It passes on master (where the settle adopts the full
  transcript, closes the Load-earlier gate, and no page is requested at all),
  fails on the earlier integration that published the settle window's raw-array
  offset as the paging cursor (the original 80-row gap), and passes on the
  repaired integration.
* `test_settle_keeps_the_resident_window_bounded` — the bounded-residency
  improvement, asserted behaviourally. It fails on master, which adopts the
  full settled transcript, and passes on the repaired integration.
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import textwrap
from collections import Counter

import pytest

from api.routes import _message_window_for_display

REPO = pathlib.Path(__file__).resolve().parent.parent
MESSAGES_JS = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
SESSIONS_JS = (REPO / "static" / "sessions.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is required to run the real listener")

STREAMED_ANSWER = "The streamed final answer for the new turn."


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
    # Feed the harness over stdin, never argv: the assembled script is the
    # extracted source of several real functions and blows past Linux's
    # per-argument limit (128 KiB) on CI runners, where ``node -e <script>``
    # fails with ``OSError: [Errno 7] Argument list too long``. macOS allows a
    # larger single argument, so argv worked locally and hid the defect.
    source = "(async()=>{\n" + script + "\n})().catch(err=>{console.error(err);process.exit(1);});"
    result = subprocess.run(
        [NODE, "-"],
        input=source,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip())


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


def _row(i: int) -> dict:
    return {
        "role": "user" if i % 2 == 0 else "assistant",
        "content": f"transcript row {i}",
        "_ts": str(1 + i),
    }


def _turn(ts_base: int = 9001) -> list[dict]:
    return [
        {"role": "user", "content": f"the new question {ts_base}", "_ts": str(ts_base)},
        {"role": "assistant", "content": "", "_ts": str(ts_base + 1),
         "tool_calls": [{"id": f"call-{ts_base}", "function": {"name": "grep"}}]},
        {"role": "tool", "content": "grep output", "_ts": str(ts_base + 2),
         "tool_call_id": f"call-{ts_base}"},
        {"role": "assistant", "content": STREAMED_ANSWER, "_ts": str(ts_base + 3)},
    ]


def _display_only(k: int) -> dict:
    return {
        "role": "user" if k % 2 == 0 else "assistant",
        "content": f"display-only row {k}",
        "_ts": f"5000{k}",
    }


def _producer_windows(display_all: list[dict], cursors: list, limits: list) -> dict:
    """Every plausible Load-earlier page, computed by the REAL backend producer.

    The returned values are ``[start, end, offset]`` triples into ``display_all``
    so the whole page table stays small; the window content itself is
    materialised in the node harness from the same array. The window decision
    (which rows a page contains) always comes from
    ``api.routes._message_window_for_display`` — the production helper.
    """
    windows: dict[str, list[int]] = {}
    for cursor in cursors:
        for limit in limits:
            window, offset = _message_window_for_display(
                display_all, msg_limit=limit, msg_before=cursor
            )
            start = offset
            if window:
                # The producer's window is contiguous from `offset`.
                assert window[0] is display_all[start] or window[0] == display_all[start]
            windows[f"{'null' if cursor is None else cursor}|{limit}"] = [
                start,
                start + len(window),
                offset,
            ]
    return windows


def _scenario(
    *,
    raw_total: int,
    resident_rows: int,
    display_extra: int = 0,
    rounds: int = 1,
    pending: bool,
    generation: int = 5,
    settle_generation: int | None = None,
    msg_limit_max: int = 500,
) -> dict:
    """Drive the real settle + Load earlier over producer-built pages."""
    raw = [_row(i) for i in range(raw_total)]
    display_only = [_display_only(k) for k in range(display_extra)]
    turns = [_turn(9001 + 100 * r) for r in range(rounds)]
    settled_all = raw + [row for turn in turns for row in turn]
    display_all = display_only + settled_all

    resident_raw_origin = raw_total - resident_rows
    resident = [dict(row) for row in raw[resident_raw_origin:]]
    cursor = display_extra + resident_raw_origin

    # A page of every width the pager can ask for: `resident_rows + 30` on the
    # cumulative-tail path, 30 on the msg_before path.
    limits = [30] + [n + 30 for n in range(resident_rows - 4, resident_rows + 60)]
    windows = _producer_windows(display_all, [None, cursor], limits)

    first_done = {
        "session_id": "A", "title": "long session",
        "messages": raw + turns[0], "message_count": len(raw) + len(turns[0]),
        "transcript_generation": generation if settle_generation is None else settle_generation,
        "tool_calls": [],
    }
    resident_session = {
        "session_id": "A", "title": "long session",
        "message_count": raw_total, "transcript_generation": generation, "tool_calls": [],
    }

    blocks = []
    for r in range(rounds):
        pending_row = {
            "role": "user", "content": f"the new question {9001 + 100 * r}",
            "_ts": str(9001 + 100 * r), "_pending": True,
        }
        if r < rounds - 1:
            done_session = {
                "session_id": "A", "title": "long session",
                "messages": raw + [row for turn in turns[: r + 1] for row in turn],
                "message_count": len(raw) + 4 * (r + 1),
                "transcript_generation": generation if settle_generation is None else settle_generation,
                "tool_calls": [],
            }
        else:
            done_session = first_done if rounds == 1 else {
                "session_id": "A", "title": "long session",
                "messages": raw + [row for turn in turns for row in turn],
                "message_count": len(raw) + 4 * rounds,
                "transcript_generation": generation if settle_generation is None else settle_generation,
                "tool_calls": [],
            }
        blocks.append(
            "\n".join([
                "{",
                ("S.messages=S.messages.concat([" + json.dumps(pending_row) + "]);"
                 if pending else ""),
                "const d={session:" + json.dumps(done_session) + ",stream_id:'stream-one'};",
                "const activeSid='A',completedSid='A';",
                "const _settledStreamId='stream-one';",
                _done_listener_statements(),
                "roundsDone.push({count:S.messages.length,oldestIdx:_oldestIdx,",
                "  messagesTruncated:_messagesTruncated,",
                "  ts:S.messages.map(m=>m._ts),",
                "  answerInTranscript:S.messages.some(m=>m.role==='assistant'&&m.content==="
                + json.dumps(STREAMED_ANSWER) + ")});",
                "}",
            ])
        )

    case = "\n".join([
        *RUNTIME_STUBS,
        "_msgLimitMax=" + json.dumps(msg_limit_max) + ";",
        "const displayAll=" + json.dumps(display_all) + ";",
        "const windows=" + json.dumps(windows) + ";",
        "async function api(path){",
        "  requests.push(path);",
        "  const u=new URL(path,'http://x');",
        "  const mb=u.searchParams.get('msg_before');",
        "  const ml=u.searchParams.get('msg_limit');",
        "  const key=(mb===null?'null':mb)+'|'+(ml===null?'null':ml);",
        "  const w=windows[key];",
        "  if(!w) throw new Error('no producer window for '+key);",
        "  return {session:{session_id:'A',messages:displayAll.slice(w[0],w[1]),",
        "    message_count:displayAll.length,",
        "    _messages_truncated:w[2]>0,_messages_offset:w[2],tool_calls:[]}};",
        "}",
        "const residentSession=" + json.dumps(resident_session) + ";",
        "const residentMessages=" + json.dumps(resident) + ";",
        "const S={session:residentSession,messages:residentMessages,activeStreamId:'stream-one'};",
        "const _pendingTitleUpdates=new Map();",
        "const _pendingTitleExpectedCurrent=new Map();",
        "function applySessionTitleUpdate(){}",
        "const _streamDisplay=()=>" + json.dumps(STREAMED_ANSWER) + ";",
        "let _oldestIdx=" + json.dumps(cursor) + ";",
        "let _messagesTruncated=true;",
        "const roundsDone=[];",
        *blocks,
        "const requestsDone=requests.slice();",
        "await _loadOlderMessages();",
        "const afterLoad={requests:requests.slice(),count:S.messages.length,",
        "  oldestIdx:_oldestIdx,messagesTruncated:_messagesTruncated,",
        "  ts:S.messages.map(m=>m._ts),",
        "  answerInTranscript:S.messages.some(m=>m.role==='assistant'&&m.content==="
        + json.dumps(STREAMED_ANSWER) + ")};",
        "console.log(JSON.stringify({roundsDone:roundsDone,afterLoad:afterLoad,",
        "  requestsBeforeLoad:requestsDone,",
        "  settledCount:" + json.dumps(len(settled_all)) + ",",
        "  displayAllTs:displayAll.map(m=>m._ts)}));",
    ])
    return {"run": _run_node(case), "settled_count": len(settled_all)}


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


SCENARIOS = {
    # The original 80-row gap: the display array carries lineage head rows the
    # raw session never held, so a settle-window offset is a coordinate in the
    # wrong space.
    "display_only_head": dict(raw_total=200, resident_rows=53, display_extra=80, pending=False,
                             msg_limit_max=0),
    # The reported duplicate: the send path's optimistic user row is in the
    # resident array AND in the turn the settle appended; the reference normal
    # paging ceiling (500) routes Load earlier through `msg_before`.
    "pending_ceiling": dict(raw_total=600, resident_rows=480, pending=True),
    # Same construction across a second cumulative settlement.
    "pending_repeated_settlement": dict(raw_total=600, resident_rows=480, rounds=2, pending=True),
    # Control: the cumulative tail still fits under the ceiling, so Load
    # earlier asks for a wider tail instead of a `msg_before` page.
    "pending_below_ceiling_control": dict(raw_total=200, resident_rows=100, pending=True),
}


def test_paging_safety_never_skips_or_duplicates_a_display_row() -> None:
    """Producer-faithful safety regression: gap, duplicate rows, final answer.

    Runs the real done-listener statements and the real `_loadOlderMessages()`
    against pages produced by the real backend window helper. The assertions
    are behavioural: no display row may be skipped between the retained
    segments, no row may appear twice, and the streamed final answer must
    survive. A tree whose settle publishes a raw-array offset as the paging
    cursor fails on the gap; a tree whose window starts one row before the
    cursor fails on the duplicate. Master passes because an unbounded settle
    closes the Load-earlier gate and requests no page at all.
    """
    for label, kwargs in SCENARIOS.items():
        res = _scenario(**kwargs)
        after_load = res["run"]["afterLoad"]
        display_ts = res["run"]["displayAllTs"]
        dups = sorted(t for t, c in Counter(after_load["ts"]).items() if c > 1)
        gap = _skipped_display_rows(after_load["ts"], display_ts)
        print(json.dumps({
            "scenario": label,
            "rounds": [
                {k: v for k, v in r.items() if k != "ts"} | {"tsLen": len(r["ts"])}
                for r in res["run"]["roundsDone"]
            ],
            "afterLoad": {k: v for k, v in after_load.items() if k != "ts"} | {"tsLen": len(after_load["ts"])},
            "duplicates": dups,
            "skippedCount": len(gap),
        }, indent=2))
        assert after_load["answerInTranscript"] is True, (
            f"{label}: the streamed final answer must survive the settle and the page",
            after_load,
        )
        assert not dups, f"{label}: Load earlier duplicated resident rows {dups}"
        assert not gap, (
            f"{label}: history paging left a gap of {len(gap)} display rows {gap[:8]}"
        )
        # Load earlier must actually reach the older rows when a server page
        # exists: a request that stalls (olderMsgs judged empty because the
        # cursor is a coordinate of the wrong array) must fail even though it
        # leaves no gap/duplicate behind — the reader can never page further.
        if after_load["requests"]:
            assert after_load["count"] > res["run"]["roundsDone"][-1]["count"], (
                f"{label}: Load earlier issued {after_load['requests']} but "
                f"kept the resident count at {after_load['count']} — the older "
                "page was never prepended (stalled pager)"
            )


def test_settle_keeps_the_resident_window_bounded() -> None:
    """Bounded residency, asserted separately from the paging safety contract.

    The settle must keep the resident array bounded to the window a same-session
    reload asks for and must keep the paging cursor on the server-issued
    display coordinate. On master this fails behaviourally: there is no
    bounded window, so the full settled transcript is adopted.
    """
    res = _scenario(raw_total=600, resident_rows=480, pending=True)
    after_done = res["run"]["roundsDone"][0]
    settled_count = res["settled_count"]
    print(json.dumps({
        "settledCount": settled_count,
        "afterDone": {k: v for k, v in after_done.items() if k != "ts"} | {"tsLen": len(after_done["ts"])},
    }, indent=2))
    assert after_done["count"] < settled_count, (
        "the full settled transcript must not be adopted wholesale (#8989)",
        after_done,
    )
    # The resident window starts where the server-issued cursor says it does:
    # 600 raw rows, the last 480 loaded, the pending row echoed by the turn ->
    # 484 resident rows starting at raw index 120.
    assert after_done["count"] == 484, after_done
    assert after_done["oldestIdx"] == 120, after_done
    assert after_done["messagesTruncated"] is True, after_done
    assert after_done["answerInTranscript"] is True, after_done
