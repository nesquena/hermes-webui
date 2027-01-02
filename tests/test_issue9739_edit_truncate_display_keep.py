"""#9739: an edit's keep_count indexes the transcript GET /api/session shows.

submitEdit computes ``keep_count`` as a position in the merged list that
``GET /api/session?msg_limit=all`` returns (sidecar + state.db rows + the
pre_compression_snapshot parent stitch). ``POST /api/session/truncate`` used to
apply it to the sidecar's own ``session.messages``, so when the two lists
differed the edit cut a different row than the one the user edited:

* shape A: a state.db-only user row before the edited prompt made the cut land
  one row late, so the original prompt survived next to the edited one;
* shape B: in a compressed continuation the cut rows came back from the
  snapshot parent on the next GET, and an edit on such a row cut nothing.

These tests drive the real ``routes.handle_get`` / ``routes.handle_post``. Only
CSRF, the request body and the response capture are stubbed; the session
directory and a minimal state.db live under ``tmp_path``. All data is synthetic.
"""

import copy
import json
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path
from urllib.parse import urlparse

import pytest

import api.config as config
import api.models as models
import api.routes as routes

REPO = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


def _row(role, content, ts):
    return {"role": role, "content": content, "timestamp": float(ts)}


class _FakeHandler:
    def __init__(self, path, command="GET"):
        self.path = path
        self.command = command
        self.headers = {"Content-Type": "application/json", "Content-Length": "0", "Host": "127.0.0.1"}
        self.client_address = ("127.0.0.1", 50000)

    def send_response(self, *_a):
        pass

    def send_header(self, *_a):
        pass

    def end_headers(self):
        pass


class _Env:
    def __init__(self, session_dir, db_path, captured, body):
        self.session_dir = session_dir
        self.db_path = db_path
        self.captured = captured
        self.body = body
        self.sids = []

    def sidecar(self, sid, messages, **extra):
        self.sids.append(sid)
        session = models.Session(
            session_id=sid, title=f"t {sid}", model="test/mock-model",
            messages=copy.deepcopy(messages), context_messages=copy.deepcopy(messages), **extra,
        )
        session.save()
        self.drop(sid)

    def state_db(self, sid, rows):
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, source TEXT, parent_session_id TEXT, started_at REAL,
                ended_at REAL, end_reason TEXT, title TEXT, message_count INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
                content TEXT, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL,
                active INTEGER DEFAULT 1);
            """
        )
        con.execute("INSERT INTO sessions (id, source, started_at, message_count) VALUES (?,?,?,?)",
                    (sid, "webui", rows[0]["timestamp"], len(rows)))
        for r in rows:
            con.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
                        (sid, r["role"], r["content"], r["timestamp"]))
        con.commit()
        con.close()

    def drop(self, sid):
        with models.LOCK:
            models.SESSIONS.pop(sid, None)

    def display(self, sid):
        url = f"/api/session?session_id={sid}&messages=1&resolve_model=0&msg_limit=all"
        routes.handle_get(_FakeHandler(url), urlparse(url))
        assert "ok" in self.captured, self.captured
        # Same filter as sessions.js: (data.session.messages || []).filter(m => m && m.role)
        return [m for m in self.captured["ok"]["session"]["messages"] if m and m.get("role")]

    def truncate(self, sid, keep, target=None):
        self.body.clear()
        self.body.update({"session_id": sid, "keep_count": keep})
        if target is not None:
            self.body["target_message"] = target
        routes.handle_post(_FakeHandler("/api/session/truncate", "POST"), urlparse("/api/session/truncate"))
        return dict(self.captured)

    def saved(self, sid):
        return json.loads((self.session_dir / f"{sid}.json").read_text(encoding="utf-8"))


@pytest.fixture
def env(monkeypatch, tmp_path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    for module in (config, models, routes):
        monkeypatch.setattr(module, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    db_path = tmp_path / "state.db"
    monkeypatch.setattr(models, "_active_state_db_path", lambda: db_path)
    monkeypatch.setattr(models, "_agent_state_db_path",
                        lambda *, profile=None: db_path if db_path.exists() else None)
    monkeypatch.setattr(config, "_evict_session_agent", lambda *_a, **_k: None)
    monkeypatch.setattr(routes, "_check_csrf", lambda _h: True)
    captured, body = {}, {}

    def _j(_h, obj, *a, **k):
        captured.clear()
        captured.update(ok=obj, status=k.get("status", a[0] if a else 200))
        return True

    def _bad(_h, msg, status=400):
        captured.clear()
        captured.update(error=msg, status=status)
        return True

    monkeypatch.setattr(routes, "j", _j)
    monkeypatch.setattr(routes, "bad", _bad)
    monkeypatch.setattr(routes, "read_body", lambda _h: dict(body))
    routes._lineage_display_cache.clear()
    e = _Env(session_dir, db_path, captured, body)
    yield e
    for sid in e.sids:
        e.drop(sid)
    routes._lineage_display_cache.clear()


def _texts(rows):
    return [m.get("content") for m in rows]


def _target(row):
    """The identity submitEdit sends for the edited row."""
    return {
        "role": row["role"],
        "timestamp": row.get("timestamp"),
        "message_id": row.get("message_id") or row.get("id"),
        "content": row["content"] if isinstance(row.get("content"), str) else None,
    }


# ── shape A: a state.db-only user row before the edited prompt ────────────────

SID_A = "issue9739_shape_a"
SIDECAR_A = [_row("user", "Q1", 1000), _row("assistant", "A1", 1001),
             _row("user", "Q3", 3000), _row("assistant", "A3", 3001)]
STATE_A = [_row("user", "Q1", 1000), _row("assistant", "A1", 1001),
           _row("user", "Q2", 2000), _row("assistant", "A2", 2001),
           _row("user", "Q3", 3000), _row("assistant", "A3", 3001)]


def _shape_a(env):
    env.sidecar(SID_A, SIDECAR_A)
    env.state_db(SID_A, STATE_A)
    shown = env.display(SID_A)
    assert _texts(shown) == ["Q1", "A1", "Q2", "Q3", "A3"], "precondition: GET shows the state.db-only Q2"
    return shown


def test_shape_a_edit_cuts_the_displayed_row_not_one_late(env):
    shown = _shape_a(env)
    keep = _texts(shown).index("Q3")  # what submitEdit sends for an edit of Q3
    assert env.truncate(SID_A, keep, _target(shown[keep]))["status"] == 200

    # The sidecar now holds exactly what the user saw before the edited row.
    assert _texts(env.saved(SID_A)["messages"]) == ["Q1", "A1", "Q2"]
    assert _texts(env.display(SID_A)) == ["Q1", "A1", "Q2"]
    env.drop(SID_A)
    assert _texts(env.display(SID_A)) == ["Q1", "A1", "Q2"]
    # The original prompt does not reach the model next to the edited one.
    loaded = models.Session.load(SID_A)
    context = models.reconciled_state_db_messages_for_session(loaded, prefer_context=True)
    assert "Q3" not in _texts(context)
    assert "Q3" not in _texts(loaded.context_messages)


def test_a_request_without_target_identity_keeps_the_positional_sidecar_cut(env):
    """A page from before #9739 sends no target_message: its keep_count is cut exactly as before."""
    shown = _shape_a(env)
    keep = _texts(shown).index("Q3")
    assert env.truncate(SID_A, keep)["status"] == 200
    assert env.saved(SID_A)["messages"] == SIDECAR_A[:keep]


