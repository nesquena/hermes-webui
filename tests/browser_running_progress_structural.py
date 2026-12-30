"""Real-browser regression for transparent Running -> Ran progress updates.

Run against an isolated loopback WebUI. The probe uses only synthetic sessions
and checks the actual progress element, not just source text.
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
  const imported=await fetch('/api/session/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'Transparent progress synthetic',messages})}).then(r=>r.json());
  const sid=imported.session.session_id;
  await loadSession(sid);
  const full=await fetch('/api/session?session_id='+encodeURIComponent(sid)+'&messages=1&resolve_model=0&msg_limit=all').then(r=>r.json());
  S.messages=full.session.messages;renderMessages({preserveScroll:false});await sleep(600);
  window._chatActivityDisplayMode='transparent_stream';
  window._transparentStream=true;
  window._showThinking=true;window._autoScrollFollow=true;
  S.busy=true;S.activeStreamId='run-progress';
  const tc=done=>({tid:'tool-progress',id:'tool-progress',name:'terminal',args:{command:'printf hello'},preview:done?'Ran a command':'Running a command',snippet:done?'hello':'',done});
  appendLiveToolCard(tc(false),{sessionId:sid,streamId:'run-progress'});
  await sleep(600);
  const row=document.querySelector('.transparent-event-row[data-live-tid="tool-progress"],.tool-card-row[data-live-tid="tool-progress"]');
  if(!row)return {sid,missingRow:true,mode:chatActivityMode(),transparent:isTransparentStream(),turn:document.getElementById('liveAssistantTurn')?.innerHTML.slice(-2500)};
  const read=()=>{
    const card=row.querySelector('.tool-card');
    const progress=row.querySelector('.transparent-event-progress');
    return {card:!!card,running:progress?.getAttribute('data-progress-running')||null,percent:progress?.getAttribute('data-progress-percent')||null,css:progress?.style.getPropertyValue('--transparent-progress-percent')||null,text:row.textContent};
  };
  const before=read();
  appendLiveToolCard(tc(true),{sessionId:sid,streamId:'run-progress'});
  await sleep(150);
  const after=read();
  appendLiveToolCard(tc(false),{sessionId:sid,streamId:'run-progress'});
  await sleep(150);
  const reverse=read();
  return {sid,before,after,reverse,pageErrors:window.__qa_errors||[]};
})()'''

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

assert not result.get('missingRow'), result
assert result['before']['percent'] == '60%', result
assert result['before']['running'] == '1', result
assert result['after']['percent'] == '100%', result
assert result['after']['running'] is None, result
assert result['after']['css'] == '100%', result
assert result['reverse']['percent'] == '60%', result
assert result['reverse']['running'] == '1', result
assert result['reverse']['css'] == '60%', result
assert not result['pageErrors'], result['pageErrors']
print('PASS: transparent Running/Ran progress updates reach 100% and return to 60%')
