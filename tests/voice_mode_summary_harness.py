"""Browserless Node harnesses for voice-mode summary UI behaviour."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for voice-mode behavior tests")
    return node


def _run_driver(tmp_path: Path, driver_src: str, *args) -> dict:
    driver = tmp_path / "voice_mode_driver.js"
    driver.write_text(driver_src, encoding="utf-8")
    proc = subprocess.run(
        [_node(), str(driver), *[str(a) for a in args]],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


_PICKER_DRIVER = r"""
const vm = require('vm');
const fs = require('fs');
const boot = fs.readFileSync(process.argv[2], 'utf8');
const scenario = JSON.parse(process.argv[3] || '{}');
const start = boot.indexOf('function _voiceModePrefEnabled(){');
const end = boot.indexOf("  let _voiceModeState='idle';", start);
if (start < 0 || end < 0) throw new Error('voice picker block not found');
const src = boot.slice(start, end);
class ClassList {
  constructor() { this.set = new Set(); }
  add(c) { this.set.add(c); }
  remove(c) { this.set.delete(c); }
  contains(c) { return this.set.has(c); }
  toggle(c, on) { if (on === undefined) on = !this.set.has(c); if (on) this.set.add(c); else this.set.delete(c); }
}
function emitter(obj) {
  const map = {};
  obj.addEventListener = (type, fn) => { (map[type] = map[type] || []).push(fn); };
  obj._emit = (type, event) => { (map[type] || []).forEach((fn) => fn(event)); };
  return obj;
}
const log = { posts: [], toasts: [], deactivated: 0 };
const optList = ['off', 'short', 'detailed'].map((value) => {
  const o = { dataset: { value }, classList: new ClassList(), disabled: false, attrs: {} };
  o.setAttribute = (k, v) => { o.attrs[k] = String(v); };
  o.focus = () => { document.activeElement = o; };
  o.closest = (sel) => sel === '.voice-mode-picker-option' ? o : null;
  o.getBoundingClientRect = () => ({ left: 0, top: 0, width: 120, height: 30 });
  return o;
});
function pickOptions(sel) {
  let xs = optList.slice();
  if (sel.includes(':not([disabled])')) xs = xs.filter((o) => !o.disabled);
  if (sel.includes('.selected')) xs = xs.filter((o) => o.classList.contains('selected'));
  return xs;
}
const summaryPicker = emitter({
  hidden: true, style: {}, attrs: {},
  setAttribute(k, v) { this.attrs[k] = String(v); },
  querySelectorAll(sel) { return pickOptions(sel); },
  querySelector(sel) { return pickOptions(sel)[0] || null; },
  contains(el) { return el === summaryPicker || optList.includes(el); },
  getBoundingClientRect() { return { left: 0, top: 0, width: 120, height: 90 }; },
});
const modeBtn = emitter({
  style: {}, attrs: {}, onclick: null,
  setAttribute(k, v) { this.attrs[k] = String(v); },
  getBoundingClientRect() { return { left: 10, top: 120, right: 50, bottom: 150, width: 40, height: 30 }; },
  setPointerCapture() {},
  focus() {},
});
const settingsSelect = { value: 'off' };
const storage = new Map([
  ['hermes-voice-mode-button', 'true'],
  ['hermes-voice-mode-summary', 'off'],
]);
const localStorage = {
  getItem: (k) => storage.has(k) ? storage.get(k) : null,
  setItem: (k, v) => storage.set(k, String(v)),
  removeItem: (k) => storage.delete(k),
};
const document = emitter({
  activeElement: null,
  getElementById: (id) => id === 'settingsVoiceModeSummary' ? settingsSelect : null,
  elementFromPoint: (x, y) => x < 30 ? optList[0] : (x < 70 ? optList[1] : optList[2]),
});
const window = emitter({
  innerWidth: 1024,
  innerHeight: 768,
  _voiceModeSummarySupported: Object.prototype.hasOwnProperty.call(scenario, 'supported') ? scenario.supported : true,
});
const sandbox = {
  console, setTimeout, clearTimeout, window, document, localStorage, modeBtn, summaryPicker,
  t: (key) => key,
  showToast: (msg) => log.toasts.push(msg),
  api: async (url, opts) => {
    log.posts.push({ url, body: opts && opts.body ? JSON.parse(opts.body) : null });
    return {};
  },
  _deactivate: () => {},
};
sandbox._deactivate = () => {
  log.deactivated += 1;
  if (sandbox.__test) sandbox.__test.setActive(false);
};
vm.createContext(sandbox);
vm.runInContext(src + `\n;globalThis.__test = {
  init: _initVoiceSummaryPicker,
  setActive: (v) => { _voiceModeActive = !!v; },
  isActive: () => _voiceModeActive,
  isOpen: () => _voicePickerOpen,
};`, sandbox);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
(async () => {
  sandbox.__test.init();
  const initialDisabled = optList.map((o) => o.disabled);
  modeBtn._emit('pointerdown', { pointerType: 'mouse', button: 0, pointerId: 1, clientX: 10, clientY: 130 });
  await sleep(520);
  const opened = sandbox.__test.isOpen();
  window._emit('pointermove', { pointerId: 1, clientX: 100, clientY: 20, cancelable: true, preventDefault() {} });
  window._emit('pointerup', { pointerId: 1, clientX: 100, clientY: 20 });
  await sleep(20);
  const afterPointer = {
    posts: log.posts.slice(), storage: Object.fromEntries(storage),
    select: settingsSelect.value, hidden: summaryPicker.hidden,
  };
  sandbox.__test.setActive(true);
  let prevented = 0;
  modeBtn._emit('keydown', { key: 'ArrowDown', preventDefault() { prevented += 1; } });
  const keyboardOpened = sandbox.__test.isOpen();
  summaryPicker._emit('keydown', { key: 'ArrowDown', preventDefault() { prevented += 1; } });
  summaryPicker._emit('keydown', { key: 'Enter', preventDefault() { prevented += 1; } });
  await sleep(20);
  const afterKeyboard = {
    posts: log.posts.slice(), storage: Object.fromEntries(storage),
    select: settingsSelect.value, hidden: summaryPicker.hidden,
    deactivated: log.deactivated, active: sandbox.__test.isActive(), prevented,
  };
  process.stdout.write(JSON.stringify({ opened, initialDisabled, afterPointer, keyboardOpened, afterKeyboard }));
})().catch((err) => { console.error(err); process.exit(1); });
"""


def run_picker_scenario(tmp_path: Path, supported=True) -> dict:
    return _run_driver(
        tmp_path,
        _PICKER_DRIVER,
        ROOT / "static" / "boot.js",
        json.dumps({"supported": supported}),
    )


_SW_DRIVER = r"""
const vm = require('vm');
const fs = require('fs');
const sw = fs.readFileSync(process.argv[2], 'utf8');
const urls = JSON.parse(process.argv[3]);
let fetchHandler = null;
const self = {
  location: { origin: 'https://example.test' },
  registration: { scope: 'https://example.test/' },
  addEventListener(type, fn) { if (type === 'fetch') fetchHandler = fn; },
  skipWaiting() {},
  clients: { claim() {} },
};
class FakeRequest {
  constructor(input, init) {
    this.url = typeof input === 'string' ? input : input.url;
    this.method = (init && init.method) || (input && input.method) || 'GET';
    this.mode = (init && init.mode) || (input && input.mode) || 'cors';
  }
}
class FakeResponse {
  constructor(body, init) { this.body = body; this.status = (init && init.status) || 200; this.redirected = false; }
  clone() { return new FakeResponse(this.body, { status: this.status }); }
}
const cache = { addAll: async () => {}, put: async () => {} };
const sandbox = {
  console, self,
  caches: { keys: async () => [], delete: async () => true, open: async () => cache, match: async () => null },
  fetch: async () => new FakeResponse('ok', { status: 200 }),
  Request: FakeRequest, Response: FakeResponse, URL,
};
vm.createContext(sandbox);
vm.runInContext(sw, sandbox);
if (!fetchHandler) throw new Error('fetch handler not registered');
const results = {};
for (const u of urls) {
  let responded = false;
  fetchHandler({
    request: new FakeRequest(u, { method: 'GET', mode: 'cors' }),
    respondWith() { responded = true; },
  });
  results[u] = responded;
}
process.stdout.write(JSON.stringify(results));
"""


def run_shell_cache_check(tmp_path: Path, urls: list[str]) -> dict:
    return _run_driver(
        tmp_path,
        _SW_DRIVER,
        ROOT / "static" / "sw.js",
        json.dumps(urls),
    )


_SEND_DRIVER = r"""
const vm = require('vm');
const fs = require('fs');
const fn = fs.readFileSync(process.argv[2], 'utf8');
const scenario = JSON.parse(process.argv[3]);
const storage = new Map(Object.entries(scenario.storage || {}));
const ctx = {
  window: {
    _voiceModeSummarySupported: scenario.supported,
    _voiceModeActive: () => !!scenario.active,
  },
  localStorage: {
    getItem: (k) => storage.has(k) ? storage.get(k) : null,
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: (k) => storage.delete(k),
  },
};
vm.createContext(ctx);
vm.runInContext(fn + '\nthis.__fn = _voiceSummarySendRequested;', ctx);
process.stdout.write(JSON.stringify({ result: ctx.__fn() }));
"""


def run_voice_summary_send(tmp_path: Path, function_source: str, scenario: dict) -> dict:
    fn = tmp_path / "summary_send_fn.js"
    fn.write_text(function_source, encoding="utf-8")
    return _run_driver(tmp_path, _SEND_DRIVER, fn, json.dumps(scenario))


_PREDICATE_DRIVER = r"""
const vm = require('vm');
const fs = require('fs');
const source = fs.readFileSync(process.argv[2], 'utf8');
const call = JSON.parse(process.argv[3]);
const ctx = {};
vm.createContext(ctx);
vm.runInContext(source + '\nthis.__fn = ' + call.name, ctx);
process.stdout.write(JSON.stringify({ result: ctx.__fn(call.arg) }));
"""


def run_extracted_predicate(tmp_path: Path, function_source: str, name: str, arg) -> bool:
    fn = tmp_path / "predicate_fn.js"
    fn.write_text(function_source, encoding="utf-8")
    out = _run_driver(tmp_path, _PREDICATE_DRIVER, fn, json.dumps({"name": name, "arg": arg}))
    return out["result"]
