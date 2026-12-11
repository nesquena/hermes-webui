"""Title scope: a session is named by its opening exchange, never its last turn.

Regression shape this guards: after the opening title attempt failed (or its
output was rejected), the automatic path re-titled the session from the LATEST
exchange on the next turn, so long sessions ended up named after whatever the
last request happened to be ("search for similar issues", "answer in Korean").
Forked and compaction-continuation sessions hit that on their very first
automatic attempt, because they start with the copied history and the exchange
count was already above one.

Contract after the fix:
  * ``_title_exchange_for_unresolved_title`` always returns the opening
    user+assistant pair, scanning past consecutive opening user rows.
  * Rows the WebUI injects with ``role='user'`` never become the title source
    and never appear as context — recognised by the structured ``_source`` /
    ``display_kind`` stamps first, with the rendered text prefixes as fallback.
  * Recent real user requests are given to the model as labelled CONTEXT
    (``_title_context_samples``) so a warm-up opener still gets anchored by what
    the work became, without letting the last request become the title.
"""
from unittest.mock import MagicMock

import api.profiles as profiles_api
import api.streaming as streaming


# --- exchange selection -----------------------------------------------------


def test_selector_uses_opening_exchange_for_fork_shaped_transcripts():
    # A forked session copies the parent's history: several exchanges exist
    # before the user types anything new. The opener must still win.
    messages = [
        {'role': 'user', 'content': '카카오 AI top 100 대회 준비를 도와줘'},
        {'role': 'assistant', 'content': '준비 절차를 정리했습니다.'},
        {'role': 'user', 'content': '계속 진행해줘'},
        {'role': 'assistant', 'content': '이어서 진행합니다.'},
        {'role': 'user', 'content': '비슷한 이슈 찾아줘'},
        {'role': 'assistant', 'content': '유사 이슈 3건을 찾았습니다.'},
    ]
    assert streaming._title_exchange_for_unresolved_title(messages) == (
        '카카오 AI top 100 대회 준비를 도와줘',
        '준비 절차를 정리했습니다.',
    )


def test_selector_scans_past_consecutive_opening_user_rows():
    # Queued opening turns must not yield an empty assistant snippet — an empty
    # pair used to leave the title unsettled until a later turn took over.
    messages = [
        {'role': 'user', 'content': 'Opening question about certificates'},
        {'role': 'user', 'content': 'Queued follow-up'},
        {'role': 'assistant', 'content': '## Real first answer'},
        {'role': 'user', 'content': 'Latest request'},
        {'role': 'assistant', 'content': 'Latest answer'},
    ]
    user_text, assistant_text = streaming._title_exchange_for_unresolved_title(messages)
    assert user_text == 'Opening question about certificates'
    assert assistant_text == '## Real first answer'


def test_selector_never_borrows_a_later_assistant_reply():
    # An opener with no assistant text anywhere must stay empty rather than pair
    # with some later turn's answer.
    messages = [
        {'role': 'user', 'content': 'Only question'},
        {'role': 'assistant', 'content': ''},
    ]
    assert streaming._title_exchange_for_unresolved_title(messages) == ('Only question', '')


def test_compaction_continuation_names_the_copied_opener_not_the_rotation_point():
    # A rotated transcript starts mid-conversation: the copied history holds the
    # original task, and the row right before the rotation is a bare refinement.
    messages = [
        {'role': 'user', 'content': '임베딩 모델 서빙 스택 성능을 최적화해줘'},
        {'role': 'assistant', 'content': '프로파일링부터 시작하겠습니다.'},
        {'role': 'user', 'content': '계속'},
        {'role': 'assistant', 'content': '이어서 진행합니다.'},
    ]
    assert streaming._title_exchange_for_unresolved_title(messages) == (
        '임베딩 모델 서빙 스택 성능을 최적화해줘',
        '프로파일링부터 시작하겠습니다.',
    )


# --- injected rows: the opening request must be a human request -------------

INJECTED_TEXTS = (
    # api/background_process.format_wakeup_prompt — completion
    '[IMPORTANT: Background process proc_1 completed (exit_code=0).\nCommand: x\nOutput:\ny]',
    # ... same formatter, the agent-side spelling used by streaming
    '[IMPORTANT: Background process proc_1 completed (exit code 0).\nCommand: x\nOutput:\ny]',
    # ... watch_match
    '[IMPORTANT: Background process proc_1 matched watch pattern "boom".\nCommand: x\nMatched output:\ny]',
    # process_registry_notifications.ProcessNotificationBatch.render header
    '[IMPORTANT: 3 background processes completed. Treat these results as one batch]',
    # ... heartbeat
    '[Background process proc_1 heartbeat #3 — still running after 5m\nCommand: x]',
    # ... async delegation, single / batch / task-failed
    '[ASYNC DELEGATION COMPLETE — deleg_1]\nStatus: completed',
    '[ASYNC DELEGATION BATCH COMPLETE — deleg_1]\n2 subagent(s)',
    '[ASYNC DELEGATION TASK FAILED — deleg_1, task 1/3]',
    # the /steer control frame
    '[OUT-OF-BAND USER MESSAGE — steer]\nuse the local branch',
)

