"""Opening a parent conversation marks its delegated subagent children read.

A delegated subagent is not a second conversation: its result comes back to the
parent as a hidden wakeup. Leaving the child unread kept the parent's sidebar dot
(the parent bubbles its children's unread state) as soon as the parent was no
longer the active row.

These tests load the real ``static/sessions.js`` functions into Node and drive
them the way ``loadSession`` does: a first visit, the same-session re-click guard
(``_sessionVisitHasUnreadState`` then ``_acknowledgeSessionVisit``), and a reload
(fresh in-memory state, same localStorage). They cover:

* opening, re-clicking and reloading a parent with an unread delegated child;
* a fork stays unread (#4946), and a child with new output is unread again;
* with All profiles on, another profile's same-id parent keeps its child unread;
* a child above transcript generation 0, a child that names the parent's
  pre-compression segment, and a delegated child of a delegated child.
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SESSIONS_JS = (ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

sys.path.insert(0, str(ROOT / "tests"))
import _unread_store_helpers as unread_store_helpers  # noqa: E402

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _extract(name: str) -> str:
    """Brace-match a top-level ``function name(...) { ... }`` definition."""
    marker = f"function {name}("
    start = SESSIONS_JS.index(marker)
    brace = SESSIONS_JS.index("{", start)
    depth = 0
    for i in range(brace, len(SESSIONS_JS)):
        ch = SESSIONS_JS[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return SESSIONS_JS[start:i + 1]
    raise AssertionError(f"could not brace-match {name}")


def _extract_optional(name: str) -> str:
    return _extract(name) if f"function {name}(" in SESSIONS_JS else ""


# Everything one browser tab holds in memory. A reload builds a new client over
# the same localStorage.
_CLIENT_FNS = [
    "_getSessionViewedCounts",
    "_saveSessionViewedCounts",
    "_setSessionViewedCount",
    "_getSessionCompletionUnread",
    "_saveSessionCompletionUnread",
    "_clearSessionCompletionUnread",
    "_hasSessionCompletionUnread",
    "_hasUnreadForSession",
    "_syncSessionListSnapshotOnVisit",
    "_acknowledgeSessionVisit",
    "_sessionVisitHasUnreadState",
]
# Added by this change; extracted when present so the same tests show the
# failures on master.
_OPTIONAL_FNS = [
    "_openedParentProfile",
    "_delegatedSubagentChildren",
    "_acknowledgeDelegatedSubagentChildren",
    "_delegatedSubagentChildrenUnread",
]

_HEADER = """
const _store = {};
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(_store, k) ? _store[k] : null),
  setItem: (k, v) => { _store[k] = String(v); },
  removeItem: (k) => { delete _store[k]; },
  key: (i) => Object.keys(_store)[i] ?? null,
  get length() { return Object.keys(_store).length; },
};
const SESSION_VIEWED_COUNTS_KEY = 'hermes-session-viewed-counts';
const SESSION_COMPLETION_UNREAD_KEY = 'hermes-session-completion-unread';
let S = { session: null, activeProfile: 'default' };
let _allSessions = [];
function renderSessionListFromCache() {}
function _repaintSidebarForBackgroundChurn() {}
function _forgetObservedStreamingSession() {}
"""


def _client_factory() -> str:
    fns = "\n".join(_extract(name) for name in _CLIENT_FNS)
    optional = "\n".join(_extract_optional(name) for name in _OPTIONAL_FNS)
    lineage = "\n".join(
        _extract(name) for name in ("_isChildSession", "_isDelegatedSubagentRow", "_profileMatchesActiveProfile")
    )
    return f"""
{lineage}
function makeClient() {{
  let _sessionViewedCounts = null;
  let _sessionCompletionUnread = null;
  const _sessionListSnapshotById = new Map();
  const _sessionStreamingById = new Map();
  {fns}
  {optional}
  {unread_store_helpers.BLOCK}
  const rowFor = (sid, profile) => _allSessions.find(
    (row) => row.session_id === sid && (!profile || (row.profile || '') === profile));
  const open = (sid, profile) => {{
    S.session = Object.assign({{}}, rowFor(sid, profile));
    _acknowledgeSessionVisit(sid, Number(S.session.message_count || 0), Number(S.session.last_message_at || 0));
  }};
  return {{
    // A sidebar render: the first sight of a row records its baseline, as the real list does.
    render: () => _allSessions.forEach((row) => _hasUnreadForSession(row)),
    open,
    // The same-session guard in loadSession: acknowledge only when something is unread.
    reclick: (sid) => {{
      if (_sessionVisitHasUnreadState(sid)) {{
        _acknowledgeSessionVisit(sid, Number(S.session.message_count || 0), Number(S.session.last_message_at || 0));
        return true;
      }}
      return false;
    }},
    unread: (sid, profile) => _hasUnreadForSession(rowFor(sid, profile)),
    ack: (sid, count, last) => _acknowledgeSessionVisit(sid, count, last),
  }};
}}
"""


def _run(body: str) -> dict:
    script = _HEADER + _client_factory() + body
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, f"node harness failed:\n{result.stderr}"
    return json.loads(result.stdout)


_ROWS = """
const parent = {session_id: 'p', message_count: 4, last_message_at: 10, source: 'webui'};
const child = (id, extra = {}) => Object.assign({
  session_id: id, parent_session_id: 'p', relationship_type: 'child_session',
  raw_source: 'subagent', message_count: 2, last_message_at: 9,
}, extra);
const fork = (id, extra = {}) => Object.assign({
  session_id: id, parent_session_id: 'p', relationship_type: 'fork',
  source: 'webui', message_count: 2, last_message_at: 9,
}, extra);
// Rows grow: new output in a session after the first render makes it unread.
const grow = (sid, by = 2, profile = null) => {
  for (const row of _allSessions) {
    if (row.session_id === sid && (!profile || row.profile === profile)) row.message_count += by;
  }
};
"""


def test_open_reclick_and_reload_clear_a_delegated_child():
    out = _run(_ROWS + """
