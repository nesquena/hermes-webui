"""Uncertain Gateway steer + leftover across New Chat and durable drafts.

Composes the real _trySteer / _steerReconcileLeftover / pending_steer_leftover
handler / newSession() / composer-draft helpers against a fake HTTP layer whose
/api/session/draft mirrors the server's compare-and-clear contract (the route
itself is covered by test_draft_compare_and_clear_route below).
"""
import json
import subprocess
import urllib.request
from pathlib import Path


ROOT = Path(__file__).parents[1]


def _slice(src, start, end):
    return src[src.index(start):src.index(end)]


def _run(scenario):
    cmd = (ROOT / 'static/commands.js').read_text(encoding='utf-8')
    ses = (ROOT / 'static/sessions.js').read_text(encoding='utf-8')
    msg = (ROOT / 'static/messages.js').read_text(encoding='utf-8')
    parts = [
        _slice(ses, 'let _draftSaveTimer = null;', 'function _composerDraftFileSignature('),
        _slice(ses, 'function _composerDraftFileSignature(', 'function _profileMatchesActiveProfile('),
        _slice(ses, 'function _isRestorableNewChatDraftSession(', 'function _adoptRegenerationRevision('),
        _slice(ses, 'function _saveComposerDraft(', 'const SESSION_VIEWED_COUNTS_KEY'),
        _slice(ses, 'let _newSessionInFlight=null;', 'const _emptyComposerModelOverrideHost'),
        _slice(ses, 'function _setNewSessionPending(', '// #2971 (Greptile P1'),
        _slice(cmd, 'let _steerUploadCache = null;', 'function _steerFilesSignature('),
        _slice(cmd, 'function _steerFallbackIsDeadRun(', 'function _steerSetComposerStatusForOwner('),
        _slice(cmd, 'function _steerRestoreText(', 'function _steerIndicatorText('),
        _slice(cmd, 'async function _steerPersistDraftForOwner(', '// #5459 gate'),
        _slice(cmd, 'async function _trySteer(', 'async function cmdTitle('),
    ]
    leftover = _slice(msg, "source.addEventListener('pending_steer_leftover',", "source.addEventListener('steer_delivered',")
    leftover = leftover[leftover.index('e=>{'):leftover.rindex('});')] + '}'
    harness = r'''
const assert=require('node:assert/strict');
const store={localStorage:{}};
const localStorage={getItem:k=>store.localStorage[k]??null,setItem:(k,v)=>{store.localStorage[k]=String(v)},removeItem:k=>{delete store.localStorage[k]}};
const window={_steerPending:[]};const NO_PROJECT_FILTER='__none__';let _activeProject=null,_sessionSourceFilter='all',_messagesTruncated=false,_oldestIdx=0;
const inp={value:''},el={disabled:false,setAttribute(){},focus(){}};
const document={getElementById:()=>null};
const $=id=>id==='msg'?inp:el,t=x=>x,showToast=()=>{};
const S={session:null,activeStreamId:null,pendingFiles:[],messages:[],activeProfile:'default'};
const drafts={},queues={};let nextSid=0;
const sessions={};
async function api(path,opts){
  const body=JSON.parse(opts&&opts.body||'{}');
  await null;
  if(path==='/api/session/new'){const sid='B'+(++nextSid);sessions[sid]={session_id:sid,messages:[],composer_draft:{}};return {session:{...sessions[sid]}};}
  if(path==='/api/session/draft'){  // same contract as api/routes.py
    if(typeof body.if_text==='string')await casGate;
    const cur=drafts[body.session_id]||{text:'',files:[]};
    if(typeof body.if_text==='string'&&((cur.text||'')!==body.if_text||(Array.isArray(body.if_files)&&JSON.stringify(cur.files||[])!==JSON.stringify(body.if_files))))
      return {ok:true,draft:cur,unchanged:true,mismatch:true};
    const next={...cur};if(body.text!==undefined)next.text=body.text;if(body.files!==undefined)next.files=body.files;
    drafts[body.session_id]=next;return {ok:true,draft:next};
  }
  if(path==='/api/chat/steer'){if(steerReplies.length)return steerReplies.shift();await steerGate;return {accepted:false,fallback:'gateway_steer_uncertain',stream_id:'runA'};}
  throw new Error('unexpected '+path);
}
const steerReplies=[];let releaseSteer;const steerGate=new Promise(r=>releaseSteer=r);
let casGate=Promise.resolve();let _loadingSessionId=null;let _loadSessionGeneration=0;
const noop=()=>{};
const updateQueueBadge=noop,clearLiveToolCards=noop,updateSendBtn=noop,setStatus=noop,setComposerStatus=noop,syncTopbar=noop,renderMessages=noop,
  _setActiveSessionUrl=noop,_setSessionViewedCount=noop,_steerTextWithPendingFiles=async(x,_s,f)=>x||(f&&f.length?'[files]':''),_steerFailureMessageKey=x=>x,_showSteerRecovery=noop,
  loadDir=async()=>{},startSessionStream=noop,_applyToAnchor=noop,_chatPayloadModelState=()=>({model:'m',model_provider:'p'});
const _profileMatchesActiveProfile=()=>true,_markSteerDelivered=noop,_steerIndicatorText=x=>x;
let steerSerial=0;
function _newSteerId(){return 'steer-'+(++steerSerial);}
function _steerPendingList(){return window._steerPending;}
function _showSteerIndicator(text,opts){
  opts=opts||{};
  const id=opts.steerId||_newSteerId();
  const existing=window._steerPending.find(s=>s&&s.sessionId===opts.sessionId&&String(s.id)===String(id));
  if(existing){if(opts.leftover)existing.leftover=true;return existing;}
  const entry={id,text,sessionId:opts.sessionId,leftover:!!opts.leftover,permanent:false};
  window._steerPending.push(entry);return entry;
}
function _steerOwnerIsCurrent(sid){return !!(S.session&&S.session.session_id===sid);}
function queueSessionMessage(sid,p){(queues[sid]=queues[sid]||[]).push(p.text);}
const activeSid='A';
const leftover=(LEFTOVER_FN);
function emitLeftover(text,steerId){steerId=steerId||window._steerPending.at(-1)?.id;leftover({data:JSON.stringify({session_id:'A',text,steer_id:steerId})});}
// Simulated loadSession(A): flush current composer, then show A's saved draft.
async function returnToA(){
  if(S.session)await _saveComposerDraftNow(S.session.session_id,inp.value,[]);
  S.session={session_id:'A',active_stream_id:null,composer_draft:{...(drafts.A||{})}};
  inp.value=(drafts.A&&drafts.A.text)||'';
}
const tick=()=>new Promise(r=>setTimeout(r,0));
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
// Viewing A with a running Gateway stream; Steer submit clears the composer first.
S.session={session_id:'A',active_stream_id:'runA',messages:[]};S.activeStreamId='runA';S.busy=true;
function submitSteer(){inp.value='';return _trySteer('guidance',false);}
function finalChecks(){
  assert.deepEqual(queues.A||[],[],'leftovers stay pending; never auto-queue them');
  assert.equal(_steerUncertainBySid.size,0,'settled record removed');
}
'''.replace('LEFTOVER_FN', leftover)
    src = '\n'.join(parts) + harness + scenario
    subprocess.run(['node', '-e', '(async()=>{' + src + '\n})().catch(e=>{console.error(e);process.exit(1)});'],
                   check=True, timeout=20)