# ``watch_disabled`` / ``watch_overflow_*`` render ``"[IMPORTANT: {free-text
# message}]"`` — no fixed skeleton, so the text is indistinguishable from a human
# writing a bracketed instruction. Matching it by prefix swallowed genuine
# requests (#9398 review), so these rows are excluded by their structured
# ``_source`` stamp alone.
STAMP_ONLY_INJECTED_TEXTS = (
    '[IMPORTANT: Watch for proc_1 was disabled: too many matches.]',
    '[IMPORTANT: Watch overflow tripped for proc_1: too many matches.]',
)


def test_every_real_injected_shape_is_recognised_as_text():
    # Guards the prefix table against drift: each entry here is a shape a real
    # formatter emits with a FIXED skeleton, so a missing prefix is a live bug,
    # not a nit.
    for row in INJECTED_TEXTS:
        assert streaming._title_is_internal_user_text(row) is True, row


def test_free_text_notifications_are_excluded_by_stamp_only():
    # ``watch_disabled`` / ``watch_overflow_*`` carry free text, so an unstamped
    # copy must stay a human request (that is the #9398 regression) while the
    # stamped row the drain path persists is still excluded.
    for row in STAMP_ONLY_INJECTED_TEXTS:
        assert streaming._title_is_internal_user_text(row) is False, row
        unstamped = {'role': 'user', 'content': row}
        assert streaming._title_user_request_text(unstamped) == row, row
        stamped = {'role': 'user', 'content': row, '_source': 'process_wakeup'}
        assert streaming._title_user_request_text(stamped) == '', row
        messages = [stamped, {'role': 'assistant', 'content': 'ok'}]
        assert streaming._title_exchange_for_unresolved_title(messages) == ('', ''), row


def test_injected_rows_never_become_the_opening_request():
    for row in INJECTED_TEXTS:
        assert streaming._title_exchange_for_unresolved_title(
            [{'role': 'user', 'content': row}, {'role': 'assistant', 'content': 'ok'}]
        ) == ('', ''), row


def test_injected_rows_are_skipped_by_the_structured_stamp_too():
    # The durable row carries _source / display_kind. That stamp is the
    # authoritative signal: it holds even when the rendered text is edited or
    # trimmed, which a prefix match cannot survive.
    for row in (
        {'_source': 'process_wakeup', 'content': 'a completion whose text was trimmed'},
        {'_source': 'delegation_wakeup', 'content': 'wakeup turn'},
        {'display_kind': 'steer', 'content': 'mid-turn steer'},
        {'display_kind': 'async_delegation_complete', 'content': 'batch done'},
    ):
        msg = {'role': 'user', **row}
        assert streaming._title_row_is_internal_user(msg) is True, row
        assert streaming._title_user_request_text(msg) == '', row


def test_a_real_request_that_quotes_a_marker_is_kept():
    # The filter must not swallow a human question merely because it mentions
    # one of these markers in prose.
    messages = [
        {'role': 'user', 'content': 'Why does the log show "[IMPORTANT: Background process" twice?'},
        {'role': 'assistant', 'content': 'Because two completions were drained.'},
    ]
    assert streaming._title_exchange_for_unresolved_title(messages) == (
        'Why does the log show "[IMPORTANT: Background process" twice?',
        'Because two completions were drained.',
    )


def test_a_glued_control_block_keeps_the_request_that_follows_it():
    # The drain path persists ``notifications + "\n\n" + msg_text`` as ONE row.
    # Dropping the whole row would lose the human's request, so only the control
    # head is stripped.
    messages = [
        {
            'role': 'user',
            'content': (
                '[IMPORTANT: Background process proc_1 completed (exit code 0).\n'
                'Command: make build\nOutput:\nok]\n\n'
                'Now fix the sidebar title controls'
            ),
        },
        {'role': 'assistant', 'content': 'Tracing the title path.'},
    ]
    assert streaming._title_exchange_for_unresolved_title(messages) == (
        'Now fix the sidebar title controls',
        'Tracing the title path.',
    )


def test_a_stacked_batch_header_and_blocks_are_all_stripped():
    messages = [
        {
            'role': 'user',
            'content': (
                '[IMPORTANT: 2 background processes completed. Treat these results as one batch]\n\n'
                '[IMPORTANT: Background process proc_1 completed (exit code 0).\nOutput:\na]\n\n'
                '[IMPORTANT: Background process proc_2 completed (exit code 1).\nOutput:\nb]\n\n'
                'Ship the release'
            ),
        },
        {'role': 'assistant', 'content': 'Shipping.'},
    ]
    assert streaming._title_exchange_for_unresolved_title(messages) == (
        'Ship the release',
        'Shipping.',
    )


