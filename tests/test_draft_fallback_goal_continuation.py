"""#7855: a failed composer-draft save keeps the goal continuation id.

A draft POST that fails (e.g. HTTP 503) leaves a per-session, process-local
fallback intent in ``_composerDraftLocalFallbackBySid``. That fallback used to
hold only text and files, while ``_restoreComposerDraft`` re-bound the
continuation from the SERVER draft, which is empty or stale because the save
never landed. A failed continuation send, a refused departure save and an
A -> B -> A switch therefore restored the words and the live File but no id,
and the retry was admitted as ``goal_related=false``.

The harness runs the real draft helpers from ``static/sessions.js`` and the
restored-continuation helpers from ``static/messages.js`` under node, against a
small in-memory draft server, and drives the session switch with the real
``_switchContId`` snippet from ``loadSession``.

Positive tests fail on the unpatched helpers; the invariant tests pin what must
not change (edited drafts, clears, per-session ownership, successful saves and
the compare-and-clear path).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSIONS_JS = (REPO_ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
MESSAGES_JS = (REPO_ROOT / "static" / "messages.js").read_text(encoding="utf-8")

TOKEN = "0123456789abcdef0123456789abcdef"
SERVER_TOKEN = "fedcba9876543210fedcba9876543210"
TEXT = "continue the goal: write the report"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")


def _js_function(source: str, marker: str) -> str:
    start = source.find(marker)
    assert start >= 0, f"marker not found: {marker!r}"
    i = source.find("(", start)
    depth = 0
    while i < len(source):
        ch = source[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                break
        i += 1
    i = source.find("{", i)
    assert i >= 0, f"no body brace after {marker!r}"
    depth = 0
    while i < len(source):
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
            if depth == 0:
                return source[start : i + 1]
        i += 1
    raise AssertionError(f"unbalanced braces from {marker!r}")


def _between(source: str, start_marker: str, end_marker: str) -> str:
    start = source.find(start_marker)
    assert start >= 0, f"marker not found: {start_marker!r}"
    end = source.find(end_marker, start)
    assert end > start, f"end marker not found: {end_marker!r}"
    return source[start:end]


def _draft_helpers() -> str:
    # Every composer-draft helper, from the debounce state through the
    # compare-and-clear path.
    return _between(
        SESSIONS_JS, "let _draftSaveTimer = null;", "const SESSION_VIEWED_COUNTS_KEY"
    )


def _switch_cont_id_snippet() -> str:
    # The departure-save token resolution inside loadSession(), verbatim.
    body = _js_function(SESSIONS_JS, "async function loadSession(")
    return _between(
        body, "let _switchContId = '';", "if (currentSid && currentSid !== sid) {"
    )


def _message_helpers() -> str:
    names = [
        "function _normalizeGoalContinuationId(",
        "function _takeRestoredDraftGoalContinuationId(",
        "function _setRestoredGoalContinuationDraft(",
        "function _clearRestoredGoalContinuationDraft(",
        "function _peekRestoredGoalContinuationDraft(",
        "function _restoreComposerDraftAfterFailedSend(",
    ]
    return "\n".join(_js_function(MESSAGES_JS, name) for name in names)


_PRELUDE = r"""
const TOKEN = %(token)s;
const SERVER_TOKEN = %(server_token)s;
const TEXT = %(text)s;
const liveFile = Object.create({ name: 'proof.txt', size: 3, type: 'text/plain', lastModified: 7 });

const ta = { value: '', dataset: {} };
function $(id) { return id === 'msg' ? ta : null; }
const localStorage = { getItem() { return null; }, setItem() {}, removeItem() {} };
let _loadingSessionId = null;
const S = { session: { session_id: 'sidA', composer_draft: { text: '', files: [] } }, pendingFiles: [] };
console.warn = () => {};

// Manual timers: the debounced autosave fires only when a scenario flushes.
const _timers = new Map();
let _timerSeq = 0;
setTimeout = (fn) => { _timers.set(++_timerSeq, fn); return _timerSeq; };
clearTimeout = (id) => { _timers.delete(id); };
function flushTimers() { const fns = Array.from(_timers.values()); _timers.clear(); fns.forEach((fn) => fn()); }
async function settle() { for (let i = 0; i < 30; i += 1) await new Promise((r) => setImmediate(r)); }