def test_a_masked_secret_in_the_edited_prompt_still_matches(env):
    """GET and `done` mask credentials, so the browser's target text is the masked form."""
    key = "sk-" + "proj-" + "A1b2C3d4" * 6  # synthetic, built at run time
    sidecar = copy.deepcopy(SIDECAR_A)
    state = copy.deepcopy(STATE_A)
    for rows in (sidecar, state):
        rows[-2]["content"] = f"Q3 uses {key} for the call"
    env.sidecar(SID_A, sidecar)
    env.state_db(SID_A, state)
    shown = env.display(SID_A)
    keep = 3
    assert shown[keep]["role"] == "user" and key not in shown[keep]["content"], "precondition: GET masks the key"
    assert env.truncate(SID_A, keep, _target(shown[keep]))["status"] == 200
    assert _texts(env.saved(SID_A)["messages"]) == ["Q1", "A1", "Q2"]


def test_a_target_without_a_timestamp_matches_on_its_text(env):
    shown = _shape_a(env)
    keep = _texts(shown).index("Q3")
    target = dict(_target(shown[keep]), timestamp=None)
    assert env.truncate(SID_A, keep, target)["status"] == 200
    assert _texts(env.saved(SID_A)["messages"]) == ["Q1", "A1", "Q2"]


def test_tool_cards_move_with_their_rows_when_display_rows_replace_the_sidecar(env):
    sid = "issue9739_tool_cards"
    sidecar = [_row("user", "Q1", 1000), _row("assistant", "A1", 1001),
               _row("user", "Q3", 3000), _row("assistant", "A3", 3001),
               _row("user", "Q4", 4000), _row("assistant", "A4", 4001)]
    state = sidecar[:2] + [_row("user", "Q2", 2000), _row("assistant", "A2", 2001)] + sidecar[2:]
    cards = [{"name": "terminal", "tid": "t-a3", "assistant_msg_idx": 3},
             {"name": "terminal", "tid": "t-a4", "assistant_msg_idx": 5}]
    env.sidecar(sid, sidecar, tool_calls=copy.deepcopy(cards))
    env.state_db(sid, state)
    shown = env.display(sid)
    assert _texts(shown) == ["Q1", "A1", "Q2", "Q3", "A3", "Q4", "A4"]
    keep = _texts(shown).index("Q4")
    assert env.truncate(sid, keep, _target(shown[keep]))["status"] == 200
    saved = env.saved(sid)
    assert _texts(saved["messages"]) == ["Q1", "A1", "Q2", "Q3", "A3"]
    owners = {c["tid"]: c["assistant_msg_idx"] for c in saved["tool_calls"]}
    assert saved["messages"][owners["t-a3"]]["content"] == "A3"  # still on its own row, not on Q3
    assert owners["t-a4"] >= len(saved["messages"])  # its row was cut: past the end, as after a plain cut


def _card_rows(env, sid):
    """GET's tid -> owner row text for the cards it places, plus any it shows unplaced."""
    env.display(sid)
    session = env.captured["ok"]["session"]
    placed, unplaced = {}, set()
    for card in session["tool_calls"]:
        idx = card.get("assistant_msg_idx")
        if type(idx) is int and 0 <= idx < len(session["messages"]):
            placed[card["tid"]] = session["messages"][idx]["content"]
        else:
            unplaced.add(card["tid"])
    return placed, unplaced


def test_tool_cards_keep_their_owner_when_a_cumulative_continuation_is_cut_on_display_rows(env):
    # The continuation shape this fix still cuts on display rows:
    # the child's saved rows start with its snapshot parent's (what compression writes
    # today) and state.db holds a row the saved file lacks, so the kept display rows
    # replace the sidecar. Each card must stay on its own row (A3's card must not slide
    # onto the cancelled marker) and the card of a cut row must point past the end, so GET
    # hides it. The own-turns form of this fixture (child rows without the parent's) now
    # takes the legacy positional cut: see test_an_own_turns_continuation_takes_the_legacy_positional_cut.
    parent_sid, child_sid = "issue9739_f2_parent", "issue9739_f2_child"
    parent = [_row("user", "U1", 1000), _row("assistant", "A1", 1001),
              _row("user", "U2", 2000), _row("assistant", "A2", 2001)]
    a3 = dict(_row("assistant", "A3 partial", 3001), _partial=True)
    cancelled = dict(_row("assistant", "Task cancelled.", 3002), _error=True,
                     provider_details="Task cancelled.", provider_details_label="Cancellation details")
    own = [_row("user", "U3", 3000), a3, cancelled, _row("user", "U4", 4000), _row("assistant", "A4", 4001)]
    cards = [{"name": "terminal", "tid": "t-a1", "assistant_msg_idx": 1},
             {"name": "terminal", "tid": "t-a3", "assistant_msg_idx": 5},
             {"name": "terminal", "tid": "t-a4", "assistant_msg_idx": 8}]
    env.sidecar(parent_sid, parent, pre_compression_snapshot=True)
    env.sidecar(child_sid, parent + own, parent_session_id=parent_sid, tool_calls=copy.deepcopy(cards))
    env.state_db(child_sid, [_row("user", "X", 2500), _row("user", "U3", 3000),
                             _row("user", "U4", 4000), _row("assistant", "A4", 4001)])
    shown = env.display(child_sid)
    assert _texts(shown) == ["U1", "A1", "U2", "A2", "X", "U3", "A3 partial", "Task cancelled.", "U4", "A4"]
    assert _card_rows(env, child_sid) == ({"t-a1": "A1", "t-a3": "A3 partial", "t-a4": "A4"}, set())
    keep = _texts(shown).index("U4")
    assert env.truncate(child_sid, keep, _target(shown[keep]))["status"] == 200
    saved = env.saved(child_sid)
    assert _texts(saved["messages"]) == _texts(shown)[:keep]
    owners = {c["tid"]: c["assistant_msg_idx"] for c in saved["tool_calls"]}
    assert saved["messages"][owners["t-a1"]]["content"] == "A1"
    assert saved["messages"][owners["t-a3"]]["content"] == "A3 partial"  # moved with X in front of it
    assert owners["t-a4"] >= len(saved["messages"])  # its row was cut: past the end
    assert saved["parent_session_id"] == parent_sid  # the parent's rows are all kept
    assert _card_rows(env, child_sid) == ({"t-a1": "A1", "t-a3": "A3 partial"}, set())  # GET hides the cut card
    env.drop(child_sid)
    assert _texts(env.display(child_sid)) == _texts(shown)[:keep]
    assert _card_rows(env, child_sid) == ({"t-a1": "A1", "t-a3": "A3 partial"}, set())


