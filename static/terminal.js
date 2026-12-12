const TERMINAL_UI={
  open:false,
  collapsed:false,
  sessionId:null,
  workspace:null,
  source:null,
  term:null,
  fitAddon:null,
  resizeObserver:null,
  resizeTimer:null,
  closeTimer:null,
  typedLine:'',
  height:null,
  resizeHandleReady:false,
  resizing:false,
  resizeStartY:0,
  resizeStartHeight:0,
  sourceCloseTimer:null,
  lastAppliedTheme:null,
  lastAppliedFontFamily:null,
  fontFitFrame:null,
  fontLoadGeneration:0,
  fontLoadRequest:null,
  inputQueues:new Map(),
};

const TERMINAL_HEIGHT_DEFAULT=260;
const TERMINAL_HEIGHT_MIN=180;
const TERMINAL_HEIGHT_MAX=520;
const TERMINAL_MOBILE_HEIGHT_DEFAULT=190;
const TERMINAL_MOBILE_HEIGHT_MIN=140;
const TERMINAL_MOBILE_HEIGHT_MAX=300;

function _terminalEls(){
  return {
    panel:$('composerTerminalPanel'),
    inner:$('composerTerminalPanel')&&$('composerTerminalPanel').querySelector('.composer-terminal-inner'),
    dock:$('composerTerminalDock'),
    viewport:$('terminalViewport'),
    surface:$('terminalSurface'),
    toggle:$('btnTerminalToggle'),
    workspace:$('terminalWorkspaceLabel'),
    dockWorkspace:$('terminalDockWorkspaceLabel'),
    handle:$('terminalResizeHandle'),
  };
}

function _terminalSessionId(){
  return S.session&&S.session.session_id;
}

function _terminalWorkspaceName(){
  const ws=S.session&&S.session.workspace;
  if(!ws)return '';
  const parts=String(ws).split(/[\\/]+/).filter(Boolean);
  return parts[parts.length-1]||ws;
}

function _isTerminalCloseCommand(value){
  return ['exit','quit','logout','close'].includes(String(value||'').trim().toLowerCase());
}

function _trackTerminalInput(data){
  if(data==='\r'||data==='\n'){
    const command=TERMINAL_UI.typedLine;
    TERMINAL_UI.typedLine='';
    return command;
  }
  if(data==='\u0003'){
    TERMINAL_UI.typedLine='';
    return null;
  }
  if(data==='\u007f'||data==='\b'){
    TERMINAL_UI.typedLine=TERMINAL_UI.typedLine.slice(0,-1);
    return null;
  }
  if(data.length===1&&data>=' '){
    TERMINAL_UI.typedLine+=data;
  }else if(data.length>1&&/^[\x20-\x7e]+$/.test(data)){
    TERMINAL_UI.typedLine+=data;
  }
  return null;
}

// Send terminal input one request at a time per session. Parallel POSTs can
// reach the shell out of order (the server handles each on its own thread), so
// keys typed while a request is in flight wait and go out together in the next
// one. A session has a queue exactly while a request is in flight. The queue
// outlives close and restart (only its unsent keys are dropped), so a reopened
// shell's keys still wait for an earlier request.
const TERMINAL_INPUT_MAX_CHARS=8192; // api/routes.py rejects longer input with 413

function _sendTerminalInput(sid,data){
  // The server counts code points (Python len); [...data] does too.
  if(data.length>TERMINAL_INPUT_MAX_CHARS&&[...data].length>TERMINAL_INPUT_MAX_CHARS){
    // One paste over the limit is refused whole, as the server would refuse it.
    showToast(t('terminal_input_failed')+'input too large',2600,'error');
    return;
  }
  const queue=TERMINAL_UI.inputQueues.get(sid);
  if(queue){
    queue.pending+=data;
    return;
  }
  const fresh={pending:data,generation:0};
  TERMINAL_UI.inputQueues.set(sid,fresh);
  _flushTerminalInput(sid,fresh);
}

function _dropUnsentTerminalInput(sid){
  const queue=sid&&TERMINAL_UI.inputQueues.get(sid);
  if(!queue)return;
  queue.pending='';
  queue.generation+=1;
}

