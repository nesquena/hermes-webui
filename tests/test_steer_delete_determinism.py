"""Deterministic steer-delete behaviour driven against the ACTUAL commands.js.

The steer delete must be deterministic: once the user deletes a pending steer it
must stay gone — removed from the composer (pending list), removed from the
transcript (S.messages), never resurrected by the late acceptance callback, and
never resurrected when the done event or a session reload repopulates S.messages
from the backend.  The deletion is persisted in the database (the session
sidecar, via /api/session/delete-steer) so it survives reloads and syncs across
machines; the UI re-seeds its tombstone set from session.deleted_steers.

This drives the real JS functions extracted from static/commands.js via node, so
the assertions exercise the live implementation rather than a Python mirror that
can drift (the drift this catches: PR #1073 commits 94d63d0 / 04e7b53).
"""
import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import node_config

REPO_ROOT = Path(__file__).parent.parent.resolve()
COMMANDS_JS_PATH = REPO_ROOT / "static" / "commands.js"

NODE, NODE_AVAILABLE = node_config()

pytestmark = pytest.mark.skipif(not NODE_AVAILABLE, reason="node not on PATH")

_DRIVER_SRC = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');

global.window = {};
global.document = { getElementById: () => ({ focus() {} }), addEventListener: () => {} };
global.S = { messages: [], session: { session_id: 'sess1' } };
global.fetchCalls = [];
global.fetch = (url, opts) => {
  global.fetchCalls.push({ url, body: opts && opts.body });
  // The server records the deletion in session.deleted_steers and echoes it back.
  return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, removed: 1, deleted_steers: global.deletedSteerId ? ['sess1:'+global.deletedSteerId] : [] }) });
};
// _removePendingSteerById guards on window.fetch but calls the bare fetch().
global.window.fetch = global.fetch;
// P1 fix (#9): the delete POST now goes through the global api() helper rather
// than the bare fetch(), so it resolves against document.baseURI and reaches the
// handler under a subpath mount. api() resolves to the PARSED body (not a
// Response with .json()), so the stub returns the JSON object directly.
global.apiCalls = [];
global.api = (url, opts) => {
  global.apiCalls.push({ url, method: opts && opts.method, body: opts && opts.body });
  return Promise.resolve({ ok: true, removed: 1, deleted_steers: global.deletedSteerId ? ['sess1:'+global.deletedSteerId] : [] });
};
global.window.api = global.api;
let renderCount = 0;
global.renderMessages = () => { renderCount++; };
global._stripSteerOobWrapper = (t) => String(t || '').replace(/^\[OUT-OF-BAND USER MESSAGE[^\]]*\]\s*/i, '').trim();
global._steerSegCount = () => 0;
global._currentSessionId = () => 'sess1';
global._currentStreamId = () => 'stream1';
global._setupSteerResponseWatch = () => {};
global._renderPendingSteerArea = () => {};
global._steerDeletedTombstones = new Map();

function extractFn(marker) {
  const start = src.indexOf(marker);
  if (start < 0) throw new Error('NOT FOUND: ' + marker);
  let i = src.indexOf('{', start);
  if (i < 0) throw new Error('no opening brace for ' + marker);
  let depth = 1; i++;
  while (depth > 0 && i < src.length) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') depth--;
    i++;
  }
  return src.slice(start, i);
}

eval([
  extractFn('function _steerCompositeKey'),
  extractFn('function _newSteerId'),
  extractFn('function _steerPendingList'),
  extractFn('function _seedSteerTombstonesFromSession'),
  extractFn('function _showSteerIndicator'),
  extractFn('function _markSteerDelivered'),
  extractFn('function _removeSteerFromStreamMessages'),
  extractFn('function _removePendingSteerById'),
  extractFn('window._applySteerDeleteFilter=function'),
].join('\n'));

