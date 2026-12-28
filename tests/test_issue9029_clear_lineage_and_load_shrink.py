"""#9029 review (2026-12-26): clear rollback and a shrink during the stale-tail load.

Two lifecycle defects the review reproduced on the current head:

1. A failed ``/api/session/clear`` hands the transcript back but loses the
   compression lineage. The clear handler snapshots only the narrow shrink
   state (rows, watermark, counts, generation) and then also mutates
   ``parent_session_id``/``compression_anchor_*`` plus the other clear-owned
   fields (tool calls, title). When the sidecar write fails before commit the
   rows come back, the parent link does not, and the next save makes that
   missing link durable.

2. A shrink that starts while a GET is parked in ``Session.load`` is replaced
   by the older file that GET read. ``_cache_has_stale_unsaved_user_tail``
   trusts the pre-load shrink snapshot, so a newer pending generation that
   landed during the load does not fence the cache replacement: the stale
   four-row object wins the cache while the shrink's own save writes the
   shorter transcript to disk.

Delivery is checked through the real handler/resolver/save/cold-load paths
with disposable storage, the same shape the review's control used.
"""

from __future__ import annotations

import json
import threading
from io import BytesIO
from types import SimpleNamespace

import pytest

import api.models as models
from api.models import SESSIONS, Session
from api.session_ops import (
    save_intentional_shrink,
    snapshot_intentional_shrink_state,
    truncate_session_at_keep,
)

WAIT = 10.0  # failure guard for the joined GET, never a synchronization delay

PARENT_SID = "issue9029-compression-parent"
CHILD_SID = "issue9029-compression-child"
FORK_PARENT_SID = "issue9029-fork-parent"
FORK_CHILD_SID = "issue9029-fork-child"
LOAD_SID = "issue9029-shrink-during-load"
CONTROL_SID = "issue9029-stale-tail-control"

CHILD_ROWS = ["c1", "ca1", "c2", "ca2"]


def _msg(role: str, content: str, ts: float, mid: str, **extra) -> dict:
    row = {"id": mid, "role": role, "content": content, "timestamp": ts}
    row.update(extra)
    return row


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(models, "_sync_sidecar_from_state_db_if_newer", lambda _s: False)
    monkeypatch.setattr(models, "_repair_stale_pending", lambda _s: False)
    monkeypatch.setattr(models, "_session_has_pending_journal_retry", lambda _s: False)
    SESSIONS.clear()
    yield session_dir
    SESSIONS.clear()


def _raw_disk(session_dir, sid: str) -> dict:
    return json.loads((session_dir / f"{sid}.json").read_text(encoding="utf-8"))


def _load_disk(session_dir, sid: str) -> list[dict]:
    return _raw_disk(session_dir, sid)["messages"]


def _fail_next_sidecar_write(monkeypatch, sid: str) -> dict:
    """Make the next real sidecar replacement for ``sid`` fail before commit."""
    real_replace = models._replace_session_sidecar
    state = {"armed": True, "attempts": 0}

    def replace(tmp, path, session_id):
        if state["armed"] and session_id == sid:
            state["armed"] = False
            state["attempts"] += 1
            raise OSError(28, "No space left on device")
        return real_replace(tmp, path, session_id)

    monkeypatch.setattr(models, "_replace_session_sidecar", replace)
    return state


def _post_route(monkeypatch, path: str, payload: dict) -> dict:
    """Drive the real POST handler for ``path`` and capture its response."""
    import api.routes as routes

    body_bytes = json.dumps(payload).encode()
    monkeypatch.setattr(routes, "_check_csrf", lambda handler: True)
    monkeypatch.setattr("api.config._evict_session_agent", lambda _sid: None)
    captured: dict = {}

    def fake_j(handler, response_payload, status=200, extra_headers=None):
        captured["payload"] = response_payload
        captured["status"] = status

    monkeypatch.setattr(routes, "j", fake_j)
    handler = SimpleNamespace(
        headers={"Content-Length": str(len(body_bytes))}, rfile=BytesIO(body_bytes)
    )
    try:
        routes.handle_post(handler, SimpleNamespace(path=path))
    except BaseException as exc:  # surfaced to the assertions below
        captured["error"] = exc
    return captured


