"""Tool-only delegated subagent worklogs expand their inner tool group and never clip rows at 1600px."""

from __future__ import annotations

import json
import re
import textwrap

from tests.test_anchor_fallback_ownership import (
    ROOT, _function_source, _render_messages_harness, _run_node_script, _ui_js,
)
from tests.test_settled_worklog_awaiting_answer import (
    ENDED_SUBAGENT, RUNNING_SUBAGENT, WEBUI_SESSION,
)

USER = {"role": "user", "content": "go"}
ANSWER = {"role": "assistant", "content": "done"}


def _tool_only_call(i: int, *, reasoning: str = "", content: str = "") -> dict:
    return {
        "role": "assistant",
        "content": content,
        "reasoning": reasoning,
        "tool_calls": [{"id": f"t{i}", "function": {"name": "terminal", "arguments": "{}"}}],
    }


def _tool_result(i: int) -> dict:
    return {"role": "tool", "tool_call_id": f"t{i}", "content": "{}"}


THREE_TOOL_ONLY = [
    USER,
    _tool_only_call(1), _tool_result(1),
    _tool_only_call(2), _tool_result(2),
    _tool_only_call(3), _tool_result(3),
]

TWO_TURNS_TOOL_ONLY = [
    USER,
    _tool_only_call(1), _tool_result(1),
    _tool_only_call(2), _tool_result(2),
    ANSWER,
    USER,
    _tool_only_call(3), _tool_result(3),
    _tool_only_call(4), _tool_result(4),
]


def _harness_prelude() -> str:
    ui = _ui_js()
    names = [
        "_assistantMessageBelongsInWorklog",
        "_assistantThinkingBelongsInWorklog",
        "_setWorklogDetailDisclosureOpen",
        "_worklogDetailDisclosureIsOpen",
        "_worklogDetailBaseKey",
        "_worklogDetailDisclosureKeyForElement",
        "_captureWorklogDetailDisclosureState",
        "_restoreWorklogDetailDisclosureState",
        "_filterNewWorklogTools",
        "_toolIdentity",
        "_appendWorklogStep",
    ]
    if "function _openToolOnlySubagentWorklog(" in ui:
        names.append("_openToolOnlySubagentWorklog")
    extracted = "\n".join(_function_source(ui, name) for name in names)
    return textwrap.dedent(f"""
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
        }}
        const _origEnsure = ensureActivityGroup;
        ensureActivityGroup = function (parent, opts) {{
          const g = _origEnsure(parent, opts);
          g.setAttribute('data-tool-worklog-group', '1');
          g.setAttribute('data-activity-disclosure-key', 'wl:' + (opts && opts.anchor ? opts.anchor.getAttribute('data-msg-idx') : parent.children.length));
          if (opts && opts.collapsed) g.classList.add('tool-call-group-collapsed');
          return g;
        }};
        {extracted}
    """)


def _run(session: dict, messages: list[dict], body: str, *, extra_prelude: str = ""):
    script = "\n".join([
        textwrap.dedent(_render_messages_harness()),
        _harness_prelude(),
        textwrap.dedent(extra_prelude),
        f"S = {{ session: {json.dumps(session)}, messages: {json.dumps(messages)}, toolCalls: [], busy: false }};",
        "renderMessages();",
        textwrap.dedent(body).strip(),
    ])
    return json.loads(_run_node_script(script))


INSPECT_GROUPS = """
const out = elements.msgInner.querySelectorAll('.tool-worklog-group').map((wg) => {
  const tgs = wg.querySelectorAll('.tool-group[data-tool-worklog-tool-group="1"]');
  return {
    outerCollapsed: wg.getAttribute('data-collapsed') === 'true' || wg.classList.contains('tool-call-group-collapsed'),
    running: wg.getAttribute('data-subagent-running') === '1',
    toolGroups: tgs.map((tg) => ({
      open: tg.classList.contains('open'),
      collapsedClass: tg.classList.contains('tool-worklog-tool-group-collapsed'),
      ariaExpanded: tg.querySelector('.tool-group-head')?.getAttribute('aria-expanded'),
      rows: tg.querySelectorAll('.tool-card-row').length,
    })),
  };
});
console.log(JSON.stringify(out));
"""


def test_running_tool_only_subagent_expands_inner_tool_group():
    groups = _run(RUNNING_SUBAGENT, THREE_TOOL_ONLY, INSPECT_GROUPS)
    assert len(groups) == 1
    assert groups[0]["outerCollapsed"] is False
    assert groups[0]["running"] is True
    assert groups[0]["toolGroups"] == [
        {"open": True, "collapsedClass": False, "ariaExpanded": "true", "rows": 3}
    ]


