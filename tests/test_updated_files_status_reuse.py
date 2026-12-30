"""Browser regressions for write-tool status labels without visible redraws."""
import time

import pytest

from tests._pytest_port import BASE

PROBE = r'''(async({mode,mutateFallback})=>{
  const sleep=ms=>new Promise(r=>setTimeout(r,ms));
  const messages=[];
  for(let i=0;i<12;i++){
    messages.push({role:'user',content:'Question '+i+': '+'context row for a tall transcript. '.repeat(10)});
    messages.push({role:'assistant',content:'Answer '+i+': '+'answer paragraph. '.repeat(10)});
  }
  const imported=await fetch('/api/session/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'Updated files status regression '+mode,messages})}).then(r=>r.json());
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
  const stream='run-updated-files-regression-'+mode;
  S.busy=true; S.activeStreamId=stream;
  const tc=(id,done,path,preview)=>({tid:id,id,name:'write_file',args:{path},preview,snippet:done?'bytes_written: 1':'',done});
  const append=async value=>{appendLiveToolCard(value,{sessionId:sid,streamId:stream});await sleep(120);};
  const rowById=id=>document.querySelector(`#liveAssistantTurn .tool-card-row[data-live-tid="${id}"]`);
  if(mode==='single'){
    await append(tc('write-one',false,'/workspace/filename.py','Updating filename.py'));
    const row=rowById('write-one');
    if(!row)return {sid,missingRow:true};
    const card=row.querySelector('.tool-card'),header=row.querySelector('.tool-card-header');
    const detail=row.querySelector('.tool-card-detail');
    const lead=detail&&detail.querySelector('.tool-card-detail-lead');
    const args=detail&&detail.querySelector('.tool-card-args');
    if(mutateFallback)window._refreshToolCardRowInPlace=()=>false;
    await append(tc('write-one',true,'/workspace/filename.py','Updated filename.py'));
    const current=rowById('write-one');
    const currentDetail=current&&current.querySelector('.tool-card-detail');
    const currentLead=currentDetail&&currentDetail.querySelector('.tool-card-detail-lead');
    const currentArgs=currentDetail&&currentDetail.querySelector('.tool-card-args');
    return {sid,missingRow:!current,sameRow:!!current&&current===row,sameCard:!!current&&current.querySelector('.tool-card')===card&&card.isConnected,sameHeader:!!current&&current.querySelector('.tool-card-header')===header&&header.isConnected,sameDetail:!!currentDetail&&currentDetail===detail&&detail.isConnected,sameLead:!!currentLead&&currentLead===lead&&lead.isConnected,sameArgs:!!currentArgs&&currentArgs===args&&args.isConnected,hasResult:!!current&&!!current.querySelector('.tool-card-result'),text:current?current.textContent.replace(/\s+/g,' ').trim():''};
  }
  await append(tc('write-one',false,'/workspace/filename.py','Updating filename.py'));
  await append(tc('write-two',false,'/workspace/other.py','Updating other.py'));
  const turn=document.getElementById('liveAssistantTurn');
  const group=turn&&turn.querySelector('.tool-worklog-tool-group,.tool-group');
  const rows=[rowById('write-one'),rowById('write-two')];
  if(!group||rows.some(row=>!row))return {sid,missingGroup:true};
  const leads=rows.map(row=>row.querySelector('.tool-card-detail-lead'));
  const args=rows.map(row=>row.querySelector('.tool-card-args'));
  if(mutateFallback)window._refreshToolCardRowInPlace=()=>false;
  await append(tc('write-one',true,'/workspace/filename.py','Updated filename.py'));
  await append(tc('write-two',true,'/workspace/other.py','Updated other.py'));
  const currentGroup=turn&&turn.querySelector('.tool-worklog-tool-group,.tool-group');
  const currentRows=[rowById('write-one'),rowById('write-two')];
  const currentLeads=currentRows.map(row=>row&&row.querySelector('.tool-card-detail-lead'));
  const currentArgs=currentRows.map(row=>row&&row.querySelector('.tool-card-args'));
  const label=currentGroup&&currentGroup.querySelector('.tool-worklog-tool-group-label');
  return {sid,missingGroup:!currentGroup,sameGroup:!!currentGroup&&currentGroup===group&&group.isConnected,sameRows:currentRows.every((row,i)=>!!row&&row===rows[i]&&row.isConnected),sameLeads:currentLeads.every((node,i)=>!!node&&node===leads[i]&&leads[i].isConnected),sameArgs:currentArgs.every((node,i)=>!!node&&node===args[i]&&args[i].isConnected),label:label?label.textContent.replace(/\s+/g,' ').trim():'',text:turn?turn.textContent.replace(/\s+/g,' ').trim():''};
})'''


def run_probe(mode, mutate_fallback=False):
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
            result = page.evaluate(PROBE, {"mode": mode, "mutateFallback": mutate_fallback})
            result["pageErrors"] = errors
            return result
        finally:
            context.close()
            browser.close()


def test_write_completion_reuses_detail_content_nodes(test_server):
    normal = run_probe("single")
    assert not normal.get("missingRow"), normal
    assert normal["sameCard"] and normal["sameHeader"], normal
    assert normal["sameLead"] and normal["sameArgs"], normal
    assert normal["hasResult"], normal
    assert "Updated filename.py" in normal["text"], normal

    fallback = run_probe("single", True)
    assert not (fallback["sameLead"] and fallback["sameArgs"]), fallback
    assert not normal["pageErrors"] and not fallback["pageErrors"], (normal, fallback)


def test_two_file_summary_reuses_rows_and_detail_content_nodes(test_server):
    normal = run_probe("group")
    assert not normal.get("missingGroup"), normal
    assert normal["sameGroup"] and normal["sameRows"], normal
    assert normal["sameLeads"] and normal["sameArgs"], normal
    assert normal["label"] == "Updated 2 files", normal
    assert "Updated filename.py" in normal["text"] and "Updated other.py" in normal["text"], normal

    fallback = run_probe("group", True)
    assert not (fallback["sameLeads"] and fallback["sameArgs"]), fallback
    assert not normal["pageErrors"] and not fallback["pageErrors"], (normal, fallback)
