"""Regression coverage for large-session fuzzy duplicate matching."""

from __future__ import annotations

import pytest


def _visible_keys(count: int) -> set[tuple]:
    return {("assistant", f"message {idx}", "") for idx in range(count)}


def test_large_visible_set_keeps_exact_duplicate_matching():
    import api.models as models

    keys = _visible_keys(1001)
    exact = ("assistant", "message 1000", "")

    assert models._matching_visible_duplicate(exact, keys) == exact


def test_large_visible_set_skips_fuzzy_duplicate_scan(monkeypatch):
    import api.models as models

    keys = _visible_keys(1001)
    fuzzy_only = ("assistant", "message 1000 with suffix", "")

    def unexpected_lookup(_keys):
        raise AssertionError("large visible sets must not build the fuzzy lookup")

    monkeypatch.setattr(models, "_build_visible_duplicate_lookup", unexpected_lookup)

    assert models._matching_visible_duplicate(fuzzy_only, keys) is None


def test_threshold_sized_visible_set_preserves_fuzzy_recovery():
    import api.models as models

    keys = _visible_keys(1000)
    fuzzy_only = ("assistant", "message 999 with suffix", "")

    assert models._matching_visible_duplicate(fuzzy_only, keys) in keys


@pytest.mark.parametrize(
    "workspace_prefix",
    ("[Workspace::v1: /tmp/project]", "[Workspace: /tmp/project]"),
)
def test_large_merge_dedupes_workspace_prefixed_middle_replay(workspace_prefix):
    import api.models as models

    sidecar = [
        {
            "role": "user" if idx % 2 == 0 else "assistant",
            "content": f"message {idx}",
            "timestamp": float(idx),
        }
        for idx in range(1000)
    ]
    sidecar.insert(
        500,
        {"role": "user", "content": "canonical prompt", "timestamp": 499.5},
    )
    sidecar.append(
        {"role": "assistant", "content": "final assistant", "timestamp": 1001.0}
    )
    state_replay = [
        {
            "role": "user",
            "content": f"{workspace_prefix}\ncanonical prompt",
            "timestamp": 2000.0,
        }
    ]

    merged = models.merge_session_messages_append_only(sidecar, state_replay)

    assert len(merged) == len(sidecar)
    assert merged[-1]["role"] == "assistant"
    assert merged[-1]["content"] == "final assistant"


def test_large_merge_preserves_literal_workspace_prefix_as_distinct_turn():
    import api.models as models

    trailing_text = "same trailing text"
    literal_sidecar_text = f"[Workspace: user typed this literally]\n{trailing_text}"
    sidecar = [
        {
            "role": "user" if idx % 2 == 0 else "assistant",
            "content": f"message {idx}",
            "timestamp": float(idx),
        }
        for idx in range(1000)
    ]
    sidecar.insert(
        500,
        {"role": "user", "content": literal_sidecar_text, "timestamp": 499.5},
    )
    sidecar.append(
        {"role": "assistant", "content": "stale assistant tail", "timestamp": 1001.0}
    )
    distinct_state_turn = {
        "role": "user",
        "content": f"[Workspace::v1: /tmp/actual]\n{trailing_text}",
        "timestamp": 2000.0,
    }

    merged = models.merge_session_messages_append_only(
        sidecar,
        [distinct_state_turn],
    )

    assert len(merged) == len(sidecar) + 1
    assert any(message.get("content") == literal_sidecar_text for message in merged)
    assert merged[-1] is distinct_state_turn


def test_small_visible_set_preserves_fuzzy_recovery():
    import api.models as models

    keys = {("assistant", "canonical answer", "")}
    fuzzy_only = ("assistant", "canonical answer with suffix", "")

    assert models._matching_visible_duplicate(fuzzy_only, keys) in keys


# ---------------------------------------------------------------------------
# #9368: containment must not absorb genuinely newer rows
# ---------------------------------------------------------------------------


def test_matching_visible_duplicate_rejects_containment_for_new_row():
    """#9368: a newer row whose text contains an earlier row's text is NOT a
    duplicate — it is a genuinely new row that must be merged.
    """
    import api.models as models

    # Existing row: short reply
    keys = {("user", "yes", "")}
    # New row: longer instruction that happens to contain "yes"
    new_row = ("user", "yes, push it to the release branch", "")

    assert models._matching_visible_duplicate(new_row, keys) is None


def test_matching_visible_duplicate_rejects_reverse_containment_for_new_row():
    """#9368: a newer row whose text is contained in an earlier row's text is
    NOT a duplicate — it is a genuinely new row that must be merged.
    """
    import api.models as models

    # Existing row: longer instruction
    keys = {("user", "yes, push it to the release branch", "")}
    # New row: short reply that happens to be contained in the earlier row
    new_row = ("user", "yes", "")

    assert models._matching_visible_duplicate(new_row, keys) is None


