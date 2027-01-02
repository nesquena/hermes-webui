"""Regression for the transient steer-row jump during a live transcript rebuild."""
from __future__ import annotations

import pytest

from tests.test_issue8517_memory_off_notice_browser import Server, _INIT


@pytest.fixture(scope="module")
def steer_browser():
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as playwright:
        try:
            chromium = playwright.chromium.launch(
                headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]
            )
        except Exception as exc:
            pytest.skip(f"chromium unavailable: {exc}")
        yield chromium
        chromium.close()


@pytest.fixture
def steer_page(steer_browser):
    server = Server()
    context = steer_browser.new_context(
        viewport={"width": 1280, "height": 900}, service_workers="block"
    )
    context.add_init_script(_INIT)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", server.route)
    page.goto("http://notice-gate.test/", wait_until="load")
    yield page
    assert errors == []
    context.close()


_SETUP = r"""
() => {
  S.session={session_id:'probe',title:'Probe',workspace:'/home/jvierra/workspace',messages:[],message_count:1,model:'',profile:'default'};
  S.messages=[{role:'user',content:'LAST PROMPT',timestamp:1}];
  S.busy=true; S.activeStreamId='stream-probe';
  window._steerPending=[{id:'steer-1',text:'STEER TEXT',sessionId:'probe'}];
  window._steerInlineBoxes={};
  window._steerDrainPromotedIds=new Set();
  window._steerTestMode=()=>false;
  renderMessages({preserveScroll:true});
  attachLiveStream('probe','stream-probe');
}
"""


_INSPECT = r"""
() => {
  const rows=Array.from(document.querySelectorAll('.steer-row-badge'))
    .map(badge=>badge.closest('.msg-row')).filter(Boolean);
  const visible=rows.filter(row=>row.getClientRects().length && getComputedStyle(row).display!=='none');
  const blocks=document.querySelector('#liveAssistantTurn .assistant-turn-blocks');
  const children=blocks?Array.from(blocks.children):[];
  const index=(predicate)=>children.findIndex(predicate);
  const pre=index(el=>el.classList.contains('assistant-segment')&&el.textContent.includes('PRE-STEER'));
  const post=index(el=>el.classList.contains('assistant-segment')&&el.textContent.includes('POST-STEER'));
  const inline=index(el=>el.classList.contains('steer-inline-box'));
  const saved=document.querySelector('.msg-row[data-msg-idx="1"]');
  return {
    visible:visible.map(row=>({inline:row.classList.contains('steer-inline-box'),display:getComputedStyle(row).display,text:row.textContent})),
    savedDisplay:saved?saved.style.display:null,
    pre, post, inline,
  };
}
"""


def test_delivered_row_renders_without_local_pending_entry(steer_page):
    page = steer_page
    setup = _SETUP.replace(
        "window._steerPending=[{id:'steer-1',text:'STEER TEXT',sessionId:'probe'}];",
        "window._steerPending=[];",
    )
    page.evaluate(setup)
    # Simulate a reload/other-tab handoff where no live inline box can own the row.
    page.evaluate("""() => {
      const blocks=document.querySelector('#liveAssistantTurn .assistant-turn-blocks');
      if(blocks) blocks.remove();
    }""")
    _emit(page, "steer_delivered", {
        "text": "STEER TEXT", "session_id": "probe", "stream_id": "stream-probe", "phase": "drain", "steer_id": "steer-1",
    })
    page.wait_for_timeout(300)
    state = page.evaluate("""() => ({
      messages:S.messages.map(m=>({role:m.role,content:m.content,kind:m.display_kind||''})),
      visible:Array.from(document.querySelectorAll('.steer-row-badge'))
        .map(b=>b.closest('.msg-row')).filter(row=>row&&row.getClientRects().length&&getComputedStyle(row).display!=='none')
        .map(row=>row.textContent),
    })""")
    assert any(m["role"] == "user" and m["content"] == "STEER TEXT" for m in state["messages"]), state
    assert any("STEER TEXT" in text for text in state["visible"]), state


