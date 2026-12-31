import sys
import time
from concurrent.futures import Future
from io import BytesIO
from pathlib import Path
from queue import Queue
from types import SimpleNamespace

import pytest


def test_prepare_chat_start_sets_provisional_title_for_default_session(tmp_path, monkeypatch):
    from api.models import Session
    from api.routes import _prepare_chat_start_session_for_stream

    saved = []

    def fake_save(self, *args, **kwargs):
        saved.append(
            {
                "title": self.title,
                "pending_user_message": self.pending_user_message,
                "active_stream_id": self.active_stream_id,
            }
        )

    monkeypatch.setattr(Session, "save", fake_save)

    s = Session(session_id="test-early-title", title="Untitled")
    _prepare_chat_start_session_for_stream(
        s,
        msg="Can you conclude whether early WebUI session titles are possible?",
        attachments=[],
        workspace=str(tmp_path),
        model="test-model",
        model_provider=None,
        stream_id="stream-1",
        started_at=123.0,
    )

    assert s.title != "Untitled"
    assert "early WebUI session titles" in s.title or s.title.startswith("Can you conclude")
    assert saved[-1]["title"] == s.title
    assert saved[-1]["pending_user_message"] == "Can you conclude whether early WebUI session titles are possible?"
    assert saved[-1]["active_stream_id"] == "stream-1"


def test_prepare_chat_start_sets_provisional_title_in_eager_save_mode(tmp_path, monkeypatch):
    from api.models import Session
    import api.routes as routes

    saved = []

    def fake_save(self, *args, **kwargs):
        saved.append({"title": self.title, "messages": list(self.messages)})

    monkeypatch.setattr(Session, "save", fake_save)
    monkeypatch.setattr(routes, "get_webui_session_save_mode", lambda: "eager")

    s = Session(session_id="test-eager-early-title", title="Untitled")
    routes._prepare_chat_start_session_for_stream(
        s,
        msg="Can eager session save also get early titles?",
        attachments=[],
        workspace=str(tmp_path),
        model="test-model",
        model_provider=None,
        stream_id="stream-1",
        started_at=123.0,
    )

    assert s.title != "Untitled"
    assert s.messages[-1]["role"] == "user"
    assert s.messages[-1]["content"] == "Can eager session save also get early titles?"
    assert saved[-1]["title"] == s.title


def test_prepare_chat_start_does_not_overwrite_manual_title(tmp_path, monkeypatch):
    from api.models import Session
    from api.routes import _prepare_chat_start_session_for_stream

    monkeypatch.setattr(Session, "save", lambda self, *a, **k: None)

    s = Session(session_id="test-manual-title", title="My Manual Title")
    _prepare_chat_start_session_for_stream(
        s,
        msg="This prompt should not replace the title",
        attachments=[],
        workspace=str(tmp_path),
        model="test-model",
        model_provider=None,
        stream_id="stream-1",
        started_at=123.0,
    )

    assert s.title == "My Manual Title"


def test_start_chat_stream_response_includes_provisional_title(tmp_path, monkeypatch):
    from api.models import Session
    import api.routes as routes

    monkeypatch.setattr(Session, "save", lambda self, *a, **k: None)
    monkeypatch.setattr(routes, "set_last_workspace", lambda workspace, **_kw: None)
    monkeypatch.setattr(routes, "create_stream_channel", lambda: object())
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: None)

    class ImmediateThread:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

        def start(self):
            return None

    monkeypatch.setattr(routes.threading, "Thread", ImmediateThread)

    s = Session(session_id="test-start-response-title", title="Untitled")
    response = routes._start_chat_stream_for_session(
        s,
        msg="Please design early session titles for Hermes WebUI",
        attachments=[],
        workspace=str(tmp_path),
        model="test-model",
        model_provider=None,
    )

    try:
        routes.STREAMS.pop(response["stream_id"], None)
    except Exception:
        pass

    assert response["title"] == s.title
    assert response["title"] != "Untitled"


def test_prompt_provisional_title_still_counts_as_provisional_after_response():
    from api.models import title_from
    from api.streaming import _is_provisional_title

    messages = [
        {"role": "user", "content": "Can you implement early session titles in Hermes WebUI?"},
        {"role": "assistant", "content": "Yes, here is the plan..."},
    ]
    provisional = title_from(messages, "Untitled")
    assert _is_provisional_title(provisional, messages)


def test_prompt_prefix_manual_title_is_not_treated_as_provisional():
    from api.models import title_from
    from api.streaming import _is_provisional_title

    messages = [
        {"role": "user", "content": "Can you implement early session titles in Hermes WebUI?"},
        {"role": "assistant", "content": "Yes, here is the plan..."},
    ]
    provisional = title_from(messages, "Untitled")
    manual_prefix = provisional[: max(3, min(12, len(provisional) - 1))]

    assert manual_prefix
    assert provisional.startswith(manual_prefix)
    assert manual_prefix != provisional
    assert not _is_provisional_title(manual_prefix, messages)


