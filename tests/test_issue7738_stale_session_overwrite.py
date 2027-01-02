"""Regression coverage for issue #7738 — stale evicted Session object can
overwrite a newer save in /api/session/rename (and the same-shape handlers
/api/session/move and /api/session/archive).

Root cause: the handlers resolved the canonical Session object OUTSIDE the
per-session lock. Between the resolve and the lock acquire, count-cap eviction
(``_evict_sessions_over_cap``) could drop that clean, persisted object from
``SESSIONS``. A second writer (e.g. ``/api/session/draft``) would then call
``get_session()``, get a *fresh* object from disk, mutate it and save it.
When the first handler finally took the lock, it saved its detached, stale
object, and every field the second writer changed silently reverted on disk.

The fix mirrors the existing pattern in
``_persist_generated_session_title`` (api/routes.py): re-resolve the canonical
session INSIDE the lock (``SESSIONS.get(sid)`` → ``Session.load(sid)``
fallback → ``_ensure_full_session_before_mutation``), then apply the
mutation and save the FRESH object. The 404 / 403 contracts are still
served from the outside-resolve path so the responses are unchanged.

These tests simulate the race deterministically by monkeypatching
``_get_or_materialize_session`` to return a STALE object and, when the lock
acquire fires, replacing the SESSIONS entry with a NEWER object (mirroring
the eviction + reload that the second writer would do on master). The
postcondition the fix guarantees: the FRESH (newer) object's other-field
mutations survive the rename's save().
"""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest

import api.models as models
import api.routes as routes
from api.models import SESSIONS, Session


# ---------------------------------------------------------------------------
# Test helpers (mirrors tests/test_issue2057_worktree_lifecycle.py)
# ---------------------------------------------------------------------------


class _FakeHandler:
    """Minimal BaseHTTPRequestHandler stand-in for handle_post() direct calls.

    handle_post() / bad() / j() only need handler.send_response, send_header,
    end_headers. CSRF + read_body + j are monkeypatched in _capture_post.
    """

    def __init__(self, body: bytes = b"{}"):
        self.headers = {
            "Content-Length": str(len(body)),
            "Content-Type": "application/json",
        }
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.client_address = ("127.0.0.1", 12345)

    def send_response(self, status):  # noqa: D401 — protocol stub
        self.status = status

    def send_header(self, key, value):  # noqa: D401 — protocol stub
        pass

    def end_headers(self):  # noqa: D401 — protocol stub
        pass

    def _safe_webui_print(self, *args, **kwargs):  # noqa: D401 — protocol stub
        # The real handler's journal print. /api/session/draft calls it for a
        # request over 200 ms; a draft whose lock window runs a nested pick
        # crosses that on a slow runner (CI 3.13 shard 2, PR #8253).
        pass


def _capture_post(monkeypatch, body):
    """Wire up the standard ``handle_post`` bypass shims and return a recorder.

    Mirrors ``tests/test_issue2057_worktree_lifecycle.py::_capture_post``.
    """
    captured: dict = {}
    monkeypatch.setattr(routes, "_check_csrf", lambda handler: True)
    monkeypatch.setattr(routes, "read_body", lambda handler: body)

    def _j(handler, payload, status=200, extra_headers=None, **_kw):
        captured["payload"] = payload
        captured["status"] = status
        return True

    def _bad(handler, msg, status=400, **_kw):
        captured["payload"] = {"error": msg}
        captured["status"] = status
        return True

    monkeypatch.setattr(routes, "j", _j)
    monkeypatch.setattr(routes, "bad", _bad)
    return captured


def _isolate_session_store(tmp_path, monkeypatch):
    """Point api.models and api.routes at an isolated session dir for the test.

    Mirrors ``tests/test_issue2057_worktree_lifecycle.py::_isolate_session_store``.
    """
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    index_file = session_dir / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(routes, "SESSION_DIR", session_dir)
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", index_file)
    SESSIONS.clear()
    return session_dir


def _load_disk_session(session_dir, sid):
    """Read the on-disk sidecar for ``sid`` and return the parsed JSON dict."""
    path = session_dir / f"{sid}.json"
    return json.loads(path.read_text(encoding="utf-8"))


class _SwapLock:
    """Proxy around a real ``threading.Lock`` whose ``acquire`` swaps the
    SESSIONS entry for ``swap_with`` just before delegating.

    Mirrors the threading.Lock interface used by the handlers
    (``acquire`` / ``release`` / ``__enter__`` / ``__exit__`` /
    ``locked``) so the ``with _swap_lock:`` form continues to work.

    Why not monkeypatch ``lock.acquire``? ``_thread.lock``'s ``acquire`` is
    a C-implemented read-only slot on Python <3.13. Wrapping the lock
    object is the only way to inject the swap deterministically.
    """

    def __init__(self, inner, sid, swap_with):
        self._inner = inner
        self._sid = sid
        self._swap_with = swap_with

    def acquire(self, *args, **kwargs):
        # Replace the SESSIONS entry just before the lock is taken. This
        # stands in for a concurrent writer having evicted+reloaded+mutated
        # the session in the window between the outside resolve and our
        # lock acquire (the exact race #7738 names).
        SESSIONS[self._sid] = self._swap_with
        return self._inner.acquire(*args, **kwargs)

    def release(self):
        self._inner.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()

    @property
    def locked(self):
        return self._inner.locked


class _DropLock:
    """Proxy whose ``acquire`` evicts the SESSIONS entry entirely before
    delegating, exercising the Session.load(sid) fallback branch in the
    fix. Used for the "fully evicted, no resident copy" regression test.
    """

    def __init__(self, inner, sid):
        self._inner = inner
        self._sid = sid

    def acquire(self, *args, **kwargs):
        SESSIONS.pop(self._sid, None)
        return self._inner.acquire(*args, **kwargs)

    def release(self):
        self._inner.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()

    @property
    def locked(self):
        return self._inner.locked


def _install_swap_lock(monkeypatch, sid, swap_with):
    """Replace ``routes._get_session_agent_lock`` with a factory that
    returns a _SwapLock (or _DropLock if ``swap_with is None``) proxy.
    """
    real_lock_factory = routes._get_session_agent_lock

    def _proxy_factory(value):
        lock = real_lock_factory(value)
        if swap_with is None:
            return _DropLock(lock, value)
        return _SwapLock(lock, value, swap_with)

    monkeypatch.setattr(routes, "_get_session_agent_lock", _proxy_factory)


def _stub_post_lock_side_effects(monkeypatch):
    """Stub the rename's post-lock side effects so the test stays focused
    on the stale-overwrite race itself.
    """
    monkeypatch.setattr(routes, "_sync_session_title_to_insights", lambda s, **_kw: None)
    monkeypatch.setattr(
        routes, "publish_session_list_changed", lambda *a, **kw: None,
    )


# ---------------------------------------------------------------------------
# /api/session/rename — the primary #7738 hot path
# ---------------------------------------------------------------------------


def _seed_stale_session(session_dir, sid, *, title, draft):
    """Persist a baseline on disk matching the stale object so
    Session.load(sid) finds the session, and return a STALE Session object
    the buggy code would resolve. ``stale.save()`` is what writes the
    on-disk baseline.
    """
    stale = Session(
        session_id=sid,
        title=title,
        workspace=str(session_dir.parent),
        messages=[{"role": "user", "content": "hi"}],
        composer_draft=draft,
    )
    stale.save()
    SESSIONS[sid] = stale
    return stale


def _make_newer_session(session_dir, sid, *, title, draft):
    """A fresh object that reflects what a concurrent writer would have
    produced after eviction+reload. Only the fields a different writer
    would mutate differ from the stale object — the rename target's own
    fields are the same.
    """
    return Session(
        session_id=sid,
        title=title,
        workspace=str(session_dir.parent),
        messages=[{"role": "user", "content": "hi"}],
        composer_draft=draft,
    )


def test_rename_handler_re_resolves_session_under_lock_to_avoid_stale_overwrite(
    tmp_path, monkeypatch,
):
    """#7738 primary regression: /api/session/rename must save the resident
    (newer) object, not the stale, evicted one.

    Pre-fix: the outside-resolved stale object was saved; the newer
    composer_draft value was silently clobbered back to the stale value.
    Post-fix: the inside-lock re-resolve picks up the newer object, the
    rename is applied to IT, and its (newer) composer_draft survives.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "stale-rename-1"
    body = {"session_id": sid, "title": "new_title"}
    captured = _capture_post(monkeypatch, body)

    stale = _seed_stale_session(
        session_dir, sid,
        title="old_title",
        draft={"text": "old draft", "files": ["old.txt"]},
    )
    newer = _make_newer_session(
        session_dir, sid,
        title="old_title",
        draft={"text": "new draft", "files": ["new.txt"]},
    )
    monkeypatch.setattr(
        routes, "_get_or_materialize_session", lambda value: stale,
    )
    _install_swap_lock(monkeypatch, sid, swap_with=newer)
    _stub_post_lock_side_effects(monkeypatch)

    result = routes.handle_post(
        _FakeHandler(b'{"session_id": "' + sid.encode() + b'", "title": "new_title"}'),
        SimpleNamespace(path="/api/session/rename"),
    )

    assert result is True, "rename handler must claim the request"
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    assert on_disk["title"] == "new_title", (
        f"rename must persist the new title; on-disk: {on_disk['title']!r}"
    )
    assert on_disk["composer_draft"] == {"text": "new draft", "files": ["new.txt"]}, (
        "rename save() must not clobber a newer field write by a concurrent "
        "writer — the resident (newer) object's composer_draft must survive "
        "on disk (issue #7738). Got stale-clobbered: "
        f"{on_disk['composer_draft']!r}"
    )


def test_rename_handler_falls_back_to_session_load_when_sessions_cache_empty(
    tmp_path, monkeypatch,
):
    """#7738: when the SESSIONS cache no longer holds the session (fully
    evicted, no in-memory copy), the inside-lock re-resolve must fall back
    to Session.load(sid) and still apply the rename to the freshly-loaded
    object.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "stale-rename-2"
    body = {"session_id": sid, "title": "new_title"}
    captured = _capture_post(monkeypatch, body)

    # Persist baseline so Session.load(sid) has something to find.
    baseline = Session(
        session_id=sid,
        title="baseline_title",
        workspace=str(session_dir.parent),
        messages=[{"role": "user", "content": "hi"}],
        composer_draft={"text": "baseline draft"},
    )
    baseline.save()
    SESSIONS.pop(sid, None)

    # Outside-resolve returns a "ghost" object whose state is intentionally
    # wrong (it must NOT be the source of truth for the save). The
    # fix's inside-lock re-resolve must discard it.
    ghost = Session(
        session_id=sid,
        title="ghost_title",
        workspace=str(session_dir.parent),
        messages=[{"role": "user", "content": "hi"}],
        composer_draft={"text": "ghost draft"},
    )
    monkeypatch.setattr(
        routes, "_get_or_materialize_session", lambda value: ghost,
    )
    # Drop SESSIONS[sid] entirely on lock acquire (swap_with=None is the
    # _DropLock sentinel). The fix must fall back to Session.load(sid).
    _install_swap_lock(monkeypatch, sid, swap_with=None)
    _stub_post_lock_side_effects(monkeypatch)

    result = routes.handle_post(
        _FakeHandler(b'{"session_id": "' + sid.encode() + b'", "title": "new_title"}'),
        SimpleNamespace(path="/api/session/rename"),
    )

    assert result is True
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    assert on_disk["title"] == "new_title"
    # The Session.load(sid) path must have picked up the baseline draft —
    # the ghost outside-resolved object must NOT have leaked onto disk.
    assert on_disk["composer_draft"] == {"text": "baseline draft"}, (
        "Session.load() fallback must read the real on-disk state, not the "
        "ghost outside-resolved object (issue #7738). Got: "
        f"{on_disk['composer_draft']!r}"
    )