def test_same_text_steer_events_keep_attempt_ids(steer_page):
    page = steer_page
    setup = _SETUP.replace(
        "window._steerPending=[{id:'steer-1',text:'STEER TEXT',sessionId:'probe'}];",
        "window._steerPending=[{id:'steer-1',text:'STEER TEXT',sessionId:'probe'},"
        "{id:'steer-2',text:'STEER TEXT',sessionId:'probe'}];",
    )
    page.evaluate(setup)
    for steer_id in ("steer-1", "steer-2"):
        _emit(page, "steer_delivered", {
            "text": "STEER TEXT", "session_id": "probe", "stream_id": "stream-probe",
            "phase": "acceptance", "steer_id": steer_id,
        })
    state = page.evaluate("""() => window._steerPending.map(s => ({
      id:s.id, delivered:!!s.delivered, permanent:!!s.permanent
    }))""")
    assert len(state) == 2, state
    assert all(item["delivered"] for item in state), state

    for steer_id in ("steer-1", "steer-2"):
        _emit(page, "steer_delivered", {
            "text": "STEER TEXT", "session_id": "probe", "stream_id": "stream-probe",
            "phase": "drain", "steer_id": steer_id,
        })
    page.wait_for_timeout(300)
    state = page.evaluate("""() => ({
      rows:S.messages.filter(m=>m.display_kind==='steer').map(m=>m.steer_id||null),
      pending:window._steerPending.map(s=>s.id),
      inlineIds:Array.from(document.querySelectorAll('.steer-inline-box'))
        .map(el=>el.dataset.steerId||null),
    })""")
    assert set(state["rows"]) == {"steer-1", "steer-2"}, state
    assert len(state["rows"]) == 2, state
    assert set(state["inlineIds"]) == {"steer-1", "steer-2"}, state
    assert len(state["inlineIds"]) == 2, state


def test_composite_drain_claims_only_matching_same_text_attempt(steer_page):
    steer_page.evaluate(_SETUP)
    steer_page.evaluate("""() => {
      window._steerPending=[
        {id:'steer-1',text:'STEER TEXT',sessionId:'probe'},
        {id:'steer-2',text:'STEER TEXT',sessionId:'probe'}
      ];
      window._steerDrainPromotedIds=new Set(['probe:steer-1']);
      S.messages=[
        {role:'user',content:'STEER TEXT',display_kind:'steer',session_id:'probe',steer_id:'steer-1'},
        {role:'user',content:'STEER TEXT',display_kind:'steer',session_id:'probe',steer_id:'steer-2'}
      ];
      window._reappendSteerIndicator();
    }""")
    state = steer_page.evaluate("() => window._steerPending.map(s => ({id:s.id,permanent:!!s.permanent}))")
    assert state == [{"id":"steer-2", "permanent":False}], state


def test_pending_hiding_uses_row_attempt_id(steer_page):
    page = steer_page
    setup = _SETUP.replace(
        "window._steerPending=[{id:'steer-1',text:'STEER TEXT',sessionId:'probe'}];",
        "window._steerPending=["
        "{id:'steer-1',text:'STEER TEXT',sessionId:'probe',permanent:true},"
        "{id:'steer-2',text:'STEER TEXT',sessionId:'probe',permanent:false}];",
    )
    page.evaluate(setup)
    page.evaluate("""() => {
      S.messages=[
        {role:'user',content:'STEER TEXT',display_kind:'steer',session_id:'probe',steer_id:'steer-1'},
        {role:'user',content:'STEER TEXT',display_kind:'steer',session_id:'probe',steer_id:'steer-2'}
      ];
      renderMessages();
    }""")
    state = page.evaluate("""() => S.messages.map((m, i) => ({
      id:m.steer_id,
      display:(document.getElementById('msg-user-'+i)||{}).style?.display || ''
    }))""")
    assert state == [{"id":"steer-1", "display":""}, {"id":"steer-2", "display":"none"}], state


def test_settlement_does_not_promote_wrong_same_text_attempt(steer_page):
    page = steer_page
    setup = _SETUP.replace(
        "window._steerPending=[{id:'steer-1',text:'STEER TEXT',sessionId:'probe'}];",
        "window._steerPending=[{id:'steer-2',text:'STEER TEXT',sessionId:'probe',permanent:false}];",
    )
    page.evaluate(setup)
    page.evaluate("""() => {
      S.messages=[{role:'user',content:'STEER TEXT',display_kind:'steer',session_id:'probe',steer_id:'steer-1'}];
      window._steerDrainPromotedIds=new Set();
      window._steerInlineBoxes={};
      window._reappendSteerIndicator({settled:true});
    }""")
    state = page.evaluate("() => window._steerPending.map(s => s.id)")
    assert state == ["steer-2"], state


