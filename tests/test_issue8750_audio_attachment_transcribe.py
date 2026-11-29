"""Regression coverage for #8750: transcribe staged audio attachments."""
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def _transcribe_source():
    source = _read("static/ui.js")
    start = source.index("const _audioTranscriptionInFlight=new WeakSet();")
    end = source.index("function renderTray(){ // non-media files use paperclip chip", start)
    return source[start:end]


def _node_harness(body):
    return r'''
const statuses=[];
const toasts=[];
const inputEvents=[];
const textarea={value:'existing draft',focus(){this.focused=true},setSelectionRange(a,b){this.selection=[a,b]},dispatchEvent(event){inputEvents.push(event.type)}};
const button={disabled:false,textContent:'Transcribe'};
global.document={contains(){return true}};
global.window={};
global.S={session:{session_id:'s1'},activeProfile:'default',pendingFiles:[]};
global.$=(id)=>id==='msg'?textarea:null;
global.t=(key,...args)=>key+args.map(String);
global.autoResize=()=>{};
global.setComposerStatus=(text)=>statuses.push(String(text||''));
global.showToast=(message,timeout,type)=>toasts.push({message:String(message),type:String(type||'')});
global._redirectIfUnauth=()=>false;
global.Event=class{constructor(type,opts){this.type=type;this.opts=opts}};
class FakeFormData{
  constructor(){this.entries=[]}
  append(name,value,filename){this.entries.push({name,value,filename})}
}
global.FormData=FakeFormData;
const forms=[];
const OriginalFormData=global.FormData;
global.FormData=class extends OriginalFormData{constructor(){super();forms.push(this)}};
''' + _transcribe_source() + body


def _run_node(body):
    proc = subprocess.run(["node", "-e", _node_harness(body)], text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_audio_attachment_chip_exposes_transcribe_action():
    source = _read("static/ui.js")
    css = _read("static/style.css")
    i18n = _read("static/i18n.js")
    html = _read("static/index.html")

    assert 'id="fileInput"' in html and 'audio/*' in html.split('id="fileInput"',1)[1].split('>',1)[0]
    assert 'class="attach-transcribe"' in source
    assert "transcribeBtn.onclick=()=>_transcribeAudioAttachment(f,transcribeBtn)" in source
    assert "form.append('file',file,file.name)" in source
    assert "form.append('session_id',ownerSid)" in source
    assert "form.append('profile',ownerProfile)" in source
    assert ".attach-chip button.attach-transcribe" in css
    assert "attachment_transcribe:" in i18n
    assert "attachment_transcript_wrong_chat:" in i18n


def test_success_inserts_editable_transcript_and_preserves_file_identity():
    result = _run_node(r'''
const file={name:'meeting-note.m4a',type:'audio/mp4',size:1234};
let calls=[];
global.fetch=async(url,opts)=>{
  calls.push({url,opts});
  if(url==='api/transcribe/capability')return{ok:true,json:async()=>({available:true,provider:'edenai'})};
  return{ok:true,json:async()=>({ok:true,transcript:'  hello attachment transcript  '})};
};
(async()=>{
  await _transcribeAudioAttachment(file,button);
  console.log(JSON.stringify({value:textarea.value,focused:!!textarea.focused,inputEvents,statuses,toasts,calls:calls.map(c=>c.url),form:forms[0].entries.map(e=>({name:e.name,filename:e.filename,type:e.value&&e.value.type,scalar:typeof e.value==='string'?e.value:null}))}));
})();
''')
    assert result["value"] == "existing draft\n\nhello attachment transcript"
    assert result["focused"] is True
    assert result["inputEvents"] == ["input"]
    assert result["calls"] == ["api/transcribe/capability", "api/transcribe"]
    assert {entry["name"]: entry for entry in result["form"]}["file"]["filename"] == "meeting-note.m4a"
    assert {entry["name"]: entry for entry in result["form"]}["file"]["type"] == "audio/mp4"
    entries = {entry["name"]: entry for entry in result["form"]}
    # session/profile ownership metadata is sent as scalar form fields.
    assert entries["session_id"]["scalar"] == "s1"
    assert entries["profile"]["scalar"] == "default"
    assert any("attachment_transcribing_provideredenai" == item for item in result["statuses"])
    assert result["toasts"][-1]["message"] == "attachment_transcript_ready"


def test_late_result_does_not_cross_into_another_chat():
    result = _run_node(r'''
const file={name:'voice.mp3',type:'audio/mpeg'};
global.fetch=async(url,opts)=>{
  if(url==='api/transcribe/capability')return{ok:true,json:async()=>({available:true,provider:'openai'})};
  S.session={session_id:'other-chat'};
  return{ok:true,json:async()=>({ok:true,transcript:'late transcript'})};
};
(async()=>{
  await _transcribeAudioAttachment(file,button);
  console.log(JSON.stringify({value:textarea.value,toasts}));
})();
''')
    assert result["value"] == "existing draft"
    assert result["toasts"][-1]["type"] == "warning"
    assert result["toasts"][-1]["message"] == "attachment_transcript_wrong_chat"


def test_no_speech_and_provider_error_do_not_insert_text():
    result = _run_node(r'''
const file={name:'silent.wav',type:'audio/wav'};
global.fetch=async(url,opts)=>{
  if(url==='api/transcribe/capability')return{ok:true,json:async()=>({available:true,provider:'local'})};
  return{ok:true,json:async()=>({ok:true,transcript:'',no_speech:true})};
};
(async()=>{
  await _transcribeAudioAttachment(file,button);
  const afterSilent=textarea.value;
  global.fetch=async(url,opts)=>{
    if(url==='api/transcribe/capability')return{ok:true,json:async()=>({available:false,provider:'none'})};
    return{ok:false,status:503,json:async()=>({error:'STT not configured'})};
  };
  _attachmentSttCapabilityCache=null;
  await _transcribeAudioAttachment(file,button);
  console.log(JSON.stringify({afterSilent,final:textarea.value,toasts}));
})();
''')
    assert result["afterSilent"] == "existing draft"
    assert result["final"] == "existing draft"
    assert result["toasts"][0]["message"] == "mic_no_speech"
    assert "STT not configured" in result["toasts"][-1]["message"]
