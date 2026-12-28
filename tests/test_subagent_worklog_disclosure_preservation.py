"""Production-path regressions: explicit worklog disclosure choices survive
navigation, cache restores, updates and reloads, and default expansion stays
separate from explicit user clicks.

Drives the real extracted functions from static/ui.js without depending on any
PR-only helper so every case passes on frozen master, fails on 51ccefb46, and
passes after the repair.
"""

from __future__ import annotations

import json
import textwrap

from tests.test_anchor_fallback_ownership import (
    _function_source,
    _render_messages_harness,
    _run_node_script,
    _ui_js,
)
from tests.test_settled_worklog_awaiting_answer import (
    ENDED_SUBAGENT,
    RUNNING_SUBAGENT,
)

USER = {"role": "user", "content": "go"}
ANSWER = {"role": "assistant", "content": "done"}


def _tool_only_call(i: int, *, reasoning: str = "", content: str = "") -> dict:
    return {
        "role": "assistant",
        "content": content,
        "reasoning": reasoning,
        "tool_calls": [
            {"id": f"t{i}", "function": {"name": "terminal", "arguments": "{}"}}
        ],
    }


def _tool_result(i: int) -> dict:
    return {"role": "tool", "tool_call_id": f"t{i}", "content": "{}"}


THREE_TOOL_ONLY = [
    USER,
    _tool_only_call(1), _tool_result(1),
    _tool_only_call(2), _tool_result(2),
    _tool_only_call(3), _tool_result(3),
]

OTHER_SESSION = {"session_id": "other-webui", "source_tag": "webui", "raw_source": "webui"}
OTHER_MESSAGES = [USER, ANSWER]


def _optional_sources(ui: str, names: tuple[str, ...]) -> str:
    chunks = []
    for name in names:
        if f"function {name}(" in ui:
            chunks.append(_function_source(ui, name))
    return "\n".join(chunks)


