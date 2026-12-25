"""Restoring a failed ``/btw`` must not cancel ANOTHER session's pending autosave.

Re-review 2026-12-08T14:31:15Z (PR #6613): the busy path clears the composer and
runs ``cmdBtw``; when the request fails, ``_restoreBtwQuestionAfterFailure`` ->
``_restoreComposerDraftAfterFailedSend`` persists the captured question through
``_saveComposerDraftNow``. That saver unconditionally ``clearTimeout``s the single
debounced-autosave slot. If session B has a keystroke autosave pending when A's
earlier request fails, A's offscreen restore cancels B's save: B's visible text is
left alone but no draft POST for B ever happens, so a reload loses it.

This module drives the shipped client functions with real timers and the shipped
draft machinery (``static/sessions.js``: ``_saveComposerDraft`` scheduler,
``_saveComposerDraftNow`` saver, ``_postComposerDraftPayload`` writer), the shipped
``cmdBtw`` and its restore helper (``static/commands.js``) and the shipped
``_restoreComposerDraftAfterFailedSend`` (``static/messages.js``). Nothing about the
rule is restated here: the draft store, the 400 ms debounce and the saver under
test are the production ones.

Cases: two failures that must not cancel B's pending save (a rejected request and
an HTTP 200 with an ``error`` body), plus the completed-save and successful-request
controls that must pass on both arms.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MESSAGES_JS = ROOT.joinpath("static", "messages.js").read_text(encoding="utf-8")
SESSIONS_JS = ROOT.joinpath("static", "sessions.js").read_text(encoding="utf-8")
COMMANDS_JS = ROOT.joinpath("static", "commands.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

QUESTION = "why is the sky blue"
COMMAND_TEXT = f"/btw {QUESTION}"
BUSY_MESSAGE = "session already has an active stream"
B_DRAFT = "a draft being typed in chat B"


def _block(source: str, start_marker: str, end_marker: str) -> str:
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


def _function(source: str, name: str) -> str:
    marker = f"function {name}("
    start = source.find(marker)
    assert start >= 0, f"{name} not found"
    if source[max(0, start - 6):start] == "async ":
        start -= 6
    brace = source.index("{", start)
    depth = 1
    i = brace + 1
    while i < len(source) and depth > 0:
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
        i += 1
    assert depth == 0, f"{name} braces unbalanced"
    return source[start:i]


def _draft_helpers() -> str:
    return _block(SESSIONS_JS, "let _draftSaveTimer = null;", "const SESSION_VIEWED_COUNTS_KEY")


RUNNER = r"""
const vm = require('vm');
const SCENARIOS = __SCENARIOS__;
const QUESTION = __QUESTION__;

const DRAFT_HELPERS = __DRAFT_HELPERS__;
const RESTORE_SRC = __RESTORE__;
const HELPER_SRC = __HELPER__;
const CMD_SRC = __CMD__;

async function runScenario(sc) {
  const rec = {draftPosts: [], toasts: [], composer: null, server: {}};
  let failAt = null;
  const T0 = Date.now();
  const now = () => Date.now() - T0;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  const composer = {value: sc.composer};
  const S = {busy: false, session: {session_id: sc.askSid}, pendingFiles: [], activeProfile: 'default'};

  const ctx = {
    console: console,
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    Date: Date,
    Map: Map,
    Set: Set,
    Promise: Promise,
    JSON: JSON,
    Number: Number,
    String: String,
    Array: Array,
    Object: Object,
    Error: Error,
    S: S,
    $: function (sel) { return sel === 'msg' ? composer : null; },
    localStorage: {getItem: function () { return null; }, setItem: function () {}, removeItem: function () {}},
    autoResize: function () {},
    updateSendBtn: function () {},
    renderTray: function () {},
    t: function (k) { return String(k); },
    showToast: function (m) { rec.toasts.push(String(m)); },
    attachBtwStream: function () {},
    _normalizeGoalContinuationId: function (v) { return String(v || '').trim(); },
    _setRestoredGoalContinuationDraft: function () {},
    _clearRestoredGoalContinuationDraft: function () {},
    _peekRestoredGoalContinuationDraft: function () { return null; },
    api: async function (path, opts) {
      if (path === '/api/btw') {
        await sleep(sc.btwMs);
        failAt = now();
        if (sc.fail === 'reject') {
          const err = new Error(sc.message || 'failed');
          err.status = sc.status || 409;
          throw err;
        }
        return sc.result;
      }
      if (path === '/api/session/draft') {
        const body = (opts && typeof opts.body === 'string') ? JSON.parse(opts.body) : {};
        await sleep(20);
        rec.draftPosts.push({sid: body.session_id, text: body.text || '', at: now()});
        rec.server[body.session_id] = body.text || '';
        return {ok: true, session_id: body.session_id};
      }
      throw new Error('unexpected api call ' + path);
    },
  };
  vm.createContext(ctx);
  vm.runInContext(DRAFT_HELPERS, ctx);
  vm.runInContext(RESTORE_SRC, ctx);
  vm.runInContext(HELPER_SRC, ctx);
  vm.runInContext(CMD_SRC, ctx);

  // The asking session has the composer; the user then switches to chat B while
  // the request is still in flight and keeps typing there.
  const pending = ctx.cmdBtw(QUESTION);
  await sleep(sc.switchMs);
  S.session.session_id = sc.otherSid;
  composer.value = sc.otherComposer;
  if (sc.otherDraftPending) ctx._saveComposerDraft(sc.otherSid, composer.value, []);
  else if (sc.otherDraftCommitted) await ctx._saveComposerDraftNow(sc.otherSid, composer.value, []);
  await pending;
  await sleep(sc.settleMs);
  rec.composer = composer.value;
  rec.failAt = failAt;
  rec.draftSaveTimerSid = ctx._draftSaveTimerSid;
  return rec;
}