def test_messages_js_applies_chat_start_title():
    src = Path("static/messages.js").read_text(encoding="utf-8")
    assert "applySessionTitleUpdate" in src
    assert "startData.title" in src or "provisional_title" in src
    assert "addEventListener('title'" in src
    assert "_sessionTitleLooksDefaultOrProvisional" in src
    assert "options.force" in src
    assert "_sessionTitleProvisionalBySid" in src
    assert "rememberProvisional:true" in src
    assert "provisionalText:displayText.slice(0,64)" in src


@pytest.mark.parametrize('timing', ['early', 'late', 'after_fallback', 'manual', 'cancelled'])
def test_agent_title_reaches_saved_session_and_sidebar(tmp_path, monkeypatch, timing):
    from api import models, routes, streaming
    from api.session_events import subscribe_session_events, unsubscribe_session_events
    from api.session_ops import apply_session_title_rename

    monkeypatch.setattr(models, 'SESSION_DIR', tmp_path)
    monkeypatch.setattr(models, 'SESSION_INDEX_FILE', tmp_path / '_index.json')
    monkeypatch.setattr(models, 'SESSIONS', models.SESSIONS.copy())
    monkeypatch.setattr(streaming, 'SESSIONS', models.SESSIONS)
    monkeypatch.setattr(routes, 'SESSIONS', models.SESSIONS)

    prompt = 'Investigate why the title in the sidebar contains my opening sentence'
    messages = [
        {'role': 'user', 'content': prompt, 'timestamp': 123},
        {'role': 'assistant', 'content': 'The two stores disagree.', 'timestamp': 124},
    ]
    provisional = models.title_from(messages)
    session = models.Session(
        session_id='agent-title-session', profile='work', title=provisional, messages=messages,
    )
    session.save()
    models.SESSIONS[session.session_id] = session
    updated_at = session.updated_at
    fallback = {'fallback_title': None}
    settled = Future()
    events = subscribe_session_events()
    summary = 'Investigate sidebar title synchronization'
    try:
        on_title = streaming._agent_title_callback(
            session.session_id, 'work', settled, fallback, clear_generation=session.clear_generation,
        )
        on_title(provisional, 'derived')
        assert events.empty()
        if timing == 'early':
            on_title(summary, 'llm')
            assert models.Session.load(session.session_id).title == provisional
            assert events.empty()
        if timing == 'after_fallback':
            session.title = 'Local automatic summary'
            session.llm_title_generated = True
            fallback['fallback_title'] = session.title
            session.save(touch_updated_at=False)
        if timing == 'manual':
            apply_session_title_rename(session, 'Keep my title')
            session.save(touch_updated_at=False)
        if timing == 'cancelled':
            settled.cancel()
        else:
            settled.set_result(None)
        if timing != 'early':
            on_title(summary, 'llm')

        saved = models.Session.load(session.session_id)
        assert saved.updated_at == updated_at
        assert saved.messages == messages
        if timing in ('manual', 'cancelled'):
            assert saved.title == ('Keep my title' if timing == 'manual' else provisional)
            assert events.empty()
        else:
            assert saved.title == summary
            assert saved.llm_title_generated and not saved.manual_title
            event = events.get_nowait()
            assert event['reason'] == 'agent_title'
            assert event['profile'] == 'work'
            assert event['session_id'] == session.session_id
            on_title(summary, 'llm')
            assert events.empty()
    finally:
        unsubscribe_session_events(events)


