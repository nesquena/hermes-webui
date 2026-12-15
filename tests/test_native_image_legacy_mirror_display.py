"""A persisted native-image turn can lose the per-turn token on its rich row.

#7754 paired the Agent's rich context row with its state.db scalar mirror
through ``_active_turn_token`` / ``_webui_trusted_agent_input_text``. A
sidecar that only kept those stamps on the submitted checkpoint leaves the
rich row unpaired, so the state.db mirror renders in the user bubble and
exposes the recall/plugin notes. The durable row id plus the exact timestamp
still prove the pairing.
"""

import copy
import json
from types import SimpleNamespace

import pytest

from api.models import reconciled_state_db_messages_for_session
from api.streaming import _sanitize_messages_for_agent

from tests.test_native_image_turn_display_context import (
    PLUGIN_NOTE,
    RECALL_NOTE,
    _settle_image_turn,
)

TIMESTAMP = 950.0


def _legacy_unpaired_image_turn(agent_row_id=41):
    """Settle a real image turn, then reproduce the persisted legacy shape."""
    session, identity, api_content = _settle_image_turn(
        timestamp=TIMESTAMP,
        agent_row_id=agent_row_id,
        extra_text=(RECALL_NOTE, PLUGIN_NOTE),
    )
    token = identity["token"]
    display_owner = next(
        message for message in session.messages
        if message.get("_active_turn_token") == token
    )
    context_rich = next(
        message for message in session.context_messages
        if message.get("role") == "user"
        and isinstance(message.get("content"), list)
    )
    mirror = "\n".join(
        "[screenshot]" if part.get("type") == "image_url" else part["text"]
        for part in context_rich["content"]
    )

    # Persisted shape: the token survives only on the clean submitted
    # checkpoint, the rich context row has none (and no trusted input text).
    context_rich.pop("_active_turn_token", None)
    context_rich.pop("_webui_trusted_agent_input_text", None)
    context_clean = {
        "role": "user",
        "content": display_owner["content"],
        "timestamp": TIMESTAMP,
        "_active_turn_token": token,
    }
    if display_owner.get("attachments"):
        context_clean["attachments"] = copy.deepcopy(display_owner["attachments"])
    rich_index = session.context_messages.index(context_rich)
    session.context_messages.insert(rich_index, context_clean)

    # The display sidecar also kept the scalar state mirror and a rich copy.
    session.messages.append({
        "role": "user",
        "content": mirror,
        "timestamp": TIMESTAMP,
        "_state_db_row_id": agent_row_id,
    })
    session.messages.append({
        "role": "user",
        "content": copy.deepcopy(context_rich["content"]),
        "timestamp": TIMESTAMP,
        "_row_id": agent_row_id,
    })

    state_row = {
        "role": "user",
        "content": mirror,
        "timestamp": TIMESTAMP,
        "_state_db_row_id": agent_row_id,
    }
    return session, state_row, mirror, api_content


def _turn_user_rows(messages):
    return [
        message for message in messages
        if isinstance(message, dict)
        and message.get("role") == "user"
        and message.get("timestamp") == TIMESTAMP
    ]


def test_unpaired_rich_row_keeps_one_clean_user_bubble():
    session, state_row, mirror, api_content = _legacy_unpaired_image_turn()
    display = reconciled_state_db_messages_for_session(
        session,
        state_messages=[state_row],
    )
    rows = _turn_user_rows(display)
    assert len(rows) == 1
    assert rows[0]["content"] == "Describe this image"
    assert RECALL_NOTE not in str(rows[0]["content"])
    assert PLUGIN_NOTE not in str(rows[0]["content"])


def test_unpaired_rich_row_stays_in_model_context_replay():
    session, state_row, mirror, api_content = _legacy_unpaired_image_turn()
    context = reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=[state_row],
    )
    replay = _sanitize_messages_for_agent(context)
    rich_rows = [
        message for message in replay
        if message.get("role") == "user" and isinstance(message.get("content"), list)
    ]
    assert len(rich_rows) == 1
    assert RECALL_NOTE in str(rich_rows[0]["content"])
    assert rich_rows[0].get("api_content") == api_content


