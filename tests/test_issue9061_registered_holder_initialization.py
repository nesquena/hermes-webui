"""Provider-initialization consistency when an instance's ownership is released.

A ``__slots__`` provider cannot be weakly referenced. The #8517 shared-instance
guard tracks it so a second profile cannot rebind it while it still serves the
first profile. Releasing its ownership entry with its last manager (#9061 item 1)
must not confuse a manager that has not CLAIMED the instance yet with an instance
nobody holds.

A manager registers a provider with ``MemoryManager.add_provider`` and then calls
``MemoryManager.initialize_all`` to claim and initialize it. Between those two
calls (or while it holds the instance for the same profile before its own
``initialize_all``) the manager is already a live holder of that instance. If the
guard releases ownership when the manager that claimed it first dies, another
profile can claim and initialize the instance in between; the still-registered
manager's own ``initialize_all`` is then refused and drops the provider it had
already registered.

These tests drive that path through the REAL ``MemoryManager.add_provider`` and
``MemoryManager.initialize_all`` API. Every pre-repair failure is a product
assertion (the provider is kept, dropped, or initialized for the wrong home), not
a missing-symbol or fixture error.
"""
from __future__ import annotations

import gc
import sys

import pytest


@pytest.fixture
def scope(monkeypatch):
    """Fresh guard state without requiring new symbols on baseline trees."""
    import api.memory_profile_scope as scope  # noqa: PLC0415

    monkeypatch.setattr(scope, "_logged_once", set())
    monkeypatch.setattr(scope, "_instance_owners", {})
    if hasattr(scope, "_pending_instance_forgets"):
        monkeypatch.setattr(scope, "_pending_instance_forgets", [])
    if hasattr(scope, "_instance_registered_holders"):
        monkeypatch.setattr(scope, "_instance_registered_holders", {})
    # Clean the Agent's own claim tables too, so a previous test's manager weakrefs
    # cannot affect a later case regardless of test order.
    mm = sys.modules.get("agent.memory_manager")
    mcs = sys.modules.get("agent.memory_caller_scope")
    if mcs is not None and hasattr(mcs, "_claims"):
        monkeypatch.setattr(mcs, "_claims", {})
    if mcs is not None and hasattr(mcs, "_no_weakref_claims"):
        monkeypatch.setattr(mcs, "_no_weakref_claims", {})
    if mm is not None:
        # Drop any wrapper left installed by a previous test before this test installs it.
        claim = getattr(mm, "claim_instance", None)
        unwrapped = getattr(claim, "__wrapped__", None)
        if getattr(claim, "_webui_issue8517_shared_instance_guard", False) and unwrapped is not None:
            monkeypatch.setattr(mm, "claim_instance", unwrapped)
    return scope


def _memory_manager_class():
    try:
        from agent.memory_manager import MemoryManager  # noqa: PLC0415
    except Exception:
        return None
    return MemoryManager


class _SlotsProvider:
    """A ``__slots__`` provider without weak reference support."""

    __slots__ = ("bound_home", "init_homes")

    def __init__(self):
        self.bound_home = None
        self.init_homes = []

    @property
    def name(self) -> str:
        return "consistency_slots"

    def is_available(self) -> bool:
        return True

    def initialize(self, session_id: str, **kwargs) -> None:
        home = kwargs.get("hermes_home")
        self.bound_home = home
        self.init_homes.append(home)

    def get_tool_schemas(self) -> list:
        return []

    def handle_tool_call(self, tool_name: str, args: dict, **kwargs) -> str:
        return "{}"

    def shutdown(self) -> None:
        pass


class _StrictSlotsProvider(_SlotsProvider):
    """A ``__slots__`` provider whose backing client refuses cross-home rebinding."""

    __slots__ = ()

    def initialize(self, session_id: str, **kwargs) -> None:
        home = kwargs.get("hermes_home")
        if self.bound_home is not None and self.bound_home != home:
            raise RuntimeError(f"provider already bound to {self.bound_home}")
        super().initialize(session_id, **kwargs)


def _register_and_init(MemoryManager, provider, home, session="s1"):
    manager = MemoryManager()
    manager.add_provider(provider)
    manager.initialize_all(session, hermes_home=home)
    return manager


def _install_guard(scope) -> None:
    assert scope.install_shared_provider_instance_guard() is True


# ── two-case consistency matrix: both cases pass on frozen master ──────────


