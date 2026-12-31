const _WEBUI_DISPATCHABLE_AGENT_COMMANDS = new Set([
  'reload-mcp','reload-skills','codex-runtime','credits',
  'moa','sessions','resume','pet'
]);
// ── Slash commands ──────────────────────────────────────────────────────────
// Built-in commands intercepted before send(). Each command runs locally
// (no round-trip to the agent) and shows feedback via toast or local message.

const COMMANDS=[
  // noEcho:true = action-only commands that don't produce a chat response.
  // Commands without noEcho get a user message echoed to the chat (#840).
  // arg convention: '<required>' for required, '[optional]' for optional,
  // omit when the command takes no argument. normalizeArgHint() enforces
  // the same convention for registry-derived rows (#7675 follow-up #2).
  {name:'help',      desc:t('cmd_help'),             fn:cmdHelp},
  {name:'clear',     desc:t('cmd_clear'),         fn:cmdClear,     noEcho:true},
  {name:'compress',  desc:t('cmd_compress'),       fn:cmdCompress, arg:'[focus topic]', noEcho:true},
  {name:'compact',   desc:t('cmd_compact_alias'),       fn:cmdCompact, noEcho:true},
  {name:'model',     desc:t('cmd_model'),  fn:cmdModel,     arg:'<model_name>', subArgs:'models', noEcho:true},
  {name:'workspace', desc:t('cmd_workspace'),            fn:cmdWorkspace, arg:'<name>',           noEcho:true},
  {name:'terminal',  desc:t('cmd_terminal'),             fn:cmdTerminal,                        noEcho:true},
  {name:'new',       desc:t('cmd_new'),            fn:cmdNew,       noEcho:true},
  {name:'usage',     desc:t('cmd_usage'),   fn:cmdUsage,     noEcho:true},
  {name:'theme',     desc:t('cmd_theme'), fn:cmdTheme, arg:'<name>',  noEcho:true},
  {name:'personality', desc:t('cmd_personality'), fn:cmdPersonality, arg:'[name]', subArgs:'personalities'},
  {name:'skills',    desc:t('cmd_skills'),   fn:cmdSkills,   arg:'[query]'},
  {name:'use',       desc:t('cmd_use'),      fn:cmdUse,      arg:'<skill-name>', subArgs:'skills', noEcho:true},
  {name:'stop',      desc:t('cmd_stop'),     fn:cmdStop,      noEcho:true},
  {name:'goal',      desc:t('cmd_goal'),     fn:cmdGoal,      arg:'[status|pause|resume|clear|<text>]', subArgs:['status','pause','resume','clear']},
  {name:'queue',     desc:t('cmd_queue'),    fn:cmdQueue,     arg:'<message>', noEcho:true},
  {name:'interrupt', desc:t('cmd_interrupt'), fn:cmdInterrupt, arg:'<message>', noEcho:true},
  {name:'steer',     desc:t('cmd_steer'),    fn:cmdSteer,     arg:'<message>', noEcho:true},
  {name:'title',     desc:t('cmd_title'),    fn:cmdTitle,    arg:'[title]'},
  {name:'retry',     desc:t('cmd_retry'),    fn:cmdRetry,     noEcho:true},
  {name:'undo',      desc:t('cmd_undo'),     fn:cmdUndo,      noEcho:true},
  {name:'btw',       desc:t('cmd_btw'),      fn:cmdBtw,       arg:'<question>', noEcho:true},
  {name:'background',desc:t('cmd_background'),fn:cmdBackground,arg:'<prompt>',  noEcho:true},
  {name:'status',    desc:t('cmd_status'),   fn:cmdStatus},
  {name:'voice',     desc:t('cmd_voice'),    fn:cmdVoice,     noEcho:true},
  {name:'reasoning', desc:t('cmd_reasoning'), fn:cmdReasoning, arg:'[show|hide|<effort>]', subArgs:['show','hide','none','minimal','low','medium','high','xhigh','max'], noEcho:true},
  {name:'yolo', desc:t('cmd_yolo'), fn:cmdYolo, noEcho:true},
  {name:'branch', desc:t('cmd_branch'), fn:cmdBranch, arg:'[name]', noEcho:true},
];

const SLASH_SUBARG_SOURCES={
  model:{desc:t('cmd_model'), subArgs:'models'},
  personality:{desc:t('cmd_personality'), subArgs:'personalities'},
};

function parseCommand(text){
  if(!text.startsWith('/'))return null;
  const parts=text.slice(1).split(/\s+/);
  const name=parts[0].toLowerCase();
  if(name!=='goal')return {name,args:parts.slice(1).join(' ').trim()};
  // Keep line boundaries: /goal reads inline contract fields line by line.
  const args=text.slice(1).replace(/^\S*/,'').split('\n')
    .map(line=>line.split(/\s+/).filter(Boolean).join(' '))
    .filter(Boolean).join('\n');
  return {name,args};
}

const DESKTOP_COMPANION_EXTENSION_ID='desktop-companion';
const DESKTOP_COMPANION_NAME='Desktop Companion';
const DESKTOP_COMPANION_INSTALL_PATH='Settings -> Extensions -> Gallery -> Desktop Companion';
const DESKTOP_COMPANION_SETUP_GUIDE_URL='https://github.com/franksong2702/hermes-webui-desktop-companion#after-gallery-install';
const DESKTOP_COMPANION_LOCAL_APP_LABEL='Desktop Companion app';

function _getDesktopCompanionStatusGlobal(){
  if(typeof window==='undefined') return null;
  return window.__HERMES_WEBUI_DESKTOP_COMPANION_STATUS__||null;
}

function _getDesktopCompanionExtensionStatus(status){
  return Array.isArray(status&&status.extensions)
    ? status.extensions.find(ext=>String(ext&&ext.id||'')===DESKTOP_COMPANION_EXTENSION_ID)||null
    : null;
}

function _petSlashCommandArgs(rawCommandText){
  const parsed=parseCommand(String(rawCommandText||'').trim());
  return parsed&&parsed.name==='pet' ? parsed.args : String(rawCommandText||'').trim().replace(/^\/pet\b\s*/i,'').trim();
}

function _desktopCompanionMissingMessage(){
  return `${DESKTOP_COMPANION_NAME} is not installed yet.

Install it from ${DESKTOP_COMPANION_INSTALL_PATH}, then follow the setup guide: ${DESKTOP_COMPANION_SETUP_GUIDE_URL}.

The guide also shows how to start the ${DESKTOP_COMPANION_LOCAL_APP_LABEL}.`;
}

function _desktopCompanionDisabledMessage(){
  return `${DESKTOP_COMPANION_NAME} is installed but disabled.

Enable it in Settings -> Extensions, then reload WebUI if you just changed that and start the ${DESKTOP_COMPANION_LOCAL_APP_LABEL}.

Setup guide: ${DESKTOP_COMPANION_SETUP_GUIDE_URL}`;
}

function _desktopCompanionReloadMessage(){
  return `${DESKTOP_COMPANION_NAME} is enabled, but the adapter status is not loaded yet.

Reload WebUI if you just enabled it, then start the ${DESKTOP_COMPANION_LOCAL_APP_LABEL}.`;
}

function _desktopCompanionConnectMessage(){
  return `${DESKTOP_COMPANION_NAME} is enabled, but the local app is not connected yet.

Start or connect the ${DESKTOP_COMPANION_LOCAL_APP_LABEL}, then retry /pet.

Setup guide: ${DESKTOP_COMPANION_SETUP_GUIDE_URL}`;
}

function _desktopCompanionStatusUnavailableMessage(){
  return `${DESKTOP_COMPANION_NAME} status is unavailable right now.

Reload WebUI or check your connection, then retry /pet.`;
}

function _desktopCompanionUnavailableMessage(){
  return `${DESKTOP_COMPANION_NAME} is installed and connected, but /pet is not available yet in this Desktop Companion version.

Update the ${DESKTOP_COMPANION_LOCAL_APP_LABEL}, then follow the setup guide: ${DESKTOP_COMPANION_SETUP_GUIDE_URL}.`;
}

function _desktopCompanionHookErrorMessage(){
  return `${DESKTOP_COMPANION_NAME} is installed and connected, but it hit an error while handling /pet.

Check the browser console and the ${DESKTOP_COMPANION_LOCAL_APP_LABEL}, then retry /pet.`;
}

async function handlePetSlashCommand(rawCommandText,meta){
  const command=String(rawCommandText||'');
  const commandName=String((meta&&meta.name)||'pet').trim()||'pet';
  const args=_petSlashCommandArgs(command);
  let status;
  try{
    status=await api('/api/extensions/status');
  }catch(_e){
    return {handled:false,message:_desktopCompanionStatusUnavailableMessage()};
  }
  const companion=_getDesktopCompanionExtensionStatus(status);
  if(!companion){
    return {handled:false,message:_desktopCompanionMissingMessage()};
  }
  if(companion.effective_enabled!==true){
    return {handled:false,message:_desktopCompanionDisabledMessage()};
  }
  const companionStatus=_getDesktopCompanionStatusGlobal();
  if(!companionStatus){
    return {handled:false,message:_desktopCompanionReloadMessage()};
  }
  if(companionStatus.connected!==true){
    return {handled:false,message:_desktopCompanionConnectMessage()};
  }
  const hook=typeof window!=='undefined'&&window.__hermesHandlePetSlashCommand;
  if(typeof hook==='function'){
    try{
      const result=await hook({
        command,
        args,
        source:'webui-slash-command',
        metadata:{name:commandName},
      });
      if(result){
        return {
          handled:true,
          message:result&&typeof result==='object'&&'message' in result
            ? String(result.message??'')
            : '',
        };
      }
    }catch(_e){
      if(typeof console!=='undefined'&&console.error){
        console.error('[hermes] Desktop Companion /pet hook error:',_e);
      }
      return {handled:false,message:_desktopCompanionHookErrorMessage()};
    }
  }
  return {handled:false,message:_desktopCompanionUnavailableMessage()};
}

function executeCommand(text){
  const parsed=parseCommand(text);
  if(!parsed)return null;
  const cmd=COMMANDS.find(c=>c.name===parsed.name);
  if(!cmd)return null;
  // A handler may return `false` to opt out of interception — e.g. /reasoning
  // with an effort level falls through so the agent's own handler sees it,
  // preserving the pre-existing pass-through behaviour for that subcommand.
  if(cmd.fn(parsed.args)===false)return null;
  // Return noEcho flag so send() knows whether to echo the command as a user message (#840).
  return {noEcho:!!cmd.noEcho};
}

// Agent-registry slash commands that the WebUI actually dispatches when
// submitted. The autocomplete must not advertise anything outside this set:
// a non-dispatchable registry command (e.g. /agents) would otherwise fall
// through send() to the ordinary chat path and trigger an unintended
// model/API request.
//
// This set holds canonical registry names only. getMatchingCommands() matches
// cmd.name (the canonical metadata name), so alias/underscore forms such as
// /reload_mcp are covered implicitly: typing one resolves through
// getAgentCommandMetadata() at dispatch time and the canonical name is what
// gets tested against the dispatcher allowlist (#6951).
//
// Keep this in sync with _AGENT_COMMANDS_RUN_ON_WEBUI in messages.js and
// _ALLOWED_AGENT_COMMANDS in api/commands.py -- the announced list is a
// subset of the dispatched list (fail-closed), never a superset.
// Plugin-category commands are always dispatchable via the plugin exec
// transport. #6951.

// Normalize an argument hint to one of three shapes: undefined (no hint),
// '[<optional>]', or '<required>'. Bare hints are wrapped in angle brackets
// so every autocomplete row renders with the same convention. Previously
// builtin rows used bare strings or `[optional]` while registry rows used
// `<required>`, which read as inconsistent in the same dropdown
// (#7675 follow-up #2).
function normalizeArgHint(hint){
  const text=String(hint||'').trim();
  if(!text) return undefined;
  // A hint that is ALREADY shaped is passed through untouched. The test is on
  // the FIRST character, not a full-match pair: a mixed hint like
  // `<file> [options]` starts with `<` but does not end with `>`, and the old
  // `/^<.*>$/` test let it fall through to the wrap below, producing
  // `<<file> [options]>` (#7683).
  if(text.startsWith('<')||text.startsWith('[')) return text;
  return `<${text}>`;
}

function _isWebuiDispatchableAgentCommand(cmd){
  const name=String(cmd&&cmd.name||'').trim().toLowerCase();
  if(_WEBUI_DISPATCHABLE_AGENT_COMMANDS.has(name))return true;
  // Plugin-registered commands execute via the /api/commands/exec plugin transport.
  return String(cmd&&cmd.category||'').trim()==='Plugin';
}

// '-' and '_' are equivalent for slash-slug comparison only — the agent-side
// resolver documents `_` ≡ `-` for bundle/skill command keys (Telegram
// rewrites hyphens), so a user typing the underscore spelling must still find
// and resolve the canonical hyphenated command (#8143).
// Deliberately NOT the full _skillCommandSlug() here: that helper strips
// trailing separators ('knowledge_' -> 'knowledge') and folds spaces and
// punctuation, which would blur prefix boundaries and overmatch neighbouring
// slugs like 'knowledgebase'.
function _slashCommandSlugVariants(q){
  const s=String(q||'');
  const variants=[s];
  const underscored=s.replace(/-/g,'_');
  if(underscored!==s)variants.push(underscored);
  const hyphenated=s.replace(/_/g,'-');
  if(hyphenated!==s)variants.push(hyphenated);
  return variants;
}
function _slashCommandMatchesPrefix(name,prefix){
  const q=String(prefix||'').toLowerCase();
  if(!q)return true;
  const n=String(name||'').toLowerCase();
  return _slashCommandSlugVariants(q).some(v=>n.startsWith(v));
}
// Skill rows are substring-matched, not prefix-matched, so the name half of
// that comparison needs its own alias-aware form.
function _slashCommandNameIncludes(name,q){
  const n=String(name||'').toLowerCase();
  return _slashCommandSlugVariants(q).some(v=>n.includes(v));
}
// Row zero is what the dropdown preselects (showCmdDropdown) and what Enter
// dispatches (selectCmdDropdownItem), so the assembled list has to be ordered
// by how well each row matches the typed text, not by the order rows were pushed.
// Skills are substring/description-matched and cached alphabetically, so typing
// a whole skill name could leave a neighbour whose DESCRIPTION merely mentions
// it at row zero: `/next` ran context7-mcp ("Next.js docs") instead of the
// `next` skill (#9035).
// Bands, best first: 0 exact name, 1 name prefix, 2 name substring, 3
// description-only. Inside a band the assembled order is kept: sorting equal
// strength rows by name moves row zero for a short prefix (`/st` accepted
// `status` instead of `stop`, `/c` a skill instead of the builtin `clear`)
// without any gain in match quality. The literal as-typed prefix check on top
// preserves #8203: with both `_` and `-` spellings registered, row zero must be
// the spelling the user typed, in either registration order.
function _slashCommandMatchBand(row,q){
  const needle=String(q||'').toLowerCase();
  const name=String(row&&row.name||'').toLowerCase();
  if(name===needle)return 0;
  if(_slashCommandMatchesPrefix(name,needle))return 1;
  if(_slashCommandNameIncludes(name,needle))return 2;
  return 3;
}
function _rankSlashCommandMatches(matches,q){
  const needle=String(q||'').toLowerCase();
  if(!needle||matches.length<2)return matches;
  return matches
    .map((row,index)=>({row,index}))
    .sort((a,b)=>{
      const band=_slashCommandMatchBand(a.row,needle)-_slashCommandMatchBand(b.row,needle);
      if(band)return band;
      const an=String(a.row&&a.row.name||'').toLowerCase();
      const bn=String(b.row&&b.row.name||'').toLowerCase();
      const literal=(an.startsWith(needle)?0:1)-(bn.startsWith(needle)?0:1);
      if(literal)return literal;
      return a.index-b.index;
    })
    .map(entry=>entry.row);
}

function getMatchingCommands(prefix){
  const q=prefix.toLowerCase();
  const matches=COMMANDS.filter(c=>_slashCommandMatchesPrefix(c.name,q)).map(c=>({...c,source:'builtin'}));
  const seen=new Set(matches.map(c=>c.name));
  const reserved=_getReservedSlashCommandSlugs();
  const bundleSlugs=new Set(_bundleCommandCache.map(bundle=>bundle.name));
  for(const [name, spec] of Object.entries(SLASH_SUBARG_SOURCES)){
    if(!_slashCommandMatchesPrefix(name,q)||seen.has(name))continue;
    matches.push({
      name,
      desc:spec.desc,
      arg:normalizeArgHint('name'),
      source:'subarg-command',
    });
    seen.add(name);
  }
  // /pet is dispatched by handlePetSlashCommand, but its argument hint comes
  // from the agent metadata like any other registry command. We still need a
  // row so the dropdown surfaces an arg hint when the user types `/pet` and
  // the metadata cache is populated (#7675 follow-up #1).
  if(_slashCommandMatchesPrefix('pet',q)&&!seen.has('pet')){
    const petMeta=Array.isArray(_agentCommandCache)
      ? _agentCommandCache.find(cmd=>String(cmd&&cmd.name||'').toLowerCase()==='pet')
      : null;
    matches.push({
      name:'pet',
      desc:String((petMeta&&petMeta.description)||'Desktop Companion command').trim()||'Desktop Companion command',
      arg:normalizeArgHint(petMeta&&petMeta.args_hint),
      source:'agent',
    });
    seen.add('pet');
  }
  // Include agent/plugin commands from /api/commands metadata
  for(const cmd of (_agentCommandCache||[])){
    const name=String(cmd&&cmd.name||'').toLowerCase();
    if(!_slashCommandMatchesPrefix(name,q)||seen.has(name))continue;
    if(cmd.cli_only&&name!=='pet')continue;
    // #6951: only announce commands send() actually dispatches -- anything
    // else would silently fall through to the normal chat path as plain text.
    if(!_isWebuiDispatchableAgentCommand(cmd))continue;
    matches.push({
      name,
      desc:String(cmd&&cmd.description||'').trim()||'Agent command',
      // Surface the registry's argument hint on the autocomplete row (#6951).
      // normalizeArgHint wraps bare hints in angle brackets so the row renders
      // with the same convention as builtin rows (#7675 follow-up #2).
      arg:normalizeArgHint(cmd&&cmd.args_hint),
      source:cmd.category==='Plugin'?'plugin':'agent',
    });
    seen.add(name);
  }
  // #7683 [SILENT]: bundle rows are gated on the BUNDLE cache's readiness,
  // not the agent registry's. A registry failure leaves
  // _agentCommandCacheReady=false while _bundleCommandCache is already
  // populated, and the old gate then hid successfully loaded bundles from
  // autocomplete (Chromium: /release-bundle present on master, gone here).
  if(_bundleCommandCacheReady){
    for(const bundle of _bundleCommandCache){
      if(!_slashCommandMatchesPrefix(bundle.name,q)||seen.has(bundle.name)||reserved.has(bundle.name))continue;
      matches.push(bundle);
      seen.add(bundle.name);
    }
  }
  // A same-slug bundle owns dispatch. Hold plain skills until the independent
  // bundle metadata request settles so a slow bundle response cannot briefly
  // expose a selectable, shadowed skill.
  if(!_bundleCommandCacheReady)return _rankSlashCommandMatches(matches,q);
  for(const skill of _skillCommandCache){
    const name=String(skill&&skill.name||'').toLowerCase();
    const description=String(skill&&skill.desc||'').toLowerCase();
    if((!_slashCommandNameIncludes(name,q)&&!description.includes(q))||seen.has(name)||reserved.has(name)||bundleSlugs.has(name))continue;
    matches.push(skill);
    seen.add(name);
  }
  return _rankSlashCommandMatches(matches,q);
}

let _forcedSkillDirectivePending=null;
let _slashModelCache=null;
let _slashModelCachePromise=null;
let _slashPersonalityCache=null;
let _slashPersonalityCachePromise=null;
let _bundleCommandCache=[];
let _bundleCommandLoadPromise=null;
let _bundleCommandCacheReady=false;
// Bumped by invalidateSlashSkillCaches(). The two skill-cache loaders below capture
// it when they issue /api/skills and refuse to commit when it moved while their
// response was in flight: a reply generated for the previous profile would otherwise
// land after a profile switch and repopulate the caches with that profile's
// disabled-filtered payload, keeping a skill that is enabled in the new profile
// hidden (#7509).
let _slashSkillCache=null;
let _slashSkillCachePromise=null;
let _slashSkillCacheGen=0;
let _agentCommandCache=null;
let _agentCommandCachePromise=null;

// Invalidate the /api/models slash-suggestion cache. Called by panels.js
// after a provider is added or removed so the next /model autocomplete
// rebuilds from a fresh /api/models response (#1539). Returning a function
// rather than letting callers poke the module-local lets/promises directly
// keeps the cache shape encapsulated to this module.
function _invalidateSlashModelCache(){
  _slashModelCache=null;
  _slashModelCachePromise=null;
}
// Expose on window when available. Guarded by typeof so the module is
// importable in headless test contexts (vm.runInContext) that don't
// define a window global — see tests/test_cli_only_slash_commands.py.
if(typeof window!=='undefined'){
  window._invalidateSlashModelCache=_invalidateSlashModelCache;
  window.invalidateSlashSkillCaches=invalidateSlashSkillCaches;
}

function _normalizeSlashSubArg(value){
  return String(value||'').trim();
}

function _getSlashModelSubArgsFromDom(){
  const sel=$('modelSelect');
  if(!sel) return [];
  const values=[];
  for(const opt of Array.from(sel.options||[])){
    const value=_normalizeSlashSubArg(opt.value||opt.textContent||'');
    if(value) values.push(value);
  }
  return Array.from(new Set(values)).sort((a,b)=>a.localeCompare(b));
}

async function _loadSlashModelSubArgs(force=false){
  const domValues=_getSlashModelSubArgsFromDom();
  if(domValues.length&&!force){
    _slashModelCache=domValues;
    return domValues;
  }
  if(_slashModelCache&&!force) return _slashModelCache;
  if(_slashModelCachePromise&&!force) return _slashModelCachePromise;
  _slashModelCachePromise=(async()=>{
    try{
      const data=await api('/api/models');
      const values=[];
      for(const group of (data&&data.groups)||[]){
        for(const model of (group&&group.models)||[]){
          const id=_normalizeSlashSubArg(model&&model.id);
          if(id) values.push(id);
        }
        // Include extra_models (the catalog tail that doesn't render as
        // <option> entries when the picker is capped) so /model autocomplete
        // covers the full catalog. The trimming is purely a dropdown
        // scannability concern — the slash command exists precisely so
        // power users can reach any model by typing its name. #1567.
        for(const model of (group&&group.extra_models)||[]){
          const id=_normalizeSlashSubArg(model&&model.id);
          if(id) values.push(id);
        }
      }
      const deduped=Array.from(new Set(values)).sort((a,b)=>a.localeCompare(b));
      _slashModelCache=deduped;
      return deduped;
    }catch(_){
      _slashModelCache=domValues;
      return domValues;
    }finally{
      _slashModelCachePromise=null;
    }
  })();
  return _slashModelCachePromise;
}

async function _loadSlashPersonalitySubArgs(force=false){
  if(_slashPersonalityCache&&!force) return _slashPersonalityCache;
  if(_slashPersonalityCachePromise&&!force) return _slashPersonalityCachePromise;
  _slashPersonalityCachePromise=(async()=>{
    try{
      const data=await api('/api/personalities');
      const values=['none'];
      for(const p of (data&&data.personalities)||[]){
        const name=_normalizeSlashSubArg(p&&p.name);
        if(name) values.push(name);
      }
      const deduped=Array.from(new Set(values)).sort((a,b)=>a.localeCompare(b));
      _slashPersonalityCache=deduped;
      return deduped;
    }catch(_){
      _slashPersonalityCache=['none'];
      return _slashPersonalityCache;
    }finally{
      _slashPersonalityCachePromise=null;
    }
  })();
  return _slashPersonalityCachePromise;
}

