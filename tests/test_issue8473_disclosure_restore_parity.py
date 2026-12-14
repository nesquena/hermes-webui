"""#8286 / #8473 — paridade de restauração de disclosure entre master e o conserto.

O gate do PR #8473 pediu duas coisas que uma suíte só-conserto não entrega:

1. uma cerca de REGRESSÃO que passe no master e falhe no candidato antes do
   conserto (o snapshot booleano legado `false` = card fechado);
2. uma cerca do CONSERTO em si que falhe COMPORTAMENTALMENTE no master — e não
   por helper ausente ou fixture quebrada.

Por isso este arquivo é separado de `test_thinking_tail_follow.py`: aquele
harness aborta quando um helper novo não existe (bom contra espelhos, ruim para
rodar no master). Aqui só se usam funções presentes nos DOIS braços, e o mesmo
programa roda contra qualquer `ui.js`:

    WEBUI_UI_JS=/caminho/para/ui.js python -m pytest \
        tests/test_issue8473_disclosure_restore_parity.py -q

Sem `WEBUI_UI_JS`, mede o `static/ui.js` do repositório.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
UI_JS = Path(os.environ.get("WEBUI_UI_JS", str(ROOT / "static" / "ui.js")))

# Só helpers que existem no master congelado E no conserto.
_HELPERS = [
    "_worklogDetailTextKey",
    "_worklogDetailBaseKey",
    "_worklogDetailDisclosureIsOpen",
    "_setWorklogDetailDisclosureOpen",
    "_worklogDetailScrollableBody",
    "_worklogDetailDisclosureKeyForElement",
    "_worklogDetailBodyAtTail",
    "_bindThinkingTailFollow",
    "_thinkingRowIsLive",
    "_captureWorklogDetailDisclosureState",
    "_restoreWorklogDetailDisclosureState",
]

# Existem no conserto, não no master congelado: carregadas só quando presentes.
_OPTIONAL = ["_thinkingCardText", "_worklogDetailTurnScope"]

_PROGRAM = r"""
const fs=require('fs');
const src=fs.readFileSync(process.env.WEBUI_UI_JS,'utf8');
function extractFunc(name){
  const start=src.indexOf('function '+name+'(');
  if(start<0) throw new Error('helper ausente: '+name);
  const open=src.indexOf('{',start);
  let depth=0,i=open;
  for(;i<src.length;i++){
    if(src[i]==='{') depth++;
    else if(src[i]==='}'){ depth--; if(depth===0) break; }
  }
  return src.slice(start,i+1);
}
const sel=src.match(/^const _worklogDetailDisclosureSelector=.*$/m);
if(!sel) throw new Error('selector ausente');
eval(sel[0].replace('const _worklogDetailDisclosureSelector','var _worklogDetailDisclosureSelector'));
__HELPERS__.split(',').filter(Boolean).forEach(n=>(0,eval)(extractFunc(n)));
// Opcionais: existem no conserto, não no master — o harness roda nos dois.
__OPTIONAL__.split(',').filter(Boolean).forEach(n=>{
  if(src.indexOf('function '+n+'(')>=0) (0,eval)(extractFunc(n));
});
var S={session:{session_id:'s1'}};
const _THINKING_TAIL_STICK_PX=4;

function el(tag,classes){
  const cls=new Set(classes||[]);
  const e={tag,children:[],parentElement:null,_attrs:{},_listeners:{},
    classList:{add:c=>cls.add(c),remove:c=>cls.delete(c),contains:c=>cls.has(c),
      toggle:(c,v)=>{v?cls.add(c):cls.delete(c);}},
    getAttribute(k){return this._attrs[k]===undefined?null:this._attrs[k];},
    setAttribute(k,v){this._attrs[k]=String(v);},
    removeAttribute(k){delete this._attrs[k];},
    matches(sel){return sel.split(',').some(s=>{const t=s.trim(); return t.charAt(0)==='.'?cls.has(t.slice(1)):this.tag===t;});},
    closest(sel){
      let n=this;
      while(n){ if(sel.split(',').some(p=>n.matches(p))) return n; n=n.parentElement; }
      return null;
    },
    querySelector(sel){return this.querySelectorAll(sel)[0]||null;},
    querySelectorAll(sel){
      const want=sel.split(',').map(s=>s.trim());
      const out=[];
      const walk=n=>{n.children.forEach(c=>{if(want.some(w=>c.matches(w))) out.push(c); walk(c);});};
      walk(this);
      return out;
    },
    appendChild(c){this.children.push(c); c.parentElement=this; return c;},
    addEventListener(ev,fn){(this._listeners[ev]=this._listeners[ev]||[]).push(fn);},
  };
  return e;
}
function makeCard(text,opened,scrollTop,scrollHeight,_tailFollow){
  const row=el('div',['agent-activity-thinking']);
  const card=el('div',['thinking-card']); if(opened) card.classList.add('open');
  const body=el('div',['thinking-card-body']);
  const pre=el('pre'); pre.textContent=text;
  body.appendChild(pre); card.appendChild(body); row.appendChild(card);
  body.clientHeight=200; body.scrollHeight=scrollHeight; body.scrollTop=scrollTop;
  return {row,card,body,pre};
}
const out={};

