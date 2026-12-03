"""UI slice for the #6660 Matrix setup salvage (System pane block under Gateway Status).

Static-source checks only; the live drive and screenshots happen separately.
"""
from __future__ import annotations

import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parent.parent
INDEX_HTML = (REPO / "static" / "index.html").read_text(encoding="utf-8")
PANELS_JS = (REPO / "static" / "panels.js").read_text(encoding="utf-8")
STYLE_CSS = (REPO / "static" / "style.css").read_text(encoding="utf-8")


def _matrix_section() -> str:
    system = INDEX_HTML[INDEX_HTML.index('id="settingsPaneSystem"'):]
    section = system[system.index('id="matrixChannelSection"'):]
    return section[: section.index("<!-- MCP Servers Section -->")]


def test_ui_block_sits_under_gateway_status_and_reuses_existing_lifecycle_action():
    system = INDEX_HTML[INDEX_HTML.index('id="settingsPaneSystem"'):]
    assert 'id="gatewayStatusCard"' in system and 'id="matrixChannelSection"' in system
    assert system.index('id="gatewayStatusCard"') < system.index('id="matrixChannelSection"')
    section = _matrix_section()
    for secret_id in ("matrixAccessToken", "matrixPassword"):
        assert f'type="password" id="{secret_id}"' in section
    start = PANELS_JS.index("async function saveMatrixChannel(")
    save_fn = PANELS_JS[start: PANELS_JS.index("\n}\n", start)]
    assert "_gatewayAction(" in save_fn
    assert "/api/gateway/" not in save_fn and "/restart" not in save_fn
    assert "loadMatrixChannel()" in PANELS_JS[PANELS_JS.index("if(name==='system')"):][:200]
    render = PANELS_JS[PANELS_JS.index("function _renderMatrixChannel("):]
    render = render[: render.index("\n}\n")]
    assert "matrixAccessToken').value=''" in render and "matrixPassword').value=''" in render


def test_secret_inputs_have_their_own_form_owner_and_buttons_never_submit():
    # Unowned password inputs make Chromium build one synthetic credential form
    # from the whole document (see settingsPasswordForm); give these their own.
    section = _matrix_section()
    form_open = section.index('<form id="matrixChannelForm"')
    form = section[form_open: section.index("</form>", form_open)]
    assert 'style="display:contents"' in form and 'onsubmit="return false"' in form
    for field_id in ("matrixHomeserver", "matrixAccessToken", "matrixUserId", "matrixPassword"):
        assert f'id="{field_id}"' in form
    assert form.count('autocomplete="new-password"') == 2
    buttons = re.findall(r"<button\b[^>]*>", section)
    assert len(buttons) == 3 and all('type="button"' in b for b in buttons)


def test_every_control_has_a_visible_label_and_touch_targets_reach_44px():
    section = _matrix_section()
    form = section[section.index('<form id="matrixChannelForm"'): section.index("</form>")]
    controls = re.findall(r"<(?:input|select|textarea)\b[^>]*>", form)
    labelled = re.findall(r"<label>([^<]+)<(?:input|select|textarea)\b", form)
    assert len(controls) == 8 and len(labelled) == 8, (controls, labelled)
    assert all(text.strip() for text in labelled)
    assert 'id="matrixChannelStatus" aria-live="polite"' in section
    sync = PANELS_JS[PANELS_JS.index("function _syncMatrixAuth("):]
    sync = sync[: sync.index("\n")]
    # The secret rows hide with their label, not just the bare input.
    assert sync.count(".parentElement.style.display") == 2
    media = re.search(r"@media \(max-width:700px\),\(pointer:coarse\)\{((?:#matrixChannelSection[^{}]*\{[^{}]*\})+)\}", STYLE_CSS)
    assert media, "the Matrix form needs a mobile/touch rule"
    rule = re.search(r"([^{}]*)\{min-height:44px;\}", media.group(1))
    assert rule, "the Matrix form needs a 44px touch-target rule"
    assert "#matrixChannelSection .sm-btn" in rule.group(1)
    assert "#matrixChannelSection input" in rule.group(1)


def test_remove_confirm_names_the_matrix_keys_it_keeps():
    # Remove deletes only the form-owned keys; the confirm copy must not promise more.
    from api.matrix_channel import _KEYS

    start = PANELS_JS.index("async function removeMatrixChannel(")
    remove_fn = PANELS_JS[start: PANELS_JS.index("\n}\n", start)]
    named = set(re.findall(r"MATRIX_[A-Z_]+", remove_fn))
    assert {"MATRIX_RECOVERY_KEY", "MATRIX_ALLOW_ALL_USERS"} <= named
    assert not named & set(_KEYS)
    assert "settings and secrets" not in remove_fn


def test_a_file_the_form_cannot_edit_locks_save_and_remove():
    render = PANELS_JS[PANELS_JS.index("function _renderMatrixChannel("):]
    render = render[: render.index("\n}\n")]
    assert "const locked=d.editable===false;" in render
    assert "querySelectorAll('#matrixChannelSection .sm-btn').forEach(b=>{b.disabled=locked;})" in render
    assert "$('matrixRemoveBtn').disabled=locked||!d.configured" in render
    status_line = next(line for line in render.splitlines() if "matrixChannelStatus" in line)
    assert "can't safely edit" in status_line and "innerHTML" not in render
