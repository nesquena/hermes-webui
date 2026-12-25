"""#6176 round 2 (review 2026-12-19T03:18:09Z): live has_active_runs on cache hits.

The cached session-list payload freezes ``has_active_runs`` at build time while
``_session_list_cache_overlay_runtime_rows`` recomputes each returned row's live
``is_streaming`` / ``cron_running`` / ``has_pending_user_message`` on every
response.  These tests pin the response contract:

  - the cached response reflects a run that stopped between two calls;
  - the cached response reflects a live pending session starting/stopping;
  - a live run in the same profile that is outside the returned rows still
    reports ``has_active_runs`` and is reported by ``has_other_active_runs``;
  - ``has_other_active_runs`` stays false when the only active run is a row in
    the returned ``sessions`` list.
"""

import io
import json
from types import SimpleNamespace
from urllib.parse import urlparse

import api.profiles as profiles
import api.routes as routes
import pytest


class _FakeHandler:
    def __init__(self):
        self.status = None
        self.headers = {}
        self.wfile = io.BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.headers[key] = value

    def end_headers(self):
        pass

    def json_body(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def _handle_sessions(url):
    handler = _FakeHandler()
    routes.handle_get(handler, urlparse(url))
    return handler


@pytest.fixture(autouse=True)
def _clean_state():
    routes._session_list_cache_clear()
    before = dict(routes.SESSIONS)
    yield
    routes._session_list_cache_clear()
    routes.SESSIONS.clear()
    routes.SESSIONS.update(before)


def _row(
    sid,
    *,
    cli=False,
    streaming=False,
    cron=False,
    pending=False,
    archived=False,
):
    return {
        "session_id": sid,
        "title": sid,
        "profile": "default",
        "archived": archived,
        "message_count": 2,
        "updated_at": 1000,
        "last_message_at": 1000,
        "source": "cli" if cli else "webui",
        "raw_source": "cli" if cli else "webui",
        "session_source": "cli" if cli else "webui",
        "source_tag": "cli" if cli else "webui",
        "is_streaming": streaming,
        "cron_running": cron,
        "has_pending_user_message": pending,
        "pending_user_message": "queued" if pending else None,
    }


def _live_session(*, profile="default", pending=None, stream_id=None):
    return SimpleNamespace(
        profile=profile,
        pending_user_message=pending,
        active_stream_id=stream_id,
        pending_started_at=None,
        updated_at=None,
        last_message_at=None,
    )


def _install_rows(monkeypatch, rows, builds):
    row_ids = {str(row["session_id"]) for row in rows if row.get("session_id")}

    def _all_sessions(diag=None):
        builds.append(1)
        return [dict(r) for r in rows]

    monkeypatch.setattr(routes, "all_sessions", _all_sessions)
    monkeypatch.setattr(
        routes, "_reconcile_stale_stream_state_for_session_rows", lambda _rows: False
    )
    monkeypatch.setattr(routes, "_enrich_sidebar_lineage_metadata", lambda _rows: None)
    monkeypatch.setattr(
        routes, "get_cli_sessions", lambda source_filter=None, all_profiles=False: []
    )
    monkeypatch.setattr(
        routes,
        "agent_session_rows_existing",
        lambda ids, profile=None: set(row_ids & {str(sid) for sid in ids}),
    )
    monkeypatch.setattr(routes, "load_settings", lambda: {"show_cli_sessions": True})
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "default")


@pytest.fixture(autouse=True)
def _clean_cron_jobs():
    before = dict(routes._RUNNING_CRON_JOBS)
    yield
    with routes._RUNNING_CRON_LOCK:
        routes._RUNNING_CRON_JOBS.clear()
        routes._RUNNING_CRON_JOBS.update(before)


def test_cached_response_clears_has_active_runs_when_the_run_stops(monkeypatch):
    builds = []
    rows = [_row("webui-1"), _row("cron_job1_20261220_120000")]
    _install_rows(monkeypatch, rows, builds)
    url = "http://example.com/api/sessions?sidebar_source=webui"

    with routes._RUNNING_CRON_LOCK:
        routes._RUNNING_CRON_JOBS["job1"] = 0.0
    first = _handle_sessions(url).json_body()
    assert first["has_active_runs"] is True
    assert len(builds) == 1

    with routes._RUNNING_CRON_LOCK:
        routes._RUNNING_CRON_JOBS.pop("job1", None)
    second = _handle_sessions(url).json_body()

    assert len(builds) == 1, "the second call must be served from the cached payload"
    assert second["has_active_runs"] is False


def test_cached_response_lights_has_active_runs_for_a_live_pending_session(monkeypatch):
    builds = []
    rows = [_row("webui-1")]
    _install_rows(monkeypatch, rows, builds)
    url = "http://example.com/api/sessions?sidebar_source=webui"

    first = _handle_sessions(url).json_body()
    assert first["has_active_runs"] is False

    routes.SESSIONS["webui-1"] = _live_session(pending="queued")
    second = _handle_sessions(url).json_body()
    assert len(builds) == 1
    assert second["has_active_runs"] is True
    assert second["has_other_active_runs"] is False

    routes.SESSIONS["webui-1"] = _live_session(pending=None)
    third = _handle_sessions(url).json_body()
    assert len(builds) == 1
    assert third["has_active_runs"] is False


def test_cached_response_has_active_runs_true_for_a_live_run_outside_returned_rows(
    monkeypatch,
):
    builds = []
    rows = [_row("webui-1"), _row("cli-1", cli=True)]
    _install_rows(monkeypatch, rows, builds)
    url = "http://example.com/api/sessions?sidebar_source=webui"

    first = _handle_sessions(url).json_body()
    assert [r["session_id"] for r in first["sessions"]] == ["webui-1"]
    assert first["has_active_runs"] is False

    routes.SESSIONS["cli-1"] = _live_session(pending="queued")
    second = _handle_sessions(url).json_body()

    assert len(builds) == 1
    assert [r["session_id"] for r in second["sessions"]] == ["webui-1"]
    assert second["has_active_runs"] is True
    assert second["has_other_active_runs"] is True


def test_has_other_active_runs_reports_only_activity_outside_returned_rows(monkeypatch):
    builds = []
    rows = [_row("webui-1")]
    _install_rows(monkeypatch, rows, builds)
    url = "http://example.com/api/sessions?sidebar_source=webui"

    routes.SESSIONS["webui-1"] = _live_session(pending="queued")
    body = _handle_sessions(url).json_body()

    assert [r["session_id"] for r in body["sessions"]] == ["webui-1"]
    assert body["has_active_runs"] is True
    assert body["has_other_active_runs"] is False
