"""#9187: a turn or worker for another profile than the process's own reads Agent secrets from its own scope.

WebUI runs the Agent in-process with multiplexing off. With no secret scope bound, the Agent's
``get_secret()`` / ``get_env_value()`` read the server's ``os.environ``. At startup that env holds the root
``.env`` (``init_profile_state`` -> ``_reload_dotenv``), and later values another profile's save wrote.
Policy: named profiles inherit nothing from the root ``.env``. Shared values come from the launch env; a
profile's own values come from its own ``.env``, and administrator-managed values win.

These tests drive the real ``api.streaming._run_agent_streaming`` turn, the real synchronous
``POST /api/chat`` handler (``api.routes._handle_chat_sync``) and the real
``profile_env_for_background_worker``. Only the Agent class is a stand-in: its constructor, its
``run_conversation`` and a tool thread that copies the context (as the Agent's tool executor does) read
through the REAL Agent ``get_secret`` and ``get_env_value``. Synthetic values only; no network.
"""
from __future__ import annotations

import contextlib
import contextvars
import os
import json
import queue
import sys
import threading
import types
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import MappingProxyType

import pytest

import api.config as config_mod
import api.paths as paths
import api.profiles as profiles
import api.streaming as streaming

try:
    import inspect

    import agent.secret_scope as SS
    import hermes_constants as HC
    from hermes_cli.config import get_env_value  # noqa: F401
    _AGENT = (callable(getattr(SS, "build_profile_secret_scope", None))
              and callable(getattr(HC, "set_hermes_home_override", None))
              and hasattr(HC, "_PINNED_PROCESS_HERMES_HOME")
              and "profile_home" in inspect.signature(SS.set_secret_scope).parameters)
except Exception:
    _AGENT = False
try:
    from hermes_cli.managed_scope import invalidate_managed_cache, load_managed_env  # noqa: F401
    _MANAGED = _AGENT
except Exception:
    _MANAGED = False

needs_agent = pytest.mark.skipif(not _AGENT, reason="Hermes Agent with stamped secret scopes not importable")

SENTINEL = "named-turn-secret-scope test sentinel"
ROOT_ENV = {"PROOF_ROOT_ONLY": "root-only-v", "PROOF_ROOT_LAUNCHED": "root-launched-v"}
# The launch env: an operator export, a root .env value the launcher sourced, and keys the profile or
# the managed scope also set. TERMINAL_* is process-global (get_secret reads it from os.environ).
STARTUP = {"PROOF_LAUNCH_ONLY": "launch-v", "PROOF_ROOT_LAUNCHED": "root-launched-v",
           "PROOF_OVERRIDDEN": "launch-over-v", "PROOF_MANAGED_OVER": "launch-m-v",
           "TERMINAL_PROOF_GLOBAL": "launch-global-v"}
ALPHA_ENV = {"ALPHA_OWN": "alpha-own-v", "PROOF_OVERRIDDEN": "alpha-over-v", "PROOF_MANAGED_OVER": "alpha-m-v"}
MANAGED_ENV = {"PROOF_MANAGED_OVER": "managed-v"}
SAVED = {"BETA_SAVED": "beta-saved-v"}  # left in os.environ by a save made as another profile
PROBE = ("PROOF_ROOT_ONLY", "PROOF_ROOT_LAUNCHED", "PROOF_LAUNCH_ONLY", "ALPHA_OWN", "PROOF_OVERRIDDEN",
         "PROOF_MANAGED_OVER", "BETA_SAVED")


def _write_env(path: Path, values: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """Root + alpha + beta homes, the root launch env, and the root .env loaded the way startup loads it."""
    root = tmp_path / "home" / ".hermes"
    homes = {"default": root, "alpha": root / "profiles" / "alpha", "beta": root / "profiles" / "beta",
             "ws": tmp_path / "workspace"}
    for p in homes.values():
        p.mkdir(parents=True, exist_ok=True)
    _write_env(root / ".env", ROOT_ENV)
    _write_env(homes["alpha"] / ".env", ALPHA_ENV)
    _write_env(homes["beta"] / ".env", {"BETA_OWN": "beta-own-v"})
    for key in {*ROOT_ENV, *STARTUP, *ALPHA_ENV, *SAVED, "BETA_OWN", "HERMES_MANAGED_DIR"}:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(paths, "STARTUP_ENV", MappingProxyType(dict(STARTUP)))
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", "")
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root)
    monkeypatch.setattr(profiles, "_PROCESS_PROFILE_HOME", str(root))
    monkeypatch.setattr(profiles, "_ROOT_ENV_LAUNCH_READINGS", {}, raising=False)
    monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set())
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile",
                        lambda name: homes[name if name and name != "default" else "default"])
    if _AGENT:
        monkeypatch.setattr(HC, "_PINNED_PROCESS_HERMES_HOME", str(root))
    for key, value in STARTUP.items():
        monkeypatch.setenv(key, value)  # the launcher's exports
    profiles._reload_dotenv(root)  # startup: init_profile_state loads the root .env into os.environ
    assert os.environ.get("PROOF_ROOT_ONLY") == "root-only-v"
    for key, value in SAVED.items():
        monkeypatch.setenv(key, value)
    return homes


@pytest.fixture
def managed(tmp_path, monkeypatch):
    if not _MANAGED:
        pytest.skip("this Agent has no administrator-managed scope")
    d = tmp_path / "managed"
    _write_env(d / ".env", MANAGED_ENV)
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(d))
    invalidate_managed_cache()
    yield d
    invalidate_managed_cache()


def _probe() -> dict:
    from agent.secret_scope import get_secret
    from hermes_cli.config import get_env_value
    return {name: (get_secret(name), get_env_value(name)) for name in PROBE}


def _secret(observed, name):
    """The value a body read for *name*: get_secret and get_env_value must agree."""
    got_secret, got_env_value = observed[name]
    assert got_secret == got_env_value, (name, observed[name])
    return got_secret


# ── (a) unit: the shared launch layer, the mapping, bind/reset ────────────────────────────────────────

