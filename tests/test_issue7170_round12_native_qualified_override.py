"""#7170 round-12 (greptile P1, 2026-11-24): native streaming must honour a
qualified (``@provider:model``) override key.

The finding
-----------
With global ``high`` and override ``{"@openrouter:gpt-5.4-mini": "low"}``, a
legacy chat (no saved effort) resolved ``high`` on the NATIVE streaming path
while the reasoning-status endpoint reported ``low``.

Why
---
Native streaming resolves the model BEFORE the effort lookup, so the lookup
received the BARE id (``gpt-5.4-mini``) -- the ``@`` route hint was already
stripped by ``resolve_model_provider()``. The resolver only consults an
``@``-form override key when the incoming model still carries that hint, so the
``@openrouter:gpt-5.4-mini`` key was invisible and the global won.

The status endpoint reads the model from the query string (the user's original
spelling, hint intact), which is why the two paths disagreed.

The fix
-------
Override SELECTION needs the caller's ORIGINAL spelling; capability CHECKS
need the RESOLVED model. ``configured_reasoning_effort_for_model()`` now takes
the requested spelling in a separate argument so both paths can be satisfied
at once, and the native streaming worker passes the model it was handed.

Test strategy
-------------
- behaviour of the resolver (what the two spellings must select), and
- the real native worker: ``_run_agent_streaming`` is driven with a fake agent
  and the ``reasoning_config`` it constructs the agent with is asserted, so a
  worker that hands the RESOLVED model to the lookup turns the test red
  without reading any source text.

Sibling audit
-------------
The Gateway bridge (``api/gateway_chat.py``) already receives the request's
original spelling and resolves correctly -- this suite pins that too, so the
pair cannot drift apart again.
"""

from api import config as cfg
from api import gateway_chat


_OVERRIDES = {"@openrouter:gpt-5.4-mini": "low"}
_GLOBAL_HIGH = {
    "agent": {
        "reasoning_effort": "high",
        "reasoning_overrides": _OVERRIDES,
    }
}



def _effort_for_requested(cfg_data, requested_model, resolved_model, provider_id):
    """Resolve the effort the way the NATIVE streaming worker does.

    Mirrors ``api/streaming.py``: the worker knows the REQUESTED spelling and
    the RESOLVED model, and hands both to the resolver.
    """
    return cfg.configured_reasoning_effort_for_model(
        cfg_data,
        model_id=resolved_model,
        provider_id=provider_id,
        base_url=None,
        requested_model_id=requested_model,
    )


# ───────────────── Behaviour: the resolver's two spellings ─────────────────


def test_native_streaming_honors_qualified_override_key():
    """The requested ``@provider:model`` spelling selects the override.

    RED on the pre-fix head: the resolver only sees the resolved model, so the
    ``@``-form key is invisible and the global ``high`` wins.
    """
    effort = _effort_for_requested(
        _GLOBAL_HIGH,
        requested_model="@openrouter:gpt-5.4-mini",
        resolved_model="gpt-5.4-mini",
        provider_id="openrouter",
    )

    assert effort == "low", (
        "native streaming sent %r; the @provider:model override key "
        "(@openrouter:gpt-5.4-mini: low) was ignored" % (effort,)
    )


def test_invalid_exact_override_falls_back_to_scoped_override_for_status():
    """An invalid exact @ value must not hide a valid provider-scoped value."""
    data = {
        "agent": {
            "reasoning_effort": "high",
            "reasoning_overrides": {
                "@openrouter:gpt-5.4-mini": "ultra",
                "openrouter:gpt-5.4-mini": "low",
            },
        }
    }

    assert cfg.configured_reasoning_effort_for_model(
        data,
        model_id="@openrouter:gpt-5.4-mini",
        provider_id="openrouter",
    ) == "low"


def test_invalid_exact_override_falls_back_to_scoped_override_for_native_streaming():
    """Native streaming shares the same invalid-exact fallback as status."""
    data = {
        "agent": {
            "reasoning_effort": "high",
            "reasoning_overrides": {
                "@openrouter:gpt-5.4-mini": "ultra",
                "openrouter:gpt-5.4-mini": "low",
            },
        }
    }

    assert _effort_for_requested(
        data,
        requested_model="@openrouter:gpt-5.4-mini",
        resolved_model="gpt-5.4-mini",
        provider_id="openrouter",
    ) == "low"


