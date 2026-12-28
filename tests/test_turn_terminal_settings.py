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


@pytest.fixture(autouse=True)
def _server_settings_read_afresh(monkeypatch):
    monkeypatch.setattr(profiles, "_server_terminal_cache", {})


def _pick(values, expected):
    """The part of *values* that *expected* names (the Agent adds its defaults to the server's)."""
    return {key: values.get(key) for key in expected}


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

    values, expected = profiles.server_terminal_env(), {
        "TERMINAL_ENV": "docker",  # the server profile's config.yaml over the launcher
        "TERMINAL_TIMEOUT": "60",  # its config.yaml over its .env, as at startup
        "TERMINAL_CWD": "/from-env",  # its .env (not the other chat's value in os.environ)
        "TERMINAL_SSH_HOST": "h",  # the launcher's, nothing else sets it
        "TERMINAL_EMPTY": "",  # set but blank, as the server's environment has it
    }
    assert _pick(values, expected) == expected
    assert "OTHER" not in values


def test_server_values_follow_a_process_wide_profile_switch(tmp_path, monkeypatch):
    root = _profile_home(tmp_path, "root", config="terminal:\n  backend: docker\n")
    other = _profile_home(tmp_path, "other", config="terminal:\n  backend: modal\n")
    active = {"home": root}
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: active["home"])
    monkeypatch.setattr(profiles, "operator_env", lambda: {})
    assert profiles.server_terminal_env()["TERMINAL_ENV"] == "docker"
    active["home"] = other
    assert profiles.server_terminal_env()["TERMINAL_ENV"] == "modal"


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


def test_a_server_that_serves_one_profile_only_runs_as_it(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "_is_isolated_profile_mode", lambda: True)
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(tmp_path / "only"))
    monkeypatch.setattr(profiles, "_active_profile", "other")
    assert profiles._server_profile_home() == tmp_path / "only"


def test_the_profile_the_server_runs_as_is_recognised_through_a_link(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.terminal_env")
    home = _profile_home(tmp_path, "real", config=LOCAL, dotenv="TERMINAL_ENV=docker\n")
    link = tmp_path / "link"
    link.symlink_to(home, target_is_directory=True)
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: home)
    assert profiles.turn_terminal_env(link, {})["TERMINAL_ENV"] == "local"  # its config.yaml over its .env


def test_an_agent_without_refs_read_from_still_applies_the_config(tmp_path, monkeypatch):
    refs = pytest.importorskip("hermes_cli.config_env_refs")
    monkeypatch.delattr(refs, "refs_read_from")
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: tmp_path / "server")
    work = _profile_home(tmp_path, "work", config="terminal:\n  backend: docker\n")
    assert profiles.turn_terminal_env(work, {})["TERMINAL_ENV"] == "docker"


