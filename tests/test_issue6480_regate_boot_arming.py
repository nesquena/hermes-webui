"""Re-gate of the update-banner scheduler boot arming (PR #6480).

The maintainer's re-review at ``4cc447d46`` reports one blocker plus two
companion hardenings in ``static/boot.js``:

1. the boot arming call runs ``_setUpdateCheckEnabled(true)`` unconditionally,
   so a saved ``check_for_updates: false`` (or the settings-fetch fallback that
   starts from ``false``) is flipped back to ``true`` right after boot and the
   next tab focus issues an unwanted ``POST /api/updates/check``;
2. an automatic check already in flight when the user turns the option off can
   still render the banner, because disabling does not move the shared
   generation the ``.then`` handler compares and the handler never re-reads the
   saving;
3. a server ``{disabled: true}`` reply only latches a private flag, leaving the
   ``visibilitychange`` listener and the 30-minute interval attached.

This module drives the REAL ``_checkUpdates`` arrow, the REAL enable/disable
interface and the REAL boot trigger block, extracted from ``static/boot.js``
and evaluated in a node harness with a controllable ``api()`` mock.

Coverage (each defect has its own positive control, so "refuses everything" and
"refuses the case" stay distinguishable):

- boot with the preference off issues no request, not even from a later
  lifecycle callback, and an explicit enable still arms it;
- boot with the preference on still issues exactly one request (control);
- a reply that lands after the user disabled the scheduler renders nothing
  (control: the same reply without the disable renders the banner);
- a ``disabled`` reply detaches the listener and clears the interval
  (control: an ordinary reply keeps both).
"""

import json
import os
import pathlib
import shutil
import subprocess
import textwrap

import pytest

REPO = pathlib.Path(__file__).parent.parent
BOOT_JS = REPO / "static" / "boot.js"
NODE = shutil.which("node")
requires_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")