// Disabled skills are excluded from the backend skill-command map, so the slash
// picker surfaces must agree. Single gate for every place that turns /api/skills
// entries into selectable completions.
function _isSkillDisabled(skill){
  return !!(skill&&skill.disabled);
}

async function _loadSlashSkillSubArgs(force=false){
  if(_slashSkillCache&&!force) return _slashSkillCache;
  if(_slashSkillCachePromise&&!force) return _slashSkillCachePromise;
  const gen=_slashSkillCacheGen;
  _slashSkillCachePromise=(async()=>{
    try{
      const data=await api('/api/skills');
      const values=[];
      for(const skill of (data&&data.skills)||[]){
        if(_isSkillDisabled(skill)) continue;
        const name=_normalizeSlashSubArg(skill&&skill.name);
        if(name) values.push(name);
      }
      const deduped=Array.from(new Set(values)).sort((a,b)=>a.localeCompare(b));
      // A profile switch during the request bumped the generation: this payload
      // belongs to the previous profile, so leave the cache empty for the fresh
      // read instead of publishing stale names (#7509).
      if(gen!==_slashSkillCacheGen) return _slashSkillCache||[];
      _slashSkillCache=deduped;
      return deduped;
    }catch(_){
      if(gen===_slashSkillCacheGen) _slashSkillCache=null;
      return [];
    }finally{
      if(gen===_slashSkillCacheGen) _slashSkillCachePromise=null;
    }
  })();
  return _slashSkillCachePromise;
}

function invalidateSlashSkillCaches(){
  // Bump before dropping the caches: an /api/skills response still in flight was
  // generated for the previous profile and must not commit once it lands (#7509).
  _slashSkillCacheGen++;
  _slashSkillCache=null;
  _slashSkillCachePromise=null;
  _skillCommandCache=[];
  _skillCommandCacheReady=false;
  _skillCommandLoadPromise=null;
}

function _getSlashSubArgOptions(spec){
  if(Array.isArray(spec)) return Promise.resolve(spec.slice());
  if(spec==='models') return _loadSlashModelSubArgs();
  if(spec==='personalities') return _loadSlashPersonalitySubArgs();
  if(spec==='skills') return _loadSlashSkillSubArgs();
  return Promise.resolve([]);
}

let _agentCommandCacheReady=false;
let _agentCommandCacheAvailable=false;
// #7683 [CORE]: the composer fires this on every input event, so a failing
// /api/commands must not be refetched per keystroke. After a failure the next
// attempt waits this long. A successful load resets the window.
const _AGENT_COMMAND_METADATA_RETRY_COOLDOWN_MS=5000;
let _agentCommandMetadataRetryAt=0;
async function loadAgentCommandMetadata(force=false){
  if(_agentCommandCacheReady&&!force)return _agentCommandCache||[];
  if(_agentCommandCachePromise&&!force)return _agentCommandCachePromise;
  _agentCommandCachePromise=(async()=>{
    try{
      const data=await api('/api/commands');
      _agentCommandCache=Array.isArray(data&&data.commands)?data.commands:[];
      _agentCommandCacheAvailable=true;
      _agentCommandCacheReady=true;
      // A successful load clears the cooldown so the next real need (a force
      // reload, a profile switch) is not throttled by an earlier failure.
      _agentCommandMetadataRetryAt=0;
    }catch(_){
      // A transient registry failure must NOT be cached as an authoritative
      // empty registry: leave ready=false so the next call retries, and record
      // the failure so callers can distinguish an unavailable registry from a
      // genuine unknown command (#7683).
      _agentCommandCache=null;
      _agentCommandCacheAvailable=false;
      _agentCommandCacheReady=false;
    }finally{
      _agentCommandCachePromise=null;
    }
    return _agentCommandCache||[];
  })();
  return _agentCommandCachePromise;
}

async function getAgentCommandMetadata(name){
  const needle=String(name||'').trim().toLowerCase();
  if(!needle) return {available:true,command:null};
  const commands=await loadAgentCommandMetadata();
  // Exact native-name match ranks first: when BOTH `_` and `-` spellings are
  // genuinely registered, the literal spelling the user typed must win
  // regardless of registry order (#8203 round 2 re-gate).
  const byName=commands.find(cmd=>String(cmd&&cmd.name||'').toLowerCase()===needle);
  if(byName) return {available:_agentCommandCacheAvailable,command:byName};
  // Then the EXPLICIT aliases array (registry order preserved).
  const byAlias=commands.find(cmd=>Array.isArray(cmd&&cmd.aliases)&&cmd.aliases.some(a=>String(a||'').toLowerCase()===needle));
  if(byAlias) return {available:_agentCommandCacheAvailable,command:byAlias};
  // Finally the same `_` ≡ `-` slug variants the autocomplete matcher
  // advertises: typing the underscore spelling of a hyphenated command (or
  // vice versa) must resolve the registered native name, so the submit path
  // dispatches it instead of falling through to chat (#8143, #8203 round 2).
  const needles=_slashCommandSlugVariants(needle);
  const command=commands.find(cmd=>{
    const n=String(cmd&&cmd.name||'').toLowerCase();
    return needles.some(v=>n===v);
  })||null;
  // Preserve metadata availability separately from the lookup result so the
  // send path can fail closed on a transient registry failure instead of
  // leaking a known CLI-only command as plain chat text (#7683). Every
  // return above carries the same {available, command} envelope: the raw
  // early returns #8203 shipped read as undefined here and dropped known
  // CLI-only commands (e.g. /browser) into the generic chat path.
  return {available:_agentCommandCacheAvailable,command};
}

// Registry commands whose CLI behaviour is "hand the agent this prompt". Typing
// the same text without the slash asks the agent directly in the WebUI, so the
// explainer points at that instead of leaving the user at a dead end (#7683
// review). Extend the set when another prompt-style command joins the registry.
const PROMPT_STYLE_CLI_ONLY_COMMANDS=new Set(['plan','review','learn']);

function cliOnlyCommandResponse(cmdName, meta, args){
  const name=String((meta&&meta.name)||cmdName||'').trim();
  const desc=String((meta&&meta.description)||'').trim();
  const detail=desc?`\n\nIn the CLI: ${desc}`:'';
  let extra='';
  if(PROMPT_STYLE_CLI_ONLY_COMMANDS.has(name)){
    // A bare command leaves the composer empty (promptStyleComposerText), so
    // only claim a reworded request when there was one; otherwise show how to
    // ask for the same thing as a normal message (#7683 UX gate r3).
    const hasRequest=args===undefined||String(args).trim()!=='';
    const tpl=PROMPT_STYLE_COMPOSER_TEMPLATES[name];
    extra=hasRequest||!tpl
      ?'\n\nYour request is in the composer, reworded as a normal message. Edit it if needed, then send it.'
      :`\n\nAsk for it as a normal message, for example: "${tpl(PROMPT_STYLE_EXAMPLE_REQUESTS[name])}"`;
  }
  if(name==='bg'){
    extra='\n\nWebUI has the same thing: `/background` runs a prompt in a background session.';
  }
  if(name==='browser'){
    extra='\n\nBrowser tools in WebUI must be configured server-side with the agent/browser environment. Once configured, ask the model to use browser tools directly; `/browser` itself only works in `hermes chat`.';
  }
  return `\`/${name}\` is only available in the Hermes CLI.${detail}${extra}`;
}

// True when a CLI-only explainer tells the user their de-slashed text is
// already in the composer (#7683 review round 3). send() keeps the composer
// text in that case so the user presses Send instead of retyping.
function isPromptStyleCliOnlyCommand(name){
  return PROMPT_STYLE_CLI_ONLY_COMMANDS.has(String(name||'').trim());
}

// What send() leaves in the composer for a prompt-style command. Dropping only
// the slash loses the command's intent: "/plan X" means plan X without
// executing it, but "X" alone asks the agent to do X (with approvals skipped
// in YOLO mode). Reword the request so it keeps what the CLI command means.
// A bare command has no request to keep, so the composer is left empty.
const PROMPT_STYLE_COMPOSER_TEMPLATES={
  plan:(req)=>`Without executing anything yet, write an implementation plan for: ${req}`,
  review:(req)=>`Review the work we just discussed, focusing on: ${req}`,
  learn:(req)=>`Learn a reusable skill from: ${req}`,
};
const PROMPT_STYLE_EXAMPLE_REQUESTS={
  plan:'your task',
  review:'what to check',
  learn:'a folder, URL or notes',
};
function promptStyleComposerText(name, text){
  const req=String(text||'').replace(/^\s*\/\S+\s*/,'');
  if(!req.trim()) return '';
  const tpl=PROMPT_STYLE_COMPOSER_TEMPLATES[String(name||'').trim()];
  return tpl?tpl(req):req;
}

async function executeAgentCommand(text,_meta){
  return _runAgentCommandTransport(text,_meta);
}

async function executeAgentPluginCommand(text,_meta){
  return _runAgentCommandTransport(text,_meta);
}

function _canonicalizeSlashCommandToken(text,_meta){
  const s=String(text||'').trim();
  const name=String(_meta&&_meta.name||'').trim();
  if(!name||!s.startsWith('/')) return s;
  const m=/^\/([^\s/]+)([\s\S]*)$/.exec(s);
  if(!m) return s;
  const token=m[1];
  const tk=token.toLowerCase();
  const nm=name.toLowerCase();
  // Already canonical: keep the exact spelling the user typed so a genuinely
  // registered `_`-named command is dispatched verbatim (#8203 precedence).
  if(tk===nm) return s;
  // Rewrite ONLY alias-equivalent spellings: the typed token must be a `_`/`-`
  // slug variant of the native name (the relation the matcher advertises) or
  // one of its explicit aliases. A mismatched _meta must never rewrite text.
  const equivalent=_slashCommandSlugVariants(tk).indexOf(nm)!==-1
    || _slashCommandSlugVariants(nm).indexOf(tk)!==-1
    || (Array.isArray(_meta&&_meta.aliases)&&_meta.aliases.some(a=>String(a||'').toLowerCase()===tk));
  if(!equivalent) return s;
  // Canonicalize ONLY the command token; the user's arguments stay untouched.
  return '/'+name+m[2];
}

async function _runAgentCommandTransport(text,_meta){
  const command=String(text||'').trim();
  if(!command) throw new Error('command is required');
  // The metadata resolver may have matched an alias/variant spelling the exec
  // endpoint does not accept as typed (e.g. `/leaf_review` for a registered
  // `leaf-review`). Canonicalize the command token to the resolved native name
  // before transport so the advertised spelling makes the request (#8203).
  const transportCommand=_canonicalizeSlashCommandToken(command,_meta);
  const data=await api('/api/commands/exec',{
    method:'POST',
    body:JSON.stringify({command:transportCommand})
  });
  return String(data&&data.output||'(no output)');
}

async function resolveBundleCommand(text,_meta){
  const command=String(text||'').trim();
  if(!command) throw new Error('command is required');
  if(!S.session&&typeof newSession==='function'){
    await newSession();
    if(typeof renderSessionList==='function') await renderSessionList();
  }
  const sessionId=String(_meta&&(_meta.sessionId||_meta.session_id)||S&&S.session&&S.session.session_id||'').trim();
  return api('/api/commands/bundles/resolve',{
    method:'POST',
    body:JSON.stringify(sessionId?{command,session_id:sessionId}:{command})
  });
}

function _activeSlashCommandOffset(text){
  // Find the offset of the slash that begins the active command token.
  // A command token starts with / at the beginning of the line or after
  // whitespace.  Excludes ~/ path tokens and mid-word slashes (URLs,
  // provider/model IDs like openrouter/deepseek).
  if(!text||text.indexOf('\n')!==-1) return -1;
  // Scan for / at a token-initial position
  for(let i=0;i<text.length;i++){
    if(text[i]==='/'){
      // Start of line = token-initial
      if(i===0) return i;
      // After whitespace = token-initial
      if(/\s/.test(text[i-1])){
        // Exclude ~/ path tokens
        if(i+1<text.length&&text[i+1]==='~') continue;
        return i;
      }
    }
  }
  return -1;
}

function _parseSlashAutocomplete(text){
  const slashIdx=_activeSlashCommandOffset(text);
  if(slashIdx<0) return null;
  const raw=text.slice(slashIdx+1);
  const hasSpace=/\s/.test(raw);
  const parts=raw.split(/\s+/);
  const cmdName=(parts[0]||'').toLowerCase();
  const command=COMMANDS.find(c=>c.name===cmdName);
  const subArgSource=(command&&command.subArgs)?command:SLASH_SUBARG_SOURCES[cmdName];
  if(!hasSpace||!subArgSource){
    return {kind:'commands', query:raw};
  }
  const argText=raw.slice(cmdName.length).replace(/^\s+/,'');
  return {kind:'subargs', command:{name:cmdName, desc:subArgSource.desc, subArgs:subArgSource.subArgs}, query:argText.toLowerCase(), rawQuery:argText};
}

async function getSlashAutocompleteMatches(text){
  const parsed=_parseSlashAutocomplete(text);
  if(!parsed) return [];
  if(parsed.kind==='commands') return getMatchingCommands(parsed.query);
  const options=await _getSlashSubArgOptions(parsed.command.subArgs);
  return options
    .filter(opt=>String(opt).toLowerCase().startsWith(parsed.query))
    .map(opt=>({
      name:parsed.command.name,
      value:String(opt),
      desc:parsed.command.desc,
      source:'subarg',
      parent:parsed.command.name,
    }));
}

function _findComposerPathToken(text,cursor){
  const value=String(text||'');
  const rawCursor=Number(cursor);
  const pos=Number.isFinite(rawCursor)?Math.max(0,Math.min(rawCursor,value.length)):value.length;
  let start=pos;
  while(start>0&&!/\s/.test(value.charAt(start-1))) start-=1;
  let end=pos;
  while(end<value.length&&!/\s/.test(value.charAt(end))) end+=1;
  const prefix=value.slice(start,pos);
  if(!prefix.startsWith('~/')) return null;
  return {start,end,prefix};
}

async function getComposerPathAutocompleteMatches(text,cursor){
  const token=_findComposerPathToken(text,cursor);
  if(!token||typeof api!=='function') return [];
  const qs=new URLSearchParams({prefix:token.prefix}).toString();
  const data=await api(`/api/workspaces/suggest?${qs}`);
  const needle=token.prefix.toLowerCase();
  return ((data&&data.suggestions)||[])
    .map(path=>String(path||''))
    .filter(path=>path&&path.toLowerCase().startsWith(needle))
    .map(path=>({
      name:path,
      value:path,
      desc:'Workspace path',
      source:'path',
      tokenStart:token.start,
      tokenEnd:token.end,
    }));
}

function _compressionAnchorMessageKey(m){
  if(!m||!m.role||m.role==='tool') return null;
  let content='';
  try{
    content=typeof msgContent==='function' ? String(msgContent(m)||'') : String(m.content||'');
  }catch(_){
    content=String(m.content||'');
  }
  const norm=content.replace(/\s+/g,' ').trim().slice(0,160);
  const ts=m._ts||m.timestamp||null;
  const attachments=Array.isArray(m.attachments)?m.attachments.length:0;
  if(!norm && !attachments && !ts) return null;
  return {role:String(m.role||''), ts, text:norm, attachments};
}

// ── Command handlers ────────────────────────────────────────────────────────

function cmdHelp(){
  const lines=COMMANDS.map(c=>{
    // The table already stores bracketed hints ('<required>' / '[optional]')
    // after #7675 follow-up #2, so render it verbatim with one leading
    // space -- adding another pair here produced `<<model_name>>` (#7683).
    const usage=c.arg ? ` ${normalizeArgHint(c.arg)}` : '';
    // Wrap the command + usage in a code span. This text is pushed as an
    // assistant message, so it goes through renderMd(), and that pipeline
    // decodes HTML entities FIRST and then drops anything shaped like an
    // unknown HTML tag -- so bare `<effort>` / `<model_name>` vanish from the
    // rendered row (`/reasoning [show|hide|]`, `/model `) and escaping them
    // cannot help (#7683 review round 3). A code span is stashed before every
    // markdown pass, so the brackets survive.
    return `  \`/${c.name}${usage}\` — ${c.desc}`;
  });
  const msg={role:'assistant',content:t('available_commands')+'\n'+lines.join('\n')};
  S.messages.push(msg);
  renderMessages();
  showToast(t('type_slash'));
}

function cmdClear(){
  if(!S.session)return;
  S.messages=[];S.toolCalls=[];
  clearLiveToolCards();
  if(typeof clearCompressionUi==='function') clearCompressionUi();
  renderMessages();
  $('emptyState').style.display='';
  showToast(t('conversation_cleared'));
}

// Find the best matching model <option> for a slash-command query.
// Returns an exact id/label match if present, otherwise the shortest option
// whose value or label contains the query. Preferring the shortest match keeps
// a specific query like "mimo-v2.5" from being shadowed by a longer variant
// such as "mimo-v2.5-pro". See issue #3368.
//
// #3368 follow-up: a COMPLETE versioned query (ends in a digit, e.g.
// "mimo-v2.5") must not match a variant/tier suffix (e.g. "mimo-v2.5-pro") via
// substring — that silently upgrades the user to a different (paid) tier they
// did not ask for. Such a candidate is only accepted when the query also
// matches the option's visible label as a *whole word*, or when the extra text
// continues a version number. Otherwise the longer tier is rejected here and
// surfaced as a suggestion instead.
function _looksLikeVersionedModel(query){
  // e.g. "mimo-v2.5", "gpt-5.5", "claude-opus-4.6" — ends in a digit.
  return /\d$/.test(String(query||''));
}
// Build the full /model candidate set from the catalog groups returned by
// /api/models: featured `models` PLUS the truncated `extra_models` tail. Large
// provider catalogs (e.g. a Nous Portal subscription with >25 models) only
// render a "featured" subset as <option> entries — the rest live in
// extra_models and never become <select> options (see _build_nous_featured_set
// in api/config.py). The slash command exists precisely so power users can reach
// ANY catalog model by name, the same way the CLI/autocomplete can, so /model
// must resolve against this full list — not just the rendered picker options.
// Falls back to the live <select> options when the catalog fetch failed.
// Each entry mimics the <option> shape (value + textContent) so it can be passed
// straight to _bestModelMatch / _nearestModelSuggestion. Also returns a
// value->provider_id map so an extras-only winner can be injected with the right
// provider. (#3368)
function _buildModelCandidates(sel,groups){
  const options=[];
  const providerMap={};
  if(Array.isArray(groups)&&groups.length){
    for(const g of groups){
      const pid=(g&&g.provider_id)||'';
      const push=m=>{
        if(!m||!m.id) return;
        options.push({value:m.id,textContent:m.label||m.id});
        if(pid&&!(m.id in providerMap)) providerMap[m.id]=pid;
      };
      for(const m of (Array.isArray(g.models)?g.models:[])) push(m);
      for(const m of (Array.isArray(g.extra_models)?g.extra_models:[])) push(m);
    }
  }
  if(!options.length&&sel){
    for(const o of Array.from(sel.options||[])) options.push({value:o.value,textContent:o.textContent});
  }
  return {options,providerMap};
}
// Configured aliases are routing instructions, not fuzzy search terms. Hermes
// encodes them as `provider/model`, while duplicate-provider picker rows use
// `@provider:model`. Preserve that provider across the representation boundary;
// if the model is not currently catalogued, keep the explicit routed value so
// the eventual provider error is visible rather than silently choosing a
// same-named model from another provider.
function _resolveModelAliasTarget(options,providerMap,target){
  if(target&&typeof target==='object'){
    const model=String(target.model||'').trim();
    const routeProvider=String(target.route_provider||'').trim();
    if(model&&routeProvider){
      return {value:`@${routeProvider}:${model}`,provider:routeProvider};
    }
    return null;
  }
  const raw=String(target||'').trim();
  const slash=raw.indexOf('/');
  if(slash<=0||slash===raw.length-1) return null;
  const provider=raw.slice(0,slash);
  const model=raw.slice(slash+1);
  const routedPrefix=`@${provider}:`;
  for(const option of (options||[])){
    const value=String(option&&option.value!==undefined?option.value:option);
    let optionProvider=String((providerMap&&providerMap[value])||'');
    if(!optionProvider&&typeof _providerFromModelValue==='function'){
      optionProvider=String(_providerFromModelValue(value)||'');
    }
    if(optionProvider.toLowerCase()!==provider.toLowerCase()) continue;
    const nativeModel=value.toLowerCase().startsWith(routedPrefix.toLowerCase())
      ?value.slice(routedPrefix.length)
      :value;
    if(nativeModel.toLowerCase()===model.toLowerCase()) return {value,provider};
  }
  return {value:`${routedPrefix}${model}`,provider};
}
function _bestModelMatch(options,query){
  let best=null;
  const versioned=_looksLikeVersionedModel(query);
  for(const opt of options){
    const value=opt.value.toLowerCase();
    const text=opt.textContent.toLowerCase();
    if(value===query||text===query) return opt.value;
    if(value.includes(query)||text.includes(query)){
      if(versioned){
        // Reject a longer variant where the query is immediately followed by a
        // tier/variant suffix ("-pro", "-flash", " pro", etc.) rather than a
        // version continuation. Tested on the option value (canonical id).
        const idx=value.indexOf(query);
        const after=idx>=0?value.charAt(idx+query.length):'';
        // after === '' → query is a suffix of value (exact-ish, allow)
        // after is a digit or '.' → version continuation (allow, e.g. v2 → v2.5)
        // after is '-' or other → variant/tier suffix (reject)
        if(after && after!=='.' && !/\d/.test(after)) continue;
      }
      if(best===null||opt.value.length<best.length) best=opt.value;
    }
  }
  return best;
}

// When a versioned query has no clean match, find the closest catalog option
// (a longer variant that the query is a prefix of) to offer as a suggestion,
// e.g. "mimo-v2.5" → "mimo-v2.5-pro". Returns the suggested option value, or ''.
function _nearestModelSuggestion(options,query){
  let suggestion='';
  for(const opt of options){
    const value=opt.value.toLowerCase();
    if(value.includes(query)){
      const cand=opt.value;
      if(!suggestion||cand.length<suggestion.length) suggestion=cand;
    }
  }
  return suggestion;
}