def _production_disclosure_prelude() -> str:
    ui = _ui_js()
    required = [
        "_activityDisclosureStorageKey",
        "_readActivityDisclosureState",
        "_writeActivityDisclosureState",
        "_assistantMessageBelongsInWorklog",
        "_assistantThinkingBelongsInWorklog",
        "_setWorklogDetailDisclosureOpen",
        "_worklogDetailDisclosureIsOpen",
        "_worklogDetailHashKey",
        "_worklogDetailBaseKey",
        "_worklogDetailDisclosureKeyForElement",
        "_captureWorklogDetailDisclosureState",
        "_restoreWorklogDetailDisclosureState",
        "_toggleActivityGroup",
        "_toggleToolWorklogGroup",
        "_filterNewWorklogTools",
        "_toolIdentity",
        "_toolDisclosureIdentity",
        "_appendWorklogStep",
    ]
    optional = (
        "_toolGroupCallKeys",
        "_readToolGroupChoice",
        "_writeToolGroupChoice",
        "_toolGroupDisclosureKey",
        "_readToolGroupDisclosureState",
        "_writeToolGroupDisclosureState",
        "_openToolOnlySubagentWorklog",
    )
    extracted = "\n".join([
        *(_function_source(ui, name) for name in required),
        _optional_sources(ui, optional),
    ])
    return textwrap.dedent(f"""
        const _store = Object.create(null);
        const localStorage = {{
          getItem: (k) => (Object.prototype.hasOwnProperty.call(_store, k) ? _store[k] : null),
          setItem: (k, v) => {{ _store[k] = String(v); }},
          removeItem: (k) => {{ delete _store[k]; }},
          clear: () => {{ for (const k of Object.keys(_store)) delete _store[k]; }},
        }};
        const _activityDisclosureStoragePrefix = 'hermes-activity-disclosure:';
        const _materializeDeferredWorklogRows = () => false;
        const _onLiveActivityToggle = () => {{}};
        FakeClassList.prototype.toggle = function (name, force) {{
          const on = force === undefined ? !this.contains(name) : !!force;
          if (on) this.add(name); else this.remove(name);
          return on;
        }};
        Object.defineProperty(FakeElement.prototype, 'lastElementChild', {{
          get() {{ return this.children.length ? this.children[this.children.length - 1] : null; }},
          configurable: true,
        }});
        const _worklogDetailDisclosureSelector = '.thinking-card,.tool-card,.tool-group[data-tool-worklog-tool-group="1"],.tool-worklog-tool-group';
        function _worklogDetailsExpandedDefault() {{ return false; }}
        function _worklogDetailScrollableBody() {{ return null; }}
        function _thinkingRowIsLive() {{ return false; }}
        function _worklogDetailTextKey(v, n) {{ return String(v || '').trim().slice(0, n || 160); }}
        function _assistantReasoningPayloadText(msg) {{ return String((msg && (msg.reasoning_content || msg.reasoning)) || '').trim(); }}
        function _worklogReasoningTextFromMessage(msg) {{ return _assistantReasoningPayloadText(msg); }}
        function _appendWorklogReason(list, anchor) {{
          const txt = anchor && anchor._proseText ? String(anchor._proseText) : '';
          if (!txt) return null;
          const el = document.createElement('div');
          el.className = 'wl-reason';
          el.textContent = txt;
          list.appendChild(el);
          return el;
        }}
        function _thinkingActivityNode(text) {{
          const row = document.createElement('div');
          row.className = 'agent-activity-thinking';
          row.textContent = String(text || '');
          return row;
        }}
        function buildToolCard(tc) {{
          const row = document.createElement('div');
          row.className = 'tool-card-row';
          const dk = typeof _toolDisclosureIdentity === 'function' ? _toolDisclosureIdentity(tc) : '';
          if (dk) row.setAttribute('data-tool-disclosure-key', dk);
          return row;
        }}
        function _syncToolRowsContainer(tools) {{
          const existing = tools.children.find((c) => c.classList.contains('tool-group'));
          const rows = [];
          for (const child of [...tools.children]) {{
            if (child.classList.contains('tool-card-row')) {{
              rows.push(child);
              child.remove();
            }} else if (child.classList.contains('tool-group')) {{
              const tgRows = child.querySelector('.tg-rows');
              if (tgRows) {{
                for (const r of [...tgRows.children]) {{ rows.push(r); r.remove(); }}
              }}
              child.remove();
            }}
          }}
          if (rows.length <= 1) {{
            rows.forEach((r) => tools.appendChild(r));
            return;
          }}
          const wasOpen = !!(existing && existing.classList.contains('open'));
          const open = wasOpen || _worklogDetailsExpandedDefault();
          const tg = document.createElement('div');
          tg.className = 'tool-group' + (open ? ' open' : ' tool-worklog-tool-group-collapsed');
          tg.setAttribute('data-tool-worklog-tool-group', '1');
          tg.setAttribute('data-tool-group-disclosure-key', 'step:0');
          const head = document.createElement('button');
          head.className = 'tool-group-head tool-worklog-tool-group-head';
          head.setAttribute('aria-expanded', open ? 'true' : 'false');
          const body = document.createElement('div');
          body.className = 'tool-group-body tool-worklog-tool-group-body';
          const rowsEl = document.createElement('div');
          rowsEl.className = 'tg-rows tool-worklog-tool-group-rows';
          rows.forEach((r) => rowsEl.appendChild(r));
          body.appendChild(rowsEl);
          tg.appendChild(head);
          tg.appendChild(body);
          tools.appendChild(tg);
          const savedOpen = typeof _readToolGroupDisclosureState === 'function' ? _readToolGroupDisclosureState(tg) : null;
          if (savedOpen === 'open' || savedOpen === 'closed') {{
            _setWorklogDetailDisclosureOpen(tg, savedOpen === 'open');
          }}
        }}
        const _origEnsure = ensureActivityGroup;
        ensureActivityGroup = function (parent, opts) {{
          const g = _origEnsure(parent, opts);
          const key = (opts && opts.activityKey) || ('wl:' + (opts && opts.anchor ? opts.anchor.getAttribute('data-msg-idx') : parent.children.length));
          g.setAttribute('data-tool-worklog-group', '1');
          g.setAttribute('data-activity-disclosure-key', key);
          g.setAttribute('data-tool-worklog-key', key);
          let collapsed = !!(opts && opts.collapsed);
          const saved = _readActivityDisclosureState(key);
          if (opts && opts.honourSavedDisclosure === true && saved) collapsed = saved === 'closed';
          g.setAttribute('data-collapsed', collapsed ? 'true' : 'false');
          g.classList.toggle('tool-call-group-collapsed', collapsed);
          g.classList.toggle('open', !collapsed);
          return g;
        }};
        {extracted}
        function _wipeDom() {{
          elements.msgInner.children = [];
          elements.msgInner.innerHTML = '';
          _sessionHtmlCache.clear();
          _sessionHtmlCacheSid = null;
        }}
        function _toggleInnerClosed(tg) {{
          const head = tg.querySelector('.tool-group-head');
          if (tg.classList.contains('open')) {{
            _toggleToolWorklogGroup(head);
          }} else {{
            _toggleToolWorklogGroup(head);
            _toggleToolWorklogGroup(head);
          }}
        }}
        function _inspectInner() {{
          const tg = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
          return {{
            open: tg.classList.contains('open'),
            collapsed: tg.classList.contains('tool-worklog-tool-group-collapsed'),
            aria: tg.querySelector('.tool-group-head')?.getAttribute('aria-expanded'),
          }};
        }}
    """)


