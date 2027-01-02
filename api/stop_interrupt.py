"""WebUI-owned compatibility adapter for explicit agent stop requests.

The Stop button and the server-side settle drain must interrupt a running
Agent on both cancellation paths (``_cancel_stream_impl`` direct path and the
deferred apply loop in ``cancel_stream``). The messaging gateway reaches the
same behaviour through ``agent.interrupt_compat.request_hard_interrupt``, but
importing that module from the Agent installation is unsafe here: a WebUI
running against an older Agent (or with no Agent checkout importable at all,
e.g. the test environment) raises ImportError, and a bare
``except Exception`` around that import would silently cancel the stream while
the running Agent received neither a hard nor a soft interrupt.

This module is the WebUI-owned fallback the review asked for: it keeps the
exact dispatch semantics of ``agent/interrupt_compat.py`` (static attribute
lookup so a dynamic ``__getattr__`` proxy is not mistaken for the new ABI,
signature-aware argument passing) but depends on nothing outside the standard
library, so the interrupt can always be delivered.

Semantics mirrored from hermes-agent ``agent/interrupt_compat.py``:
new agents expose ``hard_interrupt(message=None)``; third-party agents and
older agents/test doubles may only expose ``interrupt(message=None)`` and must
not receive keyword arguments they do not know. A callable whose signature
shows no positional parameter is still called with no arguments rather than
raising ``TypeError`` into the cancel flow.
"""

from __future__ import annotations

import inspect
from typing import Any


def _accepts_keyword(callable_obj: Any, name: str) -> bool:
    """Return whether a callable explicitly supports a keyword argument."""
    try:
        parameters = inspect.signature(callable_obj).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        p.kind is inspect.Parameter.VAR_KEYWORD
        or (p.name == name and p.kind is not inspect.Parameter.POSITIONAL_ONLY)
        for p in parameters
    )


def _accepts_message(callable_obj: Any) -> bool:
    """Whether a callable has a positional parameter (or ``*args``) to put ``message`` in; an
    unreadable signature is assumed to."""
    try:
        parameters = inspect.signature(callable_obj).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(
        p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
        for p in parameters
    )


def request_hard_interrupt(
    agent: Any,
    message: str | None = None,
    *,
    tool_reason: str | None = None,
) -> bool:
    """Request an explicit stop, preferring the hard ABI and falling back to the legacy one.

    Returns ``True`` when an interrupt was delivered through either callable,
    ``False`` only when the agent exposes neither ``hard_interrupt`` nor
    ``interrupt``. Never imports from the Agent installation, so it works on
    older installations and on bare test hosts.
    """
    # Static lookup first: a dynamic ``__getattr__`` proxy (unspecced MagicMock,
    # RPC facade) must not be treated as genuinely implementing the new ABI.
    try:
        inspect.getattr_static(agent, "hard_interrupt")
    except AttributeError:
        interrupt = None
    else:
        interrupt = getattr(agent, "hard_interrupt", None)
    if not callable(interrupt):
        interrupt = getattr(agent, "interrupt", None)
    if not callable(interrupt):
        return False
    kwargs: dict[str, Any] = {}
    if tool_reason is not None and _accepts_keyword(interrupt, "tool_reason"):
        kwargs["tool_reason"] = tool_reason
    if message is None or not _accepts_message(interrupt):
        interrupt(**kwargs)
    else:
        interrupt(message, **kwargs)
    return True
