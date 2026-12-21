"""The slash/path suggestion list closes when focus leaves the composer.

Only ``#msg`` drives ``#cmdDropdown`` (arrow keys, Tab, Enter, Escape), but nothing
closed the list when focus left the composer: clicking the transcript or the sidebar
left it floating over the page, and a later Enter back in the composer picked the
stale highlighted row. The composer's ``blur`` now closes the list and records the
dismissal (#8050), so a slash-command loader that lands afterwards cannot re-open it;
the next edit clears the dismissal as usual.

The list stays open when focus leaves because the window lost focus (switching apps or
tabs) or when the press landed on the list itself (its scrollbar); picking a row never
blurs the composer because the row's mousedown is prevented.

These tests run the real ``static/commands.js`` plus the real ``blur`` handler extracted
from ``static/boot.js`` in a ``vm`` context with a minimal DOM stub.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMMANDS_JS = (ROOT / "static" / "commands.js").read_text(encoding="utf-8")
BOOT_JS = (ROOT / "static" / "boot.js").read_text(encoding="utf-8")


def _blur_handler_source() -> str:
    start = BOOT_JS.index("$('msg').addEventListener('blur',")
    end = BOOT_JS.index("\n});", start) + len("\n});")
    return BOOT_JS[start:end]


def _run(script_body: str) -> dict:
    script = textwrap.dedent(
        f"""
        const vm = require('vm');
        const mkEl = () => {{
          const set = new Set();
          let html = '';
          const listeners = {{}};
          return {{
            className: '', dataset: {{}}, style: {{}}, children: [], value: '', hovered: false,
            get innerHTML() {{ return html; }},
            set innerHTML(v) {{ html = v; this.children = []; }},
            classList: {{ add: (c) => set.add(c), remove: (c) => set.delete(c), contains: (c) => set.has(c) }},
            appendChild(c) {{ this.children.push(c); }},
            querySelectorAll() {{ return this.children; }},
            matches(sel) {{ return sel === ':hover' && this.hovered; }},
            addEventListener(type, fn) {{ (listeners[type] = listeners[type] || []).push(fn); }},
            fire(type) {{ (listeners[type] || []).forEach((fn) => fn({{ type }})); }},
            focus() {{}}, setSelectionRange() {{}}, dispatchEvent() {{}}, scrollIntoView() {{}},
          }};
        }};
        const msg = mkEl();
        const dd = mkEl();
        let windowFocused = true;
        const held = [];
        const ctx = {{
          console, setTimeout, clearTimeout,
          localStorage: {{ getItem() {{ return null; }}, setItem() {{}}, removeItem() {{}} }},
          t: (key) => key,
          esc: (s) => String(s == null ? '' : s),
          document: {{ createElement: mkEl, hasFocus: () => windowFocused }},
          $: (id) => (id === 'msg' ? msg : id === 'cmdDropdown' ? dd : null),
          api: async (path) => {{
            if (path === '/api/skills') {{
              await new Promise((resolve) => held.push(resolve));
              return {{ skills: [{{ name: 'help-desk', description: 'A skill' }}] }};
            }}
            if (path === '/api/commands') return {{ commands: [] }};
            if (path === '/api/commands/bundles') return {{ bundles: [] }};
            throw new Error('unexpected api path: ' + path);
          }},
          __msg: msg, __dd: dd,
          __windowFocused: (on) => {{ windowFocused = !!on; }},
          __release: () => held.splice(0).forEach((resolve) => resolve()),
        }};
        // commands.js exports steer state onto `window` at top level and its
        // delete-filter IIFE touches document.addEventListener when
        // renderMessages isn't on window yet; a bare vm realm has neither.
        ctx.window=ctx;
        ctx.document.addEventListener=ctx.document.addEventListener||(()=>{{}});
        ctx.document.getElementById=ctx.document.getElementById||(()=>null);
        vm.createContext(ctx);
        vm.runInContext({json.dumps(COMMANDS_JS)}, ctx);
        vm.runInContext({json.dumps(_blur_handler_source())}, ctx);
        (async () => {{
          const result = await vm.runInContext(`(async () => {{ {script_body} }})()`, ctx);
          process.stdout.write(JSON.stringify(result));
        }})().catch((err) => {{ console.error(err && err.stack || err); process.exit(1); }});
        """
    )
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as handle:
        handle.write(script)
        path = Path(handle.name)
    try:
        proc = subprocess.run(["node", str(path)], capture_output=True, text=True)
    finally:
        path.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise RuntimeError(f"node harness failed (exit {proc.returncode}):\n{proc.stderr}")
    return json.loads(proc.stdout)


_OPEN = """
    await loadBundleCommands(true);
    await loadAgentCommandMetadata(true);
    __msg.value = '/he';
    showCmdDropdown(await getSlashAutocompleteMatches('/he'));
    ensureSkillCommandsLoadedForAutocomplete();
    const openBefore = __dd.classList.contains('open');
"""
_TICK = "await new Promise((r) => setTimeout(r, 20));"


def test_blur_closes_the_list_and_a_late_loader_does_not_reopen_it():
    result = _run(
        f"""
        {_OPEN}
        __msg.fire('blur');
        const openAfterBlur = __dd.classList.contains('open');
        __release();
        {_TICK}
        return {{ openBefore, openAfterBlur, openAfterLateLoad: __dd.classList.contains('open'), value: __msg.value }};
        """
    )
    assert result["openBefore"] is True
    assert result["openAfterBlur"] is False, "focus left the composer but its slash list stayed open"
    assert result["openAfterLateLoad"] is False, "a loader landing after the blur re-opened the slash list"
    assert result["value"] == "/he", "closing the list must not touch the draft"


def test_an_edit_after_returning_reopens_the_list():
    result = _run(
        f"""
        {_OPEN}
        __msg.fire('blur');
        // boot.js's input handler: an edit clears the dismissal, then looks up matches again.
        __msg.value = '/hel';
        clearSlashDropdownDismissed();
        refreshSlashCommandDropdown();
        {_TICK}
        return {{ open: __dd.classList.contains('open') }};
        """
    )
    assert result["open"] is True


def test_window_switch_keeps_the_list_open():
    result = _run(
        f"""
        {_OPEN}
        __windowFocused(false);
        __msg.fire('blur');
        return {{ open: __dd.classList.contains('open') }};
        """
    )
    assert result["open"] is True, "switching windows must not close the list (focus returns to the composer)"


def test_press_on_the_list_itself_keeps_it_open():
    result = _run(
        f"""
        {_OPEN}
        __dd.hovered = true;
        __msg.fire('blur');
        return {{ open: __dd.classList.contains('open') }};
        """
    )
    assert result["open"] is True, "pressing the list's scrollbar must not close the list"