def test_injected_row_before_the_first_human_turn_is_skipped():
    # A background completion can arrive before the human's first turn (a
    # wakeup turn). It must not become the session's opening request.
    messages = [
        {
            'role': 'user',
            'content': '[IMPORTANT: Background process proc_1 completed (exit code 0).]',
        },
        {'role': 'assistant', 'content': 'Job done.'},
        {'role': 'user', 'content': '실제로 부탁하고 싶은 작업은 이거야'},
        {'role': 'assistant', 'content': '알겠습니다.'},
    ]
    assert streaming._title_exchange_for_unresolved_title(messages) == (
        '실제로 부탁하고 싶은 작업은 이거야',
        '알겠습니다.',
    )


# --- context samples --------------------------------------------------------


def test_context_samples_return_recent_real_requests_without_the_opener():
    messages = [
        {'role': 'user', 'content': '이거 좀 봐줘'},
        {'role': 'assistant', 'content': '무엇을 도와드릴까요?'},
        {'role': 'user', 'content': 'WebUI 제목 생성 버그를 고쳐줘'},
        {'role': 'assistant', 'content': '코드를 확인하겠습니다.'},
        {'role': 'user', 'content': '계속'},
        {'role': 'assistant', 'content': '진행 중입니다.'},
        {'role': 'user', 'content': '비슷한 이슈도 찾아줘'},
        {'role': 'assistant', 'content': '찾았습니다.'},
    ]
    samples = streaming._title_context_samples(messages)
    # First real request after the opener + newest, never the two most recent:
    # the trailing turns ("계속", "비슷한 이슈도 찾아줘") read as refinements,
    # while the request that states the work must reach the prompt as context.
    assert samples == ['WebUI 제목 생성 버그를 고쳐줘', '비슷한 이슈도 찾아줘']
    assert '이거 좀 봐줘' not in samples


def test_context_samples_skip_every_injected_shape():
    messages = [{'role': 'user', 'content': 'First real request'}]
    for row in INJECTED_TEXTS:
        messages.append({'role': 'user', 'content': row})
    messages.append({'role': 'user', 'content': 'Second real request'})
    assert streaming._title_context_samples(messages) == ['Second real request']


def test_context_samples_never_repeat_the_title_source():
    # On the manual ``prefer_latest`` path the newest request IS the source;
    # listing it again as context would feed the model the same text twice.
    messages = [
        {'role': 'user', 'content': 'First request'},
        {'role': 'assistant', 'content': 'First answer'},
        {'role': 'user', 'content': 'The latest request'},
        {'role': 'assistant', 'content': 'Latest answer'},
    ]
    samples = streaming._title_context_samples(messages, exclude_text='The latest request')
    assert samples == []


def test_context_samples_are_capped_and_truncated():
    long_request = '요' * 400
    messages = [
        {'role': 'user', 'content': 'First request'},
        {'role': 'user', 'content': 'middle request'},
        {'role': 'user', 'content': long_request},
    ]
    samples = streaming._title_context_samples(messages)
    assert len(samples) == 2
    assert samples[-1] == '요' * 200
    assert streaming._title_context_samples(messages, limit=0) == []


def test_context_samples_empty_for_single_exchange():
    messages = [
        {'role': 'user', 'content': 'Only request'},
        {'role': 'assistant', 'content': 'Only answer'},
    ]
    assert streaming._title_context_samples(messages) == []


def test_context_samples_lead_with_the_first_real_request_on_a_long_session():
    """A long session's trailing turns are refinements, not the task.

    Taking the two most recent rows would carry "continue" and "answer in
    Korean this time" here and drop the nginx request that actually states the
    work. The first real request after the opener is the task the warm-up
    opener alluded to, so it must ride along with the newest turn.
    """
    messages = [
        {'role': 'user', 'content': 'can you take a look at this'},
        {'role': 'assistant', 'content': 'Sure, what should I look at?'},
        {'role': 'user', 'content': 'our nginx returns 502 after the docker upgrade, here is the log ...'},
        {'role': 'assistant', 'content': 'I see upstream timeouts.'},
        {'role': 'user', 'content': 'ok try that'},
        {'role': 'assistant', 'content': 'Applied.'},
        {'role': 'user', 'content': 'continue'},
        {'role': 'assistant', 'content': 'Done.'},
        {'role': 'user', 'content': 'answer in Korean this time'},
        {'role': 'assistant', 'content': '네.'},
    ]
    samples = streaming._title_context_samples(messages)
    assert samples == [
        'our nginx returns 502 after the docker upgrade, here is the log ...',
        'answer in Korean this time',
    ]
    assert 'can you take a look at this' not in samples


def test_context_samples_keep_both_turns_when_the_session_is_short():
    # Two real requests after the opener is the whole set; first+newest must
    # not drop either of them.
    messages = [
        {'role': 'user', 'content': 'opener'},
        {'role': 'assistant', 'content': 'ok'},
        {'role': 'user', 'content': 'first real request'},
        {'role': 'assistant', 'content': 'ok'},
        {'role': 'user', 'content': 'second real request'},
        {'role': 'assistant', 'content': 'ok'},
    ]
    assert streaming._title_context_samples(messages) == [
        'first real request', 'second real request',
    ]