def test_target_identity_for_another_row_cuts_nothing(env):
    shown = _shape_a(env)
    before = (env.session_dir / f"{SID_A}.json").read_bytes()
    keep = _texts(shown).index("Q3")
    wrong = _target(shown[_texts(shown).index("Q2")])
    result = env.truncate(SID_A, keep, wrong)
    assert result["status"] == 409
    assert (env.session_dir / f"{SID_A}.json").read_bytes() == before
    live = models.SESSIONS.get(SID_A)
    assert live is None or _texts(live.messages) == ["Q1", "A1", "Q3", "A3"]
    assert _texts(env.display(SID_A)) == ["Q1", "A1", "Q2", "Q3", "A3"]


def test_target_identity_rejects_a_non_object(env):
    _shape_a(env)
    before = (env.session_dir / f"{SID_A}.json").read_bytes()
    assert env.truncate(SID_A, 3, "Q3")["status"] == 400
    assert (env.session_dir / f"{SID_A}.json").read_bytes() == before


def test_a_saved_row_position_cuts_there_only_with_its_timestamp(env):
    """A page can hold the saved rows themselves, so their position cuts when the row's timestamp agrees.

    The final payload sends session.messages as they are when there is no
    regeneration revision (a background-job turn last, a CLI import; see the
    payload test below). So when GET's list doesn't match, the saved row at
    keep_count is taken if role, second and text agree, where master cut too.
    Without a timestamp that match is too weak: refuse and change nothing.
    """
    _shape_a(env)
    keep = 2  # Q3's index in the saved rows, not in GET's list
    before = (env.session_dir / f"{SID_A}.json").read_bytes()
    assert env.truncate(SID_A, keep, dict(_target(SIDECAR_A[keep]), timestamp=None))["status"] == 409
    assert (env.session_dir / f"{SID_A}.json").read_bytes() == before
    assert env.truncate(SID_A, keep, _target(SIDECAR_A[keep]))["status"] == 200
    assert _texts(env.saved(SID_A)["messages"]) == ["Q1", "A1"]


@pytest.mark.parametrize("last_turn", ["process_wakeup", "delegation_wakeup", "cli_import"])
def test_a_page_holding_the_saved_rows_cuts_at_the_edited_row(env, last_turn):
    """Without a regeneration revision the final payload carries the saved rows, not GET's merged list.

    That happens when the last turn is a background-job turn or the session was
    imported from the CLI. Q2 is only in state.db, so the page holds Q3 at a
    different position from GET; master cut right here, and so must the edit.
    """
    from api.streaming import _session_payload_with_full_messages

    sid = f"issue9739_payload_{last_turn}"
    extra = dict(is_cli_session=True, source_tag="cli", raw_source="cli") if last_turn == "cli_import" else {}
    q4 = _row("user", "Q4", 4000)
    if last_turn != "cli_import":
        q4["_source"] = last_turn
    sidecar = [_row("user", "Q1", 1000), _row("assistant", "A1", 1001),
               _row("user", "Q3", 3000), _row("assistant", "A3", 3001), q4, _row("assistant", "A4", 4001)]
    state = [r for n in (1, 2, 3, 4) for r in (_row("user", f"Q{n}", n * 1000), _row("assistant", f"A{n}", n * 1000 + 1))]
    env.sidecar(sid, sidecar, **extra)
    env.state_db(sid, state)
    payload = _session_payload_with_full_messages(models.get_session(sid))
    assert not payload.get("regeneration_revision"), "precondition: no revision, so the saved rows are sent"
    held = payload["messages"]
    keep = _texts(held).index("Q3")
    assert _texts(env.display(sid)).index("Q3") != keep, "precondition: the page's list and GET's disagree"
    env.drop(sid)
    assert env.truncate(sid, keep, _target(held[keep]))["status"] == 200
    assert _texts(env.saved(sid)["messages"]) == ["Q1", "A1"]


def test_a_messaging_chat_edit_cuts_as_master_and_keeps_tool_cards_on_kept_answers(env):
    """GET reads a messaging chat's rows through another reader than `done`, so its edit takes master's cut.

    Saved [Q1, A1, Q2, A2] with the same rows in state.db and a card on A1 and on
    A2. Editing Q2 must leave A1's card on A1 and save exactly what a target-less
    (master) cut saves.
    """
    rows = [_row("user", "Q1", 1000), _row("assistant", "A1", 1001),
            _row("user", "Q2", 2000), _row("assistant", "A2", 2001)]
    cards = [{"name": "terminal", "tid": "t-a1", "assistant_msg_idx": 1},
             {"name": "terminal", "tid": "t-a2", "assistant_msg_idx": 3}]
    messaging = dict(session_source="messaging", source_tag="telegram", raw_source="telegram")
    results = {}
    for sid, with_target in (("issue9739_messaging_edit", True), ("issue9739_messaging_plain", False)):
        env.sidecar(sid, rows, tool_calls=copy.deepcopy(cards), **messaging)
        env.state_db(sid, rows)
        shown = env.display(sid)
        assert _texts(shown) == ["Q1", "A1", "Q2", "A2"]
        assert env.truncate(sid, 2, _target(shown[2]) if with_target else None)["status"] == 200
        saved = env.saved(sid)
        results[with_target] = (saved["messages"], saved["tool_calls"])
    assert results[True] == results[False]
    messages, saved_cards = results[True]
    assert _texts(messages) == ["Q1", "A1"]
    assert {c["tid"]: c["assistant_msg_idx"] for c in saved_cards}["t-a1"] == 1
    env.drop("issue9739_messaging_edit")
    assert _card_rows(env, "issue9739_messaging_edit")[0].get("t-a1") == "A1"


