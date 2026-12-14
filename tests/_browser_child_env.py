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
* Credentials are removed by name: any variable with a ``KEY``, ``TOKEN``,
  ``SECRET``, ``PASSWORD`` or ``CREDENTIALS`` word (``OPENAI_API_KEY``,
  ``ANTHROPIC_TOKEN``, ``CLAUDE_CODE_OAUTH_TOKEN``, ``AWS_SECRET_ACCESS_KEY``,
  ...), plus a short, explicit list of other non-``HERMES_`` variables through
  which the WebUI reads operator data, picks up credentials or imports the
  operator's code (``PYTHONPATH``).
* The state roots, and every location whose unset default would fall back to
  the real home directory, are pinned inside ``state_dir``. So is the home
  directory itself (``HOME`` / ``USERPROFILE``) unless the gate passes
  ``isolate_home=False``.
* The pinned Agent dir gets a ``run_agent.py`` stub unless the gate passes
  ``agent_stub=False``. The server stops Agent discovery at the first dir that
  holds one; without it, discovery goes on to a ``hermes`` launcher on
  ``PATH``, the interpreter and ``$HOME/.hermes/hermes-agent``, and can import
  the operator's installed Agent. A gate's own ``run_agent.py`` is kept.
* ``HERMES_DISABLE_LAZY_INSTALLS=1`` is always set, so an Agent the child does
  find (a gate's own, or one found with ``agent_stub=False``) never installs
  packages. The removal rule above would otherwise drop an operator's own
  ``=1``.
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
# operator services, picks up credentials or imports operator code. Removed,
# never inherited.
# Variables matched by _CREDENTIAL_WORDS below are removed as well.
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
    # api.config appends the Agent dir to sys.path, after PYTHONPATH entries,
    # so an Agent checkout on the operator's PYTHONPATH would win over the stub.
    # A gate that needs PYTHONPATH passes it through ``extra=``.
    "PYTHONPATH",
    # Credential sources the Agent reads without a credential word in the name
    # (api/profiles.py _NON_REGISTRY_AGENT_CREDENTIAL_ENV_NAMES).
    "AZURE_CLIENT_ID",
    "AZURE_TENANT_ID",
    "IDENTITY_ENDPOINT",
    "IDENTITY_HEADER",
    "MSI_ENDPOINT",
    "AWS_PROFILE",
})

# Name words that mark a credential: OPENAI_API_KEY, AZURE_ANTHROPIC_KEY,
# ANTHROPIC_TOKEN, CLAUDE_CODE_OAUTH_TOKEN, AWS_ACCESS_KEY_ID,
# AWS_SECRET_ACCESS_KEY, AZURE_CLIENT_SECRET, AWS_CONTAINER_CREDENTIALS_FULL_URI.
# Whole words only, so TOKENIZERS_PARALLELISM or KEYRING_* pass through.
_CREDENTIAL_WORDS = frozenset({"KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIALS"})

# Path.home() reads HOME on POSIX and USERPROFILE on Windows.
_HOME_VARS = ("HOME", "USERPROFILE")

_AGENT_STUB = '"""Test-only Agent stub written by tests/_browser_child_env.py."""\n'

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
    # Explicit Agent root. browser_child_env() writes a run_agent.py stub here
    # (agent_stub=True) so discovery ends at this dir: without one the server
    # keeps searching (a `hermes` launcher on PATH, the interpreter, then
    # $HOME/.hermes/hermes-agent) and can import the operator's Agent at startup.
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
    if upper in DROPPED_NON_HERMES_VARS:
        return True
    return not _CREDENTIAL_WORDS.isdisjoint(upper.split("_"))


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
    agent_stub: bool = True,
    isolate_home: bool = True,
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

    ``agent_stub`` writes a ``run_agent.py`` stub into the final
    ``HERMES_WEBUI_AGENT_DIR`` unless one is there already; pass ``False`` only
    when the gate puts its own disposable Agent there. ``isolate_home`` points
    ``HOME`` and ``USERPROFILE`` at ``<state_dir>/home``; pass ``False`` to
    inherit them.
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
    if isolate_home:
        env.update({name: os.fspath(state / "home") for name in _HOME_VARS})
    env.update(PINNED_FLAGS)
    env.update(overrides)

    checked = set(PINNED_VARS)
    checked.update(k for k in env if k.upper().startswith("HERMES_") and k.upper().endswith(_PATH_SUFFIXES))
    checked.update(k for k in env if k.upper() in _HOME_VARS and (isolate_home or k in overrides))
    for key in sorted(checked):
        _must_be_inside(state_root, key, env[key])

    if agent_stub:
        agent_dir = Path(env["HERMES_WEBUI_AGENT_DIR"])
        agent_dir.mkdir(parents=True, exist_ok=True)
        stub = agent_dir / "run_agent.py"
        if not stub.exists():
            stub.write_text(_AGENT_STUB, encoding="utf-8")
    return env
