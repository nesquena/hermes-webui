// Per-window profile (see api/window_profile.py).
//
// The hermes_profile cookie is shared by every window and tab on this host, so
// switching profile in one window used to re-scope all the others: their next
// profile-scoped call failed with 409 session_profile_mismatch. Each window now
// pins its own profile and sends it with every same-origin request:
//   - fetch() and sendBeacon() (sent as a keepalive fetch when pinned): the
//     X-Hermes-Profile header;
//   - EventSource and media/file URLs loaded by the browser (img src, links):
//     the window_profile query parameter. They cannot send headers; the server
//     reads the parameter on GET/HEAD only, never for writes.
// The pin lives in window.name, which belongs to this browsing context: it
// survives reloads and in-tab navigation, is not shared with other tabs, and
// every iframe has its own. A window with no pin (a new window) is served the
// cookie's profile, i.e. the last used one, and pins it once boot resolves it.
// This file must load before any script that makes requests.
(function(){
  'use strict';
  if(typeof window==='undefined') return;
  var HEADER='X-Hermes-Profile';
  var PARAM='window_profile';
  var NAME_PREFIX='hermes-profile:';
  var NAME_RE=/^(?:default|[a-z0-9][a-z0-9_-]{0,63})$/;

  function readPin(){
    try{
      var raw=String(window.name||'');
      if(raw.indexOf(NAME_PREFIX)!==0) return '';
      var name=raw.slice(NAME_PREFIX.length);
      return NAME_RE.test(name)?name:'';
    }catch(_){return '';}
  }
  function get(){ return readPin(); }
  function pin(name){
    name=String(name||'').trim();
    if(!NAME_RE.test(name)) return false;
    try{
      // Only replace a name this module owns (or an empty one): window.name may
      // be a target name another page set for this window.
      var raw=String(window.name||'');
      if(raw&&raw.indexOf(NAME_PREFIX)!==0) return false;
      window.name=NAME_PREFIX+name;
      return true;
    }catch(_){return false;}
  }
  function clear(){
    try{ if(String(window.name||'').indexOf(NAME_PREFIX)===0) window.name=''; }catch(_){}
  }
  function sameOriginUrl(input){
    try{
      var u=new URL(String(input),document.baseURI||location.href);
      return u.origin===location.origin?u:null;
    }catch(_){return null;}
  }
  // '&window_profile=<pin>' for URL builders that append to an existing query
  // string, or '' when no profile is pinned.
  function query(){
    var name=readPin();
    return name?'&'+PARAM+'='+encodeURIComponent(name):'';
  }
  // Add window_profile=<pin> to a same-origin URL. Returns the input unchanged
  // for cross-origin URLs, when no profile is pinned, or when it is already set.
  function withProfile(input){
    var name=readPin();
    if(!name) return input;
    var u=sameOriginUrl(input);
    if(!u||u.searchParams.has(PARAM)) return input;
    u.searchParams.set(PARAM,name);
    return u.href;
  }

  function requestUrl(input){
    if(typeof Request!=='undefined'&&input instanceof Request) return input.url;
    return input;
  }

  // The server answers 400 window_profile_invalid when the pinned profile no
  // longer exists (deleted in another window). Drop the pin and reload so the
  // window falls back to the last used profile instead of failing forever. With
  // the pin gone the reloaded window sends no profile, so this cannot loop.
  function recoverFromInvalidPin(res){
    try{
      if(!res||res.status!==400||!readPin()) return;
      var ct=(res.headers&&res.headers.get('content-type'))||'';
      if(ct.indexOf('application/json')<0) return;
      res.clone().json().then(function(body){
        if(!body||body.code!=='window_profile_invalid') return;
        if(!readPin()) return;
        clear();
        location.reload();
      }).catch(function(){});
    }catch(_){}
  }

  var nativeFetch=window.fetch;
  if(typeof nativeFetch==='function'){
    window.fetch=function(input,init){
      var name=readPin();
      if(!name||!sameOriginUrl(requestUrl(input))) return nativeFetch.apply(this,arguments);
      var opts=init?Object.assign({},init):{};
      var base=opts.headers||((typeof Request!=='undefined'&&input instanceof Request)?input.headers:undefined);
      var headers=new Headers(base||{});
      if(!headers.has(HEADER)) headers.set(HEADER,name);
      opts.headers=headers;
      var p=nativeFetch.call(this,input,opts);
      if(p&&typeof p.then==='function') p.then(recoverFromInvalidPin,function(){});
      return p;
    };
  }

  // sendBeacon cannot set headers, and writes never read the query parameter.
  // With a pin, send the beacon as a keepalive fetch instead so it carries the
  // header (the CSRF shim in index.html does the same when auth is on).
  if(typeof navigator!=='undefined'&&typeof navigator.sendBeacon==='function'&&typeof nativeFetch==='function'){
    var nativeBeacon=navigator.sendBeacon.bind(navigator);
    navigator.sendBeacon=function(url,data){
      try{
        var name=readPin();
        if(name&&sameOriginUrl(url)){
          var headers={};
          headers[HEADER]=name;
          if(data&&data.type) headers['Content-Type']=data.type;
          nativeFetch.call(window,url,{method:'POST',credentials:'include',headers:headers,body:data,keepalive:true});
          return true;
        }
      }catch(_){}
      return nativeBeacon(url,data);
    };
  }

  var NativeEventSource=window.EventSource;
  if(typeof NativeEventSource==='function'){
    var PatchedEventSource=function(url,config){
      return new NativeEventSource(withProfile(url),config);
    };
    PatchedEventSource.prototype=NativeEventSource.prototype;
    ['CONNECTING','OPEN','CLOSED'].forEach(function(k){
      try{ Object.defineProperty(PatchedEventSource,k,{value:NativeEventSource[k]}); }catch(_){}
    });
    window.EventSource=PatchedEventSource;
  }

  window.HermesWindowProfile={get:get,pin:pin,clear:clear,withProfile:withProfile,query:query,HEADER:HEADER,PARAM:PARAM};
  window.hermesWindowProfileQuery=query;
})();