def test_the_profile_the_server_runs_as_applies_config_over_env(tmp_path, monkeypatch):
    # Measured on master, for the default profile and for a server started as a named one.
    pytest.importorskip("terminal_backends.terminal_scope")
    home = _profile_home(
        tmp_path, "work", config="terminal:\n  backend: docker\n  timeout: 60\n",
        dotenv="TERMINAL_ENV=local\nTERMINAL_TIMEOUT=90\n")
    managed = _profile_home(tmp_path, "managed", config="terminal:\n  timeout: 30\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(profiles, "operator_env", lambda: {})

    def seen(server_home):
        monkeypatch.setattr(profiles, "_server_profile_home", lambda: server_home)
        values = profiles.turn_terminal_env(home, profiles.server_terminal_env())
        return values["TERMINAL_ENV"], values["TERMINAL_TIMEOUT"]

    assert seen(home) == ("docker", "30")
    # In another profile the .env wins over its config.yaml; the administrator wins over both.
    assert seen(tmp_path) == ("local", "30")


def test_the_administrators_container_variables_add_to_the_profiles(tmp_path, monkeypatch):
    pytest.importorskip("terminal_backends.terminal_scope")
    home = _profile_home(tmp_path, "server", config="terminal:\n  docker_env:\n    A: '1'\n")
    managed = _profile_home(tmp_path, "managed", config="terminal:\n  docker_env:\n    B: '2'\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: home)
    monkeypatch.setattr(profiles, "operator_env", lambda: {})
    values = profiles.server_terminal_env()
    assert json.loads(values["TERMINAL_DOCKER_ENV"]) == {"A": "1", "B": "2"}


def test_the_administrators_config_goes_over_a_named_profiles(tmp_path, monkeypatch):
    pytest.importorskip("terminal_backends.terminal_scope")
    server = _profile_home(
        tmp_path, "server", dotenv="TERMINAL_TIMEOUT=30\n", config="terminal:\n  docker_env:\n    S: server\n")
    work = _profile_home(
        tmp_path, "work", dotenv="IMG=own\nTERMINAL_DOCKER_IMAGE=own\n",
        config="terminal:\n  docker_network: true\n  timeout: 60\n  docker_env:\n    A: own\n    B: own\n")
    managed = _profile_home(tmp_path, "managed", config=(
        "terminal:\n  docker_network: false\n  docker_image: ${IMG}\n  timeout: null\n  docker_env:\n    B: admin\n"))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: server)
    monkeypatch.setattr(profiles, "operator_env", lambda: {"IMG": "launcher"})
    monkeypatch.setenv("IMG", "launcher")  # what an Agent without refs_read_from reads
    values = profiles.turn_terminal_env(work, profiles.server_terminal_env())
    assert values["TERMINAL_DOCKER_NETWORK"].lower() == "false"
    assert values["TERMINAL_DOCKER_IMAGE"] == "launcher"  # the profile's .env doesn't change the reference
    assert values["TERMINAL_TIMEOUT"] == "60"  # a null sets nothing
    assert json.loads(values["TERMINAL_DOCKER_ENV"]) == {"A": "own", "B": "admin"}


def test_an_administrators_setting_that_goes_away_stays_only_where_the_profile_sets_none(tmp_path, monkeypatch):
    pytest.importorskip("terminal_backends.terminal_scope")
    managed = _profile_home(tmp_path, "managed", dotenv="TERMINAL_ENV=docker\nTERMINAL_TIMEOUT=77\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: tmp_path / "server")
    monkeypatch.setattr(profiles, "operator_env", lambda: {})
    work = _profile_home(tmp_path, "work", dotenv="TERMINAL_ENV=local\n")
    expected = {"TERMINAL_ENV": "docker", "TERMINAL_TIMEOUT": "77"}
    assert _pick(profiles.turn_terminal_env(work, profiles.server_terminal_env()), expected) == expected
    (managed / ".env").unlink()
    expected["TERMINAL_ENV"] = "local"
    assert _pick(profiles.turn_terminal_env(work, profiles.server_terminal_env()), expected) == expected


def test_a_switch_while_the_administrators_settings_are_read_isnt_undone(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: tmp_path / "server")
    profiles.server_terminal_env()

    def read_during_a_switch(_home, _refs):
        profiles._server_terminal_cache.clear()  # as _reload_dotenv() does
        return {}

    monkeypatch.setattr(profiles, "_administrator_terminal_env", read_during_a_switch)
    profiles._administrator_settings()
    assert profiles._server_terminal_cache == {}


@pytest.mark.parametrize("profile", ["server", "work"])
@pytest.mark.parametrize("last", ["edited", "gone", "broken"])
@pytest.mark.parametrize("name,setting", [
    (".env", "TERMINAL_ENV={}\nTERMINAL_DOCKER_IMAGE={}\n"),
    ("config.yaml", "terminal:\n  backend: {}\n  docker_image: {}\n"),
])
def test_an_administrators_edit_while_the_server_runs_reaches_every_profile(
    tmp_path, monkeypatch, name, setting, last, profile
):
    pytest.importorskip("terminal_backends.terminal_scope")
    own = {"config": MODAL, "dotenv": "TERMINAL_ENV=modal\n"}
    homes = {name: _profile_home(tmp_path, name, **own) for name in ("server", "work")}
    server, chat, managed = homes["server"], homes[profile], _profile_home(tmp_path, "managed")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: server)
    monkeypatch.setattr(profiles, "operator_env", lambda: {})
    for backend, image in (("local", "one"), ("docker", "second")):
        (managed / name).write_text(setting.format(backend, image), encoding="utf-8")
        values = profiles.turn_terminal_env(chat, profiles.server_terminal_env())
        assert (values["TERMINAL_ENV"], values["TERMINAL_DOCKER_IMAGE"]) == (backend, image)
    if profile == "work":
        assert values["TERMINAL_DOCKER_IMAGE_PINNED"] == "1"
    if last == "edited":
        return
    (managed / name).unlink()
    if last == "broken":
        (managed / name).mkdir()  # can't be read, whatever user runs the tests
    values = profiles.turn_terminal_env(chat, profiles.server_terminal_env())
    # The profile's own setting applies again; one it doesn't have stays, as in the server's environment.
    assert (values["TERMINAL_ENV"], values["TERMINAL_DOCKER_IMAGE"]) == ("modal", "second")


def test_an_administrators_reference_takes_the_servers_value_not_the_live_environments(tmp_path, monkeypatch):
    pytest.importorskip("terminal_backends.terminal_scope")
    pytest.importorskip("hermes_cli.config_env_refs")
    from hermes_cli import config_env_refs

    if not hasattr(config_env_refs, "refs_read_from"):
        pytest.skip("this Agent reads references from os.environ")
    server = _profile_home(tmp_path, "server", dotenv="IMG=server\n")
    managed = _profile_home(tmp_path, "managed", config="terminal:\n  docker_image: ${IMG}\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: server)
    monkeypatch.setattr(profiles, "operator_env", lambda: {})
    work = _profile_home(tmp_path, "work", dotenv="IMG=own\n")
    profiles.server_terminal_env()
    monkeypatch.setenv("IMG", "another-chat")
    assert profiles.turn_terminal_env(work, profiles.server_terminal_env())["TERMINAL_DOCKER_IMAGE"] == "server"


def test_a_backend_the_launcher_read_from_a_named_profile_still_reaches_the_others(tmp_path, monkeypatch):
    # ctl.sh exports the .env of the profile it starts from; operator_env() leaves those values out.
    from api import paths

    monkeypatch.setattr(profiles, "_server_profile_home", lambda: tmp_path / "server")
    monkeypatch.setattr(paths, "STARTUP_ENV", {"TERMINAL_ENV": "docker", "ISSUE_NAMED_VALUE": "x"})
    monkeypatch.setattr(profiles, "operator_env", lambda: {})
    assert profiles.server_terminal_env()["TERMINAL_ENV"] == "docker"
    assert "ISSUE_NAMED_VALUE" not in profiles._server_terminal_settings(tmp_path / "server")[0]


def test_the_administrators_variables_replace_a_broken_setting(tmp_path, monkeypatch):
    pytest.importorskip("terminal_backends.terminal_scope")
    managed = _profile_home(tmp_path, "managed", config="terminal:\n  docker_env:\n    B: admin\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: tmp_path / "server")
    work = _profile_home(tmp_path, "work", dotenv="TERMINAL_DOCKER_ENV={broken\n")
    values = profiles.turn_terminal_env(work, profiles.server_terminal_env())
    assert json.loads(values["TERMINAL_DOCKER_ENV"]) == {"B": "admin"}


def test_server_values_include_what_only_the_agent_reads(tmp_path, monkeypatch):
    env_loader = pytest.importorskip("hermes_cli.env_loader")
    pytest.importorskip("hermes_cli.terminal_env")
    home = _profile_home(
        tmp_path, "server", config="terminal:\n  docker_network: false\n",
        dotenv="TERMINAL_TIMEOUT=90\nTERMINAL_SSH_HOST=env\nTERMINAL_SSH_USER=env\n")
    managed = _profile_home(tmp_path, "managed", dotenv="TERMINAL_SSH_USER=managed\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: home)
    monkeypatch.setattr(profiles, "operator_env", lambda: {"TERMINAL_ENV": ""})
    supplied = {"TERMINAL_ENV": "docker", "TERMINAL_TIMEOUT": "5", "TERMINAL_SSH_HOST": "over", "TERMINAL_SSH_USER": "over"}
    monkeypatch.setattr(env_loader, "get_secret_source_values", lambda _home: dict(supplied))
    monkeypatch.setattr(
        env_loader, "get_secret_source_record",
        lambda _home: (dict(supplied), frozenset({"TERMINAL_SSH_HOST", "TERMINAL_SSH_USER"})), raising=False)
    values, expected = profiles.server_terminal_env(), {
        "TERMINAL_ENV": "docker",  # a configured secret source where the launcher's is blank
        "TERMINAL_TIMEOUT": "90",  # the .env over the source
        "TERMINAL_SSH_HOST": "over",  # a source set to override, over the .env
        "TERMINAL_SSH_USER": "managed",  # the administrator's .env over both
        "TERMINAL_DOCKER_NETWORK": "False",  # a setting WebUI itself doesn't mirror
    }
    assert _pick(values, expected) == expected


def test_server_values_are_read_when_the_turn_starts(monkeypatch):
    calls = []
    monkeypatch.setattr(streaming, "_agent_terminal_scope_module", lambda: _stand_in({}, calls))
    monkeypatch.setattr(profiles, "server_terminal_env", lambda: {"TERMINAL_ENV": "docker"})
    monkeypatch.setattr(profiles, "turn_terminal_env", lambda home, server: dict(server))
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


class _Unavailable(RuntimeError):
    """The Agent's refusal: its text names the file and quotes the line it can't read."""


def _stand_in(policy, calls, *, set_raises=None, prepare_raises=None):
    mod = types.SimpleNamespace(TerminalPolicyUnavailable=_Unavailable)

    def prepare(home, env_overlay=None):
        calls.append(("prepare", home, dict(env_overlay or {})))
        if prepare_raises is not None:
            raise prepare_raises
        return dict(policy)

    def set_scope(mapping, profile_home=None):
        calls.append(("set", dict(mapping), profile_home))
        if set_raises is not None:
            raise set_raises
        return "token"

    mod.build_profile_terminal_scope = prepare
    mod.set_terminal_scope = set_scope
    mod.reset_terminal_scope = lambda token: calls.append(("reset", token))
    return mod


def test_policy_is_the_lone_chat_values_with_the_workspace_last(monkeypatch):
    calls, seen = [], []
    monkeypatch.setattr(
        streaming, "_agent_terminal_scope_module", lambda: _stand_in({"TERMINAL_ENV": "modal"}, calls))

    def lone_chat_values(home, server):
        seen.append((home, dict(server)))
        return {"TERMINAL_ENV": "docker", "TERMINAL_CWD": "/profile-cwd"}

    monkeypatch.setattr(profiles, "turn_terminal_env", lone_chat_values)
    server = {"TERMINAL_ENV": "docker", "TERMINAL_SHELL_ONLY": "1"}

    monkeypatch.setattr(profiles, "server_terminal_env", lambda: server)
    mod, token = streaming._install_turn_terminal_scope("/home/work", "/workspace")

    assert token == "token"
    # The Agent's builder checks the profile's files; its own values are not used.
    assert calls[0] == ("prepare", "/home/work", server)
    assert seen == [(Path("/home/work"), server)]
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
        lambda _home: ({"TERMINAL_DOCKER_IMAGE": "raw", "OPENAI_API_KEY": "not-terminal"}, {}, {}),
    )
    server = {"TERMINAL_ENV": "ssh", "TERMINAL_SHELL_ONLY": "1"}

    assert profiles.turn_terminal_env(home, server) == {
        "TERMINAL_ENV": "docker",  # .env over config.yaml
        "TERMINAL_TIMEOUT": "60",  # config.yaml over the server
        "TERMINAL_DOCKER_IMAGE": "raw",  # as the Agent reads the .env
        "TERMINAL_DOCKER_IMAGE_PINNED": "1",  # the profile's own image
        "TERMINAL_SHELL_ONLY": "1",  # the server's, nothing else sets it
    }


def test_the_profile_the_server_runs_as_puts_its_current_settings_over_the_servers(tmp_path, monkeypatch):
    home = _profile_home(tmp_path, "root", config="terminal:\n  timeout: 60\n")
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: home)
    server = {"TERMINAL_ENV": "docker", "TERMINAL_SHELL_ONLY": "1", "TERMINAL_TIMEOUT": "30"}
    values = profiles.turn_terminal_env(home, server)
    assert _pick(values, server) == {**server, "TERMINAL_TIMEOUT": "60"}


@pytest.mark.parametrize("change", ["unreadable", "gone"])
@pytest.mark.parametrize("name", [".env", "config.yaml"])
def test_a_server_file_that_goes_away_later_doesnt_change_what_other_profiles_start_from(
    tmp_path, monkeypatch, name, change
):
    # As on master, where the server's environment has them since startup.
    if name == ".env":
        pytest.importorskip("hermes_cli.env_loader")
    server = _profile_home(tmp_path, "server", **(
        {"dotenv": "TERMINAL_ENV=docker\n"} if name == ".env" else {"config": "terminal:\n  backend: docker\n"}))
    work = _profile_home(tmp_path, "work")
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: server)
    assert profiles.turn_terminal_env(work, profiles.server_terminal_env())["TERMINAL_ENV"] == "docker"
    (server / name).unlink()
    if change == "unreadable":
        (server / name).mkdir()  # can't be read, whatever user runs the tests
    assert profiles.turn_terminal_env(work, profiles.server_terminal_env())["TERMINAL_ENV"] == "docker"
    if change == "gone":  # the Agent itself keeps the last config.yaml it could read
        profiles._reload_dotenv(server)  # a process-wide profile switch reads the files again
        assert profiles.server_terminal_env().get("TERMINAL_ENV") != "docker"


@pytest.mark.parametrize("ref", ["${HOME}", "${env:HOME}", "${env:WORK_ONLY}"])
def test_a_named_profiles_config_references_resolve_as_the_agent_resolves_them(tmp_path, monkeypatch, ref):
    pytest.importorskip("hermes_cli.config_env_refs")
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: tmp_path / "server")
    monkeypatch.setattr(profiles, "operator_env", lambda: {"HOME": "/launcher"})
    work = _profile_home(
        tmp_path, "work", dotenv="WORK_ONLY=/launcher\n", config=f'terminal:\n  ssh_key: "{ref}/.ssh/id"\n')
    assert profiles.turn_terminal_env(work, {})["TERMINAL_SSH_KEY"] == "/launcher/.ssh/id"