def test_unpaired_rich_row_without_row_identity_stays_visible():
    """No durable row id = no proof: the mirror must not be collapsed."""
    session, state_row, mirror, _ = _legacy_unpaired_image_turn()
    session.messages = [
        message for message in session.messages
        if message.get("role") != "user" or message.get("_active_turn_token")
    ]
    display = reconciled_state_db_messages_for_session(
        session,
        state_messages=[{**state_row, "_state_db_row_id": None}],
    )
    rows = _turn_user_rows(display)
    assert any(message.get("content") == mirror for message in rows)


def test_unpaired_rich_row_pairs_state_mirror_for_suppression():
    import api.models as models

    session, state_row, mirror, _ = _legacy_unpaired_image_turn()
    suppressed = models._suppress_native_image_display_mirrors(
        session,
        [state_row],
    )
    assert suppressed == []


def test_prefer_context_empty_context_keeps_rich_image_copy_in_replay():
    """prefer_context=True must never apply the display-only collapse."""
    session, state_row, mirror, api_content = _legacy_unpaired_image_turn()
    session.context_messages = []
    context = reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=[state_row],
    )
    replay = _sanitize_messages_for_agent(context)
    rich_rows = [
        message for message in replay
        if message.get("role") == "user"
        and isinstance(message.get("content"), list)
    ]
    assert len(rich_rows) == 1
    assert RECALL_NOTE in str(rich_rows[0]["content"])
    assert any(
        part.get("type") == "image_url"
        for part in rich_rows[0]["content"]
    )


@pytest.mark.parametrize("msg_limit", [None, 5])
def test_get_session_hides_unpaired_legacy_rows_in_full_and_limited_paths(
    monkeypatch, tmp_path, msg_limit,
):
    import api.config
    import api.models as models
    import api.session_ops
    from api import routes
    from tests.test_native_image_turn_display_context import _write_state_db

    session_id = f"native-image-legacy-route-{msg_limit}"
    seed, state_row, mirror, _ = _legacy_unpaired_image_turn(agent_row_id=1)
    db_path = tmp_path / "state.db"
    _write_state_db(db_path, session_id, [(mirror, TIMESTAMP, None)])
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(routes, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: db_path)
    session = models.Session(
        session_id=session_id,
        workspace="/fixture",
        model="fixture-model",
        context_length=128_000,
        messages=seed.messages,
        context_messages=seed.context_messages,
        source_tag="webui",
        session_source="webui",
    )
    session.save(skip_index=True)
    with models.LOCK:
        models.SESSIONS.pop(session_id, None)

    monkeypatch.setattr(routes, "_session_visible_to_active_profile", lambda *_: True)
    monkeypatch.setattr(routes, "_active_stream_ids", lambda: set())
    monkeypatch.setattr(routes, "_lookup_cli_session_metadata", lambda *_: {})
    monkeypatch.setattr(routes, "find_run_summary", lambda *_: None)
    monkeypatch.setattr(api.config, "load_settings", lambda: {"api_redact_enabled": False})
    monkeypatch.setattr(api.session_ops, "regeneration_state", lambda _session: ([], []))
    monkeypatch.setattr(
        api.session_ops,
        "regeneration_authority",
        lambda *_args, **_kwargs: None,
    )
    response = {}
    monkeypatch.setattr(
        routes,
        "j",
        lambda _handler, payload, status=200, **_kwargs: (
            response.update(payload=payload, status=status) or payload
        ),
    )
    query = f"session_id={session_id}&resolve_model=0"
    if msg_limit is not None:
        query += f"&msg_limit={msg_limit}"
    routes._handle_session_get(None, SimpleNamespace(path="/api/session", query=query))

    assert response["status"] == 200
    public_messages = response["payload"]["session"]["messages"]
    turn_rows = [
        message for message in public_messages
        if message.get("role") == "user"
        and message.get("timestamp") == TIMESTAMP
    ]
    assert len(turn_rows) == 1
    assert turn_rows[0]["content"] == "Describe this image"
    dumped = json.dumps(public_messages)
    assert RECALL_NOTE not in dumped
    assert PLUGIN_NOTE not in dumped
    assert mirror not in dumped
