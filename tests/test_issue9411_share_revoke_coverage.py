"""#9411: a revoke reaches every build of one conversation, and only builds.

Three review findings on the #8797-follow-up round, all in the same mechanism:

  * The downward scan was bounded to the first 2,000 sidecars. A compression
    continuation sorting past that bound never entered the cancellation set, so
    a tokenless build already running for it kept its ticket, passed both
    publish checks and created a readable link after the parent's successful
    revoke.
  * The writer re-checked the ticket only in the route, under a PER-SESSION
    lock. A revoke of another section of the same conversation takes
    ``_SHARE_LOCK`` instead, so it could cancel the ticket between that check
    and the snapshot write -- and the cancelled build published anyway: with no
    token it minted a fresh link, and with the revoked token the tombstone
    branch minted one too.
  * A revoke walked the whole session store (full transcripts, tens of MiB
    each) while holding ``_SHARE_LOCK``, even when no build was in flight,
    blocking every other publish and revoke on unrelated history.

The fix canonicalises each section of a compression chain to the chain's ROOT,
recorded when a build starts. A revoke compares that root in memory, so it
reaches a build under any section -- in either direction, however the sidecars
sort -- and reads nothing when nothing is building.
"""

from __future__ import annotations

import json
import pathlib
import uuid

import pytest

from tests.test_issue8797_share_lock_scope import (  # noqa: F401,F811
    _FakeHandler,
    _make_session,
    _post,
    _SnapshotBarrier,
    _run_concurrently,
    _wait_for,
    isolated_state,
)
from tests.test_issue8837_share_outlives_delete import state as state  # noqa: F401

#: The scan bound the previous implementation used. The regression writes more
#: padding than this so the continuation sorts past where that scan stopped.
_OLD_SCAN_BOUND = 2000


def _child_of(parent_sid, *, sid=None, share_token=None):
    """A compression continuation section that inherits ``parent_sid``'s link."""
    from api.models import Session

    sid = sid or f"zz_{uuid.uuid4().hex[:10]}"
    record = Session(session_id=sid, title="child section")
    record.messages = [
        {"role": "user", "content": "hello from the continuation"},
        {"role": "assistant", "content": "hi"},
    ]
    record.parent_session_id = parent_sid
    record.session_source = "compression"
    if share_token is not None:
        record.share_token = share_token
    record.save(touch_updated_at=False)
    return sid


def _overlong_chain(root_sid, *, share_token=None):
    """Leave ``root_sid`` at the head of a chain past the ancestry safety bound."""
    from api import models
    import api.shares as shares

    previous = root_sid
    for _ in range(shares._LOGICAL_CONVERSATION_MAX_MEMBERS + 6):
        child = _child_of(previous, share_token=share_token)
        parent = models.Session.load(previous)
        assert parent is not None
        parent.pre_compression_snapshot = True
        parent.pre_compression_continuation_session_id = child
        parent.save(touch_updated_at=False)
        previous = child
    return previous


def _pad_sessions(count, *, prefix="m"):
    """Unrelated sidecars that only carry what the old downward scan read."""
    import api.models as models

    for index in range(count):
        sid = f"{prefix}{index:05d}"
        payload = {
            "session_id": sid,
            "title": "padding",
            "messages": [{"role": "user", "content": "x" * 512}],
        }
        (models.SESSION_DIR / f"{sid}.json").write_text(json.dumps(payload), encoding="utf-8")


def _snapshot():
    return {
        "title": "snapshot",
        "messages": [{"role": "user", "content": "hi"}],
        "message_count": 1,
    }


# ── Finding 1: the revoke reaches a continuation past the old scan bound ───