def test_split_leaves_launcher_sourced_root_values_out_and_keeps_the_startup_reading(tree):
    shared, root_keys, readers = profiles._shared_launch_env_split()
    assert root_keys == {"PROOF_ROOT_LAUNCHED": 0}, "matched by the Agent's reading first"
    assert "PROOF_ROOT_LAUNCHED" not in shared
    assert shared["PROOF_LAUNCH_ONLY"] == "launch-v"
    assert len(readers) == 3
    # Settings changes the root value after startup: the launcher's export is still root's, not shared.
    _write_env(tree["default"] / ".env", {"PROOF_ROOT_LAUNCHED": "changed-later"})
    assert "PROOF_ROOT_LAUNCHED" not in profiles._shared_launch_env_split()[0]


def _agent_reader():
    """The Agent's ``.env`` reader when it is importable, else a stand-in: any reader but WebUI's fallback."""
    try:
        from agent.secret_scope import load_env_file
    except Exception:
        def load_env_file(path):
            return profiles._shell_sourced_dotenv_values(path)
    return load_env_file


def test_split_keeps_the_startup_reading_when_the_agent_reader_arrives_after_webuis(tree, monkeypatch):
    """At startup WebUI's fallback reader stands in for the Agent's (CI runs without the Agent). The launcher's
    export of a root value stays root's after Settings rotates or removes it, for the shared layer and a named
    profile's scope, before and after the Agent's reader becomes available."""
    root_env = tree["default"] / ".env"
    monkeypatch.setattr(profiles, "_agent_env_file_reader", lambda: profiles._read_dotenv_values)
    shared, root_keys, readers = profiles._shared_launch_env_split()
    assert readers[0] is profiles._read_dotenv_values and root_keys == {"PROOF_ROOT_LAUNCHED": 0}

    def assert_launcher_value_stays_root(step):
        shared, root_keys, readers = profiles._shared_launch_env_split()
        assert "PROOF_ROOT_LAUNCHED" not in shared and "PROOF_ROOT_LAUNCHED" in root_keys, step
        assert all(0 <= index < len(readers) for index in root_keys.values()), step
        assert shared["PROOF_LAUNCH_ONLY"] == "launch-v", step
        mapping = profiles.profile_secret_scope_mapping(tree["alpha"])
        assert "PROOF_ROOT_LAUNCHED" not in mapping, step
        assert mapping["PROOF_LAUNCH_ONLY"] == "launch-v" and mapping["ALPHA_OWN"] == "alpha-own-v", step
        return readers

    _write_env(root_env, {"PROOF_ROOT_LAUNCHED": "rotated-v"})
    assert_launcher_value_stays_root("rotated, WebUI's reader")
    _write_env(root_env, {})
    assert_launcher_value_stays_root("removed, WebUI's reader")
    agent_reader = _agent_reader()
    monkeypatch.setattr(profiles, "_agent_env_file_reader", lambda: agent_reader)
    assert_launcher_value_stays_root("removed, the Agent's reader")
    _write_env(root_env, {"PROOF_ROOT_LAUNCHED": "rotated-again-v"})
    readers = assert_launcher_value_stays_root("rotated again, the Agent's reader")
    assert readers[0] is agent_reader and readers[-1] is profiles._read_dotenv_values, "WebUI's reading is kept"


def test_split_with_the_agent_reader_from_the_first_call_keeps_its_startup_result(tree, monkeypatch):
    agent_reader = _agent_reader()
    monkeypatch.setattr(profiles, "_agent_env_file_reader", lambda: agent_reader)
    first = profiles._shared_launch_env_split()
    assert first[1] == {"PROOF_ROOT_LAUNCHED": 0}
    assert first[2] == (agent_reader, profiles._launcher_dotenv_values, profiles._shell_sourced_dotenv_values)
    for later in ({"PROOF_ROOT_LAUNCHED": "rotated-v"}, {}, ROOT_ENV):
        _write_env(tree["default"] / ".env", later)
        assert profiles._shared_launch_env_split() == first, later


def test_split_reads_no_root_env_when_the_launcher_sourced_a_named_home(tree, monkeypatch):
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(tree["alpha"]))
    monkeypatch.setattr(profiles, "_named_launch_home_readings", lambda: ())
    shared, root_keys, _ = profiles._shared_launch_env_split()
    assert root_keys == {}
    assert shared["PROOF_ROOT_LAUNCHED"] == "root-launched-v", "an operator export equal to root's is kept"


@needs_agent
def test_mapping_is_the_launch_layer_under_the_profiles_own_scope(tree):
    mapping = profiles.profile_secret_scope_mapping(tree["alpha"])
    assert mapping["PROOF_LAUNCH_ONLY"] == "launch-v"
    assert mapping["ALPHA_OWN"] == "alpha-own-v"
    assert mapping["PROOF_OVERRIDDEN"] == "alpha-over-v", "the profile's own .env beats the launch env"
    for absent in ("PROOF_ROOT_ONLY", "PROOF_ROOT_LAUNCHED", "BETA_SAVED", "BETA_OWN", "TERMINAL_PROOF_GLOBAL"):
        assert absent not in mapping, absent


@needs_agent
def test_mapping_lets_the_managed_env_win(tree, managed):
    assert profiles.profile_secret_scope_mapping(tree["alpha"])["PROOF_MANAGED_OVER"] == "managed-v"


def test_removing_a_launch_layer_name_restores_it_and_own_only_names_go(tree):
    """The removal forms an Agent refresh may use (pop, del, clear) keep the launch layer and the home stamp."""
    mapping = profiles.profile_secret_scope_mapping(tree["alpha"])
    assert mapping.pop("PROOF_OVERRIDDEN") == "alpha-over-v"
    assert mapping["PROOF_OVERRIDDEN"] == "launch-over-v", "a dropped own value must reveal the launch value"
    del mapping["PROOF_LAUNCH_ONLY"]
    assert mapping["PROOF_LAUNCH_ONLY"] == "launch-v"
    assert mapping.pop("ALPHA_OWN") == "alpha-own-v" and "ALPHA_OWN" not in mapping
    assert mapping.pop("ALPHA_OWN", "gone") == "gone"
    with pytest.raises(KeyError):
        del mapping["ALPHA_OWN"]
    mapping.clear()
    assert mapping["PROOF_LAUNCH_ONLY"] == "launch-v" and mapping["HERMES_HOME"] == str(tree["alpha"])
    assert "PROOF_ROOT_LAUNCHED" not in mapping and "ALPHA_OWN" not in mapping


