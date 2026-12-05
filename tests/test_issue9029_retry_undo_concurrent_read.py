"""Regression tests for #9029: a concurrent full GET between an intentional
shrink (retry/undo/truncate/clear) and its save reloads the OLD sidecar over
the shrunk cached object, putting the removed reply back.

The window is hit deterministically: Session.save is patched so the
concurrent full read runs at the exact moment the in-memory object has been
truncated but the sidecar has not been rewritten yet.

The second half of the file covers the REVERSED order: a full read that
finishes AFTER retry/undo saved and republished still held the old sidecar
snapshot and republished it over the shortened object.
"""
from __future__ import annotations

import threading


def _msg(role: str, content: str, ts: float, mid: str) -> dict:
    return {"id": mid, "role": role, "content": content, "timestamp": ts}


def _five_message_sidecar(session_id: str):
    """The issue's shape: q1, a1, [partial], q2, OLD-A2."""
    from api.models import Session

    return Session(
        session_id=session_id,
        messages=[
            _msg("user", "q1", 1.0, "u1"),
            _msg("assistant", "a1", 2.0, "a1"),
            _msg("assistant", "partial", 2.5, "p1"),
            _msg("user", "q2", 3.0, "u2"),
            _msg("assistant", "OLD-A2", 4.0, "a2"),
        ],
    )


def _prepare_session_dir(monkeypatch, tmp_path, session_id: str):
    import api.models as models

    session_dir = tmp_path / "sessions"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    models.SESSIONS.clear()
    return models


def _patch_save_with_concurrent_full_read(monkeypatch, models, session_id: str):
    """Run one full get_session() inside save(), i.e. after the in-memory
    truncation but before the sidecar is rewritten — the issue's race window,
    without relying on timing."""
    original_save = models.Session.save
    seen = []
    in_window = False

    def save_with_concurrent_read(self, *args, **kwargs):
        nonlocal in_window
        if str(getattr(self, "session_id", "")) == session_id and not in_window:
            in_window = True
            try:
                seen.append(models.get_session(session_id))
            finally:
                in_window = False
        return original_save(self, *args, **kwargs)

    monkeypatch.setattr(models.Session, "save", save_with_concurrent_read)
    return seen


def test_retry_concurrent_full_read_in_window_does_not_restore_removed_reply(
    monkeypatch, tmp_path
):
    """#9029 core repro: retry_last truncates the cached object, then saves.
    A full GET landing in between must not reload the old sidecar back into
    the cache — the removed reply OLD-A2 must not come back."""
    import api.session_ops as session_ops

    models = _prepare_session_dir(monkeypatch, tmp_path, "retryrace")
    session = _five_message_sidecar("retryrace")
    session.save()
    models.SESSIONS["retryrace"] = session

    _patch_save_with_concurrent_full_read(monkeypatch, models, "retryrace")

    session_ops.retry_last("retryrace")

    # Disk must hold the truncated transcript (OLD-A2 gone).
    on_disk = models.Session.load("retryrace")
    assert on_disk is not None
    disk_contents = [m["content"] for m in on_disk.messages]
    assert "OLD-A2" not in disk_contents, (
        f"retry did not persist the truncation: {disk_contents}"
    )
    assert disk_contents == ["q1", "a1", "partial"]

    # The NEXT full read must still see the truncated transcript — the
    # concurrent read inside the window must not have reloaded the old file.
    after = models.get_session("retryrace")
    after_contents = [m["content"] for m in after.messages]
    assert "OLD-A2" not in after_contents, (
        "the concurrent full GET reloaded the old sidecar over the shrunk "
        f"cache: {after_contents}"
    )
    assert after_contents == ["q1", "a1", "partial"]


def test_undo_concurrent_full_read_in_window_does_not_restore_removed_reply(
    monkeypatch, tmp_path
):
    """Same shape for undo_last (#9029)."""
    import api.session_ops as session_ops

    models = _prepare_session_dir(monkeypatch, tmp_path, "undorace")
    session = _five_message_sidecar("undorace")
    session.save()
    models.SESSIONS["undorace"] = session

    _patch_save_with_concurrent_full_read(monkeypatch, models, "undorace")

    session_ops.undo_last("undorace")

    on_disk = models.Session.load("undorace")
    assert on_disk is not None
    disk_contents = [m["content"] for m in on_disk.messages]
    assert disk_contents == ["q1", "a1", "partial"], (
        f"undo did not persist the truncation: {disk_contents}"
    )

    after = models.get_session("undorace")
    after_contents = [m["content"] for m in after.messages]
    assert "OLD-A2" not in after_contents, (
        "the concurrent full GET reloaded the old sidecar over the shrunk "
        f"cache after undo: {after_contents}"
    )
    assert after_contents == ["q1", "a1", "partial"]


