// Delegate visibility strip: a read-only view of the open session's delegated
// subagents (GET /api/session/delegates). Status, timing, the profile or route
// each child ran as, and a bounded tail of its live log. No stop or steer.
//
// It polls only while something is running (or right after a delegate_task
// call starts, until the children appear) and only for the session that is
// open in this window. Other sessions and windows are never touched.

const DELEGATES_POLL_MS=3000;
const DELEGATES_WATCH_MS=60000;
const DELEGATES_TAIL_LINES=40;
let _delegatesSid='';
let _delegatesTimer=null;
let _delegatesWatchUntil=0;
let _delegatesInflightSid='';
let _delegatesRefreshQueued=false;
let _delegatesData=null;
let _delegatesCollapsed=false;
let _delegatesOpenTails=Object.create(null);

function _delegatesCurrentSid(){
  return (typeof S!=='undefined'&&S&&S.session&&S.session.session_id)||'';
}

function _delegatesStop(){
  if(_delegatesTimer){clearTimeout(_delegatesTimer);_delegatesTimer=null;}
}

function _delegatesReset(sid){
  _delegatesStop();
  _delegatesSid=sid||'';
  _delegatesWatchUntil=0;
  _delegatesRefreshQueued=false;
  _delegatesData=null;
  _delegatesOpenTails=Object.create(null);
  _renderDelegatesStrip();
}

function _delegatesShouldPoll(data){
  if(!_delegatesSid||_delegatesSid!==_delegatesCurrentSid()) return false;
  if(data&&Number(data.running)>0) return true;
  return Date.now()<_delegatesWatchUntil;
}

function _delegatesSchedule(data){
  _delegatesStop();
  if(!_delegatesShouldPoll(data)) return;
  const wait=Math.max(1000,Number(data&&data.poll_after_ms)||DELEGATES_POLL_MS);
  _delegatesTimer=setTimeout(()=>{_delegatesTimer=null;refreshDelegatesStrip(_delegatesSid);},wait);
}

// Entry point. Called when a session is loaded, when a delegate_task call
// starts in the live stream (opts.watch) and when the turn ends.
async function refreshDelegatesStrip(sid,opts={}){
  sid=String(sid||'');
  const current=_delegatesCurrentSid();
  if(!sid||sid!==current){
    if(_delegatesSid&&_delegatesSid!==current) _delegatesReset(current);
    return;
  }
  if(sid!==_delegatesSid) _delegatesReset(sid);
  if(opts.watch) _delegatesWatchUntil=Date.now()+DELEGATES_WATCH_MS;
  if(opts.stopWatch) _delegatesWatchUntil=0;
  // One request per session at a time. A request still running for a session
  // the window has left must not block the fetch for the one it opened. A
  // refresh that arrives while one runs (e.g. the turn ending) queues exactly
  // one follow-up, so the in-flight request's older snapshot is never final.
  if(_delegatesInflightSid===sid){ _delegatesRefreshQueued=true; return; }
  _delegatesInflightSid=sid;
  _delegatesRefreshQueued=false;
  let data=null;
  try{
    data=await api('/api/session/delegates?session_id='+encodeURIComponent(sid),{timeoutToast:false,retries:0,redirect401:false});
  }catch(_){
    data=null;
  }finally{
    if(_delegatesInflightSid===sid) _delegatesInflightSid='';
  }
  if(sid!==_delegatesSid||sid!==_delegatesCurrentSid()){ _delegatesRefreshQueued=false; return; }
  if(data&&Array.isArray(data.delegations)) _delegatesData=data;
  _renderDelegatesStrip();
  if(_delegatesRefreshQueued){
    _delegatesRefreshQueued=false;
    return refreshDelegatesStrip(sid);
  }
  _delegatesSchedule(_delegatesData);
}

