"""Regression tests for #9746: rebase tool cards on stitched compression lineages."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from api import models
from tests.test_cancelled_history_real_producers import http_env
from tests.test_cancel_restart_journal_recovery import _isolated_state  # noqa: F401
from tests.test_recovered_export_share_and_gateway_http import _request
from tests.test_recovered_surrogate_http import _new_server
from tests.test_webui_state_db_reconciliation import _make_state_db

ROOT = Path(models.__file__).resolve().parents[1]


@pytest.mark.parametrize("database", ["missing", "empty", "row"])
def test_compressed_continuation_tool_cards_rebase_across_http_loads(
    tmp_path, monkeypatch, database
):
    sid = f"issue9746-child-{database}"
    db = tmp_path / "state.db"
    monkeypatch.setattr(models, "_active_state_db_path", lambda: db)

    parent = models.Session(
        session_id=f"{sid}-parent",
        title="parent",
        messages=[
            {"role": "user", "content": "P1", "timestamp": 1},
            {"role": "assistant", "content": "R1", "timestamp": 2},
            {"role": "user", "content": "P2", "timestamp": 3},
            {"role": "assistant", "content": "R2", "timestamp": 4},
            {"role": "user", "content": "P3", "timestamp": 5},
            {"role": "assistant", "content": "R3", "timestamp": 6},
        ],
    )
    parent.pre_compression_snapshot = True
    parent.save()

    child_messages = [
        {"role": "user", "content": "P4", "timestamp": 7},
        {"role": "assistant", "content": "R4", "timestamp": 8},
        {"role": "user", "content": "P5", "timestamp": 9},
        {"role": "assistant", "content": "R5", "timestamp": 10},
        {"role": "user", "content": "P6", "timestamp": 11},
        {"role": "assistant", "content": "R6", "timestamp": 12},
    ]
    child = models.Session(
        session_id=sid,
        title="child",
        messages=copy.deepcopy(child_messages),
    )
    child.parent_session_id = parent.session_id
    child.tool_calls = [
        {
            "id": "card-r4",
            "name": "read",
            "result": "res-r4",
            "done": True,
            "assistant_msg_idx": 1,
        },
        {
            "id": "card-r5",
            "name": "read",
            "result": "res-r5",
            "done": True,
            "assistant_msg_idx": 3,
        },
        {
            "id": "card-r6",
            "name": "read",
            "result": "res-r6",
            "done": True,
            "assistant_msg_idx": 5,
        },
    ]
    child.save(touch_updated_at=False)
    if database != "missing":
        rows = [] if database == "empty" else [dict(child_messages[0])]
        _make_state_db(db, sid, rows)

    persisted = copy.deepcopy(models.Session.load(sid).tool_calls)
    queries = [
        ("msg_limit=all", {"card-r4": (7, "R4"), "card-r5": (9, "R5"), "card-r6": (11, "R6")}),
        ("msg_limit=4", {"card-r5": (1, "R5"), "card-r6": (3, "R6")}),
        ("msg_limit=4&msg_before=8", {"card-r4": (3, "R4")}),
        ("msg_limit=4&msg_before=6", {}),
    ]

    with _new_server(http_env(tmp_path), ROOT, tmp_path / "server.log") as base:
        for repeat in range(2):
            for query, expected in queries:
                status, body, _ = _request(base, f"/api/session?session_id={sid}&{query}")
                assert status == 200, body
                session_payload = json.loads(body)["session"]
                cards = {
                    card["id"]: card
                    for card in session_payload["tool_calls"]
                    if isinstance(card, dict) and card.get("id")
                }
                assert set(cards) == set(expected), (database, repeat, query, cards)
                for card_id, (idx, content) in expected.items():
                    assert cards[card_id]["assistant_msg_idx"] == idx, (database, repeat, query, card_id, cards[card_id])
                    assert session_payload["messages"][idx]["content"] == content

    assert models.Session.load(sid).tool_calls == persisted
