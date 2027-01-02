"""Server-side wakeups must retarget archived compression snapshots.

Reproduces the "Failed to migrate compressed-session ownership: <old>-><new>"
turn deaths seen in production logs: a background-process completion (or any
deferred-wakeup delivery) is keyed by the session id that was live when the
process was launched. If that session has since been rotated by context
compression, the wakeup used to start a turn on the sealed pre-compression
parent while the cached agent already owned the continuation id. At turn end
the stream then attempted a SECOND ownership migration onto the already
published continuation, which fails closed — the whole wakeup turn (including
any real agent work it had done) died with a RuntimeError surfaced to the UI.

The fix retargets start_session_turn to the durable compression continuation
before any turn state is built, so the turn runs on the live session and no
second migration is attempted.
"""
from __future__ import annotations

import collections
import json
import sqlite3
import time
from pathlib import Path

import pytest


class _FakeSession:
    def __init__(
        self,
        sid,
        *,
        parent=None,
        snap=False,
        continuation=None,
        profile="work",
        updated=100.0,
    ):
        self.session_id = sid
        self.profile = profile
        self.parent_session_id = parent
        self.pre_compression_snapshot = snap
        self.pre_compression_continuation_session_id = continuation
        self.updated_at = updated
        self.created_at = updated
        self.model = "test-model"
        self.model_provider = "test-provider"
        self.workspace = "/tmp/ws-test"


