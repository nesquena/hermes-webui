"""Exercise directory paging state with the production browser functions."""
from pathlib import Path
import json
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / 'static' / 'workspace.js').read_text(encoding='utf-8')
NODE = shutil.which('node')


@pytest.mark.parametrize('is_escape', [False, True])
def test_load_more_deduplicates_and_drops_stale_results(is_escape):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is unavailable')
    functions = SOURCE[SOURCE.index('const _dirListCursors='):SOURCE.index('async function loadDir(')]
    normalize = SOURCE[SOURCE.index('function _normalizeWorkspaceRelPath('):SOURCE.index('function _isSameOrChildPath(')]
    routes = SOURCE[SOURCE.index('function _workspaceRouteForPath('):SOURCE.index('async function authorizeWorkspaceEscapeNavigation(')]
    program = '''
const S={session:{session_id:'s'},currentDir:'.',_dirCache:{}};
let _wsTreeGen=1, requests=[], replies=[];
function renderFileTree(){}
function showToast(){throw new Error('unexpected toast');}
function _workspaceEscapeGrantForPath(){return ESCAPE?{token:'grant'}:null;}
function api(url){requests.push(url);return new Promise(resolve=>replies.push(resolve));}
''' + normalize + routes + functions + '''
(async()=>{
  _storeDirListing('.',{entries:[{path:'a'}],cursor:'next +/'});
  const loading=_loadMoreDir('.');
  const url=new URL(requests[0],'http://example.test');
  if(url.searchParams.get('cursor')!=='next +/'||url.pathname!==(ESCAPE?'/api/escape/list':'/api/list')) throw Error('cursor did not reach the list route');
  replies.shift()({entries:[{path:'a'},{path:'b'}],cursor:null});
  await loading;
  if(S.entries.map(x=>x.path).join(',')!=='a,b') throw Error('append or deduplication failed');
  _storeDirListing('.',{entries:[{path:'a'}],cursor:'next'});
  const stale=_loadMoreDir('.');
  S._dirCache={};
  replies.shift()({entries:[{path:'stale'}],cursor:null});
  await stale;
  if(S._dirCache['.']) throw Error('stale page published');

})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    result = subprocess.run([node, '-e', program.replace('ESCAPE', 'true' if is_escape else 'false')], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('path', ['.', 'folder'])
def test_rejected_cursor_keeps_listing_when_reload_fails(path):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is unavailable')
    functions = SOURCE[SOURCE.index('const _dirListCursors='):SOURCE.index('async function loadDir(')]
    program = '''
