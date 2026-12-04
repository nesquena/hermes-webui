"""#9255 gate (2026-12-02): sibling enablement follows the owning-profile authority
that runtime resolution reads, even when no Agent secret scope is bound.

The 2026-11-22 repair judged a templated ``enabled`` flag through
:func:`api.config._agent_expanded_text`, which returns ``None`` when
``agent.secret_scope.current_secret_scope()`` is None — a live path: the chat
route's bundle resolution for the root profile (or with no profile name). The
flag then stayed literal, the sibling counted as a claimant, and a valid
exact-key route was refused with ``AmbiguousCustomProviderError``. That is the
provider-availability regression the Gate reproduced on 2026-12-02.

The runtime resolves this same config through :func:`api.config._thread_local_env_value`
(:func:`api.config._resolve_custom_record_key` reads credentials the same way), and
the Agent's own ``_env_ref_lookup`` falls back to ``os.environ`` when no scope is
bound. The repair reads the flag through that channel when no Agent scope is
available. An unresolved reference still keeps the sibling claiming (fail closed),
and an enabled reference still refuses the collision.

Each availability case drives the four production boundaries the Gate names:
selection, connection resolution, ``streaming._resolve_runtime_connection_bundle``
and ``routes._resolve_agent_connection_bundle``. On frozen master the availability
cases pass (master has no ``#8841`` audit yet); on the pre-repair head they fail
with the ambiguity refusal; after the repair they pass again.
"""

from __future__ import annotations

import copy
import os
import sys
import types

import pytest
import yaml

from api import config, routes, streaming

URL_EXACT = "https://exact-key.invalid/v1"
KEY_EXACT = "synthetic-exact-key"
URL_SIBLING = "https://sibling.invalid/v1"
KEY_SIBLING = "synthetic-sibling-key"
FLAG_ENV = "X_AI_SIBLING_ENABLED"


def _install_unbound_agent_scope(monkeypatch):
    """No Agent profile secret scope is bound -> ``_agent_expanded_text`` -> None.

    This is the production consumer path (root profile / no profile name); the
    installed Agent's module is present but no scope surrounds the request.
    """
    scope = types.ModuleType("agent.secret_scope")
    scope.current_secret_scope = lambda: None
    monkeypatch.setitem(sys.modules, "agent.secret_scope", scope)
    pkg = types.ModuleType("hermes_cli")
    pkg.__path__ = []
    monkeypatch.setitem(sys.modules, "hermes_cli", pkg)
    monkeypatch.setitem(sys.modules, "hermes_cli.config", types.ModuleType("hermes_cli.config"))


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(tmp_path / "profile" / "config.yaml"))
    monkeypatch.setattr(config._thread_ctx, "env", {}, raising=False)
    monkeypatch.setattr(config._thread_ctx, "block_process_env_fallback", False, raising=False)
    _install_unbound_agent_scope(monkeypatch)
    monkeypatch.delenv(FLAG_ENV, raising=False)
    monkeypatch.delenv("CUSTOM_X_AI_API_KEY", raising=False)
    yield


def _doc(flag, *, with_sibling: bool = True):
    data = {
        "model": {"provider": "custom:x_ai", "default": "synthetic-model"},
        "providers": {
            "custom:x_ai": {"base_url": URL_EXACT, "api_key": KEY_EXACT},
        },
    }
    if with_sibling:
        data["providers"]["myproxy"] = {
            "name": "x_ai",
            "base_url": URL_SIBLING,
            "api_key": KEY_SIBLING,
            "enabled": flag,
        }
    return data


def _load_through_webui(monkeypatch, tmp_path, data):
    path = tmp_path / "profile" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    loaded = config._load_yaml_config_file(path)
    monkeypatch.setattr(config, "cfg", loaded)
    monkeypatch.setattr(config, "get_config", lambda: loaded)
    monkeypatch.setattr(config, "get_config_snapshot", lambda: copy.deepcopy(loaded))
    return loaded


def _runtime():
    return {
        "provider": "custom:x_ai",
        "base_url": URL_EXACT,
        "api_key": KEY_EXACT,
        "api_mode": "chat_completions",
        "model": "synthetic-model",
    }


