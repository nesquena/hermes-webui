// Production outline IIFE + real sessions.js full-load/freshness functions.
// Only DOM output, network transport and unrelated tool-card synchronization
// are faked. No network, jsdom, timing sleeps or copied outline implementation.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.resolve(__dirname, '../..');
const outline = fs.readFileSync(path.join(root, 'static/outline.js'), 'utf8');
const sessions = fs.readFileSync(path.join(root, 'static/sessions.js'), 'utf8');
const fullLoad = sessions.slice(sessions.indexOf('function _transcriptFreshnessSnapshot()'),
  sessions.indexOf('const SESSION_ARCHIVED_PAGE_SIZE'));
const flush = () => new Promise(resolve => setImmediate(resolve));
const tail = () => [{role: 'user', content: 'local tail'}];
const full = () => [{role: 'user', content: 'full first'}, {role: 'assistant', content: 'answer'},
  {role: 'user', content: 'full last'}];
const wire = entries => ({session: {session_id: 'sid &/?', outline: entries, message_count: 9}});
const entries = [{idx: 2, label: 1, excerpt: '<server first>'}, {idx: 8, label: 2, excerpt: 'server last'}];
const history = () => ({session: {messages: full(), tool_calls: [{id: 'tool'}],
  message_count: 3, visible_message_count: 3}});

