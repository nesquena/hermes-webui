"""Regression coverage for #4378: opt-in horizontal context-usage bar."""
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def _extract_function(source, name):
    marker = f"function {name}("
    start = source.index(marker)
    brace = source.index("{", start)
    depth = 0
    for pos in range(brace, len(source)):
        if source[pos] == "{":
            depth += 1
        elif source[pos] == "}":
            depth -= 1
            if depth == 0:
                return source[start:pos + 1]
    raise AssertionError(f"unterminated function {name}")


def test_context_usage_bar_markup_styles_and_defaults():
    html = _read("static/index.html")
    css = _read("static/style.css")
    config = _read("api/config.py")

    assert 'id="contextUsageBar"' in html
    assert 'id="contextUsageBarFill"' in html
    assert 'id="settingsContextUsageBar"' in html
    assert 'data-i18n="settings_label_context_usage_bar"' in html
    assert 'data-i18n="settings_desc_context_usage_bar"' in html
    assert '.context-usage-bar{' in css
    assert 'position:sticky' in css
    assert '.context-usage-bar.ctx-mid .context-usage-bar-fill{background:var(--warning);}' in css
    assert '.context-usage-bar.ctx-high .context-usage-bar-fill{background:var(--error);}' in css
    assert '"show_context_usage_bar": False' in config
    assert '"show_context_usage_bar",' in config


def test_context_usage_bar_settings_pipeline_and_i18n():
    boot = _read("static/boot.js")
    panels = _read("static/panels.js")
    i18n = _read("static/i18n.js")

    assert "window._showContextUsageBar=!!s.show_context_usage_bar" in boot
    assert "show_context_usage_bar: !!(($('settingsContextUsageBar')" in panels or "show_context_usage_bar: !!($('settingsContextUsageBar')" in panels
    assert "body.show_context_usage_bar=!!($('settingsContextUsageBar')||{}).checked" in panels
    assert "window._showContextUsageBar=!!body.show_context_usage_bar" in panels
    assert "settings_label_context_usage_bar" in i18n
    assert "settings_desc_context_usage_bar" in i18n


def test_context_usage_bar_behavior_extracted():
    source = _read("static/ui.js")
    helper = _extract_function(source, "_applyContextUsageBarVisibility") + "\n" + _extract_function(source, "_syncContextUsageBar")
    script = r'''
const store={};
function el(){
  const classes=new Set();
  return {hidden:true,style:{},classList:{
    toggle(name,on){ if(on) classes.add(name); else classes.delete(name); },
    contains(name){ return classes.has(name); }
  }};
}
const bar=el(), fill=el();
global.window={_showContextUsageBar:false};
global.$=(id)=>id==='contextUsageBar'?bar:(id==='contextUsageBarFill'?fill:null);
''' + helper + r'''
function assert(cond,msg){ if(!cond) throw new Error(msg); }
_syncContextUsageBar(60,true);
assert(bar.hidden===true,'bar must default hidden when setting is off');
window._showContextUsageBar=true;
_applyContextUsageBarVisibility();
assert(bar.hidden===false,'apply visibility reveals bar when setting is on');
_syncContextUsageBar(60,true);
assert(fill.style.width==='60%','60% width');
assert(bar.classList.contains('ctx-mid'),'mid threshold');
assert(!bar.classList.contains('ctx-high'),'not high threshold');
_syncContextUsageBar(80,true);
assert(fill.style.width==='80%','80% width');
assert(!bar.classList.contains('ctx-mid'),'mid cleared');
assert(bar.classList.contains('ctx-high'),'high threshold');
_syncContextUsageBar(140,true);
assert(fill.style.width==='100%','clamps overflow');
_syncContextUsageBar(80,false);
assert(bar.hidden===true,'hidden when no prompt usage is visible');
window._showContextUsageBar=false;
_applyContextUsageBarVisibility();
assert(bar.hidden===true,'apply visibility hides bar when setting is off');
console.log(JSON.stringify({ok:true}));
'''
    proc = subprocess.run(["node", "-e", script], text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert json.loads(proc.stdout.strip()) == {"ok": True}
