"""#9778: the #8517 shared-instance guard must find ``claim_instance`` where the Agent's
``MemoryManager`` actually calls it, whatever shape ``agent.memory_manager`` has.

``MemoryManager.initialize_all`` calls ``claim_instance(...)`` by bare name, so the name
is read from the globals of the module that DEFINES ``MemoryManager``:

* older Agents: ``agent/memory_manager.py`` is a module that ``from``-imports
  ``claim_instance`` from ``agent.memory_caller_scope``; the call site is
  ``agent.memory_manager`` itself;
* newer Agents: ``agent/memory_manager/`` is a package whose ``__init__`` re-exports
  only ``MemoryManager``; the class and its ``claim_instance`` import live in
  ``agent.memory_manager.manager``.

Looking ``claim_instance`` up on ``agent.memory_manager`` found nothing on the package
layout, so WebUI reported the seam missing and turned external memory providers off for
every agent whenever it served several profiles. If the package ``__init__`` also
re-exported ``claim_instance``, wrapping that re-export would leave the real call
unguarded.

Each case writes a small stand-in Agent tree under ``tmp_path`` and drives the REAL
WebUI module against it in a child interpreter, so nothing here touches this process's
``sys.modules`` (or whichever Agent is installed). The stand-in ``AIAgent`` builds its
memory the way the Agent does: a ``MemoryManager`` whose ``initialize_all`` claims each
external provider through its own module global, drops a refused one, then initialises
the rest. Its provider plugin hands every agent ONE shared instance, and its own
``claim_instance`` refuses nothing (no multiplexing), exactly the WebUI situation the
#8517 guard exists for.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# ── the stand-in Agent trees ─────────────────────────────────────────────────

_HERMES_CONSTANTS = '''
import contextvars
import os
from pathlib import Path

_override = contextvars.ContextVar("stand_in_home_override", default=None)


def get_hermes_home():
    return Path(_override.get() or os.environ.get("HERMES_HOME") or "/nonexistent-stand-in-home")


def set_hermes_home_override(path):
    return _override.set(str(path))


def reset_hermes_home_override(token):
    _override.reset(token)


def hermes_home_key(home):
    return os.path.normcase(str(Path(str(home)).expanduser().resolve(strict=False)))
'''

_CALLER_SCOPE_WITH_CLAIM = '''
CLAIMS = []


def claim_instance(provider, home, *, manager=None):
    """The Agent's own claim: records every call and, without multiplexing, refuses nothing."""
    CLAIMS.append(str(home))
    return True
'''

_CALLER_SCOPE_WITHOUT_CLAIM = '''
CLAIMS = []
'''

_MANAGER_WITH_CLAIM = '''
import hermes_constants
from agent.memory_caller_scope import claim_instance


class MemoryManager:
    def __init__(self, providers):
        self.providers = list(providers)
        self._bound_scope = None

    def initialize_all(self, session_id, **kwargs):
        home = kwargs["hermes_home"]
        self._bound_scope = {"home_key": hermes_constants.hermes_home_key(home), "hermes_home": home}
        for provider in [p for p in self.providers if p.name != "builtin"]:
            if not claim_instance(provider, home, manager=self):  # this module's global
                self.providers.remove(provider)
        for provider in self.providers:
            provider.initialize(session_id, hermes_home=home)
'''

_MANAGER_WITHOUT_CLAIM = '''
import hermes_constants


class MemoryManager:
    def __init__(self, providers):
        self.providers = list(providers)
        self._bound_scope = None

    def initialize_all(self, session_id, **kwargs):
        home = kwargs["hermes_home"]
        self._bound_scope = {"home_key": hermes_constants.hermes_home_key(home), "hermes_home": home}
        for provider in self.providers:
            provider.initialize(session_id, hermes_home=home)
'''

_RUN_AGENT = '''
import hermes_constants


class SharedProvider:
    name = "shared-stand-in"

    def __init__(self):
        self.homes = []

    def initialize(self, session_id, **kwargs):
        self.homes.append(kwargs["hermes_home"])


SHARED = SharedProvider()  # the plugin hands every agent this one process-wide instance


class AIAgent:
    def __init__(self, session_id=None, skip_memory=False, **kwargs):
        from agent.memory_manager import MemoryManager  # loaded with the first agent, like the real one

        self.session_id = session_id
        self._memory_manager = None
        if not skip_memory:
            manager = MemoryManager([SHARED])
            manager.initialize_all(session_id, hermes_home=str(hermes_constants.get_hermes_home()))
            if manager.providers:
                self._memory_manager = manager