_DRIVER = textwrap.dedent(
    r"""
    const fs = require('fs');
    const bootSrc = fs.readFileSync(process.argv[1], 'utf8');
    const action = process.argv[2] || 'boot-disabled';

    function extractBalanced(src, braceIdx) {
      let depth = 0, inString = null, escaped = false, inLineComment = false, inBlockComment = false;
      for (let i = braceIdx; i < src.length; i++) {
        const ch = src[i], nxt = src[i + 1] || '';
        if (inLineComment) { if (ch === '\n') inLineComment = false; continue; }
        if (inBlockComment) { if (ch === '*' && nxt === '/') inBlockComment = false; continue; }
        if (inString) {
          if (escaped) escaped = false;
          else if (ch === '\\') escaped = true;
          else if (ch === inString) inString = null;
          continue;
        }
        if (ch === '/' && nxt === '/') { inLineComment = true; continue; }
        if (ch === '/' && nxt === '*') { inBlockComment = true; continue; }
        if (ch === "'" || ch === '"' || ch === '`') { inString = ch; continue; }
        if (ch === '{') depth += 1;
        if (ch === '}') { depth -= 1; if (depth === 0) return i + 1; }
      }
      throw new Error('could not extract balanced block');
    }

    function extractArrowFn(src, name) {
      const marker = `const ${name}=`;
      const start = src.indexOf(marker);
      if (start < 0) throw new Error(`${name} not found in boot.js`);
      const arrowStart = start + marker.length;
      const brace = src.indexOf('{', arrowStart);
      if (brace < 0) throw new Error(`${name} body not found`);
      const end = extractBalanced(src, brace);
      return src.slice(arrowStart, end);
    }

    function extractDecl(src, name) {
      const marker = `const ${name}=`;
      const start = src.indexOf(marker);
      if (start < 0) throw new Error(`${name} not found`);
      const arrowStart = start + marker.length;
      const brace = src.indexOf('{', arrowStart);
      if (brace < 0) throw new Error(`${name} body not found`);
      const end = extractBalanced(src, brace);
      return src.slice(arrowStart, end);
    }

    function extractBlock(src, marker) {
      const start = src.indexOf(marker);
      if (start < 0) throw new Error(`block '${marker}' not found`);
      const brace = src.indexOf('{', start);
      if (brace < 0) throw new Error(`block '${marker}' has no brace`);
      let end = extractBalanced(src, brace);
      const rest = src.slice(end);
      const elseMatch = rest.match(/^\s*else\s*\{/);
      if (elseMatch) {
        const elseBrace = end + elseMatch[0].lastIndexOf('{');
        end = extractBalanced(src, elseBrace);
      }
      return src.slice(start, end);
    }

    function extractConstLine(src, name) {
      const marker = `const ${name}=`;
      const start = src.indexOf(marker);
      if (start < 0) throw new Error(`${name} not found`);
      const semi = src.indexOf(';', start);
      return src.slice(start + marker.length, semi);
    }

    const result = {
      calls: [], postCalls: 0, bannerCalls: 0,
      listeners: 0, intervals: [], clearedIntervals: [],
      interfacePresent: false, latched: null, threw: null,
    };

    global.window = global;
    const store = {};
    global.sessionStorage = {
      getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); },
      removeItem: (k) => { delete store[k]; },
    };
    global.location = { search: '' };

    const handlers = {};
    const pending = [];
    global.api = (url, opts = {}) => {
      const method = (opts.method || 'GET').toUpperCase();
      result.calls.push({ url: String(url), method, timeoutMs: opts.timeoutMs, timeoutToast: opts.timeoutToast });
      if (method === 'POST') {
        result.postCalls += 1;
        return new Promise((resolve) => { pending.push({ resolve, url: String(url) }); });
      }
      return Promise.resolve({});
    };
    global._showUpdateBanner = () => { result.bannerCalls += 1; };
    global.document = {
      visibilityState: 'visible',
      addEventListener: (ev, fn) => { (handlers[ev] = handlers[ev] || []).push(fn); result.listeners = (handlers['visibilitychange'] || []).length; },
      removeEventListener: (ev, fn) => {
        const list = handlers[ev] || [];
        const i = list.indexOf(fn);
        if (i >= 0) list.splice(i, 1);
        result.listeners = (handlers['visibilitychange'] || []).length;
      },
    };
    const createdIntervals = [];
    let nextIntervalId = 40;
    global.setInterval = (fn, ms) => {
      result.intervals.push(ms);
      const id = nextIntervalId++;
      createdIntervals.push({ id, fn });
      return id;
    };
    global.clearInterval = (id) => { result.clearedIntervals.push(id); };

    let _bootSettings = { check_for_updates: true };
    let _updateCheckInFlight = null;
    let _updateCheckTimer = null;

    const flush = () => new Promise((r) => setTimeout(r, 0));
    const visibilityHandlers = () => (handlers['visibilitychange'] || []).slice();
    const fireVisibility = () => visibilityHandlers().forEach((fn) => { try { fn(); } catch (e) {} });

    let _checkUpdates = null;
    let _testUpdates = null;
    let _setUpdateCheckEnabled = () => {};

    function loadBoot() {
      const checkUpdatesSrc = extractArrowFn(bootSrc, '_checkUpdates');
      const testUpdatesRhs = extractConstLine(bootSrc, '_testUpdates');
      const bootBlock = extractBlock(bootSrc, 'if(_testUpdates){');
      let ifaceOk = false;
      try {
        const ifaceSrc = extractDecl(bootSrc, '_setUpdateCheckEnabled');
        _setUpdateCheckEnabled = eval('(' + ifaceSrc + ')');
        ifaceOk = typeof _setUpdateCheckEnabled === 'function'
          && typeof window._setUpdateCheckEnabled === 'function';
      } catch (e) {
        ifaceOk = false;
      }
      _checkUpdates = eval('(' + checkUpdatesSrc + ')');
      _testUpdates = eval(testUpdatesRhs);
      result.interfacePresent = ifaceOk;
      return { _checkUpdates, _testUpdates, bootBlock, _setUpdateCheckEnabled };
    }

    (async () => {
      if (action === 'boot-disabled') {
        _bootSettings = { check_for_updates: false };
        const b = loadBoot();
        eval(b.bootBlock);
        await flush();
        result.postsAfterBoot = result.postCalls;
        result.latched = _bootSettings.check_for_updates === false;
        result.listenersAfterBoot = result.listeners;
        result.intervalsAfterBoot = result.intervals.length;
        fireVisibility();
        await flush();
        result.postsAfterVisibility = result.postCalls;
        // The interface must still be published: turning it on by hand works.
        b._setUpdateCheckEnabled(true);
        result.listenersAfterEnable = result.listeners;
        fireVisibility();
        await flush();
        result.postsAfterExplicitEnable = result.postCalls;
      } else if (action === 'boot-enabled') {
        _bootSettings = { check_for_updates: true };
        const b = loadBoot();
        eval(b.bootBlock);
        await flush();
        result.postsAfterBoot = result.postCalls;
        result.listenersAfterBoot = result.listeners;
        result.intervalsAfterBoot = result.intervals.length;
        if (pending.length) pending[0].resolve({ webui: { behind: 0 }, agent: { behind: 0 } });
        await flush();
        fireVisibility();
        await flush();
        result.postsAfterVisibility = result.postCalls;
      } else if (action === 'inflight-disable') {
        _bootSettings = { check_for_updates: true };
        const b = loadBoot();
        eval(b.bootBlock);
        await flush();
        b._setUpdateCheckEnabled(false);
        result.latched = _bootSettings.check_for_updates === false;
        if (pending.length) pending[0].resolve({ webui: { behind: 1 }, agent: { behind: 0 } });
        await flush();
        result.banner = result.bannerCalls;
        fireVisibility();
        await flush();
        result.postsAfterReply = result.postCalls;
      } else if (action === 'inflight-no-disable') {
        _bootSettings = { check_for_updates: true };
        const b = loadBoot();
        eval(b.bootBlock);
        await flush();
        if (pending.length) pending[0].resolve({ webui: { behind: 1 }, agent: { behind: 0 } });
        await flush();
        result.banner = result.bannerCalls;
      } else if (action === 'server-disabled') {
        _bootSettings = { check_for_updates: true };
        const b = loadBoot();
        eval(b.bootBlock);
        await flush();
        const createdBefore = createdIntervals.slice();
        if (pending.length) pending[0].resolve({ disabled: true, webui: { behind: 0 }, agent: { behind: 0 } });
        await flush();
        result.latched = _bootSettings.check_for_updates === false;
        result.listenersAfterReply = result.listeners;
        result.intervalsCreated = createdBefore.map((e) => e.id);
        result.clearedIntervals = result.clearedIntervals.slice();
        fireVisibility();
        await flush();
        result.postsAfterReply = result.postCalls;
      } else if (action === 'server-ok') {
        _bootSettings = { check_for_updates: true };
        const b = loadBoot();
        eval(b.bootBlock);
        await flush();
        if (pending.length) pending[0].resolve({ webui: { behind: 0 }, agent: { behind: 0 } });
        await flush();
        result.latched = _bootSettings.check_for_updates === false;
        result.listenersAfterReply = result.listeners;
        result.intervalsCreated = createdIntervals.map((e) => e.id);
        result.clearedIntervals = result.clearedIntervals.slice();
        fireVisibility();
        await flush();
        result.postsAfterReply = result.postCalls;
      } else {
        throw new Error('unknown action ' + action);
      }
      console.log(JSON.stringify(result));
    })().catch((e) => { console.error(String((e && e.stack) || e)); process.exit(1); });
    """
)