function _flushTerminalInput(sid,queue){
  if(!queue.pending){
    TERMINAL_UI.inputQueues.delete(sid);
    return;
  }
  // Keys joined while waiting can exceed the server's limit; send them in pieces
  // (JS length counts UTF-16 units, never fewer than Python's len) without
  // splitting a surrogate pair.
  let end=Math.min(queue.pending.length,TERMINAL_INPUT_MAX_CHARS);
  if(end<queue.pending.length){
    const last=queue.pending.charCodeAt(end-1);
    if(last>=0xd800&&last<=0xdbff)end-=1;
  }
  const data=queue.pending.slice(0,end);
  queue.pending=queue.pending.slice(end);
  const generation=queue.generation;
  api('/api/terminal/input',{method:'POST',body:JSON.stringify({
    session_id:sid,
    data,
  })})
    .catch(e=>{
      // A request for a shell that has since been closed or restarted says
      // nothing about the keys typed into the new one.
      if(queue.generation!==generation)return;
      // Keys queued after the lost ones would leave a gap in the command line,
      // possibly followed by Enter, so drop them too.
      queue.pending='';
      showToast(t('terminal_input_failed')+e.message,2600,'error');
    })
    .finally(()=>_flushTerminalInput(sid,queue));
}

function _terminalCssVar(name,fallback){
  const value=getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return value||fallback;
}

function _terminalTheme(){
  const isDark=document.documentElement.classList.contains('dark');
  const background=_terminalCssVar('--code-bg',isDark?'#1A1A2E':'#F5F0E5');
  const foreground=_terminalCssVar('--pre-text',_terminalCssVar('--text',isDark?'#E2E8F0':'#1A1610'));
  const muted=_terminalCssVar('--muted',isDark?'#C0C0C0':'#5C5344');
  const accent=_terminalCssVar('--accent-text',_terminalCssVar('--accent',isDark?'#FFD700':'#8B6508'));
  const error=_terminalCssVar('--error',isDark?'#EF5350':'#C62828');
  const success=_terminalCssVar('--success',isDark?'#4CAF50':'#3D8B40');
  const warning=_terminalCssVar('--warning',isDark?'#FFA726':'#E68A00');
  const info=_terminalCssVar('--info',isDark?'#4DD0E1':'#0288A8');
  return {
    background,
    foreground,
    cursor:accent,
    selectionBackground:_terminalCssVar('--accent-bg-strong',isDark?'rgba(255,215,0,.18)':'rgba(184,134,11,.18)'),
    black:isDark?'#0D0D1A':'#1A1610',
    red:error,
    green:success,
    yellow:warning,
    blue:info,
    magenta:accent,
    cyan:info,
    white:foreground,
    brightBlack:muted,
    brightRed:error,
    brightGreen:success,
    brightYellow:accent,
    brightBlue:info,
    brightMagenta:accent,
    brightCyan:info,
    brightWhite:isDark?'#FFFFFF':'#0F0D08',
  };
}

function _terminalMonoFont(){
  return _terminalCssVar(
    '--font-mono',
    'ui-monospace,"SFMono-Regular","SF Mono",Menlo,Consolas,"Liberation Mono",monospace'
  );
}

function _terminalThemesEqual(left,right){
  if(left===right)return true;
  if(!left||!right)return false;
  const leftKeys=Object.keys(left);
  const rightKeys=Object.keys(right);
  return leftKeys.length===rightKeys.length&&leftKeys.every(key=>Object.prototype.hasOwnProperty.call(right,key)&&left[key]===right[key]);
}

function _scheduleTerminalFontFit(term){
  if(TERMINAL_UI.fontFitFrame!==null)return;
  TERMINAL_UI.fontFitFrame=requestAnimationFrame(()=>{
    TERMINAL_UI.fontFitFrame=null;
    if(TERMINAL_UI.term!==term||!TERMINAL_UI.open||TERMINAL_UI.collapsed)return;
    _fitTerminal();
  });
}

function _watchTerminalFontLoad(term,fontFamily){
  const request={
    generation:TERMINAL_UI.fontLoadGeneration+1,
    term,
    fontFamily,
  };
  TERMINAL_UI.fontLoadGeneration=request.generation;
  TERMINAL_UI.fontLoadRequest=request;
  const fontSet=document.fonts;
  if(!fontSet||typeof fontSet.load!=='function')return;
  const fontSize=Number(term.options&&term.options.fontSize);
  const fontShorthand=(Number.isFinite(fontSize)&&fontSize>0?fontSize:13)+'px '+fontFamily;
  let load;
  try{
    load=document.fonts.load(fontShorthand);
  }catch(_){
    return;
  }
  Promise.resolve(load).then(fontFaces=>{
    if(!fontFaces||fontFaces.length===0)return;
    if(TERMINAL_UI.fontLoadRequest!==request
      ||TERMINAL_UI.fontLoadGeneration!==request.generation
      ||TERMINAL_UI.term!==term
      ||!TERMINAL_UI.open
      ||TERMINAL_UI.collapsed
      ||TERMINAL_UI.lastAppliedFontFamily!==fontFamily)return;
    _scheduleTerminalFontFit(term);
  },()=>{});
}

