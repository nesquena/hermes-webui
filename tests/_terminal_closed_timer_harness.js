// Deterministic harness for #9486: runs the REAL functions from static/terminal.js
// against stubbed DOM/EventSource and fake timers, so the 'terminal_closed' delay
// (260 ms) can be held, a restart performed, and the retained callback fired.
//
// usage: node tests/_terminal_closed_timer_harness.js [path/to/terminal.js]
// prints one JSON object; exits 1 when the replacement terminal is torn down.

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const REPO = path.resolve(__dirname, "..");
const target = process.argv[2] || path.join(REPO, "static", "terminal.js");
const src = fs.readFileSync(target, "utf8");

// ---------------------------------------------------------------------------
// Brace-scanner: slice a top-level `[async] function name(...) {...}` or the
// `const NAME={...}` literal out of the real file, exactly as its bytes are.
// ---------------------------------------------------------------------------
function braceEnd(text, openIdx) {
  let depth = 1;
  let i = openIdx + 1;
  while (i < text.length && depth > 0) {
    const ch = text[i];
    if (ch === "{") depth += 1;
    else if (ch === "}") depth -= 1;
    i += 1;
  }
  if (depth !== 0) throw new Error("unbalanced braces at " + openIdx);
  return i;
}

function extractFunc(name) {
  const re = new RegExp("function\\s+" + name + "\\s*\\(");
  const m = re.exec(src);
  if (!m) return null;
  let start = m.index;
  if (src.slice(Math.max(0, start - 6), start) === "async ") start -= 6;
  const open = src.indexOf("{", m.index);
  return src.slice(start, braceEnd(src, open));
}

function extractConst(name) {
  const marker = "const " + name + "={";
  const at = src.indexOf(marker);
  if (at < 0) throw new Error("const not found: " + name);
  const open = src.indexOf("{", at);
  return src.slice(at, braceEnd(src, open)) + ";";
}

function need(name) {
  const body = extractFunc(name);
  if (!body) throw new Error("function not found: " + name);
  return body;
}

const cancelHelper = extractFunc("_cancelScheduledTerminalClose");

