#!/usr/bin/env python3
"""
Headless browser gate for inline follow-up suggestion buttons.

SPEC: SPEC-inline-suggestions.md

WHAT IT CHECKS, in a real browser against the real server.py (agent-free,
send() stubbed with a recorder the same way tests/browser_clarify_enter_submit.py
stubs respondClarify):

  1. a message whose body contains a ```suggestions``` block shows no visible
     raw code block and exactly N buttons, the first one primary (and the
     label alone — not the kbd hint — is each button's accessible name);
  2. clicking the second (secondary) button sends exactly one user message
     whose text equals that button's label, and disables the whole group;
  3. an existing composer draft survives a suggestion click (sent, then
     restored);
  4. Ctrl+Enter (Meta+Enter on mac) with an EMPTY composer activates the
     primary suggestion of the newest assistant message — and does nothing
     when the composer has text;
  5. re-rendering a message in place (same DOM node, fresh innerHTML with the
     same ```suggestions``` block — the shape an in-place edit/re-render
     produces) does not duplicate the button group;
  6. an invalid block (non-JSON, or an array with a non-string entry) renders
     no buttons and leaves the raw block visible (fail-safe).

Review follow-ups (checks 7-19) cover: the busy flag, liveness of older replies,
fences authored by the user, draft ownership across a chat switch, a draft typed
mid-send, a draft's staged attachments (never uploaded with a suggestion,
restored with the draft text, and kept when the user types or switches chats
while the send is in flight), the shared radius tokens, a file staged mid-send
(still in the saved draft), a failed send (its retry text survives), and a late
save for one chat not cancelling another chat's pending debounced autosave,
and the two keyboard guards around the Ctrl/Cmd+Enter shortcut (a Shift-modified
chord stays newline input, and the composer's stateful IME flag blocks the
shortcut during composition), and the liveness rules inside ONE assistant turn
(checks 26-27: a multi-message turn only exposes the newest message's choices),
and a suggestion's late draft save never overwriting the text the departing chat
typed while its send was pending (check 29), keeps the attachments staged
mid-send next to the parked one (check 30), and still reads that newest draft
after the departing save has been acknowledged and its pending fallback removed
(check 31), and keeps the parked draft text when an untouched departing save
carries only the send()-cleared empty composer next to a newer attachment
(check 32), and ignores typing in a chat opened after the switch when deciding
whether the send-cleared departing text is a user edit (check 33).

A final phase repeats the important parts in a 390x844 touch context (labels
wrap, nothing overflows, no clipped labels, the keyboard hint is hidden, and a
real tap sends the tapped label).

Exercises both markup shapes suggestions.js has to recognise: the
static/history renderMd() shape (`<div class="pre-header">` +
`<pre><code class="language-suggestions">`) and the live-stream smd shape
(`<pre><code class="suggestions">`, no pre-header).

SCOPE
  Agent-free, like tests/browser_smoke.py and tests/browser_clarify_enter_submit.py:
  the real server.py on an ephemeral port with isolated temp state. send() is
  replaced with a recorder so no agent turn is ever started.

USAGE
  python tests/browser_inline_suggestions.py
  (Requires: playwright + chromium. Set INLINE_SUGGESTIONS_PORT to pin the port.)

EXIT CODES
  0 — every check passed
  1 — a check failed (regression)
  2 — environment/setup failure (server didn't boot, playwright missing, etc.)
"""
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

if __package__:  # python -m tests.<gate> (package import); else run as a script from tests/
    from ._browser_child_env import browser_child_env
else:
    from _browser_child_env import browser_child_env

# Known-benign console noise unrelated to this feature (see tests/browser_smoke.py).
BENIGN = [
    "favicon",
    "manifest.json",
    "serviceworker",
    "sw.js",
    "the server responded with a status of 404",
]

SETUP_JS = """() => {
  window.__sendCalls = [];
  window.__sendFiles = [];
  window.send = function(){
    window.__sendCalls.push(document.getElementById('msg').value);
    // Real send() uploads and then drains the staged attachments; mirror that so
    // a check can prove a suggestion click never takes a draft's files with it.
    if (typeof S !== 'undefined' && S && Array.isArray(S.pendingFiles)) {
      window.__sendFiles.push(S.pendingFiles.map(f => f && f.name));
      S.pendingFiles = [];
      if (typeof renderTray === 'function') renderTray();
    } else {
      window.__sendFiles.push([]);
    }
    return Promise.resolve();
  };
  const empty = document.getElementById('emptyState');
  if (empty) empty.style.display = 'none';
  return true;
}"""

# args: [rowId, rawFenceBody, bare]
#   bare=false -> the renderMd() history shape: <div class="pre-header"> + <pre><code class="language-suggestions">
#   bare=true  -> the smd live-stream shape: <pre><code class="suggestions"> (no pre-header)
INJECT_ROW_JS = """(args) => {
  const [rowId, raw, bare] = args;
  const inner = document.getElementById('msgInner');
  const row = document.createElement('div');
  row.className = 'assistant-segment';
  row.setAttribute('data-test-row', rowId);
  const body = document.createElement('div');
  body.className = 'msg-body';
  const codeClass = bare ? 'suggestions' : 'language-suggestions';
  const header = bare ? '' : '<div class="pre-header">suggestions</div>';
  body.innerHTML = '<p>Reply for ' + rowId + '</p>' + header +
    '<pre><code class="' + codeClass + '"></code></pre>';
  row.appendChild(body);
  inner.appendChild(row);
  row.querySelector('code').textContent = raw;
  return true;
}"""

# Simulates an in-place re-render: same row/msg-body DOM node, fresh
# innerHTML (the shape ui.js's edit-message path produces: body.innerHTML =
# renderMd(text) on the SAME body element, not a replaced one).
RERENDER_ROW_JS = """(args) => {
  const [rowId, raw, bare] = args;
  const row = document.querySelector('[data-test-row="' + rowId + '"]');
  if (!row) return false;
  const body = row.querySelector('.msg-body');
  const codeClass = bare ? 'suggestions' : 'language-suggestions';
  const header = bare ? '' : '<div class="pre-header">suggestions</div>';
  body.innerHTML = '<p>Reply for ' + rowId + ' (re-rendered)</p>' + header +
    '<pre><code class="' + codeClass + '"></code></pre>';
  body.querySelector('code').textContent = raw;
  return true;
}"""

GROUP_STATE_JS = """(rowId) => {
  const row = document.querySelector('[data-test-row="' + rowId + '"]');
  if (!row) return null;
  const body = row.querySelector('.msg-body');
  const pre = body.querySelector('pre');
  const header = body.querySelector('.pre-header');
  const groups = row.querySelectorAll('.inline-suggestions');
  const group = groups[groups.length - 1] || null;
  const buttons = group ? Array.from(group.querySelectorAll('.inline-suggestion-btn')) : [];
  const labelOf = (b) => {
    const clone = b.cloneNode(true);
    const kbd = clone.querySelector('.inline-suggestion-kbd');
    if (kbd) kbd.remove();
    return clone.textContent;
  };
  return {
    groupCount: groups.length,
    bodyNextIsGroup: group ? body.nextElementSibling === group : null,
    preHidden: pre ? (getComputedStyle(pre).display === 'none') : null,
    preHasHiddenClass: pre ? pre.classList.contains('suggestions-block-hidden') : null,
    headerHidden: header ? (getComputedStyle(header).display === 'none') : null,
    buttonCount: buttons.length,
    labels: buttons.map(labelOf),
    firstIsPrimary: buttons.length ? buttons[0].classList.contains('primary') : null,
    restAreSecondary: buttons.slice(1).every((b) => b.classList.contains('secondary')),
    disabledStates: buttons.map((b) => b.disabled),
    ariaDisabledStates: buttons.map((b) => b.getAttribute('aria-disabled')),
    groupRole: group ? group.getAttribute('role') : null,
    groupAriaLabel: group ? group.getAttribute('aria-label') : null,
  };
}"""

CLICK_BUTTON_JS = """(args) => {
  const [rowId, index] = args;
  const row = document.querySelector('[data-test-row="' + rowId + '"]');
  if (!row) return false;
  const groups = row.querySelectorAll('.inline-suggestions');
  const group = groups[groups.length - 1];
  if (!group) return false;
  const buttons = group.querySelectorAll('.inline-suggestion-btn');
  const btn = buttons[index];
  if (!btn) return false;
  btn.click();
  return true;
}"""

SET_COMPOSER_JS = """(text) => { document.getElementById('msg').value = text; return true; }"""
COMPOSER_VALUE_JS = "() => document.getElementById('msg').value"
SEND_CALLS_JS = "() => window.__sendCalls.slice()"
FOCUS_MSG_JS = "() => { document.getElementById('msg').focus(); return document.activeElement === document.getElementById('msg'); }"

