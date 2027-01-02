"""Spec for the #6382 stacked UI stage on top of PR #6400 (fresh-session handoff).

The maintainer direction of 2026-12-03 asks for "the explicit handoff action and user-facing
announcement" as a separate stage next to the API PR, with the API/UI dependency identified in
both descriptions.

The action lives in the conversation actions menu (``static/sessions.js``), next to Duplicate,
because that menu is the app's uniform home for per-conversation actions. It posts the source id
to ``/api/session/handoff``, opens the created conversation and surfaces the announcement the
endpoint returns, so the user learns where the new conversation came from.

Both layers are measured: the shipped function is driven through Node with stubs, and the i18n
key set is checked in every locale (the app ships 15 bundles).
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.js_source_extract import extract_function

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSIONS_JS_PATH = REPO_ROOT / "static" / "sessions.js"
I18N_PATH = REPO_ROOT / "static" / "i18n.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

LOCALE_CODES = ["en", "it", "ja", "ru", "es", "de", "zh", "zh-Hant", "pt", "ko", "fr", "cs", "tr", "pl", "vi"]
HANDOFF_KEYS = ["session_handoff", "session_handoff_desc", "session_handoff_started", "session_handoff_failed"]
ENGLISH = {
    "session_handoff": "Start fresh with context",
    "session_handoff_desc": "New conversation that keeps this one's compressed context and latest exchange",
    "session_handoff_started": "Fresh conversation started from the compressed context",
    "session_handoff_failed": "Could not start a fresh conversation: ",
}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _run_handoff_action(api_result: dict) -> dict:
    sessions_js = _read(SESSIONS_JS_PATH)
    body = extract_function(sessions_js, "_appendSessionHandoffAction")
    harness = """
const calls=[];
const items=[];
const menu={appendChild:(node)=>items.push(node)};
function _buildSessionAction(label,desc,icon,onClick){return {label,desc,icon,onClick};}
function closeSessionActionMenu(){calls.push({closed:true});}
const t=(key)=>"t:"+key;
const ICONS={spark:"spark"};
const API_RESULT=__API_RESULT__;
async function api(path,opts){calls.push({api:path,body:opts&&opts.body});return JSON.parse(JSON.stringify(API_RESULT));}
async function loadSession(sid){calls.push({loadSession:sid});}
async function renderSessionList(){calls.push({renderSessionList:true});}
function showToast(msg,dur){calls.push({toast:msg,dur:dur||null});}
__BODY__
(async()=>{
  _appendSessionHandoffAction(menu,{session_id:"src-sid"});
  const item=items[0];
  const meta={count:items.length,label:item&&item.label,desc:item&&item.desc,icon:item&&item.icon};
  try{ await item.onClick(); }catch(err){ calls.push({threw:String(err&&err.message||err)}); }
  process.stdout.write(JSON.stringify({items:meta,calls:calls}));
})();
"""
    harness = harness.replace("__API_RESULT__", json.dumps(api_result)).replace("__BODY__", body)
    proc = subprocess.run(
        [NODE, "-"],
        input=harness,
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _locale_blocks() -> dict:
    src = _read(I18N_PATH)
    start = src.index("const LOCALES = {")
    parts = re.split(r"\n  '?([A-Za-z-]+)'?: \{", src[start:])
    blocks = {}
    for i in range(1, len(parts) - 1, 2):
        blocks[parts[i]] = parts[i + 1]
    return blocks


# ── the shipped action, driven through node ────────────────────────────────
def test_action_is_appended_to_the_conversation_menu():
    result = _run_handoff_action({"session": {"session_id": "new-sid"}, "announcement": "ANNOUNCEMENT"})
    assert result["items"]["count"] == 1
    assert result["items"]["label"] == "t:session_handoff"
    assert result["items"]["desc"] == "t:session_handoff_desc"


def test_action_posts_the_source_session_to_the_handoff_endpoint():
    result = _run_handoff_action({"session": {"session_id": "new-sid"}, "announcement": "ANNOUNCEMENT"})
    posts = [c for c in result["calls"] if c.get("api")]
    assert posts, result
    assert posts[0]["api"] == "/api/session/handoff"
    assert json.loads(posts[0]["body"])["session_id"] == "src-sid"
    assert "src-sid" not in posts[0]["api"]


def test_action_opens_the_created_conversation_and_refreshes_the_list():
    result = _run_handoff_action({"session": {"session_id": "new-sid"}, "announcement": "ANNOUNCEMENT"})
    loads = [c["loadSession"] for c in result["calls"] if "loadSession" in c]
    assert loads == ["new-sid"]
    assert any(c.get("renderSessionList") for c in result["calls"])


def test_action_surfaces_the_server_announcement():
    result = _run_handoff_action({"session": {"session_id": "new-sid"}, "announcement": "ANNOUNCEMENT"})
    toasts = [c["toast"] for c in result["calls"] if "toast" in c]
    assert toasts == ["ANNOUNCEMENT"]


def test_action_falls_back_to_the_translated_started_copy():
    result = _run_handoff_action({"session": {"session_id": "new-sid"}})
    toasts = [c["toast"] for c in result["calls"] if "toast" in c]
    assert toasts == ["t:session_handoff_started"]


def test_action_reports_the_server_refusal():
    sessions_js = _read(SESSIONS_JS_PATH)
    body = extract_function(sessions_js, "_appendSessionHandoffAction")
    harness = """
