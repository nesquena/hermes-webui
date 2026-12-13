"""Regression tests for _foldTableSoftBreaks in static/ui.js.

A model occasionally emits a stray blank line in the MIDDLE of a markdown table
row — most often inside long digit strings it reads as emphasis boundaries, e.g.
an ID mask written as ``110101\\n\\n****01011234``. GFM terminates a table at the
first blank line, so the table dies at that row: the cell is left empty and every
remaining row spills out as a stray paragraph of raw ``| ... |`` text.

The fix re-joins the blank line only when the surrounding block is unambiguously
a table (previous line is a row, next non-blank line still closes with a pipe).
These tests lock both the repair and the refusal cases so the fold can never
swallow a legitimate paragraph that follows a table.

The helper is the *real* region extracted from static/ui.js and executed under
node, matching tests/test_5306_subagent_sidebar_flicker.py.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent.resolve()
UI_JS_PATH = REPO_ROOT / "static" / "ui.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _run_node(source: str) -> str:
    result = subprocess.run(
        [NODE],
        input=source,
        cwd=str(REPO_ROOT),
        capture_output=True,
        encoding="utf-8",
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()


_PREAMBLE = """
const src = {js!r};
function extractFunc(name) {{
  const re = new RegExp('function\\\\s+' + name + '\\\\s*\\\\(');
  const start = src.search(re);
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{{', start);
  let depth = 1; i++;
  while (depth > 0 && i < src.length) {{
    if (src[i] === '{{') depth++;
    else if (src[i] === '}}') depth--;
    i++;
  }}
  return src.slice(start, i);
}}
eval(extractFunc('_matchBacktickFenceLine'));
eval(extractFunc('_isBacktickFenceClose'));
eval(extractFunc('_foldTableSoftBreaks'));
const fold = _foldTableSoftBreaks;
function run(input) {{
  const out = fold(input);
  console.log(JSON.stringify(out));
}}
"""


def _fold(markdown: str) -> str:
    script = _PREAMBLE.format(js=UI_JS_PATH.read_text(encoding="utf-8"))
    script += f"\nrun({json.dumps(markdown)});\n"
    return json.loads(_run_node(script))


def test_row_tail_split_across_blank_line_is_rejoined():
    """An ID mask split by a stray blank line must become one cell again."""
    broken = (
        "| 项目 | 结果 |\n"
        "|---|---|\n"
        "| 匹配到的条目 | **第 576 行 `110101\n"
        "\n"
        "****01011234`** |\n"
        "| 唯一性 | 全库仅此一条 |\n"
    )
    assert _fold(broken) == (
        "| 项目 | 结果 |\n"
        "|---|---|\n"
        "| 匹配到的条目 | **第 576 行 `110101****01011234`** |\n"
        "| 唯一性 | 全库仅此一条 |\n"
    )


def test_blank_line_between_full_table_rows_is_dropped():
    rows = "| a | b |\n|---|---|\n| 1 | 2 |\n\n| 3 | 4 |\n"
    assert _fold(rows) == "| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n"


def test_blank_line_after_table_before_prose_is_preserved():
    """A table may legitimately end at a blank line followed by prose."""
    doc = "| a | b |\n|---|---|\n| 1 | 2 |\n\n普通段落，没有管道。\n"
    assert _fold(doc) == doc


def test_prose_ending_with_pipe_is_not_swallowed():
    """Refusal guard: bare prose that happens to end with a pipe stays put."""
    doc = "不再是表格了\n\n这是一句以管道结尾的话 |\n"
    assert _fold(doc) == doc


def test_fenced_code_block_is_untouched():
    doc = "```\n| a | b |\n\n| 1 | 2 |\n```\n"
    assert _fold(doc) == doc


def test_heading_after_table_is_not_merged():
    doc = "| a | b |\n|---|---|\n| 1 | 2 |\n\n## 下一节 |\n"
    assert _fold(doc) == doc


def test_input_without_blank_lines_is_returned_unchanged():
    doc = "| a | b |\n|---|---|\n| 1 | 2 |\n"
    assert _fold(doc) == doc


def test_blank_line_between_two_tables_is_preserved():
    doc = (
        "| a | b |\n|---|---|\n| 1 | 2 |\n\n"
        "| c | d |\n|---|---|\n| 3 | 4 |\n"
    )
    assert _fold(doc) == doc


def test_prose_ending_with_pipe_after_a_complete_table_is_preserved():
    doc = "| 1 | 2 |\n\nUse the operator |\n"
    assert _fold(doc) == doc


def test_raw_pre_block_is_untouched():
    doc = "<pre><code>\n| a | b |\n\n| 1 | 2 |\n</code></pre>\n"
    assert _fold(doc) == doc


def test_fenced_pre_example_keeps_its_blank_line():
    """Skipping a raw <pre> inside a fence must not reset the fence state."""
    doc = (
        "```html\n"
        "<pre>example</pre>\n"
        "| a | b |\n"
        "| 1 | 2 |\n"
        "\n"
        "| 3 | 4 |\n"
        "```\n"
    )
    assert _fold(doc) == doc


def test_table_after_fenced_pre_example_is_still_repaired():
    """The original closing fence must close, not open, the skipped example."""
    doc = (
        "```html\n"
        "<pre>example</pre>\n"
        "```\n"
        "\n"
        "| a | b |\n"
        "|---|---|\n"
        "| 1 | 2 |\n"
        "\n"
        "| 3 | 4 |\n"
    )
    assert _fold(doc) == (
        "```html\n"
        "<pre>example</pre>\n"
        "```\n"
        "\n"
        "| a | b |\n"
        "|---|---|\n"
        "| 1 | 2 |\n"
        "| 3 | 4 |\n"
    )
