"""Browser gates build their child server's environment in isolation.

``tests/browser_*.py`` gates boot a real ``server.py`` against a disposable
state directory. ``tests/_browser_child_env.py`` is the one place that child
environment is built; these tests pin its contract and guard that every gate
that launches a server goes through it instead of copying ``os.environ``.

All values below are synthetic markers under ``tmp_path``.
"""

from __future__ import annotations

import ast
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests._browser_child_env import (
    DROPPED_NON_HERMES_VARS,
    INHERITED_HERMES_ALLOWLIST,
    PINNED_FLAGS,
    PINNED_VARS,
    browser_child_env,
)

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
MARKER = "operator-marker-7f3a"

# Overrides the WebUI honours (state/home/config/settings/path knobs) plus the
# prefix families. The source scan below adds every other HERMES_* name.
KNOWN_OVERRIDES = (
    "HERMES_HOME",
    "HERMES_BASE_HOME",
    "HERMES_CONFIG_PATH",
    "HERMES_WEBUI_SETTINGS_FILE",
    "HERMES_WEBUI_STATE_DIR",
    "HERMES_WEBUI_AGENT_DIR",
    "HERMES_WEBUI_DEFAULT_WORKSPACE",
    "HERMES_WEBUI_PLUGINS_DIR",
    "HERMES_WEBUI_CLAUDE_PROJECTS_DIR",
    "HERMES_WEBUI_ATTACHMENT_DIR",
    "HERMES_WEBUI_MEDIA_SNAPSHOT_DIR",
    "HERMES_WEBUI_EXTENSION_DIR",
    "HERMES_WEBUI_EXTENSION_MANIFEST",
    "HERMES_WEBUI_AGENT_STAGE_DIR",
    "HERMES_WEBUI_SERVER_CWD",
    "HERMES_WEBUI_TEST_STATE_DIR",
    "HERMES_WEBUI_PYTHON",
    "HERMES_PREFILL_MESSAGES_FILE",
    "HERMES_WEBUI_PREFILL_MESSAGES_SCRIPT",
    "HERMES_WEBUI_EXTERNAL_NOTES_SOURCES",
    "HERMES_INSTALL_ROOT",
    "HERMES_MANAGED_DIR",
    "HERMES_CONFIG__MODEL__DEFAULT",
    "HERMES_CONFIG__DISPLAY__THEME",
    "HERMES_EXTENSION_CONFIG__DEMO__ENABLED",
    "HERMES_EXTENSION_CONFIG__DEMO__ENDPOINT",
)
PROVIDER_KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY")


def _server_source_hermes_names() -> set[str]:
    """Every quoted HERMES_* name the server-side Python mentions."""
    sources = [REPO_ROOT / "server.py", REPO_ROOT / "bootstrap.py", *sorted((REPO_ROOT / "api").rglob("*.py"))]
    names: set[str] = set()
    for path in sources:
        if path.is_file():
            names.update(re.findall(r"""["'](HERMES_[A-Z0-9_]+)["']""", path.read_text(encoding="utf-8")))
    return names


def _operator_env(monkeypatch, tmp_path: Path) -> dict[str, str]:
    """Simulate an operator shell exporting every override with a marker value."""
    operator = tmp_path / MARKER
    names = set(KNOWN_OVERRIDES) | _server_source_hermes_names()
    names |= set(DROPPED_NON_HERMES_VARS) | set(PROVIDER_KEYS)
    exported = {name: str(operator / name.lower()) for name in sorted(names)}
    for name, value in exported.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return exported


def _inside(path: str, root: Path) -> bool:
    resolved = Path(path).expanduser().resolve()
    root = root.resolve()
    return resolved == root or root in resolved.parents


# ── helper contract ──────────────────────────────────────────────────────────


def test_source_scan_finds_the_known_overrides():
    names = _server_source_hermes_names()
    for name in ("HERMES_CONFIG_PATH", "HERMES_WEBUI_SETTINGS_FILE", "HERMES_WEBUI_STATE_DIR", "HERMES_HOME"):
        assert name in names, f"source scan no longer sees {name}; fix _server_source_hermes_names()"