// In-memory /api/session/draft: stores text/files plus a non-empty token, and
// refuses every write while `server.failing` is set.
const server = { drafts: {}, failing: false, calls: [] };
async function api(path, opts) {
  const body = JSON.parse(opts.body);
  server.calls.push(body);
  if (server.failing) { const e = new Error('HTTP 503'); e.status = 503; throw e; }
  const sid = body.session_id;
  if (Object.prototype.hasOwnProperty.call(body, 'if_text')) {
    const cur = server.drafts[sid] || { text: '', files: [] };
    if (cur.text !== body.if_text || JSON.stringify(cur.files || []) !== JSON.stringify(body.if_files || [])) {
      return { ok: true, mismatch: true };
    }
    server.drafts[sid] = { text: '', files: [] };
    return { ok: true, session_id: sid };
  }
  const draft = { text: body.text, files: body.files };
  if (body.goal_continuation_id) draft.goal_continuation_id = body.goal_continuation_id;
  server.drafts[sid] = draft;
  return { ok: true, session_id: sid };
}

%(helpers)s

%(messages)s

function departureContId() {
%(switch_snippet)s
  return _switchContId;
}

// Mirrors loadSession(): departure save (with its failure handler), then the
// destination's server draft is restored through _restoreComposerDraft.
async function switchTo(nextSid) {
  const currentSid = S.session && S.session.session_id;
  const _switchContId = departureContId();
  if (currentSid && currentSid !== nextSid) {
    const draftText = ($('msg') || {}).value || '';
    const draftFiles = S.pendingFiles ? [...S.pendingFiles] : [];
    try {
      await _saveComposerDraftNow(currentSid, draftText, draftFiles, _switchContId);
    } catch (error) {
      _handleComposerDraftPostFailure(error, currentSid, draftText, draftFiles);
    }
    S.pendingFiles = [];
  }
  _loadingSessionId = nextSid;
  S.session = {
    session_id: nextSid,
    composer_draft: JSON.parse(JSON.stringify(server.drafts[nextSid] || { text: '', files: [] })),
  };
  const _draft = S.session.composer_draft;
  if (_draft) _restoreComposerDraft(_draft, nextSid, { preserveActiveInput: false });
  _loadingSessionId = null;
}

// A restored continuation sits in A's composer; send() claims its token,
// clears the draft, and the start fails with a controlled 400 so the
// failed-send restore puts text, File and token back.
async function failedContinuationSend() {
  ta.value = TEXT;
  S.pendingFiles = [liveFile];
  _setRestoredGoalContinuationDraft(TOKEN, TEXT);
  const sentToken = _takeRestoredDraftGoalContinuationId(ta.value);
  const files = [...S.pendingFiles];
  const clearPromise = _clearComposerDraft('sidA', TEXT, files);
  ta.value = '';
  S.pendingFiles = [];
  await clearPromise;
  server.failing = true;  // every later draft write is refused (503)
  _restoreComposerDraftAfterFailedSend(TEXT, files, 'sidA', clearPromise, sentToken);
  await settle();
  return sentToken;
}

function fallbackToken(sid) {
  const f = _composerDraftLocalFallbackBySid.get(sid);
  return f ? String(f.goalContinuationId || '') : null;
}