@pytest.mark.usefixtures("isolated_state")
def test_a_revoke_reaches_a_continuation_past_the_old_scan_bound(monkeypatch):
    """The parent's revoke cancels a build running under a continuation.

    The continuation's sidecar sorts past the bound the old downward scan read.
    Because both sections now canonicalise to the chain root, the ticket is
    still found -- and the build is refused instead of publishing a link after
    the revoke succeeded.
    """
    import api.models as models

    parent = _make_session(title="parent")
    status, payload = _post("/api/share/create", {"session_id": parent})
    assert status == 200, payload
    token = payload["share"]["token"]
    assert token

    child = _child_of(parent)
    _pad_sessions(_OLD_SCAN_BOUND)

    scanned = [
        path.stem
        for path in sorted(models.SESSION_DIR.glob("*.json"))[:_OLD_SCAN_BOUND]
    ]
    assert child not in scanned, "fixture precondition: the child sorts past the old bound"

    barrier = _SnapshotBarrier()
    barrier.install(monkeypatch)
    thread, box = _run_concurrently(_post, "/api/share/create", {"session_id": child})
    assert barrier.entered.wait(10), "the child build never reached the snapshot step"

    revoke_status, _ = _post("/api/share/revoke", {"session_id": parent})
    assert revoke_status == 200

    barrier.resume.set()
    _wait_for(thread)
    assert "error" not in box, box.get("error")
    status, payload = box["result"]

    assert status == 409, f"the continuation published after the revoke: {payload}"


# ── Finding 2: the writer rechecks the ticket under its own lock ───────────


@pytest.mark.usefixtures("isolated_state")
def test_the_writer_refuses_a_cancelled_build_under_its_own_lock():
    """A ticket cancelled before the write never publishes.

    The route's pre-check runs under a per-session lock, so a revoke of another
    section can cancel the ticket after it. The writer must recheck inside
    ``_SHARE_LOCK`` -- the check that matters for ordering.
    """
    import api.shares as shares

    sid = _make_session()
    build = shares.begin_share_build(sid)
    shares.invalidate_share_builds(sid)
    assert not shares.share_build_is_current(build)

    with pytest.raises(shares.ShareBuildCancelled):
        shares.write_share_snapshot(
            _snapshot(), token="", source_session_id=sid, build=build
        )

    shares.end_share_build(build)
    assert not list(shares.SHARES_DIR.glob("*.json")), "a cancelled build published a snapshot"


@pytest.mark.usefixtures("isolated_state")
def test_a_revoke_between_the_route_check_and_the_write_refuses_the_build(monkeypatch):
    """A revoke landing after the route's check still refuses the publish.

    The route checks the ticket under a PER-SESSION lock; ``_SHARE_LOCK`` is a
    different lock. This drives the real handler and lands the revoke at the
    moment the route's check passes, so a writer without its own recheck
    publishes a readable link after the revoke succeeded.
    """
    import api.routes as routes
    import api.shares as shares

    sid = _make_session()
    original = shares.share_build_is_current
    state = {"revoked": False}

    def hook(build):
        current = original(build)
        if not state["revoked"]:
            state["revoked"] = True
            # The other section's revoke wins the race here, between the route's
            # check and the snapshot write.
            shares.invalidate_share_builds(sid)
        return current

    monkeypatch.setattr(shares, "share_build_is_current", hook)
    monkeypatch.setattr(routes, "share_build_is_current", hook)

    status, payload = _post("/api/share/create", {"session_id": sid})

    assert status == 409, f"the build published after the revoke: {payload}"
    assert not list(shares.SHARES_DIR.glob("*.json")), "a revoked build left a snapshot behind"


@pytest.mark.usefixtures("isolated_state")
def test_a_current_build_still_publishes():
    """Control: the recheck refuses only stale builds, not every build."""
    import api.shares as shares

    sid = _make_session()
    build = shares.begin_share_build(sid)
    try:
        meta = shares.write_share_snapshot(
            _snapshot(), token="", source_session_id=sid, build=build
        )
    finally:
        shares.end_share_build(build)

    assert meta["share_token"]
    assert (shares.SHARES_DIR / f"{meta['share_token']}.json").is_file()


# ── Finding 3: no build in flight means no store walk under the lock ───────


