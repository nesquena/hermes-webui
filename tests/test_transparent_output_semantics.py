"""Regression coverage for invocation previews leaking into the Output tab."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).parent.parent.resolve()
UI_JS = REPO_ROOT / "static" / "ui.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


_DRIVER = r"""
'use strict';
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');

function extractFunc(name) {
  const start = src.indexOf('function ' + name + '(');
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{', start) + 1;
  let depth = 1;
  while (depth && i < src.length) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') depth--;
    i++;
  }
  return src.slice(start, i);
}

const esc = value => String(value)
  .replaceAll('&', '&amp;')
  .replaceAll('<', '&lt;')
  .replaceAll('>', '&gt;')
  .replaceAll('"', '&quot;');
const _redactToolTargetLabel = value => String(value).replaceAll('SECRET_TOKEN', '[REDACTED]');
const renderToolDetail = eval('(' + extractFunc('_transparentToolDetailHtml') + ')');

let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => input += chunk);
process.stdin.on('end', () => {
  process.stdout.write(renderToolDetail(JSON.parse(input), 'Failed'));
});
"""


@pytest.fixture(scope="module")
def driver(tmp_path_factory):
    path = tmp_path_factory.mktemp("transparent-output") / "driver.js"
    path.write_text(_DRIVER, encoding="utf-8")
    return path


def _render(driver: Path, tool_call: dict) -> str:
    assert NODE is not None
    result = subprocess.run(
        [NODE, str(driver), str(UI_JS)],
        input=json.dumps(tool_call),
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Node driver failed:\n{result.stderr}")
    return result.stdout


def test_execute_code_preview_is_input_not_output(driver):
    html = _render(
        driver,
        {
            "name": "execute_code",
            "args": {"code": "print('Hello, world!')"},
            "preview": "print('Hello, world!')",
            "done": True,
            "is_error": True,
        },
    )

    assert "tool-card-args" in html
    assert "print('Hello, world!')" in html
    assert '<span class="tool-arg-key">preview</span>' not in html
    assert "tool-card-result" not in html


def test_gateway_preview_only_card_stays_in_full_args_not_output(driver):
    """Completed Gateway cards may carry only `preview` with empty `args`.
    Keep it visible under Full/input args without promoting it to Output."""
    html = _render(
        driver,
        {
            "name": "terminal",
            "args": {},
            "preview": "echo hello SECRET_TOKEN <script>",
            "done": True,
        },
    )

    assert '<span class="tool-arg-key">preview</span>' in html
    assert "echo hello [REDACTED] &lt;script&gt;" in html
    assert "SECRET_TOKEN" not in html
    assert "<script>" not in html
    assert "tool-card-result" not in html


@pytest.mark.parametrize("preview", [None, "", "   "])
def test_empty_preview_with_no_result_adds_no_preview_row(driver, preview):
    html = _render(
        driver,
        {
            "name": "terminal",
            "args": {},
            "preview": preview,
            "done": True,
        },
    )

    assert '<span class="tool-arg-key">preview</span>' not in html
    assert "tool-card-result" not in html


def test_non_empty_preview_not_matching_args_stays_in_full_not_output(driver):
    html = _render(
        driver,
        {
            "name": "web_search",
            "args": {"limit": 5},
            "preview": "ansible uri module json",
            "done": True,
        },
    )

    assert '<span class="tool-arg-key">preview</span>' in html
    assert "ansible uri module json" in html
    assert "tool-card-result" not in html


@pytest.mark.parametrize("field", ["snippet", "result", "output"])
def test_explicit_result_fields_render_in_output(driver, field):
    html = _render(
        driver,
        {
            "name": "execute_code",
            "args": {"code": "print('Hello, world!')"},
            "preview": "print('Hello, world!')",
            field: "Hello, world!\n",
            "done": True,
        },
    )

    assert "tool-card-result" in html
    assert "Hello, world!" in html
    assert '<span class="tool-arg-key">preview</span>' not in html


def test_settled_scene_merges_tool_completed_snippet_into_tool_started_row():
    """Regression: `_completeSettledAnchorSceneForTurn` previously dropped
    `tool_completed` rows sharing the same `tool:<id>` key as `tool_started`,
    discarding the result snippet and leaving only the invocation preview."""
    messages_js = REPO_ROOT / "static" / "messages.js"
    script = r"""