def test_a_named_profiles_config_reference_takes_the_value_the_agent_reads(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.config_env_refs")
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: tmp_path / "server")
    work = _profile_home(tmp_path, "work", dotenv="IMG=mine # note\n", config="terminal:\n  docker_image: ${IMG}\n")
    assert profiles.turn_terminal_env(work, {})["TERMINAL_DOCKER_IMAGE"] == "mine"


def test_a_named_profiles_config_reference_ignores_the_live_environment(tmp_path, monkeypatch):
    # While another chat runs, the environment holds that chat's values.
    pytest.importorskip("hermes_cli.config_env_refs")
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: tmp_path / "server")
    monkeypatch.setattr(profiles, "operator_env", lambda: {})
    monkeypatch.setenv("WEBUI_TEST_LIVE", "another chat's")
    work = _profile_home(tmp_path, "work", config="terminal:\n  docker_image: ${WEBUI_TEST_LIVE}\n")
    assert profiles.turn_terminal_env(work, {})["TERMINAL_DOCKER_IMAGE"] == "${WEBUI_TEST_LIVE}"


@pytest.mark.parametrize("key,name", [
    ("local_persistent", "TERMINAL_LOCAL_PERSISTENT"),
    ("ssh_persistent", "TERMINAL_SSH_PERSISTENT"),
    ("singularity_image", "TERMINAL_SINGULARITY_IMAGE"),
])
@pytest.mark.parametrize("in_dotenv", [False, True])
@pytest.mark.parametrize("server_runs_as_it", [True, False])
def test_a_setting_only_webui_passes_on_is_kept(tmp_path, monkeypatch, server_runs_as_it, in_dotenv, key, name):
    pytest.importorskip("hermes_cli.terminal_env")
    dotenv, value = (f"{name}=from-dotenv\n", "from-dotenv") if in_dotenv else (None, "from-config")
    home = _profile_home(tmp_path, "work", config=f"terminal:\n  {key}: from-config\n", dotenv=dotenv)
    other = tmp_path / "server"
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: home if server_runs_as_it else other)
    server = {**profiles.server_terminal_env(), name: "from-server"}
    values = profiles.turn_terminal_env(home, server)  # the profile's own setting goes over the server's
    assert values[name] == value
    if server_runs_as_it:  # another profile's chat doesn't start from its config.yaml's, as on master
        values = profiles.turn_terminal_env(_profile_home(tmp_path, "third"), profiles.server_terminal_env())
        assert values.get(name) == (value if in_dotenv else None)