def test_live_rebuild_never_shows_saved_and_inline_steer_rows_together(steer_page):
    page = steer_page
    page.evaluate(_SETUP)
    page.evaluate("()=>fixtureStream().emit('token',{text:'PRE-STEER TEXT',session_id:'probe',stream_id:'stream-probe'})")
    page.wait_for_timeout(200)
    page.evaluate("()=>fixtureStream().emit('steer_delivered',{text:'STEER TEXT',session_id:'probe',stream_id:'stream-probe',phase:'drain',steer_id:'steer-1'})")
    page.wait_for_timeout(200)
    page.evaluate("()=>fixtureStream().emit('token',{text:'POST-STEER RESPONSE',session_id:'probe',stream_id:'stream-probe'})")
    page.wait_for_timeout(200)

    # A render can observe busy=false while activeStreamId still owns the live turn.
    # The saved row must remain hidden whenever its inline box is the visible owner.
    page.evaluate("()=>{S.busy=false;renderMessages({preserveScroll:true});}")
    state = page.evaluate(_INSPECT)
    assert len(state["visible"]) == 1, state
    assert state["visible"][0]["inline"] is True, state
    assert state["savedDisplay"] == "none", state
    assert state["pre"] < state["inline"] < state["post"], state


_COMPACT_SETUP = _SETUP.replace(
    "window._steerTestMode=()=>false;",
    "window._steerTestMode=()=>false;\n"
    "  window._chatActivityDisplayMode='compact_worklog'; window._transparentStream=false;",
)
_TRANSPARENT_SETUP = _SETUP.replace(
    "window._steerTestMode=()=>false;",
    "window._steerTestMode=()=>false;\n"
    "  window._chatActivityDisplayMode='transparent_stream'; window._transparentStream=true;",
)


def _emit(page, name, data):
    page.evaluate("([name,data])=>fixtureStream().emit(name,data)", [name, data])


def _expanded_steer_sequence(page, mode="compact"):
    page.evaluate(_COMPACT_SETUP if mode == "compact" else _TRANSPARENT_SETUP)
    _emit(page, "token", {"text": "BEFORE TEXT", "session_id": "probe", "stream_id": "stream-probe"})
    page.wait_for_timeout(250)
    _emit(page, "tool", {"name": "terminal", "tid": "qa-tool", "args": {"command": "pwd"}, "session_id": "probe", "stream_id": "stream-probe"})
    page.wait_for_timeout(250)
    _emit(page, "steer_delivered", {"text": "STEER TEXT", "session_id": "probe", "stream_id": "stream-probe", "phase": "drain", "steer_id": "steer-1"})
    page.wait_for_timeout(250)
    _emit(page, "tool_complete", {"name": "terminal", "tid": "qa-tool", "result": "done", "session_id": "probe", "stream_id": "stream-probe"})
    page.wait_for_timeout(250)
    _emit(page, "token", {"text": "POST-STEER RESPONSE", "session_id": "probe", "stream_id": "stream-probe"})
    page.wait_for_timeout(2500)
    if mode == "compact":
        # Put the live worklog in the same expanded state a reader can reach through
        # its summary button. The bug is in row order, not in the disclosure toggle.
        page.evaluate("""() => {
          const group=document.querySelector('#liveAssistantTurn .tool-worklog-group, #liveAssistantTurn .agent-activity-group');
          if(!group) return;
          group.classList.remove('tool-call-group-collapsed');
          group.classList.add('open');
          group.querySelectorAll('[hidden]').forEach(el=>{el.hidden=false;el.removeAttribute('hidden');});
        }""")


def test_expanded_worklog_response_follows_steer_box(steer_page):
    _expanded_steer_sequence(steer_page)
    state = steer_page.evaluate("""() => {
      const blocks=document.querySelector('#liveAssistantTurn .assistant-turn-blocks');
      const text=(blocks?blocks.innerText:'').replace(/\\s+/g,' ');
      return {text,pre:text.indexOf('BEFORE'),steer:text.indexOf('STEER TEXT'),post:text.indexOf('POST-STEER')};
    }""")
    assert state["pre"] >= 0 and state["steer"] >= 0 and state["post"] >= 0, state
    assert state["pre"] < state["steer"] < state["post"], state


