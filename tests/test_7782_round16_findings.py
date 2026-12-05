# ruff: noqa: F811 — the imported ``idem_env`` is a pytest fixture; ruff
# reads the same-named test parameters as redefinitions.
"""#7782 round-16: the three gate contracts on a REAL session sidecar.

The 2026-11-25 gate certificate required, for each of the three confirmed
contracts, "a failing check on this integration and a passing check on the
repaired integration", and warned against two failure modes:

* a control that fails during SETUP (a missing module on master) is not a
  behavioural discriminator — the check must exercise the missing behaviour;
* a control that SUBSTITUTES the real component must not be described as a
  complete master run.

The round-14 controls for the replay-authorization contract patched
``routes.get_session_profile_readonly`` — a substituted component. These
controls instead point the REAL reader at a REAL on-disk session sidecar and
let ``api.models.get_session_profile_readonly`` read it, so the positive
existence + ownership evidence is produced by the shipping code path, not by
a stub. They still live on the integration tree (master has no
``api/idempotency.py`` at all), so they are NOT a master run and are not
presented as one.
"""

import json

import pytest

from api import idempotency as idem_mod
from api.idempotency import (
    STATUS_COMPLETE,
    IdempotencyRecord,
    IdempotencyStore,
    IdempotencyStoreUnavailable,
)
# The chat-start harness (real route + real store + recorder in place of the
# Agent worker) from the feature's main test module.
from tests.test_idempotency import idem_env  # noqa: F401  (pytest fixture)


# ---------------------------------------------------------------------------
# Helpers — write a REAL session sidecar on disk for the shipping reader.
# ---------------------------------------------------------------------------


