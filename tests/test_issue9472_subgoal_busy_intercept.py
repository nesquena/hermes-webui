"""Behaviour-level tests for the /subgoal busy intercept (#9472, PR #9483).

The source-contract tests in test_1062_busy_input_modes.py and
test_cli_only_slash_commands.py pin the SHAPE of the busy intercept.  They
cannot tell "the allowlist mentions subgoal" apart from "subgoal actually
runs while the agent is busy".

These tests execute the REAL busy branch of ``send()`` from
static/messages.js inside a Node vm, with the REAL ``parseCommand`` from
static/commands.js, and assert on observable effects:

- /subgoal is intercepted while busy (its handler runs, nothing is queued).
- The other busy-control commands still intercept the same way.
- Plain text is NOT intercepted - it still follows the busy routing.
- The intercept happens BEFORE the defaultMessageMode routing block.
"""
import json
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
COMMANDS_JS = (REPO_ROOT / "static" / "commands.js").read_text(encoding="utf-8")
MESSAGES_JS = (REPO_ROOT / "static" / "messages.js").read_text(encoding="utf-8")

_NODE = subprocess.run(["which", "node"], capture_output=True, text=True)
pytestmark = pytest.mark.skipif(
    not _NODE.stdout.strip(), reason="node is required for the JS behaviour harness"
)

# The busy-control allowlist the intercept is expected to honour.  /subgoal is
# part of it: the point of #9472 is that criteria can be appended to an active
# goal WHILE the agent is running, so the command must not be queued as a
# plain message.
BUSY_CONTROL_COMMANDS = ("steer", "interrupt", "queue", "terminal", "goal", "subgoal", "yolo", "stop")


def _busy_branch_source() -> str:
    """Extract the real busy branch of send() from static/messages.js.

    The branch starts at the ``if(S.busy||compressionRunning){`` guard and ends
    at the matching closing brace, so the harness executes the production
    code rather than a copy of it.
    """
    send_idx = MESSAGES_JS.find("async function send(")
    assert send_idx >= 0, "send() not found in messages.js"
    busy_start = MESSAGES_JS.find("if(S.busy||compressionRunning){", send_idx)
    assert busy_start >= 0, "busy branch not found in send()"
    depth = 0
    for i in range(busy_start, len(MESSAGES_JS)):
        if MESSAGES_JS[i] == "{":
            depth += 1
        elif MESSAGES_JS[i] == "}":
            depth -= 1
            if depth == 0:
                return MESSAGES_JS[busy_start : i + 1]
    raise AssertionError("unbalanced braces while extracting the busy branch")


def _busy_intercept_source() -> str:
    """Extract the busy-path slash intercept block from the real send()."""
    start = MESSAGES_JS.find("if(text.startsWith('/')&&!literalSlash){", MESSAGES_JS.find("async function send("))
    assert start >= 0, "busy slash intercept block not found in send()"
    depth = 0
    for i in range(start, len(MESSAGES_JS)):
        if MESSAGES_JS[i] == "{":
            depth += 1
        elif MESSAGES_JS[i] == "}":
            depth -= 1
            if depth == 0:
                return MESSAGES_JS[start : i + 1]
    raise AssertionError("unbalanced braces while extracting the busy intercept block")


def _parse_command_source() -> str:
    """Extract the real parseCommand() from static/commands.js."""
    start = COMMANDS_JS.find("function parseCommand(")
    assert start >= 0, "parseCommand() not found in commands.js"
    end = COMMANDS_JS.find("\n}\n", start)
    assert end > start, "parseCommand() body not found"
    return COMMANDS_JS[start : end + 3]


