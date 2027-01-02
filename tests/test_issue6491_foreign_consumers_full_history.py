"""Regression coverage: Markdown export and Artifacts inventory load full
history for bounded foreign sessions before consuming it (#6491 / PR #9683).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import pytest

import api.routes as routes
from api.models import Session
from tests.test_issue6491_foreign_msg_limit import FOREIGN_SID, _capture, _foreign_row

REPO = Path(__file__).resolve().parent.parent
BOOT_JS = (REPO / "static" / "boot.js").read_text(encoding="utf-8")
WORKSPACE_JS = (REPO / "static" / "workspace.js").read_text(encoding="utf-8")
MESSAGES_JS = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
SESSIONS_JS = (REPO / "static" / "sessions.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

OLD_UNIQUE_TURN = "UNIQUE_OLDER_TURN_6491_ALPHA"
OLD_WRITE_PATH = "/home/user/project/older_outside_window.py"


def _foreign_messages_with_older_artifacts():
    return [
        {"role": "user", "content": OLD_UNIQUE_TURN},
        {
            "role": "assistant",
            "content": "wrote older file",
            "tool_calls": [
                {
                    "id": "call_write_old_1",
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": json.dumps({"path": OLD_WRITE_PATH, "content": "print(1)\n"}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_write_old_1",
            "name": "write_file",
            "content": "ok",
        },
        {"role": "user", "content": "mid-1"},
        {"role": "assistant", "content": "mid-2"},
        {"role": "user", "content": "mid-3"},
        {"role": "assistant", "content": "mid-4"},
        {"role": "user", "content": "recent-1"},
        {"role": "assistant", "content": "recent-2"},
        {"role": "user", "content": "recent-3"},
        {"role": "assistant", "content": "recent-4"},
    ]


def _drive_foreign(monkeypatch, query_tail: str) -> dict:
    msgs = _foreign_messages_with_older_artifacts()
    row = _foreign_row()
    row["message_count"] = len(msgs)
    cap = _capture(monkeypatch)
    synth = Session(
        session_id=row["session_id"],
        title=row["title"],
        workspace=row["workspace"],
        model=row["model"],
        messages=msgs,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        profile=row["profile"],
        is_cli_session=True,
        source_tag=row["source_tag"],
        raw_source=row["raw_source"],
        session_source=row["session_source"],
        source_label=row["source_label"],
        read_only=True,
    )
    handler = MagicMock()
    parsed = urlparse(
        f"/api/session?session_id={FOREIGN_SID}&resolve_model=0{query_tail}"
    )
    with patch("api.routes.get_session", side_effect=KeyError(FOREIGN_SID)), \
         patch("api.routes._get_active_profile_name", return_value="default"), \
         patch("api.routes._lookup_cli_session_metadata", return_value=row), \
         patch(
             "api.routes._claim_or_synthesize_cli_session",
             return_value=(synth, "not_claimable"),
         ):
        assert routes.handle_get(handler, parsed) is True
    assert cap.get("error") is None, cap
    assert cap["status"] == 200, cap
    return cap["data"]["session"]


def _extract_function(source: str, name: str, *, async_fn: bool = False) -> str:
    prefix = "async function " if async_fn else "function "
    start = source.index(f"{prefix}{name}(")
    brace = source.index("{", start)
    depth = 0
    for i in range(brace, len(source)):
        c = source[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return source[start:i + 1]
    raise AssertionError(f"function {name} did not close")


def _extract_btn_download_handler() -> str:
    start = BOOT_JS.index("$('btnDownload').onclick=")
    brace = BOOT_JS.index("{", start)
    depth = 0
    for i in range(brace, len(BOOT_JS)):
        c = BOOT_JS[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                if end < len(BOOT_JS) and BOOT_JS[end] == ";":
                    end += 1
                return BOOT_JS[start:end]
    raise AssertionError("btnDownload.onclick did not close")


def _workspace_prelude() -> str:
    consts = []
    for name in ("ARTIFACT_IGNORE_RE", "ARTIFACT_MUTATION_TOOLS"):
        m = re.search(rf"const {name} = .*?;", WORKSPACE_JS)
        assert m, f"{name} not found"
        consts.append(m.group(0))
    opt_lines = []
    m_wm = re.search(r"const _artifactsFullHistoryAttempted\s*=.*?;", WORKSPACE_JS)
    if m_wm:
        opt_lines.append(m_wm.group(0))
    if "async function _ensureSessionArtifactsHistory(" in WORKSPACE_JS:
        opt_lines.append(_extract_function(WORKSPACE_JS, "_ensureSessionArtifactsHistory", async_fn=True))
    return "\n".join(consts + opt_lines)


def _run_node(body_js: str) -> dict:
    runtime = "\n".join([
        "const window = globalThis;",
        "const downloads = [];",
        "const toasts = [];",
        "const apiCalls = [];",
        "const btnDownload = { onclick: null };",
        "const workspaceArtifacts = { innerHTML: '', querySelector: () => null };",
        "const workspaceArtifactsCount = { textContent: '' };",
        "function $(id) {",
        "  if (id === 'btnDownload') return btnDownload;",
        "  if (id === 'workspaceArtifacts') return workspaceArtifacts;",
        "  if (id === 'workspaceArtifactsCount') return workspaceArtifactsCount;",
        "  return null;",
        "}",
        "const document = { baseURI: 'http://localhost/', createElement: () => ({ href: '', download: '', click() { downloads.push({ href: this.href, download: this.download, text: blobStore.get(this.href) || '' }); } }) };",
        "const blobStore = new Map();",
        "let blobSeq = 0;",
        "class FakeBlob { constructor(parts) { this.text = parts.join(''); } }",
        "globalThis.Blob = FakeBlob;",
        "globalThis.URL = { createObjectURL(b) { const u = 'blob:' + (++blobSeq); blobStore.set(u, b.text); return u; }, revokeObjectURL() {} };",
        "const esc = s => String(s ?? '').replace(/[&<>\"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));",
        "const t = k => k;",
        "function showToast(message, duration, kind) { toasts.push({ message, duration, kind }); }",
        "const S = { session: null, messages: [], toolCalls: [], busy: false, activeStreamId: null };",
        "let _messagesTruncated = false;",
        "let _oldestIdx = 0;",
        "let _loadingOlder = false;",
        "let _loadingSessionId = null;",
        "const _bumpMessagesGeneration = () => {};",
        "const _transcriptFreshnessSnapshot = () => ({});",
        "const _transcriptIsFresh = () => true;",
        "const _advanceVisibleBaselineForServerKnownRows = () => {};",
        _extract_function(MESSAGES_JS, "_isSessionCurrentPane"),
        _extract_function(MESSAGES_JS, "transcript"),
        _extract_function(SESSIONS_JS, "_syncToolCallsForLoadedMessages"),
        _extract_function(SESSIONS_JS, "_ensureAllMessagesLoaded", async_fn=True),
        _extract_function(SESSIONS_JS, "_sessionLeftScreen"),
        _workspace_prelude(),
        _extract_function(WORKSPACE_JS, "_normalizeArtifactPath"),
        _extract_function(WORKSPACE_JS, "_artifactCandidatesFromText"),
        _extract_function(WORKSPACE_JS, "_artifactCandidatesFromToolCall"),
        _extract_function(WORKSPACE_JS, "collectSessionArtifacts"),
        _extract_function(WORKSPACE_JS, "renderSessionArtifacts"),
        _extract_function(WORKSPACE_JS, "projectSessionArtifactsForOwner"),
        _extract_btn_download_handler(),
        body_js,
    ])
    proc = subprocess.run(
        [NODE, "-"],
        input=runtime,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip())


def test_markdown_download_loads_full_history_for_bounded_foreign_session(monkeypatch):
    bounded = _drive_foreign(monkeypatch, "&messages=1&msg_limit=3")
    unbounded = _drive_foreign(monkeypatch, "&messages=1&msg_limit=all")
    assert bounded["_messages_truncated"] is True
    assert not any(OLD_UNIQUE_TURN in str(m.get("content", "")) for m in bounded["messages"])

    res = _run_node(f"""
