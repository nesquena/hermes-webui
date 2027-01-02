"""#9497 r10: a proved total that includes rows the store does not hold.

A capped row (outside the count-metadata window) is revalidated against the
store before its stored proof is re-applied (#9497 r9): the stored counter
alone does not certify that the active/display set did not shrink.

The revalidation compares the store's ACTIVE row count with the proved
VISIBLE total.  Those are different populations: the visible total returned
by the walk covers every display row (sidecar craftsmanship included) and is
clamped by the store's raw row count -- which also counts INACTIVE rows.  So
a capped row whose proved total is 6 over a store holding 4 active rows was
discarding its proof on every deferred build even though neither source
changed; the next build then had no proof to re-apply and fell back to the
sidecar's smaller count.

Contract pinned here:

* an unchanged store keeps the proof -- the active count is compared with the
  active count recorded AT PROOF TIME, not with the proved visible total;
* a store whose active rows really shrank still lowers the bound and drops the
  proof (r9 control);
* through the real production reader, deferred builds of an unchanged capped
  row keep the proved total and the stored proof.
"""

from __future__ import annotations

import sqlite3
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


def _skip_without_revalidation_api():
    if not hasattr(models, "_revalidated_capped_sidebar_proofs"):
        pytest.skip("this build has no capped-proof revalidation (pre-fix production)")


def _capped_meta(*, raw):
    """The row outside the count-metadata window: stored counter only."""
    return {
        "_state_db_source": "webui",
        "_state_db_message_count": raw,
    }


def _store_with_rows(tmp_path, *, active, inactive=0):
    path = tmp_path / "state.db"
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "session_id TEXT, role TEXT, content TEXT, timestamp REAL, active INTEGER)"
    )
    sid = "capped-sidecar"
    for i in range(active):
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active) "
            "VALUES (?, 'user', 'm', 1.0, 1)",
            (sid,),
        )
    for i in range(inactive):
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active) "
            "VALUES (?, 'user', 'm', 1.0, 0)",
            (sid,),
        )
    conn.commit()
    conn.close()
    return path


def _deactivate_two(path):
    conn = sqlite3.connect(str(path))
    ids = [row[0] for row in conn.execute(
        "SELECT id FROM messages WHERE session_id = 'capped-sidecar' ORDER BY id"
    ).fetchall()]
    for row_id in ids[-2:]:
        conn.execute("UPDATE messages SET active = 0 WHERE id = ?", (row_id,))
    conn.commit()
    conn.close()


def test_an_unchanged_store_keeps_the_proof_although_the_total_exceeds_the_active_rows(
    monkeypatch, tmp_path
):
    _skip_without_revalidation_api()
    path = _store_with_rows(tmp_path, active=4)
    revision = (6, None, 0.0, 0, "", False)
    models._record_proved_sidebar_reconcile("capped-sidecar", str(path), revision, 6)
    key = (str(path), "capped-sidecar")
    assert models._SIDEBAR_RECONCILE_PROVED[key][3] == 4, (
        "the proof records the active rows measured in the store at proof time"
    )

    metadata = {"capped-sidecar": _capped_meta(raw=6)}
    observed = models._revalidated_capped_sidebar_proofs(metadata, str(path))
    assert observed == {"capped-sidecar": 4}

    floor = models._proved_sidebar_reconcile_floor(
        "capped-sidecar", str(path), revision, revalidated_active_count=4,
    )
    assert floor == 6, "the unchanged store proves the same visible total"
    assert key in models._SIDEBAR_RECONCILE_PROVED, (
        "a store whose active rows did not shrink must not discard the proof"
    )


def test_a_shrinking_store_still_lowers_the_bound_and_drops_the_proof(tmp_path):
    _skip_without_revalidation_api()
    path = _store_with_rows(tmp_path, active=4)
    revision = (6, None, 0.0, 0, "", False)
    models._record_proved_sidebar_reconcile("capped-sidecar", str(path), revision, 6)
    key = (str(path), "capped-sidecar")

    _deactivate_two(path)
    metadata = {"capped-sidecar": _capped_meta(raw=6)}
    observed = models._revalidated_capped_sidebar_proofs(metadata, str(path))
    assert observed == {"capped-sidecar": 2}

    floor = models._proved_sidebar_reconcile_floor(
        "capped-sidecar", str(path), revision, revalidated_active_count=2,
    )
    assert floor == 4, "the bound keeps only the rows the shrink cannot have removed"
    assert key not in models._SIDEBAR_RECONCILE_PROVED, (
        "a real shrink drops the stale proof so the next walk re-proves the row"
    )