def test_matching_visible_duplicate_rejects_token_containment_for_new_row():
    """#9368: loose token containment must not absorb a new row whose tokens
    happen to contain an earlier row's tokens.
    """
    import api.models as models

    # Existing row: "ok"
    keys = {("user", "ok", "")}
    # New row: "Let's check the token budget…" — loose tokens contain "ok"
    # inside "token", but this is a genuinely new instruction.
    new_row = ("user", "Let's check the token budget…", "")

    assert models._matching_visible_duplicate(new_row, keys) is None


def test_matching_visible_duplicate_keeps_exact_replay():
    """#9368: an exact replay of an existing row is still absorbed — the fix
    must not break the legitimate dedup case.
    """
    import api.models as models

    keys = {("user", "yes", "")}
    replay = ("user", "yes", "")

    assert models._matching_visible_duplicate(replay, keys) in keys


def test_matching_visible_duplicate_keeps_near_equal_replay():
    """#9368: a near-equal replay (minor whitespace/case difference) is still
    absorbed — the fix must not break legitimate fuzzy recovery.
    """
    import api.models as models

    keys = {("user", "yes, push it", "")}
    near_equal = ("user", "  yes, push it  ", "")

    assert models._matching_visible_duplicate(near_equal, keys) in keys


@pytest.mark.parametrize(
    "role,old_content,new_content,extra",
    (
        (
            "user",
            "review the plan",
            "review the plan and then run the deployment checks",
            {},
        ),
        (
            "assistant",
            "review the plan",
            "review the plan and then run the deployment checks",
            {},
        ),
        (
            "tool",
            "review the plan",
            "review the plan and then run the deployment checks",
            {"tool_call_id": "new-tool-call"},
        ),
    ),
)
def test_merge_preserves_longer_containment_as_new_row(
    role, old_content, new_content, extra
):
    """Containment alone must not hide a genuinely newer merged row."""
    import api.models as models

    old_extra = {"tool_call_id": "old-tool-call"} if role == "tool" else {}
    sidecar = [
        {"role": role, "content": old_content, "timestamp": 100, **old_extra},
        {"role": "assistant", "content": "settled answer", "timestamp": 101},
    ]
    incoming = {"role": role, "content": new_content, "timestamp": 200, **extra}

    merged = models.merge_session_messages_append_only(sidecar, [incoming])

    assert merged[-1] is incoming
    assert sum(message.get("content") == new_content for message in merged) == 1


@pytest.mark.parametrize(
    "incoming_content",
    ("review the plan", "  Review   the plan  "),
)
def test_merge_keeps_exact_and_near_equal_replay_controls(incoming_content):
    import api.models as models

    sidecar = [
        {"role": "user", "content": "review the plan", "timestamp": 100},
        {"role": "assistant", "content": "settled answer", "timestamp": 101},
    ]
    incoming = {"role": "user", "content": incoming_content, "timestamp": 200}

    merged = models.merge_session_messages_append_only(sidecar, [incoming])

    assert len(merged) == len(sidecar)
    assert merged[-1]["content"] == "settled answer"


# ---------------------------------------------------------------------------
# #9368 follow-up: the containment gate must still absorb the PROTOCOL
# PROJECTIONS the two stores legitimately differ by.  Refusing every
# containment also refuses those, and the row is then merged twice.
# ---------------------------------------------------------------------------


def test_merge_absorbs_native_image_protocol_projection():
    """state.db keeps the visible text plus one ``[screenshot]`` token.

    The sidecar owns the structured content, the Agent store owns the scalar
    mirror.  They are one row, so the merge must keep a single user row.
    """
    import api.models as models

    sidecar = [
        {
            "role": "user",
            "content": "Describe this image",
            "timestamp": 900.0,
            "attachments": [
                {"name": "sample.png", "mime": "image/png", "is_image": True}
            ],
        }
    ]
    incoming = {
        "role": "user",
        "content": (
            "[Workspace::v1: /fixture] Describe this image [screenshot] "
            "Recall note: the sample is neutral."
        ),
        "timestamp": 900.0,
        "_state_db_row_id": 1,
    }

    merged = models.merge_session_messages_append_only(sidecar, [incoming])

    users = [message for message in merged if message.get("role") == "user"]
    assert len(users) == 1, [message.get("content") for message in users]