def test_new_chat_before_uncertain_reply_preserves_restorable_guidance():
    _run(r'''
const p=submitSteer();await tick();
await newSession();assert.equal(S.session.session_id,'B1');
inp.value='b draft';
releaseSteer();assert.equal(await p,false);
assert.equal(drafts.A.text,'guidance','offscreen owner draft persisted');
emitLeftover('guidance',window._steerPending.at(-1).id);await tick();await tick();
assert.equal(drafts.A.text,'guidance','offscreen owner draft preserved');
assert.equal(inp.value,'b draft','B composer untouched');
await returnToA();assert.equal(inp.value,'guidance','guidance restored on return to A');
finalChecks();
''')


def test_restored_and_saved_a_then_new_chat_then_leftover():
    _run(r'''
const p=submitSteer();releaseSteer();assert.equal(await p,false);
assert.equal(inp.value,'guidance','restored on A');
_saveComposerDraft('A',inp.value,[]);await sleep(450);
assert.equal(drafts.A.text,'guidance');
await newSession();inp.value='b draft';_saveComposerDraft(S.session.session_id,inp.value,[]);await sleep(450);
emitLeftover('guidance',window._steerPending.at(-1).id);await tick();await tick();
assert.equal(drafts.A.text,'guidance');assert.equal(drafts.B1.text,'b draft');assert.equal(inp.value,'b draft');
await returnToA();assert.equal(inp.value,'guidance');
finalChecks();
''')


