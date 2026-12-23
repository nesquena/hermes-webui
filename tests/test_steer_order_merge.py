from api.streaming import _merge_display_messages_after_agent_result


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
