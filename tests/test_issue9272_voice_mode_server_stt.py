"""#9272: turn-based voice mode can use server STT (MediaRecorder -> /api/transcribe).

Runs the real voice-mode IIFE from static/boot.js under node with stubbed
browser media APIs (no SpeechRecognition, optionally no speechSynthesis) and a
manual clock, and checks the maintainer acceptance: shared transport/backend
selection, end-of-speech detection plus Done fallback, exactly one send per
utterance, silence re-arm, Stop/session invalidation, capture closed during
playback, and a TTS gate that accepts a selected server /api/tts engine.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BOOT_JS = (REPO_ROOT / "static" / "boot.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

_START = "// ── Turn-based voice mode (#1333)"
_END = "function _currentSessionIsReusableEmptyChat()"

HARNESS = r"""
const vm = require('vm');
const SRC = require('fs').readFileSync(process.argv[2], 'utf8');
function makeEl(){ return {style:{}, hidden:false, textContent:'', className:'', value:'', dataset:{},
  classList:{add(){}, remove(){}}, onclick:null}; }

async function scenario(opts){
  let now = 1000, timers = [], nextId = 1;
  const els = {btnVoiceMode:makeEl(), voiceModeBar:makeEl(), voiceModeIndicator:makeEl(),
    voiceModeLabel:makeEl(), btnMic:makeEl(), msg:makeEl(), voiceModeDone:makeEl()};
  els.voiceModeDone.hidden = true;
  const store = Object.assign({'hermes-voice-mode-button':'true','hermes-voice-silence-ms':'500'}, opts.store||{});
  const log = {gum:0, sends:[], toasts:[], transcribes:0, tracksStopped:0, recorderStops:0, tts:0};
  let level = 0;  // current analyser RMS-ish amplitude (0..1)
  const pendingTranscripts = [];
  class FakeRecorder {
    constructor(stream){ this.state='inactive'; this.stream=stream; this.mimeType='audio/webm'; }
    start(){ this.state='recording'; }
    stop(){ if(this.state==='inactive') return; this.state='inactive'; log.recorderStops++;
      this.ondataavailable && this.ondataavailable({data:{size:10}});
      Promise.resolve().then(()=>this.onstop && this.onstop()); }
  }
  FakeRecorder.isTypeSupported = ()=>true;
  class FakeCtx {
    createAnalyser(){ return {fftSize:0, getByteTimeDomainData(buf){
      for(let i=0;i<buf.length;i++) buf[i] = 128 + Math.round((i%2?1:-1)*level*127); }}; }
    createMediaStreamSource(){ return {connect(){}}; }
    resume(){ return Promise.resolve(); }
    close(){}
  }
  const win = {
    localStorage:{getItem:k=>(k in store?store[k]:null), setItem:(k,v)=>{store[k]=String(v);}, removeItem:k=>{delete store[k];}},
    navigator:{mediaDevices:{getUserMedia:async()=>{ log.gum++;
      return {getTracks:()=>[{stop(){ log.tracksStopped++; }}]}; }}},
    MediaRecorder: FakeRecorder,
    Blob: class { constructor(parts,o){ this.size=parts.length?10:0; this.type=(o&&o.type)||''; } },
    S:{session:{session_id:'s1'}, busy:false, activeProfile:'default'},
    document:{querySelectorAll:()=>[{dataset:{rawText:'Assistant reply'}}]},
    Date:{now:()=>now},
    setTimeout:(fn,ms)=>{ const id=nextId++; timers.push({id,at:now+(ms||0),fn}); return id; },
    clearTimeout:id=>{ timers=timers.filter(t=>t.id!==id); },
    setInterval:(fn,ms)=>{ const id=nextId++; const t={id,at:now+ms,fn,every:ms}; timers.push(t); return id; },
    clearInterval:id=>{ timers=timers.filter(t=>t.id!==id); },
    $:id=>els[id]||null,
    t:k=>k,
    showToast:m=>log.toasts.push(m),
    _setButtonTooltip(){}, autoResize(){},
    _micOriginNeedsSecureContext:()=>false,
    _micToastKeyForRecognitionError:()=>'mic_denied',
    send:()=>{ log.sends.push(els.msg.value); els.msg.value=''; },
    stopTTS(){}, _ttsGeneration:0, _ttsSpeaking:false,
    _beginTtsPlayback:()=>{ log.tts++; return 1; }, _ownsTtsPlayback:()=>true,
    _sendTtsRequest:()=>new Promise(()=>{}),
    _hermesStt:{
      backend:()=>'media',
      transcribe:()=>{ log.transcribes++; return new Promise((res,rej)=>pendingTranscripts.push({res,rej})); },
      fallBackToBrowser:()=>!!opts.fallbackAllowed,
    },
  };
  if(opts.webAudio!==false) win.AudioContext = FakeCtx;
  if(opts.speechSynthesis) win.speechSynthesis = {speaking:false};
  win.window = win;
  const ctx = vm.createContext(win);
  vm.runInContext(SRC, ctx);
  const flush = async()=>{ for(let i=0;i<20;i++) await Promise.resolve(); };
  const advance = async(ms)=>{
    const end = now+ms;
    for(;;){ timers.sort((a,b)=>a.at-b.at); const t=timers[0];
      if(!t||t.at>end) break; now=t.at;
      if(t.every) t.at+=t.every; else timers.shift();
      t.fn(); await flush(); }
    now=end; await flush();
  };
  const api = {els, log, store, win, flush, advance, setLevel:v=>{level=v;}, pendingTranscripts,
    state:()=>els.voiceModeIndicator.className.replace('voice-mode-indicator ','')};
  await flush();
  return api;
}