@pytest.mark.usefixtures("isolated_state")
def test_a_revoke_reads_a_constant_number_of_sessions(monkeypatch):
    """A revoke's read count does not grow with the store.

    The ownership check (#8734) legitimately reads the acting section and the
    snapshot's owner -- two records of THIS conversation. What the finding
    named was a walk over the store: thousands of unrelated full transcripts
    read while ``_SHARE_LOCK`` was held. So the assertion is a differential,
    not a magic constant: the same revoke reads the same number of sidecars on
    a store two thousand sessions larger.
    """
    import api.models as models

    session_dir = str(models.SESSION_DIR)
    reads: list[int] = []
    original = pathlib.Path.read_text

    def counting_read(self, *args, **kwargs):
        data = original(self, *args, **kwargs)
        if str(self).startswith(session_dir):
            reads.append(len(data))
        return data

    monkeypatch.setattr(pathlib.Path, "read_text", counting_read)

    def revoke_read_count(*, padding, prefix):
        sid = _make_session(title=f"revoke-{prefix}")
        status, payload = _post("/api/share/create", {"session_id": sid})
        assert status == 200, payload
        _pad_sessions(padding, prefix=prefix)
        reads.clear()
        revoke_status, _ = _post("/api/share/revoke", {"session_id": sid})
        assert revoke_status == 200
        return len(reads)

    small = revoke_read_count(padding=0, prefix="p0")
    large = revoke_read_count(padding=_OLD_SCAN_BOUND, prefix="p1")

    assert large == small, (
        f"the revoke read {large} sidecars on a large store against {small} on a small one"
    )


# ── The canonical key ─────────────────────────────────────────────────────


@pytest.mark.usefixtures("isolated_state")
def test_every_section_of_a_chain_shares_one_root():
    """The root is the same from any section, in either direction."""
    import api.shares as shares

    parent = _make_session(title="parent")
    child = _child_of(parent)
    grandchild = _child_of(child)

    assert shares.logical_conversation_root(parent) == parent
    assert shares.logical_conversation_root(child) == parent
    assert shares.logical_conversation_root(grandchild) == parent


# ── Review follow-up: lineage must survive registration and deletion races ──


@pytest.mark.usefixtures("isolated_state")
def test_a_parent_build_registered_during_child_revoke_is_cancelled(monkeypatch):
    """A build that starts after the empty-registry shortcut still gets cancelled.

    The revoke has already resolved the child's lineage when the tombstone write
    begins. A parent build registered at that moment must intersect that saved
    lineage; comparing only the child's id (the old empty-root fallback) misses it.
    """
    import api.shares as shares

    parent = _make_session(title="parent")
    child = _child_of(parent)
    status, payload = _post("/api/share/create", {"session_id": child})
    assert status == 200, payload

    original = shares._write_json_atomic
    started = []

    def register_during_revoke(path, value):
        if value.get("revoked_at"):
            started.append(shares.begin_share_build(parent))
        return original(path, value)

    monkeypatch.setattr(shares, "_write_json_atomic", register_during_revoke)
    revoke_status, _ = _post("/api/share/revoke", {"session_id": child})
    assert revoke_status == 200
    assert started, "the fixture never registered the racing parent build"
    try:
        assert not shares.share_build_is_current(started[0]), (
            "the parent build registered during the child revoke stayed publishable"
        )
    finally:
        shares.end_share_build(started[0])


@pytest.mark.usefixtures("isolated_state")
def test_deleting_an_intermediate_ancestor_does_not_hide_an_active_build(monkeypatch):
    """A ticket keeps enough ancestry to match a surviving descendant.

    The build starts at P and records R -> A -> P. Deleting A makes a later
    root walk from C stop at A, so root-only comparison (R vs A) misses the
    still-running P build. The stored lineage intersection still contains P.
    """
    import api.models as models
    import api.shares as shares

    root = _make_session(title="root")
    ancestor = _child_of(root)
    build_sid = _child_of(ancestor)
    descendant = _child_of(build_sid)
    status, payload = _post("/api/share/create", {"session_id": descendant})
    assert status == 200, payload

    build = shares.begin_share_build(build_sid)
    try:
        (models.SESSION_DIR / f"{ancestor}.json").unlink()
        revoke_status, _ = _post("/api/share/revoke", {"session_id": descendant})
        assert revoke_status == 200
        assert not shares.share_build_is_current(build), (
            "deleting the intermediate ancestor hid the active build from revoke"
        )
    finally:
        shares.end_share_build(build)


