"""Session switch cache: revisiting a loaded conversation skips both awaited
GET /api/session calls (metadata + messages tail), renders from the in-memory
entry, and re-syncs through the existing after-paint external-refresh probe.

The cache lives in static/sessions.js; these tests slice the cache functions
out of the real source and exercise them in node against stub sidebar rows,
and pin the hooks that keep the served path honest (lookup before the fetch,
no resolve_model / model-dropdown refetch on a hit, revalidate scheduled).
"""
import json
import re
import subprocess
from pathlib import Path


SESSIONS_JS = Path("static/sessions.js").read_text(encoding="utf-8")


def _function_body(src: str, name: str) -> str:
    m = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\b", src)
    assert m, f"{name} function not found"
    sig_end = src.find(")", m.end())
    assert sig_end != -1, f"{name} function signature not terminated"
    brace_start = src.find("{", sig_end)
    assert brace_start != -1, f"{name} function body not found"
    depth = 0
    for idx in range(brace_start, len(src)):
        ch = src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[m.start():idx + 1]
    raise AssertionError(f"{name} function body not terminated")


def _constant_declaration(src: str, name: str) -> str:
    m = re.search(
        rf"^(?:const|let|var)\s+{re.escape(name)}\s*=\s*[^;\n]+;", src, re.MULTILINE
    )
    assert m, f"{name} declaration not found"
    return m.group(0)


def _run_node(script: str) -> dict:
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    if result.returncode != 0:
        raise AssertionError(f"node failed: {result.stderr}")
    return json.loads(result.stdout)


_CACHE_FUNCTIONS = [
    "_sessionSwitchCacheClone",
    "_sessionSwitchCacheStamp",
    "_sessionSwitchCacheIdle",
    "_sessionSwitchCacheRow",
    "_sessionSwitchCacheTouch",
    "_sessionSwitchCacheInvalidate",
    "_sessionSwitchCachePutMeta",
    "_sessionSwitchCachePutMessages",
    "_sessionSwitchCachePutResolvedModel",
    "_sessionSwitchCacheLookup",
    "_sessionSwitchCacheMessages",
]


def _build_node_probe(extra_before_main: str = "") -> str:
    parts = [
        "const assert = require('assert');",
        _constant_declaration(SESSIONS_JS, "_SESSION_SWITCH_CACHE_MAX"),
        "const _sessionSwitchCache = new Map();",
        "let _allSessions = [];",
        _function_body(SESSIONS_JS, "_isServerIdleSessionRow"),
    ]
    for fn in _CACHE_FUNCTIONS:
        parts.append(_function_body(SESSIONS_JS, fn))
    parts.append(extra_before_main)
    parts.append("console.log(JSON.stringify(RESULT));")
    return "\n".join(parts)


def test_cache_functions_behavior_in_node():
    probe = r"""
const RESULT = {};
const meta = (over) => ({session: Object.assign({
  session_id: 's1', message_count: 4, visible_message_count: 4,
  last_message_at: 1000, model: 'm1',
}, over || {})});
const msgs = (over) => ({session: Object.assign({
  session_id: 's1', message_count: 4, visible_message_count: 4,
  last_message_at: 1000, messages: [{role: 'user', content: 'hi'}],
}, over || {})});
const row = (over) => Object.assign({
  session_id: 's1', message_count: 4, visible_message_count: 4,
  last_message_at: 1000,
}, over || {});

// No entry until both halves are stored.
_allSessions = [row()];
_sessionSwitchCachePutMeta('s1', meta());
RESULT.afterMetaOnly = _sessionSwitchCacheLookup('s1');
_sessionSwitchCachePutMessages('s1', msgs(), 30);
RESULT.hit = !!_sessionSwitchCacheLookup('s1');
RESULT.hitModelResolved = _sessionSwitchCacheLookup('s1').model_resolved;

// Messages lookup honours the requested window shape and hands back a copy.
const m30 = _sessionSwitchCacheMessages('s1', 30);
RESULT.msgs30 = !!(m30 && m30.session && m30.session.messages.length === 1);
RESULT.msgsOtherLimit = _sessionSwitchCacheMessages('s1', 50);
RESULT.msgsNoLimit = _sessionSwitchCacheMessages('s1', null);
m30.session.messages[0].content = 'mutated';
RESULT.msgsIsolated = _sessionSwitchCacheMessages('s1', 30).session.messages[0].content === 'hi';

// Sidebar row moving on invalidates the hit.
_allSessions = [row({message_count: 5, visible_message_count: 5})];
RESULT.countMoved = _sessionSwitchCacheLookup('s1');
_allSessions = [row({last_message_at: 2000})];
RESULT.lastMoved = _sessionSwitchCacheLookup('s1');
_allSessions = [row({is_streaming: true})];
RESULT.streamingRow = _sessionSwitchCacheLookup('s1');
_allSessions = [];
RESULT.missingRow = _sessionSwitchCacheLookup('s1');

// A row whose raw count drifted but whose visible count still matches is a hit
// (server merges state.db rows; the visible total is the shared field).
_allSessions = [row({message_count: 6})];
RESULT.visibleStillMatches = !!_sessionSwitchCacheLookup('s1');

// Model resolution folds into the cached metadata so a hit can skip the probe.
_sessionSwitchCachePutResolvedModel('s1', {
  model: 'm2', model_provider: 'prov', context_length: 128000,
});
const resolved = _sessionSwitchCacheLookup('s1');
RESULT.resolvedFlag = resolved.model_resolved;
RESULT.resolvedMetaModel = resolved.meta.session.model;
RESULT.resolvedMetaCtx = resolved.meta.session.context_length;

// A live session is never cached, and storing one evicts the stale entry.
_allSessions = [row()];
_sessionSwitchCachePutMeta('s1', meta({is_streaming: true}));
RESULT.liveNotCached = _sessionSwitchCacheLookup('s1');
_sessionSwitchCachePutMessages('s1', msgs({is_streaming: true}), 30);
RESULT.stillNotCached = _sessionSwitchCacheLookup('s1');

// A fresh metadata payload without a messages half is not servable.
_sessionSwitchCachePutMeta('s1', meta());
RESULT.metaOnlyAgain = _sessionSwitchCacheLookup('s1');

// LRU cap: the oldest entry is dropped, most recent survive.
for (let i = 2; i <= 12; i++) {
  const sid = 'sx' + i;
  _allSessions.push(row({session_id: sid}));
  _sessionSwitchCachePutMeta(sid, meta({session_id: sid}));
  _sessionSwitchCachePutMessages(sid, msgs({session_id: sid}), 30);
}
RESULT.size = _sessionSwitchCache.size;
RESULT.max = _SESSION_SWITCH_CACHE_MAX;
RESULT.oldestEvicted = _sessionSwitchCache.has('s1') === false;
RESULT.newestKept = _sessionSwitchCache.has('sx12') === true;
"""
    out = _run_node(_build_node_probe(probe))
    assert out["afterMetaOnly"] is None
    assert out["hit"] is True
    assert out["hitModelResolved"] is False
    assert out["msgs30"] is True
    assert out["msgsOtherLimit"] is None
    assert out["msgsNoLimit"] is None
    assert out["msgsIsolated"] is True
    assert out["countMoved"] is None
    assert out["lastMoved"] is None
    assert out["streamingRow"] is None
    assert out["missingRow"] is None
    assert out["visibleStillMatches"] is True
    assert out["resolvedFlag"] is True
    assert out["resolvedMetaModel"] == "m2"
    assert out["resolvedMetaCtx"] == 128000
    assert out["liveNotCached"] is None
    assert out["stillNotCached"] is None
    assert out["metaOnlyAgain"] is None
    assert out["size"] == 8
    assert out["max"] == 8
    assert out["oldestEvicted"] is True
    assert out["newestKept"] is True


