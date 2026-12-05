"""Delegate visibility (api/delegation_live.py, /api/session/delegates, static/delegates.js)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from api import delegation_live as dl

REPO_ROOT = Path(__file__).resolve().parent.parent
PARENT = "parent_sid_1"


# ---------------------------------------------------------------------------
# Fixtures: a profile home shaped like the Agent writes it
# ---------------------------------------------------------------------------

def _write_manifest(home: Path, did: str, tasks: list[dict], *, completed: bool = False) -> Path:
    d = home / "cache" / "delegation" / "live" / did
    d.mkdir(parents=True, exist_ok=True)
    manifest = {
        "delegation_id": did,
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
        "task_count": len(tasks),
        "model": "test-model",
        "provider": None,
        "tasks": [
            {"index": i, "goal": t["goal"], "log": str(d / f"task-{i}.log"), "status": t.get("status", "running")}
            for i, t in enumerate(tasks)
        ],
    }
    if completed:
        manifest["completed"] = time.strftime("%Y-%m-%d %H:%M:%S")
    (d / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    for i, t in enumerate(tasks):
        (d / f"task-{i}.log").write_text(t.get("log", f"=== header ===\n10:00:00 start    | task {i}\n"), encoding="utf-8")
    return d


def _make_state_db(home: Path, *, ledger=(), children=(), empty_children=()) -> None:
    conn = sqlite3.connect(home / "state.db")
    conn.execute(
        "CREATE TABLE async_delegations (delegation_id TEXT PRIMARY KEY, origin_session TEXT NOT NULL,"
        " origin_ui_session_id TEXT NOT NULL DEFAULT '', parent_session_id TEXT, state TEXT NOT NULL,"
        " dispatched_at REAL NOT NULL, completed_at REAL, updated_at REAL NOT NULL, event_json TEXT,"
        " result_json TEXT, delivery_state TEXT NOT NULL DEFAULT 'pending')"
    )
    conn.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL, model_config TEXT,"
        " parent_session_id TEXT, started_at REAL NOT NULL)"
    )
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL,"
                 " content TEXT, timestamp REAL NOT NULL)")
    for row in ledger:
        conn.execute(
            "INSERT INTO async_delegations (delegation_id, origin_session, origin_ui_session_id, state,"
            " dispatched_at, completed_at, updated_at, result_json, delivery_state) VALUES (?,?,?,?,?,?,?,?,?)",
            row,
        )
    for child_id, parent, subagent_id in list(children) + list(empty_children):
        conn.execute(
            "INSERT INTO sessions VALUES (?, 'subagent', ?, ?, ?)",
            (child_id, json.dumps({"_delegate_from": parent, "_subagent_id": subagent_id}), parent, time.time()),
        )
    for child_id, _parent, _sub in children:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, 'user', 'goal', ?)",
                     (child_id, time.time()))
    conn.commit()
    conn.close()


def _tool_result(payload: dict) -> dict:
    return {"role": "tool", "name": "delegate_task", "tool_call_id": "call_1", "content": json.dumps(payload)}


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture
def no_registry(monkeypatch):
    """No Agent in this process: the registry source is unknown."""
    monkeypatch.setattr(dl, "_registry_records", lambda sid: ([], None))


@pytest.fixture
def fake_registry(monkeypatch):
    """Install a fake ``agent.subagents.registry`` holding live records."""
    records: dict = {}
    reg = types.ModuleType("agent.subagents.registry")
    reg._active_subagents_lock = threading.Lock()
    reg._active_subagents = records
    pkg_agent = types.ModuleType("agent")
    pkg_agent.__path__ = []
    pkg_sub = types.ModuleType("agent.subagents")
    pkg_sub.__path__ = []
    pkg_sub.registry = reg
    pkg_agent.subagents = pkg_sub
    monkeypatch.setitem(sys.modules, "agent", pkg_agent)
    monkeypatch.setitem(sys.modules, "agent.subagents", pkg_sub)
    monkeypatch.setitem(sys.modules, "agent.subagents.registry", reg)
    return records


def _child(home: Path, did: str, index: int, **attrs):
    child = types.SimpleNamespace(
        session_id=attrs.pop("session_id", f"child_{index}"),
        _live_transcript_path=str(home / "cache" / "delegation" / "live" / did / f"task-{index}.log"),
        **attrs,
    )
    return child


# ---------------------------------------------------------------------------
# Linking: exact sources only
# ---------------------------------------------------------------------------

def test_transcript_result_links_completed_delegation_with_tail_and_route(home, no_registry):
    _write_manifest(home, "deleg_aaaa1111", [
        {"goal": "Summarize the logs", "status": "completed",
         "log": "=== header ===\n10:00:00 start    | go\n10:00:05 final    | end status=completed\n"},
    ], completed=True)
    _make_state_db(home, children=[("child_x", PARENT, "sa-0-abc")])
    messages = [_tool_result({
        "delegation_id": "deleg_aaaa1111",
        "results": [{"task_index": 0, "status": "completed", "subagent_id": "sa-0-abc",
                     "route": {"backend": "profiles", "label": "research"}, "duration_seconds": 5.0}],
    })]
    out = dl.session_delegates(PARENT, home=home, messages=messages)
    assert out["status"] == "ok" and out["running"] == 0
    assert out["live_registry"] is None
    [d] = out["delegations"]
    assert d["delegation_id"] == "deleg_aaaa1111" and d["sources"] == ["transcript"]
    [t] = d["tasks"]
    assert t["goal"] == "Summarize the logs"
    assert t["status"] == "completed" and t["running"] is False
    assert t["route_label"] == "research"
    assert t["child_session_id"] == "child_x"
    assert "end status=completed" in t["tail"]["text"]
    assert t["profile"] is None and t["profile_source"] is None


def test_transcript_link_only_for_children_with_stored_messages(home, no_registry):
    """A reserved child row with no persisted turn cannot be opened yet: no link."""
    _write_manifest(home, "deleg_link0002", [{"goal": "a"}, {"goal": "b"}])
    _make_state_db(home, children=[("child_ready", PARENT, "sa-0-r")], empty_children=[("child_empty", PARENT, "sa-1-e")])
    messages = [_tool_result({"delegation_id": "deleg_link0002", "results": [
        {"task_index": 0, "status": "completed", "subagent_id": "sa-0-r"},
        {"task_index": 1, "status": "running", "subagent_id": "sa-1-e"}]})]
    t0, t1 = dl.session_delegates(PARENT, home=home, messages=messages)["delegations"][0]["tasks"]
    assert t0["child_session_id"] == "child_ready"
    assert t1["child_session_id"] is None


def test_unlinked_live_dirs_are_never_listed(home, no_registry):
    """A live dir in the same profile that no source links to this parent stays hidden."""
    _write_manifest(home, "deleg_other999", [{"goal": "someone else's work"}])
    _make_state_db(home)
    out = dl.session_delegates(PARENT, home=home, messages=[])
    assert out["delegations"] == [] and out["running"] == 0


def test_ledger_links_background_delegation_for_this_parent_only(home, no_registry):
    _write_manifest(home, "deleg_bg000001", [{"goal": "background job"}])
    _write_manifest(home, "deleg_bg000002", [{"goal": "other parent"}])
    now = time.time()
    _make_state_db(home, ledger=[
        ("deleg_bg000001", PARENT, PARENT, "running", now, None, now, None, "pending"),
        ("deleg_bg000002", "other", "other", "running", now, None, now, None, "pending"),
    ])
    out = dl.session_delegates(PARENT, home=home, messages=[])
    [d] = out["delegations"]
    assert d["delegation_id"] == "deleg_bg000001"
    assert d["background"] is True and d["state"] == "running"
    assert out["running"] == 1 and d["tasks"][0]["running"] is True


def test_registry_gives_live_status_exact_profile_and_child_session(home, fake_registry, monkeypatch):
    _write_manifest(home, "deleg_live0001", [{"goal": "task zero"}, {"goal": "task one"}])
    _make_state_db(home, children=[("child_live_1", PARENT, "sa-1")])
    target_home = home.parent / "root" / "profiles" / "alpha"
    monkeypatch.setattr(dl, "_profile_from_home", lambda h: "alpha" if h == target_home else None)
    fake_registry["sa-1"] = {
        "subagent_id": "sa-1", "delegation_id": "deleg_live0001", "status": "running",
        "started_at": time.time() - 12, "tool_count": 3, "model": "m", "owner_agent_session_id": PARENT,
        "agent": _child(home, "deleg_live0001", 1, session_id="child_live_1",
                        _delegate_profile_home=target_home, _delegate_route={"backend": "p", "label": "alpha"}),
    }
    fake_registry["sa-other"] = {
        "subagent_id": "sa-other", "delegation_id": "deleg_live0001", "status": "running",
        "owner_agent_session_id": "someone_else", "agent": _child(home, "deleg_live0001", 0),
    }
    out = dl.session_delegates(PARENT, home=home, messages=[])
    assert out["live_registry"] is True
    [d] = out["delegations"]
    assert d["sources"] == ["registry"]
    t0, t1 = d["tasks"]
    assert t1["live"] is True and t1["status"] == "running" and t1["tool_count"] == 3
    assert t1["profile"] == "alpha" and t1["profile_source"] == "live"
    assert t1["route_label"] == "alpha" and t1["child_session_id"] == "child_live_1"
    # task 0 has no live record of its own (the other record belongs to another owner)
    assert t0.get("live") is None and t0["profile"] is None


def test_manifest_only_running_with_silent_log_is_stale(home, no_registry):
    d = _write_manifest(home, "deleg_stale001", [{"goal": "abandoned"}])
    old = time.time() - dl.STALE_AFTER_SECONDS - 60
    os.utime(d / "task-0.log", (old, old))
    _make_state_db(home)
    messages = [_tool_result({"status": "dispatched", "delegation_id": "deleg_stale001"})]
    out = dl.session_delegates(PARENT, home=home, messages=messages)
    [deleg] = out["delegations"]
    assert deleg["background"] is True
    assert deleg["tasks"][0]["status"] == "stale" and out["running"] == 0


def test_missing_live_dir_still_reports_results_without_tail(home, no_registry):
    _make_state_db(home)
    messages = [_tool_result({"delegation_id": "deleg_pruned01",
                              "results": [{"task_index": 0, "status": "completed"}]})]
    out = dl.session_delegates(PARENT, home=home, messages=messages)
    [d] = out["delegations"]
    assert d["log_available"] is False
    assert d["tasks"][0]["status"] == "completed" and d["tasks"][0]["tail"] is None


def test_profile_from_home_names_only_exact_profile_homes(tmp_path, monkeypatch):
    """The unpatched resolver: a profile home, the root home, and anything else."""
    import api.profiles as profiles

    root = tmp_path / "hermes"
    (root / "profiles" / "research").mkdir(parents=True)

    def home_for(name):
        return root if name == "default" else root / "profiles" / name

    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", home_for)
    assert dl._profile_from_home(root / "profiles" / "research") == "research"
    assert dl._profile_from_home(str(root)) == "default"
    assert dl._profile_from_home(tmp_path / "elsewhere" / "profiles" / "research") is None
    assert dl._profile_from_home(root / "profiles" / "Bad Name") is None
    assert dl._profile_from_home(None) is None


def test_registry_profile_badge_end_to_end_without_patching_the_resolver(home, fake_registry, monkeypatch, tmp_path):
    import api.profiles as profiles

    root = tmp_path / "hermes"
    target = root / "profiles" / "writer"
    target.mkdir(parents=True)
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile",
                        lambda name: root if name == "default" else root / "profiles" / name)
    _write_manifest(home, "deleg_prof0001", [{"goal": "write it"}])
    _make_state_db(home)
    fake_registry["sa-0"] = {
        "subagent_id": "sa-0", "delegation_id": "deleg_prof0001", "status": "running",
        "owner_agent_session_id": PARENT,
        "agent": _child(home, "deleg_prof0001", 0, _delegate_profile_home=str(target),
                        _delegate_route={"backend": "profiles", "label": "Writer desk"}),
    }
    task = dl.session_delegates(PARENT, home=home, messages=[])["delegations"][0]["tasks"][0]
    assert task["profile"] == "writer" and task["profile_source"] == "live"
    assert task["route_label"] == "Writer desk"


# ---------------------------------------------------------------------------
# Fail closed: ids, paths, bounds
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_id", ["../escape", "a/b", "..", "", "x" * 97, "deleg id", "deleg\\x"])
def test_path_like_delegation_ids_are_dropped(home, no_registry, bad_id):
    _make_state_db(home)
    (home / "secret.txt").write_text("TOP SECRET", encoding="utf-8")
    messages = [_tool_result({"delegation_id": bad_id, "results": [{"task_index": 0, "status": "running"}]})]
    out = dl.session_delegates(PARENT, home=home, messages=messages)
    assert out["delegations"] == []


def test_symlinked_delegation_dir_cannot_leave_the_live_root(home, no_registry, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "manifest.json").write_text(json.dumps({"tasks": [{"index": 0, "goal": "leak"}]}), encoding="utf-8")
    (outside / "task-0.log").write_text("SECRET LINE\n", encoding="utf-8")
    root = home / "cache" / "delegation" / "live"
    root.mkdir(parents=True)
    try:
        os.symlink(outside, root / "deleg_link0001", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    _make_state_db(home)
    messages = [_tool_result({"delegation_id": "deleg_link0001",
                              "results": [{"task_index": 0, "status": "running"}]})]
    out = dl.session_delegates(PARENT, home=home, messages=messages)
    [d] = out["delegations"]
    assert d["log_available"] is False
    assert all(t["tail"] is None for t in d["tasks"])
    assert "SECRET" not in json.dumps(out) and "leak" not in json.dumps(out)


def test_task_indexes_from_results_are_bounded(home, no_registry):
    _make_state_db(home)
    messages = [_tool_result({"delegation_id": "deleg_bounds01", "results": [
        {"task_index": -1, "status": "x"}, {"task_index": 9999, "status": "x"},
        {"task_index": "../0", "status": "x"}, {"task_index": True, "status": "x"},
        {"task_index": 2, "status": "completed"},
    ]})]
    out = dl.session_delegates(PARENT, home=home, messages=messages)
    assert [t["index"] for t in out["delegations"][0]["tasks"]] == [2]


def test_tail_is_bounded_and_starts_on_a_line(home, no_registry):
    big = "".join(f"10:00:{i % 60:02d} tool     | line {i} " + "x" * 80 + "\n" for i in range(2000))
    _write_manifest(home, "deleg_big00001", [{"goal": "chatty", "log": big}])
    _make_state_db(home)
    messages = [_tool_result({"status": "dispatched", "delegation_id": "deleg_big00001"})]
    out = dl.session_delegates(PARENT, home=home, messages=messages)
    tail = out["delegations"][0]["tasks"][0]["tail"]
    assert tail["truncated"] is True
    assert len(tail["text"].encode("utf-8")) <= dl.TAIL_BYTES
    assert tail["text"].startswith("10:00:") and "line 1999" in tail["text"]


def test_only_recent_delegations_carry_tails(home, no_registry):
    _make_state_db(home)
    messages = []
    for n in range(dl.TAIL_DELEGATIONS + 2):
        did = f"deleg_many{n:04d}"
        _write_manifest(home, did, [{"goal": f"g{n}", "status": "completed"}], completed=True)
        messages.append(_tool_result({"delegation_id": did, "results": [{"task_index": 0, "status": "completed"}]}))
    out = dl.session_delegates(PARENT, home=home, messages=messages)
    ids = [d["delegation_id"] for d in out["delegations"]]
    assert ids[0] == f"deleg_many{dl.TAIL_DELEGATIONS + 1:04d}"  # newest first
    with_tail = [d for d in out["delegations"] if d["tasks"][0]["tail"] is not None]
    assert len(with_tail) == dl.TAIL_DELEGATIONS


def test_tail_and_goal_go_through_webui_redaction(home, no_registry, monkeypatch):
    import api.helpers as helpers

    monkeypatch.setattr(helpers, "_redact_text", lambda text, **kw: text.replace("hunter2", "[REDACTED]"))
    _write_manifest(home, "deleg_redact01", [{"goal": "use hunter2", "log": "10:00:00 tool | pw hunter2\n"}])
    _make_state_db(home)
    messages = [_tool_result({"status": "dispatched", "delegation_id": "deleg_redact01"})]
    text = json.dumps(dl.session_delegates(PARENT, home=home, messages=messages))
    assert "hunter2" not in text and "[REDACTED]" in text


def test_unreadable_state_db_and_registry_degrade_without_error(home, monkeypatch):
    (home / "state.db").write_text("not a database", encoding="utf-8")
    monkeypatch.setattr(dl, "_registry_records", lambda sid: ([], None))
    out = dl.session_delegates(PARENT, home=home, messages=None)
    assert out["status"] == "ok" and out["delegations"] == []


def test_legacy_delegation_cache_root_wins_when_populated(home):
    assert dl.live_root_for_home(home) == home / "cache" / "delegation" / "live"
    (home / "delegation_cache" / "live").mkdir(parents=True)
    assert dl.live_root_for_home(home) == home / "delegation_cache" / "live"


def test_module_is_read_only():
    src = (REPO_ROOT / "api" / "delegation_live.py").read_text(encoding="utf-8")
    for needle in ("write_text", "write_bytes", ".unlink(", "rmtree", "INSERT ", "UPDATE ", "DELETE ",
                   "steer", "interrupt", "open(path, \"w", "'w'"):
        assert needle not in src.replace("No stop, steer", ""), needle


# ---------------------------------------------------------------------------
# Route: ownership fails closed
# ---------------------------------------------------------------------------

class _Handler:
    def __init__(self):
        self.status = None
        self.body = None


@pytest.fixture
def route_env(monkeypatch, home):
    import api.routes as routes

    sent = {}

    def fake_j(handler, payload, status=200, **kw):
        sent["status"], sent["body"] = status, payload
        return True

    def fake_bad(handler, msg, status=400, **kw):
        sent["status"], sent["body"] = status, {"error": msg}
        return True

    monkeypatch.setattr(routes, "j", fake_j)
    monkeypatch.setattr(routes, "bad", fake_bad)
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "alpha")
    import api.models as models

    monkeypatch.setattr(models, "_get_profile_home", lambda name: home)
    monkeypatch.setattr(dl, "_registry_records", lambda sid: ([], None))
    _make_state_db(home)
    return routes, sent


def _call(routes, sid):
    from urllib.parse import urlparse

    return routes._handle_session_delegates(object(), urlparse(f"/api/session/delegates?session_id={sid}"))


def test_route_rejects_missing_unknown_and_unverifiable_sessions(route_env, monkeypatch):
    routes, sent = route_env
    _call(routes, "")
    assert sent["status"] == 400

    def raise_key(sid):
        raise KeyError(sid)

    monkeypatch.setattr(routes, "get_session_profile_readonly", raise_key)
    _call(routes, "nope")
    assert sent["status"] == 404

    def raise_value(sid):
        raise ValueError("unverifiable")

    monkeypatch.setattr(routes, "get_session_profile_readonly", raise_value)
    _call(routes, "weird")
    assert sent["status"] == 404


def test_route_refuses_another_profiles_session(route_env, monkeypatch):
    routes, sent = route_env
    monkeypatch.setattr(routes, "get_session_profile_readonly", lambda sid: "beta")
    monkeypatch.setattr(routes, "get_session", lambda sid: pytest.fail("must not load a foreign session"))
    _call(routes, PARENT)
    assert sent["status"] == 409 and sent["body"]["code"] == "session_profile_mismatch"


def test_route_serves_own_session_from_its_profile_home(route_env, monkeypatch, home):
    routes, sent = route_env
    _write_manifest(home, "deleg_route001", [{"goal": "route goal"}])
    monkeypatch.setattr(routes, "get_session_profile_readonly", lambda sid: "alpha")
    session = types.SimpleNamespace(messages=[_tool_result({"status": "dispatched", "delegation_id": "deleg_route001"})])
    monkeypatch.setattr(routes, "get_session", lambda sid: session)
    _call(routes, PARENT)
    assert sent["status"] == 200
    assert sent["body"]["delegations"][0]["tasks"][0]["goal"] == "route goal"


def test_route_is_registered_as_get():
    src = (REPO_ROOT / "api" / "routes.py").read_text(encoding="utf-8")
    assert 'if parsed.path == "/api/session/delegates":' in src
    assert src.count("return _handle_session_delegates(handler, parsed)") == 1


def _live_get(base_url, path):
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(base_url + path, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_live_delegates_endpoint(base_url):
    from tests.conftest import _post

    status, body = _live_get(base_url, "/api/session/delegates")
    assert status == 400, body
    status, body = _live_get(base_url, "/api/session/delegates?session_id=does_not_exist_123")
    assert status == 404, body
    status, body = _live_get(base_url, "/api/session/delegates?session_id=..%2F..%2Fetc")
    assert status == 404, body
    created = _post(base_url, "/api/session/new", {})
    sid = (created.get("session") or {}).get("session_id")
    assert sid, created
    status, body = _live_get(base_url, f"/api/session/delegates?session_id={sid}")
    assert status == 200, body
    assert body["session_id"] == sid and body["delegations"] == [] and body["running"] == 0


# ---------------------------------------------------------------------------
# Client: static/delegates.js through Node with a minimal DOM
# ---------------------------------------------------------------------------

NODE = shutil.which("node")
DELEGATES_JS = REPO_ROOT / "static" / "delegates.js"

_HARNESS = r"""
const fs=require('fs');
const src=fs.readFileSync(process.argv[2],'utf8');
function mkEl(tag){
  const el={tagName:tag,children:[],dataset:{},attrs:{},hidden:false,className:'',textContent:'',scrollTop:0,scrollHeight:100,clientHeight:100,
    classList:{set:new Set(),toggle(c,on){on?this.set.add(c):this.set.delete(c);},contains(c){return this.set.has(c);}},
    appendChild(c){this.children.push(c);return c;},
    replaceChildren(...c){this.children=c;},
    setAttribute(k,v){this.attrs[k]=String(v);},
    getAttribute(k){return this.attrs[k];},
    querySelectorAll(sel){const out=[];const want=sel.split('[')[0].split('.');const tag=want[0],cls=want[1];
      (function walk(n){for(const c of n.children){if((!tag||c.tagName===tag)&&(!cls||String(c.className).split(' ').includes(cls))&&(!sel.includes('[data-key]')||c.dataset.key))out.push(c);walk(c);}})(this);return out;},
    querySelector(sel){return this.querySelectorAll(sel)[0]||null;},
    contains(n){if(n===this)return true;return this.children.some(c=>c.contains&&c.contains(n));},
    focus(){ctx.document.activeElement=this;},
  };
  return el;
}
const strip=mkEl('div');
const timers=[];
const ctx={
  S:{session:{session_id:'p1'}},
  calls:[],responses:[],
  document:{getElementById:id=>id==='delegatesStrip'?strip:null,createElement:mkEl,activeElement:null},
  setTimeout:(fn,ms)=>{timers.push({fn,ms});return timers.length;},
  clearTimeout:()=>{},
  t:(k,...a)=>k+(a.length?':'+a.join(','):''),
  loadSession:(sid,opts)=>ctx.calls.push('load:'+sid+(opts&&opts.skipLineageResolve?':exact':'')),
  Date, Math, Number, String, Object, Array, encodeURIComponent, Promise, console,
};
ctx.api=async(path,opts)=>{ctx.calls.push(path);const r=ctx.responses.shift();if(r instanceof Error)throw r;return r;};
const vm=require('vm');vm.createContext(ctx);vm.runInContext(src+'\n;globalThis.__d={refreshDelegatesStrip,syncDelegatesStripSession,_renderDelegatesStrip};',ctx);
function texts(n,acc=[]){if(n.textContent)acc.push(n.textContent);for(const c of n.children)texts(c,acc);return acc;}
function find(n,cls){const out=[];(function w(x){for(const c of x.children){if(String(c.className).split(' ').includes(cls))out.push(c);w(c);}})(n);return out;}
(async()=>{
  const scenario=process.argv[3];
  const d=ctx.__d;
  const running={session_id:'p1',running:1,live_registry:true,poll_after_ms:3000,delegations:[{delegation_id:'deleg_1',background:false,started_at:Date.now()/1000-30,tasks:[
    {index:0,goal:'Build report',status:'running',running:true,profile:'alpha',route_label:'alpha',child_session_id:'child_1',started_at:Date.now()/1000-30,tail:{text:'l1\nl2\nlast line',truncated:false}},
    {index:1,goal:'Check docs',status:'completed',running:false,profile:null,route_label:'research',duration_seconds:12,tail:{text:'done',truncated:false}},
  ]}]};
  const idle={session_id:'p1',running:0,live_registry:true,delegations:[{delegation_id:'deleg_1',tasks:[{index:0,goal:'Build report',status:'completed',running:false,tail:null}]}]};
  const empty={session_id:'p1',running:0,live_registry:true,delegations:[]};
  const out={};
  if(scenario==='render'){
    ctx.responses.push(running);
    await d.refreshDelegatesStrip('p1');
    out.calls=ctx.calls.slice();out.hidden=strip.hidden;out.texts=texts(strip);
    out.tails=find(strip,'delegate-tail').map(p=>p.textContent);
    out.timers=timers.map(t=>t.ms);
    out.running=strip.classList.contains('is-running');
    find(strip,'delegate-open')[0].onclick();out.afterOpen=ctx.calls.slice(-1)[0];
  }else if(scenario==='stops'){
    ctx.responses.push(running,idle);
    await d.refreshDelegatesStrip('p1');const afterFirst=timers.length;
    await timers[0].fn();await new Promise(r=>setImmediate(r));
    out.afterFirst=afterFirst;out.afterSecond=timers.length;out.calls=ctx.calls.length;
  }else if(scenario==='watch'){
    ctx.responses.push(empty,empty);
    await d.refreshDelegatesStrip('p1',{watch:true});out.watchTimers=timers.length;out.hidden=strip.hidden;
    await d.refreshDelegatesStrip('p1',{stopWatch:true});out.afterStop=timers.length;
  }else if(scenario==='switch'){
    ctx.responses.push(running);
    await d.refreshDelegatesStrip('p1');out.shownBefore=!strip.hidden;
    ctx.S.session=null;d.syncDelegatesStripSession();out.hiddenAfterLeave=strip.hidden;
    // A late response for a session that is no longer open is ignored.
    ctx.S.session={session_id:'p2'};
    let resolve;ctx.api=()=>new Promise(r=>{resolve=r;});
    const pending=d.refreshDelegatesStrip('p2');ctx.S.session={session_id:'p3'};resolve(running);await pending;
    out.hiddenAfterStale=strip.hidden;
    out.foreignIgnored=(await d.refreshDelegatesStrip('other'))===undefined && strip.hidden;
  }else if(scenario==='inflight-switch'){
    // A poll for p1 is still in flight when the window opens p2: p2 must still be fetched.
    const pending=[];ctx.api=(path)=>{ctx.calls.push(path);return new Promise(r=>pending.push(r));};
    const first=d.refreshDelegatesStrip('p1');
    ctx.S.session={session_id:'p2'};d.syncDelegatesStripSession();
    out.calls=ctx.calls.slice();
    pending[0](running);await first;
    pending[1]({...running,session_id:'p2'});await new Promise(r=>setImmediate(r));
    out.shown=!strip.hidden;out.timers=timers.length;
  }else if(scenario==='queued'){
    // The turn ends while a poll that captured an empty snapshot is in flight:
    // one follow-up fetch must run, and its result is what the strip shows.
    const pending=[];ctx.api=(path)=>{ctx.calls.push(path);return new Promise(r=>pending.push(r));};
    const first=d.refreshDelegatesStrip('p1',{watch:true});
    const second=d.refreshDelegatesStrip('p1',{stopWatch:true});
    const third=d.refreshDelegatesStrip('p1');
    out.callsDuring=ctx.calls.length;
    await second;await third;
    pending[0](empty);
    for(let i=0;i<5;i++) await new Promise(r=>setImmediate(r));
    out.callsAfterFirst=ctx.calls.length;
    out.hiddenAfterFirst=strip.hidden;
    if(pending[1]) pending[1](idle);
    await first;
    out.calls=ctx.calls.length;out.shown=!strip.hidden;out.texts=texts(strip);out.timers=timers.length;
  }else if(scenario==='keep-place'){
    ctx.responses.push(running,running);
    await d.refreshDelegatesStrip('p1');
    const body=find(strip,'delegates-body')[0];body.scrollTop=57;
    const link=find(strip,'delegate-open')[0];link.focus();
    await d.refreshDelegatesStrip('p1');
    const body2=find(strip,'delegates-body')[0];const link2=find(strip,'delegate-open')[0];
    out.rebuilt=body2!==body&&link2!==link;
    out.scroll=body2.scrollTop;
    out.focusIsNewLink=ctx.document.activeElement===link2;
    out.focusKey=link2.dataset.focusKey;
    // Focus outside the strip is left alone.
    const outside=mkEl('input');ctx.document.activeElement=outside;
    ctx.responses.push(running);await d.refreshDelegatesStrip('p1');
    out.outsideKept=ctx.document.activeElement===outside;
  }else if(scenario==='error'){
    ctx.responses.push(new Error('offline'));
    await d.refreshDelegatesStrip('p1');out.hidden=strip.hidden;out.timers=timers.length;
  }
  process.stdout.write(JSON.stringify(out));
})().catch(e=>{console.error(e);process.exit(1);});
"""


def _run_client(tmp_path, scenario):
    if not NODE:
        pytest.skip("node not available")
    harness = tmp_path / "harness.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    proc = subprocess.run([NODE, str(harness), str(DELEGATES_JS), scenario],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_client_renders_status_profile_route_tail_and_open_link(tmp_path):
    out = _run_client(tmp_path, "render")
    assert out["calls"] == ["/api/session/delegates?session_id=p1"]
    assert out["hidden"] is False and out["running"] is True
    texts = out["texts"]
    assert "delegates_title" in texts and "delegates_running:1" in texts
    assert "Build report" in texts and "Check docs" in texts
    assert "delegates_ran_as:alpha" in texts          # exact profile wins over the label
    assert "delegates_route:research" in texts        # label only when no exact profile
    assert not any(t.startswith("delegates_route:alpha") for t in texts)
    # Running tasks show their tail; finished ones keep it collapsed.
    assert out["tails"] == ["l1\nl2\nlast line"]
    assert out["timers"] == [3000]                    # polls while running
    assert out["afterOpen"] == "load:child_1:exact"


def test_client_stops_polling_when_nothing_runs(tmp_path):
    out = _run_client(tmp_path, "stops")
    assert out["afterFirst"] == 1 and out["afterSecond"] == 1 and out["calls"] == 2


def test_client_watches_after_delegate_call_until_turn_ends(tmp_path):
    out = _run_client(tmp_path, "watch")
    assert out["watchTimers"] == 1 and out["hidden"] is True
    assert out["afterStop"] == 1  # no new timer after stopWatch with nothing running


def test_client_is_scoped_to_the_open_session(tmp_path):
    out = _run_client(tmp_path, "switch")
    assert out["shownBefore"] is True and out["hiddenAfterLeave"] is True
    assert out["hiddenAfterStale"] is True and out["foreignIgnored"] is True


def test_client_fetches_new_session_while_old_request_is_in_flight(tmp_path):
    out = _run_client(tmp_path, "inflight-switch")
    assert out["calls"] == ["/api/session/delegates?session_id=p1", "/api/session/delegates?session_id=p2"]
    assert out["shown"] is True and out["timers"] == 1


def test_client_hides_and_does_not_poll_on_error(tmp_path):
    out = _run_client(tmp_path, "error")
    assert out["hidden"] is True and out["timers"] == 0


def test_client_has_no_control_actions_and_no_html_injection():
    src = DELEGATES_JS.read_text(encoding="utf-8")
    assert "innerHTML" not in src and "insertAdjacentHTML" not in src
    assert "method:'POST'" not in src and 'method:"POST"' not in src
    for word in ("steer", "/stop", "interrupt", "cancel"):
        assert word not in src.lower().replace("no stop or steer", ""), word


def test_client_wiring():
    html = (REPO_ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="delegatesStrip"' in html
    assert html.index('src="static/messages.js?v=__WEBUI_VERSION__"') < html.index('src="static/delegates.js?v=__WEBUI_VERSION__"')
    assert html.index('id="delegatesStrip"') < html.index('id="composerWrap"')
    assert "'./static/delegates.js' + VQ" in (REPO_ROOT / "static" / "sw.js").read_text(encoding="utf-8")
    ui = (REPO_ROOT / "static" / "ui.js").read_text(encoding="utf-8")
    body = ui[ui.index("function syncTopbar(){"):][:300]
    assert "syncDelegatesStripSession()" in body
    msgs = (REPO_ROOT / "static" / "messages.js").read_text(encoding="utf-8")
    tool_start = msgs[msgs.index("source.addEventListener('tool',e=>{"):][:600]
    tool_done = msgs[msgs.index("source.addEventListener('tool_complete',e=>{"):][:600]
    assert "d.name==='delegate_task'&&typeof delegatesWatchStarted==='function') delegatesWatchStarted(activeSid);" in tool_start
    assert "d.name==='delegate_task'&&typeof refreshDelegatesStrip==='function') refreshDelegatesStrip(activeSid);" in tool_done
    assert "typeof delegatesTurnEnded==='function') delegatesTurnEnded(activeSid);" in msgs
    js = DELEGATES_JS.read_text(encoding="utf-8")
    assert "function delegatesWatchStarted(sid){ return refreshDelegatesStrip(sid,{watch:true}); }" in js
    assert "function delegatesTurnEnded(sid){ return refreshDelegatesStrip(sid,{stopWatch:true}); }" in js


def test_i18n_keys_in_every_locale():
    src = (REPO_ROOT / "static" / "i18n.js").read_text(encoding="utf-8")
    js = DELEGATES_JS.read_text(encoding="utf-8")
    import re as _re

    used = set(_re.findall(r"t\('(delegates_[a-z_]+)'", js)) | {"delegates_status_running", "delegates_status_stale"}
    locales = src.count("sessions_profile_all:")
    for key in used:
        assert src.count(f"{key}:") == locales, key


def test_client_open_transcript_targets_the_child_exactly(tmp_path):
    # A child of a compressed conversation must not fold into the parent lineage.
    out = _run_client(tmp_path, "render")
    assert out["afterOpen"] == "load:child_1:exact"


def test_client_refresh_during_inflight_request_queues_one_followup(tmp_path):
    out = _run_client(tmp_path, "queued")
    assert out["callsDuring"] == 1          # one request at a time
    assert out["callsAfterFirst"] == 2      # the turn-end refresh is not dropped...
    assert out["calls"] == 2                # ...and is queued once, not per caller
    assert out["shown"] is True and "Build report" in out["texts"]
    assert out["timers"] == 0               # idle and watch stopped: polling ends


def test_client_refresh_keeps_scroll_and_focus(tmp_path):
    out = _run_client(tmp_path, "keep-place")
    assert out["rebuilt"] is True
    assert out["scroll"] == 57
    assert out["focusIsNewLink"] is True and out["focusKey"] == "open:deleg_1:0"
    assert out["outsideKept"] is True
