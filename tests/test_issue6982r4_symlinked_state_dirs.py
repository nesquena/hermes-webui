"""Issue #6982 — a SYMLINKED state directory must keep the profile-state deny.

Greptile review of PR #9604 (P1, ``api/workspace.py``): rounds 2/3 taught the
deny to derive the boundary from the candidate's form (``<root>/<sub>``,
``webui|webui_state/<sub>``, ``profiles/<name>/<sub>``) and from the resolved
``profiles`` container.  What is still missing is the last spelling: when a
*sensitive state directory itself* is a symlink/junction (``~/.hermes/sessions``
-> ``~/session-store``), the resolved candidate is ``~/session-store``, there is
no Hermes root above it, the lexical tails no longer match and BOTH validators
fall through to the home-directory trust — the private sessions store becomes a
selectable workspace.

The boundary is behavioural and two-sided:

* every protected state subdir (``sessions``, ``memories``, ``cron``, ``logs``,
  ``checkpoints``, ``backups``, ``media_snapshots``) reached through a junction,
  at ``<root>/<sub>`` and ``<root>/webui_state/<sub>`` and through a linked
  profile home, must be refused — as the linked path, as a child of it, and as
  the resolved store path;
* an ordinary project directory that merely happens to be *named* like a state
  subdir (``~/proj/sessions``) must stay trusted, and the legitimate
  ``<root>/workspace`` / ``<root>/webui/workspace`` / linked project must stay
  trusted.  A repair that refuses the whole store, or any basename match, would
  pass the refusals and fail these controls.

Links are created with ``os.symlink`` and fall back to a directory junction
(``mklink /J``) on Windows hosts without the symlink privilege, so the suite
measures the real boundary on both platforms.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api.workspace as workspace_mod

_STATE_SUBDIRS = (
    "sessions",
    "memories",
    "cron",
    "logs",
    "checkpoints",
    "backups",
    "media_snapshots",
)


def _make_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "marker.txt").write_text("marker", encoding="utf-8")
    return path


def _link_dir(link: Path, target: Path) -> None:
    """Create ``link`` pointing at ``target`` (symlink first, junction fallback)."""
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.exists() or link.is_symlink():
        try:
            os.rmdir(str(link))
        except OSError:
            shutil.rmtree(link, ignore_errors=True)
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
        pytest.skip(
            "could not create a directory symlink or junction: "
            + (result.stderr or result.stdout or "")[:200]
        )


@pytest.fixture()
def layout(tmp_path, monkeypatch):
    root = tmp_path / "state-symlink-r4"
    home = root / "home"
    base = home / ".hermes"
    store = home / "state-store"

    base.mkdir(parents=True, exist_ok=True)
    _make_dir(base / "workspace")
    _make_dir(base / "webui" / "workspace")
    (base / "webui_state").mkdir(parents=True, exist_ok=True)
    (base / "profiles").mkdir(parents=True, exist_ok=True)

    linked: dict[str, dict[str, Path]] = {"root": {}, "webui_state": {}, "profile": {}}
    resolved: dict[str, dict[str, Path]] = {"root": {}, "webui_state": {}, "profile": {}}
    nested: dict[str, dict[str, Path]] = {"root": {}}

    for sub in _STATE_SUBDIRS:
        target = _make_dir(store / "root" / sub)
        link = base / sub
        _link_dir(link, target)
        linked["root"][sub] = link
        resolved["root"][sub] = target
        nested["root"][sub] = _make_dir(target / "nested")

        target_ws = _make_dir(store / "webui_state" / sub)
        link_ws = base / "webui_state" / sub
        _link_dir(link_ws, target_ws)
        linked["webui_state"][sub] = link_ws
        resolved["webui_state"][sub] = target_ws

    profile_home = store / "profile-home"
    _make_dir(profile_home / "workspace")
    _link_dir(base / "profiles" / "other", profile_home)
    for sub in _STATE_SUBDIRS:
        target = _make_dir(store / "profile" / sub)
        link = profile_home / sub
        _link_dir(link, target)
        linked["profile"][sub] = link
        resolved["profile"][sub] = target

    project = _make_dir(home / "proj" / "demo")
    project_state_named = _make_dir(home / "proj" / "sessions")
    external_store = _make_dir(tmp_path / "external-state" / "sessions")
    external_link = base / "webui" / "backups"
    _link_dir(external_link, external_store)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HERMES_HOME", str(base))
    monkeypatch.setenv("HERMES_WEBUI_STATE_DIR", str(base / "webui_state"))
    monkeypatch.delenv("HERMES_WEBUI_ISOLATED_PROFILE", raising=False)
    monkeypatch.setattr(workspace_mod, "_home_path", lambda: home)

    return {
        "home": home,
        "base": base,
        "store": store,
        "linked": linked,
        "resolved": resolved,
        "nested": nested,
        "profile_home": profile_home,
        "project": project,
        "project_state_named": project_state_named,
        "external_store": external_store,
        "external_link": external_link,
    }


VALIDATORS = ("resolve_trusted_workspace", "validate_workspace_to_add")


def _validator(name: str):
    return getattr(workspace_mod, name)


def _assert_refused(validator, raw: Path) -> None:
    with pytest.raises(ValueError):
        validator(str(raw))


def _assert_accepted(validator, raw: Path) -> None:
    got = validator(str(raw))
    assert Path(got).resolve() == raw.resolve()


# --- defect: the linked state dir itself, a child of it, and the resolved store
@pytest.mark.parametrize("validator_name", VALIDATORS)
@pytest.mark.parametrize("sub", _STATE_SUBDIRS)
def test_root_state_dir_symlink_is_refused(layout, validator_name, sub):
    validator = _validator(validator_name)
    _assert_refused(validator, layout["linked"]["root"][sub])
    _assert_refused(validator, layout["nested"]["root"][sub])
    _assert_refused(validator, layout["resolved"]["root"][sub])


@pytest.mark.parametrize("validator_name", VALIDATORS)
@pytest.mark.parametrize("sub", _STATE_SUBDIRS)
def test_webui_state_dir_symlink_is_refused(layout, validator_name, sub):
    validator = _validator(validator_name)
    _assert_refused(validator, layout["linked"]["webui_state"][sub])
    _assert_refused(validator, layout["resolved"]["webui_state"][sub])


@pytest.mark.parametrize("validator_name", VALIDATORS)
@pytest.mark.parametrize("sub", _STATE_SUBDIRS)
def test_profile_state_dir_symlink_is_refused(layout, validator_name, sub):
    validator = _validator(validator_name)
    _assert_refused(validator, layout["linked"]["profile"][sub])
    _assert_refused(validator, layout["resolved"]["profile"][sub])


@pytest.mark.parametrize("validator_name", VALIDATORS)
def test_state_dir_symlink_outside_home_is_refused(layout, validator_name):
    validator = _validator(validator_name)
    _assert_refused(validator, layout["external_link"])
    _assert_refused(validator, layout["external_store"])


# --- controls: the legitimate side of the same tree stays trusted
@pytest.mark.parametrize("validator_name", VALIDATORS)
def test_legitimate_hermes_workspace_stays_trusted(layout, validator_name):
    validator = _validator(validator_name)
    _assert_accepted(validator, layout["base"] / "workspace")
    _assert_accepted(validator, layout["base"] / "webui" / "workspace")


@pytest.mark.parametrize("validator_name", VALIDATORS)
def test_linked_profile_workspace_stays_trusted(layout, validator_name):
    validator = _validator(validator_name)
    _assert_accepted(validator, layout["profile_home"] / "workspace")


@pytest.mark.parametrize("validator_name", VALIDATORS)
def test_ordinary_project_and_state_named_dir_stay_trusted(layout, validator_name):
    validator = _validator(validator_name)
    _assert_accepted(validator, layout["project"])
    _assert_accepted(validator, layout["project_state_named"])