(async () => {
const out = {};
// 1. optimistic send adds the pending steer
_showSteerIndicator('steer 1', {sessionId:'sess1'});
out.pendingAfterSend = _steerPendingList().map(s => s.text);
const id = _steerPendingList()[0].id;
global.deletedSteerId = id;
out.pendingSteerId = id;
// 2. backend persists the steer into the transcript
S.messages.push({ role: 'user', display_kind: 'steer', content: '[OUT-OF-BAND USER MESSAGE] steer 1', session_id: 'sess1', steer_id: id });
S.messages.push({ role: 'assistant', content: 'working on it' });
out.userRowsAfterPersist = S.messages.filter(m => m.role === 'user').length;
// 3. user deletes while the POST is still in flight
_removePendingSteerById(id, 'sess1');
out.pendingAfterDelete = _steerPendingList().map(s => s.text);
out.tombstonesAfterDelete = Array.from(_steerDeletedTombstones.keys());
out.userRowsAfterDelete = S.messages.filter(m => m.role === 'user').length;
// 4. late acceptance must NOT resurrect the deleted steer
_markSteerDelivered('sess1', id);
out.pendingAfterAcceptance = _steerPendingList().map(s => s.text);
// 5. done-event repopulation re-appends the persisted row; the filter must drop it
S.messages.push({ role: 'user', display_kind: 'steer', content: '[OUT-OF-BAND USER MESSAGE] steer 1', session_id: 'sess1', steer_id: id });
out.userRowsAfterRepopulate = S.messages.filter(m => m.role === 'user').length;
window._applySteerDeleteFilter();
out.userRowsAfterFilter = S.messages.filter(m => m.role === 'user').length;
// 6. the delete was persisted to the database via /api/session/delete-steer
await new Promise(r => setTimeout(r, 10)); // let the api() .then chain settle
out.deleteSteerApiCalls = apiCalls.map(c => ({ url: c.url, method: c.method, body: JSON.parse(c.body) }));
// 7. page reload: tombstone map cleared, re-seeded from the DB record
_steerDeletedTombstones.clear();
S.session = { session_id: 'sess1', deleted_steers: ['sess1:'+id] };
_seedSteerTombstonesFromSession();
out.tombstonesAfterReload = Array.from(_steerDeletedTombstones.keys());
out.renderCount = renderCount;
process.stdout.write(JSON.stringify(out));
})();
"""


@pytest.fixture(scope="module")
def driver_path(tmp_path_factory):
    p = tmp_path_factory.mktemp("steer_delete_driver") / "driver.js"
    p.write_text(_DRIVER_SRC, encoding="utf-8")
    return str(p)


def _run(driver_path):
    result = subprocess.run(
        [NODE, driver_path, str(COMMANDS_JS_PATH)],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f"node driver failed: {result.stderr}")
    return json.loads(result.stdout)


class TestSteerDeleteDeterminism:
    def test_send_adds_pending_steer(self, driver_path):
        out = _run(driver_path)
        assert out["pendingAfterSend"] == ["steer 1"], out

    def test_persist_adds_one_user_row(self, driver_path):
        out = _run(driver_path)
        assert out["userRowsAfterPersist"] == 1, out

    def test_delete_removes_from_composer(self, driver_path):
        out = _run(driver_path)
        assert out["pendingAfterDelete"] == [], out

    def test_delete_tombstones_the_key(self, driver_path):
        out = _run(driver_path)
        # Deletion has exactly one session-scoped identity key.  A same-text
        # attempt with another ID cannot be hidden by this tombstone.
        assert set(out["tombstonesAfterDelete"]) == {f"sess1:{out['pendingSteerId']}"}, out

    def test_delete_removes_from_transcript(self, driver_path):
        out = _run(driver_path)
        assert out["userRowsAfterDelete"] == 0, out

    def test_late_acceptance_does_not_resurrect(self, driver_path):
        out = _run(driver_path)
        assert out["pendingAfterAcceptance"] == [], out

    def test_repopulation_then_filter_removes_resurrected_row(self, driver_path):
        out = _run(driver_path)
        assert out["userRowsAfterRepopulate"] == 1, out
        assert out["userRowsAfterFilter"] == 0, out

    def test_delete_posts_to_database_endpoint(self, driver_path):
        out = _run(driver_path)
        calls = out["deleteSteerApiCalls"]
        assert len(calls) == 1, out
        assert calls[0]["url"] == "/api/session/delete-steer", out
        body = calls[0]["body"]
        assert body["session_id"] == "sess1", out
        assert body["steer_id"] == out["pendingSteerId"], out
        assert set(body) == {"session_id", "steer_id"}, out

    def test_tombstone_survives_reload(self, driver_path):
        # After a reload only the database's dual session:steer_id record is
        # re-seeded; legacy normalized-text records are not identity inputs.
        out = _run(driver_path)
        assert out["tombstonesAfterReload"] == [f"sess1:{out['pendingSteerId']}"], out