'use strict';
const fs = require('fs');
const uiSrc = fs.readFileSync(process.argv[1], 'utf8');
const msgSrc = fs.readFileSync(process.argv[2], 'utf8');

function extractFunc(src, name) {
  const start = src.indexOf('function ' + name + '(');
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{', start) + 1;
  let depth = 1;
  while (depth && i < src.length) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') depth--;
    i++;
  }
  return src.slice(start, i);
}

const esc = value => String(value)
  .replaceAll('&', '&amp;')
  .replaceAll('<', '&lt;')
  .replaceAll('>', '&gt;')
  .replaceAll('"', '&quot;');
const _redactToolTargetLabel = value => value;
const _anchorSceneCleanText = value => String(value || '').replace(/\s+/g, ' ').trim();
const _anchorSceneTextKey = value => _anchorSceneCleanText(value).toLowerCase();
const _anchorSceneActiveMode = () => 'transparent_stream';
const _anchorSceneFinalAnswerText = msg => String((msg && msg.content) || '');
const _anchorSceneRowsByMessageIndex = () => new Map();
const _anchorSceneMessageRef = msg => JSON.stringify(msg);
const _anchorSceneRowDisplayHintForMode = () => 'chronological_activity';
const _anchorSceneRowLooksLikeFinalAnswer = () => false;
const _anchorSceneRowTextOverlapsExisting = () => false;
const _anchorSceneMessageRowsHaveThinking = () => false;
const _anchorSceneTurnDurationForSettlement = () => undefined;
const _anchorSceneExistingRowKey = eval('(' + extractFunc(msgSrc, '_anchorSceneExistingRowKey') + ')');
const _anchorSceneRowHasLiveIdentity = eval('(' + extractFunc(msgSrc, '_anchorSceneRowHasLiveIdentity') + ')');
const _anchorSceneSettleLiveRunningRow = eval('(' + extractFunc(msgSrc, '_anchorSceneSettleLiveRunningRow') + ')');
const _anchorSceneMergeToolRows = eval('(' + extractFunc(uiSrc, '_anchorSceneMergeToolRows') + ')');
const _completeSettledAnchorSceneForTurn = eval('(' + extractFunc(msgSrc, '_completeSettledAnchorSceneForTurn') + ')');
const _anchorSceneToolCallFromRow = eval('(' + extractFunc(uiSrc, '_anchorSceneToolCallFromRow') + ')');
const _transparentToolDetailHtml = eval('(' + extractFunc(uiSrc, '_transparentToolDetailHtml') + ')');

