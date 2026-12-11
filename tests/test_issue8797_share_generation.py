"""#8797 follow-up: a process-local, bounded share fence.

#8797 moved the snapshot build out of the per-session share lock, so a slow
build no longer starves a revoke of the same session. That opened the
ordering hole this file closes: two publishes of one conversation can be in
flight at the same time, and they can finish in the wrong order. The older,
slower build must never replace the newer published snapshot, and a revoke
must invalidate every build that was already in flight when it ran.

The fence is process-local and bounded. It is a monotonic counter plus one
short-lived ticket per in-flight build -- no historical registry to prune and
no per-conversation floor map -- alongside the generation each snapshot carries. A
build reserves its generation and registers its ticket before the slow work
starts, so a build that started later always carries a larger value and wins
the writer's comparison whichever order the two reach the publish step in. A
successful revoke cancels the conversation's active tickets, which covers
builds that began without a live token as well as live-link refreshes.

This file pins both the ordering guarantees and the fence's lifetime:

  * an older build never replaces a newer published snapshot,
  * a revoke invalidates an in-flight build,
  * a genuinely new share requested after a revocation still works,
  * a restart seeds the fence above the stored snapshot, so no stale value is
    reused,
  * a teardown invalidates the in-flight build and a rebuilt conversation
    shares above the value the teardown reached,
  * the fence's state is bounded by the builds currently in flight, and every
    ticket is unregistered when its request exits.

The barrier pauses the snapshot work deterministically (events, no sleep), so
the interleaving is carried by the test, not by timing.
"""

from __future__ import annotations

import json
import uuid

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


def _live_share_tokens() -> list[str]:
    """Every currently readable token in the isolated share store."""
    import api.shares as shares

    if not shares.SHARES_DIR.exists():
        return []
    live = []
    for path in shares.SHARES_DIR.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        token = str((payload or {}).get("token") or path.stem)
        if shares.load_share(token) is not None:
            live.append(token)
    return sorted(live)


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


# ── A revoke covers builds that began without a live link ──────────────────


@pytest.mark.usefixtures("isolated_state")
@pytest.mark.parametrize("starting_state", ["never-shared", "shared-then-revoked"])
def test_a_revoke_invalidates_an_in_flight_build_that_began_without_a_live_link(
    monkeypatch, starting_state
):
    """Publish → revoke must also cancel an older build that started tokenless.

    The first build begins while the conversation has no live link. A second
    create publishes while the first is paused, and that live link is then
    revoked. The old build must not mint a fresh link after the revocation.
    """
    from api.shares import load_share
    import api.shares as shares

    sid = _make_session(title="TOKENLESS BUILD")
    if starting_state == "shared-then-revoked":
        status, payload = _post("/api/share/create", {"session_id": sid})
        assert status == 200, payload
        old_token = payload["share"]["token"]
        status, payload = _post("/api/share/revoke", {"session_id": sid})
        assert status == 200, payload
        assert load_share(old_token) is None
    assert _live_share_tokens() == []

    barrier = _SnapshotBarrier(only_first=True)
    barrier.install(monkeypatch)

    old_thread, old_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": sid}
    )
    assert barrier.entered.wait(10), "the tokenless create never reached its build"

    # A later create publishes the link that the revoke below takes down.
    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    published_token = payload["share"]["token"]
    assert load_share(published_token) is not None

    status, payload = _post("/api/share/revoke", {"session_id": sid})
    assert status == 200, payload
    assert load_share(published_token) is None
    assert _live_share_tokens() == []

    # The old build resumes after the successful revoke. It must be refused,
    # and it must not leave a fresh readable link behind.
    paths_before_resume = set(shares.SHARES_DIR.glob("*.json"))
    barrier.resume.set()
    _wait_for(old_thread)
    assert "error" not in old_box, old_box.get("error")
    old_status, old_payload = old_box["result"]
    assert old_status == 409, old_payload
    assert not (old_payload.get("share") or {}).get("token"), old_payload
    assert _live_share_tokens() == []
    paths_after_resume = set(shares.SHARES_DIR.glob("*.json"))
    assert paths_after_resume == paths_before_resume

    # Control: a share requested after the revoke is genuinely new and works.
    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    new_token = payload["share"]["token"]
    assert new_token != published_token
    assert load_share(new_token) is not None
    assert _live_share_tokens() == [new_token]


