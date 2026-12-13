"""A late Pause timer response belongs to the same prompt only (#9522)."""

from pathlib import Path

import pytest


STATIC = Path(__file__).resolve().parents[1] / "static"


def test_hold_card_response_ownership():
    pw = pytest.importorskip("playwright.sync_api")
    js = (STATIC / "messages.js").read_text()
    html = (STATIC / "index.html").read_text()
    card = html[html.index('<div class="clarify-card"'):html.index('<div class="composer-terminal-panel"')]
    with pw.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except pw.Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip("Chromium is unavailable")
            raise
        page = browser.new_page(viewport={"width": 375, "height": 740}, has_touch=True)
        page.set_content(card)
        page.add_style_tag(path=str(STATIC / "style.css"))
        page.add_script_tag(content="""
            const $ = id => document.getElementById(id);
            const t = key => key;
            const _promptActiveSessionId = () => 'session';
            const _retirePromptNotifyKey = () => {};
            const _setPromptFlyoutHidden = (card, hidden) => { card.hidden = hidden; };
            const _promptNotifyKey = (kind, sid, pending) => pending.clarify_id;
            const api = (url, opts) => new Promise(resolve => {
                window.request = {url, ...JSON.parse(opts.body)};
                window.finish = () => resolve({pending: {...request, held: true, timeout_seconds: 0}});
            });
            const show = id => showClarifyForSession('session', {
                question: 'Continue?', clarify_id: id, timeout_seconds: 60,
                can_hold: true, expires_at: Date.now()/1000 + 60
            });
        """ + js[js.index("let _clarifyPollTimer"):js.index("async function respondClarify")])
        page.evaluate("show('one')")
        page.evaluate("$('clarifyHold').click()")
        assert page.evaluate("request") == {
            "url": "/api/clarify/hold", "session_id": "session", "clarify_id": "one",
        }
        page.evaluate("show('two'); finish()")
        assert page.locator("#clarifyHold").is_enabled()
        assert page.locator("#clarifyHold").is_visible()
        page.evaluate("$('clarifyInput').value = 'draft'; $('clarifyHold').click(); finish()")
        assert page.locator("#clarifyInput").input_value() == "draft"
        assert page.locator("#clarifyHold").is_hidden()
        assert page.locator("#clarifyCountdown").text_content() == "clarify_paused"
        assert page.evaluate("_clarifyCountdownTimer === null")
        browser.close()
