"""Message footer timestamps follow the interface locale, not the browser's.

#9224 (follow-up): the transcript's weekday / short-date separators already
format in the active interface language (``_fmtDateSep`` reads
``_locale._speech``), but the per-message footer timestamp still went through
``_formatInServerTz(date, options)`` with no locale argument -- so
``Intl.DateTimeFormat(undefined, opts)`` resolved to the *browser* default.

The result was a mixed-language transcript: a German interface showed the
separator "12. Okt." next to the footer "Oct 12, 3:34 AM".

The fix routes the same interface locale tag into the footer formatter. The
server-timezone semantics must not change: ``_formatInServerTz`` keeps
shifting the instant by the server offset and formatting with
``timeZone:'UTC'``; only the *locale* (language / numbering / month names)
becomes the interface language.
"""

import json
import os
import pathlib
import re
import subprocess
import textwrap

REPO = pathlib.Path(__file__).parent.parent.resolve()
UI_JS = REPO / "static" / "ui.js"
SESSIONS_JS = REPO / "static" / "sessions.js"
# 2026-03-15T12:00:00Z — deliberately far from a day boundary.
PINNED_NOW_MS = 1773576000000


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


def _footer_source() -> str:
    """The footer timestamp formatter plus the helper it uses."""
    ui = UI_JS.read_text(encoding="utf-8")
    return "\n".join(
        [
            _extract_function(ui, "_validatedLocaleTag"),
            _extract_function(ui, "_isSameLocalDay"),
            _extract_function(ui, "_formatMessageFooterTimestamp"),
        ]
    )


def _minutes(text: str) -> int:
    """Minute-of-hour of a rendered timestamp, locale-agnostic.

    Every locale renders the minutes as two digits right after the colon
    ("16:02", "4:02 PM", "오후 4:02"), so the first ``:NN`` group is the
    minute field. The hour field differs wildly between locales (12h vs 24h,
    day periods in several languages), so it is deliberately not used.
    """
    m = re.search(r":\s?(\d{2})\b", text)
    assert m, f"no minute field in {text!r}"
    return int(m.group(1))