function syncComposerTerminalAppearance(forceFontLoad=false){
  if(!TERMINAL_UI.term)return;
  const term=TERMINAL_UI.term;
  const theme=_terminalTheme();
  const fontFamily=_terminalMonoFont();
  if(!_terminalThemesEqual(TERMINAL_UI.lastAppliedTheme,theme)){
    term.options.theme=theme;
    TERMINAL_UI.lastAppliedTheme={...theme};
  }
  const fontFamilyChanged=TERMINAL_UI.lastAppliedFontFamily!==fontFamily;
  if(fontFamilyChanged){
    term.options.fontFamily=fontFamily;
    TERMINAL_UI.lastAppliedFontFamily=fontFamily;
    _scheduleTerminalFontFit(term);
  }
  if(fontFamilyChanged||forceFontLoad){
    _watchTerminalFontLoad(term,fontFamily);
  }
}

// Screen reader mode makes xterm.js expose its rows as an accessibility tree
// and announce new output through a live region. It is off by default because
// that extra DOM work only helps assistive technology users.
function applyTerminalScreenReaderMode(){
  const term=TERMINAL_UI.term;
  if(!term)return;
  term.options.screenReaderMode=!!window._screenReaderMode;
}

function _xtermReady(){
  return typeof window.Terminal==='function';
}

function _ensureXterm(){
  const {surface}= _terminalEls();
  if(!surface)return null;
  if(TERMINAL_UI.term)return TERMINAL_UI.term;
  if(!_xtermReady()){
    surface.textContent='Terminal library failed to load. Check network access to cdn.jsdelivr.net.';
    return null;
  }
  const theme=_terminalTheme();
  const fontFamily=_terminalMonoFont();
  const term=new window.Terminal({
    cursorBlink:true,
    fontSize:13,
    fontFamily,
    scrollback:1000,
    convertEol:false,
    screenReaderMode:!!window._screenReaderMode,
    theme,
  });
  let fitAddon=null;
  if(window.FitAddon&&typeof window.FitAddon.FitAddon==='function'){
    fitAddon=new window.FitAddon.FitAddon();
    term.loadAddon(fitAddon);
  }
  if(window.WebLinksAddon&&typeof window.WebLinksAddon.WebLinksAddon==='function'){
    term.loadAddon(new window.WebLinksAddon.WebLinksAddon());
  }
  term.open(surface);
  term.onData(data=>{
    const completedCommand=_trackTerminalInput(data);
    if(completedCommand!==null&&_isTerminalCloseCommand(completedCommand)){
      closeComposerTerminal();
      return;
    }
    const sid=TERMINAL_UI.sessionId||_terminalSessionId();
    if(!sid)return;
    _sendTerminalInput(sid,data);
  });
  TERMINAL_UI.term=term;
  TERMINAL_UI.fitAddon=fitAddon;
  TERMINAL_UI.lastAppliedTheme={...theme};
  TERMINAL_UI.lastAppliedFontFamily=fontFamily;
  _fitTerminal();
  _watchTerminalFontLoad(term,fontFamily);
  return term;
}

function _terminalDimensions(){
  const term=TERMINAL_UI.term;
  if(term&&term.cols&&term.rows)return {rows:term.rows,cols:term.cols};
  return {rows:18,cols:80};
}

function _terminalHeightBounds(){
  const mobile=window.matchMedia&&window.matchMedia('(max-width: 700px)').matches;
  const min=mobile?TERMINAL_MOBILE_HEIGHT_MIN:TERMINAL_HEIGHT_MIN;
  const maxByViewport=Math.floor(window.innerHeight*(mobile?0.44:0.5));
  const hardMax=mobile?TERMINAL_MOBILE_HEIGHT_MAX:TERMINAL_HEIGHT_MAX;
  return {
    min,
    max:Math.max(min,Math.min(hardMax,maxByViewport)),
    defaultHeight:mobile?TERMINAL_MOBILE_HEIGHT_DEFAULT:TERMINAL_HEIGHT_DEFAULT,
  };
}

function _clampTerminalHeight(height){
  const bounds=_terminalHeightBounds();
  const n=Number(height);
  const fallback=TERMINAL_UI.height||bounds.defaultHeight;
  return Math.max(bounds.min,Math.min(bounds.max,Number.isFinite(n)?n:fallback));
}

function _applyTerminalHeight(height){
  const {inner,handle}= _terminalEls();
  const next=_clampTerminalHeight(height);
  TERMINAL_UI.height=next;
  if(inner)inner.style.setProperty('--composer-terminal-height',next+'px');
  if(handle){
    const bounds=_terminalHeightBounds();
    handle.setAttribute('aria-valuemin',String(bounds.min));
    handle.setAttribute('aria-valuemax',String(bounds.max));
    handle.setAttribute('aria-valuenow',String(next));
  }
  if(TERMINAL_UI.open&&!TERMINAL_UI.collapsed){
    _fitTerminal();
    _syncTerminalTranscriptSpace(true);
  }
  return next;
}

