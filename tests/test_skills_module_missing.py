"""GET /api/skills degrades gracefully when the Agent's skills modules are absent.

When the WebUI cannot import the Hermes Agent (agent source volume missing in a
split-container deployment, or an agent-free install), ``_skills_list_from_dir``
fails on ``from agent.skill_utils import ...``. Before the fix that
``ModuleNotFoundError`` became a 500 and the Skills panel showed
"Error: Internal server error". Mirrors the cron guard from #4768: an empty list
plus a ``skills_unavailable`` flag, only for a genuinely absent module.
"""
import json
import pathlib
from unittest.mock import MagicMock
from urllib.parse import urlparse

import pytest

import api.routes as routes


def _get_skills(monkeypatch, exc):
    def _raise(*_a, **_k):
        raise exc

    monkeypatch.setattr(routes, "_skills_list_from_dir", _raise)
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")
    handler = MagicMock()
    handler.headers = {}
    routes.handle_get(handler, urlparse("/api/skills"))
    return json.loads(handler.wfile.write.call_args[0][0])


@pytest.mark.parametrize("missing", ["agent", "agent.skill_utils", "tools", "tools.skills_tool"])
def test_absent_agent_skills_module_returns_empty_unavailable_list(monkeypatch, missing):
    payload = _get_skills(monkeypatch, ModuleNotFoundError(f"No module named '{missing}'", name=missing))
    assert payload == {"skills": [], "skills_unavailable": True, "profile": "default"}


def test_internal_dependency_import_error_still_surfaces(monkeypatch):
    with pytest.raises(ModuleNotFoundError):
        _get_skills(monkeypatch, ModuleNotFoundError("No module named 'yaml'", name="yaml"))


def test_skills_panel_renders_unavailable_state_instead_of_no_match():
    panels = (pathlib.Path(__file__).resolve().parent.parent / "static" / "panels.js").read_text(encoding="utf-8")
    start = panels.index("async function loadSkills()")
    body = panels[start:panels.index("\n}\n", start)]
    assert "data.skills_unavailable" in body
    assert "t('skills_unavailable')" in body
    i18n = (pathlib.Path(__file__).resolve().parent.parent / "static" / "i18n.js").read_text(encoding="utf-8")
    assert "skills_unavailable:" in i18n
