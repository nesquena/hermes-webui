"""Session switch cache: a reopened conversation still awaits its metadata read
(the authority for which session is on screen) and stops paying for the messages
tail when the fresh metadata carries the stamp that transcript was fetched under.

The cache lives in static/sessions.js; these tests slice the cache functions
out of the real source and exercise them in node against stub payloads, and pin
the hooks that keep the served path honest (the metadata fetch always runs,
the transcript is served from the entry the metadata read validated, a moved
stamp drops the stored transcript, the network tail is stored again).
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
    "_sessionSwitchCacheStampMatches",
    "_sessionSwitchCacheKey",
    "_sessionSwitchCacheIdle",
    "_sessionSwitchCacheTouch",
    "_sessionSwitchCacheInvalidate",
    "_sessionSwitchCachePutMeta",
    "_sessionSwitchCachePutMessages",
    "_sessionSwitchCacheDropMessages",
    "_sessionSwitchCacheMessages",
]


def _build_node_probe(extra_before_main: str = "") -> str:
    parts = [
        "const assert = require('assert');",
        _constant_declaration(SESSIONS_JS, "_SESSION_SWITCH_CACHE_MAX"),
        "const _sessionSwitchCache = new Map();",
        _function_body(SESSIONS_JS, "_isServerIdleSessionRow"),
        "function _sessionPersistSavePayload(){ return true; }",
        "function _sessionPersistDelete(){}",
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
  last_message_at: 1000, transcript_generation: 7, anchor_scene_updated_at: 500,
}, over || {})});
const msgs = (over) => ({session: Object.assign({
  session_id: 's1', message_count: 4, visible_message_count: 4,
  last_message_at: 1000, transcript_generation: 7, anchor_scene_updated_at: 500,
  messages: [{role: 'user', content: 'hi'}],
}, over || {})});

// The metadata read opens an entry; there is no transcript until one is fetched.
_sessionSwitchCachePutMeta('s1', meta());
RESULT.beforeMessages = _sessionSwitchCacheMessages('s1', 30);
_sessionSwitchCachePutMessages('s1', msgs(), 30);
const served = _sessionSwitchCacheMessages('s1', 30);
RESULT.served = !!(served && served.session && served.session.messages.length === 1);
RESULT.otherLimit = _sessionSwitchCacheMessages('s1', 50);
RESULT.noLimit = _sessionSwitchCacheMessages('s1', null);

// Serve hands back a clone: render-path mutations never reach the entry.
served.session.messages[0].content = 'mutated';
RESULT.isolated = _sessionSwitchCacheMessages('s1', 30).session.messages[0].content === 'hi';

// A fresh metadata read with the same stamp keeps the transcript ...
_sessionSwitchCachePutMeta('s1', meta());
RESULT.keptOnSameStamp = !!_sessionSwitchCacheMessages('s1', 30);

// ... and an explicit force-reload drops it without touching the stamp.
_sessionSwitchCacheDropMessages('s1');
RESULT.droppedOnForce = _sessionSwitchCacheMessages('s1', 30);
_sessionSwitchCachePutMessages('s1', msgs(), 30);
RESULT.refilledAfterForce = !!_sessionSwitchCacheMessages('s1', 30);

// ... and one that moved drops it: the counts, the generation, or the anchor
// scene a settled turn persisted without moving any count.
_sessionSwitchCachePutMeta('s1', meta({message_count: 5, visible_message_count: 5}));
RESULT.droppedOnCount = _sessionSwitchCacheMessages('s1', 30);
_sessionSwitchCachePutMessages('s1', msgs({message_count: 5, visible_message_count: 5}), 30);
_sessionSwitchCachePutMeta('s1', meta({message_count: 5, visible_message_count: 5, last_message_at: 2000}));
RESULT.droppedOnTimestamp = _sessionSwitchCacheMessages('s1', 30);
_sessionSwitchCachePutMessages('s1', msgs({message_count: 5, visible_message_count: 5, last_message_at: 2000}), 30);
_sessionSwitchCachePutMeta('s1', meta({message_count: 5, visible_message_count: 5, last_message_at: 2000, transcript_generation: 8}));
RESULT.droppedOnGeneration = _sessionSwitchCacheMessages('s1', 30);
_sessionSwitchCachePutMessages('s1', msgs({message_count: 5, visible_message_count: 5, last_message_at: 2000, transcript_generation: 8}), 30);
_sessionSwitchCachePutMeta('s1', meta({message_count: 5, visible_message_count: 5, last_message_at: 2000, transcript_generation: 8, anchor_scene_updated_at: 501}));
RESULT.droppedOnAnchorScene = _sessionSwitchCacheMessages('s1', 30);

// A raw count drift whose visible count still matches keeps the transcript
// (server merges state.db rows; the visible total is the shared field).
_sessionSwitchCachePutMessages('s1', msgs({message_count: 5, visible_message_count: 5, last_message_at: 2000, transcript_generation: 8, anchor_scene_updated_at: 501}), 30);
_sessionSwitchCachePutMeta('s1', meta({message_count: 6, visible_message_count: 5, last_message_at: 2000, transcript_generation: 8, anchor_scene_updated_at: 501}));
RESULT.visibleStillMatches = !!_sessionSwitchCacheMessages('s1', 30);

// A tail whose stamp no longer matches the metadata read is not stored.
_sessionSwitchCachePutMeta('s2', meta({session_id: 's2'}));
_sessionSwitchCachePutMessages('s2', msgs({session_id: 's2', last_message_at: 9999}), 30);
RESULT.mismatchedTailNotStored = _sessionSwitchCacheMessages('s2', 30);

// The same session id under two profiles is two entries: a lookup for one
// profile never answers with another profile's transcript.
_sessionSwitchCachePutMeta('dup', meta({session_id: 'dup', profile: 'ada'}));
_sessionSwitchCachePutMessages('dup', msgs({session_id: 'dup', profile: 'ada'}), 30);
RESULT.profileIsolated = _sessionSwitchCacheMessages('dup', 30, 'default') === null &&
  !!_sessionSwitchCacheMessages('dup', 30, 'ada');

// After a rename the metadata read reports updated_at while the tail still
// carries the last message timestamp: updated_at agreeing keeps the copy.
_sessionSwitchCachePutMeta('ren', meta({session_id: 'ren', last_message_at: 2500, updated_at: 2500}));
_sessionSwitchCachePutMessages('ren', msgs({session_id: 'ren', last_message_at: 2000, updated_at: 2500}), 30);
RESULT.renameTimestampMatch = !!_sessionSwitchCacheMessages('ren', 30);
// ... and a real new message moves updated_at and the counts: dropped.
_sessionSwitchCachePutMeta('ren', meta({session_id: 'ren', message_count: 5, visible_message_count: 5, last_message_at: 3000, updated_at: 3000}));
RESULT.renameNewMessageDropped = _sessionSwitchCacheMessages('ren', 30) === null;

// A live session is never cached, and a metadata read of one evicts the entry.
_sessionSwitchCachePutMeta('s3', meta({session_id: 's3'}));
_sessionSwitchCachePutMessages('s3', msgs({session_id: 's3'}), 30);
RESULT.storedIdle = !!_sessionSwitchCacheMessages('s3', 30);
_sessionSwitchCachePutMessages('s3', msgs({session_id: 's3', is_streaming: true}), 30);
RESULT.livePutEvicts = _sessionSwitchCacheMessages('s3', 30);
_sessionSwitchCachePutMeta('s3', meta({session_id: 's3', active_stream_id: 'st1'}));
RESULT.liveMetaEvicts = _sessionSwitchCacheMessages('s3', 30);

// LRU cap: the oldest entry is dropped, most recent survive.
for (let i = 2; i <= 12; i++) {
  const sid = 'sx' + i;
  _sessionSwitchCachePutMeta(sid, meta({session_id: sid}));
  _sessionSwitchCachePutMessages(sid, msgs({session_id: sid}), 30);
}
RESULT.size = _sessionSwitchCache.size;
RESULT.max = _SESSION_SWITCH_CACHE_MAX;
RESULT.oldestEvicted = _sessionSwitchCache.has('default:s2') === false && _sessionSwitchCache.has('default:s1') === false;
RESULT.newestKept = _sessionSwitchCache.has('default:sx12') === true;
"""
    out = _run_node(_build_node_probe(probe))
    assert out["beforeMessages"] is None
    assert out["served"] is True
    assert out["otherLimit"] is None
    assert out["noLimit"] is None
    assert out["isolated"] is True
    assert out["keptOnSameStamp"] is True
    assert out["droppedOnForce"] is None
    assert out["refilledAfterForce"] is True
    assert out["droppedOnCount"] is None
    assert out["droppedOnTimestamp"] is None
    assert out["droppedOnGeneration"] is None
    assert out["droppedOnAnchorScene"] is None
    assert out["visibleStillMatches"] is True
    assert out["mismatchedTailNotStored"] is None
    assert out["profileIsolated"] is True
    assert out["renameTimestampMatch"] is True
    assert out["renameNewMessageDropped"] is True
    assert out["storedIdle"] is True
    assert out["livePutEvicts"] is None
    assert out["liveMetaEvicts"] is None
    assert out["size"] == 8
    assert out["max"] == 8
    assert out["oldestEvicted"] is True
    assert out["newestKept"] is True


