"""Behavioral regression for generic Running/Ran compact tool-card updates."""
import time

import pytest

from tests._pytest_port import BASE

PROBE = r'''(async(mutateFallback)=>{
  const sleep=ms=>new Promise(r=>setTimeout(r,ms));
  const messages=[];
  for(let i=0;i<12;i++){
    messages.push({role:'user',content:'Question '+i+': '+'context row. '.repeat(12)});
    messages.push({role:'assistant',content:'Answer '+i+': '+'answer paragraph. '.repeat(12)});
  }
  const imported=await fetch('/api/session/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'Generic command status regression',messages})}).then(r=>r.json());
  const sid=imported.session.session_id;
  await loadSession(sid);
  const full=await fetch('/api/session?session_id='+encodeURIComponent(sid)+'&messages=1&resolve_model=0&msg_limit=all').then(r=>r.json());
  window._virtualizeTranscript=false;
  S.messages=full.session.messages;
  renderMessages({preserveScroll:false});
  await sleep(300);
  window._chatActivityDisplayMode='compact_worklog';
  window._transparentStream=false;
  window._showThinking=true;
  window._simplifiedToolCalling=true;
  window._autoScrollFollow=true;
  window.EventSource=class{constructor(url){this.url=url;this.readyState=1;}addEventListener(){}close(){this.readyState=2;}};
  const stream='run-generic-command';
  attachLiveStream(sid,stream);
  S.busy=true; S.activeStreamId=stream;
  const makeScene=rows=>({version:'activity_scene_v1',identity:{session_id:sid,stream_id:stream,run_id:stream},activity_rows:rows});
  const prose=()=>({row_id:'prose-generic',local_id:'prose-generic',role:'prose',text:'Before the tool.',status:'completed',order_index:0,source_event_type:'token'});
  const tool=(preview,done=false)=>({row_id:'tool-generic',local_id:'tool-generic',role:'tool',kind:'tool_call',source_event_type:'tool',status:done?'completed':'running',order_index:1,tool:{id:'tool-generic',name:'terminal',tid:'tool-generic',args:{},preview,snippet:done?'hello':'',done},payload:{tid:'tool-generic'}});
  const render=async(preview,done)=>{
    renderLiveAnchorActivityScene(stream,makeScene([prose(),tool(preview,done)]),{sessionId:sid});
    await sleep(60);
  };
  await render('Running a command...',false);
  const turn=document.getElementById('liveAssistantTurn');
  const row=turn&&turn.querySelector('[data-anchor-row-role="tool"]');
  if(!row)return {sid,missingRow:true,body:document.body.innerText.slice(-1200)};
  const card=row.querySelector('.tool-card'),header=row.querySelector('.tool-card-header');
  if(mutateFallback)window._refreshToolCardRowInPlace=()=>false;
  const updates=[];
  for(const [preview,done,label] of [
    ['Ran a command...',true,'completed'],
    ['Running a command...',false,'running_again'],
  ]){
    await render(preview,done);
    const current=turn.querySelector('[data-anchor-row-role="tool"]');
    updates.push({label,sameCard:!!current&&current.querySelector('.tool-card')===card&&card.isConnected,sameHeader:!!current&&current.querySelector('.tool-card-header')===header&&header.isConnected,rowConnected:!!current&&current.isConnected,text:current?current.textContent.replace(/\s+/g,' ').trim():''});
  }
  return {sid,updates,pageErrors:window.__qa_errors||[]};
})'''


def run_probe(mutate_fallback):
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
            result = page.evaluate(PROBE, mutate_fallback)
            result["pageErrors"] = errors
            return result
        finally:
            context.close()
            browser.close()


def test_generic_running_and_ran_updates_preserve_card_and_header(test_server):
    normal = run_probe(False)
    assert not normal.get("missingRow"), normal
    for update in normal["updates"]:
        assert update["rowConnected"], (update, normal)
        assert update["sameCard"], (update, normal)
        assert update["sameHeader"], (update, normal)
    assert "Ran a command" in normal["updates"][0]["text"], normal
    assert "Running a command" in normal["updates"][1]["text"], normal

    mutated = run_probe(True)
    assert not mutated.get("missingRow"), mutated
    changed = mutated["updates"][0]
    assert not (changed["sameCard"] and changed["sameHeader"]), (changed, mutated)
    assert not normal["pageErrors"] and not mutated["pageErrors"], (normal, mutated)
