"""#7781 (review 2026-12-04): the EXPLICIT /steer producer must capture its
owner BEFORE the plugin-skill resolver awaits.

The maintainer's replay: a busy chat A submits ``/steer /demo:skill do X`` and
the skill-content response is held; the active state moves to busy chat B (with
a newer B draft and a newly staged browser File); the content response is then
released. The resulting ``/api/chat/steer`` request used B's session id while
carrying A's skill instructions, and the upload used B's id with A's file
bytes — and acceptance removed that file from B's tray.

Why: ``cmdSteer`` resolved the plugin skill BEFORE ``_trySteer`` was called,
and ``_trySteer`` captures the owner session/run/files when it is entered. The
await therefore opened an ownership window: whoever was active afterwards was
adopted as the steer target.

The ordinary busy producer already fences this correctly — ``send()`` snapshots
``_busyOwnerSid`` before its resolver await and re-checks it afterwards
(messages.js). This suite drives the REAL ``cmdSteer`` (static/commands.js) with
static/messages.js in the same node ``vm`` and pins:

* deferred-content owner switch: the steer must NOT be delivered to the other
  chat, and the other chat's newer text and staged file must survive;
* run replacement: the captured run was replaced by another run, so the
  resolved body must not ride the new run;
* no-switch resolution: with no switch, the resolved body IS delivered to the
  issuing chat (the fix must not break the happy path);
* both recovery-producer controls: the ordinary busy producer and the explicit
  steer producer keep their resolved payload in the dead-run recovery.

The suite needs neither the agent module nor a live server (same harness style
as test_issue7781_plugin_skill_send_path.py), so it deliberately carries no
``requires_agent_modules`` marker.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMMANDS_JS = (ROOT / "static" / "commands.js").read_text(encoding="utf-8")
MESSAGES_JS = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")

PLUGIN_ROW = {
    "name": "demo:skill",
    "description": "A plugin-registered skill",
    "category": "plugin",
    "plugin": "demo",
    "source": "plugin",
    "disabled": False,
}

UNDERSCORE_ROW = {
    "name": "reviewdemo:under_score",
    "description": "An underscore-qualified plugin skill",
    "category": "plugin",
    "plugin": "reviewdemo",
    "source": "plugin",
    "disabled": False,
}

_HARNESS = """\
const vm = require('vm');
// Real browser `File` objects are only ever stored LIVE (in-memory) — a draft
// persisted to the server JSON-serializes File to {} (sessions.js comment).
// Node 20+ exposes a spec-compliant File; the harness injects it so tests can
// tell a live object from the plain {name,path,size,type} metadata shape.
const FileCtor = (typeof require('node:buffer').File === 'function')
  ? require('node:buffer').File
  : null;

const apiCalls = [];
const queueEntries = [];
let skillsPayload = [];
const skillContentByName = {};
// #7781 should-fix knob: make the /api/skills listing fetch reject.
let skillsListingShouldFail = false;
// #7781 (review 2026-11-30) knob: make the steer endpoint answer with a
// fallback code instead of accepting. 'stream_dead' is the dead-run case the
// client turns into the recovery strip whose button re-sends.
let steerFallback = null;
// #7781 [CORE] knobs: park a fetch on a promise the test settles only AFTER
// switching the viewed session — the cross-chat race the finding describes.
const deferredFetch = { target: null, resolve: null, reject: null };

const elementStub = () => ({
  value: '',
  style: { removeProperty(){}, setProperty(){} },
  dataset: {},
  classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
  _listeners: {},
  addEventListener(type, fn){ (this._listeners[type] = this._listeners[type] || []).push(fn); },
  __fire(type){ (this._listeners[type] || []).forEach((fn) => fn({ preventDefault(){}, stopPropagation(){} })); },
  removeEventListener(){},
  appendChild(child){ this.children.push(child); return child; }, setAttribute(){}, removeAttribute(){},
  focus(){}, blur(){},
  scrollTop: 0, scrollHeight: 0, offsetHeight: 0, offsetWidth: 0,
  innerHTML: '', textContent: '', children: [],
  remove(){}, closest(){ return null; },
  querySelector(){ return null; }, querySelectorAll(){ return []; },
  getAttribute(){ return null; }, hasAttribute(){ return false; },
  parentElement: null, parentNode: null,
});

const elementCache = {};
const createdElements = [];
const getEl = (id) => {
  if (!elementCache[id]) elementCache[id] = elementStub();
  return elementCache[id];
};

const documentStub = {
  baseURI: 'http://localhost/',
  hidden: false,
  visibilityState: 'visible',
  addEventListener(){}, removeEventListener(){},
  getElementById: getEl,
  querySelector(){ return null; },
  querySelectorAll(){ return []; },
  createElement(tag){ const el = elementStub(); el.tagName = String(tag || '').toUpperCase(); createdElements.push(el); return el; },
  body: elementStub(),
  documentElement: elementStub(),
};

const windowStub = {
  addEventListener(){}, removeEventListener(){},
  location: { href: 'http://localhost/', origin: 'http://localhost' },
  navigator: { userAgent: 'node' },
  innerWidth: 800, innerHeight: 600,
  scrollTo(){},
  matchMedia(){ return { matches: false, addEventListener(){} }; },
  localStorage: { getItem(){ return null; }, setItem(){}, removeItem(){} },
};