def _run_busy_branch(composer_text: str, busy_commands: list[str]) -> list:
    """Run the real send() busy branch with `composer_text` in the composer.

    `busy_commands` names the commands registered in COMMANDS; each gets a spy
    handler so the test can observe whether the intercept dispatched to it.
    Returns the observed event log.
    """
    busy_branch = _busy_branch_source()
    parse_command = _parse_command_source()
    commands_payload = json.dumps(
        [
            {
                "name": name,
                "description": name,
                "category": "tools",
                "aliases": [],
                "args_hint": "",
                "subcommands": [],
                "cli_only": False,
                "gateway_only": False,
            }
            for name in busy_commands
        ]
    )
    # Build the JS harness as a dict of named literals so no placeholder can
    # collide with the production sources we inject.
    script = textwrap.dedent(
        """
        const vm = require('vm');
        const events = [];
        const LITERALS = __LITERALS__;
        const ctx = {
          console,
          LITERALS: __LITERALS__,
          window: {},
          events,
          localStorage: { getItem(){return null;}, setItem(){}, removeItem(){} },
          t: (key) => key,
          api: async (path) => {
            if (path === '/api/commands') return { commands: LITERALS.commandsPayload };
            if (path === '/api/commands/bundles') return { bundles: [] };
            if (path === '/api/skills') return { skills: [] };
            throw new Error('unexpected api path: ' + path);
          },
        };
        vm.createContext(ctx);

        // Real parseCommand() from static/commands.js.
        vm.runInContext(LITERALS.parseCommandSrc, ctx);

        // Real COMMANDS registry shape from static/commands.js: every entry
        // gets a spy handler so the harness observes which one the intercept
        // dispatches to.
        vm.runInContext(
          'const COMMANDS = LITERALS.commandsPayload.map(c => ({' +
          "name: c.name," +
          "fn: async (args) => { events.push({type:'command', name:c.name, args:String(args||'')}); }," +
          '}));',
          ctx
        );

        // App state + stubs the busy branch actually touches.
        vm.runInContext(
          'globalThis.S = {' +
          "busy: true," +
          "session: { session_id: 'sid-1', profile: 'default' }," +
          "activeStreamId: 'stream-1'," +
          "pendingFiles: []," +
          "messages: []," +
          "activeProfile: 'default'," +
          '};' +
          'let composer = LITERALS.composerText;' +
          'globalThis.__S = S;' +
          "window._defaultMessageMode = 'queue';" +
          'globalThis.$ = (id) => ({' +
          'get value() { return composer; },' +
          'set value(v) { composer = v; },' +
          "style: {}, classList: { add(){}, remove(){}, toggle(){} }," +
          "textContent: '', focus(){}," +
          '});' +
          "globalThis.autoResize = () => { events.push({type:'autoResize'}); };" +
          'globalThis.renderMessages = () => {};' +
          "globalThis.showToast = (msg) => { events.push({type:'toast', msg:String(msg)}); };" +
          'globalThis.queueSessionMessage = (sid, entry) => {' +
          "events.push({type:'queued', sid:sid, text:String(entry && entry.text || '')});" +
          '};' +
          'globalThis.updateQueueBadge = () => {};' +
          'globalThis._clearComposerAfterQueuedSelectionSend = () => {};' +
          'globalThis.renderTray = () => {};' +
          "globalThis.cancelStream = async () => { events.push({type:'cancelStream'}); return true; };" +
          'globalThis.newSession = async () => {};' +
          'globalThis._composerTextWithPendingSelections = () => composer;' +
          'globalThis._chatPayloadModelState = () => ({model:null, model_provider:null});' +
          'globalThis.isCompressionUiRunning = () => false;' +
          'globalThis._clearStaleBusyStateBeforeSend = () => {};' +
          "globalThis._trySteer = async (text) => { events.push({type:'steer', text:String(text)}); };" +
          'globalThis._normalizeGoalContinuationId = (v) => v;' +
          'globalThis.literalSlash = false;',
          ctx
        );

        // The REAL busy branch of send(), executed as a function so `text`
        // and `literalSlash` are its parameters.
        vm.runInContext(
          'const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;' +
          'globalThis.__runBusyBranch = new AsyncFunction("text", "literalSlash", "_goalContinuationId", LITERALS.busyBranchSrc);',
          ctx
        );

        (async () => {
          try {
            await vm.runInContext('globalThis.__runBusyBranch(LITERALS.composerText, false, null)', ctx);
          } catch (e) {
            events.push({type:'error', msg:String(e && e.message || e)});
          }
          process.stdout.write(JSON.stringify(events));
        })().catch(err => {
          console.error(err && err.stack || err);
          process.exit(1);
        });
        """
    )
    literals = {
        "commandsPayload": json.loads(commands_payload),
        "composerText": composer_text,
        "parseCommandSrc": parse_command,
        "busyBranchSrc": busy_branch,
    }
    script = script.replace("__LITERALS__", json.dumps(literals))
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed: {proc.stderr}")
    return json.loads(proc.stdout)


