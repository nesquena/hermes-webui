"""#9497 CR r2: budget-deferred reconciliation work belongs to the store that deferred it.

The aggregate walk budget (#9493) stops the transcript reconciliation once the
per-build wall clock is spent, and the rows it could not walk are retained for a
priority retry on a later build (#9497). The retention registry is process-wide,
but the build that consumes it is scoped to ONE store: ``all_sessions()`` reads
the active profile's ``state.db`` and only that owner's rows reach the overlay.

The maintainer's review measured the consequence: ``_claim_deferred_sidebar_reconciles()``
selected the IDs present in the current build and then cleared the whole
registry, so a list build for another profile erased every deferred retry the
first profile was holding; the tail was then never walked again (visible counts
``2, 2, 2`` instead of ``2, 3, 2``).

The contract pinned here:

* deferred work recorded by one store survives another store's list build;
  the build only consumes entries that belong to the store it is reading;
* a session id that exists in two stores (copied/cloned profile data) does not
  move a deferral between them: the foreign build neither consumes the other
  store's entry nor receives the priority ordering it never earned;
* absence of a row from one build is not proof of global deletion -- stale
  entries are cleaned per store, and the registry keeps its global bound;
* with no interposed build, the retained tail is still retried first, and a
  store that never deferred anything keeps walking in row order.
"""

from __future__ import annotations

import time

import pytest

from api import models

SIDEBAR_RECONCILE_BUDGET = "HERMES_WEBUI_SIDEBAR_RECONCILE_BUDGET_SECONDS"


@pytest.fixture(autouse=True)
def _isolate_reconcile_registries():
    """The proof/deferral registries are process-wide; keep tests independent."""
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


# ---------------------------------------------------------------------------
# helpers -- the overlay's row/metadata shapes, and a walk that spends budget.


def _row(sid, *, count=10, visible=10, **extra):
    row = {
        "session_id": sid,
        "title": f"Session {sid}",
        "message_count": count,
        "visible_message_count": visible,
        "last_message_at": 100.0,
        "updated_at": 100.0,
    }
    row.update(extra)
    return row


def _meta(*, raw=20, active=20):
    return {
        "_state_db_source": "webui",
        "_state_db_message_count": raw,
        "_state_db_active_message_count": active,
        "_state_db_last_message_at": 200.0,
    }


def _grown(sids):
    rows, metadata = [], {}
    for sid in sids:
        rows.append(_row(sid))
        metadata[sid] = _meta()
    return rows, metadata


class _Walk:
    """Records the order in which rows are reconciled; each walk spends budget."""

    def __init__(self, seconds=0.2):
        self.seconds = seconds
        self.order: list[str] = []

    def __call__(self, session_id, **_kwargs):
        self.order.append(session_id)
        time.sleep(self.seconds)
        return 12


def _build(monkeypatch, walk, store, sids):
    """One real list build over ``store``: overlay the given rows."""
    monkeypatch.setattr(models, "_active_state_db_path", lambda: store, raising=False)
    rows, metadata = _grown(sids)
    models._apply_sidebar_state_db_override_rows(rows, metadata)
    return rows


# ---------------------------------------------------------------------------
# (1) control: with no interposed build the retained tail is retried first.


def test_control_without_interposition_retries_the_deferred_tail(monkeypatch):
    walk = _Walk()
    monkeypatch.setattr(models, "_reconciled_visible_count_for_sidebar", walk)
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0.05")

    _build(monkeypatch, walk, "store-a/state.db", ["a-first", "a-tail"])
    assert walk.order == ["a-first"], "the budget must stop this build after one walk"

    _build(monkeypatch, walk, "store-a/state.db", ["a-first", "a-tail"])
    assert walk.order[:2] == ["a-first", "a-tail"], (
        "without interposition the retained tail must be walked before the row "
        "that already consumed the previous build's budget"
    )


# ---------------------------------------------------------------------------
# (2) defect: another store's build must not erase the retained tail.


def test_another_stores_build_does_not_erase_the_deferred_tail(monkeypatch):
    walk = _Walk()
    monkeypatch.setattr(models, "_reconciled_visible_count_for_sidebar", walk)
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0.05")

    _build(monkeypatch, walk, "store-a/state.db", ["a-first", "a-tail"])
    assert walk.order == ["a-first"]

    # A different profile's list build, reading a different store.
    _build(monkeypatch, walk, "store-b/state.db", ["b-only"])
    assert walk.order == ["a-first", "b-only"]

    _build(monkeypatch, walk, "store-a/state.db", ["a-first", "a-tail"])
    assert walk.order[2] == "a-tail", (
        "store A's retained tail must still be retried first after store B's "
        "build; the deferral belongs to the store that recorded it"
    )


# ---------------------------------------------------------------------------
# (3) defect: the same session id in another store is not the same work.


def test_identical_session_id_in_another_store_keeps_the_deferral(monkeypatch):
    walk = _Walk()
    monkeypatch.setattr(models, "_reconciled_visible_count_for_sidebar", walk)
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0.05")

    _build(monkeypatch, walk, "store-a/state.db", ["a-first", "shared-sid"])
    assert walk.order == ["a-first"], "store A deferred the row sharing the id"

    # Store B owns a copied session with the SAME id; its build must walk in
    # row order, not inherit a priority it never earned.
    _build(monkeypatch, walk, "store-b/state.db", ["b-other", "shared-sid"])
    assert walk.order[1] == "b-other", (
        "the identical id in another store must not transfer the deferral: "
        "store B never deferred that row"
    )

    _build(monkeypatch, walk, "store-a/state.db", ["a-first", "shared-sid"])
    assert walk.order[2] == "shared-sid", (
        "store A's deferral of the shared id must survive store B's build"
    )


# ---------------------------------------------------------------------------
# (4) defect: absence from one build cleans that store's entries only.


def test_absent_row_cleans_only_its_own_stores_entry(monkeypatch):
    walk = _Walk()
    monkeypatch.setattr(models, "_reconciled_visible_count_for_sidebar", walk)
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0.05")

    _build(monkeypatch, walk, "store-a/state.db", ["a-first", "a-gone"])
    _build(monkeypatch, walk, "store-b/state.db", ["b-first", "b-tail"])
    assert walk.order == ["a-first", "b-first"]

    # a-gone was deleted: store A's next build no longer lists it.
    _build(monkeypatch, walk, "store-a/state.db", ["a-first"])
    assert len(walk.order) == 3

    _build(monkeypatch, walk, "store-b/state.db", ["b-first", "b-tail"])
    assert walk.order[3] == "b-tail", (
        "store A's build must not delete store B's retained tail just because "
        "its own row is gone"
    )