def test_truncate_endpoint_concurrent_read_in_window_does_not_restore_messages(
    monkeypatch, tmp_path
):
    """Same window on the real /api/session/truncate route (#9029).

    The truncate route already republishes the saved object after its save,
    so this passes on unpatched master as well — it guards that the
    shrink-window handling keeps truncate correct, it is not a RED repro.
    """
    import json
    from io import BytesIO
    from types import SimpleNamespace

    import api.routes as routes

    models = _prepare_session_dir(monkeypatch, tmp_path, "truncrace")
    session = _five_message_sidecar("truncrace")
    session.save()
    models.SESSIONS["truncrace"] = session

    _patch_save_with_concurrent_full_read(monkeypatch, models, "truncrace")

    body = {"session_id": "truncrace", "keep_count": 3}
    body_bytes = json.dumps(body).encode()
    monkeypatch.setattr(routes, "_check_csrf", lambda handler: True)
    captured = {}

    def fake_j(handler, payload, status=200, extra_headers=None):
        captured.update(payload)

    monkeypatch.setattr(routes, "j", fake_j)
    monkeypatch.setattr("api.config._evict_session_agent", lambda _sid: None)

    handler = SimpleNamespace(
        headers={"Content-Length": str(len(body_bytes))},
        rfile=BytesIO(body_bytes),
    )
    routes.handle_post(handler, SimpleNamespace(path="/api/session/truncate"))

    assert captured.get("ok") is True
    on_disk = models.Session.load("truncrace")
    assert on_disk is not None
    disk_contents = [m["content"] for m in on_disk.messages]
    assert disk_contents == ["q1", "a1", "partial"], (
        f"truncate did not persist: {disk_contents}"
    )
    after = models.get_session("truncrace")
    after_contents = [m["content"] for m in after.messages]
    assert "OLD-A2" not in after_contents, (
        "the concurrent full GET reloaded the old sidecar over the shrunk "
        f"cache after truncate: {after_contents}"
    )
    assert after_contents == ["q1", "a1", "partial"]


def test_genuine_stale_cache_still_reloads_from_disk(monkeypatch, tmp_path):
    """Control group: the freshness check must keep doing its actual job.

    When the sidecar is legitimately AHEAD of the cache (another writer
    persisted new messages while the LRU still holds the older object),
    get_session() must reload from disk. The #9029 fix must not turn the
    shrink-window exemption into a blanket 'cache is always fresh'."""
    models = _prepare_session_dir(monkeypatch, tmp_path, "staleref")

    cached = _five_message_sidecar("staleref")
    cached.save()
    models.SESSIONS["staleref"] = cached

    # Another writer persists two NEW messages through a different object,
    # exactly like the active/reconnect path this check exists for.
    other = models.Session.load("staleref")
    assert other is not None
    other.messages = other.messages + [
        _msg("user", "q3", 5.0, "u3"),
        _msg("assistant", "A3", 6.0, "a3"),
    ]
    other.save()

    resolved = models.get_session("staleref")
    contents = [m["content"] for m in resolved.messages]
    assert "q3" in contents and "A3" in contents, (
        "a genuinely stale cache (disk ahead) must still be reloaded; "
        f"got {contents}"
    )
    assert len(contents) == 7


# ---------------------------------------------------------------------------
# The reversed order: the concurrent full read finishes AFTER the save.
#
# The tests above run the concurrent read to completion *inside* save(), i.e.
# BEFORE the truncated transcript is durable. The race below is the other
# order: the read already holds the OLD sidecar snapshot and publishes it
# only after retry/undo saved and republished the shortened object.
#
#   1. Retry/Undo shrinks the cached object in place under LOCK. The sidecar
#      still holds the OLD transcript.
#   2. The reader starts and captures that (now shortened) cached object.
#      The freshness check sees "cache behind disk" and demands a reload.
#   3. The reader's Session.load() reads the OLD file -- the removed reply is
#      still on disk at this instant -- and the reader pauses holding it.
#   4. Retry/Undo continues: detach, save the truncated transcript, republish
#      the shortened object into SESSIONS.
#   5. The reader resumes and publishes its OLD snapshot over the republished
#      object, so the removed reply is back in the cache. The next read shows
#      it and the next whole-session save writes it back to disk.
#
# The reader is started from Session.save -- a seam that exists on master --
# so the ordering is deterministic: save runs after the in-memory shrink but
# before the truncated transcript is durable, so the reader still reads the
# OLD sidecar.
# ---------------------------------------------------------------------------


class _LateReaderBarrier:
    """Pause the reader right after it read the OLD sidecar, before it publishes.

    ``Session.load`` is wrapped so the reader thread -- identified by name --
    blocks AFTER the real load returned (it now holds the OLD snapshot) and
    BEFORE control returns to the resolver that publishes it into ``SESSIONS``.
    The cache-publication logic under test is NOT mocked: only the ordering is
    controlled.
    """

    def __init__(self, monkeypatch, thread_name: str):
        self.thread_name = thread_name
        self.loaded = threading.Event()
        self.resume = threading.Event()
        self.loads = 0
        import api.models as models
        from api.models import Session

        real_load = Session.load.__func__

        def _load(cls, sid):
            session = real_load(cls, sid)
            if threading.current_thread().name == self.thread_name:
                self.loads += 1
                if self.loads == 1:
                    self.loaded.set()
                    assert self.resume.wait(10), "test never resumed the late reader"
            return session

        monkeypatch.setattr(models.Session, "load", classmethod(_load))


def _seed_session(models, session_id: str):
    session = _five_message_sidecar(session_id)
    session.save()
    models.SESSIONS[session_id] = session
    return session


def _run_mutation_with_a_late_reader(
    monkeypatch, models, session_id, barrier, mutate
):
    """Drive *mutate* (retry/undo) while a full read finishes AFTER the save.

    The reader starts inside ``Session.save`` -- a seam that exists on master
    -- so the ordering is deterministic: save runs after the in-memory shrink
    but before the truncated transcript is durable, so the sidecar still holds
    the OLD transcript when the reader reads it. The reader then publishes
    only after the save and the republish have completed.
    """
    results: dict = {}
    started = []

    def _read():
        try:
            results["session"] = models.get_session(session_id)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion
            results["error"] = exc

    real_save = models.Session.save

    def _save_hook(self, *args, **kwargs):
        if str(getattr(self, "session_id", "")) == session_id and not started:
            started.append(True)
            reader = threading.Thread(target=_read, name=barrier.thread_name)
            reader.start()
            assert barrier.loaded.wait(10), "the reader never reached the sidecar read"
        return real_save(self, *args, **kwargs)

    monkeypatch.setattr(models.Session, "save", _save_hook)
    mutate(session_id)
    return results


