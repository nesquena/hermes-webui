"""Regression tests for #9704: mid-rebuild external _index.json writes must not be certified as fresh."""

from __future__ import annotations

import json
import threading
from io import BytesIO
from urllib.parse import urlparse

import api.models as models
import api.routes as routes
from tests.test_issue8986_session_list_builder_index_write import _store


class _Handler:
    def __init__(self, path: str, body: dict | None = None):
        raw = json.dumps(body or {}).encode("utf-8")
        self.path = path
        self.command = "POST" if body is not None else "GET"
        self.headers = {"Content-Length": str(len(raw)), "Content-Type": "application/json"}
        self.rfile = BytesIO(raw)
        self.wfile = BytesIO()
        self.client_address = ("127.0.0.1", 1)
        self.status = None

    def send_response(self, status):
        self.status = status

    def send_header(self, *_a):
        pass

    def end_headers(self):
        pass

    def log_message(self, *_a, **_k):
        pass

    def _safe_webui_print(self, *_a, **_k):
        pass


def _save_session(tmp_path, sid: str, title: str, workspace: str, ts: float = 1000.0):
    s = models.Session(
        session_id=sid,
        title=title,
        workspace=workspace,
        messages=[
            {"role": "user", "content": "q", "timestamp": ts},
            {"role": "assistant", "content": "r", "timestamp": ts + 1},
        ],
        created_at=ts,
        updated_at=ts + 1,
    )
    s.save(touch_updated_at=False)
    return s


def test_external_index_write_mid_rebuild_is_not_certified_as_fresh(tmp_path, monkeypatch):
    _store(tmp_path, monkeypatch, show_cli=False)
    ws_old = str(tmp_path / "ws_old")
    ws_new = str(tmp_path / "ws_new")
    (tmp_path / "ws_old").mkdir()
    (tmp_path / "ws_new").mkdir()

    sid = "sess_9704_race"
    _save_session(tmp_path, sid, "Before Update", ws_old, ts=1000.0)
    routes._clear_session_list_cache()

    fired = {"done": False}
    real_build = routes._build_session_list_cache_payload
    build_count = {"n": 0}

    def racing_build(*args, **kwargs):
        build_count["n"] += 1
        payload = real_build(*args, **kwargs)
        if not fired["done"]:
            fired["done"] = True

            def external_save():
                s = models.Session.load(sid)
                assert s is not None
                s.workspace = ws_new
                s.title = "After Concurrent Save"
                s.save(touch_updated_at=False)

            writer = threading.Thread(target=external_save)
            writer.start()
            writer.join(timeout=5)
            assert not writer.is_alive()
        return payload

    monkeypatch.setattr(routes, "_build_session_list_cache_payload", racing_build)

    # First GET builds stale snapshot ("Before Update"), while an external save
    # updates _index.json before the owner certifies the cache entry.
    h1 = _Handler("/api/sessions")
    routes.handle_get(h1, urlparse(h1.path))
    assert h1.status == 200
    assert fired["done"]

    # Next GET inside the TTL must NOT serve the stale snapshot as fresh.
    h2 = _Handler("/api/sessions")
    routes.handle_get(h2, urlparse(h2.path))
    assert h2.status == 200
    rows = {r["session_id"]: r for r in json.loads(h2.wfile.getvalue())["sessions"]}
    assert rows[sid]["title"] == "After Concurrent Save", (
        f"stale title served from cache after mid-rebuild index write (builds={build_count['n']})"
    )
    assert build_count["n"] >= 2


def test_external_index_write_with_identical_stat_refuses_certification():
    pre = ("db-1", "wal-1", "gw-1", (1000, 123), "settings-1", "fp-1", "allp-1", 1)
    same_idx_post = ("db-1", "wal-1", "gw-1", (1000, 123), "settings-1", "fp-1", "allp-1", 1)
    moved_idx_post = ("db-1", "wal-1", "gw-1", (2000, 123), "settings-1", "fp-1", "allp-1", 1)
    original = routes._session_list_cache_source_stamp_snapshot
    try:
        routes._session_list_cache_source_stamp_snapshot = lambda _key: moved_idx_post
        assert (
            routes._session_list_cache_certified_stamp(
                ("k",), pre, external_index_write_changed=True
            )
            == pre
        )
        routes._session_list_cache_source_stamp_snapshot = lambda _key: same_idx_post
        assert (
            routes._session_list_cache_certified_stamp(
                ("k",), pre, external_index_write_changed=True
            )
            is None
        )
    finally:
        routes._session_list_cache_source_stamp_snapshot = original