@pytest.mark.parametrize("older,backend", [("docker", "local"), ("local", "docker")])
def test_a_named_profiles_older_env_type_wins_over_backend(tmp_path, monkeypatch, older, backend):
    # As on master (get_profile_runtime_env).
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: tmp_path / "server")
    work = _profile_home(tmp_path, "work", config=f"terminal:\n  backend: {backend}\n  env_type: {older}\n")
    assert profiles.turn_terminal_env(work, {})["TERMINAL_ENV"] == older


@pytest.mark.parametrize("own,pinned", [("TERMINAL_DOCKER_IMAGE=img\n", "1"), ("", "0")])
def test_a_named_profiles_own_image_counts_as_its_choice(tmp_path, monkeypatch, own, pinned):
    pytest.importorskip("hermes_cli.env_loader")
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: tmp_path / "server")
    work = _profile_home(tmp_path, "work", dotenv=own + "OTHER=1\n")
    server = {"TERMINAL_DOCKER_IMAGE": "img", "TERMINAL_DOCKER_IMAGE_PINNED": "0"}
    assert profiles.turn_terminal_env(work, server)["TERMINAL_DOCKER_IMAGE_PINNED"] == pinned


@pytest.mark.parametrize("key,name", [("backend", "TERMINAL_ENV"), ("docker_network", "TERMINAL_DOCKER_NETWORK")])
def test_a_reference_nothing_sets_is_not_replaced_by_another_setting(tmp_path, monkeypatch, key, name):
    # As on master: the chat must not move to this machine, or get the network, because of a typo.
    pytest.importorskip("hermes_cli.terminal_env")
    home = _profile_home(tmp_path, "work", config=f"terminal:\n  {key}: {UNSET}\n")
    monkeypatch.delenv("WEBUI_TEST_UNSET_VALUE", raising=False)
    monkeypatch.setattr(profiles, "_agent_dotenv_layers", lambda _home: ({}, {}, {}))
    assert profiles.turn_terminal_env(home, {name: "local"})[name] == UNSET


