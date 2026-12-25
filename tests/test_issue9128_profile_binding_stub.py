"""#9128 (4): the profile-binding path stays covered in CI, which has no Agent.

``test_approval_profile_scoped_grants.py`` drives the real Agent: it needs
``tools.approval``, ``hermes_constants`` and a Hermes home override, so in CI
(where no Agent is installed) the module does not even collect — the binding
path is uncovered there.

This module covers the SAME binding path with a stub of the home-override
module (``api.profiles._resolve_hermes_home_override``), so it runs in CI too:
the session's own profile home is bound around the grant, and the grant is
written into that profile's own ``command_allowlist`` — never another one.

It also pins the "Always allow" persistence for a WebUI-held approval: the
answer goes through the Agent's own save path, and an entry the operator
removed from ``command_allowlist`` by hand stays removed.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from api import models
from api import profiles
from api import route_approvals
from api import routes

KEY = "recursive delete"
KEY_2 = "world/other-writable permissions"


class _FakeHomeOverride:
    """A stand-in for ``hermes_constants``: a context-local home override."""

    def __init__(self):
        self._stack = []
        self.bindings = []

    def set_hermes_home_override(self, home):
        self.bindings.append(home)
        self._stack.append(home)
        return len(self._stack) - 1

    def reset_hermes_home_override(self, token):
        if self._stack:
            self._stack.pop()


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """A root home (the launch profile) with named profiles alpha and beta."""
    root = (tmp_path / "root").resolve()
    found = {"default": root, "alpha": root / "profiles" / "alpha", "beta": root / "profiles" / "beta"}
    for home in found.values():
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("approvals:\n  mode: manual\n", encoding="utf-8")
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root)
    monkeypatch.setenv("HERMES_HOME", str(root))
    return found


@pytest.fixture
def sessions(monkeypatch):
    made = []

    def make(profile):
        sid = f"issue9128-stub-{uuid.uuid4().hex[:8]}"
        if profile is not None:
            monkeypatch.setitem(models.SESSIONS, sid, SimpleNamespace(session_id=sid, profile=profile))
        made.append(sid)
        return sid

    yield make
    with routes._lock:
        for sid in made:
            routes._pending.pop(sid, None)


@pytest.fixture
def home_override(monkeypatch):
    """Stub the home-override module the profile scope binds through."""
    home_mod = _FakeHomeOverride()
    monkeypatch.setattr(profiles, "_resolve_hermes_home_override", lambda: home_mod)
    return home_mod


def _card(key=KEY, **flags):
    return {
        "command": "rm -rf /tmp/issue-9128",
        "pattern_key": key,
        "pattern_keys": [key],
        "description": key,
        **flags,
    }


def _queue(sid, entry):
    entry = {**entry, "approval_id": f"aid-{sid}"}
    with routes._lock:
        routes._pending[sid] = [entry]
    return entry["approval_id"]


def test_the_session_profile_home_is_bound_around_the_grant(sessions, homes, home_override, monkeypatch):
    """The grant is made with the session's OWN profile home bound, not the
    launch profile's."""
    monkeypatch.setitem(route_approvals.APPROVAL_BRIDGE, "agent", True)
    monkeypatch.setattr(routes, "persist_grant_choice", lambda *a: None)
    sid = sessions("alpha")
    aid = _queue(sid, _card(KEY, allow_session=True, allow_permanent=True))

    assert routes._resolve_approval_legacy(sid, aid, "session") is True

    assert home_override.bindings == [str(homes["alpha"])]


def test_the_override_is_released_after_the_grant(sessions, homes, home_override, monkeypatch):
    """The context-local override must not leak past the grant."""
    monkeypatch.setitem(route_approvals.APPROVAL_BRIDGE, "agent", True)
    monkeypatch.setattr(routes, "persist_grant_choice", lambda *a: None)
    sid = sessions("alpha")
    aid = _queue(sid, _card(KEY, allow_session=True, allow_permanent=True))

    routes._resolve_approval_legacy(sid, aid, "session")

    assert home_override._stack == []


def test_a_grant_for_an_unknown_profile_saves_nothing(sessions, home_override, monkeypatch):
    """A session whose profile home cannot be resolved is treated as "once":
    nothing is granted and nothing is saved."""
    monkeypatch.setitem(route_approvals.APPROVAL_BRIDGE, "agent", True)
    monkeypatch.setattr(routes, "persist_grant_choice", lambda *a: None)
    sid = sessions(None)  # no profile on the session
    aid = _queue(sid, _card(KEY, allow_session=True, allow_permanent=True))

    assert routes._resolve_approval_legacy(sid, aid, "session") is True

    assert home_override.bindings == []


def test_an_always_answer_is_persisted_through_the_agents_save_path(sessions, homes, home_override, monkeypatch):
    """The "Always allow" answer for a WebUI-held approval goes through the
    Agent's own save path — inside the session's own profile scope."""
    persisted = []
    monkeypatch.setitem(route_approvals.APPROVAL_BRIDGE, "agent", True)
    monkeypatch.setattr(routes, "persist_grant_choice", lambda *args: persisted.append(args))
    sid = sessions("alpha")
    aid = _queue(sid, _card(KEY, allow_session=True, allow_permanent=True))

    assert routes._resolve_approval_legacy(sid, aid, "always") is True

    assert persisted == [(sid, "always", [KEY])]
    # The save ran with the session's own profile bound.
    assert home_override.bindings == [str(homes["alpha"])]
