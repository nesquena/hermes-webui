"""#9734: tool rows are categorised by whole words of the tool's own name."""
import json
import re
from pathlib import Path

import pytest

from tests.test_anchor_fallback_ownership import _function_source, _run_node_script, _ui_js

UI = _ui_js()
I18N = (Path(__file__).resolve().parent.parent / "static" / "i18n.js").read_text(encoding="utf-8")
LOCALES = ["En", "Ru", "Zh", "ZhHant", "Vi", "Pl", "Cs"]


def _kinds(names):
    src = _function_source(UI, "_toolActionKind") + "\n" + _function_source(UI, "_toolCardAllowsDetail")
    src += f"""
console.log(JSON.stringify({json.dumps(names)}.map(name=>{{
  const tc={{name,done:true,args:{{q:'x'}},snippet:'ok'}};
  const kind=_toolActionKind(tc);
  return [kind,_toolCardAllowsDetail(kind,tc),_toolCardAllowsDetail(kind,{{...tc,is_error:true}})];
}})));"""
    return dict(zip(names, json.loads(_run_node_script(src)), strict=True))


def _label(locale, *args):
    maps = re.findall(r"^const _I18N_TOOL_ACTION_TEXT_\w+ = \{\n.*?^\};", I18N, re.M | re.S)
    names = re.findall(r"^function (_i18nToolAction\w+)\(", I18N, re.M)
    src = "\n".join(maps + [_function_source(I18N, name) for name in names])
    src += f"\nconsole.log(JSON.stringify(_i18nToolActionLabel{locale}(...{json.dumps(args)})));"
    return json.loads(_run_node_script(src))


def test_words_inside_other_words_do_not_make_a_tool_a_file_read():
    expected = {
        "mcp__openviking__search": "search",
        "mcp__openviking__write": "write",
        "mcp__openviking__forget": "unknown",
        "mcp__slack__slack_reply_to_thread": "unknown",
        "mcp__github__pull_request_review_write": "write",
        "mcp__github__get_code_quality_finding": "unknown",
        "drive_preview": "unknown",
        "opencode_task": "unknown",
        "codex_task": "unknown",
    }
    kinds = _kinds(list(expected))
    assert {name: kind for name, (kind, _, _) in kinds.items()} == expected
    for name, (kind, success_detail, error_detail) in kinds.items():
        assert success_detail is (kind in {"write", "unknown"}), name
        assert error_detail is True, name


@pytest.mark.parametrize("server", ["read", "shell", "web", "memory"])
def test_the_mcp_server_name_does_not_pick_the_category(server):
    names = [f"mcp__{server}__forget", f"mcp.{server}.forget", f"mcp__{server}__createNote"]
    assert {kind for kind, _, _ in _kinds(names).values()} == {"unknown"}
    assert _kinds([f"mcp__{server}__write_file"])[f"mcp__{server}__write_file"][0] == "write"


def test_native_tools_keep_their_category():
    expected = {
        "read_file": "read", "vision_analyze": "read", "write_file": "write", "patch": "write",
        "edit_file": "write", "search_files": "search", "web_search": "web", "web_extract": "web",
        "browser_navigate": "web", "browser_exec": "web", "WebFetch": "web", "terminal": "shell",
        "process": "shell", "execute_code": "shell", "todo": "list", "memory": "memory",
        "skills_list": "skill", "skill_view": "skill", "skill_manage": "skill",
        "delegate_task": "delegate", "subagent_progress": "delegate", "": "unknown",
    }
    assert {name: kind for name, (kind, _, _) in _kinds(list(expected)).items()} == expected


@pytest.mark.parametrize("locale", LOCALES)
@pytest.mark.parametrize(("state", "failed"), [("running", False), ("done", False), ("done", True)])
def test_unrecognized_tools_are_named_in_every_locale(locale, state, failed):
    assert "codex_task" in _label(locale, "unknown", state, "", "codex_task", failed)
    with_target = _label(locale, "unknown", state, "notes.md", "codex_task", failed)
    assert "notes.md" in with_target and "codex_task" not in with_target
    assert "read_file" not in _label(locale, "read", state, "", "read_file", failed)


def test_a_call_without_a_name_keeps_the_generic_label():
    assert _label("En", "unknown", "done", "", "tool", False) == "Ran a tool"
