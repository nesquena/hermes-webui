"""Regression coverage for #9403: saving the cron edit form must not write back
fields that changed elsewhere while the form was open.

The edit form is filled once, by ``openCronEdit``. If ``hermes cron edit``, the
agent's ``cronjob`` tool or another tab changes the job meanwhile, the form still
shows the old values. ``update_job`` merges ``{**job, **updates}``, so every
field the form re-sends unchanged silently reverts that other change.

These tests run the real ``saveCronForm`` out of ``static/panels.js`` in Node,
capture the ``/api/crons/update`` body, and feed it through the real
``_handle_cron_update`` against a job that was changed after the form opened.
"""
from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PANELS_JS = (REPO / "static" / "panels.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")


def _function_source(name: str) -> str:
    marker = f"function {name}("
    start = PANELS_JS.find(marker)
    assert start != -1, f"{name} not found"
    if PANELS_JS[max(0, start - 6):start] == "async ":
        start -= 6
    paren = PANELS_JS.find("(", start)
    depth = 0
    brace = -1
    for idx in range(paren, len(PANELS_JS)):
        ch = PANELS_JS[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                brace = PANELS_JS.find("{", idx)
                break
    assert brace != -1, f"{name} body not found"
    depth = 0
    for idx in range(brace, len(PANELS_JS)):
        ch = PANELS_JS[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return PANELS_JS[start:idx + 1]
    raise AssertionError(f"{name} body did not terminate")


def _optional_source(name: str) -> str:
    return _function_source(name) if f"function {name}(" in PANELS_JS else ""


# The job as the form loaded it (the issue's "sales" job, an `every 1h` interval
# whose schedule_display is `every 60m`).
OPENED_JOB = {
    "id": "job9403",
    "name": "sales",
    "prompt": "P0 weekly sales report",
    "schedule": {"kind": "interval", "minutes": 60, "display": "every 60m"},
    "schedule_display": "every 60m",
    "deliver": "local",
    "profile": "",
    "model": None,
    "provider": None,
    "toast_notifications": True,
    "badge_notifications": True,
}


def _save_body(form: dict, *, picker_touched: bool = False, model_value: str = "",
               opened: dict = OPENED_JOB, touched: tuple = ()) -> dict:
    """Run the real saveCronForm with the edit form showing ``form``."""
    sources = "\n".join(
        _optional_source(n)
        for n in (
            "_cronScheduleForEdit",
            "_modelBareNameForProvider",
            "_cronModelBareName",
            "_cronProviderForClear",
            "_cronFormControlText",
            "_cronEditChangedFields",
        )
    )
    script = f"""
{sources}
{_function_source('saveCronForm')}
let _cronPreFormDetail = {json.dumps(opened)};
let _editingCronId = {json.dumps(opened['id'])};
let _cronModelPickerTouched = {json.dumps(picker_touched)};
let _cronFormTouched = new Set({json.dumps(list(touched))});
let _cronMode = 'edit', _currentPanel = 'tasks', _currentCronDetailKey = 'k';
let _cronIsDuplicate = false, _cronSelectedSkills = [], _cronList = [];
const form = {json.dumps(form)};
const fields = {{
  cronFormName: {{value: form.name}},
  cronFormSchedule: {{value: form.schedule}},
  cronFormPrompt: {{value: form.prompt}},
  cronFormDeliver: {{value: form.deliver}},
  cronFormProfile: {{value: form.profile}},
  cronFormToastNotifications: {{checked: form.toast}},
  cronFormBadgeNotifications: {{checked: form.badge}},
  cronFormError: {{style: {{}}, textContent: ''}},
  cronFormModel: {{value: {json.dumps(model_value)}, dataset: {{loaded: '1'}}}},
}};
const $ = id => fields[id] || null;
const t = k => k;
let sent = null;
async function api(url, opts) {{ sent = JSON.parse(opts.body); throw new Error('stop'); }}
saveCronForm().then(() => process.stdout.write(JSON.stringify(sent)));
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _unchanged_form(**overrides) -> dict:
    form = {
        "name": OPENED_JOB["name"],
        "schedule": OPENED_JOB["schedule_display"],
        "prompt": OPENED_JOB["prompt"],
        "deliver": OPENED_JOB["deliver"],
        "profile": OPENED_JOB["profile"],
        "toast": True,
        "badge": True,
    }
    form.update(overrides)
    return form


class _Handler:
    def __init__(self):
        self.status = None
        self.wfile = io.BytesIO()

    def send_response(self, code):
        self.status = code

    def send_header(self, *_):
        pass

    def end_headers(self):
        pass


def _apply_through_route(monkeypatch, body: dict, current_job: dict) -> dict:
    """Send ``body`` through the real _handle_cron_update onto ``current_job``,
    with update_job merging the way hermes-agent's does ({**job, **updates})."""
    import api.routes as routes

    store = {current_job["id"]: dict(current_job)}

    def update_job(job_id, updates):
        job = store.get(job_id)
        if job is None:
            return None
        store[job_id] = {**job, **updates}
        return store[job_id]

    cron_pkg = types.ModuleType("cron")
    cron_pkg.__path__ = []
    cron_jobs = types.ModuleType("cron.jobs")
    cron_jobs.update_job = update_job
    monkeypatch.setitem(sys.modules, "cron", cron_pkg)
    monkeypatch.setitem(sys.modules, "cron.jobs", cron_jobs)
    monkeypatch.setattr(routes, "_cron_job_for_api", lambda job: job)

    handler = _Handler()
    routes._handle_cron_update(handler, body)
    assert handler.status == 200
    return store[current_job["id"]]


@pytest.mark.parametrize(
    "other_edit",
    [
        pytest.param({"prompt": "P1 include refunds"}, id="race_prompt"),
        pytest.param({"model": "gpt-other", "provider": "openrouter"}, id="race_model"),
        pytest.param({"deliver": "telegram", "schedule_display": "every 2h"}, id="race_deliver_schedule"),
    ],
)
def test_name_only_save_keeps_edit_made_while_form_was_open(monkeypatch, other_edit):
    # A opens the form (OPENED_JOB); B changes the job; A changes only Name and saves.
    body = _save_body(_unchanged_form(name="sales (weekly)"))
    assert body["job_id"] == OPENED_JOB["id"]
    assert body["name"] == "sales (weekly)"
    job_after_b = {**OPENED_JOB, **other_edit}
    after = _apply_through_route(monkeypatch, body, job_after_b)
    assert after["name"] == "sales (weekly)"
    for key, value in other_edit.items():
        assert after[key] == value, f"A's save reverted B's {key}: sent {body}"


def test_name_only_save_does_not_resend_schedule():
    # Re-sending `schedule` makes update_job recompute next_run_at (#9403).
    body = _save_body(_unchanged_form(name="sales (weekly)"))
    assert set(body) == {"job_id", "name"}, body


def test_fields_the_user_changed_are_still_sent():
    body = _save_body(
        _unchanged_form(prompt="P2 A's prompt", schedule="every 2h", deliver="telegram",
                        profile="work", toast=False, badge=False)
    )
    assert body == {
        "job_id": OPENED_JOB["id"],
        "prompt": "P2 A's prompt",
        "schedule": "every 2h",
        "deliver": "telegram",
        "profile": "work",
        "toast_notifications": False,
        "badge_notifications": False,
    }


def test_model_pick_is_sent_and_untouched_default_is_not():
    picked = _save_body(_unchanged_form(), picker_touched=True, model_value="gpt-5")
    assert picked["model"] == "gpt-5"
    assert "provider" in picked
    untouched = _save_body(_unchanged_form())
    assert "model" not in untouched and "provider" not in untouched, untouched


# A job saved with a provider-prefixed model. The picker restores it under its
# normalized spelling (`gpt-5`), so its value never equals the raw saved pair.
PREFIXED_JOB = {**OPENED_JOB, "model": "@openai:gpt-5", "provider": "openai"}


@pytest.mark.parametrize(
    "restored_value",
    [
        pytest.param("gpt-5", id="prefix_stripped"),
        pytest.param("@openai:gpt-5", id="prefixed"),
        pytest.param("openai/gpt-5", id="canonical_alias"),
    ],
)
def test_untouched_picker_does_not_resend_normalized_model(monkeypatch, restored_value):
    # A opens a job saved as @openai:gpt-5; B switches it to another pair;
    # A changes only Name and saves without touching the model picker.
    body = _save_body(_unchanged_form(name="sales (weekly)"),
                      model_value=restored_value, opened=PREFIXED_JOB)
    assert "model" not in body and "provider" not in body, body
    job_after_b = {**PREFIXED_JOB, "model": "claude-other", "provider": "anthropic"}
    after = _apply_through_route(monkeypatch, body, job_after_b)
    assert after["name"] == "sales (weekly)"
    assert (after["model"], after["provider"]) == ("claude-other", "anthropic")


def test_touched_picker_on_prefixed_job_still_sends_the_pair(monkeypatch):
    body = _save_body(_unchanged_form(), picker_touched=True,
                      model_value="gpt-5-mini", opened=PREFIXED_JOB)
    assert body["model"] == "gpt-5-mini"
    assert "provider" in body
    after = _apply_through_route(monkeypatch, body, PREFIXED_JOB)
    assert after["model"] == "gpt-5-mini"


# #9403 gate: a field the user edited must be sent even when its final value
# equals what the form opened with, or the user's choice loses to another writer.
@pytest.mark.parametrize(
    "field, form_override, other_edit",
    [
        pytest.param("name", {}, {"name": "sales (B)"}, id="name_restored"),
        pytest.param("prompt", {}, {"prompt": "P1 include refunds"}, id="prompt_restored"),
        pytest.param("deliver", {}, {"deliver": "telegram"}, id="deliver_reselected"),
        pytest.param("toast_notifications", {}, {"toast_notifications": False}, id="toast_toggled_back"),
    ],
)
def test_field_the_user_edited_back_to_its_opened_value_is_sent(monkeypatch, field, form_override, other_edit):
    # A edits the field (e.g. types a new name, then restores the old one) and
    # saves; meanwhile B changed that same field. A's deliberate choice wins.
    body = _save_body(_unchanged_form(**form_override), touched=(field,))
    assert field in body, body
    after = _apply_through_route(monkeypatch, body, {**OPENED_JOB, **other_edit})
    assert after[field] == OPENED_JOB[field]


def test_second_save_from_the_same_form_sends_the_latest_choice(monkeypatch):
    # First save (name -> "sales v2") is accepted, the form stays open, and the
    # user sets the name back to the value the form opened with and saves again.
    first = _save_body(_unchanged_form(name="sales v2"), touched=("name",))
    stored = _apply_through_route(monkeypatch, first, OPENED_JOB)
    assert stored["name"] == "sales v2"
    second = _save_body(_unchanged_form(), touched=("name",))
    assert second == {"job_id": OPENED_JOB["id"], "name": OPENED_JOB["name"]}
    after = _apply_through_route(monkeypatch, second, stored)
    assert after["name"] == OPENED_JOB["name"]


def test_untouched_fields_stay_out_when_another_field_was_touched():
    body = _save_body(_unchanged_form(name="sales (weekly)"), touched=("name",))
    assert set(body) == {"job_id", "name"}, body


def test_form_controls_mark_their_field_touched():
    script = f"""
let _cronFormTouched = new Set();
{_function_source('_cronFormFieldForControl')}
{_function_source('_bindCronFormTouched')}
const listeners = {{}};
const form = {{addEventListener: (type, fn) => {{ (listeners[type] = listeners[type] || []).push(fn); }}}};
_bindCronFormTouched(form);
const fire = (type, id) => listeners[type].forEach(fn => fn({{target: {{id}}}}));
fire('input', 'cronFormName');
fire('change', 'cronFormScheduleWeekday');
fire('change', 'cronFormBadgeNotifications');
fire('input', 'cronFormSkillSearch');
process.stdout.write(JSON.stringify([..._cronFormTouched].sort()));
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ["badge_notifications", "name", "schedule"]


# #9403 gate: a prompt stored with CRLF (or lone CR) line endings reads back from
# its textarea with LF. Left untouched, it must still compare equal to what the
# form opened with, or a name-only save resends the old prompt over a newer one.
CRLF_JOB = {**OPENED_JOB, "prompt": "first line\r\nsecond line"}
CR_JOB = {**OPENED_JOB, "prompt": "first line\rsecond line"}
LF_JOB = {**OPENED_JOB, "prompt": "first line\nsecond line"}


@pytest.mark.parametrize(
    "opened",
    [
        pytest.param(CRLF_JOB, id="crlf"),
        pytest.param(CR_JOB, id="lone_cr"),
        pytest.param(LF_JOB, id="lf_control"),
    ],
)
def test_untouched_multiline_prompt_is_not_resent(monkeypatch, opened):
    # A opens the job; the textarea reports the prompt with LF line endings.
    # B changes the prompt; A changes only Name and saves.
    body = _save_body(_unchanged_form(name="sales (weekly)", prompt="first line\nsecond line"),
                      opened=opened, touched=("name",))
    assert set(body) == {"job_id", "name"}, body
    after = _apply_through_route(monkeypatch, body, {**opened, "prompt": "P1 newer prompt"})
    assert after["name"] == "sales (weekly)"
    assert after["prompt"] == "P1 newer prompt"


@pytest.mark.parametrize("touched", [("prompt",), ()], ids=["typed_edit", "untracked_edit"])
def test_edited_multiline_prompt_is_still_sent(monkeypatch, touched):
    body = _save_body(_unchanged_form(prompt="first line\nthird line"),
                      opened=CRLF_JOB, touched=touched)
    assert body["prompt"] == "first line\nthird line", body
    after = _apply_through_route(monkeypatch, body, {**CRLF_JOB, "prompt": "P1 newer prompt"})
    assert after["prompt"] == "first line\nthird line"


def test_crlf_prompt_edited_back_is_sent(monkeypatch):
    # The user edits the prompt and restores it: a deliberate choice, so it wins.
    body = _save_body(_unchanged_form(prompt="first line\nsecond line"),
                      opened=CRLF_JOB, touched=("prompt",))
    assert body["prompt"] == "first line\nsecond line", body


def test_untouched_crlf_prompt_in_a_real_textarea_is_not_resent():
    """Fill the edit form's real controls the way _renderCronForm does (the
    escaped prompt as textarea markup) in Chromium, then run the real
    saveCronForm: the browser, not the test, normalizes the line endings."""
    pw = pytest.importorskip("playwright.sync_api")
    ui_src = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
    esc_line = re.search(r"^const esc=.*$", ui_src, re.M)
    assert esc_line, "esc() definition not found in static/ui.js"
    sources = "\n".join(
        _optional_source(n)
        for n in (
            "_cronScheduleForEdit",
            "_modelBareNameForProvider",
            "_cronModelBareName",
            "_cronProviderForClear",
            "_cronFormControlText",
            "_cronEditChangedFields",
            "_cronFormFieldForControl",
            "_bindCronFormTouched",
        )
    )
    harness = f"""
{esc_line.group(0)}
{sources}
{_function_source('saveCronForm')}
var _cronPreFormDetail = null, _editingCronId = null, _cronModelPickerTouched = false;
var _cronFormTouched = new Set();
var _cronMode = 'edit', _currentPanel = 'tasks', _currentCronDetailKey = 'k';
var _cronIsDuplicate = false, _cronSelectedSkills = [], _cronList = [];
var $ = id => document.getElementById(id);
var t = k => k;
var __sent = null;
async function api(url, opts) {{ __sent = JSON.parse(opts.body); throw new Error('stop'); }}
window.__openAndSave = async (job, newName, newPrompt) => {{
  _cronPreFormDetail = job; _editingCronId = job.id; _cronFormTouched = new Set(); __sent = null;
  const form = document.getElementById('cronForm');
  form.innerHTML = `
    <input id="cronFormName" value="${{esc(job.name || '')}}">
    <input id="cronFormSchedule" value="${{esc(_cronScheduleForEdit(job))}}">
    <textarea id="cronFormPrompt">${{esc(job.prompt || '')}}</textarea>
    <select id="cronFormDeliver"><option value="local" selected>local</option></select>
    <select id="cronFormProfile"><option value="" selected></option></select>
    <input type="checkbox" id="cronFormToastNotifications" checked>
    <input type="checkbox" id="cronFormBadgeNotifications" checked>
    <div id="cronFormError"></div>`;
  _bindCronFormTouched(form);
  const opened = $('cronFormPrompt').value;
  const type = (id, value) => {{
    const el = $(id); el.value = value;
    el.dispatchEvent(new Event('input', {{bubbles: true}}));
  }};
  if (newName !== null) type('cronFormName', newName);
  if (newPrompt !== null) type('cronFormPrompt', newPrompt);
  await saveCronForm();
  return {{opened, sent: __sent}};
}};
"""
    with pw.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(
                headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]
            )
        except Exception as exc:  # pragma: no cover - no browser binary
            pytest.skip(f"chromium unavailable: {exc}")
        try:
            page = browser.new_page()
            page.set_content("<!doctype html><html><body><form id='cronForm'></form></body></html>")
            page.add_script_tag(content=harness)
            run = lambda job, name, prompt: page.evaluate(
                "([job, name, prompt]) => window.__openAndSave(job, name, prompt)", [job, name, prompt]
            )
            for job in (CRLF_JOB, CR_JOB, LF_JOB):
                result = run(job, "sales (weekly)", None)
                # The textarea really did normalize the stored line endings.
                assert result["opened"] == "first line\nsecond line", result
                assert result["sent"] == {"job_id": job["id"], "name": "sales (weekly)"}, (job, result)
            edited = run(CRLF_JOB, None, "first line\nthird line")
            assert edited["sent"] == {"job_id": CRLF_JOB["id"], "prompt": "first line\nthird line"}, edited
            restored = run(CRLF_JOB, None, "first line\nsecond line")
            assert restored["sent"] == {"job_id": CRLF_JOB["id"], "prompt": "first line\nsecond line"}, restored
        finally:
            browser.close()
