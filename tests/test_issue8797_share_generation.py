"""#8797 follow-up: a share publish is monotonic per conversation.

#8797 moved the snapshot build out of the per-session share lock, so a slow
build no longer starves a revoke of the same session. That opened the
ordering hole this file closes: two publishes of one conversation can be in
flight at the same time, and they can finish in the wrong order. The older,
slower build must never replace the newer published snapshot, and a revoke
must invalidate every build that was already in flight when it ran.

The fence is a per-conversation share generation. It is durable (it lives in
the session's sidecar), it only ever moves forward, and it is never reused:
a build that read an older generation is refused at its publish step.

The barrier here pauses the snapshot work deterministically (events, no
sleep), so the interleaving is carried by the test, not by timing.

Controls keep the #8797 and #8255 guarantees in view:
  * a revoke is still not blocked by a slow snapshot build,
  * a revoked token is never reused,
  * two concurrent creates of one session still agree on a single token,
  * a genuinely new share requested after a revocation is still permitted.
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
    isolated_state,  # registered as a fixture for this module
)


def _snapshot_generation(token: str) -> int:
    """The generation recorded in the published snapshot under ``token``."""
    import api.shares as shares

    path = shares._share_path(token)
    payload = json.loads(path.read_text(encoding="utf-8"))
    return int(payload.get("share_generation") or 0)


def _session_generation(sid: str) -> int:
    """The generation recorded in the session's sidecar."""
    from api.models import _persisted_share_generation
    import api.models as models

    return _persisted_share_generation(models.SESSION_DIR / f"{sid}.json")


def _load_session(sid: str):
    """The session as the share handler sees it."""
    from api.models import Session

    session = Session.load(sid)
    assert session is not None, sid
    return session


# ── Publication is monotonic per conversation ───────────────────────────────


@pytest.mark.usefixtures("isolated_state")
def test_a_stale_build_is_refused_after_a_newer_publish(monkeypatch):
    """A build that read an old generation cannot publish at all.

    The build reads the generation before its slow work, so a publish that
    lands in between makes the build stale. The stale build must be refused
    instead of replacing the newer snapshot.
    """
    from api.shares import load_share

    sid = _make_session()
    barrier = _SnapshotBarrier()
    barrier.install(monkeypatch)

    create_thread, create_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": sid}
    )
    assert barrier.entered.wait(10), "the create never reached the snapshot build"

    # The build is paused. The conversation's generation moves on (a revoke
    # does that), so the paused build is stale by the time it resumes.
    from api.routes import _advance_share_generation

    _advance_share_generation(sid)

    barrier.resume.set()
    _wait_for(create_thread)
    assert "error" not in create_box, create_box.get("error")
    status, payload = create_box["result"]
    assert status == 409, payload
    assert "newer share" in str(payload.get("error", "")).lower(), payload
    # Nothing was published by the stale build.
    assert load_share(payload.get("share", {}).get("token", "")) is None


# ── Revocation wins against an in-flight create ─────────────────────────────


@pytest.mark.usefixtures("isolated_state")
def test_a_revoke_wins_against_an_in_flight_create(monkeypatch):
    """A revoke invalidates a build that was already in flight.

    The build is paused inside its snapshot work. The revoke runs while it
    waits, takes the link down and advances the generation. When the build
    resumes it must not resurrect the revoked link.
    """
    from api.shares import load_share

    sid = _make_session()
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


# ── The generation's lifetime ───────────────────────────────────────────────


