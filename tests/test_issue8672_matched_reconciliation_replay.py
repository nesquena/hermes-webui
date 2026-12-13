"""PR #8672 gate (2026-11-25): matched reconciliation replay regression.

The gate reproduced a durable replay that added a displayed turn on the
candidate head while the matched frozen-base control kept the transcript at
five rows.  The two cases below are that pair, producer-composed:

* the real ``_assign_stable_message_ids()`` / ``_stamp_missing_message_timestamps()``
  helpers settle the sidecar rows (which keep their durable row ids), a real
  SQLite database holds the replayed rows, the real ``get_state_db_session_messages``
  reader projects them with ``_state_db_row_id``, and the real
  ``reconciled_state_db_messages_for_session`` consumes both stores;
* a restamped replay names the SAME durable row id as the saved occurrence it
  mirrors (a legacy-shaped projection whose ``created_at`` was rewritten), so
  the saved occurrence must absorb its own replay instead of the merge
  appending a sixth row;
* a genuinely distinct durable turn carries a different row id and must stay
  separate -- that direction is the #7587 behaviour this PR exists to protect,
  and frozen master loses it (five rows instead of six).
"""

import sqlite3
from collections import OrderedDict

import pytest

pytestmark = pytest.mark.requires_agent_modules

REPEATED_PROMPT = "Q"
SAVED_CONTENTS = ["PROLOGUE", REPEATED_PROMPT, "ALPHA", REPEATED_PROMPT, "OMEGA"]


def _make_state_db(path, sid, rows):
    """Create a real state.db whose rows pin their durable primary key."""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, "
        "role TEXT, content TEXT, timestamp REAL, tool_call_id TEXT, tool_calls TEXT, "
        "tool_name TEXT, api_content TEXT)"
    )
    for row in rows:
        conn.execute(
            "INSERT INTO messages (id, session_id, role, content, timestamp, "
            "tool_call_id, tool_calls, tool_name, api_content) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row["id"],
                sid,
                row["role"],
                row["content"],
                row.get("timestamp"),
                row.get("tool_call_id"),
                row.get("tool_calls"),
                row.get("tool_name"),
                row.get("api_content"),
            ),
        )
    conn.commit()
    conn.close()


def _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages):
    import api.config as config
    import api.models as models
    import api.profiles as profiles
    import api.routes as routes

    monkeypatch.setattr(config, "STATE_DIR", tmp_path, raising=False)
    session_dir = tmp_path / "sessions"
    monkeypatch.setattr(config, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(config, "SESSION_INDEX_FILE", session_dir / "_index.json", raising=False)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json", raising=False)
    monkeypatch.setattr(models, "SESSIONS", OrderedDict(), raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path, raising=False)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: tmp_path / "state.db", raising=False)
    monkeypatch.setattr(routes, "_active_state_db_path", lambda: tmp_path / "state.db", raising=False)
    session_dir.mkdir(parents=True, exist_ok=True)

    session = models.Session(
        session_id=sid,
        title="8672 matched reconciliation",
        workspace=str(tmp_path),
        model="test-model",
        messages=sidecar_messages,
        created_at=1000.0,
        updated_at=1001.0,
    )
    session.save(touch_updated_at=False)
    return session


