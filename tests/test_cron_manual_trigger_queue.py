"""Regression tests for trigger-queued manual cron runs and lock-free ledger status."""

from __future__ import annotations

from contextlib import contextmanager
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


def _install_trigger_fakes(
    monkeypatch,
    *,
    heartbeat_age,
    rows,
    calls,
    trigger_result="DEFAULT",
    trigger_error=None,
    live_job="UNSET",
    on_update=None,
):
    cron_pkg = types.ModuleType("cron")
    cron_pkg.__path__ = []

    cron_jobs = types.ModuleType("cron.jobs")
    cron_jobs.get_ticker_heartbeat_age = lambda: heartbeat_age
    if live_job != "UNSET":
        cron_jobs.get_job = lambda job_id: live_job() if callable(live_job) else live_job
    if on_update is not None:
        cron_jobs.update_job = on_update

    def _trigger(job_id):
        calls.append(("trigger", job_id))
        if trigger_error is not None:
            raise trigger_error
        return {"id": job_id} if trigger_result == "DEFAULT" else trigger_result

    cron_jobs.trigger_job = _trigger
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


def test_unclaimed_trigger_cancels_and_falls_back_to_subprocess(monkeypatch):
    import api.routes as routes

    calls = []
    queued_doc = {
        "id": "job-fallback",
        "enabled": True,
        "state": "scheduled",
        "next_run_at": "2026-12-11T10:00:00+00:00",
        "manual_run_at": "2026-12-11T10:00:00+00:00",
        "manual_run_restore_at": "2026-12-11T11:00:00+00:00",
    }
    updates = []
    _install_trigger_fakes(
        monkeypatch,
        heartbeat_age=15.0,
        rows=[
            {"id": "old-exec", "status": "completed"},
            {"id": "old-exec", "status": "completed"},
            {"id": "old-exec", "status": "completed"},
        ],
        calls=calls,
        trigger_result=dict(queued_doc),
        live_job=lambda: dict(queued_doc),
        on_update=lambda job_id, payload: updates.append((job_id, payload)) or dict(queued_doc, **payload),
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
    assert updates == [
        (
            "job-fallback",
            {
                "next_run_at": "2026-12-11T11:00:00+00:00",
                "manual_run_at": None,
                "manual_run_restore_at": None,
                "manual_run_prompt": None,
            },
        )
    ]
    assert ("subprocess", "job-fallback") in calls
    assert ("mark", "job-fallback", True, None, None) in calls
    assert routes._is_cron_running("job-fallback") == (False, 0.0)


def test_late_claimed_trigger_at_deadline_does_not_double_run(monkeypatch):
    import api.routes as routes

    calls = []
    get_count = {"n": 0}

    def _live_job():
        get_count["n"] += 1
        if get_count["n"] == 1:
            return {"id": "job-late", "enabled": True, "state": "scheduled"}
        # Claimed by ticker right at the deadline (manual_run_at consumed, next_run_at restored).
        return {
            "id": "job-late",
            "enabled": True,
            "state": "scheduled",
            "next_run_at": "2026-12-11T11:00:00+00:00",
            "manual_run_at": None,
        }

    updates = []
    _install_trigger_fakes(
        monkeypatch,
        heartbeat_age=15.0,
        rows=[
            {"id": "old-exec", "status": "completed"},
            {"id": "old-exec", "status": "completed"},
            {"id": "old-exec", "status": "completed"},
        ],
        calls=calls,
        trigger_result={
            "id": "job-late",
            "manual_run_at": "2026-12-11T10:00:00+00:00",
            "next_run_at": "2026-12-11T10:00:00+00:00",
        },
        live_job=_live_job,
        on_update=lambda job_id, payload: updates.append((job_id, payload)),
    )
    monkeypatch.setattr(routes, "_CRON_TRIGGER_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(routes, "_CRON_TRIGGER_CLAIM_TIMEOUT_S", 0.03)
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda *a, **k: pytest.fail("already-consumed trigger must not double-run in subprocess"),
    )

    routes._mark_cron_running("job-late")
    routes._run_cron_tracked({"id": "job-late"})

    assert ("trigger", "job-late") in calls
    assert updates == []
    assert routes._is_cron_running("job-late") == (False, 0.0)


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


@pytest.mark.parametrize("heartbeat_age", [None, 240.0])
def test_stale_or_missing_heartbeat_falls_back_to_subprocess(monkeypatch, heartbeat_age):
    import api.routes as routes

    calls = []
    _install_trigger_fakes(monkeypatch, heartbeat_age=heartbeat_age, rows=[], calls=calls)
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda job, home: calls.append(("subprocess", job["id"])) or (True, "out", "ok", None),
    )

    routes._mark_cron_running("job-stale")
    routes._run_cron_tracked({"id": "job-stale"})

    assert ("trigger", "job-stale") not in calls
    assert ("subprocess", "job-stale") in calls
    assert routes._is_cron_running("job-stale") == (False, 0.0)