@pytest.mark.usefixtures("isolated_state")
def test_an_overlong_lineage_refuses_to_build_instead_of_truncating():
    """A chain past the safety bound fails closed before a snapshot is built."""
    import api.shares as shares

    previous = _make_session(title="root")
    for _ in range(shares._LOGICAL_CONVERSATION_MAX_MEMBERS + 6):
        previous = _child_of(previous)

    status, payload = _post("/api/share/create", {"session_id": previous})
    assert status == 409, f"an overlong lineage was silently truncated: {payload}"
    assert "lineage" in str(payload).lower()
    assert not list(shares.SHARES_DIR.glob("*.json")), "a refused build wrote a snapshot"


@pytest.mark.usefixtures("isolated_state")
def test_an_overlong_lineage_can_revoke_an_existing_share():
    """The build bound must not keep an already-published link public."""
    import api.shares as shares

    root = _make_session(title="root")
    status, payload = _post("/api/share/create", {"session_id": root})
    assert status == 200, payload
    token = payload["share"]["token"]
    tip = _overlong_chain(root, share_token=token)

    status, payload = _post("/api/share/create", {"session_id": tip})
    assert status == 409, f"a new overlong build was allowed: {payload}"
    public_share = shares.load_share(token)
    assert public_share is not None
    assert "source_lineage" not in public_share

    status, payload = _post("/api/share/revoke", {"session_id": tip})
    assert status == 200, payload
    assert shares.load_share(token) is None


@pytest.mark.usefixtures("state")
def test_an_overlong_lineage_can_delete_the_recorded_owner(monkeypatch):
    """Deleting the exact snapshot owner must not depend on a complete ancestry."""
    import api.models as models
    import api.shares as shares

    root = _make_session(title="root")
    tip = _overlong_chain(root)
    original_bound = shares._LOGICAL_CONVERSATION_MAX_MEMBERS
    # Model a snapshot published before the fail-closed build bound existed.
    monkeypatch.setattr(shares, "_LOGICAL_CONVERSATION_MAX_MEMBERS", original_bound + 16)
    status, payload = _post("/api/share/create", {"session_id": tip})
    assert status == 200, payload
    token = payload["share"]["token"]
    monkeypatch.setattr(shares, "_LOGICAL_CONVERSATION_MAX_MEMBERS", original_bound)

    status, payload = _post("/api/session/delete", {"session_id": tip})
    assert status == 200, payload
    assert not (models.SESSION_DIR / f"{tip}.json").exists()
    snapshot = json.loads((shares.SHARES_DIR / f"{token}.json").read_text(encoding="utf-8"))
    assert snapshot.get("revoked_at")
    assert shares.load_share(token) is None


@pytest.mark.usefixtures("state")
def test_an_overlong_lineage_can_delete_a_continuation_without_revoking_its_ancestors_link():
    """A descendant delete is allowed, but the surviving owner's link stays live."""
    import api.models as models
    import api.shares as shares

    root = _make_session(title="root")
    status, payload = _post("/api/share/create", {"session_id": root})
    assert status == 200, payload
    token = payload["share"]["token"]
    tip = _overlong_chain(root, share_token=token)

    status, payload = _post("/api/session/delete", {"session_id": tip})
    assert status == 200, payload
    assert not (models.SESSION_DIR / f"{tip}.json").exists()
    snapshot = json.loads((shares.SHARES_DIR / f"{token}.json").read_text(encoding="utf-8"))
    assert snapshot.get("revoked_at") is None
    assert shares.load_share(token) is not None