def test_no_inherited_override_reaches_the_child(monkeypatch, tmp_path):
    exported = _operator_env(monkeypatch, tmp_path)
    state = tmp_path / "state"

    env = browser_child_env(state)

    leaked = sorted(k for k, v in env.items() if MARKER in v)
    assert not leaked, f"inherited operator values reached the child env: {leaked}"
    for name in exported:
        if name not in PINNED_VARS:
            assert name not in env, f"{name} was inherited instead of removed"
    assert not [k for k in env if k.startswith(("HERMES_CONFIG__", "HERMES_EXTENSION_CONFIG__"))]
    assert not [k for k in env if k.endswith("_API_KEY")]


def test_every_pinned_path_is_inside_state_dir(monkeypatch, tmp_path):
    _operator_env(monkeypatch, tmp_path)
    state = tmp_path / "state"

    env = browser_child_env(state)

    for name in PINNED_VARS:
        assert name in env, f"{name} is not pinned"
        assert _inside(env[name], state), f"{name}={env[name]} escapes {state}"
    path_like = [k for k in env if k.startswith("HERMES_") and k.endswith(("_HOME", "_DIR", "_PATH", "_FILE"))]
    assert set(path_like) <= set(PINNED_VARS)
    assert Path(env["HERMES_WEBUI_SETTINGS_FILE"]) == Path(env["HERMES_WEBUI_STATE_DIR"]) / "settings.json"
    assert env["HERMES_BASE_HOME"] == env["HERMES_HOME"]
    # Unset, the server derives config.yaml from the pinned home (default mode).
    assert "HERMES_CONFIG_PATH" not in env


def test_unrelated_variables_pass_through(monkeypatch, tmp_path):
    _operator_env(monkeypatch, tmp_path)
    passthrough = {
        "LANG": "C.UTF-8",
        "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "pw-browsers"),
        "NO_PROXY": "127.0.0.1,localhost",
        "SMOKE_PORT": "8796",
    }
    for name, value in passthrough.items():
        monkeypatch.setenv(name, value)

    env = browser_child_env(tmp_path / "state")

    for name, value in passthrough.items():
        assert env.get(name) == value
    assert env["PATH"] == os.environ["PATH"]


def test_extra_is_applied_last_and_derived_paths_follow_it(monkeypatch, tmp_path):
    _operator_env(monkeypatch, tmp_path)
    state = tmp_path / "state"

    env = browser_child_env(state, extra={
        "HERMES_HOME": state,
        "HERMES_WEBUI_STATE_DIR": str(state / "webui"),
        "HERMES_CONFIG_PATH": str(state / "config.yaml"),
        "HERMES_WEBUI_PORT": "8799",
        "HERMES_WEBUI_SKIP_ONBOARDING": "1",
    })

    assert env["HERMES_HOME"] == str(state)
    assert env["HERMES_BASE_HOME"] == str(state)
    assert env["HERMES_WEBUI_SETTINGS_FILE"] == str(state / "webui" / "settings.json")
    assert env["HERMES_CONFIG_PATH"] == str(state / "config.yaml")
    assert env["HERMES_WEBUI_PORT"] == "8799"
    assert env["HERMES_WEBUI_SKIP_ONBOARDING"] == "1"

    explicit = browser_child_env(state, extra={"HERMES_BASE_HOME": str(state / "base")})
    assert explicit["HERMES_BASE_HOME"] == str(state / "base")


@pytest.mark.parametrize("name", [
    "HERMES_HOME",
    "HERMES_BASE_HOME",
    "HERMES_CONFIG_PATH",
    "HERMES_WEBUI_STATE_DIR",
    "HERMES_WEBUI_SETTINGS_FILE",
    "HERMES_WEBUI_DEFAULT_WORKSPACE",
    "HERMES_WEBUI_ATTACHMENT_DIR",
    "CODEX_HOME",
    "HOME",
])
def test_extra_paths_outside_state_dir_are_rejected(tmp_path, name):
    outside = tmp_path / "outside" / "x"
    with pytest.raises(ValueError, match="disposable state dir"):
        browser_child_env(tmp_path / "state", extra={name: str(outside)})


