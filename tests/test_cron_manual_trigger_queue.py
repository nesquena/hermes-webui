"""Regression tests for trigger-queued manual cron runs and lock-free ledger status."""

from __future__ import annotations

import datetime
import io
import json
import sys
import threading
import time
import types
from urllib.parse import urlparse

import pytest


class _StatusHandler:
    def __init__(self, path: str):
        self.status = None
        self.response_headers = {}
        self.headers = {}
        self.rfile = io.BytesIO(b"")
        self.wfile = io.BytesIO()
        self.command = "GET"
        self.path = path
        self.client_address = ("127.0.0.1", 12345)

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass

    def payload(self):
        raw = self.wfile.getvalue()
        return json.loads(raw.decode("utf-8")) if raw else {}


def _install_trigger_fakes(monkeypatch, *, heartbeat_age, rows, calls):
    cron_pkg = types.ModuleType("cron")
    cron_pkg.__path__ = []

    cron_jobs = types.ModuleType("cron.jobs")
    cron_jobs.get_ticker_heartbeat_age = lambda: heartbeat_age
    cron_jobs.trigger_job = lambda job_id: calls.append(("trigger", job_id)) or {"id": job_id}
    cron_jobs.save_job_output = lambda job_id, output: calls.append(("save", job_id, output))
    cron_jobs.mark_job_run = lambda job_id, success, error=None, delivery_error=None: calls.append(
        ("mark", job_id, success, error, delivery_error)
    )

    row_iter = iter(rows)
    last_row = rows[-1] if rows else None

    def _next_row(job_id):
        calls.append(("poll", job_id))
        return next(row_iter, last_row)

    cron_executions = types.ModuleType("cron.executions")
    cron_executions.latest_execution = _next_row

    cron_scheduler = types.ModuleType("cron.scheduler")
    cron_scheduler.SILENT_MARKER = "[SILENT]"
    cron_scheduler._deliver_result = lambda job, content: calls.append(("deliver", job["id"], content)) or None

    monkeypatch.setitem(sys.modules, "cron", cron_pkg)
    monkeypatch.setitem(sys.modules, "cron.jobs", cron_jobs)
    monkeypatch.setitem(sys.modules, "cron.executions", cron_executions)
    monkeypatch.setitem(sys.modules, "cron.scheduler", cron_scheduler)


def test_trigger_queued_manual_run_clears_claim_and_publishes_completion(monkeypatch):
    import api.routes as routes

    calls = []
    published = []
    _install_trigger_fakes(
        monkeypatch,
        heartbeat_age=12.0,
        rows=[
            {"id": "old-exec", "status": "completed"},
            {"id": "old-exec", "status": "completed"},
            {"id": "new-exec", "status": "running"},
            {"id": "new-exec", "status": "completed"},
        ],
        calls=calls,
    )
    monkeypatch.setattr(routes, "_CRON_TRIGGER_POLL_INTERVAL_S", 0.005)
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda *a, **k: pytest.fail("subprocess must not run when trigger queue completes"),
    )
    monkeypatch.setattr(
        routes,
        "_publish_session_list_changed",
        lambda reason, profile=None: published.append((reason, profile)),
    )

    routes._mark_cron_running("job-trig")
    routes._run_cron_tracked({"id": "job-trig"}, event_profile="dev")

    assert ("trigger", "job-trig") in calls
    assert not any(c[0] in ("save", "mark") for c in calls)
    assert routes._is_cron_running("job-trig") == (False, 0.0)
    assert published == [("cron_complete", "dev")]


def test_unclaimed_trigger_times_out_and_falls_back_to_subprocess(monkeypatch):
    import api.routes as routes

    calls = []
    _install_trigger_fakes(
        monkeypatch,
        heartbeat_age=15.0,
        rows=[
            {"id": "old-exec", "status": "completed"},
            {"id": "old-exec", "status": "completed"},
            {"id": "old-exec", "status": "completed"},
        ],
        calls=calls,
    )
    monkeypatch.setattr(routes, "_CRON_TRIGGER_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(routes, "_CRON_TRIGGER_CLAIM_TIMEOUT_S", 0.03)
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda job, home: calls.append(("subprocess", job["id"])) or (True, "fallback doc", "ok", None),
    )

    routes._mark_cron_running("job-fallback")
    routes._run_cron_tracked({"id": "job-fallback"})

    assert ("trigger", "job-fallback") in calls
    assert ("subprocess", "job-fallback") in calls
    assert ("mark", "job-fallback", True, None, None) in calls
    assert routes._is_cron_running("job-fallback") == (False, 0.0)


