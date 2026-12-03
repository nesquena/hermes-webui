"""UI slice for the #6660 Matrix setup salvage (System pane block under Gateway Status).

Static-source checks, plus the real Matrix block from panels.js run in Node against a
small fake DOM. The live drive and screenshots happen separately.
"""
from __future__ import annotations

import functools
import json
import pathlib
import re
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
NODE = shutil.which("node")
INDEX_HTML = (REPO / "static" / "index.html").read_text(encoding="utf-8")
PANELS_JS = (REPO / "static" / "panels.js").read_text(encoding="utf-8")
STYLE_CSS = (REPO / "static" / "style.css").read_text(encoding="utf-8")


def _matrix_section() -> str:
    system = INDEX_HTML[INDEX_HTML.index('id="settingsPaneSystem"'):]
    section = system[system.index('id="matrixChannelSection"'):]
    return section[: section.index("<!-- MCP Servers Section -->")]


def test_ui_block_sits_under_gateway_status_and_reuses_existing_lifecycle_action():
    system = INDEX_HTML[INDEX_HTML.index('id="settingsPaneSystem"'):]
    assert 'id="gatewayStatusCard"' in system and 'id="matrixChannelSection"' in system
    assert system.index('id="gatewayStatusCard"') < system.index('id="matrixChannelSection"')
    section = _matrix_section()
    for secret_id in ("matrixAccessToken", "matrixPassword"):
        assert f'type="password" id="{secret_id}"' in section
    start = PANELS_JS.index("async function saveMatrixChannel(")
    save_fn = PANELS_JS[start: PANELS_JS.index("\n}\n", start)]
    assert "_gatewayAction(" in save_fn
    assert "/api/gateway/" not in save_fn and "/restart" not in save_fn
    assert "loadMatrixChannel()" in PANELS_JS[PANELS_JS.index("if(name==='system')"):][:200]
    render = PANELS_JS[PANELS_JS.index("function _renderMatrixChannel("):]
    render = render[: render.index("\n}\n")]
    assert "matrixAccessToken').value=''" in render and "matrixPassword').value=''" in render


def test_secret_inputs_have_their_own_form_owner_and_buttons_never_submit():
    # Unowned password inputs make Chromium build one synthetic credential form
    # from the whole document (see settingsPasswordForm); give these their own.
    section = _matrix_section()
    form_open = section.index('<form id="matrixChannelForm"')
    form = section[form_open: section.index("</form>", form_open)]
    assert 'style="display:contents"' in form and 'onsubmit="return false"' in form
    for field_id in ("matrixHomeserver", "matrixAccessToken", "matrixUserId", "matrixPassword"):
        assert f'id="{field_id}"' in form
    assert form.count('autocomplete="new-password"') == 2
    buttons = re.findall(r"<button\b[^>]*>", section)
    assert len(buttons) == 3 and all('type="button"' in b for b in buttons)


def test_every_control_has_a_visible_label_and_touch_targets_reach_44px():
    section = _matrix_section()
    form = section[section.index('<form id="matrixChannelForm"'): section.index("</form>")]
    controls = re.findall(r"<(?:input|select|textarea)\b[^>]*>", form)
    labelled = re.findall(r"<label>([^<]+)<(?:input|select|textarea)\b", form)
    assert len(controls) == 8 and len(labelled) == 8, (controls, labelled)
    assert all(text.strip() for text in labelled)
    assert 'id="matrixChannelStatus" aria-live="polite"' in section
    sync = PANELS_JS[PANELS_JS.index("function _syncMatrixAuth("):]
    sync = sync[: sync.index("\n")]
    # The secret rows hide with their label, not just the bare input.
    assert sync.count(".parentElement.style.display") == 2
    media = re.search(r"@media \(max-width:700px\),\(pointer:coarse\)\{((?:#matrixChannelSection[^{}]*\{[^{}]*\})+)\}", STYLE_CSS)
    assert media, "the Matrix form needs a mobile/touch rule"
    rule = re.search(r"([^{}]*)\{min-height:44px;\}", media.group(1))
    assert rule, "the Matrix form needs a 44px touch-target rule"
    assert "#matrixChannelSection .sm-btn" in rule.group(1)
    assert "#matrixChannelSection input" in rule.group(1)


