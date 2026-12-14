"""The activity clock and its tooltip follow the interface locale.

#9224 (follow-up, part 2): the transcript footer timestamps now render in the
interface language, but the worklog activity panel had the same split — its
clock label (``_activityClockLabel``) and its hover tooltip
(``_activityFullClockLabel``, the one that carries the month names) still
formatted with a bare ``[]``, i.e. the browser's default locale.

With a German interface inside an English browser the activity row showed an
English clock next to a German transcript.

The fix routes the same interface locale tag into both formatters. The clock
label only carries hours/minutes (so the visible change is the day period in
locales that localise it), while the tooltip carries the month names.
"""

import json
import os
import pathlib
import subprocess
import textwrap

REPO = pathlib.Path(__file__).parent.parent.resolve()
UI_JS = REPO / "static" / "ui.js"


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


def _run_activity(
    *,
    speech_tag,
    browser_locale: str,
    ts: int = 1700000901,
    tz: str = "UTC",
) -> dict:
    """Drive the real activity formatters under a controlled locale pair.

    ``speech_tag`` is injected as the module-global ``_locale._speech`` -- the
    tag ``setLocale()`` applied (``None`` leaves ``_locale`` undefined, the
    state before i18n.js boots). ``browser_locale`` becomes the node process's
    ``LC_ALL``/``LANG``, i.e. what a bare ``[]`` locale resolves to.

    The returned row carries both labels *and* reference renderings pinned to
    literal ``de-DE`` / ``en-US`` / ``ko-KR`` tags plus the browser default, so
    an assertion cannot pass tautologically: if the formatters ignored the
    interface locale, the labels would equal the browser reference.
    """
    if speech_tag is None:
        locale_prelude = "var _locale = undefined;"
    else:
        locale_prelude = "var _locale = { _speech: %s };" % json.dumps(speech_tag)
    script = textwrap.dedent(
        f"""
        const _activityNowSeconds = () => 1700000000;
        {locale_prelude}
        {_extract_function(UI_JS.read_text(encoding="utf-8"), "_validatedLocaleTag")}
        {_extract_function(UI_JS.read_text(encoding="utf-8"), "_intlFormatter")}
        {_extract_function(UI_JS.read_text(encoding="utf-8"), "_activityClockLabel")}
        {_extract_function(UI_JS.read_text(encoding="utf-8"), "_activityFullClockLabel")}
        const ts = {ts};
        const d = new Date(ts * 1000);
        const clockOpts = {{hour:'numeric',minute:'2-digit'}};
        const fullOpts = {{year:'numeric',month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}};
        const refs = {{}};
        for (const tag of ['de-DE', 'en-US', 'ko-KR']) {{
          refs[tag] = {{
            clock: d.toLocaleTimeString([tag], clockOpts),
            full: d.toLocaleString([tag], fullOpts),
          }};
        }}
        refs.browser = {{
          clock: d.toLocaleTimeString([], clockOpts),
          full: d.toLocaleString([], fullOpts),
        }};
        process.stdout.write(JSON.stringify({{
          clock: _activityClockLabel(ts),
          full: _activityFullClockLabel(ts),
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


def test_activity_tooltip_month_names_follow_the_interface_locale():
    """German UI in an English browser -> German month name in the tooltip.

    The tooltip is the label that carries the month names, so this is the one
    that visibly disagreed with a German transcript.
    """
    row = _run_activity(
        speech_tag="de-DE",
        browser_locale="en_US.UTF-8",
    )
    refs = row["refs"]
    assert row["full"] == refs["de-DE"]["full"], (
        f"{row['full']!r} != German {refs['de-DE']['full']!r}"
    )
    assert row["full"] != refs["en-US"]["full"], (
        f"{row['full']!r} is the English rendering"
    )
    assert row["full"] != refs["browser"]["full"], (
        f"{row['full']!r} is the browser-default rendering"
    )


def test_activity_tooltip_follows_korean_interface():
    """Korean UI in an English browser -> Korean tooltip."""
    row = _run_activity(
        speech_tag="ko-KR",
        browser_locale="en_US.UTF-8",
    )
    refs = row["refs"]
    assert row["full"] == refs["ko-KR"]["full"], (
        f"{row['full']!r} != Korean {refs['ko-KR']['full']!r}"
    )
    assert row["full"] != refs["browser"]["full"]


def test_activity_clock_label_follows_the_interface_locale():
    """The clock label uses the interface locale's day period.

    The label carries hours and minutes only, so in a 12-hour locale the
    visible difference is the day period ("4:05 PM" vs "오후 4:05").
    """
    row = _run_activity(
        speech_tag="ko-KR",
        browser_locale="en_US.UTF-8",
    )
    refs = row["refs"]
    assert row["clock"] == refs["ko-KR"]["clock"], (
        f"{row['clock']!r} != Korean {refs['ko-KR']['clock']!r}"
    )
    assert row["clock"] != refs["browser"]["clock"], (
        f"{row['clock']!r} is the browser-default rendering"
    )


def test_invalid_locale_tag_falls_back_to_the_browser_default():
    """An invalid BCP 47 tag must not throw a RangeError out of the render."""
    row = _run_activity(
        speech_tag="not a valid tag!!",
        browser_locale="en_US.UTF-8",
    )  # reaching here at all proves node did not throw
    refs = row["refs"]
    assert row["full"] == refs["browser"]["full"], (
        f"{row['full']!r} != browser default {refs['browser']['full']!r}"
    )
    assert row["clock"] == refs["browser"]["clock"], (
        f"{row['clock']!r} != browser default {refs['browser']['clock']!r}"
    )


def test_missing_interface_locale_falls_back_to_the_browser_default():
    """No active interface locale (pre-boot) -> browser default, no crash."""
    row = _run_activity(
        speech_tag=None,
        browser_locale="en_US.UTF-8",
    )
    refs = row["refs"]
    assert row["full"] == refs["browser"]["full"], (
        f"{row['full']!r} != browser default {refs['browser']['full']!r}"
    )
    assert row["clock"] == refs["browser"]["clock"], (
        f"{row['clock']!r} != browser default {refs['browser']['clock']!r}"
    )


def test_explicit_locale_argument_overrides_the_interface_locale():
    """The optional locale argument wins over the ambient interface locale.

    ``_activityClockLabel(ts, locale)`` lets a caller render one label in a
    specific language without touching the global locale.
    """
    script = textwrap.dedent(
        f"""
        const _activityNowSeconds = () => 1700000000;
        var _locale = {{ _speech: 'de-DE' }};
        {_extract_function(UI_JS.read_text(encoding="utf-8"), "_validatedLocaleTag")}
        {_extract_function(UI_JS.read_text(encoding="utf-8"), "_intlFormatter")}
        {_extract_function(UI_JS.read_text(encoding="utf-8"), "_activityClockLabel")}
        {_extract_function(UI_JS.read_text(encoding="utf-8"), "_activityFullClockLabel")}
        const ts = 1700000901;
        const d = new Date(ts * 1000);
        const fullOpts = {{year:'numeric',month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}};
        process.stdout.write(JSON.stringify({{
          explicit: _activityFullClockLabel(ts, 'ko-KR'),
          koRef: d.toLocaleString(['ko-KR'], fullOpts),
          implicit: _activityFullClockLabel(ts),
          deRef: d.toLocaleString(['de-DE'], fullOpts),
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
    assert data["explicit"] == data["koRef"], (
        f"{data['explicit']!r} != Korean {data['koRef']!r}"
    )
    assert data["implicit"] == data["deRef"], (
        f"{data['implicit']!r} != German {data['deRef']!r}"
    )


def test_invalid_epoch_still_yields_an_empty_label():
    """The #5739 guard is untouched: a bad epoch yields an empty tooltip.

    The tooltip returns '' for an out-of-range epoch (that is the #5739
    guard). The clock label keeps its pre-existing behaviour of rendering
    "Invalid Date" for an unparseable Date -- the locale change must not
    alter either of those.
    """
    script = textwrap.dedent(
        f"""
        const _activityNowSeconds = () => 1700000000;
        var _locale = {{ _speech: 'de-DE' }};
        {_extract_function(UI_JS.read_text(encoding="utf-8"), "_validatedLocaleTag")}
        {_extract_function(UI_JS.read_text(encoding="utf-8"), "_intlFormatter")}
        {_extract_function(UI_JS.read_text(encoding="utf-8"), "_activityClockLabel")}
        {_extract_function(UI_JS.read_text(encoding="utf-8"), "_activityFullClockLabel")}
        process.stdout.write(JSON.stringify({{
          hugeFull: _activityFullClockLabel(1e20),
          zeroFull: _activityFullClockLabel(0),
          negFull: _activityFullClockLabel(-1),
          hugeClock: _activityClockLabel(1e20),
        }}));
        """
    )
    proc = subprocess.run(
        ["node", "-e", script], check=True, capture_output=True, text=True
    )
    data = json.loads(proc.stdout)
    assert data["hugeFull"] == "", f"huge epoch -> {data['hugeFull']!r}"
    assert data["zeroFull"] == "", f"zero epoch -> {data['zeroFull']!r}"
    assert data["negFull"] == "", f"negative epoch -> {data['negFull']!r}"
    # Pre-existing behaviour, unchanged by the locale fix.
    assert data["hugeClock"] == "Invalid Date", (
        f"huge clock -> {data['hugeClock']!r}"
    )
