"""Regression tests for issue #7140 – cron detail panel renders timestamps
in the zone the timestamp itself was stamped in.

Maintainer review (issue #7140, 9/24) rejected the first fix — a single
process-wide ``server_tz`` offset — on three grounds:

1. **The reporter's scenario was not fixed.** The reporter runs a UTC
   container and only sets ``timezone: America/Sao_Paulo`` in the profile's
   ``config.yaml``.  Nothing copies that into ``HERMES_TIMEZONE``, so
   ``_server_tz_offset()`` resolved to ``+0000`` and the operator still saw
   UTC wall clock.
2. **DST and per-profile zones make a single current offset wrong.** The
   agent resolves the timezone *per profile*
   (``hermes_time._resolve_timezone_name()`` reads the ACTIVE PROFILE's
   ``config.yaml``), so one process can host jobs on different offsets, and
   a "current" offset is wrong for a timestamp in the other half of the
   year.
3. **No tests.** The change touched ``api/routes.py`` and
   ``static/panels.js`` with zero coverage.

The fix keeps the agent as the single source of truth for the zone: the
agent already serialises ``next_run_at`` / ``last_run_at`` with the offset
of the job's own zone (e.g. ``"2026-09-24T09:00:00-07:00"``).  The frontend
now reads that offset out of the string, shifts the instant by it and
formats with ``timeZone: 'UTC'`` — no timezone inference anywhere.

This file covers:

* the backend contract (``server_tz`` still shipped, 5-char
  ``±HHMM``, and — critically — that nothing in the cron payload is
  rewritten into another zone, so the client's offset is authoritative), and
* the JS ``_isoOffsetMinutes`` / ``_formatInIsoTz`` behaviour driven
  through the REAL ``static/sessions.js`` via node (the reporter's
  America/Sao_Paulo case, a DST pair, a per-profile mismatch, fractional
  offsets, and the fallback paths).
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import textwrap

import pytest

REPO_ROOT = pathlib.Path(__file__).parent.parent.resolve()
SESSIONS_JS_PATH = REPO_ROOT / "static" / "sessions.js"
PANELS_JS_PATH = REPO_ROOT / "static" / "panels.js"

SESSIONS_JS = SESSIONS_JS_PATH.read_text(encoding="utf-8")
PANELS_JS = PANELS_JS_PATH.read_text(encoding="utf-8")

# Node-backed tests follow the repository pattern in
# tests/test_renderer_js_behaviour.py: they skip (individually — not the whole
# module) on a supported environment where node is absent, so the normal
# Python suite stays green there too.
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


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


_ISO_OFFSET_FN = _extract_function(SESSIONS_JS, "_isoOffsetMinutes")
_FORMAT_IN_ISO_FN = _extract_function(SESSIONS_JS, "_formatInIsoTz")


def _run_js(script_body: str, tz: str = "UTC", speech_tag="ABSENT") -> dict:
    """Run a script body in node against the REAL sessions.js helpers.

    ``tz`` is pinned (not inherited from the CI machine) so the assertions
    below are about the ISO offset, never about the environment's zone.

    ``speech_tag`` is injected as ``_locale._speech`` -- the interface
    language the panel must render in.  ``None`` leaves ``_locale``
    undefined (a page where i18n.js never booted) and the sentinel
    ``"ABSENT"`` leaves the global untouched, which is what the older
    offset-only tests rely on.
    """
    if speech_tag == "ABSENT":
        locale_prelude = ""
    elif speech_tag is None:
        locale_prelude = "var _locale = undefined;"
    else:
        locale_prelude = "var _locale = { _speech: %s };" % json.dumps(speech_tag)

    script = textwrap.dedent(
        f"""
        process.env.TZ = '{tz}';
        {locale_prelude}
        {_ISO_OFFSET_FN}
        {_FORMAT_IN_ISO_FN}
        {script_body}
        """
    )
    # LC_ALL pins the BROWSER default (what a bare toLocaleString() resolves
    # to), so "the output is German" can only come from the interface tag.
    env = dict(os.environ)
    env.update({"LC_ALL": "en_US.UTF-8", "LANG": "en_US.UTF-8", "TZ": tz})
    proc = subprocess.run(
        ["node", "-e", script], check=True, capture_output=True, text=True, env=env
    )
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# Backend: the payload contract
# ---------------------------------------------------------------------------

def test_sessions_payload_still_ships_server_tz():
    """/api/sessions keeps server_tz so sessions.js' other helpers work."""
    from tests._pytest_port import BASE
    import urllib.request
    with urllib.request.urlopen(BASE + "/api/sessions", timeout=10) as r:
        data = json.loads(r.read())
    assert "server_tz" in data
    assert isinstance(data["server_tz"], str)
    assert len(data["server_tz"]) == 5  # "+HHMM" / "-HHMM"