def _seed_compression_pair(session_dir) -> Session:
    """A real compressed-continuation child whose parent is a snapshot."""
    parent_rows = [
        _msg("user", "p1", 1.0, "pu1"),
        _msg("assistant", "pa1", 2.0, "pa1"),
    ]
    parent = Session(
        session_id=PARENT_SID,
        title="compression parent",
        workspace=str(session_dir.parent),
        messages=parent_rows,
        context_messages=parent_rows,
        pre_compression_snapshot=True,
        pre_compression_continuation_session_id=CHILD_SID,
    )
    parent.save()

    child_rows = [
        _msg("user", "c1", 3.0, "cu1"),
        _msg("assistant", "ca1", 4.0, "ca1"),
        _msg("user", "c2", 5.0, "cu2"),
        _msg("assistant", "ca2", 6.0, "ca2"),
    ]
    child = Session(
        session_id=CHILD_SID,
        title="lineage child",
        workspace=str(session_dir.parent),
        messages=child_rows,
        context_messages=child_rows,
        parent_session_id=PARENT_SID,
        compression_anchor_visible_idx=1,
        compression_anchor_message_key="cu1",
        tool_calls=[{"name": "shell", "arguments": {"command": "ls"}}],
        manual_title=True,
    )
    child.save()
    SESSIONS.clear()
    cached = models.get_session(CHILD_SID)
    assert cached.parent_session_id == PARENT_SID
    assert cached.compression_anchor_visible_idx == 1
    return cached


def test_failed_clear_restores_the_compression_lineage(tmp_path, monkeypatch):
    session_dir = tmp_path / "sessions"
    cached = _seed_compression_pair(session_dir)
    failure = _fail_next_sidecar_write(monkeypatch, CHILD_SID)

    captured = _post_route(monkeypatch, "/api/session/clear", {"session_id": CHILD_SID})
    assert isinstance(captured.get("error"), OSError), captured
    assert failure["attempts"] == 1

    # The sidecar still holds the pre-clear rows and the parent link...
    raw = _raw_disk(session_dir, CHILD_SID)
    assert raw["parent_session_id"] == PARENT_SID
    assert [row["content"] for row in raw["messages"]] == CHILD_ROWS

    # ...and the next real reader must still see the same clear-owned state.
    served = models.get_session(CHILD_SID)
    assert served is cached
    assert [row["content"] for row in served.messages] == CHILD_ROWS
    assert served.parent_session_id == PARENT_SID, (
        "a failed clear dropped the compression parent link in memory"
    )
    assert served.compression_anchor_visible_idx == 1
    assert served.compression_anchor_message_key == "cu1"
    assert served.tool_calls == [{"name": "shell", "arguments": {"command": "ls"}}]
    assert served.title == "lineage child"
    assert served.manual_title is True

    # Saving the object the next reader got must not make a lost link durable.
    served.save()
    assert _raw_disk(session_dir, CHILD_SID)["parent_session_id"] == PARENT_SID
    SESSIONS.clear()
    cold = models.get_session(CHILD_SID)
    assert cold.parent_session_id == PARENT_SID
    assert cold.compression_anchor_visible_idx == 1
    assert [row["content"] for row in cold.messages] == CHILD_ROWS


def test_successful_clear_detaches_the_compression_lineage(tmp_path, monkeypatch):
    """Control: a committed clear still drops the snapshot lineage."""
    session_dir = tmp_path / "sessions"
    _seed_compression_pair(session_dir)

    captured = _post_route(monkeypatch, "/api/session/clear", {"session_id": CHILD_SID})
    assert "error" not in captured, captured.get("error")
    assert captured["payload"].get("ok") is True

    raw = _raw_disk(session_dir, CHILD_SID)
    assert raw["messages"] == []
    assert raw.get("parent_session_id") is None
    assert raw.get("compression_anchor_visible_idx") is None
    assert raw.get("compression_anchor_message_key") is None
    assert raw.get("clear_generation")


def test_successful_clear_keeps_a_genuine_fork_parent(tmp_path, monkeypatch):
    """Control: a genuine fork parent link survives a committed clear."""
    session_dir = tmp_path / "sessions"
    fork_rows = [
        _msg("user", "f1", 1.0, "fu1"),
        _msg("assistant", "fa1", 2.0, "fa1"),
    ]
    fork_parent = Session(
        session_id=FORK_PARENT_SID,
        title="fork parent",
        workspace=str(session_dir.parent),
        messages=fork_rows,
        context_messages=fork_rows,
    )
    fork_parent.save()
    child_rows = [
        _msg("user", "k1", 3.0, "ku1"),
        _msg("assistant", "ka1", 4.0, "ka1"),
    ]
    child = Session(
        session_id=FORK_CHILD_SID,
        title="fork child",
        workspace=str(session_dir.parent),
        messages=child_rows,
        context_messages=child_rows,
        parent_session_id=FORK_PARENT_SID,
    )
    child.save()
    SESSIONS.clear()
    assert models.get_session(FORK_CHILD_SID).parent_session_id == FORK_PARENT_SID

    captured = _post_route(monkeypatch, "/api/session/clear", {"session_id": FORK_CHILD_SID})
    assert "error" not in captured, captured.get("error")
    assert captured["payload"].get("ok") is True

    raw = _raw_disk(session_dir, FORK_CHILD_SID)
    assert raw["messages"] == []
    assert raw.get("parent_session_id") == FORK_PARENT_SID