async function cmdModel(args){
  if(!args){showToast(t('model_usage'));return;}
  const sel=$('modelSelect');
  if(!sel)return;
  let q=args.toLowerCase();
  // Fetch /api/models once: it carries both the alias map AND the full catalog
  // groups (featured `models` + truncated `extra_models`). Resolve aliases, then
  // build the full candidate set so /model can reach ANY catalog model by name —
  // not just the subset rendered as <option> entries. On large provider catalogs
  // (e.g. a Nous Portal subscription) the picker only renders ~25 "featured"
  // models; the rest live in extra_models and are absent from sel.options. The
  // CLI resolves against the full catalog, so /model must too. (#3368)
  let modelsData=null;
  let aliasTarget=null;
  try {
    const resp=await fetch(new URL('api/models',document.baseURI||location.href).href);
    if(resp.ok){
      modelsData=await resp.json();
      let routedAliasMatched=false;
      const routedAliases=modelsData.model_alias_routes||{};
      for(const [alias,target] of Object.entries(routedAliases)){
        if(alias.toLowerCase()===q){
          routedAliasMatched=true;
          aliasTarget=target;
          q=String(target&&typeof target==='object'?target.model:target).toLowerCase();
          break;
        }
      }
      if(!routedAliasMatched){
        const aliases=modelsData.aliases||{};
        for(const [alias,modelId] of Object.entries(aliases)){
          if(alias.toLowerCase()===q){
            aliasTarget=modelId;
            q=String(modelId||'').toLowerCase();
            break;
          }
        }
      }
    }
  } catch(_){/* non-critical, fall through to fuzzy match */}
  const {options:candidates,providerMap}=_buildModelCandidates(sel,modelsData&&modelsData.groups);
  const aliasRoute=aliasTarget?_resolveModelAliasTarget(candidates,providerMap,aliasTarget):null;
  // A provider-qualified alias is authoritative. For ordinary text, first try an
  // exact match within the active provider's optgroup, then retain the existing
  // fuzzy lookup behavior.
  const preferred=(aliasRoute&&aliasRoute.provider)||(S&&S.session&&S.session.model_provider)||window._activeProvider||null;
  let match=aliasRoute
    ?aliasRoute.value
    :(typeof _findModelInDropdown==='function'?_findModelInDropdown(q,sel,preferred):null);
  // Fallback: fuzzy match across the FULL catalog (featured + extras), so an
  // exact bare model living in the extras tail (e.g. "mimo-v2.5" alongside the
  // featured "mimo-v2.5-pro") still wins — exact/shortest-match in _bestModelMatch.
  if(!match){
    match=_bestModelMatch(candidates,q);
  }
  // Fallback: if q has provider/ prefix (e.g. "deepseek/deepseek-v4-flash"),
  // try the bare model name (which is how options appear for the active provider)
  if(!match && q.includes('/')){
    const bare=q.slice(q.lastIndexOf('/')+1);
    match=_bestModelMatch(candidates,bare);
    // #3368: a versioned slash-qualified query whose only near catalog entry is a
    // rejected tier variant (e.g. "xiaomi/mimo-v2.5" when only "xiaomi/mimo-v2.5-pro"
    // exists) must NOT silently direct-update to the invalid name — fall through to
    // the no-match/"did you mean?" toast instead. The cross-provider direct-update
    // path below is only for genuinely off-catalog providers with no near variant.
    const nearSuggestion=_nearestModelSuggestion(candidates,q)||_nearestModelSuggestion(candidates,bare);
    const versionedNoSnap=_looksLikeVersionedModel(bare)&&nearSuggestion;
    // Cross-provider fallback: if still no match, the model is from a
    // different provider not in the dropdown. Call /api/session/update directly.
    if(!match && !versionedNoSnap && S&&S.session&&S.session.session_id){
      const provider=q.slice(0,q.indexOf('/'));
      try{
        const resp=await fetch(new URL('api/session/update',document.baseURI||location.href).href,{
          method:'POST',
          headers:{'Content-Type':'application/json'},
          body:JSON.stringify({
            session_id:S.session.session_id,
            model:q,
            model_provider:provider,
          }),
        });
        if(resp.ok){
          S.session.model=q;
          S.session.model_provider=provider;
          if(typeof syncTopbar==='function') syncTopbar();
          showToast(t('switched_to')+q);
          return;
        }
      }catch(_){/* fall through to "no model match" */}
    }
  }
  if(!match){
    // #3368: when a complete versioned name (e.g. "mimo-v2.5") doesn't match
    // because only a longer tier variant exists ("mimo-v2.5-pro"), don't snap
    // to it — say no-match and suggest the near variant so the user can opt in.
    // no_model_match already ends with an opening quote, so close it with args+".
    let msg=t('no_model_match')+`${args}"`;
    const suggestion=_nearestModelSuggestion(candidates,q);
    if(suggestion){
      // model_did_you_mean is a placeholder template; t() invokes it with the
      // suggestion as its arg. (Calling t() without the arg renders "undefined".)
      msg+=t('model_did_you_mean', suggestion);
    }
    showToast(msg);
    return;
  }
  // The winning model may live in the extras tail (not a rendered <option>), so
  // a bare `sel.value=match` would silently no-op. Inject the option with its
  // provider before selecting so onchange() persists the correct model+provider
  // end-to-end. _ensureModelOptionInDropdown reuses the existing option when one
  // is already rendered. (#3368)
  const hasOption=Array.from(sel.options||[]).some(o=>o.value===match);
  const matchProvider=(aliasRoute&&aliasRoute.provider)||providerMap[match]||null;
  if((aliasRoute||!hasOption) && typeof _ensureModelOptionInDropdown==='function'){
    _ensureModelOptionInDropdown(match,sel,matchProvider);
  }else{
    sel.value=match;
  }
  await sel.onchange();
  showToast(t('switched_to')+match);
}

async function cmdWorkspace(args){
  if(!args){showToast(t('workspace_usage'));return;}
  try{
    const data=await api('/api/workspaces');
    const q=args.toLowerCase();
    const ws=(data.workspaces||[]).find(w=>
      (w.name||'').toLowerCase().includes(q)||w.path.toLowerCase().includes(q)
    );
    if(!ws){showToast(t('no_workspace_match')+`"${args}"`);return;}
    if(typeof switchToWorkspace==='function') await switchToWorkspace(ws.path, ws.name||ws.path);
    else showToast(t('switched_workspace')+(ws.name||ws.path));
  }catch(e){showToast(t('workspace_switch_failed')+e.message);}
}

async function cmdTerminal(){
  let data=null;
  try{
    data=await api('/api/workspaces');
    if(typeof syncTerminalBackendState==='function') syncTerminalBackendState(data);
    if(data&&data.terminal_remote_backend){
      const msg=typeof _terminalRemoteBackendUnsupportedMessage==='function'
        ? _terminalRemoteBackendUnsupportedMessage()
        : 'Embedded terminal is only supported for local terminal backends.';
      showToast(msg,3200,'warning');
      if(typeof syncTerminalButton==='function') syncTerminalButton();
      return;
    }
  }catch(_){}
  if(!S.session&&typeof newSession==='function'){
    if(!S._profileSwitchWorkspace&&!S._profileDefaultWorkspace){
      const first=(data&&data.workspaces||[])[0];
      S._profileSwitchWorkspace=(data&&data.last)||(first&&first.path)||null;
    }
    // System-minted session (#6022): opening the terminal auto-creates a
    // session — explicit worktree:false so the config default can't leak.
    await newSession(false, {worktree: false});
  }
  if(!S.session||!S.session.workspace){
    showToast(t('terminal_no_workspace_title'),2600,'warning');
    if(typeof syncTerminalButton==='function') syncTerminalButton();
    return;
  }
  if(typeof toggleComposerTerminal==='function') await toggleComposerTerminal(true);
}

async function cmdNew(){
  if(typeof clearCompressionUi==='function') clearCompressionUi();
  // newSession() refreshes the sidebar itself; a second awaited render only
  // queued another full list read in front of the focus (#7996).
  await newSession();
  $('msg').focus();
  showToast(t('new_session'));
}

function _manualCompressionVisibleMessages(){
  return (S.messages||[]).filter(m=>{
    if(!m||!m.role||m.role==='tool') return false;
    if(m.role==='assistant'){
      const hasTc=Array.isArray(m.tool_calls)&&m.tool_calls.length>0;
      const hasTu=Array.isArray(m.content)&&m.content.some(p=>p&&p.type==='tool_use');
      if(hasTc||hasTu|| (typeof _messageHasReasoningPayload==='function' && _messageHasReasoningPayload(m))) return true;
    }
    return typeof msgContent==='function' ? !!msgContent(m) || !!m.attachments?.length : !!m.content || !!m.attachments?.length;
  });
}

function _manualCompressionSleep(ms){
  return new Promise(resolve=>setTimeout(resolve, ms));
}

async function _pollManualCompressionResult(sid){
  let delay=700;
  while(true){
    const data=await api(`/api/session/compress/status?session_id=${encodeURIComponent(sid)}`);
    if(data&&data.status==='done') return data;
    if(data&&data.status==='error'){
      const err=new Error(data.error||'Compression failed');
      err.status=data.error_status||400;
      throw err;
    }
    if(data&&data.status==='idle') throw new Error('Compression job is no longer available');
    await _manualCompressionSleep(delay);
    delay=Math.min(2000, delay+300);
  }
}

async function _applyManualCompressionResult(data, focusTopic, visibleCount, commandText){
  if(data&&data.session){
    const currentSid=S.session&&S.session.session_id;
    if(data.session.session_id&&data.session.session_id!==currentSid){
      await loadSession(data.session.session_id);
    }else{
      S.session=data.session;
      S.messages=data.session.messages||[];
      S.toolCalls=data.session.tool_calls||[];
      clearLiveToolCards();
      try{localStorage.setItem('hermes-webui-session',S.session.session_id);}catch(_){}
      if(typeof _setActiveSessionUrl==='function') _setActiveSessionUrl(S.session.session_id);
      // Restore paging signals from the (possibly full) transcript response.
      // A successful /compress returns the full transcript, so the bounded
      // preflight's _messagesTruncated/_oldestIdx must be reset before render
      // (#7628). Same restore-before-render ordering as the settle/cancel paths.
      if(typeof _messagesTruncated!=='undefined') _messagesTruncated=!!data.session._messages_truncated;
      if(typeof _oldestIdx!=='undefined') _oldestIdx=data.session._messages_offset||0;
      syncTopbar();
      renderMessages();
      await renderSessionList();
      updateQueueBadge(S.session.session_id);
    }
  }
  const summary=data&&data.summary;
  if(typeof setCompressionUi==='function'&&S.session){
    const referenceMsg=(S.messages||[]).find(m=>typeof _isContextCompactionMessage==='function'&&_isContextCompactionMessage(m));
    const messageRef=referenceMsg?msgContent(referenceMsg)||String(referenceMsg.content||''):'';
    const summaryRef=summary&&typeof summary.reference_message==='string' ? String(summary.reference_message||'').trim() : '';
    // Prefer the persisted compaction handoff when it already exists in session state.
    // The short summary fallback is only for environments where that message is unavailable.
    const referenceText=messageRef || summaryRef;
    const effectiveFocus=(data&&data.focus_topic)||focusTopic||'';
    setCompressionUi({
      sessionId:S.session.session_id,
      phase:'done',
      focusTopic:effectiveFocus,
      commandText:effectiveFocus?`/compress ${effectiveFocus}`:(commandText||'/compress'),
      beforeCount:visibleCount,
      summary:summary||null,
      referenceText,
      anchorVisibleIdx: data?.session?.compression_anchor_visible_idx,
      anchorMessageKey: data?.session?.compression_anchor_message_key||null,
    });
  }
  if(typeof setComposerStatus==='function') setComposerStatus('');
  renderMessages();
  if(typeof _setCompressionSessionLock==='function') _setCompressionSessionLock(null);
}

async function resumeManualCompressionForSession(sid){
  if(!sid) return;
  try{
    const status=await api(`/api/session/compress/status?session_id=${encodeURIComponent(sid)}`);
    if(!status||status.status!=='running') return;
    const visibleMessages=_manualCompressionVisibleMessages();
    const visibleCount=visibleMessages.length;
    const anchorMessageKey=_compressionAnchorMessageKey(visibleMessages[visibleMessages.length-1]||null);
    if(typeof setBusy==='function') setBusy(true);
    if(typeof setComposerStatus==='function') setComposerStatus(t('compressing'));
    if(typeof setCompressionUi==='function'){
      setCompressionUi({
        sessionId:sid,
        phase:'running',
        focusTopic:status.focus_topic||'',
        commandText:status.focus_topic?`/compress ${status.focus_topic}`:'/compress',
        beforeCount:visibleCount,
        anchorVisibleIdx:Math.max(0, visibleCount-1),
        anchorMessageKey,
      });
    }
    renderMessages();
    const done=await _pollManualCompressionResult(sid);
    if(!S.session||S.session.session_id!==sid) return;
    await _applyManualCompressionResult(done, status.focus_topic||'', visibleCount, status.focus_topic?`/compress ${status.focus_topic}`:'/compress');
  }catch(e){
    // No active compression job or transient server error — not a real failure.
    // 404: route missed or session gone; 5xx: backend exception during status check.
    if(e&&(!e.status||e.status===404||e.status>=500)) return;
    // #7710: a cross-profile refusal now arrives as 409
    // (``session_profile_mismatch``) where it used to be a 404 that hit the
    // benign early-return above. It is not a compression failure, so do not
    // render the error state or locally settle the compression UI.
    if(e&&e.status===409&&typeof _sessionProfileMismatchFromError==='function'
       &&_sessionProfileMismatchFromError(e)) return;
    if(S.session&&S.session.session_id===sid&&typeof setCompressionUi==='function'){
      const visibleMessages=_manualCompressionVisibleMessages();
      setCompressionUi({
        sessionId:sid,
        phase:'error',
        focusTopic:'',
        commandText:'/compress',
        beforeCount:visibleMessages.length,
        errorText:`Compression failed: ${e.message}`,
        anchorVisibleIdx:Math.max(0, visibleMessages.length-1),
        anchorMessageKey:null,
      });
      renderMessages();
    }
  }finally{
    if(S.session&&S.session.session_id===sid){
      if(typeof _setCompressionSessionLock==='function') _setCompressionSessionLock(null);
      if(typeof setBusy==='function') setBusy(false);
      if(typeof setComposerStatus==='function') setComposerStatus('');
    }
  }
}

async function _runManualCompression(focusTopic){
  if(!S.session){showToast(t('no_active_session'));return;}
  let visibleCount=0;
  try{
    const sid=S.session.session_id;
    // Preflight: verify the viewed session still exists before compressing.
    // This avoids a confusing "not found" toast when the UI is stale.
    try{
      // Bounded tail: a bare preflight used to pull and re-redact the whole
      // transcript before every manual compression (#7310/#7625). Session
      // existence + the current tail is all this preflight needs.
      const live=await api(`/api/session?session_id=${encodeURIComponent(sid)}&messages=1&resolve_model=0&msg_limit=30&expand_renderable=1`);
      if(!live||!live.session||live.session.session_id!==sid){
        throw new Error('session no longer available');
      }
      S.session=live.session;
      S.messages=live.session.messages||[];
      S.toolCalls=live.session.tool_calls||[];
      if(typeof _messagesTruncated!=='undefined') _messagesTruncated=!!(live.session._messages_truncated);
      if(typeof _oldestIdx!=='undefined') _oldestIdx=live.session._messages_offset||0;
    }catch(preflightErr){
      if(typeof clearCompressionUi==='function') clearCompressionUi();
      if(typeof _setCompressionSessionLock==='function') _setCompressionSessionLock(null);
      if(typeof setBusy==='function') setBusy(false);
      if(typeof setComposerStatus==='function') setComposerStatus('');
      renderMessages();
      showToast('Compression failed: '+(preflightErr.message||'session no longer available'));
      return;
    }
    if(typeof setBusy==='function') setBusy(true);
    const body={session_id:sid};
    if(focusTopic) body.focus_topic=focusTopic;
    const visibleMessages=_manualCompressionVisibleMessages();
    visibleCount=visibleMessages.length;
    const anchorVisibleIdx=Math.max(0, visibleCount - 1);
    const anchorMessageKey=_compressionAnchorMessageKey(visibleMessages[visibleMessages.length-1]||null);
    const commandText=focusTopic?`/compress ${focusTopic}`:'/compress';
    if(typeof setCompressionUi==='function'){
      setCompressionUi({
        sessionId:S.session.session_id,
        phase:'running',
        focusTopic:focusTopic||'',
        commandText,
        beforeCount:visibleCount,
        anchorVisibleIdx,
        anchorMessageKey,
      });
    }
    if(typeof setComposerStatus==='function') setComposerStatus(t('compressing'));
    renderMessages();
    const started=await api('/api/session/compress/start',{method:'POST',body:JSON.stringify(body)});
    if(started&&started.status==='error'){
      const err=new Error(started.error||'Compression failed');
      err.status=started.error_status||400;
      throw err;
    }
    const data=(started&&started.status==='done')?started:await _pollManualCompressionResult(sid);
    await _applyManualCompressionResult(data, focusTopic, visibleCount, commandText);
  }catch(e){
    if(typeof setCompressionUi==='function'){
      const currentSid=S.session&&S.session.session_id;
      setCompressionUi({
        sessionId:currentSid||'',
        phase:'error',
        focusTopic:(focusTopic||'').trim(),
        commandText:focusTopic?`/compress ${focusTopic}`:'/compress',
        beforeCount:(S.messages||[]).filter(m=>m&&m.role&&m.role!=='tool').length,
        errorText:`Compression failed: ${e.message}`,
        anchorVisibleIdx: Math.max(0, visibleCount - 1),
        anchorMessageKey:null,
      });
    }
    if(typeof _setCompressionSessionLock==='function') _setCompressionSessionLock(null);
    if(typeof setBusy==='function') setBusy(false);
    if(typeof setComposerStatus==='function') setComposerStatus('');
    renderMessages();
    showToast('Compression failed: '+e.message);
    return;
  }
  if(typeof setBusy==='function') setBusy(false);
}

async function cmdCompress(args){
  await _runManualCompression((args||'').trim());
}

async function cmdCompact(args){
  await _runManualCompression((args||'').trim());
}

async function cmdUsage(){
  const next=!window._showTokenUsage;
  window._showTokenUsage=next;
  try{
    await api('/api/settings',{method:'POST',body:JSON.stringify({show_token_usage:next})});
  }catch(e){}
  // Update the settings checkbox if the panel is open
  const cb=$('settingsShowTokenUsage');
  if(cb) cb.checked=next;
  renderMessages();
  showToast(next?t('token_usage_on'):t('token_usage_off'));
}

async function cmdTheme(args){
  const themes=['system','dark','light'];
  const skins=(_SKINS||[]).map(s=>(s.value||s.name).toLowerCase());
  const legacyThemes=Object.keys(_LEGACY_THEME_MAP||{});
  const val=(args||'').toLowerCase().trim();
  // Check if it's a theme
  if(themes.includes(val)||legacyThemes.includes(val)){
    const appearance=_normalizeAppearance(
      val,
      legacyThemes.includes(val)?null:localStorage.getItem('hermes-skin')
    );
    localStorage.setItem('hermes-theme',appearance.theme);
    localStorage.setItem('hermes-skin',appearance.skin);
    _applyTheme(appearance.theme);
    _applySkin(appearance.skin);
    try{await api('/api/settings',{method:'POST',body:JSON.stringify({theme:appearance.theme,skin:appearance.skin})});}catch(e){}
    const sel=$('settingsTheme');
    if(sel)sel.value=appearance.theme;
    const skinSel=$('settingsSkin');
    if(skinSel)skinSel.value=appearance.skin;
    if(typeof _syncThemePicker==='function') _syncThemePicker(appearance.theme);
    if(typeof _syncSkinPicker==='function') _syncSkinPicker(appearance.skin);
    showToast(t('theme_set')+appearance.theme+(legacyThemes.includes(val)?` + ${appearance.skin}`:''));
    return;
  }
  // Check if it's a skin
  if(skins.includes(val)){
    const appearance=_normalizeAppearance(localStorage.getItem('hermes-theme'),val);
    localStorage.setItem('hermes-theme',appearance.theme);
    localStorage.setItem('hermes-skin',appearance.skin);
    _applyTheme(appearance.theme);
    _applySkin(appearance.skin);
    try{await api('/api/settings',{method:'POST',body:JSON.stringify({theme:appearance.theme,skin:appearance.skin})});}catch(e){}
    const sel=$('settingsSkin');
    if(sel)sel.value=appearance.skin;
    const themeSel=$('settingsTheme');
    if(themeSel)themeSel.value=appearance.theme;
    if(typeof _syncThemePicker==='function') _syncThemePicker(appearance.theme);
    if(typeof _syncSkinPicker==='function') _syncSkinPicker(appearance.skin);
    showToast(t('theme_set')+appearance.skin);
    return;
  }
  showToast(t('theme_usage')+themes.join('|')+' | '+skins.join('|')+' | legacy:'+legacyThemes.join('|'));
}

// Subcommands owned by the agent's own /skills write-approval handler
// (hermes_cli/write_approval_commands.py via gateway/slash_commands.py) — these must
// fall through to the normal send path rather than be swallowed by the local search below.
// Includes every alias that handler accepts: approve/apply, reject/deny/drop, approval/mode.
// Keep in sync with handle_pending_subcommand() — a missing alias is silently swallowed here.
const SKILLS_AGENT_SUBCOMMANDS=['pending','approve','apply','reject','deny','drop','diff','approval','mode'];

function cmdSkills(args){
  const sub=(args||'').trim().split(/\s+/)[0].toLowerCase();
  if(SKILLS_AGENT_SUBCOMMANDS.includes(sub)) return false;
  (async()=>{
    try{
      const data = await api('/api/skills');
      let skills = data.skills || [];
      if(args){
        const q = args.toLowerCase();
        skills = skills.filter(s =>
          (s.name||'').toLowerCase().includes(q) ||
          (s.description||'').toLowerCase().includes(q) ||
          (s.category||'').toLowerCase().includes(q)
        );
      }
      if(!skills.length){
        const msg = {role:'assistant', content: args ? `No skills matching "${args}".` : 'No skills found.'};
        S.messages.push(msg); renderMessages(); return;
      }
      // Group by category
      const byCategory = {};
      skills.forEach(s => {
        const cat = s.category || 'General';
        if(!byCategory[cat]) byCategory[cat] = [];
        byCategory[cat].push(s);
      });
      const lines = [];
      for(const [cat, items] of Object.entries(byCategory).sort()){
        lines.push(`**${cat}**`);
        items.forEach(s => {
          const desc = s.description ? ` — ${s.description.slice(0,80)}${s.description.length>80?'...':''}` : '';
          lines.push(`  \`${s.name}\`${desc}`);
        });
        lines.push('');
      }
      const header = args
        ? `Skills matching "${args}" (${skills.length}):\n\n`
        : `Available skills (${skills.length}):\n\n`;
      S.messages.push({role:'assistant', content: header + lines.join('\n')});
      renderMessages();
      showToast(t('type_slash'));
    }catch(e){
      showToast('Failed to load skills: '+e.message);
    }
  })();
  return true;
}

async function cmdUse(args){
  if(!args){
    S.messages.push({role:'assistant',content:'Usage: `/use <skill-name>` — forces the agent to consult that skill before its next response.'});
    renderMessages();
    return;
  }
  let resolve;
  const pending = {sessionId:S.session&&S.session.session_id||null,promise:null};
  pending.promise = new Promise(r => { resolve = r; });
  _forcedSkillDirectivePending = pending;
  const isCurrentSession = () => !pending.sessionId || (S.session&&S.session.session_id)===pending.sessionId;
  try{
    if(!S.session&&typeof newSession==='function'){
      await newSession();
      pending.sessionId=S.session&&S.session.session_id||null;
      if(typeof renderSessionList==='function') await renderSessionList();
    }
    const data = await api('/api/skills');
    const skills = data.skills || [];
    const match = skills.find(s => (s.name||'').toLowerCase() === args.toLowerCase());
    if(!match){
      resolve(null);
      if(_forcedSkillDirectivePending===pending)_forcedSkillDirectivePending = null;
      if(isCurrentSession()){
        const msg = {role:'assistant', content:`No skill named \`${args}\`. Use \`/skills\` to see available skills.`};
        S.messages.push(msg); renderMessages();
      }
      return;
    }
    // Existing canonical request shape: api(`/api/skills/content?name=${encodeURIComponent(match.name)}`)
    const detail = await api(`/api/skills/content?name=${encodeURIComponent(match.name)}${pending.sessionId?`&session_id=${encodeURIComponent(pending.sessionId)}`:''}`);
    const skillContent = detail&&typeof detail.content==='string' ? detail.content.trim() : '';
    if(!skillContent) throw new Error(`Skill \`${match.name}\` has no readable content.`);
    if(pending.sessionId&&typeof _refreshSessionSkillUsageForOwner==='function'){
      void _refreshSessionSkillUsageForOwner(pending.sessionId);
    }
    const directive = `[USER OVERRIDE] You MUST follow the skill '${match.name}' content provided below before responding to the next message.`;
    resolve({name:match.name,directive,content:skillContent});
    if(isCurrentSession()){
      S.messages.push({role:'assistant', content:`Next turn: skill \`${match.name}\` will be forced.`});
      renderMessages();
    }
    showToast(`Skill \`${match.name}\` will be used for next turn.`);
  }catch(e){
    resolve(null);
    if(_forcedSkillDirectivePending===pending)_forcedSkillDirectivePending = null;
    showToast('Failed to load skills: '+e.message);
  }
}