def _settled_sidecar(durable_row_ids=None, repeated_saved_payload=False):
    """Saved transcript with stable ids minted by the real producer.

    The saved rows carry their stable WebUI id, exactly what the display
    path persists.  ``durable_row_ids`` names the state.db rows the saved
    occurrences OWN (``{sidecar index: durable row id}``): a settled row that
    knows which durable row it is proves the identity the occurrence
    comparison needs, so a restamped mirror of that row collapses onto it
    while a DIFFERENT durable row stays a separate turn.

    Without that knowledge the saved occurrence establishes no durable
    identity at all, and the provider payload is the only shared signal --
    which is NOT occurrence-specific: the same provider bytes belong to many
    different durable rows (a user who sends the same prompt twice writes two
    state.db rows with identical ``api_content`` and different primary keys).
    Matching payload bytes therefore drops a real turn, which is what the
    greptile P1 finding (2026-11-26) reports.

    ``repeated_saved_payload`` gives BOTH saved prompts the SAME provider
    payload, the shape a production store has when the user typed the same
    prompt twice: the payload then names a set of rows on the saved side and
    cannot single out one occurrence.
    """
    from api.streaming import (
        _assign_stable_message_ids,
        _stamp_missing_message_timestamps,
    )

    rows = [
        {"role": "assistant", "content": "PROLOGUE", "timestamp": 500.0},
        {
            "role": "user",
            "content": REPEATED_PROMPT,
            "_ts": 1000,
            "api_content": "provider-Q-1",
        },
        {"role": "assistant", "content": "ALPHA", "_ts": 1001},
        {
            "role": "user",
            "content": REPEATED_PROMPT,
            "_ts": 2000,
            "api_content": "provider-Q-2",
        },
        {"role": "assistant", "content": "OMEGA", "_ts": 2001},
    ]
    if repeated_saved_payload:
        rows[3]["api_content"] = "provider-Q-1"
    _assign_stable_message_ids(rows)
    stamped = _stamp_missing_message_timestamps(rows, now=9_000_000.0)
    assert stamped == 0, "the stamper added a timestamp to a supported _ts row"
    for index, row_id in (durable_row_ids or {}).items():
        rows[index]["_state_db_row_id"] = row_id
    return rows


def _reconcile(
    monkeypatch,
    tmp_path,
    sid,
    state_rows,
    durable_row_ids=None,
    repeated_saved_payload=False,
):
    """Compose the real reader and the real reconciler over one SQLite store."""
    import api.models as models

    _make_state_db(tmp_path / "state.db", sid, state_rows)
    session = _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        _settled_sidecar(durable_row_ids, repeated_saved_payload),
    )
    # The default display read, exactly what the product calls: a row with a
    # provider payload projects its durable primary key.
    state_messages = models.get_state_db_session_messages(sid)
    assert state_messages and all(
        row.get("_state_db_row_id") is not None for row in state_messages
    ), "the real SQLite reader must project the durable row id"
    return models.reconciled_state_db_messages_for_session(
        session, state_messages=state_messages
    )


def test_restamped_durable_replay_collapses_onto_its_saved_occurrence(monkeypatch, tmp_path):
    """Gate RED: a restamped replay of row 7 must not add a sixth row.

    The saved occurrence names NO durable row of its own -- it carries only
    the stable WebUI id the display path mints -- while the incoming replay
    names durable row 7 and carries the SAME provider bytes.  The two stores
    therefore name the same logical row through different namespaces, and
    the replay must collapse onto the saved occurrence instead of the merge
    appending a sixth displayed turn.

    The correspondence is proved by the provider payload, which is UNIQUE on
    both sides here: the saved transcript holds ``provider-Q-1`` once and the
    store holds it once.  A payload that names several rows proves nothing
    and is pinned separately below.
    """
    display = _reconcile(
        monkeypatch,
        tmp_path,
        "webui_8672_matched_single",
        [
            {
                "id": 7,
                "role": "user",
                "content": REPEATED_PROMPT,
                "timestamp": 9000.0,
                "api_content": "provider-Q-1",
            },
        ],
    )
    contents = [row.get("content") for row in display]
    assert contents == SAVED_CONTENTS, (
        "a restamped durable replay was appended as a new displayed turn: "
        f"expected {SAVED_CONTENTS} got {contents}"
    )


