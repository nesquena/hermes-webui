"""The suite's hermes_cli guard keeps one module object per hermes_cli submodule.

tests/test_issue2305_profile_create_seeds_skills.py deletes every hermes_cli.* entry
from sys.modules and puts back only the package and hermes_cli.profiles. The next
``import hermes_cli.auth`` then built a second module object, while Agent modules such as
agent/credential_pool.py still held the first. The Agent's auth-store lock tracks
re-entrancy per module object, so a credential-pool write deadlocked on its own flock
until the 15 s lock timeout. In the full suite that failed two provider tests and timed
out the test server's /api/onboarding/status, which made the onboarding integration test
error at setup.
"""
from __future__ import annotations

import importlib
import sys
import types

import pytest

import tests.conftest as conftest

_PROBE = "hermes_cli._identity_guard_probe"


def _fake_module(name: str, *, package: bool = False) -> types.ModuleType:
    mod = types.ModuleType(name)
    rel = name.replace(".", "/")
    mod.__file__ = f"/fake/{rel}/__init__.py" if package else f"/fake/{rel}.py"
    if package:
        mod.__path__ = []
    return mod


@pytest.fixture
def probe_package(monkeypatch):
    parent = _fake_module(_PROBE, package=True)
    child = _fake_module(f"{_PROBE}.auth")
    parent.auth = child
    monkeypatch.setitem(sys.modules, _PROBE, parent)
    monkeypatch.setitem(sys.modules, f"{_PROBE}.auth", child)
    return parent, child


def test_snapshot_lists_on_disk_submodules_only(probe_package, monkeypatch):
    parent, child = probe_package
    stub = types.ModuleType("hermes_cli._identity_guard_stub")  # no __file__, like a test stub
    monkeypatch.setitem(sys.modules, "hermes_cli._identity_guard_stub", stub)

    snapshot = conftest._hermes_cli_submodules_snapshot()

    assert snapshot[_PROBE] is parent
    assert snapshot[f"{_PROBE}.auth"] is child
    assert "hermes_cli._identity_guard_stub" not in snapshot


def test_a_deleted_then_reimported_submodule_is_put_back(probe_package):
    parent, child = probe_package
    snapshot = conftest._hermes_cli_submodules_snapshot()

    # What test_issue2305's helper does: drop the entries, then a later import builds a
    # second copy and binds it on the parent package.
    del sys.modules[f"{_PROBE}.auth"]
    second = _fake_module(f"{_PROBE}.auth")
    sys.modules[f"{_PROBE}.auth"] = second
    parent.auth = second

    conftest._restore_hermes_cli_submodules(snapshot)

    assert sys.modules[f"{_PROBE}.auth"] is child
    assert parent.auth is child


def test_a_deleted_submodule_that_was_not_reimported_is_put_back(probe_package):
    parent, child = probe_package
    snapshot = conftest._hermes_cli_submodules_snapshot()

    del sys.modules[f"{_PROBE}.auth"]
    del sys.modules[_PROBE]

    conftest._restore_hermes_cli_submodules(snapshot)

    assert sys.modules[_PROBE] is parent
    assert sys.modules[f"{_PROBE}.auth"] is child


def test_submodules_first_imported_during_a_test_are_left_alone(probe_package, monkeypatch):
    snapshot = conftest._hermes_cli_submodules_snapshot()
    later = _fake_module(f"{_PROBE}.later")
    monkeypatch.setitem(sys.modules, f"{_PROBE}.later", later)

    conftest._restore_hermes_cli_submodules(snapshot)

    assert sys.modules[f"{_PROBE}.later"] is later


def test_the_agent_credential_pool_and_a_fresh_import_agree_after_the_restore():
    """The real mechanism: after the restore, a lazy import of hermes_cli.auth returns
    the same object agent/credential_pool.py bound at import time."""
    credential_pool = pytest.importorskip("agent.credential_pool")
    auth_mod = getattr(credential_pool, "auth_mod", None)
    if auth_mod is None or sys.modules.get("hermes_cli.auth") is not auth_mod:
        pytest.skip("this Agent's credential_pool does not bind hermes_cli.auth as auth_mod")

    snapshot = conftest._hermes_cli_submodules_snapshot()
    real = {name: mod for name, mod in sys.modules.items() if name.startswith("hermes_cli.")}
    try:
        for name in real:
            del sys.modules[name]
        fresh = importlib.import_module("hermes_cli.auth")
        assert fresh is not auth_mod  # the split the guard has to repair

        conftest._restore_hermes_cli_submodules(snapshot)

        assert importlib.import_module("hermes_cli.auth") is auth_mod
        from hermes_cli import auth as via_package

        assert via_package is auth_mod
    finally:
        for name in [n for n in sys.modules if n.startswith("hermes_cli.")]:
            if name not in real:
                del sys.modules[name]
        sys.modules.update(real)
        conftest._restore_hermes_cli_submodules(real)