async function cmdPersonality(args){
  if(!S.session){showToast(t('no_active_session'));return;}
  if(!args){
    // List available personalities
    try{
      const data=await api('/api/personalities');
      if(!data.personalities||!data.personalities.length){
        showToast(t('no_personalities'));
        return;
      }
      const list=data.personalities.map(p=>`  **${p.name}**${p.description?' — '+p.description:''}`).join('\n');
      S.messages.push({role:'assistant',content:t('available_personalities')+'\n\n'+list+t('personality_switch_hint')});
      renderMessages();
    }catch(e){showToast(t('personalities_load_failed'));}
    return;
  }
  const name=args.trim();
  if(name.toLowerCase()==='none'||name.toLowerCase()==='default'||name.toLowerCase()==='clear'){
    try{
      await api('/api/personality/set',{method:'POST',body:JSON.stringify({session_id:S.session.session_id,name:''})});
      showToast(t('personality_cleared'));
    }catch(e){showToast(t('failed_colon')+e.message);}
    return;
  }
  try{
    const res=await api('/api/personality/set',{method:'POST',body:JSON.stringify({session_id:S.session.session_id,name})});
    S.messages.push({role:'assistant',content:t('personality_set')+`**${name}**`});
    renderMessages();
    showToast(t('personality_set')+name);
  }catch(e){showToast(t('failed_colon')+e.message);}
}

async function cmdStop(){
  if(!S.session){showToast(t('no_active_session'));return;}
  if(!S.activeStreamId){showToast(t('no_active_task'));return;}
  if(typeof cancelStream==='function'){
    if(await cancelStream('slash-stop')) showToast(t('stream_stopped'));
    else showToast(t('cancel_failed'),null,'error');
  }
  else showToast(t('cancel_unavailable'));
}

async function cmdGoal(args){
  if(!S.session){await newSession();}
  if(!S.session||!S.session.session_id){showToast(t('no_active_session'));return;}
  const activeSid=S.session.session_id;
  try{
    // #6703: re-assert the explicit-pick marker on /api/goal the same way
    // /api/chat/start does. Without it the server's model resolver treats a
    // persisted cross-provider pick as stale and silently reverts the session
    // to the profile default mid-session (e.g. while /goal is running).
    const _goalModel=S.session.model||($('modelSelect')&&$('modelSelect').value)||'';
    const _goalProvider=S.session.model_provider||null;
    const _pendingPick=(typeof _readPendingSessionModel==='function')
      ? _readPendingSessionModel(activeSid)
      : null;
    const _pendingPickMatch=_pendingPick
      && _pendingPick.model===_goalModel
      && String(_pendingPick.model_provider||'')===String(_goalProvider||'');
    const _defaultModel=(typeof window!=='undefined' && window._defaultModel)||'';
    const _activeProvider=(typeof window!=='undefined' && window._activeProvider)||null;
    const _isCrossProviderPick=_goalModel
      && _goalProvider
      && _defaultModel
      && _activeProvider
      && _goalModel !== _defaultModel
      && String(_goalProvider||'') !== String(_activeProvider||'');
    const _explicitPick=(_pendingPickMatch||_isCrossProviderPick)||undefined;
    // Do NOT consume the pending explicit-pick marker here: a control-only
    // invocation (e.g. /goal status) skips server-side model resolution, so a
    // pre-request clear would drop the pick without using it. Consume it below,
    // only after a successful kickoff (r.stream_id), re-checking that the stored
    // marker still matches the model/provider captured for this kickoff (#6705).
    const r=await api('/api/goal',{method:'POST',body:JSON.stringify({
      session_id:activeSid,
      args:args||'',
      workspace:S.session.workspace,
      model:_goalModel,
      model_provider:_goalProvider,
      explicit_model_pick:_explicitPick,
      profile:S.activeProfile||S.session.profile||'default',
    })});
    const msg = (() => {
      const raw = String((r && r.message) || '').trim();
      const key = String((r && r.message_key) || '').trim();
      const args = Array.isArray(r && r.message_args) ? r.message_args : [];
      if (raw.includes('\n')) return raw;
      if (key && typeof t === 'function') {
        const translated = String(t(key, ...args));
        if (translated && translated !== key) return translated;
      }
      return raw;
    })();
    if(msg){
      S.messages.push({role:'assistant',content:msg,_ts:Date.now()/1000,_goalStatus:true,_transient:true});
      renderMessages({preserveScroll:true});
      showToast(msg.split('\n')[0],2600);
    }
    if(!r||!r.stream_id)return;
    // #6705: consume the one-shot pending explicit-pick marker only after a
    // successful kickoff. Re-read the stored marker and clear it only if it
    // still matches the model/provider captured above — a control command (no
    // stream_id) must leave the marker intact for the next real send, and a
    // marker re-recorded mid-flight (newer onchange) must not be clobbered.
    if(_pendingPickMatch && typeof _readPendingSessionModel==='function' && typeof _clearPendingSessionModel==='function'){
      const _stillPending=_readPendingSessionModel(activeSid);
      if(_stillPending
        && _stillPending.model===_goalModel
        && String(_stillPending.model_provider||'')===String(_goalProvider||'')){
        _clearPendingSessionModel(activeSid);
      }
    }
    S.toolCalls=[];
    if(typeof clearLiveToolCards==='function')clearLiveToolCards();
    appendThinking();setBusy(true);
    setComposerStatus(t('goal_working_toward'));
    S.activeStreamId=r.stream_id;
    if(S.session&&S.session.session_id===activeSid){
      S.session.active_stream_id=r.stream_id;
      if(typeof r.pending_started_at==='number')S.session.pending_started_at=r.pending_started_at;
      if(r.effective_model)S.session.model=r.effective_model;
      if(r.effective_model_provider)S.session.model_provider=r.effective_model_provider;
    }
    INFLIGHT[activeSid]={messages:[...S.messages],uploaded:[],toolCalls:[]};
    if(typeof markInflight==='function')markInflight(activeSid,r.stream_id);
    if(typeof saveInflightState==='function')saveInflightState(activeSid,{streamId:r.stream_id,messages:INFLIGHT[activeSid].messages,uploaded:[],toolCalls:[]});
    startApprovalPolling(activeSid);
    startClarifyPolling(activeSid);
    if(typeof _fetchYoloState==='function')_fetchYoloState(activeSid);
    attachLiveStream(activeSid,r.stream_id,[]);
    if(typeof renderSessionList==='function')void renderSessionList();
  }catch(e){
    let err=String((e&&e.message)||e||'Goal command failed');
    // The /goal gate refusal explains itself in `message`; `error` is only its
    // code. Other failures keep `error`: a failed kickoff's `message` is still
    // the goal-set text from the step that succeeded.
    try{const body=JSON.parse((e&&e.body)||'');if(body&&body.error==='unsupported_gate'&&body.message)err=String(body.message);}catch(_){}
    S.messages.push({role:'assistant',content:`**Goal command failed:** ${err}`,_ts:Date.now()/1000,_error:true});
    renderMessages({preserveScroll:true});
    showToast(err,3000);
  }
}

// ── Busy-input mode commands ──────────────────────────────────────────────
// These commands let users override the default message mode setting for a
// specific message.  They are only meaningful while the agent is running.

/**
 * /queue <message> — Explicitly queue a message for the next turn.
 * Works regardless of the default message mode setting.
 */
async function cmdQueue(args){
  const msg=(args||'').trim();
  if(!msg){showToast(t('cmd_queue_no_msg'));return;}
  // If nothing is running, /queue <msg> just sends like a normal message
  if(!S.busy){
    const inp=$('msg');
    if(inp){inp.value=msg;}
    if(typeof send==='function'){await send();}
    return;
  }
  if(!S.session){showToast(t('no_active_session'));return;}
  queueSessionMessage(S.session.session_id,{text:msg,files:[...S.pendingFiles],model:S.session&&S.session.model||($('modelSelect')&&$('modelSelect').value)||'',profile:S.activeProfile||'default'});
  updateQueueBadge(S.session.session_id);
  S.pendingFiles=[];renderTray();
  showToast(t('cmd_queue_confirm'),2000);
}

/**
 * /interrupt <message> — Cancel the current turn and send a new message.
 * Calls cancelStream() then queues the message so the drain picks it up.
 */
async function cmdInterrupt(args){
  const msg=(args||'').trim();
  if(!msg){showToast(t('cmd_interrupt_no_msg'));return;}
  // If nothing is running, /interrupt <msg> just sends like a normal message
  if(!S.busy||!S.activeStreamId){
    const inp=$('msg');
    if(inp){inp.value=msg;}
    if(typeof send==='function'){await send();}
    return;
  }
  if(!S.session){showToast(t('no_active_session'));return;}
  // Queue the message first (before cancel sets busy=false and drains)
  queueSessionMessage(S.session.session_id,{text:msg,files:[...S.pendingFiles],model:S.session&&S.session.model||($('modelSelect')&&$('modelSelect').value)||'',profile:S.activeProfile||'default'});
  updateQueueBadge(S.session.session_id);
  S.pendingFiles=[];renderTray();
  // Cancel the active stream; setBusy(false) will drain the queue
  if(typeof cancelStream==='function'){
    if(await cancelStream('slash-interrupt')) showToast(t('cmd_interrupt_confirm'),2000);
    else showToast(t('cancel_failed'),null,'error');
  }
}

/**
 * /steer <message> — Inject a steering hint mid-task without interrupting.
 *
 * Calls POST /api/chat/steer which looks up the cached AIAgent for this
 * session and calls agent.steer(text). The agent's run loop appends the
 * steer text to the next tool-result message so the model sees it on its
 * next iteration — same pathway as the CLI's /steer command.
 *
 * Leaves the active stream alone when the agent isn't running, isn't cached,
 * or doesn't support steer (older hermes-agent versions). The failed steer text
 * is restored to the composer so the user can choose Queue or Interrupt
 * explicitly instead of WebUI silently cancelling the current run.
 */
async function cmdSteer(args){
  const msg=(args||'').trim();
  const hasPendingFiles=typeof S!=='undefined'&&Array.isArray(S.pendingFiles)&&S.pendingFiles.length>0;
  if(!msg&&!hasPendingFiles){showToast(t('cmd_steer_no_msg'));return;}
  // If nothing is running, /steer <msg> just sends like a normal message
  if(!S.busy||!S.activeStreamId){
    const inp=$('msg');
    if(inp){inp.value=msg;}
    if(typeof send==='function'){await send();}
    return;
  }
  if(!S.session){showToast(t('no_active_session'));return;}
  // Greptile P2 (#29): create the pending attempt entry BEFORE delivery
  // so /steer shows a pending row (deduped in _showSteerIndicator, so
  // the success path's call does not double it). _markSteerDelivered
  // only updates an existing entry — without this, slash steers never
  // appear pending.
  // Greptile P1: file-only steers must store the attachment label, not
  // an empty string — a blank entry can't match the drain event's
  // attachment note, so it stays blank and deletion skips the server.
  const _filesSnap=(typeof S!=='undefined'&&Array.isArray(S.pendingFiles))?S.pendingFiles.slice():[];
  const _steerAttempt=(typeof _showSteerIndicator==='function')?_showSteerIndicator(_steerIndicatorText(msg,_filesSnap),{freshSend:true}):null;
  await _trySteer(msg, /*explicitSteer=*/true, _steerAttempt?_steerAttempt.id:null);
}

function _steerFailureMessageKey(fallback) {
  if(fallback==='gateway_steer_queued')return 'steer_fail_no_cached_agent';
  const key = 'steer_fail_' + (fallback || 'unknown');
  return (typeof LOCALES !== 'undefined' && LOCALES.en && LOCALES.en[key])
    ? key : 'steer_fail_unknown';
}

// Strip the [OUT-OF-BAND USER MESSAGE ...] [/OUT-OF-BAND USER MESSAGE] control
// frame so the steer row shows the user-authored instruction, not the wrapper.
function _stripSteerOobWrapper(text){
  const s=String(text||'');
  const openTag='[OUT-OF-BAND USER MESSAGE';
  const closeTag='[/OUT-OF-BAND USER MESSAGE]';
  const open=s.indexOf(openTag);
  const close=s.lastIndexOf(closeTag);
  if(open>=0&&close>open){
    const bracketEnd=s.indexOf(']',open);
    if(bracketEnd>=0&&bracketEnd<close){
      const inner=s.slice(bracketEnd+1,close).replace(/^\s*\n/,'').replace(/\s*\n$/,'').trim();
      if(inner)return inner;
    }
  }
  return s.trim();
}
// Tombstones for user-deleted steers (normalized text -> delete time). A late
// _trySteer acceptance must not resurrect a steer the user just deleted — that is
// the "steer won't delete" re-add race when its POST is still in flight.
const _steerDeletedTombstones=new Map();
const _STEER_TOMBSTONE_TTL_MS=30000;
// The database (session.deleted_steers) is the single source of truth for
// deletions: it syncs across machines and survives reloads. The in-memory Map
// only covers the in-flight race (a late acceptance must not resurrect a steer
// the user just deleted) and instant filtering before the next session load.
// Seed the tombstone set from the database record (session.deleted_steers).
// Called whenever a session is loaded or switched to, so deletes persist across
// machines and survive reloads. The database is the source of truth.
function _seedSteerTombstonesFromSession(){
  try{
    const sess=(typeof S!=='undefined'&&S&&S.session)?S.session:null;
    if(!sess) return;
    const sid=sess.session_id||'';
    const ds=sess.deleted_steers;
    if(Array.isArray(ds)){
      // P1 fix (#5): scope the tombstone key by session. A delete in chat A must
      // not hide a steer with the same text in chat B.
      for(const k of ds){ const tk=sid+'|'+k; if(k) _steerDeletedTombstones.set(tk,Infinity); }
    }
    // Seed the per-session steer_id counter from the acceptance records so
    // a new steer never reuses an id whose deletion is still recorded —
    // the counter must not restart at 1 on every page load.
    if(typeof window!=='undefined' && Array.isArray(sess.steer_ids)){
      let _max=0;
      for(const r of sess.steer_ids){ const n=parseInt(String(r&&r.steer_id||'0'),10); if(Number.isFinite(n)&&n>_max) _max=n; }
      if(_max>0){
        window._steerSeqBySid=window._steerSeqBySid||{};
        window._steerSeqBySid[sid]=Math.max(window._steerSeqBySid[sid]||0,_max);
      }
    }
  }catch(_e){}
}
window._seedSteerTombstonesFromSession=_seedSteerTombstonesFromSession;
function _steerPendingList(){
  if(!Array.isArray(window._steerPending)) window._steerPending=[];
  // A drain flag is useful only while its matching pending entry exists.
  // Pruning here covers deletion, reload, and other-tab sends in one place.
  if(window._steerDrainPromoted){
    const curSid=_currentSessionId();
    const keys=new Set();
    for(const s of window._steerPending.filter(s=>s&&!s.permanent)){
      const text=String(s.text||'').trim().toLowerCase();
      keys.add((s.sessionId||'')+'|'+text);
      // Legacy entries have no sessionId, while drain events are keyed by
      // the active session. Keep that alias until the entry is promoted or deleted.
      if(!s.sessionId&&curSid) keys.add(curSid+'|'+text);
    }
    for(const key of [...window._steerDrainPromoted]){
      if(!keys.has(key)) window._steerDrainPromoted.delete(key);
    }
  }
  if(window._steerDrainPromotedIds){
    const curSid=_currentSessionId();
    const keys=new Set();
    for(const s of window._steerPending.filter(s=>s&&!s.permanent)){
      if(!s.id) continue;
      keys.add((s.sessionId||'')+'|'+s.id);
      // Keep the active-session alias for legacy pending entries.
      if(!s.sessionId&&curSid) keys.add(curSid+'|'+s.id);
    }
    for(const key of [...window._steerDrainPromotedIds]){
      if(!keys.has(key)) window._steerDrainPromotedIds.delete(key);
    }
  }
  return window._steerPending;
}
function _steerSegCount(){
  const lt=document.getElementById('liveAssistantTurn');
  const blocks=lt?lt.querySelector('.assistant-turn-blocks'):null;
  return blocks?blocks.querySelectorAll(':scope > .assistant-segment').length:0;
}
// P1 fix (#4980771701): Store the owning session and stream with each steer entry.
// This prevents steers from chat A appearing in chat B's composer after switching.
function _currentSessionId(){ return (typeof S!=='undefined'&&S&&S.session)?S.session.session_id:null; }
function _currentStreamId(){ return (typeof S!=='undefined'&&S&&S.activeStreamId)?S.activeStreamId:null; }
// Pending steer area: one row per steer (each typed separately gets its own icon),
// single-line truncated with an ellipsis. Persists until the AI responds to it.
function _renderPendingSteerArea(){
  const curSession=_currentSessionId();
  // Filter: only render steers owned by the current session.
  const pending=_steerPendingList().filter(s=>{
    if(s.permanent) return false;
    // If the steer has no owner (legacy entries), render it (backward compat).
    if(!s.sessionId) return true;
    // Render only if it matches the current session.
    if(s.sessionId!==curSession) return false;
    // Stream ownership no longer hides a steer. A Stop (or any stream churn)
    // changes S.activeStreamId, and a steer owned by the now-dead stream used to
    // be filtered out of the composer — losing it. The session check above is the
    // real cross-chat guard; an undelivered steer must persist until it is handled
    // (promoted to a stream row) or the user deletes it.
    return true;
  });
  // Relocated steer status badge (Joe): "Steer processing" while the AI is working
  // the steers, "Steer delivered" once they are handled — moved down from the
  // top-right toast onto the pending-steer area.
  // A 'processing' badge is only meaningful while steers are actually pending. If
  // the last steer was deleted it is stale — clear it so it doesn't linger over an
  // empty composer (Joe, 2026-12-21). 'delivered' is left alone: it is the
  // transient post-promotion badge, cleared by its own 2500ms timer.
  // Joe's steer bug #1 (2026-12-21): the processing badge means "the agent is
  // actively committing/working the steers right now", NOT "steers exist". A steer
  // parked in the composer while the agent is busy with the original prompt shows
  // plain with delete enabled. The badge appears, and delete locks, the moment the
  // agent starts responding to the steers (their rows are landing in the stream =
  // being committed); it clears once they are promoted into permanent stream rows.
  // The badge must only stay on while a steer is being promoted into the
  // stream (Joe, 2026-12-22) — a persisted-row match alone is not
  // "being acted on" (the backend persists steers immediately, so that
  // test would keep the badge on for every pending steer). Only a
  // drain-promoted steer still pending counts.
  const _actedOn=(s)=>{ try{
    const _text=String(s.text||'').trim().toLowerCase();
    const _k=(s.sessionId||'')+'|'+_text;
    const _cur=_currentSessionId();
    return !!(window._steerDrainPromoted && (window._steerDrainPromoted.has(_k)||(_cur&&window._steerDrainPromoted.has(_cur+'|'+_text))));
  }catch(_e){ return false; } };
  const _beingActedOn=pending.some(_actedOn);
  if(_beingActedOn){
    // Greptile P2: a new "processing" status must cancel the old
    // promotion clear timer — otherwise it fires mid-status and hides
    // a steer still pending.
    if(window._steerBadgeClearTimer){ clearTimeout(window._steerBadgeClearTimer); window._steerBadgeClearTimer=null; }
    window._steerBadgeState='processing';
  }
  else if(window._steerBadgeState==='processing'){ window._steerBadgeState=null; }
  if(!pending.length && window._steerBadgeState==='processing'){ window._steerBadgeState=null; }
  const badgeState=window._steerBadgeState||null;
  let area=document.getElementById('steerPendingArea');
  if(!pending.length&&!badgeState){ if(area) area.remove(); return; }
  // Pending steers live in the COMPOSER (bottom prompt box), not the scrolling
  // transcript — they read as a pending prompt attached to the input. They only
  // move into the stream (permanent box) once the AI responds to them.
  const box=document.getElementById('composerBox'); if(!box) return;
  if(!area){ area=document.createElement('div'); area.id='steerPendingArea'; area.className='steer-pending-area'; box.insertBefore(area, box.firstChild); }
  area.innerHTML='';
  if(badgeState){
    const badge=document.createElement('div');
    badge.className='steer-status-badge steer-status-'+badgeState;
    badge.textContent=badgeState==='processing'?'Steer processing':'Steer delivered';
    area.appendChild(badge);
  }
  pending.forEach(s=>{
    const row=document.createElement('div'); row.className='steer-pending-row'; row.dataset.steerId=s.id;
    const icon=document.createElement('span'); icon.className='steer-badge'; icon.textContent='Steer';
    const body=document.createElement('span'); body.className='steer-body'; body.textContent=s.text;
    const del=document.createElement('button');
    del.type='button'; del.className='steer-delete-btn';
    del.textContent='\u00d7';
    if(badgeState==='processing'){
      // Joe's steer bug #1: once the agent is processing a steer it is too late to
      // delete it, so the delete control is locked while the processing badge is up.
      del.disabled=true;
      del.title='Being processed — cannot delete';
      del.setAttribute('aria-label','Being processed, cannot delete');
      del.className='steer-delete-btn steer-delete-locked';
    }else{
      del.title='Remove this steer'; del.setAttribute('aria-label','Remove this steer');
      del.addEventListener('click',()=>{ _removePendingSteerById(s.id, s.sessionId); });
    }
    row.appendChild(del); row.appendChild(icon); row.appendChild(body); area.appendChild(row);
  });
}

