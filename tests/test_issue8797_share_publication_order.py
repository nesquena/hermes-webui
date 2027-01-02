"""#8797 follow-up: the publication order fence, proved by a real interleaving.

The generation fence only matters when two publishes of ONE conversation are
in flight at the same time and finish in the WRONG order: the older, slower
build must never replace the newer published snapshot.

A test that runs the two creates SEQUENTIALLY cannot prove that: the older
build is already finished when the newer one starts, so there is no ordering
hazard at all. The interleaving here is real:

    create A starts, takes its generation, and pauses inside its build;
    create B starts LATER, builds and publishes, advancing the generation;
    create A resumes and reaches its publish step carrying the OLD generation.

A must lose: it must not replace B's snapshot, and it must not answer with a
link it did not publish.

The barrier carries the interleaving (events, no sleep), so the test does not
depend on timing.
"""

from __future__ import annotations

import json
import threading

import pytest

from tests.test_issue8797_share_lock_scope import (
    _make_session,
    _post,
    _run_concurrently,
    _SnapshotBarrier,
    _wait_for,
    isolated_state as _share_isolated_state,  # noqa: F401
)


@pytest.fixture
def isolated_state(_share_isolated_state):  # noqa: F811
    """Re-export the share isolation fixture for this module."""
    yield _share_isolated_state


def _snapshot_payload(token: str) -> dict:
    """The stored snapshot under ``token``."""
    import api.shares as shares

    return json.loads(shares._share_path(token).read_text(encoding="utf-8"))


def test_the_older_build_does_not_replace_the_newer_published_snapshot(
    isolated_state, monkeypatch
):
    """The reported hole, with the real interleaving.

    A is paused inside its build. B publishes while A waits. When A resumes it
    reaches the publish step with the generation it read BEFORE its build, and
    that generation is stale: A must lose.
    """
    import api.routes as routes
    from api.shares import load_share

    sid = _make_session(title="ORIGINAL TITLE")

    # A barrier that pauses only the FIRST build (the old one).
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

    # A: the OLD build, paused inside its build.
    a_thread, a_box = _run_concurrently(_post, "/api/share/create", {"session_id": sid})
    assert entered.wait(10), "the older create never reached the snapshot build"

    # B: the NEWER publish, which runs to completion while A waits.
    b_status, b_payload = _post("/api/share/create", {"session_id": sid})
    assert b_status == 200, b_payload
    b_token = b_payload["share"]["token"]
    b_snapshot = _snapshot_payload(b_token)
    b_generation = int(b_snapshot.get("share_generation") or 0)
    assert b_generation > 0, (
        "the published snapshot carries no usable generation, so the fence "
        "cannot be compared against it"
    )

    # A resumes and reaches its publish step.
    resume.set()
    _wait_for(a_thread)
    assert "error" not in a_box, a_box.get("error")
    a_status, a_payload = a_box["result"]

    # A lost: it did not publish, so it must not answer with a link.
    assert a_status == 409, a_payload
    assert not (a_payload.get("share") or {}).get("token"), a_payload

    # And B's snapshot is untouched: same generation, same content.
    after = _snapshot_payload(b_token)
    assert int(after.get("share_generation") or 0) == b_generation, (
        f"the older build replaced the newer snapshot: "
        f"{after.get('share_generation')} != {b_generation}"
    )
    assert after.get("title") == b_snapshot.get("title")
    live = load_share(b_token)
    assert live is not None
    assert live["title"] == "ORIGINAL TITLE"


def test_the_generation_of_the_published_snapshot_rises_with_every_publish(
    isolated_state, monkeypatch
):
    """The snapshot's own generation must be a real, rising value.

    The snapshot carries the generation it was published under. If that value
    were always the same (or zero), the monotonic comparison in the snapshot
    writer would never fire and the ordering fence would rest on one check
    alone instead of the two the contract asks for.
    """
    sid = _make_session()

    seen = []
    for _ in range(3):
        status, payload = _post("/api/share/create", {"session_id": sid})
        assert status == 200, payload
        token = payload["share"]["token"]
        seen.append(int(_snapshot_payload(token).get("share_generation") or 0))

    assert seen[0] > 0, f"the published snapshot carries no generation: {seen}"
    assert seen[1] > seen[0], f"the generation did not rise: {seen}"
    assert seen[2] > seen[1], f"the generation did not rise: {seen}"


def test_a_revoke_invalidates_an_in_flight_build_and_a_new_share_still_works(
    isolated_state, monkeypatch
):
    """Revocation beats an in-flight create; a share asked for afterwards works.

    This is the contract in one test: the revoke wins against a build that was
    already in flight, and the conversation is not closed -- a genuinely new
    share requested after the revocation is published and served.

    The revoke takes down a LIVE link here (published first), which is what a
    revoke means: it is not a no-op fence that also cancels a conversation's
    first share.
    """
    from api.shares import load_share

    sid = _make_session(title="ORIGINAL TITLE")

    # Publish once, so the revoke below has a live link to take down.
    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    published_token = payload["share"]["token"]

    barrier = _SnapshotBarrier()
    barrier.install(monkeypatch)

    create_thread, create_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": sid}
    )
    assert barrier.entered.wait(10), "the create never reached the snapshot build"

    # The revoke runs while the build waits.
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
    stale_status, stale_payload = create_box["result"]

    # The in-flight build lost: it was refused and published nothing.
    assert stale_status == 409, stale_payload
    assert not (stale_payload.get("share") or {}).get("token"), stale_payload

    # A genuinely new share requested AFTER the revocation is permitted.
    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    token = payload["share"]["token"]
    assert load_share(token) is not None
    assert load_share(token)["title"] == "ORIGINAL TITLE"
