"""POST /api/chat (``_handle_chat_sync``) resolves its model route, runtime key and
connection bundle inside the session profile's scope.

Each test drives the real handler with real config, profile-home and provider
resolution, and captures the kwargs handed to ``construct_profile_scoped_agent``
(no Agent is built and nothing reaches the network).
"""
from __future__ import annotations

import importlib.util
import os
import uuid

import pytest

_KEY_ENV = "ACME_SHARED_KEY"
_ROOT_URL = "https://root.acme.invalid/v1"
_N1_URL = "https://n1.acme.invalid/v1"
_N2_URL = "https://n2.acme.invalid/v1"


def _provider_config(base_url: str, credential_line: str) -> str:
    return (
        "model:\n"
        "  default: acme-model\n"
        "  provider: custom:acme\n"
        "providers:\n"
        "  acme:\n"
        f"    base_url: {base_url}\n"
        f"    {credential_line}\n"
        "    default_model: acme-model\n"
    )


class _AgentConstructionReached(Exception):
    pass


class _UnusedAgent:
    def __init__(self, **_kwargs):
        raise AssertionError("the agent class is not constructed in this test")


def _has_agent() -> bool:
    try:
        return (
            importlib.util.find_spec("hermes_cli.runtime_provider") is not None
            and importlib.util.find_spec("hermes_constants") is not None
        )
    except (ImportError, ValueError):
        return False


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """Root home plus named profiles n1 and n2; every home declares ``providers.acme``."""
    from api import config, profiles

    # Import first: importing the Agent (via api.streaming) loads the then-current
    # home's .env into the process env, which the tests below arrange themselves.
    import api.streaming  # noqa: F401

    if _has_agent():
        import hermes_cli.runtime_provider  # noqa: F401

    root = tmp_path / "hermes-root"
    n1 = root / "profiles" / "n1"
    n2 = root / "profiles" / "n2"
    for home in (root, n1, n2):
        home.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text(_provider_config(_ROOT_URL, f"key_env: {_KEY_ENV}"), encoding="utf-8")
    (root / ".env").write_text(f"{_KEY_ENV}=root-dotenv-key\n", encoding="utf-8")
    (n1 / "config.yaml").write_text(_provider_config(_N1_URL, f"key_env: {_KEY_ENV}"), encoding="utf-8")
    (n1 / ".env").write_text(f"{_KEY_ENV}=n1-dotenv-key\n", encoding="utf-8")
    (n2 / "config.yaml").write_text(_provider_config(_N2_URL, f"key_env: {_KEY_ENV}"), encoding="utf-8")
    (n2 / ".env").write_text(f"{_KEY_ENV}=n2-dotenv-key\n", encoding="utf-8")

    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root)
    monkeypatch.setattr(profiles, "_active_profile", "default")
    monkeypatch.setattr(profiles, "_INITIAL_PROCESS_ENV", {_KEY_ENV: "launcher-key"})
    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.delenv("CUSTOM_ACME_API_KEY", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(root))
    profiles.clear_request_profile()
    config._clear_thread_env()
    config._thread_ctx.block_process_env_fallback = False
    yield {"root": root, "n1": n1, "n2": n2}
    profiles.clear_request_profile()
    config._clear_thread_env()
    config._thread_ctx.block_process_env_fallback = False


def _prime_config_cache(profile_name: str) -> None:
    """Load the shared config cache for *profile_name*, as another request would."""
    from api import config, profiles

    profiles.set_request_profile(profile_name)
    try:
        config.get_config()
    finally:
        profiles.clear_request_profile()


