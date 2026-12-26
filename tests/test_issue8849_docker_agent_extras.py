"""#8849: the Docker WebUI venv must install the Agent extras the operator selects.

``docker_init.bash`` installs the staged Agent with only its curated ``[all]``
extra, and the Agent keeps provider extras such as ``firecrawl``, ``exa`` and
``parallel-web`` outside that set: they are opt-in. The Agent's lazy install
refuses to run from an interpreter outside its selected dependency
environment, so a two-container WebUI can never use them after a container
recreation.

``HERMES_WEBUI_AGENT_EXTRAS=firecrawl,exa`` names the selection. It is
validated against the staged Agent's own ``[project.optional-dependencies]``
(never an arbitrary pip package), an unset value keeps the historical
``[all]``-only install byte for byte, and
``ensure_agent_extras_docker_dependencies`` runs outside the
``.deps_installed`` fast-restart guard so a cached venv picks up a selection
that changed and a venv rebuild rolls back instead of committing an
incomplete one.

The bash tests run the real functions from ``docker_init.bash`` with a fake
``uv`` on ``PATH`` that records its arguments and reports which distributions
it considers installed.
"""

from __future__ import annotations

import importlib.util
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
INIT_SH = (REPO / "docker_init.bash").read_text(encoding="utf-8")
HELPER = REPO / "scripts" / "docker_venv_python.py"

_spec = importlib.util.spec_from_file_location("docker_venv_python_8849", HELPER)
assert _spec is not None and _spec.loader is not None
dvp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dvp)

# The shape of the staged Agent: provider extras are declared, but outside [all].
AGENT_PYPROJECT = """
[project]
name = "hermes-agent"
requires-python = ">=3.11,<3.15"
dependencies = ["pillow==13.0.0; python_version >= '3.14'", "browser-harness==0.1.13"]

[project.optional-dependencies]
exa = ["exa-py==2.26.0"]
firecrawl = ["firecrawl-py==4.53.2"]
parallel-web = ["parallel-web==0.6.0"]
ddgs = ["ddgs==9.16.0"]
neutts = ["neutts[all]==1.4.1; python_version < '3.14'"]

[tool.uv]
override-dependencies = ["pillow==13.0.0"]
"""

# Same declarations, no [tool.uv] table: the overrides extraction falls back
# to the plain install, which must still carry the selected extras.
AGENT_PYPROJECT_NO_OVERRIDES = """
[project]
name = "hermes-agent"
requires-python = ">=3.11,<3.15"

[project.optional-dependencies]
exa = ["exa-py==2.26.0"]
firecrawl = ["firecrawl-py==4.53.2"]
"""

DECLARED = ["exa", "firecrawl", "parallel-web", "ddgs", "neutts"]


# ── the selection parser (#8849) ─────────────────────────────────────────────

def test_declared_extras_are_read_in_order():
    assert dvp.agent_extra_keys(AGENT_PYPROJECT) == DECLARED


@pytest.mark.parametrize(
    "text",
    [
        "",
        '[project]\nname = "hermes-agent"\n',
        '[project.optional-dependencies]\nfirecrawl = "not a list"\n',
        "this is [not toml",
    ],
)
def test_anything_but_a_table_of_extras_declares_none(text):
    assert dvp.agent_extra_keys(text) == []


def test_an_unset_or_blank_selection_is_empty():
    assert dvp.agent_extra_selection(AGENT_PYPROJECT, "") == []
    assert dvp.agent_extra_selection(AGENT_PYPROJECT, "   ") == []


def test_a_selection_is_normalised_and_deduplicated():
    assert dvp.agent_extra_selection(AGENT_PYPROJECT, " firecrawl , exa ,firecrawl ") == ["firecrawl", "exa"]


def test_a_declared_extra_is_accepted():
    assert dvp.agent_extra_selection(AGENT_PYPROJECT, "parallel-web") == ["parallel-web"]


