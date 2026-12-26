"""A Skills search must show matching skills inside collapsed categories.

Runs the real renderSkills/_toggleCatCollapse from static/panels.js under node
with a minimal DOM.
"""
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PANELS_JS = (REPO_ROOT / "static" / "panels.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _extract_function(src: str, name: str) -> str:
    start = src.find(f"function {name}(")
    assert start >= 0, f"{name} not found"
    open_brace = src.find("{", src.find(")", start))
    depth = 0
    for idx in range(open_brace, len(src)):
        if src[idx] == "{":
            depth += 1
        elif src[idx] == "}":
            depth -= 1
            if depth == 0:
                return src[start: idx + 1]
    raise AssertionError(f"{name} closing brace not found")


_HARNESS = r"""
'use strict';
function makeEl(){
  const el = { value:'', style:{ display:'' }, dataset:{}, children:[], className:'', _html:'',
    addEventListener(){}, append(...kids){ this.children.push(...kids); }, appendChild(kid){ this.children.push(kid); },
    get classList(){ const self = this; return {
      contains(c){ return String(self.className).split(/\s+/).includes(c); },
      toggle(c, on){ const parts = String(self.className).split(/\s+/).filter(p => p && p !== c);
        if (on) parts.push(c); self.className = parts.join(' '); } }; },
    querySelector(sel){ if (sel === '.cat-chevron') return { style:{} };
      return this.children.find(k => k.classList.contains(sel.slice(1))) || null; },
    querySelectorAll(sel){ return this.children.filter(k => k.classList.contains(sel.slice(1))); } };
  Object.defineProperty(el, 'innerHTML', { get(){ return this._html; }, set(v){ this._html = v; this.children = []; } });
  return el;
}
const els = { skillsList: makeEl(), skillsSearch: makeEl() };
const document = { createElement(){ return makeEl(); },
  querySelectorAll(sel){ return els.skillsList.querySelectorAll(sel); } };
function $(id){ return els[id] || null; }
function li(){ return ''; }
function t(k){ return k; }
function esc(s){ return String(s); }
function toggleSkill(){}
function openSkill(){}
let _collapsedCats = new Set();
let _skillsData = null;
__FUNCS__
function visible(){
  const out = {};
  for (const sec of els.skillsList.children) {
    const cat = sec.children[0].dataset.cat;
    out[cat] = sec.children.slice(1).filter(el => el.style.display !== 'none').map(el => el.children[1].textContent);
  }
  return out;
}
const skills = [
  { name:'pdf-tools', description:'Work with PDFs', category:'docs' },
  { name:'xlsx', description:'Spreadsheets', category:'docs' },
  { name:'git-helper', description:'Git workflows', category:'dev' },
];
_skillsData = skills;
const out = {};
_collapsedCats.add('docs');
renderSkills(skills);
out.collapsedNoQuery = visible();
els.skillsSearch.value = 'pdf';
filterSkills();
out.collapsedWithQuery = visible();
_toggleCatCollapse('docs');
out.afterHeaderClickWhileSearching = visible();
out.persistedAfterClick = [..._collapsedCats];
_toggleCatCollapse('docs');
out.afterSecondClick = visible();
els.skillsSearch.value = '';
filterSkills();
out.afterClear = visible();
process.stdout.write(JSON.stringify(out));
"""


def _run() -> dict:
    if NODE is None:
        pytest.skip("node not on PATH")
    funcs = "\n".join(_extract_function(PANELS_JS, n) for n in ("_toggleCatCollapse", "renderSkills", "filterSkills"))
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as handle:
        handle.write(_HARNESS.replace("__FUNCS__", funcs))
        path = Path(handle.name)
    try:
        result = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=20, cwd=str(REPO_ROOT))
    finally:
        path.unlink(missing_ok=True)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_collapsed_category_hides_its_skills_without_a_query():
    out = _run()
    assert out["collapsedNoQuery"] == {"dev": ["git-helper"], "docs": []}


def test_search_shows_matches_inside_a_collapsed_category():
    out = _run()
    assert out["collapsedWithQuery"] == {"docs": ["pdf-tools"]}


def test_header_click_during_search_collapses_what_is_shown():
    out = _run()
    assert out["afterHeaderClickWhileSearching"] == {"docs": []}
    assert out["persistedAfterClick"] == ["docs"]
    assert out["afterSecondClick"] == {"docs": ["pdf-tools"]}


def test_clearing_the_search_restores_the_saved_collapse_state():
    out = _run()
    assert out["afterClear"] == {"dev": ["git-helper"], "docs": ["pdf-tools", "xlsx"]}
