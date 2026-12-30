"""Real-browser regression for Running -> Ran with newly appearing result detail.

Run against an isolated loopback WebUI (default 127.0.0.1:8786). The probe uses
only synthetic sessions and checks DOM identity, not just source text.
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
  const imported=await fetch('/api/session/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'Structural running status synthetic',messages})}).then(r=>r.json());
  const sid=imported.session.session_id;
  await loadSession(sid);
  const full=await fetch('/api/session?session_id='+encodeURIComponent(sid)+'&messages=1&resolve_model=0&msg_limit=all').then(r=>r.json());
  S.messages=full.session.messages;renderMessages({preserveScroll:false});await sleep(600);
  window._chatActivityDisplayMode='compact_worklog';window._showThinking=true;window._simplifiedToolCalling=true;window._autoScrollFollow=true;
  S.busy=true;S.activeStreamId='run-structural';
  const tc=done=>({tid:'tool-1',id:'tool-1',name:'terminal',args:{command:'printf hello'},preview:done?'Ran a command':'Running a command',snippet:done?'hello':'',done});
  appendLiveToolCard(tc(false),{sessionId:sid,streamId:'run-structural'});await sleep(200);
  const turn=document.getElementById('liveAssistantTurn');
  if(!turn)return {sid,missingTurn:true,liveOwner:isLiveAnchorActivitySceneOwner('run-structural'),body:document.body.innerText.slice(-1200)};
  const row=turn.querySelector('.tool-card-row[data-live-tid="tool-1"]');
  if(!row)return {sid,missingRow:true,liveOwner:isLiveAnchorActivitySceneOwner('run-structural'),finalOnly:isFinalAnswerOnlyMode(),transparent:isTransparentStream(),session:S.session,activeStreamId:S.activeStreamId,busy:S.busy,turnText:turn.textContent.slice(-1200),turnHTML:turn.innerHTML.slice(-2000)};
  const oldCard=row.querySelector('.tool-card'),oldHeader=row.querySelector('.tool-card-header');
  const directRefreshResult=_refreshToolCardRowInPlace(row.cloneNode(true),buildToolCard(tc(true)));
  const el=document.getElementById('messages');el.scrollTop=el.scrollHeight-el.clientHeight;el.dispatchEvent(new Event('scroll'));await sleep(50);
  const topBefore=el.scrollTop;
  appendLiveToolCard(tc(true),{sessionId:sid,streamId:'run-structural'});
  const newCard=row.querySelector('.tool-card'),newHeader=row.querySelector('.tool-card-header');
  await sleep(100);
  const forwardText=row.textContent,forwardTopAfter=el.scrollTop;
  const reverseCard=row.querySelector('.tool-card'),reverseHeader=row.querySelector('.tool-card-header');
  reverseCard.classList.add('open');
  const reverseTopBefore=el.scrollTop;
  appendLiveToolCard(tc(false),{sessionId:sid,streamId:'run-structural'});
  const reverseNewCard=row.querySelector('.tool-card'),reverseNewHeader=row.querySelector('.tool-card-header');
  await sleep(100);
  return {sid,directRefreshResult,sameCard:oldCard===newCard&&oldCard.isConnected,sameHeader:oldHeader===newHeader&&oldHeader.isConnected,rowConnected:row.isConnected,text:forwardText,topBefore,topAfter:forwardTopAfter,reverseSameCard:reverseCard===reverseNewCard&&reverseCard.isConnected,reverseSameHeader:reverseHeader===reverseNewHeader&&reverseHeader.isConnected,reverseOpen:reverseNewCard.classList.contains('open'),reverseText:row.textContent,reverseTopBefore,reverseTopAfter:el.scrollTop,pageErrors:window.__qa_errors||[]};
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

assert result['directRefreshResult'] is True, result
assert result['sameCard'] is True, result
assert result['sameHeader'] is True, result
assert result['rowConnected'] is True, result
assert 'Ran a command' in result['text'], result
assert result['topAfter'] >= result['topBefore'] - 1, result
assert result['reverseSameCard'] is True, result
assert result['reverseSameHeader'] is True, result
assert result['reverseOpen'] is True, result
assert 'Running a command' in result['reverseText'], result
assert result['reverseTopAfter'] >= result['reverseTopBefore'] - 1, result
assert not result['pageErrors'], result['pageErrors']
print('PASS: Running/Ran transitions preserve the card/header, open state, and scroll position')
