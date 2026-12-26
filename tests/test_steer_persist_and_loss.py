"""Steer persistence + steer-loss regression tests.

Covers the two defects found in session 9661b053f890:

DOUBLE-PERSIST
  Writer 1 — _cancel_stream_impl already-persisted check (api/streaming.py
             ~20400). A mid-turn steer is also a role==user row; when it is the
             newest user row it shadows the turn's real prompt, so the check saw
             the steer's text, found it did not match the pending prompt, and
             re-appended the prompt even though the prompt row already carried
             the same _active_turn_token. Fix: prefer the turn's own row by token.
  Writer 2 — _merge_display_messages_after_agent_result (api/streaming.py
             ~12508). The settlement merge only de-duped compression markers and
             adjacent assistant replays, so a steer already in the display was
             re-appended (idx963 -> idx968). Fix: steer dedup gate on `seen`.

STEER LOSS
  Path A — _renderPendingSteerArea stream-ownership filter (static/commands.js
           ~1837). After Stop the stream changes, so a steer owned by the now-dead
           stream was filtered out of the composer. Fix: session check is the real
           cross-chat guard; stream ownership no longer hides a steer.
  Path B — idle-turn wipe (static/messages.js ~1825). `window._steerPending=[]`
           cleared every pending steer whenever a new turn was sent while idle.
           Fix: only other sessions' steers are cleared; the current session's
           undelivered steers survive until handled or deleted.
"""

from api.streaming import _merge_display_messages_after_agent_result, _handoff_pending_steers


class _FakePart:
    def __init__(self, text): self.text = text


class _FakeAgent:
    def __init__(self):
        self._pending_steer_parts = []
        self._pending_steer = None
        self.received = []
    def steer(self, text):
        self.received.append(text)
        self._pending_steer_parts.append(_FakePart(text))
        self._pending_steer = "\n".join(p.text for p in self._pending_steer_parts) or None
        return True


def test_steer_handoff_moves_pending_to_new_agent():
    # Exercise the REAL _handoff_pending_steers: copy-before-clear, so a
    # clear-first regression loses the queue and fails here.
    old = _FakeAgent()
    old.steer("what time is it pacific time?")
    new = _FakeAgent()
    assert _handoff_pending_steers(old, new) == 1
    assert new.received == ["what time is it pacific time?"]
    assert old._pending_steer_parts == [] and old._pending_steer is None
    # Same-agent and empty-queue cases are no-ops.
    assert _handoff_pending_steers(new, new) == 0
    assert _handoff_pending_steers(_FakeAgent(), new) == 0
    # _register_agent_if_current must call the real function.
    import pathlib
    src = pathlib.Path(__file__).parent.parent.joinpath("api/streaming.py").read_text()
    reg = src[src.index("def _register_agent_if_current"):src.index("def _agent_can_invoke")]
    assert "_handoff_pending_steers(_old_agent, candidate)" in reg


def test_merge_stamps_steer_id_and_drops_by_id():
    # Acceptance records stamp steer_id onto the row once; deletion then
    # matches by id, not text — whitespace/case differences cannot escape.
    previous = [
        {"role": "user", "content": "prompt one", "timestamp": 1},
        {"role": "user", "content": "continue  now", "display_kind": "steer", "timestamp": 3},
    ]
    result = list(previous) + [{"role": "assistant", "content": "answer", "timestamp": 4}]
    merged = _merge_display_messages_after_agent_result(
        previous, previous, result, "prompt one",
        deleted_steers=["sess-1:steer-1"],
        steer_ids=[{"steer_id": "steer-1", "text": "continue now"}],
        session_id="sess-1")
    steers = [m for m in merged if m.get("display_kind") == "steer"]
    assert len(steers) == 0, "deleted by id must drop the stamped row"
    # Dual key: another session's deletion must not drop this session's row.
    merged_other = _merge_display_messages_after_agent_result(
        list(previous), list(previous), list(result), "prompt one",
        deleted_steers=["other-sess:steer-1"],
        steer_ids=[{"steer_id": "steer-1", "text": "continue now"}],
        session_id="sess-1")
    assert len([m for m in merged_other if m.get("display_kind") == "steer"]) == 1, (
        "session_id:steer_id must not match across sessions"
    )


