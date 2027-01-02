"""#9552 follow-up: a restored steer draft must be persisted, not just remembered.

Greptile P1 on the departing-save fix: when an uncertain steer restores the
composer, New Chat's departing save is deliberately skipped for a payload the
steer owns. Matching ``entry.owned`` proves ownership, not durability — if the
restore only updated the textarea and the in-memory note, a keystroke in the new
chat cancels the shared autosave debounce and the restored text is gone.

Coverage:
1. Behaviour of ``_steerOwnsDepartingDraft``: an owned payload that never
   reached the draft store (``owned.saved`` false or absent) must NOT be skipped,
   so the departing save writes it normally.
2. Revision identity: the restored payload must keep the revision captured
   before its draft POST settled, so an edit made while the POST is in flight
   (even undone to the same text) is a newer draft the old steer does not own.
3. Durability: a rejected asynchronous draft POST must be reported as a failed
   save, not a durable one.
4. Real-helper composition: the real draft machinery and the real steer helpers
   run against a controlled HTTP layer for both schedules, plus the unchanged
   no-edit retirement control.
"""

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMMANDS_JS = ROOT / "static" / "commands.js"
SESSIONS_JS = ROOT / "static" / "sessions.js"
NODE = shutil.which("node")

_OWNERSHIP_DRIVER = r"""
const fs = require('fs');
const [path, argsJson] = process.argv.slice(-2);
const args = JSON.parse(argsJson);
const src = fs.readFileSync(path, 'utf8');

function extractFunction(source, name) {
  const marker = `function ${name}(`;
  const start = source.indexOf(marker);
  if (start < 0) throw new Error(name + ' not found');
  const brace = source.indexOf('{', start);
  let depth = 0;
  for (let i = brace; i < source.length; i++) {
    if (source[i] === '{') depth += 1;
    else if (source[i] === '}') {
      depth -= 1;
      if (depth === 0) return source.slice(start, i + 1);
    }
  }
  throw new Error('function body not closed for ' + name);
}

const _steerUncertainBySid = new Map();
const _steerRetiringBySid = new Map();
const _rev = args.rev;
const _revBySid = args.revBySid || {};

function _composerDraftPayloadSignature(text, files) {
  return JSON.stringify({ text: String(text || ''), files: (files || []).map(String) });
}
function _composerDraftRevision(sid) {
  return sid in _revBySid ? _revBySid[sid] : _rev;
}

for (const name of [
  '_steerOwnedPayloadMatches',
  '_steerDraftIsRetiring',
  '_steerOwnsDepartingDraft',
  '_steerDraftRevision',
]) {
  eval(extractFunction(src, name));
}

function result(sid, text, files) {
  return _steerOwnsDepartingDraft(sid, text, files);
}

const out = {};
// Saved owned payload: New Chat must leave it alone (no revision bump).
_steerUncertainBySid.set('saved', new Set([
  { text: 'hi', files: [], settled: true, owned: { text: 'hi', files: [], rev: 1, saved: true } },
]));
out.savedOwned = result('saved', 'hi', []);
// Owned payload whose persist failed: New Chat must save it normally.
_steerUncertainBySid.set('unsaved', new Set([
  { text: 'hi', files: [], settled: true, owned: { text: 'hi', files: [], rev: 1, saved: false } },
]));
out.unsavedOwned = result('unsaved', 'hi', []);
// Owned payload with no explicit save result (the old `saved !== false` shape):
// undefined is not proof of durability, so New Chat saves it normally.
_steerUncertainBySid.set('unknown', new Set([
  { text: 'hi', files: [], settled: true, owned: { text: 'hi', files: [], rev: 1 } },
]));
out.unknownOwned = result('unknown', 'hi', []);
// In-flight steer that cleared the composer: still skip the empty snapshot.
_steerUncertainBySid.set('inflight', new Set([{ text: 'gone', files: [], settled: false }]));
out.clearedInflight = result('inflight', '', []);
// Newer user text while a steer is in flight: save it normally.
out.newerText = result('inflight', 'newer text', []);
// Stale owned revision: the owned payload is durable, but the user has since
// edited it (autosaved) and undone back to the same text, so the visible
// composer is a newer draft. Skipping the departing save would leave the
// intermediate text stored.
_steerUncertainBySid.set('stale', new Set([
  { text: 'hi', files: [], settled: true, owned: { text: 'hi', files: [], rev: 1, saved: true } },
]));
out.staleOwned = result('stale', 'hi', []);
console.log(JSON.stringify(out));
"""