@pytest.mark.parametrize('clear', [False, True])
def test_agent_title_callback_survives_stream_end(tmp_path, monkeypatch, clear):
    from api import config, models, routes, streaming
    from api.session_events import subscribe_session_events, unsubscribe_session_events

    monkeypatch.setattr(models, 'SESSION_DIR', tmp_path)
    monkeypatch.setattr(models, 'SESSION_INDEX_FILE', tmp_path / '_index.json')
    monkeypatch.setattr(streaming, 'SESSION_DIR', tmp_path)
    monkeypatch.setattr(config, 'SESSION_DIR', tmp_path)
    monkeypatch.setattr(models, '_sync_sidecar_from_state_db_if_newer', lambda *_a, **_kw: False)
    monkeypatch.setattr('api.state_sync.sync_session_cwd_background', lambda *_a, **_kw: None)
    monkeypatch.setattr(config, 'get_config', lambda *_a, **_kw: {})
    monkeypatch.setattr(config, '_resolve_cli_toolsets', lambda *_a, **_kw: [])
    monkeypatch.setitem(sys.modules, 'hermes_state', SimpleNamespace(SessionDB=lambda *_a, **_kw: object()))
    monkeypatch.setattr(streaming, 'resolve_model_provider', lambda *_a, **_kw: ('gpt-4o', 'openai', None))
    monkeypatch.setattr(streaming, '_title_exchange_for_unresolved_title', lambda _messages: (None, None))

    callbacks = []

    class ControlledAgent:
        def __init__(self, **kwargs):
            self.session_id = kwargs['session_id']
            self.context_compressor = None
            self.session_prompt_tokens = self.session_completion_tokens = 0
            self.session_estimated_cost_usd = None
            self.reasoning_config = self.ephemeral_system_prompt = None

        def run_conversation(self, **kwargs):
            callback = getattr(self, '_on_session_title', None)
            if callable(callback):
                callbacks.append(callback)
            return {'messages': [
                {'role': 'user', 'content': kwargs['persist_user_message']},
                {'role': 'assistant', 'content': 'I checked the title update.'},
            ]}

        def commit_memory_session(self):
            pass

    monkeypatch.setattr(streaming, '_get_ai_agent', lambda: ControlledAgent)
    sid = 'late-title-after-clear' if clear else 'late-title-after-stream-end'
    session = models.Session(session_id=sid, workspace=str(tmp_path), model='gpt-4o')
    monkeypatch.setitem(models.SESSIONS, sid, session)

    def run_turn(prompt, stream_id):
        session.active_stream_id = stream_id
        session.pending_user_message = prompt
        session.pending_started_at = time.time()
        session.pending_user_source = 'webui'
        session.save()
        frames = Queue()
        monkeypatch.setitem(config.STREAMS, stream_id, frames)
        config.register_stream_owner(stream_id, sid)
        streaming._run_agent_streaming(sid, prompt, 'gpt-4o', str(tmp_path), stream_id)
        assert [frame[0] for frame in frames.queue if frame[0] in ('done', 'stream_end', 'apperror')] == [
            'done', 'stream_end',
        ]

    try:
        run_turn('Investigate the first sidebar issue', 'late-title-first')
        if clear:
            body = ('{"session_id":"%s"}' % sid).encode()
            handler = SimpleNamespace(headers={'Content-Length': str(len(body))}, rfile=BytesIO(body))
            monkeypatch.setattr(routes, '_check_csrf', lambda _handler: True)
            monkeypatch.setattr(routes, 'j', lambda _handler, payload: payload)
            assert routes.handle_post(handler, SimpleNamespace(path='/api/session/clear'))['ok']
            assert models.Session.load(sid).clear_generation
            run_turn('Investigate a different sidebar issue', 'late-title-second')

        events = subscribe_session_events()
        try:
            assert callbacks, 'Expected WebUI to install an Agent session-title callback'
            if clear:
                provisional = models.Session.load(sid).title
                callbacks[0]('Old conversation summary', 'llm')
                assert models.Session.load(sid).title == provisional
                assert events.empty()
            callbacks[-1]('Current conversation summary', 'llm')
            assert models.Session.load(sid).title == 'Current conversation summary'
            event = events.get_nowait()
            assert event['session_id'] == sid
            assert event['reason'] == 'agent_title'
        finally:
            unsubscribe_session_events(events)
    finally:
        config._evict_session_agent(sid)