const messages = [
  { role: 'user', content: 'run echo' },
  { role: 'assistant', content: 'OK' },
];
const projected = {
  version: 'activity_scene_v1',
  mode: 'transparent_stream',
  identity: { session_id: 's1', stream_id: 'st1' },
  lifecycle: { status: 'completed', terminal_state: 'completed' },
  final_answer: 'OK',
  activity_rows: [
    {
      row_id: 'st1:2',
      kind: 'tool_started',
      role: 'tool',
      status: 'running',
      stream_id: 'st1',
      tool_call_id: 'call_1',
      tool: { id: 'call_1', name: 'terminal', args: {}, preview: 'echo OUTPUT_TAB_CHECK_6769', snippet: '', done: false },
      payload: { tid: 'call_1', name: 'terminal', args: {}, preview: 'echo OUTPUT_TAB_CHECK_6769', snippet: '', status: 'running', done: false },
    },
    {
      row_id: 'st1:3',
      kind: 'tool_completed',
      role: 'tool',
      status: 'completed',
      stream_id: 'st1',
      tool_call_id: 'call_1',
      tool: { id: 'call_1', name: 'terminal', args: {}, preview: 'echo OUTPUT_TAB_CHECK_6769', snippet: '{"output": "OUTPUT_TAB_CHECK_6769", "exit_code": 0, "error": null}', done: true },
      payload: { tid: 'call_1', name: 'terminal', args: {}, preview: 'echo OUTPUT_TAB_CHECK_6769', snippet: '{"output": "OUTPUT_TAB_CHECK_6769", "exit_code": 0, "error": null}', status: 'completed', done: true },
    },
    {
      row_id: 'st1:5',
      kind: 'terminal_status',
      role: 'terminal',
      status: 'completed',
      stream_id: 'st1',
      payload: { status: 'completed' },
    },
  ],
};
const settled = _completeSettledAnchorSceneForTurn(messages, 1, projected);
const toolRows = settled.activity_rows.filter(r => r.role === 'tool');
if (toolRows.length !== 1) throw new Error('expected 1 merged tool row, got ' + toolRows.length);
const tc = _anchorSceneToolCallFromRow(toolRows[0], { settled: true });
const html = _transparentToolDetailHtml(tc, 'Completed');
process.stdout.write(JSON.stringify({ row: toolRows[0], html }));
"""
    res = subprocess.run(
        [NODE, "-e", script, str(UI_JS), str(messages_js)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["row"]["kind"] == "tool_completed"
    assert '"output": "OUTPUT_TAB_CHECK_6769"' in data["row"]["tool"]["snippet"]
    # Full keeps invocation preview; Output renders actual tool result JSON.
    assert '<span class="tool-arg-key">preview</span>' in data["html"]
    assert "echo OUTPUT_TAB_CHECK_6769" in data["html"]
    assert "tool-card-result" in data["html"]
    assert "OUTPUT_TAB_CHECK_6769&quot;" in data["html"]


def test_merge_tool_rows_preserves_snippet_when_followup_is_empty():
    script = r"""
'use strict';
const fs = require('fs');
const uiSrc = fs.readFileSync(process.argv[1], 'utf8');
function extractFunc(src, name) {
  const start = src.indexOf('function ' + name + '(');
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{', start) + 1;
  let depth = 1;
  while (depth && i < src.length) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') depth--;
    i++;
  }
  return src.slice(start, i);
}
const merge = eval('(' + extractFunc(uiSrc, '_anchorSceneMergeToolRows') + ')');
const out = merge(
  {
    row_id: 'r1',
    order_index: 0,
    role: 'tool',
    status: 'completed',
    tool: { id: 'c1', name: 'terminal', args: {}, preview: 'echo hi', snippet: 'hi\n' },
    payload: { tid: 'c1', preview: 'echo hi', snippet: 'hi\n' },
  },
  {
    row_id: 'r2',
    order_index: 1,
    role: 'tool',
    status: 'completed',
    tool: { id: 'c1', name: 'terminal', args: {}, preview: 'echo hi', snippet: '' },
    payload: { tid: 'c1', preview: 'echo hi', snippet: '' },
  }
);
process.stdout.write(JSON.stringify(out));
"""
    res = subprocess.run([NODE, "-e", script, str(UI_JS)], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["tool"]["snippet"] == "hi\n"
    assert out["payload"]["snippet"] == "hi\n"


def test_build_tool_card_preserves_preview_under_full_args_when_args_empty():
    ui_src = UI_JS.read_text(encoding="utf-8")
    assert "const visibleArgs=(detailLeadText&&toolKind==='shell')?[]:argsEntries;" in ui_src
    assert "[['preview', invocationPreview], ...visibleArgs]" in ui_src


def test_partial_tool_calls_rebuild_retains_preview_separately():
    ui_src = UI_JS.read_text(encoding="utf-8")
    assert ui_src.count("...(partialPreview?{preview:partialPreview}:{}),") == 2


def test_settlement_preserves_failed_tool_against_sparse_backfill():
    messages_js = REPO_ROOT / "static" / "messages.js"
    script = r"""
