"""Sidebar session dates follow the interface locale, not the browser's.

#9224 (follow-up): the transcript date separators and message footer
timestamps already format in the active interface language
(``_locale._speech``), but ``_formatSessionDate`` in sessions.js still
calls ``date.toLocaleDateString(undefined, options)`` — so the sidebar's
"older than one week" dates render in the *browser* default language.

A German interface with an English browser shows "22. Okt." in the
transcript separator but "Oct 22" in the sidebar next to it.

The fix routes the same interface locale tag into ``_formatSessionDate``
with the same validate-and-fallback pattern already used by
``_formatInServerTz``: an invalid or missing tag safely degrades to the
browser default instead of throwing ``RangeError``.
"""

import json
import os
import pathlib
import subprocess
import textwrap

REPO = pathlib.Path(__file__).parent.parent.resolve()
UI_JS = REPO / "static" / "ui.js"
SESSIONS_JS = REPO / "static" / "sessions.js"


def _extract_function(source: str, name: str) -> str:
    marker = f"function {name}"
    start = source.index(marker)
    brace_start = source.index("{", start)
    depth = 0
    for idx in range(brace_start, len(source)):
        ch = source[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[start : idx + 1]
    raise AssertionError(f"Could not extract {name}")


def _sidebar_source() -> str:
    """Extract the sidebar date formatter and its direct dependencies."""
    src = SESSIONS_JS.read_text(encoding="utf-8")
    return "\n\n".join(
        [_extract_function(UI_JS.read_text(encoding="utf-8"), "_validatedLocaleTag")]
        + [
            _extract_function(src, name)
            for name in (
                "_serverNowMs",
                "_localDayOrdinal",
                "_sessionCalendarBoundaries",
                "_formatSessionDate",
                "_formatRelativeSessionTime",
            )
        ]
    )


def _run_sidebar(
    *,
    speech_tag,
    browser_locale: str,
    tz: str = "UTC",
    now_ms: int | None = None,
) -> dict:
    """Drive the real _formatSessionDate / _formatRelativeSessionTime.

    ``speech_tag`` is injected as ``_locale._speech`` (the BCP 47 tag
    ``setLocale()`` applied). ``None`` leaves ``_locale`` undefined.
    ``browser_locale`` sets LC_ALL/LANG — what a bare ``[]`` resolves to.
    ``tz`` pins the browser time zone for deterministic calendar boundaries.
    ``now_ms`` pins the reference instant so cross-call comparisons are stable.
    """
    if speech_tag is None:
        locale_prelude = "var _locale = undefined;"
    else:
        locale_prelude = "var _locale = { _speech: %s };" % json.dumps(speech_tag)

    # 22 Oct 2026 12:00 UTC — more than one week before 1 Dec 2026.
    oct22_2026 = 1792670400000  # 2026-10-22T12:00:00Z
    dec01_2026 = 1796126400000  # 2026-12-01T12:00:00Z (Tuesday)
    # A same-year date (Oct 22 2026) and a cross-year date (Oct 22 2025).
    oct22_2025 = 1761134400000  # 2025-10-22T12:00:00Z
    # Recent timestamps for relative-time branch checks.
    # Dec 1 is Tuesday; this week starts Monday Nov 30.
    one_hour_ago = (now_ms or dec01_2026) - 3600000
    one_day_ago = (now_ms or dec01_2026) - 86400000  # Nov 30 = Monday = this week

    now_src = f"new Date({now_ms})" if now_ms is not None else f"new Date({dec01_2026})"

    script = textwrap.dedent(
        f"""\
        {locale_prelude}
        var _serverTz = '+0000';
        {_sidebar_source()}
        // Translation stubs matching the existing session-sidebar test.
        const translations = {{
          session_time_unknown: 'Unknown',
          session_time_minutes_ago: (n) => n + 'm',
          session_time_hours_ago: (n) => n + 'h',
          session_time_days_ago: (n) => n + 'd',
          session_time_last_week: '1w',
        }};
        function t(key, ...args) {{
          const val = translations[key];
          return typeof val === 'function' ? val(...args) : val;
        }}

        const now = {now_src};
        const nowMs = now.getTime();
        const oct22 = {oct22_2026};
        const oct22prev = {oct22_2025};
        const oneHourAgo = {one_hour_ago};
        const oneDayAgo = {one_day_ago};

        // Reference renderings pinned to literal locale tags.
        const refOpts = {{month:'short',day:'numeric'}};
        const refOptsYear = {{month:'short',day:'numeric',year:'numeric'}};
        const refs = {{}};
        for (const tag of ['de-DE','en-US','ko-KR','ru-RU']) {{
          refs[tag] = new Date(oct22).toLocaleDateString([tag], refOpts);
          refs[tag + '_year'] = new Date(oct22prev).toLocaleDateString([tag], refOptsYear);
        }}
        refs.browser = new Date(oct22).toLocaleDateString([], refOpts);
        refs.browser_year = new Date(oct22prev).toLocaleDateString([], refOptsYear);

        process.stdout.write(JSON.stringify({{
          sidebar: _formatSessionDate(oct22, nowMs),
          sidebar_year: _formatSessionDate(oct22prev, nowMs),
          relative_older: _formatRelativeSessionTime(oct22, nowMs),
          relative_1h: _formatRelativeSessionTime(oneHourAgo, nowMs),
          relative_3d: _formatRelativeSessionTime(oneDayAgo, nowMs),
          refs: refs,
        }}));
        """
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("NODE_CHANNEL_FD", "HERMES_WEBUI_TEST_STATE_DIR")
    }
    env["LC_ALL"] = browser_locale
    env["LANG"] = browser_locale
    env["TZ"] = tz
    env["TMPDIR"] = "/tmp"
    proc = subprocess.run(
        ["node", "-e", script], check=True, capture_output=True, text=True, env=env
    )
    return json.loads(proc.stdout)


# ── Core locale-following tests ──────────────────────────────────────────


def test_german_interface_english_browser():
    """German UI + English browser → '22. Okt.', not 'Oct 22'."""
    row = _run_sidebar(
        speech_tag="de-DE",
        browser_locale="en_US.UTF-8",
        now_ms=1796126400000,
    )
    assert row["sidebar"] == row["refs"]["de-DE"], (
        f"{row['sidebar']!r} != German {row['refs']['de-DE']!r}"
    )
    assert row["sidebar"] != row["refs"]["en-US"], (
        f"{row['sidebar']!r} is the English rendering"
    )
    assert row["sidebar"] != row["refs"]["browser"], (
        f"{row['sidebar']!r} is the browser-default rendering"
    )


def test_english_interface():
    """English UI → 'Oct 22'."""
    row = _run_sidebar(
        speech_tag="en-US",
        browser_locale="en_US.UTF-8",
        now_ms=1796126400000,
    )
    assert row["sidebar"] == row["refs"]["en-US"], (
        f"{row['sidebar']!r} != English {row['refs']['en-US']!r}"
    )


def test_korean_interface_english_browser():
    """Korean UI + English browser → Korean month name."""
    row = _run_sidebar(
        speech_tag="ko-KR",
        browser_locale="en_US.UTF-8",
        now_ms=1796126400000,
    )
    assert row["sidebar"] == row["refs"]["ko-KR"], (
        f"{row['sidebar']!r} != Korean {row['refs']['ko-KR']!r}"
    )
    assert row["sidebar"] != row["refs"]["browser"]


def test_russian_interface_english_browser():
    """Russian UI + English browser → Russian month name."""
    row = _run_sidebar(
        speech_tag="ru-RU",
        browser_locale="en_US.UTF-8",
        now_ms=1796126400000,
    )
    assert row["sidebar"] == row["refs"]["ru-RU"], (
        f"{row['sidebar']!r} != Russian {row['refs']['ru-RU']!r}"
    )
    assert row["sidebar"] != row["refs"]["browser"]


# ── Fallback safety ──────────────────────────────────────────────────────


def test_invalid_locale_tag_falls_back_without_range_error():
    """Invalid BCP 47 tag → browser default, no RangeError."""
    row = _run_sidebar(
        speech_tag="not a valid tag!!",
        browser_locale="en_US.UTF-8",
        now_ms=1796126400000,
    )  # reaching here proves node did not throw
    assert row["sidebar"] == row["refs"]["browser"], (
        f"{row['sidebar']!r} != browser default {row['refs']['browser']!r}"
    )


def test_missing_locale_falls_back_to_browser():
    """No _locale at all (pre-boot) → browser default."""
    row = _run_sidebar(
        speech_tag=None,
        browser_locale="en_US.UTF-8",
        now_ms=1796126400000,
    )
    assert row["sidebar"] == row["refs"]["browser"], (
        f"{row['sidebar']!r} != browser default {row['refs']['browser']!r}"
    )


def test_empty_locale_falls_back_to_browser():
    """Empty string _speech → browser default."""
    row = _run_sidebar(
        speech_tag="",
        browser_locale="en_US.UTF-8",
        now_ms=1796126400000,
    )
    assert row["sidebar"] == row["refs"]["browser"], (
        f"{row['sidebar']!r} != browser default {row['refs']['browser']!r}"
    )


# ── Cross-year includes year ─────────────────────────────────────────────


def test_cross_year_includes_year():
    """A date from a different year must include the year in the output."""
    row = _run_sidebar(
        speech_tag="de-DE",
        browser_locale="en_US.UTF-8",
        now_ms=1796126400000,  # Dec 2026
    )
    # oct22prev is Oct 2025 — different year from Dec 2026
    assert row["sidebar_year"] == row["refs"]["de-DE_year"], (
        f"{row['sidebar_year']!r} != German-with-year {row['refs']['de-DE_year']!r}"
    )
    # Must contain "2025" in some form
    assert "2025" in row["sidebar_year"], (
        f"cross-year date missing year: {row['sidebar_year']!r}"
    )


# ── Relative-time branches unchanged ─────────────────────────────────────


def test_relative_time_today_branch_unchanged():
    """Timestamps within today → relative ('Xh'), not a date."""
    row = _run_sidebar(
        speech_tag="de-DE",
        browser_locale="en_US.UTF-8",
        now_ms=1796126400000,
    )
    assert row["relative_1h"] == "1h", (
        f"1 hour ago should be '1h', got {row['relative_1h']!r}"
    )


def test_relative_time_this_week_branch_unchanged():
    """Timestamps within this week → relative ('Xd'), not a date."""
    row = _run_sidebar(
        speech_tag="de-DE",
        browser_locale="en_US.UTF-8",
        now_ms=1796126400000,
    )
    assert row["relative_3d"] == "1d", (
        f"1 day ago (this week) should be '1d', got {row['relative_3d']!r}"
    )


def test_relative_time_older_uses_session_date():
    """Older than last week → _formatSessionDate output, matching the fix."""
    row = _run_sidebar(
        speech_tag="de-DE",
        browser_locale="en_US.UTF-8",
        now_ms=1796126400000,
    )
    assert row["relative_older"] == row["sidebar"], (
        f"older relative {row['relative_older']!r} != sidebar {row['sidebar']!r}"
    )
    assert row["relative_older"] == row["refs"]["de-DE"], (
        f"older relative {row['relative_older']!r} != German {row['refs']['de-DE']!r}"
    )