def test_both_repeated_occurrences_absorb_their_own_restamped_replays(monkeypatch, tmp_path):
    """Both saved occurrences keep one replay each, never a shared one.

    Each saved prompt carries its OWN provider payload, so each payload names
    exactly one saved row and exactly one durable row: the two replays are
    absorbed one per occurrence and neither occurrence absorbs the other's.
    """
    display = _reconcile(
        monkeypatch,
        tmp_path,
        "webui_8672_matched_pair",
        [
            {
                "id": 7,
                "role": "user",
                "content": REPEATED_PROMPT,
                "timestamp": 9000.0,
                "api_content": "provider-Q-1",
            },
            {
                "id": 9,
                "role": "user",
                "content": REPEATED_PROMPT,
                "timestamp": 9001.0,
                "api_content": "provider-Q-2",
            },
        ],
    )
    contents = [row.get("content") for row in display]
    assert contents == SAVED_CONTENTS, (
        "repeated restamped replays were appended instead of absorbed: "
        f"expected {SAVED_CONTENTS} got {contents}"
    )


def test_distinct_durable_turn_is_not_absorbed_by_a_similar_row(monkeypatch, tmp_path):
    """Control: durable row 50 is a genuinely different turn and must survive.

    The saved occurrence owns durable row 7, so the incoming row 50 conflicts
    inside the SAME durable namespace.  Frozen master collapses it to five rows
    (the #7587 loss this PR repairs); the candidate head keeps six.  This pins
    the direction the replay fix must not trade away: sharing content is not
    sharing an occurrence.
    """
    import api.models as models

    sid = "webui_8672_matched_distinct"
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {
                "id": 50,
                "role": "user",
                "content": REPEATED_PROMPT,
                "timestamp": 9000.0,
                "api_content": "provider-Q-1",
            },
        ],
    )
    sidecar = _settled_sidecar()
    sidecar[1]["_state_db_row_id"] = 7
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar)
    state_messages = models.get_state_db_session_messages(sid)

    display = models.reconciled_state_db_messages_for_session(
        session, state_messages=state_messages
    )
    contents = [row.get("content") for row in display]
    assert contents == SAVED_CONTENTS + [REPEATED_PROMPT], (
        "a genuinely distinct durable turn was suppressed as a duplicate: "
        f"expected six rows got {contents}"
    )


def test_identity_less_restamped_replay_keeps_the_strict_separation(monkeypatch, tmp_path):
    """Control: without a shared identity, a restamped clock still separates.

    The first replay names durable row 7 and the saved occurrence owns it, so
    the two collapse; the second carries NO private identity at all, so it
    cannot prove it is anybody's replay and must be appended.  This pins the
    boundary of the relaxation: only a SHARED identity grants a restamped row
    its predecessor's replay slot -- bare content plus a new clock never does.
    """
    import api.models as models

    _make_state_db(
        tmp_path / "state.db",
        "webui_8672_matched_no_identity",
        [
            {
                "id": 7,
                "role": "user",
                "content": REPEATED_PROMPT,
                "timestamp": 9000.0,
                "api_content": "provider-Q-1",
            },
        ],
    )
    session = _install_test_session(
        monkeypatch,
        tmp_path,
        "webui_8672_matched_no_identity",
        _settled_sidecar({1: 7}),
    )
    state_messages = models.get_state_db_session_messages(
        "webui_8672_matched_no_identity"
    )
    # The identity-less replay: same content, a new clock, no private identity
    # at all, so it cannot prove it is anybody's replay.
    state_messages.append(
        {"role": "user", "content": REPEATED_PROMPT, "timestamp": 9001.0}
    )

    display = models.reconciled_state_db_messages_for_session(
        session, state_messages=state_messages
    )
    contents = [row.get("content") for row in display]
    assert contents == SAVED_CONTENTS + [REPEATED_PROMPT], (
        "an identity-less restamped replay was absorbed without proof: "
        f"expected six rows got {contents}"
    )