def test_rename_handler_preserves_404_for_unknown_session(tmp_path, monkeypatch):
    """#7738: the 404 contract for an unknown sid must be preserved by the
    outside-resolve pre-validation, even though the lock-held re-resolve
    is now the source of truth for the mutation.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "stale-rename-missing"
    captured = _capture_post(
        monkeypatch, {"session_id": sid, "title": "new_title"},
    )
    monkeypatch.setattr(
        routes, "_get_or_materialize_session",
        lambda value: (_ for _ in ()).throw(KeyError(sid)),
    )

    result = routes.handle_post(
        _FakeHandler(b'{"session_id": "' + sid.encode() + b'", "title": "new_title"}'),
        SimpleNamespace(path="/api/session/rename"),
    )

    assert result is True
    assert captured["status"] == 404, f"expected 404, got {captured}"
    # No session file should have been written.
    assert not (session_dir / f"{sid}.json").exists(), (
        "a 404 must not create a session file on disk"
    )


def test_rename_handler_preserves_403_for_read_only_session(tmp_path, monkeypatch):
    """#7738: the 403 contract for a read-only imported session must be
    preserved. The outside-resolve pre-validation raises PermissionError,
    which the rename handler maps to a 403.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "stale-rename-readonly"
    captured = _capture_post(
        monkeypatch, {"session_id": sid, "title": "new_title"},
    )
    monkeypatch.setattr(
        routes, "_get_or_materialize_session",
        lambda value: (_ for _ in ()).throw(PermissionError("read-only imported session")),
    )

    result = routes.handle_post(
        _FakeHandler(b'{"session_id": "' + sid.encode() + b'", "title": "new_title"}'),
        SimpleNamespace(path="/api/session/rename"),
    )

    assert result is True
    assert captured["status"] == 403, f"expected 403, got {captured}"
    # No session file should have been written (the 403 path returns
    # before the lock; verify the isolated session dir is still empty).
    assert session_dir.exists() and not any(session_dir.iterdir()), (
        "a 403 must not create a session file on disk"
    )


# ---------------------------------------------------------------------------
# /api/session/move — same-shape fix
# ---------------------------------------------------------------------------


def test_move_handler_re_resolves_session_under_lock_to_avoid_stale_overwrite(
    tmp_path, monkeypatch,
):
    """#7738 same-shape regression: /api/session/move must also re-resolve
    under the lock so a stale, evicted object does not clobber a newer save.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "stale-move-1"
    captured = _capture_post(
        monkeypatch, {"session_id": sid, "project_id": None},
    )

    # No projects involved: stub load_projects (and the profile match
    # check) so we don't have to seed a project.
    monkeypatch.setattr(routes, "load_projects", lambda: [])

    stale = _seed_stale_session(
        session_dir, sid,
        title="move title",
        draft={"text": "stale draft (clobbered pre-fix)"},
    )
    newer = _make_newer_session(
        session_dir, sid,
        title="move title",
        draft={"text": "newer draft (must survive)"},
    )
    monkeypatch.setattr(
        routes, "_get_or_materialize_session", lambda value: stale,
    )
    _install_swap_lock(monkeypatch, sid, swap_with=newer)
    monkeypatch.setattr(
        routes, "publish_session_list_changed", lambda *a, **kw: None,
    )

    result = routes.handle_post(
        _FakeHandler(b'{"session_id": "' + sid.encode() + b'"}'),
        SimpleNamespace(path="/api/session/move"),
    )

    assert result is True, "move handler must claim the request"
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    # The newer's composer_draft must have survived the move's save().
    assert on_disk["composer_draft"] == {"text": "newer draft (must survive)"}, (
        "move save() must not clobber a newer field write — the resident "
        "(newer) object's composer_draft must survive on disk (issue #7738). "
        f"Got stale-clobbered: {on_disk['composer_draft']!r}"
    )


# ---------------------------------------------------------------------------
# /api/session/archive — same-shape fix
# ---------------------------------------------------------------------------


def test_archive_handler_re_resolves_session_under_lock_to_avoid_stale_overwrite(
    tmp_path, monkeypatch,
):
    """#7738 same-shape regression: /api/session/archive must also re-resolve
    under the lock so the archived state goes onto the resident (newer)
    object, not the stale one. The materialize-fallback path is not
    exercised here — this is the common in-cache path.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "stale-archive-1"
    captured = _capture_post(
        monkeypatch, {"session_id": sid, "archived": True},
    )
    # Stub the subagent-view-only gate so we don't have to wire state.db.
    monkeypatch.setattr(
        routes, "_session_is_subagent_view_only", lambda value: False,
    )

    stale = _seed_stale_session(
        session_dir, sid,
        title="archive title",
        draft={"text": "stale draft (clobbered pre-fix)"},
    )
    newer = _make_newer_session(
        session_dir, sid,
        title="archive title",
        draft={"text": "newer draft (must survive)"},
    )

    # The archive handler does NOT call _get_or_materialize_session; it
    # uses get_session directly. We hook _get_session_agent_lock instead
    # so the swap fires when the lock is taken.
    def _get_session(sid, **_kwargs):
        return stale

    monkeypatch.setattr(models, "get_session", _get_session)
    monkeypatch.setattr(routes, "get_session", _get_session)
    _install_swap_lock(monkeypatch, sid, swap_with=newer)
    monkeypatch.setattr(
        routes, "publish_session_list_changed", lambda *a, **kw: None,
    )
    # _worktree_retained_payload reads from the session; not relevant for
    # this test. Stub it to {}.
    monkeypatch.setattr(routes, "_worktree_retained_payload", lambda s: {})

    result = routes.handle_post(
        _FakeHandler(b'{"session_id": "' + sid.encode() + b'", "archived": true}'),
        SimpleNamespace(path="/api/session/archive"),
    )

    assert result is True, "archive handler must claim the request"
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    assert on_disk["archived"] is True, (
        f"archive must persist the new archived=True state; on-disk: {on_disk.get('archived')!r}"
    )
    # The newer's composer_draft must have survived the archive's save().
    assert on_disk["composer_draft"] == {"text": "newer draft (must survive)"}, (
        "archive save() must not clobber a newer field write — the resident "
        "(newer) object's composer_draft must survive on disk (issue #7738). "
        f"Got stale-clobbered: {on_disk['composer_draft']!r}"
    )


# ---------------------------------------------------------------------------
# /api/reasoning with session_id — same-shape fix
# ---------------------------------------------------------------------------


def _stub_reasoning_profile_side_effects(monkeypatch):
    """Keep the effort POST on the session save; the profile write and the
    capability lookup are covered in tests/test_session_reasoning_effort.py.
    """
    monkeypatch.setattr(routes, "write_reasoning_effort", lambda effort, *_a: effort)
    monkeypatch.setattr(
        routes, "get_reasoning_status",
        lambda **kw: {"reasoning_effort": kw.get("effort_override")},
    )


def test_reasoning_handler_re_resolves_session_under_lock_to_avoid_stale_overwrite(
    tmp_path, monkeypatch,
):
    """#7738 same-shape regression: an effort pick must not save its stale
    outside-resolved object over a newer draft autosave.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "stale-reasoning-1"
    captured = _capture_post(monkeypatch, {"effort": "high", "session_id": sid})
    _stub_reasoning_profile_side_effects(monkeypatch)

    stale = _seed_stale_session(
        session_dir, sid, title="t", draft={"text": "old draft"},
    )
    newer = _make_newer_session(
        session_dir, sid, title="t", draft={"text": "NEWER draft"},
    )
    newer.save()
    monkeypatch.setattr(routes, "_get_or_materialize_session", lambda value: stale)
    _install_swap_lock(monkeypatch, sid, swap_with=newer)

    result = routes.handle_post(
        _FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"),
    )

    assert result is True
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    assert on_disk["reasoning_effort"] == "high"
    assert on_disk["composer_draft"] == {"text": "NEWER draft"}, (
        "the effort save must not revert a newer draft (issue #7738); "
        f"got {on_disk['composer_draft']!r}"
    )
    assert SESSIONS[sid] is newer


def test_reasoning_handler_falls_back_to_session_load_and_keeps_newer_turn(
    tmp_path, monkeypatch,
):
    """#7738: with the session fully evicted, the effort pick reloads it from
    disk under the lock, so a turn saved in the window is kept.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "stale-reasoning-2"
    captured = _capture_post(monkeypatch, {"effort": "low", "session_id": sid})
    _stub_reasoning_profile_side_effects(monkeypatch)

    stale = _seed_stale_session(session_dir, sid, title="t", draft={"text": ""})
    newer = _make_newer_session(session_dir, sid, title="t", draft={"text": ""})
    newer.messages = list(stale.messages) + [
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "newer turn"},
    ]
    newer.save()
    monkeypatch.setattr(routes, "_get_or_materialize_session", lambda value: stale)
    _install_swap_lock(monkeypatch, sid, swap_with=None)

    result = routes.handle_post(
        _FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"),
    )

    assert result is True
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    assert on_disk["reasoning_effort"] == "low"
    assert len(on_disk["messages"]) == 3, (
        "the effort save must not drop a turn saved after the outside "
        f"resolve (issue #7738); got {len(on_disk['messages'])} messages"
    )