def test_cross_profile_run_bypasses_trigger_queue(tmp_path, monkeypatch):
    import api.profiles as profiles
    import api.routes as routes

    calls = []
    _install_trigger_fakes(monkeypatch, heartbeat_age=5.0, rows=[], calls=calls)
    monkeypatch.setattr(
        profiles,
        "cron_profile_context_for_home",
        lambda home: _noop_ctx(),
    )
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda job, home: calls.append(("subprocess", job["id"], home)) or (True, "out", "ok", None),
    )

    owner = tmp_path / "owner"
    runner = tmp_path / "runner"
    owner.mkdir()
    runner.mkdir()

    routes._mark_cron_running("job-xprof")
    routes._run_cron_tracked({"id": "job-xprof"}, profile_home=owner, execution_profile_home=runner)

    assert ("trigger", "job-xprof") not in calls
    assert ("subprocess", "job-xprof", runner) in calls


def test_trigger_exception_before_queue_falls_back_but_watcher_error_does_not(monkeypatch):
    import api.routes as routes

    # Before queueing succeeds: fall back to subprocess.
    calls = []
    _install_trigger_fakes(
        monkeypatch,
        heartbeat_age=5.0,
        rows=[],
        calls=calls,
        trigger_error=RuntimeError("db busy"),
    )
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda job, home: calls.append(("subprocess", job["id"])) or (True, "out", "ok", None),
    )
    routes._mark_cron_running("job-err-pre")
    routes._run_cron_tracked({"id": "job-err-pre"})
    assert ("subprocess", "job-err-pre") in calls

    # After queueing succeeds: watcher failure must NOT start subprocess.
    calls2 = []
    _install_trigger_fakes(monkeypatch, heartbeat_age=5.0, rows=[], calls=calls2)
    monkeypatch.setattr(
        routes,
        "_cron_subprocess_result_timeout_seconds",
        lambda job: (_ for _ in ()).throw(RuntimeError("boom after queue")),
    )
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda *a, **k: pytest.fail("must not fall back to subprocess after trigger queued"),
    )
    routes._mark_cron_running("job-err-post")
    routes._run_cron_tracked({"id": "job-err-post"})
    assert ("trigger", "job-err-post") in calls2
    assert routes._is_cron_running("job-err-post") == (False, 0.0)


def test_missing_job_trigger_returns_immediately_without_waiting_or_subprocess(monkeypatch):
    import api.routes as routes

    calls = []
    _install_trigger_fakes(
        monkeypatch,
        heartbeat_age=5.0,
        rows=[],
        calls=calls,
        trigger_result=None,
    )
    monkeypatch.setattr(routes, "_CRON_TRIGGER_POLL_INTERVAL_S", 10.0)
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda *a, **k: pytest.fail("missing job must not run in subprocess"),
    )

    t0 = time.monotonic()
    routes._mark_cron_running("job-gone")
    routes._run_cron_tracked({"id": "job-gone"})

    assert time.monotonic() - t0 < 1.0
    assert calls == [("poll", "job-gone"), ("trigger", "job-gone")]
    assert routes._is_cron_running("job-gone") == (False, 0.0)


