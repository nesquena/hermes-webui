"""The cron delivery picker must not lose a platform whose plugin load overran the Agent's deadline.

Materializing the Agent's platform registry imports every platform SDK, and the Agent bounds each
plugin's import + register() by ``plugins.load_timeout_seconds`` (10 s by default). On a CPU-starved
host the discord.py import overruns that deadline. The Agent then abandons the worker, marks the
plugin failed and consumes its lazy loader, so on a WebUI that never re-armed it the picker lacked
'discord' until restart. That was the plain-master full-suite failure of
test_cron_delivery_options.py::test_delivery_options_includes_common_platforms under load.

These tests need no real Agent: the Agent modules the handler imports are replaced with fakes that
model the Agent's overrun state (``failed_loads`` / ``rearm_failed_platform``). Like the Agent, the fake
keeps one failed-load record object per load attempt, so a still-stuck load keeps its identity.
"""

from __future__ import annotations

import sys
import threading
import time
import types

import pytest

import api.routes as routes

_TIMEOUT_ERROR = "load timed out after 10s (import + register() never returned)"


@pytest.fixture(autouse=True)
def _fresh_rearm_wait_state(monkeypatch):
    # The handler remembers, per process, which stuck loads it already waited for.
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARM_WAITED", {}, raising=False)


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
        self.failed = {}  # platform name -> (failed-load record, entry it registers once loaded)
        for name, (error, entry) in failed.items():
            self.fail(name, error, entry)
        self.alive_polls = alive_polls  # rearm refuses this many times (abandoned import still running)
        self.rearm_calls = []

    @staticmethod
    def _platform_name_from_manifest(manifest):
        return manifest.name[: -len("-platform")]

    def fail(self, name, error, entry):
        """A new load attempt of ``name`` failed: like the Agent, record it in a new object."""
        record = types.SimpleNamespace(
            manifest=types.SimpleNamespace(name=f"{name}-platform", kind="platform"),
            error=error, load_failed=True, enabled=False,
        )
        self.registry.entries.pop(name, None)
        self.failed[name] = (record, entry)

    def failed_loads(self):
        return [record for record, _entry in self.failed.values()]

    def rearm_failed_platform(self, name):
        self.rearm_calls.append(name)
        if name not in self.failed:
            return False
        if self.alive_polls > 0:
            self.alive_polls -= 1
            return False
        _record, entry = self.failed.pop(name)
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
            _record, entry = manager.failed.pop("discord")
            registry.deferred["discord"] = entry
        return real_failed_loads()

    manager.failed_loads = failed_loads
    _install(monkeypatch, registry, manager)

    values = _values(monkeypatch)

    assert polls["n"] >= 2, "the handler never checked for overrun platforms"
    assert "discord" in values, values


def _timed_open(monkeypatch):
    started = time.monotonic()
    values = _values(monkeypatch)
    return values, time.monotonic() - started


def test_a_load_that_stays_stuck_is_waited_for_once_not_on_every_open(monkeypatch):
    # The picker form fetches the list on every open. While the abandoned import is still running,
    # only the first open may spend the wait; later opens try the re-arm once and return at once.
    wait_s = 1.0
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARM_POLL_S", 0.01, raising=False)
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARM_WAIT_S", wait_s, raising=False)
    registry, manager = _overrun_state(alive_polls=10**6)  # the abandoned import never finishes
    _install(monkeypatch, registry, manager)

    first, first_s = _timed_open(monkeypatch)
    calls_after_first = len(manager.rearm_calls)
    second, second_s = _timed_open(monkeypatch)
    third, third_s = _timed_open(monkeypatch)

    assert first_s >= wait_s, first_s  # the first open waited for the abandoned import
    assert second_s < wait_s / 3, (first_s, second_s)
    assert third_s < wait_s / 3, (first_s, third_s)
    assert first_s + second_s + third_s < 2 * wait_s, (first_s, second_s, third_s)
    # Later opens still try the re-arm, once each, so the platform returns when the import ends.
    assert manager.rearm_calls[calls_after_first:] == ["discord", "discord"]
    for values in (first, second, third):
        assert "discord" not in values  # still loading: omitted, not invented
        assert {"telegram", "slack"} <= set(values)

    manager.alive_polls = 0  # the abandoned import finished
    fourth, fourth_s = _timed_open(monkeypatch)
    assert "discord" in fourth, fourth
    assert fourth_s < wait_s / 3, fourth_s


