"""Real-browser regression for a short paragraph after reserve handoff.

Run against an isolated loopback WebUI (default 127.0.0.1:8786). The probe uses
only synthetic sessions and never needs live credentials.
"""
import json
import os
import time

from playwright.sync_api import sync_playwright


BASE = os.environ.get('WEBUI_TEST_URL', 'http://127.0.0.1:8786/')

PROBE = r'''(async()=>{
  const sleep=ms=>new Promise(r=>setTimeout(r,ms));
  const messages=[];
  for(let i=0;i<12;i++){
    messages.push({role:'user',content:'Question '+i+': '+'context line for a tall transcript row. '.repeat(8)});
    messages.push({role:'assistant',content:'Answer '+i+': '+'A fairly long answer paragraph. '.repeat(8)});
  }
  const imported=await fetch('/api/session/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'Short paragraph reserve regression',messages})}).then(r=>r.json());
  const sid=imported.session.session_id;
  await loadSession(sid);
  const full=await fetch('/api/session?session_id='+encodeURIComponent(sid)+'&messages=1&resolve_model=0&msg_limit=all').then(r=>r.json());
  S.messages=full.session.messages; renderMessages({preserveScroll:false});
  await sleep(300);
  const el=document.getElementById('messages'),inner=document.getElementById('msgInner');
  const events=[]; let previousTop=el.scrollTop;
  el.addEventListener('scroll',()=>{events.push({top:el.scrollTop,height:el.scrollHeight,delta:el.scrollTop-previousTop});previousTop=el.scrollTop;});
  window._chatActivityDisplayMode='compact_worklog'; window._showThinking=true; window._simplifiedToolCalling=true; window._autoScrollFollow=true;
  S.busy=true; S.activeStreamId='run-old';
  const makeScene=rows=>({version:'activity_scene_v1',identity:{session_id:sid,stream_id:S.activeStreamId,run_id:S.activeStreamId},activity_rows:rows});
  const prose={row_id:'prose-long',local_id:'prose-long',role:'prose',text:'Off-screen paragraph '.repeat(80),status:'running',order_index:0,source_event_type:'token'};
  const shortProse={row_id:'prose-short',local_id:'prose-short',role:'prose',text:'This is the small paragraph.',status:'running',order_index:0,source_event_type:'token'};
  const tool=i=>({row_id:'tool:'+i,local_id:'tool-'+i,role:'tool',kind:'tool_call',source_event_type:'tool',status:'running',order_index:i,tool:{id:'tool-'+i,name:'terminal',tid:'tool-'+i,args:{command:'printf '+i},preview:'running',snippet:'running',done:false},payload:{tid:'tool-'+i}});
  const snap=label=>{
    const turn=document.getElementById('liveAssistantTurn'),viewport=el.getBoundingClientRect();
    const reserves=Array.from(inner.children).filter(n=>n.dataset&&n.dataset.anchorScrollReserve==='1');
    const rows=turn?Array.from(turn.querySelectorAll('[data-anchor-scene-row="1"]')):[];
    const short=rows.find(r=>r.textContent&&r.textContent.includes('This is the small paragraph'))||null;
    const rect=short?short.getBoundingClientRect():null;
    const reserve=reserves[0]||null,spacer=inner.querySelector('.tail-floor-spacer');
    const children=Array.from(inner.children);
    const spacerBetween=!!(reserve&&spacer&&turn&&children.indexOf(reserve)<children.indexOf(spacer)&&children.indexOf(spacer)<children.indexOf(turn));
    return {label,top:el.scrollTop,height:el.scrollHeight,maxTop:Math.max(0,el.scrollHeight-el.clientHeight),innerMin:inner.style.minHeight,turnExists:!!turn,placeholder:turn&&turn.dataset.anchorBlankPlaceholder||'',turnHeight:turn&&turn.offsetHeight,turnMin:turn&&turn.style.minHeight,rows:rows.length,rowText:rows.map(r=>r.textContent.trim().slice(0,60)),reserveCount:reserves.length,reserveHeight:reserves.reduce((n,r)=>n+(Number.parseFloat(r.style.height)||0),0),spacerBetweenReserveAndTurn:spacerBetween,shortFound:!!short,shortTop:rect?rect.top:0,shortBottom:rect?rect.bottom:0,shortVisible:rect?rect.bottom>viewport.top&&rect.top<viewport.bottom:false,shortFullyVisible:rect?rect.top>=viewport.top-1&&rect.bottom<=viewport.bottom+1:false,viewportTop:viewport.top,viewportBottom:viewport.bottom,pinned:_scrollPinned,userUnpinned:_messageUserUnpinned,tailFloor:el.__smoothTailFloor||0,chase:!!_smoothFollowRAF};
  };
  const render=async(rows,label)=>{const before=snap(label+'_before');const ret=renderLiveAnchorActivityScene(S.activeStreamId,makeScene(rows),{sessionId:sid});const immediate=snap(label+'_immediate');await sleep(150);return {label,before,immediate,ret,after:snap(label+'_after')};};
  await render([prose],'paragraph');
  el.scrollTop=el.scrollHeight-el.clientHeight; el.dispatchEvent(new Event('scroll'));
  await sleep(100);
  const toolResults=[];
  for(let i=1;i<=3;i++) toolResults.push(await render([tool(1),...Array.from({length:i-1},(_,j)=>tool(j+2))],'tool'+i));
  const oldTurn=document.getElementById('liveAssistantTurn');
  const oldBlocks=oldTurn&&oldTurn.querySelector('.assistant-turn-blocks');
  if(oldBlocks) oldBlocks.innerHTML='';
  removeThinking();
  const afterCleanup=snap('after_cleanup');
  S.activeStreamId='run-next'; S.busy=true;
  await sleep(50);
  const eventMark=events.length;
  const shortResult=await render([shortProse],'short');
  const samples=[];
  for(let frame=0;frame<10;frame++){await sleep(50);samples.push(snap('short_'+frame));}
  return {sid,toolResults,afterCleanup,shortResult,samples,events,shortEvents:events.slice(eventMark),errors:window.__qa_errors||[]};
})()'''


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=['--no-sandbox', '--disable-dev-shm-usage'])
        context = browser.new_context(viewport={'width': 780, 'height': 380})
        page = context.new_page()
        page_errors = []
        page.on('pageerror', lambda e: page_errors.append(str(e)))
        page.goto(BASE, wait_until='load')
        end = time.monotonic() + 30
        while not page.evaluate("typeof loadSession==='function' && S._bootReady===true"):
            if time.monotonic() >= end:
                raise RuntimeError(page_errors)
            page.wait_for_timeout(50)
        result = page.evaluate(PROBE)
        result['pageErrors'] = page_errors
        print(json.dumps(result, indent=2))
        context.close()
        browser.close()

    cleanup = result['afterCleanup']
    short = result['shortResult']['after']
    assert cleanup['reserveHeight'] > 0, 'probe did not create the off-screen reserve'
    assert short['spacerBetweenReserveAndTurn'], 'probe did not create the spacer/reserve/turn ordering'
    assert short['shortFullyVisible'], f"short paragraph remained below the viewport: {short}"
    assert short['reserveHeight'] < cleanup['reserveHeight'], f"orphan reserve was not transferred: {cleanup} -> {short}"
    assert not [event for event in result['shortEvents'] if event['delta'] < -1], f"new upward scroll events: {result['shortEvents']}"
    assert not result['pageErrors'], result['pageErrors']
    print('PASS: short paragraph is visible and the spacer-separated reserve transfers into content')


if __name__ == '__main__':
    main()
