"""WebUI keeps working when Hermes Agent v0.23.6 moves whole modules into packages.

v0.23.6 moved ``tools.async_delegation`` -> ``agent.subagents.background``,
``tools.mcp_tool`` -> ``tools.mcp.client``, ``tools.transcription_tools`` ->
``speech.transcription.transcriber`` and more. It serves the old module names only
through its ``hermes_agent.compat`` meta-path finder, and a process gets that
finder only when something first imports one of the Agent's old-path shim files.
So in a fresh process ``import api.config`` alone left ``tools.async_delegation``
unimportable: the startup restore of undelivered async completions raised, and the
live-delegation probe silently answered "unknown". Other modules moved with no
compat name at all: ``tools.mcp_tool_lifecycle`` (``/reload-mcp`` failed closed
with "MCP runtime unavailable"), ``tools.transcription_audio`` and ``tools.xai_http``
(STT providers read as unavailable).

Every test fakes the Agent (in ``sys.modules`` or as a synthetic checkout), so they
run without an installed Agent (CI installs none) and pin both layouts. The last
test is the same fresh-process check against the installed Agent, when there is one.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import types
from pathlib import Path

import pytest

from api.agent_compat import agent_attr, install_agent_module_aliases

WEBUI_REPO = Path(__file__).resolve().parents[1]


def _install(monkeypatch, name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    monkeypatch.setitem(sys.modules, name, mod)
    return mod


def _absent(monkeypatch, *names):
    for name in names:
        # A None entry makes importing that name raise ImportError.
        monkeypatch.setitem(sys.modules, name, None)


# ── resolver ─────────────────────────────────────────────────────────────────


def test_agent_attr_tries_each_home_in_order(monkeypatch):
    _install(monkeypatch, "fakeagent_facade")
    _absent(monkeypatch, "fakeagent_old_home")
    newest = _install(monkeypatch, "fakeagent_new_home", moved=lambda: "new")
    assert agent_attr("fakeagent_facade", "moved", ("fakeagent_old_home", "fakeagent_new_home"))() == "new"

    # The first home that defines the name wins (older Agent, or a test stub there).
    _install(monkeypatch, "fakeagent_old_home", moved=lambda: "old")
    assert agent_attr("fakeagent_facade", "moved", ("fakeagent_old_home", "fakeagent_new_home"))() == "old"

    # A home that imports but lacks the name is skipped, not fatal.
    _install(monkeypatch, "fakeagent_old_home")
    assert agent_attr("fakeagent_facade", "moved", ["fakeagent_old_home", "fakeagent_new_home"]) is newest.moved


def test_agent_attr_with_no_home_defining_the_name(monkeypatch):
    _absent(monkeypatch, "fakeagent_facade", "fakeagent_old_home")
    _install(monkeypatch, "fakeagent_new_home")
    homes = ("fakeagent_old_home", "fakeagent_new_home")
    assert agent_attr("fakeagent_facade", "moved", homes, None) is None
    with pytest.raises((ImportError, AttributeError)):
        agent_attr("fakeagent_facade", "moved", homes)


def test_install_agent_module_aliases_calls_the_agents_own_installer(monkeypatch):
    calls = []
    _install(monkeypatch, "hermes_agent")
    _install(monkeypatch, "hermes_agent.compat", install=lambda: calls.append("install"))
    assert install_agent_module_aliases() is True
    assert calls == ["install"]


def test_install_agent_module_aliases_is_a_no_op_on_agents_without_compat(monkeypatch):
    _absent(monkeypatch, "hermes_agent", "hermes_agent.compat")
    assert install_agent_module_aliases() is False


# ── /reload-mcp ──────────────────────────────────────────────────────────────


_SHUTDOWN_HOMES = ("tools.mcp_tool_lifecycle", "tools.mcp.lifecycle", "tools.mcp.runtime")


def _mcp_agent_v0236(monkeypatch, *, shutdown_home):
    """``tools.mcp_tool`` is the compat alias of ``tools.mcp.client``, which does
    not define ``shutdown_mcp_servers``; ``tools.mcp_tool_lifecycle`` has no compat
    name; ``shutdown`` lives in ``shutdown_home`` (``tools.mcp.lifecycle`` on
    v0.23.6, ``tools.mcp.runtime`` once the Agent deleted that module) and every
    other home is absent; ``None`` means no home has it."""
    servers = {"old": object()}
    calls = []

    def shutdown_mcp_servers():
        calls.append("shutdown")
        servers.clear()

    def discover_mcp_tools():
        calls.append("discover")
        servers.update(old=object(), new=object())
        return ["t1", "t2", "t3"]

    _install(monkeypatch, "tools.mcp_tool", _servers=servers, _lock=threading.Lock())
    for home in _SHUTDOWN_HOMES:
        if home == shutdown_home:
            _install(monkeypatch, home, shutdown_mcp_servers=shutdown_mcp_servers)
        else:
            _absent(monkeypatch, home)
    _install(monkeypatch, "tools.mcp_tool_discovery", discover_mcp_tools=discover_mcp_tools)
    return calls


@pytest.mark.parametrize("shutdown_home", ["tools.mcp.lifecycle", "tools.mcp.runtime"])
def test_reload_mcp_finds_shutdown_in_the_v0236_mcp_package(monkeypatch, shutdown_home):
    import api.commands as commands

    calls = _mcp_agent_v0236(monkeypatch, shutdown_home=shutdown_home)
    out = commands._run_reload_mcp_command()
    assert calls == ["shutdown", "discover"]
    assert "Reconnected: old" in out
    assert "Added: new" in out


def test_reload_mcp_still_fails_closed_when_no_layout_has_shutdown(monkeypatch):
    import api.commands as commands

    calls = _mcp_agent_v0236(monkeypatch, shutdown_home=None)
    with pytest.raises(RuntimeError, match="MCP runtime unavailable"):
        commands._run_reload_mcp_command()
    assert calls == []


# ── STT xAI credentials ──────────────────────────────────────────────────────


def _stt_module(provider):
    mod = types.ModuleType("tools.transcription_tools")
    mod.__dict__.update(
        {
            "_load_stt_config": lambda: {"provider": provider},
            "is_stt_enabled": lambda cfg=None: True,
            "_HAS_FASTER_WHISPER": False,
            "_HAS_OPENAI": False,
            "_HAS_MISTRAL": False,
        }
    )
    return mod


@pytest.mark.parametrize("layout", ["pre_v0236", "v0236"])
def test_xai_stt_probe_reads_the_agents_credentials_in_both_layouts(monkeypatch, layout):
    from api.upload import _stt_provider_capability_from_module

    creds = {"api_key": "test-key"}
    resolve = lambda: dict(creds)  # noqa: E731
    if layout == "pre_v0236":
        _install(monkeypatch, "tools.xai_http", resolve_xai_http_credentials=resolve)
        _absent(monkeypatch, "hermes_cli.auth_xai")
    else:
        _absent(monkeypatch, "tools.xai_http")  # removed; no compat name
        _install(monkeypatch, "hermes_cli.auth_xai", resolve_xai_http_credentials=resolve)

    assert _stt_provider_capability_from_module(_stt_module("xai")) == (True, "xai")
    creds.clear()
    assert _stt_provider_capability_from_module(_stt_module("xai")) == (False, "xai")


# ── fresh process: old module names resolve after ``import api.config`` alone ──

_FAKE_COMPAT = '''
"""Stand-in for the Agent's hermes_agent.compat: alias old module names, once installed."""
import importlib
import importlib.abc
import importlib.util
import sys