function _resetTerminalHeightForViewport(){
  const bounds=_terminalHeightBounds();
  _applyTerminalHeight(TERMINAL_UI.height||bounds.defaultHeight);
}

function _startTerminalHeightResize(ev){
  if(ev.pointerType==='touch')return;
  const {inner,handle}= _terminalEls();
  if(!inner||!handle)return;
  ev.preventDefault();
  TERMINAL_UI.resizing=true;
  TERMINAL_UI.resizeStartY=ev.clientY;
  TERMINAL_UI.resizeStartHeight=TERMINAL_UI.height||inner.getBoundingClientRect().height||_terminalHeightBounds().defaultHeight;
  inner.classList.add('is-resizing');
  try{handle.setPointerCapture(ev.pointerId);}catch(_){}
}

function _moveTerminalHeightResize(ev){
  if(!TERMINAL_UI.resizing)return;
  ev.preventDefault();
  _applyTerminalHeight(TERMINAL_UI.resizeStartHeight+(TERMINAL_UI.resizeStartY-ev.clientY));
}

function _endTerminalHeightResize(ev){
  if(!TERMINAL_UI.resizing)return;
  TERMINAL_UI.resizing=false;
  const {inner,handle}= _terminalEls();
  if(inner)inner.classList.remove('is-resizing');
  if(handle&&ev&&ev.pointerId!==undefined)try{handle.releasePointerCapture(ev.pointerId);}catch(_){}
  _fitTerminal();
}

function _handleTerminalResizeKey(ev){
  let delta=0;
  if(ev.key==='ArrowUp')delta=16;
  else if(ev.key==='ArrowDown')delta=-16;
  else if(ev.key==='PageUp')delta=64;
  else if(ev.key==='PageDown')delta=-64;
  else if(ev.key==='Home'){
    ev.preventDefault();
    return _applyTerminalHeight(_terminalHeightBounds().min);
  }
  else if(ev.key==='End'){
    ev.preventDefault();
    return _applyTerminalHeight(_terminalHeightBounds().max);
  }
  else return;
  ev.preventDefault();
  _applyTerminalHeight((TERMINAL_UI.height||_terminalHeightBounds().defaultHeight)+delta);
}

function _initTerminalResizeHandle(){
  if(TERMINAL_UI.resizeHandleReady)return;
  const {handle}= _terminalEls();
  if(!handle)return;
  TERMINAL_UI.resizeHandleReady=true;
  handle.addEventListener('pointerdown',_startTerminalHeightResize);
  handle.addEventListener('pointermove',_moveTerminalHeightResize);
  handle.addEventListener('pointerup',_endTerminalHeightResize);
  handle.addEventListener('pointercancel',_endTerminalHeightResize);
  handle.addEventListener('keydown',_handleTerminalResizeKey);
}

function _terminalMessagesEl(){
  return document.getElementById('messages');
}

function _terminalIsMessagesNearBottom(el){
  if(!el)return false;
  return el.scrollHeight-el.scrollTop-el.clientHeight<150;
}

function _syncTerminalTranscriptSpace(open,opts){
  opts=opts||{};
  const messages=_terminalMessagesEl();
  if(!messages)return;
  const wasNearBottom=_terminalIsMessagesNearBottom(messages);
  if(!open){
    messages.classList.remove('terminal-open');
    messages.classList.remove('terminal-collapsed');
    messages.classList.remove('terminal-expanding-from-dock');
    messages.style.removeProperty('--terminal-card-height');
    messages.style.removeProperty('--terminal-dock-height');
    if(wasNearBottom&&typeof scrollToBottom==='function')requestAnimationFrame(scrollToBottom);
    return;
  }
  if(open==='collapsed'){
    messages.classList.remove('terminal-open');
    messages.classList.add('terminal-collapsed');
  }else{
    messages.classList.add('terminal-open');
    messages.classList.remove('terminal-collapsed');
  }
  const measure=()=>{
    if(!TERMINAL_UI.open)return;
    const {panel,inner,dock}= _terminalEls();
    const target=open==='collapsed'?(dock||panel):(inner||panel);
    const h=target&&target.getBoundingClientRect().height;
    if(h>0){
      if(open==='collapsed')messages.style.setProperty('--terminal-dock-height',Math.ceil(h+24)+'px');
      else messages.style.setProperty('--terminal-card-height',Math.ceil(h+24)+'px');
    }
    if(wasNearBottom&&typeof scrollToBottom==='function')scrollToBottom();
  };
  if(opts.immediate)measure();
  requestAnimationFrame(measure);
  setTimeout(measure,420);
}