class TestSubgoalBusyIntercept:
    """/subgoal must be intercepted while the agent is running."""

    def test_subgoal_is_intercepted_and_dispatched_to_its_handler(self):
        events = _run_busy_branch("/subgoal add type hints", list(BUSY_CONTROL_COMMANDS))
        commands = [e for e in events if e.get("type") == "command"]
        assert commands, f"no command handler was invoked: {events}"
        assert commands[0]["name"] == "subgoal", (
            f"/subgoal must dispatch to the subgoal handler while busy: {events}"
        )
        assert commands[0]["args"] == "add type hints", (
            f"the subgoal handler must receive the parsed arguments: {events}"
        )

    def test_subgoal_is_not_queued_as_a_plain_message(self):
        events = _run_busy_branch("/subgoal add type hints", list(BUSY_CONTROL_COMMANDS))
        queued = [e for e in events if e.get("type") == "queued"]
        assert not queued, f"/subgoal must bypass the busy queue entirely: {events}"

    def test_subgoal_clears_the_composer_before_dispatching(self):
        events = _run_busy_branch("/subgoal add type hints", list(BUSY_CONTROL_COMMANDS))
        assert any(e.get("type") == "autoResize" for e in events), (
            f"the intercept must clear the composer before awaiting the handler: {events}"
        )

    def test_subgoal_does_not_fall_into_the_steer_path(self):
        """A /subgoal must not be swallowed by the steer fallback."""
        events = _run_busy_branch("/subgoal add type hints", list(BUSY_CONTROL_COMMANDS))
        assert not [e for e in events if e.get("type") == "steer"], (
            f"/subgoal must not be routed into the steer path: {events}"
        )


class TestOtherBusyControlCommandsStillIntercept:
    """The pre-existing busy-control commands must not regress."""

    @pytest.mark.parametrize("name", [c for c in BUSY_CONTROL_COMMANDS if c != "subgoal"])
    def test_busy_control_command_is_intercepted(self, name):
        events = _run_busy_branch(f"/{name} payload", list(BUSY_CONTROL_COMMANDS))
        commands = [e for e in events if e.get("type") == "command"]
        assert commands, f"/{name} must be intercepted while busy: {events}"
        assert commands[0]["name"] == name, f"/{name} must dispatch to its own handler: {events}"
        assert not [e for e in events if e.get("type") == "queued"], (
            f"/{name} must not fall through to the busy queue: {events}"
        )


class TestPlainTextStillUsesBusyRouting:
    """Ordinary text must keep following the configured busy mode."""

    def test_plain_text_is_not_intercepted(self):
        events = _run_busy_branch("hello there", list(BUSY_CONTROL_COMMANDS))
        commands = [e for e in events if e.get("type") == "command"]
        assert not commands, f"plain text must not dispatch to a slash command handler: {events}"

    def test_plain_text_is_queued_under_queue_mode(self):
        events = _run_busy_branch("hello there", list(BUSY_CONTROL_COMMANDS))
        queued = [e for e in events if e.get("type") == "queued"]
        assert queued, f"plain text must be queued while busy: {events}"
        assert queued[0]["text"] == "hello there", (
            f"the queued entry must carry the original text: {events}"
        )

    def test_unknown_slash_command_is_not_intercepted(self):
        """A slash command outside the allowlist keeps the old behaviour."""
        events = _run_busy_branch("/not-a-busy-command hello", list(BUSY_CONTROL_COMMANDS))
        commands = [e for e in events if e.get("type") == "command"]
        assert not commands, f"unknown slash commands must not be intercepted: {events}"


class TestInterceptOrdering:
    """The intercept must stay ahead of the defaultMessageMode routing."""

    def test_intercept_precedes_default_message_mode_routing(self):
        send_idx = MESSAGES_JS.find("async function send(")
        assert send_idx >= 0
        busy_start = MESSAGES_JS.find("S.busy||compressionRunning", send_idx)
        assert busy_start >= 0
        intercept_idx = MESSAGES_JS.find("if(text.startsWith('/')&&!literalSlash){", busy_start)
        busymode_idx = MESSAGES_JS.find("const defaultMessageMode=", busy_start)
        assert intercept_idx >= 0
        assert busymode_idx >= 0
        assert intercept_idx < busymode_idx, (
            "the busy slash intercept must run before the defaultMessageMode routing"
        )

    def test_intercept_block_contains_the_subgoal_handler_dispatch(self):
        intercept = _busy_intercept_source()
        assert "_bc.fn(_pc.args)" in intercept, (
            "the intercept must dispatch through the command handler"
        )
        assert "'subgoal'" in intercept, (
            "the busy intercept allowlist must include /subgoal"
        )


