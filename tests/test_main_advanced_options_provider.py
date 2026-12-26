"""Main model options must save the picker's current provider, not the stale one.

The Settings gear next to the default-model picker opens "Main model options",
whose Save posts ``/api/model/set`` (scope ``main``) with the picker's CURRENT
``settingsModel`` value. The provider it sent came from the config loaded with
the panel, so an unsaved re-pick to another provider's model was persisted as
the new model under the previous provider (e.g. ``openai/gpt-5.5`` with
``provider: anthropic``).
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
PANELS_JS_PATH = ROOT / "static" / "panels.js"
UI_JS_PATH = ROOT / "static" / "ui.js"
NODE = shutil.which("node")

SCRIPT = r"""
const fs = require('fs');
const panels = fs.readFileSync(process.argv[1], 'utf8');
const ui = fs.readFileSync(process.argv[2], 'utf8');
function extract(src, name){
  const start = src.search(new RegExp('function\\s+' + name + '\\s*\\('));
  if(start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{', start), depth = 0;
  for(; i < src.length; i++){
    if(src[i] === '{') depth++;
    else if(src[i] === '}' && --depth === 0) break;
  }
  return src.slice(start, i + 1);
}
const fns = [
  [ui, '_getOptionProviderId'], [ui, '_providerFromModelValue'],
  [ui, '_modelStateForSelect'], [ui, '_captureModelDropdownSelection'],
  [panels, '_auxAdvancedInputHtml'], [panels, '_auxAdvancedValue'],
  [panels, '_mainModelSupportsServiceTier'], [panels, '_openAuxAdvancedOptions'],
  [panels, '_bindMainAdvancedOptionsButton'],
];
if(panels.includes('function _mainAdvancedConfigForSelection(')) fns.push([panels, '_mainAdvancedConfigForSelection']);
const window = {};
const els = {};
const el = (id, extra={}) => (els[id] = Object.assign({
  id, value: '', style: {}, dataset: {}, classList: {add(){}},
  setAttribute(){}, focus(){}, addEventListener(type, fn){ this['on' + type] = fn; },
  querySelector(){ return {}; },
}, extra));
const optgroup = (provider) => ({tagName: 'OPTGROUP', dataset: {provider}});
const opt = (value, provider) => ({value, dataset: {}, parentElement: optgroup(provider)});
const options = [opt('claude-sonnet-4.6', 'anthropic'), opt('@openrouter:openai/gpt-5.5', 'openrouter')];
const row = {classList: {contains: () => true}, style: {}, appendChild(){}};
const sel = el('settingsModel', {options, selectedIndex: 0, parentElement: row});
Object.defineProperty(sel, 'selectedOptions', {get(){ return [options[sel.selectedIndex]]; }});
el('mainAdvancedBtn', {querySelector: () => ({}), parentElement: row});
['auxAdvancedTitle','auxAdvancedSubtitle','auxAdvancedBody','auxAdvancedSave','auxAdvancedBaseUrl','auxAdvancedExtraBody','auxAdvancedApiKey'].forEach(id => el(id));
el('auxAdvancedApiKeyClear', {checked: false});
const $ = id => els[id] || null;
const t = () => '';
const esc = s => String(s);
const li = () => '';
const posts = [];
const api = async (url, opts) => { posts.push({url, body: JSON.parse(opts.body)}); return {ok: true}; };
const _ensureAuxAdvancedModal = () => ({dataset: {}, style: {}});
const _loadAuxiliaryModels = () => {};
const showToast = () => {};
const setTimeout = () => {};
let _mainAdvancedConfig = {provider: 'anthropic', model: 'claude-sonnet-4.6'};
eval(fns.map(([src, name]) => extract(src, name)).join('\n'));
(async () => {
  _bindMainAdvancedOptionsButton();
  async function saveWith(index){
    sel.selectedIndex = index;
    sel.value = options[index].value;
    els.mainAdvancedBtn.onclick();
    await els.auxAdvancedSave.onclick();
    return posts[posts.length - 1].body;
  }
  const unchanged = await saveWith(0);
  const repicked = await saveWith(1);
  console.log(JSON.stringify({unchanged, repicked}));
})().catch(e => { console.error(e); process.exit(1); });
"""


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_main_options_save_sends_the_current_picker_provider():
    proc = subprocess.run(
        [NODE, "-e", SCRIPT, str(PANELS_JS_PATH), str(UI_JS_PATH)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, f"node probe failed:\n{proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])

    assert out["unchanged"]["scope"] == "main"
    assert out["unchanged"]["model"] == "claude-sonnet-4.6"
    assert out["unchanged"]["provider"] == "anthropic"

    # Re-picked in the Settings picker but not yet saved: the model and its
    # provider must travel together.
    assert out["repicked"]["model"] == "@openrouter:openai/gpt-5.5"
    assert out["repicked"]["provider"] == "openrouter"


def test_main_options_button_keeps_the_loaded_config_gate():
    src = PANELS_JS_PATH.read_text(encoding="utf-8")
    assert (
        "if(_mainAdvancedConfig!==null)_openAuxAdvancedOptions('__main__',_mainAdvancedConfigForSelection());"
        in src
    )
