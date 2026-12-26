"""The sidebar running/unread dot tooltip follows the interface language."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
I18N_JS = ROOT / "static" / "i18n.js"
SESSIONS_JS = ROOT / "static" / "sessions.js"
LOCALE_COUNT = 15

_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const [i18nPath, sessionsPath] = process.argv.slice(1);
const js = fs.readFileSync(sessionsPath, 'utf8');
const fn = js.match(/function _sessionStateTooltip\([\s\S]*?\n\}\n/);
if (!fn) throw new Error('_sessionStateTooltip not found');
const store = {};
const ctx = {
  localStorage: {getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = String(v); }, removeItem: k => { delete store[k]; }},
  navigator: {language: 'en-US', languages: ['en-US']},
  document: {documentElement: {setAttribute() {}, lang: ''}, querySelectorAll: () => [], addEventListener() {}},
  window: {addEventListener() {}},
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(i18nPath, 'utf8') + '\n' + fn[0] + `
this.__out = {};
for (const lang of Object.keys(LOCALES)) {
  setLocale(lang);
  __out[lang] = {
    running: _sessionStateTooltip({isStreaming: true, hasUnread: true}),
    unread: _sessionStateTooltip({hasUnread: true}),
    idle: _sessionStateTooltip({}),
  };
}`, ctx);
process.stdout.write(JSON.stringify(ctx.__out));
"""


def test_state_tooltip_keys_exist_in_every_locale():
    src = I18N_JS.read_text(encoding="utf-8")
    assert src.count("session_state_running_hint:") == LOCALE_COUNT
    assert src.count("session_state_unread_hint:") == LOCALE_COUNT


def test_state_tooltip_routes_through_t():
    js = SESSIONS_JS.read_text(encoding="utf-8")
    assert "hint('session_state_running_hint','Conversation is running')" in js
    assert "hint('session_state_unread_hint','Unread completion')" in js
    assert "if(isStreaming) return 'Conversation is running';" not in js
    assert "if(hasUnread) return 'Unread completion';" not in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_state_tooltip_is_localized_for_each_interface_language():
    out = json.loads(subprocess.check_output(
        ["node", "-e", _HARNESS, str(I18N_JS), str(SESSIONS_JS)],
        cwd=ROOT, text=True, timeout=60,
    ))
    assert len(out) == LOCALE_COUNT
    assert out["en"] == {"running": "Conversation is running", "unread": "Unread completion", "idle": ""}
    assert out["de"] == {"running": "Chat läuft", "unread": "Fertig, ungelesen", "idle": ""}
    for lang, tips in out.items():
        assert tips["idle"] == ""
        assert tips["running"] and tips["unread"] and tips["running"] != tips["unread"]
        if lang != "en":
            assert tips["running"] != out["en"]["running"], lang
            assert tips["unread"] != out["en"]["unread"], lang