function _delegatesFmtElapsed(seconds){
  seconds=Math.max(0,Math.floor(Number(seconds)||0));
  if(seconds<60) return seconds+'s';
  const m=Math.floor(seconds/60),s=seconds%60;
  if(m<60) return m+'m '+String(s).padStart(2,'0')+'s';
  return Math.floor(m/60)+'h '+String(m%60).padStart(2,'0')+'m';
}

function _delegatesTaskElapsed(task,delegation){
  const now=Date.now()/1000;
  const start=Number(task.started_at||delegation.started_at)||0;
  if(task.duration_seconds!=null&&!task.running) return Number(task.duration_seconds);
  if(!start) return null;
  const end=task.running?now:(Number(delegation.completed_at)||Number(task.last_activity_at)||now);
  return Math.max(0,end-start);
}

function _delegatesStatusLabel(status){
  const key='delegates_status_'+String(status||'unknown').replace(/[^a-z_]/g,'');
  const label=(typeof t==='function')?t(key):'';
  return label&&label!==key?label:String(status||'unknown');
}

function _delegatesTailText(text){
  const lines=String(text||'').replace(/\s+$/,'').split('\n');
  return lines.slice(-DELEGATES_TAIL_LINES).join('\n');
}

function _delegatesEl(tag,cls,text){
  const el=document.createElement(tag);
  if(cls) el.className=cls;
  if(text!=null) el.textContent=String(text);
  return el;
}

function _delegatesTaskRow(task,delegation){
  const row=_delegatesEl('div','delegate-task');
  row.dataset.status=String(task.status||'unknown');
  const head=_delegatesEl('div','delegate-task-head');
  head.appendChild(_delegatesEl('span','delegate-dot'));
  const goal=_delegatesEl('span','delegate-goal',task.goal||('#'+(Number(task.index)+1)));
  goal.title=task.goal||'';
  head.appendChild(goal);
  if(task.profile){
    head.appendChild(_delegatesEl('span','delegate-badge delegate-profile',t('delegates_ran_as',task.profile)));
  }else if(task.route_label){
    head.appendChild(_delegatesEl('span','delegate-badge delegate-route',t('delegates_route',task.route_label)));
  }
  head.appendChild(_delegatesEl('span','delegate-status',_delegatesStatusLabel(task.status)));
  const elapsed=_delegatesTaskElapsed(task,delegation);
  if(elapsed!=null) head.appendChild(_delegatesEl('span','delegate-elapsed',_delegatesFmtElapsed(elapsed)));
  const key=delegation.delegation_id+':'+task.index;
  const hasTail=!!(task.tail&&task.tail.text);
  const open=(key in _delegatesOpenTails)?_delegatesOpenTails[key]:!!task.running;
  if(hasTail){
    const toggle=_delegatesEl('button','delegate-tail-toggle',open?t('delegates_hide_log'):t('delegates_show_log'));
    toggle.type='button';
    toggle.dataset.focusKey='tail:'+key;
    toggle.setAttribute('aria-expanded',open?'true':'false');
    toggle.onclick=()=>{_delegatesOpenTails[key]=!open;_renderDelegatesStrip();};
    head.appendChild(toggle);
  }
  if(task.child_session_id){
    const link=_delegatesEl('button','delegate-open',t('delegates_open_transcript'));
    link.type='button';
    link.dataset.focusKey='open:'+key;
    // Exact target: a child of a compressed conversation must open itself, not
    // fold into the parent's lineage (the sidebar's child links do the same).
    link.onclick=()=>{if(typeof loadSession==='function') loadSession(task.child_session_id,{skipLineageResolve:true});};
    head.appendChild(link);
  }
  row.appendChild(head);
  if(hasTail&&open){
    const pre=_delegatesEl('pre','delegate-tail',_delegatesTailText(task.tail.text));
    pre.setAttribute('aria-label',t('delegates_log_label'));
    row.appendChild(pre);
  }
  return row;
}

