"""Real-browser regression for the off-screen paragraph/toolcall upward jump.

Run against an isolated, unauthenticated loopback WebUI (the default is 8786).
The script imports a synthetic session; it never needs live credentials.
"""
import json
import os
import time

from playwright.sync_api import sync_playwright


BASE = os.environ.get('WEBUI_TEST_URL', 'http://127.0.0.1:8786/')

PROBE = r'''(async()=>{
  const messages=[];
  for(let i=0;i<20;i++){
    messages.push({role:'user',content:'Question '+i+': '+'context line for a tall transcript row. '.repeat(8)});
    messages.push({role:'assistant',content:'Answer '+i+': '+'A fairly long answer paragraph. '.repeat(8)});
  }
  const imported=await fetch('/api/session/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'Scroll probe synthetic',messages})}).then(r=>r.json());
  const sid=imported.session.session_id;
  window.__probeSid=sid;
  await loadSession(sid);
  const full=await fetch('/api/session?session_id='+encodeURIComponent(sid)+'&messages=1&resolve_model=0&msg_limit=all').then(r=>r.json());
  S.messages=full.session.messages; renderMessages({preserveScroll:false});
  await new Promise(r=>setTimeout(r,300));
  const el=document.getElementById('messages');
  window._chatActivityDisplayMode='compact_worklog'; window._showThinking=true; window._simplifiedToolCalling=true;
  S.busy=true; S.activeStreamId='run-probe';
  const events=[]; let previousTop=el.scrollTop;
  el.addEventListener('scroll',()=>{events.push({top:el.scrollTop,height:el.scrollHeight,delta:el.scrollTop-previousTop});previousTop=el.scrollTop;});
  const makeScene=rows=>({version:'activity_scene_v1',identity:{session_id:sid,stream_id:'run-probe',run_id:'run-probe'},activity_rows:rows});
  const prose={row_id:'prose-1',local_id:'prose-1',role:'prose',text:'Off-screen paragraph '.repeat(80),status:'running',order_index:0,source_event_type:'token'};
  const tool=i=>({row_id:'tool:'+i,local_id:'tool-'+i,role:'tool',kind:'tool_call',source_event_type:'tool',status:'running',order_index:i,tool:{id:'tool-'+i,name:'terminal',tid:'tool-'+i,args:{command:'printf '+i},preview:'running',snippet:'running',done:false},payload:{tid:'tool-'+i}});
  const snap=label=>{
    const turn=document.getElementById('liveAssistantTurn'),inner=document.getElementById('msgInner'),rows=turn?Array.from(turn.querySelectorAll('[data-anchor-scene-row="1"]')):[],viewport=el.getBoundingClientRect();
    const allSurfaces=turn?Array.from(turn.querySelectorAll('[data-anchor-scene-row="1"],.tool-worklog-tool-group-label,.tool-call-group-label,.tool-worklog-label')).filter(row=>{
      const body=row.closest('.tool-group-body,.tool-worklog-tool-group-body');
      if(!body)return true;
      if(body.offsetHeight===0||getComputedStyle(body).maxHeight==='0px')return false;
      const r=row.getBoundingClientRect(),b=body.getBoundingClientRect();
      return r.bottom>b.top&&r.top<b.bottom;
    }):[];
    const visibleSurfaces=allSurfaces.filter(row=>{const r=row.getBoundingClientRect();return r.bottom>viewport.top&&r.top<viewport.bottom;});
    const lastSurface=allSurfaces.length?allSurfaces[allSurfaces.length-1]:null;
    const lastRect=lastSurface?lastSurface.getBoundingClientRect():null;
    const reserve=turn&&turn.previousElementSibling&&turn.previousElementSibling.dataset.anchorScrollReserve==='1'?turn.previousElementSibling:null;
    return {label,top:el.scrollTop,height:el.scrollHeight,maxTop:Math.max(0,el.scrollHeight-el.clientHeight),innerMin:inner.style.minHeight,innerTop:inner?inner.getBoundingClientRect().top:0,innerBottom:inner?inner.getBoundingClientRect().bottom:0,turnHeight:turn&&turn.offsetHeight,turnScrollHeight:turn&&turn.scrollHeight,turnMin:turn&&turn.style.minHeight,rowHeight:rows.length?rows[0].offsetHeight:0,rows:rows.length,visibleRows:visibleSurfaces.length,lastRowVisible:lastSurface?visibleSurfaces.includes(lastSurface):false,lastRowFullyVisible:lastRect?lastRect.top>=viewport.top-1&&lastRect.bottom<=viewport.bottom+1:false,lastRowText:lastSurface?lastSurface.textContent.trim().slice(0,80):'',lastRowTop:lastRect?lastRect.top:0,lastRowBottom:lastRect?lastRect.bottom:0,viewportTop:viewport.top,viewportBottom:viewport.bottom,reserveHeight:reserve?Number.parseFloat(reserve.style.height)||0:0,reserveTop:reserve?reserve.getBoundingClientRect().top:0,reserveBottom:reserve?reserve.getBoundingClientRect().bottom:0};
  };
  const render=async(rows,label)=>{window.__probeScene=makeScene(rows);const before=snap(label+'_before');const ret=renderLiveAnchorActivityScene('run-probe',window.__probeScene,{sessionId:sid});await new Promise(r=>setTimeout(r,150));return {label,before,ret,after:snap(label+'_after')};};
  const paragraph=await render([prose],'paragraph');
  el.scrollTop=el.scrollHeight-el.clientHeight; el.dispatchEvent(new Event('scroll'));
  await new Promise(r=>setTimeout(r,100));
  const toolResults=[];
  for(let i=1;i<=3;i++) toolResults.push(await render([tool(1),...Array.from({length:i-1},(_,j)=>tool(j+2))],'tool'+i));
  const handoffHead=document.querySelector('#liveAssistantTurn .tool-group-head');
  if(handoffHead) handoffHead.click();
  await new Promise(r=>setTimeout(r,450));
  const handoffBefore=snap('handoff_before');
  const handoffRows=Array.from({length:20},(_,j)=>tool(j+1));
  window.__probeScene=makeScene(handoffRows);
  renderLiveAnchorActivityScene('run-probe',window.__probeScene,{sessionId:sid});
  const handoffSamples=[];
  for(let frame=0;frame<60;frame++){
    await new Promise(r=>setTimeout(r,50));
    const current=snap('handoff_'+frame);
    handoffSamples.push(current);
    // The final assertion checks the content-bottom anchor, so wait for the
    // actual tail rather than accepting a one-pixel-early chase frame.
    if(current.top>=current.maxTop&&current.lastRowFullyVisible) break;
  }
  return {sid,paragraph,toolResults,handoff:{before:handoffBefore,samples:handoffSamples},events,errors:window.__qa_errors||[]};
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
        screenshot = os.environ.get('SCREENSHOT')
        if screenshot:
            page.screenshot(path=screenshot, full_page=False)
        print(json.dumps(result, indent=2))
        context.close()
        browser.close()

    first = result['toolResults'][0]
    before, after = first['before'], first['after']
    assert before['rowHeight'] > after['rowHeight'], 'repro did not shrink the actual live row'
    assert before['top'] >= before['maxTop'] - 1, 'reader was not at the paragraph tail'
    for step in result['toolResults']:
        assert step['after']['lastRowVisible'], f"latest reader surface is not visible in {step['label']}: {step['after']}"
        upward = step['before']['top'] - step['after']['top']
        assert upward <= 1, f"upward jump {upward}px in {step['label']}: {step}"
    handoff = result['handoff']
    samples = handoff['samples']
    assert samples, 'expanded handoff produced no browser samples'
    previous_top = handoff['before']['top']
    for sample in samples:
        upward = previous_top - sample['top']
        assert upward <= 1, f"upward jump {upward}px during expanded handoff: {sample}"
        previous_top = sample['top']
    final = samples[-1]
    assert final['top'] > handoff['before']['top'] + 1, f"chase did not glide downward: {handoff}"
    assert handoff['before']['reserveHeight'] > final['reserveHeight'], f"reserve did not transfer into content: {handoff}"
    assert final['lastRowFullyVisible'], f"newest expanded row is not fully visible: {final}"
    assert final['top'] >= final['maxTop'] - 1, f"chase did not reach the expanded tail: {final}"
    assert final['reserveHeight'] == 0, f"off-screen reserve did not finish transferring: {final}"
    assert abs(final['innerBottom'] - final['viewportBottom']) <= 1, f"content bottom is not anchored to the viewport: {final}"
    negative_events = [event for event in result['events'] if event['delta'] < -1]
    assert not negative_events, f'negative scroll events: {negative_events}'
    assert not result['pageErrors'], result['pageErrors']
    print('PASS: no upward jump; reserve transferred to zero and the chase glided to the expanded tail')


if __name__ == '__main__':
    main()