@pytest.mark.parametrize(
    "raw",
    [
        "firecrawl,,exa",           # empty entry: a comma injection, not two names
        " , firecrawl",              # leading empty entry
        "firecrawl; rm -rf /",       # shell metacharacters never reach uv
        "firecrawl[all]",            # an extra syntax, not an extra name
        "firecrawl==4.53.2",         # a requirement, not an extra name
        "-r /etc/passwd",            # a requirements-file directive
        "--index-url http://x",      # option injection
        "firecrawl\n exa",           # a newline must not smuggle a second entry
        "Firecrawl",                 # the Agent declares lowercase extras
        "evil pkg",                  # whitespace
        "../../etc/passwd",
        "firecrawl.",
        ".firecrawl",
        "firecrawl..exa",
        "",                          # handled separately, but must stay empty
    ],
    ids=[
        "empty-entry", "leading-empty", "shell-metachar", "extra-syntax",
        "requirement", "requirements-directive", "option-injection", "newline",
        "uppercase", "whitespace", "traversal", "trailing-separator",
        "leading-separator", "double-separator", "empty",
    ],
)
def test_anything_but_a_declared_extra_name_is_rejected(raw):
    if raw == "":
        assert dvp.agent_extra_selection(AGENT_PYPROJECT, raw) == []
        return
    with pytest.raises(ValueError):
        dvp.agent_extra_selection(AGENT_PYPROJECT, raw)


def test_an_undeclared_package_is_rejected_and_the_declared_ones_are_listed():
    # "requests" is a real pip package; it must never be installable this way.
    with pytest.raises(ValueError) as excinfo:
        dvp.agent_extra_selection(AGENT_PYPROJECT, "requests")
    message = str(excinfo.value)
    assert "'requests'" in message
    assert "firecrawl" in message and "parallel-web" in message


def test_an_agent_with_no_declared_extras_rejects_every_name():
    with pytest.raises(ValueError):
        dvp.agent_extra_selection('[project]\nname = "hermes-agent"\n', "firecrawl")


# ── the identity a successful selected-extras install records ────────────────

def test_each_selected_extra_identity_is_stable_and_covers_the_pyproject():
    text = AGENT_PYPROJECT.encode("utf-8")
    assert dvp.agent_extras_identity(text, ["firecrawl", "exa"]) == \
        dvp.agent_extras_identity(text, ["exa", "firecrawl"]), \
        "reordering the selection is not a different install"
    changed = text.replace(b"firecrawl-py==4.53.2", b"firecrawl-py==4.54.0")
    assert dvp.agent_extras_identity(changed, ["firecrawl"]) != \
        dvp.agent_extras_identity(text, ["firecrawl"]), \
        "a changed staged pyproject must produce a different identity"


def test_the_identity_names_distributions_of_nested_requirements_too():
    """`hermes-agent[termux]` names the root package; only the recorded
    identity (selection + pyproject bytes) can prove the nested extras
    resolved — a bare `uv pip show hermes-agent` cannot (#8849 review)."""
    text = """
[project]
name = "hermes-agent"
dependencies = ["pillow==13.0.0"]

[project.optional-dependencies]
termux-all = ["hermes-agent[termux]", "hermes-agent[google]"]
cron = ["apscheduler==3.11.0"]
"""
    ident = dvp.agent_extras_identity(text.encode("utf-8"), ["termux-all"])
    assert "termux-all" in ident
    assert len(ident.rsplit("|", 1)[1]) == 64, "the identity carries the pyproject sha256"


def test_an_identity_without_a_selection_is_empty():
    data = b"[project]\nname = \"x\"\n"
    assert dvp.agent_extras_identity(data, []) == "|" + hashlib.sha256(data).hexdigest()


# ── the CLI modes docker_init.bash calls ─────────────────────────────────────

def _cli(*args):
    return subprocess.run([sys.executable, str(HELPER), *args], capture_output=True, text=True, timeout=60)