def test_leftover_before_reply_keeps_newer_durable_draft():
    _run(r'''
const p=submitSteer();await tick();
inp.value='newer';_saveComposerDraft('A',inp.value,[]);await sleep(450);
emitLeftover('guidance',window._steerPending.at(-1).id);
releaseSteer();assert.equal(await p,false);await tick();await tick();
assert.equal(inp.value,'newer');assert.equal(drafts.A.text,'newer','newer saved draft preserved');
finalChecks();
''')


def test_leftover_before_reply_without_newer_draft_preserves_owner_draft():
    _run(r'''
drafts.A={text:'guid',files:[]};  // debounced prefix saved before submit
S.session.composer_draft={...drafts.A};
const p=submitSteer();await tick();
emitLeftover('guidance',window._steerPending.at(-1).id);
releaseSteer();assert.equal(await p,false);await tick();await tick();await sleep(450);
assert.equal(inp.value,'guidance');assert.equal(drafts.A.text,'guidance');
finalChecks();
''')


def test_reply_then_newer_draft_then_leftover_keeps_newer():
    _run(r'''
const p=submitSteer();releaseSteer();assert.equal(await p,false);
inp.value='newer';_saveComposerDraft('A',inp.value,[]);await sleep(450);
emitLeftover('guidance',window._steerPending.at(-1).id);await tick();await tick();
assert.equal(inp.value,'newer');assert.equal(drafts.A.text,'newer');
finalChecks();
''')


def test_run_end_without_leftover_drops_settled_record():
    _run(r'''
const p=submitSteer();releaseSteer();assert.equal(await p,false);
assert.equal(_steerUncertainBySid.size,1);
_steerSettleTerminal('A');
assert.equal(_steerUncertainBySid.size,0);
assert.equal(inp.value,'guidance','unconfirmed steer stays restored');
''')


def test_terminal_handlers_settle_uncertain_steer():
    js = (ROOT / 'static/messages.js').read_text(encoding='utf-8')
    for ev in ('done', 'apperror', 'cancel'):
        block = js[js.index("source.addEventListener('%s',e=>{" % ev):]
        block = block[:block.index('\n    });')]
        assert "_steerSettleTerminal(activeSid)" in block, ev