'use strict';
const fs = require('fs');
const uiSrc = fs.readFileSync(process.argv[1], 'utf8');
const msgSrc = fs.readFileSync(process.argv[2], 'utf8');
function extractFunc(src, name) {
  const start = src.indexOf('function ' + name + '(');
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{', start) + 1;
  let depth = 1;
  while (depth && i < src.length) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') depth--;
    i++;
  }
  return src.slice(start, i);
}
const _anchorSceneCleanText = value => String(value || '').replace(/\s+/g, ' ').trim();
const _anchorSceneTextKey = value => _anchorSceneCleanText(value).toLowerCase();
const _anchorSceneActiveMode = () => 'transparent_stream';
const _anchorSceneFinalAnswerText = msg => String((msg && msg.content) || '');
const _anchorSceneRowsByMessageIndex = () => new Map([[1, [{
  role: 'tool',
  kind: 'tool_completed',
  text: 'run command',
  tool_call_id: 'tc-fail',
  row_id: 'r-fail',
  local_id: 'tc-fail',
  status: 'completed',
  snippet: '',
  is_error: false,
  started_at: null,
  tool: { id: 'tc-fail', name: 'terminal', args: {}, preview: 'false', snippet: '', is_error: false, done: true },
  payload: { tid: 'tc-fail', name: 'terminal', args: {}, preview: 'false', snippet: '', is_error: false, status: 'completed', done: true },
}]]]);
const _anchorSceneMessageRef = msg => JSON.stringify(msg);
const _anchorSceneRowDisplayHintForMode = () => 'chronological_activity';
const _anchorSceneRowLooksLikeFinalAnswer = () => false;
const _anchorSceneRowTextOverlapsExisting = () => false;
const _anchorSceneMessageRowsHaveThinking = () => false;
const _anchorSceneTurnDurationForSettlement = () => undefined;
const _anchorSceneExistingRowKey = eval('(' + extractFunc(msgSrc, '_anchorSceneExistingRowKey') + ')');
const _anchorSceneRowHasLiveIdentity = eval('(' + extractFunc(msgSrc, '_anchorSceneRowHasLiveIdentity') + ')');
const _anchorSceneSettleLiveRunningRow = eval('(' + extractFunc(msgSrc, '_anchorSceneSettleLiveRunningRow') + ')');
const _anchorSceneMergeToolRows = eval('(' + extractFunc(uiSrc, '_anchorSceneMergeToolRows') + ')');
const _completeSettledAnchorSceneForTurn = eval('(' + extractFunc(msgSrc, '_completeSettledAnchorSceneForTurn') + ')');

const messages = [
  { role: 'user', content: 'run false' },
  { role: 'assistant', content: 'failed' },
];
const projected = {
  version: 'activity_scene_v1',
  mode: 'transparent_stream',
  identity: { session_id: 's1', stream_id: 'st1' },
  lifecycle: { status: 'completed', terminal_state: 'completed' },
  final_answer: 'failed',
  activity_rows: [{
    role: 'tool',
    kind: 'tool_completed',
    text: 'run command',
    tool_call_id: 'tc-fail',
    row_id: 'r-fail',
    local_id: 'tc-fail',
    status: 'error',
    snippet: 'Traceback: exit code 1',
    is_error: true,
    started_at: 1700000000,
    tool: { id: 'tc-fail', name: 'terminal', args: {}, preview: 'false', snippet: 'Traceback: exit code 1', is_error: true, done: true },
    payload: { tid: 'tc-fail', name: 'terminal', args: {}, preview: 'false', snippet: 'Traceback: exit code 1', is_error: true, status: 'error', done: true },
  }],
};
const settled = _completeSettledAnchorSceneForTurn(messages, 1, projected);
process.stdout.write(JSON.stringify(settled.activity_rows[0]));
"""
    res = subprocess.run([NODE, "-e", script, str(UI_JS), str(messages_js)], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr
    row = json.loads(res.stdout)
    assert row["status"] == "error"
    assert row["is_error"] is True
    assert row["tool"]["is_error"] is True
    assert row["payload"]["is_error"] is True
    assert row["snippet"] == "Traceback: exit code 1"
    assert row["tool"]["snippet"] == "Traceback: exit code 1"
    assert row["started_at"] == 1700000000


def test_settlement_preserves_failed_tool_when_backfill_has_snippet_and_default_success():
    """`_anchorSceneToolRowFromCall` defaults missing `is_error` to false and
    `status` to 'completed' even when `snippet` is populated. Merging that row
    into a recorded failure must keep `status` and `is_error` failed."""
    messages_js = REPO_ROOT / "static" / "messages.js"
    script = r"""
