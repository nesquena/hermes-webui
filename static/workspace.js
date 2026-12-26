async function api(path,opts={}){
  // #7435: opt-in for keyed POST /api/chat/start. A retry that reaches the server
  // while the first attempt is still being admitted waits there, then gets
  // 409 idempotency_in_flight. Failing the caller then would let it start the same
  // request again under a new key, so ask again with the SAME opts (same key, same
  // body) after Retry-After until the server replays the admitted result, runs the
  // request after the first attempt released the key, or inFlightRetryMs runs out.
  // Any other error, including 409 idempotency_conflict, is thrown at once.
  if(opts&&Number(opts.inFlightRetryMs)>0){
    const {inFlightRetryMs,...rest}=opts;
    const deadline=Date.now()+Number(inFlightRetryMs);
    for(;;){
      // _deadlineAt: the inner call's own network-error retries obey the same
      // deadline, so one bound governs every POST this loop sends.
      try{ return await api(path,{...rest,_deadlineAt:deadline}); }
      catch(e){
        let body=null;
        try{ body=(e&&e.status===409&&e.body)?JSON.parse(e.body):null; }catch(_){ body=null; }
        if(!body||body.code!=='idempotency_in_flight'||Date.now()>=deadline) throw e;
        const waitS=Math.min(5,Math.max(1,Number(body.retry_after_seconds)||1));
        await new Promise(resolve=>setTimeout(resolve,waitS*1000));
        // The wait itself can outlast the budget (e.g. a suspended tab delivers the
        // timer late): never send another POST past the deadline; give up with the
        // in-flight answer we already have.
        if(Date.now()>=deadline) throw e;
      }
    }
  }
  // Strip leading slash so URL resolves relative to location.href (supports subpath mounts)
  const rel = path.startsWith('/') ? path.slice(1) : path;
  const url=new URL(rel,document.baseURI||location.href);
  const timeoutMs=Object.prototype.hasOwnProperty.call(opts,'timeoutMs')?opts.timeoutMs:30000;
  const timeoutToast=opts.timeoutToast!==false;
  const redirect401=opts.redirect401!==false;
  const maxAttempts=Object.prototype.hasOwnProperty.call(opts,'retries')?Math.max(0,Number(opts.retries)||0)+1:3;
  const retryTimeouts=opts.retryTimeouts===true;
  const retryStatuses=Array.isArray(opts.retryStatuses)?opts.retryStatuses.map(Number).filter(Number.isFinite):[];
  const retryDelayMs=Object.prototype.hasOwnProperty.call(opts,'retryDelayMs')?Math.max(0,Number(opts.retryDelayMs)||0):350;
  const deadlineAt=(typeof opts._deadlineAt==='number'&&Number.isFinite(opts._deadlineAt))?opts._deadlineAt:null;
  // Retry up to 2 times on network errors (e.g. stale keep-alive after long idle).
  // Callers may opt into retrying timeouts / transient server statuses for idempotent GETs.
  let lastErr;
  for(let attempt=0;attempt<maxAttempts;attempt++){
    // Set by the in-flight loop above: a retry whose delay ran past its deadline
    // (e.g. a suspended tab firing the timer late) is not sent.
    if(attempt>0&&deadlineAt!==null&&Date.now()>=deadlineAt) throw lastErr;
    let controller=null;
    let timeoutId=null;
    let didTimeout=false;
    let upstreamSignal=null;
    let upstreamAbort=null;
    try{
      const fetchOpts={...opts};
      delete fetchOpts.timeoutMs;
      delete fetchOpts.timeoutToast;
      delete fetchOpts.redirect401;
      delete fetchOpts.retries;
      delete fetchOpts.retryTimeouts;
      delete fetchOpts.retryStatuses;
      delete fetchOpts.retryDelayMs;
      delete fetchOpts._deadlineAt;
      delete fetchOpts.statusOnly;

      const useTimeout=Number.isFinite(Number(timeoutMs))&&Number(timeoutMs)>0;
      if(useTimeout&&typeof AbortController!=='undefined'){
        controller=new AbortController();
        upstreamSignal=fetchOpts.signal||null;
        if(upstreamSignal){
          upstreamAbort=()=>controller.abort(upstreamSignal.reason);
          if(upstreamSignal.aborted) upstreamAbort();
          else upstreamSignal.addEventListener('abort',upstreamAbort,{once:true});
        }
        fetchOpts.signal=controller.signal;
      }
      const requestPromise=(async()=>{
        const res=await fetch(url.href,{credentials:'include',headers:{'Content-Type':'application/json'},...fetchOpts});
        if(!res.ok){
          // 401 means the auth session expired. Redirect to login so the user can
          // re-authenticate. This is especially important for iOS PWA (standalone mode)
          // and for subpath mounts like /hermes/, where /login escapes to the site root.
          if(res.status===401){
            // #5578: if we're ALREADY on the login page, appending
            // window.location.pathname+search (which contains ?next=…) into a
            // fresh next= wraps the login URL into itself and re-encodes it —
            // exponential URL growth on each expired-auth bounce until the tab
            // breaks. On the login page, just reload login WITHOUT a next (the
            // page preserves its own inner next); elsewhere, capture the path.
            if(redirect401){
              // Already on the login page? Reload login WITHOUT a next.
              const _p=(window.location.pathname||'').replace(/\/+$/,'');
              if(/(?:^|\/)login$/.test(_p)){
                window.location.href='login';
              }else{
                window.location.href='login?next='+encodeURIComponent(window.location.pathname+window.location.search);
              }
            }
            // Callers can opt out of navigation and handle the unauthenticated state themselves.
            return;
          }
          const text=await res.text();
          // Parse JSON error body and surface the human-readable message,
          // rather than showing raw JSON like {"error":"Profile 'x' does not exist."}
          let message=text;
          try{const j=JSON.parse(text);message=j.error||j.message||text;}catch(e){}
          // Attach the raw HTTP context so callers can branch on status (404 stale-session
          // cleanup, 401 redirect, 503 retry, etc.) without re-parsing the message string.
          const err=new Error(message);
          err.status=res.status;
          err.statusText=res.statusText;
          err.body=text;
          throw err;
        }
        if(opts.statusOnly===true){
          // #6710 (gate re-review, item 2): the caller only needs the status line
          // — the preview reachability probe. Drop the body instead of buffering
          // it: the inline HTML route answers with the whole document and
          // `Accept-Ranges: none`, so a plain probe streamed the entire file once
          // for the probe and again for the iframe (measured: probe 1.80–1.99 s
          // vs 0.06–0.33 s on a 3.3 MB page at 2 MB/s).
          try{
            if(controller) controller.abort();
            else if(res.body&&typeof res.body.cancel==='function') res.body.cancel();
          }catch(_){}
          return {status:res.status};
        }
        const ct=res.headers.get('content-type')||'';
        return ct.includes('application/json')?await res.json():await res.text();
      })();
      return useTimeout?await Promise.race([
        requestPromise,
        new Promise((_,reject)=>{
          timeoutId=setTimeout(()=>{
            didTimeout=true;
            if(controller) controller.abort();
            const err=new Error('Request timed out. Please try again.');
            err.name='TimeoutError';
            err.timeout=true;
            reject(err);
          },Number(timeoutMs));
        })
      ]):await requestPromise;
    }catch(e){
      lastErr=e;
      const isTimeout=didTimeout||(e&&(e.timeout===true||e.name==='TimeoutError'));
      if(isTimeout){
        if(retryTimeouts&&attempt<2&&attempt<maxAttempts-1){
          if(retryDelayMs) await new Promise(resolve=>setTimeout(resolve,retryDelayMs*Math.pow(2,attempt)));
          continue;
        }
        const err=(e&&e.name==='TimeoutError')?e:new Error('Request timed out. Please try again.');
        err.name='TimeoutError';
        err.timeout=true;
        if(timeoutToast&&typeof showToast==='function') showToast('Request timed out. Please try again.',5000,'error');
        throw err;
      }
      // Only retry on network errors (TypeError from fetch), not on HTTP errors
      // that were already thrown above. Re-throw 401 redirects immediately.
      if(e.message&&/401/.test(e.message)) throw e;
      if(attempt<2&&attempt<maxAttempts-1 && (e instanceof TypeError || retryStatuses.includes(Number(e.status)))){
        if(retryDelayMs) await new Promise(resolve=>setTimeout(resolve,retryDelayMs*Math.pow(2,attempt)));
        continue;
      }
      throw e;
    }finally{
      if(timeoutId) clearTimeout(timeoutId);
      if(upstreamSignal&&upstreamAbort) upstreamSignal.removeEventListener('abort',upstreamAbort);
    }
  }
  throw lastErr;
}

function recordClientSSEError(source, details={}){
  try{
    const payload={
      event:'sse_error',
      source:String(source||'unknown'),
      ready_state:details.ready_state,
      session_id:details.session_id||null,
      stream_id:details.stream_id||null,
      visibility_state:(typeof document!=='undefined'&&document.visibilityState)||'unknown',
      online:(typeof navigator!=='undefined'&&typeof navigator.onLine==='boolean')?navigator.onLine:null,
      url_path:(typeof location!=='undefined'&&location.pathname)||'/',
      reason:details.reason||'EventSource.onerror',
    };
    void api('/api/client-events/log',{method:'POST',body:JSON.stringify(payload),timeoutMs:3000,timeoutToast:false}).catch(()=>{});
  }catch(_){}
}

// Persist/restore expanded directory state per workspace in localStorage
function _wsExpandKey(){
  const ws=S.session&&S.session.workspace;
  return ws?'hermes-webui-expanded:'+ws:null;
}
function _saveExpandedDirs(){
  const key=_wsExpandKey();if(!key)return;
  try{localStorage.setItem(key,JSON.stringify([...(S._expandedDirs||new Set())]));}catch(e){}
}
function _restoreExpandedDirs(){
  const key=_wsExpandKey();
  if(!key){S._expandedDirs=new Set();return;}
  try{
    const raw=localStorage.getItem(key);
    S._expandedDirs=raw?new Set(JSON.parse(raw)):new Set();
  }catch(e){S._expandedDirs=new Set();}
}

function _escapeGrantStore(){
  if(!S._escapeGrants) S._escapeGrants = Object.create(null);
  return S._escapeGrants;
}

function _normalizeWorkspaceRelPath(path){
  let raw = String(path || '').trim().replace(/\\/g, '/');
  if(!raw || raw === '.') return '.';
  if(raw.startsWith('/')) return '';
  const parts = [];
  for(const part of raw.split('/')){
    if(!part || part === '.') continue;
    if(part === '..'){
      if(parts.length) parts.pop();
      else return '';
      continue;
    }
    parts.push(part);
  }
  return parts.length ? parts.join('/') : '.';
}

function _isSameOrChildPath(base, path){
  const normalizedBase = _normalizeWorkspaceRelPath(base);
  const normalizedPath = _normalizeWorkspaceRelPath(path);
  if(!normalizedBase || !normalizedPath) return false;
  if(normalizedBase === '.') return true;
  return normalizedPath === normalizedBase || normalizedPath.startsWith(`${normalizedBase}/`);
}

function _workspaceEscapeGrantForPath(path){
  const grants = _escapeGrantStore();
  const normalizedPath = _normalizeWorkspaceRelPath(path);
  if(!normalizedPath || !S.session || !S.session.session_id) return null;
  const sessionId = S.session.session_id;
  let best = null;
  for(const root of Object.keys(grants)){
    const grant = grants[root];
    if(!grant || grant.sessionId !== sessionId) continue;
    if(grant.expiresAt && Date.now() >= grant.expiresAt){
      delete grants[root];
      continue;
    }
    if(!_isSameOrChildPath(root, normalizedPath)) continue;
    if(!best || root.length > best.root.length) best = {root, grant};
  }
  return best ? best.grant : null;
}

function _workspaceEscapeExactGrant(path){
  const normalizedPath = _normalizeWorkspaceRelPath(path);
  const grant = _workspaceEscapeGrantForPath(normalizedPath);
  if(!grant) return null;
  return grant.path === normalizedPath ? grant : null;
}

function _storeWorkspaceEscapeGrant(data){
  if(!S.session || !data || !data.token) return null;
  const grants = _escapeGrantStore();
  const root = _normalizeWorkspaceRelPath(data.path || '');
  if(!root) return null;
  const grant = {
    sessionId: S.session.session_id,
    path: root,
    token: String(data.token),
    expiresAt: Number(data.expires_at || 0) * 1000,
    isDir: !!data.is_dir,
  };
  grants[root] = grant;
  return grant;
}

function _clearWorkspaceEscapeGrant(path){
  const grants = S._escapeGrants;
  if(!grants) return;
  const root = _normalizeWorkspaceRelPath(path);
  if(root && grants[root]) delete grants[root];
}

function _workspacePathIsReadOnly(path){
  return !!_workspaceEscapeGrantForPath(path || S.currentDir || '.');
}