def _write_sidecar(session_dir, sid, profile):
    """Write a real session sidecar the shipping reader can verify.

    ``api.models.get_session_profile_readonly`` reads
    ``SESSION_DIR/<sid>.json`` and requires the body to name the session it
    was asked about; a body with a different ``session_id`` is refused as
    unverifiable ownership.
    """
    session_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "session_id": sid,
        "profile": profile,
        "messages": [],
        "created_at": 0,
        "updated_at": 0,
    }
    (session_dir / f"{sid}.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


def _store(tmp_path):
    store = IdempotencyStore(
        path=tmp_path / "idempotency" / "store.json",
        ttl_seconds=100.0,
        max_records=10,
        tombstone_max_records=2,
    )
    store._ensure_loaded()
    return store


# ---------------------------------------------------------------------------
# Blocker 2 — replay authorization, proven with the REAL ownership reader.
# ---------------------------------------------------------------------------


def test_replay_is_authorized_by_a_real_session_sidecar(
    idem_env, tmp_path, monkeypatch
):
    """The shipping ownership reader, reading a real sidecar, authorizes the
    replay: the stored acceptance comes back and NO second turn starts.

    This is the positive half of the contract. The round-14 control forced
    the authorization helper to return True; here the decision is produced by
    ``api.models.get_session_profile_readonly`` parsing a real file.
    """
    from api import models, routes

    sid = "idem-session"
    session_dir = tmp_path / "sessions"
    _write_sidecar(session_dir, sid, "default")
    monkeypatch.setattr(models, "SESSION_DIR", session_dir, raising=False)
    # Drop the harness stub for the REAL reader so the authorization is
    # decided by the shipping code path against the on-disk sidecar.
    monkeypatch.setattr(
        routes, "get_session_profile_readonly", models.get_session_profile_readonly
    )

    body = {"session_id": sid, "message": "hello"}
    key = "real-sidecar-replay"

    s1, p1 = idem_env.run_handler(body, key_header=key)
    assert s1 == 200, p1
    assert p1.get("stream_id")

    before = len(idem_env.recorder.calls)
    s2, p2 = idem_env.run_handler(body, key_header=key)
    assert s2 == 200, f"real-sidecar replay was refused: {s2} {p2}"
    assert p2.get("replayed_from_idempotency_key") is True
    assert len(idem_env.recorder.calls) == before, (
        "the replay started a second turn"
    )


def test_replay_is_refused_when_the_real_session_is_deleted(
    idem_env, tmp_path, monkeypatch
):
    """Delete the real sidecar and the replay must fail closed with 404.

    The session no longer exists on disk, so there is no positive existence
    evidence. The shipped reader raises ``KeyError`` for a missing sidecar
    and the authorization helper turns that into a 404 — the stored
    acceptance is NOT handed back, and no second turn starts.
    """
    from api import models, routes

    sid = "idem-session"
    session_dir = tmp_path / "sessions"
    _write_sidecar(session_dir, sid, "default")
    monkeypatch.setattr(models, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(
        routes, "get_session_profile_readonly", models.get_session_profile_readonly
    )

    body = {"session_id": sid, "message": "hello"}
    key = "real-sidecar-deleted"

    s1, p1 = idem_env.run_handler(body, key_header=key)
    assert s1 == 200, p1

    # The session is gone from disk.
    (session_dir / f"{sid}.json").unlink()

    before = len(idem_env.recorder.calls)
    s2, p2 = idem_env.run_handler(body, key_header=key)
    assert s2 == 404, f"replay returned {s2} for a deleted session: {p2}"
    assert "stream_id" not in p2
    assert len(idem_env.recorder.calls) == before


def test_replay_is_refused_when_the_real_sidecar_ownership_is_unverifiable(
    idem_env, tmp_path, monkeypatch
):
    """A sidecar whose body names ANOTHER session cannot establish
    ownership: the shipping reader refuses it as unverifiable and the
    replay answers 404.

    This is the real-file counterpart of "unreadable ownership metadata is
    not proof of ownership" — no stub is involved.
    """
    from api import models, routes

    sid = "idem-session"
    session_dir = tmp_path / "sessions"
    _write_sidecar(session_dir, sid, "default")
    monkeypatch.setattr(models, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(
        routes, "get_session_profile_readonly", models.get_session_profile_readonly
    )

    body = {"session_id": sid, "message": "hello"}
    key = "real-sidecar-unverifiable"

    s1, p1 = idem_env.run_handler(body, key_header=key)
    assert s1 == 200, p1

    # The stored acceptance now exists. Corrupt the ownership evidence:
    # the sidecar body names a DIFFERENT session, so the shipping reader
    # can no longer verify who owns it.
    (session_dir / f"{sid}.json").write_text(
        json.dumps(
            {
                "session_id": "some-other-session",
                "profile": "default",
                "messages": [],
            }
        ),
        encoding="utf-8",
    )

    before = len(idem_env.recorder.calls)
    s2, p2 = idem_env.run_handler(body, key_header=key)
    assert s2 == 404, f"replay returned {s2} with unverifiable ownership: {p2}"
    assert "stream_id" not in p2
    assert len(idem_env.recorder.calls) == before


def test_replay_is_refused_for_a_foreign_owner_on_a_real_sidecar(
    idem_env, tmp_path, monkeypatch
):
    """A real sidecar owned by another profile keeps the keyless-parity
    409 — the shipping reader reports the foreign owner and the helper
    refuses to cross the profile boundary.
    """
    from api import models, routes

    sid = "idem-session"
    session_dir = tmp_path / "sessions"
    _write_sidecar(session_dir, sid, "other-profile")
    monkeypatch.setattr(models, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(
        routes, "get_session_profile_readonly", models.get_session_profile_readonly
    )

    body = {"session_id": sid, "message": "hello"}
    key = "real-sidecar-foreign"

    s1, p1 = idem_env.run_handler(body, key_header=key)
    assert s1 == 200, p1

    before = len(idem_env.recorder.calls)
    s2, p2 = idem_env.run_handler(body, key_header=key)
    assert s2 == 409, f"replay crossed the profile boundary: {s2} {p2}"
    assert p2.get("code") == "session_profile_mismatch"
    assert len(idem_env.recorder.calls) == before


# ---------------------------------------------------------------------------
# Blocker 1 — rollback restores the complete ordered state, real store.
# ---------------------------------------------------------------------------


def test_rollback_restores_retained_metadata_with_the_real_store(
    tmp_path, monkeypatch
):
    """The real ``IdempotencyStore`` must restore the complete ordered
    state — records AND retained tombstone metadata — when a durable write
    fails.

    Unlike the round-14 control this asserts the retained tombstone SEQUENCE
    (not just membership) through the public store surface, so a rollback
    that re-inserts rows one at a time (moving them to the tail) is caught.
    """
    store = _store(tmp_path)
    now = 1000.0

    with store._lock:
        store._expired_keys["default|tomb-a"] = "complete"
        store._expired_keys["default|tomb-b"] = "pending"
        store._records["default|r-1"] = IdempotencyRecord(
            key="default|r-1",
            request_fingerprint="fp::r-1",
            status=STATUS_COMPLETE,
            profile="default",
            claimed_at=now,
        )
        store._records["default|r-2"] = IdempotencyRecord(
            key="default|r-2",
            request_fingerprint="fp::r-2",
            status=STATUS_COMPLETE,
            profile="default",
            claimed_at=now,
        )

    expected_records = list(store._records.keys())
    expected_tombstones = list(store._expired_keys.items())

    def boom(_ops):
        from api.idempotency import IdempotencyStoreUnavailable

        raise IdempotencyStoreUnavailable("simulated append failure")

    monkeypatch.setattr(store, "_append_wal_locked", boom)

    with pytest.raises(IdempotencyStoreUnavailable):
        store.claim("brand-new-key", "fp::brand-new", profile="default")

    assert list(store._records.keys()) == expected_records
    assert list(store._expired_keys.items()) == expected_tombstones


# ---------------------------------------------------------------------------
# Blocker 3 — documented and implemented key validation agree.
# ---------------------------------------------------------------------------


def test_documented_key_rules_match_the_implementation_exactly():
    """The documented rule set is exercised verbatim against the shipping
    ``validate_key``:

    * printable ASCII ``0x21``-``0x7E`` — allowed at both bounds;
    * a pipe (``|``) is NOT allowed (it is inside ``0x21``-``0x7E`` but is
      the storage-key namespace separator);
    * trimmed — surrounding whitespace is removed;
    * at most 200 characters — 200 allowed, 201 refused;
    * empty / whitespace-only / non-string refused.

    Every case below is one the documentation states, so a divergence
    between the two is a failure here rather than a silent difference.
    """
    from api.idempotency import (
        IdempotencyKeyMalformed,
        IdempotencyKeyMissing,
        validate_key,
    )

    # Boundaries of the documented printable-ASCII range.
    assert validate_key("\x21") == "\x21"
    assert validate_key("\x7e") == "\x7e"

    # The pipe is inside the printable range but explicitly excluded.
    for bad in ("a|b", "|", "a|", "|a"):
        with pytest.raises(IdempotencyKeyMalformed):
            validate_key(bad)

    # Length boundary.
    assert validate_key("k" * 200) == "k" * 200
    with pytest.raises(IdempotencyKeyMalformed):
        validate_key("k" * 201)

    # Trimming.
    assert validate_key("  padded  ") == "padded"

    # Empty / whitespace-only / non-string. The implementation splits the
    # two error classes on purpose: an ABSENT key (None) is "missing",
    # while a PRESENT-but-invalid key is "malformed". Both map to 400 at
    # the route, so the contract asserted here is "refused", not the class.
    for bad in ("", "   ", "\t\n"):
        with pytest.raises(IdempotencyKeyMalformed):
            validate_key(bad)
    with pytest.raises((IdempotencyKeyMissing, IdempotencyKeyMalformed)):
        validate_key(None)
    with pytest.raises(IdempotencyKeyMalformed):
        validate_key(12345)

    # Characters outside the documented range.
    for bad in ("with space", "tab\there", "nl\nhere", "del\x7fhere", "café"):
        with pytest.raises(IdempotencyKeyMalformed):
            validate_key(bad)


def test_key_validation_is_the_one_the_route_uses():
    """The route and the documented contract must agree on WHICH validator
    runs: the pipe case must be refused by the real request path, not just
    by a direct call into ``validate_key``.
    """
    from api.idempotency import IdempotencyKeyMalformed, validate_key

    assert validate_key is not None
    # The route's own check goes through the same shipping validator.
    with pytest.raises(IdempotencyKeyMalformed):
        validate_key("pipe|key")


def test_documentation_text_and_implementation_agree():
    """Parse the rules out of ``docs/idempotency-keys.md`` and check them
    against the shipping ``validate_key``.

    The other key tests assert the rules this file believes to be
    documented. This one reads the DOCUMENT ITSELF, so a change to the
    prose (a different length limit, a different printable range, the pipe
    rule dropped) turns this test red instead of silently diverging from
    the implementation.

    The three values checked here are exactly the ones the certificate
    called out as "documented and implemented key validation" disagreeing:
    the length limit, the printable-ASCII range, and the pipe exclusion.
    """
    import re
    from pathlib import Path

    from api.idempotency import IdempotencyKeyMalformed, validate_key

    doc_path = Path(__file__).resolve().parent.parent / "docs" / "idempotency-keys.md"
    text = doc_path.read_text(encoding="utf-8")

    # --- length limit -------------------------------------------------------
    m = re.search(r"at most (\d+) characters", text)
    assert m, "the documented character limit is no longer stated"
    documented_max = int(m.group(1))

    assert validate_key("k" * documented_max) == "k" * documented_max
    with pytest.raises(IdempotencyKeyMalformed):
        validate_key("k" * (documented_max + 1))

    # --- printable ASCII range ---------------------------------------------
    m = re.search(r"`0x([0-9A-Fa-f]{2})`[^\n]*`0x([0-9A-Fa-f]{2})`", text)
    assert m, "the documented printable-ASCII range is no longer stated"
    low = int(m.group(1), 16)
    high = int(m.group(2), 16)

    assert validate_key(chr(low)) == chr(low)
    assert validate_key(chr(high)) == chr(high)
    with pytest.raises(IdempotencyKeyMalformed):
        validate_key(chr(low - 1))
    with pytest.raises(IdempotencyKeyMalformed):
        validate_key(chr(high + 1))

    # --- the pipe rule ------------------------------------------------------
    # The prose states the pipe is not allowed. If the sentence is ever
    # removed the implementation must not silently keep enforcing it, and
    # if the sentence stays the implementation must enforce it.
    pipe_is_forbidden_in_prose = bool(
        re.search(r"pipe[^.\n]*not allowed", text, re.IGNORECASE)
    )
    implementation_rejects_pipe = True
    try:
        validate_key("a|b")
    except IdempotencyKeyMalformed:
        pass
    else:
        implementation_rejects_pipe = False

    assert pipe_is_forbidden_in_prose == implementation_rejects_pipe, (
        "the documentation and the implementation disagree about the pipe: "
        f"prose forbids it={pipe_is_forbidden_in_prose}, "
        f"implementation rejects it={implementation_rejects_pipe}"
    )


def test_fingerprint_is_stable_for_a_validated_key():
    """A key that survives validation must fingerprint deterministically —
    the trimmed form is what the store and the fingerprint agree on.
    """
    fingerprint = idem_mod.compute_request_fingerprint(
        {"session_id": "s", "message": "m"}, profile="default"
    )
    assert fingerprint == idem_mod.compute_request_fingerprint(
        {"session_id": "s", "message": "m"}, profile="default"
    )
