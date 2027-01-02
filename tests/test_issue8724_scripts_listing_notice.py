"""Regression coverage for #8724: visible partial/skipped Scripts listings."""
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PANELS = (ROOT / "static" / "panels.js").read_text(encoding="utf-8")


def _extract(source, marker):
    start = source.index(marker)
    brace = source.index("{", start)
    depth = 0
    in_string = None
    escaped = False
    for pos in range(brace, len(source)):
        ch = source[pos]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_string:
                in_string = None
            continue
        if ch in "'`\"":
            in_string = ch
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[start:pos + 1]
    raise AssertionError("unbalanced extraction")


def _helpers():
    return "\n".join(
        _extract(PANELS, marker)
        for marker in (
            "function _scriptsOwnerKey(",
            "function _scriptsReplyIsCurrent(",
            "async function loadScriptsList(",
            "function _renderScriptItem(",
            "function _formatScriptSize(",
        )
    )


def _run_case(payload):
    script = (r'''
const box={innerHTML:'',style:{},hidden:false,setAttribute(){},textContent:''};
function $(id){return id==='scriptsList'?box:null}
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function t(key,...args){const values={
 scripts_listing_incomplete:'Listing incomplete — some scripts may be missing.',
 scripts_listing_hardlinked_skipped:'Hardlinked files skipped: {0}',
 scripts_empty:'No scripts in this profile yet.'
};return String(values[key]||key).replace(/\{(\d+)\}/g,(m,i)=>String(args[Number(i)]??m))}
let S={activeProfile:'default'};
let _scriptsInvalidateSeq=0,_scriptsRequestSeq=0;
let _scriptsLastDir=null;
async function api(){return PAYLOAD}
''' + _helpers() + r'''
(async()=>{
 await loadScriptsList(false,false);
 console.log(JSON.stringify({html:box.innerHTML}));
})();
''').replace('PAYLOAD', json.dumps(payload))
    proc = subprocess.run(['node', '-e', script], text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    return json.loads(proc.stdout.strip())['html']


def test_partial_empty_listing_shows_notice_before_empty_state():
    html = _run_case({'exists': True, 'directory': '/tmp/scripts', 'scripts': [], 'truncated': True})
    notice = html.index('Listing incomplete')
    empty = html.index('No scripts in this profile yet')
    assert 'scripts-listing-notice' in html
    assert notice < empty


def test_partial_nonempty_listing_keeps_notice_and_rows():
    html = _run_case({
        'exists': True,
        'directory': '/tmp/scripts',
        'scripts': [{'name': 'job.py', 'description': 'demo', 'size': 12}],
        'truncated': True,
        'skipped_hardlinked': 2,
    })
    assert 'Listing incomplete' in html
    assert 'Hardlinked files skipped: 2' in html
    assert 'job.py' in html
    assert html.index('scripts-listing-notice') < html.index('job.py')


def test_hardlink_skip_count_is_visible_even_when_listing_is_complete():
    html = _run_case({
        'exists': True,
        'directory': '/tmp/scripts',
        'scripts': [{'name': 'job.py', 'size': 12}],
        'truncated': False,
        'skipped_hardlinked': 1,
    })
    assert 'Hardlinked files skipped: 1' in html


def test_complete_unskipped_listing_has_no_notice():
    html = _run_case({
        'exists': True,
        'directory': '/tmp/scripts',
        'scripts': [{'name': 'job.py', 'size': 12}],
        'truncated': False,
        'skipped_hardlinked': 0,
    })
    assert 'scripts-listing-notice' not in html


def test_styles_and_locale_keys_exist():
    css = (ROOT / 'static' / 'style.css').read_text(encoding='utf-8')
    i18n = (ROOT / 'static' / 'i18n.js').read_text(encoding='utf-8')
    assert '.scripts-listing-notice' in css
    assert i18n.count('scripts_listing_incomplete:') == 15
    assert i18n.count('scripts_listing_hardlinked_skipped:') == 15