_allSessions = [parent, child('sub')];
let tab = makeClient();
tab.render();
grow('sub');
const before = tab.unread('sub');
tab.open('p');
const afterOpen = tab.unread('sub');
// New output while the parent stays open: re-clicking it clears the child again.
grow('sub');
const beforeReclick = tab.unread('sub');
const acked = tab.reclick('p');
const afterReclick = tab.unread('sub');
const secondReclick = tab.reclick('p');
// Reload: new in-memory state, same localStorage.
S.session = null;
tab = makeClient();
tab.render();
const afterReload = tab.unread('sub');
// More output after the reload is unread again.
grow('sub');
const regrown = tab.unread('sub');
console.log(JSON.stringify({before, afterOpen, beforeReclick, acked, afterReclick, secondReclick, afterReload, regrown}));
""")
    assert out == {
        "before": True,
        "afterOpen": False,
        "beforeReclick": True,
        "acked": True,
        "afterReclick": False,
        "secondReclick": False,
        "afterReload": False,
        "regrown": True,
    }


def test_a_fork_keeps_its_own_unread_state():
    out = _run(_ROWS + """
_allSessions = [parent, child('sub'), fork('branch')];
const tab = makeClient();
tab.render();
grow('sub');
grow('branch');
tab.open('p');
console.log(JSON.stringify({sub: tab.unread('sub'), branch: tab.unread('branch'), reclick: tab.reclick('p')}));
""")
    assert out == {"sub": False, "branch": True, "reclick": False}


def test_another_profiles_same_id_parent_keeps_its_child_unread():
    out = _run(_ROWS + """
