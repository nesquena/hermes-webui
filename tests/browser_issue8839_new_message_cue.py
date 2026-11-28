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


def _pill(page) -> dict:
    return page.evaluate(
        """() => {
          const pill = document.getElementById('scrollToBottomBtn');
          const label = pill && pill.querySelector('.session-jump-btn__text');
          const style = pill ? getComputedStyle(pill) : null;
          return {
            visible: typeof _newMessageCueVisible === 'boolean' ? _newMessageCueVisible : null,
            text: label ? label.textContent : null,
            display: style ? style.display : null,
            newMessageClass: pill ? pill.classList.contains('scroll-to-bottom-btn--new-message') : null,
          };
        }"""
    )


_VIRT_STATE_JS = """
({virtualized}) => {
  const c = document.getElementById('messages');
  window._autoScrollFollow = false;
  window._virtualizeTranscript = virtualized;
  window._scrollPinned = true;
  window._messageUserUnpinned = false;
  c.scrollTop = c.scrollHeight; // the reader sits at the tail before the jump
  renderMessages({preserveScroll: true});
  return {
    rows: c.querySelectorAll('[data-msg-idx]').length,
    scrollHeight: c.scrollHeight,
    virtualizeFlag: window._virtualizeTranscript,
  };
}
"""


def _cell_virtualization_state(page, virtualized: bool) -> dict:
    state = page.evaluate(_VIRT_STATE_JS, {"virtualized": virtualized})
    page.wait_for_timeout(250)
    state = page.evaluate(
        """() => {
          const c = document.getElementById('messages');
          return {
            rows: c.querySelectorAll('[data-msg-idx]').length,
            scrollHeight: c.scrollHeight,
            flag: window._virtualizeTranscript,
          };
        }"""
    )
    if state["flag"] is not virtualized:
        # A late boot/settings write flipped the flag; re-assert once.
        state = page.evaluate(_VIRT_STATE_JS, {"virtualized": virtualized})
        page.wait_for_timeout(250)
        state = page.evaluate(
            """() => {
              const c = document.getElementById('messages');
              return {
                rows: c.querySelectorAll('[data-msg-idx]').length,
                scrollHeight: c.scrollHeight,
                flag: window._virtualizeTranscript,
              };
            }"""
        )
    return state