function _fitTerminal(){
  const term=TERMINAL_UI.term;
  if(!term)return;
  if(TERMINAL_UI.collapsed)return;
  try{
    if(TERMINAL_UI.fitAddon)TERMINAL_UI.fitAddon.fit();
  }catch(_){}
  _syncTerminalTranscriptSpace(true);
  _scheduleTerminalResize();
}

function _setTerminalChromeState(state){
  const {panel,inner,dock,workspace,dockWorkspace}= _terminalEls();
  const composerWrap=$('composerWrap');
  if(!panel)return;
  const collapsed=state==='collapsed';
  const expanded=state==='expanded';
  if(composerWrap)composerWrap.classList.toggle('terminal-dock-visible',collapsed);
  panel.hidden=!(collapsed||expanded);
  panel.classList.toggle('is-open',expanded);
  panel.classList.toggle('is-collapsed',collapsed);
  if(inner)inner.setAttribute('aria-hidden',collapsed?'true':'false');
  if(dock)dock.hidden=!collapsed;
  const label=_terminalWorkspaceName();
  if(workspace)workspace.textContent=label;
  if(dockWorkspace)dockWorkspace.textContent=label;
}

function syncTerminalBackendState(data){
  S.terminalRemoteBackend=!!(data&&data.terminal_remote_backend);
  return S.terminalRemoteBackend;
}

function _terminalRemoteBackendUnsupportedMessage(){
  const key=t('terminal_remote_backend_unsupported');
  return key&&key!=='terminal_remote_backend_unsupported'
    ? key
    : 'Embedded terminal is only supported for local terminal backends.';
}

function _terminalStartErrorMessage(err){
  if(err&&err.body){
    try{
      const payload=JSON.parse(err.body);
      if(payload&&payload.error==='remote_terminal_backend_unsupported'){
        S.terminalRemoteBackend=true;
        syncTerminalButton();
        return String(payload.message||_terminalRemoteBackendUnsupportedMessage());
      }
    }catch(_){}
  }
  return err&&err.message?err.message:String(err||'');
}

function syncTerminalButton(){
  const {toggle}= _terminalEls();
  const currentSid=_terminalSessionId();
  const currentWorkspace=S.session&&S.session.workspace;
  if(TERMINAL_UI.open&&TERMINAL_UI.sessionId&&(currentSid!==TERMINAL_UI.sessionId||currentWorkspace!==TERMINAL_UI.workspace)){
    closeComposerTerminal(TERMINAL_UI.sessionId);
  }
  if(!toggle)return;
  const hasWorkspace=!!(S.session&&S.session.workspace);
  const remoteBackend=!!S.terminalRemoteBackend;
  toggle.disabled=!hasWorkspace||remoteBackend;
  toggle.classList.toggle('active',TERMINAL_UI.open);
  toggle.setAttribute('aria-pressed',TERMINAL_UI.open?'true':'false');
  toggle.title=!hasWorkspace
    ? t('terminal_no_workspace_title')
    : (remoteBackend
      ? _terminalRemoteBackendUnsupportedMessage()
      : (TERMINAL_UI.collapsed?t('terminal_expand'):t('terminal_open_title')));
  toggle.setAttribute('aria-label',toggle.title);
}

function focusComposerTerminalInput(){
  if(TERMINAL_UI.term)TERMINAL_UI.term.focus();
}

// The delayed close after 'terminal_closed' belongs to the stream that ended.
// Without an owner, a restart/reopen inside the 260 ms window gets torn down by
// the previous shell's timer. Cancel it whenever a new stream takes the pane.
function _cancelScheduledTerminalClose(){
  if(TERMINAL_UI.sourceCloseTimer===null)return;
  clearTimeout(TERMINAL_UI.sourceCloseTimer);
  TERMINAL_UI.sourceCloseTimer=null;
}