def test_post_claim_timeout_starts_at_claim_time_not_queue_time(monkeypatch):
    import api.routes as routes

    calls = []
    _install_trigger_fakes(
        monkeypatch,
        heartbeat_age=5.0,
        rows=[
            {"id": "old-exec", "status": "completed"},  # baseline
            {"id": "old-exec", "status": "completed"},  # poll 1 (waiting for claim)
            {"id": "old-exec", "status": "completed"},  # poll 2 (waiting > result_timeout)
            {"id": "new-exec", "status": "running"},    # poll 3 (claimed!)
            {"id": "new-exec", "status": "completed"},  # poll 4 (finished within result_timeout)
        ],
        calls=calls,
    )
    monkeypatch.setattr(routes, "_CRON_TRIGGER_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(routes, "_CRON_TRIGGER_CLAIM_TIMEOUT_S", 0.5)
    monkeypatch.setattr(routes, "_cron_subprocess_result_timeout_seconds", lambda job: 0.025)
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda *a, **k: pytest.fail("subprocess must not run"),
    )

    routes._mark_cron_running("job-short")
    routes._run_cron_tracked({"id": "job-short"})

    poll_count = sum(1 for c in calls if c[0] == "poll")
    # 1 baseline + 4 polls means it stayed alive past claim and observed completion.
    assert poll_count == 5


@pytest.mark.parametrize(
    "job_doc",
    [
        {"id": "job-paused", "enabled": False, "state": "paused", "paused_at": "2026-12-10T00:00:00Z", "paused_reason": "maint"},
        {"id": "job-disabled", "enabled": False, "state": "scheduled"},
        {"id": "job-half-paused", "enabled": True, "state": "paused"},
        {"id": "job-terminal", "enabled": False, "state": "completed"},
    ],
)
def test_non_active_job_bypasses_trigger_queue_to_preserve_state(monkeypatch, job_doc):
    import api.routes as routes

    calls = []
    _install_trigger_fakes(monkeypatch, heartbeat_age=5.0, rows=[], calls=calls)
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda job, home: calls.append(("subprocess", job["id"])) or (True, "out", "ok", None),
    )

    routes._mark_cron_running(job_doc["id"])
    routes._run_cron_tracked(job_doc)

    assert ("trigger", job_doc["id"]) not in calls
    assert ("subprocess", job_doc["id"]) in calls
    assert routes._is_cron_running(job_doc["id"]) == (False, 0.0)


def test_concurrently_paused_job_bypasses_trigger_queue_under_lock(monkeypatch):
    import api.routes as routes

    calls = []
    paused_live = {
        "id": "job-race",
        "enabled": False,
        "state": "paused",
        "paused_at": "2026-12-10T00:00:00Z",
        "paused_reason": "paused mid-dispatch",
    }
    _install_trigger_fakes(
        monkeypatch,
        heartbeat_age=5.0,
        rows=[],
        calls=calls,
        live_job=paused_live,
    )
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda job, home: calls.append(("subprocess", job["id"])) or (True, "out", "ok", None),
    )

    routes._mark_cron_running("job-race")
    # Caller snapshot was active, but live persisted state was paused before trigger_job.
    routes._run_cron_tracked({"id": "job-race", "enabled": True, "state": "scheduled"})

    assert ("trigger", "job-race") not in calls
    assert ("subprocess", "job-race") in calls
    assert routes._is_cron_running("job-race") == (False, 0.0)


def test_paused_job_manual_run_preserves_persisted_state_with_live_ticker(tmp_path, monkeypatch):
    """Real caller (_handle_cron_run -> _run_cron_tracked) + real cron.jobs producer."""
    cron_jobs = pytest.importorskip("cron.jobs")
    pytest.importorskip("cron.executions")
    import api.profiles as profiles
    import api.routes as routes

    home = (tmp_path / "home").resolve()
    (home / "cron").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: home)
    monkeypatch.setattr(routes, "_profile_home_for_cron_job", lambda job: home)
    monkeypatch.setattr(routes, "_event_profile_for_cron_job", lambda job: None)

    with profiles.cron_store_scope_for_home(home):
        created = cron_jobs.create_job(prompt="ping", schedule="every 1h", name="Paused check")
        job_id = created["id"]
        paused = cron_jobs.pause_job(job_id, reason="maintenance")
        cron_jobs.record_ticker_heartbeat()

    ran = []
    done = threading.Event()
    orig_mark_done = routes._mark_cron_done

    def _capture_subprocess(job, execution_profile_home):
        ran.append((job["id"], execution_profile_home))
        return True, "manual output", "ok", None

    def _notify_done(jid):
        try:
            return orig_mark_done(jid)
        finally:
            if jid == job_id:
                done.set()

    monkeypatch.setattr(routes, "_run_cron_job_in_profile_subprocess", _capture_subprocess)
    monkeypatch.setattr(routes, "_mark_cron_done", _notify_done)

    h = _StatusHandler("/api/crons/run")
    with profiles.cron_store_scope_for_home(home):
        routes._handle_cron_run(h, {"job_id": job_id})

    assert h.status == 200
    assert h.payload()["ok"] is True
    assert done.wait(5.0), "manual cron worker did not complete"
    assert ran == [(job_id, home)]

    with profiles.cron_store_scope_for_home(home):
        after = cron_jobs.get_job(job_id)

    assert after is not None
    assert after["enabled"] is False
    assert after["state"] == "paused"
    assert after["paused_at"] == paused["paused_at"]
    assert after["paused_reason"] == "maintenance"
    assert after.get("manual_run_at") is None


