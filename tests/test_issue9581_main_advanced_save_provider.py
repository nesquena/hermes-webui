"""Regression tests for #9581: main-model "Advanced options" save provider.

The main-model Advanced options save posts ``model=$('settingsModel').value`` (the
LIVE dropdown selection). It used to pair that with ``cfg.provider`` — the SAVED
provider from ``/api/model/auxiliary`` — so picking a model from another provider
group and saving advanced options persisted ``(saved provider, new model)``
because ``set_hermes_default_model`` treats a requested provider as an explicit
override. The provider must come from the same dropdown selection, exactly like
the main Settings save (``_captureModelDropdownSelection``).
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

import api.config as config
from api.config import set_hermes_default_model

ROOT = Path(__file__).parent.parent
PANELS_JS_PATH = ROOT / "static" / "panels.js"
UI_JS_PATH = ROOT / "static" / "ui.js"
PANELS_JS = PANELS_JS_PATH.read_text(encoding="utf-8")
NODE = shutil.which("node")

SAVED_CFG = {"provider": "anthropic", "model": "claude-sonnet-4.5"}

# Settings "Default model" dropdown: one optgroup per provider (data-provider on
# the optgroup), the main shape rendered by the catalog.
GROUPED = [
    {"provider": "anthropic", "options": [{"value": "claude-sonnet-4.5"}]},
    {"provider": "openai", "options": [{"value": "gpt-5.4-mini"}]},
]
QUALIFIED = [
    {"provider": "anthropic", "options": [{"value": "claude-sonnet-4.5"}]},
    {"provider": "openai", "options": [{"value": "@openai:gpt-5.4-mini"}]},
]
# Options with no provider metadata at all (no optgroup, no data-provider).
UNGROUPED = [
    {"provider": None, "options": [{"value": "claude-sonnet-4.5"}, {"value": "gpt-5.4-mini"}]},
]

_NODE_DRIVER = r"""
const fs = require('fs');
const ui = fs.readFileSync(process.argv[1], 'utf8');
const panels = fs.readFileSync(process.argv[2], 'utf8');
const cases = JSON.parse(process.argv[3]);

function extract(src, name){
  const re = new RegExp('function\\s+' + name + '\\s*\\(');
  const start = src.search(re);
  if(start < 0) return null;
  let i = src.indexOf('{', start);
  let depth = 0;
  while(i < src.length){
    const ch = src[i];
    if(ch === '{') depth += 1;
    else if(ch === '}'){ depth -= 1; if(depth === 0) break; }
    i += 1;
  }
  if(depth !== 0) throw new Error(name + ' parse failed');
  return src.slice(start, i + 1);
}
function load(src, name, required){
  const body = extract(src, name);
  if(!body){ if(required) throw new Error(name + ' not found'); return false; }
  (0, eval)(body);
  return true;
}

for(const name of ['_getOptionProviderId', '_providerFromModelValue', '_modelPickerOptionIdentity', '_modelStateForSelect', '_captureModelDropdownSelection']) load(ui, name, true);
load(panels, '_mainAdvancedSelectionIsSaved', false);
const helperPresent = load(panels, '_mainAdvancedSaveProvider', false);
load(panels, '_auxAdvancedValue', true);
load(panels, '_openAuxAdvancedOptions', true);
const realCapture = globalThis._captureModelDropdownSelection;

function makeSelect(groups, value){
  const sel = {tagName: 'SELECT', options: [], value: '', selectedIndex: -1};
  for(const g of groups){
    const og = g.provider ? {tagName: 'OPTGROUP', dataset: {provider: g.provider}} : sel;
    for(const o of g.options){
      sel.options.push({value: o.value, textContent: o.value, dataset: o.provider ? {provider: o.provider} : {}, parentElement: og});
    }
  }
  sel.selectedIndex = sel.options.findIndex(o => o.value === value);
  sel.value = sel.selectedIndex >= 0 ? value : '';
  Object.defineProperty(sel, 'selectedOptions', {get(){ return sel.selectedIndex >= 0 ? [sel.options[sel.selectedIndex]] : []; }});
  return sel;
}

