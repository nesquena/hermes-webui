"""#8797 follow-up: a process-local, bounded share fence.

#8797 moved the snapshot build out of the per-session share lock, so a slow
build no longer starves a revoke of the same session. That opened the
ordering hole this file closes: two publishes of one conversation can be in
flight at the same time, and they can finish in the wrong order. The older,
slower build must never replace the newer published snapshot, and a revoke
must invalidate every build that was already in flight when it ran.

The fence is process-local and bounded. It is a single monotonic counter --
O(1) state with the process lifetime, no per-conversation registry to prune and no
per-conversation floor map -- plus the generation each snapshot carries. A build
reserves its generation before the slow work starts, so a build that started
later always carries a larger value and wins the writer's comparison whichever
order the two reach the publish step in.

This file pins both the ordering guarantees and the fence's lifetime:

  * an older build never replaces a newer published snapshot,
  * a revoke invalidates an in-flight build,
  * a genuinely new share requested after a revocation still works,
  * a restart seeds the fence above the stored snapshot, so no stale value is
    reused,
  * a teardown invalidates the in-flight build and a rebuilt conversation
    shares above the value the teardown reached,
  * the fence's state is O(1), not a growing registry.

The barrier pauses the snapshot work deterministically (events, no sleep), so
the interleaving is carried by the test, not by timing.
"""

from __future__ import annotations

import json

import pytest

from tests.test_issue8797_share_lock_scope import (  # noqa: F401
    _FakeHandler,
    _make_session,
    _post,
    _run_concurrently,
    _sidecar,
    _SnapshotBarrier,
    _wait_for,
    isolated_state,
)


def _snapshot_generation(token: str) -> int:
    """The generation recorded in the published snapshot under ``token``."""
    import api.shares as shares

    path = shares._share_path(token)
    payload = json.loads(path.read_text(encoding="utf-8"))
    return int(payload.get("share_generation") or 0)


def _load_session(sid: str):
    """The session as the share handler sees it."""
    from api.models import Session

    session = Session.load(sid)
    assert session is not None, sid
    return session


# ── The writer's own ordering guard ─────────────────────────────────────────


@pytest.mark.usefixtures("isolated_state")
def test_the_snapshot_writer_refuses_to_replace_a_newer_snapshot(monkeypatch):
    """The snapshot writer itself refuses to replace a newer snapshot.

    The route re-reads the stored generation before it publishes, so the
    writer's own comparison is the second line of defence: a snapshot that
    already carries a NEWER generation is never overwritten by one built
    under an older one. This is the layer that makes the publish monotonic
    even for a caller that does not check the generation itself.
    """
    import api.shares as shares

    sid = _make_session()
    snapshot = shares.build_share_snapshot(_load_session(sid))

    # The newer snapshot is published first.
    newer = dict(snapshot)
    newer["share_generation"] = 5
    meta = shares.write_share_snapshot(newer, token="tok-gen", source_session_id=sid)
    assert meta["share_generation"] == 5
    assert _snapshot_generation("tok-gen") == 5

    # An older build must not replace it.
    older = dict(snapshot)
    older["share_generation"] = 3
    with pytest.raises(shares.ShareSnapshotSuperseded):
        shares.write_share_snapshot(older, token="tok-gen", source_session_id=sid)

    # The newer snapshot is still the live one.
    assert _snapshot_generation("tok-gen") == 5

    # A build under the SAME generation may replace it (a refresh).
    same = dict(snapshot)
    same["share_generation"] = 5
    meta = shares.write_share_snapshot(same, token="tok-gen", source_session_id=sid)
    assert meta["share_generation"] == 5
    assert _snapshot_generation("tok-gen") == 5

    # A newer build may replace it too.
    freshest = dict(snapshot)
    freshest["share_generation"] = 6
    meta = shares.write_share_snapshot(freshest, token="tok-gen", source_session_id=sid)
    assert meta["share_generation"] == 6
    assert _snapshot_generation("tok-gen") == 6