def test_unclaimed_trigger_with_dead_ticker_executes_via_fallback_and_restores_schedule(tmp_path, monkeypatch):
    """Real caller + real cron.jobs producer: a fresh-looking heartbeat from a dead ticker
    must still execute the manual run (cancel unclaimed trigger + fall back to subprocess)
    instead of silently dropping it."""
    cron_jobs = pytest.importorskip("cron.jobs")
    pytest.importorskip("cron.executions")
    import api.profiles as profiles
    import api.routes as routes

    home = (tmp_path / "home").resolve()
    (home / "cron").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: home)
    monkeypatch.setattr(routes, "_profile_home_for_cron_job", lambda job: home)
    monkeypatch.setattr(routes, "_event_profile_for_cron_job", lambda job: None)
    monkeypatch.setattr(routes, "_CRON_TRIGGER_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(routes, "_CRON_TRIGGER_CLAIM_TIMEOUT_S", 0.03)

    with profiles.cron_store_scope_for_home(home):
        created = cron_jobs.create_job(prompt="ping", schedule="every 1h", name="Dead ticker check")
        job_id = created["id"]
        # Stamp a fresh heartbeat with no live ticker consuming jobs.
        cron_jobs.record_ticker_heartbeat()

    ran = []
    done = threading.Event()
    orig_mark_done = routes._mark_cron_done

    def _capture_subprocess(job, execution_profile_home):
        ran.append((job["id"], execution_profile_home))
        return True, "manual output", "ok", None

    def _notify_done(jid):
        try:
            return orig_mark_done(jid)
        finally:
            if jid == job_id:
                done.set()

    monkeypatch.setattr(routes, "_run_cron_job_in_profile_subprocess", _capture_subprocess)
    monkeypatch.setattr(routes, "_mark_cron_done", _notify_done)

    h = _StatusHandler("/api/crons/run")
    with profiles.cron_store_scope_for_home(home):
        routes._handle_cron_run(h, {"job_id": job_id})

    assert h.status == 200
    assert h.payload()["ok"] is True
    assert done.wait(5.0), "manual cron worker did not complete"
    assert ran == [(job_id, home)]

    with profiles.cron_store_scope_for_home(home):
        after = cron_jobs.get_job(job_id)

    assert after is not None
    assert after["last_status"] == "ok"
    assert after.get("manual_run_at") is None
    assert after.get("manual_run_restore_at") is None


def test_cron_execution_running_handles_bad_timestamp_and_missing_cron_dir(tmp_path, monkeypatch):
    import api.profiles as profiles
    import api.routes as routes

    cron_pkg = types.ModuleType("cron")
    cron_pkg.__path__ = []
    cron_executions = types.ModuleType("cron.executions")
    seen = []

    def _fake_live(job_id):
        seen.append(job_id)
        if job_id == "bad-ts":
            return {"id": "e1", "status": "running", "started_at": "not-a-timestamp"}
        if job_id == "epoch-ts":
            return {"id": "e2", "status": "running", "started_at": time.time() - 15.0}
        return None

    cron_executions.live_inflight_execution = _fake_live
    monkeypatch.setitem(sys.modules, "cron", cron_pkg)
    monkeypatch.setitem(sys.modules, "cron.executions", cron_executions)

    # Missing <home>/cron directory must short-circuit without touching SQLite.
    ghost_home = tmp_path / "deleted-profile"
    ghost_home.mkdir()
    monkeypatch.setattr(profiles, "lock_free_hermes_home_scope", lambda: _yield_val(ghost_home))
    assert routes._cron_execution_running("bad-ts") == (False, 0.0)
    assert seen == []

    # Live <home>/cron directory: bad timestamp still reports running=True; numeric epoch works.
    live_home = tmp_path / "live-profile"
    (live_home / "cron").mkdir(parents=True)
    monkeypatch.setattr(profiles, "lock_free_hermes_home_scope", lambda: _yield_val(live_home))

    assert routes._cron_execution_running("bad-ts") == (True, 0.0)
    running, elapsed = routes._cron_execution_running("epoch-ts")
    assert running is True
    assert elapsed >= 14.0


@contextmanager
def _noop_ctx():
    yield


@contextmanager
def _yield_val(val):
    yield val


@contextmanager
def _hold_cron_env_lock(profiles, home):
    ready = threading.Event()
    release = threading.Event()

    def _hold():
        with profiles.cron_profile_context_for_home(home):
            ready.set()
            release.wait(10.0)

    holder = threading.Thread(target=_hold, daemon=True)
    holder.start()
    assert ready.wait(2.0)
    try:
        yield
    finally:
        release.set()
        holder.join(2.0)


def test_status_reads_inflight_ledger_without_waiting_on_cron_env_lock(tmp_path, monkeypatch):
    pytest.importorskip("cron.executions")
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

    with _hold_cron_env_lock(profiles, alpha):
        reader = threading.Thread(target=query_status, daemon=True)
        t0 = time.monotonic()
        reader.start()
        reader.join(2.0)
        elapsed_wall = time.monotonic() - t0
        assert not reader.is_alive(), "/api/crons/status?job_id=... blocked on _cron_env_lock"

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

    out = {}

    def query_status():
        h = _StatusHandler("/api/crons/status?job_id=a1b2c3d4e5f6")
        routes.handle_get(h, urlparse(h.path))
        out["status"] = h.status
        out["payload"] = h.payload()

    with _hold_cron_env_lock(profiles, alpha):
        reader = threading.Thread(target=query_status, daemon=True)
        reader.start()
        reader.join(2.0)
        assert not reader.is_alive(), "older-Agent status query blocked on _cron_env_lock"

    assert out["status"] == 200
    assert out["payload"] == {"job_id": "a1b2c3d4e5f6", "running": False, "elapsed": 0.0}


def test_status_reports_cross_container_inflight_run_when_ticker_live(tmp_path, monkeypatch):
    """Finding A1 + B5: live_inflight_execution returns None across PID namespaces;
    both ?job_id= and parameterless /api/crons/status fall back to ledger when ticker is live."""
    import api.profiles as profiles
    import api.routes as routes

    live_home = tmp_path / "live-profile"
    (live_home / "cron").mkdir(parents=True)
    monkeypatch.setattr(profiles, "lock_free_hermes_home_scope", lambda: _yield_val(live_home))

    started_iso = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=20)).isoformat()
    cron_pkg = types.ModuleType("cron")
    cron_pkg.__path__ = []
    cron_executions = types.ModuleType("cron.executions")
    cron_executions.live_inflight_execution = lambda job_id: None
    cron_executions.list_executions = lambda job_id=None, limit=50: [
        {"id": "m1", "job_id": "job-gw", "status": "missed", "claimed_at": started_iso},
        {"id": "e1", "job_id": "job-gw", "status": "running", "started_at": started_iso},
    ]
    heartbeat = {"age": 10.0}
    cron_jobs = types.ModuleType("cron.jobs")
    cron_jobs.get_ticker_heartbeat_age = lambda: heartbeat["age"]

    monkeypatch.setitem(sys.modules, "cron", cron_pkg)
    monkeypatch.setitem(sys.modules, "cron.executions", cron_executions)
    monkeypatch.setitem(sys.modules, "cron.jobs", cron_jobs)

    # Fresh ticker heartbeat: both ?job_id= and parameterless /api/crons/status report the gateway run.
    running, elapsed = routes._cron_execution_running("job-gw")
    assert running is True and elapsed >= 18.0

    h = _StatusHandler("/api/crons/status")
    routes._handle_cron_status(h, urlparse(h.path))
    assert h.status == 200
    assert "job-gw" in h.payload()["running"]

    # Stale ticker heartbeat: must not trust unverified ledger rows.
    heartbeat["age"] = 999.0
    assert routes._cron_execution_running("job-gw") == (False, 0.0)


