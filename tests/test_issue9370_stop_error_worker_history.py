"""Issue #9370: real Stop/error workers must preserve the next model history.

These tests deliberately avoid the reconciliation helpers.  They drive the real
CLI/TUI refresh, the real streaming worker, real ``SessionDB`` writes, the real
Stop/error settlement, and a second real worker that captures the history it
hands to the model boundary.

The fixture uses ``pytest.importorskip`` for the Agent store: local runs with
the Agent checkout exercise the real SessionDB, while environments without it
skip these cases instead of failing during fixture setup.
"""

from __future__ import annotations

import copy
import queue
import threading
from types import SimpleNamespace

import pytest

import api.config as config
import api.models as models
import api.profiles as profiles
import api.routes as routes
import api.streaming as streaming


pytestmark = pytest.mark.requires_agent_modules

PRIOR_QUESTION = "PRIOR_QUESTION_9370"
PRIOR_ANSWER = "PRIOR_ANSWER_9370"
CURRENT_QUESTION = "CURRENT_QUESTION_9370"
PERSISTED_ANSWER = "PERSISTED_ANSWER_9370"
NEXT_QUESTION = "NEXT_QUESTION_9370"
STREAMED_PARTIAL = "STREAMED_PARTIAL_9370"
WORKER_EXCEPTION = "WORKER_EXCEPTION_9370"