@pytest.mark.parametrize("text,line,place", [
    ("cannot parse /home/work/config.yaml: line 7: db: 'Quoted-Text", 6, "(/home/work/config.yaml, line 7)"),
    ("cannot read /home/work/.env: Quoted-Text", None, "(/home/work/.env)"),
    ("something else: Quoted-Text", None, "(its config.yaml or .env)"),
], ids=["yaml", "env", "other"])
def test_unreadable_profile_settings_refuse_the_turn_and_name_the_place_only(monkeypatch, caplog, text, line, place):
    calls = []
    error = _Unavailable(text)
    if line is not None:
        error.__cause__ = ValueError()
        error.__cause__.problem_mark = types.SimpleNamespace(line=line)
    monkeypatch.setattr(streaming, "_agent_terminal_scope_module", lambda: _stand_in({}, calls, prepare_raises=error))
    monkeypatch.setattr(profiles, "server_terminal_env", lambda: {})
    with pytest.raises(streaming.TurnTerminalPolicyUnavailable) as raised:
        streaming._install_turn_terminal_scope("/home/work", "/workspace")
    assert place in str(raised.value)
    assert "Quoted-Text" not in str(raised.value) + caplog.text
    assert [call[0] for call in calls] == ["prepare"]


def test_agent_without_terminal_policies_keeps_the_environment(monkeypatch):
    monkeypatch.setattr(streaming, "_agent_terminal_scope_module", lambda: None)
    monkeypatch.setattr(profiles, "server_terminal_env", lambda: {"TERMINAL_ENV": "docker"})
    assert streaming._install_turn_terminal_scope("/home/work", "/w") == (None, None)
    streaming._reset_turn_terminal_scope(None, None)  # a no-op