@pytest.mark.usefixtures("isolated_state")
def test_a_snapshot_without_a_generation_does_not_block_a_first_publish(monkeypatch):
    """A snapshot written before the generation existed reads as generation 0.

    It must not block the first generationized publish, and it must not let
    an old build win against a newer one either.
    """
    import api.shares as shares

    sid = _make_session()
    snapshot = shares.build_share_snapshot(_load_session(sid))

    # A snapshot from before the generation existed.
    legacy = dict(snapshot)
    legacy.pop("share_generation", None)
    meta = shares.write_share_snapshot(legacy, token="tok-legacy", source_session_id=sid)
    assert meta["share_generation"] == 0

    # The first generationized publish may replace it.
    first = dict(snapshot)
    first["share_generation"] = 1
    meta = shares.write_share_snapshot(first, token="tok-legacy", source_session_id=sid)
    assert meta["share_generation"] == 1
    assert _snapshot_generation("tok-legacy") == 1

    # And a build under an older generation still loses against it.
    older = dict(snapshot)
    older["share_generation"] = 0
    with pytest.raises(shares.ShareSnapshotSuperseded):
        shares.write_share_snapshot(older, token="tok-legacy", source_session_id=sid)


# ── Revocation wins against an in-flight create ─────────────────────────────


@pytest.mark.usefixtures("isolated_state")
def test_a_revoke_wins_against_an_in_flight_create(monkeypatch):
    """A revoke invalidates a build that was already in flight.

    The build is paused inside its snapshot work. The revoke runs while it
    waits, takes the link down and bumps the snapshot's generation. When the
    build resumes it must not resurrect the revoked link.
    """
    from api.shares import load_share

    sid = _make_session()
    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    published_token = payload["share"]["token"]

    barrier = _SnapshotBarrier()
    barrier.install(monkeypatch)

    create_thread, create_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": sid}
    )
    assert barrier.entered.wait(10), "the create never reached the snapshot build"

    revoke_thread, revoke_box = _run_concurrently(
        _post, "/api/share/revoke", {"session_id": sid}
    )
    _wait_for(revoke_thread)
    assert "error" not in revoke_box, revoke_box.get("error")
    status, payload = revoke_box["result"]
    assert status == 200, payload
    assert load_share(published_token) is None

    barrier.resume.set()
    _wait_for(create_thread)
    assert "error" not in create_box, create_box.get("error")
    create_status, create_payload = create_box["result"]

    # The in-flight build lost: it was refused, and no link it could name is
    # readable.
    assert create_status == 409, create_payload
    token = create_payload.get("share", {}).get("token", "")
    assert not token, create_payload
    assert load_share(token) is None


# ── The fence's lifetime ────────────────────────────────────────────────────


@pytest.mark.usefixtures("isolated_state")
def test_a_restart_seeds_the_fence_above_the_stored_snapshot(monkeypatch):
    """A restart must not hand a build a value the stored snapshot already used.

    The fence counter is process-local and starts at zero in a fresh process.
    The first reservation reads the generation the stored snapshot carries and
    starts above it, so the new process can always replace the old snapshot
    and never reuses a value that is already on disk.
    """
    import api.shares as shares

    sid = _make_session()
    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    token = payload["share"]["token"]
    first_generation = _snapshot_generation(token)
    assert first_generation > 0

    # A restart: the process-local counter is gone; the stored snapshot is not.
    monkeypatch.setattr(shares, "_SHARE_FENCE_VALUE", 0)

    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    second_generation = _snapshot_generation(payload["share"]["token"])
    assert second_generation > first_generation, (
        f"the restarted fence reused a value at or below the stored snapshot: "
        f"{second_generation} <= {first_generation}"
    )


@pytest.mark.usefixtures("isolated_state")
def test_a_teardown_invalidates_an_in_flight_build_and_a_new_share_works(monkeypatch):
    """A teardown invalidates an in-flight build; a rebuilt conversation shares.

    The build reserves its generation before the teardown runs. The teardown's
    revoke bumps the snapshot's generation, so the build is stale when it
    reaches the publish step. A conversation rebuilt under the same id starts
    above the generation the teardown reached.
    """
    from api.shares import load_share, revoke_share_owned_by
    import api.models as models

    sid = _make_session(title="ORIGINAL TITLE")
    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    first_token = payload["share"]["token"]
    first_generation = _snapshot_generation(first_token)

    barrier = _SnapshotBarrier()
    barrier.install(monkeypatch)

    # A build is paused inside its snapshot work.
    create_thread, create_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": sid}
    )
    assert barrier.entered.wait(10), "the create never reached the snapshot build"

    # The conversation is torn down while the build waits: the sidecar is
    # removed and the published snapshot is revoked (its tombstone stays).
    (models.SESSION_DIR / f"{sid}.json").unlink(missing_ok=True)
    assert revoke_share_owned_by(first_token, sid) is True
    assert load_share(first_token) is None

    barrier.resume.set()
    _wait_for(create_thread)
    assert "error" not in create_box, create_box.get("error")
    stale_status, stale_payload = create_box["result"]

    # The in-flight build lost: it was refused, and it did not mint a link.
    assert stale_status == 409, stale_payload
    assert not (stale_payload.get("share") or {}).get("token"), stale_payload

    # A conversation rebuilt under the same id can still share, above the
    # generation the teardown reached.
    _make_session(sid=sid, title="REBUILT")
    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    rebuilt_token = payload["share"]["token"]
    assert load_share(rebuilt_token) is not None
    assert _snapshot_generation(rebuilt_token) > first_generation