# args: [rowId, segs] where segs = [[segId, labels|null, hidden], ...]
# Builds the shape renderMessages() produces for ONE assistant turn with several
# messages: every answer becomes an .assistant-segment (with its own .msg-body)
# inside the SAME .assistant-turn row. `hidden` marks the earlier segment the way
# the compact Worklog hides it, `labels=null` means that reply offers no choices.
INJECT_TURN_JS = """(args) => {
  const [rowId, segs] = args;
  const inner = document.getElementById('msgInner');
  const row = document.createElement('div');
  row.className = 'msg-row assistant-turn';
  row.setAttribute('data-test-row', rowId);
  const blocks = document.createElement('div');
  blocks.className = 'assistant-turn-blocks';
  row.appendChild(blocks);
  segs.forEach(([segId, labels, hidden]) => {
    const seg = document.createElement('div');
    seg.className = 'assistant-segment';
    seg.setAttribute('data-test-seg', segId);
    if (hidden) {
      seg.classList.add('assistant-segment-worklog-source');
      seg.hidden = true;
    }
    const body = document.createElement('div');
    body.className = 'msg-body';
    body.innerHTML = '<p>Reply ' + segId + '</p>' +
      (labels === null ? '' : '<pre><code class="suggestions"></code></pre>');
    seg.appendChild(body);
    blocks.appendChild(seg);
    if (labels !== null) body.querySelector('code').textContent = JSON.stringify(labels);
  });
  inner.appendChild(row);
  return true;
}"""


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_health(base, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base + "/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.5)
    return False


def _is_benign(text):
    t = text.lower()
    return any(p.lower() in t for p in BENIGN)


def _wait(page, predicate_js, timeout=5000, arg=None):
    page.wait_for_function(predicate_js, arg=arg, timeout=timeout)


def _run_checks(page, failures):
    def check(ok, msg):
        if ok:
            print(f"OK  {msg}")
        else:
            failures.append(f"  {msg}")

    page.evaluate(SETUP_JS)
    # Checks 10-18 stub _saveComposerDraft to record calls; check19 needs the real
    # debounced implementation, so keep a reference to it before any stubbing.
    page.evaluate("() => { window.__realSaveComposerDraft = window._saveComposerDraft; }")
    page.evaluate("() => { window.__realPostComposerDraftPayload = window._postComposerDraftPayload; }")

    # ── Check 1: valid block -> no visible raw code, exactly N buttons, first primary ──
    labels_row1 = ["Ja, einrichten", "Erst nur Advisor"]
    page.evaluate(INJECT_ROW_JS, ["row1", _json(labels_row1), False])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 2; }", arg="row1")
    state = page.evaluate(GROUP_STATE_JS, "row1")
    check(state["groupCount"] == 1, "check1: exactly one suggestions group rendered")
    check(state["bodyNextIsGroup"] is True, "check1: group sits directly after .msg-body, inside the message")
    check(state["preHasHiddenClass"] is True, "check1: raw <pre> carries the hiding class")
    check(state["preHidden"] is True, "check1: raw <pre> is not visible (display:none)")
    check(state["headerHidden"] is True, "check1: pre-header is hidden too")
    check(state["buttonCount"] == 2, "check1: exactly N=2 buttons rendered")
    check(state["labels"] == labels_row1, "check1: button labels match the JSON array in order")
    check(state["firstIsPrimary"] is True, "check1: first button is primary")
    check(state["restAreSecondary"] is True, "check1: remaining buttons are secondary")
    check(state["groupRole"] == "group", 'check1: container has role="group"')
    check(bool(state["groupAriaLabel"]), "check1: container has an aria-label")
    for label in labels_row1:
        count = page.get_by_role("button", name=label, exact=True).count()
        check(count == 1, f"check1: a11y accessible name for button is exactly the label {label!r} (kbd hint excluded)")

    # ── Check 2: clicking button 2 sends exactly once, with that label; group then disabled ──
    page.evaluate(CLICK_BUTTON_JS, ["row1", 1])
    _wait(page, "() => window.__sendCalls.length === 1")
    sends = page.evaluate(SEND_CALLS_JS)
    check(sends == [labels_row1[1]], f"check2: exactly one send() call with the clicked label (got {sends!r})")
    state = page.evaluate(GROUP_STATE_JS, "row1")
    check(all(state["disabledStates"]), "check2: all buttons of the clicked message are disabled")
    check(all(v == "true" for v in state["ariaDisabledStates"]), "check2: all buttons carry aria-disabled=true")
    # Defensive: a second click must not send again (no double send).
    page.evaluate(CLICK_BUTTON_JS, ["row1", 0])
    page.wait_for_timeout(200)
    sends_after = page.evaluate(SEND_CALLS_JS)
    check(sends_after == sends, "check2: clicking an already-sent group's other button does not send again")

    # ── Check 3: an existing composer draft survives a suggestion click ──
    labels_row2 = ["Draft-safe option"]
    page.evaluate(INJECT_ROW_JS, ["row2", _json(labels_row2), True])  # live-stream (bare) shape
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row2")
    draft = "a draft the user was typing"
    page.evaluate(SET_COMPOSER_JS, draft)
    page.evaluate(CLICK_BUTTON_JS, ["row2", 0])
    _wait(page, "() => window.__sendCalls.length === 2")
    sends = page.evaluate(SEND_CALLS_JS)
    check(sends[1] == labels_row2[0], "check3: the suggestion label (not the draft) was sent")
    _wait(page, "(expected) => document.getElementById('msg').value === expected", arg=draft)
    restored = page.evaluate(COMPOSER_VALUE_JS)
    check(restored == draft, f"check3: composer draft was restored after send (got {restored!r})")

    # ── Check 4: Ctrl+Enter / Cmd+Enter with an EMPTY composer activates the newest primary ──
    labels_row3 = ["Newest primary", "Other option"]
    page.evaluate(INJECT_ROW_JS, ["row3", _json(labels_row3), False])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 2; }", arg="row3")
    page.evaluate(SET_COMPOSER_JS, "")
    page.evaluate(FOCUS_MSG_JS)
    chord = "Meta+Enter" if sys.platform == "darwin" else "Control+Enter"
    page.keyboard.press(chord)
    _wait(page, "() => window.__sendCalls.length === 3")
    sends = page.evaluate(SEND_CALLS_JS)
    check(sends[2] == labels_row3[0], f"check4: {chord} activated the newest message's primary suggestion")
    state = page.evaluate(GROUP_STATE_JS, "row3")
    check(all(state["disabledStates"]), "check4: the activated group is disabled afterwards (no double send)")

    # Negative: with a non-empty composer, the chord is the app's own existing
    # composer send-shortcut (unrelated to this feature) and is expected to
    # send the TYPED text under the default send-key setting — what must NOT
    # happen is OUR suggestion mechanism activating instead: the newest
    # group's primary must stay untouched (not disabled) and the literal
    # composer text, not the suggestion label, is whatever got sent.
    labels_row4 = ["Should not auto-fire"]
    page.evaluate(INJECT_ROW_JS, ["row4", _json(labels_row4), False])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row4")
    composer_text = "not empty"
    page.evaluate(SET_COMPOSER_JS, composer_text)
    page.evaluate(FOCUS_MSG_JS)
    page.keyboard.press(chord)
    page.wait_for_timeout(250)
    sends_after = page.evaluate(SEND_CALLS_JS)
    check(
        labels_row4[0] not in sends_after,
        f"check4: {chord} with a non-empty composer never sends the suggestion label (got {sends_after!r})",
    )
    check(
        sends_after == sends + [composer_text] or sends_after == sends,
        f"check4: {chord} with a non-empty composer only ever sends the literal typed text, if anything (got {sends_after!r})",
    )
    state = page.evaluate(GROUP_STATE_JS, "row4")
    check(
        not any(state["disabledStates"]),
        "check4: the newest group's own suggestion buttons are untouched by a non-empty-composer chord",
    )

    # ── Check 5: re-rendering the same message in place must not duplicate buttons ──
    labels_row5 = ["Rebuilt option A", "Rebuilt option B"]
    page.evaluate(INJECT_ROW_JS, ["row5", _json(labels_row5), False])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 2; }", arg="row5")
    before = page.evaluate(GROUP_STATE_JS, "row5")
    check(before["groupCount"] == 1, "check5: one group before re-render")
    page.evaluate(RERENDER_ROW_JS, ["row5", _json(labels_row5), False])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "const g = r ? r.querySelectorAll('.inline-suggestions') : []; "
                "return g.length === 1 && g[0].querySelectorAll('.inline-suggestion-btn').length === 2; }",
          arg="row5")
    # Give any further (incorrect) duplicate-adding mutation a moment to show up.
    page.wait_for_timeout(250)
    after = page.evaluate(GROUP_STATE_JS, "row5")
    check(after["groupCount"] == 1, f"check5: still exactly one group after an in-place re-render (got {after['groupCount']})")
    check(after["buttonCount"] == 2, f"check5: still exactly N=2 buttons after re-render (got {after['buttonCount']})")
    check(after["labels"] == labels_row5, "check5: re-rendered group has fresh, correctly-ordered labels")

    # ── Check 6: invalid blocks render no buttons and stay visible ──
    page.evaluate(INJECT_ROW_JS, ["row6a", "not json", False])
    page.evaluate(INJECT_ROW_JS, ["row6b", _json(["a", 5]), False])
    page.wait_for_timeout(300)
    for row_id, desc in (("row6a", "non-JSON body"), ("row6b", 'array with a non-string entry (["a", 5])')):
        state = page.evaluate(GROUP_STATE_JS, row_id)
        check(state["groupCount"] == 0, f"check6: no buttons rendered for invalid block ({desc})")
        check(state["preHasHiddenClass"] is False, f"check6: raw block NOT marked hidden for invalid block ({desc})")
        check(state["preHidden"] is False, f"check6: raw block stays visible for invalid block ({desc})")

    _review_checks(page, check)


INJECT_USER_ROW_JS = """(args) => {
  const [rowId, raw] = args;
  const inner = document.getElementById('msgInner');
  const row = document.createElement('div');
  row.className = 'msg-row';
  row.setAttribute('data-role', 'user');
  row.setAttribute('data-test-row', rowId);
  const body = document.createElement('div');
  body.className = 'msg-body';
  body.innerHTML = '<p>Pasted example for ' + rowId + '</p>' +
    '<div class="pre-header">suggestions</div>' +
    '<pre><code class="language-suggestions"></code></pre>';
  row.appendChild(body);
  inner.appendChild(row);
  row.querySelector('code').textContent = raw;
  return true;
}"""


