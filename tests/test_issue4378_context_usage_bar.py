"""#4378: opt-in horizontal context-usage bar."""

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PY = (ROOT / "api" / "config.py").read_text(encoding="utf-8")
BOOT_JS = (ROOT / "static" / "boot.js").read_text(encoding="utf-8")
INDEX_HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
I18N_JS = (ROOT / "static" / "i18n.js").read_text(encoding="utf-8")
PANELS_JS = (ROOT / "static" / "panels.js").read_text(encoding="utf-8")
STYLE_CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")


def _run_context_indicator(script_tail):
    helpers_start = UI_JS.index("function _syncContextUsageBar")
    helpers_end = UI_JS.index("// Context usage indicator in composer footer", helpers_start)
    sync_start = UI_JS.index("function _syncCtxIndicator")
    sync_end = UI_JS.index("// ── Touch support: toggle context tooltip on tap", sync_start)
    script = f"""
function makeNode() {{
  const classes=new Set();
  return {{style:{{}},hidden:false,classes,classList:{{remove(name){{classes.delete(name);}},toggle(name,force){{const on=force===undefined?!classes.has(name):!!force;if(on)classes.add(name);else classes.delete(name);}}}},removeAttribute(){{}},setAttribute(name,value){{this[name]=value;}}}};
}}
const nodes={{}};
for (const id of ['contextUsageBar','contextUsageBarFill','ctxIndicatorWrap','ctxIndicator','ctxRingValue','ctxPercent','ctxTooltipUsage','ctxTooltipTokens','ctxTooltipThreshold','ctxTooltipCost','ctxTooltipCompress','ctxCompressBtn']) nodes[id]=makeNode();
global.$=id=>nodes[id]||null;
global.window={{}};
global._syncMobileCtxDisplay=()=>{{}};
global._setCtxCompressButton=()=>{{}};
global._fmtTokens=value=>String(value);
global.t=key=>key;
{UI_JS[helpers_start:helpers_end]}
{UI_JS[sync_start:sync_end]}
{script_tail}
"""
    result = subprocess.run(["node", "-e", script], cwd=ROOT, check=True, capture_output=True, text=True, encoding="utf-8")
    return json.loads(result.stdout)


def test_setting_is_opt_in_and_round_trips(tmp_path, monkeypatch):
    assert '"show_context_usage_bar": False' in CONFIG_PY
    assert '"show_context_usage_bar",' in CONFIG_PY

    from api import config

    settings_file = tmp_path / "settings.json"
    settings_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "SETTINGS_FILE", settings_file)
    assert config.load_settings()["show_context_usage_bar"] is False
    saved = config.save_settings({"show_context_usage_bar": True})
    assert saved["show_context_usage_bar"] is True
    assert json.loads(settings_file.read_text(encoding="utf-8"))["show_context_usage_bar"] is True


def test_settings_and_boot_wire_the_toggle():
    assert 'id="settingsContextUsageBar"' in INDEX_HTML
    assert 'data-i18n="settings_label_context_usage_bar"' in INDEX_HTML
    assert 'data-i18n="settings_desc_context_usage_bar"' in INDEX_HTML
    assert "window._showContextUsageBar=!!s.show_context_usage_bar" in BOOT_JS
    assert "window._showContextUsageBar=false" in BOOT_JS
    assert "show_context_usage_bar: !!($('settingsContextUsageBar')||{}).checked" in PANELS_JS
    assert "body.show_context_usage_bar=!!($('settingsContextUsageBar')||{}).checked" in PANELS_JS
    assert "contextUsageBarCb.onchange=function()" in PANELS_JS
    assert "_applyContextUsageBarVisibility()" in PANELS_JS