def test_context_samples_do_not_repeat_a_lone_request_as_first_and_latest():
    # One real request after the opener is both "first" and "latest"; it must
    # appear once, not twice.
    messages = [
        {'role': 'user', 'content': 'opener'},
        {'role': 'assistant', 'content': 'ok'},
        {'role': 'user', 'content': 'the only real request'},
        {'role': 'assistant', 'content': 'done'},
    ]
    assert streaming._title_context_samples(messages) == ['the only real request']


# --- prompt wiring ----------------------------------------------------------


def test_prompt_carries_samples_as_labelled_context():
    qa, prompts = streaming._title_prompts(
        'Fix the sidebar title controls', 'Done.', None, ['계속', '비슷한 이슈도 찾아줘']
    )
    assert 'Later requests in this same session (context only' in qa
    assert '- 계속' in qa
    assert '- 비슷한 이슈도 찾아줘' in qa
    # The scope rule is load-bearing: without it the labelled block reads as a
    # second title source and the model titles from the newest instruction.
    assert "Name the session's overall topic from the opening exchange" in prompts[0]
    assert 'title the work, not the last instruction' in prompts[1]


def test_prompt_without_samples_keeps_the_original_shape():
    qa, prompts = streaming._title_prompts('Fix the sidebar title controls', 'Done.')
    assert qa == (
        'User question:\nFix the sidebar title controls\n\n'
        'Assistant answer:\nDone.'
    )
    assert 'Later requests' not in qa
    # No samples means no scope rule either: the periodic refresh path titles
    # from the latest exchange on purpose, so a standing "never title from a
    # later request" line would contradict its own inputs.
    assert 'later' not in prompts[0].lower()
    assert 'later requests' not in prompts[1].lower()


# --- readiness gate ---------------------------------------------------------


def test_background_inputs_stay_none_when_the_opener_has_no_answer():
    # The gate must keep refusing an unanswered opening turn. This is not new
    # behaviour — it is the invariant that must survive the selector now
    # scanning past queued user rows (#7543), so it is pinned here explicitly.
    session = MagicMock()
    session.title = 'Untitled'
    session.llm_title_generated = False
    session.messages = [
        {'role': 'user', 'content': 'Only question'},
        {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'x'}]},
    ]
    assert streaming._background_title_generation_inputs(session) is None


def test_background_inputs_return_the_opening_pair_once_answered():
    session = MagicMock()
    session.title = 'Untitled'
    session.llm_title_generated = False
    session.messages = [
        {'role': 'user', 'content': 'Opening request'},
        {'role': 'assistant', 'content': 'Opening answer'},
        {'role': 'user', 'content': 'Later refinement'},
        {'role': 'assistant', 'content': 'Later answer'},
    ]
    assert streaming._background_title_generation_inputs(session) == (
        'Opening request',
        'Opening answer',
    )


# --- manual regeneration wiring ---------------------------------------------


class _ProfileEnv:
    def __enter__(self):
        return None

    def __exit__(self, exc_type, exc, tb):
        return False


def test_manual_regeneration_passes_context_samples(monkeypatch):
    captured = {}

    def _fake_aux(user_text, assistant_text, **kwargs):
        captured['user_text'] = user_text
        captured['assistant_text'] = assistant_text
        captured['recent_user_texts'] = kwargs.get('recent_user_texts')
        return 'Generated Title', 'llm_aux', ''

    monkeypatch.setattr(profiles_api, 'profile_env_for_background_worker', lambda *a, **k: _ProfileEnv())
    monkeypatch.setattr(streaming, '_aux_title_generation_enabled', lambda: True)
    monkeypatch.setattr(streaming, '_generate_llm_session_title_via_aux', _fake_aux)

    session = MagicMock()
    session.session_id = 'title-scope'
    session.messages = [
        {'role': 'user', 'content': '이거 좀 봐줘'},
        {'role': 'assistant', 'content': '무엇을 도와드릴까요?'},
        {'role': 'user', 'content': 'WebUI 제목 생성 버그를 고쳐줘'},
        {'role': 'assistant', 'content': '확인하겠습니다.'},
    ]

    title, status, _raw = streaming.generate_session_title_for_session(session)
    assert (title, status) == ('Generated Title', 'llm_aux')
    assert captured['user_text'] == '이거 좀 봐줘'
    assert captured['assistant_text'] == '무엇을 도와드릴까요?'
    assert captured['recent_user_texts'] == ['WebUI 제목 생성 버그를 고쳐줘']