@needs_agent
def test_bind_routes_another_profile_and_leaves_the_process_profile_alone(tree):
    assert SS.current_secret_scope() is None
    assert profiles.bind_routed_profile_secret_scope(str(tree["default"])) is None, "process home: no-op"
    assert SS.get_secret("PROOF_ROOT_ONLY") == "root-only-v", "the process profile keeps os.environ"
    handle = profiles.bind_routed_profile_secret_scope(str(tree["alpha"]))
    try:
        assert handle is not None
        assert Path(SS.current_secret_scope_home()) == tree["alpha"]
        assert SS.get_secret("PROOF_ROOT_ONLY") is None, "a routed miss must not read the root .env"
        assert SS.get_secret("BETA_SAVED") is None
        assert SS.get_secret("PROOF_LAUNCH_ONLY") == "launch-v"
        assert SS.get_secret("ALPHA_OWN") == "alpha-own-v"
    finally:
        profiles.reset_routed_profile_secret_scope(handle)
    assert SS.current_secret_scope() is None
    profiles.reset_routed_profile_secret_scope(None)  # no-op


def test_bind_is_a_no_op_without_an_agent_secret_scope(tree, monkeypatch):
    monkeypatch.setattr(profiles, "_resolve_secret_scope_module", lambda: None)
    assert profiles.bind_routed_profile_secret_scope(str(tree["alpha"])) is None


# ── (b) background workers ─────────────────────────────────────────────────────────────────────────────

@needs_agent
def test_background_worker_routes_a_named_profile_and_keeps_the_process_profiles_mapping(tree, monkeypatch):
    with profiles.profile_env_for_background_worker("alpha", "test worker", scope_skill_modules=False):
        named = {n: SS.get_secret(n) for n in PROBE}
        named_scope = dict(SS.current_secret_scope() or {})
    assert named["PROOF_ROOT_ONLY"] is None and named["BETA_SAVED"] is None
    assert named["PROOF_LAUNCH_ONLY"] == "launch-v", "a named worker lacked the shared launch layer"
    assert named["ALPHA_OWN"] == "alpha-own-v"
    assert named_scope["HERMES_HOME"] == str(tree["alpha"]), "#9084: the mapping names the home it was built for"
    # alpha as the process profile (a saved active profile): master's mapping, exactly.
    monkeypatch.setattr(profiles, "_PROCESS_PROFILE_HOME", str(tree["alpha"]))
    monkeypatch.setattr(HC, "_PINNED_PROCESS_HERMES_HOME", str(tree["alpha"]))
    expected = profiles.filter_runtime_env_for_gateway_parity(profiles.get_profile_runtime_env(tree["alpha"]))
    expected["HERMES_HOME"] = str(tree["alpha"])
    with profiles.profile_env_for_background_worker("alpha", "test worker", scope_skill_modules=False):
        own_scope = dict(SS.current_secret_scope() or {})
    assert own_scope == expected
    assert SS.current_secret_scope() is None


# ── (b) the real streaming turn ────────────────────────────────────────────────────────────────────────

def _make_agent_cls(record, gate=None, on_construct=None):
    class ProbeAgent:
        def __init__(self, session_id=None, skip_memory=False, **kwargs):
            self.session_id = session_id
            self._memory_manager = None
            if on_construct is not None:
                on_construct()
            record.setdefault(session_id, {})["construct"] = _probe()

        def run_conversation(self, *args, **kwargs):
            rec = record.setdefault(self.session_id, {})
            rec["turn"] = _probe()
            ctx = contextvars.copy_context()  # the Agent's tool executor propagates the context
            with ThreadPoolExecutor(1) as pool:
                rec["tool_thread"] = pool.submit(ctx.run, _probe).result()
            if gate is not None and gate.get("sid") == self.session_id:
                gate["entered"].set()
                assert gate["release"].wait(30)
                rec["after_concurrent"] = _probe()
            raise RuntimeError(SENTINEL)

    return ProbeAgent


@pytest.fixture
def run_turn(monkeypatch, tree):
    sessions: dict = {}

    class _FakeMeter:
        def __getattr__(self, name):
            if name == "get_interval":
                return lambda: 11.0
            if name == "get_stats":
                return lambda *a, **k: {}
            return lambda *a, **k: None

    noop = lambda *a, **k: None  # noqa: E731
    agent_box: dict = {}
    monkeypatch.setattr(streaming, "register_active_run", noop)
    monkeypatch.setattr(streaming, "update_active_run", noop)
    monkeypatch.setattr(streaming, "get_session", lambda sid: sessions[sid])
    monkeypatch.setattr(streaming, "_get_session_agent_lock", lambda sid: contextlib.nullcontext())
    monkeypatch.setattr(streaming, "_prewarm_skill_tool_modules", lambda: None)
    monkeypatch.setattr(streaming, "_install_streaming_cronjob_profile_wrapper", lambda: None)
    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: agent_box["cls"])
    monkeypatch.setattr(streaming, "_build_session_db_for_stream", lambda path: None)
    monkeypatch.setattr(streaming, "_materialize_pending_user_turn_before_error", noop)
    monkeypatch.setattr(streaming, "_snapshot_and_append_partial_on_error", noop)
    monkeypatch.setattr(streaming, "append_turn_journal_event_for_stream", noop)
    monkeypatch.setattr(streaming, "meter", lambda: _FakeMeter())
    monkeypatch.setattr(streaming, "RunJournalWriter", lambda *a, **k: None)
    monkeypatch.setattr(streaming, "resolve_model_provider",
                        lambda model_with_provider_context, explicitly_picked=None: (model_with_provider_context, None, None))
    monkeypatch.setattr(streaming, "_runtime_preferred_base_url", lambda rt, provider, configured_base_url: configured_base_url)
    monkeypatch.setattr(streaming, "_apply_profile_home_context_to_streaming_model",
                        lambda model, provider_context, profile_home, has_profile: (model, provider_context, False))
    monkeypatch.setattr(config_mod, "_resolve_cli_toolsets", lambda cfg: [])
    monkeypatch.setattr(config_mod, "get_config_for_profile_home", lambda profile_home, **kwargs: {})
    fake_mcp = types.ModuleType("tools.mcp_tool")
    fake_mcp.discover_mcp_tools = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "tools.mcp_tool", fake_mcp)
    monkeypatch.setattr(profiles, "_skill_modules_support_profile_home", lambda profile_home: True)
    monkeypatch.setattr(profiles, "snapshot_skill_home_modules", lambda: None)
    monkeypatch.setattr(profiles, "patch_skill_home_modules", noop)
    monkeypatch.setattr(profiles, "restore_skill_home_modules", noop)
    monkeypatch.setattr(streaming, "_streaming_hermes_home_override_available", None)
    monkeypatch.setattr(profiles, "_hermes_home_override_available", None)

    def _run(*, profile, agent_cls, session_id=None):
        agent_box["cls"] = agent_cls
        session_id = session_id or f"ntss-{profile or 'root'}-{uuid.uuid4().hex[:8]}"
        stream_id = f"{session_id}-stream"
        workspace = tree["ws"]

        class _Session:
            def __init__(self):
                self.session_id = session_id
                self.workspace = str(workspace)
                self.profile = profile
                self.model = "gpt-4"
                self.model_provider = "hermes"
                self.messages = []
                self.context_messages = []
                self.path = str(workspace / f"{session_id}.json")
                self.active_stream_id = stream_id
                self.pending_user_message = None
                self.pending_started_at = None
                self.pending_user_source = None
                self.pending_attachments = []

            def save(self, *args, **kwargs):
                return None

        sessions[session_id] = _Session()
        streaming.STREAMS[stream_id] = queue.Queue()
        try:
            streaming._run_agent_streaming(session_id=session_id, msg_text="hi", model="gpt-4",
                                           workspace=str(workspace), stream_id=stream_id)
        finally:
            streaming.STREAMS.pop(stream_id, None)
        return session_id

    yield _run
    with config_mod.SESSION_AGENT_CACHE_LOCK:
        for sid in sessions:
            config_mod.SESSION_AGENT_CACHE.pop(sid, None)