def _run(session: dict, messages: list[dict], body: str):
    script = "\n".join([
        textwrap.dedent(_render_messages_harness()),
        _production_disclosure_prelude(),
        f"S = {{ session: {json.dumps(session)}, messages: {json.dumps(messages)}, toolCalls: [], busy: false }};",
        "renderMessages();",
        textwrap.dedent(body).strip(),
    ])
    return json.loads(_run_node_script(script))


def test_explicit_inner_close_invalidates_cache_and_survives_session_switch_and_reload():
    body = f"""
        const sid = S.session.session_id;
        _sessionHtmlCache.set(sid, {{ html: 'cached-before-click' }});
        const firstTg = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        _toggleInnerClosed(firstTg);
        const afterClick = _inspectInner();
        const cacheRetained = _sessionHtmlCache.has(sid);
        // Simulate loadSession() navigating away (wipes #msgInner) and navigating back.
        S = {{ session: {json.dumps(OTHER_SESSION)}, messages: {json.dumps(OTHER_MESSAGES)}, toolCalls: [], busy: false }};
        elements.msgInner.innerHTML = '';
        renderMessages();
        S = {{ session: {json.dumps(RUNNING_SUBAGENT)}, messages: {json.dumps(THREE_TOOL_ONLY)}, toolCalls: [], busy: false }};
        elements.msgInner.innerHTML = '';
        renderMessages();
        const afterSwitch = _inspectInner();
        console.log(JSON.stringify({{ afterClick, cacheRetained, afterSwitch }}));
    """
    res = _run(RUNNING_SUBAGENT, THREE_TOOL_ONLY, body)
    assert res["afterClick"] == {"open": False, "collapsed": True, "aria": "false"}
    assert res["afterSwitch"] == {"open": False, "collapsed": True, "aria": "false"}
    # On frozen master inner was never auto-opened; on PR head cache must not serve stale open HTML.
    if "_openToolOnlySubagentWorklog" in _ui_js():
        assert res["cacheRetained"] is False


def test_ended_unanswered_explicit_inner_close_survives_full_reload():
    body = f"""
        const firstTg = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        _toggleInnerClosed(firstTg);
        // Simulate a fresh page reload (empty DOM, empty memory cache, preserved localStorage).
        _wipeDom();
        S = {{ session: {json.dumps(ENDED_SUBAGENT)}, messages: {json.dumps(THREE_TOOL_ONLY)}, toolCalls: [], busy: false }};
        renderMessages();
        console.log(JSON.stringify(_inspectInner()));
    """
    assert _run(ENDED_SUBAGENT, THREE_TOOL_ONLY, body) == {
        "open": False,
        "collapsed": True,
        "aria": "false",
    }