async function speak(a){ a.setLevel(0.5); await a.advance(600); a.setLevel(0); await a.advance(700); }

const R = {};
(async()=>{
  // 1. No SR / no speechSynthesis, server TTS engine: listen -> silence -> transcribe -> one send.
  { const a = await scenario({store:{'hermes-tts-engine':'openai'}});
    R.button_wired = typeof a.els.btnVoiceMode.onclick === 'function';
    if(R.button_wired){
      a.els.btnVoiceMode.onclick(); await a.flush();
      R.s1_gum_after_activate = a.log.gum;
      R.s1_done_visible_while_listening = a.els.voiceModeDone.hidden === false;
      await speak(a);
      R.s1_state_after_silence = a.state();
      R.s1_transcribes = a.log.transcribes;
      R.s1_tracks_stopped = a.log.tracksStopped;
      R.s1_done_hidden_after_finish = a.els.voiceModeDone.hidden === true;
      a.win._voiceModeImmediateSend(); await a.flush();
      a.pendingTranscripts[0].res('hello world'); await a.flush();
      a.win._voiceModeImmediateSend(); await a.flush();
      R.s1_sends = a.log.sends;
      R.s1_state_after_send = a.state();
      a.win.autoReadLastAssistant(); await a.flush(); await a.advance(5000);
      R.s1_state_during_playback = a.state();
      R.s1_tts_started = a.log.tts;
      R.s1_gum_during_playback = a.log.gum;
    }
  }
  // 2. Empty transcript is silence: no send, capture re-arms.
  { const a = await scenario({store:{'hermes-tts-engine':'edge'}});
    if(a.els.btnVoiceMode.onclick){ a.els.btnVoiceMode.onclick(); await a.flush(); await speak(a);
      a.pendingTranscripts[0].res(''); await a.flush();
      R.s2_sends = a.log.sends.length; R.s2_gum = a.log.gum; R.s2_state = a.state(); }
  }
  // 3. No Web Audio: visible Done ends the utterance; repeated Done/Send sends once.
  { const a = await scenario({webAudio:false, store:{'hermes-tts-engine':'openai'}});
    if(a.els.btnVoiceMode.onclick){ a.els.btnVoiceMode.onclick(); await a.flush();
      await a.advance(20000);
      R.s3_transcribes_before_done = a.log.transcribes;
      R.s3_done_visible = a.els.voiceModeDone.hidden === false;
      a.els.voiceModeDone.onclick(); a.els.voiceModeDone.onclick && a.els.voiceModeDone.onclick(); await a.flush();
      a.win._voiceModeImmediateSend(); await a.flush();
      R.s3_transcribes = a.log.transcribes;
      a.pendingTranscripts[0].res('done path'); await a.flush();
      R.s3_sends = a.log.sends; }
  }
  // 4. Stop while transcription is pending: late transcript is dropped.
  { const a = await scenario({store:{'hermes-tts-engine':'openai'}});
    if(a.els.btnVoiceMode.onclick){ a.els.btnVoiceMode.onclick(); await a.flush(); await speak(a);
      a.els.btnVoiceMode.onclick(); await a.flush();
      a.pendingTranscripts[0].res('too late'); await a.flush(); await a.advance(5000);
      R.s4_sends = a.log.sends.length; R.s4_composer = a.els.msg.value; R.s4_gum = a.log.gum;
      R.s4_active = a.win._voiceModeActive(); }
  }
  // 5. Session switch while transcription is pending: no send into the new session.
  { const a = await scenario({store:{'hermes-tts-engine':'openai'}});
    if(a.els.btnVoiceMode.onclick){ a.els.btnVoiceMode.onclick(); await a.flush(); await speak(a);
      a.win.S.session = {session_id:'s2'};
      a.pendingTranscripts[0].res('wrong session'); await a.flush();
      R.s5_sends = a.log.sends.length; R.s5_gum = a.log.gum; R.s5_state = a.state(); }
  }
  // 6. Server STT failure with server pinned: no browser fallback, voice mode stops.
  { const a = await scenario({store:{'hermes-tts-engine':'openai'}, fallbackAllowed:false});
    if(a.els.btnVoiceMode.onclick){ a.els.btnVoiceMode.onclick(); await a.flush(); await speak(a);
      const err = new Error('STT unavailable'); err.status = 503;
      a.pendingTranscripts[0].rej(err); await a.flush(); await a.advance(5000);
      R.s6_sends = a.log.sends.length; R.s6_active = a.win._voiceModeActive();
      R.s6_toasts = a.log.toasts; R.s6_gum = a.log.gum; }
  }
  // 7. Browser TTS selected but speechSynthesis missing: activation refused.
  { const a = await scenario({store:{'hermes-tts-engine':'browser'}});
    if(a.els.btnVoiceMode.onclick){ a.els.btnVoiceMode.onclick(); await a.flush();
      R.s7_active = a.win._voiceModeActive(); R.s7_gum = a.log.gum; R.s7_toasts = a.log.toasts; }
  }
  console.log(JSON.stringify(R));
})().catch(e=>{ console.error(e && e.stack || e); process.exit(1); });
"""


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    start = BOOT_JS.index(_START)
    end = BOOT_JS.index(_END, start)
    d = tmp_path_factory.mktemp("voice9272")
    src = d / "voice_mode.js"
    src.write_text(BOOT_JS[start:end], encoding="utf-8")
    harness = d / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    proc = subprocess.run([NODE, str(harness), str(src)], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_voice_mode_available_without_speech_recognition(results):
    assert results.get("button_wired") is True


def test_end_of_speech_transcribes_and_sends_exactly_once(results):
    assert results["s1_gum_after_activate"] == 1
    assert results["s1_done_visible_while_listening"] is True
    assert results["s1_state_after_silence"] == "transcribing"
    assert results["s1_transcribes"] == 1
    assert results["s1_tracks_stopped"] >= 1
    assert results["s1_done_hidden_after_finish"] is True
    assert results["s1_sends"] == ["hello world"]
    assert results["s1_state_after_send"] == "thinking"


def test_capture_stays_closed_during_server_tts_playback(results):
    assert results["s1_tts_started"] == 1
    assert results["s1_state_during_playback"] == "speaking"
    assert results["s1_gum_during_playback"] == 1


def test_empty_transcript_rearms_without_sending(results):
    assert results["s2_sends"] == 0
    assert results["s2_gum"] == 2
    assert results["s2_state"] == "listening"


def test_done_button_is_end_of_speech_fallback(results):
    assert results["s3_transcribes_before_done"] == 0
    assert results["s3_done_visible"] is True
    assert results["s3_transcribes"] == 1
    assert results["s3_sends"] == ["done path"]


def test_stop_invalidates_pending_transcription(results):
    assert results["s4_active"] is False
    assert results["s4_sends"] == 0
    assert results["s4_composer"] == ""
    assert results["s4_gum"] == 1


def test_session_switch_drops_pending_transcript(results):
    assert results["s5_sends"] == 0
    assert results["s5_gum"] == 2
    assert results["s5_state"] == "listening"


def test_pinned_server_stt_failure_does_not_fall_back(results):
    assert results["s6_sends"] == 0
    assert results["s6_active"] is False
    assert results["s6_toasts"][-1] == "STT unavailable"
    assert results["s6_gum"] == 1


def test_browser_tts_without_speech_synthesis_refuses_activation(results):
    assert results["s7_active"] is False
    assert results["s7_gum"] == 0
    assert "voice_error" in results["s7_toasts"]


def test_dictation_and_voice_mode_share_transcription_transport():
    tb = BOOT_JS[BOOT_JS.index("async function _transcribeBlob("):]
    tb = tb[: tb.index("\n  }\n")]
    assert "await _postTranscription(blob)" in tb
    assert BOOT_JS.count("fetch('api/transcribe',") == 1
    assert "window._hermesStt={" in BOOT_JS
    assert "transcribe:_postTranscription" in BOOT_JS
    assert "fallBackToBrowser:_fallBackToBrowserStt" in BOOT_JS