def _setup_streaming_title_fixture(tmp_path, monkeypatch, sid):
    from api import config, models, routes, streaming

    monkeypatch.setattr(models, 'SESSION_DIR', tmp_path)
    monkeypatch.setattr(models, 'SESSION_INDEX_FILE', tmp_path / '_index.json')
    monkeypatch.setattr(streaming, 'SESSION_DIR', tmp_path)
    monkeypatch.setattr(config, 'SESSION_DIR', tmp_path)
    monkeypatch.setattr(routes, 'SESSION_DIR', tmp_path)
    monkeypatch.setattr(models, '_sync_sidecar_from_state_db_if_newer', lambda *_a, **_kw: False)
    monkeypatch.setattr('api.state_sync.sync_session_cwd_background', lambda *_a, **_kw: None)
    monkeypatch.setattr(config, 'get_config', lambda *_a, **_kw: {})
    monkeypatch.setattr(config, '_resolve_cli_toolsets', lambda *_a, **_kw: [])
    monkeypatch.setitem(sys.modules, 'hermes_state', SimpleNamespace(SessionDB=lambda *_a, **_kw: object()))
    monkeypatch.setattr(streaming, 'resolve_model_provider', lambda *_a, **_kw: ('gpt-4o', 'openai', None))
    monkeypatch.setattr(streaming, '_title_exchange_for_unresolved_title', lambda _messages: (None, None))

    callbacks = []

    class ControlledAgent:
        def __init__(self, **kwargs):
            self.session_id = kwargs['session_id']
            self.context_compressor = None
            self.session_prompt_tokens = self.session_completion_tokens = 0
            self.session_estimated_cost_usd = None
            self.reasoning_config = self.ephemeral_system_prompt = None

        def run_conversation(self, **kwargs):
            cb = getattr(self, '_on_session_title', None)
            if callable(cb):
                callbacks.append(cb)
            return {'messages': [
                {'role': 'user', 'content': kwargs['persist_user_message']},
                {'role': 'assistant', 'content': 'Reply for ' + kwargs['persist_user_message']},
            ]}

        def commit_memory_session(self):
            pass

    monkeypatch.setattr(streaming, '_get_ai_agent', lambda: ControlledAgent)
    session = models.Session(session_id=sid, workspace=str(tmp_path), model='gpt-4o')
    monkeypatch.setitem(models.SESSIONS, sid, session)

    def run_turn(prompt, stream_id):
        current = models.SESSIONS.get(sid) or models.Session.load(sid)
        current.active_stream_id = stream_id
        current.pending_user_message = prompt
        current.pending_started_at = time.time()
        current.pending_user_source = 'webui'
        current.save()
        models.SESSIONS[sid] = current
        frames = Queue()
        monkeypatch.setitem(config.STREAMS, stream_id, frames)
        config.register_stream_owner(stream_id, sid)
        streaming._run_agent_streaming(sid, prompt, 'gpt-4o', str(tmp_path), stream_id)
        assert [frame[0] for frame in frames.queue if frame[0] in ('done', 'stream_end', 'apperror')] == [
            'done', 'stream_end',
        ]

    return models, config, streaming, callbacks, run_turn


def _post_route(monkeypatch, routes, path, payload):
    import json

    body = json.dumps(payload).encode()
    handler = SimpleNamespace(headers={'Content-Length': str(len(body))}, rfile=BytesIO(body))
    monkeypatch.setattr(routes, '_check_csrf', lambda _handler: True)
    monkeypatch.setattr(routes, 'j', lambda _handler, data, status=200: data)
    return routes.handle_post(handler, SimpleNamespace(path=path))


@pytest.mark.parametrize('scenario', ['insights', 'long', 'trivial', 'foreign_sidecar'])
def test_late_agent_title_uses_shared_persistence(tmp_path, monkeypatch, scenario):
    from api import routes
    from api.session_events import subscribe_session_events, unsubscribe_session_events

    sid = 'shared-title-' + scenario
    models, config, streaming, callbacks, run_turn = _setup_streaming_title_fixture(
        tmp_path, monkeypatch, sid,
    )
    synced = []
    monkeypatch.setattr(routes, '_sync_session_title_to_insights', lambda session: synced.append(session.title))
    run_turn('Investigate the sidebar title persistence path', 'shared-title-turn-' + scenario)
    session = models.SESSIONS[sid]
    previous = models.Session.load(sid)
    title = 'Shared title persistence'
    if scenario == 'long':
        title = 'Shared title persistence ' * 6
    elif scenario == 'trivial':
        title = 'Done'
    elif scenario == 'foreign_sidecar':
        session._sidecar_names_other_session = 'another-session'

    events = subscribe_session_events()
    try:
        callbacks[-1](title, 'llm')
        saved = models.Session.load(sid)
        assert saved.messages == previous.messages
        assert saved.updated_at == previous.updated_at
        if scenario in ('trivial', 'foreign_sidecar'):
            assert saved.title == previous.title
            assert synced == []
            assert events.empty()
        else:
            assert saved.title == title.strip()[:80]
            assert saved.llm_title_generated
            assert synced == [saved.title]
            assert events.get_nowait()['reason'] == 'agent_title'
            assert events.empty()
    finally:
        unsubscribe_session_events(events)
        config._evict_session_agent(sid)