function _workspaceRouteForPath(path, kind, opts={}){
  // Resolve the app-relative "/api/…" route against document.baseURI so the
  // URLs that are consumed OUTSIDE api() — previewImg.src, the media/pdf/html
  // frame src, the download anchor, window.open — keep working under a subpath
  // mount like /hermes/. A bare "/api/…" string resolves to the server root
  // there and 404s. (api() strips the leading slash and re-resolves against
  // baseURI itself, so routes passed through it are unaffected by already
  // being absolute.)
  const route=_workspaceRouteForPathRel(path, kind, opts);
  if(!route) return route;
  // Non-browser test harnesses have no document/location: keep the app-relative form.
  const base=(typeof document!=='undefined'&&document.baseURI)||(typeof location!=='undefined'&&location.href)||'';
  if(!base||!/^https?:\/\//i.test(base)) return route;
  const rel=route.startsWith('/') ? route.slice(1) : route;
  return new URL(rel, base).href;
}

function _workspaceRouteForPathRel(path, kind, opts={}){
  if(!S.session) return '';
  const normalizedPath = _normalizeWorkspaceRelPath(path);
  const grant = _workspaceEscapeGrantForPath(normalizedPath);
  const sessionId = encodeURIComponent(S.session.session_id);
  const params = new URLSearchParams({session_id:S.session.session_id, path:normalizedPath || '.'});
  if(grant){
    params.set('token', grant.token);
    if(kind === 'raw' && opts.download) params.set('download', '1');
    if(kind === 'raw' && opts.inline) params.set('inline', '1');
    if(kind === 'list') return `/api/escape/list?${params.toString()}`;
    if(kind === 'read') return `/api/escape/file/read?${params.toString()}`;
    if(kind === 'raw') return `/api/escape/file/raw?${params.toString()}`;
  }
  if(kind === 'list') return `/api/list?session_id=${sessionId}&path=${encodeURIComponent(normalizedPath || '.')}`;
  if(kind === 'read') return `/api/file?session_id=${sessionId}&path=${encodeURIComponent(normalizedPath || '.')}`;
  if(kind === 'raw'){
    const extra = [];
    if(opts.download) extra.push('download=1');
    // Inline previews intentionally preserve a literal &inline=1 marker in this file.
    if(opts.inline) extra.push('inline=1');
    const suffix = extra.length ? `&${extra.join('&')}` : '';
    return `/api/file/raw?session_id=${sessionId}&path=${encodeURIComponent(normalizedPath || '.')}${suffix}`;
  }
  return '';
}

async function authorizeWorkspaceEscapeNavigation(item){
  // Bound to the conversation on screen when the link was clicked: a stale answer
  // (another conversation opened, or a switch is pending) authorizes nothing.
  const session = S.session;
  if(!session || !item || !item.path) return null;
  const normalizedPath = _normalizeWorkspaceRelPath(item.path);
  const exactGrant = _workspaceEscapeExactGrant(normalizedPath);
  if(!exactGrant){
    const ok = await showConfirmDialog({
      title: item.name || normalizedPath,
      message: t('external_link_open_confirm'),
      confirmLabel: t('dialog_confirm_btn'),
      danger: false,
      hideCancel: true,
      focusCancel: false,
    });
    if(!ok || _sessionLeftScreen(session)) return null;
  }
  try{
    const data = await api('/api/escape/authorize', {
      method: 'POST',
      body: JSON.stringify({
        session_id: session.session_id,
        path: normalizedPath,
      }),
    });
    // Left while in flight: no grant for the pane now on screen, and the caller
    // must not navigate its tree into this conversation's link.
    if(_sessionLeftScreen(session)) return null;
    const grant = _storeWorkspaceEscapeGrant(data);
    if(!grant) throw new Error('Missing escape authorization token');
    showToast(t('external_link_read_only'), 2000);
    return grant;
  }catch(e){
    showToast(t('external_link_grant_expired') || (e && e.message ? e.message : String(e)), 5000, 'error');
    return null;
  }
}

let _workspacePanelActiveTab = 'files';
let _renderSessionArtifactsTimer = null;
let _workspaceTodosLastRenderedHash = null;

function _setWorkspacePanelTabDataset(){
  const panel = document.querySelector('.rightpanel');
  if(panel) panel.dataset.activeTab = _workspacePanelActiveTab;
}

function scheduleRenderSessionArtifacts(){
  if(_renderSessionArtifactsTimer) clearTimeout(_renderSessionArtifactsTimer);
  _renderSessionArtifactsTimer = setTimeout(()=>{
    _renderSessionArtifactsTimer = null;
    renderSessionArtifacts();
  }, 100);
}

function _workspaceTodosHash(items){
  if(!Array.isArray(items)) return '';
  let h=items.length+'|';
  for(let i=0;i<items.length;i++){
    const t=items[i]||{};
    h+=String(t.id==null?'':t.id)+'\x1f'+String(t.content==null?(t.text==null?'':t.text):t.content)+'\x1f'+String(t.status==null?'':t.status)+'\x1e';
  }
  return h;
}

function _workspaceTodosTabIsActive(){
  if(typeof window==='undefined'||window._workspaceTodosTab!==true) return false;
  if(typeof document==='undefined') return false;
  const rightPanel=document.querySelector('.rightpanel');
  if(!rightPanel||!rightPanel.dataset||rightPanel.dataset.activeTab!=='todos') return false;
  const tab=document.getElementById('workspaceTodosTab');
  const panel=document.getElementById('workspaceTodosPanel');
  return !!(tab&&panel&&!tab.hidden&&!panel.hidden);
}

function _resetWorkspaceTodosRenderCache(){
  _workspaceTodosLastRenderedHash=null;
}

function _refreshWorkspacePanelTodos(){
  if(!_workspaceTodosTabIsActive()) return;
  _loadWorkspacePanelTodos();
}

if(typeof document !== 'undefined'){
  if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', _setWorkspacePanelTabDataset, {once:true});
  else _setWorkspacePanelTabDataset();
}

function switchWorkspacePanelTab(tab){
  _workspacePanelActiveTab = tab === 'artifacts' ? 'artifacts' : tab === 'todos' ? 'todos' : 'files';
  _setWorkspacePanelTabDataset();
  const filesTab = $('workspaceFilesTab');
  const artifactsTab = $('workspaceArtifactsTab');
  const todosTab = $('workspaceTodosTab');
  if(filesTab){
    filesTab.classList.toggle('active', _workspacePanelActiveTab === 'files');
    filesTab.setAttribute('aria-selected', _workspacePanelActiveTab === 'files' ? 'true' : 'false');
  }
  if(artifactsTab){
    artifactsTab.classList.toggle('active', _workspacePanelActiveTab === 'artifacts');
    artifactsTab.setAttribute('aria-selected', _workspacePanelActiveTab === 'artifacts' ? 'true' : 'false');
  }
  if(todosTab){
    todosTab.classList.toggle('active', _workspacePanelActiveTab === 'todos');
    todosTab.setAttribute('aria-selected', _workspacePanelActiveTab === 'todos' ? 'true' : 'false');
  }
  const artifacts = $('workspaceArtifacts');
  if(artifacts) artifacts.hidden = _workspacePanelActiveTab !== 'artifacts';
  const todosPanel = $('workspaceTodosPanel');
  if(todosPanel) todosPanel.hidden = _workspacePanelActiveTab !== 'todos';
  if(_workspacePanelActiveTab === 'artifacts'){
    const ownerSessionId=S&&S.session&&S.session.session_id;
    renderSessionArtifacts();
    if(ownerSessionId) void _refreshSessionSkillUsageForOwner(ownerSessionId);
  }
  if(_workspacePanelActiveTab === 'todos') _loadWorkspacePanelTodos();
}

function _loadWorkspacePanelTodos(){
  const panel = $('workspaceTodosPanel');
  if(!panel) return;
  let todos = [];
  try{
    if(S && Array.isArray(S.todos)){
      todos = S.todos;
    } else if(S && S.session && S.session.todo_state && Array.isArray(S.session.todo_state.todos)){
      todos = S.session.todo_state.todos;
    } else if(typeof _legacyTodosFromMessages === 'function'){
      todos = _legacyTodosFromMessages() || [];
    }
  }catch(e){ todos = []; }
  if(!todos.length){
    panel.innerHTML = renderTodoEmptyState({centered:true});
    return;
  }
  panel.innerHTML = renderTodoRows(todos, {metadata:true});
}

function _escHtml(s){
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function _sessionSkillUsage(){
  const raw=S&&S.session&&S.session.skill_provenance;
  if(!raw||typeof raw!=='object'||Array.isArray(raw)) return [];
  return Object.keys(raw)
    .filter(name=>name&&Number.isInteger(raw[name])&&raw[name]>0)
    .map(name=>({name,count:raw[name]}))
    .sort((a,b)=>a.name.localeCompare(b.name));
}

const ARTIFACT_IGNORE_RE = /(^|\/)(?:\.git|\.hg|\.svn|node_modules|\.venv|venv|__pycache__|dist|build|\.next|\.cache)(?:\/|$)/;
// Canonical Hermes mutators plus MCP filesystem aliases that can create/edit files.
const ARTIFACT_MUTATION_TOOLS = new Set(['write_file','patch','edit_file','create_file','mcp_filesystem_write_file','mcp_filesystem_edit_file']);
// #5747: tools that mutate files through shell/python TEXT (sed -i, shell
// redirects, open(...,'w')) rather than a structured path arg. Their
// command/code/result text is scanned for the open preview's path so the
// preview still refreshes after such edits. Complements #5752 (which scoped
// these tools as a follow-up).
const ARTIFACT_TEXT_MUTATION_TOOLS = new Set(['terminal','execute_code']);

// #5747 re-gate (F2): collapse '.'/'..' segments so workdir-relative resolution
// and workspace containment are exact — no path can escape via '..'.
// Canonicalizes '/' vs '\' and normalizes Windows drive letters to uppercase.
function _collapseDotSegments(p){
  let str=String(p||'').replace(/\\/g,'/');
  if(/^\/[a-zA-Z]:/.test(str)) str=str.slice(1);
  const m=str.match(/^([a-zA-Z]:)(.*)/);
  if(m){
    const drive=m[1].toUpperCase();
    const rest=m[2];
    const parts=rest.split('/');
    const out=[];
    for(const part of parts){
      if(part===''||part==='.') continue;
      if(part==='..'){ if(out.length) out.pop(); }
      else out.push(part);
    }
    return drive + (out.length ? '/' + out.join('/') : (rest.startsWith('/') ? '/' : ''));
  }
  const isAbs=str.startsWith('/');
  const parts=str.split('/');
  const out=[];
  for(const part of parts){
    if(part===''||part==='.') continue;
    if(part==='..'){ if(out.length) out.pop(); }
    else out.push(part);
  }
  if(isAbs) return '/'+out.join('/');
  return out.join('/');
}

function _normalizeArtifactPath(path, opts){
  if(!path) return '';
  path = String(path).trim().replace(/[`"'<>),.;:]+$/g,'').replace(/^[`"'(<]+/g,'');
  if(!path || path.length > 240 || path.includes('://')) return '';
  path = path.replace(/\\/g, '/');
  // Canonicalize workspace-relative prefixes so a file-tree open ("foo.md") and a
  // tool arg recorded as "./foo.md" or "~/foo.md" compare equal for mutation
  // tracking; otherwise an agent edit via a ./-prefixed path leaves the open
  // preview stale (#3262 / pre-release regression-gate finding).
  path = path.replace(/^~\//,'').replace(/^(?:\.\/)+/,'');
  if(!path) return '';
  if(ARTIFACT_IGNORE_RE.test(path)) return '';
  // #5747 re-gate (F2): honor the tool's effective workdir when provided.
  // Resolve relative paths against it, collapse ../ segments, and require
  // containment inside the active workspace root — foreign/escaping paths are
  // rejected ('') and the result is normalized to a workspace-relative key so
  // it compares equal to the open preview's path.
  if(opts && opts.workdir){
    const rawRoot=(typeof S!=='undefined'&&S&&S.session&&S.session.workspace)
      ? String(S.session.workspace) : '';
    const root=rawRoot ? _collapseDotSegments(rawRoot).replace(/\/+$/,'') : '';
    const wd=opts.workdir ? _collapseDotSegments(opts.workdir).replace(/\/+$/,'') : '';
    let abs;
    if(path.startsWith('/') || /^[a-zA-Z]:/.test(path)) abs=path;
    else if(wd) abs=wd+'/'+path;
    else abs=path;
    abs=_collapseDotSegments(abs);
    if(root){
      if(abs===root) return '';
      if(!abs.startsWith(root+'/')) return ''; // foreign / escaping path
      path=abs.slice(root.length+1);
    } else {
      path=abs;
    }
  }
  // #5747: allow extension-less root files (Makefile, Dockerfile) when the path
  // comes from a structured tool arg ({allowBare:true}); text-mined candidates
  // keep the strict filter so prose like "hello" can't become an artifact.
  if(!(opts&&opts.allowBare)&&!/[./]/.test(path)) return '';
  return path;
}

function _artifactCandidatesFromText(text){
  if(!text || typeof text !== 'string') return [];
  const out = [];
  const seen = new Set();
  const add = (path) => {
    path = _normalizeArtifactPath(path);
    if(!path || seen.has(path)) return;
    seen.add(path); out.push({path, kind:'diff'});
  };
  // Fallback text mining is intentionally narrow: only diff/patch fences imply
  // the session changed a file. Prose mentions such as "edited package.json" are
  // too noisy for an Artifacts list that should track write/edit outputs.
  const fenced = /```(?:diff|patch)\s*\n[\s\S]*?```/gi;
  let m;
  while((m = fenced.exec(text))){
    const block = m[0];
    const fm = block.match(/(?:^|\n)(?:\+\+\+|---)\s+(?:[ab]\/)?([^\n\t]+)/);
    if(fm) add(fm[1].trim());
  }
  return out;
}

function _artifactCandidatesFromToolCall(tc){
  if(!tc) return [];
  const name = String(tc.name || '').replace(/^functions\./,'');
  const args = tc.arguments || tc.args || tc.input || {};
  const result = tc.result || tc.output || tc.snippet || '';
  const out = [];
  const add = (path, source=name || 'tool', addOpts) => {
    path = _normalizeArtifactPath(path, addOpts);
    if(path) out.push({path, kind:source});
  };
  if(ARTIFACT_MUTATION_TOOLS.has(name) && args && typeof args === 'object'){
    for(const key of ['path','file_path','source','destination']) add(args[key], name || 'tool', {allowBare:true});
    if(Array.isArray(args.paths)) args.paths.forEach(p=>add(p, name || 'tool', {allowBare:true}));
    if(Array.isArray(args.edits)) args.edits.forEach(e=>add(e&&e.path, name || 'tool', {allowBare:true}));
  }
  const resultText = typeof result === 'string' ? result : (result ? JSON.stringify(result) : '');
  // Tool results may include unified diffs from patch-style tools; scan those
  // narrowly after structured args so diff headers can still contribute paths.
  for(const a of _artifactCandidatesFromText(resultText)) out.push(a);
  if(!out.length && ARTIFACT_MUTATION_TOOLS.has(name)){
    const argsText = typeof args === 'string' ? args : JSON.stringify(args || {});
    for(const a of _artifactCandidatesFromText(argsText)) out.push(a);
  }
  return out;
}

// #5747 re-gate (F2): pending mutations are keyed by full visible owner
// (session/profile/workspace/stream) + normalized workspace-relative path, so a
// terminal/execute_code write in one session/profile/workspace can never
// refresh the preview of another. The live authorities are
// S.session.session_id, the string S.activeProfile, and S.session.workspace —
// not the phantom S.session?.id / S.activeProfile?.id / S.activeWorkspace?.id
// fields that were always undefined.
const _turnMutatedPreviewPaths = new Map(); // mutationKey(owner+path) -> entry{...owner, path}

function _currentMutationOwner(){
  return {
    sessionId: (S && S.session && S.session.session_id) ? String(S.session.session_id) : '',
    profile: (S && S.activeProfile) ? String(S.activeProfile) : 'default',
    workspace: (S && S.session && S.session.workspace) ? String(S.session.workspace) : '',
    streamId: (S && S.activeStreamId) ? String(S.activeStreamId) : '',
  };
}

function _mutationKey(owner, path){
  // #5747 re-gate (F2): keyed by durable pane ownership only. S.activeStreamId is
  // transient — the stream-done path clears it before the settled replay runs —
  // so including it orphaned every entry recorded under that stream and the
  // pending refresh could never fire. streamId stays on the owner record for
  // logging; it is not part of the identity.
  return JSON.stringify([owner.sessionId, owner.profile, owner.workspace, path]);
}

// Stable identity of already-consumed tool events (F3): the live tool_complete
// handler consumes each mutation exactly once, and the stream-settle replay
// (noteWorkspaceMutationsFromToolCalls) must not re-add those same events
// (settlement double-add). The object flag travels with the call through
// _mergeSettledToolCallsWithLiveMetadata; the tid set is a second net for
// merged copies that lost the flag.
let _consumedMutationToolIds = new Set();
const _CONSUMED_MUTATION_TOOL_IDS_MAX = 400;

function _toolMutationIdentity(tc){
  if(!tc||typeof tc!=='object') return '';
  const id=tc.tid||tc.tool_call_id||tc.tool_use_id||tc.call_id||tc.id||'';
  if(id) return 'tid:'+String(id);
  let argsStr='';
  try{ argsStr=JSON.stringify(tc.arguments||tc.args||tc.input||{}); }catch(_){}
  return 'sig:'+String(tc.name||'')+'|'+argsStr+'|'+String(tc.preview||tc.snippet||'').slice(0,80);
}

function resetTurnWorkspaceMutations(){
  _turnMutatedPreviewPaths.clear();
  _consumedMutationToolIds.clear();
}

// #5747: terminal/execute_code don't expose a structured path arg — the
// mutation target lives in the shell command / python code / tool result text.
// Extract only the TARGETS of recognized write operations (sed -i, shell
// redirects, patch -o, open(...,'w'), write_file(...)) so a mere path mention
// in prose is never treated as a mutation (F2: mention ≠ change). Each target
// is resolved against the tool's workdir below.
// #5747 re-gate (round 6): tracks effective directory across cd commands.
function _textWriteOpTargets(text, opts){
  if(!text || typeof text !== 'string') return [];

  // Split command text into top-level segments separated by ;, &&, ||, |, &, or newline,
  // respecting quotes and backslash escaping. File descriptor duplications like 2>&1
  // are preserved within their command segment. Separator kinds are preserved so subshell
  // constructs (pipelines, background jobs) can be distinguished from parent-shell sequences.
  const splitSegments=(t)=>{
    const segments=[];
    let cur='';
    let start=-1;
    let quote=null;
    for(let i=0;i<t.length;i++){
      const ch=t[i];
      if(quote==="'"){
        cur+=ch;
        if(ch==="'") quote=null;
      }else if(quote==='"'){
        cur+=ch;
        if(ch==='\\'&&i+1<t.length){ i++; cur+=t[i]; }
        else if(ch==='"') quote=null;
      }else{
        if(ch==="'"||ch==='"'){
          if(start<0) start=i;
          quote=ch;
          cur+=ch;
        }else if(ch==='\\'&&i+1<t.length){
          if(start<0) start=i;
          cur+=ch+t[i+1];
          i++;
        }else if(ch==='\n'||ch===';'){
          if(cur.trim()) segments.push({text:cur, sep:ch, start:start>=0?start:i});
          cur='';
          start=-1;
        }else if(ch==='&'){
          if(/>\s*$/.test(cur)){
            cur+=ch;
          }else if(i+1<t.length && t[i+1]==='&'){
            if(cur.trim()) segments.push({text:cur, sep:'&&', start:start>=0?start:i});
            cur='';
            start=-1;
            i++;
          }else{
            if(cur.trim()) segments.push({text:cur, sep:'&', start:start>=0?start:i});
            cur='';
            start=-1;
          }
        }else if(ch==='|'){
          if(i+1<t.length && t[i+1]==='|'){
            if(cur.trim()) segments.push({text:cur, sep:'||', start:start>=0?start:i});
            cur='';
            start=-1;
            i++;
          }else{
            if(cur.trim()) segments.push({text:cur, sep:'|', start:start>=0?start:i});
            cur='';
            start=-1;
          }
        }else{
          if(!/\s/.test(ch) && start<0) start=i;
          cur+=ch;
        }
      }
    }
    if(cur.trim()) segments.push({text:cur, sep:null, start:start>=0?start:t.length});
    return segments;
  };

  const out=[];
  const outDetailed=[];
  const withDirs=Boolean(opts && opts.withDirs);
  let currentDir=(opts && opts.workdir!==undefined) ? (opts.workdir===null ? null : String(opts.workdir)) : '';
  const push=(t, dir)=>{
    if(!t) return;
    const s=String(t).trim().replace(/^['"`]+|['"`;,]+$/g,'').replace(/\\/g, '/');
    if(s){
      out.push(s);
      const wd=(dir!==undefined) ? dir : currentDir;
      if(withDirs) outDetailed.push({target:s, workdir:wd});
    }
  };
  const isWriteMode=(mode)=>{
    const m=String(mode||'').toLowerCase();
    return /^[rwa]b?\+?$/.test(m) && (m[0]==='w'||m[0]==='a'||m.includes('+'));
  };
  const tokenize=(seg)=>{
    const toks=[];
    let cur='';
    let inTok=false;
    let quote=null;
    for(let i=0;i<seg.length;i++){
      const ch=seg[i];
      if(quote==="'"){
        if(ch==="'") quote=null;
        else cur+=ch;
      }else if(quote==='"'){
        if(ch==='"') quote=null;
        else if(ch==='\\'&&i+1<seg.length){
          if(seg[i+1]==='"'||seg[i+1]==='\\'||seg[i+1]==='$'||seg[i+1]==='`'){
            i++; cur+=seg[i];
          }else{
            cur+='/';
          }
        }else cur+=ch;
      }else{
        if(ch==="'"||ch==='"'){
          inTok=true;
          quote=ch;
        }else if(ch==='\\'&&i+1<seg.length){
          inTok=true;
          if(seg[i+1]==='\\'){
            i++;
            cur+='/';
          }else if(/[a-zA-Z0-9_.]/.test(seg[i+1])){
            cur+='/';
          }else{
            i++;
            cur+=seg[i];
          }
        }else if(/\s/.test(ch)){
          if(inTok){ toks.push(cur); cur=''; inTok=false; }
        }else{
          inTok=true;
          cur+=ch;
        }
      }
    }
    if(inTok) toks.push(cur);
    return toks;
  };
  const updateCd=(seg)=>{
    const toks=tokenize(seg);
    if(!toks.length) return;
    let idx=0;
    while(idx<toks.length && /^[a-zA-Z_][a-zA-Z0-9_]*=/.test(toks[idx])) idx++;
    if(idx>=toks.length || toks[idx]!=='cd') return;
    idx++;
    while(idx<toks.length && toks[idx].startsWith('-') && toks[idx]!=='-'){
      if(toks[idx]==='--'){ idx++; break; }
      idx++;
    }
    let targetDir=null;
    while(idx<toks.length){
      const tok=toks[idx];
      if(tok.startsWith('>') || tok.startsWith('<') || /^\d+>/.test(tok)){
        idx++;
        continue;
      }
      targetDir=tok;
      break;
    }
    if(targetDir===null || targetDir===''){
      currentDir=null;
      return;
    }
    if(targetDir==='-' || targetDir.includes('$') || targetDir.includes('`') ||
       targetDir.includes('*') || targetDir.includes('?') || targetDir.includes('[') ||
       targetDir.includes('(') || targetDir.includes(')') || targetDir.startsWith('~')){
      currentDir=null;
      return;
    }
    const normTarget=String(targetDir).replace(/\\/g, '/');
    const isAbs=normTarget.startsWith('/') || /^[a-zA-Z]:/.test(normTarget);
    if(isAbs){
      currentDir=_collapseDotSegments(normTarget).replace(/\/+$/,'');
    }else if(currentDir!==null){
      const base=currentDir ? currentDir : '';
      currentDir=_collapseDotSegments(base+'/'+normTarget).replace(/\/+$/,'');
    }
  };

  const segments=splitSegments(text);
  for(let i=0;i<segments.length;i++){
    const segInfo=segments[i];
    segInfo.dir=currentDir;
    const seg=segInfo.text;
    const nextSep=segInfo.sep;
    const prevSep=i>0 ? segments[i-1].sep : null;
    const isSubshell=(nextSep==='|' || prevSep==='|' || nextSep==='&');
    let m;
    // 1. shell redirects: `> file` / `>> file` (excludes numeric-fd / stderr dup
    //    forms like `2> err.log` and `2>&1` — those don't mutate the target).
    // #5747 re-gate (round 8): accept >, >>, 1>, 1>> with or without whitespace,
    // keeping operand quoting and backslash escapes intact.
    let segQuote=null;
    for(let j=0;j<seg.length;j++){
      const ch=seg[j];
      if(segQuote==="'"){
        if(ch==="'") segQuote=null;
      }else if(segQuote==='"'){
        if(ch==='\\'&&j+1<seg.length) j++;
        else if(ch==='"') segQuote=null;
      }else{
        if(ch==="'"||ch==='"'){
          segQuote=ch;
        }else if(ch==='\\'&&j+1<seg.length){
          j++;
        }else if(ch==='>'){
          const opStart=j;
          let opEnd=j;
          if(j+1<seg.length && seg[j+1]==='>'){
            j++;
            opEnd=j;
          }
          let k=opStart-1;
          while(k>=0 && /\d/.test(seg[k])) k--;
          const fdStr=seg.slice(k+1, opStart);
          const isStdout=(fdStr==='' || fdStr==='1') && (opStart===0 || seg[opStart-1]!=='<');
          let p=opEnd+1;
          while(p<seg.length && /\s/.test(seg[p])) p++;
          let target='';
          let opQuote=null;
          let q=p;
          for(;q<seg.length;q++){
            const c=seg[q];
            if(opQuote==="'"){
              if(c==="'") opQuote=null;
              else target+=c;
            }else if(opQuote==='"'){
              if(c==='"') opQuote=null;
              else if(c==='\\'&&q+1<seg.length){
                if(seg[q+1]==='"'||seg[q+1]==='\\'||seg[q+1]==='$'||seg[q+1]==='`'){
                  q++; target+=seg[q];
                }else{
                  target+='/';
                }
              }else target+=c;
            }else{
              if(c==="'"||c==='"'){
                opQuote=c;
              }else if(c==='\\'&&q+1<seg.length){
                if(seg[q+1]==='\\'){
                  q++; target+='/';
                }else if(/[a-zA-Z0-9_.]/.test(seg[q+1])){
                  target+='/';
                }else{
                  q++; target+=seg[q];
                }
              }else if(/\s/.test(c) || c===';' || c==='&' || c==='|' || c==='<' || c==='>' || c==='(' || c===')'){
                break;
              }else{
                target+=c;
              }
            }
          }
          if(isStdout && target && !/^&?\d+$/.test(target)) push(target);
          if(q>opEnd) j=q-1;
        }
      }
    }
    // 2. `sed -i ... <file>` — file operands of the sed invocation.
    const sedRe=/(?:^|[\s;|&])sed\s+-i\b/g;
    while((m=sedRe.exec(seg))){
      let quote=null;
      let end=seg.length;
      for(let i=sedRe.lastIndex;i<seg.length;i++){
        const ch=seg[i];
        if(quote){
          if(ch===quote) quote=null;
          else if(quote==='"'&&ch==='\\'&&i+1<seg.length) i++;
        }else{
          if(ch==="'"||ch==='"') quote=ch;
          else if(ch==='\\'&&i+1<seg.length) i++;
          else if(ch===';'||ch==='|'||ch==='&'||ch==='\n'){
            end=i;
            break;
          }
        }
      }
      const s=seg.slice(sedRe.lastIndex,end);
      sedRe.lastIndex=end;
      const toks=tokenize(s||'');
      let hasScript=false;
      let endOfOptions=false;
      for(let i=0;i<toks.length;i++){
        const tok=toks[i];
        if(!endOfOptions && tok==='--'){
          endOfOptions=true;
          continue;
        }
        if(!endOfOptions && tok.startsWith('-') && tok!=='-'){
          if(tok==='-e'||tok==='--expression'){
            hasScript=true;
            if(i+1<toks.length) i++;
          }else if((tok.startsWith('-e')&&!tok.startsWith('--'))||tok.startsWith('--expression=')){
            hasScript=true;
          }else if(tok==='-f'||tok==='--file'){
            hasScript=true;
            if(i+1<toks.length) i++;
          }else if((tok.startsWith('-f')&&!tok.startsWith('--'))||tok.startsWith('--file=')){
            hasScript=true;
          }
          continue;
        }
        if(!hasScript){
          hasScript=true;
        }else{
          push(tok);
        }
      }
    }
    // 3. `patch ... -o <file>`.
    const patchRe=/\bpatch\b([^;|&\n]*?)\s+-o\s+(?:"([^"]+)"|'([^']+)'|([^\s;|&<>"'`]+))/g;
    while((m=patchRe.exec(seg))){
      push(m[2]||m[3]||m[4]);
    }

    // Update effective directory for subsequent segments if this segment was `cd`
    // (a `cd` that runs in a subshell pipeline or background job must not move the parent directory).
    if(!isSubshell) updateCd(seg);
  }

  // Effective directory at character offset `pos` in `text` across preceding segments.
  const dirAt=(pos)=>{
    let d=(opts && opts.workdir!==undefined) ? (opts.workdir===null ? null : String(opts.workdir)) : '';
    for(const seg of segments){
      if(seg.start<=pos){
        d=seg.dir;
      }else{
        break;
      }
    }
    return d;
  };

  // Python write ops embedded in code/command text: parsed across full text so
  // calls whose arguments span newlines are captured without duplicating mode checks,
  // resolving against the effective directory in force at the call site.
  // #5747 re-gate (round 8): supports keyword file=/mode= arguments in any combination.
  const openRe=/\bopen\s*\(/g;
  let pyM;
  while((pyM=openRe.exec(text))){
    const callIndex=pyM.index;
    let depth=1;
    let quote=null;
    let end=-1;
    for(let j=openRe.lastIndex;j<text.length;j++){
      const c=text[j];
      if(quote==="'"){
        if(c==='\\'&&j+1<text.length) j++;
        else if(c==="'") quote=null;
      }else if(quote==='"'){
        if(c==='\\'&&j+1<text.length) j++;
        else if(c==='"') quote=null;
      }else{
        if(c==="'"||c==='"') quote=c;
        else if(c==='(') depth++;
        else if(c===')'){
          depth--;
          if(depth===0){ end=j; break; }
        }
      }
    }
    if(end===-1) continue;
    const argsStr=text.slice(openRe.lastIndex, end);
    openRe.lastIndex=end+1;
    const args=[];
    let curArg='';
    let aQuote=null;
    for(let j=0;j<argsStr.length;j++){
      const c=argsStr[j];
      if(aQuote==="'"){
        curArg+=c;
        if(c==='\\'&&j+1<argsStr.length){ j++; curArg+=argsStr[j]; }
        else if(c==="'") aQuote=null;
      }else if(aQuote==='"'){
        curArg+=c;
        if(c==='\\'&&j+1<argsStr.length){ j++; curArg+=argsStr[j]; }
        else if(c==='"') aQuote=null;
      }else{
        if(c==="'"||c==='"'){
          aQuote=c;
          curArg+=c;
        }else if(c===','){
          args.push(curArg.trim());
          curArg='';
        }else{
          curArg+=c;
        }
      }
    }
    if(curArg.trim()) args.push(curArg.trim());

    let filePath=null;
    let mode=null;
    for(let idx=0;idx<args.length;idx++){
      const arg=args[idx];
      const fileKw=/^\s*file\s*=\s*(?:"((?:\\.|[^"\\])+)"|'((?:\\.|[^'\\])+)')\s*$/.exec(arg);
      if(fileKw){
        filePath=fileKw[1]||fileKw[2];
        continue;
      }
      const modeKw=/^\s*mode\s*=\s*(?:"((?:\\.|[^"\\])*)"|'((?:\\.|[^'\\])*)')\s*$/.exec(arg);
      if(modeKw){
        mode=modeKw[1]||modeKw[2];
        continue;
      }
      if(idx===0 && !/^\s*file\s*=/.test(arg)){
        const posFile=/^\s*(?:"((?:\\.|[^"\\])+)"|'((?:\\.|[^'\\])+)')\s*$/.exec(arg);
        if(posFile && filePath===null){
          filePath=posFile[1]||posFile[2];
          continue;
        }
      }
      if(idx===1 && !/^\s*mode\s*=/.test(arg)){
        const posMode=/^\s*(?:"((?:\\.|[^"\\])*)"|'((?:\\.|[^'\\])*)')\s*$/.exec(arg);
        if(posMode && mode===null){
          mode=posMode[1]||posMode[2];
          continue;
        }
      }
    }
    if(filePath && isWriteMode(mode)) push(filePath, dirAt(callIndex));
  }
  const wfRe=/\bwrite_file\s*\(\s*(?:"([^"]+)"|'([^']+)')/g;
  while((pyM=wfRe.exec(text))) push(pyM[1]||pyM[2], dirAt(pyM.index));
  return withDirs ? outDetailed : out;
}