'''

# shape -> (agent.memory_manager is a package, claim_instance exists, the package
# __init__ also re-exports claim_instance)
LAYOUTS = {
    "module": (False, True, False),
    "package": (True, True, False),
    "package_reexporting_claim": (True, True, True),
    "module_without_claim": (False, False, False),
    "package_without_claim": (True, False, False),
}


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")


def _write_layout(root: Path, shape: str) -> Path:
    is_package, has_claim, reexport = LAYOUTS[shape]
    _write(root / "hermes_constants.py", _HERMES_CONSTANTS)
    _write(root / "run_agent.py", _RUN_AGENT)
    _write(root / "agent" / "__init__.py", "")
    _write(root / "agent" / "memory_caller_scope.py",
           _CALLER_SCOPE_WITH_CLAIM if has_claim else _CALLER_SCOPE_WITHOUT_CLAIM)
    manager = _MANAGER_WITH_CLAIM if has_claim else _MANAGER_WITHOUT_CLAIM
    if is_package:
        init = "from agent.memory_manager.manager import MemoryManager\n"
        if reexport:
            init += "from agent.memory_caller_scope import claim_instance\n"
        _write(root / "agent" / "memory_manager" / "__init__.py", init)
        _write(root / "agent" / "memory_manager" / "manager.py", manager)
    else:
        _write(root / "agent" / "memory_manager.py", manager)
    return root


# ── the child: the real WebUI guard against one stand-in tree ─────────────────

_CHILD = r'''
import importlib
import json
import logging
import sys

layout, repo, alpha, beta, other = sys.argv[1:6]
sys.path[:0] = [layout, repo]

import run_agent  # the Agent runtime is loaded: the seam probe may now import memory_manager
import api.memory_profile_scope as scope

warnings = []


class _Collect(logging.Handler):
    def emit(self, record):
        warnings.append(record.getMessage())


scope.logger.addHandler(_Collect(logging.WARNING))
scope.logger.propagate = False

out = {"seam": scope._claim_seam_available()}
mm = sys.modules["agent.memory_manager"]
site = sys.modules[mm.MemoryManager.__module__]
out["call_site"] = site.__name__
out["installed"] = scope.install_shared_provider_instance_guard()
first = getattr(site, "claim_instance", None)
out["call_site_guarded"] = bool(getattr(first, scope._GUARD_MARK, False))
out["installed_again"] = scope.install_shared_provider_instance_guard()
out["same_wrapper_after_second_install"] = getattr(site, "claim_instance", None) is first
out["wraps_a_wrapper"] = bool(getattr(getattr(first, "__wrapped__", None), scope._GUARD_MARK, False))
caller_scope = importlib.import_module("agent.memory_caller_scope")
out["definition_guarded"] = bool(getattr(getattr(caller_scope, "claim_instance", None), scope._GUARD_MARK, False))
out["reexport_guarded"] = (
    mm is not site and bool(getattr(getattr(mm, "claim_instance", None), scope._GUARD_MARK, False))
)

# Several profiles are served: another profile home was already used in this process.
scope._profile_homes_seen.add(scope.profile_home_key(other))
builds = {}
for name, home in (("alpha", alpha), ("beta", beta)):
    agent, cacheable = scope.construct_profile_scoped_agent(
        run_agent.AIAgent, {"session_id": "s-" + name}, profile_home=home, session_id="s-" + name,
    )
    builds[name] = {
        "memory": agent._memory_manager is not None,
        "cacheable": cacheable,
        "status": scope.memory_status_for_agent(agent),
    }
