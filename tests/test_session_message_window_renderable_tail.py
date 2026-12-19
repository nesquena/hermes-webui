from api.routes import _message_window_for_display


def test_initial_msg_limit_skips_trailing_tool_only_rows():
    messages = [
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "answer"},
    ] + [
        {"role": "tool", "content": f"tool result {idx}"}
        for idx in range(40)
    ]

    window, offset = _message_window_for_display(messages, msg_limit=5)

    assert [m["role"] for m in window] == ["user", "assistant"]
    assert offset == 0


def test_initial_msg_limit_skips_trailing_empty_partial_activity_rows():
    messages = [
        {"role": "user", "content": "today question", "timestamp": 200},
        {"role": "assistant", "content": "today answer", "timestamp": 201},
    ] + [
        {
            "role": "assistant",
            "content": "",
            "_partial": True,
            "timestamp": 100,
            "reasoning": f"old cancelled thinking {idx}",
            "_partial_tool_calls": [{"name": "terminal", "done": True}],
        }
        for idx in range(40)
    ]

    window, offset = _message_window_for_display(messages, msg_limit=5)

    assert [m["content"] for m in window] == ["today question", "today answer"]
    assert offset == 0


def test_msg_limit_keeps_raw_tail_when_it_has_renderable_rows():
    messages = [
        {"role": "user", "content": f"u{idx}"} if idx % 2 == 0 else {"role": "assistant", "content": f"a{idx}"}
        for idx in range(10)
    ]

    window, offset = _message_window_for_display(messages, msg_limit=4)

    assert [m["content"] for m in window] == ["u6", "a7", "u8", "a9"]
    assert offset == 6


def test_msg_before_anchors_page_before_trailing_tool_rows():
    messages = [
        {"role": "user", "content": "older"},
        {"role": "assistant", "content": "visible before tools"},
    ] + [
        {"role": "tool", "content": f"hidden {idx}"}
        for idx in range(12)
    ] + [
        {"role": "assistant", "content": "newer visible"},
    ]

    window, offset = _message_window_for_display(messages, msg_limit=3, msg_before=14)

    assert [m["role"] for m in window] == ["user", "assistant"]
    assert [m["content"] for m in window] == ["older", "visible before tools"]
    assert offset == 0


def test_all_tool_session_keeps_tail_fallback():
    messages = [
        {"role": "tool", "content": f"tool {idx}"}
        for idx in range(6)
    ]

    window, offset = _message_window_for_display(messages, msg_limit=3)

    assert [m["content"] for m in window] == ["tool 3", "tool 4", "tool 5"]
    assert offset == 3


def test_cold_load_flag_expands_window_to_fill_renderable_rows():
    """With expand_renderable=True, a tail with <limit renderables expands back.

    Tail window has 1 renderable (a9) + 4 tool rows. The existing blank-window
    fallback does NOT fire (there IS a renderable), so this exercises the NEW
    expansion path: it walks back to include 4 more renderable rows.
    """
    messages = [
        ({"role": "user", "content": f"u{i}"} if i % 2 == 0 else {"role": "assistant", "content": f"a{i}"})
        for i in range(10)
    ] + [
        {"role": "tool", "content": f"tool {idx}"}
        for idx in range(10, 14)
    ]

    window, offset = _message_window_for_display(messages, msg_limit=5, expand_renderable=True)

    # Expanded back to index 5 so the window holds 5 renderable rows (a5..a9).
    assert offset == 5
    assert [m["content"] for m in window if m["role"] != "tool"] == ["a5", "u6", "a7", "u8", "a9"]


def test_cumulative_load_earlier_counts_visible_rows_without_expand_flag():
    """The 'Load earlier' path counts user/assistant rows, not raw tool rows."""
    messages = [
        ({"role": "user", "content": f"u{i}"} if i % 2 == 0 else {"role": "assistant", "content": f"a{i}"})
        for i in range(10)
    ] + [
        {"role": "tool", "content": f"tool {idx}"}
        for idx in range(10, 14)
    ]

    # Same input as the cold-load test, but no expand flag (cumulative path).
    window, offset = _message_window_for_display(messages, msg_limit=5, expand_renderable=False)

    assert offset == 5
    assert [m["content"] for m in window] == ["a5", "u6", "a7", "u8", "a9"]