@pytest.mark.usefixtures("isolated_state")
def test_a_revoke_does_not_invalidate_another_conversations_in_flight_build(monkeypatch):
    """The cancellation is scoped to the conversation whose link was revoked."""
    from api.shares import load_share

    revoked_sid = _make_session(title="REVOKED")
    building_sid = _make_session(title="STILL BUILDING")
    barrier = _SnapshotBarrier(only_first=True)
    barrier.install(monkeypatch)

    build_thread, build_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": building_sid}
    )
    assert barrier.entered.wait(10), "the independent create never reached its build"

    status, payload = _post("/api/share/create", {"session_id": revoked_sid})
    assert status == 200, payload
    revoked_token = payload["share"]["token"]
    status, payload = _post("/api/share/revoke", {"session_id": revoked_sid})
    assert status == 200, payload
    assert load_share(revoked_token) is None

    barrier.resume.set()
    _wait_for(build_thread)
    assert "error" not in build_box, build_box.get("error")
    status, payload = build_box["result"]
    assert status == 200, payload
    assert load_share(payload["share"]["token"]) is not None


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
    """The fence is bounded by active builds, not by conversation history.

    The counter is process-wide, while tickets exist only from build start to
    request exit. Completed, refused and cancelled builds all unregister, so
    the per-conversation container cannot become a never-pruned registry.
    """
    import api.shares as shares

    original = shares._SHARE_FENCE_VALUE
    monkeypatch.setattr(shares, "_SHARE_FENCE_VALUE", original)
    assert shares._SHARE_BUILDS == {}

    assert isinstance(shares._SHARE_FENCE_VALUE, int)
    for name in (
        "_SHARE_GENERATIONS_USED",
        "_SHARE_GENERATIONS_LOCK",
        "_SHARE_GENERATION_SEQUENCE",
        "_SHARE_GENERATION_REACHED",
    ):
        assert not hasattr(shares, name), f"the fence grew a historical registry: {name}"

    for index in range(1000):
        build = shares.begin_share_build(f"bounded-{index}")
        assert shares.share_build_is_current(build)
        shares.end_share_build(build)
    assert shares._SHARE_BUILDS == {}

    # Cancellation does not itself retain history: the ticket stays only until
    # its owning request exits, then its conversation entry is removed.
    build = shares.begin_share_build("cancelled")
    shares.invalidate_share_builds("cancelled")
    assert not shares.share_build_is_current(build)
    assert "cancelled" in shares._SHARE_BUILDS
    shares.end_share_build(build)
    assert shares._SHARE_BUILDS == {}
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


# ── A revoke covers the whole logical conversation, not one session id ──────


def _make_chain_child(
    parent_sid: str, *, title: str = "CONTINUATION", token: str | None = None
) -> str:
    """A continuation of ``parent_sid``: one logical conversation, its own id.

    Compression continues a conversation under a NEW session id that names the
    section it continued (``parent_session_id``, not a fork), inheriting the
    parent's share link. This builds exactly that relationship.
    """
    from api.models import Session

    sid = _make_session(title=title)
    child = Session.load(sid)
    assert child is not None
    child.parent_session_id = parent_sid
    child.session_source = "compression"
    if token:
        child.share_token = token
    child.save(touch_updated_at=False)
    return sid


@pytest.mark.usefixtures("isolated_state")
def test_a_revoke_issued_by_the_parent_invalidates_the_continuations_in_flight_build(
    monkeypatch,
):
    """The parent section revokes while the continuation's build is in flight.

    Builds are keyed by the session id that issued the request, not by the
    share link. The continuation's build began tokenless (it had not published
    a link of its own), so only the ticket registry can reach it: a revoke on
    the parent must cancel it because both ids are one logical conversation.
    """
    from api.shares import load_share

    parent_sid = _make_session(title="PARENT")
    status, payload = _post("/api/share/create", {"session_id": parent_sid})
    assert status == 200, payload
    parent_token = payload["share"]["token"]
    assert load_share(parent_token) is not None

    child_sid = _make_chain_child(parent_sid)

    barrier = _SnapshotBarrier(only_first=True)
    barrier.install(monkeypatch)

    build_thread, build_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": child_sid}
    )
    assert barrier.entered.wait(10), "the continuation build never started"

    try:
        status, payload = _post("/api/share/revoke", {"session_id": parent_sid})
        assert status == 200, payload
        assert load_share(parent_token) is None

        paths_before_resume = _share_store_snapshot()
    finally:
        barrier.resume.set()
    _wait_for(build_thread)
    assert "error" not in build_box, build_box.get("error")
    child_status, child_payload = build_box["result"]

    # The in-flight build of the same logical conversation lost: it was refused
    # and it did not mint a link. The revoked link stays down.
    assert child_status == 409, child_payload
    assert not (child_payload.get("share") or {}).get("token"), child_payload
    assert load_share(parent_token) is None
    assert _live_share_tokens() == []
    assert _share_store_snapshot() == paths_before_resume

    # Control: a share requested after the revoke is genuinely new and works.
    status, payload = _post("/api/share/create", {"session_id": child_sid})
    assert status == 200, payload
    new_token = payload["share"]["token"]
    assert new_token != parent_token
    assert load_share(new_token) is not None
    assert _live_share_tokens() == [new_token]


