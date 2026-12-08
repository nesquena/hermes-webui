"""#9552 follow-up: a restored steer draft must be persisted, not just remembered.

Greptile P1 on the departing-save fix: when an uncertain steer restores the
composer, New Chat's departing save is deliberately skipped for a payload the
steer owns. Matching ``entry.owned`` proves ownership, not durability — if the
restore only updated the textarea and the in-memory note, a keystroke in the new
chat cancels the shared autosave debounce and the restored text is gone.

Coverage:
1. Behaviour of ``_steerOwnsDepartingDraft``: an owned payload that never
   reached the draft store (``owned.saved === false``) must NOT be skipped, so
   the departing save writes it normally.
2. Source contract in ``_trySteer``: the restore path awaits the draft persist
   before it records ``inflight.owned``.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMMANDS_JS = ROOT / "static" / "commands.js"
NODE = shutil.which("node")

_DRIVER = r"""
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
let _rev = args.rev;

function _composerDraftPayloadSignature(text, files) {
  return JSON.stringify({ text: String(text || ''), files: (files || []).map(String) });
}
function _composerDraftRevision() { return _rev; }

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
// In-flight steer that cleared the composer: still skip the empty snapshot.
_steerUncertainBySid.set('inflight', new Set([{ text: 'gone', files: [], settled: false }]));
out.clearedInflight = result('inflight', '', []);
// Newer user text while a steer is in flight: save it normally.
out.newerText = result('inflight', 'newer text', []);
console.log(JSON.stringify(out));
"""


def _ownership():
    result = subprocess.run(
        [NODE, "-e", _DRIVER, str(COMMANDS_JS), json.dumps({"rev": 1})],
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
def test_owned_payload_that_never_reached_the_store_is_saved_normally():
    assert _ownership()["unsavedOwned"] is False


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_cleared_composer_still_skips_the_empty_snapshot():
    values = _ownership()
    assert values["clearedInflight"] is True
    assert values["newerText"] is False


def test_restore_persists_the_draft_before_recording_ownership():
    """The restore path must await the draft POST, not just note the payload.

    Pins the ordering inside ``_trySteer``'s failure path: the persist call
    comes before ``inflight.owned`` is recorded, and it runs for the visible
    composer restore (the branch that only used ``_noteComposerDraftPayload``
    before the fix).
    """
    src = COMMANDS_JS.read_text(encoding="utf-8")
    restore = src[src.index("const restoreText=_steerRestoreText(") :]
    restore = restore[: restore.index("if(uncertain){")]
    persist_at = restore.find("restoredSaved=await _steerPersistDraftForOwner(")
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
    owned_at = body.index("inflight.owned=restored?")
    assert persist_at < len(restore), "sanity: persist call extracted"
    assert "saved:restoredSaved!==false" in body[: body.index(";", owned_at) + 1], (
        "the owned entry must record whether the persist succeeded so "
        "_steerOwnsDepartingDraft can skip only durable payloads"
    )