// Write-op targets resolved to canonical workspace-relative paths (or dropped
// when they escape the active workspace). `workdir` is the tool's effective
// working directory (args.workdir, falling back to the session workspace).
function _textPathTokens(text, workdir){
  if(!text || typeof text !== 'string') return [];
  const out=[];
  for(const item of _textWriteOpTargets(text, {withDirs:true, workdir:workdir})){
    const raw=(item && typeof item==='object') ? item.target : item;
    const targetWd=(item && typeof item==='object' && item.workdir!==undefined) ? item.workdir : workdir;
    if(targetWd===null){
      const norm=String(raw||'').replace(/\\/g, '/');
      const isAbs=norm.startsWith('/') || /^[a-zA-Z]:/.test(norm);
      if(!isAbs) continue;
      const safeWd=(typeof S!=='undefined'&&S&&S.session&&S.session.workspace) || '/';
      const p=_normalizeArtifactPath(raw,{allowBare:true, workdir:safeWd});
      if(p && !out.includes(p)) out.push(p);
      continue;
    }
    const p=_normalizeArtifactPath(raw,{allowBare:true, workdir:targetWd});
    if(p && !out.includes(p)) out.push(p);
  }
  return out;
}

function noteWorkspaceMutationsFromToolCall(tc){
  // F3: consume each tool event once — the live tool_complete handler records
  // the mutation; the stream-settle replay (noteWorkspaceMutationsFromToolCalls)
  // must not re-add the same event (settlement double-add).
  if(tc && typeof tc==='object' && tc._workspaceMutationConsumed) return;
  const ident=_toolMutationIdentity(tc);
  if(ident&&_consumedMutationToolIds.has(ident)) return;
  if(ident){
    if(_consumedMutationToolIds.size>=_CONSUMED_MUTATION_TOOL_IDS_MAX) _consumedMutationToolIds=new Set();
    _consumedMutationToolIds.add(ident);
  }
  const owner=_currentMutationOwner();
  // F1: candidates are already normalized — structured ones with
  // {allowBare:true}, so extension-less root files (Makefile, Dockerfile)
  // survive. Insert them directly; do not re-normalize without allowBare
  // (that would drop `Makefile` before it ever reaches the mutation sink).
  for(const a of _artifactCandidatesFromToolCall(tc)){
    const path=a.path;
    if(path) _turnMutatedPreviewPaths.set(_mutationKey(owner,path),{...owner,path:path});
  }
  // #5747: text-based mutation tools (terminal/execute_code) — scan command,
  // code, and result text so preview auto-refresh works for shell/python edits.
  // F2: only explicit write-op TARGETS count (a mere path mention is never a
  // mutation), and every candidate is resolved against the tool's effective
  // workdir (args.workdir → S.session.workspace) and rejected when it escapes
  // the active workspace. Entries are keyed by owner+path, not path alone.
  const name = String(tc && tc.name || '').replace(/^functions\./,'');
  if(ARTIFACT_TEXT_MUTATION_TOOLS.has(name)){
    const args = (tc && (tc.arguments || tc.args || tc.input)) || {};
    const result = (tc && (tc.result || tc.output || tc.snippet)) || '';
    const workdir = (args && typeof args==='object' && args.workdir)
      || (S && S.session && S.session.workspace) || '.';
    // #5747 re-gate (F1): the write-op parser expects RAW command/code text — its
    // shell anchors require whitespace before the operator and JSON framing puts a
    // quote or colon there, while escaping hides the target. Scan the canonical
    // payload fields instead of JSON.stringify(args); args.workdir stays the
    // normalization metadata. Result text is a separate source and still goes
    // through the same strict write-op extractor, so a mere path mention never
    // counts as a mutation (F2: mention != change).
    const texts = [];
    if(typeof args === 'string') texts.push(args);
    else if(args && typeof args === 'object'){
      if(typeof args.command === 'string') texts.push(args.command);
      if(typeof args.code === 'string') texts.push(args.code);
    }
    if(typeof result === 'string') texts.push(result);
    else if(result) texts.push(JSON.stringify(result));
    for(const t of texts){
      for(const p of _textPathTokens(t, workdir)){
        const key=_mutationKey(owner,p);
        if(!_turnMutatedPreviewPaths.has(key)) _turnMutatedPreviewPaths.set(key,{...owner,path:p});
      }
    }
  }
  if(tc && typeof tc==='object') tc._workspaceMutationConsumed=true;
}