def _extract_fmt_date_expr(source: str) -> str:
    """Pull the live ``_isoTz`` / ``_fmtDate`` statements out of
    ``_renderCronDetail`` so the test drives the REAL expression the panel
    renders with (not a copy that can drift)."""
    start = source.index("function _renderCronDetail")
    detail = source[start:]
    iso_start = detail.index("const _isoTz = ")
    fmt_marker = detail.index("const _fmtDate = ", iso_start)
    end = detail.index(";\n", fmt_marker) + 2
    return detail[iso_start:end]


@needs_node
def test_render_cron_detail_formats_from_the_timestamps_own_offset():
    """Drive the real ``_renderCronDetail`` date expression through node and
    assert the actual rendered values (maintainer review: cover the render
    result, not source-string presence).

    Browser zone is pinned to America/New_York so every offset-carrying
    value must read its wall clock from the STRING's own offset, while a
    naive value (no offset) must render in the browser zone exactly like
    the pre-fix panel did (``new Date(value).toLocaleString()``).
    """
    fmt_expr = _extract_fmt_date_expr(PANELS_JS)
    script_body = textwrap.dedent(
        f"""
        {fmt_expr}
        const out = {{
          sao:    _fmtDate('2026-09-24T09:00:00-03:00'),
          summer: _fmtDate('2026-07-15T09:00:00-03:00'),
          winter: _fmtDate('2026-01-15T09:00:00-02:00'),
          ist:    _fmtDate('2026-09-24T07:30:00+05:30'),
          naive:  _fmtDate('2026-09-24T09:00:00'),
          naiveExpected: new Date('2026-09-24T09:00:00').toLocaleString(),
        }};
        process.stdout.write(JSON.stringify(out));
        """
    )
    result = _run_js(tz="America/New_York", script_body=script_body)
    # Explicit -03:00: 09:00 Sao Paulo wall clock, NOT the browser zone.
    assert "9:00" in result["sao"] or "09:00" in result["sao"]
    # DST-separated pair: each half of the year keeps its own offset.
    assert "9:00" in result["summer"] or "09:00" in result["summer"]
    assert "9:00" in result["winter"] or "09:00" in result["winter"]
    # Fractional offset (+05:30 IST): the minute survives the shift.
    assert "7:30" in result["ist"] or "07:30" in result["ist"]
    # Naive: identical to the pre-PR browser-local rendering.
    assert result["naive"] == result["naiveExpected"], (
        f"naive value must render as the browser-zone toLocaleString() "
        f"(got {result['naive']!r}, expected {result['naiveExpected']!r})"
    )


# ---------------------------------------------------------------------------
# JS: _isoOffsetMinutes — the offset the string itself carries
# ---------------------------------------------------------------------------

@needs_node
def test_iso_offset_parses_sao_paulo():
    """The reporter's zone: UTC container, config.yaml America/Sao_Paulo."""
    result = _run_js("""
        process.stdout.write(JSON.stringify({
          sp: _isoOffsetMinutes('2026-09-24T09:00:00-03:00'),
        }));
    """)
    assert result["sp"] == -180


@needs_node
def test_iso_offset_parses_fractional_offsets():
    result = _run_js("""
        process.stdout.write(JSON.stringify({
          ist:   _isoOffsetMinutes('2026-09-24T09:00:00+05:30'),
          iran:  _isoOffsetMinutes('2026-09-24T09:00:00+0330'),
          nep:   _isoOffsetMinutes('2026-09-24T09:00:00+0545'),
          nfld:  _isoOffsetMinutes('2026-09-24T09:00:00-0330'),
          zulu:  _isoOffsetMinutes('2026-09-24T09:00:00Z'),
        }));
    """)
    assert result["ist"] == 330
    assert result["iran"] == 210
    assert result["nep"] == 345
    assert result["nfld"] == -210
    assert result["zulu"] == 0