def _jump_probe(page, via_full_path: bool) -> dict:
    """Far search jump from the tail: the exact #8839 reproduction shape."""
    return page.evaluate(
        """async ({viaFullPath}) => {
          const c = document.getElementById('messages');
          // Clean slate: drop any leftover cue from an earlier probe and put the
          // reader back at the tail — the #8839 setup ("the reader is back at the
          // tail, then a far hit is selected"). scrollToBottom() also
          // re-baselines the tail fingerprint.
          if (typeof _cancelBottomSettle === 'function') _cancelBottomSettle();
          if (typeof scrollToBottom === 'function') scrollToBottom();
          c.scrollTop = c.scrollHeight;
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
            newMessageVisible: typeof _newMessageCueVisible === 'boolean' ? _newMessageCueVisible : null,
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
    """Real content arrives while the reader is scrolled up: cue must show.

    The scroll-up gets two frames to settle (the app's own re-window/settle runs
    there), then the snapshot -> push -> render run as ONE synchronous block so
    nothing can interleave between the baseline and the decision. The cue
    decision is synchronous, so the pill read right after the render is the true
    post-decision state.
    """
    return page.evaluate(
        """async () => {
          const c = document.getElementById('messages');
          _scrollPinned = false;
          _messageUserUnpinned = true;
          const up = () => Math.floor(Math.max(0, c.scrollHeight - c.clientHeight) * 0.25);
          c.scrollTop = up();
          await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
          if (c.scrollHeight - c.scrollTop - c.clientHeight < 250) c.scrollTop = up();
          const distanceBefore = c.scrollHeight - c.scrollTop - c.clientHeight;
          const snap = _captureMessageScrollSnapshot();
          S.messages.push({role: 'assistant', content: 'Real reply arriving while the reader is scrolled up.'});
          renderMessages({preserveScroll: true});
          const pill = document.getElementById('scrollToBottomBtn');
          const label = pill && pill.querySelector('.session-jump-btn__text');
          return {
            distanceBefore,
            newMessageVisible: _newMessageCueVisible,
            pillText: label ? label.textContent : null,
            pillDisplay: pill ? getComputedStyle(pill).display : null,
            snapBottom: snap ? snap.bottom : null,
          };
        }"""
    )


def _pinned_append_probe(page) -> dict:
    """Real content arrives while pinned at the tail: cue must stay hidden."""
    return page.evaluate(
        """() => {
          const c = document.getElementById('messages');
          if (typeof scrollToBottom === 'function') scrollToBottom();
          _scrollPinned = true;
          _messageUserUnpinned = false;
          S.messages.push({role: 'assistant', content: 'Reply while pinned at the tail.'});
          renderMessages({preserveScroll: true});
          const pill = document.getElementById('scrollToBottomBtn');
          const label = pill && pill.querySelector('.session-jump-btn__text');
          return {
            newMessageVisible: _newMessageCueVisible,
            pillText: label ? label.textContent : null,
            pillDisplay: pill ? getComputedStyle(pill).display : null,
            scrollTop: c.scrollTop,
            distance: c.scrollHeight - c.scrollTop - c.clientHeight,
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
    # The boot settings load writes window._virtualizeTranscript (boot.js); it
    # must settle BEFORE the probe sets the cell's mode or it silently reverts.
    page.wait_for_function("() => typeof S !== 'undefined' && S._bootReady === true", timeout=20000)
    page.evaluate(_IMPORT_AND_LOAD_JS, {"messages": _long_transcript_messages(), "lastText": LAST_TEXT})
    virt_state = _cell_virtualization_state(page, virtualized)

    # Content controls run FIRST, on a clean transcript: a jump can leave a
    # residual cue on a build that still has the bug (that residue is the bug
    # itself, not evidence about the append path), and it would poison the
    # append observation.
    unpinned_append = _unpinned_append_probe(page)
    pinned_append = _pinned_append_probe(page)
    cheap_jump = _jump_probe(page, via_full_path=False)
    outline_jump = _jump_probe(page, via_full_path=True)
    pill_now = _pill(page)

    out = {
        "label": label,
        "virtualized": virtualized,
        "viewport": viewport,
        "virtState": virt_state,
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
                if cell["virtualized"] and cell["virtState"]["rows"] >= 120:
                    print(
                        f"FAIL {label_}: virtualization did not engage before the jump "
                        f"({cell['virtState']['rows']} rows)",
                        flush=True,
                    )
                    ok = False
                if not cell["virtualized"] and cell["virtState"]["rows"] != 120:
                    print(
                        f"FAIL {label_}: full-render control rendered {cell['virtState']['rows']} rows",
                        flush=True,
                    )
                    ok = False
            unpinned = cell["unpinnedAppend"]
            if unpinned["distanceBefore"] <= 250 or (unpinned["snapBottom"] or 0) <= 250:
                print(
                    f"FAIL {label_}/unpinnedAppend: probe precondition lost — reader was not "
                    f"scrolled up ({unpinned})",
                    flush=True,
                )
                ok = False
            if unpinned["pillText"] != "New message":
                print(
                    f"FAIL {label_}/unpinnedAppend: real reply under unpinned reader "
                    f"showed {unpinned['pillText']!r}",
                    flush=True,
                )
                ok = False
            pinned = cell["pinnedAppend"]
            if pinned["pillText"] == "New message":
                print(f"FAIL {label_}/pinnedAppend: pinned follow showed 'New message'", flush=True)
                ok = False
            if pinned["distance"] > 120:
                print(
                    f"FAIL {label_}/pinnedAppend: pinned follow did not stay at the tail "
                    f"(distance {pinned['distance']})",
                    flush=True,
                )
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