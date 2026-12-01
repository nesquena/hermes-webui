"""End-to-end check: the transcript footer timestamp speaks the interface language.

Loads the real production bundles (``static/ui.js`` + ``static/sessions.js``)
into headless Chromium with an English browser locale, puts the interface into
German, and renders a message footer through the production
``_formatMessageFooterTimestamp``.

Before the #9224 follow-up fix the date separator rendered in German
("12. Okt.") while the footer still rendered in the browser locale
("Oct 12, 3:34 AM"). After the fix both speak German.
"""

import json
import pathlib
import re
import sys

from playwright.sync_api import sync_playwright

REPO = pathlib.Path(__file__).parent.parent.resolve()
UI_JS = REPO / "static" / "ui.js"
SESSIONS_JS = REPO / "static" / "sessions.js"
I18N_JS = REPO / "static" / "i18n.js"

BROWSER_LOCALE = "en-US"
INTERFACE_TAG = "de-DE"

# The German month names a German locale must produce for the date bands.
GERMAN_MONTHS = ("Jan", "Feb", "Mär", "Apr", "Mai", "Jun",
                 "Jul", "Aug", "Sep", "Okt", "Nov", "Dez")
GERMAN_WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag",
                   "Freitag", "Samstag", "Sonntag")


def _contains_german_date(text: str) -> bool:
    return any(m in text for m in GERMAN_MONTHS) or any(
        w in text for w in GERMAN_WEEKDAYS
    )


def main() -> int:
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
        page.evaluate("(lang) => setLocale(lang)", "de")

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
