"""Cron panel timestamps follow the interface locale, not the browser's.

Follow-up to #9224: ``_formatInServerTz`` already takes a third ``locale``
argument, but ``_formatInIsoTz`` -- the formatter the cron detail panel uses
for ``next_run_at`` / ``last_run_at`` -- still called
``toLocaleString(undefined, {...})``. ``undefined`` resolves to the *browser*
default, so a German interface showed English cron timestamps
("Oct 12, 3:34 PM") next to German separators elsewhere in the UI.

The fix adds a third ``locale`` parameter to ``_formatInIsoTz`` and hands the
active interface tag (``_locale._speech``) in from the ``_renderCronDetail``
call site.

The timezone semantics must NOT change: the wall clock keeps coming from the
offset the ISO string itself carries (shift by the offset, then format with
``timeZone:'UTC'``). The locale only selects language / month names / number
formatting.

Reference renderings below are computed from a *different* source than the
implementation under test: the wall-clock digits are read straight out of the
ISO string and formatted as a UTC instant, never through
``_isoOffsetMinutes``. An assertion therefore cannot pass tautologically.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import textwrap

import pytest

REPO = pathlib.Path(__file__).parent.parent.resolve()
SESSIONS_JS_PATH = REPO / "static" / "sessions.js"
PANELS_JS_PATH = REPO / "static" / "panels.js"

SESSIONS_JS = SESSIONS_JS_PATH.read_text(encoding="utf-8")
PANELS_JS = PANELS_JS_PATH.read_text(encoding="utf-8")

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")

# A fixed cron timestamp: 15:34 wall clock in a -03:00 zone (Sao Paulo, the
# reporter's #7140 zone). October makes the month name differ visibly between
# English ("Oct") and German ("Okt.").
ISO = "2026-10-12T15:34:00-03:00"
OPTIONS = "{month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}"

TAGS = ("de-DE", "en-US", "ko-KR", "ru-RU")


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


def _iso_helpers_source() -> str:
    return "\n".join(
        [
            _extract_function(SESSIONS_JS, "_isoOffsetMinutes"),
            _extract_function(SESSIONS_JS, "_formatInIsoTz"),
        ]
    )


def _panel_date_expr() -> str:
    """Pull the live ``_isoTz`` / ``_fmtDate`` statements out of
    ``_renderCronDetail`` so the test drives the REAL expression the panel
    renders with, not a copy that can drift."""
    detail = PANELS_JS[PANELS_JS.index("function _renderCronDetail") :]
    iso_start = detail.index("const _isoTz = ")
    fmt_marker = detail.index("const _fmtDate = ", iso_start)
    end = detail.index(";\n", fmt_marker) + 2
    return detail[iso_start:end]


# The wall-clock digits the ISO string itself carries, as a UTC instant.
# Built by string surgery only -- no _isoOffsetMinutes, no implementation.
_WALL_SRC = (
    "const wallIso = (s) => s.replace(/([+-]\\d{2}:?\\d{2}|Z)$/i, '').trim() + 'Z';"
)


def _run_node(script: str, browser_locale: str = "en_US.UTF-8", tz: str = "UTC") -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("NODE_CHANNEL_FD", "SERIALIZATION_MODE", "PYTHONPATH")
    }
    env["LC_ALL"] = browser_locale
    env["LANG"] = browser_locale
    env["TZ"] = tz
    env["TMPDIR"] = "/tmp"
    proc = subprocess.run(
        [NODE, "-e", textwrap.dedent(script)],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return json.loads(proc.stdout)


def _run_formatter(*, tag: str | None, iso: str = ISO, pass_locale: bool = True) -> dict:
    """Drive the real ``_formatInIsoTz`` under a controlled browser locale.

    ``tag`` is what the caller hands in as the third argument (``None`` means
    the argument is omitted entirely, i.e. the legacy two-argument call).
    """
    call = (
        f"_formatInIsoTz({json.dumps(iso)}, {OPTIONS}, {json.dumps(tag)})"
        if pass_locale
        else f"_formatInIsoTz({json.dumps(iso)}, {OPTIONS})"
    )
    refs = "".join(
        f"refs[{json.dumps(t)}] = new Date(wallIso(iso)).toLocaleString("
        f"[{json.dumps(t)}], {{...opts, timeZone:'UTC'}});\n"
        for t in TAGS
    )
    script = f"""
        {_iso_helpers_source()}
        {_WALL_SRC}
        const iso = {json.dumps(iso)};
        const opts = {OPTIONS};
        const refs = {{}};
        {refs}
        refs.browser = new Date(wallIso(iso)).toLocaleString([], {{...opts, timeZone:'UTC'}});
        process.stdout.write(JSON.stringify({{
          out: {call},
          refs: refs,
        }}));
    """
    return _run_node(script)


def _run_panel(*, speech_tag: str | None, iso: str = ISO, tz: str = "UTC") -> dict:
    """Drive the real ``_renderCronDetail`` date expression with a controlled
    interface locale.

    ``speech_tag`` is injected as the module-global ``_locale._speech`` --
    the BCP 47 tag ``setLocale()`` applied. ``None`` leaves ``_locale``
    undefined, which is the state on a page that never loads i18n.js
    (sessions.js is also loaded by share-style pages).
    """
    prelude = (
        "var _locale = undefined;"
        if speech_tag is None
        else "var _locale = { _speech: %s };" % json.dumps(speech_tag)
    )
    # The panel calls _fmtDate(value) with NO options, so the reference
    # renderings must use the bare default options too (plus the same
    # timeZone:'UTC' the formatter applies internally).
    refs = "".join(
        f"refs[{json.dumps(t)}] = new Date(wallIso(iso)).toLocaleString("
        f"[{json.dumps(t)}], {{timeZone:'UTC'}});\n"
        for t in TAGS
    )
    script = f"""
        {prelude}
        {_iso_helpers_source()}
        {_WALL_SRC}
        {_panel_date_expr()}
        const iso = {json.dumps(iso)};
        const refs = {{}};
        {refs}
        refs.browser = new Date(wallIso(iso)).toLocaleString([], {{timeZone:'UTC'}});
        process.stdout.write(JSON.stringify({{
          out: _fmtDate(iso),
          refs: refs,
        }}));
    """
    return _run_node(script, tz=tz)


def _minutes(text: str) -> int:
    """Minute-of-hour of a rendered timestamp, locale-agnostic.

    Every locale renders the minutes as two digits right after a colon
    ("15:34", "3:34 PM", "오후 3:34", "15:34"), so the first ``:NN`` group is
    the minute field. The hour field differs wildly between locales (12h vs
    24h, day periods), so it is deliberately not used.
    """
    m = re.search(r":\s?(\d{2})\b", text)
    assert m, f"no minute field in {text!r}"
    return int(m.group(1))


def _hour24(text: str) -> int:
    """The wall-clock hour, normalised to 24h.

    Only used on the 24-hour renderings (``hour12:false``) where every locale
    prints ``HH``.
    """
    m = re.search(r"\b(\d{1,2}):\d{2}\b", text)
    assert m, f"no hour field in {text!r}"
    return int(m.group(1))


# ---------------------------------------------------------------------------
# _formatInIsoTz: the formatter contract
# ---------------------------------------------------------------------------


@needs_node
def test_german_interface_tag_renders_german():
    """German interface in an English browser -> German, not "Oct 12"."""
    row = _run_formatter(tag="de-DE")
    refs = row["refs"]
    assert row["out"] == refs["de-DE"], f"{row['out']!r} != German {refs['de-DE']!r}"
    assert row["out"] != refs["en-US"], f"{row['out']!r} is the English rendering"
    assert row["out"] != refs["browser"], f"{row['out']!r} is the browser default"


@needs_node
@pytest.mark.parametrize("tag", ["ko-KR", "ru-RU", "zh-CN", "ja-JP", "fr-FR"])
def test_other_interface_tags_render_in_that_language(tag):
    row = _run_formatter(tag=tag)
    expected = _run_node(
        f"""
        {_WALL_SRC}
        const iso = {json.dumps(ISO)};
        const opts = {OPTIONS};
        process.stdout.write(JSON.stringify({{
          v: new Date(wallIso(iso)).toLocaleString([{json.dumps(tag)}],
                                                   {{...opts, timeZone:'UTC'}}),
        }}));
        """
    )["v"]
    assert row["out"] == expected, f"{row['out']!r} != {tag} {expected!r}"
    assert row["out"] != row["refs"]["browser"], (
        f"{row['out']!r} is the browser default, not {tag}"
    )


@needs_node
def test_invalid_tag_falls_back_to_browser_without_range_error():
    """An invalid BCP 47 tag must not throw a RangeError out of the render."""
    row = _run_formatter(tag="not a valid tag!!")  # reaching here proves no throw
    assert row["out"] == row["refs"]["browser"], (
        f"{row['out']!r} != browser default {row['refs']['browser']!r}"
    )


@needs_node
def test_blank_and_non_string_tags_fall_back_to_browser():
    for tag in ("", "   ", 42, None):
        row = _run_formatter(tag=tag)
        assert row["out"] == row["refs"]["browser"], (
            f"tag {tag!r}: {row['out']!r} != browser default"
        )


@needs_node
def test_two_argument_call_contract_is_unchanged():
    """Callers that omit the locale keep the pre-fix native behaviour."""
    row = _run_formatter(tag=None, pass_locale=False)
    assert row["out"] == row["refs"]["browser"], (
        f"{row['out']!r} != browser default {row['refs']['browser']!r}"
    )


@needs_node
def test_formatter_body_does_not_read_the_global_locale():
    """sessions.js also runs on pages that never load i18n.js, so the
    formatter must take the tag as an argument and never read ``_locale``."""
    body = _extract_function(SESSIONS_JS, "_formatInIsoTz")
    assert "_locale" not in body, (
        "_formatInIsoTz must not reference the global _locale; the call site "
        "reads it (guarded) and passes the tag in"
    )
    assert "locale" in body, "_formatInIsoTz must accept a locale parameter"


# ---------------------------------------------------------------------------
# Timezone semantics must survive the locale
# ---------------------------------------------------------------------------


@needs_node
def test_wall_clock_is_identical_across_locales():
    """The minute field must not move with the interface language."""
    minutes = set()
    for tag in TAGS:
        row = _run_formatter(tag=tag)
        minutes.add(_minutes(row["out"]))
    assert minutes == {34}, f"the wall clock drifted across locales: {minutes}"


@needs_node
def test_german_render_keeps_the_numbers_and_changes_only_the_month_name():
    """German UI: same digits, German month name ("Okt." not "Oct")."""
    row = _run_formatter(tag="de-DE")
    out = row["out"]
    assert _minutes(out) == 34
    assert "Okt" in out, f"expected a German month name in {out!r}"
    assert "Oct" not in out, f"expected no English month name in {out!r}"
    # 24-hour hour field, pinned so the comparison is not 12h/24h dependent.
    row24 = _run_node(
        f"""
        {_iso_helpers_source()}
        const iso = {json.dumps(ISO)};
        const opts = {{hour12:false, hour:'2-digit', minute:'2-digit'}};
        process.stdout.write(JSON.stringify({{
          de: _formatInIsoTz(iso, opts, 'de-DE'),
          en: _formatInIsoTz(iso, opts, 'en-US'),
        }}));
        """
    )
    assert _hour24(row24["de"]) == 15, f"German hour != 15 in {row24['de']!r}"
    assert _hour24(row24["en"]) == 15, f"English hour != 15 in {row24['en']!r}"


@needs_node
def test_offset_from_the_string_still_drives_the_wall_clock():
    """The locale must not change which zone the timestamp is read in."""
    for iso, hour, minute in (
        ("2026-10-12T15:34:00-03:00", 15, 34),
        ("2026-10-12T07:30:00+05:30", 7, 30),
        ("2026-10-12T09:00:00Z", 9, 0),
        ("2026-10-12T21:45:00+09:00", 21, 45),
    ):
        for tag in ("de-DE", "en-US"):
            row = _run_node(
                f"""
                {_iso_helpers_source()}
                process.stdout.write(JSON.stringify({{
                  out: _formatInIsoTz({json.dumps(iso)},
                                      {{hour12:false, hour:'2-digit', minute:'2-digit'}},
                                      {json.dumps(tag)}),
                }}));
                """
            )
            assert _hour24(row["out"]) == hour, (
                f"{iso} @ {tag}: hour {_hour24(row['out'])} != {hour} ({row['out']!r})"
            )
            assert _minutes(row["out"]) == minute, (
                f"{iso} @ {tag}: minute {_minutes(row['out'])} != {minute} ({row['out']!r})"
            )


@needs_node
def test_naive_and_junk_values_still_return_null_for_every_locale():
    """No usable offset -> null so the caller falls back; a locale must not
    turn a naive string into a confidently wrong zone."""
    for tag in ("de-DE", "en-US"):
        row = _run_node(
            f"""
            {_iso_helpers_source()}
            process.stdout.write(JSON.stringify({{
              naive:  _formatInIsoTz('2026-10-12T15:34:00', undefined, {json.dumps(tag)}),
              number: _formatInIsoTz(42, undefined, {json.dumps(tag)}),
              null:   _formatInIsoTz(null, undefined, {json.dumps(tag)}),
              bogus:  _formatInIsoTz('2026-13-45T99:00:00+07:00', undefined, {json.dumps(tag)}),
            }}));
            """
        )
        assert row["naive"] is None
        assert row["number"] is None
        assert row["null"] is None
        assert row["bogus"] is None


# ---------------------------------------------------------------------------
# _renderCronDetail: the call site
# ---------------------------------------------------------------------------


@needs_node
def test_panel_renders_cron_times_in_the_interface_locale():
    """The panel must hand the active interface tag to the formatter."""
    row = _run_panel(speech_tag="de-DE")
    refs = row["refs"]
    assert row["out"] == refs["de-DE"], f"{row['out']!r} != German {refs['de-DE']!r}"
    assert row["out"] != refs["en-US"], f"{row['out']!r} is the English rendering"
    assert row["out"] != refs["browser"], f"{row['out']!r} is the browser default"


@needs_node
def test_panel_without_i18n_does_not_throw():
    """share-style pages load sessions.js without i18n.js: ``_locale`` is not
    even declared, so the call site must guard with ``typeof``."""
    row = _run_panel(speech_tag=None)  # reaching here proves no ReferenceError
    assert row["out"] == row["refs"]["browser"], (
        f"{row['out']!r} != browser default {row['refs']['browser']!r}"
    )


@needs_node
def test_panel_naive_fallback_is_unchanged():
    """A naive value still renders in the browser zone, pre-fix behaviour."""
    row = _run_node(
        f"""
        var _locale = {{ _speech: 'de-DE' }};
        {_iso_helpers_source()}
        {_panel_date_expr()}
        const iso = '2026-10-12T15:34:00';
        process.stdout.write(JSON.stringify({{
          out: _fmtDate(iso),
          expected: new Date(iso).toLocaleString(),
        }}));
        """,
        tz="America/New_York",
    )
    assert row["out"] == row["expected"], (
        f"naive fallback must stay browser-zone: {row['out']!r} != {row['expected']!r}"
    )


def test_panels_call_site_guards_the_global_locale():
    """Source-level contract: the tag comes from ``_locale._speech`` behind a
    ``typeof`` guard, and it is actually passed to the formatter."""
    expr = _panel_date_expr()
    assert "typeof _locale" in expr, (
        "the cron panel must guard the global _locale with typeof (sessions.js "
        "also runs on pages that never load i18n.js)"
    )
    assert "_speech" in expr, (
        "the interface locale tag must come from _locale._speech"
    )
    # ``_isoTz`` is the bare ``_formatInIsoTz`` reference (or a null stub), so
    # the third argument is what hands the interface tag to the formatter.
    assert re.search(r"_isoTz\(\s*value\s*,\s*undefined\s*,\s*_cronLoc\s*\)", expr), (
        "the call site must pass the interface locale as the third argument to "
        f"_formatInIsoTz; got: {expr!r}"
    )


def test_panels_keeps_the_helper_out_of_scope_fallback():
    """panels.js may load before sessions.js; the null-helper path must stay."""
    detail = PANELS_JS[PANELS_JS.index("function _renderCronDetail") :][:3000]
    assert "typeof _formatInIsoTz === 'function'" in detail
    assert "new Date(value).toLocaleString()" in detail
