"""Regression coverage for auxiliary title reasoning-suppression routing."""
from __future__ import annotations

import importlib
import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

_MISSING = object()
_AGENT_BEFORE_COLLECTION = sys.modules.get("agent", _MISSING)
_AGENT_SPEC_BEFORE_COLLECTION = getattr(_AGENT_BEFORE_COLLECTION, "__spec__", _MISSING)
_AGENT_PATH_BEFORE_COLLECTION = getattr(_AGENT_BEFORE_COLLECTION, "__path__", _MISSING)
try:
    _AGENT_IMPORT_SPEC_BEFORE_COLLECTION = importlib.util.find_spec("agent")
except (ImportError, ValueError):
    _AGENT_IMPORT_SPEC_BEFORE_COLLECTION = None

from api.streaming import (
    _TITLE_RESPONSE_FORMAT,
    _route_rejects_reasoning_extra,
    generate_title_raw_via_aux,
)

_AGENT_AFTER_COLLECTION = sys.modules.get("agent", _MISSING)


def _title_extra_body(controls=None):
    """An auxiliary title request's extra_body: the route's controls plus the title schema."""
    return {**(controls or {}), 'response_format': _TITLE_RESPONSE_FORMAT}


def test_collection_preserves_the_real_agent_package():
    """Importing this regression module must not poison later Agent imports."""
    if _AGENT_BEFORE_COLLECTION is _MISSING:
        agent_module = _AGENT_AFTER_COLLECTION
        if agent_module is _MISSING:
            if _AGENT_IMPORT_SPEC_BEFORE_COLLECTION is None:
                pytest.skip("Hermes Agent is not installed in this WebUI-only environment")
            agent_module = importlib.import_module("agent")

        agent_spec = getattr(agent_module, "__spec__", None)
        agent_path = getattr(agent_module, "__path__", _MISSING)
        assert agent_spec is not None
        assert agent_path is not _MISSING
        if _AGENT_IMPORT_SPEC_BEFORE_COLLECTION is not None:
            assert agent_spec.origin == _AGENT_IMPORT_SPEC_BEFORE_COLLECTION.origin
            assert tuple(agent_path) == tuple(
                _AGENT_IMPORT_SPEC_BEFORE_COLLECTION.submodule_search_locations or ()
            )
        try:
            assert importlib.import_module("agent.model_metadata") is not None
        except ImportError as exc:
            pytest.skip(f"Installed Agent dependencies unavailable: {exc}")
        return

    assert _AGENT_AFTER_COLLECTION is _AGENT_BEFORE_COLLECTION
    assert getattr(_AGENT_AFTER_COLLECTION, "__spec__", _MISSING) is _AGENT_SPEC_BEFORE_COLLECTION
    assert getattr(_AGENT_AFTER_COLLECTION, "__path__", _MISSING) is _AGENT_PATH_BEFORE_COLLECTION
    # Earlier tests can insert a spec-less synthetic agent module. This
    # module must preserve it, not claim that the pre-existing stub was real.
    if _AGENT_SPEC_BEFORE_COLLECTION is not None and _AGENT_PATH_BEFORE_COLLECTION is not _MISSING:
        try:
            assert importlib.import_module("agent.model_metadata") is not None
        except ImportError as exc:
            pytest.skip(f"Installed Agent dependencies unavailable: {exc}")


@pytest.fixture
def _scoped_auxiliary_client_module(monkeypatch):
    """Provide a call boundary per test without mutating collection state."""
    try:
        auxiliary_client = importlib.import_module("agent.auxiliary_client")
    except Exception:
        agent_module = sys.modules.get("agent")
        if agent_module is None:
            agent_spec = importlib.util.spec_from_loader(
                "agent", loader=None, is_package=True
            )
            agent_module = importlib.util.module_from_spec(agent_spec)
            monkeypatch.setitem(sys.modules, "agent", agent_module)

        auxiliary_spec = importlib.util.spec_from_loader(
            "agent.auxiliary_client", loader=None
        )
        auxiliary_client = importlib.util.module_from_spec(auxiliary_spec)
        monkeypatch.setitem(
            sys.modules, "agent.auxiliary_client", auxiliary_client
        )
        monkeypatch.setattr(
            agent_module, "auxiliary_client", auxiliary_client, raising=False
        )

    yield auxiliary_client