@pytest.mark.usefixtures("isolated_state")
@pytest.mark.parametrize("legacy", [False, True], ids=["stored-lineage", "legacy-snapshot"])
def test_an_overlong_revoke_cancels_a_tokenless_build_on_the_snapshot_owners_parent(monkeypatch, legacy):
    """The owner's older parent must not publish after a descendant revoke."""
    import api.models as models
    import api.shares as shares

    parent = _make_session(title="parent")
    owner = _child_of(parent)
    status, payload = _post("/api/share/create", {"session_id": owner})
    assert status == 200, payload
    token = payload["share"]["token"]
    if legacy:
        snapshot_path = shares.SHARES_DIR / f"{token}.json"
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        snapshot.pop("source_lineage", None)
        shares._write_json_atomic(snapshot_path, snapshot)
    tip = _overlong_chain(owner, share_token=token)
    assert models.update_session_share_fields(parent, share_token=None, share_created_at=None)
    models.SESSIONS.clear()

    barrier = _SnapshotBarrier()
    barrier.install(monkeypatch)
    thread, box = _run_concurrently(_post, "/api/share/create", {"session_id": parent})
    assert barrier.entered.wait(10), "the parent build never reached the snapshot step"
    try:
        status, payload = _post("/api/share/revoke", {"session_id": tip})
        assert status == 200, payload
    finally:
        barrier.resume.set()
        _wait_for(thread)

    assert "error" not in box, box.get("error")
    status, payload = box["result"]
    assert status == 409, f"the owner's parent published after revoke: {payload}"
    assert shares.load_share(token) is None
    assert not [
        path for path in shares.SHARES_DIR.glob("*.json")
        if not json.loads(path.read_text(encoding="utf-8")).get("revoked_at")
    ]


@pytest.mark.usefixtures("isolated_state")
def test_stored_source_lineage_cancels_a_build_beyond_the_owners_bounded_ancestry(monkeypatch):
    """The publish-time lineage reaches ancestors the owner's bounded walk cannot."""
    import api.models as models
    import api.shares as shares

    root = _make_session(title="root")
    owner = _overlong_chain(root)
    original_bound = shares._LOGICAL_CONVERSATION_MAX_MEMBERS
    monkeypatch.setattr(shares, "_LOGICAL_CONVERSATION_MAX_MEMBERS", original_bound + 16)
    status, payload = _post("/api/share/create", {"session_id": owner})
    assert status == 200, payload
    token = payload["share"]["token"]
    monkeypatch.setattr(shares, "_LOGICAL_CONVERSATION_MAX_MEMBERS", original_bound)
    tip = _overlong_chain(owner, share_token=token)
    assert models.update_session_share_fields(root, share_token=None, share_created_at=None)
    models.SESSIONS.clear()

    barrier = _SnapshotBarrier()
    barrier.install(monkeypatch)
    thread, box = _run_concurrently(_post, "/api/share/create", {"session_id": root})
    assert barrier.entered.wait(10), "the distant ancestor build never reached the snapshot step"
    try:
        status, payload = _post("/api/share/revoke", {"session_id": tip})
        assert status == 200, payload
    finally:
        barrier.resume.set()
        _wait_for(thread)

    assert "error" not in box, box.get("error")
    status, payload = box["result"]
    assert status == 409, f"the distant ancestor published after revoke: {payload}"
    assert shares.load_share(token) is None