def test_default_expansion_does_not_leak_when_thinking_arrives_or_turn_settles():
    with_thinking = [
        *THREE_TOOL_ONLY,
        _tool_only_call(4, reasoning="planning next step"),
        _tool_result(4),
    ]
    settled_msgs = [*THREE_TOOL_ONLY, ANSWER]
    body = f"""
        // Never click inner tool group; update in-place with thinking (no longer tool-only).
        S.messages = {json.dumps(with_thinking)};
        renderMessages();
        const afterThinking = _inspectInner();
        // Reset to fresh tool-only, then settle with a final answer in-place.
        elements.msgInner.innerHTML = '';
        S = {{ session: {json.dumps(RUNNING_SUBAGENT)}, messages: {json.dumps(THREE_TOOL_ONLY)}, toolCalls: [], busy: false }};
        renderMessages();
        S = {{ session: {json.dumps(ENDED_SUBAGENT)}, messages: {json.dumps(settled_msgs)}, toolCalls: [], busy: false }};
        renderMessages();
        const afterSettle = _inspectInner();
        console.log(JSON.stringify({{ afterThinking, afterSettle }}));
    """
    res = _run(RUNNING_SUBAGENT, THREE_TOOL_ONLY, body)
    assert res["afterThinking"] == {"open": False, "collapsed": True, "aria": "false"}
    assert res["afterSettle"] == {"open": False, "collapsed": True, "aria": "false"}


def test_explicit_outer_open_on_answered_turn_does_not_force_inner_open_after_switch():
    settled_msgs = [*THREE_TOOL_ONLY, ANSWER]
    body = """
        // User explicitly opens outer worklog on an answered turn, leaving inner closed.
        const wg = elements.msgInner.querySelector('.tool-worklog-group');
        const key = wg.getAttribute('data-activity-disclosure-key');
        _writeActivityDisclosureState(key, true);
        _wipeDom();
        renderMessages();
        const afterSwitchOuterCollapsed = elements.msgInner.querySelector('.tool-worklog-group').classList.contains('tool-call-group-collapsed');
        console.log(JSON.stringify({ outerCollapsed: afterSwitchOuterCollapsed, inner: _inspectInner() }));
    """
    res = _run(ENDED_SUBAGENT, settled_msgs, body)
    assert res["outerCollapsed"] is False
    assert res["inner"] == {"open": False, "collapsed": True, "aria": "false"}


TURN1 = [
    USER,
    _tool_only_call(1), _tool_result(1),
    _tool_only_call(2), _tool_result(2),
    ANSWER,
]
TURN2 = [
    USER,
    _tool_only_call(3), _tool_result(3),
    _tool_only_call(4), _tool_result(4),
]
TURN3 = [
    USER,
    _tool_only_call(5), _tool_result(5),
    _tool_only_call(6), _tool_result(6),
]


def _tool_only_call_without_id(name: str = "terminal") -> dict:
    return {
        "role": "assistant",
        "content": "",
        "reasoning": "",
        "tool_calls": [{"id": "", "function": {"name": name, "arguments": "{}"}}],
    }


