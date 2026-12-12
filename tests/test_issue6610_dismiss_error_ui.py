"""Headless browser contract tests for capability-only dismissal rendering."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is required")


def _function(name):
    source = (ROOT / "static/ui.js").read_text(encoding="utf-8")
    start = source.find(f"function {name}(")
    assert start >= 0
    brace = source.find("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{": depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    raise AssertionError(name)


def _run(source):
    result = subprocess.run([NODE], input=source, cwd=ROOT, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _preamble():
    funcs = "\n".join(_function(name) for name in ("_isProviderErrorCardMessage", "_messageIsRenderable", "_providerErrorDismissalButtonHtml"))
    return funcs + """
function msgContent(m){return String(m&&m.content||'').trim();}
function _isContextCompactionMessage(){return false;}
function _isPreservedCompressionTaskListMessage(){return false;}
function _isRecoveryControlMessage(){return false;}
function _messageHasReasoningPayload(){return false;}
function _assistantMessageHasVisibleContent(m){return !!msgContent(m);}
function _isReadOnlySession(){return false;}
function t(k){return k;}
function esc(v){return String(v||'');}
function li(){return '<svg></svg>';}
"""


def test_only_server_reference_renders_without_content():
    result = _run(_preamble() + """
global.S={session:{session_id:'s1'},busy:false,activeStreamId:null};
const ref='a'.repeat(64);
const button=_providerErrorDismissalButtonHtml({content:'provider failed',_provider_error_dismiss_ref:ref},false);
const invalid='Z'.repeat(64);
console.log(JSON.stringify({button,invalid:_isProviderErrorCardMessage({_provider_error_dismiss_ref:invalid}),invalidButton:_providerErrorDismissalButtonHtml({_provider_error_dismiss_ref:invalid},false),hasContent:button.includes('provider failed'),hasRef:button.includes('data-dismiss-ref')}));
""")
    assert result["hasContent"] is False and result["hasRef"] is True
    assert result["invalid"] is False and result["invalidButton"] == ""


def test_dismissed_provider_error_hides_without_reference_and_ordinary_tombstone_survives():
    result = _run(_preamble() + """
global.S={session:{session_id:'s1'},busy:false,activeStreamId:null};
const ref='c'.repeat(64);
console.log(JSON.stringify({provider:_messageIsRenderable({role:'assistant',content:'provider failed',_provider_error_dismiss_ref:ref,_error:true,_dismissed:true}),ordinary:_messageIsRenderable({_dismissed:true,role:'assistant',content:'answer'}),imported:_messageIsRenderable({role:'assistant',content:'provider failed',_error:true,_provider_error_type:'error',_dismissed:true}),visibleError:_messageIsRenderable({role:'assistant',content:'provider failed',_error:true,_provider_error_type:'error'}),button:_providerErrorDismissalButtonHtml({_provider_error_dismiss_ref:ref,_dismissed:true},false)}));
""")
    assert result == {"provider": False, "ordinary": True, "imported": False, "visibleError": True, "button": ""}


def test_terminal_provider_error_offers_dismissal_when_stream_becomes_idle():
    playwright_api = pytest.importorskip("playwright.sync_api")
    from tests.test_extension_turn_lifecycle import HARNESS_HTML, MESSAGES_JS, SUPPORT_SCRIPTS, UI_JS, _MOCK_EVENT_SOURCE, _STABILIZE_UNRELATED_UI

    with playwright_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page()
        page.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html", body=HARNESS_HTML))
        page.add_init_script(_MOCK_EVENT_SOURCE)
        page.goto("http://harness.test/", wait_until="domcontentloaded")
        for script in SUPPORT_SCRIPTS:
            page.add_script_tag(content=script)
        page.add_script_tag(content=UI_JS)
        page.add_script_tag(content=MESSAGES_JS)
        page.evaluate(_STABILIZE_UNRELATED_UI)
        page.evaluate("""async () => {
          const sid='session-a', stream='stream-a', ref='a'.repeat(64);
          S.session={session_id:sid,active_stream_id:stream};
          S.messages=[]; S.toolCalls=[]; S.activeStreamId=stream; S.busy=true;
          const container=document.createElement('div'); container.id='dismiss-test'; document.body.append(container);
          renderMessages=()=>{container.innerHTML=S.messages.map(m=>_providerErrorDismissalButtonHtml(m,false)).join('');};
          attachLiveStream(sid,stream,[]);
          await MockEventSource.instances.at(-1).emit('apperror',{
            type:'error',message:'provider failed',session_id:sid,
            session:{session_id:sid,active_stream_id:null,messages:[{role:'assistant',content:'provider failed',_error:true,_provider_error_type:'error',_provider_error_dismiss_ref:ref}]}
          });
        }""")
        assert page.locator("#dismiss-test .msg-dismiss-error-btn").count() == 1
        browser.close()


def test_real_dom_dismissal_posts_only_reference_and_honors_localized_focus_contract():
    playwright_api = pytest.importorskip("playwright.sync_api")
    source = (ROOT / "static/ui.js").read_text(encoding="utf-8")
    dismiss_start = source.index("async function dismissProviderError")
    dismiss_end = source.index("\nfunction _assistantAnchorSceneFinalAnswerText", dismiss_start)
    dismiss_source = source[dismiss_start:dismiss_end]
    ref = "b" * 64
    with playwright_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except Exception as exc:
            pytest.skip(f"Chromium is unavailable: {exc}")
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.set_content(
            f'<button data-dismiss-ref="{ref}" aria-label="Dismiss localized error">remove</button>'
        )
        page.evaluate(
            """
            window.S={session:{session_id:'session-1'},busy:false,activeStreamId:null};
            window._loadSessionGeneration=4;
            window.confirmation=null;
            window.requestBody=null;
            window.t=(key)=>({dismiss_error_card:'Localized dismiss',dismiss_error_confirm:'Localized confirm',remove:'remove'})[key]||key;
            window.showConfirmDialog=async (options)=>{window.confirmation=options;return true;};
            window.api=async (_path, options)=>{window.requestBody=JSON.parse(options.body);return {};};
            window.loadSession=async ()=>document.querySelector('button').remove();
            window.showToast=()=>{};
            """
        )
        page.evaluate(f"(async()=>{{{dismiss_source};window.dismissProviderError=dismissProviderError;}})()")
        page.evaluate("window.dismissProviderError(document.querySelector('button'))")
        assert page.evaluate("window.requestBody") == {
            "session_id": "session-1",
            "dismiss_ref": ref,
        }
        assert page.evaluate("window.confirmation.focusCancel") is True
        assert page.evaluate("window.confirmation.confirmLabel") == "remove"
        browser.close()


def test_mobile_provider_error_action_is_visible_and_has_a_40px_target():
    playwright_api = pytest.importorskip("playwright.sync_api")
    styles = (ROOT / "static/style.css").read_text(encoding="utf-8")
    with playwright_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except Exception as exc:
            pytest.skip(f"Chromium is unavailable: {exc}")
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.set_content(
            '<div class="msg-row assistant-turn" data-role="assistant">'
            '<div class="msg-foot msg-foot-with-usage">'
            '<span class="msg-actions"><button class="msg-action-btn msg-dismiss-error-btn">'
            'dismiss</button></span></div></div>'
        )
        page.add_style_tag(content=styles)
        button = page.locator(".msg-dismiss-error-btn")
        box = button.bounding_box()
        assert box and box["width"] >= 40 and box["height"] >= 40
        assert page.locator(".msg-actions").evaluate(
            "element => getComputedStyle(element).opacity"
        ) == "1"
        browser.close()