def _assert_named_alpha(observed, *, managed_scope=False):
    assert _secret(observed, "PROOF_ROOT_ONLY") is None, "the root .env reached a named profile"
    assert _secret(observed, "PROOF_ROOT_LAUNCHED") is None, "a launcher-sourced root value reached a named profile"
    assert _secret(observed, "BETA_SAVED") is None, "another profile's save reached a named profile"
    assert _secret(observed, "PROOF_LAUNCH_ONLY") == "launch-v", "the shared launch env is missing"
    assert _secret(observed, "ALPHA_OWN") == "alpha-own-v"
    assert _secret(observed, "PROOF_OVERRIDDEN") == "alpha-over-v", "the profile's own .env must beat the launch env"
    if managed_scope:
        assert _secret(observed, "PROOF_MANAGED_OVER") == "managed-v", "the managed .env must win"


@needs_agent
def test_named_turn_resolves_from_its_own_scope_and_the_process_profile_turn_is_unchanged(tree, run_turn):
    record: dict = {}
    alpha = run_turn(profile="alpha", agent_cls=_make_agent_cls(record))
    root = run_turn(profile=None, agent_cls=_make_agent_cls(record))
    assert {"construct", "turn", "tool_thread"} <= set(record[alpha]), record.get(alpha)
    for stage in ("construct", "turn", "tool_thread"):
        _assert_named_alpha(record[alpha][stage])
    for stage in ("construct", "turn", "tool_thread"):
        assert _secret(record[root][stage], "PROOF_ROOT_ONLY") == "root-only-v", "the root turn lost its own .env"
    assert SS.current_secret_scope() is None, "the turn left its secret scope bound"


@needs_agent
def test_named_turn_takes_the_managed_env_over_its_own_and_the_launch_env(tree, managed, run_turn):
    record: dict = {}
    alpha = run_turn(profile="alpha", agent_cls=_make_agent_cls(record))
    for stage in ("construct", "turn", "tool_thread"):
        _assert_named_alpha(record[alpha][stage], managed_scope=True)


@needs_agent
def test_root_turn_during_a_named_turn_keeps_root_values_and_the_named_turn_stays_routed(tree, run_turn):
    record: dict = {}
    gate = {"entered": threading.Event(), "release": threading.Event()}
    gate["sid"] = f"ntss-alpha-{uuid.uuid4().hex[:8]}"
    alpha_cls = _make_agent_cls(record, gate)
    errors: list = []

    def alpha_body():
        try:
            run_turn(profile="alpha", agent_cls=alpha_cls, session_id=gate["sid"])
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
            gate["entered"].set()

    worker = threading.Thread(target=alpha_body, daemon=True)
    worker.start()
    assert gate["entered"].wait(60), "the named turn never reached run_conversation"
    try:
        assert not errors, errors
        root = run_turn(profile=None, agent_cls=_make_agent_cls(record))
    finally:
        gate["release"].set()
        worker.join(60)
    assert not errors, errors
    for stage in ("construct", "turn", "tool_thread"):
        assert _secret(record[root][stage], "PROOF_ROOT_ONLY") == "root-only-v", \
            "a concurrent named turn changed the root turn's values"
    _assert_named_alpha(record[gate["sid"]]["turn"])
    _assert_named_alpha(record[gate["sid"]]["after_concurrent"])


# ── (c) a plugin secret-source reconcile inside a routed body ──────────────────────────────────────────
# Plugin discovery (AIAgent tool setup, agent/agent_init.py) reconciles secret sources and then calls the
# Agent's refresh_installed_secret_scope, which replaces the installed mapping in place with
# owner_secret_scope(home): for a routed home the profile's own scope only. The routed mapping must come
# back as profile_secret_scope_mapping(home): the launch layer kept, fresh own/source values on top.

PLUGIN_SOURCE = "ntssgatesource"
PLUGIN_KEY = "PROOF_PLUGIN_OWN"