def test_prepending_earlier_messages_keeps_running_collapse_and_does_not_leak_to_older_group():
    body = f"""
        const tgBefore = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        _toggleInnerClosed(tgBefore);
        // Prepend earlier Turn 1 in-place (as _loadOlderMessages does).
        S.messages = {json.dumps(TURN1 + TURN2)};
        renderMessages();
        const afterClosePrepend = elements.msgInner.querySelectorAll('.tool-group[data-tool-worklog-tool-group="1"]').map(tg => ({{
          open: tg.classList.contains('open'),
          saved: typeof _readToolGroupDisclosureState === 'function' ? _readToolGroupDisclosureState(tg) : null,
        }}));
        // Verify the inverse: explicit OPEN on Turn 2 must not leak onto prepended Turn 1.
        localStorage.clear();
        _wipeDom();
        S = {{ session: {json.dumps(RUNNING_SUBAGENT)}, messages: {json.dumps(TURN2)}, toolCalls: [], busy: false }};
        renderMessages();
        const tg2 = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        const head2 = tg2.querySelector('.tool-group-head');
        _toggleToolWorklogGroup(head2);
        _toggleToolWorklogGroup(head2);
        S.messages = {json.dumps(TURN1 + TURN2)};
        renderMessages();
        const afterOpenPrepend = elements.msgInner.querySelectorAll('.tool-group[data-tool-worklog-tool-group="1"]').map(tg => ({{
          open: tg.classList.contains('open'),
          saved: typeof _readToolGroupDisclosureState === 'function' ? _readToolGroupDisclosureState(tg) : null,
        }}));
        console.log(JSON.stringify({{ afterClosePrepend, afterOpenPrepend }}));
    """
    res = _run(RUNNING_SUBAGENT, TURN2, body)
    assert res["afterClosePrepend"] == [
        {"open": False, "saved": None},
        {"open": False, "saved": "closed"},
    ]
    assert res["afterOpenPrepend"] == [
        {"open": False, "saved": None},
        {"open": True, "saved": "open"},
    ]


def test_shifted_window_on_later_visit_does_not_swap_state_between_groups():
    body = f"""
        const tgs1 = elements.msgInner.querySelectorAll('.tool-group[data-tool-worklog-tool-group="1"]');
        // Explicitly open Turn 1 inner group and explicitly collapse Turn 2 inner group.
        _toggleToolWorklogGroup(tgs1[0].querySelector('.tool-group-head'));
        _toggleInnerClosed(tgs1[1]);
        // Later visit: fresh DOM, window slid forward to [Turn 2 settled, Turn 3 running].
        _wipeDom();
        S = {{ session: {json.dumps(RUNNING_SUBAGENT)}, messages: {json.dumps(TURN2 + [ANSWER] + TURN3)}, toolCalls: [], busy: false }};
        renderMessages();
        const tgs2 = elements.msgInner.querySelectorAll('.tool-group[data-tool-worklog-tool-group="1"]').map(tg => ({{
          open: tg.classList.contains('open'),
          collapsed: tg.classList.contains('tool-worklog-tool-group-collapsed'),
          saved: typeof _readToolGroupDisclosureState === 'function' ? _readToolGroupDisclosureState(tg) : null,
        }}));
        console.log(JSON.stringify(tgs2));
    """
    res = _run(RUNNING_SUBAGENT, TURN1 + TURN2, body)
    assert res == [
        {"open": False, "collapsed": True, "saved": "closed"},
        {"open": True, "collapsed": False, "saved": None},
    ]


def test_appending_tools_and_live_to_settled_keep_same_durable_tool_group_key():
    extended = [*TURN2, _tool_only_call(7), _tool_result(7), _tool_only_call(8), _tool_result(8)]
    settled = [*extended, ANSWER]
    body = f"""
        const tgInitial = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        const keyInitial = _toolGroupDisclosureKey(tgInitial);
        const liveTg = document.createElement('div');
        liveTg.className = 'tool-group';
        liveTg.setAttribute('data-tool-worklog-tool-group', '1');
        const liveRow = document.createElement('div');
        liveRow.className = 'tool-card-row';
        liveRow.setAttribute('data-live-tid', 't3');
        liveTg.appendChild(liveRow);
        const keyLive = _toolGroupDisclosureKey(liveTg);
        _toggleInnerClosed(tgInitial);
        S.messages = {json.dumps(extended)};
        renderMessages();
        const tgExtended = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        const keyExtended = _toolGroupDisclosureKey(tgExtended);
        const openExtended = tgExtended.classList.contains('open');
        _wipeDom();
        S = {{ session: {json.dumps(ENDED_SUBAGENT)}, messages: {json.dumps(settled)}, toolCalls: [], busy: false }};
        renderMessages();
        const tgSettled = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        const keySettled = _toolGroupDisclosureKey(tgSettled);
        const openSettled = tgSettled.classList.contains('open');
        console.log(JSON.stringify({{ keyLive, keyInitial, keyExtended, keySettled, openExtended, openSettled }}));
    """
    res = _run(RUNNING_SUBAGENT, TURN2, body)
    assert res["keyLive"] == res["keyInitial"] == res["keyExtended"] == res["keySettled"]
    assert "assistant:" not in res["keyInitial"]
    assert res["openExtended"] is False
    assert res["openSettled"] is False


