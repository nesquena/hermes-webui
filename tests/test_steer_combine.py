"""Real-JS regression tests for the adjacent-steer combine (Joe #2 steer overhaul).

Greptile's "Tests skip the app" review flags tests/test_steer_display.py as a
Python mirror that reimplements the combine logic instead of running it. These
tests extract the REAL combine block, the _isSteerRow predicate, and the
_steerCombinedText store from static/ui.js and run them through node, covering
the behaviours Joe's directive names:

- two adjacent steers combine into one "Prompt display box" (previous row hidden)
- three consecutive steers accumulate into A+B+C — the _steerCombinedText store
  is what keeps A from disappearing (the greptile "earlier steers vanishing in
  A/B/C merges" bug)
- steers across the render-window gap do NOT combine (areActuallyAdjacent fix)
- text-part content extracts via _extractText (no "[object Object]")
- OOB / STEER_MARKER wrappers are stripped via _stripOob
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node") or str(Path.home() / ".local/bin/node")
_node_available = Path(NODE).exists()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")

UI_JS = Path(__file__).resolve().parent.parent / "static" / "ui.js"


def _extract():
    """Pull the real combine logic out of static/ui.js."""
    src = UI_JS.read_text()
    lines = src.split("\n")
    is_steer_row_start = src.index("const _isSteerRow=")
    is_steer_row_end = src.index("};", is_steer_row_start) + 2
    is_steer_row = src[is_steer_row_start:is_steer_row_end]
    start = src.index("let steerCombineText=String(displayContent).trim();")
    end = src.index("const newRawText=steerCombineText;", start)
    combine_block = src[start:end]
    # The _steerCombinedText store is the A+B+C accumulation fix. Extracted so
    # neutering it in ui.js makes these tests fail (proven to bite).
    store_line = "row._steerCombinedText=steerCombineText;" if "row._steerCombinedText=steerCombineText;" in src else ""
    return is_steer_row, combine_block, store_line


def _render(entries):
    """Run the real combine block over a list of render entries.

    Each entry: {rawIdx, m:{role, content, display_kind?}, displayContent}.
    Returns [{text, hidden}] per rendered row, mirroring the render loop's
    isUser path (row reuse, prev-row hiding, _steerCombinedText store).
    """
    is_steer_row, combine_block, store_line = _extract()
    script = f"""
const assert = require('node:assert/strict');
{is_steer_row}
const userRows = new Map();
const renderVisWithIdx = {json.dumps(entries)};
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
for (let vi = 0; vi < renderVisWithIdx.length; vi++) {{
  texts.push(renderRow(vi));
}}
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


def _steer(raw_idx, content, display_kind="steer"):
    return {"rawIdx": raw_idx, "m": {"role": "user", "content": content, "display_kind": display_kind}, "displayContent": content}


@_node_tests
def test_two_adjacent_steers_combine_into_one_row():
    out = _render([_steer(0, "Steer 1"), _steer(1, "Steer 2")])
    assert out[0]["hidden"] is True
    assert out[0]["text"] == "Steer 1"
    assert out[1]["hidden"] is False
    assert out[1]["text"] == "Steer 1\nSteer 2"


@_node_tests
def test_three_consecutive_steers_accumulate_without_losing_the_first():
    out = _render([_steer(0, "Steer 1"), _steer(1, "Steer 2"), _steer(2, "Steer 3")])
    assert out[0]["hidden"] is True
    assert out[1]["hidden"] is True
    assert out[2]["hidden"] is False
    # The whole group accumulates — A is NOT lost (the _steerCombinedText store).
    assert out[2]["text"] == "Steer 1\nSteer 2\nSteer 3"


@_node_tests
def test_steers_across_the_render_window_gap_do_not_combine():
    out = _render([_steer(0, "Steer 1"), _steer(5, "Steer 2")])
    # rawIdx 0 and 5 are not actually adjacent — renderVisWithIdx adjacency is a
    # window artifact; they were not delivered together, so they stay separate.
    assert out[0]["hidden"] is False
    assert out[0]["text"] == "Steer 1"
    assert out[1]["hidden"] is False
    assert out[1]["text"] == "Steer 2"


@_node_tests
def test_text_part_content_is_extracted_not_stringified():
    out = _render([
        _steer(0, "Steer 1"),
        {"rawIdx": 1, "m": {"role": "user", "content": [{"text": "Steer 2"}], "display_kind": "steer"}, "displayContent": [{"text": "Steer 2"}]},
    ])
    assert out[1]["text"] == "Steer 1\nSteer 2"
    assert "[object Object]" not in out[1]["text"]


@_node_tests
def test_oob_wrapper_is_stripped_from_the_combined_text():
    out = _render([
        _steer(0, "Steer 1"),
        {"rawIdx": 1, "m": {"role": "user", "content": "[OUT-OF-BAND USER MESSAGE — a direct message from the user] Steer 2", "display_kind": "steer"}, "displayContent": "[OUT-OF-BAND USER MESSAGE — a direct message from the user] Steer 2"},
    ])
    assert out[1]["text"] == "Steer 1\nSteer 2"
    assert "[OUT-OF-BAND" not in out[1]["text"]