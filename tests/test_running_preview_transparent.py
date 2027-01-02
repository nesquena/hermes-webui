"""Behavioral regression for transparent live tool-preview redraws.

Run against the isolated test server configured by tests.conftest. The probe uses
synthetic sessions and the real anchor-scene renderer.
"""
import time

import pytest

from tests._pytest_port import BASE

PROBE = r'''(async(mutateFallback)=>{
  const sleep=ms=>new Promise(r=>setTimeout(r,ms));
  const messages=[];
  for(let i=0;i<12;i++){
    messages.push({role:'user',content:'Question '+i+': '+'context line for a tall transcript row. '.repeat(12)});
    messages.push({role:'assistant',content:'Answer '+i+': '+'A long answer paragraph. '.repeat(12)});
  }
  const imported=await fetch('/api/session/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'Transparent running preview regression',messages})}).then(r=>r.json());
  const sid=imported.session.session_id;
  await loadSession(sid);
  const full=await fetch('/api/session?session_id='+encodeURIComponent(sid)+'&messages=1&resolve_model=0&msg_limit=all').then(r=>r.json());
  window._virtualizeTranscript=false;
  S.messages=full.session.messages;
  renderMessages({preserveScroll:false});
  await sleep(300);
  window._chatActivityDisplayMode='transparent_stream';
  window._transparentStream=true;
  window._showThinking=true;
  window._simplifiedToolCalling=true;
  window._autoScrollFollow=true;
  window.EventSource=class{constructor(url){this.url=url;this.readyState=1;}addEventListener(){}close(){this.readyState=2;}};
  const stream='run-running-preview';
  attachLiveStream(sid,stream);
  S.busy=true; S.activeStreamId=stream;
  const makeScene=rows=>({version:'activity_scene_v1',identity:{session_id:sid,stream_id:stream,run_id:stream},activity_rows:rows});
  const prose=()=>({row_id:'prose-preview',local_id:'prose-preview',role:'prose',text:'Before the tool.',status:'completed',order_index:0,source_event_type:'token'});
  const tool=(preview,done=false)=>({row_id:'tool-preview',local_id:'tool-preview',role:'tool',kind:'tool_call',source_event_type:'tool',status:done?'completed':'running',order_index:1,tool:{id:'tool-preview',name:'terminal',tid:'tool-preview',args:{command:'printf hello'},preview,snippet:done?'hello':'',done},payload:{tid:'tool-preview'}});
  const render=async(preview,done)=>{
    renderLiveAnchorActivityScene(stream,makeScene([prose(),tool(preview,done)]),{sessionId:sid});
    await sleep(60);
  };
  await render('Running Printf...',false);
  const turn=document.getElementById('liveAssistantTurn');
  const row=turn&&turn.querySelector('[data-anchor-row-role="tool"]');
  if(!row)return {sid,missingRow:true,body:document.body.innerText.slice(-1200)};
  const card=row.querySelector('.tool-card'),header=row.querySelector('.tool-card-header');
  if(mutateFallback)window._refreshToolCardRowInPlace=()=>false;
  const updates=[];
  for(const [preview,done,label] of [
    ['Running Printf...',false,'running_printf_same'],
    ['Running a command...',false,'running_command'],
    ['Running Printf...',false,'running_printf_again'],
    ['Ran Printf...',true,'completed'],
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


def test_transparent_running_preview_updates_preserve_card_and_header(test_server):
    normal = run_probe(False)
    assert not normal.get("missingRow"), normal
    for update in normal["updates"]:
        assert update["rowConnected"], (update, normal)
        assert update["sameCard"], (update, normal)
        assert update["sameHeader"], (update, normal)
    assert "Running a command..." in normal["updates"][1]["text"], normal
    assert "Running Printf..." in normal["updates"][2]["text"], normal

    mutated = run_probe(True)
    assert not mutated.get("missingRow"), mutated
    changed = mutated["updates"][1]
    assert not (changed["sameCard"] and changed["sameHeader"]), (changed, mutated)
    assert not normal["pageErrors"] and not mutated["pageErrors"], (normal, mutated)
