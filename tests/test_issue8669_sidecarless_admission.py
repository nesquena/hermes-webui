"""#8669: a cold, sidecar-less Desktop/CLI session works across pin, draft, status and uploads.

Write routes materialize through ``_get_or_materialize_session`` (as rename/update/move do);
read-only routes (status, draft GET) answer from the state.db row and never write a sidecar.
Existing-sidecar sessions keep their previous path, and read-only/subagent, foreign-profile and
deleted-WebUI refusals are preserved.
"""

import io
import json
import sqlite3
from pathlib import Path
from urllib.parse import urlparse

import pytest

import api.routes as routes
import api.session_ops as session_ops
import api.upload as upload
from api.models import Session

SID = "desktop_cold_8669"
META = {"session_id": SID, "profile": "default", "source_tag": "desktop", "raw_source": "local"}


class _Handler:
    def __init__(self, command="GET"):
        self.command = command
        self.headers = {"Content-Type": "multipart/form-data; boundary=x", "Content-Length": "1"}
        self.rfile, self.wfile = io.BytesIO(b""), io.BytesIO()
        self.path, self.client_address = "/", ("127.0.0.1", 1)

    def send_response(self, status):
        self.status = status

    def send_header(self, *_):
        pass

    def end_headers(self):
        pass


def _no(name):
    def _fail(*_a, **_k):
        raise AssertionError(f"{name} must not run")
    return _fail


def _session(workspace="/workspace"):
    return Session(session_id=SID, title="From Desktop", workspace=workspace, model="m",
                   messages=[{"role": "user", "content": "hi"}], profile="default")


@pytest.fixture
def env(monkeypatch):
    out = {}
    monkeypatch.setattr(routes, "j", lambda _h, obj, status=200, **_k: out.update(body=obj, status=status) or True)
    monkeypatch.setattr(routes, "bad", lambda _h, msg, status=400, **_k: out.update(body={"error": msg}, status=status) or True)
    monkeypatch.setattr(upload, "j", lambda _h, obj, status=200, **_k: out.update(body=obj, status=status) or True)
    monkeypatch.setattr(routes, "_check_csrf", lambda _h: True)

    def _missing(sid, *_a, **_k):
        raise KeyError(sid)

    monkeypatch.setattr(routes, "get_session", _missing)
    monkeypatch.setattr(session_ops, "get_session", _no("sidecar get_session in session_status"))
    monkeypatch.setattr(upload, "get_session", _missing)
    monkeypatch.setattr(upload, "session_owner_readings_readonly", lambda *_a, **_k: [])
    monkeypatch.setattr(upload, "_get_active_profile_name", lambda: "default")
    monkeypatch.setattr(routes, "_lookup_cli_session_metadata", lambda sid, **_k: dict(META) if sid == SID else {})
    monkeypatch.setattr(routes, "_session_visible_to_active_profile", lambda profile, _h=None: profile in (None, "default"))
    synth_calls = []

    def _synth(sid, cli_meta=None):
        synth_calls.append(sid)
        return (_session(), "materialized") if cli_meta else (None, "no_foreign_state")

    monkeypatch.setattr(routes, "_claim_or_synthesize_cli_session", _synth)
    monkeypatch.setattr(Session, "save", _no("Session.save"))
    out["synth_calls"] = synth_calls
    return out


# ── read-only routes: status and draft GET ──────────────────────────────────

def _get(path, sid):
    # /api/session/draft GET is served from handle_post (it branches on handler.command).
    dispatch = routes.handle_post if path.endswith("draft") else routes.handle_get
    dispatch(_Handler("GET"), urlparse(f"{path}?session_id={sid}"))


