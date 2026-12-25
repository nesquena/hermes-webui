"""#9731: edit and regenerate must not download the whole transcript first.

Both awaited ``msg_limit=all`` before sending anything, so on a long session a
slow or cut-off download meant the action was never sent.
"""

import json
import shutil
import subprocess
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from tests.js_source_extract import extract_function

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")
SID = "bounded9731"


# ── server ──


class _Handler:
    def __init__(self, body=b""):
        self.status = None
        self.rfile = BytesIO(body)
        self.wfile = BytesIO()
        self.headers = {"Content-Length": str(len(body))}

    def send_response(self, status):
        self.status = status

    def send_header(self, *_args):
        pass

    def end_headers(self):
        pass

    def json(self):
        return json.loads(self.wfile.getvalue())


def _exchange(turn, assistant_rows=1):
    rows = [{"role": "user", "content": f"prompt {turn}"}]
    rows += [{"role": "assistant", "content": f"answer {turn}.{i}"} for i in range(assistant_rows)]
    return rows


@pytest.fixture
def make_session(monkeypatch, tmp_path):
    import api.models as models
    from api import routes

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", sessions)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", sessions / "_index.json")
    monkeypatch.setattr(routes, "_check_csrf", lambda _handler: True)
    monkeypatch.setattr(routes, "get_state_db_session_messages", lambda *_a, **_k: [])
    monkeypatch.setattr(models, "get_state_db_session_messages", lambda *_a, **_k: [])
    models.SESSIONS.clear()

    def make(rows, **fields):
        rows = [dict(row, timestamp=float(i + 1)) for i, row in enumerate(rows)]
        session = models.Session(session_id=SID, messages=rows, context_messages=list(rows), **fields)
        session.save()
        return session

    yield make
    models.SESSIONS.clear()


def _get(params):
    from api import routes

    handler = _Handler()
    routes.handle_get(handler, urlparse(f"/api/session?session_id={SID}&messages=1&resolve_model=0&{params}"))
    assert handler.status == 200
    return handler.json()["session"]


LONG = [row for turn in range(50) for row in _exchange(turn)]


def test_windowed_load_mints_the_same_revision_as_the_full_load(make_session):
    make_session(LONG)
    full = _get("msg_limit=all")
    window = _get("msg_limit=30&regeneration=1")
    assert window["_messages_truncated"] is True
    assert len(window["messages"]) == 30
    assert window["_messages_offset"] == 70
    assert full["regeneration_revision"]
    assert window["regeneration_revision"] == full["regeneration_revision"]


def test_window_without_the_flag_or_for_an_older_page_has_no_revision(make_session):
    make_session(LONG)
    assert "regeneration_revision" not in _get("msg_limit=30")
    assert "regeneration_revision" not in _get("msg_limit=30&msg_before=60&regeneration=1")


def test_window_that_starts_inside_the_final_turn_has_no_revision(make_session):
    make_session(LONG + _exchange("long", assistant_rows=40))
    assert "regeneration_revision" not in _get("msg_limit=30&regeneration=1")
    assert _get("msg_limit=60&regeneration=1")["regeneration_revision"]


def test_flag_does_not_bypass_the_read_only_gate(make_session):
    make_session(LONG, read_only=True)
    assert "regeneration_revision" not in _get("msg_limit=30&regeneration=1")


@pytest.mark.parametrize("extra, has_messages", [({}, True), ({"include_messages": False}, False)])
def test_truncate_can_leave_the_transcript_out_of_the_response(make_session, extra, has_messages):
    import api.models as models
    from api import routes

    make_session(LONG)
    handler = _Handler(json.dumps({"session_id": SID, "keep_count": 98, **extra}).encode())
    routes.handle_post(handler, SimpleNamespace(path="/api/session/truncate"))
    payload = handler.json()
    assert payload["ok"] is True
    assert ("messages" in payload["session"]) is has_messages
    models.SESSIONS.clear()
    assert len(models.Session.load(SID).messages) == 98


# ── browser ──


def _node(script):
    done = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _sources(*names):
    out = []
    for name in names:
        for file in ("sessions.js", "ui.js"):
            source = (ROOT / "static" / file).read_text(encoding="utf-8")
            if f"async function {name}(" in source:
                out.append(extract_function(source, name, "async function"))
    assert len(out) == len(names)
    return "\n".join(out)