@pytest.mark.usefixtures("isolated_state")
def test_the_snapshot_writer_refuses_to_replace_a_newer_snapshot(monkeypatch):
    """The snapshot writer itself refuses to replace a newer snapshot.

    The route checks the conversation's generation before it publishes, so the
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


@pytest.mark.usefixtures("isolated_state")
def test_the_generation_only_moves_forward(monkeypatch):
    """A publish and a revoke both advance the generation, never back."""
    from api.routes import _advance_share_generation, _share_generation_for_session

    sid = _make_session()
    before = _share_generation_for_session(sid)
    after = _advance_share_generation(sid)
    assert after > before, (before, after)
    assert _share_generation_for_session(sid) == after

    # The durable sidecar carries the same value, so a fresh read of the
    # conversation (a restart, another worker) sees it.
    assert _session_generation(sid) == after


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


@pytest.mark.usefixtures("isolated_state")
def test_a_recreated_conversation_does_not_reuse_an_older_generation(monkeypatch):
    """Cleanup and re-initialization must not make obsolete work eligible.

    The generation only ever moves forward, so a conversation that is torn
    down and set up again under the same id starts above every value it ever
    held. Work that was invalidated stays invalidated.
    """
    from api.routes import _advance_share_generation, _share_generation_for_session

    sid = _make_session()
    first = _advance_share_generation(sid)
    second = _advance_share_generation(sid)
    assert second > first

    # The conversation is re-initialized: the sidecar is gone, the in-memory
    # mirror still holds the value it reached.
    import api.models as models

    (models.SESSION_DIR / f"{sid}.json").unlink(missing_ok=True)

    third = _share_generation_for_session(sid)
    assert third >= second, (second, third)
    fourth = _advance_share_generation(sid)
    assert fourth > second, (second, fourth)


@pytest.mark.usefixtures("isolated_state")
def test_the_generation_survives_a_sidecar_reload(monkeypatch):
    """The durable generation is what a fresh read of the session sees."""
    from api.models import Session
    from api.routes import _advance_share_generation

    sid = _make_session()
    advanced = _advance_share_generation(sid)

    reloaded = Session.load(sid)
    assert reloaded is not None
    assert int(reloaded.share_generation or 0) == advanced

    # A save of that reloaded copy keeps the generation: it never moves back.
    reloaded.save(touch_updated_at=False)
    assert _session_generation(sid) == advanced


@pytest.mark.usefixtures("isolated_state")
def test_a_conversation_without_a_sidecar_still_gets_a_fresh_generation(monkeypatch):
    """A conversation with no sidecar is not left without a generation.

    A pure external conversation has no sidecar to write its generation to, so
    the value comes from the process-wide sequence. The sequence never hands
    out a value twice, so the conversation's generation still moves forward.
    """
    from api.routes import _advance_share_generation, _share_generation_for_session

    sid = "s_8797_external_only_conversation"
    import api.models as models

    assert not (models.SESSION_DIR / f"{sid}.json").exists()

    first = _advance_share_generation(sid)
    assert first > 0
    second = _advance_share_generation(sid)
    assert second > first, (first, second)
    # The value is still the conversation's own.
    assert _share_generation_for_session(sid) == second


@pytest.mark.usefixtures("isolated_state")
def test_the_reached_generation_is_the_floor_when_the_sidecar_is_gone(monkeypatch):
    """A conversation that loses its sidecar keeps its generation.

    The generation is the fence an in-flight build is measured against, so it
    must not fall back to zero when the sidecar that carried it is gone: a
    build that read an older generation would look current again.
    """
    import api.models as models
    from api.routes import _advance_share_generation, _share_generation_for_session

    sid = _make_session()
    reached = _advance_share_generation(sid)
    assert reached > 0

    # The sidecar is gone (a delete, a cleanup).
    (models.SESSION_DIR / f"{sid}.json").unlink(missing_ok=True)

    # The conversation's generation did not fall back.
    assert _share_generation_for_session(sid) == reached
    # And it still moves forward from there.
    assert _advance_share_generation(sid) > reached


@pytest.mark.usefixtures("isolated_state")
def test_two_conversations_have_independent_generations(monkeypatch):
    """One conversation's publish never moves another conversation's fence.

    The generations are per conversation: a busy conversation must not make an
    unrelated conversation's builds look stale.
    """
    from api.routes import _advance_share_generation, _share_generation_for_session

    first = _make_session()
    second = _make_session()

    busy = _advance_share_generation(first)
    for _ in range(5):
        _advance_share_generation(first)
    assert _share_generation_for_session(first) > busy

    # The other conversation is untouched.
    assert _share_generation_for_session(second) == 0
    assert _advance_share_generation(second) > 0