def test_reasoning_handler_profile_default_only_when_session_turns_read_only_under_lock(
    tmp_path, monkeypatch,
):
    """#7738: the lock-held recheck keeps the outside check's contract — a
    session that is read-only by the time the lock is taken gets only the
    profile-default save, and its sidecar is left untouched.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "stale-reasoning-ro"
    captured = _capture_post(monkeypatch, {"effort": "high", "session_id": sid})
    _stub_reasoning_profile_side_effects(monkeypatch)
    profile_saves = []
    monkeypatch.setattr(
        routes, "set_reasoning_effort",
        lambda effort, **_kw: profile_saves.append(effort) or {"reasoning_effort": effort},
    )

    stale = _seed_stale_session(session_dir, sid, title="t", draft={"text": "d"})
    newer = _make_newer_session(session_dir, sid, title="t", draft={"text": "d"})
    newer.read_only = True
    monkeypatch.setattr(routes, "_get_or_materialize_session", lambda value: stale)
    _install_swap_lock(monkeypatch, sid, swap_with=newer)

    result = routes.handle_post(
        _FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"),
    )

    assert result is True
    assert captured["status"] == 200, f"expected 200, got {captured}"
    assert profile_saves == ["high"]
    assert _load_disk_session(session_dir, sid).get("reasoning_effort") is None
    assert newer.reasoning_effort is None


def test_reasoning_handler_preserves_cli_source_identity_across_lock_reload(
    tmp_path, monkeypatch,
):
    """#7776 Finding 2: the effort pick's lock-held Session.load(sid) must not
    drop the CLI source identity of a materialized CLI/agent session.
    """
    from api import profiles as _profiles_mod

    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "cli-source-reasoning-1"
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "alpha")
    monkeypatch.setattr(
        _profiles_mod, "get_active_profile_name", lambda: "alpha",
    )
    _seed_sidecar_without_source_meta(session_dir, sid, title="cli title")
    cli_meta = {
        "session_id": sid,
        "title": "cli title",
        "is_cli_session": True,
        "source_tag": "hermes-cli",
        "raw_source": "hermes-cli",
        "session_source": "cli",
        "source_label": "Hermes CLI",
    }
    monkeypatch.setattr(
        routes, "_lookup_cli_session_metadata",
        lambda value, *, all_profiles=False: dict(cli_meta),
    )
    captured = _capture_post(monkeypatch, {"effort": "high", "session_id": sid})
    _stub_reasoning_profile_side_effects(monkeypatch)

    result = routes.handle_post(
        _FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"),
    )

    assert result is True
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    assert on_disk["reasoning_effort"] == "high"
    assert on_disk.get("is_cli_session") is True
    assert on_disk.get("source_tag") == "hermes-cli"
    assert on_disk.get("raw_source") == "hermes-cli"
    assert on_disk.get("source_label") == "Hermes CLI"


def test_reasoning_handler_does_not_restamp_fork_as_webui(tmp_path, monkeypatch):
    """#7776 Finding 3: an effort pick on a WebUI fork keeps session_source='fork'."""
    sid = "webui-fork-reasoning-1"
    session_dir = _setup_fork_rename_scenario(tmp_path, monkeypatch, sid=sid)
    captured = _capture_post(monkeypatch, {"effort": "high", "session_id": sid})
    _stub_reasoning_profile_side_effects(monkeypatch)

    result = routes.handle_post(
        _FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"),
    )

    assert result is True
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    assert on_disk["reasoning_effort"] == "high"
    _assert_fork_identity_survived(on_disk, sid, context="reasoning")


def _reasoning_profile_writes(monkeypatch):
    writes = []
    monkeypatch.setattr(
        routes, "write_reasoning_effort",
        lambda effort, profile_home=None: writes.append((effort, str(profile_home))) or effort,
    )
    monkeypatch.setattr(
        routes, "get_reasoning_status",
        lambda **kw: {"reasoning_effort": kw.get("effort_override")},
    )
    monkeypatch.setattr(
        routes, "get_hermes_home_for_profile",
        lambda name: f"home:{name}", raising=False,
    )
    from api import profiles as _profiles_mod

    monkeypatch.setattr(
        _profiles_mod, "get_hermes_home_for_profile", lambda name: f"home:{name}",
    )
    return writes


def test_reasoning_handler_refuses_chat_retagged_to_another_profile_before_lock(
    tmp_path, monkeypatch,
):
    """The pre-routing visibility guard runs before the session lock; chat
    start can retag an empty chat to another profile in between. The
    lock-held owner check must refuse it rather than write that profile's
    default or the chat.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "retag-reasoning-1"
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "alpha")
    captured = _capture_post(monkeypatch, {"effort": "high", "session_id": sid})
    writes = _reasoning_profile_writes(monkeypatch)

    stale = _seed_stale_session(session_dir, sid, title="t", draft={"text": ""})
    stale.profile = "alpha"
    stale.messages = []  # retag only applies to empty chats
    stale.save()
    retagged = _make_newer_session(session_dir, sid, title="t", draft={"text": ""})
    retagged.profile = "beta"
    retagged.messages = []
    monkeypatch.setattr(routes, "_get_or_materialize_session", lambda value: stale)
    _install_swap_lock(monkeypatch, sid, swap_with=retagged)

    result = routes.handle_post(
        _FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"),
    )

    assert result is True
    assert captured["status"] == 409, f"expected 409, got {captured}"
    assert writes == []
    assert retagged.reasoning_effort is None
    assert _load_disk_session(session_dir, sid).get("reasoning_effort") is None


def _retag_on_visibility_call(monkeypatch, session, call_number):
    """Retag ``session`` to ``beta`` right after the Nth lock-held owner check
    (1 = the check before the save, 2 = the recheck after it), as a
    concurrent chat start would.
    """
    # The pre-routing guard passed; only the lock-held checks are observed here.
    monkeypatch.setattr(
        routes, "_session_id_visible_to_request_profile", lambda *a, **kw: True,
    )
    real_visible = routes._session_visible_to_active_profile
    calls = []

    def visible_then_retag(profile, handler=None):
        ok = real_visible(profile, handler)
        calls.append(profile)
        if len(calls) == call_number:
            # The production retag producer used by chat start and /goal.
            assert routes._retag_empty_session_profile(session, "beta")[1] == "retagged"
        return ok

    monkeypatch.setattr(routes, "_session_visible_to_active_profile", visible_then_retag)
    return calls


def _seed_empty_alpha_session(session_dir, sid):
    session = _seed_stale_session(session_dir, sid, title="t", draft={"text": ""})
    session.profile = "alpha"
    session.messages = []  # retag only applies to empty chats
    session.reasoning_effort = "low"
    session.save()
    return session


def test_reasoning_handler_refuses_chat_retagged_between_check_and_save(
    tmp_path, monkeypatch,
):
    """A retag after the lock-held owner check but before the save is caught
    by the recheck after the save: the pick is undone on the chat, no profile
    default is written, and the request gets the mismatch response.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "retag-reasoning-2"
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "alpha")
    captured = _capture_post(monkeypatch, {"effort": "high", "session_id": sid})
    writes = _reasoning_profile_writes(monkeypatch)
    session = _seed_empty_alpha_session(session_dir, sid)
    monkeypatch.setattr(routes, "_get_or_materialize_session", lambda value: session)
    _retag_on_visibility_call(monkeypatch, session, 1)

    result = routes.handle_post(
        _FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"),
    )

    assert result is True
    assert captured["status"] == 409, f"expected 409, got {captured}"
    assert writes == []
    assert session.reasoning_effort == "low"
    on_disk = _load_disk_session(session_dir, sid)
    assert on_disk["reasoning_effort"] == "low"
    assert on_disk["profile"] == "beta"


