"""Each chat's terminal runs with its own profile's settings, also while chats overlap.

A chat turn mirrors its profile's ``terminal.*`` settings into ``os.environ``
for code that reads the process environment. The Agent's terminal tool and
``execute_code`` read ``TERMINAL_*`` through its terminal policy, which falls
back to ``os.environ`` when none is bound. Each turn now binds its own policy.

The unit tests use a stand-in for the Agent module and run without an Agent.
The ``real_`` tests drive ``_run_agent_streaming`` and the sync chat route with
the installed Agent's own policy builder and ``terminal_env()``, and skip when
the Agent is not installed.
"""

from __future__ import annotations

import importlib
import json
import itertools
import os
import queue
import sys
import threading
import types
from pathlib import Path

import pytest

from api import profiles, streaming


# --- Unit: the server's own values -------------------------------------------------


def test_server_values_are_the_launchers_then_the_server_profiles(tmp_path, monkeypatch):
    home = _profile_home(
        tmp_path, "server",
        config="terminal:\n  backend: docker\n  timeout: 60\n",
        dotenv="TERMINAL_TIMEOUT=90\nTERMINAL_CWD=/from-env\n",
    )
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: home)
    monkeypatch.setattr(profiles, "operator_env", lambda: {
        "TERMINAL_ENV": "ssh", "TERMINAL_SSH_HOST": "h", "OTHER": "x", "TERMINAL_EMPTY": "",
    })
    # Another chat's values in os.environ are not the server's.
    monkeypatch.setenv("TERMINAL_ENV", "modal")
    monkeypatch.setenv("TERMINAL_CWD", "/another-chat")

    assert profiles.server_terminal_env() == {
        "TERMINAL_ENV": "docker",  # the server profile's config.yaml over the launcher
        "TERMINAL_TIMEOUT": "60",  # its config.yaml over its .env, as at startup
        "TERMINAL_CWD": "/from-env",  # its .env (not the other chat's value in os.environ)
        "TERMINAL_SSH_HOST": "h",  # the launcher's, nothing else sets it
    }


def test_server_values_follow_a_process_wide_profile_switch(tmp_path, monkeypatch):
    root = _profile_home(tmp_path, "root", config="terminal:\n  backend: docker\n")
    other = _profile_home(tmp_path, "other", config="terminal:\n  backend: modal\n")
    active = {"home": root}
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: active["home"])
    monkeypatch.setattr(profiles, "operator_env", lambda: {})
    assert profiles.server_terminal_env() == {"TERMINAL_ENV": "docker"}
    active["home"] = other
    assert profiles.server_terminal_env() == {"TERMINAL_ENV": "modal"}


def test_the_server_profile_is_not_the_requests_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", tmp_path)
    monkeypatch.setattr(profiles, "_is_isolated_profile_mode", lambda: False)
    work = tmp_path / "profiles" / "work"
    work.mkdir(parents=True)
    monkeypatch.setattr(profiles, "_active_profile", "default")
    profiles.set_request_profile("work")
    try:
        assert profiles.get_active_hermes_home() == work
        assert profiles._server_profile_home() == tmp_path
    finally:
        profiles.clear_request_profile()
    monkeypatch.setattr(profiles, "_active_profile", "work")
    assert profiles._server_profile_home() == work


