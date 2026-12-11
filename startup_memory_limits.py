"""Cap glibc malloc arenas when the WebUI server starts (#9052).

glibc gives every thread that contends on an arena lock a new arena, up to
8 x cores, and never unmaps them. A long-lived threaded server (one handler
thread per connection, plus background workers) fills every slot, and each
arena keeps its own free pages, so resident memory creeps up. Python object
allocations mostly run under the GIL, so a small cap made no measurable
throughput difference on the server's own request load (#9052). Native code
that allocates from many threads at once outside the GIL can be slower with
few arenas; ``HERMES_WEBUI_MALLOC_ARENA_MAX`` raises or disables the cap.

The cap is applied in-process with ``mallopt(M_ARENA_MAX)`` rather than by
exporting ``MALLOC_ARENA_MAX``, so exec'd children (terminal commands, MCP
servers, builds) keep glibc's default. A forked child shares this process's
allocator state until it execs.

This is a WebUI-owned equivalent of the Hermes Agent's
``hermes_cli.resource_limits.apply_malloc_arena_max``; it does not import the
Agent, because WebUI must work with older Agents and the Agent is not
discovered yet when ``server.py`` calls this.

Standard library only. Importing this module starts no thread and touches no
WebUI state, so ``server.py`` can call it before any other WebUI import. It
lives next to ``managed_agent_startup.py`` rather than under ``api/`` for the
same reason: no ``api.*`` module may load before the Agent's bootstrap (#8529).
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import sys
from collections.abc import Mapping
from typing import Any

logger = logging.getLogger(__name__)

ENV_KNOB = "HERMES_WEBUI_MALLOC_ARENA_MAX"
DEFAULT_ARENA_MAX = 2
_M_ARENA_MAX = -8  # glibc <malloc.h> mallopt parameter
_C_INT_MAX = 2**31 - 1
_DISABLED = frozenset({"0", "off", "false"})
_EXEC_ENVIRON = "/proc/self/environ"  # exec-time env block; only the arena keys are read
_TUNABLE = "glibc.malloc.arena_max"
# The tunable's environment alias. glibc reads it only as a variable of its
# own; written as a GLIBC_TUNABLES item it is ignored (no cap), so such an item
# is no arena setting: WebUI warns about it and still applies its own cap.
_ALIAS = "MALLOC_ARENA_MAX"
_PLAIN_POSITIVE = re.compile(r"[1-9][0-9]*")  # ASCII digits, no sign, blank or leading zero
_NOT_PLAIN = "not a plain positive integer"
_UNSET: Any = object()


def _glibc_malloc() -> Any | None:
    """This process's libc when it is Linux glibc with ``mallopt``, else ``None``."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None)
        if hasattr(libc, "gnu_get_libc_version") and hasattr(libc, "mallopt"):
            return libc
    except Exception:  # musl/odd builds: no glibc, nothing to do
        pass
    return None


def _tunable_setting(tunables: str) -> tuple[str, str, str | None] | None:
    """The arena setting in a ``GLIBC_TUNABLES`` string, or ``None`` when it has
    none: ``(name, value, problem)`` as ``_arena_settings`` describes.

    An arena item is one named ``glibc.malloc.arena_max`` with a non-blank
    value. The string is well-formed when every ``:``-separated item is
    ``name=value`` with a non-empty name and a single ``=``; a trailing colon,
    a bare name or a second ``=`` is not.
    """
    items = [item.partition("=") for item in tunables.split(":")]
    arena = [(name, value) for name, sep, value in items if sep and name == _TUNABLE and value.strip()]
    if not arena:
        return None
    for name, value in arena:
        if not _PLAIN_POSITIVE.fullmatch(value):
            return f"GLIBC_TUNABLES {name}", value, _NOT_PLAIN
    name, value = arena[-1]
    if not all(key and sep and "=" not in rest for key, sep, rest in items):
        return f"GLIBC_TUNABLES {name}", value, "in a malformed GLIBC_TUNABLES string"
    return f"GLIBC_TUNABLES {name}", value, None


def _ignored_alias_items(tunables: str) -> list[str]:
    """Non-blank values of ``MALLOC_ARENA_MAX`` items in a ``GLIBC_TUNABLES`` string (glibc ignores them)."""
    items = [item.partition("=") for item in tunables.split(":")]
    return [value for name, sep, value in items if sep and name == _ALIAS and value.strip()]


