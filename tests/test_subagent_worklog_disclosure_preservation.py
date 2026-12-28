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
        "_worklogDetailBaseKey",
        "_worklogDetailDisclosureKeyForElement",
        "_captureWorklogDetailDisclosureState",
        "_restoreWorklogDetailDisclosureState",
        "_toggleActivityGroup",
        "_toggleToolWorklogGroup",
        "_filterNewWorklogTools",
        "_toolIdentity",
        "_appendWorklogStep",
    ]
    optional = (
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
          row.setAttribute('data-tool-id', tc.tid || tc.id || tc.tool_call_id || '');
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