def _assert_removed_reply_stays_removed(models, session_id: str, label: str):
    """Three checks: the cache, the next full read, and disk after a re-save."""
    # 1) The cache must still hold the shortened session.
    with models.LOCK:
        cached = models.SESSIONS.get(session_id)
    assert cached is not None, f"{label}: the session vanished from the cache"
    cached_contents = [m["content"] for m in (cached.messages or [])]
    assert "OLD-A2" not in cached_contents, (
        f"{label}: the cache holds the removed reply again: {cached_contents}"
    )
    assert cached_contents == ["q1", "a1", "partial"], (
        f"{label}: the cache is not the shortened session: {cached_contents}"
    )

    # 2) The next full read must not resurrect the removed reply.
    after = models.get_session(session_id)
    after_contents = [m["content"] for m in (after.messages or [])]
    assert "OLD-A2" not in after_contents, (
        f"{label}: the next full read resurrected the removed reply: {after_contents}"
    )
    assert after_contents == ["q1", "a1", "partial"], (
        f"{label}: the next full read is not the shortened session: {after_contents}"
    )

    # 3) Saving that read result and re-reading from disk must not bring the
    #    reply back on disk either (the "next save writes it to disk again"
    #    half of the issue).
    after.save()
    reloaded = models.Session.load(session_id)
    assert reloaded is not None
    disk_contents = [m["content"] for m in (reloaded.messages or [])]
    assert "OLD-A2" not in disk_contents, (
        f"{label}: the removed reply came back on disk: {disk_contents}"
    )
    assert disk_contents == ["q1", "a1", "partial"], (
        f"{label}: the sidecar is not the shortened transcript: {disk_contents}"
    )


def test_retry_with_a_late_concurrent_read_does_not_restore_removed_reply(
    monkeypatch, tmp_path
):
    """#9029 second race: the concurrent full read finishes AFTER retry's save.

    The reader takes the cache-hit reload path (the cached object is shorter
    than the sidecar, so the freshness check demands a reload), reads the OLD
    file, and publishes it after retry already republished the shortened
    object. The removed reply must not come back.
    """
    import api.session_ops as session_ops

    models = _prepare_session_dir(monkeypatch, tmp_path, "retrylate")
    _seed_session(models, "retrylate")

    barrier = _LateReaderBarrier(monkeypatch, "late-reader-retry")
    results = _run_mutation_with_a_late_reader(
        monkeypatch, models, "retrylate", barrier, session_ops.retry_last
    )

    # Let the reader publish its stale snapshot over the republished object.
    barrier.resume.set()
    assert barrier.resume.is_set()
    reader = [t for t in threading.enumerate() if t.name == barrier.thread_name]
    for thread in reader:
        thread.join(10)
        assert not thread.is_alive(), "the late reader never finished"
    assert "error" not in results, f"the late reader raised: {results.get('error')}"

    _assert_removed_reply_stays_removed(
        models, "retrylate", "retry with a late concurrent read"
    )


def test_undo_with_a_late_concurrent_read_does_not_restore_removed_reply(
    monkeypatch, tmp_path
):
    """Same reversed order for undo_last (#9029)."""
    import api.session_ops as session_ops

    models = _prepare_session_dir(monkeypatch, tmp_path, "undolate")
    _seed_session(models, "undolate")

    barrier = _LateReaderBarrier(monkeypatch, "late-reader-undo")
    results = _run_mutation_with_a_late_reader(
        monkeypatch, models, "undolate", barrier, session_ops.undo_last
    )

    barrier.resume.set()
    reader = [t for t in threading.enumerate() if t.name == barrier.thread_name]
    for thread in reader:
        thread.join(10)
        assert not thread.is_alive(), "the late reader never finished"
    assert "error" not in results, f"the late reader raised: {results.get('error')}"

    _assert_removed_reply_stays_removed(
        models, "undolate", "undo with a late concurrent read"
    )


def test_a_read_that_finishes_before_the_save_still_sees_the_old_transcript(
    monkeypatch, tmp_path
):
    """Control group: the pre-save semantics must not change.

    A full read that lands BEFORE retry's save is durable legitimately sees
    the old transcript -- the removal is not persisted yet. The fix must not
    turn that into a stale-cache rejection or an exception.
    """
    import api.session_ops as session_ops

    models = _prepare_session_dir(monkeypatch, tmp_path, "presave")

    _seed_session(models, "presave")
    seen = models.get_session("presave")
    contents = [m["content"] for m in (seen.messages or [])]
    assert "OLD-A2" in contents, (
        "a read before the save must still serve the on-disk transcript: "
        f"{contents}"
    )

    session_ops.retry_last("presave")
    after = models.get_session("presave")
    after_contents = [m["content"] for m in (after.messages or [])]
    assert "OLD-A2" not in after_contents, after_contents