async function savePayload(sel, cfg, baseUrlField){
  const calls = [];
  const els = {
    settingsModel: sel,
    auxAdvancedSave: {onclick: null},
    auxAdvancedTitle: {}, auxAdvancedSubtitle: {}, auxAdvancedBody: {innerHTML: ''},
    // The real dialog prefills Base URL with the saved value; baseUrlField simulates a user edit.
    auxAdvancedBaseUrl: {value: baseUrlField ?? ((cfg && cfg.base_url) || ''), focus(){}}, auxAdvancedExtraBody: {value: ''},
    auxAdvancedApiKey: {value: ''}, auxAdvancedApiKeyClear: {checked: false},
  };
  const overlay = {dataset: {}, style: {}};
  Object.assign(globalThis, {
    $: id => els[id] || null,
    t: () => '',
    esc: s => String(s),
    _ensureAuxAdvancedModal: () => overlay,
    _mainModelSupportsServiceTier: () => false,
    _auxAdvancedInputHtml: () => '',
    _auxTaskLabelFromMeta: () => ({}),
    showToast: () => {},
    _loadAuxiliaryModels: () => {},
    api: async (url, opts) => { calls.push({url, body: JSON.parse(opts.body)}); return {ok: true}; },
  });
  _openAuxAdvancedOptions('__main__', cfg);
  await els.auxAdvancedSave.onclick();
  return calls;
}