def test_the_profile_the_server_runs_as_applies_config_over_env(tmp_path, monkeypatch):
    # Measured on master, for the default profile and for a server started as a named one.
    mod = pytest.importorskip("terminal_backends.terminal_scope")
    home = _profile_home(
        tmp_path, "work", config="terminal:\n  backend: docker\n  timeout: 60\n",
        dotenv="TERMINAL_ENV=local\nTERMINAL_TIMEOUT=90\n")
    managed = _profile_home(tmp_path, "managed", config="terminal:\n  timeout: 30\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(profiles, "operator_env", lambda: {})

    def seen(server_home):
        monkeypatch.setattr(profiles, "_server_profile_home", lambda: server_home)
        values = profiles.turn_terminal_env(home, {}, mod.prepare_profile_terminal_scope(home, env_overlay={}))
        return values["TERMINAL_ENV"], values["TERMINAL_TIMEOUT"]

    assert seen(home) == ("docker", "30")
    assert seen(tmp_path) == ("local", "90")


def test_the_administrators_container_variables_add_to_the_profiles(tmp_path, monkeypatch):
    mod = pytest.importorskip("terminal_backends.terminal_scope")
    home = _profile_home(tmp_path, "server", config="terminal:\n  docker_env:\n    A: '1'\n")
    managed = _profile_home(tmp_path, "managed", config="terminal:\n  docker_env:\n    B: '2'\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: home)
    values = profiles.turn_terminal_env(home, {}, mod.prepare_profile_terminal_scope(home, env_overlay={}))
    assert json.loads(values["TERMINAL_DOCKER_ENV"]) == {"A": "1", "B": "2"}


def test_server_values_include_what_only_the_agent_reads(tmp_path, monkeypatch):
    env_loader = pytest.importorskip("hermes_cli.env_loader")
    pytest.importorskip("hermes_cli.terminal_env")
    home = _profile_home(
        tmp_path, "server", config="terminal:\n  docker_network: false\n",
        dotenv="TERMINAL_TIMEOUT=90\nTERMINAL_SSH_HOST=env\nTERMINAL_SSH_USER=env\n")
    managed = _profile_home(tmp_path, "managed", dotenv="TERMINAL_SSH_USER=managed\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: home)
    monkeypatch.setattr(profiles, "operator_env", lambda: {"TERMINAL_ENV": "ssh"})
    supplied = {"TERMINAL_ENV": "docker", "TERMINAL_TIMEOUT": "5", "TERMINAL_SSH_HOST": "over", "TERMINAL_SSH_USER": "over"}
    monkeypatch.setattr(env_loader, "get_secret_source_values", lambda _home: dict(supplied))
    monkeypatch.setattr(
        env_loader, "get_secret_source_record",
        lambda _home: (dict(supplied), frozenset({"TERMINAL_SSH_HOST", "TERMINAL_SSH_USER"})), raising=False)
    assert profiles.server_terminal_env() == {
        "TERMINAL_ENV": "docker",  # a configured secret source over the launcher
        "TERMINAL_TIMEOUT": "90",  # the .env over the source
        "TERMINAL_SSH_HOST": "over",  # a source set to override, over the .env
        "TERMINAL_SSH_USER": "managed",  # the administrator's .env over both
        "TERMINAL_DOCKER_NETWORK": "false",  # a setting WebUI itself doesn't mirror
    }


def test_server_values_are_read_when_the_turn_starts(monkeypatch):
    calls = []
    monkeypatch.setattr(streaming, "_agent_terminal_scope_module", lambda: _stand_in({}, calls))
    monkeypatch.setattr(profiles, "server_terminal_env", lambda: {"TERMINAL_ENV": "docker"})
    monkeypatch.setattr(profiles, "turn_terminal_env", lambda home, server, built: dict(server))
    mod, token = streaming._install_turn_terminal_scope("/home/work", "/w")
    assert calls[0] == ("prepare", "/home/work", {"TERMINAL_ENV": "docker"})
    assert calls[1] == ("set", {"TERMINAL_ENV": "docker", "TERMINAL_CWD": "/w"}, "/home/work")
    streaming._reset_turn_terminal_scope(mod, token)


def test_unreadable_server_values_keep_the_environment(monkeypatch):
    calls = []
    monkeypatch.setattr(streaming, "_agent_terminal_scope_module", lambda: _stand_in({}, calls))

    def broken():
        raise RuntimeError("cannot read")

    monkeypatch.setattr(profiles, "server_terminal_env", broken)
    assert streaming._install_turn_terminal_scope("/home/work", "/w") == (None, None)
    assert calls == []


# --- Unit: building and binding the policy (stand-in Agent module) -----------------


class _Refusal(dict):
    def __init__(self, reason):
        super().__init__()
        self.reason = reason


def _stand_in(policy, calls, *, set_raises=None, prepare_raises=None):
    mod = types.SimpleNamespace(TerminalPolicyRefusal=_Refusal)

    def prepare(home, env_overlay=None):
        calls.append(("prepare", home, dict(env_overlay or {})))
        if prepare_raises is not None:
            raise prepare_raises
        return policy() if callable(policy) else dict(policy)

    def set_scope(mapping, profile_home=None):
        calls.append(("set", dict(mapping), profile_home))
        if set_raises is not None:
            raise set_raises
        return "token"

    mod.prepare_profile_terminal_scope = prepare
    mod.set_terminal_scope = set_scope
    mod.reset_terminal_scope = lambda token: calls.append(("reset", token))
    return mod


def test_policy_is_the_lone_chat_values_with_the_workspace_last(monkeypatch):
    calls, seen = [], []
    built = {"TERMINAL_ENV": "modal", "TERMINAL_TIMEOUT": "180"}
    monkeypatch.setattr(streaming, "_agent_terminal_scope_module", lambda: _stand_in(built, calls))

    def lone_chat_values(home, server, policy):
        seen.append((home, dict(server), dict(policy)))
        return {"TERMINAL_ENV": "docker", "TERMINAL_CWD": "/profile-cwd"}

    monkeypatch.setattr(profiles, "turn_terminal_env", lone_chat_values)
    server = {"TERMINAL_ENV": "docker", "TERMINAL_SHELL_ONLY": "1"}

    monkeypatch.setattr(profiles, "server_terminal_env", lambda: server)
    mod, token = streaming._install_turn_terminal_scope("/home/work", "/workspace")

    assert token == "token"
    # The Agent's builder gets the server's values, decides refusals, and its
    # policy goes to turn_terminal_env with the server's values.
    assert calls[0] == ("prepare", "/home/work", server)
    assert seen == [(Path("/home/work"), server, built)]
    # The session's workspace wins over every layer.
    assert calls[1] == ("set", {"TERMINAL_ENV": "docker", "TERMINAL_CWD": "/workspace"}, "/home/work")
    streaming._reset_turn_terminal_scope(mod, token)
    assert calls[2] == ("reset", "token")


def test_reading_the_lone_chat_values_fails_soft(monkeypatch):
    calls = []
    monkeypatch.setattr(streaming, "_agent_terminal_scope_module", lambda: _stand_in({}, calls))

    def broken(*_args):
        raise RuntimeError("cannot read")

    monkeypatch.setattr(profiles, "turn_terminal_env", broken)
    monkeypatch.setattr(profiles, "server_terminal_env", lambda: {})
    assert streaming._install_turn_terminal_scope("/home/work", "/w") == (None, None)
    assert [call[0] for call in calls] == ["prepare"]


def _profile_home(tmp_path, name, *, config=None, dotenv=None):
    home = tmp_path / name
    home.mkdir()
    if config is not None:
        (home / "config.yaml").write_text(config, encoding="utf-8")
    if dotenv is not None:
        (home / ".env").write_text(dotenv, encoding="utf-8")
    return home


def test_named_profile_values_are_config_then_env_then_the_agents_reading(tmp_path, monkeypatch):
    home = _profile_home(
        tmp_path, "work",
        config="terminal:\n  backend: local\n  timeout: 60\n  docker_image: from-config\n",
        dotenv="TERMINAL_ENV=docker\nTERMINAL_DOCKER_IMAGE=raw # comment\n",
    )
    # The Agent's .env reader strips the comment the raw reader keeps.
    monkeypatch.setattr(
        profiles, "_agent_dotenv_layers",
        lambda _home: ({"TERMINAL_DOCKER_IMAGE": "raw", "OPENAI_API_KEY": "not-terminal"}, {}),
    )
    server = {"TERMINAL_ENV": "ssh", "TERMINAL_SHELL_ONLY": "1"}
    built = {"TERMINAL_ENV": "modal", "TERMINAL_PERSISTENT": "1"}

    assert profiles.turn_terminal_env(home, server, built) == {
        "TERMINAL_ENV": "docker",  # .env over config.yaml
        "TERMINAL_TIMEOUT": "60",  # config.yaml over the server
        "TERMINAL_DOCKER_IMAGE": "raw",  # as the Agent reads the .env
        "TERMINAL_SHELL_ONLY": "1",  # the server's, nothing else sets it
        "TERMINAL_PERSISTENT": "1",  # the policy's, which only the Agent knows
    }


def test_default_profile_values_are_the_servers_then_the_built_policy(tmp_path, monkeypatch):
    home = _profile_home(tmp_path, "root")
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: home)
    monkeypatch.setattr(profiles, "_agent_dotenv_layers", lambda _home: pytest.fail("not read for the default profile"))
    server = {"TERMINAL_ENV": "local", "TERMINAL_TIMEOUT": "30", "TERMINAL_SHELL_ONLY": "1"}
    built = {"TERMINAL_ENV": "docker", "TERMINAL_TIMEOUT": "${UNSET_VALUE}", "TERMINAL_PERSISTENT": "1"}

    assert profiles.turn_terminal_env(home, server, built) == {
        "TERMINAL_ENV": "docker",  # the policy already has config.yaml over the .env
        "TERMINAL_TIMEOUT": "30",  # an unresolved reference keeps the server's value
        "TERMINAL_PERSISTENT": "1",
        "TERMINAL_SHELL_ONLY": "1",
    }


def test_unresolved_config_reference_keeps_the_servers_value(tmp_path, monkeypatch):
    home = _profile_home(tmp_path, "work", config="terminal:\n  timeout: ${WEBUI_TEST_UNSET_VALUE}\n")
    monkeypatch.delenv("WEBUI_TEST_UNSET_VALUE", raising=False)
    monkeypatch.setattr(profiles, "_agent_dotenv_layers", lambda _home: ({}, {}))
    assert profiles.turn_terminal_env(home, {"TERMINAL_TIMEOUT": "30"}, {}) == {"TERMINAL_TIMEOUT": "30"}


def test_unreadable_profile_settings_refuse_the_turn_with_a_clear_message(monkeypatch):
    calls = []
    monkeypatch.setattr(
        streaming,
        "_agent_terminal_scope_module",
        lambda: _stand_in(lambda: _Refusal("cannot parse /home/work/config.yaml"), calls),
    )
    with pytest.raises(streaming.TurnTerminalPolicyUnavailable) as raised:
        monkeypatch.setattr(profiles, "server_terminal_env", lambda: {})
        streaming._install_turn_terminal_scope("/home/work", "/workspace")
    assert "cannot parse /home/work/config.yaml" in str(raised.value)
    assert "terminal settings" in str(raised.value)
    assert [call[0] for call in calls] == ["prepare"]


def test_agent_without_terminal_policies_keeps_the_environment(monkeypatch):
    monkeypatch.setattr(streaming, "_agent_terminal_scope_module", lambda: None)
    monkeypatch.setattr(profiles, "server_terminal_env", lambda: {"TERMINAL_ENV": "docker"})
    assert streaming._install_turn_terminal_scope("/home/work", "/w") == (None, None)
    streaming._reset_turn_terminal_scope(None, None)  # a no-op


def test_agent_module_without_every_function_counts_as_missing(monkeypatch):
    partial = types.ModuleType("terminal_backends.terminal_scope")
    partial.prepare_profile_terminal_scope = lambda *a, **k: {}
    package = types.ModuleType("terminal_backends")
    package.terminal_scope = partial
    monkeypatch.setitem(sys.modules, "terminal_backends", package)
    monkeypatch.setitem(sys.modules, "terminal_backends.terminal_scope", partial)
    assert streaming._agent_terminal_scope_module() is None


@pytest.mark.parametrize("where", ["prepare", "set"])
def test_unexpected_agent_errors_keep_the_environment(monkeypatch, where):
    calls = []
    error = RuntimeError("an Agent this code does not fit")
    mod = _stand_in(
        {"TERMINAL_ENV": "docker"},
        calls,
        prepare_raises=error if where == "prepare" else None,
        set_raises=error if where == "set" else None,
    )
    monkeypatch.setattr(streaming, "_agent_terminal_scope_module", lambda: mod)
    monkeypatch.setattr(profiles, "server_terminal_env", lambda: {})
    assert streaming._install_turn_terminal_scope("/home/work", "/w") == (None, None)


def test_no_profile_home_binds_nothing(monkeypatch):
    calls = []
    monkeypatch.setattr(streaming, "_agent_terminal_scope_module", lambda: _stand_in({}, calls))
    assert streaming._install_turn_terminal_scope("", "/w") == (None, None)
    assert calls == []


def test_reset_failure_is_not_raised():
    mod = types.SimpleNamespace(reset_terminal_scope=lambda token: (_ for _ in ()).throw(ValueError(token)))
    streaming._reset_turn_terminal_scope(mod, "token")


# --- Harness: real chat turns in threads ------------------------------------------

KEY_A = "WEBUI_TEST_TURN_ENV_A"
KEY_B = "WEBUI_TEST_TURN_ENV_B"
KEY_C = "WEBUI_TEST_TURN_ENV_C"


FIXED_KEYS = (
    "TERMINAL_CWD",
    "HERMES_EXEC_ASK",
    "HERMES_SESSION_KEY",
    "HERMES_SESSION_ID",
    "HERMES_SESSION_PLATFORM",
    "HERMES_SESSION_CHAT_ID",
    "HERMES_HOME",
)
WATCHED = (KEY_A, KEY_B) + FIXED_KEYS


class _FakeSession:
    def __init__(self, session_id, profile, workspace, stream_id):
        self.session_id = session_id
        self.title = session_id
        self.workspace = workspace
        self.model = "test-model"
        self.model_provider = None
        self.profile = profile
        self.personality = None
        self.messages = []
        self.context_messages = []
        self.tool_calls = []
        self.estimated_cost = None
        self.context_length = 0
        self.active_stream_id = stream_id
        self.pending_user_message = None
        self.pending_attachments = []
        self.pending_started_at = None
        self.llm_title_generated = True

    def save(self, *args, **kwargs):
        return None

    def compact(self):
        return {
            "session_id": self.session_id,
            "title": self.title,
            "workspace": self.workspace,
            "model": self.model,
            "created_at": 0,
            "updated_at": 0,
            "pinned": False,
            "archived": False,
            "project_id": None,
            "profile": self.profile,
            "estimated_cost": self.estimated_cost,
            "personality": self.personality,
        }


class _Gate:
    def __init__(self):
        self.started = threading.Event()
        self.proceed = threading.Event()
        self.seen = {}
        self.fail = False


@pytest.fixture
def turn_harness(tmp_path, monkeypatch):
    """Run real streaming turns whose agent blocks until the test lets it go."""
    from api import config as cfg
    from api import oauth, profiles, streaming

    # Every watched variable is put back at teardown, whatever the turns did.
    original_env = {key: os.environ.get(key) for key in WATCHED}

    homes, envs, sessions, gates = {}, {}, {}, {}

    class GatedAgent:
        def __init__(self, **kwargs):
            self.session_id = kwargs.get("session_id")
            self.session_db = kwargs.get("session_db")
            self._session_db = self.session_db
            self.session_estimated_cost_usd = None
            self.context_compressor = None
            self._last_error = None
            self.ephemeral_system_prompt = None

        def run_conversation(self, **kwargs):
            gate = gates[self.session_id]
            gate.seen = {key: os.environ.get(key) for key in WATCHED}
            gate.started.set()
            assert gate.proceed.wait(15), "test never released the turn"
            if gate.fail:
                raise RuntimeError("synthetic provider failure")
            history = list(kwargs.get("conversation_history") or [])
            return {
                "messages": history
                + [
                    {"role": "user", "content": kwargs.get("persist_user_message", "")},
                    {"role": "assistant", "content": "ok"},
                ]
            }

        def interrupt(self, _message=None):
            gates[self.session_id].proceed.set()

    fake_runtime_module = types.ModuleType("hermes_cli.runtime_provider")
    fake_runtime_module.resolve_runtime_provider = lambda requested=None, **_kw: {
        "provider": requested or "test-provider",
        "base_url": None,
    }
    fake_hermes_cli = types.ModuleType("hermes_cli")
    fake_hermes_cli.runtime_provider = fake_runtime_module
    fake_hermes_state = types.ModuleType("hermes_state")

    class _FakeSessionDB:
        def __init__(self, db_path=None):
            self.db_path = db_path

        def close(self):
            return None

    fake_hermes_state.SessionDB = _FakeSessionDB

    monkeypatch.setattr(streaming, "get_session", lambda sid: sessions[sid])
    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: GatedAgent)
    monkeypatch.setattr(
        streaming,
        "resolve_model_provider",
        lambda _model, **_kw: ("test-model", "test-provider", None),
    )
    monkeypatch.setattr(streaming, "_maybe_schedule_title_refresh", lambda *a, **k: None)
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda profile: homes[profile])
    monkeypatch.setattr(profiles, "get_profile_runtime_env", lambda home: dict(envs[str(home)]))
    # Turns only overlap when the Agent scopes its home per task (the legacy path
    # serialises whole turns). Stand in for that support so these tests run the
    # same with and without an installed Agent.
    home_override = types.SimpleNamespace(
        set_hermes_home_override=lambda _home: None,
        reset_hermes_home_override=lambda _token: None,
    )
    monkeypatch.setattr(profiles, "_resolve_hermes_home_override", lambda: home_override)
    monkeypatch.setattr(streaming, "_resolve_streaming_hermes_home_override", lambda: home_override)
    monkeypatch.setattr(profiles, "_skill_modules_support_profile_home", lambda _home: True)
    monkeypatch.setattr(
        oauth,
        "resolve_runtime_provider_with_anthropic_env_lock",
        lambda _resolver, requested=None, **_kw: {
            "provider": requested or "test-provider",
            "base_url": None,
        },
    )
    monkeypatch.setattr("api.config.get_config", lambda: {})
    monkeypatch.setattr("api.config._resolve_cli_toolsets", lambda _cfg: [])
    monkeypatch.setattr("api.config.load_settings", lambda: {})
    monkeypatch.setitem(sys.modules, "hermes_cli", fake_hermes_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.runtime_provider", fake_runtime_module)
    monkeypatch.setitem(sys.modules, "hermes_state", fake_hermes_state)

    with cfg.SESSION_AGENT_CACHE_LOCK:
        cfg.SESSION_AGENT_CACHE.clear()

    threads = []

    class Harness:
        def add_profile(self, name, profile_env):
            home = tmp_path / "profiles" / name
            home.mkdir(parents=True, exist_ok=True)
            homes[name] = home
            envs[str(home)] = dict(profile_env)
            return str(home)

        def set_profile_env(self, name, profile_env):
            envs[str(homes[name])] = dict(profile_env)

        def add_turn(self, name, profile_env):
            home = tmp_path / "profiles" / name
            home.mkdir(parents=True, exist_ok=True)
            workspace = tmp_path / ("ws-" + name)
            workspace.mkdir(exist_ok=True)
            homes[name] = home
            envs[str(home)] = dict(profile_env)
            sid = "envoverlay-" + name
            stream_id = sid + "-stream"
            sessions[sid] = _FakeSession(sid, name, str(workspace), stream_id)
            gates[sid] = _Gate()
            events = streaming.STREAMS[stream_id] = queue.Queue()
            return types.SimpleNamespace(
                sid=sid, stream_id=stream_id, home=str(home), events=events,
                workspace=str(workspace), gate=gates[sid], thread=None,
            )

        def start(self, turn):
            def run():
                streaming._run_agent_streaming(
                    session_id=turn.sid,
                    msg_text="hello " + turn.sid,
                    model="test-model",
                    model_provider="test-provider",
                    workspace=turn.workspace,
                    stream_id=turn.stream_id,
                )

            turn.thread = threading.Thread(target=run, daemon=True)
            threads.append(turn)
            turn.thread.start()
            assert turn.gate.started.wait(15), "turn did not reach the agent"

        def finish(self, turn, *, fail=False):
            turn.gate.fail = fail
            turn.gate.proceed.set()
            turn.thread.join(15)
            assert not turn.thread.is_alive(), "turn did not finish"

    try:
        yield Harness()
    finally:
        for turn in threads:
            turn.gate.proceed.set()
        for turn in threads:
            turn.thread.join(15)
        with cfg.SESSION_AGENT_CACHE_LOCK:
            cfg.SESSION_AGENT_CACHE.clear()
        for key, value in original_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _drive_sync_chat(monkeypatch, tmp_path, agent_cls):
    import api.config as config
    import api.models as models
    import api.routes as routes

    state_dir = tmp_path / "state"
    session_dir = state_dir / "sessions"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(routes, "get_session", models.get_session)
    monkeypatch.setattr(routes, "title_from", models.title_from)
    monkeypatch.setattr(config, "get_config", lambda: {"model": "test-model", "provider": "test-provider"})
    monkeypatch.setattr(routes, "get_config", lambda: {"model": "test-model", "provider": "test-provider"})
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda value, **_kw: tmp_path)
    monkeypatch.setattr(routes, "load_settings", lambda: {})
    monkeypatch.setattr(routes, "_resolve_cli_toolsets", lambda: [])

    session = models.Session(
        session_id="envoverlaysync",
        workspace=str(tmp_path),
        messages=[],
        context_messages=[],
        model="test-model",
        model_provider="test-provider",
    )
    session.save(touch_updated_at=False)
    monkeypatch.setitem(sys.modules, "run_agent", types.SimpleNamespace(AIAgent=agent_cls))

    class Handler:
        def __init__(self):
            self.headers = {}
            self.status = None
            self.wfile = types.SimpleNamespace(write=lambda _body: None)

        def send_response(self, status):
            self.status = status

        def send_header(self, _name, _value):
            return None

        def end_headers(self):
            return None

    handler = Handler()
    routes._handle_chat_sync(
        handler, {"session_id": session.session_id, "message": "hello", "workspace": str(tmp_path)}
    )
    return handler, session.session_id