def test_cli_prints_the_normalised_selection(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(AGENT_PYPROJECT, encoding="utf-8")
    r = _cli("--agent-extras", str(pyproject), " firecrawl , exa ")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "firecrawl,exa"


def test_cli_prints_nothing_for_an_unset_selection(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(AGENT_PYPROJECT, encoding="utf-8")
    r = _cli("--agent-extras", str(pyproject), "  ")
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""


def test_cli_rejects_an_unknown_extra_and_exits_non_zero(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(AGENT_PYPROJECT, encoding="utf-8")
    r = _cli("--agent-extras", str(pyproject), "requests")
    assert r.returncode == 1
    assert "requests" in r.stderr
    assert "firecrawl" in r.stderr


def test_cli_fails_when_the_pyproject_cannot_be_read(tmp_path):
    r = _cli("--agent-extras", str(tmp_path / "missing.toml"), "firecrawl")
    assert r.returncode == 1
    assert "could not read" in r.stderr


def test_cli_usage_error_agent_extras():
    assert _cli("--agent-extras", "only-one-arg").returncode == 2


def test_cli_prints_the_extras_identity(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(AGENT_PYPROJECT, encoding="utf-8")
    r = _cli("--extras-identity", str(pyproject), " firecrawl , exa ")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().startswith("exa,firecrawl|"), \
        "the identity leads with the normalised selection and carries the pyproject sha256"


def test_cli_extras_identity_rejects_an_unknown_extra(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(AGENT_PYPROJECT, encoding="utf-8")
    r = _cli("--extras-identity", str(pyproject), "requests")
    assert r.returncode == 1
    assert "requests" in r.stderr


def test_cli_usage_error_extras_identity():
    assert _cli("--extras-identity", "only-one-arg").returncode == 2


# ── install_staged_agent, the real bash function ─────────────────────────────

FAKE_UV = """#!/bin/bash
# fake uv: creates a venv for `uv venv`, records `pip show` / `pip install`, and
# reports installed dists via FAKE_UV_INSTALLED (a comma-separated list)
# instead of touching a real venv.
if [ "$1" = venv ]; then
  mkdir -p "$2/bin"
  printf 'home = /usr/local/bin\\nversion_info = %s.final.0\\n' "${FAKE_UV_VERSION:-3.14.2}" > "$2/pyvenv.cfg"
  echo new > "$2/marker"
  : > "$2/bin/python3"
  exit "${FAKE_UV_VENV_RC:-0}"
fi
[ "$1" = pip ] || exit 64
if [ "$2" = show ]; then
  printf 'SHOW:%s\\n' "$3" >> "$FAKE_UV_LOG"
  case ",${FAKE_UV_INSTALLED:-}," in
    *",$3,"*) exit 0 ;;
  esac
  exit 1
fi
[ "$2" = install ] || exit 64
printf 'ARGS:%s\\n' "$*" >> "$FAKE_UV_LOG"
prev=""
for a in "$@"; do
  if [ "$prev" = "--overrides" ]; then
    printf 'OVERRIDES_FILE:%s\\n' "$a" >> "$FAKE_UV_LOG"
    sed 's/^/OVERRIDE:/' "$a" >> "$FAKE_UV_LOG"
  fi
  prev="$a"
done
exit "${FAKE_UV_RC:-0}"
"""

pytestmark_bash = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("python3") is None,
    reason="bash and python3 are needed to run docker_init.bash code",
)


def _bash_function(src: str, name: str) -> str:
    start = src.index(f"{name}() {{")
    end = src.index("\n}\n", start) + len("\n}\n")
    return src[start:end]


def _stage(tmp_path: Path) -> str:
    return f"{tmp_path}/app/hermes-agent-src"


def _identity_file(tmp_path: Path) -> Path:
    return tmp_path / "app" / "venv" / ".agent-extras-installed"


def _last_rc(output: str, default: int) -> int:
    """The `rc=` line the harness echoes last; stderr may follow it in `output`."""
    for line in reversed(output.splitlines()):
        if line.startswith("rc="):
            return int(line.split("=", 1)[1])
    return default


def _calls(log: str) -> list[str]:
    return [line[len("ARGS:"):] for line in log.splitlines() if line.startswith("ARGS:")]


def _shows(log: str) -> list[str]:
    return [line[len("SHOW:"):] for line in log.splitlines() if line.startswith("SHOW:")]


def _expected_identity(pyproject: str, *extras: str) -> str:
    """The identity `--extras-identity` would print for a successful install."""
    import subprocess as _sp
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False, encoding="utf-8") as f:
        f.write(pyproject)
        path = f.name
    try:
        r = _sp.run([sys.executable, str(HELPER), "--extras-identity", path, ",".join(extras)],
                    capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()
    finally:
        import os as _os
        _os.unlink(path)


def _run_bash(tmp_path: Path, functions: list[str], call: str, *, extras: str | None,
              installed: str = "", uv_rc: int = 0, helper: Path = HELPER,
              pyproject: str | None = AGENT_PYPROJECT, tmpdir: Path | None = None,
              app_writable: bool = True,
              recorded_identity: str | None = None) -> tuple[int, str, str]:
    """Run real docker_init.bash functions under a recording fake `uv`."""
    app = tmp_path / "app"
    stage = app / "hermes-agent-src"
    venv = app / "venv"
    stage.mkdir(parents=True, exist_ok=True)
    (venv / "bin").mkdir(parents=True, exist_ok=True)
    if pyproject is not None:
        (stage / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    (bindir / "uv").write_text(FAKE_UV, encoding="utf-8")
    (bindir / "uv").chmod(0o755)
    # The image's python3 is 3.12+ and has tomllib; a host python3.9 would make
    # the validator fail closed and the harness would test the wrong thing.
    (bindir / "python3").write_text(f'#!/bin/bash\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    (bindir / "python3").chmod(0o755)
    if recorded_identity is not None:
        (venv / ".agent-extras-installed").write_text(recorded_identity + "\n", encoding="utf-8")
    log = tmp_path / "uv.log"
    work_tmp = tmpdir if tmpdir is not None else tmp_path / "tmp"
    if tmpdir is None:
        work_tmp.mkdir()
    script = "\n".join([
        f'_venv_helper="{helper}"',
        f'_agent_stage="{stage}"',
        "export VIRTUAL_ENV=\"{venv}\"".format(venv=venv),
        "mkdir -p \"$VIRTUAL_ENV/bin\"",
        'error_exit() { echo "!! ERROR: $*"; exit 1; }',
        *[_bash_function(INIT_SH, name) for name in functions],
        # The install/stamp pair is exercised together; on a head without the
        # stamp function the probe still runs (the old selector-only logic) so
        # the behaviour assertions differ across heads, which is what RED/GREEN means.
        *([_bash_function(INIT_SH, "write_agent_extras_stamp")]
          if "write_agent_extras_stamp() {" in INIT_SH and "write_agent_extras_stamp" not in functions
          else []),
        call,
    ])
    env = {
        "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAKE_UV_LOG": str(log),
        "FAKE_UV_RC": str(uv_rc),
        "FAKE_UV_INSTALLED": installed,
        "TMPDIR": str(work_tmp),
        "HOME": str(tmp_path),
    }
    if extras is not None:
        env["HERMES_WEBUI_AGENT_EXTRAS"] = extras
    if not app_writable:
        app.chmod(0o555)
    try:
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60, env=env, check=False)
    finally:
        app.chmod(0o755)
    return out.returncode, out.stdout + out.stderr, log.read_text(encoding="utf-8") if log.exists() else ""


def _install(tmp_path: Path, pyproject: str | None, *, extras: str | None = None, uv_rc: int = 0,
             helper: Path = HELPER, tmpdir: Path | None = None,
             app_writable: bool = True) -> tuple[int, str, str]:
    rc, output, log = _run_bash(
        tmp_path,
        ["agent_extras_selection", "write_agent_extras_stamp", "install_staged_agent"],
        f'rc=0; install_staged_agent "{_stage(tmp_path)}" || rc=$?; echo "rc=$rc"',
        extras=extras, uv_rc=uv_rc, helper=helper, pyproject=pyproject, tmpdir=tmpdir,
        app_writable=app_writable,
    )
    assert rc == 0, output
    result_rc = _last_rc(output, default=0)
    return result_rc, output, log


PLAIN = "pip install -e {stage}[all] --trusted-host pypi.org --trusted-host files.pythonhosted.org"
PLAIN_WITH = "pip install -e {stage}[all,{extras}] --trusted-host pypi.org --trusted-host files.pythonhosted.org"
WITH_OVERRIDES = "pip install -e {stage}[all,{extras}] --overrides "


@pytestmark_bash
def test_unset_extras_keep_the_historical_overrides_install_verbatim(tmp_path):
    # The [tool.uv] shape: extras must not disturb the overrides install.
    rc, output, log = _install(tmp_path, AGENT_PYPROJECT)
    assert rc == 0
    calls = _calls(log)
    assert len(calls) == 1
    assert calls[0].startswith(f"pip install -e {_stage(tmp_path)}[all] --overrides ")
    assert "HERMES_WEBUI_AGENT_EXTRAS" not in output


@pytestmark_bash
def test_unset_extras_keep_the_historical_plain_install_verbatim(tmp_path):
    rc, output, log = _install(tmp_path, AGENT_PYPROJECT_NO_OVERRIDES)
    assert rc == 0
    assert _calls(log) == [PLAIN.format(stage=_stage(tmp_path))]
    assert "HERMES_WEBUI_AGENT_EXTRAS" not in output


@pytestmark_bash
def test_a_selected_extra_is_appended_to_the_all_install(tmp_path):
    rc, _, log = _install(tmp_path, AGENT_PYPROJECT, extras="firecrawl")
    assert rc == 0
    calls = _calls(log)
    assert len(calls) == 1
    assert calls[0].startswith(WITH_OVERRIDES.format(stage=_stage(tmp_path), extras="firecrawl"))


@pytestmark_bash
def test_the_overrides_are_still_passed_alongside_the_extras(tmp_path):
    rc, _, log = _install(tmp_path, AGENT_PYPROJECT, extras="firecrawl")
    assert rc == 0
    calls = _calls(log)
    assert len(calls) == 1
    assert calls[0].startswith(f"pip install -e {_stage(tmp_path)}[all,firecrawl] --overrides ")
    assert "--trusted-host pypi.org --trusted-host files.pythonhosted.org" in calls[0]
    assert [line[len("OVERRIDE:"):] for line in log.splitlines() if line.startswith("OVERRIDE:")] == ["pillow==13.0.0"]


@pytestmark_bash
def test_multiple_extras_are_normalised_into_one_spec(tmp_path):
    rc, _, log = _install(tmp_path, AGENT_PYPROJECT, extras=" firecrawl , exa ,firecrawl ")
    assert rc == 0
    calls = _calls(log)
    assert len(calls) == 1
    assert calls[0].startswith(f"pip install -e {_stage(tmp_path)}[all,firecrawl,exa] ")


@pytestmark_bash
def test_the_plain_install_fallback_carries_the_extras(tmp_path):
    # No [tool.uv] table: the overrides step is skipped, the plain install is not.
    rc, _, log = _install(tmp_path, AGENT_PYPROJECT_NO_OVERRIDES, extras="firecrawl")
    assert rc == 0
    assert _calls(log) == [PLAIN_WITH.format(stage=_stage(tmp_path), extras="firecrawl")]


@pytestmark_bash
@pytest.mark.parametrize(
    "extras",
    ["requests", "firecrawl,,exa", "firecrawl; rm -rf /", "firecrawl[all]", "Firecrawl", "firecrawl==4.53.2"],
    ids=["undeclared-package", "empty-entry", "shell-metachar", "extra-syntax", "uppercase", "requirement"],
)
def test_an_invalid_selection_installs_nothing(tmp_path, extras):
    rc, output, log = _install(tmp_path, AGENT_PYPROJECT, extras=extras)
    assert rc != 0
    assert _calls(log) == []
    assert "HERMES_WEBUI_AGENT_EXTRAS" in output


@pytestmark_bash
def test_an_unset_selection_survives_a_missing_helper(tmp_path):
    # The historical install must not depend on the extras validator.
    rc, _output, log = _install(tmp_path, None, helper=tmp_path / "missing-helper.py")
    assert rc == 0
    assert _calls(log) == [PLAIN.format(stage=_stage(tmp_path))]


@pytestmark_bash
def test_a_selection_that_cannot_be_validated_is_refused(tmp_path):
    # No helper means no validation; an unvalidated selection must not reach uv.
    rc, output, log = _install(tmp_path, AGENT_PYPROJECT, extras="firecrawl", helper=tmp_path / "missing-helper.py")
    assert rc != 0
    assert _calls(log) == []
    assert "cannot" in output or "not" in output


@pytestmark_bash
def test_a_selection_with_no_readable_pyproject_is_refused(tmp_path):
    rc, output, log = _install(tmp_path, None, extras="firecrawl")
    assert rc != 0
    assert _calls(log) == []
    assert "HERMES_WEBUI_AGENT_EXTRAS" in output


@pytestmark_bash
def test_a_failed_install_still_propagates_its_status(tmp_path):
    rc, _, _ = _install(tmp_path, AGENT_PYPROJECT, extras="firecrawl", uv_rc=3)
    assert rc == 3


# ── ensure_agent_extras_docker_dependencies, the cached-restart check ───────

def _ensure(tmp_path: Path, *, extras: str | None, installed: str = "", soft: bool = False,
            uv_rc: int = 0, pyproject: str | None = AGENT_PYPROJECT,
            helper: Path = HELPER,
            recorded_identity: str | None = None) -> tuple[int, str, str]:
    rc, output, log = _run_bash(
        tmp_path,
        ["agent_extras_selection", "write_agent_extras_stamp", "install_staged_agent",
         "ensure_agent_extras_docker_dependencies"],
        'rc=0; ensure_agent_extras_docker_dependencies ' + ("soft" if soft else "") + ' || rc=$?; echo "rc=$rc"',
        extras=extras, installed=installed, uv_rc=uv_rc, helper=helper, pyproject=pyproject,
        recorded_identity=recorded_identity,
    )
    result_rc = _last_rc(output, default=rc)
    return result_rc, output, log


@pytestmark_bash
def test_no_selection_is_a_no_op_on_a_cached_venv(tmp_path):
    rc, output, log = _ensure(tmp_path, extras=None)
    assert rc == 0
    assert _shows(log) == [] and _calls(log) == []
    assert "HERMES_WEBUI_AGENT_EXTRAS" not in output
    assert not _identity_file(tmp_path).exists(), "a removed selection clears the identity"


@pytestmark_bash
def test_a_converged_identity_is_not_reinstalled(tmp_path):
    expected = _expected_identity(AGENT_PYPROJECT, "firecrawl")
    rc, output, log = _ensure(tmp_path, extras="firecrawl", recorded_identity=expected)
    assert rc == 0
    assert _calls(log) == []
    assert "identity matches" in output


@pytestmark_bash
def test_a_missing_identity_is_installed_on_a_cached_venv(tmp_path):
    rc, output, log = _ensure(tmp_path, extras="firecrawl", recorded_identity=None)
    assert rc == 0
    calls = _calls(log)
    assert len(calls) == 1, f"expected one install, got: {calls}"
    assert calls[0].startswith(f"pip install -e {_stage(tmp_path)}[all,firecrawl] ")
    assert _identity_file(tmp_path).read_text(encoding="utf-8").strip() == \
        _expected_identity(AGENT_PYPROJECT, "firecrawl")


@pytestmark_bash
def test_a_changed_selection_reconverges(tmp_path):
    # firecrawl was converged; exa is the new selection, so the identity differs.
    old = _expected_identity(AGENT_PYPROJECT, "firecrawl")
    rc, output, log = _ensure(tmp_path, extras="exa", recorded_identity=old)
    assert rc == 0
    calls = _calls(log)
    assert len(calls) == 1, f"expected one install, got: {calls}"
    assert calls[0].startswith(f"pip install -e {_stage(tmp_path)}[all,exa] ")
    assert _identity_file(tmp_path).read_text(encoding="utf-8").strip() == \
        _expected_identity(AGENT_PYPROJECT, "exa")


@pytestmark_bash
def test_a_stale_identity_from_a_changed_pyproject_reconverges(tmp_path):
    # The staged pyproject changed (a requirement bumped) but the recorded
    # identity is from the old pyproject: the STAMP must force an install, even
    # though the same extra names are selected (the selector-only probe would
    # call it installed and skip the missing nested dependency).
    changed = AGENT_PYPROJECT.replace("firecrawl-py==4.53.2", "firecrawl-py==4.54.0")
    old = _expected_identity(AGENT_PYPROJECT, "firecrawl")
    rc, output, log = _ensure(tmp_path, extras="firecrawl", pyproject=changed,
                              recorded_identity=old)
    assert rc == 0
    calls = _calls(log)
    assert len(calls) == 1, f"expected one install, got: {calls}"
    assert _identity_file(tmp_path).read_text(encoding="utf-8").strip() == \
        _expected_identity(changed, "firecrawl")


@pytestmark_bash
def test_a_soft_failure_returns_non_zero_for_rollback(tmp_path):
    rc, output, _ = _ensure(tmp_path, extras="firecrawl", soft=True, uv_rc=3)
    assert rc == 1
    assert "!! Failed to install the selected Agent extras" in output


@pytestmark_bash
def test_a_startup_failure_is_fatal_on_the_normal_path(tmp_path):
    rc, output, _ = _ensure(tmp_path, extras="firecrawl", uv_rc=3)
    assert rc == 1
    assert "!! ERROR: Failed to install the selected Agent extras" in output


@pytestmark_bash
def test_soft_validation_failure_returns_non_zero(tmp_path):
    rc, output, _ = _ensure(tmp_path, extras="requests", soft=True)
    assert rc == 1
    assert "Failed to validate HERMES_WEBUI_AGENT_EXTRAS" in output


@pytestmark_bash
def test_startup_validation_failure_is_fatal(tmp_path):
    rc, output, _ = _ensure(tmp_path, extras="requests")
    assert rc == 1
    assert "!! ERROR: Failed to validate HERMES_WEBUI_AGENT_EXTRAS" in output


# ── the reviewer's two behavioral probes ─────────────────────────────────────

def _real_rebuild_branch() -> str:
    """The real `if [ "$_venv_action" = "rebuild" ]` block from the script."""
    start = INIT_SH.index('if [ "$_venv_action" = "rebuild" ]; then')
    end = INIT_SH.index("\nfi\n", start) + len("\nfi\n")
    return INIT_SH[start:end]


def _real_post_guard_block() -> str:
    """The real startup block from the hindsight check through the extras check."""
    start = INIT_SH.index("\n\nensure_hindsight_client_docker_dependency\n\n")
    end = INIT_SH.index("# #8113 readiness:", start)
    return INIT_SH[start:end]


@pytestmark_bash
def test_a_rolled_back_rebuild_boots_in_reduced_mode_through_the_startup_extras_check(tmp_path):
    """Reviewer's rollback probe: a failed rebuild restores the old venv, and
    the startup extras check must warn, not abort that reduced-mode boot.

    The sequence is extracted from the real script (rebuild branch + post-guard
    block), so this probe fails on a head where the post-guard call is fatal
    and passes once the rollback outcome is retained through it.
    """
    app = tmp_path / "app"
    venv = app / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python3").write_text("old interpreter\n", encoding="utf-8")
    (venv / "pyvenv.cfg").write_text("home = /usr/local/bin\nversion_info = 3.12.13.final.0\n", encoding="utf-8")
    (venv / "marker").write_text("old\n", encoding="utf-8")
    (venv / ".deps_installed").write_text("", encoding="utf-8")
    stage = app / "hermes-agent-src"
    stage.mkdir()
    (stage / "pyproject.toml").write_text(AGENT_PYPROJECT, encoding="utf-8")
    (stage / "marker").write_text("old\n", encoding="utf-8")
    venv_prev = app / "venv.previous"
    stage_prev = app / "hermes-agent-src.previous"
    journal = app / ".agent-venv-rebuild"

    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    (bindir / "uv").write_text(FAKE_UV, encoding="utf-8")
    (bindir / "uv").chmod(0o755)
    (bindir / "python3").write_text(f'#!/bin/bash\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    (bindir / "python3").chmod(0o755)
    log = tmp_path / "uv.log"

    script = "\n".join([
        f'_agent_venv="{venv}"',
        f'_agent_venv_prev="{venv_prev}"',
        f'_agent_stage="{stage}"',
        f'_agent_stage_prev="{stage_prev}"',
        f'_agent_venv_journal="{journal}"',
        f'_venv_helper="{HELPER}"',
        '_venv_action="rebuild"',
        '_venv_python="3.14"',
        f'_agent_pyproject="{stage}/pyproject.toml"',
        'error_exit() { echo "!! ERROR: $*"; exit 1; }',
        'install_venv_dependencies() { echo "-- dependency installation unavailable"; return 1; }',
        'ensure_hindsight_client_docker_dependency() { return 0; }',
        # stub for the helper-free spacing of the real block
        *[_bash_function(INIT_SH, name) for name in (
            "write_agent_venv_journal",
            "restore_previous_agent_venv",
            "commit_agent_venv_rebuild",
            "rebuild_agent_venv",
            "agent_extras_selection",
            "install_staged_agent",
            "ensure_agent_extras_docker_dependencies",
            *(["write_agent_extras_stamp"] if "write_agent_extras_stamp() {" in INIT_SH else []),
        )],
        _real_rebuild_branch(),
        # the marked old venv keeps its fast-restart marker, exactly as after a
        # restore: the dependency install is skipped and startup proceeds.
        'if [ -f "$_agent_venv/.deps_installed" ]; then '
        'echo "== Dependencies already installed — skipping (fast restart)"; '
        'else install_venv_dependencies || error_exit "Failed to install hermes-webui dependencies"; fi',
        _real_post_guard_block(),
        'echo "BOOT CONTINUED"',
    ])
    env = {
        "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAKE_UV_LOG": str(log),
        "FAKE_UV_RC": "3",          # every pip install (extras included) fails
        "FAKE_UV_VENV_RC": "0",     # `uv venv` itself succeeds, so the rebuild starts
        "FAKE_UV_INSTALLED": "",
        "TMPDIR": str(tmp_path),
        "HOME": str(tmp_path),
        "HERMES_WEBUI_AGENT_EXTRAS": "firecrawl",
    }
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60, env=env, check=False)
    output = out.stdout + out.stderr

    # RED on the reviewed head: the fatal post-guard call reaches error_exit here.
    assert "BOOT CONTINUED" in output, f"startup aborted instead of reducing:\n{output}"
    assert "!! ERROR" not in output, output
    assert "!! Failed to install the selected Agent extras" in output, "the degraded boot must warn"
    # the rollback restored the old directories before any of this ran
    assert (venv / "marker").read_text(encoding="utf-8") == "old\n"
    assert (venv / ".deps_installed").exists()
    assert not venv_prev.exists() and not stage_prev.exists()
    assert not journal.exists()
    assert (stage / "marker").read_text(encoding="utf-8") == "old\n"


@pytestmark_bash
def test_a_nested_requirement_extra_is_not_satisfied_by_its_root_package(tmp_path):
    """Reviewer's termux-all counterexample: `termux-all = ["hermes-agent[termux]"]`
    names the already-installed root package, so a selector-only `uv pip show`
    probe skipped the install while the nested requirements were missing.

    The recording fake `uv` reports `hermes-agent` as installed; the check must
    still install the selection because it has no recorded successful-install
    identity for it.
    """
    pyproject = """
[project]
name = "hermes-agent"
requires-python = ">=3.11,<3.15"

[project.optional-dependencies]
termux = ["python-telegram-bot[webhooks]==22.8", "hermes-agent[cron]"]
termux-all = ["hermes-agent[termux]", "hermes-agent[google]"]
"""
    rc, output, log = _run_bash(
        tmp_path,
        ["agent_extras_selection", "install_staged_agent", "ensure_agent_extras_docker_dependencies"],
        'rc=0; ensure_agent_extras_docker_dependencies || rc=$?; echo "rc=$rc"',
        extras="termux-all", installed="hermes-agent", pyproject=pyproject,
    )
    result_rc = _last_rc(output, default=rc)
    assert result_rc == 0, output
    calls = _calls(log)
    assert len(calls) == 1, f"the nested extra install must not be skipped: {calls}\n{output}"
    assert f"{_stage(tmp_path)}[all,termux-all]" in calls[0]


# ── wiring: where the new pieces sit in docker_init.bash ────────────────────

def test_the_extras_check_runs_outside_the_fast_restart_guard():
    guard = INIT_SH.find("if [ -f /app/venv/.deps_installed ]; then")
    assert guard != -1, ".deps_installed fast-restart guard not found"
    guard_end = INIT_SH.find("\nfi\n", guard)
    assert guard_end != -1
    call = INIT_SH.find("ensure_agent_extras_docker_dependencies", guard_end)
    assert call != -1, (
        "the extras check must run outside the .deps_installed guard so a cached "
        "two-container venv picks up a changed selection"
    )


def test_the_startup_extras_check_degrades_after_a_rolled_back_rebuild():
    """The startup call after the rebuild branch must not abort a rollback boot.

    A rolled-back rebuild leaves the old venv in charge and already announces
    "the agent will not import"; a fatal retry of the selection there would
    turn that reduced-mode boot into a failed start (#8849 review).
    """
    body = INIT_SH
    branch_start = body.index('if [ "$_venv_action" = "rebuild" ]; then')
    branch = body[branch_start : body.index("\nfi\n", branch_start)]
    assert '_venv_action="reuse"' in branch
    assert "_agent_venv_reduced=1" in branch, (
        "the rollback outcome must be retained for the post-guard extras check"
    )
    reduced_call = body.find("ensure_agent_extras_docker_dependencies reduced", branch_start)
    assert reduced_call != -1, (
        "the startup extras call must read the rollback outcome and run non-fatally"
    )
    assert "_agent_venv_reduced" in body[reduced_call - 400 : reduced_call], \
        "the reduced call must be gated on the rollback flag"


def test_a_venv_rebuild_uses_the_soft_path():
    body = _bash_function(INIT_SH, "rebuild_agent_venv")
    assert "ensure_agent_extras_docker_dependencies soft" in body


def test_install_venv_dependencies_still_goes_through_install_staged_agent():
    body = _bash_function(INIT_SH, "install_venv_dependencies")
    assert 'install_staged_agent "$_stage_src"' in body
    assert 'uv pip install -e "$_stage_src[all]"' not in body


def test_install_staged_agent_is_defined_before_its_callers():
    assert INIT_SH.index("agent_extras_selection() {") < INIT_SH.index("install_staged_agent() {")
    assert INIT_SH.index("install_staged_agent() {") < INIT_SH.index("ensure_agent_extras_docker_dependencies() {")


def test_docker_docs_document_the_selection():
    docs = (REPO / "docs" / "docker.md").read_text(encoding="utf-8")
    assert "HERMES_WEBUI_AGENT_EXTRAS" in docs
    for extra in ("firecrawl", "exa", "parallel-web"):
        assert extra in docs
    assert "read-only" in docs
