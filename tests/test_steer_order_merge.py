from api.streaming import _merge_display_messages_after_agent_result
from api.models import merge_session_messages_append_only, _repair_steer_durable_order

SESSION = "session-a"


def _steer(text, steer_id, timestamp, *, session_id=SESSION, oob=False):
    content = text
    if oob:
        content = f"[OUT-OF-BAND USER MESSAGE — direct]\n{text}\n[/OUT-OF-BAND USER MESSAGE]"
    return {
        "role": "user",
        "content": content,
        "display_kind": None if oob else "steer",
        "timestamp": timestamp,
        "session_id": session_id,
        "steer_id": steer_id,
    }


def _merge_display(previous_display, previous_context, result_messages, prompt):
    return _merge_display_messages_after_agent_result(
        previous_display,
        previous_context,
        result_messages,
        prompt,
        session_id=SESSION,
    )


def test_previous_turn_steers_stay_ahead_of_new_prompt():
    # Joe's order bug: the newest prompt was appended to the agent context
    # while the previous turn was still draining its steers.  Each replayed
    # steer has the same composite identity as its display copy.
    previous_display = [
        {"role": "user", "content": "previous prompt"},
        {"role": "assistant", "content": "previous answer"},
        _steer("steer one", "old-1", 3.0),
        _steer("steer two", "old-2", 4.0),
        _steer("steer three", "old-3", 5.0),
    ]
    previous_context = list(previous_display)
    result_messages = [
        {"role": "user", "content": "newest prompt"},
        _steer("steer one", "old-1", 3.0),
        _steer("steer two", "old-2", 4.0),
        _steer("steer three", "old-3", 5.0),
        {"role": "assistant", "content": "newest answer"},
    ]
    merged = _merge_display(previous_display, previous_context, result_messages, "newest prompt")
    contents = [m["content"] for m in merged]
    assert contents.index("steer one") < contents.index("newest prompt")
    assert contents.index("steer two") < contents.index("newest prompt")
    assert contents.index("steer three") < contents.index("newest prompt")
    assert contents.index("newest prompt") < contents.index("newest answer")


def test_current_turn_steer_stays_after_prompt():
    previous_display = [
        {"role": "user", "content": "previous prompt"},
        {"role": "assistant", "content": "previous answer"},
    ]
    previous_context = list(previous_display)
    result_messages = [
        {"role": "user", "content": "newest prompt"},
        _steer("this turn steer", "current-1", 4.0),
        {"role": "assistant", "content": "newest answer"},
    ]
    merged = _merge_display(previous_display, previous_context, result_messages, "newest prompt")
    contents = [m["content"] for m in merged]
    assert contents.index("newest prompt") < contents.index("this turn steer")


def test_state_db_steer_stays_before_its_response_despite_timestamp_skew():
    """Durable order wins over sub-second clock skew during recovery."""
    prompt = {"role": "user", "content": "prompt", "timestamp": 1.0}
    initial = {"role": "assistant", "content": "initial", "timestamp": 2.0}
    response = {"role": "assistant", "content": "response", "timestamp": 3.0}
    steer = _steer("steer", "durable-1", 4.0)

    merged = merge_session_messages_append_only(
        [prompt, initial, response],
        [prompt, initial, steer, response],
        session_id=SESSION,
        incoming_provenance="state_db",
    )

    assert [m["content"] for m in merged] == ["prompt", "initial", "steer", "response"]


def test_multiple_steers_use_durable_order_across_marker_variants():
    prompt = {"role": "user", "content": "prompt", "timestamp": 1.0}
    initial = {"role": "assistant", "content": "initial", "timestamp": 2.0}
    response1 = {"role": "assistant", "content": "response1", "timestamp": 3.0}
    response2 = {"role": "assistant", "content": "response2", "timestamp": 6.0}

    raw1 = _steer("steer1", "durable-1", 4.0, oob=True)
    raw2 = _steer("steer2", "durable-2", 5.0, oob=True)
    clean1 = _steer("steer1", "durable-1", 4.0)
    clean2 = _steer("steer2", "durable-2", 5.0)

    merged = merge_session_messages_append_only(
        [prompt, initial, clean1, response1, response2, clean2],
        [prompt, initial, raw1, response1, raw2, response2],
        session_id=SESSION,
        incoming_provenance="state_db",
    )

    assert [m["content"] for m in merged] == [
        "prompt", "initial", "steer1", "response1", "steer2", "response2"
    ]


def test_older_identical_steer_cannot_capture_newer_duplicate_group():
    old_response = {"role": "assistant", "content": "old response", "timestamp": 2.0}
    new_response = {"role": "assistant", "content": "new response", "timestamp": 11.0}
    old_steer = _steer("steer", "old", 1.0)
    new_steer = _steer("steer", "new", 10.0)
    duplicate_a = _steer("steer", "new", 10.0)
    duplicate_b = _steer("steer", "new", 10.0)
    messages = [old_response, new_response, duplicate_a, duplicate_b]

    _repair_steer_durable_order(
        messages,
        [old_steer, old_response, new_steer, new_response],
        session_id=SESSION,
    )

    assert [m["content"] for m in messages] == [
        "old response", "steer", "steer", "new response"
    ]


def test_adjacent_steers_keep_durable_order_when_response_is_first():
    response = {"role": "assistant", "content": "response", "timestamp": 1.0}
    steer_a = _steer("steer A", "1", 2.0)
    steer_b = _steer("steer B", "2", 3.0)
    messages = [response, steer_a, steer_b]

    _repair_steer_durable_order(messages, [steer_a, steer_b, response], session_id=SESSION)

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

    # Without a composite identity, identical rows are ambiguous and must not
    # be guessed into a duplicate group ahead of the response.
    assert [m["content"] for m in messages] == ["response", "steer", "steer"]


def test_new_same_text_steer_is_not_dropped_because_an_old_turn_has_it():
    previous_display = [
        {"role": "user", "content": "old prompt", "timestamp": 1.0},
        {"role": "assistant", "content": "old answer", "timestamp": 2.0},
        _steer("Steer 1", "old", 3.0),
    ]
    previous_context = list(previous_display)
    result_messages = previous_display + [
        {"role": "user", "content": "new prompt", "timestamp": 4.0},
        _steer("Steer 1", "new", 5.0),
        {"role": "assistant", "content": "new answer", "timestamp": 6.0},
    ]

    merged = _merge_display(previous_display, previous_context, result_messages, "new prompt")

    assert [m.get("steer_id") for m in merged if m.get("display_kind") == "steer"] == ["old", "new"]
    assert [m["content"] for m in merged] == [
        "old prompt", "old answer", "Steer 1", "new prompt", "Steer 1", "new answer",
    ]
