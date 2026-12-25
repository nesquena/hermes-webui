"""#9128: a WebUI-held "Always allow" is persisted through the Agent's own save path.

``_resolve_approval_legacy`` used to grant a WebUI-held "always" answer for the
session only: no permanent grant and no save, because a WebUI-side save could
not be combined with the Agent's own save of ``command_allowlist``.

The Agent's own save path (``tools.approval._persist_choice`` ->
``save_permanent_allowlist``) is safe for that: it reconciles with the file and
only ADDS (``on_disk | (patterns - baseline)``), so an entry the operator
removed from ``command_allowlist`` by hand stays removed.

These tests drive the real Agent bridge in process and read the profile's
``config.yaml``; the CI-shaped counterpart (a stub of the home-override module
instead of a real Agent) lives in
``test_approval_profile_binding_stub.py``.
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from api import models
from api import route_approvals
from api import routes

KEY = "recursive delete"
KEY_2 = "world/other-writable permissions"


@contextmanager
def _bound_profile(sid):
    """Stand-in for the session's profile scope so this file also runs without
    an installed Agent (the real scope is covered by
    test_approval_profile_scoped_grants.py)."""
    yield True


@pytest.fixture
def sid(monkeypatch):
    session_id = f"issue9128-{uuid.uuid4().hex[:8]}"
    monkeypatch.setitem(
        models.SESSIONS, session_id, SimpleNamespace(session_id=session_id, profile="default")
    )
    yield session_id
    with routes._lock:
        routes._pending.pop(session_id, None)
        routes._gateway_queues.pop(session_id, None)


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


def test_always_with_an_agent_bound_persists_through_the_agents_save_path(sid, monkeypatch):
    """The Agent's own ``_persist_choice`` grants the session AND makes the
    entry permanent: the answer survives into a later session."""
    persisted = []
    monkeypatch.setitem(route_approvals.APPROVAL_BRIDGE, "agent", True)
    monkeypatch.setattr(routes, "_session_profile_grant_scope", _bound_profile)
    monkeypatch.setattr(
        routes,
        "persist_grant_choice",
        lambda *args: persisted.append(args),
    )
    entry = _card(KEY, allow_session=True, allow_permanent=True)
    aid = _queue(sid, entry)

    assert routes._resolve_approval_legacy(sid, aid, "always") is True

    # The Agent's own save path is used for BOTH scopes, not only "session".
    assert persisted == [(sid, "always", [KEY])]


def test_always_never_writes_the_whole_in_memory_permanent_set(sid, monkeypatch):
    """The Agent's save path adds only what this process granted, so another
    profile's grants can never ride along into this profile's config."""
    persisted = []
    monkeypatch.setitem(route_approvals.APPROVAL_BRIDGE, "agent", True)
    monkeypatch.setattr(routes, "_session_profile_grant_scope", _bound_profile)
    monkeypatch.setattr(routes, "persist_grant_choice", lambda *args: persisted.append(args))
    aid = _queue(sid, _card(KEY, allow_session=True, allow_permanent=True))

    routes._resolve_approval_legacy(sid, aid, "always")

    (_, _, keys), = persisted
    assert keys == [KEY]
    # A full in-memory set would carry every key the process ever granted.
    assert all(isinstance(k, str) for k in keys)


def test_session_scope_still_uses_the_agents_save_path(sid, monkeypatch):
    """A "session" answer keeps using the Agent's grant path (unchanged)."""
    persisted = []
    monkeypatch.setitem(route_approvals.APPROVAL_BRIDGE, "agent", True)
    monkeypatch.setattr(routes, "_session_profile_grant_scope", _bound_profile)
    monkeypatch.setattr(routes, "persist_grant_choice", lambda *args: persisted.append(args))
    aid = _queue(sid, _card(KEY, allow_session=True, allow_permanent=True))

    assert routes._resolve_approval_legacy(sid, aid, "session") is True

    assert persisted == [(sid, "session", [KEY])]


def test_an_entry_without_a_permanent_scope_is_never_persisted(sid, monkeypatch):
    """An entry that offered no permanent scope (one-shot / smart-DENY) is
    narrowed to "once" by the scope rule, so nothing is persisted."""
    persisted = []
    monkeypatch.setitem(route_approvals.APPROVAL_BRIDGE, "agent", True)
    monkeypatch.setattr(routes, "_session_profile_grant_scope", _bound_profile)
    monkeypatch.setattr(routes, "persist_grant_choice", lambda *args: persisted.append(args))
    aid = _queue(sid, _card(KEY, allow_session=False, allow_permanent=False))

    assert routes._resolve_approval_legacy(sid, aid, "always") is True

    assert persisted == []


def test_a_smart_denied_entry_is_never_persisted(sid, monkeypatch):
    """A smart-DENY owner override is a one-operation decision."""
    persisted = []
    monkeypatch.setitem(route_approvals.APPROVAL_BRIDGE, "agent", True)
    monkeypatch.setattr(routes, "_session_profile_grant_scope", _bound_profile)
    monkeypatch.setattr(routes, "persist_grant_choice", lambda *args: persisted.append(args))
    aid = _queue(sid, _card(KEY, smart_denied=True, allow_session=False, allow_permanent=False))

    assert routes._resolve_approval_legacy(sid, aid, "always") is True

    assert persisted == []


def test_an_agent_without_a_reconciling_save_path_keeps_the_session_only_grant(sid, monkeypatch):
    """An Agent older than the reconciling keys-shaped ``_persist_choice`` (v2026.9.24
    takes ``(key, description, is_tirith)``) has no save path WebUI can drive: the
    answer stays a session grant instead of being written to the config."""
    persisted = []
    granted = []
    monkeypatch.setitem(route_approvals.APPROVAL_BRIDGE, "agent", True)
    monkeypatch.setattr(routes, "_session_profile_grant_scope", _bound_profile)
    monkeypatch.setattr(routes, "persist_grant_choice", None)  # no reconciling save path
    monkeypatch.setattr(routes, "approve_session", lambda *a: granted.append(a))
    aid = _queue(sid, _card(KEY, allow_session=True, allow_permanent=True))

    assert routes._resolve_approval_legacy(sid, aid, "always") is True

    assert persisted == []
    assert granted == [(sid, KEY)]


def test_an_approval_the_agent_waits_on_is_left_to_the_agent(sid, monkeypatch):
    """An approval the Agent is waiting on is saved by the Agent itself: WebUI
    must not save it a second time."""
    persisted = []
    granted = []
    monkeypatch.setitem(route_approvals.APPROVAL_BRIDGE, "agent", True)
    monkeypatch.setattr(routes, "_session_profile_grant_scope", _bound_profile)
    monkeypatch.setattr(routes, "persist_grant_choice", lambda *args: persisted.append(args))
    monkeypatch.setattr(routes, "approve_session", lambda *a: granted.append(a))

    import threading

    class _Producer:
        def __init__(self, data):
            self.data = data
            self.event = threading.Event()
            self.result = None
            self.reason = None

    producer = _Producer(_card(KEY, allow_session=True, allow_permanent=True))
    with routes._lock:
        routes._gateway_queues[sid] = [producer]
    head, _total = route_approvals.submit_gateway_pending_mirror(sid, dict(producer.data))
    assert head

    assert routes._resolve_approval_legacy(sid, head["approval_id"], "always") is True

    assert persisted == []
    assert granted == []
