"""
Hermes Web UI -- Profile state management.
Wraps hermes_cli.profiles to provide profile switching for the web UI.

The web UI maintains a process-level "active profile" that determines which
HERMES_HOME directory is used for config, skills, memory, cron, and API keys.
Profile switches update os.environ['HERMES_HOME'] and monkey-patch module-level
cached paths in hermes-agent modules (skills_tool, skill_manager_tool,
cron/jobs) that snapshot HERMES_HOME at import time.
"""
import collections
import contextlib
import copy
import inspect
import json
import logging
import os
import re
import shutil
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from api import yaml_compat as yaml

from api.paths import _atomic_write_text
from api.session_events import publish_session_list_changed

logger = logging.getLogger(__name__)

# ── Constants (match hermes_cli.profiles upstream) ─────────────────────────
_PROFILE_ID_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')
_PROFILE_DIRS = [
    'memories', 'sessions', 'skills', 'skins',
    'logs', 'plans', 'workspace', 'cron',
]
_CLONE_CONFIG_FILES = ['config.yaml', '.env', 'SOUL.md']

# ── Snapshot startup env before profile init / dotenv reload mutates it ───────
# _is_isolated_profile_mode() needs startup HERMES_HOME, not the value after
# init_profile_state() rewrites it. The opt-in flag is also an operator-level
# startup control: a pinned profile's .env may be loaded into live os.environ
# later, but must not be able to change whether the process is isolated.
_INITIAL_HERMES_HOME = os.getenv('HERMES_HOME', '').strip()
# Launcher/deployment env before any profile .env is applied (init_profile_state
# runs after this import). A root-profile read layers the root .env over this
# instead of the live os.environ, which holds the switched-to profile's .env.
_INITIAL_PROCESS_ENV = dict(os.environ)


def _read_dotenv_values(env_path, _raise_errors: bool = False) -> dict[str, str]:
    """KEY=VALUE pairs of a .env file as the launchers read it (``export`` prefix and quotes stripped); {} on error.

    With ``_raise_errors`` the READ failure is re-raised instead of collapsed to
    ``{}``, so #9024 round 8 callers can tell an unreadable ``.env`` (fail
    closed) from a genuinely empty/absent one (valid ``{}``).
    """
    values: dict[str, str] = {}
    try:
        text = Path(env_path).expanduser().read_text(encoding="utf-8")
    except Exception:
        if _raise_errors:
            raise
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        if key.startswith('export '):
            key = key[len('export '):].strip()
        value = value.strip().strip('"').strip("'")
        if key and value:
            values[key] = value
    return values


_LAUNCHER_DOUBLE_QUOTED = re.compile(r'^"((?:[^"\\]|\\.)*)"(\s*#.*)?\s*$')
_LAUNCHER_SINGLE_QUOTED = re.compile(r"^'([^']*)'(\s*#.*)?\s*$")
_LAUNCHER_ESCAPES = {'n': '\n', 'r': '\r', 't': '\t', '"': '"', '\\': '\\'}


def _launcher_dotenv_values(env_path) -> dict[str, str]:
    """A .env file's values as ctl.sh's ``_apply_env_file_safely`` exports them; {} on error.

    Double-quoted values decode ``\\n \\r \\t \\" \\\\`` (other escapes stay as written), single-quoted
    values are literal, and an unquoted value ends at its first whitespace-then-``#``. The Agent's
    ``.env`` reader decodes fewer escapes, so by-value provenance checks against both readings."""
    values: dict[str, str] = {}
    try:
        text = Path(env_path).expanduser().read_text(encoding="utf-8")
    except Exception:
        return values
    for line in text.splitlines():
        line = line.lstrip()
        if not line or line.startswith('#'):
            continue
        if re.match(r'export\s+', line):
            line = re.sub(r'^export\s+', '', line)
        if '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = re.sub(r'\s', '', key)
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) or key in ('UID', 'GID', 'EUID', 'EGID', 'PPID'):
            continue
        value = value.lstrip()
        if m := _LAUNCHER_DOUBLE_QUOTED.match(value):
            # ctl.sh decodes through awk inside $(...), which drops trailing newlines.
            value = re.sub(r'\\(.)', lambda e: _LAUNCHER_ESCAPES.get(e.group(1), e.group(0)), m.group(1)).rstrip('\n')
        elif m := _LAUNCHER_SINGLE_QUOTED.match(value):
            value = m.group(1)
        else:
            value = re.split(r'\s#', value, maxsplit=1)[0].rstrip()
        values[key] = value
    return values


def _strip_literal_inline_comment(value: str) -> str:
    """Drop a ``# ...`` comment after a value: a quoted value ends at its closing quote (backslash-aware
    inside double quotes), an unquoted one at its first whitespace-then-``#``."""
    value = value.strip()
    if not value:
        return value
    quote = value[0]
    if quote in ("'", '"'):
        i = 1
        while i < len(value):
            ch = value[i]
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                return value[:i + 1] if value[i + 1:].lstrip().startswith("#") else value
            i += 1
        return value  # unterminated quote: left as written
    return re.split(r"\s+#", value, maxsplit=1)[0].strip()


def _parse_literal_env_value(raw_value: str) -> str:
    """A bare, ``'single'`` or ``"double"`` value; inside double quotes only ``\\"`` and ``\\\\`` are
    unescaped, so ``\\t`` and ``\\n`` stay two characters, as a shell keeps them."""
    value = raw_value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        quoted = value[1:-1]
        parsed: list[str] = []
        i = 0
        while i < len(quoted):
            escaped = quoted[i] == "\\" and quoted[i + 1:i + 2] in ('"', "\\")
            parsed.append(quoted[i + 1] if escaped else quoted[i])
            i += 2 if escaped else 1
        return "".join(parsed)
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1]
    return value


def _shell_sourced_dotenv_values(env_path) -> dict[str, str]:
    """A .env file's values with double-quoted escapes kept literal, the way a shell's ``set -a; . file``
    exports the lines Hermes writes; {} when the file can't be read.

    Up to v0.23.5 the Agent's ``load_env_file`` read files exactly this way, and WebUI's launch-env provenance
    (``operator_env()``, the root launch env) was built and tested against it. Since v0.23.6 that reader decodes
    ``\\t``/``\\n`` inside double quotes like python-dotenv, which a shell does not, so a shell-sourced value
    stopped matching. This is a frozen copy of the earlier tokenizer, so the check no longer depends on the
    installed Agent: ``export`` prefix, full-line and inline ``#`` comments, ``'single'`` literal,
    ``"double"`` with only ``\\"`` and ``\\\\`` unescaped. It is deliberately not a shell parser:
    multi-line quotes, ``;`` lists, expansions and commands read as they always did. Bytes decode the way
    ``os.environ`` does (``os.fsdecode``), so a value with an invalid UTF-8 byte still matches its export."""
    try:
        raw = Path(env_path).expanduser().read_bytes()
    except Exception:
        return {}
    raw = raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw
    try:
        text = os.fsdecode(raw)
    except Exception:
        text = raw.decode("latin-1")
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and key:
            values[key] = _parse_literal_env_value(_strip_literal_inline_comment(value))
    return values


# The launch home's .env as it was at startup. Shell launchers (ctl.sh) source $HERMES_HOME/.env before Python
# starts, so for a NAMED profile home those values sit in os.environ looking like launcher exports; this snapshot
# is the provenance record that tells them apart (#8432).
_INITIAL_HERMES_HOME_DOTENV = _read_dotenv_values(Path(_INITIAL_HERMES_HOME) / '.env') if _INITIAL_HERMES_HOME else {}
# The same file as ctl.sh exported it (escapes decoded, inline comment dropped), and as a shell exported it after
# `set -a; . file` (inline comment dropped, double-quoted \t \n \r kept literal); the Agent's reading is recorded
# at startup by _named_launch_home_readings().
_INITIAL_HERMES_HOME_LAUNCHER_DOTENV = (
    _launcher_dotenv_values(Path(_INITIAL_HERMES_HOME) / '.env') if _INITIAL_HERMES_HOME else {})
_INITIAL_HERMES_HOME_SHELL_DOTENV = (
    _shell_sourced_dotenv_values(Path(_INITIAL_HERMES_HOME) / '.env') if _INITIAL_HERMES_HOME else {})
_NAMED_LAUNCH_HOME_AGENT_READINGS: dict[str, dict[str, str]] = {}
_INITIAL_ISOLATED_PROFILE_OPT_IN = os.getenv('HERMES_WEBUI_ISOLATED_PROFILE', '').strip().lower()
_ISOLATED_SYMLINK_WARNING_EMITTED = False
_ISOLATED_PROFILE_SHAPE_WITHOUT_OPT_IN_WARNING_EMITTED = False
_ISOLATED_PROFILE_TRUTHY_VALUES = frozenset({'1', 'true', 'yes', 'on'})

# ── Module state ────────────────────────────────────────────────────────────
_active_profile = 'default'
_profile_lock = threading.Lock()
_loaded_profile_env_keys: set[str] = set()

# Keys currently owned in os.environ by a held-open profile env MIRROR
# (#9024 review round 3): profile_env_for_background_worker and the streaming
# turn write the profile's .env/runtime values into process env (snapshot +
# restore under api.streaming._ENV_LOCK) without going through
# _reload_dotenv, so _loaded_profile_env_keys alone cannot prove a live
# value's provenance. A counted set because scopes may hold overlapping keys;
# every mutation runs under the writer's env lock, so the counters are
# race-free.
_WORKER_OWNED_ENV_KEYS: collections.Counter = collections.Counter()

# (key, value) pairs the singleton dotenv writer (#8432) currently owns in
# os.environ; tracked separately so a profile switch can drop exactly its
# pairs from _PROFILE_ENV_VALUES.
_DOTENV_OWNED_ENV_VALUES: set = set()

# (key, value) pairs a profile-owned env writer has written, with a count per
# live writer (#9024 review round 4). Pair-level on top of the key-level set
# so restore can tell a value still owned by a LIVE writer (restore it; the
# checker keeps ignoring it) from anything else.
_PROFILE_ENV_VALUES: collections.Counter = collections.Counter()

# The pre-writer value each key carried before the FIRST profile-owned env
# writer displaced it (#9024 review round 5): the genuine launcher/operator
# baseline, possibly ``None`` (absent). The outermost writer records it under
# the writer's env lock; the last writer to leave the key restores it. This is
# what keeps a real launcher override alive across overlapping worker/streaming
# scopes that exit in FIFO order, while a writer's dead value still never
# survives as fake launcher authority (absent baseline stays absent).
_PROFILE_ENV_BASELINE: dict = {}

# Keys a still-open scope has SCRUBBED from os.environ without writing a
# replacement (#9024 review round 8). A counted set because overlapping scopes
# may scrub the same key. While a scrub count is live, that scope's removal is
# the live decision for the key: another writer's FIFO exit must not restore
# its own snapshot over the scrubber's removal (that would resurrect the
# scrubbed credential into the scrubbing scope's body). The scrubber's own
# exit takes the normal baseline/snapshot path.
_PROFILE_ENV_SCRUBBED_KEYS: collections.Counter = collections.Counter()

# Per-thread open-scope ordering for profile_env_for_background_worker's
# thread-local env channel (#9024 review round 4). ``stack`` holds one opaque
# token per still-open scope on the current thread; ``base`` holds the thread
# state the OUTERMOST open displaced, restored when the stack empties.
_WORKER_ENV_SCOPE_STACK = threading.local()


def profile_env_writer_owns(key, value=None) -> bool:
    """True when the given (default: live) value under *key* was written by a
    PROFILE-owned env writer — ``_reload_dotenv``, the background-worker
    mirror, or the streaming-turn mirror — rather than by the launcher
    (#9024 review rounds 3-4).
    """
    if value is None:
        value = os.environ.get(key)
    if key in _loaded_profile_env_keys or key in _WORKER_OWNED_ENV_KEYS:
        return True
    return value is not None and (key, value) in _PROFILE_ENV_VALUES


def _profile_env_key_owned(key) -> bool:
    """True when ANY profile-owned writer (dotenv or a mirror) still owns *key*."""
    return key in _loaded_profile_env_keys or key in _WORKER_OWNED_ENV_KEYS


def note_profile_env_mirror(env: dict, scrub_only=()) -> None:
    """Count *env*'s keys and (key, value) pairs as profile-writer-owned.

    Call under the writer's env lock BEFORE writing *env* into os.environ.
    For keys this writer is the first to claim, the pre-write live value is
    recorded as the launcher baseline :func:`restore_profile_env_snapshot`
    returns to when the last writer leaves the key.

    *scrub_only* names keys this scope will REMOVE from os.environ without
    writing a replacement (the worker CM scrubs another profile's secret the
    scope's own ``safe_runtime_env`` does not supply, #9024 review round 8).
    They get the same key-level ownership and baseline capture so an
    overlapping scrub can never resurrect an exited writer's value: the last
    scope to leave the key restores the ORIGINAL launcher baseline, never the
    snapshot of the writer whose value the scrub removed.
    """
    for key in tuple(env) + tuple(scrub_only):
        if not _profile_env_key_owned(key) and key not in _PROFILE_ENV_BASELINE:
            _PROFILE_ENV_BASELINE[key] = os.environ.get(key)
    _WORKER_OWNED_ENV_KEYS.update(env.keys())
    _WORKER_OWNED_ENV_KEYS.update(scrub_only)
    _PROFILE_ENV_SCRUBBED_KEYS.update(scrub_only)
    _PROFILE_ENV_VALUES.update(env.items())


def drop_profile_env_mirror(env: dict, scrub_only=()) -> None:
    """Decrement a writer's mirror counts — its scope is exiting.

    Call under the writer's env lock BEFORE restoring the snapshot.
    *scrub_only* must repeat the same keys passed to
    :func:`note_profile_env_mirror` for this scope (#9024 review round 8).
    """
    for key in tuple(env) + tuple(scrub_only):
        remaining = _WORKER_OWNED_ENV_KEYS.get(key, 0) - 1
        if remaining > 0:
            _WORKER_OWNED_ENV_KEYS[key] = remaining
        else:
            _WORKER_OWNED_ENV_KEYS.pop(key, None)
    for key in tuple(scrub_only):
        remaining = _PROFILE_ENV_SCRUBBED_KEYS.get(key, 0) - 1
        if remaining > 0:
            _PROFILE_ENV_SCRUBBED_KEYS[key] = remaining
        else:
            _PROFILE_ENV_SCRUBBED_KEYS.pop(key, None)
    for pair in env.items():
        remaining = _PROFILE_ENV_VALUES.get(pair, 0) - 1
        if remaining > 0:
            _PROFILE_ENV_VALUES[pair] = remaining
        else:
            _PROFILE_ENV_VALUES.pop(pair, None)


def restore_profile_env_snapshot(old_values: dict) -> None:
    """Provenance-correct restore of a profile env mirror's snapshot.

    Call under the writer's env lock, AFTER :func:`drop_profile_env_mirror`
    for the exiting writer. Per key:

    - A writer still owns the key → restore the snapshot value (``None``
      restores as absent). The live writer's values keep deciding, and the
      checker keeps ignoring them.
    - No writer owns the key anymore and a launcher baseline exists → restore
      the baseline: the genuine launcher/operator value the FIRST writer
      displaced (#9024 review round 5). A FIFO exit therefore returns the real
      launcher override instead of deleting it, and a baseline of ``None``
      keeps the no-launcher protection (a dead writer's value never survives
      as fake launcher authority). The baseline entry is consumed.
    - No writer, no baseline (the pre-writer value came from the dotenv
      writer's own key set) → plain snapshot restore.
    - A still-open scrubber holds the key (#9024 review round 8) → keep it
      absent: the scrubber's removal is the live decision, and the exiting
      writer's snapshot must not resurrect the scrubbed credential.
    """
    for key, old_value in old_values.items():
        if not _profile_env_key_owned(key) and key in _PROFILE_ENV_BASELINE:
            baseline = _PROFILE_ENV_BASELINE.pop(key)
            if baseline is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = baseline
        elif _PROFILE_ENV_SCRUBBED_KEYS.get(key, 0) > 0:
            # A still-open scope scrubbed this key (#9024 review round 8): its
            # removal is the live decision for the key, so this exiting
            # writer's snapshot must not resurrect the scrubbed value into the
            # scrubbing scope's body. The scrubber's own exit takes the
            # baseline path above.
            os.environ.pop(key, None)
        elif old_value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = old_value


def claim_profile_env_write(env: dict) -> None:
    """Claim keys a profile-scoped ``.env`` writer wrote into ``os.environ``.

    Provider setup (``_write_env_file``) writes a credential into the active
    profile's ``.env`` and into ``os.environ`` BEFORE ``_reload_dotenv()``
    claims the key. Without this claim the loader's baseline capture read the
    just-written credential as the launcher's value, so releasing the key
    after a profile switch restored it — the credential outlived the profile
    that owned it (#9024 review round 13).

    The key is recorded as dotenv-owned, so the loader keeps the pre-save
    value as the baseline (and a worker/stream exit while the key is live
    restores its snapshot, not the baseline). Call under
    ``api.streaming._ENV_LOCK``, BEFORE writing the process env.
    """
    for raw_key, raw_value in (env or {}).items():
        key = str(raw_key)
        if key in _PROTECTED_ENV_KEYS:
            # The dotenv loader never claims these (#4589); a baseline nobody
            # releases would outlive the write.
            continue
        value = str(raw_value)
        if not _profile_env_key_owned(key) and key not in _PROFILE_ENV_BASELINE:
            _PROFILE_ENV_BASELINE[key] = os.environ.get(key)
        _loaded_profile_env_keys.add(key)
        pair = (key, value)
        if pair not in _DOTENV_OWNED_ENV_VALUES:
            _DOTENV_OWNED_ENV_VALUES.add(pair)
            _PROFILE_ENV_VALUES[pair] += 1


# Thread-local profile context: set per-request by server.py, cleared after.
# Enables per-client profile isolation (issue #798) — each HTTP request thread
# reads its own profile from the hermes_profile cookie instead of the
# process-global _active_profile.
_tls = threading.local()

# Home of the profile this process serves as its own (set by init_profile_state).
# Streaming turns mirror their profile into os.environ['HERMES_HOME'], so the live
# env var is not a stable identity; see _pin_process_profile_home().
_PROCESS_PROFILE_HOME: Optional[str] = None

_SKILLS_TOOL_MODULE = "tools.skills_tool"
_SKILL_HOME_MODULES = (_SKILLS_TOOL_MODULE, "tools.skill_manager_tool")
_SKILL_HOME_MODULE_PATCH_LOCK = threading.RLock()
# Module globals through which an Agent skill module keeps its own skills-dir state.
_SKILL_HOME_OWN_STATE_ATTRS = ("HERMES_HOME", "SKILLS_DIR", "_SKILLS_DIR_AT_IMPORT")


def snapshot_skill_home_modules() -> dict[str, dict[str, object]]:
    """Snapshot imported skill-module path globals before a temporary patch."""
    snapshot: dict[str, dict[str, object]] = {}
    for module_name in _SKILL_HOME_MODULES:
        module = sys.modules.get(module_name)
        if module is None:
            snapshot[module_name] = {"module_present": False}
            continue
        snapshot[module_name] = {
            "module_present": True,
            "has_HERMES_HOME": hasattr(module, "HERMES_HOME"),
            "HERMES_HOME": getattr(module, "HERMES_HOME", None),
            "has_SKILLS_DIR": hasattr(module, "SKILLS_DIR"),
            "SKILLS_DIR": getattr(module, "SKILLS_DIR", None),
        }
    return snapshot


def _skill_module_shares_skills_tool_resolver(module, skills_tool) -> bool:
    """True when *module* has no skills-dir state of its own and resolves through skills_tool.

    Agents with upstream 17b953d8b7cd dropped ``HERMES_HOME``, ``SKILLS_DIR``,
    ``_SKILLS_DIR_AT_IMPORT`` and ``_skills_dir()`` from tools.skill_manager_tool,
    which now imports ``tools.skills_tool._skills_dir``. Such a module is exactly as
    dynamic as skills_tool, whose own globals the caller still checks. Any other
    shape (a stray global, or a ``_skills_dir`` that is a different function) is
    not recognised, so callers keep the legacy whole-turn lock.
    """
    if skills_tool is None or module is skills_tool:
        return False
    if any(hasattr(module, attr) for attr in _SKILL_HOME_OWN_STATE_ATTRS):
        return False
    shared_resolver = getattr(skills_tool, '_skills_dir', None)
    return callable(shared_resolver) and getattr(module, '_skills_dir', None) is shared_resolver


def _skill_module_skills_dir_unpatched(module_name: str, module) -> bool:
    """True when *module*'s ``SKILLS_DIR`` still equals its ``_SKILLS_DIR_AT_IMPORT``."""
    if not hasattr(module, 'SKILLS_DIR'):
        logger.debug("Skill capability check: %s missing SKILLS_DIR", module_name)
        return False

    if not hasattr(module, '_SKILLS_DIR_AT_IMPORT'):
        logger.debug("Skill capability check: %s missing _SKILLS_DIR_AT_IMPORT", module_name)
        return False

    try:
        current_skills_dir = Path(module.SKILLS_DIR).expanduser()
        import_skills_dir = Path(module._SKILLS_DIR_AT_IMPORT).expanduser()
    except Exception:
        logger.debug(
            "Skill capability check: %s has invalid SKILLS_DIR or _SKILLS_DIR_AT_IMPORT",
            module_name,
            exc_info=True,
        )
        return False

    if current_skills_dir != import_skills_dir:
        logger.debug(
            "Skill capability check: %s.SKILLS_DIR %r does not match imported baseline %r",
            module_name,
            current_skills_dir,
            import_skills_dir,
        )
        return False
    return True