function noteWorkspaceMutationsFromToolCalls(toolCalls){
  if(!Array.isArray(toolCalls)) return;
  for(const tc of toolCalls) noteWorkspaceMutationsFromToolCall(tc);
}

function _isOpenPreviewPathMutated(){
  if(!_previewCurrentPath) return false;
  const current=_normalizeArtifactPath(_previewCurrentPath, {allowBare:true});
  if(!current) return false;
  // F2: ownership is encoded in the key (session/profile/workspace/stream + path).
  return _turnMutatedPreviewPaths.has(_mutationKey(_currentMutationOwner(),current));
}

let _previewRefreshPromise = null;

// F3 (re-gate 2026-10-29): the preview's stale-read contract is the base's
// ownership token — `_previewOpenOwned(openGen, sessionId, wsTreeGen)` — not a
// stream id. A run that ends clears `S.activeStreamId`, and keying staleness on
// it discarded the refresh for the last tool call of every turn (the very bug
// #5747 is about). Every async branch of openFile() therefore guards through
// _previewOpenOwned, and `clearPreview()` retires in-flight opens by bumping
// `_previewOpenGen`.

function _previewRefreshPublishBlocked(path){
  // #5747 (review 2026-11-22): one decision for both the drain pass and the
  // publish path — a refresh-triggered reload may not publish over an editor
  // that holds unsaved text for the same file. Any other file is unaffected.
  if(!path||!_previewCurrentPath) return false;
  if(_previewSavedText===null) return false;   // no baseline → nothing to lose
  const targetNorm=_normalizeArtifactPath(path,{allowBare:true});
  const currentNorm=_normalizeArtifactPath(_previewCurrentPath,{allowBare:true});
  if(!targetNorm||!currentNorm||targetNorm!==currentNorm) return false;
  return Boolean((typeof _previewHasUnsavedEdits==='function'&&_previewHasUnsavedEdits())
    ||(typeof _previewDirty!=='undefined'&&!!_previewDirty));
}

// Drain every pending mutation for the currently open preview, reloading via
// openFile() once per entry. A mutation recorded while a reload is in flight
// triggers another pass, so no mutation is dropped; concurrent triggers
// coalesce onto the single in-flight promise (F3: one mutation → at most one
// reload; N mutations → at most N sequential reloads).
async function _runPreviewRefreshLoop(){
  const failedKeys=new Set();
  while(true){
    if(!S||!S.session||!_previewCurrentPath) return;
    // Bind the pass to the file it was queued for: the awaited read must not
    // hand the drain to whatever pane the user opened meanwhile.
    const target=_previewCurrentPath;
    const current=_normalizeArtifactPath(target,{allowBare:true});
    if(!current) return;
    const owner=_currentMutationOwner();
    const key=_mutationKey(owner,current);
    if(failedKeys.has(key)) return;
    if(!_turnMutatedPreviewPaths.has(key)) return;
    // Re-checked on every pass, not just at the trigger: an edit that starts
    // while a read is in flight keeps its mutation pending for a later drain.
    if(typeof _previewRefreshPublishBlocked==='function'&&_previewRefreshPublishBlocked(target)) return;
    // Consume the entry before reloading so one mutation entry drives at most
    // one reload — even if further triggers race with the reload.
    const entry=_turnMutatedPreviewPaths.get(key)||{...owner,path:current};
    _turnMutatedPreviewPaths.delete(key);
    let ok=false;
    try{
      ok=await openFile(target,{bustCache:true});
    }catch(_){
      ok=false;
    }
    if(!ok){
      // A read that failed (or was retired) must not eat the only copy of the
      // mutation: restore it for a later trigger, never over a newer entry.
      if(!_turnMutatedPreviewPaths.has(key)) _turnMutatedPreviewPaths.set(key,entry);
      failedKeys.add(key);
      const nextTarget=_previewCurrentPath;
      const nextNorm=_normalizeArtifactPath(nextTarget,{allowBare:true});
      const nextKey=nextNorm?_mutationKey(_currentMutationOwner(),nextNorm):null;
      if(nextNorm && nextNorm!==current && nextKey && !failedKeys.has(nextKey)
         && _turnMutatedPreviewPaths.has(nextKey)
         && !(typeof _previewDirty!=='undefined'&&_previewDirty)
         && !(typeof _previewHasUnsavedEdits==='function'&&_previewHasUnsavedEdits())
         && !(typeof _previewRefreshPublishBlocked==='function'&&_previewRefreshPublishBlocked(nextTarget))){
        // #5747 (review 2026-11-23): the pane open now has its own pending
        // obligation and is eligible, so a retired read must not end the drain.
        // A's entry stays pending for a later trigger: it is never retried here
        // (failedKeys) and never overwrites a newer entry.
        continue;
      }
      return;
    }
    if(!_previewCurrentPath||_normalizeArtifactPath(_previewCurrentPath,{allowBare:true})!==current) return;
  }
}

async function refreshOpenPreviewIfMutated(){
  if(typeof _previewDirty!=='undefined'&&_previewDirty) return;
  // #8514 (review): a hidden editor's unsaved text must not be reloaded over.
  if(typeof _previewHasUnsavedEdits==='function'&&_previewHasUnsavedEdits()) return;
  if(!_isOpenPreviewPathMutated()) return;
  if(!_previewCurrentPath||!S.session) return;
  // Coalesce concurrent triggers onto the single in-flight refresh.
  if(_previewRefreshPromise) return _previewRefreshPromise;
  _previewRefreshPromise=_runPreviewRefreshLoop().finally(()=>{_previewRefreshPromise=null;});
  return _previewRefreshPromise;
}

function collectSessionArtifacts(){
  const items = [];
  const seen = new Set();
  const push = (path, source, structured) => {
    // #5747 re-gate (F5): structured candidates arrive already normalized by
    // _artifactCandidatesFromToolCall (which runs the allowBare pass for
    // extension-less root files), so re-normalizing them here silently discards
    // `Makefile` / `Dockerfile`. Only text-mined candidates need the strict
    // normalization — provenance decides, not the path shape.
    if(!structured) path = _normalizeArtifactPath(path);
    if(!path || seen.has(path)) return;
    seen.add(path); items.push({path, source});
  };
  // Source 1: session-level tool call summaries (may be empty when messages
  // carry their own tool metadata — see _syncToolCallsForLoadedMessages).
  for(const tc of (S.toolCalls || [])){
    for(const a of _artifactCandidatesFromToolCall(tc)) push(a.path, a.kind || tc.name || 'tool', true);
  }
  // Source 2 & 3: message-level data — both text-mined diffs and structured
  // tool_calls / tool_use content blocks that survive the S.toolCalls clear.
  for(const msg of (S.messages || [])){
    if(!msg) continue;
    const text = msg.content || msg.text || msg.message || '';
    // Text-mined diff/patch fences (existing path).
    if(typeof text === 'string'){
      for(const a of _artifactCandidatesFromText(text)) push(a.path, a.kind);
    }
    // Structured tool_calls array (OpenAI format: {function:{name,arguments}}).
    if(Array.isArray(msg.tool_calls)){
      for(const tc of msg.tool_calls){
        if(!tc || typeof tc !== 'object') continue;
        const fn = (tc.function && typeof tc.function === 'object') ? tc.function : tc;
        const name = fn.name || tc.name || '';
        let args = fn.arguments || tc.arguments || tc.args || tc.input || {};
        if(typeof args === 'string'){ try{ args = JSON.parse(args); }catch(_){} }
        const fakeTc = {name, args, result: tc.result || tc.output || ''};
        for(const a of _artifactCandidatesFromToolCall(fakeTc)) push(a.path, a.kind || name || 'tool', true);
      }
    }
    // Structured content array with tool_use blocks (Anthropic format).
    if(Array.isArray(msg.content)){
      for(const block of msg.content){
        if(!block || block.type !== 'tool_use') continue;
        let inp = block.input || {};
        if(typeof inp === 'string'){ try{ inp = JSON.parse(inp); }catch(_){} }
        const fakeTc = {name: block.name || '', args: inp, result: block.result || ''};
        for(const a of _artifactCandidatesFromToolCall(fakeTc)) push(a.path, a.kind || block.name || 'tool', true);
      }
    }
  }
  return items.slice(0, 50);
}

const _sessionSkillUsageRefreshes = new WeakMap();

async function _refreshSessionSkillUsageForOwner(sessionId){
  const ownerId=String(sessionId||'').trim();
  const ownerSession=S.session;
  if(!ownerId||!ownerSession||ownerSession.session_id!==ownerId) return;
  const generation=(_sessionSkillUsageRefreshes.get(ownerSession)||0)+1;
  _sessionSkillUsageRefreshes.set(ownerSession,generation);
  try{
    const data=await api(`/api/session?session_id=${encodeURIComponent(ownerId)}&messages=0&resolve_model=0`);
    if(S.session!==ownerSession||_sessionSkillUsageRefreshes.get(ownerSession)!==generation) return;
    if(typeof _isSessionCurrentPane==='function'&&!_isSessionCurrentPane(ownerId)) return;
    const usage=data&&data.session&&data.session.skill_provenance;
    if(!usage||typeof usage!=='object'||Array.isArray(usage)) return;
    S.session.skill_provenance=usage;
    renderSessionArtifacts();
  }catch(_){ }
}

function renderSessionArtifacts(){
  const root = $('workspaceArtifacts');
  const count = $('workspaceArtifactsCount');
  if(!root) return;
  const items = collectSessionArtifacts();
  const skills = typeof _sessionSkillUsage==='function' ? _sessionSkillUsage() : [];
  const ownerId=String(S.session&&S.session.session_id||'');
  const currentFilesDisclosure=root.querySelector&&root.querySelector('details.workspace-artifact-files');
  const currentDisclosure=root.querySelector&&root.querySelector('details.workspace-artifact-skills');
  const filesOpen=!currentFilesDisclosure||currentFilesDisclosure.dataset.sessionId!==ownerId||currentFilesDisclosure.open;
  const skillsOpen=!currentDisclosure||currentDisclosure.dataset.sessionId!==ownerId||currentDisclosure.open;
  if(count) count.textContent = String(items.length + skills.length);
  if(!S.session){
    root.innerHTML = '<div class="workspace-artifact-empty">Open a conversation to see files changed in this session.</div>';
    return;
  }
  if(!items.length&&!skills.length){
    root.innerHTML = '<div class="workspace-artifact-empty">No artifacts detected yet. Files created or edited during this session will appear here.</div>';
    return;
  }
  // Strip workspace prefix for display so long absolute paths don't clutter the list.
  const ws = S.session && S.session.workspace;
  const normWs = ws ? ws.replace(/\/+$/,'') + '/' : '';
  const displayPath = (p) => {
    if(normWs && p.startsWith(normWs)) return p.slice(normWs.length);
    return p;
  };
  const splitArtifactDisplayPath = (path) => {
    const slash = path.lastIndexOf('/');
    if(slash < 0) return {name: path, head: '', tail: ''};
    const directory = path.slice(0, slash + 1);
    const parentSlash = directory.lastIndexOf('/', directory.length - 2);
    return {
      name: path.slice(slash + 1),
      head: directory.slice(0, parentSlash + 1),
      tail: directory.slice(parentSlash + 1),
    };
  };
  const fileMarkup = items.map(item => {
    const path = displayPath(item.path);
    const parts = splitArtifactDisplayPath(path);
    const directory = (parts.head || parts.tail)
      ? `<div class="workspace-artifact-directory"><span class="workspace-artifact-directory-head">${esc(parts.head)}</span><span class="workspace-artifact-directory-tail">${esc(parts.tail)}</span></div>`
      : '';
    const source = item.source ? esc(item.source) : esc(t('workspace_artifact_source_session') || 'session');
    const sourceAttrs = item.source ? '' : ' data-i18n="workspace_artifact_source_session"';
    return `<button type="button" class="workspace-artifact-item" title="${esc(path)}" data-artifact-path="${esc(item.path)}" onclick="openArtifactPath(this.dataset.artifactPath)"><div class="workspace-artifact-filename">${esc(parts.name)}</div>${directory}<div class="workspace-artifact-meta"${sourceAttrs}>${source}</div></button>`;
  }).join('');
  const filesSectionMarkup = items.length
    ? `<details class="workspace-artifact-files" data-session-id="${esc(ownerId)}"${filesOpen?' open':''}><summary>${esc(t('workspace_artifact_files_changed') || 'Files changed')}<span class="workspace-artifact-file-count">${items.length}</span></summary><div class="workspace-artifact-file-list">${fileMarkup}</div></details>`
    : '';
  const skillMarkup = skills.length
    ? `<details class="workspace-artifact-skills${items.length?'':' workspace-artifact-skills-only'}" data-session-id="${esc(ownerId)}"${skillsOpen?' open':''}><summary>${esc(t('insights_skill_usage_skills_used') || 'Skills Used')}<span class="workspace-artifact-skill-count">${skills.length}</span></summary><div class="workspace-artifact-skill-list">${skills.map(skill => `<div class="workspace-artifact-skill-row"><span class="workspace-artifact-skill-name">${esc(skill.name)}</span><span class="workspace-artifact-skill-uses">${esc(t('insights_skill_usage_col_uses') || 'Uses')}: ${skill.count}</span></div>`).join('')}</div></details>`
    : '';
  root.innerHTML = filesSectionMarkup + skillMarkup;
}