def test_a_concurrent_non_transcript_write_does_not_serve_older_messages(
    monkeypatch, tmp_path
):
    """#9229 follow-up: a concurrent write that does NOT change the transcript
    must not make the reader fall back to older cached messages.

    A reasoning-effort pick rewrites the sidecar without touching the
    transcript, but it still bumps the sidecar write count. The read then
    knows its snapshot is stale, but the resident object is still BEHIND the
    sidecar (it holds fewer messages), so serving the resident would return
    older messages than the sidecar holds -- and saving that object could
    erase the newer ones.
    """
    models = _prepare_session_dir(monkeypatch, tmp_path, "effortrace")

    def _msg(role, content, ts, mid):
        return {"id": mid, "role": role, "content": content, "timestamp": ts}

    # The cache holds 5 messages.
    cached = models.Session(
        session_id="effortrace",
        messages=[
            _msg("user", "q1", 1.0, "u1"),
            _msg("assistant", "a1", 2.0, "a1"),
            _msg("assistant", "partial", 2.5, "p1"),
            _msg("user", "q2", 3.0, "u2"),
            _msg("assistant", "A2", 4.0, "a2"),
        ],
    )
    cached.save()
    models.SESSIONS["effortrace"] = cached

    # Another writer persists two MORE messages: the sidecar now holds 7 and
    # the cache still holds 5, so the cached object genuinely lags the disk.
    other = models.Session.load("effortrace")
    other.messages = other.messages + [
        _msg("user", "q3", 5.0, "u3"),
        _msg("assistant", "A3", 6.0, "a3"),
    ]
    other.save()
    models.SESSIONS["effortrace"] = cached

    # During the read, ANOTHER thread makes a non-transcript write: it bumps
    # the write count but leaves the messages alone.
    real_load = models.Session.load.__func__

    def _load(cls, sid):
        session = real_load(cls, sid)
        if sid == "effortrace" and threading.current_thread().name == "effort-reader":
            def _writer():
                models.set_session_reasoning_effort("effortrace", "high")

            thread = threading.Thread(target=_writer, name="effort-writer")
            thread.start()
            thread.join(10)
        return session

    monkeypatch.setattr(models.Session, "load", classmethod(_load))

    results: dict = {}

    def _read():
        try:
            results["session"] = models.get_session("effortrace")
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion
            results["error"] = exc

    reader = threading.Thread(target=_read, name="effort-reader")
    reader.start()
    reader.join(10)
    assert not reader.is_alive(), "the reader never finished"
    assert "error" not in results, f"the reader raised: {results.get('error')}"

    contents = [m["content"] for m in (results["session"].messages or [])]
    assert "q3" in contents and "A3" in contents, (
        "a concurrent write that did not change the transcript made the read "
        f"serve older messages than the sidecar holds: {contents}"
    )
    assert len(contents) == 7, contents

    # The next full read must still see all seven, and the cache must hold
    # them too -- a stale resident must not survive the read.
    with models.LOCK:
        cached_now = models.SESSIONS.get("effortrace")
    assert cached_now is not None
    cached_contents = [m["content"] for m in (cached_now.messages or [])]
    assert "q3" in cached_contents and "A3" in cached_contents, (
        f"the cache kept the stale transcript: {cached_contents}"
    )

    # Greptile P1: the concurrent effort pick must survive the read too. The
    # reader's snapshot was taken before the pick, so publishing it would roll
    # the cached setting back even though the sidecar already holds the new one.
    assert results["session"].reasoning_effort == "high", (
        "the read published a snapshot taken before the concurrent effort "
        f"pick: reasoning_effort={results['session'].reasoning_effort!r}"
    )
    assert cached_now.reasoning_effort == "high", (
        "the cache kept the pre-pick reasoning setting: "
        f"{cached_now.reasoning_effort!r}"
    )


def test_a_conflicting_reload_with_no_resident_serves_the_newer_transcript(
    monkeypatch, tmp_path
):
    """#9229 gate blocker: a conflicting reload must never hand back the
    pre-reload object when the cache entry is gone.

    The cache holds a four-message resident and the sidecar six. The reader
    reloads; while its load is in flight another thread commits a field-only
    write and evicts the entry through a real cold load of a second session
    (cache cap 1), so by the time the reader takes LOCK there is no resident
    to compare against. Returning the pre-reload object serves four messages
    while disk holds six -- the shape that let a later undo truncate the
    wrong turn. The read must re-read like the cold-load path instead.
    """
    models = _prepare_session_dir(monkeypatch, tmp_path, "nores")

    resident = models.Session(
        session_id="nores",
        messages=[
            _msg("user", "q1", 1.0, "u1"),
            _msg("assistant", "a1", 2.0, "a1"),
            _msg("user", "q2", 3.0, "u2"),
            _msg("assistant", "a2", 4.0, "a2"),
        ],
    )
    resident.save()
    models.SESSIONS["nores"] = resident

    # A six-message sidecar committed through a second object.
    other = models.Session.load("nores")
    other.messages = other.messages + [
        _msg("user", "q3", 5.0, "u3"),
        _msg("assistant", "a3", 6.0, "a3"),
    ]
    other.save()

    # A second session, so the real LRU eviction has something to load.
    evictor = models.Session(
        session_id="evictor", messages=[_msg("user", "e1", 0.5, "e1")]
    )
    evictor.save()

    # Real eviction, cap 1: cold-loading the second session pushes the target
    # out of the cache, so the reload finds no resident.
    monkeypatch.setattr(models._cfg, "get_sessions_cache_max", lambda: 1)

    real_load = models.Session.load.__func__
    fired = []

    def _load(cls, sid):
        session = real_load(cls, sid)
        if (
            sid == "nores"
            and threading.current_thread().name == "no-resident-reader"
            and not fired
        ):
            fired.append(True)

            def _writer_and_eviction():
                models.set_session_reasoning_effort("nores", "high")
                models.get_session("evictor")  # cold load -> publish -> cap eviction

            thread = threading.Thread(
                target=_writer_and_eviction, name="no-resident-writer"
            )
            thread.start()
            thread.join(10)
            assert not thread.is_alive(), "the concurrent writer/eviction never finished"
            with models.LOCK:
                assert models.SESSIONS.get("nores") is None, (
                    "the eviction did not run, so the no-resident branch was "
                    "never exercised"
                )
        return session

    monkeypatch.setattr(models.Session, "load", classmethod(_load))

    results: dict = {}

    def _read():
        try:
            results["session"] = models.get_session("nores")
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion
            results["error"] = exc

    reader = threading.Thread(target=_read, name="no-resident-reader")
    reader.start()
    reader.join(10)
    assert not reader.is_alive(), "the reader never finished"
    assert "error" not in results, f"the reader raised: {results.get('error')}"

    contents = [m["content"] for m in (results["session"].messages or [])]
    assert contents == ["q1", "a1", "q2", "a2", "q3", "a3"], (
        "a conflicting reload with no resident served the pre-reload object "
        f"instead of re-reading: {contents}"
    )


