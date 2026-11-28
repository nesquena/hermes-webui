#!/usr/bin/env python3
"""Real-browser acceptance for #8839: the scroll pill must not read "New
message" when a render only mounted old history (transcript virtualization on,
far jump), and must still read "New message" when real content arrives under
an unpinned reader.

Run against the worktree's live static/ui.js (the runner swaps in the master
file for the control run). Cells: virtualization on/off x desktop 1440x900 /
phone 390x844. Per cell:

  1. cheap virtualized jump (jumpToTurnQuestion, the function the outline
     panel and content-search dispatch to, after _ensureAllMessagesLoaded),
  2. the full outline path (_jumpToFullSessionMessage),
  3. real content arriving while the reader is scrolled up -> cue must show,
  4. real content arriving while pinned at the tail -> cue must NOT show.

Exit 0 = every assertion passed.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from browser_conversation_lifecycle import (
    _capture_page_errors,
    _start_webui_server,
    _terminate_process,
)

ROOT = Path(__file__).resolve().parent.parent
MESSAGE_PAIRS = 60  # 120 renderable rows: past the 80-row virtualization threshold
LAST_TEXT = f"Answer {MESSAGE_PAIRS}"


def _long_transcript_messages() -> list[dict]:
    messages: list[dict] = []
    for i in range(1, MESSAGE_PAIRS + 1):
        messages.append(
            {
                "role": "user",
                "content": f"Question {i}: " + ("context line for a tall user row. " * 8),
            }
        )
        messages.append(
            {
                "role": "assistant",
                "content": f"Answer {i}: "
                + ("A fairly long answer paragraph so every row is tall enough to scroll. " * 8),
            }
        )
    return messages


_IMPORT_AND_LOAD_JS = """
async ({messages, lastText}) => {
  const response = await fetch('/api/session/import', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({title: 'Issue 8839 cue browser proof', messages}),
  });
  const data = await response.json();
  if (!response.ok || !data.session || !data.session.session_id) {
    throw new Error('session import failed: ' + JSON.stringify(data));
  }
  const sid = data.session.session_id;
  await loadSession(sid);
  const full = await fetch(
    '/api/session?session_id=' + encodeURIComponent(sid) + '&messages=1&resolve_model=0&msg_limit=all'
  ).then((r) => r.json());
  if (full && full.session && Array.isArray(full.session.messages) && full.session.messages.length) {
    S.messages = full.session.messages;
  }
  renderMessages({preserveScroll: false});
  await new Promise((resolve, reject) => {
    const deadline = Date.now() + 15000;
    const check = () => {
      const text = (document.querySelector('#msgInner') || {}).innerText || '';
      if (text.includes(lastText)) return resolve();
      if (Date.now() >= deadline) return reject(new Error('loaded session never rendered'));
      setTimeout(check, 50);
    };
    check();
  });
  return sid;
}
"""


def _set_virtualization(page, on: bool) -> None:
    page.evaluate(
        """({on}) => {
          window._autoScrollFollow = false;
          window._virtualizeTranscript = on;
          window._scrollPinned = true;
          window._messageUserUnpinned = false;
          renderMessages({preserveScroll: true});
        }""",
        {"on": on},
    )
    page.wait_for_timeout(400)


def _pill(page) -> dict:
    return page.evaluate(
        """() => {
          const pill = document.getElementById('scrollToBottomBtn');
          const label = pill && pill.querySelector('.session-jump-btn__text');
          const style = pill ? getComputedStyle(pill) : null;
          return {
            visible: typeof window._newMessageCueVisible === 'boolean' ? window._newMessageCueVisible : null,
            text: label ? label.textContent : null,
            display: style ? style.display : null,
            newMessageClass: pill ? pill.classList.contains('scroll-to-bottom-btn--new-message') : null,
          };
        }"""
    )


def _jump_probe(page, via_full_path: bool) -> dict:
    """Far search jump from the tail: the exact #8839 reproduction shape."""
    return page.evaluate(
        """async ({viaFullPath}) => {
          const c = document.getElementById('messages');
          c.scrollTop = c.scrollHeight;
          window._scrollPinned = true;
          window._messageUserUnpinned = false;
          const sid = S.session.session_id;
          if (typeof _ensureAllMessagesLoaded === 'function') await _ensureAllMessagesLoaded();
          if (viaFullPath) {
            if (typeof _jumpToFullSessionMessage !== 'function') throw new Error('no _jumpToFullSessionMessage');
            // The outline hit carries the search generation it was stamped
            // with; pin ours to that value so the jump is not superseded.
            window._sessionSearchJumpGen = 1;
            await _jumpToFullSessionMessage(0, sid, 'Question 1:', 1);
          } else {
            if (typeof jumpToTurnQuestion !== 'function') throw new Error('no jumpToTurnQuestion');
            await jumpToTurnQuestion(0, -1, {});
          }
          await new Promise((r) => setTimeout(r, 1800));
          const pill = document.getElementById('scrollToBottomBtn');
          const label = pill && pill.querySelector('.session-jump-btn__text');
          return {
            newMessageVisible: typeof window._newMessageCueVisible === 'boolean' ? window._newMessageCueVisible : null,
            pillText: label ? label.textContent : null,
            pillDisplay: pill ? getComputedStyle(pill).display : null,
            scrollTop: c.scrollTop,
            scrollHeight: c.scrollHeight,
            rowCount: c.querySelectorAll('[data-msg-idx]').length,
          };
        }""",
        {"viaFullPath": via_full_path},
    )


