"""Issue #6982 — a SYMLINKED ``profiles`` directory must keep the profile-state deny.

Greptile review of PR #9604 (P1, ``api/workspace.py``): round 2 replaced the
profile-root listing with a *lexical* form derived from the candidate
(``<root>/profiles/<name>/...``).  When ``<root>/profiles`` is itself a symlink
(or a Windows junction) into another directory, the candidate resolves to the
store path, so the relative parts are no longer ``profiles/<name>/...``, the
deny predicate returns ``None`` and BOTH validators fall through to the
home-directory trust — a sibling profile's ``webui_state/sessions``,
``webui/sessions``, ``memories`` and ``logs`` become selectable workspaces.

The boundary is behavioural: a sibling profile's *state* subdirectories must be
refused no matter which of the two spellings reaches them (the symlinked path or
the resolved store path), while the legitimate side of the same tree — the
sibling's ``workspace`` or an ordinary project directory — must stay trusted.
A repair that refuses the whole store would pass the refusals and fail the
controls.

The link is created with ``os.symlink`` and falls back to a directory junction
(``mklink /J``) on Windows hosts without the symlink privilege, so the suite
measures the real boundary on both platforms.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api.workspace as workspace_mod


def _make_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "marker.txt").write_text("marker", encoding="utf-8")
    return path


def _link_profiles_dir(link: Path, target: Path) -> None:
    """Create ``link`` pointing at ``target`` (symlink first, junction fallback)."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError, AttributeError):
        pass
    if os.name != "nt":
        pytest.skip("directory symlinks are unavailable on this host")
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        errors="replace",
    )
    if result.returncode != 0 or not link.exists():
        pytest.skip("could not create a directory symlink or junction: " + (result.stderr or "")[:200])


@pytest.fixture()
def layout(tmp_path, monkeypatch):
    root = tmp_path / "profile-state-symlink-r3"
    home = root / "home"
    base = home / ".hermes"
    store = home / "profile-store"

    base.mkdir(parents=True, exist_ok=True)
    (base / "webui_state" / "sessions").mkdir(parents=True, exist_ok=True)
    _make_dir(base / "webui" / "workspace")

    sibling = store / "other"
    linked_state_sessions = _make_dir(sibling / "webui_state" / "sessions")
    linked_webui_sessions = _make_dir(sibling / "webui" / "sessions")
    linked_memories = _make_dir(sibling / "memories")
    _make_dir(sibling / "logs")
    linked_workspace = _make_dir(sibling / "workspace")
    linked_project = _make_dir(sibling / "projects" / "demo")

    profiles_link = base / "profiles"
    _link_profiles_dir(profiles_link, store)

    dirs = {
        "home": home,
        "base": base,
        "store": store,
        "profiles_link": profiles_link,
        "linked_state_sessions": profiles_link / "other" / "webui_state" / "sessions",
        "linked_webui_sessions": profiles_link / "other" / "webui" / "sessions",
        "linked_memories": profiles_link / "other" / "memories",
        "linked_logs": profiles_link / "other" / "logs",
        "linked_workspace": profiles_link / "other" / "workspace",
        "linked_project": profiles_link / "other" / "projects" / "demo",
        "store_state_sessions": linked_state_sessions,
        "store_workspace": linked_workspace,
        "base_state_sessions": base / "webui_state" / "sessions",
        "base_workspace": base / "webui" / "workspace",
        "plain_project": _make_dir(home / "projects" / "demo"),
        "inside_linked_state_file": linked_state_sessions / "marker.txt",
        "inside_linked_webui_file": linked_webui_sessions / "marker.txt",
        "inside_linked_memories_file": linked_memories / "marker.txt",
        "inside_linked_project_file": linked_project / "marker.txt",
        "store_project": linked_project,
        "store_memories": linked_memories,
    }

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HERMES_HOME", str(base))
    monkeypatch.setenv("HERMES_WEBUI_STATE_DIR", str(base / "webui_state"))
    monkeypatch.delenv("HERMES_WEBUI_ISOLATED_PROFILE", raising=False)
    monkeypatch.setattr(workspace_mod, "_home_path", lambda: home)
    return dirs


VALIDATORS = (
    ("resolve_trusted_workspace", workspace_mod.resolve_trusted_workspace),
    ("validate_workspace_to_add", workspace_mod.validate_workspace_to_add),
)

REFUSED_KEYS = (
    "linked_state_sessions",
    "linked_webui_sessions",
    "linked_memories",
    "linked_logs",
    "store_state_sessions",
    "store_memories",
    "base_state_sessions",
    "inside_linked_state_file",
    "inside_linked_webui_file",
    "inside_linked_memories_file",
)

TRUSTED_KEYS = (
    "linked_workspace",
    "linked_project",
    "store_workspace",
    "store_project",
    "base_workspace",
    "plain_project",
)


@pytest.mark.parametrize("validator_name,validator", VALIDATORS, ids=[v[0] for v in VALIDATORS])
@pytest.mark.parametrize("target_key", REFUSED_KEYS)
def test_state_behind_symlinked_profiles_is_refused(layout, validator_name, validator, target_key):
    """A symlinked ``profiles`` container must not turn state subdirs into workspaces."""
    with pytest.raises(ValueError):
        validator(str(layout[target_key]))


@pytest.mark.parametrize("validator_name,validator", VALIDATORS, ids=[v[0] for v in VALIDATORS])
@pytest.mark.parametrize("target_key", TRUSTED_KEYS)
def test_legitimate_paths_behind_symlinked_profiles_stay_trusted(layout, validator_name, validator, target_key):
    """The repair must stay scoped: workspace/project paths keep working."""
    target = layout[target_key]
    resolved = validator(str(target))
    assert Path(resolved) == target.resolve()


@pytest.mark.parametrize("validator_name,validator", VALIDATORS, ids=[v[0] for v in VALIDATORS])
def test_state_behind_symlinked_profiles_stays_refused_without_listing(layout, monkeypatch, validator_name, validator):
    """Both spellings must be refused even when the container cannot be listed."""
    real_iterdir = Path.iterdir

    def fake_iterdir(self):
        if self.name == "profiles":
            raise PermissionError(13, "Permission denied", str(self))
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", fake_iterdir)
    for key in ("linked_state_sessions", "store_state_sessions", "linked_memories"):
        with pytest.raises(ValueError):
            validator(str(layout[key]))
    assert Path(validator(str(layout["linked_workspace"]))) == layout["linked_workspace"].resolve()
