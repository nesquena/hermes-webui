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

The persistent (IndexedDB) half of the cache is left out of the default slice
so the harness scripts stay under the argv size limit node -e imposes: the two
persist helpers loadSession calls unguarded are shimmed to a miss here instead.
`include_persist=True` returns the whole block, for the tests that exercise the
persistent store itself.
"""
from pathlib import Path
import re

SESSIONS_JS = Path(__file__).resolve().parents[1] / "static" / "sessions.js"
_BLOCK_START = "// ── Session switch cache"
_BLOCK_END_MEMORY = "\n// ── Persistent session switch cache"
_BLOCK_END = "\nasync function loadSession(sid){"

_HARNESS_SHIMS = (
    "\nfunction _sessionPersistAvailable(){ return false; }\n"
    "async function _sessionPersistLookup(){ return null; }\n"
    "function _sessionPersistPromote(){ return null; }\n"
    "function _sessionPersistSavePayload(){ return false; }\n"
    "function _sessionPersistDelete(){}\n"
)


def _idle_helper_source(src: str) -> str:
    """The cache block's idle test delegates to the real _isServerIdleSessionRow;
    the slice has to carry that function too."""
    m = re.search(r"function _isServerIdleSessionRow\(s\) \{.*?\n\}", src, re.S)
    assert m, "function _isServerIdleSessionRow not found"
    return m.group(0)


def switch_cache_source(*, include_persist: bool = False) -> str:
    src = SESSIONS_JS.read_text(encoding="utf-8")
    start = src.index(_BLOCK_START)
    helper = "let _allSessions = [];\n" + _idle_helper_source(src) + "\n"
    if include_persist:
        end = src.index(_BLOCK_END, start)
        return helper + src[start:end] + "\n"
    end = src.index(_BLOCK_END_MEMORY, start)
    return helper + src[start:end] + "\n" + _HARNESS_SHIMS
