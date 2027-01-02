"""Issue #6982 — the profile-state deny must fail CLOSED when it cannot enumerate.

Greptile review of PR #9604 (P1, ``api/workspace.py``): the deny predicate built
its root list by listing ``<hermes root>/profiles`` and swallowed the listing
error, so a ``profiles`` directory that permits traversal to known children but
not listing (mode ``0711``) dropped every sibling profile root from the deny set.
Both validators then accepted a reachable sibling's ``webui_state/sessions`` as a
trusted home-directory workspace — the exact boundary the first round added.

The contract pinned here is behavioural, not implementation-shaped: with the
``profiles`` listing unavailable, sibling *state* subdirectories must still be
refused, and the legitimate side (own/base ``workspace`` and an ordinary project
directory) must keep working.  A repair that simply refused everything would
pass the refusal assertions and fail the controls.

The listing failure is injected at ``Path.iterdir`` for directories named
``profiles`` rather than through ``chmod``, because ``0711`` does not deny
``readdir`` on Windows and this suite runs on both platforms.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api.workspace as workspace_mod


def _make_layout(root: Path) -> dict[str, Path]:
    """Build a home/.hermes tree with a named profile active (same shape as round 1)."""
    home = root / "home"
    base = home / ".hermes"
    work = base / "profiles" / "work"
    sibling = base / "profiles" / "other"
    layout = {
        "home": home,
        "base": base,
        "work": work,
        "sibling": sibling,
        "base_state_sessions": base / "webui_state" / "sessions",
        "base_webui_sessions": base / "webui" / "sessions",
        "base_state_memories": base / "webui_state" / "memories",
        "sibling_state_sessions": sibling / "webui_state" / "sessions",
        "own_state_sessions": work / "webui_state" / "sessions",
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

VALIDATORS = (
    ("resolve_trusted_workspace", workspace_mod.resolve_trusted_workspace),
    ("validate_workspace_to_add", workspace_mod.validate_workspace_to_add),
)


@pytest.fixture()
def layout(tmp_path, monkeypatch):
    root = tmp_path / "profile-state-boundary-r2"
    dirs = _make_layout(root)
    monkeypatch.setenv("HOME", str(dirs["home"]))
    monkeypatch.setenv("USERPROFILE", str(dirs["home"]))
    monkeypatch.setenv("HERMES_HOME", str(dirs["work"]))
    monkeypatch.setenv("HERMES_WEBUI_STATE_DIR", str(dirs["base"] / "webui_state"))
    monkeypatch.delenv("HERMES_WEBUI_ISOLATED_PROFILE", raising=False)
    monkeypatch.setattr(workspace_mod, "_home_path", lambda: dirs["home"])
    return dirs


@pytest.fixture()
def unlistable_profiles(monkeypatch):
    """Make ``<root>/profiles`` reachable by path but not listable."""
    real_iterdir = Path.iterdir

    def fake_iterdir(self):
        if self.name == "profiles":
            raise PermissionError(13, "Permission denied", str(self))
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", fake_iterdir)


@pytest.mark.parametrize("validator_name,validator", VALIDATORS, ids=[v[0] for v in VALIDATORS])
@pytest.mark.parametrize(
    "target_key",
    ["sibling_state_sessions", "base_state_sessions", "base_webui_sessions", "own_state_sessions"],
)
def test_state_subdirs_stay_refused_without_profile_listing(
    layout, unlistable_profiles, validator_name, validator, target_key
):
    """Sibling/own/base state must be refused even when ``profiles`` cannot be listed."""
    with pytest.raises(ValueError):
        validator(str(layout[target_key]))


@pytest.mark.parametrize("validator_name,validator", VALIDATORS, ids=[v[0] for v in VALIDATORS])
@pytest.mark.parametrize("target_key", ["own_workspace", "base_workspace", "plain_project"])
def test_legitimate_workspaces_stay_trusted_without_profile_listing(
    layout, unlistable_profiles, validator_name, validator, target_key
):
    """Fail-closed must not degrade into refuse-everything."""
    target = layout[target_key]
    resolved = validator(str(target))
    assert Path(resolved) == target.resolve()


@pytest.mark.parametrize("validator_name,validator", VALIDATORS, ids=[v[0] for v in VALIDATORS])
def test_file_inside_sibling_state_is_refused_without_profile_listing(
    layout, unlistable_profiles, validator_name, validator
):
    """Containment, not equality: a file inside the state dir is refused too."""
    target = layout["sibling_state_sessions"] / "marker.txt"
    with pytest.raises(ValueError):
        validator(str(target))


@pytest.mark.parametrize("validator_name,validator", VALIDATORS, ids=[v[0] for v in VALIDATORS])
def test_state_refusal_survives_profiles_listing_error_type_variants(
    layout, monkeypatch, validator_name, validator
):
    """An ``OSError`` other than ``PermissionError`` is the same unknown state."""
    real_iterdir = Path.iterdir

    def fake_iterdir(self):
        if self.name == "profiles":
            raise OSError(5, "I/O error", str(self))
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", fake_iterdir)
    with pytest.raises(ValueError):
        validator(str(layout["sibling_state_sessions"]))