// Watch for new assistant response segments appearing in the live turn. When the
// AI starts producing a segment after a steer was delivered, that steer is being
// responded to — promote it (individually) from the pending area to its permanent
// box. renderMessages isn't called when streaming segments appear, so observe the
// DOM directly. Guarded on .assistant-segment additions so steer-box re-renders
// don't retrigger it in a loop.
function _setupSteerResponseWatch(){
  if(typeof window==='undefined'||window._steerWatchSetup) return;
  window._steerWatchSetup=true;
  const mo=new MutationObserver(muts=>{
    if(!(window._steerPending||[]).length) return;
    let segAdded=false;
    for(const m of muts){
      for(const n of m.addedNodes){
        if(n.nodeType===1&&(n.classList.contains('assistant-segment')||n.querySelector('.assistant-segment'))){segAdded=true;break;}
      }
      if(segAdded) break;
    }
    if(segAdded&&typeof _reappendSteerIndicator==='function') _reappendSteerIndicator();
  });
  mo.observe(document.body,{childList:true,subtree:true});
}
function _purgeSteerTombstones(){
  const now=Date.now();
  for(const [key,when] of _steerDeletedTombstones){
    // Infinity marks a database-backed deletion; only the short-lived
    // in-flight race cache expires.
    if(when!==Infinity&&now-when>_STEER_TOMBSTONE_TTL_MS) _steerDeletedTombstones.delete(key);
  }
}
function _steerIsDeleted(sessionId,text,steerId){
  if(typeof _purgeSteerTombstones==='function') _purgeSteerTombstones();
  if(steerId)return _steerDeletedTombstones.has((sessionId||'')+'|'+sessionId+':'+steerId);
  const cleaned=_stripSteerOobWrapper(text);
  const key=String(cleaned||'').trim().toLowerCase().replace(/\s+/g,' ').slice(0,500);
  return _steerDeletedTombstones.has((sessionId||'')+'|'+key);
}
function _showSteerIndicator(text,opts){
  if(typeof _purgeSteerTombstones==='function') _purgeSteerTombstones();
  const cleaned=_stripSteerOobWrapper(text);
  const key=String(cleaned||'').trim().toLowerCase();
  // P1 fix (#5): scope the tombstone key by session so a delete in one chat does
  // not suppress re-send of the same text in another chat.
  const sid=(opts&&opts.sessionId)||((typeof S!=='undefined'&&S&&S.session&&S.session.session_id)||'');
  const freshSend=!!(opts&&opts.freshSend);
  const steerId=opts&&opts.steerId?String(opts.steerId):null;
  const tombKey=sid+'|'+key;
  const idTombKey=steerId?sid+'|'+sid+':'+steerId:null;
  // Deterministic delete. An acceptance must never resurrect a deleted steer;
  // a fresh send of the same text clears the tombstone so re-send still works.
  if(opts&&opts.fromAcceptance){
    // An identified acceptance is governed by its own ID tombstone; the
    // legacy text tombstone must not suppress a different same-text attempt.
    if(steerId?_steerDeletedTombstones.has(idTombKey):_steerDeletedTombstones.has(tombKey)) return;
  }else{
    _steerDeletedTombstones.delete(tombKey);
    if(idTombKey) _steerDeletedTombstones.delete(idTombKey);
  }
  // Fresh sends are independent attempts, even when their prompt text matches.
  // Acceptance notifications instead resolve the existing attempt by ID (or
  // by the legacy text key for older events).
  const existing=!freshSend?_steerPendingList().find(s=>{
    if(s.permanent||s.sessionId!==sid)return false;
    if(steerId)return s.id===steerId;
    return String(s.text||'').trim().toLowerCase()===key;
  }):null;
  if(existing){
    if(opts&&opts.leftover){
      // A terminal leftover is still pending input, even if an older drain flag
      // or optimistic row exists. Never let that stale flag promote it.
      existing.leftover=true;
      existing.permanent=false;
      const _k=(existing.sessionId||'')+'|'+String(existing.text||'').trim().toLowerCase();
      if(window._steerDrainPromoted) window._steerDrainPromoted.delete(_k);
      if(typeof _renderPendingSteerArea==='function') _renderPendingSteerArea();
    }
    return existing;
  }
  // Fresh sends need an attempt identity unique across tabs and machines.
  // Legacy numeric IDs remain supported for old acceptance/restore events.
  let _steerSeq=steerId||Date.now();
  if(!steerId&&freshSend){
    if(typeof crypto!=='undefined'&&typeof crypto.randomUUID==='function'){
      _steerSeq=crypto.randomUUID();
    }else{
      _steerSeq=`${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
    }
  }else if(!steerId&&typeof window!=='undefined'){
    window._steerSeqBySid=window._steerSeqBySid||{};
    _steerSeq=(window._steerSeqBySid[sid]||0)+1;
    window._steerSeqBySid[sid]=_steerSeq;
  }
  if(steerId&&/^\d+$/.test(steerId)){
    _steerSeq=Number(steerId);
    if(typeof window!=='undefined'){
      window._steerSeqBySid=window._steerSeqBySid||{};
      window._steerSeqBySid[sid]=Math.max(window._steerSeqBySid[sid]||0,_steerSeq);
    }
  }
  const entry={
    id:String(_steerSeq),
    text:cleaned,
    segsAtDelivery:_steerSegCount(),
    permanent:false,
    sessionId:(opts&&opts.sessionId)||_currentSessionId(),
    streamId:(opts&&opts.streamId)||_currentStreamId(),
    leftover:!!(opts&&opts.leftover),
  };
  _steerPendingList().push(entry);
  if(typeof _setupSteerResponseWatch==='function') _setupSteerResponseWatch();
  _renderPendingSteerArea();
  return entry;
}
// Deterministic acceptance: mark the pending steer delivered WITHOUT re-adding it.
// The steer was added optimistically on send; acceptance only records delivery.
// If the user deleted it while the POST was in flight, there is nothing to mark
// and nothing is re-added — it stays gone. This is what makes delete deterministic.
function _markSteerDelivered(text, sessionId, steerId){
  const cleaned=_stripSteerOobWrapper(text);
  const key=String(cleaned||'').trim().toLowerCase();
  // Prefer the composite attempt identity. Text is only a legacy fallback;
  // it must not mark a different same-text attempt delivered.
  const entry=_steerPendingList().find(s=>!s.permanent&&(!sessionId||s.sessionId===sessionId)&&(
    steerId?String(s.id)===String(steerId):String(s.text||'').trim().toLowerCase()===key
  ));
  if(entry){entry.delivered=true;}
}
// Pull a delivered steer's row out of the rendered stream (S.messages) so deleting
// it removes it from the transcript too, not just the composer. Steer rows are
// persisted as role=user with display_kind='steer' (or the OOB marker intact).
function _removeSteerFromStreamMessages(key, steerId){
  if(typeof S==='undefined'||!Array.isArray(S.messages)) return;
  const rawText=(m)=>Array.isArray(m.content)?m.content.map(p=>typeof p==='string'?p:(p&&p.text)||'').join(''):String(m.content||'');
  const normText=(m)=>_stripSteerOobWrapper(String(rawText(m)).replace(/^\[Workspace::v1:[^\]]*\]\s*/,'')).trim().toLowerCase();
  const isSteer=(m)=>m.display_kind==='steer'||rawText(m).includes('[OUT-OF-BAND USER MESSAGE');
  const idKey=steerId?String(steerId):null;
  const hasIdentifiedSteer=S.messages.some(m=>m&&m.role==='user'&&isSteer(m)&&m.steer_id);
  let fallbackRemoved=false;
  const before=S.messages.length;
  S.messages=S.messages.filter(m=>{
    if(!m||m.role!=='user'||!isSteer(m)) return true;
    if(idKey&&hasIdentifiedSteer)return String(m.steer_id||'')!==idKey;
    if(idKey){
      // Legacy rows may lack IDs. Remove at most one matching row rather than
      // deleting every same-text steer when the identity is ambiguous.
      if(normText(m)!==key||fallbackRemoved)return true;
      fallbackRemoved=true;
      return false;
    }
    return normText(m)!==key;
  });
  if(S.messages.length!==before&&typeof renderMessages==='function'){ try{ renderMessages(); }catch(_e){} }
}
// Deterministic delete filter: drop any steer row the user deleted, so a steer
// deleted mid-turn never reappears when the done event or a session reload
// repopulates S.messages from the backend. Keyed by normalized steer text.
window._applySteerDeleteFilter=function(){
  if(typeof S==='undefined'||!Array.isArray(S.messages)) return false;
  if(typeof _purgeSteerTombstones==='function') _purgeSteerTombstones();
  if(!_steerDeletedTombstones||!_steerDeletedTombstones.size) return false;
  // P1 fix (#5): only this session's tombstones apply to the current transcript.
  const curSid=(S.session&&S.session.session_id)||'';
  const rawText=(m)=>Array.isArray(m.content)?m.content.map(p=>typeof p==='string'?p:(p&&p.text)||'').join(''):String(m.content||'');
  const normText=(m)=>_stripSteerOobWrapper(String(rawText(m)).replace(/^\[Workspace::v1:[^\]]*\]\s*/,'')).trim().toLowerCase();
  const before=S.messages.length;
  S.messages=S.messages.filter(m=>{
    if(!m||m.role!=='user') return true;
    const isSteer=m.display_kind==='steer'||rawText(m).includes('[OUT-OF-BAND USER MESSAGE');
    if(!isSteer) return true;
    // Dual primary key first: sid|sid:steer_id — a bare id must never
    // match across sessions. Identified rows use only their ID tombstone;
    // normalized text is a fallback for legacy rows without an ID.
    if(m.steer_id)return !_steerDeletedTombstones.has(curSid+'|'+curSid+':'+m.steer_id);
    return !_steerDeletedTombstones.has(curSid+'|'+normText(m));
  });
  return S.messages.length!==before;
};
// Catch-all: filter deleted steers out of S.messages before EVERY render, so a
// steer deleted mid-turn stays gone no matter which path repopulated the
// transcript (done event, loadSession, SSE catch-up). Filters in place; a no-op
// when nothing has been deleted.
(function _wrapRenderMessagesSteerDeleteFilter(){
  if(typeof window==='undefined') return;
  const _hook=function(){
    const _base=window.renderMessages;
    if(typeof _base!=='function'||_base._steerDeleteFiltered) return;
    window.renderMessages=function(...args){
      if(window._applySteerDeleteFilter) window._applySteerDeleteFilter();
      return _base.apply(this,args);
    };
    window.renderMessages._steerDeleteFiltered=true;
  };
  _hook();
  if(typeof window.renderMessages!=='function'){
    document.addEventListener('DOMContentLoaded',_hook,{once:true});
  }
})();
// P1 fix (#4982749957, #4982753159): Remove the optimistic steer entry when
// _trySteer fails. Without this, a rejected steer stays marked as pending
// even though the instruction was not delivered.
function _removeSteerIndicator(text, sid, steerId){
  const cleaned=_stripSteerOobWrapper(text);
  const key=String(cleaned||'').trim().toLowerCase();
  const list=_steerPendingList();
  // Greptile P2: scope to the owning session — a file-only label
  // ('Attached files: notes.txt') is identical across chats, so a
  // failure in chat B must not remove chat A's pending steer.
  // Prefer the captured attempt ID; normalized text is only the legacy fallback.
  const _curSid=sid||((typeof S!=='undefined'&&S.session)?S.session.session_id:null);
  const idx=list.findIndex(s=>!s.permanent
    &&(!_curSid||!s.sessionId||s.sessionId===_curSid)
    &&(steerId?String(s.id)===String(steerId):String(s.text||'').trim().toLowerCase()===key));
  if(idx>=0){
    list.splice(idx,1);
    _renderPendingSteerArea();
  }
}
// Delete button on a pending steer row: remove it from the single pending list
// by its stable id, then re-render. The deletion is persisted in the database
// (session sidecar) via /api/session/delete-steer so it syncs across machines
// and the settlement merge does not re-append the steer. The in-memory tombstone
// is an instant local hide; the database record is the source of truth.
function _removePendingSteerById(id, sessionId){
  const list=_steerPendingList();
  // Composite key: sessionId + steerId — IDs restart per session, so
  // id alone could select another session's steer.
  const idx=list.findIndex(s=>s.id===id&&(!sessionId||s.sessionId===sessionId));
  if(idx>=0){
    const s=list[idx];
    list.splice(idx,1);
    const key=String(s.text||'').trim().toLowerCase().replace(/\s+/g,' ').slice(0,500);
    // P1 fix (#5): scope the tombstone by the steer's owning session.
    const sid=s.sessionId||((typeof S!=='undefined'&&S.session)?S.session.session_id:null);
    const tombKey=(sid||'')+'|'+key;
    const idTombKey=s.id&&sid?sid+'|'+sid+':'+s.id:null;
    if(key){
      _steerDeletedTombstones.set(tombKey,Date.now());
      if(idTombKey)_steerDeletedTombstones.set(idTombKey,Date.now());
      _removeSteerFromStreamMessages(key,s.id);
      // Persist the deletion in the database. Fire-and-forget: the local hide
      // is immediate; the server record ensures the merge won't re-append it
      // and that the delete survives a reload on any machine.
      // P1 fix (#9): use the global api() helper, which resolves the path against
      // document.baseURI, so the POST reaches the handler under a subpath mount
      // (the raw root-absolute fetch('/api/...') missed it there).
      if(sid&&typeof api==='function'){
        api('/api/session/delete-steer',{
          method:'POST',
          retries:0,
          body:JSON.stringify({session_id:sid,text:s.text,steer_id:s.id})
        }).then(data=>{
          if(data&&Array.isArray(data.deleted_steers)){
            // Merge the server's deleted_steers into the local tombstone set so
            // the filter stays in sync even if the server added other entries.
            data.deleted_steers.forEach(k=>{
              const tk=(sid||'')+'|'+k;
              if(k) _steerDeletedTombstones.set(tk,Infinity);
            });
            // Re-apply the filter in case the server removed rows the local
            // window still shows (e.g. duplicates the merge hadn't collapsed yet).
            if(window._applySteerDeleteFilter) window._applySteerDeleteFilter();
          }
        }).catch(()=>{});
      }
    }
    _renderPendingSteerArea();
    // Greptile P2: deleting the last pending steer must recompute the
    // badge — a stale "Steer processing" over an empty list is wrong.
    // _renderPendingSteerArea already recomputes badgeState from the
    // remaining entries; cancel any pending clear timer so an old
    // promotion timer cannot hide a newer status either.
    if(window._steerBadgeClearTimer){ clearTimeout(window._steerBadgeClearTimer); window._steerBadgeClearTimer=null; }
    // Greptile P2: 'delivered' must clear too — a delete while it shows
    // otherwise leaves it visible indefinitely over an empty composer.
    if((window._steerBadgeState==='processing'||window._steerBadgeState==='delivered') && !_steerPendingList().some(s=>!s.permanent)){
      window._steerBadgeState=null; _renderPendingSteerArea();
    }
    // The x button was just removed from the DOM, so focus is lost and the
    // composer's :focus-within outline disappears. Refocus the input to keep it.
    const inp=document.getElementById('msg'); if(inp) inp.focus();
  }
}
// A steer is "rendered" once it exists as a user row in the live message list.
// The backend persists every steer (role=user, display_kind=steer), but the
// frontend only renders a truncated window of the session (last ~48 of N), so a
// steer delivered earlier can be persisted yet absent from S.messages. Matching
// on the stripped text head lets us confirm the steer actually reached the view.
function _steerIsRendered(s, steerId){
  if(typeof S==='undefined'||!Array.isArray(S.messages)) return false;
  const target=String(s.text||'').trim();
  if(!target&&!steerId) return false;
  const head=target.slice(0,60);
  return S.messages.some(m=>{
    if(m.role!=='user') return false;
    // P1 fix (#4982258329): Read text parts as well as string content.
    // Persisted Steers can contain a list of text parts, so String(m.content)
    // becomes "[object Object]". Extract text from parts before matching.
    let c='';
    if(Array.isArray(m.content)){
      // Content is a list of text parts — extract and join
      c=m.content.map(p=>typeof p==='string'?p:(p&&p.text)||'').join('').trim();
    }else{
      c=String(m.content||'').trim();
    }
    if(!c) return false;
    if(steerId&&m.steer_id)return String(m.steer_id)===String(steerId)
      && (m.display_kind==='steer'||c.includes('[OUT-OF-BAND USER MESSAGE'));
    // A legacy row without a stamp can still be matched by text; a row with a
    // different stamp must never satisfy this attempt through text.
    return c.includes(head)||head.includes(c.slice(0,60));
  });
}
function _steerSavedSteerRowMatches(s){
  if(typeof S==='undefined'||!Array.isArray(S.messages)) return false;
  const target=String(s.text||'').trim();
  const head=target.slice(0,60);
  if(!head&&!s.id) return false;
  const raw=(m)=>Array.isArray(m.content)?m.content.map(p=>typeof p==='string'?p:(p&&p.text)||'').join(''):String(m.content||'');
  return S.messages.some(m=>{
    if(!m||m.role!=='user') return false;
    const text=raw(m);
    if(m.display_kind!=='steer'&&!text.includes('[OUT-OF-BAND USER MESSAGE')) return false;
    if(s.id&&m.steer_id)return String(m.steer_id)===String(s.id);
    if(!head)return false;
    let c=text.replace(/^\[Workspace::v1:[^\]]*\]\s*/,'').trim();
    if(typeof _stripSteerOobWrapper==='function') c=String(_stripSteerOobWrapper(c)||'');
    return c.includes(head)||head.includes(c.slice(0,60));
  });
}
// Drain promotion is DOM-only (the inline box lands in the live turn and
// persists at settle) — S.messages may not carry the row yet, so a
// drain-flagged steer whose inline box is in the DOM IS in the stream
// and must leave the pending box even when _steerIsRendered() is false.
function _steerInlineBoxPresent(s){
  try{
    const lt=document.getElementById('liveAssistantTurn');
    const blocks=lt?lt.querySelector('.assistant-turn-blocks'):null;
    if(!blocks) return false;
    const _normalized=String(s.text||'').slice(0,60).toLowerCase().replace(/[^a-z0-9]/g,'').slice(0,30);
    const key=((typeof S!=='undefined'&&S.activeStreamId)||'')+'|'+(s.id?'id:'+String(s.id).replace(/[^a-z0-9]/gi,''):_normalized);
    return !!key && !!blocks.querySelector('[data-steer-inline="'+key+'"]');
  }catch(_e){ return false; }
}
// Runs on every renderMessages rebuild. A steer leaves the pending composer area
// only once it is confirmed present in the rendered message list. Promoting a
// steer that hasn't reached S.messages (e.g. it falls outside the truncated render
// window) yanks it out of the composer with no stream row to land in, so it just
// vanishes. Keeping it in the prompt box until it is rendered guarantees a steer
// either stays in the prompt box or appears in the stream permanently — it never
// disappears.
//
// Steers are delivered to guide the CURRENT in-flight turn, so promotion must NOT
// wait for the turn to go idle. Gating on !S.busy (added in c7304b997) left every
// steer sent mid-reply stuck in the composer for the whole turn — defeating the
// entire point of a steer. _steerIsRendered() is the real safety guard: it only
// promotes once the steer's row is actually in S.messages, so a steer can never be
// yanked out of the composer without a stream row to land in.
function _reappendSteerIndicator(options={}){
  const _settledSavedRow=!!(options&&options.settled);
  const pending=_steerPendingList();
  const curSession=_currentSessionId();
  const _drainKeys=(s)=>{
    const text=String(s.text||'').trim().toLowerCase();
    const keys=[(s.sessionId||'')+'|'+text];
    // Only legacy entries without an owner need the active-session alias.
    if(!s.sessionId&&curSession)keys.push(curSession+'|'+text);
    return keys;
  };
  const _drainIdKeys=(s)=>{
    if(!s.id)return [];
    const keys=[(s.sessionId||'')+'|'+s.id];
    if(!s.sessionId&&curSession)keys.push(curSession+'|'+s.id);
    return keys;
  };
  const _drainPromoted=(s)=>{
    if(s.id&&window._steerDrainPromotedIds){
      return _drainIdKeys(s).some(k=>window._steerDrainPromotedIds.has(k));
    }
    const flags=window._steerDrainPromoted;
    return !!flags&&_drainKeys(s).some(k=>flags.has(k));
  };
  // A leftover is pending input, not a committed stream row. Remove any stale
  // drain flag before the processing/promotion logic looks at it.
  if(window._steerDrainPromoted){
    for(const s of pending){
      if(s&&s.leftover){
        for(const k of _drainKeys(s)) window._steerDrainPromoted.delete(k);
        if(window._steerDrainPromotedIds)for(const k of _drainIdKeys(s)) window._steerDrainPromotedIds.delete(k);
      }
    }
  }
  const segs=_steerSegCount();
  let promoted=false;
  // Greptile P2: track work-start separately from promotion — set
  // 'processing' BEFORE marking entries permanent, so the pending
  // render sees the processing state and the delete lock; promotion
  // then flips it to 'delivered'.
  if(pending.some(s=>!s.permanent&&(!s.sessionId||s.sessionId===curSession)&&_drainPromoted(s))){
    window._steerBadgeState='processing';
    if(window._steerBadgeClearTimer){ clearTimeout(window._steerBadgeClearTimer); window._steerBadgeClearTimer=null; }
    // Render the processing state (with the delete lock) BEFORE
    // marking entries permanent — otherwise the badge skips straight
    // to 'delivered' and the lock never appears on this path.
    if(typeof _renderPendingSteerArea==='function') _renderPendingSteerArea();
  }
  pending.forEach(s=>{
    if(s.sessionId&&s.sessionId!==curSession) return;
    if(s.leftover) return;
    // Joe (2026-12-22): pending removal must wait for DRAIN promotion, not
    // just a persisted-row match. The backend persists steers immediately,
    // so _steerIsRendered() matches while the steer is still pending — its
    // stream row is hidden by the isPending guard until the drain promotes
    // it, so promoting on match alone yanks it out of the pending box with
    // nothing visible (s2/s3 vanished). Only a steer the drain handler
    // flagged (window._steerDrainPromoted) may leave the pending box.
    const _rendered=_steerIsRendered(s,s.id);
    const _savedAtSettlement=_settledSavedRow&&typeof _steerSavedSteerRowMatches==='function'&&_steerSavedSteerRowMatches(s);
    // `done` plus a persisted row is proof of delivery even when a Gateway
    // consumed the steer without emitting steer_delivered. Explicit leftovers
    // were skipped above and remain editable pending input.
    if(!s.permanent && (_drainPromoted(s)||_savedAtSettlement) && (_rendered||_steerInlineBoxPresent(s))){
      s.permanent=true; s.permSegs=segs; promoted=true;
      if(window._steerDrainPromoted){ for(const k of _drainKeys(s)) window._steerDrainPromoted.delete(k); }
      if(window._steerDrainPromotedIds){ for(const k of _drainIdKeys(s)) window._steerDrainPromotedIds.delete(k); }
    }
  });
  // Drop promoted entries from the pending list — permanent entries pile
  // up across turns/sessions otherwise, and _setupSteerResponseWatch
  // would keep firing _reappendSteerIndicator on every segment.
  if(promoted){
    window._steerPending=pending.filter(s=>!s.permanent);
    if(typeof _renderPendingSteerArea==='function') _renderPendingSteerArea();
  }
  if(promoted){
    // The relocated badge replaces "Steer processing" with "Steer delivered" once
    // the steer is promoted into the stream. Transient (like the old toast): clear
    // it after a short beat so it doesn't linger over the composer.
    window._steerBadgeState='delivered';
    if(window._steerBadgeClearTimer) clearTimeout(window._steerBadgeClearTimer);
    window._steerBadgeClearTimer=setTimeout(()=>{
      // Only clear if the badge is STILL 'delivered'. A steer accepted during
      // the 2500ms beat has set 'processing'; nulling unconditionally would
      // wipe the badge of the steer actively being worked on (race).
      if(window._steerBadgeState==='delivered') window._steerBadgeState=null;
      if(typeof _renderPendingSteerArea==='function') _renderPendingSteerArea();
    },2500);
  }
  _renderPendingSteerArea();
  // Mid-stream (busy/active stream): do NOT rebuild the transcript. The
  // drain handler already inserted the inline box (DOM-only) — that IS the
  // visible promotion. A renderMessages wipe destroys the live turn and the
  // browser clamps scrollTop to top (teardown-to-top), then the re-pin
  // glides back down — the bounce Joe reported (jumps back to the previous
  // prompt, then scrolls down again). The pending-area render above is
  // targeted (composer only) and suffices. Only rebuild when settled.
  const _streaming=(typeof S!=='undefined'&&S&&(S.busy||S.activeStreamId));
  if(promoted && !window._steerPromoRerenderPending && !_streaming){
    window._steerPromoRerenderPending=true;
    requestAnimationFrame(()=>{
      window._steerPromoRerenderPending=false;
      // preserveScroll: the promo rebuild lands mid-stream. Without it the
      // snapshot is only captured when the reader happens to be pinned or
      // manually unpinned, so the rebuild snaps to the bottom and the reader
      // sees a brief up/down vibration as the transcript re-grows (Joe, 2026-12-21).
      if(typeof renderMessages==='function'){ try{ renderMessages({preserveScroll:true}); }catch(_e){} }
      // Re-append buffered "Processing Steer N" lines after the rebuild wiped
      // the live turn (they belong after the final form, not in assistantText).
      requestAnimationFrame(()=>{ if(typeof window.__reappendProcessingSteerLines==='function') window.__reappendProcessingSteerLines(); if(typeof window._renderProcessingLog==='function') window._renderProcessingLog(); });
    });
  }
}

function _steerDismissRecovery(sid) {
  if (typeof _steerOwnerIsCurrent === 'function' && !_steerOwnerIsCurrent(sid)) return;
  const inner = typeof document !== 'undefined' ? document.getElementById('msgInner') : null;
  const old = inner && inner.querySelector('.steer-recovery');
  if (old) old.remove();
}

function _showSteerRecovery(msg, explicitSteer, fallback, owner) {
  const inner = document.getElementById('msgInner');
  if (!inner) return;
  if(!owner || typeof _scrollContentOwnerIsCurrent!=='function' || !_scrollContentOwnerIsCurrent(owner)) return;
  const old = inner.querySelector('.steer-recovery');
  if (old) old.remove();
  const el = document.createElement('div');
  el.className = 'steer-recovery';
  const label = document.createElement('span');
  label.className = 'steer-recovery-label';
  label.textContent = t(_steerFailureMessageKey(fallback));
  el.appendChild(label);
  const retryBtn = document.createElement('button');
  retryBtn.className = 'steer-recovery-retry';
  retryBtn.textContent = t(_steerFallbackIsDeadRun(fallback)?'clarify_send':'steer_recovery_retry');
  retryBtn.addEventListener('click', () => {
    el.remove();
    if(_steerFallbackIsDeadRun(fallback)&&typeof send==='function'){
      if(explicitSteer){
        const inp=$('msg');
        if(inp){
          inp.value=String(msg||'').trim();
          if(typeof autoResize==='function')autoResize();
        }
      }
      void send({literalSlash:true}).catch(console.error);
    }else{
      void _trySteer(msg, explicitSteer).catch(console.error);
    }
  });
  el.appendChild(retryBtn);
  const dismissBtn = document.createElement('button');
  dismissBtn.className = 'steer-recovery-dismiss';
  dismissBtn.textContent = t('steer_recovery_dismiss');
  dismissBtn.addEventListener('click', () => el.remove());
  el.appendChild(dismissBtn);
  // Append through the Glide content API. It validates the captured owner and
  // target immediately before writing, then delegates tail movement to Glide.
  if(typeof appendScrollContent==='function'){
    appendScrollContent(inner,el,{follow:true,owner});
  }
}

/**
 * Shared implementation for /steer and the default_message_mode='steer' path.
 *
 * Tries the real steer endpoint first. On any non-accept response (no cached
 * agent, agent lacks steer, stream dead, etc.) it restores the draft and keeps
 * the active stream running. Steer belongs to the active run; a failed Steer
 * must not be silently upgraded into Queue, Interrupt, or Stop-and-send.
 *
 * @param {string} msg - The steer text.
 * @param {boolean} explicitSteer - True if the user explicitly invoked /steer
 *   (vs the busy-mode auto-fallback). Affects draft restore prefix only;
 *   toast wording is determined by the failure reason code.
 * @returns {Promise<boolean>} true when the steer was delivered, false when the
 *   draft was restored and the active stream was left untouched.
 */
function _steerUploadedAttachmentPaths(uploaded){
  if(!Array.isArray(uploaded))return[];
  return uploaded.map(u=>{
    if(!u)return'';
    if(typeof u==='string')return u;
    return u.path||u.name||u.filename||'';
  }).map(v=>String(v||'').trim()).filter(Boolean);
}

function _steerOwnerIsCurrent(ownerSid){
  return !!(ownerSid&&typeof S!=='undefined'&&S.session&&S.session.session_id===ownerSid);
}

function _steerFallbackIsDeadRun(fallback){
  return fallback==='stream_dead';
}

function _steerOwnerStreamIsCurrent(ownerSid, ownerStreamId){
  if(!_steerOwnerIsCurrent(ownerSid)||typeof S==='undefined'||!ownerStreamId)return false;
  const activeIds=[S.activeStreamId,S.session&&S.session.active_stream_id].filter(Boolean).map(String);
  return activeIds.length>0&&activeIds.every(id=>id===String(ownerStreamId));
}

function _steerClearCurrentOwnerDeadRun(ownerSid, ownerStreamId){
  if(!_steerOwnerStreamIsCurrent(ownerSid,ownerStreamId))return false;
  let changed=false;
  if(S.busy){S.busy=false;changed=true;}
  if(S.activeStreamId){S.activeStreamId=null;changed=true;}
  if(S.session&&S.session.active_stream_id){S.session.active_stream_id=null;changed=true;}
  if(typeof INFLIGHT!=='undefined'&&INFLIGHT&&INFLIGHT[ownerSid]){
    delete INFLIGHT[ownerSid];
    changed=true;
  }
  if(changed&&typeof clearInflightState==='function')clearInflightState(ownerSid);
  if(changed){
    // Finish the stale-busy cleanup idiom the rest of the app uses so a recovered
    // dead run leaves no lingering status line, elapsed timer, or streaming badge
    // (#5744 UX-gate). Deliberately does NOT call setBusy(false): its queue-drain
    // would clobber the draft text this recovery path restores.
    if(typeof setStatus==='function')setStatus('');
    if(typeof setComposerStatus==='function')setComposerStatus('');
    if(typeof _clearActivityElapsedTimer==='function')_clearActivityElapsedTimer();
    if(typeof clearOptimisticSessionStreaming==='function')clearOptimisticSessionStreaming(ownerSid);
  }
  if(changed&&typeof updateSendBtn==='function')updateSendBtn();
  return changed;
}

function _steerSetComposerStatusForOwner(ownerSid,text){
  if(_steerOwnerIsCurrent(ownerSid)&&typeof setComposerStatus==='function')setComposerStatus(text);
}

function _steerRestoreText(originalMsg, explicitSteer){
  return explicitSteer?`/steer ${originalMsg}`:originalMsg;
}

function _steerIndicatorText(originalMsg, filesSnapshot){
  const text=String(originalMsg||'').trim();
  if(text)return text;
  const names=(Array.isArray(filesSnapshot)?filesSnapshot:[])
    .map(f=>f&&(f.name||f.filename||f.path||''))
    .map(v=>String(v||'').trim())
    .filter(Boolean);
  return names.length?`Attached files: ${names.join(', ')}`:'Attached files';
}

async function _steerPersistDraftForOwner(ownerSid, originalMsg, explicitSteer, filesSnapshot){
  if(!ownerSid||typeof _saveComposerDraftNow!=='function') return false;
  const persistedText = _steerRestoreText(originalMsg,explicitSteer);
  const persistedFiles = Array.isArray(filesSnapshot) ? [...filesSnapshot] : [];
  try{
    const result = _saveComposerDraftNow(ownerSid,persistedText,persistedFiles);
    if(result&&typeof result.catch==='function'){
      return result.catch((error)=>_handleComposerDraftPostFailure(error,ownerSid,persistedText,persistedFiles));
    }
    return result;
  }catch(error){
    _handleComposerDraftPostFailure(error,ownerSid,persistedText,persistedFiles);
    return false;
  }
}

// #5459 gate: cache successful steer uploads by owner session so a failed-steer
// RETRY reuses the uploaded paths instead of re-uploading the same File objects.
// Keyed by ownerSid; invalidated when the staged file set changes or on accepted
// steer (see _steerUploadCacheMatches / clearing below).
let _steerUploadCache = null; // { sid, sig, paths }
// Gateway steers whose outcome is unknown, by owner session, so a later
// pending_steer_leftover carrying this submission can mark them delivered.
// owned = the exact draft {text, files} this steer restored for its owner.
// Several may be outstanding per session: each keeps its own record.
const _steerUncertainBySid = new Map(); // sid -> Set<{ text, delivered, settled, ended, owned, rev }>
// Steers the Gateway accepted for the owner's current run. A leftover joins
// pending submissions with "\n", so these claim their lines before an uncertain
// steer may match (an accepted steer's lines are not proof for another one).
const _steerAcceptedBySid = new Map(); // sid -> [text]
// Owned drafts whose compare-and-clear is still in flight; never restore them.
const _steerRetiringBySid = new Map(); // sid -> { text, files }

function _steerOwnedPayloadMatches(owned, text, files){
  if(!owned)return false;
  if(typeof _composerDraftPayloadSignature!=='function')return false;
  return _composerDraftPayloadSignature(text,files)===_composerDraftPayloadSignature(owned.text,owned.files);
}

// True only for the exact retiring payload (text AND files): a newer draft with
// the same text but other attachments is not owned by the retiring steer.
// A draft saved after retirement began (revision bump) is newer, never retiring.
function _steerDraftIsRetiring(sid, text, files){
  const owned=_steerRetiringBySid.get(sid);
  return !!owned&&owned.rev===_steerDraftRevision(sid)&&_steerOwnedPayloadMatches(owned,text,files);
}

function _steerUncertainDrop(sid, entry){
  const set=_steerUncertainBySid.get(sid);
  if(!set||!set.delete(entry))return false;
  if(!set.size)_steerUncertainBySid.delete(sid);
  return true;
}

function _steerLines(text){
  return String(text||'').trim().split('\n').map(x=>x.trim());
}

// The Agent joins its unconsumed steers with "\n", so a leftover is a sequence
// of whole submitted bodies (each at most once) plus text this tab never sent.
// Text was delivered only if explaining the leftover with it leaves strictly
// fewer unexplained lines than every explanation without it. Every other
// submission takes part (no recency cut-off): an omitted body could be the
// real explanation. Iterative forward DP over reachable (line, used-bodies)
// states, so line count never touches the call stack. Past the body/state
// budget nothing is proven: recovery is kept.
const _STEER_MATCH_MAX_RELEVANT_BODIES = 24;
const _STEER_MATCH_MAX_STATES = 200000;
function _steerFewestUnexplained(lines, bodies){
  const n=lines.length;
  const starts=bodies.map(b=>{
    const at=new Set();
    for(let pos=0;pos+b.length<=n;pos++){
      let ok=true;
      for(let k=0;k<b.length;k++)if(lines[pos+k]!==b[k]){ok=false;break;}
      if(ok)at.add(pos);
    }
    return at;
  });
  // dp[pos]: Map(mask -> fewest unexplained lines before pos).
  const dp=new Array(n+1);
  dp[0]=new Map([[0,0]]);
  let states=0;
  for(let pos=0;pos<n;pos++){
    const cur=dp[pos];
    if(!cur)continue;
    dp[pos]=null;
    for(const [mask,cost] of cur){
      if(++states>_STEER_MATCH_MAX_STATES)return null;
      const put=(p,m,c)=>{const d=dp[p]||(dp[p]=new Map());if(!(d.get(m)<=c))d.set(m,c);};
      put(pos+1,mask,cost+1);
      for(let i=0;i<bodies.length;i++){
        if(mask&(1<<i)||!starts[i].has(pos))continue;
        put(pos+bodies[i].length,mask|(1<<i),cost);
      }
    }
  }
  return dp[n]||new Map();
}
function _steerLeftoverContains(leftover, text, others){
  const lines=_steerLines(leftover);
  const want=_steerLines(text);
  const has=b=>{
    for(let pos=0;pos+b.length<=lines.length;pos++){
      let ok=true;
      for(let k=0;k<b.length;k++)if(lines[pos+k]!==b[k]){ok=false;break;}
      if(ok)return true;
    }
    return false;
  };
  if(!has(want))return false;
  // A body absent from the leftover cannot explain any of it.
  const relevant=(Array.isArray(others)?others:[]).map(_steerLines).filter(has);
  if(relevant.length+1>_STEER_MATCH_MAX_RELEVANT_BODIES)return false;
  const withWant=_steerFewestUnexplained(lines,[want].concat(relevant));
  if(!withWant)return false;
  let bestWith=Infinity,bestWithout=Infinity;
  for(const [mask,cost] of withWant){
    if(mask&1)bestWith=Math.min(bestWith,cost);
    else bestWithout=Math.min(bestWithout,cost);
  }
  return bestWith<bestWithout;
}

function _steerDraftRevision(sid){
  return typeof _composerDraftRevision==='function'?_composerDraftRevision(sid):0;
}

// The owner's run ended (done/cancel/apperror): any leftover was emitted before
// this, so an undelivered settled record can never reconcile. Drop it.
function _steerSettleTerminal(sid){
  _steerAcceptedBySid.delete(sid);
  for(const entry of [...(_steerUncertainBySid.get(sid)||[])]){
    if(entry.settled)_steerUncertainDrop(sid,entry);
    else entry.ended=true;
  }
}

// Retire only the draft this steer restored: the visible composer when it still
// shows exactly that payload (text and staged files), and the owner's saved
// draft via compare-and-clear. Newer text/files and other sessions' composers
// are left alone.
function _steerClearVisibleOwned(sid, owned){
  if(!_steerOwnerIsCurrent(sid))return;
  const inp=$('msg');
  const staged=typeof S!=='undefined'&&Array.isArray(S.pendingFiles)?S.pendingFiles:[];
  if(inp&&owned.rev===_steerDraftRevision(sid)&&_steerOwnedPayloadMatches(owned,inp.value,staged)){
    inp.value='';
    if(typeof _noteComposerDraftPayload==='function')_noteComposerDraftPayload(sid,'',[]);
    if(typeof autoResize==='function')autoResize();
    if(staged.length){
      S.pendingFiles=[];
      if(typeof renderTray==='function')renderTray();
    }
  }
  const bar=document.getElementById('msgInner');
  const rec=bar&&bar.querySelector('.steer-recovery');
  if(rec)rec.remove();
}

// owned.rev is the draft revision the recovery restored; a draft saved since
// then (even an identical retype) is newer and is never cleared or cancelled.
function _steerRetireOwnedDraft(sid, owned){
  if(!owned)return Promise.resolve();
  const retiring={text:owned.text,files:owned.files,rev:owned.rev};
  if(retiring.rev!==_steerDraftRevision(sid)){
    _steerClearVisibleOwned(sid,retiring);  // removes only the recovery chip
    return Promise.resolve();
  }
  _steerRetiringBySid.set(sid,retiring);
  _steerClearVisibleOwned(sid,retiring);
  const settle=cleared=>{
    if(_steerRetiringBySid.get(sid)!==retiring)return;
    _steerRetiringBySid.delete(sid);
    // Server removed exactly this payload: drop it from view if it was shown
    // meanwhile; a mismatch means a newer draft won and stays visible.
    if(cleared===true&&retiring.rev===_steerDraftRevision(sid))_steerClearVisibleOwned(sid,retiring);
  };
  const clear=typeof _clearComposerDraftIfUnchanged==='function'?_clearComposerDraftIfUnchanged(sid,owned.text,owned.files,retiring.rev):null;
  return Promise.resolve(clear).then(settle,()=>settle(false));
}

// Called by the pending_steer_leftover handler. A leftover matching an in-flight
// or uncertain steer means it was NOT processed. Keep its text/draft in the
// composer and dismiss only the recovery chip, never the editable input.
function _steerReconcileLeftover(sid, text){
  const entries=[...(_steerUncertainBySid.get(sid)||[])];
  const accepted=_steerAcceptedBySid.get(sid)||[];
  const proven=entries.filter(entry=>_steerLeftoverContains(text,entry.text,
    accepted.concat(entries.filter(o=>o!==entry).map(o=>o.text))));
  for(const entry of proven){
    // Leftover means unprocessed, not delivered. Keep the owned draft in the
    // composer and never retire it merely because the transport record ends.
    entry.leftover=true;
    entry.delivered=false;
    _steerUncertainDrop(sid,entry);
  }
  if(proven.length){
    if(typeof _steerDismissRecovery==='function') _steerDismissRecovery(sid);
    else if(typeof document!=='undefined'&&typeof _steerOwnerIsCurrent==='function'&&_steerOwnerIsCurrent(sid)){
      const bar=document.getElementById('msgInner');
      const rec=bar&&bar.querySelector('.steer-recovery');
      if(rec)rec.remove();
    }
  }
  return proven.length>0;
}
function _steerFilesSignature(files){
  try{
    return (Array.isArray(files)?files:[]).map(f=>f&&(f.name+':'+(f.size||0)+':'+(f.lastModified||0))).join('|');
  }catch(_){return String(Date.now());}
}

async function _steerTextWithPendingFiles(msg, ownerSid, filesSnapshot){
  const base=String(msg||'').trim();
  const pendingFiles=Array.isArray(filesSnapshot)?filesSnapshot.filter(Boolean):[];
  if(!pendingFiles.length)return base;
  if(typeof uploadPendingFiles!=='function')return base;
  const sig=_steerFilesSignature(pendingFiles);
  // Reuse a prior successful upload for the same session + identical staged file
  // set (a steer that failed and is being retried) — don't upload twice.
  let paths=null;
  if(_steerUploadCache&&_steerUploadCache.sid===ownerSid&&_steerUploadCache.sig===sig&&Array.isArray(_steerUploadCache.paths)&&_steerUploadCache.paths.length){
    paths=_steerUploadCache.paths;
  }else{
    _steerSetComposerStatusForOwner(ownerSid,t('uploading')||'Uploading…');
    let uploaded=[];
    try{
      // Keep File objects staged until /api/chat/steer confirms acceptance. If
      // steer falls back, the draft and chips stay available for Queue/Interrupt.
      uploaded=await uploadPendingFiles({clearPending:false,sessionId:ownerSid,files:pendingFiles});
    }finally{
      _steerSetComposerStatusForOwner(ownerSid,'');
    }
    paths=_steerUploadedAttachmentPaths(uploaded);
    if(paths.length) _steerUploadCache={sid:ownerSid,sig,paths};
  }
  if(!paths||!paths.length)return base;
  const note=`[Attached files for this steer: ${paths.join(', ')}]\nUse the file tools/read_file to inspect these documents if needed.`;
  return base?`${base}\n\n${note}`:note;
}

async function _trySteer(msg, explicitSteer, attemptId){
  let result=null;
  const originalMsg=String(msg||'').trim();
  const ownerSid=(typeof S!=='undefined'&&S.session&&S.session.session_id)||null;
  const ownerScrollContent={
    sessionId:ownerSid,
    loadGeneration:typeof _loadSessionGeneration==='number'?_loadSessionGeneration:null
  };
  const ownerStreamId=(typeof S!=='undefined'&&(S.activeStreamId||(S.session&&S.session.active_stream_id)))||null;
  const pendingFilesSnapshot=typeof S!=='undefined'&&Array.isArray(S.pendingFiles)?[...S.pendingFiles]:[];
  const ownerProfile=typeof S!=='undefined'&&(S.activeProfile||'default');
  const ownerModelState=typeof _chatPayloadModelState==='function'
    ? _chatPayloadModelState()
    : {model:(typeof S!=='undefined'&&S.session&&S.session.model)||'',model_provider:(typeof S!=='undefined'&&S.session&&S.session.model_provider)||''};
  if(!ownerSid){showToast(t('no_active_session'));return false;}
  // Capture the optimistic attempt before upload rewrites steerText with
  // attachment paths. The request must retain that entry's steer_id.
  const _indicatorText=typeof _steerIndicatorText==='function'
    ? _steerIndicatorText(originalMsg,pendingFilesSnapshot)
    : originalMsg;
  const _steerEntry=(typeof _steerPendingList==='function')?_steerPendingList().find(s=>{
    if(!s||s.permanent||s.sessionId!==ownerSid)return false;
    if(attemptId)return s.id===String(attemptId);
    const entryText=String(s.text||'').trim().toLowerCase();
    return entryText===String(_indicatorText||'').trim().toLowerCase()
      || entryText===originalMsg.trim().toLowerCase();
  }):null;
  // P1 fix (#2): claim this request's staged files NOW, before the slow upload,
  // so a second send during the upload cannot reuse them. The first request keeps
  // them out of S.pendingFiles until it accepts; they are restored on failure below.
  if(_steerOwnerIsCurrent(ownerSid)&&typeof S!=='undefined'&&Array.isArray(S.pendingFiles)&&pendingFilesSnapshot.length){
    const _claimed=new Set(pendingFilesSnapshot);
    const _remaining=S.pendingFiles.filter(f=>!_claimed.has(f));
    if(_remaining.length!==S.pendingFiles.length){S.pendingFiles=_remaining;if(typeof renderTray==='function')renderTray();}
  }
  let steerText=originalMsg;
  try{
    steerText=await _steerTextWithPendingFiles(originalMsg,ownerSid,pendingFilesSnapshot);
  }catch(e){
    if(_steerOwnerIsCurrent(ownerSid)){
      const inp=$('msg');
      if(inp){
        inp.value=_steerRestoreText(originalMsg,explicitSteer);
        if(typeof autoResize==='function')autoResize();
      }
      // P1 fix (#2): restore the claimed files — the upload failed, nothing was
      // delivered, so the user can retry with them still attached.
      if(typeof S!=='undefined'&&Array.isArray(S.pendingFiles)&&pendingFilesSnapshot.length){
        const _have=new Set(S.pendingFiles);
        const _back=pendingFilesSnapshot.filter(f=>!_have.has(f));
        if(_back.length){S.pendingFiles=[..._back,...S.pendingFiles];}
      }
      if(typeof renderTray==='function')renderTray();
      // P1 fix (#4982749957, #4982753159): Remove the optimistic steer entry
      // when upload fails. Without this, a rejected steer stays marked as pending.
      if(typeof _removeSteerIndicator==='function') _removeSteerIndicator(_steerIndicatorText(originalMsg,pendingFilesSnapshot), ownerSid, _steerEntry?_steerEntry.id:null);
    }else{
      await _steerPersistDraftForOwner(ownerSid,originalMsg,explicitSteer,pendingFilesSnapshot);
    }
    _steerSetComposerStatusForOwner(ownerSid,'');
    showToast(`${t('upload_failed')}${e&&e.message?e.message:e}`,3500);
    return false;
  }
  if(!steerText){
    if(_steerOwnerIsCurrent(ownerSid)){
      const inp=$('msg');
      if(inp){
        inp.value=_steerRestoreText(originalMsg,explicitSteer);
        if(typeof autoResize==='function')autoResize();
      }
      // P1 fix (#2): restore the claimed files — no steer text was produced, so
      // nothing was delivered; the user can retry with them still attached.
      if(typeof S!=='undefined'&&Array.isArray(S.pendingFiles)&&pendingFilesSnapshot.length){
        const _have=new Set(S.pendingFiles);
        const _back=pendingFilesSnapshot.filter(f=>!_have.has(f));
        if(_back.length){S.pendingFiles=[..._back,...S.pendingFiles];}
      }
      if(typeof renderTray==='function')renderTray();
      // P1 fix (#4982749957, #4982753159): Remove the optimistic steer entry
      // when steer text is empty.
      if(typeof _removeSteerIndicator==='function') _removeSteerIndicator(_steerIndicatorText(originalMsg,pendingFilesSnapshot), ownerSid, _steerEntry?_steerEntry.id:null);
    }else{
      await _steerPersistDraftForOwner(ownerSid,originalMsg,explicitSteer,pendingFilesSnapshot);
    }
    showToast(t('cmd_steer_no_msg'));
    return false;
  }
  const inflight={text:steerText,delivered:false,leftover:false,settled:false,ended:false,owned:null,rev:_steerDraftRevision(ownerSid)};
  if(!_steerUncertainBySid.has(ownerSid))_steerUncertainBySid.set(ownerSid,new Set());
  _steerUncertainBySid.get(ownerSid).add(inflight);
  try{
    // Steering is not idempotent: never resend it automatically.
    result=await api('/api/chat/steer',{
      method:'POST',
      retries:0,
      body:JSON.stringify({session_id:ownerSid,text:steerText,steer_id:_steerEntry?_steerEntry.id:null}),
    });
  }catch(e){
    // Keep the active stream running and restore the draft. With no HTTP reply
    // (connection dropped, timeout) the server may already have delivered the
    // steer: keep it as an uncertain record so a later leftover can settle it.
    result={accepted:false, fallback:'network_error', uncertain:!(e&&e.status)};
  }
  const uncertain=!!inflight.leftover||!!(result&&(result.fallback==='gateway_steer_uncertain'||result.uncertain===true));
  if(!uncertain)_steerUncertainDrop(ownerSid,inflight);
  if(uncertain&&inflight.delivered&&!inflight.leftover){
    // The Gateway already handed this text back as a queued leftover: it was
    // delivered. Nothing was restored; clear the saved draft only if it is still
    // the submitted text, so a draft typed during the await survives.
    _steerUncertainDrop(ownerSid,inflight);
    _steerUploadCache=null;
    if(_steerDraftRevision(ownerSid)===inflight.rev){
      // No draft saved since submit: clear like an accepted steer (also drops a
      // debounced prefix of the submitted text).
      if(typeof _clearComposerDraft==='function') _clearComposerDraft(ownerSid,_steerRestoreText(originalMsg,explicitSteer),pendingFilesSnapshot);
    }else{
      _steerRetireOwnedDraft(ownerSid,{text:_steerRestoreText(originalMsg,explicitSteer),files:pendingFilesSnapshot,rev:_steerDraftRevision(ownerSid)});
    }
    return true;
  }
  if(result&&result.accepted&&!inflight.leftover){
    // The captured files+text were delivered to ownerSid — clear that session's
    // draft (it may not be the live session anymore if the user switched during
    // the upload/API await, which is fine: we're clearing the OWNER's draft).
    _steerUploadCache=null; // delivered — invalidate the retry cache
    // A reply that arrives after the run ended (done/cancel/apperror) belongs
    // to that run: never let it explain a later run's leftover.
    if(ownerSid&&!inflight.ended){
      const acc=_steerAcceptedBySid.get(ownerSid)||[];
      acc.push(steerText);
      _steerAcceptedBySid.set(ownerSid,acc);
    }
    if(ownerSid&&typeof _clearComposerDraft==='function') _clearComposerDraft(ownerSid,_steerRestoreText(originalMsg,explicitSteer),pendingFilesSnapshot);
    // Joe's steer bug #1: acceptance cleared the SAVED draft but left the
    // steer text in the live composer input, so the pending box and the
    // prompt window showed the same steer at once. Clear the live input
    // too when this session is still being looked at.
    if(_steerOwnerIsCurrent(ownerSid)){
      const inp=$('msg');
      if(inp && String(inp.value||'').trim()===String(originalMsg||'').trim()){
        inp.value='';
        if(typeof autoResize==='function')autoResize();
      }
    }
    // Show a transient steer indicator in the chat (NOT in S.messages — it must
    // survive the done event's S.messages=d.session.messages replacement).
    // The indicator self-removes when the turn completes (done/cancel/error
    // all call renderMessages which rebuilds msgInner). Only mutate the visible
    // tray/DOM if the user is still looking at the owning session.
    if(_steerOwnerIsCurrent(ownerSid)){
      // Remove ONLY the files we captured+delivered, by object identity, so any
      // files staged during the upload/API await are preserved (#5459 gate).
      if(typeof S!=='undefined'&&Array.isArray(S.pendingFiles)&&S.pendingFiles.length&&pendingFilesSnapshot.length){
        const _delivered=new Set(pendingFilesSnapshot);
        const _remaining=S.pendingFiles.filter(f=>!_delivered.has(f));
        if(_remaining.length!==S.pendingFiles.length){S.pendingFiles=_remaining;if(typeof renderTray==='function')renderTray();}
      }
      // Deterministic: acceptance only marks the already-pending steer delivered;
      // it never re-adds, so a steer deleted while the POST was in flight stays gone.
      _markSteerDelivered(_steerIndicatorText(originalMsg,pendingFilesSnapshot), ownerSid, _steerEntry?_steerEntry.id:null);
    }
    // Joe's steer bug #1: acceptance does NOT light the processing badge. The steer
    // is now visible sitting in the pending box, so a badge on it is redundant. The
    // badge only appears when the agent starts actively committing it — derived in
    // _renderPendingSteerArea from _steerIsRendered (the steer's row landing in the
    // stream). So just re-render the pending area here; no badge state is set.
    // typeof-guarded: the node test harnesses eval _trySteer without a window global.
    if(typeof _renderPendingSteerArea==='function') _renderPendingSteerArea();
    return true;
  }
  if(result&&result.fallback==='gateway_steer_queued'&&!inflight.leftover&&typeof queueSessionMessage==='function'){
    _steerUploadCache=null;
    queueSessionMessage(ownerSid,{
      text:originalMsg,
      files:pendingFilesSnapshot,
      model:ownerModelState.model,
      model_provider:ownerModelState.model_provider,
      profile:ownerProfile,
    });
    // Greptile P1: the instruction moved to the next-message queue —
    // remove the pending entry so it doesn't appear in both places.
    // (Deleting it here does NOT cancel the queued message; use the
    // local-only removal, not the tombstone/server delete path.)
    // Scope to ownerSid — after a chat switch the cleanup must still
    // remove the ORIGINAL chat's indicator, not the chat now on screen.
    if(typeof _removeSteerIndicator==='function') _removeSteerIndicator(_steerIndicatorText(originalMsg,pendingFilesSnapshot), ownerSid, _steerEntry?_steerEntry.id:null);
    if(typeof updateQueueBadge==='function')updateQueueBadge(ownerSid);
    if(ownerSid&&typeof _clearComposerDraft==='function') _clearComposerDraft(ownerSid,_steerRestoreText(originalMsg,explicitSteer),pendingFilesSnapshot);
    // Joe's steer bug #1 (queued path): clear the live composer input too,
    // not just the saved draft, so the queued steer isn't shown in both
    // places at once.
    if(_steerOwnerIsCurrent(ownerSid)){
      const inp=$('msg');
      if(inp && String(inp.value||'').trim()===String(originalMsg||'').trim()){
        inp.value='';
        if(typeof autoResize==='function')autoResize();
      }
    }
    if(_steerOwnerIsCurrent(ownerSid)&&typeof S!=='undefined'&&Array.isArray(S.pendingFiles)&&S.pendingFiles.length&&pendingFilesSnapshot.length){
      const _queued=new Set(pendingFilesSnapshot);
      const _remaining=S.pendingFiles.filter(f=>!_queued.has(f));
      if(_remaining.length!==S.pendingFiles.length){S.pendingFiles=_remaining;if(typeof renderTray==='function')renderTray();}
    }
    showToast(t('steer_leftover_queued'),3000);
    return true;
  }
  // Do not fall back to interrupt: Steer failure is not permission to cancel
  // the active run. Restore the draft so the user can explicitly Queue or
  // Interrupt if that is what they want next. Pending files remain staged.
  const fallbackCode = result && result.fallback;
  // A late steer remains in the composer. Do not show a crash-like
  // "not running" toast or recovery bar for the run it missed.
  const silentLateSteer = fallbackCode === 'not_running' && !!ownerStreamId;
  const deadRunFallback = _steerFallbackIsDeadRun(fallbackCode);
  const applyCurrentFailure = !deadRunFallback||_steerOwnerStreamIsCurrent(ownerSid,ownerStreamId);
  const restoreText=_steerRestoreText(originalMsg,explicitSteer);
  // A draft saved or typed during the request is newer than the steer: keep it.
  let restored=_steerDraftRevision(ownerSid)===inflight.rev;
  if(_steerOwnerIsCurrent(ownerSid)&&applyCurrentFailure){
    const inp=$('msg');
    if(inp&&inp.value&&inp.value!==restoreText)restored=false;
    if(inp&&restored){
      inp.value=restoreText;
      if(typeof _saveComposerDraft==='function') _saveComposerDraft(ownerSid,restoreText,pendingFilesSnapshot);
      else if(typeof _noteComposerDraftPayload==='function') _noteComposerDraftPayload(ownerSid,restoreText,pendingFilesSnapshot);
      if(typeof autoResize==='function')autoResize();
    }
    // P1 fix (#2): the files were claimed at submit; on failure restore them so
    // the user can Queue or Interrupt with them still attached.
    if(typeof S!=='undefined'&&Array.isArray(S.pendingFiles)&&pendingFilesSnapshot.length){
      const _have=new Set(S.pendingFiles);
      const _back=pendingFilesSnapshot.filter(f=>!_have.has(f));
      if(_back.length){S.pendingFiles=[..._back,...S.pendingFiles];}
    }
    if(typeof renderTray==='function')renderTray();
  }else if(restored){
    await _steerPersistDraftForOwner(ownerSid,originalMsg,explicitSteer,pendingFilesSnapshot);
  }
  if(uncertain){
    // rev identifies the restored draft itself; later saves are newer drafts.
    inflight.owned=restored?{text:restoreText,files:pendingFilesSnapshot,rev:_steerDraftRevision(ownerSid)}:null;
    inflight.settled=true;
    // A leftover or run end may have arrived during the draft persist above.
    if((inflight.delivered||inflight.ended)&&_steerUncertainDrop(ownerSid,inflight)){
      if(inflight.delivered&&!inflight.leftover)_steerRetireOwnedDraft(ownerSid,inflight.owned);
    }
  }
  // A definitive rejection normally removes the optimistic row. If a newer
  // draft won during a silent late rejection, retain the original as leftover
  // pending input instead: it remains editable/deletable and cannot be promoted
  // by stale drain flags or disappear without a recovery path.
  // A delete button removes the entry from the list while this closure still
  // holds its object. Retain only an entry that is still present and undelivered;
  // never recreate a dismissed steer or clear its tombstones.
  const pendingEntryStillPresent = !inflight.delivered && !!_steerEntry &&
    Array.isArray(window._steerPending) && window._steerPending.includes(_steerEntry);
  const retainLateSteer = !uncertain && silentLateSteer && !restored && pendingEntryStillPresent;
  if (retainLateSteer) {
    _steerEntry.leftover = true;
    _steerEntry.permanent = false;
    _steerEntry.delivered = false;
    if (typeof _showSteerIndicator === 'function') {
      _showSteerIndicator(_steerIndicatorText(originalMsg, pendingFilesSnapshot), {
        sessionId: ownerSid,
        streamId: ownerStreamId,
        steerId: _steerEntry.id,
        leftover: true,
        fromAcceptance: true,
      });
    } else if (typeof _renderPendingSteerArea === 'function') {
      _renderPendingSteerArea();
    }
  }
  if(!uncertain&&!inflight.delivered&&!retainLateSteer&&typeof _removeSteerIndicator==='function'){
    _removeSteerIndicator(_steerIndicatorText(originalMsg,pendingFilesSnapshot), ownerSid, _steerEntry?_steerEntry.id:null);
  }
  const clearedDeadRun=deadRunFallback&&_steerClearCurrentOwnerDeadRun(ownerSid,ownerStreamId);
  if(!silentLateSteer&&(!deadRunFallback||applyCurrentFailure))showToast(t(_steerFailureMessageKey(fallbackCode)), 3500);
  if(!silentLateSteer&&_steerOwnerIsCurrent(ownerSid)&&!inflight.leftover&&(!deadRunFallback||clearedDeadRun)) _showSteerRecovery(originalMsg, explicitSteer, fallbackCode, ownerScrollContent);
  return false;
}

async function cmdTitle(args){
  if(!S.session){showToast(t('no_active_session'));return;}
  const name=(args||'').trim();
  if(!name){
    S.messages.push({role:'assistant',content:`${t('title_current')}: **${S.session.title||t('untitled')}**\n\n${t('title_change_hint')}`});
    renderMessages();return;
  }
  try{
    const r=await api('/api/session/rename',{method:'POST',body:JSON.stringify({session_id:S.session.session_id,title:name})});
    if(r&&r.error){showToast(r.error);return;}
    S.session.title=(r&&r.session&&r.session.title)||name;
    if(typeof syncTopbar==='function')syncTopbar();
    if(typeof renderSessionList==='function')renderSessionList();
    showToast(`${t('title_set')} "${S.session.title}"`);
    S.messages.push({role:'assistant',content:`${t('title_set')} **${S.session.title}**`});
    renderMessages();
  }catch(e){showToast(t('failed_colon')+e.message);}
}
async function cmdRetry(){
  if(!S.session){showToast(t('no_active_session'));return;}
  if(S.session.is_cli_session){showToast(t('cmd_webui_only_session'));return;}
  const activeSid=S.session.session_id;
  // #5924: honor a genuine deliberate model pick across a recovery /retry without
  // forcing explicit_model_pick when there is no real pick. The single-shot marker
  // is already consumed by the failed send (messages.js clears it before
  // /api/chat/start regardless of outcome), so we can't read it back. Instead
  // derive the deliberate-pick signal the SAME way send()'s persistent path does:
  // the session's own model is a non-default pick vs the profile default. This is
  // NOT provider inference (no false positive) and survives marker consumption (no
  // false negative for an already-applied pick). Captured pre-await, scoped to
  // activeSid. No non-default pick → no re-arm → server compatible-model resolution runs.
  const _recoveryPick=_deliberateSessionModelPick(activeSid);
  try{
    const r=await api('/api/session/retry',{method:'POST',body:JSON.stringify({session_id:activeSid})});
    if(r&&r.error){showToast(r.error);return;}
    if(!S.session||S.session.session_id!==activeSid)return;
    // Bounded tail: a bare reload used to pull and re-redact the whole
    // transcript on every /retry recovery (#7310/#7625).
    const data=await api('/api/session?session_id='+encodeURIComponent(activeSid)+'&messages=1&resolve_model=0&msg_limit=30&expand_renderable=1');
    // #5924 SILENT-race guard: a session switch during the GET await must not let
    // this recovery apply session A's intent to whatever session is now visible.
    if(!S.session||S.session.session_id!==activeSid)return;
    if(data&&data.session){S.messages=data.session.messages||[];S.toolCalls=[];if(typeof clearLiveToolCards==='function')clearLiveToolCards();if(typeof _messagesTruncated!=='undefined')_messagesTruncated=!!(data.session._messages_truncated);if(typeof _oldestIdx!=='undefined')_oldestIdx=data.session._messages_offset||0;renderMessages();}
    $('msg').value=r.last_user_text||'';if(typeof autoResize==='function')autoResize();
    // Re-arm the single-shot explicit-pick marker from the captured non-default
    // pick — but only if it's still safe at fire time (session unchanged, current
    // model still matches the pick, and no newer onchange marker to clobber). See
    // _reArmRecoveryPick. Scoped to activeSid so it can't leak to another session.
    _reArmRecoveryPick(activeSid, _recoveryPick);
    await send();
  }catch(e){showToast(t('retry_failed')+e.message);}
}
async function cmdUndo(){
  if(!S.session){showToast(t('no_active_session'));return;}
  if(S.session.is_cli_session){showToast(t('cmd_webui_only_session'));return;}
  // #8523: a session another client owns is read-only here; undo must not cut its WebUI transcript.
  if(S.session.chat_read_only_reason){showToast(S.session.chat_read_only_reason);return;}
  const activeSid=S.session.session_id;
  try{
    const r=await api('/api/session/undo',{method:'POST',body:JSON.stringify({session_id:activeSid})});
    if(r&&r.error){showToast(r.error);return;}
    if(!S.session||S.session.session_id!==activeSid)return;
    // Bounded tail: a bare reload used to pull and re-redact the whole
    // transcript on every /undo recovery (#7310/#7625).
    const data=await api('/api/session?session_id='+encodeURIComponent(activeSid)+'&messages=1&resolve_model=0&msg_limit=30&expand_renderable=1');
    if(data&&data.session){S.messages=data.session.messages||[];S.toolCalls=[];if(typeof clearLiveToolCards==='function')clearLiveToolCards();if(typeof _messagesTruncated!=='undefined')_messagesTruncated=!!(data.session._messages_truncated);if(typeof _oldestIdx!=='undefined')_oldestIdx=data.session._messages_offset||0;renderMessages();}
    showToast(`↩ ${t('undid_n_messages')} ${r.removed_count} ${t('undid_messages_suffix')}`);
  }catch(e){showToast(t('undo_failed')+e.message);}
}
async function undoLastExchange(){await cmdUndo();}
async function cmdBtw(args){
  if(!S.session){showToast(t('no_active_session'));return;}
  const question=(args||'').trim();
  if(!question){showToast(t('cmd_btw_usage'));return;}
  showToast(t('btw_asking'));
  const activeSid=S.session.session_id;
  try{
    const r=await api('/api/btw',{method:'POST',body:JSON.stringify({session_id:activeSid,question})});
    if(r&&r.error){showToast(r.error);return;}
    // Connect to the ephemeral SSE stream
    const streamId=r.stream_id;
    const parentSid=r.parent_session_id;
    if(typeof attachBtwStream==='function') attachBtwStream(parentSid,streamId,question);
  }catch(e){showToast(t('btw_failed')+e.message);}
}
async function cmdBackground(args){
  if(!S.session){showToast(t('no_active_session'));return;}
  const prompt=(args||'').trim();
  if(!prompt){showToast(t('cmd_background_usage'));return;}
  showToast(t('bg_running'));
  const activeSid=S.session.session_id;
  try{
    const r=await api('/api/background',{method:'POST',body:JSON.stringify({session_id:activeSid,prompt})});
    if(r&&r.error){showToast(r.error);return;}
    // Show background badge and start polling
    if(typeof showBackgroundBadge==='function') showBackgroundBadge(r.task_id);
    if(typeof startBackgroundPolling==='function') startBackgroundPolling(activeSid,r.task_id,prompt);
  }catch(e){showToast(t('bg_failed')+e.message);}
}
function _formatStatusTimestamp(value){
  if(value===undefined||value===null||value==='') return t('status_unknown');
  let date;
  if(typeof value==='number') date=new Date(value < 1000000000000 ? value*1000 : value);
  else date=new Date(value);
  if(Number.isNaN(date.getTime())) return t('status_unknown');
  return date.toLocaleString();
}
function _formatStatusTokens(s){
  const lastUsage=(typeof S!=='undefined'&&(S.lastUsage||s.last_usage))||{};
  const input=Number(s.input_tokens??lastUsage.input_tokens??0)||0;
  const output=Number(s.output_tokens??lastUsage.output_tokens??0)||0;
  const total=Number(s.total_tokens??lastUsage.total_tokens??(input+output))||0;
  const cost=Number(s.estimated_cost??lastUsage.estimated_cost??0)||0;
  if(!total&&!cost) return t('status_no_tokens');
  const fmtNum=n=>Number(n||0).toLocaleString();
  return `${fmtNum(input)} in / ${fmtNum(output)} out${cost?` (~$${cost.toFixed(4)})`:''}`;
}
function _statusProviderForSession(s){
  if(s.model_provider) return String(s.model_provider);
  if(window._activeProvider) return String(window._activeProvider);
  const model=String(s.model||'');
  return model.includes('/') ? model.split('/')[0] : '';
}
function _statusCardFromSession(s){
  const provider=_statusProviderForSession(s);
  const model=s.model||(($('modelSelect')&&$('modelSelect').value)||t('usage_default_model'));
  const running=!!(s.active_stream_id||S.activeStreamId||S.busy);
  const profile=s.profile||S.activeProfile||'default';
  const workspace=s.workspace||S.currentDir||t('status_unknown');
  // #visible-vs-total: `visible_message_count` is the human transcript count with
  // hidden internal rows (quiet-delegation wakeups) removed; `message_count` is the
  // raw persisted length. Surface BOTH whenever they differ so the user can see the
  // true size of the conversation instead of only the filtered count. Context
  // compression does not shrink either value — it rewrites the model-facing
  // `context_messages` array, not the persisted transcript — so this total is the
  // pre-compaction size too.
  const _visibleStatusMessages=(typeof s.visible_message_count==='number'&&s.visible_message_count>=0)
    ? s.visible_message_count
    : (s.message_count??(S.messages||[]).filter(m=>m&&m.role&&m.role!=='tool'&&m._source!=='delegation_wakeup').length);
  const _totalStatusMessages=(typeof s.message_count==='number'&&s.message_count>=0)
    ? s.message_count
    : _visibleStatusMessages;
  const rows=[
    {label:t('status_session_id'), value:s.session_id||t('status_unknown')},
    {label:t('status_title'), value:s.title||t('untitled')},
    {label:t('status_model'), value:model},
    {label:t('status_provider'), value:provider||t('status_unknown')},
    {label:t('status_profile'), value:profile},
    {label:t('status_workspace'), value:workspace},
    {label:t('status_personality'), value:s.personality||t('usage_personality_none')},
    {label:t('status_started'), value:_formatStatusTimestamp(s.created_at)},
    {label:t('status_updated'), value:_formatStatusTimestamp(s.updated_at||s.last_message_at)},
    {label:t('status_tokens'), value:_formatStatusTokens(s)},
    {label:t('status_messages'), value:String(_visibleStatusMessages)},
    ...(_totalStatusMessages>_visibleStatusMessages?[{label:t('status_messages_total'), value:String(_totalStatusMessages)}]:[]),
    {label:t('status_agent_running'), value:running?t('status_yes'):t('status_no')},
  ];
  return {
    title:t('status_heading'),
    subtitle:t('status_ephemeral'),
    sessionId:s.session_id||'',
    rows,
  };
}
function cmdStatus(){
  if(!S.session){showToast(t('no_active_session'));return;}
  S.messages.push({
    role:'assistant',
    content:'',
    _ephemeral:true,
    _statusCard:_statusCardFromSession(S.session),
    _ts:Date.now()/1000,
  });
  renderMessages();
}
function cmdReasoning(args){
  const arg=(args||'').trim().toLowerCase();
  const BRAIN='\uD83E\uDDE0';
  // Matches hermes_constants.VALID_REASONING_EFFORTS + 'none' (CLI parity).
  // Keep this WebUI effort list in sync with hermes-agent#29248.
  const EFFORTS=['none','minimal','low','medium','high','xhigh','max'];
  // Shared status renderer used by the no-args branch and as a fallback.
  function _fmtStatus(st){
    const vis=(st && st.show_reasoning===false)?'off':'on';
    const eff=(st && st.reasoning_effort)||'default';
    return BRAIN+' Reasoning effort: '+eff+' \u00B7 display: '+vis
      +'  |  /reasoning show|hide|none|minimal|low|medium|high|xhigh|max';
  }
  if(!arg){
    // Status — read from the same config.yaml keys the CLI uses.
    const q=(typeof _reasoningEffortQuery==='function')?_reasoningEffortQuery():'';
    api('/api/reasoning'+q).then(function(st){showToast(_fmtStatus(st));})
      .catch(function(){showToast(BRAIN+' /reasoning — status unavailable');});
    return true;
  }
  if(arg==='show'||arg==='on'||arg==='hide'||arg==='off'){
    const on=(arg==='show'||arg==='on');
    // Update the UI render gate immediately for responsiveness.
    window._showThinking=on;
    if(!on&&typeof removeThinking==='function') removeThinking();
    if(typeof renderMessages==='function') renderMessages();
    // Persist via /api/reasoning → config.yaml display.show_reasoning
    // (CLI reads the same key).  Also mirror into WebUI settings.json
    // show_thinking so boot.js picks it up on reload without hitting
    // /api/reasoning on every page load.
    api('/api/reasoning',{method:'POST',body:JSON.stringify({display:arg})}).catch(function(){});
    api('/api/settings',{method:'POST',body:JSON.stringify({show_thinking:on})}).catch(function(){});
    showToast(BRAIN+' Thinking blocks: '+(on?'on':'off')+' (saved)');
    return true;
  }
  if(EFFORTS.includes(arg)){
    // Persist the profile default and the active session override together.
    // The next turn rebuilds the cached agent with this session-owned value.
    // _saveReasoningEffort POSTs {effort:arg} plus the active session context
    // to /api/reasoning, in pick order, and applies the server-confirmed chip.
    _saveReasoningEffort(arg)
      .then(function(st){
        const eff=(st && st.reasoning_effort)||arg;
        const shown=typeof _formatReasoningEffortLabel==='function'?_formatReasoningEffortLabel(eff):eff;
        showToast(BRAIN+' Reasoning effort set to '+shown+' for this chat and new chats (applies to next turn)');
      })
      .catch(function(e){
        // A pick during a profile switch is declined by design, not a failure.
        if(e && e.code==='profile_switch_in_progress'){
          showToast(BRAIN+' Profile switch in progress. Try /reasoning again in a moment.');
          return;
        }
        showToast(BRAIN+' Failed to set effort: '+(e && e.message ? e.message : arg));
      });
    return true;
  }
  showToast('Unknown argument: '+arg+' \u2014 use show|hide|'+EFFORTS.join('|'));
  return true;
}
function cmdVoice(){
  const mic=document.getElementById('btnMic');
  const micVisible=!!(
    mic
    && mic.style.display!=='none'
    && !mic.disabled
    && !mic.classList.contains('composer-control-hidden')
    && mic.getAttribute('aria-hidden')!=='true'
    && (!window.getComputedStyle||window.getComputedStyle(mic).display!=='none')
  );
  if(micVisible){try{mic.click();return;}catch(_){}}
  showToast(t('cmd_voice_use_mic'));
}

// ── YOLO mode toggle ──
// Session-scoped: skips all approval prompts for the current session.
// /yolo toggles on/off from a fresh server read; the server keeps the flag in
// memory only. The composer pill does NOT toggle: see disableYoloFromPill().
async function cmdYolo(){
  const sid=S.session&&S.session.session_id;
  if(!sid){showToast(t('yolo_no_session'));return;}
  // One /yolo per session at a time: an overlapping call would read the same
  // pre-toggle state (or the first's half-applied one) and post a duplicate or
  // reverse. Another session's /yolo is independent and still runs.
  if(!S._yoloCommandsInFlight)S._yoloCommandsInFlight=new Set();
  if(S._yoloCommandsInFlight.has(sid))return;
  S._yoloCommandsInFlight.add(sid);
  const generation=_loadSessionGeneration;
  const viewIsCurrent=()=>!!(
    S.session&&S.session.session_id===sid&&_loadSessionGeneration===generation
  );
  let approvalOwner=null;
  try{
    // Check current state first to toggle.
    const status=await api('/api/session/yolo?session_id='+encodeURIComponent(sid));
    if(!viewIsCurrent())return;
    // Same boolean rule as the pill's own read: a malformed answer is never
    // inverted into a toggle (it would post enabled:true for {} or null).
    if(!status||typeof status.yolo_enabled!=='boolean')throw new Error('unexpected answer from the server');
    const enable=!status.yolo_enabled;
    // A visible approval must belong to this exact session load before any
    // command handler may POST through it. Otherwise fail closed.
    const card=$('approvalCard');
    if(card&&card.classList.contains('visible')){
      approvalOwner=typeof _captureApprovalResponseOwner==='function'
        ?_captureApprovalResponseOwner()
        :null;
      if(!approvalOwner)return;
      if(enable&&typeof toggleYoloFromApproval==='function'){
        await toggleYoloFromApproval();
        return;
      }
    }
    const result=await api('/api/session/yolo',{
      method:'POST',
      body:JSON.stringify({session_id:sid,enabled:enable}),
    });
    if(!viewIsCurrent()||(approvalOwner&&!_approvalResponseOwnerIsCurrent(approvalOwner)))return;
    const settled=(result&&typeof result.yolo_enabled==='boolean')?result.yolo_enabled:enable;
    _applyYoloState(sid,settled,{gen:generation});
    showToast(settled?t('yolo_enabled'):t('yolo_disabled'));
  }catch(e){
    if(!viewIsCurrent()||(approvalOwner&&!_approvalResponseOwnerIsCurrent(approvalOwner)))return;
    let errorPayload=null;
    if(e&&typeof e.body==='string'){
      try{errorPayload=JSON.parse(e.body);}catch(_){}
    }
    if(errorPayload&&typeof errorPayload.yolo_enabled==='boolean'){
      _applyYoloState(sid,errorPayload.yolo_enabled,{gen:generation});
    }
    showToast('YOLO: '+((errorPayload&&(errorPayload.error||errorPayload.message))||e.message));
  }finally{
    S._yoloCommandsInFlight.delete(sid);
  }
}

// #9101: the composer pill is shown only while this tab's YOLO view says the
// open session is ON, and it is labelled "click to disable". Its click carries
// exactly that intent: disable YOLO for the session the pill was painted for
// (data-yolo-session). Unlike /yolo it never re-reads the server to compute a
// toggle, so a stale pill (another tab, a server restart, a late read) can
// never turn YOLO on, and it never goes through the approval card, whose YOLO
// action approves the displayed command.
async function disableYoloFromPill(){
  const pill=$('yoloPill');
  const sid=pill&&pill.getAttribute('data-yolo-session');
  if(!sid){_updateYoloPill();return;}
  const generation=_loadSessionGeneration;
  try{
    const result=await api('/api/session/yolo',{
      method:'POST',
      body:JSON.stringify({session_id:sid,enabled:false}),
    });
    const settled=(result&&typeof result.yolo_enabled==='boolean')?result.yolo_enabled:false;
    // Dropped when the pill's session is no longer the open one: re-render so
    // a pill painted for it disappears.
    if(!_applyYoloState(sid,settled,{gen:generation}))_updateYoloPill();
    showToast(settled?t('yolo_enabled'):t('yolo_disabled'));
  }catch(e){
    let errorPayload=null;
    if(e&&typeof e.body==='string'){
      try{errorPayload=JSON.parse(e.body);}catch(_){}
    }
    const applied=!!(errorPayload&&typeof errorPayload.yolo_enabled==='boolean'
      &&_applyYoloState(sid,errorPayload.yolo_enabled,{gen:generation}));
    if(!applied)_updateYoloPill();
    showToast('YOLO: '+((errorPayload&&(errorPayload.error||errorPayload.message))||(e&&e.message)||''));
  }
}

// ── Branch / fork command ──
// Forks the current conversation into a new session (#465).
// /branch           → full history copy
// /branch My Name   → full history copy with custom title
async function cmdBranch(args){
  if(!S.session){showToast(t('no_active_session'));return;}
  const readOnlySession=typeof _isReadOnlySession==='function'
    ? _isReadOnlySession(S.session)
    : !!(S.session&&(S.session.read_only||S.session.is_read_only));
  const branchableReadOnlySession=typeof _isBranchableReadOnlySession==='function'
    ? _isBranchableReadOnlySession(S.session)
    : false;
  if(readOnlySession&&!branchableReadOnlySession){showToast('Read-only sessions cannot be forked.',3000);return;}
  const customTitle=(args||'').trim()||null;
  try{
    const data=await api('/api/session/branch',{
      method:'POST',
      body:JSON.stringify({
        session_id:S.session.session_id,
        title:customTitle||undefined,
      }),
    });
    if(data&&data.session_id){
      await loadSession(data.session_id);
      if(typeof renderSessionList==='function') await renderSessionList();
      showToast(t('branch_forked'));
    }
  }catch(e){showToast(t('branch_failed')+e.message);}
}

// ── Fork from a specific message point ──
// Called from the "Fork from here" button on message hover actions.
// msgIdx is 1-based within the currently loaded tail window (rawIdx+1).
// When the session is truncated (_oldestIdx > 0), msgIdx alone would be
// a local-window count, but the backend expects an absolute message count
// from the beginning of the full transcript.  We capture the absolute
// count (_oldestIdx + msgIdx) BEFORE awaiting _ensureAllMessagesLoaded,
// which resets _oldestIdx to 0 after its wholesale replace.  See #2184.
async function forkFromMessage(msgIdx, btn){
  if(!S.session)return;
  // The button bakes its 1-based index at render time; re-read it from the row,
  // since loading full history (e.g. the outline) re-bases indices without a
  // re-render (#2184).
  const forkRow=btn&&btn.closest?btn.closest('[data-msg-idx]'):null;
  if(forkRow&&forkRow.dataset&&forkRow.dataset.displayOnly==='1'){
    // Recovered display-only prompts have no canonical index, so any
    // keep_count derived from the row would fork the wrong point.
    showToast('This prompt is not in the saved transcript yet; fork becomes available once it is saved.',3000);
    return;
  }
  if(forkRow&&typeof _rowCurrentRawIdx==='function') msgIdx=_rowCurrentRawIdx(forkRow,msgIdx-1)+1;
  // During streaming, only block fork if the clicked message is the
  // currently-streaming (live) message itself.  Past messages that are
  // already committed server-side can be forked immediately without
  // waiting for the stream to finish.
  if(S.busy){
    // msgIdx is now the CANONICAL window-relative index (recovered
    // display-only rows excluded), but the busy guard inspects the rendered
    // array, which still holds those rows. Map back to the real current array
    // position before checking _live/_pending and the last-display-row rule,
    // otherwise the guard lands on the recovered prompt, blocking a fork of
    // the committed row right after it) or misses a live row entirely.
    const sessionIdx=(msgIdx-1)+((typeof _messageSessionIndexBase==='function')?_messageSessionIndexBase():0);
    const realIdx=(typeof _messageRawIdxForSessionIndex==='function')
      ?_messageRawIdxForSessionIndex(sessionIdx)
      :(msgIdx-1);
    const _msg=(Array.isArray(S.messages)&&realIdx>=0&&realIdx<S.messages.length)?S.messages[realIdx]:null;
    const _isLastMsg=realIdx>=(Array.isArray(S.messages)?S.messages.length:0)-1;
    if((_msg&&(_msg._live||_msg._pending))||_isLastMsg){
      showToast('Cannot fork a message still being generated.',3000);
      return;
    }
  }
  const readOnlySession=typeof _isReadOnlySession==='function'
    ? _isReadOnlySession(S.session)
    : !!(S.session&&(S.session.read_only||S.session.is_read_only));
  const branchableReadOnlySession=typeof _isBranchableReadOnlySession==='function'
    ? _isBranchableReadOnlySession(S.session)
    : false;
  if(readOnlySession&&!branchableReadOnlySession){showToast('Read-only sessions cannot be forked.',3000);return;}
  const initialSid = S.session.session_id;
  // Capture the absolute keep_count before any async work that may
  // reset _oldestIdx.  _oldestIdx is 0 when the full transcript is
  // already loaded, so short/already-full sessions send msgIdx unchanged.
  const absoluteKeepCount = _oldestIdx + msgIdx;
  // Ensure the full transcript is loaded so the forked session renders
  // correctly and subsequent operations see the complete history.
  // Skip during streaming to avoid visual flicker — the fork data
  // (absoluteKeepCount) was already captured above and is unaffected.
  if(!S.busy && typeof _ensureAllMessagesLoaded==='function'){
    await _ensureAllMessagesLoaded();
  }
  if(!S.session || S.session.session_id !== initialSid) return;
  try{
    const data=await api('/api/session/branch',{
      method:'POST',
      body:JSON.stringify({
        session_id:initialSid,
        keep_count:absoluteKeepCount,
      }),
    });
    if(data&&data.session_id){
      await loadSession(data.session_id);
      if(typeof _ensureAllMessagesLoaded==='function') await _ensureAllMessagesLoaded();
      if(typeof renderSessionList==='function') await renderSessionList();
      showToast(t('branch_forked'));
    }
  }catch(e){showToast(t('branch_failed')+e.message);}
}

let _skillCommandCache=[];
let _skillCommandLoadPromise=null;
let _skillCommandCacheReady=false;
function _skillCommandSlug(name){
  const raw=String(name||'').trim().toLowerCase();
  if(!raw)return'';
  return raw.replace(/[\s_]+/g,'-').replace(/[^a-z0-9-]/g,'').replace(/-{2,}/g,'-').replace(/^-+|-+$/g,'');
}
function _getReservedSlashCommandSlugs(){
  const reserved=new Set(COMMANDS.map(c=>String(c&&c.name||'').trim().toLowerCase()).filter(Boolean));
  for(const cmd of (_agentCommandCache||[])){
    const names=[cmd.name].concat(Array.isArray(cmd&&cmd.aliases)?cmd.aliases:[]);
    for(const name of names){
      const slug=_skillCommandSlug(name);
      if(slug) reserved.add(slug);
    }
  }
  return reserved;
}
function _buildSkillCommandEntry(skill){
  if(_isSkillDisabled(skill))return null;
  const skillName=String(skill&&skill.name||'').trim();
  const slug=_skillCommandSlug(skillName);
  if(!slug)return null;
  if(_getReservedSlashCommandSlugs().has(slug)) return null;
  return{name:slug,desc:String(skill&&skill.description||'').trim()||t('slash_skill_desc'),source:'skill',skillName};
}
function _buildBundleCommandEntry(bundle){
  const slug=_skillCommandSlug(bundle&&bundle.name);
  if(!slug)return null;
  if(_getReservedSlashCommandSlugs().has(slug)) return null;
  const skillCount=Number(bundle&&bundle.skill_count||0);
  return{
    name:slug,
    desc:String(bundle&&bundle.description||'').trim()||'Skill bundle',
    source:'bundle',
    skillCount:Number.isFinite(skillCount)?skillCount:0,
  };
}
async function loadSkillCommands(force=false){
  if(_skillCommandCacheReady&&!force)return _skillCommandCache;
  if(_skillCommandLoadPromise&&!force)return _skillCommandLoadPromise;
  const gen=_slashSkillCacheGen;
  let _committed=false;
  _skillCommandLoadPromise=(async()=>{
    try{
      const data=await api('/api/skills');
      const deduped=new Map();
      for(const skill of (data&&data.skills)||[]){const entry=_buildSkillCommandEntry(skill);if(entry&&!deduped.has(entry.name))deduped.set(entry.name,entry);}
      // Bumped by a profile switch while we were awaiting: keep the cache empty
      // (and not "ready") so the composer's next pass loads the new profile (#7509).
      if(gen!==_slashSkillCacheGen) return _skillCommandCache;
      _skillCommandCache=Array.from(deduped.values()).sort((a,b)=>a.name.localeCompare(b.name));
      _committed=true;
    }catch(_){
      if(gen===_slashSkillCacheGen)_skillCommandCache=[];
    }
    finally{
      // Only publish the cache as "ready" after a SUCCESSFUL current-generation
      // commit. Marking it ready in the failure path (what master does
      // unconditionally) permanently wedges the picker: a single transient
      // /api/skills rejection leaves ready=true + cache=[], and
      // ensureSkillCommandsLoadedForAutocomplete() only retries when
      // !ready && !promise — so skill commands stay missing until a page
      // reload even after the API recovers. Clear the promise either way so the
      // next picker pass can retry.
      if(gen===_slashSkillCacheGen){_skillCommandCacheReady=_committed;_skillCommandLoadPromise=null;}
    }
    return _skillCommandCache;
  })();
  return _skillCommandLoadPromise;
}
async function loadBundleCommands(force=false){
  if(_bundleCommandCacheReady&&!force)return _bundleCommandCache;
  if(_bundleCommandLoadPromise&&!force)return _bundleCommandLoadPromise;
  _bundleCommandLoadPromise=(async()=>{
    try{
      await loadAgentCommandMetadata();
      const data=await api('/api/commands/bundles');
      const deduped=new Map();
      for(const bundle of (data&&data.bundles)||[]){const entry=_buildBundleCommandEntry(bundle);if(entry&&!deduped.has(entry.name))deduped.set(entry.name,entry);}
      _bundleCommandCache=Array.from(deduped.values()).sort((a,b)=>a.name.localeCompare(b.name));
    }catch(_){_bundleCommandCache=[];}
    finally{_bundleCommandCacheReady=true;_bundleCommandLoadPromise=null;}
    return _bundleCommandCache;
  })();
  return _bundleCommandLoadPromise;
}
async function getBundleCommandMetadata(name){
  const needle=String(name||'').trim().toLowerCase();
  if(!needle) return null;
  const bundles=await loadBundleCommands();
  // Same `_` ≡ `-` treatment the autocomplete matcher applies: a user typing
  // the underscore spelling must still resolve the canonical hyphenated
  // bundle. Without this the literal `===` compare returned null and the send
  // path posted `/knowledge_loop do X` as plain chat instead of dispatching it
  // (#8143, #8203 round 2).
  const needles=_slashCommandSlugVariants(needle);
  return bundles.find(bundle=>{
    const n=String(bundle&&bundle.name||'').toLowerCase();
    return needles.some(v=>n===v);
  })||null;
}
// The composer text the user last closed the list on, by picking a command or pressing
// Escape. A refresh that was not caused by typing (a slash-command loader landing late,
// or a lookup still in flight) must not re-open the list for that same text; any edit
// clears it. Without this, a failing /api/skills (agent-free server) is retried on every
// keystroke and its late refresh re-opened the list after `/new` was taken, so the next
// Enter picked again instead of sending (#8050). Closing because nothing matched is not
// a dismissal: a loader that lands later may still have matches to show.
let _slashDismissedText=null;
function markSlashDropdownDismissed(){
  const ta=$('msg');
  _slashDismissedText=ta?String(ta.value||''):null;
}
function clearSlashDropdownDismissed(){ _slashDismissedText=null; }
function slashDropdownDismissedFor(text){
  return _slashDismissedText!==null&&_slashDismissedText===String(text||'');
}
function refreshSlashCommandDropdown(){
  const ta=$('msg');if(!ta)return;
  const text=ta.value||'';
  if(text.indexOf('\n')!==-1||_activeSlashCommandOffset(text)<0){hideCmdDropdown();return;}
  if(slashDropdownDismissedFor(text)) return;
  getSlashAutocompleteMatches(text).then(matches=>{
    if(($('msg').value||'')!==text) return;
    if(slashDropdownDismissedFor(text)) return;
    if(matches.length)showCmdDropdown(matches);else hideCmdDropdown();
  });
}
function ensureSkillCommandsLoadedForAutocomplete(){
  if(!_skillCommandCacheReady&&!_skillCommandLoadPromise){
    loadSkillCommands().then(()=>{
      if(_skillCommandCacheReady)refreshSlashCommandDropdown();
    });
  }
  if(!_bundleCommandCacheReady&&!_bundleCommandLoadPromise){
    loadBundleCommands().then(()=>{
      if(_bundleCommandCacheReady)refreshSlashCommandDropdown();
    });
  }
  // Also preload agent/plugin command metadata for autocomplete.
  // #7683 [CORE]: refresh ONLY when the metadata actually loaded. A failed
  // fetch used to refresh anyway, which reopened a dropdown the user had
  // already dismissed and swallowed the Enter that /new's handler was waiting
  // for. The call is also rate-limited by a cooldown below, because this runs
  // on every composer input event — an endpoint that is down would otherwise be
  // hit once per keystroke (3 fetches vs master's 1 in the reviewer's probe).
  if(!_agentCommandCacheReady&&!_agentCommandCachePromise){
    if(_agentCommandMetadataRetryAt>Date.now())return;
    _agentCommandMetadataRetryAt=Date.now()+_AGENT_COMMAND_METADATA_RETRY_COOLDOWN_MS;
    loadAgentCommandMetadata().then(()=>{
      if(_agentCommandCacheAvailable)refreshSlashCommandDropdown();
    });
  }
}

// ── Autocomplete dropdown ───────────────────────────────────────────────────

let _cmdSelectedIdx=-1;

function showCmdDropdown(matches){
  const dd=$('cmdDropdown');
  if(!dd)return;
  dd.innerHTML='';
  _cmdSelectedIdx=matches.length?0:-1;
  for(let i=0;i<matches.length;i++){
    const c=matches[i];
    const el=document.createElement('div');
    el.className='cmd-item';
    if(i===_cmdSelectedIdx) el.classList.add('selected');
    el.dataset.idx=i;
    const isSubArg=c.source==='subarg';
    const isPath=c.source==='path';
    const usage=(!isSubArg&&c.arg)?` <span class="cmd-item-arg">${esc(c.arg)}</span>`:'';
    const badge=c.source==='skill'
      ? ` <span class="cmd-item-badge cmd-item-badge-skill">${esc(t('slash_skill_badge'))}</span>`
      : c.source==='bundle'
      ? ' <span class="cmd-item-badge">Bundle</span>'
      : '';
    if(c.source==='skill') el.classList.add('cmd-item-skill');
    if(isPath) el.classList.add('cmd-item-path');
    const nameHtml=isPath
      ? `<div class="cmd-item-name"><span class="cmd-item-path-value">${esc(c.value)}</span></div>`
      : isSubArg
      ? `<div class="cmd-item-name"><span class="cmd-item-parent">/${esc(c.parent)}</span> <span class="cmd-item-subarg">${esc(c.value)}</span></div>`
      : `<div class="cmd-item-name">/${esc(c.name)}${usage}${badge}</div>`;
    const descHtml=`<div class="cmd-item-desc">${esc(c.desc)}</div>`;
    el.innerHTML=`${nameHtml}${descHtml}`;
    el.onmousedown=(e)=>{
      e.preventDefault();
      if(isPath){
        const ta=$('msg');
        if(!ta){hideCmdDropdown();return;}
        const start=Number.isFinite(Number(c.tokenStart))?Number(c.tokenStart):ta.selectionStart;
        const end=Number.isFinite(Number(c.tokenEnd))?Number(c.tokenEnd):ta.selectionEnd;
        const nextPath=String(c.value||'').endsWith('/')?String(c.value||''):`${String(c.value||'')}/`;
        const current=String(ta.value||'');
        const safeStart=Math.max(0,Math.min(start,current.length));
        const safeEnd=Math.max(safeStart,Math.min(end,current.length));
        ta.value=current.slice(0,safeStart)+nextPath+current.slice(safeEnd);
        const pos=safeStart+nextPath.length;
        ta.focus();
        ta.setSelectionRange(pos,pos);
        ta.dispatchEvent(new Event('input',{bubbles:true}));
        hideCmdDropdown();
        return;
      }
      const _ta=$('msg');
      const _cur=String(_ta&&_ta.value||'');
      const _slashIdx=_activeSlashCommandOffset(_cur);
      const _prefix=_slashIdx>=0?_cur.slice(0,_slashIdx):'';
      const nextValue=_prefix+(isSubArg?('/'+c.parent+' '+c.value):('/'+c.name+(c.arg?' ':'')));
      if(_ta)_ta.value=nextValue;
      if(_ta)_ta.focus();
      if(!isSubArg&&c.source!=='skill'&&c.source!=='bundle'&&nextValue.endsWith(' ')&&typeof getSlashAutocompleteMatches==='function'){
        getSlashAutocompleteMatches(nextValue).then(matches=>{
          if(($('msg').value||'')!==nextValue) return;
          if(matches.length) showCmdDropdown(matches);
          else hideCmdDropdown();
        });
      }else{
        hideCmdDropdown();
        markSlashDropdownDismissed();
      }
    };
    dd.appendChild(el);
  }
  dd.classList.add('open');
}

function hideCmdDropdown(){
  const dd=$('cmdDropdown');
  if(dd)dd.classList.remove('open');
  _cmdSelectedIdx=-1;
}

function navigateCmdDropdown(dir){
  const dd=$('cmdDropdown');
  if(!dd)return;
  const items=dd.querySelectorAll('.cmd-item');
  if(!items.length)return;
  items.forEach(el=>el.classList.remove('selected'));
  _cmdSelectedIdx+=dir;
  if(_cmdSelectedIdx<0)_cmdSelectedIdx=items.length-1;
  if(_cmdSelectedIdx>=items.length)_cmdSelectedIdx=0;
  items[_cmdSelectedIdx].classList.add('selected');
  // Scroll the newly highlighted item into view so it stays visible when the
  // dropdown overflows and the user navigates with keyboard (#838).
  items[_cmdSelectedIdx].scrollIntoView({block:'nearest'});
}

function selectCmdDropdownItem(){
  const dd=$('cmdDropdown');
  if(!dd)return;
  const items=dd.querySelectorAll('.cmd-item');
  if(_cmdSelectedIdx>=0&&_cmdSelectedIdx<items.length){
    items[_cmdSelectedIdx].onmousedown({preventDefault:()=>{}});
  } else if(items.length===1){
    items[0].onmousedown({preventDefault:()=>{}});
  } else {
    hideCmdDropdown();
    markSlashDropdownDismissed();
    return;
  }
  hideCmdDropdown();
}

// ── Handler aliases (for test-discoverable command registration) ──────────────
// The COMMANDS array above is the authoritative dispatch table. These aliases
// allow tooling and tests to discover command handlers by name independently.
const HANDLERS = {};
HANDLERS.skills = cmdSkills;
