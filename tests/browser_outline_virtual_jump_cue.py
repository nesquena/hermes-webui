#!/usr/bin/env python3
"""Real-page proof for outline jumps outside the virtual window (#9623).

The outline jump path must land on the requested message AND leave the
"New message" scroll cue exactly as the reader left it.  Navigating older
history is not a new message: a jump that renders a wider window of existing
history must not manufacture a cue, and a cue that was already visible must be
kept across the whole outline-navigation path (including the mounting path of
``jumpToTurnQuestion``, not only the forced full-render fallback).

This gate boots the REAL WebUI, imports a 160-message conversation through the
public API, loads the complete transcript, and turns transcript virtualization
on through the page.  It then opens the conversation outline and clicks the
real outline buttons for absolute message indices 0 and 60 (user rows).

Scenarios:

  1. ordinary (virtualization on, no pre-existing cue): both targets land
     (target row mounted, viewport intersects it, correct session index and
     text) and the cue stays hidden after each click;
  2. pre-existing-cue control (virtualization on): a visible "New message" cue
     is kept after the jump;
  3. virtualization-off control: the same outline click still lands and the cue
     state stays unchanged.

Exit 0 = proof passed. Non-zero = a real-browser failure; a screenshot and a
snapshot are written to the artifact directory.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

if __package__:  # python -m tests.<gate> (package import); else run as a script from tests/
    from ._browser_child_env import browser_child_env
else:
    from _browser_child_env import browser_child_env
from browser_conversation_lifecycle import (
    _capture_page_errors,
    _start_webui_server,
    _terminate_process,
)

MESSAGE_PAIRS = 80  # 160 renderable messages: past the 80-row virtualization threshold
FIRST_TEXT = "Question 1:"
LAST_TEXT = "Answer 80:"
TARGETS = (0, 60)  # absolute message indices (user rows: pairs 1 and 31)


def _outline_messages() -> list[dict]:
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


def _user_label(raw_idx: int) -> str:
    return f"Question {raw_idx // 2 + 1}:"


_IMPORT_AND_LOAD_JS = """
async ({messages, firstText, lastText}) => {
  const response = await fetch('/api/session/import', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({title: 'Outline virtual jump cue gate', messages}),
  });
  const data = await response.json();
  if (!response.ok || !data.session || !data.session.session_id) {
    throw new Error('session import failed: ' + JSON.stringify(data));
  }
  const sid = data.session.session_id;
  await loadSession(sid);
  // The bounded tail load never mounts the whole 160-message transcript; the
  // product's own full-history path is what the outline jump uses.
  const loaded = await _ensureAllMessagesLoaded();
  if (!loaded) throw new Error('_ensureAllMessagesLoaded() returned false');
  renderMessages({preserveScroll: false});
  await new Promise((resolve, reject) => {
    const deadline = Date.now() + 15000;
    const check = () => {
      const text = (document.querySelector('#msgInner') || {}).innerText || '';
      if (text.includes(lastText)) return resolve();
      if (Date.now() >= deadline) return reject(new Error(
        'loaded session never rendered: msgs=' + ((S.messages || []).length)
        + ' rows=' + document.querySelectorAll('#messages [data-msg-idx]').length
        + ' text=' + text.slice(0, 120).replace(/\\s+/g, ' ')));
      setTimeout(check, 50);
    };
    check();
  });
  return {
    sid,
    count: Array.isArray(S.messages) ? S.messages.length : -1,
    truncated: typeof _messagesTruncated === 'undefined' ? null : !!_messagesTruncated,
    oldestIdx: typeof _oldestIdx === 'undefined' ? null : Number(_oldestIdx),
  };
}
"""

_TAIL_STATE_JS = """
() => {
  const c = document.getElementById('messages');
  const btn = document.getElementById('scrollToBottomBtn');
  return {
    scrollTop: Math.round(c.scrollTop),
    scrollHeight: Math.round(c.scrollHeight),
    clientHeight: c.clientHeight,
    virtualize: typeof window._virtualizeTranscript === 'undefined' ? null : !!window._virtualizeTranscript,
    renderedRows: c.querySelectorAll('[data-msg-idx]').length,
    cue: typeof _newMessageCueVisible === 'undefined' ? null : !!_newMessageCueVisible,
    cueClass: !!btn && btn.classList.contains('scroll-to-bottom-btn--new-message'),
  };
}
"""

_ENABLE_VIRTUALIZATION_JS = """
() => {
  window._autoScrollFollow = false;
  window._virtualizeTranscript = true;
  renderMessages({preserveScroll: true});
  scrollToBottom();
}
"""

_OPEN_OUTLINE_JS = """
() => {
  window._showConversationOutline = true;
  if (typeof applyConversationOutlinePreference === 'function') applyConversationOutlinePreference();
  const toggle = document.getElementById('outlineToggleBtn');
  if (!toggle || toggle.hidden) throw new Error('outline toggle is not available');
  const wrapper = document.getElementById('outlinePanelWrapper');
  if (wrapper && wrapper.hidden) toggle.click();
}
"""

_OUTLINE_STATE_JS = """
() => {
  const wrapper = document.getElementById('outlinePanelWrapper');
  return {
    entries: document.querySelectorAll('#outlinePanel .outline-entry').length,
    wrapperHidden: wrapper ? !!wrapper.hidden : null,
  };
}
"""

_PROBE_JS = """
(rawIdx) => {
  const c = document.getElementById('messages');
  const row = document.getElementById('msg-user-' + rawIdx);
  const cRect = c.getBoundingClientRect();
  const rRect = row ? row.getBoundingClientRect() : null;
  const visible = !!row && row.getClientRects().length > 0
    && rRect.bottom > cRect.top && rRect.top < cRect.bottom;
  const btn = document.getElementById('scrollToBottomBtn');
  const label = btn ? btn.querySelector('.session-jump-btn__text') : null;
  return {
    rawIdx,
    rowSessionIdx: row && row.dataset ? Number(row.dataset.sessionMsgIdx) : null,
    text: row ? (row.innerText || '').replace(/\\s+/g, ' ').slice(0, 160) : null,
    visible,
    cue: typeof _newMessageCueVisible === 'undefined' ? null : !!_newMessageCueVisible,
    cueClass: !!btn && btn.classList.contains('scroll-to-bottom-btn--new-message'),
    cueShown: !!btn && btn.style.display !== 'none',
    cueLabel: label ? (label.textContent || '') : null,
    scrollTop: Math.round(c.scrollTop),
    scrollHeight: Math.round(c.scrollHeight),
    clientHeight: c.clientHeight,
    renderedRows: c.querySelectorAll('[data-msg-idx]').length,
  };
}
"""

_CLEAR_CUE_JS = """
() => {
  if (typeof _clearNewMessageScrollCue === 'function') _clearNewMessageScrollCue();
  scrollToBottom();
}
"""

_SHOW_CUE_JS = """
() => {
  if (typeof _showNewMessageScrollCue !== 'function') throw new Error('_showNewMessageScrollCue missing');
  _showNewMessageScrollCue();
  const btn = document.getElementById('scrollToBottomBtn');
  return {
    cue: !!_newMessageCueVisible,
    cueClass: !!btn && btn.classList.contains('scroll-to-bottom-btn--new-message'),
  };
}
"""

_DISABLE_VIRTUALIZATION_JS = """
() => {
  window._virtualizeTranscript = false;
  renderMessages({preserveScroll: false});
  if (typeof _clearNewMessageScrollCue === 'function') _clearNewMessageScrollCue();
  scrollToBottom();
}
"""


def _probe(page, raw_idx: int) -> dict:
    return page.evaluate(_PROBE_JS, raw_idx)


def _wait_target(page, raw_idx: int, label: str) -> dict:
    page.wait_for_function(
        """(rawIdx) => {
          const c = document.getElementById('messages');
          const row = document.getElementById('msg-user-' + rawIdx);
          if (!row || row.getClientRects().length === 0) return false;
          const cRect = c.getBoundingClientRect();
          const rRect = row.getBoundingClientRect();
          return rRect.bottom > cRect.top && rRect.top < cRect.bottom;
        }""",
        arg=raw_idx,
        timeout=8000,
    )
    page.wait_for_timeout(900)
    probe = _probe(page, raw_idx)
    assert probe["visible"], f"{label}: target row {raw_idx} mounted but not in the viewport ({probe})"
    assert probe["rowSessionIdx"] == raw_idx, (
        f"{label}: target row {raw_idx} carries session index {probe['rowSessionIdx']} ({probe})"
    )
    expected = _user_label(raw_idx)
    assert probe["text"] and expected in probe["text"], (
        f"{label}: target row {raw_idx} text does not contain {expected!r} ({probe})"
    )
    return probe


def _click_outline_entry(page, raw_idx: int) -> None:
    selector = '#outlinePanel .outline-entry[onclick="window._outlineJump(%d)"]' % raw_idx
    entry = page.locator(selector).first
    entry.wait_for(state="attached", timeout=8000)
    entry.click(timeout=8000)


def _assert_cue_unchanged(probe: dict, expected: bool, label: str) -> None:
    state = (
        "a visible 'New message' cue" if expected else "no cue (the jump manufactured one)"
    )
    assert probe["cue"] is expected, f"{label}: expected {state}; cue={probe['cue']} ({probe})"
    assert probe["cueClass"] is expected, (
        f"{label}: expected {state}; cue button class={probe['cueClass']} ({probe})"
    )
    if expected:
        assert probe["cueShown"], f"{label}: pre-existing cue is not shown ({probe})"
        assert probe["cueLabel"] == "New message", (
            f"{label}: cue label changed to {probe['cueLabel']!r} ({probe})"
        )


def _run_scenario(page) -> None:
    info = page.evaluate(
        _IMPORT_AND_LOAD_JS,
        {"messages": _outline_messages(), "firstText": FIRST_TEXT, "lastText": LAST_TEXT},
    )
    assert info["count"] >= 160, f"imported transcript did not load fully: {info}"
    assert info["truncated"] is False and info["oldestIdx"] == 0, f"transcript not fully loaded: {info}"

    page.evaluate(_ENABLE_VIRTUALIZATION_JS)
    page.wait_for_timeout(600)
    tail = page.evaluate(_TAIL_STATE_JS)
    assert tail["virtualize"] is True, f"virtualization did not turn on: {tail}"
    assert tail["renderedRows"] < 160, (
        f"virtualization is not active — all {tail['renderedRows']} rows are mounted ({tail})"
    )
    assert tail["scrollHeight"] - tail["clientHeight"] - tail["scrollTop"] <= 4, (
        f"transcript did not start at the tail: {tail}"
    )
    assert tail["cue"] is False, f"freshly loaded transcript already shows a cue: {tail}"

    page.evaluate(_OPEN_OUTLINE_JS)
    page.wait_for_function(
        "(n) => document.querySelectorAll('#outlinePanel .outline-entry').length === n",
        arg=MESSAGE_PAIRS,
        timeout=8000,
    )
    outline = page.evaluate(_OUTLINE_STATE_JS)
    assert outline["entries"] == MESSAGE_PAIRS, (
        f"outline should list {MESSAGE_PAIRS} user messages, got {outline['entries']}"
    )
    assert outline["wrapperHidden"] is False, f"outline panel did not open: {outline}"

    # 1) Ordinary: virtualization on, no pre-existing cue.
    for raw_idx in TARGETS:
        before = _probe(page, raw_idx)
        assert before["cue"] is False, (
            f"ordinary: cue appeared before clicking target {raw_idx}: {before}"
        )
        _click_outline_entry(page, raw_idx)
        probe = _wait_target(page, raw_idx, f"ordinary/target-{raw_idx}")
        _assert_cue_unchanged(probe, False, f"ordinary/target-{raw_idx}")
        print(
            f"OK  ordinary target {raw_idx}: landed ({probe['text'][:48]!r}), cue stayed hidden, "
            f"{probe['renderedRows']} rows mounted"
        )

    # 2) Pre-existing cue control: a visible cue must survive the jump.
    page.evaluate(_CLEAR_CUE_JS)
    page.wait_for_timeout(300)
    shown = page.evaluate(_SHOW_CUE_JS)
    assert shown["cue"] is True and shown["cueClass"] is True, (
        f"pre-existing-cue control could not raise a cue: {shown}"
    )
    _click_outline_entry(page, TARGETS[0])
    probe = _wait_target(page, TARGETS[0], "pre-existing-cue")
    _assert_cue_unchanged(probe, True, "pre-existing-cue")
    print(f"OK  pre-existing-cue control: target {TARGETS[0]} landed and the cue was kept")

    # 3) Virtualization-off control: the jump still lands, cue state unchanged.
    page.evaluate(_DISABLE_VIRTUALIZATION_JS)
    page.wait_for_timeout(600)
    off = page.evaluate(_TAIL_STATE_JS)
    assert off["virtualize"] is False, f"virtualization did not turn off: {off}"
    assert off["cue"] is False, f"virtualization-off control starts with a cue: {off}"
    _click_outline_entry(page, TARGETS[0])
    probe = _wait_target(page, TARGETS[0], "virtualization-off")
    _assert_cue_unchanged(probe, False, "virtualization-off")
    print(f"OK  virtualization-off control: target {TARGETS[0]} landed, cue stayed hidden")


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SETUP FAIL: playwright is not installed", file=sys.stderr)
        return 2

    repo_root = Path(__file__).resolve().parent.parent
    state_tmp = tempfile.TemporaryDirectory(prefix="hermes-outline-jump-cue-")
    state_dir = Path(state_tmp.name)
    artifact_env = str(os.environ.get("OUTLINE_JUMP_CUE_ARTIFACT_DIR") or "").strip()
    artifact_dir_owned = not bool(artifact_env)
    artifact_dir = Path(artifact_env) if artifact_env else Path(
        tempfile.mkdtemp(prefix="hermes-outline-jump-cue-artifacts-")
    )
    artifact_dir.mkdir(parents=True, exist_ok=True)
    agent_dir = state_dir / "no-agent"
    workspace_dir = state_dir / "workspace"
    agent_dir.mkdir()
    workspace_dir.mkdir()
    (agent_dir / "run_agent.py").write_text('"""Test-only agent stub."""\n', encoding="utf-8")
    # One isolated child env: no inherited HERMES_* override or provider key
    # reaches the server, and every state path stays inside state_dir.
    env = browser_child_env(state_dir, extra={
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

    proc = log = log_path = playwright = browser = page = None
    errors: list[tuple[str, str]] = []
    exit_code = 1
    try:
        proc, log, log_path, base_url = _start_webui_server(repo_root, env, artifact_dir)
        playwright = sync_playwright().start()
        browser = playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        context = browser.new_context(viewport={"width": 1280, "height": 900}, base_url=base_url)
        page = context.new_page()
        errors = _capture_page_errors(page)
        page.goto("/", wait_until="domcontentloaded")
        page.wait_for_selector("#msg", state="visible", timeout=15000)
        page.wait_for_function(
            "() => typeof window._autoScrollFollow === 'boolean' && typeof window._virtualizeTranscript === 'boolean'",
            timeout=15000,
        )

        _run_scenario(page)

        if errors:
            raise AssertionError(f"unexpected browser errors: {errors!r}")
        context.close()
        browser.close()
        browser = None
        print("\nOUTLINE VIRTUAL JUMP CUE GATE PASSED")
        exit_code = 0
        return 0
    except Exception as error:
        print(f"\nOUTLINE VIRTUAL JUMP CUE GATE FAILED: {error}", file=sys.stderr)
        try:
            if page is not None:
                page.screenshot(path=str(artifact_dir / "failure.png"), full_page=True)
                (artifact_dir / "snapshot.json").write_text(
                    json.dumps(
                        {
                            "browser_errors": errors,
                            "virtualize": page.evaluate("() => window._virtualizeTranscript"),
                            "scroll": page.evaluate(
                                """() => {
                                  const c = document.getElementById('messages');
                                  return c ? {top: Math.round(c.scrollTop), height: Math.round(c.scrollHeight),
                                              clientHeight: c.clientHeight} : null;
                                }"""
                            ),
                            "rendered_rows": page.evaluate(
                                "() => document.querySelectorAll('#messages [data-msg-idx]').length"
                            ),
                            "cue": page.evaluate("() => _newMessageCueVisible"),
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
        except Exception as artifact_error:
            print(f"Could not capture browser artifacts: {artifact_error}", file=sys.stderr)
        print(f"Artifacts: {artifact_dir}", file=sys.stderr)
        return 1
    finally:
        if browser is not None:
            browser.close()
        if playwright is not None:
            playwright.stop()
        _terminate_process(proc)
        if log is not None:
            log.close()
        if proc is not None and proc.returncode not in (None, 0, -15):
            print(f"WebUI server exit code: {proc.returncode}", file=sys.stderr)
        if log_path is not None and log_path.exists() and proc is not None and proc.returncode not in (None, 0, -15):
            print(log_path.read_text(encoding="utf-8", errors="replace")[-4000:], file=sys.stderr)
        state_tmp.cleanup()
        if artifact_dir_owned and exit_code == 0:
            shutil.rmtree(artifact_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
