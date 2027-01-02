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
      clear(){ steps.push(() => { __stores[name].clear(); }); },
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

  // Save a transcript tail against a metadata stamp, then read it back.
  const metaPayload = meta();
  RESULT.saved = _sessionPersistSavePayload('s1', msgs(), 30, _sessionSwitchCacheStamp(metaPayload.session));
  await tick();
  // The lookup only answers once a metadata read put the entry's stamp in place.
  RESULT.lookupWithoutEntry = await _sessionPersistLookup('s1');
  _sessionSwitchCachePutMeta('s1', metaPayload);
  const stored = await _sessionPersistLookup('s1');
  RESULT.lookupHit = !!(stored && stored.msgs);
  RESULT.lookupLimit = stored ? stored.limit : null;

  // A metadata read that moved on never serves the copy — and one whose only
  // move is the anchor scene a settled turn persisted does not either.
  _sessionSwitchCachePutMeta('s1', meta({message_count: 5, visible_message_count: 5}));
  RESULT.staleStamp = await _sessionPersistLookup('s1');
  _sessionSwitchCachePutMeta('s1', meta({anchor_scene_updated_at: 501}));
  RESULT.staleSceneStamp = await _sessionPersistLookup('s1');

  // Promotion fills the transcript half of the entry the metadata read created.
  _sessionSwitchCachePutMeta('s1', metaPayload);
  const promoted = _sessionPersistPromote('s1', stored);
  RESULT.promoted = !!(promoted && _sessionSwitchCacheMessages('s1', 30));
  RESULT.promoteRefusesMovedStamp = _sessionPersistPromote('s1', Object.assign({}, stored, {
    stamp: Object.assign({}, stored.stamp, {anchor_scene_updated_at: 999}),
  }));

  // Delete removes both halves from the store.
  _sessionPersistDelete('s1');
  await tick();
  RESULT.afterDelete = await _sessionPersistLookup('s1');

  // Rows are keyed per profile: another profile's session copy is never
  // adopted for this profile even when the session id is identical.
  const metaAda = meta({profile: 'ada'});
  _sessionSwitchCachePutMeta('s1', metaAda);
  RESULT.savedAda = _sessionPersistSavePayload('s1', msgs({profile: 'ada'}), 30, _sessionSwitchCacheStamp(metaAda.session));
  await tick();
  const idxAda = await _sessionPersistIndexAll();
  RESULT.profileKeyStored = !!idxAda['ada:s1'];
  RESULT.profileLookupAda = !!(await _sessionPersistLookup('s1', 'ada'));
  _sessionSwitchCachePutMeta('s1', metaPayload);
  RESULT.profileLookupDefault = await _sessionPersistLookup('s1');

  // Clear-all (sign-out, profile switch) empties memory and both stores ...
  _sessionPersistClearAll();
  await tick();
  RESULT.afterClearAll = Object.keys(await _sessionPersistIndexAll()).length;
  RESULT.afterClearAllMemory = _sessionSwitchCache.size;

  // ... and a save already in flight when the clear runs must not repopulate
  // the store (the epoch bump retires it).
  _sessionSwitchCachePutMeta('late', meta({session_id: 'late'}));
  _sessionPersistSavePayload('late', msgs({session_id: 'late'}), 30, _sessionSwitchCacheStamp(meta({session_id: 'late'}).session));
  _sessionPersistClearAll();
  await tick();
  RESULT.lateWriteAfterClear = Object.keys(await _sessionPersistIndexAll()).length;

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
    assert out["lookupWithoutEntry"] is None
    assert out["lookupHit"] is True
    assert out["lookupLimit"] == 30
    assert out["staleStamp"] is None
    assert out["staleSceneStamp"] is None
    assert out["promoted"] is True
    assert out["promoteRefusesMovedStamp"] is None
    assert out["afterDelete"] is None
    assert out["savedAda"] is True
    assert out["profileKeyStored"] is True
    assert out["profileLookupAda"] is True
    assert out["profileLookupDefault"] is None
    assert out["afterClearAll"] == 0
    assert out["afterClearAllMemory"] == 0
    assert out["lateWriteAfterClear"] == 0
    assert out["trimCount"] == 60
    assert out["trimKeptOldest"] is False
    assert out["trimKeptNewest"] is True
    assert out["byteCapKept"] == 1
    assert out["byteCapKeptNewest"] is True
    assert out["halfTrimKept"] == 2
    assert out["halfTrimKeptNewest"] is True
    assert out["persistAsked"] == 1
    assert out["candidates"] == ["new", "old"]


def test_load_session_reads_metadata_then_adopts_the_persisted_transcript():
    body = _function_body(SESSIONS_JS, "loadSession")
    fetch_at = body.find("messages=0&resolve_model=0")
    put_meta_at = body.find("_sessionSwitchCachePutMeta(sid, data);")
    lookup_at = body.find("await _sessionPersistLookup(sid,")
    assert fetch_at != -1 and put_meta_at != -1 and lookup_at != -1
    assert fetch_at < put_meta_at < lookup_at, (
        "the persisted transcript is adopted only after the metadata read "
        "recorded the stamp it is checked against"
    )
    assert "_sessionPersistPromote(sid, _persisted," in body
    assert "if (!_isCurrentLoad())" in body[lookup_at:lookup_at + 400]


