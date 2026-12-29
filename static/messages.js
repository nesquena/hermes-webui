// _AGENT_COMMANDS_RUN_ON_WEBUI gates the send() intercept. The set holds
// both the canonical registry names AND the underscore alias forms so
// typing `/reload_mcp` (an alias) still matches when the agent metadata
// cache is empty and getAgentCommandMetadata() can't canonicalize the
// input. Canonical names also let the success path match metadata-loaded
// commands. Mirrors _WEBUI_DISPATCHABLE_AGENT_COMMANDS in commands.js for
// the backend-exec family (moa/sessions/resume/pet are WebUI-native and
// dispatched elsewhere in send()). The formerly dead underscore-alias
// map at the top of this file was removed; its alias membership now
// lives in the set below (#7675 follow-up #4).
const _AGENT_COMMANDS_RUN_ON_WEBUI = new Set([
  'reload-mcp','reload-skills','codex-runtime','credits',
  'reload_mcp','reload_skills','codex_runtime','credits'
]);
// Single switch for the steer-test heartbeat/processing lines: OFF in
// normal processing; ON only with ?steer_test=1 (Joe, 2026-12-23).
// The flag must NOT share the function's name: in a classic script the
// window property and the global binding are the same, so assigning a
// boolean here overwrites the function and every heartbeat exits at the
// typeof check (greptile: "Steer test mode stays off").
window._steerTestModeFlag = (() => {
  try { return new URLSearchParams(location.search).has('steer_test'); }
  catch (_) { return false; }
})();
function _steerTestMode() { return !!window._steerTestModeFlag; }
function _fallbackNonDispatchableAgentCommandCheck(_agentCmd){
  // Degraded-mode fallback used only when the real dispatchability helper
  // (_isWebuiDispatchableAgentCommand from commands.js) is absent. Mirrors the
  // former inline predicate: block anything that is neither a Plugin-category
  // command nor a member of the backend-exec dispatch set. The caller
  // guarantees _agentCmd is non-null, so the dereferences are safe (#7683).
  return _agentCmd.category!=='Plugin'
    && !_AGENT_COMMANDS_RUN_ON_WEBUI.has(String(_agentCmd.name||'').toLowerCase());
}

function _markSessionViewed(sid, messageCount) {
  if(typeof _setSessionViewedCount!=='function' || !sid) return;
  const next = Number.isFinite(messageCount) ? Number(messageCount) : 0;
  _setSessionViewedCount(sid, next);
}

function _apiUrl(path) {
  return new URL(path, document.baseURI || location.href).href;
}

// Module-scope dedupe ring buffer for bg_task_complete events. Shared between
// the in-turn STREAMS path (per-turn EventSource inside the chat-stream wirer)
// and the persistent session-scoped path (/api/session/stream), so the
// frontend never double-fires a toast or ack for the same (session_id,
// event_id) regardless of which channel delivered it first. (Option X)
//
// Keyed by `${session_id}|${event_id}` → expiry timestamp (ms since epoch).
// Bounded by a 60-second TTL plus a 256-entry soft cap with insertion-order
// eviction on overflow. Events without `event_id` are ignored by the caller
// (the server contract guarantees `event_id` on every completion emit).
const _BG_TASK_COMPLETE_TTL_MS = 60000;
const _BG_TASK_COMPLETE_CAP = 256;
const _bgTaskCompleteSeenIds = new Map();

// #7855 (round 5): the continuation ID is a per-invocation parameter of
// send(), NOT a shared module slot.
//
// Round 4 used one module-level string that the drain wrote and send() read.
// Any other send() that was mid-`await` (e.g. a genuine user turn waiting on
// its upload) read the value the drain had just published and posted it — so
// the wrong turn consumed the goal. A slot cannot express "this ID belongs to
// THIS send"; a parameter can. The drain passes it in, send() snapshots it
// synchronously before its first `await`, and it dies with the call frame.
function _normalizeGoalContinuationId(id){return String(id||'').trim();}

// #7855 (round 5): a continuation restored into the composer after a refresh
// is an IDENTIFIABLE DRAFT, not a global. The ID lives on the composer element
// together with the exact text it was restored for; it is handed to a send only
// while that text is still what is being sent, and is dropped the moment the
// user replaces or abandons it. A global slot could not express that condition,
// which is how a refreshed continuation used to end up on a user-authored turn.
function _takeRestoredDraftGoalContinuationId(text){
  try{
    const _msg=(typeof $==='function')?$('msg'):null;
    if(!_msg) return '';
    const _draftId=_normalizeGoalContinuationId(_msg.dataset&&_msg.dataset.goalContinuationId);
    const _draftText=String((_msg.dataset&&_msg.dataset.goalContinuationText)||'');
    // Always clear: the draft is one-shot, and an abandoned/replaced draft must
    // not leave a live token behind for a later unrelated send.
    if(_msg.dataset){delete _msg.dataset.goalContinuationId;delete _msg.dataset.goalContinuationText;}
    if(!_draftId) return '';
    // The user replaced the restored text → this is their message, not the
    // continuation. Fail closed: no token.
    if(!text||String(text).trim()!==_draftText) return '';
    return _draftId;
  }catch(_){ return ''; }
}

// #7855: the writer side of the restored-continuation draft. Module scope for
// the same reason the ID itself had to be: the restore path (static/sessions.js)
// and send() are sibling top-level scopes.
function _setRestoredGoalContinuationDraft(id,text){
  try{
    const _msg=(typeof $==='function')?$('msg'):null;
    if(!_msg||!_msg.dataset) return;
    const _id=_normalizeGoalContinuationId(id);
    if(!_id){ delete _msg.dataset.goalContinuationId; delete _msg.dataset.goalContinuationText; return; }
    _msg.dataset.goalContinuationId=_id;
    _msg.dataset.goalContinuationText=String(text||'').trim();
  }catch(_){ }
}
function _clearRestoredGoalContinuationDraft(){
  try{
    const _msg=(typeof $==='function')?$('msg'):null;
    if(!_msg||!_msg.dataset) return;
    delete _msg.dataset.goalContinuationId;
    delete _msg.dataset.goalContinuationText;
  }catch(_){ }
}
// #7855 CORE (round 7): the NON-CONSUMING read of the same binding. The
// session-switch save needs to persist the departing session's continuation
// token, but consuming it here would disarm the one-shot marker before the
// user's resend could claim it. Returns {id, text} or null, and never mutates
// the dataset — callers compare text themselves and decide what to persist.
function _peekRestoredGoalContinuationDraft(){
  try{
    const _msg=(typeof $==='function')?$('msg'):null;
    if(!_msg||!_msg.dataset) return null;
    const _draftId=_normalizeGoalContinuationId(_msg.dataset.goalContinuationId);
    if(!_draftId) return null;
    return {
      id:_draftId,
      text:String(_msg.dataset.goalContinuationText||'').trim(),
    };
  }catch(_){ return null; }
}

function _bgTaskCompleteRingBufferAdd(sid, evt_id) {
  // Missing key → treat as "seen/skip" (return true). The sole caller already
  // guards with `if (!evt_id) return;` before invoking this, so this branch is
  // defensive: returning true (skip) rather than false (proceed) means a
  // future call site that forgets that guard drops the un-keyable event
  // instead of processing a completion with no dedupe key.
  if (!sid || !evt_id) return true;
  const key = sid + '|' + evt_id;
  const now = Date.now();
  // Lazy purge: walk insertion-order; drop any entry whose expiry has passed.
  // Map iteration is insertion-order so this also surfaces the oldest entries
  // first when we need to evict for the soft cap below.
  for (const [k, exp] of _bgTaskCompleteSeenIds) {
    if (exp <= now) {
      _bgTaskCompleteSeenIds.delete(k);
    }
  }
  if (_bgTaskCompleteSeenIds.has(key)) return true;  // duplicate
  _bgTaskCompleteSeenIds.set(key, now + _BG_TASK_COMPLETE_TTL_MS);
  // Soft cap: insertion-order eviction.
  while (_bgTaskCompleteSeenIds.size > _BG_TASK_COMPLETE_CAP) {
    const firstKey = _bgTaskCompleteSeenIds.keys().next().value;
    if (firstKey === undefined) break;
    _bgTaskCompleteSeenIds.delete(firstKey);
  }
  return false;
}

function _isDocumentVisibleAndFocused() {
  if(typeof document!=='undefined' && document.visibilityState && document.visibilityState!=='visible') return false;
  if(typeof document!=='undefined' && typeof document.hasFocus==='function' && !document.hasFocus()) return false;
  return true;
}

let _desktopBackgroundedForNotifications=false;
// Desktop shells can background a visible document; keep that signal notification-only.
if(typeof window!=='undefined'){
  window.__hermesSetBackgrounded=(value)=>{
    _desktopBackgroundedForNotifications=!!value;
    if(_desktopBackgroundedForNotifications){
      for(const k in _STREAM_NOTIFICATION_BACKGROUND){
        const e=_STREAM_NOTIFICATION_BACKGROUND[k];
        if(e) e.wasBackgrounded=true;
      }
    }
  };
}
function _isBackgroundedForBrowserNotification(){
  return !!(typeof document!=='undefined'&&document.hidden)||_desktopBackgroundedForNotifications;
}

function _isSessionCurrentPane(sid) {
  if(!sid || !S.session || S.session.session_id!==sid) return false;
  // During session switching, S.session still points at the previous row until
  // the next metadata request resolves. Do not let a just-finished old stream
  // update the chat pane while the user is moving to another session.
  if(typeof _loadingSessionId!=='undefined' && _loadingSessionId && _loadingSessionId!==sid) return false;
  return true;
}

function _isSessionActivelyViewed(sid) {
  if(!_isSessionCurrentPane(sid)) return false;
  if(!_isDocumentVisibleAndFocused()) return false;
  return true;
}

function _markActiveSessionViewedOnReturn() {
  if(!_isDocumentVisibleAndFocused() || !S.session || !S.session.session_id) return;
  _markSessionViewed(S.session.session_id, S.session.message_count || (S.messages&&S.messages.length) || 0);
  if(typeof _clearSessionCompletionUnread==='function') _clearSessionCompletionUnread(S.session.session_id);
  if(typeof _repaintSidebarForBackgroundChurn==='function') _repaintSidebarForBackgroundChurn();
  else if(typeof renderSessionListFromCache==='function') renderSessionListFromCache();
}

function _chatPayloadModel(){
  return S.session&&S.session.model||($('modelSelect')&&$('modelSelect').value)||'';
}

function _chatPayloadModelProvider(model){
  if(typeof _modelProviderForSend==='function') return _modelProviderForSend(model);
  if(S.session&&S.session.model_provider) return S.session.model_provider||null;
  return null;
}

function _chatPayloadModelState(){
  // Source-compat invariant: the starting precedence is still
  // model:S.session.model||$('modelSelect').value and
  // model_provider:S.session.model_provider||null. The helper only fills a
  // missing provider when it belongs to the same outgoing model.
  const model=_chatPayloadModel();
  return {model,model_provider:_chatPayloadModelProvider(model)};
}

function _deferStreamErrorIfOffline(){
  if(typeof isOfflineBannerVisible==='function' && isOfflineBannerVisible()){
    setComposerStatus(t('offline_stream_waiting'));
    return true;
  }
  if(typeof showOfflineBanner==='function' && navigator.onLine===false){
    showOfflineBanner('browser');
    setComposerStatus(t('offline_stream_waiting'));
    return true;
  }
  return false;
}

document.addEventListener('visibilitychange', _markActiveSessionViewedOnReturn);
window.addEventListener('focus', _markActiveSessionViewedOnReturn);

// Delegated click handler for the interim-progress-note collapse toggle (#2403).
// Delegation (not a per-element listener) is required because the live turn's
// DOM is snapshotted/restored via outerHTML/innerHTML on session switch
// (snapshotLiveTurnHtmlForSession / restoreLiveTurnHtmlForSession in ui.js),
// which strips element listeners. A document-level handler survives the
// restore so a restored toggle stays interactive and collapsed notes never
// become permanently unreachable. State lives in the DOM (presence of
// .interim-collapsed + data-threshold on the toggle), so the handler is
// stateless and works on freshly-created and restored toggles alike.
function _interimCollapseDelegatedClick(e){
  const toggle=e.target&&e.target.closest?e.target.closest('.interim-collapse-toggle'):null;
  if(!toggle) return;
  const blocks=toggle.parentElement;
  if(!blocks) return;
  const threshold=parseInt(toggle.dataset.threshold,10)||3;
  const hidden=blocks.querySelectorAll('.interim-collapsed');
  if(hidden.length){
    hidden.forEach(el=>el.classList.remove('interim-collapsed'));
    toggle.dataset.expanded='1';
    toggle.textContent='Collapse';
  } else {
    const all=Array.from(blocks.querySelectorAll('[data-interim="1"]'));
    const rehide=all.slice(0,all.length-threshold);
    rehide.forEach(el=>el.classList.add('interim-collapsed'));
    toggle.dataset.expanded='';
    toggle.textContent='Show '+rehide.length+' earlier update'+(rehide.length===1?'':'s');
  }
}
document.addEventListener('click', _interimCollapseDelegatedClick);

// TTS: pause speech synthesis when user focuses the composer (#499)
const _msgEl=document.getElementById('msg');
if(_msgEl) _msgEl.addEventListener('focus', ()=>{ if('speechSynthesis' in window && speechSynthesis.speaking) speechSynthesis.pause(); });
if(_msgEl) _msgEl.addEventListener('blur', ()=>{ if('speechSynthesis' in window && speechSynthesis.paused) speechSynthesis.resume(); });

let _selectedTextReplyBtn=null;
let _selectedTextRefineBtn=null;
let _selectedTextReplyGroup=null;
let _selectedTextReplyText='';
let _pendingSelections=[];  // [{id, name, text}] — named context blocks
let _selectionIdCounter=0;
// #4380: expose a pending-selection predicate so the composer's primary-action
// content check (_composerHasContent in ui.js) treats selection-only replies as
// sendable content even though they no longer live in the textarea.
if(typeof window!=='undefined'){
  window._hasPendingSelections=function(){return _pendingSelections.length>0;};
}
let _selectedTextReplyRaf=0;
const _persistentStateToastSeen=new Set();
const _thinkPairs=[
  {open:'<think>',close:'</think>'},
  {open:'<|channel>thought\n',close:'<channel|>'},
  {open:'<|turn|>thinking\n',close:'<turn|>'}
];

function _thinkingFenceMarkerAt(text, index){
  // A fenced code block opener may be indented up to 3 spaces in Markdown
  // (4+ spaces is an indented code block, handled separately). Only treat the
  // marker as a fence when it sits at a line start after optional 1-3 spaces.
  if(index>0&&text[index-1]!=='\n'){
    let back=index-1, spaces=0;
    while(back>=0&&text[back]===' '&&spaces<3){back--;spaces++;}
    if(!(back<0||text[back]==='\n')) return '';
  }
  if(text.startsWith('```',index)) return '```';
  if(text.startsWith('~~~',index)) return '~~~';
  return '';
}

function _nextThinkingOpener(text, start){
  // Index of the earliest complete thinking opener at/after `start`, or -1.
  // Cheap indexOf per opener — lets the scanner bulk-skip plain trailing content
  // instead of walking it char-by-char (#3633 Codex per-token perf catch).
  let best=-1;
  for(const p of _thinkPairs){
    const i=text.indexOf(p.open,start);
    if(i!==-1&&(best===-1||i<best)) best=i;
  }
  return best;
}

function _textTailIsPartialOpener(text){
  // True when the END of text is a non-empty proper prefix of some opener
  // (e.g. "<thi" for "<think>"). Decides whether a streaming tail might be a
  // forming block worth code-aware handling.
  for(const p of _thinkPairs){
    const m=Math.min(p.open.length-1,text.length);
    for(let n=m;n>0;n--){ if(p.open.startsWith(text.slice(text.length-n))) return true; }
  }
  return false;
}

function _lineIsIndentedCode(text, lineStart){
  // True when the line beginning at lineStart is a markdown indented code block
  // line (>=4 leading spaces or a leading tab, and not blank). lineStart must be
  // the first char of the line. Only inspects the line's leading chars, not the
  // whole document (the per-character variant was O(n^2) on long no-newline
  // content — #3633 Codex perf catch).
  if(lineStart>=text.length) return false;
  if(text[lineStart]==='\t'||text.startsWith('    ',lineStart)){
    let nl=text.indexOf('\n',lineStart);
    if(nl===-1) nl=text.length;
    return text.slice(lineStart,nl).trim()!=='';
  }
  return false;
}

function _mergeInlineThinkingReasoning(existingReasoning, extractedParts){
  let out=String(existingReasoning||'').trim();
  (Array.isArray(extractedParts)?extractedParts:[]).forEach(function(part){
    const item=String(part||'').trim();
    if(!item) return;
    if(!out){out=item;return;}
    if(out===item||out.split('\n\n').some(function(existing){return existing.trim()===item;})) return;
    out += '\n\n' + item;
  });
  return out;
}

function _extractInlineThinkingFromContent(rawContent, existingReasoning, options){
  // Code-aware extraction (must mirror api/streaming.py
  // _extract_inline_thinking_from_content): thinking tags inside a triple-fence,
  // an inline single-backtick code span, or an indented code block are LEFT
  // VISIBLE. options.streaming gates partial/unclosed handling — only during a
  // live stream does an unmatched open tag mean "still thinking"; on the
  // reload/render path an unclosed tag stays visible content (#3633 Codex catch).
  const streaming=!!(options&&options.streaming);
  const text=String(rawContent||'');
  if(!text){
    const reasoning=String(existingReasoning||'').trim();
    return {reasoning,content:text,thinkingText:reasoning,displayText:text,inThinking:false};
  }
  // Fast path (#3633 Codex perf catch — _parseStreamState / syncInflightAssistantMessage
  // call this on the FULL accumulator on every streamed token, so the common no-tag
  // case must not do the O(length) char walk per call). If no complete opener is
  // present AND — when streaming — the tail is not a prefix of an opener, there is
  // nothing to extract: return the text unchanged (two cheap substring scans).
  if(!_thinkPairs.some(p=>text.indexOf(p.open)!==-1)){
    let tailIsPartialOpener=false;
    if(streaming){
      for(const p of _thinkPairs){
        const maxPrefix=Math.min(p.open.length-1,text.length);
        for(let n=maxPrefix;n>0;n--){
          if(p.open.startsWith(text.slice(text.length-n))){tailIsPartialOpener=true;break;}
        }
        if(tailIsPartialOpener) break;
      }
    }
    if(!tailIsPartialOpener){
      const reasoning=String(existingReasoning||'').trim();
      return {reasoning,content:text,thinkingText:reasoning,displayText:text,inThinking:false};
    }
  }
  const visible=[];
  const extracted=[];
  let cursor=0;
  let index=0;
  let fence='';
  let inBacktick=false;
  let inThinking=false;
  // Incremental O(1)-per-iteration line state + seen-nonspace flag (the previous
  // per-character line scan + slice(0,index).trim() were O(n^2) on long
  // no-newline content — #3633 Codex perf catch).
  let lineIsIndentedCode=_lineIsIndentedCode(text,0);
  let seenNonspace=false;
  // Only lstrip the final content when a LEADING thinking block/prefix was
  // removed — a reply that legitimately starts with indented code / whitespace
  // and has no leading thinking wrapper keeps its leading whitespace (#3633
  // Codex catch).
  let leadingRemoved=false;
  // Index of the next complete opener at/after `index` — lets the scanner bulk-skip
  // plain trailing content instead of walking it char-by-char every streamed token
  // (#3633 Codex per-token perf catch).
  let nextOpener=_nextThinkingOpener(text,0);
  while(index<text.length){
    if(nextOpener===-1||index>nextOpener) nextOpener=_nextThinkingOpener(text,index);
    if(nextOpener===-1){
      // No further COMPLETE opener ahead — remaining tail is plain and is
      // appended in one slice, EXCEPT during streaming when the tail is a prefix
      // of an opener ("...<thi"): it may be a forming block and must be
      // suppressed, but ONLY if outside code context (a partial opener inside
      // inline-backtick / fenced / indented code stays visible — master parity).
      // Code state needs the char walk, so fall through in that case (bounded —
      // a partial tail is a transient single token) instead of bulk-skipping.
      if(streaming&&_textTailIsPartialOpener(text)){
        // fall through to the code-aware char walk for the tail
      } else {
        break;
      }
    }
    const ch=text[index];
    if(index>0&&text[index-1]==='\n') lineIsIndentedCode=_lineIsIndentedCode(text,index);
    const marker=_thinkingFenceMarkerAt(text,index);
    if(marker) fence=(fence===marker)?'':(fence||marker);
    if(!fence&&!marker&&ch==='`') inBacktick=!inBacktick;
    const inCode=!!fence||inBacktick||lineIsIndentedCode;
    if(!inCode){
      let pair=null;
      for(const candidate of _thinkPairs){
        if(text.startsWith(candidate.open,index)){pair=candidate;break;}
      }
      if(pair){
        const closeIndex=text.indexOf(pair.close,index+pair.open.length);
        if(closeIndex===-1){
          // Unclosed open tag. A LEADING unclosed block (nothing visible before
          // it) is a genuine thinking trace cut off mid-thought → reasoning
          // (master #3455 leading-only intent + live "still thinking"). An
          // unclosed tag AFTER visible content on the reload/render path is
          // almost always a literal typed tag — leave it (and following prose)
          // visible so nothing is silently truncated (#3633 Codex catch).
          const leading=!seenNonspace;
          if(!streaming&&!leading) break;
          if(leading) leadingRemoved=true;
          visible.push(text.slice(cursor,index));
          const partial=text.slice(index+pair.open.length);
          if(partial) extracted.push(partial);
          inThinking=true;
          cursor=text.length;
          index=text.length;
          break;
        }
        visible.push(text.slice(cursor,index));
        extracted.push(text.slice(index+pair.open.length,closeIndex));
        if(!seenNonspace) leadingRemoved=true;
        seenNonspace=true;
        index=closeIndex+pair.close.length;
        cursor=index;
        continue;
      }
      if(streaming){
        let matchedPartial=false;
        for(const candidate of _thinkPairs){
          const rest=text.slice(index);
          if(rest.length<candidate.open.length&&candidate.open.startsWith(rest)){
            if(!seenNonspace) leadingRemoved=true;
            visible.push(text.slice(cursor,index));
            inThinking=true;
            cursor=text.length;
            index=text.length;
            matchedPartial=true;
            break;
          }
        }
        if(matchedPartial||index>=text.length) break;
      }
    }
    if(ch.trim()!=='') seenNonspace=true;
    index++;
  }
  if(cursor<text.length) visible.push(text.slice(cursor));
  const content=leadingRemoved?visible.join('').replace(/^\s+/,''):visible.join('');
  const reasoning=_mergeInlineThinkingReasoning(existingReasoning,extracted);
  return {reasoning,content,thinkingText:reasoning,displayText:content,inThinking};
}

if(typeof window!=='undefined'){
  window._extractInlineThinkingFromContentForRender=function(rawContent, existingReasoning){
    return _extractInlineThinkingFromContent(rawContent, existingReasoning, {streaming:false});
  };
}

function enhanceMarkdownTables(root){
  if(!root||!root.querySelectorAll) return;
  const scope=root;
  const tables=scope.querySelectorAll('.msg-body table:not([data-markdown-table-enhanced])');
  const sortLabel=typeof t==='function'?t('markdown_table_sort_column'):'Sort column';
  const filterLabel=typeof t==='function'?t('markdown_table_filter'):'Filter table';
  tables.forEach((table)=>{
    if(table.closest('.csv-table-wrap')) return;
    const headRows=table.tHead?Array.from(table.tHead.rows):[];
    const body=table.tBodies&&table.tBodies.length?table.tBodies[0]:table;
    const bodyRows=Array.from(body.rows||[]).filter((row)=>row.parentElement===body);
    const headerRow=headRows[0]||table.querySelector('tr');
    if(!headerRow||!bodyRows.length) return;
    table.setAttribute('data-markdown-table-enhanced','1');
    bodyRows.forEach((row,idx)=>{ row.dataset.markdownTableOriginalIndex=String(idx); });

    if(bodyRows.length>=4&&table.parentElement){
      const filter=document.createElement('input');
      filter.type='search';
      filter.className='markdown-table-filter';
      filter.placeholder=filterLabel;
      filter.setAttribute('aria-label',filterLabel);
      filter.autocomplete='off';
      filter.spellcheck=false;
      filter.addEventListener('input',()=>{
        const query=_markdownTableText(filter.value).toLowerCase();
        bodyRows.forEach((row)=>{
          row.hidden=!!query&&!_markdownTableText(row.textContent).toLowerCase().includes(query);
        });
      });
      table.parentElement.insertBefore(filter,table);
    }

    Array.from(headerRow.cells||[]).forEach((cell,colIdx)=>{
      const button=document.createElement('button');
      button.type='button';
      button.className='markdown-table-sort';
      const columnName=_markdownTableText(cell.textContent)||String(colIdx+1);
      const columnSortLabel=`${sortLabel}: ${columnName}`;
      button.setAttribute('aria-label',columnSortLabel);
      button.title=columnSortLabel;
      cell.setAttribute('aria-sort','none');
      const label=document.createElement('span');
      label.className='markdown-table-sort-label';
      while(cell.firstChild) label.appendChild(cell.firstChild);
      const indicator=document.createElement('span');
      indicator.className='markdown-table-sort-indicator';
      indicator.setAttribute('aria-hidden','true');
      button.appendChild(label);
      button.appendChild(indicator);
      button.addEventListener('click',()=>{
        const nextDir=table.dataset.markdownTableSortCol===String(colIdx)&&table.dataset.markdownTableSortDir==='asc'?'desc':'asc';
        table.dataset.markdownTableSortCol=String(colIdx);
        table.dataset.markdownTableSortDir=nextDir;
        Array.from(headerRow.cells||[]).forEach((other)=>{
          other.setAttribute('aria-sort','none');
        });
        cell.setAttribute('aria-sort',nextDir==='asc'?'ascending':'descending');
        const rows=Array.from(body.rows||[]).filter((row)=>row.parentElement===body);
        rows.sort((a,b)=>{
          const av=_markdownTableCellText(a.cells[colIdx]);
          const bv=_markdownTableCellText(b.cells[colIdx]);
          const cmp=av.localeCompare(bv,undefined,{numeric:true,sensitivity:'base'});
          if(cmp!==0) return nextDir==='asc'?cmp:-cmp;
          const ai=Number(a.dataset.markdownTableOriginalIndex||0);
          const bi=Number(b.dataset.markdownTableOriginalIndex||0);
          return ai-bi;
        });
        rows.forEach((row)=>body.appendChild(row));
      });
      cell.appendChild(button);
    });
  });
}

function _sanitizeMarkdownTableCellText(cell){
  if(!cell) return '';
  const sortButton=cell.querySelector?cell.querySelector('.markdown-table-sort'):null;
  if(sortButton){
    const sortLabel=sortButton.querySelector?sortButton.querySelector('.markdown-table-sort-label'):null;
    if(sortLabel) return _markdownTableCellText(sortLabel);
    return _markdownTableCellText(sortButton);
  }
  return _markdownTableCellText(cell);
}

function _markdownTableCopyHtmlEscape(value){
  return String(value||'')
    .replace(/&/g,'&amp;')
    .replace(/</g,'&lt;')
    .replace(/>/g,'&gt;');
}

function _markdownTableCopyPayloadForTable(table){
  if(!table||!table.rows) return null;
  const rows=Array.from(table.rows||[]);
  if(!rows.length) return null;
  let headerRowCount=0;
  while(headerRowCount<rows.length){
    const cells=Array.from(rows[headerRowCount].cells||[]);
    if(!cells.length||!cells.every((cell)=>cell&&cell.tagName==='TH')) break;
    headerRowCount++;
  }

  const renderRows=(rowSet)=>rowSet.map((row)=>{
    const cellTag=(cell)=>String(cell&&cell.tagName?cell.tagName.toLowerCase():'td');
    const cells=Array.from(row.cells||[])
      .filter((cell)=>cell&&cell.nodeType===1)
      .map((cell)=>{
        const tag=cellTag(cell);
        const text=_sanitizeMarkdownTableCellText(cell);
        return `<${tag}>${_markdownTableCopyHtmlEscape(text)}</${tag}>`;
      })
      .join('');
    return `<tr>${cells}</tr>`;
  }).join('');
  const headerRows=headerRowCount?renderRows(rows.slice(0, headerRowCount)):'';
  const bodyRows=renderRows(rows.slice(headerRowCount));
  const tableSections=[
    headerRows?`<thead>${headerRows}</thead>`:'',
    bodyRows?`<tbody>${bodyRows}</tbody>`:'',
  ].join('');

  const plainRows=rows.map((row)=>{
    return Array.from(row.cells||[])
      .map(_sanitizeMarkdownTableCellText)
      .join('\t');
  }).join('\n');

  return {html:`<table>${tableSections}</table>`, plain:plainRows};
}

function _findEnhancedMarkdownTable(node){
  let current=node&&node.nodeType===3?node.parentElement:node;
  while(current){
    if(current.matches&&current.matches('table[data-markdown-table-enhanced]')) return current;
    current=current.parentElement||current.parentNode;
  }
  return null;
}

function _findMarkdownTableCell(node){
  let current=node&&node.nodeType===3?node.parentElement:node;
  while(current){
    if(current.matches&&current.matches('th,td')) return current;
    current=current.parentElement||current.parentNode;
  }
  return null;
}

function _markdownTableNodeChildren(node){
  if(!node) return [];
  if(node.childNodes&&typeof node.childNodes.length==='number') return Array.from(node.childNodes);
  if(node.children&&typeof node.children.length==='number') return Array.from(node.children);
  return [];
}

function _markdownTableNodeBoundaryLength(node){
  if(!node) return 0;
  if(node.nodeType===3) return String(node.textContent||'').length;
  return _markdownTableNodeChildren(node).length;
}

function _markdownTableBoundaryWithinCell(container, offset, cell, edge){
  if(!container||!cell||typeof offset!=='number') return false;
  const atStart=edge==='start';
  let current=container;
  let currentOffset=offset;
  while(current){
    const boundaryLength=_markdownTableNodeBoundaryLength(current);
    if(atStart){
      if(currentOffset!==0) return false;
    }else if(currentOffset!==boundaryLength){
      return false;
    }
    if(current===cell) return true;
    const parent=current.parentElement||current.parentNode;
    if(!parent) return false;
    const siblings=_markdownTableNodeChildren(parent);
    const index=siblings.indexOf(current);
    if(index===-1) return false;
    currentOffset=atStart?index:index+1;
    current=parent;
  }
  return false;
}

function _markdownTableEdgeCell(table, edge){
  const rows=Array.from(table&&table.rows||[]);
  if(!rows.length) return null;
  const row=edge==='start'?rows[0]:rows[rows.length-1];
  const cells=Array.from(row&&row.cells||[]);
  if(!cells.length) return null;
  return edge==='start'?cells[0]:cells[cells.length-1];
}

function _isFullEnhancedMarkdownTableSelection(range, table){
  if(!range||!table) return false;
  const firstCell=_markdownTableEdgeCell(table,'start');
  const lastCell=_markdownTableEdgeCell(table,'end');
  if(!firstCell||!lastCell) return false;
  const startCell=_findMarkdownTableCell(range.startContainer);
  const endCell=_findMarkdownTableCell(range.endContainer);
  if(startCell!==firstCell||endCell!==lastCell) return false;
  return _markdownTableBoundaryWithinCell(range.startContainer, range.startOffset, firstCell, 'start')
    && _markdownTableBoundaryWithinCell(range.endContainer, range.endOffset, lastCell, 'end');
}

function _findEnhancedMarkdownTableFromRange(range){
  if(!range) return null;
  const found=_findEnhancedMarkdownTable(range.startContainer)
    || _findEnhancedMarkdownTable(range.endContainer)
    || _findEnhancedMarkdownTable(range.commonAncestorContainer);
  if(found) return found;
  const container=range.commonAncestorContainer&&range.commonAncestorContainer.nodeType===3
    ? range.commonAncestorContainer.parentElement
    : range.commonAncestorContainer;
  if(!container||!container.querySelectorAll||typeof range.intersectsNode!=='function') return null;
  for(const table of container.querySelectorAll('table[data-markdown-table-enhanced]')){
    try{
      if(range.intersectsNode(table)) return table;
    }catch(_){}
  }
  return null;
}

function _handleMarkdownTableCopy(event){
  if(!event) return;
  if(!window.getSelection)return;
  const selection=window.getSelection();
  if(!selection||selection.isCollapsed||!selection.rangeCount) return;
  const range=selection.getRangeAt(0);
  if(!range) return;
  const startCell=_findMarkdownTableCell(range.startContainer);
  const endCell=_findMarkdownTableCell(range.endContainer);
  if(startCell&&endCell&&startCell===endCell) return;
  const table=_findEnhancedMarkdownTableFromRange(range);
  if(!table||!table.matches||!table.matches('table[data-markdown-table-enhanced]')) return;
  if(!_isFullEnhancedMarkdownTableSelection(range, table)) return;
  const payload=_markdownTableCopyPayloadForTable(table);
  if(!payload) return;
  const clipboardData=event.clipboardData||event.originalEvent&&event.originalEvent.clipboardData;
  if(!clipboardData||typeof clipboardData.setData!=='function') return;
  if(typeof event.preventDefault==='function') event.preventDefault();
  clipboardData.setData('text/html', payload.html);
  clipboardData.setData('text/plain', payload.plain);
}

function _wireMarkdownTableCopyHandler(root){
  if(!root||!root.addEventListener||root.__markdownTableCopyHandlerInstalled) return;
  root.addEventListener('copy', _handleMarkdownTableCopy);
  root.__markdownTableCopyHandlerInstalled=true;
}

function _markdownTableText(value){
  return String(value||'').replace(/\s+/g,' ').trim();
}

function _markdownTableCellText(cell){
  return _markdownTableText(cell?cell.textContent:'');
}

window.enhanceMarkdownTables=enhanceMarkdownTables;

(function _wireMarkdownTableEnhancer(){
  if(typeof window==='undefined'||typeof window.renderMessages!=='function'||window.renderMessages._markdownTablesEnhanced) return;
  const baseRenderMessages=window.renderMessages;
  window.renderMessages=function(...args){
    const result=baseRenderMessages.apply(this,args);
    const inner=typeof $==='function'?$('msgInner'):document.getElementById('msgInner');
    enhanceMarkdownTables(inner);
    _wireMarkdownTableCopyHandler(inner);
    return result;
  };
  window.renderMessages._markdownTablesEnhanced=true;
})();

function _persistentToastText(value){
  if(value===null||value===undefined)return '';
  if(typeof value==='string')return value;
  try{return JSON.stringify(value);}catch(_){return String(value||'');}
}

function _persistentToastToolName(tool){
  return String(tool&&tool.name||'').trim();
}

function _persistentToastArgs(tool){
  const args=tool&&tool.args;
  return args&&typeof args==='object'?args:{};
}

function _persistentToastPreview(tool){
  return [
    _persistentToastText(tool&&tool.preview),
    _persistentToastText(tool&&tool.snippet),
  ].filter(Boolean).join('\n');
}

function _persistentToastHasWriteIntent(name, text){
  const nameWords=String(name||'').replace(/_/g,' ');
  const haystack=`${nameWords}\n${text}`.toLowerCase();
  if(/\b(read|list|view|search|lookup|get|fetch|load|usage|toggle|delete|remove)\b/.test(nameWords))return false;
  if(/\b(no|not|nothing)\s+(?:was\s+)?(?:saved|updated|created|written|stored|changed)\b/.test(haystack))return false;
  if(/\b(?:unchanged|skipped|dry[- ]run|failed|error)\b/.test(haystack))return false;
  return /\b(save|saved|write|wrote|written|update|updated|create|created|store|stored|persist|persisted|remember|remembered)\b/.test(haystack);
}

function _persistentToastSkillName(tool){
  const args=_persistentToastArgs(tool);
  const raw=args.name||args.skill_name||args.skill||args.title||'';
  const direct=String(raw||'').trim();
  if(direct)return direct;
  const text=_persistentToastPreview(tool);
  const match=text.match(/\bskill(?:\s+updated|\s+created|\s+saved)?\s*[:=]\s*["'`]?([A-Za-z0-9_.-]{2,80})/i);
  return match?match[1]:'';
}

function _maybeNotifyPersistentStateSaved(tool){
  if(!tool||tool.is_error||typeof showToast!=='function')return;
  const name=_persistentToastToolName(tool);
  if(!name)return;
  const nameKey=name.toLowerCase().replace(/[^a-z0-9]+/g,'_');
  const preview=_persistentToastPreview(tool);
  const argsText=_persistentToastText(_persistentToastArgs(tool));
  const text=`${preview}\n${argsText}`;
  if(!_persistentToastHasWriteIntent(nameKey, text))return;

  const nameWords=nameKey.replace(/_/g,' ');
  const isSkill=/\bskills?\b/.test(nameWords);
  const isMemory=/\b(memory|memories|remember|profile)\b/.test(nameWords);
  if(!isSkill&&!isMemory)return;
  const skillName=isSkill?_persistentToastSkillName(tool):'';
  if(isSkill&&!skillName)return;
  _showPersistentStateToast(isSkill?'skill':'memory', skillName, {
    created: isSkill&&/\b(create|created|new)\b/.test(`${nameKey}\n${preview}`.toLowerCase()),
  });
}

function _showPersistentStateToast(kind, name, options){
  if(typeof showToast!=='function')return;
  const normalizedKind=String(kind||'').toLowerCase();
  if(normalizedKind!=='skill'&&normalizedKind!=='memory')return;
  const itemName=String(name||'').trim();
  const dedupeKey=[
    S&&S.session&&S.session.session_id||'',
    normalizedKind,
    itemName||'memory',
  ].join(':');
  if(_persistentStateToastSeen.has(dedupeKey))return;
  _persistentStateToastSeen.add(dedupeKey);
  if(_persistentStateToastSeen.size>200){
    const first=_persistentStateToastSeen.values().next().value;
    _persistentStateToastSeen.delete(first);
  }

  if(normalizedKind==='skill'){
    const base=options&&options.created?t('skill_created'):t('skill_updated');
    showToast(itemName?`${base}: ${itemName}`:base,4200,'success');
    return;
  }
  showToast(t('memory_saved'),3600,'success');
}

function _selectedTextReplyT(key, fallback){
  try{
    const val=(typeof t==='function')?t(key):'';
    return val&&val!==key?val:fallback;
  }catch(_err){
    return fallback;
  }
}

function _selectedTextReplyRoot(){
  if(typeof $==='function') return $('messages')||$('msgInner');
  return document.getElementById('messages')||document.getElementById('msgInner');
}

function _selectedTextReplyNodeInChat(node, root){
  if(!node||!root)return false;
  const el=node.nodeType===Node.ELEMENT_NODE?node:node.parentElement;
  return !!(el&&root.contains(el));
}

function _selectedTextReplySelection(){
  if(!window.getSelection)return null;
  const selection=window.getSelection();
  if(!selection||selection.isCollapsed||!selection.rangeCount)return null;
  const root=_selectedTextReplyRoot();
  if(!root)return null;
  const range=selection.getRangeAt(0);
  if(!_selectedTextReplyNodeInChat(range.startContainer, root)||!_selectedTextReplyNodeInChat(range.endContainer, root))return null;
  const text=selection.toString().replace(/\u00a0/g,' ').trim();
  if(!text)return null;
  const rect=range.getBoundingClientRect();
  if(!rect||(!rect.width&&!rect.height))return null;
  return {text, rect};
}

function _formatSelectedTextReplyQuote(text, includeMarker=true){
  const normalized=String(text||'').replace(/\r\n?/g,'\n').replace(/\n{3,}/g,'\n\n').trim();
  if(!normalized)return '';
  const quote=normalized.split('\n').map(line=>`> ${line}`).join('\n');
  return includeMarker?`<!-- hermes-selected-context -->\n${quote}`:quote;
}

function _appendComposerText(text){
  const composer=(typeof $==='function'&&$('msg'))||document.getElementById('msg');
  if(!composer||!text)return;
  const current=String(composer.value||'');
  composer.value=current.trim()?`${current.replace(/\s+$/,'')}\n\n${text}`:String(text);
  composer.focus();
  try{composer.setSelectionRange(composer.value.length, composer.value.length);}catch(_e){}
  composer.dispatchEvent(new Event('input',{bubbles:true}));
  if(typeof autoResize==='function') autoResize();
}

function insertSavedPromptIntoComposer(text){
  if(!text)return;
  _appendComposerText(`${text}\n\n`);
}

function _seedSelectedTextRefineDraft(text){
  const quote=_formatSelectedTextReplyQuote(text, false);
  const instruction=_selectedTextReplyT('selected_text_refine_instruction','Refine instruction:');
  if(!quote||!instruction)return;
  _appendComposerText(`${quote}\n\n${instruction} `);
}

function _consumeSelectedTextReplySelection(){
  const info=_selectedTextReplySelection();
  if(!info){
    _hideSelectedTextReplyButton();
    return '';
  }
  const text=info.text;
  _hideSelectedTextReplyButton();
  const selection=window.getSelection&&window.getSelection();
  if(selection&&selection.removeAllRanges)selection.removeAllRanges();
  return text;
}

let _savedPromptsCache=null;

async function _loadSavedPrompts(){
  try{
    const data=await api('/api/prompts');
    _savedPromptsCache=Array.isArray(data&&data.prompts)?data.prompts:[];
  }catch(_e){_savedPromptsCache=[];}
  return _savedPromptsCache;
}

async function toggleSavedPromptsPopup(){
  const popup=(typeof $==='function'&&$('savedPromptsPopup'))||document.getElementById('savedPromptsPopup');
  const btn=(typeof $==='function'&&$('btnSavedPrompts'))||document.getElementById('btnSavedPrompts');
  if(!popup)return;
  if(popup.style.display!=='none'){
    popup.style.display='none';
    if(btn)btn.setAttribute('aria-expanded','false');
    return;
  }
  popup.innerHTML='<div class="saved-prompts-loading">Loading…</div>';
  popup.style.display='flex';
  if(btn)btn.setAttribute('aria-expanded','true');
  const prompts=await _loadSavedPrompts();
  popup.innerHTML='';
  if(!prompts.length){
    const empty=document.createElement('div');
    empty.className='saved-prompts-empty';
    empty.textContent=(typeof t==='function'&&t('saved_prompts_empty'))||'No saved prompts yet.';
    popup.appendChild(empty);
  }else{
    for(const p of prompts){
      const row=document.createElement('div');
      row.className='saved-prompt-row';
      row.setAttribute('role','menuitem');
      const label=document.createElement('span');
      label.className='saved-prompt-label';
      label.textContent=p.label||p.text;
      label.title=p.text;
      row.onclick=()=>{
        insertSavedPromptIntoComposer(p.text);
        popup.style.display='none';
        if(btn)btn.setAttribute('aria-expanded','false');
      };
      const del=document.createElement('button');
      del.className='saved-prompt-delete';
      del.type='button';
      del.title=(typeof t==='function'&&t('saved_prompts_delete'))||'Delete';
      del.innerHTML='<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>';
      del.onclick=async(e)=>{
        e.stopPropagation();
        try{await api('/api/prompts',{method:'DELETE',body:JSON.stringify({id:p.id})});}catch(_e){}
        _savedPromptsCache=null;
        await toggleSavedPromptsPopup();
        await toggleSavedPromptsPopup();
      };
      row.appendChild(label);
      row.appendChild(del);
      popup.appendChild(row);
    }
  }
  const addRow=document.createElement('div');
  addRow.className='saved-prompt-add-row';
  const saveBtn=document.createElement('button');
  saveBtn.type='button';
  saveBtn.className='saved-prompt-save-btn';
  saveBtn.textContent=(typeof t==='function'&&t('saved_prompts_save_current'))||'Save current input';
  saveBtn.onclick=async()=>{
    const msgEl=(typeof $==='function'&&$('msg'))||document.getElementById('msg');
    const text=(msgEl&&msgEl.value||'').trim();
    if(!text){
      if(typeof showToast==='function') showToast((typeof t==='function'&&t('saved_prompts_empty_input'))||'Type a prompt first',2000,'error');
      return;
    }
    try{await api('/api/prompts',{method:'POST',body:JSON.stringify({text})});}catch(_e){
      if(typeof showToast==='function') showToast(_e&&_e.message||'Failed to save prompt',2000,'error');
      return;
    }
    _savedPromptsCache=null;
    popup.style.display='none';
    if(btn)btn.setAttribute('aria-expanded','false');
    if(typeof showToast==='function') showToast((typeof t==='function'&&t('saved_prompts_saved'))||'Prompt saved',1600);
  };
  addRow.appendChild(saveBtn);
  popup.appendChild(addRow);
}

document.addEventListener('click',(e)=>{
  const popup=(typeof $==='function'&&$('savedPromptsPopup'))||document.getElementById('savedPromptsPopup');
  const btn=(typeof $==='function'&&$('btnSavedPrompts'))||document.getElementById('btnSavedPrompts');
  if(!popup||popup.style.display==='none')return;
  if(!popup.contains(e.target)&&e.target!==btn&&!(btn&&btn.contains(e.target))){
    popup.style.display='none';
    if(btn)btn.setAttribute('aria-expanded','false');
  }
},{capture:false});
function _addNamedContextBlock(text){
  const id='ctx-'+(++_selectionIdCounter);
  const name=(_selectedTextReplyT('context_block_name_default','Context'))+' '+_selectionIdCounter;
  _pendingSelections.push({id, name, text});
  _renderSelectionChips();
  return id;
}

function _removeNamedContextBlock(id){
  _pendingSelections=_pendingSelections.filter(s=>s.id!==id);
  if(!_pendingSelections.length)_selectionIdCounter=0;
  _renderSelectionChips();
}

function _clearPendingSelections(){
  _selectionIdCounter=0;
  if(!_pendingSelections.length)return false;
  _pendingSelections=[];
  _renderSelectionChips();
  return true;
}
if(typeof window!=='undefined') window._clearPendingSelections=_clearPendingSelections;

function _selectedContextPreview(text){
  const normalized=String(text||'').replace(/\r\n?/g,'\n').replace(/\n{3,}/g,'\n\n').trim();
  if(!normalized)return '';
  const max=360;
  return normalized.length>max?normalized.slice(0,max).trimEnd()+'…':normalized;
}

function _renderSelectionChips(){
  const wrap=document.getElementById('composerSelectionChips');
  if(!wrap)return;
  wrap.innerHTML='';
  wrap.hidden=!_pendingSelections.length;
  _pendingSelections.forEach(s=>{
    const card=document.createElement('article');
    card.className='selection-context-card';
    card.dataset.selectionId=s.id;
    card.setAttribute('aria-label', s.name);

    const accent=document.createElement('div');
    accent.className='selection-context-accent';
    accent.setAttribute('aria-hidden','true');

    const body=document.createElement('div');
    body.className='selection-context-body';

    const header=document.createElement('div');
    header.className='selection-context-header';

    const name=document.createElement('button');
    name.type='button';
    name.className='selection-context-name selection-chip-name';
    name.textContent=s.name;
    name.title=_selectedTextReplyT('context_block_rename_hint','Click or press Enter to rename');
    name.setAttribute('aria-label', `${_selectedTextReplyT('context_block_rename_aria','Rename context block')}: ${s.name}`);
    name.addEventListener('click',()=>_editSelectionChipName(s.id,card));
    name.addEventListener('dblclick',()=>_editSelectionChipName(s.id,card));
    name.addEventListener('keydown',e=>{
      if(e.key==='Enter'||e.key===' '||e.key==='F2'){
        e.preventDefault();
        _editSelectionChipName(s.id,card);
      }
    });

    const remove=document.createElement('button');
    remove.type='button';
    remove.className='selection-context-remove selection-chip-remove';
    remove.setAttribute('aria-label', `${_selectedTextReplyT('context_block_remove','Remove context block')}: ${s.name}`);
    remove.innerHTML='&#x2715;';
    remove.addEventListener('click',()=>_removeNamedContextBlock(s.id));

    const quote=document.createElement('blockquote');
    quote.className='selection-context-quote';
    quote.textContent=_selectedContextPreview(s.text);
    quote.title=String(s.text||'');

    header.appendChild(name);
    header.appendChild(remove);
    body.appendChild(header);
    body.appendChild(quote);
    card.appendChild(accent);
    card.appendChild(body);
    wrap.appendChild(card);
  });
  // #4380: pending selection cards are content the primary Send button must
  // recognize (they were moved out of the textarea into _pendingSelections),
  // so refresh the button's enabled/disabled state whenever the set changes —
  // otherwise a selection-only reply can't be sent via click/tap/mobile.
  if(typeof updateSendBtn==='function') updateSendBtn();
}

function _editSelectionChipName(id,chip){
  const s=_pendingSelections.find(x=>x.id===id);
  if(!s)return;
  const nameEl=chip.querySelector('.selection-chip-name');
  if(!nameEl)return;
  if(chip.querySelector('.selection-chip-edit'))return;
  const inp=document.createElement('input');
  inp.type='text';inp.value=s.name;inp.className='selection-chip-edit';
  inp.maxLength=120;
  inp.setAttribute('aria-label', `${_selectedTextReplyT('context_block_rename_aria','Rename context block')}: ${s.name}`);
  inp.title=_selectedTextReplyT('context_block_rename_hint','Click or press Enter to rename');
  nameEl.replaceWith(inp);
  inp.focus();inp.select();
  let done=false;
  const restoreFocus=()=>{
    window.requestAnimationFrame(()=>{
      const safeId=window.CSS&&CSS.escape?CSS.escape(id):String(id).replace(/"/g,'\\"');
      const next=document.querySelector(`[data-selection-id="${safeId}"] .selection-chip-name`);
      if(next&&typeof next.focus==='function')next.focus({preventScroll:true});
    });
  };
  const commit=()=>{ if(done)return; done=true; s.name=(inp.value.trim()||s.name).slice(0,120); _renderSelectionChips(); restoreFocus(); };
  const cancel=()=>{ if(done)return; done=true; _renderSelectionChips(); restoreFocus(); };
  inp.addEventListener('blur',commit);
  inp.addEventListener('keydown',e=>{ if(e.key==='Enter'){e.preventDefault();commit();} if(e.key==='Escape'){cancel();} });
}

function _composerTextWithPendingSelections(){
  const composer=(typeof $==='function'&&$('msg'))||document.getElementById('msg');
  const current=String(composer&&composer.value||'');
  if(!_pendingSelections.length)return current;
  const blocks=_pendingSelections.map(s=>`**${s.name}:**\n${_formatSelectedTextReplyQuote(s.text)}`).join('\n\n');
  return current.trim()?`${current.replace(/\s+$/,'')}\n\n${blocks}\n\n`:`${blocks}\n\n`;
}

function _clearComposerAfterQueuedSelectionSend(){
  const sid=arguments.length?arguments[0]:(S.session&&S.session.session_id);
  const composer=(typeof $==='function'&&$('msg'))||document.getElementById('msg');
  const draftText=composer?String(composer.value||''):'';
  const draftFiles=Array.isArray(S.pendingFiles)?[...S.pendingFiles]:[];
  if(composer)composer.value='';
  if(sid&&typeof _clearComposerDraft==='function') _clearComposerDraft(sid,draftText,draftFiles);
  _clearPendingSelections();
  if(typeof autoResize==='function') autoResize();
}

function _flushSelectionBlocksToComposer(){
  if(!_pendingSelections.length)return;
  const composer=(typeof $==='function'&&$('msg'))||document.getElementById('msg');
  if(!composer)return;
  composer.value=_composerTextWithPendingSelections();
  _clearPendingSelections();
  composer.focus();
  try{ composer.setSelectionRange(composer.value.length, composer.value.length); }catch(_e){}
  composer.dispatchEvent(new Event('input',{bubbles:true}));
  if(typeof autoResize==='function') autoResize();
}

function _selectedTextReplyButton(){
  if(_selectedTextReplyBtn)return _selectedTextReplyBtn;
  const group=document.createElement('div');
  group.id='selectedTextActionGroup';
  group.className='selected-text-action-group';
  const btn=document.createElement('button');
  btn.type='button';
  btn.id='selectedTextReplyBtn';
  btn.className='selected-text-reply-btn';
  btn.setAttribute('data-i18n', 'selected_text_reply');
  btn.setAttribute('data-i18n-title', 'selected_text_reply_title');
  btn.setAttribute('data-i18n-aria-label', 'selected_text_reply');
  btn.textContent=_selectedTextReplyT('selected_text_reply', 'Reply with selection');
  btn.title=_selectedTextReplyT('selected_text_reply_title', 'Append selected chat text as quoted context');
  btn.setAttribute('aria-label', btn.textContent);
  btn.addEventListener('mousedown', e=>e.preventDefault());
  btn.addEventListener('click', e=>{
    e.preventDefault();
    const text=_consumeSelectedTextReplySelection();
    if(text){
      _addNamedContextBlock(text);
    }
  });
  const refine=document.createElement('button');
  refine.type='button';
  refine.id='selectedTextRefineBtn';
  refine.className='selected-text-refine-btn';
  refine.setAttribute('data-i18n', 'selected_text_refine');
  refine.setAttribute('data-i18n-title', 'selected_text_refine_title');
  refine.setAttribute('data-i18n-aria-label', 'selected_text_refine');
  refine.textContent=_selectedTextReplyT('selected_text_refine', 'Refine');
  refine.title=_selectedTextReplyT('selected_text_refine_title', 'Start an editable refinement draft from the selection');
  refine.setAttribute('aria-label', refine.textContent);
  refine.addEventListener('mousedown', e=>e.preventDefault());
  refine.addEventListener('click', e=>{
    e.preventDefault();
    const text=_consumeSelectedTextReplySelection();
    if(text){
      _seedSelectedTextRefineDraft(text);
    }
  });
  group.appendChild(btn);
  group.appendChild(refine);
  document.body.appendChild(group);
  if(typeof applyLocaleToDOM==='function') applyLocaleToDOM();
  _selectedTextReplyBtn=btn;
  _selectedTextRefineBtn=refine;
  _selectedTextReplyGroup=group;
  return btn;
}

function _hideSelectedTextReplyButton(){
  _selectedTextReplyText='';
  if(_selectedTextReplyGroup)_selectedTextReplyGroup.classList.remove('visible');
}

function _positionSelectedTextReplyButton(info){
  const btn=_selectedTextReplyButton();
  _selectedTextReplyText=info.text;
  _selectedTextReplyGroup.classList.add('visible');
  const gap=8;
  const groupRect=_selectedTextReplyGroup.getBoundingClientRect();
  const width=groupRect.width||250;
  const height=groupRect.height||40;
  const left=Math.min(Math.max(gap, info.rect.left+(info.rect.width/2)-(width/2)), Math.max(gap, window.innerWidth-width-gap));
  const top=Math.max(gap, info.rect.top-height-gap);
  _selectedTextReplyGroup.style.left=`${left}px`;
  _selectedTextReplyGroup.style.top=`${top}px`;
}

function _updateSelectedTextReplyButton(){
  if(_selectedTextReplyRaf)return;
  _selectedTextReplyRaf=window.requestAnimationFrame(()=>{
    _selectedTextReplyRaf=0;
    const info=_selectedTextReplySelection();
    if(!info){
      _hideSelectedTextReplyButton();
      return;
    }
    _positionSelectedTextReplyButton(info);
  });
}

if(typeof document!=='undefined'){
  document.addEventListener('selectionchange', _updateSelectedTextReplyButton);
  document.addEventListener('mouseup', e=>{
    if(e.target&&e.target.closest&&e.target.closest('.selected-text-action-group'))return;
    _updateSelectedTextReplyButton();
  });
  document.addEventListener('keyup', e=>{
    if(e.key&&/Arrow|Shift|Control|Meta|Alt/.test(e.key))_updateSelectedTextReplyButton();
  });
  window.addEventListener('resize', _hideSelectedTextReplyButton);
}

// Guard against concurrent send() calls.  Without this, two rapid sends
// (e.g. queue drain + user click) can both pass the S.busy check because
// setBusy(true) is only called after the first await inside send().
let _sendInProgress = false;
let _sendInProgressSid = null;  // session_id of the in-flight send
// Draft text owned by the send currently in flight. The composer keeps this text
// visible until it is drawn in the stream, so a re-entrant Enter during
// the pre-POST awaits would otherwise read the SAME text and queue it twice.
let _inflightSubmittedText = null;
// #9498: admission is per chat. The pair above is the lock of the chat sending
// now. A send from another chat moves a lock already bound to chat A (A's
// /api/chat/start still pending) into this set and takes the pair itself, so
// text typed in B is never queued into A. A lock that is not bound yet (the
// send is still creating its chat or resolving a slash command) never moves
// and keeps blocking every chat, as before.
const _parkedSendSids = new Set();
function _sendInProgressFor(sid){
  return !!sid&&((_sendInProgress&&sid===_sendInProgressSid)||_parkedSendSids.has(sid));
}
function _focusSendLockOn(sid){
  if(_sendInProgress&&_sendInProgressSid&&_sendInProgressSid!==sid){
    _parkedSendSids.add(_sendInProgressSid);_sendInProgress=false;_sendInProgressSid=null;
  }
  if(!_sendInProgress&&sid&&_parkedSendSids.delete(sid)){_sendInProgress=true;_sendInProgressSid=sid;}
}
// #7855 (round 6): there is deliberately NO shared continuation-ID slot here.
// Round 5 kept one for the lock holder so a concurrent requeue could carry the
// goal forward, and that is exactly how a genuine user turn stole the goal: it
// re-entered while a continuation was parked in uploadPendingFiles, queued
// FIRST with the parked send's 32-hex ID, and consumed the server's pending
// record before the real continuation drained. The token now lives only in the
// send() invocation it was handed to (its argument, or the composer draft it
// resolved), so no other invocation can ever read it as its own.
const _sessionTitleProvisionalBySid = new Map();
// Agent commands that are safe to execute directly in the WebUI even though
// their canonical command is registered on the backend (for example
// /reload-mcp). Keep this intentionally narrow and include underscore variants
// observed by users so typing either form still routes through executeAgentCommand.

function _clearStaleBusyStateBeforeSend({compressionRunning=false}={}){
  if(!S||!S.busy||compressionRunning) return false;
  const session=S.session||{};
  const sid=session.session_id||'';
  const hasRuntimeConfirmation=Boolean(
    S.activeStreamId||
    session.active_stream_id||
    session.pending_user_message||
    session.pending_started_at
  );
  if(hasRuntimeConfirmation) return false;
  if(typeof INFLIGHT==='object'&&INFLIGHT&&sid&&INFLIGHT[sid]){
    delete INFLIGHT[sid];
    if(typeof clearInflightState==='function') clearInflightState(sid);
  }
  S.activeStreamId=null;
  if(session) session.active_stream_id=null;
  if(typeof setBusy==='function') setBusy(false);
  else S.busy=false;
  if(typeof setComposerStatus==='function') setComposerStatus('');
  if(typeof setStatus==='function') setStatus('');
  if(typeof updateSendBtn==='function') updateSendBtn();
  if(sid&&typeof clearOptimisticSessionStreaming==='function') clearOptimisticSessionStreaming(sid);
  return true;
}

function _runOptionalPreStartUiStep(label, fn){
  try{
    return typeof fn==='function'?fn():undefined;
  }catch(e){
    const message=e&&e.message?e.message:String(e||'unknown error');
    try{console.warn('[webui] optional pre-start UI step failed', label, message);}catch(_){ }
    return undefined;
  }
}

function _runOptionalPostStartUiStep(label, fn){
  try{
    return typeof fn==='function'?fn():undefined;
  }catch(e){
    const message=e&&e.message?e.message:String(e||'unknown error');
    try{console.warn('[webui] optional post-start UI step failed', label, message);}catch(_){ }
    return undefined;
  }
}

function _sessionTitleLooksDefaultOrProvisional(titleText, provisionalText){
  const title=String(titleText||'').replace(/\s+/g,' ').trim();
  if(!title||title==='Untitled'||title==='New Chat')return true;
  const provisional=String(provisionalText||'').replace(/\s+/g,' ').trim().slice(0,64);
  return !!provisional&&title===provisional;
}

function _firstUserMessageTitleCandidate(){
  const first=(S.messages||[]).find(m=>m&&m.role==='user'&&m._source!=='delegation_wakeup'&&m.content);
  return first?String(first.content||'').trim().slice(0,64):'';
}

function applySessionTitleUpdate(sid, titleText, options={}){
  const newTitle=String(titleText||'').trim();
  if(!sid||!newTitle)return false;
  const row=(typeof _allSessions!=='undefined'&&Array.isArray(_allSessions))
    ? _allSessions.find(s=>s&&s.session_id===sid)
    : null;
  const currentTitle=S.session&&S.session.session_id===sid
    ? S.session.title
    : row&&row.title;
  if(!options.force){
    const expected=String(options.expectedCurrent||'').trim();
    const remembered=_sessionTitleProvisionalBySid.get(sid)||'';
    const provisionalCandidates=[options.provisionalText,remembered,_firstUserMessageTitleCandidate()];
    const allowed=(expected&&String(currentTitle||'').trim()===expected)
      || String(currentTitle||'').trim()===newTitle
      || provisionalCandidates.some(p=>_sessionTitleLooksDefaultOrProvisional(currentTitle, p));
    if(!allowed)return false;
  }
  if(S.session&&S.session.session_id===sid){
    S.session.title=newTitle;
    if(typeof syncTopbar==='function') syncTopbar();
  }
  if(row) row.title=newTitle;
  if(options.rememberProvisional) _sessionTitleProvisionalBySid.set(sid,newTitle);
  if(typeof _repaintSidebarForBackgroundChurn==='function') _repaintSidebarForBackgroundChurn();
  else if(typeof renderSessionList==='function') renderSessionList();
  return true;
}

// #5472: when a provider/background error aborts a send, send() has already
// cleared the composer (`$('msg').value=''`), the persisted draft
// (`_clearComposerDraft`), and the staged files (uploadPendingFiles() sets
// `S.pendingFiles=[]`) before the turn was durably accepted server-side. On a
// start-time throw the turn is never persisted, so the user loses the entire
// typed message + attachments and must retype. Restore the ORIGINAL captured
// draft text + staged files so the user can re-send with one key press.
// Mirrors the draft-restore idiom already used by _trySteer (commands.js) and
// _stashClarifyDraft.
//
// `draftText` and `filesSnapshot` are immutable snapshots captured in send()
// BEFORE slash rewrites (/moa, bundles) mutate the payload and BEFORE
// uploadPendingFiles() drains S.pendingFiles — so we restore what the user
// actually typed, not the transformed send payload.
async function _recoverCompressedSend(error,sid,draftText,filesSnapshot,clearPromise,goalContinuationId){
  let payload;
  try{ payload=JSON.parse(error&&error.body||'{}'); }catch(_){ return false; }
  const target=payload&&payload.continuation_session_id;
  if(!error||error.status!==409||!payload||payload.code!=='session_rotated'||typeof target!=='string'||!target||target===sid) return false;
  // A failed POST has not admitted a turn. Never resend automatically: the
  // continuation may already be busy, and attachments must remain a draft.
  if(!S.session||S.session.session_id!==sid) return false;
  delete INFLIGHT[sid];
  if(typeof clearInflightState==='function') clearInflightState(sid);
  if(typeof clearOptimisticSessionStreaming==='function') clearOptimisticSessionStreaming(sid);
  stopApprovalPolling();stopClarifyPolling();removeThinking();setBusy(false);
  try{
    await loadSession(target);
    if(!S.session||S.session.session_id===sid) return false;
    // loadSession can lose its navigation race to another tab selection. Never
    // place the rejected message into that unrelated session's composer.
    // #7855: the draft's continuation ID rides along with its text — restoring
    // the text but not the token turned the resend into an ordinary turn and
    // silently ended the goal loop.
    _restoreComposerDraftAfterFailedSend(draftText,filesSnapshot,target,clearPromise,_normalizeGoalContinuationId(goalContinuationId));
    if(S.session.session_id!==target) return true;
    setComposerStatus('Session resumed. Your message is preserved; send it when ready.');
    showToast('Session resumed after compression. Your draft is preserved.',4000);
    return true;
  }catch(_){ return false; }
}

// #9237: how an off-screen send notice names the chat that issued it: the
// title in the locale's quotes, cut at 40 characters, or a generic phrase for
// a chat that has no title of its own yet.
function _sendOwnerLabel(title){
  if(_sessionTitleLooksDefaultOrProvisional(title)) return t('send_offscreen_chat_fallback');
  const chars=Array.from(String(title).replace(/\s+/g,' ').trim());
  return t('send_offscreen_chat_title',chars.length>40?chars.slice(0,40).join('').trimEnd()+'\u2026':chars.join(''));
}

// #9237: a chat with a default title and no messages before this send is not
// in the chat list (server and sidebar both hide it), so a notice must not
// point the user to a draft saved there.
function _sendOwnerIsNewChat(title, hadMessages){
  return !hadMessages&&_sessionTitleLooksDefaultOrProvisional(title);
}

function _restoreComposerDraftAfterFailedSend(draftText, filesSnapshot, sid, clearPromise, goalContinuationId){
  const restore=String(draftText||'');
  const files=Array.isArray(filesSnapshot)?filesSnapshot.filter(Boolean):[];
  if(!restore&&!files.length) return false;
  // #7855 (round 6): the draft's continuation ID is restored TOGETHER with the
  // text. A failed POST never admitted the turn, so the token is still valid;
  // restoring the text without it made the retry post an empty ID and the goal
  // loop ended silently. Recorded as a text-bound restored draft so the token
  // applies only while the user still sends exactly this text, and dies with a
  // replaced/abandoned draft (#788).
  // The normalizer is defined at this file's module scope (line 44); the local
  // guard keeps a harness that extracts only this helper runnable.
  const _restoreContId=(typeof _normalizeGoalContinuationId==='function')
    ?_normalizeGoalContinuationId(goalContinuationId)
    :String(goalContinuationId||'').trim();

  // Only mutate the VISIBLE composer / staged tray when the failed send belongs
  // to the session the user is currently looking at — otherwise a background
  // send failure would pollute another session's composer. (Codex #5484 catch.)
  const visibleSid=(S.session&&S.session.session_id)||null;
  const belongsToVisible=!(sid&&visibleSid&&sid!==visibleSid);
  let restoredVisible=false;
  if(belongsToVisible){
    const inp=$('msg');
    // Do not clobber a new message the user began typing during the async window.
    if(inp && !String(inp.value||'').trim()){
      inp.value=restore;
      // Mark the restored text as an identifiable continuation draft BEFORE the
      // user can act on it, so a one-key resend still carries the token.
      if(_restoreContId&&typeof _setRestoredGoalContinuationDraft==='function'){
        _setRestoredGoalContinuationDraft(_restoreContId,restore);
      } else if(typeof _clearRestoredGoalContinuationDraft==='function'){
        _clearRestoredGoalContinuationDraft();
      }
      if(typeof autoResize==='function') autoResize();
      if(typeof updateSendBtn==='function') updateSendBtn();
      // Re-stage the originally attached files so a one-key resend keeps them.
      if(files.length){
        S.pendingFiles=files;
        if(typeof renderTray==='function') renderTray();
      }
      restoredVisible=true;
    }
  }

  // Persist the failed session's draft so it survives a reload, ordered AFTER the
  // send-time _clearComposerDraft POST (text:'') resolves — otherwise the two
  // same-origin writes can be reordered under HTTP/2 multiplexing and leave the
  // server draft empty. (Opus #5484 NIT.) Because the persist is deferred, it
  // must be STALE-AWARE at fire time (Codex #5488 catch): if the failed session
  // is still visible, re-read the LIVE composer so a post-restore edit is
  // captured rather than clobbered by the original snapshot; if we restored the
  // visible session but the user has since switched away, skip entirely (the
  // session-switch save path already persisted this session's composer).
  // #7855: the draft ID must survive that reload too, or a refresh between the
  // failure and the retry restores the text and loses the token. Re-mark the
  // draft synchronously with the persist so both halves agree.
  if(sid&&typeof _saveComposerDraftNow==='function'){
    const _persist=()=>{
      let persistedText=restore;
      let persistedFiles=files;
      const stillVisible=(S.session&&S.session.session_id)===sid;
      if(stillVisible){
        const inp=$('msg');
        const liveText=inp?String(inp.value||''):restore;
        persistedText=liveText;
        persistedFiles=S.pendingFiles?[...S.pendingFiles]:files;
        // #7855 CORE (round 6): the token survives the reload only if it is
        // persisted WITH this text. Pass it through; the save helper drops it
        // when the text is gone, so an abandoned draft cannot orphan a token.
        if(_restoreContId&&typeof _setRestoredGoalContinuationDraft==='function'
           && String(liveText||'').trim()===String(restore||'').trim()){
          // Unchanged restore: keep the one-shot binding so a one-key resend
          // still carries the token in-page as well as across a reload.
          _setRestoredGoalContinuationDraft(_restoreContId,restore);
        }
      } else if(!restoredVisible){
        // Background failure (sid was never the visible session): no live
        // composer to read, so persist the captured snapshot — it's the only copy.
        // #7855 CORE (round 7): the token must travel with that snapshot.
        // The background restore saves only text/files, so a return to this
        // session and a retry posted no id and start admission scored it
        // goal_related=false (master scores true). Pass the restored
        // continuation id alongside the exact text it belongs to.
        persistedText=restore;
        persistedFiles=files;
      } else {
        // Restored the visible composer, then user switched away — the
        // session-switch save path already saved sid's composer; skip stale write.
        return;
      }
      // #7855 (round 6/7): the token travels only with the exact text it was
      // restored for — an edited draft must not inherit it (round-7 rule).
      const _persistContId=_restoreContId
        && String(persistedText||'').trim()===String(restore||'').trim()
        ?_restoreContId:'';
      try{
        const result=_persistContId?_saveComposerDraftNow(sid,persistedText,persistedFiles,_persistContId):_saveComposerDraftNow(sid,persistedText,persistedFiles);
        if(result&&typeof result.catch==='function'){
          return result.catch((error)=>_handleComposerDraftPostFailure(error,sid,persistedText,persistedFiles));
        }
        return result;
      }catch(error){
        _handleComposerDraftPostFailure(error,sid,persistedText,persistedFiles);
        return;
      }
    };
    if(clearPromise&&typeof clearPromise.then==='function') clearPromise.then(_persist,_persist).catch(()=>{});
    else _persist();
  }

  return restoredVisible;
}

// After a CLI-only explainer, set the composer text AND persist it as the
// session's draft. Assigning .value alone fires no input event, so the draft
// saved while typing ("/plan X") survived and a reload restored the slash
// command, which only repeats the explainer (#7683 fold check). An empty value
// clears the saved draft; _saveComposerDraftNow also cancels a pending autosave.
//
// `owner` is the {sid,text} that issued the command, captured by send() before
// it awaited command metadata. The user can switch chats or edit the composer
// during that wait, so only the issuing session, with its composer still
// holding the command text, may be rewritten and persisted. A send that began
// with no open session owns only the session it creates itself (send() sets
// owner.sid after its own newSession()); with no owner session, nothing is
// written. Reading the
// session at write time instead wrote chat A's reworded prompt into chat B's
// composer and replaced B's saved draft (#8717).
function _setComposerAfterCliOnlyExplainer(value,owner){
  const el=$('msg');
  if(owner){
    const currentSid=S.session&&S.session.session_id||null;
    if(!owner.sid||currentSid!==owner.sid) return;
    if(el&&String(el.value||'').trim()!==String(owner.text||'').trim()) return;
  }
  if(el){
    el.value=value;
    if(typeof autoResize==='function')autoResize();
  }
  const sid=S.session&&S.session.session_id;
  if(!sid||typeof _saveComposerDraftNow!=='function') return;
  const files=Array.isArray(S.pendingFiles)?[...S.pendingFiles]:[];
  const onFail=(error)=>{
    if(typeof _handleComposerDraftPostFailure==='function') _handleComposerDraftPostFailure(error,sid,value,files);
  };
  try{
    const result=_saveComposerDraftNow(sid,value,files);
    if(result&&typeof result.catch==='function') result.catch(onFail);
  }catch(error){
    onFail(error);
  }
}

// #7435/#9501: one Idempotency-Key per chat/start intent. api() retries a POST
// after a network error with the same opts, so every attempt of one Send carries
// the same key and the server replays the admitted turn instead of starting a
// second one. randomUUID needs a secure context; plain-HTTP LAN origins still
// have getRandomValues.
function _newChatStartIdempotencyKey(){
  const c=(typeof crypto!=='undefined'&&crypto)?crypto:null;
  try{ if(c&&typeof c.randomUUID==='function') return 'webui-'+c.randomUUID(); }catch(_){ }
  let hex='';
  try{
    if(c&&typeof c.getRandomValues==='function'){
      for(const b of c.getRandomValues(new Uint8Array(16))) hex+=b.toString(16).padStart(2,'0');
    }
  }catch(_){ hex=''; }
  if(!hex) for(let i=0;i<4;i++) hex+=Math.floor(Math.random()*0x100000000).toString(16).padStart(8,'0');
  return 'webui-'+Date.now().toString(36)+'-'+hex;
}

function _chatStartRequestHeaders(key){
  // api() drops its default headers when opts.headers is set, so keep the JSON type.
  return {'Content-Type':'application/json','Idempotency-Key':key};
}

// Remove provisional user rows left behind by _appendProvisionalUserRow.
// renderMessages() wipes #messages, but the node-recycling path can keep the
// provisional node alive alongside the canonical row, which would show the
// user's prompt twice. Call after every renderMessages() that follows an append.
function _stripProvisionalUserRows(){
  try{
    const inner=(typeof document!=='undefined')?document.getElementById('messages'):null;
    if(!inner) return;
    inner.querySelectorAll('.msg-row[data-provisional="1"]').forEach(el=>{ try{ el.remove(); }catch(_e){} });
  }catch(_e){}
}

// Paint the user's just-sent message IMMEDIATELY as a provisional row so Return
// gives instant visual feedback.
//
// Why: renderMessages() reconciles EVERY message in the session to compute the
// visible window even though only ~6 rows are in the DOM — measured 763ms cold /
// 639ms warm at ~1000 messages. Running it first froze the screen 1.2-1.7s after
// Return (POST dispatch 1233ms, user row 1247ms, red button 1721ms).
//
// The row renders in the normal user-bubble style (no tint, Joe 2026-12-21) while
// the turn is only locally admitted; renderMessages() rebuilds it identically, so
// there is no yellow flash on prompt entry. _stripProvisionalUserRows() removes any
// leftover so the prompt is never shown twice.
function _appendProvisionalUserRow(msg){
  try{
    const inner=(typeof document!=='undefined')?document.getElementById('msgInner'):null;
    if(!inner||!msg) return;
    const rawIdx=(typeof S!=='undefined'&&S&&Array.isArray(S.messages))?Math.max(0,S.messages.length-1):0;
    const text=String(msg.display_content||msg.content||'');
    if(!text.trim()) return;
    const row=document.createElement('div');
    row.className='msg-row';
    if(typeof _userMessageDomId==='function'){ try{ row.id=_userMessageDomId(rawIdx); }catch(_e){} }
    row.dataset.msgIdx=String(rawIdx);
    row.dataset.role='user';
    row.dataset.rawText=text;
    row.dataset.provisional='1';
    let rendered;
    if(typeof _getCachedRender==='function'){
      rendered=_getCachedRender(text,true);
    }else{
      rendered=text.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
    }
    // No tint (Joe 2026-12-21): the provisional row matches the normal user bubble,
    // so there is no yellow flash on prompt entry. Prompt processing is fast enough
    // that the instant-feedback tint is no longer needed.
    row.innerHTML=`<div class="msg-body">${rendered}</div>`;
    inner.appendChild(row);
    if(typeof _applyUserRowIntrinsicHeight==='function'){ try{ _applyUserRowIntrinsicHeight(row,text); }catch(_e){} }
    // Only scroll to the bottom if the reader is pinned — a manual scroll
    // during the paint yield must not be overridden by this append.
    if((typeof _scrollPinned==='undefined'||_scrollPinned)&&(typeof _messageUserUnpinned==='undefined'||!_messageUserUnpinned)
      &&typeof _setMessageScrollToBottom==='function'){ try{ _setMessageScrollToBottom(true); }catch(_e){} }
  }catch(_e){}
}

// Resolve once the browser has had a chance to paint, so a DOM change made just
// before this call is actually visible. Double rAF: the first schedules the next
// frame, the second runs after at least one paint has committed. Falls back to a
// macrotask yield where rAF is unavailable (tests / non-DOM contexts).
function _yieldToPaint(){
  return new Promise(resolve=>{
    if(typeof requestAnimationFrame!=='function'){ setTimeout(resolve,0); return; }
    // Greptile P1: hidden tabs pause rAF — a send must not wait for a
    // paint that never comes. Bounded fallback resolves after 100ms
    // regardless (the paint wait is best-effort, not a gate).
    let _done=false;
    const _finish=()=>{ if(!_done){ _done=true; resolve(); } };
    setTimeout(_finish,100);
    requestAnimationFrame(()=>requestAnimationFrame(_finish));
  });
}

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
async function send(){
  if(S.session&&S.session.chat_read_only_reason){
    return;
  }
  // Static guards expect _defaultMessageMode to stay near send() while the actual
  // read remains in the S.busy branch below.
  // _defaultMessageMode
  // #7855 (round 5): bind this invocation's continuation ID before ANY await.
  // A shared module slot let a concurrent drain publish an ID that this send
  // would then read mid-await, so a genuine user turn could consume the goal.
  // Snapshotting the argument synchronously makes the binding call-scoped: the
  // ID is posted by exactly the send it was handed to, and no other.
  const _sendOptions=arguments[0]||{};
  let _goalContinuationId=_normalizeGoalContinuationId(_sendOptions.goalContinuationId);
  // Reject concurrent invocations early — before any await yields control.
  // If a send is already in-flight (e.g. queue drain), re-queue the message
  // instead of silently dropping it.
  // #9498: only a send of the chat on screen (or one still creating its chat)
  // holds this lock here; a send bound to another chat steps aside first.
  if(typeof _focusSendLockOn==='function') _focusSendLockOn(S.session&&S.session.session_id||null);
  let _sendLockSid=null;  // the chat this invocation's lock is bound to, once known
  if (_sendInProgress) {
    const _text=_composerTextWithPendingSelections().trim();
    // The composer deliberately keeps the in-flight send's text visible
    // until it is drawn in the stream, so a second Enter during the pre-POST
    // awaits would read the SAME text and queue the same message twice. Swallow
    // it instead.
    if(_text && _inflightSubmittedText!==null && _text===String(_inflightSubmittedText).trim()){
      const _el=$('msg');
      if(_el){ _el.value=''; _el.style.background=''; _el.style.color=''; if(typeof autoResize==='function')autoResize(); }
      return;
    }
    // Use the in-flight session's sid, not the currently viewed session,
    // so the queued message goes to the chat that owns the active stream.
    const _targetSid=_sendInProgressSid||(S.session&&S.session.session_id);
    if(_text && _targetSid){
      const _modelState=_chatPayloadModelState();
      // #7855 (round 6, CORE): this re-entrant branch is a GENUINE user turn by
      // construction — it is a send() whose composer text the in-flight send has
      // not touched, while the in-flight send is the continuation. It may carry
      // its OWN token (its argument, or a restored draft it resolved), but it
      // must never inherit the parked send's: doing so queued the genuine turn
      // FIRST with the continuation's ID and let it consume the server's
      // pending record before the real continuation drained. So the only ID
      // this entry may carry is one this invocation owns.
      const _requeueEntry={text:_text,files:[...S.pendingFiles],model:_modelState.model,model_provider:_modelState.model_provider,profile:S.activeProfile||'default'};
      // #7855 SHOULD-FIX (round 6): the re-entrant guard runs BEFORE the
      // restored-draft resolution below, so a restored continuation that is
      // re-entered while a send is in flight was queued WITHOUT its token and
      // left the dataset marker on the composer. Resolve the token here too —
      // only when this invocation does not already own one from its argument,
      // so a genuine turn can never inherit another invocation's ID.
      let _requeueContId=_goalContinuationId;
      if(!_requeueContId&&typeof _takeRestoredDraftGoalContinuationId==='function'){
        _requeueContId=_takeRestoredDraftGoalContinuationId(_text);
      }
      if(_requeueContId) _requeueEntry.goal_continuation_id=_requeueContId;
      queueSessionMessage(_targetSid,_requeueEntry);
      _clearComposerAfterQueuedSelectionSend();
      if(_targetSid&&typeof _clearComposerDraft==='function'&&_targetSid!==(S.session&&S.session.session_id)) _clearComposerDraft(_targetSid,_text,S.pendingFiles?[...S.pendingFiles]:[]);
      S.pendingFiles=[];renderTray();
      updateQueueBadge(_targetSid);
      showToast(`Queued: "${_text.slice(0,40)}${_text.length>40?'…':''}"`,2000);
    }
    return;
  }
  _sendInProgress = true;
  try{
  const options=arguments[0]||{};
  const literalSlash=!!(options&&options.literalSlash);
  let text=$('msg').value.trim();
  if(!text&&!S.pendingFiles.length&&!_pendingSelections.length){_sendInProgress=false;_sendInProgressSid=null;return;}
  // Don't send while an inline message edit is active
  if(document.querySelector('.msg-edit-area')){_sendInProgress=false;_sendInProgressSid=null;return;}
  _flushSelectionBlocksToComposer();
  text=$('msg').value.trim();
  if(!text&&!S.pendingFiles.length){_sendInProgress=false;_sendInProgressSid=null;return;}
  // #7855: a refresh-restored continuation contributes its token only when the
  // user still sends the exact restored text; replaced/abandoned drafts fail
  // closed. Resolved here — still before the first await.
  if(!_goalContinuationId){
    const _restoredDraftGoalContinuationId=_takeRestoredDraftGoalContinuationId(text);
    if(_restoredDraftGoalContinuationId) _goalContinuationId=_restoredDraftGoalContinuationId;
  }
  // #7855 (round 6): the resolved token lives in THIS invocation only. There is
  // no shared slot to publish it to, because a slot is what let a genuine
  // re-entrant turn steal the in-flight continuation's ID in round 5.
  if(typeof shouldInterceptCompressionRecoveryContinuation==='function'&&shouldInterceptCompressionRecoveryContinuation(text,S.pendingFiles)){
    if(typeof showCompressionRecoveryContinuationHint==='function') showCompressionRecoveryContinuationHint();
    // Release the lock only — there is no cross-invocation token to clear, the
    // binding dies with this call frame.
    _sendInProgress=false;_sendInProgressSid=null;
    return;
  }
  // Capture overlay authority at the originating Send action. Bundle/catalog
  // resolution below can await before it discovers that a session must be
  // created; recapturing inside newSession() would let that older Send retire a
  // project picker the user opened during the resolver wait.
  const _sendProjectPickerClaim=(typeof _projectPickerOpenEpoch==='number')?_projectPickerOpenEpoch:0;

  // #5472: snapshot the ORIGINAL user-typed composer state now — before slash
  // rewrites (/moa, bundles) mutate `text` and before uploadPendingFiles()
  // clears S.pendingFiles. If /api/chat/start throws (turn never durably
  // started), _restoreComposerDraftAfterFailedSend() puts this exact text +
  // staged files back so the user can re-send without retyping. Captured as an
  // immutable snapshot so later reassignments to `text` don't leak into it.
  const _failedSendDraftText=text;
  const _failedSendFilesSnapshot=Array.isArray(S.pendingFiles)?[...S.pendingFiles]:[];

  // Dismiss handoff hint when user sends a message (resets seen_at).
  if(S.session&&S.session.session_id&&typeof _dismissHandoffHint==='function'){
    _dismissHandoffHint(S.session.session_id);
  }

  const compressionRunning=typeof isCompressionUiRunning==='function'&&isCompressionUiRunning();
  _clearStaleBusyStateBeforeSend({compressionRunning});
  // If busy or a manual compression is still running, handle based on default_message_mode
  if(S.busy||compressionRunning){
    if(text||S.pendingFiles.length){
      if(!S.session){await newSession();}
      // Busy-control slash commands must be intercepted HERE, before the
      // defaultMessageMode routing block, so the user can always type /steer, /interrupt,
      // /queue, /terminal, /goal, /yolo, or /stop while the agent is running and have
      // them execute immediately.
      // Without this intercept they fall through to the queue and execute after
      // the current turn ends — by which point there is no active stream and
      // cmdSteer / cmdInterrupt say "No active task to stop."
      // /stop must cancel the active run immediately instead of being steered
      // or queued as the literal text "/stop" (#6951).
      if(text.startsWith('/')&&!literalSlash){
        const _pc=typeof parseCommand==='function'&&parseCommand(text);
        if(_pc&&['steer','interrupt','queue','terminal','goal','yolo','stop'].includes(_pc.name)){
          const _bc=COMMANDS.find(c=>c.name===_pc.name);
          if(_bc){
            $('msg').value='';autoResize();
            await _bc.fn(_pc.args);
            return;
          }
        }
      }
    const defaultMessageMode=window._defaultMessageMode||'steer';
      if(defaultMessageMode==='steer'&&S.activeStreamId&&typeof _trySteer==='function'&&!_goalContinuationId){
        // Real steer: clear the input first so the user gets immediate
        // feedback, then ship the steer payload via /api/chat/steer.
        // _trySteer captures the owner session/files before awaiting uploads,
        // restores/persists the draft on failure, and clears the owner draft
        // only after /api/chat/steer accepts.
        //
        // #7855 SHOULD-FIX (round 6): a tokenized continuation must NOT be
        // steered. Steering injects it into the live run, nothing is queued or
        // posted, and the server's pending continuation record is orphaned (no
        // TTL) — on master the loop continued on the next turn, so steering it
        // here is a step back. A continuation falls through to the queue
        // branches, which carry the token.
        $('msg').value='';autoResize();
        // Do NOT clear pendingFiles yet — _trySteer uploads with clearPending=false,
        // and a failed steer must keep staged files available for the user's next explicit action.
        // Show the steer in the composer immediately (optimistic), then deliver in background.
        const _steerAttempt=(typeof _showSteerIndicator==='function')?_showSteerIndicator(_steerIndicatorText(text,S.pendingFiles),{freshSend:true}):null;
        _trySteer(text, /*explicitSteer=*/false, _steerAttempt?_steerAttempt.id:null);
        // _trySteer clears staged files only after /api/chat/steer accepts, and
        // only when the visible session still matches the captured owner sid.
      } else if(defaultMessageMode==='interrupt'){
        // Queue the message, then cancel so drain re-sends it.
        const _modelState=_chatPayloadModelState();
        // #7855 (round 6): this invocation may itself BE the continuation drain
        // arriving while the session is busy. Its queue entry must carry the
        // token, or the drained turn posts an empty ID and the goal loop ends.
        const _interruptEntry={text,files:[...S.pendingFiles],model:_modelState.model,model_provider:_modelState.model_provider,profile:S.activeProfile||'default'};
        if(_goalContinuationId) _interruptEntry.goal_continuation_id=_goalContinuationId;
        queueSessionMessage(S.session.session_id,_interruptEntry);
        updateQueueBadge(S.session.session_id);
        _clearComposerAfterQueuedSelectionSend(S.session&&S.session.session_id);
        S.pendingFiles=[];renderTray();
        if(S.activeStreamId&&typeof cancelStream==='function'){
          if(await cancelStream('busy-interrupt')) showToast(t('busy_interrupt_confirm'),2000);
          else showToast(t('cancel_failed'),null,'error');
        } else {
          showToast(`Queued: "${text.slice(0,40)}${text.length>40?'…':''}"`,2000);
        }
      } else {
        // Default: queue mode (current behavior). Also the fallback for
        // 'steer' mode when no stream is active or _trySteer is unavailable.
        const _modelState=_chatPayloadModelState();
        // #7855 (round 6): same contract as the interrupt branch — a
        // continuation that arrives while the session is busy must keep its
        // token on the queue entry so the drain re-posts it.
        const _busyEntry={text,files:[...S.pendingFiles],model:_modelState.model,model_provider:_modelState.model_provider,profile:S.activeProfile||'default'};
        if(_goalContinuationId) _busyEntry.goal_continuation_id=_goalContinuationId;
        queueSessionMessage(S.session.session_id,_busyEntry);
        _clearComposerAfterQueuedSelectionSend(S.session&&S.session.session_id);
        S.pendingFiles=[];renderTray();
        updateQueueBadge(S.session.session_id);
        showToast(`Queued: "${text.slice(0,40)}${text.length>40?'…':''}"`,2000);
      }
    }
    return;
  }
  // A NEW user turn (session not busy) preserves ALL pending steers regardless
  // of session. A steer stays pending until the AI reads and responds to it
  // (promotion) or the user deletes it. Steers owned by other sessions are kept
  // and re-render when the user switches back to that session — never discarded.
  // Steer/queue/interrupt sends above return before this point, so consecutive
  // steers are NOT wiped by each other's send().
  if(typeof window!=='undefined'){
    window._steerPending=window._steerPending||[];
  }
  if(S.session&&(S.session.read_only||S.session.is_read_only)&&!S.session.chat_via_gateway_session){
    if(typeof showToast==='function') showToast('Read-only imported sessions cannot be modified.',3000);
    return;
  }
  let _slashDisplayTextOverride=null;
  let _pendingMoaConfig=null;
  // #8717: the session and composer text that issued a slash command,
  // captured before the metadata awaits in the intercept below. Composer
  // writes after those awaits go through
  // _setComposerAfterCliOnlyExplainer(value,_slashOwner).
  const _slashOwner={sid:S.session&&S.session.session_id||null,text};
  // Slash command intercept -- local commands handled without agent round-trip.
  // We push the user message BEFORE running the handler for echo-worthy
  // commands so chat order is correct: some handlers (e.g. cmdHelp) push
  // their assistant response synchronously.  If we pushed AFTER, S.messages
  // would be [assistant, user] and the chat would show the response above
  // the user's own input — reverse chronological order (#840 ordering bug).
  if(text.startsWith('/')&&!S.pendingFiles.length&&!literalSlash){
    const _parsedCmd=parseCommand(text);
    const _cmd=_parsedCmd?COMMANDS.find(c=>c.name===_parsedCmd.name):null;
    if(_cmd){
      let _pushedUser=false;
      if(!_cmd.noEcho){
        if(!S.session){await newSession();}
        S.messages.push({role:'user',content:text,_ts:Date.now()/1000});
        _pushedUser=true;
        renderMessages();
      }
      // Run the handler directly (we already looked it up).  If it returns
      // false it's opting out — e.g. /reasoning <level> falls through so the
      // agent sees the raw text.  Roll back the echo push in that case so
      // the normal send path doesn't duplicate it.
      if(_cmd.fn(_parsedCmd.args)===false){
        if(_pushedUser){S.messages.pop();renderMessages();}
        // Fall through to normal send path
      } else {
        $('msg').value='';autoResize();hideCmdDropdown();return;
      }
    }
    if(_parsedCmd&&!_cmd){
      if(_parsedCmd.name==='pet'){
        if(!S.session){await newSession();}
        S.messages.push({role:'user',content:text,_ts:Date.now()/1000});
        let _petOutput=null;
        try{
          _petOutput=typeof handlePetSlashCommand==='function'
            ? await handlePetSlashCommand(text,{name:'pet'})
            : {handled:false,message:'Desktop Companion is unavailable in WebUI.'};
        }catch(e){
          _petOutput={handled:false,message:`Desktop Companion command error: ${e&&e.message||e}`};
        }
        if(_petOutput&&_petOutput.message){
          S.messages.push({role:'assistant',content:String(_petOutput.message),_ts:Date.now()/1000});
        }
        renderMessages();
        $('msg').value='';autoResize();hideCmdDropdown();return;
      }
      if(_parsedCmd.name==='sessions' || _parsedCmd.name==='resume'){
        // Open the native WebUI session browser rather than sending as chat text (#6224).
        // Use the mobile-aware opener so phone-width layouts (where expandSidebar is a
        // no-op) actually reveal the session drawer.
        if(typeof _openProfileSwitchSessionBrowser==='function') _openProfileSwitchSessionBrowser();
        else if(typeof expandSidebar==='function') expandSidebar();
        if(typeof renderSessionList==='function') await renderSessionList();
        $('msg').value='';autoResize();hideCmdDropdown();return;
      }
      const _agentCmdMeta=typeof getAgentCommandMetadata==='function'
        ? await getAgentCommandMetadata(_parsedCmd.name)
        : null;
      const _agentCmd=_agentCmdMeta&&_agentCmdMeta.command||null;
      // Metadata availability is preserved separately from the lookup result:
      // when the registry fetch failed (available:false) we cannot tell a
      // genuinely unknown command from a known CLI-only one, so the
      // availability flag is carried forward and the fail-closed block runs
      // AFTER bundle resolution below (#7683) — not here. Running it here
      // blocked commands that master dispatches without registry metadata:
      // native /moa, the _AGENT_COMMANDS_RUN_ON_WEBUI backend-exec family and
      // plugin commands all resolve through their own branches, and a bundle
      // command may still be waiting.
      const _registryUnavailable=!!(_agentCmdMeta&&_agentCmdMeta.available===false);
      if(_agentCmd&&_agentCmd.cli_only){
        if(!S.session){await newSession(false,{pickerClaimEpoch:_sendProjectPickerClaim});_slashOwner.sid=S.session&&S.session.session_id||null;}
        S.messages.push({role:'user',content:text,_ts:Date.now()/1000});
        S.messages.push({role:'assistant',content:cliOnlyCommandResponse(_parsedCmd.name,_agentCmd,_parsedCmd.args),_ts:Date.now()/1000});
        renderMessages();
        // Prompt-style commands (plan/review/learn) tell the user their
        // request is already in the composer, so leave it there, reworded to
        // keep the command's intent, instead of clearing it (#7683 review
        // round 3 + UX gate). Clearing it forced a full retype of the prompt.
        if(typeof isPromptStyleCliOnlyCommand==='function'
           && isPromptStyleCliOnlyCommand(_agentCmd.name||_parsedCmd.name)){
          _setComposerAfterCliOnlyExplainer(typeof promptStyleComposerText==='function'
            ? promptStyleComposerText(_agentCmd.name||_parsedCmd.name,text)
            : text.replace(/^\s*\/\S+\s*/,''),_slashOwner);
          hideCmdDropdown();
          return;
        }
        _setComposerAfterCliOnlyExplainer('',_slashOwner);hideCmdDropdown();return;
      }
      // Non-dispatchable registry commands (e.g. /agents) must not leak as
      // plain text to the model. Route them through the CLI-only explainer
      // so the boundary is self-explaining (#7675 follow-up #3).
      //
      // The predicate must be the dispatchability check itself, NOT "absent
      // from _AGENT_COMMANDS_RUN_ON_WEBUI": that set holds only the
      // backend-exec family, so WebUI-native commands (moa/sessions/
      // resume/pet) are intentionally absent and would be swallowed here
      // before their own native handlers below (e.g. /moa at the native
      // MoA branch). _isWebuiDispatchableAgentCommand() answers the real
      // question: does send() dispatch this command (backend exec, plugin
      // transport, or a native branch)? Any remaining command is CLI-only
      // and gets the explainer (#7683).
      if(_agentCmd && (
        typeof _isWebuiDispatchableAgentCommand==='function'
          ? !_isWebuiDispatchableAgentCommand(_agentCmd)
          : _fallbackNonDispatchableAgentCommandCheck(_agentCmd)
      )){
        if(!S.session){await newSession(false,{pickerClaimEpoch:_sendProjectPickerClaim});_slashOwner.sid=S.session&&S.session.session_id||null;}
        S.messages.push({role:'user',content:text,_ts:Date.now()/1000});
        S.messages.push({role:'assistant',content:cliOnlyCommandResponse(_parsedCmd.name,_agentCmd,_parsedCmd.args),_ts:Date.now()/1000});
        renderMessages();
        // Prompt-style commands (plan/review/learn) keep the request in the
        // composer, reworded to keep the command's intent, so the user sends
        // it instead of retyping (#7683 review round 3 + UX gate).
        if(typeof isPromptStyleCliOnlyCommand==='function'
           && isPromptStyleCliOnlyCommand(_agentCmd.name||_parsedCmd.name)){
          _setComposerAfterCliOnlyExplainer(typeof promptStyleComposerText==='function'
            ? promptStyleComposerText(_agentCmd.name||_parsedCmd.name,text)
            : text.replace(/^\s*\/\S+\s*/,''),_slashOwner);
          hideCmdDropdown();
          return;
        }
        _setComposerAfterCliOnlyExplainer('',_slashOwner);hideCmdDropdown();return;
      }
      const _agentCmdName=String(_agentCmd&&_agentCmd.name||_parsedCmd&&_parsedCmd.name||'').trim().toLowerCase();
      if(_AGENT_COMMANDS_RUN_ON_WEBUI.has(_agentCmdName)){
        if(!S.session){await newSession(false,{pickerClaimEpoch:_sendProjectPickerClaim});}
        S.messages.push({role:'user',content:text,_ts:Date.now()/1000});
        let _agentOutput='(no output)';
        try{
          _agentOutput=typeof executeAgentCommand==='function'
            ? await executeAgentCommand(text,_agentCmd||{name:_agentCmdName})
            : 'Agent command runtime unavailable in WebUI.';
        }catch(e){
          _agentOutput=`Agent command error: ${e&&e.message||e}`;
        }
        S.messages.push({role:'assistant',content:String(_agentOutput||'(no output)'),_ts:Date.now()/1000});
        renderMessages();
        $('msg').value='';autoResize();hideCmdDropdown();return;
      }
      if(_agentCmd&&_agentCmd.category==='Plugin'){
        if(!S.session){await newSession(false,{pickerClaimEpoch:_sendProjectPickerClaim});}
        S.messages.push({role:'user',content:text,_ts:Date.now()/1000});
        let _pluginOutput='(no output)';
        try{
          _pluginOutput=typeof executeAgentPluginCommand==='function'
            ? await executeAgentPluginCommand(text,_agentCmd)
            : 'Plugin command runtime unavailable in WebUI.';
        }catch(e){
          _pluginOutput=`Plugin command error: ${e&&e.message||e}`;
        }
        S.messages.push({role:'assistant',content:String(_pluginOutput||'(no output)'),_ts:Date.now()/1000});
        renderMessages();
        $('msg').value='';autoResize();hideCmdDropdown();return;
      }
      if(_agentCmdName==='moa'){
        const _moaArgs=(text.split(/\s+/).slice(1).join(' ')||'').trim();
        if(!S.session){await newSession(false,{pickerClaimEpoch:_sendProjectPickerClaim});}
        if(!_moaArgs){
          let _moaUsage='/moa <prompt>';
          try{const _moaCfgU=await api('/api/commands/moa/resolve');_moaUsage=_moaCfgU.usage||_moaUsage;}catch(_eu){}
          S.messages.push({role:'user',content:text,_ts:Date.now()/1000});
          S.messages.push({role:'assistant',content:_moaUsage,_ts:Date.now()/1000});
          renderMessages();$('msg').value='';autoResize();hideCmdDropdown();return;
        }
        try{
          await api('/api/commands/moa/resolve');
          _slashDisplayTextOverride=text;
          text=_moaArgs;
          _pendingMoaConfig=true;
        }catch(_e){
          S.messages.push({role:'user',content:text,_ts:Date.now()/1000});
          S.messages.push({role:'assistant',content:'MoA unavailable: '+(_e&&_e.message||_e),_ts:Date.now()/1000});
          renderMessages();$('msg').value='';autoResize();hideCmdDropdown();return;
        }
      }
      const _bundleCmd=!_agentCmd&&typeof getBundleCommandMetadata==='function'
        ? await getBundleCommandMetadata(_parsedCmd.name)
        : null;
      if(_bundleCmd){
        try{
          const _bundleResolved=typeof resolveBundleCommand==='function'
            ? await resolveBundleCommand(text,_bundleCmd)
            : null;
          const _bundleMessage=String(_bundleResolved&&_bundleResolved.message||'').trim();
          if(!_bundleMessage) throw new Error('Bundle command runtime returned no invocation text.');
          _slashDisplayTextOverride=text;
          text=_bundleMessage;
        }catch(e){
          if(!S.session){await newSession(false,{pickerClaimEpoch:_sendProjectPickerClaim});}
          S.messages.push({role:'user',content:text,_ts:Date.now()/1000});
          S.messages.push({role:'assistant',content:`Bundle command error: ${e&&e.message||e}`,_ts:Date.now()/1000});
          renderMessages();
          $('msg').value='';autoResize();hideCmdDropdown();return;
        }
      }
      // #7683 [CORE]: the fail-closed guard runs LAST, after every dispatch
      // branch above has had its chance. `_agentCmdName` is only meaningful
      // once those branches have run, and a bundle command that resolved must
      // not be blocked by a registry that happened to be unavailable — the
      // bundle metadata does not come from that registry at all.
      //
      // `/moa` is exempt because it is a native WebUI branch that never
      // consults the registry: master reaches its own resolver with
      // `/api/commands` returning 503, so blocking it here would be a
      // regression.
      //
      // A plain skill is exempt for the same reason: its metadata comes from
      // /api/skills, not from the command registry, so a 503 there says
      // nothing about whether the skill is enabled. Resolve it before the
      // guard and let a positively matched skill through. The match honours
      // the `_` ≡ `-` equivalence #8203 gave every other slash lookup, so
      // `/deep_research` still finds the `deep-research` skill.
      const _skillVariants =
        typeof _slashCommandSlugVariants === 'function'
          ? _slashCommandSlugVariants(_parsedCmd.name)
          : [_parsedCmd.name];
      //
      // Only a command-shaped first token is guarded. Built-in, skill and
      // bundle names match [a-z0-9][a-z0-9_-]*, as does every plugin command
      // seen on a current install (the Agent does not validate plugin names).
      // Any other first token, such as the path in `/tmp/example.js explain`,
      // is ordinary text and is sent as it was before this guard existed (#8717).
      const _commandShapedSlashName=/^[a-z0-9][a-z0-9_-]*$/.test(String(_parsedCmd.name||''));
      const _skillCmd =
        _registryUnavailable && _commandShapedSlashName && !_bundleCmd && _agentCmdName !== 'moa'
        && typeof loadSkillCommands === 'function'
          ? (await loadSkillCommands()).find(skill => _skillVariants.includes(skill.name))
          : null;
      if(_commandShapedSlashName&&!_bundleCmd&&!_skillCmd&&_registryUnavailable&&_agentCmdName!=='moa'){
        if(!S.session){await newSession(false,{pickerClaimEpoch:_sendProjectPickerClaim});}
        S.messages.push({role:'user',content:text,_ts:Date.now()/1000});
        S.messages.push({role:'assistant',content:'Command metadata is temporarily unavailable — please try again.',_ts:Date.now()/1000});
        renderMessages();
        // Keep the text in the composer so "try again" is one keypress
        // instead of a retype (#8717). Mark it dismissed: a slash-command
        // loader that lands late must not reopen the list on that same text,
        // or the next Enter picks a match instead of retrying.
        if(typeof markSlashDropdownDismissed==='function') markSlashDropdownDismissed();
        hideCmdDropdown();return;
      }
    }
  }
  if(!S.session){await newSession(false,{pickerClaimEpoch:_sendProjectPickerClaim});}

  // #9498: the slash-command metadata lookups above can outlast a switch to
  // another chat. This send must not then bind to the chat on screen: that chat
  // may have a parked lock of its own, which this invocation's error path and
  // `finally` would release while its start is still pending. So stop here,
  // posting nothing. The lock this invocation took is still unbound, so the
  // `finally` releases only that. The issuing chat's composer text is left to
  // the normal draft saves; a restored continuation token this send took is not
  // re-bound.
  if(_slashOwner.sid&&S.session.session_id!==_slashOwner.sid) return;
  // A send that began with no chat open has no issuing chat to compare, but it
  // must not bind to a chat whose own start is still pending either. Queue its
  // text into that chat instead, as a send entering now would be: the user has
  // opened it, and with no issuing chat no draft save keeps the text. Opening
  // the chat may have put its own draft in the composer, so clear the composer
  // only while it still shows this text. (Slash sends carry no files.)
  if(typeof _sendInProgressFor==='function'&&_sendInProgressFor(S.session.session_id)){
    const _heldSid=S.session.session_id;
    const _heldModel=_chatPayloadModelState();
    // /moa and bundle commands have replaced `text` by now. Queue the command
    // as typed (the snapshot taken before any rewrite), so the drain runs it as
    // a command and the comparison below matches what the composer shows. Keep
    // this send's continuation token on the entry, as the entry queue does, so
    // the drain re-posts it as a continuation.
    const _heldText=_failedSendDraftText;
    const _heldEntry={text:_heldText,files:[],model:_heldModel.model,model_provider:_heldModel.model_provider,profile:S.activeProfile||'default'};
    if(_goalContinuationId) _heldEntry.goal_continuation_id=_goalContinuationId;
    queueSessionMessage(_heldSid,_heldEntry);
    const _msgEl=$('msg');
    if(_msgEl&&_msgEl.value.trim()===_heldText){
      // The chat's saved draft may hold this same text, and it is in the queue
      // now, so retire that copy too: otherwise removing the entry and reloading
      // brings it back. Clear it only if the server draft still equals this text
      // (compare-and-clear), never unconditionally: while the chat is still
      // loading, the textarea can show this text before the chat's own,
      // different draft is restored, and that draft must be kept.
      const _heldDraftText=_msgEl.value;
      if(typeof _clearComposerDraftIfUnchanged==='function'){
        const _heldDraftRev=typeof _composerDraftRevision==='function'?_composerDraftRevision(_heldSid):0;
        void _clearComposerDraftIfUnchanged(_heldSid,_heldDraftText,[],_heldDraftRev);
      }
      _msgEl.value=''; autoResize(); hideCmdDropdown();
    }
    updateQueueBadge(_heldSid);
    showToast(`Queued: "${_heldText.slice(0,40)}${_heldText.length>40?'…':''}"`,2000);
    return;
  }

  const activeSid=S.session.session_id;
  _sendInProgressSid=activeSid;
  _sendLockSid=activeSid;
  // #9237: the uploads and forced-skill directive below can await while the
  // user switches chats. Keep the issuing chat's transcript and payload
  // context so its turn neither lands in nor borrows from the chat on screen.
  const _ownerMessages=Array.isArray(S.messages)?S.messages:[];
  const _ownerModelState=_chatPayloadModelState();
  const _ownerWorkspace=S.session.workspace;
  const _ownerTitle=S.session.title;
  const _ownerHadMessages=!!(_ownerMessages.length||Number(S.session.message_count)>0
    ||Number(S.session.visible_message_count)>0);
  const _ownerProfile=S.activeProfile||S.session.profile||'default';

  // Salvage of #4750 (@harryazj): capture the composer text and clear the
  // textarea NOW — immediately after capture and BEFORE the uploadPendingFiles()
  // / forced-skill-directive awaits below. send() re-reads the LIVE composer when
  // it is re-entered while a send is in flight (the _sendInProgress guard at the
  // top of this function reads _composerTextWithPendingSelections()). If we
  // cleared only after the async work — as the pre-fix code did, down at the
  // _clearComposerDraft site — a re-entrant/interrupt-mode send during the upload
  // window would read the still-populated DOM and double-submit the same message.
  // _submittedDraftTextForClear is the sole authority for the send-time draft
  // signature from here down; no code path below re-reads $('msg').value on the
  // happy path.
  const _submittedDraftTextForClear=$('msg').value||'';
  _inflightSubmittedText=_submittedDraftTextForClear;
  // Keep the prompt VISIBLE instead of clearing it here. Clearing
  // immediately made the user's text vanish for the seconds the turn took to be
  // drawn in the stream, which reads as "my prompt was lost". It is cleared in
  // the optimistic pass below, once the provisional row is actually drawn. No
  // sending tint (Joe 2026-12-21): with response speed improved, the yellow
  // flash is no longer needed as in-flight feedback.
  const _composerEl=$('msg');

  // #5912 gate CORE fix: snapshot the pending files that belong to THIS send
  // BEFORE the await, and upload exactly that snapshot. Otherwise a re-entrant /
  // interrupt-mode send during the upload window inherits the still-live
  // S.pendingFiles and later re-uploads the first send's attachment. Detach the
  // snapshot from S.pendingFiles now so files staged AFTER this point belong to
  // the next send only.
  const _submittedFiles=[...(S.pendingFiles||[])];
  const _submittedDraftFilesForClear=[..._submittedFiles];
  S.pendingFiles=[];
  if(typeof renderTray==='function')renderTray();

  // #5912 gate SILENT fix: clear the PERSISTED draft here — alongside the
  // textarea clear, BEFORE any await — so a new draft typed during the upload
  // window is not clobbered by a delayed text:'' post. Keep the promise so the
  // #5472 failed-send restore can chain its re-persist after this clear resolves.
  let _composerDraftClearPromise=null;
  if (activeSid && typeof _clearComposerDraft === 'function') _composerDraftClearPromise=_clearComposerDraft(activeSid,_submittedDraftTextForClear,_submittedDraftFilesForClear);

  setComposerStatus(_submittedFiles.length?'Uploading…':'');
  let uploaded=[];
  try{uploaded=await uploadPendingFiles({files:_submittedFiles, sessionId:activeSid, clearPending:false});}
  catch(e){if(!text){setComposerStatus(`Upload error: ${e.message}`);if(_inflightSubmittedText===_submittedDraftTextForClear)_inflightSubmittedText=null;return;}}
  // Clear the uploading status now that upload is done — if we don't clear here
  // it stays visible for the entire duration of the agent stream, since
  // setComposerStatus('') is only called in setBusy(false), not setBusy(true).
  setComposerStatus('');

  const uploadedNames=uploaded.map(u=>u.name||u);
  const uploadedPaths=uploaded.map(u=>u&&u.path?u.path:(u&&u.name?u.name:(u&&u.filename?u.filename:u)));
  let msgText=text;
  if(uploaded.length&&!msgText)msgText=`I've uploaded ${uploaded.length} file(s): ${uploadedPaths.join(', ')}`;
  else if(uploaded.length)msgText=`${text}\n\n[Attached files: ${uploadedPaths.join(', ')}]`;
  if(_forcedSkillDirectivePending){
    const _pending=_forcedSkillDirectivePending;
    if(!_pending.sessionId||_pending.sessionId===activeSid){
      const _directivePayload = await _pending.promise;
      if(_forcedSkillDirectivePending===_pending)_forcedSkillDirectivePending = null;
      if(_directivePayload){
        const _directive = typeof _directivePayload==='string'
          ? _directivePayload
          : String(_directivePayload.directive||'').trim();
        const _forcedSkillName = typeof _directivePayload==='string'
          ? ''
          : String(_directivePayload.name||'').trim();
        const _forcedSkillContent = typeof _directivePayload==='string'
          ? ''
          : String(_directivePayload.content||'').trim();
        const _forcedSkillBlock = _forcedSkillName&&_forcedSkillContent
          ? `[FORCED SKILL CONTEXT: ${_forcedSkillName}]\n${_forcedSkillContent}\n[/FORCED SKILL CONTEXT]`
          : '';
        msgText=`${_directive}${_forcedSkillBlock?`\n\n${_forcedSkillBlock}`:''}\n\n${msgText||''}`.trim();
      }
    }
  }
  if(!msgText){setComposerStatus('Nothing to send');if(_inflightSubmittedText===_submittedDraftTextForClear)_inflightSubmittedText=null;return;}
  // Composer textarea + persisted draft were already captured and cleared
  // immediately after capture (above, salvage of #4750 + #5912 gate fix) to close
  // the re-entrant double-send race AND avoid clobbering a draft typed during the
  // upload window. _composerDraftClearPromise / _submittedDraftFilesForClear are
  // set there; nothing to re-declare here.
  const displayText=_slashDisplayTextOverride||text||(uploaded.length?`Uploaded: ${uploadedNames.join(', ')}`:'(file upload)');
  const userMsg={role:'user',content:displayText,attachments:uploaded.length?uploadedNames:undefined,_ts:Date.now()/1000,_pending:true};
  // #7882 (greptile round-4 P2): visible-length of the transcript BEFORE the
  // optimistic push — the local tail the server could already know. Passed to
  // every upsertActiveSessionForLocalTurn call of this send so the visible-count
  // bump is exactly the rows this send added (idempotent across the updater's
  // multiple passes, and correct when only a paginated tail is loaded). Same
  // hidden-row rule as the updater in sessions.js.
  let _localVisibleBeforePush=null;
  let optimisticMessages;
  // #9237: only the issuing chat may show its optimistic turn. If the user
  // switched chats during the awaits above, the else branch below keeps the
  // turn in that chat's INFLIGHT state and leaves the pane alone.
  const _ownerOnScreenBeforeStart=_isSessionCurrentPane(activeSid);
  let _stillOnScreen=_ownerOnScreenBeforeStart;
  if(_ownerOnScreenBeforeStart){
  _localVisibleBeforePush=(Array.isArray(S.messages)?S.messages:[]).filter(m=>m&&m.role&&m._source!=='delegation_wakeup').length;
  S.toolCalls=[];  // clear tool calls from previous turn
  clearLiveToolCards();  // clear any leftover live cards from last turn
  try{
    S.messages.push(userMsg);
    // Immediate feedback BEFORE the expensive full reconciliation.
    // renderMessages() reconciles EVERY message in the session to compute the
    // visible window even though only ~6 rows are in the DOM — measured
    // 763ms cold / 639ms warm at ~1000 messages. Running it first left the
    // screen frozen 1.2-1.7s after Return (POST dispatch 1233ms, user row
    // 1247ms, red button 1721ms). Flipping the button red first is the
    // feedback the user needs while the turn is admitted; it costs ~11ms.
    try{ setBusy(true); }catch(_busyErr){ S.busy=true; if(typeof updateSendBtn==='function'){ try{ updateSendBtn(); }catch(_e2){} } }
    // Joe's tail rule: if the reader is on the tail, the only way to lose
    // it is a manual scroll. The provisional append and the post-yield
    // re-pin both check the CURRENT pin state, so a manual scroll during
    // the paint yield is never overridden.
    _appendProvisionalUserRow(userMsg);
    // Let the browser PAINT the red button + provisional row before the
    // expensive reconciliation blocks the main thread. Without this yield the row
    // is appended and stripped inside one synchronous task and never painted, so
    // Return gives no instant feedback (greptile P2 #4995485853).
    await _yieldToPaint();
    // Greptile P1: the paint yield lets the user switch chats. Recheck
    // ownership — if the original chat is no longer on screen, skip the
    // pane render/clear/re-pin (the send itself still proceeds below).
    _stillOnScreen=(typeof _isSessionCurrentPane==='function') ? _isSessionCurrentPane(activeSid) : true;
    // Re-check the pin AFTER the yield — a manual scroll during the
    // paint wait must not be overridden by the re-pin.
    const _stillPinned=(typeof _scrollPinned!=='undefined'&&_scrollPinned)
      && (typeof _messageUserUnpinned==='undefined'||!_messageUserUnpinned);
    if(_stillOnScreen){
      renderMessages();
      _stripProvisionalUserRows();
      if(_stillPinned && typeof _setMessageScrollToBottom==='function'){
        try{ _setMessageScrollToBottom(true); }catch(_e){}
      }
    }
    // The prompt is now drawn in the stream — only now is it safe to clear the
    // composer. Clearing earlier made the text vanish for seconds.
    if(_composerEl&&_stillOnScreen){
      // Clear only the UNCHANGED submitted draft. The textarea stays editable
      // through uploadPendingFiles()/the forced-skill lookup, so the user can type
      // a newer draft while files upload; that newer draft belongs to the next send
      // and must not be erased (greptile P1 #4995485848). If they appended to the
      // submitted text keep just the new part; if they replaced it keep their text.
      // Reset the sending tint defensively (the tint itself was removed,
      // Joe 2026-12-21) so the composer never carries a stale background.
      const _currentDraftVal=_composerEl.value||'';
      _composerEl.style.background=''; _composerEl.style.color='';
      if(_currentDraftVal===_submittedDraftTextForClear){
        _composerEl.value='';
      }else if(_submittedDraftTextForClear&&_currentDraftVal.startsWith(_submittedDraftTextForClear)){
        _composerEl.value=_currentDraftVal.slice(_submittedDraftTextForClear.length);
      }
      if(typeof autoResize==='function')autoResize();
    }
    if(_inflightSubmittedText===_submittedDraftTextForClear)_inflightSubmittedText=null;
    if(_stillOnScreen&&S.session&&!S.session.pending_started_at) S.session.pending_started_at=Date.now()/1000;
    if(_stillOnScreen){
      if(typeof ensureLiveWorklogShell==='function') ensureLiveWorklogShell();
      else appendThinking('',{pending:true});
    }
    // First optimistic pass: make the local user turn visible before /api/chat/start
    // can save pending state on the server.
    _runOptionalPreStartUiStep('upsertActiveSessionForLocalTurn.initial', ()=>{
      if(_stillOnScreen&&typeof upsertActiveSessionForLocalTurn==='function'){
        upsertActiveSessionForLocalTurn({title:displayText.slice(0,64),messageCount:S.messages.length,timestampMs:Date.now(),localVisibleBeforePush:_localVisibleBeforePush});
      }
    });
    optimisticMessages=[...(_stillOnScreen?S.messages:_ownerMessages)];
    INFLIGHT[activeSid]={messages:optimisticMessages,uploaded:uploadedNames,toolCalls:[]};
    if(typeof saveInflightState==='function'){
      saveInflightState(activeSid,{streamId:null,messages:INFLIGHT[activeSid].messages,uploaded:uploadedNames,toolCalls:[]});
    }
    _runOptionalPreStartUiStep('renderSessionListFromCache.initial', ()=>{
      if(_stillOnScreen&&typeof renderSessionListFromCache==='function') renderSessionListFromCache();
    });
    if(_stillOnScreen)_runOptionalPreStartUiStep('startApprovalPolling.prestart', ()=>startApprovalPolling(activeSid));
    if(_stillOnScreen)_runOptionalPreStartUiStep('startClarifyPolling.prestart', ()=>startClarifyPolling(activeSid));
    if(_stillOnScreen)_runOptionalPreStartUiStep('fetchYoloState.prestart', ()=>_fetchYoloState(activeSid));  // sync YOLO pill with backend state
    if(_stillOnScreen) S.activeStreamId = null;  // will be set after stream starts
    if(_stillOnScreen)_runOptionalPreStartUiStep('updateSendBtn.prestart', ()=>{
      if(typeof updateSendBtn==='function') updateSendBtn();
    });

    // Set provisional title from user message immediately so session appears
    // in the sidebar right away with a meaningful name. /api/chat/start persists
    // the server-side provisional title and may refine this optimistic text.
    if(_stillOnScreen&&S.session&&(S.session.title==='Untitled'||!S.session.title)){
      const provisionalTitle=displayText.slice(0,64);
      _runOptionalPreStartUiStep('applySessionTitleUpdate.provisional', ()=>{
        applySessionTitleUpdate(activeSid, provisionalTitle, {force:true, rememberProvisional:true});
      });
      _runOptionalPreStartUiStep('upsertActiveSessionForLocalTurn.provisional', ()=>{
        if(typeof upsertActiveSessionForLocalTurn==='function'){
          // Second optimistic pass: carry the provisional title into the cached row
          // without re-fetching /api/sessions before pending state exists server-side.
          upsertActiveSessionForLocalTurn({title:provisionalTitle,messageCount:S.messages.length,timestampMs:Date.now(),localVisibleBeforePush:_localVisibleBeforePush});
        }
      });
    } else if(_stillOnScreen&&typeof upsertActiveSessionForLocalTurn==='function'){
      _runOptionalPreStartUiStep('upsertActiveSessionForLocalTurn.titled', ()=>{
        upsertActiveSessionForLocalTurn({title:S.session&&S.session.title||displayText.slice(0,64),messageCount:S.messages.length,timestampMs:Date.now(),localVisibleBeforePush:_localVisibleBeforePush});
      });
    } else if(_stillOnScreen){
      _runOptionalPreStartUiStep('renderSessionListFromCache.prestart', ()=>{
        renderSessionListFromCache();  // ensure it's visible even if already titled
      });
    }
  }catch(preStartError){
    // The user turn must reach /api/chat/start even if local optimistic UI
    // bookkeeping (render cache, storage quota, sidebar reconciliation, etc.)
    // throws. Otherwise the pane can show a user bubble + spinner while the
    // backend never receives the turn.
    const message=preStartError&&preStartError.message?preStartError.message:String(preStartError||'unknown error');
    try{console.warn('[webui] pre-start optimistic UI failed; continuing to /api/chat/start', message);}catch(_){ }
    const _catchMessages=_stillOnScreen?S.messages:_ownerMessages;
    if(!_catchMessages.includes(userMsg)) _catchMessages.push(userMsg);
    optimisticMessages=[..._catchMessages];
    INFLIGHT[activeSid]={messages:optimisticMessages,uploaded:uploadedNames,toolCalls:[]};
    if(_stillOnScreen){ try{setBusy(true);}catch(_){S.busy=true;} }
    if(_stillOnScreen&&S.session&&!S.session.pending_started_at) S.session.pending_started_at=Date.now()/1000;
    if(_stillOnScreen) S.activeStreamId=null;
    if(_stillOnScreen&&typeof ensureLiveWorklogShell==='function') ensureLiveWorklogShell();
  }
  }else{
    // Off screen: loadSession() shows this turn from INFLIGHT on return.
    optimisticMessages=[..._ownerMessages,userMsg];
    INFLIGHT[activeSid]={messages:optimisticMessages,uploaded:uploadedNames,toolCalls:[]};
    _runOptionalPreStartUiStep('saveInflightState.offscreen', ()=>{
      if(typeof saveInflightState==='function') saveInflightState(activeSid,{streamId:null,messages:optimisticMessages,uploaded:uploadedNames,toolCalls:[]});
    });
  }

  // Start the agent via POST, get a stream_id back
  let streamId;
  let postStartData;
  let modelStateForPostStart;
  let explicitPickForPostStart;
  try{
    const _modelState=_stillOnScreen?_chatPayloadModelState():_ownerModelState;
    modelStateForPostStart=_modelState;
    const _pendingPick=(typeof _readPendingSessionModel==='function')
      ? _readPendingSessionModel(activeSid)
      : null;
    const _pendingPickMatch=_pendingPick
      && _pendingPick.model===_modelState.model
      && String(_pendingPick.model_provider||'')===String(_modelState.model_provider||'');
    // #7435: one Idempotency-Key per Send. Guarded like the other helpers send() calls,
    // so harnesses that cut send() alone still run.
    const _chatStartHeaders=(typeof _chatStartRequestHeaders==='function'&&typeof _newChatStartIdempotencyKey==='function')
      ?_chatStartRequestHeaders(_newChatStartIdempotencyKey()):null;
    // ── Persisted cross-provider pick (#3737 follow-up) ──
    // The onchange marker is consumed after the first send, so subsequent sends
    // lose explicit_model_pick and the server "repairs" the model back to the
    // profile default.  When the session has a non-default model from a different
    // provider than the profile's active provider, treat every send as explicit
    // so the server honors the user's choice across the entire conversation.
    const _defaultModel=(typeof window!=='undefined' && window._defaultModel)||'';
    const _activeProvider=(typeof window!=='undefined' && window._activeProvider)||null;
    const _isCrossProviderPick = _modelState.model
      && _modelState.model_provider
      && _defaultModel
      && _activeProvider
      && _modelState.model !== _defaultModel
      && String(_modelState.model_provider||'') !== String(_activeProvider||'');
    const _explicitPick = _pendingPickMatch || _isCrossProviderPick;
    // Consume the pending explicit-pick marker for THIS send only. The marker is
    // recorded on modelSelect.onchange and intentionally kept (not cleared on
    // session-update) so it survives the normal pick→update→send flow; clear it here
    // once read so a later send of an unchanged dropdown isn't treated as an explicit
    // pick. (#3739/#3737, Codex catch)
    if(_pendingPickMatch && typeof _clearPendingSessionModel==='function') _clearPendingSessionModel(activeSid);
    explicitPickForPostStart=_explicitPick;
    const startData=await api('/api/chat/start',{method:'POST',body:JSON.stringify({
      session_id:activeSid,message:msgText,
      // S.session.model remains authoritative; the helper only resolves a
      // matching provider fallback for the same outgoing model.
      model:_modelState.model,workspace:_stillOnScreen?S.session.workspace:_ownerWorkspace,
      model_provider:_modelState.model_provider,
      profile:_stillOnScreen?(S.activeProfile||S.session.profile||'default'):_ownerProfile,
      explicit_model_pick:_explicitPick||undefined,
      attachments:uploaded.length?uploaded:undefined,
      moa_config:_pendingMoaConfig?true:undefined,
      // #7855: the admission token for a continuation being drained from the
      // queue (kept through edits/combines/late sends). Bound to THIS send
      // invocation, so it is absent on a genuine user turn — which is exactly
      // the #6885 distinction — and a concurrent drain can never supply it.
      // Round 9 (MUST-FIX 2): post `||''`, never `||undefined`. JSON.stringify
      // drops undefined keys, which made a current client's genuine turn and a
      // pre-upgrade tab's turn byte-identical on the wire — a key-presence
      // legacy path on the server would then have admitted every genuine turn
      // (#6885 again). The explicit empty string keeps the key present so the
      // server can tell "genuine turn" from "pre-upgrade tab that must still
      // get marker admission".
      goal_continuation_id:_goalContinuationId||''
    }),...(_chatStartHeaders?{headers:_chatStartHeaders,inFlightRetryMs:120000}:{})});
    _pendingMoaConfig=null;
    postStartData = startData;
  }catch(e){
    const errMsg=String((e&&e.message)||'');
    // #9237: the user switched chats while /api/chat/start was in flight. The
    // failure belongs to activeSid: settle its optimistic state by id and keep
    // the text as its draft, as master does (none for a deleted chat). Never clear, navigate or annotate the chat now
    // on screen. A chat that is still running takes master's queue-and-reload
    // branch below instead, on screen or not.
    if(!_isSessionCurrentPane(activeSid)&&!/session already has an active stream/i.test(errMsg)){
      delete INFLIGHT[activeSid];
      if(typeof clearInflightState==='function') clearInflightState(activeSid);
      if(typeof clearOptimisticSessionStreaming==='function') clearOptimisticSessionStreaming(activeSid);
      const deleted=!!(e&&e.status===404);
      // A compression rotation is no exception: the text is restored for
      // activeSid exactly as on master (the server keeps a compressed chat's
      // draft with its continuation). Its notice does not claim where the text
      // was saved, because that continuation may already hold a draft.
      let rotated=false;
      try{
        const body=e&&e.status===409?JSON.parse(e.body||'{}'):null;
        rotated=!!(body&&body.code==='session_rotated');
      }catch(_){ }
      if(!deleted) _restoreComposerDraftAfterFailedSend(_failedSendDraftText, _failedSendFilesSnapshot, activeSid, _composerDraftClearPromise, _goalContinuationId);
      const owner=_sendOwnerLabel(_ownerTitle);
      if(_sendOwnerIsNewChat(_ownerTitle,_ownerHadMessages)) showToast(t('send_offscreen_new_chat'),null,'error');
      else{
        const reason=(errMsg||'request failed').replace(/[\s.]+$/,'');
        showToast(deleted?t('send_offscreen_deleted',owner)
          :t(rotated?'send_offscreen_failed_rotated':'send_offscreen_failed',owner,reason),null,'error');
      }
      if(typeof renderSessionList==='function') void renderSessionList();
      return;
    }
    // If /api/chat/start returns 404, the session was deleted server-side
    // (its sidecar is gone) while GET kept returning a CLI stub (#2782). Strip
    // the stale /session/<id> URL and clear localStorage so a reload does not
    // re-inject the dead id via _sessionIdFromLocation(), then reset to the
    // empty state instead of pushing a confusing error bubble into the chat.
    if(e&&e.status===404){
      try{ localStorage.removeItem('hermes-webui-session'); }catch(_){ }
      try{
        if(typeof _appRootPath==='function') history.replaceState(null,'',_appRootPath());
        else history.replaceState(null,'',window.location.pathname.replace(/\/session\/[^/]+/,'')+window.location.search);
      }catch(_){ }
      delete INFLIGHT[activeSid];
      if(typeof clearInflightState==='function') clearInflightState(activeSid);
      stopApprovalPolling();
      stopClarifyPolling();
      if(!_approvalSessionId || _approvalSessionId===activeSid) hideApprovalCard(true);
      if(!_clarifySessionId || _clarifySessionId===activeSid) hideClarifyCard(true, 'terminal');
      removeThinking();
      S.session=null;S.messages=[];
      // The tray renders from S.todos whenever the todoStateMeta sentinel is
      // present (_currentTodos in ui.js), so clearing the session alone left the
      // deleted conversation's tasks on screen over an empty transcript. Drop
      // the snapshot exactly like the other session-clearing paths do
      // (clearConversation, deleteSession): hydrate against a null session,
      // which resets S.todos/S.todoStateMeta and reschedules the tray paint.
      if(typeof _hydrateTodosFromSession==='function') _hydrateTodosFromSession(null);
      if(typeof _syncProviderQuotaForActiveContext==='function') _syncProviderQuotaForActiveContext();
      setBusy(false);setComposerStatus('');
      if(typeof clearOptimisticSessionStreaming==='function') clearOptimisticSessionStreaming(activeSid);
      if(typeof renderMessages==='function') renderMessages();
      if($('emptyState')) $('emptyState').style.display='';
      if($('msgInner')) $('msgInner').innerHTML='';
      if(typeof renderSessionList==='function') void renderSessionList();
      return;
    }
    if(await _recoverCompressedSend(e,activeSid,_failedSendDraftText,_failedSendFilesSnapshot,_composerDraftClearPromise,_goalContinuationId)) return;
    const conflictActiveStream=/session already has an active stream/i.test(errMsg);
    if(conflictActiveStream){
      delete INFLIGHT[activeSid];
      if(typeof clearInflightState==='function') clearInflightState(activeSid);
      stopApprovalPolling();
      stopClarifyPolling();
      // Keep the user's attempted turn by queueing it for after the current run.
      const _retryModelState=_chatPayloadModelState();
      // #7855: a rejected continuation must keep its admission token. Dropping
      // it here turned the retry into an ordinary turn and silently ended the
      // goal loop. Re-read the token from THIS invocation (the rejected POST
      // already consumed the server side), never from a shared slot.
      const _retryContId=_normalizeGoalContinuationId(_goalContinuationId);
      const _retryEntry={text:msgText,files:[],model:_retryModelState.model,model_provider:_retryModelState.model_provider,profile:S.activeProfile||'default'};
      if(_retryContId) _retryEntry.goal_continuation_id=_retryContId;
      queueSessionMessage(activeSid,_retryEntry);
      updateQueueBadge(activeSid);
      showToast('Current session is still running. Reconnected and queued your message.',2600);
      try{
        await loadSession(activeSid);
        setComposerStatus('');
        return;
      }catch(_){
        // Fall through to standard error handling if session reload fails.
      }
    }

    delete INFLIGHT[activeSid];
    stopApprovalPolling();
    stopClarifyPolling();
    // Only hide approval card if it belongs to the session that just finished
    if(!_approvalSessionId || _approvalSessionId===activeSid) hideApprovalCard(true);removeThinking();
    if(!_clarifySessionId || _clarifySessionId===activeSid) hideClarifyCard(true, 'terminal');
    S.messages.push({role:'assistant',content:`**Error:** ${errMsg}`});
    _queueDrainSid=activeSid;renderMessages();setBusy(false);setComposerStatus(`Error: ${errMsg}`);
    // #5472: the send was rejected before the turn was durably started, so the
    // composer text + attachments (cleared at send time) would otherwise be
    // lost. Put back the ORIGINAL captured draft (not the mutated /moa/bundle
    // payload) and re-stage files so the user can re-send without retyping.
    // #7855: a rejected START also never consumed the server's record, so the
    // draft's continuation ID must come back with its text. Restoring only the
    // text made the retry post an empty ID and the continuation became an
    // ordinary turn.
    _restoreComposerDraftAfterFailedSend(_failedSendDraftText, _failedSendFilesSnapshot, activeSid, _composerDraftClearPromise, _goalContinuationId);
    if(typeof clearOptimisticSessionStreaming==='function') clearOptimisticSessionStreaming(activeSid);
    // Reconcile with server truth after immediately clearing the optimistic spinner.
    if(typeof renderSessionList==='function') void renderSessionList();
    return;
  }

  const startData = postStartData || {};
  streamId = postStartData ? postStartData.stream_id : null;
  // #9237: pane writes only while the issuing chat is still on screen. The
  // title, INFLIGHT and session-list bookkeeping below stay keyed by activeSid.
  const _ownerOnScreenAfterStart=_isSessionCurrentPane(activeSid);
  if(_ownerOnScreenAfterStart) S.activeStreamId = streamId;
  // setBusy(true) already ran with activeStreamId=null; refresh now that we
  // have a stream id so the primary button can switch to Stop (see
  // getComposerPrimaryAction).
  if(typeof updateSendBtn==='function') updateSendBtn();
  _runOptionalPostStartUiStep('post-start ui/bookkeeping', ()=>{
    const _modelState=modelStateForPostStart || _chatPayloadModelState();
    const _explicitPick=explicitPickForPostStart;
    if(startData&&startData.title) applySessionTitleUpdate(activeSid, startData.title, {provisionalText:displayText.slice(0,64), rememberProvisional:true});

    if(_ownerOnScreenAfterStart){
    if(startData&&startData.effective_model && S.session){
      const _sentModel=_modelState&&_modelState.model;
      if(_explicitPick && _sentModel && startData.effective_model!==_sentModel && typeof showToast==='function'){
        showToast('Model '+_sentModel+' changed to '+startData.effective_model+' — profile provider mismatch', 5000);
      }
      S.session.model=startData.effective_model;
      S.session.model_provider=startData.effective_model_provider||S.session.model_provider||null;
      localStorage.setItem('hermes-webui-model', startData.effective_model);
      if(typeof _writePersistedModelState==='function') _writePersistedModelState(startData.effective_model,S.session.model_provider||null);
      if($('modelSelect')) _applyModelToDropdown(startData.effective_model, $('modelSelect'),S.session.model_provider||null);
      if(typeof syncTopbar==='function') syncTopbar();
    }else if(startData&&startData.effective_model_provider && S.session){
      S.session.model_provider=startData.effective_model_provider;
      if(typeof _writePersistedModelState==='function') _writePersistedModelState(S.session.model||'',S.session.model_provider||null);
      if($('modelSelect')&&typeof _applyModelToDropdown==='function') _applyModelToDropdown(S.session.model||'', $('modelSelect'), S.session.model_provider||null);
      if(typeof syncModelChip==='function') syncModelChip();
      if(typeof syncTopbar==='function') syncTopbar();
    }

    if(S.session&&typeof startData.pending_started_at==='number'){
      S.session.pending_started_at=startData.pending_started_at;
    }
    if(typeof ensureLiveWorklogShell==='function') ensureLiveWorklogShell();
    else if(typeof appendThinking==='function') appendThinking('',{pending:true});
    // setBusy(true) already ran with activeStreamId=null; refresh now that we
    // have a stream id so the primary button can switch to Stop (see
    // getComposerPrimaryAction).
    if(typeof updateSendBtn==='function') updateSendBtn();
    if(S.session&&S.session.session_id===activeSid){
      S.session.active_stream_id = streamId;
    }
    if(S.session&&S.session.session_id===activeSid&&typeof showLiveRunStatus==='function'){
      const _startedAt=typeof startData?.pending_started_at==='number'
        ? startData.pending_started_at
        : (S.session.pending_started_at||Date.now()/1000);
      showLiveRunStatus(activeSid,{startedAt:_startedAt});
    }
    if(typeof upsertActiveSessionForLocalTurn==='function'){
      // Third optimistic pass: stream_id is now known, so the row can reconcile
      // against real active-stream metadata before the background refresh lands.
      upsertActiveSessionForLocalTurn({title:S.session&&S.session.title||displayText.slice(0,64),messageCount:S.messages.length,timestampMs:Date.now(),localVisibleBeforePush:_localVisibleBeforePush});
    }
    }
    if(!INFLIGHT[activeSid]){
      INFLIGHT[activeSid]={messages:optimisticMessages,uploaded:uploadedNames,toolCalls:[]};
    }
    const currentInflight=INFLIGHT[activeSid];
    markInflight(activeSid, streamId);
    if(typeof saveInflightState==='function'){
      saveInflightState(activeSid,{streamId,messages:currentInflight.messages||optimisticMessages,uploaded:uploadedNames,toolCalls:currentInflight.toolCalls||[]});
    }
    // Refresh session list so background streaming indicators appear immediately for the
    // session that was just started and any others that may already be running.
    if(typeof renderSessionList === 'function') {
      void renderSessionList();
    }
  });

  // Open SSE stream and render tokens live. #9237: only for the chat on
  // screen; attachLiveStream() closes every other live stream (#2313), so an
  // off-screen sender would cut the viewed chat's SSE. Mark it instead so
  // loadSession() reattaches when the user returns.
  if(_ownerOnScreenAfterStart) attachLiveStream(activeSid, streamId, uploadedNames);
  else if(INFLIGHT[activeSid]){ INFLIGHT[activeSid].streamId=streamId; INFLIGHT[activeSid].reattach=true; }

  }finally{
    // #9498: release only this invocation's lock. If it stepped aside for
    // another chat it is parked, and the pair belongs to that chat's send.
    if(_sendLockSid&&_sendInProgressSid!==_sendLockSid) _parkedSendSids.delete(_sendLockSid);
    else{ _sendInProgress=false; _sendInProgressSid=null; }
  }
}

async function startRegeneration(sessionId, regenerationRevision){
  const sid=String(sessionId||'');
  if(!sid||!regenerationRevision||!S.session||S.session.session_id!==sid)return;
  const snapshot=Array.isArray(S.messages)?S.messages.slice():[];
  let assistantIndex=-1;
  let userIndex=-1;
  for(let i=snapshot.length-1;i>=0;i--){
    if(assistantIndex<0&&snapshot[i]?.role==='assistant'){assistantIndex=i;continue;}
    if(assistantIndex>=0&&snapshot[i]?.role==='user'){userIndex=i;break;}
  }
  if(userIndex<0)return;
  const retained=Object.assign({},snapshot[userIndex],{_pending:true});
  S.messages=snapshot.slice(0,userIndex+1);
  S.messages[userIndex]=retained;
  renderMessages();setBusy(true);
  if(typeof ensureLiveWorklogShell==='function')ensureLiveWorklogShell();
  else if(typeof appendThinking==='function')appendThinking('',{pending:true});
  try{
    const _chatStartHeaders=(typeof _chatStartRequestHeaders==='function'&&typeof _newChatStartIdempotencyKey==='function')
      ?_chatStartRequestHeaders(_newChatStartIdempotencyKey()):null;
    const response=await api('/api/chat/start',{method:'POST',body:JSON.stringify({
      session_id:sid,regenerate:true,regeneration_revision:regenerationRevision
    }),...(_chatStartHeaders?{headers:_chatStartHeaders,inFlightRetryMs:120000}:{})});
    if(!S.session||S.session.session_id!==sid)return;
    const streamId=response&&response.stream_id;
    if(!streamId)throw new Error('Regeneration did not start a stream.');
    S.activeStreamId=streamId;
    S.session.active_stream_id=streamId;
    S.session.regeneration_revision=null;
    if(typeof response.pending_started_at==='number')S.session.pending_started_at=response.pending_started_at;
    if(response.title&&typeof applySessionTitleUpdate==='function')applySessionTitleUpdate(sid,response.title);
    if(!INFLIGHT[sid])INFLIGHT[sid]={messages:S.messages.slice(),uploaded:[],toolCalls:[]};
    markInflight(sid,streamId);
    if(typeof saveInflightState==='function')saveInflightState(sid,{streamId,messages:S.messages.slice(),uploaded:[],toolCalls:[]});
    if(typeof showLiveRunStatus==='function')showLiveRunStatus(sid,{startedAt:S.session.pending_started_at||Date.now()/1000});
    if(typeof updateSendBtn==='function')updateSendBtn();
    if(typeof renderSessionList==='function')void renderSessionList();
    attachLiveStream(sid,streamId,[]);
  }catch(error){
    if(S.session&&S.session.session_id===sid){
      S.messages=snapshot;delete INFLIGHT[sid];
      if(typeof clearInflightState==='function')clearInflightState(sid);
      removeThinking();renderMessages();setBusy(false);setComposerStatus('');
    }
    throw error;
  }
}

const LIVE_STREAMS={};
const _STREAM_NOTIFICATION_BACKGROUND={};

// #4416: track whether the tab was hidden at ANY point during a live stream, so
// the response-complete notification fires for a backgrounded tab even when
// Chromium throttles the background-tab SSE and delivers the `done` event LATE
// (after the user returns, when document.hidden already reads false). Each entry
// is STREAM-OWNED ({streamId, wasHidden}) so a stale entry left by a non-`done`
// terminal path (apperror/cancel/stream-error/reconnect-no-active) can never be
// mis-attributed to a later stream for the same session id — a reconnect only
// keeps the prior state when the streamId matches. One idempotent
// visibilitychange listener (never leaks) flips wasHidden on all active entries.
const _STREAM_WAS_HIDDEN={};
let _streamHiddenTrackerBound=false;
function _bindStreamHiddenTracker(){
  if(_streamHiddenTrackerBound||typeof document==='undefined'||typeof document.addEventListener!=='function') return;
  _streamHiddenTrackerBound=true;
  document.addEventListener('visibilitychange',()=>{
    if(document.hidden){ for(const k in _STREAM_WAS_HIDDEN){ const e=_STREAM_WAS_HIDDEN[k]; if(e) e.wasHidden=true; } }
  });
}
function _clearStreamHidden(sid, streamId){
  // Clear only when we own the current stream's entry (or unconditionally when
  // streamId is omitted). Prevents a terminal path for an old stream from wiping
  // a newer stream's tracker.
  if(!sid) return;
  const e=_STREAM_WAS_HIDDEN[sid];
  if(!e) return;
  if(streamId&&e.streamId&&e.streamId!==streamId) return;
  delete _STREAM_WAS_HIDDEN[sid];
}
function _clearStreamNotificationBackground(sid, streamId){
  if(!sid) return;
  const e=_STREAM_NOTIFICATION_BACKGROUND[sid];
  if(!e) return;
  if(streamId&&e.streamId&&e.streamId!==streamId) return;
  delete _STREAM_NOTIFICATION_BACKGROUND[sid];
}
function _shouldForceCompletionNotification(sid, streamId){
  const hiddenEntry=_STREAM_WAS_HIDDEN[sid];
  const backgroundEntry=_STREAM_NOTIFICATION_BACKGROUND[sid];
  const wasHidden=!!(hiddenEntry&&hiddenEntry.wasHidden);
  const wasBackgrounded=!!(backgroundEntry&&backgroundEntry.wasBackgrounded);
  _clearStreamHidden(sid, streamId);
  _clearStreamNotificationBackground(sid, streamId);
  return wasHidden||wasBackgrounded;
}

function closeLiveStream(sessionId, streamId, source, reconnecting=false){
  const live=LIVE_STREAMS[sessionId];
  if(!live) return;
  if(streamId&&live.streamId!==streamId) return;
  if(source&&live.source!==source) return;
  if(typeof live.dispose==='function') live.dispose(reconnecting);
  if(typeof live.cancelIdleRecovery==='function') live.cancelIdleRecovery();
  // Snapshot the current live-turn DOM BEFORE tearing the stream down. The
  // per-event snapshot (snapshotLiveTurn) only fires on content/tool_complete
  // SSE events, so switching away during a quiet window (mid tool-exec, silent
  // thinking) would leave a stale-or-absent snapshot — on switch-back
  // restoreLiveTurnHtmlForSession() then fails and loadSession()'s fallback
  // rebuilds with an EMPTY appendThinking(), permanently losing the streamed
  // thinking/tool content (only the elapsed clock survives). Capturing here
  // guarantees switch-back restores the exact state shown at switch-away. (#3668)
  if(typeof snapshotLiveTurnHtmlForSession==='function') snapshotLiveTurnHtmlForSession(sessionId);
  // Stop the live footer timer/status for the pane that is being detached; the
  // reattach path will rebuild it from INFLIGHT/server state if the user returns.
  if(typeof _clearLiveRunStatusTimer==='function') _clearLiveRunStatusTimer(sessionId);
  if(typeof hideLiveRunStatus==='function') hideLiveRunStatus(sessionId);
  try{if(live.source&&live.source.readyState!==2)live.source.close();}catch(_){ }
  delete LIVE_STREAMS[sessionId];
  _resumeSessionStreamAfterLiveChat(sessionId);
  // closeLiveStream() is called during session-switch teardown for any session
  // the user is no longer viewing. The stream is still active on the server,
  // so mark the in-memory INFLIGHT entry for reattach — otherwise
  // loadSession() returning to this session skips the reattach branch
  // (`INFLIGHT.reattach` was only set by the storage-load path) and the SSE
  // is never reopened. The user then sees no streamed tokens until the LLM
  // finishes and a metadata refresh swaps in the final reply.
  // If the stream is terminating cleanly, _clearOwnerInflightState() has
  // already deleted INFLIGHT[sessionId], so this is a safe no-op.
  if(INFLIGHT[sessionId]){
    INFLIGHT[sessionId].reattach=true;
    // The browser-side INFLIGHT snapshot is only a compact tail cache. After a
    // session switch it cannot be treated as the full live turn; rebuild from
    // the durable run journal instead so earlier prose/tool rows are not lost.
    INFLIGHT[sessionId].journalReplayFromStart=true;
    if(typeof saveInflightState==='function'){
      saveInflightState(sessionId,{
        streamId:live.streamId||streamId||null,
        messages:INFLIGHT[sessionId].messages||[],
        uploaded:INFLIGHT[sessionId].uploaded||[],
        toolCalls:INFLIGHT[sessionId].toolCalls||[],
        lastAssistantText:INFLIGHT[sessionId].lastAssistantText||'',
        lastReasoningText:INFLIGHT[sessionId].lastReasoningText||'',
        lastRunJournalSeq:INFLIGHT[sessionId].lastRunJournalSeq||0,
        lastRunJournalEventId:INFLIGHT[sessionId].lastRunJournalEventId||'',
        journalReplayFromStart:true,
        currentActivityBurstId:INFLIGHT[sessionId].currentActivityBurstId||0,
        currentLiveSegmentSeq:INFLIGHT[sessionId].currentLiveSegmentSeq||0,
        activityBurstAnchors:Array.isArray(INFLIGHT[sessionId].activityBurstAnchors)?INFLIGHT[sessionId].activityBurstAnchors:[],
      });
    }
  }
}

function closeOtherLiveStreams(activeSid){
  // Keep the live token SSE connection scoped to the conversation pane the user
  // is actually viewing. Background sessions still show running/finished state
  // through the session list and can reattach when selected, but they should not
  // keep one EventSource each and exhaust the browser connection pool (#2313).
  for(const sid of Object.keys(LIVE_STREAMS)){
    if(sid!==activeSid) closeLiveStream(sid);
  }
}

function _dispatchExtensionTurnLifecycle(type,sessionId,streamId,details={}){
  const runtime=typeof window!=='undefined'&&window.HermesExtensionSettings;
  const dispatch=runtime&&runtime._dispatchTurnLifecycle;
  if(typeof dispatch!=='function') return false;
  try{
    return dispatch(type,{sessionId,streamId,...details});
  }catch(error){
    if(typeof console!=='undefined'&&typeof console.error==='function'){
      try{console.error('[Hermes extensions] lifecycle dispatch failed:',error);}catch(_loggingError){ }
    }
    return false;
  }
}

function attachLiveStream(activeSid, streamId, uploaded=[], options={}){
  if(!activeSid||!streamId) return;
  const reconnecting=!!options.reconnecting;
  const _extensionTurnStartedAt=(S.session&&S.session.session_id===activeSid&&Number.isFinite(S.session.pending_started_at))
    ?S.session.pending_started_at
    :Date.now()/1000;
  // #4416: start (or, on reconnect for the SAME stream, keep) tracking whether
  // the tab was hidden during this stream so the done-notification fires for a
  // backgrounded tab. A reconnect with a different streamId re-seeds (the old
  // entry belonged to a prior stream).
  _bindStreamHiddenTracker();
  {
    const _prev=_STREAM_WAS_HIDDEN[activeSid];
    const _keep=reconnecting&&_prev&&_prev.streamId===streamId;
    if(!_keep){
      _STREAM_WAS_HIDDEN[activeSid]={streamId,wasHidden:(typeof document!=='undefined'&&!!document.hidden)};
    }
    const _prevBackground=_STREAM_NOTIFICATION_BACKGROUND[activeSid];
    const _keepBackground=reconnecting&&_prevBackground&&_prevBackground.streamId===streamId;
    if(!_keepBackground){
      _STREAM_NOTIFICATION_BACKGROUND[activeSid]={streamId,wasBackgrounded:_desktopBackgroundedForNotifications};
    }
  }
  if(!INFLIGHT[activeSid]) INFLIGHT[activeSid]={messages:[...S.messages],uploaded:[...uploaded],toolCalls:[]};
  else {
    if(uploaded.length) INFLIGHT[activeSid].uploaded=[...uploaded];
    if(!Array.isArray(INFLIGHT[activeSid].toolCalls)) INFLIGHT[activeSid].toolCalls=[];
  }
  const _priorInflightStreamId=String(INFLIGHT[activeSid].streamId||'');
  if(_priorInflightStreamId&&_priorInflightStreamId!==streamId){
    INFLIGHT[activeSid].lastRunJournalSeq=0;
    INFLIGHT[activeSid].lastRunJournalEventId='';
  }
  INFLIGHT[activeSid].streamId=streamId;
  if(!Array.isArray(INFLIGHT[activeSid].activityBurstAnchors)) INFLIGHT[activeSid].activityBurstAnchors=[];
  if(INFLIGHT[activeSid].currentActivityBurstId===undefined) INFLIGHT[activeSid].currentActivityBurstId=0;
  if(INFLIGHT[activeSid].currentLiveSegmentSeq===undefined) INFLIGHT[activeSid].currentLiveSegmentSeq=0;
  let assistantText='';
  let reasoningText='';
  if(S.session&&S.session.session_id===activeSid&&S.activeStreamId===streamId&&typeof ensureLiveWorklogShell==='function') ensureLiveWorklogShell();
  const existingLive=LIVE_STREAMS[activeSid];
  if(
    existingLive&&existingLive.streamId===streamId&&existingLive.source&&
    // During explicit reconnects, only reuse a proven-open transport. A stale
    // CONNECTING EventSource can survive in page state while the server has no
    // subscriber, which leaves the live pane blank forever.
    (typeof EventSource==='undefined'||
      existingLive.source.readyState===EventSource.OPEN||
      (!reconnecting&&existingLive.source.readyState===EventSource.CONNECTING))
  ){
    // Phase D: restore bottom run status on reattach after the Worklog shell
    // exists. There is no stale transport teardown in this branch.
    if(reconnecting && S.activeStreamId && typeof showLiveRunStatus==='function'){
      const _startedAt=(S.session&&S.session.pending_started_at)||Date.now()/1000;
      showLiveRunStatus(activeSid,{startedAt:_startedAt});
    }
    return;
  }
  closeOtherLiveStreams(activeSid);
  closeLiveStream(activeSid);
  if(!reconnecting&&typeof resetTurnWorkspaceMutations==='function') resetTurnWorkspaceMutations();
  if(!reconnecting&&typeof _resetStreamScrollFollow==='function') _resetStreamScrollFollow();
  // Phase D: restore bottom run status after closeLiveStream(); that helper
  // hides the status while tearing down stale EventSource ownership.
  if(reconnecting && S.activeStreamId && typeof showLiveRunStatus==='function'){
    const _startedAt=(S.session&&S.session.pending_started_at)||Date.now()/1000;
    showLiveRunStatus(activeSid,{startedAt:_startedAt});
  }
  _suspendSessionStreamForLiveChat(activeSid);

  // On reconnect, restore accumulated text from INFLIGHT so we don't lose
  // progress made before the session switch. Without this the closure starts
  // empty and tokens arriving on the new SSE connection append to nothing —
  // the already-rendered content vanishes.
  const _liveInflightAssistantMessages = reconnecting
    ? ((INFLIGHT[activeSid]&&Array.isArray(INFLIGHT[activeSid].messages))
      ? INFLIGHT[activeSid].messages.filter(m=>m&&m.role==='assistant'&&m._live)
      : [])
    : [];
  const _liveInflightAssistant = _liveInflightAssistantMessages.length===1
    ? _liveInflightAssistantMessages[0]
    : null;
  const _fullInflightAssistant = (INFLIGHT[activeSid]&&INFLIGHT[activeSid].lastAssistantText) || '';
  const _joinedInflightSegments = _liveInflightAssistantMessages.length>1
    ? _liveInflightAssistantMessages.map(m=>m&&m.content?String(m.content).trim():'').filter(Boolean).join('\n\n')
    : '';
  const _lastLiveAssistant = reconnecting
    ? (_liveInflightAssistantMessages.length>1
      ? (_fullInflightAssistant || _joinedInflightSegments)
      : (_liveInflightAssistant
        ? (_fullInflightAssistant || _liveInflightAssistant.content || '')
        : _fullInflightAssistant))
    : '';
  const _lastLiveReasoning = reconnecting
    ? (_liveInflightAssistant&&_liveInflightAssistant.reasoning)
      || (INFLIGHT[activeSid]&&INFLIGHT[activeSid].lastReasoningText)
      || ''
    : '';
  assistantText = _lastLiveAssistant ? _lastLiveAssistant : '';
  reasoningText=_lastLiveReasoning ? _lastLiveReasoning : '';
  let liveReasoningText = reasoningText;
  let visibleInterimSnippets=[];
  let _latestGoalStatus=null;
  let _pendingGoalContinuation=null;
  let assistantRow=null;
  let assistantBody=null;
  // On reconnect with recorded burst anchors, the rendered DOM has multiple
  // live assistant segments — one per anchor plus a tail. New tokens belong to
  // the TAIL segment only.
  let segmentStart=(()=>{
    if(!reconnecting) return 0;
    const inflight=INFLIGHT[activeSid];
    if(!inflight) return 0;
    const anchors=Array.isArray(inflight.activityBurstAnchors)?inflight.activityBurstAnchors:[];
    const textLen=String(assistantText||'').length;
    let lastEnd=0;
    for(const a of anchors){
      const end=Number(a&&a.textEnd);
      if(Number.isFinite(end)&&end>lastEnd&&end<=textLen) lastEnd=end;
    }
    return lastEnd;
  })();
  // If reconnect resumes exactly at the last recorded boundary, there is no
  // projected tail segment yet. The next token must create a fresh segment
  // after the last Activity group instead of rewriting the previous burst's
  // text segment.
  let _freshSegment=reconnecting&&segmentStart>0&&segmentStart>=String(assistantText||'').length;
  // streaming-markdown state: incremental DOM-building parser per segment
  let _smdParser=null;     // current smd parser instance (null until first content)
  let _smdWrittenLen=0;    // how many chars of displayText have been fed to smd parser
  let _smdWrittenText='';  // exact displayText snapshot used for prefix-alignment checks
  let _streamingKatexTimer=null; // throttles live KaTeX scans while smd writes deltas
  // On reconnect, the assistantBody already has partial smd-rendered content.
  // We clear it on first new token and restart the parser from the reconnect point.
  let _smdReconnect=reconnecting;
  function _isActiveSession(){
    return !!(S.session&&S.session.session_id===activeSid);
  }
  function _ownsActiveStreamOrBackground(){
    return !_isActiveSession() || S.activeStreamId===streamId;
  }
  function _bailOutOfTerminalEventsFromStaleStream(source){
    if(_ownsActiveStreamOrBackground()) return false;
    // This stale stream no longer owns the session — schedule cleanup of ITS own
    // anchor registry (identity-guarded, so it can't clobber the newer stream's
    // registry for the same session) before closing. (Codex leak catch.)
    _scheduleAnchorRegistryCleanup(120000);
    _closeSource(source);
    return true;
  }
  function _clearActivePaneInflightIfOwner(){
    if(_isActiveSession()) clearInflight();
  }
  function _approvalBelongsToOwner(){
    return _approvalSessionId===activeSid||(!_approvalSessionId&&_isActiveSession());
  }
  function _clarifyBelongsToOwner(){
    return _clarifySessionId===activeSid||(!_clarifySessionId&&_isActiveSession());
  }
  function _clearApprovalForOwner(){
    _clearApprovalPendingForSession(activeSid);
    if(!_approvalBelongsToOwner()) return;
    stopApprovalPolling();
    hideApprovalCard(true);
  }
  function _clearClarifyForOwner(reason){
    _clearClarifyPendingForSession(activeSid);
    if(!_clarifyBelongsToOwner()) return;
    stopClarifyPolling();
    hideClarifyCard(true, reason||'terminal');
  }
  function _clearOwnerInflightState(){
    if(_isActiveSession() && S.activeStreamId!==streamId) return;
    delete INFLIGHT[activeSid];
    clearInflightState(activeSid);
    _clearActivePaneInflightIfOwner();
    _resumeSessionStreamAfterLiveChat(activeSid);
  }
  function _isMarkerOnlyAssistantMessage(m){
    if(!m||m.role!=='assistant') return false;
    const text=String(typeof msgContent==='function'?msgContent(m):(m.content||''));
    return typeof _isPreservedCompressionTaskListMarkerOnlyText==='function'
      && _isPreservedCompressionTaskListMarkerOnlyText(text);
  }
  function _streamRecoveryControlMessageText(text){
    const normalized=String(text||'').replace(/\s+/g,' ').trim();
    if(!normalized) return false;
    const systemRecovery=/^\[System:/i.test(normalized)
      && (/continue exactly where you left off/i.test(normalized)
        || /do not retry the same tool call/i.test(normalized));
    const backendRecovery=/^the live worker stopped before this run finished\.?$/i.test(normalized);
    return !!(systemRecovery || backendRecovery);
  }
  function _streamRecoveryControlMessage(m){
    if(!m||m.role==='tool') return false;
    if(m.recovery_control===true) return true;
    // Backward-compat ONLY for pre-marker persisted sessions: match the two
    // fully-anchored synthetic recovery strings. Do NOT fall back to
    // provider_details_label — a genuine "Response interrupted" card the user
    // SHOULD see also carries the 'Interruption details' label, and filtering
    // on it would drop a real interruption from the transcript (the inverse
    // data-loss class flagged on the sibling #3300). Marker + strict text only.
    const text=String(typeof msgContent==='function'?msgContent(m):(m.content||''));
    return _streamRecoveryControlMessageText(text);
  }
  function _filterRecoveryControlMessages(messages){
    if(!Array.isArray(messages)) return [];
    return messages.filter((m)=>!_streamRecoveryControlMessage(m));
  }
  function _replaceMarkerOnlyAssistantWithStreamError(messages){
    if(!Array.isArray(messages)) return false;
    const msg=[...messages].reverse().find(m=>m&&m.role==='assistant');
    if(!_isMarkerOnlyAssistantMessage(msg)) return false;
    msg.content='**Error:** No response received after context compression. Please retry.';
    msg.provider_details='The only assistant text returned for this turn was the internal preserved-task-list compression marker, so the WebUI replaced it with an explicit error instead of rendering the marker as a model response.';
    return true;
  }
  function _isTerminalStreamErrorMarkerMessage(message){
    return message&&message.role==='assistant'&&typeof message.content==='string'&&
      message.content.startsWith('**Connection interrupted:** The browser lost the live SSE connection before the response finished.');
  }
  function _ensureSingleTerminalStreamErrorMarker(messages){
    if(!Array.isArray(messages)) return;
    while(messages.length && _isTerminalStreamErrorMarkerMessage(messages[messages.length-1])){
      messages.pop();
    }
    messages.push({
      role:'assistant',
      content:'**Connection interrupted:** The browser lost the live SSE connection before the response finished. If the worker completed, reopening this session should restore the settled transcript.',
    });
  }
  function _setActivePaneIdleIfOwner(){
    if(_isActiveSession()||!S.session||!INFLIGHT[S.session.session_id]){
      setBusy(false);
      setComposerStatus('');
      if(typeof setStatus==='function') setStatus('');
    }
  }
  function persistInflightState(){
    const inflight=INFLIGHT[activeSid];
    if(!inflight||typeof saveInflightState!=='function') return;
    saveInflightState(activeSid,{
      streamId,
      messages:inflight.messages||[],
      uploaded:inflight.uploaded||[...uploaded],
      toolCalls:inflight.toolCalls||[],
      lastAssistantText:inflight.lastAssistantText||'',
      lastReasoningText:inflight.lastReasoningText||'',
      lastRunJournalSeq:inflight.lastRunJournalSeq||0,
      lastRunJournalEventId:inflight.lastRunJournalEventId||'',
      journalReplayFromStart:!!inflight.journalReplayFromStart,
      anchorActivityScene:inflight.anchorActivityScene||null,
      currentActivityBurstId:inflight.currentActivityBurstId||0,
      currentLiveSegmentSeq:inflight.currentLiveSegmentSeq||0,
      activityBurstAnchors:Array.isArray(inflight.activityBurstAnchors)?inflight.activityBurstAnchors:[],
      todos:Array.isArray(inflight.todos)?inflight.todos:S.todos,
      todoStateMeta:inflight.todoStateMeta||S.todoStateMeta||null,
    });
  }
  function snapshotLiveTurn(){
    if(typeof snapshotLiveTurnHtmlForSession==='function') snapshotLiveTurnHtmlForSession(activeSid);
  }
  // Throttled per-frame variant. snapshotLiveTurnHtmlForSession serializes the
  // whole (growing) live turn via turn.outerHTML — O(n)/frame -> O(n^2) over a
  // long answer, and a real GC-pressure source. The snapshot only backs
  // mid-stream session-switch restore, and the switch path (sessions.js) plus
  // the stream event boundaries (tool/done) already capture synchronously, so a
  // coarse trailing snapshot during streaming is sufficient. (#5455 WS2.2)
  let _snapshotLiveTurnTimer=null;
  function _throttledSnapshotLiveTurn(){
    if(_snapshotLiveTurnTimer) return;
    _snapshotLiveTurnTimer=setTimeout(()=>{_snapshotLiveTurnTimer=null;snapshotLiveTurn();},700);
  }
  function _cancelThrottledSnapshotTimer(){
    if(_snapshotLiveTurnTimer){clearTimeout(_snapshotLiveTurnTimer);_snapshotLiveTurnTimer=null;}
  }
  // Throttled variant for token-by-token updates. persistInflightState()
  // calls saveInflightState() which does JSON.parse + JSON.stringify + write
  // on the entire inflight map every call. On a fast model at 60 tok/s with
  // a 10KB messages array this is ~36MB of JSON churn per second — a major
  // GC pressure source that causes the renderer to crash under load.
  // State transitions (tool events, done, error) still call persistInflightState()
  // directly so no more than 2s of progress is lost on a crash.
  let _persistTimer=null;
  function _throttledPersist(){
    if(_persistTimer) return;
    _persistTimer=setTimeout(()=>{_persistTimer=null;persistInflightState();},2000);
  }
  function _closeSource(source){
    // Transport recovery reuses this attachment's accumulators and handlers.
    closeLiveStream(activeSid, streamId, source, true);
  }
  function _clearStreamEndRecovery(){
    if(_streamEndRecoveryTimer){
      clearTimeout(_streamEndRecoveryTimer);
      _streamEndRecoveryTimer=null;
    }
    _pendingStreamEndRecovery=false;
    _streamEndRecoveryAttempts=0;
  }
  function _liveStreamEndScenePresent(){
    if(assistantText||assistantRow) return true;
    if(String(liveReasoningText||reasoningText||'').trim()) return true;
    const inflight=INFLIGHT[activeSid];
    if(inflight&&Array.isArray(inflight.toolCalls)&&inflight.toolCalls.length) return true;
    if(!_isActiveSession()||typeof document==='undefined') return false;
    const turn=$('liveAssistantTurn');
    return !!(turn&&turn.querySelector(
      '[data-live-assistant="1"],'+
      '.live-worklog[data-live-worklog-shell="1"],'+
      '.tool-card-row[data-live-tid],'+
      '.agent-activity-thinking[data-thinking-active="1"]'
    ));
  }
  function _scheduleStreamEndRecovery(source, delay=180){
    if(_streamEndRecoveryTimer) clearTimeout(_streamEndRecoveryTimer);
    _pendingStreamEndRecovery=true;
    _streamEndRecoveryTimer=setTimeout(()=>{void _runStreamEndRecovery(source);},delay);
  }
  function _finalizeStreamEndFallback(source){
    _clearStreamEndRecovery();
    if(_persistTimer){clearTimeout(_persistTimer);_persistTimer=null;}
    _cancelThrottledSnapshotTimer();
    _terminalStateReached=true;
    _streamFinalized=true;
    _cancelAnimationFramePendingStreamRender();
    _streamFadeCleanupReduceMotionListener();
    _smdEndParser();
    if(typeof finalizeThinkingCard==='function') finalizeThinkingCard();
    _clearOwnerInflightState();
    _clearStreamHidden(activeSid, streamId);  // #4416: terminal path, drop hidden tracker
    _clearStreamNotificationBackground(activeSid, streamId);
    _flushReasoningToAnchor();
    _scheduleAnchorRegistryCleanup();
    _clearAnchorProseIncrementalNode();
    _clearApprovalForOwner();
    _clearClarifyForOwner('terminal');
    if(_isActiveSession()){
      S.activeStreamId=null;
      // Persist the heartbeat log durably BEFORE the settle render wipes
      // the live turn, so Prompt/Steer processing output survives cancel.
      if(typeof window._persistHeartbeatLog==='function') window._persistHeartbeatLog(activeSid);
      // Cancel: preserve what the live turn showed (Prompt processing
      // output, assistant prose) into S.messages before the settle render
      // wipes the live turn — otherwise everything disappears on cancel.
      try{
        if(assistantText && Array.isArray(S.messages)){
          const _last=S.messages[S.messages.length-1];
          if(!(_last&&_last.role==='assistant'&&String(_last.content||'')===assistantText)){
            S.messages.push({role:'assistant',content:assistantText});
          }
        }
      }catch(_){}
      // Promote drain-flagged steers to permanent so their rows show
      // (not hidden by the isPending guard) after the settle render.
      if(typeof _reappendSteerIndicator==='function'){ try{ _reappendSteerIndicator(); }catch(_){} }
      clearLiveToolCards();if(!assistantText)removeThinking();
      const _fbSnap=typeof _captureMessageScrollSnapshot==='function'?_captureMessageScrollSnapshot():null;
      renderMessages({preserveScroll:true});
      _snapToTailIfPinned(_fbSnap);
      if(typeof window._renderProcessingLog==='function') window._renderProcessingLog();
    }
    renderSessionList();
    _setActivePaneIdleIfOwner();
    _closeSource(source);
  }
  async function _runStreamEndRecovery(source){
    if(_streamFinalized || _terminalStateReached || !_pendingStreamEndRecovery){
      _clearStreamEndRecovery();
      return;
    }
    _streamEndRecoveryTimer=null;
    const status=await _restoreSettledSession(source,{status:true});
    if(status==='restored'){
      _clearStreamEndRecovery();
      return;
    }
    if(status==='active'&&_streamEndRecoveryAttempts<10){
      _streamEndRecoveryAttempts+=1;
      _scheduleStreamEndRecovery(source,200);
      return;
    }
    _finalizeStreamEndFallback(source);
  }
  function _stripLiveVisibleAssistantEchoFromThinking(text, snippets){
    let out=String(text||'');
    (Array.isArray(snippets)?snippets:[]).forEach(snippet=>{
      const visible=String(snippet||'').trim();
      if(visible.length<20) return;
      out=out.split(visible).join('');
    });
    return out.trim();
  }
  function _liveThinkingText(){
    return String(liveReasoningText||'').trim() || 'Thinking…';
  }
  function _liveThinkingPlacement(){
    const activeSeq=Number(_assistantSegmentSeq||0);
    const nextSeq=Number(_currentLiveSegmentSeq||0)+1;
    const segmentSeq=(!assistantRow||_freshSegment||!activeSeq)?nextSeq:activeSeq;
    return {
      activityKey:S.activeStreamId?'live:'+S.activeStreamId:null,
      segmentSeq,
      burstId:_currentActivityBurstId,
    };
  }
  function _updateLiveThinkingCard(text, options){
    const opts={
      ..._liveThinkingPlacement(),
      ...((options&&typeof options==='object')?options:{}),
    };
    if(typeof updateThinking==='function') updateThinking(text, opts);
    else appendThinking(text, opts);
  }
  function _flushPendingReasoningRender(){
    if(!_reasoningRenderPending) return;
    _reasoningRenderPending=false;
    const text=String(liveReasoningText||'').trim();
    if(!text) return;
    const active=_isActiveSession()&&S.activeStreamId===streamId;
    const opts={deferRender:_streamFinalized||!active};
    if(!_upsertAnchorReasoning(text, opts)&&!opts.deferRender){
      _updateLiveThinkingCard(text,{
        ...opts,
        anchorRenderFallback:true,
        sessionId:activeSid,
        streamId,
      });
    }
  }
  // Split a content string into {reasoning, content} by extracting any <think>...
  // blocks (or other known reasoning-tag pairs). If reasoning is already
  // populated on the message (e.g. from a separate on_reasoning stream), the
  // inline blocks are stripped but the existing reasoning field is preserved.
  // Provider-bug workaround: M3 (and similar reasoning models) emit the
  // thinking inline in the OpenAI-compat content stream instead of a separate
  // reasoning channel, which would otherwise bloat the persisted session
  // message by 30-50% and miss the m.reasoning field used by the thinking card.
  function _splitThinkFromContent(rawContent, existingReasoning){
    return _extractInlineThinkingFromContent(rawContent, existingReasoning, {streaming:false});
  }
  function syncInflightAssistantMessage(){
    const inflight=INFLIGHT[activeSid];
    if(!inflight) return;
    inflight.lastAssistantText=assistantText;
    inflight.lastReasoningText=reasoningText;
    if(!Array.isArray(inflight.messages)) inflight.messages=[];
    let assistantIdx=-1;
    for(let i=inflight.messages.length-1;i>=0;i--){
      const msg=inflight.messages[i];
      if(msg&&msg.role==='assistant'&&msg._live){assistantIdx=i;break;}
    }
    const ts=Date.now()/1000;
    // Split inline <think> blocks into m.reasoning so the persisted inflight
    // state stays compact and the thinking card has a proper source field.
    const split=_splitThinkFromContent(assistantText, reasoningText);
    if(assistantIdx>=0){
      inflight.messages[assistantIdx].content=split.content;
      inflight.messages[assistantIdx].reasoning=split.reasoning||undefined;
      inflight.messages[assistantIdx]._ts=inflight.messages[assistantIdx]._ts||ts;
      _throttledPersist();
      return;
    }
    inflight.messages.push({role:'assistant',content:split.content,reasoning:split.reasoning||undefined,_live:true,_ts:ts});
    _throttledPersist();
  }
  function recordActivityBoundary(){
    const inflight=INFLIGHT[activeSid];
    if(!inflight) return;
    if(!Array.isArray(inflight.activityBurstAnchors)) inflight.activityBurstAnchors=[];
    if(!assistantRow||!assistantRow.isConnected){
      assistantRow=null;
      assistantBody=null;
    }
    const textEnd=String(assistantText||'').length;
    const lastTextEnd=inflight.activityBurstAnchors.reduce((max,a)=>{
      const n=Number(a&&a.textEnd);
      return Number.isFinite(n)?Math.max(max,n):max;
    },0);
    if(textEnd<=lastTextEnd){
      inflight.currentActivityBurstId=_currentActivityBurstId;
      if(assistantRow) assistantRow.setAttribute('data-activity-burst-id',String(_currentActivityBurstId));
      persistInflightState();
      return;
    }
    _currentActivityBurstId+=1;
    inflight.currentActivityBurstId=_currentActivityBurstId;
    const existing=inflight.activityBurstAnchors.find(a=>Number(a&&a.id)===_currentActivityBurstId);
    if(existing) existing.textEnd=textEnd;
    else inflight.activityBurstAnchors.push({id:_currentActivityBurstId,textEnd});
    if(assistantRow) assistantRow.setAttribute('data-activity-burst-id',String(_currentActivityBurstId));
    persistInflightState();
  }
  function ensureAssistantRow(force=false){
    if(!_isActiveSession()) return;
    if(assistantRow&&!assistantRow.isConnected){assistantRow=null;assistantBody=null;}
    if(!force&&!assistantRow){
      const parsed=_parseStreamState();
      if(!String((parsed&&parsed.displayText)||'').trim()) return;
    }
    let turn=$('liveAssistantTurn');
    if(!turn){
      appendThinking();
      turn=$('liveAssistantTurn');
    }
    const blocks=(typeof _assistantTurnBlocks==='function')?_assistantTurnBlocks(turn):null;
    if(!blocks) return;
    if(!assistantRow){
      // After a tool call _freshSegment=true, so we always create a new segment
      // below the tool card rather than re-attaching to the old one above it.
      if(!_freshSegment){
        const liveSegments=blocks.querySelectorAll('[data-live-assistant="1"]');
        const existing=liveSegments.length?liveSegments[liveSegments.length-1]:null;
        if(existing){
          assistantRow=existing;
          assistantBody=existing.querySelector('.msg-body');
          const existingSeq=Number(existing.getAttribute('data-live-segment-seq')||'');
          if(Number.isFinite(existingSeq)&&existingSeq>0){
            _assistantSegmentSeq=existingSeq;
            if(_assistantSegmentSeq>_currentLiveSegmentSeq) _currentLiveSegmentSeq=_assistantSegmentSeq;
          }
        }
      }
    }
    if(assistantRow){
      if(typeof placeLiveToolCardsHost==='function') placeLiveToolCardsHost();
      if(typeof _moveLiveRunStatusToTurnEnd==='function') _moveLiveRunStatusToTurnEnd();
      return;
    }

    const tr=$('toolRunningRow');if(tr)tr.remove();
    $('emptyState').style.display='none';
    assistantRow=document.createElement('div');
    assistantRow.className='assistant-segment';
    _currentLiveSegmentSeq+=1;
    _assistantSegmentSeq=_currentLiveSegmentSeq;
    assistantRow.setAttribute('data-live-assistant','1');
    assistantRow.setAttribute('data-activity-burst-id',String(_currentActivityBurstId));
    assistantRow.setAttribute('data-live-segment-seq',String(_assistantSegmentSeq));
    assistantBody=document.createElement('div');assistantBody.className='msg-body';
    assistantRow.appendChild(assistantBody);
    blocks.appendChild(assistantRow);
    if(typeof _moveLiveRunStatusToTurnEnd==='function') _moveLiveRunStatusToTurnEnd();
    if(INFLIGHT[activeSid]){
      INFLIGHT[activeSid].currentLiveSegmentSeq=_currentLiveSegmentSeq;
    }
    _freshSegment=false; // consumed — next reuse check is normal again
  }

  // ── Shared SSE handler wiring (used for initial connection and reconnect) ──
  let _reconnectAttempted=false;
  let _terminalStateReached=false;
  let _deferredStreamRecoveryBound=false;
  let _pendingStreamEndRecovery=false;
  let _streamEndRecoveryTimer=null;
  let _streamEndRecoveryAttempts=0;

  function _pageHiddenForStreamError(){
    return (typeof document!=='undefined'&&document.visibilityState==='hidden')||
      (typeof document!=='undefined'&&document.wasDiscarded===true);
  }

  function _reattachOrRestoreAfterDeferredStreamError(source){
    if(_terminalStateReached||_streamFinalized) return;
    if((S.session&&S.session.session_id)!==activeSid) return;
    (async()=>{
      try{
        if(streamId){
          const st=await api(`/api/chat/stream/status?stream_id=${encodeURIComponent(streamId)}`);
          if(st.active){
            setComposerStatus('Reconnected',1000);
            _wireSSE(new EventSource(new URL(`api/chat/stream?stream_id=${encodeURIComponent(streamId)}${_runJournalReplayParams()}`,document.baseURI||location.href).href,{withCredentials:true}));
            return;
          }
        }
      }catch(_){
        if(_deferStreamErrorIfOffline()||_pageHiddenForStreamError()) return;
      }
      if(await _restoreSettledSession(source, {preserveVisibleOnShorterTerminalSnapshot:true})) return;
      if(_deferStreamErrorIfOffline()||_pageHiddenForStreamError()) return;
      _flushReasoningToAnchor();
      _scheduleAnchorRegistryCleanup(120000);
      _handleStreamError(source);
    })();
  }

  function _deferStreamErrorIfPageHidden(source){
    if(!_pageHiddenForStreamError()) return false;
    setComposerStatus('Connection paused. Reconnecting when this tab returns…');
    if(S.session&&S.session.session_id===activeSid&&streamId) S.activeStreamId=streamId;
    if(!_deferredStreamRecoveryBound){
      _deferredStreamRecoveryBound=true;
      const resume=()=>{
        if(_pageHiddenForStreamError()) return;
        window.removeEventListener('focus',resume);
        window.removeEventListener('pageshow',resume);
        document.removeEventListener('visibilitychange',resume);
        _deferredStreamRecoveryBound=false;
        _reattachOrRestoreAfterDeferredStreamError(source);
      };
      document.addEventListener('visibilitychange',resume);
      window.addEventListener('focus',resume);
      window.addEventListener('pageshow',resume);
    }
    return true;
  }

  // Bug A fix (#631): track whether the stream has been finalized so any rAF
  // scheduled by a trailing 'token'/'reasoning' event that arrives in the same
  // microtask batch as 'done' does not fire after renderMessages() has already
  // settled the DOM — which was causing the thinking card to reappear below
  // the final answer or the response to render twice.
  let _streamFinalized=false;
  let _reasoningRenderPending=false;
  let _pendingRafHandle=null;
  let _streamFadeVisibleText='';
  let _streamFadeLastTickMs=0;
  let _streamFadeWordCarry=0;
  let _streamFadeStartedAt=0;
  let _streamFadeLastTargetWords=0;
  let _streamFadeLastArrivalMs=0;
  let _streamFadeArrivalWps=0;
  let _streamFadeLatestAnimationEndAt=0;
  let _streamFadeVisibleWords=0;
  let _streamFadeHoldUntilMs=0;
  let _streamFadeCurrentMs=620;
  let _streamFadeDomText='';
  let _streamFadeSilentPrefixChars=0;
  let _streamFadeReduceMotionMql=null;
  let _streamFadeReduceMotion=false;
  let _streamFadeReduceMotionOnChange=null;
  let _currentActivityBurstId=Number((INFLIGHT[activeSid]&&INFLIGHT[activeSid].currentActivityBurstId)||0)||0;
  let _currentLiveSegmentSeq=Number((INFLIGHT[activeSid]&&INFLIGHT[activeSid].currentLiveSegmentSeq)||0)||0;
  let _assistantSegmentSeq=Number((INFLIGHT[activeSid]&&INFLIGHT[activeSid].currentLiveSegmentSeq)||0)||0;
  // #7640: the replay floor is only as trustworthy as the recovery state behind
  // it. A cache that kept the cursor but lost the live assistant projection must
  // not raise `after_seq`: the server would then replay only the tail (often just
  // `stream_end`), and the missing journal range never gets a chance to rebuild
  // the body — the settled footer paints over a blank message until a reload.
  // Fall back to the zero floor whenever the state cannot be validated.
  const _replayCursorInflight=reconnecting?INFLIGHT[activeSid]:null;
  let _lastRunJournalSeq=(typeof _runJournalReplayFloorForInflight==='function')
    ? _runJournalReplayFloorForInflight(_replayCursorInflight)
    : 0;
  let _lastRunJournalEventId=(typeof _runJournalReplayEventIdForInflight==='function')
    ? _runJournalReplayEventIdForInflight(_replayCursorInflight)
    : '';
  const _STREAM_FADE_MS=620;
  const _STREAM_FADE_MAX_MS=900;
  const _STREAM_FADE_DONE_MAX_MS=1000;
  const _STREAM_FADE_DONE_DRAIN_MAX_MS=1400;
  const _anchorApi=(typeof window!=='undefined'&&window.HermesAssistantTurnAnchors)
    ? window.HermesAssistantTurnAnchors
    : null;
  const _anchorRegistryMap=(typeof window!=='undefined')
    ? (window._liveAnchorRegistries=window._liveAnchorRegistries||new Map())
    : null;
  const _existingAnchorRegistry=_anchorRegistryMap?_anchorRegistryMap.get(streamId):null;
  const _anchorRegistry=_existingAnchorRegistry||(_anchorApi&&typeof _anchorApi.createAssistantTurnAnchorRegistry==='function'
    ? _anchorApi.createAssistantTurnAnchorRegistry({
      session_id:activeSid,
      stream_id:streamId,
      run_id:null,
    })
    : null);
  let _anchorShadowWarned=false;
  let _anchorReasoningFlushed=false;
  let _anchorLocalSeq=0;
  if(_anchorRegistryMap&&_anchorRegistry) _anchorRegistryMap.set(streamId,_anchorRegistry);
  // Owner token (#9622): a reattach to the same stream reuses this registry
  // object, so each attach records its own token here and only the newest
  // attach may delete the entry, from its explicit cleanups and from its
  // backstop chain below. An older closure's pending cleanup (e.g. the 120 s
  // give-up cleanup after failed reconnect probes) then cannot drop the
  // registry from under a reattached stream that is still running. Declared
  // before anything can schedule a cleanup.
  const _anchorBackstopOwners=(typeof window!=='undefined'&&typeof WeakMap!=='undefined')
    ? (window._liveAnchorBackstopOwners=window._liveAnchorBackstopOwners||new WeakMap())
    : null;
  const _anchorBackstopToken={};
  if(_anchorBackstopOwners&&_anchorRegistry) _anchorBackstopOwners.set(_anchorRegistry,_anchorBackstopToken);
  function _scheduleAnchorRegistryCleanup(delayMs=600000){
    if(!_anchorRegistryMap||!_anchorRegistry) return;
    setTimeout(()=>{
      if(_anchorBackstopOwners&&_anchorBackstopOwners.get(_anchorRegistry)!==_anchorBackstopToken) return;
      if(_anchorRegistryMap.get(streamId)===_anchorRegistry) _anchorRegistryMap.delete(streamId);
    },delayMs);
  }
  // Backstop: schedule an identity-guarded cleanup at creation so this shadow
  // registry self-expires no matter which teardown path the stream takes
  // (incl. external ones like sidebar cancelSessionStream() that bypass the
  // in-closure SSE handlers). Explicit terminal-path calls above just expire it
  // sooner; this guarantees window._liveAnchorRegistries can't grow unbounded.
  // Liveness fence (#9622): a turn can legitimately run past the backstop
  // delay, and deleting a live stream's registry stops new tool rows from
  // projecting. So each tick re-arms while this stream is still live (the
  // active stream, or still owning INFLIGHT[activeSid]) and deletes once it
  // is terminal, externally cancelled or no longer owned. _streamFinalized is
  // deliberately not an end signal here: closeLiveStream()'s dispose() sets it
  // on a closure that is merely detached (session switch, or a reattach that
  // reuses this registry) while the stream keeps running. The terminal paths
  // that set only _streamFinalized (settled restore, stream error) also clear
  // S.activeStreamId/INFLIGHT, so the ownership checks below let go there. The
  // identity check ends this closure's chain as soon as the entry has been
  // deleted (e.g. by an explicit terminal cleanup) or replaced by another
  // registry object. A reattach reuses the registry, so only the newest
  // attach's chain stays armed (owner token above): a superseded closure stops
  // at its next tick, so its chain outlives the reattach by at most one
  // backstop delay. A detached closure that still owns the token (session
  // switch with no reattach) keeps re-arming for as long as its stream stays
  // live, so it is not bounded by the old one-shot backstop.
  function _anchorStreamStillLive(){
    if(_terminalStateReached) return false;
    if(typeof S!=='undefined'&&S&&S.activeStreamId===streamId) return true;
    const inflight=(typeof INFLIGHT!=='undefined'&&INFLIGHT)?INFLIGHT[activeSid]:null;
    return !!(inflight&&String(inflight.streamId||'')===String(streamId));
  }
  function _scheduleAnchorRegistryBackstop(delayMs){
    if(!_anchorRegistryMap||!_anchorRegistry) return;
    setTimeout(()=>{
      if(_anchorRegistryMap.get(streamId)!==_anchorRegistry) return;
      if(_anchorBackstopOwners&&_anchorBackstopOwners.get(_anchorRegistry)!==_anchorBackstopToken) return;
      if(_anchorStreamStillLive()){ _scheduleAnchorRegistryBackstop(delayMs); return; }
      _anchorRegistryMap.delete(streamId);
    },delayMs);
  }
  _scheduleAnchorRegistryBackstop(600000);
  // Applying an event and painting it are separate outcomes. Reasoning uses the
  // optional holder to decide whether a temporary visible fallback is needed.
  function _applyToAnchor(sourceEventType, rawEventData, sseEvent, renderOutcome, options={}){
    if(sourceEventType!=='reasoning') _flushPendingReasoningRender();
    if(renderOutcome&&typeof renderOutcome==='object') renderOutcome.rendered=false;
    if(!_anchorRegistry||!_anchorApi||typeof _anchorApi.applyAssistantTurnAnchorSourceEvent!=='function') return null;
    const raw=(rawEventData&&typeof rawEventData==='object')?rawEventData:{};
    const eventId=(sseEvent&&sseEvent.lastEventId)||raw.event_id||raw.lastEventId||raw.last_event_id||'';
    const sourceEvent={
      ...raw,
      source_event_type:sourceEventType,
      // Persist a creation timestamp the FIRST time we see this source event, so
      // the worklog event timestamp (#5700/#5739) survives settlement. Reasoning
      // events carry no server timestamp; without this, the live DOM shows a
      // fallback time but the settled scene row rebuilds with created_at:null and
      // the timestamp disappears. Prefer any real server-supplied stamp; fall back
      // to now only when none exists. (#5739 gate finding.)
      created_at:raw.created_at??raw.timestamp??raw.ts??(Date.now()/1000),
      activitySegmentSeq:raw.activitySegmentSeq??raw.activity_segment_seq??_assistantSegmentSeq,
      activityBurstId:raw.activityBurstId??raw.activity_burst_id??_currentActivityBurstId,
    };
    if(eventId) sourceEvent.event_id=eventId;
    try{
      const result=_anchorApi.applyAssistantTurnAnchorSourceEvent(
        _anchorRegistry,
        sourceEvent,
        {session_id:activeSid,stream_id:streamId}
      );
      const rendered=options&&options.render===false?false:_renderAnchorLiveScene();
      if(renderOutcome&&typeof renderOutcome==='object') renderOutcome.rendered=rendered;
      return result;
    }catch(err){
      if(!_anchorShadowWarned&&typeof console!=='undefined'&&console.warn){
        _anchorShadowWarned=true;
        console.warn('assistant turn anchor live shadow feed failed',err);
      }
      return null;
    }
  }
  function _anchorActivityEvents(){
    const anchor=_anchorRegistry&&_anchorRegistry.anchor;
    return anchor&&Array.isArray(anchor.activity_events)?anchor.activity_events:null;
  }
  function _findAnchorActivityEventByLocalId(localId, sourceEventType){
    const events=_anchorActivityEvents();
    if(!events||!localId) return null;
    for(let i=events.length-1;i>=0;i--){
      const event=events[i];
      if(!event||event.local_id!==localId) continue;
      if(sourceEventType&&event.source_event_type!==sourceEventType) continue;
      return event;
    }
    return null;
  }
  function _latestAnchorCompressionEventIndex(sourceEventType){
    const events=_anchorActivityEvents();
    if(!events) return -1;
    for(let i=events.length-1;i>=0;i--){
      const event=events[i];
      if(event&&event.source_event_type===sourceEventType) return i;
    }
    return -1;
  }
  function _anchorCompressionCompletedAfter(index){
    const events=_anchorActivityEvents();
    if(!events) return false;
    for(let i=events.length-1;i>index;i--){
      const event=events[i];
      if(event&&event.source_event_type==='compressed') return true;
    }
    return false;
  }
  function _ensureAnchorCompressionCompletedOnLiveProgress(sessionId){
    if(!_anchorRegistry||!_anchorApi) return false;
    const sid=String(sessionId||activeSid||'');
    const events=_anchorActivityEvents();
    const runningIndex=_latestAnchorCompressionEventIndex('compressing');
    if(runningIndex>=0&&_anchorCompressionCompletedAfter(runningIndex)) return true;
    const runningEvent=(events&&runningIndex>=0)?events[runningIndex]:null;
    const basis=String((runningEvent&&(runningEvent.local_id||runningEvent.event_id))||streamId||sid||'compression');
    const localId=`live-compression-complete:${basis}`;
    if(_findAnchorActivityEventByLocalId(localId,'compressed')) return true;
    const eventId=`synthetic:${localId}`;
    const result=_applyToAnchor('compressed',{
      event_id:eventId,
      local_id:localId,
      session_id:sid,
      old_session_id:sid,
      automatic:true,
      synthetic:true,
      status:'completed',
      phase:'done',
      message:'Context auto-compressed',
    },{lastEventId:eventId});
    return !!(result&&(result.applied||result.reason==='duplicate'));
  }
  function _replaceAnchorActivityEventByLocalId(localId, sourceEventType, patch){
    const events=_anchorActivityEvents();
    if(!events||!localId) return null;
    for(let i=events.length-1;i>=0;i--){
      const event=events[i];
      if(!event||event.local_id!==localId) continue;
      if(sourceEventType&&event.source_event_type!==sourceEventType) continue;
      const next={
        ...event,
        ...(patch||{}),
        payload:{
          ...(event.payload&&typeof event.payload==='object'?event.payload:{}),
          ...((patch&&patch.payload&&typeof patch.payload==='object')?patch.payload:{}),
        },
      };
      events[i]=next;
      return next;
    }
    return null;
  }
  function _nextAnchorLocalSeq(){
    _anchorLocalSeq+=1;
    const cursor=Number(_runJournalReplayAfterSeq&&_runJournalReplayAfterSeq());
    return (Number.isFinite(cursor)?cursor:0)+_anchorLocalSeq;
  }
  function _anchorSegmentSeq(){
    const seq=Number(_assistantSegmentSeq||_currentLiveSegmentSeq||0);
    return Number.isFinite(seq)&&seq>0?seq:1;
  }
  function _anchorSceneActiveMode(){
    const normalize=value=>value==='transparent_stream'||value==='compact_worklog'||value==='hide_all_activity'?value:'';
    if(typeof window!=='undefined'){
      if(typeof window.chatActivityMode==='function'){
        try{
          const mode=normalize(window.chatActivityMode());
          if(mode) return mode;
        }catch(_){}
      }
      const displayMode=normalize(window._chatActivityDisplayMode);
      if(displayMode) return displayMode;
      if(window._transparentStream) return 'transparent_stream';
    }
    return 'compact_worklog';
  }
  function _anchorSceneRowDisplayHintForMode(row, sceneMode){
    const hints=row&&typeof row==='object'&&row.display_hints&&typeof row.display_hints==='object'
      ? row.display_hints
      : null;
    if(sceneMode==='transparent_stream') return (hints&&hints.transparent_stream)||'chronological_activity';
    if(sceneMode==='compact_worklog') return (hints&&hints.compact_worklog)||row.display_hint||'activity_row';
    if(sceneMode==='hide_all_activity') return (hints&&hints.hidden_activity)||'hidden_activity';
    return row&&row.display_hint||'activity_row';
  }
  function _renderAnchorLiveScene(){
    if(!_anchorRegistry||!_isActiveSession()) return false;
    if(typeof window==='undefined'||typeof window._renderLiveAnchorActivitySceneForStream!=='function') return false;
    try{
      return !!window._renderLiveAnchorActivitySceneForStream(streamId, activeSid, {
        mode:_anchorSceneActiveMode(),
      });
    }catch(err){
      if(!_anchorShadowWarned&&typeof console!=='undefined'&&console.warn){
        _anchorShadowWarned=true;
        console.warn('assistant turn anchor live scene render failed',err);
      }
      return false;
    }
  }
  function _projectLiveAnchorActivityScene(){
    if(!_anchorRegistry||!_anchorApi||typeof _anchorApi.projectAssistantTurnAnchorActivityScene!=='function') return null;
    try{
      return _anchorApi.projectAssistantTurnAnchorActivityScene(_anchorRegistry,{mode:_anchorSceneActiveMode()});
    }catch(_){
      return null;
    }
  }
  function _anchorSceneMessageRef(message){
    if(!message||typeof message!=='object') return '';
    let content=message.content||'';
    if(Array.isArray(content)){
      try{
        content=content.map(part=>{
          if(part&&typeof part==='object') return part.text||part.content||part.input_text||'';
          return String(part||'');
        }).join('\n');
      }catch(_){ content=''; }
    }
    const payload={
      role:String(message.role||''),
      content:String(content||'').replace(/\s+/g,' ').trim(),
      timestamp:message._ts||message.timestamp||'',
    };
    return JSON.stringify(payload);
  }
  function _anchorSceneMessageText(message){
    if(!message||typeof message!=='object') return '';
    let content=message.content||'';
    if(Array.isArray(content)){
      try{
        content=content.map(part=>{
          if(part&&typeof part==='object') return part.text||part.content||part.input_text||'';
          return String(part||'');
        }).join('\n');
      }catch(_){ content=''; }
    }
    return typeof content==='string'?content:String(content||'');
  }
  function _anchorSceneContentText(part){
    if(part===undefined||part===null) return '';
    if(typeof part==='string') return part;
    if(typeof part!=='object') return String(part||'');
    return String(part.text||part.content||part.input_text||part.output_text||part.thinking||part.reasoning||part.summary||'');
  }
  function _anchorSceneContentVisibleText(part){
    if(part===undefined||part===null) return '';
    if(typeof part==='string') return part;
    if(typeof part!=='object') return String(part||'');
    const partType=String(part.type||'');
    if(partType==='thinking'||partType==='reasoning') return '';
    const contentText=(partType==='text'||partType==='input_text'||partType==='output_text')?part.content:'';
    return String(part.text||part.input_text||part.output_text||contentText||'');
  }
  function _anchorSceneMessageHasContentToolUse(message){
    return !!(message&&Array.isArray(message.content)&&message.content.some(part=>part&&typeof part==='object'&&part.type==='tool_use'));
  }
  function _anchorSceneFinalAnswerText(message){
    if(!_anchorSceneMessageHasContentToolUse(message)) return _anchorSceneMessageText(message);
    const content=Array.isArray(message.content)?message.content:[];
    let lastToolIndex=-1;
    for(let i=0;i<content.length;i+=1){
      const part=content[i];
      if(part&&typeof part==='object'&&part.type==='tool_use') lastToolIndex=i;
    }
    const tailText=content.slice(lastToolIndex+1)
      .map(part=>_anchorSceneContentVisibleText(part))
      .filter(text=>_anchorSceneCleanText(text))
      .join('\n');
    return _anchorSceneCleanText(tailText)?tailText:'';
  }
  function _anchorSceneCleanText(value){
    return String(value||'').replace(/\s+/g,' ').trim();
  }
  function _anchorSceneTextKey(value){
    return _anchorSceneCleanText(value).toLowerCase();
  }
  function _anchorSceneSafePayload(value){
    if(value===undefined) return undefined;
    if(value===null||typeof value!=='object') return value;
    try{
      return JSON.parse(JSON.stringify(value));
    }catch(_){
      return String(value);
    }
  }
  function _anchorSceneToolId(tool){
    return String(tool&&(tool.tid||tool.id||tool.tool_call_id||tool.tool_use_id||tool.call_id)||'').trim();
  }
  function _anchorSceneToolName(tool){
    const fn=tool&&tool.function&&typeof tool.function==='object'?tool.function:{};
    return String(tool&&(tool.name||tool.tool_name)||fn.name||'tool').trim()||'tool';
  }
  function _anchorSceneToolArgs(tool){
    if(!tool||typeof tool!=='object') return {};
    if(tool.args&&typeof tool.args==='object') return _anchorSceneSafePayload(tool.args)||{};
    if(tool.input&&typeof tool.input==='object') return _anchorSceneSafePayload(tool.input)||{};
    const fn=tool.function&&typeof tool.function==='object'?tool.function:{};
    if(typeof fn.arguments==='string'&&fn.arguments.trim()){
      try{
        const parsed=JSON.parse(fn.arguments);
        return parsed&&typeof parsed==='object'?_anchorSceneSafePayload(parsed):{};
      }catch(_){}
    }
    return {};
  }
  function _anchorSceneContentTool(part){
    if(!part||typeof part!=='object') return {};
    const fn=part.function&&typeof part.function==='object'?part.function:{};
    return {
      id:part.id||part.tid||part.tool_call_id||part.tool_use_id||part.call_id,
      tid:part.tid||part.id||part.tool_call_id||part.tool_use_id||part.call_id,
      tool_call_id:part.tool_call_id,
      tool_use_id:part.tool_use_id,
      call_id:part.call_id,
      name:part.name||part.tool_name||fn.name||'tool',
      tool_name:part.tool_name,
      args:part.args,
      input:part.input,
      function:part.function,
      command:part.command||part.raw_command||part.original_command||part.display_command,
      preview:part.preview||part.summary,
      snippet:part.snippet||part.result||part.output,
      result:part.result,
      output:part.output,
      is_error:part.is_error,
      error:part.error,
      duration:part.duration,
      started_at:part.started_at,
    };
  }
  function _anchorSceneStringPayload(value){
    if(value===undefined||value===null) return '';
    if(typeof value==='string') return value;
    try{
      return JSON.stringify(value);
    }catch(_){
      return String(value);
    }
  }
  function _anchorSceneRowBase(role, kind, sourceEventType, orderIndex, messageIndex){
    const groupKey=Number.isFinite(Number(messageIndex))?`assistant:${Number(messageIndex)}`:`activity:${orderIndex}`;
    return {
      row_id:`settled:${activeSid||'session'}:${streamId||'stream'}:${role}:${messageIndex}:${orderIndex}`,
      order_index:orderIndex,
      kind,
      role,
      display_hint:role==='prose'?'main_prose':role==='thinking'?'collapsed_thinking':role==='tool'?'tool_row':role==='terminal'?'terminal_status_row':'activity_row',
      display_hints:{
        compact_worklog:role==='prose'?'main_prose':role==='thinking'?'collapsed_thinking':role==='tool'?'tool_row':role==='terminal'?'terminal_status_row':'activity_row',
        transparent_stream:'chronological_activity',
      },
      source_event_type:sourceEventType,
      event_id:null,
      local_id:null,
      run_id:null,
      stream_id:streamId||null,
      seq:orderIndex,
      status:role==='terminal'?'completed':'completed',
      created_at:null,
      identity:{event_id:null,local_id:null,run_id:null,stream_id:streamId||null,seq:orderIndex},
      group:{
        group_key:groupKey,
        activity_burst_id:null,
        activity_segment_seq:null,
        assistant_msg_idx:Number.isFinite(Number(messageIndex))?Number(messageIndex):null,
      },
      text:'',
      thinking:null,
      tool_call_id:null,
      tool:null,
      payload:{assistant_msg_idx:Number.isFinite(Number(messageIndex))?Number(messageIndex):null},
    };
  }
  function _anchorSceneProseRow(text, orderIndex, messageIndex){
    const row=_anchorSceneRowBase('prose','process_prose','settled_message',orderIndex,messageIndex);
    row.text=String(text||'');
    row.payload={...row.payload,text:row.text};
    return row;
  }
  function _anchorSceneThinkingRow(text, orderIndex, messageIndex){
    const row=_anchorSceneRowBase('thinking','reasoning','reasoning',orderIndex,messageIndex);
    row.text=String(text||'');
    const preview=_anchorSceneCleanText(text);
    row.thinking={
      text:row.text,
      preview:preview.length>180?`${preview.slice(0,177)}...`:preview,
      dedupe_key:preview?`thinking:${preview.toLowerCase()}`:'',
    };
    row.payload={...row.payload,text:row.text};
    return row;
  }
  function _anchorSceneToolRowFromCall(tool, orderIndex, messageIndex){
    const row=_anchorSceneRowBase('tool','tool_completed','tool_complete',orderIndex,messageIndex);
    const tid=_anchorSceneToolId(tool);
    const name=_anchorSceneToolName(tool);
    const args=_anchorSceneToolArgs(tool);
    const command=_anchorSceneStringPayload(tool&&(tool.command||tool.raw_command||tool.original_command||tool.display_command))||_anchorSceneStringPayload(args&&(args.cmd||args.command));
    const preview=_anchorSceneStringPayload(tool&&(tool.preview||tool.summary));
    const snippet=_anchorSceneStringPayload(tool&&(tool.snippet||tool.result||tool.output));
    const isError=!!(tool&&(tool.is_error||tool.error));
    row.row_id=tid?`settled:${activeSid||'session'}:${streamId||'stream'}:tool:${tid}`:row.row_id;
    row.tool_call_id=tid||null;
    row.tool={
      id:tid||null,
      name,
      args,
      command,
      preview,
      snippet,
      result:_anchorSceneSafePayload(tool&&tool.result)??null,
      output:_anchorSceneSafePayload(tool&&tool.output)??null,
      done:true,
      is_error:isError,
      duration:tool&&tool.duration!==undefined?tool.duration:null,
      started_at:tool&&tool.started_at!==undefined?tool.started_at:null,
      signature:[name,tid||'',JSON.stringify(args||{})].join('|'),
    };
    row.payload={
      ...row.payload,
      tid:tid||undefined,
      id:tid||undefined,
      name,
      args,
      command,
      preview,
      snippet,
      is_error:isError,
      duration:tool&&tool.duration!==undefined?tool.duration:undefined,
      started_at:tool&&tool.started_at!==undefined?tool.started_at:undefined,
    };
    return row;
  }
  function _anchorSceneToolRowName(row){
    const tool=row&&row.tool&&typeof row.tool==='object'?row.tool:{};
    const payload=row&&row.payload&&typeof row.payload==='object'?row.payload:{};
    return String(tool.name||payload.name||'tool').trim().toLowerCase();
  }
  function _anchorSceneToolRowId(row){
    const tool=row&&row.tool&&typeof row.tool==='object'?row.tool:{};
    const payload=row&&row.payload&&typeof row.payload==='object'?row.payload:{};
    return String(
      (row&&row.tool_call_id)||
      tool.id||
      tool.tid||
      tool.tool_call_id||
      tool.tool_use_id||
      tool.call_id||
      payload.tid||
      payload.id||
      ''
    ).trim();
  }
  function _anchorSceneToolRowsHaveNonConflictingIds(existing, incoming){
    const existingId=_anchorSceneToolRowId(existing);
    const incomingId=_anchorSceneToolRowId(incoming);
    return !existingId||!incomingId||existingId===incomingId;
  }
  function _anchorSceneToolRowsHaveDifferentExplicitIds(existing, incoming){
    const existingId=_anchorSceneToolRowId(existing);
    const incomingId=_anchorSceneToolRowId(incoming);
    return !!existingId&&!!incomingId&&existingId!==incomingId;
  }
  function _anchorSceneToolRowStartedAt(row){
    const tool=row&&row.tool&&typeof row.tool==='object'?row.tool:{};
    const payload=row&&row.payload&&typeof row.payload==='object'?row.payload:{};
    const value=tool.started_at!==undefined&&tool.started_at!==null&&tool.started_at!==''?tool.started_at:payload.started_at;
    return value!==undefined&&value!==null&&value!==''?String(value):'';
  }
  function _anchorSceneToolRowsHaveSameStartedAt(existing, incoming){
    const existingStartedAt=_anchorSceneToolRowStartedAt(existing);
    const incomingStartedAt=_anchorSceneToolRowStartedAt(incoming);
    return !!existingStartedAt&&!!incomingStartedAt&&existingStartedAt===incomingStartedAt;
  }
  function _anchorSceneToolRowBodyText(row){
    const tool=row&&row.tool&&typeof row.tool==='object'?row.tool:{};
    const payload=row&&row.payload&&typeof row.payload==='object'?row.payload:{};
    for(const value of [tool.snippet,payload.snippet,tool.output,payload.output,tool.result,payload.result,tool.preview,payload.preview]){
      const text=_anchorSceneStringPayload(value).trim();
      if(text) return text;
    }
    return '';
  }
  function _anchorSceneToolRowsHaveCompatibleBody(existing, incoming){
    const existingBody=_anchorSceneToolRowBodyText(existing);
    const incomingBody=_anchorSceneToolRowBodyText(incoming);
    return !!existingBody&&!!incomingBody&&(
      existingBody===incomingBody||
      existingBody.startsWith(incomingBody)||
      incomingBody.startsWith(existingBody)
    );
  }
  function _anchorSceneToolRowsHaveCompatibleNames(existing, incoming){
    const existingName=_anchorSceneToolRowName(existing);
    const incomingName=_anchorSceneToolRowName(incoming);
    return !existingName||!incomingName||existingName==='tool'||incomingName==='tool'||existingName===incomingName;
  }
  function _anchorSceneToolRowArgs(row){
    const tool=row&&row.tool&&typeof row.tool==='object'?row.tool:{};
    const payload=row&&row.payload&&typeof row.payload==='object'?row.payload:{};
    const args=(tool.args&&typeof tool.args==='object'&&!Array.isArray(tool.args))?tool.args:payload.args;
    return args&&typeof args==='object'&&!Array.isArray(args)?args:null;
  }
  function _anchorSceneObjectContainsSubset(base, subset){
    if(!base||!subset||typeof base!=='object'||typeof subset!=='object') return false;
    const stableStringify=(candidate)=>{
      const normalize=(value)=>{
        if(!value||typeof value!=='object') return value;
        if(Array.isArray(value)) return value.map(normalize);
        const normalized={};
        Object.keys(value).sort().forEach((key)=>{normalized[key]=normalize(value[key]);});
        return normalized;
      };
      try{return JSON.stringify(normalize(candidate));}catch(_){return JSON.stringify(candidate);}
    };
    for(const [key,value] of Object.entries(subset)){
      if(!Object.prototype.hasOwnProperty.call(base,key)) return false;
      if(stableStringify(base[key])!==stableStringify(value)) return false;
    }
    return true;
  }
  function _anchorSceneToolRowsHaveCompatibleInvocation(existing, incoming){
    const existingTool=existing&&existing.tool&&typeof existing.tool==='object'?existing.tool:{};
    const incomingTool=incoming&&incoming.tool&&typeof incoming.tool==='object'?incoming.tool:{};
    const existingPayload=existing&&existing.payload&&typeof existing.payload==='object'?existing.payload:{};
    const incomingPayload=incoming&&incoming.payload&&typeof incoming.payload==='object'?incoming.payload:{};
    const existingCommand=_anchorSceneStringPayload(existingTool.command||existingPayload.command).trim();
    const incomingCommand=_anchorSceneStringPayload(incomingTool.command||incomingPayload.command).trim();
    if(existingCommand&&incomingCommand) return existingCommand===incomingCommand;
    const existingArgs=_anchorSceneToolRowArgs(existing);
    const incomingArgs=_anchorSceneToolRowArgs(incoming);
    if(!existingArgs||!incomingArgs||!Object.keys(existingArgs).length||!Object.keys(incomingArgs).length) return false;
    return _anchorSceneObjectContainsSubset(existingArgs,incomingArgs)||_anchorSceneObjectContainsSubset(incomingArgs,existingArgs);
  }
  function _anchorSceneToolRowHasInvocationEvidence(row){
    const tool=row&&row.tool&&typeof row.tool==='object'?row.tool:{};
    const payload=row&&row.payload&&typeof row.payload==='object'?row.payload:{};
    const command=_anchorSceneStringPayload(tool.command||payload.command).trim();
    const args=_anchorSceneToolRowArgs(row);
    return !!command||!!(args&&Object.keys(args).length);
  }
  function _anchorSceneToolRowsCanNameMatch(existing, incoming){
    if(!_anchorSceneToolRowsHaveCompatibleNames(existing,incoming)) return false;
    if(_anchorSceneToolRowHasInvocationEvidence(existing)&&_anchorSceneToolRowHasInvocationEvidence(incoming)){
      return _anchorSceneToolRowsHaveCompatibleInvocation(existing,incoming);
    }
    return true;
  }
  function _anchorSceneMatchingContentToolRow(contentToolRows, incomingRow, ordinal, usedRows, incomingTotal, idFlexibleRows){
    if(!Array.isArray(contentToolRows)||!incomingRow) return null;
    const incomingTid=incomingRow.tool_call_id||(incomingRow.tool&&incomingRow.tool.id);
    for(const row of contentToolRows){
      if(!row||usedRows.has(row)) continue;
      const tid=row.tool_call_id||(row.tool&&row.tool.id);
      if(tid&&incomingTid&&tid===incomingTid) return row;
    }
    if(contentToolRows.length===1&&Number(incomingTotal)===1){
      const onlyRow=contentToolRows[0];
      if(onlyRow&&!usedRows.has(onlyRow)&&_anchorSceneToolRowsCanNameMatch(onlyRow,incomingRow)) return onlyRow;
    }
    const availableRows=contentToolRows.filter(row=>row&&!usedRows.has(row));
    if(availableRows.length===1){
      if(Number(incomingTotal)===1&&_anchorSceneToolRowsCanNameMatch(availableRows[0],incomingRow)) return availableRows[0];
      if(
        _anchorSceneToolRowsHaveCompatibleNames(availableRows[0],incomingRow)&&
        _anchorSceneToolRowsHaveCompatibleInvocation(availableRows[0],incomingRow)
      ) return availableRows[0];
    }
    const reusableRows=contentToolRows.filter(row=>row&&usedRows.has(row));
    if(
      reusableRows.length===1&&
      Number(incomingTotal)===1&&
      (
        (
          _anchorSceneToolRowId(reusableRows[0])&&
          _anchorSceneToolRowId(incomingRow)&&
          _anchorSceneToolRowId(reusableRows[0])===_anchorSceneToolRowId(incomingRow)
        )||
        (
          idFlexibleRows&&
          idFlexibleRows.has(reusableRows[0])&&
          _anchorSceneToolRowsHaveSameStartedAt(reusableRows[0],incomingRow)&&
          _anchorSceneToolRowsHaveCompatibleBody(reusableRows[0],incomingRow)
        )
      )&&
      _anchorSceneToolRowsHaveCompatibleNames(reusableRows[0],incomingRow)&&
      _anchorSceneToolRowsHaveCompatibleInvocation(reusableRows[0],incomingRow)
    ) return reusableRows[0];
    for(const row of contentToolRows){
      if(!row||usedRows.has(row)) continue;
      const tid=row.tool_call_id||(row.tool&&row.tool.id);
      if(!tid&&!incomingTid&&_anchorSceneToolRowsCanNameMatch(row,incomingRow)) return row;
    }
    return null;
  }
  function _anchorSceneMessageReasoningText(message){
    if(!message||typeof message!=='object') return '';
    return String(message.reasoning||message._reasoning||message.reasoning_content||message.thinking||'');
  }
  function _anchorSceneRowsFromContentParts(message, messageIndex, options){
    if(!_anchorSceneMessageHasContentToolUse(message)) return null;
    options=(options&&typeof options==='object')?options:{};
    const isFinalMessage=!!options.isFinalMessage;
    const rows=[];
    const content=Array.isArray(message.content)?message.content:[];
    let lastToolIndex=-1;
    for(let i=0;i<content.length;i+=1){
      const part=content[i];
      if(part&&typeof part==='object'&&part.type==='tool_use') lastToolIndex=i;
    }
    for(let i=0;i<content.length;i+=1){
      const part=content[i];
      if(!part||typeof part!=='object'){
        if(isFinalMessage&&i>lastToolIndex) continue;
        const text=_anchorSceneContentText(part);
        if(_anchorSceneCleanText(text)) rows.push(_anchorSceneProseRow(text,rows.length,messageIndex));
        continue;
      }
      if(part.type==='text'||part.type==='input_text'||part.type==='output_text'){
        if(isFinalMessage&&i>lastToolIndex&&_anchorSceneContentVisibleText(part)) continue;
        const text=_anchorSceneContentText(part);
        if(_anchorSceneCleanText(text)) rows.push(_anchorSceneProseRow(text,rows.length,messageIndex));
        continue;
      }
      if(part.type==='thinking'||part.type==='reasoning'){
        const text=_anchorSceneContentText(part);
        if(_anchorSceneCleanText(text)) rows.push(_anchorSceneThinkingRow(text,rows.length,messageIndex));
        continue;
      }
      if(part.type==='tool_use'){
        rows.push(_anchorSceneToolRowFromCall(_anchorSceneContentTool(part),rows.length,messageIndex));
      }
    }
    return rows;
  }
  // #4622: a settled tool row built from messages[].tool_calls (state.db/sidecar)
  // can lack the result body — terminal stdout, or the diff/output that a
  // patch/edit card renders — because the persisted row carries only a short
  // preview (or, on a cold/paginated load, nothing). The full body lives on the
  // live S.toolCalls entry at settle time. When a settled row and a live call
  // match by tool id, restore the missing body fields from the live call onto
  // the settled row's tool+payload (only when the settled value is empty — never
  // clobber a genuine persisted body), so the rebuilt card shows full output +
  // the Show-more expander + the rendered diff. Returns true if it enriched.
  function _enrichSettledToolRowBodyFromLive(row, live){
    if(!row||typeof row!=='object'||!live||typeof live!=='object') return false;
    const tool=(row.tool&&typeof row.tool==='object')?row.tool:(row.tool={});
    const payload=(row.payload&&typeof row.payload==='object')?row.payload:(row.payload={});
    let enriched=false;
    const _empty=v=>v===undefined||v===null||v==='';
    // Result body: _anchorSceneToolCallFromRow renders tool.snippet||payload.snippet
    // (||payload.result||payload.output) as the card output + diff source, so
    // restore the snippet onto both tool+payload when the settled row has none.
    const liveSnippet=_anchorSceneStringPayload(live.snippet||live.result||live.output);
    // Restore the live body when the settled snippet is missing OR is a bounded
    // preview of the live one. The backend persists a capped preview
    // (_TOOL_RESULT_SNIPPET_MAX = 4000 chars in api/streaming.py), so a long
    // terminal/tool output settles to that 4000-char prefix, not to empty —
    // #4622's actual symptom. Treat a settled snippet as restorable when the
    // live snippet is strictly longer AND the settled value is a prefix of it
    // AND the settled value is at/over the persistence cap (i.e. it's a
    // truncated preview, not a genuinely short real value we must not clobber).
    const _SETTLED_SNIPPET_CAP=4000;
    const _isBoundedPreview=(settled,full)=>(
      typeof settled==='string'&&typeof full==='string'&&
      full.length>settled.length&&settled.length>=_SETTLED_SNIPPET_CAP&&
      full.startsWith(settled)
    );
    const _settledSnippet=(!_empty(tool.snippet)?tool.snippet:(!_empty(payload.snippet)?payload.snippet:''));
    const _snippetRestorable=(_empty(tool.snippet)&&_empty(payload.snippet))||_isBoundedPreview(_settledSnippet,liveSnippet);
    if(liveSnippet&&_snippetRestorable){
      tool.snippet=liveSnippet; payload.snippet=liveSnippet; enriched=true;
    }
    // Command (shell detail-lead) + args (diff/input reconstruction, the "Full" tab).
    const liveCommand=_anchorSceneStringPayload(live.command||live.raw_command);
    if(liveCommand&&_empty(tool.command)&&_empty(payload.command)){
      tool.command=liveCommand; payload.command=liveCommand; enriched=true;
    }
    if(!_empty(live.started_at)&&_empty(tool.started_at)&&_empty(payload.started_at)){
      tool.started_at=live.started_at; payload.started_at=live.started_at; enriched=true;
    }
    const liveArgs=_anchorSceneToolArgs(live);
    if(liveArgs&&typeof liveArgs==='object'&&Object.keys(liveArgs).length){
      const mergeMissingArgs=(existing)=>{
        const base=(existing&&typeof existing==='object'&&!Array.isArray(existing))?{...existing}:{};
        let changed=!(existing&&typeof existing==='object'&&!Array.isArray(existing));
        for(const [key,value] of Object.entries(liveArgs)){
          if(!Object.prototype.hasOwnProperty.call(base,key)){
            base[key]=value;
            changed=true;
          }
        }
        return changed?base:existing;
      };
      const nextToolArgs=mergeMissingArgs(tool.args);
      const nextPayloadArgs=mergeMissingArgs(payload.args);
      if(nextToolArgs!==tool.args){ tool.args=nextToolArgs; enriched=true; }
      if(nextPayloadArgs!==payload.args){ payload.args=nextPayloadArgs; enriched=true; }
    }
    return enriched;
  }
  function _anchorSceneRowsByMessageIndex(messages, turnStart, lastAsstIndex, options){
    options=(options&&typeof options==='object')?options:{};
    const byIdx=new Map();
    const add=(idx,row)=>{
      if(!byIdx.has(idx)) byIdx.set(idx,[]);
      byIdx.get(idx).push(row);
    };
    // Pre-index S.toolCalls by assistant_msg_idx for O(m+n) lookup
    const toolsByIdx=new Map();
    if(S.toolCalls) for(const tc of S.toolCalls){
      const ti=typeof tc.toolIdx==='number'? tc.toolIdx : parseInt(tc.assistant_msg_idx,10);
      if(Number.isFinite(ti)){
        if(!toolsByIdx.has(ti)) toolsByIdx.set(ti,[]);
        toolsByIdx.get(ti).push(tc);
      }
    }
    let encounter=0;
    const endIndex=options&&options.includeFinal?lastAsstIndex+1:lastAsstIndex;
    for(let idx=turnStart+1;idx<endIndex;idx+=1){
      const message=messages[idx];
      if(!message||message.role!=='assistant') continue;
      const pool=[];
      const text=_anchorSceneMessageText(message);
      const contentRows=_anchorSceneRowsFromContentParts(message,idx,{isFinalMessage:idx===lastAsstIndex});
      const hasOrderedContentRows=Array.isArray(contentRows)&&contentRows.length>0;
      const contentToolRows=[];
      const usedContentToolRows=new Set();
      const idFlexibleContentToolRows=new Set();
      const seenToolIds=new Set();
      const rowByToolId=new Map();
      if(hasOrderedContentRows){
        for(const row of contentRows){
          pool.push({...row,_phase:1,_encounter:encounter++,_fromContent:true});
          const tid=row.tool_call_id||(row.tool&&row.tool.id);
          if(tid){ seenToolIds.add(tid); rowByToolId.set(tid,row); }
          if(row.role==='tool') contentToolRows.push(row);
        }
      }else if(_anchorSceneCleanText(text)){
        pool.push({..._anchorSceneProseRow(text,0,idx),_phase:2,_encounter:encounter++});
      }
      const reasoning=_anchorSceneMessageReasoningText(message);
      if(_anchorSceneCleanText(reasoning)&&_anchorSceneTextKey(reasoning)!==_anchorSceneTextKey(text)){
        pool.push({..._anchorSceneThinkingRow(reasoning,0,idx),_phase:0,_encounter:encounter++});
      }
      const messageTools=[];
      if(Array.isArray(message.tool_calls)) messageTools.push(...message.tool_calls);
      if(Array.isArray(message._partial_tool_calls)) messageTools.push(...message._partial_tool_calls);
      let messageToolOrdinal=0;
      for(const tool of messageTools){
        const row=_anchorSceneToolRowFromCall(tool,0,idx);
        const tid=row.tool_call_id||(row.tool&&row.tool.id);
        if(tid&&seenToolIds.has(tid)){
          const existing=rowByToolId.get(tid);
          if(existing){
            _enrichSettledToolRowBodyFromLive(existing, tool);
            if(contentToolRows.includes(existing)) usedContentToolRows.add(existing);
          }
          messageToolOrdinal+=1;
          continue;
        }
        const contentMatch=_anchorSceneMatchingContentToolRow(contentToolRows,row,messageToolOrdinal,usedContentToolRows,messageTools.length,idFlexibleContentToolRows);
        if(contentMatch){
          if(_anchorSceneToolRowsHaveDifferentExplicitIds(contentMatch,row)) idFlexibleContentToolRows.add(contentMatch);
          _enrichSettledToolRowBodyFromLive(contentMatch, tool);
          if(tid){ seenToolIds.add(tid); rowByToolId.set(tid,contentMatch); }
          usedContentToolRows.add(contentMatch);
          messageToolOrdinal+=1;
          continue;
        }
        pool.push({...row,_phase:1,_encounter:encounter++});
        if(tid){ seenToolIds.add(tid); rowByToolId.set(tid,row); }
        messageToolOrdinal+=1;
      }
      // Merge S.toolCalls for this index, dedup by tool id. When a live call
      // matches a settled row already in the pool, don't just skip it —
      // restore any result body the settled row is missing (#4622): the live
      // S.toolCalls entry carries the full terminal output / patch diff that the
      // persisted state.db row may have dropped to a short preview or nothing.
      let liveToolOrdinal=0;
      for(const tool of (toolsByIdx.get(idx)||[])){
        if(!tool||typeof tool!=='object') continue;
        const toolIdx=Number(tool.assistant_msg_idx);
        if(!Number.isFinite(toolIdx)||toolIdx!==idx) continue;
        const row=_anchorSceneToolRowFromCall(tool,0,idx);
        const tid=row.tool_call_id||(row.tool&&row.tool.id);
        if(tid&&seenToolIds.has(tid)){
          const existing=rowByToolId.get(tid);
          if(existing){
            _enrichSettledToolRowBodyFromLive(existing, tool);
            if(contentToolRows.includes(existing)) usedContentToolRows.add(existing);
          }
          liveToolOrdinal+=1;
          continue;
        }
        const liveTools=toolsByIdx.get(idx)||[];
        const contentMatch=_anchorSceneMatchingContentToolRow(contentToolRows,row,liveToolOrdinal,usedContentToolRows,liveTools.length,idFlexibleContentToolRows);
        if(contentMatch){
          if(_anchorSceneToolRowsHaveDifferentExplicitIds(contentMatch,row)) idFlexibleContentToolRows.add(contentMatch);
          _enrichSettledToolRowBodyFromLive(contentMatch, tool);
          if(tid){ seenToolIds.add(tid); rowByToolId.set(tid,contentMatch); }
          usedContentToolRows.add(contentMatch);
          liveToolOrdinal+=1;
          continue;
        }
        if(tid){ seenToolIds.add(tid); rowByToolId.set(tid,row); }
        pool.push({...row,_phase:1,_encounter:encounter++});
        liveToolOrdinal+=1;
      }
      // Stable sort by (phase, started_at, encounter). Once a message has an
      // ordered content[] scene, preserve that content bucket order exactly.
      const useStartedAt=!hasOrderedContentRows;
      pool.sort((a,b)=>{
        if(a._phase!==b._phase) return a._phase-b._phase;
        if(useStartedAt){
          const aTime=(a.tool&&a.tool.started_at!=null)?a.tool.started_at:Infinity;
          const bTime=(b.tool&&b.tool.started_at!=null)?b.tool.started_at:Infinity;
          if(aTime!==bTime) return aTime-bTime;
        }
        return a._encounter-b._encounter;
      });
      // Emit with sequential order_index values, strip temp props.
      // Rows were built with orderIndex=0, so their row_id/seq still encode 0.
      // Rewrite order_index AND regenerate the index-derived identity fields
      // (row_id/seq) from the final per-bucket position, so two anonymous rows
      // (no tool id) at the same message index don't collide on the same row_id
      // and get silently deduped by _completeSettledAnchorSceneForTurn().
      for(const row of pool){
        const {_phase,_encounter,_fromContent,...clean}=row;
        const oi=byIdx.has(idx)?byIdx.get(idx).length:0;
        clean.order_index=oi;
        clean.seq=oi;
        if(clean.identity&&typeof clean.identity==='object') clean.identity={...clean.identity,seq:oi};
        // Tool rows with a tool id carry a tid-based row_id (already unique) —
        // only regenerate the default index-based row_id form.
        const indexRowId=`settled:${activeSid||'session'}:${streamId||'stream'}:${clean.role}:${idx}:0`;
        if(clean.row_id===indexRowId){
          clean.row_id=`settled:${activeSid||'session'}:${streamId||'stream'}:${clean.role}:${idx}:${oi}`;
        }
        add(idx,clean);
      }
    }
    return byIdx;
  }
  function _anchorSceneExistingRowKey(row){
    if(!row||typeof row!=='object') return '';
    if(row.role==='tool'){
      const tool=row.tool&&typeof row.tool==='object'?row.tool:{};
      return `tool:${row.tool_call_id||tool.id||tool.tid||tool.tool_call_id||tool.tool_use_id||tool.call_id||row.row_id||''}`;
    }
    if(row.role==='prose'||row.role==='thinking'){
      const identity=row.identity&&typeof row.identity==='object'?row.identity:{};
      const durableId=row.local_id||row.row_id||row.event_id||identity.local_id||identity.row_id||identity.event_id;
      if(durableId) return `${row.role}:id:${durableId}`;
      return `${row.role}:${_anchorSceneTextKey(row.text)}`;
    }
    return `${row.role||row.kind}:${row.source_event_type||''}:${row.status||''}:${row.row_id||''}`;
  }
  function _anchorSceneRowHasLiveIdentity(row){
    if(!row||typeof row!=='object') return false;
    const identity=row.identity&&typeof row.identity==='object'?row.identity:{};
    const values=[row.row_id,row.local_id,row.event_id,identity.local_id,identity.event_id];
    if(values.some(value=>String(value||'').startsWith('live-'))) return true;
    // Provider tool-call IDs do not use the live prefix. A stream owner without
    // a settled assistant index still identifies a projected live row.
    const group=row.group&&typeof row.group==='object'?row.group:{};
    const hasStreamOwner=!!(row.stream_id||row.run_id||identity.stream_id||identity.run_id);
    const hasAssistantMessageIndex=group.assistant_msg_idx!==undefined&&group.assistant_msg_idx!==null;
    return hasStreamOwner&&!hasAssistantMessageIndex;
  }
  function _anchorSceneMessageRowsHaveThinking(messageRows){
    if(!(messageRows instanceof Map)) return false;
    for(const bucket of messageRows.values()){
      if(Array.isArray(bucket)&&bucket.some(row=>row&&row.role==='thinking')) return true;
    }
    return false;
  }
  function _anchorSceneSettleLiveRunningRow(row, hasSettledThinking){
    if(!row||typeof row!=='object') return row;
    if(row.role!=='thinking'&&row.role!=='prose'&&row.role!=='tool') return row;
    if(String(row.status||'').toLowerCase()!=='running') return row;
    if(!_anchorSceneRowHasLiveIdentity(row)) return row;
    if(row.role==='thinking'&&hasSettledThinking) return null;
    const sealed={...row,status:'completed'};
    if(row.payload&&typeof row.payload==='object'){
      sealed.payload={...row.payload,status:'completed'};
      if(row.role==='tool') sealed.payload.done=true;
    }
    if(row.role==='tool'&&row.tool&&typeof row.tool==='object'){
      sealed.tool={...row.tool,done:true};
    }
    return sealed;
  }
  function _anchorSceneRowLooksLikeFinalAnswer(rowTextKey, finalKey){
    if(!rowTextKey||!finalKey) return false;
    if(rowTextKey===finalKey) return true;
    // #4587: align with the renderer's _anchorSceneProseMatchesFinalAnswer — a
    // prefix-like overlap only counts as "the final answer" (and is dropped from
    // the scene) when it's a NEAR-complete match (ratio>=0.9). A shorter
    // intermediate-prose row that merely happens to be a prefix of the final
    // answer is legitimate progress narration and must be PRESERVED, not dropped.
    if(!(finalKey.startsWith(rowTextKey)||rowTextKey.startsWith(finalKey))) return false;
    const shorter=Math.min(rowTextKey.length,finalKey.length);
    const longer=Math.max(rowTextKey.length,finalKey.length);
    return shorter>=80&&longer>0&&(shorter/longer)>=0.9;
  }
  function _anchorSceneRowTextOverlapsExisting(rowTextKey, seenTextKeys){
    if(!rowTextKey||!Array.isArray(seenTextKeys)) return false;
    for(const existing of seenTextKeys){
      if(!existing) continue;
      if(rowTextKey===existing) return true;
      const minLen=Math.min(rowTextKey.length,existing.length);
      if(minLen>=80&&(rowTextKey.includes(existing)||existing.includes(rowTextKey))) return true;
    }
    return false;
  }
  function _anchorSceneTurnDurationForSettlement(lastAsst, base){
    if(lastAsst&&lastAsst._turnDuration!==undefined&&lastAsst._turnDuration!==null) return lastAsst._turnDuration;
    if(base&&base.turn_duration!==undefined&&base.turn_duration!==null) return base.turn_duration;
    const session=(typeof S!=='undefined'&&S&&S.session)?S.session:null;
    // The `pending_started_at` fallback below is the START of an IN-FLIGHT turn.
    // For a SETTLED turn that recorded no live duration, computing
    // `now - pending_started_at` is wrong: pending_started_at is either stale
    // (left over from an earlier turn / a session that sat idle) or belongs to a
    // different, still-pending turn — which rendered a bogus "Processed 15h 32m"
    // on fresh conversations (#4930). Only use it while a turn is actually in
    // flight; otherwise show no duration rather than a fabricated one.
    const turnInFlight=!!(session&&(session.active_stream_id||session.pending_user_message));
    if(!turnInFlight) return undefined;
    const candidates=[
      session&&session.pending_started_at,
      session&&session.active_started_at,
      session&&session.run_started_at,
      session&&session.started_at,
    ];
    for(const raw of candidates){
      const started=Number(raw);
      if(Number.isFinite(started)&&started>0){
        const elapsed=(Date.now()/1000)-started;
        if(Number.isFinite(elapsed)&&elapsed>=0) return elapsed;
      }
    }
    return undefined;
  }
  function _completeSettledAnchorSceneForTurn(messages, lastAsstIndex, projectedScene){
    if(!Array.isArray(messages)||lastAsstIndex<0) return projectedScene;
    const lastAsst=messages[lastAsstIndex];
    if(!lastAsst||lastAsst.role!=='assistant') return projectedScene;
    let turnStart=-1;
    for(let idx=lastAsstIndex-1;idx>=0;idx-=1){
      if(messages[idx]&&messages[idx].role==='user'){
        turnStart=idx;
        break;
      }
    }
    const base=(projectedScene&&typeof projectedScene==='object')?projectedScene:{};
    const sceneMode=base.mode==='transparent_stream'||base.mode==='hide_all_activity' ? base.mode : _anchorSceneActiveMode();
    const messageFinalAnswer=_anchorSceneFinalAnswerText(lastAsst);
    const finalAnswer=_anchorSceneCleanText(messageFinalAnswer)
      ? messageFinalAnswer
      : (typeof base.final_answer==='string'?base.final_answer:'');
    const finalKey=_anchorSceneTextKey(finalAnswer);
    const messageRows=_anchorSceneRowsByMessageIndex(messages,turnStart,lastAsstIndex,{includeFinal:true});
    const hasSettledThinking=_anchorSceneMessageRowsHaveThinking(messageRows);
    const rows=[];
    const seen=new Set();
    const seenTextKeys=[];
    const projectedRows=Array.isArray(base.activity_rows)?base.activity_rows:[];
    // ── provenance-aware projection mirror tracking ────────────
    // (allocated below, after the final-answer guards are defined, so slots
    // are reserved only by projected rows that survive running-row
    // settlement, final-answer filtering, and same-ID coalescing)
    // #5758 gap: final-segment eligibility must be judged against the LIVE
    // projection's own chronology. The settled per-message tool rows appended
    // into orderedRows above re-list tools that ran EARLIER in the turn, so an
    // index over the combined list pushes the "after the last tool row"
    // boundary past the final segment's live-prose accumulator — its stale
    // prefix snapshot then survives into the persisted scene and renders as a
    // duplicate of the answer's beginning. A live-prose row belongs to the
    // final segment iff no PROJECTED tool row follows it; pre-tool narration
    // that happens to prefix the final answer stays protected.
    const lastProjectedToolIndex=projectedRows.reduce((last,row,idx)=>(row&&row.role==='tool')?idx:last,-1);
    const finalSegmentLiveProseRows=new WeakSet();
    projectedRows.forEach((row,idx)=>{
      if(idx>lastProjectedToolIndex&&row&&row.role==='prose'&&row.kind==='process_prose'&&String(row.source_event_type||'')==='token'&&String(row.local_id||'').startsWith('live-prose:')) finalSegmentLiveProseRows.add(row);
    });
    const rowIsLiveTokenFinalPrefix=(row,textKey,finalSegmentEligible)=>finalSegmentEligible&&row&&row.role==='prose'&&row.kind==='process_prose'&&String(row.source_event_type||'')==='token'&&String(row.local_id||'').startsWith('live-prose:')&&textKey&&finalKey&&textKey.length<finalKey.length&&finalKey.startsWith(textKey);
    // ── provenance-aware projection mirror tracking ────────────
    // Mirror slots are allocated ONLY from projected rows that survive
    // running-row settlement (_anchorSceneSettleLiveRunningRow), the
    // final-answer guards, and same-ID coalescing. A projected running
    // thinking row that is discarded because settled thinking replaced it
    // must not reserve a mirror slot, or its settled replacement would be
    // consumed as a mirror and the thinking would disappear entirely.
    // Mirror capacity is keyed by ROLE + normalized text, never by text alone:
    // a projected PROSE row and a settled THINKING row can carry the same
    // normalized text (the content-parts path emits prose and thinking
    // independently and does not reject cross-role text equality). Keyed by
    // text alone, a surviving projected prose row reserved a slot that an
    // EARLIER settled thinking row of the same text then consumed, so the
    // settled thinking disappeared and the real settled prose survived as a
    // duplicate.
    const _mirrorSlotKey=(role,textKey)=>`${String(role||'').toLowerCase()}\u0000${textKey}`;
    const projectedMirrorSlots={};
    const _idToLatestSlot={};
    for(const row of projectedRows){
      if(!row||row.role==='terminal'||(row.role!=='prose'&&row.role!=='thinking')) continue;
      // Running rows discarded by settlement (e.g. projected running thinking
      // with a settled-thinking replacement) allocate no slot.
      const settledRow=_anchorSceneSettleLiveRunningRow(row,hasSettledThinking);
      if(!settledRow||typeof settledRow!=='object') continue;
      const finalSegmentEligible=finalSegmentLiveProseRows.has(row);
      const textKey=_anchorSceneTextKey(settledRow.text);
      if(!textKey) continue;
      // Rows dropped by the final-answer guards allocate no slot either.
      if(rowIsLiveTokenFinalPrefix(settledRow,textKey,finalSegmentEligible)) continue;
      if(_anchorSceneRowLooksLikeFinalAnswer(textKey,finalKey)) continue;
      const key=_anchorSceneExistingRowKey(settledRow)||'__no_key__';
      const slotKey=_mirrorSlotKey(settledRow.role,textKey);
      const prevSlot=_idToLatestSlot[key];
      if(prevSlot){
        if(prevSlot!==slotKey){
          // Same identity re-appeared under a different role/text key: move its
          // single slot to the latest key instead of allocating a second one.
          projectedMirrorSlots[prevSlot]=(projectedMirrorSlots[prevSlot]||1)-1;
          if(projectedMirrorSlots[prevSlot]<=0) delete projectedMirrorSlots[prevSlot];
          _idToLatestSlot[key]=slotKey;
          projectedMirrorSlots[slotKey]=(projectedMirrorSlots[slotKey]||0)+1;
        }
        // Same key + same role/text: the identity already holds one slot; do not
        // double-count repeated snapshots of the same identity.
      }else{
        _idToLatestSlot[key]=slotKey;
        projectedMirrorSlots[slotKey]=(projectedMirrorSlots[slotKey]||0)+1;
      }
    }
    const _projectedSlotKeys=Object.keys(projectedMirrorSlots);
    // ── end provenance tracking ────────────────────────────────
    const _consumeMirror=(role,textKey)=>{
      if(!role||!textKey) return false;
      const slotKey=_mirrorSlotKey(role,textKey);
      if(!projectedMirrorSlots[slotKey]) return false;
      if(projectedMirrorSlots[slotKey]<=0) return false;
      projectedMirrorSlots[slotKey]-=1;
      return true;
    };
    const _tryNearOverlapMirror=(role,textKey)=>{
      if(!role||!textKey||textKey.length<80) return false;
      const selfKey=_mirrorSlotKey(role,textKey);
      const rolePrefix=`${String(role||'').toLowerCase()}\u0000`;
      for(const slotKey of _projectedSlotKeys){
        // Near-overlap capacity is role-scoped too: a thinking write-up that
        // happens to contain a projected prose prefix is a different identity
        // class and must not be consumed by the prose mirror.
        if(slotKey===selfKey||slotKey.indexOf(rolePrefix)!==0) continue;
        const pk=slotKey.slice(rolePrefix.length);
        if(!pk||pk.length<80) continue;
        if(pk.includes(textKey)||textKey.includes(pk)){
          if(projectedMirrorSlots[slotKey]>0){
            projectedMirrorSlots[slotKey]-=1;
            return true;
          }
        }
      }
      return false;
    };
    const pushRow=(row,origin)=>{
      if(!row||typeof row!=='object') return;
      const finalSegmentEligible=finalSegmentLiveProseRows.has(row);
      row=_anchorSceneSettleLiveRunningRow(row,hasSettledThinking);
      if(!row||typeof row!=='object') return;
      const textKey=_anchorSceneTextKey(row.text);
      if(rowIsLiveTokenFinalPrefix(row,textKey,finalSegmentEligible)) return;
      const isTextual=row.role==='prose'||row.role==='thinking';
      if(isTextual&&_anchorSceneRowLooksLikeFinalAnswer(textKey,finalKey)) return;
      const key=_anchorSceneExistingRowKey(row);
      // ── same-identity enrichment: keep latest/richest value ──
      if(key&&seen.has(key)){
        const existingIdx=rows.findIndex(r=>_anchorSceneExistingRowKey(r)===key);
        if(isTextual&&existingIdx>=0){
          rows[existingIdx]={...rows[existingIdx],...row,display_hint:_anchorSceneRowDisplayHintForMode(row,sceneMode)};
        }
        return;
      }
      if(key) seen.add(key);
      // ── provenance-aware mirror consumption (settled rows) ───
      if(origin==='settled'&&isTextual&&textKey){
        if(_consumeMirror(row.role,textKey)) return;
        // Fallback: near-overlap mirror matching for >=80 char texts
        if(_tryNearOverlapMirror(row.role,textKey)) return;
      }
      // ── legacy text-only dedup ────────────────────────────────────
      // Exact-text dedup applies only to rows without a durable ID
      // (rows with IDs are already deduped by _anchorSceneExistingRowKey).
      // Long-text ≥80 near-overlap protection applies unconditionally.
      if(isTextual&&textKey){
        const hasDurableId=!!(row.local_id||row.row_id||row.event_id||(row.identity&&(row.identity.local_id||row.identity.row_id||row.identity.event_id)));
        if(!hasDurableId){
          if(_anchorSceneRowTextOverlapsExisting(textKey,seenTextKeys)) return;
          seenTextKeys.push(textKey);
        }else if(textKey.length>=80){
          // For rows that carry a durable ID, only the >=80 char near-overlap leg applies
          if(_anchorSceneRowTextOverlapsExisting(textKey,seenTextKeys)) return;
        }
      }
      rows.push({
        ...row,
        display_hint:_anchorSceneRowDisplayHintForMode(row,sceneMode),
        order_index:rows.length,
        seq:rows.length,
      });
    };
    // Phase 1: projected non-terminal rows
    for(const row of projectedRows){
      if(row&&row.role==='terminal') continue;
      pushRow(row,'projected');
    }
    // Phase 2: settled/backfill rows (from per-message buckets)
    for(let idx=turnStart+1;idx<=lastAsstIndex;idx+=1){
      const bucket=messageRows.get(idx)||[];
      for(const row of bucket) pushRow(row,'settled');
    }
    // Phase 3: projected terminal rows
    for(const row of projectedRows){
      if(row&&row.role==='terminal') pushRow(row,'projected');
    }
    const scene={
      ...base,
      version:'activity_scene_v1',
      mode:sceneMode,
      identity:{
        ...((base.identity&&typeof base.identity==='object')?base.identity:{}),
        source_message_refs:messages.slice(turnStart+1,lastAsstIndex+1)
          .filter(m=>m&&m.role==='assistant')
          .map(m=>_anchorSceneMessageRef(m)),
      },
      lifecycle:(base.lifecycle&&typeof base.lifecycle==='object')?{...base.lifecycle}:{},
      final_answer:_anchorSceneCleanText(finalAnswer)?finalAnswer:'',
      final_message_ref:_anchorSceneMessageRef(lastAsst),
      turn_duration:_anchorSceneTurnDurationForSettlement(lastAsst,base),
      terminal_state:base.terminal_state||((base.lifecycle&&base.lifecycle.terminal_state)||null),
      activity_rows:rows,
    };
    return scene;
  }
  let _persistAnchorSceneWarned=false;
  function _anchorSceneMessageOffsetForPersist(){
    const raw=(typeof _oldestIdx!=='undefined')?_oldestIdx:0;
    const offset=Number(raw);
    return Number.isFinite(offset)&&offset>0?Math.floor(offset):0;
  }
  function _anchorSceneAbsoluteMessageIndexForPersist(messageIndex, offset){
    const idx=Number(messageIndex);
    const off=Number(offset);
    if(!Number.isFinite(idx)||idx<0) return messageIndex;
    return idx+(Number.isFinite(off)&&off>0?Math.floor(off):0);
  }
  function _persistSettledAnchorScene(message, scene, messageIndex){
    if(!activeSid||!message||!scene||typeof api!=='function') return;
    try{
      const messageOffset=_anchorSceneMessageOffsetForPersist();
      api('/api/session/anchor-scene',{
        method:'POST',
        timeoutMs:8000,
        timeoutToast:false,
        body:JSON.stringify({
          session_id:activeSid,
          stream_id:streamId,
          message_index:_anchorSceneAbsoluteMessageIndexForPersist(messageIndex,messageOffset),
          message_window_index:messageIndex,
          message_offset:messageOffset,
          message_ref:_anchorSceneMessageRef(message),
          scene,
        }),
      }).catch(err=>{
        if(!_persistAnchorSceneWarned&&typeof console!=='undefined'&&console.warn){
          _persistAnchorSceneWarned=true;
          console.warn('anchor activity scene persistence failed',err);
        }
      });
    }catch(err){
      if(!_persistAnchorSceneWarned&&typeof console!=='undefined'&&console.warn){
        _persistAnchorSceneWarned=true;
        console.warn('anchor activity scene persistence failed',err);
      }
    }
  }
  function _anchorSceneHasWorklogWorthyRows(scene){
    if(scene&&scene.mode==='hide_all_activity') return false;
    if(typeof window!=='undefined'&&typeof window.isFinalAnswerOnlyMode==='function'&&window.isFinalAnswerOnlyMode()) return false;
    // A worklog (the collapsible "已处理 …" rail) is only meaningful when the turn
    // actually DID worklog-worthy work — a tool call, a thinking/reasoning pass, or
    // a compression lifecycle card. A turn that only streamed prose (e.g. a long
    // plain-text answer, or a degeneration burst that flooded the body with repeated
    // tokens) projects an activity scene whose rows are ALL `prose`/`terminal`. Folding
    // such a turn into a collapsed worklog hides the whole answer and, at STREAM_DONE,
    // shrinks the transcript by the full streamed height → the browser clamps a
    // bottom-pinned viewport back to the top (the "jump back" report). Require at least
    // one genuinely worklog-worthy row before promoting the turn to a worklog.
    const rows=Array.isArray(scene&&scene.activity_rows)?scene.activity_rows:[];
    for(const row of rows){
      if(!row||typeof row!=='object') continue;
      const role=String(row.role||'');
      if(role==='tool'||role==='thinking') return true;
      if(role==='lifecycle'){
        const source=String(row.source_event_type||'');
        // compression cards are worklog-worthy; a bare terminal/done lifecycle is not.
        if(source==='compressing'||source==='compressed') return true;
      }
    }
    return false;
  }
  function _anchorSceneHasOwnedOutcomes(scene){
    return !!(
      (Array.isArray(scene&&scene.artifacts)&&scene.artifacts.length)
      || (Array.isArray(scene&&scene.side_effects)&&scene.side_effects.length)
    );
  }
  function _attachProjectedAnchorSceneToLastAssistant(messages, targetMessage=null, targetIndex=null){
    if(!_anchorRegistry||!Array.isArray(messages)) return false;
    let lastAsst=targetMessage;
    let lastAsstIndex=Number.isInteger(targetIndex)?targetIndex:-1;
    if(lastAsst){
      if(lastAsstIndex<0||messages[lastAsstIndex]!==lastAsst) return false;
    }else{
      for(let i=messages.length-1;i>=0;i--){
        const candidate=messages[i];
        if(candidate&&candidate.role==='assistant'){
          lastAsst=candidate;
          lastAsstIndex=i;
          break;
        }
      }
    }
    if(!lastAsst) return false;
    const projectedScene=_projectLiveAnchorActivityScene();
    const scene=_completeSettledAnchorSceneForTurn(messages,lastAsstIndex,projectedScene);
    const hasOwnedOutcomes=_anchorSceneHasOwnedOutcomes(scene);
    if(scene&&Array.isArray(scene.activity_rows)&&(scene.activity_rows.length||hasOwnedOutcomes)){
      const hasWorklogRows=_anchorSceneHasWorklogWorthyRows(scene);
      const shouldPersistScene=hasWorklogRows||scene.mode==='hide_all_activity'||hasOwnedOutcomes;
      if(!shouldPersistScene) return false;
      let sceneKey='';
      try{ sceneKey=JSON.stringify(scene); }catch(_){ sceneKey=''; }
      if(
        sceneKey &&
        lastAsst._anchor_stream_id===streamId &&
        lastAsst._anchor_scene_persist_key===sceneKey
      ) return hasWorklogRows;
      lastAsst._anchor_stream_id=streamId;
      lastAsst._anchor_activity_scene=scene;
      lastAsst._anchor_scene_persist_key=sceneKey;
      _persistSettledAnchorScene(lastAsst, scene, lastAsstIndex);
      return hasWorklogRows;
    }
    return false;
  }
  function _settledAnchorRetryOwnerKey(messages, targetIndex, retryStreamId){
    if(!Array.isArray(messages)||!Number.isInteger(targetIndex)) return '';
    const target=messages[targetIndex];
    if(!target||target.role!=='assistant') return '';
    let turnStart=0;
    for(let idx=targetIndex-1;idx>=0;idx-=1){
      if(messages[idx]&&messages[idx].role==='user'){
        turnStart=idx;
        break;
      }
    }
    let hasStableOwnerSignal=false;
    const ownerRows=[];
    const addUnique=(items,value)=>{
      const normalized=String(value||'').trim();
      if(normalized&&!items.includes(normalized)) items.push(normalized);
    };
    for(let idx=turnStart;idx<=targetIndex;idx+=1){
      const message=messages[idx];
      if(!message||typeof message!=='object') return '';
      const explicitIds=[];
      for(const field of ['id','message_id','turn_id','_turn_id','run_id','_run_id']){
        addUnique(explicitIds,message[field]);
      }
      const toolCallIds=[];
      addUnique(toolCallIds,message.tool_call_id);
      const addToolOwner=(tool)=>{
        if(!tool||typeof tool!=='object') return;
        addUnique(toolCallIds,tool.id||tool.tid||tool.tool_call_id||tool.tool_use_id||tool.call_id);
      };
      for(const tool of (Array.isArray(message.tool_calls)?message.tool_calls:[])) addToolOwner(tool);
      for(const tool of (Array.isArray(message._partial_tool_calls)?message._partial_tool_calls:[])) addToolOwner(tool);
      for(const part of (Array.isArray(message.content)?message.content:[])) addToolOwner(part);
      explicitIds.sort();
      toolCallIds.sort();
      if(explicitIds.length||toolCallIds.length) hasStableOwnerSignal=true;
      ownerRows.push({
        message_ref:_anchorSceneMessageRef(message),
        reasoning:String(message.reasoning||message._reasoning||message.reasoning_content||message.thinking||'').replace(/\s+/g,' ').trim(),
        partial:!!message._partial,
        explicit_ids:explicitIds,
        tool_call_ids:toolCallIds,
      });
    }
    if(!hasStableOwnerSignal) return '';
    return JSON.stringify({
      session_id:activeSid||'',
      stream_id:String(retryStreamId||''),
      target_index:targetIndex,
      messages:ownerRows,
    });
  }
  function _retrySettledAnchorScene(targetMessage, targetIndex, retryStreamId, retryRegistry, retryOwnerKey){
    if(!targetMessage||!Number.isInteger(targetIndex)) return false;
    if(!S.session||S.session.session_id!==activeSid) return false;
    if(S.activeStreamId&&S.activeStreamId!==retryStreamId) return false;
    if(!_anchorRegistryMap||_anchorRegistryMap.get(retryStreamId)!==retryRegistry) return false;
    if(!Array.isArray(S.messages)) return false;
    const currentTarget=S.messages[targetIndex];
    if(currentTarget!==targetMessage){
      const currentOwnerKey=_settledAnchorRetryOwnerKey(S.messages,targetIndex,retryStreamId);
      if(!retryOwnerKey||!currentOwnerKey||currentOwnerKey!==retryOwnerKey) return false;
      if(targetMessage._anchor_stream_id===retryStreamId){
        if(currentTarget._anchor_stream_id==null) currentTarget._anchor_stream_id=targetMessage._anchor_stream_id;
        if(currentTarget._anchor_scene_persist_key==null) currentTarget._anchor_scene_persist_key=targetMessage._anchor_scene_persist_key;
        if(!currentTarget._anchor_activity_scene&&targetMessage._anchor_activity_scene){
          currentTarget._anchor_activity_scene=targetMessage._anchor_activity_scene;
        }
      }
    }
    return _attachProjectedAnchorSceneToLastAssistant(S.messages,currentTarget,targetIndex);
  }
  function _upsertAnchorProcessProse(displayText, options={}){
    const text=String(displayText||'').trim();
    if(!text||!_anchorRegistry) return null;
    const segmentSeq=Number(options.segmentSeq||_anchorSegmentSeq());
    const localId=`live-prose:${streamId}:${segmentSeq}`;
    const existing=_findAnchorActivityEventByLocalId(localId,'token');
    if(existing){
      const replaced=_replaceAnchorActivityEventByLocalId(localId,'token',{
        status:options.sealed?'completed':'running',
        payload:{text,activitySegmentSeq:segmentSeq,activityBurstId:_currentActivityBurstId},
      });
      if(options.render!==false) _renderAnchorLiveScene();
      return replaced;
    }
    _applyToAnchor('token',{
      text,
      local_id:localId,
      seq:_nextAnchorLocalSeq(),
      status:options.sealed?'completed':'running',
      activitySegmentSeq:segmentSeq,
      activityBurstId:_currentActivityBurstId,
    },null,null,options);
    return _findAnchorActivityEventByLocalId(localId,'token');
  }
  // Persistent incremental renderer for anchor-scene live prose rows. The compact
  // worklog re-renders the whole scene each frame; rendering the growing prose via
  // renderMd(fullText) every frame is O(n^2) over a long answer. Instead keep a
  // per-segment smd parser + node (the SAME safe renderer as the main live body)
  // and feed only the delta, then hand the persistent node back to the ui.js scene
  // builder. Returns null whenever smd or a stable key is unavailable so the caller
  // falls back to the full renderMd path — identical structure, just not
  // incremental. (#5455 WS2.1)
  const _anchorProseSmdCache = new Map();
  function _finalizeAnchorProseIncrementalNode(st){
    if(!st || !st.parser || st.finalized) return;
    const body=st.node&&st.node.querySelector&&st.node.querySelector('.msg-body');
    window.smd.parser_end(st.parser);
    if(body){
      if(typeof _smdMediaTailFlush === 'function') _smdMediaTailFlush(st.parser);
      if(typeof _sanitizeSmdLinks === 'function') _sanitizeSmdLinks(body);
      if(typeof enhanceMarkdownTables === 'function') enhanceMarkdownTables(body);
    }
    if(typeof _smdMediaTailClear === 'function') _smdMediaTailClear(st.parser);
    if(typeof _smdClearParserIdentity === 'function') _smdClearParserIdentity(body, st.parser);
    st.finalized = true;
  }
  function _anchorProseIncrementalNode(key, text, options){
    if(!window.smd || !key || typeof _safeSmdRenderer!=='function') return null;
    const finalize=!!(options&&options.finalize);
    const value=String(text||'');
    const fade=typeof _shouldUseLiveProseFade==='function'&&_shouldUseLiveProseFade();
    let st;
    let _rewindPrevRendered='';
    try{
      st=_anchorProseSmdCache.get(key);
      // Self-heal desyncs (edit/sanitize made the text no longer a pure append):
      // rebuild the parser+node from scratch, mirroring the _smdWrite guard.
      // Fade-flash guard: when the text REWINDS (tool-call XML stripped from the
      // live prose), the rebuilt node would re-create every word as a new
      // is-new span and replay the fade on ALL visible words at once. Mute the
      // fade renderer for the common prefix so only the post-rewind tail fades.
      if(st && st.writtenText && !value.startsWith(st.writtenText)){
        // Snapshot the OLD rendered text BEFORE clearing the node. The silent
        // prefix is later recomputed in RENDERED-text space (old node text vs
        // new node text) — source-space byte counts are wrong here because
        // markdown delimiters, link destinations and MEDIA tokens never reach
        // the fade add_text hook, so a source-space budget over-mutes the
        // first genuinely new word after a rewind (#6783 review).
        const oldBody=st.node&&st.node.querySelector&&st.node.querySelector('.msg-body');
        _rewindPrevRendered=oldBody?(oldBody.textContent||''):'';
        st=null;
      }
      if(st && st.fade!==fade) st=null;
      if(st && st.finalized && st.writtenText!==value){
        const body=st.node&&st.node.querySelector&&st.node.querySelector('.msg-body');
        if(typeof _smdMediaTailClear === 'function') _smdMediaTailClear(st.parser);
        if(typeof _smdClearParserIdentity === 'function') _smdClearParserIdentity(body, st.parser);
        _anchorProseSmdCache.delete(key);
        st=null;
      }
      if(!st){
        const node=document.createElement('div');
        node.className='assistant-segment';
        node.setAttribute('data-anchor-scene-prose','1');
        const body=document.createElement('div');
        body.className='msg-body';
        if(body.classList) body.classList.toggle('stream-fade-active',fade);
        node.appendChild(body);
        const baseRenderer=fade?_streamFadeRenderer(body):_safeSmdRenderer(body);
        const renderer=_smdRendererWithoutUnderscoreEmphasis(baseRenderer);
        st={node,parser:window.smd.parser(renderer),writtenText:'',fade};
        _smdBindParserIdentity(renderer,st.parser,body);
        _anchorProseSmdCache.set(key,st);
        // Bound memory across turns: keys embed the stream id, so stale entries
        // from finished streams age out here.
        if(_anchorProseSmdCache.size>32){
          const oldest=_anchorProseSmdCache.keys().next().value;
          if(oldest!==key) _anchorProseSmdCache.delete(oldest);
        }
      }
      const body=st.node&&st.node.querySelector&&st.node.querySelector('.msg-body');
      if(body&&body.classList) body.classList.toggle('stream-fade-active',fade);
      const delta=value.slice(st.writtenText.length);
      if(delta){
        window.smd.parser_write(st.parser,delta);
        st.writtenText=value;
      }
      // Rewind rebuild: mute the rendered common prefix (old node text vs new
      // node text) so already-visible words do not replay their fade; only the
      // post-rewind tail animates. Rendered-space compare, not source-space
      // (#6783 review — markdown/MEDIA bytes never reach add_text).
      if(_rewindPrevRendered && typeof _streamFadeMuteRenderedPrefix==='function'){
        _streamFadeMuteRenderedPrefix(body,_rewindPrevRendered);
        _rewindPrevRendered='';
      }
      if(finalize){
        _finalizeAnchorProseIncrementalNode(st);
      }
      st.node.dataset.rawText=value;
      return st.node;
    }catch(_){
      if(st){
        const body=st.node&&st.node.querySelector&&st.node.querySelector('.msg-body');
        if(typeof _smdMediaTailClear === 'function') _smdMediaTailClear(st.parser);
        if(typeof _smdClearParserIdentity === 'function') _smdClearParserIdentity(body, st.parser);
      }
      _anchorProseSmdCache.delete(key);
      return null;
    }
  }
  window.__anchorProseIncrementalNode=_anchorProseIncrementalNode;
  function _clearAnchorProseIncrementalNode(){
    if(typeof window!=='undefined'&&window.__anchorProseIncrementalNode===_anchorProseIncrementalNode) window.__anchorProseIncrementalNode=null;
    // Clear the per-parser MEDIA tail for each cached smd parser.
    // _anchorProseSmdCache is a Map<key, {parser, ...}>; we can't
    // iterate a WeakMap to clean up, but WeakMap keys become eligible
    // for GC once the parser objects are released by the cache clear
    // below, so the WeakMap entries are automatically removed. The
    // explicit _smdMediaTailClear per-parser is a best-effort guard
    // for cache entries that may hold the last strong reference.
    if(typeof _anchorProseSmdCache!=='undefined'&&_anchorProseSmdCache.size){
      _anchorProseSmdCache.forEach(function(st){
        if(st&&st.parser&&typeof _smdMediaTailFlush==='function'){
          _smdMediaTailFlush(st.parser);
        }
        if(st&&st.parser&&typeof _smdMediaTailClear==='function'){
          _smdMediaTailClear(st.parser);
        }
      });
    }
    _anchorProseSmdCache.clear();
  }
  function _anchorHasReasoningEvents(){
    const events=_anchorActivityEvents();
    return !!(events&&events.some(event=>event&&event.source_event_type==='reasoning'));
  }
  function _upsertAnchorReasoning(text, options={}){
    const clean=String(text||'').trim();
    const placement=_liveThinkingPlacement();
    const segmentSeq=Number(options.segmentSeq||placement.segmentSeq||_anchorSegmentSeq());
    const localId=String(options.localId||`live-reasoning:${streamId}:${segmentSeq}`);
    if(options&&typeof options==='object'){
      options.anchorReasoningLocalId=localId;
      options.segmentSeq=segmentSeq;
      if(options.burstId===undefined) options.burstId=_currentActivityBurstId;
    }
    if(!clean||!_anchorRegistry||window._showThinking===false) return null;
    const existing=_findAnchorActivityEventByLocalId(localId,'reasoning');
    if(existing){
      const replaced=_replaceAnchorActivityEventByLocalId(localId,'reasoning',{
        status:options.sealed?'completed':'running',
        payload:{text:clean,activitySegmentSeq:segmentSeq,activityBurstId:_currentActivityBurstId},
      });
      if(options.deferRender) return replaced;
      return _renderAnchorLiveScene()?replaced:null;
    }
    const renderOutcome={rendered:false};
    _applyToAnchor('reasoning',{
      text:clean,
      local_id:localId,
      seq:_nextAnchorLocalSeq(),
      status:options.sealed?'completed':'running',
      activitySegmentSeq:segmentSeq,
      activityBurstId:_currentActivityBurstId,
    },null,renderOutcome,{render:!options.deferRender});
    return (renderOutcome.rendered||options.deferRender)?_findAnchorActivityEventByLocalId(localId,'reasoning'):null;
  }
  function _compactVisibleEchoText(value){
    return String(value||'').replace(/\s+/g,'');
  }
  function _stripCompactEchoSuffix(value, suffix){
    const raw=String(value||'');
    const candidate=_compactVisibleEchoText(suffix);
    if(!raw||!candidate) return {text:raw,removed:false};
    const windowSize=Math.max(String(suffix||'').length*3,4096);
    const offset=Math.max(0,raw.length-windowSize);
    const tail=raw.slice(offset);
    for(let idx=0;idx<=tail.length;idx+=1){
      if(_compactVisibleEchoText(tail.slice(idx))===candidate){
        return {text:raw.slice(0,offset+idx).trimEnd(),removed:true};
      }
    }
    return {text:raw,removed:false};
  }
  function _stripAnchorReasoningEcho(visible){
    const events=_anchorActivityEvents();
    if(!events||!visible) return false;
    for(let i=events.length-1;i>=0;i-=1){
      const event=events[i];
      if(!event||event.source_event_type!=='reasoning') continue;
      const payload=(event.payload&&typeof event.payload==='object')?event.payload:{};
      const rawText=String(payload.text||payload.reasoning||payload.thinking||'');
      const stripped=_stripCompactEchoSuffix(rawText, visible);
      if(!stripped.removed) continue;
      const nextText=String(stripped.text||'').trim();
      if(nextText){
        _replaceAnchorActivityEventByLocalId(event.local_id,'reasoning',{
          payload:{text:nextText},
        });
      }else{
        events.splice(i,1);
      }
      _renderAnchorLiveScene();
      return true;
    }
    return false;
  }
  function _removeLiveReasoningEchoRows(visible){
    const turn=$('liveAssistantTurn');
    const blocks=turn&&typeof _assistantTurnBlocks==='function'?_assistantTurnBlocks(turn):null;
    if(!blocks||!visible) return false;
    let removed=false;
    const selector=[
      '.agent-activity-thinking[data-anchor-scene-row="1"]',
      '.agent-activity-thinking[data-live-thinking="1"]',
      '.wl-reason[data-worklog-anchor-reason="1"]',
      '.wl-reason[data-worklog-reason-source="reasoning"]'
    ].join(',');
    blocks.querySelectorAll(selector).forEach(row=>{
      const textNode=row.querySelector&&(
        row.querySelector('.thinking-card-body pre') ||
        row.querySelector('.thinking-card-body')
      );
      const text=String((textNode&&textNode.textContent)||row.textContent||'');
      if(!_stripCompactEchoSuffix(text, visible).removed) return;
      row.remove();
      removed=true;
    });
    if(removed&&typeof _syncToolCallGroupSummary==='function'){
      blocks.querySelectorAll('.tool-worklog-group,.tool-call-group').forEach(group=>{
        _syncToolCallGroupSummary(group);
      });
    }
    return removed;
  }
  function _stripLiveReasoningEcho(visible){
    let removed=false;
    const durable=_stripCompactEchoSuffix(reasoningText, visible);
    if(durable.removed){
      reasoningText=durable.text;
      removed=true;
    }
    const live=_stripCompactEchoSuffix(liveReasoningText, visible);
    if(live.removed){
      liveReasoningText=live.text;
      removed=true;
    }
    const anchorRemoved=_stripAnchorReasoningEcho(visible);
    const domRemoved=_removeLiveReasoningEchoRows(visible);
    if(removed) syncInflightAssistantMessage();
    if((removed||anchorRemoved||domRemoved)&&!String(liveReasoningText||'').trim()&&typeof removeThinking==='function'){
      removeThinking();
    }
    return removed||anchorRemoved||domRemoved;
  }
  function _flushReasoningToAnchor(){
    _flushPendingReasoningRender();
    if(_anchorReasoningFlushed||!reasoningText) return;
    _anchorReasoningFlushed=true;
    if(_anchorHasReasoningEvents()) return;
    _upsertAnchorReasoning(reasoningText,{sealed:true,localId:`live-reasoning:${streamId}:final`});
  }
  function _sourceEventTypeForSnapshotAnchorRow(row){
    const source=String(row&&row.source_event_type||'').trim();
    if(source&&source!=='runtime_journal_snapshot') return source;
    const role=String(row&&row.role||'').trim();
    const kind=String(row&&row.kind||'').trim();
    if(role==='prose'||kind==='process_prose') return 'token';
    if(role==='thinking'||kind==='reasoning') return 'reasoning';
    if(role==='tool') return row&&row.status==='running'?'tool':'tool_complete';
    // Terminal statuses are done/cancel/error/apperror — never invent a
    // compression start from a running terminal row (false "Compressing context").
    if(role==='terminal'||kind==='terminal_status'){
      const termStatus=String(row&&row.status||'').trim().toLowerCase();
      if(termStatus==='cancelled'||termStatus==='canceled'||termStatus==='interrupted') return 'cancel';
      if(termStatus==='error'||termStatus==='failed'||termStatus==='errored') return 'error';
      if(termStatus==='running') return '';
      return 'done';
    }
    // lifecycle_status is shared by compressing + compressed. Prefer explicit
    // cues; do not default every lifecycle row to a running compress divider.
    if(role==='lifecycle'||kind==='lifecycle_status'){
      const phase=String(row&&(row.phase||row.status)||'').trim().toLowerCase();
      const text=String(row&&(row.text||row.message||row.label)||'').trim().toLowerCase();
      if(
        phase==='done'||phase==='completed'||phase==='compressed'
        || text.includes('auto-compressed')
        || text.includes('compression finished')
        || (text.includes('compressed')&&!text.includes('compressing'))
      ) return 'compressed';
      if(
        // NOT a bare phase==='running'. routes.py appends a placeholder
        // "live anchor shell" row (role lifecycle, status running,
        // source_event_type runtime_journal_snapshot) whenever a stream has
        // events but no visible rows yet. That falls through the source check
        // above, and a bare running phase then classified every such shell as
        // a compression start - a permanent phantom "Compressing context"
        // divider on sessions that never compressed anything.
        phase==='compressing'
        || text.includes('compressing context')
        || text.includes('compacting context')
        || text.includes('preflight compression')
        || text.includes('pre-api compression')
        || text.includes('context too large')
        || text.includes('compression attempt')
        || (text.includes('compressing')&&!text.includes('skipping'))
      ) return 'compressing';
      return '';
    }
    return '';
  }
  function _hydrateAnchorRegistryFromActivityScene(scene){
    if(!_anchorRegistry||!_anchorApi||typeof _anchorApi.applyAssistantTurnAnchorSourceEvent!=='function') return false;
    if(!scene||scene.version!=='activity_scene_v1') return false;
    const rows=Array.isArray(scene.activity_rows)?scene.activity_rows:[];
    const sideEffects=Array.isArray(scene.side_effects)?scene.side_effects:[];
    if(!rows.length&&!sideEffects.length) return false;
    const sceneIdentity=(scene.identity&&typeof scene.identity==='object')?scene.identity:{};
    const sceneStreamId=sceneIdentity.stream_id||streamId;
    const sceneRunId=sceneIdentity.run_id||sceneStreamId;
    const outcomeKey=(items)=>items.map((item,index)=>{
      if(!item||typeof item!=='object') return `invalid:${index}`;
      const source=String(item.source_event_type||'');
      const eventId=String(item.event_id||'');
      const seq=(item.seq===undefined||item.seq===null)?'':String(item.seq);
      return [source,eventId,seq].join('@');
    }).join('|');
    const sceneKey=JSON.stringify([
      sceneRunId||'',
      sceneStreamId||'',
      rows.map(row=>row&&row.row_id||row&&row.local_id||''),
      outcomeKey(sideEffects),
    ]);
    if(_anchorRegistry._hydrated_activity_scene_key===sceneKey) return true;
    const applySourceEvent=(sourceEvent)=>{
      try{
        _anchorApi.applyAssistantTurnAnchorSourceEvent(
          _anchorRegistry,
          sourceEvent,
          {session_id:activeSid,stream_id:sceneStreamId,run_id:sceneRunId}
        );
        return true;
      }catch(err){
        if(!_anchorShadowWarned&&typeof console!=='undefined'&&console.warn){
          _anchorShadowWarned=true;
          console.warn('assistant turn anchor snapshot hydration failed',err);
        }
        return false;
      }
    };
    for(let i=0;i<rows.length;i+=1){
      const row=rows[i];
      if(!row||typeof row!=='object') continue;
      const sourceType=_sourceEventTypeForSnapshotAnchorRow(row);
      if(!sourceType) continue;
      const payload={
        ...((row.payload&&typeof row.payload==='object')?row.payload:{}),
      };
      if(row.text&&!payload.text) payload.text=row.text;
      if(row.tool&&typeof row.tool==='object'){
        payload.name=payload.name||row.tool.name;
        payload.args=payload.args||row.tool.args;
        payload.preview=payload.preview||row.tool.preview;
        payload.snippet=payload.snippet||row.tool.snippet;
        payload.tid=payload.tid||row.tool.tid||row.tool.id;
        payload.id=payload.id||row.tool.id||row.tool.tid;
        payload.is_error=payload.is_error||row.tool.is_error;
        payload.duration=payload.duration||row.tool.duration;
      }
      if(row.group&&typeof row.group==='object'){
        payload.activitySegmentSeq=payload.activitySegmentSeq||row.group.activity_segment_seq;
        payload.activityBurstId=payload.activityBurstId||row.group.activity_burst_id;
      }
      const rowIdentity=(row.identity&&typeof row.identity==='object')?row.identity:{};
      const sourceEvent={
        ...payload,
        source_event_type:sourceType,
        local_id:row.local_id||row.row_id||`snapshot:${sceneStreamId}:${i}`,
        event_id:row.event_id||null,
        seq:row.seq??undefined,
        status:row.status||undefined,
        stream_id:row.stream_id||rowIdentity.stream_id||sceneStreamId,
        run_id:row.run_id||rowIdentity.run_id||sceneRunId,
        // Carry the row's persisted creation timestamp through hydration so the
        // worklog event timestamp (#5700/#5739) survives a settled-snapshot rebuild
        // (payload may not carry created_at even when the row does). (#5739 gate.)
        created_at:payload.created_at??row.created_at??undefined,
      };
      if(!applySourceEvent(sourceEvent)) return false;
    }
    const applyOwnedOutcomes=(items,expectedSource,offset)=>{
      for(let i=0;i<items.length;i+=1){
        const outcome=items[i];
        if(!outcome||typeof outcome!=='object') continue;
        const sourceType=String(outcome.source_event_type||expectedSource).trim();
        if(sourceType!==expectedSource) continue;
        const payload=(outcome.payload&&typeof outcome.payload==='object')
          ? {...outcome.payload}
          : {};
        const sourceEvent={
          ...outcome,
          payload,
          source_event_type:sourceType,
          local_id:outcome.local_id||`snapshot-outcome:${sceneStreamId}:${offset+i}`,
          event_id:outcome.event_id||null,
          seq:outcome.seq??undefined,
          session_id:outcome.session_id||activeSid,
          stream_id:outcome.stream_id||sceneStreamId,
          run_id:outcome.run_id||sceneRunId,
          created_at:outcome.created_at??undefined,
        };
        if(!applySourceEvent(sourceEvent)) return false;
      }
      return true;
    };
    if(!applyOwnedOutcomes(sideEffects,'state_saved',rows.length)) return false;
    _anchorRegistry._hydrated_activity_scene_key=sceneKey;
    return true;
  }
  _hydrateAnchorRegistryFromActivityScene(INFLIGHT[activeSid]&&INFLIGHT[activeSid].anchorActivityScene);

  function _mergeSettledToolCallsWithLiveMetadata(rawCalls){
    const liveCalls=Array.isArray(S.toolCalls)?S.toolCalls:[];
    const byTid=new Map();
    liveCalls.forEach((tc,idx)=>{
      if(!tc||typeof tc!=='object') return;
      const tid=tc.tid||tc.id||tc.tool_call_id||tc.tool_use_id||tc.call_id||'';
      if(tid&&!byTid.has(tid)) byTid.set(tid,{tc,idx});
    });
    const used=new Set();
    return (rawCalls||[]).map((raw,idx)=>{
      const next={...(raw||{}),done:true};
      const tid=next.tid||next.id||next.tool_call_id||next.tool_use_id||next.call_id||'';
      let matchEntry=tid?byTid.get(tid):null;
      if(!matchEntry){
        const name=next.name||((next.function||{}).name)||'';
        const matchIdx=liveCalls.findIndex((tc,i)=>tc&&!used.has(i)&&(!name||tc.name===name));
        if(matchIdx>=0) matchEntry={tc:liveCalls[matchIdx],idx:matchIdx};
      }
      if(matchEntry){
        used.add(matchEntry.idx);
        const live=matchEntry.tc||{};
        for(const key of ['activityBurstId','duration','started_at']){
          if((next[key]===undefined||next[key]===null)&&live[key]!==undefined&&live[key]!==null) next[key]=live[key];
        }
      }
      return next;
    });
  }

  // rAF-throttled rendering: buffer tokens, render at most once per frame
  let _renderPending=false;
  // Extract display text from assistantText, stripping completed thinking blocks
  // and hiding content still inside an open thinking block.
  function _stripXmlToolCalls(s){
    // Strip <function_calls>...</function_calls> blocks (DeepSeek XML tool syntax).
    // These are processed as tool calls server-side; showing them raw in the bubble
    // looks broken. Also handles orphaned opening tags mid-stream. (#702)
    // Also handles DSML-prefixed variants from DeepSeek/Bedrock, including
    // spacing variants like "<｜DSML |function_calls" and truncated prefixes.
    if(!s) return s;
    // Case-insensitive presence check without allocating a full lowercased copy
    // of the (growing) text on every call — cuts per-token/per-frame GC pressure.
    // Equivalent to the previous toLowerCase()+indexOf gate. (#5455 WS2.3)
    if(!/function_calls|dsml/i.test(String(s))) return s;
    // Support both plain <function_calls> and DSML-prefixed variants.
    s=s.replace(/<(?:\s*｜\s*DSML\s*[｜|]\s*)?function_calls>[\s\S]*?<\/(?:\s*｜\s*DSML\s*[｜|]\s*)?function_calls>/gi,'');
    // Also remove truncated opening tags (missing closing ">" at stream tail).
    s=s.replace(/<(?:\s*｜\s*DSML\s*[｜|]\s*)?function_calls(?:>|$)[\s\S]*$/i,'');
    // Remove malformed DSML tag fragments like "<｜DSML |" that can leak in tokens.
    s=s.replace(/<\s*｜\s*DSML\s*[｜|]\s*/gi,'');
    return s.replace(/^\s+/, '');
  }
  function _streamDisplay(){
    return _extractInlineThinkingFromContent(_stripXmlToolCalls(assistantText), liveReasoningText, {streaming:true}).content;
  }
  function _parseStreamState(){
    return _extractInlineThinkingFromContent(_stripXmlToolCalls(assistantText), liveReasoningText, {streaming:true});
  }
  function _renderLiveThinking(parsed){
    if(_reasoningRenderPending){_flushPendingReasoningRender();return;}
    if(window._showThinking===false){removeThinking();return;}
    const text=(parsed&&parsed.thinkingText)||'';
    if(text||(parsed&&parsed.inThinking)){
      _updateLiveThinkingCard(text||'Thinking…');
      return;
    }
    // Only remove thinking if we're not in an active reasoning phase.
    // When reasoningText is set but liveReasoningText was just reset (post-tool),
    // don't wipe the finalized thinking card — it has no id anymore so
    // removeThinking() won't find it anyway, but guard explicitly.
    if(!reasoningText) removeThinking();
  }
  // Helper: create (or recreate) the smd parser bound to a given DOM element.
  // Called when assistantBody is first created and after each tool-call segment reset.
  function _smdNewParser(el, fade=false){
    _smdWrittenLen=0;
    _smdWrittenText='';
    if(!window.smd){_smdParser=null;return;}
    const baseRenderer=fade ? _streamFadeRenderer(el) : _safeSmdRenderer(el);
    const renderer=_smdRendererWithoutUnderscoreEmphasis(baseRenderer);
    _smdParser=window.smd.parser(renderer);
    _smdBindParserIdentity(renderer,_smdParser,el);
  }
  function _smdRendererWithoutUnderscoreEmphasis(renderer){
    if(!renderer||!window.smd) return renderer;
    const baseAddToken=renderer.add_token;
    const baseEndToken=renderer.end_token;
    const baseAddText=renderer.add_text;
    const tokenStack=[];
    renderer.add_token=(data,token)=>{
      if(token===window.smd.ITALIC_UND||token===window.smd.STRONG_UND){
        const marker=token===window.smd.STRONG_UND?'__':'_';
        tokenStack.push(marker);
        baseAddText(data,marker);
        return;
      }
      tokenStack.push(null);
      baseAddToken(data,token);
    };
    renderer.end_token=(data)=>{
      const marker=tokenStack.pop();
      if(marker){
        baseAddText(data,marker);
        return;
      }
      baseEndToken(data);
    };
    return renderer;
  }
  // Helper: end the current smd parser (flushes remaining state) and null it out.
  function _smdEndParser(){
    if(_streamingKatexTimer){clearTimeout(_streamingKatexTimer);_streamingKatexTimer=null;}
    if(_smdParser&&window.smd){
      try{window.smd.parser_end(_smdParser);}catch(_){}
    }
    // parser_end may emit one final add_text chunk; flush MEDIA tails after it
    // so a final extensionless URL is rendered before the settled re-render.
    if(typeof _smdMediaTailFlush==='function') _smdMediaTailFlush(_smdParser);
    if(typeof _smdMediaTailFlush==='function') _smdMediaTailFlush(__SMD_PARSER_FALLBACK);
    // parser_end / tail flush may create new links/images — re-sanitize the
    // body before the DOM is handed off to highlightCode / renderMessages.
    if(assistantBody){_sanitizeSmdLinks(assistantBody);enhanceMarkdownTables(assistantBody);}
    // Clear the per-parser MEDIA tail buffer — any incomplete MEDIA
    // prefix the parser was holding is no longer relevant.
    if(typeof _smdMediaTailClear==='function') _smdMediaTailClear(_smdParser);
    if(typeof _smdClearParserIdentity==='function') _smdClearParserIdentity(assistantBody,_smdParser);
    _smdParser=null;
    _smdWrittenLen=0;
    _smdWrittenText='';
    // Clear the fallback MEDIA tail buffer too; fallback chunks are keyed
    // by __SMD_PARSER_FALLBACK, not null.
    if(typeof _smdMediaTailClear==='function') _smdMediaTailClear(__SMD_PARSER_FALLBACK);
  }
  function _scheduleStreamingKatex(){
    if(_streamingKatexTimer) return;
    _streamingKatexTimer=setTimeout(()=>{
      _streamingKatexTimer=null;
      if(assistantBody&&typeof renderKatexBlocks==='function') renderKatexBlocks(assistantBody,{streaming:true});
    },150);
  }
  // Helper: feed new displayText delta to the smd parser.
  // Only feeds chars beyond what has already been written (_smdWrittenLen).
  function _smdWrite(displayText, fade=false){
    if(!_smdParser||!window.smd) return;
    displayText=String(displayText||'');
    let _rewindPrevRendered='';
    // Self-heal desyncs: if displayText no longer starts with what we have
    // already written (e.g. due to stream sanitization/tag stripping), incremental slicing
    // can skip characters. Rebuild parser from the full current displayText.
    if(_smdWrittenText && !displayText.startsWith(_smdWrittenText)){
      // Fade-flash fix: when the visible text REWINDS (tool-call XML stripping
      // makes displayText a strict prefix of what was already written), the
      // rebuild below would clear the body and re-create every word as a new
      // `is-new` span — replaying the fade animation on ALL visible text at
      // once (a full-message blink on every tool call). Instead, snapshot the
      // OLD RENDERED text and mute the rebuild prefix spans AFTER the
      // parser_write, in RENDERED-text space: source-space byte counts include
      // markdown delimiters / link destinations / MEDIA token bytes that never
      // reach the fade add_text hook, so a source-space budget over-mutes the
      // first genuinely new word after a rewind (#6783 review).
      if(assistantBody && typeof assistantBody.textContent==='string'){
        _rewindPrevRendered=assistantBody.textContent;
      }
      _smdParser=null;
      _smdWrittenLen=0;
      _smdWrittenText='';
      if(assistantBody) assistantBody.innerHTML='';
      _smdNewParser(assistantBody,fade);
      if(!_smdParser) return;
    }
    const delta=displayText.slice(_smdWrittenText.length);
    if(!delta) return;
    try{window.smd.parser_write(_smdParser,delta);}catch(_){}
    _smdWrittenLen=displayText.length;
    _smdWrittenText=displayText;
    // Rebuild after a rewind: strip is-new from spans covered by the
    // RENDERED common prefix (old node text vs new node text), so already-
    // visible words stay plain while only the post-rewind tail fades.
    if(_rewindPrevRendered && typeof _streamFadeMuteRenderedPrefix==='function'){
      _streamFadeMuteRenderedPrefix(assistantBody,_rewindPrevRendered);
    }
    // URL scheme safety is handled by the renderer's set_attr hook
    // (_safeSmdRenderer or _streamFadeRenderer), applied inline as smd
    // creates each DOM node — no post-hoc full-DOM scan needed.
    _scheduleStreamingKatex();
  }
  // Allowed URL schemes for anchors and images rendered from agent-streamed markdown.
  // Raw file:// anchors are rewritten to /api/media before the user can click them.
  const _SMD_SAFE_URL_RE=/^(?:https?:|mailto:|tel:|message:|\/|#|\?|\.|api|session\/)/i;
  // ui.js owns the image-only data URI policy. It loads before this script;
  // fail closed if that contract is unavailable rather than inventing a second
  // allowlist that can drift from settled rendering.
  const _SMD_SAFE_IMG_URL_RE=/^(?:https?:|mailto:|tel:|\/|#|\?|\.)/i;
  function _smdImgSrcAllowed(v){
    const s=String(v||'');
    if(/^data:/i.test(s)) return typeof _isSafeDataImageUri==='function'&&_isSafeDataImageUri(s);
    if(!_SMD_SAFE_IMG_URL_RE.test(s)) return false;
    // #7941: a remote image outside the CSP img-src allowlist gets no src while
    // streaming (nothing is fetched); the settled renderMd() pass then shows the
    // inert click-to-open link.
    return typeof _remoteImageAllowed!=='function'||_remoteImageAllowed(s);
  }
  function _smdLinkHref(raw){
    const href=String(raw||'');
    if(/^session:\/\//i.test(href)){
      const sid=href.replace(/^session:\/\//i,'').split(/[?#]/)[0];
      try{
        const decoded=decodeURIComponent(sid);
        if(typeof _sessionUrlForSid==='function') return _sessionUrlForSid(decoded);
        return 'session/'+encodeURIComponent(decoded);
      }catch(_){
        return 'session/'+encodeURIComponent(sid);
      }
    }
    if(/^workspace:\/\//i.test(href)){
      try{
        const rel=decodeURIComponent(href.replace(/^workspace:\/\//i,'')).replace(/^~\//,'').replace(/^\.\//,'');
        return '#workspace='+encodeURIComponent(rel);
      }catch(_){
        return '#';
      }
    }
    if(!/^file:\/\//i.test(href)) return href;
    try{
      const u=new URL(href);
      // #8033 (policy shared with ui.js): non-local file authorities (UNC:
      // file://server/share/...) are explicitly rejected — never silently
      // rewired to a local path.
      if(u.hostname&&!/^(localhost|127\.0\.0\.1|\[::1\])$/i.test(u.hostname)) return href;
      // Keep the raw '?…'/'#…' suffix as part of the path, as master and the settled link converter do: a file named
      // 'a#b.png' must not turn into 'a' while streaming. Taken from the href, not URL.search/hash, which drop empty
      // delimiters ('report#' would become 'report', a different file).
      const path=decodeURIComponent((u.pathname||'')+((href.match(/[?#][\s\S]*$/)||[''])[0]))||decodeURIComponent(href.replace(/^file:\/\//i,''));
      // #8033: file:///C:/Users/me/x parses to '/C:/Users/me/x' — the
      // once-decoded pathname is forwarded AS-IS (no client-side strip).
      // The backend gates the drive-letter conversion on the server OS:
      // on a POSIX server '/C:/...' stays absolute and can never alias a
      // cwd-relative drive-shaped path inside an allowed workspace.
      return 'api/media?path='+encodeURIComponent(path)+'&inline=1';
    }catch(_){
      // Fail-closed on a parse failure (AGENTS.md): a file URI we cannot
      // parse may hide a non-local authority, and the raw string still
      // carries it after the prefix strip. Reject anything that looks like
      // 'file://<authority>/...' with a non-empty authority instead of
      // silently building a local media URL from it.
      if(/^file:\/\/[^/?#]+/i.test(href)) return href;
      return 'api/media?path='+encodeURIComponent(href.replace(/^file:\/\//i,''))+'&inline=1';
    }
  }
  function _smdFileHref(raw){
    return _smdLinkHref(raw);
  }
  function _sanitizeSmdLinks(root){
    if(!root||!root.querySelectorAll) return;
    const _a=root.querySelectorAll('a[href]');
    for(let i=0;i<_a.length;i++){
      const n=_a[i],v=n.getAttribute('href')||'';
      if(/^(file|workspace|session):\/\//i.test(v)){n.setAttribute('href',_smdLinkHref(v));n.classList&&/^session:\/\//i.test(v)&&n.classList.add('session-link');continue;}
      if(!_SMD_SAFE_URL_RE.test(v)){n.removeAttribute('href');n.setAttribute('data-blocked-scheme','1');}
    }
    const _im=root.querySelectorAll('img[src]');
    for(let i=0;i<_im.length;i++){
      const n=_im[i],v=n.getAttribute('src')||'';
      if(!_smdImgSrcAllowed(v)){n.removeAttribute('src');n.setAttribute('data-blocked-scheme','1');}
    }
  }

  function _resetStreamFadeState(){
    _streamFadeVisibleText='';
    _streamFadeLastTickMs=0;
    _streamFadeWordCarry=0;
    _streamFadeStartedAt=0;
    _streamFadeLastTargetWords=0;
    _streamFadeLastArrivalMs=0;
    _streamFadeArrivalWps=0;
    _streamFadeLatestAnimationEndAt=0;
    _streamFadeVisibleWords=0;
    _streamFadeHoldUntilMs=0;
    _streamFadeCurrentMs=_STREAM_FADE_MS;
    _streamFadeDomText='';
    _streamFadeSilentPrefixChars=0;
  }
  function _cancelAnimationFramePendingStreamRender(){
    _flushPendingReasoningRender();
    if(_pendingRafHandle===null) return;
    cancelAnimationFrame(_pendingRafHandle);
    clearTimeout(_pendingRafHandle);
    _pendingRafHandle=null;
    _renderPending=false;
  }
  function _shouldUseStreamFade(){
    return window._fadeTextEffect===true;
  }
  function _shouldUseTransparentStreamFade(){
    return typeof isTransparentStream==='function'&&isTransparentStream();
  }
  function _shouldUseLiveProseFade(){
    return !_streamFadeReduceMotionEnabled() && (_shouldUseStreamFade() || _shouldUseTransparentStreamFade());
  }
  function _streamFadeSkipNode(node){
    if(!node||node.nodeType!==1) return false;
    const tag=(node.tagName||'').toLowerCase();
    return tag==='pre'||tag==='code'||tag==='script'||tag==='style'||tag==='textarea'||tag==='svg'||tag==='math';
  }
  function _streamFadeReduceMotionEnabled(){
    if(!window.matchMedia) return false;
    if(!_streamFadeReduceMotionMql){
      _streamFadeReduceMotionMql=window.matchMedia('(prefers-reduced-motion: reduce)');
      _streamFadeReduceMotion=!!_streamFadeReduceMotionMql.matches;
      _streamFadeReduceMotionOnChange=e=>{_streamFadeReduceMotion=!!e.matches;};
      try{_streamFadeReduceMotionMql.addEventListener('change',_streamFadeReduceMotionOnChange);}
      catch(_){try{_streamFadeReduceMotionMql.addListener(_streamFadeReduceMotionOnChange);}catch(_){}}
    }
    return _streamFadeReduceMotion;
  }
  function _streamFadeCleanupReduceMotionListener(){
    if(!_streamFadeReduceMotionMql||!_streamFadeReduceMotionOnChange) return;
    try{_streamFadeReduceMotionMql.removeEventListener('change',_streamFadeReduceMotionOnChange);}
    catch(_){try{_streamFadeReduceMotionMql.removeListener(_streamFadeReduceMotionOnChange);}catch(_){}}
    _streamFadeReduceMotionMql=null;
    _streamFadeReduceMotionOnChange=null;
  }
  function _streamFadeBindCleanup(el){
    if(!el||el._streamFadeCleanupBound) return;
    el._streamFadeCleanupBound=true;
    el.addEventListener('animationend',e=>{
      const span=e.target;
      if(!span||!span.classList||!span.classList.contains('stream-fade-word')) return;
      // Keep the animated inline node stable for the lifetime of the live turn.
      // Replacing each word with a fresh text node makes native scroll anchoring
      // choose a new anchor while the transcript is still growing, producing a
      // visible vertical bounce. Final settlement rebuilds plain persisted DOM.
      span.classList.remove('is-new');
      if(span.style) span.style.removeProperty('--stream-fade-ms');
    });
  }
  function _streamFadeRenderer(el){
    _streamFadeBindCleanup(el);
    const renderer=window.smd.default_renderer(el);
    const baseAddText=renderer.add_text;
    const baseSetAttr=renderer.set_attr;
    const parserFor = (data)=>{
      return _smdParserKey(data, el);
    };
    const writeFadeText=(writeParent, writeData, writeText)=>{
      if(!writeParent||_streamFadeSkipNode(writeParent)){
        _smdAppendPlainText(writeParent, writeData, writeText, baseAddText);
        return;
      }
      _streamFadeAppendText(writeParent, writeText);
    };
    renderer.add_text=(data,text)=>{
      const parent=data&&data.nodes&&data.nodes[data.index];
      if(!parent||_streamFadeSkipNode(parent)){baseAddText(data,text);return;}
      // MEDIA-in-stream: if this chunk carries a MEDIA:<ref> token, defer to
      // the shared interceptor so the token becomes a real media element
      // instead of plain text. The fade renderer would otherwise wrap every
      // word in a stream-fade-word span, leaving MEDIA: paths visible.
      const parser=parserFor(data);
      const hasMediaTail=!!(_SMD_MEDIA_TAIL&&parser&&_SMD_MEDIA_TAIL.has&&_SMD_MEDIA_TAIL.has(parser));
      const value=String(text||'');
      const hasMediaPrefixTail=!!_smdMediaPrefixTail(value);
      if(/MEDIA:/.test(value)||hasMediaTail||hasMediaPrefixTail){
        _smdMediaAwareAddText(baseAddText, parent, data, text, _SMD_MEDIA_TAIL, parser, writeFadeText);
        return;
      }
      const frag=document.createDocumentFragment();
      const wordRe=/(\S+)(\s*)/g;
      const reduceMotion=_streamFadeReduceMotionEnabled();
      const appendStartedAt=performance.now();
      let last=0, match, changed=false;
      // Silent-prefix window: after a rebuild caused by a REWIND (tool-call
      // XML stripping), words that were already visible before the rewind
      // point must NOT replay their fade animation. They are appended as
      // plain text; only the tail beyond _streamFadeSilentPrefixChars fades.
      let silentLeft=_streamFadeSilentPrefixChars||0;
      while((match=wordRe.exec(value))){
        if(match.index>last) frag.appendChild(document.createTextNode(value.slice(last,match.index)));
        if(reduceMotion){
          frag.appendChild(document.createTextNode(match[1]));
          if(match[2]) frag.appendChild(document.createTextNode(match[2]));
          last=match.index+match[0].length;
          changed=true;
          continue;
        }
        if(silentLeft>0){
          frag.appendChild(document.createTextNode(match[1]));
          if(match[2]) frag.appendChild(document.createTextNode(match[2]));
          silentLeft-=match[0].length;
          last=match.index+match[0].length;
          changed=true;
          continue;
        }
        const span=document.createElement('span');
        span.className='stream-fade-word is-new';
        const fadeMs=_streamFadeCurrentMs||_STREAM_FADE_MS;
        if(fadeMs!==_STREAM_FADE_MS) span.style.setProperty('--stream-fade-ms',fadeMs+'ms');
        span.textContent=match[1];
        frag.appendChild(span);
        _streamFadeLatestAnimationEndAt=Math.max(_streamFadeLatestAnimationEndAt,appendStartedAt+fadeMs);
        if(match[2]) frag.appendChild(document.createTextNode(match[2]));
        last=match.index+match[0].length;
        changed=true;
      }
      if(silentLeft>0) _streamFadeSilentPrefixChars=silentLeft;
      else _streamFadeSilentPrefixChars=0;
      if(!changed){baseAddText(data,text);return;}
      if(last<value.length) frag.appendChild(document.createTextNode(value.slice(last)));
      parent.appendChild(frag);
    };
    renderer.set_attr=(data,attr,value)=>{
      const isHref=window.smd&&attr===window.smd.HREF;
      const isSrc=window.smd&&attr===window.smd.SRC;
      const allowed=isSrc?_smdImgSrcAllowed(value):_SMD_SAFE_URL_RE.test(String(value||''));
      if(isHref&&/^(file|workspace|session):\/\//i.test(String(value||''))){
        baseSetAttr(data,attr,_smdLinkHref(value));
        if(/^session:\/\//i.test(String(value||''))){
          const node=data&&data.nodes&&data.nodes[data.index];
          if(node&&node.classList) node.classList.add('session-link');
        }
        return;
      }
      if((isHref||isSrc)&&!allowed){
        const node=data&&data.nodes&&data.nodes[data.index];
        if(node&&node.setAttribute) node.setAttribute('data-blocked-scheme','1');
        return;
      }
      baseSetAttr(data,attr,value);
    };
    return renderer;
  }
  // Safe renderer: wraps default_renderer with a set_attr hook that validates
  // href/src URL schemes inline — no post-hoc DOM-wide querySelectorAll needed.
  // Unlike _streamFadeRenderer, this does NOT wrap add_text, so smd adds new
  // DOM nodes as plain text nodes (no animation spans). Used on the non-fade
  // streaming path to eliminate _sanitizeSmdLinks(assistantBody) O(DOM) scans
  // on every token event (#WebUI-perf).
  // MEDIA-in-stream fix: also wraps add_text so MEDIA:<ref> tokens that arrive
  // mid-turn are converted to inline media elements at insert time, matching
  // what the full renderMd() pipeline does on the settled assistant message.
  // Without this, streamed prose shows MEDIA:C:\... as literal text until the
  // turn settles and the full re-render swaps it for the real <img>.
  // SAFETY & CROSS-CHUNK SPLITS (Greptile #1 + #2):
  //   1. Prose slices go back to the owning text writer (text nodes or
  //      fade spans), NOT through DOMParser — mixed prose with HTML entities /
  //      malicious <img onerror> stays as literal text.
  //   2. Each MEDIA token's HTML (from _inlineMediaHtmlForRef) is handed
  //      to DOMParser one at a time — only trusted markup is parsed.
  //   3. A MEDIA prefix split across smd flushes (e.g. "MEDIA:" then
  //      "foo.png") is buffered in a per-parser tail buffer and completed
  //      on the next add_text call.
  const _MEDIA_TAIL_MAX = 4096; // bytes; defensive cap on per-parser buffer
  const _SMD_MEDIA_PREFIX = 'MEDIA:';
  function _smdMediaPrefixTail(value){
    const text=String(value||'');
    const max=Math.min(_SMD_MEDIA_PREFIX.length,text.length);
    for(let len=max;len>0;len-=1){
      const suffix=text.slice(text.length-len);
      if(_SMD_MEDIA_PREFIX.startsWith(suffix)) return suffix;
    }
    return '';
  }
  function _smdAppendPlainText(parent, data, text, baseAddText){
    const value=String(text||'');
    if(parent&&parent.appendChild&&typeof document!=='undefined'&&document.createTextNode){
      parent.appendChild(document.createTextNode(value));
      return;
    }
    if(baseAddText) baseAddText(data,value);
  }
  function _smdMediaWriteText(parent, data, baseAddText, writeText, text){
    if(writeText){
      writeText(parent, data, String(text||''));
      return;
    }
    if(baseAddText) baseAddText(data,String(text||''));
  }
  function _smdMediaTailSet(tailMap, parser, chunk, parent, baseAddText, data, writeText){
    if(!tailMap||!parser) return;
    if(chunk) tailMap.set(parser, {chunk, parent, baseAddText, data, writeText});
    else tailMap.delete(parser);
  }
  function _smdMediaTailEntryChunk(entry){
    return entry && typeof entry==='object' && Object.prototype.hasOwnProperty.call(entry,'chunk') ? entry.chunk : entry;
  }
  function _smdMediaTailSameOwner(entry, parent, baseAddText, writeText){
    return !!entry && entry.parent===parent && entry.baseAddText===baseAddText && entry.writeText===writeText;
  }
  function _smdMediaTokenParts(source, matchOffset, rawRef, parent){
    const value=String(source||'');
    const offset=Number(matchOffset)||0;
    const before=value.slice(0,offset);
    const quotedSource=(candidate)=>{
      const normalized=String(candidate||'').replace(/&amp;(quot;|#39;)$/,'&$1');
      return normalized.endsWith('"')||normalized.endsWith("'")||/(?:&quot;|&#39;)$/.test(normalized)
        ? normalized
        : '';
    };
    const quotedRef=(candidate)=>String(candidate||'').replace(/&(?:amp;)?(quot|#39);?(?=[.,;:!?]*$)/,'&$1;');
    const localQuotedSource=quotedSource(before);
    if(localQuotedSource){
      return _mediaTokenParts(localQuotedSource,localQuotedSource.length,quotedRef(rawRef));
    }
    // Keep enough same-owner context to reconstruct a split parser-escaped
    // HTML-entity quote opener. &amp;quot; is the longest accepted form
    // (10 chars); literal and singly encoded quotes are shorter.
    const prior=parent&&typeof parent.textContent==='string'?parent.textContent.slice(-10):'';
    const contextQuotedSource=quotedSource(prior);
    if(contextQuotedSource){
      return _mediaTokenParts(contextQuotedSource,contextQuotedSource.length,quotedRef(rawRef));
    }
    return _mediaTokenParts(prior+value,prior.length+offset,rawRef);
  }
  function _smdMediaTailFlushEntry(entry){
    const chunk=_smdMediaTailEntryChunk(entry);
    if(!chunk) return;
    const m=/^MEDIA:([^\s\)\]]+)$/.exec(String(chunk));
    const parts=m&&typeof _mediaTokenParts==='function'?_smdMediaTokenParts(String(chunk),0,m[1],entry&&entry.parent):null;
    const emitted=!!(parts && entry && entry.parent && _smdAppendMediaNode(entry.parent, parts[0]));
    if(emitted&&parts[1]) _smdMediaWriteText(entry.parent, entry.data, entry.baseAddText, entry.writeText, parts[1]);
    else if(!emitted&&entry) _smdMediaWriteText(entry.parent, entry.data, entry.baseAddText, entry.writeText, chunk);
  }
  function _smdMediaTailFlush(parser){
    if(!_SMD_MEDIA_TAIL||!parser||!_SMD_MEDIA_TAIL.get) return;
    const entry=_SMD_MEDIA_TAIL.get(parser);
    if(!entry) return;
    _SMD_MEDIA_TAIL.delete(parser);
    _smdMediaTailFlushEntry(entry);
  }
  function _smdMediaAwareAddText(baseAddText, parent, data, text, tailMap, parser, writeText){
    const value=String(text||'');
    const tails=tailMap||(typeof _SMD_MEDIA_TAIL!=='undefined'&&_SMD_MEDIA_TAIL)||null;
    const writeCurrent=(chunk)=>_smdMediaWriteText(parent, data, baseAddText, writeText, chunk);
    if(!value){
      writeCurrent('');
      return;
    }
    // Pull any pending tail from a previous (split) chunk, then clear it;
    // this call will either complete it, re-buffer it, or flush it as text.
    let leadEntry = tails && parser && tails.get ? tails.get(parser) : null;
    let lead = _smdMediaTailEntryChunk(leadEntry);
    if(lead && !_smdMediaTailSameOwner(leadEntry, parent, baseAddText, writeText)){
      if(tails && parser && tails.delete) tails.delete(parser);
      _smdMediaTailFlushEntry(leadEntry);
      leadEntry=null;
      lead='';
    }else if(lead && tails && parser && tails.delete){
      tails.delete(parser);
    }
    const combined = lead ? lead + value : value;
    // Fast path: no MEDIA tokens in the (possibly combined) string.
    if(!/MEDIA:/.test(combined)){
      const prefixTail=_smdMediaPrefixTail(combined);
      if(prefixTail && tails && parser && prefixTail.length < _MEDIA_TAIL_MAX){
        const stable=combined.slice(0, combined.length-prefixTail.length);
        if(stable) writeCurrent(stable);
        _smdMediaTailSet(tails, parser, prefixTail, parent, baseAddText, data, writeText);
        return;
      }
      writeCurrent(combined);
      return;
    }
    // Walk the combined string, slicing into prose + MEDIA token runs.
    // Prose runs go through the owning text writer. MEDIA tokens go through
    // the single-token DOMParser helper only after a grammar delimiter or
    // authoritative parser finalization proves the ref is complete.
    const re=/MEDIA:([^\s\)\]]+)/g;
    let last=0, m;
    let unmatchedTail=null;
    while((m=re.exec(combined))){
      const matchEnd = m.index + m[0].length;
      if(m.index>last){
        const slice = combined.slice(last, m.index);
        writeCurrent(slice);
      }
      const parts=typeof _mediaTokenParts==='function'?_smdMediaTokenParts(combined,m.index,m[1],parent):null;
      // An add_text callback boundary is never proof that the logical ref is
      // complete: later callbacks can append a filename suffix, query, or
      // fragment even when this callback ends at a familiar extension. Keep
      // the trailing candidate buffered until grammar or parser finalization
      // supplies an authoritative boundary.
      if(matchEnd===combined.length){
        const candidate = combined.slice(m.index);
        if(candidate.length < _MEDIA_TAIL_MAX){
          unmatchedTail = candidate;
        } else {
          writeCurrent(candidate);
        }
        last = combined.length;
        break;
      }
      if(parts&&_smdAppendMediaNode(parent,parts[0])){
        if(parts[1]) writeCurrent(parts[1]);
      }else{
        writeCurrent(m[0]);
      }
      last = matchEnd;
    }
    // Tail buffer — hold trailing bytes that look like an unterminated
    // MEDIA prefix; flush any prose before the partial MEDIA suffix.
    const rest = combined.slice(last);
    if(rest){
      const tailMatch = /MEDIA:[^\s\)\]]*$/.exec(rest);
      const prefixTail = tailMatch ? '' : _smdMediaPrefixTail(rest);
      const tailValue = tailMatch ? tailMatch[0] : prefixTail;
      if(tailValue && rest.length < _MEDIA_TAIL_MAX){
        const tailStart = tailMatch ? tailMatch.index : rest.length-prefixTail.length;
        if(tailStart>0) writeCurrent(rest.slice(0, tailStart));
        unmatchedTail = tailValue;
      } else {
        writeCurrent(rest);
      }
    }
    if(tails && parser){
      _smdMediaTailSet(tails, parser, unmatchedTail, parent, baseAddText, data, writeText);
    }
  }
  // Single-token DOM splice. Only ever fed the output of
  // _inlineMediaHtmlForRef (trusted markup fragment). Plain text
  // goes through baseAddText → createTextNode — NEVER here.
  function _smdAppendMediaNode(parent, rawRef){
    if(!parent||!rawRef) return false;
    const mediaHtml = (typeof _inlineMediaHtmlForRef==='function')
      ? _inlineMediaHtmlForRef(String(rawRef))
      : '';
    if(!mediaHtml) return false;
    let host=null;
    try{
      const doc=new DOMParser().parseFromString('<div>'+mediaHtml+'</div>','text/html');
      host=doc.body&&doc.body.firstChild;
    }catch(_){ host=null; }
    if(!host||!host.childNodes||!host.childNodes.length) return false;
    const frag=document.createDocumentFragment();
    while(host.firstChild) frag.appendChild(host.firstChild);
    parent.appendChild(frag);
    _smdScheduleMediaPostProcess(parent);
    return true;
  }
  function _smdScheduleMediaPostProcess(root){
    if(!root) return;
    if(typeof _postProcessWithAnchorSuppression!=='function'
      && typeof postProcessRenderedMessages!=='function'
      && typeof _applyMediaPlaybackPreferences!=='function') return;
    const run=()=>{
      try{
        if(typeof _postProcessWithAnchorSuppression==='function') _postProcessWithAnchorSuppression(root);
        else if(typeof postProcessRenderedMessages==='function') postProcessRenderedMessages(root);
        if(typeof _applyMediaPlaybackPreferences==='function') _applyMediaPlaybackPreferences(root);
      }catch(_){}
    };
    if(typeof requestAnimationFrame==='function') requestAnimationFrame(run);
    else if(typeof setTimeout==='function') setTimeout(run,0);
    else run();
  }
  // Per-parser tail buffer keyed by parser instance so concurrent
  // smd parsers (live prose + anchor-scene rows + tool-card streams)
  // keep their own pending bytes. Cleared inside _smdEndParser /
  // _clearAnchorProseIncrementalNode on stream end.
  const _SMD_MEDIA_TAIL = (typeof WeakMap!=='undefined') ? new WeakMap() : new Map();
  // Sentinel for parserFor fallback — a dedicated object instead of
  // a string, so WeakMap.set doesn't throw TypeError when all three
  // parser-identity sources are unavailable (Greptile #3).
  const __SMD_PARSER_FALLBACK = {};
  function _smdParserKey(data, el){
    return (data && data.parser) || (el && el.__smdParser) || __SMD_PARSER_FALLBACK;
  }
  function _smdBindParserIdentity(renderer, parser, el){
    if(renderer&&renderer.data) renderer.data.parser=parser;
    if(el) el.__smdParser=parser;
  }
  function _smdClearParserIdentity(el, parser){
    if(!el || (parser && el.__smdParser!==parser)) return;
    try{delete el.__smdParser;}catch(_){el.__smdParser=null;}
  }
  function _smdMediaTailClear(parser){
    if(_SMD_MEDIA_TAIL && parser) _SMD_MEDIA_TAIL.delete(parser);
    // Also clear the fallback key if it was ever set
    if(_SMD_MEDIA_TAIL && parser === __SMD_PARSER_FALLBACK) _SMD_MEDIA_TAIL.delete(parser);
  }
  function _safeSmdRenderer(el){
    const renderer=window.smd.default_renderer(el);
    const baseSetAttr=renderer.set_attr;
    const baseAddText=renderer.add_text;
    const writePlainText=(writeParent, writeData, writeText)=>{
      _smdAppendPlainText(writeParent, writeData, writeText, baseAddText);
    };
    const parserFor = (data)=>{
      return _smdParserKey(data, el);
    };
    renderer.add_text=(data,text)=>{
      const parent=data&&data.nodes&&data.nodes[data.index];
      _smdMediaAwareAddText(baseAddText, parent, data, text, _SMD_MEDIA_TAIL, parserFor(data), writePlainText);
    };
    renderer.set_attr=(data,attr,value)=>{
      const isHref=window.smd&&attr===window.smd.HREF;
      const isSrc=window.smd&&attr===window.smd.SRC;
      const allowed=isSrc?_smdImgSrcAllowed(value):_SMD_SAFE_URL_RE.test(String(value||''));
      if(isHref&&/^(file|workspace|session):\/\//i.test(String(value||''))){
        baseSetAttr(data,attr,_smdLinkHref(value));
        if(/^session:\/\//i.test(String(value||''))){
          const node=data&&data.nodes&&data.nodes[data.index];
          if(node&&node.classList) node.classList.add('session-link');
        }
        return;
      }
      if((isHref||isSrc)&&!allowed){
        const node=data&&data.nodes&&data.nodes[data.index];
        if(node&&node.setAttribute) node.setAttribute('data-blocked-scheme','1');
        return;
      }
      baseSetAttr(data,attr,value);
    };
    return renderer;
  }
  function _streamFadeWordCountOf(text){
    const m=String(text||'').match(/\S+/g);
    return m?m.length:0;
  }
  function _streamFadeAppendText(el, text){
    if(!el) return;
    const value=String(text||'');
    if(!value) return;
    const reduceMotion=_streamFadeReduceMotionEnabled();
    const frag=document.createDocumentFragment();
    const wordRe=/(\S+)(\s*)/g;
    const appendStartedAt=performance.now();
    let last=0, match, changed=false;
    // Silent-prefix window (same contract as _streamFadeRenderer.add_text):
    // after a rewind-triggered rebuild, words before the rewind point must
    // not replay their fade animation.
    let silentLeft=_streamFadeSilentPrefixChars||0;
    while((match=wordRe.exec(value))){
      if(match.index>last) frag.appendChild(document.createTextNode(value.slice(last,match.index)));
      if(reduceMotion){
        frag.appendChild(document.createTextNode(match[1]));
      }else if(silentLeft>0){
        frag.appendChild(document.createTextNode(match[1]));
        silentLeft-=match[0].length;
      }else{
        const span=document.createElement('span');
        span.className='stream-fade-word is-new';
        const fadeMs=_streamFadeCurrentMs||_STREAM_FADE_MS;
        if(fadeMs!==_STREAM_FADE_MS) span.style.setProperty('--stream-fade-ms',fadeMs+'ms');
        span.textContent=match[1];
        frag.appendChild(span);
        _streamFadeLatestAnimationEndAt=Math.max(_streamFadeLatestAnimationEndAt,appendStartedAt+fadeMs);
      }
      if(match[2]) frag.appendChild(document.createTextNode(match[2]));
      last=match.index+match[0].length;
      changed=true;
    }
    if(silentLeft>0) _streamFadeSilentPrefixChars=silentLeft;
    else _streamFadeSilentPrefixChars=0;
    if(!changed){
      frag.appendChild(document.createTextNode(value));
    }else if(last<value.length){
      frag.appendChild(document.createTextNode(value.slice(last)));
    }
    el.appendChild(frag);
  }
  // Rendered-text-space mute for rewind rebuilds (#6783 review): after a
  // rewind-triggered rebuild every word is a fresh `is-new` span. Compare the
  // OLD rendered text (snapshot before rebuild) with the NEW rendered text in
  // RENDERED coordinates — what smd's add_text actually emits; markdown
  // delimiters, link destinations and MEDIA token bytes never reach it — and
  // strip `is-new` from spans inside the common prefix, so already-visible
  // words don't replay their fade while the genuinely new tail still animates.
  function _streamFadeMuteRenderedPrefix(rootEl, prevRendered){
    if(!rootEl || !prevRendered) return;
    const newRendered=(rootEl.textContent||'');
    if(!newRendered) return;
    const _maxCommon=Math.min(prevRendered.length,newRendered.length);
    let _common=0;
    while(_common<_maxCommon&&prevRendered.charCodeAt(_common)===newRendered.charCodeAt(_common)) _common+=1;
    if(_common<=0) return;
    let consumed=0;
    const _walk=(node)=>{
      if(!node||consumed>_common) return;
      const isText=node.nodeType===3||node.type==='text';
      if(isText){
        const len=(node.textContent||'').length;
        const start=consumed;
        consumed+=len;
        // Text node inside a fade span that starts before the common-prefix
        // boundary → mute the span (drop is-new, keeping the word visible
        // without replaying its animation).
        if(start<_common){
          const parent=node.parentNode;
          if(parent&&/\bstream-fade-word\b/.test(parent.className||'')&&/\bis-new\b/.test(parent.className||'')){
            if(parent.classList&&typeof parent.classList.remove==='function'){
              parent.classList.remove('is-new');
            }else{
              parent.className=String(parent.className||'').replace(/\bis-new\b/g,'').replace(/\s{2,}/g,' ').trim();
            }
          }
        }
        return;
      }
      const kids=node.childNodes||node.children;
      if(kids){ for(let i=0;i<kids.length;i++) _walk(kids[i]); }
    };
    _walk(rootEl);
  }
  // Exposed for the transparent-stream fade prose reconciler in ui.js
  // (same pattern as __anchorProseIncrementalNode above): the no-cursor
  // rebuild branch of _refreshTransparentFadeProseRow snapshots the rendered
  // text before clearing and re-applies this mute so only genuinely-new tail
  // words animate (#7082 review). The helper is stateless, so unlike
  // __anchorProseIncrementalNode it never needs to be cleared per-stream.
  if(typeof window!=='undefined') window.__streamFadeMuteRenderedPrefix=_streamFadeMuteRenderedPrefix;
  function _streamFadePauseAfter(text, paragraphBreakIndex){
    if(paragraphBreakIndex>=0) return 90;
    const trimmed=String(text||'').trimEnd();
    if(/[.!?]["\x27)\]]*$/.test(trimmed)) return 45;
    if(/[:;]["\x27)\]]*$/.test(trimmed)) return 30;
    return 0;
  }
  function _streamFadeNextText(targetText, revealAll=false){
    targetText=String(targetText||'');
    const now=performance.now();
    if(!targetText){
      const hadVisible=!!_streamFadeVisibleText;
      _resetStreamFadeState();
      return {text:'', caughtUp:true, changed:hadVisible};
    }
    if(revealAll){
      // Synchronous flush (transport recovery): show the whole backlog now and
      // move the playout cursor to the end, so the next fade frame continues
      // from the painted text instead of rewinding to the last revealed word.
      const changed=_streamFadeVisibleText!==targetText;
      _streamFadeVisibleText=targetText;
      _streamFadeVisibleWords=_streamFadeWordCountOf(targetText);
      _streamFadeWordCarry=0;
      _streamFadeHoldUntilMs=0;
      return {text:targetText, caughtUp:true, changed};
    }
    if(!_streamFadeVisibleText||!targetText.startsWith(_streamFadeVisibleText)){
      // Markdown/tool stripping can rewrite the visible prefix. Shrink the
      // playout cursor to the common prefix instead of resetting to zero —
      // a full reset would replay the fade animation on every already-visible
      // word whenever the display text briefly rewinds (e.g. tool-call XML
      // being stripped mid-stream). Only when nothing overlaps does the playout
      // need a true from-scratch start.
      let _commonLen=0;
      const _maxCommon=Math.min(_streamFadeVisibleText.length,targetText.length);
      while(_commonLen<_maxCommon&&_streamFadeVisibleText.charCodeAt(_commonLen)===targetText.charCodeAt(_commonLen)) _commonLen+=1;
      if(_commonLen>0){
        _streamFadeVisibleText=targetText.slice(0,_commonLen);
        _streamFadeVisibleWords=_streamFadeWordCountOf(_streamFadeVisibleText);
        _streamFadeWordCarry=0;
        _streamFadeLastTickMs=0;
        _streamFadeStartedAt=0;
        // changed:true forces the DOM to sync to the shrunken prefix this
        // frame (dropping the rewind tail). The rebuild mutes the common
        // prefix so no fade animation is replayed.
        return {text:_streamFadeVisibleText,caughtUp:_streamFadeVisibleText===targetText,changed:true};
      }
      _resetStreamFadeState();
    }
    if(!_streamFadeLastTickMs){
      _streamFadeLastTickMs=now;
      _streamFadeStartedAt=now;
    }
    if(_streamFadeVisibleText===targetText) return {text:_streamFadeVisibleText,caughtUp:true,changed:false};

    const remaining=targetText.slice(_streamFadeVisibleText.length);
    const backlogWords=_streamFadeWordCountOf(remaining);
    const targetWords=_streamFadeVisibleWords+backlogWords;
    const elapsedMs=Math.max(16,Math.min(120,now-_streamFadeLastTickMs));
    _streamFadeLastTickMs=now;

    // OpenWebUI fades the actual arriving tokens, so long/fast responses naturally
    // appear to accelerate. Hermes has a playout buffer, so track incoming word
    // velocity and play out faster than it instead of using a metronomic cadence.
    // LLM telemetry is usually tokens/sec, but the UI reveals words. A fixed word
    // cadence can look stuck even when token throughput is high, so combine:
    //   1) live target-word arrival velocity, 2) backlog pressure, 3) time ramp.
    if(!_streamFadeLastArrivalMs){
      _streamFadeLastArrivalMs=now;
      _streamFadeLastTargetWords=targetWords;
    } else if(targetWords>_streamFadeLastTargetWords){
      const arrivalElapsedMs=Math.max(16, now-_streamFadeLastArrivalMs);
      const instantArrivalWps=(targetWords-_streamFadeLastTargetWords)*1000/arrivalElapsedMs;
      // EWMA smooths bursty token chunks without hiding sustained fast output.
      _streamFadeArrivalWps=_streamFadeArrivalWps
        ? (_streamFadeArrivalWps*0.65 + instantArrivalWps*0.35)
        : instantArrivalWps;
      _streamFadeLastArrivalMs=now;
      _streamFadeLastTargetWords=targetWords;
    } else if(targetWords<_streamFadeLastTargetWords){
      _streamFadeLastTargetWords=targetWords;
      _streamFadeLastArrivalMs=now;
      _streamFadeArrivalWps=0;
    }

    if(now<_streamFadeHoldUntilMs){
      return {text:_streamFadeVisibleText,caughtUp:false,changed:false};
    }

    const streamAgeSeconds=Math.max(0, (now-(_streamFadeStartedAt||now))/1000);
    const baseWps=22 + Math.min(streamAgeSeconds*2.5, 28); // 22 → 50 wps over long answers
    const arrivalWps=_streamFadeArrivalWps ? Math.min(_streamFadeArrivalWps*1.05 + 8, 160) : 0;
    const backlogWps=backlogWords>0 ? Math.min(22 + backlogWords*1.1, 160) : 0;
    const wordsPerSecond=Math.min(160, Math.max(baseWps, arrivalWps, backlogWps));
    const speedFadeRatio=Math.max(0,Math.min(1,(wordsPerSecond-50)/(160-50)));
    _streamFadeCurrentMs=Math.round(_STREAM_FADE_MS+(_STREAM_FADE_MAX_MS-_STREAM_FADE_MS)*speedFadeRatio);

    _streamFadeWordCarry+=elapsedMs*wordsPerSecond/1000;
    if(!_streamFadeVisibleText) _streamFadeWordCarry=Math.max(_streamFadeWordCarry,1);
    let wordsToReveal=Math.floor(_streamFadeWordCarry);
    // At very high throughput, cap each frame to a small readable wave. Sustained
    // playback still catches up, but whole paragraphs no longer pop in at once.
    const waveCap=backlogWords>=160?3:2;
    wordsToReveal=Math.min(wordsToReveal,waveCap,backlogWords);
    if(wordsToReveal<1) return {text:_streamFadeVisibleText,caughtUp:false,changed:false};
    _streamFadeWordCarry=Math.max(0,_streamFadeWordCarry-wordsToReveal);

    let cut=0;
    const wordRe=/(\s*\S+\s*)/g;
    let match;
    while(wordsToReveal>0&&(match=wordRe.exec(remaining))){
      cut=wordRe.lastIndex;
      wordsToReveal-=1;
    }
    if(cut<=0) cut=Math.min(remaining.length,4);
    const chunk=remaining.slice(0,cut);
    const paragraphMatch=chunk.match(/\n\s*\n/);
    const paragraphBreak=paragraphMatch ? paragraphMatch.index : -1;
    if(paragraphMatch) cut=paragraphBreak+paragraphMatch[0].length;
    const revealed=remaining.slice(0,cut);
    _streamFadeVisibleText+=revealed;
    _streamFadeVisibleWords+=_streamFadeWordCountOf(revealed);
    const pauseMs=_streamFadePauseAfter(revealed,paragraphBreak);
    if(pauseMs) _streamFadeHoldUntilMs=now+pauseMs;
    if(_streamFadeVisibleText.length>targetText.length) _streamFadeVisibleText=targetText;
    return {text:_streamFadeVisibleText,caughtUp:_streamFadeVisibleText===targetText,changed:true};
  }
  function _renderStreamingFadeMarkdown(displayText, revealAll=false){
    if(!assistantBody) return true;
    const next=_streamFadeNextText(displayText, revealAll);
    if(!next.changed) return next.caughtUp;
    assistantBody.classList.add('stream-fade-active');
    if(!_shouldUseTransparentStreamFade()){
      if(!_smdParser&&window.smd){
        if(_smdReconnect){assistantBody.innerHTML='';_smdReconnect=false;}
        _smdNewParser(assistantBody,true);
      }
      if(_smdParser){
        _smdWrite(next.text,true);
      }else{
        assistantBody.innerHTML=renderMd ? renderMd(next.text||'') : esc(next.text||'');
        _sanitizeSmdLinks(assistantBody);
      }
      _streamFadeDomText=String(next.text||'');
      return next.caughtUp;
    }
    if(_smdParser){
      _smdEndParser();
      assistantBody.textContent='';
      _streamFadeDomText='';
    }
    _smdReconnect=false;
    if(!_streamFadeDomText&&assistantBody.textContent){
      assistantBody.textContent='';
    }
    if(!String(next.text||'').startsWith(_streamFadeDomText)){
      assistantBody.textContent='';
      _streamFadeDomText='';
    }
    const delta=String(next.text||'').slice(_streamFadeDomText.length);
    if(delta) assistantBody.appendChild(document.createTextNode(delta));
    _streamFadeDomText=String(next.text||'');
    return next.caughtUp;
  }
  function _streamFadeCurrentDisplayText(){
    const parsed=_parseStreamState();
    return segmentStart===0
      ? parsed.displayText
      : _stripXmlToolCalls(assistantText.slice(segmentStart));
  }
  function _drainStreamFadeBeforeDone(onDone){
    const drainStartedAt=performance.now();
    let forcedDone=false;
    const step=()=>{
      if(!assistantBody){onDone();return;}
      const target=_streamFadeCurrentDisplayText();
      const caughtUp=_renderStreamingFadeMarkdown(target);
      const anchorProcessText=_streamFadeDomText||target;
      if(anchorProcessText) _upsertAnchorProcessProse(anchorProcessText);
      scrollIfPinned();
      if(caughtUp){
        // parser_end can flush pending markdown text; include that final text in
        // the fade wait instead of replacing it immediately in renderMessages().
        if(_smdParser) _smdEndParser();
        // Let the last released words visibly finish their stagger + fade before
        // the final renderMessages() DOM replacement removes the live spans.
        const remainingAnimationMs=Math.max(_STREAM_FADE_MS, _streamFadeLatestAnimationEndAt-performance.now());
        setTimeout(onDone, Math.min(remainingAnimationMs, _STREAM_FADE_DONE_MAX_MS));
        return;
      }
      // Final SSE `done` means the canonical completed session is available.
      // The optional word-fade playout must not keep that completed answer
      // hidden behind the live Thinking state for large/bursty responses.
      if(!forcedDone&&performance.now()-drainStartedAt>=_STREAM_FADE_DONE_DRAIN_MAX_MS){
        forcedDone=true;
        if(_smdParser) _smdEndParser();
        onDone();
        return;
      }
      setTimeout(()=>requestAnimationFrame(step), 33);
    };
    step();
  }
  function _flushPendingSegmentRender(options={}){
    _flushPendingReasoningRender();
    const force=!!(options&&options.force);
    const skipAnchorProcessProse=!!(options&&options.skipAnchorProcessProse);
    if(!assistantBody||(!force&&!_renderPending)) return;
    // #6449: guard — this stream's session is no longer the active pane.
    // Callers already gate on _isActiveSession(), but add the guard here too
    // so any future call-site cannot leak rendering into the wrong session.
    if(!_isActiveSession()) return;
    if(_renderPending) _cancelAnimationFramePendingStreamRender();
    const displayText=segmentStart===0
      ? _parseStreamState().displayText
      : _stripXmlToolCalls(assistantText.slice(segmentStart));
    if(!force&&_shouldUseLiveProseFade()){
      // Transport recovery keeps this segment open. Paint through the fade
      // renderer so its playout cursor and DOM stay consistent; the plain smd
      // path below would be rewound by the next fade frame.
      _renderStreamingFadeMarkdown(displayText,true);
      const fadeText=_streamFadeDomText||displayText;
      if(!skipAnchorProcessProse) _upsertAnchorProcessProse(fadeText);
      if(typeof _syncLiveWorklogReasonsForAnchor==='function') _syncLiveWorklogReasonsForAnchor(assistantRow, fadeText);
      return;
    }
    if(_smdParser){
      _smdWrite(displayText);
    } else if(window.smd){
      // Parser was nulled out (e.g. by a prior segment end) but smd is
      // available — recreate it on the existing element. Uses the non-fade
      // renderer to match standard rendering, avoiding O(n²) innerHTML
      // churn on long responses (#4704). Clear any content the renderMd()
      // fallback already wrote first: _smdNewParser resets _smdWrittenText to
      // '' but does NOT clear the element, so a following _smdWrite(displayText)
      // would append the full accumulated segment ON TOP of the existing
      // fallback render and duplicate the live text.
      assistantBody.innerHTML='';
      _smdNewParser(assistantBody, false);
      if(_smdParser) _smdWrite(displayText);
    } else if(renderMd){
      assistantBody.innerHTML=renderMd(displayText);
    } else {
      assistantBody.innerHTML=esc(displayText);
    }
    if(!skipAnchorProcessProse) _upsertAnchorProcessProse(displayText,{sealed:force});
    if(typeof _syncLiveWorklogReasonsForAnchor==='function') _syncLiveWorklogReasonsForAnchor(assistantRow, displayText);
  }
  function _resetAssistantSegment(){
    assistantRow=null;
    assistantBody=null;
    segmentStart=assistantText.length;
    _freshSegment=true;
    _smdEndParser();
    _resetStreamFadeState();
  }
  function _rememberRunJournalCursor(e){
    const raw=String(e&&e.lastEventId||'').trim();
    if(!raw) return;
    const tail=raw.includes(':')?raw.slice(raw.lastIndexOf(':')+1):raw;
    const seq=Number.parseInt(tail,10);
    if(Number.isFinite(seq)&&seq>_lastRunJournalSeq){
      _lastRunJournalSeq=seq;
      _lastRunJournalEventId=raw;
      // Mirror the advanced cursor onto the persisted INFLIGHT entry. persistInflightState()
      // saves `inflight.lastRunJournalSeq`, and a hard reload / reattach reads it back as the
      // `after_seq` replay floor (see attachLiveStream reconnecting init). Without this write
      // the persisted seq stayed 0, so a reload restored `lastAssistantText` and then replayed
      // the run journal from the zero floor (after_seq of 0) ON TOP of it — duplicating
      // already-rendered live reply content. Throttled persist keeps this off the hot token path. (#3401 reconnect dup)
      const inflight=INFLIGHT[activeSid];
      if(inflight){
        inflight.lastRunJournalSeq=seq;
        inflight.lastRunJournalEventId=raw;
        if(typeof _throttledPersist==='function') _throttledPersist();
      }
    }
  }
  function _runJournalReplayAfterSeq(){
    return Math.max(0,_lastRunJournalSeq||0);
  }
  function _runJournalReplayParams(){
    // `replay=1` documents frontend intent. The server selects replay when the
    // stream id no longer has a live worker; `after_seq` prevents duplicated
    // journal events after this EventSource has already rendered part of the
    // same run. `after_event_id` keeps that cursor run-aware so a stale cursor
    // from an earlier interrupted stream cannot suppress a newer stream whose
    // sequence numbers started over from 1.
    return `&replay=1&after_seq=${encodeURIComponent(String(_runJournalReplayAfterSeq()))}&after_event_id=${encodeURIComponent(_lastRunJournalEventId||'')}`;
  }

  function _stableStringify(value){
    const normalize=(v)=>{
      if(v===null||typeof v!=='object') return v;
      if(Array.isArray(v)) return v.map(normalize);
      const obj={};
      const keys=Object.keys(v).sort();
      for(const key of keys){
        obj[key]=normalize(v[key]);
      }
      return obj;
    };
    try{
      return JSON.stringify(normalize(value));
    }catch(_){
      return String(value||'');
    }
  }

  function _hashString(value){
    let hash=2166136261;
    for(let i=0;i<String(value||'').length;i++){
      hash^=String(value||'').charCodeAt(i);
      hash=Math.imul(hash,16777619);
    }
    return (hash>>>0).toString(16);
  }

  function _toolCallSignature(d, activityBurstId, activitySegmentSeq){
    const name=String(d&&d.name||'').trim().toLowerCase();
    const bid=Number(activityBurstId);
    const seq=Number(activitySegmentSeq);
    const args=d&&d.args;
    return `${name}|${Number.isFinite(bid)?bid:0}|${Number.isFinite(seq)?seq:0}|${_stableStringify(args)}`;
  }

  function _liveToolTid(d, activityBurstId, activitySegmentSeq){
    const explicit=String(d&&(d.tid||d.id||d.tool_call_id||d.tool_use_id||d.call_id)||'').trim();
    if(explicit) return explicit;
    return `live-${activeSid}-${_hashString(_toolCallSignature(d,activityBurstId,activitySegmentSeq))}`;
  }

  function _coerceLiveToolCallSignature(tc, activityBurstId, activitySegmentSeq){
    if(tc&&typeof tc==='object' && !tc._liveToolCallSignature){
      tc._liveToolCallSignature=_toolCallSignature(tc,activityBurstId,activitySegmentSeq);
    }
    return tc&&tc._liveToolCallSignature||'';
  }

  function _findPendingLiveToolCallIndex(toolCalls, opts){
    if(!Array.isArray(toolCalls)) return -1;
    const wantedTid=opts&&opts.tid||'';
    const wantedName=String(opts&&opts.name||'');
    const wantedSig=opts&&opts.signature||'';
    const wantedBurst=Number(opts&&opts.activityBurstId);
    const wantedSeq=Number(opts&&opts.activitySegmentSeq);
    const allowDone=!!(opts&&opts.allowDone);
    const matchName=(candidate)=>{
      return !candidate||!candidate.name||!wantedName ? false : String(candidate.name)===wantedName;
    };
    if(wantedTid){
      for(let i=toolCalls.length-1;i>=0;i--){
        const candidate=toolCalls[i];
        if(!candidate||typeof candidate!=='object') continue;
        if(!allowDone&&candidate.done===true) continue;
        const candidateTid=String(candidate.tid||candidate.id||candidate.tool_call_id||candidate.tool_use_id||candidate.call_id||'');
        if(candidateTid&&candidateTid===wantedTid) return i;
      }
      // An explicit id is authoritative: never merge a different identified
      // call through the name/args signature fallback below.
      return -1;
    }
    if(wantedSig){
      for(let i=toolCalls.length-1;i>=0;i--){
        const candidate=toolCalls[i];
        if(!candidate||typeof candidate!=='object') continue;
        if(!allowDone&&candidate.done===true) continue;
        const canonicalSig=_coerceLiveToolCallSignature(
          candidate,
          Number.isFinite(wantedBurst)?wantedBurst:activityBurstFallbackFromCandidate(candidate),
          Number.isFinite(wantedSeq)?wantedSeq:activitySegmentSeqFallbackFromCandidate(candidate),
        );
        if(canonicalSig&&canonicalSig===wantedSig) return i;
      }
    }
    for(let i=toolCalls.length-1;i>=0;i--){
      const candidate=toolCalls[i];
      if(!candidate||typeof candidate!=='object') continue;
      if(!allowDone&&candidate.done===true) continue;
      if(!matchName(candidate)) continue;
      const candidateSeq=Number(candidate.activitySegmentSeq);
      const candidateBid=Number(candidate.activityBurstId);
      if(Number.isFinite(wantedSeq)&&Number.isFinite(candidateSeq)&&candidateSeq!==wantedSeq) continue;
      if(Number.isFinite(wantedBurst)&&Number.isFinite(candidateBid)&&candidateBid!==wantedBurst) continue;
      return i;
    }
    return -1;
  }

  function activityBurstFallbackFromCandidate(candidate){
    return Number(candidate && candidate.activityBurstId);
  }
  function activitySegmentSeqFallbackFromCandidate(candidate){
    return Number(candidate && candidate.activitySegmentSeq);
  }

  function _coerceLiveToolCallSeq(candidate){
    const raw=Number.isFinite(candidate)?candidate:Number(candidate&&candidate.activitySegmentSeq);
    return Number.isFinite(raw)&&raw>0?raw:undefined;
  }

  function _currentLiveToolAnchor(){
    const segmentSeq=Number(
      assistantRow&&assistantRow.getAttribute('data-live-segment-seq')||
      _assistantSegmentSeq||
      _currentLiveSegmentSeq||
      0
    );
    const burst=Number(_currentActivityBurstId);
    return {
      segmentSeq:Number.isFinite(segmentSeq)&&segmentSeq>0?segmentSeq:undefined,
      burstId:Number.isFinite(burst)?burst:0,
    };
  }

  function upsertLiveToolCall(d, phase){
    if(!d||d.name==='clarify') return null;
    const name=String(d&&d.name||'').trim();
    if(!name) return null;
    const current=_currentLiveToolAnchor();
    const inflight=INFLIGHT[activeSid] || (INFLIGHT[activeSid]={
      messages:[...S.messages],
      uploaded:[...uploaded],
      toolCalls:[],
    });
    if(!Array.isArray(inflight.toolCalls)) inflight.toolCalls=[];
    if(!Array.isArray(inflight.messages)) inflight.messages=[...(inflight.messages||[])];

    const explicitTid=String(d&&d.tid||d&&d.id||d&&d.tool_call_id||d&&d.tool_use_id||d&&d.call_id||'').trim();
    const isComplete=phase==='complete';
    let signature=_toolCallSignature(d,current.burstId,current.segmentSeq);
    let index=-1;

    if(explicitTid){
      index=_findPendingLiveToolCallIndex(inflight.toolCalls,{
        tid:explicitTid,
        allowDone:isComplete,
      });
    }
    if(index<0 && !explicitTid){
      index=_findPendingLiveToolCallIndex(inflight.toolCalls,{
        signature,
        name,
        activityBurstId:current.burstId,
        activitySegmentSeq:current.segmentSeq,
        allowDone:isComplete,
      });
    }
    if(index<0 && isComplete && !explicitTid){
      index=_findPendingLiveToolCallIndex(inflight.toolCalls,{
        name,
        activityBurstId:current.burstId,
        allowDone:true,
      });
    }

    let tc=null;
    if(index>=0&&inflight.toolCalls[index]){
      tc=inflight.toolCalls[index];
    }

    if(!tc){
      tc={
        name,
        preview:String(d.preview||''),
        args:d.args||{},
        snippet:'',
        done:isComplete,
        tid:explicitTid||_liveToolTid(d,current.burstId,current.segmentSeq),
        activityBurstId:current.burstId,
        activitySegmentSeq:_coerceLiveToolCallSeq(current.segmentSeq),
      };
      if(!isComplete){
        tc.started_at=Date.now()/1000;
      }
      if(isComplete) tc._createdByComplete=true;
      inflight.toolCalls.push(tc);
      if(!signature){
        signature=_toolCallSignature(tc,tc.activityBurstId,tc.activitySegmentSeq);
      }
    } else {
      if(!tc.name) tc.name=name;
      if(!tc._liveToolCallSignature){
        tc._liveToolCallSignature=_toolCallSignature(tc,tc.activityBurstId,tc.activitySegmentSeq);
      }
    }

    if(isComplete){
      if(d.preview){
        tc.snippet=tc.snippet||String(d.preview||'');
        if(!tc.preview) tc.preview=String(d.preview||'');
      }
    } else {
      tc.preview=String(d.preview||tc.preview||'');
    }
    if(d.args!==undefined) tc.args=d.args;
    if(d.snippet!==undefined) tc.snippet=d.snippet;
    tc._liveToolCallSignature = _toolCallSignature(tc,tc.activityBurstId,tc.activitySegmentSeq);
    tc.activityBurstId = Number.isFinite(Number(tc.activityBurstId))
      ? Number(tc.activityBurstId)
      : current.burstId;

    const currentSegmentSeq=_coerceLiveToolCallSeq(current.segmentSeq);
    const startSeq=_coerceLiveToolCallSeq(tc._toolCallStartSeq);
    const inferredSeq=_coerceLiveToolCallSeq(tc.activitySegmentSeq);
    if(!isComplete){
      if(inferredSeq===undefined && currentSegmentSeq!==undefined){
        tc.activitySegmentSeq=currentSegmentSeq;
      } else if(inferredSeq!==undefined){
        tc.activitySegmentSeq=inferredSeq;
      }
      tc._toolCallStartSeq=tc.activitySegmentSeq;
    } else if(startSeq!==undefined){
      tc.activitySegmentSeq=startSeq;
    } else if(inferredSeq!==undefined){
      tc.activitySegmentSeq=inferredSeq;
    }

    if(isComplete){
      tc.done=true;
      if(typeof d.is_error==='boolean') tc.is_error=d.is_error;
      if(d.duration!==undefined) tc.duration=d.duration;
      if(tc.started_at===undefined||tc.started_at===null) tc.started_at=Date.now()/1000;
      if(!tc.tid) tc.tid=explicitTid||_liveToolTid(d,tc.activityBurstId,tc.activitySegmentSeq);
    } else {
      tc.done=false;
      tc.started_at=tc.started_at||Date.now()/1000;
    }

    S.toolCalls=inflight.toolCalls;
    persistInflightState();
    return tc;
  }

  let _lastRenderMs=0;
  // Parse-result cache: _scheduleRender can accept a pre-computed _parseStreamState()
  // from the token event handler, avoiding a duplicate O(n) scan inside _doRender
  // when the rAF fires before the next token arrives.
  let _cachedParsed=null;
  let _cachedParsedText='';
  let _cachedParsedReasoning='';
  // !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
function _scheduleRender(parsed){
    // If caller provides a pre-computed parse result, cache it for _doRender.
    if(parsed){
      _cachedParsed=parsed;
      _cachedParsedText=assistantText;
      _cachedParsedReasoning=liveReasoningText;
    }
    if(_renderPending) return;
    if(_streamFinalized) return; // Bug A: don't schedule new rAF after stream finalized
    // #6449: guard — this stream's session is no longer the active frontend pane.
    // Drop the scheduled render instead of writing into a detached or wrong-session DOM.
    // Callers (token/interim_assistant handlers) already gate on _isActiveSession(), but
    // the rAF/setTimeout window between schedule and execution can outlive a session switch.
    if(!_isActiveSession()) return;
    _renderPending=true;
    // Cap render rate to ~15fps. The browser's rAF fires at 60fps, but each DOM
    // update takes 50-150ms on large sessions. During GC pauses, rAF callbacks
    // accumulate and then execute all at once, blocking the main thread for
    // multi-second stretches and crashing the renderer (Chrome error code 4/5).
    // Throttling to 66ms intervals prevents this pileup without noticeable
    // visual degradation — streaming text updates still feel immediate.
    // performance.now() is monotonic so tab suspend/resume and NTP adjustments
    // cannot produce negative or enormous deltas.
    const sinceLastMs=performance.now()-_lastRenderMs;
// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    const _doRender=()=>{
      _pendingRafHandle=null;
      _renderPending=false;
      // Guard: a pending setTimeout+rAF can outlive stream finalization.
      if(_streamFinalized) return;
      if(!_isActiveSession()||S.activeStreamId!==streamId){
        _flushPendingReasoningRender();
        return;
      }
      // Mobile scroll-jank guard: temporarily disable overflow-anchor before DOM
      // writes to suppress Chromium scroll re-anchoring during streaming growth.
      if(typeof window._fixMobileScrollJank==='function') window._fixMobileScrollJank();
      _lastRenderMs=performance.now();
      const parsed=_cachedParsed&&_cachedParsedText===assistantText&&_cachedParsedReasoning===liveReasoningText ? _cachedParsed : _parseStreamState();
      _cachedParsed=null;
      _renderLiveThinking(parsed);
      // Restore inline steer boxes (at recorded index) + Processing Steer
      // lines after EVERY live render — heartbeat/token rebuilds wipe them
      // otherwise, pushing the final form down (Joe, 2026-12-22).
      if(typeof window.__reappendProcessingSteerLines==='function') window.__reappendProcessingSteerLines();
      const displayText = segmentStart===0
        ? parsed.displayText                          // first segment: uses think-tag stripping
        : _stripXmlToolCalls(assistantText.slice(segmentStart));
      let anchorProcessText=displayText;
      if(assistantBody){
        if(_shouldUseLiveProseFade()){
          const caughtUp=_renderStreamingFadeMarkdown(displayText);
          anchorProcessText=_streamFadeDomText||'';
          if(!caughtUp&&!_streamFinalized){
            setTimeout(()=>_scheduleRender(), 33);
          }
        } else {
          assistantBody.classList.remove('stream-fade-active');
          _resetStreamFadeState();
          if(!_smdParser&&window.smd){
            // On reconnect: prior content in assistantBody came from a different smd parser run.
            // Clear it and start fresh — renderMessages() on done will restore the full content.
            if(_smdReconnect){assistantBody.innerHTML='';_smdReconnect=false;}
            _smdNewParser(assistantBody);
          }
        if(_smdParser){
          _smdWrite(displayText);
        } else {
            // Fallback: smd not loaded yet, reconnect session, or smd unavailable — use renderMd
            // for every live segment. Without this, the first segment inserts raw
            // parsed.displayText and users see unformatted markdown until done.
            const fallbackText = segmentStart===0
              ? parsed.displayText
              : _stripXmlToolCalls(assistantText.slice(segmentStart));
            assistantBody.innerHTML = renderMd ? renderMd(fallbackText) : esc(fallbackText);
          }
        }
        if(typeof _syncLiveWorklogReasonsForAnchor==='function') _syncLiveWorklogReasonsForAnchor(assistantRow, displayText);
      }
      if(anchorProcessText) _upsertAnchorProcessProse(anchorProcessText);
      scrollIfPinned();
      _throttledSnapshotLiveTurn();
    };
    const frameIntervalMs=_shouldUseLiveProseFade()?33:66;
    if(sinceLastMs>=frameIntervalMs){
      _pendingRafHandle=requestAnimationFrame(_doRender);
    } else {
      _pendingRafHandle=setTimeout(()=>{_pendingRafHandle=requestAnimationFrame(_doRender);}, frameIntervalMs-sinceLastMs);
    }
  }

  function _completeAutomaticCompressionOnLiveProgress(sessionId){
    const sid=String(sessionId||'');
    const hasRunningLiveCard=!!document.querySelector('[data-live-compression-card="1"][data-compression-started-at]');
    const hasRunningState=!!(window._compressionUi&&window._compressionUi.automatic&&window._compressionUi.phase==='running'&&(!sid||!window._compressionUi.sessionId||String(window._compressionUi.sessionId)===sid));
    if(!hasRunningLiveCard&&!hasRunningState) return false;
    _ensureAnchorCompressionCompletedOnLiveProgress(sid);
    if(typeof appendLiveCompressionCard==='function'){
      appendLiveCompressionCard({
        sessionId:sid,
        phase:'done',
        automatic:true,
        message:'Context auto-compressed',
      });
    }
    return true;
  }

  function _bindSidebarIdleRecovery(live){
    let pending=null;
    live.cancelIdleRecovery=()=>{
      if(pending&&pending.timer) clearTimeout(pending.timer);
      pending=null;
    };
    live.recoverFromSidebarIdle=()=>{
      if(pending||_streamFinalized||_terminalStateReached||_pendingStreamEndRecovery) return;
      const request={inflight:INFLIGHT[activeSid],timer:null};
      const isCurrent=()=>pending===request&&!_streamFinalized&&!_terminalStateReached&&
        LIVE_STREAMS[activeSid]===live&&live.source.readyState===1&&
        S.session&&S.session.session_id===activeSid&&S.activeStreamId===streamId&&
        INFLIGHT[activeSid]===request.inflight&&
        !(typeof _sendInProgressFor==='function'&&_sendInProgressFor(activeSid));
      pending=request;
      // Give the independently delivered terminal frame a short handoff window,
      // then use canonical session recovery even if the transport stays OPEN.
      // One ticket spans both timer and request; list refreshes cannot extend it.
      request.timer=setTimeout(async()=>{
        request.timer=null;
        if(!isCurrent()){
          if(pending===request) live.cancelIdleRecovery();
          return;
        }
        try{
          let runtimeStatus=null;
          try{
            runtimeStatus=await api(
              `/api/chat/stream/status?stream_id=${encodeURIComponent(streamId)}`,
              {timeoutMs:8000,retries:0,timeoutToast:false}
            );
          }catch(_){
            // Runtime ownership is authoritative here.  If the probe itself
            // fails, do not infer completion from already-cleared session
            // fields; surface the existing interrupted-stream path instead.
            if(isCurrent()) _handleStreamError(live.source);
            return;
          }
          if(!isCurrent()) return;
          if(!runtimeStatus||typeof runtimeStatus.active!=='boolean'){
            _handleStreamError(live.source);
            return;
          }
          // Gateway success writeback clears persisted active/pending fields
          // before post-turn goal evaluation and terminal event emission.
          // STREAMS-backed status therefore owns this decision: an exact active
          // runtime must keep its OPEN browser handoff even if the sidebar row
          // already looks idle.
          if(runtimeStatus.active) return;
          const status=await _restoreSettledSession(live.source,{
            status:true,
            isCurrent,
            requestOptions:{timeoutMs:8000,retries:0,timeoutToast:false},
            preserveVisibleOnShorterTerminalSnapshot:true,
          });
          // A stale sidebar response is not permission to terminate a worker
          // which the authoritative session snapshot still reports as active.
          if(isCurrent()&&status!=='restored'&&status!=='active') _handleStreamError(live.source);
        }finally{
          if(pending===request) live.cancelIdleRecovery();
        }
      },1500);
    };
    for(const event of ['done','cancel','apperror','stream_end','error']){
      live.source.addEventListener(event,live.cancelIdleRecovery);
    }
  }

function _snapToTailIfPinned(snapshot){
  try{
    // Snapshot is captured BEFORE the render — the live flags can be
    // reset by the restore itself, so the pre-render pinned state is
    // the truth. Only a manual scroll breaks the pin.
    if(snapshot&&snapshot.pinned!==true) return;
    if(!snapshot&&(_messageUserUnpinned||!_scrollPinned)) return;
    // Cancel the tail chase first — the COLD restore starts a glide
    // from the clamped (near-top) scrollTop, and its accumulator would
    // overwrite this snap every frame (the delayed jump + long scroll).
    if(typeof _smoothFollowRAF!=='undefined'&&_smoothFollowRAF){ cancelAnimationFrame(_smoothFollowRAF); _smoothFollowRAF=0; }
    if(typeof _settleRAF!=='undefined'&&_settleRAF){ cancelAnimationFrame(_settleRAF); }
    const _el=document.getElementById('messages');
    if(_el){
      // Use the established tail floor when available, but reset it when
      // the DOM shrank below it (a smaller render window) — a stale
      // floor would snap DOWN after the shrink's UP clamp. Same rule
      // as the chase's LARGE-DIP RESET.
      const _rawMaxTop=Math.max(0,_el.scrollHeight-_el.clientHeight);
      const _floor=(typeof _el.__smoothTailFloor==='number'&&isFinite(_el.__smoothTailFloor))?_el.__smoothTailFloor:0;
      const _maxTop=(_floor>0 && _rawMaxTop<_floor-(typeof GLIDE_FLOOR_RESET_PX!=='undefined'?GLIDE_FLOOR_RESET_PX:60))?_rawMaxTop:Math.max(_rawMaxTop,_floor);
      if(typeof jumpToAbsolute==='function') jumpToAbsolute(_maxTop,{instant:true,pin:true});
      else{
        _el.scrollTop=_maxTop;
        _messageUserUnpinned=false;_scrollPinned=true;_nearBottomCount=2;
        _lastScrollTop=_el.scrollTop;_lastMessageClientHeight=_el.clientHeight;
      }
      // Reset the chase accumulator to the snapped position — a stale
      // __smoothFollowPos (from the wipe-clamped position) would make
      // the next chase write scrollTop back up, then glide down.
      _el.__smoothFollowPos=_el.scrollTop;
      _smoothFollowVel=0;_smoothFollowAccel=0;
    } else if(typeof scrollToBottom==='function') scrollToBottom();
  }catch(_){}
}

  function _removeSteerInlineBoxesForStream(streamId){
    if(!streamId||typeof document==='undefined') return;
    document.querySelectorAll('.steer-inline-box').forEach(e=>{
      const key=e.getAttribute('data-steer-inline')||'';
      // Inline keys are streamId|normalized-text. Never remove another
      // chat's boxes when a delayed done callback runs after a chat switch.
      if(key.startsWith(streamId+'|')) e.remove();
    });
  }

  // !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
function _wireSSE(source){
    // Capture the stream's session/load ownership before any event callback or
    // recovery await can outlive a same-session reload.
    if(source){
      source.__streamScrollOwner = {
        sessionId: activeSid,
        loadGeneration: typeof _loadSessionGeneration === 'number' ? _loadSessionGeneration : null,
        streamId,
        source
      };
    }
    // Pinned means pinned: snap to maxTop synchronously after a settle
    // render. Only a manual scroll breaks the pin; an unpinned reader
    // keeps their position. Used by the done handler, the stream-end
    // fallback, and the settled-session recovery render — the delayed
    // recovery render otherwise restores a stale absolute position and
    // the reader jumps to the start, then the chase climbs back down.
    const existingLive=LIVE_STREAMS[activeSid];
    if(existingLive&&existingLive.source&&existingLive.source!==source){
      if(typeof existingLive.dispose==='function') existingLive.dispose(true);
      if(typeof existingLive.cancelIdleRecovery==='function') existingLive.cancelIdleRecovery();
      try{if(existingLive.source.readyState!==2)existingLive.source.close();}catch(_){ }
    }
    LIVE_STREAMS[activeSid]={streamId,source,dispose:(reconnecting=false)=>{
      if(reconnecting) _flushPendingSegmentRender();
      else { _streamFinalized=true; _stopProcessingPromptHeartbeat(); }
      _cancelAnimationFramePendingStreamRender();
    }};
    _bindSidebarIdleRecovery(LIVE_STREAMS[activeSid]);

    // Joe (2026-12-22): while busy processing the main prompt, output
    // "Processing Prompt" about once a second into the permanent stream (the
    // live turn's blocks — NOT a tool/worklog entry). One line per second,
    // appended to the live turn so it reads as stream output while the agent
    // is deep-thinking. Cleared on done/error. setTimeout chain (not
    // setInterval) so node harnesses that stub setTimeout can exit.
    let _processingPromptTimer=null;
    const _stopProcessingPromptHeartbeat=()=>{
      if(_processingPromptTimer){clearTimeout(_processingPromptTimer);_processingPromptTimer=null;}
      // Terminal exit: clear the inline-box registry for THIS stream and
      // the per-session buffers — entries must not replay into later
      // turns (old steer lines reappearing). Persisted rows render
      // themselves after settle. Use this closure's own activeSid /
      // streamId, never the global S.session / S.activeStreamId — when
      // one stream ends while another chat is visibly streaming, the
      // global reads would clear the visible chat's entries instead.
      if(typeof window!=='undefined'){
        if(window._steerInlineBoxes){
          for(const _k of Object.keys(window._steerInlineBoxes)){
            if(window._steerInlineBoxes[_k]&&window._steerInlineBoxes[_k].streamId===streamId) delete window._steerInlineBoxes[_k];
          }
        }
        if(activeSid){
          if(window._processingSteerBufferBySid) delete window._processingSteerBufferBySid[activeSid];
          if(window._processingPromptBufferBySid) delete window._processingPromptBufferBySid[activeSid];
        }
      }
    };
    const _appendProcessingPromptLine=()=>{
      // Steer-test only: normal processing shows no heartbeat lines.
      if(typeof _steerTestMode!=='function'||!_steerTestMode()) return;
      if(_terminalStateReached||_streamFinalized) return;
      // Append as a buffered DOM line at the end of the live turn's blocks
      // (like the steer tick) — NOT into assistantText. Rebuilding the live
      // turn from assistantText wipes inline steer boxes and the segCount
      // restore then lands them lower (the first steer pushed down by the
      // processing prompt). The durable heartbeat log persists separately.
      try{
        // Greptile P2: key the log by session — two chats streaming at
        // once must not mix heartbeat lines under the wrong chat.
        if(!window._heartbeatLogBySid) window._heartbeatLogBySid={};
        if(!window._heartbeatLogBySid[activeSid]) window._heartbeatLogBySid[activeSid]=[];
        window._heartbeatLogBySid[activeSid].push('Processing Prompt …');
        // Buffer for rebuild-restore (token renders wipe raw DOM lines).
        // Keyed by session — two chats streaming at once must not mix
        // buffered prompt lines.
        if(!window._processingPromptBufferBySid) window._processingPromptBufferBySid={};
        if(!window._processingPromptBufferBySid[activeSid]) window._processingPromptBufferBySid[activeSid]=[];
        window._processingPromptBufferBySid[activeSid].push('Processing Prompt …');
        const _lt=document.getElementById('liveAssistantTurn');
        const _blocks=_lt?_lt.querySelector('.assistant-turn-blocks'):null;
        if(_blocks){
          const _line=document.createElement('div');
          _line.className='processing-prompt-line';
          _line.textContent='Processing Prompt …';
          _blocks.appendChild(_line);
        }
      }catch(_){}
    };
    // Persist the accumulated heartbeat log as durable session state at
    // settle (done/cancel) — live-only DOM fades, the log survives.
    window._persistHeartbeatLog=async (sid)=>{
      try{
        const _log=(window._heartbeatLogBySid&&window._heartbeatLogBySid[sid])||[];
        if(!_log.length||!sid||typeof api!=='function') return;
        const _prior=(S.session&&S.session.session_id===sid&&Array.isArray(S.session.processing_log))
          ? S.session.processing_log
          : ((window._postedHeartbeatLogBySid&&Array.isArray(window._postedHeartbeatLogBySid[sid]))?window._postedHeartbeatLogBySid[sid]:[]);
        window._heartbeatLogBySid[sid]=[];
        const _resp=await api('/api/session/heartbeat',{method:'POST',retries:0,body:JSON.stringify({session_id:sid,lines:_log})}).catch(()=>null);
        // The endpoint returns the full accumulated log after applying its
        // 200-line cap. Use that authoritative value; on a failed request,
        // retain the prior log plus this batch instead of dropping history.
        const _authoritative=_resp&&Array.isArray(_resp.processing_log)
          ? _resp.processing_log.slice()
          : [..._prior,..._log].slice(-200);
        if(!window._postedHeartbeatLogBySid) window._postedHeartbeatLogBySid={};
        window._postedHeartbeatLogBySid[sid]=_authoritative;
        if(S.session && S.session.session_id===sid) S.session.processing_log=_authoritative;
      }catch(_){}
    };
    // Render the durable processing_log (from the session projection) after
    // a settle render — steer-test only (normal processing shows neither
    // the live lines nor this block). Insert BEFORE the last child so the
    // tail stays on the permanent content (the assistant answer), not on
    // a block of transient 'Processing Prompt …' lines.
    window._renderProcessingLog=()=>{
      if(typeof _steerTestMode!=='function'||!_steerTestMode()) return;
      try{
        const _log=(S.session&&Array.isArray(S.session.processing_log)&&S.session.processing_log.length)?S.session.processing_log:((window._postedHeartbeatLogBySid&&S.session&&window._postedHeartbeatLogBySid[S.session.session_id])||[]);
        if(!_log.length) return;
        const _inner=document.getElementById('msgInner');
        if(!_inner||_inner.querySelector('.processing-log-block')) return;
        const _block=document.createElement('div');
        _block.className='processing-log-block';
        _log.forEach(t=>{
          const _line=document.createElement('div');
          _line.className='processing-log-line';
          _line.textContent=t;
          _block.appendChild(_line);
        });
        const _last=_inner.lastElementChild;
        if(_last) _inner.insertBefore(_block,_last);
        else _inner.appendChild(_block);
      }catch(_){}
    };
    const _processingPromptTick=()=>{
      if(_terminalStateReached||_streamFinalized) return;
      _appendProcessingPromptLine();
      if(_processingPromptTimer!==null) _processingPromptTimer=setTimeout(_processingPromptTick,1000);
    };
    _stopProcessingPromptHeartbeat();
    _processingPromptTimer=setTimeout(_processingPromptTick,1000);

    // Joe (2026-12-22): once a steer is acted on (promoted from the pending
    // box into the stream), output "Processing Steer N" once per second into
    // the main stream for ten seconds, then stop — the next tool-call boundary
    // then allows more steers to be handled. One steer at a time: a new
    // promotion stops the previous timer. The pending badge disappears on
    // promotion via _reappendSteerIndicator().
    let _steerProcessingCount=0;
    let _steerProcessingTimer=null;
    const _stopSteerProcessing=()=>{
      if(_steerProcessingTimer){clearTimeout(_steerProcessingTimer);_steerProcessingTimer=null;}
    };
    const _startSteerProcessing=(n, key)=>{
      // Steer-test only: normal processing shows no "Processing Steer N" lines.
      if(typeof _steerTestMode!=='function'||!_steerTestMode()) return;
      // Prompt processing pauses while a steer is being processed — no
      // interleaving. Resumes after the 10s window.
      _stopProcessingPromptHeartbeat();
      _stopSteerProcessing();
      let _ticks=0;
      const _steerTick=()=>{
        if(_terminalStateReached||_streamFinalized) return;
        // After the FINAL FORM: append into the DOM immediately after the
        // inline steer box, not into assistantText (which renders ABOVE
        // the box). Buffered so rebuilds can re-append them.
        try{
          const _lt=document.getElementById('liveAssistantTurn');
          const _blocks=_lt?_lt.querySelector('.assistant-turn-blocks'):null;
          const _box=_blocks&&key?_blocks.querySelector('[data-steer-inline="'+key+'"]'):null;
          const _text='Processing Steer '+n+' …';
          if(!window._heartbeatLogBySid) window._heartbeatLogBySid={};
          if(!window._heartbeatLogBySid[activeSid]) window._heartbeatLogBySid[activeSid]=[];
          window._heartbeatLogBySid[activeSid].push(_text);
          if(!window._processingSteerBufferBySid) window._processingSteerBufferBySid={};
          if(!window._processingSteerBufferBySid[activeSid]) window._processingSteerBufferBySid[activeSid]=[];
          window._processingSteerBufferBySid[activeSid].push({key:key||'',text:_text});
          if(_box){
            const _line=document.createElement('div');
            _line.className='processing-steer-line';
            _line.textContent=_text;
            _box.insertAdjacentElement('afterend',_line);
          }
        }catch(_){}
        _ticks++;
        if(_ticks<10) _steerProcessingTimer=setTimeout(_steerTick,1000);
        else{
          _steerProcessingTimer=null;
          // Steer window done: prompt processing resumes.
          if(!_terminalStateReached&&!_streamFinalized) _processingPromptTimer=setTimeout(_processingPromptTick,1000);
        }
      };
      // Emit ONE line immediately on promotion — the settle drain can
      // promote several steers at once, and the 1s timer would otherwise
      // leave only the last one visible ("Steer 1 processing" but never
      // Steer 2/3). _steerTick() already schedules its next tick; a
      // second schedule here would fire twice per second and overwrite
      // the first timer handle (greptile P2).
      _steerTick();
    };
    // Re-append buffered Processing Steer lines AND inline steer boxes after
    // a renderMessages rebuild wiped the live turn (called from
    // _reappendSteerIndicator's rAF, after its renderMessages). Boxes are
    // restored at their recorded block index — not pushed to the bottom by
    // later prompt output.
    window.__reappendProcessingSteerLines=()=>{
      try{
        const _lt=document.getElementById('liveAssistantTurn');
        const _blocks=_lt?_lt.querySelector('.assistant-turn-blocks'):null;
        if(!_blocks) return;
        // Restore missing inline boxes after the recorded segment count
        // (stable across rebuilds), not at the bottom.
        const boxes=window._steerInlineBoxes||{};
        const _curStreamId=(typeof S!=='undefined'&&S.activeStreamId)||null;
        for(const k of Object.keys(boxes)){
          // Previous-run boxes belong to the persisted rows (rendered by
          // renderMessages after settle) — restoring them into the NEW
          // turn puts the previous message's steers below the newest
          // message (Joe's order bug). Only restore boxes from the
          // current run.
          if(boxes[k].streamId && _curStreamId && boxes[k].streamId!==_curStreamId) continue;
          if(_blocks.querySelector('[data-steer-inline="'+k+'"]')) continue;
          const _box=document.createElement('div');
          _box.className='msg-row steer-inline-box';
          _box.dataset.role='user';
          _box.dataset.steerInline=k;
          if(boxes[k].steerId)_box.dataset.steerId=boxes[k].steerId;
          if(boxes[k].orderIndex!==null&&boxes[k].orderIndex!==undefined&&Number.isFinite(Number(boxes[k].orderIndex))) _box.setAttribute('data-steer-order-index',String(boxes[k].orderIndex));
          const _badge=document.createElement('span');
          _badge.className='steer-row-badge';
          _badge.title='Delivered as an interruption (steer)';
          _badge.textContent='Steer';
          const _body=document.createElement('div');
          _body.className='msg-body';
          _body.textContent=boxes[k].text;
          _box.appendChild(_badge);
          _box.appendChild(_body);
          const _segs=_blocks.querySelectorAll('.assistant-segment');
          if(boxes[k].segCount===0){
            // No segment had rendered at promotion (#9520): place by the
            // text boundary — first if no text yet, else after the first
            // segment (the pre-steer text), so later output stays below.
            if(Number(boxes[k].textLen||0)===0){
              if(_segs.length) _blocks.insertBefore(_box,_segs[0]);
              else _blocks.appendChild(_box);
            } else if(_segs.length){
              _blocks.insertBefore(_box,_segs[0].nextSibling||_segs[_segs.length-1]);
            } else _blocks.appendChild(_box);
          } else {
            const _target=_segs[boxes[k].segCount-1];
            if(_target&&_target.nextSibling) _blocks.insertBefore(_box,_target.nextSibling);
            else if(_target) _blocks.appendChild(_box);
            else _blocks.appendChild(_box);
          }
        }
        const _curSid=(typeof S!=='undefined'&&S&&S.session&&S.session.session_id)||'';
        const buf=(window._processingSteerBufferBySid&&window._processingSteerBufferBySid[_curSid])||[];
        if(buf.length){
          // Clear stale copies first (rebuild may have kept some).
          _blocks.querySelectorAll('.processing-steer-line').forEach(e=>e.remove());
          const byKey={};
          buf.forEach(b=>{(byKey[b.key]=byKey[b.key]||[]).push(b.text);});
          for(const k of Object.keys(byKey)){
            const _box=_blocks.querySelector('[data-steer-inline="'+k+'"]');
            if(!_box) continue;
            byKey[k].forEach(t=>{
              const _line=document.createElement('div');
              _line.className='processing-steer-line';
              _line.textContent=t;
              _box.insertAdjacentElement('afterend',_line);
            });
          }
        }
        const pbuf=(window._processingPromptBufferBySid&&window._processingPromptBufferBySid[_curSid])||[];
        if(pbuf.length){
          _blocks.querySelectorAll('.processing-prompt-line').forEach(e=>e.remove());
          pbuf.forEach(t=>{
            const _line=document.createElement('div');
            _line.className='processing-prompt-line';
            _line.textContent=t;
            _blocks.appendChild(_line);
          });
        }
        // Restored boxes are committed to the stream — re-run promotion
        // so pending entries whose box just landed leave the pending box
        // (otherwise a committed steer stays shown as pending).
        if(typeof _reappendSteerIndicator==='function'){ try{ _reappendSteerIndicator(); }catch(_){} }
      }catch(_){}
    };

    // Note on #631 Bug B: the original PR description stated the server
    // "replays buffered token events" on reconnect, and proposed resetting
    // the accumulators here so the re-sent tokens wouldn't double the prefix.
    // That is NOT how the server actually works — api/routes._handle_sse_stream
    // reads a one-shot queue.Queue() that delivers each event to exactly one
    // consumer; a reconnect picks up from the current queue position and gets
    // only events produced during the outage.  Resetting the accumulators here
    // would wipe the already-displayed content and restart the response from
    // the first post-reconnect token — a real data-loss regression.
    //
    // The "doubled response" / "stuck cursor" symptom is fully explained by
    // Bug A (trailing rAF after `done` inserting a new live-turn wrapper) —
    // the fixes below (_streamFinalized guard + cancelAnimationFrame in the
    // terminal handlers) address it without needing a reset here.

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('token',e=>{
      if(_terminalStateReached||_streamFinalized) return;
      const d=JSON.parse(e.data);
      assistantText+=d.text;
      syncInflightAssistantMessage();
      if(!S.session||S.session.session_id!==activeSid) return;
      _completeAutomaticCompressionOnLiveProgress(activeSid);
      if(_freshSegment) appendThinking('', _liveThinkingPlacement());
      // Once the assistant row exists its creation gate is already satisfied, and
      // the throttled _doRender re-parses once per frame anyway — so the per-token
      // full-text parse here is pure waste (O(n)/token -> O(n^2) over the answer).
      // Still call ensureAssistantRow() every token exactly as before (cheap; it
      // also starts a new segment on a post-tool _freshSegment). Only the parse is
      // skipped, and only once the row exists. (#5455 WS2.3)
      if(assistantRow){
        ensureAssistantRow();
        _scheduleRender();
      }else{
        const parsed=_parseStreamState();
        if(String((parsed&&parsed.displayText)||'').trim()) ensureAssistantRow();
        _scheduleRender(parsed);
      }
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('interim_assistant',e=>{
      if(_terminalStateReached||_streamFinalized) return;
      const d=JSON.parse(e.data);
      const visible=String(d&&d.text?d.text:'').trim();
      const alreadyStreamed=!!(d&&d.already_streamed);
      const reasoningEcho=!!(d&&d.reasoning_echo);
      if(!visible){
        return;
      }
      if(reasoningEcho) _stripLiveReasoningEcho(visible);
      _flushPendingReasoningRender();
      liveReasoningText='';
      if(alreadyStreamed){
        if(!S.session||S.session.session_id!==activeSid){
          recordActivityBoundary();
          _resetAssistantSegment();
          return;
        }
        _completeAutomaticCompressionOnLiveProgress(activeSid);
        const parsed=_parseStreamState();
        if(String((parsed&&parsed.displayText)||'').trim()||assistantRow){
          ensureAssistantRow(true);
          _flushPendingSegmentRender({force:true});
          if(typeof finalizeThinkingCard==='function') finalizeThinkingCard();
          if(typeof closeCurrentLiveActivityGroup==='function') closeCurrentLiveActivityGroup();
          recordActivityBoundary();
        }
        _resetAssistantSegment();
        return;
      }
      assistantText += assistantText ? `\n\n${visible}` : visible;
      visibleInterimSnippets.push(visible);
      syncInflightAssistantMessage();
      if(!S.session||S.session.session_id!==activeSid){
        recordActivityBoundary();
        _resetAssistantSegment();
        return;
      }
      _completeAutomaticCompressionOnLiveProgress(activeSid);
      ensureAssistantRow(true);
      if(assistantRow) assistantRow.setAttribute('data-interim','1');
      _flushPendingSegmentRender({force:true,skipAnchorProcessProse:true});
      if(typeof finalizeThinkingCard==='function') finalizeThinkingCard();
      if(typeof closeCurrentLiveActivityGroup==='function') closeCurrentLiveActivityGroup();
      _applyToAnchor('interim_assistant',d,e);
      // Collapse old interim notes once more than INTERIM_COLLAPSE_THRESHOLD accumulate.
      const INTERIM_COLLAPSE_THRESHOLD=3;
      if(visibleInterimSnippets.length>INTERIM_COLLAPSE_THRESHOLD&&assistantRow){
        const blocks=assistantRow.parentElement;
        if(blocks){
          const anchorSceneOwnsLive=!!(blocks.closest&&blocks.closest('[data-anchor-scene-live-owner="1"]'));
          if(anchorSceneOwnsLive){
            blocks.querySelectorAll('.interim-collapse-toggle').forEach(el=>el.remove());
          }else{
            const allInterim=Array.from(blocks.querySelectorAll('[data-interim="1"]'));
            const toHide=allInterim.slice(0,allInterim.length-INTERIM_COLLAPSE_THRESHOLD);
            let toggle=blocks.querySelector('.interim-collapse-toggle');
            if(!toggle){
              toggle=document.createElement('span');
              toggle.className='interim-collapse-toggle';
              // No per-element listener: clicks are handled by a delegated
              // document-level handler (see _interimCollapseDelegatedClick) so
              // the toggle keeps working after a live-turn DOM restore
              // (snapshotLiveTurnHtmlForSession/restoreLiveTurnHtmlForSession
              // rebuild via innerHTML, which would drop a direct listener and
              // leave the collapsed notes permanently unreachable). The
              // threshold rides on the markup so the handler stays stateless.
              toggle.dataset.threshold=String(INTERIM_COLLAPSE_THRESHOLD);
              if(toHide.length) toHide[0].before(toggle);
            }
            // Skip re-collapse when the user expanded manually; always update the stored count.
            if(!toggle.dataset.expanded){
              toHide.forEach(el=>el.classList.add('interim-collapsed'));
            }
            const stillHidden=blocks.querySelectorAll('[data-interim="1"].interim-collapsed').length;
            if(stillHidden) toggle.textContent='Show '+stillHidden+' earlier update'+(stillHidden===1?'':'s');
          }
        }
      }
      recordActivityBoundary();
      _resetAssistantSegment();
      _scheduleRender();
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('reasoning',e=>{
      if(_terminalStateReached||_streamFinalized) return;
      if(!_ownsActiveStreamOrBackground()) return;
      const d=JSON.parse(e.data);
      const text=d.text||'';
      reasoningText += text;
      liveReasoningText += text;
      if(d.text&&S.session&&S.session.session_id===activeSid) _completeAutomaticCompressionOnLiveProgress(activeSid);
      syncInflightAssistantMessage();
      if(text&&S.session&&S.session.session_id===activeSid&&S.activeStreamId===streamId){
        // Replay can deliver hundreds of growing reasoning chunks at once.
        _reasoningRenderPending=true;
        _scheduleRender();
      }
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('tool',e=>{
      if(_terminalStateReached||_streamFinalized) return;
      if(!S.session||S.session.session_id!==activeSid||S.activeStreamId!==streamId) return;
      const d=JSON.parse(e.data);
      if(d.name==='clarify') return;
      _completeAutomaticCompressionOnLiveProgress(activeSid);
      const tc=upsertLiveToolCall(d,'start');
      if(!tc) return;
      const pendingDisplayTextBeforeTool=segmentStart===0
        ? (_parseStreamState().displayText||'')
        : _stripXmlToolCalls(assistantText.slice(segmentStart));
      if(String(pendingDisplayTextBeforeTool||'').trim()) _upsertAnchorProcessProse(pendingDisplayTextBeforeTool,{sealed:true,render:false});
      _applyToAnchor('tool',{...d,...tc},e,null,{render:false});

      if(S.session&&S.session.session_id===activeSid&&typeof scheduleRenderSessionArtifacts==='function') scheduleRenderSessionArtifacts();
      if(!S.session||S.session.session_id!==activeSid) return;
      // Provider reasoning/thinking is a Worklog Thinking Card, separate from
      // tool cards. Close the current live card before appending a tool row.
      if(typeof finalizeThinkingCard==='function') finalizeThinkingCard();
      liveReasoningText='';
      const oldRow=$('toolRunningRow');if(oldRow)oldRow.remove();
      const pendingDisplayText=segmentStart===0
        ? (_parseStreamState().displayText||'')
        : _stripXmlToolCalls(assistantText.slice(segmentStart));
      if((assistantRow&&assistantBody)||String(pendingDisplayText||'').trim()){
        ensureAssistantRow(true);
      }
      // Prose and tool state are already in the registry. Paint their combined
      // result once, synchronously, before snapshotting; no deferred timer.
      _flushPendingSegmentRender({force:true,skipAnchorProcessProse:true});
      if(!_renderAnchorLiveScene()) appendLiveToolCard(tc,{sessionId:activeSid,streamId});
      snapshotLiveTurn();
      _freshSegment=true;
      _smdEndParser();
      _resetAssistantSegment();
      scrollIfPinned();
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('tool_complete',e=>{
      if(_terminalStateReached||_streamFinalized) return;
      if(!S.session||S.session.session_id!==activeSid||S.activeStreamId!==streamId) return;
      const d=JSON.parse(e.data);
      if(d.name==='clarify') return;
      _completeAutomaticCompressionOnLiveProgress(activeSid);
      const tc=upsertLiveToolCall(d,'complete');
      if(!tc) return;
      tc.is_error=!!d.is_error;
      const pendingDisplayTextBeforeComplete=segmentStart===0
        ? (_parseStreamState().displayText||'')
        : _stripXmlToolCalls(assistantText.slice(segmentStart));
      if(String(pendingDisplayTextBeforeComplete||'').trim()) _upsertAnchorProcessProse(pendingDisplayTextBeforeComplete,{sealed:true,render:false});
      _applyToAnchor('tool_complete',{...d,...tc,is_error:!!d.is_error},e,null,{render:false});
      if(typeof noteWorkspaceMutationsFromToolCall==='function') noteWorkspaceMutationsFromToolCall(tc);
      if(S.session&&S.session.session_id===activeSid&&typeof scheduleRenderSessionArtifacts==='function') scheduleRenderSessionArtifacts();
      if(!S.session||S.session.session_id!==activeSid) return;
      _maybeNotifyPersistentStateSaved(tc);
      if(typeof refreshOpenPreviewIfMutated==='function') refreshOpenPreviewIfMutated();
      if(tc._createdByComplete){
        const pendingDisplayText=segmentStart===0
          ? (_parseStreamState().displayText||'')
          : _stripXmlToolCalls(assistantText.slice(segmentStart));
        if((assistantRow&&assistantBody)||String(pendingDisplayText||'').trim()){
          ensureAssistantRow(true);
          _flushPendingSegmentRender({force:true,skipAnchorProcessProse:true});
        }
        if(!_renderAnchorLiveScene()) appendLiveToolCard(tc,{sessionId:activeSid,streamId});
        _freshSegment=true;
        _smdEndParser();
        _resetAssistantSegment();
      } else {
        if(!_renderAnchorLiveScene()) appendLiveToolCard(tc,{sessionId:activeSid,streamId});
      }
      snapshotLiveTurn();
      scrollIfPinned();
    });

    // Phase 2: dedicated `todo_state` event carries a full snapshot of
    // the upstream TodoStore.  We treat it as the single source of truth
    // for the Todos panel — never merge, always replace.  The handler
    // is intentionally cheap: parse, validate, write S.todos, mirror to
    // INFLIGHT, schedule a RAF render.  Out-of-order events are filtered
    // by ts; SSE journal replay is idempotent because snapshots are full.
    // Cross-session protection mirrors every other live listener:
    // payload.session_id must match activeSid or the event is dropped.
    source.addEventListener('todo_state',e=>{
      let d;
      try{ d=JSON.parse(e.data||'{}'); }catch(_){ return; }
      if(!d||typeof d!=='object') return;
      // Cross-session double check: payload.session_id is the SSE-side
      // filter (some legacy emissions omit it), and S.session.session_id
      // is the UI-side filter (a late event that arrives after the user
      // already navigated to another session must not pollute S.todos).
      // Both must agree with activeSid before we touch global state.
      if(d.session_id&&d.session_id!==activeSid) return;
      if(!S.session||S.session.session_id!==activeSid) return;
      if(!Array.isArray(d.todos)) return;
      const incomingTs=Number(d.ts)||0;
      const currentTs=(S.todoStateMeta&&Number(S.todoStateMeta.ts))||0;
      // Strictly older snapshots are discarded; equal-ts events still
      // apply so a compression-source refresh can land on the same
      // second as the tool emit it follows.
      if(incomingTs&&currentTs&&incomingTs<currentTs) return;
      S.todos=d.todos;
      S.todoStateMeta={
        ts:incomingTs||(Date.now()/1000),
        source:String(d.source||'tool'),
        version:Number(d.version)||1,
      };
      const inflight=INFLIGHT[activeSid];
      if(inflight){
        inflight.todos=S.todos;
        inflight.todoStateMeta=S.todoStateMeta;
      }
      if(typeof persistInflightState==='function') persistInflightState();
      if(typeof scheduleTodosRefresh==='function') scheduleTodosRefresh();
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('approval',e=>{
      const d=JSON.parse(e.data);
      _applyToAnchor('approval',d,e);
      showApprovalForSession(activeSid, d, d.pending_count || 1);
      playAttentionSound(_attentionSoundKey(activeSid,'approval',1));
      // Browser notification is owned by showApprovalCard()/_notifyPromptCard()
      // so every surfacing path (SSE, fallback poll, post-respond refresh,
      // reload) dedupes through the same per-id gate.
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('clarify',e=>{
      const d=JSON.parse(e.data);
      _applyToAnchor('clarify',d,e);
      showClarifyForSession(activeSid, d);
      playAttentionSound(_attentionSoundKey(activeSid,'clarify',1));
      // Browser notification is owned by showClarifyCard()/_notifyPromptCard().
    });

    source.addEventListener('state_saved',e=>{
      let d={};
      try{ d=JSON.parse(e.data||'{}'); }catch(_){}
      if((d.session_id||activeSid)!==activeSid) return;
      if(!S.session||S.session.session_id!==activeSid) return;
      _applyToAnchor('state_saved',d,e,null,{render:false});
      _showPersistentStateToast(d.kind, d.name||'', {created:String(d.action||'').toLowerCase()==='created'});
    });

    // Stream-local titles survive the delayed done/fade rebind after compression.
    const _pendingTitleUpdates=new Map();
    const _pendingTitleExpectedCurrent=new Map();
    source.addEventListener('title',e=>{
      let d={};
      try{ d=JSON.parse(e.data||'{}'); }catch(_){}
      // Accept either the title TARGET session or the stream OWNER session:
      // after an A→B compression rotation a reattached listener runs with
      // activeSid=B, and the server keys this event on the title target (B)
      // while a mid-stream listener that captured the pre-rotation activeSid=A
      // must still receive it. Matching either id rejects only genuinely
      // foreign streams (#7318 re-gate).
      if((d.session_id||activeSid)!==activeSid && d.stream_owner_session_id!==activeSid) return;
      const targetSid=d.target_session_id||d.session_id||activeSid;
      _pendingTitleUpdates.set(targetSid, d.title);
      _pendingTitleExpectedCurrent.set(targetSid, d.expectedCurrent);
      // Pass the server-declared previous title as expectedCurrent: after a
      // compression rotation or SSE reattach, the open session's title is the
      // malformed persisted value and nothing is remembered provisionally, so
      // a bare listener-style call would be refused and the recovered title
      // would only appear after a full reload (#7318 re-gate).
      applySessionTitleUpdate(targetSid, d.title, {expectedCurrent:d.expectedCurrent});
    });

    source.addEventListener('title_status',e=>{
      let d={};
      try{ d=JSON.parse(e.data||'{}'); }catch(_){}
      if((d.session_id||activeSid)!==activeSid) return;
      try{
        console.info('[title]', {
          status:String(d.status||''),
          reason:String(d.reason||''),
          title:String(d.title||''),
          raw_preview:String(d.raw_preview||''),
          session_id:String(d.session_id||activeSid)
        });
      }catch(_){}
    });

    source.addEventListener('context_status',e=>{
      let d={};
      try{ d=JSON.parse(e.data||'{}'); }catch(_){}
      if((d.session_id||activeSid)!==activeSid) return;
      const prefill=d.prefill||{};
      const status=String(prefill.status||'not_configured');
      const label=String(prefill.label||'session recall');
      if(status==='loaded'){
        setComposerStatus(`Context loaded: ${label}`);
      }else if(status==='error'){
        setComposerStatus(`Context unavailable: ${label}`);
        if(typeof showToast==='function') showToast(`Context unavailable: ${String(prefill.error||label)}`,3600,'warning');
      }
    });

    function _resolveGoalMessage(d){
      const key=String(d && d.message_key ? d.message_key : '').trim();
      const args=Array.isArray(d && d.message_args) ? d.message_args : [];
      const raw=String(d&&d.message||'').trim();
      if(key && typeof t==='function'){
        try{
          const translated=String(t(key,...args));
          if(translated && translated!==key)return translated;
        }catch(_){}
      }
      return raw;
    }

    source.addEventListener('goal',e=>{
      try{
        const d=JSON.parse(e.data||'{}');
        if((d.session_id||activeSid)!==activeSid) return;
        const goalState=String(d.state||'').trim();
        const goalEvaluatingMessage=t('goal_evaluating_progress');
        if(goalState==='evaluating'){
          setComposerStatus(goalEvaluatingMessage);
          return;
        }
        const msg=_resolveGoalMessage(d);
        if(!msg)return;
        _latestGoalStatus={message:msg,decision:d.decision||null,state:goalState||null};
        setComposerStatus(msg);
        showToast(msg.split('\n')[0],2600);
      }catch(_){}
    });

    source.addEventListener('goal_continue',e=>{
      try{
        const d=JSON.parse(e.data||'{}');
        const sid=d.session_id||activeSid;
        const continuation_prompt=String(d.continuation_prompt||d.text||'').trim();
        if(!continuation_prompt||sid!==activeSid)return;
        _applyToAnchor('goal_continue',d,e);
        const _modelState=_chatPayloadModelState();
        // #7855: the server continuation ID — not the prompt text — is what
        // admits this turn later, so carry it on the queued entry through
        // inline edits and combines. An edited/combined/late continuation
        // keeps its ID and keeps the goal; a genuine user message has none.
        _pendingGoalContinuation={
          sid,
          text:continuation_prompt,
          goal_continuation_id:String(d.continuation_id||'').trim(),
          model:_modelState.model,
          model_provider:_modelState.model_provider,
          profile:S.activeProfile||'default',
        };
        const toast=t('goal_continuing_toast');
        const cmsg=_resolveGoalMessage(d);
        showToast((toast&&cmsg&&cmsg!==toast)?cmsg.split('\n')[0]:toast,2200);
      }catch(_){}
    });

    // bg_task_complete: terminal(notify_on_complete=true) background process
    // exited. Option Z PIVOT: the agent wakeup is started SERVER-SIDE by the
    // drain thread (api/background_process._process_one →
    // routes.start_session_turn) with NO browser round-trip — so the
    // closed-tab case works (parity with CLI/Telegram). The browser does NOT
    // re-POST /api/chat/start anymore. This SSE event is pure LIVE-VIEW: if
    // a tab is open the server-initiated turn streams live via the normal
    // /api/chat/stream EventSource; if the tab is closed the turn still runs
    // server-side and persists to the session store.
    //
    // Idempotency: dedupe by (session_id, event_id) via a Map+TTL ring
    // buffer (`_bgTaskCompleteRingBufferAdd`).
    //
    // Option X: this handler is the in-turn (STREAMS-bound) path. The server
    // dual-emits to the persistent session-scoped channel too — the
    // `_handleBgTaskCompleteEvent` function below is shared between both
    // paths (dedupe only; the wakeup itself is server-side).
    source.addEventListener('bg_task_complete',e=>{
      if(typeof _handleBgTaskCompleteEvent==='function'){
        _handleBgTaskCompleteEvent(e, activeSid, {source:'stream'});
      }
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('done',e=>{
      if(_streamFinalized) return;
      _stopProcessingPromptHeartbeat();
      _stopSteerProcessing();
      // Persist the heartbeat log durably before the settle render. Fire-and-
      // forget (local merge covers immediate rendering); the POST lands
      // independently so the done path stays synchronous.
      if(typeof window._persistHeartbeatLog==='function') window._persistHeartbeatLog(activeSid);
      _clearStreamEndRecovery();
      if(_bailOutOfTerminalEventsFromStaleStream(source)) return;
      if(typeof _steerSettleTerminal==='function') _steerSettleTerminal(activeSid);
      // Set _streamFinalized IMMEDIATELY — before any fade delay. Without this,
      // a stream_end event arriving during the fade window sees
      // _streamFinalized=false, calls _restoreSettledSession(), and overwrites
      // S.messages with stale server data (issue #3195).
      _streamFinalized=true;
      _terminalStateReached=true;
      if(_persistTimer){clearTimeout(_persistTimer);_persistTimer=null;}
      _cancelThrottledSnapshotTimer();
      const _doneData=JSON.parse(e.data);
      const _doneEvent=e;
      const _doneStreamId=streamId;
      const _finishDone=()=>{
        // Greptile P2: the fade delay lets the user switch chats. Only
        // act if this stream still owns the pane — otherwise A's
        // delayed cleanup would remove B's boxes/scroll.
        if(typeof _isSessionCurrentPane==='function' && !_isSessionCurrentPane(activeSid)) return;
        if(typeof S!=='undefined' && S.activeStreamId && S.activeStreamId!==_doneStreamId) return;
        // Bug A fix: cancel any pending rAF and mark stream finalized before
        // the DOM is settled by renderMessages, so no trailing token/reasoning rAF
        // can reintroduce a stale thinking card or duplicate content.
        _streamFinalized=true;
        _cancelAnimationFramePendingStreamRender();
        _streamFadeCleanupReduceMotionListener();
        if(typeof finalizeThinkingCard==='function') finalizeThinkingCard();
        // Finalize smd parser — flushes any remaining buffered markdown state
        // and runs Prism + copy buttons on the live segment before the DOM is replaced
        if(assistantBody){
          const _finBody=assistantBody;
          _smdEndParser();
          requestAnimationFrame(()=>{
            if(typeof highlightCode==='function') highlightCode(_finBody);
            if(typeof addCopyButtons==='function') addCopyButtons(_finBody);
            if(typeof renderKatexBlocks==='function') renderKatexBlocks();
          });
        } else {
          _smdEndParser();
        }
        const d=_doneData;
        _flushReasoningToAnchor();
        _applyToAnchor('done',{
          status:d.status||'completed',
          usage:d.usage||null,
          created_at:d.created_at||null,
        },_doneEvent);
        _scheduleAnchorRegistryCleanup();
        _clearAnchorProseIncrementalNode();
        // Capture the live scroll snapshot BEFORE dropping the inline steer
        // boxes: removing a box above an unpinned reader's view shifts
        // that output first, so a snapshot taken after removal preserves
        // the already-shifted view and completion loses the reader's
        // place. Retain it through the settled render below.
        const _doneLiveScrollSnapshot=typeof _captureMessageScrollSnapshot==='function'
          ? _captureMessageScrollSnapshot()
          : null;
        // Joe steer bug #2: drop the live-turn inline steer boxes before the
        // settled transcript rebuilds — the persisted steer rows take over at
        // their server-side positions. In-place settlement (no full rebuild)
        // would otherwise orphan the boxes inside the finalized turn.
        try{ _removeSteerInlineBoxesForStream(_doneStreamId); }catch(_){}
        const isActiveSession=_isSessionCurrentPane(activeSid);
        const isSessionViewed=_isSessionActivelyViewed(activeSid);
        const completedSession=d.session||{session_id:activeSid};
        const completedSid=completedSession.session_id||activeSid;
        const completedMessageCount=completedSession.message_count != null
          ? completedSession.message_count
          : (
            Array.isArray(completedSession.messages)
              ? completedSession.messages.length
              : (
                (S.session&&((S.session.session_id||activeSid)===completedSid)&&S.session.message_count != null)
                  ? S.session.message_count
                  : ((Array.isArray(S.messages)&&S.messages.length)||0)
              )
          );
        if(!isSessionViewed && typeof _markSessionCompletionUnread==='function'){
          _markSessionCompletionUnread(completedSid, completedMessageCount);
        }
        if(isSessionViewed) _markSessionViewed(completedSid, completedMessageCount);
        _clearOwnerInflightState();
        if(typeof _markSessionCompletedInList==='function'){
          _markSessionCompletedInList(completedSession, activeSid);
        }
        _clearApprovalForOwner();
        _clearClarifyForOwner('terminal');
        const shouldFollowOnDone=isActiveSession&&((typeof _shouldFollowMessagesOnDomReplace==='function')
          ? _shouldFollowMessagesOnDomReplace()
          : (typeof _isMessagePaneNearBottom==='function'&&_isMessagePaneNearBottom(1200)));
        const _settledStreamId=isActiveSession?(S.activeStreamId||(d&&d.stream_id)||''):'';
        if(isActiveSession){
          S.activeStreamId=null;
        }
        let lastAsst=null;
        if(isActiveSession){
          // Capture previous session totals BEFORE overwriting S.session with the new
          // cumulative values from the done event. prevIn/prevOut are the totals as of
          // the start of this turn; curIn/curOut are the full post-turn totals — the
          // delta is the per-turn usage for #1159.
          const _prevIn=(S.session&&S.session.input_tokens)||0;
          const _prevOut=(S.session&&S.session.output_tokens)||0;
          const _prevCost=(S.session&&S.session.estimated_cost)||0;
          const _prevCacheRead=(S.session&&S.session.cache_read_tokens)||0;
          const _prevCacheWrite=(S.session&&S.session.cache_write_tokens)||0;
          // #6112: capture the pre-settle transcript so the guard after the carry-forward can
          // put it back. `_carryForwardEphemeralTurnFields` returns the NEW list whenever
          // either side is empty, so a `done` payload with no messages blanked the whole
          // visible transcript — and a payload that never received the in-flight assistant
          // turn (context compression rotating the session at the turn boundary) dropped the
          // answer the reader was watching. Neither is recoverable downstream: a blank
          // transcript stays blank, and the #373 no-reply guard is gated on `!assistantText`,
          // so no "No response received." card is pushed either. A reload restores it because
          // the server copy was never touched — which is the whole #6112 symptom.
          let _doneFinalAnswer='';
          try{ if(typeof _streamDisplay==='function') _doneFinalAnswer=_streamDisplay()||''; }catch(_){}
          const _preSettleSession=S.session;
          const _preSettleOldestIdx=(typeof _oldestIdx!=='undefined')?_oldestIdx:null;
          const _preSettleMessagesTruncated=(typeof _messagesTruncated!=='undefined')&&!!_messagesTruncated;
          const _preSettle=Array.isArray(S.messages)?S.messages:[];
          S.session=d.session;S.messages=_carryForwardEphemeralTurnFields(S.messages||[], d.session.messages||[]);if(typeof _adoptRegenerationRevision==='function')_adoptRegenerationRevision(d.session);if(typeof _messagesTruncated!=='undefined')_messagesTruncated=!!d.session._messages_truncated;
          if(window._seedSteerTombstonesFromSession) window._seedSteerTombstonesFromSession();
          if(_pendingTitleUpdates.has(completedSid)){
            applySessionTitleUpdate(completedSid, _pendingTitleUpdates.get(completedSid), {expectedCurrent:_pendingTitleExpectedCurrent.get(completedSid)});
            _pendingTitleUpdates.delete(completedSid);
            _pendingTitleExpectedCurrent.delete(completedSid);
          }
          const _doneMergeOptions=(typeof _doneResidentMergeOptions==='function')
            ? _doneResidentMergeOptions(_preSettleSession,_preSettleOldestIdx,d.session)
            : null;
          // #6112 settle guard. The options helper is optional in older isolated
          // harnesses; when absent, the adoption stub keeps its legacy contract.
          const _doneAdoption=(typeof _doneResidentMergeOptions==='function')
            ? _adoptDoneSnapshotMessages(_preSettle,S.messages,_doneFinalAnswer,_doneMergeOptions)
            : _adoptDoneSnapshotMessages(_preSettle,S.messages,_doneFinalAnswer);
          const _doneOffsetIsValid=!_doneMergeOptions||_doneMergeOptions.offsetIsValid;
          const _doneOffset=_doneMergeOptions?_doneMergeOptions.offset:d.session._messages_offset;
          S.messages=_doneAdoption.messages;
          if(_doneAdoption.mergedResidentPrefix){
            // #4720: the merged array still starts at the resident origin, not
            // the settled tail's offset. Preserve that coordinate before hydrate.
            if(typeof _oldestIdx!=='undefined')_oldestIdx=_preSettleOldestIdx==null?0:_preSettleOldestIdx;
            // Completeness belongs to the selected merged window, not to either
            // input independently. An origin-zero merge is already the full
            // transcript even when the settled input was a bounded tail; a
            // positive-origin merge still needs Load earlier / load-all.
            if(typeof _messagesTruncated!=='undefined')_messagesTruncated=_preSettleOldestIdx>0;
          }else if(typeof _oldestIdx!=='undefined'){
            _oldestIdx=!_doneAdoption.snapshotAdopted
              ? (_preSettleOldestIdx==null?0:_preSettleOldestIdx)
              : (_doneOffsetIsValid?(_doneOffset||0):0);
            if(!_doneAdoption.snapshotAdopted&&typeof _messagesTruncated!=='undefined') _messagesTruncated=_preSettleMessagesTruncated;
          }
          S.messages=_filterRecoveryControlMessages(S.messages || []);
          if(window._applySteerDeleteFilter) window._applySteerDeleteFilter();
          if(typeof _hydrateTodosFromSession==='function') _hydrateTodosFromSession(S.session);
          if(typeof clearVisibleMessageRowCache==='function') clearVisibleMessageRowCache();
          if(S.session&&S.session.session_id){
            try{localStorage.setItem('hermes-webui-session',S.session.session_id);}catch(_){}
            if(typeof _setActiveSessionUrl==='function') _setActiveSessionUrl(S.session.session_id);
          }
          const _markerOnlyAssistantError=_replaceMarkerOnlyAssistantWithStreamError(S.messages);
          // #9101: a rotation installs another session id; hide a pill painted
          // for the old one and read the new one's flag.
          if(_preSettleSession&&_preSettleSession.session_id!==d.session.session_id){if(typeof _updateYoloPill==='function')_updateYoloPill();if(typeof _fetchYoloState==='function')_fetchYoloState(d.session.session_id);}
          if(
            window._compressionUi&&window._compressionUi.automatic&&
            window._compressionUi.sessionId===activeSid&&
            d.session&&d.session.session_id
          ){
            if(window._compressionUi.phase==='running'){
              // Turn completed (done event) but the compression UI is still in
              // 'running' phase - the 'compressed' SSE event was lost or delayed.
              // Clear the stale running state instead of leaving it active,
              // which would surface a phantom "Compressing context" barrier.
              // This covers both A->B (session rotation) and A->A (no rotation)
              // since in both cases a running phase at done-time means the
              // compressed event never arrived.
              if(typeof clearCompressionUi==='function') clearCompressionUi();
              else window._compressionUi=null;
            } else {
              window._compressionUi={...window._compressionUi, sessionId:d.session.session_id};
            }
          }
          // Find the last assistant message once for both reasoning persistence and timestamp
          lastAsst=[...S.messages].reverse().find(m=>m.role==='assistant');
          // Persist reasoning trace for Worklog Thinking Cards; normal transcript
          // rendering keeps provider reasoning out of the final answer.
          if(reasoningText&&lastAsst&&!lastAsst.reasoning) lastAsst.reasoning=reasoningText;
          // Strip any inline <think> blocks still embedded in the server-side
          // content (M3 OpenAI-compat doesn't separate reasoning). Move them
          // to m.reasoning so the persisted session stays compact and the
          // thinking card has a proper source field on reload.
          if(lastAsst && typeof lastAsst.content === 'string' && lastAsst.content){
            const split=_splitThinkFromContent(lastAsst.content, lastAsst.reasoning);
            if(split.content!==lastAsst.content){
              lastAsst.content=split.content;
              if(split.reasoning) lastAsst.reasoning=split.reasoning;
            }
          }
          // Stamp _ts on the last assistant message if it has no timestamp
          if(lastAsst&&!lastAsst._ts&&!lastAsst.timestamp) lastAsst._ts=Date.now()/1000;
          if(d.usage){
            const _doneUsageFallback={...(S.lastUsage||{})};
            if(S.session){
              for(const _usageField of ['context_length','threshold_tokens','last_prompt_tokens','post_compression_context_tokens_estimate']){
                if(_doneUsageFallback[_usageField]==null&&S.session[_usageField]!=null){
                  _doneUsageFallback[_usageField]=S.session[_usageField];
                }
              }
            }
            S.lastUsage=typeof _mergeUsageForCtxIndicator==='function'
              ? _mergeUsageForCtxIndicator(d.usage,_doneUsageFallback)
              : {..._doneUsageFallback,...d.usage};
            _syncCtxIndicator(S.lastUsage);
            // #503 — compute per-turn cost delta and attach to last assistant message
            if(lastAsst){
              const prevIn=_prevIn;
              const prevOut=_prevOut;
              const prevCost=_prevCost;
              const curIn=d.usage.input_tokens||0;
              const curOut=d.usage.output_tokens||0;
              const curCost=d.usage.estimated_cost||0;
              const curCacheRead=d.usage.cache_read_tokens||0;
              const curCacheWrite=d.usage.cache_write_tokens||0;
              // Only set delta if values actually increased (skip no-op turns)
              if(curIn>prevIn||curOut>prevOut||curCacheRead>_prevCacheRead||curCacheWrite>_prevCacheWrite){
                lastAsst._turnUsage={
                  input_tokens:Math.max(0,curIn-prevIn),
                  output_tokens:Math.max(0,curOut-prevOut),
                  estimated_cost:Math.max(0,curCost-prevCost),
                  cache_read_tokens:Math.max(0,curCacheRead-_prevCacheRead),
                  cache_write_tokens:Math.max(0,curCacheWrite-_prevCacheWrite),
                  cache_hit_percent:d.usage.turn_cache_hit_percent,
                };
              }
              if(typeof d.usage.duration_seconds==='number'){
                lastAsst._turnDuration=d.usage.duration_seconds;
              }
              if(typeof d.usage.tps==='number'&&d.usage.tps>0){
                lastAsst._turnTps=d.usage.tps;
              }
              if(d.usage.gateway_routing){
                lastAsst._gatewayRouting=d.usage.gateway_routing;
                if(S.session)S.session.gateway_routing=d.usage.gateway_routing;
                if(S.session&&Array.isArray(S.session.gateway_routing_history))S.session.gateway_routing_history.push(d.usage.gateway_routing);
                else if(S.session)S.session.gateway_routing_history=[d.usage.gateway_routing];
              }
            }
          }
          _attachProjectedAnchorSceneToLastAssistant(S.messages);
          const hasMessageToolMetadata=S.messages.some(m=>{
            if(!m||m.role!=='assistant') return false;
            const hasTc=Array.isArray(m.tool_calls)&&m.tool_calls.length>0;
            const hasPartialTc=Array.isArray(m._partial_tool_calls)&&m._partial_tool_calls.length>0;
            const hasTu=Array.isArray(m.content)&&m.content.some(p=>p&&p.type==='tool_use');
            return hasTc||hasPartialTc||hasTu;
          });
          if(!hasMessageToolMetadata&&d.session.tool_calls&&d.session.tool_calls.length){
            S.toolCalls=d.session.tool_calls.map(tc=>tc);
            S.toolCalls=_mergeSettledToolCallsWithLiveMetadata(d.session.tool_calls);
          } else {
            if(hasMessageToolMetadata) S._settledLiveToolMetadata=S.toolCalls.map(tc=>({...tc,done:true}));
            S.toolCalls=hasMessageToolMetadata?[]:S.toolCalls.map(tc=>({...tc,done:true}));
          }
          if(typeof projectSessionArtifactsForOwner==='function') projectSessionArtifactsForOwner(completedSid);
          if(uploaded.length){
            const lastUser=[...S.messages].reverse().find(m=>m.role==='user');
            if(lastUser)lastUser.attachments=uploaded;
          }
          if(_latestGoalStatus&&_latestGoalStatus.message){
            S.messages.push({
              role:'assistant',
              content:String(_latestGoalStatus.message),
              _ts:Date.now()/1000,
              _goalStatus:true,
              _transient:true,
            });
          }
          // Keep the rendered live Worklog in place until the settled transcript swaps
          // it for the settled anchor scene. Removing it first exposes an empty
          // transcript frame on large sessions.
          clearLiveToolCards({preserveDom:true});
          S.busy=false;
          // The done handler clears S.busy/activeStreamId directly, bypassing
          // setBusy(false). Without updateSendBtn() the composer button stays
          // stuck on the Stop/busy icon after the turn completes. Revert it to
          // the idle Send action (and the idle placeholder) here — pure UI, no
          // scroll writes, so it does not reintroduce the done jump-back.
          if(typeof updateSendBtn==='function') updateSendBtn();
          if(typeof setComposerStatus==='function') setComposerStatus('');
          // No-reply guard (#373): if agent returned nothing, show inline error
          if(!S.messages.some(m=>m.role==='assistant'&&String(m.content||'').trim())&&!assistantText){removeThinking();S.messages.push({role:'assistant',content:'**No response received.** Check your API key and model selection.'});}
          if(_markerOnlyAssistantError&&typeof showToast==='function') showToast('No response received after context compression. Please retry.',5000,'error');
          if(isSessionViewed) _markSessionViewed(completedSid, completedMessageCount);
          // Cooldown: prevent refreshActiveSessionIfExternallyUpdated from
          // force-reloading immediately after "done" — the event already
          // delivered the final messages and tool calls.
          if(typeof window!=='undefined') window._streamJustFinished=true;
          setTimeout(()=>{ if(typeof window!=='undefined') window._streamJustFinished=false; }, 5000);
          // Keep the render window bounded (issue #8989): expanding to the
          // full session on done makes every later render/sync run over the
          // whole transcript (scrollHeight jumps to 100k+ px). The current
          // turn's Activity is at the tail, so it stays visible in the
          // bounded window; older messages load via the "Load earlier"
          // button only when the user scrolls up.
          // #4650 review: the agent turn that just completed may have changed
          // server-side reasoning config (e.g. a `/reasoning <level>` slash
          // command writes agent.reasoning_effort) WITHOUT changing the model/
          // provider cache key. Invalidate the reasoning-chip cache once at the
          // turn boundary so the following syncTopbar() refetches the authoritative
          // effort exactly once (not per-token — the storm short-circuit is intact).
          if(typeof _lastReasoningFetchKey!=='undefined') _lastReasoningFetchKey=null;
          // Arm one-shot keep-open so the JUST-settled worklog stays open on the
          // settle render (height-stable swap, no shrink jump). Disarm, then run a
          // scroll-PRESERVING collapse pass for BOTH pin states so the worklog
          // returns to its copied live/user disclosure state (a pinned follower's
          // scrollToBottom() only settles scroll, it does NOT re-render, so without
          // this pass the forced-open DOM would persist for them). This unarmed
          // render also populates the cache with the correctly-collapsed DOM, and
          // the same-frame JS restore absorbs the collapse so there is no jump.
          // (#5260 gate-cert: keep-open must be transient + uncached for everyone.)
          // #6385: capture the scroll snapshot from the LIVE DOM before arming
          // keep-open, so the collapse render below anchors to the content the
          // reader was actually viewing — not to a stale intermediate state where
          // the worklog was temporarily expanded.
          //
          // #done-jump: we now capture the snapshot AFTER the in-place collapse
          // so the scroll position is relative to the post-collapse DOM. This
          // eliminates the 575px upward jump when the worklog collapses on done.
          if(typeof _armKeepSettledWorklogOpen==='function') _armKeepSettledWorklogOpen(_settledStreamId);
          // P1 fix: Capture the live snapshot BEFORE the first settled render,
          // not after the collapse. On desktop, native scroll anchoring is disabled,
          // collapsing a tall worklog above an unpinned reader moves their answer
          // before the snapshot is taken. Capturing before the first render retains
          // the position the reader was viewing.
          // Promote only steers with drain confirmation or a matching saved
          // transcript row at settlement. `done` alone never promotes every
          // pending entry: explicit leftovers stay editable and deletable.
          // The settled option covers Gateway steers consumed without a drain event.
          if(typeof _reappendSteerIndicator==='function'){ try{ _reappendSteerIndicator({settled:true}); }catch(_){} }
          // Drop only entries already promoted by the drain path. Still-pending
          // entries must stay in the pending list rather than being discarded.
          if(typeof _steerPendingList==='function'&&Array.isArray(window._steerPending)){
            window._steerPending=_steerPendingList().filter(s=>!s.permanent);
            if(typeof _renderPendingSteerArea==='function'){ try{ _renderPendingSteerArea(); }catch(_){} }
          }
          // _doneLiveScrollSnapshot was captured BEFORE the inline-box
          // removal above (retained through this settled render).
          syncTopbar();renderMessages({preserveScroll:true});
          if(typeof _disarmKeepSettledWorklogOpen==='function') _disarmKeepSettledWorklogOpen();
          const _collapsedInPlace=typeof _collapseJustSettledWorklogInPlace==='function'
            && _collapseJustSettledWorklogInPlace(_settledStreamId);
          // #7676: in-place finalize; rebuild is fallback.
          const _settledInPlace=_collapsedInPlace||(typeof _finalizeJustSettledTransparentScene==='function'&&_finalizeJustSettledTransparentScene(_settledStreamId));
          // Use the snapshot captured BEFORE the first settled render (retained through collapse).
          if(!_settledInPlace&&typeof _renderMessagesWithScrollSnapshot==='function'){
            _renderMessagesWithScrollSnapshot({_prescrollSnapshot:_doneLiveScrollSnapshot});
          }else if(!_settledInPlace){
            renderMessages({preserveScroll:true});
          }else if(_doneLiveScrollSnapshot&&typeof _restoreMessageScrollSnapshotSameFrame==='function'){
            _restoreMessageScrollSnapshotSameFrame(_doneLiveScrollSnapshot);
          }
          if(typeof _restoreMessageRenderWindowAfterSettledRender==='function') _restoreMessageRenderWindowAfterSettledRender();
          if(typeof window!=='undefined'&&typeof window._renderProcessingLog==='function') window._renderProcessingLog();
          // Pinned means pinned: snap to the tail (maxTop), synchronously.
          // No gap/fraction math — the render window just expanded, so any
          // pre-expand pixel position maps to the wrong place. The only
          // thing that breaks the pin is a manual scroll (snapshot.pinned
          // is false then), and an unpinned reader keeps their position.
          if((_doneLiveScrollSnapshot&&_doneLiveScrollSnapshot.pinned)||shouldFollowOnDone) _snapToTailIfPinned(_doneLiveScrollSnapshot);
          if(typeof noteWorkspaceMutationsFromToolCalls==='function') noteWorkspaceMutationsFromToolCalls(S.toolCalls);
          loadDir('.', { preservePreview: true });
          // TTS auto-read: speak the last assistant response if enabled (#499)
          if(typeof autoReadLastAssistant==='function') setTimeout(()=>autoReadLastAssistant(), 300);
        }
        if(!lastAsst&&d.session&&Array.isArray(d.session.messages)){
          lastAsst=[...d.session.messages].reverse().find(m=>m&&m.role==='assistant')||null;
        }
        if(isActiveSession&&_pendingGoalContinuation&&typeof queueSessionMessage==='function'){
          const _goalNext=_pendingGoalContinuation;
          _pendingGoalContinuation=null;
          queueSessionMessage(_goalNext.sid,{
            text:_goalNext.text,
            files:[],
            model:_goalNext.model,
            model_provider:_goalNext.model_provider,
            profile:_goalNext.profile,
            // #7855: the admission token survives into the queue entry.
            goal_continuation_id:_goalNext.goal_continuation_id||'',
          });
          if(typeof updateQueueBadge==='function')updateQueueBadge(_goalNext.sid);
        }
        if(isActiveSession) _queueDrainSid=activeSid;
        renderSessionList();
        _setActivePaneIdleIfOwner();
        _dispatchExtensionTurnLifecycle('turn:complete',activeSid,streamId,{
          status:d.status||'completed',
          endedAt:Date.now()/1000,
        });
        playNotificationSound();
        // #4416: notify if the tab was hidden at ANY point during this stream
        // (not just at done-receive time, which a throttled background-tab SSE
        // delivers late — after the user returns and document.hidden is false).
        // If the user watched the whole stream, _wasEverHidden stays false and
        // the notification is suppressed (matches Slack/Discord/Gmail/Claude).
        const _wasEverBackgrounded=_shouldForceCompletionNotification(activeSid, streamId);
        const _completionPreview=_completionNotificationPreviewText(lastAsst,{
          sessionId:completedSid,
          liveDisplayText:typeof _streamDisplay==='function'?_streamDisplay():assistantText,
        });
        sendBrowserNotification('Response complete',_completionPreview||'Task finished',{forceHidden:_wasEverBackgrounded,sid:activeSid});
      };
      if(_shouldUseLiveProseFade()&&assistantBody){
        _cancelAnimationFramePendingStreamRender();
        _drainStreamFadeBeforeDone(_finishDone);
        return;
      }
      _finishDone();
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('stream_end',async e=>{
      if(_streamFinalized){
        _closeSource(source);
        return;
      }
      _clearStreamEndRecovery();
      _stopProcessingPromptHeartbeat();
      if(_bailOutOfTerminalEventsFromStaleStream(source)) return;
      try{
        const d=JSON.parse(e.data||'{}');
        if((d.session_id||activeSid)!==activeSid) return;
      }catch(_){}
      if(S.activeStreamId===streamId && _liveStreamEndScenePresent()){
        _scheduleStreamEndRecovery(source);
        return;
      }
      // Some replay/journal paths can deliver stream_end without a preceding
      // done event. In that case closing the EventSource is not enough: the
      // live DOM/inflight state remains projected and can duplicate Thinking or
      // assistant content until a later session switch. Settle from the persisted
      // session before closing so the pane converges on canonical state.
      const status=await _restoreSettledSession(source,{status:true});
      if(status==='restored'){
        return;
      }
      if(status==='active'&&S.activeStreamId===streamId){
        _scheduleStreamEndRecovery(source,200);
        return;
      }
      _finalizeStreamEndFallback(source);
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('pending_steer_leftover',e=>{
      // Terminal leftover: restore as editable pending input on completion,
      // cancellation, or error. Never auto-queue or auto-resend it.
      try{
        const d=JSON.parse(e.data||'{}');
        const sid=d.session_id||activeSid;
        const txt=String(d.text||'').trim();
        const _steerId=d.steer_id?String(d.steer_id):null;
        if(!txt||sid!==activeSid) return;
        _applyToAnchor('pending_steer_leftover',d,e);
        try{
          // Restore as a non-fresh send: a deleted steer (tombstone) must
          // not resurrect on Stop — fromAcceptance keeps the tombstone check.
          // Pass the payload's own session/stream so the entry lands in the
          // originating chat, not the visible one.
          if(typeof _showSteerIndicator==='function') _showSteerIndicator(txt,{fromAcceptance:true,sessionId:sid,streamId:streamId,leftover:true,steerId:_steerId});
        }catch(_){}
        if(typeof _steerReconcileLeftover==='function') _steerReconcileLeftover(sid,txt);
      }catch(_){}
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('steer_delivered',e=>{
      // A steer was activated after the agent appended its standalone row.
      // Emit the visual boundary so it leaves the pending list and its response
      // can appear immediately after it (Joe's rule). Acceptance uses a separate
      // phase and returns above without promotion.
      try{
        const d=JSON.parse(e.data||'{}');
        const sid=d.session_id||activeSid;
        const txt=String(d.text||'').trim();
        const _steerId=d.steer_id?String(d.steer_id):null;
        if(!txt||sid!==activeSid) return;
        const _scrollOwner={
          sessionId:sid,
          loadGeneration:typeof _loadSessionGeneration==='number'?_loadSessionGeneration:null
        };
        if(!_scrollContentOwnerIsCurrent(_scrollOwner)) return;
        if(typeof _steerIsDeleted==='function'&&_steerIsDeleted(sid,txt,_steerId)) return;
        const _phase=d.phase||'drain';
        if(_phase==='acceptance'){
          // Acceptance is a pending-queue acknowledgement, not handling. Keep
          // the steer in the composer and return without stream promotion;
          // the agent's post-append activation callback emits phase='drain'.
          try{
            if(typeof _showSteerIndicator==='function') _showSteerIndicator(txt,{fromAcceptance:true,sessionId:sid,streamId:streamId,steerId:_steerId});
            if(typeof _markSteerDelivered==='function') _markSteerDelivered(txt,sid,_steerId);
          }catch(_){}
          return;
        }
        // phase==='drain' is the post-append activation signal. The absent-phase
        // fallback is retained only for legacy activation events.
        // Joe steer bug #3 (2026-12-21): a reader pinned to the tail must NOT lose
        // the tail when a steer lands mid-stream. The promo rebuild inserts the
        // steer row ABOVE the live turn and restoreScroll preserves the reader's
        // ABSOLUTE scrollTop, stranding them Δpx above the recovered tail (the
        // chase then creeps). Capture near-bottom/pinned state BEFORE the rebuild;
        // re-pin to the tail AFTER it (below).
        const _canFollowMessageTail=()=>{
          if(typeof window._autoScrollFollow!=='undefined'&&window._autoScrollFollow===false)return false;
          if(typeof _isMessageReaderUnpinned==='function'){
            if(_isMessageReaderUnpinned())return false;
          }else if(typeof _messageUserUnpinned!=='undefined'&&_messageUserUnpinned)return false;
          if(typeof _scrollPinned!=='undefined'&&!_scrollPinned)return false;
          return true;
        };
        const _nearBottomNow=()=>{
          const el=document.getElementById('messages');
          return !!el&&_canFollowMessageTail()&&(el.scrollHeight-el.scrollTop-el.clientHeight)<=250;
        };
        // A steer is a segment boundary too. Flush a token that is still waiting
        // for its deferred render before resetting segmentStart; otherwise the
        // reset cancels that render and the pre-steer paragraph disappears from
        // both the live DOM and the anchor registry.
        const _pendingSteerDisplayText=segmentStart===0
          ? (_parseStreamState().displayText||'')
          : _stripXmlToolCalls(assistantText.slice(segmentStart));
        if((assistantRow&&assistantBody)||String(_pendingSteerDisplayText||'').trim()){
          if(typeof ensureAssistantRow==='function') ensureAssistantRow(true);
          if(typeof _flushPendingSegmentRender==='function') _flushPendingSegmentRender({force:true});
        }
        _applyToAnchor('steer_delivered',d,e);
        if(!Array.isArray(S.messages)) S.messages=[];
        // Dedupe: a steer already rendered as a user row (e.g. a mid-turn reload
        // pulled the persisted row into the window) must not be pushed twice.
        const alreadyRendered=(typeof _steerIsRendered==='function')&&_steerIsRendered({text:txt},_steerId);
        const _hadPendingEntry=(window._steerPending||[]).some(s=>s&&!s.permanent&&(!s.sessionId||s.sessionId===sid)&&(
          _steerId?String(s.id)===_steerId:String(s.text||'').trim().toLowerCase()===txt.toLowerCase()
        ));
        let _steerRowAppended=false;
        if(!alreadyRendered){
          // Push the steer as a committed user row. display_kind='steer' makes
          // _isSteerRow() attach the yellow "Steer" marker; the text head match
          // flips _steerIsRendered() so _reappendSteerIndicator() promotes it out
          // of the pending composer area.
          S.messages.push({role:'user',content:txt,display_kind:'steer',_ts:Date.now()/1000,...(_steerId?{steer_id:_steerId}:{})});
          _steerRowAppended=true;
        }
        // Joe steer bug #2 (2026-12-21): the steer's box must land at the CURRENT
        // END of the live stream — inside the live turn's block sequence — so the
        // agent's response to the steer follows it and text produced BEFORE the
        // steer stays before it. Pushing the row into S.messages alone renders it
        // before the whole live turn node (the live turn is appended after all
        // persisted rows), which inverted the sequence: steer box first, then all
        // the pre-steer text. The S.messages copy stays hidden while the live turn
        // owns the stream (ui.js isPending guard); on settle the persisted row
        // takes over at its server-side position.
        let _steerInlineKey='';
        try{
          const _lt=document.getElementById('liveAssistantTurn');
          const _blocks=_lt?_lt.querySelector('.assistant-turn-blocks'):null;
          _steerInlineKey='';
          if(_blocks){
            const _normalized=txt.slice(0,60).toLowerCase().replace(/[^a-z0-9]/g,'').slice(0,30);
            const _key=((typeof S!=='undefined'&&S.activeStreamId)||'')+'|'+( _steerId ? 'id:'+String(_steerId).replace(/[^a-z0-9]/gi,'') : _normalized);
            _steerInlineKey=_key;
            if(_key&&!_blocks.querySelector('[data-steer-inline="'+_key+'"]')){
              // Record the box's position as the count of .assistant-segment
              // blocks present at promotion — segments are the stable unit
              // across rebuilds (raw children count shifts as segments
              // re-split, which pushed the box down). Restore after the
              // Nth segment, never at the bottom. Also record the
              // assistantText length at promotion (#9520): if no segment
              // had rendered yet (segCount 0), the restore places the box
              // by the text boundary instead of below all later text.
              if(!window._steerInlineBoxes) window._steerInlineBoxes={};
              let _steerOrderIndex=null;
              try{
                const _scene=typeof _projectLiveAnchorActivityScene==='function'?_projectLiveAnchorActivityScene():null;
                const _orders=(_scene&&Array.isArray(_scene.activity_rows))?_scene.activity_rows.map(r=>Number(r.order_index)).filter(Number.isFinite):[];
                if(_orders.length) _steerOrderIndex=Math.max(..._orders);
              }catch(_){}
              window._steerInlineBoxes[_key]={text:txt,segCount:_blocks.querySelectorAll('.assistant-segment').length,textLen:(typeof assistantText==='string'?assistantText.length:0),streamId:(typeof S!=='undefined'&&S.activeStreamId)||null,orderIndex:_steerOrderIndex,steerId:_steerId||null};
              // Render exactly like a normal user prompt row (msg-row +
              // msg-body + the small yellow Steer badge) — not a distinct
              // bordered box (Joe: steers must show in the stream the same
              // as a prompt).
              const _box=document.createElement('div');
              _box.className='msg-row steer-inline-box';
              _box.dataset.role='user';
              _box.dataset.steerInline=_key;
              if(_steerId)_box.dataset.steerId=_steerId;
              if(_steerOrderIndex!==null) _box.setAttribute('data-steer-order-index',String(_steerOrderIndex));
              const _badge=document.createElement('span');
              _badge.className='steer-row-badge';
              _badge.title='Delivered as an interruption (steer)';
              _badge.textContent='Steer';
              const _body=document.createElement('div');
              _body.className='msg-body';
              _body.textContent=txt;
              _box.appendChild(_badge);
              _box.appendChild(_body);
              if(typeof appendScrollContent==='function'){
                appendScrollContent(_blocks,_box,{follow:_nearBottomNow(),owner:_scrollOwner});
              }
              // Issue #9520: the steer is a display boundary. Reset at the
              // current assistantText length, then eagerly create the fresh
              // segment after the box. The next response token fills that
              // segment instead of waiting for a later render/rebuild to do it.
              if(typeof _resetAssistantSegment==='function'){ try{ _resetAssistantSegment(); }catch(_){} }
              if(typeof ensureAssistantRow==='function'){ try{ ensureAssistantRow(true); }catch(_){} }
              const _freshSegmentSeq=assistantRow&&assistantRow.getAttribute('data-live-segment-seq');
              if(_freshSegmentSeq) _box.dataset.steerSegmentSeq=_freshSegmentSeq;
            }
          }
        }catch(_){}
        // Flag this steer as drain-promoted so _reappendSteerIndicator()
        // removes it from the pending box now (and only now — persisted-row
        // matches alone must not yank pending steers out).
        try{
          if(!window._steerDrainPromoted) window._steerDrainPromoted=new Set();
          // Scope by session (AGENTS.md: caches scoped by complete identity)
          // so a drain in one chat cannot mark another chat's matching steer.
          const _drainSid=(typeof activeSid!=='undefined'&&activeSid?activeSid:'');
          if(_steerId){
            if(!window._steerDrainPromotedIds) window._steerDrainPromotedIds=new Set();
            window._steerDrainPromotedIds.add(_drainSid+'|'+_steerId);
          }
          window._steerDrainPromoted.add(_drainSid+'|'+String(txt||'').trim().toLowerCase());
        }catch(_){}
        if(typeof _reappendSteerIndicator==='function') _reappendSteerIndicator();
        else if(typeof renderMessages==='function'){ try{ renderMessages({preserveScroll:true}); }catch(_e){} }
        // A reload/other-tab delivery may have no matching local pending entry.
        // If no inline box owns the new row, explicitly paint it; promotion-only
        // render scheduling would otherwise leave this page with an invisible row.
        if(_steerRowAppended&&!_steerInlineKey&&!_hadPendingEntry&&typeof renderMessages==='function'){
          try{ renderMessages({preserveScroll:true}); }catch(_e){}
        }
        // Promoted: the pending badge disappears (above) and the steer is
        // now being acted on — show "Processing Steer N" once per second
        // for ten seconds in the main stream, AFTER the final form
        // (one steer at a time).
        _steerProcessingCount++;
        if(typeof _startSteerProcessing==='function') _startSteerProcessing(_steerProcessingCount, _steerInlineKey||'');
        // Joe steer bug #3: keep a pinned reader glued to the live tail through the
        // promo rebuild. _reappendSteerIndicator schedules renderMessages on the
        // next rAF; a nested second rAF runs AFTER that rebuild. The promo rebuild
        // transiently COLLAPSES scrollHeight (and the composer grows as the pending
        // row is added, shrinking clientHeight), so the tail is a moving target and
        // the running chase converges short and strands the reader. Fix: cancel the
        // converged chase, re-pin (pin:true), glide to the real bottom, then let
        // _scheduleBottomRecheck retry every 400ms until the reader is genuinely at
        // the REAL bottom — it re-reads the recovered scrollHeight each retry and
        // carries downward momentum, so the catch-up completes instead of freezing.
        if(_nearBottomNow()){
          requestAnimationFrame(()=>requestAnimationFrame(()=>{
            try{
              const _el=document.getElementById('messages');
              const _streaming=(typeof S!=='undefined'&&S&&(S.activeStreamId||S.busy));
              const _ownsPane=typeof S!=='undefined'&&S&&S.session&&S.session.session_id===activeSid&&S.activeStreamId===streamId;
              const _sourceOpen=!source||typeof source.readyState!=='number'||source.readyState===1;
              if(!_el||!_streaming||!_ownsPane||!_sourceOpen||!_canFollowMessageTail()||!_scrollContentOwnerIsCurrent(_scrollOwner)) return;
              if(_el.scrollHeight-_el.scrollTop-_el.clientHeight>250) return;
              // Cancel any converged-but-short chase + re-pin + glide to the real
              // bottom; _smoothFollowRAF becomes 0 so the recheck is allowed to glide.
              if(typeof _moveMessages==='function'){
                _moveMessages(_el.scrollHeight-_el.clientHeight,{asBottom:true,chase:true,pin:false,owner:_scrollOwner});
              }
              if(typeof _scheduleBottomRecheck==='function') _scheduleBottomRecheck(_el);
            }catch(_){}
          }));
        }
      }catch(_){}
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('compressing',e=>{
      // Context auto-compression is starting. Surface the same calm running
      // compression card as manual /compress while the summarizer LLM call runs.
      if(!S.session||S.session.session_id!==activeSid) return;
      let d={};
      try{ d=JSON.parse(e.data||'{}')||{}; }catch(_){ d={}; }
      if(d.session_id&&d.session_id!==activeSid) return;
      _applyToAnchor('compressing',d,e);
      const state={
        sessionId:activeSid,
        phase:'running',
        automatic:true,
        message:'Compressing context',
        startedAt:Date.now()/1000,
      };
      if(typeof appendLiveCompressionCard==='function'&&appendLiveCompressionCard(state)){
        // Keep automatic compression inside the active Worklog. Calling
        // renderMessages() here rebuilds from the still-empty persisted
        // transcript during active streams and can erase already replayed tools.
        if(typeof clearCompressionUi==='function') clearCompressionUi();
        else window._compressionUi=null;
        snapshotLiveTurn();
        return;
      }
      if(typeof setCompressionUi==='function'){
        setCompressionUi(state);
      }
      snapshotLiveTurn();
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('compressed',e=>{
      // Context was auto-compressed during this turn. Keep the live timeline
      // honest by transitioning the running divider into a completed divider;
      // final settlement removes live-only compression rows from the Worklog.
      if(!S.session) return;
      const currentSid=S.session.session_id;
      let d={};
      try{ d=JSON.parse(e.data||'{}')||{}; }catch(_){ d={}; }
      const eventSid=d.old_session_id||d.session_id||activeSid;
      const continuationSid=d.new_session_id||d.continuation_session_id||'';
      const eventMatchesCurrent=!!(currentSid&&(eventSid===currentSid||d.new_session_id===currentSid||d.continuation_session_id===currentSid));
      if(!eventMatchesCurrent) return;
      _applyToAnchor('compressed',d,e);
      const displaySid=currentSid;
      if(d.usage&&typeof _syncCtxIndicator==='function'){
        S.lastUsage=typeof _mergeUsageForCtxIndicator==='function'
          ? _mergeUsageForCtxIndicator(d.usage,S.lastUsage||{})
          : {...(S.lastUsage||{}),...d.usage};
        _syncCtxIndicator(S.lastUsage);
      }
      if(typeof appendLiveCompressionCard==='function'){
        appendLiveCompressionCard({
          sessionId:displaySid,
          phase:'done',
          automatic:true,
          message:'Context auto-compressed',
          continuationSessionId:continuationSid,
        });
      }
      if(typeof clearCompressionUi==='function') clearCompressionUi();
      else window._compressionUi=null;
      if(typeof _setCompressionSessionLock==='function') _setCompressionSessionLock(null);
      if(!S.busy&&typeof renderMessages==='function') renderMessages();
    });

    source.addEventListener('metering',e=>{
      try{
        const d=JSON.parse(e.data||'{}');
        if((d.session_id||activeSid)!==activeSid) return;
        if(d.usage&&typeof _syncCtxIndicator==='function'){
          if(S.session&&S.session.session_id===activeSid){
            S.lastUsage=typeof _mergeUsageForCtxIndicator==='function'
              ? _mergeUsageForCtxIndicator(d.usage,S.lastUsage||{})
              : {...(S.lastUsage||{}),...d.usage};
            _syncCtxIndicator(S.lastUsage);
          }
        }
        if(d.estimated===true||d.tps_available!==true||typeof d.tps!=='number'||d.tps<=0){
          if(typeof _setLiveAssistantTps==='function') _setLiveAssistantTps(null);
          return;
        }
        if(typeof _setLiveAssistantTps==='function') _setLiveAssistantTps(d.tps);
      }catch(_){}
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('apperror',e=>{
      if(_bailOutOfTerminalEventsFromStaleStream(source)) return;
      _clearStreamEndRecovery();
      if(typeof _steerSettleTerminal==='function') _steerSettleTerminal(activeSid);
      _terminalStateReached=true;
      if(_persistTimer){clearTimeout(_persistTimer);_persistTimer=null;}
      _cancelThrottledSnapshotTimer();
      _clearAnchorProseIncrementalNode();
      _streamFinalized=true;
      _cancelAnimationFramePendingStreamRender();
      _streamFadeCleanupReduceMotionListener();
      _smdEndParser();
      if(typeof finalizeThinkingCard==='function') finalizeThinkingCard();
      // Application-level error sent explicitly by the server (rate limit, crash, etc.)
      // This is distinct from the SSE network 'error' event below.
      try{if(source&&source.readyState!==2)source.close();}catch(_){ }
      _clearOwnerInflightState();
      _clearStreamHidden(activeSid, streamId);  // #4416: terminal path, drop hidden tracker
      _clearStreamNotificationBackground(activeSid, streamId);
      _clearApprovalForOwner();
      _clearClarifyForOwner('terminal');
      let d={};
      try{ d=JSON.parse(e.data||'{}')||{}; }catch(_){ d={}; }
      const _extensionErrorType=(d.type==='cancelled'||d.type==='interrupted')?'turn:cancel':'turn:error';
      const currentSid=S.session&&S.session.session_id;
      const eventSid=d.old_session_id||d.session_id||'';
      const continuationSid=(d.session&&d.session.session_id)||d.new_session_id||d.continuation_session_id||'';
      const eventMatchesCurrent=!!(currentSid&&(eventSid===currentSid||continuationSid===currentSid));
      if(eventMatchesCurrent){
        _flushReasoningToAnchor();
        _applyToAnchor('apperror',{
          type:d.type||'error',
          status:d.status||d.type||'error',
          message:d.message||'',
          hint:d.hint||'',
          details:d.details||'',
          session_id:d.session_id||eventSid||activeSid,
          old_session_id:d.old_session_id||null,
          new_session_id:d.new_session_id||d.continuation_session_id||null,
        },e);
      }
      if(S.session&&eventMatchesCurrent){
        S.activeStreamId=null;
        _scheduleAnchorRegistryCleanup();
        clearLiveToolCards();if(!assistantText)removeThinking();
        let isRecoveryControlMessage=false;
        let _anchorRetryTarget=null;
        let _anchorRetryIndex=-1;
        try{
          const isRateLimit=d.type==='rate_limit';
          const isQuotaExhausted=d.type==='quota_exhausted';
          const isAuthMismatch=d.type==='auth_mismatch';
          const isGatewayAuthError=d.type==='gateway_auth_error';
          const isModelNotFound=d.type==='model_not_found';
          const isCancelled=d.type==='cancelled';
          const isInterrupted=d.type==='interrupted';
          const isCompressionExhausted=d.type==='compression_exhausted';
          const isToolLimitReached=d.type==='tool_limit_reached';
          isRecoveryControlMessage=isInterrupted && (d.recovery_control===true || _streamRecoveryControlMessageText(d.message));
          const isNoResponse=d.type==='no_response'||d.type==='silent_failure';
          const label=isCancelled?'Task cancelled':isInterrupted?'Response interrupted':isCompressionExhausted?'Context compression exhausted':isToolLimitReached?'Tool iteration limit reached':isQuotaExhausted?'Out of credits':isRateLimit?'Rate limit reached':isGatewayAuthError?(typeof t==='function'?t('gateway_auth_label'):'Gateway authentication failed'):isAuthMismatch?(typeof t==='function'?t('provider_mismatch_label'):'Provider mismatch'):isModelNotFound?(typeof t==='function'?t('model_not_found_label'):'Model not found'):isNoResponse?'No response from provider':'Error';
          const hint=d.hint?`\n\n*${d.hint}*`:'';
          const details=d.details?String(d.details).replace(/```/g,'`\u200b``'):'';
          const detailsLabel=isCancelled?'Cancellation details':isInterrupted?'Interruption details':isToolLimitReached?'Terminal state details':undefined;
          window._compressionUi=null;
          if(typeof clearCompressionUi==='function') clearCompressionUi();
          if(isRecoveryControlMessage){
            if(typeof showToast==='function') showToast('Stream recovery signal received. Restoring transcript...',3500,'error');
          } else if(d.session&&typeof d.session==='object'){
            S.session=d.session;
            // #9101: a compression rotation installs the continuation (an
            // existing session): drop the old id's YOLO view, read the new one.
            if(d.session.session_id&&d.session.session_id!==currentSid&&typeof _applyYoloState==='function'){_applyYoloState(d.session.session_id,false,{reset:true});_fetchYoloState(d.session.session_id);}
            const _nextMsgs3018=(d.session.messages||[]).filter(m=>m&&m.role);
            if(typeof _adoptRegenerationRevision==='function')_adoptRegenerationRevision(d.session);
            // Same persist-before-offset trap as settle/cancel: refresh paging
            // before attaching the projected scene (#7628).
            if(typeof _messagesTruncated!=='undefined') _messagesTruncated=!!d.session._messages_truncated;
            if(typeof _oldestIdx!=='undefined') _oldestIdx=d.session._messages_offset||0;
            _attachProjectedAnchorSceneToLastAssistant(_nextMsgs3018);
            S.messages=_carryForwardEphemeralTurnFields(S.messages||[], _nextMsgs3018);
            if(S.session&&S.session.session_id){
              try{localStorage.setItem('hermes-webui-session',S.session.session_id);}catch(_){}
              if(typeof _setActiveSessionUrl==='function') _setActiveSessionUrl(S.session.session_id);
            }
          } else {
            const recovery=(d.compression_recovery&&typeof d.compression_recovery==='object')?d.compression_recovery:null;
            S.messages.push({role:'assistant',content:`**${label}:** ${d.message}${hint}`,provider_details:details,provider_details_label:detailsLabel,_compressionRecovery:recovery||undefined});
            _attachProjectedAnchorSceneToLastAssistant(S.messages);
          }
          if(!isRecoveryControlMessage){
            _anchorRetryTarget=[...S.messages].reverse().find(m=>m&&m.role==='assistant')||null;
            _anchorRetryIndex=_anchorRetryTarget?S.messages.indexOf(_anchorRetryTarget):-1;
          }
        }catch(_){
          S.messages.push({role:'assistant',content:'**Error:** An error occurred. Check server logs.'});
          _attachProjectedAnchorSceneToLastAssistant(S.messages);
        }
        if(_anchorRetryTarget&&_anchorRetryIndex>=0){
          const _retryTarget=_anchorRetryTarget;
          const _retryIndex=_anchorRetryIndex;
          const _retryStreamId=streamId;
          const _retryRegistry=_anchorRegistry;
          const _retryOwnerKey=_settledAnchorRetryOwnerKey(S.messages,_retryIndex,_retryStreamId);
          // Retry only for the exact terminal assistant and registry generation.
          // A refresh replacement must prove the same full turn and tool owner.
          setTimeout(()=>{
            _retrySettledAnchorScene(_retryTarget,_retryIndex,_retryStreamId,_retryRegistry,_retryOwnerKey);
          },0);
        }
        if(isRecoveryControlMessage){
          (async()=>{
            if(await _restoreSettledSession(source, {preserveVisibleOnShorterTerminalSnapshot:true})) return;
            if(S.session&&S.session.session_id===activeSid){
              S.messages=_filterRecoveryControlMessages(S.messages||[]);
              _markSessionViewed(activeSid, S.messages.length);
              renderMessages({preserveScroll:true});
            }
          })();
        } else {
          _markSessionViewed((S.session&&S.session.session_id)||activeSid, S.messages.length);
          renderMessages({preserveScroll:true});
        }
      }else if(typeof trackBackgroundError==='function'){
        const _errTitle=(typeof _allSessions!=='undefined'&&_allSessions.find(s=>s.session_id===activeSid)||{}).title||null;
        trackBackgroundError(activeSid,_errTitle,d.message||'Error');
      }
      _setActivePaneIdleIfOwner();
      renderSessionList(); // clear streaming indicator immediately on apperror
      _dispatchExtensionTurnLifecycle(_extensionErrorType,activeSid,streamId,{
        status:d.status||d.type||(_extensionErrorType==='turn:cancel'?'cancelled':'error'),
        endedAt:Date.now()/1000,
      });
    });

    source.addEventListener('memory_status',e=>{
      // #8517: memory is on for the agent now serving this stream's session.
      try{
        const _memoryStatus=JSON.parse(e.data);
        if(_memoryStatus&&_memoryStatus.state==='ok'&&typeof noteSessionMemoryStatus==='function') noteSessionMemoryStatus(_memoryStatus.session_id,{state:'ok'});
      }catch(_){}
    });

    source.addEventListener('warning',e=>{
      // Non-fatal warning from server (e.g. fallback activated, retrying)
      // #8517: memory is off for the agent serving this stream's session. It updates
      // the session on screen only (its quiet notice, never a composer status).
      try{
        const _memoryOff=JSON.parse(e.data);
        if(_memoryOff&&_memoryOff.type==='memory_off'){
          if(typeof noteSessionMemoryStatus==='function') noteSessionMemoryStatus(_memoryOff.session_id,{state:'off',reason:String(_memoryOff.reason||''),scope:String(_memoryOff.scope||'')});
          return;
        }
      }catch(_){}
      if(!S.session||S.session.session_id!==activeSid) return;
      try{
        const d=JSON.parse(e.data);
        if(d.type==='approval_gateway_unsupported'){
          if(typeof showToast==='function') showToast(typeof t==='function'?t('approval_gateway_unsupported_label'):'Approvals not supported',4000,'warning');
          return;
        }
        if(d.type==='approval_gateway_offline'){
          if(typeof showToast==='function') showToast(d.message||'Gateway offline',4000,'warning');
          return;
        }
        // Show as a small inline notice, not a full error
        setComposerStatus(`${d.message||'Warning'}`,d.type==='fallback'?4000:undefined);
      }catch(_){}
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('error',async e=>{
      if(_bailOutOfTerminalEventsFromStaleStream(source) && !_streamFinalized){
        return;
      }
      _stopProcessingPromptHeartbeat();
      _stopSteerProcessing();
      if(_terminalStateReached || _streamFinalized){
        _closeSource(source);
        return;
      }
      // #3885: if a stream_end recovery is in flight, don't start a competing
      // reconnect — recovery polls server state and owns the terminal decision
      // (else its exhaustion could mute a freshly reconnected stream). Opus stage-LK.
      if(_pendingStreamEndRecovery){
        _closeSource(source);
        return;
      }
      if(typeof recordClientSSEError==='function') recordClientSSEError('chat-response',{ready_state:source?source.readyState:null,session_id:activeSid,stream_id:streamId,reason:'chat EventSource.onerror'});
      try{if(source&&source.readyState!==2)source.close();}catch(_){ }
      if(_deferStreamErrorIfOffline()) return;
      if(_deferStreamErrorIfPageHidden(source)) return;
      _closeSource(source);
      // If the user has switched to a different session, don't attempt to
      // reconnect — the old stream's EventSource was closed intentionally
      // during session switch and reconnecting would leak a background stream.
      if(!_isSessionCurrentPane(activeSid)) return;
      if(_terminalStateReached || _streamFinalized){
        return;
      }
      // Attempt several reconnect/replay probes before declaring the turn lost.
      // A short-lived SSE error can arrive while the worker is still running or
      // while the run-journal replay file is just becoming visible. The old
      // single 1.5s probe could fall through to _handleStreamError(), clearing
      // S.activeStreamId/INFLIGHT and rendering a connection-interrupted marker
      // even though the backend was still producing tokens; the settled response
      // then reappeared later from sidecar/replay. Keep the live DOM/state intact
      // during this retry window and only surface an error after all probes fail.
      if(!_reconnectAttempted && streamId){
        _reconnectAttempted=true;
        const _retryDelays=[1500,3000,5000,8000,12000,20000];
        setComposerStatus(`Reconnecting… (1/${_retryDelays.length})`);
        const _probeReconnect=async(attempt=0)=>{
          if(_terminalStateReached || _streamFinalized) return;
          if(!_isSessionCurrentPane(activeSid)) return;
          try{
            const st=await api(`/api/chat/stream/status?stream_id=${encodeURIComponent(streamId)}`);
            if(st&&st.active){
              setComposerStatus('Reconnected',1000);
              _wireSSE(new EventSource(new URL(`api/chat/stream?stream_id=${encodeURIComponent(streamId)}${_runJournalReplayParams()}`,document.baseURI||location.href).href,{withCredentials:true}));
              return;
            }
            if(st&&st.replay_available){
              setComposerStatus('Restoring stream…');
              _wireSSE(new EventSource(new URL(`api/chat/stream?stream_id=${encodeURIComponent(streamId)}${_runJournalReplayParams()}`,document.baseURI||location.href).href,{withCredentials:true}));
              return;
            }
          }catch(_){
            if(_deferStreamErrorIfOffline()) return;
          }
          if(await _restoreSettledSession(source, {preserveVisibleOnShorterTerminalSnapshot:true})) return;
          if(_deferStreamErrorIfOffline()) return;
          if(_deferStreamErrorIfPageHidden(source)) return;
          const nextDelay=_retryDelays[attempt+1];
          if(nextDelay){
            setComposerStatus(`Reconnecting… (${attempt+2}/${_retryDelays.length})`);
            setTimeout(()=>{void _probeReconnect(attempt+1);}, nextDelay);
            return;
          }
          // Last-ditch: the stream may have finished while we were retrying.
          // _restoreSettledSession polls the full session API (not just stream
          // status) and can recover a completed response without an error banner.
          // This is especially important on iOS where Tailscale reconnects can
          // take longer than the retry window.
          setComposerStatus('Restoring session…');
          let _restoreTimedOut=false;
          const _restoreTimer=setTimeout(()=>{
            // If _restoreSettledSession hangs (flaky Tailscale), don't leave
            // the UI stuck on "Restoring session…" forever. Fall through to
            // _handleStreamError after 8s.
            _restoreTimedOut=true;
            if(!_terminalStateReached&&!_streamFinalized){
              if(_deferStreamErrorIfOffline()) return;
              if(_deferStreamErrorIfPageHidden(source)) return;
              _flushReasoningToAnchor();
              _scheduleAnchorRegistryCleanup(120000);
              _handleStreamError(source);
            }
          },8000);
          try{
            if(await _restoreSettledSession(source, {preserveVisibleOnShorterTerminalSnapshot:true})){
              if(_restoreTimedOut) return; // timer already fired _handleStreamError
              clearTimeout(_restoreTimer);
              return;
            }
          }catch(_){
            // _restoreSettledSession threw. If the timer already fired,
            // _handleStreamError was called there; we return below.
            // Otherwise the code below cancels the timer and calls it directly.
          }
          if(_restoreTimedOut) return; // timer already fired _handleStreamError
          clearTimeout(_restoreTimer);
          if(_terminalStateReached||_streamFinalized) return;
          if(_deferStreamErrorIfOffline()) return;
          if(_deferStreamErrorIfPageHidden(source)) return;
          _flushReasoningToAnchor();
          _scheduleAnchorRegistryCleanup(120000);
          _handleStreamError(source);
        };
        setTimeout(()=>{void _probeReconnect(0);},_retryDelays[0]);
        return;
      }
      if(await _restoreSettledSession(source, {preserveVisibleOnShorterTerminalSnapshot:true})) return;
      if(_deferStreamErrorIfOffline()) return;
      if(_deferStreamErrorIfPageHidden(source)) return;
      _flushReasoningToAnchor();
      _scheduleAnchorRegistryCleanup(120000);
      _handleStreamError(source);
    });

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
    source.addEventListener('cancel',e=>{
      if(_bailOutOfTerminalEventsFromStaleStream(source)) return;
      _clearStreamEndRecovery();
      _stopProcessingPromptHeartbeat();
      if(typeof _steerSettleTerminal==='function') _steerSettleTerminal(activeSid);
      _terminalStateReached=true;
      if(_persistTimer){clearTimeout(_persistTimer);_persistTimer=null;}
      _cancelThrottledSnapshotTimer();
      _clearAnchorProseIncrementalNode();
      _streamFinalized=true;
      _cancelAnimationFramePendingStreamRender();
      _streamFadeCleanupReduceMotionListener();
      _smdEndParser();
      if(typeof finalizeThinkingCard==='function') finalizeThinkingCard();
      try{if(source&&source.readyState!==2)source.close();}catch(_){ }
      _clearOwnerInflightState();
      _clearStreamHidden(activeSid, streamId);  // #4416: terminal path, drop hidden tracker
      _clearStreamNotificationBackground(activeSid, streamId);
      _clearApprovalForOwner();
      _clearClarifyForOwner('cancelled');
      let _cancelData={};
      try{ _cancelData=JSON.parse(e.data||'{}')||{}; }catch(_){ _cancelData={}; }
      _flushReasoningToAnchor();
      _applyToAnchor('cancel',{
        status:_cancelData.status||_cancelData.type||'cancelled',
        message:_cancelData.message||'',
        session_id:_cancelData.session_id||activeSid,
      },e);
      _scheduleAnchorRegistryCleanup();
      if(S.session&&S.session.session_id===activeSid){
        S.activeStreamId=null;
      }
      const _applyCancelSessionPayload=(sessionPayload)=>{
        if(!sessionPayload||typeof sessionPayload!=='object'||!S.session||S.session.session_id!==activeSid) return false;
        // Belt-and-suspenders: the embedded cancel snapshot must be for THIS session.
        // The GET path guarantees it via the URL; the embedded path via the stream→session
        // binding — but reject a mismatched id so a stray payload can't overwrite the view.
        if(sessionPayload.session_id&&sessionPayload.session_id!==activeSid) return false;
        // Capture follow-intent BEFORE replacing S.messages: a reader who was
        // following the live stream when it got cancelled/reconnected must land at
        // the bottom (where the cancellation notice renders), not be stranded at a
        // stale mid-stream scrollTop by preserveScroll's restore path. Same
        // jump-on-recovery class as the Connection-interrupted path below.
        const _wasFollowingAtCancel=((typeof _isMessagePaneNearBottom==='function')
            ? _isMessagePaneNearBottom(1200)
            : true)
          && !((typeof _isMessageReaderUnpinned==='function')
            ? _isMessageReaderUnpinned()
            : (typeof _messageUserUnpinned!=='undefined' && _messageUserUnpinned));
        S.session=sessionPayload;
        const _nextMsgs3018=(sessionPayload.messages||[]).filter(m=>m&&m.role);
        // A terminal snapshot can omit a steer that was already promoted into
        // the live stream. Preserve that committed row instead of letting the
        // settled render delete it. Entries still pending in the composer must
        // remain pending and must not be committed by this fallback.
        const _previousMessages=Array.isArray(S.messages)?S.messages:[];
        const _cancelText=m=>Array.isArray(m&&m.content)?m.content.map(p=>typeof p==='string'?p:(p&&p.text)||'').join(''):String((m&&m.content)||'');
        const _cancelPending=typeof window._steerPendingList==='function'?window._steerPendingList():[];
        const _inlineCancelTexts=new Set(typeof document.querySelectorAll==='function'
          ? Array.from(document.querySelectorAll('#liveAssistantTurn .steer-inline-box .msg-body')).map(el=>el.textContent||'')
          : []);
        const _isPendingCancelSteer=m=>{
          const head=_cancelText(m).trim().toLowerCase().slice(0,60);
          return _cancelPending.some(s=>s&&!s.permanent&&(!s.sessionId||s.sessionId===activeSid)&&String(s.text||'').trim().toLowerCase().slice(0,60)===head);
        };
        const _promotedCancelSteers=new Set(_previousMessages.filter(m=>m&&m.role==='user'&&
          (m.display_kind==='steer'||_cancelText(m).includes('[OUT-OF-BAND USER MESSAGE')||_cancelText(m).includes('{STEER_MARKER'))&&
          (_inlineCancelTexts.has(_cancelText(m))||!_isPendingCancelSteer(m))));
        if(_promotedCancelSteers.size){
          const _merged=[..._nextMsgs3018];
          for(let _i=0;_i<_previousMessages.length;_i++){
            const _m=_previousMessages[_i];
            if(!_promotedCancelSteers.has(_m)) continue;
            const _existing=_merged.find(n=>n&&n.role==='user'&&_cancelText(n)===_cancelText(_m));
            if(_existing){
              if(_existing.display_kind!=='steer') _existing.display_kind='steer';
              continue;
            }
            _merged.splice(Math.min(_i,_merged.length),0,_m);
          }
          _nextMsgs3018.splice(0,_nextMsgs3018.length,..._merged);
          sessionPayload.messages=_nextMsgs3018;
          sessionPayload.message_count=Math.max(Number(sessionPayload.message_count)||0,_nextMsgs3018.length);
        }
        if(typeof _adoptRegenerationRevision==='function')_adoptRegenerationRevision(sessionPayload);
        // A bounded cancel-recovery reload returns a tail window: keep the
        // Load-earlier paging gate honest, and refresh _oldestIdx BEFORE
        // persisting the projected scene (#7310/#7625/#7628).
        if(typeof _messagesTruncated!=='undefined') _messagesTruncated=!!sessionPayload._messages_truncated;
        if(typeof _oldestIdx!=='undefined') _oldestIdx=sessionPayload._messages_offset||0;
        _attachProjectedAnchorSceneToLastAssistant(_nextMsgs3018);
        S.messages=_carryForwardEphemeralTurnFields(S.messages||[], _nextMsgs3018);
        if(typeof _hydrateTodosFromSession==='function') _hydrateTodosFromSession(S.session);
        clearLiveToolCards();if(!assistantText)removeThinking();
        _markSessionViewed(activeSid, sessionPayload.message_count ?? S.messages.length);
        renderMessages({preserveScroll:true});
        if(_wasFollowingAtCancel && typeof scrollToBottom==='function') scrollToBottom();
        return true;
      };
      // Prefer the canonical session snapshot embedded in the terminal cancel event.
      // It includes _partial reasoning/tool rows captured by cancel_stream(), avoiding
      // a second GET race where the visible cancelled work briefly collapses to only
      // the fallback "Task cancelled" marker (#4076).
      const _cancelSessionPayload=_cancelData&&typeof _cancelData.session==='object'?_cancelData.session:null;
      renderSessionList();
      _setActivePaneIdleIfOwner();
      (async()=>{
        try{
          if(_applyCancelSessionPayload(_cancelSessionPayload)) return;
          // Fetch latest session from server to get accurate message list (includes cancel status)
          // This ensures messages stay in sync with server, fixing race condition where local
          // "*Task cancelled.*" message gets lost when done event overwrites S.messages.
          // Bounded tail: a bare reload used to pull and re-redact the whole transcript
          // on every cancel recovery (#7310/#7625).
          const data=await api(`/api/session?session_id=${encodeURIComponent(activeSid)}&messages=1&resolve_model=0&msg_limit=30&expand_renderable=1`);
          if(data&&data.session) _applyCancelSessionPayload(data.session);
        }catch(_){
          // Fallback to local cancel message if API fails
          if(S.session&&S.session.session_id===activeSid){
            const _wasFollowingAtCancelFb=((typeof _isMessagePaneNearBottom==='function')
                ? _isMessagePaneNearBottom(1200)
                : true)
              && !((typeof _isMessageReaderUnpinned==='function')
                ? _isMessageReaderUnpinned()
                : (typeof _messageUserUnpinned!=='undefined' && _messageUserUnpinned));
            clearLiveToolCards();if(!assistantText)removeThinking();
            const cancelAgentName=(assistantDisplayName()+'').trim()||'Hermes';
            // #7293: a run the WebUI server stopped (shutdown drain / forced
            // update) must not be shown as cancelled by the user.
            const _cancelByServer=_cancelData&&_cancelData.cancel_initiator==='server';
            const _cancelDetail=_cancelByServer?(String(_cancelData.message||'').trim()||'The WebUI server stopped this run'):'Task cancelled.';
            const _cancelDetailText=_cancelDetail.endsWith('.')?_cancelDetail:`${_cancelDetail}.`;
            const _cancelHint=_cancelByServer
              ?`The WebUI server stopped this run before ${cancelAgentName} finished; you did not cancel it. No provider failure occurred.`
              :`The run was cancelled by the user before ${cancelAgentName} finished. No provider failure occurred.`;
            S.messages.push({role:'assistant',content:`**Task cancelled:** ${_cancelDetailText}\n\n*${_cancelHint}*`,provider_details:_cancelDetail,provider_details_label:'Cancellation details',_error:true});
            _attachProjectedAnchorSceneToLastAssistant(S.messages);
            renderMessages({preserveScroll:true});
            if(_wasFollowingAtCancelFb && typeof scrollToBottom==='function') scrollToBottom();
            _markSessionViewed(activeSid, S.messages.length);
          }
        }finally{
          _dispatchExtensionTurnLifecycle('turn:cancel',activeSid,streamId,{
            status:_cancelData.status||_cancelData.type||'cancelled',
            endedAt:Date.now()/1000,
          });
        }
      })();
    });

    for(const _runJournalEventName of ['token','interim_assistant','reasoning','tool','tool_complete','todo_state','approval','clarify','state_saved','title','title_status','context_status','goal','goal_continue','done','stream_end','pending_steer_leftover','compressing','compressed','metering','apperror','warning','memory_status','error','cancel']){
      source.addEventListener(_runJournalEventName,_rememberRunJournalCursor);
    }
  }

  // #3018: per-turn ephemeral fields are computed client-side in _finishDone
  // and attached to message objects (S.messages). When a server refresh
  // (loadSession, _restoreSettledSession, external active-session poll,
  // SSE error recovery) replaces S.messages with fresh server data, those
  // fields are dropped and the usage badge / duration / gateway routing
  // pill flashes-then-disappears. Carry them forward by matching messages
  // on (role, timestamp, content prefix) — the same identity the renderer
  // already uses for stable keys.
  function _messageIdentityKey(m){
    if(!m||!m.role) return '';
    const ts=m._ts||m.timestamp||'';
    let body='';
    if(typeof m.content==='string') body=m.content;
    else if(Array.isArray(m.content)){
      try{ body=m.content.map(p=>(p&&typeof p==='object')?(p.text||p.input_text||'')||'':String(p||'')).join('').slice(0,160); }catch(_){ body=''; }
    }
    return `${m.role}|${ts}|${body.slice(0,160)}`;
  }
  const _EPHEMERAL_TURN_FIELDS=['_turnUsage','_turnDuration','_turnTps','_gatewayRouting','_statusCard','_anchor_stream_id','_anchor_activity_scene'];
  function _isHistoricalAnchorActivityScene(scene){
    if(!scene||typeof scene!=='object') return false;
    const identity=scene.identity&&typeof scene.identity==='object'?scene.identity:null;
    const turnId=identity&&typeof identity.turn_id==='string'?identity.turn_id:'';
    return turnId.indexOf('historical:')===0;
  }
  function _carryForwardEphemeralTurnFields(prevMessages, nextMessages){
    if(!Array.isArray(prevMessages)||!Array.isArray(nextMessages)) return nextMessages;
    if(!prevMessages.length||!nextMessages.length) return nextMessages;
    const prevIdx=new Map();
    for(const pm of prevMessages){
      const k=_messageIdentityKey(pm); if(!k) continue;
      // If duplicate keys, prefer the latest occurrence (it carries the
      // most-recently-attached ephemeral state).
      prevIdx.set(k,pm);
    }
    for(const nm of nextMessages){
      const k=_messageIdentityKey(nm); if(!k) continue;
      const pm=prevIdx.get(k); if(!pm) continue;
      for(const f of _EPHEMERAL_TURN_FIELDS){
        if(f==='_anchor_activity_scene'&&_isHistoricalAnchorActivityScene(pm[f])) continue;
        if(pm[f]!=null && nm[f]==null) nm[f]=pm[f];
      }
    }
    return nextMessages;
  }
  if(typeof window!=='undefined'){
    window._carryForwardEphemeralTurnFields=_carryForwardEphemeralTurnFields;
  }
  // #6112 — a `done` settle must never leave the transcript without the final answer.
  //
  // The settled snapshot used to be adopted with no questions asked:
  //     S.messages=_carryForwardEphemeralTurnFields(S.messages||[], d.session.messages||[]);
  // `_carryForwardEphemeralTurnFields` returns the NEW list unconditionally whenever either
  // side is empty, so a payload whose `session.messages` was absent, null, or [] replaced the
  // whole visible transcript with []. Two concrete ways the streamed answer then disappears
  // while the server copy stays intact:
  //   1. empty/absent snapshot -> every message the reader was watching is dropped;
  //   2. snapshot whose transcript simply never received the streamed answer (context
  //      compression rotates the session at the turn boundary, and the rotated session's
  //      message list is built without the in-flight assistant turn) -> adopted verbatim, and
  //      the answer lives only in the live segment, which the settled rebuild throws away.
  // Either way `_filterRecoveryControlMessages` does not recover it and the #373 no-reply
  // guard is suppressed (it is gated on `!assistantText`), so NO "No response received." card
  // is pushed either: the pane just renders empty, exactly as reported, and a reload — which
  // re-reads the intact server transcript — brings the same answer back.
  //
  // The `stream_end` path has had the matching shorter-snapshot protection since #5224/#3195
  // (`preserveVisibleOnShorterTerminalSnapshot` / prefix+suffix matching). This is the `done`
  // counterpart: only a snapshot that actually carries the turn's answer may replace what the
  // reader is already looking at.
  //
  // `finalAnswer` is the display-ready streamed text (thinking/tool-call markup already
  // stripped by the caller). An empty one disables the answer-presence rule, so callers that
  // cannot supply it keep today's behaviour.
  function _finalAnswerIsInTranscript(messages, finalAnswer){
    const answer=String(finalAnswer||'').trim();
    if(!answer) return true;
    const tail=answer.slice(-160);
    const list=Array.isArray(messages)?messages:[];
    for(const m of list){
      if(!m||m.role!=='assistant') continue;
      let c=m.content;
      if(Array.isArray(c)) c=c.map(p=>(p&&typeof p==='object')?((p.text||p.input_text||'')||''):(p||'')).join('');
      c=String(c||'').trim();
      if(!c) continue;
      if(c===answer) return true;
      if(answer.indexOf(c)>=0) return true;
      if(c.indexOf(answer)>=0) return true;
      if(tail&&c.indexOf(tail)>=0) return true;
    }
    return false;
  }
  // Settle guard, run right after the #3018 carry-forward assignment in the `done` handler.
  // `preSettleMessages` is the transcript as the reader was looking at it, `settledMessages`
  // is what the snapshot reconciled to. Two rules:
  //   1. an empty settled list may not replace a non-empty transcript — there is nothing in
  //      it to reconcile, so it would only blank the pane;
  //   2. whatever wins must still contain the streamed final answer — otherwise the answer is
  //      re-attached to the tail so the settled rebuild has something to render.
  // True when the settled snapshot already ends the current turn with a usable
  // final assistant row: real text that is not a tool-only row, a compression
  // marker, a recovery-control row, or a terminal stream-error marker. The Agent
  // may legitimately rewrite final content before persisting it
  // (transform_llm_output), so the snapshot's last assistant row can be the
  // authoritative final reply even when its text differs from the streamed
  // answer. In that case the streamed copy must NOT be re-appended as a second
  // assistant row (#6112).
  function _snapshotHasUsableFinalAssistantRow(messages){
    const list=Array.isArray(messages)?messages:[];
    for(let i=list.length-1;i>=0;i--){
      const m=list[i];
      if(!m) continue;
      if(m.role==='user') return false;            // crossed into the prior turn: no assistant row this turn
      if(m.role!=='assistant') continue;            // skip tool / other rows
      // m is the last assistant row of the current turn — decide usability.
      if(_streamRecoveryControlMessage(m)) return false;
      if(_isMarkerOnlyAssistantMessage(m)) return false;
      if(typeof _isTerminalStreamErrorMarkerMessage==='function'&&_isTerminalStreamErrorMarkerMessage(m)) return false;
      let c=m.content;
      if(Array.isArray(c)) c=c.map(p=>(p&&typeof p==='object')?((p.text||p.input_text||'')||''):(p||'')).join('');
      c=String(c||'').trim();
      return !!c;                                  // usable iff it carries real text
    }
    return false;
  }
  // Merge anchors need finite timestamped identity on both sides. An unkeyed
  // or duplicate occurrence is ambiguous and must fall back to server-wins.
  function _residentMergeIdentityKey(m){
    if(!m||!m.role) return '';
    const ts=m._ts!=null?m._ts:m.timestamp;
    if(ts==null||ts===''||!Number.isFinite(Number(ts))) return '';
    return _messageIdentityKey(m);
  }
  function _mergeResidentPrefix(pre,settled,window){
    if(!Array.isArray(pre)||!Array.isArray(settled)||!pre.length||!settled.length) return null;
    const firstKey=_residentMergeIdentityKey(settled[0]);
    if(!firstKey) return null;
    let anchor=-1,matches=0;
    for(let i=0;i<pre.length;i++){
      if(_residentMergeIdentityKey(pre[i])===firstKey){anchor=i;matches++;}
    }
    if(matches!==1||anchor<=0) return null;
    if(settled.some((m,i)=>i>0&&_residentMergeIdentityKey(m)===firstKey)) return null;
    // Only a contiguous suffix match proves this is the same history window.
    // Older repeated rows are retained by occurrence, never dropped by text.
    const comparable=Math.min(settled.length,pre.length-anchor);
    for(let i=0;i<comparable;i++){
      const key=_residentMergeIdentityKey(pre[anchor+i]);
      if(!key||key!==_residentMergeIdentityKey(settled[i])) return null;
    }
    if(window){
      // Identity alone is not enough: the same row also has to occupy the
      // authoritative absolute coordinate. Otherwise fall back to server-wins.
      if(!Number.isSafeInteger(window.residentOrigin)||!Number.isSafeInteger(window.settledOffset)) return null;
      if(window.residentOrigin+anchor!==window.settledOffset) return null;
      if(window.residentOrigin<0||window.settledOffset<0) return null;
      if(window.messageCount!=null){
        const candidate=pre.slice(0,anchor).concat(settled);
        if(!Number.isSafeInteger(window.messageCount)||window.messageCount<0||window.residentOrigin+candidate.length!==window.messageCount) return null;
      }
    }
    return pre.slice(0,anchor).concat(settled);
  }
  function _doneResidentMergeOptions(preSettleSession,preSettleOldestIdx,dSession){
    const preGeneration=preSettleSession&&preSettleSession.transcript_generation;
    const doneGeneration=dSession&&dSession.transcript_generation;
    const offsetRaw=dSession&&dSession._messages_offset;
    const count=Number(dSession&&dSession.message_count);
    const length=Array.isArray(dSession&&dSession.messages)?dSession.messages.length:0;
    const countPresent=dSession&&dSession.message_count!=null;
    const offset=offsetRaw!=null?Number(offsetRaw):((typeof dSession.message_count==='number'&&Number.isSafeInteger(dSession.message_count)&&length>0)?count-length:NaN);
    const offsetIsValid=offset>=0&&Number.isSafeInteger(offset)&&(offsetRaw==null||typeof offsetRaw==='number');
    const countIsValid=!countPresent||(
      typeof dSession.message_count==='number'&&Number.isSafeInteger(dSession.message_count)&&dSession.message_count>=0&&
      offset+length===count
    );
    const bounded=countPresent&&!!(
      (dSession&&dSession._messages_truncated===true)||(Number.isFinite(offset)&&offset>0)
    )&&offsetIsValid&&countIsValid;
    const generationMatches=Number.isSafeInteger(preGeneration)&&Number.isSafeInteger(doneGeneration)&&preGeneration===doneGeneration;
    return {
      allowResidentPrefixMerge:bounded&&generationMatches,
      residentMergeWindow:{
        residentOrigin:preSettleOldestIdx,
        settledOffset:offset,
        messageCount:countPresent?count:null,
      },
      offsetIsValid:offsetIsValid,
      offset:offsetIsValid?(offset||0):0,
    };
  }
  function _adoptDoneSnapshotMessages(preSettleMessages, settledMessages, finalAnswer, options){
    const pre=Array.isArray(preSettleMessages)?preSettleMessages:[];
    const settled=Array.isArray(settledMessages)?settledMessages:[];
    const adopted=settled.length>0;
    let messages=(adopted||!pre.length)?settled:pre;
    let mergedResidentPrefix=false;
    if(options&&options.allowResidentPrefixMerge===true){
      const merged=_mergeResidentPrefix(pre,settled,options.residentMergeWindow||null);
      if(merged){messages=merged;mergedResidentPrefix=true;}
    }
    const answer=String(finalAnswer||'').trim();
    if(!answer) return {adopted:adopted,snapshotAdopted:adopted,messages:messages,mergedResidentPrefix};
    // Once a prefix is retained, an older repeat must not satisfy the current
    // turn. Restrict these checks to the suffix after the latest user boundary.
    let currentTurnStart=0;
    for(let i=0;i<messages.length;i++) if(messages[i]&&messages[i].role==='user') currentTurnStart=i;
    const currentTurnMessages=messages.slice(currentTurnStart);
    if(_finalAnswerIsInTranscript(currentTurnMessages,answer)) return {adopted:adopted,snapshotAdopted:adopted,messages:messages,mergedResidentPrefix};
    // #6112: if the snapshot already ends this turn in a usable final assistant
    // row (e.g. the Agent rewrote the answer before persisting), keep the
    // snapshot and do not append the streamed copy — re-attach only when that
    // row is absent.
    if(_snapshotHasUsableFinalAssistantRow(currentTurnMessages)) return {adopted:adopted,snapshotAdopted:adopted,messages:messages,mergedResidentPrefix};
    if(!messages.length) return {adopted:adopted,snapshotAdopted:adopted,messages:messages,mergedResidentPrefix};
    return {adopted:true,snapshotAdopted:adopted,messages:messages.concat([{role:'assistant',content:String(finalAnswer)}]),mergedResidentPrefix};
  }
  if(typeof window!=='undefined'){
    window._adoptDoneSnapshotMessages=_adoptDoneSnapshotMessages;
    window._snapshotHasUsableFinalAssistantRow=_snapshotHasUsableFinalAssistantRow;
  }

  async function _restoreSettledSession(source, options=null){
    const returnStatus=!!(options&&options.status);
    const isCurrent=options&&typeof options.isCurrent==='function'?options.isCurrent:null;
    if(isCurrent&&!isCurrent()) return returnStatus?'stale':false;
    const preserveVisibleOnShorterTerminalSnapshot=!!(options&&options.preserveVisibleOnShorterTerminalSnapshot);
    if(_isActiveSession() && S.activeStreamId!==streamId){
      _closeSource(source);
      return returnStatus?'stale':false;
    }
    try{
      // Persist the heartbeat log BEFORE fetching the durable tail, so the
      // fetched session carries it (done/cancel permanence).
      if(typeof window!=='undefined'&&typeof window._persistHeartbeatLog==='function') await window._persistHeartbeatLog(activeSid);
      // Bounded tail: a bare reload used to pull and re-redact the whole
      // transcript on every stream-end settle/reconnect recovery (#7310/#7625).
      // The Load-earlier paging gate is restored from the response below.
      const data=await api(`/api/session?session_id=${encodeURIComponent(activeSid)}&messages=1&resolve_model=0&msg_limit=30&expand_renderable=1`,options&&options.requestOptions||{});
      if(isCurrent&&!isCurrent()) return returnStatus?'stale':false;
      // Opus #2852 race-fix: if a late `done` event ran the finalize path while
      // we were awaiting the network roundtrip, bail out — done already settled.
      if(_streamFinalized) return returnStatus?'restored':true;
      const session=data&&data.session;
      if(!session) return returnStatus?'missing':false;
      if(session.active_stream_id||session.pending_user_message) return returnStatus?'active':false;
      if(_persistTimer){clearTimeout(_persistTimer);_persistTimer=null;}
      _cancelThrottledSnapshotTimer();
      _clearAnchorProseIncrementalNode();
      _streamFinalized=true;
      _cancelAnimationFramePendingStreamRender();
      _streamFadeCleanupReduceMotionListener();
      _smdEndParser();
      if(typeof finalizeThinkingCard==='function') finalizeThinkingCard();
      _clearOwnerInflightState();
      _flushReasoningToAnchor();
      _scheduleAnchorRegistryCleanup();
      _closeSource(source);
      _clearApprovalForOwner();
      _clearClarifyForOwner('terminal');
      const isSessionViewed=_isSessionActivelyViewed(activeSid);
      const completedSid=session.session_id||activeSid;
      if(!isSessionViewed && typeof _markSessionCompletionUnread==='function'){
        _markSessionCompletionUnread(completedSid, session.message_count);
      }
      const isActiveSession=_isSessionCurrentPane(activeSid);
      if(isActiveSession){
        S.activeStreamId=null;
        clearLiveToolCards();if(!assistantText)removeThinking();
        S.session=session;
        const _nextMsgs3018=(session.messages||[]).filter(m=>m&&m.role);
        const _currentMessages=Array.isArray(S.messages)?S.messages:[];
        const _currentVisibleMessages=_filterRecoveryControlMessages(_currentMessages || []);
        // Restore paging from the bounded tail BEFORE attaching/persisting the
        // projected scene: _persistSettledAnchorScene reads _oldestIdx to
        // compute the absolute transcript index (#7628).
        if(typeof _messagesTruncated!=='undefined') _messagesTruncated=!!session._messages_truncated;
        if(typeof _oldestIdx!=='undefined') _oldestIdx=session._messages_offset||0;
        if(typeof _adoptRegenerationRevision==='function')_adoptRegenerationRevision(session);
        if(S.session&&S.session.session_id){
          try{localStorage.setItem('hermes-webui-session',S.session.session_id);}catch(_){}
          if(typeof _setActiveSessionUrl==='function') _setActiveSessionUrl(S.session.session_id);
        }
        const _stagedMessages=_carryForwardEphemeralTurnFields(_currentMessages, _nextMsgs3018);
        const _currentVisibleEndsWithTerminalMarker=(
          _currentVisibleMessages.length>0 &&
          _isTerminalStreamErrorMarkerMessage(_currentVisibleMessages[_currentVisibleMessages.length-1])
        );
        const _stagedMatchesCurrentPrefix=(
          _stagedMessages.length>0 &&
          _stagedMessages.length<_currentVisibleMessages.length &&
          _currentVisibleEndsWithTerminalMarker &&
          _stagedMessages.every((message, idx)=>{
            const stagedKey=_messageIdentityKey(message);
            const currentKey=_messageIdentityKey(_currentVisibleMessages[idx]);
            return !!stagedKey && stagedKey===currentKey;
          })
        );
        // Bounded settle returns a suffix of the durable transcript, not a
        // prefix of the currently visible window. On a long session the
        // prefix check fails and would drop the terminal recovery marker
        // (#7628). Treat a suffix match the same as a prefix match.
        const _durableVisibleCount=_currentVisibleEndsWithTerminalMarker
          ? _currentVisibleMessages.length-1
          : _currentVisibleMessages.length;
        const _stagedSuffixStart=_durableVisibleCount-_stagedMessages.length;
        const _stagedMatchesCurrentSuffix=(
          _stagedMessages.length>0 &&
          _stagedSuffixStart>=0 &&
          _stagedMessages.length<_currentVisibleMessages.length &&
          _currentVisibleEndsWithTerminalMarker &&
          _stagedMessages.every((message, idx)=>{
            const stagedKey=_messageIdentityKey(message);
            const currentKey=_messageIdentityKey(_currentVisibleMessages[_stagedSuffixStart+idx]);
            return !!stagedKey && stagedKey===currentKey;
          })
        );
        // The server's truncation signal decides the strategy, not an `||`:
        // a bounded settle returns a SUFFIX of the durable transcript, so
        // suffix matching is the only correct strategy when truncated. Prefix
        // preservation is reserved for untruncated snapshots. When repeated
        // identical turns make BOTH comparisons succeed, preferring the prefix
        // splices at the wrong offset and silently drops/duplicates rows
        // (#7628). Never prefer prefix when truncation is active.
        const _truncatedRecovery=(typeof _messagesTruncated!=='undefined'&&!!_messagesTruncated)||(typeof _oldestIdx!=='undefined'&&!!(_oldestIdx>0));
        const _preserveCurrentTranscript=preserveVisibleOnShorterTerminalSnapshot&&(_truncatedRecovery?_stagedMatchesCurrentSuffix:_stagedMatchesCurrentPrefix);
        const _resolvedMessages=_preserveCurrentTranscript
          ? [..._stagedMessages,..._currentVisibleMessages.slice(_truncatedRecovery?_stagedSuffixStart+_stagedMessages.length:_stagedMessages.length)]
          : _stagedMessages;
        // Joe (2026-12-22): drain-promoted steer rows pushed into S.messages
        // during the live turn must survive the settle fetch — the durable
        // tail can race the agent's append, and replacing S.messages wholesale
        // drops promoted steers on cancel. Carry forward any drain-promoted
        // user rows missing from the fetched tail (before the last assistant
        // row, so they precede the response).
        try{
          const _promotedTexts=new Set();
          if(window._steerDrainPromoted) window._steerDrainPromoted.forEach(t=>{
            const _p=String(t||'').indexOf('|');
            if(_p>=0 && String(t).slice(0,_p)!==activeSid) return; // other chat's drain
            _promotedTexts.add(String(t||'').slice(_p>=0?_p+1:0).trim().toLowerCase());
          });
          const _have=new Set(_resolvedMessages.map(m=>String(m&&m.content||'').trim().toLowerCase()));
          // Durable steer rows carry the [OUT-OF-BAND] wrapper, so match by
          // substring to avoid duplicating an already-durable row.
          const _missing=_currentMessages.filter(m=>{
            const _t=String(m&&m.content||'').trim().toLowerCase();
            return m&&m.role==='user'&&_promotedTexts.has(_t)&&!_resolvedMessages.some(r=>String(r&&r.content||'').toLowerCase().includes(_t));
          });
          if(_missing.length){
            const _lastAsstIdx=_resolvedMessages.map((m,i)=>({m,i})).filter(x=>x.m&&x.m.role==='assistant').pop();
            const _insertAt=_lastAsstIdx?_lastAsstIdx.i:_resolvedMessages.length;
            _resolvedMessages.splice(_insertAt,0,..._missing);
          }
        }catch(_){}
        S.messages=_filterRecoveryControlMessages(_resolvedMessages || []);
        _attachProjectedAnchorSceneToLastAssistant(S.messages);
        if(typeof _hydrateTodosFromSession==='function') _hydrateTodosFromSession(S.session);
        const _markerOnlyAssistantError=_replaceMarkerOnlyAssistantWithStreamError(S.messages);
        if(_markerOnlyAssistantError&&typeof showToast==='function') showToast('No response received after context compression. Please retry.',5000,'error');
        const hasMessageToolMetadata=S.messages.some(m=>{
          if(!m||m.role!=='assistant') return false;
          // Recognize both the standard `tool_calls` (used by completed assistant
          // turns where the LLM emitted tool_call entries) and the WebUI-internal
          // `_partial_tool_calls` (used on Stop/Cancel partial messages — see
          // api/streaming.py cancel_stream).
          const hasTc=Array.isArray(m.tool_calls)&&m.tool_calls.length>0;
          const hasPartialTc=Array.isArray(m._partial_tool_calls)&&m._partial_tool_calls.length>0;
          const hasTu=Array.isArray(m.content)&&m.content.some(p=>p&&p.type==='tool_use');
          return hasTc||hasPartialTc||hasTu;
        });
        if(!hasMessageToolMetadata&&session.tool_calls&&session.tool_calls.length){
          S.toolCalls=_mergeSettledToolCallsWithLiveMetadata(session.tool_calls||[]);
        }else{
          if(hasMessageToolMetadata) S._settledLiveToolMetadata=S.toolCalls.map(tc=>({...tc,done:true}));
          S.toolCalls=[];
        }
        if(isSessionViewed) _markSessionViewed(completedSid, session.message_count ?? S.messages.length);
        // Keep the render window bounded (issue #8989): no expansion to
        // the full session on the settled render — older messages load
        // via the "Load earlier" button only when the user scrolls up.
        syncTopbar();
        // Lift the isPending guard for drain-promoted steers carried forward
        // above — otherwise their rows render hidden on cancel.
        if(typeof _reappendSteerIndicator==='function'){ try{ _reappendSteerIndicator(); }catch(_){} }
        const _recSnap=typeof _captureMessageScrollSnapshot==='function'?_captureMessageScrollSnapshot():null;
        renderMessages({preserveScroll:true});
        _snapToTailIfPinned(_recSnap);
        if(typeof window!=='undefined'&&typeof window._renderProcessingLog==='function') window._renderProcessingLog();
        if(typeof _restoreMessageRenderWindowAfterSettledRender==='function') _restoreMessageRenderWindowAfterSettledRender();
        if(typeof projectSessionArtifactsForOwner==='function') projectSessionArtifactsForOwner(completedSid);
      }
      if(_isActiveSession()) _queueDrainSid=activeSid;
      renderSessionList();
      _setActivePaneIdleIfOwner();
      return returnStatus?'restored':true;
    }catch(_){
      return returnStatus?'error':false;
    }
  }

  function _handleStreamError(source){
    const streamScrollOwner = source && source.__streamScrollOwner ? source.__streamScrollOwner : null;
    if(_isActiveSession() && S.activeStreamId!==streamId){
      _closeSource(source);
      return;
    }
    _clearStreamEndRecovery();
    // Opus review Q1: mirror done/apperror/cancel finalization so any pending rAF
    // cannot fire after renderMessages() has settled the DOM with the error message.
    if(_persistTimer){clearTimeout(_persistTimer);_persistTimer=null;}
    _cancelThrottledSnapshotTimer();
    _clearAnchorProseIncrementalNode();
    _streamFinalized=true;
    _cancelAnimationFramePendingStreamRender();
    _streamFadeCleanupReduceMotionListener();
    if(typeof finalizeThinkingCard==='function') finalizeThinkingCard();
    _clearOwnerInflightState();
    _closeSource(source);
    _clearApprovalForOwner();
    _clearClarifyForOwner('terminal');
    if(S.session&&S.session.session_id===activeSid){
      S.activeStreamId=null;
      // Capture the reader's follow-intent BEFORE mutating S.messages. If the SSE
      // dropped while they were following the live stream (pinned / near the
      // bottom), the disconnect-recovery render must land them at the bottom where
      // the "Connection interrupted" notice appears — NOT restore a stale
      // mid-stream scrollTop. preserveScroll's restore path keys on the pre-render
      // snapshot's bottom-distance, which during a live stream can read large
      // (content was still growing under a followed viewport), so it would yank a
      // following reader up to a historical position on a process restart / SSE
      // drop. This is the "restart/disconnect jump-back" report: the jump is the
      // recovery render restoring an old position into a DOM whose height changed.
      // Follow-intent must be STICKY-aware: a reader who manually scrolled up
      // (sets _messageUserUnpinned, ui.js scroll listener) but stayed within
      // 1200px of the bottom would read _isMessagePaneNearBottom(1200)===true,
      // so a proximity-only check would re-follow them on recovery and clobber
      // their position (maintainer-reproduced bounce). Require near-bottom AND
      // not-unpinned. scrollToBottom() clears _messageUserUnpinned, so a genuine
      // follower stays pinned; only a manually-unpinned reader is spared.
      const readFollowingIntent = () => ((typeof _isMessagePaneNearBottom==='function')
          ? _isMessagePaneNearBottom(1200)
          : true)
        && !((typeof _isMessageReaderUnpinned==='function')
          ? _isMessageReaderUnpinned()
          : (typeof _messageUserUnpinned!=='undefined' && _messageUserUnpinned));
      const _wasFollowingAtDisconnect=readFollowingIntent();
      _flushReasoningToAnchor();
      _applyToAnchor('error',{
        status:'connection_lost',
        message:'The browser lost the live SSE connection before the response finished.',
        session_id:activeSid,
      },null);
      clearLiveToolCards();if(!assistantText)removeThinking();
      _ensureSingleTerminalStreamErrorMarker(S.messages);
      _attachProjectedAnchorSceneToLastAssistant(S.messages);
      // Capture post-mutation transcript state: inserting our own error marker
      // above is part of this continuation, not a competing transcript owner.
      const recoveryContainer = typeof document !== 'undefined' && typeof document.getElementById==='function'
        ? document.getElementById('messages') : null;
      const recoveryMessages = S.messages;
      const recoveryMessagesGeneration = typeof _messagesGeneration === 'number' ? _messagesGeneration : null;
      const recoveryMessagesLength = Array.isArray(recoveryMessages) ? recoveryMessages.length : -1;
      const recoveryLastMessage = recoveryMessagesLength >= 0 ? recoveryMessages[recoveryMessagesLength - 1] || null : null;
      const recoveryInputGeneration = typeof _messageScrollInputGeneration === 'number' ? _messageScrollInputGeneration : null;
      const recoveryJumpGeneration = typeof _messageJumpScrollGeneration === 'number' ? _messageJumpScrollGeneration : null;
      const recoveryOwner = {
        sessionId: streamScrollOwner ? streamScrollOwner.sessionId : activeSid,
        loadGeneration: streamScrollOwner ? streamScrollOwner.loadGeneration : null,
        streamId: streamScrollOwner ? streamScrollOwner.streamId : streamId,
        source: streamScrollOwner ? streamScrollOwner.source : null,
        messagesGeneration: recoveryMessagesGeneration,
        container: recoveryContainer,
        inputGeneration: recoveryInputGeneration,
        jumpGeneration: recoveryJumpGeneration,
        messages: recoveryMessages,
        messagesLength: recoveryMessagesLength,
        lastMessage: recoveryLastMessage
      };
      const canRefollowAfterRecovery = () => {
        if(!streamScrollOwner || !recoveryContainer) return false;
        if(source !== streamScrollOwner.source || streamScrollOwner.streamId !== streamId) return false;
        // The full owner is revalidated by Glide's deferred retries as well as
        // here. Re-read sticky reader intent immediately before movement.
        return typeof _scrollContentOwnerIsCurrent === 'function' &&
          _scrollContentOwnerIsCurrent(recoveryOwner) && readFollowingIntent();
      };
      renderMessages({preserveScroll:true});
      // If they were following the stream, use the owner-aware Glide API after
      // the recovery render. Its deferred retries revalidate this full owner;
      // readers who scrolled up during the render keep their position.
      if(canRefollowAfterRecovery()){
        if(_wasFollowingAtDisconnect && typeof _moveMessages==='function'){
          const el=document.getElementById('messages');
          if(el) _moveMessages(el.scrollHeight-el.clientHeight,{asBottom:true,owner:recoveryOwner,ownerIsCurrent:canRefollowAfterRecovery});
        }
      }
      _markSessionViewed(activeSid, S.messages.length);
    }else{
      if(typeof trackBackgroundError==='function'){
        const _errTitle=(typeof _allSessions!=='undefined'&&_allSessions.find(s=>s.session_id===activeSid)||{}).title||null;
        trackBackgroundError(activeSid,_errTitle,'Connection interrupted');
      }
    }
    _setActivePaneIdleIfOwner();
    _dispatchExtensionTurnLifecycle('turn:error',activeSid,streamId,{
      status:'connection_lost',
      endedAt:Date.now()/1000,
    });
  }

  (async()=>{
    // Reattach path can carry stale stream ids after server restart; preflight
    // status avoids opening a dead SSE URL that will 404 in the console.
    let replayOnly=false;
    if(reconnecting){
      try{
        const st=await api(`/api/chat/stream/status?stream_id=${encodeURIComponent(streamId)}`);
        if(!st.active&&st.replay_available){
          replayOnly=true;
        }else if(!st.active){
          _clearOwnerInflightState();
          _clearApprovalForOwner();
          _clearClarifyForOwner('terminal');
          if(S.session&&S.session.session_id===activeSid){
            // Follow-intent BEFORE removing live placeholders: a reader following
            // the (now-dead) stream should stay pinned to the bottom as the
            // thinking/tool placeholders are cleared, not be stranded mid-transcript
            // by preserveScroll restoring a stale scrollTop after the height shrinks.
            const _wasFollowingAtReconnectDead=((typeof _isMessagePaneNearBottom==='function')
                ? _isMessagePaneNearBottom(1200)
                : true)
              && !((typeof _isMessageReaderUnpinned==='function')
                ? _isMessageReaderUnpinned()
                : (typeof _messageUserUnpinned!=='undefined' && _messageUserUnpinned));
            S.activeStreamId=null;
            clearLiveToolCards();
            removeThinking();
            if(_isActiveSession()) _queueDrainSid=activeSid;
            _setActivePaneIdleIfOwner();
            renderMessages({preserveScroll:true});
            if(_wasFollowingAtReconnectDead && typeof scrollToBottom==='function') scrollToBottom();
            renderSessionList();
          }
          _scheduleAnchorRegistryCleanup(120000);
          return;
        }
      }catch(_){}
    }
    const replayParams=(reconnecting||replayOnly)?_runJournalReplayParams():'';
    _dispatchExtensionTurnLifecycle('turn:start',activeSid,streamId,{
      startedAt:_extensionTurnStartedAt,
    });
    _wireSSE(new EventSource(new URL(`api/chat/stream?stream_id=${encodeURIComponent(streamId)}${replayParams}`,document.baseURI||location.href).href,{withCredentials:true}));
  })();

}

function transcript(){
  const lines=[`# Hermes session ${S.session?.session_id||''}`,``,
    `Workspace: ${S.session?.workspace||''}`,`Model: ${S.session?.model||''}`,``];
  for(const m of S.messages){
    if(!m||m.role==='tool'||m._source==='delegation_wakeup')continue;
    let c=m.content||'';
    if(Array.isArray(c))c=c.filter(p=>p&&p.type==='text').map(p=>p.text||'').join('\n');
    const ct=String(c).trim();
    if(!ct&&!m.attachments?.length)continue;
    const attach=m.attachments?.length?`\n\n_Files: ${m.attachments.join(', ')}_`:'';
    lines.push(`## ${m.role}`,'',ct+attach,'');
  }
  return lines.join('\n');
}

let _composerAutoResizeRaf=0;
let _composerLastResizeValue='';
// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
function autoResize(){
  if(_composerAutoResizeRaf && typeof cancelAnimationFrame==='function'){
    cancelAnimationFrame(_composerAutoResizeRaf);
    _composerAutoResizeRaf=0;
  }
  const el=$('msg');
  const _nextValue=String(el.value||'');
  if(typeof CSS!=='undefined'&&typeof CSS.supports==='function'&&CSS.supports('field-sizing','content')){
    if(el.style.height) el.style.height='';
    _composerLastResizeValue=_nextValue;
    updateSendBtn();
    return;
  }
  const _isAppendOnly=_nextValue.length>_composerLastResizeValue.length&&_nextValue.startsWith(_composerLastResizeValue);
  // An EMPTY composer has no content to measure, so clear any inline height and
  // let the CSS `min-height` define the resting size. Measuring instead would
  // read the PLACEHOLDER's scrollHeight — a long busy/compression hint wraps to
  // two or three lines and would grow the empty composer (71px for the English
  // busy hint, 97px for the French compression one) purely because of hint text.
  // That made the empty height history-dependent on this path: 44px on a fresh
  // send, but grown after any later resize while empty. The native
  // `field-sizing` path above always holds the resting height, so clearing here
  // keeps both paths on the same contract.
  if(!_nextValue){
    if(el.style.height) el.style.height='';
    _composerLastResizeValue=_nextValue;
    updateSendBtn();
    return;
  }
  const _fitsCurrentHeight=el.scrollHeight<=el.offsetHeight;
  // Only a direct append at the natural one-row height can skip the height
  // round trip. Replacements and an already-tall composer must remeasure so the
  // textarea can shrink back to its natural height.
  // Parse min-height with a STRICT finite-pixel check: getComputedStyle can
  // return a non-px value (e.g. a percentage `min-height`) that parseFloat would
  // read as a bogus pixel number (parseFloat("50%")===50), which would wrongly
  // enable the fast path and leave the composer stuck tall. Reject anything that
  // is not exactly "<number>px" so those cases fail closed to the full resize.
  const _composerStyle=_isAppendOnly&&_fitsCurrentHeight?getComputedStyle(el):null;
  const _composerPx=(raw)=>/^(?:\d+(?:\.\d+)?|\.\d+)px$/.test(raw==null?'':String(raw))?parseFloat(raw):NaN;
  const _minHeightRaw=_composerStyle?_composerStyle.minHeight:'';
  const _minHeight=_composerPx(_minHeightRaw);
  // The ONE-ROW height the composer naturally settles at is line-height +
  // vertical padding + borders (~48px at the stock font), which is TALLER than
  // the CSS min-height (44px). Comparing el.offsetHeight against min-height
  // alone therefore never matched in a real browser, so this skip was dead code
  // and EVERY append keystroke paid the height:'auto' round trip below — and
  // that scrollHeight read forces a synchronous layout of the whole document,
  // transcript included. The cost grows with the rendered transcript: on a
  // 758-message transcript (31k DOM nodes) a keystroke measured ~168ms median
  // echo latency at 6x CPU throttle vs 72ms with the transcript detached.
  // Accept the natural one-row height too; an oversized composer still takes the
  // full resize because its offsetHeight exceeds that ceiling by far.
  const _lineHeight=_composerStyle?_composerPx(_composerStyle.lineHeight):NaN;
  const _naturalRowHeight=Number.isFinite(_lineHeight)
    ?_lineHeight+(_composerPx(_composerStyle.paddingTop)||0)+(_composerPx(_composerStyle.paddingBottom)||0)
      +(_composerPx(_composerStyle.borderTopWidth)||0)+(_composerPx(_composerStyle.borderBottomWidth)||0)
    :NaN;
  const _rowCeiling=Number.isFinite(_naturalRowHeight)&&Number.isFinite(_minHeight)?Math.max(_minHeight,_naturalRowHeight):_minHeight;
  const _isAtMinimumHeight=Number.isFinite(_rowCeiling)&&el.offsetHeight<=Math.ceil(_rowCeiling)+1;
  if(_isAppendOnly&&_fitsCurrentHeight&&_isAtMinimumHeight){
    _composerLastResizeValue=_nextValue;
    updateSendBtn();
    return;
  }
  const _prevComposerH=el.offsetHeight;
  // #5514: autoResize() momentarily sets the textarea to height:'auto' (collapses
  // a multi-row composer toward its 1-row min) before reading scrollHeight and
  // restoring the measured height. That transient collapse GROWS the flex:1
  // #messages viewport, and reading scrollHeight forces a synchronous reflow — so
  // the browser CLAMPS a bottom-anchored scrollTop DOWN by the collapse delta and
  // does NOT restore it when the height snaps back. The reader is left stranded
  // Δpx above the bottom on EVERY keystroke while the composer is multi-row (Δ ∝
  // composer height), and the clamp's async scroll event also sticky-unpins the
  // reader (_messageUserUnpinned=true), dead-ending the grow-path re-pin below and
  // stream auto-follow until they manually scroll back. #5516's net-growth gate
  // never caught this because a steady-state keystroke has no NET height change.
  // Root-cause fix: snapshot the transcript's scrollTop BEFORE the height
  // round-trip and restore it AFTER, undoing the transient clamp within the same
  // synchronous task so the poisoning scroll event never fires. This protects
  // pinned readers AND near-bottom readers who scrolled up to re-read (their exact
  // position is preserved), takes no _programmaticScroll latch, and is inert to
  // iOS dynamic-toolbar reflows. A genuine NET grow/shrink still lands the reader
  // Δnet off-bottom; the grow-gated re-pin below (and the #composerWrap
  // ResizeObserver) then snap a still-pinned reader to the true bottom.
  const _msgs=$('messages');
  const _prevScrollTop=_msgs?_msgs.scrollTop:0;
  el.style.height='auto';
  el.style.height=Math.min(el.scrollHeight,200)+'px';
  _composerLastResizeValue=_nextValue;
  if(_msgs&&_msgs.scrollTop!==_prevScrollTop) _msgs.scrollTop=_prevScrollTop;
  updateSendBtn();
  // Genuine NET growth (a new row that keeps the composer taller than before)
  // still shrinks the settled viewport, so a pinned reader must be re-pinned to
  // the true bottom. Guarded to fire only on real growth and only when genuinely
  // pinned (the helper no-ops for a scrolled-away reader). The #composerWrap
  // ResizeObserver is the safety net for growth paths that don't route here.
  if(el.offsetHeight>_prevComposerH && typeof _repinMessagesAfterComposerResize==='function') _repinMessagesAfterComposerResize();
}
// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
function scheduleComposerAutoResize(){
  if(typeof requestAnimationFrame!=='function'){autoResize();return;}
  if(_composerAutoResizeRaf) return;
// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
  _composerAutoResizeRaf=requestAnimationFrame(()=>{
    _composerAutoResizeRaf=0;
    autoResize();
  });
}


// ── YOLO mode state ──
// Authority: the server's per-session flag (tools.approval._session_yolo),
// keyed by WebUI session_id, in memory only (a server restart clears it).
// This tab keeps ONE cached answer for it, keyed by the session it belongs to
// (#9101):
//   _yoloView = {sid, enabled, gen, seq}
//     sid     — the session this answer is about
//     enabled — the server's answer for that session
//     gen     — the _loadSessionGeneration it was applied under
//     seq     — monotonic count of applied explicit writes (/yolo, the pill,
//               the approval card); a read issued before a write is stale
// Every writer goes through _applyYoloState(); the pill renders only when the
// view is about the open session. Lifecycle:
//   • Session install (any loadSession branch, boot restore, reload, refresh):
//     the view is re-read from the server after install.
//   • Session switch / New Chat: another session's view is dropped at once.
//   • Same-session refresh: the view is kept and re-read, not reset to off.
//   • Cross-tab: NOT synced. Another tab's change shows here on the next read
//     (install, send, /goal, /yolo). The pill only ever disables, so a stale
//     pill cannot turn YOLO on.
let _yoloView = {sid: null, enabled: false, gen: 0, seq: 0};
// Compatibility mirror of _yoloView.enabled for the session the view is about
// (read by the approval toast and by tests). Written only by _applyYoloState.
let _yoloEnabled = false;

// The single writer of the YOLO view. `meta`:
//   reset:true — loadSession()/newSession() is installing `sid`. A view about
//     another session is replaced by {sid, enabled:false}; a view already
//     about `sid` (same-session refresh) is kept until the install re-reads.
//   gen        — the _loadSessionGeneration the answer was requested under.
//   readSeq    — set for GET reads: _yoloView.seq when the read was issued.
// A non-reset answer is dropped when it is not for the open session, when a
// newer load started since it was requested (or a load for another session
// is in flight), or — for reads — when an explicit write was applied after
// the read was issued. Returns true when the view was updated.
function _applyYoloState(sid, enabled, meta) {
  const m = meta || {};
  if (!sid || typeof enabled !== 'boolean') return false;
  if (m.reset) {
    if (_yoloView.sid !== sid) {
      _yoloView = {sid, enabled, gen: _loadSessionGeneration, seq: _yoloView.seq};
      _yoloEnabled = enabled;
    }
    _updateYoloPill();
    return true;
  }
  if (!S.session || S.session.session_id !== sid) return false;
  const gen = typeof m.gen === 'number' ? m.gen : _loadSessionGeneration;
  if (gen !== _loadSessionGeneration) return false;
  const isRead = typeof m.readSeq === 'number';
  // A read for the open session is stale once another session starts loading;
  // an explicit write's answer is not: the open session really changed.
  if (isRead && _loadingSessionId && _loadingSessionId !== sid) return false;
  if (isRead && m.readSeq !== _yoloView.seq) return false;
  _yoloView = {sid, enabled, gen, seq: _yoloView.seq + (isRead ? 0 : 1)};
  _yoloEnabled = enabled;
  _updateYoloPill();
  return true;
}

// Fire-and-forget read of the server flag for `sid`. Never awaited by
// loadSession(); the answer is applied only if it still belongs to the open
// session and load (opts.gen, default: the generation at call time) and no
// explicit write landed meanwhile.
async function _fetchYoloState(sid, opts) {
  if (!sid) return;
  try {
    // Captured before the request is sent (callers do not await this).
    const meta = {
      gen: opts && typeof opts.gen === 'number' ? opts.gen : _loadSessionGeneration,
      readSeq: _yoloView.seq,
    };
    const data = await api('/api/session/yolo?session_id=' + encodeURIComponent(sid));
    // A malformed answer leaves the view unchanged (as the POST paths do).
    if (data && typeof data.yolo_enabled === 'boolean') _applyYoloState(sid, data.yolo_enabled, meta);
  } catch (_) { /* ignore: fire-and-forget, must never reject */ }
}

function _updateYoloPill() {
  const pill = $('yoloPill');
  if (!pill) return;
  const openSid = (S.session && S.session.session_id) || null;
  const on = !!(openSid && _yoloView.sid === openSid && _yoloView.enabled);
  pill.style.display = on ? '' : 'none';
  // #9101: the "hide YOLO" composer setting hides the pill only while YOLO is
  // off; while it is on, this pill is the only sign that approvals are
  // skipped, so the setting shrinks it to its ⚡ icon instead.
  const vis = typeof window !== 'undefined' ? window._composerControlVisibility : null;
  const hidePref = !!(vis && vis.hide_composer_yolo);
  const hideByPref = hidePref && !on;
  pill.classList.toggle('composer-control-hidden', hideByPref);
  pill.classList.toggle('yolo-pill-compact', hidePref && on);
  if (hideByPref) pill.setAttribute('aria-hidden', 'true');
  else pill.removeAttribute('aria-hidden');
  if (on) {
    // The pill's click disables exactly the session it was painted for.
    pill.setAttribute('data-yolo-session', openSid);
    pill.title = t('yolo_pill_title_active');
    pill.setAttribute('data-i18n-title', 'yolo_pill_title_active');
    // Its own name: the ⚡-only pill has no visible label text.
    pill.setAttribute('aria-label', t('yolo_pill_title_active'));
    pill.setAttribute('data-i18n-aria-label', 'yolo_pill_title_active');
  } else {
    pill.removeAttribute('data-yolo-session');
  }
  if (typeof applyLocaleToDOM === 'function') applyLocaleToDOM();
}

async function toggleYoloFromApproval() {
  const owner = _captureApprovalResponseOwner();
  if (!owner) return false;
  return !!(await respondApproval('once', {yolo: true, owner}));
}

// ── Approval polling ──
let _approvalPollTimer = null;
let _approvalFallbackPollInFlight = false;
let _approvalHideTimer = null;
let _approvalVisibleSince = 0;
let _approvalSignature = '';
const APPROVAL_MIN_VISIBLE_MS = 30000;

// showApprovalCard moved above respondApproval

function _setPromptFlyoutHidden(card, hidden) {
  if (!card) return;
  if (hidden) {
    card.setAttribute("aria-hidden", "true");
    card.setAttribute("inert", "");
    const markHidden = () => {
      if (!card.classList || !card.classList.contains("visible")) card.hidden = true;
    };
    if (typeof setTimeout === "function") setTimeout(markHidden, 450);
    else markHidden();
    return;
  }
  card.hidden = false;
  card.setAttribute("aria-hidden", "false");
  card.removeAttribute("inert");
  // Force the unhidden, pre-visible state to be observed so the existing
  // transform/opacity transition can still animate when `.visible` is added.
  void card.offsetHeight;
}

function _clearApprovalHideTimer() {
  if (_approvalHideTimer) {
    clearTimeout(_approvalHideTimer);
    _approvalHideTimer = null;
  }
}

function _resetApprovalCardState() {
  _clearApprovalHideTimer();
  _approvalVisibleSince = 0;
  _approvalSignature = '';
}

function hideApprovalCard(force=false) {
  const card = $("approvalCard");
  if (!card) return;
  if (!force && _approvalVisibleSince) {
    const remaining = APPROVAL_MIN_VISIBLE_MS - (Date.now() - _approvalVisibleSince);
    if (remaining > 0) {
      const scheduledSignature = _approvalSignature;
      _clearApprovalHideTimer();
      _approvalHideTimer = setTimeout(() => {
        _approvalHideTimer = null;
        if (_approvalSignature !== scheduledSignature) return;
        hideApprovalCard(true);
      }, remaining);
      return;
    }
  }
  const preserveDisplayedOwner = _approvalOwnerIdentityMatches(
    _approvalDisplayedOwner,
    _approvalResponding,
  );
  _approvalSessionId = null;
  _resetApprovalCardState();
  if (!preserveDisplayedOwner) _approvalDisplayedOwner = null;
  card.classList.remove("visible");
  card.classList.remove("collapsed");
  _setPromptFlyoutHidden(card, true);
  _syncApprovalTranscriptSpace(null);
  $("approvalCmd").textContent = "";
  $("approvalDesc").textContent = "";
}

// Track session_id of the active approval so respond goes to the right session
let _approvalSessionId = null;
let _approvalCurrentId = null;  // approval_id of the card currently shown
let _approvalPendingBySession = new Map();
const _approvalPromptGenerationBySession = new Map();
let _approvalResponding = null;
let _approvalClearedOwner = null;
let _approvalDisplayedOwner = null;

const _DISMISSED_APPROVALS_KEY = 'hermes_dismissed_approvals';

// Dismissal uses the same injective full-owner tuple as notifications.
// Legacy session/ID-only tombstones cannot safely identify a gateway run.
function _approvalDismissKey(sid, approvalId) {
  if (!approvalId) return '';
  const pending = typeof approvalId === 'object' ? approvalId : {approval_id: approvalId};
  return _promptNotifyKey('approval', sid, pending);
}

function _legacyApprovalDismissKey(sid, approvalId) {
  const pending = typeof approvalId === 'object' ? approvalId : {approval_id: approvalId};
  const id = pending && pending.approval_id;
  return sid && id ? String(sid) + '\0' + String(id) : '';
}

function _getDismissedApprovals() {
  try { return JSON.parse(localStorage.getItem(_DISMISSED_APPROVALS_KEY) || '[]'); }
  catch (_) { return []; }
}

function _isApprovalDismissed(sid, approvalId) {
  const key = _approvalDismissKey(sid, approvalId);
  if (!key) return false;
  const dismissed = _getDismissedApprovals();
  if (dismissed.includes(key)) return true;
  const pending = typeof approvalId === "object" ? approvalId : {approval_id: approvalId};
  const legacyId = pending && pending.approval_id;
  const legacyKey = sid && legacyId ? String(sid) + "\0" + String(legacyId) : "";
  if (!legacyKey || !dismissed.includes(legacyKey)) return false;
  // Bind an old session/ID tombstone to the currently observed full owner.
  // This keeps an unresolved dismissal quiet through upgrade without letting
  // the ambiguous legacy key suppress every future gateway run forever.
  const migrated = dismissed.filter(item => item !== legacyKey && item !== key);
  const hasFullOwner = !!(pending && pending.run_id && pending._gateway_mirror_token);
  // A legacy tombstone cannot identify a gateway run. Consume it rather than
  // transferring its authority to an unrelated later owner that reused the ID.
  if (!hasFullOwner) migrated.push(key);
  try { localStorage.setItem(_DISMISSED_APPROVALS_KEY, JSON.stringify(migrated.slice(-100))); }
  catch (_) {}
  return !hasFullOwner;
}

function _markApprovalDismissed(sid, approvalId) {
  const key = _approvalDismissKey(sid, approvalId);
  if (!key) return;
  const set = _getDismissedApprovals().filter(k => k !== key);
  set.push(key);
  try { localStorage.setItem(_DISMISSED_APPROVALS_KEY, JSON.stringify(set.slice(-100))); }
  catch (_) {}
}

function _unmarkApprovalDismissed(sid, approvalId) {
  const key = _approvalDismissKey(sid, approvalId);
  if (!key) return;
  const set = _getDismissedApprovals().filter(k => k !== key);
  try { localStorage.setItem(_DISMISSED_APPROVALS_KEY, JSON.stringify(set)); }
  catch (_) {}
}

function _promptActiveSessionId() {
  return (S.session && S.session.session_id) || null;
}

function _approvalPromptBelongsToActiveSession(sid) {
  return !!(sid && _promptActiveSessionId() === sid);
}

function activeSessionHasPendingPromptAttention() {
  const sid = _promptActiveSessionId();
  return !!(sid && (
    (_approvalPendingBySession.has(sid) &&
      !_isApprovalDismissed(sid, _approvalPendingBySession.get(sid).pending)) ||
    _clarifyPendingBySession.has(sid)
  ));
}

function _approvalPromptGeneration(sid) {
  return Number(_approvalPromptGenerationBySession.get(sid) || 0);
}

function _bumpApprovalPromptGeneration(sid) {
  if (sid) _approvalPromptGenerationBySession.set(sid, _approvalPromptGeneration(sid) + 1);
}

function _rememberApprovalPending(pending, pendingCount) {
  if (!pending) return null;
  const sid = pending._session_id || _promptActiveSessionId();
  if (!sid) return null;
  const prev = _approvalPendingBySession.get(sid);
  // A replacement pending entry DISPLACES the previous prompt for this
  // session: retire the displaced prompt notification-dedupe key so the same
  // externally supplied ID can legitimately notify again later. A re-render
  // of the SAME prompt serializes to the same owner key - skip retirement
  // there so repeated poll ticks stay deduped.
  if (prev && prev.pending
      && _promptNotifyKey("approval", sid, prev.pending) !== _promptNotifyKey("approval", sid, pending)) {
    _retirePromptNotifyKey("approval", sid, prev.pending);
    _unmarkApprovalDismissed(sid, prev.pending);
    _bumpApprovalPromptGeneration(sid);
  } else if (!prev) {
    _bumpApprovalPromptGeneration(sid);
  }
  const nextPending = {...pending, _session_id: sid};
  _approvalPendingBySession.set(sid, {pending: nextPending, pendingCount: pendingCount || 1});
  return sid;
}

function _clearApprovalPendingForSession(sid) {
  if (sid) {
    const entry = _approvalPendingBySession.get(sid);
    _approvalPendingBySession.delete(sid);
    _bumpApprovalPromptGeneration(sid);
    if (entry && entry.pending) _unmarkApprovalDismissed(sid, entry.pending);
    if (entry && entry.pending) _retirePromptNotifyKey('approval', sid, entry.pending);
    if (typeof syncTopbar === 'function') syncTopbar();
  }
}

function _hideApprovalCardIfOwner(sid, force=false) {
  if (!sid || _approvalSessionId === sid) hideApprovalCard(force);
}

function _approvalPollingSessionMissingOrMismatched(sid) {
  return !sid || !S.session || S.session.session_id !== sid;
}

function _renderPendingApprovalForActiveSession() {
  const sid = _promptActiveSessionId();
  if (!sid) return;
  if (_approvalSessionId && _approvalSessionId !== sid) hideApprovalCard(true);
  const entry = _approvalPendingBySession.get(sid);
  if (entry) showApprovalCard(entry.pending, entry.pendingCount);
}

function _approvalMirrorOwnerFor(sid, approvalId) {
  const entry = _approvalPendingBySession.get(sid);
  const pending = entry && entry.pending;
  if (!pending || pending.approval_id !== approvalId) return {runId: '', mirrorToken: ''};
  const runId = String(pending.run_id || '').trim();
  const mirrorToken = String(pending._gateway_mirror_token || '').trim();
  return runId && mirrorToken ? {runId, mirrorToken} : {runId: '', mirrorToken: ''};
}

function _approvalOwnerForPending(sid, pending) {
  if (!pending) return null;
  const approvalId = pending.approval_id || null;
  if (!sid || !approvalId) return null;
  const runId = String(pending.run_id || '').trim();
  const mirrorToken = String(pending._gateway_mirror_token || '').trim();
  return {
    sid,
    approvalId,
    runId: runId && mirrorToken ? runId : '',
    mirrorToken: runId && mirrorToken ? mirrorToken : '',
  };
}

function _approvalOwnerIdentityMatches(left, right) {
  return !!(
    left &&
    right &&
    left.sid === right.sid &&
    left.approvalId === right.approvalId &&
    left.runId === right.runId &&
    left.mirrorToken === right.mirrorToken
  );
}

function _captureApprovalResponseOwner() {
  const card = $("approvalCard");
  const sid = _approvalSessionId;
  const approvalId = _approvalCurrentId;
  if (!card || !card.classList.contains("visible") || !sid || !approvalId) return null;
  if (!S.session || S.session.session_id !== sid) return null;
  if (
    !_approvalDisplayedOwner ||
    _approvalDisplayedOwner.sid !== sid ||
    _approvalDisplayedOwner.approvalId !== approvalId
  ) return null;
  // The snapshot comes from the RENDERED card (`_approvalDisplayedOwner`, set
  // in showApprovalCard AFTER the dismissed/belongs-to-session early returns),
  // never from the mutable pending map: the map can hold a successor that
  // never rendered (a cross-tab-dismissed B is stored by _rememberApprovalPending
  // and then suppressed), so reading the map here would snapshot B while the
  // user is looking at A.
  return {..._approvalDisplayedOwner, generation: _loadSessionGeneration};
}

function _approvalResponseOwnerIsCurrent(owner) {
  return !!(
    owner &&
    S.session &&
    S.session.session_id === owner.sid &&
    _loadSessionGeneration === owner.generation &&
    _approvalOwnerIdentityMatches(_approvalDisplayedOwner, owner)
  );
}

function _approvalResponseMatches(
  sid,
  approvalId,
  generation = _loadSessionGeneration,
  mirrorOwner = _approvalMirrorOwnerFor(sid, approvalId),
) {
  return !!(
    _approvalResponding &&
    _approvalResponding.sid === sid &&
    _approvalResponding.generation === generation &&
    _approvalResponding.approvalId === approvalId &&
    _approvalResponding.runId === mirrorOwner.runId &&
    _approvalResponding.mirrorToken === mirrorOwner.mirrorToken
  );
}

function _releaseApprovalResponseOwner(owner) {
  if (_approvalResponseMatches(owner.sid, owner.approvalId, owner.generation, owner)) {
    _approvalResponding = null;
  }
  const card = $("approvalCard");
  if (
    _approvalOwnerIdentityMatches(_approvalDisplayedOwner, owner) &&
    (!card || !card.classList.contains("visible"))
  ) {
    _approvalDisplayedOwner = null;
  }
}

function _approvalClearedOwnerMayRefresh(owner) {
  return !!(
    _approvalClearedOwner === owner &&
    S.session &&
    S.session.session_id === owner.sid &&
    _loadSessionGeneration === owner.generation &&
    _approvalSessionId === null &&
    _approvalCurrentId === null
  );
}

function _setApprovalControlsDisabled(choice, disabled) {
  const loadingId = choice === "skipAll"
    ? "approvalSkipAll"
    : (choice ? "approvalBtn" + choice.charAt(0).toUpperCase() + choice.slice(1) : null);
  ["approvalBtnOnce","approvalBtnSession","approvalBtnAlways","approvalBtnDeny","approvalSkipAll"].forEach(id => {
    const b = $(id);
    if (!b) return;
    b.disabled = !!disabled;
    if (disabled && b.id === loadingId) {
      b.classList.add("loading");
    } else {
      b.classList.remove("loading");
    }
  });
}

function showApprovalForSession(sid, pending, pendingCount) {
  if (!pending) return;
  pending._session_id = sid;
  showApprovalCard(pending, pendingCount);
}

function showApprovalCard(pending, pendingCount) {
  const sid = _rememberApprovalPending(pending, pendingCount);
  if (pending && pending.approval_id && _isApprovalDismissed(sid, pending)) return;
  if(typeof _notifyPromptCard==='function') _notifyPromptCard('approval', sid, pending);
  if (!_approvalPromptBelongsToActiveSession(sid)) return;
  _approvalClearedOwner = null;
  const keys = pending.pattern_keys || (pending.pattern_key ? [pending.pattern_key] : []);
  const desc = (pending.description || "") + (keys.length ? " [" + keys.join(", ") + "]" : "");
  const cmd = pending.command || "";
  const sig = JSON.stringify({
    desc,
    cmd,
    sid: pending._session_id || (S.session && S.session.session_id) || null,
    approval_id: pending.approval_id || null,
    run_id: pending.run_id || null,
    mirror_token: pending._gateway_mirror_token || null,
  });
  const card = $("approvalCard");
  const sameApproval = card.classList.contains("visible") && _approvalSignature === sig;
  $("approvalDesc").textContent = desc;
  $("approvalCmd").textContent = cmd;
  _approvalSessionId = sid;
  _approvalCurrentId = pending.approval_id || null;
  _approvalDisplayedOwner = _approvalOwnerForPending(sid, pending);
  // The rendered card's logical identity — the ONLY valid basis for the
  // click-time snapshot. The per-session pending map can hold a successor that
  // never rendered (e.g. a cross-tab-dismissed B is stored by
  // _rememberApprovalPending above and then suppressed by the early returns),
  // so the snapshot must reflect what the user is actually looking at here.
  if (_approvalDisplayedOwner) {
    _approvalDisplayedOwner.displayedKey = _approvalLogicalKey(sid, pending);
  }
  _approvalSignature = sig;
  // Show "1 of N" counter when multiple approvals are queued
  const counter = $("approvalCounter");
  if (counter) {
    if (pendingCount && pendingCount > 1) {
      counter.textContent = (typeof t === "function")
        ? t("approval_pending_count", pendingCount)
        : ("1 of " + pendingCount + " pending");
      counter.style.display = "";
    } else {
      counter.style.display = "none";
    }
  }
  if (!sameApproval) {
    _approvalVisibleSince = Date.now();
    _clearApprovalHideTimer();
    // A distinct approval must always render expanded — never inherit a prior
    // approval's collapsed state, which would hide its command + action buttons. (#3515)
    card.classList.remove("collapsed");
  }
  const responding = _approvalResponseMatches(sid, _approvalCurrentId);
  _setApprovalControlsDisabled(
    responding ? (_approvalResponding.controlChoice || _approvalResponding.choice) : null,
    responding,
  );
  _setPromptFlyoutHidden(card, false);
  card.classList.add("visible");
  _syncApprovalCollapseButton(card);
  _syncApprovalTranscriptSpace(card, {immediate: true});
  if (typeof applyLocaleToDOM === "function") applyLocaleToDOM();
  const onceBtn = $("approvalBtnOnce");
  if (onceBtn && document.activeElement !== $('msg')) {
    setTimeout(() => onceBtn.focus({preventScroll: true}), 50);
  }
  if (typeof syncTopbar === 'function') syncTopbar();
}

function _approvalDismissTarget(sid, owner) {
  // A dismissal recorded without the run/mirror owner would suppress a different
  // run's approval that shares the transport id space, which is the cross-owner
  // leak #7493 guards. Prefer the captured owner, whose id the reconcile already
  // adopted to the authoritative head on the same-logical path, then the pending
  // entry, and only then the bare id.
  if (owner) {
    return {
      approval_id: owner.approvalId,
      run_id: owner.runId,
      _gateway_mirror_token: owner.mirrorToken,
    };
  }
  const pendingEntry = _approvalPendingBySession.get(sid);
  if (pendingEntry && pendingEntry.pending) return pendingEntry.pending;
  return _approvalCurrentId ? {approval_id: _approvalCurrentId} : null;
}

async function dismissApprovalCard() {
  const sid = _approvalSessionId;
  const owner = _captureApprovalResponseOwner();
  // #7091: reconcile the dismiss target against the authoritative head so a
  // stale render-time transport id can't leave the X appearing to do nothing.
  const reconciled = await _reconcileApprovalToHead(owner);
  if (reconciled === "rerender") return;
  // Post-await ownership guard: the reconcile is an await, so a session switch
  // (or card change) during it must not let this dismissal hide or mark a
  // newer session's card. Fail closed when the owner is no longer current.
  if (owner && !_approvalResponseOwnerIsCurrent(owner)) return;
  // Dismiss exactly what the reconcile established as current. The bare
  // approval id is NOT enough (see _approvalDismissTarget).
  const dismissTarget = _approvalDismissTarget(sid, owner);
  if (dismissTarget) _markApprovalDismissed(sid, dismissTarget);
  // Keep the unresolved owner for authoritative resolution/replacement.
  // Local dismissal hides attention, not the server-owned prompt.
  if (typeof syncTopbar === 'function') syncTopbar();
  hideApprovalCard(true);
}

function _syncApprovalCollapseButton(card) {
  const collapse = $("approvalCollapse");
  if (!collapse || !card) return;
  const collapsed = card.classList.contains("collapsed");
  collapse.setAttribute("aria-expanded", collapsed ? "false" : "true");
  // Icon swap: chevron-down when expanded (click to collapse), chevron-up when collapsed (click to expand)
  const polyline = collapse.querySelector("svg polyline");
  if (polyline) polyline.setAttribute("points", collapsed ? "18 15 12 9 6 15" : "6 9 12 15 18 9");
  const label = collapsed ? "Expand approval" : "Collapse approval";
  collapse.setAttribute("aria-label", label);
  collapse.title = label;
}

function _approvalMessagesNearBottom(messages) {
  if (!messages) return false;
  return messages.scrollHeight - messages.scrollTop - messages.clientHeight < 150;
}

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
function _syncApprovalTranscriptSpace(card, opts) {
  opts = opts || {};
  const messages = $("messages");
  if (!messages) return;
  // Never yank a reader who scrolled away (sticky-unpin model): a viewport change as the card
  // opens (e.g. the memory-off notice collapsing) can bring them under the near-bottom threshold.
  const wasNearBottom = !(typeof _messageUserUnpinned !== 'undefined' && _messageUserUnpinned) && _approvalMessagesNearBottom(messages);
  if (!card || !card.classList.contains("visible")) {
    messages.classList.remove("approval-open");
    messages.classList.remove("approval-collapsed");
    messages.style.removeProperty("--approval-card-height");
    messages.style.removeProperty("--approval-dock-height");
    if (wasNearBottom) {
      // Glide to the new tail instead of an instant snap (same as the steer
      // indicator): the card closing changes the viewport height, and an instant
      // scrollToBottom() is a disorienting jump.
      if (typeof _smoothFollowBottom === "function") {
        _messageUserUnpinned = false; _scrollPinned = true; _nearBottomCount = 2;
        _smoothFollowBottom(messages);
      } else if (typeof scrollToBottom === "function" && typeof requestAnimationFrame === "function") {
        requestAnimationFrame(scrollToBottom);
      }
    }
    return;
  }
  const collapsed = card.classList.contains("collapsed");
  messages.classList.add("approval-open");
  messages.classList.toggle("approval-collapsed", collapsed);
// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
  const measure = () => {
    if (!card.classList.contains("visible")) return;
    const currentMessages = $("messages");
    if (!currentMessages) return;
    const currentCollapsed = card.classList.contains("collapsed");
    const currentUnpinned = typeof _messageUserUnpinned !== 'undefined' && _messageUserUnpinned;
    const currentPinned = typeof _scrollPinned === 'undefined' ? true : _scrollPinned;
    const recentIntent = typeof _recentNonMessageScrollIntent === "function" && _recentNonMessageScrollIntent();
    const currentNearBottom = !currentUnpinned && currentPinned && !recentIntent && _approvalMessagesNearBottom(currentMessages);
    const target = currentCollapsed ? card : (card.querySelector(".approval-inner") || card);
    const h = target && target.getBoundingClientRect().height;
    if (h > 0) {
      currentMessages.style.setProperty(currentCollapsed ? "--approval-dock-height" : "--approval-card-height", Math.ceil(h + 24) + "px");
    }
    if (currentNearBottom) {
      if (typeof _smoothFollowBottom === "function") {
        _messageUserUnpinned = false; _scrollPinned = true; _nearBottomCount = 2;
        _smoothFollowBottom(currentMessages);
      } else if (typeof scrollToBottom === "function") scrollToBottom();
    }
  };
  if (opts.immediate) measure();
  if (typeof requestAnimationFrame === "function") requestAnimationFrame(measure);
  setTimeout(measure, 420);
}

function _restoreFailedApprovalResponse(owner, errMsg) {
  const isCurrent = _approvalResponseOwnerIsCurrent(owner);
  _releaseApprovalResponseOwner(owner);
  if (!isCurrent) return;
  _setApprovalControlsDisabled(null, false);
  _renderPendingApprovalForActiveSession();
  if (typeof showToast === "function") showToast(errMsg, 5000);
  if (typeof setStatus === "function") setStatus(errMsg);
}

// A gateway-owned (mirror) approval whose gateway run has been retired cannot
// be answered: the server rejects it with `gateway_run_unavailable` (HTTP 409).
// We must NOT blindly clear the card here, because the head may have advanced
// to a successor (B) between our reconcile GET and this respond POST — clearing
// would hide B's live, still-actionable card. So re-fetch the head: if a
// successor is pending, re-render it and keep it actionable; only a true orphan
// (nothing pending) is cleared.
function _isGatewayUnavailableOrphan(owner, info) {
  if (!owner || !owner.mirrorToken || !info) return false;
  const code = String(info.code || "").toLowerCase();
  const text = String(info.error || info.message || "").toLowerCase();
  return code.indexOf("gateway_run_unavailable") === 0 ||
    text.indexOf("gateway_run_unavailable") >= 0 ||
    text.indexOf("active run is unavailable") >= 0;
}

async function _handleGatewayUnavailable(owner, errMsg) {
  const isCurrent = _approvalResponseOwnerIsCurrent(owner);
  _releaseApprovalResponseOwner(owner);
  if (!isCurrent) return false;
  _setApprovalControlsDisabled(null, false);
  let data = null;
  try {
    data = await api("/api/approval/pending?session_id=" + encodeURIComponent(owner.sid), {timeoutToast: false});
  } catch (_) {
    // Best-effort: cannot re-fetch the head; restore the local projection so a
    // successor is not lost, and let the poll re-sync.
    _renderPendingApprovalForActiveSession();
    return false;
  }
  const head = (data && data.pending) || null;
  if (head) {
    // A successor (or the same head) is pending: keep the card actionable.
    showApprovalForSession(owner.sid, head, (data && data.pending_count) || 1);
  } else if (
    !!(S.session && S.session.session_id === owner.sid) &&
    // True orphan: nothing pending, we are still on the owner's session, AND the
    // card still shows the captured approval. If a same-session successor B
    // rendered (SSE) while this re-fetch was in flight, `_approvalDisplayedOwner`
    // no longer matches the captured owner — a live successor is pending and must
    // not be cleared or hidden. Only a genuine orphan (same approval, nothing
    // pending) is cleared.
    _approvalOwnerIdentityMatches(_approvalDisplayedOwner, owner)
  ) {
    // True orphan: nothing pending and we are still on the owner's session.
    _clearApprovalPendingForSession(owner.sid);
    hideApprovalCard(true);
    if (typeof showToast === "function") showToast(errMsg, 5000);
  }
  return false;
}

function _applyApprovalYoloProjection(result, owner) {
  if (!result || typeof result.yolo_enabled !== "boolean") return;
  if (!owner || !owner.sid) return;
  _applyYoloState(owner.sid, result.yolo_enabled, {gen: owner.generation});
}

function toggleApprovalCardCollapsed(forceCollapsed) {
  const card = $("approvalCard");
  if (!card) return;
  const collapsed = typeof forceCollapsed === "boolean" ? forceCollapsed : !card.classList.contains("collapsed");
  card.classList.toggle("collapsed", collapsed);
  _syncApprovalCollapseButton(card);
  _syncApprovalTranscriptSpace(card, {immediate: true});
}

async function respondApproval(choice, options = {}) {
  const owner = options.owner || _captureApprovalResponseOwner();
  if (!_approvalResponseOwnerIsCurrent(owner)) return false;
  const {sid, approvalId} = owner;
  if (_approvalResponseMatches(sid, approvalId, owner.generation, owner)) return false;
  _approvalClearedOwner = null;
  _unmarkApprovalDismissed(sid, approvalId);
  const controlChoice = options.yolo ? "skipAll" : choice;
  _approvalResponding = {...owner, choice};
  _approvalResponding.controlChoice = controlChoice;
  _setApprovalControlsDisabled(controlChoice, true);
  // #7091: the card's transport approval_id can be stale at click time (the
  // chat-stream SSE producer and the 1.5s fallback poll both render the card,
  // and the server head may have advanced past what the last render wrote).
  // Reconcile against the authoritative head before POSTing so the first click
  // resolves instead of being burned by the #527 stale-id guard. Best-effort:
  // on fetch failure we fall back to the captured id and the server guard
  // remains the backstop.
  const reconciled = await _reconcileApprovalToHead(owner);
  if (reconciled === "rerender") {
    _releaseApprovalResponseOwner(owner);
    _setApprovalControlsDisabled(null, false);
    return false;
  }
  // Post-await ownership guard: the reconcile is an await, so the user can
  // switch sessions (or the card can change) while it is in flight. Never let
  // this click fire against a session the user has navigated away from; fail
  // closed. The post-POST check below stays as a belt-and-suspenders guard.
  if (!_approvalResponseOwnerIsCurrent(owner)) {
    _releaseApprovalResponseOwner(owner);
    _setApprovalControlsDisabled(null, false);
    return false;
  }
  try {
    // The reconcile may have advanced owner.approvalId to the head's transport
    // id; the POST must carry the authoritative value, not the stale capture.
    const approvalId = owner.approvalId;
    const result = await api("/api/approval/respond", {
      method: "POST",
      body: JSON.stringify({
        session_id: sid,
        choice,
        approval_id: approvalId,
        ...(owner.runId ? {run_id: owner.runId} : {}),
        ...(owner.mirrorToken ? {mirror_token: owner.mirrorToken} : {}),
        ...(options.yolo ? {yolo: true} : {}),
      })
    });
    if (!_approvalResponseOwnerIsCurrent(owner)) {
      _releaseApprovalResponseOwner(owner);
      return false;
    }
    if (result && result.ok) {
      _releaseApprovalResponseOwner(owner);
      if (options.yolo) _applyApprovalYoloProjection(result, owner);
      const pendingEntry = _approvalPendingBySession.get(sid);
      const pendingOwner = _approvalMirrorOwnerFor(sid, approvalId);
      const samePending = !!(
        pendingEntry &&
        pendingEntry.pending &&
        pendingEntry.pending.approval_id === approvalId &&
        pendingOwner.runId === owner.runId &&
        pendingOwner.mirrorToken === owner.mirrorToken
      );
      if (samePending) _clearApprovalPendingForSession(sid);
      _approvalSessionId = null;
      _approvalCurrentId = null;
      _approvalClearedOwner = owner;
      hideApprovalCard(true);
      if (result.stale_cleared) {
        void (async () => {
          if (!_approvalClearedOwnerMayRefresh(owner)) return;
          try {
            const data = await api("/api/approval/pending?session_id=" + encodeURIComponent(sid), {timeoutToast: false});
            if (!_approvalClearedOwnerMayRefresh(owner)) return;
            _approvalClearedOwner = null;
            if (data && data.pending) showApprovalForSession(sid, data.pending, data.pending_count || 1);
          } catch (_) {
            if (_approvalClearedOwner === owner) _approvalClearedOwner = null;
          }
        })();
      }
      if (options.yolo) showToast(t(_yoloEnabled ? 'yolo_enabled' : 'yolo_disabled'));
      return options.yolo ? result : true;
    }
    const errMsg = (result && result.error) || "Approval response not accepted.";
    // A retired gateway run cannot be answered; re-sync to the head so a live
    // successor stays actionable and only a true orphan is cleared.
    if (_isGatewayUnavailableOrphan(owner, result)) {
      await _handleGatewayUnavailable(owner, errMsg);
      return false;
    }
    _restoreFailedApprovalResponse(owner, errMsg);
    return false;
  } catch(e) {
    let errorPayload = null;
    if (e && typeof e.body === 'string') {
      try { errorPayload = JSON.parse(e.body); } catch (_) { /* non-JSON HTTP error */ }
    }
    const errMsg = (errorPayload && (errorPayload.error || errorPayload.message))
      || (e && e.message)
      || (t("approval_responding") + " failed");
    if (!_approvalResponseOwnerIsCurrent(owner)) {
      _releaseApprovalResponseOwner(owner);
      return false;
    }
    if (options.yolo) _applyApprovalYoloProjection(errorPayload, owner);
    // A retired gateway run cannot be answered; re-sync to the head so a live
    // successor stays actionable and only a true orphan is cleared.
    if (_isGatewayUnavailableOrphan(owner, errorPayload)) {
      await _handleGatewayUnavailable(owner, errMsg);
      return false;
    }
    _restoreFailedApprovalResponse(owner, errMsg);
    return false;
  }
}

// ── #7091: reconcile the card's transport id against the server head ─────────
// The approval card's `approval_id` is written by whichever producer rendered
// last (the chat-stream SSE 'approval' event or the 1.5s fallback poll). If the
// server head advanced between render and click, the card holds a stale
// transport id and the click is rejected by the #527 stale-id guard. We cannot
// fix that by blindly trusting the head: in the queued case the user may still
// be looking at approval A after the server advanced to approval B, and
// auto-transferring the click to B would approve a command the user never
// selected. So we reconcile by LOGICAL identity — everything the user can see
// plus the request/run/mirror ownership fields, minus the volatile
// `approval_id` — and only adopt the head's id when it proves to be the same
// approval the card is showing.
//
// Content is NOT identity: two queued approvals can share the command,
// description and patterns (an identical retried command), and the core stamps
// exactly one stable `request_id` per `_ApprovalEntry`. Without that stable
// identity a content-only match would let a click on A adopt B's transport id
// and answer the approval the user never saw (#7144 r6). So the key requires a
// non-empty stable identity — the `request_id`, or the gateway producer token
// (run id + mirror token) — and returns null when neither is available, which
// makes `_reconcileApprovalToHead` fail closed (re-render, no POST).
function _approvalLogicalKey(sid, pending) {
  if (!sid || !pending) return null;
  const keys = pending.pattern_keys || (pending.pattern_key ? [pending.pattern_key] : []);
  const desc = (pending.description || "") + (keys.length ? " [" + keys.join(", ") + "]" : "");
  const requestId = String(pending.request_id || "").trim();
  const runId = String(pending.run_id || "").trim();
  const mirrorToken = String(pending._gateway_mirror_token || "").trim();
  if (!requestId && !(runId && mirrorToken)) return null;
  return JSON.stringify({
    sid,
    desc,
    cmd: pending.command || "",
    request_id: requestId,
    run_id: runId,
    mirror_token: mirrorToken,
  });
}

// Reconcile the visible card against the server-authoritative head for the
// session. Returns:
//   'same'        — the head is the same logical approval as the card (or
//                   nothing is pending, or the head cannot be identified): the
//                   caller may act. When the transport id advanced, the card
//                   state and `owner.approvalId` are updated to the head's id
//                   so the click completes once.
//   'rerender'    — the head is a DIFFERENT logical approval, or the card
//                   cannot be proven to be the same one (no stable identity):
//                   the card has been re-rendered to the head (or hidden when
//                   the head was already dismissed) and the caller MUST NOT
//                   act; a fresh deliberate click is required.
//   'unavailable' — the best-effort /api/approval/pending fetch failed; the
//                   caller falls back to the captured id (the #527 server
//                   guard remains the backstop).
async function _reconcileApprovalToHead(owner) {
  const sid = owner ? owner.sid : _approvalSessionId;
  if (!sid) return "unavailable";
  let data = null;
  try {
    data = await api("/api/approval/pending?session_id=" + encodeURIComponent(sid), {timeoutToast: false});
  } catch (_) {
    return "unavailable";
  }
  const head = (data && data.pending) || null;
  const count = (data && data.pending_count) || 1;
  // The fetch is an await, so the user may have switched sessions while it ran.
  // Never mutate or hide a different session's card here. The caller's own
  // post-await ownership check still bails on a switch, but this keeps the
  // reconcile from writing the wrong globals (or hiding the new session's card)
  // before that check runs.
  const stillOnSession = !!(S.session && S.session.session_id === sid);
  // No pending head: the local path resolves an orphan with {ok:true,
  // stale_cleared}, so the caller still submits and the server guard decides.
  // A mirror-owned respond is NOT cleared here even without a local head,
  // because the gateway is authoritative and the respond can still succeed
  // (the retired-run case is cleared in the respond failure path).
  if (!head) return "same";
  // Same transport id: the visible card and the head are literally the same
  // queue entry, so no stable identity is needed to prove it. This keeps
  // id-less entries actionable — the server mints `gwlocal-mirrorless:<hex>`
  // for the raw `_pending` shape, which carries no `request_id` and no
  // producer token, and failing closed on it would make the card unanswerable.
  const displayedId = owner ? owner.approvalId : _approvalCurrentId;
  if (head.approval_id && displayedId && head.approval_id === displayedId) return "same";
  const headKey = _approvalLogicalKey(sid, head);
  const pendingEntry = _approvalPendingBySession.get(sid);
  // Compare the head against the captured RENDER-time key when an owner was
  // captured. Never fall back to the mutable map in that case, even when the
  // captured key is null (fail closed -> rerender): the map can hold a
  // successor that never rendered. The map is only a fallback for callers
  // that did not capture an owner.
  let displayedKey = null;
  if (owner && owner.displayedKey) {
    displayedKey = owner.displayedKey;
  } else if (!owner) {
    displayedKey = _approvalLogicalKey(sid, pendingEntry && pendingEntry.pending);
  }
  const sameLogical = !!(headKey && head.approval_id && displayedKey && headKey === displayedKey);
  if (sameLogical) {
    // Only adopt when we are still on the reconcile's session AND the original
    // owner is still current (the visible card did not change under the await).
    // Otherwise the head matches the snapshot but a newer render owns the card;
    // fail closed and require a fresh deliberate click.
    if (stillOnSession && (!owner || _approvalResponseOwnerIsCurrent(owner))) {
      const currentId = owner ? owner.approvalId : _approvalCurrentId;
      if (head.approval_id !== currentId) {
        _approvalCurrentId = head.approval_id;
        if (_approvalDisplayedOwner) {
          _approvalDisplayedOwner = {..._approvalDisplayedOwner, approvalId: head.approval_id};
        }
        if (owner) owner.approvalId = head.approval_id;
        if (_approvalResponding) _approvalResponding.approvalId = head.approval_id;
        if (pendingEntry && pendingEntry.pending) {
          pendingEntry.pending = {...pendingEntry.pending, ...head};
        }
      }
    }
    return "same";
  }
  // Different logical approval — never auto-transfer the click. Re-render the
  // authoritative head and require a fresh deliberate click; if the head was
  // already dismissed the render is suppressed and the stale card is hidden.
  showApprovalForSession(sid, head, count);
  // Only hide if we are still on the reconcile's session. After a session
  // switch, _approvalCurrentId belongs to the NEW session, so an unguarded
  // hide would hide that session's card.
  if (stillOnSession && _approvalCurrentId !== head.approval_id) hideApprovalCard(true);
  return "rerender";
}

function startApprovalPolling(sid) {
  stopApprovalPolling();
  _approvalPollingSessionId = sid || null;

  // Use HTTP polling instead of SSE to avoid browser connection pool exhaustion.
  // Browsers limit to 6 concurrent HTTP connections per origin over HTTP/1.1.
  // With 6 persistent SSE streams (sessions/events, gateway/stream,
  // session/stream, approval/stream, clarify/stream, chat/stream), the pool
  // fills and all fetch() requests queue indefinitely. The server responds
  // normally (curl works), but the browser has no available sockets.
  //
  // This was introduced in v0.51.340 when /api/session/stream was added as
  // the 6th persistent SSE connection. Until we multiplex streams or serve
  // SSE from a separate origin, use HTTP polling to free 2 connection slots.
  // (1.5-second interval, acceptable tradeoff)
  _startApprovalFallbackPoll(sid);
}

let _approvalEventSource = null;
let _approvalSSEHealthTimer = null;
let _approvalPollingSessionId = null;
// Session whose poller stopped on a profile-mismatch 409; re-armed on focus/visibility.
let _approvalProfilePausedSessionId = null;
// Bumped on every focus/visibility return. A mismatch 409 for a request that began before
// the latest return may predate a cookie switch-back, so it earns one retry before pausing.
let _promptPollerFocusEpoch = 0;

function _startApprovalFallbackPoll(sid) {
  _approvalProfilePausedSessionId = null;
  // Run one tick immediately so a session already blocked on a pending approval
  // shows its card instantly (the removed SSE 'initial' event used to do this);
  // then poll on the 1500ms cadence. (#3913 SHOULD-FIX)
  const _tick = async () => {
    if (_approvalPollingSessionMissingOrMismatched(sid)) {
      stopApprovalPolling(); _hideApprovalCardIfOwner(sid, true); return;
    }
    if (_approvalFallbackPollInFlight) return;
    _approvalFallbackPollInFlight = true;
    const focusEpoch = _promptPollerFocusEpoch;
    try {
      const generation = _approvalPromptGeneration(sid);
      const data = await api("/api/approval/pending?session_id=" + encodeURIComponent(sid),{timeoutToast:false});
      if (_approvalPollingSessionMissingOrMismatched(sid) || _approvalPromptGeneration(sid) !== generation) return;
      if (data.pending) { showApprovalForSession(sid, data.pending, data.pending_count||1); }
      else if (!_approvalPollingSessionMissingOrMismatched(sid)) {
        const _resolvedEntry = _approvalPendingBySession.get(sid);
        _clearApprovalPendingForSession(sid);
        const _resolvedId = _resolvedEntry && _resolvedEntry.pending && _resolvedEntry.pending.approval_id;
        if (_resolvedId) _unmarkApprovalDismissed(sid, _resolvedId);
        _hideApprovalCardIfOwner(sid);
        if (!S.busy) {
          stopApprovalPollingForSession(sid);
        }
      }
    } catch(e) {
      // Another profile owns this session now (e.g. a different tab switched the shared
      // profile cookie): every further poll would 409, so stop and leave the card as-is.
      // Only this poller may stop itself: a late 409 from a replaced poller must not kill its successor.
      if (typeof _sessionProfileMismatchFromError === 'function' && _sessionProfileMismatchFromError(e)
          && _approvalPollTimer === pollTimer) {
        // Focus returned mid-request: the cookie may be back, so retry once (after finally).
        if (focusEpoch !== _promptPollerFocusEpoch) queueMicrotask(_tick);
        else { stopApprovalPolling(); _approvalProfilePausedSessionId = sid; }
      }
    }
    finally { if (_approvalPollTimer === pollTimer) _approvalFallbackPollInFlight = false; }
  };
  const pollTimer = _approvalPollTimer = setInterval(_tick, 1500);  // matches the v0.50.247 polling cadence so degraded-mode users see the same responsiveness
  _tick();
}

function stopApprovalPollingForSession(sid) {
  if(sid && _approvalPollingSessionId && _approvalPollingSessionId!==sid) return;
  stopApprovalPolling();
}

function stopApprovalPolling() {
  if (_approvalPollTimer) { clearInterval(_approvalPollTimer); _approvalPollTimer = null; }
  if (_approvalEventSource) { try { if(_approvalEventSource.readyState!==2)_approvalEventSource.close(); } catch(_){} _approvalEventSource = null; }
  if (_approvalSSEHealthTimer) { clearInterval(_approvalSSEHealthTimer); _approvalSSEHealthTimer = null; }
  _approvalFallbackPollInFlight = false;
  _approvalPollingSessionId = null;
}

// ── Session-scoped SSE stream (Option X) ──────────────────────────────────
// Long-lived EventSource bound to /api/session/stream?session_id=<sid>.
// Lives across agent turns (unlike the per-turn /api/chat/stream which is
// torn down at end-of-turn). Carries bg_task_complete events fired while no
// turn is active — the architectural fix for the notify_on_complete wakeup
// gap that #2242 + #2279 papered over.
//
// Lifecycle: opened on session mount (loadSession / newSession), closed on
// session switch / unmount. The browser closes it implicitly on tab close
// (server detects disconnect via the SSE read-loop and unsubscribes).
let _sessionEventSource = null;
let _sessionStreamSessionId = null;
let _sessionStreamReconnectTimer = null;
// Holds the session id across a hidden-tab close so the visibility handler can
// reopen the per-session SSE on re-show (stopSessionStream nulls _sessionStreamSessionId).
let _sessionStreamHiddenSid = null;
// Hidden-tab active-stream poll (Defect B continuation): while the tab is
// hidden we do NOT hold the persistent per-session SSE open (connection-pool
// budget — see #3992/#4151). But a server-initiated turn (self-wake / cron /
// restart hook) fans `server_turn_started` onto that channel, so a hidden tab
// would miss it and only reconcile on the next interaction ("过了15秒没弹出来").
// Bridge the gap with a lightweight poll of /api/session/status (a single
// short-lived GET, NOT a held connection) that attaches the live renderer when
// it sees an active_stream_id. Cleared on re-show (the real SSE takes over) and
// on session switch.
let _sessionStreamHiddenPollTimer = null;
let _sessionStreamHiddenPollSid = null;
// Bounded-retry budget for the hidden poll's "attach returned false → keep
// polling" path (PR #5266 follow-up gate). A never-current pane (multi-pane:
// another session stays on screen) would otherwise poll /api/session/status
// every 6s forever. Cap the consecutive-false retries per (sid, streamId); once
// the budget is exhausted, stop the hidden poll and rely on the normal
// session-switch / loadSession / visible-tab SSE to reattach later.
let _sessionStreamHiddenPollFalseStreamId = null;
let _sessionStreamHiddenPollFalseCount = 0;
const _SESSION_STREAM_HIDDEN_POLL_MAX_FALSE = 20; // ~2 min at the 6s cadence

// Attach the existing chat-stream renderer to a server-created stream. Shared
// by the `server_turn_started` SSE handler (visible tab) and the hidden-tab
// active-stream poll. Idempotent per (sid, streamId): bails if this tab is
// already rendering that stream. `recovered` routes through the reconnecting
// (replay) path so the renderer rebuilds from the run journal mid-flight.
//
// Returns true when this tab is now responsible for rendering the stream
// (either the renderer was attached, OR a renderer was already attached to
// the same (sid,streamId) — both are "stream is in good hands"). Returns
// false when the attach was NOT consummated — sid not on screen (multi-pane:
// the active pane is a different session) or input invalid or thrown — so
// the hidden-tab poll caller can keep polling and try again on a later tick
// (e.g. once the user switches the pane back to `sid`). Without this
// signal, a poll that fires while another session is in the current pane
// would attach nothing AND stop polling, leaving the turn invisible until
// the next user interaction.
function _attachServerInitiatedStream(sid, streamId, recovered) {
  let handedOff = false;
  try {
    streamId = String(streamId || '');
    if (!streamId) return false;
    const isCurrent = (typeof _isSessionCurrentPane === 'function')
      ? _isSessionCurrentPane(sid)
      : (S.session && S.session.session_id === sid);
    // Multi-pane edge: caller's sid is not the active pane. Don't attach to
    // a different pane's UI; tell the poll to keep trying.
    if (!isCurrent) return false;
    // Already rendering this exact stream — treat as success so the poll
    // stops cleanly (renderer owns the stream from here).
    if (S.activeStreamId === streamId) return true;
    const existingLive = (typeof LIVE_STREAMS !== 'undefined') ? LIVE_STREAMS[sid] : null;
    if (existingLive && existingLive.streamId === streamId) return true;
    S.busy = true;
    S.activeStreamId = streamId;
    if (S.session && S.session.session_id === sid) {
      S.session.active_stream_id = streamId;
      if (!S.session.pending_started_at) S.session.pending_started_at = Date.now()/1000;
    }
    if (typeof ensureLiveWorklogShell === 'function') ensureLiveWorklogShell();
    else if (typeof appendThinking === 'function') appendThinking();
    if (typeof updateSendBtn === 'function') updateSendBtn();
    if (typeof setComposerStatus === 'function') setComposerStatus('');
    if (typeof syncTopbar === 'function') syncTopbar();
    if (typeof startApprovalPolling === 'function') startApprovalPolling(sid);
    if (typeof startClarifyPolling === 'function') startClarifyPolling(sid);
    if (typeof attachLiveStream === 'function') {
      attachLiveStream(
        sid, streamId,
        (S.session && S.session.pending_attachments) || [],
        recovered ? {reconnecting: true} : {},
      );
      // The renderer now owns the stream. Any failure AFTER this point (e.g. a
      // post-attach UI refresh throwing) is NOT an attach failure — the stream is
      // in good hands, so the caller must not be told to keep polling/retrying.
      handedOff = true;
    }
    if (typeof renderSessionList === 'function') void renderSessionList();
    return true;
  } catch (_) {
    try { console.error('hidden-tab server-initiated attach failed', _); } catch (_e) {}
    // If the stream was already handed to the renderer, the attach DID succeed;
    // a later UI-refresh throw must not be reported as failure (would make the
    // poll keep retrying an already-attached stream).
    if (handedOff) return true;
    // Otherwise the attach threw mid-setup, leaving partial state (S.busy /
    // S.activeStreamId / S.session.active_stream_id were set before the DOM
    // calls). Clear it so the next hidden-poll tick doesn't see a stale
    // activeStreamId, exit early as "already attached", and wedge the turn
    // invisible with the composer stuck busy. Only clear when THIS pane/session
    // still owns the sid/streamId we were attaching (don't stomp a newer stream
    // that a concurrent path may have started).
    try {
      const stillOurs = (S.session && S.session.session_id === sid) &&
        (S.activeStreamId === streamId || (S.session && S.session.active_stream_id === streamId));
      if (stillOurs) {
        S.busy = false;
        S.activeStreamId = null;
        if (S.session) S.session.active_stream_id = null;
        if (typeof updateSendBtn === 'function') updateSendBtn();
        if (typeof syncTopbar === 'function') syncTopbar();
        if (typeof renderSessionList === 'function') void renderSessionList();
      }
    } catch (_e2) {}
    return false;
  }
}

// Poll /api/session/status (~6s) for an active stream while the tab is hidden.
// One short GET per tick — does not consume a persistent connection-pool slot.
// On hit, attach via the reconnecting/replay path (the turn is already
// mid-flight) and stop polling; the renderer owns it from here.
function _startHiddenActiveStreamPoll(sid) {
  if (!sid) return;
  _stopHiddenActiveStreamPoll();
  _sessionStreamHiddenPollSid = sid;
  let notFoundCount = 0;
  let pollTimer = null;
  const ownsPoll = () => _sessionStreamHiddenPollSid === sid &&
    _sessionStreamHiddenPollTimer === pollTimer;
  const tick = () => {
    // A queued tick/response must not mutate a replacement, even for the same sid.
    if (!ownsPoll()) return;
    // Stop conditions: tab became visible (real SSE takes over), session
    // switched, or we're already rendering a stream.
    if (typeof document !== 'undefined' && !document.hidden) { _stopHiddenActiveStreamPoll(); return; }
    if (S.activeStreamId) return; // already rendering; wait it out
    try {
      fetch(_apiUrl('api/session/status?session_id=' + encodeURIComponent(sid)), {credentials: 'same-origin'})
        .then(r => {
          if (!ownsPoll()) return null;
          if (r && r.status === 404) {
            // Profile visibility also returns 404. Bound repeated misses, but
            // retain the resume owner so a profile flip back can self-heal.
            if (++notFoundCount >= 3) _stopHiddenActiveStreamPoll();
            return null;
          }
          notFoundCount = 0;
          if (r && r.status === 410) {
            if (_sessionStreamHiddenSid === sid) _sessionStreamHiddenSid = null;
            _stopHiddenActiveStreamPoll();
            return null;
          }
          return r && r.ok ? r.json() : null;
        })
        .then(d => {
          if (!d || !ownsPoll()) return;
          const streamId = d.active_stream_id;
          if (streamId && S.activeStreamId !== String(streamId)) {
            // Server-initiated turn in flight while hidden → attach as replay.
            // Only stop polling when the attach actually consummated. In the
            // multi-pane edge where the active pane is a different session,
            // _attachServerInitiatedStream returns false (sid not on screen), so
            // we keep polling and re-try on a later tick — e.g. once the user
            // switches the active pane back to `sid`, or by then the turn has
            // finished and status returns active_stream_id=null naturally.
            const streamKey = String(streamId);
            // Reset the bounded-retry budget whenever the stream id changes (a new
            // server-initiated turn deserves a fresh set of retries).
            if (_sessionStreamHiddenPollFalseStreamId !== streamKey) {
              _sessionStreamHiddenPollFalseStreamId = streamKey;
              _sessionStreamHiddenPollFalseCount = 0;
            }
            const attached = _attachServerInitiatedStream(sid, streamId, true);
            if (attached) {
              _stopHiddenActiveStreamPoll();
            } else {
              // Bounded give-up: a never-current pane would poll forever otherwise.
              // Count consecutive false attaches for this stream id; once the
              // budget is spent, stop the hidden poll. A later session-switch /
              // loadSession / visible-tab SSE will reattach if the turn is still
              // live by then.
              _sessionStreamHiddenPollFalseCount += 1;
              if (_sessionStreamHiddenPollFalseCount >= _SESSION_STREAM_HIDDEN_POLL_MAX_FALSE) {
                _stopHiddenActiveStreamPoll();
              }
            }
          }
        })
        .catch(() => { notFoundCount = 0; });
    } catch (_) { notFoundCount = 0; }
  };
  pollTimer = setInterval(tick, 6000);
  _sessionStreamHiddenPollTimer = pollTimer;
  // Fire one immediately so a turn already running when we go hidden is caught
  // without waiting a full interval.
  tick();
}

function _stopHiddenActiveStreamPoll() {
  if (_sessionStreamHiddenPollTimer) { clearInterval(_sessionStreamHiddenPollTimer); _sessionStreamHiddenPollTimer = null; }
  _sessionStreamHiddenPollSid = null;
  // Reset the bounded-retry budget so a fresh poll never inherits a stale count.
  _sessionStreamHiddenPollFalseStreamId = null;
  _sessionStreamHiddenPollFalseCount = 0;
}

function _chatStreamActiveForSession(sid) {
  if (!sid) return false;
  if (typeof LIVE_STREAMS !== 'undefined' && LIVE_STREAMS[sid]) return true;
  return !!(
    S &&
    S.session &&
    S.session.session_id === sid &&
    S.activeStreamId
  );
}

function _suspendSessionStreamForLiveChat(sid) {
  if (!sid) return;
  if (_sessionStreamSessionId !== sid) return;
  _sessionStreamHiddenSid = sid;
  stopSessionStream();
}

function _resumeSessionStreamAfterLiveChat(sid) {
  if (!sid) return;
  setTimeout(() => {
    if (!S || !S.session || S.session.session_id !== sid) return;
    if (_chatStreamActiveForSession(sid)) return;
    _sessionStreamHiddenSid = null;
    startSessionStream(sid);
  }, 0);
}

function startSessionStream(sid) {
  if (!sid) return;
  // Already on this session? No-op (loadSession is a no-op when re-selecting
  // the same session; this defends against external re-callers).
  if (_sessionStreamSessionId === sid && _sessionEventSource) return;
  // While the visible conversation has a live token stream, /api/chat/stream
  // already carries bg_task_complete and terminal events for this turn. Keeping
  // /api/session/stream open at the same time burns one of Chrome's six
  // same-origin HTTP/1.1 sockets and can starve ordinary /api/session fetches.
  if (_chatStreamActiveForSession(sid)) {
    _sessionStreamHiddenSid = sid;
    return;
  }
  stopSessionStream();
  _sessionStreamSessionId = sid;
  // Visibility hook (install once) — mirror ensureSessionEventsSSE() pattern.
  // Capture the active session id into a dedicated var BEFORE closing, because
  // stopSessionStream() nulls _sessionStreamSessionId — so the reopen path can't
  // rely on it (that was the bug: the stream never reopened on tab re-show).
  if (typeof document !== 'undefined' && !document._hermesSessionStreamVisibilityHook) {
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        _sessionStreamHiddenSid = _sessionStreamSessionId;
        stopSessionStream();
        // Tab went to background: don't hold the SSE, but bridge
        // server-initiated turns (self-wake / cron / restart) with the
        // lightweight status poll so they still render without interaction.
        // (stopSessionStream cleared any prior poll; start a fresh one for the
        // session we just hid.)
        if (_sessionStreamHiddenSid) _startHiddenActiveStreamPoll(_sessionStreamHiddenSid);
      } else if (_sessionStreamHiddenSid) {
        const resumeSid = _sessionStreamHiddenSid;
        _sessionStreamHiddenSid = null;
        void startSessionStream(resumeSid);
      }
    });
    document._hermesSessionStreamVisibilityHook = true;
  }
  // Don't open when tab is hidden — saves connection pool slots. Preserve the
  // pending session id so the visibility handler reopens it on re-show (a session
  // loaded/restored while the tab is already hidden must still reattach).
  if (typeof document !== 'undefined' && document.hidden) {
    _sessionStreamHiddenSid = sid;
    // Don't hold the SSE open while hidden, but DO bridge server-initiated
    // turns (self-wake / cron / restart) with a lightweight status poll so the
    // turn renders without waiting for the user to interact.
    _startHiddenActiveStreamPoll(sid);
    return;
  }
  // Tab is visible — the real SSE owns live-view; ensure no stale hidden poll.
  _stopHiddenActiveStreamPoll();
  try {
    // Report our last-known message_count so the server's on-subscribe
    // self-heal can detect a server-initiated turn (self-wake / cron / restart)
    // that started AND finished entirely inside an SSE gap — the fire-and-forget
    // `server_turn_started` was missed AND the run already cleared from
    // ACTIVE_RUNS by the time we reconnect, so the `server_turn_started` replay
    // finds nothing. When the server is ahead of this count it emits a
    // `session-updated` frame (handled below) and we incrementally sync. Use the
    // session's full message_count (same basis the server persists), NOT
    // S.messages.length, which is only the rendered tail window for long
    // sessions and would false-trigger a reload on every reconnect.
    let _knownCount = '';
    try {
      if (S.session && S.session.session_id === sid && Number.isFinite(Number(S.session.message_count))) {
        _knownCount = String(Number(S.session.message_count));
      }
    } catch (_) {}
    const _streamUrl = 'api/session/stream?session_id=' + encodeURIComponent(sid)
      + (_knownCount !== '' ? '&known_count=' + encodeURIComponent(_knownCount) : '');
    const es = new EventSource(_apiUrl(_streamUrl));
    _sessionEventSource = es;
    es.addEventListener('initial', () => { /* connection confirmed */ });
    es.addEventListener('bg_task_complete', e => {
      // Shared handler — same dedupe set as the in-turn STREAMS path.
      if (typeof _handleBgTaskCompleteEvent === 'function') {
        _handleBgTaskCompleteEvent(e, sid, {source: 'session'});
      }
    });
    // ── Visible-tab self-heal: a server-initiated turn finished during an SSE
    // gap ─────────────────────────────────────────────────────────────────
    // Distinct from `server_turn_started` (which attaches a LIVE stream): this
    // frame fires when the server detected, at our (re)subscribe, that a turn
    // started AND finished while our EventSource was momentarily down (so we
    // missed the live broadcast and the run already cleared). The turn is
    // persisted but our transcript is stale and there is NO live stream left to
    // attach. Incrementally sync via the SAME swap-in-place path #5189 uses for
    // the hidden-tab return (loadSession force + keepStaleUntilLoaded): the new
    // transcript replaces the old in a single render frame — NO clear+refetch,
    // so the #5177/#5189 blank-gap "jump" is not reintroduced.
    // #6999: focusing a backgrounded tab also fires the visibility-recovery
    // probe in sessions.js (refreshActiveSessionIfExternallyUpdated), which
    // holds the shared _activeSessionExternalRefreshInFlight guard while it
    // probes + force-reloads this same session. This handler honors that guard
    // so the two paths never start two concurrent loadSession(force) calls
    // (double full-transcript fetch + double renderMessages pass = the OOM
    // pattern on long sessions). The probe side carries its own
    // _loadingSessionId guard; loadSession() keeps its legitimate
    // newest-wins supersede semantics untouched.
    // #6999 re-gate: while the probe owns the guard, frames are COALESCED via
    // _coalesceSessionUpdatedWhileRefreshHeld — the max announced count is
    // latched per SID and the owner's finally runs ONE guarded follow-up when
    // local state is still behind (a bare return dropped the update; production
    // does not guarantee a second event).
    es.addEventListener('session-updated', e => {
      try {
        const d = JSON.parse(e.data || '{}');
        const evSid = d.session_id || sid;
        if (evSid !== sid) return;
        // Only act when this session is the one on screen and we're idle (no
        // live turn rendering — that path owns its own message updates).
        const isCurrent = (typeof _isSessionCurrentPane === 'function')
          ? _isSessionCurrentPane(sid)
          : (S.session && S.session.session_id === sid);
        if (!isCurrent) return;
        if (S.activeStreamId) return;
        const serverCount = Number(d.message_count);
        if (typeof _coalesceSessionUpdatedWhileRefreshHeld === 'function' && _coalesceSessionUpdatedWhileRefreshHeld(sid, serverCount)) return;
        // Re-check against our CURRENT known count — a concurrent load may have
        // already caught us up between the server's emit and now.
        const localCount = (S.session && S.session.session_id === sid && Number.isFinite(Number(S.session.message_count)))
          ? Number(S.session.message_count)
          : (Array.isArray(S.messages) ? S.messages.length : 0);
        if (!Number.isFinite(serverCount) || serverCount <= localCount) return;
        if (typeof loadSession === 'function') {
          void loadSession(sid, {force: true, externalRefreshReason: 'session-updated', keepStaleUntilLoaded: true});
        }
      } catch (_) {}
    });
    // ── Defect B: live-view of server-initiated (Option Z) turns ──────────
    // The drain thread starts the wakeup turn server-side and the server
    // fans a `server_turn_started` {stream_id} frame onto this per-session
    // channel. No browser POSTed /api/chat/start, so nothing is attached to
    // that STREAMS[stream_id] yet. Attach the EXISTING chat-stream renderer
    // (attachLiveStream — the exact path /api/chat/start uses) to the
    // server-created stream so the open tab renders the turn live. Reuses
    // the one renderer; does NOT hand-roll a second one.
    es.addEventListener('server_turn_started', e => {
      try {
        const d = JSON.parse(e.data || '{}');
        const evSid = d.session_id || sid;
        const streamId = String(d.stream_id || '');
        if (!streamId || evSid !== sid) return;
        // `recovered` marks an on-subscribe replay from the server: the tab
        // (re)connected to /api/session/stream AFTER the original
        // fire-and-forget server_turn_started had already been broadcast, so
        // the live stream is mid-flight. Attach via the reconnecting (replay)
        // path so the renderer rebuilds from the run journal instead of
        // expecting token 0 (which would render a truncated turn). A fresh
        // (non-recovered) frame still attaches from the first token.
        const recovered = !!d.recovered;
        // Only drive the renderer when this session is the one on screen.
        const isCurrent = (typeof _isSessionCurrentPane === 'function')
          ? _isSessionCurrentPane(sid)
          : (S.session && S.session.session_id === sid);
        if (!isCurrent) return;
        // A turn is already rendering in this tab (user-initiated, or we
        // already attached to this very stream). attachLiveStream is
        // idempotent per (sid, streamId); bail if we're already on it.
        if (S.activeStreamId === streamId) return;
        const existingLive = (typeof LIVE_STREAMS !== 'undefined') ? LIVE_STREAMS[sid] : null;
        if (existingLive && existingLive.streamId === streamId) return;
        // Mirror the loadSession reattach setup. For a fresh frame the turn
        // renders from its first token; for a recovered (replay) frame
        // attachLiveStream reconstructs the in-progress stream.
        S.busy = true;
        S.activeStreamId = streamId;
        if (S.session && S.session.session_id === sid) {
          S.session.active_stream_id = streamId;
          if (typeof d.pending_started_at === 'number') S.session.pending_started_at = d.pending_started_at;
          else if (!S.session.pending_started_at) S.session.pending_started_at = Date.now()/1000;
        }
        if (typeof ensureLiveWorklogShell === 'function') ensureLiveWorklogShell();
        else if (typeof appendThinking === 'function') appendThinking();
        if (typeof updateSendBtn === 'function') updateSendBtn();
        if (typeof setComposerStatus === 'function') setComposerStatus('');
        if (typeof syncTopbar === 'function') syncTopbar();
        if (typeof startApprovalPolling === 'function') startApprovalPolling(sid);
        if (typeof startClarifyPolling === 'function') startClarifyPolling(sid);
        if (typeof attachLiveStream === 'function') {
          attachLiveStream(
            sid, streamId,
            (S.session && S.session.pending_attachments) || [],
            recovered ? {reconnecting: true} : {},
          );
        }
        if (typeof renderSessionList === 'function') void renderSessionList();
      } catch (_) {}
    });
    es.onerror = () => {
      // Browser already auto-reconnects EventSource on most transient
      // failures. We only intervene if the connection has been closed for
      // good (readyState === 2) — schedule a one-shot re-open after 5s.
      if (es.readyState === 2 && _sessionStreamSessionId === sid) {
        if (_sessionStreamReconnectTimer) clearTimeout(_sessionStreamReconnectTimer);
        // The CLOSED EventSource (readyState === 2) will never reconnect on
        // its own, and startSessionStream's top guard
        // (`_sessionStreamSessionId === sid && _sessionEventSource`) would
        // short-circuit the re-open while this dead object is still pinned.
        // Drop our reference (and close it for good measure) so the timer's
        // startSessionStream() reaches stopSessionStream() and builds a FRESH
        // EventSource instead of reusing the closed one. Only clear if `es`
        // is still the active source — a newer connection may have replaced
        // it in the interim (stale onerror from a superseded stream), in
        // which case we must not stomp the live one.
        if (_sessionEventSource === es) {
          try { if(es.readyState!==2)es.close(); } catch (_) {}
          _sessionEventSource = null;
        }
        _sessionStreamReconnectTimer = setTimeout(() => {
          _sessionStreamReconnectTimer = null;
          if (_sessionStreamSessionId === sid) startSessionStream(sid);
        }, 5000);
      }
    };
  } catch(_) {
    // EventSource ctor threw — silently disabled; the in-turn STREAMS path
    // still works for events that fire during an active turn.
    _sessionEventSource = null;
  }
}

function stopSessionStream() {
  if (_sessionStreamReconnectTimer) { clearTimeout(_sessionStreamReconnectTimer); _sessionStreamReconnectTimer = null; }
  _stopHiddenActiveStreamPoll();
  if (_sessionEventSource) {
    try { if(_sessionEventSource.readyState!==2)_sessionEventSource.close(); } catch(_){}
    _sessionEventSource = null;
  }
  _sessionStreamSessionId = null;
}

// Shared bg_task_complete handler — invoked from BOTH the in-turn STREAMS
// channel (legacy path, still kept as defense-in-depth) AND the session-
// scoped channel (Option X primary path). Dedupes by (session_id, event_id)
// via the Map+TTL ring buffer declared at the top of this module.
// Events without `event_id` are ignored — the server contract guarantees one
// on every completion emit, so a missing key signals a malformed or replayed
// payload we should not surface or ack.
// PR (c) UX surface: post-dedupe the handler marks the session viewed (when
// the session pane is current and the doc is visible+focused), then runs the
// T4 drop-when-focused gate; only out-of-focus or off-pane completions spawn
// a toast. The diagnostic ack POST still fires for both focused and
// unfocused viewers so the server receives the delivery/cleanup signal;
// the focus gate suppresses UI noise only.
function _handleBgTaskCompleteEvent(e, expectedSid, opts) {
  try {
    const d = JSON.parse(e.data || '{}');
    const sid = d.session_id || expectedSid;
    if (sid !== expectedSid) return;
    const evt_id = d.event_id ? String(d.event_id) : '';
    if (!evt_id) return;  // server contract requires event_id; ignore otherwise
    if (_bgTaskCompleteRingBufferAdd(sid, evt_id)) return;  // duplicate
    const pid = String(d.task_id || '');
    const _viewed = typeof _isSessionActivelyViewed === 'function' && _isSessionActivelyViewed(sid);
    if (_viewed) {
      try { _markSessionViewed(sid, (S&&S.session&&S.session.session_id===sid)?(S.session.message_count??(S.messages&&S.messages.length)??0):0); } catch(_){}
      try { if(typeof _clearSessionCompletionUnread==='function') _clearSessionCompletionUnread(sid); } catch(_){}
    } else {
      // Child report-backs are internal; ordinary process completions still toast.
      // The diagnostic ack below fires for both kinds.
      if (d.kind !== 'async_delegation') {
        try {
          const tid = (d.task_id || '').slice(0, 8) || '?';
          const tail = d.summary ? `: ${String(d.summary).slice(0, 80)}` : '';
          showToast(`Task ${tid} done${tail}`, 2600);
        } catch (_) {}
      }
    }

    // Fire-and-forget ack (diagnostic only — Option Z made this a no-op for
    // state. The agent wakeup is now started SERVER-SIDE by the drain thread
    // in api/background_process._process_one → start_session_turn; the
    // browser is no longer in the wakeup path at all.)
    try {
      fetch(_apiUrl('api/bg-task-complete-ack'), {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        credentials: 'include',
        body: JSON.stringify({session_id: sid, task_id: pid, event_id: evt_id}),
      }).catch(() => {});
    } catch(_) {}

    // Option Z PIVOT: the browser NO LONGER re-POSTs the chat-start endpoint
    // to wake the agent. Server-side wakeup is the PRIMARY mechanism — the
    // drain thread starts the turn directly (no tab required), so the
    // closed-tab case works (parity with CLI/Telegram). The per-session SSE
    // channel this handler is wired into is DEMOTED to a pure live-view
    // layer: if a tab is open the server-initiated turn streams live via the
    // existing chat-stream EventSource; if the tab is closed the turn still
    // runs server-side and the result is persisted to the session store.
    // The user-facing toast + drop-when-focused gate land in PR (c).
  } catch(_) {}
}

// ── Clarify polling ──
let _clarifyPollTimer = null;
let _clarifyHideTimer = null;
let _clarifyVisibleSince = 0;
let _clarifySignature = '';
let _clarifySessionId = null;
let _clarifyId = null;
let _clarifyMissingEndpointWarned = false;
let _clarifyCountdownTimer = null;
let _clarifyExpiresAt = 0;
let _clarifyPendingBySession = new Map();
const _clarifyPromptGenerationBySession = new Map();
const CLARIFY_MIN_VISIBLE_MS = 30000;

function _clarifyPromptBelongsToActiveSession(sid) {
  return !!(sid && _promptActiveSessionId() === sid);
}

function _clarifyPromptGeneration(sid) {
  return Number(_clarifyPromptGenerationBySession.get(sid) || 0);
}

function _bumpClarifyPromptGeneration(sid) {
  if (sid) _clarifyPromptGenerationBySession.set(sid, _clarifyPromptGeneration(sid) + 1);
}

function _rememberClarifyPending(pending) {
  if (!pending) return null;
  const sid = pending._session_id || _promptActiveSessionId();
  if (!sid) return null;
  const prev = _clarifyPendingBySession.get(sid);
  // Mirror of the approval displacement retirement above: a NEW clarification
  // replaces the session pending entry, so the displaced prompt dedupe key
  // retires (same-owner re-renders keep their key).
  if (prev && prev.pending
      && _promptNotifyKey("clarify", sid, prev.pending) !== _promptNotifyKey("clarify", sid, pending)) {
    _retirePromptNotifyKey("clarify", sid, prev.pending);
    _bumpClarifyPromptGeneration(sid);
  } else if (!prev) {
    _bumpClarifyPromptGeneration(sid);
  }
  const nextPending = {...pending, _session_id: sid};
  _clarifyPendingBySession.set(sid, {pending: nextPending});
  return sid;
}

function _clearClarifyPendingForSession(sid) {
  if (sid) {
    const entry = _clarifyPendingBySession.get(sid);
    _clarifyPendingBySession.delete(sid);
    _bumpClarifyPromptGeneration(sid);
    if (entry && entry.pending) _retirePromptNotifyKey('clarify', sid, entry.pending);
    if (typeof syncTopbar === 'function') syncTopbar();
  }
}

function _clearPendingPromptsForSession(sid) {
  _clearApprovalPendingForSession(sid);
  _clearClarifyPendingForSession(sid);
}

function _hideClarifyCardIfOwner(sid, force=false, reason="dismissed") {
  if (!sid || _clarifySessionId === sid) hideClarifyCard(force, reason);
}

function _renderPendingClarifyForActiveSession() {
  const sid = _promptActiveSessionId();
  if (!sid) return;
  if (_clarifySessionId && _clarifySessionId !== sid) hideClarifyCard(true, 'session');
  const entry = _clarifyPendingBySession.get(sid);
  if (entry) showClarifyCard(entry.pending);
}

function showClarifyForSession(sid, pending) {
  if (!pending) return;
  pending._session_id = sid;
  showClarifyCard(pending);
}

function _renderPendingPromptsForActiveSession() {
  const sid = _promptActiveSessionId();
  _renderPendingApprovalForActiveSession();
  _renderPendingClarifyForActiveSession();
  if (
    sid &&
    typeof activeSessionHasPendingPromptAttention === 'function' &&
    activeSessionHasPendingPromptAttention()
  ) return;
  if (typeof syncTopbar === 'function') syncTopbar();
}

function _ensureClarifyCardDom() {
  let card = $("clarifyCard");
  if (card) return card;
  const host = $("msgInner") || $("messages");
  if (!host) return null;
  card = document.createElement("div");
  card.className = "clarify-card";
  card.id = "clarifyCard";
  card.setAttribute("role", "dialog");
  card.setAttribute("aria-labelledby", "clarifyHeading");
  card.setAttribute("aria-describedby", "clarifyQuestion clarifyHint");
  _setPromptFlyoutHidden(card, true);
  card.innerHTML = `
    <div class="clarify-inner">
      <div class="clarify-header">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 17h.01"/><path d="M9.09 9a3 3 0 1 1 5.82 1c0 2-3 2-3 4"/><circle cx="12" cy="12" r="10"/></svg>
        <span id="clarifyHeading" data-i18n="clarify_heading">Clarification needed</span>
        <span class="clarify-countdown" id="clarifyCountdown"></span>
        <button type="button" class="clarify-collapse" id="clarifyCollapse" aria-expanded="true" aria-label="Collapse clarification" aria-controls="clarifyQuestion clarifyChoices clarifyInput clarifyHint" onclick="toggleClarifyCardCollapsed()" title="Collapse clarification"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"></polyline></svg></button>
      </div>
      <div class="clarify-question" id="clarifyQuestion"></div>
      <div class="clarify-choices" id="clarifyChoices"></div>
      <div class="clarify-response">
        <input class="clarify-input" id="clarifyInput" type="text" autocomplete="off" readonly onfocus="this.removeAttribute('readonly')" data-i18n-placeholder="clarify_input_placeholder" placeholder="Type your response…">
        <button class="clarify-submit" id="clarifySubmit" data-i18n="clarify_send">Send</button>
      </div>
      <div class="clarify-hint" id="clarifyHint" data-i18n="clarify_hint">Please choose one option, or type your own response below.</div>
    </div>
  `;
  host.appendChild(card);
  const submit = $("clarifySubmit");
  if (submit) submit.onclick = () => respondClarify();
  const collapse = $("clarifyCollapse");
  if (collapse) collapse.onclick = () => toggleClarifyCardCollapsed();
  if (typeof applyLocaleToDOM === "function") applyLocaleToDOM();
  return card;
}

function _syncClarifyCollapseButton(card) {
  const collapse = $("clarifyCollapse");
  if (!collapse || !card) return;
  const collapsed = card.classList.contains("collapsed");
  collapse.setAttribute("aria-expanded", collapsed ? "false" : "true");
  // Icon swap: chevron-down when expanded (click to collapse), chevron-up when collapsed (click to expand)
  const polyline = collapse.querySelector("svg polyline");
  if (polyline) polyline.setAttribute("points", collapsed ? "18 15 12 9 6 15" : "6 9 12 15 18 9");
  const label = collapsed ? "Expand clarification" : "Collapse clarification";
  collapse.setAttribute("aria-label", label);
  collapse.title = label;
}

let _clarifyResizeListenerReady = false;

function _clarifyMessagesNearBottom(messages) {
  if (!messages) return false;
  return messages.scrollHeight - messages.scrollTop - messages.clientHeight < 150;
}

// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
function _syncClarifyTranscriptSpace(card, opts) {
  opts = opts || {};
  const messages = $("messages");
  if (!messages) return;
  // Never yank a reader who scrolled away (sticky-unpin model): a viewport change as the card
  // opens (e.g. the memory-off notice collapsing) can bring them under the near-bottom threshold.
  const wasNearBottom = !(typeof _messageUserUnpinned !== 'undefined' && _messageUserUnpinned) && _clarifyMessagesNearBottom(messages);
  if (!card || !card.classList.contains("visible")) {
    messages.classList.remove("clarify-open");
    messages.classList.remove("clarify-collapsed");
    messages.style.removeProperty("--clarify-card-height");
    messages.style.removeProperty("--clarify-dock-height");
    if (wasNearBottom) {
      // Glide to the new tail instead of an instant snap (same as the steer
      // indicator): the card closing changes the viewport height, and an instant
      // scrollToBottom() is a disorienting jump.
      if (typeof _smoothFollowBottom === "function") {
        _messageUserUnpinned = false; _scrollPinned = true; _nearBottomCount = 2;
        _smoothFollowBottom(messages);
      } else if (typeof scrollToBottom === "function" && typeof requestAnimationFrame === "function") {
        requestAnimationFrame(scrollToBottom);
      }
    }
    return;
  }
  const collapsed = card.classList.contains("collapsed");
  messages.classList.add("clarify-open");
  messages.classList.toggle("clarify-collapsed", collapsed);
// !!! CRITICAL: AN EVENT CAN TAKE OVER HERE. AFTER THIS BOUNDARY, RE-READ ALL SCROLLING STATE FROM SCRATCH; NEVER ASSUME OLD STATE IS CONSISTENT. NO LOCKS OR WAITING. !!!
  const measure = () => {
    if (!card.classList.contains("visible")) return;
    const currentMessages = $("messages");
    if (!currentMessages) return;
    const currentCollapsed = card.classList.contains("collapsed");
    const currentUnpinned = typeof _messageUserUnpinned !== 'undefined' && _messageUserUnpinned;
    const currentPinned = typeof _scrollPinned === 'undefined' ? true : _scrollPinned;
    const recentIntent = typeof _recentNonMessageScrollIntent === "function" && _recentNonMessageScrollIntent();
    const currentNearBottom = !currentUnpinned && currentPinned && !recentIntent && _clarifyMessagesNearBottom(currentMessages);
    const target = currentCollapsed ? card : (card.querySelector(".clarify-inner") || card);
    const h = target && target.getBoundingClientRect().height;
    if (h > 0) {
      currentMessages.style.setProperty(currentCollapsed ? "--clarify-dock-height" : "--clarify-card-height", Math.ceil(h + 24) + "px");
    }
    if (currentNearBottom) {
      if (typeof _smoothFollowBottom === "function") {
        _messageUserUnpinned = false; _scrollPinned = true; _nearBottomCount = 2;
        _smoothFollowBottom(currentMessages);
      } else if (typeof scrollToBottom === "function") scrollToBottom();
    }
  };
  if (opts.immediate) measure();
  if (typeof requestAnimationFrame === "function") requestAnimationFrame(measure);
  setTimeout(measure, 420);
}

function _ensureClarifyResizeListener() {
  if (_clarifyResizeListenerReady || typeof window === "undefined") return;
  _clarifyResizeListenerReady = true;
  window.addEventListener("resize", () => {
    const card = $("clarifyCard");
    if (card && card.classList.contains("visible")) {
      _syncClarifyTranscriptSpace(card, {immediate: true});
    }
  }, {passive: true});
}

function toggleClarifyCardCollapsed(forceCollapsed) {
  const card = $("clarifyCard");
  if (!card) return;
  const collapsed = typeof forceCollapsed === "boolean" ? forceCollapsed : !card.classList.contains("collapsed");
  card.classList.toggle("collapsed", collapsed);
  _syncClarifyCollapseButton(card);
  _syncClarifyTranscriptSpace(card, {immediate: true});
}

function _clearClarifyHideTimer() {
  if (_clarifyHideTimer) {
    clearTimeout(_clarifyHideTimer);
    _clarifyHideTimer = null;
  }
}

function _clearClarifyCountdownTimer() {
  if (_clarifyCountdownTimer) {
    clearInterval(_clarifyCountdownTimer);
    _clarifyCountdownTimer = null;
  }
  _clarifyExpiresAt = 0;
  const countdown = $("clarifyCountdown");
  if (countdown) {
    countdown.textContent = "";
    countdown.classList.remove("urgent");
  }
}

function _clarifyExpiryMs(pending) {
  const expiresAt = Number(pending && pending.expires_at);
  if (Number.isFinite(expiresAt) && expiresAt > 0) return expiresAt * 1000;
  const requestedAt = Number(pending && pending.requested_at);
  const timeoutSeconds = Number(pending && pending.timeout_seconds);
  if (Number.isFinite(requestedAt) && Number.isFinite(timeoutSeconds) && timeoutSeconds > 0) {
    return (requestedAt + timeoutSeconds) * 1000;
  }
  return 0;
}

function _updateClarifyCountdown() {
  const countdown = $("clarifyCountdown");
  if (!countdown || !_clarifyExpiresAt) return;
  const remaining = Math.max(0, Math.ceil((_clarifyExpiresAt - Date.now()) / 1000));
  countdown.textContent = `${remaining}s`;
  countdown.classList.toggle("urgent", remaining <= 10);
}

function _startClarifyCountdown(pending) {
  const expiresAt = _clarifyExpiryMs(pending);
  if (_clarifyCountdownTimer && _clarifyExpiresAt === expiresAt) return;
  _clearClarifyCountdownTimer();
  _clarifyExpiresAt = expiresAt;
  if (!_clarifyExpiresAt) return;
  _updateClarifyCountdown();
  _clarifyCountdownTimer = setInterval(_updateClarifyCountdown, 1000);
}

function _stashClarifyDraft(reason) {
  if (reason !== "expired" && reason !== "terminal") return false;
  const submit = $("clarifySubmit");
  if (submit && submit.classList.contains("loading")) return false;
  const input = $("clarifyInput");
  const draft = String((input && input.value) || "").trim();
  if (!draft) return false;
  const sid = _clarifySessionId || (S.session && S.session.session_id) || "unknown";
  const key = `hermes-clarify-draft-${sid}-${_clarifySignature || "unknown"}`;
  try {
    sessionStorage.setItem(key, JSON.stringify({
      draft,
      reason,
      saved_at: Date.now(),
    }));
  } catch (_) {}
  const composer = $('msg');
  if (composer) {
    const current = String(composer.value || "");
    composer.value = current.trim() ? `${current.replace(/\s+$/, "")}\n\n${draft}` : draft;
    if (typeof autoResize === "function") autoResize();
    if (typeof updateSendBtn === "function") updateSendBtn();
  }
  const notice = reason === "expired"
    ? "Clarification timed out. Your draft was kept in the composer."
    : "Clarification closed. Your draft was kept in the composer.";
  if (typeof setComposerStatus === "function") setComposerStatus(notice);
  else if (typeof setStatus === "function") setStatus(notice);
  if (typeof showToast === "function") showToast(notice, 5000);
  return true;
}

function _resetClarifyCardState() {
  _clearClarifyHideTimer();
  _clearClarifyCountdownTimer();
  _clarifyVisibleSince = 0;
  _clarifySignature = '';
  _clarifyId = null;
}

function hideClarifyCard(force=false, reason="dismissed") {
  const card = $("clarifyCard");
  if (!card) {
    _clarifySessionId = null;
    _resetClarifyCardState();
    if (typeof unlockComposerForClarify === "function") unlockComposerForClarify();
    return;
  }
  if (!force && reason !== "expired" && _clarifyVisibleSince) {
    const remaining = CLARIFY_MIN_VISIBLE_MS - (Date.now() - _clarifyVisibleSince);
    if (remaining > 0) {
      const scheduledSignature = _clarifySignature;
      _clearClarifyHideTimer();
      _clarifyHideTimer = setTimeout(() => {
        _clarifyHideTimer = null;
        if (_clarifySignature !== scheduledSignature) return;
        hideClarifyCard(true, reason);
      }, remaining);
      return;
    }
  }
  _stashClarifyDraft(reason);
  _clarifySessionId = null;
  _resetClarifyCardState();
  card.classList.remove("visible");
  _setPromptFlyoutHidden(card, true);
  _syncClarifyTranscriptSpace(null);
  if (typeof unlockComposerForClarify === "function") unlockComposerForClarify();
  $("clarifyQuestion").textContent = "";
  $("clarifyChoices").innerHTML = "";
  $("clarifyInput").value = "";
  $("clarifyInput").disabled = false;
  $("clarifyInput").onkeydown = null;
  const submit = $("clarifySubmit");
  if (submit) { submit.disabled = false; submit.classList.remove("loading"); }
}

function _clarifySetControlsDisabled(disabled, loading=false) {
  const input = $("clarifyInput");
  const submit = $("clarifySubmit");
  if (input) input.disabled = disabled;
  if (submit) {
    submit.disabled = disabled;
    submit.classList.toggle("loading", !!loading);
  }
  const choices = $("clarifyChoices");
  if (choices) {
    choices.querySelectorAll("button").forEach(btn => {
      btn.disabled = disabled;
      if (loading && btn.dataset && btn.dataset.choice === "other") {
        btn.classList.toggle("loading", false);
      }
    });
  }
}

function showClarifyCard(pending) {
  const sid = _rememberClarifyPending(pending);
  if(typeof _notifyPromptCard==='function') _notifyPromptCard('clarify', sid, pending);
  if (!_clarifyPromptBelongsToActiveSession(sid)) return;
  const question = pending.question || pending.description || '';
  const choices = Array.isArray(pending.choices_offered)
    ? pending.choices_offered
    : (Array.isArray(pending.choices) ? pending.choices : []);
  const sig = JSON.stringify({
    question,
    choices,
    sid: pending._session_id || (S.session && S.session.session_id) || null,
    clarify_id: pending.clarify_id || null,
  });
  const card = _ensureClarifyCardDom();
  if (!card) return;
  const questionEl = $("clarifyQuestion");
  const choicesEl = $("clarifyChoices");
  const input = $("clarifyInput");
  const sameClarify = card.classList.contains("visible") && _clarifySignature === sig;
  _clarifySessionId = sid;
  _clarifyId = pending.clarify_id || null;
  _clarifySignature = sig;
  if (Number(pending.timeout_seconds) > 0) {
    _startClarifyCountdown(pending);
  } else {
    _clearClarifyCountdownTimer();
  }
  if (!sameClarify) {
    _clarifyVisibleSince = Date.now();
    _clearClarifyHideTimer();
    card.classList.remove("collapsed");
  }
  if (questionEl) questionEl.textContent = question;
  if (choicesEl) {
    choicesEl.innerHTML = '';
    choicesEl.style.display = choices.length ? '' : 'none';
    if (choices.length) {
      choices.forEach((choice, idx) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'clarify-choice';
        btn.dataset.choice = choice;
        btn.onclick = () => respondClarify(choice);
        const badge = document.createElement('span');
        badge.className = 'clarify-choice-badge';
        badge.textContent = String(idx + 1);
        const text = document.createElement('span');
        text.className = 'clarify-choice-text';
        text.textContent = choice;
        btn.appendChild(badge);
        btn.appendChild(text);
        choicesEl.appendChild(btn);
      });
      const other = document.createElement('button');
      other.type = 'button';
      other.className = 'clarify-choice other';
      other.dataset.choice = 'other';
      other.setAttribute('data-i18n', 'clarify_other');
      const otherBadge = document.createElement('span');
      otherBadge.className = 'clarify-choice-badge other';
      otherBadge.textContent = '•';
      const otherText = document.createElement('span');
      otherText.className = 'clarify-choice-text';
      otherText.textContent = t('clarify_other') || 'Other';
      other.appendChild(otherBadge);
      other.appendChild(otherText);
      other.onclick = () => {
        const el = $("clarifyInput");
        if (el) {
          el.focus();
          if (typeof el.select === 'function') el.select();
        }
      };
      choicesEl.appendChild(other);
    }
  }
  if (input) {
    if (!sameClarify) input.value = '';
    input.disabled = false;
    input.removeAttribute('readonly');
    input.onkeydown = (e) => {
      // A single-line answer has no newline to insert, so every Enter submits it,
      // whatever the composer's send key is. Routing it through the composer's
      // decision left Enter doing nothing on phones and with a Shift/Ctrl+Enter
      // send key (#8769). An IME Enter that commits a composition never submits.
      if (e.key !== 'Enter') return;
      if (typeof window._isImeEnter === 'function'
          ? window._isImeEnter(e)
          : (e.isComposing || e.keyCode === 229)) return;
      e.preventDefault();
      respondClarify();
    };
  }
  if (typeof lockComposerForClarify === "function") {
    lockComposerForClarify(question ? `Clarification needed: ${question}` : "Clarification needed");
  }
  _clarifySetControlsDisabled(false, false);
  _ensureClarifyResizeListener();
  _setPromptFlyoutHidden(card, false);
  card.classList.add("visible");
  _syncClarifyCollapseButton(card);
  _syncClarifyTranscriptSpace(card, {immediate: true});
  if (typeof applyLocaleToDOM === "function") applyLocaleToDOM();
  // Move focus to clarify input synchronously (not in setTimeout) and
  // only if the user wasn't mid-type in the composer textarea.
  if (input && !sameClarify && document.activeElement !== $('msg')) {
    input.focus({preventScroll: true});
  }
  if (typeof syncTopbar === 'function') syncTopbar();
}

async function respondClarify(response) {
  const sid = _clarifySessionId || (S.session && S.session.session_id);
  if (!sid) return;
  const input = $("clarifyInput");
  let value = typeof response === 'string' ? response : (input ? input.value : '');
  value = String(value || '').trim();
  if (!value) {
    if (input) input.focus();
    return;
  }
  const clarifyId = _clarifyId;
  // Keep a draft copy so we can restore the input on failure (issue #2639).
  const draft = value;
  _clarifySetControlsDisabled(true, true);
  try {
    const result = await api("/api/clarify/respond", {
      method: "POST",
      body: JSON.stringify({ session_id: sid, response: value, clarify_id: clarifyId || "" })
    });
    if (result && result.ok) {
      // Only clear/hide if the visible prompt still matches what was just
      // submitted.  If a parallel SSE event already loaded the next queued
      // prompt, erasing the session cache would leave the agent waiting
      // until timeout (codex review P1, issue #2639).
      if (_clarifyId === clarifyId) {
        _clarifySessionId = null;
        _clarifyId = null;
        _clearClarifyPendingForSession(sid);
        hideClarifyCard(true, 'sent');
        // Echo the user's clarify choice as a visible message in the conversation
        if (S.session && S.session.session_id === sid) {
          S.messages.push({
            role: 'user',
            content: value,
            _clarify_response: true,
            _ts: Date.now() / 1000,
          });
          if (typeof renderMessages === 'function') renderMessages({preserveScroll: true});
        }
      }
    } else {
      // Stale / expired / wrong session — keep the card and draft visible.
      _clarifySetControlsDisabled(false, false);
      if (input) {
        input.value = draft;
        input.focus();
      }
      const errMsg = (result && result.error) || "Clarification response not accepted — the agent may have already proceeded.";
      if (typeof showToast === "function") showToast(errMsg, 5000);
      if (typeof setStatus === "function") setStatus(errMsg);
    }
  } catch(e) {
    // The server returns 409 with ``stale: true`` for both genuinely-expired
    // prompts and wrong-session/next-prompt-loaded races. In both cases the
    // server-side ``_pending`` entry for *this* clarify_id is gone, so
    // retrying it can never succeed — the prior keep-card-and-draft
    // behavior left the user with a permanently 409-ing card and a locked
    // composer, with no affordance to dismiss it (#4504). Treat 409 as
    // terminal here, but only when the visible card still matches what we
    // just submitted: mirroring the success path's ``_clarifyId === clarifyId``
    // guard (codex review P1, #2639) — if a parallel poll already rendered
    // the *next* queued prompt B while A's response was in flight, we must
    // not tear B down on A's late 409. The SSE/poll path will re-render the
    // next prompt's card from scratch via ``showClarifyCard`` either way.
    if (e && e.status === 409) {
      // #7710: a cross-profile refusal now also arrives as 409
      // (``session_profile_mismatch``). The prompt is NOT expired — the write
      // was refused because the session belongs to another profile. Treating
      // it as expired would hide a live clarification card and mislabel the
      // cause, so leave the card standing and report the real reason.
      if (typeof _sessionProfileMismatchFromError === 'function'
          && _sessionProfileMismatchFromError(e)) {
        _clarifySetControlsDisabled(false, false);
        if (typeof setStatus === "function") {
          setStatus("Clarify: session belongs to a different profile");
        }
        return;
      }
      if (_clarifyId === clarifyId) {
        // Same card still showing — dismiss it and rescue the typed draft.
        // Order matters: ``_stashClarifyDraft`` (called from
        // ``hideClarifyCard``) bails when ``#clarifySubmit`` still carries
        // the ``loading`` class set above. Clear loading first, otherwise
        // the typed answer is silently dropped (reviewer P1).
        _clarifySetControlsDisabled(false, false);
        _clarifySessionId = null;
        _clarifyId = null;
        _clearClarifyPendingForSession(sid);
        hideClarifyCard(true, "expired");
        const errMsg = (e.message || "Clarification prompt expired or not found.");
        if (typeof setStatus === "function") setStatus("Clarify: " + errMsg);
        // ``_stashClarifyDraft('expired')`` already surfaces the actionable
        // "Clarification timed out. Your draft was kept in the composer."
        // toast when there is a draft to rescue, so we don't double-toast.
        return;
      }
      // A newer prompt is showing (race between user click and SSE/poll).
      // Don't dismiss it on this late 409 — just re-enable controls and
      // surface the error. The user's draft for the now-stale prompt is
      // dropped intentionally; the next prompt has its own input cycle.
      _clarifySetControlsDisabled(false, false);
      if (typeof setStatus === "function") {
        setStatus("Clarify: previous prompt expired — a newer one is showing.");
      }
      return;
    }
    // Network / other transient errors — keep the card and draft visible so
    // the user can retry once connectivity returns.
    _clarifySetControlsDisabled(false, false);
    if (input) {
      input.value = draft;
      input.focus();
    }
    const errMsg = (e && e.message) || "Failed to deliver clarification response.";
    if (typeof setStatus === "function") setStatus("Clarify: " + errMsg);
    if (typeof showToast === "function") showToast(errMsg, 5000);
  }
}

var _clarifyEventSource = null;
var _clarifyFallbackTimer = null;
var _clarifyHealthTimer = null;
let _clarifyFallbackPollInFlight = false;
let _clarifyPollingSessionId = null;
let _clarifyProfilePausedSessionId = null;

function startClarifyPolling(sid) {
  stopClarifyPolling();
  _clarifyPollingSessionId = sid || null;
  _clarifyMissingEndpointWarned = false;

  // Use HTTP polling instead of SSE to avoid browser connection pool exhaustion.
  // Browsers limit to 6 concurrent HTTP connections per origin over HTTP/1.1.
  // With 6 persistent SSE streams (sessions/events, gateway/stream,
  // session/stream, approval/stream, clarify/stream, chat/stream), the pool
  // fills and all fetch() requests queue indefinitely. The server responds
  // normally (curl works), but the browser has no available sockets.
  //
  // This was introduced in v0.51.340 when /api/session/stream was added as
  // the 6th persistent SSE connection. Until we multiplex streams or serve
  // SSE from a separate origin, use HTTP polling to free 2 connection slots.
  // (3-second interval, acceptable tradeoff)
  _startClarifyFallbackPoll(sid);
}

function _startClarifyFallbackPoll(sid) {
  _clarifyPollingSessionId = sid || null;
  _clarifyProfilePausedSessionId = null;
  // Run one tick immediately so a session already blocked on a pending clarify
  // shows its card instantly (the removed SSE 'initial' event used to do this);
  // then poll on the 3000ms cadence. (#3913 SHOULD-FIX)
  const _tick = async () => {
    if (!S.session || S.session.session_id !== sid) {
      stopClarifyPolling(); _hideClarifyCardIfOwner(sid, true, 'session'); return;
    }
    if (_clarifyFallbackPollInFlight) return;
    _clarifyFallbackPollInFlight = true;
    const focusEpoch = _promptPollerFocusEpoch;
    try {
      const generation = _clarifyPromptGeneration(sid);
      const data = await api("/api/clarify/pending?session_id=" + encodeURIComponent(sid),{timeoutToast:false});
      if (!S.session || S.session.session_id !== sid || _clarifyPromptGeneration(sid) !== generation) return;
      if (data.pending) { showClarifyForSession(sid, data.pending); }
      else { _clearClarifyPendingForSession(sid); _hideClarifyCardIfOwner(sid, false, 'expired'); }
    } catch(e) {
      const msg = String((e && e.message) || "");
      // `api()` attaches the raw HTTP status on the thrown Error (err.status).
      // Branch on that structured value instead of scraping the message string
      // so an unrelated stale-session or lifecycle error can never masquerade as
      // a missing clarify endpoint. (#5345)
      const status = (e && typeof e.status === "number") ? e.status : null;
      const currentSid = (S.session && S.session.session_id) || null;
      const logDetails = {
        path: "/api/clarify/pending",
        status: status,
        pollingSessionId: sid,
        currentSessionId: currentSid,
        message: msg,
      };
      // Profile-mismatch 409: the session is owned by another profile under the current
      // cookie, so polling can never succeed. Stop quietly; the live card stays standing.
      // Only this poller may stop itself: a late 409 from a replaced poller must not kill its successor.
      if (typeof _sessionProfileMismatchFromError === "function" && _sessionProfileMismatchFromError(e)) {
        if (_clarifyFallbackTimer === pollTimer) {
          if (focusEpoch !== _promptPollerFocusEpoch) queueMicrotask(_tick);
          else { stopClarifyPolling(); _clarifyProfilePausedSessionId = sid; }
        }
        return;
      }
      // A 404 from the active session domain is a STALE-SESSION signal — e.g.
      // the old profile's session still polling briefly after a profile switch,
      // or a session deleted server-side — NOT a missing clarify endpoint. Stop
      // this stale poll and hide its card silently instead of telling the user
      // to restart the server. Keep this branch before any warn-level logging:
      // routine profile switches must not fill DevTools with expected warnings.
      // (#5343 / #5345)
      const isSessionScoped404 = status === 404
        && (/session/i.test(msg) || (currentSid !== null && currentSid !== sid));
      if (isSessionScoped404) {
        _clearClarifyPendingForSession(sid);
        _hideClarifyCardIfOwner(sid, true, 'session');
        stopClarifyPolling();
        return;
      }
      // Only a GENUINE missing-endpoint 404 (the route-not-found fall-through,
      // body {"error":"not found"}, from a server build that predates
      // /api/clarify/pending) should surface the restart-server warning. The
      // previous code matched arbitrary "404"/"not found" text in ANY caught
      // error message, so an unrelated stale-session 404 or a transient network
      // error produced a false "Clarify endpoint unavailable" toast even though
      // the endpoint is present and returning HTTP 200 on every request. Gate
      // strictly on the structured status + a route-not-found body that is not
      // a session-scoped 404. (#5345)
      const isMissingEndpoint = status === 404
        && /(^|\b)not\s+found(\b|$)/i.test(msg)
        && !isSessionScoped404;
      if (isMissingEndpoint) {
        if (!_clarifyMissingEndpointWarned) {
          _clarifyMissingEndpointWarned = true;
          setComposerStatus("Clarify unavailable on current server build. Restart server.");
          if (typeof showToast === "function") {
            showToast("Clarify endpoint unavailable. Please restart server.", 5000);
          }
          if (typeof console !== "undefined" && console.warn) {
            console.warn("[clarify] pending poll endpoint unavailable", logDetails);
          }
        }
        stopClarifyPolling();
        return;
      }
      // Structured diagnostics: unexpected clarify poll failures should be
      // inspectable without guessing from a toast. Expected stale-session 404s
      // and the handled missing-endpoint route have already returned above.
      if (typeof console !== "undefined" && console.warn) {
        console.warn("[clarify] pending poll failed", logDetails);
      }
    } finally {
      if (_clarifyFallbackTimer === pollTimer) _clarifyFallbackPollInFlight = false;
    }
  };
  const pollTimer = _clarifyFallbackTimer = setInterval(_tick, 3000);
  _tick();
}

function stopClarifyPollingForSession(sid) {
  if(sid && _clarifyPollingSessionId && _clarifyPollingSessionId!==sid) return;
  stopClarifyPolling();
}

function stopClarifyPolling() {
  if (_clarifyEventSource) { try { if(_clarifyEventSource.readyState!==2)_clarifyEventSource.close(); } catch(_){} _clarifyEventSource = null; }
  if (_clarifyFallbackTimer) { clearInterval(_clarifyFallbackTimer); _clarifyFallbackTimer = null; }
  if (_clarifyHealthTimer) { clearInterval(_clarifyHealthTimer); _clarifyHealthTimer = null; }
  _clarifyFallbackPollInFlight = false;
  _clarifyPollingSessionId = null;
}

// Another tab may have switched the shared profile cookie back: re-arm pollers that a
// profile-mismatch 409 paused while their session is still open. A still-mismatched
// profile just 409s once and pauses them again.
function _resumeProfilePausedPromptPollers() {
  if (typeof document !== 'undefined' && document.hidden) return;
  _promptPollerFocusEpoch++;
  const current = (S.session && S.session.session_id) || null;
  const approvalSid = _approvalProfilePausedSessionId;
  const clarifySid = _clarifyProfilePausedSessionId;
  if (approvalSid && approvalSid === current && !_approvalPollTimer) startApprovalPolling(approvalSid);
  if (clarifySid && clarifySid === current && !_clarifyFallbackTimer) startClarifyPolling(clarifySid);
}
document.addEventListener('visibilitychange', _resumeProfilePausedPromptPollers);
window.addEventListener('focus', _resumeProfilePausedPromptPollers);

// ── Notifications and Sound ──────────────────────────────────────────────────

function _completionNotificationPreviewText(lastAssistantMessage, options){
  const opts=(options&&typeof options==='object')?options:{};
  const sessionId=String(opts.sessionId||'').trim();
  let text='';
  if(lastAssistantMessage&&typeof lastAssistantMessage==='object'){
    if(typeof _assistantTurnAnchorSettledFinalAnswer==='function'){
      const anchorFinal=_assistantTurnAnchorSettledFinalAnswer(
        lastAssistantMessage,
        lastAssistantMessage.content,
        {session_id:sessionId||undefined}
      );
      if(anchorFinal!==null&&anchorFinal!==undefined) text=String(anchorFinal||'').trim();
    }
    if(!text&&typeof msgContent==='function') text=String(msgContent(lastAssistantMessage)||'').trim();
    if(!text){
      let raw=lastAssistantMessage.content||'';
      if(Array.isArray(raw)) raw=raw.filter(p=>p&&p.type==='text').map(p=>p.text||'').join('').trim();
      text=String(raw||'').trim();
    }
    if(text&&typeof _extractInlineThinkingFromContent==='function'){
      const split=_extractInlineThinkingFromContent(text, lastAssistantMessage.reasoning, {streaming:false});
      if(split&&typeof split.content==='string') text=split.content.trim();
    }
  }
  if(!text&&typeof opts.liveDisplayText==='string') text=opts.liveDisplayText.trim();
  if(!text) return '';
  const normalized=text.replace(/\s+/g,' ').trim();
  return normalized.length>100?`${normalized.slice(0,100)}…`:normalized;
}

function playNotificationSound(){
  if(!window._soundEnabled) return;
  try{
    const ctx=new (window.AudioContext||window.webkitAudioContext)();
    const osc=ctx.createOscillator();
    const gain=ctx.createGain();
    osc.connect(gain);gain.connect(ctx.destination);
    osc.type='sine';osc.frequency.setValueAtTime(660,ctx.currentTime);
    osc.frequency.setValueAtTime(880,ctx.currentTime+0.1);
    gain.gain.setValueAtTime(0.3,ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.01,ctx.currentTime+0.3);
    osc.start(ctx.currentTime);osc.stop(ctx.currentTime+0.3);
    osc.onended=()=>ctx.close();
  }catch(e){console.warn('Notification sound failed:',e);}
}


function _attentionSoundKey(sid,kind,count){
  const safeSid=String(sid||'');
  const safeKind=String(kind||'attention');
  const safeCount=Math.max(1,Number(count)||1);
  return `${safeSid}:${safeKind}:${safeCount}`;
}

function playAttentionSound(key){
  if(!window._soundEnabled) return;
  const nowMs=Date.now();
  if(window._lastAttentionSoundAt&&nowMs-window._lastAttentionSoundAt<900) return;
  const dedupeKey=key?String(key):'';
  if(dedupeKey){
    const seen=window._attentionSoundSeenKeys instanceof Map?window._attentionSoundSeenKeys:new Map();
    window._attentionSoundSeenKeys=seen;
    for(const [seenKey,seenAt] of seen){
      if(nowMs-Number(seenAt||0)>300000) seen.delete(seenKey);
    }
    if(seen.has(dedupeKey)) return;
    seen.set(dedupeKey,nowMs);
  }
  window._lastAttentionSoundAt=nowMs;
  try{
    const ctx=new (window.AudioContext||window.webkitAudioContext)();
    const osc=ctx.createOscillator();
    const gain=ctx.createGain();
    osc.connect(gain);gain.connect(ctx.destination);
    osc.type='sine';osc.frequency.setValueAtTime(880,ctx.currentTime);
    osc.frequency.setValueAtTime(660,ctx.currentTime+0.075);
    gain.gain.setValueAtTime(0.24,ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.01,ctx.currentTime+0.24);
    osc.start(ctx.currentTime);osc.stop(ctx.currentTime+0.24);
    osc.onended=()=>ctx.close();
  }catch(e){console.warn('Attention sound failed:',e);}
}

function _notificationOptions(body,options={}){
  // #7652 review: a falsy sid used to fall through to the CURRENT session, so
  // a notification for a sessionless surface (e.g. a cron completion with no
  // session_id) opened whatever chat the user happened to be in and reused its
  // notification tag. An explicit {sessionless:true} marker routes away from
  // the current session, with its own tag, instead.
  const sessionless=!!(options&&options.sessionless);
  const sid=sessionless?null:((options&&options.sid)||(S&&S.session&&S.session.session_id));
  // A sessionless surface still needs a DESTINATION to land on: the root URL
  // alone restores whatever chat was last open (boot's saved-session restore),
  // so the alert about a cron run opened the chat instead of the panel the run
  // belongs to (#7652 review round 4). An explicit panel intent is carried in
  // the URL; boot honors it ahead of the saved-chat restore.
  const panel=(options&&options.panel)?String(options.panel).slice(0,64):'';
  const rootWithPanelIntent=panel
    ? `${location.origin}${_appRootPath()}${_appRootPath().includes('?')?'&':'?'}panel=${encodeURIComponent(panel)}`
    : `${location.origin}${_appRootPath()}`;
  const url=sessionless?rootWithPanelIntent:(sid?`${location.origin}${_sessionUrlForSid(sid)}`:location.href);
  return {body:body||'',tag:sessionless?'hermes-webui-sessionless':(sid?`hermes-${sid}`:'hermes-webui'),renotify:true,icon:'static/favicon-192.png',badge:'static/favicon-32.png',data:{url}};
}
function _showPwaNotification(title,body,options={}){
  const botName=assistantDisplayName();
  const opts=_notificationOptions(body,options);
  const direct=()=>new Notification(title||botName,opts);
  // Prefer the service worker (the only path that works in a standalone PWA,
  // notably iOS). Use getRegistration() + a short timeout race rather than
  // navigator.serviceWorker.ready, because `.ready` NEVER settles when no
  // registration ever activates for the scope (e.g. a reverse proxy serving
  // sw.js with the wrong MIME type, or SW disabled in the browser) — which
  // would silently drop every notification instead of falling back.
  if(navigator.serviceWorker&&navigator.serviceWorker.getRegistration){
    const reg$=Promise.race([
      navigator.serviceWorker.getRegistration().catch(()=>null),
      new Promise(res=>setTimeout(()=>res(null),2000))
    ]);
    return reg$.then(reg=>(reg&&reg.active&&reg.showNotification)
      ? reg.showNotification(title||botName,opts)
      : direct());
  }
  return Promise.resolve(direct());
}
function requestNotificationPermission(){
  if(!('Notification' in window)){
    if(typeof showToast==='function') showToast(t('notifications_unsupported'),3000,'error');
    if(typeof updateNotificationPermissionStatus==='function') updateNotificationPermissionStatus();
    return Promise.resolve('unsupported');
  }
  if(Notification.permission==='granted'){
    if(typeof updateNotificationPermissionStatus==='function') updateNotificationPermissionStatus();
    if(typeof showToast==='function') showToast(t('notifications_enabled_toast'),3000);
    return Promise.resolve('granted');
  }
  if(Notification.permission==='denied'){
    if(typeof showToast==='function') showToast(t('notifications_denied'),3500,'error');
    if(typeof updateNotificationPermissionStatus==='function') updateNotificationPermissionStatus();
    return Promise.resolve('denied');
  }
  return Notification.requestPermission().then(p=>{
    if(typeof showToast==='function') showToast(p==='granted'?t('notifications_enabled_toast'):t('notifications_denied'),3000,p==='granted'?undefined:'error');
    if(typeof updateNotificationPermissionStatus==='function') updateNotificationPermissionStatus();
    return p;
  });
}
const _promptNotifySeen = new Map();
// Prompt-card notifications: an approval or clarify card BLOCKS the run until
// it is answered, so every surfacing path must notify — the live SSE event,
// the 1.5s fallback poll, the post-respond "next approval" refresh, and a
// page reload while a prompt is still pending. The chokepoint is the card
// renderer itself (showApprovalCard / showClarifyCard); this helper dedupes
// per logical OWNER - the typed tuple [kind, sid, prompt id, run owner id,
// mirror token] serialized with JSON.stringify so delimiter-bearing producer
// strings cannot collide (the gateway accepts approval_id as an unrestricted
// string) - so repeated poll ticks, re-renders, and session switches ping
// exactly once per owner. The run-owner fields mirror the approval-owner
// identity used elsewhere in this file (_approvalOwnerForPending): the same
// externally supplied approval_id may legitimately be pending in two
// sessions, or in two gateway runs within one session, and each owner must
// notify on its own. Seen entries are retired by PROMPT LIFECYCLE, not by
// wall-clock age: _clearApprovalPendingForSession() and
// _clearClarifyPendingForSession() (the resolution/dismissal/terminal
// chokepoints) call _retirePromptNotifyKey(), so a prompt left pending for
// hours never re-notifies, while a resolved prompt whose ID is later reused
// legitimately notifies again. Entries are also NOT recorded when
// notifications are disabled, so enabling mid-prompt re-notifies that owner.
function _promptNotifyKey(kind, sid, pending){
  const p = pending || {};
  // Older clarify producers can omit clarify_id. Their stable prompt payload is
  // still a usable lifecycle identity and is retired with the pending entry.
  const id = p.approval_id || p.clarify_id || (kind === 'clarify'
    ? JSON.stringify([p.question || p.description || '', p.choices_offered || p.choices || [], p.requested_at || ''])
    : '');
  const runId = String(p.run_id || '').trim();
  const mirrorToken = String(p._gateway_mirror_token || '').trim();
  return JSON.stringify([kind, String(sid || ''), String(id),
    runId && mirrorToken ? runId : '',
    runId && mirrorToken ? mirrorToken : '']);
}
function _retirePromptNotifyKey(kind, sid, pending){
  if (!pending) return;
  const key = _promptNotifyKey(kind, sid, pending);
  if (!key) return;
  _promptNotifySeen.delete(key);
}
function _notifyPromptCard(kind, sid, pending){
  const p = pending || {};
  const id = p.approval_id || p.clarify_id || (kind === 'clarify' ? p.question || p.description || '' : '');
  if (!id) return;
  const key = _promptNotifyKey(kind, sid, p);
  if (_promptNotifySeen.has(key)) return;
  // Suppress ONLY when the user is effectively looking at this prompt right
  // now: it belongs to the session open in the pane AND the tab is visible
  // AND focused. Every other combination pings:
  //   1. prompt for a non-active session (even with the tab focused)
  //   2. active session, but a different tab is selected
  //   3. active session, tab active, but the Chrome window is not focused
  // Suppression is NOT recorded, so the same prompt still pings exactly once
  // the moment the user is no longer looking at it.
  if (typeof _isSessionActivelyViewed === 'function' && _isSessionActivelyViewed(sid)) return;
  if (typeof sendBrowserNotification !== 'function') return;
  if (typeof window !== 'undefined' && !window._notificationsEnabled) return;
  const attempt = {};
  _promptNotifySeen.set(key, attempt);
  // forceHidden: this caller already made the visibility decision (the
  // actively-viewed gate above). sendBrowserNotification's own live gate
  // ("notify only when document.hidden") would otherwise veto the
  // unfocused-but-visible case, which this feature explicitly notifies for.
  const rollback = () => {
    if (_promptNotifySeen.get(key) === attempt) _promptNotifySeen.delete(key);
  };
  try {
    const delivery = kind === 'clarify'
      ? sendBrowserNotification('Clarification needed', p.question || p.description || 'Tool clarification needed', { sid, forceHidden: true })
      : sendBrowserNotification('Approval required', p.description || p.command || 'Tool approval needed', { sid, forceHidden: true });
    Promise.resolve(delivery).then(accepted => {
      if (accepted !== true) rollback();
    }, rollback);
  } catch (_) { rollback(); }
}
function sendBrowserNotification(title,body,options={}){
  const force=!!(options&&options.force);
  // #4416: `forceHidden` means the caller already determined the tab was hidden
  // during the relevant window (e.g. a stream that ran while backgrounded), so
  // the live `document.hidden` visibility gate — which a late, throttled SSE
  // makes unreliable — should be treated as satisfied. The user's
  // notifications-enabled SETTING is still honored (unlike `force`, which is the
  // explicit "Send test" override); only the visibility gate is bypassed.
  const forceHidden=!!(options&&options.forceHidden);
  if(!force&&!window._notificationsEnabled) return;
  if(!force&&!forceHidden&&!_isBackgroundedForBrowserNotification()) return;
  if(!('Notification' in window)) return;
  const deliver = async () => {
    try {
      await _showPwaNotification(title,body,options);
      return true;
    } catch (_) {
      try {
        new Notification(title||assistantDisplayName(),_notificationOptions(body,options));
        return true;
      } catch (_err) { return false; }
    }
  };
  if(Notification.permission==='granted') return deliver();
  if(Notification.permission==='denied'){
    // Explicit "Send test" (force) deserves feedback instead of a silent no-op.
    if(force&&typeof showToast==='function') showToast(t('notifications_denied'),3500,'error');
    return false;
  }
  // Permission still 'default': prompt-card owners retry on every 1.5s poll
  // tick while pending, so an automatic (non-gesture) request is made at most
  // once per page — otherwise each tick re-prompts and re-toasts "denied".
  // The explicit "Send test" (force) path always asks.
  if(!force){
    if(sendBrowserNotification._autoPermissionRequested) return false;
    sendBrowserNotification._autoPermissionRequested=true;
  }
  return requestNotificationPermission().then(p => p==='granted' ? deliver() : false).catch(() => false);
}

// ── /btw ephemeral stream ────────────────────────────────────────────────────
// Connects to the ephemeral SSE stream from /api/btw and renders the answer
// in a visually distinct bubble that is NOT persisted to session history.

function attachBtwStream(parentSid, streamId, question){
  if(!parentSid||!streamId) return;
  const src=new EventSource(new URL('api/chat/stream?stream_id='+encodeURIComponent(streamId), document.baseURI||location.href).href);
  let answer='';
  let btwRow=null;
  let _streamDone=false;
  function _ensureBtwRow(){
    // The bubble is appended to #msgInner, which belongs to whichever session
    // is on screen. A /btw answer is ephemeral and belongs only to the session
    // that asked the question, so every caller (token, done) has to refuse to
    // paint into a different chat. Switching back while the stream is still
    // live re-creates the bubble on the next token from the accumulated
    // `answer`; `done` closes the stream, so a completed answer does not come
    // back when the chat is revisited.
    if(!(S.session&&S.session.session_id===parentSid)) return;
    if(btwRow&&btwRow.isConnected) return;
    const inner=$('msgInner');
    if(!inner) return;
    btwRow=document.createElement('div');
    btwRow.className='msg-row msg-row-btw';
    btwRow.dataset.role='assistant';
    btwRow.dataset.btw='1';
    const labelEl=document.createElement('div');
    labelEl.className='msg-btw-label';
    labelEl.textContent=t('btw_label');
    const qEl=document.createElement('div');
    qEl.className='msg-body';
    qEl.textContent=question;
    const ansEl=document.createElement('div');
    ansEl.className='msg-body msg-btw-answer';
    ansEl.textContent='...';
    btwRow.appendChild(labelEl);
    btwRow.appendChild(qEl);
    btwRow.appendChild(ansEl);
    inner.appendChild(btwRow);
    btwRow.scrollIntoView({behavior:'smooth',block:'end'});
  }
  src.addEventListener('token',e=>{
    try{answer+=JSON.parse(e.data).text||'';}catch(_){}
    _ensureBtwRow();
    const ansEl=btwRow&&btwRow.querySelector('.msg-btw-answer');
    if(ansEl) ansEl.innerHTML=renderMd(answer);
  });
  src.addEventListener('done',e=>{
    _streamDone=true;
    src.close();
    try{
      const d=JSON.parse(e.data);
      if(d.answer&&!answer) answer=d.answer;
    }catch(_){}
    if(S.session&&S.session.session_id===parentSid) _ensureBtwRow();
    if(btwRow&&btwRow.isConnected){
      const ansEl=btwRow.querySelector('.msg-btw-answer');
      if(ansEl) ansEl.innerHTML=renderMd(answer||t('btw_no_answer'));
    }
    showToast(t('btw_done'));
  });
  src.addEventListener('apperror',e=>{
    _streamDone=true;
    src.close();
    try{
      const d=JSON.parse(e.data);
      showToast(t('btw_failed')+(d.message||''));
    }catch(_){showToast(t('btw_failed'));}
    if(btwRow&&btwRow.isConnected) btwRow.remove();
  });
  src.addEventListener('stream_end',()=>{_streamDone=true;src.close();});
  src.onerror=()=>{src.close();if(!_streamDone&&btwRow&&btwRow.isConnected) btwRow.remove();};
}

// ── /background task tracking ────────────────────────────────────────────────

let _bgPollTimers={};
let _bgActiveTasks=new Set();

function showBackgroundBadge(taskId){
  _bgActiveTasks.add(taskId);
  const badge=$('bgBadge');
  if(badge){
    badge.textContent=String(_bgActiveTasks.size);
    badge.style.display=_bgActiveTasks.size?'':'none';
  }
}
function hideBackgroundBadge(taskId){
  _bgActiveTasks.delete(taskId);
  const badge=$('bgBadge');
  if(badge){
    badge.textContent=String(_bgActiveTasks.size);
    badge.style.display=_bgActiveTasks.size?'':'none';
  }
}
function startBackgroundPolling(parentSid, taskId, prompt){
  if(_bgPollTimers[taskId]) return;
  async function _poll(){
    try{
      const r=await api('/api/background/status?session_id='+encodeURIComponent(parentSid));
      if(r&&r.results){
        for(const res of r.results){
          if(res.task_id===taskId){
            hideBackgroundBadge(taskId);
            delete _bgPollTimers[taskId];
            const msg={role:'assistant',content:`**${t('bg_label')}** ${prompt.slice(0,80)}\n\n${res.answer||t('bg_no_answer')}`,'_background':true,_ts:Date.now()/1000};
            S.messages.push(msg);
            renderMessages({preserveScroll:true});
            showToast(t('bg_complete'));
            return;
          }
        }
      }
    }catch(_){}
    _bgPollTimers[taskId]=setTimeout(_poll,3000);
  }
  _poll();
}

// ── Panel navigation (Chat / Tasks / Skills / Memory) ──
