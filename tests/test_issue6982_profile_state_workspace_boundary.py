"""Issue #6982 finding 1 — the profile-state deny must also hold on the
workspace route.

The September review reproduced, with a named profile active, that
``resolve_trusted_workspace`` and ``validate_workspace_to_add`` still accepted
the base and sibling ``webui``/``webui_state`` sensitive subdirectories as
trusted home-directory workspaces.  ``_media_deny_reason`` in ``api/routes.py``
already refuses those paths, so the same files were reachable through the
workspace route — "the media route is fixed and the workspace route is not".

These cases pin the boundary on BOTH validators and, with equal weight, the
legitimate side of it: each profile's own ``webui/workspace`` (and a base
``webui/workspace``) must keep working, and an ordinary project directory under
home must stay trusted.  Refusing everything would also pass a one-sided
assertion set, so the controls are what make these cases load-bearing.

Only the deny *decision* is exercised here (findings 2 and 3 of that review —
the Windows ``dir_fd`` outage and the execute-only ``O_PATH`` regression — are
already answered in master by the pathname fallback in
``api.workspace.open_anchored_fd``; this port does not change the open mode).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api.workspace as workspace_mod


def _make_layout(root: Path) -> dict[str, Path]:
    """Build a home/.hermes tree with a named profile active."""
    home = root / "home"
    base = home / ".hermes"
    work = base / "profiles" / "work"
    sibling = base / "profiles" / "other"
    layout = {
        "home": home,
        "base": base,
        "work": work,
        "sibling": sibling,
        # sensitive state subdirs (must be refused)
        "base_state_sessions": base / "webui_state" / "sessions",
        "base_webui_sessions": base / "webui" / "sessions",
        "base_state_memories": base / "webui_state" / "memories",
        "sibling_state_sessions": sibling / "webui_state" / "sessions",
        "own_state_sessions": work / "webui_state" / "sessions",
        # legitimate workspaces (must stay accepted)
        "own_workspace": work / "webui_state" / "workspace",
        "base_workspace": base / "webui" / "workspace",
        "plain_project": home / "projects" / "demo",
    }
    for key, path in layout.items():
        if key in ("home", "base", "work", "sibling"):
            path.mkdir(parents=True, exist_ok=True)
            continue
        path.mkdir(parents=True, exist_ok=True)
        (path / "marker.txt").write_text("marker", encoding="utf-8")
    return layout


@pytest.fixture()
def layout(tmp_path, monkeypatch):
    """Named profile active in the ambient (multi-profile) resolution mode."""
    root = tmp_path / "profile-state-boundary"
    dirs = _make_layout(root)
    monkeypatch.setenv("HOME", str(dirs["home"]))
    monkeypatch.setenv("USERPROFILE", str(dirs["home"]))
    monkeypatch.setenv("HERMES_HOME", str(dirs["work"]))
    monkeypatch.setenv("HERMES_WEBUI_STATE_DIR", str(dirs["base"] / "webui_state"))
    monkeypatch.delenv("HERMES_WEBUI_ISOLATED_PROFILE", raising=False)
    monkeypatch.setattr(workspace_mod, "_home_path", lambda: dirs["home"])
    return dirs


@pytest.fixture()
def layout_isolated(layout, monkeypatch):
    """Same tree, but the process runs in isolated-profile mode."""
    monkeypatch.setenv("HERMES_WEBUI_ISOLATED_PROFILE", "1")
    return layout


VALIDATORS = (
    ("resolve_trusted_workspace", workspace_mod.resolve_trusted_workspace),
    ("validate_workspace_to_add", workspace_mod.validate_workspace_to_add),
)

SENSITIVE = (
    "base_state_sessions",
    "base_webui_sessions",
    "base_state_memories",
    "sibling_state_sessions",
    "own_state_sessions",
)

LEGITIMATE = ("own_workspace", "base_workspace", "plain_project")


@pytest.mark.parametrize("validator_name,validator", VALIDATORS, ids=[v[0] for v in VALIDATORS])
@pytest.mark.parametrize("target_key", SENSITIVE)
def test_profile_state_subdirs_are_refused_as_workspaces(layout, validator_name, validator, target_key):
    """A named profile must not adopt any profile's WebUI state subdir."""
    target = layout[target_key]
    with pytest.raises(ValueError):
        validator(str(target))


@pytest.mark.parametrize("validator_name,validator", VALIDATORS, ids=[v[0] for v in VALIDATORS])
@pytest.mark.parametrize("target_key", SENSITIVE)
def test_profile_state_subdirs_are_refused_in_isolated_mode(layout_isolated, validator_name, validator, target_key):
    """Isolated-profile mode must not widen the boundary either."""
    target = layout_isolated[target_key]
    with pytest.raises(ValueError):
        validator(str(target))


@pytest.mark.parametrize("validator_name,validator", VALIDATORS, ids=[v[0] for v in VALIDATORS])
@pytest.mark.parametrize("target_key", LEGITIMATE)
def test_legitimate_workspaces_stay_trusted(layout, validator_name, validator, target_key):
    """Own/base workspace and an ordinary project dir keep working."""
    target = layout[target_key]
    resolved = validator(str(target))
    assert Path(resolved) == target.resolve()


def test_symlinked_state_subdir_is_refused(layout, tmp_path):
    """A symlink pointing into a profile state dir is refused on both routes."""
    link = tmp_path / "profile-state-boundary" / "home" / "projects" / "state_link"
    try:
        os.symlink(layout["base_state_sessions"], link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:  # Windows without symlink privilege
        pytest.skip(f"symlinks unavailable here: {exc}")
    for _name, validator in VALIDATORS:
        with pytest.raises(ValueError):
            validator(str(link))
