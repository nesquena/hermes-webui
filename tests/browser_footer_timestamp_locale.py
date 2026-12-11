"""End-to-end check: the transcript footer timestamp speaks the interface language.

Loads the real production bundles (``static/ui.js`` + ``static/sessions.js``)
into headless Chromium with an English browser locale, puts the interface into
German, and renders a message footer through the production
``_formatMessageFooterTimestamp``.

Before the #9224 follow-up fix the date separator rendered in German
("12. Okt.") while the footer still rendered in the browser locale
("Oct 12, 3:34 AM"). After the fix both speak German.

With ``--shot PATH`` it also renders a visible transcript (date separator +
message footer side by side) and saves a screenshot — the maintainer asked
for "a screenshot (German interface in an English browser) before merge".
"""

import argparse
import pathlib
import sys

from playwright.sync_api import sync_playwright

REPO = pathlib.Path(__file__).parent.parent.resolve()
UI_JS = REPO / "static" / "ui.js"
SESSIONS_JS = REPO / "static" / "sessions.js"
I18N_JS = REPO / "static" / "i18n.js"

BROWSER_LOCALE = "en-US"
INTERFACE_LANG = "de"
INTERFACE_TAG = "de-DE"

# The German month names a German locale must produce for the date bands.
GERMAN_MONTHS = ("Jan", "Feb", "Mär", "Apr", "Mai", "Jun",
                 "Jul", "Aug", "Sep", "Okt", "Nov", "Dez")
GERMAN_WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag",
                   "Freitag", "Samstag", "Sonntag")

# A small transcript page: the real separator above a real message footer, so
# the screenshot shows the two side by side exactly as the app renders them.
SHOT_PAGE = """
<!doctype html>
<html lang="de"><head><meta charset="utf-8"><style>
 body{margin:0;padding:28px;background:#0f1115;color:#e6e6e6;
      font:14px/1.55 -apple-system,"Segoe UI",system-ui,sans-serif}
 h1{font-size:15px;margin:0 0 4px}
 .meta{font-size:12px;color:#8a8f98;margin-bottom:20px}
 .sep{font-size:12px;color:#9aa3ae;margin:22px 0 10px}
 .bub{background:#1b1f26;border:1px solid #2a2f38;border-radius:12px;
      padding:10px 14px;margin-bottom:6px;max-width:720px}
 .foot{display:flex;justify-content:space-between;font-size:11px;color:#8a8f98;
       margin-top:6px}
 .sw{position:absolute;right:28px;top:26px;font-size:11px;color:#6b7280;
     text-align:right;line-height:1.6}
</style></head><body>
 <div class="sw">browser locale: en-US<br>interface: de</div>
 <h1>Transcript &mdash; locale consistency proof</h1>
 <div class="meta">Date separator and message footer rendered by the production
   <code>_fmtDateSep</code> / <code>_formatMessageFooterTimestamp</code>.</div>
 <div id="root"></div>
</body></html>
"""

SHOT_SCRIPT = """
setLocale('de');
const root = document.getElementById('root');
for (const band of [{label:'weekday band', days:3}, {label:'older band', days:40}]) {
  const d = new Date(Date.now() - band.days * 86400000);
  const sep = document.createElement('div');
  sep.className = 'sep';
  sep.textContent = _fmtDateSep(d);
  root.appendChild(sep);
  const ts = Math.floor(d.getTime() / 1000);
  const bub = document.createElement('div');
  bub.className = 'bub';
  bub.textContent = 'Message in the ' + band.label + '.';
  const foot = document.createElement('div');
  foot.className = 'foot';
  const time = document.createElement('span');
  time.className = 'msg-time';
  time.textContent = _formatMessageFooterTimestamp(ts);
  const actions = document.createElement('span');
  actions.textContent = 'copy  fork  regenerate';
  foot.appendChild(time); foot.appendChild(actions);
  bub.appendChild(foot);
  root.appendChild(bub);
}
"""


