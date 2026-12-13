"""#9601: Cron -> Duplicate must store the copy paused.

``saveCronForm`` sends ``enabled: false`` for a duplicate (the page then shows
the generic "Job created" toast), but ``/api/crons/create`` ignored the flag
and stored an active job that ran on schedule.

These tests drive the real ``POST /api/crons/create`` route against the
installed Agent's ``cron.jobs`` store in a temp HERMES_HOME (synthetic
profiles; nothing is scheduled, run or delivered) and read the stored record
back. Older Agents are modelled by swapping in a ``create_job`` without the
``paused`` parameter (Agents before 39ed610f8c2f), by removing ``pause_job``
(Agents before df5c61b37c80, which stored a pause as ``enabled: False``) and
by disabling the per-thread store helpers (Agents before ``use_cron_store``,
v2026.7.7.2 and older).
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import logging
import threading
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import pytest

_collected_cron_jobs = pytest.importorskip("cron.jobs")  # needs the installed Agent

import api.profiles as profiles  # noqa: E402
import api.routes as routes  # noqa: E402

HOLD_MAX_S = 30.0

_HAS_PER_THREAD_HELPERS = callable(getattr(_collected_cron_jobs, "use_cron_store", None)) and callable(
    getattr(__import__("hermes_constants"), "set_hermes_home_override", None)
)
requires_per_thread_helpers = pytest.mark.skipif(
    not _HAS_PER_THREAD_HELPERS,
    reason="installed Agent predates cron.jobs.use_cron_store/set_hermes_home_override",
)
requires_paused_create = pytest.mark.skipif(
    "paused" not in __import__("inspect").signature(_collected_cron_jobs.create_job).parameters,
    reason="installed Agent's create_job() predates paused= (39ed610f8c2f)",
)


def _cron_jobs():
    """The live ``cron.jobs`` module, resolved at use time like the product does."""
    return importlib.import_module("cron.jobs")


def _write_profile(home: Path, label: str) -> None:
    cron_dir = home / "cron"
    (cron_dir / "output").mkdir(parents=True, exist_ok=True)
    if label != "default":
        # Named homes need an identity marker to count as live profiles.
        (home / "config.yaml").write_text(f"model: {label}-model\n", encoding="utf-8")
    (cron_dir / "jobs.json").write_text(json.dumps({"jobs": []}), encoding="utf-8")


def _jobs_on_disk(home: Path) -> list[dict]:
    return json.loads((home / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"]


def _job_on_disk(home: Path, job_id: str) -> dict:
    matches = [job for job in _jobs_on_disk(home) if job["id"] == job_id]
    assert len(matches) == 1, (job_id, _jobs_on_disk(home))
    return matches[0]


class _Handler:
    def __init__(self, body=None, path="/"):
        raw = json.dumps(body or {}).encode("utf-8")
        self.status = None
        self.response_headers = {}
        self.headers = {"Content-Length": str(len(raw)), "Content-Type": "application/json"}
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.command = "POST" if body is not None else "GET"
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


@pytest.fixture
def world(tmp_path, monkeypatch):
    base = (tmp_path / "base").resolve()
    alpha = base / "profiles" / "alpha"
    beta = base / "profiles" / "beta"
    for home, label in ((base, "default"), (alpha, "alpha"), (beta, "beta")):
        _write_profile(home, label)
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", base)
    monkeypatch.setattr(profiles, "_is_isolated_profile_mode", lambda: False)
    monkeypatch.setattr(routes, "_is_isolated_profile_mode", lambda: False)
    rows = [{"name": "default", "visible": True}, {"name": "alpha", "visible": True}, {"name": "beta", "visible": True}]
    monkeypatch.setattr(profiles, "list_profiles_api", lambda: [dict(r) for r in rows])
    monkeypatch.setattr(routes, "list_profiles_api", lambda: [dict(r) for r in rows])
    monkeypatch.setattr(profiles, "publish_session_list_changed", lambda *a, **k: None)
    monkeypatch.setattr(routes, "_latest_cron_session_info_for_jobs", lambda *a, **k: {})
    # Selected-profile provider/model snapshot repair needs a real provider config.
    monkeypatch.setattr(routes, "_selected_profile_snapshot_updates", lambda *a, **k: {})
    monkeypatch.setenv("HERMES_HOME", str(base))
    cron_jobs = _cron_jobs()
    for name, value in (
        ("HERMES_DIR", base),
        ("CRON_DIR", base / "cron"),
        ("JOBS_FILE", base / "cron" / "jobs.json"),
        ("OUTPUT_DIR", base / "cron" / "output"),
    ):
        monkeypatch.setattr(cron_jobs, name, value)
    try:
        import cron.scheduler as cron_scheduler
    except Exception:  # pragma: no cover - Agent without scheduler
        cron_scheduler = None
    if cron_scheduler is not None:
        monkeypatch.setattr(cron_scheduler, "_hermes_home", base, raising=False)
    assert not profiles._cron_env_lock.locked(), "cron env lock leaked from an earlier test"
    return {"base": base, "alpha": alpha, "beta": beta}


def _request(method, path, profile, body=None, deadline=HOLD_MAX_S):
    """Dispatch one request on a fresh server-like thread."""
    out = {}

    def run():
        profiles.set_request_profile(profile)
        try:
            handler = _Handler(body=body if method == "POST" else None, path=path)
            parsed = urlparse(path)
            if method == "GET":
                routes.handle_get(handler, parsed)
            else:
                routes.handle_post(handler, parsed)
            out["status"] = handler.status
            out["payload"] = handler.payload()
        except BaseException as exc:  # pragma: no cover - surfaced below
            out["error"] = exc
        finally:
            profiles.clear_request_profile()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(deadline)
    return t, out


def _finish(t, out):
    t.join(HOLD_MAX_S)
    assert not t.is_alive(), "request thread hung"
    if "error" in out:
        raise out["error"]
    return out


def _create(**extra):
    """POST /api/crons/create as the "beta" profile; *extra* goes into the body."""
    body = {"prompt": "fixture-only prompt", "schedule": "every 1h", "name": "dup-9601", "deliver": "local"}
    body.update(extra)
    out = _finish(*_request("POST", "/api/crons/create", "beta", body=body))
    return out["status"], out["payload"]


def _install_create_job_without_paused(monkeypatch):
    """Model an Agent before 39ed610f8c2f: ``create_job()`` has no ``paused``
    parameter and always stores an active job (the real store does the work)."""
    live = _cron_jobs()
    real_create = live.create_job
    calls = []

    def create_job(prompt, schedule, name=None, deliver=None, skills=None, model=None, provider=None):
        calls.append({"prompt": prompt, "schedule": schedule, "name": name})
        return real_create(
            prompt=prompt, schedule=schedule, name=name, deliver=deliver,
            skills=skills, model=model, provider=provider,
        )

    monkeypatch.setattr(live, "create_job", create_job)
    return calls


def _assert_paused(job):
    assert job["enabled"] is False, job
    assert job["state"] == "paused", job
    assert job.get("paused_at"), job


def _due_ids(home: Path) -> set[str]:
    with profiles.cron_store_scope_for_home(home):
        return {job["id"] for job in _cron_jobs().get_due_jobs()}


def _rewind_next_run(home: Path, job_ids, seconds=30):
    """Put every given job's slot in the recent past (a missed tick)."""
    past = (datetime.now().astimezone() - timedelta(seconds=seconds)).isoformat()
    path = home / "cron" / "jobs.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for job in data["jobs"]:
        if job["id"] in job_ids:
            job["next_run_at"] = past
    path.write_text(json.dumps(data), encoding="utf-8")