def test_undo_with_a_conflicting_reload_and_eviction_undoes_the_right_turn(
    monkeypatch, tmp_path
):
    """Gate's second schedule: the wrong turn must not be the one undone.

    With a four-message resident and a six-message sidecar, a full read that
    loses its cache entry to a concurrent write plus eviction used to hand
    undo the stale four-message object, so undo removed q2/a2 instead of
    q3/a3 and then saved the shorter transcript over the longer sidecar.
    """
    import api.session_ops as session_ops

    models = _prepare_session_dir(monkeypatch, tmp_path, "undonores")

    resident = models.Session(
        session_id="undonores",
        messages=[
            _msg("user", "q1", 1.0, "u1"),
            _msg("assistant", "a1", 2.0, "a1"),
            _msg("user", "q2", 3.0, "u2"),
            _msg("assistant", "a2", 4.0, "a2"),
        ],
    )
    resident.save()
    models.SESSIONS["undonores"] = resident

    other = models.Session.load("undonores")
    other.messages = other.messages + [
        _msg("user", "q3", 5.0, "u3"),
        _msg("assistant", "a3", 6.0, "a3"),
    ]
    other.save()

    evictor = models.Session(
        session_id="undoevictor", messages=[_msg("user", "e1", 0.5, "e1")]
    )
    evictor.save()

    monkeypatch.setattr(models._cfg, "get_sessions_cache_max", lambda: 1)

    real_load = models.Session.load.__func__
    armed = []
    fired = []

    def _load(cls, sid):
        session = real_load(cls, sid)
        if (
            sid == "undonores"
            and armed
            and not fired
            and threading.current_thread() is threading.main_thread()
        ):
            fired.append(True)

            def _writer_and_eviction():
                models.set_session_reasoning_effort("undonores", "high")
                models.get_session("undoevictor")

            thread = threading.Thread(
                target=_writer_and_eviction, name="undo-no-resident-writer"
            )
            thread.start()
            thread.join(10)
            assert not thread.is_alive(), "the concurrent writer/eviction never finished"
            with models.LOCK:
                assert models.SESSIONS.get("undonores") is None, (
                    "the eviction did not run, so the no-resident branch was "
                    "never exercised"
                )
        return session

    monkeypatch.setattr(models.Session, "load", classmethod(_load))

    # Everything is seeded; from here on the reader path may be exercised.
    armed.append(True)
    session_ops.undo_last("undonores")

    on_disk = models.Session.load("undonores")
    contents = [m["content"] for m in (on_disk.messages or [])]
    assert contents == ["q1", "a1", "q2", "a2"], (
        f"undo removed the wrong turn after a conflicting reload: {contents}"
    )


# ---------------------------------------------------------------------------
# Gate round 3: the resolved session state and the canonical cache entry must
# be the SAME object. A reload that loses a race may neither hand back a
# snapshot the cache does not hold (a mutation would shrink a non-canonical
# object) nor publish a pre-shrink snapshot the sidecar has already moved
# past (that resurrects the removed reply, and the next save makes it durable).
# ---------------------------------------------------------------------------


def _six_message_sidecar(session_id: str):
    from api.models import Session

    return Session(
        session_id=session_id,
        messages=[
            _msg("user", "q1", 1.0, "u1"),
            _msg("assistant", "a1", 2.0, "a1"),
            _msg("user", "q2", 3.0, "u2"),
            _msg("assistant", "a2", 4.0, "a2"),
            _msg("user", "q3", 5.0, "u3"),
            _msg("assistant", "a3", 6.0, "a3"),
        ],
    )


def _seed_lagging_cache(models, session_id: str):
    """Cache four messages, sidecar six: a full read must reload."""
    resident = models.Session(
        session_id=session_id, messages=_six_message_sidecar(session_id).messages[:4]
    )
    resident.save()
    models.SESSIONS[session_id] = resident
    other = models.Session.load(session_id)
    other.messages = _six_message_sidecar(session_id).messages
    other.save()
    models.SESSIONS[session_id] = resident
    return resident