def test_cancel_preserves_promoted_steer_row(steer_page):
    _expanded_steer_sequence(steer_page)
    _emit(steer_page, "cancel", {
        "session_id": "probe",
        "stream_id": "stream-probe",
        "session": {
            "session_id": "probe", "title": "Probe", "workspace": "/home/jvierra/workspace",
            "messages": [
                {"role": "user", "content": "LAST PROMPT", "timestamp": 1},
                {"role": "assistant", "content": "PRE-STEER TEXT\n\nPOST-STEER RESPONSE", "timestamp": 2},
            ],
            "message_count": 2, "model": "", "profile": "default",
        },
    })
    steer_page.wait_for_timeout(500)
    state = steer_page.evaluate("""() => ({
      messages:S.messages.map(m=>({role:m.role,content:m.content,kind:m.display_kind||''})),
      visibleSteers:Array.from(document.querySelectorAll('.steer-row-badge'))
        .map(b=>b.closest('.msg-row')).filter(row=>row&&row.getClientRects().length&&getComputedStyle(row).display!=='none')
        .map(row=>row.textContent),
    })""")
    assert any(m["role"] == "user" and m["content"] == "STEER TEXT" for m in state["messages"]), state
    assert any("STEER TEXT" in text for text in state["visibleSteers"]), state


def test_idle_handoff_render_keeps_steer_box_visible(steer_page):
    _expanded_steer_sequence(steer_page)
    ownership = steer_page.evaluate("""() => {
      const live=LIVE_STREAMS.probe;
      return {inflight:!!INFLIGHT.probe,open:!!(live&&live.streamId==='stream-probe'&&live.source&&live.source.readyState===1)};
    }""")
    assert ownership["inflight"] and ownership["open"], ownership
    steer_page.evaluate("()=>{S.busy=false;S.activeStreamId=null;renderMessages({preserveScroll:true});}")
    state = steer_page.evaluate("""() => {
      const boxes=Array.from(document.querySelectorAll('[data-steer-inline]'));
      const blocks=document.querySelector('#liveAssistantTurn .assistant-turn-blocks');
      return {boxes:boxes.map(box=>({connected:box.isConnected,visible:!!box.getClientRects().length})),text:blocks?blocks.innerText:''};
    }""")
    assert state["boxes"] and all(box["connected"] and box["visible"] for box in state["boxes"]), state
    assert "BEFORE" in state["text"] and "POST-STEER" in state["text"], state


def test_idle_handoff_hides_saved_steer_row_when_inline_box_owns_it(steer_page):
    _expanded_steer_sequence(steer_page)
    steer_page.evaluate("()=>{S.busy=false;S.activeStreamId=null;renderMessages({preserveScroll:true});}")
    state = steer_page.evaluate(_INSPECT)
    assert state["savedDisplay"] == "none", state
    assert len(state["visible"]) == 1, state
    assert state["visible"][0]["inline"] is True, state


def test_transparent_stream_response_follows_steer_box(steer_page):
    _expanded_steer_sequence(steer_page, "transparent")
    state = steer_page.evaluate("""() => {
      const blocks=document.querySelector('#liveAssistantTurn .assistant-turn-blocks');
      const text=(blocks?blocks.innerText:'').replace(/\\s+/g,' ');
      return {text,pre:text.indexOf('BEFORE'),steer:text.indexOf('STEER TEXT'),post:text.indexOf('POST-STEER')};
    }""")
    assert state["pre"] >= 0 and state["steer"] >= 0 and state["post"] >= 0, state
    assert state["pre"] < state["steer"] < state["post"], state


