"""A persisted native-image turn can lose the per-turn token on its rich row.

#7754 paired the Agent's rich context row with its state.db scalar mirror
through ``_active_turn_token`` / ``_webui_trusted_agent_input_text``. A
sidecar that only kept those stamps on the submitted checkpoint leaves the
rich row unpaired, so the state.db mirror renders in the user bubble and
exposes the recall/plugin notes. The durable row id plus the exact timestamp
still prove the pairing.
"""

import copy

from api.models import reconciled_state_db_messages_for_session
from api.streaming import _sanitize_messages_for_agent

from tests.test_native_image_turn_display_context import (
    PLUGIN_NOTE,
    RECALL_NOTE,
    _settle_image_turn,
)

TIMESTAMP = 950.0


def _legacy_unpaired_image_turn():
    """Settle a real image turn, then reproduce the persisted legacy shape."""
    session, identity, api_content = _settle_image_turn(
        timestamp=TIMESTAMP,
        agent_row_id=41,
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
        "_state_db_row_id": 41,
    })
    session.messages.append({
        "role": "user",
        "content": copy.deepcopy(context_rich["content"]),
        "timestamp": TIMESTAMP,
        "_row_id": 41,
    })

    state_row = {
        "role": "user",
        "content": mirror,
        "timestamp": TIMESTAMP,
        "_state_db_row_id": 41,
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