// ---------------------------------------------------------------------------
// Sandbox: stubs for everything the extracted functions touch, plus fake timers.
// ---------------------------------------------------------------------------
const bootstrap = `
(function(){
  var fakeTimers=[];var fakeNow=0;var fakeSeq=0;
  function setTimeout(fn,ms){var id=++fakeSeq;fakeTimers.push({id:id,fn:fn,due:fakeNow+(ms||0)});return id;}
  function clearTimeout(id){for(var i=fakeTimers.length-1;i>=0;i--){if(fakeTimers[i].id===id)fakeTimers.splice(i,1);}}
  function advance(ms){
    fakeNow+=ms;
    var due=fakeTimers.filter(function(t){return t.due<=fakeNow;}).sort(function(a,b){return a.due-b.due;});
    fakeTimers=fakeTimers.filter(function(t){return t.due>fakeNow;});
    due.forEach(function(t){t.fn();});
  }
  function pendingTimers(){return fakeTimers.length;}

  var written=[];
  var fakeTerm={writeln:function(s){written.push(String(s));},write:function(){},reset:function(){},
                dispose:function(){},focus:function(){},buffer:null};
  var created=[];
  function FakeEventSource(url,opts){
    this.url=String(url);this.opts=opts;this.readyState=1;this._listeners={};created.push(this);
  }
  FakeEventSource.CONNECTING=0;FakeEventSource.OPEN=1;FakeEventSource.CLOSED=2;
  FakeEventSource.prototype.addEventListener=function(name,fn){
    (this._listeners[name]=this._listeners[name]||[]).push(fn);
  };
  FakeEventSource.prototype.close=function(){this.readyState=2;};
  FakeEventSource.prototype.emit=function(name){
    var ev={data:"{}"};var list=this._listeners[name]||[];
    for(var i=0;i<list.length;i++)list[i](ev);
  };
  var EventSource=FakeEventSource;

  function FakeURL(value,base){
    var b=String(base||"");
    if(b&&b.charAt(b.length-1)==="/")b=b.slice(0,-1);
    this.href=base?b+"/"+String(value):String(value);
    var self=this;
    this.searchParams={set:function(k,v){self.href+=self.href.indexOf("?")===-1?"?"+k+"="+v:"&"+k+"="+v;}};
  }
  var URL=FakeURL;

  var S={session:{session_id:"s1",workspace:"/w"}};
  var document={baseURI:"http://localhost/"};
  var location={href:"http://localhost/"};
  var window={addEventListener:function(){}};
  function $(id){return null;}
  function t(key){return key;}
  function showToast(){}
  function api(){return Promise.resolve({});}
  function syncTerminalButton(){}
  function _syncTerminalTranscriptSpace(){}
  function _dropUnsentTerminalInput(){}
  function _fitTerminal(){}
  function _resizeComposerTerminal(){return Promise.resolve();}
  function _terminalDimensions(){return {rows:24,cols:80};}
  function _terminalSessionId(){return S.session&&S.session.session_id;}
  function _terminalEls(){return {panel:null,inner:null,dock:null,viewport:null,surface:null,toggle:null,
                                  workspace:null,dockWorkspace:null,handle:null};}
  function _ensureXterm(){TERMINAL_UI.term=fakeTerm;return fakeTerm;}
  function cancelAnimationFrame(){}

  ${extractConst("TERMINAL_UI")}

  ${need("_disposeXterm")}
  ${need("closeComposerTerminal")}
  ${need("_startComposerTerminal")}
  ${need("_connectTerminalOutput")}
  ${need("restartComposerTerminal")}
  ${cancelHelper ? cancelHelper : "function _cancelScheduledTerminalClose(){}"}

  function resetPane(){
    fakeTimers=[];fakeNow=0;written.length=0;created.length=0;
    TERMINAL_UI.open=true;
    TERMINAL_UI.collapsed=false;
    TERMINAL_UI.source=null;
    TERMINAL_UI.term=null;
    TERMINAL_UI.sessionId=null;
    if("sourceCloseTimer" in TERMINAL_UI)TERMINAL_UI.sourceCloseTimer=null;
    TERMINAL_UI.closeTimer=null;
  }

  // shell exits, then the user restarts the terminal inside the 260 ms window
  async function restartWithinWindow(){
    resetPane();
    await _startComposerTerminal(false);
    var first=TERMINAL_UI.source;
    first.emit("terminal_closed");
    var queued=pendingTimers();
    await restartComposerTerminal();
    var second=TERMINAL_UI.source;
    var timerCleared=("sourceCloseTimer" in TERMINAL_UI)&&TERMINAL_UI.sourceCloseTimer===null;
    advance(260);
    return {
      pendingAfterDelay:pendingTimers(),
      scheduledBeforeRestart:queued,
      timerClearedOnRestart:timerCleared,
      replacedStream:!!second&&second!==first,
      openAfterDelay:TERMINAL_UI.open,
      replacementStreamOpen:!!(second&&second.readyState!==2),
      closedBannerWritten:written.some(function(s){return s.indexOf("[terminal closed]")!==-1;}),
    };
  }

  // shell exits and nobody restarts: the pane must still close after the delay
  async function closeWithoutRestart(){
    resetPane();
    await _startComposerTerminal(false);
    TERMINAL_UI.source.emit("terminal_closed");
    advance(259);
    var openBefore=TERMINAL_UI.open;
    advance(1);
    return {
      openBeforeDelay:openBefore,
      openAfterDelay:TERMINAL_UI.open,
      sourceAfterDelay:TERMINAL_UI.source===null,
      closedBannerWritten:written.some(function(s){return s.indexOf("[terminal closed]")!==-1;}),
    };
  }

  // callback-guard scenario: a replacement stream takes the pane through the
  // start path (which does not cancel the queued close), so only the ownership
  // re-check inside the retained callback can save it
  async function guardWithReplacementStream(){
    resetPane();
    await _startComposerTerminal(false);
    var first=TERMINAL_UI.source;
    first.emit("terminal_closed");
    var queued=pendingTimers();
    await _startComposerTerminal(false);
    var second=TERMINAL_UI.source;
    advance(260);
    return {
      scheduledBeforeDelay:queued,
      timerStillQueued:("sourceCloseTimer" in TERMINAL_UI)&&TERMINAL_UI.sourceCloseTimer!==null||pendingTimers()>0,
      replacedStream:!!second&&second!==first,
      openAfterDelay:TERMINAL_UI.open,
      replacementStreamOpen:!!(second&&second.readyState!==2),
    };
  }

  return (async function(){
    var r=await restartWithinWindow();
    var l=await closeWithoutRestart();
    var g=await guardWithReplacementStream();
    return {restart:r,legitClose:l,guard:g};
  })();
})()
`;

vm.runInNewContext(bootstrap, { console: console }, { timeout: 15000 })
  .then((result) => {
    // The harness only reports facts; pytest owns the verdict, so a failing
    // scenario does not also mask the assertions of the sibling scenario.
    console.log(JSON.stringify(result));
    process.exit(0);
  })
  .catch((err) => {
    console.error(String(err && err.stack ? err.stack : err));
    process.exit(2);
  });
