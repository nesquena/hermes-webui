"""#9497 CR: budget-deferred reconciliation must not promote the raw delta.

The aggregate walk budget (#9493) stops the transcript reconciliation once the
per-build wall clock is spent. The maintainer's review measured one introduced
count regression: a deferred row fell into the SAME fallback branch used when a
transcript source cannot be read, and that branch credits
``state_count - current_count`` -- the RAW state.db total, which includes
``active = 0`` archive rows -- to ``visible_message_count``. A session with four
display messages and four archived tool rows therefore reported **8 visible**
on every build that ran with the budget spent, while master and the reconciled
walk both report **4**.

The contract pinned here:

* **deferred** (budget spent) is NOT **unreadable** (a source could not be
  read): a deferred row keeps the visible count it already had and its work is
  retained for a later build;
* a retained row is retried FIRST on the next build, so tail rows make bounded
  progress without another state.db append;
* the unreadable-source invariants (hidden pending-turn discount, truncation
  boundary, ordinary growth) keep behaving exactly as before.
"""

from __future__ import annotations

import sqlite3
import time
from collections import OrderedDict

import pytest

from api import models

SIDEBAR_RECONCILE_BUDGET = "HERMES_WEBUI_SIDEBAR_RECONCILE_BUDGET_SECONDS"


# ---------------------------------------------------------------------------
# helpers -- row/metadata shapes exactly as the sidebar overlay receives them.


def _row(sid, *, count=4, visible=4, **extra):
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


def _meta(*, raw=8, active=4):
    return {
        "_state_db_source": "webui",
        "_state_db_message_count": raw,
        "_state_db_active_message_count": active,
        "_state_db_last_message_at": 200.0,
    }


def _apply(rows, metadata):
    models._apply_sidebar_state_db_override_rows(rows, metadata)
    return rows


# ---------------------------------------------------------------------------
# (1) the maintainer's regression, at unit level: deferred != unreadable.


def test_deferred_row_keeps_its_visible_count_instead_of_crediting_archives(monkeypatch):
    """Budget spent: the four archived rows must not become visible growth."""
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    row = _row("defer-archived", count=4, visible=4)
    _apply([row], {"defer-archived": _meta(raw=8, active=4)})
    assert row["visible_message_count"] == 4, (
        "a deferred row must keep its previous visible count; the raw total "
        "includes archived rows and is not a visible total"
    )


def test_deferred_row_without_a_previous_count_stays_uncredited(monkeypatch):
    """An unknown previous count is still not evidence: leave it unset."""
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    row = _row("defer-noprior", count=4)
    row.pop("visible_message_count")
    _apply([row], {"defer-noprior": _meta(raw=8, active=4)})
    assert row.get("visible_message_count") is None


def test_deferred_hidden_pending_turn_is_not_credited_either(monkeypatch):
    """The raw-delta discount is not a licence to credit the rest of the delta."""
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    row = _row(
        "defer-hidden", count=4, visible=4,
        pending_user_source="delegation_wakeup",
    )
    _apply([row], {"defer-hidden": _meta(raw=8, active=4)})
    assert row["visible_message_count"] == 4


# ---------------------------------------------------------------------------
# (2) controls: the branches that must keep their current behaviour.


def test_ordinary_growth_is_still_reconciled_when_the_budget_allows(monkeypatch):
    """Not deferred: the walk's count still replaces the raw-delta arithmetic."""
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)
    monkeypatch.setattr(
        models, "_reconciled_visible_count_for_sidebar", lambda *_a, **_k: 5,
    )
    row = _row("grow-plain", count=4, visible=4)
    _apply([row], {"grow-plain": _meta(raw=5, active=5)})
    assert row["visible_message_count"] == 5


def test_unreadable_source_keeps_the_hidden_pending_discount(monkeypatch):
    """The unreadable branch is unchanged: it still owes the wakeup discount."""
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)
    monkeypatch.setattr(
        models, "_reconciled_visible_count_for_sidebar", lambda *_a, **_k: None,
    )
    row = _row(
        "unreadable-hidden", count=4, visible=4,
        pending_user_source="delegation_wakeup",
    )
    _apply([row], {"unreadable-hidden": _meta(raw=8, active=4)})
    assert row["visible_message_count"] == 7


def test_unreadable_source_keeps_the_truncation_boundary(monkeypatch):
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)
    monkeypatch.setattr(
        models, "_reconciled_visible_count_for_sidebar", lambda *_a, **_k: None,
    )
    row = _row("unreadable-truncated", count=4, visible=4, truncation_boundary=6)
    _apply([row], {"unreadable-truncated": _meta(raw=8, active=4)})
    assert row["visible_message_count"] == 4


def test_deferred_truncated_row_does_not_grow(monkeypatch):
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    row = _row("defer-truncated", count=4, visible=4, truncation_boundary=6)
    _apply([row], {"defer-truncated": _meta(raw=8, active=4)})
    assert row["visible_message_count"] == 4


# ---------------------------------------------------------------------------
# (3) retained work: the deferred row is retried first on the next build.