# 100 rows on the server, the last 30 loaded. ``finalTurn`` is the length of the last turn.
_HARNESS = r"""
const window = {}, calls = [], statuses = [];
let _messagesTruncated = true, _oldestIdx = 70, _loadingOlder = false, _submitEditInFlight = false;
let _msgLimitMax = 500, _loadingSessionId = null;
const _INITIAL_MSG_LIMIT = 30;
let finalTurn = 2;
let rows = [];
const S = {session: {session_id: 's1'}, busy: false, messages: []};
function reset(turn) {
  finalTurn = turn; calls.length = statuses.length = 0;
  rows = Array.from({length: 100}, (_, i) => ({role: i < 100 - turn ? (i % 2 ? 'assistant' : 'user') : (i === 100 - turn ? 'user' : 'assistant'), content: String(i)}));
  _messagesTruncated = true; _oldestIdx = 70; S.messages = rows.slice(70); delete S.session.regeneration_revision;
}
const composer = {value: ''};
const $ = () => composer, t = (k) => k, setStatus = (m) => statuses.push(m);
function renderMessages() {} function _bumpMessagesGeneration() {} function _syncToolCallsForLoadedMessages() {}
function _deliberateSessionModelPick() { return null; } function _reArmRecoveryPick() {}
async function send() { calls.push({send: composer.value, kept: S.messages.map(m => m.content)}); }
async function startRegeneration(sid, revision) { calls.push({regenerate: revision}); }
async function api(path, options) {
  if (options && options.body) { calls.push({path, body: JSON.parse(options.body)}); if (duringPost) duringPost(); return {ok: true}; }
  const limit = path.split('msg_limit=')[1];
  calls.push({get: limit});
  const n = limit === 'all' ? 100 : Math.min(100, parseInt(limit, 10));
  const complete = n >= finalTurn;
  return {session: {session_id: 's1', message_count: 100, messages: rows.slice(100 - n), _messages_truncated: n < 100,
    _messages_offset: 100 - n, ...(complete ? {regeneration_revision: 'rev'} : {})}};
}
let duringPost = null;
SOURCES
const click = (i) => ({closest: () => ({dataset: {msgIdx: String(i)}})});
(async () => { const out = {}; BODY; process.stdout.write(JSON.stringify(out)); })().catch(e => { console.error(e); process.exitCode = 1; });
"""


def _run(body):
    sources = _sources(
        "_ensureAllMessagesLoaded", "_ensureRegenerationWindowLoaded", "submitEdit", "regenerateResponse"
    )
    return _node(_HARNESS.replace("SOURCES", sources).replace("BODY", body))


@needs_node
def test_edit_sends_without_loading_history_and_keeps_the_window_head():
    out = _run("reset(2); await submitEdit(28, 'edited'); out.calls = calls; out.oldest = _oldestIdx;")
    assert out["calls"] == [
        {
            "path": "/api/session/truncate",
            "body": {"session_id": "s1", "keep_count": 98, "include_messages": False},
        },
        {"send": "edited", "kept": [str(i) for i in range(70, 98)]},
    ]
    assert out["oldest"] == 70


@needs_node
def test_edit_keeps_the_right_rows_when_older_ones_arrive_during_the_request():
    out = _run(
        "reset(2); duringPost = () => { S.messages = rows.slice(40); _oldestIdx = 40; };"
        "await submitEdit(28, 'edited'); out.calls = calls;"
    )
    assert out["calls"][0]["body"]["keep_count"] == 98
    assert out["calls"][1]["kept"] == [str(i) for i in range(40, 98)]


@needs_node
def test_edit_waits_for_a_history_load_already_in_flight():
    out = _run(
        "reset(2); _loadingOlder = true; const done = submitEdit(28, 'edited');"
        "await new Promise(r => setTimeout(r, 40)); out.early = calls.length;"
        "S.messages = rows.slice(); _oldestIdx = 0; _loadingOlder = false; await done; out.calls = calls;"
    )
    assert out["early"] == 0
    assert out["calls"][0]["body"]["keep_count"] == 98
    assert out["calls"][1]["kept"] == [str(i) for i in range(98)]


@needs_node
def test_regenerate_uses_one_window_load():
    out = _run("reset(2); await regenerateResponse(click(29)); Object.assign(out, {calls, statuses, oldest: _oldestIdx});")
    assert out == {"calls": [{"get": "30&regeneration=1"}, {"regenerate": "rev"}], "statuses": [], "oldest": 70}


@needs_node
def test_regenerate_widens_the_window_for_a_turn_longer_than_it():
    out = _run("reset(45); await regenerateResponse(click(29)); Object.assign(out, {calls, statuses});")
    assert out["calls"] == [{"get": "30&regeneration=1"}, {"get": "500&regeneration=1"}, {"regenerate": "rev"}]
    assert out["statuses"] == []


@needs_node
def test_regenerate_falls_back_to_the_full_load_past_the_window_ceiling():
    out = _run("reset(80); _msgLimitMax = 50; await regenerateResponse(click(29)); Object.assign(out, {calls, statuses});")
    assert [c.get("get") for c in out["calls"][:3]] == ["30&regeneration=1", "50&regeneration=1", "all"]
    assert out["calls"][3] == {"regenerate": "rev"}


@needs_node
def test_regenerate_still_refuses_a_row_that_is_not_the_latest_response():
    out = _run("reset(2); await regenerateResponse(click(27)); Object.assign(out, {calls, statuses});")
    assert out["calls"] == [{"get": "30&regeneration=1"}]
    assert out["statuses"] == ["regen_failed"]
