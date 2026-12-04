"""Resolve Hermes Agent names that moved to a sibling module.

Hermes Agent's September 2026 decomposition moved many names out of their
original modules (``tools.approval``, ``tools.mcp_tool``,
``hermes_cli.kanban_db``, ...) into ``<stem>_<topic>`` siblings. The old paths
kept resolving for a while only through PEP 562 ``__getattr__`` pointers that
emit ``HermesPluginCompatWarning`` and are removed on schedule, so WebUI code
must not rely on them. Importing only the new module would instead break Agent
installs that predate the split.

``agent_attr`` is compatibility-only and resolves a moved name in this order:

1. the original module's own namespace -- pre-split Agents, and tests that stub
   the original module in ``sys.modules`` or patch the name onto it;
2. the new home module (or the first of several homes that defines the name)
   -- split Agents, with or without the old-path pointers;
3. plain attribute access on the original object -- non-module test doubles,
   or an Agent whose new home is not importable.

Agent v0.23.6 then moved whole modules into packages (``tools.async_delegation``
-> ``agent.subagents.background``, ``tools.mcp_tool`` -> ``tools.mcp.client``,
...). Its ``hermes_agent.compat`` finder serves the old module names, but only
once something in the process has installed it; ``install_agent_module_aliases``
installs it where WebUI puts the Agent on ``sys.path``, so old names resolve the
same regardless of import order. Names the Agent's finder does not map (a module
folded into a new package without a compat key) still need a second ``home``.
"""

from __future__ import annotations

import importlib
from types import ModuleType
from typing import Any, Sequence

_MISSING = object()


def install_agent_module_aliases() -> bool:
    """Install the Agent's own module-move finder; ``False`` on Agents without one.

    Idempotent (the Agent's ``install()`` keeps a finder already present). The
    Agent installs the same finder itself when any of its old-path shim modules
    is first imported, so this only removes the dependency on import order.
    """
    try:
        from hermes_agent.compat import install
    except ImportError:
        return False  # pre-compat Agent: every old module path is still a real file
    install()
    return True


def _from_homes(homes: Sequence[str], name: str) -> Any:
    """``name`` from the first home that imports and defines it; else the last miss."""
    error: Exception = ImportError(name)
    for home in homes:
        try:
            return getattr(importlib.import_module(home), name)
        except (ImportError, AttributeError) as exc:
            error = exc
    raise error


def agent_attr(
    owner: Any, name: str, home: str | Sequence[str], default: Any = _MISSING
) -> Any:
    """Return ``owner.name`` without going through a removed/deprecated pointer.

    ``owner`` is the original module (or its dotted name); ``home`` is the
    dotted name of the module the Agent moved ``name`` to, or several such names
    tried in order (an Agent that moved it again). Raises
    ``ImportError``/``AttributeError`` like the plain import it replaces, unless
    ``default`` is given.
    """
    homes = (home,) if isinstance(home, str) else tuple(home)
    if isinstance(owner, str):
        try:
            owner = importlib.import_module(owner)
        except ImportError:
            if default is _MISSING:
                return _from_homes(homes, name)
            try:
                return _from_homes(homes, name)
            except (ImportError, AttributeError):
                return default
    if isinstance(owner, ModuleType) and name not in vars(owner):
        try:
            return _from_homes(homes, name)
        except (ImportError, AttributeError):
            pass
    if default is _MISSING:
        return getattr(owner, name)
    return getattr(owner, name, default)