def test_ended_unanswered_tool_only_subagent_expands_inner_tool_group():
    groups = _run(ENDED_SUBAGENT, THREE_TOOL_ONLY, INSPECT_GROUPS)
    assert len(groups) == 1
    assert groups[0]["outerCollapsed"] is False
    assert groups[0]["running"] is False
    assert groups[0]["toolGroups"] == [
        {"open": True, "collapsedClass": False, "ariaExpanded": "true", "rows": 3}
    ]


def test_answered_and_earlier_turns_keep_inner_tool_group_collapsed():
    settled = _run(ENDED_SUBAGENT, [*THREE_TOOL_ONLY, ANSWER], INSPECT_GROUPS)
    assert settled[0]["outerCollapsed"] is True
    assert settled[0]["toolGroups"][0]["open"] is False
    assert settled[0]["toolGroups"][0]["collapsedClass"] is True

    two_turns = _run(RUNNING_SUBAGENT, TWO_TURNS_TOOL_ONLY, INSPECT_GROUPS)
    assert len(two_turns) == 2
    assert two_turns[0]["outerCollapsed"] is True
    assert two_turns[0]["toolGroups"][0]["open"] is False
    assert two_turns[1]["outerCollapsed"] is False
    assert two_turns[1]["toolGroups"][0]["open"] is True


def test_running_subagent_with_thinking_or_prose_keeps_inner_tool_group_collapsed():
    with_thinking = [
        USER,
        _tool_only_call(1, reasoning="checking files"), _tool_result(1),
        _tool_only_call(2), _tool_result(2),
        _tool_only_call(3), _tool_result(3),
    ]
    groups = _run(RUNNING_SUBAGENT, with_thinking, INSPECT_GROUPS)
    assert groups[0]["outerCollapsed"] is False
    assert groups[0]["toolGroups"][0]["open"] is False
    assert groups[0]["toolGroups"][0]["collapsedClass"] is True

    prose_prelude = """
        const _baseAppend = _appendWorklogStep;
        let _proseDone = false;
        _appendWorklogStep = function (group, anchor, cards, thinkingText, opts) {
          if (!_proseDone && anchor) {
            _proseDone = true;
            anchor._proseText = 'Working through slice B';
            return _baseAppend(group, anchor, cards, thinkingText, { ...(opts || {}), includeAnchorReason: true });
          }
          return _baseAppend(group, anchor, cards, thinkingText, opts);
        };
    """
    prose_groups = _run(RUNNING_SUBAGENT, THREE_TOOL_ONLY, INSPECT_GROUPS, extra_prelude=prose_prelude)
    assert prose_groups[0]["outerCollapsed"] is False
    assert prose_groups[0]["toolGroups"][0]["open"] is False


def test_non_delegated_session_and_user_collapsed_outer_worklog_stay_collapsed():
    webui = _run(WEBUI_SESSION, THREE_TOOL_ONLY, INSPECT_GROUPS)
    assert webui[0]["toolGroups"][0]["open"] is False

    collapsed_outer_prelude = """
        const _baseEnsure2 = ensureActivityGroup;
        ensureActivityGroup = function (parent, opts) {
          const g = _baseEnsure2(parent, opts);
          g.setAttribute('data-collapsed', 'true');
          g.classList.add('tool-call-group-collapsed');
          return g;
        };
    """
    collapsed = _run(RUNNING_SUBAGENT, THREE_TOOL_ONLY, INSPECT_GROUPS, extra_prelude=collapsed_outer_prelude)
    assert collapsed[0]["outerCollapsed"] is True
    assert collapsed[0]["toolGroups"][0]["open"] is False


def test_user_manually_collapsing_inner_tool_group_survives_in_place_rerender():
    body = """
        const firstTg = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        const initialOpen = firstTg.classList.contains('open');
        _setWorklogDetailDisclosureOpen(firstTg, false);
        renderMessages();
        const secondTg = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        console.log(JSON.stringify({
          initialOpen,
          afterRerenderOpen: secondTg.classList.contains('open'),
          afterRerenderCollapsedClass: secondTg.classList.contains('tool-worklog-tool-group-collapsed'),
          afterRerenderAria: secondTg.querySelector('.tool-group-head')?.getAttribute('aria-expanded'),
        }));
    """
    res = _run(RUNNING_SUBAGENT, THREE_TOOL_ONLY, body)
    assert res == {
        "initialOpen": True,
        "afterRerenderOpen": False,
        "afterRerenderCollapsedClass": True,
        "afterRerenderAria": "false",
    }