def _skill_modules_support_profile_home(profile_home: Path) -> bool:
    """Return ``True`` when both skill modules resolve to this profile home.

    A module qualifies when its ``SKILLS_DIR`` still equals its
    ``_SKILLS_DIR_AT_IMPORT`` (so ``_skills_dir()`` follows the live home), or when
    it shares skills_tool's resolver and carries none of those globals itself.
    tools.skills_tool is always held to the first rule.
    """
    expected_dir = (Path(profile_home) / 'skills').expanduser()
    skills_tool = sys.modules.get(_SKILLS_TOOL_MODULE)

    for module_name in _SKILL_HOME_MODULES:
        module = sys.modules.get(module_name)
        if module is None:
            logger.debug("Skill capability check: %s not pre-imported in sys.modules", module_name)
            return False

        if _skill_module_shares_skills_tool_resolver(module, skills_tool):
            # Dynamic exactly when skills_tool is, so skills_tool must pass the SKILLS_DIR rule.
            if not _skill_module_skills_dir_unpatched(_SKILLS_TOOL_MODULE, skills_tool):
                return False
        elif not _skill_module_skills_dir_unpatched(module_name, module):
            return False

        skills_dir = getattr(module, '_skills_dir', None)
        if not callable(skills_dir):
            logger.debug("Skill capability check: %s._skills_dir is not callable", module_name)
            return False

        try:
            resolved = Path(skills_dir()).expanduser()
        except Exception:
            logger.debug(
                "Skill capability check: %s._skills_dir() failed",
                module_name,
                exc_info=True,
            )
            return False

        if resolved != expected_dir:
            logger.debug(
                "Skill capability check: %s resolves %r instead of %r",
                module_name,
                str(resolved),
                str(expected_dir),
            )
            return False

    return True


def patch_skill_home_modules(home: Path) -> None:
    """Patch imported skill modules that cache HERMES_HOME at import time.

    Only globals a module already defines are rebound. A skill_manager_tool that
    resolves through tools.skills_tool has none; creating them would give it
    skills-dir state nothing reads and stop it matching that shape.
    """
    for module_name in _SKILL_HOME_MODULES:
        module = sys.modules.get(module_name)
        if module is None:
            continue
        for attr, value in (("HERMES_HOME", home), ("SKILLS_DIR", home / "skills")):
            if not hasattr(module, attr):
                continue
            try:
                setattr(module, attr, value)
            except AttributeError:
                logger.debug("Failed to patch %s.%s", module_name, attr)


def restore_skill_home_modules(snapshot: dict[str, dict[str, object]]) -> None:
    """Restore skill-module globals captured by snapshot_skill_home_modules()."""
    for module_name, values in snapshot.items():
        module = sys.modules.get(module_name)
        if not values.get("module_present"):
            if module is not None:
                sys.modules.pop(module_name, None)
                parent_name, _, child_name = module_name.rpartition(".")
                parent = sys.modules.get(parent_name)
                if parent is not None:
                    try:
                        delattr(parent, child_name)
                    except AttributeError:
                        pass
            continue
        if module is None:
            continue
        for attr in ("HERMES_HOME", "SKILLS_DIR"):
            has_attr = bool(values.get(f"has_{attr}"))
            try:
                if has_attr:
                    setattr(module, attr, values.get(attr))
                else:
                    try:
                        delattr(module, attr)
                    except AttributeError:
                        pass
            except AttributeError:
                logger.debug("Failed to restore %s.%s", module_name, attr)


def _unwrap_profile_home_to_base(home: Path) -> Path:
    """Return the base Hermes home when *home* is already a named profile dir."""
    if home.parent.name == 'profiles':
        return home.parent.parent
    return home


# Env keys a pinned profile's .env may NOT override via _reload_dotenv() — these
# are operator/deployment-level postures, not per-profile toggles. Letting a
# profile .env set HERMES_WEBUI_ISOLATED_PROFILE=0 would let a contained user
# escape isolation (#4589).
_PROTECTED_ENV_KEYS = frozenset({
    'HERMES_WEBUI_ISOLATED_PROFILE',
    # Where the Agent reads the executing tree's install stamp (its pm/paths.py
    # install_root()). docker_init decides at boot whether a mounted Agent would
    # relaunch from that stamp (#8593); a profile .env moving it would change the
    # answer for the next in-app update restart, which skips docker_init (#8594).
    'HERMES_INSTALL_ROOT',
    # Server-wide sidebar window; a profile .env must not widen the per-request query.
    'HERMES_WEBUI_VISIBLE_SESSION_LIMIT',
    # #7656 round-3: HERMES_WEBUI_MAX_SESSION_RESOLVE is a process-wide resource
    # cap (controls the BoundedSemaphore that gates full-transcript resolves).
    # A profile's .env is per-profile by design; allowing it to set a
    # server-wide limit (and a first-load-wins asymmetry) would let a
    # single profile drag the rest into a tighter or looser posture than
    # the operator intended. Same shape as the isolated-profile key: only
    # the operator/launcher env at startup can set it.
    'HERMES_WEBUI_MAX_SESSION_RESOLVE',
    # Hermes Agent launch-only key (hermes_constants.LAUNCH_ONLY_ENV_KEYS): the
    # administrator-managed scope directory is chosen once per process. A profile
    # .env must never redirect it for every thread through a worker or turn mirror
    # or a reload (the Agent's own .env readers drop it too).
    'HERMES_MANAGED_DIR',
})


def _isolated_profile_opt_in() -> bool:
    """Return True only when isolated single-profile mode is EXPLICITLY enabled.
    Isolated mode is an intentional multi-user deployment posture (each user is
    pinned to one profile and cross-profile operations are rejected). It must be
    opted into with ``HERMES_WEBUI_ISOLATED_PROFILE`` — it is NEVER inferred from
    the ``HERMES_HOME`` shape alone, because a normal single-user who runs under a
    named profile produces the byte-identical ``*/profiles/<name>`` shape (the
    Hermes Agent launcher exports ``HERMES_HOME=~/.hermes/profiles/<name>`` for any
    active named profile). Keying isolation off the shape alone therefore breaks
    profile switching for ordinary single-user deployments (#4586).

    Accepts the usual truthy values; default (unset/empty/falsey) is OFF.

    Security: this reads the startup snapshot, not live ``os.environ``. A pinned
    profile's ``.env`` is loaded after import, so live env can be profile-owned;
    the opt-in must remain the operator/launcher posture captured at process
    start (#4590). ``_reload_dotenv()`` and the runtime env paths still filter the
    key as defense-in-depth, but detection does not depend on that filtering.
    """
    return _INITIAL_ISOLATED_PROFILE_OPT_IN in _ISOLATED_PROFILE_TRUTHY_VALUES


def _warn_if_profile_shape_without_isolated_opt_in() -> None:
    """Log once when HERMES_HOME looks pinned but startup opt-in is absent."""
    global _ISOLATED_PROFILE_SHAPE_WITHOUT_OPT_IN_WARNING_EMITTED
    if _ISOLATED_PROFILE_SHAPE_WITHOUT_OPT_IN_WARNING_EMITTED:
        return
    hermes_home = _INITIAL_HERMES_HOME
    if not hermes_home:
        return
    p = Path(hermes_home).expanduser()
    if p.parent.name != 'profiles' or not p.name:
        return
    logger.warning(
        "HERMES_HOME points at a profile directory (%s), but "
        "HERMES_WEBUI_ISOLATED_PROFILE was not enabled at startup; isolated "
        "profile mode stays off and normal multi-profile switching remains enabled.",
        p,
    )
    _ISOLATED_PROFILE_SHAPE_WITHOUT_OPT_IN_WARNING_EMITTED = True


def _is_isolated_profile_mode() -> bool:
    """Detect isolated single-profile mode.

    Returns True only when BOTH conditions hold:
      1. ``HERMES_WEBUI_ISOLATED_PROFILE`` is explicitly enabled (the PRIMARY
         gate — see _isolated_profile_opt_in), AND
      2. HERMES_HOME at startup points at a concrete profile subdirectory
         (e.g., ~/.hermes/profiles/user1) rather than the base home.

    Why the explicit flag is required (#4586 regression fix): the
    ``*/profiles/<name>`` shape alone CANNOT distinguish an intentional
    multi-user isolation deployment from an ordinary single-user running under a
    named profile — the Hermes Agent launcher sets
    ``HERMES_HOME=~/.hermes/profiles/<name>`` for any active named profile, so the
    two cases are byte-identical at the env-var level. Inferring isolation from
    the shape alone (the v0.51.528 behaviour from #2698) wrongly pinned ordinary
    single-user deployments to one profile and disabled profile switching. The
    multi-user wrapper that genuinely wants isolation now sets the explicit flag;
    everyone else is never caught. The shape stays as a secondary requirement so
    a stray flag without a profile-shaped HERMES_HOME does not engage isolation.

    Uses _INITIAL_HERMES_HOME (snapshotted at import time) to detect the shape,
    not the current os.environ value. init_profile_state() overwrites HERMES_HOME
    at startup, which would disable detection if we read it here.
    """
    # PRIMARY gate: explicit startup opt-in. Default OFF → a normal named-profile
    # launch is never treated as isolated, so profile switching keeps working
    # (#4586). Read the snapshot, not live os.environ, so profile .env reloads
    # cannot silently flip the deployment posture (#4590).
    if not _isolated_profile_opt_in():
        _warn_if_profile_shape_without_isolated_opt_in()
        return False

    hermes_home = _INITIAL_HERMES_HOME
    if not hermes_home:
        return False

    p = Path(hermes_home).expanduser()
    # SECONDARY requirement: HERMES_HOME must look like ~/.hermes/profiles/<name>
    # i.e., parent dir is named 'profiles' and grandparent exists.
    if p.parent.name == 'profiles' and p.parent.parent.exists():
        return True
    if p.is_symlink():
        global _ISOLATED_SYMLINK_WARNING_EMITTED
        if not _ISOLATED_SYMLINK_WARNING_EMITTED:
            logger.warning(
                "HERMES_WEBUI_ISOLATED_PROFILE is set but HERMES_HOME %s does not "
                "literally match */profiles/<name>; isolated profile mode stays off "
                "unless the literal profile path is used.",
                p,
            )
            _ISOLATED_SYMLINK_WARNING_EMITTED = True
    return False


def _isolated_profile_name() -> str:
    """Return the profile directory name from _INITIAL_HERMES_HOME."""
    return Path(_INITIAL_HERMES_HOME).expanduser().name


def _resolve_base_hermes_home() -> Path:
    """Return the BASE ~/.hermes directory — the root that contains profiles/.

    This is intentionally distinct from HERMES_HOME, which tracks the *active
    profile's* home and changes on every profile switch.  The base dir must
    always point to the top-level .hermes regardless of which profile is active.

    Resolution order:
      1. HERMES_BASE_HOME env var (set explicitly, highest priority)
      2. HERMES_HOME env var — but only if it does NOT look like a profile subdir
         (i.e. its parent is not named 'profiles').  This handles test isolation
         where HERMES_HOME is set to an isolated test state dir.
      3. ~/.hermes (always-correct default)

    The bug this prevents: if HERMES_HOME has already been mutated to
    /home/user/.hermes/profiles/webui (by init_profile_state at startup),
    reading it here would make _DEFAULT_HERMES_HOME point to that subdir,
    causing switch_profile('webui') to look for
    /home/user/.hermes/profiles/webui/profiles/webui — which doesn't exist.

    HERMES_BASE_HOME normally points at the base home already, but isolated
    single-profile WebUI deployments can provide /base/profiles/<name> there as
    well.  Normalize both env vars through the same helper so active-profile
    and per-request resolution share one base-root contract (#749).
    """
    # Explicit override for tests or unusual setups
    base_override = os.getenv('HERMES_BASE_HOME', '').strip()
    if base_override:
        return _unwrap_profile_home_to_base(Path(base_override).expanduser())

    hermes_home = os.getenv('HERMES_HOME', '').strip()
    if hermes_home:
        p = Path(hermes_home).expanduser()
        # If HERMES_HOME points to a profiles/ subdir, walk up two levels to the base
        return _unwrap_profile_home_to_base(p)

    # Platform default. On Windows this includes the #2905 migration-safety
    # fallback (prefer the populated legacy %USERPROFILE%\.hermes over an
    # empty %LOCALAPPDATA%\hermes). Import the shared path helper directly
    # instead of importing api.config here; api.config imports profiles during
    # startup, so going through config creates a partial-module circular import
    # when api.profiles is imported first.
    from api.paths import _platform_default_hermes_home

    return _platform_default_hermes_home()

_DEFAULT_HERMES_HOME = _resolve_base_hermes_home()


def _read_active_profile_file() -> str:
    """Read the sticky active profile from ~/.hermes/active_profile."""
    ap_file = _DEFAULT_HERMES_HOME / 'active_profile'
    if ap_file.exists():
        try:
            name = ap_file.read_text(encoding="utf-8").strip()
            if name:
                return name
        except Exception:
            logger.debug("Failed to read active profile file")
    return 'default'


# ── Public API ──────────────────────────────────────────────────────────────

# ── Root-profile resolution (#1612) ────────────────────────────────────────
#
# Hermes Agent allows the root/default profile (~/.hermes itself) to have a
# display name other than the legacy literal 'default'.  When that happens,
# WebUI must NOT resolve the display name as ~/.hermes/profiles/<name> — that
# directory doesn't exist, and every site that does `if name == 'default':`
# will fall through to the wrong filesystem path.
#
# `_is_root_profile(name)` answers "does this name resolve to ~/.hermes?" and
# is the canonical replacement for scattered `if name == 'default':` checks
# in switch_profile, get_active_hermes_home, _validate_profile_name, etc.
#
# Cost note: list_profiles_api() shells out via hermes_cli (non-trivial), so
# we memoize the lookup. The cache is invalidated whenever profiles are
# created, deleted, renamed, or cloned — i.e. on every mutation site we
# control.
_root_profile_name_cache: set[str] = {'default'}
_root_profile_name_cache_lock = threading.Lock()
_root_profile_name_cache_loaded = False


def _root_profile_names_snapshot() -> set[str] | None:
    with _root_profile_name_cache_lock:
        return {str(name) for name in _root_profile_name_cache} if _root_profile_name_cache_loaded else None


def _invalidate_root_profile_cache() -> None:
    """Drop the memoized root-profile-name set.

    Called whenever profile metadata might have changed: create, clone,
    delete, rename. The next _is_root_profile() call repopulates from
    list_profiles_api().
    """
    global _root_profile_name_cache_loaded
    with _root_profile_name_cache_lock:
        _root_profile_name_cache.clear()
        _root_profile_name_cache.add('default')
        _root_profile_name_cache_loaded = False


def _is_root_profile(name: str) -> bool:
    """True if *name* resolves to the Hermes Agent root profile (~/.hermes).

    Matches the legacy 'default' alias plus any name where list_profiles_api()
    reports is_default=True. Memoized; call _invalidate_root_profile_cache()
    after mutating profile metadata.
    """
    global _root_profile_name_cache_loaded
    if not name:
        return False
    if name == 'default':
        return True
    with _root_profile_name_cache_lock:
        if _root_profile_name_cache_loaded:
            return name in _root_profile_name_cache
    # Cache miss — populate from list_profiles_api(). Done outside the lock to
    # avoid holding it across a hermes_cli subprocess call.
    try:
        infos = list_profiles_api()
    except Exception:
        logger.debug("Failed to list profiles for root-profile lookup", exc_info=True)
        return False
    with _root_profile_name_cache_lock:
        _root_profile_name_cache.clear()
        _root_profile_name_cache.add('default')
        for p in infos:
            try:
                if p.get('is_default') and p.get('name'):
                    _root_profile_name_cache.add(p['name'])
            except (AttributeError, TypeError):
                continue
        _root_profile_name_cache_loaded = True
        return name in _root_profile_name_cache


def _profiles_match(row_profile, active_profile) -> bool:
    """Return True if a session/project row's profile matches the active profile.

    Treats both the literal alias 'default' and any renamed-root display name
    (per _is_root_profile) as equivalent, so legacy rows tagged 'default'
    still surface when the user has renamed the root profile to e.g. 'kinni',
    and vice versa.

    A row with no profile (`None` or empty string) is treated as belonging to
    the root profile — that's the convention used by the legacy backfill at
    api/models.py::all_sessions, and matches the default seen in
    `static/sessions.js` (`S.activeProfile||'default'`).

    Originally lived in api/routes.py; relocated here so both routes.py and
    out-of-process consumers (mcp_server.py) can import the canonical helper
    instead of duplicating the body. See #1614 for the visibility model.
    """
    row = row_profile or 'default'
    active = active_profile or 'default'
    if row == active:
        return True
    # Cross-alias the renamed root.
    if _is_root_profile(row) and _is_root_profile(active):
        return True
    return False


def get_active_profile_name() -> str:
    """Return the currently active profile name.

    Priority:
      1. Isolated-profile deployment name from the configured HERMES_HOME path
      2. Thread-local (set per-request from hermes_profile cookie) — issue #798
      3. Process-level default (_active_profile)
    """
    if _is_isolated_profile_mode():
        return _isolated_profile_name()
    tls_name = getattr(_tls, 'profile', None)
    if tls_name is not None:
        return tls_name
    return _active_profile


def set_request_profile(name: str) -> None:
    """Set the per-request profile context for this thread.

    Called by server.py at the start of each request when a hermes_profile
    cookie is present.  Always paired with clear_request_profile() in a
    finally block so the thread-local is released after the request.
    """
    _tls.profile = name


def clear_request_profile() -> None:
    """Clear the per-request profile context for this thread.

    Called by server.py in the finally block of do_GET / do_POST.
    Safe to call even if set_request_profile() was never called.
    """
    _tls.profile = None


def _resolve_profile_home_for_name(name: str) -> Path:
    """Resolve a logical profile name to its Hermes home path.

    Root/default aliases resolve to _DEFAULT_HERMES_HOME.  Valid named profiles
    resolve to _DEFAULT_HERMES_HOME/profiles/<name> even when the directory has
    not been created yet; the agent layer may create it on first use.  Invalid
    names fall back to the base home so traversal-shaped cookie values cannot
    influence filesystem paths.
    """
    # In isolated mode, every logical profile lookup clamps to the configured
    # startup HERMES_HOME so callers cannot resolve a foreign profile path.
    if _is_isolated_profile_mode():
        isolated_name = _isolated_profile_name()
        isolated_home = Path(_INITIAL_HERMES_HOME).expanduser()
        if name and not _profiles_match(name, isolated_name):
            logger.warning(
                "Ignoring profile lookup %r in isolated profile mode; using pinned profile %r",
                name, isolated_name,
            )
        return isolated_home
    if not name or _is_root_profile(name):
        return _DEFAULT_HERMES_HOME
    if not _PROFILE_ID_RE.fullmatch(name):
        return _DEFAULT_HERMES_HOME
    return _resolve_named_profile_home(name)


def get_active_hermes_home() -> Path:
    """Return the HERMES_HOME path for the currently active profile.

    Uses get_active_profile_name() so per-request TLS context (issue #798)
    is respected, not just the process-level global.
    """
    if _is_isolated_profile_mode():
        return Path(_INITIAL_HERMES_HOME).expanduser()
    return _resolve_profile_home_for_name(get_active_profile_name())



# ── Cron-call profile isolation (issue: Scheduled jobs ignored active profile) ─
# `cron.jobs` reads HERMES_HOME from os.environ (process-global) at function-
# call time. That bypasses our per-request thread-local profile, so the
# `/api/crons*` endpoints always returned the process-default profile's jobs.
# This context manager swaps HERMES_HOME (and the cached module-level constants
# in cron.jobs) for the duration of a cron call, serialized by a lock so
# concurrent requests from different profiles don't race on the global env var.
#
# Thread-safety note on os.environ mutation:
# CPython's os.environ assignment is GIL-protected at the bytecode level, but
# multi-step read-modify-write sequences (snapshot prev → assign new → restore
# on exit) are NOT atomic without explicit serialization. The _cron_env_lock
# below makes the entire context-manager body run-to-completion serially, so
# all webui access to HERMES_HOME goes through one thread at a time. Any
# subprocess.Popen() call inside `run_job` inherits the env at fork time,
# which is also under the lock — so child processes always see a consistent
# (own-profile) HERMES_HOME, never a half-swapped state.
_cron_env_lock = threading.Lock()


def _cron_profile_context_depth() -> int:
    return int(getattr(_tls, 'cron_profile_depth', 0) or 0)


def _push_cron_profile_context_depth() -> None:
    _tls.cron_profile_depth = _cron_profile_context_depth() + 1


def _pop_cron_profile_context_depth() -> None:
    depth = _cron_profile_context_depth()
    _tls.cron_profile_depth = max(0, depth - 1)


def _home_for_scheduled_cron_job(job: dict) -> Path:
    """Resolve the profile home an auto-fired scheduler job should execute in.

    Legacy jobs with no profile keep the scheduler's server-default profile.
    Jobs pinned to a named profile execute under that profile's HERMES_HOME, so
    an in-process WebUI scheduler thread does not leak process-global config or
    .env into the agent run. If a profile was deleted after the job was saved,
    fall back to the server default rather than crashing every scheduler tick.
    """
    raw = str((job or {}).get('profile') or '').strip()
    if _is_isolated_profile_mode():
        active = _isolated_profile_name()
        if raw and not _profiles_match(raw, active):
            logger.warning(
                "Cron job %s references profile %r outside isolated profile %r; falling back to isolated home",
                (job or {}).get('id', '?'), raw, active,
            )
        return get_active_hermes_home()
    if not raw:
        return get_active_hermes_home()
    if _is_root_profile(raw):
        return _DEFAULT_HERMES_HOME
    if not _PROFILE_ID_RE.fullmatch(raw):
        logger.warning(
            "Cron job %s has invalid profile %r; falling back to server default",
            (job or {}).get('id', '?'), raw,
        )
        return get_active_hermes_home()
    home = _resolve_named_profile_home(raw)
    if not home.is_dir():
        logger.warning(
            "Cron job %s references missing profile %r; falling back to server default",
            (job or {}).get('id', '?'), raw,
        )
        return get_active_hermes_home()
    return home