def test_remove_confirm_names_the_matrix_keys_it_keeps():
    # Remove deletes only the form-owned keys; the confirm copy must not promise more.
    from api.matrix_channel import _KEYS

    start = PANELS_JS.index("async function removeMatrixChannel(")
    remove_fn = PANELS_JS[start: PANELS_JS.index("\n}\n", start)]
    named = set(re.findall(r"MATRIX_[A-Z_]+", remove_fn))
    assert {"MATRIX_RECOVERY_KEY", "MATRIX_ALLOW_ALL_USERS"} <= named
    assert not named & set(_KEYS)
    assert "settings and secrets" not in remove_fn


def _matrix_block() -> str:
    start = PANELS_JS.index("// Matrix channel setup (#6660)")
    return PANELS_JS[start: PANELS_JS.index("// Load MCP servers when system settings tab opens", start)]


# A fake DOM just big enough for the Matrix block: every control of the section,
# label text nodes, text-only append(), and an innerHTML setter that is counted.
_NODE_HARNESS = r"""
const els = {}, section = [];
function mk(id, tag, cls) {
  const el = {id, tagName: tag.toUpperCase(), cls: cls || [], value: '', placeholder: '', disabled: false,
              style: {display: '', color: ''}, children: [], _text: '', innerHTMLWrites: 0};
  Object.defineProperty(el, 'textContent', {
    get() { return el.children.length ? el.children.map(c => typeof c === 'string' ? c : c.textContent).join('') : el._text; },
    set(v) { el.children = []; el._text = String(v); }});
  Object.defineProperty(el, 'innerHTML', {get() { return ''; }, set(v) { el.innerHTMLWrites++; }});
  el.append = (...nodes) => { el._text = ''; el.children.push(...nodes); };
  if (id) els[id] = el;
  return el;
}
function control(id, tag, label, cls) {
  const el = mk(id, tag, cls);
  el.parentElement = {style: {display: ''}, firstChild: {nodeType: 3, nodeValue: label}};
  section.push(el);
  return el;
}
mk('matrixChannelSection', 'div'); mk('matrixChannelStatus', 'div'); mk('matrixChannelLockNote', 'div').style.display = 'none';
control('matrixHomeserver', 'input', 'Homeserver');
control('matrixAuthMethod', 'select', 'Login method').value = 'access_token';
control('matrixAccessToken', 'input', 'Access token');
control('matrixUserId', 'input', 'Bot user ID (optional)');
control('matrixPassword', 'input', 'Password');
control('matrixAllowedUsers', 'textarea', 'Allowed users (one per line)');
control('matrixHomeRoom', 'input', 'Home room for cron delivery (optional)');
control('matrixE2eeMode', 'select', 'Encryption').value = 'off';
control('matrixSaveBtn', 'button', '', ['sm-btn']); control('matrixSaveRestartBtn', 'button', '', ['sm-btn']);
control('matrixRemoveBtn', 'button', '', ['sm-btn']);
const document = {
  querySelectorAll(sel) {
    const parts = sel.split(',').map(s => s.trim());
    return section.filter(el => parts.some(p => {
      if (!p.startsWith('#matrixChannelSection ')) return false;
      const what = p.slice('#matrixChannelSection '.length);
      return what.startsWith('.') ? el.cls.includes(what.slice(1)) : el.tagName === what.toUpperCase();
    }));
  },
  createElement(tag) { return mk(null, tag); },
  querySelector(sel) { return sel.includes('gateway-action-btn') ? gatewayButton : null; },
};
const $ = id => els[id] || null;
const calls = [], toasts = [], gatewayActions = [], confirmMessages = [];
let api = async () => { throw new Error('api not set'); };
let gatewayButton = null, duringConfirm = null;
const showToast = (msg, ms, type) => { toasts.push([String(msg), type]); };
const showConfirmDialog = async (opts) => { confirmMessages.push(opts.message); if (duringConfirm) duringConfirm(); return true; };
const loadGatewayStatus = async () => {};
const _gatewayAction = async (action) => { gatewayActions.push(action); };
const snap = () => ({
  disabled: Object.fromEntries(section.map(el => [el.id, el.disabled])),
  status: els.matrixChannelStatus.textContent, statusColor: els.matrixChannelStatus.style.color,
  note: els.matrixChannelLockNote.textContent, noteDisplay: els.matrixChannelLockNote.style.display,
  noteParts: els.matrixChannelLockNote.children.map(c => typeof c === 'string' ? ['text', c] : [c.tagName, c.textContent]),
  tokenRow: els.matrixAccessToken.parentElement.style.display, passwordRow: els.matrixPassword.parentElement.style.display,
  tokenPh: els.matrixAccessToken.placeholder, passwordPh: els.matrixPassword.placeholder,
  userIdLabel: els.matrixUserId.parentElement.firstChild.nodeValue,
  innerHTMLWrites: Object.values(els).reduce((n, el) => n + el.innerHTMLWrites, 0),
});
const status = (over) => Object.assign({profile: 'default', editable: true, configured: true, has_any: true,
  homeserver: 'https://matrix.example.org',
  user_id: '', auth_method: 'access_token', has_access_token: true, has_password: false, e2ee_mode: 'off',
  allowed_users: ['@me:example.org'], home_room: ''}, over);
"""