def test_open_tool_group_body_has_no_1600px_clip_and_collapsed_hides_overflow():
    css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
    open_sel = (
        ".tool-worklog-tool-group.open .tool-worklog-tool-group-body,\n"
        ".tool-group.open .tool-group-body{"
    )
    collapsed_sel = (
        ".tool-worklog-tool-group-collapsed .tool-worklog-tool-group-body,\n"
        ".tool-worklog-tool-group-collapsed .tool-group-body{"
    )
    assert open_sel in css and collapsed_sel in css
    open_rule = css[css.index(open_sel) + len(open_sel):].split("}", 1)[0]
    collapsed_rule = css[css.index(collapsed_sel) + len(collapsed_sel):].split("}", 1)[0]
    assert "max-height:none" in open_rule and "overflow:visible" in open_rule
    assert not re.search(r"max-height:\s*\d+px", open_rule)
    assert "max-height:0" in collapsed_rule and "overflow:hidden" in collapsed_rule
    assert css.index(collapsed_sel) > css.index(open_sel)


def test_default_auto_open_is_never_persisted_and_explicit_open_survives_switch_and_thinking():
    ui = _ui_js()
    extra_names = (
        "_activityDisclosureStorageKey",
        "_readActivityDisclosureState",
        "_writeActivityDisclosureState",
        "_toolGroupCallKeys",
        "_readToolGroupChoice",
        "_writeToolGroupChoice",
        "_toolGroupDisclosureKey",
        "_readToolGroupDisclosureState",
        "_writeToolGroupDisclosureState",
        "_toggleToolWorklogGroup",
    )
    extra_src = "\n".join(_function_source(ui, n) for n in extra_names)
    prelude = f"""
        const _store = Object.create(null);
        const localStorage = {{
          getItem: (k) => (Object.prototype.hasOwnProperty.call(_store, k) ? _store[k] : null),
          setItem: (k, v) => {{ _store[k] = String(v); }},
        }};
        const _activityDisclosureStoragePrefix = 'hermes-activity-disclosure:';
        const _baseSync = _syncToolRowsContainer;
        _syncToolRowsContainer = function (tools) {{
          _baseSync(tools);
          const tg = tools.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
          const saved = tg ? _readToolGroupDisclosureState(tg) : null;
          if (saved === 'open' || saved === 'closed') _setWorklogDetailDisclosureOpen(tg, saved === 'open');
        }};
        {extra_src}
    """
    with_thinking = [
        *THREE_TOOL_ONLY,
        _tool_only_call(4, reasoning="evaluating next step"),
        _tool_result(4),
    ]
    body = f"""
        const firstTg = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        const autoAttr = firstTg.getAttribute('data-tool-group-auto-opened');
        const keysAfterDefault = Object.keys(_store);
        // User explicitly closes then explicitly re-opens.
        const head = firstTg.querySelector('.tool-group-head');
        _toggleToolWorklogGroup(head);
        _toggleToolWorklogGroup(head);
        const attrAfterExplicitOpen = firstTg.getAttribute('data-tool-group-auto-opened');
        // Simulate reload + thinking arrival: explicit user open must survive.
        elements.msgInner.children = [];
        elements.msgInner.innerHTML = '';
        _sessionHtmlCache.clear();
        _sessionHtmlCacheSid = null;
        S.messages = {json.dumps(with_thinking)};
        renderMessages();
        const afterReloadAndThinking = elements.msgInner.querySelector('.tool-group[data-tool-worklog-tool-group="1"]');
        console.log(JSON.stringify({{
          autoAttr,
          keysAfterDefault,
          attrAfterExplicitOpen,
          savedKeys: Object.keys(_store).map(k => k.split(':').slice(2).join(':')).sort(),
          survivedOpen: afterReloadAndThinking.classList.contains('open'),
          survivedAria: afterReloadAndThinking.querySelector('.tool-group-head')?.getAttribute('aria-expanded'),
        }}));
    """
    res = _run(RUNNING_SUBAGENT, THREE_TOOL_ONLY, body, extra_prelude=prelude)
    assert res == {
        "autoAttr": "1",
        "keysAfterDefault": [],
        "attrAfterExplicitOpen": None,
        "savedKeys": ["tool-group:call:t3", "tool-group:open-turn"],
        "survivedOpen": True,
        "survivedAria": "true",
    }

