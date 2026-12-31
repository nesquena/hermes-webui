from api.streaming import _merge_display_messages_after_agent_result
from api.models import merge_session_messages_append_only, _repair_steer_durable_order


def test_previous_turn_steers_stay_ahead_of_new_prompt():
    # Joe's order bug: the newest prompt was appended to the agent context
    # while the previous turn was still draining its steers, so the merge
    # placed the new user row BEFORE the previous turn's steer rows.
    previous_display = [
        {"role": "user", "content": "previous prompt"},
        {"role": "assistant", "content": "previous answer"},
        {"role": "user", "content": "steer one", "display_kind": "steer"},
        {"role": "user", "content": "steer two", "display_kind": "steer"},
        {"role": "user", "content": "steer three", "display_kind": "steer"},
    ]
    previous_context = list(previous_display)
    # Agent result arrives with the NEW prompt before the previous steers.
    result_messages = [
        {"role": "user", "content": "newest prompt"},
        {"role": "user", "content": "steer one", "display_kind": "steer"},
        {"role": "user", "content": "steer two", "display_kind": "steer"},
        {"role": "user", "content": "steer three", "display_kind": "steer"},
        {"role": "assistant", "content": "newest answer"},
    ]
    merged = _merge_display_messages_after_agent_result(
        previous_display, previous_context, result_messages, "newest prompt",
    )
    contents = [m["content"] for m in merged]
    assert contents.index("steer one") < contents.index("newest prompt")
    assert contents.index("steer two") < contents.index("newest prompt")
    assert contents.index("steer three") < contents.index("newest prompt")
    assert contents.index("newest prompt") < contents.index("newest answer")


def test_current_turn_steer_stays_after_prompt():
    # A steer entered during THIS turn (not in previous_display) must stay
    # after the new prompt, not be moved ahead of it.
    previous_display = [
        {"role": "user", "content": "previous prompt"},
        {"role": "assistant", "content": "previous answer"},
    ]
    previous_context = list(previous_display)
    result_messages = [
        {"role": "user", "content": "newest prompt"},
        {"role": "user", "content": "this turn steer", "display_kind": "steer"},
        {"role": "assistant", "content": "newest answer"},
    ]
    merged = _merge_display_messages_after_agent_result(
        previous_display, previous_context, result_messages, "newest prompt",
    )
    contents = [m["content"] for m in merged]
    assert contents.index("newest prompt") < contents.index("this turn steer")


def test_state_db_steer_stays_before_its_response_despite_timestamp_skew():
    """Durable steer order wins over sub-second clock skew during recovery."""
    prompt = {"role": "user", "content": "prompt", "timestamp": 1.0}
    initial = {"role": "assistant", "content": "initial", "timestamp": 2.0}
    response = {"role": "assistant", "content": "response", "timestamp": 3.0}
    steer = {
        "role": "user",
        "content": "steer",
        "display_kind": "steer",
        "timestamp": 4.0,
    }

    # The sidecar already has the streamed response. state.db has the durable
    # sequence prompt -> initial -> steer -> response, although the response's
    # timestamp is slightly earlier than the steer's.
    merged = merge_session_messages_append_only(
        [prompt, initial, response],
        [prompt, initial, steer, response],
        incoming_provenance="state_db",
    )

    assert [m["content"] for m in merged] == ["prompt", "initial", "steer", "response"]


def test_multiple_steers_use_durable_order_across_marker_variants():
    prompt = {"role": "user", "content": "prompt", "timestamp": 1.0}
    initial = {"role": "assistant", "content": "initial", "timestamp": 2.0}
    response1 = {"role": "assistant", "content": "response1", "timestamp": 3.0}
    response2 = {"role": "assistant", "content": "response2", "timestamp": 6.0}

    def raw_steer(text, timestamp):
        return {
            "role": "user",
            "content": f"[OUT-OF-BAND USER MESSAGE — direct]\n{text}\n[/OUT-OF-BAND USER MESSAGE]",
            "timestamp": timestamp,
        }

    raw1 = raw_steer("steer1", 4.0)
    raw2 = raw_steer("steer2", 5.0)
    clean1 = {"role": "user", "content": "steer1", "display_kind": "steer", "timestamp": 4.0}
    clean2 = {"role": "user", "content": "steer2", "display_kind": "steer", "timestamp": 5.0}

    # Both cleaned steer rows are already in the sidecar, but steer2 was
    # chronologically placed after response2. The raw state.db rows are the
    # durable sequence and must determine the final order.
    merged = merge_session_messages_append_only(
        [prompt, initial, clean1, response1, response2, clean2],
        [prompt, initial, raw1, response1, raw2, response2],
        incoming_provenance="state_db",
    )

    assert [m["content"] for m in merged] == [
        "prompt", "initial", "steer1", "response1", "steer2", "response2"
    ]


def test_older_identical_steer_cannot_capture_newer_duplicate_group():
    old_response = {"role": "assistant", "content": "old response", "timestamp": 2.0}
    new_response = {"role": "assistant", "content": "new response", "timestamp": 11.0}
    old_steer = {"role": "user", "content": "steer", "timestamp": 1.0, "display_kind": "steer"}
    new_steer = {"role": "user", "content": "steer", "timestamp": 10.0, "display_kind": "steer"}
    duplicate_a = {"role": "user", "content": "steer", "timestamp": 10.0, "display_kind": "steer", "steer_id": "new"}
    duplicate_b = {"role": "user", "content": "steer", "timestamp": 10.0, "display_kind": "steer", "steer_id": "new"}
    messages = [old_response, new_response, duplicate_a, duplicate_b]

    _repair_steer_durable_order(
        messages,
        [old_steer, old_response, new_steer, new_response],
    )

    # The old steer has a different timestamp and must not move the newer
    # duplicate group ahead of the old response. The new steer still moves
    # ahead of its own response.
    assert [m["content"] for m in messages] == [
        "old response", "steer", "steer", "new response"
    ]


def test_adjacent_steers_keep_durable_order_when_response_is_first():
    response = {"role": "assistant", "content": "response", "timestamp": 1.0}
    steer_a = {
        "role": "user",
        "content": "steer A",
        "display_kind": "steer",
        "timestamp": 2.0,
        "steer_id": "1",
    }
    steer_b = {
        "role": "user",
        "content": "steer B",
        "display_kind": "steer",
        "timestamp": 3.0,
        "steer_id": "2",
    }
    messages = [response, steer_a, steer_b]

    _repair_steer_durable_order(messages, [steer_a, steer_b, response])

    assert [m["content"] for m in messages] == ["steer A", "steer B", "response"]


def test_unidentified_duplicate_steers_are_not_moved_as_a_group():
    response = {"role": "assistant", "content": "response", "timestamp": 3.0}
    steer = {
        "role": "user",
        "content": "steer",
        "display_kind": "steer",
        "timestamp": 4.0,
    }
    messages = [response, dict(steer), dict(steer)]

    _repair_steer_durable_order(messages, [steer, response])

    # Without a shared steer_id, identical rows are ambiguous and must not be
    # guessed into a duplicate group ahead of the response.
    assert [m["content"] for m in messages] == ["response", "steer", "steer"]
