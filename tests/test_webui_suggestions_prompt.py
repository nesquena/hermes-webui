"""Regression: the inline-suggestions paragraph rides the ephemeral prompt.

The suggestion buttons only work when the model is asked for the ``suggestions``
block. That paragraph is WebUI-only and never persisted to history, so
``_webui_ephemeral_system_prompt()`` — the builder the streaming/in-process
turn uses — must carry it by default and drop it when
``HERMES_WEBUI_SUGGESTIONS`` opts the feature out process-wide.

The last test drives the production worker, ``_run_agent_streaming``, with a
stand-in agent and reads what it actually hands the agent: the paragraph must
sit on the agent's ephemeral slot while the persisted history system message
(``system_message``, the text saved as msg[0]) stays free of it.
"""

from __future__ import annotations

import queue
import sys
import types
from unittest import mock

from api.streaming import (
    _WEBUI_PROGRESS_PROMPT,
    _WEBUI_SUGGESTIONS_PROMPT,
    _webui_ephemeral_system_prompt,
)


def test_suggestions_prompt_is_in_the_streaming_prompt_by_default(monkeypatch):
    monkeypatch.delenv("HERMES_WEBUI_SUGGESTIONS", raising=False)

    prompt = _webui_ephemeral_system_prompt(None)

    assert _WEBUI_PROGRESS_PROMPT in prompt
    assert _WEBUI_SUGGESTIONS_PROMPT in prompt
    assert "WebUI suggestion buttons" in prompt
    assert "`suggestions`" in prompt


def test_suggestions_prompt_is_omitted_when_opted_out(monkeypatch):
    for value in ("0", "false", "no", "off", "disabled", " FALSE "):
        monkeypatch.setenv("HERMES_WEBUI_SUGGESTIONS", value)

        prompt = _webui_ephemeral_system_prompt(None)

        assert _WEBUI_PROGRESS_PROMPT in prompt
        assert _WEBUI_SUGGESTIONS_PROMPT not in prompt
        assert "WebUI suggestion buttons" not in prompt


def test_suggestions_prompt_stays_for_truthy_values(monkeypatch):
    for value in ("1", "true", "yes", "on"):
        monkeypatch.setenv("HERMES_WEBUI_SUGGESTIONS", value)

        prompt = _webui_ephemeral_system_prompt(None)

        assert _WEBUI_SUGGESTIONS_PROMPT in prompt


def _run_streaming_worker(config, tmp_path, monkeypatch):
    """Drive the production local worker for one turn with a stand-in agent.

    Only the agent and the provider lookup are fakes. Returns what the worker
    actually handed the agent: its ``ephemeral_system_prompt`` (runtime-only)
    and ``run_conversation``'s kwargs (``system_message`` is the text that gets
    persisted as msg[0] in the session history).
    """
    from api import run_journal, streaming
    from api.config import SESSION_AGENT_CACHE

    session_id = "20261231_060000_sugg01"
    SESSION_AGENT_CACHE.clear()
    monkeypatch.setattr(run_journal, "_default_session_dir", lambda: tmp_path)
    stream_id = f"run-{session_id}"
    seen = {}

    class Session:
        title = "Session"
        workspace = "/tmp"
        model = "primary"
        model_provider = "anthropic"
        profile = None
        personality = None
        messages = []
        context_messages = messages
        input_tokens = output_tokens = cache_read_tokens = cache_write_tokens = 0
        estimated_cost = 0.0
        tool_calls = []
        gateway_routing = None
        gateway_routing_history = []
        active_stream_id = stream_id
        pending_user_message = None
        pending_attachments = []
        pending_started_at = None
        context_length = threshold_tokens = last_prompt_tokens = 0
        llm_title_generated = True

        def save(self, *args, **kwargs):
            pass

        def compact(self):
            return {"session_id": self.session_id}

    Session.session_id = session_id

    class Agent:
        def __init__(self, model=None, provider=None, session_id=None,
                     stream_delta_callback=None, reasoning_callback=None,
                     status_callback=None, **kwargs):
            self.model, self.provider, self.session_id = model, provider, session_id
            self.stream_delta_callback = stream_delta_callback
            self._provider_fallback_active = False
            self.context_compressor = None
            self.session_prompt_tokens = self.session_completion_tokens = 0
            self.session_estimated_cost_usd = None
            self.session_cache_read_tokens = self.session_cache_write_tokens = 0
            self.reasoning_config = self.ephemeral_system_prompt = self._last_error = None

        def run_conversation(self, **kwargs):
            seen["ephemeral"] = self.ephemeral_system_prompt
            seen["kwargs"] = kwargs
            self.stream_delta_callback("ready")
            return {"messages": kwargs.get("conversation_history", []) + [
                {"role": "user", "content": kwargs["persist_user_message"]},
                {"role": "assistant", "content": "ready"}]}

        def interrupt(self, message):
            pass

    runtime_module = types.ModuleType("hermes_cli.runtime_provider")
    runtime_module.resolve_runtime_provider = mock.Mock(return_value={
        "provider": "anthropic", "base_url": None, "api_key": "sk-test",
        "api_mode": "chat_completions", "command": None, "args": [],
        "credential_pool": None})
    cli_module = types.ModuleType("hermes_cli")
    cli_module.runtime_provider = runtime_module
    state_module = types.ModuleType("hermes_state")
    state_module.SessionDB = mock.Mock(return_value=None)
    injected = {"hermes_cli": cli_module, "hermes_cli.runtime_provider": runtime_module,
                "hermes_state": state_module}
    sentinel = object()
    saved = {name: sys.modules.get(name, sentinel) for name in injected}
    sys.modules.update(injected)
    try:
        with mock.patch.object(streaming, "get_session", return_value=Session()), \
             mock.patch.object(streaming, "_get_ai_agent", return_value=Agent), \
             mock.patch.object(streaming, "resolve_model_provider",
                               return_value=("primary", "anthropic", None)), \
             mock.patch("api.config.get_config", return_value=config), \
             mock.patch.object(streaming, "get_config", return_value=config), \
             mock.patch("api.config._resolve_cli_toolsets", return_value=[]):
            streaming.STREAMS[stream_id] = queue.Queue()
            streaming._run_agent_streaming(
                session_id, "What is 2+2?", "primary", "/tmp", stream_id
            )
    finally:
        for name, original in saved.items():
            if original is sentinel:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original
        streaming.STREAMS.pop(stream_id, None)
        SESSION_AGENT_CACHE.clear()
    assert seen, "the worker never reached the agent"
    return seen