@pytest.fixture
def plugin_source(tree, monkeypatch):
    """A synthetic bulk secret source registered as a plugin and enabled in alpha's config. Yields the
    values it supplies (mutable: clear it to revoke) and the Agent's real reconcile entry point."""
    try:
        from agent.secret_sources import registry
        from agent.secret_sources.base import FetchResult, SecretSource
        from hermes_cli.env_loader import reset_secret_source_cache
        from hermes_cli.plugins import PluginManager
    except Exception:
        pytest.skip("this Agent has no plugin secret sources")
    if not _AGENT or not hasattr(SS, "refresh_installed_secret_scope"):
        pytest.skip("this Agent does not refresh an installed secret scope")
    supplied = {PLUGIN_KEY: "plugin-v"}

    class _Source(SecretSource):
        name = PLUGIN_SOURCE
        label = "Synthetic test source"
        shape = "bulk"

        def is_enabled(self, cfg):
            return True

        def fetch(self, cfg, home_path):
            return FetchResult(secrets=dict(supplied))

    (tree["alpha"] / "config.yaml").write_text(f"secrets:\n  {PLUGIN_SOURCE}:\n    enabled: true\n",
                                               encoding="utf-8")
    monkeypatch.delenv(PLUGIN_KEY, raising=False)
    source = _Source()
    previous = registry.snapshot_registration(PLUGIN_SOURCE)
    assert registry.register_source(source, replace=True)
    reset_secret_source_cache(tree["alpha"])

    def reconcile():
        PluginManager()._refresh_secret_sources_after_discovery()

    try:
        yield supplied, reconcile
    finally:
        registry.restore_registration(PLUGIN_SOURCE, source, previous)
        if previous is None:
            getattr(registry, "_SOURCE_ORIGINS", {}).pop(PLUGIN_SOURCE, None)
            getattr(registry, "_BOOTSTRAP_DECLS", {}).pop((None, PLUGIN_SOURCE), None)
        reset_secret_source_cache(tree["alpha"])


def _assert_refreshed_alpha(observed, plugin):
    assert plugin == "plugin-v", "the reconcile never refreshed the bound scope (the test proves nothing)"
    _assert_named_alpha(observed)


@needs_agent
def test_a_plugin_refresh_in_a_routed_body_keeps_the_launch_layer_and_drops_revoked_values(tree, plugin_source):
    supplied, reconcile = plugin_source
    alpha = tree["alpha"]
    home_token = HC.set_hermes_home_override(str(alpha))
    handle = profiles.bind_routed_profile_secret_scope(str(alpha))
    try:
        assert handle is not None
        _assert_named_alpha(_probe())
        reconcile()
        _assert_refreshed_alpha(_probe(), SS.get_secret(PLUGIN_KEY))
        assert SS.current_secret_scope()["HERMES_HOME"] == str(alpha), "#9084: the refresh dropped the home stamp"
        assert dict(SS.current_secret_scope()) == dict(profiles.profile_secret_scope_mapping(alpha))
        # Revocation: the source stops supplying its value and alpha drops its override of a launch value.
        supplied.clear()
        _write_env(alpha / ".env", {k: v for k, v in ALPHA_ENV.items() if k != "PROOF_OVERRIDDEN"})
        reconcile()
        assert SS.get_secret(PLUGIN_KEY) is None, "a revoked source value survived the refresh"
        assert SS.get_secret("PROOF_OVERRIDDEN") == "launch-over-v", "a dropped own value must reveal the launch value"
        assert SS.get_secret("PROOF_LAUNCH_ONLY") == "launch-v"
        assert SS.get_secret("PROOF_ROOT_ONLY") is None and SS.get_secret("PROOF_ROOT_LAUNCHED") is None
        assert dict(SS.current_secret_scope()) == dict(profiles.profile_secret_scope_mapping(alpha))
    finally:
        profiles.reset_routed_profile_secret_scope(handle)
        HC.reset_hermes_home_override(home_token)
    assert SS.current_secret_scope() is None


@needs_agent
def test_a_plugin_refresh_in_a_named_background_worker_keeps_the_launch_layer(tree, plugin_source):
    _, reconcile = plugin_source
    with profiles.profile_env_for_background_worker("alpha", "test worker", scope_skill_modules=False):
        reconcile()
        observed, plugin = _probe(), SS.get_secret(PLUGIN_KEY)
        home = SS.current_secret_scope().get("HERMES_HOME")
    _assert_refreshed_alpha(observed, plugin)
    assert home == str(tree["alpha"])
    assert SS.current_secret_scope() is None


@needs_agent
def test_a_plugin_refresh_during_agent_construction_keeps_a_named_turns_launch_layer(tree, plugin_source, run_turn):
    _, reconcile = plugin_source
    record: dict = {}
    plugin: dict = {}

    def construct():
        reconcile()  # AIAgent's tool setup runs plugin discovery, which reconciles secret sources
        plugin["value"] = SS.get_secret(PLUGIN_KEY)

    sid = run_turn(profile="alpha", agent_cls=_make_agent_cls(record, on_construct=construct))
    assert {"construct", "turn", "tool_thread"} <= set(record[sid]), record.get(sid)
    for stage in ("construct", "turn", "tool_thread"):
        _assert_refreshed_alpha(record[sid][stage], plugin.get("value"))
    assert SS.current_secret_scope() is None, "the turn left its secret scope bound"


# ── (d) the synchronous POST /api/chat turn ────────────────────────────────────────────────────────────

class _SyncHandler:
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


def _sync_reply(kwargs):
    history = list(kwargs.get("conversation_history") or [])
    return {"messages": history + [{"role": "user", "content": kwargs["persist_user_message"]},
                                   {"role": "assistant", "content": "ok"}],
            "final_response": "ok", "completed": True}


def _make_sync_agent_cls(record, *, fail):
    """``_make_agent_cls``'s probe agent; unless *fail*, its turn returns a reply instead of raising."""
    base = _make_agent_cls(record)

    class SyncProbeAgent(base):
        def run_conversation(self, **kwargs):
            try:
                super().run_conversation(**kwargs)
            except RuntimeError as exc:
                if fail or str(exc) != SENTINEL:
                    raise
            return _sync_reply(kwargs)

    return SyncProbeAgent