def test_steer_insertion_eagerly_creates_fresh_segment_at_current_text_position(steer_page):
    """The steer insertion, not a later token/rebuild, owns the new segment."""
    steer_page.evaluate(_SETUP)
    _emit(steer_page, "token", {
        "text": "PRE-STEER TEXT", "session_id": "probe", "stream_id": "stream-probe",
    })
    steer_page.wait_for_timeout(200)
    _emit(steer_page, "steer_delivered", {
        "text": "STEER TEXT", "session_id": "probe", "stream_id": "stream-probe", "phase": "drain", "steer_id": "steer-1",
    })
    steer_page.wait_for_timeout(200)

    inserted = steer_page.evaluate("""() => {
      const blocks=document.querySelector('#liveAssistantTurn .assistant-turn-blocks');
      const children=blocks?Array.from(blocks.children):[];
      const inlineIndex=children.findIndex(el=>el.classList.contains('steer-inline-box'));
      const inlineSegmentSeq=inlineIndex>=0?children[inlineIndex].getAttribute('data-steer-segment-seq'):null;
      const segments=children.map((el,index)=>({el,index})).filter(({el})=>
        el.classList.contains('assistant-segment')&&el.hasAttribute('data-live-assistant')
      ).map(({el,index})=>({
        index,text:el.textContent,seq:el.getAttribute('data-live-segment-seq'),
        burst:el.getAttribute('data-activity-burst-id'),
      }));
      return {inlineIndex,inlineSegmentSeq,segments};
    }""")
    assert inserted["inlineIndex"] >= 0, inserted
    assert len(inserted["segments"]) == 2, inserted
    fresh = inserted["segments"][-1]
    assert fresh["index"] > inserted["inlineIndex"], inserted
    assert fresh["text"] == "", inserted
    assert int(fresh["seq"]) > int(inserted["segments"][0]["seq"]), inserted
    assert inserted["inlineSegmentSeq"] == fresh["seq"], inserted

    _emit(steer_page, "token", {
        "text": "POST-STEER RESPONSE", "session_id": "probe", "stream_id": "stream-probe",
    })
    steer_page.wait_for_timeout(200)
    streamed = steer_page.evaluate("""() => {
      const blocks=document.querySelector('#liveAssistantTurn .assistant-turn-blocks');
      const children=blocks?Array.from(blocks.children):[];
      const inlineIndex=children.findIndex(el=>el.classList.contains('steer-inline-box'));
      const segments=children.map((el,index)=>({el,index})).filter(({el})=>
        el.classList.contains('assistant-segment')&&el.hasAttribute('data-live-assistant')
      ).map(({el,index})=>({index,text:el.textContent}));
      return {inlineIndex,segments};
    }""")
    pre = next((s for s in streamed["segments"] if "PRE-STEER" in s["text"]), None)
    post = next((s for s in streamed["segments"] if "POST-STEER" in s["text"]), None)
    assert pre and post, streamed
    assert pre["text"] == "PRE-STEER TEXT", streamed
    assert post["text"].startswith("POST-STEER"), streamed
    assert "PRE-STEER" not in post["text"], streamed
    assert pre["index"] < streamed["inlineIndex"] < post["index"], streamed


def test_two_steer_boundaries_keep_each_response_after_its_box(steer_page):
    steer_page.evaluate(_COMPACT_SETUP)
    for name, text in [
        ("token", "PRE-ONE tail"),
        ("steer_delivered", "STEER-ONE"),
        ("token", "RESPONSE-ONE tail"),
        ("steer_delivered", "STEER-TWO"),
        ("token", "RESPONSE-TWO tail"),
    ]:
        _emit(steer_page, name, {
            "text": text, "session_id": "probe", "stream_id": "stream-probe",
            **({
                "phase": "drain",
                "steer_id": "steer-1" if text == "STEER-ONE" else "steer-2",
            } if name == "steer_delivered" else {}),
        })
        steer_page.wait_for_timeout(180)
    steer_page.wait_for_timeout(800)
    steer_page.evaluate("""() => {
      document.querySelectorAll('#liveAssistantTurn .tool-worklog-group, #liveAssistantTurn .agent-activity-group').forEach(group=>{
        group.classList.remove('tool-call-group-collapsed'); group.classList.add('open');
        group.querySelectorAll('[hidden]').forEach(el=>{el.hidden=false;el.removeAttribute('hidden');});
      });
    }""")
    state = steer_page.evaluate("""() => {
      const blocks=document.querySelector('#liveAssistantTurn .assistant-turn-blocks');
      const text=(blocks?blocks.innerText:'').replace(/\\s+/g,' ');
      const boxes=Array.from(document.querySelectorAll('#liveAssistantTurn [data-steer-inline]'));
      const segments=Array.from(document.querySelectorAll('#liveAssistantTurn [data-live-assistant="1"]'));
      return {
        text,
        pre:text.indexOf('PRE-ONE'), one:text.indexOf('STEER-ONE'),
        responseOne:text.indexOf('RESPONSE-ONE'), two:text.indexOf('STEER-TWO'),
        responseTwo:text.indexOf('RESPONSE-TWO'),
        boxes:boxes.length, segments:segments.map(el=>({seq:el.getAttribute('data-live-segment-seq'),text:el.textContent})),
      };
    }""")
    assert state["boxes"] == 2, state
    assert len(state["segments"]) == 3, state
    positions=[state["pre"],state["one"],state["responseOne"],state["two"],state["responseTwo"]]
    assert all(position>=0 for position in positions), state
    assert positions == sorted(positions), state


