"""Real-JS regression tests for one-at-a-time steer display.

These tests extract the REAL display block from static/ui.js and run it through
node. Until relatedness classification exists, adjacent steers must stay separate.
"""
import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import node_config

NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")
UI_JS = Path(__file__).resolve().parent.parent / "static" / "ui.js"


def _extract():
    src = UI_JS.read_text()
    is_steer_row_start = src.index("const _isSteerRow=")
    is_steer_row_end = src.index("};", is_steer_row_start) + 2
    is_steer_row = src[is_steer_row_start:is_steer_row_end]
    start = src.index("let steerCombineText=String(displayContent).trim();")
    end = src.index("const newRawText=steerCombineText;", start)
    combine_block = src[start:end]
    store_line = "row._steerCombinedText=steerCombineText;" if "row._steerCombinedText=steerCombineText;" in src else ""
    return is_steer_row, combine_block, store_line


def _render(entries):
    is_steer_row, combine_block, store_line = _extract()
    script = f"""
const userRows = new Map();
const renderVisWithIdx = {json.dumps(entries)};
{is_steer_row}
function renderRow(vi) {{
  const entry = renderVisWithIdx[vi];
  const m = entry.m;
  const rawIdx = entry.rawIdx;
  const displayContent = entry.displayContent;
{combine_block}
  let row = userRows.get(rawIdx);
  if (!row) {{ row = {{style:{{display:''}}}}; userRows.set(rawIdx, row); }}
  {store_line}
  return steerCombineText;
}}
const texts = [];
for (let vi = 0; vi < renderVisWithIdx.length; vi++) texts.push(renderRow(vi));
const out = [];
for (let vi = 0; vi < renderVisWithIdx.length; vi++) {{
  const row = userRows.get(renderVisWithIdx[vi].rawIdx);
  out.push({{text: texts[vi], hidden: row.style.display === 'none'}});
}}
console.log(JSON.stringify(out));
"""
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr)
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _steer(raw_idx, content):
    return {"rawIdx": raw_idx, "m": {"role": "user", "content": content, "display_kind": "steer"}, "displayContent": content}


@_node_tests
def test_unrelated_adjacent_steers_stay_separate():
    out = _render([
        _steer(0, "Fix the Python parser"),
        _steer(1, "Search the web for weather"),
    ])
    assert out[0]["hidden"] is False
    assert out[0]["text"] == "Fix the Python parser"
    assert out[1]["hidden"] is False
    assert out[1]["text"] == "Search the web for weather"


@_node_tests
def test_three_adjacent_steers_remain_three_rows():
    out = _render([_steer(0, "Steer 1"), _steer(1, "Steer 2"), _steer(2, "Steer 3")])
    assert [row["hidden"] for row in out] == [False, False, False]
    assert [row["text"] for row in out] == ["Steer 1", "Steer 2", "Steer 3"]


@_node_tests
def test_steers_across_the_render_window_gap_do_not_combine():
    out = _render([_steer(0, "Steer 1"), _steer(5, "Steer 2")])
    assert [row["hidden"] for row in out] == [False, False]
    assert [row["text"] for row in out] == ["Steer 1", "Steer 2"]
