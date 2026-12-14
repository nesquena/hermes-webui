"""#6499 re-review (2026-12-14T09:15:22Z) — restart ownership, lock lifetime, reload gate.

The review of head 81205f971 asked for:

1. Ownership must not trust any live PID in the ctl PID file: the PID file has to name
   this process (or, on Windows, its direct parent) and the ctl state file's REPO_ROOT
   must match api.config.REPO_ROOT; a supervised instance (Docker / systemd / launchd /
   native app) never invokes ctl.sh.
2. ``_SERVER_RESTART_LOCK`` stays held once ctl.sh is spawned (released only when the
   spawn itself fails) and the child is detached (``start_new_session``, stdin DEVNULL,
   ``close_fds``).
3. The acknowledgment carries ``server_started_at`` and the browser reloads only after a
   later ``/health`` reports a strictly newer ``server_started_at``.

These tests drive the real handler in ``api/routes.py`` and the real
``restartServer`` / ``_waitForServerRestart`` bodies extracted from ``static/boot.js``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from api import config as api_config
from api import routes

REPO = Path(__file__).resolve().parents[1]
BOOT_JS = (REPO / "static" / "boot.js").read_text(encoding="utf-8")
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


def _capture_j(monkeypatch):
    calls = []

    def fake_j(handler, payload, **kwargs):
        calls.append((payload, kwargs))

    monkeypatch.setattr(routes, "j", fake_j)
    return calls


def _arm_state(monkeypatch, tmp_path, *, pid, repo_root=None):
    pid_file = tmp_path / "webui.pid"
    state_file = tmp_path / "webui.ctl.env"
    root = str(api_config.REPO_ROOT) if repo_root is None else repo_root
    pid_file.write_text(str(pid), encoding="utf-8")
    state_file.write_text(
        "PID=%s\nSHUTDOWN_DRAIN_SECONDS=90\nREPO_ROOT=%s\nPYTHON_EXE=/usr/bin/python3\n"
        % (pid, root),
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_WEBUI_PID_FILE", str(pid_file))
    monkeypatch.setenv("HERMES_WEBUI_CTL_STATE_FILE", str(state_file))
    for name in SUPERVISED_ENV:
        monkeypatch.delenv(name, raising=False)
    return pid_file, state_file


class _PopenRecorder:
    def __init__(self, calls, fail=False):
        self.calls = calls
        self.fail = fail

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.fail:
            raise OSError("cannot spawn")
        return MagicMock()


def test_foreign_live_pid_is_refused_with_400(monkeypatch, tmp_path):
    _arm_state(monkeypatch, tmp_path, pid=424242)
    monkeypatch.setattr(routes.os, "kill", lambda pid, sig: None)
    calls = _capture_j(monkeypatch)
    _FakeThread.instances.clear()
    monkeypatch.setattr(routes.threading, "Thread", _FakeThread)
    spawns = []
    monkeypatch.setattr(subprocess, "Popen", _PopenRecorder(spawns))

    res = routes._handle_server_restart(MagicMock())

    assert res is True
    payload, kwargs = calls[0]
    assert payload["ok"] is False
    assert kwargs.get("status") == 400
    assert spawns == []


def test_matching_pid_with_foreign_repo_root_is_refused_400(monkeypatch, tmp_path):
    _arm_state(monkeypatch, tmp_path, pid=os.getpid(), repo_root="/srv/another-checkout")
    calls = _capture_j(monkeypatch)
    _FakeThread.instances.clear()
    monkeypatch.setattr(routes.threading, "Thread", _FakeThread)
    spawns = []
    monkeypatch.setattr(subprocess, "Popen", _PopenRecorder(spawns))

    res = routes._handle_server_restart(MagicMock())

    assert res is True
    payload, kwargs = calls[0]
    assert payload["ok"] is False
    assert kwargs.get("status") == 400
    assert spawns == []


def test_supervised_instance_refuses_even_with_live_pid(monkeypatch, tmp_path):
    _arm_state(monkeypatch, tmp_path, pid=424242)
    monkeypatch.setenv("INVOCATION_ID", "abc-123")
    monkeypatch.setattr(routes.os, "kill", lambda pid, sig: None)
    calls = _capture_j(monkeypatch)
    _FakeThread.instances.clear()
    monkeypatch.setattr(routes.threading, "Thread", _FakeThread)
    spawns = []
    monkeypatch.setattr(subprocess, "Popen", _PopenRecorder(spawns))

    res = routes._handle_server_restart(MagicMock())

    assert res is True
    payload, kwargs = calls[0]
    assert payload["ok"] is False
    assert kwargs.get("status") == 400
    assert payload["mode"] == "systemd"
    assert spawns == []


def test_owned_instance_ack_carries_server_started_at(monkeypatch, tmp_path):
    _arm_state(monkeypatch, tmp_path, pid=os.getpid())
    calls = _capture_j(monkeypatch)
    _FakeThread.instances.clear()
    monkeypatch.setattr(routes.threading, "Thread", _FakeThread)
    spawns = []
    monkeypatch.setattr(subprocess, "Popen", _PopenRecorder(spawns))

    res = routes._handle_server_restart(MagicMock())

    assert res is True
    payload, _kwargs = calls[0]
    assert payload["ok"] is True
    assert payload["status"] == "restarting"
    assert payload["server_started_at"] == routes.SERVER_START_TIME


def test_spawn_keeps_lock_held_and_detaches_child(monkeypatch, tmp_path):
    _arm_state(monkeypatch, tmp_path, pid=os.getpid())
    calls = _capture_j(monkeypatch)
    _FakeThread.instances.clear()
    monkeypatch.setattr(routes.threading, "Thread", _FakeThread)
    spawns = []
    monkeypatch.setattr(subprocess, "Popen", _PopenRecorder(spawns))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    routes._handle_server_restart(MagicMock())
    assert calls[0][0]["ok"] is True
    worker = _FakeThread.instances[-1]
    assert worker.started is True

    worker.target()

    assert len(spawns) == 1
    argv, kwargs = spawns[0]
    assert argv[0] == ["ctl.sh", "restart"] or (
        len(argv[0]) >= 2 and argv[0][1] == "restart"
    )
    assert kwargs.get("start_new_session") is True
    assert kwargs.get("stdin") == subprocess.DEVNULL
    assert kwargs.get("close_fds") is True
    assert routes._SERVER_RESTART_LOCK.locked() is True

    second = routes._handle_server_restart(MagicMock())
    assert second is True
    assert calls[-1][1].get("status") == 429


def test_failed_spawn_releases_lock(monkeypatch, tmp_path):
    _arm_state(monkeypatch, tmp_path, pid=os.getpid())
    _capture_j(monkeypatch)
    _FakeThread.instances.clear()
    monkeypatch.setattr(routes.threading, "Thread", _FakeThread)
    spawns = []
    monkeypatch.setattr(subprocess, "Popen", _PopenRecorder(spawns, fail=True))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    routes._handle_server_restart(MagicMock())
    worker = _FakeThread.instances[-1]
    worker.target()

    assert len(spawns) == 1
    assert routes._SERVER_RESTART_LOCK.locked() is False


@pytest.mark.skipif(sys.platform != "win32", reason="MSYS-style drive paths exist on Windows only")
def test_msys_style_state_repo_root_is_accepted_on_windows(monkeypatch, tmp_path):
    native = str(api_config.REPO_ROOT)
    drive, _, rest = native.partition(":")
    msys = "/" + drive.lower() + rest.replace("\\", "/")
    _arm_state(monkeypatch, tmp_path, pid=os.getpid(), repo_root=msys)
    calls = _capture_j(monkeypatch)
    _FakeThread.instances.clear()
    monkeypatch.setattr(routes.threading, "Thread", _FakeThread)
    spawns = []
    monkeypatch.setattr(subprocess, "Popen", _PopenRecorder(spawns))

    res = routes._handle_server_restart(MagicMock())

    assert res is True
    payload, _kwargs = calls[0]
    assert payload["ok"] is True, payload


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


def _drive_wait_for_server_restart(polls, prev):
    fn_src = _extract_js_function("_waitForServerRestart")
    script = (
        "const vm = require('vm');\n"
        f"const fnSrc = {json.dumps(fn_src)};\n"
        f"const polls = {json.dumps(polls)};\n"
        f"const prev = {json.dumps(prev)};\n"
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
        "  ctx._waitForServerRestart(prev);\n"
        "  let steps = 0;\n"
        "  while (queue.length && steps < 300) {\n"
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
def test_wait_for_server_restart_polls_while_started_at_is_stale():
    polls = [
        {"data": {"status": "ok", "server_started_at": 100.0}},
        {"data": {"status": "ok", "server_started_at": 105.0}},
    ]
    result = _drive_wait_for_server_restart(polls, 100.0)
    assert result["reloads"] == 1
    assert result["polls"] == 2


@pytest.mark.skipif(not HAS_NODE, reason="node not on PATH")
def test_wait_for_server_restart_reloads_on_newer_started_at():
    polls = [{"data": {"status": "ok", "server_started_at": 105.0}}]
    result = _drive_wait_for_server_restart(polls, 100.0)
    assert result["reloads"] == 1
    assert result["polls"] == 1


@pytest.mark.skipif(not HAS_NODE, reason="node not on PATH")
def test_wait_for_server_restart_never_reloads_on_stale_started_at():
    polls = [{"data": {"status": "ok", "server_started_at": 100.0}}]
    result = _drive_wait_for_server_restart(polls, 100.0)
    assert result["reloads"] == 0
    assert result["polls"] >= 2
    assert result["status"]


@pytest.mark.skipif(not HAS_NODE, reason="node not on PATH")
def test_wait_for_server_restart_unknown_previous_waits_for_disconnect():
    polls = [
        {"throw": True},
        {"data": {"status": "ok", "server_started_at": 105.0}},
    ]
    result = _drive_wait_for_server_restart(polls, None)
    assert result["reloads"] == 1
    assert result["polls"] == 2


@pytest.mark.skipif(not HAS_NODE, reason="node not on PATH")
def test_restart_server_hands_ack_started_at_to_wait_helper():
    fn_src = _extract_js_function("restartServer")
    script = (
        "const vm = require('vm');\n"
        f"const fnSrc = {json.dumps(fn_src)};\n"
        "const status = { textContent: '', style: {} };\n"
        "const btn = { disabled: false, style: {} };\n"
        "let seen = '__unset__';\n"
        "const ctx = {\n"
        "  document: { getElementById: (id) => (id === 'restartServerStatus' ? status : btn) },\n"
        "  showConfirmDialog: async () => true,\n"
        "  t: (k) => k,\n"
        "  api: async () => ({ ok: true, status: 'restarting', server_started_at: 77.5 }),\n"
        "  _waitForServerRestart: (prev) => { seen = (typeof prev === 'undefined') ? '__undefined__' : prev; },\n"
        "  console: console,\n"
        "};\n"
        "vm.createContext(ctx);\n"
        "vm.runInContext(fnSrc, ctx);\n"
        "(async () => {\n"
        "  await ctx.restartServer();\n"
        "  console.log(JSON.stringify({ seen: seen }));\n"
        "})();\n"
    )
    result = _run_node(script)
    assert result["seen"] == 77.5