def test_missed_row_does_not_shadow_completed_execution(monkeypatch):
    """Finding A2 + C5: list_executions skips newer 'missed' rows."""
    import api.routes as routes

    calls = []
    _install_trigger_fakes(monkeypatch, heartbeat_age=5.0, rows=[], calls=calls)
    polls = iter([
        [{"id": "old-exec", "status": "completed"}],
        [
            {"id": "missed-1", "status": "missed"},
            {"id": "new-exec", "status": "completed"},
        ],
    ])
    sys.modules["cron.executions"].list_executions = lambda job_id=None, limit=10: next(polls, [])

    monkeypatch.setattr(routes, "_CRON_TRIGGER_POLL_INTERVAL_S", 0.005)
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda *a, **k: pytest.fail("completed run shadowed by missed row must not fall back"),
    )

    routes._mark_cron_running("job-miss")
    routes._run_cron_tracked({"id": "job-miss"})
    assert routes._is_cron_running("job-miss") == (False, 0.0)


@pytest.mark.parametrize("case", ["no_get_job", "no_update_job", "no_marker", "update_returns_none"])
def test_claim_timeout_refuses_fallback_when_trigger_cannot_be_safely_cancelled(monkeypatch, case):
    """Findings B1+C1, A5+B2+C2, C4: never fall back to subprocess without proving cancellation."""
    import api.routes as routes

    calls = []
    marker = "2026-12-11T10:00:00+00:00"
    queued_doc = {
        "id": "job-safe",
        "enabled": True,
        "state": "scheduled",
        "next_run_at": marker,
        "manual_run_at": marker,
        "manual_run_restore_at": "2026-12-11T11:00:00+00:00",
    }
    _install_trigger_fakes(
        monkeypatch,
        heartbeat_age=5.0,
        rows=[{"id": "old", "status": "completed"}],
        calls=calls,
        trigger_result={"id": "job-safe"} if case == "no_marker" else dict(queued_doc),
        live_job="UNSET" if case == "no_get_job" else dict(queued_doc),
        on_update=None if case == "no_update_job" else (lambda jid, p: None if case == "update_returns_none" else dict(queued_doc)),
    )
    monkeypatch.setattr(routes, "_CRON_TRIGGER_POLL_INTERVAL_S", 0.005)
    monkeypatch.setattr(routes, "_CRON_TRIGGER_CLAIM_TIMEOUT_S", 0.015)
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda *a, **k: pytest.fail(f"{case}: must not spawn duplicate subprocess"),
    )

    routes._mark_cron_running("job-safe")
    routes._run_cron_tracked({"id": "job-safe"})
    assert routes._is_cron_running("job-safe") == (False, 0.0)