@pytest.mark.usefixtures("isolated_state")
def test_a_revoke_issued_by_the_continuation_invalidates_the_parents_in_flight_build(
    monkeypatch,
):
    """The continuation section revokes while the parent's build is in flight.

    Symmetric to the parent-revokes case, and pure ticket scope: the parent has
    no live link of its own, so its build began tokenless and the stored
    generation cannot catch it. The link in play was published by the
    continuation, which is the section revoking. Only cancelling the tickets of
    the whole logical conversation can invalidate that build.
    """
    from api.shares import load_share

    parent_sid = _make_session(title="PARENT")
    # The continuation publishes the link; the parent stays tokenless.
    child_sid = _make_chain_child(parent_sid)
    status, payload = _post("/api/share/create", {"session_id": child_sid})
    assert status == 200, payload
    live_token = payload["share"]["token"]
    assert load_share(live_token) is not None
    assert _sidecar(parent_sid).get("share_token") is None

    barrier = _SnapshotBarrier(only_first=True)
    barrier.install(monkeypatch)

    # The parent's own build runs tokenless, paused inside its snapshot work.
    build_thread, build_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": parent_sid}
    )
    assert barrier.entered.wait(10), "the parent build never started"

    try:
        status, payload = _post("/api/share/revoke", {"session_id": child_sid})
        assert status == 200, payload
        assert load_share(live_token) is None, "the revoked link stayed readable"
    finally:
        barrier.resume.set()
    _wait_for(build_thread)
    assert "error" not in build_box, build_box.get("error")
    parent_status, parent_payload = build_box["result"]

    # The tokenless build of the same logical conversation lost: no link minted,
    # and the revoked link stays unavailable.
    assert parent_status == 409, parent_payload
    assert not (parent_payload.get("share") or {}).get("token"), parent_payload
    assert load_share(live_token) is None
    assert _live_share_tokens() == []


def _share_store_snapshot() -> dict[str, str]:
    """The bytes of every stored snapshot, so a refused build can prove no write."""
    return {
        path.name: path.read_text(encoding="utf-8")
        for path in _shares_dir().glob("*.json")
    }


@pytest.mark.usefixtures("isolated_state")
def test_a_revoke_does_not_reach_a_fork_that_names_the_revoked_session(monkeypatch):
    """A fork names its source but is a separate conversation with its own link.

    The logical-conversation walk follows compression links only. A branch
    (``session_source == "fork"``) records the source it came from, yet it must
    keep its own share lifecycle: a revoke of the source must not invalidate a
    build the fork already had in flight.
    """
    from api.models import Session
    from api.shares import load_share

    source_sid = _make_session(title="SOURCE")
    status, payload = _post("/api/share/create", {"session_id": source_sid})
    assert status == 200, payload
    source_token = payload["share"]["token"]
    assert load_share(source_token) is not None

    fork_sid = _make_session(title="FORK")
    fork = Session.load(fork_sid)
    assert fork is not None
    fork.parent_session_id = source_sid
    fork.session_source = "fork"
    fork.save(touch_updated_at=False)

    barrier = _SnapshotBarrier(only_first=True)
    barrier.install(monkeypatch)

    build_thread, build_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": fork_sid}
    )
    assert barrier.entered.wait(10), "the fork build never started"

    try:
        status, payload = _post("/api/share/revoke", {"session_id": source_sid})
        assert status == 200, payload
        assert load_share(source_token) is None
    finally:
        barrier.resume.set()
    _wait_for(build_thread)
    assert "error" not in build_box, build_box.get("error")
    fork_status, fork_payload = build_box["result"]

    # The fork's build is its own conversation's build: it still publishes.
    assert fork_status == 200, fork_payload
    fork_token = fork_payload["share"]["token"]
    assert load_share(fork_token) is not None
    assert fork_token != source_token
    assert load_share(source_token) is None


def test_the_logical_conversation_walk_is_bounded(monkeypatch):
    """The lineage walk stops at its bound and cannot loop on a cycle."""
    import api.shares as shares

    assert shares.logical_conversation_root("no-such-session") == "no-such-session"
    assert shares.logical_conversation_root("") == ""

    # A self-naming record cannot loop the upward walk.
    sid = _make_session(title="SELF PARENT")
    from api.models import Session

    session = Session.load(sid)
    assert session is not None
    session.parent_session_id = sid
    session.session_source = "compression"
    session.save(touch_updated_at=False)
    assert shares.logical_conversation_root(sid) == sid

    # A chain longer than the bound stops inside it instead of walking forever.
    previous = sid
    for index in range(shares._LOGICAL_CONVERSATION_MAX_MEMBERS + 6):
        link = f"s_8797_chain_{index}_{uuid.uuid4().hex[:6]}"
        record = Session(session_id=link, title="chain link")
        record.messages = [{"role": "user", "content": "x"}]
        record.parent_session_id = previous
        record.session_source = "compression"
        record.save(touch_updated_at=False)
        previous = link

    root = shares.logical_conversation_root(previous)
    assert root != previous, "the walk never left the requested section"
    assert root.startswith("s_8797_") or root == sid


def _shares_dir():
    import api.shares as shares

    return shares.SHARES_DIR