@pytest.mark.parametrize('scenario', ['double_clear', 'delete', 'truncate', 'evicted_newer_disk'])
def test_late_agent_title_preserves_newer_session_state(tmp_path, monkeypatch, scenario):
    from api import routes
    from api.session_events import subscribe_session_events, unsubscribe_session_events

    sid = f'preserve-state-{scenario}'
    models, config, streaming, callbacks, run_turn = _setup_streaming_title_fixture(tmp_path, monkeypatch, sid)
    try:
        run_turn('First conversation question', f'{sid}-s1')
        if scenario == 'double_clear':
            # First clear sets clear_generation to a UUID; second clear sees no
            # messages and resets clear_generation back to None.
            assert _post_route(monkeypatch, routes, '/api/session/clear', {'session_id': sid})['ok']
            assert _post_route(monkeypatch, routes, '/api/session/clear', {'session_id': sid})['ok']
            assert models.Session.load(sid).clear_generation is None
            run_turn('Brand new conversation question', f'{sid}-s2')
            before = models.Session.load(sid)
            events = subscribe_session_events()
            try:
                for cb in callbacks[:1]:
                    cb('Stale first conversation title', 'llm')
                after = models.Session.load(sid)
                assert after.title == before.title
                assert after.messages == before.messages
                assert events.empty()
            finally:
                unsubscribe_session_events(events)

        elif scenario == 'delete':
            resp = _post_route(monkeypatch, routes, '/api/session/delete', {'session_id': sid})
            assert resp.get('ok') is True
            session_file = tmp_path / f'{sid}.json'
            assert not session_file.exists()
            events = subscribe_session_events()
            try:
                for cb in callbacks:
                    cb('Zombie title after delete', 'llm')
                assert not session_file.exists()
                assert events.empty()
            finally:
                unsubscribe_session_events(events)

        elif scenario == 'truncate':
            # Simulate /api/session/truncate changing truncation_watermark and starting fresh.
            current = models.Session.load(sid)
            current.messages = []
            current.context_messages = []
            current.truncation_watermark = time.time() + 5.0
            current.title = 'Untitled'
            current.llm_title_generated = False
            current.manual_title = False
            current.save()
            models.SESSIONS[sid] = current
            run_turn('Post-truncate conversation question', f'{sid}-s2')
            before = models.Session.load(sid)
            events = subscribe_session_events()
            try:
                for cb in callbacks[:1]:
                    cb('Stale pre-truncate title', 'llm')
                after = models.Session.load(sid)
                assert after.title == before.title
                assert after.messages == before.messages
                assert events.empty()
            finally:
                unsubscribe_session_events(events)

        elif scenario == 'evicted_newer_disk':
            # Simulate a newer persisted mutation landing on disk with SESSIONS evicted
            # (or after a pre-lock read). A callback must resolve under the session lock
            # and preserve both the newer title and messages.
            newer = models.Session.load(sid)
            newer.messages.append({'role': 'user', 'content': 'Newer message after read'})
            newer.title = 'Newer persisted manual title'
            newer.manual_title = True
            newer.save()
            models.SESSIONS.pop(sid, None)

            def fail_if_unlocked_read(*_args, **_kwargs):
                raise AssertionError('callback must not read session outside the mutation lock')

            monkeypatch.setattr(streaming, 'get_session', fail_if_unlocked_read)
            events = subscribe_session_events()
            try:
                for cb in callbacks:
                    cb('Stale callback title', 'llm')
                after = models.Session.load(sid)
                assert after.title == 'Newer persisted manual title'
                assert any(m.get('content') == 'Newer message after read' for m in after.messages)
                assert events.empty()
            finally:
                unsubscribe_session_events(events)
    finally:
        config._evict_session_agent(sid)


def test_late_agent_title_reloads_metadata_only_stub(tmp_path, monkeypatch):
    from api.session_events import subscribe_session_events, unsubscribe_session_events

    sid = 'preserve-metadata-stub'
    models, config, _streaming, callbacks, run_turn = _setup_streaming_title_fixture(tmp_path, monkeypatch, sid)
    try:
        run_turn('Investigate metadata stub title handling', f'{sid}-s1')
        assert callbacks, 'Expected WebUI to install an Agent session-title callback'
        original_messages = models.Session.load(sid).messages
        stub = models.Session.load_metadata_only(sid)
        assert stub is not None and getattr(stub, '_loaded_metadata_only', False)
        models.SESSIONS[sid] = stub

        events = subscribe_session_events()
        try:
            callbacks[0]('Metadata stub resolved title', 'llm')
            after = models.Session.load(sid)
            assert after.title == 'Metadata stub resolved title'
            assert after.messages == original_messages
            assert events.get_nowait()['reason'] == 'agent_title'
        finally:
            unsubscribe_session_events(events)
    finally:
        config._evict_session_agent(sid)