def test_agent_module_without_every_function_counts_as_missing(monkeypatch):
    partial = types.ModuleType("terminal_backends.terminal_scope")
    partial.build_profile_terminal_scope = lambda *a, **k: {}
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
    if not hasattr(ts, "build_profile_terminal_scope"):
        pytest.skip("the installed Agent has no per-context terminal policies")
    for name in _LAZY_AGENT_MODULES:
        try:
            importlib.import_module(name)
        except Exception as exc:  # pragma: no cover - depends on the Agent
            pytest.skip(f"Agent module {name} is not importable: {exc}")
    real_hermes_cli = sys.modules["hermes_cli"]

    from api import profiles

    real_runtime_env = profiles.get_profile_runtime_env
    real_home_override = profiles._resolve_hermes_home_override
    saved_terminal_env = _terminal_env_snapshot()
    for key in saved_terminal_env:
        os.environ.pop(key, None)

    harness = request.getfixturevalue("turn_harness")
    # The harness stands in for provider resolution with a fake hermes_cli
    # package; the policy builder needs the real one (its runtime_provider
    # submodule stays faked in sys.modules).
    monkeypatch.setitem(sys.modules, "hermes_cli", real_hermes_cli)
    monkeypatch.setattr(profiles, "get_profile_runtime_env", real_runtime_env)
    monkeypatch.setattr(profiles, "_resolve_hermes_home_override", real_home_override)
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
MODAL = "terminal:\n  backend: modal\n"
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
        config=f"terminal:\n  backend: {UNSET}\n", dotenv=None, backends=(UNSET, UNSET),
    ),
    "config_timeout_unresolved": dict(
        config=f"terminal:\n  backend: docker\n  timeout: {UNSET}\n", dotenv=None,
        backends=("docker", "docker"), timeout=UNSET,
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


def test_real_lone_chat_takes_the_administrators_env_last(real_turns, monkeypatch, tmp_path):
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / ".env").write_text("TERMINAL_ENV=docker\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    work = real_turns.add("work", config=LOCAL, dotenv="TERMINAL_ENV=local\n")
    real_turns.start(work)
    real_turns.finish(work)
    _assert_runs(real_turns.seen(work), "docker", work.workspace)



@pytest.mark.parametrize("dotenv", [None, "TERMINAL_ENV=local\n"], ids=["config", "env"])
@pytest.mark.parametrize("profile", ["default", "named"])
def test_real_lone_chat_takes_the_administrators_terminal_settings_last(
    real_turns, monkeypatch, tmp_path, profile, dotenv
):
    # The Agent's rule for every profile: what the administrator sets can't be changed below it.
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "config.yaml").write_text(DOCKER, encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    chat = real_turns.add(
        "default" if profile == "default" else "work", config=LOCAL, dotenv=dotenv, root=profile == "default",
    )
    real_turns.start(chat)
    real_turns.finish(chat)
    _assert_runs(real_turns.seen(chat), "docker", chat.workspace)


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


def test_env_file_references_resolve_from_the_files_then_the_servers_then_the_launcher(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.env_loader")
    server = _profile_home(tmp_path, "server", dotenv="IMG=server\nWEBUI_TEST_SERVER=server\n")
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: server)
    home = _profile_home(tmp_path, "work", dotenv=(
        "TERMINAL_SSH_PORT=${WEBUI_TEST_SERVER}\nTERMINAL_MODAL_IMAGE=${IMG}\n"
        "IMG=own\nTERMINAL_DOCKER_IMAGE=${IMG}\nTERMINAL_SSH_HOST=${WEBUI_TEST_LAUNCHER}\n"
        "TERMINAL_SSH_USER=${WEBUI_TEST_OTHER_CHAT}\nTERMINAL_CWD=${WEBUI_TEST_NONE:-/fallback}\n"))
    monkeypatch.setattr(profiles, "operator_env", lambda: {"WEBUI_TEST_LAUNCHER": "launcher"})
    monkeypatch.setenv("WEBUI_TEST_OTHER_CHAT", "another chat's value")
    values, _managed, _lookup = profiles._agent_dotenv_layers(home)
    assert {k: v for k, v in values.items() if v and k.startswith("TERMINAL_")} == {
        "TERMINAL_DOCKER_IMAGE": "own", "TERMINAL_SSH_HOST": "launcher", "TERMINAL_CWD": "/fallback",
        "TERMINAL_MODAL_IMAGE": "own",  # set further down
        "TERMINAL_SSH_PORT": "server",
    }


def test_a_config_reference_takes_the_launchers_value_when_no_file_sets_it(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.config_env_refs")
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: tmp_path / "server")
    monkeypatch.setattr(profiles, "operator_env", lambda: {"WEBUI_TEST_LAUNCHER": "launcher"})
    monkeypatch.delenv("WEBUI_TEST_LAUNCHER", raising=False)
    home = _profile_home(tmp_path, "work", config="terminal:\n  docker_image: ${WEBUI_TEST_LAUNCHER}\n")
    assert profiles.turn_terminal_env(home, {})["TERMINAL_DOCKER_IMAGE"] == "launcher"


def test_a_profiles_settings_only_the_agent_knows_are_kept(tmp_path):
    pytest.importorskip("hermes_cli.terminal_env")
    # A reference takes the profile's own .env, like any other setting of its config.yaml.
    home = _profile_home(tmp_path, "work", config=DOCKER + "  docker_network: ${NET}\n", dotenv="NET=false\n")
    assert profiles.turn_terminal_env(home, {})["TERMINAL_DOCKER_NETWORK"].lower() == "false"


def _secret_sources(monkeypatch, env_loader, supplied, overriding=()):
    monkeypatch.setattr(env_loader, "hydrate_profile_secret_sources", lambda _home: None, raising=False)
    monkeypatch.setattr(env_loader, "get_secret_source_values", lambda _home: dict(supplied))
    monkeypatch.setattr(
        env_loader, "get_secret_source_record", lambda _home: (dict(supplied), frozenset(overriding)), raising=False)


def test_a_profiles_secret_source_set_to_override_wins_over_its_files(tmp_path, monkeypatch):
    env_loader = pytest.importorskip("hermes_cli.env_loader")
    if not hasattr(env_loader, "get_secret_source_record"):
        pytest.skip("the installed Agent doesn't say which values override")
    supplied = {"TERMINAL_ENV": "docker", "TERMINAL_TIMEOUT": "5", "TERMINAL_SSH_HOST": "source"}
    _secret_sources(monkeypatch, env_loader, supplied, {"TERMINAL_ENV"})
    home = _profile_home(tmp_path, "work", config=LOCAL, dotenv="TERMINAL_TIMEOUT=90\n")
    values = profiles.turn_terminal_env(home, {"TERMINAL_SSH_HOST": ""})
    expected = {"TERMINAL_ENV": "docker", "TERMINAL_TIMEOUT": "90", "TERMINAL_SSH_HOST": "source"}
    assert _pick(values, expected) == expected


def test_an_image_from_a_profiles_secret_source_counts_as_its_choice(tmp_path, monkeypatch):
    env_loader = pytest.importorskip("hermes_cli.env_loader")
    _secret_sources(monkeypatch, env_loader, {"TERMINAL_DOCKER_IMAGE": "source"}, overriding=("TERMINAL_DOCKER_IMAGE",))
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: tmp_path / "server")
    server = {"TERMINAL_DOCKER_IMAGE": "img", "TERMINAL_DOCKER_IMAGE_PINNED": "0"}
    values = profiles.turn_terminal_env(_profile_home(tmp_path, "work"), server)
    assert _pick(values, server) == {"TERMINAL_DOCKER_IMAGE": "source", "TERMINAL_DOCKER_IMAGE_PINNED": "1"}