# --- Real turns with the installed Agent -------------------------------------------

_LAZY_AGENT_MODULES = (
    "hermes_cli",
    "hermes_cli.config",
    "hermes_cli.config_defaults",
    "hermes_cli.config_backend",
    "hermes_cli.managed_scope",
    "gateway.cwd_placeholder",
    "hermes_scope",
)


def _terminal_env_snapshot():
    return {key: value for key, value in os.environ.items() if key.startswith("TERMINAL_")}


def _probe():
    """Where this context's terminal would run, read the way the Agent's tools read it."""
    ts = importlib.import_module("terminal_backends.terminal_scope")
    seen = {
        "backend": ts.terminal_env("TERMINAL_ENV", "local"),
        "cwd": ts.terminal_env("TERMINAL_CWD", ""),
        "timeout": ts.terminal_env("TERMINAL_TIMEOUT", ""),
        "environ_backend": os.environ.get("TERMINAL_ENV", "local"),
    }
    try:
        from tools.context import propagate_context_to_thread
    except Exception:
        propagate_context_to_thread = None
    if propagate_context_to_thread is not None:
        # The Agent runs tools on executor threads it starts this way.
        box = {}

        def in_tool_thread():
            box["backend"] = ts.terminal_env("TERMINAL_ENV", "local")
            box["cwd"] = ts.terminal_env("TERMINAL_CWD", "")

        thread = threading.Thread(target=propagate_context_to_thread(in_tool_thread))
        thread.start()
        thread.join(10)
        seen["tool_thread"] = box
    return seen


