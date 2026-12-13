"""POSIX unclosed-brace expansion matches the running stdlib (#9321, #9544).

``posixpath.expandvars`` behavior for an unmatched ``${`` changed in CPython
3.11 when ``posixpath._varpattern`` made the closing brace optional: on Python
3.11+ an unclosed ``${`` leaves the rest of the string literal, whereas older
interpreters treated only the opener as literal and still expanded a later
``$name``. Because the Agent calls ``os.path.expandvars`` on the same running
interpreter, ``expand_path_vars`` derives its pattern from the running stdlib so
WebUI and Agent stay in sync across Python versions.

These tests pin that contract on the helper and end-to-end through the resolver,
with ordinary bound-reference, unknown-name, and closed-brace forms kept as
controls.
"""

import posixpath
import types
from types import MappingProxyType

import pytest
import yaml

BINDING = {"ROOT": "external", "NAME": "value"}


@pytest.fixture
def profile(tmp_path, monkeypatch):
    """A named profile home with the WebUI globals pointed at tmp_path."""
    import api.paths as paths
    import api.profiles as profiles

    root = tmp_path / ".hermes"
    work = root / "profiles" / "work"
    shell_home = tmp_path / "user"
    for path in (root / "skills", work / "skills", shell_home):
        path.mkdir(parents=True)
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root)
    monkeypatch.setattr(paths, "HOME", shell_home)
    monkeypatch.setattr(paths, "STARTUP_ENV", MappingProxyType({}))
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(root))
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME_DOTENV", {})
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME_LAUNCHER_DOTENV", {})
    monkeypatch.setattr(profiles, "_NAMED_LAUNCH_HOME_AGENT_READINGS", {})
    monkeypatch.setenv("HERMES_HOME", str(root))
    return types.SimpleNamespace(root=root, work=work, shell_home=shell_home, tmp=tmp_path)


def _dir(path):
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def _config(home, external_dirs):
    (home / "config.yaml").write_text(yaml.safe_dump({"skills": {"external_dirs": external_dirs}}))


def _resolve(home, **kwargs):
    from api.skill_runtime import profile_external_skill_dirs

    return profile_external_skill_dirs(home, **kwargs)


def test_unmatched_opener_matches_running_posix_stdlib(monkeypatch):
    """Unclosed ``${`` forms match ``posixpath.expandvars`` on this interpreter."""
    from api.skill_runtime import expand_path_vars

    for name, value in BINDING.items():
        monkeypatch.setenv(name, value)

    for form in ("${archive/$ROOT", "${a $ROOT/$NAME"):
        assert expand_path_vars(form, BINDING, windows=False) == posixpath.expandvars(form)


def test_unmatched_opener_entry_matches_running_posix_stdlib(profile, monkeypatch):
    """The directory ``posixpath.expandvars`` resolves is the root discovered."""
    monkeypatch.setenv("ROOT", "external")
    expected_rel = posixpath.expandvars("${archive/$ROOT")
    expected_dir = _dir(profile.work / expected_rel)
    (profile.work / ".env").write_text("ROOT=external\n")
    _config(profile.work, ["${archive/$ROOT"])

    assert _resolve(profile.work, windows=False) == [expected_dir]


def test_ordinary_reference_forms_are_unchanged(profile):
    """Controls: bound reference, braced reference and unknown names keep their result."""
    from api.skill_runtime import expand_path_vars

    assert expand_path_vars("$ROOT/sub", BINDING, windows=False) == "external/sub"
    assert expand_path_vars("${ROOT}/sub", BINDING, windows=False) == "external/sub"
    assert expand_path_vars("${NOPE}/$NAME", BINDING, windows=False) == "${NOPE}/value"
    # A closed brace that names no binding stays literal: only the *unclosed* opener
    # is plain text, and its closing counterpart is not a reference at all.
    assert expand_path_vars("${archive/$ROOT}", BINDING, windows=False) == "${archive/$ROOT}"

    target = _dir(profile.tmp / "bound-root")
    (profile.work / ".env").write_text(f"ROOT={target}\n")
    _config(profile.work, ["${ROOT}", "${NOPE}", "${archive/$ROOT}"])
    assert _resolve(profile.work, windows=False) == [target]