def test_manual_regeneration_on_a_long_session_keeps_the_task_request(monkeypatch):
    """The manual path (#7939) must hand the aux model the task request too."""
    captured = {}

    def _fake_aux(user_text, assistant_text, **kwargs):
        captured['user_text'] = user_text
        captured['recent_user_texts'] = kwargs.get('recent_user_texts')
        return 'Generated Title', 'llm_aux', ''

    monkeypatch.setattr(profiles_api, 'profile_env_for_background_worker', lambda *a, **k: _ProfileEnv())
    monkeypatch.setattr(streaming, '_aux_title_generation_enabled', lambda: True)
    monkeypatch.setattr(streaming, '_generate_llm_session_title_via_aux', _fake_aux)

    session = MagicMock()
    session.session_id = 'title-scope-long'
    session.messages = [
        {'role': 'user', 'content': 'can you take a look at this'},
        {'role': 'assistant', 'content': 'Sure.'},
        {'role': 'user', 'content': 'our nginx returns 502 after the docker upgrade'},
        {'role': 'assistant', 'content': 'I see upstream timeouts.'},
        {'role': 'user', 'content': 'ok try that'},
        {'role': 'assistant', 'content': 'Applied.'},
        {'role': 'user', 'content': 'continue'},
        {'role': 'assistant', 'content': 'Done.'},
        {'role': 'user', 'content': 'answer in Korean this time'},
        {'role': 'assistant', 'content': '네.'},
    ]

    title, status, _raw = streaming.generate_session_title_for_session(session)
    assert (title, status) == ('Generated Title', 'llm_aux')
    assert captured['user_text'] == 'can you take a look at this'
    assert captured['recent_user_texts'] == [
        'our nginx returns 502 after the docker upgrade',
        'answer in Korean this time',
    ]


def test_manual_regeneration_on_prefer_latest_does_not_repeat_its_source(monkeypatch):
    captured = {}

    def _fake_aux(user_text, assistant_text, **kwargs):
        captured['user_text'] = user_text
        captured['recent_user_texts'] = kwargs.get('recent_user_texts')
        return 'Generated Title', 'llm_aux', ''

    monkeypatch.setattr(profiles_api, 'profile_env_for_background_worker', lambda *a, **k: _ProfileEnv())
    monkeypatch.setattr(streaming, '_aux_title_generation_enabled', lambda: True)
    monkeypatch.setattr(streaming, '_generate_llm_session_title_via_aux', _fake_aux)

    session = MagicMock()
    session.session_id = 'title-latest'
    session.messages = [
        {'role': 'user', 'content': 'Opening request'},
        {'role': 'assistant', 'content': 'Opening answer'},
        {'role': 'user', 'content': 'Latest request'},
        {'role': 'assistant', 'content': 'Latest answer'},
    ]

    title, status, _raw = streaming.generate_session_title_for_session(session, prefer_latest=True)
    assert (title, status) == ('Generated Title', 'llm_aux')
    assert captured['user_text'] == 'Latest request'
    assert 'Latest request' not in (captured['recent_user_texts'] or [])


# --- unstamped human text must survive the marker fallback -------------------
# Review on #9398: ``_title_is_internal_user_text`` treated ANY text opening
# with ``[IMPORTANT: `` as an injected notification, and
# ``_title_strip_control_head`` returned '' for a body with no blank-line
# separator — so an ordinary bracketed instruction from a human was dropped
# whole and title generation returned ``empty_user_message``. Normal WebUI
# messages carry no ``_source`` stamp, so allowing an explicit ``webui`` stamp
# would not protect them. A text prefix alone is not notification provenance.

HUMAN_BRACKETED_REQUEST = '[IMPORTANT: Fix the certificate renewal failure before deploying.]'


def test_a_human_bracketed_instruction_is_not_treated_as_a_notification():
    assert streaming._title_is_internal_user_text(HUMAN_BRACKETED_REQUEST) is False


def test_a_human_bracketed_instruction_survives_the_selector():
    messages = [
        {'role': 'user', 'content': HUMAN_BRACKETED_REQUEST},
        {'role': 'assistant', 'content': 'Renewing the certificate now.'},
    ]
    assert streaming._title_exchange_for_unresolved_title(messages) == (
        HUMAN_BRACKETED_REQUEST,
        'Renewing the certificate now.',
    )


def test_a_marker_led_human_question_is_kept_whole():
    # A parser question that opens by quoting a real marker shape: the leading
    # marker must not cost the human their request. The block is peeled by its
    # skeleton and the human's own words survive (whitespace is normalised by
    # ``_title_user_request_text``, as for every other request).
    question = (
        '[IMPORTANT: Background process proc_1 completed (exit_code=0).\n'
        'Command: x\nOutput:\ny] why does this show up twice?'
    )
    messages = [
        {'role': 'user', 'content': question},
        {'role': 'assistant', 'content': 'Because two completions drained.'},
    ]
    user_text, assistant_text = streaming._title_exchange_for_unresolved_title(messages)
    assert user_text == 'why does this show up twice?'
    assert assistant_text == 'Because two completions drained.'


def test_a_two_paragraph_human_request_keeps_its_first_paragraph():
    request = '[IMPORTANT: Fix the cert renewal.]\n\nAlso check the nginx config afterwards.'
    messages = [
        {'role': 'user', 'content': request},
        {'role': 'assistant', 'content': 'On it.'},
    ]
    user_text, _assistant = streaming._title_exchange_for_unresolved_title(messages)
    assert user_text == (
        '[IMPORTANT: Fix the cert renewal.] Also check the nginx config afterwards.'
    )


