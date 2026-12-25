"""Old-segment aliases for an already imported messaging reset tip (#9102 review, 2nd round).

#9102 marks a compressed reset-successor tip ``relationship_type='reset_successor'``
so the sidebar stops drawing "Forked from ...". That marker also disables the
``parent_session_id`` redirect in ``_resolveSessionIdFromSidebarLineage``: an old
``/session/<segment>`` link stops resolving to the imported tip.

The first round restored the alias only for tips that are not external, so a
**messaging** tip kept refusing: a Gateway DM stays ``session_source='messaging'``
after ``POST /api/session/import_cli`` succeeds, and ``_isExternalSession`` keeps
answering True. The maintainer's status reply at ``f262e1121`` names exactly this:

  "Preserve old-segment aliases for already imported messaging tips. The
   external-source predicate remains true after successful import."

These tests drive the production path end to end, not a hand-written row:

* a real ``state.db`` (Telegram reset + compression chain, a WebUI control chain,
  a CLI control chain, an uncompressed reset successor);
* the real ``routes._handle_session_import_cli`` handler for the successful import;
* the real ``routes._build_session_list_cache_payload`` for both sidebar tabs,
  before and after that import;
* the real resolver, extracted from ``static/sessions.js``, fed the actual payload.

The pair (before, after) is the discriminating evidence: same fixture, same
payload builder, same resolver -- only the successful import differs.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.js_source_extract import extract_function

REPO = Path(__file__).resolve().parent.parent
SESSIONS_JS = REPO / "static" / "sessions.js"
NODE = shutil.which("node")

_RESOLVER_DEPS = (
    "_sessionTimestampMs",
    "_isChildSession",
    "_isResetSuccessor",
    "_sessionLineageKey",
    "_sessionLineageContainsSession",
    "_authoritativeLineageTipId",
    "_sidebarLineageKeyForRow",
    "_collapseSessionLineageForSidebar",
    "_resolveSessionIdFromSidebarLineage",
    "_isMessagingSession",
    "_isWebUiSourceSession",
    "_isExternalSession",
)

_PROBE = r'''
import io, json, sqlite3, sys

from api import models, routes

db = sqlite3.connect(sys.argv[1])
db.executescript("""
CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, title TEXT, model TEXT, started_at REAL,
  ended_at REAL, end_reason TEXT, message_count INTEGER, parent_session_id TEXT, model_config TEXT,
  session_source TEXT);
CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, timestamp REAL);
""")
clock = [1800000000.0]


def add(sid, source, parent=None, cfg=None):
    clock[0] += 10
    started = clock[0]
    for role in ("user", "assistant"):
        db.execute("INSERT INTO messages(session_id, role, content, timestamp) VALUES (?,?,?,?)",
                   (sid, role, "x", clock[0]))
    db.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (sid, source, "Title " + sid, "m", started, clock[0], None, 2, parent,
         json.dumps(cfg or {}), None),
    )


# Telegram DM: original -> reset (+_reset_from) -> compressed -> compressed tip.
add("tg-original", "telegram")
add("tg-reset", "telegram", parent="tg-original", cfg={"_reset_from": "tg-original"})
add("tg-b2", "telegram", parent="tg-reset")
db.execute("UPDATE sessions SET end_reason='compression' WHERE id='tg-reset'")
add("tg-b3", "telegram", parent="tg-b2")
db.execute("UPDATE sessions SET end_reason='compression' WHERE id='tg-b2'")
# An uncompressed messaging reset successor: never aliases its parent.
add("tg-direct", "telegram", parent="tg-original", cfg={"_reset_from": "tg-original"})
# WebUI control chain: ordinary compression keeps aliasing.
add("webui-original", "webui")
add("webui-tip", "webui", parent="webui-original")
db.execute("UPDATE sessions SET end_reason='compression' WHERE id='webui-original'")
# CLI control chain: a projection tip that is never imported stays refused.
add("cli-original", "cli")
add("cli-reset", "cli", parent="cli-original", cfg={"_reset_from": "cli-original"})
add("cli-b2", "cli", parent="cli-reset")
db.execute("UPDATE sessions SET end_reason='compression' WHERE id='cli-reset'")
add("cli-b3", "cli", parent="cli-b2")
db.execute("UPDATE sessions SET end_reason='compression' WHERE id='cli-b2'")
db.commit()


class Handler:
    """Minimal handler so the real import route runs and reports its status code."""

    def __init__(self, path, body):
        raw = json.dumps(body).encode()
        self.rfile, self.wfile = io.BytesIO(raw), io.BytesIO()
        self.headers = {"Content-Length": str(len(raw))}
        self.path, self.command, self.client_address, self.code = path, "POST", ("127.0.0.1", 9), None

    def send_response(self, code):
        self.code = code

    def send_header(self, *args):
        pass

    def end_headers(self):
        pass


def payloads():
    models.clear_cli_sessions_cache()
    out = {}
    for group in ("webui", "cli"):
        out[group] = [
            {k: v for k, v in row.items() if k != "messages"}
            for row in routes._build_session_list_cache_payload(
                active_profile="default",
                all_profiles=False,
                show_cli_sessions=True,
                show_previous_messaging_sessions=True,
                show_cron_sessions=False,
                show_claude_code_sessions=False,
                sidebar_source=group,
            )["sessions"]
        ]
    return out


before = payloads()
handler = Handler("/api/session/import_cli", {"session_id": "tg-b3"})
routes._handle_session_import_cli(handler, {"session_id": "tg-b3"})
after = payloads()

# The list response is served from a bounded cache whose projection keeps only
# the canonical sidebar fields: a marker the cache drops never reaches the browser.
from api import route_session_list_cache as rslc  # noqa: E402

bounded = {}
for phase, groups in (("before_bounded", before), ("after_bounded", after)):
    bounded[phase] = {
        group: rslc._session_list_cache_bounded_payload({"sessions": rows})["sessions"]
        for group, rows in groups.items()
    }

print(json.dumps({
    "import_code": handler.code,
    "before": before,
    "after": after,
    **bounded,
}, default=str))
'''


@pytest.fixture(scope="module")
def payloads(tmp_path_factory):
    root = tmp_path_factory.mktemp("issue9102_alias")
    home = root / "home"
    state = root / "webui"
    (state / "sessions").mkdir(parents=True)
    home.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(root),
            "HERMES_HOME": str(home),
            "HERMES_BASE_HOME": str(home),
            "HERMES_WEBUI_STATE_DIR": str(state),
            "HERMES_WEBUI_ISOLATED_PROFILE": "0",
            "HERMES_DISABLE_LAZY_INSTALLS": "1",
            "HERMES_WEBUI_TEST_NETWORK_BLOCK": "1",
        }
    )
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, str(home / "state.db")],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["import_code"] == 200
    return result


def _resolved(rows, probes):
    """Resolve probes with the production resolver over the production payload."""
    if NODE is None:
        pytest.skip("node not on PATH")
    assert _SCRIPTS, "script dir fixture did not run"
    js = SESSIONS_JS.read_text(encoding="utf-8")
    start = js.index("const _MESSAGING_RAW_SOURCES")
    program = js[start:js.index("\n", start)]
    program += "\n" + "\n".join(extract_function(js, name) for name in _RESOLVER_DEPS)
    program += r"""