def _review_checks(page, check):
    """Regressions from the review on PR #9361 (busy flag, liveness, user rows,
    draft ownership). Runs after the SPEC checks, on the same page."""
    # ── Check 7: the busy flag really disables buttons ──
    page.evaluate(INJECT_ROW_JS, ["row7", _json(["Weiter"]), False])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row7")
    page.evaluate("() => { S.busy = true; return S.busy; }")
    page.wait_for_timeout(400)  # BUSY_SYNC_MS is 150ms
    disabled_busy = page.evaluate(
        "() => document.querySelector('[data-test-row=\"row7\"] .inline-suggestion-btn').disabled")
    check(disabled_busy is True, "check7: a running turn (S.busy) disables the suggestion buttons")
    page.evaluate("() => { S.busy = false; return S.busy; }")
    page.wait_for_timeout(400)
    enabled_after = page.evaluate(
        "() => !document.querySelector('[data-test-row=\"row7\"] .inline-suggestion-btn').disabled")
    check(enabled_after is True, "check7: buttons come back once the turn finished")

    # ── Check 8: a fenced example in a USER message is never turned into buttons ──
    page.evaluate(INJECT_USER_ROW_JS, ["row8", _json(["Yes", "No"])])
    page.wait_for_timeout(350)
    user_state = page.evaluate(GROUP_STATE_JS, "row8")
    check(user_state["groupCount"] == 0, "check8: user-authored fence renders no reply buttons")
    check(user_state["preHidden"] is False, "check8: user-authored fence stays visible as content")

    # ── Check 9: only the last message keeps live buttons ──
    older_disabled = page.evaluate(
        "() => Array.from(document.querySelectorAll('[data-test-row=\"row7\"] .inline-suggestion-btn'))"
        ".every(b => b.disabled)")
    check(older_disabled is True,
          "check9: an older reply's buttons are disabled once a later message exists")

    page.evaluate(INJECT_ROW_JS, ["row9", _json(["Neu primär"]), True])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row9")
    newest_state = page.evaluate(GROUP_STATE_JS, "row9")
    check(newest_state["disabledStates"] == [False], "check9: the newest reply's buttons are live")

    sends_before = len(page.evaluate(SEND_CALLS_JS))
    page.evaluate(SET_COMPOSER_JS, "")
    page.evaluate(FOCUS_MSG_JS)
    page.keyboard.press("Control+Enter")
    page.wait_for_timeout(250)
    sends_after = page.evaluate(SEND_CALLS_JS)
    check(sends_after[sends_before:] == ["Neu primär"],
          f"check9: Ctrl+Enter answers the newest reply only (got {sends_after[sends_before:]!r})")

    # ── Check 10: a restored draft is saved again for the chat it belongs to ──
    page.evaluate(INJECT_ROW_JS, ["row10", _json(["Senden"]), True])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row10")
    page.evaluate("""() => {
      window.__draftSaves = [];
      S.session = { session_id: 'sid-A' };
      window._saveComposerDraft = function(sid, text, files){
        window.__draftSaves.push([sid, text]);
      };
      window.__sendCalls.length = 0;
      window.send = function(){
        window.__sendCalls.push(document.getElementById('msg').value);
        return Promise.resolve();
      };
    }""")
    page.evaluate(SET_COMPOSER_JS, "mein Entwurf")
    page.evaluate(CLICK_BUTTON_JS, ["row10", 0])
    page.wait_for_timeout(300)
    draft_saves = page.evaluate("() => window.__draftSaves.slice()")
    restored = page.evaluate(COMPOSER_VALUE_JS)
    check(draft_saves == [["sid-A", "mein Entwurf"]],
          f"check10: the restored draft is persisted for its chat (got {draft_saves!r})")
    check(restored == "mein Entwurf", f"check10: composer still gets the draft back (got {restored!r})")

    # ── Check 11: switching chats mid-send must not write into the other chat ──
    page.evaluate(INJECT_ROW_JS, ["row11", _json(["Senden"]), True])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row11")
    page.evaluate("""() => {
      window.__draftSaves = [];
      S.session = { session_id: 'sid-A' };
      document.getElementById('msg').value = 'Draft für A';
      window.send = function(){
        window.__sendCalls.push(document.getElementById('msg').value);
        // The user opens another chat while the send is still in flight.
        S.session = { session_id: 'sid-B' };
        document.getElementById('msg').value = '';
        return Promise.resolve();
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row11", 0])
    page.wait_for_timeout(300)
    composer_b = page.evaluate(COMPOSER_VALUE_JS)
    saves_switch = page.evaluate("() => window.__draftSaves.slice()")
    check(composer_b == "" or composer_b == "Senden",
          f"check11: chat B's composer does not receive chat A's draft (got {composer_b!r})")
    check(saves_switch == [["sid-A", "Draft für A"]],
          f"check11: the draft is parked on its own chat (got {saves_switch!r})")

    # ── Check 12: a draft typed while the send is in flight is never overwritten ──
    page.evaluate(INJECT_ROW_JS, ["row12", _json(["Senden"]), True])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row12")
    page.evaluate("""() => {
      window.__draftSaves = [];
      S.session = { session_id: 'sid-C' };
      window._saveComposerDraft = function(sid, text, files){
        window.__draftSaves.push([sid, text]);
      };
      document.getElementById('msg').value = 'alter Entwurf';
      window.send = function(){
        // The user keeps typing while /api/chat/start is still pending.
        document.getElementById('msg').value = 'neuer Entwurf';
        return Promise.resolve();
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row12", 0])
    page.wait_for_timeout(300)
    typed = page.evaluate(COMPOSER_VALUE_JS)
    saves_typed = page.evaluate("() => window.__draftSaves.slice()")
    check(typed == "neuer Entwurf", f"check12: the newer draft stays in the composer (got {typed!r})")
    check(saves_typed == [],
          f"check12: the stale captured draft is not saved over the newer one (got {saves_typed!r})")

    # ── Check 13: staged attachments belong to the draft, never to the suggestion ──
    page.evaluate(INJECT_ROW_JS, ["row13", _json(["Anhänge behalten"]), True])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row13")
    page.evaluate("""() => {
      window.__draftSaves = [];
      window.__sentFiles = [];
      S.session = { session_id: 'sid-D' };
      window._saveComposerDraft = function(sid, text, files){
        window.__draftSaves.push([sid, text, (files || []).map(f => f && f.name)]);
      };
      document.getElementById('msg').value = 'Entwurf mit Datei';
      S.pendingFiles = [{ name: 'vertrag.pdf' }];
      renderTray();
      window.send = function(){
        // Same order as the real send(): record what it was handed, then drain.
        window.__sendCalls.push(document.getElementById('msg').value);
        window.__sentFiles.push((S.pendingFiles || []).map(f => f && f.name));
        S.pendingFiles = [];
        renderTray();
        return Promise.resolve();
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row13", 0])
    page.wait_for_timeout(300)
    sent_files = page.evaluate("() => window.__sentFiles.slice()")
    tray_files = page.evaluate("() => (S.pendingFiles || []).map(f => f && f.name)")
    tray_visible = page.evaluate(
        "() => document.getElementById('attachTray').classList.contains('has-files')")
    draft_text = page.evaluate(COMPOSER_VALUE_JS)
    saves_files = page.evaluate("() => window.__draftSaves.slice()")
    check(sent_files == [[]],
          f"check13: the suggestion send carries none of the draft's files (got {sent_files!r})")
    check(draft_text == 'Entwurf mit Datei',
          f"check13: the draft text is restored (got {draft_text!r})")
    check(tray_files == ['vertrag.pdf'],
          f"check13: the draft's attachment is back in the tray (got {tray_files!r})")
    check(tray_visible is True, "check13: the restored attachment chip is rendered again")
    check(saves_files == [['sid-D', 'Entwurf mit Datei', ['vertrag.pdf']]],
          f"check13: the draft is persisted with its attachment (got {saves_files!r})")

    # ── Check 14: the new controls use the shared radius tokens ──
    radii = page.evaluate("""() => {
      const root = getComputedStyle(document.documentElement);
      const btn = document.querySelector('[data-test-row="row13"] .inline-suggestion-btn');
      const kbd = document.querySelector('[data-test-row="row13"] .inline-suggestion-kbd');
      return {
        btnToken: root.getPropertyValue('--radius-md').trim(),
        btn: btn ? getComputedStyle(btn).borderTopLeftRadius : null,
        kbdToken: root.getPropertyValue('--radius-sm').trim(),
        kbd: kbd ? getComputedStyle(kbd).borderTopLeftRadius : null,
      };
    }""")
    check(bool(radii["btnToken"]) and radii["btn"] == radii["btnToken"],
          f"check14: the button follows var(--radius-md) (got {radii!r})")
    check(bool(radii["kbdToken"]) and radii["kbd"] == radii["kbdToken"],
          f"check14: the keyboard hint follows var(--radius-sm) (got {radii!r})")

    # ── Check 15: attachments survive a draft typed while the send is in flight ──
    page.evaluate(INJECT_ROW_JS, ["row15", _json(["Senden"]), True])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row15")
    page.evaluate("""() => {
      window.__draftSaves = [];
      window.__sentFiles = [];
      S.session = { session_id: 'sid-E' };
      window._saveComposerDraft = function(sid, text, files){
        window.__draftSaves.push([sid, text, (files || []).map(f => f && f.name)]);
      };
      document.getElementById('msg').value = 'alter Entwurf';
      S.pendingFiles = [{ name: 'vertrag.pdf' }];
      renderTray();
      window.send = function(){
        window.__sentFiles.push((S.pendingFiles || []).map(f => f && f.name));
        S.pendingFiles = [];
        renderTray();
        // The user keeps typing while /api/chat/start is still pending.
        document.getElementById('msg').value = 'neuer Entwurf';
        return Promise.resolve();
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row15", 0])
    page.wait_for_timeout(300)
    typed15 = page.evaluate(COMPOSER_VALUE_JS)
    tray15 = page.evaluate("() => (S.pendingFiles || []).map(f => f && f.name)")
    saves15 = page.evaluate("() => window.__draftSaves.slice()")
    sent15 = page.evaluate("() => window.__sentFiles.slice()")
    check(sent15 == [[]],
          f"check15: the suggestion send carries no draft files (got {sent15!r})")
    check(typed15 == 'neuer Entwurf',
          f"check15: the newer draft stays in the composer (got {typed15!r})")
    check(tray15 == ['vertrag.pdf'],
          f"check15: the parked attachment is back in the tray after typing (got {tray15!r})")
    check(saves15 == [['sid-E', 'neuer Entwurf', ['vertrag.pdf']]],
          f"check15: the newer draft is persisted with its attachment (got {saves15!r})")

    # ── Check 16: an attachment-only draft survives a chat switch mid-send ──
    page.evaluate(INJECT_ROW_JS, ["row16", _json(["Senden"]), True])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row16")
    page.evaluate("""() => {
      window.__draftSaves = [];
      S.session = { session_id: 'sid-F' };
      window._saveComposerDraft = function(sid, text, files){
        window.__draftSaves.push([sid, text, (files || []).map(f => f && f.name)]);
      };
      // Attachment-only draft: no text, just a staged file.
      document.getElementById('msg').value = '';
      S.pendingFiles = [{ name: 'notiz.txt' }];
      renderTray();
      window.send = function(){
        S.pendingFiles = [];
        renderTray();
        // The user opens another chat while /api/chat/start is still pending.
        S.session = { session_id: 'sid-G' };
        return Promise.resolve();
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row16", 0])
    page.wait_for_timeout(300)
    saves16 = page.evaluate("() => window.__draftSaves.slice()")
    tray16 = page.evaluate("() => (S.pendingFiles || []).map(f => f && f.name)")
    check(saves16 == [['sid-F', '', ['notiz.txt']]],
          f"check16: the attachment-only draft is parked on its own chat (got {saves16!r})")
    check(tray16 == [],
          f"check16: the other chat's tray stays untouched (got {tray16!r})")

    # ── Check 17: a file added mid-send is part of the persisted draft ──
    page.evaluate(INJECT_ROW_JS, ["row17", _json(["Senden"]), True])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\\\"' + rowId + '\\\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row17")
    page.evaluate("""() => {
      window.__draftSaves = [];
      S.session = { session_id: 'sid-H' };
      window._saveComposerDraft = function(sid, text, files){
        window.__draftSaves.push([sid, text, (files || []).map(f => f && f.name)]);
      };
      document.getElementById('msg').value = 'Entwurf mit alter Datei';
      S.pendingFiles = [{ name: 'vertrag.pdf' }];
      renderTray();
      window.send = function(){
        S.pendingFiles = [];
        renderTray();
        // The user stages another file while /api/chat/start is still pending;
        // that file's debounced autosave is still queued when our save runs.
        S.pendingFiles = [{ name: 'neu.png' }];
        renderTray();
        return Promise.resolve();
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row17", 0])
    page.wait_for_timeout(300)
    saves17 = page.evaluate("() => window.__draftSaves.slice()")
    tray17 = sorted(page.evaluate("() => (S.pendingFiles || []).map(f => f && f.name)"))
    check(tray17 == ['neu.png', 'vertrag.pdf'],
          f"check17: the tray holds the parked and the newly added file (got {tray17!r})")
    check(len(saves17) == 1 and saves17[0][:2] == ['sid-H', 'Entwurf mit alter Datei']
          and sorted(saves17[0][2]) == ['neu.png', 'vertrag.pdf'],
          f"check17: the persisted draft carries the merged tray, not the click-time snapshot (got {saves17!r})")

    # ── Check 18: a failed send keeps the text it restored for retry ──
    page.evaluate(INJECT_ROW_JS, ["row18", _json(["Nochmal senden"]), True])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\\\"' + rowId + '\\\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row18")
    page.evaluate("""() => {
      window.__draftSaves = [];
      S.session = { session_id: 'sid-I' };
      window._saveComposerDraft = function(sid, text, files){
        window.__draftSaves.push([sid, text, (files || []).map(f => f && f.name)]);
      };
      // Empty composer: there is no draft text to put back.
      document.getElementById('msg').value = '';
      S.pendingFiles = [];
      renderTray();
      window.send = function(){
        // Real send() clears the composer and, when /api/chat/start fails,
        // restores the label so the user can retry without retyping it.
        document.getElementById('msg').value = '';
        document.getElementById('msg').value = 'Nochmal senden';
        return Promise.resolve();
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row18", 0])
    page.wait_for_timeout(300)
    text18 = page.evaluate(COMPOSER_VALUE_JS)
    saves18 = page.evaluate("() => window.__draftSaves.slice()")
    check(text18 == 'Nochmal senden',
          f"check18: the failed send's retry text stays in the composer (got {text18!r})")
    check(saves18 == [['sid-I', 'Nochmal senden', []]],
          f"check18: the retry text is what gets persisted, not an empty draft (got {saves18!r})")

    # ── Check 19: a late save for chat A keeps chat B's pending autosave ──
    # The 400 ms debounce is shared by all chats. A save that arrives for a chat
    # the user already left (e.g. A's /api/chat/start finishing after a switch)
    # must flush the pending autosave of the OTHER chat instead of cancelling it,
    # otherwise B's latest typing never reaches the server.
    page.evaluate("""() => {
      window._saveComposerDraft = window.__realSaveComposerDraft;
      window.__draftPosts = [];
      window._postComposerDraftPayload = function(sid, draft){
        window.__draftPosts.push([sid, draft && draft.text]);
        return Promise.resolve();
      };
      window._saveComposerDraft('sid-J', 'Entwurf J', []);
      // The user is in chat K now and keeps typing while J's send is pending.
      window._saveComposerDraft('sid-K', 'Entwurf K', []);
    }""")
    page.wait_for_timeout(800)
    posts19 = page.evaluate("() => window.__draftPosts.slice()")
    check(sorted(posts19) == [['sid-J', 'Entwurf J'], ['sid-K', 'Entwurf K']],
          f"check19: a save for one chat does not drop another chat's pending autosave (got {posts19!r})")

    # ── Check 20: a Shift-modified chord is newline input, never the shortcut ──
    # boot.js's send decision is `!e.shiftKey` under the default preference, so
    # Shift+Enter is a newline and Ctrl/⌘+Shift+Enter must not accept a
    # suggestion either.
    page.evaluate(INJECT_ROW_JS, ["row20", _json(["Shift must not fire"]), True])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\\\"' + rowId + '\\\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row20")
    sends_before = page.evaluate(SEND_CALLS_JS)
    page.evaluate(SET_COMPOSER_JS, "")
    page.evaluate(FOCUS_MSG_JS)
    shift_chord = "Meta+Shift+Enter" if sys.platform == "darwin" else "Control+Shift+Enter"
    page.keyboard.press(shift_chord)
    page.wait_for_timeout(250)
    sends_after = page.evaluate(SEND_CALLS_JS)
    check(sends_after == sends_before,
          f"check20: {shift_chord} with an empty composer sends nothing (got {sends_after[len(sends_before):]!r})")
    state20 = page.evaluate(GROUP_STATE_JS, "row20")
    check(not any(state20["disabledStates"]),
          f"check20: {shift_chord} leaves the newest group live (got {state20['disabledStates']!r})")

    # ── Check 21: the shortcut honours the composer's stateful IME guard ──
    # After compositionstart the shared boot.js guard (_imeComposing) rejects
    # Enter; the shortcut must not slip past it. A synthetic compositionstart
    # keeps the flag set exactly like a real IME session does.
    page.evaluate(INJECT_ROW_JS, ["row21", _json(["IME must not fire"]), True])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\\\"' + rowId + '\\\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row21")
    page.evaluate(SET_COMPOSER_JS, "")
    page.evaluate(FOCUS_MSG_JS)
    page.evaluate("""() => {
      const msg = document.getElementById('msg');
      msg.dispatchEvent(new CompositionEvent('compositionstart', {bubbles: true}));
    }""")
    sends_before = page.evaluate(SEND_CALLS_JS)
    chord = "Meta+Enter" if sys.platform == "darwin" else "Control+Enter"
    page.keyboard.press(chord)
    page.wait_for_timeout(250)
    sends_after = page.evaluate(SEND_CALLS_JS)
    check(sends_after == sends_before,
          f"check21: {chord} during composition sends nothing (got {sends_after[len(sends_before):]!r})")
    state21 = page.evaluate(GROUP_STATE_JS, "row21")
    check(not any(state21["disabledStates"]),
          f"check21: {chord} during composition leaves the group live (got {state21['disabledStates']!r})")
    page.evaluate("""() => {
      const msg = document.getElementById('msg');
      msg.dispatchEvent(new CompositionEvent('compositionend', {bubbles: true}));
    }""")
    page.wait_for_timeout(50)

    # ── Check 22: staged context blocks stay out of the suggestion send ──
    # send() flushes _pendingSelections into the composer; a suggestion click must
    # not turn the draft's selected context into part of the chosen label, and the
    # chips must come back with the restored draft.
    page.evaluate(INJECT_ROW_JS, ["row22", _json(["Kontext behalten"]), True])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\\\"' + rowId + '\\\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row22")
    page.evaluate("""() => {
      window.__draftSaves = [];
      window.__sentTexts = [];
      S.session = { session_id: 'sid-L' };
      window._saveComposerDraft = function(sid, text, files){
        window.__draftSaves.push([sid, text, (files || []).map(f => f && f.name)]);
      };
      document.getElementById('msg').value = 'Entwurf mit Kontext';
      S.pendingFiles = [];
      renderTray();
      // Stage a named context block exactly like the selection reply does.
      _addNamedContextBlock('Ausgewaehlter Vertragstext');
      window.send = function(){
        // Same order as the real send(): snapshot the label, then flush blocks.
        window.__sentTexts.push(document.getElementById('msg').value);
        if (typeof _flushSelectionBlocksToComposer === 'function') _flushSelectionBlocksToComposer();
        return Promise.resolve();
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row22", 0])
    page.wait_for_timeout(300)
    sent22 = page.evaluate("() => window.__sentTexts.slice()")
    text22 = page.evaluate(COMPOSER_VALUE_JS)
    chips22 = page.evaluate("() => document.querySelectorAll('#composerSelectionChips .selection-context-card').length")
    pending22 = page.evaluate("() => !!(typeof window._hasPendingSelections === 'function' && window._hasPendingSelections())")
    check(sent22 == ["Kontext behalten"],
          f"check22: the suggestion send carries the label only, not the staged context (got {sent22!r})")
    check(text22 == 'Entwurf mit Kontext',
          f"check22: the draft text is restored (got {text22!r})")
    check(chips22 == 1 and pending22 is True,
          f"check22: the staged context block is restored with the draft (chips={chips22}, pending={pending22})")
    page.evaluate("() => { if (typeof window._clearPendingSelections === 'function') window._clearPendingSelections(); }")

    # ── Check 23: restored context IDs stay unique after a counter reset ──
    # While a suggestion send is pending the user may add and remove a temporary
    # block; removing the last one zeroes _selectionIdCounter. The parked ctx-N is
    # restored afterwards, so the counter has to be advanced past it — otherwise
    # the next block reuses ctx-N and removing either chip deletes both.
    ids23 = page.evaluate("""() => {
      if (typeof window._clearPendingSelections === 'function') window._clearPendingSelections();
      const first = _addNamedContextBlock('Original');
      const parked = window._parkPendingSelections();
      const tmp = _addNamedContextBlock('Temporaer');
      _removeNamedContextBlock(tmp);
      window._restoreParkedSelections(parked);
      const next = _addNamedContextBlock('Neu');
      const chips = Array.from(document.querySelectorAll('#composerSelectionChips .selection-context-card'))
        .map(c => c.dataset.selectionId);
      return { first, next, chips };
    }""")
    check(ids23["first"] != ids23["next"] and len(set(ids23["chips"])) == len(ids23["chips"]),
          f"check23: restored context IDs stay unique after the counter reset (got {ids23!r})")
    removed23 = page.evaluate("""(first) => {
      _removeNamedContextBlock(first);
      return Array.from(document.querySelectorAll('#composerSelectionChips .selection-context-card'))
        .map(c => c.dataset.selectionId);
    }""", ids23["first"])
    check(len(removed23) == 1,
          f"check23: removing one restored chip leaves the other one (got {removed23!r})")
    page.evaluate("() => { if (typeof window._clearPendingSelections === 'function') window._clearPendingSelections(); }")

    # ── Check 24: a block staged mid-send cannot shadow the parked block ──
    # The exact loss case: stage a block, park it, add and drop a temporary block
    # (counter resets), add a different block that reuses the parked ctx-1, then
    # restore after the failed send. The reused id must not be mistaken for the
    # already-restored block — both contents have to survive.
    restored24 = page.evaluate("""() => {
      if (typeof window._clearPendingSelections === 'function') window._clearPendingSelections();
      const original = _addNamedContextBlock('Erster Vertragstext');
      const parked = window._parkPendingSelections();
      const tmp = _addNamedContextBlock('Temporaer');
      _removeNamedContextBlock(tmp);
      const newer = _addNamedContextBlock('Zweiter Vertragstext');
      window._restoreParkedSelections(parked);
      const chips = Array.from(document.querySelectorAll('#composerSelectionChips .selection-context-card'))
        .map(c => ({id: c.dataset.selectionId, text: c.querySelector('.selection-context-quote').title}));
      return {original, newer, chips};
    }""")
    chips24 = restored24["chips"]
    check(len(chips24) == 2 and len({c["id"] for c in chips24}) == 2,
          f"check24: both context blocks survive the reused id (got {restored24!r})")
    check(sorted(c["text"] for c in chips24) == ["Erster Vertragstext", "Zweiter Vertragstext"],
          f"check24: no parked context content is lost (got {restored24!r})")
    check(restored24["newer"] in {c["id"] for c in chips24},
          f"check24: the block staged mid-send keeps its id (got {restored24!r})")
    removed24 = page.evaluate("""(newer) => {
      _removeNamedContextBlock(newer);
      return Array.from(document.querySelectorAll('#composerSelectionChips .selection-context-card'))
        .map(c => ({id: c.dataset.selectionId, text: c.querySelector('.selection-context-quote').title}));
    }""", restored24["newer"])
    check([c["text"] for c in removed24] == ["Erster Vertragstext"],
          f"check24: removing the mid-send block leaves the restored original (got {removed24!r})")

    # Equal text, different names: two independently named contexts must stay
    # two blocks. Names are set through the real rename controls, and a second
    # restore with the same parked array must stay idempotent.
    named24 = page.evaluate("""() => {
      if (typeof window._clearPendingSelections === 'function') window._clearPendingSelections();
      const rename = (id, name) => {
        const card = document.querySelector('[data-selection-id="' + id + '"]');
        card.querySelector('.selection-chip-name').click();
        const inp = card.querySelector('.selection-chip-edit');
        inp.value = name;
        inp.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
      };
      const readChips = () => Array.from(document.querySelectorAll('#composerSelectionChips .selection-context-card'))
        .map(c => ({
          id: c.dataset.selectionId,
          name: c.querySelector('.selection-chip-name').textContent,
          text: c.querySelector('.selection-context-quote').title,
        }));
      const original = _addNamedContextBlock('Gleicher Vertragstext');
      rename(original, 'Original named context');
      const parked = window._parkPendingSelections();
      const tmp = _addNamedContextBlock('Temporaer');
      _removeNamedContextBlock(tmp);
      const newer = _addNamedContextBlock('Gleicher Vertragstext');
      rename(newer, 'New named context');
      window._restoreParkedSelections(parked);
      const chips = readChips();
      const payload = _composerTextWithPendingSelections();
      window._restoreParkedSelections(parked);
      const afterSecondRestore = readChips();
      return {original, newer, chips, afterSecondRestore, payload};
    }""")
    named24_chips = named24["chips"]
    check(len(named24_chips) == 2 and len({c["id"] for c in named24_chips}) == 2,
          f"check24: equal text with distinct names keeps both context blocks (got {named24!r})")
    check(sorted(c["name"] for c in named24_chips) == ["New named context", "Original named context"],
          f"check24: both independently set context names survive (got {named24!r})")
    check(len(named24["afterSecondRestore"]) == 2,
          f"check24: restoring the same parked array twice stays idempotent (got {named24!r})")
    check(named24["newer"] in {c["id"] for c in named24_chips},
          f"check24: the equal-text block staged mid-send keeps its id (got {named24!r})")
    removed24b = page.evaluate("""(newer) => {
      _removeNamedContextBlock(newer);
      return {
        chips: Array.from(document.querySelectorAll('#composerSelectionChips .selection-context-card'))
          .map(c => ({name: c.querySelector('.selection-chip-name').textContent,
                      text: c.querySelector('.selection-context-quote').title})),
        payload: _composerTextWithPendingSelections(),
      };
    }""", named24["newer"])
    check([c["name"] for c in removed24b["chips"]] == ["Original named context"],
          f"check24: removing the newer equal-text block leaves the original name (got {removed24b!r})")
    check("**Original named context:**" in removed24b["payload"],
          f"check24: the next composed payload keeps the original name and block (got {removed24b!r})")
    page.evaluate("() => { if (typeof window._clearPendingSelections === 'function') window._clearPendingSelections(); }")

    # ── Check 25: a label starting with "/" is sent as text, never as a command ──
    page.evaluate(INJECT_ROW_JS, ["row25", _json(["/help"]), True])
    _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\\\"' + rowId + '\\\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }", arg="row25")
    page.evaluate("""() => {
      window.__sends25 = [];
      S.session = { session_id: 'sid-L' };
      window.send = function(opts){
        window.__sends25.push({text: document.getElementById('msg').value,
                               literalSlash: !!(opts && opts.literalSlash)});
        document.getElementById('msg').value = '';
        return Promise.resolve();
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row25", 0])
    page.wait_for_timeout(300)
    sends25 = page.evaluate("() => window.__sends25.slice()")
    check(sends25 == [{"text": "/help", "literalSlash": True}],
          f"check25: a slash-leading label goes out as literal text (got {sends25!r})")

    # ── Check 26: within ONE assistant turn only the newest message is live ──
    # renderMessages() merges consecutive assistant messages (also across tool
    # calls) into one .assistant-turn row, so the row alone is not "the newest
    # reply": an earlier answer's buttons must go stale as soon as a later reply
    # in that same turn offers none (its segment is hidden in the Worklog).
    # Check25 replaced window.send with its own recorder; restore the shared one.
    page.evaluate("""() => {
      window.__sendCalls.length = 0;
      window.send = function(){
        window.__sendCalls.push(document.getElementById('msg').value);
        return Promise.resolve();
      };
    }""")
    page.evaluate(INJECT_TURN_JS, ["row26", [
        ["r26a", ["Alt A1", "Alt A2"], True],
        ["r26b", None, False],
    ]])
    _wait(page, "() => document.querySelectorAll('[data-test-seg=\"r26a\"] .inline-suggestion-btn').length === 2")
    stale26 = page.evaluate(
        "() => Array.from(document.querySelectorAll('[data-test-seg=\"r26a\"] .inline-suggestion-btn'))"
        ".map(b => b.disabled)")
    check(bool(stale26) and all(stale26),
          f"check26: a hidden earlier answer of the same turn loses its live buttons (got {stale26!r})")

    page.evaluate(SET_COMPOSER_JS, "")
    page.evaluate(FOCUS_MSG_JS)
    before26 = len(page.evaluate(SEND_CALLS_JS))
    page.keyboard.press(chord)
    page.wait_for_timeout(250)
    sent26 = page.evaluate(SEND_CALLS_JS)[before26:]
    check(not any(v in ("Alt A1", "Alt A2") for v in sent26),
          f"check26: Ctrl+Enter never sends a hidden earlier choice (got {sent26!r})")

    # ── Check 27: the newest message of a multi-message turn keeps the shortcut ──
    page.evaluate(INJECT_TURN_JS, ["row27", [
        ["r27a", ["Alt A1", "Alt A2"], False],
        ["r27b", ["Neu B"], False],
    ]])
    _wait(page, "() => document.querySelectorAll('[data-test-seg=\"r27b\"] .inline-suggestion-btn').length === 1")
    stale27 = page.evaluate(
        "() => Array.from(document.querySelectorAll('[data-test-seg=\"r27a\"] .inline-suggestion-btn'))"
        ".map(b => b.disabled)")
    live27 = page.evaluate(
        "() => Array.from(document.querySelectorAll('[data-test-seg=\"r27b\"] .inline-suggestion-btn'))"
        ".map(b => b.disabled)")
    check(bool(stale27) and all(stale27),
          f"check27: the turn's earlier answer is not live when a later one offers choices (got {stale27!r})")
    check(live27 == [False], f"check27: the turn's newest answer stays live (got {live27!r})")

    page.evaluate(SET_COMPOSER_JS, "")
    page.evaluate(FOCUS_MSG_JS)
    before27 = len(page.evaluate(SEND_CALLS_JS))
    page.keyboard.press(chord)
    page.wait_for_timeout(250)
    sent27 = page.evaluate(SEND_CALLS_JS)[before27:]
    check(sent27 == ["Neu B"],
          f"check27: Ctrl+Enter answers the turn's newest message (got {sent27!r})")

    # ── Check 28: parked contexts never return into a departing pane ──
    # loadSession(B) clears A's staged contexts and sets _loadingSessionId=B
    # BEFORE it awaits the departing draft save and B's metadata; only later does
    # S.session become B. A suggestion send that settles in either interval runs
    # its finally block while S.session still names A, so SID equality alone
    # would repopulate the freshly cleared list and B's first message would carry
    # A's context. An empty destination draft never clears it again.
    #
    # The two schedules below use the same seam the loader produces (cleared
    # list + _loadingSessionId=B, S.session=A); 28b additionally has a block the
    # user staged for the destination while A's send was pending. 28c is the
    # ordinary same-chat control: the restoration itself must keep working.
    def _parked_case(row_id, destination_block=None, resolve_during_load=True):
        page.evaluate(INJECT_ROW_JS, [row_id, _json(["Weiter"]), True])
        _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\\\"' + rowId + '\\\"]'); "
                    "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }",
              arg=row_id)
        page.evaluate("""() => {
          window._clearPendingSelections();
          S.session = { session_id: 'sid-A' };
          _loadingSessionId = null;
          document.getElementById('msg').value = 'Entwurf A';
          _addNamedContextBlock('Kontext von A');
          S.pendingFiles = [new File(['x'], 'entwurf-a.txt')];
          window.__sent28 = [];
          window.__saved28 = [];
          window._saveComposerDraft = function(sid, text, files){
            window.__saved28.push([sid, text, (files || []).map(f => f && f.name)]);
          };
          window.send = function(){
            window.__sent28.push(document.getElementById('msg').value);
            return new Promise(function(resolve){ window.__resolve28 = resolve; });
          };
        }""")
        page.evaluate(CLICK_BUTTON_JS, [row_id, 0])
        _wait(page, "() => typeof window.__resolve28 === 'function'")
        if resolve_during_load:
            # Loader state right after its navigation clear, before/while it
            # awaits the departing draft save or B's metadata: the departing
            # session's staged contexts and detached files are gone already.
            page.evaluate("""(destBlock) => {
              _loadingSessionId = 'sid-B';
              window._clearPendingSelections();
              S.pendingFiles = [];
              renderTray();
              if (destBlock) _addNamedContextBlock(destBlock);
              window.__resolve28();
            }""", destination_block)
        else:
            # Same-chat control: nothing navigated, _loadingSessionId stays null.
            page.evaluate("() => { window.__resolve28(); }")
        page.wait_for_timeout(250)
        return page.evaluate("""() => ({
          chips: Array.from(document.querySelectorAll('#composerSelectionChips .selection-context-card'))
            .map(c => c.querySelector('.selection-context-quote').title),
          payload: _composerTextWithPendingSelections(),
          composer: document.getElementById('msg').value,
          files: (S.pendingFiles || []).map(f => f && f.name),
          sent: window.__sent28.slice(),
          saved: window.__saved28.slice(),
        })""")

    left28 = _parked_case("row28a")
    check(left28["sent"] == ["Weiter"],
          f"check28: the suggestion still sends its label (got {left28!r})")
    check(left28["chips"] == [],
          f"check28: no parked context returns once the loader cleared the pane (got {left28!r})")
    check("Kontext von A" not in left28["payload"],
          f"check28: the destination's composed text does not carry A's context (got {left28!r})")
    check(left28["composer"] != "Entwurf A" and left28["files"] == [],
          f"check28: the departing pane's draft text and files are not restored either (got {left28!r})")
    check(left28["saved"] == [["sid-A", "Entwurf A", ["entwurf-a.txt"]]],
          f"check28: the draft is still preserved for its own chat (got {left28!r})")
    after_load28 = page.evaluate("""() => {
      S.session = { session_id: 'sid-B' };
      _loadingSessionId = null;
      return { chips: document.querySelectorAll('#composerSelectionChips .selection-context-card').length,
               payload: _composerTextWithPendingSelections() };
    }""")
    check(after_load28["chips"] == 0 and "Kontext von A" not in after_load28["payload"],
          f"check28: the completed load does not resurrect A's context (got {after_load28!r})")

    dest28 = _parked_case("row28b", destination_block="Kontext von B")
    check(dest28["chips"] == ["Kontext von B"],
          f"check28: only the destination's own staged context survives (got {dest28!r})")
    check(dest28["payload"].count("Kontext von A") == 0 and "Kontext von B" in dest28["payload"],
          f"check28: the next composed text keeps B's context and not A's (got {dest28!r})")

    same28 = _parked_case("row28c", resolve_during_load=False)
    check(same28["chips"] == ["Kontext von A"] and "Kontext von A" in same28["payload"],
          f"check28: the ordinary same-chat restore still returns the parked context (got {same28!r})")
    check(same28["files"] == ["entwurf-a.txt"] and same28["composer"] == "Entwurf A",
          f"check28: the ordinary same-chat restore still returns draft text and files (got {same28!r})")
    page.evaluate("""() => {
      window._clearPendingSelections();
      _loadingSessionId = null;
      S.session = { session_id: 'sid-A' };
    }""")

    # ── Check 29: a switch's parked save keeps the text typed mid-send ──
    # Greptile P1 (discussion_r4873751701): click a suggestion with a staged
    # attachment, keep typing while send() is pending, then open another chat.
    # loadSession(B) saves the departing chat's CURRENT text — text only, since
    # the click parked the files — so the suggestion's late save must put the
    # parked files back WITHOUT replacing that newer text with a composer value
    # that already belongs to the destination.
    page.evaluate(INJECT_ROW_JS, ["row29", _json(["Weiter"]), True])
    _wait(page, "() => { const r = document.querySelector('[data-test-row=\"row29\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }")
    page.evaluate("""() => {
      window._saveComposerDraft = window.__realSaveComposerDraft;
      window.__draftPosts = [];
      window._postComposerDraftPayload = function(sid, draft){
        window.__draftPosts.push([sid, draft && draft.text,
          (draft && (draft.files || []).map(f => f && f.name)) || []]);
        return Promise.resolve();
      };
      S.session = { session_id: 'sid-N' };
      _loadingSessionId = null;
      document.getElementById('msg').value = 'alter Entwurf';
      S.pendingFiles = [new File(['x'], 'entwurf-n.txt')];
      renderTray();
      window.send = function(){
        return new Promise(function(resolve){ window.__resolve29 = resolve; });
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row29", 0])
    _wait(page, "() => typeof window.__resolve29 === 'function'")
    page.evaluate("""() => {
      // The user keeps typing, then opens another chat: the loader sets
      // _loadingSessionId and saves the departing chat's current composer text
      // (the files are parked by the click, so that save carries text only).
      document.getElementById('msg').value = 'neuer Entwurf';
      _saveComposerDraftNow('sid-N', 'neuer Entwurf', []);
      _loadingSessionId = 'sid-O';
      window.__resolve29();
    }""")
    page.wait_for_timeout(700)
    posts29 = page.evaluate("() => window.__draftPosts.slice()")
    parked29 = [p for p in posts29 if p[0] == 'sid-N']
    check(bool(parked29) and parked29[-1][1] == 'neuer Entwurf',
          f"check29: the text typed mid-send survives the switch's parked save (got {posts29!r})")
    check(bool(parked29) and sorted(parked29[-1][2]) == ['entwurf-n.txt'],
          f"check29: the parked attachment is persisted with that newer text (got {posts29!r})")
    page.evaluate("""() => {
      _loadingSessionId = null;
      S.session = { session_id: 'sid-A' };
      S.pendingFiles = [];
      renderTray();
      document.getElementById('msg').value = '';
    }""")

    # ── Check 30: a switch's parked save keeps attachments staged mid-send ──
    # Greptile P1 (discussion_r4908430491): click a suggestion with a staged
    # attachment, add ANOTHER file while send() is pending, then open another
    # chat. The loader's departing save carries the newer file only (the click
    # parked the first one), so the suggestion's late save must not overwrite
    # that with the click-time list — it has to keep the newer file and put the
    # parked one back next to it.
    page.evaluate(INJECT_ROW_JS, ["row30", _json(["Weiter"]), True])
    _wait(page, "() => { const r = document.querySelector('[data-test-row=\\\"row30\\\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }")
    page.evaluate("""() => {
      window._saveComposerDraft = window.__realSaveComposerDraft;
      window.__draftPosts = [];
      window._postComposerDraftPayload = function(sid, draft){
        window.__draftPosts.push([sid, draft && draft.text,
          (draft && (draft.files || []).map(f => f && f.name)) || []]);
        return Promise.resolve();
      };
      S.session = { session_id: 'sid-P' };
      _loadingSessionId = null;
      document.getElementById('msg').value = 'alter Entwurf';
      S.pendingFiles = [new File(['x'], 'entwurf-p.txt')];
      renderTray();
      window.send = function(){
        return new Promise(function(resolve){ window.__resolve30 = resolve; });
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row30", 0])
    _wait(page, "() => typeof window.__resolve30 === 'function'")
    page.evaluate("""() => {
      const newer = new File(['y'], 'neu-p.png');
      S.pendingFiles = [newer];
      _saveComposerDraftNow('sid-P', 'neuer Entwurf', [newer]);
      _loadingSessionId = 'sid-Q';
      window.__resolve30();
    }""")
    page.wait_for_timeout(700)
    posts30 = page.evaluate("() => window.__draftPosts.slice()")
    parked30 = [p for p in posts30 if p[0] == 'sid-P']
    check(bool(parked30) and parked30[-1][1] == 'neuer Entwurf',
          f"check30: the text typed mid-send survives the switch's parked save (got {posts30!r})")
    check(bool(parked30) and sorted(parked30[-1][2]) == ['entwurf-p.txt', 'neu-p.png'],
          f"check30: the attachment staged mid-send stays next to the parked one (got {posts30!r})")
    page.evaluate("""() => {
      _loadingSessionId = null;
      S.session = { session_id: 'sid-A' };
      S.pendingFiles = [];
      renderTray();
      document.getElementById('msg').value = '';
    }""")

    # ── Check 31: the departing save is read after its acknowledgement ──
    # Review 6344488600: when leaving A, its immediate draft save can be
    # acknowledged BEFORE the suggestion send settles. The success path deletes
    # the pending fallback in _postComposerDraftPayload, so the late handler
    # must still read the newest saved draft (text + newer attachment) instead
    # of reverting to its click-time snapshot. Uses the REAL _saveComposerDraft,
    # _saveComposerDraftNow and _postComposerDraftPayload, with the /api transport
    # stubbed to acknowledge the POST immediately.
    page.evaluate(INJECT_ROW_JS, ["row31", _json(["Weiter"]), True])
    _wait(page, "() => { const r = document.querySelector('[data-test-row=\\\"row31\\\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }")
    page.evaluate("""() => {
      window._saveComposerDraft = window.__realSaveComposerDraft;
      window._postComposerDraftPayload = window.__realPostComposerDraftPayload;
      if (!window.__realApi) window.__realApi = window.api;
      window.__draftPosts31 = [];
      window.api = function(path, opts){
        if (path === '/api/session/draft') {
          const body = JSON.parse((opts && opts.body) || '{}');
          window.__draftPosts31.push([body.session_id, body.text || '',
            (body.files || []).map(f => f && f.name)]);
          return Promise.resolve({ session_id: body.session_id });
        }
        return window.__realApi(path, opts);
      };
      S.session = { session_id: 'sid-R' };
      _loadingSessionId = null;
      document.getElementById('msg').value = 'alter Entwurf';
      S.pendingFiles = [new File(['x'], 'entwurf-r.txt')];
      renderTray();
      window.send = function(){
        return new Promise(function(resolve){ window.__resolve31 = resolve; });
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row31", 0])
    _wait(page, "() => typeof window.__resolve31 === 'function'")
    page.evaluate("""async () => {
      const newer = new File(['y'], 'neu-r.png');
      S.pendingFiles = [newer];
      // A's immediate departing save is acknowledged while the suggestion send
      // is still pending: its pending fallback entry is removed on success.
      _saveComposerDraftNow('sid-R', 'neuer Entwurf', [newer]);
      await new Promise(function(resolve){ setTimeout(resolve, 50); });
      window.__ack31 = {
        fallbackPending: _composerDraftLocalFallbackBySid.has('sid-R'),
        localText: _composerDraftLocalText ? _composerDraftLocalText('sid-R') : null,
        localFiles: _composerDraftLocalFiles
          ? (_composerDraftLocalFiles('sid-R') || []).map(f => f && f.name) : null,
      };
      _loadingSessionId = 'sid-S';
      window.__resolve31();
    }""")
    page.wait_for_timeout(700)
    ack31 = page.evaluate("() => window.__ack31")
    posts31 = page.evaluate("() => window.__draftPosts31.slice()")
    parked31 = [p for p in posts31 if p[0] == 'sid-R']
    check(ack31["fallbackPending"] is False,
          f"check31: the acknowledged save really removed the pending fallback (got {ack31!r})")
    check(ack31["localText"] == "neuer Entwurf" and ack31["localFiles"] == ["neu-r.png"],
          f"check31: the acknowledged draft stays readable as the departing draft (got {ack31!r})")
    check(bool(parked31) and parked31[-1][1] == "neuer Entwurf",
          f"check31: the late save keeps the acknowledged newer text (got {posts31!r})")
    check(bool(parked31) and sorted(parked31[-1][2]) == ["entwurf-r.txt", "neu-r.png"],
          f"check31: the late save keeps the newer attachment next to the parked one (got {posts31!r})")
    page.evaluate("""() => {
      if (window.__realApi) window.api = window.__realApi;
      _loadingSessionId = null;
      S.session = { session_id: 'sid-A' };
      S.pendingFiles = [];
      renderTray();
      document.getElementById('msg').value = '';
    }""")


    # ── Check 32: an untouched, send-cleared draft keeps the parked text ──
    # Greptile P1 (discussion_r5015510679): click a suggestion with draft text
    # and an attachment, let send() clear the composer, add ANOTHER attachment
    # and switch chats before the send resolves. loadSession() saves the
    # departing chat with its empty field text and the newer file; the late
    # suggestion save must keep the parked draft text instead of accepting
    # that empty value just because it is a string.
    page.evaluate(INJECT_ROW_JS, ["row32", _json(["Weiter"]), True])
    _wait(page, "() => { const r = document.querySelector('[data-test-row=\\\"row32\\\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }")
    page.evaluate("""() => {
      window._saveComposerDraft = window.__realSaveComposerDraft;
      window.__draftPosts = [];
      window._postComposerDraftPayload = function(sid, draft){
        window.__draftPosts.push([sid, draft && draft.text,
          (draft && (draft.files || []).map(f => f && f.name)) || []]);
        return Promise.resolve();
      };
      S.session = { session_id: 'sid-T' };
      _loadingSessionId = null;
      document.getElementById('msg').value = 'alter Entwurf';
      S.pendingFiles = [new File(['x'], 'entwurf-t.txt')];
      renderTray();
      window.send = function(){
        // Mirror the real send(): the composer is cleared before any await.
        document.getElementById('msg').value = '';
        return new Promise(function(resolve){ window.__resolve32 = resolve; });
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row32", 0])
    _wait(page, "() => typeof window.__resolve32 === 'function'")
    page.evaluate("""() => {
      const newer = new File(['y'], 'neu-t.png');
      S.pendingFiles = [newer];
      // The loader saves the departing chat: empty composer text (send alive)
      // plus the file staged after the click.
      _saveComposerDraftNow('sid-T', '', [newer]);
      _loadingSessionId = 'sid-V';
      window.__resolve32();
    }""")
    page.wait_for_timeout(700)
    posts32 = page.evaluate("() => window.__draftPosts.slice()")
    parked32 = [p for p in posts32 if p[0] == 'sid-T']
    check(bool(parked32) and parked32[-1][1] == 'alter Entwurf',
          f"check32: the untouched parked draft text survives an empty departing save (got {posts32!r})")
    check(bool(parked32) and sorted(parked32[-1][2]) == ['entwurf-t.txt', 'neu-t.png'],
          f"check32: both the parked and the newer attachment are persisted (got {posts32!r})")
    page.evaluate("""() => {
      window._postComposerDraftPayload = window.__realPostComposerDraftPayload;
      _loadingSessionId = null;
      S.session = { session_id: 'sid-A' };
      S.pendingFiles = [];
      renderTray();
      document.getElementById('msg').value = '';
    }""")

    # ── Check 33: typing in another chat is not an edit of the parked draft ──
    # Greptile P2 (discussion_r5052612610): the input listener sits on the
    # shared #msg field. After clicking a suggestion in chat A (send() clears
    # the field), switching to chat B and typing there fires 'input'; the late
    # save for A must still read A's empty departing save as the send() clear
    # and keep the parked draft text instead of erasing it.
    page.evaluate(INJECT_ROW_JS, ["row33", _json(["Weiter"]), True])
    _wait(page, "() => { const r = document.querySelector('[data-test-row=\\\"row33\\\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }")
    page.evaluate("""() => {
      window._saveComposerDraft = window.__realSaveComposerDraft;
      window.__draftPosts = [];
      window._postComposerDraftPayload = function(sid, draft){
        window.__draftPosts.push([sid, draft && draft.text,
          (draft && (draft.files || []).map(f => f && f.name)) || []]);
        return Promise.resolve();
      };
      S.session = { session_id: 'sid-W' };
      _loadingSessionId = null;
      document.getElementById('msg').value = 'alter Entwurf';
      S.pendingFiles = [new File(['x'], 'entwurf-w.txt')];
      renderTray();
      // The draft was already autosaved before the click (the normal state of
      // a composed draft), so the loader's empty departing save really fires
      // instead of taking the untouched-empty fast path.
      _saveComposerDraftNow('sid-W', 'alter Entwurf', S.pendingFiles.slice());
      window.__draftPosts.length = 0;
      window.send = function(){
        // Mirror the real send(): the composer is cleared before any await.
        document.getElementById('msg').value = '';
        return new Promise(function(resolve){ window.__resolve33 = resolve; });
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row33", 0])
    _wait(page, "() => typeof window.__resolve33 === 'function'")
    page.evaluate("""() => {
      // The user switches to chat B before the send resolves: the loader saves
      // A's departing draft with the send-cleared empty text, then the user
      // types into the shared composer while B is open.
      _saveComposerDraftNow('sid-W', '', []);
      S.session = { session_id: 'sid-X' };
      _loadingSessionId = null;
      const msg = document.getElementById('msg');
      msg.value = 'Entwurf in B';
      msg.dispatchEvent(new Event('input', { bubbles: true }));
      window.__resolve33();
    }""")
    page.wait_for_timeout(700)
    posts33 = page.evaluate("() => window.__draftPosts.slice()")
    parked33 = [p for p in posts33 if p[0] == 'sid-W']
    check(bool(parked33) and parked33[-1][1] == 'alter Entwurf',
          f"check33: typing in another chat does not erase the parked draft text (got {posts33!r})")
    check(bool(parked33) and sorted(parked33[-1][2]) == ['entwurf-w.txt'],
          f"check33: the parked attachment is still persisted (got {posts33!r})")
    page.evaluate("""() => {
      _loadingSessionId = null;
      S.session = { session_id: 'sid-A' };
      S.pendingFiles = [];
      renderTray();
      document.getElementById('msg').value = '';
    }""")
    # ── Check 34: a typed-then-cleared field is not "untouched" ──
    # Greptile P2 (discussion_r5058846951): click a suggestion with a draft,
    # then type and clear the field in the SAME chat before the send resolves.
    # The empty field is a user edit, not the send() clear: the old draft must
    # not come back and must not be autosaved over the cleared draft.
    page.evaluate(INJECT_ROW_JS, ["row34", _json(["Weiter"]), True])
    _wait(page, "() => { const r = document.querySelector('[data-test-row=\\\"row34\\\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }")
    page.evaluate("""() => {
      window._saveComposerDraft = window.__realSaveComposerDraft;
      window.__draftPosts = [];
      window._postComposerDraftPayload = function(sid, draft){
        window.__draftPosts.push([sid, draft && draft.text,
          (draft && (draft.files || []).map(f => f && f.name)) || []]);
        return Promise.resolve();
      };
      S.session = { session_id: 'sid-Y' };
      _loadingSessionId = null;
      document.getElementById('msg').value = 'alter Entwurf';
      window.send = function(){
        // Mirror the real send(): the composer is cleared before any await.
        document.getElementById('msg').value = '';
        return new Promise(function(resolve){ window.__resolve34 = resolve; });
      };
    }""")
    page.evaluate(CLICK_BUTTON_JS, ["row34", 0])
    _wait(page, "() => typeof window.__resolve34 === 'function'")
    page.evaluate("""() => {
      const msg = document.getElementById('msg');
      msg.value = 'kurz getippt';
      msg.dispatchEvent(new Event('input', { bubbles: true }));
      msg.value = '';
      msg.dispatchEvent(new Event('input', { bubbles: true }));
      window.__resolve34();
    }""")
    page.wait_for_timeout(700)
    cleared34 = page.evaluate(COMPOSER_VALUE_JS)
    posts34 = page.evaluate("() => window.__draftPosts.slice()")
    stale34 = [p for p in posts34 if p[0] == 'sid-Y' and p[1] == 'alter Entwurf']
    check(cleared34 == '',
          f"check34: a cleared composer stays empty after the suggestion send (got {cleared34!r})")
    check(stale34 == [],
          f"check34: the old draft is not autosaved over the cleared draft (got {posts34!r})")
    page.evaluate("""() => {
      window._postComposerDraftPayload = window.__realPostComposerDraftPayload;
      _loadingSessionId = null;
      S.session = { session_id: 'sid-A' };
      S.pendingFiles = [];
      renderTray();
      document.getElementById('msg').value = '';
    }""")

    # ── Check 35: an attachment-only draft is not hijacked by the shortcut ──
    # Greptile P1 (discussion_r5094386818): _composerHasContent() counts pending
    # files and staged context blocks as sendable content. With an empty text
    # field but a draft attachment/context, plain Ctrl/Cmd+Enter sends that draft;
    # the shortcut must stay out of the way instead of blocking boot.js's send
    # handler and sending the assistant's primary label.
    page.evaluate(SETUP_JS)  # restore the recording send() after check 34 replaced it
    page.evaluate(INJECT_ROW_JS, ["row35", _json(["Label statt Anhang"]), True])
    _wait(page, "() => { const r = document.querySelector('[data-test-row=\\\"row35\\\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }")
    page.evaluate("""() => {
      window.__sendCalls.length = 0;
      window.__sendFiles.length = 0;
      document.getElementById('msg').value = '';
      S.pendingFiles = [new File(['x'], 'nur-anhang.pdf')];
      renderTray();
    }""")
    page.evaluate(FOCUS_MSG_JS)
    chord35 = "Meta+Enter" if sys.platform == "darwin" else "Control+Enter"
    page.keyboard.press(chord35)
    page.wait_for_timeout(300)
    sends35 = page.evaluate(SEND_CALLS_JS)
    files35 = page.evaluate("() => window.__sendFiles.slice()")
    state35 = page.evaluate(GROUP_STATE_JS, "row35")
    check("Label statt Anhang" not in sends35,
          f"check35: {chord35} with an attachment-only draft never sends the suggestion label (got {sends35!r})")
    check(["nur-anhang.pdf"] in files35,
          f"check35: {chord35} hands the attachment draft to the normal send path (got {files35!r})")
    check(not any(state35["disabledStates"]),
          f"check35: the group stays live after an attachment-only chord (got {state35['disabledStates']!r})")
    page.evaluate("""() => {
      if (S.pendingFiles) S.pendingFiles = [];
      renderTray();
      document.getElementById('msg').value = '';
      if (typeof window._clearPendingSelections === 'function') window._clearPendingSelections();
    }""")

    # Same guard for a draft that only carries a staged context block.
    page.evaluate(INJECT_ROW_JS, ["row35b", _json(["Label statt Kontext"]), True])
    _wait(page, "() => { const r = document.querySelector('[data-test-row=\\\"row35b\\\"]'); "
                "return r && r.querySelectorAll('.inline-suggestion-btn').length === 1; }")
    page.evaluate("""() => {
      window.__sendCalls.length = 0;
      window.__sendFiles.length = 0;
      document.getElementById('msg').value = '';
      S.pendingFiles = [];
      renderTray();
      _addNamedContextBlock('Nur Kontext');
    }""")
    page.evaluate(FOCUS_MSG_JS)
    page.keyboard.press(chord35)
    page.wait_for_timeout(300)
    sends35b = page.evaluate(SEND_CALLS_JS)
    state35b = page.evaluate(GROUP_STATE_JS, "row35b")
    check("Label statt Kontext" not in sends35b,
          f"check35: {chord35} with a context-only draft never sends the suggestion label (got {sends35b!r})")
    check(not any(state35b["disabledStates"]),
          f"check35: the group stays live after a context-only chord (got {state35b['disabledStates']!r})")
    page.evaluate("""() => {
      if (typeof window._clearPendingSelections === 'function') window._clearPendingSelections();
      S.pendingFiles = [];
      renderTray();
      document.getElementById('msg').value = '';
    }""")


def _narrow_checks(browser, base, check):
    """Narrow-viewport gate: AGENTS.md asks for desktop *and* narrow evidence and
    coverage of the relevant mobile interaction, so the buttons are exercised in
    a 390x844 touch context as well (wrapping labels + a real tap)."""
    ctx = browser.new_context(
        base_url=base,
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        device_scale_factor=2,
    )
    page = ctx.new_page()
    try:
        page.goto("/", wait_until="domcontentloaded")
        page.wait_for_selector("#msg", state="attached", timeout=15000)
        page.wait_for_timeout(800)
        page.evaluate(SETUP_JS)

        long_label = "Erst die Advisor-Variante einrichten und die Kosten später prüfen"
        labels = ["Ja, direkt einrichten", long_label, "Später"]
        page.evaluate(INJECT_ROW_JS, ["narrow1", _json(labels), True])
        _wait(page, "(rowId) => { const r = document.querySelector('[data-test-row=\"' + rowId + '\"]'); "
                    "return r && r.querySelectorAll('.inline-suggestion-btn').length === 3; }",
              arg="narrow1")

        metrics = page.evaluate("""() => {
          const group = document.querySelector('[data-test-row="narrow1"] .inline-suggestions');
          const btns = Array.from(group.querySelectorAll('.inline-suggestion-btn'));
          const rects = btns.map(b => b.getBoundingClientRect());
          const doc = document.documentElement;
          return {
            viewport: window.innerWidth,
            scrollWidth: doc.scrollWidth,
            groupOverflow: group.scrollWidth - group.clientWidth,
            buttonsInViewport: rects.every(r => r.left >= 0 && r.right <= window.innerWidth + 1),
            widestButtonRight: Math.max(...rects.map(r => r.right)),
            // Wrapped buttons start on a new row: more than one distinct top edge.
            rows: new Set(rects.map(r => Math.round(r.top))).size,
            kbdVisible: !!group.querySelector('.inline-suggestion-kbd') &&
              getComputedStyle(group.querySelector('.inline-suggestion-kbd')).display !== 'none',
            labelsFit: btns.every(b => b.scrollWidth <= b.clientWidth + 1),
          };
        }""")
        check(metrics["scrollWidth"] <= metrics["viewport"] + 1,
              f"narrow: the page does not overflow horizontally (got {metrics!r})")
        check(metrics["groupOverflow"] <= 0,
              f"narrow: the suggestion group does not overflow (got {metrics!r})")
        check(metrics["buttonsInViewport"] is True,
              f"narrow: every button stays inside the viewport (got {metrics!r})")
        check(metrics["rows"] > 1,
              f"narrow: long labels wrap onto more than one row (got {metrics!r})")
        check(metrics["labelsFit"] is True,
              f"narrow: no label is clipped inside its button (got {metrics!r})")
        check(metrics["kbdVisible"] is False,
              f"narrow: the keyboard hint is hidden on a touch pointer (got {metrics!r})")

        # A real tap on the second (long, wrapped) label must send that label.
        page.evaluate("() => { window.__sendCalls.length = 0; }")
        page.tap('[data-test-row="narrow1"] .inline-suggestion-btn:nth-of-type(2)')
        _wait(page, "() => window.__sendCalls.length === 1")
        tapped = page.evaluate(SEND_CALLS_JS)
        check(tapped == [long_label], f"narrow: a tap sends the wrapped label (got {tapped!r})")
    finally:
        ctx.close()


def _json(value):
    import json
    return json.dumps(value)


def _server_env(state_dir, port):
    """Env for a throwaway server: isolated state, no credentials, no password.

    Built through the shared helper so no inherited HERMES_* override or
    provider key from the invoking shell reaches the child server.
    """
    return browser_child_env(state_dir, extra={
        "HOME": state_dir,
        "HERMES_WEBUI_PORT": str(port),
        "HERMES_WEBUI_HOST": "127.0.0.1",
        "HERMES_WEBUI_STATE_DIR": state_dir,
        "HERMES_HOME": state_dir,
        "HERMES_BASE_HOME": state_dir,
        "HERMES_WEBUI_SKIP_ONBOARDING": "1",
        "HERMES_WEBUI_AGENT_DIR": os.path.join(state_dir, "no-agent"),
        # A password protecting a real, already-running WebUI must not gate
        # this throwaway test server behind /login too (the helper already
        # drops inherited HERMES_* vars; blank it explicitly as well).
        "HERMES_WEBUI_PASSWORD": "",
    })


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: playwright not installed", file=sys.stderr)
        return 2

    port = int(os.getenv("INLINE_SUGGESTIONS_PORT") or _free_port())
    base = f"http://127.0.0.1:{port}"
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    server_py = os.path.join(repo_root, "server.py")
    state_dir = tempfile.mkdtemp(prefix="hermes-inline-suggestions-")
    env = _server_env(state_dir, port)

    # A server already listening on the port would answer /health and the checks would
    # silently run against ITS code, not this checkout's. Refuse instead.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            print(f"SETUP FAIL: port {port} is already in use; set INLINE_SUGGESTIONS_PORT", file=sys.stderr)
            return 2

    log = open(os.path.join(state_dir, "server.log"), "w")
    proc = subprocess.Popen(
        [sys.executable, server_py], cwd=repo_root, env=env,
        stdout=log, stderr=subprocess.STDOUT,
        **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}),
    )
    try:
        if not _wait_for_health(base, timeout=30):
            print("SETUP FAIL: server did not become healthy in 30s", file=sys.stderr)
            log.flush()
            with open(os.path.join(state_dir, "server.log")) as f:
                print(f.read()[-2000:], file=sys.stderr)
            return 2

        failures = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]
            )
            ctx = browser.new_context(base_url=base, viewport={"width": 1280, "height": 900})
            page = ctx.new_page()
            console_errors = []
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: console_errors.append(str(e)))
            page.goto("/", wait_until="domcontentloaded")
            page.wait_for_selector("#msg", state="attached", timeout=15000)
            page.wait_for_timeout(1000)

            try:
                _run_checks(page, failures)
            except Exception as exc:  # noqa: BLE001 - surface as a failure, not a crash
                failures.append(f"  exception during checks: {exc!r}")

            meaningful = [e for e in console_errors if not _is_benign(e)]
            for e in meaningful:
                failures.append(f"  console/pageerror: {e}")

            # ── Narrow-viewport phase (AGENTS.md: desktop *and* narrow evidence,
            # plus the relevant mobile interaction). Same server, new mobile
            # context so the touch media queries really apply.
            narrow_failures = []

            def narrow_check(ok, msg):
                if ok:
                    print(f"OK  {msg}")
                else:
                    narrow_failures.append(f"  {msg}")

            try:
                _narrow_checks(browser, base, narrow_check)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"  exception during narrow checks: {exc!r}")
            failures.extend(narrow_failures)

            # ── Opt-out phase: HERMES_WEBUI_SUGGESTIONS=0 disables the feature on
            # both sides — no buttons in the DOM, raw block left visible, and the
            # server-side prompt stays out of the ephemeral system prompt.
            opt_port = _free_port()
            opt_state = tempfile.mkdtemp(prefix="hermes-inline-suggestions-off-")
            opt_env = _server_env(opt_state, opt_port)
            opt_env["HERMES_WEBUI_SUGGESTIONS"] = "0"
            opt_base = f"http://127.0.0.1:{opt_port}"
            opt_log = open(os.path.join(opt_state, "server.log"), "w")
            opt_proc = subprocess.Popen(
                [sys.executable, server_py], cwd=repo_root, env=opt_env,
                stdout=opt_log, stderr=subprocess.STDOUT,
            )
            try:
                if not _wait_for_health(opt_base, timeout=30):
                    failures.append("  opt-out: server did not become healthy")
                else:
                    ctx_off = browser.new_context(base_url=opt_base, viewport={"width": 1280, "height": 900})
                    page_off = ctx_off.new_page()
                    page_off.goto("/", wait_until="domcontentloaded")
                    page_off.wait_for_selector("#msg", state="attached", timeout=15000)
                    page_off.wait_for_timeout(800)
                    flag = page_off.evaluate("() => (window.__HERMES_CONFIG__ || {}).suggestionsEnabled")
                    if flag is not False:
                        failures.append(f"  opt-out: __HERMES_CONFIG__.suggestionsEnabled is {flag!r}, expected False")
                    page_off.evaluate(SETUP_JS)
                    page_off.evaluate(INJECT_ROW_JS, ["off-1", '["Ja", "Nein"]', False])
                    page_off.wait_for_timeout(700)
                    off_state = page_off.evaluate(GROUP_STATE_JS, "off-1")
                    if off_state and off_state["groupCount"] != 0:
                        failures.append(f"  opt-out: buttons rendered although disabled ({off_state['groupCount']})")
                    if off_state and off_state["preHidden"]:
                        failures.append("  opt-out: raw block was hidden although the feature is off")
                    print("OK  opt-out: HERMES_WEBUI_SUGGESTIONS=0 renders no buttons and keeps the block visible")
                    ctx_off.close()
            finally:
                opt_proc.terminate()
                try:
                    opt_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    opt_proc.kill()

            ctx.close()
            browser.close()

        if failures:
            print("\nINLINE SUGGESTIONS FAILED:", file=sys.stderr)
            print("\n".join(failures), file=sys.stderr)
            return 1
        print("\nINLINE SUGGESTIONS PASSED")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