def test_reasoning_handler_writes_checked_profile_when_retagged_after_recheck(
    tmp_path, monkeypatch,
):
    """A retag after the post-save recheck comes after the pick completed; it
    cannot redirect the profile default write away from the checked profile.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "retag-reasoning-3"
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "alpha")
    captured = _capture_post(monkeypatch, {"effort": "high", "session_id": sid})
    writes = _reasoning_profile_writes(monkeypatch)
    session = _seed_empty_alpha_session(session_dir, sid)
    monkeypatch.setattr(routes, "_get_or_materialize_session", lambda value: session)
    calls = _retag_on_visibility_call(monkeypatch, session, 2)

    result = routes.handle_post(
        _FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"),
    )

    assert result is True
    assert captured["status"] == 200, f"expected 200, got {captured}"
    assert calls == ["alpha", "alpha"]
    assert writes == [("high", "home:alpha")]
    assert _load_disk_session(session_dir, sid)["reasoning_effort"] == "high"


# ---------------------------------------------------------------------------
# PR #7776 Finding 1: /api/session/move must re-run _profiles_match inside
# the lock with the canonical session's profile, not the stale pre-lock one.
# ---------------------------------------------------------------------------


def test_move_handler_reruns_profile_match_under_lock_for_canonical_session(
    tmp_path, monkeypatch,
):
    """#7776 Finding 1 regression: /api/session/move's pre-lock profile
    check used the stale, evicted session (issue #7738's exact race), so
    a profile-beta session resolved pre-lock could be assigned to a
    profile-alpha project — origin/master would reject this but the
    stale-PR head returned 200 and persisted the cross-profile move.

    The fix re-runs ``_profiles_match`` inside the lock with the canonical
    session's profile. This test stages the race:
      * pre-lock session (returned by ``_get_or_materialize_session``)
        has profile=alpha (matches the project — pre-lock check passes)
      * lock acquire swaps the SESSIONS entry to the canonical session
        with profile=beta (does NOT match the project)
      * the lock-held re-run must reject with 404
    """
    from api import profiles as _profiles_mod

    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "stale-move-profile-1"
    target_pid = "project-alpha-1"

    # Active profile is "alpha" so the request-level
    # _session_id_visible_to_request_profile guard (api/routes.py:~596)
    # passes for the alpha-owned session. The fix's #1614 profile-match
    # gate is the only thing left that can reject the cross-profile move.
    # routes.py imports get_active_profile_name as _get_active_profile_name
    # at module load (routes.py:~479), so we must patch the alias to
    # actually flip the guard's view of the active profile.
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "alpha")
    monkeypatch.setattr(
        _profiles_mod, "get_active_profile_name", lambda: "alpha",
    )
    # Project belongs to profile=alpha. The pre-lock session will also be
    # profile=alpha, so the pre-lock check passes; the canonical session
    # resolved inside the lock is profile=beta and must fail.
    monkeypatch.setattr(
        routes, "load_projects",
        lambda: [
            {
                "project_id": target_pid,
                "name": "Alpha project",
                "profile": "alpha",
            },
        ],
    )

    # Pre-lock session: profile=alpha (stale, passes pre-lock check).
    stale = _seed_stale_session(
        session_dir, sid,
        title="move title",
        draft={"text": "pre-lock draft"},
    )
    stale.profile = "alpha"

    # Canonical (lock-held) session: profile=beta (should be rejected).
    newer = _make_newer_session(
        session_dir, sid,
        title="move title",
        draft={"text": "canonical draft"},
    )
    newer.profile = "beta"

    monkeypatch.setattr(
        routes, "_get_or_materialize_session", lambda value: stale,
    )
    _install_swap_lock(monkeypatch, sid, swap_with=newer)
    monkeypatch.setattr(
        routes, "publish_session_list_changed", lambda *a, **kw: None,
    )
    captured = _capture_post(
        monkeypatch, {"session_id": sid, "project_id": target_pid},
    )

    result = routes.handle_post(
        _FakeHandler(
            b'{"session_id": "' + sid.encode() + b'", "project_id": "' +
            target_pid.encode() + b'"}',
        ),
        SimpleNamespace(path="/api/session/move"),
    )

    assert result is True, "move handler must claim the request"
    # The lock-held re-run must reject the cross-profile move with 404.
    assert captured["status"] == 404, (
        f"move must reject cross-profile assignment against the canonical "
        f"session's profile (beta != project alpha); got {captured}"
    )
    on_disk = _load_disk_session(session_dir, sid)
    # The cross-profile project_id must NOT have been written to disk.
    assert on_disk.get("project_id") in (None, ""), (
        "a 404 must not persist the cross-profile project_id onto disk; "
        f"got project_id={on_disk.get('project_id')!r}"
    )


# ---------------------------------------------------------------------------
# PR #7776 Finding 2: rename/move/archive must preserve CLI source identity
# on the on-disk sidecar after the lock-held reload.
# ---------------------------------------------------------------------------


def _seed_sidecar_without_source_meta(
    session_dir, sid, *, title="cli title",
    profile="alpha",
):
    """Write a sidecar that looks like the bug-state — a WebUI session
    object that was materialized from CLI/agent metadata but whose
    ``import_cli_session`` save() ran BEFORE the source-meta assignment,
    so the on-disk file has the default source identity (is_cli_session
    False, null source_tag/raw_source/session_source/source_label).
    """
    baseline = Session(
        session_id=sid,
        title=title,
        workspace=str(session_dir.parent),
        messages=[{"role": "user", "content": "hi"}],
        composer_draft={"text": "baseline draft"},
        profile=profile,
    )
    # Default is_cli_session/source_* — mirrors the import_cli_session
    # save() output that the materialize path produces.
    baseline.save()
    return baseline


def test_rename_handler_preserves_cli_source_identity_across_lock_reload(
    tmp_path, monkeypatch,
):
    """#7776 Finding 2: /api/session/rename's lock-held Session.load(sid)
    must not drop the CLI source identity that the pre-lock
    ``_get_or_materialize_session`` materialize path established in
    state.db. The on-disk sidecar after rename must keep
    ``is_cli_session=True`` + non-null source identity.
    """
    from api import profiles as _profiles_mod

    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "cli-source-rename-1"

    # Active profile is "alpha" so the request-level
    # _session_id_visible_to_request_profile guard passes for the
    # alpha-owned sidecar the test seeds.
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "alpha")
    monkeypatch.setattr(
        _profiles_mod, "get_active_profile_name", lambda: "alpha",
    )

    # Simulate the bug-state sidecar: materialized by import_cli_session
    # (which saves with default source identity) but NOT yet re-stamped
    # with the CLI source meta.
    _seed_sidecar_without_source_meta(session_dir, sid, title="cli title")

    # State.db says this session is a real CLI session. The handler must
    # re-apply this identity after the lock-held reload.
    cli_meta = {
        "session_id": sid,
        "title": "cli title",
        "is_cli_session": True,
        "source_tag": "hermes-cli",
        "raw_source": "hermes-cli",
        "session_source": "cli",
        "source_label": "Hermes CLI",
    }
    monkeypatch.setattr(
        routes, "_lookup_cli_session_metadata",
        lambda value, *, all_profiles=False: dict(cli_meta),
    )
    # Pre-validation must pass: the sidecar exists.
    captured = _capture_post(
        monkeypatch, {"session_id": sid, "title": "new title"},
    )
    _stub_post_lock_side_effects(monkeypatch)

    result = routes.handle_post(
        _FakeHandler(
            b'{"session_id": "' + sid.encode() + b'", "title": "new title"}',
        ),
        SimpleNamespace(path="/api/session/rename"),
    )

    assert result is True, "rename handler must claim the request"
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    # The CLI source identity must have been re-stamped onto the on-disk
    # sidecar; otherwise rename silently converted a CLI session into a
    # WebUI-native one (Finding 2).
    assert on_disk.get("is_cli_session") is True, (
        "rename must preserve is_cli_session=True; on-disk "
        f"is_cli_session={on_disk.get('is_cli_session')!r}"
    )
    assert on_disk.get("source_tag") == "hermes-cli", (
        "rename must preserve source_tag; on-disk "
        f"source_tag={on_disk.get('source_tag')!r}"
    )
    assert on_disk.get("raw_source") == "hermes-cli", (
        "rename must preserve raw_source; on-disk "
        f"raw_source={on_disk.get('raw_source')!r}"
    )
    assert on_disk.get("source_label") == "Hermes CLI", (
        "rename must preserve source_label; on-disk "
        f"source_label={on_disk.get('source_label')!r}"
    )


def test_move_handler_preserves_cli_source_identity_across_lock_reload(
    tmp_path, monkeypatch,
):
    """#7776 Finding 2: /api/session/move must keep CLI source identity
    on the on-disk sidecar after the lock-held reload.
    """
    from api import profiles as _profiles_mod

    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "cli-source-move-1"
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "alpha")
    monkeypatch.setattr(
        _profiles_mod, "get_active_profile_name", lambda: "alpha",
    )
    _seed_sidecar_without_source_meta(session_dir, sid, title="cli title")

    cli_meta = {
        "session_id": sid,
        "is_cli_session": True,
        "source_tag": "cli",
        "raw_source": "cli",
        "session_source": "cli",
        "source_label": "CLI",
    }
    monkeypatch.setattr(
        routes, "_lookup_cli_session_metadata",
        lambda value, *, all_profiles=False: dict(cli_meta),
    )
    monkeypatch.setattr(routes, "load_projects", lambda: [])
    captured = _capture_post(
        monkeypatch, {"session_id": sid, "project_id": None},
    )
    monkeypatch.setattr(
        routes, "publish_session_list_changed", lambda *a, **kw: None,
    )

    result = routes.handle_post(
        _FakeHandler(b'{"session_id": "' + sid.encode() + b'"}'),
        SimpleNamespace(path="/api/session/move"),
    )

    assert result is True, "move handler must claim the request"
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    assert on_disk.get("is_cli_session") is True, (
        "move must preserve is_cli_session=True; on-disk "
        f"is_cli_session={on_disk.get('is_cli_session')!r}"
    )
    assert on_disk.get("source_tag") == "cli", (
        "move must preserve source_tag; on-disk "
        f"source_tag={on_disk.get('source_tag')!r}"
    )
    assert on_disk.get("raw_source") == "cli", (
        "move must preserve raw_source; on-disk "
        f"raw_source={on_disk.get('raw_source')!r}"
    )


def test_archive_handler_preserves_cli_source_identity_across_lock_reload(
    tmp_path, monkeypatch,
):
    """#7776 Finding 2: /api/session/archive must keep CLI source identity
    on the on-disk sidecar after the lock-held reload.

    Archive is the most-affected handler: its own pre-lock materialize
    fallback (api/routes.py:~17543-17590) uses ``import_cli_session``
    (which saves WITHOUT source meta) and then mutates the in-memory
    object without a follow-up save. The lock-held Session.load(sid)
    reload then reads the source-stripped sidecar. The fix re-stamps
    CLI source identity after the reload and before the save().
    """
    from api import profiles as _profiles_mod

    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "cli-source-archive-1"
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "alpha")
    monkeypatch.setattr(
        _profiles_mod, "get_active_profile_name", lambda: "alpha",
    )
    # Bug-state sidecar: import_cli_session output, default source identity.
    _seed_sidecar_without_source_meta(session_dir, sid, title="cli title")

    cli_meta = {
        "session_id": sid,
        "is_cli_session": True,
        "source_tag": "hermes-tui",
        "raw_source": "hermes-tui",
        "session_source": "tui",
        "source_label": "Hermes TUI",
    }
    monkeypatch.setattr(
        routes, "_lookup_cli_session_metadata",
        lambda value, *, all_profiles=False: dict(cli_meta),
    )
    monkeypatch.setattr(
        routes, "_session_is_subagent_view_only", lambda value: False,
    )
    captured = _capture_post(
        monkeypatch, {"session_id": sid, "archived": True},
    )
    monkeypatch.setattr(
        routes, "publish_session_list_changed", lambda *a, **kw: None,
    )
    monkeypatch.setattr(routes, "_worktree_retained_payload", lambda s: {})

    result = routes.handle_post(
        _FakeHandler(
            b'{"session_id": "' + sid.encode() + b'", "archived": true}',
        ),
        SimpleNamespace(path="/api/session/archive"),
    )

    assert result is True, "archive handler must claim the request"
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    assert on_disk.get("archived") is True
    assert on_disk.get("is_cli_session") is True, (
        "archive must preserve is_cli_session=True; on-disk "
        f"is_cli_session={on_disk.get('is_cli_session')!r}"
    )
    assert on_disk.get("source_tag") == "hermes-tui", (
        "archive must preserve source_tag; on-disk "
        f"source_tag={on_disk.get('source_tag')!r}"
    )
    assert on_disk.get("raw_source") == "hermes-tui", (
        "archive must preserve raw_source; on-disk "
        f"raw_source={on_disk.get('raw_source')!r}"
    )


# ---------------------------------------------------------------------------
# PR #7776 Finding 3 (SILENT regression): rename/move/archive must not
# re-stamp a WebUI fork as session_source="webui".
#
# ``_apply_cli_source_meta_to_session`` re-stamps every source field from
# ``_lookup_cli_session_metadata(sid)``. That lookup walks
# ``get_cli_sessions()``, which projects state.db rows for EVERY source —
# including WebUI-origin rows (session_source="webui"). A WebUI fork is one
# of those rows, so the blanket re-stamp overwrote the fork's identity.
#
# These tests seed a REAL isolated SQLite state.db with a WebUI-origin row
# (so the actual get_cli_sessions() projection is exercised, not a patched
# ``_lookup_cli_session_metadata``) and then drive rename / move / archive
# through the real POST handlers, asserting session_source stays "fork".
# ---------------------------------------------------------------------------


WEBUI_STATE_DB_SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    title TEXT,
    model TEXT,
    message_count INTEGER DEFAULT 0,
    actual_message_count INTEGER DEFAULT 0,
    started_at REAL,
    last_activity REAL,
    source TEXT,
    session_source TEXT,
    cwd TEXT
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    timestamp REAL NOT NULL
);
"""


def _seed_webui_state_db_row(tmp_path, sid, *, title="Fork chat"):
    """Create an isolated state.db whose ``sessions`` row for ``sid`` is
    WebUI-origin (source='webui'), exactly what a WebUI fork session writes.

    Returns the ``state.db`` path. Point ``models._active_state_db_path`` /
    ``routes`` at it so ``get_cli_sessions()`` projects this row.
    """
    import sqlite3

    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(WEBUI_STATE_DB_SCHEMA)
        conn.execute(
            "INSERT INTO sessions "
            "(id, title, model, message_count, actual_message_count, started_at, "
            " last_activity, source, session_source, cwd) "
            "VALUES (?, ?, 'gpt-test', 2, 2, 100.0, 200.0, 'webui', 'webui', ?)",
            (sid, title, str(tmp_path)),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) "
            "VALUES (?, 'user', 'hello', 101.0)",
            (sid,),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) "
            "VALUES (?, 'assistant', 'hi there', 102.0)",
            (sid,),
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _seed_fork_sidecar(session_dir, sid, *, title="Fork chat", profile="alpha"):
    """Persist a WebUI-origin fork sidecar (what /api/session/branch writes):
    session_source='fork', parent_session_id set, default is_cli_session."""
    fork = Session(
        session_id=sid,
        title=title,
        workspace=str(session_dir.parent),
        messages=[{"role": "user", "content": "hello"}],
        composer_draft={"text": "fork draft"},
        profile=profile,
        session_source="fork",
        parent_session_id="fork-parent-1",
    )
    fork.save()
    return fork