def test_stamp_carries_the_anchor_scene_fingerprint():
    """A settled worklog is persisted onto its message without moving any count."""
    stamp_src = _function_body(SESSIONS_JS, "_sessionSwitchCacheStamp")
    assert "anchor_scene_updated_at" in stamp_src, (
        "an anchor-scene write does not move the stamp, so a cached transcript "
        "would render without the settled worklog the server persists later"
    )
    assert "transcript_generation" in stamp_src
    matches_src = _function_body(SESSIONS_JS, "_sessionSwitchCacheStampMatches")
    assert "anchor_scene_updated_at" in matches_src


def test_load_session_always_fetches_metadata_before_serving_the_transcript():
    body = _function_body(SESSIONS_JS, "loadSession")
    fetch_at = body.find("messages=0&resolve_model=0")
    assert fetch_at != -1, "loadSession lost its metadata fetch"
    assert "_sessionSwitchCacheLookup" not in body, (
        "the metadata read is the pending window of a switch and the authority "
        "for the cache stamp; serving it from the cache removes both"
    )
    assert "_switchCacheHit" not in body
    put_meta_at = body.find("_sessionSwitchCachePutMeta(sid, data);")
    assert put_meta_at != -1, "loadSession no longer records the metadata stamp"
    assert fetch_at < put_meta_at
    # The persistent copy is looked up only after the metadata read validated
    # the entry's stamp.
    assert put_meta_at < body.find("await _sessionPersistLookup(sid,")
    assert "if (_persisted) _sessionPersistPromote(sid, _persisted," in body
    assert "if (!_isCurrentLoad())" in body[body.find("await _sessionPersistLookup(sid,"):][:400]
    # A forced load never answers from the cache.
    drop_at = body.find("_sessionSwitchCacheDropMessages(sid, ")
    assert drop_at != -1 and "if (forceReload) {" in body[put_meta_at:drop_at]