_NODE_SCENARIOS = r"""
(async () => {
  const out = {};
  // 1. The first load fails.
  api = async (path, opts) => { calls.push([path, (opts && opts.method) || 'GET']); const e = new Error('Server error (500)'); e.status = 500; throw e; };
  const pending = loadMatrixChannel();
  out.syncedBeforeResponse = [els.matrixAccessToken.parentElement.style.display, els.matrixPassword.parentElement.style.display];
  out.disabledWhileLoading = Object.values(snap().disabled).every(Boolean);
  await pending;
  out.failed = snap();
  await saveMatrixChannel(false); await saveMatrixChannel(true); await removeMatrixChannel();
  out.writesAfterFailedLoad = calls.filter(c => c[1] !== 'GET');
  // 2. A file the form cannot edit (profile name with markup: must stay text).
  _renderMatrixChannel(status({profile: '<b>default</b>', editable: false}));
  out.locked = snap();
  // 3. Back to an editable file.
  _renderMatrixChannel(status({configured: true}));
  out.editable = snap();
  // 4. Login method switches the Bot user ID label.
  els.matrixAuthMethod.value = 'password'; _syncMatrixAuth(); out.labelPassword = snap().userIdLabel;
  els.matrixAuthMethod.value = 'access_token'; _syncMatrixAuth(); out.labelToken = snap().userIdLabel;
  // 5. Save gets a 409: the form reloads for the now-active profile.
  _renderMatrixChannel(status({profile: 'alpha'}));
  toasts.length = 0;
  api = async (path, opts) => {
    calls.push([path, (opts && opts.method) || 'GET']);
    if (opts && opts.method === 'POST') { const e = new Error('The active profile changed; reload the Matrix settings before saving.'); e.status = 409; throw e; }
    return status({profile: 'beta', configured: false, has_access_token: false});
  };
  await saveMatrixChannel(false);
  out.after409 = {toasts: toasts.slice(), status: snap().status};
  // 6. A later reload fails after a good load: the form locks again and cannot save.
  _renderMatrixChannel(status({profile: 'alpha'}));
  calls.length = 0;
  api = async (path, opts) => { calls.push([path, (opts && opts.method) || 'GET']); throw new Error('Network down'); };
  await loadMatrixChannel();
  out.reloadFailed = snap();
  await saveMatrixChannel(false); await removeMatrixChannel();
  out.writesAfterFailedReload = calls.filter(c => c[1] !== 'GET');
  // 7. Save & restart while another tab switches the active profile after the save.
  const restartRun = async (switchTo) => {
    _renderMatrixChannel(status({profile: 'alpha'}));
    let active = 'alpha';
    gatewayActions.length = 0; toasts.length = 0; gatewayButton = {dataset: {gatewayAction: 'restart'}};
    api = async (path, opts) => {
      if (opts && opts.method === 'POST') { const saved = status({profile: active}); if (switchTo) active = switchTo; return saved; }
      return status({profile: active});
    };
    await saveMatrixChannel(true);
    gatewayButton = null;
    return {gatewayActions: gatewayActions.slice(), toasts: toasts.slice()};
  };
  out.restartSameProfile = await restartRun(null);
  out.restartAfterSwitch = await restartRun('beta');
  // 8. Remove: a System-pane reload switches the form to beta while the confirm is open.
  _renderMatrixChannel(status({profile: 'alpha'}));
  confirmMessages.length = 0;
  const deleteBodies = [];
  api = async (path, opts) => { deleteBodies.push(JSON.parse(opts.body)); return status({profile: 'alpha', configured: false, has_any: false}); };
  duringConfirm = () => _renderMatrixChannel(status({profile: 'beta'}));
  await removeMatrixChannel();
  duringConfirm = null;
  out.removeRace = {confirmMessages: confirmMessages.slice(), deleteBodies};
  // 9. Remove stays available while any form-owned key is left, configured or not.
  _renderMatrixChannel(status({configured: false, has_access_token: true, has_any: true, homeserver: ''}));
  out.removeWithLeftovers = snap().disabled.matrixRemoveBtn;
  _renderMatrixChannel(status({configured: false, has_access_token: false, has_any: false, homeserver: ''}));
  out.removeWithNothing = snap().disabled.matrixRemoveBtn;
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


@functools.lru_cache(maxsize=None)
def _drive_matrix_block() -> dict:
    assert NODE, "node is not installed"
    script = _NODE_HARNESS + _matrix_block() + _NODE_SCENARIOS
    result = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


@needs_node
def test_locked_file_disables_every_control_and_shows_the_read_only_notice():
    locked = _drive_matrix_block()["locked"]
    assert all(locked["disabled"].values()), locked["disabled"]  # inputs, selects, textarea and all buttons
    assert locked["noteDisplay"] == "" and locked["status"] == "Profile <b>default</b>: configured"
    assert locked["note"] == (
        "This form is read-only for profile <b>default</b>. Its .env file has a line the form can't rewrite "
        "safely, such as a value that runs over several lines. Matrix keeps working as configured. To change it, edit "
        "the MATRIX_* lines in that file or run hermes gateway setup."
    )
    # The profile name only ever lands in a text node; code spans are real elements.
    assert locked["noteParts"][0] == ["text", "This form is read-only for profile <b>default</b>. Its "]
    assert [part[1] for part in locked["noteParts"] if part[0] == "CODE"] == [".env", "MATRIX_*", "hermes gateway setup"]
    assert locked["innerHTMLWrites"] == 0
    assert locked["tokenPh"] == "Saved" and locked["passwordPh"] == ""
    editable = _drive_matrix_block()["editable"]
    assert not any(v for k, v in editable["disabled"].items()), editable["disabled"]
    assert editable["noteDisplay"] == "none" and editable["note"] == ""
    assert editable["tokenPh"] == "Saved (leave blank to keep)"


def test_lock_notice_reuses_the_panes_read_only_note_style():
    section = _matrix_section()
    note = re.search(r'<div id="matrixChannelLockNote"[^>]*>', section)
    assert note and 'class="mcp-readonly-note"' in note.group(0) and "display:none" in note.group(0)
    assert ".mcp-readonly-note," in STYLE_CSS or ".mcp-readonly-note{" in STYLE_CSS


@needs_node
def test_failed_first_load_disables_the_form_and_cannot_save():
    out = _drive_matrix_block()
    failed = out["failed"]
    assert out["syncedBeforeResponse"] == ["", "none"] and out["disabledWhileLoading"] is True
    assert all(failed["disabled"].values()), failed["disabled"]  # Remove included
    assert failed["status"] == "Could not load Matrix settings: Server error (500)"
    assert failed["statusColor"] == "#ef4444"  # the Gateway card's error colour
    assert [failed["tokenRow"], failed["passwordRow"]] == ["", "none"]  # one secret row, not both
    assert out["writesAfterFailedLoad"] == []  # no POST, so no misleading 409
    reload_failed = out["reloadFailed"]
    assert all(reload_failed["disabled"].values()) and reload_failed["statusColor"] == "#ef4444"
    assert out["writesAfterFailedReload"] == []


@needs_node
def test_bot_user_id_is_marked_optional_only_for_token_login():
    out = _drive_matrix_block()
    assert out["labelToken"] == "Bot user ID (optional)" and out["labelPassword"] == "Bot user ID"
    assert '<label>Bot user ID (optional)<input type="text" id="matrixUserId"' in _matrix_section()


@needs_node
def test_save_and_restart_never_acts_on_a_profile_the_form_did_not_save():
    out = _drive_matrix_block()
    assert out["restartSameProfile"]["gatewayActions"] == ["restart"]  # the normal path still restarts
    switched = out["restartAfterSwitch"]
    assert switched["gatewayActions"] == []
    assert switched["toasts"][-1] == [
        "Matrix settings were saved for profile alpha, but the active profile changed to beta, "
        "so the gateway was not restarted.",
        "warning",
    ]


@needs_node
def test_remove_deletes_the_profile_its_confirmation_named():
    race = _drive_matrix_block()["removeRace"]
    assert len(race["confirmMessages"]) == 1 and "from profile alpha?" in race["confirmMessages"][0]
    assert race["deleteBodies"] == [{"profile": "alpha"}]  # not the profile a reload switched the form to


@needs_node
def test_remove_is_enabled_while_any_form_owned_key_remains():
    out = _drive_matrix_block()
    assert out["removeWithLeftovers"] is False  # not configured, but a saved token is left
    assert out["removeWithNothing"] is True


@needs_node
def test_profile_change_toast_says_the_form_reloaded_and_nothing_was_saved():
    after = _drive_matrix_block()["after409"]
    assert after["status"] == "Profile beta: not configured"
    assert after["toasts"] == [[
        "The active profile changed, so the form reloaded for profile beta. Nothing was saved; re-enter your changes.",
        "error",
    ]]


def test_remove_keeps_its_width_on_narrow_screens_and_uses_destructive_styling():
    media = re.search(r"@media \(max-width:700px\),\(pointer:coarse\)\{((?:#matrixChannelSection[^{}]*\{[^{}]*\})+)\}", STYLE_CSS)
    assert media and "#matrixChannelSection #matrixRemoveBtn{flex:0 0 auto;}" in media.group(1)
    stop = re.search(r'<button[^>]*id="btnShutdownServer"[^>]*>', INDEX_HTML)
    remove = re.search(r'<button[^>]*id="matrixRemoveBtn"[^>]*>', _matrix_section())
    red = "color:#e74c3c;border-color:rgba(231,76,60,.3)"
    assert stop and remove and red in stop.group(0) and red in remove.group(0)


def test_url_and_textarea_get_the_focus_glow_and_selects_keep_their_background_image():
    assert ('#matrixChannelSection input[type="url"]:focus,#matrixChannelSection textarea:focus'
            '{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-bg);outline:none;}') in STYLE_CSS
    rule = re.search(r"#matrixChannelSection input,#matrixChannelSection select,#matrixChannelSection textarea\{([^}]*)\}", STYLE_CSS)
    assert rule and "background-color:var(--bg)" in rule.group(1) and "background:" not in rule.group(1)
