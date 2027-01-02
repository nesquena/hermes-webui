"""Browser regression for write completion through the real anchor event path."""
import time

import pytest

from tests._pytest_port import BASE


PROBE = r'''(async(mode)=>{
  const sleep=ms=>new Promise(r=>setTimeout(r,ms));
  const messages=[];
  for(let i=0;i<12;i++){
    messages.push({role:'user',content:'Question '+i+': '+'context row for a tall transcript. '.repeat(10)});
    messages.push({role:'assistant',content:'Answer '+i+': '+'answer paragraph. '.repeat(10)});
  }
  const imported=await fetch('/api/session/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'Patch completion identity '+mode,messages})}).then(r=>r.json());
  const sid=imported.session.session_id;
  await loadSession(sid);
  const full=await fetch('/api/session?session_id='+encodeURIComponent(sid)+'&messages=1&resolve_model=0&msg_limit=all').then(r=>r.json());
  window._virtualizeTranscript=false; S.messages=full.session.messages;
  renderMessages({preserveScroll:false}); await sleep(300);
  window._chatActivityDisplayMode=mode;
  window._transparentStream=mode==='transparent_stream';
  window._showThinking=true; window._simplifiedToolCalling=true; window._autoScrollFollow=true;
  window.EventSource=class{constructor(url){this.url=url;this.readyState=1;}addEventListener(){}close(){this.readyState=2;}};
  const stream='run-patch-identity-'+mode;
  attachLiveStream(sid,stream); S.busy=true; S.activeStreamId=stream;
  const registry=window._liveAnchorRegistries&&window._liveAnchorRegistries.get(stream);
  if(!registry)return {sid,mode,missingRegistry:true};
  const apply=(source,seq,done)=>window.HermesAssistantTurnAnchors.applyAssistantTurnAnchorSourceEvent(registry,{
    source_event_type:source,event_id:stream+':'+seq,seq,local_id:'patch-event',
    run_id:stream,stream_id:stream,
    payload:{tool_call_id:'patch-event',name:'patch',args:{path:'/workspace/ran_settle_offscreen_probe.py',new_string:'new text',old_string:'old text'},preview:done?'{"success":true}':'',snippet:done?'{"success":true,"diff":"--- old\\n+++ new\\n"}':'',result:done?{success:true}:null,done,is_error:false}
  },{session_id:sid,stream_id:stream,run_id:stream});
  const render=()=>_renderLiveAnchorActivitySceneForStream(stream,sid,{mode});
  apply('tool',1,false); render(); await sleep(150);
  const turn=document.getElementById('liveAssistantTurn');
  const row=turn&&turn.querySelector('[data-anchor-row-role="tool"]');
  if(!row)return {sid,mode,missingRow:true,body:document.body.innerText.slice(-1800)};
  const card=row.querySelector('.tool-card'),header=row.querySelector('.tool-card-header');
  const detail=row.querySelector('.tool-card-detail'),lead=detail&&detail.querySelector('.tool-card-detail-lead'),args=detail&&detail.querySelector('.tool-card-args');
  apply('tool_complete',2,true); render(); await sleep(150);
  const current=turn.querySelector('[data-anchor-row-role="tool"]');
  const currentDetail=current&&current.querySelector('.tool-card-detail');
  const currentLead=currentDetail&&currentDetail.querySelector('.tool-card-detail-lead');
  const currentArgs=currentDetail&&currentDetail.querySelector('.tool-card-args');
  return {sid,mode,sameRow:!!current&&current===row&&row.isConnected,
    sameCard:!!current&&current.querySelector('.tool-card')===card&&card.isConnected,
    sameHeader:!!current&&current.querySelector('.tool-card-header')===header&&header.isConnected,
    sameDetail:!!currentDetail&&currentDetail===detail&&detail.isConnected,
    sameLead:!!currentLead&&currentLead===lead&&lead.isConnected,sameArgs:!!currentArgs&&currentArgs===args&&args.isConnected,
    hasResult:!!current&&!!current.querySelector('.tool-card-result'),
    label:current&&current.getAttribute('data-tool-action-label'),
    text:current?current.textContent.replace(/\s+/g,' ').trim():''};
})'''


def run_probe(mode):
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        except Exception as exc:
            pytest.skip(f"chromium unavailable: {exc}")
        context = browser.new_context(viewport={"width": 780, "height": 380})
        try:
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(BASE, wait_until="load")
            end = time.monotonic() + 30
            while not page.evaluate("typeof loadSession==='function' && S._bootReady===true"):
                if time.monotonic() >= end:
                    raise RuntimeError(errors)
                page.wait_for_timeout(50)
            result = page.evaluate(PROBE, mode)
            result["pageErrors"] = errors
            return result
        finally:
            context.close()
            browser.close()


@pytest.mark.parametrize("mode", ["compact_worklog", "transparent_stream"])
def test_patch_completion_reuses_anchor_row(test_server, mode):
    result = run_probe(mode)
    assert not result.get("missingRegistry") and not result.get("missingRow"), result
    assert result["label"] == "Updated ran_settle_offscreen_probe.py", result
    assert result["hasResult"], result
    assert result["sameRow"] and result["sameCard"] and result["sameHeader"], result
    assert result["sameDetail"] and result["sameLead"] and result["sameArgs"], result
    assert not result["pageErrors"], result