@requires_paused_create
@pytest.mark.parametrize("duplicate", [True, False])
def test_script_job_duplicate_starts_paused_but_plain_create_runs(world, duplicate):
    workdir = world["beta"] / "project"
    workdir.mkdir()
    fields = {"no_agent": True, "script": "backup.sh", "prompt": "", "workdir": str(workdir)}
    if duplicate:
        fields["enabled"] = False
    status, payload = _create(**fields)
    assert status == 200, payload
    assert _jobs_on_disk(world["base"]) == []
    assert _jobs_on_disk(world["alpha"]) == []
    for job in (payload["job"], _job_on_disk(world["beta"], payload["job"]["id"])):
        assert job["no_agent"] is True
        assert job["script"] == "backup.sh"
        assert job["workdir"] == str(workdir)
        if duplicate:
            _assert_paused(job)
        else:
            assert job["enabled"] is True
            assert job["state"] == "scheduled"


@requires_paused_create
def test_enabled_false_creates_a_paused_job_that_is_never_due(world, monkeypatch):
    live = _cron_jobs()
    real_create, real_pause = live.create_job, live.pause_job
    create_kwargs, pause_calls = [], []
    monkeypatch.setattr(live, "create_job", lambda **kw: create_kwargs.append(kw) or real_create(**kw))
    monkeypatch.setattr(live, "pause_job", lambda *a, **k: pause_calls.append(a) or real_pause(*a, **k))

    status, payload = _create(enabled=False)
    assert status == 200, payload
    _assert_paused(payload["job"])
    stored = _job_on_disk(world["beta"], payload["job"]["id"])
    _assert_paused(stored)
    # Paused in the creating write: no first trigger was ever stored.
    assert stored["next_run_at"] is None, stored
    assert create_kwargs[0].get("paused") is True, create_kwargs
    assert pause_calls == [], "installed Agent takes paused= directly; no second write"

    # Even with a missed slot on file, the scheduler never picks it up; an
    # ordinary create in the same store is due under the same conditions.
    status, control = _create(name="control-9601")
    assert status == 200 and control["job"]["enabled"] is True, control
    _rewind_next_run(world["beta"], {payload["job"]["id"], control["job"]["id"]})
    due = _due_ids(world["beta"])
    assert control["job"]["id"] in due, due
    assert payload["job"]["id"] not in due, due
    _assert_paused(_job_on_disk(world["beta"], payload["job"]["id"]))