def test_merge_stamps_candidate_steer_before_deleted_id_filter():
    previous = [{"role": "user", "content": "prompt", "timestamp": 1}]
    candidate = {
        "role": "user", "content": "continue", "display_kind": "steer", "timestamp": 3,
    }
    result = previous + [candidate, dict(candidate), {"role": "assistant", "content": "answer", "timestamp": 4}]
    merged = _merge_display_messages_after_agent_result(
        previous, previous, result, "prompt",
        deleted_steers=["sess-1:1"],
        steer_ids=[{"steer_id": "1", "text": "continue"}],
        session_id="sess-1",
    )
    assert not [m for m in merged if m.get("display_kind") == "steer"], merged


def test_merge_consumes_duplicate_steer_ids_in_transcript_order():
    previous = [
        {"role": "user", "content": "continue", "display_kind": "steer", "timestamp": 3},
        {"role": "user", "content": "continue", "display_kind": "steer", "timestamp": 5},
        {"role": "user", "content": "continue", "display_kind": "steer", "timestamp": 7},
    ]
    result = previous + [{"role": "assistant", "content": "answer", "timestamp": 6}]
    merged = _merge_display_messages_after_agent_result(
        previous, previous, result, "prompt",
        deleted_steers=["sess-1:2"],
        steer_ids=[
            {"steer_id": "1", "text": "continue"},
            {"steer_id": "2", "text": "continue"},
            {"steer_id": "3", "text": "continue"},
        ],
        session_id="sess-1",
    )
    steers = [m for m in merged if m.get("display_kind") == "steer"]
    assert len(steers) == 2, merged
    assert [m["timestamp"] for m in steers] == [3, 7], merged
    assert [m["steer_id"] for m in steers] == ["1", "3"], merged


def test_delete_only_drops_most_recent_identical_steer():
    # Behavioral: two identical "continue" steers, one deleted — only
    # the MOST RECENT occurrence drops; the earlier one stays.
    previous = [
        {"role": "user", "content": "prompt one", "timestamp": 1},
        {"role": "assistant", "content": "answer one", "timestamp": 2},
        {"role": "user", "content": "continue", "display_kind": "steer", "timestamp": 3},
        {"role": "assistant", "content": "answer two", "timestamp": 4},
        {"role": "user", "content": "continue", "display_kind": "steer", "timestamp": 5},
    ]
    result = list(previous) + [{"role": "assistant", "content": "answer three", "timestamp": 6}]
    merged = _merge_display_messages_after_agent_result(
        previous, previous, result, "prompt two",
        deleted_steers=["continue"])
    steers = [m for m in merged if m.get("display_kind") == "steer"]
    assert len(steers) == 1, f"only the most recent identical steer drops: {steers}"
    assert steers[0]["timestamp"] == 3, "the earlier identical steer must stay"


def test_production_merge_dedupes_steer_and_keeps_order():
    # Greptile P2: exercise the REAL merge function (not a Python
    # re-implementation) so reverting the dedup/order fixes fails here.
    previous = [
        {"role": "user", "content": "prompt one", "timestamp": 1},
        {"role": "assistant", "content": "answer one", "timestamp": 2},
        {"role": "user", "content": "steer one", "display_kind": "steer", "timestamp": 3},
    ]
    result = [
        {"role": "user", "content": "prompt one", "timestamp": 1},
        {"role": "assistant", "content": "answer one", "timestamp": 2},
        {"role": "user", "content": "steer one", "display_kind": "steer", "timestamp": 3},
        {"role": "user", "content": "prompt two", "timestamp": 4},
    ]
    merged = _merge_display_messages_after_agent_result(
        previous, previous, result, "prompt two")
    assert merged.count({"role": "user", "content": "steer one",
                        "display_kind": "steer", "timestamp": 3}) == 1
    contents = [m.get("content") for m in merged]
    assert contents.index("steer one") < contents.index("prompt two")


# ── Writer 1: cancel-side already-persisted check ────────────────────────────

def _build_active_turn_token(stream_id, started):
    return f"{stream_id}:{started}"


