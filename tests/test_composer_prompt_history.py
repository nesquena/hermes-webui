"""#8665: ArrowUp/ArrowDown recall prompts sent in this chat.

The fast cases drive the real helpers from static/boot.js in Node. The browser
cases use the real page, textarea and keydown/input listeners in Chromium.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BOOT_JS = (REPO_ROOT / "static" / "boot.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _helpers_src() -> str:
    start = BOOT_JS.index("// Prompt history (#8665):")
    end = BOOT_JS.index("$('msg').addEventListener('keydown'", start)
    return BOOT_JS[start:end]


_SCENARIO = r"""
let _imeComposing=false;
const S={session:{session_id:'s1'}, messages:[
  {role:'user', content:'first prompt'},
  {role:'assistant', content:'ok'},
  {role:'user', content:'second\nprompt'},
  {role:'assistant', content:'ok'},
  {role:'user', content:'second\nprompt'},
  {role:'user', content:'wake', _source:'delegation_wakeup'},
  {role:'user', content:'third prompt'},
]};
function msgContent(m){let c=m.content||'';if(Array.isArray(c))c=c.filter(p=>p&&p.type==='text').map(p=>p.text||'').join('').trim();return String(c).trim();}
function _messageIsRenderable(m){
  if(!m||!m.role||m.role==='tool') return false;
  if(m._source==='delegation_wakeup') return false;
  return !!msgContent(m);
}
let resizes=0, updates=0;
function autoResize(){resizes++;}
function updateSendBtn(){updates++;}
const el={value:'', selectionStart:0, selectionEnd:0,
  setSelectionRange(a,b){this.selectionStart=a;this.selectionEnd=b;}};
