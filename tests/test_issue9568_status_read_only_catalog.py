"""#9568 gate blocker: ``GET /api/session/status`` is read-only.

The state.db-only fallback resolved its CLI metadata through
``_lookup_cli_session_metadata()``. On a cold CLI-sessions cache that helper
falls back to ``get_cli_sessions()`` — the whole CLI/cron sidebar projection —
and projecting any cron row lazily calls
``ensure_cron_project(create=_profile_has_user_projects(profile))`` which
WRITES the durable projects catalog (``projects.json``) when the profile has a
user project. A read-only status poll therefore created a "Cron Jobs" project.

These tests exercise the production path (real state.db in the active profile
home, real projects catalog file, real ``routes.handle_get`` route, cold CLI
session cache — no stubs on the metadata lookup or the catalog write) and pin:

* the read-only contract: the poll never mutates ``projects.json``;
* the intended behaviour on the same path: the poll still resolves the
  state.db-only CLI session with its real fields;
* the unknown-id self-heal path stays 404 and still leaves the catalog alone.

On frozen master the two catalog-preservation assertions pass (the old route
404s without resolving metadata) while the behavioural resolution assertion
fails; on the unfixed PR head the resolution passes but the catalog is
mutated; after the repair every case passes.
"""
from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path
from urllib.parse import urlparse

import pytest

import api.models as models
import api.profiles as profiles
import api.routes as routes

SID = "local-" + "a" * 64
CRON_SID = "cron_deadbeef_1700000000"
USER_PROJECT = {
    "project_id": "userproj1234",
    "name": "User Project",
    "color": "#123456",
    "profile": "default",
}


class _FakeHandler:
    """Minimal request handler for the route (same shape as the #9568 spec)."""

    def __init__(self):
        self.status = None
        self.headers = {"Accept-Encoding": "identity"}
        self.wfile = io.BytesIO()
        self.path = "/api/session/status"
        self.command = "GET"
        self.client_address = ("127.0.0.1", 0)
        self.requestline = "GET /api/session/status HTTP/1.1"

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.headers[key] = value

    def end_headers(self):
        pass

    def json_body(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def _status(handler, sid=SID):
    handled = routes.handle_get(
        handler,
        urlparse(f"http://example.test/api/session/status?session_id={sid}"),
    )
    assert handled is not False, "route did not match /api/session/status"
    assert handler.status is not None
    return handler.status, handler.json_body()


def _seed_state_db(path: Path) -> None:
    """Real state.db with the target state.db-only CLI session + a cron row."""
    for stale in path.parent.glob("state.db*"):
        stale.unlink()
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT,
            session_source TEXT,
            title TEXT,
            model TEXT,
            cwd TEXT,
            started_at REAL,
            ended_at REAL,
            end_reason TEXT,
            parent_session_id TEXT,
            message_count INTEGER DEFAULT 0
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            role TEXT,
            content TEXT,
            timestamp REAL,
            active INTEGER DEFAULT 1
        );
        """
    )
    rows = [
        (SID, "cli", "CLI Session", "test-model", str(path.parent),
         1700000000.0, None, None, None, 3),
        (CRON_SID, "cron", "Cron job run", "test-model", str(path.parent),
         1700000100.0, 1700000200.0, "completed", None, 2),
    ]
    for row in rows:
        conn.execute(
            "INSERT INTO sessions (id, source, title, model, cwd, started_at, "
            "ended_at, end_reason, parent_session_id, message_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
    for i, (role, content) in enumerate(
        [("user", "hello"), ("assistant", "hi"), ("user", "again")]
    ):
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active) "
            "VALUES (?, ?, ?, ?, 1)",
            (SID, role, content, 1700000000.0 + i),
        )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp, active) "
        "VALUES (?, ?, ?, ?, 1)",
        (CRON_SID, "user", "cron prompt", 1700000100.0),
    )
    conn.commit()
    conn.close()


@pytest.fixture
def status_env(tmp_path, monkeypatch):
    """Real state.db + real projects catalog, cold CLI sessions cache."""
    home = Path(profiles.get_active_hermes_home())
    state_db = home / "state.db"
    _seed_state_db(state_db)

    projects_file = tmp_path / "projects.json"
    projects_file.write_text(
        json.dumps([USER_PROJECT], indent=2), encoding="utf-8"
    )
    monkeypatch.setattr(models, "PROJECTS_FILE", projects_file)
    monkeypatch.setattr(models, "_projects_migrated", True)
    # Cold CLI sessions snapshot: the lookup cannot answer from the cache.
    models.clear_cli_sessions_cache()
    try:
        yield {"projects_file": projects_file}
    finally:
        models.clear_cli_sessions_cache()


def test_status_poll_does_not_write_the_projects_catalog(status_env):
    """A read-only status poll leaves the durable projects catalog untouched.

    Frozen master: the poll 404s and never enumerates CLI sessions -> the
    catalog is unchanged. Unfixed PR head: the cold-cache metadata lookup runs
    get_cli_sessions(), whose cron-row projection calls ensure_cron_project()
    and appends the "Cron Jobs" project to projects.json.
    """
    projects_file = status_env["projects_file"]
    before = projects_file.read_text(encoding="utf-8")

    handler = _FakeHandler()
    _status(handler)

    after = projects_file.read_text(encoding="utf-8")
    assert after == before, (
        "read-only /api/session/status wrote to the durable projects catalog: "
        + after
    )


def test_status_poll_resolves_sidecarless_cli_session_without_catalog_write(
    status_env,
):
    """The intended fix is preserved on this production path (cold cache)."""
    projects_file = status_env["projects_file"]
    before = projects_file.read_text(encoding="utf-8")

    handler = _FakeHandler()
    status, payload = _status(handler)

    assert status == 200, payload
    assert payload["session_id"] == SID
    assert payload["title"] == "CLI Session"
    assert payload["model"] == "test-model"
    assert payload["profile"] == "default"
    assert payload["message_count"] == 3
    assert payload["agent_running"] is False
    assert payload["active_stream_id"] is None
    assert projects_file.read_text(encoding="utf-8") == before


def test_status_poll_unknown_sid_stays_404_without_catalog_write(status_env):
    """Unknown ids keep the 404 self-heal and still leave the catalog alone."""
    projects_file = status_env["projects_file"]
    before = projects_file.read_text(encoding="utf-8")

    handler = _FakeHandler()
    status, payload = _status(handler, sid="local-" + "f" * 64)

    assert status == 404, payload
    assert projects_file.read_text(encoding="utf-8") == before