const S={session:{session_id:'s'},currentDir:'.',_dirCache:{}};
let _wsTreeGen=1, calls=0, notices=[];
function renderFileTree(){}
function showToast(message){notices.push(message);}
function _workspaceRouteForPath(path,kind,opts){return opts.cursor||'first';}
async function api(){
  calls++;
  if(calls===1) throw Object.assign(new Error('expired'),{status:400});
  if(calls===2) throw new Error('offline');
  if(calls===3) throw Object.assign(new Error('expired'),{status:400});
  return {entries:[{path:'replacement'}],cursor:null};
}
''' + functions + '''
(async()=>{
  const path=PATH;
  _storeDirListing('.',{entries:[{path:'root'}]});
  const root=S.entries;
  _storeDirListing(path,{entries:[{path:'kept'}],cursor:'old'});
  const original=S._dirCache[path];
  await _loadMoreDir(path);
  if(S._dirCache[path]!==original||original[0].path!=='kept'||_dirListCursors.get(original)!=='old') throw Error('failed reload lost listing or retry');
  if(path==='.'&&S.entries!==original) throw Error('root listing changed');
  if(path!=='.'&&S.entries!==root) throw Error('nested listing replaced root');
  if(notices.join(',')!=='offline') throw Error('missing reload error');
  await _loadMoreDir(path);
  if(S._dirCache[path][0].path!=='replacement'||_dirListCursors.get(S._dirCache[path])) throw Error('retry did not publish replacement');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''.replace('PATH', repr(path))
    result = subprocess.run([node, '-e', program], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('scenario', ['open', 'workspace-switch'])
def test_artifact_lookup_pages_and_respects_workspace_switch(scenario):
    if not NODE:
        pytest.skip('Node is unavailable')
    start = SOURCE.index('async function _workspacePathExists(')
    end = SOURCE.index('\n}\n', start) + 2
    open_start = SOURCE.index('async function openArtifactPath(')
    open_end = SOURCE.index('\n}\n', open_start) + 2
    program = """
const S={session:{session_id:'s',workspace:'/ws'}};
let _artifactClickGen=0, _previewOpenGen=0, _wsTreeGen=0, calls=[], opened=0;
function _previewOpenOwned(gen,sid,wsgen){return gen===_previewOpenGen&&sid===S.session.session_id&&wsgen===_wsTreeGen;}
function switchWorkspacePanelTab(){}
function setStatus(){throw Error('artifact reported an error');}
function t(key){return key;}
function _setWorkspacePanelDismissed(){}
function ensureWorkspacePreviewVisible(){}
async function openFile(){opened++;return true;}
async function api(url){
  calls.push(url);
  if(calls.length===1){if(SCENARIO==='workspace-switch')_wsTreeGen++;return {entries:[{name:'first'}],cursor:'next +/'};}
  return {entries:[{name:'target.txt',path:'dir/target.txt'}],cursor:null};
}
""" + SOURCE[start:end] + SOURCE[open_start:open_end] + """
(async()=>{
  const result=await openArtifactPath('/ws/dir/target.txt');
  if(SCENARIO==='workspace-switch'){
    if(result||calls.length!==1||opened) throw Error('stale click continued');
  }else if(!result||calls.length!==2||!calls[1].includes('cursor=next%20%2B%2F')||opened!==1){
    throw Error('later file was not opened with its escaped cursor');
  }
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    result = subprocess.run([NODE, '-e', program.replace('SCENARIO', json.dumps(scenario))], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('failed_path', ['.', 'folder'])
def test_failed_refill_keeps_loaded_pages_usable(failed_path):
    if not NODE:
        pytest.skip('Node is unavailable')
    paging = SOURCE[SOURCE.index('const _dirListCursors='):SOURCE.index('function refreshWorkspacePanel(')]
    script = '''
const S={session:{session_id:'sid',workspace:'/workspace'},currentDir:'.',_dirCache:{},_expandedDirs:new Set(['folder'])};
let _wsTreeGen=0, renders=0;
function _restoreExpandedDirs(){}
function _workspaceRouteForPath(path,kind,opts={}){return path+':'+(opts.cursor||'first');}
function _workspaceEscapeGrantForPath(){return null;}
function renderBreadcrumb(){}
function renderFileTree(){renders++;}
function renderSessionArtifacts(){}
function _refreshGitBadge(){}
function refreshOpenPreviewIfMutated(){}
function showToast(){}
function t(key){return key;}
async function api(route){
  const [path,cursor]=route.split(':');
  if(cursor==='old') return {entries:[{path:'added'}],cursor:null};
  if(path===FAILED){
    if(cursor==='first') return {entries:[{path:'new0'}],cursor:'second'};
    throw Error('offline');
  }
  return {entries:[{path:'other'}],cursor:null};
}
''' + paging + '''
(async()=>{
  _dirWantedScope='sid\\n0';
  const old=[{path:'old0'},{path:'old1'}];
  _storeDirListing(FAILED,{entries:old,cursor:'old'});
  await loadDir('.', {preservePreview:true});
  if(S._dirCache[FAILED]!==old||_dirListCursors.get(old)!=='old') throw Error('refresh lost usable listing');
  if(FAILED==='folder'&&renders!==2) throw Error('failed expanded refill interrupted the refresh');
  await _loadMoreDir(FAILED);
  if(S._dirCache[FAILED].length!==3) throw Error('load more no longer works');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    script = script.replace('FAILED', json.dumps(failed_path))
    result = subprocess.run([NODE, '-e', script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('first', ['load-more', 'refresh'])
def test_load_more_and_nested_refresh_do_not_overwrite_each_other(first):
    if not NODE:
        pytest.skip('Node is unavailable')
    functions = SOURCE[SOURCE.index('const _dirListCursors='):SOURCE.index('function refreshWorkspacePanel(')]
    script = '''
const S={session:{session_id:'s'},currentDir:'folder',_dirCache:{},_expandedDirs:new Set()};
let _wsTreeGen=1, requests=[], resolveNext;
const nextRequest=new Promise(resolve=>{resolveNext=resolve;});
function _workspaceRouteForPath(path,kind,opts={}){return opts.cursor||'first';}
function api(cursor){return new Promise(resolve=>{requests.push({cursor,resolve});if(requests.length===3)resolveNext();});}
function renderBreadcrumb(){}
function renderFileTree(){}
function refreshOpenPreviewIfMutated(){}
function _workspaceEscapeGrantForPath(){return null;}
''' + functions + '''
(async()=>{
  _dirWantedScope='s\\n1';
  _storeDirListing('folder',{entries:[{path:'old0'}],cursor:'next'});
  const more=_loadMoreDir('folder');
  const refresh=loadDir('folder',{preservePreview:true});
  const extra=requests.find(r=>r.cursor==='next');
  const initial=requests.find(r=>r.cursor==='first');
  if(!extra||!initial) throw Error('both requests did not start');
  if(FIRST==='load-more'){
    extra.resolve({entries:[{path:'extra'}],cursor:null});
    await more;
    initial.resolve({entries:[{path:'fresh0'}],cursor:'next'});
    if(!await Promise.race([nextRequest.then(()=>true),refresh.then(()=>false)])) throw Error('refresh overwrote the newly loaded page');
    requests[2].resolve({entries:[{path:'extra'}],cursor:null});
    await refresh;
    if(S.entries.length!==2||S.entries[1].path!=='extra') throw Error('refresh overwrote the newly loaded page');
  }else{
    initial.resolve({entries:[{path:'fresh0'}],cursor:'next'});
    await refresh;
    extra.resolve({entries:[{path:'stale'}],cursor:null});
    await more;
    if(S.entries.length!==1||S.entries[0].path!=='fresh0'||_dirListCursors.get(S.entries)!=='next') throw Error('stale load-more overwrote the refresh');
  }
})().catch(e=>{console.error(e);process.exitCode=1;});
'''.replace('FIRST', json.dumps(first))
    result = subprocess.run([NODE, '-e', script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def _check_hidden_expanded_folder_refills_only_after_parent_reopens():
    if not NODE:
        pytest.skip('Node is unavailable')
    ui = (ROOT / 'static' / 'ui.js').read_text(encoding='utf-8')
    end = ui.index('}else if(isExternalLink){', ui.index('function _renderTreeItems('))
    start = ui.rindex('    if(isDirLike){', 0, end)
    expand_handler = ui[start:end] + '}'
    functions = SOURCE[SOURCE.index('const _dirListCursors='):SOURCE.index('function refreshWorkspacePanel(')]
    script = '''
const S={session:{session_id:'s'},currentDir:'.',_dirCache:{},_expandedDirs:new Set(['parent/child'])};
let _wsTreeGen=1, calls=[], renders=[];
function _restoreExpandedDirs(){}
function _saveExpandedDirs(){}
function _bindWorkspaceMoveDropTarget(){}
function _bindWorkspaceOsUploadDropTarget(){}
function _workspaceEscapeGrantForPath(){return null;}
function _workspaceRouteForPath(path,kind,opts={}){return path+':'+(opts.cursor||'first');}
async function api(route){
  calls.push(route);
  if(route==='.:first') return {entries:[{path:'parent'}],cursor:null};
  if(route==='parent:first') return {entries:[{path:'parent/child'}],cursor:null};
  if(route==='parent/child:first') return {entries:[{path:'parent/child/0'}],cursor:'next'};
  if(route==='parent/child:next') return {entries:[{path:'parent/child/1'}],cursor:null};
  throw Error('unexpected route '+route);
}
function renderBreadcrumb(){}
function renderFileTree(){renders.push((S._dirCache['parent/child']||[]).length);}
function refreshOpenPreviewIfMutated(){}
function _refreshGitBadge(){}
''' + functions + '''
(async()=>{
  _dirWantedScope='s\\n1';
  _storeDirListing('parent',{entries:[{path:'parent/child'}]});
  _storeDirListing('parent/child',{entries:[{path:'parent/child/0'},{path:'parent/child/1'}],cursor:'next'});
  await loadDir('.',{preservePreview:true});
  if(calls.some(route=>route.startsWith('parent/child:'))) throw Error('refresh fetched hidden child');
  calls=[]; renders=[];
  const item={path:'parent'}, el={}, isDirLike=true, isReadOnlyEscape=false;
''' + expand_handler + '''
  await el.onclick({stopPropagation(){}});
  if(calls.slice().sort().join(',')!==['parent:first','parent/child:first','parent/child:next'].sort().join(',')) throw Error('reopening did not refill the visible child: '+calls);
  if(S._dirCache['parent/child'].length!==2) throw Error('reopening lost loaded child entries');
  if(renders.length!==1||renders[0]!==2) throw Error('tree rendered before the child finished refilling');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    result = subprocess.run([NODE, '-e', script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('first', ['a', 'b'])
def test_overlapping_sibling_expansions_keep_each_folder_owned(first):
    if not NODE:
        pytest.skip('Node is unavailable')
    ui = (ROOT / 'static' / 'ui.js').read_text(encoding='utf-8')
    end = ui.index('}else if(isExternalLink){', ui.index('function _renderTreeItems('))
    start = ui.rindex('    if(isDirLike){', 0, end)
    expand_handler = ui[start:end] + '}'
    functions = SOURCE[SOURCE.index('const _dirListCursors='):SOURCE.index('function refreshWorkspacePanel(')]
    script = '''
const S={session:{session_id:'s'},currentDir:'.',_dirCache:{},_expandedDirs:new Set()};
let _wsTreeGen=1, requests=[];
function _workspaceRouteForPath(path){return path;}
function api(path){return new Promise(resolve=>requests.push({path,resolve}));}
function _saveExpandedDirs(){}
function _bindWorkspaceMoveDropTarget(){}
function _bindWorkspaceOsUploadDropTarget(){}
function renderFileTree(){}
''' + functions + '''
function row(path){
  const item={path}, el={}, isDirLike=true, isReadOnlyEscape=false;
''' + expand_handler + '''
  return el;
}
(async()=>{
  const a=row('a'), b=row('b'), event={stopPropagation(){}};
  const openA=a.onclick(event), openB=b.onclick(event);
  await b.onclick(event);
  const release=path=>requests.filter(r=>r.path===path).forEach(r=>r.resolve({entries:[{path:path+'/file'}],cursor:null}));
  release(FIRST);
  await Promise.resolve();
  release(FIRST==='a'?'b':'a');
  await Promise.all([openA,openB]);
  if(!S._expandedDirs.has('a')||!S._dirCache.a||S._dirCache.a[0].path!=='a/file') throw Error('expanded a falsely appears empty after b was closed');
  if(S._expandedDirs.has('b')||S._dirCache.b) throw Error('collapsed b published its result');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''.replace('FIRST', json.dumps(first))
    result = subprocess.run([NODE, '-e', script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def _check_nested_refresh_refills_descendants_and_skips_siblings():
    if not NODE:
        pytest.skip('Node is unavailable')
    functions = SOURCE[SOURCE.index('const _dirListCursors='):SOURCE.index('function refreshWorkspacePanel(')]
    script = '''
const S={session:{session_id:'s'},currentDir:'a',_dirCache:{},_expandedDirs:new Set(['a','a/child','b','c'])};
let _wsTreeGen=1, calls=[];
function _restoreExpandedDirs(){}
function _workspaceRouteForPath(path,kind,opts={}){return path+':'+(opts.cursor||'first');}
async function api(route){calls.push(route);return {entries:[{path:route+'/file'}],cursor:route==='b:first'?'next':null};}
function renderBreadcrumb(){}
function renderFileTree(){}
function _refreshGitBadge(){}
function refreshOpenPreviewIfMutated(){}
function _workspaceEscapeGrantForPath(){return null;}
''' + functions + '''
(async()=>{
  _dirWantedScope='s\\n1';
  _storeDirListing('a',{entries:[{path:'a/file'}]});
  _storeDirListing('a/child',{entries:[{path:'a/child/old'}]});
  for(const path of ['b','c']) _storeDirListing(path,{entries:[{path:path+'/0'},{path:path+'/1'}],cursor:'next'});
  await loadDir('a',{refreshExpanded:true,preservePreview:true});
  if(calls.join(',')!=='a:first,a/child:first') throw Error('refresh read the wrong folders: '+calls);
  if(S._dirCache['a/child'][0].path!=='a/child:first/file') throw Error('expanded child kept stale entries');
  if(S._dirCache.b||S._dirCache.c) throw Error('unrelated folders stayed cached');
  calls=[];
  await loadDir('.',{preservePreview:true});
  if(!calls.includes('b:first')||!calls.includes('b:next')||S._dirCache.b.length!==2) throw Error('returning to root lost the loaded sibling extent');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    result = subprocess.run([NODE, '-e', script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('scenario', ['collapsed-parent', 'nested-siblings'])
def test_refresh_refills_only_visible_folders(scenario):
    if scenario == 'collapsed-parent':
        _check_hidden_expanded_folder_refills_only_after_parent_reopens()
    else:
        _check_nested_refresh_refills_descendants_and_skips_siblings()