const ctx = {
  console,
  document: documentStub,
  window: windowStub,
  location: windowStub.location,
  navigator: windowStub.navigator,
  localStorage: windowStub.localStorage,
  EventSource: class { constructor(){ this.readyState = 0; } close(){} addEventListener(){} },
  fetch: async () => ({ ok: true, json: async () => ({}) }),
  crypto: { randomUUID: () => 'uuid-' + Math.random() },
  requestAnimationFrame: (cb) => setTimeout(cb, 0),
  cancelAnimationFrame: (id) => clearTimeout(id),
  setTimeout, clearTimeout, setInterval, clearInterval,
  URL, URLSearchParams, TextEncoder, TextDecoder,
  File: FileCtor,
  getComputedStyle: () => ({ minHeight: '0px', lineHeight: '0px', paddingTop: '0px', paddingBottom: '0px', borderTopWidth: '0px', borderBottomWidth: '0px' }),
  t: (k) => k,
  $: (id) => documentStub.getElementById(id),
  showToast(){},
  newSession: async () => {},
  renderMessages(){},
  setBusy(){},
  setComposerStatus(){},
  uploadPendingFiles: async (opts) => {
    apiCalls.push({ path: '/api/upload', opts: opts || null });
    const _files = (opts && opts.files) || [];
    // Record WHICH files were uploaded (by tag) so a test can tell the
    // steer-time capture from files staged later.
    apiCalls.push({ path: '__upload_files__', tags: _files.map((f) => (f && f.__tag) || f && f.name || null) });
    return [];
  },
  clearLiveToolCards(){},
  appendThinking(){},
  saveInflightState(){},
  renderTray(){},
  updateSendBtn(){},
  ensureLiveWorklogShell(){},
  upsertActiveSessionForLocalTurn(){},
  renderSessionListFromCache(){},
  _clearComposerDraft: async () => {},
  // #7781 (P1, greptile 2026-11-26): the draft persistence the restore helper
  // calls. Records every save so a test can see WHICH chat the command was
  // handed back to.
  // #7781 (P1, greptile 2026-11-26): the restore helper consults the per-sid
  // draft revision + last saved payload signature that sessions.js keeps, to
  // tell a NEWER user-typed draft apart from the draft this send captured.
  // Mirror that bookkeeping here: a NON-EMPTY payload that differs from the
  // last one saved for this sid bumps the revision; empty payloads never do
  // (same rule as sessions.js's _bumpComposerDraftRevision).
  _draftSaves: [],
  _switchLog: [],
  _draftRevBySid: new Map(),
  _composerDraftLastPayloadBySid: new Map(),
  _composerDraftLocalFallbackBySid: new Map(),
  _composerDraftLatestIntentSequenceBySid: new Map(),
  _composerDraftIntentSequence: 0,
  _composerDraftRevision(sid) { return ctx._draftRevBySid.get(sid) || 0; },
  // Mirror of sessions.js _composerDraftFileSignature: live File objects are
  // NOT serializable, so both the wire metadata and the last-payload signature
  // are built from the plain {name,path,size,type} projection — exactly what
  // the real module does (sessions.js:83-120).
  _composerDraftFileSignature(file) {
    if (typeof file === 'string') return { value: file };
    if (!file || typeof file !== 'object') return { value: String(file || '') };
    return {
      name: String(file.name || file.filename || ''),
      path: String(file.path || ''),
      size: Number.isFinite(Number(file.size)) ? Number(file.size) : null,
      type: String(file.type || file.mime || ''),
    };
  },
  _composerDraftFilesForPersist(files) {
    const list = Array.isArray(files) ? files.filter(Boolean) : [];
    return list.map((file) => {
      if (typeof file === 'string') return file;
      if (!file || typeof file !== 'object') return String(file || '');
      const canon = {
        name: String(file.name || file.filename || ''),
        path: String(file.path || ''),
        size: Number.isFinite(Number(file.size)) ? Number(file.size) : null,
        type: String(file.type || file.mime || ''),
      };
      if (Number.isFinite(Number(file.lastModified))) canon.lastModified = Number(file.lastModified);
      return canon;
    });
  },
  _composerDraftPayloadSignature(text, files) {
    const normFiles = ctx._composerDraftFilesForPersist(files).map(ctx._composerDraftFileSignature);
    return JSON.stringify({ text: String(text || ''), files: normFiles });
  },
  _setComposerDraftLocalIntent(sid, text, files) {
    const liveFiles = Array.isArray(files) ? files.filter(Boolean).slice() : [];
    const intent = Object.freeze({
      text: String(text || ''),
      files: Object.freeze(liveFiles),
      sequence: ++ctx._composerDraftIntentSequence,
    });
    ctx._composerDraftLocalFallbackBySid.set(sid, intent);
    ctx._composerDraftLatestIntentSequenceBySid.set(sid, intent.sequence);
    return intent;
  },
  _saveComposerDraftNow(sid, text, files) {
    const normText = String(text || '');
    const liveFiles = Array.isArray(files) ? files.filter(Boolean).slice() : [];
    const normFiles = ctx._composerDraftFilesForPersist(files);
    const sig = ctx._composerDraftPayloadSignature(normText, normFiles);
    if (normText || normFiles.length) {
      if (ctx._composerDraftLastPayloadBySid.get(sid) !== sig) {
        ctx._composerDraftLastPayloadBySid.set(sid, sig);
        ctx._draftRevBySid.set(sid, (ctx._draftRevBySid.get(sid) || 0) + 1);
      }
    } else {
      ctx._composerDraftLastPayloadBySid.set(sid, sig);
    }
    ctx._setComposerDraftLocalIntent(sid, normText, liveFiles);
    ctx._draftSaves.push({ sid, text: normText, files: [].concat(liveFiles) });
    // Test-only failure knob: the restore's OWN save (text-bearing) may be
    // rejected, so the failure path (_handleComposerDraftPostFailure) can be
    // verified end-to-end. Empty departures (e.g. __switchSession's
    // departing-save) are never faulted — they are not the call under test.
    if (ctx._failNextDraftSave > 0 && normText) {
      ctx._failNextDraftSave -= 1;
      return Promise.reject(new Error('stubbed composer draft POST failure'));
    }
    return Promise.resolve();
  },
  // sessions.js records the payload it reports after a POST failure. The
  // restore's failure path must hand it live File objects, never metadata.
  _failNextDraftSave: 0,
  _draftFailures: [],
  _handleComposerDraftPostFailure(error, sid, text, files) {
    ctx._draftFailures.push({ sid, text: String(text || ''), files: [].concat((files || []).filter(Boolean)) });
  },
  __failNextDraftSave(count) { ctx._failNextDraftSave = Number(count) || 0; },
  __draftFailures() { return ctx._draftFailures; },
  __resetDraftFailures() { ctx._draftFailures.length = 0; },
  __fileKinds(files) {
    return ((files || []).filter(Boolean)).map((f) => ({
      name: f && f.name,
      size: f && f.size,
      type: f && f.type,
      isFile: !!(FileCtor && f instanceof FileCtor),
      hasArrayBuffer: !!(f && typeof f.arrayBuffer === 'function'),
      tag: (f && f.__tag) || null,
    }));
  },
  __saveKinds() {
    return ctx._draftSaves.map((s) => ({ sid: s.sid, text: s.text, fileKinds: ctx.__fileKinds(s.files) }));
  },
  __failKinds() {
    return ctx._draftFailures.map((f) => ({ sid: f.sid, text: f.text, fileKinds: ctx.__fileKinds(f.files) }));
  },
  __resetLocalIntents() { ctx._composerDraftLocalFallbackBySid.clear(); ctx._composerDraftIntentSequence = 0; },
  __setLocalIntent(sid, text, files) { ctx._setComposerDraftLocalIntent(sid, text, files || []); },
  __localIntent(sid) { const intent = ctx._composerDraftLocalFallbackBySid.get(sid); return intent ? intent.files : null; },
  __draftSaves() { return ctx._draftSaves; },
  __resetDraftSaves() { ctx._draftSaves.length = 0; },
  __draftPayloads() { return Object.fromEntries(ctx._composerDraftLastPayloadBySid); },
  __resetDraftPayloads() { ctx._composerDraftLastPayloadBySid = new Map(); },
  __resetDraftRevisions() { ctx._draftRevBySid = new Map(); },
  __setPendingFiles(files) { ctx.S.pendingFiles = files ? files.map((f) => Object.assign({}, f)) : []; },
  // #7781 (P1 4719418028): the real restore path hands live browser `File`
  // objects to the draft helpers. This knob stages them WITHOUT the clone the
  // line above applies (which would erase object identity), so a test can
  // assert the save/failure payload holds the very same objects.
  __setPendingFilesReal(files) { ctx.S.pendingFiles = files || []; },
  __setLastPayload(sid, signature) { ctx._composerDraftLastPayloadBySid.set(sid, signature); },
  __switchLog() { return ctx._switchLog; },
  __resetSwitchLog() { ctx._switchLog.length = 0; },
  removeThinking(){},
  history: { replaceState(){} },
  S: { session: { session_id: 'sess-1' }, pendingFiles: [], messages: [], toolCalls: [] },
  INFLIGHT: {},
  queueSessionMessage(sid, payload) { queueEntries.push({ sid, payload }); },
  updateQueueBadge(){},
  _clearComposerAfterQueuedSelectionSend(){},
  _clearQueueCardDisplay(){},
  _queueRenderKeys: {},
  api: async (path, opts) => {
    apiCalls.push({ path, opts: opts || null });
    if (path === '/api/skills') {
      if (skillsListingShouldFail) throw new Error('skills listing unavailable');
      if (deferredFetch.target === 'listing') {
        return new Promise((resolve, reject) => {
          deferredFetch.resolve = () => resolve({ skills: skillsPayload });
          deferredFetch.reject = reject;
        });
      }
      return { skills: skillsPayload };
    }
    if (path === '/api/commands') {
      // #7781 (P1, greptile 2026-11-26): park the command-metadata fetch so a
      // chat switch can happen BEFORE the idle resolver clears the composer.
      if (deferredFetch.target === 'commands') {
        return new Promise((resolve, reject) => {
          deferredFetch.resolve = () => resolve({ commands: [] });
          deferredFetch.reject = reject;
        });
      }
      return { commands: [] };
    }
    if (path === '/api/commands/bundles') return { bundles: [] };
    if (path.indexOf('/api/skills/content?name=') === 0) {
      const _skillUrl = new URL(path, 'http://localhost/');
      const name = _skillUrl.searchParams.get('name') || '';
      if (deferredFetch.target === 'content') {
        return new Promise((resolve, reject) => {
          deferredFetch.resolve = () => resolve({ content: skillContentByName[name] || '' });
          deferredFetch.reject = reject;
        });
      }
      return { content: skillContentByName[name] || '' };
    }
    if (path === '/api/chat/steer') {
      // #7781 (review 2026-11-30): the steer target can answer stream_dead
      // (the run ended / is cancelling / no longer belongs to this session).
      // The client then shows the recovery strip whose button re-sends.
      if (steerFallback) return { accepted: false, fallback: steerFallback };
      return { accepted: true, fallback: null, stream_id: 'run-steer-1' };
    }
    if (path === '/api/chat/start') {
      // Dispatch point reached and recorded (startCall in the runner reads the
      // captured body). Stop here instead of wiring the real SSE stream.
      throw new Error('stubbed /api/chat/start dispatch');
    }
    return {};
  },
  // Test-only knobs, same idiom as the other node-vm harnesses.
  __setSkills(next) { skillsPayload = next; },
  __setSkillContent(name, content) { skillContentByName[name] = content; },
  __clearSkillContent() { for (const k in skillContentByName) delete skillContentByName[k]; },
  __resetApiCalls() { apiCalls.length = 0; },
  __created() { return createdElements; },
  __resetCreated() { createdElements.length = 0; },
  _refreshSessionSkillUsageForOwner(sid) { apiCalls.push({ path: '__skill_usage__', sid }); },
  __apiCalls() { return apiCalls; },
  __resetQueue() { queueEntries.length = 0; },
  __queueEntries() { return queueEntries; },
  __setComposer(text) { getEl('msg').value = text; },
  __composer() { const el = elementCache['msg']; return el ? el.value : null; },
  __failSkillsListing(v) { skillsListingShouldFail = !!v; },
  __setSteerFallback(v) { steerFallback = v || null; },
  __deferFetch(target) { deferredFetch.target = target; deferredFetch.resolve = null; deferredFetch.reject = null; },
  __settleFetch(mode, message) {
    const settle = deferredFetch.resolve;
    const fail = deferredFetch.reject;
    deferredFetch.target = null; deferredFetch.resolve = null; deferredFetch.reject = null;
    if (mode === 'error' && fail) fail(new Error(message || 'deferred fetch failed'));
    else if (settle) settle();
  },
  // Simulate the user opening another chat (with its own composer draft)
  // while a send is parked on an await. S lives inside the vm context, so
  // the outer-scope knob must reach it through the context object.
  __switchSession(sid, draft, opts) {
    // Mirror what loadSession() does on a switch: persist the composer and
    // staged files of the chat being left to ITS draft FIRST, then show the
    // other chat's draft. #7781 P1: a later restore of a captured command
    // must compare against what this save left behind.
    const fromSid = ctx.S.session && ctx.S.session.session_id;
    const departingText = getEl('msg').value;
    const departingFiles = (ctx.S.pendingFiles || []).filter(Boolean);
    ctx._switchLog.push({ fromSid, savedText: departingText, toSid: sid, draft });
    if (fromSid && (!opts || opts.persist !== false)) {
      ctx._saveComposerDraftNow(fromSid, departingText, departingFiles);
      ctx.S.pendingFiles = [];
    }
    ctx.S.session = { session_id: sid };
    ctx.S.messages = [];
    getEl('msg').value = draft;
  },
  __messages() { return ctx.S.messages; },
};
vm.createContext(ctx);
vm.runInContext(__COMMANDS_JS__, ctx);
vm.runInContext(__MESSAGES_JS__, ctx);