def install_cron_scheduler_profile_isolation() -> None:
    """Patch cron.scheduler.run_job for WebUI in-process scheduler safety.

    Standard WebUI deployments do not start the scheduler thread in-process, but
    if a future/single-process deployment calls cron.scheduler.tick() from the
    WebUI worker, tick's background job path has no request TLS context. Wrap
    run_job so each auto-fired job's persisted ``profile`` field gets the same
    HERMES_HOME isolation as the manual /api/crons/run path.
    """
    try:
        import cron.scheduler as _cs
    except ImportError:
        logger.debug("install_cron_scheduler_profile_isolation: cron.scheduler unavailable")
        return

    original = getattr(_cs, 'run_job', None)
    if original is None or getattr(original, '_webui_profile_isolated', False):
        return

    def _webui_profile_isolated_run_job(job, *args, **kwargs):
        # Manual WebUI runs already enter cron_profile_context_for_home before
        # calling run_job. Avoid nesting the non-reentrant env lock or changing
        # the explicitly selected manual execution profile.
        if _cron_profile_context_depth() > 0:
            return original(job, *args, **kwargs)
        try:
            with cron_profile_context_for_home(_home_for_scheduled_cron_job(job)):
                return original(job, *args, **kwargs)
        finally:
            event_profile = str((job or {}).get("profile") or "").strip() or None
            if _is_isolated_profile_mode():
                event_profile = _isolated_profile_name()
            try:
                publish_session_list_changed("cron_complete", profile=event_profile)
            except TypeError:
                # Focused tests and older integrations may patch the publisher
                # with the historical one-argument shape.
                publish_session_list_changed("cron_complete")

    _webui_profile_isolated_run_job._webui_profile_isolated = True
    _webui_profile_isolated_run_job._webui_original_run_job = original
    _cs.run_job = _webui_profile_isolated_run_job


class cron_profile_context_for_home:
    """Context manager that pins HERMES_HOME to an explicit profile home path.

    Use this variant from worker threads that don't have TLS context (e.g. the
    background thread started by /api/crons/run). The HTTP-side variant below
    resolves the home via TLS.
    """

    def __init__(self, home: Path):
        self._home = Path(home)

    def __enter__(self):
        _cron_env_lock.acquire()
        _push_cron_profile_context_depth()
        try:
            self._prev_env = os.environ.get('HERMES_HOME')
            os.environ['HERMES_HOME'] = str(self._home)

            # Re-patch cron.jobs module-level constants (see main context manager
            # below for the rationale).
            self._prev_cj = None
            try:
                import cron.jobs as _cj
                self._prev_cj = (_cj.HERMES_DIR, _cj.CRON_DIR, _cj.JOBS_FILE, _cj.OUTPUT_DIR)
                _cj.HERMES_DIR = self._home
                _cj.CRON_DIR = self._home / 'cron'
                _cj.JOBS_FILE = _cj.CRON_DIR / 'jobs.json'
                _cj.OUTPUT_DIR = _cj.CRON_DIR / 'output'
            except (ImportError, AttributeError):
                logger.debug("cron_profile_context_for_home: cron.jobs unavailable")

            # cron.scheduler snapshots _hermes_home at import time and run_job()
            # reads config/.env from that module global. Patch it alongside
            # cron.jobs so manual WebUI runs actually execute under the selected
            # profile, not merely write output metadata there (#617).
            self._prev_cs = None
            try:
                import cron.scheduler as _cs
                self._prev_cs = (
                    getattr(_cs, '_hermes_home', None),
                    getattr(_cs, '_LOCK_DIR', None),
                    getattr(_cs, '_LOCK_FILE', None),
                )
                _cs._hermes_home = self._home
                _cs._LOCK_DIR = self._home / 'cron'
                _cs._LOCK_FILE = _cs._LOCK_DIR / '.tick.lock'
            except (ImportError, AttributeError):
                logger.debug("cron_profile_context_for_home: cron.scheduler unavailable")
        except Exception:
            _pop_cron_profile_context_depth()
            _cron_env_lock.release()
            raise
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if self._prev_env is None:
                os.environ.pop('HERMES_HOME', None)
            else:
                os.environ['HERMES_HOME'] = self._prev_env
            if self._prev_cj is not None:
                try:
                    import cron.jobs as _cj
                    _cj.HERMES_DIR, _cj.CRON_DIR, _cj.JOBS_FILE, _cj.OUTPUT_DIR = self._prev_cj
                except (ImportError, AttributeError):
                    pass
            if getattr(self, '_prev_cs', None) is not None:
                try:
                    import cron.scheduler as _cs
                    _cs._hermes_home, _cs._LOCK_DIR, _cs._LOCK_FILE = self._prev_cs
                except (ImportError, AttributeError):
                    pass
        finally:
            _pop_cron_profile_context_depth()
            _cron_env_lock.release()
        return False


class cron_profile_context:
    """Context manager that pins HERMES_HOME to the TLS-active profile.

    Usage:
        with cron_profile_context():
            from cron.jobs import list_jobs
            jobs = list_jobs(include_disabled=True)

    Serializes cron API calls across profiles (cron API is low-frequency;
    serialization cost is negligible compared to correctness).
    """

    def __enter__(self):
        _cron_env_lock.acquire()
        _push_cron_profile_context_depth()
        try:
            self._prev_env = os.environ.get('HERMES_HOME')
            home = get_active_hermes_home()
            os.environ['HERMES_HOME'] = str(home)

            # Re-patch cron.jobs module-level constants. They are snapshot at
            # import time (line 68-71 of cron/jobs.py) and don't participate in
            # the module's __getattr__ lazy path, so env-var alone is not enough
            # for callers that reference the module constants directly.
            self._prev_cj = None
            try:
                import cron.jobs as _cj
                self._prev_cj = (_cj.HERMES_DIR, _cj.CRON_DIR, _cj.JOBS_FILE, _cj.OUTPUT_DIR)
                _cj.HERMES_DIR = home
                _cj.CRON_DIR = home / 'cron'
                _cj.JOBS_FILE = _cj.CRON_DIR / 'jobs.json'
                _cj.OUTPUT_DIR = _cj.CRON_DIR / 'output'
            except (ImportError, AttributeError):
                logger.debug("cron_profile_context: cron.jobs unavailable; env-var only")

            self._prev_cs = None
            try:
                import cron.scheduler as _cs
                self._prev_cs = (
                    getattr(_cs, '_hermes_home', None),
                    getattr(_cs, '_LOCK_DIR', None),
                    getattr(_cs, '_LOCK_FILE', None),
                )
                _cs._hermes_home = home
                _cs._LOCK_DIR = home / 'cron'
                _cs._LOCK_FILE = _cs._LOCK_DIR / '.tick.lock'
            except (ImportError, AttributeError):
                logger.debug("cron_profile_context: cron.scheduler unavailable; env-var only")
        except Exception:
            _pop_cron_profile_context_depth()
            _cron_env_lock.release()
            raise
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            # Restore env var
            if self._prev_env is None:
                os.environ.pop('HERMES_HOME', None)
            else:
                os.environ['HERMES_HOME'] = self._prev_env

            # Restore cron.jobs module constants
            if self._prev_cj is not None:
                try:
                    import cron.jobs as _cj
                    _cj.HERMES_DIR, _cj.CRON_DIR, _cj.JOBS_FILE, _cj.OUTPUT_DIR = self._prev_cj
                except (ImportError, AttributeError):
                    pass
            if getattr(self, '_prev_cs', None) is not None:
                try:
                    import cron.scheduler as _cs
                    _cs._hermes_home, _cs._LOCK_DIR, _cs._LOCK_FILE = self._prev_cs
                except (ImportError, AttributeError):
                    pass
        finally:
            _pop_cron_profile_context_depth()
            _cron_env_lock.release()
        return False


# ── Lock-free per-thread cron store scope (#7295, #6753) ─────────────────────
# A long in-process cron job (the scheduled fire wrapped by
# install_cron_scheduler_profile_isolation(), or the in-chat cronjob
# action=run) holds _cron_env_lock and points os.environ['HERMES_HOME'] and the
# cron module path globals at its own profile for the whole run. Request
# handlers that only touch the cron store must not wait for that, and must not
# read those globals either. Newer Agents expose context-local overrides that
# take priority over the globals:
#   * cron.jobs.use_cron_store(home)            -> jobs.json / output / locks
#   * hermes_constants.set_hermes_home_override  -> get_hermes_home() readers
#     (executions/notepad DBs, config.yaml timezone and model-pin reads)
# cron_store_scope*() binds both for the current thread only and never takes
# _cron_env_lock. If either helper is missing (older Agent, test stub) it falls
# back to the lock-based contexts above, unchanged. Callers whose code path
# reads process-global state (os.environ, cron.scheduler._hermes_home, gateway
# status via get_process_hermes_home) must keep using the lock-based contexts.


_RLOCK_TYPES = tuple(
    t for t in (type(threading.RLock()), getattr(threading, '_PyRLock', None)) if isinstance(t, type)
)


def _agent_jobs_lock_is_reentrant(cron_jobs_mod) -> bool:
    """True when the thread holding the Agent's ``_jobs_lock()`` may re-enter it.

    The lock-free paths hold ``_jobs_lock()`` around Agent calls that take it
    again internally (Create's two writes, Resume, List/Run reads). Agents that
    ship ``use_cron_store`` nest it through a thread-local depth counter over an
    ``RLock`` (``_jobs_lock_state`` / ``_jobs_file_lock``). Older Agents (e.g.
    e5b4cf7bea2) use a plain ``threading.Lock``, where that outer hold
    deadlocks the inner acquire. Anything else is treated as non-reentrant,
    which keeps the locked fallback (slower, never a hang).
    """
    return isinstance(getattr(cron_jobs_mod, '_jobs_file_lock', None), _RLOCK_TYPES) and isinstance(
        getattr(cron_jobs_mod, '_jobs_lock_state', None), threading.local
    )


def _cron_store_scope_helpers():
    """Return ``(use_cron_store, hermes_constants)`` when the Agent supports it."""
    try:
        import cron.jobs as _cj
    except Exception:
        return None
    use_cron_store = getattr(_cj, 'use_cron_store', None)
    if not callable(use_cron_store) or not callable(getattr(_cj, 'get_cron_output_dir', None)):
        return None
    # Lock-free writers rely on the Agent's jobs.json lock to serialize against
    # each other and against a running job's bookkeeping (Resume holds it across
    # its read/compute/write), and hold it around Agent calls that take it
    # again, so it must be re-entrant. Otherwise keep the locked fallback.
    if not callable(getattr(_cj, '_jobs_lock', None)) or not _agent_jobs_lock_is_reentrant(_cj):
        return None
    home_mod = _resolve_hermes_home_override()
    if home_mod is None:
        return None
    return use_cron_store, home_mod


@contextmanager
def cron_store_scope_for_home(home: Path):
    """Route cron store access in this thread to *home* without the env lock."""
    home = Path(home)
    helpers = _cron_store_scope_helpers()
    if helpers is None:
        with cron_profile_context_for_home(home):
            yield home
        return
    use_cron_store, home_mod = helpers
    token = home_mod.set_hermes_home_override(str(home))
    try:
        with use_cron_store(home):
            yield home
    finally:
        home_mod.reset_hermes_home_override(token)


@contextmanager
def cron_store_scope():
    """TLS-active-profile variant of :func:`cron_store_scope_for_home`."""
    if _cron_store_scope_helpers() is None:
        with cron_profile_context():
            yield
        return
    with cron_store_scope_for_home(get_active_hermes_home()):
        yield


def get_hermes_home_for_profile(name: str) -> Path:
    """Return the HERMES_HOME Path for *name* without mutating any process state.

    Safe to call from per-request context (streaming, session creation) because
    it reads only the filesystem — it never touches os.environ, module-level
    cached paths, or the process-level _active_profile global.

    Falls back to _DEFAULT_HERMES_HOME (same as 'default') when *name* is None,
    empty, 'default', or does not match the profile-name format (rejects path
    traversal such as '../../etc').
    """
    return _resolve_profile_home_for_name(name)


# The env key that selects the browser chat backend (api/gateway_chat.py
# webui_chat_backend_mode reads it first, then the profile config.yaml).
# Defined as a literal here because gateway_chat imports this module's
# resolvers transitively (gateway_chat -> gateway_sessions -> profiles).
CHAT_BACKEND_ENV_KEY = 'HERMES_WEBUI_CHAT_BACKEND'

# home -> (mtime, value) read from that home's .env for CHAT_BACKEND_ENV_KEY
# (#9024 review round 2). chat_backend_environ_for_profile runs on every
# session payload projection (via gateway_session_chat_read_only_reason), so a
# successful .env read is cached and re-validated by mtime. A FAILED read is
# never cached: a repair can leave the mtime untouched (#9024 review round 9).
_CHAT_BACKEND_ENV_CACHE: dict = {}


def chat_backend_environ_for_profile(profile) -> dict:
    """The env slice deciding a profile's browser chat backend (#9024 review).

    A live ``os.environ`` value counts as a launcher/operator export only when
    no PROFILE-owned env writer owns it — ``_reload_dotenv``
    (``_loaded_profile_env_keys``, #8432) or a held-open
    ``profile_env_for_background_worker`` mirror (``_WORKER_OWNED_ENV_KEYS``,
    #9024 review round 3). A value written by either must not decide another
    profile's session. While a writer owns the key, the launcher baseline that
    writer displaced decides if one existed (``_PROFILE_ENV_BASELINE``,
    #9024 review round 10) — only with no launcher value does the owner's own
    ``.env`` apply (mtime-cached: the read runs on every session payload
    projection).

    #9024 review round 8:

    - The live value AND its provenance are read under the same
      ``api.streaming._ENV_LOCK`` the mirror setup/restore takes, so an
      admission read can never land in the drop-before-restore window of an
      exiting worker and mistake a dead profile value for a launcher export.
      The lock is non-reentrant, but it is held only during mirror
      setup/restore — never on an admission path — so taking it here cannot
      recurse.
    - An owner ``.env`` that EXISTS but cannot be read (permission error,
      self-referential symlink, a directory at .env) is an UNVERIFIABLE input,
      not a valid "no value": the ``UnreadableProfileConfig`` marker is
      returned in the environ slot and admission fails closed on it. A
      genuinely absent ``.env`` (stat FileNotFoundError, incl. a dangling
      symlink) stays the valid empty slice.
    """
    from api.config import UnreadableProfileConfig
    from api.streaming import _ENV_LOCK  # lazy: streaming imports this module

    with _ENV_LOCK:
        value = os.environ.get(CHAT_BACKEND_ENV_KEY)
        if profile_env_writer_owns(CHAT_BACKEND_ENV_KEY):
            # A profile-owned writer owns the live value — even one that
            # looks like a launcher export, and even a scrub that emptied it.
            # What decides is the value the OPERATOR exported before the first
            # writer displaced it (the launcher baseline, #9024 review round
            # 10); only when there was none does the owner's .env apply. Using
            # the writer's value here would let another profile's turn decide
            # this session; using only the .env would drop a genuine launcher
            # override for as long as any worker holds the key.
            value = _PROFILE_ENV_BASELINE.get(CHAT_BACKEND_ENV_KEY)
        if not value:
            try:
                home = get_hermes_home_for_profile(profile)
                env_path = Path(home) / '.env'
                try:
                    mtime = env_path.stat().st_mtime_ns
                except FileNotFoundError:
                    mtime = None
                except OSError:
                    # Exists but unstattable — unverifiable, fail closed.
                    return UnreadableProfileConfig()
                cached = _CHAT_BACKEND_ENV_CACHE.get(str(home))
                if cached is None or cached[0] != mtime:
                    if mtime is None:
                        value = None
                    else:
                        try:
                            value = _read_dotenv_values(
                                env_path, _raise_errors=True
                            ).get(CHAT_BACKEND_ENV_KEY)
                        except (OSError, UnicodeError):
                            # Exists but unreadable — unverifiable, fail closed.
                            # Deliberately NOT cached: a repair that leaves the
                            # mtime unchanged (restored read permission, fixed
                            # symlink) must recover on the next admission, so a
                            # failed read is always retried.
                            _CHAT_BACKEND_ENV_CACHE.pop(str(home), None)
                            return UnreadableProfileConfig()
                    _CHAT_BACKEND_ENV_CACHE[str(home)] = (mtime, value)
                else:
                    value = cached[1]
            except Exception:
                logger.debug(
                    "chat-backend env unavailable for profile %r", profile, exc_info=True
                )
                value = None
    return {CHAT_BACKEND_ENV_KEY: value} if value else {}
# Mirrors of the modern marker/tombstone rule, applied ONLY when no Agent is
# importable at all (a WebUI-only deployment): there is no installed producer
# to match, so an identity-marked and non-tombstoned named home is admitted and
# everything else is denied as the fail-closed proxy. An installed core that
# merely predates the helpers is NOT governed by this mirror — those cores
# decide named-profile existence by directory existence, and
# _named_profile_is_live_without_helper applies that rule instead.
_PROFILE_IDENTITY_MARKERS = ('config.yaml', '.env', 'SOUL.md', 'profile.yaml', 'auth.json', 'state.db')
_DELETED_PROFILES_DIRNAME = '.deleted'


def _named_profile_home_shape(path) -> Path | None:
    """Return the ``<root>/profiles/<id>`` component of *path*, using path shape only.

    Import-independent fallback used when the installed Agent's classifier
    (``hermes_constants.named_profile_home``) is unavailable, and as the
    fail-closed proxy when that classifier raises. It preserves the same
    ``.hermes`` stop boundary the classifier uses: a default home that merely
    lives under a coincidental ``profiles/`` ancestor (for example
    ``<root>/profiles/operator/.hermes``) is NOT called a named home, and only
    the deepest matching component is authoritative.

    It is deliberately looser than ``hermes_constants.named_profile_home`` in
    provenance (it cannot prove the ``profiles`` parent is a real Hermes
    root), so on Agent-absent deployments a custom home such as
    ``<root>/profiles/project/custom-root`` may still be over-restrictively
    treated as named and denied — the safe direction for a ghost shell.
    """
    try:
        current = Path(path).expanduser()
    except Exception:
        return None
    for candidate in (current, *current.parents):
        # Default-home boundary: a `.hermes` component ends the walk, exactly
        # like the installed classifier, so an unrelated `profiles/` ancestor
        # above it is never treated as a profiles root.
        if candidate.name == ".hermes":
            return None
        if candidate.parent.name == "profiles" and not candidate.name.startswith("."):
            if _PROFILE_ID_RE.fullmatch(candidate.name):
                return candidate
    return None


def _named_home_under_resolved_profiles_root(path: Path) -> Path | None:
    """Return the logical ``<root>/profiles/<id>`` home for a path under the RESOLVED profiles root.

    ``get_hermes_home_for_profile()`` resolves the final path, so when
    ``profiles`` itself is a symlink the home arrives as ``<resolved>/<id>`` —
    the ``profiles`` component is gone and neither the shape grammar nor the
    installed classifier can see it. The resolved root still identifies the
    home, and the LOGICAL path keeps the identity the liveness checks need (the
    ``.deleted`` tombstone lives beside ``profiles/<id>``, reachable through
    the symlink). Only the first component under the root is a profile id;
    deeper components are inside the home, not a second home.
    """
    try:
        resolved_root = _profiles_root()
        resolved = Path(path).resolve(strict=False)
        if resolved == resolved_root or resolved_root not in resolved.parents:
            return None
        name = resolved.relative_to(resolved_root).parts[0]
        if not _PROFILE_ID_RE.fullmatch(name):
            return None
    except Exception:
        return None
    return _DEFAULT_HERMES_HOME / "profiles" / name


def _is_configured_default_home(path) -> bool:
    """Whether *path* is this process's configured default (root) Hermes home.

    ``_DEFAULT_HERMES_HOME`` is resolved at import from ``HERMES_BASE_HOME`` /
    ``HERMES_HOME`` by the same rule the Agent's ``get_default_hermes_root()``
    applies, so the two agree on every layout either side accepts — including a
    custom root that lives *under* a ``profiles/`` ancestor.
    """
    try:
        default_home = Path(_DEFAULT_HERMES_HOME).expanduser()
        candidate = Path(path).expanduser()
        if candidate == default_home:
            return True
        return candidate.resolve(strict=False) == default_home.resolve(strict=False)
    except Exception:
        return False


def _logical_named_profile_home(owner_profile, path) -> Path | None:
    """Return the logical ``<root>/profiles/<owner_profile>`` home for *path*.

    A profile directory may itself be a symlink (``profiles/worker`` ->
    ``profiles/storage/worker-home``). Both the Agent and WebUI list it, but
    ``get_hermes_home_for_profile()`` returns the RESOLVED path, whose own
    ``profiles`` ancestor is a different — often marker-less — profile. Checking
    the resolved path therefore validates the wrong home's identity/tombstone
    and the live profile's jobs vanish from Tasks.

    The route passes the LOGICAL name, so the guard can check that home's
    identity and tombstone while the resolved path stays authoritative for
    containment and cron I/O. Returns ``None`` when *owner_profile* does not
    name a distinct named profile (root alias, invalid id) or when *path* is not
    that home's resolved form, so the caller falls back to path-only
    classification instead of trusting a mismatched name.
    """
    name = str(owner_profile or '').strip()
    if not name or not _PROFILE_ID_RE.fullmatch(name):
        return None
    try:
        if _is_root_profile(name):
            return None
        logical = _DEFAULT_HERMES_HOME / 'profiles' / name
        if logical.resolve(strict=False) != Path(path).expanduser().resolve(strict=False):
            return None
    except Exception:
        return None
    return logical