def test_a_human_bracketed_instruction_survives_manual_regeneration(monkeypatch):
    """The real manual caller must reach the title route, not empty_user_message."""
    captured = {}

    def _fake_aux(user_text, assistant_text, **kwargs):
        captured['user_text'] = user_text
        captured['recent_user_texts'] = kwargs.get('recent_user_texts')
        return 'Certificate Renewal Fix', 'llm_aux', ''

    monkeypatch.setattr(profiles_api, 'profile_env_for_background_worker', lambda *a, **k: _ProfileEnv())
    monkeypatch.setattr(streaming, '_aux_title_generation_enabled', lambda: True)
    monkeypatch.setattr(streaming, '_generate_llm_session_title_via_aux', _fake_aux)

    session = MagicMock()
    session.session_id = 'title-human-bracket'
    session.messages = [
        {'role': 'user', 'content': HUMAN_BRACKETED_REQUEST},
        {'role': 'assistant', 'content': 'Renewing the certificate now.'},
    ]

    title, status, _raw = streaming.generate_session_title_for_session(session)
    assert status != 'empty_user_message'
    assert (title, status) == ('Certificate Renewal Fix', 'llm_aux')
    assert captured['user_text'] == HUMAN_BRACKETED_REQUEST


def test_a_stamped_notification_is_still_excluded_as_a_positive_control():
    """The fix must not weaken the structured-stamp exclusion."""
    for row in (
        {'_source': 'process_wakeup', 'content': HUMAN_BRACKETED_REQUEST},
        {'_source': 'delegation_wakeup', 'content': HUMAN_BRACKETED_REQUEST},
        {'display_kind': 'steer', 'content': HUMAN_BRACKETED_REQUEST},
        {'display_kind': 'hidden', 'content': HUMAN_BRACKETED_REQUEST},
    ):
        msg = {'role': 'user', **row}
        assert streaming._title_row_is_internal_user(msg) is True, row
        assert streaming._title_user_request_text(msg) == '', row


# --- notification output may itself contain brackets -------------------------
# A completion's ``Output:`` body is free text, so it can carry ``]``. Matching
# the block boundary at the first ``]`` inside that output left the tail
# (``Build failed]``) looking like a human request, which then became a title
# source or a context sample.

def test_a_notification_whose_output_contains_brackets_is_still_a_notification():
    row = (
        '[IMPORTANT: Background process proc_1 completed (exit_code=1).\n'
        'Command: make\n'
        'Output:\nitems=[1, 2]\nBuild failed]'
    )
    assert streaming._title_is_internal_user_text(row) is True
    assert streaming._title_strip_control_head(row) == ''
    assert streaming._title_user_request_text({'role': 'user', 'content': row}) == ''
    messages = [{'role': 'user', 'content': row}, {'role': 'assistant', 'content': 'ok'}]
    assert streaming._title_exchange_for_unresolved_title(messages) == ('', '')


def test_a_bracketed_output_notification_still_keeps_a_glued_request():
    row = (
        '[IMPORTANT: Background process proc_1 completed (exit_code=1).\n'
        'Command: make\n'
        'Output:\nitems=[1, 2]\nBuild failed]\n\n'
        'Now fix the sidebar title controls'
    )
    messages = [{'role': 'user', 'content': row}, {'role': 'assistant', 'content': 'ok'}]
    assert streaming._title_exchange_for_unresolved_title(messages) == (
        'Now fix the sidebar title controls',
        'ok',
    )


def test_a_bracketed_watch_match_output_is_still_a_notification():
    row = (
        '[IMPORTANT: Background process proc_1 matched watch pattern "boom".\n'
        'Command: x\n'
        'Matched output:\narr=[9]\nboom]'
    )
    assert streaming._title_strip_control_head(row) == ''
    assert streaming._title_user_request_text({'role': 'user', 'content': row}) == ''


# --- neither the marker word nor the last bracket is provenance -------------
# Review on #9398 (round 3). Two shapes still cost a human their request:
#   * a request that OPENS with a marker literal (``[OUT-OF-BAND USER MESSAGE]``,
#     ``[IMPORTANT: Background process configuration …]``) was dropped whole by
#     the prefix table + a no-blank-line ``''`` from ``_title_strip_control_head``;
#   * a human question glued after a notification's output lost everything but
#     its last character, because the block boundary was the LAST ``]`` in the
#     text — which belonged to the human's own ``[WARN]``.
# Provenance is structural: a fixed formatter skeleton / frame literal for the
# block, and a bracket-balanced close for the output body.

MARKER_QUOTING_REQUEST = (
    '[OUT-OF-BAND USER MESSAGE] is the literal marker our parser must recognize; '
    'fix the parser.'
)
IMPORTANT_PREFIX_REQUEST = (
    '[IMPORTANT: Background process configuration needs fixing before deployment.]'
)
GLUED_AFTER_BRACKETED_OUTPUT = (
    '[IMPORTANT: Background process proc_1 completed (exit_code=0).\n'
    'Command: x\n'
    'Output:\n'
    'y] why does this print [WARN]?'
)
TRAILING_QUESTION = 'why does this print [WARN]?'