@pytest.fixture
def real_turns(request, monkeypatch):
    ts = pytest.importorskip("terminal_backends.terminal_scope")
    if not hasattr(ts, "prepare_profile_terminal_scope"):
        pytest.skip("the installed Agent has no per-context terminal policies")
    for name in _LAZY_AGENT_MODULES:
        try:
            importlib.import_module(name)
        except Exception as exc:  # pragma: no cover - depends on the Agent
            pytest.skip(f"Agent module {name} is not importable: {exc}")
    real_hermes_cli = sys.modules["hermes_cli"]

    from api import profiles

    real_runtime_env = profiles.get_profile_runtime_env
    saved_terminal_env = _terminal_env_snapshot()
    for key in saved_terminal_env:
        os.environ.pop(key, None)

    harness = request.getfixturevalue("turn_harness")
    # The harness stands in for provider resolution with a fake hermes_cli
    # package; the policy builder needs the real one (its runtime_provider
    # submodule stays faked in sys.modules).
    monkeypatch.setitem(sys.modules, "hermes_cli", real_hermes_cli)
    monkeypatch.setattr(profiles, "get_profile_runtime_env", real_runtime_env)
    # The server's own values (profiles.server_terminal_env): the launcher's and those of the
    # profile the server runs as. By default an empty profile; the default profile's home once
    # a test adds it (the server runs as it unless switched).
    server_home = request.getfixturevalue("tmp_path") / "server-home"
    server_home.mkdir()
    server = {"home": server_home}
    monkeypatch.setattr(profiles, "operator_env", lambda: {})
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: server["home"])

    gates, probes = {}, {}

    class ProbeAgent:
        def __init__(self, **kwargs):
            self.session_id = kwargs.get("session_id")
            self.session_db = kwargs.get("session_db")
            self._session_db = self.session_db
            self.session_estimated_cost_usd = None
            self.context_compressor = None
            self._last_error = None
            self.ephemeral_system_prompt = None

        def run_conversation(self, **kwargs):
            gate = gates[self.session_id]
            gate.started.set()
            assert gate.proceed.wait(15), "test never released the turn"
            probes[self.session_id] = _probe()
            history = list(kwargs.get("conversation_history") or [])
            return {
                "messages": history
                + [
                    {"role": "user", "content": kwargs.get("persist_user_message", "")},
                    {"role": "assistant", "content": "ok"},
                ]
            }

        def interrupt(self, _message=None):
            gates[self.session_id].proceed.set()

    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: ProbeAgent)

    class Turns:
        def add(self, name, *, config=None, dotenv=None, root=False):
            turn = harness.add_turn(name, {})
            home = turn.home
            if root:
                # The server's own (default) profile: its home is the root home.
                monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", home)
                server["home"] = Path(home)
            if config is not None:
                with open(os.path.join(home, "config.yaml"), "w", encoding="utf-8") as fh:
                    fh.write(config)
            if dotenv is not None:
                with open(os.path.join(home, ".env"), "w", encoding="utf-8") as fh:
                    fh.write(dotenv)
            gates[turn.sid] = turn.gate
            return turn

        start = staticmethod(harness.start)
        finish = staticmethod(harness.finish)

        def seen(self, turn):
            return probes[turn.sid]

    try:
        yield Turns()
    finally:
        for key in list(os.environ):
            if key.startswith("TERMINAL_") and key not in saved_terminal_env:
                os.environ.pop(key, None)
        os.environ.update(saved_terminal_env)
        assert ts.get_terminal_scope() is None, "a terminal policy was left bound in the test thread"