def _grown(sids):
    rows, metadata = [], {}
    for sid in sids:
        rows.append(_row(sid, count=10, visible=10))
        metadata[sid] = _meta(raw=20, active=20)
    return rows, metadata


def test_deferred_rows_are_retried_first_on_the_next_build(monkeypatch):
    """Without retention the same first row is re-walked forever; the tail starves."""
    walked: list[str] = []

    def slow_walk(session_id, **_kwargs):
        walked.append(session_id)
        time.sleep(0.2)
        return 12

    monkeypatch.setattr(models, "_reconciled_visible_count_for_sidebar", slow_walk)
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0.05")

    rows, metadata = _grown(["order-first", "order-tail"])
    models._apply_sidebar_state_db_override_rows(rows, metadata)
    assert walked == ["order-first"], "the budget must stop the walk after one row"
    assert rows[1]["visible_message_count"] == 10

    rows2, metadata2 = _grown(["order-first", "order-tail"])
    models._apply_sidebar_state_db_override_rows(rows2, metadata2)
    assert len(walked) >= 2
    assert walked[1] == "order-tail", (
        "the row deferred by the previous build must be walked before the row "
        "that already consumed the budget"
    )


# ---------------------------------------------------------------------------
# (4) the maintainer's end-to-end schedule: real sidecar + real state.db.


def _install_store(monkeypatch, tmp_path):
    import api.config as config
    import api.profiles as profiles
    import api.routes as routes

    session_dir = tmp_path / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    index_file = session_dir / "_index.json"
    for module in (config, models):
        monkeypatch.setattr(module, "STATE_DIR", tmp_path, raising=False)
        monkeypatch.setattr(module, "SESSION_DIR", session_dir, raising=False)
        monkeypatch.setattr(module, "SESSION_INDEX_FILE", index_file, raising=False)
    monkeypatch.setattr(models, "SESSIONS", OrderedDict(), raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path, raising=False)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: tmp_path / "state.db", raising=False)
    monkeypatch.setattr(routes, "_active_state_db_path", lambda: tmp_path / "state.db", raising=False)
    monkeypatch.setattr(routes, "load_settings", lambda: {"show_cli_sessions": False})
    monkeypatch.setenv("HERMES_WEBUI_STATE_DB_OVERRIDE_TOP_N", "50")
    return session_dir


def _state_db(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "state.db"))
    conn.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, title TEXT, "
        "model TEXT, started_at REAL, message_count INTEGER)"
    )
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, "
        "role TEXT, content TEXT, timestamp REAL, tool_call_id TEXT, tool_calls TEXT, "
        "tool_name TEXT, active INTEGER)"
    )
    conn.commit()
    conn.close()


def _append(tmp_path, sid, rows, *, active=1):
    conn = sqlite3.connect(str(tmp_path / "state.db"))
    try:
        for row in rows:
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, active) "
                "VALUES (?, ?, ?, ?, ?)",
                (sid, row["role"], row.get("content", ""), float(row["timestamp"]), active),
            )
        conn.execute(
            "INSERT OR REPLACE INTO sessions (id, source, title, model, started_at, message_count) "
            "VALUES (?, 'webui', 'Session', 'test-model', 1000.0, "
            "(SELECT COUNT(*) FROM messages WHERE session_id = ?))",
            (sid, sid),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_display_plus_archived(monkeypatch, tmp_path, sid):
    _install_store(monkeypatch, tmp_path)
    _state_db(tmp_path)
    now = time.time()
    display = [
        {"role": "user", "content": "q1", "timestamp": now - 100},
        {"role": "assistant", "content": "a1", "timestamp": now - 99},
        {"role": "user", "content": "q2", "timestamp": now - 98},
        {"role": "assistant", "content": "a2", "timestamp": now - 97},
    ]
    models.Session(
        session_id=sid, title=f"Session {sid}", workspace="/tmp", model="test-model",
        messages=list(display), created_at=now - 100, updated_at=now - 97,
    ).save(touch_updated_at=False)
    _append(tmp_path, sid, display, active=1)
    _append(
        tmp_path, sid,
        [{"role": "tool", "content": f"arch{i}", "timestamp": now - 90 + i * 0.1} for i in range(4)],
        active=0,
    )
    return sid


def _visible(sid):
    rows = models.all_sessions(sidebar_metadata_only=True, include_lineage_metadata=False)
    hit = [row for row in rows if row.get("session_id") == sid]
    assert hit, f"{sid} missing from the sidebar payload"
    return hit[0].get("visible_message_count")


def test_archived_rows_stay_out_of_the_visible_count_across_repeated_builds(
    monkeypatch, tmp_path,
):
    """Four display messages + four archived tool rows report 4, never 8."""
    sid = _seed_display_plus_archived(monkeypatch, tmp_path, "archived-e2e")

    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)
    assert _visible(sid) == 4, "control: the reconciled walk reports the display rows"

    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    for build in range(3):
        assert _visible(sid) == 4, (
            f"build {build + 1} with the budget spent credited archived rows as visible"
        )
