"""#6176 round 2 (review 2026-12-19T03:18:09Z): titlebar geometry with the dot.

The idle wrapper used to collapse with ``display:none`` and reappear at 12px
when lit, which shifted ``.app-titlebar-left`` siblings by 16px on every
idle/active transition and pushed the 320px source badge below its 72px floor.

Pins, in a real browser:
  - desktop (>= 641px): no horizontal shift of the titlebar row when the dot
    lights (the 12px slot stays reserved);
  - narrow (<= 640px): no shift of #btnHamburger between idle and active, the
    active dot still renders, and the source badge keeps its 72px floor while
    the dot is active.
"""

import os
import re
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as pw:
        options = {"headless": True}
        if os.environ.get("CHROMIUM_EXECUTABLE_PATH"):
            options["executable_path"] = os.environ["CHROMIUM_EXECUTABLE_PATH"]
        instance = pw.chromium.launch(**options)
        yield instance
        instance.close()


def _measure(browser, width, *, profile_label, source_label):
    html = (ROOT / "static/index.html").read_text(encoding="utf-8")
    header = re.search(r'<header class="app-titlebar"[\s\S]*?</header>', html).group()
    source = (ROOT / "static/panels.js").read_text(encoding="utf-8")
    start = source.index("function syncAppTitlebar(")
    end = re.search(r"^(?:async )?function \w+\(", source[start + 1:], re.M)
    sync = source[start:start + 1 + end.start()]
    page = browser.new_page(
        viewport={"width": width, "height": 700},
        is_mobile=width <= 640,
        has_touch=width <= 640,
    )
    try:
        document = (
            '<!doctype html><html><head><meta name="viewport" '
            'content="width=device-width,initial-scale=1"></head><body>'
            + header
            + "</body></html>"
        )
        page.route(
            "**/*",
            lambda route: route.fulfill(body=document, content_type="text/html")
            if route.request.url == "https://header.invalid/"
            else route.abort(),
        )
        page.goto("https://header.invalid/")
        page.add_style_tag(content=(ROOT / "static/style.css").read_text(encoding="utf-8"))
        page.add_script_tag(
            content="""
const S={session:{title:'Example conversation',model:'example'},messages:Array(123).fill({role:'user'})};
const _currentPanel='chat',_renamingAppTitlebar=false;
const t=key=>key;
let profileClicks=0;
const toggleProfileDropdown=()=>{profileClicks++};
"""
            + sync
        )
        page.evaluate(
            """label => {
                const btn = document.getElementById('titlebarProfileBtn');
                btn.style.display = label ? '' : 'none';
                document.getElementById('titlebarProfileLabel').textContent = label;
            }""",
            profile_label,
        )
        page.evaluate(
            """sourceLabel => {
                S.session.source_label = sourceLabel;
                S.session.chat_read_only_reason = 'Read-only in WebUI.';
                syncAppTitlebar();
            }""",
            source_label,
        )
        return page.evaluate(
            """() => {
                const dot = document.getElementById('activeRunDot');
                const wrap = dot.parentElement;
                const rect = el => {
                    const r = el.getBoundingClientRect();
                    return { x: r.x, right: r.right, width: r.width, height: r.height };
                };
                const read = () => ({
                    dotClass: dot.className,
                    dot: rect(dot),
                    dotDisplay: getComputedStyle(dot).display,
                    wrap: rect(wrap),
                    wrapDisplay: getComputedStyle(wrap).display,
                    burger: rect(document.getElementById('btnHamburger')),
                    badge: rect(document.querySelector('#appTitlebarSub .topbar-source-badge')),
                    title: rect(document.getElementById('appTitlebarTitle')),
                    inner: rect(document.querySelector('.app-titlebar-inner')),
                    header: rect(document.querySelector('.app-titlebar')),
                });
                const idle = read();
                dot.className = 'active-run-dot';
                const active = read();
                dot.className = 'active-run-dot-hidden';
                return { idle, active };
            }"""
        )
    finally:
        page.close()


@pytest.mark.parametrize("width", [900, 1440])
def test_desktop_dot_lighting_does_not_shift_the_titlebar(browser, width):
    metrics = _measure(
        browser, width, profile_label="", source_label="A very long source label"
    )
    idle, active = metrics["idle"], metrics["active"]
    assert abs(active["inner"]["x"] - idle["inner"]["x"]) <= 0.5, metrics
    assert abs(active["title"]["x"] - idle["title"]["x"]) <= 0.5, metrics


@pytest.mark.parametrize("width", [320, 375])
def test_narrow_source_badge_floor_holds_while_the_dot_is_active(browser, width):
    metrics = _measure(
        browser, width, profile_label="default", source_label="A very long source label"
    )
    idle, active = metrics["idle"], metrics["active"]
    assert idle["badge"]["width"] >= 72, metrics
    assert active["badge"]["width"] >= 72, metrics
    assert abs(active["burger"]["x"] - idle["burger"]["x"]) <= 0.5, metrics
    assert active["dotDisplay"] != "none", metrics
    assert active["dot"]["width"] >= 8, metrics
    assert active["dot"]["right"] <= width, metrics
