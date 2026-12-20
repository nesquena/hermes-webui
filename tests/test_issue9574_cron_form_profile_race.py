"""Browserless regression coverage for the cron form Profile race (#9574).

Opening "New job" schedules ``loadCronProfiles()`` and then unconditionally
rebuilds ``#cronFormProfile``.  If the user opens "Edit" for a job before that
fetch resolves, the late New callback used to rewrite the Edit select to the
server-default option; the subsequent Save then posted ``profile: ""`` and
unpinned the job.

The refresh now carries the generation of the form that scheduled it
(``_cronFormGeneration``, bumped on every ``_renderCronForm`` render) and a
callback from a stale generation returns without touching the DOM.
"""

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from tests.js_source_extract import extract_function


ROOT = Path(__file__).resolve().parents[1]
PANELS_JS = ROOT / "static" / "panels.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(
    NODE is None,
    reason="node is required to execute the cron profile refresh harness",
)

PROFILES = [
    {"name": "default", "is_default": True},
    {"name": "work"},
    {"name": "other"},
]

EDIT_SELECT_HTML = '<option value="work" selected>work</option>'

_DRIVER = r"""
const fs = require('fs');
const scenario = JSON.parse(process.argv[2] || '{}');
const fnSource = fs.readFileSync(process.argv[3], 'utf8');

const prelude = `
  let _cronFormGeneration = scenario.generation;
  let _cronProfilesCache = scenario.profiles || [];

  function _cronProfileName(profile){ return (profile || '').toString().trim(); }
  function t(key){ return key; }
  function esc(value){
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  let writes = 0;
  const select = {
    dataset: Object.assign({}, scenario.dataset || {}),
    _value: scenario.initialValue === undefined ? '' : scenario.initialValue,
    _innerHTML: scenario.initialHtml === undefined ? '' : scenario.initialHtml,
    get value(){ return this._value; },
    set value(v){ this._value = String(v); },
    get innerHTML(){ return this._innerHTML; },
    set innerHTML(v){
      this._innerHTML = String(v);
      writes += 1;
      const hit = /<option value="([^"]*)"[^>]*selected/.exec(this._innerHTML);
      this._value = hit ? hit[1] : '';
    },
  };

  function $(id){ return id === 'cronFormProfile' ? select : null; }
`;

const epilogue = `
  if (scenario.omitSelected) {
    _refreshCronProfileSelect();
  } else if (scenario.passGeneration) {
    _refreshCronProfileSelect(scenario.selected, scenario.generationArg);
  } else {
    _refreshCronProfileSelect(scenario.selected);
  }

  const values = [];
  for (const match of select.innerHTML.matchAll(/<option value="([^"]*)"/g)) {
    values.push(match[1]);
  }
  const selectedHit = /<option value="([^"]*)"[^>]*selected/.exec(select.innerHTML);

  return {
    value: select.value,
    innerHTML: select.innerHTML,
    writes,
    optionValues: values,
    selectedOption: selectedHit ? selectedHit[1] : null,
  };
`;

const harness = new Function('scenario', prelude + fnSource + epilogue);
console.log(JSON.stringify(harness(scenario)));
"""


@pytest.fixture(scope="module")
def driver_path(tmp_path_factory):
    path = tmp_path_factory.mktemp("cron-profile-race") / "cron_profile_race_driver.js"
    path.write_text(_DRIVER, encoding="utf-8")
    return str(path)


@pytest.fixture(scope="module")
def functions_path(tmp_path_factory):
    source = PANELS_JS.read_text(encoding="utf-8")
    extracted = "\n\n".join(
        extract_function(source, name)
        for name in ("_cronProfileOptions", "_refreshCronProfileSelect")
    )
    path = tmp_path_factory.mktemp("cron-profile-race") / "cron_profile_functions.js"
    path.write_text(extracted, encoding="utf-8")
    return str(path)