@pytest.fixture
def worker_env(monkeypatch, tmp_path):
    """Isolate every WebUI registry used by the real worker lifecycle."""
    SessionDB = pytest.importorskip("hermes_state").SessionDB

    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    state_db = tmp_path / "state.db"
    index_file = session_dir / "_index.json"

    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: state_db)
    monkeypatch.setattr(config, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(config, "SESSION_INDEX_FILE", index_file, raising=False)
    monkeypatch.setattr(streaming, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", index_file, raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda _name: tmp_path)
    monkeypatch.setattr(profiles, "get_profile_runtime_env", lambda _home: {})
    monkeypatch.setattr(
        streaming,
        "resolve_model_provider",
        lambda *args, **kwargs: ("test-model", None, None),
    )
    monkeypatch.setattr(streaming, "get_config", lambda: {})
    monkeypatch.setattr(config, "get_config", lambda: {})
    monkeypatch.setattr(config, "get_config_for_profile_home", lambda _home, **_kwargs: {})
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *args, **kwargs: [])
    monkeypatch.setattr(routes, "get_webui_session_save_mode", lambda: "eager")
    clock = SimpleNamespace(now=14.0)
    monkeypatch.setattr(streaming.time, "time", lambda: clock.now)

    mappings = [
        models.SESSIONS,
        config.STREAMS,
        config.CANCEL_FLAGS,
        config.AGENT_INSTANCES,
        config.STREAM_PARTIAL_TEXT,
        config.STREAM_REASONING_TEXT,
        config.STREAM_LIVE_TOOL_CALLS,
        config.STREAM_GOAL_RELATED,
        config.STREAM_LAST_EVENT_ID,
        config.PRE_ADMISSION_CLAIMS,
        config.ACTIVE_RUNS,
        config.SESSION_AGENT_CACHE,
        config.SESSION_AGENT_LOCKS,
        config.SESSION_WRITEBACK_OWNERS,
        config.STREAM_SESSION_OWNERS,
    ]
    saved = [copy.copy(mapping) for mapping in mappings]
    for mapping in mappings:
        mapping.clear()
    try:
        yield SimpleNamespace(
            SessionDB=SessionDB,
            tmp_path=tmp_path,
            session_dir=session_dir,
            state_db=state_db,
            clock=clock,
        )
    finally:
        for mapping, old in zip(mappings, saved, strict=True):
            mapping.clear()
            mapping.update(old)


def _seed_claimed_tui_session(env, sid):
    """Create a real TUI transcript, then a stale claimed WebUI sidecar."""
    db = env.SessionDB(db_path=env.state_db)
    try:
        db.create_session(
            sid,
            "tui",
            display_name="claimed TUI",
            cwd=str(env.tmp_path),
        )
        db.append_message(sid, "user", PRIOR_QUESTION, timestamp=1.0)
        db.append_message(sid, "assistant", PRIOR_ANSWER, timestamp=2.0)
    finally:
        db.close()

    stale = models.Session(
        session_id=sid,
        title="claimed TUI",
        workspace=str(env.tmp_path),
        model="test-model",
        messages=[
            {"role": "user", "content": PRIOR_QUESTION, "timestamp": 1.0},
        ],
        context_messages=[
            {"role": "user", "content": PRIOR_QUESTION, "timestamp": 1.0},
        ],
        is_cli_session=True,
        source_tag="hermes-tui",
        raw_source="tui",
        session_source="tui",
        source_label="TUI",
        read_only=False,
    )
    stale.save(touch_updated_at=False)
    models.SESSIONS[sid] = stale

    refreshed = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert [row.get("content") for row in refreshed.messages] == [
        PRIOR_QUESTION,
        PRIOR_ANSWER,
    ]
    return refreshed


def _read_state_db_contents(env, sid):
    db = env.SessionDB(db_path=env.state_db)
    try:
        return [row.get("content") for row in db.get_messages(sid)]
    finally:
        db.close()


def _history_contents(history):
    return [row.get("content") for row in history if isinstance(row, dict)]


def _queue_events(q):
    return [item for item in list(q.queue) if isinstance(item, tuple) and len(item) == 2]


def _install_fake_model_boundary(monkeypatch, outcome):
    """Replace only the model/provider; WebUI worker and DB remain real."""
    runs = []
    first_entered = threading.Event()
    first_persisted = threading.Event()
    interrupted = threading.Event()

    class FakeAgent:
        def __init__(
            self,
            *,
            session_id=None,
            session_db=None,
            stream_delta_callback=None,
            **kwargs,
        ):
            self.session_id = session_id
            self.session_db = session_db
            self.stream_delta_callback = stream_delta_callback
            self.context_compressor = None
            self.ephemeral_system_prompt = None
            self.session_prompt_tokens = 0
            self.session_completion_tokens = 0
            self.session_estimated_cost_usd = None
            self.session_cache_read_tokens = 0
            self.session_cache_write_tokens = 0
            self._last_error = None

        def run_conversation(self, **kwargs):
            history = copy.deepcopy(kwargs.get("conversation_history") or [])
            runs.append(history)
            run_index = len(runs) - 1
            user_row = {
                "role": "user",
                "content": kwargs.get("persist_user_message"),
            }
            assistant_row = {"role": "assistant", "content": PERSISTED_ANSWER}

            if run_index == 0:
                first_entered.set()
                assert self.session_db is not None, "real worker did not supply SessionDB"
                self.session_db.append_message(
                    self.session_id,
                    "user",
                    kwargs.get("persist_user_message"),
                    timestamp=kwargs.get("persist_user_timestamp"),
                )
                self.session_db.append_message(
                    self.session_id,
                    "assistant",
                    PERSISTED_ANSWER,
                    timestamp=13.0,
                )
                if outcome in {"stop-with-partial", "error-with-partial"} and self.stream_delta_callback:
                    self.stream_delta_callback(STREAMED_PARTIAL)
                first_persisted.set()

                if outcome in {"stop-with-partial", "stop-without-partial"}:
                    if not interrupted.wait(timeout=10):
                        raise RuntimeError("Stop did not interrupt the fake model boundary")
                    return {
                        "completed": False,
                        "final_response": "",
                        "messages": history + [user_row, assistant_row],
                    }
                if outcome in {"error-with-partial", "error-without-partial"}:
                    raise RuntimeError(WORKER_EXCEPTION)
                return {
                    "completed": True,
                    "final_response": PERSISTED_ANSWER,
                    "messages": history + [user_row, assistant_row],
                }

            return {
                "completed": True,
                "final_response": "NEXT_ANSWER_9370",
                "messages": history
                + [
                    user_row,
                    {"role": "assistant", "content": "NEXT_ANSWER_9370"},
                ],
            }

        def interrupt(self, _message):
            interrupted.set()
            return None

    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: FakeAgent)
    return SimpleNamespace(
        runs=runs,
        first_entered=first_entered,
        first_persisted=first_persisted,
    )


def _start_first_worker(env, session, stream_id):
    q = queue.Queue()
    config.STREAMS[stream_id] = q
    routes._prepare_chat_start_session_for_stream(
        session,
        msg=CURRENT_QUESTION,
        attachments=[],
        workspace=str(env.tmp_path),
        model="test-model",
        model_provider=None,
        stream_id=stream_id,
        started_at=10.0,
    )
    return q


def _run_first_worker_in_thread(env, sid, stream_id):
    errors = []

    def _worker():
        try:
            streaming._run_agent_streaming(
                sid,
                CURRENT_QUESTION,
                "test-model",
                str(env.tmp_path),
                stream_id,
                [],
            )
        except BaseException as exc:  # surfaced by the test, not lost in a thread
            errors.append(exc)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    return thread, errors


def _join_worker(thread, errors):
    thread.join(timeout=15)
    assert not thread.is_alive(), "real streaming worker did not finish"
    assert not errors, errors