const calls=[];
const items=[];
const menu={appendChild:(node)=>items.push(node)};
function _buildSessionAction(label,desc,icon,onClick){return {label,desc,icon,onClick};}
function closeSessionActionMenu(){calls.push({closed:true});}
const t=(key)=>"t:"+key;
const ICONS={spark:"spark"};
async function api(){const err=new Error("Source session has no compressed context.");throw err;}
async function loadSession(sid){calls.push({loadSession:sid});}
async function renderSessionList(){calls.push({renderSessionList:true});}
function showToast(msg){calls.push({toast:msg});}
__BODY__
(async()=>{
  _appendSessionHandoffAction(menu,{session_id:"src-sid"});
  try{ await items[0].onClick(); }catch(err){ calls.push({threw:String(err&&err.message||err)}); }
  process.stdout.write(JSON.stringify({calls:calls}));
})();
""".replace("__BODY__", body)
    proc = subprocess.run(
        [NODE, "-"],
        input=harness,
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    toasts = [c["toast"] for c in result["calls"] if "toast" in c]
    assert toasts == ["t:session_handoff_failedSource session has no compressed context."]
    assert not any("loadSession" in c for c in result["calls"])


# ── wiring and copy ────────────────────────────────────────────────────────
def test_menu_builder_calls_the_handoff_action_for_writable_sessions():
    src = _read(SESSIONS_JS_PATH)
    menu_start = src.index("function _openSessionActionMenu(")
    nxt = re.search(r"\nfunction ", src[menu_start + 10:])
    menu_end = menu_start + 10 + nxt.start() if nxt else len(src)
    region = src[menu_start:menu_end]
    assert "_appendSessionHandoffAction(menu, session)" in region
    duplicate_at = region.index("_appendSessionDuplicateAction(menu, session)")
    handoff_at = region.index("_appendSessionHandoffAction(menu, session)")
    assert handoff_at > duplicate_at


def test_handoff_call_is_guarded_for_partial_module_harnesses():
    """The repo's menu harnesses extract this function without the whole module.

    ``tests/test_session_action_menu_focus.py`` builds the conversation menu from a stub set that
    does not include every appender; an unguarded call aborts the rest of the menu build there
    (no Pin item, extra repaint) and 42 of its node ids go red on CI. In the page the symbol is a
    hoisted declaration of this same file, so the guard is always true at runtime.
    """
    src = _read(SESSIONS_JS_PATH)
    start = src.index("function _openSessionActionMenu(")
    region = src[start:start + 40000]
    call_line = next(
        line for line in region.splitlines() if "_appendSessionHandoffAction(menu, session)" in line
    )
    assert "typeof _appendSessionHandoffAction==='function'" in call_line


def test_action_uses_translated_copy_only():
    body = extract_function(_read(SESSIONS_JS_PATH), "_appendSessionHandoffAction")
    assert "t('session_handoff')" in body
    assert "t('session_handoff_desc')" in body
    assert "t('session_handoff_failed')" in body
    assert "Start fresh" not in body


def test_every_locale_carries_the_handoff_keys():
    blocks = _locale_blocks()
    missing_locales = [code for code in LOCALE_CODES if code not in blocks]
    assert not missing_locales, missing_locales
    missing = []
    for code in LOCALE_CODES:
        for key in HANDOFF_KEYS:
            if not re.search(rf"\n    {key}: '[^']", blocks[code]):
                missing.append(f"{code}:{key}")
    assert not missing, missing


def test_english_copy_is_the_reviewed_wording():
    blocks = _locale_blocks()
    for key, expected in ENGLISH.items():
        found = re.search(rf"\n    {key}: '((?:[^'\\]|\\.)*)'", blocks["en"])
        assert found, key
        assert found.group(1).replace("\\'", "'").replace("\\\\", "\\") == expected