def test_shrink_started_during_the_stale_tail_load_is_not_replaced(
    tmp_path, monkeypatch
):
    """A shrink that begins inside the GET's own load must win the cache."""
    session_dir = tmp_path / "sessions"
    disk_rows = [
        _msg("user", "q1", 1.0, "u1"),
        _msg("assistant", "a1", 2.0, "a1"),
        _msg("user", "q2", 3.0, "u2"),
        _msg("assistant", "a2", 4.0, "a2"),
    ]
    seed = Session(
        session_id=LOAD_SID,
        title="issue 9029 shrink during load",
        workspace=str(session_dir.parent),
        messages=disk_rows,
        context_messages=disk_rows,
    )
    seed.save()

    # Inactive cache with a duplicated optimistic user tail after the saved
    # assistant answer: the state the stale-user-tail path exists for.
    cached_rows = disk_rows + [_msg("user", "q2", 5.0, "u2-optimistic")]
    cached = Session(
        session_id=LOAD_SID,
        title="issue 9029 shrink during load",
        workspace=str(session_dir.parent),
        messages=cached_rows,
        context_messages=cached_rows,
    )
    assert getattr(cached, "_intentional_shrink_pending_count", None) is None
    SESSIONS.clear()
    with models.LOCK:
        SESSIONS[LOAD_SID] = cached

    loaded = threading.Event()
    released = threading.Event()
    seen: dict = {}
    load_state = {"armed": False}
    real_load = Session.load

    def load(cls, session_id, *args, **kwargs):
        session = real_load(session_id, *args, **kwargs)
        if load_state["armed"] and not load_state.get("fired") and session_id == LOAD_SID:
            load_state["fired"] = True
            seen["disk_at_load"] = [row["content"] for row in session.messages]
            loaded.set()
            assert released.wait(WAIT), "the parked GET was never released"
        return session

    def _get():
        try:
            seen["session"] = models.get_session(LOAD_SID)
        except BaseException as exc:  # surfaced on the main thread
            seen["error"] = exc

    monkeypatch.setattr(Session, "load", classmethod(load))
    load_state["armed"] = True
    thread = threading.Thread(target=_get, name="get-9029-load-shrink", daemon=True)
    thread.start()
    shrink_snapshot = None
    try:
        assert loaded.wait(WAIT), "the GET never loaded the sidecar"
        shrink_snapshot = snapshot_intentional_shrink_state(cached)
        truncate_session_at_keep(cached, 1)
        assert cached.intentional_shrink_generation
        assert getattr(cached, "_intentional_shrink_pending_count", None) == 5
    finally:
        load_state["armed"] = False
        released.set()
        thread.join(WAIT)
        assert not thread.is_alive(), "the parked GET never returned"

    assert "error" not in seen, seen.get("error")
    # The load read the older four-row file...
    assert seen["disk_at_load"] == ["q1", "a1", "q2", "a2"]

    # ...but a newer shrink began while it was loading, so the four-row object
    # must not become the resident cache entry.
    assert seen["session"] is cached, (
        "the pre-load snapshot let the older file replace a newer shrink"
    )
    assert [row["content"] for row in seen["session"].messages] == ["q1"]

    save_intentional_shrink(cached, shrink_snapshot)
    assert [row["content"] for row in _load_disk(session_dir, LOAD_SID)] == ["q1"]

    after = models.get_session(LOAD_SID)
    assert after is cached
    assert [row["content"] for row in after.messages] == ["q1"]
    after.save()
    assert [row["content"] for row in _load_disk(session_dir, LOAD_SID)] == ["q1"]