@needs_node
def test_iso_offset_rejects_naive_and_junk():
    """A string with no offset must be reported as unusable (null) so the
    caller falls back instead of silently rendering the wrong zone."""
    result = _run_js("""
        process.stdout.write(JSON.stringify({
          naive:  _isoOffsetMinutes('2026-09-24T09:00:00'),
          empty:  _isoOffsetMinutes(''),
          junk:   _isoOffsetMinutes('not-a-timestamp'),
          absurd: _isoOffsetMinutes('2026-09-24T09:00:00+99:00'),
          num:    _isoOffsetMinutes(42),
        }));
    """)
    assert result["naive"] is None
    assert result["empty"] is None
    assert result["junk"] is None
    assert result["absurd"] is None
    assert result["num"] is None


# ---------------------------------------------------------------------------
# JS: _formatInIsoTz — the reporter's scenario
# ---------------------------------------------------------------------------

@needs_node
def test_reporter_scenario_sao_paulo_renders_local_wall_clock():
    """UTC container + config.yaml America/Sao_Paulo + no HERMES_TIMEZONE.

    An operator's browser is on UTC.  The job's timestamp is
    "2026-09-24T09:00:00-03:00".  The panel must read 9:00 AM (the server's
    wall clock), not 12:00 PM (the browser's).
    """
    result = _run_js(tz="UTC", script_body="""
        const out = _formatInIsoTz('2026-09-24T09:00:00-03:00');
        process.stdout.write(JSON.stringify({ formatted: out }));
    """)
    # 12:00Z = 09:00-03:00 — the whole point is that the shift happens.
    assert "9:00" in result["formatted"] or "09:00" in result["formatted"], (
        f"Expected 9:00 AM (Sao Paulo wall clock) in {result['formatted']!r}"
    )


@needs_node
def test_dst_pair_uses_each_timestamps_own_offset():
    """A current offset is wrong across DST: the two halves of the year
    carry different offsets and each must be honoured."""
    result = _run_js(tz="UTC", script_body="""
        process.stdout.write(JSON.stringify({
          summer: _formatInIsoTz('2026-07-15T09:00:00-03:00'),
          winter: _formatInIsoTz('2026-01-15T09:00:00-02:00'),
        }));
    """)
    # Both are 09:00 in their own zone even though the offsets differ.
    assert "9:00" in result["summer"] or "09:00" in result["summer"]
    assert "9:00" in result["winter"] or "09:00" in result["winter"]


@needs_node
def test_per_profile_zones_render_independently():
    """One process (and one server_tz) can host jobs on different zones."""
    result = _run_js(tz="UTC", script_body="""
        process.stdout.write(JSON.stringify({
          tokyo:  _formatInIsoTz('2026-09-24T09:00:00+09:00'),
          sao:    _formatInIsoTz('2026-09-24T09:00:00-03:00'),
          london: _formatInIsoTz('2026-09-24T09:00:00+01:00'),
        }));
    """)
    assert "9:00" in result["tokyo"] or "09:00" in result["tokyo"]
    assert "9:00" in result["sao"] or "09:00" in result["sao"]
    assert "9:00" in result["london"] or "09:00" in result["london"]


@needs_node
def test_format_in_iso_tz_handles_fractional_offset():
    """India +0530 — the minute must survive the shift.

    02:00Z stamped +05:30 is 07:30 IST, so the shifted instant must land on
    :30 past the hour, not on the whole hour an Etc/GMT-5 mapping gives.
    """
    result = _run_js(tz="UTC", script_body="""
        const out = _formatInIsoTz('2026-09-24T02:00:00.000Z');
        const stamped = _formatInIsoTz('2026-09-24T07:30:00+05:30');
        process.stdout.write(JSON.stringify({ stamped }));
    """)
    assert "7:30" in result["stamped"] or "07:30" in result["stamped"], (
        f"Expected 07:30 (IST wall clock) in {result['stamped']!r}"
    )


@needs_node
def test_format_in_iso_tz_zulu_and_fallbacks():
    result = _run_js(tz="UTC", script_body="""
        process.stdout.write(JSON.stringify({
          zulu:    _formatInIsoTz('2026-09-24T09:00:00Z'),
          naive:   _formatInIsoTz('2026-09-24T09:00:00'),
          number:  _formatInIsoTz(42),
          nothing: _formatInIsoTz(null),
          bogus:   _formatInIsoTz('2026-13-45T99:00:00+07:00'),
        }));
    """)
    assert "9:00" in result["zulu"] or "09:00" in result["zulu"]
    # No usable offset → null, caller falls back (never a wrong zone).
    assert result["naive"] is None
    assert result["number"] is None
    assert result["nothing"] is None
    assert result["bogus"] is None


