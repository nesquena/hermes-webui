"""Regression coverage for #3833: refresh should clear stale expanded subtree cache."""

from pathlib import Path
import shutil
import subprocess

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = (REPO_ROOT / "static/index.html").read_text(encoding="utf-8")
WORKSPACE_JS = (REPO_ROOT / "static/workspace.js").read_text(encoding="utf-8")


def _function_block(src: str, name: str) -> str:
    marker = f"function {name}("
    start = src.find(marker)
    assert start != -1, f"{name}() not found"
    params_end = src.find("){", start)
    assert params_end != -1, f"{name}() body not found"
    brace = params_end + 1
    depth = 0
    for idx in range(brace, len(src)):
        ch = src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start : idx + 1]
    raise AssertionError(f"{name}() body did not close")


def test_refresh_button_uses_workspace_refresh_helper():
    """Workspace refresh should go through a dedicated path that clears cache."""
    assert 'id="btnRefreshPanel"' in INDEX_HTML
    assert 'onclick="if(S.session)refreshWorkspacePanel()"' in INDEX_HTML
    assert "onclick=\"if(S.session)loadDir(S.currentDir)\"" not in INDEX_HTML


def test_refresh_workspace_panel_reloads_current_directory_with_expanded_refresh():
    body = _function_block(WORKSPACE_JS, "refreshWorkspacePanel")
    compact = body.replace(" ", "")
    assert "consttargetDir=S.currentDir||'.';" in compact
    assert "loadDir(targetDir,{refreshExpanded:true});" in compact


def test_load_dir_can_refresh_all_expanded_descendants_when_requested():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is unavailable')
    functions = WORKSPACE_JS[WORKSPACE_JS.index('const _dirListCursors='):WORKSPACE_JS.index('function refreshWorkspacePanel(')]
    script = """
const S={session:{session_id:'s'},currentDir:'folder',_dirCache:{},_expandedDirs:new Set(['folder','folder/child'])};
let _wsTreeGen=0, calls=[];
function _restoreExpandedDirs(){}
function _workspaceRouteForPath(path){return path;}
async function api(path){calls.push(path);return {entries:[{path:path+'/new'}]};}
function renderBreadcrumb(){}
function renderFileTree(){}
function _workspaceEscapeGrantForPath(){return null;}
""" + functions + """
(async()=>{
  _dirWantedScope='s\\n0';
  _storeDirListing('folder',{entries:[{path:'folder/old'}]});
  _storeDirListing('folder/child',{entries:[{path:'folder/child/old'}]});
  await loadDir('folder',{refreshExpanded:true});
  if(calls.join(',')!=='folder,folder/child') throw Error('expanded listings were not refreshed');
  if(S._dirCache['folder'][0].path!=='folder/new'||S._dirCache['folder/child'][0].path!=='folder/child/new') throw Error('stale entries remained');
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_refresh_invalidates_collapsed_directory_cache():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is unavailable')
    functions = WORKSPACE_JS[WORKSPACE_JS.index('const _dirListCursors='):WORKSPACE_JS.index('function refreshWorkspacePanel(')]
    script = """
const S={session:{session_id:'s'},currentDir:'.',_dirCache:{},_expandedDirs:new Set(['sub/child'])};
let _wsTreeGen=0, calls=[];
function _restoreExpandedDirs(){}
function _workspaceRouteForPath(path){return path;}
async function api(path){calls.push(path);return {entries:[{path:path+'/new'}]};}
function renderBreadcrumb(){}
function renderFileTree(){}
function _refreshGitBadge(){}
function _workspaceEscapeGrantForPath(){return null;}
""" + functions + """
(async()=>{
  _dirWantedScope='s\\n0';
  _storeDirListing('sub',{entries:[{path:'sub/old'}]});
  _storeDirListing('sub/child',{entries:[{path:'sub/child/old'}]});
  await loadDir('.');
  if(S._dirCache.sub) throw Error('collapsed folder retained stale listing');
  if(S._dirCache['sub/child'][0].path!=='sub/child/new') throw Error('expanded descendant retained stale listing');
  S._expandedDirs.add('sub');
  await _refetchDirListing('sub');
  if(S._dirCache.sub[0].path!=='sub/new'||S._dirCache['sub/child'][0].path!=='sub/child/new') throw Error('expansion did not fetch current contents');
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