@pytest.mark.parametrize(
    "enabled",
    ["missing", True, None, 0, "", "false"],
    ids=["enabled_missing", "enabled_true", "enabled_null", "enabled_zero", "enabled_empty", "enabled_string_false"],
)
def test_plain_create_stays_active(world, monkeypatch, enabled):
    """Only a JSON ``false`` creates a paused job; falsy look-alikes do not."""
    live = _cron_jobs()
    real_create = live.create_job
    create_kwargs = []
    monkeypatch.setattr(live, "create_job", lambda **kw: create_kwargs.append(kw) or real_create(**kw))

    extra = {} if enabled == "missing" else {"enabled": enabled}
    status, payload = _create(**extra)
    assert status == 200, payload
    stored = _job_on_disk(world["beta"], payload["job"]["id"])
    for job in (payload["job"], stored):
        assert job["enabled"] is True, job
        assert job["state"] == "scheduled", job
        assert job["next_run_at"], job
    assert "paused" not in create_kwargs[0], create_kwargs


@requires_per_thread_helpers
def test_older_agent_pauses_inside_the_jobs_lock_so_list_never_sees_it_active(world, monkeypatch):
    """Agent before 39ed610f8c2f: create_job() stores an active job, so Create
    must pause it before releasing the Agent jobs lock that lock-free List/Run
    take around their reads (#7295)."""
    create_calls = _install_create_job_without_paused(monkeypatch)
    live = _cron_jobs()
    real_pause = live.pause_job
    in_pause, release = threading.Event(), threading.Event()
    observed = {}

    def pause_job(job_id, *args, **kwargs):
        observed["id"] = job_id
        observed["lock_depth"] = getattr(live._jobs_lock_state, "depth", 0)
        in_pause.set()
        release.wait(HOLD_MAX_S)
        return real_pause(job_id, *args, **kwargs)

    monkeypatch.setattr(live, "pause_job", pause_job)
    body = {"prompt": "fixture-only prompt", "schedule": "every 1h", "name": "dup-9601", "enabled": False}
    create_t, create_out = _request("POST", "/api/crons/create", "beta", body=body, deadline=0)
    try:
        assert in_pause.wait(10), "Create never paused the job an older create_job() stored active"
        # The active intermediate record really is on disk: List must not see it.
        assert _job_on_disk(world["beta"], observed["id"])["enabled"] is True
        list_t, list_out = _request("GET", "/api/crons", "beta", deadline=0.3)
    finally:
        release.set()
    _finish(create_t, create_out)
    _finish(list_t, list_out)
    assert observed["lock_depth"] > 0, "fallback pause ran outside the Agent jobs lock"
    assert create_calls, "older-Agent create_job was not used"
    assert create_out["status"] == 200, create_out
    _assert_paused(create_out["payload"]["job"])
    listed = [job for job in list_out["payload"]["jobs"] if job["id"] == observed["id"]]
    assert [job["enabled"] for job in listed] == [False], listed
    assert listed[0]["state"] == "paused", listed
    _assert_paused(_job_on_disk(world["beta"], observed["id"]))