function setup() {
  const elements = Object.fromEntries(['outlinePanel', 'outlinePanelWrapper', 'outlineToggleBtn']
    .map(id => [id, {innerHTML: '', hidden: true}]));
  const calls = [];
  const c = {
    S: {session: {session_id: 'sid &/?', profile: 'default', message_count: 9},
      activeProfile: 'default', busy: false, activeStreamId: null, messages: tail()},
    _messagesTruncated: true, _loadingOlder: false, _loadingSessionId: null,
    _messagesGeneration: 10, _messageRenderWindowSize: 1, _oldestIdx: 8,
    _currentPanel: 'chat', toolSyncs: 0,
    document: {getElementById: id => elements[id] || null, querySelector: () => null,
      addEventListener() {}, documentElement: {dataset: {}, style: {setProperty() {}}}},
    matchMedia: () => ({matches: false}), addEventListener() {},
    renderMessages() { return 'rendered'; }, t: key => key,
    _showConversationOutline: true,
    _bumpMessagesGeneration() { c._messagesGeneration++; },
    _syncToolCallsForLoadedMessages() { c.toolSyncs++; },
    _currentMessageRenderWindowSize: () => c._messageRenderWindowSize,
    _messageRenderableMessageCount: () => c.S.messages.length,
    api(url, options) {
      return new Promise((resolve, reject) => calls.push({url, options, resolve, reject}));
    },
  };
  c.window = c;
  vm.createContext(c);
  vm.runInContext(fullLoad, c, {filename: 'sessions.js (full-load functions)'});
  vm.runInContext(outline, c, {filename: 'outline.js'});
  return {c, calls, panel: elements.outlinePanel, wrapper: elements.outlinePanelWrapper};
}
function assertRequest(call, mode) {
  assert.equal(call.url, '/api/session?session_id=sid%20%26%2F%3F&messages=1&resolve_model=0&' + mode);
  assert.equal(call.options.timeoutMs, mode === 'outline=1' ? 30000 : 120000);
}
function compactRendered(panel) {
  assert.match(panel.innerHTML, /_outlineJump\(2\)/);
  assert.match(panel.innerHTML, /_outlineJump\(8\)/);
  assert.match(panel.innerHTML, /&lt;server first&gt;/);
  assert.match(panel.innerHTML, /outline-entry-num">2</);
  assert.doesNotMatch(panel.innerHTML, /local tail|undefined/);
}
async function openCompact(h, payload = wire(entries)) {
  h.c.toggleOutlinePanel();
  assertRequest(h.calls[0], 'outline=1');
  h.calls[0].resolve(payload);
  await flush();
}

async function run(name) {
  const h = setup();
  const {c, calls, panel, wrapper} = h;
  if (name === 'success' || name === 'empty') {
    const original = c.S.messages;
    await openCompact(h, wire(name === 'empty' ? [] : entries));
    assert.equal(wrapper.hidden, false);
    assert.equal(calls.length, 2);
    assertRequest(calls[1], 'msg_limit=all');
    assert.equal(c.S.messages, original, 'compact response must not replace transcript');
    assert.equal(c._messageRenderWindowSize, 1, 'warm must not expand before success');
    if (name === 'empty') assert.match(panel.innerHTML, /outline_empty/);
    else compactRendered(panel);
    assert.equal(c.renderMessages(), 'rendered');
    if (name === 'empty') assert.match(panel.innerHTML, /outline_empty/);
    else compactRendered(panel); // cached full index list beats loaded tail
    calls[1].resolve(history());
    await flush();
    assert.equal(c._messagesTruncated, false);
    assert.equal(c._messageRenderWindowSize, 3);
    assert.equal(c._loadingOlder, false);
    assert.equal(c.S.session.message_count, 3);
    assert.equal(c.toolSyncs, 1);
    c.renderMessages();
    assert.match(panel.innerHTML, /full first/);
    assert.match(panel.innerHTML, /full last/);
    assert.doesNotMatch(panel.innerHTML, /server first|server last/);
  } else if (name.startsWith('fallback-')) {
    const bad = {
      missing: undefined, null: null, root: {}, session: {session: {}},
      object: {session: {outline: {}}}, string: {session: {outline: 'bad'}},
      entry: {session: {outline: [null]}},
    };
    c.toggleOutlinePanel();
    assertRequest(calls[0], 'outline=1');
    const kind = name.slice('fallback-'.length);
    if (kind === 'failure') calls[0].reject(new Error('transport unavailable'));
    else calls[0].resolve(bad[kind]);
    await flush();
    assert.equal(calls.length, 2, 'unavailable endpoint must fall back to full load');
    assertRequest(calls[1], 'msg_limit=all');
    assert.match(panel.innerHTML, /outline_loading/, 'fallback remains blocking');
    calls[1].resolve(history());
    await flush();
    assert.match(panel.innerHTML, /full first/);
    assert.match(panel.innerHTML, /_outlineJump\(2\)/);
    assert.doesNotMatch(panel.innerHTML, /undefined|local tail/);
    assert.equal(c._messageRenderWindowSize, 3);
    assert.equal(c._loadingOlder, false);
  } else if (name === 'session-switch' || name === 'closed') {
    c.toggleOutlinePanel();
    if (name === 'closed') c.toggleOutlinePanel();
    else {
      c.S.session = {session_id: 'other', profile: 'work'};
      c.S.activeProfile = 'work';
      c.S.messages = [{role: 'user', content: 'other profile question'}];
      c.renderMessages();
    }
    const before = panel.innerHTML;
    calls[0].resolve(wire(entries));
    await flush();
    assert.equal(calls.length, 1, 'retired compact request must not start warming');
    assert.equal(panel.innerHTML, before);
    assert.doesNotMatch(panel.innerHTML, /server first/);
    if (name === 'closed') assert.equal(wrapper.hidden, true);
  } else if (name === 'cache-identity') {
    await openCompact(h);
    compactRendered(panel);
    // Normal cross-profile session navigation changes the session owner and sid.
    // Render before the next outline fetch to expose accidental old cache reuse.
    c.S.activeProfile = 'work';
    c.S.session = {session_id: 'other', profile: 'work'};
    c.S.messages = [{role: 'user', content: 'other profile question'}];
    c.renderMessages();
    assert.match(panel.innerHTML, /other profile question/);
    assert.doesNotMatch(panel.innerHTML, /server first|server last/);
    const before = panel.innerHTML;
    calls[1].resolve(history());
    await flush();
    assert.equal(panel.innerHTML, before);
    assert.equal(c.S.messages[0].content, 'other profile question');
    assert.equal(c._messagesTruncated, true);
    assert.equal(c._loadingOlder, false);
  } else if (name.startsWith('warm-stale-')) {
    await openCompact(h);
    compactRendered(panel);
    const kind = name.slice('warm-stale-'.length);
    if (kind === 'append') c.S.messages.push({role: 'user', content: 'just sent'});
    else if (kind === 'replace') c.S.messages = [{role: 'assistant', content: 'just completed'}];
    else if (kind === 'generation') c._messagesGeneration++;
    else if (kind === 'busy') c.S.busy = true;
    else if (kind === 'stream') c.S.activeStreamId = 'live';
    const messages = c.S.messages;
    const before = JSON.stringify({messages, session: c.S.session, generation: c._messagesGeneration,
      truncated: c._messagesTruncated, oldest: c._oldestIdx, window: c._messageRenderWindowSize,
      tools: c.toolSyncs, panel: panel.innerHTML});
    calls[1].resolve(history());
    await flush();
    assert.equal(c.S.messages, messages, 'stale warm must retain exact live array');
    assert.equal(JSON.stringify({messages: c.S.messages, session: c.S.session, generation: c._messagesGeneration,
      truncated: c._messagesTruncated, oldest: c._oldestIdx, window: c._messageRenderWindowSize,
      tools: c.toolSyncs, panel: panel.innerHTML}), before, 'stale warm must be a no-op');
    assert.equal(c._loadingOlder, false, 'stale load releases mutex');
  } else if (name === 'warm-failure') {
    await openCompact(h);
    const messages = c.S.messages;
    const before = panel.innerHTML;
    calls[1].reject(new Error('background load failed'));
    await flush();
    assert.equal(c.S.messages, messages);
    assert.equal(panel.innerHTML, before);
    assert.equal(c._messagesTruncated, true);
    assert.equal(c._messageRenderWindowSize, 1);
    assert.equal(c._loadingOlder, false);
  } else throw new Error('unknown scenario: ' + name);
}
run(process.argv[2]).then(() => console.log('PASS ' + process.argv[2])).catch(error => {
  console.error(error);
  process.exitCode = 1;
});
