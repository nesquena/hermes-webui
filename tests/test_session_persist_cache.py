"""Persistent session switch cache (IndexedDB) in static/sessions.js.

The memory switch cache is per-tab and dies on reload; the phone PWA needs a
copy that survives a relaunch and covers every unfinished conversation. These
tests slice the real cache block out of static/sessions.js, run it in node
against a tiny in-memory IndexedDB stub, and pin the wiring that makes the
persistent half live (async fallback in loadSession, prefetch after the sidebar
list lands, invalidation, and no service-worker involvement).
"""
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _switch_cache_src import switch_cache_source  # noqa: E402

SESSIONS_JS = Path("static/sessions.js").read_text(encoding="utf-8")
SW_JS = Path("static/sw.js").read_text(encoding="utf-8")


def _run_node(script: str) -> dict:
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    if result.returncode != 0:
        raise AssertionError(f"node failed: {result.stderr}")
    return json.loads(result.stdout)


def _function_body(src: str, name: str) -> str:
    import re
    m = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\b", src)
    assert m, f"{name} function not found"
    sig_end = src.find(")", m.end())
    brace_start = src.find("{", sig_end)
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


_FAKE_IDB = r"""
const __stores = {entries: new Map(), index: new Map()};
const __db = {
  objectStoreNames: {contains: (n) => Object.prototype.hasOwnProperty.call(__stores, n)},
  createObjectStore: () => {},
  transaction(names, mode){
    const tx = {oncomplete: null, onerror: null, onabort: null, _aborted: false,
      abort(){ this._aborted = true; if (this.onabort) this.onabort(); }};
    const steps = [];
    const mk = (name) => ({
      put(v){ steps.push(() => { __stores[name].set(v.sid, JSON.parse(JSON.stringify(v))); }); },
      delete(sid){ steps.push(() => { __stores[name].delete(sid); }); },
      get(sid){ const req = {}; steps.push(() => { req.result = __stores[name].get(sid); if (req.onsuccess) req.onsuccess(); }); return req; },
      getAll(){ const req = {}; steps.push(() => { req.result = Array.from(__stores[name].values()); if (req.onsuccess) req.onsuccess(); }); return req; },
    });
    tx.objectStore = mk;
    setTimeout(() => { if (tx._aborted) return; steps.forEach((f) => f()); if (tx.oncomplete) tx.oncomplete(); }, 0);
    return tx;
  }
};
global.indexedDB = { open(){ const req = {}; setTimeout(() => { req.result = __db; if (req.onupgradeneeded) req.onupgradeneeded(); if (req.onsuccess) req.onsuccess(); }, 0); return req; } };
const __persistCalls = {count: 0};
Object.defineProperty(globalThis, 'navigator', {configurable: true, value: {
  storage: {
    persisted: () => Promise.resolve(false),
    persist: () => { __persistCalls.count += 1; return Promise.resolve(true); },
  },
}});
const S = {activeProfile: 'default'};
function _isCronSessionForUnread(s){ return String(s && s.session_source || '').toLowerCase() === 'cron'; }
"""