def test_a_profiles_secret_sources_are_read_before_its_first_chat(tmp_path, monkeypatch):
    env_loader = pytest.importorskip("hermes_cli.env_loader")
    if not hasattr(env_loader, "hydrate_profile_secret_sources"):
        pytest.skip("the installed Agent reads them another way")
    work, supplied = _profile_home(tmp_path, "work"), {}

    def fetch(home):
        if home == work:
            supplied[home] = {"TERMINAL_ENV": "docker"}

    monkeypatch.setattr(env_loader, "get_secret_source_values", lambda home: dict(supplied.get(home, {})))
    monkeypatch.setattr(
        env_loader, "get_secret_source_record", lambda home: (dict(supplied.get(home, {})), frozenset()), raising=False)
    monkeypatch.setattr(env_loader, "hydrate_profile_secret_sources", fetch)
    forgotten = []
    monkeypatch.setattr(env_loader, "reset_secret_source_cache", forgotten.append)
    assert profiles.turn_terminal_env(work, {})["TERMINAL_ENV"] == "docker"
    # Only the server's own profile needs the Agent's load after this; another would be read in every chat.
    assert forgotten == []


def test_the_server_profiles_new_secret_source_still_reaches_the_servers_environment(tmp_path, monkeypatch):
    env_loader = pytest.importorskip("hermes_cli.env_loader")
    pytest.importorskip("agent.secret_sources.command")
    if not hasattr(env_loader, "hydrate_profile_secret_sources"):
        pytest.skip("this Agent reads secret sources at startup only")
    helper = tmp_path / "helper.sh"
    helper.write_text("#!/bin/sh\necho ISSUE_SOURCE_VALUE=from-source\necho TERMINAL_ENV=docker\n", encoding="utf-8")
    helper.chmod(0o700)
    home = _profile_home(
        tmp_path, "server", config=f"secrets:\n  command:\n    enabled: true\n    command: {helper}\n")
    for name in ("ISSUE_SOURCE_VALUE", "TERMINAL_ENV"):
        monkeypatch.setenv(name, "x")  # so that both are restored afterwards
        monkeypatch.delenv(name)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: home)
    monkeypatch.setattr(profiles, "operator_env", lambda: {})
    try:
        for _chat in range(2):  # the first read, then one after the Agent's own load
            assert profiles.turn_terminal_env(home, profiles.server_terminal_env())["TERMINAL_ENV"] == "docker"
            env_loader.load_hermes_dotenv(hermes_home=home)  # as the chat does when it starts its MCP servers
            assert os.environ.get("ISSUE_SOURCE_VALUE") == "from-source"
    finally:
        env_loader.reset_secret_source_cache(home)


@pytest.mark.parametrize("dotenv,backend", [(None, "docker"), ("TERMINAL_TIMEOUT=9\n", "local")], ids=["no env", "env"])
def test_the_agent_checkouts_env_file_counts_as_when_the_agent_loads_it(tmp_path, monkeypatch, dotenv, backend):
    env_loader = pytest.importorskip("hermes_cli.env_loader")
    if not hasattr(env_loader, "resolve_home_dotenv_layers"):
        pytest.skip("the installed Agent has no per-home .env resolver")
    startup = pytest.importorskip("hermes_cli._startup_fast")
    checkout = _profile_home(tmp_path, "checkout", dotenv="TERMINAL_ENV=docker\nTERMINAL_SSH_HOST=checkout\n")
    monkeypatch.setattr(startup, "project_root_str", lambda: str(checkout))
    home = _profile_home(tmp_path, "work", dotenv=dotenv)
    values = profiles.turn_terminal_env(home, {"TERMINAL_ENV": "local"})
    # Without a .env of its own the profile takes it; with one, it only fills what nothing else sets.
    assert (values["TERMINAL_ENV"], values["TERMINAL_SSH_HOST"]) == (backend, "checkout")


def test_hermes_home_in_an_env_file_is_the_profiles_own_folder(tmp_path, monkeypatch):
    env_loader = pytest.importorskip("hermes_cli.env_loader")
    if not hasattr(env_loader, "resolve_home_dotenv_layers"):
        pytest.skip("the installed Agent has no per-home .env resolver")
    monkeypatch.setattr(profiles, "operator_env", lambda: {"HERMES_HOME": "/server-home"})
    home = _profile_home(tmp_path, "work", dotenv="TERMINAL_SSH_KEY=${HERMES_HOME}/id\n")
    assert profiles.turn_terminal_env(home, {})["TERMINAL_SSH_KEY"] == f"{home}/id"


@pytest.mark.parametrize("server_runs_as_it", [True, False])
def test_hermes_home_in_a_config_file_is_the_profiles_own_folder(tmp_path, monkeypatch, server_runs_as_it):
    env_refs = pytest.importorskip("hermes_cli.config_env_refs")
    if not hasattr(env_refs, "refs_read_from"):
        pytest.skip("the installed Agent reads references from the process environment")
    home = _profile_home(tmp_path, "work", config="terminal:\n  ssh_key: ${HERMES_HOME}/id\n")
    monkeypatch.setattr(profiles, "operator_env", lambda: {"HERMES_HOME": "/server-home"})
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: home if server_runs_as_it else tmp_path / "server")
    values = profiles.turn_terminal_env(home, profiles.server_terminal_env())
    assert values["TERMINAL_SSH_KEY"] == f"{home}/id"


