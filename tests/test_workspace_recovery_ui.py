import json
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_JS = (ROOT / "static" / "workspace.js").read_text(encoding="utf-8")
PANELS_JS = (ROOT / "static" / "panels.js").read_text(encoding="utf-8")
SESSIONS_JS = (ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
A11Y_JS = (ROOT / "static" / "a11y-helpers.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _extract_async_function(source: str, name: str) -> str:
    marker = f"async function {name}("
    start = source.find(marker)
    assert start >= 0, f"{name} not found"
    return _extract_function_at(source, start, name)


def _extract_function(source: str, name: str) -> str:
    """A plain (not async) top-level `function name(...) {...}`."""
    start = source.find(f"\nfunction {name}(")
    assert start >= 0, f"{name} not found"
    return _extract_function_at(source, start + 1, name)


def _extract_function_at(source: str, start: int, name: str) -> str:
    params_depth = 0
    body_start = -1
    for idx in range(start, len(source)):
        char = source[idx]
        if char == "(":
            params_depth += 1
        elif char == ")":
            params_depth -= 1
        elif char == "{" and params_depth == 0:
            body_start = idx
            break
    assert body_start >= 0, f"could not find function body for {name}"
    depth = 0
    for idx in range(body_start, len(source)):
        char = source[idx]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start : idx + 1]
    raise AssertionError(f"could not find balanced function body for {name}")


def _run_node(script: str) -> dict:
    assert NODE is not None
    result = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, check=True
    )
    return json.loads(result.stdout)


@pytest.mark.skipif(NODE is None, reason="node is required")
def test_list_recovery_updates_authoritative_workspace_and_visible_controls():
    load_dir = _extract_async_function(WORKSPACE_JS, "loadDir")
    script = f"""
const events=[];
const S={{session:{{session_id:'sid-1',workspace:'/deleted'}},_dirCache:{{old:true}}}};
let _wsTreeGen=0;
let _wsTreeLoadSeq=0;
let _wsTreeEntriesSeq=0;
let _wsTreeEntriesScope=null;
let _wsTreeCacheEpoch=0;
const _wsTreeCacheListedAt=new Map();
function bumpWorkspaceTreeGen(){{_wsTreeGen+=1;return _wsTreeGen;}}
function _restoreExpandedDirs(){{events.push(['restore',S.session.workspace]);}}
function _workspaceRouteForPath(){{return '';}}
async function api(){{return {{entries:[{{name:'a'}}],workspace:'/fallback-a',workspace_recovered:true}};}}
function renderBreadcrumb(){{events.push(['breadcrumb',S.session.workspace]);}}
function renderFileTree(){{events.push(['tree',S.session.workspace]);}}
function renderSessionArtifacts(){{}}
function clearPreview(){{}}
function syncWorkspaceDisplays(){{events.push(['display',S.session.workspace]);}}
function syncTerminalButton(){{events.push(['terminal',S.session.workspace]);}}
function showToast(message,duration,kind){{events.push(['toast',message,duration,kind]);}}
function t(key,path){{return key+':'+path;}}
function _refreshGitBadge(){{}}
{load_dir}
(async()=>{{
  await loadDir('.');
  process.stdout.write(JSON.stringify({{workspace:S.session.workspace,entries:S.entries,events,treeGen:_wsTreeGen}}));
}})().catch(err=>{{console.error(err);process.exit(1);}});
"""
    payload = _run_node(script)

    assert payload["workspace"] == "/fallback-a"
    assert payload["entries"] == [{"name": "a"}]
    assert payload["treeGen"] == 0
    assert ["restore", "/fallback-a"] in payload["events"]
    assert ["display", "/fallback-a"] in payload["events"]
    assert ["terminal", "/fallback-a"] in payload["events"]
    assert [
        "toast",
        "workspace_recovered_notice:/fallback-a",
        5000,
        "warning",
    ] in payload["events"]
    assert ["tree", "/fallback-a"] in payload["events"]


@pytest.mark.skipif(NODE is None, reason="node is required")
def test_explicit_workspace_switch_invalidates_an_inflight_recovery_response():
    load_dir = _extract_async_function(WORKSPACE_JS, "loadDir")
    switch_workspace = _extract_async_function(PANELS_JS, "switchToWorkspace")
    script = f"""
const events=[];
const window={{_newChatOnWorkspaceSwitch:false}};
const S={{
  session:{{session_id:'sid-1',workspace:'/deleted',model:'m',model_provider:'p'}},
  messages:[],busy:false,_dirCache:{{}},_expandedDirs:new Set()
}};
let _wsTreeGen=0;
let _wsTreeLoadSeq=0;
let _wsTreeEntriesSeq=0;
let _wsTreeEntriesScope=null;
let _wsTreeCacheEpoch=0;
const _wsTreeCacheListedAt=new Map();
let listCalls=0;
let resolveOldList;
const oldList=new Promise(resolve=>{{resolveOldList=resolve;}});
function bumpWorkspaceTreeGen(){{_wsTreeGen+=1;return _wsTreeGen;}}
function _restoreExpandedDirs(){{}}
function _workspaceRouteForPath(){{return '';}}
async function api(path){{
  if(path.startsWith('/api/list')){{
    listCalls+=1;
    if(listCalls===1)return oldList;
    return {{entries:[{{name:'from-c'}}],workspace:'/explicit-c',workspace_recovered:false}};
  }}
  if(path==='/api/session/update'){{events.push(['update']);return {{session:{{}}}};}}
  throw new Error('unexpected api '+path);
}}
function renderBreadcrumb(){{}}
function renderFileTree(){{events.push(['tree',S.session.workspace]);}}
function renderSessionArtifacts(){{}}
function clearPreview(){{}}
function syncWorkspaceDisplays(){{events.push(['display',S.session.workspace]);}}
function syncTerminalButton(){{events.push(['terminal',S.session.workspace]);}}
function showToast(message,duration,kind){{events.push(['toast',message,duration||null,kind||null]);}}
function t(key,path){{return key+(path?':'+path:'');}}
function _refreshGitBadge(){{}}
function refreshOpenPreviewIfMutated(){{}}
function closeWsDropdown(){{}}
function syncTopbar(){{events.push(['topbar',S.session.workspace]);}}
function setStatus(message){{events.push(['status',message]);}}
function getWorkspaceFriendlyName(path){{return path;}}
function $(id){{return null;}}
let _currentPanel='workspace';
{load_dir}
{switch_workspace}
(async()=>{{
  const staleRequest=loadDir('.');
  await Promise.resolve();
  await switchToWorkspace('/explicit-c','C');
  resolveOldList({{entries:[{{name:'from-a'}}],workspace:'/fallback-a',workspace_recovered:true}});
  await staleRequest;
  process.stdout.write(JSON.stringify({{
    workspace:S.session.workspace,entries:S.entries,events,treeGen:_wsTreeGen,listCalls
  }}));
}})().catch(err=>{{console.error(err);process.exit(1);}});
"""
    payload = _run_node(script)

    assert payload["workspace"] == "/explicit-c"
    assert payload["entries"] == [{"name": "from-c"}]
    assert payload["treeGen"] == 1
    assert payload["listCalls"] == 2
    assert not any(
        event[0] == "toast" and "workspace_recovered_notice" in event[1]
        for event in payload["events"]
    )