const bounded = {json.dumps(bounded)};
const unbounded = {json.dumps(unbounded)};
S.session = bounded;
S.messages = bounded.messages.slice();
_messagesTruncated = !!bounded._messages_truncated;
_oldestIdx = bounded._messages_offset || 0;
async function api(url) {{
  apiCalls.push(url);
  return {{ session: unbounded }};
}}
(async () => {{
  await btnDownload.onclick();
  process.stdout.write(JSON.stringify({{ apiCalls, downloads, truncated: _messagesTruncated }}));
}})();
""")
    assert len(res["apiCalls"]) == 1
    assert "msg_limit=all" in res["apiCalls"][0]
    assert len(res["downloads"]) == 1
    assert res["downloads"][0]["download"] == f"hermes-{FOREIGN_SID}.md"
    assert OLD_UNIQUE_TURN in res["downloads"][0]["text"]
    assert res["truncated"] is False


def test_artifacts_inventory_loads_full_history_for_bounded_foreign_session(monkeypatch):
    bounded = _drive_foreign(monkeypatch, "&messages=1&msg_limit=3")
    unbounded = _drive_foreign(monkeypatch, "&messages=1&msg_limit=all")
    assert bounded["tool_calls"] == []

    res = _run_node(f"""
const bounded = {json.dumps(bounded)};
const unbounded = {json.dumps(unbounded)};
S.session = bounded;
S.messages = bounded.messages.slice();
_messagesTruncated = !!bounded._messages_truncated;
_oldestIdx = bounded._messages_offset || 0;
async function api(url) {{
  apiCalls.push(url);
  return {{ session: unbounded }};
}}
(async () => {{
  renderSessionArtifacts();
  renderSessionArtifacts();
  await new Promise(r => setTimeout(r, 20));
  renderSessionArtifacts();
  process.stdout.write(JSON.stringify({{
    apiCalls,
    html: workspaceArtifacts.innerHTML,
    count: workspaceArtifactsCount.textContent,
    truncated: _messagesTruncated,
  }}));
}})();
""")
    assert len(res["apiCalls"]) == 1
    assert "msg_limit=all" in res["apiCalls"][0]
    assert OLD_WRITE_PATH in res["html"]
    assert res["count"] == "1"
    assert res["truncated"] is False


def test_markdown_download_switch_during_load_produces_no_download(monkeypatch):
    bounded = _drive_foreign(monkeypatch, "&messages=1&msg_limit=3")
    unbounded = _drive_foreign(monkeypatch, "&messages=1&msg_limit=all")

    res = _run_node(f"""