function binding() {
  const peek = _peekRestoredGoalContinuationDraft();
  return peek ? peek.id : '';
}
"""


_SCENARIOS = {
    # ── positive ────────────────────────────────────────────────────────────
    "failed_send_switch_and_return": r"""
      const out = {};
      // B has its own draft, so visiting B replaces the composer binding.
      server.drafts.sidB = { text: 'notes for B', files: [] };
      out.sentToken = await failedContinuationSend();
      out.persistBodyToken = server.calls[server.calls.length - 1].goal_continuation_id;
      await switchTo('sidB');
      out.departureBodyToken = server.calls[server.calls.length - 1].goal_continuation_id;
      out.textOnB = ta.value;
      out.bindingOnB = binding();
      await switchTo('sidA');
      out.serverDraftA = server.drafts.sidA;
      out.text = ta.value;
      out.fileSurvived = S.pendingFiles.length === 1 && S.pendingFiles[0] === liveFile;
      out.nextDepartureToken = departureContId();
      out.retryToken = _takeRestoredDraftGoalContinuationId(ta.value);
      return out;
    """,
    "debounced_failed_save": r"""
      const out = {};
      ta.value = TEXT;
      _setRestoredGoalContinuationDraft(TOKEN, TEXT);
      server.failing = true;
      _saveComposerDraft('sidA', TEXT, []);
      out.intentTokenBeforeFire = fallbackToken('sidA');
      flushTimers();
      await settle();
      out.postedToken = server.calls[server.calls.length - 1].goal_continuation_id;
      out.fallbackToken = fallbackToken('sidA');
      // Another session's restore clears the shared composer binding; coming
      // back restores A from the (empty) server draft plus A's fallback.
      ta.value = '';
      _clearRestoredGoalContinuationDraft();
      _loadingSessionId = 'sidA';
      _restoreComposerDraft({ text: '', files: [] }, 'sidA', {});
      _loadingSessionId = null;
      out.text = ta.value;
      out.retryToken = _takeRestoredDraftGoalContinuationId(ta.value);
      return out;
    """,
    "failure_projection": r"""
      const out = {};
      ta.value = TEXT;
      server.failing = true;
      try { await _saveComposerDraftNow('sidA', TEXT, [liveFile], TOKEN); }
      catch (error) { _handleComposerDraftPostFailure(error, 'sidA', TEXT, [liveFile]); }
      out.projected = S.session.composer_draft;
      ta.value = '';
      _clearRestoredGoalContinuationDraft();
      _restoreComposerDraft(S.session.composer_draft, 'sidA', {});
      out.text = ta.value;
      out.binding = binding();
      return out;
    """,
    "intent_shape": r"""
      const withToken = _setComposerDraftLocalIntent('sidA', 't', [], '  ' + TOKEN + '  ');
      const threeArg = _setComposerDraftLocalIntent('sidB', 't', []);
      return {
        withToken: withToken.goalContinuationId,
        threeArgHasField: Object.prototype.hasOwnProperty.call(threeArg, 'goalContinuationId'),
        threeArg: threeArg.goalContinuationId,
        frozen: Object.isFrozen(withToken),
      };
    """,
    # ── invariants ──────────────────────────────────────────────────────────
    "edited_after_failed_save": r"""
      const out = {};
      await failedContinuationSend();
      // The user edits the restored text; the keystroke autosave is refused too.
      ta.value = TEXT + ' (edited)';
      _saveComposerDraft('sidA', ta.value, [...S.pendingFiles]);
      out.intentToken = fallbackToken('sidA');
      flushTimers();
      await settle();
      out.postedToken = server.calls[server.calls.length - 1].goal_continuation_id;
      out.projectedToken = S.session.composer_draft.goal_continuation_id || '';
      await switchTo('sidB');
      out.departureBodyToken = server.calls[server.calls.length - 1].goal_continuation_id;
      await switchTo('sidA');
      out.text = ta.value;
      out.binding = binding();
      out.retryToken = _takeRestoredDraftGoalContinuationId(ta.value);
      return out;
    """,
    "explicit_clear_ok": r"""
      const out = {};
      await failedContinuationSend();
      // The user sends the restored draft: send() claims the binding, then
      // clears the draft (the start itself succeeds this time).
      out.takenAtSend = _takeRestoredDraftGoalContinuationId(ta.value);
      server.failing = false;
      const p = _clearComposerDraft('sidA', TEXT, [...S.pendingFiles]);
      out.inFlightIntentToken = fallbackToken('sidA');
      out.clearBodyToken = server.calls[server.calls.length - 1].goal_continuation_id;
      await p;
      ta.value = '';
      S.pendingFiles = [];
      out.fallbackAfter = fallbackToken('sidA');
      await switchTo('sidB');
      await switchTo('sidA');
      out.text = ta.value;
      out.binding = binding();
      return out;
    """,
    "explicit_clear_refused": r"""
      const out = {};
      await failedContinuationSend();
      // The user sends the restored draft: send() claims the binding, then
      // clears the draft (the start itself succeeds this time).
      out.takenAtSend = _takeRestoredDraftGoalContinuationId(ta.value);
      const p = _clearComposerDraft('sidA', TEXT, [...S.pendingFiles]);
      out.inFlightIntentToken = fallbackToken('sidA');
      out.clearBodyToken = server.calls[server.calls.length - 1].goal_continuation_id;
      await p;
      ta.value = '';
      S.pendingFiles = [];
      out.fallbackAfter = fallbackToken('sidA');
      await switchTo('sidB');
      await switchTo('sidA');
      out.text = ta.value;
      out.binding = binding();
      return out;
    """,
    "fallback_is_per_session": r"""
      const out = {};
      // B's own draft has the very same words, and B's departure save is also
      // refused, so B gets its own (token-less) fallback.
      server.drafts.sidB = { text: TEXT, files: [] };
      await failedContinuationSend();
      await switchTo('sidB');
      out.textOnB = ta.value;
      out.bindingOnB = binding();
      out.fallbackB = fallbackToken('sidB');
      await switchTo('sidC');
      await switchTo('sidB');
      out.textOnBAgain = ta.value;
      out.bindingOnBAgain = binding();
      out.fallbackBAgain = fallbackToken('sidB');
      out.retryTokenOnB = _takeRestoredDraftGoalContinuationId(ta.value);
      return out;
    """,
    "successful_save_wins": r"""
      const out = {};
      await failedContinuationSend();
      server.failing = false;
      await _saveComposerDraftNow('sidA', TEXT, [], TOKEN);
      out.fallbackAfterSuccess = fallbackToken('sidA');
      // Another client then replaces A's stored token.
      server.drafts.sidA = { text: TEXT, files: [], goal_continuation_id: SERVER_TOKEN };
      _clearRestoredGoalContinuationDraft();
      ta.value = '';
      _restoreComposerDraft(JSON.parse(JSON.stringify(server.drafts.sidA)), 'sidA', {});
      out.bindingWithServerToken = binding();
      // ...or drops it: the old fallback token must not resurface.
      server.drafts.sidA = { text: TEXT, files: [] };
      _restoreComposerDraft(JSON.parse(JSON.stringify(server.drafts.sidA)), 'sidA', {});
      out.bindingWithoutServerToken = binding();
      return out;
    """,
    "compare_and_clear_forgets_fallback": r"""
      const out = {};
      await failedContinuationSend();
      out.fallbackBefore = fallbackToken('sidA') !== null;
      server.failing = false;
      server.drafts.sidA = { text: TEXT, files: _composerDraftFilesForPersist([liveFile]) };
      out.cleared = await _clearComposerDraftIfUnchanged('sidA', TEXT, [liveFile], _composerDraftRevision('sidA'));
      out.fallbackAfter = fallbackToken('sidA');
      ta.value = '';
      S.pendingFiles = [];
      _clearRestoredGoalContinuationDraft();
      await switchTo('sidB');
      await switchTo('sidA');
      out.text = ta.value;
      out.binding = binding();
      return out;
    """,
}


def _run(scenario: str) -> dict:
    harness = (
        _PRELUDE
        % {
            "token": json.dumps(TOKEN),
            "server_token": json.dumps(SERVER_TOKEN),
            "text": json.dumps(TEXT),
            "helpers": _draft_helpers(),
            "messages": _message_helpers(),
            "switch_snippet": _switch_cont_id_snippet(),
        }
        + "\n(async () => {\n"
        + _SCENARIOS[scenario]
        + "\n})().then((out) => { process.stdout.write(JSON.stringify(out)); },"
        + " (e) => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });\n"
    )
    proc = subprocess.run(
        [shutil.which("node"), "-e", harness],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"node harness failed: {proc.stderr}"
    return json.loads(proc.stdout)


# ── positive: the fallback keeps and restores the token ─────────────────────


def test_failed_save_switch_and_return_keeps_the_continuation() -> None:
    out = _run("failed_send_switch_and_return")
    # Preconditions: the send carried the token, both refused saves sent it,
    # and the server never stored it.
    assert out["sentToken"] == TOKEN
    assert out["persistBodyToken"] == TOKEN
    assert out["departureBodyToken"] == TOKEN
    assert out["textOnB"] == "notes for B"
    assert out["bindingOnB"] == ""
    assert out["serverDraftA"] == {"text": "", "files": []}
    assert out["text"] == TEXT
    assert out["fileSurvived"] is True
    # The fix: the fallback's own token is re-bound to the restored text.
    assert out["nextDepartureToken"] == TOKEN, (
        "returning to the session restored the text and File but not the "
        "continuation binding, so the next draft save drops the token"
    )
    assert out["retryToken"] == TOKEN, (
        "the retry after a refused draft save and an A->B->A switch posts no "
        "goal_continuation_id, so admission scores goal_related=false (#7855)"
    )


def test_debounced_failed_save_keeps_the_token_it_posted() -> None:
    out = _run("debounced_failed_save")
    assert out["postedToken"] == TOKEN
    assert out["intentTokenBeforeFire"] == TOKEN, (
        "the debounced autosave's fallback intent does not carry the token its "
        "POST sends"
    )
    assert out["fallbackToken"] == TOKEN
    assert out["text"] == TEXT
    assert out["retryToken"] == TOKEN, (
        "a refused keystroke autosave of an unchanged continuation loses the "
        "token when its fallback is restored"
    )


def test_failure_projection_carries_the_latest_intents_token() -> None:
    out = _run("failure_projection")
    assert out["projected"]["text"] == TEXT
    assert out["projected"].get("goal_continuation_id") == TOKEN, (
        "S.session.composer_draft projects the failed intent's text and files "
        "but not its continuation token"
    )
    assert out["text"] == TEXT
    assert out["binding"] == TOKEN


def test_intent_records_the_normalized_token_and_keeps_the_three_arg_call() -> None:
    out = _run("intent_shape")
    assert out["withToken"] == TOKEN
    assert out["threeArgHasField"] is True
    assert out["threeArg"] == ""
    assert out["frozen"] is True


# ── invariants ──────────────────────────────────────────────────────────────


def test_an_edit_after_the_failed_save_does_not_inherit_the_token() -> None:
    """(a) round-7 rule: the newer edited intent carries no token."""
    out = _run("edited_after_failed_save")
    assert out["intentToken"] == ""
    assert out["postedToken"] == ""
    assert out["projectedToken"] == ""
    assert out["departureBodyToken"] == ""
    assert out["text"] == TEXT + " (edited)"
    assert out["binding"] == ""
    assert out["retryToken"] == ""


@pytest.mark.parametrize("scenario", ["explicit_clear_ok", "explicit_clear_refused"])
def test_an_explicit_clear_leaves_no_token(scenario: str) -> None:
    """(b) the clear intent and its POST carry an empty token, and nothing
    restores the old one afterwards."""
    out = _run(scenario)
    assert out["takenAtSend"] == TOKEN
    assert out["inFlightIntentToken"] == ""
    assert out["clearBodyToken"] == ""
    assert out["fallbackAfter"] is None
    assert out["text"] == ""
    assert out["binding"] == ""


def test_a_sessions_fallback_token_never_reaches_another_session() -> None:
    """(c) fallbacks are per session id, even for identical text."""
    out = _run("fallback_is_per_session")
    assert out["textOnB"] == TEXT
    assert out["bindingOnB"] == ""
    assert out["fallbackB"] is None
    assert out["textOnBAgain"] == TEXT
    assert out["bindingOnBAgain"] == ""
    assert out["fallbackBAgain"] == ""
    assert out["retryTokenOnB"] == ""


def test_a_successful_save_deletes_the_fallback_so_the_server_draft_wins() -> None:
    """(d) unchanged: success deletes the fallback; the server token rules."""
    out = _run("successful_save_wins")
    assert out["fallbackAfterSuccess"] is None
    assert out["bindingWithServerToken"] == SERVER_TOKEN
    assert out["bindingWithoutServerToken"] == ""


def test_compare_and_clear_still_forgets_a_matching_fallback() -> None:
    """(e) unchanged: a matching fallback is forgotten with its token."""
    out = _run("compare_and_clear_forgets_fallback")
    assert out["fallbackBefore"] is True
    assert out["cleared"] is True
    assert out["fallbackAfter"] is None
    assert out["text"] == ""
    assert out["binding"] == ""