def _drive_sync_chat(
    monkeypatch, tmp_path, profile, request_profile=None,
    model="@custom:acme:acme-model", model_provider="custom:acme",
):
    """Run ``_handle_chat_sync`` for a session on *profile*; return the agent kwargs.

    *request_profile* is the request thread's profile (``server.py`` sets it from the
    client's profile cookie); it must be the same after the handler returns.
    """
    from api import profiles
    import api.models as models
    import api.routes as routes

    state_dir = tmp_path / "state"
    session_dir = state_dir / "sessions"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(routes, "get_session", models.get_session)
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda value, **_kw: tmp_path)
    monkeypatch.setattr(routes, "_resolve_cli_toolsets", lambda: [])
    monkeypatch.setattr(routes, "_agent_runtime_barrier_response", lambda **_kw: None)
    # The session's stored model state is used as is; this file covers the route.
    monkeypatch.setattr(routes, "_read_profile_model_config", lambda *_a, **_kw: (None, None, None))
    monkeypatch.setattr(
        routes, "_resolve_compatible_session_model_state", lambda model, provider, **_kw: (model, provider)
    )
    monkeypatch.setattr(routes, "require_ai_agent_class", lambda: _UnusedAgent)

    captured = {}

    def _capture(_agent_cls, agent_kwargs, **_kw):
        captured.update(agent_kwargs)
        raise _AgentConstructionReached()

    monkeypatch.setattr(routes, "construct_profile_scoped_agent", _capture)
    responses = []
    monkeypatch.setattr(routes, "j", lambda _h, payload, **kw: responses.append((payload, kw.get("status", 200))))

    session = models.Session(
        # A fresh id per call: the session store caches loaded sessions by id.
        session_id=f"syncroute{profile}{uuid.uuid4().hex[:8]}",
        workspace=str(tmp_path),
        messages=[],
        context_messages=[],
        model=model,
        model_provider=model_provider,
        profile=profile,
    )
    session.save(touch_updated_at=False)

    if request_profile is not None:
        profiles.set_request_profile(request_profile)
    try:
        routes._handle_chat_sync(
            object(), {"session_id": session.session_id, "message": "hello", "workspace": str(tmp_path)}
        )
    except _AgentConstructionReached:
        pass
    finally:
        after = getattr(profiles._tls, "profile", None)
        profiles.clear_request_profile()
    assert after == request_profile
    assert captured, f"the agent was not constructed; responses: {responses!r}"
    return captured


def test_named_profile_key_env_resolves_from_the_profile_env(homes, monkeypatch, tmp_path):
    from api import config

    monkeypatch.setenv(_KEY_ENV, "server-process-key")

    captured = _drive_sync_chat(monkeypatch, tmp_path, "n1", request_profile="n1")

    assert captured["base_url"] == _N1_URL
    assert captured["api_key"] == "n1-dotenv-key"
    # Thread-local only: the process env and the request thread are left as found.
    assert os.environ[_KEY_ENV] == "server-process-key"
    assert os.environ["HERMES_HOME"] == str(homes["root"])
    assert not getattr(config._thread_ctx, "env", {})
    assert config._thread_ctx.block_process_env_fallback is False


def test_root_profile_key_env_resolves_from_the_root_env(homes, monkeypatch, tmp_path):
    # The process env holds another profile's value (a process-wide switch or a
    # concurrent turn's mirror); the root session reads the launcher snapshot
    # with the root .env over it, as the streaming path does.
    monkeypatch.setenv(_KEY_ENV, "foreign-process-key")

    captured = _drive_sync_chat(monkeypatch, tmp_path, "default")

    assert captured["base_url"] == _ROOT_URL
    assert captured["api_key"] == "root-dotenv-key"
    assert os.environ[_KEY_ENV] == "foreign-process-key"


@pytest.mark.skipif(not _has_agent(), reason="needs the Hermes Agent runtime provider")
def test_route_ignores_another_profiles_home_in_the_process_env(homes, monkeypatch, tmp_path):
    # n2 declares the same endpoint as n1 with its own credential. A concurrent
    # streaming turn for n2 has mirrored its home into os.environ for this turn.
    (homes["n2"] / "config.yaml").write_text(
        _provider_config(_N1_URL, "api_key: n2-config-key"), encoding="utf-8"
    )
    monkeypatch.delenv(_KEY_ENV, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(homes["n2"]))

    captured = _drive_sync_chat(monkeypatch, tmp_path, "n1", request_profile="n1")

    assert captured["base_url"] == _N1_URL
    assert captured["api_key"] == "n1-dotenv-key"
    assert os.environ["HERMES_HOME"] == str(homes["n2"])


def test_route_uses_the_session_profile_config_after_another_profile_loaded(homes, monkeypatch, tmp_path):
    monkeypatch.delenv(_KEY_ENV, raising=False)
    (homes["n2"] / "config.yaml").write_text(
        _provider_config(_N2_URL, "api_key: n2-config-key"), encoding="utf-8"
    )
    # The request comes from a client on profile n2 (its cookie), so the shared
    # config cache holds n2's config when the n1 session's turn starts.
    _prime_config_cache("n2")

    captured = _drive_sync_chat(monkeypatch, tmp_path, "n1", request_profile="n2")

    assert captured["base_url"] == _N1_URL
    assert captured["api_key"] == "n1-dotenv-key"