@pytest.mark.parametrize("path", ["/api/session/status", "/api/session/draft"])
def test_read_only_routes_answer_a_cold_session_without_materializing(env, monkeypatch, path):
    monkeypatch.setattr(routes, "_get_or_materialize_session", _no("_get_or_materialize_session"))
    monkeypatch.setattr(routes, "_clear_stale_stream_state", _no("_clear_stale_stream_state"))
    _get(path, SID)
    assert env["status"] == 200, env
    if path.endswith("status"):
        assert env["body"]["session_id"] == SID and env["body"]["agent_running"] is False
        assert env["body"]["message_count"] == 1
    else:
        assert env["body"] == {"draft": {}}


@pytest.mark.parametrize("path", ["/api/session/status", "/api/session/draft"])
@pytest.mark.parametrize("case", ["other_profile", "was_webui", "unknown"])
def test_read_only_routes_keep_their_404s(env, monkeypatch, path, case):
    sid = SID
    if case == "other_profile":
        monkeypatch.setattr(routes, "_lookup_cli_session_metadata", lambda s, **_k: dict(META, profile="other"))
    elif case == "was_webui":
        monkeypatch.setattr(routes, "_claim_or_synthesize_cli_session", lambda s, cli_meta=None: (None, "was_webui"))
    else:
        sid = "nope_8669"
    _get(path, sid)
    assert env["status"] == 404
    if case == "other_profile":
        assert env["synth_calls"] == []


