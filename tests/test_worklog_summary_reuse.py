"""Regression for grouped worklog summary updates."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _function_body(src, name):
    start = src.index(f"function {name}")
    end = src.index("\nfunction ", start + 1)
    return src[start:end]


def test_unchanged_tool_group_summary_is_reused_in_place():
    src = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
    fn = _function_body(src, "_syncToolRowsContainer")
    reuse = re.search(
        r"if\(existingGroup&&rows\.length>1&&tools\.children\.length===1.*?return;",
        fn,
        re.S,
    )
    assert reuse, "An unchanged single tool group must be updated without rebuilding it"
    branch = reuse.group(0)
    assert "groupedRows.every((row,i)=>row===rows[i])" in branch
    assert "label.textContent=summary" in branch
    assert "_unwrapNestedToolGroups(tools)" not in branch
