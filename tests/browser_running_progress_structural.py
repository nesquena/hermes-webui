"""Real-browser regression for transparent Running -> Ran progress updates.

The probe checks the actual progress element and DOM identity. A second run
forces the in-place refresh to fail so a whole-card fallback must be detected.
"""
import json
import os
import time
from playwright.sync_api import sync_playwright

BASE = os.environ.get('WEBUI_TEST_URL', 'http://127.0.0.1:8786/')
PROBE = r'''(async(mutateFallback)=>{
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
  const oldCard=row.querySelector('.tool-card'),oldHeader=row.querySelector('.tool-card-header'),oldProgress=row.querySelector('.transparent-event-progress');
  if(mutateFallback)window._refreshToolCardRowInPlace=()=>false;
  const before=read();
  appendLiveToolCard(tc(true),{sessionId:sid,streamId:'run-progress'});
  await sleep(150);
  const after=read();
  const forwardCard=row.querySelector('.tool-card'),forwardHeader=row.querySelector('.tool-card-header'),forwardProgress=row.querySelector('.transparent-event-progress');
  const sameCard=!!oldCard&&oldCard===forwardCard&&oldCard.isConnected;
  const sameHeader=!!oldHeader&&oldHeader===forwardHeader&&oldHeader.isConnected;
  const sameProgress=!!oldProgress&&oldProgress===forwardProgress&&oldProgress.isConnected;
  appendLiveToolCard(tc(false),{sessionId:sid,streamId:'run-progress'});
  await sleep(150);
  const reverse=read();
  const reverseCard=row.querySelector('.tool-card'),reverseHeader=row.querySelector('.tool-card-header'),reverseProgress=row.querySelector('.transparent-event-progress');
  const reverseSameCard=!!forwardCard&&forwardCard===reverseCard&&reverseCard.isConnected;
  const reverseSameHeader=!!forwardHeader&&forwardHeader===reverseHeader&&forwardHeader.isConnected;
  const reverseSameProgress=!!forwardProgress&&forwardProgress===reverseProgress&&forwardProgress.isConnected;
  return {sid,oldProgressPresent:!!oldProgress,sameCard,sameHeader,sameProgress,reverseSameCard,reverseSameHeader,reverseSameProgress,before,after,reverse,pageErrors:window.__qa_errors||[]};
})'''


def run_probe(mutate_fallback):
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
        result = page.evaluate(PROBE, mutate_fallback)
        result['pageErrors'] = page_errors
        context.close()
        browser.close()
        return result


normal = run_probe(False)
mutated = run_probe(True)
print(json.dumps({'normal': normal, 'forced_fallback_mutation': mutated}, indent=2))
assert not normal.get('missingRow'), normal
assert normal['oldProgressPresent'], normal
for key in ('sameCard', 'sameHeader', 'sameProgress', 'reverseSameCard', 'reverseSameHeader', 'reverseSameProgress'):
    assert normal[key] is True, (key, normal)
assert normal['before']['percent'] == '60%', normal
assert normal['before']['running'] == '1', normal
assert normal['after']['percent'] == '100%', normal
assert normal['after']['running'] is None, normal
assert normal['after']['css'] == '100%', normal
assert normal['reverse']['percent'] == '60%', normal
assert normal['reverse']['running'] == '1', normal
assert normal['reverse']['css'] == '60%', normal
# A forced whole-row fallback must replace at least one original node.
assert not (mutated['sameCard'] and mutated['sameHeader'] and mutated['sameProgress']), mutated
assert not normal['pageErrors'] and not mutated['pageErrors'], (normal['pageErrors'], mutated['pageErrors'])
print('PASS: progress updates preserve card/header/progress identity and the fallback mutation is detected')