EARLIER_CALLS = [
    USER,
    _tool_only_call(1), _tool_result(1),
    _tool_only_call(2), _tool_result(2),
]
LATER_CALLS = [
    _tool_only_call(3), _tool_result(3),
    _tool_only_call(4), _tool_result(4),
]
_GROUP_STATES = """
        const groupStates = () => elements.msgInner.querySelectorAll('.tool-group[data-tool-worklog-tool-group="1"]').map(tg => ({
          open: tg.classList.contains('open'),
          rows: tg.querySelectorAll('.tool-card-row').length,
        }));
"""


def test_loading_earlier_calls_into_the_same_group_keeps_explicit_collapse():
    # The loaded window starts mid-turn, so older calls join the group already on screen.
    body = f"""
        {_GROUP_STATES}
        _toggleInnerClosed(elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]'));
        const before = groupStates();
        S.messages = {json.dumps(EARLIER_CALLS + LATER_CALLS)};
        renderMessages();
        const afterPrepend = groupStates();
        _wipeDom();
        renderMessages();
        console.log(JSON.stringify({{ before, afterPrepend, afterReload: groupStates() }}));
    """
    assert _run(RUNNING_SUBAGENT, LATER_CALLS, body) == {
        "before": [{"open": False, "rows": 2}],
        "afterPrepend": [{"open": False, "rows": 4}],
        "afterReload": [{"open": False, "rows": 4}],
    }


def test_collapse_with_all_calls_loaded_survives_a_later_mid_turn_window():
    body = f"""
        {_GROUP_STATES}
        _toggleInnerClosed(elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]'));
        _wipeDom();
        S.messages = {json.dumps(LATER_CALLS)};
        renderMessages();
        console.log(JSON.stringify(groupStates()));
    """
    assert _run(RUNNING_SUBAGENT, EARLIER_CALLS + LATER_CALLS, body) == [{"open": False, "rows": 2}]


def test_latest_explicit_choice_wins_after_the_group_grows():
    body = f"""
        {_GROUP_STATES}
        const inner = () => elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        _toggleInnerClosed(inner());
        S.messages = {json.dumps(EARLIER_CALLS + LATER_CALLS)};
        renderMessages();
        const afterAppend = groupStates();
        _toggleToolWorklogGroup(inner().querySelector('.tool-group-head'));
        _wipeDom();
        S = {{ session: {json.dumps(ENDED_SUBAGENT)}, messages: {json.dumps([*EARLIER_CALLS, *LATER_CALLS, ANSWER])}, toolCalls: [], busy: false }};
        S.session.session_id = {json.dumps(RUNNING_SUBAGENT["session_id"])};
        renderMessages();
        console.log(JSON.stringify({{ afterAppend, afterReopen: groupStates() }}));
    """
    assert _run(RUNNING_SUBAGENT, EARLIER_CALLS, body) == {
        "afterAppend": [{"open": False, "rows": 4}],
        # The answered turn defaults to closed, so only the saved choice can open it.
        "afterReopen": [{"open": True, "rows": 4}],
    }


