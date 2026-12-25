"""#8506: hovering an expanded transparent-stream row should brighten it.

Before, hovering an expanded row dropped it to the plain hover tint, so it
got lighter than its open tint.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STYLE_CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")


def _mix_percent(selector_block: str) -> int:
    match = re.search(r"var\(--surface-subtle\) (\d+)%", selector_block)
    assert match, selector_block
    return int(match.group(1))


def _rule(selector: str) -> str:
    start = STYLE_CSS.index(selector)
    return STYLE_CSS[start:STYLE_CSS.index("}", start) + 1]


def test_hovering_an_expanded_row_brightens_it():
    expanded = _mix_percent(_rule('.transparent-event-row[data-expanded="1"]{'))
    expanded_hover = _mix_percent(_rule('.transparent-event-row[data-expanded="1"]:hover,'))
    assert expanded_hover > expanded
    # The expanded-hover rule must come after the generic hover rule to win.
    assert STYLE_CSS.index('.transparent-event-row[data-expanded="1"]:hover,') > STYLE_CSS.index(
        ".transparent-event-row:hover,\n.transparent-event-row:focus-within{"
    )


def test_transparent_completion_reconciles_existing_row_in_place():
    append_start = UI_JS.index("function appendLiveToolCard(")
    transparent_start = UI_JS.index("if(isTransparentStream())", append_start)
    nontransparent_start = UI_JS.index("if(anchor)", transparent_start)
    transparent_branch = UI_JS[transparent_start:nontransparent_start]
    assert "_refreshTransparentLiveRow(existing,replacement,{preserveEventAt:replacementTs});" in transparent_branch
    assert "existing.replaceWith(replacement)" not in transparent_branch


def test_transparent_status_slot_reserves_completion_width():
    block = _rule(".transparent-event-status{")
    assert "min-width:44px;" in block
    assert "text-align:center;" in block


def test_transparent_row_refresh_tracks_and_restores_control_focus():
    assert "focusKey='detail:'" in UI_JS
    assert "focusKey='copy'" in UI_JS
    assert "focusKey='more'" in UI_JS
    assert "focusKey='header'" in UI_JS
    assert "function _restoreTransparentLiveRowFocus(" in UI_JS
    assert "_restoreTransparentLiveRowFocus(existing,preservedState.focusKey)" in UI_JS


def test_completed_card_keeps_the_running_indicator_slot():
    dot = _rule("\n.tool-card-running-dot{")
    slot = _rule(".transparent-event-row .tool-card:not(.tool-card-running) > .tool-card-header::before{")
    width = re.search(r"width:(\d+px)", dot).group(1)
    assert f"flex:0 0 {width};" in slot