def test_claim_timeout_stale_fire_claim_and_schedule_edit_and_oneshot_valueerror(monkeypatch):
    """Findings A3, A4, C3: stale fire_claim falls back, schedule edit preserves next_run_at,
    and expired one-shot ValueError retries clearing manual_run_* and falls back."""
    import api.routes as routes

    marker = "2026-12-11T10:00:00+00:00"
    stale_at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=600)).isoformat()

    # 1) Stale fire_claim + user schedule edit during wait: preserve user's next_run_at and fall back.
    calls = []
    updates = []
    edited_doc = {
        "id": "job-edit",
        "enabled": True,
        "state": "scheduled",
        "next_run_at": "2026-12-12T09:00:00+00:00",  # edited by user
        "manual_run_at": marker,
        "manual_run_restore_at": "2026-12-11T11:00:00+00:00",
        "fire_claim": {"at": stale_at, "by": "dead-gw"},
    }
    _install_trigger_fakes(
        monkeypatch,
        heartbeat_age=5.0,
        rows=[{"id": "old", "status": "completed"}],
        calls=calls,
        trigger_result={"id": "job-edit", "manual_run_at": marker, "next_run_at": marker},
        live_job=dict(edited_doc),
        on_update=lambda jid, p: updates.append(p) or dict(edited_doc, **p),
    )
    monkeypatch.setattr(routes, "_CRON_TRIGGER_POLL_INTERVAL_S", 0.005)
    monkeypatch.setattr(routes, "_CRON_TRIGGER_CLAIM_TIMEOUT_S", 0.015)
    monkeypatch.setattr(
        routes,
        "_run_cron_job_in_profile_subprocess",
        lambda job, home: calls.append(("subprocess", job["id"])) or (True, "out", "ok", None),
    )

    routes._mark_cron_running("job-edit")
    routes._run_cron_tracked({"id": "job-edit"})
    assert updates == [{"manual_run_at": None, "manual_run_restore_at": None, "manual_run_prompt": None}]
    assert ("subprocess", "job-edit") in calls

    # 2) Expired one-shot update_job raises ValueError on next_run_at=None: retry without next_run_at.
    calls2 = []
    updates2 = []
    oneshot_doc = {
        "id": "job-once",
        "enabled": True,
        "state": "scheduled",
        "next_run_at": marker,
        "manual_run_at": marker,
        "manual_run_restore_at": None,
    }

    def _reject_null_next_run(jid, payload):
        updates2.append(dict(payload))
        if "next_run_at" in payload and payload["next_run_at"] is None:
            raise ValueError("one-shot past grace")
        return dict(oneshot_doc, **payload)

    _install_trigger_fakes(
        monkeypatch,
        heartbeat_age=5.0,
        rows=[{"id": "old", "status": "completed"}],
        calls=calls2,
        trigger_result=dict(oneshot_doc),
        live_job=dict(oneshot_doc),
        on_update=_reject_null_next_run,
    )
    routes._mark_cron_running("job-once")
    routes._run_cron_tracked({"id": "job-once"})
    assert len(updates2) == 2 and "next_run_at" not in updates2[1]
    assert ("subprocess", "job-once") in calls