DOCKER = "terminal:\n  backend: docker\n"
LOCAL = "terminal:\n  backend: local\n"


def _assert_runs(seen, backend, workspace):
    assert seen["backend"] == backend
    assert seen["cwd"] == workspace
    # The installed Agent starts its tool threads with propagate_context_to_thread.
    assert seen.get("tool_thread") == {"backend": backend, "cwd": workspace}


# A chat running alone gets what it gets from the environment today.
LONE_CASES = {
    "profile_config_docker": dict(server={}, config=DOCKER, dotenv=None, backend="docker"),
    "profile_env_over_profile_config": dict(
        server={}, config=LOCAL, dotenv="TERMINAL_ENV=docker\n", backend="docker",
    ),
    # The default profile's config or .env, or the server's shell: all reach the
    # server's own environment before any turn runs.
    "server_docker_profile_sets_nothing": dict(server={"TERMINAL_ENV": "docker"}, config=None, dotenv=None, backend="docker"),
    "server_docker_profile_says_local": dict(server={"TERMINAL_ENV": "docker"}, config=LOCAL, dotenv=None, backend="local"),
    "nothing_set_anywhere": dict(server={}, config=None, dotenv=None, backend="local"),
}


@pytest.mark.parametrize("case", sorted(LONE_CASES))
def test_real_lone_chat_runs_where_it_runs_today(real_turns, monkeypatch, case):
    spec = LONE_CASES[case]
    # The launcher's values: in the server's environment, and what the server reads them from.
    os.environ.update(spec["server"])
    monkeypatch.setattr(profiles, "operator_env", lambda: dict(spec["server"]))
    work = real_turns.add("work", config=spec["config"], dotenv=spec["dotenv"])
    real_turns.start(work)
    real_turns.finish(work)
    seen = real_turns.seen(work)
    _assert_runs(seen, spec["backend"], work.workspace)
    # Alone, the environment holds the same answer (what master uses).
    assert seen["environ_backend"] == spec["backend"]