def test_selector_only_control_serves_the_newer_sidecar(monkeypatch, tmp_path):
    """Selector-only control: with no concurrent mutation, the resolver must
    serve the sidecar's newer transcript instead of the lagging cache.

    This is the control the gate-regression tests below are measured against:
    it proves the fixture's lag is real and the selector path alone is sound,
    so neither regression can pass by serving a synthetic or unreadable
    snapshot.
    """
    models = _prepare_session_dir(monkeypatch, tmp_path, "selectoronly")
    _seed_lagging_cache(models, "selectoronly")

    resolved = models.get_session("selectoronly")
    contents = [m["content"] for m in (resolved.messages or [])]
    assert contents == ["q1", "a1", "q2", "a2", "q3", "a3"], (
        f"the selector served the lagging cache instead of the sidecar: {contents}"
    )
    with models.LOCK:
        cached = models.SESSIONS.get("selectoronly")
    assert cached is resolved, (
        "the selector returned an object the cache does not hold: a mutation "
        "consumer would shrink a non-canonical snapshot"
    )


def test_a_conflicting_reload_that_fails_keeps_resolved_state_canonical(
    monkeypatch, tmp_path
):
    """Gate round 3: a reload that raises must not return an unpublished snapshot.

    The cache holds four messages and the sidecar six. The reader reloads; the
    first load succeeds and another thread makes a field-only write, so the
    reload retries -- and the retry raises. The resolver already knows the
    pre-reload object lags the sidecar, so it keeps the reloaded snapshot, but
    it must also make that snapshot canonical: returning six messages while
    the cache still holds the four-message object is exactly the split state
    that lets the next mutation shrink and save the wrong transcript.
    """
    models = _prepare_session_dir(monkeypatch, tmp_path, "reloadraise")
    _seed_lagging_cache(models, "reloadraise")

    real_load = models.Session.load.__func__
    reads = {"count": 0}

    def _load(cls, sid):
        session = real_load(cls, sid)
        if (
            sid == "reloadraise"
            and threading.current_thread().name == "reload-raise-reader"
        ):
            reads["count"] += 1
            if reads["count"] == 1:
                def _field_writer():
                    models.set_session_reasoning_effort("reloadraise", "high")

                writer = threading.Thread(
                    target=_field_writer, name="reload-raise-writer"
                )
                writer.start()
                writer.join(10)
                assert not writer.is_alive(), "the concurrent writer never finished"
            elif reads["count"] == 2:
                raise RuntimeError("injected fault after a successful reload")
        return session

    monkeypatch.setattr(models.Session, "load", classmethod(_load))

    results: dict = {}

    def _read():
        try:
            results["session"] = models.get_session("reloadraise")
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion
            results["error"] = exc

    reader = threading.Thread(target=_read, name="reload-raise-reader")
    reader.start()
    reader.join(10)
    assert not reader.is_alive(), "the reader never finished"
    assert "error" not in results, f"the reader raised: {results.get('error')}"

    resolved = results["session"]
    contents = [m["content"] for m in (resolved.messages or [])]
    assert contents == ["q1", "a1", "q2", "a2", "q3", "a3"], (
        f"the failed reload served the lagging snapshot: {contents}"
    )
    with models.LOCK:
        cached = models.SESSIONS.get("reloadraise")
    assert cached is resolved, (
        "the resolver returned a snapshot the canonical cache does not hold: "
        f"resolved={[m['content'] for m in resolved.messages or []]}, "
        f"cached={[m['content'] for m in (cached.messages or [])] if cached else None}"
    )


def test_every_attempt_overtaken_never_republishes_a_pre_shrink_snapshot(
    monkeypatch, tmp_path
):
    """Gate round 3: durable history preservation when every reread is overtaken.

    The cache holds four messages and the sidecar six. Every reread loses its
    race: the first two against field-only writes, the last against a real
    retry-style shrink+save, together with the detach retry/undo perform. The
    snapshot the reader holds still carries the removed turn, so publishing it
    puts the reply back in the cache -- and the next save writes it to disk,
    undoing the user's retry. The resolver must publish the durable state
    instead.
    """
    models = _prepare_session_dir(monkeypatch, tmp_path, "alltaken")
    _seed_lagging_cache(models, "alltaken")

    real_load = models.Session.load.__func__
    reads = {"count": 0}

    def _load(cls, sid):
        session = real_load(cls, sid)
        if sid == "alltaken" and threading.current_thread().name == "all-taken-reader":
            reads["count"] += 1
            attempt = reads["count"]
            if attempt > 3:
                return session

            def _writer():
                if attempt in (1, 2):
                    models.set_session_reasoning_effort("alltaken", "high")
                else:
                    shrunk = models.Session.load("alltaken")
                    last_user = max(
                        i for i, m in enumerate(shrunk.messages)
                        if m.get("role") == "user"
                    )
                    shrunk.messages = shrunk.messages[:last_user]
                    shrunk.save()
                with models.LOCK:
                    # retry/undo drop the entry in the same critical section
                    # that publishes the shrink; no republish has happened yet.
                    models.SESSIONS.pop("alltaken", None)

            writer = threading.Thread(target=_writer, name="all-taken-writer")
            writer.start()
            writer.join(10)
            assert not writer.is_alive(), "the concurrent writer never finished"
        return session

    monkeypatch.setattr(models.Session, "load", classmethod(_load))

    results: dict = {}

    def _read():
        try:
            results["session"] = models.get_session("alltaken")
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion
            results["error"] = exc

    reader = threading.Thread(target=_read, name="all-taken-reader")
    reader.start()
    reader.join(10)
    assert not reader.is_alive(), "the reader never finished"
    assert "error" not in results, f"the reader raised: {results.get('error')}"

    # The retry removed q3/a3 from the durable transcript. Nothing may put
    # them back: not the cache, and not a later save of whatever the reader
    # resolved.
    with models.LOCK:
        cached = models.SESSIONS.get("alltaken")
    if cached is not None:
        cached_contents = [m["content"] for m in (cached.messages or [])]
        assert "q3" not in cached_contents and "a3" not in cached_contents, (
            f"the overtaken reload republished the removed turn: {cached_contents}"
        )

    resolved = results["session"]
    resolved_contents = [m["content"] for m in (resolved.messages or [])]
    assert "q3" not in resolved_contents and "a3" not in resolved_contents, (
        f"the overtaken reload served the removed turn: {resolved_contents}"
    )

    resolved.save()
    on_disk = models.Session.load("alltaken")
    disk_contents = [m["content"] for m in (on_disk.messages or [])]
    assert "q3" not in disk_contents and "a3" not in disk_contents, (
        f"the removed turn came back on disk: {disk_contents}"
    )