def test_agent_without_pause_job_pauses_through_update_job(world, monkeypatch):
    """Agents before df5c61b37c80 have neither paused= nor pause_job(); a
    paused job there is ``enabled: False`` (their due scan skips it)."""
    _install_create_job_without_paused(monkeypatch)
    monkeypatch.delattr(_cron_jobs(), "pause_job")

    status, payload = _create(enabled=False)
    assert status == 200, payload
    _assert_paused(payload["job"])
    _assert_paused(_job_on_disk(world["beta"], payload["job"]["id"]))


def test_create_job_swallowing_paused_still_stores_a_paused_job(world, monkeypatch):
    """``**kwargs`` passes the signature probe; trust the stored record, not it."""
    live = _cron_jobs()
    real_create = live.create_job

    def create_job(**kwargs):
        kwargs.pop("paused", None)
        return real_create(**kwargs)

    monkeypatch.setattr(live, "create_job", create_job)
    status, payload = _create(enabled=False)
    assert status == 200, payload
    _assert_paused(payload["job"])
    _assert_paused(_job_on_disk(world["beta"], payload["job"]["id"]))


@pytest.mark.parametrize("agent", ["installed", "create_job_without_paused"])
def test_profile_and_notification_updates_apply_to_a_paused_duplicate(world, monkeypatch, agent):
    if agent == "installed" and "paused" not in __import__("inspect").signature(_cron_jobs().create_job).parameters:
        pytest.skip("installed Agent's create_job() predates paused=")
    if agent == "create_job_without_paused":
        _install_create_job_without_paused(monkeypatch)

    status, payload = _create(
        enabled=False, profile="alpha", toast_notifications=False, badge_notifications=False,
    )
    assert status == 200, payload
    stored = _job_on_disk(world["beta"], payload["job"]["id"])
    for job in (payload["job"], stored):
        _assert_paused(job)
        assert job["profile"] == "alpha", job
        assert job["toast_notifications"] is False, job
        assert job["badge_notifications"] is False, job
    assert _jobs_on_disk(world["alpha"]) == [], "the job belongs to the requesting profile's store"


@pytest.mark.parametrize("failure", ["raises", "returns_none", "returns_active"])
def test_failed_fallback_pause_saves_no_active_duplicate(world, monkeypatch, failure):
    _install_create_job_without_paused(monkeypatch)

    def pause_job(job_id, *args, **kwargs):
        if failure == "raises":
            raise ValueError("synthetic pause failure")
        if failure == "returns_active":
            # A record that came back still enabled is not a pause.
            return {"id": job_id, "enabled": True}
        return None

    monkeypatch.setattr(_cron_jobs(), "pause_job", pause_job)
    status, payload = _create(enabled=False)
    assert status == 400, payload
    assert payload.get("error"), payload
    assert "created but could not be paused" not in payload["error"], payload
    assert _jobs_on_disk(world["beta"]) == [], "a duplicate that could not be paused must not be saved"


@pytest.mark.parametrize("removal", ["raises", "returns_false"])
def test_failed_pause_and_failed_removal_reports_the_active_copy(world, monkeypatch, caplog, removal):
    """If the copy can be neither paused nor removed, an active copy exists:
    log it as an error and tell the user to pause or delete it, never that it
    was not saved."""
    _install_create_job_without_paused(monkeypatch)
    live = _cron_jobs()

    def pause_job(job_id, *args, **kwargs):
        raise ValueError("synthetic pause failure")

    def remove_job(job_id):
        if removal == "raises":
            raise OSError(28, "synthetic disk full")
        return False

    monkeypatch.setattr(live, "pause_job", pause_job)
    monkeypatch.setattr(live, "remove_job", remove_job)

    with caplog.at_level(logging.WARNING, logger=routes.logger.name):
        status, payload = _create(enabled=False)
    assert status == 400, payload
    message = payload.get("error") or ""
    assert "created but could not be paused" in message, payload
    assert "pause or delete it" in message, payload
    assert "not saved" not in message, payload
    [stored] = _jobs_on_disk(world["beta"])
    assert stored["enabled"] is True, "the copy the message describes really is active"
    errors = [r.getMessage() for r in caplog.records if r.name == routes.logger.name and r.levelno == logging.ERROR]
    assert errors == [f"cron job {stored['id']} was created active and could not be paused or removed"], errors