def _run(action):
    proc = subprocess.run(
        [NODE, "-e", _DRIVER, str(BOOT_JS), action],
        capture_output=True,
        text=True,
        timeout=120,
        env=dict(os.environ),
    )
    assert proc.returncode == 0, (
        f"node driver failed for action {action!r}:\n{proc.stdout}\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


@requires_node
class TestBootDoesNotFlipTheSavedPreference:
    """A saved ``check_for_updates: false`` must survive boot."""

    def test_boot_with_the_preference_off_arms_nothing(self):
        r = _run("boot-disabled")
        assert r["interfacePresent"] is True, (
            "boot.js must expose the scheduler enable/disable interface on window"
        )
        assert r["postsAfterBoot"] == 0, (
            "booting with check_for_updates:false must not issue a check; got %r POSTs"
            % (r["postsAfterBoot"],)
        )
        assert r["latched"] is True, (
            "boot must not rewrite the saved check_for_updates:false preference"
        )
        assert r["postsAfterVisibility"] == 0, (
            "a disabled scheduler must issue no request from a later lifecycle "
            "callback either; got %r POSTs" % (r["postsAfterVisibility"],)
        )
        assert r["intervalsAfterBoot"] == 0, (
            "a disabled scheduler must not leave a 30-minute interval armed"
        )
        assert r["listenersAfterEnable"] >= 1, (
            "an explicit enable must still attach the visibility callback"
        )
        assert r["postsAfterExplicitEnable"] == 1, (
            "an explicit enable must resume the checks on the next lifecycle "
            "callback; got %r POSTs" % (r["postsAfterExplicitEnable"],)
        )

    def test_control_boot_with_the_preference_on_still_checks_once(self):
        r = _run("boot-enabled")
        assert r["postsAfterBoot"] == 1, (
            "an enabled boot must still run exactly one check; got %r"
            % (r["postsAfterBoot"],)
        )
        assert r["postsAfterVisibility"] == 2, (
            "an enabled boot must keep the lifecycle trigger armed; got %r POSTs"
            % (r["postsAfterVisibility"],)
        )


@requires_node
class TestInFlightReplyRacingDisable:
    """A reply that lands after the user disabled checks must render nothing."""

    def test_reply_after_disable_renders_no_banner(self):
        r = _run("inflight-disable")
        assert r["latched"] is True, "disabling must latch the scheduler off"
        assert r["banner"] == 0, (
            "an automatic reply that lands after the user turned checks off must "
            "not render the update banner"
        )
        assert r["postsAfterReply"] == 1, (
            "no further request may fire while the scheduler is off; got %r"
            % (r["postsAfterReply"],)
        )

    def test_control_the_same_reply_without_the_disable_renders_the_banner(self):
        r = _run("inflight-no-disable")
        assert r["banner"] == 1, (
            "control: without the disable the same reply must render the banner"
        )


@requires_node
class TestServerDisabledTearsDownTriggers:
    """A ``{disabled: true}`` reply must detach listener and interval."""

    def test_server_disabled_reply_detaches_the_triggers(self):
        r = _run("server-disabled")
        assert r["latched"] is True, (
            "a server-disabled reply must still mark the scheduler off"
        )
        assert r["listenersAfterReply"] == 0, (
            "a server-disabled reply must remove the visibilitychange listener; "
            "%r still attached" % (r["listenersAfterReply"],)
        )
        assert r["intervalsCreated"], "the boot trigger block must have armed a timer"
        assert set(r["clearedIntervals"]) >= set(r["intervalsCreated"]), (
            "a server-disabled reply must clear the 30-minute interval; created %r, "
            "cleared %r" % (r["intervalsCreated"], r["clearedIntervals"])
        )
        assert r["postsAfterReply"] == 1, (
            "a latched scheduler must issue no further requests; got %r"
            % (r["postsAfterReply"],)
        )

    def test_control_ordinary_reply_keeps_the_triggers(self):
        r = _run("server-ok")
        assert r["latched"] is False, "an ordinary reply must not latch the scheduler off"
        assert r["listenersAfterReply"] == 1, (
            "control: an ordinary reply must keep the visibilitychange listener"
        )
        assert r["clearedIntervals"] == [], (
            "control: an ordinary reply must not clear the interval; cleared %r"
            % (r["clearedIntervals"],)
        )
        assert r["postsAfterReply"] == 2, (
            "control: polling must keep working; got %r POSTs" % (r["postsAfterReply"],)
        )
