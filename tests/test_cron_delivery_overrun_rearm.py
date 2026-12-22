"""The cron delivery picker must not lose a platform whose plugin load overran the Agent's deadline.

Materializing the Agent's platform registry imports every platform SDK, and the Agent bounds each
plugin's import + register() by ``plugins.load_timeout_seconds`` (10 s by default). On a CPU-starved
host the discord.py import overruns that deadline. The Agent then abandons the worker, marks the
plugin failed and consumes its lazy loader, so on a WebUI that never re-armed it the picker lacked
'discord' until restart. That was the plain-master full-suite failure of
test_cron_delivery_options.py::test_delivery_options_includes_common_platforms under load.

These tests need no real Agent: the Agent modules the handler imports are replaced with fakes that
model the Agent's overrun state (``failed_loads`` / ``rearm_failed_platform``).
"""

from __future__ import annotations

import sys
import time
import types

import api.routes as routes

_TIMEOUT_ERROR = "load timed out after 10s (import + register() never returned)"


def _entry(name, env_var):
    return types.SimpleNamespace(name=name, label=name.capitalize(), cron_deliver_env_var=env_var)


class _Registry:
    @staticmethod
    def current_scope_key():
        return "test-scope"

    def __init__(self, entries):
        self.entries = {e.name: e for e in entries}
        self.deferred = {}

    def all_entries(self):
        for name, entry in list(self.deferred.items()):  # materialize re-armed loaders
            self.entries[name] = entry
            del self.deferred[name]
        return list(self.entries.values())


class _Manager:
    """Models the Agent's PluginManager after a platform load overran its deadline."""

    def __init__(self, registry, failed, *, alive_polls=0):
        self.registry = registry
        self.failed = dict(failed)  # platform name -> (error text, entry it registers once loaded)
        self.alive_polls = alive_polls  # rearm refuses this many times (abandoned import still running)
        self.rearm_calls = []

    @staticmethod
    def _platform_name_from_manifest(manifest):
        return manifest.name[: -len("-platform")]

    def failed_loads(self):
        return [
            types.SimpleNamespace(
                manifest=types.SimpleNamespace(name=f"{name}-platform", kind="platform"),
                error=error, load_failed=True, enabled=False,
            )
            for name, (error, _entry) in self.failed.items()
        ]

    def rearm_failed_platform(self, name):
        self.rearm_calls.append(name)
        if name not in self.failed:
            return False
        if self.alive_polls > 0:
            self.alive_polls -= 1
            return False
        _error, entry = self.failed.pop(name)
        self.registry.deferred[name] = entry
        return True


def _install(monkeypatch, registry, manager):
    monkeypatch.setitem(sys.modules, "cron.scheduler_delivery",
                        types.SimpleNamespace(_KNOWN_DELIVERY_PLATFORMS=frozenset({"webhook"})))
    monkeypatch.setitem(sys.modules, "cron.scheduler", None)
    plugins = types.ModuleType("hermes_cli.plugins")
    plugins._plugin_managers_by_home = {}
    plugins.discover_plugins = lambda *a, **k: None
    if manager is not None:
        plugins.get_plugin_manager = lambda: manager
    monkeypatch.setitem(sys.modules, "hermes_cli.plugins", plugins)
    registry_mod = types.ModuleType("gateway.platform_registry")
    registry_mod.platform_registry = registry
    monkeypatch.setitem(sys.modules, "gateway.platform_registry", registry_mod)


def _values(monkeypatch):
    captured = {}

    def _j(_handler, payload, status=200, *_a, **_k):
        captured.update(payload=payload, status=status)
        return True

    monkeypatch.setattr(routes, "j", _j)
    routes._handle_cron_delivery_options(object())
    assert captured.get("status") == 200, captured
    return [p["value"] for p in captured["payload"]["platforms"]]


def _overrun_state(**manager_kw):
    registry = _Registry([_entry("telegram", "TELEGRAM_HOME_CHANNEL"), _entry("slack", "SLACK_HOME_CHANNEL")])
    manager = _Manager(registry, {"discord": (_TIMEOUT_ERROR, _entry("discord", "DISCORD_HOME_CHANNEL"))},
                       **manager_kw)
    return registry, manager


def test_platform_whose_load_overran_the_deadline_is_rearmed_and_offered(monkeypatch):
    registry, manager = _overrun_state()
    _install(monkeypatch, registry, manager)

    values = _values(monkeypatch)

    assert "discord" in values, values
    assert {"telegram", "slack"} <= set(values)
    assert manager.rearm_calls == ["discord"]


def test_rearm_waits_for_the_abandoned_import_to_finish(monkeypatch):
    # The Agent refuses to re-arm while the abandoned import is still running.
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARM_POLL_S", 0.01, raising=False)
    registry, manager = _overrun_state(alive_polls=3)
    _install(monkeypatch, registry, manager)

    values = _values(monkeypatch)

    assert "discord" in values, values
    assert manager.rearm_calls == ["discord"] * 4


def test_rearm_wait_is_bounded(monkeypatch):
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARM_POLL_S", 0.01, raising=False)
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARM_WAIT_S", 0.2, raising=False)
    registry, manager = _overrun_state(alive_polls=10**6)  # the abandoned import never finishes
    _install(monkeypatch, registry, manager)

    started = time.monotonic()
    values = _values(monkeypatch)
    elapsed = time.monotonic() - started

    assert elapsed < 5, elapsed
    assert manager.rearm_calls, "the handler never tried to re-arm the overrun platform"
    assert "discord" not in values  # still loading: omitted, not invented
    assert {"telegram", "slack"} <= set(values)


def test_platform_rearmed_by_a_concurrent_request_is_still_offered(monkeypatch):
    # Two picker requests overlap. While this one waits, the other re-arms the platform, so this
    # request re-arms nothing itself, yet it must enumerate after that and offer the platform.
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARM_POLL_S", 0.01, raising=False)
    registry, manager = _overrun_state(alive_polls=10**6)
    polls = {"n": 0}
    real_failed_loads = manager.failed_loads

    def failed_loads():
        polls["n"] += 1
        if polls["n"] == 2 and "discord" in manager.failed:  # the other request wins the re-arm
            _error, entry = manager.failed.pop("discord")
            registry.deferred["discord"] = entry
        return real_failed_loads()

    manager.failed_loads = failed_loads
    _install(monkeypatch, registry, manager)

    values = _values(monkeypatch)

    assert polls["n"] >= 2, "the handler never checked for overrun platforms"
    assert "discord" in values, values


def test_a_load_that_raised_is_not_retried(monkeypatch):
    registry = _Registry([_entry("telegram", "TELEGRAM_HOME_CHANNEL")])
    manager = _Manager(registry, {"discord": ("No module named 'discord'", _entry("discord", "DISCORD_HOME_CHANNEL"))})
    _install(monkeypatch, registry, manager)

    values = _values(monkeypatch)

    assert manager.rearm_calls == []
    assert "discord" not in values


def test_agent_without_rearm_support_keeps_the_registry_list(monkeypatch):
    registry = _Registry([_entry("telegram", "TELEGRAM_HOME_CHANNEL")])
    _install(monkeypatch, registry, types.SimpleNamespace())  # no failed_loads / rearm_failed_platform

    assert "telegram" in _values(monkeypatch)