def _expanded_folder_refresh_race(order: str) -> dict:
    """Drive the real loadDir: an older root load (A) and a refresh (B) over one expanded folder.

    A gets its root listing, renders it, and waits on its prefetch of `docs`. B is the
    refresh after a workspace write: it clears the folder cache and waits on its own root
    listing. `order` says which arrives next: A's `docs` listing (requested before the
    write) or B's root listing. A may still show its listing, but B fetches the folder.
    """
    load_dir = _extract_async_function(WORKSPACE_JS, "loadDir")
    script = f"""
const S={{session:{{session_id:'sid-1',workspace:'/ws'}},_dirCache:{{}},_expandedDirs:new Set(['docs'])}};
let _wsTreeGen=0;
let _wsTreeLoadSeq=0;
let _wsTreeEntriesSeq=0;
let _wsTreeEntriesScope=null;
let _wsTreeCacheEpoch=0;
const _wsTreeCacheListedAt=new Map();
const calls={{root:0,docs:0}};
let resolveADocs, resolveBRoot;
function _restoreExpandedDirs(){{}}
function _workspaceRouteForPath(path){{return path&&path!=='.'?'/dir/'+path:'';}}
async function api(url){{
  if(url==='/dir/docs'){{
    calls.docs+=1;
    if(calls.docs===1)return new Promise(resolve=>{{resolveADocs=resolve;}});
    return {{entries:[{{name:'after_write.txt'}}]}};
  }}
  if(url.startsWith('/api/list')){{
    calls.root+=1;
    if(calls.root===1)return {{entries:[{{name:'root-before-write'}}]}};
    return new Promise(resolve=>{{resolveBRoot=resolve;}});
  }}
  throw new Error('unexpected api '+url);
}}
function renderBreadcrumb(){{}}
function renderFileTree(){{}}
function renderSessionArtifacts(){{}}
function clearPreview(){{}}
function refreshOpenPreviewIfMutated(){{}}
function showToast(){{}}
function t(key){{return key;}}
function _refreshGitBadge(){{}}
function $(){{return null;}}
const settle=()=>new Promise(resolve=>setImmediate(resolve));
{load_dir}
(async()=>{{
  const loadA=loadDir('.');
  await settle();  // A has rendered its root and is waiting on its docs prefetch
  const loadB=loadDir('.',{{refreshExpanded:true}});
  await settle();  // B has cleared the cache and is waiting on its root listing
  if({order!r}==='a-docs-first'){{
    resolveADocs({{entries:[{{name:'before_write.txt'}}]}});
    await settle();
    resolveBRoot({{entries:[{{name:'root-after-write'}}]}});
  }}else{{
    resolveBRoot({{entries:[{{name:'root-after-write'}}]}});
    await settle();
    resolveADocs({{entries:[{{name:'before_write.txt'}}]}});
  }}
  await Promise.all([loadA,loadB]);
  process.stdout.write(JSON.stringify({{entries:S.entries,docs:S._dirCache.docs||null,calls}}));
}})().catch(err=>{{console.error(err);process.exit(1);}});
"""
    return _run_node(script)


@pytest.mark.skipif(NODE is None, reason="node is required")
@pytest.mark.parametrize("order", ["a-docs-first", "b-root-first"])
def test_refresh_refetches_a_folder_an_older_load_listed_before_its_clear(order):
    payload = _expanded_folder_refresh_race(order)

    assert payload["entries"] == [{"name": "root-after-write"}]
    # The folder shows what it holds after the write, from the refresh's own request.
    assert payload["docs"] == [{"name": "after_write.txt"}]
    assert payload["calls"] == {"root": 2, "docs": 2}