def _named_profile_home_for_reads(path, owner_profile: str | None = None) -> Path | None:
    """Classify *path* as a named profile home; the caller checks its liveness.

    Returns the canonical ``<root>/profiles/<id>`` home, or ``None`` for a
    provably non-named (default/custom) home.

    Classification order:

    1. The configured default home is admitted outright, before any ancestor
       classifier runs. A legal custom ``HERMES_HOME`` such as
       ``<root>/.hermes/profiles/storage/custom-root`` is the default root for
       both the Agent and WebUI, yet every ancestor classifier maps it to the
       marker-less ``storage`` profile — which silently dropped the default
       profile's own jobs. Isolated-profile handling is untouched: the pinned
       startup home is a named home, not this root.
    2. The LOGICAL *owner_profile* the route resolved the home from wins over
       path shape: a symlinked profile dir resolves into another profile's
       home, and only the logical home's identity/tombstone describes the row
       (see :func:`_logical_named_profile_home`).
    3. A path under the RESOLVED profiles root is owned by that root's logical
       ``<root>/profiles/<id>`` home, and that confirmed mapping comes next.
       When ``profiles`` is a symlink whose target itself sits under another
       ``profiles`` root, the resolved path the readers pass carries a second
       ``profiles`` ancestor — every ancestor classifier then answers with that
       (possibly live) ancestor instead of the requested child, so the guard
       would validate the wrong home. The logical child keeps the
       identity/tombstone checks meaningful through the symlink.
    4. Outside that root the installed Agent's ``named_profile_home`` is
       authoritative: it stops at a ``.hermes`` component and proves the
       ``profiles`` parent is a real Hermes root, so a legitimate
       default/custom home that merely sits under a coincidental ``profiles/``
       ancestor is not a named home.
    5. When the classifier is unavailable (Agent-absent deployment) or raises,
       the import-independent shape grammar decides, with the same ``.hermes``
       stop boundary — a path that still *looks* named is denied rather than
       admitted while classification cannot be confirmed.
    """
    try:
        current = Path(path).expanduser()
    except Exception:
        return None

    # The configured default home is never a named profile, whatever ancestors
    # it happens to live under.
    if _is_configured_default_home(current):
        return None

    # The logical owner_profile names the row; the resolved path only proves it.
    logical_home = _logical_named_profile_home(owner_profile, current)
    if logical_home is not None:
        return logical_home

    # Confirmed configured-root ownership outranks every ancestor classifier:
    # the resolved root maps the path back to its logical home, which is the
    # home whose identity/tombstone must be checked.
    resolved_home = _named_home_under_resolved_profiles_root(current)
    if resolved_home is not None:
        return resolved_home

    try:
        from hermes_constants import named_profile_home
    except Exception:
        named_profile_home = None
    if named_profile_home is None:
        return _named_profile_home_shape(current)
    try:
        return named_profile_home(current)
    except Exception:
        # Classifier failed: fall back to the shape grammar (fail closed).
        return _named_profile_home_shape(current)


def _named_profile_is_live_without_helper(home) -> bool:
    """Apply the installed core's own liveness rule when ``named_profile_is_live`` is absent.

    Agent cores that predate the helper still import ``hermes_constants`` and
    still serve ``cron.jobs``, so a missing helper must not read as "not live":
    denying there fired the deny branch for every live named profile on every
    ``/api/crons`` call and blanked Tasks on those deployments.

    The rule applied is the one the *installed producer itself* uses, decided by
    the marker helpers it exports:

    * both ``named_profile_has_identity`` and ``named_profile_is_deleted`` —
      that core's own identity/tombstone rule (its marker set stays
      authoritative);
    * only one of them — check the half that core checks, and nothing more;
    * neither one, but ``hermes_constants`` imports — a pre-marker core
      (the ``e5b4cf7bea`` shape): its ``profile_exists`` is plain directory
      existence and it has no tombstone concept, so a live directory must
      stay readable rather than be judged by a rule that core never applied;
    * ``hermes_constants`` itself is unimportable (no Agent at all) — mirror
      the modern rule as a fail-closed proxy: an identity marker must be
      present and no tombstone may exist, or deny.

    A raising check still denies, exactly like the helper path.
    """
    try:
        home = Path(home)
        if not home.is_dir():
            return False
        try:
            import hermes_constants as installed
        except Exception:
            installed = None
        if installed is not None:
            named_profile_has_identity = getattr(installed, 'named_profile_has_identity', None)
            named_profile_is_deleted = getattr(installed, 'named_profile_is_deleted', None)
            if named_profile_has_identity is None and named_profile_is_deleted is None:
                # Pre-marker core: directory existence is its own profile rule.
                return True
            if named_profile_has_identity is not None and not bool(named_profile_has_identity(home)):
                return False
            if named_profile_is_deleted is not None and bool(named_profile_is_deleted(home)):
                return False
            return True
        if not any(
            (home / marker).is_file() or (home / marker).is_symlink()
            for marker in _PROFILE_IDENTITY_MARKERS
        ):
            return False
        return not (home.parent / _DELETED_PROFILES_DIRNAME / home.name).exists()
    except Exception:
        return False


def is_live_profile_home_for_reads(home, owner_profile: str | None = None) -> bool:
    """Whether a cross-profile reader may touch *home*.

    A named profile home must still be live — identity marker present and no
    delete tombstone — or reading it would call ``ensure_dirs()`` and create
    ``cron/`` + ``cron/output/`` inside a ghost shell. The default/custom homes
    are not under ``profiles/`` and stay readable.

    Classification first admits the configured default home, then honours the
    logical *owner_profile* the route resolved *home* from (a symlinked profile
    dir resolves into another profile's home, so only the logical home's
    identity/tombstone describes the row), then the configured RESOLVED
    profiles root (the logical home owned by that root, see
    :func:`_named_profile_home_for_reads`), and finally falls back to the
    installed Agent's ``named_profile_home(actual_home)`` classifier, which
    preserves the ``.hermes`` boundary and profiles-root provenance; named homes
    are then liveness-checked on their canonical home. The import-independent
    fallback keeps Agent-absent deployments working: provably non-named homes
    are admitted, uncertain named homes are denied.

    Fails CLOSED for named homes: when the liveness check raises, a named home
    is treated as NOT readable. AGENTS.md requires identity checks to deny
    access when safety cannot be confirmed — returning ``True`` there let a
    stale profile name reach ``list_jobs()`` on any helper failure, which is
    exactly the ghost-shell write this predicate exists to prevent. A helper
    that is merely MISSING (older Agent cores) is not a failure: those cores
    serve cron jobs with their own liveness rule, which is applied instead.
    """
    named = _named_profile_home_for_reads(home, owner_profile=owner_profile)
    if named is None:
        # Provably not under a profiles/ root: the default/custom home is readable.
        return True
    try:
        from hermes_constants import named_profile_is_live
    except Exception:
        # Older Agent cores never shipped the helper but still load and serve
        # cron jobs, so their own liveness rule decides — denying here would
        # blank Tasks for every named profile on those deployments.
        return _named_profile_is_live_without_helper(named)
    try:
        return bool(named_profile_is_live(named))
    except Exception as exc:
        logger.warning(
            "profile liveness check failed for %s (%s) — denying cross-profile read",
            named,
            exc,
        )
        return False


_TERMINAL_ENV_MAPPINGS = {
    'backend': 'TERMINAL_ENV',
    'env_type': 'TERMINAL_ENV',
    'cwd': 'TERMINAL_CWD',
    'timeout': 'TERMINAL_TIMEOUT',
    'lifetime_seconds': 'TERMINAL_LIFETIME_SECONDS',
    'modal_mode': 'TERMINAL_MODAL_MODE',
    'docker_image': 'TERMINAL_DOCKER_IMAGE',
    'docker_forward_env': 'TERMINAL_DOCKER_FORWARD_ENV',
    'docker_env': 'TERMINAL_DOCKER_ENV',
    'docker_mount_cwd_to_workspace': 'TERMINAL_DOCKER_MOUNT_CWD_TO_WORKSPACE',
    'singularity_image': 'TERMINAL_SINGULARITY_IMAGE',
    'modal_image': 'TERMINAL_MODAL_IMAGE',
    'daytona_image': 'TERMINAL_DAYTONA_IMAGE',
    'container_cpu': 'TERMINAL_CONTAINER_CPU',
    'container_memory': 'TERMINAL_CONTAINER_MEMORY',
    'container_disk': 'TERMINAL_CONTAINER_DISK',
    'container_persistent': 'TERMINAL_CONTAINER_PERSISTENT',
    'docker_volumes': 'TERMINAL_DOCKER_VOLUMES',
    'persistent_shell': 'TERMINAL_PERSISTENT_SHELL',
    'ssh_host': 'TERMINAL_SSH_HOST',
    'ssh_user': 'TERMINAL_SSH_USER',
    'ssh_port': 'TERMINAL_SSH_PORT',
    'ssh_key': 'TERMINAL_SSH_KEY',
    'ssh_persistent': 'TERMINAL_SSH_PERSISTENT',
    'local_persistent': 'TERMINAL_LOCAL_PERSISTENT',
}


def _stringify_env_value(value) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (list, dict)):
        return json.dumps(value)
    return str(value)


def get_profile_runtime_env(home: Path) -> dict[str, str]:
    """Return env vars needed to run an agent turn for a profile home.

    WebUI profile switching is per-client/cookie scoped, so it intentionally
    does not call ``switch_profile(..., process_wide=True)`` for every browser.
    Agent/tool code still consumes terminal backend settings through
    environment variables (matching ``hermes -p <profile>``), so streaming must
    apply the selected profile's terminal config and ``.env`` for the duration
    of that run.
    """
    home = Path(home).expanduser()
    dotenv = _read_profile_dotenv(home)
    env: dict[str, str] = {}

    # config.yaml keeps raw ``${VAR}`` references (#8032): resolve terminal
    # values under the profile's own env binding before projecting them. A
    # scalar that stays unresolved is left unset rather than handed to the
    # Agent as a literal placeholder (host, image, cwd...).
    from api.config import _has_env_ref

    try:
        cfg = load_profile_config(home, env=_profile_env_binding(home, dotenv))
    except Exception:
        cfg = {}
    terminal_cfg = cfg.get('terminal', {})
    if isinstance(terminal_cfg, dict):
        for key, env_key in _TERMINAL_ENV_MAPPINGS.items():
            value = terminal_cfg.get(key)
            if value is not None and not _has_env_ref(value):
                env[env_key] = _stringify_env_value(value)

    env.update(dotenv)
    return env