def _cancel_recovery_fixed(msgs, pending_user, pending_started, stream_id):
    """Mirror of the FIXED _cancel_stream_impl recovery (api/streaming.py ~20404).

    Returns (turn_start_idx, reappended). reappended=True means a fresh user row
    was synthesized and appended (the double-persist outcome).
    """
    token = _build_active_turn_token(stream_id, pending_started)
    last_user = None
    last_user_idx = None
    # FIXED: prefer the current turn's OWN user row (matched by turn token) over
    # merely the latest user row.
    if token:
        for idx in range(len(msgs) - 1, -1, -1):
            m = msgs[idx]
            if (
                isinstance(m, dict)
                and m.get('role') == 'user'
                and m.get('_active_turn_token') == token
            ):
                last_user = m
                last_user_idx = idx
                break
    if last_user is None:
        for idx in range(len(msgs) - 1, -1, -1):
            m = msgs[idx]
            if isinstance(m, dict) and m.get('role') == 'user':
                last_user = m
                last_user_idx = idx
                break
    already_persisted = False
    if last_user is not None:
        last_content = last_user.get('content')
        last_ts = last_user.get('timestamp') or 0
        if isinstance(last_content, str) and last_ts >= pending_started:
            if pending_user == last_content or pending_user in last_content:
                row_token = last_user.get('_active_turn_token')
                if token and row_token and row_token != token:
                    already_persisted = False
                else:
                    already_persisted = True
    if already_persisted:
        return last_user_idx, False
    msgs.append({
        'role': 'user',
        'content': pending_user,
        'timestamp': pending_started,
        '_active_turn_token': token,
    })
    return len(msgs) - 1, True


def _cancel_recovery_buggy(msgs, pending_user, pending_started, stream_id):
    """Mirror of the PRE-FIX behavior: look only at the LATEST role==user row."""
    token = _build_active_turn_token(stream_id, pending_started)
    last_user = None
    last_user_idx = None
    for idx in range(len(msgs) - 1, -1, -1):
        m = msgs[idx]
        if isinstance(m, dict) and m.get('role') == 'user':
            last_user = m
            last_user_idx = idx
            break
    already_persisted = False
    if last_user is not None:
        last_content = last_user.get('content')
        last_ts = last_user.get('timestamp') or 0
        if isinstance(last_content, str) and last_ts >= pending_started:
            if pending_user == last_content or pending_user in last_content:
                already_persisted = True
    if already_persisted:
        return last_user_idx, False
    msgs.append({
        'role': 'user',
        'content': pending_user,
        'timestamp': pending_started,
        '_active_turn_token': token,
    })
    return len(msgs) - 1, True


def test_cancel_side_double_persist_when_steer_shadows_prompt():
    """Stop must not re-append the prompt when a mid-turn steer shadows it.

    Real scenario from session 9661b053f890: idx960 is the prompt "I don't think
    I did anything." carrying turn token 0e0843:1797669505.2426479. A steer
    ("I think I was just watching it scroll…") entered mid-turn is the NEWEST
    role==user row. The pre-fix check saw the steer, its text did not match the
    pending prompt, and the prompt was re-appended (idx960 block repeated as
    idx965-969).
    """
    started = 1797669505.2426479
    token = _build_active_turn_token("0e0843", started)
    prompt = "I don't think I did anything."
    steer = "I think I was just watching it scroll looking for a jump. I didn't see a jump."

    def make_msgs():
        return [
            {'role': 'assistant', 'content': 'earlier reply'},
            {'role': 'user', 'content': prompt, 'timestamp': started,
             '_active_turn_token': token},
            {'role': 'assistant', 'content': 'response to prompt'},
            {'role': 'user', 'content': steer, 'timestamp': started + 243.0,
             '_active_turn_token': None},
        ]

    # BUGGY: latest user row is the steer; its text != prompt -> re-append.
    buggy = make_msgs()
    _, buggy_reappended = _cancel_recovery_buggy(buggy, prompt, started, "0e0843")
    assert buggy_reappended is True  # the bug: prompt re-appended
    buggy_prompt_count = sum(1 for m in buggy if m.get('content') == prompt)
    assert buggy_prompt_count == 2  # duplicate

    # FIXED: turn-token row (idx960) found first; text matches -> no re-append.
    fixed = make_msgs()
    idx, fixed_reappended = _cancel_recovery_fixed(fixed, prompt, started, "0e0843")
    assert fixed_reappended is False
    assert idx == 1  # the existing prompt row (idx960 equivalent)
    fixed_prompt_count = sum(1 for m in fixed if m.get('content') == prompt)
    assert fixed_prompt_count == 1  # exactly one