function key(k, extra={}){
  let prevented=false;
  const e={key:k, shiftKey:false, altKey:false, ctrlKey:false, metaKey:false, isComposing:false,
    preventDefault(){prevented=true;}, ...extra};
  const handled=_handlePromptHistoryKey(e, el);
  return {handled, prevented, value:el.value, caret:el.selectionStart};
}
function caret(n){el.selectionStart=el.selectionEnd=n;}
_promptHistoryFitsOneVisualLine=function(el,value){return String(value||'').indexOf('\n')===-1;};
const out={};
// Empty composer: Up walks newest -> older, deduping repeats and skipping wake-ups.
out.up1=key('ArrowUp');
out.up2=key('ArrowUp');
// While browsing a multiline prompt, Up at the end keeps native caret movement.
out.upAtEndMultiline=key('ArrowUp');
caret(0);
out.up3=key('ArrowUp');
out.upAtOldest=key('ArrowUp');
// Down walks newer and past the newest restores the empty draft.
out.down1=key('ArrowDown');
out.down2=key('ArrowDown');
out.downToDraft=key('ArrowDown');
out.downPastDraft=key('ArrowDown');
// From a typed draft at caret 0, Up recalls; Down brings the draft back.
el.value='half typed'; caret(0);
out.upFromDraft=key('ArrowUp');
out.downToTypedDraft=key('ArrowDown');
// A real edit ends browsing: Down no longer restores the old draft.
caret(0); key('ArrowUp');
el.value='third prompt edited'; _endPromptHistory(); caret(el.value.length);
out.downAfterEdit=key('ArrowDown');
// Arrows inside a draft, a selection, modifiers and IME stay native.
el.value='mid text'; caret(3);
out.upMidDraft=key('ArrowUp');
el.value='third prompt'; caret(0); el.selectionEnd=2;
out.upWithSelection=key('ArrowUp');
el.value=''; caret(0);
out.shiftUp=key('ArrowUp', {shiftKey:true});
out.altUp=key('ArrowUp', {altKey:true});
out.ctrlUp=key('ArrowUp', {ctrlKey:true});
out.metaUp=key('ArrowUp', {metaKey:true});
out.imeUp=key('ArrowUp', {isComposing:true});
_imeComposing=true;
out.imeFlagUp=key('ArrowUp');
_imeComposing=false;
// No sent prompts: nothing to recall.
S.messages=[]; _promptHistory=null; el.value=''; caret(0);
out.upEmptyChat=key('ArrowUp');
// A shortened transcript (Undo/reload) keeps the draft and rebinds the list.
S.messages=[]; _promptHistory=null; el.value='draft2'; caret(0);
for(let i=1;i<=4;i++) S.messages.push({role:'user',content:'p'+i},{role:'assistant',content:'a'+i});
key('ArrowUp'); key('ArrowUp'); key('ArrowUp'); key('ArrowUp');
out.beforeShrink=el.value;
S.messages=S.messages.slice(0,4); // p1, a1, p2, a2
caret(el.value.length);
out.upAfterShrink=key('ArrowUp');
out.downAfterShrink=key('ArrowDown');
out.downAfterShrinkTwice=key('ArrowDown');
// A chat switch invalidates browse state.
S.messages=[{role:'user',content:'p1'},{role:'user',content:'p2'}]; _promptHistory=null;
el.value=''; caret(0); key('ArrowUp');
S.session={session_id:'s2'}; caret(el.value.length);
out.downAfterSwitch=key('ArrowDown');
console.log(JSON.stringify(out));
"""


def _run_scenario():
    src = _helpers_src() + "\n" + _SCENARIO
    res = subprocess.run([NODE, "-e", src], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_keys_walk_the_chat_history_and_restore_the_draft():
    out = _run_scenario()
    assert out["up1"] == {"handled": True, "prevented": True, "value": "third prompt", "caret": len("third prompt")}
    assert out["up2"]["value"] == "second\nprompt"
    assert out["upAtEndMultiline"]["handled"] is False
    assert out["upAtEndMultiline"]["value"] == "second\nprompt"
    assert out["up3"]["value"] == "first prompt"
    assert out["upAtOldest"]["value"] == "first prompt"
    assert out["down1"]["value"] == "second\nprompt"
    assert out["down2"]["value"] == "third prompt"
    assert out["downToDraft"] == {"handled": True, "prevented": True, "value": "", "caret": 0}
    assert out["downPastDraft"]["handled"] is False


def test_draft_is_preserved_and_edits_end_browsing():
    out = _run_scenario()
    assert out["upFromDraft"]["value"] == "third prompt"
    assert out["downToTypedDraft"]["value"] == "half typed"
    assert out["downToTypedDraft"]["caret"] == len("half typed")
    assert out["downAfterEdit"]["handled"] is False


def test_native_editing_and_other_keys_are_left_alone():
    out = _run_scenario()
    assert out["upMidDraft"]["handled"] is False
    assert out["upWithSelection"]["handled"] is False
    for key in ("shiftUp", "altUp", "ctrlUp", "metaUp", "imeUp", "imeFlagUp", "upEmptyChat"):
        assert out[key]["handled"] is False, key
        assert out[key]["prevented"] is False, key


def test_shortened_or_switched_history_never_inserts_undefined():
    out = _run_scenario()
    assert out["beforeShrink"] == "p1"
    assert out["upAfterShrink"]["handled"] is True
    assert out["upAfterShrink"]["value"] == "p2"
    assert out["downAfterShrink"]["value"] == "draft2"
    assert out["downAfterShrinkTwice"]["handled"] is False
    assert out["downAfterSwitch"]["handled"] is False


def test_history_is_dispatched_after_the_slash_dropdown_branch():
    start = BOOT_JS.index("$('msg').addEventListener('keydown',e=>{")
    block = BOOT_JS[start:start + 4000]
    dropdown = block.index("if(dropdownOpen){")
    history = block.index("_handlePromptHistoryKey(e, $('msg'))) return;")
    send = block.index("if(e.key==='Enter'){")
    assert dropdown < history < send


# ── Browser coverage: real page, real textarea, real listeners ───────────────

_BROWSER_ARGS = ["--no-sandbox", "--disable-dev-shm-usage"]
_FIXTURE = [
    {"role": "user", "content": "[Workspace::v1: /tmp/proj]\nfirst prompt"},
    {"role": "assistant", "content": "ok"},
    {"role": "user", "content": "second\nprompt"},
    {"role": "assistant", "content": "ok"},
    {"role": "user", "content": "second\nprompt"},
    {"role": "user", "content": "wake", "_source": "delegation_wakeup"},
    {"role": "user", "content": "[context compaction]\nsummary"},
    {"role": "user", "content": "[your active task list was preserved across context compression]\ntasks"},
    {"role": "user", "content": "[System: continue exactly where you left off]", "recovery_control": True},
    {"role": "user", "content": "Background wakeup body", "_source": "process_wakeup"},
    {"role": "user", "content": "third prompt\n\n[Attached files: note.txt]"},
]
_LONG = " ".join(f"word{i:04d}" for i in range(200))


@pytest.fixture
def page():
    pw = pytest.importorskip("playwright.sync_api")
    from tests._pytest_port import BASE

    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=_BROWSER_ARGS)
        context = browser.new_context(viewport={"width": 1400, "height": 900})
        pg = context.new_page()
        pg.goto(BASE + "/", wait_until="domcontentloaded")
        pg.wait_for_function(
            "() => typeof S !== 'undefined' && S._bootReady === true", timeout=15000
        )
        pg.wait_for_function(
            "() => typeof _handlePromptHistoryKey === 'function'", timeout=15000
        )
        # Keep a real server session so draft writes in the lifecycle cases land.
        pg.evaluate("async () => { if (!S.session) await newSession(); }")
        yield pg
        context.close()
        browser.close()


_SETUP = r"""
(messages) => {
  S.messages = messages;
  _promptHistory = null;
  const el = $('msg');
  el.value = '';
  el.focus();
  el.setSelectionRange(0, 0);
}
"""


def _state(pg):
    return pg.evaluate(
        "() => ({value: $('msg').value, caret: $('msg').selectionStart})"
    )


def _press(pg, key, count=1):
    for _ in range(count):
        pg.keyboard.press(key)
    return _state(pg)


def test_browser_recalls_chat_prompts_and_restores_draft(page):
    page.evaluate(_SETUP, _FIXTURE)
    assert _press(page, "ArrowUp") == {"value": "third prompt", "caret": len("third prompt")}
    assert _press(page, "ArrowUp")["value"] == "second\nprompt"
    # While browsing a multiline prompt, Up at its end keeps native caret movement.
    native_up = _press(page, "ArrowUp")
    assert native_up["value"] == "second\nprompt"
    assert native_up["caret"] < len("second\nprompt")
    page.evaluate("() => $('msg').setSelectionRange(0, 0)")
    assert _press(page, "ArrowUp")["value"] == "first prompt"
    assert _press(page, "ArrowUp")["value"] == "first prompt"
    assert _press(page, "ArrowDown")["value"] == "second\nprompt"
    assert _press(page, "ArrowDown")["value"] == "third prompt"
    assert _press(page, "ArrowDown") == {"value": "", "caret": 0}
    assert _press(page, "ArrowDown")["value"] == ""


def test_browser_recall_appends_typing_at_the_end_and_ends_browsing(page):
    page.evaluate(_SETUP, _FIXTURE)
    page.evaluate("() => { const el=$('msg'); el.value='half typed'; el.setSelectionRange(0,0); }")
    assert _press(page, "ArrowUp")["value"] == "third prompt"
    page.keyboard.type(" more")
    assert _state(page)["value"] == "third prompt more"
    # The real input listener ended browsing; Down must not restore the old draft.
    assert _press(page, "ArrowDown")["value"] == "third prompt more"
    # At caret 0 in a non-empty composer Up starts browsing and Down restores.
    page.evaluate("() => { $('msg').value='draft X'; $('msg').dispatchEvent(new Event('input',{bubbles:true})); $('msg').setSelectionRange(0,0); }")
    assert _press(page, "ArrowUp")["value"] == "third prompt"
    assert _press(page, "ArrowDown")["value"] == "draft X"


def test_browser_arrows_inside_a_draft_stay_native(page):
    page.evaluate(_SETUP, _FIXTURE)
    page.evaluate(
        "() => { const el=$('msg'); el.value='line one\\nline two'; el.setSelectionRange(el.value.length, el.value.length); }"
    )
    before = _state(page)
    after = _press(page, "ArrowUp")
    assert after["value"] == before["value"]
    assert after["caret"] < before["caret"]
    # A selection range keeps the native arrow too.
    page.evaluate("() => { const el=$('msg'); el.value='third prompt'; el.setSelectionRange(0, 4); }")
    assert _press(page, "ArrowUp")["value"] == "third prompt"


def test_browser_shortened_history_keeps_draft_and_never_inserts_undefined(page):
    page.evaluate(_SETUP, _FIXTURE)
    page.evaluate("() => { const el=$('msg'); el.value='draft2'; el.setSelectionRange(0,0); }")
    assert _press(page, "ArrowUp")["value"] == "third prompt"
    assert _press(page, "ArrowUp")["value"] == "second\nprompt"
    page.evaluate("() => $('msg').setSelectionRange(0, 0)")
    assert _press(page, "ArrowUp")["value"] == "first prompt"
    page.evaluate("() => { S.messages = S.messages.slice(0, 3); $('msg').setSelectionRange($('msg').value.length, $('msg').value.length); }")
    assert _press(page, "ArrowUp")["value"] == "second\nprompt"
    assert _press(page, "ArrowDown")["value"] == "draft2"


def test_browser_clarify_lock_restores_and_saves_the_unsent_draft(page):
    posts = []
    page.on(
        "request",
        lambda req: posts.append(json.loads(req.post_data or "{}"))
        if req.method == "POST" and req.url.endswith("/api/session/draft")
        else None,
    )
    page.evaluate(_SETUP, _FIXTURE)
    page.evaluate("() => { const el=$('msg'); el.value='unsent draft'; el.focus(); el.setSelectionRange(0,0); }")
    assert _press(page, "ArrowUp")["value"] == "third prompt"
    page.evaluate("() => lockComposerForClarify('Clarification needed')")
    assert page.evaluate("() => $('msg').value") == "unsent draft"
    page.evaluate("() => unlockComposerForClarify()")
    assert _press(page, "ArrowDown")["value"] == "unsent draft"
    assert any(p.get("text") == "unsent draft" for p in posts), posts


def test_browser_chat_switch_saves_and_restores_the_unsent_draft(page):
    created = page.evaluate(
        """async () => {
          const mk = async () => (await (await fetch('/api/session/new', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({workspace: null, profile: 'default'})
          })).json()).session.session_id;
          return [await mk(), await mk()];
        }"""
    )
    sid_a, sid_b = created
    posts = []
    page.on(
        "request",
        lambda req: posts.append(json.loads(req.post_data or "{}"))
        if req.method == "POST" and req.url.endswith("/api/session/draft")
        else None,
    )
    page.evaluate(
        """async ({sidA}) => {
          await loadSession(sidA);
          S.messages = [{role:'user',content:'p1'},{role:'assistant',content:'ok'},{role:'user',content:'p2'}];
          const el=$('msg'); el.value='unsent draft'; el.focus(); el.setSelectionRange(0,0);
        }""",
        {"sidA": sid_a},
    )
    assert _press(page, "ArrowUp")["value"] == "p2"
    page.evaluate("async ({sidB}) => { await loadSession(sidB); }", {"sidB": sid_b})
    saved = [p for p in posts if p.get("session_id") == sid_a]
    assert saved, posts
    assert saved[-1].get("text") == "unsent draft", saved
    page.evaluate("async ({sidA}) => { await loadSession(sidA); }", {"sidA": sid_a})
    assert page.evaluate("() => $('msg').value") == "unsent draft"


def test_browser_new_chat_carries_the_unsent_draft_not_the_recall(page):
    page.evaluate(
        """() => {
          S.messages = [{role:'user',content:'p1'},{role:'assistant',content:'ok'},{role:'user',content:'p2'}];
          const el=$('msg'); el.value='unsent draft'; el.focus(); el.setSelectionRange(0,0);
          S.pendingFiles=[{name:'note.txt', size:3, type:'text/plain', path:'/tmp/note.txt'}];
          _addNamedContextBlock('quoted line');
        }"""
    )
    before = page.evaluate("() => S.session && S.session.session_id")
    assert _press(page, "ArrowUp")["value"] == "p2"
    assert page.evaluate("() => window._hasPendingSelections()") is False
    # The fresh test profile shows onboarding over the chrome; invoke the real
    # button handler directly so the click still runs newSession().
    page.evaluate("() => $('btnNewChat').click()")
    page.wait_for_function(
        "(before) => S.session && S.session.session_id && S.session.session_id !== before",
        arg=before,
        timeout=15000,
    )
    assert page.evaluate("() => $('msg').value") == "unsent draft"
    assert page.evaluate("() => S.pendingFiles.map(f => f.name)") == ["note.txt"]
    assert page.evaluate("() => window._hasPendingSelections()") is False
    assert page.evaluate("() => _composerTextWithPendingSelections()") == "unsent draft"


def test_browser_recall_detaches_and_restores_draft_attachments_and_context_blocks(page):
    page.evaluate(_SETUP, _FIXTURE)
    page.evaluate(
        """() => {
          const el=$('msg'); el.value='draft with attachment'; el.focus(); el.setSelectionRange(0,0);
          S.pendingFiles=[{name:'note.txt', size:3, type:'text/plain', path:'/tmp/note.txt'}];
          if(typeof renderTray==='function') renderTray();
          _addNamedContextBlock('quoted line');
        }"""
    )
    assert page.evaluate("() => S.pendingFiles.length") == 1
    assert page.evaluate("() => window._hasPendingSelections()") is True
    assert _press(page, "ArrowUp")["value"] == "third prompt"
    assert page.evaluate("() => S.pendingFiles.length") == 0
    assert page.evaluate("() => window._hasPendingSelections()") is False
    assert page.evaluate("() => _composerTextWithPendingSelections()") == "third prompt"
    assert _press(page, "ArrowDown")["value"] == "draft with attachment"
    assert page.evaluate("() => S.pendingFiles.map(f => f.name)") == ["note.txt"]
    assert page.evaluate("() => window._hasPendingSelections()") is True


def test_browser_sending_a_recalled_prompt_does_not_add_the_hidden_draft_items(page):
    bodies = []
    page.route(
        "**/api/chat/start",
        lambda route: (
            bodies.append(json.loads(route.request.post_data or "{}")),
            route.abort(),
        ),
    )
    page.evaluate(_SETUP, _FIXTURE)
    page.evaluate(
        """() => {
          const el=$('msg'); el.value='draft with attachment'; el.focus(); el.setSelectionRange(0,0);
          S.pendingFiles=[{name:'note.txt', size:3, type:'text/plain', path:'/tmp/note.txt'}];
          _addNamedContextBlock('quoted line');
        }"""
    )
    assert _press(page, "ArrowUp")["value"] == "third prompt"
    page.keyboard.press("Enter")
    for _ in range(50):
        if bodies:
            break
        page.wait_for_timeout(100)
    assert bodies, "send did not reach /api/chat/start"
    assert bodies[-1].get("message", "").strip() == "third prompt"
    assert "quoted line" not in bodies[-1].get("message", "")
    assert "[Attached files:" not in bodies[-1].get("message", "")


def test_browser_failed_new_chat_keeps_recall_and_down_restores_draft(page):
    page.route(
        "**/api/session/new",
        lambda route: route.fulfill(
            status=500, content_type="application/json", body=json.dumps({"error": "nope"})
        ),
    )
    page.evaluate(
        """() => {
          S.messages = [{role:'user',content:'p1'},{role:'assistant',content:'ok'},{role:'user',content:'p2'}];
          const el=$('msg'); el.value='unsent draft'; el.focus(); el.setSelectionRange(0,0);
        }"""
    )
    before = page.evaluate("() => S.session && S.session.session_id")
    assert _press(page, "ArrowUp")["value"] == "p2"
    page.evaluate("() => $('btnNewChat').click()")
    page.wait_for_timeout(500)
    assert page.evaluate("() => S.session && S.session.session_id") == before
    assert page.evaluate("() => $('msg').value") == "p2"
    assert _press(page, "ArrowDown")["value"] == "unsent draft"


def test_browser_real_cmd_undo_shortened_history_never_inserts_undefined(page):
    def pairs(n):
        out = []
        for i in range(1, n + 1):
            out.append({"role": "user", "content": f"p{i}"})
            out.append({"role": "assistant", "content": f"a{i}"})
        return out

    level = {"users": 4}

    def _session_route(route):
        from urllib.parse import urlsplit

        req = route.request
        path = urlsplit(req.url).path
        if req.method == "POST" and path == "/api/session/undo":
            level["users"] -= 1
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"removed_count": 2}),
            )
        elif req.method == "GET" and path == "/api/session":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"session": {"messages": pairs(level["users"])}}),
            )
        else:
            route.continue_()

    page.route("**/api/session**", _session_route)
    page.evaluate(_SETUP, pairs(4))
    page.evaluate("() => { const el=$('msg'); el.value='draft2'; el.focus(); el.setSelectionRange(0,0); }")
    for expected in ("p4", "p3", "p2", "p1"):
        assert _press(page, "ArrowUp")["value"] == expected
    page.evaluate("async () => { await cmdUndo(); await cmdUndo(); }")
    assert page.evaluate("() => S.messages.filter(m => m.role === 'user').map(m => m.content)") == ["p1", "p2"]
    assert _press(page, "ArrowUp")["value"] == "p2"
    assert _press(page, "ArrowDown")["value"] == "draft2"


def test_browser_failed_send_persist_keeps_the_hidden_draft(page):
    posts = []
    page.on(
        "request",
        lambda req: posts.append(json.loads(req.post_data or "{}"))
        if req.method == "POST" and req.url.endswith("/api/session/draft")
        else None,
    )
    page.evaluate(_SETUP, _FIXTURE)
    page.evaluate(
        """() => {
          const el=$('msg'); el.value='hidden draft'; el.focus(); el.setSelectionRange(0,0);
          S.pendingFiles=[{name:'note.txt', size:3, type:'text/plain', path:'/tmp/note.txt'}];
        }"""
    )
    assert _press(page, "ArrowUp")["value"] == "third prompt"
    page.evaluate(
        "() => _restoreComposerDraftAfterFailedSend('failed message', [], S.session.session_id, Promise.resolve(), '')"
    )
    for _ in range(30):
        if posts:
            break
        page.wait_for_timeout(100)
    assert posts, "failed-send persist did not post the draft"
    assert posts[-1].get("text") == "hidden draft"
    assert [f.get("name") for f in posts[-1].get("files", [])] == ["note.txt"]


def test_browser_chat_switch_keeps_goal_continuation_token_while_recalling(page):
    created = page.evaluate(
        """async () => {
          const mk = async () => (await (await fetch('/api/session/new', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({workspace: null, profile: 'default'})
          })).json()).session.session_id;
          return [await mk(), await mk()];
        }"""
    )
    sid_a, sid_b = created
    posts = []
    page.on(
        "request",
        lambda req: posts.append(json.loads(req.post_data or "{}"))
        if req.method == "POST" and req.url.endswith("/api/session/draft")
        else None,
    )
    page.evaluate(
        """async ({sidA}) => {
          await loadSession(sidA);
          S.messages = [{role:'user',content:'latest'},{role:'assistant',content:'ok'}];
          S.pendingFiles = [{name:'note.txt', size:3, type:'text/plain', path:'/tmp/note.txt'}];
          const el=$('msg'); el.value='unsent original draft'; el.focus(); el.setSelectionRange(0,0);
          _setRestoredGoalContinuationDraft('cont-1', 'unsent original draft');
        }""",
        {"sidA": sid_a},
    )
    assert _press(page, "ArrowUp")["value"] == "latest"
    assert page.evaluate("() => _peekRestoredGoalContinuationDraft()") == {
        "id": "cont-1",
        "text": "unsent original draft",
    }
    page.evaluate("async ({sidB}) => { await loadSession(sidB); }", {"sidB": sid_b})
    saved = [p for p in posts if p.get("session_id") == sid_a]
    assert saved, posts
    assert saved[-1].get("text") == "unsent original draft"
    assert saved[-1].get("goal_continuation_id") == "cont-1"
    assert [f.get("name") for f in saved[-1].get("files", [])] == ["note.txt"]


def test_browser_delayed_failed_send_persist_keeps_draft_files_and_token(page):
    posts = []
    page.on(
        "request",
        lambda req: posts.append(json.loads(req.post_data or "{}"))
        if req.method == "POST" and req.url.endswith("/api/session/draft")
        else None,
    )
    page.evaluate(_SETUP, _FIXTURE)
    sid = page.evaluate("() => S.session.session_id")
    page.evaluate(
        """() => {
          window.__clearPromise = new Promise(resolve => { window.__resolveClear = resolve; });
          const el=$('msg');
          el.value = '';
          el.focus();
          _restoreComposerDraftAfterFailedSend(
            'failed draft',
            [{name:'note.txt', size:3, type:'text/plain', path:'/tmp/note.txt'}],
            S.session.session_id,
            window.__clearPromise,
            'cont-1'
          );
          el.setSelectionRange(0, 0);
        }"""
    )
    assert page.evaluate("() => $('msg').value") == "failed draft"
    assert page.evaluate("() => _peekRestoredGoalContinuationDraft()") == {
        "id": "cont-1",
        "text": "failed draft",
    }
    assert _press(page, "ArrowUp")["value"] == "third prompt"
    assert page.evaluate("() => S.pendingFiles.length") == 0
    page.evaluate("() => window.__resolveClear()")
    for _ in range(30):
        if posts:
            break
        page.wait_for_timeout(100)
    saved = [p for p in posts if p.get("session_id") == sid]
    assert saved, posts
    assert saved[-1].get("text") == "failed draft"
    assert saved[-1].get("goal_continuation_id") == "cont-1"
    assert [f.get("name") for f in saved[-1].get("files", [])] == ["note.txt"]
    assert _press(page, "ArrowDown")["value"] == "failed draft"
    assert page.evaluate("() => S.pendingFiles.map(f => f.name)") == ["note.txt"]


def test_browser_clarify_expiry_rescue_appends_to_draft_not_recall(page):
    page.evaluate(_SETUP, _FIXTURE)
    page.evaluate(
        """() => {
          const el=$('msg'); el.value='unsent D'; el.focus(); el.setSelectionRange(0,0);
          lockComposerForClarify('Clarification needed');
          _ensureClarifyCardDom();
          _clarifySessionId = S.session.session_id;
          _clarifySignature = 'sig-1';
          const input=$('clarifyInput');
          input.value='answer C';
          _stashClarifyDraft('expired');
        }"""
    )
    assert page.evaluate("() => $('msg').value") == "unsent D\n\nanswer C"


def test_browser_wrapped_prompt_keeps_native_caret_until_history_boundary(page):
    messages = [
        {"role": "user", "content": "older short"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "two\nlines"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": _LONG},
    ]
    page.evaluate(_SETUP, messages)
    assert _press(page, "ArrowUp") == {"value": _LONG, "caret": len(_LONG)}
    page.evaluate("() => { const el=$('msg'); el.setSelectionRange(el.value.length, el.value.length); }")
    up_rows = []
    for _ in range(80):
        s = _press(page, "ArrowUp")
        up_rows.append(s)
        if s["value"] != _LONG or s["caret"] == 0:
            break
    assert len(up_rows) >= 3, up_rows
    assert all(s["value"] == _LONG for s in up_rows), up_rows
    assert 0 < up_rows[0]["caret"] < len(_LONG), up_rows
    assert up_rows[-1]["caret"] == 0
    # The caret is now at the top boundary, so the next Up walks older.
    assert _press(page, "ArrowUp") == {"value": "two\nlines", "caret": len("two\nlines")}
    page.evaluate("() => $('msg').setSelectionRange(0, 0)")
    assert _press(page, "ArrowUp") == {"value": "older short", "caret": len("older short")}
    assert _press(page, "ArrowDown") == {"value": "two\nlines", "caret": len("two\nlines")}
    assert _press(page, "ArrowDown") == {"value": _LONG, "caret": len(_LONG)}
    # Down from the start of the long prompt walks the wrapped rows natively.
    page.evaluate("() => $('msg').setSelectionRange(0, 0)")
    down_rows = []
    for _ in range(80):
        s = _press(page, "ArrowDown")
        down_rows.append(s)
        if s["value"] != _LONG or s["caret"] == len(_LONG):
            break
    assert len(down_rows) >= 3, down_rows
    assert all(s["value"] == _LONG for s in down_rows), down_rows
    assert 0 < down_rows[0]["caret"] < len(_LONG), down_rows
    assert down_rows[-1]["caret"] == len(_LONG)
    assert _press(page, "ArrowDown")["value"] == ""
    # Typing at the end edits a recalled prompt and ends browsing.
    page.evaluate(_SETUP, messages)
    assert _press(page, "ArrowUp")["value"] == _LONG
    page.keyboard.type(" tail")
    assert _state(page)["value"] == _LONG + " tail"
    assert _press(page, "ArrowDown")["value"] == _LONG + " tail"
