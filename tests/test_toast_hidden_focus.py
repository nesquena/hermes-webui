"""A hidden toast must leave the tab order, not just turn transparent.

``showToast()`` hides ``#toast`` by removing ``show``; the error variant keeps
its Copy/Dismiss buttons in the DOM. ``opacity:0`` alone leaves those buttons
focusable, so the hidden state also needs ``visibility:hidden``, transitioned
so the fade-out still plays. Behavior is proven in Chromium by
``tests/browser_toast_hidden_focus.py`` (run by the browser-smoke workflow).
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STYLE_CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
WORKFLOW = ROOT / ".github" / "workflows" / "browser-smoke.yml"


def _rule(selector, marker):
    pattern = r"(?m)^\s*" + re.escape(selector) + r"\{([^}]*)\}"
    bodies = [m.group(1) for m in re.finditer(pattern, STYLE_CSS) if marker in m.group(1)]
    assert bodies, f"base {selector} rule missing from static/style.css"
    return bodies[0]


def test_hidden_toast_is_visibility_hidden_with_a_fade():
    base = _rule(".toast", "position:fixed")
    assert "opacity:0;visibility:hidden;" in base
    transition = re.search(r"transition:([^;]*);", base).group(1)
    assert "opacity .2s" in transition and "visibility .2s" in transition


def test_shown_toast_is_visible():
    assert "visibility:visible;" in _rule(".toast.show", "opacity:1")


def test_browser_gate_runs_in_ci():
    assert "python tests/browser_toast_hidden_focus.py" in WORKFLOW.read_text(encoding="utf-8")
