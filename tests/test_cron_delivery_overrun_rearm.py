"""The cron delivery picker must not lose a platform whose plugin load overran the Agent's deadline.

Materializing the Agent's platform registry imports every platform SDK, and the Agent bounds each
plugin's import + register() by ``plugins.load_timeout_seconds`` (10 s by default). On a CPU-starved
host the discord.py import overruns that deadline. The Agent then abandons the worker, marks the
plugin failed and consumes its lazy loader, so on a WebUI that never re-armed it the picker lacked
'discord' until restart. That was the plain-master full-suite failure of
test_cron_delivery_options.py::test_delivery_options_includes_common_platforms under load.

Each picker open re-arms such a platform without waiting, before it enumerates the registry.
The request must not sleep or poll for an abandoned import: the frontend gives the picker 30 s, and
on a fresh process with two stuck imports the Agent's own deadlines already spend 20 s of it.
A re-armed platform loads again inside that enumeration (up to one load deadline), so an open
re-arms at most one platform, only one request at a time may re-arm, and a platform whose retried
overrun overran again is not retried.

These tests need no real Agent: the Agent modules the handler imports are replaced with fakes that
model the Agent's overrun state (``failed_loads`` / ``rearm_failed_platform``).
"""

from __future__ import annotations

import sys
import threading
import time
import types

import pytest

import api.routes as routes

_TIMEOUT_ERROR = "load timed out after 10s (import + register() never returned)"