MARKER_LEADING_CASES = (
    (MARKER_QUOTING_REQUEST, MARKER_QUOTING_REQUEST),
    (IMPORTANT_PREFIX_REQUEST, IMPORTANT_PREFIX_REQUEST),
    (GLUED_AFTER_BRACKETED_OUTPUT, TRAILING_QUESTION),
)


def test_a_marker_word_at_the_start_is_not_notification_provenance():
    for request in (MARKER_QUOTING_REQUEST, IMPORTANT_PREFIX_REQUEST):
        assert streaming._title_is_internal_user_text(request) is False, request
        assert streaming._title_user_request_text(
            {'role': 'user', 'content': request}
        ) == request, request


def test_a_marker_leading_request_survives_the_selector():
    for request in (MARKER_QUOTING_REQUEST, IMPORTANT_PREFIX_REQUEST):
        messages = [
            {'role': 'user', 'content': request},
            {'role': 'assistant', 'content': 'On it.'},
        ]
        assert streaming._title_exchange_for_unresolved_title(messages) == (
            request,
            'On it.',
        ), request


def test_the_block_closes_before_the_humans_own_brackets():
    # The output is ``y``; the close is the ``]`` glued to it, and ``[WARN]``
    # belongs to the human's question.
    assert streaming._title_strip_control_head(GLUED_AFTER_BRACKETED_OUTPUT) == TRAILING_QUESTION
    messages = [
        {'role': 'user', 'content': GLUED_AFTER_BRACKETED_OUTPUT},
        {'role': 'assistant', 'content': 'Because stderr is not captured.'},
    ]
    assert streaming._title_exchange_for_unresolved_title(messages) == (
        TRAILING_QUESTION,
        'Because stderr is not captured.',
    )


def test_every_remaining_case_reaches_the_manual_caller(monkeypatch):
    """The real manual caller must reach the title route on all three shapes."""
    captured = {}

    def _fake_aux(user_text, assistant_text, **kwargs):
        captured['user_text'] = user_text
        return 'Parser Provenance Fix', 'llm_aux', ''

    monkeypatch.setattr(profiles_api, 'profile_env_for_background_worker', lambda *a, **k: _ProfileEnv())
    monkeypatch.setattr(streaming, '_aux_title_generation_enabled', lambda: True)
    monkeypatch.setattr(streaming, '_generate_llm_session_title_via_aux', _fake_aux)

    for index, (row, expected) in enumerate(MARKER_LEADING_CASES):
        session = MagicMock()
        session.session_id = f'title-marker-provenance-{index}'
        session.messages = [
            {'role': 'user', 'content': row},
            {'role': 'assistant', 'content': 'On it.'},
        ]
        title, status, _raw = streaming.generate_session_title_for_session(session)
        assert status != 'empty_user_message', row
        assert (title, status) == ('Parser Provenance Fix', 'llm_aux'), row
        assert captured['user_text'] == expected, row


# --- the output's brackets are arbitrary text, not a balanced structure ------
# Review on #9398 (round 4). ``Output:`` is command output, so an unmatched ``]``
# inside it (``notice ] marker``) is not the formatter's closing bracket. The
# block close is structural — the last character before the block's blank line,
# or of the value when there is none — so a lone ``]`` in the output neither
# truncates the block nor leaks its tail (``marker Build failed]``) as a request.

_ORPHAN_BRACKET_COMPLETION = (
    '[IMPORTANT: Background process proc_1 completed (exit_code=1).\n'
    'Command: make\n'
    'Output:\nnotice ] marker\nBuild failed]'
)
_ORPHAN_BRACKET_WATCH_MATCH = (
    '[IMPORTANT: Background process proc_1 matched watch pattern "fail".\n'
    'Command: make\n'
    'Matched output:\nnotice ] marker\nBuild failed]'
)


def test_a_notification_whose_output_has_an_unmatched_bracket_is_still_a_notification():
    assert streaming._title_is_internal_user_text(_ORPHAN_BRACKET_COMPLETION) is True
    assert streaming._title_strip_control_head(_ORPHAN_BRACKET_COMPLETION) == ''
    assert streaming._title_user_request_text(
        {'role': 'user', 'content': _ORPHAN_BRACKET_COMPLETION}) == ''
    messages = [
        {'role': 'user', 'content': _ORPHAN_BRACKET_COMPLETION},
        {'role': 'assistant', 'content': 'ok'},
    ]
    assert streaming._title_exchange_for_unresolved_title(messages) == ('', '')


def test_an_unmatched_bracket_notification_keeps_the_request_after_a_blank_line():
    row = _ORPHAN_BRACKET_COMPLETION + '\n\nRepair the build configuration'
    messages = [{'role': 'user', 'content': row}, {'role': 'assistant', 'content': 'ok'}]
    assert streaming._title_exchange_for_unresolved_title(messages) == (
        'Repair the build configuration',
        'ok',
    )