out["builds"] = builds
out["agent_claims"] = list(caller_scope.CLAIMS)
out["initialised_homes"] = list(run_agent.SHARED.homes)
out["warnings"] = warnings
print(json.dumps(out))
'''


def _run_layout(tmp_path: Path, shape: str) -> dict:
    layout = _write_layout(tmp_path / f"agent-{shape}", shape)
    homes = {name: tmp_path / "homes" / name for name in ("alpha", "beta", "other")}
    for home in homes.values():
        home.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    env["HOME"] = str(tmp_path / "home")
    env["HERMES_HOME"] = str(homes["other"])
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", _CHILD, str(layout), str(REPO_ROOT),
         str(homes["alpha"]), str(homes["beta"]), str(homes["other"])],
        capture_output=True, text=True, timeout=120, cwd=str(tmp_path), env=env,
    )
    assert proc.returncode == 0, f"child failed ({proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    result["homes"] = {name: str(home) for name, home in homes.items()}
    return result


@pytest.fixture(scope="module")
def run_layout(tmp_path_factory):
    """One child run per layout shape, shared by every test of that shape."""
    results: dict = {}

    def run(shape: str) -> dict:
        if shape not in results:
            results[shape] = _run_layout(tmp_path_factory.mktemp(f"issue9778-{shape}"), shape)
        return results[shape]

    return run


SEAM_LAYOUTS = ("module", "package", "package_reexporting_claim")
NO_SEAM_LAYOUTS = ("module_without_claim", "package_without_claim")
EXPECTED_CALL_SITE = {
    "module": "agent.memory_manager",
    "package": "agent.memory_manager.manager",
    "package_reexporting_claim": "agent.memory_manager.manager",
    "module_without_claim": "agent.memory_manager",
    "package_without_claim": "agent.memory_manager.manager",
}
OK = {"state": "ok"}
OFF_SHARED = {"state": "off", "reason": "provider_shared_instance", "scope": "external"}
OFF_NO_CLAIM = {"state": "off", "reason": "agent_no_instance_claim", "scope": "external"}


@pytest.mark.parametrize("shape", SEAM_LAYOUTS)
def test_the_claim_seam_is_found_at_the_memory_manager_call_site(run_layout, shape):
    out = run_layout(shape)
    assert out["call_site"] == EXPECTED_CALL_SITE[shape]
    assert out["seam"] is True
    assert out["installed"] is True
    assert out["call_site_guarded"] is True  # the module whose global the call reads


@pytest.mark.parametrize("shape", SEAM_LAYOUTS)
def test_the_guard_wraps_only_the_call_site_and_only_once(run_layout, shape):
    out = run_layout(shape)
    assert out["installed_again"] is True
    assert out["same_wrapper_after_second_install"] is True
    assert out["wraps_a_wrapper"] is False
    # Neither the definition nor a package re-export is wrapped: a later ``from`` import
    # of a wrapped function would be wrapped a second time.
    assert out["definition_guarded"] is False
    assert out["reexport_guarded"] is False


@pytest.mark.parametrize("shape", SEAM_LAYOUTS)
def test_a_shared_instance_stays_with_the_first_profile_and_external_memory_stays_on(run_layout, shape):
    """Several profiles served: the first profile keeps external memory, the guard refuses
    the shared instance to the second one inside the Agent's own claim path, before the
    Agent's claim (which refuses nothing here) or ``initialize`` see that profile."""
    out = run_layout(shape)
    alpha = out["homes"]["alpha"]
    assert out["builds"]["alpha"] == {"memory": True, "cacheable": True, "status": OK}
    assert out["builds"]["beta"] == {"memory": False, "cacheable": True, "status": OFF_SHARED}
    assert out["agent_claims"] == [alpha]
    assert out["initialised_homes"] == [alpha]  # never re-pointed at beta
    assert not [w for w in out["warnings"] if "claim_instance seam was not found" in w]


@pytest.mark.parametrize("shape", NO_SEAM_LAYOUTS)
def test_an_agent_without_the_seam_still_fails_closed(run_layout, shape):
    out = run_layout(shape)
    assert out["call_site"] == EXPECTED_CALL_SITE[shape]
    assert out["seam"] is False
    assert out["installed"] is False and out["installed_again"] is False
    assert out["call_site_guarded"] is False
    for name in ("alpha", "beta"):
        assert out["builds"][name] == {"memory": False, "cacheable": True, "status": OFF_NO_CLAIM}
    assert out["initialised_homes"] == []  # no external provider is initialised at all


@pytest.mark.parametrize("shape", NO_SEAM_LAYOUTS)
def test_the_no_seam_warning_says_the_seam_was_not_found(run_layout, shape):
    out = run_layout(shape)
    assert [w for w in out["warnings"] if "claim_instance seam was not found" in w]
    assert not [w for w in out["warnings"] if "no claim_instance; older than" in w]


# ── an unknown call site fails closed (in process, stand-in module only) ─────


def test_a_memory_manager_defined_in_an_unloaded_module_counts_as_no_seam(monkeypatch, caplog):
    """When the module that defines ``MemoryManager`` cannot be found, a ``claim_instance``
    re-exported by ``agent.memory_manager`` proves nothing about the real call, so the
    seam is reported missing and nothing is wrapped (fail closed)."""
    import api.memory_profile_scope as scope  # noqa: PLC0415

    monkeypatch.setattr(scope, "_logged_once", set())
    unloaded = "agent.memory_manager.issue9778_not_loaded"
    monkeypatch.delitem(sys.modules, unloaded, raising=False)

    def claim_instance(provider, home, *, manager=None):
        return True

    mm = types.ModuleType("agent.memory_manager")
    mm.MemoryManager = type("MemoryManager", (), {"__module__": unloaded})
    mm.claim_instance = claim_instance
    monkeypatch.setitem(sys.modules, "agent.memory_manager", mm)
    caplog.set_level(logging.WARNING, logger=scope.logger.name)

    assert scope._claim_call_site(mm) is None
    assert scope._claim_seam_available() is False
    assert scope.install_shared_provider_instance_guard() is False
    assert mm.claim_instance is claim_instance
    assert [r for r in caplog.records if "claim_instance seam was not found" in r.getMessage()]