def test_prefetch_scheduled_after_sidebar_list():
    body = _function_body(SESSIONS_JS, "_applySessionListPayload")
    list_at = body.find("_allSessions = _mergeOptimisticFirstTurnSessions(serverSessions);")
    sched_at = body.find("_sessionPersistPrefetchSchedule()")
    assert list_at != -1 and sched_at != -1
    assert list_at < sched_at


def test_invalidation_and_writes_reach_the_persistent_store():
    assert "_sessionPersistDelete(sid, profile)" in _function_body(SESSIONS_JS, "_sessionSwitchCacheInvalidate")
    assert "_sessionPersistSavePayload(sid, msgs, entry.limit, entry.stamp)" in _function_body(SESSIONS_JS, "_sessionSwitchCachePutMessages")
    assert "_sessionPersistSavePayload(" in _function_body(SESSIONS_JS, "_sessionPersistSaveFromMemory")


def test_cache_is_cleared_on_session_delete_sign_out_and_profile_switch():
    delete_body = _function_body(SESSIONS_JS, "deleteSession")
    assert "_sessionSwitchCacheInvalidate(sid," in delete_body
    switch_body = _function_body(SESSIONS_JS, "_switchProfileForSessionLoad")
    assert "await _sessionPersistClearAll()" in switch_body
    panels_js = Path("static/panels.js").read_text(encoding="utf-8")
    # Sign-out and profile switch wait for the clear to commit before leaving.
    assert "await _sessionPersistClearAll()" in _function_body(panels_js, "signOut")
    assert "await _sessionPersistClearAll()" in _function_body(panels_js, "switchToProfile")
    # Clearing a conversation drops its cached transcript too.
    assert "_sessionSwitchCacheInvalidate(session.session_id" in _function_body(panels_js, "clearConversation")


def test_repaired_database_reopens_at_its_bumped_version():
    """Repairing a store-less v1 db bumps it to v2; the next page load must
    open it without asking for version 1 (IndexedDB answers VersionError)."""
    fake = r"""
const __dbs = %s;
const __mkReq = () => ({result: null, onsuccess: null, onerror: null, onupgradeneeded: null, onblocked: null});
function __dbHandle(state){
  return {
    version: state.version,
    objectStoreNames: {contains: (n) => state.stores.indexOf(n) !== -1},
    createObjectStore: (n) => { state.stores.push(n); },
    close(){},
    transaction(){
      const tx = {oncomplete: null, onerror: null, onabort: null};
      tx.objectStore = () => ({
        put(){}, delete(){}, clear(){}, get(){ const r = {}; if (r.onsuccess) r.onsuccess(); return r; },
        getAll(){ const r = {}; if (r.onsuccess) r.onsuccess(); return r; },
      });
      setTimeout(() => { if (tx.oncomplete) tx.oncomplete(); }, 0);
      return tx;
    },
  };
}
global.indexedDB = { open(name, ver){
  const req = __mkReq();
  setTimeout(() => {
    const st = __dbs[name];
    if(!st){ req.onerror && req.onerror(); return; }
    if(ver !== undefined && ver < st.version){ req.onerror && req.onerror(); return; }
    if(ver !== undefined && ver > st.version){
      st.version = ver;
      req.result = __dbHandle(st);
      req.onupgradeneeded && req.onupgradeneeded();
      req.onsuccess && req.onsuccess();
      return;
    }
    req.result = __dbHandle(st);
    req.onsuccess && req.onsuccess();
  }, 0);
  return req;
} };
const S = {activeProfile: 'default'};
"""
    body = r"""
(async () => {
  const db = await _sessionPersistOpen();
  console.log(JSON.stringify({hasDb: !!db, version: db ? db.version : null, stores: db ? db.objectStoreNames.contains('entries') && db.objectStoreNames.contains('index') : false}));
})();
"""
    cache_src = switch_cache_source(include_persist=True)
    # First load: a stray store-less v1 database, repaired by bumping to v2.
    first = _run_node(
        fake % "{'hermes-session-cache': {version: 1, stores: []}}" + cache_src + body
    )
    assert first["hasDb"] is True and first["version"] == 2 and first["stores"] is True
    # Reload (fresh module, same database map): now at version 2 with the
    # stores present — the open must adopt that version, not ask for 1.
    reload = _run_node(
        fake % "{'hermes-session-cache': {version: 2, stores: ['entries', 'index']}}"
        + cache_src + body
    )
    assert reload["hasDb"] is True and reload["version"] == 2, (
        "the repaired v2 database must reopen on the next load without a VersionError"
    )


def test_service_worker_still_never_caches_api():
    assert "url.pathname.startsWith('/api/')" in SW_JS
    assert "indexedDB" not in SW_JS
