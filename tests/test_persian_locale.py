import pathlib
import json
import subprocess

ROOT = pathlib.Path(__file__).parent.parent.resolve()
I18N = ROOT / "static" / "i18n.js"

def test_fa_locale_structure_and_rtl():
    script = """
    const fs = require('fs');
    const vm = require('vm');
    const src = fs.readFileSync(process.argv[1], 'utf8');
    const storage = {};
    const classes = new Set();
    const ctx = {
      localStorage: {
        getItem: (k) => storage[k] || null,
        setItem: (k, v) => { storage[k] = String(v); },
      },
      document: {
        documentElement: {
          lang: '',
          classList: {
            add: (c) => classes.add(c),
            remove: (c) => classes.delete(c),
            contains: (c) => classes.has(c),
          },
          setAttribute: function(k, v) { this[k] = v; },
          removeAttribute: function(k) { delete this[k]; }
        },
        querySelectorAll: () => [],
      },
    };
    vm.createContext(ctx);
    vm.runInContext(src, ctx);
    const resolved = vm.runInContext("resolveLocale('fa')", ctx);
    const faBundle = vm.runInContext("LOCALES.fa", ctx);
    vm.runInContext("setLocale('fa')", ctx);
    const hasRtlClass = classes.has('chat-content-rtl');
    const lang = ctx.document.documentElement.lang;
    process.stdout.write(JSON.stringify({
      resolved,
      label: faBundle._label,
      hasRtlClass,
      lang,
      settings_tab_preferences: faBundle.settings_tab_preferences,
      settings_label_rtl: faBundle.settings_label_rtl,
      remote_image_open: faBundle.remote_image_open,
      project_picker_none: faBundle.project_picker_none,
      project_picker_new: faBundle.project_picker_new,
      session_new_tab_other_profile: faBundle.session_new_tab_other_profile,
      composer_placeholder: faBundle.composer_placeholder,
      tool_summary_shell_single: faBundle.tool_worklog_summary('shell', 'done', 1),
      tool_summary_shell_multi: faBundle.tool_worklog_summary('shell', 'done', 3),
      tool_summary_read_single: faBundle.tool_worklog_summary('read', 'done', 1),
      tool_summary_search_single: faBundle.tool_worklog_summary('search', 'done', 1),
      tool_action_label_shell: faBundle.tool_action_label('shell', 'done', 'ls', 'ls', false),
      processed_elapsed: faBundle.processed_elapsed('2s')
    }));
    """
    proc = subprocess.run(["node", "-e", script, str(I18N)], check=True, capture_output=True, text=True)
    res = json.loads(proc.stdout)
    assert res["resolved"] == "fa"
    assert res["label"] == "فارسی"
    assert res["hasRtlClass"] is True
    assert res["lang"] == "fa-IR"
    assert res["settings_tab_preferences"] == "ترجیحات"
    assert res["settings_label_rtl"] == "چیدمان راست‌به‌چپ چت"
    assert res["remote_image_open"] == "باز کردن تصویر"
    assert res["project_picker_none"] == "بدون پروژه"
    assert res["project_picker_new"] == "پروژه جدید..."
    assert res["session_new_tab_other_profile"] == "این نشست متعلق به نمایه دیگری است. در برگه فعلی بازش کنید."
    assert "پیام به {0}…" in res["composer_placeholder"]
    assert "اجرای یک دستور" in res["tool_summary_shell_single"]
    assert "اجرای 3 دستور" in res["tool_summary_shell_multi"]
    assert "خواندن یک فایل" in res["tool_summary_read_single"]
    assert "جستجو در فضای کاری" in res["tool_summary_search_single"]
    assert "اجرای ls" in res["tool_action_label_shell"]
    assert "پردازش‌شده 2s" in res["processed_elapsed"]


def test_sessions_source_placeholders_preserved():
    """Item 4 regression: sessions_source_webui and sessions_source_cli must contain {0} count placeholder."""
    script = """
    const fs = require('fs');
    const vm = require('vm');
    const src = fs.readFileSync(process.argv[1], 'utf8');
    const ctx = {
      localStorage: { getItem: () => null, setItem: () => {} },
      document: { documentElement: { lang: '' }, querySelectorAll: () => [] }
    };
    vm.createContext(ctx);
    vm.runInContext(src, ctx);
    const fa = vm.runInContext("LOCALES.fa", ctx);
    process.stdout.write(JSON.stringify({
      webui: fa.sessions_source_webui,
      cli: fa.sessions_source_cli
    }));
    """
    proc = subprocess.run(["node", "-e", script, str(I18N)], check=True, capture_output=True, text=True)
    res = json.loads(proc.stdout)
    assert "{0}" in res["webui"], f"Expected {0} placeholder in sessions_source_webui, got: {res['webui']}"
    assert "{0}" in res["cli"], f"Expected {0} placeholder in sessions_source_cli, got: {res['cli']}"