@pytest.mark.parametrize(
    'after_retry',
    ['append_followup', 'truncate_same_boundary', 'truncate_after_followup'],
)
def test_late_agent_title_after_truncate_retry_fence(tmp_path, monkeypatch, after_retry):
    from api import config, models, routes, streaming
    from api.session_events import subscribe_session_events, unsubscribe_session_events

    sid = f'truncate-retry-title-{after_retry}'
    monkeypatch.setattr(models, 'SESSION_DIR', tmp_path)
    monkeypatch.setattr(models, 'SESSION_INDEX_FILE', tmp_path / '_index.json')
    monkeypatch.setattr(streaming, 'SESSION_DIR', tmp_path)
    monkeypatch.setattr(config, 'SESSION_DIR', tmp_path)
    monkeypatch.setattr(routes, 'SESSION_DIR', tmp_path)
    monkeypatch.setattr(models, '_sync_sidecar_from_state_db_if_newer', lambda *_a, **_kw: False)
    monkeypatch.setattr('api.state_sync.sync_session_cwd_background', lambda *_a, **_kw: None)
    monkeypatch.setattr(config, 'get_config', lambda *_a, **_kw: {})
    monkeypatch.setattr(config, '_resolve_cli_toolsets', lambda *_a, **_kw: [])
    monkeypatch.setitem(sys.modules, 'hermes_state', SimpleNamespace(SessionDB=lambda *_a, **_kw: object()))
    monkeypatch.setattr(streaming, 'resolve_model_provider', lambda *_a, **_kw: ('gpt-4o', 'openai', None))
    monkeypatch.setattr(streaming, '_title_exchange_for_unresolved_title', lambda _messages: (None, None))

    callbacks = []
    turn_state = {'index': 0}

    class ControlledAgent:
        def __init__(self, **kwargs):
            self.session_id = kwargs['session_id']
            self.context_compressor = None
            self.session_prompt_tokens = self.session_completion_tokens = 0
            self.session_estimated_cost_usd = None
            self.reasoning_config = self.ephemeral_system_prompt = None

        def run_conversation(self, **kwargs):
            cb = getattr(self, '_on_session_title', None)
            if callable(cb):
                callbacks.append(cb)
            ts = 1700000000.0 + turn_state['index'] * 10.0
            prompt = kwargs['persist_user_message']
            history = list(kwargs.get('conversation_history') or [])
            return {'messages': history + [
                {'role': 'user', 'content': prompt, 'timestamp': ts},
                {'role': 'assistant', 'content': 'Reply for ' + prompt, 'timestamp': ts + 0.1},
            ]}

        def commit_memory_session(self):
            pass

    monkeypatch.setattr(streaming, '_get_ai_agent', lambda: ControlledAgent)
    session = models.Session(session_id=sid, workspace=str(tmp_path), model='gpt-4o')
    monkeypatch.setitem(models.SESSIONS, sid, session)

    def run_turn(prompt, stream_id):
        turn_state['index'] += 1
        ts = 1700000000.0 + turn_state['index'] * 10.0
        current = models.SESSIONS.get(sid) or models.Session.load(sid)
        current.active_stream_id = stream_id
        current.pending_user_message = prompt
        current.pending_started_at = ts
        current.pending_user_source = 'webui'
        current.save()
        models.SESSIONS[sid] = current
        frames = Queue()
        monkeypatch.setitem(config.STREAMS, stream_id, frames)
        config.register_stream_owner(stream_id, sid)
        streaming._run_agent_streaming(sid, prompt, 'gpt-4o', str(tmp_path), stream_id)
        assert [frame[0] for frame in frames.queue if frame[0] in ('done', 'stream_end', 'apperror')] == [
            'done', 'stream_end',
        ]
        return models.Session.load(sid)

    try:
        # 1. Complete two exchanges, then truncate back to the first exchange.
        run_turn('First exchange question', f'{sid}-t1')
        s2 = run_turn('Second exchange question', f'{sid}-t2')
        assert len(s2.messages) == 4
        assert _post_route(monkeypatch, routes, '/api/session/truncate', {'session_id': sid, 'keep_count': 2})['ok']
        truncated = models.Session.load(sid)
        assert len(truncated.messages) == 2
        assert truncated.truncation_watermark and truncated.truncation_watermark > 0
        assert truncated.truncation_boundary == truncated.truncation_watermark

        # 2. Complete the retry while its Agent title callback is still pending.
        after_retry_session = run_turn('Retried second exchange question', f'{sid}-t3')
        assert len(after_retry_session.messages) == 4
        assert after_retry_session.truncation_watermark and after_retry_session.truncation_watermark > 0
        retry_cb = callbacks[-1]

        if after_retry == 'append_followup':
            # 3. Complete an ordinary append-only follow-up; watermark advances.
            after_followup = run_turn('Ordinary follow-up question', f'{sid}-t4')
            assert len(after_followup.messages) == 6
            assert after_followup.truncation_watermark > after_retry_session.truncation_watermark
            events = subscribe_session_events()
            try:
                retry_cb('Retry summary title', 'llm')
                after = models.Session.load(sid)
                assert after.title == 'Retry summary title'
                assert after.llm_title_generated is True
                assert len(after.messages) == 6
                event = events.get_nowait()
                assert event['reason'] == 'agent_title'
                assert event['session_id'] == sid
            finally:
                unsubscribe_session_events(events)

        elif after_retry == 'truncate_same_boundary':
            # Subsequent real truncation back to the exact same keep_count=2
            # keeps truncation_boundary equal to ts(A1), while shrink/transcript
            # generations advance.
            assert _post_route(monkeypatch, routes, '/api/session/truncate', {'session_id': sid, 'keep_count': 2})['ok']
            before = models.Session.load(sid)
            assert len(before.messages) == 2
            events = subscribe_session_events()
            try:
                retry_cb('Stale retry title after re-truncate', 'llm')
                after = models.Session.load(sid)
                assert after.title == before.title
                assert after.messages == before.messages
                assert events.empty()
            finally:
                unsubscribe_session_events(events)

        elif after_retry == 'truncate_after_followup':
            after_followup = run_turn('Ordinary follow-up question', f'{sid}-t4')
            assert len(after_followup.messages) == 6
            assert _post_route(monkeypatch, routes, '/api/session/truncate', {'session_id': sid, 'keep_count': 4})['ok']
            before = models.Session.load(sid)
            assert len(before.messages) == 4
            events = subscribe_session_events()
            try:
                retry_cb('Stale retry title after later truncate', 'llm')
                after = models.Session.load(sid)
                assert after.title == before.title
                assert after.messages == before.messages
                assert events.empty()
            finally:
                unsubscribe_session_events(events)
    finally:
        config._evict_session_agent(sid)


