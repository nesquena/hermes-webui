"""#9497 r12: a proof's validity window must count ticks of ITS OWN store scope.

The r11 revalidation pass publishes a validity window per store scope
(``_SIDEBAR_RECONCILE_REVALIDATE_WINDOWS[store_scope] = (tick, window)``) so a
capped proof without a revalidation turn on this build keeps its proved total
until its turn comes.  The tick itself was one process-global counter, and one
WebUI process serves several profiles: the active profile is per-request TLS
(``api.profiles.get_active_hermes_home``), so each profile's build has its own
store scope but shares that global counter.  Builds for another profile
therefore aged (and expired) this scope's window even though neither
transcript source of this scope changed.

Contract pinned here:

* revalidations in another store scope never age this scope's window: every
  capped proof keeps its proved total across the deferred build (defect);
* this scope's OWN revalidations still expire a proof that is not revisited
  inside the published window (control: the validity window still closes);
* the r11 controls (capacity plus one continuity, real deactivation honoured)
  remain in ``test_issue9497r11_revalidation_capacity_continuity.py``.
"""

from __future__ import annotations

import time
from collections import OrderedDict

import pytest

from api import models

SIDEBAR_RECONCILE_BUDGET = "HERMES_WEBUI_SIDEBAR_RECONCILE_BUDGET_SECONDS"

try:  # the real native persistence API (installed Hermes Agent)
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence.core.identity import SessionId
    from persistence_assembly import open_persistence, profile_scope
except ImportError:  # pragma: no cover - agent-dependent
    NewMessage = NewSession = SessionId = None
    open_persistence = profile_scope = None


pytestmark = pytest.mark.skipif(
    open_persistence is None, reason="native Hermes persistence API not available"
)

_REGISTRY_NAMES = (
    "_SIDEBAR_RECONCILE_DEFERRED",
    "_SIDEBAR_RECONCILE_PROVED",
    "_SIDEBAR_RECONCILE_REVALIDATE_WINDOWS",
    "_SIDEBAR_RECONCILE_REVALIDATE_TICKS",
)


def _capacity() -> int:
    return int(getattr(models, "_SIDEBAR_RECONCILE_REVALIDATE_MAX", 32))


@pytest.fixture(autouse=True)
def _isolate_reconcile_registries():
    saved: dict[str, dict] = {}
    for name in _REGISTRY_NAMES:
        registry = getattr(models, name, None)
        if isinstance(registry, dict):
            saved[name] = dict(registry)
            registry.clear()
    saved_tick = getattr(models, "_SIDEBAR_RECONCILE_REVALIDATE_TICK", 0)
    yield
    for name, snapshot in saved.items():
        registry = getattr(models, name, None)
        if isinstance(registry, dict):
            registry.clear()
            registry.update(snapshot)
    if hasattr(models, "_SIDEBAR_RECONCILE_REVALIDATE_TICK"):
        models._SIDEBAR_RECONCILE_REVALIDATE_TICK = saved_tick


def _install_store(monkeypatch, tmp):
    import api.config as config
    import api.profiles as profiles
    import api.routes as routes

    session_dir = tmp / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    index_file = session_dir / "_index.json"
    for module in (config, models):
        monkeypatch.setattr(module, "STATE_DIR", tmp, raising=False)
        monkeypatch.setattr(module, "SESSION_DIR", session_dir, raising=False)
        monkeypatch.setattr(module, "SESSION_INDEX_FILE", index_file, raising=False)
    monkeypatch.setattr(models, "SESSIONS", OrderedDict(), raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp, raising=False)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: tmp / "state.db", raising=False)
    monkeypatch.setattr(routes, "_active_state_db_path", lambda: tmp / "state.db", raising=False)
    monkeypatch.setattr(routes, "load_settings", lambda: {"show_cli_sessions": False})
    # Only ONE row receives the expensive count/timestamp aggregate; every
    # other row carries the stored counter only (the capped shape).
    monkeypatch.setenv("HERMES_WEBUI_STATE_DB_OVERRIDE_TOP_N", "1")


def _native_open(tmp):
    return open_persistence(profile_scope(home=tmp), eager=True)


def _save_sidecar(sid, messages, updated_at):
    models.Session(
        session_id=sid, title=f"Session {sid}", workspace="/tmp", model="test-model",
        messages=messages, created_at=updated_at - 10, updated_at=updated_at,
    ).save(touch_updated_at=False)


def _seed_capped_rows(tmp, count, *, now):
    """Create *count* capped rows: 2 sidecar display rows, 6 active store rows each."""
    sids = [f"probe-{i:02d}" for i in range(count)]
    store = _native_open(tmp)
    try:
        for i, sid in enumerate(sids):
            base = now - 400 - i * 20
            sidecar = [
                {"role": "user", "content": f"{sid}-q1", "timestamp": base},
                {"role": "assistant", "content": f"{sid}-a1", "timestamp": base + 1},
            ]
            _save_sidecar(sid, sidecar, base + 1)
            store.sessions.create(
                NewSession(session_id=SessionId(sid), source="webui", model="test-model")
            )
            for k in range(6):
                store.messages.append(
                    SessionId(sid),
                    NewMessage(role="user" if k % 2 == 0 else "assistant",
                               content=f"{sid}-m{k}", timestamp=base + 2 + k),
                )
    finally:
        store.close()
    return sids