SIDS = ["probe-new", "probe-old"]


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
    monkeypatch.setenv("HERMES_WEBUI_STATE_DB_OVERRIDE_TOP_N", "1")


def _save_sidecar(sid, messages, updated_at):
    models.Session(
        session_id=sid, title=f"Session {sid}", workspace="/tmp", model="test-model",
        messages=messages, created_at=updated_at - 10, updated_at=updated_at,
    ).save(touch_updated_at=False)


def _native_open(tmp):
    return open_persistence(profile_scope(home=tmp), eager=True)


def _seed_native_rows(tmp, sid, rows):
    store = _native_open(tmp)
    try:
        store.sessions.create(
            NewSession(session_id=SessionId(sid), source="webui", model="test-model")
        )
        return [
            store.messages.append(
                SessionId(sid),
                NewMessage(role=row["role"], content=row.get("content", ""),
                           timestamp=row["timestamp"]),
            )
            for row in rows
        ]
    finally:
        store.close()


def _native_append(tmp, sid, row):
    store = _native_open(tmp)
    try:
        return store.messages.append(
            SessionId(sid),
            NewMessage(role=row["role"], content=row.get("content", ""),
                       timestamp=row["timestamp"]),
        )
    finally:
        store.close()


def _native_deactivate(tmp, sid, row_ids):
    store = _native_open(tmp)
    try:
        return [store.messages.deactivate_message(SessionId(sid), row_id) for row_id in row_ids]
    finally:
        store.close()


def _model_counts(sids):
    rows = models.all_sessions(sidebar_metadata_only=True, include_lineage_metadata=False)
    by = {row.get("session_id"): row.get("visible_message_count") for row in rows}
    for sid in sids:
        assert sid in by, f"{sid} missing from the sidebar payload"
    return {sid: by[sid] for sid in sids}


def test_a_deferred_build_of_an_unchanged_capped_row_keeps_its_proof(monkeypatch, tmp_path):
    if open_persistence is None:
        pytest.skip("native Hermes persistence API not available")
    _skip_without_revalidation_api()
    _install_store(monkeypatch, tmp_path)
    now = time.time()

    new_base = now - 60
    new_rows = [
        {"role": "user", "content": "new-q1", "timestamp": new_base},
        {"role": "assistant", "content": "new-a1", "timestamp": new_base + 1},
    ]
    _save_sidecar("probe-new", new_rows, new_base + 1)
    _seed_native_rows(tmp_path, "probe-new", new_rows)

    old_base = now - 400
    # probe-old: the sidecar holds two display rows the store does not, and the
    # store holds six rows of which four are active -- the walk proves 6.
    _save_sidecar("probe-old", [
        {"role": "user", "content": "old-only-1", "timestamp": old_base},
        {"role": "assistant", "content": "old-only-2", "timestamp": old_base + 1},
    ], old_base + 1)
    native = [
        {"role": "user", "content": f"old-s{i}", "timestamp": old_base + 2 + i}
        for i in range(6)
    ]
    ids = _seed_native_rows(tmp_path, "probe-old", native)
    _native_deactivate(tmp_path, "probe-old", ids[-2:])

    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)
    first = _model_counts(SIDS)
    assert first["probe-old"] == 6, f"control: the walk proves the row at 6: {first}"
    key = None
    for k in models._SIDEBAR_RECONCILE_PROVED:
        if k[1] == "probe-old":
            key = k
    assert key is not None, "the walk recorded a proof for the capped row"
    assert models._SIDEBAR_RECONCILE_PROVED[key][3] == 4

    # Every following build defers the row (no walk budget): the proof has to
    # survive the revalidation untouched because the store did not change.
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    seen = []
    for build in range(3):
        _native_append(tmp_path, "probe-new", {
            "role": "assistant", "content": f"new-g{build}", "timestamp": now - 50 + build,
        })
        counts = _model_counts(SIDS)
        seen.append(counts["probe-old"])
        assert key in models._SIDEBAR_RECONCILE_PROVED, (
            f"deferred build {build + 1} discarded the proof of an unchanged capped row"
        )
    assert seen == [6, 6, 6], (
        f"an unchanged capped row keeps its proved total across deferrals: {seen}"
    )