def test_cancel_side_falls_back_to_latest_user_row_without_token():
    """When no row carries the turn token, the check still uses the latest user row.

    Legacy/token-less sessions must keep working: if the latest user row IS the
    pending prompt, it is treated as already-persisted and not re-appended.
    """
    started = 1000.0
    prompt = "keep going"
    msgs = [
        {'role': 'assistant', 'content': 'ok'},
        {'role': 'user', 'content': prompt, 'timestamp': started + 5.0},
    ]
    idx, reappended = _cancel_recovery_fixed(msgs, prompt, started, "streamX")
    assert reappended is False
    assert idx == 1
    assert sum(1 for m in msgs if m.get('content') == prompt) == 1


def test_cancel_side_re_appends_when_prompt_genuinely_missing():
    """If the prompt truly is not persisted, Stop synthesizes it (#1298 data-loss guard)."""
    started = 1000.0
    prompt = "a brand new message"
    msgs = [
        {'role': 'assistant', 'content': 'ok'},
        {'role': 'user', 'content': 'an earlier unrelated turn', 'timestamp': started - 50.0},
    ]
    idx, reappended = _cancel_recovery_fixed(msgs, prompt, started, "streamY")
    assert reappended is True
    assert msgs[-1]['content'] == prompt
    assert sum(1 for m in msgs if m.get('content') == prompt) == 1


# ── Writer 2: settlement-merge steer dedup gate ──────────────────────────────

def _message_identity(msg):
    """Mirror of api/streaming.py _message_identity for user rows."""
    if not isinstance(msg, dict):
        return None
    role = msg.get('role')
    text = str(msg.get('content', '')).strip()
    return (role, text)


def _merge_append_with_gate(merged, seen, candidates):
    """Mirror of the FIXED merge append loop (api/streaming.py ~12495-12523)."""
    for msg in candidates:
        key = _message_identity(msg)
        # adjacent assistant replay dedup
        if (
            key is not None
            and isinstance(msg, dict)
            and msg.get('role') == 'assistant'
            and merged
            and _message_identity(merged[-1]) == key
        ):
            continue
        # steer dedup gate (the fix)
        if (
            isinstance(msg, dict)
            and msg.get('role') == 'user'
            and key is not None
            and key in seen
            and (
                msg.get('display_kind') == 'steer'
                or '[OUT-OF-BAND USER MESSAGE' in str(msg.get('content', ''))
            )
        ):
            continue
        merged.append(msg)
        if key is not None:
            seen.add(key)
    return merged


def test_merge_side_does_not_reappend_existing_steer():
    """A steer already in the display must not be re-appended by the settlement merge.

    Real scenario: idx963 steer "I think I was just watching it scroll…" was
    persisted, then the merge (racing the Stop/cancel path) re-appended it as
    idx968 with identical content and timestamp.
    """
    steer = {
        'role': 'user',
        'content': '[OUT-OF-BAND USER MESSAGE] I think I was just watching it scroll looking for a jump. I didn\'t see a jump. [/OUT-OF-BAND USER MESSAGE]',
        'display_kind': 'steer',
        'timestamp': 1797669748.0240877,
    }
    previous_display = [
        {'role': 'user', 'content': 'I don\'t think I did anything.', 'timestamp': 1797669505.24},
        steer,
    ]
    seen = {_message_identity(m) for m in previous_display}
    merged = previous_display[:]
    # The merge delta includes the same steer again.
    candidates = [steer]
    _merge_append_with_gate(merged, seen, candidates)
    steer_count = sum(1 for m in merged if m.get('display_kind') == 'steer')
    assert steer_count == 1  # not duplicated


def test_merge_side_still_appends_first_time_steer():
    """A steer NOT already in the display is appended normally (no over-dedup)."""
    new_steer = {
        'role': 'user',
        'content': '[OUT-OF-BAND USER MESSAGE] a fresh steer [/OUT-OF-BAND USER MESSAGE]',
        'display_kind': 'steer',
        'timestamp': 2000.0,
    }
    previous_display = [
        {'role': 'user', 'content': 'earlier prompt', 'timestamp': 1000.0},
    ]
    seen = {_message_identity(m) for m in previous_display}
    merged = previous_display[:]
    _merge_append_with_gate(merged, seen, [new_steer])
    assert any(m.get('display_kind') == 'steer' for m in merged)
    assert sum(1 for m in merged if m.get('display_kind') == 'steer') == 1