def _model_counts(sids):
    rows = models.all_sessions(sidebar_metadata_only=True, include_lineage_metadata=False)
    by = {row.get("session_id"): row.get("visible_message_count") for row in rows}
    for sid in sids:
        assert sid in by, f"{sid} missing from the sidebar payload"
    return {sid: by[sid] for sid in sids}


def _builder_counts(sids):
    import api.routes as routes

    payload = routes._build_session_list_cache_payload(
        active_profile="default",
        all_profiles=False,
        show_cli_sessions=False,
        show_previous_messaging_sessions=False,
        show_cron_sessions=False,
        include_archived=False,
    )
    by = {row.get("session_id"): row.get("visible_message_count") for row in payload["sessions"]}
    for sid in sids:
        assert sid in by, f"{sid} missing from the list-builder payload"
    return {sid: by[sid] for sid in sids}


def _prove_rows(monkeypatch, tmp_path, count):
    """Seed *count* capped rows and prove every one of them at 6 visible rows."""
    _install_store(monkeypatch, tmp_path)
    now = time.time()
    sids = _seed_capped_rows(tmp_path, count, now=now)
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "60")
    return sids, now


def _foreign_scope_proof(tmp_path, now):
    """Seed a second store scope (another profile) with one proved capped row.

    Returns ``(store_scope, metadata)`` for the production revalidation pass.
    """
    other = tmp_path / "other-profile"
    other.mkdir(parents=True, exist_ok=True)
    sid = "foreign-00"
    base = now - 50
    store = _native_open(other)
    try:
        store.sessions.create(
            NewSession(session_id=SessionId(sid), source="webui", model="test-model")
        )
        for k in range(6):
            store.messages.append(
                SessionId(sid),
                NewMessage(role="user" if k % 2 == 0 else "assistant",
                           content=f"{sid}-m{k}", timestamp=base + k),
            )
    finally:
        store.close()
    scope = str(other / "state.db")
    models._record_proved_sidebar_reconcile(
        sid,
        scope,
        (6, None, base + 5, 0, "", False),
        6,
    )
    meta = {
        sid: {
            "_state_db_source": "webui",
            "_state_db_message_count": 6,
            "_state_db_active_message_count": None,
        }
    }
    return scope, meta


@pytest.mark.parametrize("reader", [_builder_counts, _model_counts], ids=["list-builder", "model"])
def test_revalidations_in_another_store_scope_do_not_age_this_window(
    monkeypatch, tmp_path, reader
):
    capped = _capacity() + 1
    count = capped + 1
    sids, now = _prove_rows(monkeypatch, tmp_path, count)

    first = reader(sids)
    assert set(first.values()) == {6}, f"control: the walk proves every capped row at 6: {first}"

    # Another profile (its own state.db, same process) revalidates three times
    # before this scope's next deferred build.
    foreign_scope, foreign_meta = _foreign_scope_proof(tmp_path, now)
    assert foreign_scope != models._sidebar_reconcile_store_scope()
    for _ in range(3):
        observed = models._revalidated_capped_sidebar_proofs(foreign_meta, foreign_scope)
        assert observed == {"foreign-00": 6}, f"foreign scope measured its store: {observed}"

    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    counts = reader(sids)
    assert set(counts.values()) == {6}, (
        "another store scope's revalidations expired this scope's validity window "
        f"without any source change in this scope: {counts}"
    )


def test_own_scope_revalidations_still_close_an_unvisited_proof_window(
    monkeypatch, tmp_path
):
    """Control: the validity window must still close on this scope's own ticks.

    The rotation always visits the row whose turn is most overdue, so a row
    that misses its turn on a build cannot stay unvisited across builds of its
    own scope the way it does across builds of another scope.  The window is
    the guard for exactly that shape, and it is exercised here on the
    production decision (``_proved_sidebar_reconcile_floor`` with no
    revalidation turn) while this scope's own revalidations advance the ticks.
    """
    count = _capacity() + 2
    sids, _now = _prove_rows(monkeypatch, tmp_path, count)

    first = _model_counts(sids)
    assert set(first.values()) == {6}, f"control: the walk proves every capped row at 6: {first}"
    victim = sids[-1]

    scope = models._sidebar_reconcile_store_scope()
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    deferred = _model_counts(sids)
    assert set(deferred.values()) == {6}, (
        f"control: the deferred build keeps every proved total: {deferred}"
    )

    entry = models._SIDEBAR_RECONCILE_PROVED[(scope, victim)]
    revision = entry[0]
    assert models._proved_sidebar_reconcile_floor(victim, scope, revision) == 6, (
        "positive control: a proof whose window is open is applied without a turn"
    )

    others_meta = {
        sid: {
            "_state_db_source": "webui",
            "_state_db_message_count": 6,
            "_state_db_active_message_count": None,
        }
        for sid in sids
        if sid != victim
    }
    window = -(-len(others_meta) // _capacity()) + 1
    for _ in range(window + 1):
        observed = models._revalidated_capped_sidebar_proofs(others_meta, scope)
        assert observed and all(value == 6 for value in observed.values()), (
            f"revalidation measured the other rows: {observed}"
        )

    assert models._proved_sidebar_reconcile_floor(victim, scope, revision) is None, (
        "the validity window must still close on this scope's own revalidation "
        f"ticks ({window} ticks past the proof)"
    )