def test_a_new_overrun_after_a_successful_rearm_gets_its_own_wait(monkeypatch):
    wait_s = 1.0
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARM_POLL_S", 0.01, raising=False)
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARM_WAIT_S", wait_s, raising=False)
    registry, manager = _overrun_state(alive_polls=10**6)
    discord = _entry("discord", "DISCORD_HOME_CHANNEL")
    _install(monkeypatch, registry, manager)

    _values_1, first_s = _timed_open(monkeypatch)
    _values_2, second_s = _timed_open(monkeypatch)
    assert first_s >= wait_s, first_s
    assert second_s < wait_s / 3, second_s

    manager.alive_polls = 0  # the import finishes; the next open re-arms and offers the platform
    healed, _ = _timed_open(monkeypatch)
    assert "discord" in healed, healed

    # The platform's next load overruns again (a new failed-load record): a new stuck load.
    manager.fail("discord", _TIMEOUT_ERROR, discord)
    manager.alive_polls = 10**6
    new_values, new_s = _timed_open(monkeypatch)
    again_values, again_s = _timed_open(monkeypatch)

    assert new_s >= wait_s, new_s  # the new overrun gets its own wait
    assert again_s < wait_s / 3, again_s  # and again only once
    assert "discord" not in new_values and "discord" not in again_values


def test_concurrent_opens_of_a_stuck_load_share_one_wait(monkeypatch):
    # The server handles requests on concurrent threads: two opens that see the same stuck load at the
    # same time must not both wait for it.
    wait_s = 1.0
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARM_POLL_S", 0.01, raising=False)
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARM_WAIT_S", wait_s, raising=False)
    registry, manager = _overrun_state(alive_polls=10**6)
    _install(monkeypatch, registry, manager)
    results = {}

    def _j(_handler, payload, status=200, *_a, **_k):
        results.setdefault(threading.get_ident(), {}).update(status=status)
        return True

    monkeypatch.setattr(routes, "j", _j)
    start = threading.Barrier(2)
    elapsed = []

    def _open():
        start.wait()
        started = time.monotonic()
        routes._handle_cron_delivery_options(object())
        elapsed.append(time.monotonic() - started)

    threads = [threading.Thread(target=_open) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)

    assert [r["status"] for r in results.values()] == [200, 200], results
    fast, slow = sorted(elapsed)
    assert slow >= wait_s, elapsed
    assert fast < wait_s / 3, elapsed


def test_a_load_refused_at_the_abandoned_loader_cap_is_retried_without_waiting(monkeypatch):
    # The Agent refuses a load, before starting any worker, while 8 abandoned loaders are still alive.
    # That clears as they finish, so it is retried, and the re-arm succeeds at once (no wait).
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARM_WAIT_S", 5.0, raising=False)
    registry = _Registry([_entry("telegram", "TELEGRAM_HOME_CHANNEL")])
    refused = ("not loaded: 8 abandoned plugin loader thread(s) are still running "
               "(plugins.load_timeout_seconds); restart Hermes to retry")
    manager = _Manager(registry, {"discord": (refused, _entry("discord", "DISCORD_HOME_CHANNEL"))})
    _install(monkeypatch, registry, manager)

    values, elapsed = _timed_open(monkeypatch)

    assert manager.rearm_calls == ["discord"]
    assert "discord" in values, values
    assert elapsed < 1.0, elapsed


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