'use strict';
const fs = require('fs');
const uiSrc = fs.readFileSync(process.argv[1], 'utf8');
const msgSrc = fs.readFileSync(process.argv[2], 'utf8');
function extractFunc(src, name) {
  const start = src.indexOf('function ' + name + '(');
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{', start) + 1;
  let depth = 1;
  while (depth && i < src.length) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') depth--;
    i++;
  }
  return src.slice(start, i);
}
const _anchorSceneCleanText = value => String(value || '').replace(/\s+/g, ' ').trim();
const _anchorSceneTextKey = value => _anchorSceneCleanText(value).toLowerCase();
const _anchorSceneActiveMode = () => 'transparent_stream';
const _anchorSceneFinalAnswerText = msg => String((msg && msg.content) || '');
const _anchorSceneRowsByMessageIndex = () => new Map([[1, [{
  role: 'tool',
  kind: 'tool_completed',
  text: 'run command',
  tool_call_id: 'tc-fail-2',
  row_id: 'r-fail-2',
  local_id: 'tc-fail-2',
  status: 'completed',
  snippet: 'Permission denied',
  is_error: false,
  started_at: null,
  tool: { id: 'tc-fail-2', name: 'terminal', args: {}, preview: 'cat /root/secret', snippet: 'Permission denied', is_error: false, done: true },
  payload: { tid: 'tc-fail-2', name: 'terminal', args: {}, preview: 'cat /root/secret', snippet: 'Permission denied', is_error: false, status: 'completed', done: true },
}]]]);
const _anchorSceneMessageRef = msg => JSON.stringify(msg);
const _anchorSceneRowDisplayHintForMode = () => 'chronological_activity';
const _anchorSceneRowLooksLikeFinalAnswer = () => false;
const _anchorSceneRowTextOverlapsExisting = () => false;
const _anchorSceneMessageRowsHaveThinking = () => false;
const _anchorSceneTurnDurationForSettlement = () => undefined;
const _anchorSceneExistingRowKey = eval('(' + extractFunc(msgSrc, '_anchorSceneExistingRowKey') + ')');
const _anchorSceneRowHasLiveIdentity = eval('(' + extractFunc(msgSrc, '_anchorSceneRowHasLiveIdentity') + ')');
const _anchorSceneSettleLiveRunningRow = eval('(' + extractFunc(msgSrc, '_anchorSceneSettleLiveRunningRow') + ')');
const _anchorSceneMergeToolRows = eval('(' + extractFunc(uiSrc, '_anchorSceneMergeToolRows') + ')');
const _completeSettledAnchorSceneForTurn = eval('(' + extractFunc(msgSrc, '_completeSettledAnchorSceneForTurn') + ')');

const messages = [
  { role: 'user', content: 'run' },
  { role: 'assistant', content: 'failed' },
];
const projected = {
  version: 'activity_scene_v1',
  mode: 'transparent_stream',
  identity: { session_id: 's1', stream_id: 'st1' },
  lifecycle: { status: 'completed', terminal_state: 'completed' },
  final_answer: 'failed',
  activity_rows: [{
    role: 'tool',
    kind: 'tool_completed',
    text: 'run command',
    tool_call_id: 'tc-fail-2',
    row_id: 'r-fail-2',
    local_id: 'tc-fail-2',
    status: 'error',
    snippet: '',
    is_error: true,
    started_at: 1700000001,
    tool: { id: 'tc-fail-2', name: 'terminal', args: {}, preview: 'cat /root/secret', snippet: '', is_error: true, done: true },
    payload: { tid: 'tc-fail-2', name: 'terminal', args: {}, preview: 'cat /root/secret', snippet: '', is_error: true, status: 'error', done: true },
  }],
};
const settled = _completeSettledAnchorSceneForTurn(messages, 1, projected);
process.stdout.write(JSON.stringify(settled.activity_rows[0]));
"""
    res = subprocess.run([NODE, "-e", script, str(UI_JS), str(messages_js)], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr
    row = json.loads(res.stdout)
    assert row["status"] == "error"
    assert row["is_error"] is True
    assert row["tool"]["is_error"] is True
    assert row["payload"]["is_error"] is True
    assert row["snippet"] == "Permission denied"
    assert row["tool"]["snippet"] == "Permission denied"
    assert row["started_at"] == 1700000001