def test_latest_click_wins_across_tabs_with_different_loaded_windows():
    # A refreshed tab closes the group with calls 1-4 loaded, then an older tab that still
    # shows only calls 1-2 reopens it. The later click must win on reload.
    body = f"""
        {_GROUP_STATES}
        let clock = 1700000000000;
        Date.now = () => (clock += 1000);
        const inner = () => elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        _toggleInnerClosed(inner());
        _wipeDom();
        S.messages = {json.dumps(EARLIER_CALLS)};
        renderMessages();
        if (!inner().classList.contains('open')) _toggleToolWorklogGroup(inner().querySelector('.tool-group-head'));
        else {{ _toggleInnerClosed(inner()); _toggleToolWorklogGroup(inner().querySelector('.tool-group-head')); }}
        _wipeDom();
        S.messages = {json.dumps(EARLIER_CALLS + LATER_CALLS)};
        renderMessages();
        console.log(JSON.stringify({{ groups: groupStates(), saved: _readToolGroupDisclosureState(inner()) }}));
    """
    assert _run(RUNNING_SUBAGENT, EARLIER_CALLS + LATER_CALLS, body) == {
        "groups": [{"open": True, "rows": 4}],
        "saved": "open",
    }


def test_collapse_survives_when_the_group_outgrows_the_loaded_window():
    # None of the calls on screen at the click are loaded later, and neither is the turn's start.
    much_later = [_tool_only_call(8), _tool_result(8), _tool_only_call(9), _tool_result(9)]
    body = f"""
        {_GROUP_STATES}
        const inner = () => elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        _toggleInnerClosed(inner());
        const revisit = (messages) => {{ _wipeDom(); S.messages = messages; renderMessages(); return groupStates(); }};
        const outgrown = revisit({json.dumps(much_later)});
        // A new turn whose start is loaded is a different group, so it still opens by default.
        const newTurn = revisit({json.dumps([USER, *much_later])});
        // Reopening the group restores the default for windows that start mid-turn.
        _wipeDom();
        S.messages = {json.dumps(EARLIER_CALLS)};
        renderMessages();
        _toggleInnerClosed(inner());
        _toggleToolWorklogGroup(inner().querySelector('.tool-group-head'));
        console.log(JSON.stringify({{ outgrown, newTurn, afterReopen: revisit({json.dumps(much_later)}) }}));
    """
    assert _run(RUNNING_SUBAGENT, EARLIER_CALLS, body) == {
        "outgrown": [{"open": False, "rows": 2}],
        "newTurn": [{"open": True, "rows": 2}],
        "afterReopen": [{"open": True, "rows": 2}],
    }


def test_tool_group_without_durable_identity_is_not_persisted_to_storage():
    no_id_turn = [USER, _tool_only_call_without_id("terminal"), _tool_only_call_without_id("read_file")]
    other_no_id_turn = [USER, _tool_only_call_without_id("search_files"), _tool_only_call_without_id("patch")]
    body = f"""
        const tg = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        const keyNoId = _toolGroupDisclosureKey(tg);
        _toggleInnerClosed(tg);
        const storeKeys = Object.keys(_store);
        _wipeDom();
        S = {{ session: {json.dumps(RUNNING_SUBAGENT)}, messages: {json.dumps(other_no_id_turn)}, toolCalls: [], busy: false }};
        renderMessages();
        const laterOpen = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]').classList.contains('open');
        const streamWg = document.createElement('div');
        streamWg.className = 'tool-worklog-group';
        streamWg.setAttribute('data-tool-worklog-group', '1');
        streamWg.setAttribute('data-anchor-stream-id', 'stream-abc');
        streamWg.setAttribute('data-activity-disclosure-key', 'assistant:1');
        const streamTg = document.createElement('div');
        streamTg.className = 'tool-group';
        streamTg.setAttribute('data-tool-worklog-tool-group', '1');
        streamTg.setAttribute('data-tool-group-disclosure-key', 'step:0');
        streamWg.appendChild(streamTg);
        const keyWithStream = _toolGroupDisclosureKey(streamTg);
        console.log(JSON.stringify({{ keyNoId, storeKeys, laterOpen, keyWithStream }}));
    """
    res = _run(RUNNING_SUBAGENT, no_id_turn, body)
    assert res["keyNoId"] == ""
    assert res["storeKeys"] == []
    assert res["laterOpen"] is True
    assert res["keyWithStream"] == "tool-group:stream:stream-abc:step:0"