const bounded = {json.dumps(bounded)};
const unbounded = {json.dumps(unbounded)};
S.session = bounded;
S.messages = bounded.messages.slice();
_messagesTruncated = !!bounded._messages_truncated;
_oldestIdx = bounded._messages_offset || 0;
let resolveApi;
async function api(url) {{
  apiCalls.push(url);
  return await new Promise(r => {{ resolveApi = r; }});
}}
(async () => {{
  const p = btnDownload.onclick();
  await Promise.resolve();
  S.session = {{ session_id: 'other-session', workspace: '/other' }};
  S.messages = [{{ role: 'user', content: 'other' }}];
  resolveApi({{ session: unbounded }});
  await p;
  process.stdout.write(JSON.stringify({{ apiCalls, downloads }}));
}})();
""")
    assert len(res["apiCalls"]) == 1
    assert res["downloads"] == []


def test_artifacts_inventory_switch_during_load_does_not_render_stale_session(monkeypatch):
    bounded = _drive_foreign(monkeypatch, "&messages=1&msg_limit=3")
    unbounded = _drive_foreign(monkeypatch, "&messages=1&msg_limit=all")

    res = _run_node(f"""
const bounded = {json.dumps(bounded)};
const unbounded = {json.dumps(unbounded)};
S.session = bounded;
S.messages = bounded.messages.slice();
_messagesTruncated = !!bounded._messages_truncated;
_oldestIdx = bounded._messages_offset || 0;
let resolveApi;
async function api(url) {{
  apiCalls.push(url);
  return await new Promise(r => {{ resolveApi = r; }});
}}
(async () => {{
  projectSessionArtifactsForOwner(bounded.session_id);
  await Promise.resolve();
  S.session = {{ session_id: 'other-session', workspace: '/other' }};
  S.messages = [];
  S.toolCalls = [];
  _messagesTruncated = false;
  renderSessionArtifacts();
  resolveApi({{ session: unbounded }});
  await new Promise(r => setTimeout(r, 20));
  process.stdout.write(JSON.stringify({{
    apiCalls,
    html: workspaceArtifacts.innerHTML,
    count: workspaceArtifactsCount.textContent,
    activeSid: S.session.session_id,
  }}));
}})();
""")
    assert len(res["apiCalls"]) == 1
    assert OLD_WRITE_PATH not in res["html"]
    assert res["count"] == "0"
    assert res["activeSid"] == "other-session"


def test_unbounded_foreign_session_skips_extra_fetch_for_both_consumers(monkeypatch):
    unbounded = _drive_foreign(monkeypatch, "&messages=1")
    assert unbounded.get("_messages_truncated") is False

    res = _run_node(f"""
const unbounded = {json.dumps(unbounded)};
S.session = unbounded;
S.messages = unbounded.messages.slice();
_messagesTruncated = !!unbounded._messages_truncated;
_oldestIdx = unbounded._messages_offset || 0;
async function api(url) {{
  apiCalls.push(url);
  return {{ session: unbounded }};
}}
(async () => {{
  await btnDownload.onclick();
  renderSessionArtifacts();
  await new Promise(r => setTimeout(r, 20));
  process.stdout.write(JSON.stringify({{
    apiCalls,
    downloads,
    html: workspaceArtifacts.innerHTML,
    count: workspaceArtifactsCount.textContent,
  }}));
}})();
""")
    assert res["apiCalls"] == []
    assert len(res["downloads"]) == 1
    assert OLD_UNIQUE_TURN in res["downloads"][0]["text"]
    assert OLD_WRITE_PATH in res["html"]
    assert res["count"] == "1"


def test_busy_session_skips_fetch_on_markdown_download(monkeypatch):
    bounded = _drive_foreign(monkeypatch, "&messages=1&msg_limit=3")

    res = _run_node(f"""
