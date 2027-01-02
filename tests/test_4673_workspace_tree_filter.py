"""Tests for #4673 phase 1: loaded-workspace-tree filtering."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
UI_JS = (REPO_ROOT / "static" / "ui.js").read_text(encoding="utf-8")
INDEX_HTML = (REPO_ROOT / "static" / "index.html").read_text(encoding="utf-8")
I18N_JS = (REPO_ROOT / "static" / "i18n.js").read_text(encoding="utf-8")
CSS = (REPO_ROOT / "static" / "style.css").read_text(encoding="utf-8")
WORKSPACE_JS = (REPO_ROOT / "static" / "workspace.js").read_text(encoding="utf-8")

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


class TestFilterWiring:
    def test_filter_functions_defined(self):
        for fn in (
            "function _filterWorkspaceTreeEntries(",
            "function setWorkspaceTreeFilter(",
            "function clearWorkspaceTreeFilter(",
            "function _workspaceTreeFilterNeedle(",
            "function _workspaceEntryMatchesFilter(",
        ):
            assert fn in UI_JS, f"missing filter function: {fn}"

    def test_search_row_markup_present(self):
        assert 'class="workspace-search-row"' in INDEX_HTML
        assert 'id="workspaceFilterInput"' in INDEX_HTML
        assert 'id="workspaceFilterClearBtn"' in INDEX_HTML
        assert 'oninput="setWorkspaceTreeFilter(this.value)"' in INDEX_HTML
        assert 'data-i18n-placeholder="workspace_filter_placeholder"' in INDEX_HTML

    def test_search_row_css_present_and_tab_scoped(self):
        assert ".workspace-search-row{" in CSS
        assert ".workspace-search-input{" in CSS
        assert '.rightpanel[data-active-tab="artifacts"] .workspace-search-row' in CSS
        assert '.rightpanel[data-active-tab="todos"] .workspace-search-row' in CSS

    def test_i18n_keys_present_in_all_locales(self):
        n_blocks = I18N_JS.count("workspace_empty_dir:")
        assert n_blocks >= 13
        for key in (
            "workspace_filter_placeholder:",
            "workspace_filter_no_matches:",
            "workspace_filter_clear:",
        ):
            assert I18N_JS.count(key) == n_blocks

    def test_render_is_synchronous_without_stale_timer(self):
        m = re.search(r"function setWorkspaceTreeFilter\(value\)\{(.*?)\n\}", UI_JS, re.DOTALL)
        assert m, "setWorkspaceTreeFilter body not found"
        body = m.group(1)
        assert "renderFileTree();" in body
        assert "setTimeout" not in body
        assert "_workspaceFilterRenderTimer" not in UI_JS

    def test_escape_scoped_to_populated_input(self):
        m = re.search(r'id="workspaceFilterInput".*?onkeydown="([^"]*)"', INDEX_HTML, re.DOTALL)
        assert m
        handler = m.group(1)
        assert "Escape" in handler
        assert "this.value" in handler
        assert "preventDefault" in handler

    def test_workspace_identity_clear_gate(self):
        assert "S._lastWorkspaceFilterPath" in WORKSPACE_JS
        assert "currentWorkspace!==S._lastWorkspaceFilterPath" in WORKSPACE_JS
        assert "S.workspaceTreeFilter=''" in WORKSPACE_JS


class TestRenderDecisions:
    def test_forced_expand_first_click_collapses(self):
        assert "if(S._expandedDirs.has(item.path)||forcedExpanded){" in UI_JS
        assert "if(filterActive&&S._filterCollapsedDirs)S._filterCollapsedDirs.add(item.path);" in UI_JS

    def test_filter_collapse_reset_on_filter_change(self):
        m = re.search(r"function setWorkspaceTreeFilter\(value\)\{(.*?)\n\}", UI_JS, re.DOTALL)
        assert m and "S._filterCollapsedDirs.clear()" in m.group(1)
        m = re.search(r"function clearWorkspaceTreeFilter\(\)\{(.*?)\n\}", UI_JS, re.DOTALL)
        assert m and "S._filterCollapsedDirs.clear()" in m.group(1)

    def test_no_match_state_uses_filter_message(self):
        assert "workspace_filter_no_matches" in UI_JS
        assert "filterNeedle?(t('workspace_filter_no_matches')" in UI_JS


def _filter_fn_source() -> str:
    parts = []
    for name in ("_workspaceEntryMatchesFilter", "_filterWorkspaceTreeEntries"):
        m = re.search(rf"function {name}\(.*?\n\}}", UI_JS, re.DOTALL)
        assert m, f"could not extract {name}"
        parts.append(m.group(0))
    return "\n".join(parts)


def _run_filter(entries, dir_cache, needle):
    payload = {"entries": entries, "dirCache": dir_cache, "needle": needle}
    js = (
        "const params = " + json.dumps(payload) + ";\n"
        + "const S = { _dirCache: params.dirCache };\n"
        + "const _workspaceEntriesForRender = (e) => e || [];\n"
        + _filter_fn_source()
        + "\nconsole.log(JSON.stringify(_filterWorkspaceTreeEntries(params.entries, params.needle)));\n"
    )
    r = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


class TestFilterBehavior:
    def test_empty_needle_returns_all(self):
        entries = [{"type": "file", "name": "a.txt", "path": "a.txt"}]
        assert len(_run_filter(entries, {}, "")) == 1

    def test_matches_by_name(self):
        entries = [
            {"type": "file", "name": "readme.md", "path": "readme.md"},
            {"type": "file", "name": "main.py", "path": "main.py"},
        ]
        assert [e["name"] for e in _run_filter(entries, {}, "readme")] == ["readme.md"]

    def test_matches_by_relative_path(self):
        entries = [{"type": "file", "name": "x.py", "path": "src/deep/x.py"}]
        assert len(_run_filter(entries, {}, "deep")) == 1

    def test_preserves_ancestor_and_surfaces_cached_descendant(self):
        entries = [{"type": "dir", "name": "src", "path": "src"}]
        cache = {
            "src": [
                {"type": "file", "name": "match.js", "path": "src/match.js"},
                {"type": "file", "name": "other.js", "path": "src/other.js"},
            ]
        }
        out = _run_filter(entries, cache, "match")
        assert len(out) == 1
        assert out[0]["name"] == "src"
        assert [c["name"] for c in out[0]["_filteredChildren"]] == ["match.js"]

    def test_nested_cached_descendants_recurse(self):
        entries = [{"type": "dir", "name": "src", "path": "src"}]
        cache = {
            "src": [{"type": "dir", "name": "nested", "path": "src/nested"}],
            "src/nested": [{"type": "file", "name": "match.js", "path": "src/nested/match.js"}],
        }
        out = _run_filter(entries, cache, "match")
        assert out[0]["_filteredChildren"][0]["name"] == "nested"
        assert out[0]["_filteredChildren"][0]["_filteredChildren"][0]["name"] == "match.js"

    def test_non_matching_dir_dropped(self):
        entries = [{"type": "dir", "name": "docs", "path": "docs"}]
        cache = {"docs": [{"type": "file", "name": "a.md", "path": "docs/a.md"}]}
        assert _run_filter(entries, cache, "zzz") == []

    def test_external_symlink_not_recursed(self):
        entries = [{
            "type": "symlink",
            "name": "ext",
            "path": "ext",
            "is_dir": True,
            "target_outside_workspace": True,
        }]
        cache = {"ext": [{"type": "file", "name": "secret", "path": "ext/secret"}]}
        assert _run_filter(entries, cache, "secret") == []
