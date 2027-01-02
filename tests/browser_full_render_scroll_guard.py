"""Real-browser regression for pinned full-render height guarding.

The normal run executes renderMessages() with the production guard. The second
run replaces that guard with a null-returning mutation and must expose the
browser's upward clamp, proving the regression is behaviorally sensitive.
"""
import json
import os
import time
from playwright.sync_api import sync_playwright

BASE = os.environ.get('WEBUI_TEST_URL', 'http://127.0.0.1:8786/')
PROBE = r'''(async(guardEnabled)=>{
  const sleep=ms=>new Promise(r=>setTimeout(r,ms));
  const messages=[];
  for(let i=0;i<24;i++){
    messages.push({role:'user',content:'Q'+i+': '+'context line. '.repeat(40)});
    messages.push({role:'assistant',content:'A'+i+': '+'answer line. '.repeat(40)});
  }
  const imported=await fetch('/api/session/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'Full render guard regression',messages})}).then(r=>r.json());
  const sid=imported.session.session_id;
  await loadSession(sid);
  const full=await fetch('/api/session?session_id='+encodeURIComponent(sid)+'&messages=1&resolve_model=0&msg_limit=all').then(r=>r.json());
  window._virtualizeTranscript=false;
  S.messages=full.session.messages;renderMessages({preserveScroll:false});await sleep(300);
  const el=document.getElementById('messages'),inner=document.getElementById('msgInner');
  el.scrollTop=el.scrollHeight-el.clientHeight;el.dispatchEvent(new Event('scroll'));await sleep(100);
  if(!guardEnabled)window._prepareLiveAnchorScrollRebuildGuard=()=>({readerAwayFromBottom:false,release:null});
  const events=[];let previous=el.scrollTop;
  el.addEventListener('scroll',()=>{events.push({top:el.scrollTop,height:el.scrollHeight,delta:el.scrollTop-previous});previous=el.scrollTop;});
  const snap=label=>({label,top:el.scrollTop,height:el.scrollHeight,clientHeight:el.clientHeight,minHeight:inner.style.minHeight,textChars:(inner.textContent||'').length,busy:S.busy,activeStreamId:S.activeStreamId});
  const before=snap('before');
  S.busy=true;S.activeStreamId=null;S.messages=full.session.messages.slice(0,12);renderMessages();
  const collapsed=snap('collapsed_forced_layout');void el.scrollHeight;
  S.messages=full.session.messages;S.messages.push({role:'user',content:'new prompt'});renderMessages({preserveScroll:true});void el.scrollHeight;
  const regrown=snap('regrown_forced_layout');await sleep(500);const last=snap('last');
  return {sid,before,collapsed,regrown,last,events,pageErrors:window.__qa_errors||[]};
})'''


def run_probe(guard_enabled):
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
        result = page.evaluate(PROBE, guard_enabled)
        result['pageErrors'] = page_errors
        context.close()
        browser.close()
        return result


normal = run_probe(True)
mutated = run_probe(False)
print(json.dumps({'normal': normal, 'disabled_guard_mutation': mutated}, indent=2))

before = normal['before']
collapsed = normal['collapsed']
assert collapsed['minHeight'], normal
assert collapsed['top'] >= before['top'] - 1, normal
assert normal['last']['top'] >= before['top'] - 1, normal
assert not [e for e in normal['events'] if e['delta'] < -1], normal['events']

# Sensitivity control: removing the guard must reproduce the upward clamp.
assert mutated['collapsed']['top'] < mutated['before']['top'] - 1, mutated
assert not mutated['collapsed']['minHeight'], mutated
assert not normal['pageErrors'] and not mutated['pageErrors'], (normal['pageErrors'], mutated['pageErrors'])
print('PASS: full-render guard holds height and the disabled-guard mutation is detected')
