"""#6919 (Gate RED fold) — a sibling provider's live model-picker option must
survive a reconcile for another provider.

The bug
-------
``_addLiveModelsToSelect()`` picks the target optgroup by ``data-provider`` OR by
a label substring, so a live ``openai`` row can be filed in the "OpenAI Codex"
group (``data-provider="openai-codex"``) while keeping its own
``data-provider="openai"``. The #6919 reconcile pruner then judged options by
GROUP membership only: a later ``openai-codex`` refresh treated that row as a
stale ``openai-codex`` model and removed it, although the ``openai-codex``
payload says nothing about what ``openai`` offers.

The contract
------------
An option with its own provider identity survives reconciliation for a sibling
provider, whichever group an earlier real shared add placed it in. The test
drives the REAL shared add/dedupe/prune functions extracted from
``static/ui.js``; only the DOM and the unchanged rendering callbacks are
stubbed. It holds on master (which never prunes) and after the repair.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")


def _extract_function_body(src: str, signature: str) -> str:
    """Return the source of a top-level function declaration via brace-balance."""
    idx = src.find(signature)
    if idx == -1:
        raise AssertionError(f"signature {signature!r} not found in source")
    open_idx = src.find("{", idx)
    if open_idx == -1:
        raise AssertionError(f"could not find opening brace after {signature!r}")
    depth = 0
    for i in range(open_idx, len(src)):
        c = src[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return src[idx : i + 1]
    raise AssertionError(f"unbalanced braces in {signature!r}")


_PREAMBLE = """
function _el(tag,attrs){
  const e={tagName:String(tag).toUpperCase(),dataset:{},children:[],title:'',value:'',textContent:'',
    appendChild(c){this.children.push(c);c.parentNode=this;c.parentElement=this;return c;},
    insertBefore(node,ref){const i=this.children.indexOf(ref);if(i<0){this.children.push(node);}else{this.children.splice(i,0,node);}node.parentNode=this;node.parentElement=this;return node;},
    removeChild(c){const i=this.children.indexOf(c);if(i>=0)this.children.splice(i,1);c.parentNode=null;c.parentElement=null;return c;}};
  if(attrs){for(const k in attrs){if(k!=='dataset') e[k]=attrs[k];}}
  if(attrs&&attrs.dataset) e.dataset=attrs.dataset;
  return e;
}
function _mk(value,title,dataset){return _el('option',{value:value,title:title||'',dataset:dataset||{}});}
function _makeSelect(groups,selectedValue){
  const sel={querySelectorAll(t){return t==='optgroup'?groups:[];}};
  Object.defineProperty(sel,'options',{get(){const out=[];for(const g of groups){for(const o of g.children) out.push(o);}return out;}});
  sel.value=selectedValue===null?'':String(selectedValue||'');
  Object.defineProperty(sel,'selectedIndex',{
    get(){const opts=sel.options;if(!sel.value)return -1;const i=opts.findIndex(o=>o.value===sel.value);return i>=0?i:-1;},
    set(v){if(v===null||v<0){sel.value='';return;}const opts=sel.options;sel.value=(opts[v]&&opts[v].value)||'';},
    configurable:true,
  });
  return sel;
}
let _dynamicModelLabels={};
const S={session:{}};
const window={_activeProvider:'openai-codex'};
const document={createElement(tag){return _el(tag);}};
function _sortModelPickerOptions(){}
function _modelStateForSelect(){return null;}
function _applyModelToDropdown(){return true;}
function syncModelChip(){}
function _getOptionProviderId(opt){
  if(!opt) return '';
  if(opt.dataset&&opt.dataset.provider) return opt.dataset.provider;
  const g=opt.parentElement;
  if(g&&g.dataset&&g.dataset.provider) return g.dataset.provider;
  return '';
}
"""

# The shared add/dedupe/prune consumer. ``_dropStaleLiveModelOptions`` is the
# #6919 pruner; the pre-#6919 add never calls it, so its absence is tolerated to
# keep this contract runnable against a tree that predates the pruner.
_FUNCTIONS = (
    "_modelPickerOptionIdentity",
    "_deduplicateModelPickerOptions",
    "_dropStaleLiveModelOptions",
    "_addLiveModelsToSelect",
)
_OPTIONAL = {"_dropStaleLiveModelOptions"}


def _replay(scenario: str) -> dict:
    if NODE is None:
        pytest.skip("node not on PATH")
    ui = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
    parts = []
    for name in _FUNCTIONS:
        signature = f"function {name}("
        if signature not in ui and name in _OPTIONAL:
            continue
        parts.append(_extract_function_body(ui, signature))
    completed = subprocess.run(
        [NODE, "-e", _PREAMBLE + "\n".join(parts) + "\n" + scenario],
        cwd=REPO,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    return json.loads(completed.stdout)


@pytest.mark.parametrize("layout", ["alias-group", "separate-group"])
def test_sibling_provider_live_option_survives_reconcile(layout):
    """A live ``openai`` row placed by a real shared add (into the "OpenAI
    Codex" group by label match, or into its own group) must still be offered
    after an authoritative ``openai-codex`` reconcile that does not list it."""
    result = _replay(f"""
const LAYOUT={json.dumps(layout)};
const codex=_el('optgroup',{{label:'OpenAI Codex',dataset:{{provider:'openai-codex'}}}});
codex.appendChild(_mk('codex-selected','',{{provider:'openai-codex'}}));
const own=_el('optgroup',{{label:'OpenAI',dataset:{{provider:'openai'}}}});
const groups=LAYOUT==='separate-group'?[own,codex]:[codex];
const sel=_makeSelect(groups,'codex-selected');
_addLiveModelsToSelect('openai',[{{id:'orchard-openai',label:'Orchard OpenAI'}}],sel);
const placed=sel.options.find(o=>o.value==='orchard-openai');
const before=placed?{{provider:placed.dataset.provider,group:placed.parentElement.dataset.provider}}:null;
_addLiveModelsToSelect('openai-codex',[{{id:'orchard-codex',label:'Orchard Codex'}}],sel,{{reconcile:true}},true);
process.stdout.write(JSON.stringify({{
  before:before,
  after:sel.options.map(o=>({{value:o.value,provider:o.dataset.provider,group:o.parentElement.dataset.provider}})),
}}));
""")
    expected_group = "openai" if layout == "separate-group" else "openai-codex"
    assert result["before"] == {"provider": "openai", "group": expected_group}, (
        "setup: the real shared add must file the sibling row where this layout "
        f"puts it — got {result['before']}"
    )
    after = {o["value"]: o for o in result["after"]}
    assert "orchard-openai" in after and after["orchard-openai"]["provider"] == "openai", (
        "an openai-codex reconcile must not remove a live option that carries its "
        f"own openai provider identity — got {result['after']}"
    )
    assert "codex-selected" in after, "the selected option must survive"
    assert "orchard-codex" in after, "the fresh openai-codex payload must be added"