@pytest.mark.skipif(NODE is None, reason="node is required")
def test_folder_listing_requested_after_a_newer_refresh_cleared_the_cache_is_kept():
    """A refresh (B) starts while an older root load (A) is still waiting on its root.

    A's folder request goes out after B cleared the cache, so it sees the same state B
    will. A keeps it, its completing render shows the folder (and keeps keyboard focus
    inside it), and B does not fetch the folder again.
    """
    load_dir = _extract_async_function(WORKSPACE_JS, "loadDir")
    script = f"""
const S={{session:{{session_id:'sid-1',workspace:'/ws'}},_dirCache:{{}},_expandedDirs:new Set(['docs'])}};
let _wsTreeGen=0;
let _wsTreeLoadSeq=0;
let _wsTreeEntriesSeq=0;
let _wsTreeEntriesScope=null;
let _wsTreeCacheEpoch=0;
const _wsTreeCacheListedAt=new Map();
const calls={{root:0,docs:0}};
let resolveARoot, resolveBRoot;
function _restoreExpandedDirs(){{}}
function _workspaceRouteForPath(path){{return path&&path!=='.'?'/dir/'+path:'';}}
async function api(url){{
  if(url==='/dir/docs'){{calls.docs+=1;return {{entries:[{{name:'current.txt'}}]}};}}
  if(url.startsWith('/api/list')){{
    calls.root+=1;
    if(calls.root===1)return new Promise(resolve=>{{resolveARoot=resolve;}});
    return new Promise(resolve=>{{resolveBRoot=resolve;}});
  }}
  throw new Error('unexpected api '+url);
}}
function renderBreadcrumb(){{}}
function renderFileTree(){{}}
function renderSessionArtifacts(){{}}
function clearPreview(){{}}
function refreshOpenPreviewIfMutated(){{}}
function showToast(){{}}
function t(key){{return key;}}
function _refreshGitBadge(){{}}
function $(){{return null;}}
const settle=()=>new Promise(resolve=>setImmediate(resolve));
{load_dir}
(async()=>{{
  const loadA=loadDir('.');
  await settle();
  const loadB=loadDir('.',{{refreshExpanded:true}});
  await settle();  // B has cleared the cache; both root listings are pending
  resolveARoot({{entries:[{{name:'root'}}]}});
  await loadA;     // A rendered its root, then asked for docs after B's clear
  const docsAfterA=S._dirCache.docs||null;
  resolveBRoot({{entries:[{{name:'root'}}]}});
  await loadB;
  process.stdout.write(JSON.stringify({{docsAfterA,docs:S._dirCache.docs||null,calls}}));
}})().catch(err=>{{console.error(err);process.exit(1);}});
"""
    payload = _run_node(script)

    assert payload["docsAfterA"] == [{"name": "current.txt"}]
    assert payload["docs"] == [{"name": "current.txt"}]
    assert payload["calls"] == {"root": 2, "docs": 1}


@pytest.mark.skipif(NODE is None, reason="node is required")
@pytest.mark.parametrize("order", ["b-docs-first", "a-docs-first"])
def test_folder_listing_from_before_a_recovery_clear_never_outlives_it(order):
    """B renders and asks for `docs`; then the older load A's root reports a workspace
    recovery, clears the cache again and asks for `docs` in the recovered workspace.
    Whichever `docs` listing lands first, the folder ends up with A's, requested after
    the latest clear."""
    load_dir = _extract_async_function(WORKSPACE_JS, "loadDir")
    script = f"""
const S={{session:{{session_id:'sid-1',workspace:'/ws'}},_dirCache:{{}},_expandedDirs:new Set(['docs'])}};
let _wsTreeGen=0;
let _wsTreeLoadSeq=0;
let _wsTreeEntriesSeq=0;
let _wsTreeEntriesScope=null;
let _wsTreeCacheEpoch=0;
const _wsTreeCacheListedAt=new Map();
const calls={{root:0,docs:0}};
let resolveARoot, resolveADocs, resolveBDocs;
function _restoreExpandedDirs(){{}}
function _workspaceRouteForPath(path){{return path&&path!=='.'?'/dir/'+path:'';}}
async function api(url){{
  if(url==='/dir/docs'){{
    calls.docs+=1;
    if(calls.docs===1)return new Promise(resolve=>{{resolveBDocs=resolve;}});
    return new Promise(resolve=>{{resolveADocs=resolve;}});
  }}
  if(url.startsWith('/api/list')){{
    calls.root+=1;
    if(calls.root===1)return new Promise(resolve=>{{resolveARoot=resolve;}});
    return {{entries:[{{name:'root'}}]}};
  }}
  throw new Error('unexpected api '+url);
}}
function renderBreadcrumb(){{}}
function renderFileTree(){{}}
function renderSessionArtifacts(){{}}
function clearPreview(){{}}
function refreshOpenPreviewIfMutated(){{}}
function showToast(){{}}
function t(key){{return key;}}
function _refreshGitBadge(){{}}
function $(){{return null;}}
const settle=()=>new Promise(resolve=>setImmediate(resolve));
{load_dir}
(async()=>{{
  const loadA=loadDir('.');
  await settle();
  const loadB=loadDir('.');
  await settle();  // B rendered and is waiting on docs from the old workspace
  resolveARoot({{entries:[{{name:'root'}}],workspace:'/fallback',workspace_recovered:true}});
  await settle();  // A cleared the cache again and is waiting on docs in /fallback
  const old={{entries:[{{name:'old-workspace.txt'}}]}};
  const recovered={{entries:[{{name:'recovered.txt'}}]}};
  if({order!r}==='b-docs-first'){{
    resolveBDocs(old);
    await settle();
    resolveADocs(recovered);
  }}else{{
    resolveADocs(recovered);
    await settle();
    resolveBDocs(old);
  }}
  await Promise.all([loadA,loadB]);
  process.stdout.write(JSON.stringify({{workspace:S.session.workspace,docs:S._dirCache.docs||null,calls}}));
}})().catch(err=>{{console.error(err);process.exit(1);}});
"""
    payload = _run_node(script)

    assert payload["workspace"] == "/fallback"
    assert payload["docs"] == [{"name": "recovered.txt"}]
    assert payload["calls"] == {"root": 2, "docs": 2}