@pytest.mark.usefixtures("isolated_state")
def test_refresh_preserves_source_lineage_after_an_intermediate_section_is_deleted(monkeypatch):
    """Refreshing the same live token must not shrink proven ancestry."""
    import api.models as models
    import api.shares as shares

    root = _make_session(title="root")
    ancestor = _child_of(root)
    owner = _child_of(ancestor)
    status, payload = _post("/api/share/create", {"session_id": owner})
    assert status == 200, payload
    token = payload["share"]["token"]
    snapshot_path = shares.SHARES_DIR / f"{token}.json"
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert set(snapshot["source_lineage"]) == {root, ancestor, owner}

    (models.SESSION_DIR / f"{ancestor}.json").unlink()
    status, payload = _post("/api/share/create", {"session_id": owner})
    assert status == 200, payload
    assert payload["share"]["token"] == token

    assert models.update_session_share_fields(root, share_token=None, share_created_at=None)
    models.SESSIONS.clear()

    barrier = _SnapshotBarrier()
    barrier.install(monkeypatch)
    thread, box = _run_concurrently(_post, "/api/share/create", {"session_id": root})
    assert barrier.entered.wait(10), "the root build never reached the snapshot step"
    try:
        status, payload = _post("/api/share/revoke", {"session_id": owner})
        assert status == 200, payload
    finally:
        barrier.resume.set()
        _wait_for(thread)

    assert "error" not in box, box.get("error")
    status, payload = box["result"]
    assert status == 409, f"the root build published after revoke: {payload}"
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert set(snapshot["source_lineage"]) == {root, ancestor, owner}
    assert shares.load_share(token) is None


@pytest.mark.usefixtures("isolated_state")
def test_an_overlong_lineage_still_refuses_another_conversations_link(monkeypatch):
    """The revocation fallback must not turn a copied token into authority."""
    import api.models as models
    import api.shares as shares

    owner = _make_session(title="owner")
    status, payload = _post("/api/share/create", {"session_id": owner})
    assert status == 200, payload
    token = payload["share"]["token"]
    snapshot_path = shares.SHARES_DIR / f"{token}.json"
    before = snapshot_path.read_bytes()

    other_root = _make_session(title="other root")
    other_tip = _overlong_chain(other_root)
    assert models.update_session_share_fields(
        other_tip, share_token=token, share_created_at=1234.5
    )

    status, payload = _post("/api/share/revoke", {"session_id": other_tip})
    assert status == 409, payload
    assert snapshot_path.read_bytes() == before
    assert shares.load_share(token) is not None


@pytest.mark.usefixtures("isolated_state")
def test_an_overlong_revoke_cancels_a_tokenless_build_on_the_snapshot_owner(monkeypatch):
    """A revoked link stays dead when an old section was publishing without a token."""
    import api.models as models
    import api.shares as shares

    root = _make_session(title="root")
    status, payload = _post("/api/share/create", {"session_id": root})
    assert status == 200, payload
    token = payload["share"]["token"]
    tip = _overlong_chain(root, share_token=token)
    assert models.update_session_share_fields(root, share_token=None, share_created_at=None)
    models.SESSIONS.clear()

    barrier = _SnapshotBarrier()
    barrier.install(monkeypatch)
    thread, box = _run_concurrently(_post, "/api/share/create", {"session_id": root})
    assert barrier.entered.wait(10), "the tokenless build never reached the snapshot step"
    try:
        status, payload = _post("/api/share/revoke", {"session_id": tip})
        assert status == 200, payload
    finally:
        barrier.resume.set()
        _wait_for(thread)

    assert "error" not in box, box.get("error")
    status, payload = box["result"]
    assert status == 409, f"the tokenless build published after revoke: {payload}"
    assert shares.load_share(token) is None
    assert not [
        path for path in shares.SHARES_DIR.glob("*.json")
        if not json.loads(path.read_text(encoding="utf-8")).get("revoked_at")
    ]


@pytest.mark.usefixtures("isolated_state")
def test_a_fork_is_its_own_root():
    """A fork names a source session but is a separate conversation."""
    import api.shares as shares
    from api.models import Session

    source = _make_session(title="source")
    fork_sid = f"zz_{uuid.uuid4().hex[:10]}"
    fork = Session(session_id=fork_sid, title="fork")
    fork.messages = [{"role": "user", "content": "forked"}]
    fork.parent_session_id = source
    fork.session_source = "fork"
    fork.save(touch_updated_at=False)

    assert shares.logical_conversation_root(fork_sid) == fork_sid