# --- Round 6: client-side review findings on cmdSubgoal -------------------


def _cmd_subgoal_source() -> str:
    """Extract the real cmdSubgoal() from static/commands.js."""
    start = COMMANDS_JS.find("async function cmdSubgoal(")
    assert start >= 0, "cmdSubgoal() not found in commands.js"
    brace = COMMANDS_JS.find("{", start)
    depth = 0
    for i in range(brace, len(COMMANDS_JS)):
        if COMMANDS_JS[i] == "{":
            depth += 1
        elif COMMANDS_JS[i] == "}":
            depth -= 1
            if depth == 0:
                return COMMANDS_JS[start : i + 1]
    raise AssertionError("unbalanced braces while extracting cmdSubgoal()")


def _run_cmd_subgoal(driver: str) -> dict:
    """Execute the real cmdSubgoal() against stubbed globals and return its effects."""
    js = (
        "const S = { session: {session_id:'sid-1'}, messages: [], activeProfile:'default' };\n"
        "const toasts = [];\n"
        "let api = async () => ({});\n"
        "let t = (k, ...a) => k;\n"
        "const showToast = (m) => toasts.push(m);\n"
        "const renderMessages = () => {};\n"
        "const newSession = async () => {};\n"
        + _cmd_subgoal_source()
        + "\n(async () => {\n"
        + driver
        + "\n  console.log(JSON.stringify({messages: S.messages, toasts}));\n"
        "})().catch((e) => { console.error((e && e.stack) || e); process.exit(1); });\n"
    )
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_cmd_subgoal_paints_its_reply_in_the_originating_chat():
    """Control: the normal path still renders the reply into the current chat."""
    result = _run_cmd_subgoal(
        "  api = async () => ({message:'Added subgoal 1: a criterion',"
        " message_key:'subgoal_added', message_args:[1,'a criterion']});\n"
        "  await cmdSubgoal('a criterion');"
    )
    assert len(result["messages"]) == 1
    assert "Added subgoal 1" in result["messages"][0]["content"]


def test_cmd_subgoal_drops_reply_after_chat_switch():
    """A reply that lands after the user switched chats must not appear in the new one."""
    result = _run_cmd_subgoal(
        "  let resolveApi;\n"
        "  api = () => new Promise((res) => { resolveApi = res; });\n"
        "  const pending = cmdSubgoal('a criterion');\n"
        "  S.session = {session_id:'sid-2'};\n"
        "  resolveApi({message:'Added subgoal 1: a criterion', message_key:'subgoal_added', message_args:[1,'a criterion']});\n"
        "  await pending;"
    )
    assert result["messages"] == []
    assert result["toasts"] == []


def test_cmd_subgoal_error_uses_translated_body_message():
    """Failures show the translated prose, not the machine error code."""
    result = _run_cmd_subgoal(
        "  api = async () => {\n"
        "    const e = new Error('no_goal');\n"
        "    e.body = JSON.stringify({ok:false, error:'no_goal',"
        " message:'No active goal. Set one with /goal <text>.', message_key:'goal_no_goal'});\n"
        "    throw e;\n"
        "  };\n"
        "  t = (k) => (k === 'goal_no_goal' ? '没有进行中的目标。请先用 /goal <text> 设置。' : k);\n"
        "  await cmdSubgoal('a criterion');"
    )
    assert len(result["messages"]) == 1
    content = result["messages"][0]["content"]
    assert "没有进行中的目标" in content
    assert "no_goal" not in content


def test_cmd_subgoal_error_also_respects_chat_switch():
    """A failure landing after a chat switch is dropped the same way a success is."""
    result = _run_cmd_subgoal(
        "  let rejectApi;\n"
        "  api = () => new Promise((_res, rej) => { rejectApi = rej; });\n"
        "  const pending = cmdSubgoal('a criterion');\n"
        "  S.session = {session_id:'sid-2'};\n"
        "  const e = new Error('no_goal'); e.body = '{}';\n"
        "  rejectApi(e);\n"
        "  await pending;"
    )
    assert result["messages"] == []