def _isolate_state_db_for_cli_projection(tmp_path, monkeypatch, db_path):
    """Point the state.db resolution at an isolated DB and clear caches.

    ``_resolve_cli_sessions_context`` reads ``profiles.get_active_hermes_home``
    and appends ``/state.db``, so the DB must live inside the redirected home.
    """
    from api import profiles as _profiles_mod

    hermes_home = db_path.parent
    monkeypatch.setattr(
        _profiles_mod, "get_active_hermes_home", lambda: str(hermes_home),
    )
    monkeypatch.setattr(
        _profiles_mod, "get_active_profile_name", lambda: "alpha",
    )
    # No Claude Code project dir on the test box — return an empty projection.
    monkeypatch.setattr(models, "get_claude_code_sessions", lambda: [])
    monkeypatch.setenv("HERMES_WEBUI_CLAUDE_PROJECTS_DIR", str(hermes_home / "no-claude"))
    models.clear_cli_sessions_cache()
    models.clear_sidecar_metadata_cache()
    return db_path


def _setup_fork_rename_scenario(tmp_path, monkeypatch, *, sid):
    """Shared wiring for a fork rename through the real handler."""
    from api import profiles as _profiles_mod

    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "alpha")
    monkeypatch.setattr(
        _profiles_mod, "get_active_profile_name", lambda: "alpha",
    )
    db_path = _seed_webui_state_db_row(tmp_path, sid)
    _isolate_state_db_for_cli_projection(tmp_path, monkeypatch, db_path)
    _seed_fork_sidecar(session_dir, sid)
    return session_dir


def _assert_fork_identity_survived(on_disk, sid, *, context):
    """The fork's WebUI-owned identity must be byte-identical after the op."""
    assert on_disk.get("session_source") == "fork", (
        f"{context} must not re-stamp a WebUI fork's session_source; "
        f"on-disk session_source={on_disk.get('session_source')!r}"
    )
    assert on_disk.get("parent_session_id") == "fork-parent-1", (
        f"{context} must preserve the fork's parent link; "
        f"on-disk parent_session_id={on_disk.get('parent_session_id')!r}"
    )
    assert on_disk.get("is_cli_session") is not True, (
        f"{context} must not mark a WebUI fork as a CLI-imported session; "
        f"on-disk is_cli_session={on_disk.get('is_cli_session')!r}"
    )


def test_rename_handler_does_not_restamp_fork_as_webui(tmp_path, monkeypatch):
    """#7776 Finding 3: rename of a WebUI fork must keep session_source='fork'.

    get_cli_sessions() returns the WebUI-origin state.db row for this sid, so
    the pre-fix helper overwrote the fork's identity with the row's
    session_source='webui' and is_cli_session=False on the save.
    """
    sid = "webui-fork-rename-1"
    session_dir = _setup_fork_rename_scenario(tmp_path, monkeypatch, sid=sid)
    captured = _capture_post(
        monkeypatch, {"session_id": sid, "title": "Renamed fork"},
    )
    _stub_post_lock_side_effects(monkeypatch)

    result = routes.handle_post(
        _FakeHandler(
            b'{"session_id": "' + sid.encode() + b'", "title": "Renamed fork"}',
        ),
        SimpleNamespace(path="/api/session/rename"),
    )

    assert result is True, "rename handler must claim the request"
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    assert on_disk["title"] == "Renamed fork"
    _assert_fork_identity_survived(on_disk, sid, context="rename")


def test_move_handler_does_not_restamp_fork_as_webui(tmp_path, monkeypatch):
    """#7776 Finding 3: move of a WebUI fork must keep session_source='fork'."""
    sid = "webui-fork-move-1"
    session_dir = _setup_fork_rename_scenario(tmp_path, monkeypatch, sid=sid)
    monkeypatch.setattr(routes, "load_projects", lambda: [])
    captured = _capture_post(
        monkeypatch, {"session_id": sid, "project_id": None},
    )
    monkeypatch.setattr(
        routes, "publish_session_list_changed", lambda *a, **kw: None,
    )

    result = routes.handle_post(
        _FakeHandler(b'{"session_id": "' + sid.encode() + b'"}'),
        SimpleNamespace(path="/api/session/move"),
    )

    assert result is True, "move handler must claim the request"
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    _assert_fork_identity_survived(on_disk, sid, context="move")


def test_archive_handler_does_not_restamp_fork_as_webui(tmp_path, monkeypatch):
    """#7776 Finding 3: archive of a WebUI fork must keep session_source='fork'."""
    sid = "webui-fork-archive-1"
    session_dir = _setup_fork_rename_scenario(tmp_path, monkeypatch, sid=sid)
    monkeypatch.setattr(
        routes, "_session_is_subagent_view_only", lambda value: False,
    )
    captured = _capture_post(
        monkeypatch, {"session_id": sid, "archived": True},
    )
    monkeypatch.setattr(
        routes, "publish_session_list_changed", lambda *a, **kw: None,
    )
    monkeypatch.setattr(routes, "_worktree_retained_payload", lambda s: {})

    result = routes.handle_post(
        _FakeHandler(
            b'{"session_id": "' + sid.encode() + b'", "archived": true}',
        ),
        SimpleNamespace(path="/api/session/archive"),
    )

    assert result is True, "archive handler must claim the request"
    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    assert on_disk.get("archived") is True, (
        "archive must still persist archived=True on the fork"
    )
    _assert_fork_identity_survived(on_disk, sid, context="archive")


def test_apply_cli_source_meta_skips_webui_origin_row():
    """#7776 Finding 3 unit edge: a WebUI-origin cli_meta must be a no-op,
    even when the in-memory session currently has null source fields."""
    import api.routes as routes
    from types import SimpleNamespace as _NS

    session = _NS(
        session_id="s1",
        is_cli_session=False,
        source_tag=None,
        raw_source=None,
        session_source=None,
        source_label=None,
    )
    routes._apply_cli_source_meta_to_session(
        session,
        {
            "session_id": "s1",
            "source_tag": "webui",
            "raw_source": "webui",
            "session_source": "webui",
            "source_label": "WebUI",
        },
    )
    assert session.session_source is None, (
        "a WebUI-origin cli_meta row must not stamp the session at all"
    )
    assert session.source_tag is None
    assert session.is_cli_session is False