def _unpinned_append_probe(page) -> dict:
    """Real content arrives while the reader is scrolled up: cue must show."""
    return page.evaluate(
        """async () => {
          const c = document.getElementById('messages');
          const maxTop = Math.max(0, c.scrollHeight - c.clientHeight);
          c.scrollTop = Math.floor(maxTop * 0.2);
          window._scrollPinned = false;
          window._messageUserUnpinned = true;
          S.messages.push({role: 'assistant', content: 'Real reply arriving while scrolled up.'});
          renderMessages({preserveScroll: true});
          await new Promise((r) => setTimeout(r, 800));
          const pill = document.getElementById('scrollToBottomBtn');
          const label = pill && pill.querySelector('.session-jump-btn__text');
          return {
            newMessageVisible: typeof window._newMessageCueVisible === 'boolean' ? window._newMessageCueVisible : null,
            pillText: label ? label.textContent : null,
            pillDisplay: pill ? getComputedStyle(pill).display : null,
          };
        }"""
    )


def _pinned_append_probe(page) -> dict:
    """Real content arrives while pinned at the tail: cue must stay hidden."""
    return page.evaluate(
        """async () => {
          const c = document.getElementById('messages');
          if (typeof scrollToBottom === 'function') scrollToBottom();
          window._scrollPinned = true;
          window._messageUserUnpinned = false;
          S.messages.push({role: 'assistant', content: 'Reply while pinned.'});
          renderMessages({preserveScroll: true});
          await new Promise((r) => setTimeout(r, 800));
          const pill = document.getElementById('scrollToBottomBtn');
          const label = pill && pill.querySelector('.session-jump-btn__text');
          return {
            newMessageVisible: typeof window._newMessageCueVisible === 'boolean' ? window._newMessageCueVisible : null,
            pillText: label ? label.textContent : null,
            pillDisplay: pill ? getComputedStyle(pill).display : null,
          };
        }"""
    )


def _run_cell(browser, base_url: str, viewport: dict, virtualized: bool, label: str) -> dict:
    context = browser.new_context(base_url=base_url, viewport=viewport)
    page = context.new_page()
    errors = _capture_page_errors(page)
    page.goto(base_url + "/", wait_until="domcontentloaded")
    page.wait_for_selector("#msg", state="visible", timeout=20000)
    page.wait_for_function("() => typeof window._autoScrollFollow === 'boolean'", timeout=20000)
    page.evaluate(_IMPORT_AND_LOAD_JS, {"messages": _long_transcript_messages(), "lastText": LAST_TEXT})
    _set_virtualization(page, virtualized)

    cheap_jump = _jump_probe(page, via_full_path=False)
    outline_jump = _jump_probe(page, via_full_path=True)
    unpinned_append = _unpinned_append_probe(page)
    pinned_append = _pinned_append_probe(page)
    pill_now = _pill(page)

    out = {
        "label": label,
        "virtualized": virtualized,
        "viewport": viewport,
        "cheapJump": cheap_jump,
        "outlineJump": outline_jump,
        "unpinnedAppend": unpinned_append,
        "pinnedAppend": pinned_append,
        "pill": pill_now,
        "pageErrors": list(errors),
    }
    context.close()
    return out


