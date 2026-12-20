"""#9601: the create toast must describe the operation that was submitted.

``saveCronForm`` chooses the success toast after ``await api('/api/crons/create')``.
Reading ``_cronIsDuplicate`` at that point describes whatever form is visible
when the response lands, not the request that was sent: an ordinary New job
save whose response arrives after the user opened Duplicate says "Job duplicated
(paused)", and a pending duplicate whose response arrives after the user opened
New job says "Job created". The toast belongs to the operation captured before
the request.

The harness extracts ``saveCronForm``, ``duplicateCurrentCron`` and
``openCronCreate`` from ``static/panels.js`` (production text, not a copy) and
drives them in node with stubbed collaborators, holding the create response so
navigation can happen while the request is in flight. The two controls (no
navigation) keep the ordinary-create and duplicate toasts.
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

pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")

HARNESS = r"""
const assert = require('assert');
const fs = require('fs');
const src = fs.readFileSync(PANELS_PATH, 'utf8');

function extract(name) {
  const re = new RegExp('((async\\s+)?function\\s+' + name + '\\s*\\()');
  const m = re.exec(src);
  assert(m, 'missing production function: ' + name);
  let i = src.indexOf('(', m.index);
  let depth = 0;
  for (; i < src.length; i++) {
    if (src[i] === '(') depth++;
    else if (src[i] === ')') { depth--; if (depth === 0) break; }
  }
  let j = src.indexOf('{', i);
  depth = 0;
  for (; j < src.length; j++) {
    if (src[j] === '{') depth++;
    else if (src[j] === '}') { depth--; if (depth === 0) { j++; break; } }
  }
  assert(j > i, 'function body did not terminate: ' + name);
  return src.slice(m.index, j);
}

function el(value) {
  return { value: value, checked: true, style: {}, dataset: {}, textContent: '', innerHTML: '' };
}
const fields = {
  cronFormName: el('nightly copy'),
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
const flagAtToast = [];
function showToast(msg) { toasts.push(msg); flagAtToast.push(_cronIsDuplicate); }

const writes = [];
let pendingCreate = null;
function api(url, opts) {
  if (opts && opts.method === 'POST') {
    writes.push({ url: url, body: JSON.parse(opts.body) });
    return new Promise(resolve => { pendingCreate = resolve; });
  }
  return Promise.resolve({ jobs: [], skills: [] });
}
async function loadCrons() { return { jobs: [] }; }
function _clearCronDetail() {}
function openCronDetail() {}
function switchPanel() {}
function _renderCronForm() {}
function _bindCronSkillPicker() {}
function _cronScheduleForEdit() { return '0 8 * * *'; }
function _cronModelBareName(m) { return m; }
function _cronProviderForClear() { return null; }
async function loadCronProfiles() { return []; }
function _refreshCronProfileSelect() {}
function _closeMobileSidebarAfterPanelSelection() {}

let _cronList = [];
let _cronLoadGeneration = 0;
let _cronAcceptedLoadGeneration = 0;
let _cronLatestLoadSettled = null;
let _cronMode = 'create';
let _currentPanel = 'tasks';
let _currentCronDetailKey = null;
let _currentCronDetail = {
  id: 'job-1', name: 'nightly', prompt: 'Do work', schedule: '0 8 * * *',
  deliver: 'local', profile: 'default',
};
let _editingCronId = null;
let _cronPreFormDetail = null;
let _cronModelPickerTouched = false;
let _cronSkillsCache = null;
let _cronSelectedSkills = [];
let _cronIsDuplicate = __DUPLICATE__;

eval(extract('saveCronForm'));
eval(extract('duplicateCurrentCron'));
eval(extract('openCronCreate'));

(async () => {
  const inFlight = saveCronForm();
  assert(pendingCreate, 'create request was not issued before navigation');
  __NAVIGATE__
  pendingCreate({ id: 'saved' });
  await inFlight;
  console.log(JSON.stringify({ toasts: toasts, writes: writes, flagAtToast: flagAtToast }));
})().catch(err => { console.error(err && err.stack || err); process.exit(1); });
"""

NAV = {
    "none": "",
    "duplicate": "duplicateCurrentCron();",
    "new": "openCronCreate();",
}


def _run_case(duplicate: bool, nav: str, tmp_path: Path) -> dict:
    script = HARNESS.replace("PANELS_PATH", json.dumps(str(PANELS).replace("\\", "/")))
    script = script.replace("__DUPLICATE__", "true" if duplicate else "false")
    script = script.replace("__NAVIGATE__", NAV[nav])
    script_path = tmp_path / "harness_9601_owner.js"
    script_path.write_text(script, encoding="utf-8")
    result = subprocess.run(
        [NODE, str(script_path)], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


CASES = [
    # id, duplicate op, navigation while in flight, expected toast, paused request
    ("ordinary-save-then-duplicate", False, "duplicate", "cron_job_created", False),
    ("duplicate-then-new-job", True, "new", "cron_duplicated", True),
    ("duplicate-control", True, "none", "cron_duplicated", True),
    ("ordinary-create-control", False, "none", "cron_job_created", False),
]


@pytest.mark.parametrize(
    "duplicate,nav,expected_toast,paused_request",
    [c[1:] for c in CASES],
    ids=[c[0] for c in CASES],
)
def test_create_toast_names_the_submitted_operation(
    duplicate, nav, expected_toast, paused_request, tmp_path
):
    """Navigation during an in-flight save must not relabel the toast."""
    out = _run_case(duplicate, nav, tmp_path)

    assert len(out["writes"]) == 1, out
    write = out["writes"][0]
    assert write["url"] == "/api/crons/create", out
    assert (write["body"].get("enabled") is False) is paused_request, out
    assert out["toasts"] == [expected_toast], out


def test_navigation_flips_the_form_flag_while_the_save_is_in_flight(tmp_path):
    """The two ordering controls: the live flag really is the opposite of the
    operation at toast time, so the assertion above is not vacuous."""
    ordinary = _run_case(False, "duplicate", tmp_path)
    assert ordinary["flagAtToast"] == [True], ordinary
    assert ordinary["toasts"] == ["cron_job_created"], ordinary

    dup = _run_case(True, "new", tmp_path)
    assert dup["flagAtToast"] == [False], dup
    assert dup["toasts"] == ["cron_duplicated"], dup