def test_cold_load_expands_but_caps_at_total_renderable():
    """Cold-load expansion stops at the session's total renderable count.

    When the whole session has fewer renderable rows than msg_limit, the
    backward walk must terminate at index 0 (not loop forever) and return the
    full source.
    """
    messages = [
        {"role": "user", "content": "only-user"},
    ] + [
        {"role": "tool", "content": f"tool {idx}"}
        for idx in range(8)
    ]

    window, offset = _message_window_for_display(messages, msg_limit=5, expand_renderable=True)

    # Only 1 renderable row in the whole session → expand back to index 0.
    assert offset == 0
    assert window[0]["content"] == "only-user"


def test_initial_msg_limit_keeps_matching_trailing_tool_result_row():
    """A role:tool result row whose tool_call_id matches the newest assistant
    tool-call must be retained in the paginated window — the renderer rebuilds
    tool cards from these rows (CLI-origin / empty S.toolCalls path), so dropping
    it leaves the card without its result snippet. (#4070 ship-review)
    """
    messages = [
        {"role": "user", "content": "do a thing"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_1", "function": {"name": "terminal", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "the result output"},
    ]

    window, offset = _message_window_for_display(messages, msg_limit=30)

    assert [m["role"] for m in window] == ["user", "assistant", "tool"]
    assert any(
        m["role"] == "tool" and m.get("tool_call_id") == "call_1" for m in window
    )
    assert offset == 0


def test_initial_msg_limit_skips_orphan_trailing_tool_rows_without_match():
    """Trailing tool rows with NO matching tool-call in the window are still
    skipped (they don't consume the visible-row budget). Guards against the
    matching-tool fix over-extending the window. (#4070 ship-review)
    """
    messages = [
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "answer"},
    ] + [
        {"role": "tool", "tool_call_id": f"orphan_{idx}", "content": f"r{idx}"}
        for idx in range(40)
    ]

    window, offset = _message_window_for_display(messages, msg_limit=5)

    assert [m["role"] for m in window] == ["user", "assistant"]
    assert offset == 0


# --- steer preservation: the bounded window must never silently drop a steer ---

def test_tail_window_extends_back_to_include_recent_steer():
    """A steer delivered before the fixed-count tail is pulled back in.

    The steer sits at index 1 of a 42-row current turn; a 30-row tail would
    start at index 12 and drop it. The steer-aware walk lowers the start so the
    steer survives. This is the bug where a long run ate the user's steer.
    """
    messages = [
        {"role": "user", "content": "turn prompt"},
        {"role": "user", "content": "mid-turn steer", "display_kind": "steer"},
    ] + [
        {"role": "assistant", "content": f"work {i}"} for i in range(40)
    ]

    window, offset = _message_window_for_display(messages, msg_limit=30)

    assert offset == 1
    assert any(m.get("display_kind") == "steer" for m in window)


def test_steer_already_inside_window_leaves_start_unchanged():
    """When the newest steer is already within the tail window, nothing moves."""
    messages = [
        {"role": "user", "content": "old prompt"},
    ] + [
        {"role": "assistant", "content": f"old work {i}"} for i in range(40)
    ] + [
        {"role": "user", "content": "new prompt"},
        {"role": "user", "content": "recent steer", "display_kind": "steer"},
        {"role": "assistant", "content": "recent work"},
    ]

    window, offset = _message_window_for_display(messages, msg_limit=5)

    assert offset == 39
    assert any(m.get("display_kind") == "steer" for m in window)


def test_backward_paged_window_does_not_reach_past_the_cursor():
    """Scrolled-back reader: the walk is anchored to ``msg_before`` and never
    pulls a steer that sits beyond the cursor into an older page."""
    messages = [
        {"role": "user", "content": "prompt A"},
        {"role": "assistant", "content": "answer A"},
        {"role": "user", "content": "prompt B"},
        {"role": "user", "content": "tail steer", "display_kind": "steer"},
    ]

    window, offset = _message_window_for_display(messages, msg_limit=2, msg_before=3)

    assert not any(m.get("display_kind") == "steer" for m in window)
    assert offset == 1


def test_backward_paged_window_includes_steer_within_its_slice():
    """Scrolled-back reader whose page contains a steer before the window start
    still gets it pulled in, bounded by the turn start."""
    messages = [
        {"role": "user", "content": "prompt"},
        {"role": "user", "content": "steer", "display_kind": "steer"},
        {"role": "assistant", "content": "w0"},
        {"role": "assistant", "content": "w1"},
        {"role": "assistant", "content": "w2"},
        {"role": "assistant", "content": "w3"},
    ]

    window, offset = _message_window_for_display(messages, msg_limit=2, msg_before=4)

    assert offset == 1
    assert any(m.get("display_kind") == "steer" for m in window)
    assert len(window) == 3