def test_bar_uses_same_percentage_and_thresholds_as_ring():
    out = _run_context_indicator(
        """
window._showContextUsageBar=true;
_syncCtxIndicator({last_prompt_tokens:60000,context_length:100000});
const first={hidden:nodes.contextUsageBar.hidden,width:nodes.contextUsageBarFill.style.width,mid:nodes.contextUsageBarFill.classes.has('ctx-mid'),high:nodes.contextUsageBarFill.classes.has('ctx-high'),ring:nodes.ctxPercent.textContent,aria:nodes.contextUsageBar['aria-valuenow']};
_syncCtxIndicator({last_prompt_tokens:80000,context_length:100000});
const second={width:nodes.contextUsageBarFill.style.width,mid:nodes.contextUsageBarFill.classes.has('ctx-mid'),high:nodes.contextUsageBarFill.classes.has('ctx-high'),ring:nodes.ctxPercent.textContent,aria:nodes.contextUsageBar['aria-valuenow']};
console.log(JSON.stringify({first,second}));
"""
    )
    assert out["first"] == {"hidden": False, "width": "60%", "mid": True, "high": False, "ring": "60", "aria": "60"}
    assert out["second"] == {"width": "80%", "mid": False, "high": True, "ring": "80", "aria": "80"}


def test_bar_defaults_off_hides_without_usage_and_reapplies_last_state():
    out = _run_context_indicator(
        """
_syncCtxIndicator({last_prompt_tokens:60000,context_length:100000});
const off={hidden:nodes.contextUsageBar.hidden,width:nodes.contextUsageBarFill.style.width};
window._showContextUsageBar=true;
_applyContextUsageBarVisibility();
const enabled={hidden:nodes.contextUsageBar.hidden,width:nodes.contextUsageBarFill.style.width};
_syncCtxIndicator({});
const noUsage={hidden:nodes.contextUsageBar.hidden,width:nodes.contextUsageBarFill.style.width};
window._showContextUsageBar=true;
_syncCtxIndicator({input_tokens:1000,output_tokens:10});
const noPromptPercent={hidden:nodes.contextUsageBar.hidden,width:nodes.contextUsageBarFill.style.width};
console.log(JSON.stringify({off,enabled,noUsage,noPromptPercent}));
"""
    )
    assert out["off"] == {"hidden": True, "width": "0%"}
    assert out["enabled"] == {"hidden": False, "width": "60%"}
    assert out["noUsage"] == {"hidden": True, "width": "0%"}
    assert out["noPromptPercent"] == {"hidden": True, "width": "0%"}


def test_markup_css_and_all_locale_copy_are_present():
    assert INDEX_HTML.index('id="contextUsageBar"') < INDEX_HTML.index('id="chatTodosPanel"') < INDEX_HTML.index('id="messages"')
    assert 'class="context-usage-bar"' in INDEX_HTML
    bar_markup = INDEX_HTML[INDEX_HTML.index('id="contextUsageBar"') - 80 : INDEX_HTML.index('id="contextUsageBar"') + 280]
    assert 'role="progressbar"' in bar_markup
    assert 'aria-label="Context window usage"' in bar_markup
    assert 'aria-valuemin="0"' in bar_markup
    assert 'aria-valuemax="100"' in bar_markup
    assert 'aria-valuenow="0"' in bar_markup
    assert ".context-usage-bar{flex:0 0 auto;width:100%;height:3px" in STYLE_CSS
    assert ".context-usage-bar-fill.ctx-mid{background:var(--warning)" in STYLE_CSS
    assert ".context-usage-bar-fill.ctx-high{background:var(--error)" in STYLE_CSS
    assert "@media(prefers-reduced-motion:reduce){.context-usage-bar-fill{transition:none" in STYLE_CSS
    for key in ("settings_label_context_usage_bar", "settings_desc_context_usage_bar"):
        assert I18N_JS.count(f"{key}:") == 15, f"missing locale entries for {key}"
    assert I18N_JS.count("settings_label_context_usage_bar: 'Show horizontal context usage bar'") == 1
    assert I18N_JS.count("settings_desc_context_usage_bar: 'Show a thin context-window usage bar across the top of the conversation. Off by default; the composer ring remains available.'") == 1