def test_claimed_trigger_exceeding_timeout_releases_watcher_without_duplicate_subprocess(monkeypatch):
    import api.routes as routes

    calls = []
    _install_trigger_fakes(
        monkeypatch,
        heartbeat_age=10.0,
        rows=[
            {"id": "old-exec", "status": "completed"},
            {"id": "new-exec", "status": "running"},
            {"id": "new-exec", "status": "running"},
        ],
        calls=calls,
    )
    monkeypatch.setattr(routes, "_CRON_TRIGGER_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(routes, "_cron_subprocess_result_timeout_seconds", lambda job: 0.03)
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda *a, **k: pytest.fail("already-claimed execution must never re-run in subprocess"),
    )

    routes._mark_cron_running("job-long")
    routes._run_cron_tracked({"id": "job-long"})

    assert ("trigger", "job-long") in calls
    assert routes._is_cron_running("job-long") == (False, 0.0)


def test_status_reads_inflight_ledger_without_waiting_on_cron_env_lock(tmp_path, monkeypatch):
    pytest.importorskip("cron.jobs")
    import api.profiles as profiles
    import api.routes as routes
    import cron.executions as cron_executions
    import hermes_constants

    if profiles._cron_store_scope_helpers() is None:
        pytest.skip("installed Agent predates lock-free cron_store_scope")

    base = (tmp_path / "base").resolve()
    alpha = base / "profiles" / "alpha"
    beta = base / "profiles" / "beta"
    for home in (base, alpha, beta):
        (home / "cron").mkdir(parents=True, exist_ok=True)
        if home != base:
            (home / "config.yaml").write_text("model: test\n", encoding="utf-8")

    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", base)
    monkeypatch.setattr(profiles, "_is_isolated_profile_mode", lambda: False)
    monkeypatch.setattr(routes, "_is_isolated_profile_mode", lambda: False)
    rows = [{"name": "default", "visible": True}, {"name": "alpha", "visible": True}, {"name": "beta", "visible": True}]
    monkeypatch.setattr(profiles, "list_profiles_api", lambda: [dict(r) for r in rows])
    monkeypatch.setattr(routes, "list_profiles_api", lambda: [dict(r) for r in rows])

    started_iso = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=12)).isoformat()
    seen_homes = []

    def fake_live_inflight(job_id):
        home = hermes_constants.get_hermes_home().resolve()
        seen_homes.append(home)
        if home == beta and job_id == "a1b2c3d4e5f6":
            return {"id": "exec-live", "job_id": job_id, "status": "running", "started_at": started_iso}
        return None

    monkeypatch.setattr(cron_executions, "live_inflight_execution", fake_live_inflight)

    ready = threading.Event()
    release = threading.Event()

    def hold_env_lock():
        with profiles.cron_profile_context_for_home(alpha):
            ready.set()
            release.wait(10.0)

    holder = threading.Thread(target=hold_env_lock, daemon=True)
    holder.start()
    assert ready.wait(2.0)

    out = {}

    def query_status():
        profiles.set_request_profile("beta")
        try:
            h = _StatusHandler("/api/crons/status?job_id=a1b2c3d4e5f6")
            routes.handle_get(h, urlparse(h.path))
            out["status"] = h.status
            out["payload"] = h.payload()
        finally:
            profiles.clear_request_profile()

    try:
        reader = threading.Thread(target=query_status, daemon=True)
        t0 = time.monotonic()
        reader.start()
        reader.join(2.0)
        elapsed_wall = time.monotonic() - t0
        assert not reader.is_alive(), "/api/crons/status?job_id=... blocked on _cron_env_lock"
    finally:
        release.set()
        holder.join(2.0)

    assert elapsed_wall < 2.0
    assert out["status"] == 200
    assert out["payload"]["running"] is True
    assert out["payload"]["elapsed"] >= 10.0
    assert seen_homes == [beta]


def test_status_does_not_wait_on_cron_env_lock_on_older_agents(tmp_path, monkeypatch):
    import api.profiles as profiles
    import api.routes as routes

    base = (tmp_path / "base").resolve()
    alpha = base / "profiles" / "alpha"
    (alpha / "cron").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", base)
    monkeypatch.setattr(profiles, "_cron_store_scope_helpers", lambda: None)
    monkeypatch.setattr(profiles, "_resolve_hermes_home_override", lambda: None)

    ready = threading.Event()
    release = threading.Event()

    def hold_env_lock():
        with profiles.cron_profile_context_for_home(alpha):
            ready.set()
            release.wait(10.0)

    holder = threading.Thread(target=hold_env_lock, daemon=True)
    holder.start()
    assert ready.wait(2.0)

    out = {}

    def query_status():
        h = _StatusHandler("/api/crons/status?job_id=a1b2c3d4e5f6")
        routes.handle_get(h, urlparse(h.path))
        out["status"] = h.status
        out["payload"] = h.payload()

    try:
        reader = threading.Thread(target=query_status, daemon=True)
        reader.start()
        reader.join(2.0)
        assert not reader.is_alive(), "older-Agent status query blocked on _cron_env_lock"
    finally:
        release.set()
        holder.join(2.0)

    assert out["status"] == 200
    assert out["payload"] == {"job_id": "a1b2c3d4e5f6", "running": False, "elapsed": 0.0}
