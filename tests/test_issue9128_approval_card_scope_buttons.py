"""#9128: the approval card honours the scope flags the approval offered.

``showApprovalCard`` always rendered all four answer buttons. The narrowing
happened only on the server, in ``_scope_offered_by_entry`` (``api/routes.py``),
AFTER the click — so a card could offer "Always allow" for an approval that
never offered a permanent scope, and the click quietly became "Allow session".

The card now hides a choice the approval did not offer:

* ``allow_permanent: false``  -> no "Always allow"
* ``allow_session: false`` or ``smart_denied`` -> no "Allow session" and no "Always allow"

Entries from older producers that omit the flags keep the existing behaviour
(all four buttons). The backend keeps enforcing the same restrictions.

These tests drive the real ``showApprovalCard`` out of ``static/messages.js``
in node.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MESSAGES_JS = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _extract_fn(src: str, name: str, prefix: str = "function ") -> str:
    start = src.index(f"{prefix}{name}(")
    paren = src.index("(", start)
    paren_depth = 0
    for i in range(paren, len(src)):
        if src[i] == "(":
            paren_depth += 1
        elif src[i] == ")":
            paren_depth -= 1
            if paren_depth == 0:
                brace = src.index("{", i + 1)
                break
    else:
        raise AssertionError(f"{name} parameter list not closed")
    depth = 0
    for i in range(brace, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
    raise AssertionError(f"{name} body not closed")


def _run_node(script: str) -> dict:
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
        tf.write(script)
        script_path = tf.name
    try:
        result = subprocess.run(
            [NODE, script_path],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    finally:
        Path(script_path).unlink(missing_ok=True)


def _card_driver(flags: dict, updates: tuple[dict, ...] = ()) -> dict:
    """Render approval cards in sequence and report the final visible buttons."""
    card_fn = _extract_fn(MESSAGES_JS, "showApprovalCard")
    scopes_fn = _extract_fn(MESSAGES_JS, "_approvalOfferedScopes")
    sync_fn = _extract_fn(MESSAGES_JS, "_syncApprovalScopeButtons")
    script = f"""
const output = {{}};
const S = {{ session: {{ session_id: 'sess-1' }} }};
const _approvalPromptGenerationBySession = new Map();
const _approvalPendingBySession = new Map();
let _approvalSessionId = 'sess-1';
let _approvalCurrentId = 'appr-1';
let _approvalResponding = null;
let _approvalClearedOwner = null;
let _approvalDisplayedOwner = null;
let _approvalSignature = '';
let _approvalVisibleSince = 0;
let _approvalHideTimer = null;
let _loadSessionGeneration = 1;

function makeButton(id) {{
  return {{
    id,
    disabled: false,
    hidden: false,
    style: {{ display: '' }},
    attributes: {{}},
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    removeAttribute(name) {{ delete this.attributes[name]; }},
    classList: {{
      values: new Set(),
      add(value) {{ this.values.add(value); }},
      remove(value) {{ this.values.delete(value); }},
      contains(value) {{ return this.values.has(value); }},
    }},
  }};
}}

const buttons = new Map();
['approvalBtnOnce','approvalBtnSession','approvalBtnAlways','approvalBtnDeny'].forEach(id => buttons.set(id, makeButton(id)));
const card = {{
  classList: {{
    values: new Set(),
    add(value) {{ this.values.add(value); }},
    remove(value) {{ this.values.delete(value); }},
    contains(value) {{ return this.values.has(value); }},
    toggle(value, force) {{
      if (force === undefined) {{
        if (this.values.has(value)) this.values.delete(value);
        else this.values.add(value);
      }} else if (force) this.values.add(value);
      else this.values.delete(value);
    }},
  }},
  hidden: false,
  attributes: {{}},
  setAttribute(name, value) {{ this.attributes[name] = String(value); }},
  removeAttribute(name) {{ delete this.attributes[name]; }},
  querySelector() {{ return null; }},
}};
const elements = {{
  approvalCard: card,
  approvalDesc: {{ textContent: '' }},
  approvalCmd: {{ textContent: '' }},
  approvalCounter: {{ textContent: '', style: {{ display: '' }} }},
  approvalBtnOnce: buttons.get('approvalBtnOnce'),
  approvalBtnSession: buttons.get('approvalBtnSession'),
  approvalBtnAlways: buttons.get('approvalBtnAlways'),
  approvalBtnDeny: buttons.get('approvalBtnDeny'),
  msg: {{}},
}};
function $(id) {{ return elements[id] || null; }}
const document = {{ activeElement: null }};
function setTimeout(fn) {{ return 0; }}
function syncTopbar() {{}}
function _clearApprovalHideTimer() {{}}
function _syncApprovalCollapseButton() {{}}
function _syncApprovalTranscriptSpace() {{}}
function _setPromptFlyoutHidden() {{}}
function _setApprovalControlsDisabled() {{}}
function _rememberApprovalPending(pending) {{ return 'sess-1'; }}
function _isApprovalDismissed() {{ return false; }}
function _notifyPromptCard() {{}}
function _approvalPromptBelongsToActiveSession() {{ return true; }}
function _approvalOwnerForPending() {{ return null; }}
function _approvalResponseMatches() {{ return false; }}
function applyLocaleToDOM() {{}}
const t = (key) => key;