def test_apply_cli_source_meta_never_overwrites_existing_fork():
    """#7776 Finding 3 unit edge: an existing session_source='fork' survives a
    non-WebUI cli_meta (defense in depth for a mislabelled state.db row)."""
    import api.routes as routes
    from types import SimpleNamespace as _NS

    session = _NS(
        session_id="fork1",
        is_cli_session=False,
        source_tag=None,
        raw_source=None,
        session_source="fork",
        source_label=None,
        parent_session_id="parent1",
    )
    routes._apply_cli_source_meta_to_session(
        session,
        {
            "session_id": "fork1",
            "is_cli_session": True,
            "source_tag": "cli",
            "raw_source": "cli",
            "session_source": "cli",
            "source_label": "CLI",
        },
    )
    assert session.session_source == "fork", (
        "an existing session_source='fork' must never be overwritten"
    )
    assert session.is_cli_session is False
    assert session.source_tag is None


# ---------------------------------------------------------------------------
# /api/session/draft — must not undo an effort pick saved after eviction
# ---------------------------------------------------------------------------


class _PickThenResumeLock:
    """Proxy for the draft's session lock. Before the draft takes it, the
    session is evicted, a newer turn lands on disk and a real effort pick is
    saved through ``/api/reasoning``; ``evict_after_pick`` then drops the
    pick's object too, so the draft must reload from disk.
    """

    def __init__(self, inner, run_pick, evict_after_pick):
        self._inner = inner
        self._run_pick = run_pick
        self._evict_after_pick = evict_after_pick

    def acquire(self, *args, **kwargs):
        self._run_pick(self._evict_after_pick)
        return self._inner.acquire(*args, **kwargs)

    def release(self):
        self._inner.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()