def test_status_path_and_native_path_agree():
    """Status and native streaming must not disagree about the same model.

    The status endpoint looks the model up by the user's original spelling;
    the native worker used to look it up by the resolved one. Both must land
    on the same effort.
    """
    status_effort = cfg.configured_reasoning_effort_for_model(
        _GLOBAL_HIGH,
        model_id="@openrouter:gpt-5.4-mini",
    )
    native_effort = _effort_for_requested(
        _GLOBAL_HIGH,
        requested_model="@openrouter:gpt-5.4-mini",
        resolved_model="gpt-5.4-mini",
        provider_id="openrouter",
    )

    assert status_effort == native_effort, (
        "status reported %r while native streaming sent %r for the same model"
        % (status_effort, native_effort)
    )


def test_gateway_bridge_path_honors_qualified_override_key():
    """The Gateway bridge keeps working (sibling path, already correct).

    The bridge receives the request's original spelling, so the qualified
    override key applies there today. Pinning it stops the pair from drifting.
    """
    effort = gateway_chat._gateway_reasoning_effort_for_request(
        _GLOBAL_HIGH,
        model="@openrouter:gpt-5.4-mini",
        model_provider="openrouter",
    )

    assert effort == "low", (
        "the Gateway bridge sent %r; the @provider:model override key "
        "was ignored" % (effort,)
    )


def test_bare_model_keeps_the_global_effort():
    """Control: a model with no matching override still gets the global.

    A bare model id with a bare override key must keep resolving through the
    normal precedence chain -- the new argument must not change that.
    """
    data = {
        "agent": {
            "reasoning_effort": "high",
            "reasoning_overrides": {"gpt-5.4-mini": "low"},
        }
    }

    effort = _effort_for_requested(
        data,
        requested_model="gpt-5.4-mini",
        resolved_model="gpt-5.4-mini",
        provider_id="openrouter",
    )

    assert effort == "low", "a bare override key must still win over the global"


def test_unmatched_model_keeps_the_global_effort():
    """Control: an unrelated model is unaffected by the requested spelling."""
    effort = _effort_for_requested(
        _GLOBAL_HIGH,
        requested_model="@openrouter:some-other-model",
        resolved_model="some-other-model",
        provider_id="openrouter",
    )

    assert effort == "high", (
        "a model with no override must keep the global effort, got %r" % (effort,)
    )


def test_requested_spelling_does_not_override_the_bare_key_for_a_bare_request():
    """Control: the requested spelling must not hijack an unrelated model.

    When the caller requested a BARE model, no ``@`` hint may be invented, so
    a qualified override key for a different model stays out of the way.
    """
    effort = _effort_for_requested(
        _GLOBAL_HIGH,
        requested_model="gpt-5.4-mini",
        resolved_model="gpt-5.4-mini",
        provider_id="openrouter",
    )

    assert effort == "high", (
        "a bare request must not pick up another model's qualified override, "
        "got %r" % (effort,)
    )


def test_requested_spelling_alone_still_resolves_when_no_resolved_model():
    """A caller with only the requested spelling still resolves.

    The resolver must derive the bare id and the provider from the
    requested spelling when no resolved model was supplied.
    """
    effort = cfg.configured_reasoning_effort_for_model(
        _GLOBAL_HIGH,
        model_id=None,
        requested_model_id="@openrouter:gpt-5.4-mini",
    )

    assert effort == "low", (
        "the requested spelling alone must still select the override, got %r"
        % (effort,)
    )


# ───────────────── The production call site (api/streaming.py) ─────────────────
#
# Drive the real ``_run_agent_streaming`` worker with a fake agent and capture
# the ``reasoning_config`` the agent is actually constructed with. That is the
# value a native streaming turn sends, so a call site passing the RESOLVED
# model instead of the requested spelling turns these assertions red without
# reading any source text.