@pytest.mark.parametrize("sidecar, shown", [
    (["Q1", "Q3"], ["Q1", "A1", "Q2", "Q3", "A3"]),        # state.db holds a turn between the saved ones
    (["Q2", "Q3"], ["Q2", "A2", "Q3", "A3"]),              # ... before them
    (["Q1", "Q2"], ["Q1", "A1", "Q2", "A2", "Q3", "A3"]),  # ... after them
], ids=["middle", "before", "after"])
def test_done_hands_a_parentless_page_the_same_list_as_get(env, sidecar, shown):
    """For an ordinary last turn, `done` hands a parentless page the same rows GET shows."""
    from api.streaming import _session_payload_with_full_messages

    turn = {f"Q{n}": [_row("user", f"Q{n}", n * 1000), _row("assistant", f"A{n}", n * 1000 + 1)] for n in (1, 2, 3)}
    sid = "issue9739_done_get"
    env.sidecar(sid, [r for q in sidecar for r in turn[q]])
    env.state_db(sid, [r for q in ("Q1", "Q2", "Q3") for r in turn[q]])
    assert _texts(env.display(sid)) == shown
    assert _texts(_session_payload_with_full_messages(models.get_session(sid))["messages"]) == shown


def _assert_refused(env, sid, keep, target):
    before = (env.session_dir / f"{sid}.json").read_bytes()
    assert env.truncate(sid, keep, target)["status"] == 409
    assert (env.session_dir / f"{sid}.json").read_bytes() == before


@pytest.mark.parametrize("field, value", [
    ("role", "assistant"),          # Q3's time and text, but another role
    ("timestamp", 3500.0),          # Q3's role and text, but another second
    ("content", "Q3, other text"),  # Q3's role and time, but neither the saved nor the masked text
])
def test_each_target_field_alone_refuses_a_wrong_row(env, field, value):
    shown = _shape_a(env)
    keep = _texts(shown).index("Q3")
    _assert_refused(env, SID_A, keep, dict(_target(shown[keep]), **{field: value}))


@pytest.mark.parametrize("change, status, kept", [
    # The row's own id does not vouch for other text.
    ({"message_id": "m3", "content": "Q3, other text"}, 409, ["Q1", "A1", "Q3", "A3"]),
    # Another id alone does not refuse: role, second and text decide.
    ({"message_id": "m-other"}, 200, ["Q1", "A1"]),
], ids=["same-id-other-text", "other-id-same-row"])
def test_a_message_id_does_not_decide_the_match(env, change, status, kept):
    """Ids restart in every session, so a page can hold ids from another list: role, second and text decide."""
    sid = "issue9739_ids"
    rows = [dict(_row("user", "Q1", 1000), message_id="m1"), dict(_row("assistant", "A1", 1001), message_id="m2"),
            dict(_row("user", "Q3", 3000), message_id="m3"), dict(_row("assistant", "A3", 3001), message_id="m4")]
    env.sidecar(sid, rows)
    assert _texts(env.display(sid)) == ["Q1", "A1", "Q3", "A3"]
    before = (env.session_dir / f"{sid}.json").read_bytes()
    assert env.truncate(sid, 2, dict(_target(rows[2]), **change))["status"] == status
    assert _texts(env.saved(sid)["messages"]) == kept
    if status == 409:
        assert (env.session_dir / f"{sid}.json").read_bytes() == before


# ── settled edits, forks of compressed sources, unsent rows ──

def test_an_edit_of_a_row_that_was_never_sent_is_not_refused(env):
    """/api/chat/start failed, so only the browser holds the row (no timestamp, no id)."""
    shown = _shape_a(env)
    target = {"role": "user", "timestamp": None, "message_id": None, "content": "never sent"}
    assert env.truncate(SID_A, len(shown), target)["status"] == 200
    assert env.saved(SID_A)["messages"] == SIDECAR_A
    assert _texts(env.display(SID_A)) == _texts(shown)


def test_a_missing_row_inside_the_saved_transcript_is_still_refused(env):
    shown = _shape_a(env)
    target = {"role": "user", "timestamp": None, "message_id": None, "content": "never sent"}
    _assert_refused(env, SID_A, len(shown) - 2, target)


@pytest.mark.parametrize("with_state_db", [False, True])
def test_editing_a_settled_turn_of_a_stitched_child_keeps_the_parent_turns(env, with_state_db):
    """`done` hands the browser the child's own rows, so its keep_count counts those."""
    parent_sid, child_sid = "issue9739_settled_parent", "issue9739_settled_child"
    parent = [_row("user", "U1", 1000), _row("assistant", "A1", 1001)]
    child = [_row("user", "U2", 2000), _row("assistant", "A2", 2001),
             _row("user", "U3", 3000), _row("assistant", "A3", 3001)]
    env.sidecar(parent_sid, parent, pre_compression_snapshot=True)
    env.sidecar(child_sid, child, parent_session_id=parent_sid)
    if with_state_db:
        env.state_db(child_sid, child)
    assert _texts(env.display(child_sid)) == ["U1", "A1", "U2", "A2", "U3", "A3"]
    assert env.truncate(child_sid, 2, _target(child[2]))["status"] == 200
    env.drop(child_sid)
    assert _texts(env.display(child_sid)) == ["U1", "A1", "U2", "A2"]


def test_editing_a_fork_whose_source_was_compressed_keeps_the_fork_link(env):
    source_sid, fork_sid = "issue9739_fork_source", "issue9739_fork"
    source = [_row("user", "Q1", 1000), _row("assistant", "A1", 1001), _row("user", "Q2", 2000)]
    fork = source[:2] + [_row("user", "F1", 3000), _row("assistant", "G1", 3001), _row("user", "F2", 4000)]
    env.sidecar(source_sid, source, pre_compression_snapshot=True)
    env.sidecar(fork_sid, fork, parent_session_id=source_sid, session_source="fork")
    shown = env.display(fork_sid)
    assert _texts(shown) == _texts(fork)
    assert env.truncate(fork_sid, 4, _target(shown[4]))["status"] == 200
    assert _texts(env.saved(fork_sid)["messages"]) == _texts(fork[:4])
    assert env.saved(fork_sid)["parent_session_id"] == source_sid