def _run_footer(
    *,
    speech_tag,
    browser_locale: str,
    server_tz: str,
    same_day: bool,
    tz: str = "UTC",
    now_ms: int | None = None,
) -> dict:
    """Drive the real footer formatter under a controlled interface/browser pair.

    ``speech_tag`` is injected as the module-global ``_locale._speech`` -- the
    BCP 47 tag ``setLocale()`` applied (``None`` leaves ``_locale`` undefined,
    the state before i18n.js boots). ``browser_locale`` becomes the node
    process's ``LC_ALL``/``LANG``, i.e. what a bare ``[]`` locale resolves to.
    ``tz`` pins the browser's own time zone so the "no server offset" path is
    deterministic.

    ``server_tz`` is the value ``_serverTz`` carries (the server's UTC offset).
    ``same_day`` selects the footer's two branches: a message from today
    renders "HH:MM" only, an older message renders "Mon, D, HH:MM".

    ``now_ms`` pins the reference instant *and* the formatter's ``new Date()``
    clock. It defaults to a fixed instant far from a day boundary; callers may
    override it to exercise boundary cases without depending on wall time.

    The returned row carries the footer text *and* reference renderings pinned
    to literal ``de-DE`` / ``en-US`` / ``ko-KR`` / ``ru-RU`` tags plus the
    browser default. Those references are computed independently of the
    implementation's own locale source, so an assertion cannot pass
    tautologically: if the footer ignored the interface locale, ``footer``
    would equal the browser reference and fail the "not browser" / "not the
    other language" checks.
    """
    if now_ms is None:
        now_ms = PINNED_NOW_MS
    if speech_tag is None:
        locale_prelude = "var _locale = undefined;"
    else:
        locale_prelude = "var _locale = { _speech: %s };" % json.dumps(speech_tag)
    opts_src = (
        "{hour:'2-digit',minute:'2-digit'}"
        if same_day
        else "{month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}"
    )
    ref_fn = "toLocaleTimeString" if same_day else "toLocaleString"
    now_src = f"new Date({now_ms})"
    script = textwrap.dedent(
        f"""
        // Freeze the clock the production formatter reads with new Date().
        const RealDate = Date;
        const pinnedNow = {now_ms};
        Date = class extends RealDate {{
          constructor(...args) {{ super(...(args.length ? args : [pinnedNow])); }}
          static now() {{ return pinnedNow; }}
        }};
        var _serverTz = {json.dumps(server_tz)};
        {locale_prelude}
        {_footer_source()}
        // _formatInServerTz lives in sessions.js; pull it in verbatim so the
        // real production formatter is exercised, not a re-implementation.
        {_extract_function(SESSIONS_JS.read_text(encoding="utf-8"), "_formatInServerTz")}
        // Anchor the sample instant: same-day -> the pinned now itself, so
        // even a 00:00 reference stays inside the day; otherwise 40 days back.
        const now = {now_src};
        const tsVal = Math.floor((now.getTime() - ({"0" if same_day else "40 * 86400000"})) / 1000);
        const date = new Date(tsVal * 1000);
        const opts = {opts_src};
        const refs = {{}};
        for (const tag of ['de-DE', 'en-US', 'ko-KR', 'ru-RU']) {{
          refs[tag] = date.{ref_fn}([tag], opts);
        }}
        refs.browser = date.{ref_fn}([], opts);
        process.stdout.write(JSON.stringify({{
          footer: _formatMessageFooterTimestamp(tsVal),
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


def test_german_interface_english_browser_older_message():
    """German UI in an English browser -> German footer, not "Oct 12, 3:34 AM"."""
    row = _run_footer(
        speech_tag="de-DE",
        browser_locale="en_US.UTF-8",
        server_tz="+0000",
        same_day=False,
    )
    refs = row["refs"]
    assert row["footer"] == refs["de-DE"], (
        f"{row['footer']!r} != German {refs['de-DE']!r}"
    )
    assert row["footer"] != refs["en-US"], (
        f"{row['footer']!r} is the English rendering"
    )
    assert row["footer"] != refs["browser"], (
        f"{row['footer']!r} is the browser-default rendering"
    )


def test_german_interface_english_browser_same_day_message():
    """The same-day branch (HH:MM only) must follow the interface locale too."""
    row = _run_footer(
        speech_tag="de-DE",
        browser_locale="en_US.UTF-8",
        server_tz="+0000",
        same_day=True,
    )
    refs = row["refs"]
    assert row["footer"] == refs["de-DE"], (
        f"{row['footer']!r} != German {refs['de-DE']!r}"
    )
    assert row["footer"] != refs["browser"], (
        f"{row['footer']!r} is the browser-default rendering"
    )


def test_same_day_sample_is_safe_just_after_midnight():
    """The same-day fixture must not cross into yesterday at 00:30 UTC."""
    row = _run_footer(
        speech_tag="de-DE",
        browser_locale="en_US.UTF-8",
        server_tz="+0000",
        same_day=True,
        now_ms=1773534600000,  # 2026-03-15T00:30:00Z
    )
    assert row["footer"] == row["refs"]["de-DE"], (
        f"{row['footer']!r} != same-day German {row['refs']['de-DE']!r}"
    )


def test_korean_interface_english_browser():
    """Korean UI in an English browser -> Korean footer, not the English one."""
    row = _run_footer(
        speech_tag="ko-KR",
        browser_locale="en_US.UTF-8",
        server_tz="+0000",
        same_day=False,
    )
    refs = row["refs"]
    assert row["footer"] == refs["ko-KR"], (
        f"{row['footer']!r} != Korean {refs['ko-KR']!r}"
    )
    assert row["footer"] != refs["en-US"], (
        f"{row['footer']!r} is the English rendering"
    )
    assert row["footer"] != refs["browser"]


def test_russian_interface_english_browser():
    """Russian UI in an English browser -> Russian footer, not the English one."""
    row = _run_footer(
        speech_tag="ru-RU",
        browser_locale="en_US.UTF-8",
        server_tz="+0000",
        same_day=False,
    )
    refs = row["refs"]
    assert row["footer"] == refs["ru-RU"], (
        f"{row['footer']!r} != Russian {refs['ru-RU']!r}"
    )
    assert row["footer"] != refs["en-US"], (
        f"{row['footer']!r} is the English rendering"
    )
    assert row["footer"] != refs["browser"]


def test_invalid_locale_tag_falls_back_to_browser_without_range_error():
    """An invalid BCP 47 tag must not throw a RangeError out of the render.

    ``Intl.DateTimeFormat`` throws RangeError on an invalid tag; the fix
    validates the interface locale and falls back to the browser default
    instead of crashing the transcript render.
    """
    row = _run_footer(
        speech_tag="not a valid tag!!",
        browser_locale="en_US.UTF-8",
        server_tz="+0000",
        same_day=False,
    )  # reaching here at all proves node did not throw
    assert row["footer"] == row["refs"]["browser"], (
        f"{row['footer']!r} != browser default {row['refs']['browser']!r}"
    )


def test_missing_interface_locale_falls_back_to_browser():
    """No active interface locale (pre-boot) -> browser default, no crash."""
    row = _run_footer(
        speech_tag=None,
        browser_locale="en_US.UTF-8",
        server_tz="+0000",
        same_day=False,
    )
    assert row["footer"] == row["refs"]["browser"], (
        f"{row['footer']!r} != browser default {row['refs']['browser']!r}"
    )


def test_server_timezone_semantics_unchanged_by_locale():
    """Passing the interface locale must not shift the rendered wall clock.

    The server offset is applied first (the instant is shifted and formatted
    with ``timeZone:'UTC'``); the locale only changes language / month names.
    For one fixed server offset, the minute-of-hour must be identical in every
    interface locale -- if the locale leaked into the timezone arithmetic, the
    wall clock would drift with it.

    Every render here uses the SAME pinned instant. Sampling "now" per call
    would let a run that crosses a minute boundary render two identical
    instants with different minute fields.
    """
    now_ms = 1_770_000_000_000
    for server_tz in ("+0000", "+0800", "+0530", "-0330"):
        minutes = set()
        for tag in ("de-DE", "en-US", "ko-KR", "ru-RU"):
            row = _run_footer(
                speech_tag=tag,
                browser_locale="en_US.UTF-8",
                server_tz=server_tz,
                same_day=False,
                now_ms=now_ms,
            )
            minutes.add(_minutes(row["footer"]))
        assert len(minutes) == 1, (
            f"offset {server_tz}: the wall clock differs across locales: {minutes}"
        )


def test_server_offset_still_shifts_the_footers_wall_clock():
    """The server offset keeps applying to the footer after the locale fix.

    With the browser pinned to UTC, a +0800 server must render eight hours
    (480 minutes) ahead of a +0000 server, and a +0530 server 330 minutes
    ahead -- regardless of the interface locale.
    """
    now_ms = 1_770_000_000_000
    for tag in ("en-US", "de-DE"):
        base = _run_footer(
            speech_tag=tag,
            browser_locale="en_US.UTF-8",
            server_tz="+0000",
            same_day=False,
            now_ms=now_ms,
        )
        base_minutes = _minutes(base["footer"])
        for server_tz, delta in (("+0800", 480), ("+0530", 330), ("-0330", -210)):
            row = _run_footer(
                speech_tag=tag,
                browser_locale="en_US.UTF-8",
                server_tz=server_tz,
                same_day=False,
                now_ms=now_ms,
            )
            expected = (base_minutes + delta) % 60
            assert _minutes(row["footer"]) == expected, (
                f"locale {tag} offset {server_tz}: minute "
                f"{_minutes(row['footer'])} != expected {expected}"
            )


def test_tooltip_title_uses_the_interface_locale_too():
    """The hover title is the full form of the footer timestamp next to it.

    Both must speak the interface language -- a German interface that shows
    "12. Okt., 15:34" in the footer and "Oct 12, 2026, 3:34:00 PM" in the
    hover title is still a mixed-language transcript.
    """
    ui = UI_JS.read_text(encoding="utf-8")
    assert "_tsLoc" in ui, (
        "the message hover title must format with the interface locale, "
        "not the browser default"
    )
    # The title is produced from the same tag source as the footer.
    assert "_locale._speech" in ui, (
        "the interface locale tag must come from _locale._speech"
    )
    # The title must hand the tag to the server-timezone formatter.
    marker = "_fmtSv(new Date(tsVal*1000),{},_tsLoc)"
    assert marker in ui, (
        f"the hover title must pass the interface locale to _formatInServerTz; "
        f"expected {marker!r} in static/ui.js"
    )


def test_format_in_server_tz_still_works_without_a_locale_argument():
    """The two-argument call contract is unchanged.

    Several callers (and the existing issue-1144 tests) call
    ``_formatInServerTz(date, options)`` without a locale. That must keep
    behaving exactly like the native ``Date`` locale methods.
    """
    script = textwrap.dedent(
        f"""
        var _serverTz = '+0000';
        {_extract_function(UI_JS.read_text(encoding="utf-8"), "_validatedLocaleTag")}
        {_extract_function(SESSIONS_JS.read_text(encoding="utf-8"), "_formatInServerTz")}
        const d = new Date(1774749600000);
        const opts = {{month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}};
        process.stdout.write(JSON.stringify({{
          two_arg: _formatInServerTz(d, opts),
          native_two_arg: d.toLocaleString(undefined, opts),
          one_arg: _formatInServerTz(d),
          native_one_arg: d.toLocaleString(undefined, undefined),
        }}));
        """
    )
    env = dict(os.environ)
    env["LC_ALL"] = "en_US.UTF-8"
    env["LANG"] = "en_US.UTF-8"
    env["TZ"] = "UTC"
    proc = subprocess.run(
        ["node", "-e", script], check=True, capture_output=True, text=True, env=env
    )
    data = json.loads(proc.stdout)
    assert data["two_arg"] == data["native_two_arg"], (
        f"{data['two_arg']!r} != native {data['native_two_arg']!r}"
    )
    assert data["one_arg"] == data["native_one_arg"], (
        f"{data['one_arg']!r} != native {data['native_one_arg']!r}"
    )


def test_fallback_path_without_sessions_js_does_not_throw_on_invalid_tag():
    """The sessions.js-less fallback must survive an invalid interface tag.

    ``_formatMessageFooterTimestamp`` falls back to the native Date locale
    methods when sessions.js has not loaded yet. An invalid BCP 47 tag makes
    those throw a RangeError, so the fallback must degrade to the browser
    default instead of breaking the transcript render.
    """
    script = textwrap.dedent(
        f"""
        var _locale = {{ _speech: "not a valid tag!!" }};
        {_footer_source()}
        const now = new Date();
        const tsVal = Math.floor((now.getTime() - 40 * 86400000) / 1000);
        process.stdout.write(JSON.stringify({{
          footer: _formatMessageFooterTimestamp(tsVal),
          browser: new Date(tsVal * 1000).toLocaleString(
            [], {{month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}}),
        }}));
        """
    )
    env = dict(os.environ)
    env["LC_ALL"] = "en_US.UTF-8"
    env["LANG"] = "en_US.UTF-8"
    env["TZ"] = "UTC"
    proc = subprocess.run(
        ["node", "-e", script], check=True, capture_output=True, text=True, env=env
    )
    data = json.loads(proc.stdout)
    assert data["footer"] == data["browser"], (
        f"{data['footer']!r} != browser default {data['browser']!r}"
    )