// All profiles on: profiles A and B both hold a parent 'p' (a cloned profile).
_allSessions = [
  Object.assign({}, parent, {profile: 'A'}),
  Object.assign({}, parent, {profile: 'B'}),
  child('sub-a', {profile: 'A'}),
  child('sub-b', {profile: 'B'}),
];
const tab = makeClient();
tab.render();
grow('sub-a');
grow('sub-b');
S.activeProfile = 'A';
tab.open('p', 'A');
const opened = {a: tab.unread('sub-a', 'A'), b: tab.unread('sub-b', 'B')};
// Re-clicking A's parent does not touch B's child either.
grow('sub-b');
const reclick = tab.reclick('p');
console.log(JSON.stringify({opened, reclick, b: tab.unread('sub-b', 'B')}));
""")
    assert out == {"opened": {"a": False, "b": True}, "reclick": False, "b": True}


def test_a_child_above_transcript_generation_zero_is_cleared():
    out = _run(_ROWS + """
_allSessions = [parent, child('sub', {transcript_generation: 2, transcript_generation_baseline: 0, message_count: 1})];
const tab = makeClient();
tab.render();
grow('sub', 3);
const before = tab.unread('sub');
tab.open('p');
const after = tab.unread('sub');
// The visit left a polling snapshot for the child without its generation. A
// re-click must still acknowledge in generation 2, not generation 0.
grow('sub', 2);
const beforeReclick = tab.unread('sub');
tab.reclick('p');
console.log(JSON.stringify({before, after, beforeReclick, afterReclick: tab.unread('sub')}));
""")
    assert out == {"before": True, "after": False, "beforeReclick": True, "afterReclick": False}


def test_a_child_of_the_pre_compression_segment_is_cleared():
    out = _run(_ROWS + """
// The open conversation 'p' is the tip of a compressed lineage rooted at 'p0'.
// The child names the old segment; the sidebar attaches it to 'p' by the tip id.
_allSessions = [
  Object.assign({}, parent, {_lineage_root_id: 'p0'}),
  child('by-tip', {parent_session_id: 'p0', _parent_lineage_tip_id: 'p'}),
  child('by-root', {parent_session_id: 'p0', _parent_lineage_root_id: 'p0'}),
];
const tab = makeClient();
tab.render();
grow('by-tip');
grow('by-root');
tab.open('p');
console.log(JSON.stringify({tip: tab.unread('by-tip'), root: tab.unread('by-root')}));
""")
    assert out == {"tip": False, "root": False}


def test_a_nested_delegated_child_is_cleared_but_not_through_a_fork():
    out = _run(_ROWS + """
_allSessions = [
  parent,
  child('sub'),
  child('subsub', {parent_session_id: 'sub'}),
  fork('branch'),
  child('under-fork', {parent_session_id: 'branch'}),
];
const tab = makeClient();
tab.render();
for (const sid of ['sub', 'subsub', 'branch', 'under-fork']) grow(sid);
tab.open('p');
console.log(JSON.stringify({
  sub: tab.unread('sub'),
  subsub: tab.unread('subsub'),
  branch: tab.unread('branch'),
  underFork: tab.unread('under-fork'),
}));
""")
    assert out == {"sub": False, "subsub": False, "branch": True, "underFork": True}


def test_a_parent_without_a_profile_uses_the_active_profile():
    out = _run(_ROWS + """
// The open session carries no profile: the active profile decides, so B's
// child is not acknowledged.
_allSessions = [
  Object.assign({}, parent, {profile: 'A'}),
  Object.assign({}, parent, {profile: 'B'}),
  child('sub-a', {profile: 'A'}),
  child('sub-b', {profile: 'B'}),
];
const tab = makeClient();
tab.render();
grow('sub-a');
grow('sub-b');
S.activeProfile = 'A';
S.session = {session_id: 'p', message_count: 4};
tab.ack('p', 4, 10);
const named = {a: tab.unread('sub-a', 'A'), b: tab.unread('sub-b', 'B')};
// Neither the session nor the client names a profile: 'default', not every profile.
grow('sub-a');
S.activeProfile = '';
tab.ack('p', 4, 10);
console.log(JSON.stringify({named, unnamed: {a: tab.unread('sub-a', 'A'), b: tab.unread('sub-b', 'B')}}));
""")
    assert out == {"named": {"a": False, "b": True}, "unnamed": {"a": True, "b": True}}