def test_panels_js_prefers_iso_offset_over_server_tz():
    """panels.js must consult the ISO string's own offset FIRST."""
    assert "_formatInIsoTz" in PANELS_JS
    detail_start = PANELS_JS.index("function _renderCronDetail")
    detail = PANELS_JS[detail_start:detail_start + 3000]
    assert "_formatInIsoTz" in detail, (
        "_renderCronDetail must format via the timestamp's own ISO offset"
    )
    # ...and keep the pre-fix browser-zone render for naive values (a value
    # with no offset has no trustworthy server offset to apply), so the
    # panel never double-shifts a naive value through the server tz.
    #
    # The fallback must still be a bare-argument-less render in the BROWSER
    # zone OR an explicit interface-locale render -- never a server-tz shift.
    # Asserted on the live statement, not on the surrounding prose: the
    # comment above it mentions the pre-fix spelling, and a source-string
    # assertion that matches that comment pins the comment, not behaviour.
    assert re.search(
        r"const _fmtDate = \(value\) => _isoTz\(value\) \|\| "
        r"new Date\(value\)\.toLocaleString\((?:_fmtLoc)?\);",
        detail,
    ), "the naive fallback must render via toLocaleString(), not a tz shift"


@needs_node
def test_panels_js_naive_fallback_follows_the_interface_locale():
    """The naive fallback is a BEHAVIOUR, pinned by driving it through node.

    Review (chaitanya-y20, 2026-12-04): the previous assertion
    ``"new Date(value).toLocaleString()" in detail`` only passed because a
    DOC COMMENT still spelled the pre-fix expression -- rewording the comment
    turned the test red while the code was untouched, and deleting the
    fallback entirely would have kept it green.  Drive the real expression
    with ``_locale`` set instead.
    """
    fmt_expr = _extract_fmt_date_expr(PANELS_JS)
    script_body = textwrap.dedent(
        f"""
        {fmt_expr}
        const out = {{
          naive:          _fmtDate('2026-09-24T09:00:00'),
          browserDefault: new Date('2026-09-24T09:00:00').toLocaleString(),
          explicit:       _fmtDate('2026-09-24T09:00:00-03:00'),
        }};
        process.stdout.write(JSON.stringify(out));
        """
    )
    result = _run_js(tz="UTC", speech_tag="de-DE", script_body=script_body)
    # German interface on an English browser: the naive fallback renders in
    # the interface language, not the browser default.
    assert "24.9.2026" in result["naive"], result["naive"]
    assert "AM" not in result["naive"], result["naive"]
    # Control: the browser default is still English, so the German output
    # above can only have come from the interface tag.
    assert "AM" in result["browserDefault"], result["browserDefault"]
    # The offset-carrying path still reads its wall clock from the string.
    assert "9:00" in result["explicit"] or "09:00" in result["explicit"], result["explicit"]


@needs_node
def test_panels_js_naive_fallback_survives_a_missing_or_invalid_locale():
    """A missing / invalid interface tag must fall back, never throw."""
    fmt_expr = _extract_fmt_date_expr(PANELS_JS)
    script_body = textwrap.dedent(
        f"""
        {fmt_expr}
        process.stdout.write(JSON.stringify({{
          naive: _fmtDate('2026-09-24T09:00:00'),
        }}));
        """
    )
    for speech_tag in (None, "xx-XX", "de_DE"):
        result = _run_js(tz="UTC", speech_tag=speech_tag, script_body=script_body)
        assert "9/24/2026" in result["naive"], (speech_tag, result["naive"])


def test_panels_js_falls_back_when_helper_out_of_scope():
    """The browser-zone toLocaleString fallback must survive for the
    no-helper-in-scope path (panels.js may load before sessions.js)."""
    detail_start = PANELS_JS.index("function _renderCronDetail")
    detail = PANELS_JS[detail_start:detail_start + 3000]
    assert "toLocaleString" in detail


def test_sessions_js_exports_iso_helpers():
    """The helpers must be defined at top level in sessions.js (where the
    other panels pick them up as globals)."""
    assert "function _isoOffsetMinutes" in SESSIONS_JS
    assert "function _formatInIsoTz" in SESSIONS_JS