def test_opening_settings_preserves_persian_auto_rtl():
    """Item 5 regression: Opening settings panel must not revert automatic RTL for Persian users."""
    panels_src = (ROOT / "static" / "panels.js").read_text(encoding="utf-8")
    assert "const isFaLocale = currentLocale === 'fa';" in panels_src
    assert "let localRtlMode = localStorage.getItem('hermes-rtl-mode');" in panels_src
    assert "window._rtlMode = effectiveMode;" in panels_src
    assert "const isRtlActive = effectiveMode === 'on' ? true : (effectiveMode === 'off' ? false : isFaLocale);" in panels_src


def test_vazirmatn_font_license_exists():
    """Item 6: SIL Open Font License must accompany the Vazirmatn font files in static/fonts/."""
    ofl = ROOT / "static" / "fonts" / "OFL.txt"
    assert ofl.exists(), "static/fonts/OFL.txt is missing"
    content = ofl.read_text(encoding="utf-8")
    assert "Saber Rastikerdar" in content
    assert "SIL OPEN FONT LICENSE" in content


def test_fa_function_signatures_and_destructive_warnings():
    """Item 2: Ensure function signatures, named arguments, and safety warnings match en exactly."""
    script = """
    const fs = require('fs');
    const vm = require('vm');
    const src = fs.readFileSync(process.argv[1], 'utf8');
    const ctx = {
      localStorage: { getItem: () => null, setItem: () => {} },
      document: { documentElement: { lang: '' }, querySelectorAll: () => [] }
    };
    vm.createContext(ctx);
    vm.runInContext(src, ctx);
    const fa = vm.runInContext("LOCALES.fa", ctx);
    const t = vm.runInContext("t", ctx);
    vm.runInContext("_locale = LOCALES.fa", ctx);

    const ckpt = t('checkpoint_restore_confirm_message', 'test-snap');
    const untracked = t('session_worktree_remove_untracked_warning', 5);
    const ahead = t('session_worktree_remove_ahead_warning', 3);
    const paused = t('goal_paused', 'build app');
    const resumed = t('goal_resumed', 'build app');
    const achieved = t('goal_achieved', 'tests green');
    const goalSet = t('goal_set', 10, 'my goal');
    const dl = t('downloading', 'file.txt');
    const delConfirm = t('delete_confirm', 'item1');

    process.stdout.write(JSON.stringify({
      ckpt, untracked, ahead, paused, resumed, achieved, goalSet, dl, delConfirm
    }));
    """
    proc = subprocess.run(["node", "-e", script, str(I18N)], check=True, capture_output=True, text=True)
    res = json.loads(proc.stdout)
    assert "test-snap" in res["ckpt"], f"Checkpoint label missing: {res['ckpt']}"
    assert "رونویسی" in res["ckpt"] or "بازگردانده" in res["ckpt"]
    assert "5" in res["untracked"] and "ردیابی‌نشده" in res["untracked"]
    assert "3" in res["ahead"] and "ارسال‌نشده" in res["ahead"]
    assert "build app" in res["paused"]
    assert "build app" in res["resumed"]
    assert "tests green" in res["achieved"]
    assert "10" in res["goalSet"] and "my goal" in res["goalSet"]
    assert "file.txt" in res["dl"]
    assert "item1" in res["delConfirm"]


