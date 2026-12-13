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