def main() -> int:
    label = os.environ.get("CUE_LABEL", "fix")
    viewports = [
        {"width": 1440, "height": 900, "name": "desktop"},
        {"width": 390, "height": 844, "name": "phone"},
    ]
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SETUP FAIL: playwright is not installed", file=sys.stderr)
        return 2

    repo_root = ROOT
    state_tmp = tempfile.TemporaryDirectory(prefix="hermes-8839-cue-")
    state_dir = Path(state_tmp.name)
    agent_dir = state_dir / "no-agent"
    workspace_dir = state_dir / "workspace"
    agent_dir.mkdir()
    workspace_dir.mkdir()
    (agent_dir / "run_agent.py").write_text('"""Test-only agent stub."""\n', encoding="utf-8")

    env = os.environ.copy()
    for key in list(env):
        if key.endswith("_API_KEY"):
            env.pop(key, None)
    for key in (
        "API_SERVER_KEY",
        "HERMES_WEBUI_EXTENSION_DIR",
        "HERMES_WEBUI_EXTENSION_MANIFEST",
    ):
        env.pop(key, None)
    env.update({
        "HERMES_WEBUI_HOST": "127.0.0.1",
        "HERMES_WEBUI_STATE_DIR": str(state_dir / "webui-state"),
        "HERMES_HOME": str(state_dir / "hermes-home"),
        "HERMES_BASE_HOME": str(state_dir / "hermes-home"),
        "HERMES_CONFIG_PATH": str(state_dir / "hermes-home" / "config.yaml"),
        "HERMES_WEBUI_SKIP_ONBOARDING": "1",
        "HERMES_WEBUI_AGENT_DIR": str(agent_dir),
        "HERMES_WEBUI_DEFAULT_WORKSPACE": str(workspace_dir),
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    })

    proc = log = log_path = playwright = browser = None
    exit_code = 1
    try:
        proc, log, log_path, base_url = _start_webui_server(repo_root, env, state_dir)
        playwright = sync_playwright().start()
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        results = []
        for vp in viewports:
            for virtualized in (True, False):
                cell = _run_cell(
                    browser,
                    base_url,
                    {"width": vp["width"], "height": vp["height"]},
                    virtualized,
                    f"{label}/{vp['name']}/{('virtualized' if virtualized else 'full-render')}",
                )
                results.append(cell)
                print(json.dumps(cell, ensure_ascii=False), flush=True)

        # ── assertions (per matrix cell) ──────────────────────────────
        ok = True
        for cell in results:
            label_ = cell["label"]
            if cell["pageErrors"]:
                print(f"FAIL {label_}: page errors {cell['pageErrors']}", flush=True)
                ok = False
                continue
            for probe_name in ("cheapJump", "outlineJump"):
                probe = cell[probe_name]
                if probe["pillText"] != "End":
                    print(
                        f"FAIL {label_}/{probe_name}: far jump ended on {probe['pillText']!r} "
                        f"(cueVisible={probe['newMessageVisible']})",
                        flush=True,
                    )
                    ok = False
                elif probe["rowCount"] == 120:
                    print(f"FAIL {label_}/{probe_name}: probe never exercised a virtualization window", flush=True)
                    ok = False
            unpinned = cell["unpinnedAppend"]
            if unpinned["pillText"] != "New message":
                print(
                    f"FAIL {label_}/{cell['label']}/unpinnedAppend: real reply under unpinned reader "
                    f"showed {unpinned['pillText']!r}",
                    flush=True,
                )
                ok = False
            pinned = cell["pinnedAppend"]
            if pinned["pillText"] == "New message":
                print(f"FAIL {label_}/{cell['label']}/pinnedAppend: pinned follow showed a cue", flush=True)
                ok = False
        if not ok:
            return 1
        print(f"\nISSUE 8839 CUE GATE PASSED ({label})", flush=True)
        exit_code = 0
        return 0
    finally:
        if browser is not None:
            browser.close()
        if playwright is not None:
            playwright.stop()
        _terminate_process(proc)
        state_tmp.cleanup()


if __name__ == "__main__":
    sys.exit(main())