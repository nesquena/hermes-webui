"""#9497 r11: the capped-proof revalidation capacity must not break count continuity.

A capped row (outside the count-metadata window) carries the stored
``sessions.message_count`` counter only, so its stored proof is revalidated
against the store before it is re-applied (#9497 r9/r10).  Revalidation is
bounded per build (``_SIDEBAR_RECONCILE_REVALIDATE_MAX``) and visits the
proofs whose turn came longest ago first.

When a store holds MORE capped proofs than the per-build capacity, some proof
has no turn on any single build.  At ``e29dad98670d7a55878efd79ec43682d6850dd41``
the row without a turn returned no floor and fell back to the sidecar's stale
count although neither transcript source changed: measured 6 for every row at
capacity (32 capped proofs) and an alternating 2/6/2 per row at capacity plus
one (33), through BOTH production readers.

Contract pinned here:

* a proof whose revalidation turn did not come on this build keeps its proved
  total while its bounded validity window is still open -- the rotation
  guarantees a turn inside that window;
* a proof that was not decisively re-measured inside its window stops being
  re-applied (unknown evidence never certifies a count);
* real shrink detection is unchanged: a deactivation measured on a turn still
  invalidates immediately (control with the store well below capacity).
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


def _capacity() -> int:
    return int(getattr(models, "_SIDEBAR_RECONCILE_REVALIDATE_MAX", 32))


@pytest.fixture(autouse=True)
def _isolate_reconcile_registries():
    deferred = getattr(models, "_SIDEBAR_RECONCILE_DEFERRED", None)
    proved = getattr(models, "_SIDEBAR_RECONCILE_PROVED", None)
    saved_deferred = dict(deferred) if deferred is not None else None
    saved_proved = dict(proved) if proved is not None else None
    if deferred is not None:
        deferred.clear()
    if proved is not None:
        proved.clear()
    yield
    if deferred is not None:
        deferred.clear()
        deferred.update(saved_deferred or {})
    if proved is not None:
        proved.clear()
        proved.update(saved_proved or {})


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
    return sids


@pytest.mark.parametrize("reader", [_builder_counts, _model_counts], ids=["list-builder", "model"])
@pytest.mark.parametrize("extra", [0, 1], ids=["capacity", "capacity-plus-one"])
def test_deferred_builds_keep_every_capped_row_count(monkeypatch, tmp_path, reader, extra):
    # ONE row is the count-metadata cap row (TOP_N=1), so the capped
    # population -- the revalidation candidates -- is ``capacity + extra``.
    capped = _capacity() + extra
    count = capped + 1
    sids = _prove_rows(monkeypatch, tmp_path, count)

    first = reader(sids)
    assert set(first.values()) == {6}, (
        f"control: the walk proves every capped row at 6: {first}"
    )

    # Every following build defers the whole walk (zero budget) and neither
    # transcript source changes: every row must keep its proved total.
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    seen = []
    for _build in range(3):
        counts = reader(sids)
        seen.append(counts)
    for sid in sids:
        series = [row[sid] for row in seen]
        assert series == [6, 6, 6], (
            f"{sid} lost its proved count on a deferred build without any source "
            f"change (capacity {_capacity()}, rows {count}): {series}"
        )


@pytest.mark.parametrize("reader", [_builder_counts, _model_counts], ids=["list-builder", "model"])
def test_a_deactivation_measured_on_a_turn_is_still_honoured(monkeypatch, tmp_path, reader):
    """Control: the validity window never keeps a proof the store refutes."""
    sids = _prove_rows(monkeypatch, tmp_path, 2)
    victim = sids[-1]

    first = reader(sids)
    assert set(first.values()) == {6}, f"control: the walk proves both rows at 6: {first}"

    store = _native_open(tmp_path)
    try:
        import sqlite3

        conn = sqlite3.connect(str(tmp_path / "state.db"))
        rows = [
            row[0] for row in conn.execute(
                "SELECT id FROM messages WHERE session_id = ? ORDER BY id", (victim,)
            ).fetchall()
        ]
        conn.close()
        for row_id in rows[-2:]:
            store.messages.deactivate_message(SessionId(victim), row_id)
    finally:
        store.close()

    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    seen = []
    for _build in range(3):
        seen.append(reader(sids)[victim])
    assert seen[0] == 4 and all(value <= 4 for value in seen), (
        f"the deactivated capped row must stop reporting the stale proved total 6: {seen}"
    )