@pytest.fixture
def chat_sync(monkeypatch, tree):
    """Drive ``_handle_chat_sync`` for a session in *profile*; ``hooks["runtime"]`` / ``hooks["bundle"]``
    run where the route resolves the runtime provider and the connection bundle."""
    import api.models as models
    import api.oauth as oauth
    import api.routes as routes
    import api.state_sync as state_sync

    state = tree["ws"].parent / "sync-state"
    (state / "sessions").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(models, "SESSION_DIR", state / "sessions")
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", state / "session_index.json")
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", state / "session_index.json")
    monkeypatch.setattr(routes, "refuse_on_gateway_backend", lambda *a, **k: False)
    monkeypatch.setattr(routes, "run_admission_closed_response", lambda: None)
    monkeypatch.setattr(routes, "_agent_runtime_barrier_response", lambda **kw: None)
    monkeypatch.setattr(routes, "_session_is_subagent_view_only", lambda sid: False)
    monkeypatch.setattr(routes, "_read_profile_model_config", lambda *a: (None, None, {}))
    monkeypatch.setattr(routes, "_resolve_compatible_session_model_state",
                        lambda *a, **kw: ("test-model", "test-provider"))
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda *a, **kw: tree["ws"])
    monkeypatch.setattr(routes, "get_config", lambda: {})
    monkeypatch.setattr(routes, "load_settings", lambda: {})
    monkeypatch.setattr(routes, "_resolve_cli_toolsets", lambda: [])
    monkeypatch.setattr(routes, "_agent_bundle_kwargs", lambda *a: {})
    monkeypatch.setattr(config_mod, "get_config", lambda: {})
    monkeypatch.setattr(config_mod, "resolve_model_provider",
                        lambda *a, **kw: ("test-model", "test-provider", None))
    monkeypatch.setattr(state_sync, "sync_session_cwd_background", lambda *a: None)
    hooks: dict = {}

    def runtime(_resolver, **_kw):
        if "runtime" in hooks:
            hooks["runtime"]()
        return {}

    def bundle(*_a):
        if "bundle" in hooks:
            hooks["bundle"]()
        return {"provider": "test-provider", "api_key": None, "base_url": None}

    monkeypatch.setattr(oauth, "resolve_runtime_provider_with_anthropic_env_lock", runtime)
    monkeypatch.setattr(routes, "_resolve_agent_connection_bundle", bundle)

    def _run(*, profile, agent_cls):
        session = models.Session(
            session_id=f"ntss-sync-{profile or 'root'}-{uuid.uuid4().hex[:8]}", workspace=str(tree["ws"]),
            messages=[], context_messages=[], model="test-model", model_provider="test-provider", profile=profile,
        )
        session.save(touch_updated_at=False)
        monkeypatch.setattr(routes, "get_session", lambda _sid: session)
        monkeypatch.setattr(routes, "require_ai_agent_class", lambda: agent_cls)
        handler = _SyncHandler()
        routes._handle_chat_sync(handler, {"session_id": session.session_id, "message": "hi"})
        return session.session_id, handler

    _run.hooks = hooks
    return _run


@pytest.fixture
def fake_scope(monkeypatch):
    """A stand-in Agent secret-scope module (a ContextVar) behind ``bind_routed_profile_secret_scope``."""
    var = contextvars.ContextVar("ntss_fake_secret_scope", default=None)

    def set_secret_scope(secrets, *, profile_home=None):
        return var.set((dict(secrets), profile_home))

    mod = types.SimpleNamespace(set_secret_scope=set_secret_scope, reset_secret_scope=lambda token: var.reset(token))
    monkeypatch.setattr(profiles, "_resolve_secret_scope_module", lambda: mod)
    monkeypatch.setattr(profiles, "_secret_scope_stamp_support", None)
    return var


def _scope_agent_cls(var, seen, *, fail):
    class ScopeAgent:
        def __init__(self, session_id=None, skip_memory=False, **kwargs):
            self.session_id = session_id
            self._memory_manager = None
            seen["construct"] = var.get()

        def run_conversation(self, **kwargs):
            seen["turn"] = var.get()
            if fail:
                raise RuntimeError(SENTINEL)
            return _sync_reply(kwargs)

    return ScopeAgent


@needs_agent
def test_sync_chat_named_turn_reads_its_own_scope_from_provider_resolution_to_tool_threads(tree, chat_sync):
    record: dict = {}
    provider_reads: dict = {}
    # resolve_runtime_provider reads credentials with get_secret_str; get_env_value's .env fallback follows
    # the profile home the route holds from agent construction on (#8517), so it is checked from there.
    chat_sync.hooks["runtime"] = lambda: provider_reads.update({n: SS.get_secret(n) for n in PROBE})
    sid, handler = chat_sync(profile="alpha", agent_cls=_make_sync_agent_cls(record, fail=False))
    assert handler.status == 200
    assert provider_reads["PROOF_ROOT_ONLY"] is None, "provider resolution read the root .env"
    assert provider_reads["BETA_SAVED"] is None and provider_reads["PROOF_ROOT_LAUNCHED"] is None
    assert provider_reads["ALPHA_OWN"] == "alpha-own-v" and provider_reads["PROOF_OVERRIDDEN"] == "alpha-over-v"
    assert provider_reads["PROOF_LAUNCH_ONLY"] == "launch-v"
    assert {"construct", "turn", "tool_thread"} <= set(record[sid]), record.get(sid)
    for stage in ("construct", "turn", "tool_thread"):
        _assert_named_alpha(record[sid][stage])
    assert SS.current_secret_scope() is None, "the sync turn left its secret scope bound"


@needs_agent
@pytest.mark.parametrize("profile", [None, "default"])
def test_sync_chat_process_profile_turn_is_unchanged(tree, chat_sync, profile):
    record: dict = {}
    scopes: list = []
    chat_sync.hooks["runtime"] = lambda: scopes.append(SS.current_secret_scope())
    chat_sync.hooks["bundle"] = lambda: scopes.append(SS.current_secret_scope())
    sid, handler = chat_sync(profile=profile, agent_cls=_make_sync_agent_cls(record, fail=False))
    assert handler.status == 200
    assert scopes == [None, None], "the process profile's sync turn bound a secret scope"
    for stage in ("construct", "turn", "tool_thread"):
        assert _secret(record[sid][stage], "PROOF_ROOT_ONLY") == "root-only-v", "the root turn lost its own .env"
        assert _secret(record[sid][stage], "PROOF_LAUNCH_ONLY") == "launch-v"
    assert SS.current_secret_scope() is None