# One chat running alone gets what it gets on master with a real server. There
# the Agent reloads the profile's .env during the turn and, for the default
# profile, reapplies its config.yaml, so the answer is not the turn's own
# projection into os.environ (which this harness can't reproduce): the default
# profile's config.yaml wins over its .env, and in a named profile the .env wins,
# as the Agent reads it. For each setup: the default profile's backend, then a
# named profile's.
UNSET = "${WEBUI_TEST_UNSET_VALUE}"
MASTER_LONE_SETUPS = {
    "config_docker": dict(config=DOCKER, dotenv=None, backends=("docker", "docker")),
    "env_docker": dict(config=None, dotenv="TERMINAL_ENV=docker\n", backends=("docker", "docker")),
    "config_local_env_docker": dict(config=LOCAL, dotenv="TERMINAL_ENV=docker\n", backends=("local", "docker")),
    # Older `hermes setup` runs leave TERMINAL_ENV=local in the .env.
    "config_docker_old_env_local": dict(config=DOCKER, dotenv="TERMINAL_ENV=local\n", backends=("docker", "local")),
    "env_export_docker": dict(config=None, dotenv="export TERMINAL_ENV=docker\n", backends=("docker", "docker")),
    "env_comments": dict(
        config=None, dotenv="TERMINAL_ENV=docker # x\nTERMINAL_TIMEOUT=180 # seconds\n",
        backends=("docker", "docker"), timeout="180",
    ),
    "config_backend_unresolved": dict(
        config=f"terminal:\n  backend: {UNSET}\n", dotenv=None, backends=("local", "local"),
    ),
    "config_timeout_unresolved": dict(
        config=f"terminal:\n  backend: docker\n  timeout: {UNSET}\n", dotenv=None, backends=("docker", "docker"),
    ),
}
MASTER_LONE_CASES = [
    (setup, profile) for setup in sorted(MASTER_LONE_SETUPS) for profile in ("default", "named")
]