def test_symlink_escape_out_of_state_dir_is_rejected(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (state / "link").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(ValueError, match="disposable state dir"):
        browser_child_env(state, extra={"HERMES_HOME": str(state / "link")})


def test_inherit_restricts_the_base_and_never_readmits_overrides(monkeypatch, tmp_path):
    _operator_env(monkeypatch, tmp_path)
    monkeypatch.setenv("UNRELATED_GATE_KNOB", "1")

    env = browser_child_env(tmp_path / "state", inherit=("PATH", "HERMES_HOME", "HERMES_CONFIG_PATH"))

    assert env["PATH"] == os.environ["PATH"]
    assert "UNRELATED_GATE_KNOB" not in env
    assert env["HOME"] == str(tmp_path / "state" / "home")
    assert "HERMES_CONFIG_PATH" not in env
    assert MARKER not in env["HERMES_HOME"]


@pytest.mark.parametrize("name", [
    "ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN", "AWS_BEARER_TOKEN_BEDROCK", "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AZURE_ANTHROPIC_KEY", "AZURE_CLIENT_SECRET",
    "MSI_SECRET", "GITHUB_TOKEN", "SMTP_PASSWORD", "openai_api_key",
])
def test_credentials_without_the_api_key_suffix_are_removed(monkeypatch, tmp_path, name):
    monkeypatch.setenv(name, MARKER)
    env = browser_child_env(tmp_path / "state")
    assert name not in env
    assert MARKER not in env.values()
    # extra= stays the explicit way to hand one to the child
    assert browser_child_env(tmp_path / "state", extra={name: "explicit"})[name] == "explicit"


def test_credential_rule_matches_whole_words_only(monkeypatch, tmp_path):
    names = ("TOKENIZERS_PARALLELISM", "PYTHON_KEYRING_BACKEND", "MONKEY_PATCH")
    for name in names:
        monkeypatch.setenv(name, "1")
    env = browser_child_env(tmp_path / "state")
    assert all(env.get(name) == "1" for name in names)


_CREDENTIAL_PROBE = r"""
import json, os
from pathlib import Path
from api.profiles import _profile_secret_env_names
print("PROBE " + json.dumps(sorted(_profile_secret_env_names(Path(os.environ["HERMES_HOME"])))))
"""


def test_every_credential_the_server_scrubs_is_removed(monkeypatch, tmp_path):
    """The server's own credential list (api/profiles.py), not a copy of it."""
    probe_env = browser_child_env(tmp_path / "probe")
    proc = subprocess.run(
        [sys.executable, "-c", _CREDENTIAL_PROBE],
        cwd=REPO_ROOT, env=probe_env, capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    lines = [line for line in proc.stdout.splitlines() if line.startswith("PROBE ")]
    names = json.loads(lines[-1][len("PROBE "):])
    assert {"ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "AWS_ACCESS_KEY_ID", "OPENAI_API_KEY"} <= set(names)
    for name in names:
        monkeypatch.setenv(name, MARKER)

    env = browser_child_env(tmp_path / "state")

    assert not sorted(k for k, v in env.items() if v == MARKER)


def test_home_is_pinned_inside_state_dir_unless_the_gate_opts_out(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "operator-home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "operator-home"))
    state = tmp_path / "state"

    env = browser_child_env(state)
    assert env["HOME"] == env["USERPROFILE"] == str(state / "home")
    assert browser_child_env(state, extra={"HOME": str(state)})["HOME"] == str(state)

    inherited = browser_child_env(state, isolate_home=False)
    assert inherited["HOME"] == inherited["USERPROFILE"] == str(tmp_path / "operator-home")


def test_agent_dir_gets_a_stub_but_a_gates_own_agent_is_kept(tmp_path):
    env = browser_child_env(tmp_path / "state")
    stub = Path(env["HERMES_WEBUI_AGENT_DIR"]) / "run_agent.py"
    assert stub.is_file()

    own_dir = tmp_path / "own" / "agent"
    own_dir.mkdir(parents=True)
    (own_dir / "run_agent.py").write_text("GATE_AGENT = 1\n", encoding="utf-8")
    browser_child_env(tmp_path / "own", extra={"HERMES_WEBUI_AGENT_DIR": str(own_dir)})
    assert (own_dir / "run_agent.py").read_text(encoding="utf-8") == "GATE_AGENT = 1\n"

    env = browser_child_env(tmp_path / "none", agent_stub=False)
    assert not Path(env["HERMES_WEBUI_AGENT_DIR"]).exists()


_AGENT_PROBE = r"""
import json
import api.config as c
import run_agent
print("PROBE " + json.dumps({"agent_dir": str(c._AGENT_DIR), "run_agent": run_agent.__file__}))
"""


def test_agent_free_gate_never_loads_the_operators_agent(monkeypatch, tmp_path):
    """An Agent installed under the operator's real HOME must not be the child's Agent."""
    operator_home = tmp_path / "operator-home"
    loaded = tmp_path / "operator-agent-loaded"
    operator_agent = operator_home / ".hermes" / "hermes-agent"
    operator_agent.mkdir(parents=True)
    (operator_agent / "run_agent.py").write_text(
        f"from pathlib import Path\nPath({str(loaded)!r}).write_text('loaded')\n", encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(operator_home))
    monkeypatch.setenv("USERPROFILE", str(operator_home))
    state = tmp_path / "state"

    proc = subprocess.run(
        [sys.executable, "-c", _AGENT_PROBE],
        cwd=REPO_ROOT, env=browser_child_env(state), capture_output=True, text=True, timeout=180,
    )

    assert proc.returncode == 0, proc.stderr[-3000:]
    lines = [line for line in proc.stdout.splitlines() if line.startswith("PROBE ")]
    probe = json.loads(lines[-1][len("PROBE "):])
    assert not loaded.exists(), "the child imported the operator's Agent"
    assert _inside(probe["agent_dir"], state), probe
    assert _inside(probe["run_agent"], state), probe


def test_agent_free_gate_never_imports_an_agent_on_pythonpath(monkeypatch, tmp_path):
    """api.config appends the Agent dir to sys.path, after PYTHONPATH entries."""
    loaded = tmp_path / "operator-agent-loaded"
    operator_agent = tmp_path / "operator-agent"
    operator_agent.mkdir()
    (operator_agent / "run_agent.py").write_text(
        f"from pathlib import Path\nPath({str(loaded)!r}).write_text('loaded')\n", encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(operator_agent))
    state = tmp_path / "state"

    env = browser_child_env(state)
    proc = subprocess.run(
        [sys.executable, "-c", _AGENT_PROBE],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=180,
    )

    assert proc.returncode == 0, proc.stderr[-3000:]
    lines = [line for line in proc.stdout.splitlines() if line.startswith("PROBE ")]
    probe = json.loads(lines[-1][len("PROBE "):])
    assert not loaded.exists(), "the child imported the Agent on the operator's PYTHONPATH"
    assert _inside(probe["run_agent"], state), probe
    assert browser_child_env(state, extra={"PYTHONPATH": str(state)})["PYTHONPATH"] == str(state)


def test_helper_never_mutates_os_environ(monkeypatch, tmp_path):
    _operator_env(monkeypatch, tmp_path)
    before = dict(os.environ)
    browser_child_env(tmp_path / "state", extra={"HERMES_WEBUI_PORT": "1"})
    assert dict(os.environ) == before


def test_non_string_extra_values_are_rejected(tmp_path):
    with pytest.raises(TypeError):
        browser_child_env(tmp_path / "state", extra={"HERMES_WEBUI_PORT": 8799})  # type: ignore[dict-item]


def test_inherited_hermes_allowlist_stays_empty():
    # Adding an entry lets an operator value reach every gate's server. That
    # needs a written justification in tests/_browser_child_env.py first.
    assert INHERITED_HERMES_ALLOWLIST == frozenset()


_PROBED = (
    "HERMES_WEBUI_STATE_DIR",
    "HERMES_WEBUI_SETTINGS_FILE",
    "HERMES_CONFIG_PATH",
    "HERMES_WEBUI_DEFAULT_WORKSPACE",
    "HERMES_WEBUI_PLUGINS_DIR",
    "HERMES_WEBUI_CLAUDE_PROJECTS_DIR",
)
_PROBE = r"""
import json
import api.config as c
from api import models, plugins
print("PROBE " + json.dumps({
    "HERMES_WEBUI_STATE_DIR": str(c.STATE_DIR),
    "HERMES_WEBUI_SETTINGS_FILE": str(c.SETTINGS_FILE),
    "HERMES_CONFIG_PATH": str(c._get_config_path()),
    "HERMES_WEBUI_DEFAULT_WORKSPACE": str(c.DEFAULT_WORKSPACE),
    "HERMES_WEBUI_PLUGINS_DIR": str(plugins._get_plugin_base()),
    "HERMES_WEBUI_CLAUDE_PROJECTS_DIR": str(models._default_claude_code_projects_dir()),
}))
"""


def _probe_server_paths(env: dict[str, str]) -> dict[str, str]:
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    lines = [line for line in proc.stdout.splitlines() if line.startswith("PROBE ")]
    assert lines, proc.stdout[-3000:]
    return json.loads(lines[-1][len("PROBE "):])


def test_server_config_loader_resolves_inside_state_dir(monkeypatch, tmp_path):
    """The real loader, given the operator's overrides, honours them without
    the helper and lands every probed path inside state_dir with it."""
    exported = _operator_env(monkeypatch, tmp_path)
    # A marker-only Agent root ends discovery at the explicit dir in both runs.
    for agent_dir in (Path(exported["HERMES_WEBUI_AGENT_DIR"]), tmp_path / "state" / "no-agent"):
        agent_dir.mkdir(parents=True, exist_ok=True)
        (agent_dir / "run_agent.py").write_text('"""Test-only Agent stub."""\n', encoding="utf-8")

    # Control: the same path overrides, inherited the old way (copied from the
    # operator env), are honoured by the loader. Only path knobs are copied:
    # the full marker set also overwrites numeric knobs the loader parses.
    copied = ("HERMES_HOME", "HERMES_BASE_HOME", "HERMES_WEBUI_AGENT_DIR", *_PROBED)
    control_env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TMPDIR", "HOME") if k in os.environ}
    control_env.update({name: exported[name] for name in copied})
    raw = _probe_server_paths(control_env)
    for name in _PROBED:
        assert MARKER in raw[name], f"control run did not honour {name}: {raw[name]}"

    state = tmp_path / "state"
    isolated = _probe_server_paths(browser_child_env(state))
    for name, value in isolated.items():
        assert MARKER not in value, f"{name} still follows the operator override: {value}"
        assert _inside(value, state), f"{name}={value} escapes {state}"


# ── static guard: every server-launching gate uses the helper ────────────────

BROWSER_GATES = sorted(TESTS_DIR.glob("browser_*.py"))
_LAUNCH_CALLS = {"Popen", "_start_webui_server"}


def _call_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
    return ids


def _launches_server(tree: ast.AST) -> bool:
    docstrings = _docstring_nodes(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node.func) in _LAUNCH_CALLS:
            return True
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and (node.value == "server.py" or node.value.endswith(("/server.py", "_server.py")))
        ):
            return True
    return False


def _environ_matcher(tree: ast.AST):
    os_aliases = {"os"}
    environ_names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            os_aliases.update(a.asname or a.name for a in node.names if a.name == "os")
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            environ_names.update(a.asname or a.name for a in node.names if a.name == "environ")

    def is_environ(node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute) and node.attr == "environ":
            return isinstance(node.value, ast.Name) and node.value.id in os_aliases
        return isinstance(node, ast.Name) and node.id in environ_names

    def mentions_environ(node: ast.AST) -> bool:
        return any(is_environ(n) for n in ast.walk(node))

    return is_environ, mentions_environ


def _environ_copies(tree: ast.AST) -> list[str]:
    """Ways a gate could hand (part of) the parent environment to a child."""
    is_environ, mentions_environ = _environ_matcher(tree)
    found = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", "?")
        if isinstance(node, ast.Call):
            name = _call_name(node.func)
            if isinstance(node.func, ast.Attribute) and node.func.attr == "copy" and is_environ(node.func.value):
                found.append(f"line {line}: os.environ.copy()")
            elif name in {"dict", "copy", "deepcopy"} and any(mentions_environ(a) for a in node.args):
                found.append(f"line {line}: {name}(...os.environ...)")
            for kw in node.keywords:
                if kw.arg == "env" and mentions_environ(kw.value):
                    found.append(f"line {line}: env=...os.environ...")
        elif isinstance(node, ast.Dict) and any(k is None and mentions_environ(v) for k, v in zip(node.keys, node.values, strict=True)):
            found.append(f"line {line}: {{**os.environ}}")
        elif isinstance(node, ast.DictComp) and mentions_environ(node):
            found.append(f"line {line}: dict comprehension over os.environ")
    return found


def _uses_shared_helper(tree: ast.AST) -> list[str]:
    problems = []
    imported = any(
        isinstance(node, ast.ImportFrom)
        and node.module in {"_browser_child_env", "tests._browser_child_env"}
        and any(a.name == "browser_child_env" and a.asname in (None, "browser_child_env") for a in node.names)
        for node in ast.walk(tree)
    )
    called = any(isinstance(n, ast.Call) and _call_name(n.func) == "browser_child_env" for n in ast.walk(tree))
    shadowed = any(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "browser_child_env"
        for n in ast.walk(tree)
    )
    if not imported:
        problems.append("does not import browser_child_env from _browser_child_env")
    if not called:
        problems.append("never calls browser_child_env()")
    if shadowed:
        problems.append("defines its own browser_child_env")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node.func) == "Popen":
            if not any(kw.arg == "env" for kw in node.keywords):
                problems.append(f"line {node.lineno}: Popen without env= inherits the whole parent environment")
    return problems


def _parse(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def test_launch_detector_recognises_known_gates():
    assert BROWSER_GATES, "no tests/browser_*.py found"
    launchers = {p.name for p in BROWSER_GATES if _launches_server(_parse(p))}
    assert {
        "browser_smoke.py",
        "browser_conversation_lifecycle.py",
        "browser_7855_goal_continuation_send.py",
        "browser_live_scene_energy.py",
        "browser_reasoning_identity_hydration.py",
    } <= launchers


def test_every_server_launching_browser_gate_uses_browser_child_env():
    offenders = {}
    for path in BROWSER_GATES:
        tree = _parse(path)
        if not _launches_server(tree):
            continue
        problems = _uses_shared_helper(tree)
        if problems:
            offenders[path.name] = problems
    assert not offenders, (
        "browser gates that launch a WebUI server must build its environment with "
        "tests/_browser_child_env.browser_child_env():\n"
        + "\n".join(f"  {name}: {'; '.join(p)}" for name, p in sorted(offenders.items()))
    )


def test_no_browser_gate_copies_os_environ_for_a_child():
    offenders = {}
    for path in BROWSER_GATES:
        copies = _environ_copies(_parse(path))
        if copies:
            offenders[path.name] = copies
    assert not offenders, (
        "browser gates must not build a child environment from os.environ; use "
        "browser_child_env(state_dir, extra=...) instead:\n"
        + "\n".join(f"  {name}: {'; '.join(c)}" for name, c in sorted(offenders.items()))
    )


def test_guard_flags_the_inheriting_shapes():
    source = (
        "import os, subprocess\n"
        "a = os.environ.copy()\n"
        "b = dict(os.environ)\n"
        "c = {k: v for k, v in os.environ.items()}\n"
        "d = {k: os.environ[k] for k in ('PATH',) if k in os.environ}\n"
        "e = {**os.environ}\n"
        "subprocess.Popen(['python', 'server.py'], env=os.environ)\n"
        "subprocess.Popen(['python', 'server.py'])\n"
    )
    tree = ast.parse(source)
    assert _launches_server(tree)
    assert len(_environ_copies(tree)) == 6
    problems = _uses_shared_helper(tree)
    assert any("does not import" in p for p in problems)
    assert any("Popen without env=" in p for p in problems)


# ── lazy installs: always disabled in the child ──────────────────────────────

def test_lazy_installs_are_disabled_whether_inherited_or_not(monkeypatch, tmp_path):
    """A gate with an empty pinned Agent dir can still find an Agent under $HOME; the child must never
    lazy-install into it, and the HERMES_* removal would otherwise drop an operator's own =1."""
    assert PINNED_FLAGS == {"HERMES_DISABLE_LAZY_INSTALLS": "1"}
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)
    assert browser_child_env(tmp_path / "unset")["HERMES_DISABLE_LAZY_INSTALLS"] == "1"
    for inherited in ("1", "0", ""):
        monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", inherited)
        assert browser_child_env(tmp_path / "set")["HERMES_DISABLE_LAZY_INSTALLS"] == "1"
        assert browser_child_env(tmp_path / "inherit", inherit=("HERMES_DISABLE_LAZY_INSTALLS",))[
            "HERMES_DISABLE_LAZY_INSTALLS"] == "1"
    # a gate may still choose explicitly
    explicit = browser_child_env(tmp_path / "explicit", extra={"HERMES_DISABLE_LAZY_INSTALLS": "0"})
    assert explicit["HERMES_DISABLE_LAZY_INSTALLS"] == "0"


# ── imports: gates run both as scripts and as package modules ────────────────

def _helper_imports(tree: ast.AST) -> list[ast.ImportFrom]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "_browser_child_env"]


def test_every_helper_import_works_both_as_a_script_and_as_a_package_module():
    """`python tests/<gate>.py` needs the plain import; `python -m tests.<gate>` needs the package-relative
    one. Each import, top-level or inside a function, sits in `if __package__:` (relative) / `else:` (plain)."""
    offenders = {}
    for path in BROWSER_GATES:
        tree = _parse(path)
        imports = _helper_imports(tree)
        if not imports:
            continue
        guarded = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.If) and isinstance(n.test, ast.Name) and n.test.id == "__package__"
            and len(n.body) == 1 and len(n.orelse) == 1
            and isinstance(n.body[0], ast.ImportFrom) and n.body[0].module == "_browser_child_env"
            and n.body[0].level == 1
            and isinstance(n.orelse[0], ast.ImportFrom) and n.orelse[0].module == "_browser_child_env"
            and n.orelse[0].level == 0
        ]
        if len(imports) != 2 * len(guarded):
            offenders[path.name] = f"{len(imports)} helper imports, {len(guarded)} guarded pairs"
    assert not offenders, f"helper imports not package-aware: {offenders}"