@pytest.mark.usefixtures("_scoped_auxiliary_client_module")
class TestAuxReasoningExtraRouteContract:
    def test_known_reasoning_routes_keep_suppression(self):
        assert _route_rejects_reasoning_extra(
            'openrouter', 'deepseek/deepseek-r1', 'https://openrouter.ai/api/v1'
        ) is False
        assert _route_rejects_reasoning_extra('lmstudio', 'qwen3-8b', 'http://localhost:1234/v1') is False
        assert _route_rejects_reasoning_extra('', 'minimax-m2', 'https://api.minimaxi.com/v1') is False
        assert _route_rejects_reasoning_extra('', 'MiniMax-M3', 'https://api.minimax.io/v1') is False
        assert _route_rejects_reasoning_extra('', 'MiniMax-M3', 'https://edge.api.minimax.io/v1') is False

    def test_builtin_routes_are_resolved_when_url_is_implicit(self):
        assert _route_rejects_reasoning_extra('deepseek', 'deepseek-reasoner', '') is False
        assert _route_rejects_reasoning_extra('anthropic', 'claude-sonnet-4-6', '') is False
        assert _route_rejects_reasoning_extra('lmstudio', 'qwen3-8b', '') is False
        assert _route_rejects_reasoning_extra('google-gemini', 'gemini-2.5-pro', '') is False
        assert _route_rejects_reasoning_extra('x-ai', 'grok-4', '') is False
        assert _route_rejects_reasoning_extra('ollama', 'qwen3', '') is False

    @pytest.mark.parametrize('provider', (
        'ai-gateway',
        'vercel',
        'vercel-ai-gateway',
        'ai_gateway',
        'aigateway',
    ))
    def test_ai_gateway_request_keeps_reasoning_suppression(self, provider):
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': provider,
            'model': 'google/gemini-3-flash',
            'base_url': '',
        }), patch('agent.auxiliary_client.call_llm', side_effect=call_llm, create=True):
            generate_title_raw_via_aux('question', 'answer')

        request = captured[-1]
        assert (request['provider'], request['model'], request['base_url']) == (
            provider,
            'google/gemini-3-flash',
            None,
        )
        assert request['extra_body'] == _title_extra_body({'reasoning': {'enabled': False}})

    @pytest.mark.parametrize(
        ("provider", "model", "base_url"),
        (
            ("openai", "gpt-5", "https://api.openai.com/v1"),
            ("openai-codex", "gpt-5", ""),
            ("azure", "gpt-4", ""),
            ("azure-foundry", "gpt-4", ""),
            ("azure-ai-foundry", "gpt-4", ""),
            ("azure-ai", "gpt-4", ""),
            ("azure/deployment", "gpt-4", ""),
            ("azure-deployment", "gpt-4", ""),
            ("custom", "gpt-5", "https://x.openai.azure.com/v1"),
            ("custom", "gpt-5", "https://x.services.ai.azure.com/v1"),
            ("custom", "gpt-5", "https://x.cognitiveservices.azure.com/v1"),
            # A final dot names the same host, as in the Agent's _hostname_of().
            ("custom", "gpt-5", "https://api.openai.com./v1"),
            ("custom", "gpt-5", "https://x.openai.azure.com./v1"),
            ("custom", "gpt-5", "https://x.services.ai.azure.com./v1"),
            ("custom", "gpt-5", "https://x.cognitiveservices.azure.com./v1"),
            ("custom", "anthropic/claude-sonnet-4.6", "https://openrouter.ai./api/v1"),
            (
                "openrouter",
                "anthropic/claude-sonnet-4.6",
                "https://openrouter.ai/api/v1",
            ),
            (
                "openrouter",
                "anthropic/claude-opus-4.8",
                "https://openrouter.ai/api/v1",
            ),
        ),
    )
    def test_known_reject_routes_omit_suppression(
        self, provider, model, base_url
    ):
        assert _route_rejects_reasoning_extra(provider, model, base_url) is True

    def test_custom_and_unlisted_routes_keep_suppression(self):
        # The Agent's provider profile owns the wire form of reasoning-off on
        # these routes (top-level reasoning_effort on custom endpoints), as on
        # master; WebUI's picker catalog does not decide it.
        assert _route_rejects_reasoning_extra('custom:relay', 'reasoning-model', 'https://relay.example.test/v1') is False
        assert _route_rejects_reasoning_extra('custom', 'qwen3-8b', 'http://localhost:1234/v1') is False
        assert _route_rejects_reasoning_extra('', 'reasoning-model', '') is False
        assert _route_rejects_reasoning_extra('xai', 'grok-4', '') is False
        assert _route_rejects_reasoning_extra('fireworks', 'accounts/fireworks/models/qwen3', '') is False

    def test_hostname_matching_does_not_use_path_substrings(self):
        assert _route_rejects_reasoning_extra(
            'deepseek', 'deepseek-r1', 'https://proxy.example.test/api.openai.com/v1'
        ) is False

    @pytest.mark.parametrize(('model', 'base_url'), (
        ('gpt-5', 'https://api.openai.com.example/v1'),
        ('gpt-5', 'https://x.openai.azure.com.example/v1'),
        ('anthropic/claude-sonnet-4.6', 'https://openrouter.ai.example/api/v1'),
    ))
    def test_lookalike_hosts_are_not_strict_routes(self, model, base_url):
        assert _route_rejects_reasoning_extra('custom', model, base_url) is False

    @pytest.mark.parametrize(('model', 'base_url'), (
        ('gpt-5-mini', 'https://api.openai.com./v1'),
        ('anthropic/claude-sonnet-4.6', 'https://openrouter.ai./api/v1'),
    ))
    def test_strict_host_with_a_final_dot_omits_suppression_on_the_request(self, model, base_url):
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': 'custom', 'model': model, 'base_url': base_url,
        }), patch('agent.auxiliary_client.call_llm', side_effect=call_llm, create=True):
            generate_title_raw_via_aux('question', 'answer')

        request = captured[-1]
        assert (request['provider'], request['model'], request['base_url']) == (
            'custom', model, base_url,
        )
        assert request['extra_body'] == _title_extra_body()

    def test_missing_route_fields_are_not_treated_as_resolved(self):
        assert _route_rejects_reasoning_extra('', '', '') is True
        assert _route_rejects_reasoning_extra('custom:relay', '', 'https://relay.example.test/v1') is True
        assert _route_rejects_reasoning_extra('openrouter', '', '') is True

    def test_aux_route_matrix_uses_one_resolved_route_for_request_and_gate(self):
        cases = (
            # auxiliary_provider, auxiliary_model, auxiliary_url,
            # default_provider, default_model, default_url, request route, extra_body
            ('auto', '', '', 'qwen', 'qwen3-title', '',
             ('qwen', 'qwen3-title', None), {'reasoning': {'enabled': False}}),
            ('local', '', '', 'deepseek', 'deepseek-reasoner', '',
             ('deepseek', 'deepseek-reasoner', None), {'reasoning': {'enabled': False}}),
            ('deepseek', '', '', 'deepseek', 'deepseek-reasoner', '',
             ('deepseek', 'deepseek-v4-flash', None), {'reasoning': {'enabled': False}}),
            ('auto', '', '', 'openai', 'gpt-5', '',
             ('openai', 'gpt-5', None), None),
            ('local', '', '', 'custom', 'title-model', 'https://relay.example/v1',
             ('custom', 'title-model', 'https://relay.example/v1'), {'reasoning': {'enabled': False}}),
            ('auto', '@openrouter:deepseek/deepseek-r1:free', '', 'openai', 'gpt-5', '',
             ('openrouter', 'deepseek/deepseek-r1:free', None), {'reasoning': {'enabled': False}}),
            ('auto', '@custom:relay:vendor/model:thinking', 'https://relay.example/v1', 'openai', 'gpt-5', '',
             ('custom:relay', 'vendor/model:thinking', 'https://relay.example/v1'), {'reasoning': {'enabled': False}}),
            # A concrete provider keeps its route; the picker hint names only the model.
            ('custom:relay', '@openrouter:deepseek/deepseek-r1:free', 'https://relay.example/v1', 'openai', 'gpt-5', '',
             ('custom:relay', 'deepseek/deepseek-r1:free', 'https://relay.example/v1'), {'reasoning': {'enabled': False}}),
            ('auto', '', '', 'minimax', 'MiniMax-M2.5', 'https://api.minimaxi.com/v1',
             ('minimax', 'MiniMax-M2.5', 'https://api.minimaxi.com/v1'),
             {'reasoning': {'enabled': False}, 'reasoning_split': True}),
            # Explicit routes must not inherit a differing main route's model
            # or endpoint, including namespaced OpenRouter identifiers.
            ('deepseek', 'deepseek-reasoner', 'https://api.deepseek.com/v1', 'openai', 'gpt-5.5', 'https://api.openai.com/v1',
             ('deepseek', 'deepseek-reasoner', 'https://api.deepseek.com/v1'),
             {'reasoning': {'enabled': False}}),
            ('openrouter', 'deepseek/deepseek-r1:free', 'https://openrouter.ai/api/v1', 'openai', 'gpt-5.5', 'https://api.openai.com/v1',
             ('openrouter', 'deepseek/deepseek-r1:free', 'https://openrouter.ai/api/v1'),
             {'reasoning': {'enabled': False}}),
            ('openrouter', 'anthropic/claude-sonnet-4.6:thinking', 'https://openrouter.ai/api/v1', 'openai', 'gpt-5.5', 'https://api.openai.com/v1',
             ('openrouter', 'anthropic/claude-sonnet-4.6:thinking', 'https://openrouter.ai/api/v1'), None),
            # An explicit relay/model contract with a blank provider is
            # Agent-custom, not a request to borrow the differing main route.
            ('', 'gemma-4-31b-it', 'https://relay.example.test/v1', 'openai', 'gpt-main', 'https://api.openai.com/v1',
             (None, 'gemma-4-31b-it', 'https://relay.example.test/v1'), {'reasoning': {'enabled': False}}),
        )
        for (
            provider, model, base_url, default_provider, default_model, default_url,
            expected_route, expected_extra,
        ) in cases:
            captured = []

            def call_llm(*, _captured=captured, **kwargs):
                _captured.append(kwargs)
                return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

            with patch('api.streaming._get_aux_title_config', return_value={
                'provider': provider, 'model': model, 'base_url': base_url,
            }), patch('api.config.cfg', {
                'model': {
                    'provider': default_provider,
                    'default': default_model,
                    'base_url': default_url,
                },
            }), patch(
                'agent.auxiliary_client._get_aux_model_for_provider',
                side_effect=lambda provider: {'deepseek': 'deepseek-v4-flash'}.get(provider, ''),
                create=True,
            ), patch(
                'agent.auxiliary_client._main_route_target',
                side_effect=lambda runtime, task: (
                    runtime.get('provider'), runtime.get('model'),
                    runtime.get('base_url'), runtime.get('api_key'), runtime.get('api_mode'),
                ),
                create=True,
            ), patch(
                'agent.auxiliary_client._resolve_auto_route',
                side_effect=lambda main_runtime, task: (
                    SimpleNamespace(
                        base_url=main_runtime.get('base_url') or '',
                        api_key=main_runtime.get('api_key') or '',
                    ),
                    main_runtime.get('model'), main_runtime.get('provider'),
                ),
                create=True,
            ), patch(
                'agent.auxiliary_client._effective_provider_for_client',
                side_effect=lambda client, provider: provider,
                create=True,
            ), patch('agent.auxiliary_client.call_llm', side_effect=call_llm, create=True):
                generate_title_raw_via_aux('question', 'answer')
            request = captured[-1]
            if provider in ('auto', 'local', '') and not base_url and not model.startswith('@'):
                # The compatibility gate sees the resolved main route, but the
                # Agent request remains auto to retain HTTP-failure fallbacks.
                assert (request['provider'], request['model'], request['base_url']) == (
                    'auto', model or None, None,
                )
                assert request['main_runtime']['provider'] == default_provider
                assert request['main_runtime']['model'] == default_model
            else:
                assert (request['provider'], request['model'], request['base_url']) == expected_route
            assert request['extra_body'] == _title_extra_body(expected_extra)

    def test_explicit_blank_model_uses_its_own_default_not_the_main_route(self):
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': 'deepseek', 'model': '', 'base_url': '',
        }), patch('api.config.cfg', {
            'model': {'provider': 'openai', 'default': 'gpt-5.5', 'base_url': 'https://api.openai.com/v1'},
            'providers': {'deepseek': {'models': ['deepseek-chat']}},
        }), patch(
            'agent.auxiliary_client._get_aux_model_for_provider',
            return_value='deepseek-v4-flash',
            create=True,
        ) as aux_default, patch(
            'agent.auxiliary_client.call_llm', side_effect=call_llm, create=True,
        ):
            generate_title_raw_via_aux('question', 'answer')

        request = captured[-1]
        aux_default.assert_called_once_with('deepseek')
        assert request['provider'] == 'deepseek'
        assert request['model'] == 'deepseek-v4-flash'
        assert request['base_url'] is None
        assert request['extra_body'] == _title_extra_body({'reasoning': {'enabled': False}})

    def test_explicit_blank_model_with_custom_url_uses_its_own_default(self):
        """A custom endpoint must not bypass an explicit provider's default."""
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': 'deepseek', 'model': '', 'base_url': 'https://deepseek.example.test/v1',
        }), patch('api.config.cfg', {
            'model': {'provider': 'openai', 'default': 'gpt-5.5', 'base_url': 'https://api.openai.com/v1'},
        }), patch(
            'agent.auxiliary_client._get_aux_model_for_provider',
            return_value='deepseek-chat',
            create=True,
        ) as aux_default, patch(
            'agent.auxiliary_client.call_llm', side_effect=call_llm, create=True,
        ):
            generate_title_raw_via_aux('question', 'answer')

        request = captured[-1]
        aux_default.assert_called_once_with('deepseek')
        assert (request['provider'], request['model'], request['base_url']) == (
            'deepseek', 'deepseek-chat', 'https://deepseek.example.test/v1',
        )
        assert request['extra_body'] == _title_extra_body({'reasoning': {'enabled': False}})

    def test_explicit_blank_model_without_a_provider_default_fails_closed(self):
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': 'custom:unconfigured', 'model': '', 'base_url': 'https://relay.example/v1',
        }), patch('api.config.cfg', {
            'model': {'provider': 'openai', 'default': 'gpt-5.5', 'base_url': 'https://api.openai.com/v1'},
        }), patch(
            'agent.auxiliary_client._get_aux_model_for_provider',
            return_value='',
            create=True,
        ), patch('agent.auxiliary_client.call_llm', side_effect=call_llm, create=True):
            generate_title_raw_via_aux('question', 'answer')

        request = captured[-1]
        assert (request['provider'], request['model'], request['base_url']) == (
            'custom:unconfigured', None, 'https://relay.example/v1',
        )
        assert request['extra_body'] == _title_extra_body()

    def test_unresolved_minimax_endpoint_keeps_only_minimax_transport_control(self):
        """MiniMax transport control is independent of generic reasoning suppression."""
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': 'custom:unconfigured',
            'model': '',
            'base_url': 'https://api.minimaxi.com/v1',
        }), patch(
            'agent.auxiliary_client._get_aux_model_for_provider',
            return_value='',
            create=True,
        ), patch('agent.auxiliary_client.call_llm', side_effect=call_llm, create=True):
            generate_title_raw_via_aux('question', 'answer')

        request = captured[-1]
        assert (request['provider'], request['model'], request['base_url']) == (
            'custom:unconfigured', None, 'https://api.minimaxi.com/v1',
        )
        assert request['extra_body'] == _title_extra_body({'reasoning_split': True})

    @pytest.mark.parametrize('provider', (
        'minimax-oauth',
        'minimax-portal',
        'minimax-global',
        'minimax_oauth',
    ))
    def test_minimax_oauth_and_agent_aliases_keep_title_controls(self, provider):
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        aliases = {
            'minimax-oauth': 'minimax-oauth',
            'minimax-portal': 'minimax-oauth',
            'minimax-global': 'minimax-oauth',
            'minimax_oauth': 'minimax-oauth',
        }
        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': provider,
            'model': 'MiniMax-M2.7',
            'base_url': '',
        }), patch(
            'agent.auxiliary_client._normalize_aux_provider',
            side_effect=lambda value: aliases.get(value, value),
            create=True,
        ), patch(
            'agent.auxiliary_client.call_llm', side_effect=call_llm, create=True,
        ):
            generate_title_raw_via_aux('question', 'answer')

        request = captured[-1]
        assert (request['provider'], request['model'], request['base_url']) == (
            provider, 'MiniMax-M2.7', None,
        )
        assert request['extra_body'] == _title_extra_body({
            'reasoning': {'enabled': False},
            'reasoning_split': True,
        })

    @pytest.mark.parametrize(('provider', 'model', 'url'), (
        ('custom:relay', 'MiniMax-M3', 'https://relay.example/v1'),
        ('custom:relay', 'vendor/model', 'https://relay.example/minimax/v1'),
        ('custom:relay', 'minimax-model', 'https://relay.example/minimaxi.com/v1'),
    ))
    def test_custom_relay_cannot_spoof_minimax_transport(self, provider, model, url):
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': provider, 'model': model, 'base_url': url,
        }), patch('agent.auxiliary_client.call_llm', side_effect=call_llm, create=True):
            generate_title_raw_via_aux('question', 'answer')

        # Reasoning-off stays (the Agent's custom profile owns its wire form);
        # only the MiniMax-specific reasoning_split is withheld.
        assert captured[-1]['extra_body'] == _title_extra_body({'reasoning': {'enabled': False}})

    @staticmethod
    def _agent_auto_title_request(title_config, main_config):
        """Run an automatic title and resolve it the way the Agent's auto branch does.

        call_llm(provider='auto') reaches _resolve_auto_route(main_runtime,
        task), whose main target comes from _main_route_target(): the
        prefer_fast_model choice and the runtime's own key. The auto branch
        keeps an explicit model override over the model it selects. Patching
        the resolver keeps this hermetic with or without an installed Agent.
        Returns the call_llm() request and the (model, key) the Agent selects.
        """
        aux = importlib.import_module('agent.auxiliary_client')
        requests, selected = [], []

        def main_route_target(runtime, task):
            assert task == 'title_generation'
            return (
                runtime['provider'], 'fast-model', runtime.get('base_url', ''),
                runtime.get('api_key', ''), runtime.get('api_mode', ''),
            )

        def resolve_auto_route(main_runtime, task):
            provider, model, base_url, api_key, _mode = aux._main_route_target(main_runtime, task)
            return SimpleNamespace(base_url=base_url, api_key=api_key), model, provider

        def call_llm(**kwargs):
            requests.append(kwargs)
            client, model, _provider = aux._resolve_auto_route(
                main_runtime=kwargs['main_runtime'], task=kwargs['task'],
            )
            selected.append((kwargs['model'] or model, client.api_key))
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        with patch('api.streaming._get_aux_title_config', return_value=title_config), patch(
            'api.config.cfg', {'model': main_config},
        ), patch(
            'agent.auxiliary_client._main_route_target',
            side_effect=main_route_target, create=True,
        ), patch(
            'agent.auxiliary_client._resolve_auto_route',
            side_effect=resolve_auto_route, create=True,
        ), patch(
            'agent.auxiliary_client._effective_provider_for_client',
            side_effect=lambda client, provider: provider, create=True,
        ), patch('agent.auxiliary_client.call_llm', side_effect=call_llm, create=True):
            assert generate_title_raw_via_aux('question', 'answer') == ('Title', 'llm_aux')

        request = requests[-1]
        # The Agent resolves the request; WebUI pins no provider, model or key.
        assert (request['provider'], request['model'], request['base_url'], request['api_key']) == (
            'auto', None, None, None,
        )
        return request, selected[-1]

    def test_main_resolved_key_is_sent_with_implicit_title_route(self):
        request, agent_selection = self._agent_auto_title_request(
            {'provider': 'auto', 'model': '', 'base_url': '', 'prefer_fast_model': True},
            {'provider': 'opencode-zen', 'default': 'main-model', 'api_key': 'main-key'},
        )

        assert request['main_runtime']['model'] == 'main-model'
        assert request['main_runtime']['api_key'] == 'main-key'
        assert agent_selection == ('fast-model', 'main-key')

    def test_explicit_title_key_takes_precedence_over_main_resolved_key(self):
        request, agent_selection = self._agent_auto_title_request(
            {
                'provider': 'auto', 'model': '', 'base_url': '',
                'prefer_fast_model': True, 'api_key': 'title-key',
            },
            {'provider': 'opencode-zen', 'default': 'main-model', 'api_key': 'main-key'},
        )

        # The automatic route reads the key only from the runtime it resolves.
        assert request['main_runtime']['api_key'] == 'title-key'
        assert agent_selection == ('fast-model', 'title-key')
        assert 'main-key' not in repr(request)

    def test_auto_route_honors_agent_title_fast_model_resolution(self):
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        seen = {}

        def main_route_target(runtime, task):
            seen['runtime'] = dict(runtime)
            seen['task'] = task
            return ('opencode-zen', 'gemini-3-flash', '', '', '')

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': 'auto',
            'model': '',
            'base_url': '',
            'prefer_fast_model': True,
        }), patch('api.config.cfg', {
            'model': {
                'provider': 'opencode-zen',
                'default': 'deepseek-v4-flash-free',
                'base_url': '',
            },
        }), patch(
            'agent.auxiliary_client._main_route_target',
            side_effect=main_route_target,
            create=True,
        ), patch(
            'agent.auxiliary_client._resolve_auto_route',
            return_value=(
                SimpleNamespace(base_url='', api_key=''),
                'gemini-3-flash', 'opencode-zen',
            ),
            create=True,
        ), patch(
            'agent.auxiliary_client._effective_provider_for_client',
            side_effect=lambda client, provider: provider,
            create=True,
        ), patch(
            'agent.auxiliary_client.call_llm', side_effect=call_llm, create=True,
        ):
            generate_title_raw_via_aux('question', 'answer')

        request = captured[-1]
        assert seen.get('task') == 'title_generation'
        assert seen.get('runtime', {}).get('provider') == 'opencode-zen'
        assert seen.get('runtime', {}).get('model') == 'deepseek-v4-flash-free'
        assert (request['provider'], request['model'], request['base_url']) == (
            'auto', None, None,
        )
        assert request['main_runtime']['model'] == 'deepseek-v4-flash-free'

    @pytest.mark.parametrize(
        ('title_config', 'webui_guess', 'expected_request', 'expected_extra'),
        (
            ({'provider': 'auto', 'model': ''}, ('qwen3-title', 'qwen', None),
             (None, None, None), {'reasoning': {'enabled': False}}),
            ({'provider': 'auto', 'model': 'title-model'}, ('title-model', 'qwen', None),
             (None, 'title-model', None), {'reasoning': {'enabled': False}}),
            ({'provider': 'local', 'model': ''}, ('gpt-5', 'openai', None),
             ('auto', None, None), None),
        ),
    )
    def test_implicit_route_stays_implicit_when_the_agent_cannot_resolve_it(
        self, monkeypatch, title_config, webui_guess, expected_request, expected_extra,
    ):
        """An Agent without the automatic resolver keeps owning the implicit route.

        WebUI's catalog guess classifies the reasoning gate only; pinning it
        would drop the Agent's transport and fallback for the request.
        """
        requests = []
        agent_without_auto_resolver = ModuleType('agent.auxiliary_client')
        agent_without_auto_resolver.call_llm = lambda **kwargs: requests.append(kwargs) or {
            'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}],
        }
        monkeypatch.setitem(sys.modules, 'agent.auxiliary_client', agent_without_auto_resolver)
        with patch('api.streaming._get_aux_title_config', return_value={
            'base_url': '', **title_config,
        }), patch('api.streaming.resolve_model_provider', return_value=webui_guess):
            assert generate_title_raw_via_aux('question', 'answer') == ('Title', 'llm_aux')

        request = requests[-1]
        assert (request['provider'], request['model'], request['base_url']) == expected_request
        assert 'main_runtime' not in request
        assert request['extra_body'] == _title_extra_body(expected_extra)

    @pytest.mark.parametrize('agent_shape', ('candidate_only', 'resolver_import_error'))
    @pytest.mark.parametrize(
        ('title_model', 'expected_model'),
        (
            ('', 'candidate-model'),
            ('title-model', 'title-model'),
            ('vendor/title-model', 'candidate-model'),
        ),
    )
    def test_title_model_override_survives_the_main_route_candidate(
        self, monkeypatch, agent_shape, title_model, expected_model,
    ):
        """Without the Agent's full resolver, the request uses its main-route candidate.

        Covers an Agent that exposes only _main_route_target() and one whose
        resolver raises ImportError. A title-model override still changes only
        the model; the candidate keeps its provider, endpoint, key and transport.
        As on the Agent's automatic route, an OpenRouter-format override gives
        way to a candidate model with no "/" off OpenRouter.
        """
        requests = []
        agent_aux = ModuleType('agent.auxiliary_client')
        agent_aux._main_route_target = lambda runtime, task: (
            'custom', 'candidate-model', 'https://candidate.example/v1',
            'candidate-key', 'anthropic_messages',
        )
        if agent_shape == 'resolver_import_error':
            def resolve_auto_route(**_kwargs):
                raise ModuleNotFoundError("No module named 'provider_sdk'")

            agent_aux._resolve_auto_route = resolve_auto_route
            agent_aux._effective_provider_for_client = lambda client, provider: provider
        agent_aux.call_llm = lambda **kwargs: requests.append(kwargs) or {
            'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}],
        }
        monkeypatch.setitem(sys.modules, 'agent.auxiliary_client', agent_aux)
        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': 'auto', 'model': title_model, 'base_url': '',
        }), patch('api.streaming._aux_title_main_model_config', return_value={
            'provider': 'custom', 'default': 'main-model',
            'base_url': 'https://candidate.example/v1',
        }, create=True):
            assert generate_title_raw_via_aux('question', 'answer') == ('Title', 'llm_aux')

        request = requests[-1]
        assert tuple(
            request.get(key) for key in ('provider', 'model', 'base_url', 'api_key', 'api_mode')
        ) == (
            'custom', expected_model, 'https://candidate.example/v1',
            'candidate-key', 'anthropic_messages',
        )
        assert 'main_runtime' not in request

    @pytest.mark.parametrize(('candidate_provider', 'candidate_url'), (
        ('openrouter', ''),
        ('custom', 'https://openrouter.ai/api/v1'),
        ('custom', 'https://openrouter.ai./api/v1'),
    ))
    def test_openrouter_candidate_keeps_an_openrouter_format_title_model(
        self, monkeypatch, candidate_provider, candidate_url,
    ):
        """OpenRouter serves vendor/model IDs, so the candidate keeps the override."""
        requests = []
        agent_aux = ModuleType('agent.auxiliary_client')
        agent_aux._main_route_target = lambda runtime, task: (
            candidate_provider, 'route-model', candidate_url, 'candidate-key', '',
        )
        agent_aux.call_llm = lambda **kwargs: requests.append(kwargs) or {
            'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}],
        }
        monkeypatch.setitem(sys.modules, 'agent.auxiliary_client', agent_aux)
        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': 'auto', 'model': 'vendor/title-model', 'base_url': '',
        }), patch('api.streaming._aux_title_main_model_config', return_value={
            'provider': candidate_provider, 'default': 'route-model', 'base_url': candidate_url,
        }, create=True):
            assert generate_title_raw_via_aux('question', 'answer') == ('Title', 'llm_aux')

        request = requests[-1]
        assert (request['provider'], request['model'], request['base_url']) == (
            candidate_provider, 'vendor/title-model', candidate_url or None,
        )

    def test_blank_provider_minimax_global_endpoint_preserves_route_and_extras(self):
        """The canonical global MiniMax endpoint must not inherit the main route."""
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': '',
            'model': 'MiniMax-M3',
            'base_url': 'https://api.minimax.io/v1',
        }), patch('api.config.cfg', {
            'model': {
                'provider': 'openai',
                'default': 'gpt-main',
                'base_url': 'https://api.openai.com/v1',
            },
        }), patch('agent.auxiliary_client.call_llm', side_effect=call_llm, create=True):
            generate_title_raw_via_aux('question', 'answer')

        request = captured[-1]
        assert (request['provider'], request['model'], request['base_url']) == (
            None, 'MiniMax-M3', 'https://api.minimax.io/v1',
        )
        assert request['extra_body'] == _title_extra_body({
            'reasoning': {'enabled': False},
            'reasoning_split': True,
        })

    @pytest.mark.parametrize(
        ('main_provider', 'main_model', 'main_base_url'),
        (
            ('openai', 'gpt-main', 'https://api.openai.com/v1'),
            ('anthropic', 'claude-main', 'https://api.anthropic.com'),
        ),
    )
    def test_explicit_relay_route_never_uses_the_differing_main_resolver(
        self, main_provider, main_model, main_base_url,
    ):
        """Production resolver regression: relay config is its own route."""
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': '',
            'model': 'gemma-4-31b-it',
            'base_url': 'https://relay.example.test/v1',
        }), patch('api.config.cfg', {
            'model': {
                'provider': main_provider,
                'default': main_model,
                'base_url': main_base_url,
            },
        }), patch('agent.auxiliary_client.call_llm', side_effect=call_llm, create=True):
            generate_title_raw_via_aux('question', 'answer')

        request = captured[-1]
        assert (request['provider'], request['model'], request['base_url']) == (
            None, 'gemma-4-31b-it', 'https://relay.example.test/v1',
        )
        # Classified on the relay, not on a borrowed OpenAI main route.
        assert request['extra_body'] == _title_extra_body({'reasoning': {'enabled': False}})

    def test_base_url_only_route_is_custom_not_the_anthropic_main_route(self):
        """A URL alone is an auxiliary custom-route contract."""
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': '', 'model': '', 'base_url': 'https://relay.example.test/v1',
        }), patch('api.config.cfg', {
            'model': {
                'provider': 'anthropic',
                'default': 'claude-main',
                'base_url': 'https://api.anthropic.com',
            },
        }), patch('agent.auxiliary_client.call_llm', side_effect=call_llm, create=True):
            generate_title_raw_via_aux('question', 'answer')

        request = captured[-1]
        assert (request['provider'], request['model'], request['base_url']) == (
            'custom', None, 'https://relay.example.test/v1',
        )
        assert request['extra_body'] == _title_extra_body()

    def test_legacy_local_base_url_route_is_custom_not_the_codex_main_route(self):
        """The legacy local spelling must use the custom auxiliary client path."""
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': 'local', 'model': '', 'base_url': 'https://relay.example.test/v1',
        }), patch('api.config.cfg', {
            'model': {
                'provider': 'openai-codex',
                'default': 'gpt-main',
                'base_url': 'https://chatgpt.com/backend-api/codex',
            },
        }), patch('agent.auxiliary_client.call_llm', side_effect=call_llm, create=True):
            generate_title_raw_via_aux('question', 'answer')

        request = captured[-1]
        assert (request['provider'], request['model'], request['base_url']) == (
            'custom', None, 'https://relay.example.test/v1',
        )
        assert request['extra_body'] == _title_extra_body()

    @pytest.mark.parametrize('model', (
        '@openai:gpt-5.5',
        '@openrouter:anthropic/claude-sonnet-4.6',
    ))
    def test_auto_provider_qualified_reject_routes_omit_suppression(self, model):
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {'choices': [{'message': {'content': 'Title'}, 'finish_reason': 'stop'}]}

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': 'auto', 'model': model, 'base_url': '',
        }), patch('agent.auxiliary_client.call_llm', side_effect=call_llm, create=True):
            generate_title_raw_via_aux('question', 'answer')

        assert captured[-1]['extra_body'] == _title_extra_body()

    @pytest.mark.parametrize('url', (
        '(https://USER MARKER:PASSWORD MARKER@relay.example/v1)?api_key=(KEY MARKER)&token=[TOKEN MARKER]',
        '["https://USER [MARKER] : PASSWORD (MARKER) @relay.example/v1"?token="TOKEN MARKER"&key=\'KEY MARKER\']',
    ))
    def test_delimiter_wrapped_url_is_redacted_from_route_and_traceback(self, url):
        logged = []

        def fail(**_kwargs):
            raise RuntimeError(f'provider failed at {url}')

        with patch('api.streaming._get_aux_title_config', return_value={
            'provider': 'custom:relay', 'model': 'title-model', 'base_url': url,
        }), patch('agent.auxiliary_client.call_llm', side_effect=fail, create=True), patch(
            'api.streaming.logger.error', side_effect=lambda *args: logged.append(args),
        ):
            generate_title_raw_via_aux('question', 'answer')

        output = '\n'.join(' '.join(map(str, args)) for args in logged)
        for marker in ('USER', 'PASSWORD', 'KEY', 'TOKEN'):
            assert marker not in output


