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


def _drop_probe_attribute() -> None:
    # With the Agent installed, a restore binds the probe on the real hermes_cli package.
    package = sys.modules.get("hermes_cli")
    if package is not None:
        vars(package).pop("_identity_guard_probe", None)


@pytest.fixture
def probe_package(monkeypatch):
    parent = _fake_module(_PROBE, package=True)
    child = _fake_module(f"{_PROBE}.auth")
    parent.auth = child
    monkeypatch.setitem(sys.modules, _PROBE, parent)
    monkeypatch.setitem(sys.modules, f"{_PROBE}.auth", child)
    yield parent, child
    _drop_probe_attribute()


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


def test_the_restore_does_not_depend_on_snapshot_order(probe_package):
    parent, child = probe_package
    # A child listed before its package, as the Agent lists hermes_cli.left_core_migration.*.
    snapshot = {f"{_PROBE}.auth": child, _PROBE: parent}
    second_parent = _fake_module(_PROBE, package=True)
    second_child = _fake_module(f"{_PROBE}.auth")
    second_parent.auth = second_child
    parent.auth = second_child
    sys.modules[_PROBE] = second_parent
    sys.modules[f"{_PROBE}.auth"] = second_child

    conftest._restore_hermes_cli_submodules(snapshot)

    assert sys.modules[_PROBE] is parent
    assert sys.modules[f"{_PROBE}.auth"] is child
    assert parent.auth is child


def test_submodules_first_imported_during_a_test_are_left_alone(probe_package, monkeypatch):
    snapshot = conftest._hermes_cli_submodules_snapshot()
    later = _fake_module(f"{_PROBE}.later")
    monkeypatch.setitem(sys.modules, f"{_PROBE}.later", later)

    conftest._restore_hermes_cli_submodules(snapshot)

    assert sys.modules[f"{_PROBE}.later"] is later


@pytest.fixture(scope="class")
def probe_registered_before_the_guard():
    """Class scope on purpose: pytest sets this up before the function-scoped autouse
    guard takes its snapshot, and tears it down after the guard has restored."""
    probe = _fake_module(_PROBE, package=True)
    sys.modules[_PROBE] = probe
    yield probe
    after_the_guard = sys.modules.pop(_PROBE, None)
    _drop_probe_attribute()
    assert after_the_guard is probe, "the autouse guard did not put the replaced submodule back"


class TestTheAutouseGuardIsWired:
    def test_a_submodule_replaced_during_a_test_is_back_afterwards(
        self, probe_registered_before_the_guard
    ):
        # Checked in the class-scoped fixture's teardown, which runs after the guard's.
        sys.modules[_PROBE] = _fake_module(_PROBE, package=True)


def _credential_pool_auth_bindings(credential_pool) -> dict[str, object]:
    """Every ``auth_mod`` the Agent's credential pool bound at import time.

    Older Agents have one module, agent/credential_pool.py. Newer ones split it into a
    package whose facade re-exports names but whose submodules (entries, pool, seeding)
    each do ``import hermes_cli.auth as auth_mod`` themselves. Only submodules already
    imported are read: importing one here could fail on an optional dependency, and a
    binding made inside this helper would be the registered module by construction.
    """
    bindings = {}
    if getattr(credential_pool, "auth_mod", None) is not None:
        bindings[credential_pool.__name__] = credential_pool.auth_mod
    if hasattr(credential_pool, "__path__"):
        import pkgutil

        for info in pkgutil.iter_modules(credential_pool.__path__):
            name = f"{credential_pool.__name__}.{info.name}"
            sub = sys.modules.get(name)
            bound = getattr(sub, "auth_mod", None)
            if bound is not None:
                bindings[name] = bound
    return bindings


def test_the_agent_credential_pool_and_a_fresh_import_agree_after_the_restore():
    """The real mechanism: after the restore, a lazy import of hermes_cli.auth returns
    the same object the Agent's credential pool bound at import time, on both the
    single-module and the package layout."""
    credential_pool = pytest.importorskip("agent.credential_pool")
    bindings = _credential_pool_auth_bindings(credential_pool)
    if not bindings:
        pytest.skip("this Agent's credential_pool does not bind hermes_cli.auth as auth_mod")
    # Not a skip: a split here is the state this test exists to catch.
    for owner, bound in bindings.items():
        assert sys.modules.get("hermes_cli.auth") is bound, (
            f"{owner}.auth_mod is not the registered hermes_cli.auth before this test; "
            "an earlier test split it"
        )
    auth_mod = next(iter(bindings.values()))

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