def test_load_session_keeps_the_deferred_model_probe():
    body = _function_body(SESSIONS_JS, "loadSession")
    assert "S.session._modelResolutionDeferred=true;" in body
    assert "\n  _resolveSessionModelForDisplaySoon(sid);" in body
    # Both _ensureMessagesLoaded call sites keep their exact signature (existing
    # structural tests pin it); the cache is resolved inside via the entry.
    assert body.count("await _ensureMessagesLoaded(sid, {force:_keepStaleUntilLoaded, loadGeneration:_loadGeneration});") == 2
    assert "switchCache:" not in body


def test_ensure_messages_loaded_serves_from_cache_and_stores_fetch():
    body = _function_body(SESSIONS_JS, "_ensureMessagesLoaded")
    assert "_sessionSwitchCacheMessages(sid, boundedReloadLimit, " in body
    assert "if (!opts.force) {" in body
    assert "if (!_servedFromSwitchCache) {" in body
    assert "_sessionSwitchCachePutMessages(sid, data, boundedReloadLimit);" in body
    # The cached transcript is only adopted when it exists; the network call
    # keeps its pinned shape (tests/test_api_timeout.py greps the same text).
    assert "data = data || await api(" in body


def test_load_session_never_reads_data_before_the_401_guard():
    """api() returns undefined after a 401 redirect; the cache reads inside the
    try must not dereference data.session, or an expired login shows a load
    error before the `if (!data)` guard can handle it."""
    body = _function_body(SESSIONS_JS, "loadSession")
    try_start = body.find("messages=0&resolve_model=0")
    try_end = body.find("} catch(e) {", try_start)
    assert try_start != -1 and try_end != -1
    meta_part = body[try_start:try_end]
    assert meta_part.count("data && data.session && data.session.profile") >= 3
    stripped = meta_part.replace("data && data.session && data.session.profile", "")
    assert "data.session" not in stripped, (
        "a bare data.session read inside the try throws when api() returned "
        "undefined on a 401 redirect"
    )


def test_switch_cache_idle_delegates_to_the_shared_helper():
    idle_src = _function_body(SESSIONS_JS, "_sessionSwitchCacheIdle")
    assert "_isServerIdleSessionRow(session)" in idle_src
    assert "is_streaming" not in idle_src, (
        "the idle rule lives in _isServerIdleSessionRow only; a second copy "
        "drifts when idle fields change"
    )