(async () => {
  try {
    const result = await vm.runInContext(`(async () => {
      const run = async (composerText, skills, contentMap) => {
        S.session = { session_id: 'sess-1' };
        __setComposer(composerText);
        __setSkills(skills);
        __clearSkillContent();
        for (const k in (contentMap || {})) __setSkillContent(k, contentMap[k]);
        __resetApiCalls();
        S.messages = [];
        INFLIGHT = {};
        await send(composerText);
        const startCall = __apiCalls().find((c) => c && c.path === '/api/chat/start');
        return {
          startBody: startCall ? JSON.parse(startCall.opts.body) : null,
          userMessage: S.messages.find((m) => m && m.role === 'user') || null,
          skillsFetches: __apiCalls().filter((c) => c && c.path === '/api/skills').length,
          contentFetches: __apiCalls()
            .filter((c) => c && c.path.indexOf('/api/skills/content?name=') === 0)
            .map((c) => c.path),
          composerAfter: __composer(),
          usageRefreshes: __apiCalls()
            .filter((c) => c && c.path === '__skill_usage__')
            .map((c) => c.sid),
        };
      };
      // #7781 [CORE] runner: park the content (or listing) fetch, switch the
      // viewed session mid-flight with a draft typed there, THEN settle the
      // fetch. Whatever send() does next must belong to the chat that issued
      // the command only.
      const runDeferredSwitch = async (composerText, skills, contentMap, opts) => {
        __resetDraftSaves();
        __resetSwitchLog();
        __setComposer(composerText);
        __setSkills(skills);
        __clearSkillContent();
        for (const k in (contentMap || {})) __setSkillContent(k, contentMap[k]);
        __resetApiCalls();
        __failSkillsListing(false);
        S.session = { session_id: opts.ownerSid };
        S.messages = [];
        INFLIGHT = {};
        __deferFetch(opts.defer);
        let thrown = null;
        const sendPromise = send(composerText).catch((e) => { thrown = String((e && e.message) || e); });
        // Wait until send() has actually reached the deferred fetch.
        for (let i = 0; i < 200; i++) {
          const reached = __apiCalls().some((c) => c && (opts.defer === 'listing'
            ? c.path === '/api/skills'
            : opts.defer === 'commands'
              ? c.path === '/api/commands'
              : c.path.indexOf('/api/skills/content?name=') === 0));
          if (reached) break;
          await new Promise((r) => setTimeout(r, 5));
        }
        // The user opens another chat and types a draft there.
        __switchSession(opts.switchToSid, opts.draft);
        __settleFetch(opts.mode, opts.errorMessage);
        await sendPromise;
        const startCall = __apiCalls().find((c) => c && c.path === '/api/chat/start');
        return {
          startBody: startCall ? JSON.parse(startCall.opts.body) : null,
          messages: S.messages,
          composerAfter: __composer(),
          contentFetches: __apiCalls()
            .filter((c) => c && c.path.indexOf('/api/skills/content?name=') === 0)
            .map((c) => c.path),
          draftSaves: __draftSaves().slice(),
          switchLog: __switchLog().slice(),
          thrown,
        };
      };
      // #7781 should-fix runner: the /api/skills listing fetch rejects with
      // NO session switch. Master forwards the literal text; the buggy single
      // try answered "Plugin skill error" and swallowed the command.
      const runListingFailure = async (composerText, skills) => {
        __setComposer(composerText);
        __setSkills(skills);
        __clearSkillContent();
        __resetApiCalls();
        __failSkillsListing(true);
        S.session = { session_id: 'sess-1' };
        S.messages = [];
        INFLIGHT = {};
        let thrown = null;
        await send(composerText).catch((e) => { thrown = String((e && e.message) || e); });
        __failSkillsListing(false);
        const startCall = __apiCalls().find((c) => c && c.path === '/api/chat/start');
        return {
          startBody: startCall ? JSON.parse(startCall.opts.body) : null,
          messages: S.messages,
          composerAfter: __composer(),
          contentFetches: __apiCalls()
            .filter((c) => c && c.path.indexOf('/api/skills/content?name=') === 0)
            .map((c) => c.path),
          thrown,
        };
      };
      // #7781 [CORE] 2026-11-23: send() takes its busy/default-steer branch
      // BEFORE the idle-path plugin resolver, so a picked '/ns:skill args'
      // used to steer only the literal command. This runner drives that exact
      // branch with a live stream and records the /api/chat/steer payload.
      const runBusy = async (composerText, skills, contentMap, opts) => {
        opts = opts || {};
        __setComposer(composerText);
        __setSkills(skills);
        __clearSkillContent();
        for (const k in (contentMap || {})) __setSkillContent(k, contentMap[k]);
        __resetApiCalls();
        __resetQueue();
        __failSkillsListing(false);
        S.session = { session_id: opts.sessionId || 'sess-1' };
        S.messages = [];
        INFLIGHT = {};
        S.busy = true;
        S.activeStreamId = 'run-steer-1';
        window._defaultMessageMode = opts.mode || 'steer';
        let thrown = null;
        await send(opts.sendOptions || undefined).catch((e) => { thrown = String((e && e.message) || e); });
        const steerCalls = __apiCalls().filter((c) => c && c.path === '/api/chat/steer');
        const steerCall = steerCalls[steerCalls.length - 1];
        const out = {
          steerBody: steerCall ? JSON.parse(steerCall.opts.body) : null,
          steerCalls: steerCalls.length,
          contentFetches: __apiCalls()
            .filter((c) => c && c.path.indexOf('/api/skills/content?name=') === 0)
            .map((c) => c.path),
          skillsFetches: __apiCalls().filter((c) => c && c.path === '/api/skills').length,
          queueEntries: __queueEntries().map((e) => ({ sid: e.sid, text: e.payload && e.payload.text })),
          composerAfter: __composer(),
          usageRefreshes: __apiCalls()
            .filter((c) => c && c.path === '__skill_usage__')
            .map((c) => c.sid),
          thrown,
        };
        S.busy = false;
        S.activeStreamId = null;
        window._defaultMessageMode = 'steer';
        return out;
      };
      // #7781 (review 2026-11-30): the dead-run recovery path. The steer
      // endpoint answers stream_dead, the client renders the recovery strip,
      // and the strip's button re-sends. This runner drives that WHOLE chain
      // and records what the NEXT turn's /api/chat/start body carries — the
      // content the agent actually receives, not an intermediate field.
      const runDeadRunRecoveryChain = async (composerText, skills, contentMap, opts) => {
        opts = opts || {};
        __resetDraftSaves();
        __resetDraftPayloads();
        __resetDraftRevisions();
        __setComposer(composerText);
        __setSkills(skills);
        __clearSkillContent();
        for (const k in (contentMap || {})) __setSkillContent(k, contentMap[k]);
        __resetApiCalls();
        __resetQueue();
        __resetCreated();
        const _inner = document.getElementById('msgInner');
        if (_inner) _inner.children.length = 0;
        __failSkillsListing(false);
        __setSteerFallback('stream_dead');
        S.session = { session_id: opts.sessionId || 'sess-1', active_stream_id: 'run-steer-1' };
        S.messages = [];
        INFLIGHT = { 'sess-1': { messages: [] } };
        S.busy = true;
        S.activeStreamId = 'run-steer-1';
        S.pendingFiles = [];
        window._defaultMessageMode = opts.mode || 'steer';
        let thrown = null;
        // 1) the producer: a normal busy Send of a plugin-qualified command.
        await send(composerText).catch((e) => { thrown = String((e && e.message) || e); });
        const steerCalls = __apiCalls().filter((c) => c && c.path === '/api/chat/steer');
        const steerCall = steerCalls[steerCalls.length - 1];
        const steerText = steerCall ? JSON.parse(steerCall.opts.body).text : null;
        // 2) the recovery strip the dead-run failure produced. It is appended
        //    to the msgInner transcript, so look it up there.
        const inner = document.getElementById('msgInner');
        const strip = inner && inner.children
          ? inner.children.find((e) => e && e.className === 'steer-recovery')
          : null;
        const retry = strip && strip.children.find((c) => c && c.tagName === 'BUTTON');
        let fired = false;
        let recoveryThrown = null;
        if (retry && retry.__fire) {
          fired = true;
          __resetApiCalls();
          try {
            retry.__fire('click');
          } catch (e) {
            recoveryThrown = String((e && e.message) || e);
          }
          for (let i = 0; i < 200; i++) {
            if (__apiCalls().some((c) => c && c.path === '/api/chat/start')) break;
            await new Promise((r) => setTimeout(r, 5));
          }
        }
        const startCall = __apiCalls().find((c) => c && c.path === '/api/chat/start');
        const startBody = startCall ? JSON.parse(startCall.opts.body) : null;
        // #7781 review 2026-11-30: the recovery must CARRY the resolved body
        // into the next turn, not re-resolve it there. A second content fetch
        // would mean the payload was dropped and the idle resolver had to
        // look the skill up again — which also breaks when the listing is
        // unavailable. Record the fetches the recovery made so a test can
        // tell "carried" apart from "re-resolved".
        const recoveryContentFetches = __apiCalls()
          .filter((c) => c && c.path.indexOf('/api/skills/content?name=') === 0)
          .map((c) => c.path);
        const recoverySkillsFetches = __apiCalls().filter((c) => c && c.path === '/api/skills').length;
        __setSteerFallback(null);
        S.busy = false;
        S.activeStreamId = null;
        window._defaultMessageMode = 'steer';
        return {
          fired,
          steerCalls: steerCalls.length,
          steerText,
          startBody,
          // The message the AGENT receives on the next turn.
          nextTurnMessage: startBody ? startBody.message : null,
          recoveryContentFetches,
          recoverySkillsFetches,
          composerAfter: __composer(),
          thrown,
          recoveryThrown,
        };
      };
      // Owner fence for the busy path: the skill fetches park the send, the
      // user opens another chat with a draft, then the fetch settles. Nothing
      // may be steered and the other chat's composer must survive.
      const runBusyDeferredSwitch = async (composerText, skills, contentMap, opts) => {
        __resetDraftSaves();
        __resetSwitchLog();
        __setComposer(composerText);
        __setSkills(skills);
        __clearSkillContent();
        for (const k in (contentMap || {})) __setSkillContent(k, contentMap[k]);
        __resetApiCalls();
        __resetQueue();
        __failSkillsListing(false);
        S.session = { session_id: opts.ownerSid };
        S.messages = [];
        INFLIGHT = {};
        S.busy = true;
        S.activeStreamId = 'run-steer-1';
        window._defaultMessageMode = 'steer';
        __deferFetch(opts.defer || 'content');
        let thrown = null;
        const sendPromise = send(composerText).catch((e) => { thrown = String((e && e.message) || e); });
        for (let i = 0; i < 200; i++) {
          const reached = __apiCalls().some((c) => c && (opts.defer === 'listing'
            ? c.path === '/api/skills'
            : c.path.indexOf('/api/skills/content?name=') === 0));
          if (reached) break;
          await new Promise((r) => setTimeout(r, 5));
        }
        __switchSession(opts.switchToSid, opts.draft);
        __settleFetch('success');
        await sendPromise;
        const out = {
          steerCalls: __apiCalls().filter((c) => c && c.path === '/api/chat/steer').length,
          queueEntries: __queueEntries().map((e) => ({ sid: e.sid, text: e.payload && e.payload.text })),
          composerAfter: __composer(),
          draftSaves: __draftSaves().slice(),
          switchLog: __switchLog().slice(),
          thrown,
        };
        S.busy = false;
        S.activeStreamId = null;
        window._defaultMessageMode = 'steer';
        return out;
      };
      // #7781 (P1 ①, greptile 2026-11-26): while the skill fetch is parked,
      // the user (still viewing the issuing chat) retypes a NEWER draft into
      // the composer the send cleared, then opens another chat. loadSession()
      // persists that newer text for the issuing chat; the restore must NOT
      // overwrite it with the captured command.
      const runDeferredSwitchNewerDraft = async (composerText, skills, contentMap, opts) => {
        __resetDraftSaves();
        __resetSwitchLog();
        __setComposer(composerText);
        __setSkills(skills);
        __clearSkillContent();
        for (const k in (contentMap || {})) __setSkillContent(k, contentMap[k]);
        __resetApiCalls();
        __failSkillsListing(false);
        S.session = { session_id: opts.ownerSid };
        S.messages = [];
        INFLIGHT = {};
        __deferFetch(opts.defer || 'content');
        let thrown = null;
        const sendPromise = send(composerText).catch((e) => { thrown = String((e && e.message) || e); });
        for (let i = 0; i < 200; i++) {
          const reached = __apiCalls().some((c) => c && (opts.defer === 'listing'
            ? c.path === '/api/skills'
            : c.path.indexOf('/api/skills/content?name=') === 0));
          if (reached) break;
          await new Promise((r) => setTimeout(r, 5));
        }
        // The user retypes a newer draft in the issuing chat, then opens
        // another chat — the switch saves THAT newer draft first.
        __setComposer(opts.newerDraft);
        __switchSession(opts.switchToSid, opts.draft);
        __settleFetch('success');
        await sendPromise;
        return {
          composerAfter: __composer(),
          messages: S.messages,
          draftSaves: __draftSaves().slice(),
          switchLog: __switchLog().slice(),
          contentFetches: __apiCalls()
            .filter((c) => c && c.path.indexOf('/api/skills/content?name=') === 0)
            .map((c) => c.path),
          thrown,
        };
      };
      // #7781 (P1 ②, greptile 2026-11-26): the issuing chat has staged
      // attachments when a busy skill send clears the composer; opening another
      // chat saves those files with the departing draft. Restoring the command
      // must carry that captured file list instead of writing files: [].
      const runBusyDeferredSwitchStagedFiles = async (composerText, skills, contentMap, opts) => {
        __resetDraftSaves();
        __resetSwitchLog();
        __setComposer(composerText);
        __setSkills(skills);
        __clearSkillContent();
        for (const k in (contentMap || {})) __setSkillContent(k, contentMap[k]);
        __resetApiCalls();
        __resetQueue();
        __failSkillsListing(false);
        S.session = { session_id: opts.ownerSid };
        S.messages = [];
        INFLIGHT = {};
        S.busy = true;
        S.activeStreamId = 'run-steer-1';
        S.pendingFiles = (opts.pendingFiles || []).map((f) => Object.assign({}, f));
        window._defaultMessageMode = 'steer';
        __deferFetch(opts.defer || 'content');
        let thrown = null;
        const sendPromise = send(composerText).catch((e) => { thrown = String((e && e.message) || e); });
        for (let i = 0; i < 200; i++) {
          const reached = __apiCalls().some((c) => c && (opts.defer === 'listing'
            ? c.path === '/api/skills'
            : c.path.indexOf('/api/skills/content?name=') === 0));
          if (reached) break;
          await new Promise((r) => setTimeout(r, 5));
        }
        // The user opens another chat; the staged files stay with the issuing
        // chat's departing draft.
        __switchSession(opts.switchToSid, opts.draft);
        __settleFetch('success');
        await sendPromise;
        const out = {
          composerAfter: __composer(),
          steerCalls: __apiCalls().filter((c) => c && c.path === '/api/chat/steer').length,
          draftSaves: __draftSaves().slice(),
          switchLog: __switchLog().slice(),
          thrown,
        };
        S.busy = false;
        S.activeStreamId = null;
        S.pendingFiles = [];
        window._defaultMessageMode = 'steer';
        return out;
      };
      // #7781 (P1 ③, greptile 2026-11-26): while the busy skill load is parked,
      // the user REMOVES a staged attachment and switches chats. loadSession()
      // saves the updated (now-empty) file list with the departing draft;
      // restoring the command must NOT write the send-time snapshot back, or
      // the removed attachment resurrects. The restore must keep the saved
      // files (empty here) rather than the capture.
      const runBusyRemoveStagedFileAndSwitch = async (composerText, skills, contentMap, opts) => {
        __resetDraftSaves();
        __resetSwitchLog();
        __resetDraftPayloads();
        __resetDraftRevisions();
        __setComposer(composerText);
        __setSkills(skills);
        __clearSkillContent();
        for (const k in (contentMap || {})) __setSkillContent(k, contentMap[k]);
        __resetApiCalls();
        __resetQueue();
        __failSkillsListing(false);
        S.session = { session_id: opts.ownerSid };
        S.messages = [];
        INFLIGHT = {};
        S.busy = true;
        S.activeStreamId = 'run-steer-1';
        S.pendingFiles = (opts.pendingFilesInitial || []).map((f) => Object.assign({}, f));
        window._defaultMessageMode = 'steer';
        __deferFetch(opts.defer || 'content');
        let thrown = null;
        const sendPromise = send(composerText).catch((e) => { thrown = String((e && e.message) || e); });
        for (let i = 0; i < 200; i++) {
          const reached = __apiCalls().some((c) => c && (opts.defer === 'listing'
            ? c.path === '/api/skills'
            : c.path.indexOf('/api/skills/content?name=') === 0));
          if (reached) break;
          await new Promise((r) => setTimeout(r, 5));
        }
        // The user removes the staged attachment (empty tray), then opens
        // another chat — the switch saves the now-empty departing draft.
        __setPendingFiles(opts.pendingFilesAfterRemoval || []);
        __switchSession(opts.switchToSid, opts.draft);
        __settleFetch('success');
        await sendPromise;
        const out = {
          composerAfter: __composer(),
          steerCalls: __apiCalls().filter((c) => c && c.path === '/api/chat/steer').length,
          draftSaves: __draftSaves().slice(),
          switchLog: __switchLog().slice(),
          draftPayloads: __draftPayloads(),
          thrown,
        };
        S.busy = false;
        S.activeStreamId = null;
        S.pendingFiles = [];
        window._defaultMessageMode = 'steer';
        return out;
      };
      // #7781 (P1 4719418028, greptile 2026-11-27): a restored command must
      // never write the last-payload signature's serialized file DESCRIPTIONS
      // into the owning chat's draft. Only the LIVE browser File objects
      // sessions.js keeps in its local intent may be written back; otherwise a
      // return to that chat puts metadata-only objects into S.pendingFiles and
      // URL.createObjectURL/upload throw. These runners drive the restore
      // helper directly so every branch is pinned against object identity.
      const makeLiveFile = (name, type, tag) => {
        const file = new File([name], name, { type: type || 'application/octet-stream' });
        file.__tag = tag;
        return file;
      };
      const signatureFor = (text, files) => JSON.stringify({
        text: text || '',
        files: (files || []).map((f) => ({
          name: f.name || '', path: f.path || '', size: Number(f.size) || null, type: f.type || '',
        })),
      });
      const runRestoreRealFiles = async (opts) => {
        __resetDraftSaves();
        __resetDraftFailures();
        __resetLocalIntents();
        __resetDraftPayloads();
        __failNextDraftSave(0);
        S.session = { session_id: opts.currentSid };
        __setPendingFilesReal(opts.pendingFiles || []);
        __setLastPayload('sess-A', opts.currentSig);
        if (opts.localIntentPresent) __setLocalIntent('sess-A', opts.localIntentText || '', opts.localIntentFiles || []);
        __setComposer(opts.composerText || '');
        __failNextDraftSave(opts.failSave ? 1 : 0);
        _restoreCommandToOwnerChat('sess-A', opts.cmd, opts.capturedFiles || [], opts.capturedSig);
        // Let the failure branch's .catch microtask run.
        await new Promise((resolve) => setTimeout(resolve, 10));
        return {
          composerAfter: __composer(),
          draftSaves: __saveKinds(),
          failures: __failKinds(),
          localIntentTags: (__localIntent('sess-A') || []).map((f) => (f && f.__tag) || 'no-tag'),
        };
      };
      // End-to-end: the busy plugin-skill send parks on the content fetch, the
      // user re-stages a different live File, then opens another chat. The
      // switch's departing save is what moves the owner's signature, so the
      // restore must resolve its file list from the LIVE local intent — not
      // from the signature the departing save wrote.
      const runBusyRestoreRealFiles = async (composerText, skills, contentMap, opts) => {
        __resetDraftSaves();
        __resetDraftFailures();
        __resetLocalIntents();
        __resetDraftPayloads();
        __setComposer(composerText);
        __setSkills(skills);
        __clearSkillContent();
        for (const k in (contentMap || {})) __setSkillContent(k, contentMap[k]);
        __resetApiCalls();
        __resetQueue();
        __failSkillsListing(false);
        __failNextDraftSave(0);
        S.session = { session_id: opts.ownerSid };
        S.messages = [];
        INFLIGHT = {};
        S.busy = true;
        S.activeStreamId = 'run-steer-1';
        // Live browser files staged by the user, plus the autosave bookkeeping
        // sessions.js would already hold for them (signature + local intent).
        __setPendingFilesReal(opts.stagedFiles);
        __setLastPayload(opts.ownerSid, signatureFor('', opts.stagedFiles));
        __setLocalIntent(opts.ownerSid, '', opts.stagedFiles);
        window._defaultMessageMode = 'steer';
        __deferFetch(opts.defer || 'content');
        let thrown = null;
        const sendPromise = send(composerText).catch((e) => { thrown = String((e && e.message) || e); });
        for (let i = 0; i < 200; i++) {
          const reached = __apiCalls().some((c) => c && (opts.defer === 'listing'
            ? c.path === '/api/skills'
            : c.path.indexOf('/api/skills/content?name=') === 0));
          if (reached) break;
          await new Promise((r) => setTimeout(r, 5));
        }
        // While the skill loads, the user replaces the staged file with
        // another live one, then opens chat B: loadSession() persists that
        // edit onto the owner's draft (signature moves, live intent moves).
        __setPendingFilesReal(opts.replacementFiles);
        __failNextDraftSave(opts.failRestoreSave ? 1 : 0);
        __switchSession(opts.switchToSid, opts.draft);
        __settleFetch('success');
        await sendPromise;
        await new Promise((resolve) => setTimeout(resolve, 10));
        const out = {
          composerAfter: __composer(),
          steerCalls: __apiCalls().filter((c) => c && c.path === '/api/chat/steer').length,
          draftSaves: __saveKinds(),
          failures: __failKinds(),
          localIntentTags: (__localIntent(opts.ownerSid) || []).map((f) => (f && f.__tag) || 'no-tag'),
          thrown,
        };
        S.busy = false;
        S.activeStreamId = null;
        S.pendingFiles = [];
        window._defaultMessageMode = 'steer';
        return out;
      };
      const runDeadRunRecovery = async (explicitSteer=true) => {
        __setComposer('/reviewdemo:under_score do EXACT');
        __setSkills([__UNDERSCORE_ROW__]);
        __clearSkillContent();
        __setSkillContent('reviewdemo:under_score', 'UNDERSCORE SKILL BODY');
        __resetApiCalls();
        __resetQueue();
        __resetCreated();
        S.session = { session_id: 'sess-1' };
        S.messages = [];
        INFLIGHT = {};
        S.busy = false;
        S.activeStreamId = null;
        // The payload the busy branch assembled and handed to _trySteer.
        const payload = '[USER OVERRIDE] You MUST follow the skill '
          + "'reviewdemo:under_score' content provided below before responding"
          + ' to the next message. UNDERSCORE SKILL BODY '
          + '[FORCED SKILL CONTEXT: reviewdemo:under_score] do EXACT';
        _showSteerRecovery(payload, explicitSteer, 'stream_dead', '/reviewdemo:under_score do EXACT', true);
        const strip = __created().find((e) => e && e.className === 'steer-recovery');
        const retry = strip && strip.children.find((c) => c && c.tagName === 'BUTTON');
        let fired = false;
        if (retry) { fired = true; retry.__fire('click'); }
        for (let i = 0; i < 200; i++) {
          if (__apiCalls().some((c) => c && c.path === '/api/chat/start')) break;
          await new Promise((r) => setTimeout(r, 5));
        }
        const startCall = __apiCalls().find((c) => c && c.path === '/api/chat/start');
        return {
          fired,
          startBody: startCall ? JSON.parse(startCall.opts.body) : null,
          composerAfter: __composer(),
        };
      };
      // ── #7781 review 2026-12-04: the EXPLICIT /steer producer's owner ──
      // cmdSteer resolves the plugin skill over the network BEFORE _trySteer
      // captures its owner. The await therefore opened an ownership window:
      // whichever chat was active when the content answered was adopted as
      // the steer target. These runners drive the REAL cmdSteer().
      const setupExplicit = (opts) => {
        __resetDraftSaves();
        __resetSwitchLog();
        __resetDraftPayloads();
        __resetDraftRevisions();
        __resetLocalIntents();
        __resetCreated();
        __resetApiCalls();
        __resetQueue();
        __failSkillsListing(false);
        __setSkills([__PLUGIN_ROW__]);
        __clearSkillContent();
        __setSkillContent('demo:skill', 'DEMO SKILL BODY');
        __setComposer(opts.composerText || '/steer /demo:skill do X');
        S.session = { session_id: opts.ownerSid || 'sess-A', active_stream_id: opts.ownerStreamId || 'run-A' };
        S.messages = [];
        INFLIGHT = {};
        S.busy = true;
        S.activeStreamId = opts.ownerStreamId || 'run-A';
        S.pendingFiles = (opts.pendingFiles || []).slice();
        window._defaultMessageMode = 'steer';
      };
      const explicitSteerOutcome = () => {
        const steerCalls = __apiCalls().filter((c) => c && c.path === '/api/chat/steer');
        const steerCall = steerCalls[steerCalls.length - 1];
        const uploadCalls = __apiCalls().filter((c) => c && c.path === '/api/upload');
        return {
          steerCalls: steerCalls.length,
          steerBody: steerCall ? JSON.parse(steerCall.opts.body) : null,
          uploadCalls: uploadCalls.length,
          uploadBodies: uploadCalls.map((c) => JSON.stringify(c.opts && c.opts.body || {})),
          uploadTags: __apiCalls().filter((c) => c && c.path === '__upload_files__')
            .map((c) => c.tags),
          contentFetches: __apiCalls()
            .filter((c) => c && c.path.indexOf('/api/skills/content?name=') === 0)
            .map((c) => c.path),
          composerAfter: __composer(),
          pendingFilesAfter: (S.pendingFiles || []).map((f) => ({ name: f && f.name, tag: (f && f.__tag) || null })),
          draftSaves: __saveKinds(),
          switchLog: __switchLog().slice(),
        };
      };
      const resetExplicitState = () => {
        S.busy = false;
        S.activeStreamId = null;
        S.pendingFiles = [];
        window._defaultMessageMode = 'steer';
      };
      // The maintainer's replay: chat A issues the explicit /steer, the
      // skill-content response is held, the active state moves to busy chat B
      // (newer B draft + a newly staged browser File), then the response is
      // released.
      const runExplicitSteerDeferredSwitch = async (opts) => {
        setupExplicit(opts);
        __deferFetch('content');
        let thrown = null;
        // Drive the REAL chain: send() intercepts the busy-control /steer and
        // calls cmdSteer() after clearing the composer.
        const steerPromise = send(opts.composerText || '/steer /demo:skill do X').catch((e) => { thrown = String((e && e.message) || e); });
        for (let i = 0; i < 200; i++) {
          const reached = __apiCalls().some((c) => c && c.path.indexOf('/api/skills/content?name=') === 0);
          if (reached) break;
          await new Promise((r) => setTimeout(r, 5));
        }
        // The user opens another busy chat with a newer draft and a newly
        // staged browser File while the content response is held.
        __switchSession(opts.switchToSid, opts.switchDraft);
        __setPendingFilesReal((opts.switchFiles || []).slice());
        __settleFetch(opts.mode || 'success', opts.errorMessage);
        await steerPromise;
        const out = Object.assign(explicitSteerOutcome(), { thrown });
        resetExplicitState();
        return out;
      };
      // The run that issued the steer was REPLACED: the captured turn ended
      // and another run started. The resolved body was fetched for the old
      // run, so it must not ride the new one.
      const runExplicitSteerRunReplacement = async (opts) => {
        setupExplicit(opts);
        __deferFetch('content');
        let thrown = null;
        // Drive the REAL chain: send() intercepts the busy-control /steer and
        // calls cmdSteer() after clearing the composer.
        const steerPromise = send(opts.composerText || '/steer /demo:skill do X').catch((e) => { thrown = String((e && e.message) || e); });
        for (let i = 0; i < 200; i++) {
          const reached = __apiCalls().some((c) => c && c.path.indexOf('/api/skills/content?name=') === 0);
          if (reached) break;
          await new Promise((r) => setTimeout(r, 5));
        }
        // Same chat, but the run is a different one now.
        S.activeStreamId = opts.replacementStreamId || 'run-B';
        S.session = { session_id: opts.ownerSid || 'sess-A', active_stream_id: opts.replacementStreamId || 'run-B' };
        __settleFetch('success');
        await steerPromise;
        const out = Object.assign(explicitSteerOutcome(), { thrown });
        resetExplicitState();
        return out;
      };
      // The control: no switch at all — the resolved body IS delivered.
      const runExplicitSteerNoSwitch = async (opts) => {
        setupExplicit(opts);
        __deferFetch('content');
        let thrown = null;
        // Drive the REAL chain: send() intercepts the busy-control /steer and
        // calls cmdSteer() after clearing the composer.
        const steerPromise = send(opts.composerText || '/steer /demo:skill do X').catch((e) => { thrown = String((e && e.message) || e); });
        for (let i = 0; i < 200; i++) {
          const reached = __apiCalls().some((c) => c && c.path.indexOf('/api/skills/content?name=') === 0);
          if (reached) break;
          await new Promise((r) => setTimeout(r, 5));
        }
        __settleFetch('success');
        await steerPromise;
        const out = Object.assign(explicitSteerOutcome(), { thrown });
        resetExplicitState();
        return out;
      };


      // The ORDINARY busy producer under a run replacement: the captured turn
      // ended and another run started while the skill content loaded.
      const runOrdinaryProducerRunReplacement = async (opts) => {
        setupExplicit(opts);
        __setSkills([__UNDERSCORE_ROW__]);
        __clearSkillContent();
        __setSkillContent('reviewdemo:under_score', 'UNDERSCORE SKILL BODY');
        __setComposer('/reviewdemo:under_score do EXACT');
        __deferFetch('content');
        let thrown = null;
        const sendPromise = send('/reviewdemo:under_score do EXACT').catch((e) => { thrown = String((e && e.message) || e); });
        for (let i = 0; i < 200; i++) {
          const reached = __apiCalls().some((c) => c && c.path.indexOf('/api/skills/content?name=') === 0);
          if (reached) break;
          await new Promise((r) => setTimeout(r, 5));
        }
        S.activeStreamId = opts.replacementStreamId || 'run-B';
        S.session = { session_id: opts.ownerSid || 'sess-A', active_stream_id: opts.replacementStreamId || 'run-B' };
        __settleFetch('success');
        await sendPromise;
        const steerCalls = __apiCalls().filter((c) => c && c.path === '/api/chat/steer');
        const steerCall = steerCalls[steerCalls.length - 1];
        const out = {
          steerCalls: steerCalls.length,
          steerBody: steerCall ? JSON.parse(steerCall.opts.body) : null,
          contentFetches: __apiCalls()
            .filter((c) => c && c.path.indexOf('/api/skills/content?name=') === 0)
            .map((c) => c.path),
          composerAfter: __composer(),
          thrown,
        };
        resetExplicitState();
        return out;
      };
      const _ordinaryRunReplacement = await runOrdinaryProducerRunReplacement({
        ownerSid: 'sess-A', ownerStreamId: 'run-A',
        replacementStreamId: 'run-B',
      });


      // The skill content request FAILS: the busy send() path has already
      // cleared the composer, so the command must be handed back to the chat
      // that issued it — otherwise the user loses the command and its
      // instructions (greptile P1, 2026-12-05).
      const runExplicitSteerLoadFailure = async (opts) => {
        setupExplicit(opts);
        __deferFetch('content');
        let thrown = null;
        const steerPromise = send(opts.composerText || '/steer /demo:skill do X').catch((e) => { thrown = String((e && e.message) || e); });
        for (let i = 0; i < 200; i++) {
          const reached = __apiCalls().some((c) => c && c.path.indexOf('/api/skills/content?name=') === 0);
          if (reached) break;
          await new Promise((r) => setTimeout(r, 5));
        }
        __settleFetch('error', opts.errorMessage || 'skill content unavailable');
        await steerPromise;
        const out = Object.assign(explicitSteerOutcome(), { thrown });
        resetExplicitState();
        return out;
      };
      // Files staged for the user's NEXT message while the skill loaded must
      // not ride the steer (greptile P1, 2026-12-05): the steer carries the
      // files captured at issue time, and the later ones stay in the tray.
      const runExplicitSteerLaterFiles = async (opts) => {
        setupExplicit(opts);
        __deferFetch('content');
        let thrown = null;
        const steerPromise = send(opts.composerText || '/steer /demo:skill do X').catch((e) => { thrown = String((e && e.message) || e); });
        for (let i = 0; i < 200; i++) {
          const reached = __apiCalls().some((c) => c && c.path.indexOf('/api/skills/content?name=') === 0);
          if (reached) break;
          await new Promise((r) => setTimeout(r, 5));
        }
        // The user stages another file for their next message while the skill
        // content is in flight.
        __setPendingFilesReal((opts.laterFiles || []).slice());
        __settleFetch('success');
        await steerPromise;
        const out = Object.assign(explicitSteerOutcome(), { thrown });
        resetExplicitState();
        return out;
      };


      const _loadFailure = await runExplicitSteerLoadFailure({
        ownerSid: 'sess-A', ownerStreamId: 'run-A',
        composerText: '/steer /demo:skill do X',
        errorMessage: 'skill content unavailable',
      });
      const _laterFiles = await runExplicitSteerLaterFiles({
        ownerSid: 'sess-A', ownerStreamId: 'run-A',
        composerText: '/steer /demo:skill do X',
        pendingFiles: [makeLiveFile('owner-a.pdf', 'application/pdf', 'owner-a')],
        laterFiles: [makeLiveFile('later.pdf', 'application/pdf', 'later')],
      });

      const _deferredOwnerSwitch = await runExplicitSteerDeferredSwitch({
        ownerSid: 'sess-A', ownerStreamId: 'run-A',
        composerText: '/steer /demo:skill do X',
        argText: '/demo:skill do X',
        pendingFiles: [makeLiveFile('owner-a.pdf', 'application/pdf', 'owner-a')],
        switchToSid: 'sess-B', switchDraft: 'chat B draft',
        switchFiles: [makeLiveFile('owner-b.pdf', 'application/pdf', 'owner-b')],
      });
      const _runReplacement = await runExplicitSteerRunReplacement({
        ownerSid: 'sess-A', ownerStreamId: 'run-A',
        composerText: '/steer /demo:skill do X',
        argText: '/demo:skill do X',
        replacementStreamId: 'run-B',
      });
      const _noSwitch = await runExplicitSteerNoSwitch({
        ownerSid: 'sess-A', ownerStreamId: 'run-A',
        composerText: '/steer /demo:skill do X',
        argText: '/demo:skill do X',
      });
      // Both recovery-producer controls: the ordinary busy producer and the
      // explicit steer producer must keep their resolved payload in the
      // dead-run recovery.
      const _deadRunBusyProducer = await runDeadRunRecoveryChain('/reviewdemo:under_score do EXACT', [__UNDERSCORE_ROW__], { 'reviewdemo:under_score': 'UNDERSCORE SKILL BODY' }, {});
      const _deadRunExplicitSteer = await runDeadRunRecoveryChain('/steer /reviewdemo:under_score do EXACT', [__UNDERSCORE_ROW__], { 'reviewdemo:under_score': 'UNDERSCORE SKILL BODY' }, { explicitSteer: true });

      return {
        deferredOwnerSwitch: _deferredOwnerSwitch,
        runReplacement: _runReplacement,
        noSwitch: _noSwitch,
        deadRunBusyProducer: _deadRunBusyProducer,
        deadRunExplicitSteer: _deadRunExplicitSteer,
        ordinaryRunReplacement: _ordinaryRunReplacement,
        loadFailure: _loadFailure,
        laterFiles: _laterFiles,
      };
    })()`, ctx);
    process.stdout.write(JSON.stringify(result), () => process.exit(0));
  } catch (err) {
    console.error(err && err.stack || err);
    process.exit(1);
  }
})();
"""


def _run_harness() -> dict:
    script = (
        _HARNESS.replace("__COMMANDS_JS__", json.dumps(COMMANDS_JS, ensure_ascii=False))
        .replace("__MESSAGES_JS__", json.dumps(MESSAGES_JS, ensure_ascii=False))
        .replace("__PLUGIN_ROW__", json.dumps(PLUGIN_ROW))
        .replace("__UNDERSCORE_ROW__", json.dumps(UNDERSCORE_ROW))
    )
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as handle:
        handle.write(script)
        script_path = Path(handle.name)
    try:
        proc = subprocess.run(["node", str(script_path)], capture_output=True, text=True, timeout=120)
    finally:
        script_path.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"node harness failed (exit {proc.returncode}):\n{proc.stderr}\n{proc.stdout}"
        )
    return json.loads(proc.stdout)


def test_explicit_steer_deferred_content_owner_switch_does_not_deliver_to_the_other_chat():
    """The maintainer's replay: chat A's explicit /steer must not land in chat B.

    Before the fix the steer request carried B's session id with A's skill
    instructions, and the upload used B's id with A's file bytes.
    """
    result = _run_harness()["deferredOwnerSwitch"]
    # The race window was genuinely exercised: the content fetch happened.
    assert result["contentFetches"], result
    # Nothing may be delivered anywhere.
    assert result["steerCalls"] == 0, result
    assert result["steerBody"] is None, result
    # No upload may happen either (the file bytes are A's, not B's).
    assert result["uploadCalls"] == 0, result
    # The other chat's newer text must survive.
    assert result["composerAfter"] == "chat B draft", result
    # The other chat's staged file must survive: acceptance removing it from
    # B's tray was the wrong-recipient symptom.
    assert [f["tag"] for f in result["pendingFilesAfter"]] == ["owner-b"], result
    assert result["thrown"] is None, result


def test_explicit_steer_deferred_content_owner_switch_returns_the_command_to_the_issuing_chat():
    """The command must go back to the chat that issued it, not be lost."""
    result = _run_harness()["deferredOwnerSwitch"]
    owner_saves = [s for s in result["draftSaves"] if s["sid"] == "sess-A"]
    assert owner_saves, result
    assert owner_saves[-1]["text"] == "/steer /demo:skill do X", result
    # The issuing chat's staged file rides along with the returned command.
    assert [f["tag"] for f in owner_saves[-1]["fileKinds"]] == ["owner-a"], result
    # The other chat's draft must NOT be rewritten.
    other_saves = [s for s in result["draftSaves"] if s["sid"] == "sess-B"]
    assert not other_saves, result


def test_explicit_steer_run_replacement_does_not_deliver_to_the_replaced_run():
    """A REPLACED run is a different run: the resolved body must not ride it."""
    result = _run_harness()["runReplacement"]
    assert result["contentFetches"], result
    assert result["steerCalls"] == 0, result
    assert result["steerBody"] is None, result
    assert result["thrown"] is None, result


def test_explicit_steer_without_a_switch_still_delivers_the_resolved_body():
    """The control: the owner fence must not break the happy path."""
    result = _run_harness()["noSwitch"]
    assert result["steerCalls"] == 1, result
    body = result["steerBody"]
    assert body is not None, result
    # The payload goes to the ISSUING chat.
    assert body["session_id"] == "sess-A", result
    # And it carries the resolved skill body, not the literal command.
    assert "DEMO SKILL BODY" in body["text"], result
    assert "do X" in body["text"], result
    assert "[FORCED SKILL CONTEXT: demo:skill]" in body["text"], result
    # The content request was made for the issuing session.
    assert result["contentFetches"][0].startswith("/api/skills/content?name=demo%3Askill"), result
    assert "session_id=sess-A" in result["contentFetches"][0], result
    assert result["thrown"] is None, result


def test_recovery_producer_control_busy_keeps_the_resolved_body():
    """The ordinary busy producer must keep its resolved payload in the
    dead-run recovery (the repair this round keeps)."""
    result = _run_harness()["deadRunBusyProducer"]
    assert result["steerCalls"] == 1, result
    assert "UNDERSCORE SKILL BODY" in (result["steerText"] or ""), result
    assert result["fired"] is True, result
    message = result["nextTurnMessage"]
    assert message is not None, result
    assert "UNDERSCORE SKILL BODY" in message, result
    assert "[FORCED SKILL CONTEXT: reviewdemo:under_score]" in message, result
    # Carried, not re-resolved.
    assert result["recoveryContentFetches"] == [], result
    assert result["recoverySkillsFetches"] == 0, result


def test_recovery_producer_control_explicit_steer_keeps_the_resolved_body():
    """The explicit steer producer must keep its resolved payload in the
    dead-run recovery (the repair this round keeps)."""
    result = _run_harness()["deadRunExplicitSteer"]
    assert result["steerCalls"] == 1, result
    assert "UNDERSCORE SKILL BODY" in (result["steerText"] or ""), result
    assert result["fired"] is True, result
    message = result["nextTurnMessage"]
    assert message is not None, result
    assert "UNDERSCORE SKILL BODY" in message, result
    assert "[FORCED SKILL CONTEXT: reviewdemo:under_score]" in message, result
    # Carried, not re-resolved.
    assert result["recoveryContentFetches"] == [], result
    assert result["recoverySkillsFetches"] == 0, result


def test_ordinary_busy_producer_run_replacement_characterisation():
    """Characterisation: the ORDINARY busy producer fences the SESSION only.

    The maintainer's finding names the ordinary busy producer as the model that
    fences its issuing owner correctly — and it does, but the fence it applies
    (messages.js `_busyOwnerSid`) compares the SESSION only. A replaced RUN in
    the SAME chat is therefore not caught by that producer.

    This round's scope is the EXPLICIT producer's owner-capture gap, and the
    maintainer asked to keep the ordinary producer's existing repairs — so this
    round does NOT change that producer. This test records the current
    behaviour so the asymmetry is visible and cannot drift silently: the
    explicit producer stops on a replaced run, the ordinary one does not.

    If the maintainer wants both producers fenced on the run, this is the test
    that has to change with it.
    """
    result = _run_harness()["ordinaryRunReplacement"]
    # The race window was exercised: the content fetch happened.
    assert result["contentFetches"], result
    # The ordinary producer still steers — its fence is the session, which did
    # not change here.
    assert result["steerCalls"] == 1, result
    body = result["steerBody"]
    assert body is not None, result
    # It went to the same (still-current) session, carrying the resolved body.
    assert body["session_id"] == "sess-A", result
    assert "UNDERSCORE SKILL BODY" in body["text"], result
    assert result["thrown"] is None, result


def test_explicit_steer_failed_skill_load_returns_the_command_to_the_issuing_chat():
    """A failed skill load must not swallow the command (greptile P1).

    The busy send() path has already cleared the composer, so a failed
    content fetch that only showed a toast would lose the command and its
    instructions.
    """
    result = _run_harness()["loadFailure"]
    # Nothing may be steered.
    assert result["steerCalls"] == 0, result
    # The command goes back to the chat that issued it.
    owner_saves = [s for s in result["draftSaves"] if s["sid"] == "sess-A"]
    assert owner_saves, result
    assert owner_saves[-1]["text"] == "/steer /demo:skill do X", result
    assert result["thrown"] is None, result


def test_explicit_steer_does_not_take_files_staged_after_the_issue():
    """Files staged for the user's NEXT message must not ride this steer.

    The steer carries the files captured at issue time; a file staged while
    the skill content loaded stays in the tray (greptile P1).
    """
    result = _run_harness()["laterFiles"]
    assert result["steerCalls"] == 1, result
    # The upload carried only the file that belonged to the steer.
    uploaded = [tag for batch in result["uploadTags"] for tag in batch]
    assert uploaded == ["owner-a"], result
    # The later file stays staged for the user's next message.
    assert [f["tag"] for f in result["pendingFilesAfter"]] == ["later"], result
    assert result["thrown"] is None, result