{scopes_fn}

{sync_fn}

{card_fn}

const basePending = {{
  command: 'rm -rf /tmp/issue-9128',
  pattern_key: 'recursive delete',
  pattern_keys: ['recursive delete'],
  description: 'recursive delete',
}};
const render = (flags, index) => {{
  const pending = Object.assign({{}}, basePending, {{
    approval_id: 'appr-' + (index + 1),
  }}, flags);
  showApprovalCard(pending, 1);
}};
render({json.dumps(flags)}, 0);
{json.dumps(list(updates))}.forEach((flags, index) => render(flags, index + 1));

const visible = (btn) => btn && !btn.hidden && btn.style.display !== 'none';
output.once = visible(elements.approvalBtnOnce);
output.session = visible(elements.approvalBtnSession);
output.always = visible(elements.approvalBtnAlways);
output.deny = visible(elements.approvalBtnDeny);
console.log(JSON.stringify(output));
"""
    return _run_node(script)


def test_a_card_without_flags_keeps_all_four_buttons():
    """An entry from an older producer omits the flags: the card must not
    change its behaviour."""
    out = _card_driver({})
    assert out == {"once": True, "session": True, "always": True, "deny": True}


def test_an_entry_offering_both_scopes_keeps_all_four_buttons():
    out = _card_driver({"allow_session": True, "allow_permanent": True})
    assert out == {"once": True, "session": True, "always": True, "deny": True}


def test_always_is_hidden_when_no_permanent_scope_was_offered():
    out = _card_driver({"allow_session": True, "allow_permanent": False})
    assert out["always"] is False
    assert out["session"] is True
    assert out["once"] is True and out["deny"] is True


def test_session_is_hidden_when_no_session_scope_was_offered():
    out = _card_driver({"allow_session": False, "allow_permanent": True})
    assert out["session"] is False
    assert out["always"] is False
    assert out["once"] is True and out["deny"] is True


@pytest.mark.parametrize(
    "flags",
    [
        {"allow_session": False, "allow_permanent": True},
        {"allow_session": False},
        {"smart_denied": True},
        {"smart_denied": True, "allow_permanent": True},
    ],
    ids=["no-session", "no-session-legacy-permanent", "smart-denied-legacy", "smart-denied-permanent"],
)
def test_always_is_hidden_when_the_effective_session_scope_is_once(flags):
    """The backend narrows both session and always to once for these entries."""
    out = _card_driver(flags)
    assert out["session"] is False
    assert out["always"] is False
    assert out["once"] is True and out["deny"] is True


def test_both_scope_buttons_are_hidden_for_a_one_operation_entry():
    out = _card_driver({"allow_session": False, "allow_permanent": False})
    assert out["session"] is False and out["always"] is False
    assert out["once"] is True and out["deny"] is True


def test_session_is_hidden_for_a_smart_denied_entry():
    """A smart-DENY owner override is one operation: the owner may still let
    this one command through, but not for a session."""
    out = _card_driver({"smart_denied": True, "allow_session": False, "allow_permanent": False})
    assert out["session"] is False
    assert out["always"] is False
    assert out["once"] is True and out["deny"] is True


def test_smart_denied_alone_hides_the_session_button():
    """``smart_denied`` hides "Allow session" on its own: the backend's scope
    rule treats a smart-denied entry as one operation."""
    out = _card_driver({"smart_denied": True})
    assert out["session"] is False


def test_the_once_and_deny_buttons_are_never_hidden():
    """Every approval can still be answered once or denied."""
    for flags in ({}, {"allow_session": False, "allow_permanent": False}, {"smart_denied": True}):
        out = _card_driver(flags)
        assert out["once"] is True, flags
        assert out["deny"] is True, flags


def test_a_restrictive_card_update_restores_hidden_scope_buttons():
    """A later ordinary approval must make both scope buttons visible again."""
    out = _card_driver(
        {"allow_session": False, "allow_permanent": False},
        updates=({"allow_session": True, "allow_permanent": True},),
    )
    assert out == {"once": True, "session": True, "always": True, "deny": True}
