"""#6499 re-review (2026-12-19T03:22:39Z) — follow-ups on the ctl restart endpoint.

The review of head b17dd30ac asked for:

1. ``_handle_server_restart()`` must arm the connection close when a request body
   was DECLARED, on every outcome (400/429/500/200), exactly like
   ``_handle_health_restart()`` does — otherwise the unread body poisons the next
   request on a pooled keep-alive socket.
2. ``_read_ctl_state_env()`` must decode bash ``printf '%q'`` output: ``ctl.sh``
   writes ``REPO_ROOT`` with ``%q``, so a checkout containing a space arrives as
   ``My\\ Projects`` and the literal backslash made the ownership check refuse a
   legitimately ctl-owned instance.
3. The reload poll budget must follow the ack's ``shutdown_drain_seconds``
   (``ctl.sh`` defaults to a 90s shutdown drain, so a 60s client budget gave up
   while the drain was still running), and ``_detect_server_mode()`` must not read
   ``JOURNAL_STREAM`` alone as systemd (interactive desktop/SSH sessions inherit it).
4. Hardcoded colours (``#e74c3c``, ``#2ecc71``, ``rgba(233,69,96,.3)``) in the new
   restart UI must use the theme tokens, and the German copy must address the
   reader informally (the German locale test is the red CI shard).

These tests drive the real handler in ``api/routes.py`` and the real
``restartServer`` / ``_waitForServerRestart`` bodies extracted from ``static/boot.js``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from api import config as api_config
from api import routes

REPO = Path(__file__).resolve().parents[1]
BOOT_JS = (REPO / "static" / "boot.js").read_text(encoding="utf-8")
INDEX_HTML = (REPO / "static" / "index.html").read_text(encoding="utf-8")
HAS_NODE = shutil.which("node") is not None

SUPERVISED_ENV = (
    "INVOCATION_ID",
    "JOURNAL_STREAM",
    "LAUNCHD_JOB_KEY",
    "launchd_uid",
    "HERMES_WEBUI_NATIVE_APP",
    "ELECTRON_RUN_AS_NODE",
)


@pytest.fixture(autouse=True)
def _release_restart_lock():
    yield
    lock = routes._SERVER_RESTART_LOCK
    if lock.locked():
        lock.release()


class _FakeThread:
    """Records the daemon thread without running it, so the test drives the target."""

    instances: list["_FakeThread"] = []

    def __init__(self, *args, **kwargs):
        self.target = kwargs.get("target") or (args[0] if args else None)
        self.daemon = kwargs.get("daemon")
        self.started = False
        _FakeThread.instances.append(self)

    def start(self):
        self.started = True


class _PopenRecorder:
    def __init__(self, calls, fail=False):
        self.calls = calls
        self.fail = fail

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.fail:
            raise OSError("cannot spawn")
        return MagicMock()


def _capture_j(monkeypatch):
    calls = []

    def fake_j(handler, payload, **kwargs):
        calls.append((payload, kwargs))

    monkeypatch.setattr(routes, "j", fake_j)
    return calls


def _bash_q(value: str) -> str:
    """The shape bash ``printf '%q'`` writes for plain paths (backslash escapes)."""
    return "".join(
        "\\\\" if ch == "\\" else "\\ " if ch == " " else ch
        for ch in value
    )


def _arm_state(monkeypatch, tmp_path, *, pid, repo_root=None, drain=None, quoted=False):
    pid_file = tmp_path / "webui.pid"
    state_file = tmp_path / "webui.ctl.env"
    root = str(api_config.REPO_ROOT) if repo_root is None else repo_root
    pid_file.write_text(str(pid), encoding="utf-8")
    lines = ["PID=%s" % pid]
    if drain is not None:
        lines.append("SHUTDOWN_DRAIN_SECONDS=%s" % drain)
    lines.append("REPO_ROOT=%s" % ('"%s"' % root if quoted else root))
    state_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_WEBUI_PID_FILE", str(pid_file))
    monkeypatch.setenv("HERMES_WEBUI_CTL_STATE_FILE", str(state_file))
    for name in SUPERVISED_ENV:
        monkeypatch.delenv(name, raising=False)
    return pid_file, state_file


def _prepare_restart(monkeypatch):
    calls = _capture_j(monkeypatch)
    _FakeThread.instances.clear()
    monkeypatch.setattr(routes.threading, "Thread", _FakeThread)
    spawns = []
    monkeypatch.setattr(subprocess, "Popen", _PopenRecorder(spawns))
    return calls, spawns


def _body_handler(**headers):
    return SimpleNamespace(headers=dict(headers), close_connection=False)


# ── Item 1: declared request body arms the connection close ────────────────


def test_refused_restart_with_declared_body_arms_connection_close(monkeypatch, tmp_path):
    _arm_state(monkeypatch, tmp_path, pid=424242)
    calls, spawns = _prepare_restart(monkeypatch)
    handler = _body_handler(**{"Content-Length": "2"})

    res = routes._handle_server_restart(handler)

    assert res is True
    assert calls[0][1].get("status") == 400
    assert spawns == []
    assert handler.close_connection is True


def test_refused_restart_without_body_keeps_connection_alive(monkeypatch, tmp_path):
    _arm_state(monkeypatch, tmp_path, pid=424242)
    _prepare_restart(monkeypatch)
    handler = _body_handler()

    routes._handle_server_restart(handler)

    assert handler.close_connection is False


def test_successful_restart_with_declared_body_arms_connection_close(monkeypatch, tmp_path):
    _arm_state(monkeypatch, tmp_path, pid=os.getpid())
    calls, spawns = _prepare_restart(monkeypatch)
    handler = _body_handler(**{"Content-Length": "2"})

    res = routes._handle_server_restart(handler)

    assert res is True
    assert calls[0][0]["ok"] is True
    assert handler.close_connection is True


def test_busy_restart_with_declared_body_arms_connection_close(monkeypatch, tmp_path):
    _arm_state(monkeypatch, tmp_path, pid=os.getpid())
    calls, _spawns = _prepare_restart(monkeypatch)
    routes._SERVER_RESTART_LOCK.acquire()
    handler = _body_handler(**{"Content-Length": "2"})

    res = routes._handle_server_restart(handler)

    assert res is True
    assert calls[0][1].get("status") == 429
    assert handler.close_connection is True


# ── Item 2: bash printf '%q' values in the ctl state file ───────────────────


def test_ctl_state_env_unescapes_bash_printf_q(tmp_path):
    state_file = tmp_path / "webui.ctl.env"
    state_file.write_text(
        "PID=1\n"
        "REPO_ROOT=/srv/My\\ Projects/webui\n"
        'HOST="127.0.0.1"\n'
        "PYTHON_EXE=/usr/bin/python3\n",
        encoding="utf-8",
    )

    env = routes._read_ctl_state_env(str(state_file))

    assert env is not None
    assert env["REPO_ROOT"] == "/srv/My Projects/webui"
    assert env["HOST"] == "127.0.0.1"
    assert env["PYTHON_EXE"] == "/usr/bin/python3"


def test_ctl_state_env_undecodable_value_falls_back_to_stripped(tmp_path):
    state_file = tmp_path / "webui.ctl.env"
    state_file.write_text("REPO_ROOT=/srv/unbalanced'quote\n", encoding="utf-8")

    env = routes._read_ctl_state_env(str(state_file))

    assert env is not None
    assert env["REPO_ROOT"] == "/srv/unbalanced'quote"


def test_owned_instance_with_space_in_repo_root_is_accepted(monkeypatch, tmp_path):
    root = tmp_path / "My Projects"
    root.mkdir()
    (root / "ctl.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(api_config, "REPO_ROOT", root)
    _arm_state(
        monkeypatch,
        tmp_path,
        pid=os.getpid(),
        repo_root=_bash_q(str(root)),
    )
    calls, spawns = _prepare_restart(monkeypatch)
    monkeypatch.setattr(routes.api_config, "REPO_ROOT", root)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    res = routes._handle_server_restart(MagicMock())

    assert res is True
    payload, kwargs = calls[0]
    assert payload["ok"] is True, payload
    assert kwargs.get("status") is None
    worker = _FakeThread.instances[-1]
    assert worker.started is True
    worker.target()
    assert len(spawns) == 1


# ── Item 3: drain-sized reload budget + JOURNAL_STREAM false positive ───────


def test_restart_ack_reports_shutdown_drain_seconds(monkeypatch, tmp_path):
    _arm_state(monkeypatch, tmp_path, pid=os.getpid(), drain=90)
    calls, _spawns = _prepare_restart(monkeypatch)

    res = routes._handle_server_restart(MagicMock())

    assert res is True
    payload, _kwargs = calls[0]
    assert payload["ok"] is True
    assert payload["shutdown_drain_seconds"] == 90


def test_restart_ack_without_drain_in_state_has_no_drain_value(monkeypatch, tmp_path):
    _arm_state(monkeypatch, tmp_path, pid=os.getpid())
    calls, _spawns = _prepare_restart(monkeypatch)

    res = routes._handle_server_restart(MagicMock())

    assert res is True
    payload, _kwargs = calls[0]
    assert payload["ok"] is True
    assert payload.get("shutdown_drain_seconds") is None


def test_journal_stream_alone_is_not_systemd(monkeypatch):
    monkeypatch.setattr(os.path, "isfile", lambda _path: False)
    for name in SUPERVISED_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JOURNAL_STREAM", "8:123456")

    assert routes._detect_server_mode() == "foreground"


def test_invocation_id_is_still_systemd(monkeypatch):
    monkeypatch.setattr(os.path, "isfile", lambda _path: False)
    for name in SUPERVISED_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("INVOCATION_ID", "abc-123")

    assert routes._detect_server_mode() == "systemd"


# ── static/boot.js + static/index.html helpers ──────────────────────────────


def _extract_js_function(name: str) -> str:
    marker = f"function {name}("
    start = BOOT_JS.find(marker)
    assert start != -1, f"{name}() not found in static/boot.js"
    if start >= len("async ") and BOOT_JS[start - len("async "):start] == "async ":
        start -= len("async ")
    brace = BOOT_JS.find("{", start)
    depth = 1
    idx = brace + 1
    while idx < len(BOOT_JS) and depth > 0:
        ch = BOOT_JS[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        idx += 1
    assert depth == 0, f"{name}() body is unbalanced"
    return BOOT_JS[start:idx]


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-"],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert proc.returncode == 0, f"node harness failed: {proc.stderr}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


def _drive_wait_for_server_restart(polls, prev, drain=None):
    fn_src = _extract_js_function("_waitForServerRestart")
    script = (
        "const vm = require('vm');\n"
        f"const fnSrc = {json.dumps(fn_src)};\n"
        f"const polls = {json.dumps(polls)};\n"
        f"const prev = {json.dumps(prev)};\n"
        f"const drain = {json.dumps(drain)};\n"
        "let i = 0;\n"
        "let reloads = 0;\n"
        "const queue = [];\n"
        "const status = { textContent: '', style: {} };\n"
        "const btn = { disabled: false, style: {} };\n"
        "const ctx = {\n"
        "  document: { getElementById: (id) => (id === 'restartServerStatus' ? status : btn) },\n"
        "  t: (k) => k,\n"
        "  location: { reload: () => { reloads += 1; } },\n"
        "  fetch: (url) => {\n"
        "    const step = polls[Math.min(i, polls.length - 1)];\n"
        "    i += 1;\n"
        "    if (step && step.throw) return Promise.reject(new Error('connection refused'));\n"
        "    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(step ? step.data : { status: 'ok' }) });\n"
        "  },\n"
        "  setTimeout: (fn, ms) => { queue.push(fn); return queue.length; },\n"
        "  clearTimeout: () => {},\n"
        "  console: console,\n"
        "};\n"
        "vm.createContext(ctx);\n"
        "vm.runInContext(fnSrc, ctx);\n"
        "(async () => {\n"
        "  if (drain === null) ctx._waitForServerRestart(prev);\n"
        "  else ctx._waitForServerRestart(prev, drain);\n"
        "  let steps = 0;\n"
        "  while (queue.length && steps < 600) {\n"
        "    const fn = queue.shift();\n"
        "    steps += 1;\n"
        "    try { fn(); } catch (e) {}\n"
        "    for (let k = 0; k < 25; k++) await new Promise((r) => setImmediate(r));\n"
        "  }\n"
        "  console.log(JSON.stringify({ reloads: reloads, polls: i, status: status.textContent }));\n"
        "})();\n"
    )
    return _run_node(script)


@pytest.mark.skipif(not HAS_NODE, reason="node not on PATH")
def test_wait_for_server_restart_sizes_budget_from_shutdown_drain_seconds():
    polls = [{"data": {"status": "ok", "server_started_at": 100.0}}]
    result = _drive_wait_for_server_restart(polls, 100.0, drain=10)
    assert result["reloads"] == 0
    assert result["polls"] == 40  # drain 10s + 30s margin


@pytest.mark.skipif(not HAS_NODE, reason="node not on PATH")
def test_wait_for_server_restart_default_budget_is_not_sixty():
    polls = [{"data": {"status": "ok", "server_started_at": 100.0}}]
    result = _drive_wait_for_server_restart(polls, 100.0)
    assert result["reloads"] == 0
    assert result["polls"] == 120  # 90s default drain + 30s margin


@pytest.mark.skipif(not HAS_NODE, reason="node not on PATH")
def test_restart_server_hands_drain_budget_to_wait_helper():
    fn_src = _extract_js_function("restartServer")
    script = (
        "const vm = require('vm');\n"
        f"const fnSrc = {json.dumps(fn_src)};\n"
        "const status = { textContent: '', style: {} };\n"
        "const btn = { disabled: false, style: {} };\n"
        "let seenPrev = '__unset__';\n"
        "let seenDrain = '__unset__';\n"
        "const ctx = {\n"
        "  document: { getElementById: (id) => (id === 'restartServerStatus' ? status : btn) },\n"
        "  showConfirmDialog: async () => true,\n"
        "  t: (k) => k,\n"
        "  api: async () => ({ ok: true, status: 'restarting', server_started_at: 77.5, shutdown_drain_seconds: 45 }),\n"
        "  _waitForServerRestart: (prev, drain) => {\n"
        "    seenPrev = (typeof prev === 'undefined') ? '__undefined__' : prev;\n"
        "    seenDrain = (typeof drain === 'undefined') ? '__undefined__' : drain;\n"
        "  },\n"
        "  console: console,\n"
        "};\n"
        "vm.createContext(ctx);\n"
        "vm.runInContext(fnSrc, ctx);\n"
        "(async () => {\n"
        "  await ctx.restartServer();\n"
        "  console.log(JSON.stringify({ seenPrev: seenPrev, seenDrain: seenDrain }));\n"
        "})();\n"
    )
    result = _run_node(script)
    assert result["seenPrev"] == 77.5
    assert result["seenDrain"] == 45


def test_restart_surfaces_use_theme_tokens_not_hardcoded_colors():
    restart_fn = _extract_js_function("restartServer")
    wait_fn = _extract_js_function("_waitForServerRestart")
    for source in (restart_fn, wait_fn):
        assert "#e74c3c" not in source
        assert "#2ecc71" not in source
    assert "var(--error)" in restart_fn
    assert "var(--error)" in wait_fn
    assert "var(--success)" in wait_fn

    block_start = INDEX_HTML.index('id="restartServerBlock"')
    block_end = INDEX_HTML.index('id="passkeysSettingsBlock"', block_start)
    block = INDEX_HTML[block_start:block_end]
    assert "rgba(233,69,96" not in block
    assert "color-mix" in block