function _connectTerminalOutput(){
  const sid=_terminalSessionId();
  if(!sid)return;
  if(TERMINAL_UI.source){
    try{if(TERMINAL_UI.source.readyState!==2)TERMINAL_UI.source.close();}catch(_){}
    TERMINAL_UI.source=null;
  }
  const url=new URL('api/terminal/output',document.baseURI||location.href);
  url.searchParams.set('session_id',sid);
  const source=new EventSource(url.href,{withCredentials:true});
  TERMINAL_UI.source=source;
  source.addEventListener('output',ev=>{
    if(TERMINAL_UI.source!==source)return;
    let text='';
    try{text=(JSON.parse(ev.data)||{}).text||'';}
    catch(_){text=ev.data||'';}
    if(TERMINAL_UI.term&&text)TERMINAL_UI.term.write(text);
    if(text&&window._terminalAutoExpandOnOutput&&TERMINAL_UI.open&&TERMINAL_UI.collapsed)expandComposerTerminal({focus:false});
  });
  source.addEventListener('terminal_closed',()=>{
    if(TERMINAL_UI.source!==source)return;
    if(TERMINAL_UI.term)TERMINAL_UI.term.writeln('\r\n[terminal closed]\r\n');
    try{if(source&&source.readyState!==2)source.close();}catch(_){}
    TERMINAL_UI.source=null;
    // Owner-guarded: this scheduled close belongs to the source that just ended.
    // A restart or reopen within the delay installs a new source, which must not
    // be torn down by the previous shell's timer.
    _cancelScheduledTerminalClose();
    TERMINAL_UI.sourceCloseTimer=setTimeout(()=>{
      TERMINAL_UI.sourceCloseTimer=null;
      if(TERMINAL_UI.source)return;
      closeComposerTerminal(null,{skipApi:true});
    },260);
  });
  source.addEventListener('terminal_error',ev=>{
    if(TERMINAL_UI.source!==source)return;
    let msg=t('terminal_error');
    try{msg=(JSON.parse(ev.data)||{}).error||msg;}catch(_){}
    if(TERMINAL_UI.term)TERMINAL_UI.term.writeln('\r\n[terminal error] '+msg+'\r\n');
    try{if(source&&source.readyState!==2)source.close();}catch(_){}
    TERMINAL_UI.source=null;
  });
  // A successful (re)connect clears the notify latch so the NEXT outage notifies
  // again — "once per outage", not "once per source lifetime". Without this, a
  // source that errors, auto-reconnects, then drops a second time would stay
  // silent (guard already true, not CLOSED) — the exact freeze this handler
  // prevents.
  source.addEventListener('open',()=>{
    if(TERMINAL_UI.source!==source)return;
    source._terminalErrNotified=false;
  });
  // Transport-level failures (session expired, gateway killed, network drop)
  // fire 'error' rather than a terminal_* event; without this the terminal froze
  // with no feedback and no telemetry. Let the browser auto-reconnect a merely
  // CONNECTING source (no manual loop/backoff), but surface a permanently CLOSED
  // one and tear it down so a restart can reconnect. Notify once per outage so a
  // flapping connection can't flood the pane or telemetry.
  source.addEventListener('error',()=>{
    if(TERMINAL_UI.source!==source)return;
    const closed=source.readyState===EventSource.CLOSED;
    if(closed||!source._terminalErrNotified){
      source._terminalErrNotified=true;
      if(typeof recordClientSSEError==='function')recordClientSSEError('terminal',{ready_state:source?source.readyState:null,reason:'terminal EventSource.onerror'});
      if(TERMINAL_UI.term)TERMINAL_UI.term.writeln('\r\n[terminal '+(closed?'disconnected':'connection lost, reconnecting…')+']\r\n');
    }
    if(closed){
      try{if(source&&source.readyState!==2)source.close();}catch(_){}
      TERMINAL_UI.source=null;
    }
  });
}

async function _startComposerTerminal(restart=false){
  const sid=_terminalSessionId();
  if(!sid||!(S.session&&S.session.workspace)){
    showToast(t('terminal_no_workspace_title'),2600,'warning');
    syncTerminalButton();
    return;
  }
  if(S.terminalRemoteBackend){
    showToast(_terminalRemoteBackendUnsupportedMessage(),3200,'warning');
    syncTerminalButton();
    return;
  }
  const term=_ensureXterm();
  if(!term)return;
  _fitTerminal();
  const dims=_terminalDimensions();
  try{
    await api('/api/terminal/start',{method:'POST',body:JSON.stringify({
      session_id:sid,
      rows:dims.rows,
      cols:dims.cols,
      restart:!!restart,
    })});
  }catch(e){
    e.message=_terminalStartErrorMessage(e);
    throw e;
  }
  TERMINAL_UI.sessionId=sid;
  TERMINAL_UI.workspace=S.session&&S.session.workspace||null;
  TERMINAL_UI.typedLine='';
  _connectTerminalOutput();
  _resizeComposerTerminal();
}