def test_defensive_parsing_null_id_and_resolve_error_cleanup(tmp_path, monkeypatch):
    """Findings A6, A7, B3+C6, B4."""
    import api.profiles as profiles
    import api.routes as routes

    # A7: explicit id=None returns False without touching cron.executions.
    assert routes._try_run_cron_via_trigger({"id": None, "enabled": True, "state": "scheduled"}, None) is False

    # A6 + B3/C6: _parse_cron_ts rejects bool/-inf and treats naive ISO as UTC.
    assert routes._parse_cron_ts(True) is None
    assert routes._parse_cron_ts(float("-inf")) is None
    naive_utc = "2026-12-11T10:00:00"
    aware_utc = "2026-12-11T10:00:00+00:00"
    assert routes._parse_cron_ts(naive_utc) == routes._parse_cron_ts(aware_utc)

    # A6: non-dict truthy return from live_inflight_execution does not raise AttributeError.
    live_home = tmp_path / "live"
    (live_home / "cron").mkdir(parents=True)
    monkeypatch.setattr(profiles, "lock_free_hermes_home_scope", lambda: _yield_val(live_home))
    cron_pkg = types.ModuleType("cron")
    cron_pkg.__path__ = []
    cron_executions = types.ModuleType("cron.executions")
    cron_executions.live_inflight_execution = lambda job_id: "not-a-dict"
    cron_jobs = types.ModuleType("cron.jobs")
    cron_jobs.get_ticker_heartbeat_age = lambda: None
    monkeypatch.setitem(sys.modules, "cron", cron_pkg)
    monkeypatch.setitem(sys.modules, "cron.executions", cron_executions)
    monkeypatch.setitem(sys.modules, "cron.jobs", cron_jobs)
    assert routes._cron_execution_running("job-bad-row") == (False, 0.0)

    # B4: Path.resolve() OSError inside _run_cron_tracked still clears _RUNNING_CRON_JOBS.
    _install_trigger_fakes(monkeypatch, heartbeat_age=None, rows=[], calls=[])
    orig_resolve = routes.Path.resolve

    def _boom_resolve(self, *a, **k):
        if self.name == "broken-home":
            raise OSError("symlink loop")
        return orig_resolve(self, *a, **k)

    monkeypatch.setattr(routes.Path, "resolve", _boom_resolve)
    routes._mark_cron_running("job-oserr")
    routes._run_cron_tracked(
        {"id": "job-oserr"},
        profile_home=tmp_path / "broken-home",
        execution_profile_home=tmp_path / "other-home",
    )
    assert routes._is_cron_running("job-oserr") == (False, 0.0)