def test_load_session_consults_cache_before_metadata_fetch():
    body = _function_body(SESSIONS_JS, "loadSession")
    lookup_at = body.find("_switchCacheHit = _sessionSwitchCacheLookup(sid)")
    fetch_at = body.find("messages=0&resolve_model=0")
    assert lookup_at != -1, "loadSession never consults the switch cache"
    assert fetch_at != -1, "loadSession lost its metadata fetch"
    assert lookup_at < fetch_at, "cache lookup must run before the metadata fetch"
    assert "if (!forceReload) _switchCacheHit = _sessionSwitchCacheLookup(sid)" in body
    assert "_sessionSwitchCachePutMeta(sid, data);" in body
    assert "if (!_switchCacheHit) {" in body


def test_load_session_skips_per_visit_calls_on_cache_hit():
    body = _function_body(SESSIONS_JS, "loadSession")
    # The model dropdown refetch stays (it re-syncs the <select> option list and
    # selection; it is deferred after first paint and skipping it would leave the
    # previous session's model chip). Only the resolve_model probe is skipped.
    assert "if(!_switchCacheHit || !_switchCacheHit.model_resolved) _resolveSessionModelForDisplaySoon(sid);" in body
    assert "S.session._modelResolutionDeferred=!(_switchCacheHit && _switchCacheHit.model_resolved);" in body
    # Both _ensureMessagesLoaded call sites keep their exact signature (existing
    # structural tests pin it); the hit is resolved inside via the cache entry.
    assert body.count("await _ensureMessagesLoaded(sid, {force:_keepStaleUntilLoaded, loadGeneration:_loadGeneration});") == 2
    assert "switchCache:" not in body


def test_load_session_schedules_after_paint_revalidate_on_hit():
    body = _function_body(SESSIONS_JS, "loadSession")
    assert "refreshActiveSessionIfExternallyUpdated('switch-cache-revalidate')" in body
    assert "if (_switchCacheHit && typeof _deferSessionSideEffect === 'function')" in body


def test_ensure_messages_loaded_serves_from_cache_and_stores_fetch():
    body = _function_body(SESSIONS_JS, "_ensureMessagesLoaded")
    assert "_sessionSwitchCacheMessages(sid, boundedReloadLimit)" in body
    assert "if (!opts.force) {" in body
    assert "if (!_servedFromSwitchCache) {" in body
    assert "_sessionSwitchCachePutMessages(sid, data, boundedReloadLimit);" in body
    # The messages PUT api call sits behind the served-from-cache guard.
    guard_at = body.find("if (!_servedFromSwitchCache) {")
    api_at = body.find("messages=1&resolve_model=0")
    assert api_at != -1 and guard_at < api_at


def test_model_resolution_updates_cached_entry():
    body = _function_body(SESSIONS_JS, "_resolveSessionModelForDisplaySoon")
    assert "_sessionSwitchCachePutResolvedModel(sid, data.session);" in body