def test_builder_owned_index_write_keeps_cached_entry_fresh(tmp_path, monkeypatch):
    from tests.test_issue8986_session_list_no_hold import _real_state_db_env

    env = _real_state_db_env(tmp_path, monkeypatch)
    build_count = {"n": 0}

    def builder_that_calls_write_session_index():
        build_count["n"] += 1
        payload = env.read()
        models._write_session_index(updates=None)
        return payload

    def must_not_rebuild():
        raise AssertionError("builder-owned _write_session_index should stay fresh")

    try:
        routes._get_cached_session_list_payload(
            key=env.key, builder=builder_that_calls_write_session_index
        )
        assert (
            routes._get_cached_session_list_payload(key=env.key, builder=must_not_rebuild)
            == env.read()
        )
        assert build_count["n"] == 1
    finally:
        routes._session_list_cache_clear()


def test_background_rebuild_does_not_certify_concurrent_external_index_write(tmp_path, monkeypatch):
    from tests.test_issue8986_session_list_no_hold import (
        _join_background_rebuilds,
        _real_state_db_env,
    )

    env = _real_state_db_env(tmp_path, monkeypatch)
    fired = {"done": False}
    build_count = {"n": 0}

    def racing_builder():
        build_count["n"] += 1
        payload = env.read()
        if build_count["n"] == 2 and not fired["done"]:
            fired["done"] = True

            def external_write():
                models._write_session_index(updates=None)

            t = threading.Thread(target=external_write)
            t.start()
            t.join(timeout=5)
            assert not t.is_alive()
        return payload

    try:
        routes._get_cached_session_list_payload(key=env.key, builder=racing_builder)
        with routes._SESSIONS_CACHE_LOCK:
            ts, stamp, payload = routes._SESSIONS_CACHE[env.key]
            routes._SESSIONS_CACHE[env.key] = (
                ts - routes._SESSIONS_CACHE_TTL_SECONDS - 1.0,
                stamp,
                payload,
            )
        # Triggers stale-by-age background rebuild that races an external _write_session_index.
        routes._get_cached_session_list_payload(key=env.key, builder=racing_builder)
        _join_background_rebuilds()
        assert fired["done"]
        # Next GET must rebuild rather than accept the stale certified entry.
        routes._get_cached_session_list_payload(key=env.key, builder=racing_builder)
        assert build_count["n"] >= 3
    finally:
        _join_background_rebuilds()
        routes._session_list_cache_clear()