function projectSessionArtifactsForOwner(sessionId){
  if(!sessionId||!S.session||S.session.session_id!==sessionId) return false;
  if(typeof _isSessionCurrentPane!=='function'||!_isSessionCurrentPane(sessionId)) return false;
  renderSessionArtifacts();
  return true;
}

async function _workspacePathExists(path){
  if(!S.session||!path) return false;
  const parts=String(path).replace(/\\/g,'/').split('/').filter(Boolean);
  const name=parts.pop();
  if(!name) return false;
  const dir=parts.length?parts.join('/'):'.';
  const data=await api(`/api/list?session_id=${encodeURIComponent(S.session.session_id)}&path=${encodeURIComponent(dir)}`);
  return (data.entries||[]).some(entry=>entry&&((entry.path===path)||entry.name===name));
}

/**
 * #6710: how long a browser-loaded preview may take to report readiness before
 * the open is treated as failed. Shared by every preview branch so a stalled
 * response can never leave `openFile()` (and therefore `openArtifactPath()`)
 * pending forever — the user selected the file explicitly, so a hang is worse
 * than a reported failure.
 */
const _PREVIEW_LOAD_TIMEOUT_MS = 8000;

/**
 * #6710: verify a `raw` preview route actually serves the file before reporting
 * a successful reveal.
 *
 * Image / media / PDF / HTML previews hand the URL to a browser element and let
 * the browser fetch it. That fetch is asynchronous and NOT covered by the
 * `/api/list` existence check: the entry can exist while the raw request still
 * fails (expired escape grant → 403, file removed between the two calls → 404,
 * oversized/binary → attachment). Reporting success on the assignment alone made
 * `openArtifactPath()` clear the user's dismissal and promote the panel before
 * the outcome was known, leaving them on a broken preview in a panel that had
 * just forced itself open.
 *
 * Probe with a 1-byte ranged GET: the file route honours Range and answers 206,
 * so this costs a single byte of body instead of the whole file (a large image
 * or PDF must not be downloaded twice). `api()` rejects with `.status` attached,
 * and never throws on the 401 redirect path.
 */
async function _workspaceRawReachable(url){
  try{
    await api(url, {headers:{Range:'bytes=0-0'}, retries:0, timeoutMs:8000, timeoutToast:false, statusOnly:true});
    return true;
  }catch(err){
    // #6710 (gate re-review): a probe TIMEOUT is not evidence that the file is
    // unreachable. The probe is a 1-byte ranged GET, but the HTML route ignores
    // `Range` and streams the whole document, so a large or slow file can
    // outlast the probe while the iframe would have loaded it fine (master
    // loaded it; this bound turned that into a hard failure). Only a confirmed
    // HTTP answer — expired grant → 403, removed file → 404 — proves the
    // preview cannot load, so only that reports failure.
    if(err&&(err.timeout===true||err.name==='TimeoutError')) return true;
    setStatus(t('file_open_failed'));
    return false;
  }
}

/**
 * #6710: wait for an element that loads its own source (`<img>`) to report
 * whether it succeeded, then return that outcome.
 *
 * `assign()` starts the request; the outcome arrives later as a `load` or
 * `error` event. Resolving on either means a broken source is reported as a
 * failure instead of an immediate success. Guarded for the Node harnesses and
 * older test doubles that have no event plumbing: without `addEventListener`
 * there is nothing to wait on, so the previous fire-and-forget behaviour is
 * preserved rather than hanging forever.
 */
function _awaitElementLoad(el, assign, failKey){
  if(!el||typeof el.addEventListener!=='function'){
    assign();
    return Promise.resolve(true);
  }
  return new Promise(resolve=>{
    let settled=false;
    const detach=()=>{
      el.removeEventListener('load', onLoad);
      el.removeEventListener('error', onError);
    };
    const finish=(ok)=>{
      if(settled) return;
      settled=true;
      detach();
      clearTimeout(timer);
      if(!ok) setStatus(t(failKey));
      resolve(ok);
    };
    const onLoad=()=>finish(true);
    const onError=()=>finish(false);
    // Late outcome after the anti-hang bound released the open: the panel is
    // already up, so only a genuine error still needs surfacing — this restores
    // the status reporting the fire-and-forget code had. A late success needs
    // nothing: the content is visible by then.
    //
    // Both late handlers retire together. `{once:true}` only removes the handler
    // that actually fired, and this element is shared (#previewImg), so an
    // attempt that ends in `error` left its paired `load` handler attached for
    // good — repeated timed-out failures stacked stale closures on the element
    // and let old handlers consume events from later previews. Each terminal
    // event now removes both.
    const detachLate=()=>{
      el.removeEventListener('load', onLateLoad);
      el.removeEventListener('error', onLateError);
    };
    const onLateLoad=()=>detachLate();
    const onLateError=()=>{detachLate();setStatus(t(failKey));};
    el.addEventListener('load', onLoad);
    el.addEventListener('error', onError);
    // Anti-hang guard (Greptile): a response that stalls — proxy holding the
    // socket open, server wedged — fires neither load nor error, so without
    // this the promise never settles and openArtifactPath() stays pending
    // forever. But this bound CANNOT tell "slow" from "dead", so it must not
    // report failure: doing that hid legitimately slow images behind a closed
    // panel even though the assigned src kept loading and would have appeared.
    // It releases the wait and lets the panel open; the source keeps loading.
    const timer=setTimeout(()=>{
      if(settled) return;
      settled=true;
      clearTimeout(timer);
      detach();
      el.addEventListener('load', onLateLoad, {once:true});
      el.addEventListener('error', onLateError, {once:true});
      resolve(true);
    }, _PREVIEW_LOAD_TIMEOUT_MS);
    assign();
    // A cached image can settle during assignment; `complete` covers that, and
    // naturalWidth distinguishes a real bitmap from a decode failure.
    if(el.complete){
      if(el.naturalWidth>0) finish(true);
      else finish(false);
    }
  });
}

/**
 * #6710: mount a media player and hand back the `<video>`/`<audio>` element so
 * the caller can await its outcome. Returns null when the markup cannot be
 * inspected (harness doubles), which the caller treats as "cannot verify".
 */
function _mountMediaPlayer(wrap, html, mode){
  wrap.innerHTML=html;
  const el=wrap.querySelector?wrap.querySelector(mode):null;
  if(!el||typeof el.addEventListener!=='function') return null;
  return el;
}

/**
 * #6710: resolve once a media element is playable, or fail on a hard error.
 * `loadedmetadata` is the first point the source is known to be readable;
 * waiting for the whole file would stall large videos. Never rejects.
 *
 * The bound follows the same contract as `_awaitElementLoad()`: it releases a
 * stalled wait so `openArtifactPath()` cannot hang, but because it cannot tell
 * "slow" from "dead" it must not report failure — a large file on a slow link
 * would otherwise be hidden behind a closed panel while it was still loading.
 * Only a real `error` event fails closed; a late error after the bound fired is
 * still surfaced through the status line.
 */
function _awaitMediaReady(el, isOwned){
  // #6710 (Greptile P2): a cleared or replaced preview keeps its <video>/<audio>
  // element (clearPreview()/showPreview() only hide it), so a late error must not
  // surface a "file open failed" status for a preview the user already left.
  const stillOwned=()=>typeof isOwned!=='function'||isOwned();
  return new Promise(resolve=>{
    let settled=false;
    const detach=()=>{
      el.removeEventListener('loadedmetadata', onReady);
      el.removeEventListener('error', onError);
    };
    const finish=(ok)=>{
      if(settled) return;
      settled=true;
      detach();
      clearTimeout(timer);
      if(!ok&&stillOwned()) setStatus(t('file_open_failed'));
      resolve(ok);
    };
    const onReady=()=>finish(true);
    const onError=()=>finish(false);
    const onLateReady=()=>el.removeEventListener('error', onLateError);
    const onLateError=()=>{ if(stillOwned()) setStatus(t('file_open_failed')); };
    const timer=setTimeout(()=>{
      if(settled) return;
      settled=true;
      clearTimeout(timer);
      detach();
      el.addEventListener('loadedmetadata', onLateReady, {once:true});
      el.addEventListener('error', onLateError, {once:true});
      resolve(true);
    }, _PREVIEW_LOAD_TIMEOUT_MS);
    el.addEventListener('loadedmetadata', onReady);
    el.addEventListener('error', onError);
    if(el.readyState>=1) finish(true);
  });
}

