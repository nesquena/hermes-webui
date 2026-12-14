"""Real-browser regression: a tall draft must not push Send off a short viewport.

The composer textarea grows to a fixed 200px cap. On a landscape phone, or once
a software keyboard shrinks the layout viewport, 200px plus the composer footer
is taller than the visible area, so the footer (Send) was clipped below the
fold and the transcript collapsed to nothing. The cap now also tracks 30% of
the visible height (100dvh minus the iOS keyboard inset), while tall viewports
keep the existing 200px cap.
"""
import pytest

from tests._pytest_port import BASE

_BROWSER_ARGS = ["--no-sandbox", "--disable-dev-shm-usage"]
_DRAFT = "\n".join(f"line {i} of a long multi-line draft" for i in range(1, 21))

_MEASURE = """draft => {
  const ta = document.getElementById('msg');
  ta.value = draft;
  ta.dispatchEvent(new Event('input', {bubbles: true}));
  const send = document.querySelector('.composer-footer .send-btn') || document.getElementById('btnSend');
  return {
    vh: innerHeight,
    textarea: ta.getBoundingClientRect().height,
    footerBottom: document.querySelector('.composer-footer').getBoundingClientRect().bottom,
    sendBottom: send.getBoundingClientRect().bottom,
  };
}"""


@pytest.fixture(scope="module")
def browser():
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as playwright:
        instance = playwright.chromium.launch(headless=True, args=_BROWSER_ARGS)
        try:
            yield instance
        finally:
            instance.close()


def _measure(browser, width, height, *, mobile, keyboard_inset=None):
    context = browser.new_context(
        viewport={"width": width, "height": height},
        is_mobile=mobile,
        has_touch=mobile,
    )
    try:
        page = context.new_page()
        page.goto(BASE + "/", wait_until="domcontentloaded")
        page.wait_for_selector("#msg", state="attached", timeout=20000)
        page.wait_for_function("() => !!document.querySelector('.composer-footer')", timeout=20000)
        if keyboard_inset is not None:
            page.evaluate(
                "px => document.documentElement.style.setProperty('--keyboard-bottom-inset', px + 'px')",
                keyboard_inset,
            )
        page.evaluate(_MEASURE, _DRAFT)
        page.wait_for_timeout(100)
        return page.evaluate(_MEASURE, _DRAFT)
    finally:
        context.close()


@pytest.mark.parametrize(
    "width,height",
    [(844, 200), (844, 390), (390, 480), (667, 375)],
    ids=["landscape-keyboard", "landscape", "portrait-keyboard", "small-landscape"],
)
def test_short_viewport_keeps_send_on_screen(browser, width, height):
    m = _measure(browser, width, height, mobile=True)
    assert m["textarea"] <= height * 0.3 + 1, m
    assert m["textarea"] >= 44 - 0.5, m
    assert m["footerBottom"] <= m["vh"] + 0.5, m
    assert m["sendBottom"] <= m["vh"] + 0.5, m


@pytest.mark.parametrize(
    "width,height,mobile",
    [(390, 844, True), (1280, 800, False)],
    ids=["tall-phone", "desktop"],
)
def test_tall_viewport_keeps_200px_cap(browser, width, height, mobile):
    m = _measure(browser, width, height, mobile=mobile)
    assert abs(m["textarea"] - 200) <= 0.5, m


@pytest.mark.parametrize("fallback", [False, True], ids=["native", "fallback"])
def test_single_row_fits_at_extra_large_font(browser, fallback):
    page = browser.new_page(viewport={"width": 844, "height": 160})
    try:
        page.goto(BASE + "/", wait_until="domcontentloaded")
        page.wait_for_selector("#msg", state="attached")
        page.wait_for_function("() => S._bootReady")
        result = page.evaluate("""async fallback => {
          const ta = document.getElementById('msg');
          document.documentElement.dataset.fontSize = 'xlarge';
          if (fallback) {
            ta.style.fieldSizing = 'fixed';
            const supports = CSS.supports.bind(CSS);
            CSS.supports = (prop, ...args) => prop !== 'field-sizing' && supports(prop, ...args);
          }
          ta.value = 'a';
          autoResize();
          await document.fonts.ready;
          autoResize();
          const observer = new MutationObserver(() => {});
          observer.observe(ta, {attributeFilter: ['style']});
          ta.value += 'b';
          autoResize();
          return {font: getComputedStyle(ta).fontSize, sizing: getComputedStyle(ta).fieldSizing,
                  scroll: ta.scrollHeight, client: ta.clientHeight, writes: observer.takeRecords().length};
        }""", fallback)
        assert result["font"] == "20px"
        assert result["sizing"] == ("fixed" if fallback else "content")
        assert result["scroll"] == result["client"], result
        assert result["writes"] == 0, result
    finally:
        page.close()


def test_ios_keyboard_inset_tightens_cap(browser):
    # iOS keeps 100dvh at full height while the keyboard is up; boot.js reports
    # the occluded band through --keyboard-bottom-inset instead.
    m = _measure(browser, 390, 844, mobile=True, keyboard_inset=340)
    assert m["textarea"] <= (844 - 340) * 0.3 + 1, m
    assert m["sendBottom"] <= 844 - 340 + 0.5, m