def test_an_edit_inside_a_forks_shared_rows_keeps_the_fork_link(env):
    """A fork whose saved rows start with its whole snapshot parent takes the GET-list cut.

    GET never stitches a non-fork snapshot into a fork, so cutting inside the
    shared rows loses nothing from the parent: the link stays, as on master.
    Without the fork source test in the detach rule the link would be dropped.
    """
    source_sid, fork_sid = "issue9739_fork_shared_source", "issue9739_fork_shared"
    source = [_row("user", "P1", 1000), _row("assistant", "R1", 1001),
              _row("user", "P2", 2000), _row("assistant", "R2", 2001)]
    fork = source + [_row("user", "C1", 3000), _row("assistant", "D1", 3001)]
    env.sidecar(source_sid, source, pre_compression_snapshot=True)
    env.sidecar(fork_sid, fork, parent_session_id=source_sid, session_source="fork")
    shown = env.display(fork_sid)
    assert _texts(shown) == _texts(fork)
    assert env.truncate(fork_sid, 2, _target(shown[2]))["status"] == 200
    assert _texts(env.saved(fork_sid)["messages"]) == ["P1", "R1"]
    assert env.saved(fork_sid)["parent_session_id"] == source_sid
    env.drop(fork_sid)
    assert _texts(env.display(fork_sid)) == ["P1", "R1"]


def test_a_state_db_row_inside_the_parents_rows_keeps_cards_and_the_link(env):
    """Rotating compression writes its summary row into state.db, stamped inside the span it replaced.

    GET keeps the parent's copy of each shared row, so the kept rows are found by merge key.
    Editing the last prompt must leave every card on its own row and keep the parent link
    (no parent row is cut). A second edit, inside the parent's rows, then detaches as clear
    does, and the cut rows don't come back.
    """
    parent_sid, child_sid = "issue9739_rot_parent", "issue9739_rot_child"

    def turn(n):
        return [_row("user", f"Q{n}", n * 1000), _row("assistant", f"A{n}", n * 1000 + 1)]

    env.sidecar(parent_sid, turn(1) + turn(2) + turn(3), pre_compression_snapshot=True)
    child = turn(1) + turn(2) + turn(3) + turn(4)
    cards = [{"name": "terminal", "tid": f"t-{m['content']}", "assistant_msg_idx": i}
             for i, m in enumerate(child) if m["role"] == "assistant"]
    env.sidecar(child_sid, child, tool_calls=copy.deepcopy(cards), parent_session_id=parent_sid)
    env.state_db(child_sid, sorted(child + [_row("user", "SUMMARY", 2500)], key=lambda r: r["timestamp"]))
    shown = env.display(child_sid)
    assert _texts(shown) == ["Q1", "A1", "Q2", "A2", "SUMMARY", "Q3", "A3", "Q4", "A4"], "precondition"

    keep = _texts(shown).index("Q4")
    assert env.truncate(child_sid, keep, _target(shown[keep]))["status"] == 200
    saved = env.saved(child_sid)
    assert _texts(saved["messages"]) == ["Q1", "A1", "Q2", "A2", "SUMMARY", "Q3", "A3"]
    assert saved["parent_session_id"] == parent_sid
    rows = saved["messages"]
    owners = {c["tid"]: c["assistant_msg_idx"] for c in saved["tool_calls"]}
    for tid in ("t-A1", "t-A2", "t-A3"):
        assert rows[owners[tid]]["content"] == tid[2:], (tid, owners)
    env.drop(child_sid)
    placed, unplaced = _card_rows(env, child_sid)
    assert {k: v for k, v in placed.items() if k != "t-A4"} == {"t-A1": "A1", "t-A2": "A2", "t-A3": "A3"}

    shown = env.display(child_sid)
    keep = _texts(shown).index("Q2")
    assert env.truncate(child_sid, keep, _target(shown[keep]))["status"] == 200
    saved = env.saved(child_sid)
    assert _texts(saved["messages"]) == ["Q1", "A1"]
    assert saved["parent_session_id"] is None
    env.drop(child_sid)
    assert _texts(env.display(child_sid)) == ["Q1", "A1"]


def test_edit_keeps_the_prompts_of_state_db_turns_in_the_model_history(env):
    """Kept rows that only state.db holds must reach the history the next send uses, with their
    prompts, so the model and the page agree after the edit."""
    sid = "issue9739_state_tail"
    side = [_row("user", "Q1", 1000), _row("assistant", "A1", 1001)]
    later = [_row("user", "Q2", 2000), _row("assistant", "A2", 2001),
             _row("user", "Q3", 3000), _row("assistant", "A3", 3001)]
    env.sidecar(sid, side)
    env.state_db(sid, side + later)
    shown = env.display(sid)
    assert _texts(shown) == ["Q1", "A1", "Q2", "A2", "Q3", "A3"]
    assert env.truncate(sid, 4, _target(shown[4]))["status"] == 200
    env.drop(sid)
    history = models.reconciled_state_db_messages_for_session(models.get_session(sid), prefer_context=True)
    assert _texts(history) == _texts(env.display(sid)) == ["Q1", "A1", "Q2", "A2"]


# ── unsent rows below GET's length, same-words parents, unplaced cards ──

UNSENT = {"role": "user", "timestamp": None, "message_id": None, "content": "never sent"}


def test_an_unsent_row_after_a_settled_turn_of_a_stitched_child_is_not_refused(env):
    """The page counts the child's own rows after `done`, so the row sits below GET's length."""
    parent_sid, child_sid = "issue9739_unsent_parent", "issue9739_unsent_child"
    parent = [_row("user", "U1", 1000), _row("assistant", "A1", 1001)]
    child = [_row("user", "U2", 2000), _row("assistant", "A2", 2001)]
    env.sidecar(parent_sid, parent, pre_compression_snapshot=True)
    env.sidecar(child_sid, child, parent_session_id=parent_sid)
    assert env.truncate(child_sid, len(child), UNSENT)["status"] == 200
    assert env.saved(child_sid)["messages"] == child
    env.drop(child_sid)
    assert _texts(env.display(child_sid)) == ["U1", "A1", "U2", "A2"]


def test_an_unsent_row_past_the_sidecar_but_not_past_get_is_not_refused(env):
    shown = _shape_a(env)
    assert len(SIDECAR_A) < len(shown)
    assert env.truncate(SID_A, len(SIDECAR_A), UNSENT)["status"] == 200
    assert env.saved(SID_A)["messages"] == SIDECAR_A
    assert _texts(env.display(SID_A)) == _texts(shown)


def test_a_child_that_opens_with_the_parents_first_words_keeps_the_parent_turns(env):
    """Both segments start with "continue", but the child stores only its own turns."""
    parent_sid, child_sid = "issue9739_same_parent", "issue9739_same_child"
    parent = [_row("user", "continue", 1000), _row("assistant", "A1", 1001),
              _row("user", "Q2", 2000), _row("assistant", "A2", 2001)]
    child = [_row("user", "continue", 3000), _row("assistant", "A3", 3001),
             _row("user", "Q4", 4000), _row("assistant", "A4", 4001)]
    env.sidecar(parent_sid, parent, pre_compression_snapshot=True)
    env.sidecar(child_sid, child, parent_session_id=parent_sid)
    before = _texts(env.display(child_sid))
    assert env.truncate(child_sid, 2, _target(child[2]))["status"] == 200
    env.drop(child_sid)
    after = _texts(env.display(child_sid))
    assert after == before[:before.index("Q4")]
    assert env.saved(child_sid)["parent_session_id"] == parent_sid