// ── P1 (cerca do conserto): o card assentado recupera o offset salvo ──
{
  const live=makeCard('passos de raciocinio\nsegunda linha\nfim',true,800,1000);
  live.row.setAttribute('data-live-thinking-row','1');
  live.row.setAttribute('data-thinking-key','thinking::stream_1');
  _bindThinkingTailFollow(live.body,true);
  const state=_captureWorklogDetailDisclosureState(live.row);

  const settled=makeCard('passos de raciocinio\nsegunda linha\nfim',true,0,1400);
  // sem data-thinking-key: a chave do stream se perde no assentamento
  _restoreWorklogDetailDisclosureState(settled.row,state);
  out.p1_scroll=settled.body.scrollTop;
  out.p1_open=settled.card.classList.contains('open');
}

// ── P2 (cerca de regressão): booleano legado `false` fecha o card ──
{
  const live=makeCard('raciocinio legado\noutra linha',true,300,1000);
  live.row.setAttribute('data-live-thinking-row','1');
  live.row.setAttribute('data-thinking-key','thinking::k1');
  const state=_captureWorklogDetailDisclosureState(live.row);
  let key=null;
  for(const k of Array.from(state.keys())){
    if(typeof k==='string' && k.charAt(0)!=='_'){ key=k; state.set(k,false); }
  }
  out.p2_key_found=!!key;
  out.p2_key_present=key?state.has(key):false;

  const settled=makeCard('raciocinio legado\noutra linha',true,0,1400);
  settled.row.setAttribute('data-thinking-key','thinking::k1'); // mesma chave: só o valor mudou
  _restoreWorklogDetailDisclosureState(settled.row,state);
  out.p2_open=settled.card.classList.contains('open');
}

console.log(JSON.stringify(out));
"""


def _program(ui_js: Path | None = None) -> str:
    src = (ui_js or UI_JS).read_text(encoding="utf-8")
    parts = []
    for name in _HELPERS:
        m = re.search(rf"^function {re.escape(name)}\(", src, re.M)
        if not m:
            raise AssertionError(f"helper ausente em {ui_js or UI_JS}: {name}")
        i = src.index("{", m.end())
        depth, j = 0, i
        while j < len(src):
            if src[j] == "{":
                depth += 1
            elif src[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        parts.append(src[m.start():j + 1])
    return (_PROGRAM
            .replace("__HELPERS__", json.dumps(",".join(_HELPERS)))
            .replace("__OPTIONAL__", json.dumps(",".join(_OPTIONAL))))


def _run_scenarios(ui_js: Path | None = None) -> dict:
    assert NODE, "node é obrigatório"
    target = Path(ui_js or UI_JS)
    env = os.environ.copy()
    env["WEBUI_UI_JS"] = str(target)
    r = subprocess.run([NODE, "-"], input=_program(target), text=True,
                       capture_output=True, env=env, timeout=60, check=False)
    assert r.returncode == 0, f"harness falhou: {r.stderr[-800:]}"
    return json.loads(r.stdout)


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_settled_card_recovers_scroll_after_key_loss():
    out = _run_scenarios()
    assert out["p1_open"] is True
    assert out["p1_scroll"] == 800, (
        "card assentado perdeu o offset salvo: no master o valor é 0 (a chave do "
        "stream não existe mais), no conserto é o offset capturado"
    )


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_legacy_boolean_false_snapshot_still_closes_the_card():
    out = _run_scenarios()
    assert out["p2_key_found"] is True
    assert out["p2_key_present"] is True
    assert out["p2_open"] is False, (
        "snapshot booleano legado (false = fechado) foi ignorado e o card "
        "reconstruído ficou aberto"
    )