def _recovery_tree_renders(steps: str, recovered_expanded: list) -> dict:
    """Drive the real loadDir with the real per-workspace expansion store.

    The conversation starts in /old-ws, where `docs` was left expanded; /recovered-ws
    has its own saved set (`recovered_expanded`). Each root listing waits until `steps`
    answers it (`roots[i]`, in request order). Folder listings answer at once, or wait
    in `folders` (`{dir,resolve,reject}`, in request order) once `steps` sets
    `holdFolders`. The real clearConversation installs the server's session snapshot,
    already bound to /recovered-ws. renderFileTree records what each render draws: the
    workspace, the root rows, the expanded folders and their children. `after` holds
    the renders from `mark` on; `cache` is the final folder cache.
    """
    load_dir = _extract_async_function(WORKSPACE_JS, "loadDir")
    expand_key = _extract_function(WORKSPACE_JS, "_wsExpandKey")
    restore_expanded = _extract_function(WORKSPACE_JS, "_restoreExpandedDirs")
    clear_conversation = _extract_async_function(PANELS_JS, "clearConversation")
    session_left_screen = _extract_function(SESSIONS_JS, "_sessionLeftScreen")
    script = f"""
const storage={{
  'hermes-webui-expanded:/old-ws':JSON.stringify(['docs']),
  'hermes-webui-expanded:/recovered-ws':JSON.stringify({json.dumps(recovered_expanded)}),
}};
const localStorage={{
  getItem(key){{return Object.prototype.hasOwnProperty.call(storage,key)?storage[key]:null;}},
  setItem(key,value){{storage[key]=String(value);}},
}};
const S={{session:{{session_id:'sid-1',workspace:'/old-ws'}},_dirCache:{{}},_expandedDirs:new Set(),entries:[]}};
let _wsTreeGen=0;
let _wsTreeLoadSeq=0;
let _wsTreeEntriesSeq=0;
let _wsTreeEntriesScope=null;
let _wsTreeCacheEpoch=0;
const _wsTreeCacheListedAt=new Map();
const NEW_ROWS=[{{name:'docs',is_dir:true}},{{name:'new.txt'}}];
const STALE_ROWS=[{{name:'docs',is_dir:true}},{{name:'stale.txt'}}];
const RECOVERED_ROWS=[{{name:'docs',is_dir:true}},{{name:'src',is_dir:true}},{{name:'recovered-only.txt'}}];
const roots=[];
const folders=[];
let holdFolders=false;
const renders=[];
const warnings=[];
console.warn=(...args)=>{{warnings.push(args.map(String).join(' '));}};
let _loadingSessionId=null;
{expand_key}
{restore_expanded}
{session_left_screen}
{clear_conversation}
function _workspaceRouteForPath(path){{return path&&path!=='.'?'/dir/'+path:'';}}
function _workspaceEscapeGrantForPath(){{return null;}}
async function api(url){{
  if(url.startsWith('/dir/')){{
    const dir=url.slice(5);
    if(holdFolders)return new Promise((resolve,reject)=>{{folders.push({{dir,resolve,reject}});}});
    return {{entries:[{{name:dir+'-child.txt'}}]}};
  }}
  if(url.startsWith('/api/list'))return new Promise(resolve=>{{roots.push(resolve);}});
  if(url==='/api/session/clear')return {{session:{{session_id:'sid-1',workspace:'/recovered-ws',messages:[]}}}};
  throw new Error('unexpected api '+url);
}}
async function showConfirmDialog(){{return true;}}
function syncTopbar(){{}}
function renderMessages(){{}}
function setStatus(message){{warnings.push('status: '+message);}}
function renderBreadcrumb(){{}}
function renderFileTree(opts){{
  const expanded=[...S._expandedDirs].sort();
  const children={{}};
  for(const dir of expanded)if(S._dirCache[dir])children[dir]=S._dirCache[dir].map(e=>e.name);
  renders.push({{
    workspace:S.session.workspace,
    scopeWorkspace:String((opts&&opts.scope)||'').split('\\n').pop(),
    partial:!!(opts&&opts.partial),
    rows:(S.entries||[]).map(e=>e.name),
    expanded,
    children,
  }});
}}
function renderSessionArtifacts(){{}}
function clearPreview(){{}}
function refreshOpenPreviewIfMutated(){{}}
function syncWorkspaceDisplays(){{}}
function syncTerminalButton(){{}}
function showToast(){{}}
function t(key){{return key;}}
function _refreshGitBadge(){{}}
function $(){{return null;}}
const settle=()=>new Promise(resolve=>setImmediate(resolve));
{load_dir}
(async()=>{{
  let mark=0;
{steps}
  process.stdout.write(JSON.stringify({{
    state:{{workspace:S.session.workspace,expanded:[...S._expandedDirs].sort(),rows:S.entries.map(e=>e.name)}},
    renders,after:renders.slice(mark),warnings,
    cache:Object.fromEntries(Object.entries(S._dirCache).map(([dir,rows])=>[dir,rows.map(e=>e.name)])),
  }}));
}})().catch(err=>{{console.error(err);process.exit(1);}});
"""
    return _run_node(script)


# The older load A reports the recovery after the newer load B has drawn /old-ws.
_OLDER_RECOVERY_AFTER_NEWER_RENDER = """
  const loadA=loadDir('.');  // older: its root listing will report the recovery
  await settle();
  const loadB=loadDir('.');  // newer: lists while the browser still holds /old-ws
  await settle();
  roots[1]({entries:NEW_ROWS});
  await loadB;               // B drew /old-ws with docs expanded
  mark=renders.length;
  roots[0]({entries:RECOVERED_ROWS,workspace:'/recovered-ws',workspace_recovered:true});
  await loadA;
"""