@pytest.mark.parametrize(
    "outcome",
    [
        "stop-with-partial",
        "stop-without-partial",
        "error-with-partial",
        "error-without-partial",
        "genuine-refresh",
    ],
)
def test_real_terminal_path_preserves_persisted_answer_for_next_worker(
    worker_env,
    monkeypatch,
    outcome,
):
    """Drive the real terminal path and the next worker on the same session.

    On unfixed master/PR-base, the partial Stop and both error cases lose the
    persisted answer; the no-partial Stop and genuine-refresh cases are matched
    controls that already pass.
    """
    sid = "issue9370-" + outcome
    session = _seed_claimed_tui_session(worker_env, sid)
    boundary = _install_fake_model_boundary(monkeypatch, outcome)
    first_stream = sid + "-first"
    first_queue = _start_first_worker(worker_env, session, first_stream)
    first_thread, first_errors = _run_first_worker_in_thread(
        worker_env,
        sid,
        first_stream,
    )

    assert boundary.first_entered.wait(timeout=10), "first worker never reached the model boundary"
    assert boundary.first_persisted.wait(timeout=10), "first worker never persisted its answer"

    if outcome in {"stop-with-partial", "stop-without-partial"}:
        assert streaming.cancel_stream(first_stream) is True
    _join_worker(first_thread, first_errors)

    assert len(boundary.runs) >= 1
    assert _history_contents(boundary.runs[0]) == [PRIOR_QUESTION, PRIOR_ANSWER]

    persisted = _read_state_db_contents(worker_env, sid)
    assert CURRENT_QUESTION in persisted
    assert persisted.count(PERSISTED_ANSWER) == 1

    saved = models.Session.load(sid)
    assert saved is not None
    events = _queue_events(first_queue)
    if outcome == "stop-with-partial":
        assert any(
            row.get("_partial") and row.get("content") == STREAMED_PARTIAL
            for row in saved.messages
        )
        assert any(
            str(row.get("content") or "").startswith("**Task cancelled:**")
            for row in saved.messages
        )
        assert any(kind == "cancel" for kind, _payload in events)
    elif outcome == "stop-without-partial":
        assert not any(
            row.get("_partial") and row.get("content") == STREAMED_PARTIAL
            for row in saved.messages
        )
        assert any(
            str(row.get("content") or "").startswith("**Task cancelled:**")
            for row in saved.messages
        )
        assert any(kind == "cancel" for kind, _payload in events)
    elif outcome in {"error-with-partial", "error-without-partial"}:
        if outcome == "error-with-partial":
            assert any(
                row.get("_partial") and row.get("content") == STREAMED_PARTIAL
                for row in saved.messages
            )
        else:
            assert not any(
                row.get("_partial") and row.get("content") == STREAMED_PARTIAL
                for row in saved.messages
            )
        assert any(
            row.get("_error") and WORKER_EXCEPTION in str(row.get("content") or "")
            for row in saved.messages
        )
        assert any(kind == "apperror" for kind, _payload in events)
    else:
        assert any(kind == "done" for kind, _payload in events)

    if outcome == "genuine-refresh":
        stale_prefix = [
            {"role": "user", "content": PRIOR_QUESTION, "timestamp": 1.0},
            {"role": "assistant", "content": PRIOR_ANSWER, "timestamp": 2.0},
        ]
        saved.messages = copy.deepcopy(stale_prefix)
        saved.context_messages = copy.deepcopy(stale_prefix)
        saved.save(touch_updated_at=False)
        models.SESSIONS[sid] = saved
        session = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
        assert _history_contents(session.messages) == [
            PRIOR_QUESTION,
            PRIOR_ANSWER,
            CURRENT_QUESTION,
            PERSISTED_ANSWER,
        ]
    else:
        session = models.get_session(sid)
        assert session is not None
        models.SESSIONS[sid] = session

    second_stream = sid + "-second"
    worker_env.clock.now = 20.0
    second_queue = queue.Queue()
    config.STREAMS[second_stream] = second_queue
    routes._prepare_chat_start_session_for_stream(
        session,
        msg=NEXT_QUESTION,
        attachments=[],
        workspace=str(worker_env.tmp_path),
        model="test-model",
        model_provider=None,
        stream_id=second_stream,
        started_at=20.0,
    )
    streaming._run_agent_streaming(
        sid,
        NEXT_QUESTION,
        "test-model",
        str(worker_env.tmp_path),
        second_stream,
        [],
    )

    assert len(boundary.runs) == 2, "second real worker did not reach the model boundary"
    second_history = _history_contents(boundary.runs[1])
    assert any(CURRENT_QUESTION in str(content) for content in second_history)
    assert second_history.count(PERSISTED_ANSWER) == 1
    if outcome == "genuine-refresh":
        assert second_history == [
            PRIOR_QUESTION,
            PRIOR_ANSWER,
            CURRENT_QUESTION,
            PERSISTED_ANSWER,
        ]
