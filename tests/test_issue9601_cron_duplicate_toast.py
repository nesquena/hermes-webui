"""#9601: the duplicate flow must announce the paused copy, not "Job created".

``saveCronForm`` sends ``enabled: false`` when ``_cronIsDuplicate`` is set, and the
duplicate page tells the user the copy starts paused. The success toast still used
the generic ``cron_job_created`` string, so the user was told an *active* job had
been created.

The server half (honouring ``enabled: false`` on ``POST /api/crons/create``) shipped
in #9606 and is covered by ``tests/test_issue9601_cron_duplicate_created_paused.py``.
This file pins only the toast selection: ``saveCronForm`` is extracted from
``static/panels.js`` (production text, not a copy) and driven in node with stubbed
collaborators, capturing the i18n key handed to ``showToast``. The non-duplicate
case is the control: normal creation must keep the original toast.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
REPO = Path(__file__).resolve().parents[1]
PANELS = REPO / "static" / "panels.js"
I18N = REPO / "static" / "i18n.js"

pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")

HARNESS = r"""
const assert = require('assert');
const fs = require('fs');
const src = fs.readFileSync(PANELS_PATH, 'utf8');
function extract(name) {
  const start = src.search(new RegExp('(async\\s+)?function\\s+' + name + '\\s*\\('));
  assert(start >= 0, name);
  let i = src.indexOf('{', start) + 1, depth = 1;
  while (depth && i < src.length) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') depth--;
    i++;
  }
  return src.slice(start, i);
}
function el(value) {
  return { value: value, checked: true, style: {}, dataset: {}, textContent: '', innerHTML: '' };
}
const fields = {
  cronFormName: el('Copy of nightly'),
  cronFormSchedule: el('0 8 * * *'),
  cronFormPrompt: el('Do work'),
  cronFormDeliver: el('local'),
  cronFormProfile: el('default'),
  cronFormToastNotifications: el(''),
  cronFormBadgeNotifications: el(''),
  cronFormError: el(''),
  cronFormModel: null,
};
function $(id) { return fields[id] || null; }
function t(key) { return key; }
const toasts = [];
function showToast(msg) { toasts.push(msg); }
const writes = [];
function api(url, opts) {
  if (opts && opts.method === 'POST') {
    writes.push({ url: url, body: JSON.parse(opts.body) });
    return Promise.resolve({ id: 'saved' });
  }
  return Promise.resolve({ jobs: [] });
}
async function loadCrons() { return { jobs: [] }; }
function _clearCronDetail() {}
function openCronDetail() {}
let _cronList = [];
let _cronLoadGeneration = 0;
let _cronAcceptedLoadGeneration = 0;
let _cronLatestLoadSettled = null;
let _cronMode = 'create';
let _currentPanel = 'tasks';
let _currentCronDetailKey = null;
let _editingCronId = null;
let _cronPreFormDetail = null;
let _cronIsDuplicate = __DUPLICATE__;
let _cronSelectedSkills = [];
eval(extract('saveCronForm'));
(async () => {
  await saveCronForm();
  console.log(JSON.stringify({ toasts: toasts, writes: writes }));
})().catch(err => { console.error(err && err.stack || err); process.exit(1); });
"""


def _run_save(duplicate: bool, tmp_path: Path) -> dict:
    script = HARNESS.replace("PANELS_PATH", json.dumps(str(PANELS)))
    script = script.replace("__DUPLICATE__", "true" if duplicate else "false")
    script_path = tmp_path / "harness_9601_toast.js"
    script_path.write_text(script, encoding="utf-8")
    result = subprocess.run(
        [NODE, str(script_path)], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize(
    "duplicate,expected_toast",
    [(True, "cron_duplicated"), (False, "cron_job_created")],
    ids=["duplicate", "normal-create"],
)
def test_duplicate_flow_selects_the_matching_toast(duplicate, expected_toast, tmp_path):
    """A duplicate announces the paused copy; normal creation keeps its toast."""
    out = _run_save(duplicate, tmp_path)
    assert len(out["writes"]) == 1, out
    assert out["writes"][0]["url"] == "/api/crons/create", out
    assert out["toasts"] == [expected_toast], out


def test_duplicate_flow_still_asks_the_server_for_a_paused_job(tmp_path):
    """The toast says "paused" for the same request that ships ``enabled: false``."""
    out = _run_save(True, tmp_path)
    assert out["writes"][0]["body"].get("enabled") is False, out


def test_both_toast_keys_exist_in_the_default_locale():
    i18n = I18N.read_text(encoding="utf-8")
    assert "cron_duplicated: 'Job duplicated (paused)'" in i18n
    assert "cron_job_created: 'Job created'" in i18n