_PROBE_BODY = r"""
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
const tick = () => new Promise((r) => setTimeout(r, 10));

(async () => {
  _allSessions = [row()];

  // Save a complete pair, then read it back from the persistent store.
  RESULT.saved = _sessionPersistSavePayload('s1', meta(), msgs(), 30, false);
  await tick();
  const stored = await _sessionPersistLookup('s1');
  RESULT.lookupHit = !!(stored && stored.meta && stored.msgs);
  RESULT.lookupLimit = stored ? stored.limit : null;

  // A sidebar row that moved on, or is no longer idle, never serves the copy.
  _allSessions = [row({message_count: 5, visible_message_count: 5})];
  RESULT.staleStamp = await _sessionPersistLookup('s1');
  _allSessions = [row({is_streaming: true})];
  RESULT.streamingRow = await _sessionPersistLookup('s1');
  _allSessions = [];

  // Promotion fills the memory cache, so the normal serve path hits.
  _allSessions = [row()];
  const promoted = _sessionPersistPromote('s1', stored);
  RESULT.promoted = !!promoted;
  RESULT.memoryHit = !!_sessionSwitchCacheLookup('s1');

  // Delete removes both halves from the store.
  _sessionPersistDelete('s1');
  await tick();
  RESULT.afterDelete = await _sessionPersistLookup('s1');

  // Trim keeps the newest rows under the entry cap and the byte cap.
  await _sessionPersistTx('readwrite', (h) => {
    for (let i = 0; i < 62; i++) h.index.put({sid: 't' + i, savedAt: 1000 + i, bytes: 10, stamp: {}});
  });
  await tick();
  await _sessionPersistTrim();
  await tick();
  const idx = await _sessionPersistIndexAll();
  RESULT.trimCount = Object.keys(idx).length;
  RESULT.trimKeptOldest = !!idx['t0'];
  RESULT.trimKeptNewest = !!idx['t61'];
  await _sessionPersistTx('readwrite', (h) => {
    Object.keys(idx).forEach((sid) => { h.entries.delete(sid); h.index.delete(sid); });
  });
  await tick();

  await _sessionPersistTx('readwrite', (h) => {
    for (let i = 0; i < 3; i++) h.index.put({sid: 'b' + i, savedAt: 2000 + i, bytes: 20 * 1024 * 1024, stamp: {}});
  });
  await tick();
  await _sessionPersistTrim();
  await tick();
  const idxBytes = await _sessionPersistIndexAll();
  RESULT.byteCapKept = Object.keys(idxBytes).length;
  RESULT.byteCapKeptNewest = !!idxBytes['b2'];
  await _sessionPersistTx('readwrite', (h) => {
    Object.keys(idxBytes).forEach((sid) => { h.entries.delete(sid); h.index.delete(sid); });
  });
  await tick();

  // Quota path: an explicit smaller cap keeps only the newest rows.
  await _sessionPersistTx('readwrite', (h) => {
    for (let i = 0; i < 6; i++) h.index.put({sid: 'q' + i, savedAt: 3000 + i, bytes: 10, stamp: {}});
  });
  await tick();
  await _sessionPersistTrim(2, 1024 * 1024);
  await tick();
  const idxHalf = await _sessionPersistIndexAll();
  RESULT.halfTrimKept = Object.keys(idxHalf).length;
  RESULT.halfTrimKeptNewest = !!idxHalf['q5'];

  // Persistent storage requested once (the first save already asked).
  _sessionPersistRequestStorage();
  _sessionPersistRequestStorage();
  await tick();
  RESULT.persistAsked = __persistCalls.count;

  // Prefetch queue: unfinished, idle, non-cron, same profile, newest first.
  _allSessions = [
    row({session_id: 'live', is_streaming: true}),
    row({session_id: 'arch', archived: true}),
    row({session_id: 'done', done_at: 123}),
    row({session_id: 'cron', session_source: 'cron'}),
    row({session_id: 'empty', message_count: 0, visible_message_count: 0}),
    row({session_id: 'other', profile: 'ada'}),
    row({session_id: 'old', last_message_at: 10}),
    row({session_id: 'new', last_message_at: 99}),
  ];
  const cands = _sessionPersistPrefetchCandidates().map((s) => s.session_id);
  RESULT.candidates = cands;

  console.log(JSON.stringify(RESULT));
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
"""


def test_persistent_cache_roundtrip_in_node():
    script = _FAKE_IDB + switch_cache_source(include_persist=True) + _PROBE_BODY
    out = _run_node(script)

    assert out["saved"] is True
    assert out["lookupHit"] is True
    assert out["lookupLimit"] == 30
    assert out["staleStamp"] is None
    assert out["streamingRow"] is None
    assert out["promoted"] is True
    assert out["memoryHit"] is True
    assert out["afterDelete"] is None
    assert out["trimCount"] == 60
    assert out["trimKeptOldest"] is False
    assert out["trimKeptNewest"] is True
    assert out["byteCapKept"] == 1
    assert out["byteCapKeptNewest"] is True
    assert out["halfTrimKept"] == 2
    assert out["halfTrimKeptNewest"] is True
    assert out["persistAsked"] == 1
    assert out["candidates"] == ["new", "old"]


def test_load_session_falls_back_to_persistent_cache_before_fetch():
    body = _function_body(SESSIONS_JS, "loadSession")
    lookup_at = body.find("await _sessionPersistLookup(sid)")
    fetch_at = body.find("messages=0&resolve_model=0")
    assert lookup_at != -1, "loadSession never consults the persistent cache"
    assert fetch_at != -1
    assert lookup_at < fetch_at, "persistent lookup must run before the metadata fetch"
    assert "_sessionPersistPromote(sid, _persisted)" in body
    assert "if (!_isCurrentLoad())" in body[lookup_at:lookup_at + 400]


def test_prefetch_scheduled_after_sidebar_list():
    body = _function_body(SESSIONS_JS, "_applySessionListPayload")
    list_at = body.find("_allSessions = _mergeOptimisticFirstTurnSessions(serverSessions);")
    sched_at = body.find("_sessionPersistPrefetchSchedule()")
    assert list_at != -1 and sched_at != -1
    assert list_at < sched_at


def test_invalidation_and_writes_reach_the_persistent_store():
    assert "_sessionPersistDelete(sid)" in _function_body(SESSIONS_JS, "_sessionSwitchCacheInvalidate")
    assert "_sessionPersistSaveFromMemory(sid)" in _function_body(SESSIONS_JS, "_sessionSwitchCachePutMessages")
    assert "_sessionPersistSaveFromMemory(sid)" in _function_body(SESSIONS_JS, "_sessionSwitchCachePutResolvedModel")


def test_service_worker_still_never_caches_api():
    assert "url.pathname.startsWith('/api/')" in SW_JS
    assert "indexedDB" not in SW_JS