@pytest.mark.parametrize("evict_after_pick", [False, True], ids=["pick-resident", "fully-evicted"])
def test_draft_autosave_does_not_undo_effort_pick_saved_after_eviction(
    tmp_path, monkeypatch, evict_after_pick,
):
    """#7738 same-shape: a draft resolved before eviction must not save its
    stale object over a later effort pick and turn. The effort, the draft
    and every message must survive a cold reload.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "stale-draft-effort"
    _stub_reasoning_profile_side_effects(monkeypatch)

    stale = _seed_stale_session(session_dir, sid, title="t", draft={"text": "old draft"})
    stale.reasoning_effort = "low"
    stale.save()

    bodies = {"body": {"session_id": sid, "text": "new draft"}}
    captured = _capture_post(monkeypatch, None)
    monkeypatch.setattr(routes, "read_body", lambda handler: bodies["body"])
    real_lock_factory = routes._get_session_agent_lock
    fired = []

    def _run_pick(evict):
        if fired:
            return
        fired.append(True)
        # Count-cap eviction, then a turn saved by another writer.
        SESSIONS.pop(sid, None)
        turn = Session.load(sid)
        turn.messages = list(turn.messages) + [
            {"role": "assistant", "content": "hello"},
            {"role": "user", "content": "newer turn"},
        ]
        turn.save()
        draft_body = bodies["body"]
        bodies["body"] = {"effort": "xhigh", "session_id": sid}
        monkeypatch.setattr(routes, "_get_session_agent_lock", real_lock_factory)
        routes.handle_post(_FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"))
        assert captured["status"] == 200, f"effort pick failed: {captured}"
        bodies["body"] = draft_body
        if evict:
            SESSIONS.pop(sid, None)

    monkeypatch.setattr(
        routes, "_get_session_agent_lock",
        lambda value: _PickThenResumeLock(real_lock_factory(value), _run_pick, evict_after_pick),
    )

    handler = _FakeHandler(b"{}")
    handler.command = "POST"
    result = routes.handle_post(handler, SimpleNamespace(path="/api/session/draft"))

    assert result is True
    assert fired, "the effort pick must run inside the draft's window"
    assert captured["status"] == 200, f"expected 200, got {captured}"
    SESSIONS.clear()
    cold = Session.load(sid)
    assert cold.reasoning_effort == "xhigh", (
        f"the draft save undid the accepted effort pick; got {cold.reasoning_effort!r}"
    )
    assert cold.composer_draft == {"text": "new draft"}
    assert len(cold.messages) == 3, f"got {len(cold.messages)} messages"


def test_draft_save_publishes_over_copy_cached_by_get_in_window(tmp_path, monkeypatch):
    """A GET that caches the old copy after the draft's lock-held reload must
    not keep the old draft in SESSIONS, or a later effort pick saves it back.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "draft-get-window"
    _stub_reasoning_profile_side_effects(monkeypatch)
    _seed_stale_session(session_dir, sid, title="t", draft={"text": "old draft"})
    SESSIONS.pop(sid, None)

    bodies = {"body": {"session_id": sid, "text": "new draft"}}
    captured = _capture_post(monkeypatch, None)
    monkeypatch.setattr(routes, "read_body", lambda handler: bodies["body"])
    real_ensure_full = routes._ensure_full_session_before_mutation

    def _ensure_then_get(value, session):
        full = real_ensure_full(value, session)
        routes.get_session(value)  # concurrent GET caches the old draft
        return full

    monkeypatch.setattr(routes, "_ensure_full_session_before_mutation", _ensure_then_get)
    real_lock_factory = routes._get_session_agent_lock
    _install_swap_lock(monkeypatch, sid, swap_with=None)  # evicted before the lock
    handler = _FakeHandler(b"{}")
    handler.command = "POST"
    routes.handle_post(handler, SimpleNamespace(path="/api/session/draft"))
    assert captured["status"] == 200, f"expected 200, got {captured}"
    assert SESSIONS[sid].composer_draft == {"text": "new draft"}

    monkeypatch.setattr(routes, "_ensure_full_session_before_mutation", real_ensure_full)
    monkeypatch.setattr(routes, "_get_session_agent_lock", real_lock_factory)
    bodies["body"] = {"effort": "high", "session_id": sid}
    routes.handle_post(_FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"))
    assert captured["status"] == 200, f"effort pick failed: {captured}"
    SESSIONS.clear()
    cold = Session.load(sid)
    assert cold.reasoning_effort == "high"
    assert cold.composer_draft == {"text": "new draft"}, (
        f"a later effort pick saved the cached old draft back; got {cold.composer_draft!r}"
    )


# ---------------------------------------------------------------------------
# Every other session writer — must not undo an effort pick saved after eviction
# ---------------------------------------------------------------------------


_ANCHOR_SCENE = {
    "version": "activity_scene_v1",
    "mode": "compact_worklog",
    "activity_rows": [{"row_id": "tool-1", "role": "tool"}],
    "final_answer": "hello",
}


def _seed_writer(session):
    session.personality = "old"
    session.pinned = True


# (path, body, assertion on the cold-reloaded session)
_WRITERS = [
    ("/api/session/update", {"model": "newer-model"},
     lambda s: s.model == "newer-model"),
    ("/api/session/toolsets", {"toolsets": ["web"]},
     lambda s: s.enabled_toolsets == ["web"]),
    ("/api/personality/set", {"name": ""},
     lambda s: s.personality is None),
    ("/api/session/clear", {},
     lambda s: s.messages == []),
    ("/api/session/truncate", {"keep_count": 1},
     lambda s: len(s.messages) == 1),
    ("/api/session/pin", {"pinned": False},
     lambda s: s.pinned is False),
    ("/api/session/pin", {"pinned": True},
     lambda s: s.pinned is True),
    ("/api/session/anchor-scene", {"message_index": 1, "scene": _ANCHOR_SCENE},
     lambda s: len(s.anchor_activity_scenes or {}) == 1),
]


@pytest.mark.parametrize(
    "path,extra,check", _WRITERS,
    ids=["update", "toolsets", "personality", "clear", "truncate", "unpin", "pin", "anchor-scene"],
)
def test_session_writer_does_not_undo_effort_pick_saved_after_eviction(
    tmp_path, monkeypatch, path, extra, check,
):
    """#7738 class: each writer resolves Low, the session is evicted, an
    effort pick saves XHigh, then the writer resumes. A cold reload must
    keep XHigh and the writer's own change.
    """
    _isolate_session_store(tmp_path, monkeypatch)
    sid = "stale-writer-effort"
    _stub_reasoning_profile_side_effects(monkeypatch)
    _stub_post_lock_side_effects(monkeypatch)
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda p, profile=None: p)
    monkeypatch.setattr(routes, "set_last_workspace", lambda *a, **kw: None)
    monkeypatch.setattr(routes, "_resolve_context_length_for_session_model", lambda *a, **kw: 0)
    monkeypatch.setattr(routes, "_lookup_cli_session_metadata", lambda value: {})
    import api.config as config
    monkeypatch.setattr(config, "_evict_session_agent", lambda *a, **kw: None)
    monkeypatch.setattr(routes, "list_profiles_api", lambda: [])
    if "pinned" in extra and extra["pinned"]:
        monkeypatch.setattr(routes, "all_sessions", lambda: [])

    stale = Session(
        session_id=sid,
        title="t",
        workspace=str(tmp_path),
        model="old-model",
        messages=[
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ],
        reasoning_effort="low",
    )
    _seed_writer(stale)
    if path == "/api/session/pin" and extra["pinned"]:
        stale.pinned = False
    stale.save()
    SESSIONS[sid] = stale

    bodies = {"body": {"session_id": sid, **extra}}
    captured = _capture_post(monkeypatch, None)
    monkeypatch.setattr(routes, "read_body", lambda handler: bodies["body"])
    real_lock_factory = routes._get_session_agent_lock
    fired = []

    def _run_pick(_evict):
        if fired:
            return
        fired.append(True)
        SESSIONS.pop(sid, None)  # count-cap eviction
        writer_body = bodies["body"]
        bodies["body"] = {"effort": "xhigh", "session_id": sid}
        monkeypatch.setattr(routes, "_get_session_agent_lock", real_lock_factory)
        routes.handle_post(_FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"))
        assert captured["status"] == 200, f"effort pick failed: {captured}"
        bodies["body"] = writer_body

    monkeypatch.setattr(
        routes, "_get_session_agent_lock",
        lambda value: _PickThenResumeLock(real_lock_factory(value), _run_pick, False),
    )

    handler = _FakeHandler(b"{}")
    handler.command = "POST"
    result = routes.handle_post(handler, SimpleNamespace(path=path))

    assert result is True
    assert fired, "the effort pick must run inside the writer's window"
    assert captured["status"] == 200, f"expected 200, got {captured}"
    SESSIONS.clear()
    cold = Session.load(sid)
    assert cold.reasoning_effort == "xhigh", (
        f"{path} undid the accepted effort pick; got {cold.reasoning_effort!r}"
    )
    assert check(cold), f"{path} lost its own change"


# ---------------------------------------------------------------------------
# A never-persisted New Conversation shell evicted before the lock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lane", ["draft", "reasoning"])
def test_unsaved_shell_evicted_before_lock_is_kept(tmp_path, monkeypatch, lane):
    """A cache-only shell has no sidecar to clobber, so the effort pick keeps
    the outside-resolved object instead of answering 404 and losing the chat.

    The draft lane follows master's draft lifecycle instead: a draft is only
    persisted for the live cached owner (deletion must not race first-draft
    ownership), so a shell gone from the cache under the lock is refused with
    409 ``Session no longer active`` and the client keeps its local fallback.
    Nothing is written for it either way.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "unsaved-shell"
    _stub_reasoning_profile_side_effects(monkeypatch)
    monkeypatch.setattr(routes, "_lookup_cli_session_metadata", lambda value: {})
    shell = Session(session_id=sid, title="Untitled", workspace=str(tmp_path))
    SESSIONS[sid] = shell
    assert not (session_dir / f"{sid}.json").exists()

    if lane == "draft":
        body = {"session_id": sid, "text": "first words"}
        path = "/api/session/draft"
    else:
        body = {"effort": "high", "session_id": sid}
        path = "/api/reasoning"
    captured = _capture_post(monkeypatch, body)
    _install_swap_lock(monkeypatch, sid, swap_with=None)  # evicted before the lock

    handler = _FakeHandler(b"{}")
    handler.command = "POST"
    routes.handle_post(handler, SimpleNamespace(path=path))

    if lane == "draft":
        assert captured["status"] == 409, f"expected 409, got {captured}"
        assert captured["payload"].get("error") == "Session no longer active"
        assert sid not in SESSIONS
        assert not (session_dir / f"{sid}.json").exists()
        assert not (session_dir / ".drafts" / f"{sid}.json").exists()
        return
    assert captured["status"] == 200, f"expected 200, got {captured}"
    assert SESSIONS.get(sid) is shell, "the shell must be republished to the cache"
    cold = Session.load(sid)
    assert cold is not None
    assert cold.reasoning_effort == "high"


def test_shell_fallback_refuses_object_with_messages(tmp_path, monkeypatch):
    """A gone session with messages is not a shell: keep the 404."""
    _isolate_session_store(tmp_path, monkeypatch)
    sid = "gone-with-messages"
    outside = Session(
        session_id=sid, title="t", workspace=str(tmp_path),
        messages=[{"role": "user", "content": "hi"}],
    )
    assert routes._resolve_session_under_lock(sid, outside) is None


@pytest.mark.parametrize("lane", ["draft", "reasoning"])
def test_empty_session_deleted_before_lock_is_not_resurrected(tmp_path, monkeypatch, lane):
    """A delete in the window tombstones the chat; the empty-shell fallback
    must not save the outside object back.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    sid = "deleted-in-window"
    _stub_reasoning_profile_side_effects(monkeypatch)
    monkeypatch.setattr(routes, "_lookup_cli_session_metadata", lambda value: {})
    outside = Session(session_id=sid, title="Untitled", workspace=str(tmp_path),
                      composer_draft={"text": "draft"})
    outside.save()
    SESSIONS[sid] = outside

    monkeypatch.setattr(routes, "_DELETED_SESSION_IDS", set())
    # A tombstone that dropped this id (it is capped) must not matter.
    monkeypatch.setattr(models, "_record_webui_deleted_session_tombstone", lambda value: None)
    monkeypatch.setattr(routes, "_record_webui_deleted_session_tombstone", lambda value: None)
    delete_captured = {}

    def _delete_in_window():
        monkeypatch.setattr(routes, "_get_session_agent_lock", real_lock_factory)
        monkeypatch.setattr(routes, "read_body", lambda handler: {"session_id": sid})
        monkeypatch.setattr(routes, "_lookup_cli_session_metadata", lambda value: {})
        monkeypatch.setattr(routes, "delete_cli_session", lambda value: True, raising=False)
        import api.models as _m
        monkeypatch.setattr(_m, "delete_cli_session", lambda value: True)
        monkeypatch.setattr(routes, "_publish_session_list_changed", lambda *a, **kw: None)
        routes.handle_post(_FakeHandler(b"{}"), SimpleNamespace(path="/api/session/delete"))
        delete_captured.update(captured)
        monkeypatch.setattr(routes, "read_body", lambda handler: body)

    if lane == "draft":
        body = {"session_id": sid, "text": "late keystroke"}
        path = "/api/session/draft"
    else:
        body = {"effort": "high", "session_id": sid}
        path = "/api/reasoning"
    captured = _capture_post(monkeypatch, body)
    real_lock_factory = routes._get_session_agent_lock

    class _DeleteLock(_DropLock):
        def acquire(self, *args, **kwargs):
            _delete_in_window()
            return self._inner.acquire(*args, **kwargs)

    monkeypatch.setattr(
        routes, "_get_session_agent_lock",
        lambda value: _DeleteLock(real_lock_factory(value), value),
    )

    handler = _FakeHandler(b"{}")
    handler.command = "POST"
    routes.handle_post(handler, SimpleNamespace(path=path))

    assert delete_captured.get("status") == 200, f"delete failed: {delete_captured}"
    if lane == "draft":
        # Master's draft lifecycle answers a session gone under the lock with
        # 409 ``Session no longer active`` (the client keeps a local fallback).
        assert captured["status"] == 409, f"expected 409, got {captured}"
        assert captured["payload"].get("error") == "Session no longer active"
        assert not (session_dir / ".drafts" / f"{sid}.json").exists()
    else:
        assert captured["status"] == 404, f"expected 404, got {captured}"
    assert sid not in SESSIONS
    assert not (session_dir / f"{sid}.json").exists()


# ---------------------------------------------------------------------------
# Session.save() chokepoint — a stale snapshot never rolls an effort pick back
# ---------------------------------------------------------------------------


def _pick_xhigh_via_route(monkeypatch, sid, captured=None, writer_body=None):
    """Persist an XHigh pick through the real /api/reasoning handler. With
    ``captured``, reuse that recorder and restore ``writer_body`` afterwards
    so an enclosing request can still read its own body and response.
    """
    _stub_reasoning_profile_side_effects(monkeypatch)
    monkeypatch.setattr(routes, "_lookup_cli_session_metadata", lambda value: {})
    pick_body = {"effort": "xhigh", "session_id": sid}
    if captured is None:
        captured = _capture_post(monkeypatch, pick_body)
    else:
        monkeypatch.setattr(routes, "read_body", lambda handler: pick_body)
    routes.handle_post(_FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"))
    assert captured["status"] == 200, f"effort pick failed: {captured}"
    if writer_body is not None:
        monkeypatch.setattr(routes, "read_body", lambda handler: writer_body)


def _seed_low_session(tmp_path, sid):
    s = Session(
        session_id=sid,
        title="t",
        workspace=str(tmp_path),
        messages=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
        reasoning_effort="low",
    )
    s.save()
    return s


@pytest.mark.parametrize("shape", ["evicted-cache-object", "detached-load"])
def test_stale_snapshot_save_keeps_effort_pick(tmp_path, monkeypatch, shape):
    """#7881 gate round: chat start, compression, CLI refresh, branching and
    share all save an object resolved before a pick. Whatever the writer,
    the save must keep the picked effort and still write its own change.
    """
    _isolate_session_store(tmp_path, monkeypatch)
    sid = "stale-snapshot-effort"
    seeded = _seed_low_session(tmp_path, sid)
    if shape == "evicted-cache-object":
        SESSIONS[sid] = seeded
        stale = seeded
        SESSIONS.pop(sid)  # count-cap eviction before the pick
    else:
        SESSIONS[sid] = seeded  # the pick runs on the resident object
        stale = Session.load(sid)  # CLI-refresh / compression-style snapshot

    _pick_xhigh_via_route(monkeypatch, sid)

    stale.title = "writer change"
    stale.save()

    assert stale.reasoning_effort == "xhigh", "the saved object must match disk"
    SESSIONS.clear()
    cold = Session.load(sid)
    assert cold.reasoning_effort == "xhigh", (
        f"a stale snapshot save undid the accepted pick; got {cold.reasoning_effort!r}"
    )
    assert cold.title == "writer change"


def test_own_effort_change_and_rollback_are_still_written(tmp_path, monkeypatch):
    _isolate_session_store(tmp_path, monkeypatch)
    sid = "own-effort-change"
    s = _seed_low_session(tmp_path, sid)
    s.reasoning_effort = "high"
    s.save()
    assert Session.load(sid).reasoning_effort == "high"
    s.reasoning_effort = "low"  # the route's rollback shape
    s.save()
    assert Session.load(sid).reasoning_effort == "low"


@pytest.mark.parametrize("path", ["/api/share/create", "/api/share/revoke"])
def test_share_writer_does_not_undo_effort_pick(tmp_path, monkeypatch, path):
    """Share create/revoke save the session resolved before the share call,
    without the session lock. A pick saved in that window must survive.
    """
    _isolate_session_store(tmp_path, monkeypatch)
    sid = "share-stale-effort"
    seeded = _seed_low_session(tmp_path, sid)
    seeded.share_token = "tok"
    seeded.save()
    SESSIONS[sid] = seeded
    monkeypatch.setattr(routes, "_session_requires_cli_metadata_lookup", lambda s: False)
    monkeypatch.setattr(routes, "_publish_session_list_changed", lambda *a, **kw: None)

    writer_body = {"session_id": sid}

    def _pick_in_window(*_a, **_kw):
        SESSIONS.pop(sid, None)
        _pick_xhigh_via_route(monkeypatch, sid, captured, writer_body)
        captured.clear()
        return {
            "share_token": "tok", "share_created_at": 1.0, "share_title": "t",
            "share_message_count": 2, "share_updated_at": 1.0,
        }

    monkeypatch.setattr(routes, "write_share_snapshot", _pick_in_window)
    monkeypatch.setattr(routes, "revoke_share", _pick_in_window)
    captured = _capture_post(monkeypatch, writer_body)
    routes.handle_post(_FakeHandler(b"{}"), SimpleNamespace(path=path))

    assert captured.get("status") == 200, f"expected 200, got {captured}"
    SESSIONS.clear()
    cold = Session.load(sid)
    assert cold.reasoning_effort == "xhigh", (
        f"{path} undid the accepted effort pick; got {cold.reasoning_effort!r}"
    )
    assert cold.share_token == (None if path.endswith("revoke") else "tok")


# ---------------------------------------------------------------------------
# #9290: POST /api/reasoning skips the CLI projection for WebUI-native chats
# ---------------------------------------------------------------------------


def _setup_reasoning_session(tmp_path, monkeypatch, sid, *, source_db_value=None):
    """Common setup for the #9290 reasoning-projection gate tests.

    Seeds a sidecar with no source markers (mirrors a native WebUI chat or a
    legacy imported CLI session whose import predates source stamping), then
    points ``_state_db_session_source`` at a controlled value.
    """
    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "alpha")
    from api import profiles as _profiles_mod
    monkeypatch.setattr(
        _profiles_mod, "get_active_profile_name", lambda: "alpha",
    )

    # Seed the sidecar with no source identity — the shape a native WebUI
    # chat and a legacy CLI import both have.
    baseline = Session(
        session_id=sid,
        title="t",
        workspace=str(session_dir.parent),
        messages=[{"role": "user", "content": "hi"}],
        profile="alpha",
    )
    baseline.save()

    # Control the state.db source read.
    monkeypatch.setattr(
        routes, "_state_db_session_source", lambda _sid: source_db_value or "",
    )
    return session_dir


def test_reasoning_post_skips_cli_projection_for_webui_native_session(
    tmp_path, monkeypatch,
):
    """#9290 acceptance 1: a persisted native row with a cold projection cache
    skips ``get_cli_sessions()`` entirely.
    """
    sid = "native-reasoning-9290"
    _setup_reasoning_session(tmp_path, monkeypatch, sid, source_db_value="webui")
    captured = _capture_post(monkeypatch, {"effort": "high", "session_id": sid})
    _stub_reasoning_profile_side_effects(monkeypatch)

    projection_called = False

    def _counting_lookup(_sid, *, all_profiles=False):
        nonlocal projection_called
        projection_called = True
        return {}

    monkeypatch.setattr(routes, "_lookup_cli_session_metadata", _counting_lookup)

    result = routes.handle_post(
        _FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"),
    )

    assert result is True
    assert captured["status"] == 200, f"expected 200, got {captured}"
    assert not projection_called, (
        "native WebUI session must not trigger the CLI projection"
    )
    on_disk = _load_disk_session(tmp_path / "sessions", sid)
    assert on_disk["reasoning_effort"] == "high"


@pytest.mark.parametrize(
    "case, enumerations",
    [
        ("no_row", 0), ("cli_row", 1), ("blank_source", 1), ("unreadable_db", 1),
        ("missing_db", 1), ("claude_code", 1),
    ],
    ids=["no_row", "cli_row", "blank_source", "unreadable_db", "missing_db", "claude_code"],
)
def test_reasoning_post_projection_for_chat_without_messages(
    tmp_path, monkeypatch, case, enumerations,
):
    """#9733: an unsent chat with no state.db row skips the CLI projection; an
    unknown origin keeps it. Runs the real source read and metadata lookup.
    """
    import sqlite3

    session_dir = _isolate_session_store(tmp_path, monkeypatch)
    _stub_reasoning_profile_side_effects(monkeypatch)
    db_path = tmp_path / "state.db"
    monkeypatch.setattr(models, "_active_state_db_path", lambda: db_path)
    if case == "claude_code":
        # An import that was cleared after its second save, the one that stamps
        # the source markers, never ran.
        session = models.import_cli_session("claude_code_0123abcd", "Imported", [])
    else:
        session = models.new_session(workspace=str(tmp_path))
    sid = session.session_id

    if case == "unreadable_db":
        db_path.write_bytes(b"not a sqlite database" * 100)
    elif case != "missing_db":
        conn = sqlite3.connect(str(db_path))
        with conn:
            conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT)")
            if case in ("cli_row", "blank_source"):
                source = "cli" if case == "cli_row" else ""
                conn.execute("INSERT INTO sessions VALUES (?, ?)", (sid, source))
        conn.close()

    source_tag = {"cli_row": "cli", "claude_code": "claude_code"}.get(case)
    cli_rows = [{
        "session_id": sid,
        "is_cli_session": True,
        "source_tag": source_tag,
        "raw_source": source_tag,
    }] if source_tag else []
    calls = []

    def _get_cli_sessions(**_kw):
        calls.append(_kw)
        return cli_rows

    monkeypatch.setattr(routes, "get_cli_sessions", _get_cli_sessions)
    monkeypatch.setattr(routes, "lookup_cli_session_row", lambda *_a, **_kw: None)
    captured = _capture_post(monkeypatch, {"effort": "high", "session_id": sid})

    routes.handle_post(_FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"))

    assert captured["status"] == 200, f"expected 200, got {captured}"
    on_disk = _load_disk_session(session_dir, sid)
    assert on_disk["reasoning_effort"] == "high"
    assert len(calls) == enumerations
    assert on_disk.get("source_tag") == source_tag


def test_reasoning_post_recovers_cli_identity_for_legacy_sidecar(
    tmp_path, monkeypatch,
):
    """#9290 acceptance 2: a legacy CLI sidecar with no source markers still
    recovers its CLI identity when state.db says the source is not webui.
    """
    sid = "legacy-cli-reasoning-9290"
    _setup_reasoning_session(tmp_path, monkeypatch, sid, source_db_value="cli")
    captured = _capture_post(monkeypatch, {"effort": "high", "session_id": sid})
    _stub_reasoning_profile_side_effects(monkeypatch)

    cli_meta = {
        "session_id": sid,
        "title": "cli title",
        "is_cli_session": True,
        "source_tag": "hermes-cli",
        "raw_source": "hermes-cli",
        "session_source": "cli",
        "source_label": "Hermes CLI",
    }
    lookup_called = False

    def _cli_lookup(_sid, *, all_profiles=False):
        nonlocal lookup_called
        lookup_called = True
        return dict(cli_meta)

    monkeypatch.setattr(routes, "_lookup_cli_session_metadata", _cli_lookup)

    result = routes.handle_post(
        _FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"),
    )

    assert result is True
    assert captured["status"] == 200, f"expected 200, got {captured}"
    assert lookup_called, "legacy CLI sidecar must keep the CLI lookup"
    on_disk = _load_disk_session(tmp_path / "sessions", sid)
    assert on_disk["reasoning_effort"] == "high"
    assert on_disk.get("is_cli_session") is True
    assert on_disk.get("source_tag") == "hermes-cli"
    assert on_disk.get("raw_source") == "hermes-cli"
    assert on_disk.get("source_label") == "Hermes CLI"


def test_reasoning_post_conservative_fallback_for_missing_row_with_messages(
    tmp_path, monkeypatch,
):
    """#9290 acceptance 3, narrowed by #9733: a chat with messages but no
    state.db row (source == \"\") keeps the conservative CLI lookup, so
    unknown-origin sessions are never misclassified as native. For empty chats
    see ``test_reasoning_post_projection_for_chat_without_messages``.
    """
    sid = "missing-row-reasoning-9290"
    _setup_reasoning_session(tmp_path, monkeypatch, sid, source_db_value="")
    captured = _capture_post(monkeypatch, {"effort": "high", "session_id": sid})
    _stub_reasoning_profile_side_effects(monkeypatch)

    lookup_called = False

    def _tracking_lookup(_sid, *, all_profiles=False):
        nonlocal lookup_called
        lookup_called = True
        return {}

    monkeypatch.setattr(routes, "_lookup_cli_session_metadata", _tracking_lookup)

    result = routes.handle_post(
        _FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"),
    )

    assert result is True
    assert captured["status"] == 200, f"expected 200, got {captured}"
    assert lookup_called, (
        "missing state.db row must keep the lookup for a chat with messages"
    )
    on_disk = _load_disk_session(tmp_path / "sessions", sid)
    assert on_disk["reasoning_effort"] == "high"


def test_reasoning_post_conservative_fallback_for_unknown_source(
    tmp_path, monkeypatch,
):
    """#9290 acceptance 3b: an unknown state.db source (not \"webui\") keeps the
    conservative CLI lookup.
    """
    sid = "unknown-source-reasoning-9290"
    _setup_reasoning_session(tmp_path, monkeypatch, sid, source_db_value="messaging")
    captured = _capture_post(monkeypatch, {"effort": "high", "session_id": sid})
    _stub_reasoning_profile_side_effects(monkeypatch)

    lookup_called = False

    def _tracking_lookup(_sid, *, all_profiles=False):
        nonlocal lookup_called
        lookup_called = True
        return {}

    monkeypatch.setattr(routes, "_lookup_cli_session_metadata", _tracking_lookup)

    result = routes.handle_post(
        _FakeHandler(b"{}"), SimpleNamespace(path="/api/reasoning"),
    )

    assert result is True
    assert captured["status"] == 200, f"expected 200, got {captured}"
    assert lookup_called, (
        "unknown state.db source must keep the conservative lookup"
    )
    on_disk = _load_disk_session(tmp_path / "sessions", sid)
    assert on_disk["reasoning_effort"] == "high"