function _renderDelegatesStrip(){
  const strip=document.getElementById('delegatesStrip');
  if(!strip) return;
  const data=_delegatesData;
  const delegations=(data&&Array.isArray(data.delegations))?data.delegations:[];
  if(!_delegatesSid||!delegations.length){
    strip.hidden=true;
    strip.replaceChildren();
    return;
  }
  const running=Number(data.running)||0;
  const taskCount=delegations.reduce((n,d)=>n+((d.tasks||[]).length),0);
  // Keep a tail the user scrolled up in place across refreshes, and the list's
  // own scroll position and keyboard focus (the rows are rebuilt each refresh).
  const scrollTops={};
  strip.querySelectorAll('pre.delegate-tail[data-key]').forEach(pre=>{
    if(pre.scrollTop+pre.clientHeight<pre.scrollHeight-4) scrollTops[pre.dataset.key]=pre.scrollTop;
  });
  const oldBody=strip.querySelector('.delegates-body');
  const bodyScrollTop=oldBody?oldBody.scrollTop:0;
  const active=(typeof document!=='undefined')?document.activeElement:null;
  const focusKey=(active&&strip.contains(active)&&active.dataset)?(active.dataset.focusKey||''):'';
  strip.hidden=false;
  strip.classList.toggle('is-running',running>0);
  const header=_delegatesEl('button','delegates-header');
  header.type='button';
  header.dataset.focusKey='header';
  header.setAttribute('aria-expanded',_delegatesCollapsed?'false':'true');
  header.appendChild(_delegatesEl('span','delegates-title',t('delegates_title')));
  header.appendChild(_delegatesEl('span','delegates-summary',
    running>0?t('delegates_running',running):t('delegates_count',taskCount)));
  header.onclick=()=>{_delegatesCollapsed=!_delegatesCollapsed;_renderDelegatesStrip();};
  const body=_delegatesEl('div','delegates-body');
  body.hidden=_delegatesCollapsed;
  for(const delegation of delegations){
    const group=_delegatesEl('div','delegate-group');
    group.dataset.delegationId=delegation.delegation_id;
    if(delegation.background) group.appendChild(_delegatesEl('div','delegate-group-meta',
      t('delegates_background')+(delegation.delivery_state?' · '+delegation.delivery_state:'')));
    for(const task of (delegation.tasks||[])){
      const row=_delegatesTaskRow(task,delegation);
      const pre=row.querySelector('pre.delegate-tail');
      if(pre) pre.dataset.key=delegation.delegation_id+':'+task.index;
      group.appendChild(row);
    }
    body.appendChild(group);
  }
  if(data.live_registry==null&&running===0){
    body.appendChild(_delegatesEl('div','delegates-note',t('delegates_live_unknown')));
  }
  strip.replaceChildren(header,body);
  strip.querySelectorAll('pre.delegate-tail[data-key]').forEach(pre=>{
    const key=pre.dataset.key;
    pre.scrollTop=(key in scrollTops)?scrollTops[key]:pre.scrollHeight;
  });
  if(bodyScrollTop) body.scrollTop=bodyScrollTop;
  if(focusKey){
    const target=Array.from(strip.querySelectorAll('[data-focus-key]')).find(el=>el.dataset.focusKey===focusKey);
    if(target&&typeof target.focus==='function'){ try{ target.focus({preventScroll:true}); }catch(_){ target.focus(); } }
  }
}

// Called from syncTopbar() on every session change (including leaving a
// session): fetch once for a newly opened session, hide for none. Cheap when
// the session is unchanged.
function syncDelegatesStripSession(){
  const sid=_delegatesCurrentSid();
  if(sid===_delegatesSid) return;
  if(!sid){_delegatesReset('');return;}
  refreshDelegatesStrip(sid);
}

// Stream hooks (static/messages.js). Kept as plain calls so the handlers there
// stay free of object literals.
function delegatesWatchStarted(sid){ return refreshDelegatesStrip(sid,{watch:true}); }
function delegatesTurnEnded(sid){ return refreshDelegatesStrip(sid,{stopWatch:true}); }