_KNOWN_VALUES = {
    "n1-openrouter-key": "n1 .env",
    "server-openrouter-key": "server process env",
    "n1-literal-key": "n1 config",
    "n2-literal-key": "n2 config",
}


def _source(value) -> str:
    """Name where a captured credential came from without echoing an unknown value."""
    return _KNOWN_VALUES.get(value, "unset" if not value else "another source")


@pytest.mark.skipif(not _has_agent(), reason="needs the Hermes Agent runtime provider")
def test_named_profile_builtin_provider_key_comes_from_the_profile_env(homes, monkeypatch, tmp_path):
    # A built-in provider's key is read by the Agent's runtime resolver, not by a
    # config ${VAR}; the profile's own .env must win over the server process env.
    (homes["n1"] / "config.yaml").write_text(
        "model:\n  default: openai/gpt-4o-mini\n  provider: openrouter\n", encoding="utf-8"
    )
    (homes["n1"] / ".env").write_text("OPENROUTER_API_KEY=n1-openrouter-key\n", encoding="utf-8")
    monkeypatch.setenv("OPENROUTER_API_KEY", "server-openrouter-key")
    monkeypatch.delenv("OPENROUTER_BASE_URL", raising=False)

    captured = _drive_sync_chat(
        monkeypatch, tmp_path, "n1", request_profile="n1",
        model="openai/gpt-4o-mini", model_provider="openrouter",
    )

    assert captured["provider"] == "openrouter"
    assert _source(captured.get("api_key")) == "n1 .env"
    assert os.environ["OPENROUTER_API_KEY"] == "server-openrouter-key"


@pytest.mark.skipif(not _has_agent(), reason="needs the Hermes Agent runtime provider")
def test_builtin_provider_key_comes_from_the_profile_env_when_the_home_is_not_held(
    homes, monkeypatch, tmp_path,
):
    # When the turn cannot hold the profile home (the agent then runs without
    # memory), the route still reads the profile's own secrets.
    import contextlib

    import api.routes as routes

    @contextlib.contextmanager
    def _home_not_held(_profile_home):
        yield "the profile home cannot be held"

    monkeypatch.setattr(routes, "profile_home_turn_scope", _home_not_held)
    (homes["n1"] / "config.yaml").write_text(
        "model:\n  default: openai/gpt-4o-mini\n  provider: openrouter\n", encoding="utf-8"
    )
    (homes["n1"] / ".env").write_text("OPENROUTER_API_KEY=n1-openrouter-key\n", encoding="utf-8")
    monkeypatch.setenv("OPENROUTER_API_KEY", "server-openrouter-key")
    monkeypatch.delenv("OPENROUTER_BASE_URL", raising=False)

    captured = _drive_sync_chat(
        monkeypatch, tmp_path, "n1", request_profile="n1",
        model="openai/gpt-4o-mini", model_provider="openrouter",
    )

    assert captured["provider"] == "openrouter"
    assert _source(captured.get("api_key")) == "n1 .env"


def test_configured_endpoint_comes_from_the_session_profile_config(homes, monkeypatch, tmp_path):
    # A single configured endpoint (model.base_url) is read from the shared config
    # cache; another client's profile loaded it last.
    (homes["n1"] / "config.yaml").write_text(
        "model:\n  default: m1\n  provider: custom\n"
        f"  base_url: {_N1_URL}\n  api_key: n1-literal-key\n",
        encoding="utf-8",
    )
    (homes["n2"] / "config.yaml").write_text(
        "model:\n  default: m1\n  provider: custom\n"
        f"  base_url: {_N2_URL}\n  api_key: n2-literal-key\n",
        encoding="utf-8",
    )
    _prime_config_cache("n2")

    captured = _drive_sync_chat(
        monkeypatch, tmp_path, "n1", request_profile="n2", model="m1", model_provider="custom",
    )

    assert captured["base_url"] == _N1_URL
    if _has_agent():
        # The Agent's resolver supplies the configured key; WebUI alone does not read it.
        assert _source(captured.get("api_key")) == "n1 config"