def test_gates_import_as_package_modules():
    """The regression this pins: a bare `from _browser_child_env import ...` fails under `tests.<gate>`."""
    path_before, modules_before = list(sys.path), dict(sys.modules)
    failures = {}
    try:
        # As under `python -m tests.<gate>` from the repo root: tests/ itself is not on sys.path (pytest, a
        # conftest or an earlier gate's own sys.path.insert may have put it there, which would hide the
        # regression), and no top-level helper is cached. Reset both before every gate.
        clean_path = [p for p in path_before if Path(p or ".").resolve() != TESTS_DIR]
        for path in BROWSER_GATES:
            if not _helper_imports(_parse(path)):
                continue
            sys.path[:] = clean_path
            sys.modules.pop("_browser_child_env", None)
            sys.modules.pop(f"tests.{path.stem}", None)
            try:
                importlib.import_module(f"tests.{path.stem}")
            except ModuleNotFoundError as exc:
                if exc.name == "_browser_child_env":
                    failures[path.name] = str(exc)
                # a missing third-party module (e.g. playwright) is the environment, not this regression
    finally:
        sys.path[:] = path_before
        for name in set(sys.modules) - set(modules_before):
            sys.modules.pop(name, None)
        sys.modules.update(modules_before)  # put back anything popped above
    assert not failures, failures