@pytest.mark.usefixtures("isolated_state")
def test_the_fence_state_is_bounded(monkeypatch):
    """The fence is O(1) state, not a registry that grows per conversation.

    The maintainer's constraint: process-local state must have a bounded
    lifetime. A single monotonic integer plus its lock has that by
    construction; a used-value set or a per-conversation floor map would not.
    """
    import api.shares as shares

    original = shares._SHARE_FENCE_VALUE
    monkeypatch.setattr(shares, "_SHARE_FENCE_VALUE", original)

    assert isinstance(shares._SHARE_FENCE_VALUE, int)
    for name in (
        "_SHARE_GENERATIONS_USED",
        "_SHARE_GENERATIONS_LOCK",
        "_SHARE_GENERATION_SEQUENCE",
        "_SHARE_GENERATION_REACHED",
    ):
        assert not hasattr(shares, name), f"the fence grew a registry: {name}"

    # Reserving for many conversations does not grow any container: the state
    # stays one integer.
    for index in range(1000):
        shares.reserve_share_generation(index % 7)
    assert isinstance(shares._SHARE_FENCE_VALUE, int)
    assert shares._SHARE_FENCE_VALUE > original


@pytest.mark.usefixtures("isolated_state")
def test_two_conversations_do_not_share_a_fence(monkeypatch):
    """One conversation's publish never makes another's build stale.

    The counter is process-wide, but the comparison is per snapshot: a build's
    fence is the generation stored under its own conversation's token, so a
    publish of a different conversation does not invalidate it.
    """
    from api.shares import load_share
    import api.routes as routes
    import threading

    first = _make_session(title="FIRST")
    second = _make_session(title="SECOND")

    # A barrier that pauses only the FIRST build (the second conversation's).
    entered = threading.Event()
    resume = threading.Event()
    calls = {"n": 0}
    original = routes.build_share_snapshot

    def build(session):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            assert resume.wait(30), "the build barrier was never released"
        return original(session)

    monkeypatch.setattr(routes, "build_share_snapshot", build)

    # The SECOND conversation's build is paused.
    build_thread, build_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": second}
    )
    assert entered.wait(10), "the second create never reached the snapshot build"

    # The FIRST conversation publishes while the other build waits. Its own
    # build is not paused, so this call runs to completion.
    status, payload = _post("/api/share/create", {"session_id": first})
    assert status == 200, payload
    first_token = payload["share"]["token"]

    resume.set()
    _wait_for(build_thread)
    assert "error" not in build_box, build_box.get("error")
    status, payload = build_box["result"]

    # The second build is unaffected: it publishes its own snapshot.
    assert status == 200, payload
    second_token = payload["share"]["token"]
    live = load_share(second_token)
    assert live is not None
    assert live["title"] == "SECOND"
    assert load_share(first_token) is not None


@pytest.mark.usefixtures("isolated_state")
def test_a_new_share_after_a_revocation_is_still_permitted(monkeypatch):
    """The contract keeps a genuinely new share after a revocation working.

    A revoke invalidates the builds that were in flight when it ran. It does
    not close the conversation: a share requested afterwards is a new publish
    under a new generation, and it is served.
    """
    from api.shares import load_share

    sid = _make_session()
    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    first_token = payload["share"]["token"]
    first_generation = _snapshot_generation(first_token)

    status, payload = _post("/api/share/revoke", {"session_id": sid})
    assert status == 200, payload
    assert load_share(first_token) is None

    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    second_token = payload["share"]["token"]
    second_generation = _snapshot_generation(second_token)

    assert second_generation > first_generation, (
        f"the re-share kept the generation {second_generation}, "
        f"the first one was {first_generation}"
    )
    assert load_share(second_token) is not None