def _contains_german_date(text: str) -> bool:
    return any(m in text for m in GERMAN_MONTHS) or any(
        w in text for w in GERMAN_WEEKDAYS
    )


def _shoot(context, out_path: str) -> None:
    """Render a visible transcript and save the screenshot.

    Uses a fresh page: the proof page needs the production bundles loaded
    (and ``set_content`` would wipe them from the page that already has
    them), so re-declaring the bundle globals on the shared page would
    throw.
    """
    shot_page = context.new_page()
    shot_errors = []
    shot_page.on("pageerror", lambda e: shot_errors.append(str(e)))
    shot_page.set_content(SHOT_PAGE)
    shot_page.add_script_tag(content=I18N_JS.read_text(encoding="utf-8"))
    shot_page.add_script_tag(content=SESSIONS_JS.read_text(encoding="utf-8"))
    shot_page.add_script_tag(content=UI_JS.read_text(encoding="utf-8"))
    shot_page.add_script_tag(content=SHOT_SCRIPT)
    out = pathlib.Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    shot_page.screenshot(path=str(out), full_page=True)
    shot_page.close()
    if shot_errors:
        raise RuntimeError(f"screenshot page errors: {shot_errors}")
    print("screenshot:", out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shot", default="", help="write a transcript screenshot here")
    args = ap.parse_args()

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(locale=BROWSER_LOCALE)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on(
            "console",
            lambda m: errors.append("console.error: " + m.text)
            if m.type == "error"
            else None,
        )

        page.goto("about:blank")
        # The production bundles, verbatim. i18n.js owns the interface
        # language (`let _locale` + `setLocale()`); sessions.js defines
        # _formatInServerTz; ui.js defines _formatMessageFooterTimestamp and
        # reads the interface locale from that global.
        page.add_script_tag(content=I18N_JS.read_text(encoding="utf-8"))
        page.add_script_tag(content=SESSIONS_JS.read_text(encoding="utf-8"))
        page.add_script_tag(content=UI_JS.read_text(encoding="utf-8"))
        # Switch the interface to German through the app's own entry point.
        page.evaluate("(lang) => setLocale(lang)", INTERFACE_LANG)

        result = page.evaluate(
            """(tag) => {
          const now = new Date();
          const older = new Date(now.getTime() - 40 * 86400000);
          const sameDay = new Date(now.getTime() - 3 * 3600000);
          const ts = d => Math.floor(d.getTime() / 1000);
          const olderTs = ts(older);
          const sameDayTs = ts(sameDay);
          return {
            footer: _formatMessageFooterTimestamp(olderTs),
            sameDayFooter: _formatMessageFooterTimestamp(sameDayTs),
            browserDefault: older.toLocaleString(
              [], {month:'short', day:'numeric', hour:'numeric', minute:'2-digit'}),
            germanReference: older.toLocaleString(
              [tag], {month:'short', day:'numeric', hour:'numeric', minute:'2-digit'}),
          };
        }""",
            INTERFACE_TAG,
        )

        footer = result["footer"]
        print("footer (interface de-DE):", footer)
        print("german reference       :", result["germanReference"])
        print("browser default        :", result["browserDefault"])
        print("same-day footer        :", result["sameDayFooter"])

        if args.shot:
            # Shoot before asserting: the pre-fix tree is expected to FAIL the
            # locale check, and the screenshot is exactly the evidence that
            # the two renderings used to disagree.
            _shoot(context, args.shot)

        ok = True
        if not _contains_german_date(footer):
            print("FAIL: the footer does not speak German:", footer)
            ok = False
        if footer == result["browserDefault"]:
            print("FAIL: the footer equals the browser-default rendering")
            ok = False
        if not _contains_german_date(result["germanReference"]):
            print("FAIL: the reference itself is not German (test setup broken)")
            ok = False
        if errors:
            print("FAIL: page errors:", errors)
            ok = False

        browser.close()

    print("E2E_RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