@pytest.mark.usefixtures("_scoped_auxiliary_client_module")
class TestResolvedAutoTitleTransportAndFallback:
    """Regressions for the title route re-gated on 2026-10-08."""

    @pytest.mark.parametrize("task_mode, expected_mode", (
        ("", "anthropic_messages"),
        ("codex_responses", "codex_responses"),
    ))
    @pytest.mark.parametrize("title_model", ("", "title-model"))
    def test_auto_title_retains_main_anthropic_transport_unless_task_overrides(
        self, task_mode, expected_mode, title_model,
    ):
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {"choices": [{"message": {"content": "Working title"}, "finish_reason": "stop"}]}

        config = {"provider": "auto", "model": title_model, "base_url": ""}
        if task_mode:
            config["api_mode"] = task_mode
        resolved_client = SimpleNamespace(
            api_key="runtime-key", base_url="https://anthropic-wire.example/v1",
        )
        with patch("api.streaming._get_aux_title_config", return_value=config), patch(
            "api.config.cfg",
            {"model": {
                "provider": "custom", "default": "main-model",
                "base_url": "https://anthropic-wire.example/v1",
                "api_key": "runtime-key", "api_mode": "anthropic_messages",
            }},
        ), patch(
            "agent.auxiliary_client._main_route_target",
            return_value=(
                "custom", "main-model", "https://anthropic-wire.example/v1",
                "runtime-key", "anthropic_messages",
            ),
            create=True,
        ), patch(
            "agent.auxiliary_client._resolve_auto_route",
            return_value=(resolved_client, "main-model", "custom"),
            create=True,
        ), patch(
            "agent.auxiliary_client._effective_provider_for_client",
            side_effect=lambda client, provider: provider,
            create=True,
        ), patch("agent.auxiliary_client.call_llm", side_effect=call_llm, create=True):
            title, status = generate_title_raw_via_aux("question", "answer")

        assert (title, status) == ("Working title", "llm_aux")
        # The Agent's automatic route takes its transport only from the main
        # runtime, so an explicit title-task api_mode must be carried there.
        assert captured[-1]["provider"] == "auto"
        assert captured[-1]["api_mode"] is None
        assert captured[-1]["main_runtime"]["api_mode"] == expected_mode
        assert captured[-1]["model"] == (title_model or None)
        assert captured[-1]["base_url"] is None

    def test_auto_title_selected_fallback_stays_an_automatic_request(self):
        """Preflight's fallback classifies the request; the Agent still routes it.

        An explicit provider/endpoint/key request would lose the Agent's
        HTTP-failure recovery to the next configured fallback.
        """
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {"choices": [{"message": {"content": "Fallback title"}, "finish_reason": "stop"}]}

        fallback_client = SimpleNamespace(
            api_key="fallback-key", base_url="https://fallback.example/v1",
        )
        with patch("api.streaming._get_aux_title_config", return_value={
            "provider": "auto", "model": "", "base_url": "",
        }), patch("api.config.cfg", {
            "model": {"provider": "custom:unavailable", "default": "dead-model",
                      "api_mode": "anthropic_messages"},
        }), patch(
            "agent.auxiliary_client._main_route_target",
            return_value=("custom:unavailable", "dead-model", "", "", "anthropic_messages"),
            create=True,
        ), patch(
            "agent.auxiliary_client._resolve_auto_route",
            return_value=(fallback_client, "fallback-model", "custom"),
            create=True,
        ), patch(
            "agent.auxiliary_client._effective_provider_for_client",
            side_effect=lambda client, provider: provider,
            create=True,
        ), patch(
            "api.streaming._route_rejects_reasoning_extra",
            wraps=_route_rejects_reasoning_extra,
        ) as gate, patch("agent.auxiliary_client.call_llm", side_effect=call_llm, create=True):
            title, status = generate_title_raw_via_aux("question", "answer")

        assert (title, status) == ("Fallback title", "llm_aux")
        assert gate.call_args.args == ("custom", "fallback-model", "https://fallback.example/v1")
        request = captured[-1]
        assert (
            request["provider"], request["model"], request["base_url"],
            request["api_key"], request["api_mode"],
        ) == ("auto", None, None, None, None)
        assert request["main_runtime"]["provider"] == "custom:unavailable"
        assert "fallback-key" not in repr(request)


    @pytest.mark.parametrize("configured_overrides", (
        {},
        {"api_key": "primary-dummy", "api_mode": "codex_responses"},
    ))
    def test_named_fallback_is_classified_on_its_override_and_left_to_the_agent(
        self, configured_overrides,
    ):
        """The gate sees the override endpoint; the Agent sends to it with its own key."""
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {"choices": [{"message": {"content": "Fallback title"}, "finish_reason": "stop"}]}

        fallback_client = SimpleNamespace(
            api_key="fallback-dummy",
            base_url="https://relay.example/default/v1",
            _hermes_fallback_destination=SimpleNamespace(
                base_url="https://relay.example/override/v1",
                api_mode="anthropic_messages",
            ),
        )
        config = {"provider": "auto", "model": "", "base_url": "", **configured_overrides}
        with patch("api.streaming._get_aux_title_config", return_value=config), patch(
            "api.config.cfg",
            {"model": {"provider": "custom:unavailable", "default": "dead-model"}},
        ), patch(
            "agent.auxiliary_client._main_route_target",
            return_value=("custom:unavailable", "dead-model", "", "", "chat_completions"),
            create=True,
        ), patch(
            "agent.auxiliary_client._resolve_auto_route",
            return_value=(fallback_client, "fallback-model", "custom:relay"),
            create=True,
        ), patch(
            "agent.auxiliary_client._effective_provider_for_client",
            side_effect=lambda client, provider: provider,
            create=True,
        ), patch(
            "api.streaming._route_rejects_reasoning_extra",
            wraps=_route_rejects_reasoning_extra,
        ) as gate, patch(
            "agent.auxiliary_client.call_llm", side_effect=call_llm, create=True,
        ):
            title, status = generate_title_raw_via_aux("question", "answer")

        assert (title, status) == ("Fallback title", "llm_aux")
        # Classified on the named fallback's override, not its registered default.
        assert gate.call_args.args == (
            "custom:relay", "fallback-model", "https://relay.example/override/v1",
        )
        request = captured[-1]
        assert (
            request["provider"], request["model"], request["base_url"],
            request["api_key"], request["api_mode"],
        ) == ("auto", None, None, None, None)
        # The title task's own key and transport stay on the primary route.
        assert request["main_runtime"]["api_key"] == configured_overrides.get("api_key", "")
        assert "fallback-dummy" not in repr(request)

    def test_anonymous_fallback_leaves_primary_task_credentials_to_the_primary(self):
        """The title primary's Anthropic key/mode travel only in the main runtime."""
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {"choices": [{"message": {"content": "Fallback title"}, "finish_reason": "stop"}]}

        fallback_client = SimpleNamespace(
            api_key="fallback-dummy", base_url="https://relay.example/fallback/v1",
        )
        with patch("api.streaming._get_aux_title_config", return_value={
            "provider": "auto", "model": "", "base_url": "",
            "api_key": "primary-dummy", "api_mode": "anthropic_messages",
        }), patch(
            "api.config.cfg",
            {"model": {"provider": "custom:unavailable", "default": "dead-model"}},
        ), patch(
            "agent.auxiliary_client._main_route_target",
            return_value=("custom:unavailable", "dead-model", "", "", "anthropic_messages"),
            create=True,
        ), patch(
            "agent.auxiliary_client._resolve_auto_route",
            return_value=(fallback_client, "fallback-model", "custom"),
            create=True,
        ), patch(
            "agent.auxiliary_client._effective_provider_for_client",
            side_effect=lambda client, provider: provider,
            create=True,
        ), patch(
            "api.streaming._route_rejects_reasoning_extra",
            wraps=_route_rejects_reasoning_extra,
        ) as gate, patch(
            "agent.auxiliary_client.call_llm", side_effect=call_llm, create=True,
        ):
            title, status = generate_title_raw_via_aux("question", "answer")

        assert (title, status) == ("Fallback title", "llm_aux")
        assert gate.call_args.args == (
            "custom", "fallback-model", "https://relay.example/fallback/v1",
        )
        request = captured[-1]
        assert (request["base_url"], request["api_key"], request["api_mode"]) == (
            None, None, None,
        )
        assert request["provider"] == "auto"
        assert (
            request["main_runtime"]["api_key"], request["main_runtime"]["api_mode"],
        ) == ("primary-dummy", "anthropic_messages")
        assert "fallback-dummy" not in repr(request)

    @pytest.mark.parametrize(
        ("title_model", "fallback_model", "fallback_url", "expected_model"),
        (
            ("", "fallback-model", "https://fallback.example/v1", "fallback-model"),
            # The Agent's own automatic route sends the title model to the
            # fallback it selects, as it does to the main route.
            ("title-model", "fallback-model", "https://fallback.example/v1", "title-model"),
            # Except an OpenRouter-format model on a route whose own model has
            # no "/" and that OpenRouter does not serve: the route keeps its model.
            ("vendor/title-model", "fallback-model", "https://fallback.example/v1",
             "fallback-model"),
            ("vendor/title-model", "vendor/fallback-model", "https://fallback.example/v1",
             "vendor/title-model"),
            ("vendor/title-model", "fallback-model", "https://openrouter.ai/api/v1",
             "vendor/title-model"),
            # The Agent's host matcher ignores a hostname's final dot, and
            # does not match a lookalike host that only starts with it.
            ("vendor/title-model", "fallback-model", "https://openrouter.ai./api/v1",
             "vendor/title-model"),
            ("vendor/title-model", "fallback-model", "https://openrouter.ai.example/v1",
             "fallback-model"),
        ),
    )
    def test_selected_fallback_takes_the_title_model_as_the_agent_does(
        self, title_model, fallback_model, fallback_url, expected_model,
    ):
        """The gate classifies the model the Agent sends to the selected fallback.

        The request itself leaves the route, endpoint and key to the Agent and
        carries only the title-model override, as the Agent's own title call does.
        """
        captured = []

        def call_llm(**kwargs):
            captured.append(kwargs)
            return {"choices": [{"message": {"content": "Fallback title"}, "finish_reason": "stop"}]}

        fallback_client = SimpleNamespace(api_key="fallback-key", base_url=fallback_url)
        with patch("api.streaming._get_aux_title_config", return_value={
            "provider": "auto", "model": title_model, "base_url": "",
        }), patch(
            "api.config.cfg",
            {"model": {"provider": "custom:unavailable", "default": "dead-model"}},
        ), patch(
            "agent.auxiliary_client._main_route_target",
            return_value=("custom:unavailable", "dead-model", "", "", "chat_completions"),
            create=True,
        ), patch(
            "agent.auxiliary_client._resolve_auto_route",
            return_value=(fallback_client, fallback_model, "custom"),
            create=True,
        ), patch(
            "agent.auxiliary_client._effective_provider_for_client",
            side_effect=lambda client, provider: provider,
            create=True,
        ), patch(
            "api.streaming._route_rejects_reasoning_extra",
            wraps=_route_rejects_reasoning_extra,
        ) as gate, patch("agent.auxiliary_client.call_llm", side_effect=call_llm, create=True):
            title, status = generate_title_raw_via_aux("question", "answer")

        assert (title, status) == ("Fallback title", "llm_aux")
        assert gate.call_args.args == ("custom", expected_model, fallback_url)
        request = captured[-1]
        assert (
            request["provider"], request["model"], request["base_url"], request["api_key"],
        ) == ("auto", title_model or None, None, None)
        assert request["main_runtime"]["provider"] == "custom:unavailable"

    @pytest.mark.parametrize(("title_model", "expected_gate_model"), (
        ("title-model", "title-model"),
        ("vendor/title-model", "main-model"),
    ))
    def test_main_route_gate_classifies_the_model_the_agent_sends(
        self, title_model, expected_gate_model,
    ):
        """The request leaves the title model to the Agent; the gate sees what it sends."""
        requests = []

        def call_llm(**kwargs):
            requests.append(kwargs)
            return {"choices": [{"message": {"content": "Title"}, "finish_reason": "stop"}]}

        main_client = SimpleNamespace(api_key="main-key", base_url="https://main.example/v1")
        with patch("api.streaming._get_aux_title_config", return_value={
            "provider": "auto", "model": title_model, "base_url": "",
        }), patch("api.streaming._aux_title_main_model_config", return_value={
            "provider": "custom", "default": "main-model",
            "base_url": "https://main.example/v1",
        }, create=True), patch(
            "agent.auxiliary_client._main_route_target",
            return_value=("custom", "main-model", "https://main.example/v1", "main-key", ""),
            create=True,
        ), patch(
            "agent.auxiliary_client._resolve_auto_route",
            return_value=(main_client, "main-model", "custom"),
            create=True,
        ), patch(
            "agent.auxiliary_client._effective_provider_for_client",
            side_effect=lambda client, provider: provider,
            create=True,
        ), patch(
            "api.streaming._route_rejects_reasoning_extra",
            wraps=_route_rejects_reasoning_extra,
        ) as gate, patch("agent.auxiliary_client.call_llm", side_effect=call_llm, create=True):
            assert generate_title_raw_via_aux("question", "answer") == ("Title", "llm_aux")

        gate.assert_called_once_with("custom", expected_gate_model, "https://main.example/v1")
        request = requests[-1]
        assert (request["provider"], request["model"], request["base_url"]) == (
            "auto", title_model, None,
        )
        assert request["main_runtime"]["provider"] == "custom"

    def test_named_profile_main_route_does_not_use_root_config(self):
        """Background title preflight and the Agent runtime share the named home."""
        profile_cfg = {
            "model": {
                "provider": "custom", "default": "profile-model",
                "base_url": "https://relay.example/profile/v1",
                "api_key": "profile-key",
            }
        }
        root_cfg = {
            "model": {
                "provider": "custom", "default": "root-model",
                "base_url": "https://relay.example/root/v1",
                "api_key": "root-key",
            }
        }
        homes = []
        requests = []

        def get_profile_config(home):
            homes.append(str(home))
            return profile_cfg

        def auto_route(main_runtime, task):
            return (
                SimpleNamespace(
                    base_url=main_runtime["base_url"], api_key=main_runtime["api_key"],
                ),
                main_runtime["model"], main_runtime["provider"],
            )

        def call_llm(**kwargs):
            requests.append(kwargs)
            return {"choices": [{"message": {"content": "Profile title"}, "finish_reason": "stop"}]}

        with patch.dict(sys.modules, {
            "hermes_constants": SimpleNamespace(get_hermes_home=lambda: "/named/home"),
        }), patch("api.config.get_config_for_profile_home", side_effect=get_profile_config), patch(
            "api.config.cfg", root_cfg,
        ), patch("api.streaming._get_aux_title_config", return_value={
            "provider": "auto", "model": "", "base_url": "",
        }), patch(
            "agent.auxiliary_client._main_route_target",
            side_effect=lambda runtime, task: (
                runtime["provider"], runtime["model"], runtime["base_url"],
                runtime["api_key"], "",
            ),
            create=True,
        ), patch(
            "agent.auxiliary_client._resolve_auto_route", side_effect=auto_route, create=True,
        ), patch(
            "agent.auxiliary_client._effective_provider_for_client",
            side_effect=lambda client, provider: provider, create=True,
        ), patch(
            "agent.auxiliary_client.call_llm", side_effect=call_llm, create=True,
        ):
            assert generate_title_raw_via_aux("question", "answer") == (
                "Profile title", "llm_aux",
            )

        assert homes == ["/named/home"]
        request = requests[0]
        assert request["provider"] == "auto"
        assert request["base_url"] is None
        assert request["api_key"] is None
        assert request["main_runtime"]["base_url"] == "https://relay.example/profile/v1"
        assert request["main_runtime"]["api_key"] == "profile-key"
        assert "root-key" not in repr(request)

    def test_named_picker_lets_agent_resolve_the_active_profile(self):
        """Do not look up a named custom provider in WebUI's root cfg."""
        requests = []

        def call_llm(**kwargs):
            requests.append(kwargs)
            return {"choices": [{"message": {"content": "Picker title"}, "finish_reason": "stop"}]}

        with patch("api.streaming._get_aux_title_config", return_value={
            "provider": "auto", "model": "@custom:relay:title-model", "base_url": "",
        }), patch(
            "api.streaming.resolve_model_provider",
            side_effect=AssertionError("ambient model catalog must not resolve a picker"),
        ), patch("agent.auxiliary_client.call_llm", side_effect=call_llm, create=True):
            assert generate_title_raw_via_aux("question", "answer") == (
                "Picker title", "llm_aux",
            )

        assert requests[0]["provider"] == "custom:relay"
        assert requests[0]["model"] == "title-model"
        assert requests[0]["base_url"] is None
        assert requests[0]["api_key"] is None

    def test_http_auth_failure_keeps_agent_auto_fallback(self):
        """A preflight-healthy primary can fail with 401 at request time."""
        requests = []

        def call_llm(**kwargs):
            requests.append(kwargs)
            if kwargs["provider"] != "auto" or not kwargs["main_runtime"]:
                raise RuntimeError("401: explicit provider bypassed Agent auto fallback")
            # Stand in for the Agent's own primary-401 -> configured fallback.
            return {"choices": [{"message": {"content": "Fallback title"}, "finish_reason": "stop"}]}

        with patch("api.streaming._get_aux_title_config", return_value={
            "provider": "auto", "model": "", "base_url": "",
        }), patch("api.config.cfg", {
            "model": {"provider": "custom", "default": "primary-model",
                      "base_url": "https://primary.example/v1", "api_key": "primary-key"},
        }), patch(
            "agent.auxiliary_client._main_route_target",
            side_effect=lambda runtime, task: (
                runtime["provider"], runtime["model"], runtime["base_url"],
                runtime["api_key"], "",
            ),
            create=True,
        ), patch(
            "agent.auxiliary_client._resolve_auto_route",
            side_effect=lambda main_runtime, task: (
                SimpleNamespace(
                    base_url=main_runtime["base_url"], api_key=main_runtime["api_key"],
                ), main_runtime["model"], main_runtime["provider"],
            ),
            create=True,
        ), patch(
            "agent.auxiliary_client._effective_provider_for_client",
            side_effect=lambda client, provider: provider, create=True,
        ), patch("agent.auxiliary_client.call_llm", side_effect=call_llm, create=True):
            assert generate_title_raw_via_aux("question", "answer") == (
                "Fallback title", "llm_aux",
            )

        assert len(requests) == 1
        request = requests[0]
        assert request["provider"] == "auto"
        assert request["model"] is None
        assert request["base_url"] is None
        assert request["api_key"] is None
        assert request["main_runtime"]["provider"] == "custom"

    def test_minimax_chat_is_a_verified_minimax_endpoint(self):
        from api.streaming import _is_minimax_route
        assert _is_minimax_route("custom", "MiniMax-M3", "https://api.minimax.chat/v1")
        assert not _is_minimax_route(
            "custom", "MiniMax-M3", "https://relay.example/minimax.chat/v1"
        )

    @pytest.mark.parametrize(("url", "verified"), (
        # A final dot names the same host, as in the Agent's _hostname_of().
        ("https://api.minimax.io./v1", True),
        ("https://api.minimaxi.com./v1", True),
        ("https://api.minimax.chat./v1", True),
        ("https://edge.api.minimax.io./v1", True),
        ("https://api.minimax.io.example/v1", False),
        ("https://api.minimaxi.com.example./v1", False),
    ))
    def test_minimax_host_with_a_final_dot_is_verified(self, url, verified):
        from api.streaming import _is_minimax_route
        assert _is_minimax_route("custom", "MiniMax-M3", url) is verified


