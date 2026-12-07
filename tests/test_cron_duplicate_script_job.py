"""Duplicating a script-only (no_agent) cron job keeps it a script job.

Before the fix the Duplicate form for a script job had no prompt field, so
Save POSTed ``/api/crons/create`` with ``prompt: ''`` and no script: the
route rejected it ("Missing required field(s): prompt") and, even if it had
not, ``create_job`` would have built an empty agent job instead of a copy.
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PANELS_JS = (ROOT / "static" / "panels.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


class _JSONHandler:
    def __init__(self):
        self.status = None
        self.wfile = io.BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, *_args):
        pass

    def end_headers(self):
        pass


def _payload(handler):
    return json.loads(handler.wfile.getvalue().decode("utf-8"))


def _install_fake_cron(monkeypatch, calls):
    created = {"id": "job-copy", "name": "Nightly (copy)"}
    cron_pkg = types.ModuleType("cron")
    cron_pkg.__path__ = []
    cron_jobs = types.ModuleType("cron.jobs")
    cron_jobs.create_job = lambda **kwargs: calls.append(("create", kwargs)) or {**created, **kwargs}
    cron_jobs.update_job = lambda job_id, updates: calls.append(("update", job_id, updates)) or {**created, **updates}
    monkeypatch.setitem(sys.modules, "cron", cron_pkg)
    monkeypatch.setitem(sys.modules, "cron.jobs", cron_jobs)


def test_create_accepts_script_job_without_prompt(monkeypatch):
    import api.routes as routes

    calls = []
    _install_fake_cron(monkeypatch, calls)
    handler = _JSONHandler()
    routes._handle_cron_create(handler, {
        "prompt": "",
        "schedule": "0 3 * * *",
        "name": "Nightly (copy)",
        "no_agent": True,
        "script": "backup.sh",
        "workdir": "/srv/data",
    })

    assert handler.status == 200, _payload(handler)
    kind, kwargs = calls[0]
    assert kind == "create"
    assert kwargs["no_agent"] is True
    assert kwargs["script"] == "backup.sh"
    assert kwargs["workdir"] == "/srv/data"
    assert kwargs["prompt"] == ""
    assert _payload(handler)["job"]["no_agent"] is True


def test_create_script_job_requires_script(monkeypatch):
    import api.routes as routes

    calls = []
    _install_fake_cron(monkeypatch, calls)
    handler = _JSONHandler()
    routes._handle_cron_create(handler, {"prompt": "", "schedule": "0 3 * * *", "no_agent": True})

    assert handler.status == 400
    assert "script" in _payload(handler)["error"]
    assert calls == []


def test_agent_job_create_still_requires_prompt_and_sends_no_script_kwargs(monkeypatch):
    import api.routes as routes

    calls = []
    _install_fake_cron(monkeypatch, calls)
    handler = _JSONHandler()
    routes._handle_cron_create(handler, {"prompt": "", "schedule": "0 3 * * *", "script": "x.sh"})
    assert handler.status == 400
    assert "prompt" in _payload(handler)["error"]

    handler = _JSONHandler()
    routes._handle_cron_create(handler, {"prompt": "ping", "schedule": "0 3 * * *"})
    assert handler.status == 200
    kwargs = calls[0][1]
    assert not {"no_agent", "script", "workdir"} & set(kwargs)


def _extract_function(src: str, name: str) -> str:
    marker = f"function {name}("
    start = src.find(marker)
    assert start >= 0, f"{name} not found"
    if src[max(0, start - 6):start] == "async ":
        start -= 6
    open_brace = src.find("{", src.find(")", start))
    depth = 0
    for idx in range(open_brace, len(src)):
        if src[idx] == "{":
            depth += 1
        elif src[idx] == "}":
            depth -= 1
            if depth == 0:
                return src[start: idx + 1]
    raise AssertionError(f"{name} closing brace not found")


_HARNESS = r"""
const els = {};
function el(id, props){ els[id] = Object.assign({id, style:{}, textContent:''}, props||{}); return els[id]; }
function $(id){ return els[id] || null; }
function t(k){ return k; }
function showToast(){}
function _cronModelBareName(m){ return m; }
const creates = [];
let _cronList = [];
let _cronLoadGeneration = 0, _cronAcceptedLoadGeneration = 0, _cronLatestLoadSettled = Promise.resolve();
let _currentPanel = 'tasks', _cronMode = 'create', _currentCronDetailKey = 'k';
let _editingCronId = null, _cronModelPickerTouched = false, _cronSelectedSkills = [];
let _cronIsDuplicate, _cronPreFormDetail;
async function api(url, opts){
  if (url === '/api/crons/create') { creates.push(JSON.parse(opts.body)); return {job:{id:'copy'}}; }
  throw new Error('unexpected ' + url);
}
async function loadCrons(){ _cronList = [{id:'copy'}]; return {jobs:_cronList}; }
function openCronDetail(){}
function _clearCronDetail(){}
__SAVE__
async function run(isDuplicate){
  el('cronFormName', {value:'Nightly (copy)'});
  el('cronFormSchedule', {value:'0 3 * * *'});
  el('cronFormDeliver', {value:'local'});
  el('cronFormError', {});
  if (!isDuplicate) el('cronFormPrompt', {value:'fresh prompt'}); else delete els.cronFormPrompt;
  _cronIsDuplicate = isDuplicate;
  _cronPreFormDetail = {id:'orig', no_agent:true, script:'backup.sh', workdir:'/srv/data'};
  await saveCronForm();
}
(async () => {
  await run(true);
  await run(false);
  console.log(JSON.stringify({creates}));
})();
"""


def test_duplicate_of_script_job_posts_script_fields():
    if NODE is None:
        pytest.skip("node not on PATH")
    script = _HARNESS.replace("__SAVE__", _extract_function(PANELS_JS, "saveCronForm"))
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
        fh.write(script)
        path = fh.name
    out = subprocess.run([NODE, path], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    creates = json.loads(out.stdout.strip().splitlines()[-1])["creates"]

    duplicate, fresh = creates
    assert duplicate["no_agent"] is True
    assert duplicate["script"] == "backup.sh"
    assert duplicate["workdir"] == "/srv/data"
    assert duplicate["enabled"] is False
    # "New job" opened while a script job's detail was showing is an agent job.
    assert fresh["prompt"] == "fresh prompt"
    assert not {"no_agent", "script", "workdir"} & set(fresh)