@needs_agent
def test_sync_chat_named_turn_resets_its_scope_when_run_conversation_raises(tree, chat_sync):
    record: dict = {}
    with pytest.raises(RuntimeError, match=SENTINEL):
        chat_sync(profile="alpha", agent_cls=_make_sync_agent_cls(record, fail=True))
    (sid,) = record
    for stage in ("construct", "turn", "tool_thread"):
        _assert_named_alpha(record[sid][stage])
    assert SS.current_secret_scope() is None, "a raised sync turn left its secret scope bound"


@pytest.mark.parametrize("fail", [False, True], ids=["returns", "raises"])
def test_sync_chat_binds_the_routed_scope_for_the_turn_and_resets_it(tree, chat_sync, fake_scope, fail):
    """Agent-independent: the route binds alpha's routed scope across provider resolution, construction and
    run_conversation, and resets it on return and on a raised turn."""
    seen: dict = {}
    chat_sync.hooks["bundle"] = lambda: seen.__setitem__("bundle", fake_scope.get())
    agent_cls = _scope_agent_cls(fake_scope, seen, fail=fail)
    if fail:
        with pytest.raises(RuntimeError, match=SENTINEL):
            chat_sync(profile="alpha", agent_cls=agent_cls)
    else:
        assert chat_sync(profile="alpha", agent_cls=agent_cls)[1].status == 200
    for stage in ("bundle", "construct", "turn"):
        assert seen.get(stage) is not None, f"no routed scope bound at {stage}"
        mapping, home = seen[stage]
        assert Path(home) == tree["alpha"], stage
        assert mapping.get("ALPHA_OWN") == "alpha-own-v" and "PROOF_ROOT_ONLY" not in mapping, stage
    assert fake_scope.get() is None, "the sync turn left its secret scope bound"


@pytest.mark.parametrize("profile", [None, "default"])
def test_sync_chat_binds_no_scope_for_the_process_profile(tree, chat_sync, fake_scope, profile):
    seen: dict = {}
    chat_sync.hooks["bundle"] = lambda: seen.__setitem__("bundle", fake_scope.get())
    assert chat_sync(profile=profile, agent_cls=_scope_agent_cls(fake_scope, seen, fail=False))[1].status == 200
    assert seen == {"bundle": None, "construct": None, "turn": None}


def test_sync_chat_unroutable_custom_provider_400_leaves_no_bound_scope(tree, chat_sync, fake_scope):
    seen: dict = {}

    def refuse():
        seen["bundle"] = fake_scope.get()
        raise config_mod.CustomProviderRouteError("no usable route", reason="test_unroutable", hint="fix it")

    chat_sync.hooks["bundle"] = refuse
    _sid, handler = chat_sync(profile="alpha", agent_cls=_scope_agent_cls(fake_scope, seen, fail=False))
    assert handler.status == 400
    assert seen.get("bundle") is not None and Path(seen["bundle"][1]) == tree["alpha"], \
        "provider resolution ran outside the routed scope"
    assert "construct" not in seen, "the agent was built after the route refused the provider"
    assert fake_scope.get() is None, "the early return left the routed scope bound"


# ── (e) the synchronous turn holds the profile home from provider resolution on ───────────────────────

BOTH_DOTENV = "PROOF_BOTH_DOTENV"  # in the root and alpha .env files only (never os.environ)


def _write_home_markers(tree):
    for name in ("default", "alpha"):
        home = tree[name]
        with (home / ".env").open("a", encoding="utf-8") as fh:
            fh.write(f"{BOTH_DOTENV}={name}-both-v\n")
        (home / "config.yaml").write_text(f"model:\n  default: {name}-model\n", encoding="utf-8")
        (home / "auth.json").write_text(
            json.dumps({"version": 1, "providers": {"proof-provider": {"marker": name}}}), encoding="utf-8")


def _provider_resolution_reads() -> dict:
    """What an Agent provider resolver reads: get_secret/get_env_value, the dotenv-preferring auth and
    credential-pool readers, and the home's config.yaml and auth.json."""
    from agent.credential_pool import get_env_prefer_dotenv
    from hermes_cli import auth
    from hermes_cli.config import get_config_path, get_env_value_prefer_dotenv, read_raw_config_readonly
    return {
        "probe": _probe(),
        "auth_dotenv": {n: get_env_value_prefer_dotenv(n) for n in (BOTH_DOTENV, "PROOF_ROOT_ONLY", "ALPHA_OWN")},
        "pool_dotenv": {n: get_env_prefer_dotenv(n) for n in (BOTH_DOTENV, "PROOF_ROOT_ONLY", "ALPHA_OWN")},
        "home": Path(HC.get_hermes_home()),
        "config": (get_config_path(), (read_raw_config_readonly().get("model") or {}).get("default")),
        "auth": (auth._auth_file_path(), auth._load_auth_store().get("providers", {}).get("proof-provider")),
    }


@needs_agent
def test_sync_chat_named_provider_resolution_reads_alpha_home_env_config_and_auth(tree, chat_sync):
    _write_home_markers(tree)
    reads: dict = {}
    chat_sync.hooks["runtime"] = lambda: reads.__setitem__("runtime", _provider_resolution_reads())
    chat_sync.hooks["bundle"] = lambda: reads.__setitem__("bundle", Path(HC.get_hermes_home()))
    record: dict = {}
    _sid, handler = chat_sync(profile="alpha", agent_cls=_make_sync_agent_cls(record, fail=False))
    assert handler.status == 200
    got, alpha = reads["runtime"], tree["alpha"]
    _assert_named_alpha(got["probe"])
    for reader in ("auth_dotenv", "pool_dotenv"):
        assert got[reader][BOTH_DOTENV] == "alpha-both-v", (reader, got[reader])
        assert got[reader]["ALPHA_OWN"] == "alpha-own-v", (reader, got[reader])
        assert not got[reader]["PROOF_ROOT_ONLY"], (reader, "read the root .env", got[reader])
    assert got["home"] == alpha and reads["bundle"] == alpha
    assert got["config"] == (alpha / "config.yaml", "alpha-model")
    assert got["auth"] == (alpha / "auth.json", {"marker": "alpha"})