const fs = require('fs');
const payload = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
global._allSessions = payload.rows;
const out = {};
for (const sid of payload.probes) out[sid] = _resolveSessionIdFromSidebarLineage(sid);
console.log(JSON.stringify(out));
"""
    script = Path(_SCRIPTS["dir"]) / "resolver.js"
    script.write_text(program, encoding="utf-8")
    payload_path = Path(_SCRIPTS["dir"]) / "payload.json"
    payload_path.write_text(json.dumps({"rows": rows, "probes": list(probes)}), encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(script), str(payload_path)],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip())


_SCRIPTS: dict[str, str] = {}


@pytest.fixture(scope="module", autouse=True)
def _script_dir(tmp_path_factory):
    _SCRIPTS["dir"] = str(tmp_path_factory.mktemp("issue9102_scripts"))



def test_imported_messaging_tip_answers_for_its_old_segment(payloads):
    """Defect: the successful import must let the DM tip answer its old segment link."""
    out = _resolved(payloads["after"]["webui"], ["tg-b2", "tg-reset"])
    assert out["tg-b2"] == "tg-b3"
    assert out["tg-reset"] == "tg-b3"


def test_unimported_messaging_tip_never_becomes_the_old_link_target(payloads):
    """Same payload builder and resolver, only the import missing: no alias."""
    out = _resolved(payloads["before"]["webui"], ["tg-b2"])
    assert out["tg-b2"] == "tg-b2"


def test_uncompressed_messaging_reset_successor_does_not_alias_its_parent(payloads):
    for phase in ("before", "after"):
        out = _resolved(payloads[phase]["webui"], ["tg-original"])
        assert out["tg-original"] == "tg-original", phase


def test_cli_projection_tip_never_becomes_the_old_link_target(payloads):
    """A CLI tip that was never imported keeps the read-only refusal."""
    for phase in ("before", "after"):
        out = _resolved(payloads[phase]["cli"], ["cli-b2"])
        assert out["cli-b2"] == "cli-b2", phase


def test_ordinary_webui_compression_keeps_aliasing_the_parent_link(payloads):
    out = _resolved(payloads["after"]["webui"], ["webui-original"])
    assert out["webui-original"] == "webui-tip"


def test_cached_sidebar_payload_keeps_the_copy_marker(payloads):
    """The bounded list cache must keep the marker, or the alias dies on a cache hit."""
    rows = payloads["after_bounded"]["webui"]
    tip = [row for row in rows if row.get("session_id") == "tg-b3"]
    assert tip, [row.get("session_id") for row in rows]
    assert tip[0].get("sidebar_has_webui_copy") is True
    assert _resolved(rows, ["tg-b2"])["tg-b2"] == "tg-b3"


def test_cached_sidebar_payload_without_import_keeps_the_marker_false(payloads):
    rows = payloads["before_bounded"]["webui"]
    tip = [row for row in rows if row.get("session_id") == "tg-b3"]
    assert tip, [row.get("session_id") for row in rows]
    assert tip[0].get("sidebar_has_webui_copy") is False
    assert _resolved(rows, ["tg-b2"])["tg-b2"] == "tg-b2"
