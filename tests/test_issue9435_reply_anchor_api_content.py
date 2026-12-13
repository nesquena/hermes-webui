"""Regression coverage for #9435: cross-second user api_content reconciliation.

A settled prompt whose sidecar and Agent timestamps straddle a wall-clock
second has no identity/timestamp tier proof. Its immediately following reply,
proven once on each side, anchors the prompt occurrence so the Agent's
``api_content`` attaches instead of surfacing a duplicate user row.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from api.models import merge_session_messages_append_only, state_db_delta_after_context

REPO_ROOT = Path(__file__).resolve().parents[1]
PROMPT = "Repeat this synthetic prompt."
WIRE = PROMPT + "\n[SYNTHETIC PROVIDER CONTEXT]"


def _turn(user_ts, reply_ts, *, reply="Synthetic answer.", api_content=None, row_id=None):
    user = {"role": "user", "content": PROMPT, "timestamp": user_ts}
    if api_content is not None:
        user["api_content"] = api_content
    if row_id is not None:
        user["_state_db_row_id"] = row_id
    return [user, {"role": "assistant", "content": reply, "timestamp": reply_ts}]


def test_issue9435_reply_anchor_attaches_cross_second_prompt_payload():
    sidecar = _turn(1700000000.9, 1700000005.5)
    state = _turn(1700000001.1, 1700000005.1, api_content=WIRE, row_id=101)

    merged = merge_session_messages_append_only(sidecar, state)

    assert [message["role"] for message in merged] == ["user", "assistant"]
    assert merged[0]["api_content"] == WIRE


def test_issue9435_repeated_prompts_keep_payloads_on_their_own_occurrence():
    sidecar = _turn(100.9, 105.5, reply="first") + _turn(200.9, 205.5, reply="second")
    state = (
        _turn(101.1, 105.1, reply="first", api_content="wire-1", row_id=1)
        + _turn(201.1, 205.1, reply="second", api_content="wire-2", row_id=3)
    )

    merged = merge_session_messages_append_only(sidecar, state)

    assert [message["role"] for message in merged] == ["user", "assistant"] * 2
    assert [merged[0]["api_content"], merged[2]["api_content"]] == ["wire-1", "wire-2"]


@pytest.mark.parametrize("reconcile", [merge_session_messages_append_only, state_db_delta_after_context])
@pytest.mark.parametrize("other_call", [
    None,
    {"id": "b", "function": {"name": "list", "arguments": "{}"}},
    {"id": "a", "function": {"name": "read", "arguments": "{}"}},
    {"id": "a", "function": {"name": "list", "arguments": '{"limit":2}'}},
])
def test_conflicting_tool_replies_cannot_anchor_a_prompt(reconcile, other_call):
    sidecar = _turn(100.9, 105.5, reply="")
    state = _turn(101.1, 105.1, reply="", api_content=WIRE, row_id=1)
    sidecar[1]["tool_calls"] = [{"id": "a", "function": {"name": "list", "arguments": "{}"}}]
    if other_call:
        state[1]["tool_calls"] = [other_call]

    reconcile(sidecar, state)

    assert "api_content" not in sidecar[0]


def test_issue9435_reply_outside_same_second_is_not_an_anchor():
    sidecar = _turn(100.9, 105.9)
    state = _turn(101.1, 106.1, api_content=WIRE, row_id=1)

    merged = merge_session_messages_append_only(sidecar, state)

    assert sidecar[0].get("api_content") is None
    assert [message.get("api_content") for message in merged if message["role"] == "user"] == [
        None,
        WIRE,
    ]


def test_issue9435_ambiguous_reply_anchor_fails_closed():
    sidecar = _turn(100.9, 105.5, reply="same")
    state = _turn(101.1, 105.1, reply="same", api_content=WIRE, row_id=1) + [
        {"role": "assistant", "content": "same", "timestamp": 105.3}
    ]

    merge_session_messages_append_only(sidecar, state)

    assert sidecar[0].get("api_content") is None


def test_issue9435_conflicting_sidecar_payload_is_not_overwritten():
    sidecar = _turn(100.9, 105.5, api_content="sidecar-wire")
    state = _turn(101.1, 105.1, api_content="agent-wire", row_id=1)

    merged = merge_session_messages_append_only(sidecar, state)

    assert sidecar[0]["api_content"] == "sidecar-wire"
    assert [message.get("api_content") for message in merged if message["role"] == "user"] == [
        "sidecar-wire",
        "agent-wire",
    ]


_SESSION_GET_SCRIPT = r'''
import copy, json, logging, os, sqlite3, sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

logging.disable(logging.CRITICAL)
prompt, wire, sid = sys.argv[1], sys.argv[2], "issue9435"
with sqlite3.connect(Path(os.environ["HERMES_HOME"]) / "state.db") as db:
    db.executescript("""
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,
            timestamp REAL, active INTEGER, message_uid TEXT, display_kind TEXT,
            display_metadata TEXT, api_content TEXT);
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, source TEXT, parent_session_id TEXT,
            started_at REAL, ended_at REAL, end_reason TEXT, model_config TEXT);
        CREATE TABLE schema_version (version INTEGER);
        INSERT INTO schema_version VALUES (33);
    """)
    db.execute("INSERT INTO sessions(id, source) VALUES (?, ?)", (sid, "api_server"))
    db.execute(
        "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (101, sid, "user", prompt, 1700000001.1, 1, "synthetic-user-uid",
         "internal_notification",
         json.dumps({"gateway_input_owner": "synthetic-owner", "submission_id": "run_synthetic"}),
         wire),
    )
    db.execute(
        "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (102, sid, "assistant", "Synthetic answer.", 1700000005.1, 1,
         "synthetic-answer-uid", None, None, None),
    )

from api import models, routes

sidecar = [
    {"role": "user", "content": prompt, "timestamp": 1700000000.9,
     "_active_turn_token": "synthetic-stream:1700000000.9"},
    {"role": "assistant", "content": "Synthetic answer.", "timestamp": 1700000005.5, "id": 2},
]
context = copy.deepcopy(sidecar)
context[0]["id"] = 1
models.SESSION_DIR.mkdir(parents=True, exist_ok=True)
session = models.Session(
    session_id=sid, title="Synthetic session", workspace=os.environ["HOME"],
    model="synthetic-no-provider", profile="default", messages=sidecar,
    context_messages=context, created_at=1700000000.0, updated_at=1700000005.5,
)
session.save()
models.SESSIONS[sid] = session
responses = []
routes.j = lambda _handler, payload, status=200, **_kwargs: responses.append((status, payload)) or True
handler = SimpleNamespace(headers={}, client_address=("127.0.0.1", 0))
result = {}
for limit in ("all", "30"):
    routes._handle_session_get(handler, urlparse(
        f"/api/session?session_id={sid}&messages=1&resolve_model=0&msg_limit={limit}"
    ))
    status, payload = responses[-1]
    result[limit] = [status, [m["role"] for m in payload["session"]["messages"]]]
print(json.dumps(result))
'''


def test_issue9435_persisted_session_get_returns_one_user_turn(tmp_path):
    # Drop the suite's HERMES_* routing so the child reads only this fixture.
    env = {key: value for key, value in os.environ.items() if not key.startswith("HERMES")}
    for name in ("HOME", "HERMES_HOME", "HERMES_WEBUI_STATE_DIR"):
        path = tmp_path / name.lower()
        path.mkdir()
        env[name] = str(path)
    env["PYTHONPATH"] = str(REPO_ROOT)

    completed = subprocess.run(
        [sys.executable, "-c", _SESSION_GET_SCRIPT, PROMPT, WIRE],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr[-2000:]
    result = json.loads(completed.stdout.strip().splitlines()[-1])
    assert result == {
        "all": [200, ["user", "assistant"]],
        "30": [200, ["user", "assistant"]],
    }


@pytest.mark.parametrize("reconcile", [merge_session_messages_append_only, state_db_delta_after_context])
@pytest.mark.parametrize("identity", ["id", "_state_db_row_id"])
def test_shared_reply_identity_outside_bucket_blocks_wrong_repeat(reconcile, identity):
    sidecar = _turn(103.9, 105.1) + _turn(105.2, 106.1)
    state = _turn(103.8, 104.9) + _turn(104.95, 105.95, api_content=WIRE)
    sidecar[3][identity] = state[3][identity] = 42

    reconcile(sidecar, state)

    assert "api_content" not in sidecar[0]