@needs_agent
@pytest.mark.parametrize("profile", [None, "default"])
def test_sync_chat_process_profile_provider_resolution_is_unchanged(tree, chat_sync, profile):
    _write_home_markers(tree)
    reads: dict = {}
    chat_sync.hooks["runtime"] = lambda: reads.__setitem__("runtime", _provider_resolution_reads())
    record: dict = {}
    _sid, handler = chat_sync(profile=profile, agent_cls=_make_sync_agent_cls(record, fail=False))
    assert handler.status == 200
    got, root = reads["runtime"], tree["default"]
    assert _secret(got["probe"], "PROOF_ROOT_ONLY") == "root-only-v"
    assert _secret(got["probe"], "BETA_SAVED") == "beta-saved-v"  # os.environ semantics, as before
    assert _secret(got["probe"], "ALPHA_OWN") is None
    for reader in ("auth_dotenv", "pool_dotenv"):
        assert got[reader][BOTH_DOTENV] == "default-both-v", (reader, got[reader])
        assert got[reader]["PROOF_ROOT_ONLY"] == "root-only-v" and not got[reader]["ALPHA_OWN"], got[reader]
    assert got["home"] == root
    assert got["config"] == (root / "config.yaml", "default-model")
    assert got["auth"] == (root / "auth.json", {"marker": "default"})


@needs_agent
@pytest.mark.parametrize("exit_path", ["returns", "raises", "unroutable_400"])
def test_sync_chat_named_turn_releases_the_profile_home_on_every_exit(tree, chat_sync, exit_path):
    before = (HC.get_hermes_home_override(), Path(HC.get_hermes_home()))
    seen: dict = {}

    def bundle():
        seen["bundle"] = (Path(HC.get_hermes_home()), SS.current_secret_scope() is not None)
        if exit_path == "unroutable_400":
            raise config_mod.CustomProviderRouteError("no usable route", reason="test_unroutable", hint="fix it")

    chat_sync.hooks["bundle"] = bundle
    agent_cls = _make_sync_agent_cls({}, fail=exit_path == "raises")
    if exit_path == "raises":
        with pytest.raises(RuntimeError, match=SENTINEL):
            chat_sync(profile="alpha", agent_cls=agent_cls)
    else:
        status = chat_sync(profile="alpha", agent_cls=agent_cls)[1].status
        assert status == (400 if exit_path == "unroutable_400" else 200)
    assert seen["bundle"] == (tree["alpha"], True), "provider setup ran outside alpha's home and scope"
    assert (HC.get_hermes_home_override(), Path(HC.get_hermes_home())) == before, "the profile home was not released"
    assert SS.current_secret_scope() is None


def _route_resolves_runtime_provider() -> bool:
    """Without an Agent the route has no hermes_cli.runtime_provider to call (it logs and goes on)."""
    try:
        import hermes_cli.runtime_provider  # noqa: F401
    except Exception:
        return False
    return True


@pytest.fixture
def scope_events(monkeypatch, fake_scope):
    """Record, in order, the route's profile-home scope and routed secret-scope bind/reset (stand-ins)."""
    import api.routes as routes

    events: list = []
    home_var = contextvars.ContextVar("ntss_fake_profile_home", default=None)

    @contextlib.contextmanager
    def fake_profile_home_turn_scope(profile_home):
        events.append(("home", Path(profile_home)))
        token = home_var.set(Path(profile_home))
        try:
            yield ""
        finally:
            home_var.reset(token)
            events.append(("home-released",))

    monkeypatch.setattr(routes, "profile_home_turn_scope", fake_profile_home_turn_scope)
    mod = profiles._resolve_secret_scope_module()
    set_scope, reset_scope = mod.set_secret_scope, mod.reset_secret_scope

    def recording_set(secrets, *, profile_home=None):
        events.append(("secret", Path(profile_home)))
        return set_scope(secrets, profile_home=profile_home)

    def recording_reset(token):
        events.append(("secret-reset",))
        return reset_scope(token)

    monkeypatch.setattr(mod, "set_secret_scope", recording_set)
    monkeypatch.setattr(mod, "reset_secret_scope", recording_reset)
    return types.SimpleNamespace(events=events, home=home_var, secret=fake_scope)


@pytest.mark.parametrize("exit_path", ["returns", "raises", "unroutable_400"])
@pytest.mark.parametrize("profile", ["alpha", None])
def test_sync_chat_holds_the_home_then_the_scope_from_provider_resolution_in_streaming_order(
        tree, chat_sync, scope_events, profile, exit_path):
    """Agent-independent: as in the streaming turn, the profile home is held first and the routed secret scope
    (another profile only) bound next, both before runtime-provider resolution; both are released, in reverse,
    on return, on a raised turn and on the unroutable-provider 400."""
    ev = scope_events.events
    chat_sync.hooks["runtime"] = lambda: ev.append(("runtime", scope_events.home.get(),
                                                   scope_events.secret.get() is not None))

    def bundle():
        ev.append(("bundle", scope_events.home.get(), scope_events.secret.get() is not None))
        if exit_path == "unroutable_400":
            raise config_mod.CustomProviderRouteError("no usable route", reason="test_unroutable", hint="fix it")

    chat_sync.hooks["bundle"] = bundle
    seen: dict = {}
    agent_cls = _scope_agent_cls(scope_events.secret, seen, fail=exit_path == "raises")
    if exit_path == "raises":
        with pytest.raises(RuntimeError, match=SENTINEL):
            chat_sync(profile=profile, agent_cls=agent_cls)
    else:
        chat_sync(profile=profile, agent_cls=agent_cls)
    home = tree[profile or "default"]
    routed = profile is not None
    runtime = [("runtime", home, routed)] if _route_resolves_runtime_provider() else []
    expected = [("home", home)] + ([("secret", home)] if routed else []) + runtime + [("bundle", home, routed)]
    if exit_path != "unroutable_400":
        assert set(seen) == {"construct", "turn"}
    expected += ([("secret-reset",)] if routed else []) + [("home-released",)]
    assert ev == expected
    assert scope_events.home.get() is None and scope_events.secret.get() is None