@pytest.mark.parametrize("config,dotenv", [
    ('terminal:\n  ssh_key: ""\n', None),
    (None, "TERMINAL_SSH_KEY=\n"),
], ids=["config", "env"])
def test_a_setting_a_profile_leaves_blank_clears_the_servers(tmp_path, monkeypatch, config, dotenv):
    if dotenv:
        env_loader = pytest.importorskip("hermes_cli.env_loader")
        if not hasattr(env_loader, "resolve_home_dotenv_layers"):
            pytest.skip("the installed Agent has no per-home .env resolver")
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: tmp_path / "server")
    work = _profile_home(tmp_path, "work", config=config, dotenv=dotenv)
    server = {"TERMINAL_ENV": "ssh", "TERMINAL_SSH_KEY": "/srv/key"}
    values = profiles.turn_terminal_env(work, server)
    assert _pick(values, server) == {"TERMINAL_ENV": "ssh", "TERMINAL_SSH_KEY": ""}


def test_a_setting_the_server_profile_leaves_blank_clears_the_launchers(tmp_path, monkeypatch):
    home = _profile_home(tmp_path, "server", config='terminal:\n  ssh_key: ""\n')
    monkeypatch.setattr(profiles, "_server_profile_home", lambda: home)
    monkeypatch.setattr(profiles, "operator_env", lambda: {"TERMINAL_SSH_KEY": "/launcher/key"})
    assert profiles.server_terminal_env()["TERMINAL_SSH_KEY"] == ""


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


def test_real_streaming_turn_leaves_no_policy_bound_in_its_thread(real_turns):
    ts = importlib.import_module("terminal_backends.terminal_scope")
    work = real_turns.add("work", config=DOCKER)
    work.gate.proceed.set()
    left = []

    def run():
        streaming._run_agent_streaming(
            session_id=work.sid, msg_text="hello", model="test-model", model_provider="test-provider",
            workspace=work.workspace, stream_id=work.stream_id,
        )
        left.append(ts.get_terminal_scope())

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(15)
    assert real_turns.seen(work)["backend"] == "docker"
    assert left == [None]


# Line numbers that are also a provider's status codes.
@pytest.mark.parametrize("line", [2, 401, 404, 429])
def test_real_unreadable_profile_config_fails_the_turn_with_a_clear_message(real_turns, caplog, line):
    work = real_turns.add(
        "work", config="# filler\n" * (line - 2) + "terminal: [backend\nzz: 1\n",
        dotenv="WEBUI_TEST_PROFILE_VALUE=work\n",
    )
    before = dict(os.environ)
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
    message = str(errors[-1].get("message", "")) + str(errors[-1].get("details", ""))
    assert "terminal settings" in message and f"config.yaml, line {line})" in message
    assert errors[-1]["type"] == "error" and not errors[-1].get("hint")
    assert "[backend" not in message + caplog.text  # the file's own text stays out
    # The refused turn leaves the server's environment as it found it.
    assert {k for k in before.keys() | os.environ.keys() if before.get(k) != os.environ.get(k)} == set()


def test_real_sync_chat_runs_with_its_profiles_backend(monkeypatch, tmp_path):
    ts = pytest.importorskip("terminal_backends.terminal_scope")
    if not hasattr(ts, "build_profile_terminal_scope"):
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


def test_sync_chat_keeps_its_own_session_key_when_another_chat_starts(monkeypatch, tmp_path):
    pytest.importorskip("approval.context")
    from approval.context import get_current_session_key
    from gateway.session_context import _SESSION_UI_SESSION_ID
    from agent.runtime_cwd import _SESSION_CWD
    from tools.context import propagate_context_to_thread

    seen = []

    def in_tool_thread():
        seen.append((get_current_session_key(default=""), _SESSION_CWD.get(), _SESSION_UI_SESSION_ID.get()))

    class Agent:
        def __init__(self, **_kwargs):
            pass

        def run_conversation(self, **kwargs):
            # What a streamed chat starting now does to the environment.
            monkeypatch.setenv("HERMES_SESSION_KEY", "another-chat")
            thread = threading.Thread(target=propagate_context_to_thread(in_tool_thread))
            thread.start()
            thread.join(10)
            return {
                "messages": [
                    {"role": "user", "content": kwargs["persist_user_message"]},
                    {"role": "assistant", "content": "ok"},
                ],
                "final_response": "ok",
                "completed": True,
            }

    outer = streaming._set_turn_session_identity("before")
    try:
        handler, sid = _drive_sync_chat(monkeypatch, tmp_path, Agent)
        after = get_current_session_key(default="")
    finally:
        streaming._reset_turn_session_identity(outer)
    assert handler.status == 200
    # The return address for background results stays as it was: set to this chat, a finished
    # subagent would start a streamed turn that saves over the synchronous one.
    assert seen == [(sid, str(tmp_path), "before")]
    assert after == "before", "the chat's session key was left bound"


@pytest.mark.parametrize("module_reloaded", [False, True], ids=["same-module", "module-reloaded"])
def test_real_sync_chat_with_unreadable_settings_returns_the_message(monkeypatch, tmp_path, module_reloaded):
    ts = pytest.importorskip("terminal_backends.terminal_scope")
    if not hasattr(ts, "build_profile_terminal_scope"):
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