# ── the page's side of the edit identity ──

_UI_JS = (Path(__file__).resolve().parents[1] / "static" / "ui.js").read_text(encoding="utf-8")
_MESSAGES_JS = (Path(__file__).resolve().parents[1] / "static" / "messages.js").read_text(encoding="utf-8")


def _js_function(src, name):
    match = re.search(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(", src)
    assert match, f"{name} not found"
    i = src.index("{", match.start()) + 1
    depth = 1
    while depth:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        i += 1
    return src[match.start():i]


def test_the_edited_row_is_taken_when_the_editor_opens_not_when_send_is_clicked():
    """A 409 replaces S.messages; a second click must still name the row the user opened."""
    body = _js_function(_UI_JS, "editMessage")
    opened = body.index("const openedRow =")
    assert opened < body.index(".msg-edit-send').onclick")
    assert "await submitEdit(msgIdx, newText, openedRow);" in body
    submit = _js_function(_UI_JS, "submitEdit")
    assert submit.startswith("async function submitEdit(msgIdx, newText, openedRow)")
    assert "const editedRow = openedRow ||" in submit


def test_the_target_text_is_what_the_page_posted():
    """A failed turn's saved row carries the [Attached files: ...] line the page never showed."""
    send = _js_function(_MESSAGES_JS, "send")
    assert "_sentText:msgText" in send
    submit = _js_function(_UI_JS, "submitEdit")
    assert "content: editedRow._sentText ||" in submit


# ── a page-only row before a saved row: refused, never a wrong cut ─────────────

def test_a_page_only_row_before_a_saved_row_is_refused_not_cut_wrong(env):
    """`/help` and its reply sit on the page between A1 and Q2 but were never saved.

    The failed turn left a partial reply and an error row in the sidecar, so the
    keep_count the page sends (it counts the two echo rows) lands inside the
    transcript on a different row: refused, nothing changes (master cut there and
    kept the old prompt). The row's real position still cuts. A reload drops the
    page-only rows, after which the page sends that position.
    """
    sid = "issue9739_slash_echo"
    rows = [_row("user", "Q1", 1000), _row("assistant", "A1", 1001), _row("user", "Q2", 2000),
            dict(_row("assistant", "part", 2001), _partial=True), _row("assistant", "**Error:** x", 2002)]
    env.sidecar(sid, rows)
    assert _texts(env.display(sid)) == ["Q1", "A1", "Q2", "part", "**Error:** x"]
    pending = {"role": "user", "timestamp": None, "message_id": None, "content": "Q2"}  # the page's own row
    _assert_refused(env, sid, 4, pending)  # Q1, A1, /help, its reply, Q2: Q2 counted at 4
    assert env.truncate(sid, 2, pending)["status"] == 200  # Q2's real position (after a reload)
    assert _texts(env.saved(sid)["messages"]) == ["Q1", "A1"]
    env.drop(sid)
    assert _texts(env.display(sid)) == ["Q1", "A1"]


# ── shape B: compression continuation with a pre_compression_snapshot parent ──

PARENT_B = "issue9739_shape_b_parent"
CHILD_B = "issue9739_shape_b_child"
PARENT_ROWS = [_row("user", "P1", 1000), _row("assistant", "R1", 1001),
               _row("user", "P2", 2000), _row("assistant", "R2", 2001),
               _row("user", "P3", 3000), _row("assistant", "R3", 3001)]
CHILD_ROWS = PARENT_ROWS + [_row("user", "P4", 4000), _row("assistant", "R4", 4001)]


def test_shape_b_cut_rows_do_not_come_back_from_the_snapshot_parent(env):
    env.sidecar(PARENT_B, PARENT_ROWS, pre_compression_snapshot=True)
    env.sidecar(CHILD_B, CHILD_ROWS, parent_session_id=PARENT_B,
                compression_anchor_visible_idx=5, compression_anchor_message_key={"role": "assistant"})
    shown = env.display(CHILD_B)
    assert _texts(shown) == _texts(CHILD_ROWS)

    keep = _texts(shown).index("P2")
    assert env.truncate(CHILD_B, keep, _target(shown[keep]))["status"] == 200
    assert _texts(env.display(CHILD_B)) == ["P1", "R1"]
    env.drop(CHILD_B)
    assert _texts(env.display(CHILD_B)) == ["P1", "R1"]
    saved = env.saved(CHILD_B)
    assert saved["parent_session_id"] is None
    assert saved["compression_anchor_visible_idx"] is None
    # The archived snapshot itself is untouched.
    assert _texts(env.saved(PARENT_B)["messages"]) == _texts(PARENT_ROWS)


# ── own-turns continuations: the legacy positional cut, exactly ──────────────
#
# The fix uses GET's list for sessions with no parent link and for
# continuations whose saved rows start with the parent's (messaging chats keep
# the positional cut). A continuation that stores only its own turns keeps the
# cut a request without target_message gets (master's), target or not: each
# case below must leave the same file and the same GET as that legacy cut.
# Several are master's known wrong results (#9739 shape B), kept on purpose.

_CANCELLED = {"_error": True, "provider_details": "Task cancelled.", "provider_details_label": "Cancellation details"}


def _own_stitched_child_with_cards(env, sfx):
    """An own-turns child whose rows GET stitches after the parent's, with tool cards."""
    parent_sid, child_sid = f"issue9739_own_f2_parent{sfx}", f"issue9739_own_f2_child{sfx}"
    parent = [_row("user", "U1", 1000), _row("assistant", "A1", 1001),
              _row("user", "U2", 2000), _row("assistant", "A2", 2001)]
    child = [_row("user", "U3", 3000), dict(_row("assistant", "A3 partial", 3001), _partial=True),
             dict(_row("assistant", "Task cancelled.", 3002), **_CANCELLED),
             _row("user", "U4", 4000), _row("assistant", "A4", 4001)]
    env.sidecar(parent_sid, parent, pre_compression_snapshot=True)
    env.sidecar(child_sid, child, parent_session_id=parent_sid,
                tool_calls=[{"name": "terminal", "tid": "t-a3", "assistant_msg_idx": 1},
                            {"name": "terminal", "tid": "t-a4", "assistant_msg_idx": 4}],
                compression_anchor_visible_idx=3,
                compression_anchor_message_key={"role": "assistant", "content": "A2", "timestamp": 2001.0})
    shown = env.display(child_sid)
    assert _texts(shown) == _texts(parent + child)
    keep = _texts(shown).index("U4")
    return child_sid, keep, _target(shown[keep])


def _replayed_parent_rows_after_an_earlier_edit(env, sfx):
    """A child an earlier edit cut inside the parent's rows (watermark set), edited again from `done`."""
    parent_sid, child_sid = f"issue9739_replay_parent{sfx}", f"issue9739_replay_child{sfx}"
    parent = [_row("user", "U1", 1000), _row("assistant", "A1", 1001),
              _row("user", "U2", 2000), _row("assistant", "A2", 2001)]
    env.sidecar(parent_sid, parent, pre_compression_snapshot=True)
    env.sidecar(child_sid, parent[:3], parent_session_id=parent_sid,
                truncation_watermark=2000.0, truncation_boundary=2000.0)
    return child_sid, 2, _target(parent[2])


def _cancelled_snapshot_parent_with_state_db(env, sfx):
    """A snapshot parent ending in a cancelled turn; the child's own rows merged with state.db."""
    parent_sid, child_sid = f"issue9739_unplaced_parent{sfx}", f"issue9739_unplaced_child{sfx}"
    parent = [_row("user", "Q0", 1000), dict(_row("assistant", "A0", 1001), _partial=True),
              dict(_row("assistant", "Task cancelled.", 1002), **_CANCELLED)]
    child = [_row("user", "Q1", 1003), _row("assistant", "A1", 1004),
             _row("user", "Q2", 1005), _row("assistant", "A2", 1010)]
    env.sidecar(parent_sid, parent, pre_compression_snapshot=True)
    env.sidecar(child_sid, child, parent_session_id=parent_sid,
                tool_calls=[{"name": "terminal", "tid": "t-a2", "assistant_msg_idx": 3}])
    env.state_db(child_sid, child)
    shown = env.display(child_sid)
    keep = _texts(shown).index("Q2")
    return child_sid, keep, _target(shown[keep])


def _settled_child_with_a_state_db_only_turn(env, sfx):
    """`done` sends the child's rows merged with state.db: neither the sidecar nor GET's list."""
    from api.streaming import _session_payload_with_full_messages

    parent_sid, child_sid = f"issue9739_merged_parent{sfx}", f"issue9739_merged_child{sfx}"
    parent = [_row("user", "Q1", 1000), _row("assistant", "A1", 1001)]
    child = [_row("user", "Q2", 2000), _row("assistant", "A2", 2001),
             _row("user", "Q4", 4000), _row("assistant", "A4", 4001)]
    env.sidecar(parent_sid, parent, pre_compression_snapshot=True)
    env.sidecar(child_sid, child, parent_session_id=parent_sid)
    env.state_db(child_sid, child[:2] + [_row("user", "Q3", 3000)] + child[2:])
    done = _session_payload_with_full_messages(models.get_session(child_sid))["messages"]
    assert _texts(done) == ["Q2", "A2", "Q3", "Q4", "A4"]
    env.drop(child_sid)
    return child_sid, 3, _target(done[3])


def _a_child_an_earlier_edit_already_cut(env, sfx):
    """Master's shape B result: the cut rows came back from the snapshot parent."""
    parent_sid, child_sid = f"issue9739_cut_parent{sfx}", f"issue9739_cut_child{sfx}"
    env.sidecar(parent_sid, PARENT_ROWS, pre_compression_snapshot=True)
    env.sidecar(child_sid, PARENT_ROWS[:2], parent_session_id=parent_sid,
                truncation_watermark=1001.0, truncation_boundary=1001.0)
    shown = env.display(child_sid)
    assert _texts(shown) == _texts(PARENT_ROWS), "precondition: the cut rows are back"
    keep = _texts(shown).index("P3")
    return child_sid, keep, _target(shown[keep])


def _a_target_that_matches_no_row(env, sfx):
    """The legacy cut runs before any identity check, so no 409 here either."""
    parent_sid, child_sid = f"issue9739_nomatch_parent{sfx}", f"issue9739_nomatch_child{sfx}"
    parent = [_row("user", "U1", 1000), _row("assistant", "A1", 1001)]
    child = [_row("user", "U2", 2000), _row("assistant", "A2", 2001),
             _row("user", "U3", 3000), _row("assistant", "A3", 3001)]
    env.sidecar(parent_sid, parent, pre_compression_snapshot=True)
    env.sidecar(child_sid, child, parent_session_id=parent_sid)
    return child_sid, 2, {"role": "user", "timestamp": 9999.0, "message_id": None, "content": "no such row"}


_OWN_TURNS = [
    _own_stitched_child_with_cards,
    _replayed_parent_rows_after_an_earlier_edit,
    _cancelled_snapshot_parent_with_state_db,
    _settled_child_with_a_state_db_only_turn,
    _a_child_an_earlier_edit_already_cut,
    _a_target_that_matches_no_row,
]
_PER_SESSION_KEYS = {"session_id", "title", "created_at", "updated_at", "delegation_cutoff_ts"}


def _comparable(saved, sfx):
    out = {k: v for k, v in saved.items() if k not in _PER_SESSION_KEYS}
    out["intentional_shrink_generation"] = bool(out.get("intentional_shrink_generation"))  # a fresh token per cut
    if out.get("parent_session_id"):
        out["parent_session_id"] = out["parent_session_id"].removesuffix(sfx)
    return out


@pytest.mark.parametrize("build", _OWN_TURNS, ids=[b.__name__.strip("_") for b in _OWN_TURNS])
def test_an_own_turns_continuation_takes_the_legacy_positional_cut(env, build):
    sid, keep, target = build(env, "_t")
    legacy_sid, legacy_keep, _ = build(env, "_l")
    assert legacy_keep == keep
    saved = env.saved(sid)
    parent = env.saved(saved["parent_session_id"])
    assert _texts(saved["messages"][:len(parent["messages"])]) != _texts(parent["messages"]), \
        "precondition: the child does not start with its parent's rows"

    assert env.truncate(sid, keep, target)["status"] == 200
    assert env.truncate(legacy_sid, keep)["status"] == 200
    assert _comparable(env.saved(sid), "_t") == _comparable(env.saved(legacy_sid), "_l")
    env.drop(sid)
    env.drop(legacy_sid)
    assert _texts(env.display(sid)) == _texts(env.display(legacy_sid))


# ── controls: when the displayed prefix is the sidecar's own, nothing changes ──

SID_C = "issue9739_aligned"


def test_aligned_prefix_truncates_the_sidecar_exactly_as_before(env):
    rows = [_row("user", "U1", 1000), _row("assistant", "B1", 1001),
            _row("user", "U2", 2000), _row("assistant", "B2", 2001)]
    rows[1]["reasoning"] = "kept verbatim"
    env.sidecar(SID_C, rows)
    # A state.db-only turn AFTER the cut must not change how the prefix is kept.
    env.state_db(SID_C, rows + [_row("user", "U3", 3000), _row("assistant", "B3", 3001)])
    shown = env.display(SID_C)
    assert _texts(shown) == ["U1", "B1", "U2", "B2", "U3", "B3"]

    keep = _texts(shown).index("U2")
    assert env.truncate(SID_C, keep, _target(shown[keep]))["status"] == 200
    saved = env.saved(SID_C)
    assert saved["messages"] == rows[:keep]
    assert saved["context_messages"] == rows[:keep]
    assert saved["truncation_watermark"] == 1001.0
    assert saved["truncation_boundary"] == 1001.0
    assert saved["delegation_cutoff_ts"]


def test_cut_after_the_compression_point_keeps_the_snapshot_lineage(env):
    env.sidecar(PARENT_B, PARENT_ROWS, pre_compression_snapshot=True)
    env.sidecar(CHILD_B, CHILD_ROWS, parent_session_id=PARENT_B,
                compression_anchor_visible_idx=5, compression_anchor_message_key={"role": "assistant"})
    shown = env.display(CHILD_B)
    keep = _texts(shown).index("P4")
    assert env.truncate(CHILD_B, keep, _target(shown[keep]))["status"] == 200
    saved = env.saved(CHILD_B)
    assert saved["messages"] == CHILD_ROWS[:keep]
    assert saved["parent_session_id"] == PARENT_B
    assert saved["compression_anchor_visible_idx"] == 5
    env.drop(CHILD_B)
    assert _texts(env.display(CHILD_B)) == _texts(CHILD_ROWS[:keep])


# ── browser contract: submitEdit names the row and reuses its failure path ────

_HARNESS = r"""
const calls = [];
const statuses = [];
const S = {session: {session_id: 's1'}, busy: false, messages: [
  {role: 'user', content: 'Q1', timestamp: 1000},
  {role: 'assistant', content: 'A1', timestamp: 1001},
  {role: 'user', content: 'Q3', timestamp: 3000},
]};
let _submitEditInFlight = false, _oldestIdx = 0;
const api = async (path, opts) => {
  calls.push({path, body: JSON.parse(opts.body)});
  const err = new Error('The message being edited is no longer at that position. Reload and try again.');
  err.status = 409;
  throw err;
};
const setStatus = (text) => { statuses.push(text); };
const send = async () => { calls.push('send'); };
const renderMessages = () => { calls.push('render'); };
const _deliberateSessionModelPick = () => null;
const _reArmRecoveryPick = () => {};
const _ensureAllMessagesLoaded = async () => {};
const $ = () => ({value: ''});
const t = (k) => k + ': ';
SOURCE
submitEdit(2, 'Q3 edited').then(() => {
  process.stdout.write(JSON.stringify({calls, statuses, kept: S.messages.length, inFlight: _submitEditInFlight}));
});
"""


def _function_source(src, name):
    start = src.index(f"async function {name}(")
    depth, i = 0, src.index("{", start)
    while True:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_submit_edit_sends_the_edited_row_and_a_409_uses_the_existing_failure_path():
    ui_js = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
    src = _HARNESS.replace("SOURCE", _function_source(ui_js, "submitEdit"))
    out = json.loads(subprocess.run([NODE, "-e", src], capture_output=True, text=True,
                                    timeout=30, check=True).stdout)
    assert out["calls"] == [{"path": "/api/session/truncate", "body": {
        "session_id": "s1", "keep_count": 2,
        "target_message": {"role": "user", "timestamp": 3000, "message_id": None, "content": "Q3"},
    }}]
    # The existing catch reports it; nothing is sliced, rendered or sent.
    assert out["statuses"] == ["edit_failed: The message being edited is no longer at that position. Reload and try again."]
    assert out["kept"] == 3
    assert out["inFlight"] is False


_REGEN_THEN_EDIT = r"""
const calls = [];
const statuses = [];
const S = {session: {session_id: 's1'}, busy: false, messages: [
  {role: 'user', content: 'Q1', timestamp: 1000},
  {role: 'assistant', content: 'A1', timestamp: 1001},
  {role: 'user', content: 'Q2', timestamp: 2000},
  {role: 'assistant', content: 'A2', timestamp: 2001},
]};
const INFLIGHT = {};
let _submitEditInFlight = false, _oldestIdx = 0;
const api = async (path, opts) => {
  calls.push({path, body: JSON.parse(opts.body)});
  // The server restamps the kept prompt with pending_started_at when the regeneration starts.
  if (path === '/api/chat/start') return {stream_id: 'st1', pending_started_at: 2500.25};
  const err = new Error('stop here');
  err.status = 409;
  throw err;
};
const setStatus = (text) => { statuses.push(text); };
const setBusy = (busy) => { S.busy = busy; };
const send = async () => { calls.push('send'); };
const renderMessages = () => {};
const markInflight = () => {};
const attachLiveStream = () => {};
const _deliberateSessionModelPick = () => null;
const _reArmRecoveryPick = () => {};
const _ensureAllMessagesLoaded = async () => {};
const $ = () => ({value: ''});
const t = (k) => k + ': ';
REGEN
EDIT
startRegeneration('s1', 'rev-1').then(async () => {
  // The run then fails with an error event that carries no session (for example "No LLM provider
  // configured"), so nothing reloads the transcript: the page keeps the rows it has.
  S.busy = false;
  delete S.messages[2]._pending;
  await submitEdit(2, 'Q2 edited');
  process.stdout.write(JSON.stringify({calls, statuses}));
});
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_an_edit_after_a_regeneration_that_failed_without_a_session_sends_the_restamped_time():
    """Starting a regeneration restamps the kept prompt with pending_started_at on the server. A failed
    run whose error event carries no session never reloads the page, so the page must take that time
    from the start response, or the edit's target misses the saved row and every try gets a 409."""
    messages_js = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
    ui_js = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
    src = (_REGEN_THEN_EDIT.replace("REGEN", _function_source(messages_js, "startRegeneration"))
           .replace("EDIT", _function_source(ui_js, "submitEdit")))
    out = json.loads(subprocess.run([NODE, "-e", src], capture_output=True, text=True,
                                    timeout=30, check=True).stdout)
    assert [c["path"] for c in out["calls"]] == ["/api/chat/start", "/api/session/truncate"]
    assert out["calls"][1]["body"]["target_message"] == {
        "role": "user", "timestamp": 2500.25, "message_id": None, "content": "Q2"}