def test_external_index_write_paused_after_replace_is_not_certified_as_fresh(tmp_path, monkeypatch):
    """If an external writer replaces _index.json and pauses before exiting its scope,
    the cache builder must still observe active > 0 and refuse to fold the new stat
    into the stale payload's certified stamp.
    """
    _store(tmp_path, monkeypatch, show_cli=False)
    ws_old = str(tmp_path / "ws_old_pause")
    ws_new = str(tmp_path / "ws_new_pause")
    (tmp_path / "ws_old_pause").mkdir()
    (tmp_path / "ws_new_pause").mkdir()

    sid = "sess_9704_pause_after_replace"
    _save_session(tmp_path, sid, "Before Pause Save", ws_old, ts=1000.0)
    routes._clear_session_list_cache()

    real_replace = models._safe_replace
    real_build = routes._build_session_list_cache_payload
    replaced = threading.Event()
    release_writer = threading.Event()
    writer_holder: dict[str, threading.Thread] = {}
    pause_armed = {"active": False, "paused_once": False}
    build_count = {"n": 0}

    def pausing_replace(src, dst):
        real_replace(src, dst)
        if (
            pause_armed["active"]
            and not pause_armed["paused_once"]
            and str(dst).endswith("_index.json")
        ):
            pause_armed["paused_once"] = True
            replaced.set()
            assert release_writer.wait(timeout=5), "timed out waiting to release paused writer"

    def racing_build(*args, **kwargs):
        build_count["n"] += 1
        payload = real_build(*args, **kwargs)
        if build_count["n"] == 1:
            pause_armed["active"] = True

            def external_save():
                s = models.Session.load(sid)
                assert s is not None
                s.workspace = ws_new
                s.title = "After Paused Replace"
                s.save(touch_updated_at=False)

            writer = threading.Thread(target=external_save)
            writer_holder["t"] = writer
            writer.start()
            assert replaced.wait(timeout=5), "writer did not reach post-replace pause"
        return payload

    monkeypatch.setattr(models, "_safe_replace", pausing_replace)
    monkeypatch.setattr(routes, "_build_session_list_cache_payload", racing_build)

    try:
        # First GET builds stale rows and certifies while the writer is paused
        # right after _safe_replace() inside external_session_index_write_scope().
        h1 = _Handler("/api/sessions")
        routes.handle_get(h1, urlparse(h1.path))
        assert h1.status == 200
        assert pause_armed["paused_once"]
        assert models.external_session_index_write_state()[1] >= 1

        release_writer.set()
        writer_holder["t"].join(timeout=5)
        assert not writer_holder["t"].is_alive()
        assert models.external_session_index_write_state()[1] == 0

        # Next GET inside TTL must rebuild and return the new title.
        h2 = _Handler("/api/sessions")
        routes.handle_get(h2, urlparse(h2.path))
        assert h2.status == 200
        rows = {r["session_id"]: r for r in json.loads(h2.wfile.getvalue())["sessions"]}
        assert rows[sid]["title"] == "After Paused Replace", (
            f"stale title certified while writer paused after replace (builds={build_count['n']})"
        )
        assert build_count["n"] >= 2
    finally:
        release_writer.set()
        t = writer_holder.get("t")
        if t is not None and t.is_alive():
            t.join(timeout=5)


def test_external_index_write_scope_cleans_up_active_on_exception():
    pre_ver, pre_active = models.external_session_index_write_state()
    assert pre_active == 0
    try:
        with models.external_session_index_write_scope():
            mid_ver, mid_active = models.external_session_index_write_state()
            assert mid_active == 1
            assert mid_ver == pre_ver + 1
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    post_ver, post_active = models.external_session_index_write_state()
    assert post_active == 0
    assert post_ver == pre_ver + 2


def test_external_index_write_with_unreadable_post_stamp_refuses_certification():
    pre = ("db-1", "wal-1", "gw-1", (1000, 123), "settings-1", "fp-1", "allp-1", 1)
    original = routes._session_list_cache_source_stamp_snapshot
    try:
        routes._session_list_cache_source_stamp_snapshot = lambda _key: None
        assert (
            routes._session_list_cache_certified_stamp(
                ("k",), pre, external_index_write_changed=True
            )
            is None
        )
    finally:
        routes._session_list_cache_source_stamp_snapshot = original


def test_recovery_index_rebuild_uses_external_write_scope(tmp_path, monkeypatch):
    import api.session_recovery as session_recovery

    _store(tmp_path, monkeypatch, show_cli=False)
    ws_old = str(tmp_path / "ws_rec_old")
    (tmp_path / "ws_rec_old").mkdir()
    _save_session(tmp_path, "sess_9704_recovery", "Initial Title", ws_old, ts=1000.0)
    routes._clear_session_list_cache()

    session_dir = models.SESSION_DIR
    sidecar_path = session_dir / "sess_9704_recovery.json"
    data = json.loads(sidecar_path.read_text(encoding="utf-8"))
    data["title"] = "Recovered Title"
    sidecar_path.write_text(json.dumps(data), encoding="utf-8")

    real_replace = session_recovery.os.replace
    seen_active = {"value": None}
    pre_ver, _ = models.external_session_index_write_state()

    def spy_replace(src, dst):
        if str(dst).endswith("_index.json"):
            seen_active["value"] = models.external_session_index_write_state()[1]
        return real_replace(src, dst)

    monkeypatch.setattr(session_recovery.os, "replace", spy_replace)
    session_recovery._rebuild_recovery_session_index(session_dir)
    post_ver, post_active = models.external_session_index_write_state()

    assert seen_active["value"] == 1
    assert post_active == 0
    assert post_ver == pre_ver + 2