def _arena_settings(env: Mapping[str, str]) -> list[tuple[str, str, str | None]]:
    """The operator's arena settings in *env*, each as ``(name, value, problem)``.

    A ``GLIBC_TUNABLES`` arena item comes first, because glibc gives the
    tunable precedence over ``MALLOC_ARENA_MAX``; then a non-blank
    ``MALLOC_ARENA_MAX``. A blank value (empty or whitespace only) is no
    setting. *problem* is ``None`` when the value is a plain positive integer
    and, for the tunable, the item and the whole string are well-formed;
    otherwise it says what is wrong with the text. Whether glibc applied a
    malformed value is not worked out here: it may have set no cap.
    """
    settings = []
    tunable = _tunable_setting(env.get("GLIBC_TUNABLES") or "")
    if tunable is not None:
        settings.append(tunable)
    value = env.get("MALLOC_ARENA_MAX") or ""
    if value.strip():
        settings.append(("MALLOC_ARENA_MAX", value, None if _PLAIN_POSITIVE.fullmatch(value) else _NOT_PLAIN))
    return settings


def _launch_environ() -> dict[str, str] | None:
    """The arena keys of the environment this process was exec'd with, or ``None``.

    That is what glibc read at startup. ``/proc/self/environ`` keeps the
    exec-time block; ``os.environ`` (and ``posix.environ``, the same dict on
    POSIX) also holds values set in-process later, which glibc never saw.
    Only ``MALLOC_ARENA_MAX`` and ``GLIBC_TUNABLES`` are kept; nothing else
    from the block is retained or logged. A raw ``execve`` can pass a variable
    twice; the first entry that is an arena setting is kept, so a duplicate
    without one (blank, or a ``GLIBC_TUNABLES`` string with no arena item)
    cannot hide a setting. That needs a readable launch block: when it can't
    be read (``None``), ``os.environ`` holds only the first entry, which may
    hide a later one.
    """
    try:
        with open(_EXEC_ENVIRON, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    wanted = {b"MALLOC_ARENA_MAX", b"GLIBC_TUNABLES"}
    found: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        name, sep, value = entry.partition(b"=")
        key = os.fsdecode(name)
        if sep and name in wanted and not _arena_settings({key: found.get(key, "")}):
            found[key] = os.fsdecode(value)
    return found


def _positive_c_int(value: str) -> int | None:
    text = value.strip()
    if not (text.isascii() and text.isdigit()):
        return None
    try:
        number = int(text)
    except ValueError:  # beyond Python's int-string digit limit: far past any C int
        return None
    return number if 0 < number <= _C_INT_MAX else None


def _shown(value: str) -> str:
    return repr(value[:40])


def _decide(environ: Mapping[str, str], launch_environ: Mapping[str, str] | None) -> tuple[int | None, str]:
    """``(cap, source)`` to apply, or ``(None, reason)`` when nothing should be applied."""
    source = environ if launch_environ is None else launch_environ
    launched = _arena_settings(source)
    settings = launched or _arena_settings(environ)
    for value in _ignored_alias_items(source.get("GLIBC_TUNABLES") or ""):
        _log(logging.WARNING, f"malloc arena cap: GLIBC_TUNABLES item {_ALIAS}={_shown(value)} is not a glibc "
                              f"tunable, so glibc ignores it; set {_ALIAS} as its own variable or use {_TUNABLE}")
    for name, value, problem in settings:
        if problem is not None:
            _log(logging.WARNING, f"malloc arena cap: {name}={_shown(value)} is {problem} and may set no cap; "
                                  "WebUI does not override an operator's arena setting")
    if launched:
        shown = " and ".join(f"{name}={_shown(value)}" for name, value, _ in launched)
        return None, f"operator set {shown} at launch; left to glibc"
    if settings:
        name, value, problem = settings[0]
        if problem is not None:
            return None, f"operator set {name}={_shown(value)} after launch; {problem}"
        cap = _positive_c_int(value)
        if cap is None:
            return None, f"operator set {name}={_shown(value)} after launch; above mallopt's int range"
        return cap, f"{name} set after launch"
    knob = (environ.get(ENV_KNOB) or "").strip()
    if knob.lower() in _DISABLED:
        return None, f"disabled by {ENV_KNOB}={_shown(knob)}"
    if knob:
        cap = _positive_c_int(knob)
        if cap is not None:
            return cap, ENV_KNOB
        logger.debug("Ignoring invalid %s=%s; using the default %d", ENV_KNOB, _shown(knob), DEFAULT_ARENA_MAX)
    return DEFAULT_ARENA_MAX, "default"


def _log(level: int, message: str) -> None:
    """One log line. WebUI configures no logging handlers, so an INFO record
    would be dropped by ``logging.lastResort`` (WARNING+); then write INFO and
    WARNING lines to stderr, which the launchers redirect into the WebUI log.
    A DEBUG line goes only through logging."""
    try:
        if logger.isEnabledFor(level) and logger.hasHandlers():
            logger.log(level, message)
        elif level >= logging.INFO:
            sys.stderr.write(f"[memory] {logging.getLevelName(level)} {message}\n")
            sys.stderr.flush()
    except Exception:
        pass


def apply_startup_arena_cap(
    *,
    environ: Mapping[str, str] | None = None,
    launch_environ: Mapping[str, str] | None = _UNSET,
    libc: Any = _UNSET,
) -> bool:
    """Cap glibc malloc arenas for this process; ``True`` only when ``mallopt`` succeeded.

    Call before the process starts any thread: arenas that exist never go
    away, and glibc latches its limit once a thread asks for an arena.

    * Non-Linux or non-glibc (musl, macOS, Windows): nothing (debug log).
    * An arena setting in the exec-time environment is the operator's and
      wins, whatever its value: nothing is applied. That is a non-blank
      ``MALLOC_ARENA_MAX``, or a ``GLIBC_TUNABLES`` item named
      ``glibc.malloc.arena_max`` with a non-blank value. (A
      ``MALLOC_ARENA_MAX`` item inside ``GLIBC_TUNABLES`` is ignored by
      glibc, so it is no setting: it gets a warning and the default cap.)
      When the value is not a plain positive integer (``4``, but not
      ``0``, ``-1``, ``abc``, ``010`` or a value with blanks around it), or
      the ``GLIBC_TUNABLES`` string is malformed, glibc may have set no cap
      from it, so one warning per setting says so. The module does not try
      to tell whether glibc applied it.
    * A setting only in ``os.environ`` (set after exec, so glibc never read
      it) is applied when well-formed and within a C int; a malformed one
      gets the same warning and nothing is applied.
    * Otherwise ``HERMES_WEBUI_MALLOC_ARENA_MAX``: a positive int sets the
      cap, ``0``/``off``/``false`` disables it, anything else is ignored
      (debug log) in favour of the default cap of 2.

    Never exports ``MALLOC_ARENA_MAX``, so children keep glibc's default.
    The keyword arguments exist for tests. Never raises.
    """
    applied = False
    level = logging.INFO
    try:
        if libc is _UNSET:
            libc = _glibc_malloc()
        if libc is None:
            # Every macOS/Windows/musl start lands here: not worth an INFO line.
            level, message = logging.DEBUG, "malloc arena cap not applied: not Linux glibc"
        else:
            env = os.environ if environ is None else environ
            launch = _launch_environ() if launch_environ is _UNSET else launch_environ
            cap, why = _decide(env, launch)
            if cap is None:
                message = f"malloc arena cap not applied: {why}"
            else:
                try:
                    applied = bool(libc.mallopt(_M_ARENA_MAX, cap))
                except Exception:
                    logger.debug("mallopt(M_ARENA_MAX, %d) raised", cap, exc_info=True)
                if applied:
                    message = f"malloc arena cap applied: M_ARENA_MAX={cap} ({why})"
                else:
                    message = f"malloc arena cap not applied: mallopt(M_ARENA_MAX, {cap}) failed ({why})"
    except Exception:
        logger.debug("Could not cap malloc arenas", exc_info=True)
        applied, level, message = False, logging.INFO, "malloc arena cap not applied: unexpected error"
    _log(level, message)
    return applied


__all__ = ["DEFAULT_ARENA_MAX", "ENV_KNOB", "apply_startup_arena_cap"]
