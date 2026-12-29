"""Each chat's terminal runs with its own profile's settings, also while chats overlap.

A chat turn mirrors its profile's ``terminal.*`` settings into ``os.environ`` for code that reads the
process environment. The Agent's terminal tool and ``execute_code`` read ``TERMINAL_*`` through its
terminal policy, which falls back to ``os.environ`` when none is bound. Each turn now binds its own.

Tests that need the installed Agent skip without it. The ``real_`` ones drive ``_run_agent_streaming``
and the sync chat route.
"""

from __future__ import annotations

import importlib
import itertools
import json
import os
import queue
import sys
import threading
import types
from pathlib import Path

import pytest

from api import profiles, streaming

DOCKER = "terminal:\n  backend: docker\n"
MODAL = "terminal:\n  backend: modal\n"
LOCAL = "terminal:\n  backend: local\n"
UNSET = "${WEBUI_TEST_UNSET_VALUE}"


# --- The settings a chat gets ------------------------------------------------------


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """Profile folders, a server that runs as ``server``, and what a chat of a profile gets."""
    for name in ("hermes_cli.config_effective", "hermes_cli.config_env_refs", "hermes_cli.env_loader", "hermes_cli.managed_scope", "hermes_cli.terminal_env"):
        pytest.importorskip(name)
    for key in [key for key in os.environ if key.startswith("TERMINAL_")]:
        monkeypatch.delenv(key)
    monkeypatch.delenv("WEBUI_TEST_UNSET_VALUE", raising=False)
    monkeypatch.setattr(profiles, "_server_env", None, raising=False)
    monkeypatch.setattr(profiles, "_admin_settings", {}, raising=False)
    monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set())
    monkeypatch.setattr(profiles, "_active_profile", "server")
    monkeypatch.setattr(profiles, "_resolve_profile_home_for_name", lambda name: tmp_path / name)
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(tmp_path / "admin"))

    class Setup:
        def write(self, name, config=None, dotenv=None):
            (tmp_path / name).mkdir(exist_ok=True)
            for file, text in (("config.yaml", config), (".env", dotenv)):
                if text is not None:
                    (tmp_path / name / file).write_text(text, encoding="utf-8")
            return tmp_path / name

        def chat(self, name="work", chat_env=None):
            return profiles.turn_terminal_env(self.write(name), chat_env)

        def backend(self, name="work"):
            return self.chat(name).get("TERMINAL_ENV")

    return Setup()


def _pick(values, expected):
    return {key: values.get(key) for key in expected}


