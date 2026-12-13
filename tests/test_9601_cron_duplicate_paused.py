"""#9601: duplicating a cron job must create the copy PAUSED.

The Duplicate action in ``static/panels.js`` already submits
``enabled: false`` (``saveCronForm`` when ``_cronIsDuplicate`` is set), and the
page tells the user the copy starts paused. ``_handle_cron_create`` ignored
that field, so the Agent created an ACTIVE job: the duplicate could fire
before the user reviewed it.

The fix has two layers:

1. ``_handle_cron_create`` reads ``enabled`` from the body: explicit ``false``
   creates the job paused, an absent field keeps normal creation active.
2. When the installed Agent's ``create_job`` accepts ``paused`` it is used
   directly; otherwise the route falls back to ``pause_job(job["id"])``
   inside the same ``_cron_agent_jobs_lock()`` block that already wraps the
   create and the follow-up update, so no reader can observe (or run) an
   active copy in between.

These tests drive the real handler against a temporary cron store and read
``jobs.json`` back, so the paused state is asserted on the persisted record,
not on the request echo.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PANELS_JS = (REPO / "static" / "panels.js").read_text(encoding="utf-8")
I18N_JS = (REPO / "static" / "i18n.js").read_text(encoding="utf-8")

cron_jobs = pytest.importorskip("cron.jobs")  # needs the installed Agent


class _JSONHandler:
    def __init__(self):
        self.status = None
        self.headers = {}
        self.response_headers = []
        self.wfile = io.BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.response_headers.append((key, value))

    def end_headers(self):
        pass


def _payload(handler):
    return json.loads(handler.wfile.getvalue().decode("utf-8"))


def _function_body(name: str) -> str:
    marker = f"function {name}("
    start = PANELS_JS.find(marker)
    assert start != -1, f"{name} not found"
    paren = PANELS_JS.find("(", start)
    assert paren != -1, f"{name} params not found"
    depth = 0
    for idx in range(paren, len(PANELS_JS)):
        ch = PANELS_JS[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                brace = PANELS_JS.find("{", idx)
                break
    else:
        raise AssertionError(f"{name} params did not terminate")
    assert brace != -1, f"{name} body not found"
    depth = 0
    for idx in range(brace, len(PANELS_JS)):
        ch = PANELS_JS[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return PANELS_JS[brace + 1 : idx]
    raise AssertionError(f"{name} body did not terminate")


@pytest.fixture
def tmp_cron_dir(tmp_path, monkeypatch):
    """Point the real ``cron.jobs`` store at an isolated temp home."""
    home = (tmp_path / "home").resolve()
    cron_dir = home / "cron"
    (cron_dir / "output").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    for name, value in (
        ("HERMES_DIR", home),
        ("CRON_DIR", cron_dir),
        ("JOBS_FILE", cron_dir / "jobs.json"),
        ("OUTPUT_DIR", cron_dir / "output"),
    ):
        monkeypatch.setattr(cron_jobs, name, value)
    yield cron_dir


def _on_disk(cron_dir: Path) -> list[dict]:
    path = cron_dir / "jobs.json"
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8")).get("jobs", [])


def _create(body):
    import api.routes as routes

    handler = _JSONHandler()
    routes._handle_cron_create(handler, body)
    assert handler.status == 200, _payload(handler)
    return _payload(handler)["job"]


def test_duplicate_with_enabled_false_is_persisted_paused(tmp_cron_dir):
    """``enabled: false`` (the Duplicate request) must persist a paused job.

    ``toast_notifications`` is also set so the follow-up ``update_job`` write
    that carries ``post_create_updates`` runs: it must not reactivate the job.
    """
    job = _create(
        {
            "prompt": "ping",
            "schedule": "every 1h",
            "enabled": False,
            "toast_notifications": False,
        }
    )

    assert job["enabled"] is False
    on_disk = _on_disk(tmp_cron_dir)
    assert len(on_disk) == 1
    stored = on_disk[0]
    assert stored["enabled"] is False
    assert stored["state"] == "paused"
    # The follow-up update landed and did not touch the pause state.
    assert stored["toast_notifications"] is False


def test_create_without_enabled_stays_active(tmp_cron_dir):
    """Normal creation (body has no ``enabled`` field) must stay active."""
    job = _create({"prompt": "ping", "schedule": "every 1h"})

    assert job["enabled"] is True
    stored = _on_disk(tmp_cron_dir)[0]
    assert stored["enabled"] is True
    assert stored["state"] == "scheduled"


def test_falls_back_to_pause_job_when_create_job_lacks_paused(tmp_cron_dir, monkeypatch):
    """An Agent whose ``create_job`` has no ``paused`` parameter must still
    produce a paused copy: the route pauses it via ``pause_job`` in the same
    lock block.
    """
    real_create = cron_jobs.create_job
    real_pause = cron_jobs.pause_job
    calls = []

    # An explicit signature without ``paused`` and without ``**kwargs``, the
    # way an older Agent's create_job() looks. ``**kwargs`` would count as
    # accepting ``paused`` (the route probes the signature), so it would
    # exercise the create path instead of the pause_job fallback.
    def create_without_paused(prompt, schedule, name=None, deliver="local",
                              skills=None, model=None, provider=None):
        return real_create(
            prompt=prompt,
            schedule=schedule,
            name=name,
            deliver=deliver,
            skills=skills or [],
            model=model,
            provider=provider,
        )

    def pause_spy(job_id, reason=None):
        calls.append(job_id)
        return real_pause(job_id, reason)

    monkeypatch.setattr(cron_jobs, "create_job", create_without_paused)
    monkeypatch.setattr(cron_jobs, "pause_job", pause_spy)

    job = _create({"prompt": "ping", "schedule": "every 1h", "enabled": False})

    assert job["enabled"] is False
    stored = _on_disk(tmp_cron_dir)[0]
    assert stored["enabled"] is False
    assert stored["state"] == "paused"
    assert calls == [stored["id"]], "fallback must call pause_job for the new job"


def test_duplicate_toast_uses_paused_string_and_keeps_normal_create_toast():
    """The page asks for the paused copy, so the success toast must say so.

    A source-level check is used because panels.js has no unit-test harness for
    ``showToast``; the i18n key must exist for the toast to render.
    """
    body = _function_body("saveCronForm")
    assert "t(_cronIsDuplicate ? 'cron_duplicated' : 'cron_job_created')" in body
    assert "cron_duplicated:" in I18N_JS
    assert "'Job duplicated (paused)'" in I18N_JS