@pytest.mark.parametrize("path", ["/api/session/status", "/api/session/draft"])
def test_existing_mismatched_file_is_never_synthesized(env, monkeypatch, tmp_path, path):
    from api import models

    monkeypatch.setattr(models, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(models, "SESSIONS", models.SESSIONS.copy())
    monkeypatch.setattr(routes, "get_session", models.get_session)
    file = tmp_path / f"{SID}.json"
    body = dict(META, title="Desktop", messages=[{"role": "user", "content": "hi"}])
    file.write_text(json.dumps(body))
    if path.endswith("draft"):
        assert models.get_session(SID).session_id == SID
    body["messages"].append({"role": "assistant", "content": "A longer conversation"})
    replacement = json.dumps(dict(body, session_id="another_session"))
    file.write_text(replacement)
    _get(path, SID)
    assert env["status"] == 404
    assert env["synth_calls"] == []
    assert file.read_text() == replacement


def test_cleanup_keyerror_is_not_a_missing_sidecar(env, monkeypatch):
    def fail_cleanup(session):
        raise KeyError("cleanup")

    monkeypatch.setattr(routes, "get_session", lambda *a, **kw: _session())
    monkeypatch.setattr(routes, "_clear_stale_stream_state", fail_cleanup)
    _get("/api/session/status", SID)
    assert env["status"] == 404
    assert env["synth_calls"] == []


def test_status_with_a_sidecar_keeps_the_sidecar_path(env, monkeypatch):
    stored = _session()
    cleared = []
    monkeypatch.setattr(routes, "get_session", lambda sid, **_k: stored)
    monkeypatch.setattr(session_ops, "get_session", lambda sid: stored)
    monkeypatch.setattr(routes, "_clear_stale_stream_state", lambda s, **_k: cleared.append(s))
    routes.handle_get(_Handler(), urlparse(f"/api/session/status?session_id={SID}"))
    assert env["status"] == 200 and cleared == [stored] and env["synth_calls"] == []


# ── write routes: pin, draft POST ───────────────────────────────────────────

@pytest.mark.parametrize("path,body", [
    ("/api/session/pin", {"session_id": SID, "pinned": True}),
    ("/api/session/draft", {"session_id": SID, "text": "x"}),
])
@pytest.mark.parametrize("raised,status", [(PermissionError, 403), (KeyError, 404)])
def test_write_routes_materialize_a_cold_session_and_keep_refusals(env, monkeypatch, path, body, raised, status):
    calls = []

    def _materialize(sid, **_k):
        calls.append(sid)
        raise raised(sid)

    monkeypatch.setattr(routes, "_get_or_materialize_session", _materialize)
    monkeypatch.setattr(routes, "read_body", lambda _h: dict(body))
    routes.handle_post(_Handler("POST"), urlparse(path))
    assert calls == [SID] and env["status"] == status


@pytest.mark.parametrize("path", ["/api/session/pin", "/api/session/draft"])
def test_write_routes_with_a_sidecar_do_not_materialize(env, monkeypatch, path):
    stored = _session()
    calls = []
    monkeypatch.setattr(routes, "get_session", lambda sid, **_k: stored)
    monkeypatch.setattr(routes, "_ensure_full_session_before_mutation", lambda sid, s: s)
    monkeypatch.setattr(routes, "_get_or_materialize_session", lambda sid, **_k: calls.append(sid) or stored)
    monkeypatch.setattr(routes, "read_body", lambda _h: {"session_id": SID, "pinned": False, "text": "x"})
    monkeypatch.setattr(Session, "save", lambda self, *_a, **_k: None)
    try:
        routes.handle_post(_Handler("POST"), urlparse(path))
    except Exception:
        pass  # later stages are covered by their own suites; only the resolver is asserted here
    assert calls == []


def test_pin_still_refuses_a_subagent_before_resolving(env, monkeypatch):
    monkeypatch.setattr(routes, "_session_is_subagent_view_only", lambda sid: True)
    monkeypatch.setattr(routes, "_get_or_materialize_session", _no("_get_or_materialize_session"))
    monkeypatch.setattr(routes, "read_body", lambda _h: {"session_id": SID})
    routes.handle_post(_Handler("POST"), urlparse("/api/session/pin"))
    assert env["status"] == 400


# ── the three upload entry points ───────────────────────────────────────────

def _upload_env(monkeypatch, tmp_path, filename):
    monkeypatch.setattr(upload, "parse_multipart",
                        lambda *_a: ({"session_id": SID, "path": ""}, {"file": (filename, b"data")}))
    monkeypatch.setattr(upload, "_read_multipart_or_reject",
                        lambda _h: ({"session_id": SID, "path": ""}, {"file": (filename, b"data")}))
    monkeypatch.setattr(upload, "_session_attachment_dir", lambda *_a, **_k: tmp_path / "att")
    monkeypatch.setattr(upload, "resolve_trusted_workspace", lambda *_a, **_k: tmp_path)
    (tmp_path / "att").mkdir()


HANDLERS = ["handle_upload", "handle_upload_extract", "handle_workspace_upload"]


@pytest.mark.parametrize("name", HANDLERS)
def test_uploads_reach_a_cold_session_through_materialization(env, monkeypatch, tmp_path, name):
    _upload_env(monkeypatch, tmp_path, "note.txt")
    calls = []
    monkeypatch.setattr(routes, "_get_or_materialize_session", lambda sid, **_k: calls.append(sid) or _session(str(tmp_path)))
    monkeypatch.setattr(upload, "extract_archive", lambda *_a: {"files": []})
    getattr(upload, name)(_Handler("POST"))
    assert calls == [SID]
    assert env["status"] == 200, env


@pytest.mark.parametrize("name", HANDLERS)
@pytest.mark.parametrize("raised,status", [(PermissionError, 403), (KeyError, 404)])
def test_uploads_keep_read_only_and_missing_refusals(env, monkeypatch, tmp_path, name, raised, status):
    _upload_env(monkeypatch, tmp_path, "note.txt")

    def _materialize(sid, **_k):
        raise raised(sid)

    monkeypatch.setattr(routes, "_get_or_materialize_session", _materialize)
    monkeypatch.setattr(upload, "extract_archive", _no("extract_archive"))
    getattr(upload, name)(_Handler("POST"))
    assert env["status"] == status
    assert list((tmp_path / "att").iterdir()) == [] and not (tmp_path / "note.txt").exists()


@pytest.mark.parametrize("name", HANDLERS)
def test_uploads_refuse_a_cold_session_another_profile_owns(env, monkeypatch, tmp_path, name):
    _upload_env(monkeypatch, tmp_path, "note.txt")
    foreign = _session(str(tmp_path))
    foreign.profile = "other"
    monkeypatch.setattr(routes, "_get_or_materialize_session", lambda sid, **_k: foreign)
    monkeypatch.setattr(upload, "extract_archive", _no("extract_archive"))
    getattr(upload, name)(_Handler("POST"))
    assert env["status"] == 404


@pytest.mark.parametrize("name", HANDLERS)
def test_uploads_with_a_sidecar_do_not_materialize(env, monkeypatch, tmp_path, name):
    _upload_env(monkeypatch, tmp_path, "note.txt")
    monkeypatch.setattr(upload, "get_session", lambda sid: _session(str(tmp_path)))
    monkeypatch.setattr(routes, "_get_or_materialize_session", _no("_get_or_materialize_session"))
    monkeypatch.setattr(upload, "extract_archive", lambda *_a: {"files": []})
    getattr(upload, name)(_Handler("POST"))
    assert env["status"] == 200, env


def test_status_payload_is_json_serialisable(env):
    routes.handle_get(_Handler(), urlparse(f"/api/session/status?session_id={SID}"))
    json.dumps(env["body"])


def test_slow_import_preserves_another_requests_pin(env, monkeypatch):
    pinned = _session()
    pinned.pinned = True
    stored = {}

    def load(sid):
        return stored[sid]

    def read_messages(sid, **kwargs):
        # A faster request materializes and pins the same session during the read.
        stored[sid] = pinned
        return pinned.messages

    monkeypatch.setattr(routes, "get_session", load)
    monkeypatch.setattr(routes, "_is_subagent_child_session_id", lambda sid: False)
    monkeypatch.setattr(routes, "_resolve_cli_import_metadata", lambda sid: META)
    monkeypatch.setattr(routes, "get_cli_session_messages", read_messages)
    monkeypatch.setattr(routes, "import_cli_session", _no("import over the pinned sidecar"))
    assert routes._get_or_materialize_session(SID) is pinned
    assert pinned.pinned


def test_workspace_upload_materializes_recorded_cwd(env, monkeypatch, tmp_path):
    import api.models as models

    project = tmp_path / "project"
    project.mkdir()
    _upload_env(monkeypatch, tmp_path, "note.txt")
    monkeypatch.setattr(routes, "_is_subagent_child_session_id", lambda sid: False)
    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, model TEXT, "
                     "title TEXT, started_at REAL, message_count INTEGER, cwd TEXT)")
        conn.execute("INSERT INTO sessions VALUES (?, 'local', 'test', 'Imported', 1, 1, ?)",
                     (SID, str(project)))
        conn.execute("CREATE TABLE messages (session_id TEXT, role TEXT, timestamp REAL, content TEXT)")
        conn.execute("INSERT INTO messages VALUES (?, 'user', 1, 'test')", (SID,))
    monkeypatch.setattr(models, "get_last_workspace", lambda **kw: str(tmp_path))
    rows = models._load_cli_sessions_uncached(tmp_path, db, "default", include_claude_code=False)
    monkeypatch.setattr(routes, "_lookup_cli_session_metadata", lambda sid: next(
        row for row in rows if row["session_id"] == sid
    ))
    monkeypatch.setattr(routes, "get_cli_session_messages", lambda *a, **kw: _session().messages)
    monkeypatch.setattr(models, "_clear_webui_zero_message_orphan_tombstone", lambda sid: None)
    monkeypatch.setattr(models, "_clear_webui_deleted_session_tombstone", lambda sid: None)
    monkeypatch.setattr(models, "SESSIONS", models.SESSIONS.copy())
    monkeypatch.setattr(Session, "save", lambda self, **kw: None)
    monkeypatch.setattr(upload, "resolve_trusted_workspace", lambda path, **kw: Path(path))

    upload.handle_workspace_upload(_Handler("POST"))

    assert env["status"] == 200, env
    assert (project / "note.txt").read_bytes() == b"data"
    assert not (tmp_path / "note.txt").exists()