const bounded = {json.dumps(bounded)};
S.session = bounded;
S.messages = bounded.messages.slice();
S.busy = true;
_messagesTruncated = !!bounded._messages_truncated;
_oldestIdx = bounded._messages_offset || 0;
async function api(url) {{
  apiCalls.push(url);
  return {{ session: bounded }};
}}
(async () => {{
  await btnDownload.onclick();
  process.stdout.write(JSON.stringify({{ apiCalls, downloads }}));
}})();
""")
    assert res["apiCalls"] == []
    assert len(res["downloads"]) == 1


def test_markdown_download_aborts_and_toasts_on_empty_history_response(monkeypatch):
    bounded = _drive_foreign(monkeypatch, "&messages=1&msg_limit=3")
    assert bounded["_messages_truncated"] is True

    res = _run_node(f"""
const bounded = {json.dumps(bounded)};
S.session = bounded;
S.messages = bounded.messages.slice();
_messagesTruncated = !!bounded._messages_truncated;
_oldestIdx = bounded._messages_offset || 0;
async function api(url) {{
  apiCalls.push(url);
  return {{}};
}}
(async () => {{
  await btnDownload.onclick();
  process.stdout.write(JSON.stringify({{
    apiCalls,
    downloads,
    toasts,
    truncated: _messagesTruncated,
    activeSid: S.session && S.session.session_id,
  }}));
}})();
""")
    assert len(res["apiCalls"]) == 1
    assert "msg_limit=all" in res["apiCalls"][0]
    assert res["truncated"] is True
    assert res["activeSid"] == FOREIGN_SID
    assert res["downloads"] == []
    assert len(res["toasts"]) == 1
    assert res["toasts"][0]["kind"] == "error"
    assert isinstance(res["toasts"][0]["message"], str) and res["toasts"][0]["message"].strip()


def test_markdown_download_aborts_on_rejected_history_and_allows_retry(monkeypatch):
    bounded = _drive_foreign(monkeypatch, "&messages=1&msg_limit=3")
    unbounded = _drive_foreign(monkeypatch, "&messages=1&msg_limit=all")
    assert bounded["_messages_truncated"] is True

    res = _run_node(f"""
const bounded = {json.dumps(bounded)};
const unbounded = {json.dumps(unbounded)};
S.session = bounded;
S.messages = bounded.messages.slice();
_messagesTruncated = !!bounded._messages_truncated;
_oldestIdx = bounded._messages_offset || 0;
let attempt = 0;
async function api(url) {{
  apiCalls.push(url);
  attempt += 1;
  if (attempt === 1) {{
    return Promise.reject(new Error('network'));
  }}
  return {{ session: unbounded }};
}}
(async () => {{
  await btnDownload.onclick();
  const afterFail = {{
    apiCalls: apiCalls.slice(),
    downloads: downloads.slice(),
    toasts: toasts.slice(),
    truncated: _messagesTruncated,
    activeSid: S.session && S.session.session_id,
  }};
  await btnDownload.onclick();
  const afterRetry = {{
    apiCalls: apiCalls.slice(),
    downloads: downloads.slice(),
    toasts: toasts.slice(),
    truncated: _messagesTruncated,
    activeSid: S.session && S.session.session_id,
  }};
  process.stdout.write(JSON.stringify({{ afterFail, afterRetry }}));
}})();
""")
    fail = res["afterFail"]
    assert len(fail["apiCalls"]) == 1
    assert "msg_limit=all" in fail["apiCalls"][0]
    assert fail["truncated"] is True
    assert fail["activeSid"] == FOREIGN_SID
    assert fail["downloads"] == []
    assert len(fail["toasts"]) == 1
    assert fail["toasts"][0]["kind"] == "error"
    assert isinstance(fail["toasts"][0]["message"], str) and fail["toasts"][0]["message"].strip()

    retry = res["afterRetry"]
    assert len(retry["apiCalls"]) == 2
    assert "msg_limit=all" in retry["apiCalls"][1]
    assert retry["truncated"] is False
    assert retry["activeSid"] == FOREIGN_SID
    assert len(retry["downloads"]) == 1
    assert retry["downloads"][0]["download"] == f"hermes-{FOREIGN_SID}.md"
    assert OLD_UNIQUE_TURN in retry["downloads"][0]["text"]