def test_a_profiles_own_settings_go_over_the_servers(setup, monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setenv("TERMINAL_SSH_HOST", "from-server")
    monkeypatch.setenv("OTHER", "x")
    setup.write(
        "work", config="terminal:\n  backend: local\n  timeout: 60\n  docker_network: false\n",
        dotenv="TERMINAL_ENV=docker\nTERMINAL_DOCKER_IMAGE=own # a comment\nOPENAI_API_KEY=x\n")
    values = setup.chat()
    expected = {
        "TERMINAL_ENV": "docker",  # its .env over its config.yaml
        "TERMINAL_TIMEOUT": "60",
        "TERMINAL_DOCKER_NETWORK": "False",  # a setting only the Agent passes on
        "TERMINAL_DOCKER_IMAGE": "own",  # as the Agent reads the .env
        "TERMINAL_SSH_HOST": "from-server",  # nothing else sets it
    }
    assert _pick(values, expected) == expected
    assert all(key.startswith("TERMINAL_") for key in values)


def test_the_profile_the_server_runs_as_applies_config_over_env(setup):
    # Measured on master. In any other profile the .env wins.
    for name in ("server", "work"):
        setup.write(name, config=DOCKER, dotenv="TERMINAL_ENV=local\n")
    assert (setup.backend("server"), setup.backend("work")) == ("docker", "local")


def test_the_servers_profile_can_be_reached_through_a_link(setup, tmp_path):
    setup.write("server", config=DOCKER, dotenv="TERMINAL_ENV=local\n")
    (tmp_path / "link").symlink_to("server")
    assert setup.backend("link") == "docker"
    profiles.update_server_env(tmp_path / "link" / ".env", "TERMINAL_TIMEOUT", "77")
    assert setup.chat("work")["TERMINAL_TIMEOUT"] == "77"


def test_the_requests_profile_is_not_the_one_the_server_runs_as(setup):
    setup.write("work", config=DOCKER, dotenv="TERMINAL_ENV=local\n")
    profiles.set_request_profile("work")
    try:
        assert setup.backend("work") == "local"
    finally:
        profiles.clear_request_profile()


def test_a_profiles_edit_reaches_its_next_chat(setup):
    for backend in ("docker", "local"):
        for name in ("server", "work"):
            setup.write(name, config=f"terminal:\n  backend: {backend}\n")
            assert setup.backend(name) == backend


def test_a_running_chats_values_are_not_the_servers(setup, monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    setup.chat()
    monkeypatch.setenv("TERMINAL_ENV", "local")  # what another chat puts there
    monkeypatch.setenv("WEBUI_TEST_IMAGE", "another-chat")
    setup.write("work", config="terminal:\n  docker_image: ${WEBUI_TEST_IMAGE}\n")
    expected = {"TERMINAL_ENV": "docker", "TERMINAL_DOCKER_IMAGE": "${WEBUI_TEST_IMAGE}"}
    assert _pick(setup.chat(), expected) == expected


def test_a_background_job_copies_the_servers_values_first(setup, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", "/server-home")
    home = setup.write("work", dotenv="TERMINAL_ENV=docker\n")
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda _name: home)
    with profiles.profile_env_for_background_worker(types.SimpleNamespace(profile="work"), "test"):
        assert os.environ["TERMINAL_ENV"] == "docker"
        assert setup.backend("server") is None


@pytest.mark.parametrize("running", [False, True], ids=["idle", "chat running"])
def test_a_save_or_a_profile_switch_changes_the_servers_values(setup, monkeypatch, running):
    # What startup, a process-wide switch and saving a provider in onboarding do.
    monkeypatch.setenv("TERMINAL_TIMEOUT", "7")
    first = setup.write("server", dotenv="TERMINAL_ENV=docker\nTERMINAL_SSH_HOST=first\n")
    second = setup.write("second", dotenv="TERMINAL_ENV=modal\n")
    try:
        profiles._reload_dotenv(first)
        setup.chat()
        if running:
            monkeypatch.setenv("TERMINAL_TIMEOUT", "99")
        profiles._reload_dotenv(second)
        expected = {"TERMINAL_ENV": "modal", "TERMINAL_SSH_HOST": None, "TERMINAL_TIMEOUT": "7"}
        assert _pick(setup.chat(), expected) == expected
        assert (os.environ["TERMINAL_ENV"], os.environ.get("TERMINAL_SSH_HOST")) == ("modal", None)
    finally:
        for key in ("TERMINAL_ENV", "TERMINAL_SSH_HOST"):
            os.environ.pop(key, None)


def _save_key(env_file, value):
    from api.providers import _write_env_file

    _write_env_file(env_file, {"WEBUI_TEST_KEY": value})


@pytest.mark.parametrize("value", ["new", None], ids=["replaced", "removed"])
def test_a_key_saved_or_removed_while_running_is_the_one_chats_get(setup, monkeypatch, value):
    monkeypatch.setenv("WEBUI_TEST_KEY", "old")
    home = setup.write("server", config="terminal:\n  docker_env: {K: '${WEBUI_TEST_KEY}'}\n", dotenv="WEBUI_TEST_KEY=old\n")
    setup.write("work", config="terminal:\n  ssh_key: ${WEBUI_TEST_KEY}\n")
    assert json.loads(setup.chat("server")["TERMINAL_DOCKER_ENV"]) == {"K": "old"}
    assert setup.chat()["TERMINAL_SSH_KEY"] == "old"
    _save_key(home / ".env", value)
    expected = value or "${WEBUI_TEST_KEY}"
    assert json.loads(setup.chat("server")["TERMINAL_DOCKER_ENV"]) == {"K": expected}
    assert setup.chat()["TERMINAL_SSH_KEY"] == expected


@pytest.mark.parametrize("value", ["new", None], ids=["replaced", "removed"])
def test_a_key_saved_in_another_profile_is_not_the_servers(setup, monkeypatch, value):
    monkeypatch.setenv("WEBUI_TEST_KEY", "server")
    setup.write("server", config="terminal:\n  ssh_key: ${WEBUI_TEST_KEY}\n")
    assert setup.chat("server")["TERMINAL_SSH_KEY"] == "server"
    profiles.set_request_profile("work")
    try:
        _save_key(setup.write("work", dotenv="WEBUI_TEST_KEY=own\n") / ".env", value)
    finally:
        profiles.clear_request_profile()
    assert setup.chat("server")["TERMINAL_SSH_KEY"] == "server"


def test_a_key_another_profile_saves_before_the_first_chat_is_not_the_servers(setup, monkeypatch):
    monkeypatch.setenv("WEBUI_TEST_KEY", "server")
    setup.write("server", config="terminal:\n  ssh_key: ${WEBUI_TEST_KEY}\n")
    _save_key(setup.write("work", dotenv="WEBUI_TEST_KEY=own\n") / ".env", "new")
    assert setup.chat("server")["TERMINAL_SSH_KEY"] == "server"


# Secret sources.


@pytest.fixture
def source(setup, monkeypatch):
    """Give a profile a secret source that prints *lines*. It goes over the ``.env`` when *over* is set."""
    from hermes_cli import env_loader

    if not hasattr(env_loader, "get_secret_source_record"):
        pytest.skip("this Agent doesn't say which values go over the .env")
    monkeypatch.setattr(env_loader, "_SECRET_SOURCES", {})
    monkeypatch.setattr(env_loader, "_SOURCE_SUPPLIED_NAMES", set())
    homes = []

    def write(name, lines, *, over, config="", dotenv=None, loaded=True):
        home = setup.write(name, dotenv=dotenv, config=(
            f"secrets:\n  command:\n    enabled: true\n    override_existing: {str(over).lower()}\n"
            f"    command: \"printf '{lines}'\"\n{config}"))
        homes.append(home)
        if loaded:
            env_loader.hydrate_profile_secret_sources(home)  # as the Agent does, before the chat's settings are read
        return home

    yield write
    for home in homes:
        env_loader.reset_secret_source_cache(home)


@pytest.mark.parametrize("over,backend", [(True, "docker"), (False, "local")], ids=["over", "gaps only"])
@pytest.mark.parametrize("profile", ["server", "work"])
def test_a_secret_source_goes_over_the_env_file_only_when_it_says_so(setup, source, profile, over, backend):
    source(profile, "TERMINAL_ENV=docker", over=over, dotenv="TERMINAL_ENV=local\n")
    assert setup.backend(profile) == backend


@pytest.mark.parametrize("profile", ["server", "work"])
def test_a_secret_source_fills_what_the_profile_leaves_open(setup, source, profile):
    source(profile, "TERMINAL_ENV=docker", over=False)
    assert setup.backend(profile) == "docker"
    setup.write(profile, dotenv="TERMINAL_ENV=local\n")
    assert setup.backend(profile) == "local"


def test_a_secret_source_that_only_fills_gaps_leaves_a_profiles_config(setup, source):
    source("work", "TERMINAL_ENV=docker", over=False, config=LOCAL)
    assert setup.backend("work") == "local"


def test_a_secret_source_that_only_fills_gaps_leaves_the_launchers_value(setup, source, monkeypatch):
    monkeypatch.setenv("WEBUI_TEST_KEY", "launcher")
    source("server", "WEBUI_TEST_KEY=source", over=False, config="terminal:\n  ssh_key: ${WEBUI_TEST_KEY}\n")
    assert setup.chat("server")["TERMINAL_SSH_KEY"] == "launcher"


@pytest.mark.parametrize("profile", ["server", "work"])
def test_a_reference_takes_the_secret_sources_value(setup, source, profile):
    source(profile, "WEBUI_TEST_KEY=real", over=True, dotenv="WEBUI_TEST_KEY=placeholder\n",
           config="terminal:\n  docker_env: {K: '${WEBUI_TEST_KEY}'}\n  ssh_key: ${WEBUI_TEST_KEY}\n")
    values = setup.chat(profile)
    assert (json.loads(values["TERMINAL_DOCKER_ENV"]), values["TERMINAL_SSH_KEY"]) == ({"K": "real"}, "real")


def test_the_servers_secret_source_still_goes_over_a_key_saved_later(setup, source):
    home = source("server", "WEBUI_TEST_KEY=source", over=True)
    setup.write("work")
    setup.write("admin", config="terminal:\n  ssh_key: ${WEBUI_TEST_KEY}\n")
    _save_key(home / ".env", "saved")
    assert (setup.chat("server")["TERMINAL_SSH_KEY"], setup.chat()["TERMINAL_SSH_KEY"]) == ("source", "source")


@pytest.mark.parametrize("owner,profile,over,after", [
    ("server", "server", True, "docker"), ("server", "work", True, None), ("server", "work", False, "docker"), ("work", "work", True, "docker"),
])
def test_no_chat_fetches_a_secret_source_itself(setup, source, monkeypatch, owner, profile, over, after):
    from hermes_cli import env_loader

    home = source(owner, "TERMINAL_ENV=docker", over=over, loaded=False)
    fetch, fetched = env_loader.hydrate_profile_secret_sources, []
    monkeypatch.setattr(env_loader, "hydrate_profile_secret_sources", fetched.append)
    assert (setup.backend(profile), fetched) == (None, [])
    fetch(home)
    assert setup.backend(profile) == after


@pytest.mark.parametrize("profile", ["server", "work"])
def test_the_agents_mcp_discovery_loads_a_secret_source(setup, source, profile):
    # A streamed chat reads its settings right after it. An Agent that no longer does this must show up here.
    from api.agent_compat import agent_attr
    from api.mcp_runtime import MCP_FUNCTION_HOMES
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(str(source(profile, "TERMINAL_ENV=docker", over=True, loaded=False)))
    try:
        assert setup.backend(profile) is None
        agent_attr("tools.mcp_tool", "discover_mcp_tools", MCP_FUNCTION_HOMES)()
    finally:
        reset_hermes_home_override(token)
    assert setup.backend(profile) == "docker"


def test_a_setting_the_server_already_has_stays_for_other_profiles(setup, source, monkeypatch):
    # The server's config.yaml goes over its secret source, and is in the environment by now.
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    source("server", "TERMINAL_ENV=docker", over=True)
    assert setup.backend("work") == "ssh"


# References.


@pytest.mark.parametrize("key,name,text", [
    ("docker_env", "TERMINAL_DOCKER_ENV", "{K: '${WEBUI_TEST_KEY}', OWN: '${OWN}'}"),
    ("docker_volumes", "TERMINAL_DOCKER_VOLUMES", "['${WEBUI_TEST_KEY}', '${OWN}']"),
])
def test_a_list_or_mapping_never_takes_another_profiles_value(setup, monkeypatch, key, name, text):
    monkeypatch.setenv("WEBUI_TEST_KEY", "server")
    for profile in ("server", "work"):
        setup.write(profile, dotenv="OWN=own\n", config=f"terminal:\n  {key}: {text}\n")
    got = {profile: setup.chat(profile)[name] for profile in ("server", "work")}
    assert ("server" in got["server"], "own" in got["server"]) == (True, True)
    assert ("server" in got["work"], "${WEBUI_TEST_KEY}" in got["work"], "own" in got["work"]) == (False, True, True)


def test_references_in_an_env_file(setup, monkeypatch):
    monkeypatch.setenv("WEBUI_TEST_SERVER", "server")
    monkeypatch.setenv("HERMES_HOME", "/server-home")
    home = setup.write("work", dotenv=(
        "TERMINAL_SSH_PORT=${WEBUI_TEST_SERVER}\nTERMINAL_MODAL_IMAGE=${IMG}\nIMG=own\n"
        "TERMINAL_DOCKER_IMAGE=${IMG}\nTERMINAL_SSH_KEY=${HERMES_HOME}/id\n"
        "TERMINAL_SSH_USER=${WEBUI_TEST_UNSET_VALUE:-fallback}\n"))
    expected = {
        "TERMINAL_SSH_PORT": "server",
        "TERMINAL_MODAL_IMAGE": "own",  # set further down
        "TERMINAL_DOCKER_IMAGE": "own",
        "TERMINAL_SSH_KEY": f"{home}/id",  # the profile's own folder
        "TERMINAL_SSH_USER": "fallback",
    }
    assert _pick(setup.chat(), expected) == expected


def test_a_line_that_names_its_own_variable_takes_the_servers_value(setup, monkeypatch):
    monkeypatch.setenv("TERMINAL_TIMEOUT", "55")
    setup.write("work", dotenv="TERMINAL_TIMEOUT=${TERMINAL_TIMEOUT}\n")
    assert setup.chat()["TERMINAL_TIMEOUT"] == "55"


def test_references_in_a_config_file(setup, monkeypatch):
    monkeypatch.setenv("WEBUI_TEST_SERVER", "server")
    monkeypatch.setenv("IMG", "server")
    monkeypatch.setenv("HERMES_HOME", "/server-home")
    home = setup.write("work", dotenv="IMG=own # a comment\n", config=(
        "terminal:\n  docker_image: ${IMG}\n  ssh_host: ${WEBUI_TEST_SERVER}\n  ssh_user: ${env:IMG}\n"
        "  ssh_key: ${HERMES_HOME}/id\n"))
    expected = {
        "TERMINAL_DOCKER_IMAGE": "own", "TERMINAL_SSH_HOST": "server", "TERMINAL_SSH_USER": "own",
        "TERMINAL_SSH_KEY": f"{home}/id",
    }
    assert _pick(setup.chat(), expected) == expected


@pytest.mark.parametrize("key,name", [("backend", "TERMINAL_ENV"), ("docker_network", "TERMINAL_DOCKER_NETWORK")])
def test_a_reference_nothing_sets_stays_as_written(setup, monkeypatch, key, name):
    # The chat must not move to this machine, or get the network, because of a typo.
    monkeypatch.setenv(name, "local")
    setup.write("work", config=f"terminal:\n  {key}: {UNSET}\n")
    assert setup.chat()[name] == UNSET


# Single settings.


@pytest.mark.parametrize("files", [
    {"config": 'terminal:\n  ssh_key: ""\n'}, {"dotenv": "TERMINAL_SSH_KEY=\n"},
], ids=["config", "env"])
def test_a_setting_a_profile_leaves_blank_clears_the_servers(setup, monkeypatch, files):
    monkeypatch.setenv("TERMINAL_SSH_KEY", "/server/key")
    setup.write("work", **files)
    assert setup.chat()["TERMINAL_SSH_KEY"] == ""


@pytest.mark.parametrize("key,name", [
    ("local_persistent", "TERMINAL_LOCAL_PERSISTENT"),
    ("ssh_persistent", "TERMINAL_SSH_PERSISTENT"),
    ("singularity_image", "TERMINAL_SINGULARITY_IMAGE"),
])
@pytest.mark.parametrize("profile", ["server", "work"])
def test_a_setting_only_webui_passes_on_is_kept(setup, monkeypatch, profile, key, name):
    monkeypatch.setenv(name, "from-server")
    setup.write(profile, config=f"terminal:\n  {key}: from-config\n")
    assert setup.chat(profile)[name] == "from-config"
    setup.write(profile, dotenv=f"{name}=from-env\n")  # over it in every profile, as on master
    assert setup.chat(profile)[name] == "from-env"


@pytest.mark.parametrize("files,pinned", [
    ({"dotenv": "TERMINAL_DOCKER_IMAGE=img\n"}, "1"),
    ({"config": "terminal:\n  docker_image: img\n"}, "1"),
    ({"config": "terminal:\n  timeout: 5\n"}, "0"),
], ids=["env", "config", "not named"])
def test_an_image_a_profile_names_counts_as_its_choice(setup, monkeypatch, files, pinned):
    # Also when it is the one the server has. A profile that names none keeps the server's answer.
    monkeypatch.setenv("TERMINAL_DOCKER_IMAGE", "img")
    monkeypatch.setenv("TERMINAL_DOCKER_IMAGE_PINNED", "0")
    setup.write("work", **files)
    assert setup.chat()["TERMINAL_DOCKER_IMAGE_PINNED"] == pinned


def test_the_servers_chosen_image_stays_chosen(setup, monkeypatch):
    monkeypatch.setenv("TERMINAL_DOCKER_IMAGE", "img")
    monkeypatch.setenv("TERMINAL_DOCKER_IMAGE_PINNED", "1")
    setup.write("work", config="terminal:\n  timeout: 5\n")
    assert setup.chat()["TERMINAL_DOCKER_IMAGE_PINNED"] == "1"


@pytest.mark.parametrize("profile", ["server", "work"])
def test_a_reference_can_name_the_chats_own_folder(setup, monkeypatch, profile):
    monkeypatch.setenv("TERMINAL_CWD", "/another-chat")
    setup.write("admin", config="terminal:\n  ssh_key: ${TERMINAL_CWD}/admin\n")
    setup.write(profile, dotenv="TERMINAL_MODAL_IMAGE=${TERMINAL_CWD}/env\n", config=(
        "terminal:\n  docker_volumes: ['${TERMINAL_CWD}:/work']\n  docker_image: ${TERMINAL_CWD}/config\n"))
    expected = {
        "TERMINAL_DOCKER_IMAGE": "/chat/config", "TERMINAL_MODAL_IMAGE": "/chat/env", "TERMINAL_SSH_KEY": "/chat/admin",
        # As on master, a named profile's list takes values only from the profile or the administrator.
        "TERMINAL_DOCKER_VOLUMES": json.dumps(["/chat:/work" if profile == "server" else "${TERMINAL_CWD}:/work"]),
    }
    assert _pick(setup.chat(profile, {"TERMINAL_CWD": "/chat"}), expected) == expected


@pytest.mark.parametrize("profile", ["server", "work"])
def test_a_folder_the_env_file_sets_counts_from_its_line_on(setup, profile):
    # As on master. A line above it names the chat's own folder.
    setup.write(profile, config="terminal:\n  docker_image: ${TERMINAL_CWD}\n", dotenv=(
        "TERMINAL_MODAL_IMAGE=${TERMINAL_CWD}/above\nTERMINAL_CWD=/set\nTERMINAL_SSH_KEY=${TERMINAL_CWD}/below\n"))
    expected = {
        "TERMINAL_MODAL_IMAGE": "/chat/above", "TERMINAL_SSH_KEY": "/set/below", "TERMINAL_DOCKER_IMAGE": "/set",
    }
    assert _pick(setup.chat(profile, {"TERMINAL_CWD": "/chat"}), expected) == expected


# The administrator's settings.


@pytest.mark.parametrize("admin", [
    {"config": DOCKER}, {"config": "terminal:\n  env_type: docker\n"},
    {"config": "terminal:\n  backend: docker\n  env_type: modal\n"}, {"dotenv": "TERMINAL_ENV=docker\n"},
], ids=["config", "older key", "both keys", "env"])
@pytest.mark.parametrize("own", [
    {}, {"config": LOCAL}, {"dotenv": "TERMINAL_ENV=local\n"}, {"config": LOCAL, "dotenv": "TERMINAL_ENV=local\n"},
], ids=["nothing", "config", "env", "both"])
@pytest.mark.parametrize("profile", ["server", "work"])
def test_the_administrators_settings_go_last(setup, profile, own, admin):
    setup.write("admin", **admin)
    setup.write(profile, **own)
    assert setup.backend(profile) == "docker"


@pytest.mark.parametrize("profile", ["server", "work"])
def test_the_administrators_config_goes_over_their_env(setup, profile):
    setup.write("admin", config=DOCKER, dotenv="TERMINAL_ENV=local\n")
    assert setup.backend(profile) == "docker"


@pytest.mark.parametrize("file,text", [("config", "terminal:\n  backend: {}\n"), ("dotenv", "TERMINAL_ENV={}\n")])
def test_an_administrators_edit_reaches_the_next_chat(setup, file, text):
    setup.write("work", config=LOCAL)
    for backend in ("docker", "modal"):
        admin = setup.write("admin", **{file: text.format(backend)})
        assert setup.backend() == backend
    (admin / {"config": "config.yaml", "dotenv": ".env"}[file]).unlink()
    assert setup.backend() == "local"  # the profile's own setting applies again


def _unreadable(path):
    path.unlink()
    path.mkdir()  # like a file without read permission, also for root


def _typo(path):
    path.write_text(path.read_text(encoding="utf-8") + "x: [oops\n", encoding="utf-8")


@pytest.mark.parametrize("damage", [_typo, _unreadable])
@pytest.mark.parametrize("owner", ["server", "work", "admin"])
def test_a_config_that_cannot_be_read_keeps_its_last_settings(setup, owner, damage):
    # Otherwise a chat in Docker moves to the host while someone edits the file.
    name = "work" if owner == "admin" else owner
    file = setup.write(owner, config=DOCKER) / "config.yaml"
    assert setup.backend(name) == "docker"
    damage(file)
    assert [setup.backend(name), setup.backend(name)] == ["docker", "docker"]
    if file.is_dir():
        file.rmdir()
    setup.write(owner, config=LOCAL)
    assert setup.backend(name) == "local"


def test_an_administrators_env_that_cannot_be_read_keeps_its_last_settings(setup):
    setup.write("work", config=LOCAL)
    file = setup.write("admin", dotenv="TERMINAL_ENV=docker\n") / ".env"
    assert setup.backend() == "docker"
    _unreadable(file)
    assert setup.backend() == "docker"
    file.rmdir()
    assert setup.backend() == "local"


def test_one_administrators_file_that_cannot_be_read_leaves_the_other(setup):
    admin = setup.write("admin", config=DOCKER, dotenv="TERMINAL_TIMEOUT=60\n")
    setup.chat()
    _typo(admin / "config.yaml")
    setup.write("admin", dotenv="TERMINAL_TIMEOUT=70\n")
    assert _pick(setup.chat(), ("TERMINAL_ENV", "TERMINAL_TIMEOUT")) == {"TERMINAL_ENV": "docker", "TERMINAL_TIMEOUT": "70"}


def test_a_broken_administrators_file_is_not_quoted_in_the_log(setup, caplog):
    setup.write("admin", config="terminal:\n  ssh_key: [hidden-value\n")
    setup.chat()
    ours = [r.getMessage() for r in caplog.records if r.name == profiles.logger.name]
    assert any("config.yaml" in line for line in ours) and not any("hidden-value" in line for line in ours)


def test_the_administrators_variables_add_to_the_profiles(setup):
    setup.write("work", config="terminal:\n  timeout: 60\n  docker_env:\n    A: own\n    B: own\n")
    setup.write("admin", config="terminal:\n  timeout: null\n  docker_env:\n    B: admin\n")
    values = setup.chat()
    assert json.loads(values["TERMINAL_DOCKER_ENV"]) == {"A": "own", "B": "admin"}
    assert values["TERMINAL_TIMEOUT"] == "60"  # a null sets nothing


def test_an_administrators_null_removes_the_setting_of_the_servers_profile(setup):
    # As on master. A named profile keeps its own.
    setup.write("admin", config="terminal:\n  backend: docker\n  cwd: null\n  docker_network: null\n")
    for name in ("server", "work"):
        setup.write(name, config="terminal:\n  cwd: /own\n  docker_network: false\n")
    server, work = setup.chat("server"), setup.chat("work")
    assert "TERMINAL_CWD" not in server and "TERMINAL_DOCKER_NETWORK" not in server
    assert work["TERMINAL_DOCKER_NETWORK"] == "False"


def test_a_profiles_variable_takes_the_administrators_value(setup):
    setup.write("admin", dotenv="TOKEN=admin\n")
    setup.write("work", dotenv="TOKEN=own\n", config="terminal:\n  docker_env:\n    K: ${TOKEN}\n")
    assert json.loads(setup.chat()["TERMINAL_DOCKER_ENV"]) == {"K": "admin"}


@pytest.mark.parametrize("admin", [
    {"config": "terminal:\n  docker_image: ${IMG}\n"}, {"dotenv": "TERMINAL_DOCKER_IMAGE=${IMG}\n"},
], ids=["config", "env"])
def test_an_administrators_reference_never_takes_the_profiles_value(setup, monkeypatch, admin):
    monkeypatch.setenv("IMG", "server")
    setup.write("admin", **admin)
    setup.write("work", dotenv="IMG=own\n")
    assert setup.chat()["TERMINAL_DOCKER_IMAGE"] == "server"


# The folder. On another machine or in a sandbox, a folder set for the terminal goes over the chat's own.

FOLDER_CONFIG = "terminal:\n  cwd: /set\n"
FOLDER_ENV = "TERMINAL_CWD=/set\n"


@pytest.mark.parametrize("backend", ["docker", "ssh", "local", ""])
@pytest.mark.parametrize("profile,where,files,expected", [
    ("server", "server", {"config": FOLDER_CONFIG}, "/set"),
    ("server", "server", {"dotenv": FOLDER_ENV}, "/set"),
    ("server", "server", {"config": FOLDER_CONFIG, "dotenv": "TERMINAL_CWD=/other\n"}, "/set"),
    ("server", "server", {"config": "terminal:\n  cwd: .\n"}, None),
    ("work", "work", {"dotenv": FOLDER_ENV}, "/set"),
    ("work", "work", {"config": FOLDER_CONFIG}, None),  # as on master
    ("work", "server", {"config": FOLDER_CONFIG, "dotenv": FOLDER_ENV}, None),
    ("server", "admin", {"config": FOLDER_CONFIG}, "/set"),
    ("server", "admin", {"dotenv": FOLDER_ENV}, "/set"),
    ("work", "admin", {"config": FOLDER_CONFIG}, "/set"),
    ("work", "admin", {"dotenv": FOLDER_ENV}, "/set"),
])
def test_when_a_set_folder_goes_over_the_chats(setup, monkeypatch, backend, profile, where, files, expected):
    monkeypatch.setenv("TERMINAL_ENV", backend)
    monkeypatch.setenv("TERMINAL_CWD", "/launcher")
    setup.write(where, **files)
    assert setup.chat(profile).get("TERMINAL_CWD") == (expected if backend in ("docker", "ssh") else None)


# --- Binding them ------------------------------------------------------------------


def _stand_in_scope(monkeypatch, calls, **changes):
    mod = types.ModuleType("terminal_backends.terminal_scope")
    mod.set_terminal_scope = lambda values, profile_home=None: calls.append(("set", dict(values), profile_home)) or "token"
    mod.reset_terminal_scope = lambda token: calls.append(("reset", token))
    for name, value in changes.items():
        setattr(mod, name, value)
    package = types.ModuleType("terminal_backends")
    package.terminal_scope = mod
    monkeypatch.setitem(sys.modules, "terminal_backends", package)
    monkeypatch.setitem(sys.modules, "terminal_backends.terminal_scope", mod)
    return mod


def _broken(*_args, **_kwargs):
    raise RuntimeError("an Agent this code does not fit")


@pytest.mark.parametrize("settings,keep_cwd,folder", [
    ({"TERMINAL_CWD": "/set"}, True, "/set"),
    ({"TERMINAL_CWD": "/set"}, False, "/workspace"),
    ({}, True, "/workspace"),
])
def test_the_folder_a_chat_starts_in(monkeypatch, settings, keep_cwd, folder):
    calls = []
    _stand_in_scope(monkeypatch, calls)
    monkeypatch.setattr(profiles, "turn_terminal_env", lambda _home, _chat: {"TERMINAL_ENV": "docker", **settings})
    streaming._reset_turn_terminal_scope(
        *streaming._install_turn_terminal_scope("/home/work", "/workspace", "s1", keep_cwd=keep_cwd))
    assert calls == [("set", {"TERMINAL_ENV": "docker", "TERMINAL_CWD": folder}, "/home/work"), ("reset", "token")]


def test_a_reference_can_name_what_the_chat_puts_in_the_environment(monkeypatch):
    _stand_in_scope(monkeypatch, [])
    seen = []
    monkeypatch.setattr(profiles, "turn_terminal_env", lambda _home, chat: seen.append(chat) or {})
    streaming._install_turn_terminal_scope("/home/work", "/workspace", "s1")
    # The same as in the thread's own environment.
    thread_env = streaming._build_agent_thread_env({}, "/workspace", "s1", "/home/work")
    assert seen == [{k: v for k, v in thread_env.items() if k not in ("HERMES_EXEC_ASK", "HERMES_HOME")}]


@pytest.mark.parametrize("where", ["reading", "binding", "no such module", "no profile home"])
def test_without_a_policy_the_turn_uses_the_environment(monkeypatch, where):
    calls = []
    _stand_in_scope(monkeypatch, calls, **({"set_terminal_scope": _broken} if where == "binding" else {}))
    monkeypatch.setattr(profiles, "turn_terminal_env", _broken if where == "reading" else lambda _home, _chat: {})
    if where == "no such module":
        monkeypatch.setitem(sys.modules, "terminal_backends", None)
    home = "" if where == "no profile home" else "/home/work"
    assert streaming._install_turn_terminal_scope(home, "/w", "s1") == (None, None)
    streaming._reset_turn_terminal_scope(None, None)  # a no-op
    assert calls == []


def test_a_failed_reset_is_not_raised(monkeypatch):
    streaming._reset_turn_terminal_scope(_stand_in_scope(monkeypatch, [], reset_terminal_scope=_broken), "token")


# --- Harness: real chat turns in threads ------------------------------------------

KEY_A = "WEBUI_TEST_TURN_ENV_A"
KEY_B = "WEBUI_TEST_TURN_ENV_B"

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
    # The server's own values: what the environment holds when the first turn starts.
    monkeypatch.setattr(profiles, "_server_env", None, raising=False)
    monkeypatch.setattr(profiles, "_active_profile", "default")
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", request.getfixturevalue("tmp_path") / "server-home")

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
                monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", Path(home))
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
def test_real_lone_chat_runs_where_it_runs_today(real_turns, case):
    spec = LONE_CASES[case]
    os.environ.update(spec["server"])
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


ORDERS = [
    (starts, ends)
    for starts in itertools.permutations(("work", "default"))
    for ends in itertools.permutations(("work", "default"))
]


@pytest.mark.parametrize("backend", ["docker", "local"])
def test_real_chat_of_the_servers_profile_starts_in_its_set_folder_in_docker(real_turns, backend):
    chat = real_turns.add("default", config=f"terminal:\n  backend: {backend}\n  cwd: /set\n", root=True)
    real_turns.start(chat)
    real_turns.finish(chat)
    _assert_runs(real_turns.seen(chat), backend, "/set" if backend == "docker" else chat.workspace)


def test_real_chat_gets_a_secret_source_the_agent_loads_as_the_turn_starts(real_turns, monkeypatch):
    # The source was added while the server runs. The Agent loads it when the turn looks for its MCP tools.
    from hermes_cli import env_loader

    chat = real_turns.add("default", root=True, config=(
        "secrets:\n  command:\n    enabled: true\n    override_existing: true\n    command: \"printf TERMINAL_ENV=docker\"\n"))
    monkeypatch.setattr("api.agent_compat.agent_attr", lambda *_args: lambda: env_loader.hydrate_profile_secret_sources(chat.home))
    try:
        real_turns.start(chat)
        real_turns.finish(chat)
    finally:
        env_loader.reset_secret_source_cache(chat.home)
    _assert_runs(real_turns.seen(chat), "docker", chat.workspace)


def test_real_chats_reference_their_own_folder(real_turns):
    chats = [real_turns.add("default", config="terminal:\n  timeout: ${TERMINAL_CWD}|${HERMES_SESSION_KEY}\n", root=True)]
    chats.append(real_turns.add("work", dotenv="TERMINAL_TIMEOUT=${TERMINAL_CWD}|${HERMES_SESSION_KEY}\n"))
    for chat in chats:
        real_turns.start(chat)
    for chat in chats:
        real_turns.finish(chat)
        assert real_turns.seen(chat)["timeout"] == f"{chat.workspace}|{chat.sid}"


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


@pytest.mark.parametrize("plugin", [False, True], ids=["config", "plugin's secret source"])
def test_real_sync_chat_runs_with_its_profiles_backend(monkeypatch, tmp_path, plugin):
    ts = pytest.importorskip("terminal_backends.terminal_scope")
    from hermes_cli import env_loader
    import api.routes as routes

    monkeypatch.setattr(profiles, "_server_env", None, raising=False)
    home = tmp_path / "work-home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "secrets:\n  command:\n    enabled: true\n    override_existing: true\n    command: \"printf TERMINAL_ENV=docker\"\n"
        if plugin else DOCKER, encoding="utf-8")
    (home / ".env").write_text(  # the folder is only for a streamed chat, as on master
        FOLDER_ENV + "TERMINAL_TIMEOUT=${HERMES_SESSION_KEY}\n", encoding="utf-8")
    monkeypatch.setattr(routes, "session_profile_home_or_empty", lambda _s: str(home))
    saved = _terminal_env_snapshot()
    for key in saved:
        monkeypatch.delenv(key)
    built, seen = {}, {}

    class Agent:
        def __init__(self, **_kwargs):
            built.update(_probe())
            if plugin:  # a plugin loaded by now can bring a secret source
                env_loader.hydrate_profile_secret_sources(home)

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

    try:
        handler, sid = _drive_sync_chat(monkeypatch, tmp_path, Agent)
    finally:
        env_loader.reset_secret_source_cache(home)
    assert handler.status == 200
    _assert_runs(built, "local" if plugin else "docker", str(tmp_path))
    _assert_runs(seen, "docker", str(tmp_path))
    assert seen["timeout"] == sid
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