def test_token_before_steer_is_not_lost_when_steer_precedes_render(steer_page):
    """A fast token -> steer -> tool sequence must not orphan or duplicate the paragraph."""
    steer_page.evaluate(_COMPACT_SETUP)
    state = steer_page.evaluate("""async () => {
      const emit=(name,data)=>fixtureStream().emit(name,data);
      const visible=(el)=>!!el&&el.isConnected&&!!el.getClientRects().length&&!el.hidden&&getComputedStyle(el).display!=='none';
      const snapshot=()=>{
        const blocks=document.querySelector('#liveAssistantTurn .assistant-turn-blocks');
        return blocks?Array.from(blocks.querySelectorAll('.assistant-segment,.tool-card-row,.steer-inline-box'))
          .filter(visible).map(el=>({cls:el.className,text:(el.innerText||el.textContent||'').replace(/\\s+/g,' ')})):[];
      };
      const frames=[]; let sampling=true;
      const sample=()=>{if(!sampling)return;frames.push(snapshot());requestAnimationFrame(sample);};
      emit('token',{text:'PRE-STEER PARAGRAPH',session_id:'probe',stream_id:'stream-probe'});
      emit('steer_delivered',{text:'STEER TEXT',session_id:'probe',stream_id:'stream-probe',phase:'drain',steer_id:'steer-1'});
      emit('tool',{name:'terminal',tid:'qa-tool',args:{command:'pwd'},session_id:'probe',stream_id:'stream-probe'});
      requestAnimationFrame(sample);
      await new Promise(resolve=>setTimeout(resolve,300));
      sampling=false;
      return {frames,final:snapshot()};
    }""")
    final_text = " ".join(row["text"] for row in state["final"])
    assert "PRE-STEER PARAGRAPH" in final_text, state
    assert "Running pwd" in final_text, state
    duplicate_frames = [
        frame for frame in state["frames"]
        if sum("PRE-STEER PARAGRAPH" in row["text"] for row in frame) > 1
    ]
    assert not duplicate_frames, duplicate_frames


def test_three_steer_boxes_survive_redraw_after_third_promotion(steer_page):
    """Each activated steer prompt must survive a rebuild after the third one."""
    steer_page.evaluate(_SETUP.replace(
        "window._steerTestMode=()=>false;",
        "window._steerTestMode=()=>true;",
    ))
    for steer_id, text in enumerate(("STEER-ONE", "STEER-TWO", "STEER-THREE"), 1):
        _emit(steer_page, "steer_delivered", {
            "text": text, "session_id": "probe", "stream_id": "stream-probe",
            "phase": "drain", "steer_id": f"steer-{steer_id}",
        })
        steer_page.wait_for_timeout(150)
        _emit(steer_page, "token", {
            "text": f"RESPONSE-{steer_id}", "session_id": "probe",
            "stream_id": "stream-probe",
        })
        steer_page.wait_for_timeout(150)

    steer_page.evaluate("""() => {
      renderMessages({preserveScroll:true});
      if(window.__reappendProcessingSteerLines) window.__reappendProcessingSteerLines();
    }""")
    steer_page.wait_for_timeout(300)
    state = steer_page.evaluate("""() => ({
      registry:Object.keys(window._steerInlineBoxes||{}),
      boxes:Array.from(document.querySelectorAll('.steer-inline-box'))
        .map(box=>({text:box.textContent,connected:box.isConnected,
          visible:!!box.getClientRects().length&&getComputedStyle(box).display!=='none'})),
    })""")
    assert [box["text"] for box in state["boxes"] if box["visible"]] == [
        "SteerSTEER-ONE", "SteerSTEER-TWO", "SteerSTEER-THREE"
    ], state