# ---------------------------------------------------------------------------
# Gate round 4: the resolved session state and the canonical state the
# mutation consumers use must be the SAME object.
#
# The certificate symptom: after retry/undo the reader saw the wrong message
# count, and undo removed the wrong turn. Both come from one split: the
# resolver hands back an object while the cache holds another, and the
# mutation consumer -- which re-binds to SESSIONS -- shrinks and saves a
# transcript that is not the resolved one.
#
# The schedule below produces the split: the cache starts EMPTY, so a full
# read takes the cold path, and a concurrent writer keeps committing a new
# sidecar version while the read is in flight. The reader's snapshot is
# overtaken, the cache ends up holding the writer's newer object, and the
# reader is handed the object it read -- a different one.
#
# The controls pin the three single-variable legs (concurrent read only,
# retry only, undo only) so a regression can be attributed to one schedule.
# ---------------------------------------------------------------------------


def _expected_after_removing_the_last_user_turn(resolved):
    """The transcript a mutation must leave behind for the reader it served.

    retry_last and undo_last both cut the session at the last VISIBLE user
    turn: everything from that turn onwards goes, everything before it
    stays. The expectation is derived from the transcript the reader was
    served, so the assertion states the invariant directly: the mutation
    must act on the transcript the reader saw.
    """
    messages = resolved.messages or []
    last_user_idx = None
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "user":
            last_user_idx = i
            break
    assert last_user_idx is not None, "the resolved transcript has no user turn"
    return [m["content"] for m in messages[:last_user_idx]]


def _seed_cold_session(models, session_id: str):
    """A four-row sidecar and an EMPTY cache: the next full read is cold."""
    from api.models import Session

    session = Session(
        session_id=session_id,
        messages=[
            _msg("user", "q1", 1.0, "u1"),
            _msg("assistant", "a1", 2.0, "a1"),
            _msg("user", "q2", 3.0, "u2"),
            _msg("assistant", "a2", 4.0, "a2"),
        ],
    )
    session.save()
    models.SESSIONS.pop(session_id, None)
    return session


def _arm_overtaking_writer(monkeypatch, models, session_id: str):
    """A writer that commits a new sidecar version after every read.

    It appends one row, so the sidecar only ever grows, and it publishes
    its own object into the cache -- the shape that leaves the reader
    holding a snapshot the cache no longer holds.
    """
    real_load = models.Session.load.__func__
    counter = {"n": 0}

    def _load(cls, sid):
        session = real_load(cls, sid)
        if (
            sid == session_id
            and threading.current_thread().name == "split-reader"
            and counter["n"] <= models._COLD_PUBLISH_ATTEMPTS
        ):
            counter["n"] += 1
            n = counter["n"]

            def _writer():
                other = models.Session.load(session_id)
                other.messages = other.messages + [
                    _msg("user", f"extra{n}", 10.0 + n, f"x{n}")
                ]
                other.save()
                with models.LOCK:
                    models.SESSIONS[session_id] = other

            writer = threading.Thread(target=_writer, name="split-writer")
            writer.start()
            writer.join(10)
            assert not writer.is_alive(), "the concurrent writer never finished"
        return session

    monkeypatch.setattr(models.Session, "load", classmethod(_load))
    return counter


def _run_split_read(monkeypatch, models, session_id: str):
    """A cold full read that loses its race to the overtaking writer."""
    counter = _arm_overtaking_writer(monkeypatch, models, session_id)
    results: dict = {}

    def _read():
        try:
            results["session"] = models.get_session(session_id)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion
            results["error"] = exc

    reader = threading.Thread(target=_read, name="split-reader")
    reader.start()
    reader.join(15)
    assert not reader.is_alive(), "the reader never finished"
    assert "error" not in results, f"the reader raised: {results.get('error')}"
    return results["session"], counter


def test_control_concurrent_read_only_serves_the_canonical_object(
    monkeypatch, tmp_path
):
    """Control 1 -- concurrent read only: no mutation runs.

    The reader must serve the object the canonical cache holds, so the
    message count it reports is the one a mutation would act on.
    """
    models = _prepare_session_dir(monkeypatch, tmp_path, "ctl-split")
    _seed_cold_session(models, "ctl-split")

    resolved, _counter = _run_split_read(monkeypatch, models, "ctl-split")

    with models.LOCK:
        canonical = models.SESSIONS.get("ctl-split")
    assert canonical is not None, "the session vanished from the cache"
    resolved_contents = [m["content"] for m in (resolved.messages or [])]
    canonical_contents = [m["content"] for m in (canonical.messages or [])]
    assert resolved is canonical, (
        "the concurrent read served an object the canonical cache does not "
        f"hold: resolved={resolved_contents}, "
        f"canonical={canonical_contents}"
    )
    assert resolved_contents == canonical_contents, (
        f"the reader saw a different transcript than the cache: "
        f"{resolved_contents} vs {canonical_contents}"
    )