def test_apply_session_list_payload_syncs_active_topbar_title_during_stream_cooldown():
    import json
    from tests.test_anchor_fallback_ownership import ROOT, _function_source, _run_node_script

    sessions_js = (ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
    apply_src = _function_source(sessions_js, "_applySessionListPayload")
    sync_src = (
        _function_source(sessions_js, "_syncActiveSessionTitleFromServer")
        if "function _syncActiveSessionTitleFromServer(" in sessions_js
        else ""
    )
    script = f"""
const window = {{ _streamJustFinished: true }};
const _optimisticallyRemovedSessionIds = new Set();
let _otherProfileCount = 0, _archivedWebuiCount = 0, _archivedCliCount = 0;
let _serverWebuiSessionCount = null, _serverCliSessionCount = null;
let _serverTimeDelta = 0, _serverTz = '';
let _sidebarReferenceSessions = [], _allSessions = [], _allSessionsScope = null, _allProjects = [];
let _sessionListLoadError = null, _sessionListHasLoadedOnce = true;
let _sessionListFirstRenderAnimated = true, _sessionListSkeletonActive = false;
let _sessionListRefreshAnimationPending = false, _lastSessionListRenderSig = 'sig-1';
let _renamingSid = null, _sessionActionMenu = null, _projectPickerTeardown = null;
let _showAllProfiles = false, _activeProject = null, _sessionSourceFilter = 'all';
let _cronPollGeneration = 0;
let syncTopbarCalls = 0;
const S = {{
  activeProfile: 'default',
  session: {{
    session_id: 'sid-live',
    title: 'Provisional prompt title',
    display_title: 'Provisional prompt title',
    message_count: 2,
    last_message_at: 100,
    updated_at: 100,
  }},
}};
function _sendInProgressFor() {{ return false; }}
function syncTopbar() {{ syncTopbarCalls += 1; }}
function _reconcileActiveSessionIdleStateFromList() {{}}
function _mergeOptimisticFirstTurnSessions(rows) {{ return rows; }}
function _requestedSessionSidebarSource() {{ return 'webui'; }}
function _sessionListExcludeHiddenEnabled() {{ return false; }}
function _recordSessionProfileCount() {{}}
function _syncSessionAttentionSoundState() {{}}
function _pruneLineageReportCacheToVisibleSessions() {{}}
function _markPollingCompletionUnreadTransitions() {{}}
function _isSessionEffectivelyStreaming() {{ return false; }}
function startStreamingPoll() {{}}
function stopStreamingPoll() {{}}
function ensureSessionTimeRefreshPoll() {{}}
function ensureActiveSessionExternalRefreshPoll() {{}}
function animateNextSessionListRefresh() {{}}
function ensureSessionEventsSSE() {{}}
function _sessionListRenderSignature() {{ return 'sig-1'; }}
function _purgeStaleInflightEntries() {{}}
function renderSessionListFromCache() {{}}
{sync_src}
{apply_src}
_applySessionListPayload({{
  sessions: [{{
    session_id: 'sid-live',
    title: 'Agent Final Title',
    display_title: 'Agent Final Title',
    message_count: 2,
    last_message_at: 100,
    updated_at: 100,
  }}],
  active_profile: 'default',
}}, {{ projects: [] }}, {{ unreadGen: 0 }});
console.log(JSON.stringify({{
  title: S.session.title,
  display_title: S.session.display_title,
  syncTopbarCalls,
}}));
"""
    result = json.loads(_run_node_script(script))
    assert result == {
        "title": "Agent Final Title",
        "display_title": "Agent Final Title",
        "syncTopbarCalls": 1,
    }


def test_external_refresh_syncs_active_title_without_timestamp_or_count_change():
    import json
    from tests.test_anchor_fallback_ownership import ROOT, _function_source, _run_node_script

    sessions_js = (ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
    refresh_src = "async " + _function_source(sessions_js, "refreshActiveSessionIfExternallyUpdated")
    sync_src = (
        _function_source(sessions_js, "_syncActiveSessionTitleFromServer")
        if "function _syncActiveSessionTitleFromServer(" in sessions_js
        else ""
    )
    script = f"""
let _activeSessionExternalRefreshInFlight = false;
let _loadingSessionId = null;
let _renamingSid = null;
let syncTopbarCalls = 0;
const S = {{
  busy: false,
  activeStreamId: null,
  session: {{
    session_id: 'sid-fallback',
    title: 'Provisional title',
    display_title: 'Provisional title',
    message_count: 2,
    last_message_at: 100,
    updated_at: 100,
  }},
}};
const _isMessageReaderUnpinned = () => false;
const _isDelegatedSubagentRow = () => false;
const _isExternalSession = () => false;
const _drainSessionUpdatedPendingCount = () => {{}};
const _sendInProgressFor = () => false;
const syncTopbar = () => {{ syncTopbarCalls += 1; }};
const loadSession = async () => {{ throw new Error('must not reload transcript'); }};
const renderSessionList = async () => {{}};
const api = async () => ({{
  session: {{
    session_id: 'sid-fallback',
    title: 'Agent Settled Title',
    display_title: 'Agent Settled Title',
    message_count: 2,
    last_message_at: 100,
    updated_at: 100,
  }},
}});
{sync_src}
{refresh_src}
(async () => {{
  const outcome = await refreshActiveSessionIfExternallyUpdated('event-active-session');
  console.log(JSON.stringify({{
    outcome,
    title: S.session.title,
    display_title: S.session.display_title,
    syncTopbarCalls,
  }}));
}})();
"""
    result = json.loads(_run_node_script(script))
    assert result == {
        "outcome": "unchanged",
        "title": "Agent Settled Title",
        "display_title": "Agent Settled Title",
        "syncTopbarCalls": 1,
    }


def test_sync_active_session_title_guards_rename_inflight_and_untitled():
    import json
    from tests.test_anchor_fallback_ownership import ROOT, _function_source, _run_node_script

    sessions_js = (ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
    assert "function _syncActiveSessionTitleFromServer(" in sessions_js
    sync_src = _function_source(sessions_js, "_syncActiveSessionTitleFromServer")
    script = f"""
let syncTopbarCalls = 0;
let _renamingSid = 'sid-1';
let sendInProgress = false;
const S = {{
  session: {{ session_id: 'sid-1', title: 'Local Title', display_title: 'Local Title' }},
}};
const _sendInProgressFor = (sid) => sendInProgress && sid === 'sid-1';
const syncTopbar = () => {{ syncTopbarCalls += 1; }};
{sync_src}
const whileRenaming = _syncActiveSessionTitleFromServer({{ session_id: 'sid-1', title: 'Remote Title' }});
_renamingSid = null;
sendInProgress = true;
const whileSending = _syncActiveSessionTitleFromServer({{ session_id: 'sid-1', title: 'Remote Title' }});
sendInProgress = false;
const regressUntitled = _syncActiveSessionTitleFromServer({{ session_id: 'sid-1', title: 'Untitled' }});
const otherSid = _syncActiveSessionTitleFromServer({{ session_id: 'sid-2', title: 'Other Title' }});
const applied = _syncActiveSessionTitleFromServer({{ session_id: 'sid-1', title: 'Remote Title', display_title: 'Remote Display' }});
console.log(JSON.stringify({{
  whileRenaming,
  whileSending,
  regressUntitled,
  otherSid,
  applied,
  title: S.session.title,
  display_title: S.session.display_title,
  syncTopbarCalls,
}}));
"""
    result = json.loads(_run_node_script(script))
    assert result == {
        "whileRenaming": False,
        "whileSending": False,
        "regressUntitled": False,
        "otherSid": False,
        "applied": True,
        "title": "Remote Title",
        "display_title": "Remote Display",
        "syncTopbarCalls": 1,
    }