async function toggleComposerTerminal(force){
  const next=typeof force==='boolean'?force:!TERMINAL_UI.open;
  if(next){
    if(TERMINAL_UI.open){
      if(TERMINAL_UI.collapsed)expandComposerTerminal();
      else focusComposerTerminalInput();
      return;
    }
    const {panel,inner}= _terminalEls();
    const messages=_terminalMessagesEl();
    if(!panel)return;
    clearTimeout(TERMINAL_UI.closeTimer);
    _initTerminalResizeHandle();
    _resetTerminalHeightForViewport();
    if(messages)messages.classList.add('terminal-expanding-from-dock');
    _setTerminalChromeState('expanded');
    TERMINAL_UI.open=true;
    TERMINAL_UI.collapsed=false;
    _syncTerminalTranscriptSpace(true,{immediate:true});
    if(messages)void messages.offsetHeight;
    requestAnimationFrame(()=>{
      panel.classList.add('is-open');
      window.setTimeout(_fitTerminal,80);
      setTimeout(()=>{
        if(messages)messages.classList.remove('terminal-expanding-from-dock');
      },120);
    });
    syncTerminalButton();
    if(!TERMINAL_UI.resizeObserver&&window.ResizeObserver){
      TERMINAL_UI.resizeObserver=new ResizeObserver(()=>_fitTerminal());
      TERMINAL_UI.resizeObserver.observe(inner||panel);
    }
    try{
      await _startComposerTerminal(false);
      focusComposerTerminalInput();
    }catch(e){
      showToast(t('terminal_start_failed')+e.message,3200,'error');
    }
  }else{
    await closeComposerTerminal();
  }
}

function collapseComposerTerminal(){
  if(!TERMINAL_UI.open||TERMINAL_UI.collapsed)return;
  TERMINAL_UI.collapsed=true;
  _setTerminalChromeState('collapsed');
  _syncTerminalTranscriptSpace('collapsed');
  syncTerminalButton();
}

function expandComposerTerminal(opts){
  if(!TERMINAL_UI.open)return;
  const focus = !opts || opts.focus !== false;
  const {panel}= _terminalEls();
  const messages=_terminalMessagesEl();
  TERMINAL_UI.collapsed=false;
  clearTimeout(TERMINAL_UI.closeTimer);
  if(panel)panel.classList.add('is-expanding-from-dock');
  if(messages)messages.classList.add('terminal-expanding-from-dock');
  _syncTerminalTranscriptSpace(true,{immediate:true});
  if(messages)void messages.offsetHeight;
  _setTerminalChromeState('expanded');
  _resetTerminalHeightForViewport();
  requestAnimationFrame(()=>{
    _fitTerminal();
    if(focus) focusComposerTerminalInput();
    setTimeout(()=>{
      if(panel)panel.classList.remove('is-expanding-from-dock');
      if(messages)messages.classList.remove('terminal-expanding-from-dock');
    },120);
  });
  syncTerminalButton();
}

function _disposeXterm(){
  TERMINAL_UI.fontLoadGeneration+=1;
  TERMINAL_UI.fontLoadRequest=null;
  if(TERMINAL_UI.fontFitFrame!==null){
    if(typeof cancelAnimationFrame==='function')cancelAnimationFrame(TERMINAL_UI.fontFitFrame);
    TERMINAL_UI.fontFitFrame=null;
  }
  if(TERMINAL_UI.term){
    try{TERMINAL_UI.term.dispose();}catch(_){}
  }
  TERMINAL_UI.term=null;
  TERMINAL_UI.fitAddon=null;
  TERMINAL_UI.typedLine='';
  TERMINAL_UI.lastAppliedTheme=null;
  TERMINAL_UI.lastAppliedFontFamily=null;
  const {surface}= _terminalEls();
  if(surface)surface.textContent='';
}

async function closeComposerTerminal(sessionId,opts){
  opts=opts||{};
  _cancelScheduledTerminalClose();
  const sid=sessionId||TERMINAL_UI.sessionId||_terminalSessionId();
  if(TERMINAL_UI.source){
    try{if(TERMINAL_UI.source&&TERMINAL_UI.source.readyState!==2)TERMINAL_UI.source.close();}catch(_){}
    TERMINAL_UI.source=null;
  }
  if(sid&&!opts.skipApi){
    api('/api/terminal/close',{method:'POST',body:JSON.stringify({session_id:sid})}).catch(()=>{});
  }
  const {panel}= _terminalEls();
  if(panel){
    panel.classList.remove('is-open','is-collapsed','is-expanding-from-dock');
    _syncTerminalTranscriptSpace(false);
    clearTimeout(TERMINAL_UI.closeTimer);
    TERMINAL_UI.closeTimer=setTimeout(()=>{
      if(!TERMINAL_UI.open)panel.hidden=true;
      _disposeXterm();
    },280);
  }else{
    _syncTerminalTranscriptSpace(false);
    _disposeXterm();
  }
  TERMINAL_UI.open=false;
  TERMINAL_UI.collapsed=false;
  const composerWrap=$('composerWrap');
  if(composerWrap)composerWrap.classList.remove('terminal-dock-visible');
  TERMINAL_UI.sessionId=null;
  TERMINAL_UI.workspace=null;
  // Keys not yet sent belonged to the closed shell.
  _dropUnsentTerminalInput(sid);
  syncTerminalButton();
}