// #6710 (release gate, Codex c38): every artifact click gets its own generation, so
// only the most recent click may act when its existence check resolves. Sharing
// _previewOpenGen was not enough: with two pending clicks, the older one's
// openFile() bumped it and silently retired the newer click.
let _artifactClickGen = 0;
async function openArtifactPath(path){
  if(!path) return false;
  // typeof guard: harnesses that extract this function alone keep working.
  const clickGen=typeof _artifactClickGen==='number'?++_artifactClickGen:null;
  switchWorkspacePanelTab('files');
  // Capture the dismissal generation before any await. If the user dismisses the
  // panel while the existence check or the read is in flight, that newer intent
  // must win: promoting the panel afterwards would erase it and force the panel
  // open over whatever the user just closed.
  const dismissGen=typeof _workspacePanelDismissGen!=='undefined'?_workspacePanelDismissGen:null;
  const _dismissalUnchanged=()=>dismissGen===null
    ||typeof _workspacePanelDismissGen==='undefined'
    ||_workspacePanelDismissGen===dismissGen;
  // Normalize backslash separators to '/' first — Windows absolute paths
  // (e.g. "D:\workspace\dir\file") otherwise break prefix-strip and the
  // /api/list existence check (which splits on '/').
  let rel = String(path).replace(/\\/g,'/').replace(/^~\//,'').replace(/^(?:\.\/)+/,'');
  // Strip workspace prefix so /api/list receives a workspace-relative path.
  const ws = (S.session && S.session.workspace || '').replace(/\\/g,'/');
  if(ws){
    const normWs = ws.replace(/\/+$/,'') + '/';
    if(rel.startsWith(normWs)) rel = rel.slice(normWs.length);
    else if(rel === ws.replace(/\/+$/,'')) rel = '.';
  }
  if(!rel) rel = '.';
  // #6710 (Greptile P1 on the release PR): the existence check is a network
  // await too. A session switch, a newer file open or a cleared preview while it
  // is in flight must retire this artifact click; otherwise openFile(rel) would
  // take fresh ownership and open the old path in the new context.
  const artGen=typeof _previewOpenGen==='number'?_previewOpenGen:null;
  const artSid=S.session&&S.session.session_id;
  const artWsGen=typeof _wsTreeGen==='number'?_wsTreeGen:null;
  const _artifactClickOwned=()=>(clickGen===null||clickGen===_artifactClickGen)
    &&(artGen===null||artWsGen===null
      ||(typeof _previewOpenOwned==='function'&&_previewOpenOwned(artGen,artSid,artWsGen)));
  try{
    const exists=await _workspacePathExists(rel);
    if(!_artifactClickOwned()||!_dismissalUnchanged()) return false;
    if(!exists){
      setStatus(t('file_open_failed'));
      return false;
    }
  }catch(_){
    if(!_artifactClickOwned()) return false;
    setStatus(t('file_open_failed'));
    return false;
  }
  // User-initiated file open from chat (workspace:// link or artifact click):
  // clear any prior dismissal so the panel auto-opens to show this file.
  // This must happen only AFTER the async existence check resolves and only on
  // the success path: clearing it up-front let a keyboard/rotation/URL-bar
  // sync reopen the stale preview while the request was still pending, and a
  // failed open (missing file / request error) then stripped the dismissal
  // guard for good. Both are fixed by writing the flag only here.
  //
  // The read can ALSO fail after the existence check succeeded (403 grant
  // expired, oversized, binary→download, network error). openFile() reports
  // that, and a failed read must not clear the dismissal either: the panel
  // would be force-opened onto stale or empty preview content, which is exactly
  // the intrusion this flag exists to prevent.
  //
  // Only a literal `true` counts as a preview. A download-only artifact (e.g.
  // .zip) or an unreadable file reports false, and must fail closed rather than
  // being read as a reveal.
  const opened = await openFile(rel);
  if(opened !== true){
    // Nothing was previewed (read failed or the file was downloaded instead).
    // Leave the dismissal flag untouched and do not promote the panel.
    return false;
  }
  if(!_dismissalUnchanged()){
    // The user dismissed the panel while this open was in flight. Honour it.
    return false;
  }
  if(typeof _setWorkspacePanelDismissed==='function') _setWorkspacePanelDismissed(false);
  else if(typeof _workspacePanelUserDismissed!=='undefined') _workspacePanelUserDismissed=false;
  if(typeof ensureWorkspacePreviewVisible==='function') ensureWorkspacePreviewVisible();
  return true;
}

// ── Workspace file-tree loading skeleton (#4662 Phase 1) ────────────────────
// During a profile switch the right-hand workspace panel would otherwise keep
// showing the previous profile's file tree until /api/list resolves. Show a
// clean tree-shaped skeleton in its place (panel stays open — hiding it is
// jarring). Varied bar widths + a small indent pattern so it reads as a real
// directory listing rather than a mechanical repeat.
const _WS_SKELETON_ROWS = [
  {w: 38, indent: 0, dir: true},
  {w: 72, indent: 0},
  {w: 44, indent: 1},
  {w: 63, indent: 1},
  {w: 80, indent: 0},
  {w: 51, indent: 1},
  {w: 67, indent: 0},
  {w: 39, indent: 1},
];

// Workspace-tree render generation. loadDir() captures this at call time and
// discards its render/cache writes if a newer generation started meanwhile.
// #4671 CORE: an empty-session profile switch REUSES the same session_id, so
// loadDir()'s session_id guard alone can't reject a pre-switch /api/list response
// that resolves after the new profile's loadDir('.') — it would paint the previous
// workspace's files over the switched-to profile. switchToProfile() bumps this
// UNCONDITIONALLY at switch start (even when the workspace panel is closed, since
// loadDir('.') still runs then), so the stale response is rejected.
let _wsTreeGen = 0;
function bumpWorkspaceTreeGen(){
  _wsTreeGen = (typeof _wsTreeGen === 'number' ? _wsTreeGen : 0) + 1;
  return _wsTreeGen;
}
if(typeof window!=='undefined') window.bumpWorkspaceTreeGen = bumpWorkspaceTreeGen;

function showWorkspaceTreeSkeleton(){
  const tree = $('fileTree');
  if(!tree) return;
  const wrap = document.createElement('div');
  wrap.className = 'skeleton-tree';
  wrap.setAttribute('aria-hidden', 'true');
  for(const spec of _WS_SKELETON_ROWS){
    const row = document.createElement('div');
    row.className = 'skeleton-tree-row';
    if(spec.indent) row.style.paddingLeft = (2 + spec.indent * 16) + 'px';
    const glyph = document.createElement('div');
    glyph.className = 'skeleton-glyph';
    const name = document.createElement('div');
    name.className = 'skeleton-bar skeleton-name';
    name.style.width = spec.w + '%';
    row.appendChild(glyph);
    row.appendChild(name);
    // Files (not dirs) show a size on the right; mirror that on leaf rows.
    if(!spec.dir){
      const size = document.createElement('div');
      size.className = 'skeleton-bar skeleton-size';
      row.appendChild(size);
    }
    wrap.appendChild(row);
  }
  if(typeof a11yTreeReset==='function') a11yTreeReset(tree, {focusTo: $('workspaceFilesTab')});
  tree.innerHTML = '';
  tree.appendChild(wrap);
  tree.style.display = '';
}

// Clear a stranded workspace-tree skeleton (#4662 Opus gate). showWorkspaceTreeSkeleton()
// is shown up front on a profile switch, but the real loadDir('.') that would
// replace it is skipped when the new profile has no bound workspace — leaving a
// shimmering skeleton forever. Call this on the no-workspace path so the tree
// empties instead. Only touches #fileTree when it still holds a skeleton, so
// it can't clobber a real render.
function clearWorkspaceTreeSkeleton(){
  const tree = $('fileTree');
  if(!tree) return;
  if(tree.querySelector('.skeleton-tree')) tree.innerHTML = '';
}

async function loadDir(path, opts={}){
  const preservePreview=!!(opts&&opts.preservePreview);
  const refreshExpanded=!!(opts&&opts.refreshExpanded);
  if(!S.session)return;
  const sessionId=S.session.session_id;
  const treeGen=_wsTreeGen;  // #4671: capture the workspace-tree generation. A profile
                             // switch bumps it (bumpWorkspaceTreeGen), so a stale response
                             // from the previous workspace — which would pass the session_id
                             // guard because an empty-session switch reuses the same id — is
                             // rejected here instead of painting the wrong profile's files.
  // A root refresh renders twice (partial, then complete). This object owns
  // the keyboard position carried between the two; every exit drops it.
  let refill=null;
  try{
    if(!path||path==='.'||refreshExpanded){
      if(typeof _syncWorkspaceBirthtimeSupportScope==='function') _syncWorkspaceBirthtimeSupportScope((S.session&&S.session.workspace)||'');
      S._dirCache={};
      _restoreExpandedDirs();  // restore per-workspace expanded state after root and refresh resets
    }
    S.currentDir=path||'.';
    const data=await api(
      _workspaceRouteForPath(path, 'list') ||
      `/api/list?session_id=${encodeURIComponent(sessionId)}&path=${encodeURIComponent(path||'.')}`
    );
    if(!S.session||S.session.session_id!==sessionId||treeGen!==_wsTreeGen)return;
    if(data.workspace_recovered&&data.workspace){
      S.session.workspace=String(data.workspace);
      S._dirCache={};
      _restoreExpandedDirs();
      if(typeof syncWorkspaceDisplays==='function')syncWorkspaceDisplays();
      if(typeof syncTerminalButton==='function')syncTerminalButton();
      showToast(t('workspace_recovered_notice',S.session.workspace),5000,'warning');
    }
    // A root refresh cleared the expanded folders' listings; this first render
    // is partial when the block below will render again once they load.
    const refillsExpanded=(!path||path==='.'||refreshExpanded)&&!!(S._expandedDirs&&S._expandedDirs.size);
    // The scope names this tree (session, generation, workspace): a keyboard
    // position is only ever carried within one tree (a11y-helpers.js). Row
    // paths are workspace-relative, so the folder shown does not matter.
    const treeScope=[sessionId,treeGen,(S.session&&S.session.workspace)||''].join('\n');
    if(refillsExpanded) refill={};
    S.entries=data.entries||[];renderBreadcrumb();renderFileTree({partial:refill,scope:treeScope});
    // #2673 — refresh Artifacts tab when its source data (the file tree) updates.
    if(typeof renderSessionArtifacts==='function') renderSessionArtifacts();
    // Pre-fetch contents of restored expanded dirs so they render without a second click
    // (parallelized — avoids serial waterfall when multiple dirs are expanded)
    if(!path||path==='.'||refreshExpanded){
      const expanded=S._expandedDirs||new Set();
      const pending=[...expanded].filter(dirPath=>!S._dirCache[dirPath]);
      if(pending.length){
        const results=await Promise.all(pending.map(dirPath=>
          api(_workspaceRouteForPath(dirPath, 'list'))
            .then(dc=>({dirPath,entries:dc.entries||[]}))
            .catch(()=>({dirPath,entries:[]}))
        ));
        if(!S.session||S.session.session_id!==sessionId||treeGen!==_wsTreeGen)return;
        for(const {dirPath,entries} of results) S._dirCache[dirPath]=entries;
      }
      if(expanded.size>0)renderFileTree({completesRefill:refill,scope:treeScope});
    }
    if(!preservePreview&&typeof clearPreview==='function'){
      const hiddenEdits=typeof _previewHasUnsavedEdits==='function'&&_previewHasUnsavedEdits();
      // #8514 (review): a hidden editor can still hold real unsaved text. Inside
      // the same session, keep the preview instead of prompting or clearing —
      // nothing is on screen to discard, and the user finds the edits (and the
      // Save* badge, re-derived by _syncPreviewDirty()) when the panel reopens.
      // Across a session switch the preview cannot travel: a later save would
      // land in the new workspace, so there the prompt is legitimate.
      const keepHiddenEdits=hiddenEdits
        && (typeof _previewHiddenEditsOwnedHere!=='function'||_previewHiddenEditsOwnedHere());
      if((typeof _previewDirty!=='undefined'&&_previewDirty)||(hiddenEdits&&!keepHiddenEdits)){
        showConfirmDialog({title:t('unsaved_confirm'),message:'',confirmLabel:'Discard',danger:true,focusCancel:true}).then(ok=>{if(ok)clearPreview({keepPanelOpen:true});});
      }else if(!keepHiddenEdits){
        clearPreview({keepPanelOpen:true});
      }
    }else if(preservePreview){
      await refreshOpenPreviewIfMutated();
    }
    // Fetch git info for workspace root (non-blocking)
    if(!path||path==='.') _refreshGitBadge();
  }catch(e){
    const grant = _workspaceEscapeGrantForPath(path);
    if(grant && e && e.status===403){
      _clearWorkspaceEscapeGrant(grant.path);
      showToast(t('external_link_grant_expired') || t('file_open_failed'), 5000, 'error');
      return;
    }
    console.warn('loadDir',e);
  }finally{
    // Aborted (session/workspace changed), failed, or nothing left to refill:
    // a carried position must not reach a later, unrelated refill.
    if(refill&&typeof a11yTreeDropCarry==='function') a11yTreeDropCarry($('fileTree'), refill);
  }
}

function refreshWorkspacePanel(){
  if(!S.session)return;
  const targetDir = S.currentDir || '.';
  loadDir(targetDir,{refreshExpanded:true});
}

async function _refreshGitBadge(){
  const badge=$('gitBadge');
  if(!badge||!S.session)return;
  const sessionId=S.session.session_id;
  try{
    const data=await api(`/api/git-info?session_id=${encodeURIComponent(sessionId)}`);
    if(!S.session||S.session.session_id!==sessionId)return;
    if(data.git&&data.git.is_git){
      const g=data.git;
      let text=g.branch||'git';
      if(g.dirty>0) text+=` \u00b7 ${g.dirty}\u2206`; // middot + delta
      if(g.behind>0) text+=` \u2193${g.behind}`;
      if(g.ahead>0) text+=` \u2191${g.ahead}`;
      badge.textContent=text;
      badge.className='git-badge'+(g.dirty>0?' dirty':'');
      badge.style.display='';
    } else {
      badge.style.display='none';
      badge.textContent='';
    }
  }catch(e){
    if(!S.session||S.session.session_id!==sessionId)return;
    badge.style.display='none';
  }
}

function navigateUp(){
  if(!S.session||S.currentDir==='.')return;
  const parts=S.currentDir.split('/');
  parts.pop();
  loadDir(parts.length?parts.join('/'):'.');
}

// File extension sets for preview routing (must match server-side sets)
const IMAGE_EXTS  = new Set(['.png','.jpg','.jpeg','.gif','.svg','.webp','.ico','.bmp']);
const MD_EXTS     = new Set(['.md','.markdown','.mdown']);
const HTML_EXTS   = new Set(['.html','.htm']);
const PDF_EXTS    = new Set(['.pdf']);
const AUDIO_EXTS  = new Set(['.mp3','.wav','.m4a','.aac','.ogg','.oga','.opus','.flac']);
const VIDEO_EXTS  = new Set(['.mp4','.mov','.m4v','.webm','.ogv','.avi','.mkv']);
const MD_PREVIEW_RICH_RENDER_MAX_BYTES = 256 * 1024;
const MD_PREVIEW_RICH_RENDER_MAX_LINES = 5000;
// Binary formats that should download rather than preview
const DOWNLOAD_EXTS = new Set([
  '.doc','.xls','.ppt','.odt','.ods','.odp',
  '.zip','.tar','.gz','.bz2','.7z','.rar',
  '.exe','.dmg','.pkg','.deb','.rpm',
  '.woff','.woff2','.ttf','.otf','.eot',
  '.bin','.dat','.db','.sqlite','.pyc','.class','.so','.dylib','.dll',
]);

function fileExt(p){ const i=p.lastIndexOf('.'); return i>=0?p.slice(i).toLowerCase():''; }

function markdownPreviewByteLength(content){
  const text=String(content||'');
  if(typeof Blob==='function') return new Blob([text]).size;
  if(typeof TextEncoder==='function') return new TextEncoder().encode(text).length;
  return unescape(encodeURIComponent(text)).length;
}

function markdownPreviewLineCount(content){
  const text=String(content||'');
  if(!text) return 1;
  return text.split('\n').length;
}

function shouldRenderMarkdownPreviewAsPlainText(content){
  return markdownPreviewByteLength(content)>MD_PREVIEW_RICH_RENDER_MAX_BYTES
    || markdownPreviewLineCount(content)>MD_PREVIEW_RICH_RENDER_MAX_LINES;
}

function largeMarkdownPlainTextStatus(content){
  const bytes=markdownPreviewByteLength(content);
  const lines=markdownPreviewLineCount(content);
  const sizeLabel=bytes>=1024?`${Math.round(bytes/1024)} KB`:`${bytes} B`;
  return `Large markdown file (${sizeLabel}, ${lines} lines) shown as plain text. Click "Render as markdown anyway" to force rich rendering, or Edit to view raw.`;
}

function setLargeMarkdownForceRenderVisible(visible){
  const btn=$('btnRenderMarkdownAnyway');
  if(btn) btn.style.display=visible?'inline-flex':'none';
}

function renderMarkdownPreviewContent(data){
  const target=data&&data.el?data.el:$('previewMd');
  if(!data||!data.el) showPreview('md');
  target.innerHTML=renderMd(data.content);
  requestAnimationFrame(()=>{if(typeof renderKatexBlocks==='function')renderKatexBlocks();});
}

function renderCodePreviewContent(path, content){
  showPreview('code');
  const codeEl=document.createElement('code');
  codeEl.textContent=content;
  const lang=_prismLanguageForPath(path);
  if(lang) codeEl.className='language-'+lang;
  const pre=$('previewCode');
  pre.textContent='';
  // Prism.highlightElement() propagates the language-* class onto the
  // parent <pre>, so a previously-previewed code file leaves e.g.
  // "language-css" on #previewCode. A subsequent plain-text file builds a
  // class-less <code>, and Prism walks up to that stale ancestor class and
  // mis-highlights prose. Strip any inherited language-* token from the
  // <pre> before each render so highlighting never leaks across files.
  pre.className=pre.className.replace(/\blanguage-\S+/g,'').replace(/\s+/g,' ').trim();
  pre.appendChild(codeEl);
  // Only invoke Prism when we actually assigned a language; otherwise the
  // class-less <code> would inherit any ancestor language-* class.
  if(lang&&typeof Prism!=='undefined'&&typeof Prism.highlightElement==='function'){
    Prism.highlightElement(codeEl);
  }
}

function renderCsvPreviewContent(path, content){
  if(typeof buildCsvTablePreview!=='function') return false;
  const preview=buildCsvTablePreview(path, content);
  if(!preview) return false;
  showPreview('csv');
  // Preserve the raw CSV text so the Edit flow can repopulate the textarea and
  // a save can re-render the table from the edited source (#4025 review, Codex).
  if(typeof content==='string'){
    _previewRawContent = content;
    _previewRawContentPath = path;
  }
  if(preview.html){
    $('previewMd').innerHTML=preview.html;
    return true;
  }
  if(preview.errorKey&&typeof _csvPreviewErrorHtml==='function'){
    $('previewMd').innerHTML=_csvPreviewErrorHtml(path, preview.errorKey);
    return true;
  }
  return false;
}

function forceRenderMarkdownPreview(){
  // #3378 review (Codex): don't force-render from a dirty/open editor — the
  // cached raw content would not reflect the unsaved edit. Require a saved,
  // non-dirty state and cached content that belongs to the current file.
  if(_previewDirty || $('previewEditArea').style.display!=='none') return;
  if(!_previewRawContent || _previewRawContentPath!==_previewCurrentPath) return;
  openFile(_previewCurrentPath,{forceRichMarkdown:true});
  setStatus('Markdown rendered for this file.');
}

let _previewCurrentPath = '';  // relative path of currently previewed file
let _previewCurrentMode = '';  // 'code' | 'csv' | 'md' | 'image' | 'html' | 'pdf' | 'audio' | 'video'
let _previewDirty = false;     // true when edits are unsaved (DERIVED — see _syncPreviewDirty)
let _previewSavedText = null;  // text the editor was populated with / last saved (null = no baseline)
let _previewEditSessionId = '';  // session the baseline was taken in (#8514 review)
let _previewEditWorkspace = '';  // workspace the baseline was taken in (#8514 review)
let _previewServerEditable = null;  // backend editability metadata when available
let _previewSaveRoute = '/api/file/save';  // current save adapter for the open preview
let _previewOfficeFormat = '';  // current claimed Office format, if any
let _previewPreviewKind = '';  // preview family returned by the backend

// #8514: "unsaved edits" is a derived fact, never a bare boolean flipped by a
// keystroke handler. The old shape set `_previewDirty=true` on the textarea's
// `input` event and cleared it only on save / Esc / opening another file /
// clearPreview — so closing the Files panel (which keeps the preview and its
// editor in the DOM) left an invisible dirty state behind, and every later
// loadDir() — breadcrumb or folder click, session switch, tree refresh — asked
// the user to discard edits they could not see. It also could not tell "typed
// something" from "typed back to the original text".
// Dirty therefore means: the editor is ON SCREEN and its text differs from what
// was loaded or saved. A hidden editor can never hold edits worth warning about.
function _previewEditorOnScreen(){
  const ta=$('previewEditArea');
  if(!ta||ta.style.display==='none') return false;
  // The whole Files panel can be closed with the preview still mounted.
  return document.documentElement.dataset.workspacePanel!=='closed';
}
function _syncPreviewDirty(){
  const ta=$('previewEditArea');
  // No baseline (after clearPreview) means nothing was loaded to edit: a
  // leftover textarea value is not an edit (#8515 review).
  _previewDirty = _previewSavedText!==null && !!ta && _previewEditorOnScreen()
    && String(ta.value||'')!==String(_previewSavedText||'');
  updateEditBtn();
}
// #8514 (review): `_previewDirty` gates the *prompt*, so it is deliberately
// false for a hidden editor — but a hidden editor can still hold real unsaved
// text. Derive that separately: loadDir() must preserve such a preview instead
// of clearing it silently, which would turn the old nag into silent data loss.
function _previewHasUnsavedEdits(){
  if(_previewSavedText===null) return false;  // no baseline recorded → nothing to compare
  const ta=$('previewEditArea');
  return !!ta && String(ta.value||'')!==String(_previewSavedText||'');
}
// Hidden edits only travel safely across a navigation inside the session they
// were typed in: keeping them across a session switch would let a later save
// land in the new session's workspace. The same holds for a *workspace* switch
// in the same session (#8514 review): the save route resolves a relative path
// against the session's CURRENT workspace, so an editor carried from A into B
// would write A's text into B's same-named file.
function _previewHiddenEditsOwnedHere(){
  const sid=(S.session&&S.session.session_id)||'';
  if(_previewEditSessionId && String(_previewEditSessionId)!==String(sid)) return false;
  const ws=(S.session&&S.session.workspace)||'';
  if(typeof _previewEditWorkspace!=='undefined'&&_previewEditWorkspace&&ws
     &&String(_previewEditWorkspace)!==String(ws)) return false;
  return true;
}
// #8514 (review): `_previewDirty` answers "is there something on screen to warn
// about", so it is false for a closed panel. A workspace TRANSITION is a
// different question: it moves the tree the editor's relative path resolves
// against, so it must consult the unsaved text itself, independently of
// visibility. Without this a closed-panel edit crossed workspaces silently and
// the next Save wrote it into the other workspace's file of the same name.
function _previewNeedsDiscardPrompt(){
  if(typeof _previewHasUnsavedEdits==='function' && _previewHasUnsavedEdits()) return true;
  return typeof _previewDirty!=='undefined' && !!_previewDirty;
}
// The open preview's path is relative to the workspace it was opened in, so it
// can only be saved into that workspace. `false` means the editor belongs to a
// different tree and must be dropped before the session's workspace moves.
function _previewBelongsToWorkspace(ws){
  if(_previewSavedText===null) return true;      // no editor carrying text
  if(!_previewEditWorkspace) return true;        // unknown baseline → don't over-clear
  if(!ws) return true;
  return String(_previewEditWorkspace)===String(ws);
}
function _resetPreviewDirty(){
  _previewSavedText=null;
  _previewEditSessionId='';
  _previewEditWorkspace='';
  _previewDirty=false;
  updateEditBtn();
}

// #6710 (gate re-review): every async preview branch awaits its source before
// touching the DOM, so a SLOWER open can complete after a newer one and paint
// the old file under the new filename (Chromium repro supplied by the gate:
// delay `ok.html` by 400 ms, then open `new.html` → the iframe showed ok.html).
// Each open therefore takes a generation, and any completion whose owner has
// moved on — newer open, different session, or a profile switch that bumped the
// workspace-tree generation — is rejected before it can commit anything.
let _previewOpenGen = 0;
function _previewOpenOwned(gen, sid, wsGen){
  return gen === _previewOpenGen
    && sid === (S.session && S.session.session_id)
    && wsGen === _wsTreeGen;
}

function showPreview(mode){
  // mode: 'code' | 'csv' | 'image' | 'md' | 'html' | 'pdf' | 'audio' | 'video'
  $('previewCode').style.display     = mode==='code'  ? '' : 'none';
  $('previewImgWrap').style.display  = mode==='image' ? '' : 'none';
  const mediaWrap=$('previewMediaWrap'); if(mediaWrap) mediaWrap.style.display = (mode==='audio'||mode==='video') ? '' : 'none';
  const pdfWrap=$('previewPdfWrap'); if(pdfWrap) pdfWrap.style.display = mode==='pdf' ? '' : 'none';
  $('previewMd').style.display       = (mode==='md'||mode==='csv') ? '' : 'none';
  $('previewHtmlWrap').style.display = mode==='html'  ? '' : 'none';
  $('previewEditArea').style.display = 'none';  // start in read-only
  const badge=$('previewBadge');
  badge.className='preview-badge '+mode;
  badge.textContent = mode==='image'?'image':mode==='audio'?'audio':mode==='video'?'video':mode==='pdf'?'pdf':mode==='csv'?'csv':mode==='md'?'md':mode==='html'?'html':fileExt($('previewPathText').textContent)||'text';
  _previewCurrentMode = mode;
  _resetPreviewDirty();
  // Show "Open in browser" button for iframe-backed document previews
  const openBtn=$('btnOpenInBrowser');
  if(openBtn) openBtn.style.display = (mode==='html'||mode==='pdf')?'inline-flex':'none';
  setLargeMarkdownForceRenderVisible(false);
}

function updateEditBtn(){
  const btn=$('btnEditFile');
  if(!btn)return;
  const editable = !_workspacePathIsReadOnly(_previewCurrentPath)
    && (_previewServerEditable===null
      ? (_previewCurrentMode==='code'||_previewCurrentMode==='md'||_previewCurrentMode==='csv')
      : !!_previewServerEditable);
  btn.style.display = editable?'':'none';
  const editing = $('previewEditArea').style.display!=='none';
  btn.innerHTML = editing ? `&#128190; ${t('save')}` : `&#9998; ${t('edit')}`;
  btn.title = editing ? t('save_title') : t('edit_title');
  btn.style.color = editing ? 'var(--blue)' : '';
  if(_previewDirty) btn.innerHTML = '&#128190; Save*';
}

async function toggleEditMode(){
  const editing = $('previewEditArea').style.display!=='none';
  if(_workspacePathIsReadOnly(_previewCurrentPath)){
    showToast(t('external_link_read_only'), 2000);
    return;
  }
  if(!editing && _previewServerEditable===false){
    showToast('This Office document is preview-only.', 3000, 'error');
    return;
  }
  if(editing){
    // Save
    if(!S.session||!_previewCurrentPath)return;
    const content=$('previewEditArea').value;
    try{
      const saved=await api(_previewSaveRoute||'/api/file/save',{method:'POST',body:JSON.stringify({
        session_id:S.session.session_id, path:_previewCurrentPath, content
      })});
      const savedContent=saved&&typeof saved.content==='string'?saved.content:content;
      if(saved && typeof saved.editable==='boolean') _previewServerEditable = saved.editable;
      if(saved && saved.preview_kind) _previewPreviewKind = saved.preview_kind;
      if(saved && saved.office_format) _previewOfficeFormat = saved.office_format;
      if(saved && saved.preview_kind==='office' && saved.office_format==='docx'){
        _previewSaveRoute = '/api/file/office-save';
      }
      _previewSavedText=savedContent;
      _previewEditSessionId=(S.session&&S.session.session_id)||'';
      _previewEditWorkspace=(S.session&&S.session.workspace)||'';
      _previewDirty=false;
      // #5747 re-gate (F2): clearing the dirty flag makes this pane eligible for
      // refresh again — a mutation recorded while the user was editing is still
      // pending (durable key, see _mutationKey) and must drain now, otherwise it
      // stays orphaned until an unrelated trigger.
      if(typeof refreshOpenPreviewIfMutated==='function') refreshOpenPreviewIfMutated();
      // Update read-only views AND the cached raw content so a later
      // "Render as markdown anyway" force-render reflects the just-saved text
      // (not the stale pre-edit fetch). #3378 review (Codex).
      _previewRawContent = savedContent;
      _previewRawContentPath = _previewCurrentPath;
      if(_previewCurrentMode==='code') $('previewCode').textContent=savedContent;
      else if(_previewCurrentMode==='csv') renderCsvPreviewContent(_previewCurrentPath, savedContent);
      else renderMarkdownPreviewContent({content:savedContent});
      $('previewEditArea').style.display='none';
      if(_previewCurrentMode==='code') $('previewCode').style.display='';
      else $('previewMd').style.display='';
      showToast(t('saved'));
    }catch(e){setStatus(t('save_failed')+e.message);}
  }else{
    // Enter edit mode: populate textarea with current content
    const currentText = _previewCurrentMode==='code'
      ? $('previewCode').textContent
      : _previewRawContent||'';
    $('previewEditArea').value=currentText;
    _previewSavedText=currentText;
    _previewEditSessionId=(S.session&&S.session.session_id)||'';
    _previewEditWorkspace=(S.session&&S.session.workspace)||'';
    $('previewEditArea').style.display='';
    if(_previewCurrentMode==='code') $('previewCode').style.display='none';
    else $('previewMd').style.display='none';
    // Escape cancels the edit without saving
    $('previewEditArea').onkeydown=e=>{
      if(e.key==='Escape'){e.preventDefault();cancelEditMode();}
    };
  }
  updateEditBtn();
}

let _previewRawContent = '';  // raw text for md files (to populate editor)
let _previewRawContentPath = '';  // path that _previewRawContent belongs to (#3378 force-render cache guard)

function cancelEditMode(){
  // Discard changes and return to read-only view
  $('previewEditArea').style.display='none';
  $('previewEditArea').onkeydown=null;
  if(_previewCurrentMode==='code') $('previewCode').style.display='';
  else $('previewMd').style.display='';
  _resetPreviewDirty();
  // #5747 re-gate (F2): same drain as the save path — cancel makes the pane
  // eligible again, so a pending mutation recorded while editing must fire here.
  if(typeof refreshOpenPreviewIfMutated==='function') refreshOpenPreviewIfMutated();
}

// Map file extensions to Prism.js language identifiers.
// Prism autoloader fetches missing language components from CDN on demand.
const _PRISM_LANG_MAP={
  js:'javascript',mjs:'javascript',jsx:'jsx',ts:'typescript',tsx:'tsx',
  py:'python',pyw:'python',pyi:'python',
  rb:'ruby',go:'go',rs:'rust',java:'java',kt:'kotlin',kts:'kotlin',
  c:'c',h:'c',cpp:'cpp',cxx:'cpp',hpp:'cpp',cc:'cpp',
  cs:'csharp',swift:'swift',scala:'scala',
  php:'php',pl:'perl',pm:'perl',r:'r',lua:'lua',
  sh:'bash',bash:'bash',zsh:'bash',fish:'bash',
  ps1:'powershell',psm1:'powershell',
  sql:'sql',graphql:'graphql',
  json:'json',yaml:'yaml',yml:'yaml',toml:'toml',xml:'xml',
  html:'markup',htm:'markup',svg:'markup',vue:'markup',
  css:'css',scss:'scss',sass:'sass',less:'less',
  md:'markdown',markdown:'markdown',
  dockerfile:'docker',makefile:'makefile',cmake:'cmake',
  ini:'ini',cfg:'ini',conf:'ini',properties:'properties',
  diff:'diff',patch:'diff',
  txt:'',log:'',csv:'',tsv:'',
};
const _PRISM_BASENAME_LANG_MAP={
  'dockerfile':'docker','makefile':'makefile','gnumakefile':'makefile',
  'cmakelists.txt':'cmake',
  '.gitignore':'ignore','.dockerignore':'ignore',
};
function _prismLanguageForPath(path){
  const base=String(path||'').split(/[\\/]/).pop().toLowerCase();
  if(base.startsWith('dockerfile.')) return 'docker';
  if(_PRISM_BASENAME_LANG_MAP[base]!==undefined) return _PRISM_BASENAME_LANG_MAP[base];
  const ext=fileExt(path).replace(/^\./,'');
  return _PRISM_LANG_MAP[ext]!==undefined?_PRISM_LANG_MAP[ext]:'plaintext';
}

async function openFile(path, opts={}){
  if(!S.session)return false;   // nothing can be previewed without a session
  const ext=fileExt(path);
  const bustCache=!!(opts&&opts.bustCache);
  const forceRichMarkdown=!!(opts&&opts.forceRichMarkdown);
  const cacheBust=bustCache?`&_=${Date.now()}`:'';

  // Binary/download-only formats: trigger browser download, don't preview
  if(DOWNLOAD_EXTS.has(ext)){
    downloadFile(path);
    return false;   // nothing was previewed — the caller must not treat this as a reveal
  }

  _previewServerEditable = null;
  _previewSaveRoute = '/api/file/save';
  _previewOfficeFormat = '';
  _previewPreviewKind = '';

  $('previewPathText').textContent=path;
  $('previewArea').classList.add('visible');
  $('fileTree').style.display='none';

  _previewCurrentPath = path;
  // #6710: this open's ownership token (see _previewOpenOwned). Captured before
  // the first await of any branch so a slower completion can be recognised as
  // stale and rejected instead of committing over a newer preview.
  const _openGen = ++_previewOpenGen;
  const _openSid = S.session && S.session.session_id;
  const _openWsGen = _wsTreeGen;
  renderFileBreadcrumb(path);
  if(IMAGE_EXTS.has(ext)){
    // Image: load via raw endpoint, show as <img>
    showPreview('image');
    const url=_workspaceRouteForPath(path, 'raw') + cacheBust;
    const img=$('previewImg');
    img.alt=path;
    // #6710: assigning src only STARTS the request. Report the real outcome so
    // a broken image fails closed instead of promoting the panel onto a blank
    // preview (see _awaitElementLoad).
    if(!(await _awaitElementLoad(img, ()=>{img.src=url;}, 'image_load_failed'))) return false;
    // #6710 (gate re-review, item 1): the readiness wait above is an await, so
    // the preview may have been superseded — a newer open, a session switch, or
    // a workspace-generation bump while the image was loading. Reporting success
    // here is what reaches openArtifactPath() and clears the user's dismissal
    // (Chromium repro: delay the readiness 400 ms, switch sessions, loadDir('.')).
    if(!_previewOpenOwned(_openGen,_openSid,_openWsGen)) return false;
  } else if(AUDIO_EXTS.has(ext)||VIDEO_EXTS.has(ext)){
    const mode=VIDEO_EXTS.has(ext)?'video':'audio';
    showPreview(mode);
    const url=_workspaceRouteForPath(path, 'raw', {inline:true}) + cacheBust;
    const wrap=$('previewMediaWrap');
    if(wrap){
      const html=(typeof _mediaPlayerHtml==='function')
        ? _mediaPlayerHtml(mode,url,path.split('/').pop()||path)
        : `<${mode} src="${url.replace(/"/g,'%22')}" controls preload="metadata"></${mode}>`;
      // #6710: mount the player first so its outcome can be observed, then
      // report it — a dead grant or missing file must not read as a reveal.
      const mediaEl=_mountMediaPlayer(wrap, html, mode);
      if(typeof _applyMediaPlaybackPreferences==='function') _applyMediaPlaybackPreferences(wrap);
      if(mediaEl && !(await _awaitMediaReady(mediaEl, ()=>_previewOpenOwned(_openGen,_openSid,_openWsGen)))) return false;
      // #6710 (gate re-review, item 1): same ownership rule as the image branch
      // (video shares this branch) — a readiness wait that resolved after the
      // preview was superseded must not be reported as a reveal.
      if(mediaEl && !_previewOpenOwned(_openGen,_openSid,_openWsGen)) return false;
    }
  } else if(PDF_EXTS.has(ext)){
    showPreview('pdf');
    const url=_workspaceRouteForPath(path, 'raw', {inline:true}) + cacheBust;
    const frame=$('previewPdfFrame');
    if(frame){
      // #6710: an iframe that cannot fetch its document still fires `load`
      // (the browser substitutes its own error page), so the event cannot
      // report failure. Probe the route instead and commit the frame only once
      // it is known to serve.
      if(!(await _workspaceRawReachable(url))) return false;
      // #6710: the probe awaited, so a newer open — or a session/workspace
      // change — may own the preview now. Committing the frame here would paint
      // this file under whatever the user opened since (gate repro).
      if(!_previewOpenOwned(_openGen,_openSid,_openWsGen)) return false;
      frame.src=''; // clear first to avoid stale content
      frame.src=url;
      frame.title=`PDF preview: ${path.split('/').pop()||path}`;
    }
  } else if(MD_EXTS.has(ext)){
    // Markdown: fetch text, render with renderMd, display as formatted HTML
    try{
      // #3378 review (Codex): only reuse cached raw content when it actually
      // belongs to the requested path. `path===_previewCurrentPath` is tautological
      // here (_previewCurrentPath was just assigned above), so guard on the
      // dedicated _previewRawContentPath instead — otherwise a force-render after a
      // file switch could re-render the previous file's cached content.
      const data=forceRichMarkdown&&path===_previewRawContentPath&&_previewRawContent
        ? {content:_previewRawContent}
        : await api(_workspaceRouteForPath(path, 'read'));
      // #6710: same ownership rule as the HTML/PDF/media branches -- a read that
      // resolves after a newer open, a session switch or a closed panel must not
      // commit or report success (release gate repro: delayed .md + loadDir('.')).
      if(!_previewOpenOwned(_openGen,_openSid,_openWsGen)) return false;
      if(bustCache && typeof _previewRefreshPublishBlocked === 'function' && _previewRefreshPublishBlocked(path)) return false;
      _previewRawContent = data.content;
      _previewRawContentPath = path;
      if(!forceRichMarkdown && shouldRenderMarkdownPreviewAsPlainText(data.content)){
        showPreview('code');
        $('previewCode').textContent=data.content;
        setLargeMarkdownForceRenderVisible(true);
        setStatus(largeMarkdownPlainTextStatus(data.content));
        return true;
      }
      renderMarkdownPreviewContent(data);
    // #5747 re-gate (F4): a rejection can land after a newer openFile() call, and
    // its failure status belongs to a preview that is no longer showing.
    }catch(e){
      if(!_previewOpenOwned(_openGen,_openSid,_openWsGen)) return false;
      setStatus(t('file_open_failed'));
      return false;
    }
  } else if(HTML_EXTS.has(ext)){
    // HTML: render in sandboxed iframe via raw endpoint.
    // SECURITY TRADEOFF: We use sandbox="allow-scripts" which lets inline JS run
    // but prevents access to the parent frame (origin isolation). This is a
    // deliberate choice — the user is previewing their own workspace files, so
    // blocking scripts entirely would break most HTML documents. The sandbox
    // still prevents the preview from navigating the parent, accessing cookies,
    // or reading other origin data. If a stricter mode is needed, remove
    // allow-scripts (or add sandbox="") to disable all JS execution.
    showPreview('html');
    const url=_workspaceRouteForPath(path, 'raw', {inline:true}) + cacheBust;
    const iframe=$('previewHtmlIframe');
    if(iframe){
      // #6710: same iframe limitation as the PDF branch — a failed document
      // still fires `load`, so probe the route before committing the frame.
      if(!(await _workspaceRawReachable(url))) return false;
      // #6710: same ownership rule as the PDF branch — a completion that lost
      // the preview to a newer open must not commit (gate repro: ok.html
      // delayed 400 ms then new.html opened showed ok.html).
      if(!_previewOpenOwned(_openGen,_openSid,_openWsGen)) return false;
      iframe.src=''; // clear first to avoid stale content
      iframe.src=url;
    }
  } else if(ext==='.csv'){
    try{
      const data=await api(_workspaceRouteForPath(path, 'read'));
      if(!_previewOpenOwned(_openGen,_openSid,_openWsGen)) return false;
      if(data.binary){
        downloadFile(path);
        return false;   // downloaded, nothing previewed
      }
      if(bustCache && typeof _previewRefreshPublishBlocked === 'function' && _previewRefreshPublishBlocked(path)) return false;
      if(renderCsvPreviewContent(path, data.content)) return true;
      renderCodePreviewContent(path, data.content);
    }catch(e){
      // #5747 re-gate (F4): same ownership guard as the markdown catch — a
      // superseded read must not trigger a download for the pane that moved on.
      if(!_previewOpenOwned(_openGen,_openSid,_openWsGen)) return false;
      downloadFile(path);
      return false;   // downloaded, nothing previewed
    }
  } else {
    // Plain code / text -- but fall back to download if server signals binary
    try{
      const data=await api(_workspaceRouteForPath(path, 'read'));
      if(!_previewOpenOwned(_openGen,_openSid,_openWsGen)) return false;
      if(data.binary){
        // Server flagged this as binary content
        downloadFile(path);
        return false;   // downloaded, nothing previewed
      }
      if(bustCache && typeof _previewRefreshPublishBlocked === 'function' && _previewRefreshPublishBlocked(path)) return false;
      if(data.preview_kind==='office'){
        _previewRawContent = data.content || '';
        _previewRawContentPath = path;
        _previewServerEditable = typeof data.editable === 'boolean' ? data.editable : null;
        _previewPreviewKind = data.preview_kind || '';
        _previewOfficeFormat = data.office_format || '';
        _previewSaveRoute = data.preview_kind==='office' ? '/api/file/office-save' : '/api/file/save';
      }
      renderCodePreviewContent(path, data.content);
  }catch(e){
      // #5747 re-gate (F4): clear-grant/toast/download are rejection-side effects
      // of THIS read. When a newer openFile() superseded it they would clear the
      // wrong pane's grant and download a file the user already navigated away
      // from — bail out first.
      if(!_previewOpenOwned(_openGen,_openSid,_openWsGen)) return false;
      const grant = _workspaceEscapeGrantForPath(path);
      if(grant && e && e.status===403){
        _clearWorkspaceEscapeGrant(grant.path);
        showToast(t('external_link_grant_expired') || t('file_open_failed'), 5000, 'error');
        return false;
      }
      // If it's a 400/too-large error, offer download instead
      downloadFile(path);
      return false;   // downloaded, nothing previewed
    }
  }
  return true;
}

function downloadFile(path){
  if(!S.session)return;
  // Trigger browser download via the raw file endpoint with content-disposition attachment
  const url=_workspaceRouteForPath(path, 'raw', {download:true});
  const filename=path.split('/').pop();
  const a=document.createElement('a');
  a.href=url;a.download=filename;
  document.body.appendChild(a);a.click();
  setTimeout(()=>document.body.removeChild(a),100);
  showToast(t('downloading',filename),2000);
}


// ── Render breadcrumb for file preview mode ──────────────────────────────────
function renderFileBreadcrumb(filePath) {
  const bar = $('breadcrumbBar');
  if (!bar) return;
  bar.style.display = 'flex';
  const upBtn = $('btnUpDir');
  if (upBtn) upBtn.style.display = '';

  bar.innerHTML = '';
  // Root
  const root = document.createElement('span');
  root.className = 'breadcrumb-seg breadcrumb-link';
  root.textContent = '~';
  root.onclick = () => { loadDir('.'); };
  bar.appendChild(root);

  const parts = filePath.split('/');
  let accumulated = '';
  for (let i = 0; i < parts.length; i++) {
    const sep = document.createElement('span');
    sep.className = 'breadcrumb-sep';
    sep.textContent = '/';
    bar.appendChild(sep);

    accumulated += (accumulated ? '/' : '') + parts[i];
    const seg = document.createElement('span');
    seg.textContent = parts[i];
    if (i < parts.length - 1) {
      seg.className = 'breadcrumb-seg breadcrumb-link';
      const target = accumulated;
      seg.onclick = () => { loadDir(target); };
    } else {
      seg.className = 'breadcrumb-seg breadcrumb-current';
    }
    bar.appendChild(seg);
  }
}

function openInBrowser(){
  if(!_previewCurrentPath||!S.session) return;
  const url=_workspaceRouteForPath(_previewCurrentPath, 'raw', {inline:true});
  window.open(url,'_blank','noopener');
}
// openInBrowser keeps the helper-based raw path, which expands to an explicit &inline=1 URL.

async function copyPreviewRelativePath(){
  if(!_previewCurrentPath) return;
  const btn=$('btnCopyPreviewRelPath');
  if(btn&&btn.disabled) return;
  if(btn) btn.disabled=true;
  try{
    const rel=_normalizeWorkspaceRelPath(_previewCurrentPath)||_previewCurrentPath;
    if(typeof _copyTextWithFallback==='function'){
      await _copyTextWithFallback(rel,t('path_copied'),t('path_copy_failed'));
      return;
    }
    try{
      await navigator.clipboard.writeText(rel);
      showToast(t('path_copied'));
    }catch(clipErr){
      const ta=document.createElement('textarea');
      ta.value=rel;
      ta.style.cssText='position:fixed;left:-9999px;top:-9999px;';
      document.body.appendChild(ta);
      ta.select();
      let copied=false;
      try{copied=document.execCommand('copy');}catch(_){}
      ta.remove();
      if(copied) showToast(t('path_copied'));
      else showToast(t('path_copy_failed')+(clipErr&&clipErr.message?clipErr.message:String(clipErr)));
    }
  }catch(err){
    showToast(t('path_copy_failed')+(err.message||err));
  }finally{
    if(btn) btn.disabled=false;
  }
}

// ── Workspace upload ──────────────────────────────────────────────────
function triggerWorkspaceUpload() {
  if(_workspacePathIsReadOnly(S.currentDir || '.')){
    showToast(t('external_link_read_only'), 2000);
    return;
  }
  const input = $('workspaceFileInput');
  if (!input) return;
  input.value = '';
  input.onchange = async () => {
    const files = input.files;
    if (!files || !files.length) return;
    for (const file of files) {
      await uploadToWorkspace(file, S.currentDir || '.');
    }
    if (S.session) loadDir(S.currentDir);
  };
  input.click();
}

async function uploadToWorkspace(file, dir) {
  if (!S.session) return;
  if(_workspacePathIsReadOnly(dir || '.')){
    showToast(t('external_link_read_only'), 2000);
    return;
  }
  const formData = new FormData();
  formData.append('session_id', S.session.session_id);
  formData.append('path', dir || '.');
  formData.append('file', file, file.name);
  try {
    showToast(t('uploading') || 'Uploading\u2026', 2000);
    const data = await api('/api/workspace/upload', {
      method: 'POST',
      body: formData,
      headers: {},
      timeoutMs: 120000,
    });
    if (data && data.error) {
      showToast(data.error, 5000, 'error');
    } else if (data && (data.extract_error || (Array.isArray(data.files) && data.files.some(function(f){return f && f.extract_error;})))) {
      // Archive was rejected (zip-slip / zip-bomb / corrupt / too-many-members):
      // the file uploaded but extraction failed. Surface it as an error instead
      // of a misleading "Uploaded" success toast.
      var msg = data.extract_error
        || (data.files.find(function(f){return f && f.extract_error;}) || {}).extract_error
        || 'Archive extraction failed';
      showToast(msg, 5000, 'error');
    } else {
      showToast(t('uploaded') || ('Uploaded ' + (data.filename || file.name)), 2000);
    }
  } catch (e) {
    showToast(t('upload_failed') || ('Upload failed: ' + e.message), 5000, 'error');
  }
}

function _isOsFilesDrag(e) {
  return !!(e.dataTransfer && e.dataTransfer.types && e.dataTransfer.types.includes('Files'));
}

function _joinWorkspacePath(base, rel) {
  const b = base || '.';
  const r = (rel || '').replace(/^\/+|\/+$/g, '');
  if (!r) return b;
  return b === '.' ? r : `${b}/${r}`;
}

function _targetDirForRelDir(destDir, relDir) {
  const dirPart = (relDir || '').replace(/\/+$/, '');
  if (!dirPart) return destDir || '.';
  return _joinWorkspacePath(destDir, dirPart);
}

async function _readAllDirectoryEntries(reader) {
  const entries = [];
  while (true) {
    const batch = await new Promise((resolve, reject) => {
      reader.readEntries(resolve, reject);
    });
    if (!batch.length) break;
    entries.push(...batch);
  }
  return entries;
}

async function _collectFilesFromEntry(entry, relPrefix) {
  if (entry.isFile) {
    const file = await new Promise((resolve, reject) => {
      entry.file(resolve, reject);
    });
    return [{ file, relDir: relPrefix || '' }];
  }
  if (!entry.isDirectory) return [];
  const reader = entry.createReader();
  const children = await _readAllDirectoryEntries(reader);
  const dirPrefix = `${relPrefix || ''}${entry.name}/`;
  let out = [];
  for (const child of children) {
    out = out.concat(await _collectFilesFromEntry(child, dirPrefix));
  }
  return out;
}

async function _collectOsDropUploads(dataTransfer) {
  const out = [];
  const items = dataTransfer.items ? [...dataTransfer.items] : [];
  const files = dataTransfer.files ? [...dataTransfer.files] : [];
  if (items.length) {
    const entries = [];
    for (const item of items) {
      if (item.kind !== 'file') continue;
      const getAsEntry = item.getAsEntry || item.webkitGetAsEntry;
      const entry = typeof getAsEntry === 'function' ? getAsEntry.call(item) : null;
      if (!entry) continue;
      entries.push(entry);
    }
    for (const entry of entries) {
      out.push(...await _collectFilesFromEntry(entry, ''));
    }
    if (out.length) return out;
  }
  for (const file of files) {
    out.push({ file, relDir: '' });
  }
  return out;
}

async function uploadOsDropToWorkspace(dataTransfer, destDir) {
  if (!S.session || !dataTransfer) return;
  if(_workspacePathIsReadOnly(destDir || '.')){
    showToast(t('external_link_read_only'), 2000);
    return;
  }
  const uploads = await _collectOsDropUploads(dataTransfer);
  for (const { file, relDir } of uploads) {
    await uploadToWorkspace(file, _targetDirForRelDir(destDir, relDir));
  }
  if (S.session) await loadDir(S.currentDir);
}

function _clearWorkspaceOsUploadDragOver() {
  document.querySelectorAll('.file-item.drag-over-upload,.breadcrumb-seg.drag-over-upload').forEach((el) => {
    el.classList.remove('drag-over-upload');
  });
}

function _bindWorkspaceOsUploadDropTarget(el, destDir) {
  // Use addEventListener (not on-property assignment) so these OS-upload
  // handlers COMPOSE with the workspace tree-MOVE handlers bound by
  // _bindWorkspaceMoveDropTarget() on the same element. A property assignment
  // for the drop handler here would overwrite the move handler, and a
  // workspace-file drag would fall through to the document drop (inserting
  // @path into the composer) instead of moving the file. Each handler gates on
  // its own drag type (_isOsFilesDrag vs _isWorkspaceTreeMoveDrag), so only the
  // matching one acts.
  el.addEventListener('dragenter', (e) => {
    if (!_isOsFilesDrag(e)) return;
    e.preventDefault();
    e.stopPropagation();
    el.classList.add('drag-over-upload');
  });
  el.addEventListener('dragover', (e) => {
    if (!_isOsFilesDrag(e)) return;
    e.preventDefault();
    e.stopPropagation();
    e.dataTransfer.dropEffect = 'copy';
    el.classList.add('drag-over-upload');
  });
  el.addEventListener('dragleave', (e) => {
    if (el.contains(e.relatedTarget)) return;
    el.classList.remove('drag-over-upload');
  });
  el.addEventListener('drop', async (e) => {
    if (!_isOsFilesDrag(e)) return;
    e.preventDefault();
    e.stopPropagation();
    el.classList.remove('drag-over-upload');
    if(_workspacePathIsReadOnly(destDir || '.')){
      showToast(t('external_link_read_only'), 2000);
      return;
    }
    await uploadOsDropToWorkspace(e.dataTransfer, destDir);
  });
}

// Drag-and-drop files onto workspace file tree
if (typeof document !== 'undefined') {
  const _wsUploadInit = () => {
    const tree = $('fileTree');
    if (!tree) return;
    tree.addEventListener('dragenter', (e) => {
      if (e.dataTransfer && e.dataTransfer.types && e.dataTransfer.types.includes('Files')) {
        e.preventDefault();
        e.stopPropagation();
      }
    });
    tree.addEventListener('dragover', (e) => {
      if (e.dataTransfer && e.dataTransfer.types && e.dataTransfer.types.includes('Files')) {
        e.preventDefault();
        e.stopPropagation();
        if (e.target.closest('.file-item[data-ws-type="dir"],.file-item[data-ws-is-dir="true"],.breadcrumb-seg')) return;
        e.dataTransfer.dropEffect = 'copy';
        tree.classList.add('drag-over-upload');
      }
    });
    tree.addEventListener('dragleave', (e) => {
      if (tree.contains(e.relatedTarget)) return;
      tree.classList.remove('drag-over-upload');
    });
    tree.addEventListener('drop', async (e) => {
      tree.classList.remove('drag-over-upload');
      if (!e.dataTransfer || !e.dataTransfer.types || !e.dataTransfer.types.includes('Files')) return;
      if (e.target.closest('.file-item[data-ws-type="dir"],.file-item[data-ws-is-dir="true"],.breadcrumb-seg')) return;
      e.preventDefault();
      e.stopPropagation();
      if(_workspacePathIsReadOnly(S.currentDir || '.')){
        showToast(t('external_link_read_only'), 2000);
        return;
      }
      await uploadOsDropToWorkspace(e.dataTransfer, S.currentDir || '.');
    });
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', _wsUploadInit, {once: true});
  } else {
    _wsUploadInit();
  }
}