def test_record_dropped_by_another_writer_retains_cleanup_guidance(world, monkeypatch, caplog):
    """Without a cross-process jobs lock another writer can drop the record
    before the fallback pause. ``pause_job()`` then finds nothing and the real
    ``remove_job()`` returns False because there is nothing left to remove.
    The copy is currently absent, but another stale writer can restore it.
    Keep cleanup guidance without claiming the active copy exists or logging
    a false ERROR."""
    _install_create_job_without_paused(monkeypatch)
    live = _cron_jobs()
    real_remove = live.remove_job

    def pause_job(job_id, *args, **kwargs):
        assert real_remove(job_id) is True  # the other writer's save drops the record
        return None

    monkeypatch.setattr(live, "pause_job", pause_job)
    with caplog.at_level(logging.WARNING, logger=routes.logger.name):
        status, payload = _create(enabled=False)
    assert status == 400, payload
    message = payload.get("error") or ""
    assert "refresh the task list and pause or delete the copy if it appears" in message, payload
    assert "created but could not be paused" not in message, payload
    assert _jobs_on_disk(world["beta"]) == []
    errors = [r.getMessage() for r in caplog.records if r.name == routes.logger.name and r.levelno == logging.ERROR]
    assert errors == [], errors


def test_unreadable_record_after_a_failed_removal_still_reports_the_active_copy(world, monkeypatch):
    """The record check fails closed: if ``get_job()`` raises, the copy is
    assumed to exist and the user is told to pause or delete it."""
    _install_create_job_without_paused(monkeypatch)
    live = _cron_jobs()

    def pause_job(job_id, *args, **kwargs):
        raise ValueError("synthetic pause failure")

    def get_job(job_id):
        raise OSError(5, "synthetic read failure")

    monkeypatch.setattr(live, "pause_job", pause_job)
    monkeypatch.setattr(live, "remove_job", lambda job_id: False)
    monkeypatch.setattr(live, "get_job", get_job)
    status, payload = _create(enabled=False)
    assert status == 400, payload
    assert "created but could not be paused" in (payload.get("error") or ""), payload
    [stored] = _jobs_on_disk(world["beta"])
    assert stored["enabled"] is True