@pytest.mark.parametrize("setup,profile", MASTER_LONE_CASES, ids=lambda value: value)
def test_real_lone_chat_gets_masters_settings(real_turns, monkeypatch, setup, profile):
    spec = MASTER_LONE_SETUPS[setup]
    monkeypatch.delenv("WEBUI_TEST_UNSET_VALUE", raising=False)
    chat = real_turns.add(
        "default" if profile == "default" else "work",
        config=spec["config"], dotenv=spec["dotenv"], root=profile == "default",
    )
    real_turns.start(chat)
    real_turns.finish(chat)
    seen = real_turns.seen(chat)
    _assert_runs(seen, spec["backends"][0 if profile == "default" else 1], chat.workspace)
    if "timeout" in spec:
        assert seen["timeout"] == spec["timeout"]
    # An unresolved reference never reaches the terminal as a literal value.
    assert "${" not in seen["timeout"]
    assert seen["timeout"] == "" or seen["timeout"].isdigit()


def test_real_lone_chat_takes_the_administrators_env_last(real_turns, monkeypatch, tmp_path):
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / ".env").write_text("TERMINAL_ENV=docker\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    work = real_turns.add("work", config=LOCAL, dotenv="TERMINAL_ENV=local\n")
    real_turns.start(work)
    real_turns.finish(work)
    _assert_runs(real_turns.seen(work), "docker", work.workspace)



@pytest.mark.parametrize("profile,backend", [("default", "docker"), ("named", "local")])
def test_real_lone_chat_takes_the_administrators_terminal_settings_last_in_the_default_profile(
    real_turns, monkeypatch, tmp_path, profile, backend
):
    # Measured on master with a real chat: the Agent merges the managed config.yaml over the
    # default profile's, so its chat runs in the container; a named profile's chat ignores it.
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "config.yaml").write_text(DOCKER, encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    chat = real_turns.add(
        "default" if profile == "default" else "work", config=LOCAL, root=profile == "default",
    )
    real_turns.start(chat)
    real_turns.finish(chat)
    _assert_runs(real_turns.seen(chat), backend, chat.workspace)


@pytest.mark.parametrize("profile", ["default", "named"])
@pytest.mark.parametrize("name,text", [("config.yaml", DOCKER), (".env", "TERMINAL_ENV=docker\n")], ids=["config", "env"])
def test_real_lone_chat_without_settings_starts_from_the_administrators(
    real_turns, monkeypatch, tmp_path, name, text, profile
):
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / name).write_text(text, encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    chat = real_turns.add(
        "default" if profile == "default" else "work", config="model: {}\n", root=profile == "default")
    real_turns.start(chat)
    real_turns.finish(chat)
    _assert_runs(real_turns.seen(chat), "docker", chat.workspace)


def test_env_file_references_resolve_from_the_files_and_then_the_launcher(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.env_loader")
    home = _profile_home(tmp_path, "work", dotenv=(
        "IMG=own\nTERMINAL_DOCKER_IMAGE=${IMG}\nTERMINAL_SSH_HOST=${WEBUI_TEST_LAUNCHER}\n"
        "TERMINAL_SSH_USER=${WEBUI_TEST_OTHER_CHAT}\nTERMINAL_CWD=${WEBUI_TEST_NONE:-/fallback}\n"))
    monkeypatch.setattr(profiles, "operator_env", lambda: {"WEBUI_TEST_LAUNCHER": "launcher"})
    monkeypatch.setenv("WEBUI_TEST_OTHER_CHAT", "another chat's value")
    values, _managed = profiles._agent_dotenv_layers(home)
    assert {k: v for k, v in values.items() if v and k.startswith("TERMINAL_")} == {
        "TERMINAL_DOCKER_IMAGE": "own", "TERMINAL_SSH_HOST": "launcher", "TERMINAL_CWD": "/fallback"}


def test_the_policy_keeps_the_settings_only_the_agent_knows(tmp_path):
    mod = pytest.importorskip("terminal_backends.terminal_scope")
    home = _profile_home(tmp_path, "work", config=DOCKER + "  docker_network: false\n  docker_image: own\n")
    values = profiles.turn_terminal_env(home, {}, mod.prepare_profile_terminal_scope(home, env_overlay={}))
    assert (values["TERMINAL_DOCKER_NETWORK"].lower(), values["TERMINAL_DOCKER_IMAGE_PINNED"]) == ("false", "1")


def test_real_lone_chat_starts_from_the_profile_the_server_was_switched_to(real_turns, monkeypatch, tmp_path):
    # A chat whose profile sets no backend starts from the server's own profile: after a
    # process-wide switch, the one switched to, read from its files when the turn starts.
    homes = {
        name: _profile_home(tmp_path, name, config=f"terminal:\n  backend: {backend}\n")
        for name, backend in (("first", "docker"), ("second", "modal"))
    }
    active = {"home": homes["first"]}
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: active["home"])
    monkeypatch.setattr(profiles, "operator_env", lambda: {})
    for name, backend in (("first", "docker"), ("second", "modal")):
        active["home"] = homes[name]
        work = real_turns.add(f"work-{name}", config="model: {}\n")
        real_turns.start(work)
        real_turns.finish(work)
        _assert_runs(real_turns.seen(work), backend, work.workspace)


ORDERS = [
    (starts, ends)
    for starts in itertools.permutations(("work", "default"))
    for ends in itertools.permutations(("work", "default"))
]


@pytest.mark.parametrize("default_setting", ["local", "none"])
@pytest.mark.parametrize("starts,ends", ORDERS, ids=lambda order: "-".join(order))
def test_real_overlapping_chats_each_run_with_their_own_backend(real_turns, starts, ends, default_setting):
    turns = {
        "work": real_turns.add("work", config=DOCKER),
        # "none": a profile with no terminal section, so the reverse direction:
        # it must not pick up the other chat's docker settings.
        "default": real_turns.add("default", config=LOCAL if default_setting == "local" else "model: {}\n"),
    }
    for name in starts:
        real_turns.start(turns[name])
    # Each turn reads its terminal settings when it ends, so the first to end
    # reads them while the other chat's values are still in the environment.
    for name in ends:
        real_turns.finish(turns[name])
    _assert_runs(real_turns.seen(turns["work"]), "docker", turns["work"].workspace)
    _assert_runs(real_turns.seen(turns["default"]), "local", turns["default"].workspace)


def test_real_unreadable_profile_config_fails_the_turn_with_a_clear_message(real_turns):
    work = real_turns.add("work", config="terminal: [backend\n")
    thread = threading.Thread(
        target=streaming._run_agent_streaming,
        kwargs=dict(
            session_id=work.sid,
            msg_text="hello",
            model="test-model",
            model_provider="test-provider",
            workspace=work.workspace,
            stream_id=work.stream_id,
        ),
        daemon=True,
    )
    thread.start()
    thread.join(15)
    assert not thread.is_alive()
    assert not work.gate.started.is_set(), "the agent ran without its terminal settings"
    errors = []
    while not work.events.empty():
        item = work.events.get_nowait()
        if isinstance(item, tuple) and item[0] == "apperror":
            errors.append(item[1])
    assert errors, "no error reached the user"
    assert "terminal settings" in str(errors[-1].get("message", "")) + str(errors[-1].get("details", ""))


def test_real_sync_chat_runs_with_its_profiles_backend(monkeypatch, tmp_path):
    ts = pytest.importorskip("terminal_backends.terminal_scope")
    if not hasattr(ts, "prepare_profile_terminal_scope"):
        pytest.skip("the installed Agent has no per-context terminal policies")
    import api.routes as routes

    home = tmp_path / "work-home"
    home.mkdir()
    (home / "config.yaml").write_text(DOCKER, encoding="utf-8")
    monkeypatch.setattr(routes, "session_profile_home_or_empty", lambda _s: str(home))
    saved = _terminal_env_snapshot()
    for key in saved:
        monkeypatch.delenv(key)
    seen = {}

    class Agent:
        def __init__(self, **_kwargs):
            pass

        def run_conversation(self, **kwargs):
            seen.update(_probe())
            history = list(kwargs.get("conversation_history") or [])
            return {
                "messages": history
                + [
                    {"role": "user", "content": kwargs["persist_user_message"]},
                    {"role": "assistant", "content": "ok"},
                ],
                "final_response": "ok",
                "completed": True,
            }

    handler, _sid = _drive_sync_chat(monkeypatch, tmp_path, Agent)
    assert handler.status == 200
    _assert_runs(seen, "docker", str(tmp_path))
    assert ts.get_terminal_scope() is None


@pytest.mark.parametrize("module_reloaded", [False, True], ids=["same-module", "module-reloaded"])
def test_real_sync_chat_with_unreadable_settings_returns_the_message(monkeypatch, tmp_path, module_reloaded):
    ts = pytest.importorskip("terminal_backends.terminal_scope")
    if not hasattr(ts, "prepare_profile_terminal_scope"):
        pytest.skip("the installed Agent has no per-context terminal policies")
    import api.routes as routes

    if module_reloaded:
        # A reload of api.streaming after api.routes was imported (as one test of
        # the SSE deadline does) gives the module a new error class.
        monkeypatch.setattr(
            streaming, "TurnTerminalPolicyUnavailable",
            type("TurnTerminalPolicyUnavailable", (RuntimeError,), {}),
        )

    home = tmp_path / "work-home"
    home.mkdir()
    (home / "config.yaml").write_text("terminal: [backend\n", encoding="utf-8")
    monkeypatch.setattr(routes, "session_profile_home_or_empty", lambda _s: str(home))
    replies = []
    real_j = routes.j

    def recording_j(handler, payload, status=200, *args, **kwargs):
        replies.append((status, payload))
        return real_j(handler, payload, status, *args, **kwargs)

    monkeypatch.setattr(routes, "j", recording_j)
    ran = []

    class Agent:
        def __init__(self, **_kwargs):
            pass

        def run_conversation(self, **_kwargs):
            ran.append(True)
            return {"messages": [], "final_response": "ok", "completed": True}

    handler, _sid = _drive_sync_chat(monkeypatch, tmp_path, Agent)
    assert handler.status == 409
    assert not ran, "the agent ran without its terminal settings"
    status, payload = replies[-1]
    assert status == 409 and payload["code"] == "terminal_settings_unreadable"
    assert "terminal settings" in payload["error"] and "config.yaml" in payload["error"]
    assert ts.get_terminal_scope() is None