MOVES = {"tools.async_delegation": "agent.subagents.background"}


class _Alias(importlib.abc.Loader):
    def __init__(self, target):
        self.target = target

    def create_module(self, spec):
        return importlib.import_module(self.target)

    def exec_module(self, module):
        pass


class Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in MOVES:
            return importlib.util.spec_from_loader(fullname, _Alias(MOVES[fullname]))
        return None


def install():
    if not any(isinstance(finder, Finder) for finder in sys.meta_path):
        sys.meta_path.insert(0, Finder())
'''

_FAKE_BACKGROUND = '''
def has_live_for_session(*, origin_ui_session_id):
    return origin_ui_session_id == "live-session"


def restore_undelivered_completions(target_queue):
    target_queue.put({"type": "async_delegation", "restored": True})
    return 1
'''


def _fake_agent(root: Path, layout: str) -> Path:
    agent = root / "hermes-agent"
    files = {"run_agent.py": "class AIAgent:\n    pass\n", "tools/__init__.py": ""}
    if layout == "v0236":
        files.update(
            {
                "hermes_agent/__init__.py": "",
                "hermes_agent/compat/__init__.py": _FAKE_COMPAT,
                "agent/__init__.py": "",
                "agent/subagents/__init__.py": "",
                "agent/subagents/background.py": _FAKE_BACKGROUND,
            }
        )
    else:
        files["tools/async_delegation.py"] = _FAKE_BACKGROUND
    for rel, text in files.items():
        path = agent / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))
    return agent


# Mirrors the server: api.config first, then the WebUI call sites. Editable-install
# finders are dropped so only the agent dir under test can satisfy Agent imports.
_FRESH_PROCESS = '''
import json, queue, sys
sys.meta_path[:] = [f for f in sys.meta_path if "__editable__" not in type(f).__module__]
import api.config
from api.delegation_status import _memory_live_probe
from api import process_event_utils as peu
restored = queue.Queue()
peu._restore_ledger(None, restored)
print(json.dumps({
    "agent_dir": str(api.config._AGENT_DIR),
    "live": _memory_live_probe("live-session"),
    "idle": _memory_live_probe("idle-session"),
    "restored": restored.qsize(),
}))
'''


def _fresh_process(tmp_path: Path, agent_dir: Path, script: str) -> dict:
    home = tmp_path / "home"
    home.mkdir()
    # A minimal explicit env: nothing inherited from the test runner can steer which Agent the child imports.
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", "HOME": str(home),
           "TMPDIR": str(tmp_path)}
    env.update(
        HERMES_HOME=str(home),
        HERMES_BASE_HOME=str(home),
        HERMES_CONFIG_PATH=str(home / "config.yaml"),
        HERMES_WEBUI_STATE_DIR=str(tmp_path / "state"),
        HERMES_WEBUI_TEST_STATE_DIR=str(tmp_path / "state"),
        HERMES_WEBUI_NO_DOTENV="1",
        HERMES_DISABLE_LAZY_INSTALLS="1",
        HERMES_WEBUI_AGENT_DIR=str(agent_dir),
        PYTHONPATH=str(WEBUI_REPO),
        PYTHONDONTWRITEBYTECODE="1",
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(WEBUI_REPO),
        env=env,
        text=True,
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("layout", ["pre_v0236", "v0236"])
def test_async_delegation_call_sites_work_in_a_fresh_process(tmp_path, layout):
    agent_dir = _fake_agent(tmp_path, layout)
    result = _fresh_process(tmp_path, agent_dir, _FRESH_PROCESS)
    assert result == {
        "agent_dir": str(agent_dir.resolve()),
        "live": True,
        "idle": False,
        "restored": 1,
    }


def _installed_agent() -> Path | None:
    from api import config

    return config._AGENT_DIR  # the Agent the suite runs against (None without one)


def test_installed_agent_old_module_names_resolve_after_api_config_alone(tmp_path):
    """The same fresh-process check against the installed Agent (skipped without one)."""
    agent_dir = _installed_agent()
    if agent_dir is None:
        pytest.skip("no Hermes Agent checkout on this machine")
    script = '''
import importlib, json, sys
import api.config
from api.delegation_status import _memory_live_probe
names = {}
for name in ("tools.async_delegation", "tools.mcp_tool", "tools.transcription_tools"):
    try:
        importlib.import_module(name)
        names[name] = "ok"
    except Exception as exc:
        names[name] = f"{type(exc).__name__}: {exc}"
print(json.dumps({"names": names, "live": _memory_live_probe("no-such-session")}))
'''
    result = _fresh_process(tmp_path, agent_dir, script)
    assert result["names"] == dict.fromkeys(
        ("tools.async_delegation", "tools.mcp_tool", "tools.transcription_tools"), "ok"
    )
    assert result["live"] is False  # None would mean the Agent module failed to import
