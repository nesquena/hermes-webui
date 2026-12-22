"""Source slice for the session switch cache in static/sessions.js.

Function-slicing harnesses in this suite extract single functions out of
static/sessions.js and eval them in node/vm against hand-rolled stubs. A sliced
loadSession() / _ensureMessagesLoaded() now calls the switch-cache helpers, so
those harnesses have to carry the real cache block too — same convention as
tests.js_source_extract: resolve the closure in the harness, never guard the
call in product code (a typeof guard there would be a silent production kill
switch).

The slice always declares `let _allSessions = []` because the cache helpers
read the sidebar rows through that module global; with no rows the lookup
always misses, which is exactly what a harness without a sidebar wants.
"""
from pathlib import Path

SESSIONS_JS = Path(__file__).resolve().parents[1] / "static" / "sessions.js"
_BLOCK_START = "// ── Session switch cache"
_BLOCK_END = "\nasync function loadSession(sid){"


def switch_cache_source() -> str:
    src = SESSIONS_JS.read_text(encoding="utf-8")
    start = src.index(_BLOCK_START)
    end = src.index(_BLOCK_END, start)
    return "let _allSessions = [];\n" + src[start:end] + "\n"