@pytest.mark.parametrize("provider_cls", [_SlotsProvider, _StrictSlotsProvider])
@pytest.mark.parametrize("busy_lock", [False, True], ids=["uncontended", "busy-lock"])
def test_registered_holder_is_not_robbed_when_earlier_manager_dies_thief_first(
    scope, provider_cls, busy_lock, tmp_path
):
    """Case A (thief initializes first): master keeps the registered holder's provider."""
    MemoryManager = _memory_manager_class()
    if MemoryManager is None:
        pytest.skip("the Hermes Agent (agent.memory_manager) is not importable here")
    _install_guard(scope)

    home_a = str(tmp_path / "alpha")
    home_b = str(tmp_path / "beta")
    provider = provider_cls()

    first = _register_and_init(MemoryManager, provider, home_a, "s1")
    assert provider.bound_home == home_a

    # Same-profile manager registers the instance, has not run initialize_all yet.
    holder = MemoryManager()
    holder.add_provider(provider)
    assert provider in holder._providers

    # The claiming manager dies; under busy lock the release is only queued.
    if busy_lock:
        assert scope._instance_owners_lock.acquire(blocking=False) is True
        try:
            del first
            gc.collect()
        finally:
            scope._instance_owners_lock.release()
    else:
        del first
        gc.collect()

    # Another profile tries to initialize the shared instance before the holder.
    thief = _register_and_init(MemoryManager, provider, home_b, "s3")
    # The registered holder now runs its own initialization for its home.
    holder.initialize_all("s2", hermes_home=home_a)

    assert provider in holder._providers, (
        "the live registered holder's initialize_all was refused and its provider dropped"
    )
    assert provider not in thief._providers, (
        "another profile kept an instance still held by the first profile's live manager"
    )
    assert provider.bound_home == home_a, (
        f"provider ended bound to {provider.bound_home!r} instead of {home_a!r}"
    )


def test_holder_first_control_passes_with_or_without_the_fix(scope, tmp_path):
    """Case B (holder initializes before the other profile): control passes on both."""
    MemoryManager = _memory_manager_class()
    if MemoryManager is None:
        pytest.skip("the Hermes Agent (agent.memory_manager) is not importable here")
    _install_guard(scope)

    home_a = str(tmp_path / "alpha")
    home_b = str(tmp_path / "beta")
    provider = _SlotsProvider()

    first = _register_and_init(MemoryManager, provider, home_a, "s1")
    holder = MemoryManager()
    holder.add_provider(provider)
    del first
    gc.collect()

    holder.initialize_all("s2", hermes_home=home_a)
    thief = _register_and_init(MemoryManager, provider, home_b, "s3")

    assert provider in holder._providers
    assert provider not in thief._providers
    assert provider.bound_home == home_a


@pytest.mark.parametrize("busy_lock", [False, True], ids=["uncontended", "busy-lock"])
def test_holder_registered_before_entry_created_is_still_a_holder(scope, busy_lock, tmp_path):
    """The holder registers before ANY claim entry exists, then the other manager claims."""
    MemoryManager = _memory_manager_class()
    if MemoryManager is None:
        pytest.skip("the Hermes Agent (agent.memory_manager) is not importable here")
    _install_guard(scope)

    home_a = str(tmp_path / "alpha")
    home_b = str(tmp_path / "beta")
    provider = _SlotsProvider()

    holder = MemoryManager()
    holder.add_provider(provider)  # registration happens first, entry not created yet

    first = _register_and_init(MemoryManager, provider, home_a, "s1")
    assert id(provider) in scope._instance_owners

    if busy_lock:
        assert scope._instance_owners_lock.acquire(blocking=False) is True
        try:
            del first
            gc.collect()
        finally:
            scope._instance_owners_lock.release()
    else:
        del first
        gc.collect()

    thief = _register_and_init(MemoryManager, provider, home_b, "s3")
    holder.initialize_all("s2", hermes_home=home_a)

    assert provider in holder._providers
    assert provider not in thief._providers
    assert provider.bound_home == home_a


# ── lifetime cleanup and manager-hygiene controls (PR behavior preserved) ──


def test_registered_only_holder_takes_over_cleanly_after_prior_owners_leave(scope, tmp_path):
    """Only the new claimant still holds the instance after prior managers died: clean handoff."""
    MemoryManager = _memory_manager_class()
    if MemoryManager is None:
        pytest.skip("the Hermes Agent (agent.memory_manager) is not importable here")
    _install_guard(scope)

    home_a = str(tmp_path / "alpha")
    home_b = str(tmp_path / "beta")
    provider = _SlotsProvider()

    m_a = _register_and_init(MemoryManager, provider, home_a, "s1")
    m_b = MemoryManager()
    m_b.add_provider(provider)
    del m_a
    gc.collect()

    m_b.initialize_all("s2", hermes_home=home_b)
    assert provider in m_b._providers
    assert provider.bound_home == home_b


def test_rejected_duplicate_external_registration_is_not_an_instance_holder(scope, tmp_path):
    """`add_provider` that REFUSES a second external provider did not hold that instance."""
    MemoryManager = _memory_manager_class()
    if MemoryManager is None:
        pytest.skip("the Hermes Agent (agent.memory_manager) is not importable here")
    _install_guard(scope)

    home_a = str(tmp_path / "alpha")
    home_b = str(tmp_path / "beta")
    provider = _SlotsProvider()
    other = _SlotsProvider()

    m_a = _register_and_init(MemoryManager, provider, home_a, "s1")

    # m_other already has an external provider; add_provider REJECTS `provider` for it.
    m_other = _register_and_init(MemoryManager, other, home_b, "other")
    m_other.add_provider(provider)
    assert provider not in m_other._providers  # premise: rejected registration

    del m_a
    gc.collect()

    # m_other is still alive, but never held `provider`: the instance can transfer.
    m_c = _register_and_init(MemoryManager, provider, str(tmp_path / "gamma"), "s3")
    assert provider in m_c._providers
    assert provider not in m_other._providers