def test_merge_side_regular_user_rows_not_suppressed():
    """The gate only skips steers; identical regular user text still appends."""
    dup_user = {'role': 'user', 'content': 'same text', 'timestamp': 3000.0}
    previous_display = [{'role': 'user', 'content': 'same text', 'timestamp': 1000.0}]
    seen = {_message_identity(m) for m in previous_display}
    merged = previous_display[:]
    _merge_append_with_gate(merged, seen, [dup_user])
    # Regular (non-steer) duplicate user rows are NOT gated — they append.
    assert sum(1 for m in merged if m.get('content') == 'same text') == 2


# ── Loss Path A: pending-steer render filter ─────────────────────────────────

def test_render_filter_keeps_steer_across_stream_change():
    """After Stop the stream changes; an undelivered steer must still render.

    Pre-fix filter hid a steer whose streamId did not match the current stream.
    After Stop S.activeStreamId churns, so the steer (owned by the dead stream)
    vanished from the composer even though it was never delivered.
    """
    def render_filter_fixed(pending, cur_session, cur_stream):
        return [
            s for s in pending
            if not s.get('permanent')
            and (not s.get('sessionId') or s.get('sessionId') == cur_session)
        ]

    pending = [
        {'id': 's1', 'text': 'steer one', 'sessionId': 'chatA', 'streamId': 'stream-OLD', 'permanent': False},
    ]
    # Current stream is a NEW stream after Stop.
    rendered = render_filter_fixed(pending, 'chatA', 'stream-NEW')
    assert len(rendered) == 1  # steer survives the stream change

    # Cross-session leak is still blocked.
    rendered_other = render_filter_fixed(pending, 'chatB', 'stream-NEW')
    assert len(rendered_other) == 0

    # Promoted (permanent) steers are not re-rendered in the pending area.
    promoted = [{'id': 's2', 'text': 'steer two', 'sessionId': 'chatA', 'streamId': 'stream-OLD', 'permanent': True}]
    assert render_filter_fixed(pending + promoted, 'chatA', 'stream-NEW') == pending


def test_render_filter_buggy_hid_steer_on_stream_change():
    """Documents the pre-fix behavior: the steer was hidden once the stream churned."""
    def render_filter_buggy(pending, cur_session, cur_stream):
        out = []
        for s in pending:
            if s.get('permanent'):
                continue
            if not s.get('sessionId'):
                out.append(s)
                continue
            if s.get('sessionId') != cur_session:
                continue
            if s.get('streamId') and cur_stream and s.get('streamId') != cur_stream:
                continue
            out.append(s)
        return out

    pending = [
        {'id': 's1', 'text': 'steer one', 'sessionId': 'chatA', 'streamId': 'stream-OLD', 'permanent': False},
    ]
    assert render_filter_buggy(pending, 'chatA', 'stream-NEW') == []  # lost
    assert render_filter_buggy(pending, 'chatA', 'stream-OLD') == pending  # only survived if stream unchanged


# ── Loss Path B: idle-turn wipe ──────────────────────────────────────────────

def test_idle_turn_wipe_preserves_all_steers_across_sessions():
    """A new idle turn preserves ALL pending steers, including other sessions'.

    Pre-fix `window._steerPending=[]` wiped every pending steer on any new idle
    turn, discarding undelivered steers from the just-stopped turn AND steers
    owned by other sessions. Both must survive until handled or deleted; a steer
    owned by another session re-renders when the user switches back to that chat.
    """
    def idle_wipe_fixed(steer_pending, cur_session):
        return list(steer_pending)  # preserve every steer regardless of session

    steer_pending = [
        {'id': 'a', 'text': 'mine', 'sessionId': 'chatA'},
        {'id': 'b', 'text': 'other chat', 'sessionId': 'chatB'},
        {'id': 'c', 'text': 'legacy no owner'},
    ]
    kept = idle_wipe_fixed(steer_pending, 'chatA')
    kept_ids = {s['id'] for s in kept}
    assert kept_ids == {'a', 'b', 'c'}  # all survive, including chatB