"""Scheduled jobs and remaining panel timestamps follow the interface locale.

#9204 follow-up after #9224: the transcript separators, message footers, the
activity clock and the session sidebar already render in the active interface
language (``_locale._speech``).  The Scheduled jobs panel still formats
``next_run_at`` / ``last_run_at`` through ``_formatInIsoTz``, which calls
``toLocaleString(undefined, ...)`` -- so a German interface on an English
browser renders "9/24/2026, 9:00:00 AM" there while the transcript next to it
shows "24. Sept.".  Several remaining panel helpers share the same defect.

This file drives the REAL functions out of ``static/sessions.js``,
``static/panels.js`` and ``static/commands.js`` through node, with the browser
default pinned to en-US via ``LC_ALL`` and the interface locale injected as
``_locale._speech`` -- the same shape the browser runs.

The fix keeps every call site self-contained (no shared helper): several
existing tests extract these functions individually and eval them in
isolation, so a new module-level helper would surface as a ``ReferenceError``
there.  ``test_issue7140_cron_tz_display.py`` in particular pulls the live
``_isoTz`` / ``_fmtDate`` statements out of ``_renderCronDetail`` verbatim,
which is why the locale tag is computed between those two statements.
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
SESSIONS_JS_SRC = (REPO / "static" / "sessions.js").read_text(encoding="utf-8")
PANELS_JS_SRC = (REPO / "static" / "panels.js").read_text(encoding="utf-8")
COMMANDS_JS_SRC = (REPO / "static" / "commands.js").read_text(encoding="utf-8")

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")

# A German rendering of this instant (TZ=UTC, offset-carried wall clock 09:00).
DE_SEPT_24 = "24.9.2026"
EN_SEPT_24 = "9/24/2026"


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


def _extract_cron_date_expr(source: str) -> str:
    """Pull the live ``_isoTz`` / ``_fmtDate`` statements out of the panel.

    ``test_issue7140_cron_tz_display.py`` uses the identical extraction, so the
    slice must stay a self-contained expression: anything the statements
    reference has to live between them.
    """
    start = source.index("function _renderCronDetail")
    detail = source[start:]
    iso_start = detail.index("const _isoTz = ")
    fmt_marker = detail.index("const _fmtDate = ", iso_start)
    end = detail.index(";\n", fmt_marker) + 2
    return detail[iso_start:end]


def _run_js(
    body: str,
    *,
    speech_tag,
    browser_locale: str = "en_US.UTF-8",
    tz: str = "UTC",
    prelude: str = "",
) -> dict:
    """Run ``body`` in node with the real helpers and a controllable locale.

    ``speech_tag`` is injected as ``_locale._speech`` (``None`` leaves
    ``_locale`` undefined, like a page where i18n.js never booted).
    ``browser_locale`` sets LC_ALL/LANG -- what a bare ``toLocaleString()``
    resolves to.
    """
    if speech_tag is None:
        locale_prelude = "var _locale = undefined;"
    else:
        locale_prelude = "var _locale = { _speech: %s };" % json.dumps(speech_tag)

    script = textwrap.dedent(
        f"""
        process.env.TZ = '{tz}';
        {locale_prelude}
        {prelude}
        {body}
        """
    )
    env = dict(os.environ)
    env.update({"LC_ALL": browser_locale, "LANG": browser_locale, "TZ": tz})
    proc = subprocess.run(
        [NODE, "-e", script], check=True, capture_output=True, text=True, env=env
    )
    return json.loads(proc.stdout)


def _cron_prelude() -> str:
    return "\n".join(
        [
            _extract_function(SESSIONS_JS_SRC, "_isoOffsetMinutes"),
            _extract_function(SESSIONS_JS_SRC, "_formatInIsoTz"),
            _extract_cron_date_expr(PANELS_JS_SRC),
        ]
    )


def _cron_render_body() -> str:
    return textwrap.dedent(
        """
        const out = {
          explicit: _fmtDate('2026-09-24T09:00:00-03:00'),
          naive: _fmtDate('2026-09-24T09:00:00'),
          browserDefault: new Date('2026-09-24T09:00:00').toLocaleString(),
        };
        process.stdout.write(JSON.stringify(out));
        """
    )


# ---------------------------------------------------------------------------
# The Scheduled jobs panel (next/last run) -- the reviewed follow-up point
# ---------------------------------------------------------------------------

@needs_node
def test_cron_next_last_run_follow_the_interface_locale():
    """German interface + English browser: the panel renders German dates."""
    out = _run_js(
        _cron_render_body(), speech_tag="de-DE", prelude=_cron_prelude()
    )
    assert DE_SEPT_24 in out["explicit"], out["explicit"]
    assert "AM" not in out["explicit"], out["explicit"]
    # The naive fallback (no offset in the string) follows the same language.
    assert DE_SEPT_24 in out["naive"], out["naive"]
    assert "AM" not in out["naive"], out["naive"]
    # Control: the browser default itself is still English -- the German
    # output above can only come from the interface tag.
    assert "AM" in out["browserDefault"], out["browserDefault"]


@needs_node
def test_cron_panel_english_interface_stays_english():
    out = _run_js(
        _cron_render_body(), speech_tag="en-US", prelude=_cron_prelude()
    )
    assert EN_SEPT_24 in out["explicit"], out["explicit"]
    assert "AM" in out["explicit"], out["explicit"]


@needs_node
def test_cron_panel_missing_interface_locale_falls_back_to_browser():
    out = _run_js(_cron_render_body(), speech_tag=None, prelude=_cron_prelude())
    assert EN_SEPT_24 in out["explicit"], out["explicit"]


@needs_node
def test_cron_panel_invalid_locale_falls_back_without_throwing():
    out = _run_js(
        _cron_render_body(), speech_tag="xx-XX", prelude=_cron_prelude()
    )
    assert EN_SEPT_24 in out["explicit"], out["explicit"]


@needs_node
def test_cron_panel_keeps_the_timestamps_own_offset():
    """The locale must never move the wall clock the ISO offset carries."""
    out = _run_js(
        _cron_render_body(),
        speech_tag="de-DE",
        browser_locale="en_US.UTF-8",
        tz="America/New_York",
        prelude=_cron_prelude(),
    )
    # '2026-09-24T09:00:00-03:00' is 09:00 in its own zone; a browser-zone
    # regression would render 08:00 (New York) here instead.
    assert "09:00" in out["explicit"] or "9:00" in out["explicit"], out["explicit"]
    assert "08:00" not in out["explicit"], out["explicit"]


# ---------------------------------------------------------------------------
# The remaining panel / status-bar date helpers
# ---------------------------------------------------------------------------

PANEL_FNS = [
    "_kanbanFormatTimestamp",
    "_formatLlmWikiTimestamp",
    "_formatProviderQuotaReset",
    "_formatProviderQuotaLastChecked",
]

_PANEL_BODY = textwrap.dedent(
    """
    const out = {
      kanban: _kanbanFormatTimestamp('2026-09-24T09:00:00Z'),
      wiki: _formatLlmWikiTimestamp('2026-09-24T09:00:00Z'),
      quotaReset: _formatProviderQuotaReset('2026-09-24T09:00:00Z'),
      quotaChecked: _formatProviderQuotaLastChecked({
        account_limits: { fetched_at: '2026-09-24T09:00:00Z' },
      }),
    };
    process.stdout.write(JSON.stringify(out));
    """
)


def _panel_prelude() -> str:
    return "\n".join(
        [_extract_function(PANELS_JS_SRC, name) for name in PANEL_FNS]
        + ["var t = (k, v) => (v === undefined ? k : v);"]
    )


@needs_node
def test_remaining_panel_helpers_follow_the_interface_locale():
    out = _run_js(_PANEL_BODY, speech_tag="de-DE", prelude=_panel_prelude())
    for key, value in out.items():
        assert DE_SEPT_24 in value, f"{key}: {value!r}"
        assert "AM" not in value, f"{key}: {value!r}"


@needs_node
def test_remaining_panel_helpers_fall_back_to_browser_without_locale():
    out = _run_js(_PANEL_BODY, speech_tag=None, prelude=_panel_prelude())
    for key, value in out.items():
        assert EN_SEPT_24 in value, f"{key}: {value!r}"


@needs_node
def test_status_timestamp_follows_the_interface_locale():
    prelude = "\n".join(
        [
            _extract_function(COMMANDS_JS_SRC, "_formatStatusTimestamp"),
            "var t = (k, v) => (v === undefined ? k : v);",
        ]
    )
    body = textwrap.dedent(
        """
        process.stdout.write(JSON.stringify({
          status: _formatStatusTimestamp('2026-09-24T09:00:00Z'),
        }));
        """
    )
    out = _run_js(body, speech_tag="de-DE", prelude=prelude)
    assert DE_SEPT_24 in out["status"], out["status"]
    assert "AM" not in out["status"], out["status"]

    out = _run_js(body, speech_tag=None, prelude=prelude)
    assert EN_SEPT_24 in out["status"], out["status"]


# ---------------------------------------------------------------------------
# Source audit: no remaining browser-default date formatting in these paths
# ---------------------------------------------------------------------------

def _body(source: str, name: str) -> str:
    return _extract_function(source, name)


def test_no_bare_date_tolocalestring_in_the_touched_helpers():
    """Every touched helper must pass an explicit locale into its formatting.

    ``toLocaleString()`` with no argument resolves to the browser default and
    is exactly the leak this change closes.  Number formatting (``bytes``,
    counters) is a different concern and is not asserted here.
    """
    offenders = []
    for source in (PANELS_JS_SRC, COMMANDS_JS_SRC):
        for name in PANEL_FNS + [
            "_formatStatusTimestamp",
            # Review (greptile-apps, 2026-12-11): these four helpers render
            # dates too; without them in the audit, reverting any one fix
            # stays green.
            "_loadCronDetailRuns",
            "_renderExternalNotesSources",
            "_renderMemoryDetail",
            "_renderGatewayStatus",
        ]:
            try:
                body = _body(source, name)
            except ValueError:
                continue
            if re.search(r"\.toLocaleString\(\s*\)", body):
                offenders.append(name)
    assert offenders == [], offenders


# ---------------------------------------------------------------------------
# Logs panel status line: the byte count must not mix languages with the date
# ---------------------------------------------------------------------------

_LOGS_STUBS = """
var _lastLogsLines = [];
var _logsSeverityFilter = 'all';
var _els = { logsOutput: { innerHTML: '' }, logsStatus: { textContent: '' } };
function $(id) { return _els[id] || null; }
function esc(s) { return String(s); }
function t(k) { return k; }
function _filteredLogsLines() { return []; }
function _logLineSeverityClass() { return ''; }
function _syncLogsWrap() {}
function _selectedLogsTail() { return 200; }
"""

_LOGS_BODY = """
_renderLogs({ lines: [], total_bytes: 1234567, mtime: 1789722000, tail: 200 });
process.stdout.write(JSON.stringify({ status: _els.logsStatus.textContent }));
"""


@needs_node
def test_logs_status_byte_count_follows_the_interface_locale():
    """Review (chaitanya-y20, 2026-12-04): the byte count sat next to an
    already-localised date while still using the browser default, so a German
    interface on an English browser rendered the mixed
    "1,234,567 bytes · 18.9.2026, 09:00:00".

    Both halves of the status line must come from the interface locale.
    """
    fn = _extract_function(PANELS_JS_SRC, "_renderLogs")
    out = _run_js(
        _LOGS_BODY, speech_tag="de-DE", prelude=_LOGS_STUBS + fn
    )
    status = out["status"]
    # German groups thousands with a dot: 1.234.567, not 1,234,567.
    assert "1.234.567 bytes" in status, status
    assert "1,234,567" not in status, status
    # The date next to it is German too -- the whole line is one language.
    assert "18.9.2026" in status, status
    assert "AM" not in status, status


@needs_node
def test_logs_status_byte_count_falls_back_to_browser_without_locale():
    fn = _extract_function(PANELS_JS_SRC, "_renderLogs")
    out = _run_js(_LOGS_BODY, speech_tag=None, prelude=_LOGS_STUBS + fn)
    status = out["status"]
    assert "1,234,567 bytes" in status, status
    assert "9/18/2026" in status, status


@needs_node
def test_logs_status_byte_count_survives_an_invalid_locale():
    fn = _extract_function(PANELS_JS_SRC, "_renderLogs")
    out = _run_js(_LOGS_BODY, speech_tag="xx-XX", prelude=_LOGS_STUBS + fn)
    status = out["status"]
    assert "1,234,567 bytes" in status, status


def test_logs_status_source_passes_the_locale_to_the_byte_count():
    """The live statement must pass ``_loc`` -- a source-level companion to
    the behaviour test above (a bare call is the defect)."""
    fn = _extract_function(PANELS_JS_SRC, "_renderLogs")
    assert re.search(r"bytes\.toLocaleString\(_loc\)", fn), (
        "the byte count must render in the interface locale"
    )


# ---------------------------------------------------------------------------
# The four remaining date paths named in review (greptile-apps, 2026-12-11)
#
# Each helper is driven through node with its real body, the browser default
# pinned to en-US and the interface locale injected as ``_locale._speech``.
# A helper that drops its ``_loc`` argument falls back to the English browser
# default and these assertions go red.
# ---------------------------------------------------------------------------

_CRON_RUNS_STUBS = """
var _currentCronDetail = { id: 'job1' };
var _els = { cronDetailRuns: { innerHTML: '' } };
function $(id) { return _els[id] || null; }
function esc(s) { return String(s); }
function t(k) { return k; }
function jsArg(v) { return JSON.stringify(v); }
function _cronDetailMatches() { return true; }
function _cronOutputTitle() { return 'Runs'; }
function _isCronScriptJob() { return false; }
function _formatCronRunUsageStrip() { return ''; }
function _cronExpansionGet() { return false; }
function _cronRunExpandKey() { return 'k'; }
function api() {
  return Promise.resolve({
    runs: [{ filename: '2026-09-24T09-00-00.md', size: 120, modified: 1790240400 }],
    total: 1,
  });
}
"""

_CRON_RUNS_BODY = """
(async () => {
  await _loadCronDetailRuns('job1', 'key1');
  process.stdout.write(JSON.stringify({ html: _els.cronDetailRuns.innerHTML }));
})().catch((err) => { console.error(err); process.exit(1); });
"""


@needs_node
def test_cron_run_list_renders_the_locale_date_in_the_row():
    """Review (greptile-apps, 2026-12-11): the row showed ``ts`` from the
    filename while the locale-formatted ``dateStr`` was computed and never
    inserted -- the run-list surface named in the PR stayed English."""
    fn = _extract_function(PANELS_JS_SRC, "_loadCronDetailRuns").replace(
        "function _loadCronDetailRuns", "async function _loadCronDetailRuns", 1
    )
    out = _run_js(_CRON_RUNS_BODY, speech_tag="de-DE", prelude=_CRON_RUNS_STUBS + fn)
    html = out["html"]
    assert DE_SEPT_24 in html, html
    assert "AM" not in html, html
    # The raw filename timestamp stays available as the hover title.
    assert 'title="2026-09-24T09-00-00"' in html, html


@needs_node
def test_cron_run_list_falls_back_to_the_browser_without_locale():
    fn = _extract_function(PANELS_JS_SRC, "_loadCronDetailRuns").replace(
        "function _loadCronDetailRuns", "async function _loadCronDetailRuns", 1
    )
    out = _run_js(_CRON_RUNS_BODY, speech_tag=None, prelude=_CRON_RUNS_STUBS + fn)
    assert EN_SEPT_24 in out["html"], out["html"]


_EXTERNAL_NOTES_STUBS = """
var _notesSourcesData = {
  sources: [{ name: 'joplin', label: 'Joplin', active: true, tool_count: 0, tools: [] }],
  recent_ai_notes: [{ source: 'joplin', id: 'n1', title: 'Note one', updated_time: 1790240400000 }],
};
var _notesSelectedSource = 'joplin';
var _notesSearchError = '';
var _notesSearchResults = [];
var _notesPreviewNote = null;
var _notesSearchLoading = false;
var _memoryMode = 'read';
var _els = {
  memoryDetailTitle: { textContent: '' },
  memoryDetailBody: { innerHTML: '', style: {} },
  memoryDetailEmpty: { style: {} },
};
function $(id) { return _els[id] || null; }
function esc(s) { return String(s); }
function t(k, v) { return v === undefined ? k : v; }
function li() { return ''; }
function jsArg(v) { return JSON.stringify(v); }
function renderMd(s) { return s; }
function _setMemoryHeaderButtons() {}
"""

_EXTERNAL_NOTES_BODY = """
_renderExternalNotesSources();
process.stdout.write(JSON.stringify({ html: _els.memoryDetailBody.innerHTML }));
"""


@needs_node
def test_external_notes_recent_ai_timestamps_follow_the_interface_locale():
    fn = _extract_function(PANELS_JS_SRC, "_renderExternalNotesSources")
    out = _run_js(
        _EXTERNAL_NOTES_BODY, speech_tag="de-DE", prelude=_EXTERNAL_NOTES_STUBS + fn
    )
    html = out["html"]
    assert DE_SEPT_24 in html, html
    assert "AM" not in html, html


@needs_node
def test_external_notes_timestamps_fall_back_to_browser_without_locale():
    fn = _extract_function(PANELS_JS_SRC, "_renderExternalNotesSources")
    out = _run_js(
        _EXTERNAL_NOTES_BODY, speech_tag=None, prelude=_EXTERNAL_NOTES_STUBS + fn
    )
    assert EN_SEPT_24 in out["html"], out["html"]


_MEMORY_DETAIL_STUBS = """
var _memoryData = {};
var _memoryMode = 'read';
var _els = {
  memoryDetailTitle: { textContent: '' },
  memoryDetailBody: { innerHTML: '', style: {} },
  memoryDetailEmpty: { style: {} },
};
function $(id) { return _els[id] || null; }
function esc(s) { return String(s); }
function t(k, v) { return v === undefined ? k : v; }
function renderMd(s) { return s; }
function _memorySectionMeta() { return {}; }
function _memorySectionLabel() { return 'Memory'; }
function _memorySectionContent() { return 'body text'; }
function _memorySectionMtime() { return 1790240400; }
function _memorySectionPath() { return '/tmp/memory.md'; }
function _memorySectionEmpty() { return ''; }
function _setMemoryHeaderButtons() {}
function _renderExternalNotesSources() {}
"""

_MEMORY_DETAIL_BODY = """
_renderMemoryDetail('preferences');
process.stdout.write(JSON.stringify({ html: _els.memoryDetailBody.innerHTML }));
"""


@needs_node
def test_memory_detail_mtime_follows_the_interface_locale():
    fn = _extract_function(PANELS_JS_SRC, "_renderMemoryDetail")
    out = _run_js(
        _MEMORY_DETAIL_BODY, speech_tag="de-DE", prelude=_MEMORY_DETAIL_STUBS + fn
    )
    html = out["html"]
    assert DE_SEPT_24 in html, html
    assert "AM" not in html, html


@needs_node
def test_memory_detail_mtime_falls_back_to_browser_without_locale():
    fn = _extract_function(PANELS_JS_SRC, "_renderMemoryDetail")
    out = _run_js(
        _MEMORY_DETAIL_BODY, speech_tag=None, prelude=_MEMORY_DETAIL_STUBS + fn
    )
    assert EN_SEPT_24 in out["html"], out["html"]


_GATEWAY_STATUS_STUBS = """
var _els = { gatewayStatusCard: { innerHTML: '' } };
function $(id) { return _els[id] || null; }
function esc(s) { return String(s); }
function t(k, v) { return v === undefined ? k : v; }
function _gatewayActionControls() { return ''; }
function _gatewayStatusReason() { return ''; }
function _gatewayLockNote() { return ''; }
function _gatewayActionButton() { return ''; }
"""

_GATEWAY_STATUS_BODY = """
_renderGatewayStatus({
  configured: true,
  running: true,
  platforms: [],
  last_active: '2026-09-24T09:00:00Z',
});
process.stdout.write(JSON.stringify({ html: _els.gatewayStatusCard.innerHTML }));
"""


@needs_node
def test_gateway_last_active_follows_the_interface_locale():
    fn = _extract_function(PANELS_JS_SRC, "_renderGatewayStatus")
    out = _run_js(
        _GATEWAY_STATUS_BODY, speech_tag="de-DE", prelude=_GATEWAY_STATUS_STUBS + fn
    )
    html = out["html"]
    assert DE_SEPT_24 in html, html
    assert "AM" not in html, html


@needs_node
def test_gateway_last_active_falls_back_to_browser_without_locale():
    fn = _extract_function(PANELS_JS_SRC, "_renderGatewayStatus")
    out = _run_js(
        _GATEWAY_STATUS_BODY, speech_tag=None, prelude=_GATEWAY_STATUS_STUBS + fn
    )
    assert EN_SEPT_24 in out["html"], out["html"]