def test_merge_absorbs_workspace_prefix_protocol_projection():
    """The bare ``[Workspace::v1: …]`` prompt wrapper is one row seen twice."""
    import api.models as models

    sidecar = [
        {"role": "user", "content": "noch weitere prs?", "timestamp": 900.0},
    ]
    incoming = {
        "role": "user",
        "content": "[Workspace::v1: /fixture] noch weitere prs?",
        "timestamp": 900.0,
        "_state_db_row_id": 7,
    }

    merged = models.merge_session_messages_append_only(sidecar, [incoming])

    users = [message for message in merged if message.get("role") == "user"]
    assert len(users) == 1, [message.get("content") for message in users]


def test_screenshot_token_in_user_prose_is_not_a_protocol_projection():
    """A user message that merely mentions ``[screenshot]`` proves nothing.

    Absorbing such a row would drop a genuinely newer turn from the model
    history (#9368).
    """
    import api.models as models

    sidecar = [
        {
            "role": "user",
            "content": "please include the [screenshot] in your answer",
            "timestamp": 100.0,
        }
    ]
    incoming = {
        "role": "user",
        "content": (
            "please include the [screenshot] in your answer [screenshot] "
            "and add more detail"
        ),
        "timestamp": 200.0,
    }

    merged = models.merge_session_messages_append_only(sidecar, [incoming])

    assert any(
        message.get("content") == incoming["content"] for message in merged
    ), [message.get("content") for message in merged]


def test_compaction_card_next_to_unrelated_row_is_not_a_projection():
    """A synthetic card beside an unrelated newer row is two rows.

    The card marker alone proves nothing: only a card paired with the SAME
    card is one row stored twice.
    """
    import api.models as models

    sidecar = [
        {"role": "user", "content": "[Session Arc Summary] compacted"},
        {"role": "assistant", "content": "last compacted answer"},
    ]
    incoming = {
        "role": "user",
        "content": "fresh follow-up",
        "timestamp": 200.0,
    }

    merged = models.merge_session_messages_append_only(sidecar, [incoming])

    assert any(
        message.get("content") == incoming["content"] for message in merged
    ), [message.get("content") for message in merged]


# ---------------------------------------------------------------------------
# #9368 follow-up: regression coverage for the Gate-certified omission — a
# later DISTINCT message occurrence must survive reconciliation.
# ---------------------------------------------------------------------------


def test_later_distinct_message_survives_after_workspace_prefixed_replay():
    """A workspace-prefixed sidecar row plus its state replay must not absorb a
    later bare-prompt row that happens to equal the stripped visible text.

    The state row's visible key folds the workspace wrapper away while the
    sidecar's key keeps it.  The alignment probe must still recognise the
    reprojected pair (so the prefix is consumed exactly once) and must not
    consume the genuinely later row with it.
    """
    import api.models as models

    prefix = "[Workspace::v1: /fixture] "
    sidecar = [{"role": "user", "content": prefix + "mach weiter", "timestamp": 100}]
    state = [
        {"role": "user", "content": prefix + "mach weiter", "timestamp": 100},
        {"role": "user", "content": "mach weiter", "timestamp": 200},
    ]

    merged = models.merge_session_messages_append_only(sidecar, state)

    assert [(m.get("content"), m.get("timestamp")) for m in merged] == [
        (prefix + "mach weiter", 100),
        ("mach weiter", 200),
    ]


def test_two_distinct_compaction_cards_are_not_one_projection():
    """Two DIFFERENT compaction cards sharing the synthetic marker are two
    rows: the marker alone does not prove one row stored twice."""
    import api.models as models

    sidecar = [
        {"role": "user", "content": "[Session Arc Summary] compaction one alpha", "timestamp": 100},
    ]
    state = [
        {"role": "user", "content": "[Session Arc Summary] compaction one beta", "timestamp": 100},
        {"role": "user", "content": "fresh question", "timestamp": 200},
    ]

    merged = models.merge_session_messages_append_only(sidecar, state)

    assert [m.get("content") for m in merged] == [
        "[Session Arc Summary] compaction one alpha",
        "[Session Arc Summary] compaction one beta",
        "fresh question",
    ]


def test_aligned_protocol_projection_still_absorbs_the_prefixed_copy():
    """The prefix-alignment path must keep absorbing a real protocol
    projection, or the state copy of an already-visible row is merged twice."""
    import api.models as models

    prefix = "[Workspace::v1: /fixture] "
    sidecar = [
        {"role": "user", "content": "deploy now", "timestamp": 100},
        {"role": "assistant", "content": "ok", "timestamp": 101},
    ]
    state = [
        {"role": "user", "content": prefix + "deploy now", "timestamp": 100.5},
        {"role": "assistant", "content": "ok", "timestamp": 101.5},
    ]

    merged = models.merge_session_messages_append_only(sidecar, state)

    users = [m for m in merged if m.get("role") == "user"]
    assert len(users) == 1, [m.get("content") for m in users]
    assert merged[-1]["role"] == "assistant"