def test_stale_tail_reload_without_concurrent_shrink_still_replaces(
    tmp_path, monkeypatch
):
    """Control: with no shrink in flight the stale tail is still dropped."""
    session_dir = tmp_path / "sessions"
    disk_rows = [
        _msg("user", "q1", 1.0, "u1"),
        _msg("assistant", "a1", 2.0, "a1"),
        _msg("user", "q2", 3.0, "u2"),
        _msg("assistant", "a2", 4.0, "a2"),
    ]
    seed = Session(
        session_id=CONTROL_SID,
        title="issue 9029 stale tail control",
        workspace=str(session_dir.parent),
        messages=disk_rows,
        context_messages=disk_rows,
    )
    seed.save()

    cached_rows = disk_rows + [_msg("user", "q2", 5.0, "u2-optimistic")]
    cached = Session(
        session_id=CONTROL_SID,
        title="issue 9029 stale tail control",
        workspace=str(session_dir.parent),
        messages=cached_rows,
        context_messages=cached_rows,
    )
    assert getattr(cached, "_intentional_shrink_pending_count", None) is None
    SESSIONS.clear()
    with models.LOCK:
        SESSIONS[CONTROL_SID] = cached

    reloaded = models.get_session(CONTROL_SID)
    assert reloaded is not cached
    assert [row["content"] for row in reloaded.messages] == ["q1", "a1", "q2", "a2"]
    with models.LOCK:
        assert SESSIONS[CONTROL_SID] is reloaded


def test_shrink_that_completes_inside_the_load_window_is_not_replaced(
    tmp_path, monkeypatch
):
    """A shrink that starts AND saves while the GET is loading still wins.

    Same arrival order as the parked-shrink case, but the producer's save lands
    before the GET resumes: the pending marker is already cleared at decision
    time, so only the shrink generation carried by the cached object still
    shows that the cache moved on while the GET was reading the older file.
    """
    sid = "issue9029-shrink-completes-during-load"
    session_dir = tmp_path / "sessions"
    disk_rows = [
        _msg("user", "q1", 1.0, "u1"),
        _msg("assistant", "a1", 2.0, "a1"),
        _msg("user", "q2", 3.0, "u2"),
        _msg("assistant", "a2", 4.0, "a2"),
    ]
    seed = Session(
        session_id=sid,
        title="issue 9029 shrink completes during load",
        workspace=str(session_dir.parent),
        messages=disk_rows,
        context_messages=disk_rows,
    )
    seed.save()

    cached_rows = disk_rows + [_msg("user", "q2", 5.0, "u2-optimistic")]
    cached = Session(
        session_id=sid,
        title="issue 9029 shrink completes during load",
        workspace=str(session_dir.parent),
        messages=cached_rows,
        context_messages=cached_rows,
    )
    assert getattr(cached, "_intentional_shrink_pending_count", None) is None
    SESSIONS.clear()
    with models.LOCK:
        SESSIONS[sid] = cached

    loaded = threading.Event()
    released = threading.Event()
    seen: dict = {}
    load_state = {"armed": False}
    real_load = Session.load

    def load(cls, session_id, *args, **kwargs):
        session = real_load(session_id, *args, **kwargs)
        if load_state["armed"] and not load_state.get("fired") and session_id == sid:
            load_state["fired"] = True
            seen["disk_at_load"] = [row["content"] for row in session.messages]
            loaded.set()
            assert released.wait(WAIT), "the parked GET was never released"
        return session

    def _get():
        try:
            seen["session"] = models.get_session(sid)
        except BaseException as exc:  # surfaced on the main thread
            seen["error"] = exc

    monkeypatch.setattr(Session, "load", classmethod(load))
    load_state["armed"] = True
    thread = threading.Thread(target=_get, name="get-9029-load-shrink-save", daemon=True)
    thread.start()
    try:
        assert loaded.wait(WAIT), "the GET never loaded the sidecar"
        shrink_snapshot = snapshot_intentional_shrink_state(cached)
        truncate_session_at_keep(cached, 1)
        save_intentional_shrink(cached, shrink_snapshot)
        assert getattr(cached, "_intentional_shrink_pending_count", None) is None
    finally:
        load_state["armed"] = False
        released.set()
        thread.join(WAIT)
        assert not thread.is_alive(), "the parked GET never returned"

    assert "error" not in seen, seen.get("error")
    assert seen["disk_at_load"] == ["q1", "a1", "q2", "a2"]
    assert [row["content"] for row in _load_disk(session_dir, sid)] == ["q1"]
    assert seen["session"] is cached, (
        "the pre-load snapshot let the older file replace a shrink the load outlived"
    )
    assert [row["content"] for row in seen["session"].messages] == ["q1"]

    after = models.get_session(sid)
    assert after is cached
    assert [row["content"] for row in after.messages] == ["q1"]
    after.save()
    assert [row["content"] for row in _load_disk(session_dir, sid)] == ["q1"]