async function restartComposerTerminal(){
  if(!TERMINAL_UI.open||TERMINAL_UI.collapsed)return;
  // A shell that already exited may have a delayed close queued; it must not
  // fire against the replacement stream.
  _cancelScheduledTerminalClose();
  if(TERMINAL_UI.source){
    try{if(TERMINAL_UI.source&&TERMINAL_UI.source.readyState!==2)TERMINAL_UI.source.close();}catch(_){}
    TERMINAL_UI.source=null;
  }
  if(TERMINAL_UI.term)TERMINAL_UI.term.reset();
  // Keys not yet sent belonged to the old shell.
  _dropUnsentTerminalInput(TERMINAL_UI.sessionId||_terminalSessionId());
  try{await _startComposerTerminal(true);}
  catch(e){showToast(t('terminal_start_failed')+e.message,3200,'error');}
}

function clearComposerTerminal(){
  if(TERMINAL_UI.term)TERMINAL_UI.term.clear();
}

function _terminalBufferText(){
  const term=TERMINAL_UI.term;
  if(!term||!term.buffer)return '';
  const buffer=term.buffer.active;
  const lines=[];
  for(let i=0;i<buffer.length;i++){
    const line=buffer.getLine(i);
    if(line)lines.push(line.translateToString(true));
  }
  return lines.join('\n').trim();
}

async function copyComposerTerminalOutput(){
  try{
    const selection=TERMINAL_UI.term&&TERMINAL_UI.term.getSelection?TERMINAL_UI.term.getSelection():'';
    await navigator.clipboard.writeText(selection||_terminalBufferText());
    showToast(t('copied'));
  }catch(e){
    showToast(t('terminal_copy_failed')+e.message,2600,'error');
  }
}

async function submitComposerTerminalInput(ev){
  if(ev)ev.preventDefault();
}

function _scheduleTerminalResize(){
  clearTimeout(TERMINAL_UI.resizeTimer);
  TERMINAL_UI.resizeTimer=setTimeout(_resizeComposerTerminal,120);
}

async function _resizeComposerTerminal(){
  if(!TERMINAL_UI.open||TERMINAL_UI.collapsed)return;
  const sid=TERMINAL_UI.sessionId||_terminalSessionId();
  if(!sid)return;
  const dims=_terminalDimensions();
  try{
    await api('/api/terminal/resize',{method:'POST',body:JSON.stringify({
      session_id:sid,
      rows:dims.rows,
      cols:dims.cols,
    })});
  }catch(_){}
}

window.addEventListener('beforeunload',()=>{
  if(TERMINAL_UI.source)try{if(TERMINAL_UI.source&&TERMINAL_UI.source.readyState!==2)TERMINAL_UI.source.close();}catch(_){}
  if(TERMINAL_UI.sessionId){
    const url=new URL('api/terminal/close',document.baseURI||location.href).href;
    const body=JSON.stringify({session_id:TERMINAL_UI.sessionId});
    try{
      navigator.sendBeacon(url,new Blob([body],{type:'application/json'}));
    }catch(_){
      try{fetch(url,{method:'POST',credentials:'include',headers:{'Content-Type':'application/json'},body,keepalive:true});}catch(__){}
    }
  }
});

window.addEventListener('resize',()=>{
  if(!TERMINAL_UI.open)return;
  if(TERMINAL_UI.collapsed){
    _syncTerminalTranscriptSpace('collapsed');
    return;
  }
  _resetTerminalHeightForViewport();
});

if(window.MutationObserver){
  new MutationObserver(()=>syncComposerTerminalAppearance()).observe(document.documentElement,{
    attributes:true,
    attributeFilter:['class','data-skin','style'],
  });

  const terminalHead=document.head;
  if(terminalHead){
    const terminalHeadStylesheetLoadListener=(event)=>{
      const target=event && event.target;
      if(!target||typeof target.tagName!=='string'||target.tagName.toLowerCase()!=='link')return;
      const rel=typeof target.getAttribute==='function'
        ? target.getAttribute('rel')
        : target.rel;
      if(!String(rel||'').toLowerCase().split(/\s+/).includes('stylesheet'))return;
      syncComposerTerminalAppearance(true);
    };
    terminalHead.addEventListener('load',terminalHeadStylesheetLoadListener,true);
    new MutationObserver(()=>syncComposerTerminalAppearance(true)).observe(terminalHead,{
      attributes:true,
      attributeFilter:['href','media','disabled'],
      childList:true,
      subtree:true,
      characterData:true,
    });
  }
}