def test_real_agent_auto_resolver_selects_configured_fallback():
    """Exercise the installed Agent's real fallback decision, not a mock of the resolver."""
    try:
        aux = importlib.import_module("agent.auxiliary_client")
    except Exception:
        pytest.skip("Agent auxiliary runtime is unavailable")
    if not hasattr(aux, "_resolve_auto_route"):
        pytest.skip("Installed Agent lacks the full auto resolver")
    fallback_client = SimpleNamespace(
        api_key="fallback-key", base_url="https://fallback.example/v1",
    )
    with patch.object(aux, "_main_route_target", return_value=(
        "custom:unavailable", "dead-model", "", "", "anthropic_messages",
    )), patch.object(aux, "_try_main_provider_route", return_value=None), patch.object(
        aux, "_try_configured_fallback_chain", return_value=(None, None, ""),
    ), patch.object(
        aux, "_try_main_fallback_chain",
        return_value=(fallback_client, "fallback-model", "custom"),
    ):
        client, model, provider = aux._resolve_auto_route(
            main_runtime={"provider": "custom:unavailable", "model": "dead-model"},
            task="title_generation",
        )
    assert client is fallback_client
    assert (model, provider) == ("fallback-model", "custom")


class _LoopbackProvider:
    """An HTTP provider on 127.0.0.1 that records every request.

    Chat Completions and Anthropic Messages paths both answer with a title. A
    path prefix in ``fail`` answers that HTTP status instead, the way a
    provider rejects a bad key (401) or an empty balance (402).
    """

    def __init__(self, fail=None):
        self.requests = []
        self.fail = dict(fail or {})
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length) or b'{}')
                path = self.path.split('?', 1)[0]
                provider.requests.append({
                    'path': path,
                    'authorization': self.headers.get('Authorization', ''),
                    'x_api_key': self.headers.get('x-api-key', ''),
                    'model': body.get('model'),
                })
                status = next(
                    (code for prefix, code in provider.fail.items() if path.startswith(prefix)),
                    200,
                )
                model = body.get('model')
                if status != 200:
                    self._send(status, 'application/json', {'error': {
                        'message': f'loopback refused with {status}',
                        'type': 'loopback_error',
                    }})
                elif path.endswith('/messages'):
                    message = {
                        'id': 'msg_title', 'type': 'message', 'role': 'assistant',
                        'model': model, 'content': [], 'stop_reason': None,
                        'stop_sequence': None, 'usage': {'input_tokens': 3, 'output_tokens': 0},
                    }
                    if body.get('stream'):
                        self._send(200, 'text/event-stream', [
                            ('message_start', {'type': 'message_start', 'message': message}),
                            ('content_block_start', {
                                'type': 'content_block_start', 'index': 0,
                                'content_block': {'type': 'text', 'text': ''},
                            }),
                            ('content_block_delta', {
                                'type': 'content_block_delta', 'index': 0,
                                'delta': {'type': 'text_delta', 'text': 'Wire Title'},
                            }),
                            ('content_block_stop', {'type': 'content_block_stop', 'index': 0}),
                            ('message_delta', {
                                'type': 'message_delta',
                                'delta': {'stop_reason': 'end_turn', 'stop_sequence': None},
                                'usage': {'output_tokens': 2},
                            }),
                            ('message_stop', {'type': 'message_stop'}),
                        ])
                    else:
                        message.update(
                            content=[{'type': 'text', 'text': 'Wire Title'}],
                            stop_reason='end_turn',
                        )
                        self._send(200, 'application/json', message)
                else:
                    chunk = {'id': 'chat_title', 'created': 0, 'model': model}
                    if body.get('stream'):
                        self._send(200, 'text/event-stream', [
                            (None, {**chunk, 'object': 'chat.completion.chunk', 'choices': [{
                                'index': 0, 'finish_reason': None,
                                'delta': {'role': 'assistant', 'content': 'Wire Title'},
                            }]}),
                            (None, {**chunk, 'object': 'chat.completion.chunk', 'choices': [{
                                'index': 0, 'finish_reason': 'stop', 'delta': {},
                            }]}),
                            (None, '[DONE]'),
                        ])
                    else:
                        self._send(200, 'application/json', {
                            **chunk, 'object': 'chat.completion',
                            'choices': [{
                                'index': 0, 'finish_reason': 'stop',
                                'message': {'role': 'assistant', 'content': 'Wire Title'},
                            }],
                            'usage': {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5},
                        })

            def _send(self, status, content_type, payload):
                if content_type == 'text/event-stream':
                    data = b''.join(
                        (f'event: {event}\n' if event else '').encode()
                        + b'data: ' + (item if isinstance(item, str) else json.dumps(item)).encode()
                        + b'\n\n'
                        for event, item in payload
                    )
                else:
                    data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return 'http://127.0.0.1:%d' % self.server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def real_agent_wire(monkeypatch, tmp_path):
    """The installed Agent, a loopback provider and an isolated Hermes home.

    Nothing in the Agent's resolver or call_llm() is patched. CI installs no
    Agent, so these tests skip there.
    """
    try:
        aux = importlib.import_module('agent.auxiliary_client')
        importlib.import_module('anthropic')
    except Exception as exc:
        pytest.skip(f'Hermes Agent runtime is unavailable: {exc}')
    if not getattr(aux, '__file__', None) or not all(
        hasattr(aux, name)
        for name in (
            'call_llm', '_resolve_auto_route', '_reset_aux_unhealthy_cache',
            'shutdown_cached_clients',
        )
    ):
        pytest.skip('The installed Agent has no automatic title resolver')

    for name in (
        'OPENAI_API_KEY', 'OPENAI_BASE_URL', 'ANTHROPIC_API_KEY', 'OPENROUTER_API_KEY',
        'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy',
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    home = tmp_path / 'hermes'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_BASE_HOME', str(home))
    monkeypatch.setenv('HERMES_CONFIG_PATH', str(home / 'config.yaml'))
    import api.profiles as profiles_api
    monkeypatch.setattr(profiles_api, '_DEFAULT_HERMES_HOME', home)

    def reset_agent_state():
        aux._reset_aux_unhealthy_cache()
        aux.shutdown_cached_clients()

    reset_agent_state()
    wire = _LoopbackProvider()

    def write_config(config, at=home):
        import yaml

        at.mkdir(parents=True, exist_ok=True)
        (at / 'config.yaml').write_text(yaml.safe_dump(config), encoding='utf-8')

    try:
        yield SimpleNamespace(aux=aux, wire=wire, home=home, write_config=write_config)
    finally:
        wire.close()
        reset_agent_state()


def _sent_key(request):
    """The credential a recorded request carried, whichever header its wire uses."""
    return request['x_api_key'] or request['authorization'].removeprefix('Bearer ')


class TestRealAgentTitleRouteOverHttp:
    """The 2026-10-31 re-gate, through the installed Agent and real HTTP."""

    @staticmethod
    def _main_route(url, api_key='main-key'):
        return {
            'provider': 'custom', 'default': 'main-model', 'base_url': url,
            'api_key': api_key, 'api_mode': 'chat_completions',
        }

    @pytest.mark.parametrize(('task_overrides', 'expected_path', 'expected_key'), (
        ({}, '/route/v1/chat/completions', 'main-key'),
        ({'api_key': 'task-key'}, '/route/v1/chat/completions', 'task-key'),
        ({'api_mode': 'anthropic_messages'}, '/route/v1/messages', 'main-key'),
        (
            {'api_key': 'task-key', 'api_mode': 'anthropic_messages'},
            '/route/v1/messages', 'task-key',
        ),
    ))
    def test_automatic_main_route_carries_title_task_key_and_transport(
        self, real_agent_wire, task_overrides, expected_path, expected_key,
    ):
        wire = real_agent_wire.wire
        real_agent_wire.write_config({
            'model': self._main_route(wire.url + '/route/v1'),
            'auxiliary': {'title_generation': {
                'provider': 'auto', 'model': 'title-model', **task_overrides,
            }},
        })

        assert generate_title_raw_via_aux('question', 'answer') == ('Wire Title', 'llm_aux')

        assert [(r['path'], _sent_key(r), r['model']) for r in wire.requests] == [
            (expected_path, expected_key, 'title-model'),
        ]

    def test_agent_selected_fast_title_model_reaches_the_wire(self, real_agent_wire):
        """Automatic routing leaves the model to the Agent's prefer_fast_model choice."""
        aux = real_agent_wire.aux
        wire = real_agent_wire.wire
        real_agent_wire.write_config({
            'model': self._main_route(wire.url + '/route/v1'),
            'auxiliary': {'title_generation': {
                'provider': 'auto', 'model': '', 'prefer_fast_model': True,
            }},
        })
        catalog = aux._get_aux_model_for_provider

        def provider_catalog(provider, *, prefer_fast=False):
            # Only the provider's model catalog is stubbed: a custom endpoint
            # has none, and the real one would need the network.
            return 'fast-model' if prefer_fast and provider == 'custom' else catalog(provider)

        with patch.object(aux, '_get_aux_model_for_provider', side_effect=provider_catalog):
            assert generate_title_raw_via_aux('question', 'answer') == ('Wire Title', 'llm_aux')

        assert [(r['path'], _sent_key(r), r['model']) for r in wire.requests] == [
            ('/route/v1/chat/completions', 'main-key', 'fast-model'),
        ]

    @pytest.mark.parametrize('status', (401, 402))
    @pytest.mark.parametrize(('task_overrides', 'primary_path', 'primary_key'), (
        ({}, '/primary/v1/chat/completions', 'main-key'),
        (
            {'api_key': 'task-key', 'api_mode': 'anthropic_messages'},
            '/primary/v1/messages', 'task-key',
        ),
    ))
    def test_primary_http_failure_reaches_fallback_on_its_own_route(
        self, real_agent_wire, status, task_overrides, primary_path, primary_key,
    ):
        wire = real_agent_wire.wire
        wire.fail['/primary/'] = status
        real_agent_wire.write_config({
            'model': self._main_route(wire.url + '/primary/v1'),
            'fallback_providers': [{
                'provider': 'custom', 'model': 'fallback-model',
                'base_url': wire.url + '/fallback/v1', 'api_key': 'fallback-key',
            }],
            'auxiliary': {'title_generation': {'provider': 'auto', **task_overrides}},
        })

        assert generate_title_raw_via_aux('question', 'answer') == ('Wire Title', 'llm_aux')

        sent = [(r['path'], _sent_key(r), r['model']) for r in wire.requests]
        primary = [r for r in sent if r[0].startswith('/primary/')]
        assert sent[0] == (primary_path, primary_key, 'main-model')
        assert set(primary) == {sent[0]}
        # The fallback answers on its own endpoint, key and transport, even
        # with the primary's title-task overrides present.
        assert [r for r in sent if r not in primary] == [
            ('/fallback/v1/chat/completions', 'fallback-key', 'fallback-model'),
        ]

    @pytest.mark.parametrize('first_status', (None, 401, 402))
    def test_unavailable_main_first_fallback_failure_reaches_the_second(
        self, real_agent_wire, monkeypatch, first_status,
    ):
        """A fallback that preflight selects keeps the Agent's HTTP-failure recovery."""
        wire = real_agent_wire.wire
        monkeypatch.delenv('DEEPSEEK_API_KEY', raising=False)
        monkeypatch.setenv('DEEPSEEK_BASE_URL', wire.url + '/deepseek/v1')
        if first_status:
            wire.fail['/first/'] = first_status
        real_agent_wire.write_config({
            # A main provider with no key: the Agent's preflight selects the
            # first configured fallback.
            'model': {'provider': 'deepseek', 'default': 'deepseek-chat'},
            'fallback_providers': [
                {
                    'provider': 'custom', 'model': 'first-model',
                    'base_url': wire.url + '/first/v1', 'api_key': 'first-key',
                },
                {
                    'provider': 'custom', 'model': 'second-model',
                    'base_url': wire.url + '/second/v1', 'api_key': 'second-key',
                },
            ],
            'auxiliary': {'title_generation': {'provider': 'auto'}},
        })

        assert generate_title_raw_via_aux('question', 'answer') == ('Wire Title', 'llm_aux')

        sent = [(r['path'], _sent_key(r), r['model']) for r in wire.requests]
        first = ('/first/v1/chat/completions', 'first-key', 'first-model')
        second = ('/second/v1/chat/completions', 'second-key', 'second-model')
        if first_status is None:
            # Healthy-first control: the first fallback answers, alone.
            assert sent == [first]
            return
        assert sent[0] == first
        assert set(r for r in sent if r[0].startswith('/first/')) == {first}
        assert [r for r in sent if not r[0].startswith('/first/')] == [second]

    @pytest.mark.parametrize(('config', 'task_overrides', 'expected'), (
        (
            # A named fallback's own endpoint and transport overrides win over
            # the registered provider's defaults.
            lambda url: {
                'custom_providers': [{
                    'name': 'relay', 'base_url': url + '/default/v1',
                    'api_key': 'default-key',
                }],
                'fallback_providers': [{
                    'provider': 'custom:relay', 'model': 'fallback-model',
                    'base_url': url + '/override/v1', 'api_key': 'fallback-key',
                    'api_mode': 'anthropic_messages',
                }],
            },
            {},
            ('/override/v1/messages', 'fallback-key', 'fallback-model'),
        ),
        (
            # The same with only an endpoint override.
            lambda url: {
                'custom_providers': [{
                    'name': 'relay', 'base_url': url + '/default/v1',
                    'api_key': 'default-key',
                }],
                'fallback_providers': [{
                    'provider': 'custom:relay', 'model': 'fallback-model',
                    'base_url': url + '/override/v1', 'api_key': 'fallback-key',
                }],
            },
            {},
            ('/override/v1/chat/completions', 'fallback-key', 'fallback-model'),
        ),
        (
            # The title task's key and transport belong to its primary route,
            # never to the fallback that preflight selects.
            lambda url: {'fallback_providers': [{
                'provider': 'custom', 'model': 'fallback-model',
                'base_url': url + '/fallback/v1', 'api_key': 'fallback-key',
            }]},
            {'api_key': 'primary-task-key', 'api_mode': 'anthropic_messages'},
            ('/fallback/v1/chat/completions', 'fallback-key', 'fallback-model'),
        ),
    ))
    def test_preflight_selected_fallback_keeps_its_own_route(
        self, real_agent_wire, config, task_overrides, expected,
    ):
        wire = real_agent_wire.wire
        real_agent_wire.write_config({
            'model': {'provider': 'custom:unavailable', 'default': 'dead-model'},
            **config(wire.url),
            'auxiliary': {'title_generation': {'provider': 'auto', **task_overrides}},
        })

        assert generate_title_raw_via_aux('question', 'answer') == ('Wire Title', 'llm_aux')

        assert [(r['path'], _sent_key(r), r['model']) for r in wire.requests] == [expected]

    @pytest.mark.parametrize(('title_model', 'fallback_model', 'expected_model'), (
        ('', 'fallback-model', 'fallback-model'),
        ('title-model', 'fallback-model', 'title-model'),
        ('vendor/title-model', 'fallback-model', 'fallback-model'),
        ('vendor/title-model', 'vendor/fallback-model', 'vendor/title-model'),
    ))
    def test_selected_fallback_gets_the_model_the_agents_own_title_call_sends(
        self, real_agent_wire, monkeypatch, title_model, fallback_model, expected_model,
    ):
        """WebUI and the Agent's own title call send one model to a selected fallback."""
        aux = real_agent_wire.aux
        wire = real_agent_wire.wire
        monkeypatch.delenv('DEEPSEEK_API_KEY', raising=False)
        # Should a key reach the Agent some other way, its request lands here.
        monkeypatch.setenv('DEEPSEEK_BASE_URL', wire.url + '/deepseek/v1')
        real_agent_wire.write_config({
            # A main provider with no key: the Agent's resolver selects the fallback.
            'model': {'provider': 'deepseek', 'default': 'deepseek-chat'},
            'fallback_providers': [{
                'provider': 'custom', 'model': fallback_model,
                'base_url': wire.url + '/fallback/v1', 'api_key': 'fallback-key',
            }],
            'auxiliary': {'title_generation': {'provider': 'auto', 'model': title_model}},
        })

        # The Agent's own title request (agent/title_generator.py) names only the task.
        aux.call_llm(
            task='title_generation', messages=[{'role': 'user', 'content': 'question'}],
            max_tokens=32, main_runtime={'provider': 'deepseek', 'model': 'deepseek-chat'},
        )
        agent_sent = [(r['path'], _sent_key(r), r['model']) for r in wire.requests]
        wire.requests.clear()
        aux._reset_aux_unhealthy_cache()
        aux.shutdown_cached_clients()

        assert generate_title_raw_via_aux('question', 'answer') == ('Wire Title', 'llm_aux')

        webui_sent = [(r['path'], _sent_key(r), r['model']) for r in wire.requests]
        assert agent_sent == [('/fallback/v1/chat/completions', 'fallback-key', expected_model)]
        assert webui_sent == agent_sent

    @pytest.mark.parametrize(('task_overrides', 'expected_path', 'expected_key'), (
        ({}, '/profile/v1/chat/completions', 'profile-key'),
        (
            {'api_key': 'profile-task-key', 'api_mode': 'anthropic_messages'},
            '/profile/v1/messages', 'profile-task-key',
        ),
    ))
    def test_named_profile_background_title_keeps_its_own_route(
        self, real_agent_wire, task_overrides, expected_path, expected_key,
    ):
        from api.profiles import profile_env_for_background_worker

        wire = real_agent_wire.wire
        real_agent_wire.write_config({
            'model': self._main_route(wire.url + '/root/v1', api_key='root-key'),
            'auxiliary': {'title_generation': {'provider': 'auto', 'api_key': 'root-task-key'}},
        })
        real_agent_wire.write_config({
            'model': self._main_route(wire.url + '/profile/v1', api_key='profile-key'),
            'auxiliary': {'title_generation': {'provider': 'auto', **task_overrides}},
        }, at=real_agent_wire.home / 'profiles' / 'named')

        with profile_env_for_background_worker('named', 'background title'):
            assert generate_title_raw_via_aux('question', 'answer') == ('Wire Title', 'llm_aux')

        assert [(r['path'], _sent_key(r), r['model']) for r in wire.requests] == [
            (expected_path, expected_key, 'main-model'),
        ]

    @staticmethod
    def _loopback_only(monkeypatch, aux, wire):
        """Send OpenRouter's built-in endpoint to the loopback and refuse any other host."""
        import socket

        monkeypatch.setattr(aux, 'OPENROUTER_BASE_URL', wire.url + '/openrouter/v1')
        resolve = socket.getaddrinfo

        def loopback_only(host, *args, **kwargs):
            if host not in ('127.0.0.1', 'localhost'):
                raise OSError(f'refused a request to {host}')
            return resolve(host, *args, **kwargs)

        monkeypatch.setattr(socket, 'getaddrinfo', loopback_only)

    @pytest.mark.parametrize(('provider', 'model', 'expected'), (
        # A concrete configured provider keeps its endpoint and key; the
        # picker hint names only the model, parsed with the shared grammar.
        (
            'custom:private', '@openrouter:vendor/title-model:free',
            ('/private/v1/chat/completions', 'title-task-key', 'vendor/title-model:free'),
        ),
        (
            'custom:private', '@custom:private:title-model',
            ('/private/v1/chat/completions', 'title-task-key', 'title-model'),
        ),
        # An implicit provider still takes the picker's.
        (
            'auto', '@openrouter:vendor/title-model:free',
            ('/openrouter/v1/chat/completions', 'title-task-key', 'vendor/title-model:free'),
        ),
    ))
    def test_picker_title_model_keeps_a_concrete_configured_provider(
        self, real_agent_wire, monkeypatch, provider, model, expected,
    ):
        wire = real_agent_wire.wire
        self._loopback_only(monkeypatch, real_agent_wire.aux, wire)
        real_agent_wire.write_config({
            'model': self._main_route(wire.url + '/main/v1'),
            'custom_providers': [{
                'name': 'private', 'base_url': wire.url + '/private/v1',
                'api_key': 'custom-key',
            }],
            'auxiliary': {'title_generation': {
                'provider': provider, 'model': model, 'api_key': 'title-task-key',
            }},
        })

        assert generate_title_raw_via_aux('question', 'answer') == ('Wire Title', 'llm_aux')

        assert [(r['path'], _sent_key(r), r['model']) for r in wire.requests] == [expected]

    @pytest.mark.parametrize(('provider', 'model', 'expected'), (
        # An ambiguous configured provider is refused whatever the hint names.
        ('openai', '@custom:private:title-model', None),
        # A hint's ambiguous name does not refuse a concrete provider's route.
        (
            'custom:private', '@openai:title-model',
            ('/private/v1/chat/completions', 'title-task-key', 'title-model'),
        ),
        # An implicit provider is judged on the hint's name.
        ('auto', '@openai:title-model', None),
    ))
    def test_provider_name_ambiguity_is_judged_on_the_routed_provider(
        self, real_agent_wire, monkeypatch, provider, model, expected,
    ):
        wire = real_agent_wire.wire
        self._loopback_only(monkeypatch, real_agent_wire.aux, wire)
        real_agent_wire.write_config({
            'model': self._main_route(wire.url + '/main/v1'),
            # Two records claim the built-in name openai (#8690).
            'providers': {
                'custom:openai': {'base_url': wire.url + '/named/v1', 'api_key': 'named-key'},
                'openai': {'base_url': wire.url + '/openai/v1', 'api_key': 'openai-key'},
            },
            'custom_providers': [{
                'name': 'private', 'base_url': wire.url + '/private/v1',
                'api_key': 'custom-key',
            }],
            'auxiliary': {'title_generation': {
                'provider': provider, 'model': model, 'api_key': 'title-task-key',
            }},
        })

        result = generate_title_raw_via_aux('question', 'answer')

        sent = [(r['path'], _sent_key(r), r['model']) for r in wire.requests]
        if expected is None:
            assert (result, sent) == ((None, 'provider_name_ambiguous_aux'), [])
        else:
            assert (result, sent) == (('Wire Title', 'llm_aux'), [expected])



class TestStrictHostWithAFinalDotOnTheWire:
    """A strict host spelled with a final dot is the same host to the Agent.

    The Agent reads ``api.openai.com.`` as ``api.openai.com`` (``_hostname_of()``)
    and would project a requested reasoning-off as top-level
    ``reasoning_effort: "none"`` on these custom routes. Only the SDK's create
    call is answered here; nothing in the Agent is patched.
    """

    @pytest.mark.parametrize(('model', 'base_url'), (
        ('gpt-5-mini', 'https://api.openai.com./v1'),
        ('anthropic/claude-sonnet-4.6', 'https://openrouter.ai./api/v1'),
    ))
    def test_no_reasoning_control_reaches_the_sdk(self, real_agent_wire, monkeypatch, model, base_url):
        from openai.resources.chat.completions import Completions
        from openai.types.chat import ChatCompletion

        sent = []

        def create(_self, *args, **kwargs):
            sent.append(kwargs)
            return ChatCompletion.model_validate({
                'id': 'title', 'object': 'chat.completion', 'created': 0, 'model': model,
                'choices': [{'index': 0, 'finish_reason': 'stop',
                             'message': {'role': 'assistant', 'content': 'Wire Title'}}],
            })

        monkeypatch.setattr(Completions, 'create', create)
        real_agent_wire.write_config({'auxiliary': {'title_generation': {
            'provider': 'custom', 'model': model, 'base_url': base_url, 'api_key': 'title-key',
        }}})

        assert generate_title_raw_via_aux('question', 'answer') == ('Wire Title', 'llm_aux')
        assert len(sent) == 1
        fields = ('reasoning', 'reasoning_effort', 'think', 'thinking', 'enable_thinking')
        body = sent[0].get('extra_body') or {}
        assert [f for f in fields if f in sent[0] or f in body] == []
