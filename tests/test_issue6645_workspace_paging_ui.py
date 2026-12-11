"""Exercise directory paging state with the production browser functions."""
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / 'static' / 'workspace.js').read_text(encoding='utf-8')


def test_page_ownership_and_refresh():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is unavailable')
    functions = SOURCE[SOURCE.index('const _dirListCursors='):SOURCE.index('async function loadDir(')]
    program = '''
const S={session:{session_id:'s'},currentDir:'.',_dirCache:{}};
let _wsTreeGen=1, requests=[], replies=[];
function renderFileTree(){}
function showToast(){throw new Error('unexpected toast');}
function _workspaceRouteForPath(path,kind,opts){return opts.cursor||'first';}
function api(url){requests.push(url);return new Promise(resolve=>replies.push(resolve));}
''' + functions + '''
(async()=>{
  _storeDirListing('.',{entries:[{path:'a'}],cursor:'next'});
  const loading=_loadMoreDir('.');
  replies.shift()({entries:[{path:'a'},{path:'b'}],cursor:null});
  await loading;
  if(S.entries.map(x=>x.path).join(',')!=='a,b') throw Error('append or deduplication failed');
  _storeDirListing('.',{entries:[{path:'a'}],cursor:'next'});
  const stale=_loadMoreDir('.');
  S._dirCache={};
  replies.shift()({entries:[{path:'stale'}],cursor:null});
  await stale;
  if(S._dirCache['.']) throw Error('stale page published');
  S._dirWanted['.']=3;
  const refill=_refetchDirListing('.');
  replies.shift()({entries:[{path:'a'},{path:'b'}],cursor:'next'});
  await Promise.resolve();
  replies.shift()({entries:[{path:'c'}],cursor:null});
  await refill;
  if(S.entries.length!==3||S._dirWanted['.']) throw Error('refill failed');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    result = subprocess.run([node, '-e', program], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