_RECOVERED_ROWS = ["docs", "src", "recovered-only.txt"]


@pytest.mark.skipif(NODE is None, reason="node is required")
def test_older_recovery_response_draws_the_recovered_tree_with_nothing_expanded():
    """The newer load's listing belongs to the old workspace, so the older load that
    moved the conversation must draw the recovered tree, even with nothing expanded."""
    payload = _recovery_tree_renders(_OLDER_RECOVERY_AFTER_NEWER_RENDER, [])

    assert payload["warnings"] == []
    before = payload["renders"][len(payload["renders"]) - len(payload["after"]) - 1]
    assert before["workspace"] == "/old-ws" and before["expanded"] == ["docs"]
    # The tree is not left showing /old-ws with docs open.
    assert payload["renders"][-1] == {
        "workspace": "/recovered-ws",
        "scopeWorkspace": "/recovered-ws",
        "partial": False,
        "rows": _RECOVERED_ROWS,
        "expanded": [],
        "children": {},
    }
    assert payload["after"], "the recovered workspace was never drawn"
    assert payload["state"] == {
        "workspace": "/recovered-ws",
        "expanded": [],
        "rows": _RECOVERED_ROWS,
    }


@pytest.mark.skipif(NODE is None, reason="node is required")
def test_older_recovery_response_draws_the_recovered_tree_with_its_own_expanded_folders():
    payload = _recovery_tree_renders(_OLDER_RECOVERY_AFTER_NEWER_RENDER, ["src"])

    assert payload["warnings"] == []
    assert payload["renders"][-1] == {
        "workspace": "/recovered-ws",
        "scopeWorkspace": "/recovered-ws",
        "partial": False,
        "rows": _RECOVERED_ROWS,
        "expanded": ["src"],
        "children": {"src": ["src-child.txt"]},
    }
    assert payload["after"], "the recovered workspace was never drawn"
    assert payload["state"] == {
        "workspace": "/recovered-ws",
        "expanded": ["src"],
        "rows": _RECOVERED_ROWS,
    }


@pytest.mark.skipif(NODE is None, reason="node is required")
@pytest.mark.parametrize(
    "newer,older,workspace",
    [
        ("{entries:NEW_ROWS}", "{entries:STALE_ROWS}", "/old-ws"),
        # Both responses report the same recovery: the workspace does not change
        # again when the older one lands, so it is an older listing of the same tree.
        (
            "{entries:RECOVERED_ROWS,workspace:'/recovered-ws',workspace_recovered:true}",
            "{entries:STALE_ROWS,workspace:'/recovered-ws',workspace_recovered:true}",
            "/recovered-ws",
        ),
    ],
    ids=["same-workspace", "same-recovery"],
)
def test_older_listing_of_the_same_workspace_never_repaints_over_a_newer_one(
    newer, older, workspace
):
    steps = f"""
  const loadA=loadDir('.');
  await settle();
  const loadB=loadDir('.');
  await settle();
  roots[1]({newer});
  await loadB;
  mark=renders.length;
  roots[0]({older});
  await loadA;
"""
    payload = _recovery_tree_renders(steps, ["docs"])

    assert payload["warnings"] == []
    newer_rows = payload["renders"][len(payload["renders"]) - len(payload["after"]) - 1]["rows"]
    assert "stale.txt" not in newer_rows
    assert payload["state"]["workspace"] == workspace
    assert payload["state"]["rows"] == newer_rows
    assert all("stale.txt" not in render["rows"] for render in payload["renders"])
    assert all(render["workspace"] == workspace for render in payload["after"])


@pytest.mark.skipif(NODE is None, reason="node is required")
def test_recovery_response_in_order_draws_the_recovered_tree_once():
    steps = """
  const loadA=loadDir('.');
  await settle();
  roots[0]({entries:NEW_ROWS});
  await loadA;               // /old-ws drawn with docs expanded
  mark=renders.length;
  const loadB=loadDir('.');
  await settle();
  roots[1]({entries:RECOVERED_ROWS,workspace:'/recovered-ws',workspace_recovered:true});
  await loadB;
"""
    payload = _recovery_tree_renders(steps, [])

    assert payload["warnings"] == []
    assert payload["renders"][-len(payload["after"]) - 1]["workspace"] == "/old-ws"
    assert payload["after"] == [
        {
            "workspace": "/recovered-ws",
            "scopeWorkspace": "/recovered-ws",
            "partial": False,
            "rows": _RECOVERED_ROWS,
            "expanded": [],
            "children": {},
        }
    ]


@pytest.mark.skipif(NODE is None, reason="node is required")
@pytest.mark.parametrize("recovered_expanded", [[], ["src"]], ids=["nothing-expanded", "src-expanded"])
def test_recovery_listing_after_clear_installed_the_recovered_session_draws_its_tree(
    recovered_expanded,
):
    """Clear Conversation installs the server's session, already bound to the recovered
    workspace, before the older load's recovery listing lands. The browser's workspace
    then already names the destination, yet the tree on screen is still the newer
    load's /old-ws listing: the recovery listing must replace it."""
    steps = """
  const loadA=loadDir('.');  // older: the server recovers the workspace answering it
  await settle();
  const loadB=loadDir('.');  // newer: drawn while the browser still holds /old-ws
  await settle();
  roots[1]({entries:NEW_ROWS});
  await loadB;
  await clearConversation();
  if(S.session.workspace!=='/recovered-ws')throw new Error('clear did not install the snapshot');
  mark=renders.length;
  roots[0]({entries:RECOVERED_ROWS,workspace:'/recovered-ws',workspace_recovered:true});
  await loadA;
"""
    payload = _recovery_tree_renders(steps, recovered_expanded)

    assert payload["warnings"] == []
    before = payload["renders"][len(payload["renders"]) - len(payload["after"]) - 1]
    assert before["workspace"] == "/old-ws" and before["rows"] == ["docs", "new.txt"]
    children = {dir: [f"{dir}-child.txt"] for dir in recovered_expanded}
    assert payload["renders"][-1] == {
        "workspace": "/recovered-ws",
        "scopeWorkspace": "/recovered-ws",
        "partial": False,
        "rows": _RECOVERED_ROWS,
        "expanded": recovered_expanded,
        "children": children,
    }
    assert payload["state"] == {
        "workspace": "/recovered-ws",
        "expanded": recovered_expanded,
        "rows": _RECOVERED_ROWS,
    }