def test_rtl_state_transitions_default_and_explicit():
    """Item 1: End-to-end state transitions for automatic locale default vs explicit user override."""
    script = """
    const fs = require('fs');
    const vm = require('vm');
    const i18nSrc = fs.readFileSync(process.argv[1], 'utf8');

    function setup(storage = {}) {
      const classes = new Set();
      const doc = {
        documentElement: {
          lang: '',
          classList: {
            add: (c) => classes.add(c),
            remove: (c) => classes.delete(c),
            contains: (c) => classes.has(c),
            toggle: (c, force) => {
              if (force !== undefined) {
                if (force) classes.add(c);
                else classes.delete(c);
              } else {
                if (classes.has(c)) classes.delete(c);
                else classes.add(c);
              }
            }
          },
          setAttribute: () => {},
          removeAttribute: () => {}
        },
        querySelectorAll: () => []
      };
      const ctx = {
        localStorage: {
          getItem: (k) => storage[k] !== undefined ? storage[k] : null,
          setItem: (k, v) => { storage[k] = String(v); },
          removeItem: (k) => { delete storage[k]; }
        },
        document: doc,
        window: {}
      };
      ctx.window = ctx;
      vm.createContext(ctx);
      vm.runInContext(i18nSrc, ctx);
      return { ctx, storage, classes };
    }

    // 1. Initial en locale, no localStorage -> no RTL, no localStorage dirtying
    const s1 = setup();
    s1.ctx.setLocale('en');
    const enHasRtl = s1.classes.has('chat-content-rtl');
    const enStorageClean = s1.storage['hermes-rtl'] === undefined;

    // 2. Switch en -> fa without prior localStorage -> automatic RTL, storage remains clean
    s1.ctx.setLocale('fa');
    const faAutoRtl = s1.classes.has('chat-content-rtl');
    const faStorageClean = s1.storage['hermes-rtl'] === undefined;

    // 3. Explicit fa opt-out -> user unchecks RTL checkbox (stored 'off' in hermes-rtl-mode)
    s1.storage['hermes-rtl-mode'] = 'off';
    s1.ctx.setLocale('fa');
    const explicitFaOff = !s1.classes.has('chat-content-rtl');

    // 4. Explicit en opt-in -> user checks RTL in en (stored 'true' in legacy or 'on' in hermes-rtl-mode)
    const s2 = setup({ 'hermes-rtl': 'true' });
    s2.ctx.setLocale('en');
    const explicitEnOn = s2.classes.has('chat-content-rtl');

    process.stdout.write(JSON.stringify({
      enHasRtl,
      enStorageClean,
      faAutoRtl,
      faStorageClean,
      explicitFaOff,
      explicitEnOn
    }));
    """
    proc = subprocess.run(["node", "-e", script, str(I18N)], check=True, capture_output=True, text=True)
    res = json.loads(proc.stdout)
    assert res["enHasRtl"] is False
    assert res["enStorageClean"] is True
    assert res["faAutoRtl"] is True
    assert res["faStorageClean"] is True
    assert res["explicitFaOff"] is True
    assert res["explicitEnOn"] is True


def test_goal_status_argument_contracts_distinct_reason_and_budget():
    """Item 2: goal_status_paused and goal_status_done must accept 4 arguments and preserve budget."""
    script = """
    const fs = require('fs');
    const vm = require('vm');
    const src = fs.readFileSync(process.argv[1], 'utf8');
    const ctx = {
      localStorage: { getItem: () => null, setItem: () => {} },
      document: { documentElement: { lang: '' }, querySelectorAll: () => [] }
    };
    vm.createContext(ctx);
    vm.runInContext(src, ctx);
    const fa = vm.runInContext("LOCALES.fa", ctx);
    const t = vm.runInContext("t", ctx);
    vm.runInContext("_locale = LOCALES.fa", ctx);

    const pausedMsg = t('goal_status_paused', 3, 10, 'waiting on api', 'ship feature');
    const doneMsg = t('goal_status_done', 7, 20, 'refactor codebase');

    process.stdout.write(JSON.stringify({ pausedMsg, doneMsg }));
    """
    proc = subprocess.run(["node", "-e", script, str(I18N)], check=True, capture_output=True, text=True)
    res = json.loads(proc.stdout)
    assert "ship feature" in res["pausedMsg"], f"Goal lost in pausedMsg: {res['pausedMsg']}"
    assert "waiting on api" in res["pausedMsg"], f"Reason lost in pausedMsg: {res['pausedMsg']}"
    assert "3/10" in res["pausedMsg"], f"Budget lost in pausedMsg: {res['pausedMsg']}"
    assert "refactor codebase" in res["doneMsg"], f"Goal lost in doneMsg: {res['doneMsg']}"
    assert "7/20" in res["doneMsg"], f"Budget lost in doneMsg: {res['doneMsg']}"