def _assert_route_preserved(monkeypatch, tmp_path, flag):
    """Exact record survives at all four production boundaries."""
    data = _load_through_webui(monkeypatch, tmp_path, _doc(flag))
    pid = "custom:x_ai"
    slug = config._custom_provider_slug_key(pid)

    # 1. selection
    record, _source, _exact, _status = config._select_custom_provider_record(pid, slug, data)
    assert record is not None
    assert record.get("base_url") == URL_EXACT
    assert record.get("api_key") == KEY_EXACT

    # 2. connection resolution
    api_key, base_url = config.resolve_custom_provider_connection(pid)
    assert (api_key, base_url) == (KEY_EXACT, URL_EXACT)

    # 3. streaming runtime-bundle consumer
    bundle = streaming._resolve_runtime_connection_bundle(
        pid, KEY_EXACT, URL_EXACT, _runtime(), custom_provider_lookup=pid,
    )
    final = config.raise_for_custom_provider_route(bundle)
    assert final["base_url"] == URL_EXACT and final["api_key"] == KEY_EXACT

    # 4. routes runtime-bundle consumer
    routes_bundle = routes._resolve_agent_connection_bundle(
        pid, KEY_EXACT, URL_EXACT, _runtime(),
    )
    routes_final = config.raise_for_custom_provider_route(routes_bundle)
    assert routes_final["base_url"] == URL_EXACT and routes_final["api_key"] == KEY_EXACT


def _assert_route_refused(monkeypatch, tmp_path, flag):
    data = _load_through_webui(monkeypatch, tmp_path, _doc(flag))
    pid = "custom:x_ai"
    slug = config._custom_provider_slug_key(pid)
    with pytest.raises(config.AmbiguousCustomProviderError) as exc:
        config._select_custom_provider_record(pid, slug, data)
    assert "'custom:x_ai'" in exc.value.message and "'myproxy'" in exc.value.message
    with pytest.raises(config.AmbiguousCustomProviderError):
        config.resolve_custom_provider_connection(pid)


@pytest.mark.parametrize("flag", [
    "${X_AI_SIBLING_ENABLED}",
    "${env:X_AI_SIBLING_ENABLED}",
    "${env: X_AI_SIBLING_ENABLED}",
], ids=["plain-env", "env-ref", "env-ref-ws"])
def test_disabled_reference_keeps_the_exact_route_without_an_agent_scope(
    monkeypatch, tmp_path, flag
):
    """Availability: the runtime channel resolves the flag to a false word, so the
    sibling the Agent skips is not a claimant and the exact route survives."""
    monkeypatch.setenv(FLAG_ENV, "false")
    _assert_route_preserved(monkeypatch, tmp_path, flag)


def test_literal_false_keeps_the_exact_route_without_an_agent_scope(monkeypatch, tmp_path):
    _assert_route_preserved(monkeypatch, tmp_path, False)


def test_unset_reference_still_refuses_without_an_agent_scope(monkeypatch, tmp_path):
    """Fail-closed protection: an unresolvable reference keeps the sibling
    claiming, so genuine ambiguity is still refused."""
    _assert_route_refused(monkeypatch, tmp_path, "${env:X_AI_SIBLING_ENABLED}")


def test_enabled_reference_still_refuses_without_an_agent_scope(monkeypatch, tmp_path):
    """A sibling that really is enabled is still a claimant: the collision
    refusal is preserved."""
    monkeypatch.setenv(FLAG_ENV, "true")
    _assert_route_refused(monkeypatch, tmp_path, "${env:X_AI_SIBLING_ENABLED}")


def test_thread_local_profile_env_is_the_authority_when_bound(monkeypatch, tmp_path):
    """A request-scoped profile env (thread-local) outranks the process env — the
    same precedence ``_thread_local_env_value`` gives runtime resolution."""
    monkeypatch.setenv(FLAG_ENV, "true")  # process env says enabled...
    monkeypatch.setattr(config._thread_ctx, "env", {FLAG_ENV: "false"}, raising=False)
    monkeypatch.setattr(config._thread_ctx, "block_process_env_fallback", True, raising=False)
    _assert_route_preserved(monkeypatch, tmp_path, "${env:X_AI_SIBLING_ENABLED}")


def test_blocked_process_fallback_keeps_the_reference_unresolved(monkeypatch, tmp_path):
    """Named-profile isolation: with the process fallback blocked and no
    thread-local value, the reference stays unresolved and the record keeps
    claiming (fail closed)."""
    monkeypatch.setenv(FLAG_ENV, "false")
    monkeypatch.setattr(config._thread_ctx, "block_process_env_fallback", True, raising=False)
    _assert_route_refused(monkeypatch, tmp_path, "${env:X_AI_SIBLING_ENABLED}")