@pytest.mark.skipif(NODE is None, reason="node is required")
@pytest.mark.parametrize("recovered_expanded", [[], ["src"]], ids=["nothing-expanded", "src-expanded"])
@pytest.mark.parametrize("order", ["clear-before-newer", "recovery-before-newer"])
def test_listing_requested_for_the_workspace_the_conversation_left_is_never_drawn(
    order, recovered_expanded
):
    """B was requested while the conversation was still bound to /old-ws, and the
    server answered it before the workspace was deleted. By the time B's /old-ws listing
    lands, the conversation has moved to /recovered-ws: Clear Conversation installed the
    recovered session, or the older load A's recovery reply already drew it. B's rows
    must never be drawn or cached, and the recovered tree is what stays on screen."""
    if order == "clear-before-newer":
        steps = """
  const loadA=loadDir('.');  // older: the server recovers the workspace answering it
  await settle();
  const loadB=loadDir('.');  // newer: answered before the deletion, lists /old-ws
  await settle();
  await clearConversation();
  if(S.session.workspace!=='/recovered-ws')throw new Error('clear did not install the snapshot');
  mark=renders.length;
  roots[1]({entries:STALE_ROWS,workspace:'/old-ws'});
  await loadB;
  roots[0]({entries:RECOVERED_ROWS,workspace:'/recovered-ws',workspace_recovered:true});
  await loadA;
"""
    else:
        steps = """
  const loadA=loadDir('.');
  await settle();
  const loadB=loadDir('.');
  await settle();
  mark=renders.length;
  roots[0]({entries:RECOVERED_ROWS,workspace:'/recovered-ws',workspace_recovered:true});
  await loadA;
  roots[1]({entries:STALE_ROWS,workspace:'/old-ws'});
  await loadB;
"""
    payload = _recovery_tree_renders(steps, recovered_expanded)

    assert payload["warnings"] == []
    children = {dir: [f"{dir}-child.txt"] for dir in recovered_expanded}
    assert payload["renders"][-1] == {
        "workspace": "/recovered-ws",
        "scopeWorkspace": "/recovered-ws",
        "partial": False,
        "rows": _RECOVERED_ROWS,
        "expanded": recovered_expanded,
        "children": children,
    }
    assert payload["state"] == {
        "workspace": "/recovered-ws",
        "expanded": recovered_expanded,
        "rows": _RECOVERED_ROWS,
    }
    assert all("stale.txt" not in render["rows"] for render in payload["after"])
    assert all(render["scopeWorkspace"] == "/recovered-ws" for render in payload["after"])
    assert payload["cache"] == children


@pytest.mark.skipif(NODE is None, reason="node is required")
@pytest.mark.parametrize("move", ["recovery-reply-first", "clear-first"])
def test_reply_naming_the_workspace_the_conversation_moved_to_is_drawn(move):
    """B is asked for while the browser still holds /old-ws, but the server has already
    recovered the conversation to /recovered-ws, so B is a plain listing of
    /recovered-ws. The browser then moves there too before B lands: A's recovery reply
    lands first (B is newer, after a write), or Clear Conversation installs the
    recovered session (the recovery reply never reached this page). B lists the
    workspace the conversation is in now: it is drawn, never dropped."""
    if move == "recovery-reply-first":
        rows = ["latest-after-write.txt"]
        steps = """
  const loadA=loadDir('.');
  await settle();
  const loadB=loadDir('.');
  await settle();
  roots[0]({entries:RECOVERED_ROWS,workspace:'/recovered-ws',workspace_recovered:true});
  await loadA;
  mark=renders.length;
  roots[1]({entries:[{name:'latest-after-write.txt'}],workspace:'/recovered-ws',workspace_recovered:false});
  await loadB;
"""
    else:
        rows = ["valid-current.txt"]
        steps = """
  const loadB=loadDir('.');
  await settle();
  await clearConversation();
  if(S.session.workspace!=='/recovered-ws')throw new Error('clear did not install the snapshot');
  roots[0]({entries:[{name:'valid-current.txt'}],workspace:'/recovered-ws',workspace_recovered:false});
  await loadB;
"""
    payload = _recovery_tree_renders(steps, [])

    assert payload["warnings"] == []
    assert payload["state"]["workspace"] == "/recovered-ws"
    assert payload["state"]["rows"] == rows
    assert payload["after"], "B's listing was never drawn"
    assert payload["renders"][-1]["rows"] == rows
    assert payload["renders"][-1]["workspace"] == "/recovered-ws"
    assert payload["renders"][-1]["scopeWorkspace"] == "/recovered-ws"