def _ownership(rev=1, rev_by_sid=None):
    result = subprocess.run(
        [
            NODE,
            "-e",
            _OWNERSHIP_DRIVER,
            str(COMMANDS_JS),
            json.dumps({"rev": rev, "revBySid": rev_by_sid or {}}),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"node driver failed:\nSTDOUT={result.stdout}\nSTDERR={result.stderr}"
        )
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_saved_owned_payload_is_left_to_the_steer():
    assert _ownership()["savedOwned"] is True


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_stale_owned_revision_is_not_skipped_by_new_chat():
    """A newer revision must use the ordinary departing flush.

    The owned revision has to still be current, not just match text and files:
    after the restore the user can edit the draft, let that autosave land, then
    undo back to the owned text and open New Chat before the undo autosave
    fires. The stored draft is then the intermediate text, so skipping the
    departing save would leave that intermediate text behind.
    """
    values = _ownership(rev=1, rev_by_sid={"stale": 3})
    assert values["savedOwned"] is True, "a current durable owned payload is still skipped"
    assert values["staleOwned"] is False, (
        "an owned payload whose revision is no longer current must be saved normally"
    )


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_owned_payload_that_never_reached_the_store_is_saved_normally():
    values = _ownership()
    assert values["unsavedOwned"] is False
    assert values["unknownOwned"] is False, (
        "an owned entry with no explicit success must not be treated as durable"
    )


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_cleared_composer_still_skips_the_empty_snapshot():
    values = _ownership()
    assert values["clearedInflight"] is True
    assert values["newerText"] is False


# ---------------------------------------------------------------------------
# Real-helper composition
# ---------------------------------------------------------------------------

_COMPOSED_DRIVER = r"""
const assert = require('node:assert/strict');
const fs = require('fs');
const [commandsPath, sessionsPath, scenario, mode] = process.argv.slice(-4);
const commandsSrc = fs.readFileSync(commandsPath, 'utf8');
const sessionsSrc = fs.readFileSync(sessionsPath, 'utf8');

function slice(src, start, end) {
  const i = src.indexOf(start);
  if (i < 0) throw new Error('slice start not found: ' + start);
  const j = src.indexOf(end, i);
  if (j < 0) throw new Error('slice end not found: ' + end);
  return src.slice(i, j);
}

function cutFunction(src, start) {
  const paren = src.indexOf('(', start);
  let pdepth = 0;
  let i = paren;
  for (; i < src.length; i++) {
    if (src[i] === '(') pdepth += 1;
    else if (src[i] === ')') { pdepth -= 1; if (pdepth === 0) { i += 1; break; } }
  }
  const brace = src.indexOf('{', i);
  let depth = 0;
  for (; brace >= 0 && i < src.length; i++) {
    if (src[i] === '{') depth += 1;
    else if (src[i] === '}') { depth -= 1; if (depth === 0) return src.slice(start, i + 1); }
  }
  throw new Error('function body not closed');
}

function extractFunction(src, name) {
  const start = src.indexOf('function ' + name + '(');
  if (start < 0) throw new Error(name + ' not found');
  return cutFunction(src, start);
}

function extractAsyncFunction(src, name) {
  const start = src.indexOf('async function ' + name + '(');
  if (start < 0) throw new Error(name + ' not found');
  return cutFunction(src, start);
}

// Real composer-draft machinery from sessions.js.
const sessionsCore = [
  slice(sessionsSrc, 'let _draftSaveTimer = null;', 'function _composerDraftFileSignature('),
  slice(sessionsSrc, 'function _composerDraftFileSignature(', 'function _profileMatchesActiveProfile('),
  slice(sessionsSrc, 'function _saveComposerDraft(', 'const SESSION_VIEWED_COUNTS_KEY'),
].join('\n');

// Real steer helpers from commands.js.
const steerSrc = [
  '_steerRestoreText',
  '_steerOwnedPayloadMatches',
  '_steerDraftIsRetiring',
  '_steerOwnsDepartingDraft',
  '_steerDraftRevision',
  '_steerClearVisibleOwned',
  '_steerRetireOwnedDraft',
].map((name) => extractFunction(commandsSrc, name)).join('\n')
  + '\n' + extractAsyncFunction(commandsSrc, '_steerPersistDraftForOwner');

const host = `
const localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
const window = {};
const NO_PROJECT_FILTER = '__none__';
let _activeProject = null;
let _sessionSourceFilter = 'all';
let _messagesTruncated = false;
let _oldestIdx = 0;
const S = { session: null, pendingFiles: [], messages: [], activeProfile: 'default' };
const inp = { value: '' };
const document = { getElementById: () => null, createElement: () => ({ children: [], appendChild() {}, style: {} }) };
function $(id) { return id === 'msg' ? inp : null; }
function t(k) { return k; }
function showToast() {}
function autoResize() {}
function renderTray() {}
function _steerOwnerIsCurrent(sid) { return !!(S.session && S.session.session_id === sid); }
const _steerUncertainBySid = new Map();
const _steerRetiringBySid = new Map();
const _steerAcceptedBySid = new Map();
const drafts = {};
let draftPosts = 0;
let held = null;
function applyDraft(body) {
  const cur = drafts[body.session_id] || { text: '', files: [] };
  const next = { ...cur, text: body.text, files: body.files };
  drafts[body.session_id] = next;
  return { ok: true, session_id: body.session_id, draft: next };
}
function api(path, opts) {
  if (path !== '/api/session/draft') throw new Error('unexpected ' + path);
  const body = JSON.parse((opts && opts.body) || '{}');
  draftPosts += 1;
  if (mode === 'reject') return Promise.reject(new Error('draft POST failed'));
  if (mode === 'hold-first' && draftPosts === 1) {
    return new Promise((resolve) => { held = () => resolve(applyDraft(body)); });
  }
  return Promise.resolve(applyDraft(body));
}
function releaseFirstPost() {
  if (!held) throw new Error('no held draft POST');
  const go = held;
  held = null;
  go();
}
`;

// Scenario bodies are stringified into the same eval scope as the slices so
// they can see S, api, the real helpers, and the private draft state.
async function revisionScenario() {
  S.session = { session_id: 'A', messages: [], composer_draft: {} };
  inp.value = 'hi';
  _noteComposerDraftPayload('A', 'hi', []);
  const persist = _steerPersistDraftForOwner('A', 'hi', false, []);
  // The user edits while the draft POST is still in flight, then undoes the
  // edit back to the same text. Both are newer drafts than the restore.
  const second = _saveComposerDraftNow('A', 'hi!', []);
  const third = _saveComposerDraftNow('A', 'hi', []);
  releaseFirstPost();
  const result = await persist;
  await second;
  await third;
  assert.equal(result.saved, true, 'restored payload was persisted');
  assert.equal(result.rev, 0, 'owned revision is the one captured before the POST settled');
  assert.equal(_composerDraftRevision('A'), 2, 'the edits are newer drafts');
  const owned = { text: 'hi', files: [], rev: result.rev, saved: result.saved };
  _steerUncertainBySid.set('A', new Set([{ text: 'hi', settled: true, owned }]));
  // A later leftover retires the owned revision only. The newer retype must
  // survive in both the visible composer and the stored draft.
  inp.value = 'hi';
  await _steerRetireOwnedDraft('A', owned);
  assert.equal(inp.value, 'hi', 'newer visible text survives retirement');
  assert.equal(drafts.A.text, 'hi', 'newer stored draft survives retirement');
  assert.equal(_steerDraftIsRetiring('A', 'hi', []), false);
  return { rev: result.rev, current: _composerDraftRevision('A') };
}

async function rejectedScenario() {
  S.session = { session_id: 'C', messages: [], composer_draft: {} };
  inp.value = 'hi';
  // The real restore path notes the payload before persisting it.
  _noteComposerDraftPayload('C', 'hi', []);
  const result = await _steerPersistDraftForOwner('C', 'hi', false, []);
  assert.equal(result.saved, false, 'a rejected async POST is not durable');
  assert.equal(result.rev, 0);
  const owned = { text: 'hi', files: [], rev: result.rev, saved: result.saved };
  _steerUncertainBySid.set('C', new Set([{ text: 'hi', settled: true, owned }]));
  assert.equal(_steerOwnsDepartingDraft('C', 'hi', []), false,
    'New Chat must save a payload whose persist failed');
  assert.equal(S.session.composer_draft && S.session.composer_draft.text, 'hi',
    'the failure handler kept the process-local fallback');
  return { saved: result.saved };
}

async function noEditScenario() {
  S.session = { session_id: 'D', messages: [], composer_draft: {} };
  inp.value = 'hi';
  const result = await _steerPersistDraftForOwner('D', 'hi', false, []);
  assert.equal(result.saved, true);
  const owned = { text: 'hi', files: [], rev: result.rev, saved: result.saved };
  _steerUncertainBySid.set('D', new Set([{ text: 'hi', settled: true, owned }]));
  assert.equal(_steerOwnsDepartingDraft('D', 'hi', []), true,
    'an unchanged durable owned draft is skipped by New Chat');
  await _steerRetireOwnedDraft('D', owned);
  assert.equal(drafts.D && drafts.D.text, '', 'retirement cleared the saved draft');
  assert.equal(inp.value, '', 'retirement cleared the visible composer');
  return {};
}

const scenarios = {
  revision: revisionScenario,
  rejected: rejectedScenario,
  'no-edit': noEditScenario,
};
const chosen = scenarios[scenario];
if (!chosen) throw new Error('unknown scenario ' + scenario);

const program = [sessionsCore, host, steerSrc, chosen.toString(), `
(async () => {
  const out = await ${chosen.name}();
  console.log(JSON.stringify(out || {}));
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
`].join('\n');

eval(program);
"""


def _run_composed(scenario, mode=""):
    with tempfile.NamedTemporaryFile(
        "w", suffix=".js", delete=False, encoding="utf-8"
    ) as handle:
        handle.write(_COMPOSED_DRIVER)
        path = handle.name
    try:
        result = subprocess.run(
            [NODE, path, str(COMMANDS_JS), str(SESSIONS_JS), scenario, mode],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    finally:
        Path(path).unlink(missing_ok=True)
    if result.returncode != 0:
        raise RuntimeError(
            f"node composed driver failed ({scenario}/{mode or 'ok'}):\n"
            f"STDOUT={result.stdout}\nSTDERR={result.stderr}"
        )
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_restored_payload_keeps_its_persisted_revision_across_the_await():
    out = _run_composed("revision", mode="hold-first")
    assert out == {"rev": 0, "current": 2}


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_rejected_async_draft_post_is_not_durable():
    out = _run_composed("rejected", mode="reject")
    assert out == {"saved": False}


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_no_edit_owned_payload_is_skipped_then_retired():
    assert _run_composed("no-edit") == {}


def test_restore_persists_the_draft_before_recording_ownership():
    """The restore path must await the draft POST, not just note the payload.

    Pins the ordering inside ``_trySteer``'s failure path: the persist call
    comes before ``inflight.owned`` is recorded, and it runs for the visible
    composer restore (the branch that only used ``_noteComposerDraftPayload``
    before the fix). The owned entry must also carry the persist helper's own
    revision, never a live revision re-read after the await.
    """
    src = COMMANDS_JS.read_text(encoding="utf-8")
    restore = src[src.index("const restoreText=_steerRestoreText(") :]
    restore = restore[: restore.index("if(uncertain){")]
    persist_at = restore.find("restoredPersist=await _steerPersistDraftForOwner(")
    note_at = restore.find("_noteComposerDraftPayload(ownerSid,restoreText,pendingFilesSnapshot)")
    assert persist_at != -1, (
        "the steer restore path must await _steerPersistDraftForOwner so the "
        "restored text survives a New Chat that cancels the autosave debounce"
    )
    assert note_at < persist_at, (
        "the in-memory note must not be mistaken for a saved draft: persist "
        "after updating the composer"
    )
    body = src[src.index("if(uncertain){"):]
    start = body.index("inflight.owned=restored?")
    end = body.index(";", start) + 1
    assignment = body[start:end]
    assert "saved:ownedSaved" in assignment, (
        "the owned entry must record whether the persist actually succeeded so "
        "_steerOwnsDepartingDraft can skip only durable payloads"
    )
    assert "rev:ownedRev" in assignment, (
        "the owned entry must carry the persist helper's own revision"
    )
    assert "_steerDraftRevision(" not in assignment, (
        "the owned entry must not re-read the live revision after the persist "
        "await: an edit during the POST is a newer draft the old steer does not own"
    )
