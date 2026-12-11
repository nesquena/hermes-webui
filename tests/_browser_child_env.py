"""The one place a browser gate builds the environment for its child WebUI.

Every ``tests/browser_*.py`` gate that boots a real ``server.py`` (directly or
through ``browser_conversation_lifecycle._start_webui_server``) must build the
child's environment with :func:`browser_child_env`. Starting from a plain
``os.environ.copy()`` lets whatever the invoking shell exports reach the
server, and the WebUI honours many path overrides from the environment
(``HERMES_CONFIG_PATH``, ``HERMES_WEBUI_SETTINGS_FILE``, ``HERMES_HOME``, ...).
A gate that inherits them reads, and a settings or onboarding flow could
write, files outside its disposable state directory.

Policy:

* Every inherited ``HERMES_*`` variable is removed. The allow-list below is
  deliberately empty, so the state/home/config/settings overrides, the
  ``HERMES_CONFIG__*`` / ``HERMES_EXTENSION_CONFIG__*`` prefixes and any
  override added to the server later are all covered without this file
  having to know their names.
* A short, explicit list of non-``HERMES_`` variables through which the
  WebUI reads operator data or credentials is removed too.
* The state roots, and every location whose unset default would fall back to
  the real home directory, are pinned inside ``state_dir``.
* ``HERMES_DISABLE_LAZY_INSTALLS=1`` is always set: a gate whose pinned Agent
  dir is empty can still find an Agent under ``$HOME`` (see ``PINNED_VARS``),
  and the child must never install packages into it. The removal rule above
  would otherwise drop an operator's own ``=1``.
* Every path-like ``HERMES_*`` value in the result (pinned or supplied via
  ``extra``) must resolve inside ``state_dir``; anything else raises.
* Everything else (``PATH``, ``LANG``, ``TMPDIR``, proxy and Playwright
  variables, ...) passes through unchanged.

``tests/test_browser_child_env_isolation.py`` covers this module and guards
that every server-launching browser gate uses it.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from pathlib import Path

__all__ = [
    "INHERITED_HERMES_ALLOWLIST",
    "DROPPED_NON_HERMES_VARS",
    "PINNED_VARS",
    "PINNED_FLAGS",
    "browser_child_env",
]

# Inherited HERMES_* variables that may reach the child. Deliberately EMPTY:
#   * HERMES_WEBUI_PYTHON - the gates launch server.py with sys.executable, so
#     the variable would only steer Agent discovery toward the operator's
#     install;
#   * HERMES_WEBUI_AGENT_DIR - pinned below inside state_dir, so an inherited
#     value can never point the gate at the operator's Agent checkout;
#   * HERMES_WEBUI_TEST_* - pytest-harness knobs; a gate pins what it needs.
# No browser gate or CI workflow relies on an inherited HERMES_* value. A gate
# that genuinely needs one must pass it explicitly through ``extra=``.
INHERITED_HERMES_ALLOWLIST: frozenset[str] = frozenset()

# Non-HERMES_ variables through which the WebUI reads operator data, reaches
# operator services or picks up credentials. Removed, never inherited.
DROPPED_NON_HERMES_VARS: frozenset[str] = frozenset({
    "API_SERVER_KEY",          # Gateway API credential
    "VOICE_TOOLS_OPENAI_KEY",  # voice provider credential
    "JOPLIN_TOKEN",            # external notes credential
    "JOPLIN_URL",              # external notes service
    "WIKI_PATH",               # operator wiki directory
    "MEDIA_ALLOWED_ROOTS",     # widens which operator paths /api/media serves
    "TERMINAL_CWD",            # operator working directory for terminals
    "GATEWAY_HEALTH_URL",      # operator Gateway endpoint
    "CODEX_HOME",              # re-pinned inside state_dir below
})

# Provider credentials (OPENAI_API_KEY, ...). Every gate stripped these already.
_DROPPED_SUFFIXES = ("_API_KEY",)

# Variables always present in the result, resolved inside ``state_dir``.
# HERMES_CONFIG_PATH is intentionally NOT pinned: unset, the server derives
# config.yaml from the active profile under the pinned HERMES_HOME, which is
# the default product mode. Pinning it would switch every gate into the
# authoritative-override mode (different profile config resolution). It is
# still removed when inherited, and a gate may set it via ``extra=``.
PINNED_VARS: tuple[str, ...] = (
    "HERMES_HOME",
    "HERMES_BASE_HOME",
    "HERMES_WEBUI_STATE_DIR",
    "HERMES_WEBUI_SETTINGS_FILE",  # == the server default <STATE_DIR>/settings.json
    # Explicit Agent root. Note: when the dir holds no run_agent.py the server
    # keeps searching (a `hermes` launcher on PATH, then $HOME/.hermes/hermes-agent,
    # since HOME is inherited) and can import the operator's Agent at startup.
    # Gates that must stay Agent-free write a run_agent.py stub there, as the
    # lifecycle gates do; PINNED_FLAGS keeps any Agent it finds from lazy-installing.
    "HERMES_WEBUI_AGENT_DIR",
    "HERMES_WEBUI_DEFAULT_WORKSPACE",  # unset default: ~/workspace (created if missing)
    "HERMES_WEBUI_PLUGINS_DIR",  # unset default: ~/.hermes/plugins
    "HERMES_WEBUI_CLAUDE_PROJECTS_DIR",  # unset default: ~/.claude/projects
    "CODEX_HOME",  # unset default: ~/.codex
)

# Non-path values always set in the result (after the inherited HERMES_*
# removal, before ``extra``). HERMES_DISABLE_LAZY_INSTALLS stops a discovered
# Agent from installing packages into its own venv while a gate runs (the
# early exit in hermes_cli/venv_sync.py). A gate may still override it via
# ``extra=``.
PINNED_FLAGS: dict[str, str] = {"HERMES_DISABLE_LAZY_INSTALLS": "1"}

_PATH_SUFFIXES = ("_HOME", "_DIR", "_PATH", "_FILE")


def _is_dropped(key: str) -> bool:
    upper = key.upper()  # environment keys are case-insensitive on Windows
    if upper.startswith("HERMES_"):
        return upper not in INHERITED_HERMES_ALLOWLIST
    return upper in DROPPED_NON_HERMES_VARS or upper.endswith(_DROPPED_SUFFIXES)


def _as_env_value(key: str, value: object) -> str:
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    if isinstance(value, str):
        return value
    raise TypeError(f"browser_child_env: {key} must be str or path-like, got {type(value).__name__}")


def _must_be_inside(state_root: Path, key: str, value: str) -> None:
    resolved = Path(value).expanduser().resolve()
    if resolved != state_root and state_root not in resolved.parents:
        raise ValueError(
            f"browser_child_env: {key} must stay inside the disposable state dir "
            f"{state_root}, got {resolved}"
        )


def browser_child_env(
    state_dir: str | os.PathLike[str],
    *,
    extra: Mapping[str, str | os.PathLike[str]] | None = None,
    inherit: Iterable[str] | None = None,
) -> dict[str, str]:
    """Return an isolated environment for a browser gate's child server.

    ``state_dir`` is the gate's disposable directory; every pinned path lives
    under it. ``extra`` holds the gate's own settings (port, flags, its
    preferred state layout) and is applied last; when it moves
    ``HERMES_HOME`` or ``HERMES_WEBUI_STATE_DIR``, ``HERMES_BASE_HOME`` and
    ``HERMES_WEBUI_SETTINGS_FILE`` follow unless ``extra`` sets them too.
    ``inherit`` restricts the inherited variables to the given names (the
    removal rules above still apply); by default all of ``os.environ`` is the
    base. ``os.environ`` itself is never modified.
    """
    state = Path(os.fspath(state_dir))
    state_root = state.expanduser().resolve()
    overrides = {k: _as_env_value(k, v) for k, v in (extra or {}).items()}

    if inherit is None:
        base = dict(os.environ)
    else:
        base = {k: os.environ[k] for k in inherit if k in os.environ}
    env = {k: v for k, v in base.items() if not _is_dropped(k)}

    hermes_home = overrides.get("HERMES_HOME") or os.fspath(state / "hermes-home")
    webui_state = overrides.get("HERMES_WEBUI_STATE_DIR") or os.fspath(state / "webui-state")
    env.update({
        "HERMES_HOME": hermes_home,
        "HERMES_BASE_HOME": hermes_home,
        "HERMES_WEBUI_STATE_DIR": webui_state,
        "HERMES_WEBUI_SETTINGS_FILE": os.fspath(Path(webui_state) / "settings.json"),
        "HERMES_WEBUI_AGENT_DIR": os.fspath(state / "no-agent"),
        "HERMES_WEBUI_DEFAULT_WORKSPACE": os.fspath(state / "workspace"),
        "HERMES_WEBUI_PLUGINS_DIR": os.fspath(state / "plugins"),
        "HERMES_WEBUI_CLAUDE_PROJECTS_DIR": os.fspath(state / "claude-projects"),
        "CODEX_HOME": os.fspath(state / "codex-home"),
    })
    env.update(PINNED_FLAGS)
    env.update(overrides)

    checked = set(PINNED_VARS)
    checked.update(k for k in env if k.upper().startswith("HERMES_") and k.upper().endswith(_PATH_SUFFIXES))
    checked.update(k for k in overrides if k.upper() == "HOME")
    for key in sorted(checked):
        _must_be_inside(state_root, key, env[key])
    return env