class _Clock:
    """Stands in for the ``time`` module inside api.routes: records sleeps and never really sleeps."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(routes, "time", fake)
    return fake


@pytest.fixture(autouse=True)
def _fresh_rearm_record(monkeypatch):
    # The handler remembers, per plugin manager, which overruns it already retried, and lets one
    # request at a time re-arm.
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARMED", {}, raising=False)
    monkeypatch.setattr(routes, "_CRON_DELIVERY_REARM_TURN", threading.Lock(), raising=False)


def _entry(name, env_var):
    return types.SimpleNamespace(name=name, label=name.capitalize(), cron_deliver_env_var=env_var)


class _Registry:
    @staticmethod
    def current_scope_key():
        return "test-scope"

    def __init__(self, entries):
        self.entries = {e.name: e for e in entries}
        self.deferred = {}
        self.events = []

    def all_entries(self):
        self.events.append("all_entries")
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
        self.registry.events.append(f"rearm:{name}")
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


def test_platform_whose_load_overran_the_deadline_is_rearmed_and_offered(monkeypatch, clock):
    registry, manager = _overrun_state()
    _install(monkeypatch, registry, manager)

    values = _values(monkeypatch)

    assert "discord" in values, values
    assert {"telegram", "slack"} <= set(values)
    assert manager.rearm_calls == ["discord"]
    assert clock.sleeps == []


def test_a_still_stuck_load_returns_promptly_without_polling(monkeypatch, clock):
    # The abandoned import is still running, so the Agent refuses the re-arm. The request must not
    # sleep or poll for it: it tries the re-arm once and returns the platforms it has.
    registry, manager = _overrun_state(alive_polls=10**6)  # the abandoned import never finishes
    _install(monkeypatch, registry, manager)
    started = clock.now

    values = _values(monkeypatch)

    assert clock.sleeps == [], f"the request slept {len(clock.sleeps)} time(s) for the stuck import"
    assert clock.now == started  # no time passed on the request's clock
    assert manager.rearm_calls == ["discord"]  # tried once, not polled
    assert "discord" not in values  # still loading: omitted, not invented
    assert {"telegram", "slack"} <= set(values)


def test_the_rearm_runs_before_the_one_enumeration(monkeypatch, clock):
    # The handler enumerates the registry once, after the re-arm step, like master's single
    # enumeration. A fresh process therefore runs master's loads on its first open, and no more.
    registry, manager = _overrun_state()
    _install(monkeypatch, registry, manager)

    _values(monkeypatch)

    assert registry.events == ["rearm:discord", "all_entries"]


def test_a_stuck_load_heals_on_a_later_open_once_its_import_ends(monkeypatch, clock):
    # The picker form fetches the list on every open. While the abandoned import is still running,
    # each open tries the re-arm once and returns; the first open after the import ends offers it.
    registry, manager = _overrun_state(alive_polls=10**6)
    _install(monkeypatch, registry, manager)

    stuck = [_values(monkeypatch) for _ in range(3)]
    assert manager.rearm_calls == ["discord"] * 3
    for values in stuck:
        assert "discord" not in values
        assert {"telegram", "slack"} <= set(values)

    manager.alive_polls = 0  # the abandoned import finished
    assert "discord" in _values(monkeypatch)
    assert clock.sleeps == []


def test_a_platform_whose_rearmed_load_overran_again_is_not_rearmed_again(monkeypatch, clock):
    # A re-armed platform loads again inside the request's enumeration, for up to the load deadline.
    # If that retried load overruns too, re-arming it on every later open would add one deadline to
    # each open after its abandoned worker ends. It is retried once per process, then left out.
    registry, manager = _overrun_state()
    discord = _entry("discord", "DISCORD_HOME_CHANNEL")
    _install(monkeypatch, registry, manager)

    assert "discord" in _values(monkeypatch)  # the one retry
    manager.fail("discord", _TIMEOUT_ERROR, discord)  # ...whose load overran again

    for _ in range(3):
        values = _values(monkeypatch)
        assert "discord" not in values
        assert {"telegram", "slack"} <= set(values)
    assert manager.rearm_calls == ["discord"], manager.rearm_calls
    assert clock.sleeps == []


def test_each_open_rearms_at_most_one_platform(monkeypatch, clock):
    # Every re-armed platform loads again in the same request, so one open re-arms one platform and
    # adds at most one load deadline; the others follow on later opens.
    registry = _Registry([_entry("telegram", "TELEGRAM_HOME_CHANNEL")])
    manager = _Manager(registry, {
        "discord": (_TIMEOUT_ERROR, _entry("discord", "DISCORD_HOME_CHANNEL")),
        "slack": (_TIMEOUT_ERROR, _entry("slack", "SLACK_HOME_CHANNEL")),
    })
    _install(monkeypatch, registry, manager)

    first = _values(monkeypatch)
    assert manager.rearm_calls == ["discord"]
    assert "discord" in first and "slack" not in first

    second = _values(monkeypatch)
    assert manager.rearm_calls == ["discord", "slack"]
    assert {"discord", "slack"} <= set(second)
    assert clock.sleeps == []


def test_a_cap_refusal_after_a_rearm_stays_retryable(monkeypatch, clock):
    # The retried load was refused at the abandoned-loader cap: it ran no import, so it is not an
    # overrun of the retry, and a later open re-arms it again.
    registry, manager = _overrun_state()
    discord = _entry("discord", "DISCORD_HOME_CHANNEL")
    refused = ("not loaded: 8 abandoned plugin loader thread(s) are still running "
               "(plugins.load_timeout_seconds); restart Hermes to retry")
    _install(monkeypatch, registry, manager)

    assert "discord" in _values(monkeypatch)
    manager.fail("discord", refused, discord)

    assert "discord" in _values(monkeypatch)
    assert manager.rearm_calls == ["discord", "discord"]


def test_refused_twice_then_first_real_overrun_gets_its_retry(monkeypatch, clock):
    # A cap refusal ran no import, so re-arming it is not a retry of an overrun: when the platform's
    # first real import then overruns, it still gets its one retry.
    refused = ("not loaded: 8 abandoned plugin loader thread(s) are still running "
               "(plugins.load_timeout_seconds); restart Hermes to retry")
    registry, manager = _overrun_state()
    discord = _entry("discord", "DISCORD_HOME_CHANNEL")
    _install(monkeypatch, registry, manager)
    manager.fail("discord", refused, discord)
    _values(monkeypatch)  # re-armed, refused again: no import ran
    manager.fail("discord", refused, discord)
    _values(monkeypatch)  # re-armed: the first real import overruns
    manager.fail("discord", _TIMEOUT_ERROR, discord)

    assert "discord" in _values(monkeypatch)  # its one retry
    assert manager.rearm_calls == ["discord", "discord", "discord"]


def test_an_open_while_another_request_holds_the_rearm_turn_does_not_rearm(monkeypatch, clock):
    # Overlapping opens must not each re-arm (and reload) a different platform behind the Agent's
    # discovery lock: only the request holding the turn re-arms; the others just enumerate.
    registry, manager = _overrun_state()
    _install(monkeypatch, registry, manager)

    assert routes._CRON_DELIVERY_REARM_TURN.acquire(blocking=False)  # another request's turn
    try:
        values = _values(monkeypatch)
    finally:
        routes._CRON_DELIVERY_REARM_TURN.release()
    assert manager.rearm_calls == []
    assert "discord" not in values and {"telegram", "slack"} <= set(values)

    assert "discord" in _values(monkeypatch)  # the next open takes the turn
    assert manager.rearm_calls == ["discord"]
    assert clock.sleeps == []


def test_platform_rearmed_by_a_concurrent_request_is_still_offered(monkeypatch, clock):
    # Two picker requests overlap. Between this request's failed-load check and its own re-arm call,
    # the other request re-arms the platform. This request re-arms nothing itself, yet it must
    # enumerate after that and offer the platform.
    registry, manager = _overrun_state()
    real_failed_loads = manager.failed_loads

    def failed_loads():
        records = real_failed_loads()
        if "discord" in manager.failed:  # the other request wins the re-arm
            _record, entry = manager.failed.pop("discord")
            registry.deferred["discord"] = entry
        return records

    manager.failed_loads = failed_loads
    _install(monkeypatch, registry, manager)

    values = _values(monkeypatch)

    assert manager.rearm_calls == ["discord"]  # tried, and refused: already re-armed
    assert "discord" in values, values


def test_concurrent_opens_of_a_stuck_load_both_return_without_waiting(monkeypatch, clock):
    # The server handles requests on concurrent threads: neither of two opens that see the same
    # stuck load at the same time may wait for it.
    registry, manager = _overrun_state(alive_polls=10**6)
    _install(monkeypatch, registry, manager)
    results = {}
    lock = threading.Lock()

    def _j(_handler, payload, status=200, *_a, **_k):
        with lock:
            results[threading.get_ident()] = (status, [p["value"] for p in payload["platforms"]])
        return True

    monkeypatch.setattr(routes, "j", _j)
    start = threading.Barrier(2)

    def _open():
        start.wait()
        routes._handle_cron_delivery_options(object())

    threads = [threading.Thread(target=_open) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)

    assert not any(t.is_alive() for t in threads)
    assert [status for status, _values_ in results.values()] == [200, 200], results
    for _status, values in results.values():
        assert "discord" not in values and {"telegram", "slack"} <= set(values)
    assert clock.sleeps == []
    # Each open holding the re-arm turn tries the re-arm once (the Agent refuses it while the import
    # still runs); when the two opens overlap, only the one holding the turn tries.
    assert manager.rearm_calls in (["discord"], ["discord", "discord"]), manager.rearm_calls


def test_a_load_refused_at_the_abandoned_loader_cap_is_retried(monkeypatch, clock):
    # The Agent refuses a load, before starting any worker, while 8 abandoned loaders are still alive.
    # That clears as they finish, so it is retried, and the re-arm succeeds at once.
    registry = _Registry([_entry("telegram", "TELEGRAM_HOME_CHANNEL")])
    refused = ("not loaded: 8 abandoned plugin loader thread(s) are still running "
               "(plugins.load_timeout_seconds); restart Hermes to retry")
    manager = _Manager(registry, {"discord": (refused, _entry("discord", "DISCORD_HOME_CHANNEL"))})
    _install(monkeypatch, registry, manager)

    values = _values(monkeypatch)

    assert manager.rearm_calls == ["discord"]
    assert "discord" in values, values
    assert clock.sleeps == []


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