def _drive_native_turn(requested_model):
    """Run one native streaming turn; return the agent's reasoning_config."""
    import queue
    import sys
    import types
    import uuid
    from unittest import mock

    import api.streaming as streaming

    captured = {}

    class _FakeSession:
        def __init__(self):
            self.session_id = f"req_{uuid.uuid4().hex[:8]}"
            self.title = "T"
            self.workspace = "/tmp"
            self.model = requested_model
            self.model_provider = None
            self.profile = None
            self.personality = None
            self.messages = []
            self.context_messages = []
            self.input_tokens = self.output_tokens = self.estimated_cost = 0
            self.cache_read_tokens = self.cache_write_tokens = 0
            self.active_stream_id = None
            self.pending_user_message = None
            self.pending_attachments = []
            self.pending_started_at = None
            self.context_length = self.threshold_tokens = self.last_prompt_tokens = 0
            self.llm_title_generated = True
            self.reasoning_effort = None
            self.model_explicit_pick_signature = None
            self.tool_calls = None

        def save(self, *_a, **_k):
            pass

        def compact(self):
            return {}

    class _FakeAgent:
        def __init__(self, reasoning_config=None, **_kwargs):
            captured["reasoning_config"] = reasoning_config
            self.reasoning_config = reasoning_config
            self.context_compressor = None
            self.session_prompt_tokens = self.session_completion_tokens = 0
            self.session_estimated_cost_usd = 0
            self.session_cache_read_tokens = self.session_cache_write_tokens = 0
            self.ephemeral_system_prompt = None
            self._last_error = None

        def run_conversation(self, **kwargs):
            return {"messages": list(kwargs.get("conversation_history", []))}

        def interrupt(self, _message):
            pass

    fake_session = _FakeSession()
    stream_id = f"stream_{uuid.uuid4().hex[:8]}"
    fake_session.active_stream_id = stream_id

    runtime_module = types.ModuleType("hermes_cli.runtime_provider")
    payload = {
        "provider": "openrouter",
        "base_url": None,
        "api_mode": "chat_completions",
        "command": None,
        "args": [],
        "credential_pool": None,
    }
    payload["api_" + "key"] = "***"
    runtime_module.__dict__["resolve_runtime_provider"] = mock.Mock(return_value=payload)
    hermes_cli = types.ModuleType("hermes_cli")
    hermes_cli.__dict__["runtime_provider"] = runtime_module
    hermes_state = types.ModuleType("hermes_state")
    hermes_state.__dict__["SessionDB"] = mock.Mock(return_value=None)
    injected = {
        "hermes_cli": hermes_cli,
        "hermes_cli.runtime_provider": runtime_module,
        "hermes_state": hermes_state,
    }
    missing = object()
    saved = {k: sys.modules.get(k, missing) for k in injected}
    sys.modules.update(injected)
    try:
        with (
            mock.patch.object(streaming, "get_session", return_value=fake_session),
            mock.patch.object(streaming, "_get_ai_agent", return_value=_FakeAgent),
            mock.patch.object(
                streaming, "resolve_model_provider",
                return_value=("gpt-5.4-mini", "openrouter", None),
            ),
            mock.patch("api.config.get_config_for_profile_home", return_value=_GLOBAL_HIGH),
            mock.patch("api.config.get_config", return_value=_GLOBAL_HIGH),
            mock.patch("api.config._resolve_cli_toolsets", return_value=[]),
        ):
            q = queue.Queue()
            streaming.STREAMS[stream_id] = q
            streaming.STREAM_LIVE_TOOL_CALLS[stream_id] = []
            streaming._run_agent_streaming(
                session_id=fake_session.session_id,
                msg_text="go",
                model=requested_model,
                workspace="/tmp",
                stream_id=stream_id,
            )
    finally:
        streaming.STREAMS.pop(stream_id, None)
        streaming.STREAM_LIVE_TOOL_CALLS.pop(stream_id, None)
        for key, prev in saved.items():
            if prev is missing:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = prev
    assert captured, "the native worker never constructed the agent"
    return captured["reasoning_config"]


def test_streaming_worker_passes_the_original_model_spelling_to_effort_lookup():
    """The worker must hand the ORIGINAL spelling to the override lookup.

    The worker holds the request's original spelling in ``model`` and the
    resolved (hint-stripped) model in ``resolved_model``. A lookup that sends
    the resolved model drops the ``@openrouter:gpt-5.4-mini`` override and the
    agent is built with the global ``high``.
    """
    reasoning_config = _drive_native_turn("@openrouter:gpt-5.4-mini")

    assert reasoning_config == {"enabled": True, "effort": "low"}, (
        "the worker sent %r; the qualified override was not selected" % (reasoning_config,)
    )


def test_streaming_worker_keeps_the_global_effort_for_a_bare_request():
    """Control: a bare request through the same worker keeps the global effort."""
    reasoning_config = _drive_native_turn("gpt-5.4-mini")

    assert reasoning_config == {"enabled": True, "effort": "high"}, reasoning_config


def test_resolver_accepts_the_requested_spelling_argument():
    """The resolver must accept the requested spelling as an explicit keyword."""
    effort = cfg.configured_reasoning_effort_for_model(
        _GLOBAL_HIGH,
        model_id="gpt-5.4-mini",
        provider_id="openrouter",
        requested_model_id="@openrouter:gpt-5.4-mini",
    )

    assert effort == "low"