(async function () {
  const out = {};
  for (const sc of SCENARIOS) out[sc.id] = await runScenario(sc);
  console.log(JSON.stringify(out));
})().catch(function (e) { console.error(String(e && e.stack || e)); process.exit(1); });
"""


def _scenarios() -> list[dict]:
    common = {
        "askSid": "A", "otherSid": "B", "composer": "", "otherComposer": B_DRAFT,
        "switchMs": 10, "btwMs": 80, "settleMs": 900,
    }
    return [
        # Defect: the real 409 rejection lands while B's autosave is still pending.
        dict(common, id="pending_autosave_survives_rejection", fail="reject",
             status=409, message=BUSY_MESSAGE, otherDraftPending=True),
        # Defect: the route can also answer 200 with an error body.
        dict(common, id="pending_autosave_survives_error_body", fail="result",
             result={"error": "gateway backend"}, otherDraftPending=True),
        # Control: B's save already completed before the failure — nothing to cancel.
        dict(common, id="completed_save_is_untouched", fail="reject",
             status=409, message=BUSY_MESSAGE, otherDraftCommitted=True),
        # Control: a successful request restores nothing and B's autosave lands.
        dict(common, id="successful_request_keeps_both_saves", fail="result",
             result={"stream_id": "stream-9", "parent_session_id": "A"},
             otherDraftPending=True),
    ]


def _run_harness(tmp_path: Path) -> dict:
    script = (
        RUNNER.replace("__DRAFT_HELPERS__", json.dumps(_draft_helpers()))
        .replace("__RESTORE__", json.dumps(_function(MESSAGES_JS, "_restoreComposerDraftAfterFailedSend")))
        .replace("__HELPER__", json.dumps(_function(COMMANDS_JS, "_restoreBtwQuestionAfterFailure")))
        .replace("__CMD__", json.dumps(_function(COMMANDS_JS, "cmdBtw")))
        .replace("__SCENARIOS__", json.dumps(_scenarios()))
        .replace("__QUESTION__", json.dumps(QUESTION))
    )
    path = tmp_path / "btw_autosave_scope_6597.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def harness(tmp_path_factory) -> dict:
    return _run_harness(tmp_path_factory.mktemp("btw_autosave_scope_6597"))


@pytest.mark.parametrize("case", ["pending_autosave_survives_rejection",
                                  "pending_autosave_survives_error_body"])
def test_failed_btw_does_not_cancel_another_sessions_pending_autosave(harness, case):
    rec = harness[case]
    b_posts = [p for p in rec["draftPosts"] if p["sid"] == "B"]
    assert rec["failAt"] is not None, f"{case}: the request never completed"
    assert b_posts, (
        f"{case}: the asking session's restore cancelled chat B's pending autosave; "
        f"posts={rec['draftPosts']!r}")
    assert rec["server"].get("B") == B_DRAFT, (
        f"{case}: chat B's saved draft is {rec['server'].get('B')!r}")
    assert b_posts[-1]["at"] >= rec["failAt"], (
        f"{case}: chat B's save landed before the failure it was supposed to survive")


@pytest.mark.parametrize("case", ["pending_autosave_survives_rejection",
                                  "pending_autosave_survives_error_body"])
def test_the_failed_questions_draft_is_still_restored(harness, case):
    """The preserved-question contract must survive the scope fix."""
    rec = harness[case]
    a_posts = [p for p in rec["draftPosts"] if p["sid"] == "A"]
    assert a_posts, f"{case}: the refused question was not persisted for its own session"
    assert a_posts[-1]["text"] == COMMAND_TEXT, f"{case}: {a_posts[-1]!r}"
    assert rec["toasts"], f"{case}: the refusal must still be reported"
    assert rec["composer"] == B_DRAFT, f"{case}: chat B's composer was clobbered"


def test_an_already_completed_save_is_untouched(harness):
    rec = harness["completed_save_is_untouched"]
    assert rec["server"].get("B") == B_DRAFT, rec
    assert any(p["sid"] == "A" for p in rec["draftPosts"]), rec


def test_a_successful_request_cancels_nothing(harness):
    rec = harness["successful_request_keeps_both_saves"]
    assert rec["server"].get("B") == B_DRAFT, rec
    assert not any(p["sid"] == "A" for p in rec["draftPosts"]), (
        "a successful /btw must not persist any draft for the asking session")