def test_a_watch_match_notification_with_an_unmatched_bracket_is_still_a_notification():
    assert streaming._title_is_internal_user_text(_ORPHAN_BRACKET_WATCH_MATCH) is True
    assert streaming._title_strip_control_head(_ORPHAN_BRACKET_WATCH_MATCH) == ''
    assert streaming._title_user_request_text(
        {'role': 'user', 'content': _ORPHAN_BRACKET_WATCH_MATCH}) == ''
    messages = [
        {'role': 'user', 'content': _ORPHAN_BRACKET_WATCH_MATCH},
        {'role': 'assistant', 'content': 'ok'},
    ]
    assert streaming._title_exchange_for_unresolved_title(messages) == ('', '')


def test_an_unmatched_bracket_watch_match_keeps_the_request_after_a_blank_line():
    row = _ORPHAN_BRACKET_WATCH_MATCH + '\n\nRepair the build configuration'
    messages = [{'role': 'user', 'content': row}, {'role': 'assistant', 'content': 'ok'}]
    assert streaming._title_exchange_for_unresolved_title(messages) == (
        'Repair the build configuration',
        'ok',
    )


# --- a human suffix that itself ends in a bracket ----------------------------
# Review on #9398 (round 5). The round-4 fast path read "the block's last
# character is ``]``" as the formatter's close, so a request glued onto the
# same line lost its own trailing bracket: ``y] Explain [WARN]`` was consumed
# whole and the selector returned ``('', '')``. The close is the LAST ``]`` no
# output bracket is open at, so the human's paired ``[WARN]`` is not a
# candidate and the suffix survives.

_BRACKET_SUFFIX_COMPLETION = (
    '[IMPORTANT: Background process proc_title_review completed (exit_code=0).\n'
    'Command: build\n'
    'Output:\ny] Explain [WARN]'
)
_BRACKET_SUFFIX_WATCH_MATCH = (
    '[IMPORTANT: Background process proc_title_review matched watch pattern "boom".\n'
    'Command: build\n'
    'Matched output:\ny] Explain [WARN]'
)
_BRACKET_SUFFIX_REQUEST = 'Explain [WARN]'
_BRACKET_SUFFIX_ANSWER = 'Because the linter is strict.'


def test_a_completion_suffix_ending_in_a_bracket_survives_the_selector():
    messages = [
        {'role': 'user', 'content': _BRACKET_SUFFIX_COMPLETION},
        {'role': 'assistant', 'content': _BRACKET_SUFFIX_ANSWER},
    ]
    assert streaming._title_exchange_for_unresolved_title(messages) == (
        _BRACKET_SUFFIX_REQUEST,
        _BRACKET_SUFFIX_ANSWER,
    )


def test_a_watch_match_suffix_ending_in_a_bracket_survives_the_selector():
    messages = [
        {'role': 'user', 'content': _BRACKET_SUFFIX_WATCH_MATCH},
        {'role': 'assistant', 'content': _BRACKET_SUFFIX_ANSWER},
    ]
    assert streaming._title_exchange_for_unresolved_title(messages) == (
        _BRACKET_SUFFIX_REQUEST,
        _BRACKET_SUFFIX_ANSWER,
    )


def _manual_title_for(monkeypatch, row, session_id):
    """Run the real manual caller and return its (title, status) plus input."""
    captured = {}

    def _fake_aux(user_text, assistant_text, **kwargs):
        captured['user_text'] = user_text
        return 'Bracket Suffix Fix', 'llm_aux', ''

    monkeypatch.setattr(profiles_api, 'profile_env_for_background_worker', lambda *a, **k: _ProfileEnv())
    monkeypatch.setattr(streaming, '_aux_title_generation_enabled', lambda: True)
    monkeypatch.setattr(streaming, '_generate_llm_session_title_via_aux', _fake_aux)

    session = MagicMock()
    session.session_id = session_id
    session.messages = [
        {'role': 'user', 'content': row},
        {'role': 'assistant', 'content': _BRACKET_SUFFIX_ANSWER},
    ]
    title, status, _raw = streaming.generate_session_title_for_session(session)
    return (title, status), captured


def test_a_completion_suffix_ending_in_a_bracket_survives_manual_regeneration(monkeypatch):
    (title, status), captured = _manual_title_for(
        monkeypatch, _BRACKET_SUFFIX_COMPLETION, 'title-bracket-suffix-completion'
    )
    assert status != 'empty_user_message'
    assert (title, status) == ('Bracket Suffix Fix', 'llm_aux')
    assert captured['user_text'] == _BRACKET_SUFFIX_REQUEST


def test_a_watch_match_suffix_ending_in_a_bracket_survives_manual_regeneration(monkeypatch):
    (title, status), captured = _manual_title_for(
        monkeypatch, _BRACKET_SUFFIX_WATCH_MATCH, 'title-bracket-suffix-watch-match'
    )
    assert status != 'empty_user_message'
    assert (title, status) == ('Bracket Suffix Fix', 'llm_aux')
    assert captured['user_text'] == _BRACKET_SUFFIX_REQUEST