def test_control_retry_only_undoes_the_last_turn(monkeypatch, tmp_path):
    """Control 2 -- retry only: no concurrent read runs.

    Retry must remove the last user turn and keep the rest on disk.
    """
    import api.session_ops as session_ops

    models = _prepare_session_dir(monkeypatch, tmp_path, "ctl-retry")
    _seed_cold_session(models, "ctl-retry")

    result = session_ops.retry_last("ctl-retry")
    assert result["removed_count"] == 2, result

    on_disk = models.Session.load("ctl-retry")
    contents = [m["content"] for m in (on_disk.messages or [])]
    assert contents == ["q1", "a1"], (
        f"retry without concurrency removed the wrong turn: {contents}"
    )


def test_control_undo_only_undoes_the_last_turn(monkeypatch, tmp_path):
    """Control 3 -- undo only: no concurrent read runs.

    Undo must remove the last user turn and keep the rest on disk.
    """
    import api.session_ops as session_ops

    models = _prepare_session_dir(monkeypatch, tmp_path, "ctl-undo")
    _seed_cold_session(models, "ctl-undo")

    result = session_ops.undo_last("ctl-undo")
    assert result["removed_count"] == 2, result

    on_disk = models.Session.load("ctl-undo")
    contents = [m["content"] for m in (on_disk.messages or [])]
    assert contents == ["q1", "a1"], (
        f"undo without concurrency removed the wrong turn: {contents}"
    )


def test_a_split_read_serves_the_canonical_transcript(monkeypatch, tmp_path):
    """Gate round 4: the reader must serve the canonical object.

    The cold read's snapshot is overtaken by the writer, so the cache holds
    a newer object. The resolver must serve THAT object, not the snapshot it
    read: the message count the caller sees is the count a mutation
    consumer will act on.
    """
    models = _prepare_session_dir(monkeypatch, tmp_path, "splitread")
    _seed_cold_session(models, "splitread")

    resolved, counter = _run_split_read(monkeypatch, models, "splitread")
    assert counter["n"] >= 2, (
        "the writer never ran twice, so the read was never overtaken and the "
        "split schedule was not exercised"
    )

    with models.LOCK:
        canonical = models.SESSIONS.get("splitread")
    assert canonical is not None, "the session vanished from the cache"
    resolved_contents = [m["content"] for m in (resolved.messages or [])]
    canonical_contents = [m["content"] for m in (canonical.messages or [])]
    assert resolved is canonical, (
        "the resolver served an object the canonical cache does not hold: "
        f"resolved={resolved_contents}, canonical={canonical_contents}"
    )
    assert len(resolved_contents) == len(canonical_contents), (
        f"the reader saw {len(resolved_contents)} messages while the cache "
        f"holds {len(canonical_contents)}"
    )


def test_retry_after_a_split_read_undoes_the_turn_the_reader_saw(
    monkeypatch, tmp_path
):
    """Gate round 4: retry after a split read must remove the right turn.

    The mutation consumer re-binds to SESSIONS, so it shrinks the canonical
    object. When the reader was served that same object, the turn it
    removed is the turn the reader was looking at.
    """
    import api.session_ops as session_ops

    models = _prepare_session_dir(monkeypatch, tmp_path, "splitretry")
    _seed_cold_session(models, "splitretry")

    resolved, _counter = _run_split_read(monkeypatch, models, "splitretry")
    resolved_contents = [m["content"] for m in (resolved.messages or [])]

    expected = _expected_after_removing_the_last_user_turn(resolved)

    result = session_ops.retry_last("splitretry")
    assert result["removed_count"] == len(resolved_contents) - len(expected), (
        f"retry removed {result['removed_count']} rows instead of the last "
        "turn: it shrank a transcript that was not the resolved one "
        f"({resolved_contents})"
    )
    on_disk = models.Session.load("splitretry")
    disk_contents = [m["content"] for m in (on_disk.messages or [])]
    assert disk_contents == expected, (
        f"retry after a split read removed the wrong turn: {disk_contents} "
        f"(the reader saw {resolved_contents}, expected {expected})"
    )


def test_undo_after_a_split_read_removes_the_turn_the_reader_saw(
    monkeypatch, tmp_path
):
    """Gate round 4: undo after a split read must remove the right turn.

    This is the certificate's second symptom: undo removed a turn other
    than the one the reader was looking at.
    """
    import api.session_ops as session_ops

    models = _prepare_session_dir(monkeypatch, tmp_path, "splitundo")
    _seed_cold_session(models, "splitundo")

    resolved, _counter = _run_split_read(monkeypatch, models, "splitundo")
    resolved_contents = [m["content"] for m in (resolved.messages or [])]

    expected = _expected_after_removing_the_last_user_turn(resolved)

    result = session_ops.undo_last("splitundo")
    assert result["removed_count"] == len(resolved_contents) - len(expected), (
        f"undo removed {result['removed_count']} rows instead of the last "
        "turn: it shrank a transcript that was not the resolved one "
        f"({resolved_contents})"
    )
    on_disk = models.Session.load("splitundo")
    disk_contents = [m["content"] for m in (on_disk.messages or [])]
    assert disk_contents == expected, (
        f"undo after a split read removed the wrong turn: {disk_contents} "
        f"(the reader saw {resolved_contents}, expected {expected})"
    )