def test_a_new_durable_row_repeating_the_payload_is_not_dropped(monkeypatch, tmp_path):
    """The greptile P1 direction (2026-11-26): a new row must survive.

    The saved occurrence establishes NO durable identity at all -- it carries
    only its stable WebUI id -- while the incoming row carries a NEW durable
    row id and the SAME provider bytes.  Matching payload bytes cannot prove
    the two are the same occurrence: the same bytes belong to many different
    durable rows (a user who sends the same prompt twice writes two state.db
    rows with identical ``api_content`` and different primary keys).

    Collapsing on the payload therefore dropped a real turn.  The incoming row
    must survive as its own occurrence.

    The store here holds the FULL transcript, so the provider payload names TWO
    durable rows (the saved prompt's own row and the new turn).  That is the
    shape a production store has: measured on a production state.db, 686
    groups inside a single session hold more than one distinct durable row id
    behind the same ``api_content``, the largest one holding 37.  A payload
    that names more than one row is a SET of rows, so it cannot prove that the
    incoming row is anybody's replay and nothing is absorbed.
    """
    display = _reconcile(
        monkeypatch,
        tmp_path,
        "webui_8672_matched_new_payload_row",
        [
            {
                "id": 2,
                "role": "user",
                "content": REPEATED_PROMPT,
                "timestamp": 1000.0,
                "api_content": "provider-Q-1",
            },
            {
                "id": 51,
                "role": "user",
                "content": REPEATED_PROMPT,
                "timestamp": 9000.0,
                "api_content": "provider-Q-1",
            },
        ],
    )
    contents = [row.get("content") for row in display]
    assert contents == SAVED_CONTENTS + [REPEATED_PROMPT], (
        "a new durable turn that repeats the provider payload was dropped: "
        f"expected six rows got {contents}"
    )


def test_a_repeated_payload_names_several_rows_and_absorbs_nothing(
    monkeypatch, tmp_path
):
    """A payload that names TWO saved rows proves no correspondence at all.

    The saved transcript holds the SAME provider payload twice (the user typed
    the same prompt twice), and the incoming durable row carries that payload
    as well.  The payload therefore names a SET of rows on both sides, so it
    cannot single out one saved occurrence as the incoming row's twin: nothing
    is absorbed and the incoming row stays its own displayed turn.

    This is the shape the production store has for a repeated prompt, and it is
    the boundary of the payload-based adoption: a payload must be unique on
    both sides before it can carry a correspondence.
    """
    display = _reconcile(
        monkeypatch,
        tmp_path,
        "webui_8672_matched_repeated_payload",
        [
            {
                "id": 51,
                "role": "user",
                "content": REPEATED_PROMPT,
                "timestamp": 9000.0,
                "api_content": "provider-Q-1",
            },
        ],
        durable_row_ids=None,
        repeated_saved_payload=True,
    )
    contents = [row.get("content") for row in display]
    assert contents == SAVED_CONTENTS + [REPEATED_PROMPT], (
        "a repeated provider payload absorbed a new durable turn: "
        f"expected six rows got {contents}"
    )


def test_a_new_durable_row_survives_next_to_a_known_saved_occurrence(monkeypatch, tmp_path):
    """The same direction with a saved occurrence that KNOWS its durable row.

    The saved occurrence owns durable row 7 and the incoming row is row 50:
    the two conflict inside the SAME durable namespace, so the incoming turn
    is provably distinct and must stay a separate displayed turn.
    """
    display = _reconcile(
        monkeypatch,
        tmp_path,
        "webui_8672_matched_new_payload_row_known",
        [
            {
                "id": 50,
                "role": "user",
                "content": REPEATED_PROMPT,
                "timestamp": 9000.0,
                "api_content": "provider-Q-1",
            },
        ],
        durable_row_ids={1: 7},
    )
    contents = [row.get("content") for row in display]
    assert contents == SAVED_CONTENTS + [REPEATED_PROMPT], (
        "a genuinely distinct durable turn was suppressed as a duplicate: "
        f"expected six rows got {contents}"
    )