@pytest.mark.parametrize("removal", ["works", "fails"])
def test_interrupt_during_the_fallback_pause_is_never_rewrapped(world, monkeypatch, removal):
    """A BaseException (here KeyboardInterrupt) from the pause propagates as
    itself, whether or not the cleanup removal works; it is never turned into
    the RuntimeError message an ordinary failure gets."""
    _install_create_job_without_paused(monkeypatch)
    live = _cron_jobs()

    def pause_job(job_id, *args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(live, "pause_job", pause_job)
    if removal == "fails":
        monkeypatch.setattr(live, "remove_job", lambda job_id: False)
    with pytest.raises(KeyboardInterrupt):
        _create(enabled=False)
    stored = _jobs_on_disk(world["beta"])
    if removal == "works":
        assert stored == []
    else:
        assert [job["enabled"] for job in stored] == [True]


def test_only_a_paused_create_takes_the_paused_create_jobs_lock(world, monkeypatch):
    """An ordinary Create keeps master's ``_cron_agent_jobs_lock()``; only a
    Create that stores its job paused takes ``_cron_create_paused_jobs_lock()``."""
    real_lock = routes._cron_create_paused_jobs_lock
    calls = []

    def recording_lock():
        calls.append(1)
        return real_lock()

    monkeypatch.setattr(routes, "_cron_create_paused_jobs_lock", recording_lock)
    status, payload = _create()
    assert status == 200, payload
    assert calls == [], "an active create took the paused-create jobs lock"
    status, payload = _create(enabled=False)
    assert status == 200, payload
    assert calls == [1]


@pytest.mark.parametrize("agent", ["installed", "create_job_without_paused", "no_pause_job"])
def test_paused_reason_is_the_same_on_every_create_path(world, monkeypatch, agent):
    if agent == "installed" and "paused_reason" not in __import__("inspect").signature(_cron_jobs().create_job).parameters:
        pytest.skip("installed Agent's create_job() predates paused_reason=")
    if agent != "installed":
        _install_create_job_without_paused(monkeypatch)
    if agent == "no_pause_job":
        monkeypatch.delattr(_cron_jobs(), "pause_job")

    status, payload = _create(enabled=False)
    assert status == 200, payload
    stored = _job_on_disk(world["beta"], payload["job"]["id"])
    _assert_paused(stored)
    assert stored["paused_reason"] == "Created paused from the WebUI", stored


def _without_cron_store_helpers(monkeypatch):
    """Model an Agent before ``use_cron_store`` (v2026.7.7.2 and older), where
    ``_cron_agent_jobs_lock()`` is a no-op and Create relies on the env lock."""
    monkeypatch.setattr(profiles, "_cron_store_scope_helpers", lambda: None)
    assert isinstance(routes._cron_agent_jobs_lock(), contextlib.nullcontext)


def _lock_depth(live) -> int:
    return getattr(getattr(live, "_jobs_lock_state", None), "depth", 0)


def test_agent_without_cron_store_holds_its_reentrant_jobs_lock_across_create_and_pause(world, monkeypatch):
    """v2026.6.19 to v2026.7.7.2: the gateway's due scan takes the Agent's
    ``_jobs_lock()`` (RLock + flock) but not the WebUI's env lock, so Create
    holds that re-entrant lock across create and pause. A reader that takes it
    waits and then sees the paused record, never the active one."""
    _without_cron_store_helpers(monkeypatch)
    _install_create_job_without_paused(monkeypatch)
    live = _cron_jobs()
    if not (callable(getattr(live, "_jobs_lock", None)) and profiles._agent_jobs_lock_is_reentrant(live)):
        pytest.skip("Agent jobs lock is not re-entrant; covered by the plain-lock test")
    real_pause = live.pause_job
    seen = {}
    read_done = threading.Event()

    def gateway_scan():
        with live._jobs_lock():
            seen["enabled_seen"] = _job_on_disk(world["beta"], seen["id"])["enabled"]
        read_done.set()

    def pause_job(job_id, reason=None):
        seen["id"] = job_id
        seen["lock_depth"] = _lock_depth(live)
        reader = threading.Thread(target=gateway_scan, daemon=True)
        reader.start()
        seen["read_during_pause"] = read_done.wait(0.5)
        return real_pause(job_id, reason=reason)

    monkeypatch.setattr(live, "pause_job", pause_job)
    status, payload = _create(enabled=False)
    assert read_done.wait(10), "the reader never got the jobs lock after Create"
    assert status == 200, payload
    assert seen["read_during_pause"] is False, "a jobs-lock reader read the record between create and pause"
    assert seen["enabled_seen"] is False, seen
    assert seen["lock_depth"] > 0, "the fallback pause ran outside the Agent jobs lock"
    _assert_paused(_job_on_disk(world["beta"], payload["job"]["id"]))


def test_agent_with_a_plain_jobs_lock_gets_no_outer_hold(world, monkeypatch):
    """A jobs lock not proven re-entrant (e5b4cf7bea28: ``_jobs_lock()`` over a
    plain ``threading.Lock``) gets no outer hold: ``create_job()`` takes it
    again and would deadlock. Create then keeps the documented few-millisecond
    window, as on Agents before v2026.6.19, which have no cross-process jobs
    lock to hold at all."""
    _without_cron_store_helpers(monkeypatch)
    monkeypatch.setattr(profiles, "_agent_jobs_lock_is_reentrant", lambda _mod: False)
    _install_create_job_without_paused(monkeypatch)
    live = _cron_jobs()
    real_pause = live.pause_job
    observed = {}

    def pause_job(job_id, reason=None):
        observed["lock_depth"] = _lock_depth(live)
        return real_pause(job_id, reason=reason)

    monkeypatch.setattr(live, "pause_job", pause_job)
    status, payload = _create(enabled=False)
    assert status == 200, payload
    assert observed["lock_depth"] == 0, "Create held a jobs lock that is not proven re-entrant"
    _assert_paused(_job_on_disk(world["beta"], payload["job"]["id"]))