def _write_sidecar(session_dir, sid, **meta):
    """Persist the bounded metadata prefix the authority checks read.

    ``_persisted_session_meta_prefix`` stops at the top-level ``messages`` key,
    so a fixture sidecar must carry it; detection of a continuation edge is
    deliberately disk-first (a cached session can miss a metadata-only edit).
    """
    payload = {
        "session_id": sid,
        "title": "fixture",
        "profile": meta.pop("profile", "work"),
    }
    payload.update(meta)
    # ``messages`` must stay LAST: the prefix reader stops at that key.
    payload["messages"] = []
    (Path(session_dir) / f"{sid}.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


@pytest.fixture
def _stub_routes(monkeypatch, tmp_path):
    from api import routes as routes_mod
    from api import config as config_mod
    from api import models as models_mod

    parent = _FakeSession(
        "parent000001", snap=True, continuation="child0000001", updated=100.0
    )
    child = _FakeSession("child0000001", parent="parent000001", updated=200.0)
    live = _FakeSession("live00000001", updated=300.0)

    sessions = {s.session_id: s for s in (parent, child, live)}
    monkeypatch.setattr(routes_mod, "get_session", lambda sid: sessions[sid])

    # Resolver inputs: in-memory children only; no index, no sidecar scan.
    monkeypatch.setattr(
        routes_mod, "SESSIONS", collections.OrderedDict(sessions), raising=False
    )
    monkeypatch.setattr(routes_mod, "SESSION_DIR", tmp_path, raising=False)
    monkeypatch.setattr(config_mod, "SESSION_DIR", tmp_path, raising=False)
    # Edge authority reads the metadata prefix through api.models.
    monkeypatch.setattr(models_mod, "SESSION_DIR", tmp_path, raising=False)
    monkeypatch.setattr(
        routes_mod, "SESSION_INDEX_FILE", tmp_path / "_index.json", raising=False
    )

    # The real post-compression shape: the snapshot names its continuation and
    # the continuation's parent link points back. Admission follows only that.
    _write_sidecar(
        tmp_path,
        "parent000001",
        pre_compression_snapshot=True,
        pre_compression_continuation_session_id="child0000001",
    )
    _write_sidecar(tmp_path, "child0000001", parent_session_id="parent000001")
    _write_sidecar(tmp_path, "live00000001")

    # Short-circuit everything between the retarget seam and _start_run.
    monkeypatch.setattr(
        routes_mod,
        "_resolve_chat_workspace_with_recovery",
        lambda _s, _req: "/tmp/ws-test",
    )
    monkeypatch.setattr(
        routes_mod,
        "_resolve_compatible_session_model_state",
        lambda model, provider, **kwargs: (model, provider, model),
    )

    started = []

    def _fake_start_run(s, **kwargs):
        started.append((s.session_id, kwargs.get("source")))
        return {"_status": 200, "stream_id": "stream-test", "session_id": s.session_id}

    monkeypatch.setattr(routes_mod, "_start_run", _fake_start_run)

    import api.background_process as bp_mod

    monkeypatch.setattr(bp_mod, "get_session_channel", lambda _sid: None)

    return routes_mod, started


def test_wakeup_on_archived_snapshot_retargets_to_continuation(_stub_routes):
    routes_mod, started = _stub_routes

    resp = routes_mod.start_session_turn(
        "parent000001", "background process finished", source="process_wakeup"
    )

    assert resp["_status"] == 200
    # The turn must run on the live continuation, NOT the sealed parent.
    # Before the fix this recorded "parent000001" and the turn later died in
    # the post-turn ownership migration.
    assert started == [("child0000001", "process_wakeup")]


def test_wakeup_admission_never_lands_on_a_non_owning_fork_sibling(
    _stub_routes, monkeypatch
):
    """#9380 certification: a snapshot's fork sibling is NOT its continuation.

    A snapshot can have several children. Admission used the "newest visible
    descendant" hunt, which cannot tell the compression continuation from an
    ordinary fork, so a wakeup keyed to the snapshot could launch on a
    conversation that does not own the queued prompt (the certification's
    "unexpected conversation selected for admission"). With no recorded
    continuation edge the snapshot itself is the owner — the turn stays there,
    exactly as frozen master does.
    """
    routes_mod, started = _stub_routes

    snapshot = _FakeSession("snapfork0001", snap=True, updated=100.0)
    fork = _FakeSession(
        "forkchild001", parent="snapfork0001", updated=400.0
    )
    sessions = {s.session_id: s for s in (snapshot, fork)}
    routes_mod.get_session = lambda sid: sessions[sid]
    routes_mod.SESSIONS = collections.OrderedDict(sessions)
    _write_sidecar(routes_mod.SESSION_DIR, "snapfork0001", pre_compression_snapshot=True)
    _write_sidecar(
        routes_mod.SESSION_DIR, "forkchild001", parent_session_id="snapfork0001"
    )

    resp = routes_mod.start_session_turn(
        "snapfork0001", "background process finished", source="process_wakeup"
    )

    assert resp["_status"] == 200
    assert started == [("snapfork0001", "process_wakeup")], (
        "the newer fork is a different conversation; it must never receive "
        "this snapshot's queued wakeup"
    )


def test_wakeup_admission_prefers_the_recorded_continuation_over_a_newer_fork(
    _stub_routes,
):
    """Verified identity beats recency: the recorded continuation is the owner."""
    routes_mod, started = _stub_routes

    snapshot = _FakeSession(
        "snapfork0002", snap=True, continuation="continuation1", updated=100.0
    )
    continuation = _FakeSession("continuation1", parent="snapfork0002", updated=200.0)
    fork = _FakeSession("forkchild002", parent="snapfork0002", updated=400.0)
    sessions = {s.session_id: s for s in (snapshot, continuation, fork)}
    routes_mod.get_session = lambda sid: sessions[sid]
    routes_mod.SESSIONS = collections.OrderedDict(sessions)
    _write_sidecar(
        routes_mod.SESSION_DIR,
        "snapfork0002",
        pre_compression_snapshot=True,
        pre_compression_continuation_session_id="continuation1",
    )
    _write_sidecar(
        routes_mod.SESSION_DIR, "continuation1", parent_session_id="snapfork0002"
    )
    _write_sidecar(
        routes_mod.SESSION_DIR, "forkchild002", parent_session_id="snapfork0002"
    )

    resp = routes_mod.start_session_turn(
        "snapfork0002", "background process finished", source="process_wakeup"
    )

    assert resp["_status"] == 200
    assert started == [("continuation1", "process_wakeup")], (
        "admission must bind to the verified continuation, not the newest child"
    )


def _compression_chain(routes_mod, *, edges):
    """Build ``chain0000 -> chain0001 -> ... -> chain<edges>``.

    ``edges`` counts the compression rotations. Every edge is written the way
    a real rotation leaves it — the snapshot's sidecar names its continuation
    and the continuation's parent link points back — so admission can only
    follow authority, never recency. The final node is a live conversation.
    """
    sids = [f"chain{i:04d}" for i in range(edges + 1)]
    sessions = {}
    for idx, sid in enumerate(sids):
        last = idx == edges
        sessions[sid] = _FakeSession(
            sid,
            parent=sids[idx - 1] if idx else None,
            snap=not last,
            continuation=None if last else sids[idx + 1],
            profile="default",
            updated=100.0 + idx,
        )
    routes_mod.get_session = lambda sid: sessions[sid]
    routes_mod.SESSIONS = collections.OrderedDict(sessions)
    for idx, sid in enumerate(sids):
        meta: dict = {"profile": "default"}
        if idx < edges:
            meta["pre_compression_snapshot"] = True
            meta["pre_compression_continuation_session_id"] = sids[idx + 1]
        if idx:
            meta["parent_session_id"] = sids[idx - 1]
        _write_sidecar(routes_mod.SESSION_DIR, sid, **meta)
    return sessions


def test_wakeup_lineage_at_the_budget_bound_admits_the_live_endpoint(_stub_routes):
    """#9380 review: the bound must still deliver, not just refuse.

    A lineage of exactly ``_WAKEUP_LINEAGE_MAX_HOPS`` rotations ends on a live
    conversation. Refusing it would break every long-but-resolvable rotation
    chain, so the boundary case has to be admitted on the live tail.
    """
    routes_mod, started = _stub_routes
    budget = routes_mod._WAKEUP_LINEAGE_MAX_HOPS
    _compression_chain(routes_mod, edges=budget)

    resp = routes_mod.start_session_turn(
        "chain0000", "background process finished", source="process_wakeup"
    )

    assert resp["_status"] == 200
    assert started == [(f"chain{budget:04d}", "process_wakeup")], (
        "a lineage of exactly the budget ends on a live conversation and must "
        "be admitted there"
    )


def test_wakeup_lineage_beyond_the_budget_refuses_retryably(_stub_routes):
    """#9380 review: budget exhaustion is not a live endpoint.

    With one rotation more than the budget, the deepest node the walk reaches
    is an archived snapshot that names a continuation of its own. Admitting it
    would start a turn on archived history — the review's reproduction, which
    returned 200 on the fourth child. The refusal must be retryable so the
    wakeup keeps its bounded delivery budget and its recorded ownership
    instead of being read as a confirmed closure.
    """
    routes_mod, started = _stub_routes
    budget = routes_mod._WAKEUP_LINEAGE_MAX_HOPS
    _compression_chain(routes_mod, edges=budget + 1)

    resp = routes_mod.start_session_turn(
        "chain0000", "background process finished", source="process_wakeup"
    )

    assert started == [], "an archived intermediate must never receive the turn"
    assert resp["_status"] == 409
    assert resp.get("retryable") is True, (
        "budget exhaustion is transient: dropping it as a closure would lose "
        "a real wakeup"
    )
    assert resp.get("error") == "compression_continuation_lineage_pending"


def test_pending_lineage_keeps_the_wakeup_queue_key(_stub_routes):
    """The prompt stays under its recorded key while the lineage is pending.

    Re-keying onto the deepest archived intermediate would park the wakeup on
    a sealed row whose teardown never drains it, so the resolver has to keep
    the original id and let the retryable refusal preserve ownership.
    """
    routes_mod, _started = _stub_routes
    budget = routes_mod._WAKEUP_LINEAGE_MAX_HOPS
    _compression_chain(routes_mod, edges=budget + 1)

    assert routes_mod.resolve_wakeup_session_id("chain0000") == "chain0000"


def test_wakeup_on_live_session_is_untouched(_stub_routes):
    routes_mod, started = _stub_routes

    resp = routes_mod.start_session_turn(
        "live00000001", "background process finished", source="process_wakeup"
    )

    assert resp["_status"] == 200
    assert started == [("live00000001", "process_wakeup")]


def test_wakeup_on_snapshot_without_continuation_keeps_parent(_stub_routes):
    routes_mod, started = _stub_routes
    # Remove the continuation: the snapshot has no live descendant, so the
    # turn proceeds on the parent exactly as before (no crash, no retarget).
    orphan = _FakeSession("orphan000001", snap=True, updated=100.0)
    sessions = {orphan.session_id: orphan}
    routes_mod.get_session = lambda sid: sessions[sid]
    routes_mod.SESSIONS = collections.OrderedDict()

    resp = routes_mod.start_session_turn(
        "orphan000001", "background process finished", source="process_wakeup"
    )

    assert resp["_status"] == 200
    assert started == [("orphan000001", "process_wakeup")]


def test_wakeup_with_unloadable_continuation_fails_closed(_stub_routes):
    routes_mod, started = _stub_routes
    # The lineage NAMES a continuation (it is visible in SESSIONS) but its
    # row cannot be loaded. The sealed parent must not be reopened: the start
    # is refused so the caller's 404 branch clears queued wakeup state rather
    # than resurrecting archived history.
    parent = routes_mod.SESSIONS["parent000001"]

    def _get(sid):
        if sid == "parent000001":
            return parent
        raise KeyError(sid)

    routes_mod.get_session = _get

    resp = routes_mod.start_session_turn(
        "parent000001", "background process finished", source="process_wakeup"
    )

    assert resp == {"error": "Session not found", "_status": 404}
    assert started == []


def test_wakeup_requeue_follows_continuation_key(_stub_routes, monkeypatch):
    """A 409 re-defer must park the prompt under the LIVE continuation key.

    Before the fix the re-defer used the sealed parent's key; the
    continuation's teardown drain only reads its own key, so the prompt
    stayed behind with nothing left to drain it (Greptile finding on #9380).
    """
    import time

    routes_mod, started = _stub_routes
    import api.background_process as bp_mod
    from api import config as config_mod

    def _busy_start(sid, *args, **kwargs):
        started.append((sid, kwargs.get("source")))
        return {"_status": 409, "error": "session already has an active stream"}

    monkeypatch.setattr(routes_mod, "start_session_turn", _busy_start)

    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()

    bp_mod._start_server_side_wakeup_turn(
        "parent000001",
        "[IMPORTANT: Background process proc-x completed (exit_code=0).]",
        process_id="proc-x",
    )

    child_entries, parent_entries = [], []
    deadline = time.time() + 5
    while time.time() < deadline:
        with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
            child_entries = list(
                config_mod.DEFERRED_PROCESS_WAKEUPS.get("child0000001") or []
            )
            parent_entries = list(
                config_mod.DEFERRED_PROCESS_WAKEUPS.get("parent000001") or []
            )
        if child_entries:
            break
        time.sleep(0.05)

    assert child_entries, "re-deferred prompt must be keyed to the live continuation"
    assert not parent_entries, "nothing may be parked under the sealed parent's key"
    # The turn start itself was also attempted under the continuation id.
    assert started == [("child0000001", "process_wakeup")]


def test_multi_completion_drain_rekeys_survivors_to_continuation(_stub_routes):
    """Entries 2..N of a multi-completion drain survive under the LIVE key.

    Maintainer finding on #9380: ``drain_deferred_wakeups_for_session``
    re-defers entries 2..N under the ORIGINAL (sealed-parent) key before
    starting the first wakeup. The first wakeup retargets to the
    continuation, but the continuation's teardown only drains its own key,
    so the survivors were stranded on the archived parent forever.
    """
    import time

    routes_mod, started = _stub_routes
    import api.background_process as bp_mod
    from api import config as config_mod

    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()
    assert bp_mod.record_deferred_wakeup("parent000001", "proc-a", "prompt A")
    assert bp_mod.record_deferred_wakeup(
        "parent000001",
        "proc-b",
        "prompt B",
        consumed_claimed_by_dispatch=True,
    )

    assert bp_mod.drain_deferred_wakeups_for_session("parent000001") == 1

    deadline = time.time() + 5
    while time.time() < deadline and not started:
        time.sleep(0.05)
    assert started == [("child0000001", "process_wakeup")]

    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        parent_entries = list(
            config_mod.DEFERRED_PROCESS_WAKEUPS.get("parent000001") or []
        )
        child_entries = list(
            config_mod.DEFERRED_PROCESS_WAKEUPS.get("child0000001") or []
        )
    assert not parent_entries, "survivors must not stay on the sealed parent"
    assert [e["wakeup_prompt"] for e in child_entries] == ["prompt B"]
    assert (
        child_entries[0].get("consumed_claimed_by_dispatch") is True
    ), "dispatch-claim provenance must survive the re-key"

    # Subsequent delivery: the continuation's own teardown drains its key.
    assert bp_mod.drain_deferred_wakeups_for_session("child0000001") == 1
    deadline = time.time() + 5
    while time.time() < deadline and len(started) < 2:
        time.sleep(0.05)
    assert started == [
        ("child0000001", "process_wakeup"),
        ("child0000001", "process_wakeup"),
    ]
    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        assert not config_mod.DEFERRED_PROCESS_WAKEUPS.get("child0000001")
    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()


def _three_generation_graph(routes_mod):
    """sealedparent -> child-one -> child-two (mid-drain rotation fixture).

    Every edge is written the way a real rotation leaves it: the snapshot's
    sidecar names its continuation and the continuation's parent link points
    back, so admission follows authority rather than "newest descendant".
    """
    parent = _FakeSession(
        "sealedparent",
        snap=True,
        continuation="childone00001",
        profile="default",
        updated=100.0,
    )
    child_one = _FakeSession(
        "childone00001",
        parent="sealedparent",
        snap=True,
        continuation="childtwo00001",
        profile="default",
        updated=200.0,
    )
    child_two = _FakeSession(
        "childtwo00001", parent="childone00001", profile="default", updated=300.0
    )
    sessions = {s.session_id: s for s in (parent, child_one, child_two)}
    routes_mod.get_session = lambda sid: sessions[sid]
    routes_mod.SESSIONS = collections.OrderedDict(sessions)

    session_dir = routes_mod.SESSION_DIR
    _write_sidecar(
        session_dir,
        "sealedparent",
        profile="default",
        pre_compression_snapshot=True,
        pre_compression_continuation_session_id="childone00001",
    )
    _write_sidecar(
        session_dir,
        "childone00001",
        profile="default",
        parent_session_id="sealedparent",
        pre_compression_snapshot=True,
        pre_compression_continuation_session_id="childtwo00001",
    )
    _write_sidecar(
        session_dir,
        "childtwo00001",
        profile="default",
        parent_session_id="childone00001",
    )


def test_multi_completion_drain_rotation_published_before_first_resolve(
    _stub_routes, monkeypatch
):
    """#9380 round-6 acceptance, publication order 1 (positive control).

    The child-one -> child-two rotation is ALREADY published when the drain
    first resolves: survivors must park under child-two and child-two's own
    later teardown must deliver one of them. Green before and after the fix;
    pinned as the maintainer asked, so the stable-lineage path cannot regress.
    """
    import time

    routes_mod, started = _stub_routes
    _three_generation_graph(routes_mod)
    monkeypatch.setattr(
        routes_mod,
        "resolve_wakeup_session_id",
        lambda sid: {"sealedparent": "childtwo00001", "childone00001": "childtwo00001"}.get(
            sid, sid
        ),
    )

    import api.background_process as bp_mod
    from api import config as config_mod

    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()
    assert bp_mod.record_deferred_wakeup("sealedparent", "proc-a", "prompt A")
    assert bp_mod.record_deferred_wakeup(
        "sealedparent",
        "proc-b",
        "prompt B",
        consumed_claimed_by_dispatch=True,
    )

    assert bp_mod.drain_deferred_wakeups_for_session("sealedparent") == 1
    deadline = time.time() + 5
    while time.time() < deadline and not started:
        time.sleep(0.05)
    assert started == [("childtwo00001", "process_wakeup")]

    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        assert not config_mod.DEFERRED_PROCESS_WAKEUPS.get("sealedparent")
        assert not config_mod.DEFERRED_PROCESS_WAKEUPS.get("childone00001")
        survivors = list(config_mod.DEFERRED_PROCESS_WAKEUPS.get("childtwo00001") or [])
    assert [e["wakeup_prompt"] for e in survivors] == ["prompt B"]
    assert (
        survivors[0].get("consumed_claimed_by_dispatch") is True
    ), "dispatch-claim provenance must survive the re-key"

    # Subsequent delivery through the tip's own teardown drain.
    assert bp_mod.drain_deferred_wakeups_for_session("childtwo00001") == 1
    deadline = time.time() + 5
    while time.time() < deadline and len(started) < 2:
        time.sleep(0.05)
    assert started == [
        ("childtwo00001", "process_wakeup"),
        ("childtwo00001", "process_wakeup"),
    ]
    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        assert not config_mod.DEFERRED_PROCESS_WAKEUPS.get("childtwo00001")
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()


def test_multi_completion_drain_rotation_published_mid_drain(
    _stub_routes, monkeypatch
):
    """#9380 round-6 acceptance, publication order 2 (the maintainer's strand).

    The drain's FIRST resolution still sees child-one; the child-one ->
    child-two rotation is published mid-drain, before survivors are
    persisted. Parking survivors under the once-captured child-one strands
    them on a key that just became sealed: the first completion independently
    reaches child-two, and child-two's teardown drain reads its own key and
    finds 0. Survivors must follow the FINAL validated delivery continuation,
    so the drain walks the lineage to its current tip before parking. Red on
    the pre-fix code: the survivor stays under childone00001 and the
    child-two teardown drain returns 0.
    """
    import time

    routes_mod, started = _stub_routes
    _three_generation_graph(routes_mod)
    calls = {"n": 0}

    def _rotating_resolver(sid):
        calls["n"] += 1
        if calls["n"] == 1:
            return "childone00001"  # pre-rotation view of the parent
        return {"sealedparent": "childtwo00001", "childone00001": "childtwo00001"}.get(
            sid, sid
        )

    monkeypatch.setattr(routes_mod, "resolve_wakeup_session_id", _rotating_resolver)

    import api.background_process as bp_mod
    from api import config as config_mod

    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()
    assert bp_mod.record_deferred_wakeup("sealedparent", "proc-a", "prompt A")
    assert bp_mod.record_deferred_wakeup(
        "sealedparent",
        "proc-b",
        "prompt B",
        consumed_claimed_by_dispatch=True,
    )

    assert bp_mod.drain_deferred_wakeups_for_session("sealedparent") == 1
    deadline = time.time() + 5
    while time.time() < deadline and not started:
        time.sleep(0.05)

    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        assert not config_mod.DEFERRED_PROCESS_WAKEUPS.get("sealedparent")
        assert not config_mod.DEFERRED_PROCESS_WAKEUPS.get("childone00001"), (
            "survivors must not stay under the key that went stale mid-drain"
        )
        survivors = list(config_mod.DEFERRED_PROCESS_WAKEUPS.get("childtwo00001") or [])
    assert [e["wakeup_prompt"] for e in survivors] == ["prompt B"], (
        "the survivor must be parked under the FINAL validated continuation"
    )
    assert survivors[0].get("consumed_claimed_by_dispatch") is True

    # Reachability, not just placement: the tip's teardown drain delivers it.
    assert bp_mod.drain_deferred_wakeups_for_session("childtwo00001") == 1
    deadline = time.time() + 5
    while time.time() < deadline and len(started) < 2:
        time.sleep(0.05)
    assert len(started) == 2
    assert started[-1] == ("childtwo00001", "process_wakeup")
    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        assert not config_mod.DEFERRED_PROCESS_WAKEUPS.get("childtwo00001")
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()


def test_sealed_parent_with_no_resumable_tip_never_redirects_to_closed_child(
    _stub_routes, monkeypatch, tmp_path
):
    """Greptile P1 on be0aa8b13: a sidecar link must not resurrect a closed tip.

    A compressed into B and the sidecar records that edge; B then ended with
    ``session_reset``, so the durable read is ``(True, None)``. The sidecar
    fallback still selected B, and the process-wakeup caller started a turn on
    the closed conversation — B is classified ``unsealed`` because its end
    reason is not ``compression``. Sealing authority, once established, stops
    every sidecar redirect so A's own terminal refusal runs.
    """
    state = pytest.importorskip("hermes_state")
    from api import profiles, background_process as bp_mod

    monkeypatch.syspath_prepend(str(Path(state.__file__).parent))
    db = state.SessionDB(tmp_path / "state.db")
    db.create_session("sealedparent", source="webui")
    db.create_session("closedchild", source="tui", parent_session_id="sealedparent")
    db.end_session("sealedparent", "compression")
    db.end_session("closedchild", "idle_timeout")
    conn = sqlite3.connect(tmp_path / "state.db")
    conn.execute(
        "UPDATE sessions SET end_reason='session_reset' WHERE id='closedchild'"
    )
    conn.commit()
    monkeypatch.setattr(
        profiles, "_resolve_profile_home_for_name", lambda name: str(tmp_path)
    )

    routes_mod, started = _stub_routes
    parent = _FakeSession(
        "sealedparent",
        snap=True,
        continuation="closedchild",
        profile="default",
        updated=100.0,
    )
    closed = _FakeSession(
        "closedchild", parent="sealedparent", profile="default", updated=200.0
    )
    sessions = {parent.session_id: parent, closed.session_id: closed}
    routes_mod.get_session = lambda sid: sessions[sid]
    routes_mod.SESSIONS = collections.OrderedDict(sessions)
    _write_sidecar(
        tmp_path,
        "sealedparent",
        profile="default",
        pre_compression_snapshot=True,
        pre_compression_continuation_session_id="closedchild",
    )
    _write_sidecar(
        tmp_path, "closedchild", profile="default", parent_session_id="sealedparent"
    )

    # The queue key must stay on the sealed parent, not move to the closed id.
    assert routes_mod.resolve_wakeup_session_id("sealedparent") == "sealedparent"

    bp_mod._start_server_side_wakeup_turn(
        "sealedparent",
        "[IMPORTANT: Background process proc-closed completed (exit_code=0).]",
        process_id="proc-closed",
    )

    deadline = time.time() + 5
    while time.time() < deadline and not started:
        time.sleep(0.05)
    assert started == [], (
        "the closed continuation is not a legal wakeup target; the turn must "
        "be refused on the sealed parent instead"
    )

    conn.close()
    db.close()


def test_sealed_parent_with_closed_continuation_is_refused(_stub_routes, monkeypatch, tmp_path):
    """A durably sealed parent whose tip was explicitly closed is refused.

    Maintainer finding on #9380: ``durable_compression_continuation``
    returns ``(True, None)`` when the tip row ended with an explicit
    ``session_reset``. The optional-id helper loses the sealed flag, and
    admission fell through to a recording launch on the archived parent
    (200). Neither sealed row is a safe write target — fail closed.
    """
    state = pytest.importorskip("hermes_state")
    from api import profiles

    monkeypatch.syspath_prepend(str(Path(state.__file__).parent))
    db = state.SessionDB(tmp_path / "state.db")
    db.create_session("sealedparent", source="webui")
    db.create_session("closedchild", source="tui", parent_session_id="sealedparent")
    db.end_session("sealedparent", "compression")
    db.end_session("closedchild", "idle_timeout")
    conn = sqlite3.connect(tmp_path / "state.db")
    conn.execute(
        "UPDATE sessions SET end_reason='session_reset' WHERE id='closedchild'"
    )
    conn.commit()
    monkeypatch.setattr(
        profiles, "_resolve_profile_home_for_name", lambda name: str(tmp_path)
    )

    routes_mod, started = _stub_routes
    parent = _FakeSession("sealedparent", snap=True, profile="default", updated=100.0)
    sessions = {parent.session_id: parent}
    routes_mod.get_session = lambda sid: sessions[sid]
    routes_mod.SESSIONS = collections.OrderedDict(sessions)

    resp = routes_mod.start_session_turn(
        "sealedparent", "background process finished", source="process_wakeup"
    )

    assert resp == {"error": "Session not found", "_status": 404}
    assert started == []

    conn.close()
    db.close()


class _ChurnReader:
    """Fake persistence reader whose tip read churns between the two calls.

    Reproduces the transient ``(True, None)`` the Greptile P1 on #9380 called
    out: the seal is real but the tip could not be confirmed on this pass
    (a newer rotation landed mid-read). The same shape covers a read that
    raises after the seal was found.
    """

    def __init__(self, *, churn=True, raises=False):
        self._tip_calls = 0
        self._churn = churn
        self._raises = raises

    def get_session(self, sid):
        if sid == "sealedparent":
            return {
                "id": sid,
                "end_reason": "compression",
                "profile_name": "default",
            }
        return {
            "id": sid,
            "end_reason": None,
            "profile_name": "default",
            "source": "tui",
        }

    def get_compression_tip(self, sid):
        self._tip_calls += 1
        if self._raises:
            raise RuntimeError("database is locked")
        if self._churn and self._tip_calls > 1:
            return "childtwo"
        return "childone"

    def close(self):
        # Churn is per-pass, not per-connection: every seal_state call must
        # see the same first-read/second-read divergence.
        self._tip_calls = 0


def _seal_state_for(reader, monkeypatch, tmp_path):
    from api import compression_continuation as cc
    from api import profiles

    (tmp_path / "state.db").touch()
    monkeypatch.setattr(
        profiles, "_resolve_profile_home_for_name", lambda name: str(tmp_path)
    )
    monkeypatch.setattr(cc, "open_compression_reads", lambda _p: reader)
    return cc.compression_seal_state(
        _FakeSession("sealedparent", profile="default")
    )


def test_seal_state_splits_confirmed_closure_from_transient(tmp_path, monkeypatch):
    """compression_seal_state must not conflate churn/read-failure with closure."""
    sealed, tip, state = _seal_state_for(_ChurnReader(churn=False), monkeypatch, tmp_path)
    assert (sealed, tip, state) == (True, "childone", "open")

    sealed, tip, state = _seal_state_for(_ChurnReader(churn=True), monkeypatch, tmp_path)
    assert (sealed, tip, state) == (True, None, "unconfirmed")

    sealed, tip, state = _seal_state_for(_ChurnReader(raises=True), monkeypatch, tmp_path)
    assert (sealed, tip, state) == (True, None, "unconfirmed")

    # The 2-tuple wrapper keeps its exact previous semantics for old callers.
    from api.compression_continuation import durable_compression_continuation

    assert durable_compression_continuation(
        _FakeSession("sealedparent", profile="default")
    ) == (True, None)


def test_sealed_parent_with_unconfirmable_tip_refuses_retryably(
    _stub_routes, monkeypatch, tmp_path
):
    """Greptile P1 on #9380: a transient null tip must not become a 404.

    A 404 at admission is terminal for the wakeup callers — they drop the
    prompt AND clear every queued wakeup for the session. When the tip merely
    could not be confirmed on this read the refusal is a 409 so the prompt
    survives for the bounded retry drain.
    """
    _seal_state_for(_ChurnReader(churn=True), monkeypatch, tmp_path)

    routes_mod, started = _stub_routes
    parent = _FakeSession("sealedparent", snap=True, profile="default", updated=100.0)
    sessions = {parent.session_id: parent}
    routes_mod.get_session = lambda sid: sessions[sid]
    routes_mod.SESSIONS = collections.OrderedDict(sessions)

    resp = routes_mod.start_session_turn(
        "sealedparent", "background process finished", source="process_wakeup"
    )

    assert resp == {
        "error": "compression_continuation_unconfirmed",
        "_status": 409,
        "retryable": True,
    }
    assert started == []


def test_unconfirmed_refusal_is_transient_for_the_delegation_budget(
    _stub_routes, monkeypatch, tmp_path
):
    """Greptile P1 on #9380 (round 5): the delegation caller must refund.

    ``_start_async_delegation_wakeup_turn`` classifies refusals through
    ``_wakeup_refusal_is_transient`` and only refunds the bounded
    delivery-attempt budget when it says transient. The classifier has no
    idea of this error string — it trusts the payload's own ``retryable``
    flag — so the route's real refusal must carry it. Red on the pre-fix
    refusal: the same call without the flag classifies terminal and a
    temporary continuation read could terminally drop a completed
    delegation while its session is still alive.
    """
    _seal_state_for(_ChurnReader(churn=True), monkeypatch, tmp_path)

    routes_mod, started = _stub_routes
    parent = _FakeSession("sealedparent", snap=True, profile="default", updated=100.0)
    sessions = {parent.session_id: parent}
    routes_mod.get_session = lambda sid: sessions[sid]
    routes_mod.SESSIONS = collections.OrderedDict(sessions)

    import api.background_process as bp_mod

    resp = routes_mod.start_session_turn(
        "sealedparent", "delegation result", source="delegation_wakeup"
    )
    assert resp is not None and resp.get("_status") == 409
    assert bp_mod._wakeup_refusal_is_transient(resp, 409) is True, (
        "the unconfirmed refusal must classify transient so the delegation "
        "delivery attempt is refunded, not consumed"
    )
    assert started == []


def test_unconfirmed_refusal_requeues_prompt_and_schedules_bounded_retry(
    _stub_routes, monkeypatch
):
    """The wakeup caller must re-defer AND arm one bounded retry drain.

    A sealed parent never gets another turn teardown, so a plain re-defer
    would park the prompt on a key nothing drains again. The 409 branch
    schedules the #7680 one-shot retry timer — but only for the first
    attempt: the retry drain runs with retry_attempt=1 and must not
    reschedule, so a persistently unconfirmable tip parks instead of looping.
    """
    import time

    routes_mod, started = _stub_routes
    import api.background_process as bp_mod
    from api import config as config_mod

    def _unconfirmed_start(sid, *args, **kwargs):
        started.append((sid, kwargs.get("source")))
        return {
            "_status": 409,
            "error": "compression_continuation_unconfirmed",
        }

    scheduled = []
    monkeypatch.setattr(routes_mod, "start_session_turn", _unconfirmed_start)
    monkeypatch.setattr(
        routes_mod,
        "_schedule_deferred_wakeup_retry",
        lambda sid, **kwargs: scheduled.append(sid),
    )

    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()

    bp_mod._start_server_side_wakeup_turn(
        "parent000001",
        "[IMPORTANT: Background process proc-y completed (exit_code=0).]",
        process_id="proc-y",
    )

    def _wait_for(predicate):
        deadline = time.time() + 5
        while time.time() < deadline and not predicate():
            time.sleep(0.05)

    def _child_entries():
        with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
            return list(config_mod.DEFERRED_PROCESS_WAKEUPS.get("child0000001") or [])

    _wait_for(lambda: scheduled or _child_entries())
    assert scheduled == ["child0000001"], (
        "the retry timer must be armed once, keyed to the live continuation"
    )
    entries = _child_entries()
    assert entries and entries[0]["wakeup_prompt"].startswith("[IMPORTANT:"), (
        "the prompt must be re-deferred under the continuation key, not dropped"
    )

    # Bounded: the retry drain's own delivery (retry_attempt=1) must NOT
    # schedule another timer.
    scheduled.clear()
    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()
    bp_mod._start_server_side_wakeup_turn(
        "parent000001",
        "[IMPORTANT: Background process proc-z completed (exit_code=0).]",
        process_id="proc-z",
        retry_attempt=1,
    )
    _wait_for(_child_entries)
    assert scheduled == [], "the retry drain must not reschedule itself"
    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()


class _RotatingTipReader:
    """The tip row itself carries end_reason='compression' — ordinary rotation.

    Reviewer replay on #9380 round 4: the continuation (child-one) was itself
    compressed into child-two through the real publication API. The tip row is
    an intermediate node of a LIVE lineage, not a confirmed deletion or an
    explicit reset. Classifying it terminal let the 404 cleanup empty the
    current AND previously queued wakeup state.
    """

    def __init__(self, *, tip_after=None):
        self._tip_after = tip_after
        self._tip_calls = 0

    def get_session(self, sid):
        if sid == "sealedparent":
            return {"id": sid, "end_reason": "compression", "profile_name": "default"}
        return {
            "id": sid,
            "end_reason": "compression",
            "profile_name": "default",
            "source": "tui",
        }

    def get_compression_tip(self, sid):
        self._tip_calls += 1
        if self._tip_after and self._tip_calls > 1:
            return self._tip_after
        return "childone"

    def close(self):
        self._tip_calls = 0


def test_continuation_compressed_again_is_never_terminal(tmp_path, monkeypatch):
    """Ordinary continuation compression must stay retryable, never terminal."""
    sealed, tip, state = _seal_state_for(_RotatingTipReader(), monkeypatch, tmp_path)
    assert (sealed, tip, state) == (True, None, "unconfirmed")

    # Tip pointer moved mid-read (child-one -> child-two published between
    # the first read and the terminal revalidation): still never terminal.
    sealed, tip, state = _seal_state_for(
        _RotatingTipReader(tip_after="childtwo"), monkeypatch, tmp_path
    )
    assert (sealed, tip, state) == (True, None, "unconfirmed")


def test_established_seal_survives_transient_resolver_failure(_stub_routes, monkeypatch):
    """Round-4 finding 2: admission must carry established sealing authority.

    Reviewer replay: admission read (sealed=True, tip=child-one, state=open),
    then the optional-id helper re-read durable state and ONLY that second
    read transiently failed — no continuation — and the recording launch
    received the sealed parent with status 200. The sealed path now uses the
    tip established at admission; the legacy helper is never consulted for a
    parent already proven sealed.
    """
    from api import compression_continuation as cc

    routes_mod, started = _stub_routes

    def _seal_state(_s):
        if getattr(_s, "session_id", None) == "parent000001":
            return True, "child0000001", "open"
        return False, None, "unsealed"

    monkeypatch.setattr(cc, "compression_seal_state", _seal_state)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(routes_mod, "_pre_compression_continuation_session_id", _boom)

    resp = routes_mod.start_session_turn(
        "parent000001", "background process finished", source="process_wakeup"
    )

    assert resp["_status"] == 200
    assert started == [("child0000001", "process_wakeup")], (
        "an established seal must retarget to its tip, never fall through "
        "to the sealed parent because a later durable read wobbled"
    )


def test_busy_requeue_follows_admission_target_after_late_rotation(
    _stub_routes, monkeypatch
):
    """Round-4 finding 3: requeue under the FINAL admission target.

    Reviewer replay: the caller resolved parent -> child-one, then child-one
    was compressed into child-two before admission read durable state.
    Admission attempted child-two and got the ordinary busy 409, but the
    requeue parked the prompt under child-one — an intermediate sealed row
    nothing drains again. The response now carries admission's validated
    identity and the caller requeues (and would retry-timer) under it.
    """
    import time

    from api import compression_continuation as cc
    import api.background_process as bp_mod
    from api import config as config_mod

    routes_mod, started = _stub_routes

    child2 = _FakeSession("child0000002", parent="child0000001", updated=250.0)
    sessions = dict(routes_mod.SESSIONS)
    sessions["child0000002"] = child2
    routes_mod.get_session = lambda sid: sessions[sid]

    reads = []
    rotated = {"done": False}

    def _rotating_seal_state(_s):
        reads.append(1)
        sid = getattr(_s, "session_id", None)
        if sid == "parent000001":
            return True, "child0000001", "open"  # caller's early resolution
        if sid == "child0000001":
            if not rotated["done"]:
                # The caller's walk sees child-one as the live endpoint.
                rotated["done"] = True
                return False, None, "unsealed"
            return True, "child0000002", "open"  # admission sees the newer tip
        return False, None, "unsealed"

    monkeypatch.setattr(cc, "compression_seal_state", _rotating_seal_state)

    def _busy_start_run(s, **kwargs):
        started.append((s.session_id, kwargs.get("source")))
        return {"_status": 409, "error": "session already has an active stream"}

    monkeypatch.setattr(routes_mod, "_start_run", _busy_start_run)

    scheduled = []
    monkeypatch.setattr(
        routes_mod,
        "_schedule_deferred_wakeup_retry",
        lambda sid, **kwargs: scheduled.append(sid),
    )

    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()

    bp_mod._start_server_side_wakeup_turn(
        "parent000001",
        "[IMPORTANT: Background process proc-w completed (exit_code=0).]",
        process_id="proc-w",
    )

    entries = []
    deadline = time.time() + 5
    while time.time() < deadline:
        with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
            entries = list(
                config_mod.DEFERRED_PROCESS_WAKEUPS.get("child0000002") or []
            )
        if entries:
            break
        time.sleep(0.05)

    assert started == [("child0000002", "process_wakeup")]
    assert entries and entries[0]["wakeup_prompt"].startswith("[IMPORTANT:"), (
        "the busy prompt must be requeued under admission's final target"
    )
    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        assert not config_mod.DEFERRED_PROCESS_WAKEUPS.get("child0000001"), (
            "nothing may be parked under the intermediate sealed row"
        )
        assert not config_mod.DEFERRED_PROCESS_WAKEUPS.get("parent000001")
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()
    assert scheduled == [], "a busy 409 must not arm the unconfirmed retry timer"


def test_target_sealed_again_before_locked_reload_refuses_retryably(
    _stub_routes, monkeypatch
):
    """Greptile P1 on #9380: recheck the seal under the target's own lock.

    The archived parent retargets to child-one at the unlocked resolution;
    child-one is then compressed again (its own turn finished) before the
    locked reload. The locked ``get_session(session_id)`` returns the
    now-archived child-one — without a recheck,
    ``_prepare_chat_start_session_for_stream`` would write pending turn state
    onto the snapshot instead of the live conversation (child-two), violating
    "Never reopen a sealed parent". Admission must refuse retryably so the
    wakeup caller re-defers and re-resolves the lineage on its retry pass.
    """
    from api import compression_continuation as cc
    import api.background_process as bp_mod

    routes_mod, started = _stub_routes

    child2 = _FakeSession("child0000002", parent="child0000001", updated=250.0)
    sessions = dict(routes_mod.SESSIONS)
    sessions["child0000002"] = child2
    routes_mod.get_session = lambda sid: sessions[sid]

    def _seal_state(_s):
        sid = getattr(_s, "session_id", None)
        if sid == "parent000001":
            return True, "child0000001", "open"
        if sid == "child0000001":
            # Rotated again between resolution and the locked reload.
            return True, "child0000002", "open"
        return False, None, "unsealed"

    monkeypatch.setattr(cc, "compression_seal_state", _seal_state)

    resp = routes_mod.start_session_turn(
        "parent000001", "background process finished", source="process_wakeup"
    )

    assert resp == {
        "error": "compression_continuation_rotated",
        "_status": 409,
        "retryable": True,
        "session_id": "child0000001",
    }
    assert started == [], "a target sealed before the locked reload must not run"
    assert bp_mod._wakeup_refusal_is_transient(resp, 409) is True, (
        "the rotated refusal must classify transient so the delegation "
        "delivery attempt is refunded, not consumed"
    )


def test_rotated_refusal_requeues_prompt_and_schedules_bounded_retry(
    _stub_routes, monkeypatch
):
    """The wakeup caller must re-defer AND arm one bounded retry drain.

    The rotated target is durably sealed and never gets another turn
    teardown, so a plain re-defer would park the prompt on a key nothing
    drains again. The 409 branch schedules the #7680 one-shot retry timer —
    but only for the first attempt: the retry drain runs with retry_attempt=1
    and must not reschedule.
    """
    import time

    routes_mod, started = _stub_routes
    import api.background_process as bp_mod
    from api import config as config_mod

    def _rotated_start(sid, *args, **kwargs):
        started.append((sid, kwargs.get("source")))
        return {
            "_status": 409,
            "error": "compression_continuation_rotated",
            "retryable": True,
            "session_id": "child0000001",
        }

    scheduled = []
    monkeypatch.setattr(routes_mod, "start_session_turn", _rotated_start)
    monkeypatch.setattr(
        routes_mod,
        "_schedule_deferred_wakeup_retry",
        lambda sid, **kwargs: scheduled.append(sid),
    )

    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()

    bp_mod._start_server_side_wakeup_turn(
        "child0000001",
        "[IMPORTANT: Background process proc-r completed (exit_code=0).]",
        process_id="proc-r",
    )

    def _wait_for(predicate):
        deadline = time.time() + 5
        while time.time() < deadline and not predicate():
            time.sleep(0.05)

    def _child_entries():
        with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
            return list(config_mod.DEFERRED_PROCESS_WAKEUPS.get("child0000001") or [])

    _wait_for(lambda: scheduled or _child_entries())
    assert scheduled == ["child0000001"], (
        "the retry timer must be armed once, keyed to the rotated target"
    )
    entries = _child_entries()
    assert entries and entries[0]["wakeup_prompt"].startswith("[IMPORTANT:"), (
        "the prompt must be re-deferred under the rotated target's key, not dropped"
    )

    # Bounded: the retry drain's own delivery (retry_attempt=1) must NOT
    # schedule another timer.
    scheduled.clear()
    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()
    bp_mod._start_server_side_wakeup_turn(
        "child0000001",
        "[IMPORTANT: Background process proc-r2 completed (exit_code=0).]",
        process_id="proc-r2",
        retry_attempt=1,
    )
    _wait_for(_child_entries)
    assert scheduled == [], "the retry drain must not reschedule itself"
    with config_mod.DEFERRED_PROCESS_WAKEUPS_LOCK:
        config_mod.DEFERRED_PROCESS_WAKEUPS.clear()


def test_sidecar_closed_continuation_does_not_authorize_redirect(
    _stub_routes, monkeypatch, tmp_path
):
    """Greptile P2 on #9380: a sidecar edge must not redirect onto a closed child.

    The parent carries no durable seal (its profile-DB row never records
    ``end_reason='compression'``), so the sidecar edge is the only authority.
    The continuation row ended with an explicit ``session_reset``. Explicit
    closures and unknown terminal reasons do not authorize a redirect
    (AGENTS.md): the resolver keeps the recorded key and admission refuses
    terminally instead of running the wakeup on the closed conversation.
    """
    state = pytest.importorskip("hermes_state")
    from api import profiles

    monkeypatch.syspath_prepend(str(Path(state.__file__).parent))
    db = state.SessionDB(tmp_path / "state.db")
    db.create_session("parent000001", source="webui")
    db.create_session("child0000001", source="webui", parent_session_id="parent000001")
    db.end_session("child0000001", "session_reset")
    db.close()
    monkeypatch.setattr(
        profiles, "_resolve_profile_home_for_name", lambda name: str(tmp_path)
    )

    routes_mod, started = _stub_routes

    assert (
        routes_mod.resolve_wakeup_session_id("parent000001") == "parent000001"
    ), "an explicitly closed continuation must not become the wakeup key"

    resp = routes_mod.start_session_turn(
        "parent000001", "background process finished", source="process_wakeup"
    )

    assert resp == {"error": "Session not found", "_status": 404}
    assert started == []


def test_sidecar_missing_continuation_row_is_confirmed_closure(
    _stub_routes, monkeypatch, tmp_path
):
    """Greptile P2 on ffd46f779: a missing durable row is a confirmed closure.

    The profile DB is readable and no longer holds the continuation's row —
    the same confirmed deletion ``compression_seal_state`` treats as a closed
    tip. The sidecar edge must not redirect the wakeup onto it: the key is
    kept and admission refuses terminally (404).
    """
    state = pytest.importorskip("hermes_state")
    from api import profiles

    monkeypatch.syspath_prepend(str(Path(state.__file__).parent))
    db = state.SessionDB(tmp_path / "state.db")
    db.create_session("parent000001", source="webui")
    db.close()
    monkeypatch.setattr(
        profiles, "_resolve_profile_home_for_name", lambda name: str(tmp_path)
    )

    routes_mod, started = _stub_routes

    assert routes_mod.resolve_wakeup_session_id("parent000001") == "parent000001"

    resp = routes_mod.start_session_turn(
        "parent000001", "background process finished", source="process_wakeup"
    )

    assert resp == {"error": "Session not found", "_status": 404}
    assert started == []


def test_sidecar_unreadable_continuation_row_refuses_retryably(
    _stub_routes, monkeypatch, tmp_path
):
    """Greptile P2 on ffd46f779: unknown closure must fail closed, retryably.

    The durable row cannot be read on this pass. Unknown is not allowed
    (AGENTS.md), so the sidecar edge must not redirect; but it is not terminal
    either — admission refuses retryably (409
    ``compression_continuation_unconfirmed``) so the wakeup callers re-defer
    the prompt under the recorded key and arm the bounded retry drain.
    """
    state = pytest.importorskip("hermes_state")
    from api import compression_continuation as cc_mod, profiles

    monkeypatch.syspath_prepend(str(Path(state.__file__).parent))
    db = state.SessionDB(tmp_path / "state.db")
    db.create_session("parent000001", source="webui")
    db.create_session("child0000001", source="webui", parent_session_id="parent000001")
    db.close()
    monkeypatch.setattr(
        profiles, "_resolve_profile_home_for_name", lambda name: str(tmp_path)
    )

    def _boom(path):
        raise RuntimeError("state.db is locked")

    monkeypatch.setattr(cc_mod, "open_compression_reads", _boom)

    routes_mod, started = _stub_routes

    assert routes_mod.resolve_wakeup_session_id("parent000001") == "parent000001"

    resp = routes_mod.start_session_turn(
        "parent000001", "background process finished", source="process_wakeup"
    )

    assert resp == {
        "error": "compression_continuation_unconfirmed",
        "_status": 409,
        "retryable": True,
    }
    assert started == []


def test_transient_closure_read_never_promotes_an_archived_intermediate(
    _stub_routes, monkeypatch
):
    """Greptile P1 on 537d6b422: one flaky read must not become a turn on B.

    On A -> B -> C (sidecar edges only) the walk's closure read on B fails on
    this pass, so the walk stops with an UNCONFIRMED verdict. Admission used to
    re-read the same row, get a clean answer, retarget onto B and start the
    turn there — B being an archived intermediate whose own continuation C was
    never visited. The walk's verdict is now the single decision: the refusal
    is retryable, nothing starts, and the row is classified exactly once.
    """
    from api import compression_continuation as cc_mod

    routes_mod, started = _stub_routes
    _compression_chain(routes_mod, edges=2)

    classified = []

    def _flaky(_session, sid):
        classified.append(sid)
        return "unconfirmed" if len(classified) == 1 else "open"

    monkeypatch.setattr(cc_mod, "continuation_closure_state", _flaky)

    resp = routes_mod.start_session_turn(
        "chain0000", "background process finished", source="process_wakeup"
    )

    assert resp == {
        "error": "compression_continuation_unconfirmed",
        "_status": 409,
        "retryable": True,
    }, "an unknown closure fails closed but stays retryable"
    assert started == [], "an archived intermediate must never get the turn"
    assert classified == ["chain0001"], (
        "admission must not classify the edge a second time: a second read can "
        "disagree with the first and promote an unknown state into a redirect"
    )

    # The queued prompt also stays under its recorded key while the verdict is
    # unconfirmed — re-keying onto B would park it on a row that never drains.
    classified.clear()
    assert routes_mod.resolve_wakeup_session_id("chain0000") == "chain0000"


def test_verified_edge_into_a_sealed_dead_end_refuses_retryably(
    _stub_routes, monkeypatch, tmp_path
):
    """Greptile P1 on 537d6b422: a mid-lineage seal must not reopen the parent.

    A names B through the sidecar and B is itself durably sealed by
    compression while naming no resumable tip yet (the rotation write has not
    landed). The walk used to report "no edge" there, so admission kept the
    request on A and started a turn on the archived snapshot — the exact
    resurrection this admission prevents. The refusal is now carried out of the
    walk, and because the tip merely could not be confirmed it stays retryable.
    """
    state = pytest.importorskip("hermes_state")
    from api import profiles

    monkeypatch.syspath_prepend(str(Path(state.__file__).parent))
    db = state.SessionDB(tmp_path / "state.db")
    db.create_session("parent000001", source="webui")
    db.create_session("child0000001", source="webui", parent_session_id="parent000001")
    db.end_session("child0000001", "compression")
    db.close()
    monkeypatch.setattr(
        profiles, "_resolve_profile_home_for_name", lambda name: str(tmp_path)
    )

    routes_mod, started = _stub_routes
    parent = _FakeSession("parent000001", snap=True, continuation="child0000001",
                          profile="default", updated=100.0)
    sealed_child = _FakeSession("child0000001", parent="parent000001",
                                profile="default", updated=200.0)
    sessions = {parent.session_id: parent, sealed_child.session_id: sealed_child}
    routes_mod.get_session = lambda sid: sessions[sid]
    routes_mod.SESSIONS = collections.OrderedDict(sessions)
    _write_sidecar(
        tmp_path, "parent000001", profile="default",
        pre_compression_snapshot=True,
        pre_compression_continuation_session_id="child0000001",
    )
    _write_sidecar(
        tmp_path, "child0000001", profile="default", parent_session_id="parent000001"
    )

    assert routes_mod.resolve_wakeup_session_id("parent000001") == "parent000001", (
        "the archived snapshot must not be re-keyed onto the sealed row"
    )

    resp = routes_mod.start_session_turn(
        "parent000001", "background process finished", source="process_wakeup"
    )

    assert started == [], "the archived parent must not receive the turn"
    assert resp == {
        "error": "compression_continuation_unconfirmed",
        "_status": 409,
        "retryable": True,
    }


def test_verified_edge_into_a_confirmed_closed_lineage_is_terminal(
    _stub_routes, monkeypatch, tmp_path
):
    """The same dead end read CLEANLY is terminal, not retryable.

    B is durably sealed and its tip row exists but ended with an explicit
    ``session_reset``: the lineage is confirmed dead past a verified edge.
    Neither B (closed) nor A (archived snapshot) is a legal target, so
    admission refuses with the terminal 404 that lets the wakeup callers clear
    the queued state instead of re-deferring forever.
    """
    state = pytest.importorskip("hermes_state")
    from api import profiles

    monkeypatch.syspath_prepend(str(Path(state.__file__).parent))
    db = state.SessionDB(tmp_path / "state.db")
    db.create_session("parent000001", source="webui")
    db.create_session("child0000001", source="webui", parent_session_id="parent000001")
    db.create_session("tipclosed001", source="webui", parent_session_id="child0000001")
    db.end_session("child0000001", "compression")
    db.end_session("tipclosed001", "session_reset")
    db.close()
    monkeypatch.setattr(
        profiles, "_resolve_profile_home_for_name", lambda name: str(tmp_path)
    )

    routes_mod, started = _stub_routes
    parent = _FakeSession("parent000001", snap=True, continuation="child0000001",
                          profile="default", updated=100.0)
    sealed_child = _FakeSession("child0000001", parent="parent000001",
                                profile="default", updated=200.0)
    sessions = {parent.session_id: parent, sealed_child.session_id: sealed_child}
    routes_mod.get_session = lambda sid: sessions[sid]
    routes_mod.SESSIONS = collections.OrderedDict(sessions)
    _write_sidecar(
        tmp_path, "parent000001", profile="default",
        pre_compression_snapshot=True,
        pre_compression_continuation_session_id="child0000001",
    )
    _write_sidecar(
        tmp_path, "child0000001", profile="default", parent_session_id="parent000001"
    )

    assert routes_mod.resolve_wakeup_session_id("parent000001") == "parent000001"

    resp = routes_mod.start_session_turn(
        "parent000001", "background process finished", source="process_wakeup"
    )

    assert started == []
    assert resp == {"error": "Session not found", "_status": 404}


# ---------------------------------------------------------------------------
# Round 7 (greptile P2 on b8a8b7f44) — "Archived snapshots can reopen"
#
# The lineage reads are the only place that knows a snapshot is archived, and a
# read failure there is not neutral: a bare `except KeyError` let a
# json.JSONDecodeError from a partially written sidecar unwind out of the walk,
# after which the callers cleared the verdict and resumed the archived
# snapshot the wakeup was keyed to. Each test below names the door it enters
# through, and every one of them asserts that the archived parent is NOT the
# target - either nothing starts, or the recorded key is kept.
# ---------------------------------------------------------------------------


def _json_decode_error(sid: str) -> json.JSONDecodeError:
    doc = "{\"session_id\": \"" + sid + ", \""
    return json.JSONDecodeError("Expecting property name enclosed in double quotes", doc, len(doc))


def test_partially_written_continuation_sidecar_refuses_instead_of_reopening(
    _stub_routes, tmp_path
):
    """Truncated sidecar on disk: unknown ownership, not a missing edge.

    ``_persisted_session_meta_prefix`` returns None for a missing file AND for
    one that exists but cannot be parsed, so the bounded edge check answered
    "no continuation edge" for a half-written child. The walk then reported
    "no edge", and admission ran the wakeup on the archived parent. The
    existence probe separates the two: present-but-unparsable refuses
    retryably and starts nothing.
    """
    routes_mod, started = _stub_routes
    (tmp_path / "child0000001.json").write_text(
        '{"session_id": "child0000001", "parent_session_id": "parent0', encoding="utf-8"
    )

    assert routes_mod.resolve_wakeup_session_id("parent000001") == "parent000001", (
        "an unparsable child sidecar must not re-key the wakeup"
    )

    resp = routes_mod.start_session_turn(
        "parent000001", "background process finished", source="process_wakeup"
    )

    assert started == [], "the archived parent must not receive the turn"
    assert resp == {
        "error": "compression_continuation_unconfirmed",
        "_status": 409,
        "retryable": True,
    }


def test_unreadable_continuation_snapshot_refuses_instead_of_reopening(
    _stub_routes, monkeypatch
):
    """``get_session`` raising for the named continuation is a retryable unknown.

    The metadata prefix parses, so the edge is authorized; loading the node
    itself then fails (partially written body). A KeyError-only handler turned
    that into an exception escaping the walk, which admission answered by
    running the turn on the archived parent.
    """
    routes_mod, started = _stub_routes
    base = routes_mod.get_session

    def _flaky(sid):
        if sid == "child0000001":
            raise _json_decode_error(sid)
        return base(sid)

    monkeypatch.setattr(routes_mod, "get_session", _flaky)

    assert routes_mod.resolve_wakeup_session_id("parent000001") == "parent000001"

    resp = routes_mod.start_session_turn(
        "parent000001", "background process finished", source="process_wakeup"
    )

    assert started == []
    assert resp == {
        "error": "compression_continuation_unconfirmed",
        "_status": 409,
        "retryable": True,
    }


def test_unreadable_durable_tip_refuses_retryably(_stub_routes, monkeypatch, tmp_path):
    """Same failure on the durable-tip read, which used to be KeyError-only.

    The parent is archived and the durable seal names a tip whose sidecar
    cannot be parsed on this pass. A missing row is a confirmed dead end
    (terminal, covered by the neighbouring test); an unreadable row is
    transient, so the refusal must stay retryable rather than drop the prompt.
    """
    state = pytest.importorskip("hermes_state")
    from api import profiles

    monkeypatch.syspath_prepend(str(Path(state.__file__).parent))
    db = state.SessionDB(tmp_path / "state.db")
    db.create_session("parent000001", source="webui")
    db.create_session("child0000001", source="webui", parent_session_id="parent000001")
    db.create_session("tip00000001", source="webui", parent_session_id="child0000001")
    db.end_session("child0000001", "compression")
    db.close()
    monkeypatch.setattr(
        profiles, "_resolve_profile_home_for_name", lambda name: str(tmp_path)
    )

    routes_mod, started = _stub_routes
    parent = _FakeSession(
        "parent000001", snap=True, continuation="child0000001",
        profile="default", updated=100.0,
    )
    sealed_child = _FakeSession(
        "child0000001", parent="parent000001", profile="default", updated=200.0
    )
    sessions = {parent.session_id: parent, sealed_child.session_id: sealed_child}

    def _flaky(sid):
        if sid == "tip00000001":
            raise _json_decode_error(sid)
        return sessions[sid]

    monkeypatch.setattr(routes_mod, "get_session", _flaky)
    monkeypatch.setattr(
        routes_mod, "SESSIONS", collections.OrderedDict(sessions), raising=False
    )
    _write_sidecar(
        tmp_path, "parent000001", profile="default",
        pre_compression_snapshot=True,
        pre_compression_continuation_session_id="child0000001",
    )
    _write_sidecar(
        tmp_path, "child0000001", profile="default", parent_session_id="parent000001"
    )

    resp = routes_mod.start_session_turn(
        "parent000001", "background process finished", source="process_wakeup"
    )

    assert started == [], "an unreadable tip must not resume the archived parent"
    assert resp == {
        "error": "compression_continuation_unconfirmed",
        "_status": 409,
        "retryable": True,
    }


def test_unreadable_requested_sidecar_keeps_the_wakeup_key(_stub_routes, monkeypatch):
    """The resolver must not raise when the requested sidecar is half-written.

    Ownership cannot be established from an unparsable row, so the recorded
    key stays put; a raise here escaped into the wakeup delivery path.
    """
    routes_mod, started = _stub_routes

    def _flaky(sid):
        raise _json_decode_error(sid)

    monkeypatch.setattr(routes_mod, "get_session", _flaky)

    assert routes_mod.resolve_wakeup_session_id("parent000001") == "parent000001"


def test_lineage_walk_exception_on_archived_snapshot_refuses(
    _stub_routes, monkeypatch
):
    """An unexpected walk failure on an archived node is a refusal, not a pass.

    Every read on the walk is failure-classified now, so reaching the
    admission handler means an unforeseen defect. Clearing the verdict there
    was the reopen; the handler checks the node's own markers instead - no
    second read of a lineage edge, which is what the previous round forbade.
    """
    routes_mod, started = _stub_routes

    def _boom(_session):
        raise RuntimeError("unexpected walk defect")

    monkeypatch.setattr(routes_mod, "_verified_wakeup_continuation_session", _boom)

    resp = routes_mod.start_session_turn(
        "parent000001", "background process finished", source="process_wakeup"
    )

    assert started == []
    assert resp == {
        "error": "compression_continuation_unconfirmed",
        "_status": 409,
        "retryable": True,
    }


def test_lineage_walk_exception_on_live_session_still_runs(_stub_routes, monkeypatch):
    """Control: a walk defect must not deny a healthy live turn.

    The refusal leg keys off sealing/snapshot authority on the node the
    request is about. A plain live session carries neither, so it keeps
    running exactly as before - the hardening cannot turn unrelated walk bugs
    into blanket 409s.
    """
    routes_mod, started = _stub_routes

    def _boom(_session):
        raise RuntimeError("unexpected walk defect")

    monkeypatch.setattr(routes_mod, "_verified_wakeup_continuation_session", _boom)

    resp = routes_mod.start_session_turn(
        "live00000001", "background process finished", source="process_wakeup"
    )

    assert resp["_status"] == 200
    assert started == [("live00000001", "process_wakeup")]
