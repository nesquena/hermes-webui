#!/usr/bin/env python3
"""#8668 gate regression: a cancelled turn's idle transcript must offer Edit.

WHY THIS EXISTS
  renderMessages() derives Edit/Regenerate from `S.busy` (the #8643 busy-state
  gate). A cancellation that idles the pane WITHOUT a terminal SSE event —
  `/api/chat/cancel` answering `cancelled:false` because the run settled first,
  or the sidebar Stop path — used to call `setBusy(false)` and stop there. That
  clear only touches the composer; the transcript kept the running-turn paint,
  which omits Edit on the last user row, until an unrelated re-render. This
  driver reproduces both cancellation paths on the real page and asserts the
  settled idle transcript still opens the correct prompt.

  The sidebar Stop also closes the local SSE transport, so it can no longer
  receive the terminal `cancel` event that carries cancel_stream()'s persisted
  session snapshot. The streamed partial answer lives only in the live DOM and
  the INFLIGHT entry the Stop clears. The sidebar scenario therefore also paints
  a live partial and serves the post-cancel session snapshot, and asserts the
  idle repaint keeps that partial on screen instead of rebuilding from the
  stale S.messages.

  The cancelled:false race has the same shape without the sidebar: the run can
  settle (final answer streamed into the DOM) before the browser receives the
  final transcript, so S.messages still lacks that answer. A plain repaint
  erases it and the delayed `done` event then fails the stream-owner check.
  Two race scenarios pin both halves of the required behaviour:
    - cancel-stream-settled: the persisted session already captured the turn,
      so the idle repaint must adopt it and keep the answer;
    - cancel-stream-unsettled: the persisted session still carries
      active_stream_id, so the adapter refuses it and the live answer must
      stay on screen with no repaint.

  Manual /compress has its own version of the bug: _applyManualCompressionResult
  performs the command's final render, then _runManualCompression cleared
  S.busy without another render — an idle composer with Edit/Regenerate
  hidden. The compress scenario drives the production command with only the
  compression HTTP boundary controlled and asserts the final render is idle.

WHY IT PASSES ON FROZEN MASTER AND FAILS ON THE #8643 BUSY GATE
  Frozen master never hides Edit, so both cancellation paths leave it on
  screen, and it never repaints after a Stop, so the live partial survives by
  accident. The #8643 change hides Edit while `S.busy`; a cancellation path that
  forgets to repaint loses Edit, a repaint taken BEFORE adopting the persisted
  cancellation snapshot loses the partial, and a compression render taken
  before clearing busy loses both controls. That makes this the exact
  differential the gate asked for: master 1/1, broken integration 0/1, repaired
  head 1/1 again.

WHAT THIS CHECKS
  Per scenario, on a fresh page:
    - import a transcript through the public /api/session/import;
    - paint the state a running turn leaves (S.busy, owned stream, INFLIGHT,
      one more user row) with the production renderMessages();
    - drive the production cancellation entry with ONLY the
      /api/chat/cancel and the persisted-session HTTP boundary controlled;
    - after the pane reports idle, the last user row must carry Edit, tapping
      it must open that turn's prompt, Copy must still be there, and the
      queue-drain hook must have fired exactly once for this session.
  Scenario "cancel-stream-settled": cancelStream() with `{cancelled:false}` and
    a settled persisted snapshot (probe user row + streamed answer): the answer
    must survive the idle repaint and Edit must open the probe prompt.
  Scenario "cancel-stream-unsettled": cancelStream() with `{cancelled:false}`
    and a persisted snapshot that still carries active_stream_id: the adapter
    refuses it, nothing repaints, and the live answer stays on screen.
  Scenario "sidebar-stop": cancelSessionStream() on the current session, with
    the live partial painted and the post-cancel session snapshot served:
    the partial must survive the idle repaint.
  Scenario "compress-idle": cmdCompress('') with a done compression response:
    the final render must run with S.busy already false (Edit/Regenerate back).
  Scenario "adopt-owner-guard": the snapshot read is still in flight when a
    newer turn takes the pane; the stale idle snapshot must be refused instead
    of replacing that turn's transcript and clearing its ownership.
  Scenario "adopt-history-width": a user paged older rows in (50 rows from
    server index 11) before Stop; the adopted snapshot must keep those rows
    instead of shrinking the transcript to the old fixed 30-row tail.
  Scenario "sidebar-stop-next-prompts": the snapshot read is still in flight
    when a queued send starts a newer turn and raises its own clarify prompt;
    Stop's cleanup must have run before that turn existed, not clear it.
  Scenario "defer-idle-reconcile": a deferred idle-reconcile (the only reason
    that recognizes a stranded prompt) must survive focus/visibility refreshes
    so returning to the bottom still recovers the answer.

SCOPE
  Agent-free, like tests/browser_smoke.py: the real server.py on an ephemeral
  port with isolated temp state. `HERMES_DISABLE_LAZY_INSTALLS=1` is forced
  because there is no agent here.

USAGE
  python tests/browser_8668_cancel_idle_actions.py

EXIT CODES
  0 — every check passed
  1 — a check failed (regression)
  2 — Playwright or its Chromium executable is unavailable
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from browser_conversation_lifecycle import (  # noqa: E402
    _capture_page_errors,
    _start_webui_server,
    _terminate_process,
)

FINAL_TEXT = "Final answer for the running-turn action buttons."
MESSAGES = [
    {"role": "user", "content": "Run the two-step job."},
    {
        "role": "assistant",
        "content": "Interim answer: checking the workspace first.",
        "tool_calls": [
            {
                "id": "busy-actions-tool-1",
                "type": "function",
                "function": {"name": "terminal", "arguments": '{"command":"pwd"}'},
            }
        ],
    },
    {"role": "tool", "tool_call_id": "busy-actions-tool-1", "content": "/workspace"},
    {"role": "assistant", "content": FINAL_TEXT},
]
# The cancelled:false race: the run settled and its answer streamed into the
# DOM, but S.messages never received it (no terminal event yet). A plain
# repaint from S.messages therefore erases the answer; only adopting the
# persisted cancel_stream() snapshot can paint it.
RACE_INTERIM = "Interim answer: waiting on the settled-race job."
RACE_MESSAGES = [
    {"role": "user", "content": "Run the settled race job."},
    {"role": "assistant", "content": RACE_INTERIM},
]
RACE_ANSWER = "Streamed answer the browser never received done for."
PROBE_USER_TEXT = "Probe message for the cancellation path."
PARTIAL_TEXT = "Partial answer that must survive the sidebar Stop."
FINAL_USER_TEXT = MESSAGES[0]["content"]

IMPORT_AND_LOAD_JS = """async ({messages, finalText}) => {
  const response = await fetch('/api/session/import', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({title: 'Cancellation idle actions', messages}),
  });
  const data = await response.json();
  if (!response.ok || !data.session || !data.session.session_id) {
    throw new Error(`session import failed: ${JSON.stringify(data)}`);
  }
  // The import response seeds S.messages, so a plain loadSession treats the
  // transcript as already resident. Drop the local copy so the load renders it.
  S.session = null;
  S.messages = [];
  await loadSession(data.session.session_id, {force: true});
  await new Promise((resolve, reject) => {
    const deadline = Date.now() + 15000;
    const check = () => {
      const text = (document.querySelector('#msgInner') || {}).innerText || '';
      const inState = (S.messages || []).some(
        m => m && String(m.content || '').includes(finalText)
      );
      // Long transcripts may be virtualized, so the tail row need not be in
      // the DOM at load time; the state check covers that while the DOM check
      // still proves ordinary transcripts actually painted.
      if (text.includes(finalText) || inState) return resolve();
      if (Date.now() >= deadline) return reject(new Error('loaded session never rendered the final answer'));
      setTimeout(check, 50);
    };
    check();
  });
  return data.session.session_id;
}
"""

ACTION_BUTTONS_JS = """() => {
  const rowsWith = (selector, needle) => Array.from(document.querySelectorAll(selector))
    .filter(row => row.querySelector('.msg-foot'))
    .map(row => ({
      idx: row.dataset.msgIdx,
      has: !!row.querySelector(`button[onclick*="${needle}"]`),
    }));
  const assistant = rowsWith('.assistant-segment[data-msg-idx]', 'regenerateResponse(this)');
  const users = rowsWith('.msg-row[data-role="user"]', 'editMessage(this)');
  const copy = Array.from(document.querySelectorAll('.assistant-segment[data-msg-idx] .msg-foot'))
    .filter(foot => foot.querySelector('button[onclick*="copyMsg(this)"]')).length;
  return {
    busy: !!S.busy,
    regenerate: assistant.filter(row => row.has).map(row => row.idx),
    assistantRows: assistant.map(row => row.idx),
    edit: users.filter(row => row.has).map(row => row.idx),
    copyCount: copy,
    partialVisible: !!window.__cancelPartialText
      && ((document.querySelector('#msgInner') || {}).innerText || '').includes(window.__cancelPartialText),
    renderedText: ((document.querySelector('#msgInner') || {}).innerText || '').slice(0, 300),
  };
}
"""

# The exact state a running turn leaves behind: the owned stream id, the busy
# flag, an INFLIGHT snapshot, one more user row, and a render that ran while
# busy (which is what omits Edit on the #8643 gate). The queue-drain hook is
# wrapped so the single-drain contract is observable.
SETUP_JS = """({sid, streamId, userText, partialText}) => {
  S.session.active_stream_id = streamId;
  S.activeStreamId = streamId;
  S.messages.push({role: 'user', content: userText});
  S.busy = true;
  INFLIGHT[sid] = {messages: S.messages.slice(), uploaded: [], toolCalls: []};
  window.__drains = [];
  const realShift = window.shiftQueuedSessionMessage;
  window.shiftQueuedSessionMessage = function (owner) {
    window.__drains.push(owner);
    return realShift.apply(this, arguments);
  };
  // Optional: paint the live assistant segment the SSE stream owns. It is
  // DOM-only — it never lands in S.messages until the turn settles — so a
  // repaint that rebuilds from S.messages loses it unless the persisted
  // cancellation snapshot is adopted first (or the repaint is skipped).
  window.__renderLog = [];
  const realRender = window.renderMessages;
  window.renderMessages = function () {
    const partial = window.__cancelPartialText;
    const hadAnswer = !partial || (S.messages || []).some(
      m => m && String(m.content || '').includes(partial)
    );
    window.__renderLog.push({busy: !!S.busy, hadAnswer});
    return realRender.apply(this, arguments);
  };
  renderMessages();
  if (partialText) {
    const inner = document.querySelector('#msgInner');
    const live = document.createElement('div');
    live.className = 'assistant-segment live-partial';
    live.textContent = partialText;
    inner.appendChild(live);
    window.__cancelPartialText = partialText;
  }
  const probe = %s;
  return probe();
}
""" % ACTION_BUTTONS_JS

EDIT_BUTTON = '#msgInner button[onclick="editMessage(this)"]'

CANCEL_MODES = ("cancel-stream-settled", "cancel-stream-unsettled", "sidebar-stop")


def _exercise(page, mode: str) -> list[str]:
    """Drive one cancellation path on a fresh page and return its problems."""
    race = mode != "sidebar-stop"
    messages = RACE_MESSAGES if race else MESSAGES
    anchor = RACE_INTERIM if race else FINAL_TEXT
    live_answer = PARTIAL_TEXT if mode == "sidebar-stop" else RACE_ANSWER
    sid = page.evaluate(IMPORT_AND_LOAD_JS, {"messages": messages, "finalText": anchor})
    stream_id = f"probe-{mode}-stream"
    cancel_hits: list[str] = []
    session_hits: list[str] = []
    # The persisted session the cancellation will serve over GET /api/session:
    # the probe user row plus the streamed answer (plus the cancel marker for
    # the sidebar Stop). For the unsettled race the turn is still marked active,
    # so the adapter must refuse this snapshot and keep the live output.
    base_session = page.evaluate("() => JSON.parse(JSON.stringify(S.session))")
    server_messages = list(messages) + [
        {"role": "user", "content": PROBE_USER_TEXT},
        {"role": "assistant", "content": live_answer},
    ]
    if mode == "sidebar-stop":
        server_messages.append(
            {
                "role": "assistant",
                "content": "**Task cancelled:** Task cancelled.\n\n"
                           "*The run was cancelled by the user before it finished.*",
                "_error": True,
                "provider_details": "Task cancelled.",
                "provider_details_label": "Cancellation details",
            }
        )
    snapshot = dict(base_session)
    snapshot.update({
        "messages": server_messages,
        "message_count": len(server_messages),
        "active_stream_id": stream_id if mode == "cancel-stream-unsettled" else None,
        "pending_user_message": None,
    })

    def boundary(route):
        url = urlsplit(route.request.url)
        if url.path == "/api/chat/cancel":
            cancel_hits.append(url.query)
            route.fulfill(json={"cancelled": False} if race
                          else {"ok": True, "cancelled": True})
        elif url.path == "/api/session":
            session_hits.append(url.query)
            route.fulfill(json={"session": snapshot})
        else:
            route.fallback()

    patterns = ["**/api/chat/cancel*", "**/api/session?*"]
    for pattern in patterns:
        page.route(pattern, boundary)
    try:
        busy = page.evaluate(SETUP_JS, {
            "sid": sid, "streamId": stream_id,
            "userText": PROBE_USER_TEXT, "partialText": live_answer,
        })
        problems: list[str] = []
        if not busy["busy"] or busy["copyCount"] < 1 or anchor not in busy["renderedText"]:
            problems.append(f"{mode}: could not paint the running-turn state: {busy}")
        if not busy["partialVisible"]:
            problems.append(f"{mode}: could not paint the live answer: {busy}")
        if mode == "sidebar-stop":
            accepted = page.evaluate("() => cancelSessionStream(S.session)")
        else:
            accepted = page.evaluate("() => cancelStream('probe-cancel')")
        if not accepted:
            problems.append(f"{mode}: the cancellation entry reported failure")
        page.wait_for_function("() => !S.busy && !S.activeStreamId", timeout=10000)
        if mode == "cancel-stream-unsettled":
            # The adapter retries [0, 150, 450]ms and refuses every active
            # snapshot; let all three attempts finish before inspecting.
            page.wait_for_timeout(1200)
        idle = page.evaluate(ACTION_BUTTONS_JS)
        drains = page.evaluate("() => window.__drains")
        renders = page.evaluate("() => window.__renderLog")
        if len(cancel_hits) != 1:
            problems.append(f"{mode}: expected exactly one /api/chat/cancel, saw {len(cancel_hits)}")
        if idle["busy"]:
            problems.append(f"{mode}: the pane never reported idle: {idle}")
        if not idle["copyCount"] or anchor not in idle["renderedText"]:
            problems.append(f"{mode}: the transcript itself did not render: {idle}")
        if not idle["partialVisible"]:
            problems.append(
                f"{mode}: the idle repaint erased the live answer;"
                " the persisted cancellation snapshot must be adopted before repainting,"
                " or the repaint skipped while that snapshot is still missing"
                f" (session snapshot GETs: {len(session_hits)})"
            )
        # The core invariant: an idle repaint rebuilds the transcript from
        # S.messages. If that repaint runs while S.messages still lacks the
        # live answer, the answer is gone. Either adopt the settled snapshot
        # first (hadAnswer) or do not repaint at all.
        bad_renders = [r for r in renders if r and not r["busy"] and not r["hadAnswer"]]
        if bad_renders:
            problems.append(
                f"{mode}: {len(bad_renders)} idle repaint(s) ran while S.messages still"
                f" lacked the live answer — that erases it (greptile #8668): {renders}"
            )
        if mode == "cancel-stream-unsettled":
            # partialVisible above already pins that the live output stayed;
            # bad_renders pins that no stale rebuild ran.
            pass
        else:
            expected_edit = str(len(messages))  # the probe user row
            if idle["edit"] != [expected_edit]:
                problems.append(
                    f"{mode}: Edit sits on rows {idle['edit']}, expected the last user row"
                    f" [{expected_edit}] after the pane went idle (renders recorded: {renders})"
                )
            if not any(not r["busy"] and r["hadAnswer"] for r in renders):
                problems.append(
                    f"{mode}: no idle repaint adopted the settled snapshot;"
                    f" renders recorded: {renders}"
                )
        if drains.count(sid) < 1 or any(d != sid for d in drains):
            problems.append(f"{mode}: queue drain fired {drains}, expected for session {sid!r} only")
        if not problems and mode != "cancel-stream-unsettled":
            page.locator(EDIT_BUTTON).first.click(timeout=10000)
            draft = page.locator("#msgInner .msg-edit-area").input_value(timeout=5000)
            if draft != PROBE_USER_TEXT:
                problems.append(f"{mode}: Edit opened {draft!r}, expected {PROBE_USER_TEXT!r}")
        if not problems:
            print(f"OK  {mode} — cancelled turn keeps the answer and repaints idle actions")
        return problems
    finally:
        for pattern in patterns:
            page.unroute(pattern, boundary)


def _exercise_compress(page) -> list[str]:
    """Drive manual /compress with a done response and check the final paint."""
    sid = page.evaluate(IMPORT_AND_LOAD_JS, {"messages": MESSAGES, "finalText": FINAL_TEXT})
    # Isolate the command's own render ordering: the sidebar reconcile path
    # clears S.busy as a side effect of renderSessionList(), and that side
    # effect would mask a compression command that renders before idling.
    page.evaluate("() => { window._reconcileActiveSessionIdleStateFromList = () => false; }")
    page.evaluate(
        """() => {
  window.__renderLog = [];
  const realRender = window.renderMessages;
  window.renderMessages = function () {
    window.__renderLog.push({busy: !!S.busy, hadAnswer: true});
    return realRender.apply(this, arguments);
  };
  window.__drains = [];
  const realShift = window.shiftQueuedSessionMessage;
  window.shiftQueuedSessionMessage = function (owner) {
    window.__drains.push(owner);
    return realShift.apply(this, arguments);
  };
}"""
    )
    hits = {"start": 0, "status": 0}

    def boundary(route):
        url = urlsplit(route.request.url)
        if url.path == "/api/session/compress/start":
            hits["start"] += 1
            payload = page.evaluate("() => JSON.parse(JSON.stringify(S.session))")
            route.fulfill(json={"status": "done", "session": payload})
        elif url.path == "/api/session/compress/status":
            hits["status"] += 1
            payload = page.evaluate("() => JSON.parse(JSON.stringify(S.session))")
            route.fulfill(json={"status": "done", "session": payload})
        else:
            route.fallback()

    pattern = "**/api/session/compress/*"
    page.route(pattern, boundary)
    try:
        page.evaluate("() => window.cmdCompress('')")
        page.wait_for_function("() => !S.busy", timeout=15000)
        idle = page.evaluate(ACTION_BUTTONS_JS)
        renders = page.evaluate("() => window.__renderLog")
        drains = page.evaluate("() => window.__drains")
        problems: list[str] = []
        if hits["start"] != 1:
            problems.append(f"compress-idle: expected one /compress/start, saw {hits['start']}")
        if idle["busy"]:
            problems.append(f"compress-idle: the pane never reported idle: {idle}")
        if not renders or renders[-1]["busy"] is not False:
            problems.append(
                "compress-idle: the final compression render ran while S.busy was still"
                f" true — Edit/Regenerate stay hidden on an idle composer (renders: {renders})"
            )
        if idle["edit"] != ["0"]:
            problems.append(f"compress-idle: Edit sits on rows {idle['edit']}, expected [0]")
        if idle["regenerate"] != [str(len(MESSAGES) - 1)]:
            problems.append(
                f"compress-idle: Regenerate sits on rows {idle['regenerate']},"
                f" expected [{len(MESSAGES) - 1}]"
            )
        if FINAL_TEXT not in idle["renderedText"]:
            problems.append(f"compress-idle: the transcript itself did not render: {idle}")
        # The command must complete through the normal idle release for this
        # session. The page may already have drained once while resuming an
        # unrelated compression status at load time, so count >= 1 rather than
        # an exact total; the single-release ordering is pinned by the source
        # tests and the render/edit checks above.
        if not drains or any(d != sid for d in drains):
            problems.append(
                f"compress-idle: the completion drained {drains}, expected for {sid!r} only"
            )
        if not problems:
            page.locator(EDIT_BUTTON).first.click(timeout=10000)
            draft = page.locator("#msgInner .msg-edit-area").input_value(timeout=5000)
            if draft != FINAL_USER_TEXT:
                problems.append(
                    f"compress-idle: Edit opened {draft!r}, expected {FINAL_USER_TEXT!r}"
                )
        if not problems:
            print("OK  compress-idle — the final compression render paints idle action controls")
        return problems
    finally:
        page.unroute(pattern, boundary)


def _exercise_owner_guard(page) -> list[str]:
    """A newer turn owns the pane while the cancel snapshot read is in flight."""
    sid = page.evaluate(IMPORT_AND_LOAD_JS, {"messages": MESSAGES, "finalText": FINAL_TEXT})
    live_answer = "Settled answer that must not overwrite a newer turn."
    snapshot = page.evaluate("() => JSON.parse(JSON.stringify(S.session))")
    server_messages = list(MESSAGES) + [
        {"role": "user", "content": PROBE_USER_TEXT},
        {"role": "assistant", "content": live_answer},
    ]
    snapshot.update({
        "messages": server_messages,
        "message_count": len(server_messages),
        "active_stream_id": None,
        "pending_user_message": None,
    })

    def boundary(route):
        url = urlsplit(route.request.url)
        if url.path == "/api/session":
            route.fulfill(json={"session": snapshot})
        else:
            route.fallback()

    page.route("**/api/session?*", boundary)
    try:
        result = page.evaluate(
            """async ({sid, liveAnswer}) => {
  // The cancel idled the pane; a queued send drains (or the user sends again)
  // before the persisted-snapshot read returns.
  S.activeStreamId = null;
  S.busy = false;
  const pending = adoptCancelledSessionSnapshot(sid);
  S.busy = true;
  S.activeStreamId = 'newer-turn-stream';
  S.messages.push({role: 'user', content: 'Newer turn prompt.'});
  const adopted = await pending;
  return {
    adopted,
    kept: (S.messages || []).some(m => m && m.content === 'Newer turn prompt.'),
    hasSettled: (S.messages || []).some(m => m && m.content === liveAnswer),
  };
}""",
            {"sid": sid, "liveAnswer": live_answer},
        )
        problems: list[str] = []
        if result["adopted"]:
            problems.append(
                "adopt-owner-guard: the stale idle snapshot was adopted over a newer turn"
            )
        if not result["kept"] or result["hasSettled"]:
            problems.append(
                f"adopt-owner-guard: the newer turn's transcript was replaced: {result}"
            )
        if not problems:
            print("OK  adopt-owner-guard — a stale idle snapshot cannot overwrite a newer turn")
        return problems
    finally:
        page.unroute("**/api/session?*", boundary)


HISTORY_MESSAGES = [
    {"role": "user", "content": f"History user {i}"}
    if i % 2 == 0
    else {"role": "assistant", "content": f"History answer {i}"}
    for i in range(61)
]


def _exercise_history_width(page) -> list[str]:
    """Stop must not shrink a transcript the user paged older rows into."""
    sid = page.evaluate(
        IMPORT_AND_LOAD_JS,
        {"messages": HISTORY_MESSAGES, "finalText": "History user 60"},
    )
    # Simulate a user who paged older rows in: 50 rows starting at server
    # index 11 (`_oldestIdx`), with truncation still active.
    page.evaluate(
        """({all}) => {
  S.messages = all.slice(11);
  _oldestIdx = 11;
  _messagesTruncated = true;
}""",
        {"all": HISTORY_MESSAGES},
    )
    result = page.evaluate(
        """async ({sid}) => {
  S.activeStreamId = null;
  S.busy = false;
  const loadedBefore = (S.messages || []).length;
  const adopted = await adoptCancelledSessionSnapshot(sid);
  return {
    adopted,
    loadedBefore,
    loadedAfter: (S.messages || []).length,
    keptOldest: (S.messages || []).some(m => m && m.content === 'History user 22'),
  };
}""",
        {"sid": sid},
    )
    problems: list[str] = []
    if not result["adopted"]:
        problems.append(f"adopt-history-width: the snapshot was refused: {result}")
    if not result["keptOldest"]:
        problems.append(
            "adopt-history-width: the idle snapshot dropped older rows the user had"
            f" loaded (before {result['loadedBefore']}, after {result['loadedAfter']})"
        )
    if result["loadedAfter"] < result["loadedBefore"]:
        problems.append(
            f"adopt-history-width: the transcript shrank"
            f" {result['loadedBefore']} -> {result['loadedAfter']}"
        )
    if not problems:
        print("OK  adopt-history-width — Stop preserves the loaded transcript width")
    return problems


def _exercise_stop_next_prompts(page) -> list[str]:
    """Stop cleanup must not clear the prompt a newer turn raised mid-wait."""
    sid = page.evaluate(IMPORT_AND_LOAD_JS, {"messages": MESSAGES, "finalText": FINAL_TEXT})
    stream_id = "probe-next-prompts-stream"
    # The snapshot still carries active_stream_id, so the adapter refuses it
    # and retries for ~600ms — the window in which the idle release drains a
    # queued send and the newer turn raises its own prompt.
    snapshot = page.evaluate("() => JSON.parse(JSON.stringify(S.session))")
    snapshot.update({"active_stream_id": stream_id, "pending_user_message": None})

    def boundary(route):
        url = urlsplit(route.request.url)
        if url.path == "/api/chat/cancel":
            route.fulfill(json={"ok": True, "cancelled": True})
        elif url.path == "/api/session":
            route.fulfill(json={"session": snapshot})
        else:
            route.fallback()

    patterns = ["**/api/chat/cancel*", "**/api/session?*"]
    for pattern in patterns:
        page.route(pattern, boundary)
    try:
        result = page.evaluate(
            """async ({sid, streamId}) => {
  // The stopped turn owns a pending clarify card.
  S.session.active_stream_id = streamId;
  S.activeStreamId = streamId;
  S.busy = true;
  _clarifyPendingBySession.set(sid, {pending: {question: 'old question'}});
  _clarifySessionId = sid;
  // Inject the newer turn at the snapshot adapter's entry. That is strictly
  // after Stop's prompt cleanup and the idle release, and before the adapter's
  // wait/retry window. Injecting on any setBusy(false) is flaky: an unrelated
  // idle transition can run before cleanup and make the fixture race the wrong
  // ordering (the CI failure this replaces).
  window.__injectNextTurn = true;
  const realAdopt = window.adoptCancelledSessionSnapshotThenRepaint;
  window.adoptCancelledSessionSnapshotThenRepaint = function (...args) {
    if (window.__injectNextTurn) {
      window.__injectNextTurn = false;
      S.busy = true;
      S.activeStreamId = 'newer-turn-stream';
      _clarifyPendingBySession.set(sid, {pending: {question: 'newer question'}});
      _clarifySessionId = sid;
    }
    return realAdopt.apply(this, args);
  };
  let accepted = false;
  try {
    accepted = await cancelSessionStream(S.session);
  } finally {
    window.adoptCancelledSessionSnapshotThenRepaint = realAdopt;
  }
  const keptEntry = _clarifyPendingBySession.get(sid);
  return {
    accepted,
    kept: !!keptEntry,
    question: keptEntry && keptEntry.pending && keptEntry.pending.question,
    clarifyOwner: _clarifySessionId === sid,
  };
}""",
            {"sid": sid, "streamId": stream_id},
        )
        problems: list[str] = []
        if not result["accepted"]:
            problems.append("sidebar-stop-next-prompts: the cancellation entry reported failure")
        if not result["kept"] or result["question"] != "newer question":
            problems.append(
                "sidebar-stop-next-prompts: Stop cleanup cleared the newer turn's"
                f" pending prompt: {result}"
            )
        if not result["clarifyOwner"]:
            problems.append(
                f"sidebar-stop-next-prompts: the newer turn's clarify owner was cleared: {result}"
            )
        if not problems:
            print("OK  sidebar-stop-next-prompts — cleanup runs before the newer turn exists")
        return problems
    finally:
        for pattern in patterns:
            page.unroute(pattern, boundary)


def _exercise_defer_reason(page) -> list[str]:
    """A weaker refresh reason must not displace a deferred idle-reconcile."""
    page.evaluate(IMPORT_AND_LOAD_JS, {"messages": MESSAGES, "finalText": FINAL_TEXT})
    result = page.evaluate(
        """() => {
  _deferredActiveSessionExternalRefreshReason = '';
  _deferActiveSessionExternalRefresh('idle-reconcile');
  _deferActiveSessionExternalRefresh('visible');
  _deferActiveSessionExternalRefresh('focus');
  _deferActiveSessionExternalRefresh('poll');
  const reason = _deferredActiveSessionExternalRefreshReason;
  _deferredActiveSessionExternalRefreshReason = '';
  return {reason};
}"""
    )
    problems: list[str] = []
    if result["reason"] != "idle-reconcile":
        problems.append(
            "defer-idle-reconcile: a weaker refresh reason displaced the pending"
            f" idle-reconcile; the stranded-prompt recovery would be lost: {result}"
        )
    if not problems:
        print("OK  defer-idle-reconcile — focus/visibility cannot displace the pending recovery")
    return problems


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SETUP FAIL: playwright is not installed", file=sys.stderr)
        return 2

    repo_root = Path(__file__).resolve().parent.parent
    state_tmp = tempfile.TemporaryDirectory(prefix="hermes-8668-cancel-")
    state_dir = Path(state_tmp.name)
    agent_dir = state_dir / "no-agent"
    workspace_dir = state_dir / "workspace"
    agent_dir.mkdir()
    workspace_dir.mkdir()
    (agent_dir / "run_agent.py").write_text('"""Test-only agent stub."""\n', encoding="utf-8")

    env = os.environ.copy()
    for key in list(env):
        if key.endswith("_API_KEY"):
            env.pop(key, None)
    for key in ("API_SERVER_KEY", "HERMES_WEBUI_PASSWORD"):
        env.pop(key, None)
    env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    env.update({
        "HERMES_WEBUI_HOST": "127.0.0.1",
        "HERMES_WEBUI_TEST_NETWORK_BLOCK": "1",
        "HERMES_WEBUI_STATE_DIR": str(state_dir / "webui-state"),
        "HERMES_HOME": str(state_dir / "hermes-home"),
        "HERMES_BASE_HOME": str(state_dir / "hermes-home"),
        "HERMES_CONFIG_PATH": str(state_dir / "hermes-home" / "config.yaml"),
        "HERMES_WEBUI_SKIP_ONBOARDING": "1",
        "HERMES_WEBUI_AGENT_DIR": str(agent_dir),
        "HERMES_WEBUI_DEFAULT_WORKSPACE": str(workspace_dir),
    })

    failures: list[str] = []
    proc = log = log_path = None
    try:
        proc, log, log_path, base_url = _start_webui_server(repo_root, env, state_dir)
        with sync_playwright() as playwright:
            for mode in CANCEL_MODES + (
                "compress-idle",
                "adopt-owner-guard",
                "adopt-history-width",
                "sidebar-stop-next-prompts",
                "defer-idle-reconcile",
            ):
                try:
                    browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
                except Exception as launch_error:  # noqa: BLE001
                    if "Executable doesn't exist at" in str(launch_error):
                        print(
                            "SKIP: playwright chromium executable is unavailable;"
                            " run `playwright install chromium`",
                            file=sys.stderr,
                        )
                        return 2
                    raise
                context = browser.new_context(
                    base_url=base_url, viewport={"width": 1440, "height": 900},
                    locale="en-US", reduced_motion="reduce", service_workers="block",
                )
                page = context.new_page()
                errors = _capture_page_errors(page)
                page.set_default_timeout(60000)
                # Hold both session-event SSEs open without frames. This driver
                # owns the persisted-session HTTP boundary; a real
                # sessions_changed frame would start
                # refreshActiveSessionIfExternallyUpdated() mid-assertion, a
                # different recovery path with its own coverage.
                page.route("**/api/sessions/events*", lambda route: None)
                page.route("**/api/sessions/gateway/stream*", lambda route: None)
                page.goto("/", wait_until="domcontentloaded", timeout=60000)
                page.wait_for_selector("#msg", state="visible", timeout=15000)
                page.wait_for_function("() => typeof window._autoScrollFollow === 'boolean'", timeout=15000)
                try:
                    if mode == "compress-idle":
                        failures.extend(_exercise_compress(page))
                    elif mode == "adopt-owner-guard":
                        failures.extend(_exercise_owner_guard(page))
                    elif mode == "adopt-history-width":
                        failures.extend(_exercise_history_width(page))
                    elif mode == "sidebar-stop-next-prompts":
                        failures.extend(_exercise_stop_next_prompts(page))
                    elif mode == "defer-idle-reconcile":
                        failures.extend(_exercise_defer_reason(page))
                    else:
                        failures.extend(_exercise(page, mode))
                    failures.extend(f"{mode} pageerror: {kind} {text}" for kind, text in errors)
                finally:
                    context.close()
                    browser.close()
    except Exception as error:  # noqa: BLE001 — reported as a gate failure
        failures.append(f"driver error: {type(error).__name__}: {error}")
        if log_path is not None and Path(log_path).exists():
            failures.append("last server log tail:\n"
                            + Path(log_path).read_text(encoding="utf-8", errors="replace")[-2000:])
    finally:
        if proc is not None:
            _terminate_process(proc)
        if log is not None:
            log.close()
        state_tmp.cleanup()

    if failures:
        print("\nCANCELLED-TURN IDLE ACTIONS GATE FAILED:", file=sys.stderr)
        for failure in failures:
            print(f"  {failure}", file=sys.stderr)
        return 1
    print("\nCANCELLED-TURN IDLE ACTIONS GATE PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