def test_suggestions_prompt_reaches_the_agent_ephemerally_not_as_history(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HERMES_WEBUI_SUGGESTIONS", raising=False)

    seen = _run_streaming_worker({}, tmp_path, monkeypatch)

    # Observable: the runtime-only slot the agent adds at API-call time carries
    # the suggestions paragraph ...
    assert seen["ephemeral"] and _WEBUI_SUGGESTIONS_PROMPT in seen["ephemeral"]
    # ... while the system message persisted to history (msg[0]) does not.
    persisted = seen["kwargs"].get("system_message") or ""
    assert persisted, "worker handed no system message"
    assert "WebUI suggestion buttons" not in persisted
    assert "`suggestions`" not in persisted


def test_sync_chat_carries_suggestions_prompt_ephemerally(tmp_path, monkeypatch):
    """POST /api/chat (non-streaming fallback) must hand the paragraph too.

    ``_handle_chat_sync`` builds its own persisted system message and never
    calls ``_webui_ephemeral_system_prompt()``, so it sets the agent's
    ephemeral slot explicitly. The persisted ``system_message`` must stay free
    of the block.
    """
    import copy

    import api.config as config
    import api.models as models
    import api.routes as routes

    monkeypatch.delenv("HERMES_WEBUI_SUGGESTIONS", raising=False)
    state_dir = tmp_path / "state"
    session_dir = state_dir / "sessions"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(routes, "get_session", models.get_session)
    monkeypatch.setattr(routes, "title_from", models.title_from)
    monkeypatch.setattr(
        config, "get_config", lambda: {"model": "test-model", "provider": "test-provider"}
    )
    monkeypatch.setattr(
        routes, "get_config", lambda: {"model": "test-model", "provider": "test-provider"}
    )
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda value, **_kw: tmp_path)
    monkeypatch.setattr(routes, "load_settings", lambda: {})
    monkeypatch.setattr(routes, "_resolve_cli_toolsets", lambda: [])

    raw = [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
    ]
    session = models.Session(
        session_id="sync_suggestions_prompt",
        workspace=str(tmp_path),
        messages=list(raw),
        context_messages=list(raw),
        model="test-model",
        model_provider="test-provider",
    )
    session.save(touch_updated_at=False)

    seen = {}

    class FakeAgent:
        ephemeral_system_prompt = None

        def __init__(self, session_id=None, **_kwargs):
            self.session_id = session_id or "sync_suggestions_prompt"

        def run_conversation(self, **kwargs):
            seen["ephemeral"] = self.ephemeral_system_prompt
            seen["system_message"] = kwargs.get("system_message") or ""
            return {
                "messages": [copy.deepcopy(m) for m in raw]
                + [
                    {"role": "user", "content": kwargs.get("persist_user_message") or "next"},
                    {"role": "assistant", "content": "ok"},
                ]
            }

    monkeypatch.setitem(sys.modules, "run_agent", types.SimpleNamespace(AIAgent=FakeAgent))

    class _Handler:
        status = None
        headers = {}
        body = bytearray()

        def __init__(self):
            self.wfile = self

        def send_response(self, status):
            self.status = status

        def send_header(self, name, value):
            self.headers[name] = value

        def end_headers(self):
            pass

        def write(self, data):
            self.body.extend(data)

    handler = _Handler()
    routes._handle_chat_sync(
        handler,
        {
            "session_id": session.session_id,
            "message": "follow-up",
            "workspace": str(tmp_path),
        },
    )
    assert handler.status == 200, (handler.status, bytes(handler.body))
    assert seen["ephemeral"], "sync route handed the agent no ephemeral prompt"
    assert _WEBUI_SUGGESTIONS_PROMPT in seen["ephemeral"]
    assert "WebUI suggestion buttons" in seen["ephemeral"]
    persisted = seen["system_message"]
    assert persisted, "sync route handed no system message"
    assert "WebUI suggestion buttons" not in persisted
    assert "`suggestions`" not in persisted