(async () => {
  const out = {helperPresent, results: []};
  for(const c of cases){
    const sel = c.noSelect ? null : makeSelect(c.groups, c.value);
    if(c.mode === 'payload'){
      out.results.push(await savePayload(sel, c.cfg, c.baseUrlField));
    }else if(!helperPresent){
      out.results.push({error: '_mainAdvancedSaveProvider missing'});
    }else{
      globalThis._captureModelDropdownSelection = c.noCapture ? undefined : realCapture;
      try{ out.results.push(_mainAdvancedSaveProvider(sel, c.cfg)); }
      finally{ globalThis._captureModelDropdownSelection = realCapture; }
    }
  }
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


def _run_node(cases):
    proc = subprocess.run(
        [NODE or "node", "-e", _NODE_DRIVER, str(UI_JS_PATH), str(PANELS_JS_PATH), json.dumps(cases)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"node probe failed:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
class TestMainAdvancedSavePayload:
    """Drive the real save.onclick of the main Advanced options modal."""

    def test_qualified_pick_from_other_provider_sends_that_provider(self):
        out = _run_node([
            {"mode": "payload", "groups": QUALIFIED, "value": "@openai:gpt-5.4-mini", "cfg": SAVED_CFG},
        ])
        calls = out["results"][0]
        assert len(calls) == 1 and calls[0]["url"] == "/api/model/set"
        body = calls[0]["body"]
        assert body["scope"] == "main"
        assert body["model"] == "@openai:gpt-5.4-mini", "model is still sent as the raw dropdown value"
        assert body["provider"] == "openai", (
            "advanced save paired the saved provider with a newly picked model (#9581): "
            f"{body!r}"
        )

    def test_unchanged_model_keeps_saved_provider(self):
        out = _run_node([
            {"mode": "payload", "groups": GROUPED, "value": "claude-sonnet-4.5", "cfg": SAVED_CFG},
            {"mode": "payload", "groups": UNGROUPED, "value": "claude-sonnet-4.5", "cfg": SAVED_CFG},
        ])
        for calls in out["results"]:
            body = calls[0]["body"]
            assert (body["provider"], body["model"]) == ("anthropic", "claude-sonnet-4.5")

    def test_provider_switch_leaves_untouched_base_url_to_the_server(self):
        openai_cfg = {"provider": "openai", "model": "gpt-5.4-mini", "base_url": "https://api.openai.com/v1"}
        out = _run_node([
            # switch openai -> an anthropic model; the field still shows the saved URL
            {"mode": "payload", "groups": GROUPED, "value": "claude-sonnet-4.5", "cfg": openai_cfg},
            # same switch after the user typed a new URL: the edit is sent
            {"mode": "payload", "groups": GROUPED, "value": "claude-sonnet-4.5", "cfg": openai_cfg,
             "baseUrlField": "https://proxy.example.test/v1"},
            # advanced-only edit (same model): the shown URL is sent as before
            {"mode": "payload", "groups": GROUPED, "value": "gpt-5.4-mini", "cfg": openai_cfg},
            # another model of the SAME provider: the shown URL is still sent (an override is kept)
            {"mode": "payload", "groups": [{"provider": "openai", "options": [{"value": "gpt-5.4-mini"}, {"value": "@openai:gpt-5.5"}]}],
             "value": "@openai:gpt-5.5", "cfg": openai_cfg},
            # a selection that names no provider (catalog failed, typed model): the shown URL is still sent
            {"mode": "payload", "groups": [{"provider": None, "options": [{"value": "my-typed-model"}]}],
             "value": "my-typed-model", "cfg": openai_cfg},
            # opposite direction: no saved URL -> a named custom provider's model
            {"mode": "payload", "groups": [{"provider": "custom:backup", "options": [{"value": "@custom:backup:model-a"}]}],
             "value": "@custom:backup:model-a", "cfg": SAVED_CFG},
        ])
        switched, edited, same, same_provider, providerless, to_custom = (r[0]["body"] for r in out["results"])
        assert switched["provider"] == "anthropic"
        assert "base_url" not in switched["advanced"], (
            f"a provider switch pinned the old provider's URL to the new provider: {switched!r}"
        )
        assert (edited["provider"], edited["advanced"].get("base_url")) == ("anthropic", "https://proxy.example.test/v1")
        assert (same["provider"], same["advanced"].get("base_url")) == ("openai", "https://api.openai.com/v1")
        assert (same_provider["provider"], same_provider["model"], same_provider["advanced"].get("base_url")) == (
            "openai", "@openai:gpt-5.5", "https://api.openai.com/v1"
        ), f"a same-provider model change dropped the endpoint override: {same_provider!r}"
        assert (providerless["provider"], providerless["advanced"].get("base_url")) == ("", "https://api.openai.com/v1"), (
            f"a providerless selection dropped the endpoint override: {providerless!r}"
        )
        assert to_custom["provider"] == "custom:backup"
        assert "base_url" not in to_custom["advanced"], f"an empty field cleared the custom provider's URL: {to_custom!r}"

    def test_custom_value_keeps_saved_pair(self):
        groups = [{"provider": None, "options": [{"value": "__custom__"}]}]
        out = _run_node([{"mode": "payload", "groups": groups, "value": "__custom__", "cfg": SAVED_CFG}])
        body = out["results"][0][0]["body"]
        assert (body["provider"], body["model"]) == ("anthropic", "claude-sonnet-4.5")


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
class TestMainAdvancedSaveProviderHelper:
    def test_helper_cases(self):
        cases = [
            # option from a different provider group -> that provider
            {"groups": GROUPED, "value": "gpt-5.4-mini", "cfg": SAVED_CFG},
            # same saved model, option without provider -> saved provider
            {"groups": UNGROUPED, "value": "claude-sonnet-4.5", "cfg": SAVED_CFG},
            # changed model, option without provider -> '' (server resolves owner)
            {"groups": UNGROUPED, "value": "gpt-5.4-mini", "cfg": SAVED_CFG},
            # qualified @openai: option under the openai group, saved anthropic -> openai
            {"groups": QUALIFIED, "value": "@openai:gpt-5.4-mini", "cfg": SAVED_CFG},
            # unchanged model in its own provider group -> saved provider
            {"groups": GROUPED, "value": "claude-sonnet-4.5", "cfg": SAVED_CFG},
            # no dropdown -> saved provider (model falls back to cfg.model)
            {"noSelect": True, "cfg": SAVED_CFG},
            # capture helper unavailable: qualified form of the saved model -> saved
            {"noCapture": True, "groups": UNGROUPED + [{"provider": None, "options": [{"value": "@anthropic:claude-sonnet-4.5"}]}],
             "value": "@anthropic:claude-sonnet-4.5", "cfg": SAVED_CFG},
            # capture helper unavailable: a different model -> ''
            {"noCapture": True, "groups": UNGROUPED, "value": "gpt-5.4-mini", "cfg": SAVED_CFG},
            # advanced-only edit for a custom endpoint: the option says custom:<slug> for the saved
            # model, but the saved provider is kept byte-for-byte (no provider rewrite)
            {"groups": [{"provider": "custom:backup", "options": [{"value": "@custom:backup:model-a:free"}]}],
             "value": "@custom:backup:model-a:free", "cfg": {"provider": "custom", "model": "model-a:free"}},
            # the saved model shown under another provider's group: unchanged model, saved provider kept
            # (same as before #9581; switching provider is the main Save's job)
            {"groups": [{"provider": "openrouter", "options": [{"value": "@openrouter:claude-sonnet-4.5"}]}],
             "value": "@openrouter:claude-sonnet-4.5", "cfg": SAVED_CFG},
            # OpenRouter ids that differ only in '-' vs '.' are different models: the identity check must use
            # the saved provider's rules when the value names no provider (no option provider -> '')
            {"groups": UNGROUPED + [{"provider": None, "options": [{"value": "anthropic/claude-3-5-sonnet"}]}],
             "value": "anthropic/claude-3-5-sonnet", "cfg": {"provider": "openrouter", "model": "anthropic/claude-3.5-sonnet"}},
        ]
        out = _run_node(cases)
        assert out["helperPresent"], "_mainAdvancedSaveProvider missing from panels.js"
        assert out["results"] == [
            "openai",
            "anthropic",
            "",
            "openai",
            "anthropic",
            "anthropic",
            "anthropic",
            "",
            "custom",
            "anthropic",
            "",
        ]

    def test_main_save_refreshes_the_dialog_config(self):
        """After a main Save the dialog reopens with the config just written; a stale response never wins."""
        driver = r"""
const fs = require('fs');
const panels = fs.readFileSync(process.argv[1], 'utf8');
const start = panels.search(/async function _refreshMainAdvancedConfig\s*\(/);
if(start < 0){ console.log(JSON.stringify({missing: true})); process.exit(0); }
let i = panels.indexOf('{', start), depth = 0;
while(i < panels.length){ const ch = panels[i]; if(ch === '{') depth++; else if(ch === '}'){ depth--; if(!depth) break; } i++; }
(0, eval)(panels.slice(start, i + 1));
const OLD = {provider: 'openai', model: 'gpt-5.4-mini'};
let binds = 0;
globalThis._bindMainAdvancedOptionsButton = () => { binds++; };
function reset(){
  binds = 0;
  Object.assign(globalThis, {_mainAdvancedConfig: OLD, _mainAdvancedConfigSeq: 0, _profileSwitchGeneration: 0,
                             S: {activeProfile: 'default'}});
  const pending = [], urls = [];
  globalThis.api = url => new Promise(resolve => { urls.push(url); pending.push(resolve); });
  return {pending, urls};
}
const main = name => ({main: {provider: name, model: name + '-model'}, tasks: []});
(async () => {
  const out = {};
  let r = reset(); let p = _refreshMainAdvancedConfig(); r.pending[0](main('anthropic')); await p;
  out.single = {urls: r.urls, cfg: globalThis._mainAdvancedConfig, binds};
  r = reset(); const p1 = _refreshMainAdvancedConfig(), p2 = _refreshMainAdvancedConfig();
  r.pending[1](main('newer')); await p2; r.pending[0](main('older')); await p1;
  out.out_of_order = globalThis._mainAdvancedConfig.provider;
  out.out_of_order_binds = binds;
  r = reset(); p = _refreshMainAdvancedConfig(); globalThis.S.activeProfile = 'beta'; r.pending[0](main('default-profile')); await p;
  out.profile_changed = globalThis._mainAdvancedConfig.provider;
  out.profile_changed_binds = binds;
  r = reset(); p = _refreshMainAdvancedConfig(); globalThis._profileSwitchGeneration += 1; r.pending[0](main('superseded')); await p;
  out.switch_generation = globalThis._mainAdvancedConfig.provider;
  r = reset(); p = _refreshMainAdvancedConfig(); globalThis._mainAdvancedConfigSeq += 1; r.pending[0](main('older-than-panel-load')); await p;
  out.newer_panel_load = globalThis._mainAdvancedConfig.provider;
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""
        proc = subprocess.run([NODE or "node", "-e", driver, str(PANELS_JS_PATH)], capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert not out.get("missing"), "_refreshMainAdvancedConfig missing from panels.js"
        # an accepted refresh re-binds the button (the panel load may have skipped enabling it); a discarded one doesn't
        assert out["single"] == {"urls": ["/api/model/auxiliary"], "cfg": {"provider": "anthropic", "model": "anthropic-model"}, "binds": 1}
        assert out["out_of_order_binds"] == 1 and out["profile_changed_binds"] == 0
        assert out["out_of_order"] == "newer", "a slower earlier refresh overwrote a newer one"
        assert out["profile_changed"] == "openai", "a refresh landed after the active profile changed"
        assert out["switch_generation"] == "openai", "a refresh landed across a profile switch"
        assert out["newer_panel_load"] == "openai", "a refresh overwrote a newer Settings-panel load"
        # the panel load takes a ticket too, so a refresh started before it can't overwrite it
        assert "const mainSeq=++_mainAdvancedConfigSeq;" in PANELS_JS
        assert "if(mainSeq===_mainAdvancedConfigSeq){" in PANELS_JS
        # both default-model writes in saveSettings refresh it after the write succeeds
        marker = "body.default_model_provider=modelState.model_provider||null;\n        if(typeof _refreshMainAdvancedConfig==='function') _refreshMainAdvancedConfig();"
        assert PANELS_JS.count(marker) == 2

    def test_main_save_uses_helper_and_aux_branch_unchanged(self):
        assert "function _mainAdvancedSaveProvider(modelSel,cfg)" in PANELS_JS
        assert (
            "const provider=isMain?_mainAdvancedSaveProvider(modelSel,cfg):"
            "(provSel?provSel.value:((cfg&&cfg.provider)||'auto'));"
        ) in PANELS_JS
        assert "isMain?((cfg&&cfg.provider)||'')" not in PANELS_JS


# ── Server side: the payload the fixed client sends persists a matching pair ──

@pytest.fixture
def _isolated_config(tmp_path, monkeypatch):
    old_cfg = dict(config.cfg)
    old_mtime = config._cfg_mtime
    old_cache = config._available_models_cache
    old_cache_ts = config._available_models_cache_ts

    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "model:\n  provider: anthropic\n  default: claude-sonnet-4.5\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "_get_config_path", lambda: Path(str(config_file)))
    config.cfg.clear()
    config.cfg.update({"model": {"provider": "anthropic", "default": "claude-sonnet-4.5"}})
    try:
        config._cfg_mtime = config_file.stat().st_mtime
    except OSError:
        config._cfg_mtime = 0.0
    config.invalidate_models_cache()

    yield config_file

    config.cfg.clear()
    config.cfg.update(old_cfg)
    config._cfg_mtime = old_mtime
    config._available_models_cache = old_cache
    config._available_models_cache_ts = old_cache_ts


def _persisted_model_block(config_file):
    return yaml.safe_load(config_file.read_text(encoding="utf-8"))["model"]


def test_fixed_payload_persists_selected_provider(_isolated_config):
    """provider='openai' + '@openai:gpt-5.4-mini' (fixed client) -> openai/gpt-5.4-mini."""
    set_hermes_default_model("@openai:gpt-5.4-mini", provider="openai", advanced={})
    block = _persisted_model_block(_isolated_config)
    assert block["provider"] == "openai"
    assert block["default"] == "gpt-5.4-mini"


def test_blank_provider_lets_server_resolve_owner(_isolated_config):
    """provider '' -> route maps to None -> the server resolves the model's owner."""
    set_hermes_default_model("@openai:gpt-5.4-mini", provider=None, advanced={})
    block = _persisted_model_block(_isolated_config)
    assert block["provider"] == "openai"
    assert block["default"] == "gpt-5.4-mini"


PAGE_ADVANCED = {"extra_body": {}, "api_key": "", "api_key_clear": False}


def _write_config(config_file, model_block):
    config_file.write_text(yaml.safe_dump({"model": model_block}), encoding="utf-8")
    config.cfg.clear()
    config.cfg.update({"model": dict(model_block)})
    config._cfg_mtime = config_file.stat().st_mtime
    config.invalidate_models_cache()


def test_switch_without_base_url_drops_previous_provider_url(_isolated_config):
    """The fixed page omits an untouched Base URL on a switch: the old provider's URL is dropped."""
    _write_config(_isolated_config, {"provider": "openai", "default": "gpt-5.4-mini", "base_url": "https://api.openai.com/v1"})
    set_hermes_default_model("claude-sonnet-4.5", provider="anthropic", advanced=dict(PAGE_ADVANCED))
    block = _persisted_model_block(_isolated_config)
    assert (block["provider"], block["default"]) == ("anthropic", "claude-sonnet-4.5")
    assert "base_url" not in block


def test_switch_with_shown_base_url_would_pin_it(_isolated_config):
    """Control: re-sending the shown URL on a switch pins it to the new provider (what the page used to send)."""
    _write_config(_isolated_config, {"provider": "openai", "default": "gpt-5.4-mini", "base_url": "https://api.openai.com/v1"})
    set_hermes_default_model(
        "claude-sonnet-4.5", provider="anthropic",
        advanced=dict(PAGE_ADVANCED, base_url="https://api.openai.com/v1"),
    )
    assert _persisted_model_block(_isolated_config).get("base_url") == "https://api.openai.com/v1"


def test_advanced_only_edit_keeps_saved_pair(_isolated_config):
    """Unchanged model + saved provider (common advanced-only edit) stays put."""
    set_hermes_default_model(
        "claude-sonnet-4.5", provider="anthropic", advanced={"extra_body": {"top_k": 5}}
    )
    block = _persisted_model_block(_isolated_config)
    assert block["provider"] == "anthropic"
    assert block["default"] == "claude-sonnet-4.5"
    assert block["extra_body"] == {"top_k": 5}