def test_draft_compare_and_clear_route():
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    from conftest import TEST_BASE

    def post(path, body):
        req = urllib.request.Request(TEST_BASE + path, data=json.dumps(body).encode(),
                                     headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    sid = post('/api/session/new', {})['session']['session_id']
    post('/api/session/draft', {'session_id': sid, 'text': 'newer', 'files': []})
    r = post('/api/session/draft', {'session_id': sid, 'text': '', 'files': [], 'if_text': 'guidance', 'if_files': []})
    assert r.get('mismatch') is True and r['draft']['text'] == 'newer'
    r = post('/api/session/draft', {'session_id': sid, 'text': '', 'files': [], 'if_text': 'newer', 'if_files': []})
    assert not r.get('mismatch') and r['draft']['text'] == ''


def test_return_to_owner_after_leftover_restores_guidance():
    _run(r'''
const p=submitSteer();await tick();
await newSession();releaseSteer();assert.equal(await p,false);
assert.equal(drafts.A.text,'guidance');
let releaseCas;casGate=new Promise(r=>releaseCas=r);
emitLeftover('guidance',window._steerPending.at(-1).id);await tick();
S.session={session_id:'A',active_stream_id:null,composer_draft:{...drafts.A}};
_restoreComposerDraft(drafts.A,'A');
assert.equal(inp.value,'guidance','leftover draft remains restorable');
releaseCas();await tick();await tick();await tick();
assert.equal(drafts.A.text,'guidance');assert.equal(inp.value,'guidance');
assert.equal(_steerRetiringBySid.size,0);
finalChecks();
''')


def test_newer_text_typed_during_uncertain_request_is_kept():
    _run(r'''
const p=submitSteer();await tick();
inp.value='newer';
releaseSteer();assert.equal(await p,false);
assert.equal(inp.value,'newer','newer composer text not overwritten');
emitLeftover('guidance',window._steerPending.at(-1).id);await tick();await tick();
assert.equal(inp.value,'newer');
finalChecks();
''')


def test_offscreen_uncertain_restore_keeps_newer_saved_draft():
    _run(r'''
const p=submitSteer();await tick();
_saveComposerDraftNow('A','newer',[]);await tick();
await newSession();
releaseSteer();assert.equal(await p,false);
assert.equal(drafts.A.text,'newer','newer saved owner draft not overwritten');
emitLeftover('guidance',window._steerPending.at(-1).id);await tick();await tick();
assert.equal(drafts.A.text,'newer');
finalChecks();
''')


def test_clear_owner_draft_keeps_other_sessions_debounced_save():
    _run(r'''
_saveComposerDraft('B9','b draft',[]);
_clearComposerDraft('A','guidance',[]);
await sleep(450);
assert.equal(drafts.B9.text,'b draft');
''')


ATT = "const att={name:'a.txt',size:1,type:'text/plain'},newer={name:'new.txt',size:2,type:'text/plain'};"


def test_attachment_only_leftover_preserves_owner_draft():
    _run(ATT + r'''
S.pendingFiles=[att];
const p=_trySteer('',false);await tick();
await newSession();releaseSteer();assert.equal(await p,false);
assert.equal(drafts.A.text,'');assert.equal(drafts.A.files.length,1,'attachment-only owner draft persisted');
let releaseCas;casGate=new Promise(r=>releaseCas=r);
emitLeftover('[files]',window._steerPending.at(-1).id);await tick();
S.session={session_id:'A',active_stream_id:null,composer_draft:{...drafts.A}};inp.value='x';
assert.doesNotThrow(()=>_restoreComposerDraft(drafts.A,'A'));
assert.equal(inp.value,'','attachment-only text remains empty');
releaseCas();await tick();await tick();await tick();
assert.equal(drafts.A.text,'');assert.equal(drafts.A.files.length,1,'attachment draft preserved');assert.equal(_steerRetiringBySid.size,0);
''')


def test_same_text_newer_files_draft_is_not_hidden_or_cleared():
    _run(ATT + r'''
const p=submitSteer();await tick();
await newSession();releaseSteer();assert.equal(await p,false);
assert.equal(drafts.A.text,'guidance');
let releaseCas;casGate=new Promise(r=>releaseCas=r);
emitLeftover('guidance',window._steerPending.at(-1).id);await tick();
// While compare-and-clear is pending, a newer draft with the same text and a file wins.
drafts.A={text:'guidance',files:_composerDraftFilesForPersist([newer])};
S.session={session_id:'A',active_stream_id:null,composer_draft:{...drafts.A}};
_restoreComposerDraft(drafts.A,'A');
// Server-metadata restore cannot recreate File objects; the user re-attaches it.
S.pendingFiles=[newer];
assert.equal(inp.value,'guidance','newer same-text draft with other files restored while retiring');
releaseCas();await tick();await tick();await tick();
assert.equal(drafts.A.text,'guidance');assert.equal(drafts.A.files.length,1,'server kept newer draft');
assert.equal(inp.value,'guidance','settlement left the newer visible draft');assert.deepEqual(S.pendingFiles,[newer]);
_restoreComposerDraft(drafts.A,'A');assert.equal(inp.value,'guidance','still restorable after settle');
''')


def test_same_text_retyped_after_leftover_survives():
    _run(r'''
const p=submitSteer();releaseSteer();assert.equal(await p,false);
assert.equal(inp.value,'guidance');
let releaseCas;casGate=new Promise(r=>releaseCas=r);
emitLeftover('guidance',window._steerPending.at(-1).id);await tick();
assert.equal(inp.value,'guidance','owned visible draft preserved');
inp.value='guidance';_saveComposerDraft('A',inp.value,[]);   // user deliberately re-types it
_restoreComposerDraft({text:'guidance',files:[]},'A');
assert.equal(inp.value,'guidance','re-typed draft is newer, not retiring');
releaseCas();await tick();await tick();await tick();
assert.equal(inp.value,'guidance','settlement does not clear the re-typed draft');
await sleep(450);assert.equal(drafts.A.text,'guidance','re-typed debounced save still lands');
''')


def test_debounced_save_of_restored_text_is_preserved():
    _run(r'''
const p=submitSteer();releaseSteer();assert.equal(await p,false);
assert.equal(inp.value,'guidance');
_saveComposerDraft('A',inp.value,[]);   // debounced save of the restored text, not yet sent
emitLeftover('guidance',window._steerPending.at(-1).id);await tick();await tick();await tick();
await sleep(450);
assert.equal(drafts.A&&drafts.A.text||'','guidance','pending save preserves restored guidance');
await returnToA();assert.equal(inp.value,'guidance');
''')


def test_leftover_reconciles_only_the_matching_steer_id():
    _run(r'''
steerReplies.push({accepted:true,fallback:null,stream_id:'runA'});
assert.equal(await _trySteer('accepted steers',false),true);
const acceptedId=window._steerPending[0].id;
const p=submitSteer();releaseSteer();assert.equal(await p,false);
const uncertainId=window._steerPending.at(-1).id;
emitLeftover('accepted steers',acceptedId);await tick();await tick();
assert.equal(inp.value,'guidance','an older accepted ID cannot settle a newer steer');
assert.equal(_steerUncertainBySid.size,1);
emitLeftover('guidance',uncertainId);await tick();await tick();
assert.equal(inp.value,'guidance','the matching leftover remains editable');
assert.equal(_steerUncertainBySid.size,0);
''')


def test_same_text_from_other_ids_does_not_settle_uncertain_steer():
    _run(r'''
steerReplies.push({accepted:true,fallback:null,stream_id:'runA'},{accepted:true,fallback:null,stream_id:'runA'});
assert.equal(await _trySteer('same text',false),true);
assert.equal(await _trySteer('same text',false),true);
const firstId=window._steerPending[0].id,secondId=window._steerPending[1].id;
const p=_trySteer('same text',false);releaseSteer();assert.equal(await p,false);
const uncertainId=window._steerPending.at(-1).id;
emitLeftover('same text',firstId);await tick();await tick();
emitLeftover('same text',secondId);await tick();await tick();
assert.equal(inp.value,'same text');assert.equal(_steerUncertainBySid.size,1);
emitLeftover('same text',uncertainId);await tick();await tick();
assert.equal(inp.value,'same text');assert.equal(_steerUncertainBySid.size,0);
''')


def test_leftover_does_not_use_text_substring():
    _run(r"""
steerReplies.push({accepted:true,fallback:null,stream_id:'runA'},{accepted:true,fallback:null,stream_id:'runA'});
assert.equal(await _trySteer('guidance',false),true);
assert.equal(await _trySteer('accepted body',false),true);
const otherId=window._steerPending[1].id;
const p=_trySteer('accepted intro',false);releaseSteer();assert.equal(await p,false);
const uncertainId=window._steerPending.at(-1).id;
emitLeftover('accepted intro',otherId);await tick();await tick();
assert.equal(inp.value,'accepted intro');assert.equal(_steerUncertainBySid.size,1);
emitLeftover('accepted intro',uncertainId);await tick();await tick();
assert.equal(inp.value,'accepted intro');assert.equal(_steerUncertainBySid.size,0);
""")


def test_overlapping_text_does_not_settle_another_steer():
    _run(r"""
const p=_trySteer('ab',false);releaseSteer();assert.equal(await p,false);
const uncertainId=window._steerPending[0].id;
steerReplies.push({accepted:true,fallback:null,stream_id:'runA'});
assert.equal(await _trySteer('a',false),true);
const acceptedId=window._steerPending[1].id;
emitLeftover('a',acceptedId);await tick();await tick();
assert.equal(inp.value,'ab');assert.equal(_steerUncertainBySid.size,1);
emitLeftover('ab',uncertainId);await tick();await tick();
assert.equal(inp.value,'ab');assert.equal(_steerUncertainBySid.size,0);
""")


def test_later_uncertain_steer_does_not_replace_earlier_recovery_record():
    # Greptile 4205443403: a second uncertain steer must not drop the first's record.
    _run(r"""
const p1=submitSteer();releaseSteer();assert.equal(await p1,false);
assert.equal(inp.value,'guidance');
// Second steer sent while the first's recovery draft is still shown.
assert.equal(await _trySteer('second',false),false);
assert.equal(inp.value,'guidance');assert.equal(_steerUncertainBySid.get('A').size,2);
emitLeftover('guidance',window._steerPending[0].id);await tick();await tick();await tick();
assert.equal(inp.value,'guidance','first steer recovery preserved');
assert.equal(_steerUncertainBySid.get('A').size,1,'second steer still tracked');
emitLeftover('second',window._steerPending.at(-1).id);await tick();await tick();
assert.equal(_steerUncertainBySid.size,0);
assert.equal(inp.value,'guidance','newer visible draft remains untouched');
assert.deepEqual(queues.A||[],[]);
""")


def test_erase_and_retype_identical_draft_before_leftover_keeps_pending_save():
    # Review 5441028456 item 2: the retyped draft is newer, not the restored one.
    _run(r"""
const p=submitSteer();releaseSteer();assert.equal(await p,false);
assert.equal(inp.value,'guidance');
inp.value='';_saveComposerDraft('A',inp.value,[]);          // user clears (input event)
inp.value='guidance';_saveComposerDraft('A',inp.value,[]);  // and deliberately retypes it
emitLeftover('guidance',window._steerPending.at(-1).id);await tick();await tick();await tick();
assert.equal(inp.value,'guidance','newer identical draft stays visible');
await sleep(450);
assert.equal(drafts.A&&drafts.A.text,'guidance','newer identical draft save still lands');
finalChecks();
""")


def test_many_accepted_ids_do_not_settle_uncertain_steer():
    _run(r"""
steerReplies.push({accepted:true,fallback:null,stream_id:'runA'});
assert.equal(await _trySteer('accepted body',false),true);
for(let i=0;i<12;i++){steerReplies.push({accepted:true,fallback:null,stream_id:'runA'});assert.equal(await _trySteer('other-'+i,false),true);}
const acceptedId=window._steerPending[0].id;
const p=_trySteer('accepted intro',false);releaseSteer();assert.equal(await p,false);
const uncertainId=window._steerPending.at(-1).id;
emitLeftover('accepted body',acceptedId);await tick();await tick();await tick();
assert.equal(inp.value,'accepted intro');assert.equal(_steerUncertainBySid.get('A').size,1);
emitLeftover('accepted intro',uncertainId);await tick();await tick();await tick();
assert.equal(inp.value,'accepted intro');assert.equal(_steerUncertainBySid.size,0);
""")


def test_newline_rich_leftover_reconciles_through_the_listener():
    # Review 5479049117 item 2 / Greptile 4237663958: 6000 lines then the steer;
    # the matcher must not overflow the stack inside the leftover listener.
    _run(r"""
const p=submitSteer();releaseSteer();assert.equal(await p,false);
assert.equal(inp.value,'guidance');
const big=Array(6000).fill('x').join('\n')+'\nguidance';
emitLeftover(big,window._steerPending.at(-1).id);await tick();await tick();await tick();
assert.equal((queues.A||[]).length,0,'leftover is not auto-queued');
assert.equal(inp.value,'guidance','recovery text preserved');assert.equal(_steerUncertainBySid.size,0,'record settled');
""")


def test_steer_post_is_never_retried_and_lost_reply_is_uncertain():
    # Greptile 4237625013: api() retries network errors by default; a steer must
    # be sent once, and a reply lost in transit keeps an uncertain record.
    _run(r"""
const realApi=api;let steerCalls=0,steerOpts=null;
api=async(path,opts)=>{
  if(path==='/api/chat/steer'){steerCalls++;steerOpts=opts;throw new TypeError('Failed to fetch');}
  return realApi(path,opts);
};
inp.value='';assert.equal(await _trySteer('guidance',false),false);
assert.equal(steerCalls,1);assert.equal(steerOpts.retries,0);
assert.equal(inp.value,'guidance');assert.equal(_steerUncertainBySid.get('A').size,1,'uncertain record kept');
emitLeftover('guidance',window._steerPending.at(-1).id);await tick();await tick();await tick();
assert.equal(inp.value,'guidance','lost-reply steer remains editable');assert.equal(_steerUncertainBySid.size,0);
""")


def test_accepted_reply_after_run_end_does_not_claim_next_runs_leftover():
    # Greptile 4237625020: an accepted reply arriving after done/cancel belongs to
    # the ended run and must not explain the next run's leftover.
    _run(r"""
let releaseLate;const lateGate=new Promise(r=>releaseLate=r);
const realApi=api;let n=0;
api=async(path,opts)=>{
  if(path==='/api/chat/steer'&&n++===0){await lateGate;return {accepted:true,fallback:null,stream_id:'runA'};}
  return realApi(path,opts);
};
const late=_trySteer('guidance',false);await tick();
_steerSettleTerminal('A');            // run A ends before the reply arrives
releaseLate();assert.equal(await late,true);
assert.equal(_steerAcceptedBySid.has('A'),false,'late accept not recorded for the next run');
// Next run: an uncertain 'guidance' steer, then a leftover of just 'guidance'.
inp.value='';const p=_trySteer('guidance',false);releaseSteer();assert.equal(await p,false);
emitLeftover('guidance',window._steerPending.at(-1).id);await tick();await tick();await tick();
assert.equal(inp.value,'guidance','new uncertain steer remains editable, not the old accepted one');
assert.equal(_steerUncertainBySid.size,0);
""")


def test_refresh_during_leftover_preserves_pending_local_save():
    _run(r'''
const p=submitSteer();releaseSteer();assert.equal(await p,false);
assert.equal(inp.value,'guidance');
_saveComposerDraft('A',inp.value,[]);   // pending debounced save keeps a local fallback
let releaseCas;casGate=new Promise(r=>releaseCas=r);
emitLeftover('guidance',window._steerPending.at(-1).id);await tick();
assert.ok(_composerDraftLocalFallbackBySid.has('A'),'local fallback still held');
inp.value='guidance';
assert.doesNotThrow(()=>_restoreComposerDraft({text:'guidance',files:[]},'A'));
assert.equal(inp.value,'guidance','restored local fallback remains visible');
releaseCas();await tick();await tick();await tick();await sleep(450);
assert.equal(drafts.A&&drafts.A.text||'','guidance');
''')