def test_steer_from_earlier_turn_is_pulled_in_within_reach():
    """A steer from an earlier turn IS pulled in when it sits within the
    bounded backward reach.

    Mid-turn steers are persisted *before* the next real user prompt, so the
    old turn-boundary rule ("stop at the last non-steer user row") classified
    every one of them as an earlier turn and never widened for them — which
    is exactly how a batch of steers got stranded outside the window and stuck
    pending in the UI. The walk is now capped so it never re-pulls the whole
    log, but it does rescue the recent cluster regardless of turn boundary."""
    messages = [
        {"role": "user", "content": "turn 1 prompt"},
        {"role": "user", "content": "turn 1 steer", "display_kind": "steer"},
        {"role": "assistant", "content": "turn 1 answer"},
        {"role": "user", "content": "turn 2 prompt"},
        {"role": "assistant", "content": "turn 2 work"},
    ]

    window, offset = _message_window_for_display(messages, msg_limit=2)

    assert offset == 1
    assert any(m.get("display_kind") == "steer" for m in window)


def test_untyped_oob_marker_steer_also_preserved():
    """A gateway-persisted steer can arrive untyped (display_kind empty) but with
    the OOB marker intact; the walk must treat it as a steer too."""
    messages = [
        {"role": "user", "content": "turn prompt"},
        {
            "role": "user",
            "content": "[OUT-OF-BAND USER MESSAGE] mid-turn steer [/OUT-OF-BAND USER MESSAGE]",
        },
    ] + [
        {"role": "assistant", "content": f"work {i}"} for i in range(40)
    ]

    window, offset = _message_window_for_display(messages, msg_limit=30)

    assert offset == 1
    assert any(
        m.get("role") == "user" and "[OUT-OF-BAND USER MESSAGE" in str(m.get("content", ""))
        for m in window
    )


def test_batch_of_midturn_stranded_steers_all_rescued():
    """Regression for the live "7 steers stuck pending" bug: a batch of steers
    fired mid-turn sits below the render-window start. The old walk only ever
    considered the single newest steer (and bailed on a turn-boundary test),
    so every steer below the newest stayed stranded outside the window and stuck
    pending in the UI. The bounded backward walk now drops the window start to
    the oldest stranded steer, rescuing the whole cluster at once."""
    messages = [{"role": "user", "content": "turn 1 prompt"}]
    for i in range(5):
        messages.append({"role": "assistant", "content": f"work {i}"})
    # Mid-turn steers: persisted before the next real user prompt.
    messages.append({"role": "user", "content": "steer A", "display_kind": "steer"})
    messages.append({"role": "user", "content": "steer B", "display_kind": "steer"})
    messages.append({"role": "user", "content": "steer C", "display_kind": "steer"})
    for i in range(5):
        messages.append({"role": "assistant", "content": f"work2 {i}"})
    messages.append({"role": "user", "content": "turn 2 prompt"})
    messages.append({"role": "assistant", "content": "turn 2 work"})

    # msg_limit small enough that the base window start lands above the steers.
    window, offset = _message_window_for_display(messages, msg_limit=4)

    steer_contents = [m.get("content") for m in window if m.get("display_kind") == "steer"]
    assert "steer A" in steer_contents
    assert "steer B" in steer_contents
    assert "steer C" in steer_contents


def test_steer_walk_back_is_capped_never_repulls_whole_log():
    """The bounded backward reach must not drag in a steer that sits further
    back than the cap — a long history still paginates normally."""
    # A steer far below the window start, beyond the 200-row reach.
    messages = [{"role": "user", "content": "old steer", "display_kind": "steer"}]
    messages += [{"role": "assistant", "content": f"filler {i}"} for i in range(250)]
    messages.append({"role": "user", "content": "recent prompt"})

    window, offset = _message_window_for_display(messages, msg_limit=10)

    # The far-back steer must NOT be pulled in (it is beyond the cap); the
    # window stays a bounded tail.
    steer_contents = [m.get("content") for m in window if m.get("display_kind") == "steer"]
    assert "old steer" not in steer_contents
    assert offset >= len(messages) - 210  # window start never rewound past the cap