def test_composed_hydration_language_payload_coherence():
    """Driven real production-seam test for RTL preference migration, storage errors, and full state matrix."""
    from api.config import load_settings, save_settings
    import tempfile
    import api.config as cfg

    # 1. Real Python config layer: isolated real settings save/load
    with tempfile.TemporaryDirectory() as tmpdir:
        settings_file = pathlib.Path(tmpdir) / "settings.json"
        orig_file = cfg.SETTINGS_FILE
        cfg.SETTINGS_FILE = settings_file
        try:
            # (a) Defaults
            defaults = load_settings()
            assert defaults["rtl_mode"] == "auto"
            assert defaults["rtl"] is False

            # (b) Roundtrip of explicit on / off
            save_settings({"rtl": True, "rtl_mode": "on"})
            loaded = load_settings()
            assert loaded["rtl"] is True
            assert loaded["rtl_mode"] == "on"

            save_settings({"rtl": False, "rtl_mode": "off"})
            loaded = load_settings()
            assert loaded["rtl"] is False
            assert loaded["rtl_mode"] == "off"

            # (c) Legacy server migration: stored rtl=True without mode becomes on
            with open(settings_file, "w", encoding="utf-8") as f:
                json.dump({"language": "en", "rtl": True}, f)
            loaded = load_settings()
            assert loaded["rtl_mode"] == "on"
            assert loaded["rtl"] is True

            # (d) Ambiguous legacy server False remains eligible for auto
            with open(settings_file, "w", encoding="utf-8") as f:
                json.dump({"language": "fa", "rtl": False}, f)
            loaded = load_settings()
            assert loaded["rtl_mode"] == "auto"
            assert loaded["rtl"] is False

            # (e) Boolean-only saves translate to rtl_mode when omitted (#7699)
            save_settings({"rtl": True})
            loaded = load_settings()
            assert loaded["rtl"] is True
            assert loaded["rtl_mode"] == "on"

            save_settings({"rtl": False})
            loaded = load_settings()
            assert loaded["rtl"] is False
            assert loaded["rtl_mode"] == "off"

            # (f) Explicit rtl_mode is preserved alongside boolean rtl
            save_settings({"rtl": False, "rtl_mode": "auto"})
            loaded = load_settings()
            assert loaded["rtl"] is False
            assert loaded["rtl_mode"] == "auto"

            # (g) rtl_mode: None with rtl: True is translated to on
            save_settings({"rtl": True, "rtl_mode": None})
            loaded = load_settings()
            assert loaded["rtl"] is True
            assert loaded["rtl_mode"] == "on"

            # (g2) Malformed rtl_mode (list or dict) does NOT raise TypeError and falls back safely
            # With rtl: True -> translates to on
            save_settings({"rtl": True, "rtl_mode": []})
            loaded = load_settings()
            assert loaded["rtl"] is True
            assert loaded["rtl_mode"] == "on"

            save_settings({"rtl": False, "rtl_mode": {}})
            loaded = load_settings()
            assert loaded["rtl"] is False
            assert loaded["rtl_mode"] == "off"

            # Without boolean rtl, malformed rtl_mode is safely ignored without crashing
            save_settings({"rtl_mode": ["invalid"]})
            loaded = load_settings()
            assert loaded["rtl_mode"] in ("auto", "off")

            save_settings({"rtl_mode": {"invalid": "value"}})
            loaded = load_settings()
            assert loaded["rtl_mode"] in ("auto", "off")

            # (h) _rtl_mode_synthesized does not reach disk and does not survive save/load
            save_settings({"rtl_mode": "on", "rtl": True})
            with open(settings_file, "r", encoding="utf-8") as f:
                disk_content = json.load(f)
            assert "_rtl_mode_synthesized" not in disk_content
            assert disk_content.get("rtl_mode") == "on"
            loaded = load_settings()
            assert "_rtl_mode_synthesized" not in loaded
            assert loaded["rtl_mode"] == "on"
        finally:
            cfg.SETTINGS_FILE = orig_file

    # 2. Real frontend JS layer: executed against panels.js and i18n.js
    node_test = """
    const fs = require('fs');
    const vm = require('vm');
    const panelsSrc = fs.readFileSync(process.argv[1], 'utf8');
    const i18nSrc = fs.readFileSync(process.argv[2], 'utf8');

    function setupEnvironment(initialStorage = {}, serverSettings = {}, opts = {}) {
      const storage = { ...initialStorage };
      const listeners = {};
      const elements = {};
      const classes = new Set();

      function makeElem(id = '') {
        return {
          id,
          type: id === 'settingsRtl' ? 'select' : '',
          parentElement: null,
          checked: false,
          value: '',
          innerHTML: '',
          dataset: {},
          style: {},
          classList: {
            add: (c) => classes.add(c),
            remove: (c) => classes.delete(c),
            contains: (c) => classes.has(c),
            toggle: (c, force) => {
              if (force !== undefined) {
                if (force) classes.add(c);
                else classes.delete(c);
              } else {
                if (classes.has(c)) classes.delete(c);
                else classes.add(c);
              }
            }
          },
          appendChild: function() {},
          insertBefore: function() {},
          setAttribute: function() {},
          removeAttribute: function() {},
          querySelector: function() { return null; },
          querySelectorAll: function() { return []; },
          addEventListener: function(evt, fn) {
            listeners[id + ':' + evt] = fn;
          }
        };
      }

      const doc = {
        documentElement: {
          lang: '',
          dataset: {},
          classList: {
            add: (c) => classes.add(c),
            remove: (c) => classes.delete(c),
            contains: (c) => classes.has(c),
            toggle: (c, force) => {
              if (force !== undefined) {
                if (force) classes.add(c);
                else classes.delete(c);
              } else {
                if (classes.has(c)) classes.delete(c);
                else classes.add(c);
              }
            }
          },
          setAttribute: function() {},
          removeAttribute: function() {}
        },
        getElementById: (id) => elements[id] || (elements[id] = makeElem(id)),
        addEventListener: () => {},
        removeEventListener: () => {},
        querySelector: () => null,
        querySelectorAll: () => [],
        createElement: (tag) => makeElem(tag)
      };

      let storageThrows = opts.storageThrows || false;
      const ls = {
        getItem: (k) => storage[k] !== undefined ? storage[k] : null,
        setItem: (k, v) => {
          if (storageThrows) throw new Error('QuotaExceededError');
          storage[k] = String(v);
        },
        removeItem: (k) => {
          if (storageThrows) throw new Error('QuotaExceededError');
          delete storage[k];
        }
      };

      let lastSavedPayload = null;
      const win = {
        document: doc,
        window: null,
        addEventListener: () => {},
        removeEventListener: () => {},
        localStorage: ls,
        sessionStorage: ls,
        setInterval: () => 1,
        clearInterval: () => {},
        setTimeout: (fn) => { if (typeof fn === 'function') fn(); return 1; },
        clearTimeout: () => {},
        console: console,
        navigator: { userAgent: 'test' },
        location: { pathname: '/', search: '' },
        S: { session: null, messages: [] },
        $: (id) => {
          if (id === 'settingsModel') return null;
          return elements[id] || (elements[id] = makeElem(id));
        },
        t: (k) => k,
        esc: (s) => s,
        showToast: () => {},
        checkWebUIVersionSkew: () => {},
        _normalizeQuotaChipWindow: (v) => v || 'auto',
        setScreenReaderMode: () => {},
        api: async (url, fetchOpts) => {
          if (url === '/api/settings') {
            if (fetchOpts && fetchOpts.method === 'POST') {
              const body = JSON.parse(fetchOpts.body);
              lastSavedPayload = body;
              return { ...serverSettings, ...body };
            }
            return { ...serverSettings };
          }
          return {};
        }
      };
      win.window = win;
      doc.defaultView = win;

      vm.createContext(win);
      vm.runInContext(i18nSrc, win);
      vm.runInContext(panelsSrc, win);

      return {
        win,
        storage,
        classes,
        elements,
        listeners,
        setStorageThrows: (val) => { storageThrows = val; },
        getLastSavedPayload: () => lastSavedPayload
      };
    }

    (async () => {
      // 1. Legacy local hermes-rtl='false' + language fa, no stored mode -> ambiguous legacy false does NOT turn off auto RTL
      const env1 = setupEnvironment({ 'hermes-rtl': 'false' }, { rtl_mode: 'auto', rtl: false, language: 'fa' });
      await env1.win.loadSettingsPanel();
      const legacyLocalOffKeepsAutoOn = env1.classes.has('chat-content-rtl') && (env1.elements['settingsRtl'].value === 'auto' || env1.elements['settingsRtl'].checked);
      const p1 = env1.win._preferencesPayloadFromUi();
      const legacyLocalOffPayload = p1.rtl === true && p1.rtl_mode === 'auto';

      // 2. Legacy local hermes-rtl='true' + language en -> RTL turns ON
      const env2 = setupEnvironment({ 'hermes-rtl': 'true' }, { language: 'en' });
      await env2.win.loadSettingsPanel();
      const legacyLocalOnTurnsOn = env2.classes.has('chat-content-rtl') && (env2.elements['settingsRtl'].value === 'on' || env2.elements['settingsRtl'].checked);
      const p2 = env2.win._preferencesPayloadFromUi();
      const legacyLocalOnPayload = p2.rtl === true && p2.rtl_mode === 'on';

      // 3. Server {language:'en', rtl:true}, no mode, fresh browser -> Settings shows ON, persists rtl:true, rtl_mode:'on'
      const env3 = setupEnvironment({}, { rtl: true, language: 'en' });
      await env3.win.loadSettingsPanel();
      const legacyServerOnShowsOn = env3.classes.has('chat-content-rtl') && (env3.elements['settingsRtl'].value === 'on' || env3.elements['settingsRtl'].checked);
      const p3 = env3.win._preferencesPayloadFromUi();
      const legacyServerOnPayload = p3.rtl === true && p3.rtl_mode === 'on';
      await env3.win.saveSettings();
      const legacyServerOnSaved = env3.getLastSavedPayload().rtl === true && env3.getLastSavedPayload().rtl_mode === 'on';

      // 4. Storage throws on manual off (fa) -> explicit saveSettings preserves live intent OFF
      const env4 = setupEnvironment({}, { rtl_mode: 'auto', rtl: false, language: 'fa' });
      await env4.win.loadSettingsPanel();
      env4.setStorageThrows(true);
      env4.elements['settingsRtl'].value = 'off';
      env4.elements['settingsRtl'].checked = false;
      env4.listeners['settingsRtl:change']();
      await env4.win.saveSettings();
      const storageThrowsManualOffStaysOff = !env4.classes.has('chat-content-rtl') && env4.elements['settingsRtl'].value === 'off';

      // 5. Storage throws on manual on (en) -> explicit saveSettings preserves live intent ON
      const env5 = setupEnvironment({}, { rtl_mode: 'auto', rtl: false, language: 'en' });
      await env5.win.loadSettingsPanel();
      env5.setStorageThrows(true);
      env5.elements['settingsRtl'].value = 'on';
      env5.elements['settingsRtl'].checked = true;
      env5.listeners['settingsRtl:change']();
      await env5.win.saveSettings();
      const storageThrowsManualOnStaysOn = env5.classes.has('chat-content-rtl') && env5.elements['settingsRtl'].value === 'on';

      // 6. Default auto: fresh fa -> Settings shows ON/auto, payload retains auto -> change to en live -> ends OFF
      const env6 = setupEnvironment({}, { rtl_mode: 'auto', rtl: false, language: 'fa' });
      await env6.win.loadSettingsPanel();
      const autoFaShowsOn = env6.classes.has('chat-content-rtl') && (env6.elements['settingsRtl'].value === 'auto' || env6.elements['settingsRtl'].checked);
      const p6 = env6.win._preferencesPayloadFromUi();
      const autoRetainedInPayload = p6.rtl_mode === 'auto';
      env6.elements['settingsLanguage'].value = 'en';
      env6.listeners['settingsLanguage:change'].call(env6.elements['settingsLanguage']);
      const autoSwitchToEnEndsOff = !env6.classes.has('chat-content-rtl') && env6.elements['settingsRtl'].value === 'auto';

      // 7. Fresh-browser manual on/off persisted
      const env7 = setupEnvironment({}, { rtl_mode: 'on', rtl: true, language: 'en' });
      await env7.win.loadSettingsPanel();
      const freshManualOn = env7.classes.has('chat-content-rtl') && (env7.elements['settingsRtl'].value === 'on' || env7.elements['settingsRtl'].checked);

      const env7b = setupEnvironment({}, { rtl_mode: 'off', rtl: false, language: 'fa' });
      await env7b.win.loadSettingsPanel();
      const freshManualOff = !env7b.classes.has('chat-content-rtl') && (env7b.elements['settingsRtl'].value === 'off' || !env7b.elements['settingsRtl'].checked);

      // 8. Server mode outranks local storage:
      // Server on outranks local off
      const env8a = setupEnvironment({ 'hermes-rtl-mode': 'off' }, { rtl_mode: 'on', rtl: true, language: 'fa' });
      await env8a.win.loadSettingsPanel();
      const serverOnWinsLocalOff = env8a.classes.has('chat-content-rtl') && (env8a.elements['settingsRtl'].value === 'on' || env8a.elements['settingsRtl'].checked);

      // Server off outranks local on
      const env8b = setupEnvironment({ 'hermes-rtl-mode': 'on' }, { rtl_mode: 'off', rtl: false, language: 'en' });
      await env8b.win.loadSettingsPanel();
      const serverOffWinsLocalOn = !env8b.classes.has('chat-content-rtl') && (env8b.elements['settingsRtl'].value === 'off' || !env8b.elements['settingsRtl'].checked);

      // Server auto outranks local off for fa (auto means RTL for fa)
      const env8c = setupEnvironment({ 'hermes-rtl-mode': 'off' }, { rtl_mode: 'auto', rtl: false, language: 'fa' });
      await env8c.win.loadSettingsPanel();
      const serverAutoWinsLocalOffForFa = env8c.classes.has('chat-content-rtl') && (env8c.elements['settingsRtl'].value === 'auto' || env8c.elements['settingsRtl'].checked);

      // 9. Both save paths (saveSettings & autosave) persist correct values
      const env9 = setupEnvironment({}, { rtl_mode: 'auto', rtl: false, language: 'fa' });
      await env9.win.loadSettingsPanel();
      await env9.win.saveSettings();
      const explicitSavePersisted = env9.getLastSavedPayload().rtl_mode === 'auto';

      env9.elements['settingsRtl'].value = 'off';
      env9.elements['settingsRtl'].checked = false;
      env9.listeners['settingsRtl:change']();
      await env9.win._autosavePreferencesSettings(env9.win._preferencesPayloadFromUi());
      const autosavePersisted = env9.getLastSavedPayload().rtl_mode === 'off' && env9.getLastSavedPayload().rtl === false;

      // 10. fa -> en after reload
      const env10 = setupEnvironment({ 'hermes-lang': 'fa' }, { rtl_mode: 'auto', rtl: false, language: 'fa' });
      env10.win.loadLocale();
      const bootFaRtl = env10.classes.has('chat-content-rtl');
      await env10.win.loadSettingsPanel();
      env10.elements['settingsLanguage'].value = 'en';
      env10.listeners['settingsLanguage:change'].call(env10.elements['settingsLanguage']);
      const afterReloadSwitchEnRtlOff = !env10.classes.has('chat-content-rtl');

      process.stdout.write(JSON.stringify({
        legacyLocalOffKeepsAutoOn, legacyLocalOffPayload,
        legacyLocalOnTurnsOn, legacyLocalOnPayload,
        legacyServerOnShowsOn, legacyServerOnPayload, legacyServerOnSaved,
        storageThrowsManualOffStaysOff,
        storageThrowsManualOnStaysOn,
        autoFaShowsOn, autoRetainedInPayload, autoSwitchToEnEndsOff,
        freshManualOn, freshManualOff,
        serverOnWinsLocalOff, serverOffWinsLocalOn, serverAutoWinsLocalOffForFa,
        explicitSavePersisted, autosavePersisted,
        bootFaRtl, afterReloadSwitchEnRtlOff
      }));
    })();
    """
    proc = subprocess.run(["node", "-e", node_test, str(ROOT / "static" / "panels.js"), str(I18N)], check=True, capture_output=True, text=True)
    res = json.loads(proc.stdout)
    for k, v in res.items():
        assert v is True, f"Assertion failed for {k}"

    # 3. Test rendered shell bootstrap injection through real handle_get handler
    from api.routes import _INDEX_SHELL_CACHE, handle_get
    from urllib.parse import urlparse
    import tempfile

    class _MockHttpHandler:
        def __init__(self):
            self.status = None
            self.headers = {}
            self.body = bytearray()
            self.wfile = self

        def send_response(self, status):
            self.status = status

        def send_header(self, name, value):
            self.headers[name] = value

        def end_headers(self):
            pass

        def write(self, data):
            self.body.extend(data)

    def _get_rendered_html():
        _INDEX_SHELL_CACHE.clear()
        handler = _MockHttpHandler()
        handle_get(handler, urlparse("http://127.0.0.1:8787/"))
        assert handler.status == 200
        return handler.body.decode("utf-8")

    with tempfile.TemporaryDirectory() as tmpdir:
        fake_settings = pathlib.Path(tmpdir) / "settings.json"
        orig = cfg.SETTINGS_FILE
        cfg.SETTINGS_FILE = fake_settings
        try:
            # Server off with empty cache paints LTR
            save_settings({"rtl_mode": "off", "rtl": False})
            _boot_cfg = load_settings()
            assert not _boot_cfg.get("_rtl_mode_synthesized")
            assert _boot_cfg.get("rtl_mode") == "off"
            html = _get_rendered_html()
            assert 'var bootMode = "off";' in html
            assert "bootMode === 'off'" not in html

            # Verify crafted rtl_mode in settings.json does NOT interpolate raw script tag
            with open(fake_settings, "w", encoding="utf-8") as f:
                json.dump({"rtl_mode": "</script><script>window.__injected=1</script>"}, f)
            html2 = _get_rendered_html()
            assert "</script>" not in html2.split('var bootMode = ')[1].split(';')[0]
            assert "null" in html2.split('var bootMode = ')[1].split(';')[0]

            # Verify unrelated save (e.g. theme) does NOT write synthesized rtl_mode to disk
            with open(fake_settings, "w", encoding="utf-8") as f:
                json.dump({"language": "en", "rtl": False, "theme": "dark"}, f)
            save_settings({"theme": "light"})
            with open(fake_settings, "r", encoding="utf-8") as f:
                disk_unrelated = json.load(f)
            assert "rtl_mode" not in disk_unrelated
            assert disk_unrelated.get("theme") == "light"

            # 4. End-to-end handoff: inline bootstrap runs BEFORE eager i18n module
            # Must maintain correct direction across all intermediate and final states
            # Uses the exact script extracted from index.html without manual _serverRtlMode seeding
            handoff_script = """
            const fs = require('fs');
            const vm = require('vm');
            const i18nSrc = fs.readFileSync(process.argv[1], 'utf8');
            const indexHtml = fs.readFileSync(process.argv[2], 'utf8');
            const startMarker = '// Salvaged from PR #1721';
            const endMarker = '</script>';
            const startIdx = indexHtml.indexOf(startMarker);
            const endIdx = indexHtml.indexOf(endMarker, startIdx);
            const inlineScriptTpl = (startIdx !== -1 && endIdx !== -1)
              ? indexHtml.slice(startIdx, endIdx)
              : '';

            function runHandoffTest(serverBootMode, initialStorage = {}, locale = 'fa') {
              const storage = { 'hermes-lang': locale, ...initialStorage };
              const classes = new Set();
              const doc = {
                documentElement: {
                  lang: '',
                  classList: {
                    add: (c) => classes.add(c),
                    remove: (c) => classes.delete(c),
                    contains: (c) => classes.has(c)
                  },
                  setAttribute: () => {},
                  removeAttribute: () => {}
                },
                querySelectorAll: () => []
              };
              const win = {
                document: doc,
                window: null,
                localStorage: {
                  getItem: (k) => storage[k] !== undefined ? storage[k] : null,
                  setItem: (k, v) => { storage[k] = String(v); },
                  removeItem: (k) => { delete storage[k]; }
                }
              };
              win.window = win;
              doc.defaultView = win;
              vm.createContext(win);

              // Step A: Run actual rendered inline bootstrap from index.html with bootMode interpolated
              const interpolatedScript = inlineScriptTpl.replace('__BOOT_RTL_MODE_VALUE__', JSON.stringify(serverBootMode));
              vm.runInContext(interpolatedScript, win);
              const stepAHasRtl = classes.has('chat-content-rtl');

              // Step B: Eager load i18n.js (which invokes loadLocale() immediately at import)
              vm.runInContext(i18nSrc, win);
              const stepBHasRtl = classes.has('chat-content-rtl');

              return { stepAHasRtl, stepBHasRtl };
            }

            // 1. Persian, persisted off, empty cache -> LTR at step A and LTR at step B
            const c1 = runHandoffTest('off', {}, 'fa');
            const case1Ok = !c1.stepAHasRtl && !c1.stepBHasRtl;

            // 2. Persian, persisted off, cached on -> LTR at step A and LTR at step B
            const c2 = runHandoffTest('off', { 'hermes-rtl-mode': 'on' }, 'fa');
            const case2Ok = !c2.stepAHasRtl && !c2.stepBHasRtl;

            // 3. English, persisted on, cached off -> RTL at step A and RTL at step B
            const c3 = runHandoffTest('on', { 'hermes-rtl-mode': 'off' }, 'en');
            const case3Ok = c3.stepAHasRtl && c3.stepBHasRtl;

            // 4. Persian, persisted auto, cached off -> RTL at step A and RTL at step B
            const c4 = runHandoffTest('auto', { 'hermes-rtl-mode': 'off' }, 'fa');
            const case4Ok = c4.stepAHasRtl && c4.stepBHasRtl;

            // 5. English, persisted auto, cached on -> LTR at step A and LTR at step B
            const c5 = runHandoffTest('auto', { 'hermes-rtl-mode': 'on' }, 'en');
            const case5Ok = !c5.stepAHasRtl && !c5.stepBHasRtl;

            process.stdout.write(JSON.stringify({
              case1Ok, case2Ok, case3Ok, case4Ok, case5Ok
            }));
            """
            proc = subprocess.run(["node", "-e", handoff_script, str(I18N), str(ROOT / "static" / "index.html")], check=True, capture_output=True, text=True)
            handoff_res = json.loads(proc.stdout)
            for k, v in handoff_res.items():
                assert v is True, f"Handoff assertion failed for {k}"
        finally:
            cfg.SETTINGS_FILE = orig


def test_persian_tool_detail_lead_labels():
    """Verify Shell/Target/Input tool detail lead labels are localized in Persian (#7699)."""
    ui_js = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
    assert "t('tool_detail_shell')" in ui_js
    assert "t('tool_detail_target')" in ui_js
    assert "t('tool_detail_input')" in ui_js

    i18n_js = I18N.read_text(encoding="utf-8")
    assert "tool_detail_shell: 'شل'," in i18n_js
    assert "tool_detail_target: 'هدف'," in i18n_js
    assert "tool_detail_input: 'ورودی'," in i18n_js