def _run(driver_path, functions_path, scenario):
    process = subprocess.run(
        [NODE, driver_path, json.dumps(scenario), functions_path],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if process.returncode != 0:
        raise RuntimeError(f"node cron profile driver failed: {process.stderr.strip()}")
    return json.loads(process.stdout)


def test_stale_generation_leaves_edit_select_untouched(driver_path, functions_path):
    """The late "New" callback must not reset the Edit form's profile select."""
    payload = _run(
        driver_path,
        functions_path,
        {
            "generation": 2,
            "passGeneration": True,
            "generationArg": 1,
            "selected": "",
            "profiles": PROFILES,
            "initialValue": "work",
            "initialHtml": EDIT_SELECT_HTML,
        },
    )

    assert payload["value"] == "work", (
        "stale generation reset the Edit profile select "
        f"to {payload['value']!r} (writes={payload['writes']})"
    )
    assert payload["writes"] == 0
    assert payload["innerHTML"] == EDIT_SELECT_HTML


def test_current_generation_rebuilds_options_and_keeps_job_profile(
    driver_path, functions_path
):
    payload = _run(
        driver_path,
        functions_path,
        {
            "generation": 2,
            "passGeneration": True,
            "generationArg": 2,
            "selected": "work",
            "profiles": PROFILES,
            "initialValue": "work",
            "initialHtml": EDIT_SELECT_HTML,
        },
    )

    assert payload["writes"] == 1
    assert payload["selectedOption"] == "work"
    assert payload["value"] == "work"
    assert "" in payload["optionValues"]
    assert "other" in payload["optionValues"]


def test_undefined_selected_preserves_current_value(driver_path, functions_path):
    """`selected === undefined` keeps whatever the select currently holds."""
    payload = _run(
        driver_path,
        functions_path,
        {
            "generation": 2,
            "omitSelected": True,
            "profiles": PROFILES,
            "initialValue": "other",
            "initialHtml": '<option value="other" selected>other</option>',
        },
    )

    assert payload["writes"] == 1
    assert payload["value"] == "other"
    assert payload["selectedOption"] == "other"


def test_user_picked_profile_survives_current_generation_refresh(
    driver_path, functions_path
):
    """A profile the user already picked is not clobbered by the refresh."""
    payload = _run(
        driver_path,
        functions_path,
        {
            "generation": 2,
            "passGeneration": True,
            "generationArg": 2,
            "selected": "work",
            "profiles": PROFILES,
            "initialValue": "other",
            "initialHtml": '<option value="other" selected>other</option>',
            "dataset": {"cronProfileTouched": "1"},
        },
    )

    assert payload["writes"] == 1
    assert payload["value"] == "other"
    assert payload["selectedOption"] == "other"


def test_form_callbacks_capture_and_check_generation():
    """Every form render bumps the generation and both openers pass it along."""
    source = PANELS_JS.read_text(encoding="utf-8")

    render_start = source.index("function _renderCronForm(")
    assert "_cronFormGeneration += 1" in source[render_start:render_start + 4000]

    for name in ("openCronCreate", "openCronEdit"):
        body = extract_function(source, name)
        assert "_cronFormGeneration" in body, f"{name} does not capture the form generation"
        assert "profileGeneration" in body, f"{name} does not pass the captured generation"


# ── Delayed-response opener/render/Save regression ──────────────────────────
#
# The source check above only proves the identifier appears in each opener's
# body; it cannot prove the captured generation is actually forwarded to
# ``_refreshCronProfileSelect``.  This harness drives the real
# ``openCronCreate``/``openCronEdit``/``loadCronProfiles``/
# ``_refreshCronProfileSelect``/``saveCronForm`` against a minimal fake DOM and
# parks the ``/api/profiles`` reply of the FIRST form, then opens the other
# form and releases the parked reply: the stale callback must not rebuild the
# select owned by the newer form, and Save must post the newer form's profile.
# ``_renderCronForm`` is the documented seam: the fake render reproduces the two
# facts the openers depend on (a fresh ``#cronFormProfile`` select per render,
# and the ``_cronFormGeneration`` bump, which the source check pins).

_SEQUENCE_PRELUDE = r"""
'use strict';
const PROFILES = [
  { name: 'default', is_default: true },
  { name: 'work' },
  { name: 'other' },
];
const JOB = { id: 'job-1', name: 'Work digest', schedule: { kind: 'cron', expr: '0 9 * * *' },
  prompt: 'WORK PROMPT', deliver: 'local', profile: 'work' };

function field(value) {
  return { value: value == null ? '' : String(value), dataset: {}, style: {}, textContent: '',
    addEventListener() {}, focus() {} };
}
function makeSelect() {
  return {
    dataset: {}, style: {}, _value: '', _html: '',
    get value() { return this._value; },
    set value(v) { this._value = String(v == null ? '' : v); },
    get innerHTML() { return this._html; },
    set innerHTML(v) {
      this._html = String(v);
      const hit = /<option value="([^"]*)"[^>]*selected/.exec(this._html);
      this._value = hit ? hit[1] : '';
    },
    addEventListener() {},
  };
}
const els = { taskDetailTitle: field(''), taskDetailBody: field(''), taskDetailEmpty: field('') };
function $(id) { return els[id] || null; }
const document = { title: '', createElement() { return field(''); }, querySelectorAll() { return []; } };
const window = {};
const localStorage = { getItem() { return null; }, setItem() {}, removeItem() {} };
const S = { activeProfile: 'work', activeProfileIsDefault: false, session: null, messages: [] };

// panels.js module state (initial values as declared in panels.js)
let _currentPanel = 'tasks';
let _cronFormGeneration = 0;
let _cronProfilesCache = null;
let _cronMode = 'empty';
let _cronPreFormDetail = null;
let _editingCronId = null;
let _cronIsDuplicate = false;
let _cronSelectedSkills = [];
let _cronSkillsCache = null;
let _cronModelPickerTouched = false;
let _cronList = [];
let _cronLoadGeneration = 0;
let _cronAcceptedLoadGeneration = 0;
let _cronLatestLoadSettled = Promise.resolve();
let _currentCronDetail = null;
let _currentCronDetailKey = '';
const _cronNewJobIds = new Set();

const calls = { profiles: 0, forms: [], creates: [], updates: [] };
let holdProfiles = true;
const heldProfiles = [];
async function api(url, opts) {
  if (url === '/api/profiles') {
    calls.profiles += 1;
    const reply = () => ({ profiles: PROFILES.map(p => Object.assign({}, p)) });
    if (holdProfiles) return new Promise(resolve => heldProfiles.push(() => resolve(reply())));
    return reply();
  }
  if (url === '/api/skills') return { skills: [] };
  if (url === '/api/crons/create') {
    calls.creates.push(JSON.parse(opts.body));
    return { id: 'new-1' };
  }
  if (url === '/api/crons/update') {
    calls.updates.push(JSON.parse(opts.body));
    return { ok: true };
  }
  throw new Error('unexpected api ' + url);
}
async function loadCrons() { return { jobs: _cronList }; }
function _bindCronSkillPicker() {}
function _closeMobileSidebarAfterPanelSelection() {}
function switchPanel(name) { _currentPanel = name; }
function showToast() {}
function t(key) { return key; }
function esc(v) { return String(v == null ? '' : v); }
function _clearCronDetail() {}
function openCronDetail() {}
function tick() { return new Promise(resolve => setTimeout(resolve, 10)); }

// The seam: a fresh select plus the real render's generation bump.
function _renderCronForm(args) {
  calls.forms.push(args);
  _cronFormGeneration += 1;
  els.cronFormName = field(args.name || '');
  els.cronFormSchedule = field(args.schedule === undefined ? '' : args.schedule);
  els.cronFormPrompt = field(args.prompt || '');
  els.cronFormDeliver = field(args.deliver || 'local');
  const sel = makeSelect();
  sel.innerHTML = _cronProfileOptions(args.profile || '');
  els.cronFormProfile = sel;
  els.cronFormModel = field(args.model || '');
  els.cronFormToastNotifications = { checked: args.toast_notifications !== false };
  els.cronFormBadgeNotifications = { checked: args.badge_notifications !== false };
  els.cronFormError = { style: { display: '' }, textContent: '' };
  els.taskDetailBody.innerHTML = '<form id="cronForm"></form>';
}
"""


def _sequence_script(body: str) -> str:
    source = PANELS_JS.read_text(encoding="utf-8")
    plain = "\n\n".join(
        extract_function(source, name)
        for name in (
            "_cronProfileName",
            "_cronProfileOptions",
            "_refreshCronProfileSelect",
            "openCronCreate",
            "openCronEdit",
            "_cronScheduleForEdit",
            "_modelBareNameForProvider",
            "_cronModelBareName",
            "_cronProviderForClear",
        )
    )
    async_defs = "\n\n".join(
        extract_function(source, name, prefix="async function")
        for name in ("loadCronProfiles", "saveCronForm")
    )
    return (
        _SEQUENCE_PRELUDE
        + "\n"
        + plain
        + "\n\n"
        + async_defs
        + "\n(async () => {\n"
        + body
        + "\n})().catch(err => { console.error(err && err.stack || err); process.exit(1); });\n"
    )


def _run_sequence(body: str) -> dict:
    if NODE is None:
        pytest.skip("node is required to execute the cron form sequence harness")
    with tempfile.NamedTemporaryFile(
        "w", suffix=".js", delete=False, encoding="utf-8"
    ) as handle:
        handle.write(_sequence_script(body))
        path = Path(handle.name)
    try:
        process = subprocess.run(
            [NODE, str(path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    finally:
        path.unlink(missing_ok=True)
    if process.returncode != 0:
        raise RuntimeError(f"node cron sequence harness failed: {process.stderr.strip()}")
    return json.loads(process.stdout)


def test_delayed_new_reply_does_not_clobber_edit_select_or_its_save():
    """#9574 sequence: open New (profile list reply parked), then open Edit for
    a job pinned to ``work``, then let the stale New reply land.  The Edit
    select must keep ``work`` and Save must submit ``profile: \"work\"``."""
    result = _run_sequence(r"""
openCronCreate();
const newSelect = els.cronFormProfile;
openCronEdit(JOB);
const editSelect = els.cronFormProfile;
const heldNew = heldProfiles[0];
const heldEdit = heldProfiles[1];
heldEdit();
await tick(); await tick();
const editApplied = { value: editSelect.value, sameSelect: els.cronFormProfile === editSelect };
heldNew();
await tick(); await tick();
const afterStale = { value: editSelect.value, sameSelect: els.cronFormProfile === editSelect };
await saveCronForm();
await tick();
process.stdout.write(JSON.stringify({
  requests: calls.profiles,
  heldCount: heldProfiles.length,
  forms: calls.forms.map(f => f.profile || ''),
  editApplied, afterStale,
  updates: calls.updates, creates: calls.creates,
  newSelectDistinct: newSelect !== editSelect,
  error: els.cronFormError && els.cronFormError.textContent,
}));
""")
    assert result["requests"] == 2, f"each opener must request the profile list: {result}"
    assert result["heldCount"] == 2
    assert result["newSelectDistinct"] is True, "each render owns a fresh profile select"
    assert result["forms"] == ["", "work"]
    assert result["editApplied"] == {"value": "work", "sameSelect": True}
    assert result["afterStale"] == {"value": "work", "sameSelect": True}, (
        f"the stale New reply clobbered the Edit select: {result['afterStale']}"
    )
    assert result["creates"] == [], "Edit Save must not create a new job"
    assert len(result["updates"]) == 1, f"Save did not reach the update POST: {result['updates']}"
    assert result["updates"][0]["job_id"] == "job-1"
    assert result["updates"][0]["profile"] == "work", (
        f"Save posted profile {result['updates'][0]['profile']!r} instead of the job's 'work'"
    )


def test_delayed_edit_reply_does_not_pin_the_new_form_to_the_job_profile():
    """Mirror direction: open Edit (reply parked), then open New, then let the
    stale Edit reply land.  The New select must stay on the server default and
    Save must post ``profile: \"\"`` -- a stale Edit reply must not pin a brand
    new job to the edited job's profile."""
    result = _run_sequence(r"""
openCronEdit(JOB);
const editSelect = els.cronFormProfile;
openCronCreate();
const newSelect = els.cronFormProfile;
const heldEdit = heldProfiles[0];
const heldNew = heldProfiles[1];
heldNew();
await tick(); await tick();
const newApplied = { value: newSelect.value, sameSelect: els.cronFormProfile === newSelect };
heldEdit();
await tick(); await tick();
const afterStale = { value: newSelect.value, sameSelect: els.cronFormProfile === newSelect };
els.cronFormPrompt.value = 'NEW PROMPT';   // what the user typed in the New form
await saveCronForm();
await tick();
process.stdout.write(JSON.stringify({
  requests: calls.profiles,
  heldCount: heldProfiles.length,
  editSelectDistinct: editSelect !== newSelect,
  newApplied, afterStale,
  updates: calls.updates, creates: calls.creates,
  error: els.cronFormError && els.cronFormError.textContent,
}));
""")
    assert result["requests"] == 2
    assert result["heldCount"] == 2
    assert result["editSelectDistinct"] is True
    assert result["newApplied"] == {"value": "", "sameSelect": True}
    assert result["afterStale"] == {"value": "", "sameSelect": True}, (
        f"the stale Edit reply changed the New select: {result['afterStale']}"
    )
    assert result["updates"] == [], "New Save must not update an existing job"
    assert len(result["creates"]) == 1, f"Save did not reach the create POST: {result['creates']}"
    assert result["creates"][0]["profile"] == "", (
        f"Save pinned the new job to profile {result['creates'][0]['profile']!r}"
    )
    assert result["creates"][0]["prompt"] == "NEW PROMPT"


def test_fresh_edit_reply_still_fills_the_profile_options():
    """Control: the generation guard must not suppress a reply that belongs to
    the current form -- the Edit select is rebuilt from the fetched profile
    list and keeps the job's profile."""
    result = _run_sequence(r"""
openCronEdit(JOB);
const editSelect = els.cronFormProfile;
heldProfiles[0]();
await tick(); await tick();
process.stdout.write(JSON.stringify({
  value: editSelect.value,
  html: editSelect.innerHTML,
  forms: calls.forms.length,
}));
""")
    assert result["forms"] == 1
    assert result["value"] == "work"
    for option in ('value="default"', 'value="work"', 'value="other"'):
        assert option in result["html"], f"profile option {option} missing from the refreshed select"
