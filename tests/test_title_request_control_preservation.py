"""The auxiliary title request keeps the reasoning controls master sends.

Title generation asks the Agent for reasoning off (``reasoning: {"enabled":
False}``) and, on MiniMax, for ``reasoning_split``. The installed Agent's
provider profile turns the first into each route's own wire control, so it must
survive whichever spelling of a provider ID the profile configures, custom and
local endpoints included. Only the strict routes (OpenAI, Azure, OpenRouter
Anthropic) omit it.

Both classes go through the production title entrypoint. The first captures
``call_llm()`` and runs without an Agent too; the second runs the installed
Agent unpatched, with only the SDK's terminal create call answered locally.
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from api import streaming

LOCAL = 'http://127.0.0.1:1234/v1'
OLLAMA = 'http://127.0.0.1:11434/v1'
REASONING_OFF = {'enabled': False}
REASONING_FIELDS = ('reasoning', 'reasoning_effort', 'think', 'thinking', 'enable_thinking')


@pytest.fixture
def captured_call_llm(monkeypatch):
    """Capture call_llm() kwargs, with or without an installed Agent."""
    try:
        auxiliary_client = importlib.import_module('agent.auxiliary_client')
    except Exception:
        agent_module = sys.modules.get('agent')
        if agent_module is None:
            agent_module = importlib.util.module_from_spec(
                importlib.util.spec_from_loader('agent', loader=None, is_package=True)
            )
            monkeypatch.setitem(sys.modules, 'agent', agent_module)
        auxiliary_client = importlib.util.module_from_spec(
            importlib.util.spec_from_loader('agent.auxiliary_client', loader=None)
        )
        monkeypatch.setitem(sys.modules, 'agent.auxiliary_client', auxiliary_client)
        monkeypatch.setattr(agent_module, 'auxiliary_client', auxiliary_client, raising=False)
    calls = []

    def call_llm(**kwargs):
        calls.append(kwargs)
        return {'choices': [{'message': {'content': 'Sourdough Baking Basics'}, 'finish_reason': 'stop'}]}

    monkeypatch.setattr(auxiliary_client, 'call_llm', call_llm, raising=False)
    return calls


def _title_request(calls, title_config):
    with patch('api.streaming._get_aux_title_config', return_value=title_config):
        raw, status = streaming.generate_title_raw_via_aux(
            'How do I bake sourdough bread at home?',
            'Mix flour, water and starter, then proof it.',
        )
    assert (raw, status) == ('Sourdough Baking Basics', 'llm_aux')
    return calls[0]


class TestTitleRequestKeepsReasoningControls:
    @pytest.mark.parametrize(('provider', 'model', 'base_url'), (
        # One provider, four spellings: each is the Agent's xai route.
        ('xai', 'grok-4-fast', ''),
        ('grok', 'grok-4-fast', ''),
        ('x.ai', 'grok-4-fast', ''),
        ('x-ai', 'grok-4-fast', ''),
        # Custom and local endpoints, named custom providers, and providers
        # outside WebUI's picker catalog are routes the Agent knows how to
        # send reasoning-off to.
        ('custom', 'qwen3-8b', LOCAL),
        ('local', 'qwen3-8b', LOCAL),
        ('custom:box', 'qwen3-8b', ''),
        ('fireworks', 'accounts/fireworks/models/qwen3-235b', ''),
        ('lmstudio', 'qwen3-8b', LOCAL),
    ))
    def test_reasoning_off_reaches_the_request(self, captured_call_llm, provider, model, base_url):
        request = _title_request(captured_call_llm, {
            'provider': provider, 'model': model, 'base_url': base_url,
        })
        assert (request['extra_body'] or {}).get('reasoning') == REASONING_OFF

    @pytest.mark.parametrize('provider', ('minimax', 'minimax-cn', 'minimax-china'))
    def test_minimax_providers_keep_reasoning_split(self, captured_call_llm, provider):
        request = _title_request(captured_call_llm, {'provider': provider, 'model': 'MiniMax-M2'})
        body = request['extra_body'] or {}
        assert body.get('reasoning_split') is True
        assert body.get('reasoning') == REASONING_OFF

    @pytest.mark.parametrize(('provider', 'base_url'), (
        # A final dot names the same MiniMax host, as in the Agent's _hostname_of().
        ('minimax', 'https://api.minimax.io./v1'),
        ('custom', 'https://api.minimaxi.com./v1'),
    ))
    def test_minimax_host_with_a_final_dot_keeps_reasoning_split(self, captured_call_llm, provider, base_url):
        request = _title_request(captured_call_llm, {
            'provider': provider, 'model': 'MiniMax-M2', 'base_url': base_url,
        })
        body = request['extra_body'] or {}
        assert body.get('reasoning_split') is True
        assert body.get('reasoning') == REASONING_OFF

    @pytest.mark.parametrize(('provider', 'model', 'base_url'), (
        ('openai', 'gpt-5-mini', ''),
        ('custom', 'gpt-5-mini', 'https://api.openai.com/v1'),
        ('openrouter', 'anthropic/claude-sonnet-4.6', 'https://openrouter.ai/api/v1'),
    ))
    def test_strict_routes_still_omit_reasoning_off(self, captured_call_llm, provider, model, base_url):
        request = _title_request(captured_call_llm, {
            'provider': provider, 'model': model, 'base_url': base_url,
        })
        assert 'reasoning' not in (request['extra_body'] or {})


@pytest.fixture
def agent_wire(monkeypatch, tmp_path):
    """The installed Agent with an isolated Hermes home and a local terminal.

    Nothing in the Agent's resolver, provider profiles or call_llm() is
    patched. Only the SDK call that would leave the process is answered here,
    and any other request meets a closed loopback port, so nothing reaches a
    public host. CI installs no Agent, so these tests skip there.
    """
    try:
        aux = importlib.import_module('agent.auxiliary_client')
        adapter = importlib.import_module('agent.anthropic_adapter')
        chat_completions = importlib.import_module('openai.resources.chat.completions')
        from anthropic.types import Message
        from openai.types.chat import ChatCompletion
    except Exception as exc:
        pytest.skip(f'Hermes Agent runtime is unavailable: {exc}')
    for name in ('_reset_aux_unhealthy_cache', 'shutdown_cached_clients', 'call_llm'):
        if not hasattr(aux, name):
            pytest.skip('The installed Agent has no auxiliary client to test')

    for name in list(os.environ):
        if name.endswith(('_API_KEY', '_BASE_URL')):
            monkeypatch.delenv(name, raising=False)
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
        monkeypatch.setenv(name, 'http://127.0.0.1:9')
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    monkeypatch.setenv('no_proxy', '127.0.0.1,localhost')
    home = tmp_path / 'hermes'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_BASE_HOME', str(home))
    monkeypatch.setenv('HERMES_CONFIG_PATH', str(home / 'config.yaml'))
    import api.profiles as profiles_api
    monkeypatch.setattr(profiles_api, '_DEFAULT_HERMES_HOME', home)

    requests = []
    answer = '{"title": "Sourdough Baking Basics"}'

    def chat_create(self, *args, **kwargs):
        requests.append(kwargs)
        return ChatCompletion.model_validate({
            'id': 'title', 'object': 'chat.completion', 'created': 0,
            'model': kwargs.get('model') or 'model',
            'choices': [{'index': 0, 'finish_reason': 'stop',
                         'message': {'role': 'assistant', 'content': answer}}],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2},
        })

    def anthropic_create(client, api_kwargs, **kwargs):
        requests.append(dict(api_kwargs))
        return Message.model_validate({
            'id': 'title', 'type': 'message', 'role': 'assistant',
            'model': api_kwargs.get('model') or 'model',
            'content': [{'type': 'text', 'text': answer}],
            'stop_reason': 'end_turn', 'stop_sequence': None,
            'usage': {'input_tokens': 1, 'output_tokens': 1},
        })

    monkeypatch.setattr(chat_completions.Completions, 'create', chat_create)
    monkeypatch.setattr(adapter, 'create_anthropic_message', anthropic_create)

    def title(config):
        import yaml

        (home / 'config.yaml').write_text(yaml.safe_dump(config), encoding='utf-8')
        result = streaming._generate_llm_session_title_via_aux(
            'How do I bake sourdough bread at home?',
            'Mix flour, water and starter, then proof it.',
        )
        assert result[:2] == ('Sourdough Baking Basics', 'llm_aux')
        assert len(requests) == 1
        return requests[0]

    aux._reset_aux_unhealthy_cache()
    aux.shutdown_cached_clients()
    try:
        yield SimpleNamespace(title=title)
    finally:
        aux._reset_aux_unhealthy_cache()
        aux.shutdown_cached_clients()


def _explicit(provider, model, base_url=''):
    return {'auxiliary': {'title_generation': {
        'provider': provider, 'model': model, 'base_url': base_url, 'api_key': 'title-key',
    }}}


def _reasoning_fields(request):
    fields = {key: request[key] for key in REASONING_FIELDS if key in request}
    body = request.get('extra_body') or {}
    fields.update({f'extra_body.{key}': body[key] for key in REASONING_FIELDS if key in body})
    return fields


class TestTitleWireKeepsReasoningControls:
    """What the installed Agent puts on the wire for the title request."""

    @pytest.mark.parametrize('provider', ('xai', 'grok', 'x.ai', 'x-ai'))
    def test_every_xai_spelling_sends_reasoning_off(self, agent_wire, provider):
        request = agent_wire.title(_explicit(provider, 'grok-4-fast'))
        assert _reasoning_fields(request) == {'extra_body.reasoning': REASONING_OFF}

    @pytest.mark.parametrize(('config', 'expected'), (
        (_explicit('custom', 'qwen3-8b', LOCAL), {'reasoning_effort': 'none'}),
        (_explicit('local', 'qwen3-8b', LOCAL), {'reasoning_effort': 'none'}),
        (
            _explicit('custom', 'qwen3:8b', OLLAMA),
            {'reasoning_effort': 'none', 'extra_body.think': False},
        ),
        (
            {
                'model': {'provider': 'custom', 'default': 'qwen3-8b', 'base_url': LOCAL, 'api_key': 'main-key'},
                'auxiliary': {'title_generation': {'provider': 'auto'}},
            },
            {'reasoning_effort': 'none'},
        ),
        (_explicit('lmstudio', 'qwen3-8b', LOCAL), {'extra_body.reasoning': REASONING_OFF}),
    ), ids=('custom', 'local', 'custom-ollama', 'auto-custom-main', 'lmstudio'))
    def test_custom_and_local_endpoints_get_their_reasoning_off_control(self, agent_wire, config, expected):
        assert _reasoning_fields(agent_wire.title(config)) == expected

    @pytest.mark.parametrize('provider', ('minimax', 'minimax-cn', 'minimax-china'))
    def test_minimax_providers_send_reasoning_split(self, agent_wire, provider):
        request = agent_wire.title(_explicit(provider, 'MiniMax-M2'))
        assert (request.get('extra_body') or {}).get('reasoning_split') is True

    @pytest.mark.parametrize(('provider', 'base_url'), (
        ('minimax', 'https://api.minimax.io./v1'),
        ('custom', 'https://api.minimaxi.com./v1'),
    ))
    def test_minimax_host_with_a_final_dot_sends_reasoning_split(self, agent_wire, provider, base_url):
        request = agent_wire.title(_explicit(provider, 'MiniMax-M2', base_url))
        assert (request.get('extra_body') or {}).get('reasoning_split') is True

    @pytest.mark.parametrize(('provider', 'model', 'base_url'), (
        ('openai', 'gpt-5-mini', ''),
        ('openrouter', 'anthropic/claude-sonnet-4.6', 'https://openrouter.ai/api/v1'),
    ))
    def test_strict_routes_send_no_reasoning_control(self, agent_wire, provider, model, base_url):
        assert _reasoning_fields(agent_wire.title(_explicit(provider, model, base_url))) == {}