@pytest.mark.skipif(NODE is None, reason="node is required")
@pytest.mark.parametrize("older_listing", ["succeeds", "absent"])
def test_failed_folder_listing_is_never_cached(older_listing):
    """A refresh's `docs` request fails. An empty listing cached for it would carry the
    refresh's newer cache epoch, beat the older load's real listing, and stay: a click
    that collapses and reopens the folder reuses the cache instead of asking again.
    `succeeds`: A asked for `docs` before the refresh and its answer lands after the
    failure. `absent`: the failed request is the only one."""
    if older_listing == "succeeds":
        steps = """
  holdFolders=true;
  const loadA=loadDir('.');
  await settle();
  roots[0]({entries:NEW_ROWS});
  await settle();                                   // A drew the tree and asks for docs
  const loadB=loadDir('.',{refreshExpanded:true});  // a refresh clears the cache
  await settle();
  roots[1]({entries:NEW_ROWS});
  await settle();                                   // B asks for docs too
  folders[1].reject(new Error('listing failed'));
  await loadB;
  folders[0].resolve({entries:[{name:'docs-child.txt'}]});
  await loadA;
"""
    else:
        steps = """
  holdFolders=true;
  const loadA=loadDir('.');
  await settle();
  roots[0]({entries:NEW_ROWS});
  await settle();
  folders[0].reject(new Error('listing failed'));
  await loadA;
"""
    payload = _recovery_tree_renders(steps, [])

    assert payload["warnings"] == []
    if older_listing == "succeeds":
        assert payload["cache"] == {"docs": ["docs-child.txt"]}
        assert payload["renders"][-1]["children"] == {"docs": ["docs-child.txt"]}
    else:
        # Nothing cached: the folder shows as empty, and opening it again asks again.
        assert payload["cache"] == {}
        assert payload["renders"][-1]["expanded"] == ["docs"]
        assert payload["renders"][-1]["children"] == {}


@pytest.mark.skipif(NODE is None, reason="node is required")
@pytest.mark.parametrize("user_opened_docs", [False, True], ids=["unopened", "opened"])
def test_folder_listing_of_a_tree_no_longer_shown_is_never_cached(user_opened_docs):
    """B drew /old-ws and asked for `docs`; the older load A then reported the recovery
    and drew /recovered-ws, where nothing is open. B's `docs` answer, requested for the
    old tree, lands last. `unopened`: it must not be cached, or opening `docs` later
    shows it (the folder click in ui.js only asks the server when nothing is cached).
    `opened`: the user opened `docs` first (what that click does: list it, cache it,
    render); B's answer must not replace it."""
    steps = """
  holdFolders=true;
  const loadA=loadDir('.');
  await settle();
  const loadB=loadDir('.');
  await settle();
  roots[1]({entries:NEW_ROWS});
  await settle();                                   // B drew /old-ws, asks for docs
  roots[0]({entries:RECOVERED_ROWS,workspace:'/recovered-ws',workspace_recovered:true});
  await loadA;                                      // A drew /recovered-ws
  if(USER_OPENED_DOCS){
    S._expandedDirs.add('docs');
    S._dirCache.docs=[{name:'recovered-docs.txt'}];
    renderFileTree();
  }
  mark=renders.length;
  folders[0].resolve({entries:[{name:'old-docs.txt'}]});
  await loadB;
""".replace("USER_OPENED_DOCS", "true" if user_opened_docs else "false")
    payload = _recovery_tree_renders(steps, [])

    assert payload["warnings"] == []
    assert payload["state"]["workspace"] == "/recovered-ws"
    assert payload["renders"][-1]["rows"] == _RECOVERED_ROWS
    # B's completing render does not run: its tree (/old-ws) is no longer on screen.
    assert all(render["scopeWorkspace"] == "/recovered-ws" for render in payload["after"])
    if user_opened_docs:
        assert payload["cache"] == {"docs": ["recovered-docs.txt"]}
        assert all(
            render["children"] == {"docs": ["recovered-docs.txt"]}
            for render in payload["after"]
        )
    else:
        assert payload["cache"] == {}