def _read_profile_dotenv(home: Path) -> dict[str, str]:
    """Return a profile's ``.env`` assignments (operator-protected keys skipped)."""
    env: dict[str, str] = {}
    env_path = Path(home) / '.env'
    if env_path.exists():
        try:
            for line in env_path.read_text(encoding='utf-8').splitlines():
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, v = line.split('=', 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k and v:
                        # #4589: never let a profile's own .env override an
                        # operator/deployment posture (e.g. disable isolation via
                        # HERMES_WEBUI_ISOLATED_PROFILE=0) on the runtime-env path
                        # the same way _reload_dotenv() protects the live env.
                        if k in _PROTECTED_ENV_KEYS:
                            continue
                        env[k] = v
        except Exception:
            logger.debug("Failed to read runtime env from %s", env_path)
    return env


# ── Reading config VALUES from a profile's raw config.yaml (#8032) ───────────
# Writers keep ``${VAR}`` references on disk, so any reader of a raw document
# must expand it under the env of the profile that OWNS the document — never
# the live process env, which streaming turns and background workers overwrite
# with their own profile's values while they run. Route value reads through
# load_profile_config() / expand_profile_config();
# tests/test_issue8032_profile_env_binding.py fails on any new raw load in api/.

def _is_root_profile_home(home) -> bool:
    try:
        return Path(home).expanduser().resolve() == Path(_DEFAULT_HERMES_HOME).expanduser().resolve()
    except Exception:
        return False


def _value_from_dotenv(key, value, dotenv: dict[str, str]) -> bool:
    """True when non-empty *value* equals *dotenv*'s value for *key* (both stripped): the #8435
    by-value provenance rule (fail closed when the launcher exported the same value too)."""
    value = str(value or "").strip()
    return bool(value) and key in dotenv and str(dotenv[key] or "").strip() == value


def _matching_reading(key, value, readings) -> Optional[int]:
    """Index of the reading *value* for *key* came from: the first whose value is exactly *value*, else the
    first equal to it stripped (``_value_from_dotenv``); None when none is. An exact match wins so a key is
    re-read the way the launcher read it: a stripped match alone can pick a reader whose value carries
    whitespace the launcher never exported (``"KEY\\n"``: ctl.sh drops the trailing newline, python-dotenv
    keeps it)."""
    if not str(value or "").strip():
        return None
    for index, dotenv in enumerate(readings):
        if dotenv.get(key) == value:
            return index
    for index, dotenv in enumerate(readings):
        if _value_from_dotenv(key, value, dotenv):
            return index
    return None


def _agent_env_file_reader():
    """The Agent's ``.env`` reader (``agent.secret_scope.load_env_file``); WebUI's on an older Agent."""
    try:
        from agent.secret_scope import load_env_file
    except Exception:
        logger.debug("Hermes Agent has no secret_scope.load_env_file; reading .env files with WebUI's reader")
        return _read_dotenv_values
    return load_env_file


def _named_launch_home_readings() -> tuple[dict[str, str], ...]:
    """The launch home's ``.env`` as it was at startup, by each reading a launcher's export can equal: WebUI's,
    ctl.sh's and a shell's ``set -a; . file`` (recorded at import), and the Agent's (``load_env_file``; what a
    launcher that loads the file through the Agent exports), recorded by ``init_profile_state()``. The shell
    reading is WebUI's own: up to v0.23.5 the Agent's reader read the file that way too, since v0.23.6 it
    decodes escapes like python-dotenv. A reading through WebUI's fallback reader (Agent not importable yet,
    or without ``load_env_file``) is not recorded, so a later call takes the Agent's; WebUI's is already here."""
    if not _INITIAL_HERMES_HOME:
        return ()
    home = str(_INITIAL_HERMES_HOME)
    webui = (_INITIAL_HERMES_HOME_DOTENV, _INITIAL_HERMES_HOME_LAUNCHER_DOTENV, _INITIAL_HERMES_HOME_SHELL_DOTENV)
    if home not in _NAMED_LAUNCH_HOME_AGENT_READINGS:
        reader = _agent_env_file_reader()
        if reader is _read_dotenv_values:
            return webui
        _NAMED_LAUNCH_HOME_AGENT_READINGS[home] = reader(Path(home).expanduser() / '.env')
    return (*webui, _NAMED_LAUNCH_HOME_AGENT_READINGS[home])


def _matches_launch_home_env(key, value, readings=None) -> bool:
    """True when *value* for *key* equals the launch home's ``.env`` value by any startup reading: a shell
    launcher sourced it before Python started (#8435 provenance, by value; fail closed when the launcher exported
    the same value too). No root check: callers decide whether the launch home is a NAMED profile."""
    readings = _named_launch_home_readings() if readings is None else readings
    return any(_value_from_dotenv(key, value, dotenv) for dotenv in readings)


def operator_env() -> dict[str, str]:
    """The trusted operator/deployment env: the launch-time snapshot (``api.paths.STARTUP_ENV``,
    captured at import, before any profile ``.env`` load or worker mirror) without the values a
    shell launcher sourced from a NAMED launch home's ``.env``. Never the live ``os.environ``.

    Root's ``${VAR}`` binding (``profile_env_binding``) layers root's ``.env`` over it, and the
    Agent's launch-profile secret scopes are built from it (``init_profile_state``)."""
    from api import paths as _paths

    if not _INITIAL_HERMES_HOME or _is_root_profile_home(_INITIAL_HERMES_HOME):
        return dict(_paths.STARTUP_ENV)
    readings = _named_launch_home_readings()
    return {k: v for k, v in _paths.STARTUP_ENV.items() if not _matches_launch_home_env(k, v, readings)}


def _profile_env_binding(home, dotenv: dict[str, str]) -> dict[str, str]:
    env: dict[str, str] = {}
    if _is_root_profile_home(home):
        # Explicit ROOT binding from the launch-time snapshot, taken at import:
        # it predates every _reload_dotenv() and every worker that mirrors a
        # named profile into os.environ, so a key the loader mirrored later is
        # still the LAUNCHER's value here and root keeps it. The only
        # profile-owned values the snapshot can hold are those a shell launcher
        # (ctl.sh) sourced from a NAMED launch home's .env before Python
        # started; operator_env() drops them (#8435). Root's own .env below
        # restores the keys it defines.
        env.update(operator_env())
    env.update(filter_runtime_env_for_gateway_parity(dotenv))
    env['HERMES_HOME'] = str(Path(home).expanduser())
    return env


def profile_env_binding(home) -> dict[str, str]:
    """The env a profile's config.yaml ``${VAR}`` references resolve against.

    * named profile: its own ``.env`` only, never the server process env
      (fail-closed profile isolation, #3961);
    * root profile: the launch-time env snapshot (``api.paths.STARTUP_ENV``,
      taken before any worker mirrors a named profile into ``os.environ``)
      without the values a shell launcher sourced from a NAMED launch home's
      ``.env`` (``_INITIAL_HERMES_HOME_DOTENV``, #8435), under root's own
      ``.env``. It is bound
      explicitly instead of falling back to live ``os.environ``: a
      process-wide switch loads a named profile's ``.env`` into it and every
      streaming turn / background worker mirrors its named profile's env into
      it while it runs.

    ``HERMES_HOME`` is the profile's home in both cases.
    """
    return _profile_env_binding(home, _read_profile_dotenv(Path(home).expanduser()))


@contextmanager
def profile_config_env_binding(home, *, env: Optional[dict] = None):
    """Bind the calling thread's ``${VAR}`` expansion to *home*'s profile env.

    ``api.config._expand_env_vars`` resolves a reference against the thread env
    first and the live process env second — whichever profile is active, or
    whatever a streaming turn / background worker mirrors there while it runs.
    Any read of a profile's config VALUES must run inside this scope:

    * ``expand_profile_config`` for raw-document value readers (#8032);
    * ``api.gateway_sessions.config_for_profile``, whose owner may be another
      profile than the request's, so an owner's
      ``webui_chat_backend: ${CHAT_MODE}`` is decided by the owner's own
      ``CHAT_MODE`` (#9024 review round 13).

    Pass *env* to reuse a binding computed earlier. The caller's thread env and
    process-fallback flag are restored on exit.
    """
    from api.config import _thread_ctx

    if env is None:
        env = profile_env_binding(home)
    previous_env = getattr(_thread_ctx, 'env', None)
    previous_block = getattr(_thread_ctx, 'block_process_env_fallback', False)
    _thread_ctx.env = dict(env)
    _thread_ctx.block_process_env_fallback = True
    try:
        yield env
    finally:
        _thread_ctx.block_process_env_fallback = previous_block
        if previous_env is None:
            try:
                del _thread_ctx.env
            except AttributeError:
                pass
        else:
            _thread_ctx.env = previous_env


def expand_profile_config(home, raw, *, env: Optional[dict] = None):
    """Expand ``${VAR}`` in a RAW config document (or any subtree of it) that
    belongs to the profile at *home*, under ``profile_env_binding(home)``.

    Returns a fresh structure; *raw* is never mutated. A reference the binding
    cannot resolve stays the literal ``${VAR}`` (``api.config._has_env_ref``
    is true for it), and a caller that forwards a value treats that as absent.
    Pass *env* to reuse a binding computed earlier (e.g. before taking a lock).
    The binding is applied to the calling thread only, for the expansion.
    """
    from api.config import _expand_env_vars

    with profile_config_env_binding(home, env=env):
        try:
            return _expand_env_vars(raw)
        except RecursionError:
            # A recursive YAML alias elsewhere in the document must not hide
            # the profile's ordinary settings: keep the raw tree (its ${VAR}
            # literals read as absent via _has_env_ref) instead of {}.
            logger.debug("profile config at %s has a recursive alias; served unexpanded", home)
            return copy.deepcopy(raw)


def load_profile_config(home, *, env: Optional[dict] = None) -> dict:
    """Return the profile's config.yaml with every ``${VAR}`` expanded under that
    profile's env binding (see ``expand_profile_config``); ``{}`` when the file
    is missing or unparsable. Parsed fresh on every call, like the readers it
    replaced, so an out-of-band edit is never served stale.
    """
    config_path = Path(home).expanduser() / 'config.yaml'
    try:
        raw = yaml.safe_load(config_path.read_text(encoding='utf-8')) if config_path.exists() else {}
    except Exception as exc:
        # #9322: no traceback/snippet — the parser's message quotes the bad line,
        # which may hold a value the operator does not want in a log file.
        logger.debug("Failed to load profile config %s: %s", config_path, type(exc).__name__)
        return {}
    if not isinstance(raw, dict) or not raw:
        return {}
    expanded = expand_profile_config(home, raw, env=env)
    return expanded if isinstance(expanded, dict) else {}


# Match Hermes Agent gateway behavior: profile-scoped WebUI runs should
# project intended runtime vars (credentials, HERMES_HOME, TERMINAL_*)
# without allowing profile env to override core shell identity variables
# like HOME or PATH.
_BLOCKED_RUNTIME_ENV_KEYS = {
    'HOME',
    'PATH',
    'PWD',
    'SHELL',
    'USER',
    'LOGNAME',
    'SHLVL',
    'OLDPWD',
    'PYTHONPATH',
    'VIRTUAL_ENV',
    'LD_LIBRARY_PATH',
    # #4589: operator/deployment isolation posture — never overridable by a
    # profile's own env on any runtime/gateway-parity path.
    'HERMES_WEBUI_ISOLATED_PROFILE',
    'HERMES_WEBUI_VISIBLE_SESSION_LIMIT',
    # #7656 round-3: process-wide resolve cap. Filter out a profile's
    # .env override the same way we filter the isolated-profile key, so
    # the cap stays at the operator/launcher value across profile
    # switches rather than re-sizing to whatever the first-loaded
    # profile env set.
    'HERMES_WEBUI_MAX_SESSION_RESOLVE',
}


def filter_runtime_env_for_gateway_parity(env: dict[str, str]) -> dict[str, str]:
    """Return a profile runtime env filtered to mimic Hermes gateway semantics."""
    filtered: dict[str, str] = {}
    for key, value in (env or {}).items():
        k = str(key).strip()
        if not k:
            continue
        if k in _BLOCKED_RUNTIME_ENV_KEYS:
            continue
        if k.startswith('XDG_'):
            continue
        filtered[k] = value
    return filtered


# Credential env vars the agent runtime resolves via raw os.getenv() that are
# NOT in hermes_cli.auth.PROVIDER_REGISTRY (so the registry-derived scrub set
# would miss them). Fail-closed list — verified against the installed agent:
#   CUSTOM_API_KEY            hermes_cli/models.py (generic custom provider key)
#   AZURE_ANTHROPIC_KEY       hermes_cli/runtime_provider.py (Azure-hosted Anthropic)
#   AZURE_FOUNDRY_API_KEY     hermes_cli/runtime_provider.py (Azure Foundry key)
#   AZURE_* identity family   agent/azure_identity_adapter.py (service-principal /
#                             workload-identity model auth)
#   AWS_BEARER_TOKEN_BEDROCK  hermes_cli/model_switch.py (Bedrock bearer token)
#   AWS_* credential chain    agent/bedrock_adapter.py + model_switch._has_aws_creds
#                             (boto3 access keys, session token, profile,
#                              container/web-identity credential providers)
# NOTE: region/base-url config vars (AWS_REGION, AWS_DEFAULT_REGION,
# AZURE_FOUNDRY_BASE_URL) are deliberately NOT included — they're configuration,
# not credentials, and the child probe may legitimately need them.
# Stripping these in a profile-scoped read prevents an empty named profile from
# inheriting the server-process credential (#3961 residual cross-profile leak).
_NON_REGISTRY_AGENT_CREDENTIAL_ENV_NAMES: tuple[str, ...] = (
    "CUSTOM_API_KEY",
    # Anthropic OAuth/token aliases. These ARE in the agent auth registry, but
    # are duplicated here as a fail-closed floor so the scrub still covers them
    # when the agent package can't be imported (e.g. a WebUI-only CI/test env
    # where hermes_cli.auth is absent) — the registry union is best-effort.
    "ANTHROPIC_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "AZURE_ANTHROPIC_KEY",
    "AZURE_FOUNDRY_API_KEY",
    "AZURE_CLIENT_ID",
    "AZURE_CLIENT_SECRET",
    "AZURE_TENANT_ID",
    "AZURE_FEDERATED_TOKEN_FILE",
    # Azure managed-identity (App Service MSI / IMDS) credential-source vars —
    # agent/azure_identity_adapter.py treats these as ManagedIdentityCredential
    # sources, so an empty named profile must not inherit the host's managed
    # identity. (NOT AZURE_FOUNDRY_BASE_URL — that's config, kept.)
    "IDENTITY_ENDPOINT",
    "IDENTITY_HEADER",
    "MSI_ENDPOINT",
    "MSI_SECRET",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_PROFILE",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
)


def _agent_registry_credential_env_names() -> set[str]:
    """Credential env-var names the *agent* runtime reads, beyond the WebUI's own
    settable-key map. Two sources:

    1. ``hermes_cli.auth.PROVIDER_REGISTRY[*].api_key_env_vars`` — every provider
       the agent CLI knows, incl. OAuth/token-flow providers like Anthropic's
       ``ANTHROPIC_TOKEN`` / ``CLAUDE_CODE_OAUTH_TOKEN`` that the WebUI's own
       ``_PROVIDER_ENV_VAR`` map omits (they aren't WebUI-settable API keys).
    2. ``_NON_REGISTRY_AGENT_CREDENTIAL_ENV_NAMES`` — a fail-closed fallback for
       credential env vars the agent resolves via raw ``os.getenv()`` that are NOT
       in the auth registry (the generic ``CUSTOM_API_KEY`` and the AWS/Bedrock
       credential family the bedrock adapter relies on).

    A profile scrub built only from the WebUI map would leave all of these in
    ``os.environ`` — letting an empty named profile inherit the server-process
    credential on the quota subprocess and detached-worker model-rebuild paths
    (#3961 residual cross-profile leak)."""
    names: set[str] = set(_NON_REGISTRY_AGENT_CREDENTIAL_ENV_NAMES)
    try:
        from hermes_cli.auth import PROVIDER_REGISTRY

        registry = PROVIDER_REGISTRY
        items = registry.items() if hasattr(registry, "items") else enumerate(registry)
        for _key, entry in items:
            env_vars = getattr(entry, "api_key_env_vars", None)
            for env_var in env_vars or ():
                if env_var:
                    names.add(str(env_var))
    except Exception:
        logger.debug(
            "Failed to load agent registry credential env names for profile scope",
            exc_info=True,
        )
    return names


def _profile_secret_env_names(profile_home_path: Path) -> set[str]:
    names: set[str] = set()
    try:
        from api.providers import _provider_credential_env_vars

        names.update(_provider_credential_env_vars())
    except Exception:
        logger.debug(
            "Failed to load provider credential env names for profile scope",
            exc_info=True,
        )

    # Also scrub credential env vars the agent runtime resolves directly
    # (OAuth/token-flow providers absent from the WebUI's settable-key map) so a
    # profile-scoped read can't inherit the server process's ANTHROPIC_TOKEN /
    # CLAUDE_CODE_OAUTH_TOKEN etc. (#3961 cross-profile residual leak).
    names.update(_agent_registry_credential_env_names())

    config_path = Path(profile_home_path) / "config.yaml"
    if not config_path.exists():
        return names
    try:
        payload = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except Exception:
        logger.debug(
            "Failed to inspect custom-provider credential env names from %s",
            config_path,
            exc_info=True,
        )
        return names

    custom_providers = payload.get("custom_providers") if isinstance(payload, dict) else None
    entries = list(custom_providers) if isinstance(custom_providers, list) else []
    # Scrubbing is intentionally independent of catalog visibility/precedence:
    # even disabled or shadowed native records declare profile-owned secrets.
    native_providers = payload.get("providers") if isinstance(payload, dict) else None
    if isinstance(native_providers, dict):
        entries.extend(native_providers.values())
    for custom_provider in entries:
        if not isinstance(custom_provider, dict):
            continue
        for field in ("key_env", "api_key_env"):
            key_env = str(custom_provider.get(field) or "").strip()
            if key_env:
                names.add(key_env)
        api_key = str(custom_provider.get("api_key") or "").strip()
        match = re.fullmatch(r"\$\{([^}]+)\}", api_key)
        if match:
            env_name = str(match.group(1) or "").strip()
            if env_name:
                names.add(env_name)
    return names


def _apply_profile_env_to_process(
    process_env,
    safe_runtime_env: dict[str, str],
    *,
    secret_env_names: set[str],
) -> dict[str, Optional[str]]:
    scoped_keys = set(safe_runtime_env) | set(secret_env_names)
    previous_env = {key: process_env.get(key) for key in scoped_keys}
    for key in secret_env_names:
        if key not in safe_runtime_env:
            process_env.pop(key, None)
    return previous_env


_secret_scope_available = None


def _resolve_secret_scope_module():
    global _secret_scope_available
    import sys as _sys
    mod = _sys.modules.get('agent.secret_scope')
    if mod is not None:
        return mod
    if _secret_scope_available is False:
        return None
    if _secret_scope_available is None:
        try:
            import importlib.util
            _secret_scope_available = importlib.util.find_spec('agent') is not None
        except Exception:
            _secret_scope_available = False
    if _secret_scope_available:
        try:
            from agent.secret_scope import set_secret_scope, reset_secret_scope  # noqa: F401
            return _sys.modules.get('agent.secret_scope')
        except ImportError:
            _secret_scope_available = False
    return None


# #9084: Hermes Agent's ``set_secret_scope`` takes a keyword-only ``profile_home``
# that stamps the scope with the home its mapping was built for. An unstamped scope
# counts as the process (launch) home's, so the Agent's post-plugin-discovery
# ``refresh_installed_secret_scope(get_hermes_home())`` skips a named profile's
# turn. Older Agents lack the keyword: decide ONCE per module (and setter) from the
# signature instead of retrying on TypeError, which would mask real setter errors.
# Only a parameter actually named ``profile_home`` counts: a bare ``**kwargs``
# wrapper may forward to a legacy setter, and a TypeError there would leave the
# turn with no scope at all, where the unstamped install is today's behaviour.
_secret_scope_stamp_support = None  # (module, setter, accepts_profile_home)


def _set_secret_scope_for_profile(mod, secrets, profile_home):
    """Install *secrets* as *mod*'s secret scope, stamped with *profile_home* when the
    installed Agent's ``set_secret_scope`` accepts it (unstamped otherwise)."""
    global _secret_scope_stamp_support
    setter = mod.set_secret_scope
    cached = _secret_scope_stamp_support
    if cached is not None and cached[0] is mod and cached[1] is setter:
        accepts_profile_home = cached[2]
    else:
        try:
            param = inspect.signature(setter).parameters.get("profile_home")
            accepts_profile_home = param is not None and param.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        except Exception:
            accepts_profile_home = False
        _secret_scope_stamp_support = (mod, setter, accepts_profile_home)
    if accepts_profile_home:
        return setter(secrets, profile_home=str(profile_home))
    return setter(secrets)


# #5567: hermes-agent v0.18.0+ exposes a CONTEXT-LOCAL Hermes-home override
# (`hermes_constants.set_hermes_home_override`) that `get_hermes_home()` — and
# therefore `hermes_cli.config.get_config_path()` / `load_config()` — consults
# BEFORE the process-global `os.environ["HERMES_HOME"]`. Installing it inside the
# profile worker scope eliminates the cross-profile HERMES_HOME race at the
# reader (a config read resolves the task-local profile home even if another
# thread clobbers os.environ mid-body) WITHOUT serializing workers or mutating
# shared state. Resolved lazily + optionally so OLDER agents (no override symbol)
# degrade gracefully to the pre-existing os.environ-mirror behavior — unchanged.
_hermes_home_override_available = None


def _resolve_hermes_home_override():
    """Return the hermes_constants module iff it exposes the v0.18.0+ context-local
    home override (set/reset), else None. Cached; import-safe on older agents."""
    global _hermes_home_override_available
    import sys as _sys
    if _hermes_home_override_available is False:
        return None
    mod = _sys.modules.get('hermes_constants')
    if mod is None and _hermes_home_override_available is None:
        try:
            import hermes_constants as mod  # noqa: F811
        except Exception:
            _hermes_home_override_available = False
            return None
    if mod is not None and hasattr(mod, 'set_hermes_home_override') and hasattr(
        mod, 'reset_hermes_home_override'
    ):
        _hermes_home_override_available = True
        return mod
    _hermes_home_override_available = False
    return None


@contextmanager
def profile_env_for_background_worker(
    session,
    purpose: str = "background worker",
    logger_override: Optional[logging.Logger] = None,
    *,
    scope_skill_modules: bool = True,
):
    """Temporarily route detached worker config reads through a profile.

    Background WebUI workers run outside the request/streaming thread that
    established the profile-scoped environment.  Workers that read agent config,
    runtime provider settings, or skill paths must temporarily apply the
    session/request profile env or they can fall back to the server-default
    profile. Pass either a session-like object with `.profile` or a profile name.
    """
    log = logger_override or logger
    raw_profile = session if isinstance(session, str) else getattr(session, "profile", "")
    profile = str(raw_profile or "").strip()
    if not profile or profile == "default":
        yield
        return

    try:
        # Lazy imports avoid a module-load cycle: streaming imports this helper.
        from api.config import _clear_thread_env, _set_thread_env, _thread_ctx
        from api.streaming import _ENV_LOCK

        profile_home_path = Path(get_hermes_home_for_profile(profile))
        runtime_env = get_profile_runtime_env(profile_home_path)
        safe_runtime_env = filter_runtime_env_for_gateway_parity(runtime_env)
        secret_env_names = _profile_secret_env_names(profile_home_path)
    except Exception:
        log.debug(
            "Failed to resolve profile env for %s profile %s; falling back to current env",
            purpose,
            profile,
            exc_info=True,
        )
        yield
        return

    thread_env = dict(safe_runtime_env)
    thread_env["HERMES_HOME"] = str(profile_home_path)
    # Hybrid profile routing: keep the broad runtime env in WebUI's thread-local
    # channel for WebUI helpers, and also mirror it into process env for the
    # worker body because several production Hermes readers still call
    # os.getenv() directly for provider credentials.  Keep the _ENV_LOCK scope
    # narrow: serialize only setup/restore, not the whole worker body.
    skill_home_snapshot = None
    old_runtime_env: dict[str, Optional[str]] = {}
    old_hermes_home = None
    had_hermes_home = False
    previous_thread_env = getattr(_thread_ctx, "env", {}).copy()
    previous_block_process_env = bool(
        getattr(_thread_ctx, "block_process_env_fallback", False)
    )
    # #9024 review round 4: FIFO-aware thread-state restore. Nested snapshot
    # restores resurrect an exited writer's thread env when scopes exit in
    # FIFO order (the inner scope's snapshot holds the OUTER writer's values,
    # so its exit put them back after the outer scope had already left).
    # Track scope order per thread: the innermost exit (LIFO) restores its own
    # snapshot; a non-innermost (FIFO) exit restores nothing while inner
    # scopes are still open; the exit that empties the stack restores the
    # state the OUTERMOST open saw. Thread-local, so no lock is needed.
    _scope_stack = getattr(_WORKER_ENV_SCOPE_STACK, "stack", None)
    if _scope_stack is None:
        _scope_stack = []
        _WORKER_ENV_SCOPE_STACK.stack = _scope_stack
    _scope_order_token = object()
    if len(_scope_stack) == 0:
        _WORKER_ENV_SCOPE_STACK.base = (
            previous_thread_env,
            previous_block_process_env,
        )
    _scope_stack.append(_scope_order_token)
    _scope_token = None
    _has_scope = False
    _secret_scope_mod = None
    # #5567: context-local Hermes-home override (hermes-agent v0.18.0+). None on
    # older agents → graceful no-op (falls back to the os.environ mirror below).
    _home_override_mod = None
    _home_override_token = None
    _home_override_installed = False
    has_profile_skill_home = False
    should_restore_skill_modules = False
    _acquired_skill_home_patch_lock = False
    scrub_env_keys: tuple = ()
    try:
        _set_thread_env(**thread_env)
        _thread_ctx.block_process_env_fallback = True
        _secret_scope_mod = _resolve_secret_scope_module()
        _scope_token = None
        _has_scope = False
        if _secret_scope_mod is not None:
            try:
                _scope_token = _set_secret_scope_for_profile(
                    _secret_scope_mod, thread_env, profile_home_path
                )
                _has_scope = True
            except Exception:
                pass
        # #5567: install the context-local Hermes-home override so the agent
        # config reader (get_hermes_home -> get_config_path/load_config) resolves
        # THIS profile's home from task-local state, immune to a concurrent
        # cross-profile os.environ["HERMES_HOME"] clobber during the worker body.
        # No-op on agents < v0.18.0 (resolver returns None) → os.environ mirror
        # below remains the behavior, exactly as today.
        _home_override_mod = _resolve_hermes_home_override()
        if _home_override_mod is not None:
            try:
                _home_override_token = _home_override_mod.set_hermes_home_override(
                    str(profile_home_path)
                )
                _home_override_installed = True
            except Exception:
                _home_override_token = None
                _home_override_installed = False

        if scope_skill_modules:
            if _home_override_mod is not None and _home_override_installed:
                try:
                    has_profile_skill_home = _skill_modules_support_profile_home(
                        profile_home_path
                    )
                except Exception:
                    logger.debug(
                        "Failed to evaluate profile-home skill module capability for %s in %s",
                        profile,
                        purpose,
                        exc_info=True,
                    )
                    has_profile_skill_home = False

            # #5567-fallback: if override is unavailable, or module-side
            # profile resolution is missing/failed, serialize the full worker
            # lifespan under the shared legacy patch lock.
            should_restore_skill_modules = not (
                _home_override_installed and has_profile_skill_home
            )
            if should_restore_skill_modules:
                _SKILL_HOME_MODULE_PATCH_LOCK.acquire()
                _acquired_skill_home_patch_lock = True

        with _ENV_LOCK:
            if scope_skill_modules and should_restore_skill_modules:
                # Snapshot and patch before mutating process env so setup
                # failures can unwind without leaking either state.
                skill_home_snapshot = snapshot_skill_home_modules()
                patch_skill_home_modules(profile_home_path)

            # #9024 review round 8: keys this scope will SCRUB — a secret the
            # process currently holds (e.g. another profile's live writer
            # mirrored its credential, or a launcher export) that this
            # scope's own env does NOT supply — get the same key-level
            # ownership and baseline capture as written keys. Without this,
            # an overlapping scrub drops its counts using only
            # safe_runtime_env, so a FIFO exit of the SUPPLYING writer would
            # restore its snapshot and resurrect the credential with no live
            # provenance. The last scope to leave such a key restores the
            # ORIGINAL launcher baseline instead.
            scrub_env_keys = tuple(
                key
                for key in sorted(secret_env_names)
                if key not in safe_runtime_env and key in os.environ
            )
            # #9024 review rounds 3-5: record the mirror BEFORE writing it so
            # the pre-write live value is captured as the launcher baseline —
            # a live value held by this scope is never mistaken for a
            # launcher export, and the last writer restores the real launcher
            # value (FIFO) instead of resurrecting or deleting it. Round 8 adds
            # the scrubbed keys; note must run BEFORE
            # _apply_profile_env_to_process, which POPS them — a note after
            # the apply would record a None baseline and the scrubbed
            # launcher/process value would never come back (#3957).
            note_profile_env_mirror(safe_runtime_env, scrub_only=scrub_env_keys)
            old_runtime_env = _apply_profile_env_to_process(
                os.environ,
                safe_runtime_env,
                secret_env_names=secret_env_names,
            )
            had_hermes_home = "HERMES_HOME" in os.environ
            old_hermes_home = os.environ.get("HERMES_HOME")
            os.environ.update(safe_runtime_env)
            os.environ["HERMES_HOME"] = str(profile_home_path)
        yield
    finally:
        try:
            with _ENV_LOCK:
                drop_profile_env_mirror(safe_runtime_env, scrub_only=scrub_env_keys)
                restore_profile_env_snapshot(old_runtime_env)
                if had_hermes_home:
                    os.environ["HERMES_HOME"] = old_hermes_home or ""
                else:
                    os.environ.pop("HERMES_HOME", None)
                if should_restore_skill_modules and skill_home_snapshot is not None:
                    restore_skill_home_modules(skill_home_snapshot)
        finally:
            if _acquired_skill_home_patch_lock:
                _SKILL_HOME_MODULE_PATCH_LOCK.release()
                _acquired_skill_home_patch_lock = False
            # Reset context-local state after the fallback globals are restored.
            if _home_override_mod is not None and _home_override_installed:
                try:
                    _home_override_mod.reset_hermes_home_override(_home_override_token)
                except Exception:
                    pass
            if _has_scope and _secret_scope_mod is not None:
                try:
                    _secret_scope_mod.reset_secret_scope(_scope_token)
                except Exception:
                    pass
            # #9024 review round 4: FIFO-aware restore of the thread-local env
            # (see the stack setup above). Restoring this scope's own snapshot
            # unconditionally would resurrect the OUTER writer's values after
            # a FIFO exit — the same bug the pair-level provenance fix removes
            # for the os.environ mirror.
            _was_innermost = bool(_scope_stack) and _scope_stack[-1] is _scope_order_token
            if _scope_order_token in _scope_stack:
                _scope_stack.remove(_scope_order_token)
            if not _scope_stack:
                _base_thread_env, _base_block = _WORKER_ENV_SCOPE_STACK.base
                _WORKER_ENV_SCOPE_STACK.base = None
                _thread_ctx.block_process_env_fallback = _base_block
                if _base_thread_env:
                    _set_thread_env(**_base_thread_env)
                else:
                    _clear_thread_env()
            elif _was_innermost:
                # LIFO exit over a still-open outer scope: restore what THIS
                # scope displaced, so the outer writer's values stay live.
                _thread_ctx.block_process_env_fallback = previous_block_process_env
                if previous_thread_env:
                    _set_thread_env(**previous_thread_env)
                else:
                    _clear_thread_env()
            # else: FIFO exit with a still-open inner scope — the inner scope's
            # live values own the thread env; a restore here would resurrect
            # this exited writer's state when the inner scope later exits.


@contextmanager
def profile_env_for_thread_readonly(
    session,
    purpose: str = "thread-local read",
    logger_override: Optional[logging.Logger] = None,
    *,
    include_root: bool = False,
):
    """Bind a session profile's env to the CURRENT THREAD only.

    For pure reads that resolve through the thread-local channel
    (``api.config._thread_ctx`` via ``_expand_env_vars`` /
    ``_thread_local_env_value``) and must NOT mutate process-wide
    ``os.environ``. ``profile_env_for_background_worker`` mirrors the
    profile env into ``os.environ`` because agent bodies still have
    Hermes readers that call ``os.getenv()`` directly; its ``_ENV_LOCK``
    covers setup/restore only, not the body, so two interleaved scopes
    (e.g. an HTTP handler thread and a concurrent streaming worker)
    restore over each other's mirrored env. A pure read needs no such
    mirror: binding ``_thread_ctx`` alone is sufficient, and the state is
    per-thread, so concurrent requests on other threads never interfere.

    Like the background worker, the scope sets
    ``block_process_env_fallback`` so a ``${VAR}`` that only the server
    process env defines does NOT expand for a named profile (fail-closed
    profile isolation). Callers that feed the expanded result to an
    outbound request must treat any value that still contains ``${...}``
    after expansion as absent (see
    ``api.streaming._drop_unresolved_routing_refs``) instead of forwarding
    the literal.

    Accepts a session-like object with ``.profile`` or a profile name.
    No-ops for default-profile sessions unless ``include_root`` is set:
    after a process-wide profile switch ``os.environ`` holds the switched-to
    profile's ``.env``, so callers that must resolve a root session's own
    ``${VAR}`` bind the root env explicitly: the launcher env captured at
    import (``_INITIAL_PROCESS_ENV``) with the root home's runtime env over
    it, matching what the root profile sees when it is active. On resolution
    failure it logs and yields with the thread's current env state untouched.
    """
    log = logger_override or logger
    raw_profile = session if isinstance(session, str) else getattr(session, "profile", "")
    profile = str(raw_profile or "").strip()
    if not profile or (profile == "default" and not include_root):
        yield
        return

    try:
        # Lazy import avoids a module-load cycle: api.config imports
        # api.profiles at module level.
        from api.config import _thread_ctx

        profile_home_path = Path(get_hermes_home_for_profile(profile))
        runtime_env = get_profile_runtime_env(profile_home_path)
        safe_runtime_env = filter_runtime_env_for_gateway_parity(runtime_env)
    except Exception:
        log.debug(
            "Failed to resolve profile env for %s profile %s; keeping the "
            "thread's current env",
            purpose,
            profile,
            exc_info=True,
        )
        yield
        return

    previous_env = getattr(_thread_ctx, "env", {})
    previous_env = dict(previous_env) if isinstance(previous_env, dict) else {}
    previous_block = bool(getattr(_thread_ctx, "block_process_env_fallback", False))
    # Any name that resolves to the root home (the legacy "default" or a renamed root alias, #1612) layers
    # the root .env over the launcher snapshot, exactly like "default".
    thread_env = dict(_INITIAL_PROCESS_ENV) if _is_root_profile(profile) else {}
    thread_env.update(safe_runtime_env)
    thread_env["HERMES_HOME"] = str(profile_home_path)
    try:
        _thread_ctx.env = thread_env
        _thread_ctx.block_process_env_fallback = True
        yield
    finally:
        _thread_ctx.block_process_env_fallback = previous_block
        if previous_env:
            _thread_ctx.env = previous_env
        else:
            _thread_ctx.env = {}


@contextmanager
def profile_env_for_active_request_readonly(
    purpose: str = "provider/model read",
    logger_override: Optional[logging.Logger] = None,
    *,
    include_root: bool = False,
):
    """Apply the active per-request profile's env to thread-local state only (#3957).

    WebUI profile switching is per-client/cookie scoped (issue #798): a browser
    on a named profile sets a ``hermes_profile`` cookie, which ``server.py``
    turns into a thread-local via ``set_request_profile()``.  This wrapper keeps
    provider-credential reads isolated to the request profile and does not touch
    process-wide environment for read-only endpoints.

    A thread-local read-only scope is used for ``/api/providers`` and
    ``/api/models`` flows that now resolve credentials through thread-local
    environment first. It also sets a context-local Hermes-home override so
    agent-side auth-store reads stay on the active profile without mutating
    process-global ``os.environ``.

    No-ops for the default/root profile, which is the common single-profile
    deployment case, unless ``include_root`` is set: callers whose Hermes Agent
    reads must not follow a streaming turn's mirrored ``HERMES_HOME`` (MCP
    runtime status/reload) bind the root profile's home explicitly too.

    Yields True when the context-local Hermes-home override is installed for
    the resolved profile, else False (no-op, older agent, or resolution error).
    """
    profile = (get_active_profile_name() or "").strip()
    if include_root and not profile:
        profile = "default"
    if not profile or (_is_root_profile(profile) and not include_root):
        yield False
        return
    try:
        from api.config import _clear_thread_env, _set_thread_env, _thread_ctx
        profile_home_path = Path(get_hermes_home_for_profile(profile))
        runtime_env = get_profile_runtime_env(profile_home_path)
        safe_runtime_env = filter_runtime_env_for_gateway_parity(runtime_env)
    except Exception:
        log = logger_override or logger
        log.debug(
            "Failed to resolve profile env for active request profile %s in %s; "
            "falling back to current env",
            profile,
            purpose,
            exc_info=True,
        )
        yield False
        return
    try:
        from hermes_constants import (
            reset_hermes_home_override,
            set_hermes_home_override,
        )
    except Exception:
        reset_hermes_home_override = None
        set_hermes_home_override = None

    thread_env = dict(safe_runtime_env)
    thread_env["HERMES_HOME"] = str(profile_home_path)
    previous_thread_env = getattr(_thread_ctx, "env", {}).copy()
    previous_block_process_env = bool(
        getattr(_thread_ctx, "block_process_env_fallback", False)
    )
    home_override_token = None
    home_override_installed = False
    _scope_token = None
    _has_scope = False
    try:
        _set_thread_env(**thread_env)
        _thread_ctx.block_process_env_fallback = True
        _secret_scope_mod = _resolve_secret_scope_module()
        _scope_token = None
        _has_scope = False
        if _secret_scope_mod is not None:
            try:
                _scope_token = _set_secret_scope_for_profile(
                    _secret_scope_mod, thread_env, profile_home_path
                )
                _has_scope = True
            except Exception:
                pass
        if set_hermes_home_override is not None:
            try:
                home_override_token = set_hermes_home_override(profile_home_path)
                home_override_installed = True
            except Exception:
                logger.debug(
                    "Failed to install Hermes-home override for active request profile %s in %s",
                    profile,
                    purpose,
                    exc_info=True,
                )
        yield home_override_installed
    finally:
        if _has_scope and _secret_scope_mod is not None:
            try:
                _secret_scope_mod.reset_secret_scope(_scope_token)
            except Exception:
                pass
        if reset_hermes_home_override is not None and home_override_installed:
            try:
                reset_hermes_home_override(home_override_token)
            except Exception:
                (logger_override or logger).debug(
                    "Failed to reset Hermes-home override for active request profile %s in %s",
                    profile,
                    purpose,
                    exc_info=True,
                )
        _thread_ctx.block_process_env_fallback = previous_block_process_env
        if previous_thread_env:
            _set_thread_env(**previous_thread_env)
        else:
            _clear_thread_env()


@contextmanager
def profile_env_for_active_request(
    purpose: str = "active request",
    logger_override: Optional[logging.Logger] = None,
):
    """Apply the active per-request profile through the legacy mirrored path.

    Some request-scoped readers still delegate into Hermes helpers that resolve
    credentials directly from process env or ``get_hermes_home()``. Those paths
    stay on the mirrored scope until they are fully audited.
    """
    profile = (get_active_profile_name() or "").strip()
    if not profile or _is_root_profile(profile):
        yield
        return
    with profile_env_for_background_worker(
        profile, purpose, logger_override=logger_override
    ):
        yield


@contextmanager
def profile_scope_for_detached_worker(
    profile_name,
    purpose: str = "detached worker",
    logger_override: Optional[logging.Logger] = None,
):
    """Bind BOTH the per-request profile TLS and the profile env on a NEW thread (#3957).

    A detached worker thread (e.g. the ``models-catalog-rebuild`` daemon that
    ``get_available_models`` spawns for a bounded rebuild) inherits neither the
    spawning request's profile thread-local (issue #798) nor its ``os.environ``.
    Without re-establishing both, the worker resolves the *default* profile:
      - profile-keyed paths (``_get_models_cache_path`` / ``_get_config_path`` /
        ``_get_auth_store_path`` / ``_models_cache_source_fingerprint``) read the
        per-request profile via ``get_active_profile_name()`` — needs the TLS;
      - credential lookups (``provider_model_ids`` / ``_lookup_custom_api_key_env``)
        read ``os.environ`` — needs the profile ``.env`` applied.

    Pass the profile name CAPTURED on the spawning thread (where the TLS is
    valid) into the worker, then enter this scope at the top of the worker body.
    It sets the request-profile TLS for this (worker) thread and applies the
    profile env via ``profile_env_for_background_worker`` for named profiles,
    restoring both on exit. An explicit default/root profile still binds the TLS
    but keeps the existing root process environment. Only an empty profile name
    is a no-op.

    Unlike ``profile_env_for_active_request`` (which reads the *current* thread's
    TLS), this temporarily replaces the worker thread's TLS and restores the exact
    previous profile afterward. That keeps nested scopes and reused executor
    threads compositional on both normal and exceptional exits.
    """
    name = (profile_name or "").strip()
    if not name:
        yield
        return
    previous_profile = getattr(_tls, "profile", None)
    set_request_profile(name)
    try:
        if _is_root_profile(name):
            yield
        else:
            with profile_env_for_background_worker(
                name, purpose, logger_override=logger_override
            ):
                yield
    finally:
        if previous_profile is None:
            clear_request_profile()
        else:
            set_request_profile(previous_profile)


def _set_hermes_home(home: Path):
    """Set HERMES_HOME env var and monkey-patch cached module-level paths.

    Every process-wide home change (startup, ``switch_profile(process_wide=True)``)
    goes through here, so the process-profile pin used for MCP routing decisions
    is updated in the same step and cannot drift from ``HERMES_HOME``.
    """
    os.environ['HERMES_HOME'] = str(home)
    _pin_process_profile_home(home)

    patch_skill_home_modules(home)

    # Patch cron/jobs module-level cache
    try:
        import cron.jobs as _cj
        _cj.HERMES_DIR = home
        _cj.CRON_DIR = home / 'cron'
        _cj.JOBS_FILE = _cj.CRON_DIR / 'jobs.json'
        _cj.OUTPUT_DIR = _cj.CRON_DIR / 'output'
    except (ImportError, AttributeError):
        logger.debug("Failed to patch cron.jobs module")

    try:
        import cron.scheduler as _cs
        _cs._hermes_home = home
        _cs._LOCK_DIR = home / 'cron'
        _cs._LOCK_FILE = _cs._LOCK_DIR / '.tick.lock'
    except (ImportError, AttributeError):
        logger.debug("Failed to patch cron.scheduler module")


def _dotenv_env_lock():
    """The process-env lock the worker/streaming mirrors take, or a no-op.

    ``api.streaming._ENV_LOCK`` is what every other writer of the provenance
    state holds; ``_reload_dotenv`` must hold it too (#9024 review round 12).
    ``init_profile_state()`` runs while ``api.config`` is still importing, and
    ``api.streaming`` imports config, so the lock is looked up in
    ``sys.modules`` instead of imported. If the module is absent no worker or
    stream can exist yet (each takes the lock from that module before its first
    env write), so there is nothing to serialise against.
    """
    module = sys.modules.get("api.streaming")
    lock = getattr(module, "_ENV_LOCK", None) if module is not None else None
    return lock if lock is not None else contextlib.nullcontext()


def _reload_dotenv(home: Path):
    """Load .env from the profile dir into os.environ with profile isolation.

    Clears env vars that were loaded from the previously active profile before
    applying the current profile's .env. This prevents API keys and other
    profile-scoped secrets from leaking across profile switches.
    """
    global _loaded_profile_env_keys, _DOTENV_OWNED_ENV_VALUES

    # Parse before taking the env lock: file I/O does not belong in a critical
    # section every concurrent stream setup waits behind. ``pending`` stays
    # ``None`` when there is no (readable) .env, which releases the previous
    # profile's keys and loads nothing.
    env_path = home / '.env'
    pending: Optional[list[tuple[str, str]]] = None
    if env_path.exists():
        try:
            parsed: list[tuple[str, str]] = []
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, v = line.split('=', 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k and v:
                        # Operator/deployment-level keys are never overridable by a
                        # profile's own .env (#4589 — prevents a contained user from
                        # disabling their isolation via HERMES_WEBUI_ISOLATED_PROFILE=0).
                        if k in _PROTECTED_ENV_KEYS:
                            logger.warning(
                                "Ignoring protected key %s in profile .env %s; "
                                "operator/deployment env takes precedence",
                                k, env_path,
                            )
                            continue
                        parsed.append((k, v))
            pending = parsed
        except Exception:
            logger.debug("Failed to reload dotenv from %s", env_path)

    # One critical section for release, baseline capture, writes and ownership
    # updates (#9024 review round 12). Without the lock, a worker finishing
    # between "drop ownership", "pop its baseline" and "restore os.environ"
    # let the baseline capture below read the worker's TEMPORARY value and
    # record it as the operator's launcher setting.
    with _dotenv_env_lock():
        # Remove keys loaded from the previous profile first, including their
        # pair-level provenance (#9024 review round 4). A key a launcher
        # exported before the dotenv writer displaced it gets that value back,
        # so a profile switch cannot erase the operator's setting (#9024
        # review round 11); a key a live worker/stream mirror still owns is
        # left to that mirror, whose own exit restores the launcher baseline.
        for key in list(_loaded_profile_env_keys):
            if _WORKER_OWNED_ENV_KEYS.get(key, 0) > 0:
                continue
            if key in _PROFILE_ENV_BASELINE:
                baseline = _PROFILE_ENV_BASELINE.pop(key)
                if baseline is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = baseline
            else:
                os.environ.pop(key, None)
        for pair in _DOTENV_OWNED_ENV_VALUES:
            _PROFILE_ENV_VALUES.pop(pair, None)
        _DOTENV_OWNED_ENV_VALUES = set()
        _loaded_profile_env_keys = set()

        if not pending:
            return
        try:
            # #9024 review round 11: the dotenv writer records the launcher
            # baseline it displaces, like the worker/streaming mirrors do. A
            # live value loaded from this profile's .env must not be read as
            # the operator's export — and with no baseline the admission
            # reader would drop the operator's setting entirely while the key
            # stays owned.
            for key, _value in pending:
                if not _profile_env_key_owned(key) and key not in _PROFILE_ENV_BASELINE:
                    _PROFILE_ENV_BASELINE[key] = os.environ.get(key)
            for key, value in pending:
                os.environ[key] = value
            _loaded_profile_env_keys = {key for key, _value in pending}
            _DOTENV_OWNED_ENV_VALUES = set(pending)
            _PROFILE_ENV_VALUES.update(pending)
        except Exception:
            _loaded_profile_env_keys = set()
            _DOTENV_OWNED_ENV_VALUES = set()
            logger.debug("Failed to reload dotenv from %s", env_path)


def init_profile_state() -> None:
    """Initialize profile state at server startup.

    Reads ~/.hermes/active_profile, sets HERMES_HOME env var, patches
    module-level cached paths.  Called once from config.py after imports.
    """
    global _active_profile
    if _is_isolated_profile_mode():
        _active_profile = _isolated_profile_name()
        home = Path(_INITIAL_HERMES_HOME).expanduser()
    else:
        _active_profile = _read_active_profile_file()
        home = get_active_hermes_home()
    _set_hermes_home(home)  # also pins the process-profile home (MCP routing anchor)
    install_cron_scheduler_profile_isolation()
    _reload_dotenv(home)
    _named_launch_home_readings()  # the Agent's reading of the launch home's .env, recorded now (Agent on sys.path)
    _install_operator_env_as_agent_launch_env()


def _install_operator_env_as_agent_launch_env() -> None:
    """Build the Agent's launch-profile secret scopes from ``operator_env()`` (frozen here), not
    from the live ``os.environ``, which holds another profile's values while that profile's
    worker, chat turn or save runs. Patches the private
    ``tui_gateway.launch_profile_policy._launch_env``; when it is absent, logs and keeps the
    Agent's default (the live env).

    When the launcher sourced the root ``.env`` (``HERMES_HOME`` unset or the root; ctl.sh sources
    ``${HERMES_HOME:-$HOME/.hermes}/.env``) it also leaves out the values equal to that file (read
    as the Agent reads it, as ctl.sh decodes it, or as a shell's ``set -a; . file`` exports it), by
    value as ``operator_env()`` does for a named launch home. Root's scope reads the file itself; a
    named launch profile (a saved active profile) gets exactly those keys from the current file each
    time its launch env is built, under its own ``.env``. Either way a key changed or removed in
    Settings applies without a restart."""
    try:
        from tui_gateway import launch_profile_policy as _lpp
    except Exception:
        return  # no Agent launch-profile scopes to feed
    if not callable(getattr(_lpp, '_launch_env', None)):
        logger.warning("Hermes Agent has no launch_profile_policy._launch_env; "
                       "launch-profile secret scopes keep reading the live process env")
        return
    root_env = Path(_DEFAULT_HERMES_HOME) / '.env'
    # In order of preference when several match: the Agent's reading, ctl.sh's (double-quoted \n \r \t decoded),
    # a shell's (escapes kept literal; the Agent's reader read that way up to v0.23.5, not since v0.23.6).
    readers = (_agent_env_file_reader(), _launcher_dotenv_values, _shell_sourced_dotenv_values)
    root_readings: list[dict[str, str]] = []
    if not _INITIAL_HERMES_HOME or _is_root_profile_home(_INITIAL_HERMES_HOME):
        root_readings = [reader(root_env) for reader in readers]
        if not any(root_readings):
            logger.debug("No readable root .env values to leave out of the frozen launch env")
    launch_env = operator_env()
    # Each key is re-read the way it matched, so a saved active named profile keeps the value base gave it.
    root_keys: dict[str, int] = {}
    for k, v in launch_env.items():
        index = _matching_reading(k, v, root_readings)
        if index is not None:
            root_keys[k] = index
    frozen = {k: v for k, v in launch_env.items() if k not in root_keys}
    if not root_keys or _is_root_profile_home(get_process_profile_home()):
        _lpp._launch_env = lambda: dict(frozen)
        return

    def _launch_env_with_current_root_values() -> dict[str, str]:
        env = dict(frozen)
        for index in sorted(set(root_keys.values())):
            current = readers[index](root_env)
            env.update({k: current[k] for k, i in root_keys.items() if i == index and k in current})
        return env

    _lpp._launch_env = _launch_env_with_current_root_values


def _pin_process_profile_home(home: Path) -> None:
    """Record the profile home this process serves as its own, for WebUI and Hermes Agent.

    Called from ``_set_hermes_home()`` so startup and process-wide profile switches
    keep one owner for the value. Hermes Agent keys MCP connections and registry
    overlays by profile only when a task serves a *routed* profile: the context-local
    Hermes-home override differs from the process home. Streaming turns mirror their
    profile into ``os.environ['HERMES_HOME']`` for legacy readers, which makes every
    turn's own profile look like the process profile, so same-named MCP servers of
    different profiles share one bare-name connection. Agents exposing
    ``hermes_constants.pin_process_hermes_home`` take a stable anchor instead; older
    agents keep following the env var, and ``get_process_profile_home()`` still gives
    WebUI the anchor to detect that skew.
    """
    global _PROCESS_PROFILE_HOME
    _PROCESS_PROFILE_HOME = str(home)
    try:
        import hermes_constants
        pin = getattr(hermes_constants, 'pin_process_hermes_home', None)
        if callable(pin):
            pin(str(home))
    except Exception:
        logger.debug("Hermes Agent process-home pin unavailable", exc_info=True)


def get_process_profile_home() -> Path:
    """Return the profile home this WebUI process serves as its own (stable per process)."""
    if _PROCESS_PROFILE_HOME:
        return Path(_PROCESS_PROFILE_HOME)
    if _INITIAL_HERMES_HOME:
        return Path(_INITIAL_HERMES_HOME).expanduser()
    return _DEFAULT_HERMES_HOME


def switch_profile(name: str, *, process_wide: bool = True) -> dict:
    """Switch the active profile.

    Validates the profile exists, updates process state, patches module caches,
    reloads .env, and reloads config.yaml.

    In isolated profile mode, switching to a different profile is rejected (403).
    Switching to the isolated profile itself is allowed (idempotent).

    Args:
        name: Profile name to switch to.
        process_wide: If True (default), updates the process-global
            _active_profile.  Set to False for per-client switches from the
            WebUI where the profile is managed via cookie + thread-local (#798).

    Returns: {'profiles': [...], 'active': name}
    Raises ValueError when profile doesn't exist, RuntimeError when agent is running,
    PermissionError in isolated mode for cross-profile switches.
    """
    global _active_profile

    # In isolated profile mode, reject switching to other profiles
    if _is_isolated_profile_mode():
        active = _isolated_profile_name()
        if name != active:
            raise PermissionError(
                f"Profile switching is not allowed in isolated profile mode. "
                f"Currently pinned to profile '{active}'."
            )

    # Import here to avoid circular import at module load
    from api.config import STREAMS, STREAMS_LOCK, reload_config

    # Process-wide profile switches mutate HERMES_HOME, module-level path caches,
    # os.environ-backed .env keys, and the global config cache. Keep those blocked
    # while any agent stream is active. Per-client WebUI switches are cookie/TLS
    # scoped (process_wide=False) and do not mutate those globals, so users can
    # leave a running session in one profile and start work in another (#1700).
    if process_wide:
        with STREAMS_LOCK:
            if len(STREAMS) > 0:
                raise RuntimeError(
                    'Cannot switch profiles while an agent is running. '
                    'Cancel or wait for it to finish.'
                )

    # Resolve profile directory
    if _is_isolated_profile_mode():
        home = Path(_INITIAL_HERMES_HOME).expanduser()
    elif _is_root_profile(name):
        home = _DEFAULT_HERMES_HOME
    else:
        home = _resolve_named_profile_home(name)
        if not home.is_dir():
            raise ValueError(f"Profile '{name}' does not exist.")

    # The skill-stats cache is deliberately left alone here (#7940). A profile's
    # counts come from its own config.yaml and SKILL.md files, so which profile
    # is active changes none of them, and the mtime probe catches real changes.
    with _profile_lock:
        if process_wide:
            global _active_profile
            _active_profile = name
            _set_hermes_home(home)
            _reload_dotenv(home)

    if process_wide:
        # Write sticky default for CLI consistency
        try:
            ap_file = _DEFAULT_HERMES_HOME / 'active_profile'
            ap_file.write_text('' if _is_root_profile(name) else name, encoding='utf-8')
        except Exception:
            logger.debug("Failed to write active profile file")

        # Reload config.yaml from the new profile
        reload_config()

    # Return profile-specific defaults so frontend can apply them.
    # For process_wide=False (per-client switch), read the target profile's
    # config.yaml directly from disk rather than from _cfg_cache (process-global),
    # since reload_config() was intentionally skipped.
    if process_wide:
        from api.config import get_config
        cfg = get_config()
    else:
        # Direct disk read — does not touch _cfg_cache. config.yaml keeps raw
        # ``${VAR}`` references (#8032), so expand them under the TARGET
        # profile's env binding (root included: a worker's mirrored env must
        # not resolve root's references) before handing defaults to the
        # frontend; otherwise New Chat would send the literal placeholders.
        try:
            cfg = load_profile_config(home)
        except Exception:
            cfg = {}
    model_cfg = cfg.get('model', {})
    default_model = None
    default_model_provider = None
    if isinstance(model_cfg, str):
        default_model = model_cfg
    elif isinstance(model_cfg, dict):
        default_model = model_cfg.get('default')
        default_model_provider = model_cfg.get('provider')
    # A reference the target profile can't resolve stays a literal ``${VAR}``
    # after expansion; never hand that placeholder to New Chat (#8032).
    if isinstance(default_model, str) and '${' in default_model:
        default_model = None
    if isinstance(default_model_provider, str) and '${' in default_model_provider:
        default_model_provider = None

    # Read the target profile's workspace directly from *home* rather than via
    # get_last_workspace() which routes through the thread-local/process-global active
    # profile — both of which still point to the OLD profile during process_wide=False
    # switches (the Set-Cookie has been sent but hasn't been processed by a new request
    # yet).  We derive workspace in priority order:
    #   1. {home}/webui_state/last_workspace.txt  (previously chosen workspace for this profile)
    #   2. cfg terminal.cwd / workspace / default_workspace keys
    #   3. Boot-time DEFAULT_WORKSPACE constant
    # Use the module-level ``Path`` (imported at line 17) rather than re-importing
    # it locally — keeps the exception fallback simple and avoids a latent NameError
    # if a future refactor moves the inner imports.
    default_workspace = None
    try:
        from api.config import DEFAULT_WORKSPACE as _DW
        from api.workspace import _resolve_path, _remote_terminal_workspace_candidate
        lw_file = home / 'webui_state' / 'last_workspace.txt'
        if lw_file.exists():
            _p = lw_file.read_text(encoding='utf-8').strip()
            if _p:
                _pp = _resolve_path(_p, profile=name)
                remote_cand = _remote_terminal_workspace_candidate(_p, profile=name)
                if remote_cand is not None or _pp.is_dir():
                    default_workspace = str(_pp)
        if default_workspace is None:
            for _key in ('workspace', 'default_workspace'):
                _v = cfg.get(_key)
                if _v:
                    _pp = _resolve_path(str(_v), profile=name)
                    remote_cand = _remote_terminal_workspace_candidate(str(_v), profile=name)
                    if remote_cand is not None or _pp.is_dir():
                        default_workspace = str(_pp)
                        break
        if default_workspace is None:
            _tc = cfg.get('terminal', {})
            if isinstance(_tc, dict):
                _cwd = _tc.get('cwd', '')
                if _cwd and str(_cwd) not in ('.', ''):
                    _pp = _resolve_path(str(_cwd), profile=name)
                    remote_cand = _remote_terminal_workspace_candidate(str(_cwd), profile=name)
                    if remote_cand is not None or _pp.is_dir():
                        default_workspace = str(_pp)
        if default_workspace is None:
            default_workspace = str(_DW)
    except Exception:
        try:
            from api.config import DEFAULT_WORKSPACE as _DW2
            default_workspace = str(_DW2)
        except Exception:
            default_workspace = str(Path.home())

    return {
        'profiles': list_profiles_api(),
        'active': name,
        'is_default': _is_root_profile(name),
        'default_model': default_model,
        'default_model_provider': default_model_provider,
        'default_workspace': default_workspace,
    }


# Cache entry: (enabled, compat, mtime_ns, hard_expiry, org, validated_at).
# mtime_ns/org are the change-detection snapshot taken before the compute;
# validated_at is when the entry was last confirmed (or written).
_SKILLS_STATS_CACHE: dict[Path, tuple[int, int, int, float, str | None, float]] = {}
_SKILLS_STATS_CACHE_TTL = 300.0  # seconds — long because invalidate_profile_skills_stats() handles programmatic changes

# Stale-while-revalidate window (#7940). The stat-only probe still walks the
# whole skill tree (thousands of stat() calls on a large library), so running
# it on EVERY call made the probe itself the dominant /api/profiles cost —
# that was the remaining half of #7940 after the cache-survives-switch and
# no-list_profiles_api pieces landed. Inside the window a hit serves purely
# from memory (zero I/O); past it a hit returns the stale counts immediately
# and revalidates on a background thread. Bound on out-of-band (CLI/git)
# staleness: REVALIDATE_AFTER + one probe/compute (~seconds), versus the old
# per-call guarantee. Programmatic changes stay immediate via
# invalidate_profile_skills_stats(). Sized >> _LIST_PROFILES_CACHE_TTL (4s) so a
# steady poll costs ~1 probe per 30s per profile instead of one per rebuild,
# and << TTL (300s) so the hard safety net is unaffected.
_SKILLS_STATS_REVALIDATE_AFTER = 30.0
_SKILLS_STATS_REVALIDATE_INFLIGHT: set[Path] = set()
_SKILLS_STATS_REVALIDATE_GUARD = threading.Lock()
_SKILLS_STATS_GENERATION = 0


def invalidate_profile_skills_stats() -> None:
    """Drop all cached skill stats and fence off computes that started earlier."""
    global _SKILLS_STATS_GENERATION
    with _SKILLS_STATS_REVALIDATE_GUARD:
        _SKILLS_STATS_GENERATION += 1
        _SKILLS_STATS_CACHE.clear()


def _publish_skills_stats(profile_dir: Path, generation: int, entry: tuple) -> None:
    """Publish unless an invalidation landed after ``generation`` was captured."""
    with _SKILLS_STATS_REVALIDATE_GUARD:
        if generation == _SKILLS_STATS_GENERATION:
            _SKILLS_STATS_CACHE[profile_dir] = entry

# Per-profile compute locks (#5364). Without these, concurrent cold-startup
# requests (ThreadingHTTPServer runs one OS thread per request) all miss the
# unlocked _SKILLS_STATS_CACHE at once and each walks + parses the whole skill
# tree simultaneously — a thundering herd that stalled workers 57–70s under
# Docker overlay2. A per-profile lock lets independent profiles compute in
# parallel while collapsing concurrent misses on the SAME profile to a single
# shared compute (double-checked locking below). The lock registry is guarded by
# its own meta-lock and is bounded by the (small) number of profiles.
_SKILLS_STATS_LOCKS: dict[Path, threading.Lock] = {}
_SKILLS_STATS_LOCKS_GUARD = threading.Lock()


def _skills_stats_lock_for(profile_dir: Path) -> threading.Lock:
    """Return (creating if needed) the per-profile compute lock for profile_dir.

    profile_dir must already be resolved so distinct spellings of the same
    directory share one lock.
    """
    with _SKILLS_STATS_LOCKS_GUARD:
        lock = _SKILLS_STATS_LOCKS.get(profile_dir)
        if lock is None:
            lock = threading.Lock()
            _SKILLS_STATS_LOCKS[profile_dir] = lock
        return lock


def _active_org_marker(skills_dir: Path) -> str | None:
    """The org whose mirror counts, read the way the agent's index walk reads it.

    None when there is no marker, or no agent to gate on it.
    """
    try:
        from agent.skill_utils import read_active_org_id
    except Exception:
        return None
    try:
        return read_active_org_id(skills_dir)
    except Exception:
        return None


def _skill_tree_max_mtime_ns(skills_dir: Path, config_path: Path) -> int:
    """Return the max st_mtime_ns across config.yaml, skill dirs, and SKILL.md files."""
    max_ns = 0
    try:
        if config_path.exists():
            max_ns = max(max_ns, config_path.stat().st_mtime_ns)
    except OSError:
        pass
    if not skills_dir.is_dir():
        return max_ns
    try:
        from agent.skill_utils import EXCLUDED_SKILL_DIRS, SKILL_SUPPORT_DIRS
    except Exception:
        EXCLUDED_SKILL_DIRS = frozenset()
        SKILL_SUPPORT_DIRS = frozenset()
    try:
        # Directory mtimes catch nested out-of-band deletes that leave file mtimes unchanged.
        # followlinks=True mirrors agent.skill_utils.iter_skill_index_files (the compute
        # path), so a symlinked skill directory is descended into and edits to its target
        # SKILL.md change the probe value — otherwise such edits would stay stale up to the TTL.
        for root, dirnames, filenames in os.walk(skills_dir, followlinks=True):
            root_path = Path(root)
            # Prune the SAME trees iter_skill_index_files prunes (.git/.venv/
            # node_modules/site-packages + skill support dirs), so a skill that
            # vendors a dependency tree doesn't make this every-call probe walk
            # thousands of irrelevant files and defeat the cache's perf goal.
            has_skill_md = "SKILL.md" in filenames
            dirnames[:] = [
                d for d in dirnames
                if d not in EXCLUDED_SKILL_DIRS
                and not (has_skill_md and d in SKILL_SUPPORT_DIRS)
            ]
            try:
                max_ns = max(max_ns, root_path.stat().st_mtime_ns)
            except OSError:
                pass
            for dirname in dirnames:
                try:
                    max_ns = max(max_ns, (root_path / dirname).stat().st_mtime_ns)
                except OSError:
                    pass
            if "SKILL.md" in filenames:
                try:
                    max_ns = max(max_ns, (root_path / "SKILL.md").stat().st_mtime_ns)
                except OSError:
                    pass
    except Exception:
        pass
    return max_ns


def _compute_profile_skills_stats(profile_dir: Path) -> tuple[int, int]:
    """Compute (enabled_count, compatible_count) by reading and parsing all SKILL.md files."""
    skills_dir = profile_dir / "skills"
    if not skills_dir.is_dir():
        return (0, 0)

    try:
        from agent.skill_utils import iter_skill_index_files, parse_frontmatter, skill_matches_platform
    except ImportError as exc:
        logger.debug("agent.skill_utils unavailable; reporting skill stats as unknown: %s", exc)
        # agent source not mounted (two-container Docker,
        # HERMES_WEBUI_CHAT_BACKEND=gateway): this must never 500 GET
        # /api/profiles (#7305). Report the skill stats as unknown — a stable
        # (0, 0) — instead of keeping a partial shadow of agent.skill_utils
        # here: a local re-implementation cannot preserve the index walk's
        # exclusions, frontmatter-name identity or platform filtering, so any
        # count it produced would be inaccurate. The UI omits the skills line
        # when the total is 0, so the profile picker stays fully usable.
        return (0, 0)

    disabled = set()
    try:
        # Expanded under the profile's own env (#8032: ``disabled: ${VAR}``
        # stays a reference on disk), then decoded like the Skills reader does
        # (a serialized ``'["a","b"]'`` string is a list, #7120).
        skills_cfg = load_profile_config(profile_dir).get("skills")
        if isinstance(skills_cfg, dict):
            # Align with get_disabled_skill_names(platform="webui") behavior:
            platform_disabled = (skills_cfg.get("platform_disabled") or {}).get("webui")
            if platform_disabled is not None:
                disabled_val = platform_disabled
            else:
                disabled_val = skills_cfg.get("disabled")

            if disabled_val is not None:
                parse_list = getattr(sys.modules.get("agent.skill_utils"), "parse_config_string_list", None)
                if parse_list is not None:
                    disabled_val = parse_list(disabled_val)
                elif isinstance(disabled_val, str):
                    disabled_val = [disabled_val]
                disabled = {str(v).strip() for v in disabled_val if str(v).strip()}
    except Exception:
        pass

    seen_names = set()
    enabled_count = 0
    compatible_count = 0

    for skill_md in iter_skill_index_files(skills_dir, "SKILL.md"):
        try:
            content = skill_md.read_text(encoding="utf-8")[:4000]
            frontmatter, _ = parse_frontmatter(content)
            if not skill_matches_platform(frontmatter):
                continue
            name = frontmatter.get("name", skill_md.parent.name)[:64]
            if name in seen_names:
                continue
            seen_names.add(name)

            compatible_count += 1
            if name not in disabled:
                enabled_count += 1
        except Exception:
            pass

    return (enabled_count, compatible_count)


def _maybe_trigger_skills_stats_revalidate(profile_dir: Path) -> None:
    """Start a single-flight background revalidate for a stale cache entry."""
    with _SKILLS_STATS_REVALIDATE_GUARD:
        if profile_dir in _SKILLS_STATS_REVALIDATE_INFLIGHT:
            return
        _SKILLS_STATS_REVALIDATE_INFLIGHT.add(profile_dir)
    try:
        _start_skills_stats_revalidate_thread(profile_dir)
    except Exception:
        logger.debug("skills-stats revalidate spawn failed for %s", profile_dir, exc_info=True)
        with _SKILLS_STATS_REVALIDATE_GUARD:
            _SKILLS_STATS_REVALIDATE_INFLIGHT.discard(profile_dir)


def _start_skills_stats_revalidate_thread(profile_dir: Path) -> None:
    """Spawn the daemon worker (seam for tests: patch to run synchronously)."""
    threading.Thread(
        target=_revalidate_skills_stats_worker, args=(profile_dir,), daemon=True
    ).start()


def _revalidate_skills_stats_worker(profile_dir: Path) -> None:
    """Re-probe one stale entry off the request thread and republish it.

    Runs under the per-profile compute lock so it can never duplicate a
    concurrent synchronous miss; skips silently when one is already in flight
    (the sync path will publish fresh data anyway). Never extends the hard
    expiry on a no-change probe — the TTL safety net must still fire.
    """
    import time
    try:
        lock = _skills_stats_lock_for(profile_dir)
        if not lock.acquire(blocking=False):
            return
        try:
            generation = _SKILLS_STATS_GENERATION
            cached = _SKILLS_STATS_CACHE.get(profile_dir)
            if cached is None:
                return  # .clear()ed since the trigger — next request sync-misses
            enabled, compat, old_mtime_ns, expiry, old_org, _ = cached
            skills_dir = profile_dir / "skills"
            config_path = profile_dir / "config.yaml"
            # Snapshot BEFORE compute (same TOCTOU rule as the sync path).
            new_mtime_ns = _skill_tree_max_mtime_ns(skills_dir, config_path)
            new_org = _active_org_marker(skills_dir)
            now = time.time()
            if new_mtime_ns == old_mtime_ns and new_org == old_org and now < expiry:
                # No change: refresh only validated_at; keep the original hard
                # expiry so the TTL safety net still fires on schedule.
                _publish_skills_stats(profile_dir, generation, (
                    enabled, compat, old_mtime_ns, expiry, old_org, now
                ))
            else:
                res = _compute_profile_skills_stats(profile_dir)
                _publish_skills_stats(profile_dir, generation, (
                    res[0], res[1], new_mtime_ns,
                    time.time() + _SKILLS_STATS_CACHE_TTL, new_org, time.time(),
                ))
        finally:
            lock.release()
    except Exception:
        logger.debug("skills-stats background revalidate failed for %s", profile_dir, exc_info=True)
    finally:
        with _SKILLS_STATS_REVALIDATE_GUARD:
            _SKILLS_STATS_REVALIDATE_INFLIGHT.discard(profile_dir)


def _get_profile_skills_stats(profile_dir: Path) -> tuple[int, int]:
    """Calculate (enabled_count, compatible_count) with a revalidating mtime cache.

    Stale-while-revalidate (#7940): a fresh-window hit serves with zero I/O; a
    stale hit returns immediately and re-probes on a background thread. The
    probe + full compute still run — just off the request path — so out-of-band
    (CLI/git) changes surface within ~REVALIDATE_AFTER + one probe, while
    programmatic changes stay immediate via invalidate_profile_skills_stats(). The
    TTL remains the hard upper bound that forces a synchronous recompute even
    when the probe can't see a change (mtime-preserving git checkout).
    """
    import time
    profile_dir = Path(profile_dir).resolve()
    now = time.time()
    skills_dir = profile_dir / "skills"
    config_path = profile_dir / "config.yaml"

    # Read via .get() (not membership-check + index) so a concurrent
    # _SKILLS_STATS_CACHE.clear() on another thread can't raise KeyError
    # between the `in` test and the lookup.
    cached = _SKILLS_STATS_CACHE.get(profile_dir)
    if cached is not None:
        enabled, compat, _, expiry, cached_org, validated_at = cached
        # SWR fast path: entry inside its hard TTL serves straight from memory.
        # Within the revalidate window it is still fresh → zero I/O. Past it the
        # stale counts still answer now while a background worker re-probes —
        # the whole point is that the tree walk never runs on the request path.
        # The org marker is one small read, so an org pull stays next-call (#7972).
        if now < expiry and cached_org == _active_org_marker(skills_dir):
            if now - validated_at < _SKILLS_STATS_REVALIDATE_AFTER:
                return enabled, compat
            _maybe_trigger_skills_stats_revalidate(profile_dir)
            return enabled, compat

    # Cache miss or hard-TTL expiry — the probe runs here (and only here) so the
    # synchronous path keeps its immediate out-of-band detection on a cold or
    # expired entry. Falls through to the serialized compute below.
    current_mtime_ns = _skill_tree_max_mtime_ns(skills_dir, config_path)
    current_org = _active_org_marker(skills_dir)

    # Cache miss or hard-TTL expiry — serialize per-profile so a
    # burst of concurrent misses (cold startup) collapses to ONE compute instead
    # of a thundering herd of simultaneous os.walk + SKILL.md parses (#5364).
    lock = _skills_stats_lock_for(profile_dir)
    with lock:
        # Double-checked locking: another thread may have populated a fresh entry
        # while we waited for the lock. Reuse it when the mtime we already probed
        # still matches and the entry is within its TTL — no second compute.
        cached = _SKILLS_STATS_CACHE.get(profile_dir)
        if cached is not None:
            enabled, compat, cached_mtime_ns, expiry, cached_org, _ = cached
            if (
                current_mtime_ns == cached_mtime_ns
                and time.time() < expiry
                and cached_org == current_org
            ):
                return enabled, compat

        # Snapshot mtime BEFORE compute so any concurrent SKILL.md write during
        # the compute window causes a mismatch on the next probe instead of
        # silently serving stale data (TOCTOU).
        generation = _SKILLS_STATS_GENERATION
        new_mtime_ns = _skill_tree_max_mtime_ns(skills_dir, config_path)
        new_org = _active_org_marker(skills_dir)
        res = _compute_profile_skills_stats(profile_dir)
        # Publish counts + mtime + org + validation time in ONE tuple assignment:
        # a lock-free fast-path reader sees either the whole old entry or the
        # whole new one, never a new org tag beside pre-rewrite counts. A compute
        # overtaken by an invalidation returns its result without caching it.
        _publish_skills_stats(profile_dir, generation, (
            res[0], res[1], new_mtime_ns, time.time() + _SKILLS_STATS_CACHE_TTL, new_org, time.time()
        ))
        return res


_LIST_PROFILES_CACHE: tuple[list, float] | None = None
_LIST_PROFILES_CACHE_TTL = 4.0  # seconds. The perf(session-load-latency) pass bumped this to 60s, but that was reverted: profile-row mutations (defaults / providers / skills / gateway config) do NOT invalidate this cache, so a 60s TTL served stale profile rows for too long after such a change. 4s keeps the os.walk frequent enough that mutation→poll staleness is negligible while still making rapid dropdown re-opens free. The create/delete invalidation hooks below clear the cache immediately on those specific mutations.
_LIST_PROFILES_CACHE_LOCK = threading.Lock()


def _invalidate_list_profiles_cache() -> None:
    """Drop the cached profile list (call after create/delete/switch)."""
    global _LIST_PROFILES_CACHE
    with _LIST_PROFILES_CACHE_LOCK:
        _LIST_PROFILES_CACHE = None


def _build_profile_rows_fast() -> list | None:
    """Build the profile list WITHOUT the upstream alias scan.

    ``hermes_cli.profiles.list_profiles()`` calls ``find_alias_for_profile()``
    once per profile, which iterates every file in the wrapper dir
    (``~/.local/bin``) and ``read_text()``s each one — including large binaries
    (claude, node, uv, …). On a machine with big binaries on PATH that is
    hundreds of MB of reads PER PROFILE, which makes the compose-footer profile
    dropdown hang for many seconds.

    The WebUI never uses the alias data (``list_profiles_api`` does not return
    ``alias_name``/``alias_path``), so we replicate the cheap part of upstream's
    ``list_profiles()`` — the same per-profile metadata, the same hardcoded
    ``"default"`` name for the base home — and simply skip the alias scan.

    Returns ``None`` if the upstream cheap helpers can't be imported, so the
    caller can fall back to the original (slow but correct) path. Forward-
    compatible: if upstream fixes ``find_alias_for_profile`` this stays fast and
    correct with nothing to revert.
    """
    try:
        from hermes_cli.profiles import (
            _get_default_hermes_home,
            _get_profiles_root,
            _read_config_model,
            _check_gateway_running,
            _PROFILE_ID_RE as _UPSTREAM_PROFILE_ID_RE,
        )
    except Exception:
        return None
    # Optional exports: cores that predate the marker/tombstone helpers list
    # named profiles by directory existence and would still build correct rows
    # here. Their absence must degrade the row FILTER, not disable the whole
    # fast path (a None return drops the listing to the slow alias-scanning
    # path on every request). When a helper is absent, skip only the check it
    # would have performed — matching the producer that is actually installed.
    # Each helper is imported on its own: some Agent builds export only one of
    # the two, and a single combined import would lose the one that exists.
    try:
        from hermes_cli.profiles import named_profile_has_identity
    except Exception:
        named_profile_has_identity = None
    try:
        from hermes_cli.profiles import named_profile_is_deleted
    except Exception:
        named_profile_is_deleted = None

    def _row(home: Path, name: str, is_default: bool) -> dict:
        try:
            model, provider = _read_config_model(home)
        except Exception:
            model, provider = None, None
        try:
            gateway_running = _check_gateway_running(home)
        except Exception:
            gateway_running = False
        enabled_count, total_count = _get_profile_skills_stats(home)
        return {
            'name': name,
            'path': str(home),
            'is_default': is_default,
            'is_active': False,  # filled in by caller (cheap, varies per request)
            'gateway_running': gateway_running,
            'model': model,
            'provider': provider,
            'has_env': (home / '.env').exists(),
            'visible': _profile_visible_from_meta(home),
            'skill_count': enabled_count,
            'enabled_skills': enabled_count,
            'total_skills': total_count,
        }

    rows: list = []
    default_home = _get_default_hermes_home()
    if default_home.is_dir():
        # Upstream hardcodes the base home's display name to "default" even when
        # the directory is literally ".hermes" — match that exactly.
        rows.append(_row(default_home, 'default', True))

    profiles_root = _get_profiles_root()
    if profiles_root.is_dir():
        try:
            entries = sorted(profiles_root.iterdir())
        except OSError:
            # An unreadable profiles root cannot contribute named homes, but it
            # must not erase the default row above.
            entries = []
        for entry in entries:
            # Per-entry isolation: the native liveness helpers read sibling
            # paths, notably ``profiles/.deleted``. An unreadable entry — a
            # directory the operator cannot stat, or an unreadable tombstone
            # store that makes ``named_profile_is_deleted`` raise — must skip
            # only THAT profile. Letting the error escape takes down the whole
            # listing, including the default home that the cron aggregator
            # needs before it can return any job at all.
            try:
                if not entry.is_dir():
                    continue
                if entry.name == 'default':
                    # The base home is already listed above as 'default'.
                    continue
                if not _UPSTREAM_PROFILE_ID_RE.match(entry.name):
                    continue
                # Upstream `_iter_named_profile_dirs()` lists a dir as a profile only when it
                # carries an identity marker and is not tombstoned. This fast path used to
                # stop at "is a dir + valid id", so a marker-less shell left behind by a
                # delete (or by a recovery-artifact mkdir) showed up in the dropdown and was
                # then read by /api/crons. Match upstream here or the two lists disagree.
                # Each check runs only when the installed core exports it: a pre-marker
                # core applies neither, and filtering by a rule it does not have would
                # hide live rows it lists.
                if named_profile_has_identity is not None and not named_profile_has_identity(entry):
                    continue
                if named_profile_is_deleted is not None and named_profile_is_deleted(entry):
                    continue
                rows.append(_row(entry, entry.name, False))
            except Exception as exc:
                # Skip only this entry, but leave a trace of why it is missing.
                logger.debug("Skipping profile dir %s in fast listing: %s", entry.name, exc)
                continue

    return rows


def list_profiles_api() -> list:
    """List all profiles with metadata, serialized for JSON response.

    In isolated profile mode (HERMES_HOME points to ~/.hermes/profiles/<name>),
    returns only that single profile and skips other profiles entirely.

    Fast path: build the rows from upstream's cheap per-profile helpers and skip
    ``find_alias_for_profile`` (whose result the WebUI discards) — see
    ``_build_profile_rows_fast``. Results are cached for a short TTL so rapid
    re-opens of the compose-footer dropdown are free; the cache is busted on
    profile create/delete. Falls back to upstream ``list_profiles()`` if the
    cheap helpers are unavailable.
    """
    import time
    global _LIST_PROFILES_CACHE
    now = time.time()

    # In isolated profile mode, return only the active (isolated) profile
    if _is_isolated_profile_mode():
        active = _isolated_profile_name()
        hermes_home = Path(_INITIAL_HERMES_HOME).expanduser()
        try:
            from hermes_cli.profiles import list_profiles
            infos = list_profiles()
            # When the isolated profile is literally named "default", upstream
            # can surface the base-home row first. Only trust a row whose path
            # resolves to the same directory as the isolated startup home.
            for p in infos:
                try:
                    same_home = Path(p.path).expanduser().resolve() == hermes_home.resolve()
                except OSError:
                    same_home = False
                if p.name == active and same_home:
                    enabled_count, total_count = _get_profile_skills_stats(p.path)
                    return [{
                        'name': p.name,
                        'path': str(p.path),
                        'is_default': p.is_default,
                        'is_active': True,  # Always true in isolated mode
                        'gateway_running': p.gateway_running,
                        'model': p.model,
                        'provider': p.provider,
                        'has_env': p.has_env,
                        'visible': _profile_visible_from_meta(p.path),
                        'skill_count': enabled_count,
                        'enabled_skills': enabled_count,
                        'total_skills': total_count,
                    }]
        except (ImportError, OSError, PermissionError):
            pass
        # Fallback: construct profile dict with actual active name and hermes_home path
        enabled_count, total_count = _get_profile_skills_stats(hermes_home)
        return [{
            'name': active,
            'path': str(hermes_home),
            'is_default': active == 'default',
            'is_active': True,
            'gateway_running': False,
            'model': None,
            'provider': None,
            'has_env': (hermes_home / '.env').exists(),
            'visible': _profile_visible_from_meta(hermes_home),
            'skill_count': enabled_count,
            'enabled_skills': enabled_count,
            'total_skills': total_count,
        }]

    # Single-flight the build (#5364): hold the cache lock across the row build
    # so a cold-startup burst of concurrent requests collapses to ONE build while
    # the others wait and then serve the freshly-cached rows — instead of every
    # thread rebuilding (each walking all profiles' skill trees) at once. The
    # per-profile skills locks taken inside _build_profile_rows_fast are always
    # acquired AFTER this lock (never the reverse), so there is no deadlock.
    with _LIST_PROFILES_CACHE_LOCK:
        cached = _LIST_PROFILES_CACHE
        if cached is not None and now - cached[1] < _LIST_PROFILES_CACHE_TTL:
            rows = cached[0]
        else:
            rows = _build_profile_rows_fast()
            if rows is not None:
                _LIST_PROFILES_CACHE = (rows, time.time())

    if rows is None:
        # Fallback: cheap helpers unavailable — use the original (slow) path,
        # or the default-only dict if hermes_cli isn't importable at all.
        logger.debug(
            "list_profiles_api: fast path unavailable, falling back to "
            "upstream list_profiles() (slower)"
        )
        try:
            from hermes_cli.profiles import list_profiles
            infos = list_profiles()
        except ImportError:
            return [_default_profile_dict()]

        active = get_active_profile_name()
        result = []
        for p in infos:
            enabled_count, total_count = _get_profile_skills_stats(p.path)
            result.append({
                'name': p.name,
                'path': str(p.path),
                'is_default': p.is_default,
                'is_active': p.name == active,
                'gateway_running': p.gateway_running,
                'model': p.model,
                'provider': p.provider,
                'has_env': p.has_env,
                'visible': _profile_visible_from_meta(p.path),
                'skill_count': enabled_count,
                'enabled_skills': enabled_count,
                'total_skills': total_count,
            })
        return result

    active = get_active_profile_name()
    return [{**p, 'is_active': p['name'] == active} for p in rows]


def _profile_visible_from_meta(profile_path: Path) -> bool:
    """Return False only for an explicit boolean ``visible: false`` in profile.yaml."""
    try:
        meta_path = Path(profile_path) / 'profile.yaml'
        if not meta_path.exists():
            return True
        data = yaml.safe_load(meta_path.read_text(encoding='utf-8'))
    except Exception:
        return True
    if not isinstance(data, dict):
        return True
    visible = data.get('visible')
    return visible is not False


def _default_profile_dict() -> dict:
    """Fallback profile dict when hermes_cli is not importable."""
    enabled_count, compatible_count = _get_profile_skills_stats(_DEFAULT_HERMES_HOME)
    return {
        'name': 'default',
        'path': str(_DEFAULT_HERMES_HOME),
        'is_default': True,
        'is_active': True,
        'gateway_running': False,
        'model': None,
        'provider': None,
        'has_env': (_DEFAULT_HERMES_HOME / '.env').exists(),
        'visible': True,
        'skill_count': enabled_count,
        'enabled_skills': enabled_count,
        'total_skills': compatible_count,
    }


def _validate_profile_name(name: str):
    """Validate profile name format (matches hermes_cli.profiles upstream)."""
    if name == 'default':
        raise ValueError("Cannot create a profile named 'default' -- it is the built-in profile.")
    # Use fullmatch (not match) so a trailing newline can't sneak past the $ anchor
    if not _PROFILE_ID_RE.fullmatch(name):
        raise ValueError(
            f"Invalid profile name {name!r}. "
            "Must match [a-z0-9][a-z0-9_-]{0,63}"
        )


def _profiles_root() -> Path:
    """Return the canonical root that contains named profiles."""
    return (_DEFAULT_HERMES_HOME / 'profiles').resolve()


def _resolve_named_profile_home(name: str) -> Path:
    """Resolve a named profile to a directory under the profiles root.

    Validates *name* as a logical profile identifier first, then resolves the
    final filesystem path and enforces containment under ~/.hermes/profiles.
    """
    _validate_profile_name(name)
    profiles_root = _profiles_root()
    candidate = (profiles_root / name).resolve()
    candidate.relative_to(profiles_root)
    return candidate


def _create_profile_fallback(name: str, clone_from: str = None,
                              clone_config: bool = False) -> Path:
    """Create a profile directory without hermes_cli (Docker/standalone fallback)."""
    profile_dir = _DEFAULT_HERMES_HOME / 'profiles' / name
    if profile_dir.exists():
        raise FileExistsError(f"Profile '{name}' already exists.")

    # Bootstrap directory structure (exist_ok=False so a concurrent create raises)
    profile_dir.mkdir(parents=True, exist_ok=False)
    for subdir in _PROFILE_DIRS:
        (profile_dir / subdir).mkdir(parents=True, exist_ok=True)

    # Clone config files from source profile if requested
    if clone_config and clone_from:
        if _is_root_profile(clone_from):
            source_dir = _DEFAULT_HERMES_HOME
        else:
            source_dir = _DEFAULT_HERMES_HOME / 'profiles' / clone_from
        if source_dir.is_dir():
            for filename in _CLONE_CONFIG_FILES:
                src = source_dir / filename
                if src.exists():
                    shutil.copy2(src, profile_dir / filename)

    return profile_dir


# Provider → .env variable name mapping.
# When a user supplies an API key during profile creation in the WebUI,
# the key must be written to the profile's .env file so that Hermes Agent's
# provider layer can read it — config.yaml model.api_key is not consumed.
_PROVIDER_ENV_MAP: dict[str, str] = {
    "kimi-coding": "KIMI_API_KEY",
    "kimi-coding-cn": "KIMI_CN_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "google": "GEMINI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "xai": "XAI_API_KEY",
    "groq": "GROQ_API_KEY",
    "minimax": "MINIMAX_API_KEY",
    "minimax-cn": "MINIMAX_CN_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "zai": "ZAI_API_KEY",
    "dashscope": "DASHSCOPE_API_KEY",
    "kilocode": "KILOCODE_API_KEY",
    "cerebras": "CEREBRAS_API_KEY",
    "github-copilot": "COPILOT_GITHUB_TOKEN",
    "nous": "NOUS_API_KEY",
}


def _resolve_env_var_for_provider(provider: Optional[str]) -> Optional[str]:
    """Return the .env variable name for *provider*, or the generic fallback."""
    if not provider:
        return None
    return _PROVIDER_ENV_MAP.get(str(provider).strip().lower())


def _upsert_dotenv_line(env_path: Path, key: str, value: str) -> None:
    """Write or replace a KEY=value line in a dotenv file.

    Reads existing lines; if *key* already exists its value is replaced.
    Otherwise a new line is appended.  The file (and parent dirs) are created
    when they do not exist yet.
    """
    env_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    except Exception:
        lines = []

    new_line = f"{key}={value}"
    found = False
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k, _ = stripped.split("=", 1)
            if k.strip() == key:
                new_lines.append(new_line)
                found = True
                continue
        new_lines.append(line)

    if not found:
        new_lines.append(new_line)

    try:
        env_path.write_text("\n".join(new_lines).rstrip("\n") + "\n", encoding="utf-8")
    except Exception as exc:
        logger.error("Failed to write %s to %s: %s", key, env_path, exc)
        raise


def _write_api_key_to_dotenv(
    profile_dir: Path,
    api_key: str,
    model_provider: Optional[str] = None,
) -> None:
    """Write *api_key* to the profile's .env under the correct variable name.

    If *model_provider* is known, the key is stored under the provider-specific
    env var (e.g. ``KIMI_API_KEY``); otherwise it falls back to a generic
    ``HERMES_API_KEY`` that the user can rename later.
    """
    env_var = _resolve_env_var_for_provider(model_provider)
    if not env_var:
        env_var = "HERMES_API_KEY"
        logger.info(
            "No provider→env mapping for %r; writing API key as %s",
            model_provider,
            env_var,
        )

    env_path = profile_dir / ".env"
    _upsert_dotenv_line(env_path, env_var, api_key)

    # Tighten permissions so the key isn't world-readable.
    try:
        env_path.chmod(0o600)
    except Exception:
        logger.debug("Failed to chmod 0o600 on %s", env_path)


def _write_endpoint_to_config(profile_dir: Path, base_url: str = None, api_key: str = None) -> None:
    """Write base_url into config.yaml for a profile.

    API keys are intentionally NOT written to config.yaml — they belong in
    the profile's .env file instead (see ``_write_api_key_to_dotenv``).
    The *api_key* parameter is accepted for backward compatibility with
    callers that still pass it; it is silently dropped here (the caller
    should have already called ``_write_api_key_to_dotenv``).
    """
    if not base_url:
        return
    config_path = profile_dir / 'config.yaml'
    try:
        from api import yaml_compat as _yaml
    except ImportError:
        return
    cfg = {}
    if config_path.exists():
        try:
            loaded = _yaml.safe_load(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except Exception:
            logger.debug("Failed to load config from %s", config_path)
    model_section = cfg.get('model', {})
    if not isinstance(model_section, dict):
        model_section = {}
    if base_url:
        model_section['base_url'] = base_url
    cfg['model'] = model_section
    _atomic_write_text(config_path, _yaml.dump(cfg, default_flow_style=False, allow_unicode=True), encoding='utf-8')


def _clean_profile_config_value(value: Optional[str], field: str) -> Optional[str]:
    """Return a safe single-line config value or raise ValueError."""
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if any(ch in cleaned for ch in ("\x00", "\r", "\n")):
        raise ValueError(f"{field} must be a single-line value")
    if len(cleaned) > 512:
        raise ValueError(f"{field} is too long")
    return cleaned


def _split_webui_provider_model_value(default_model: Optional[str], model_provider: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Normalize WebUI-internal @provider:model picker values for config.yaml.

    Parsing is delegated to ``config._parse_provider_qualified_model_id()`` so
    this agrees with the grammar every other call site uses (#6722, #6723). A
    positional ``rsplit(":", 1)`` cannot tell a colon-tagged model
    (``@ollama:qwen3.8:27b-mtp-q8_0``) from a multi-segment custom provider ID
    (``@custom:backup:model-a``); it truncated the model name and persisted the
    fragment into profile config, which the provider API then 404'd on (#7182).
    """
    model = _clean_profile_config_value(default_model, "default_model")
    provider = _clean_profile_config_value(model_provider, "model_provider")
    if model and model.startswith("@") and ":" in model:
        from api.config import _parse_provider_qualified_model_id

        parsed = _parse_provider_qualified_model_id(model)
        if parsed:
            model_part, provider_part = parsed
            provider = provider or _clean_profile_config_value(provider_part, "model_provider")
            model = _clean_profile_config_value(model_part, "default_model")
    return model, provider


def _strip_webui_provider_prefix(model_id: object) -> str:
    """Return the bare model name from a WebUI ``@provider:model`` value.

    Uses the same shared grammar as ``_split_webui_provider_model_value()`` so a
    tagged model name survives the round trip (#7182).
    """
    value = str(model_id or "").strip()
    if value.startswith("@") and ":" in value:
        from api.config import _parse_provider_qualified_model_id

        parsed = _parse_provider_qualified_model_id(value)
        if parsed:
            return str(parsed[0] or "").strip()
    return value


def _profile_model_selection_exists(
    available_models: object,
    default_model: Optional[str],
    model_provider: Optional[str],
) -> bool:
    """Return True when a profile default model/provider exists in /api/models."""
    if not default_model and not model_provider:
        return True
    if not isinstance(available_models, dict):
        return False

    provider_seen = False
    model_seen = False
    for group in available_models.get("groups", []) or []:
        if not isinstance(group, dict):
            continue
        provider_id = str(group.get("provider_id") or "").strip()
        if model_provider and provider_id != model_provider:
            continue
        if model_provider and provider_id == model_provider:
            provider_seen = True
        all_group_models = (group.get("models") or []) + (group.get("extra_models") or [])
        for model in all_group_models:
            if not isinstance(model, dict):
                continue
            model_id = str(model.get("id") or "").strip()
            if not model_id:
                continue
            if default_model and (
                model_id == default_model
                or _strip_webui_provider_prefix(model_id) == default_model
            ):
                model_seen = True
                if model_provider:
                    return True
        if not default_model and provider_seen:
            return True

    if model_provider and not provider_seen:
        return False
    return bool(model_seen)


def _get_available_models_for_profile_validation() -> dict:
    from api.config import get_available_models

    return get_available_models()


def _validate_profile_model_selection(
    default_model: Optional[str],
    model_provider: Optional[str],
    available_models: Optional[dict] = None,
) -> None:
    """Reject profile model defaults that do not exist in the server catalog."""
    if not default_model and not model_provider:
        return
    catalog = (
        available_models
        if available_models is not None
        else _get_available_models_for_profile_validation()
    )
    if _profile_model_selection_exists(catalog, default_model, model_provider):
        return
    if default_model and model_provider:
        raise ValueError(
            f"Selected model '{default_model}' is not available for provider '{model_provider}'"
        )
    if default_model:
        raise ValueError(f"Selected model '{default_model}' is not available")
    raise ValueError(f"Selected model provider '{model_provider}' is not available")


def _write_model_defaults_to_config(
    profile_dir: Path,
    *,
    default_model: Optional[str] = None,
    model_provider: Optional[str] = None,
) -> None:
    """Write model default/provider fields into config.yaml for a profile."""
    default_model, model_provider = _split_webui_provider_model_value(default_model, model_provider)
    if not default_model and not model_provider:
        return
    config_path = profile_dir / 'config.yaml'
    try:
        from api import yaml_compat as _yaml
    except ImportError:
        return
    cfg = {}
    if config_path.exists():
        try:
            loaded = _yaml.safe_load(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except Exception:
            logger.debug("Failed to load config from %s", config_path)
    model_section = cfg.get('model', {})
    if not isinstance(model_section, dict):
        model_section = {}
    if default_model:
        model_section['default'] = default_model
    if model_provider:
        model_section['provider'] = model_provider
    cfg['model'] = model_section
    _atomic_write_text(config_path, _yaml.dump(cfg, default_flow_style=False, allow_unicode=True), encoding='utf-8')


def create_profile_api(name: str, clone_from: str = None,
                       clone_config: bool = False,
                       base_url: str = None,
                       api_key: str = None,
                       default_model: str = None,
                       model_provider: str = None) -> dict:
    """Create a new profile. Returns the new profile info dict.

    In isolated profile mode, profile creation is rejected (403).
    """
    if _is_isolated_profile_mode():
        raise PermissionError("Profile creation is not allowed in isolated profile mode.")
    _validate_profile_name(name)
    # Defense-in-depth: validate clone_from here too, even though routes.py
    # also validates it. Any caller that bypasses the HTTP layer gets protection.
    if clone_from is not None and not _is_root_profile(clone_from):
        _validate_profile_name(clone_from)
    default_model, model_provider = _split_webui_provider_model_value(default_model, model_provider)
    _validate_profile_model_selection(default_model, model_provider)

    try:
        from hermes_cli.profiles import create_profile
        create_profile(
            name,
            clone_from=clone_from,
            clone_config=clone_config,
            clone_all=False,
            no_alias=True,
        )
    except ImportError:
        _create_profile_fallback(name, clone_from, clone_config)

    # Resolve the profile directory from the profile list when possible.
    # hermes_cli and the webui runtime do not always agree on the exact root,
    # so we prefer the path returned by list_profiles_api() and fall back to the
    # standard profile location only if the profile cannot be found there yet.
    profile_path = _DEFAULT_HERMES_HOME / 'profiles' / name
    for p in list_profiles_api():
        if p['name'] == name:
            try:
                profile_path = Path(p.get('path') or profile_path)
            except Exception:
                logger.debug("Failed to parse profile path")
            break

    profile_path.mkdir(parents=True, exist_ok=True)

    # Seed bundled skills for non-cloned profiles (#2305).
    # Cloned profiles should preserve the clone-source behaviour and must not
    # receive a second bundled-skill overlay.
    if clone_from is None:
        try:
            from hermes_cli.profiles import seed_profile_skills
            seed_profile_skills(profile_path, quiet=True)
        except ImportError:
            logger.debug(
                'seed_profile_skills unavailable — bundled skills not seeded '
                'for profile %s (hermes_cli not in path)',
                name,
            )
        except Exception:
            logger.warning(
                'Bundled skills could not be seeded for profile %s; '
                'profile created successfully anyway',
                name,
                exc_info=True,
            )

    _write_endpoint_to_config(profile_path, base_url=base_url)
    if api_key:
        _write_api_key_to_dotenv(
            profile_path,
            api_key=api_key,
            model_provider=model_provider,
        )
    _write_model_defaults_to_config(
        profile_path,
        default_model=default_model,
        model_provider=model_provider,
    )

    _drop_profile_models_cache(name)
    # Invalidate cached root-profile-name lookup; create_profile may have added
    # a new profile that flips is_default semantics on the agent side (#1612).
    invalidate_profile_skills_stats()
    _invalidate_list_profiles_cache()
    _invalidate_root_profile_cache()

    # Find and return the newly created profile info.
    # When hermes_cli is not importable, list_profiles_api() also falls back
    # to the stub default-only list and won't find the new profile by name.
    # In that case, return a complete profile dict directly.
    for p in list_profiles_api():
        if p['name'] == name:
            return p
    return {
        'name': name,
        'path': str(profile_path),
        'is_default': False,
        'is_active': _active_profile == name,
        'gateway_running': False,
        'model': None,
        'provider': None,
        'has_env': (profile_path / '.env').exists(),
        'skill_count': 0,
        'enabled_skills': 0,
        'total_skills': 0,
    }


def _drop_profile_models_cache(name: str) -> None:
    """A deleted or new profile must never inherit a same-name models snapshot."""
    from api.config import _get_models_cache_path

    try:
        _get_models_cache_path(name).unlink(missing_ok=True)
    except OSError:
        logger.debug("Failed to drop models cache for profile %s", name, exc_info=True)


def delete_profile_api(name: str) -> dict:
    """Delete a profile. Switches to default first if it's the active one.

    In isolated profile mode, profile deletion is rejected (403).
    """
    if _is_isolated_profile_mode():
        raise PermissionError("Profile deletion is not allowed in isolated profile mode.")
    if _is_root_profile(name):
        raise ValueError("Cannot delete the default profile.")
    _validate_profile_name(name)

    # If deleting the active profile, switch to default first
    if _active_profile == name:
        try:
            switch_profile('default')
        except RuntimeError:
            raise RuntimeError(
                f"Cannot delete active profile '{name}' while an agent is running. "
                "Cancel or wait for it to finish."
            )

    try:
        from hermes_cli.profiles import delete_profile
        delete_profile(name, yes=True)
    except ImportError:
        # Manual fallback: just remove the directory
        import shutil
        profile_dir = _resolve_named_profile_home(name)
        if profile_dir.is_dir():
            shutil.rmtree(str(profile_dir))
        else:
            raise ValueError(f"Profile '{name}' does not exist.")

    _drop_profile_models_cache(name)
    # Drop cached root-profile-name lookup — list_profiles_api() shape changed.
    invalidate_profile_skills_stats()
    _invalidate_list_profiles_cache()
    _invalidate_root_profile_cache()
    return {'ok': True, 'name': name}