@pytest.mark.skipif(NODE is None, reason="node is required")
@pytest.mark.parametrize("newer_folder", ["fails", "succeeds"])
def test_older_refresh_of_the_same_tree_keeps_the_keyboard_position(newer_folder):
    """Keyboard focus is on `docs/child` when two refreshes of the same tree overlap.
    The newer root listing lands first and draws the tree before `docs` is listed
    again, so focus falls back to `z` and the refresh carries `docs/child` until its
    folder listing is back. `fails`: that listing fails, and the older refresh's own
    `docs` listing brings the children back: focus must return to `docs/child` then.
    The older root listing (with `stale.txt`) is never drawn.

    Real loadDir, renderFileTree (ui.js) and keyboard helpers (a11y-helpers.js) on a
    minimal tree container; only the row builder is reduced to what they read."""
    load_dir = _extract_async_function(WORKSPACE_JS, "loadDir")
    expand_key = _extract_function(WORKSPACE_JS, "_wsExpandKey")
    restore_expanded = _extract_function(WORKSPACE_JS, "_restoreExpandedDirs")
    render_file_tree = _extract_function(UI_JS, "renderFileTree").replace(
        "function renderFileTree(", "function _renderFileTreeReal(", 1
    )
    script = f"""
const storage={{'hermes-webui-expanded:/ws':JSON.stringify(['docs'])}};
const localStorage={{
  getItem(key){{return Object.prototype.hasOwnProperty.call(storage,key)?storage[key]:null;}},
  setItem(key,value){{storage[key]=String(value);}},
}};
const document={{activeElement:null,body:{{}}}};
const box={{
  rows:[],dataset:{{}},style:{{}},scrollTop:0,attrs:{{}},listeners:{{}},
  querySelectorAll(){{return this.rows;}},
  contains(row){{return this.rows.includes(row);}},
  setAttribute(key,value){{this.attrs[key]=value;}},
  removeAttribute(key){{delete this.attrs[key];}},
  addEventListener(type,fn){{(this.listeners[type]||(this.listeners[type]=[])).push(fn);}},
  set innerHTML(value){{if(this.rows.includes(document.activeElement))document.activeElement=document.body;this.rows=[];}},
}};
const ROOT_ROWS=[{{name:'docs',path:'docs',type:'dir'}},{{name:'z',path:'z',type:'file'}}];
const STALE_ROOT_ROWS=[...ROOT_ROWS,{{name:'stale.txt',path:'stale.txt',type:'file'}}];
const DOCS_ROWS=[{{name:'child',path:'docs/child',type:'file'}}];
const S={{session:{{session_id:'sid-1',workspace:'/ws'}},currentDir:'.',entries:ROOT_ROWS,
  _dirCache:{{docs:DOCS_ROWS}},_expandedDirs:new Set()}};
let _wsTreeGen=0;
let _wsTreeLoadSeq=0;
let _wsTreeEntriesSeq=0;
let _wsTreeEntriesScope=null;
let _wsTreeCacheEpoch=0;
const _wsTreeCacheListedAt=new Map();
const roots=[];
const folders=[];
const renders=[];
const warnings=[];
console.warn=(...args)=>{{warnings.push(args.map(String).join(' '));}};
{A11Y_JS}
{expand_key}
{restore_expanded}
function $(id){{return id==='fileTree'?box:null;}}
function t(key){{return key;}}
function _syncWorkspaceBirthtimeSupportScope(){{}}
function _noteWorkspaceBirthtimeSupport(){{}}
function _workspaceEntriesForRender(entries){{return entries||[];}}
function _renderTreeItems(container,entries,depth){{
  for(const entry of entries){{
    const row={{
      dataset:{{}},attrs:{{}},
      setAttribute(key,value){{this.attrs[key]=value;}},
      getAttribute(key){{return Object.prototype.hasOwnProperty.call(this.attrs,key)?this.attrs[key]:null;}},
      hasAttribute(key){{return Object.prototype.hasOwnProperty.call(this.attrs,key);}},
      removeAttribute(key){{delete this.attrs[key];}},
      contains(other){{return other===this;}},
      scrollIntoView(){{}},
      focus(){{document.activeElement=this;for(const fn of box.listeners.focusin||[])fn({{target:this}});}},
    }};
    const isDir=entry.type==='dir';
    a11yTreeRow(row,{{path:entry.path,level:depth+1,expandable:isDir,expanded:isDir&&S._expandedDirs.has(entry.path)}});
    container.rows.push(row);
    if(isDir&&S._expandedDirs.has(entry.path))_renderTreeItems(container,S._dirCache[entry.path]||[],depth+1);
  }}
}}
{render_file_tree}
const focusPath=()=>(document.activeElement&&document.activeElement.dataset
  &&document.activeElement.dataset.a11yTreePath)||null;
function renderFileTree(opts){{
  _renderFileTreeReal(opts);
  renders.push({{rows:box.rows.map(r=>r.dataset.a11yTreePath),focus:focusPath()}});
}}
function _workspaceRouteForPath(path){{return '/api/list?path='+encodeURIComponent(path||'.');}}
function _workspaceEscapeGrantForPath(){{return null;}}
function api(url){{
  const listed=decodeURIComponent(url.split('path=')[1]);
  return new Promise((resolve,reject)=>{{(listed==='.'?roots:folders).push({{resolve,reject}});}});
}}
function renderBreadcrumb(){{}}
function renderSessionArtifacts(){{}}
function refreshOpenPreviewIfMutated(){{}}
function _refreshGitBadge(){{}}
const settle=()=>new Promise(resolve=>setImmediate(resolve));
{load_dir}
(async()=>{{
  _restoreExpandedDirs();
  renderFileTree({{scope:['sid-1',0,'/ws'].join('\\n')}});
  box.rows.find(row=>row.dataset.a11yTreePath==='docs/child').focus();
  const before=focusPath();
  const loadA=loadDir('.',{{preservePreview:true}});  // older refresh
  await settle();
  const loadB=loadDir('.',{{preservePreview:true}});  // newer refresh
  await settle();
  roots[1].resolve({{entries:ROOT_ROWS}});            // newer root first: docs not listed yet
  await settle();
  const afterNewerRoot=focusPath();
  roots[0].resolve({{entries:STALE_ROOT_ROWS}});      // older root: never drawn
  await settle();
  if({'true' if newer_folder == 'fails' else 'false'})folders[0].reject(new Error('listing failed'));
  else folders[0].resolve({{entries:DOCS_ROWS}});
  await loadB;
  const afterNewerFolder=focusPath();
  folders[1].resolve({{entries:DOCS_ROWS}});          // older refresh's docs listing
  await loadA;
  process.stdout.write(JSON.stringify({{
    before,afterNewerRoot,afterNewerFolder,final:focusPath(),
    finalRows:box.rows.map(r=>r.dataset.a11yTreePath),
    tabStop:box._a11yTreeStop&&box._a11yTreeStop.dataset.a11yTreePath,
    carry:box._a11yTreeCarry?box._a11yTreeCarry.refills.length:0,
    entries:S.entries.map(e=>e.path),renders,warnings,
  }}));
}})().catch(err=>{{console.error(err);process.exit(1);}});
"""
    payload = _run_node(script)

    assert payload["warnings"] == []
    assert payload["before"] == "docs/child"
    assert payload["afterNewerRoot"] == "z"
    if newer_folder == "fails":
        assert payload["afterNewerFolder"] == "z"
    else:
        assert payload["afterNewerFolder"] == "docs/child"
    assert payload["finalRows"] == ["docs", "docs/child", "z"]
    assert payload["final"] == "docs/child"
    assert payload["tabStop"] == "docs/child"
    assert payload["carry"] == 0
    # The older root listing never reached the screen or S.entries.
    assert payload["entries"] == ["docs", "z"]
    assert all("stale.txt" not in render["rows"] for render in payload["renders"])
