"""
Shared pytest fixtures for webui-mvp tests.

TEST ISOLATION:
  Tests run against a SEPARATE server instance on an auto-derived test port
  with a completely separate state directory. Production data is never touched.
  The test state dir is wiped before each full test run and again on teardown.

PATH DISCOVERY:
  No hardcoded paths. Discovery order:
    1. Environment variables (HERMES_WEBUI_AGENT_DIR, HERMES_WEBUI_PYTHON, etc.)
    2. Sibling checkout heuristics relative to this repo
    3. Common install paths (~/.hermes/hermes-agent)
    4. System python3 as a last resort
"""
import copy
import json
import inspect
import multiprocessing
import os
import pathlib
import shutil
import subprocess
import sys
import time
import urllib.request
import urllib.error
import pytest

if not (3, 11) <= sys.version_info[:2] <= (3, 13):
    pytest.exit(
        "Hermes WebUI tests require Python 3.11, 3.12, or 3.13. "
        "Run ./scripts/test.sh so the repo-local supported .venv is used "
        "instead of an unsupported system python.",
        returncode=3,
    )

WINDOWS = sys.platform == "win32"
requires_fcntl = pytest.mark.skipif(
    WINDOWS,
    reason="requires fcntl-backed nonblocking pipe reads",
)
requires_fork = pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(),
    reason="requires multiprocessing fork",
)

# ── Repo root discovery ────────────────────────────────────────────────────
# conftest.py lives at <repo>/tests/conftest.py
TESTS_DIR  = pathlib.Path(__file__).parent.resolve()
REPO_ROOT  = TESTS_DIR.parent.resolve()
HOME       = pathlib.Path.home()
HERMES_HOME = pathlib.Path(os.getenv('HERMES_HOME', str(HOME / '.hermes'))).expanduser()

# Record the REAL Hermes roots (OS account home, starting HOME, starting HERMES_HOME) now,
# before anything below repoints the environment. A best-effort guard installed further down
# refuses and reports test writes into them; the HOME sandbox below is the actual prevention.
# See tests/_real_hermes_root_guard.py.
from tests import _real_hermes_root_guard as _hermes_root_guard  # noqa: E402
_hermes_root_guard.real_roots()

# ── Test server config ────────────────────────────────────────────────────
# Port and state dir auto-derive from the repo path when no env var is set,
# giving every worktree its own isolated port (20000-29999) and state directory.
# Override with HERMES_WEBUI_TEST_PORT / HERMES_WEBUI_TEST_STATE_DIR to pin;
# when HERMES_WEBUI_TEST_PORT is pinned and state dir is derived, the state dir
# appends -p<pid> so concurrent runs sharing a pinned port do not collide.

def _auto_test_port(repo_root) -> int:
    """Pick a port for the session test server.

    PARALLEL-SAFE: when ``HERMES_WEBUI_TEST_PORT`` is not pinned, grab a free
    OS-assigned ephemeral port (bind to :0, read it back, release) so that
    MULTIPLE concurrent pytest runs from the SAME worktree never collide on one
    port. The old behaviour hashed the repo path to a fixed port in 20000-29999,
    which meant a Codex/Opus gate running ``./scripts/test.sh`` from this worktree
    (to verify a change) spun a server on the SAME port as a developer's
    concurrently-running suite — and the fixture's ``_kill_port_owner(TEST_PORT)``
    at setup then reaped the other run's server mid-suite, cascading every
    HTTP-dependent test with ConnectionRefused. A per-process free port removes
    the shared resource entirely, so gates + local suite + CI shards can all run
    at once. Pin with ``HERMES_WEBUI_TEST_PORT`` for a reproducible/fixed port.
    """
    import socket
    for _ in range(10):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            except OSError:
                continue
        # Avoid the production WebUI port (8787) on the off chance the OS hands
        # it out, and stay clear of privileged ranges. Also cap below 64535 so
        # tests that derive offset ports (test_server_port_exclusivity adds up to
        # +905 to TEST_PORT) can't overflow past 65535.
        if port and port != 8787 and 1024 <= port <= 64535:
            return port
    # Fallback to the legacy repo-hash port if the OS won't hand us one.
    import hashlib
    h = int(hashlib.md5(str(repo_root).encode()).hexdigest(), 16)
    return 20000 + (h % 10000)

def _auto_state_dir_name(repo_root, port=None) -> str:
    """Per-(repo, port) state dir name.

    Including the port makes the state dir unique PER pytest PROCESS (the port is
    now a free per-process port, see _auto_test_port), so two concurrent runs
    from the same worktree — e.g. a developer's suite + a Codex/Opus gate's
    ./scripts/test.sh — get DISTINCT state dirs and never clobber each other's
    sessions/db or race on teardown rmtree. Falls back to repo-hash-only when no
    port is supplied (legacy callers). When the port is pinned, the derived state
    dir name appends -p<pid> via per_process_dir_name to isolate concurrent runs.
    """
    import hashlib
    h = hashlib.md5(str(repo_root).encode()).hexdigest()[:8]
    return f"webui-test-{h}-{port}" if port else f"webui-test-{h}"

# Whether the test port was explicitly pinned (vs auto-allocated). An auto port
# is a fresh free OS port unique to this process, so it never needs the
# _kill_port_owner() reap at setup — and reaping it would be DANGEROUS: fuser -k
# on an ephemeral-range port can match a *client* socket (or the other concurrent
# run's pytest) that merely has that local port, killing the wrong process. Only
# pinned ports (which may have a genuinely stale prior server) get the reap.
TEST_PORT_PINNED = bool(os.getenv('HERMES_WEBUI_TEST_PORT'))
TEST_PORT      = int(os.getenv('HERMES_WEBUI_TEST_PORT',
                               str(_auto_test_port(REPO_ROOT))))
TEST_BASE      = f"http://127.0.0.1:{TEST_PORT}"

# ── Test state dir: HARD-ISOLATED from production ──────────────────────────
# Test state must NEVER live inside the real Hermes home (~/.hermes or any
# HERMES_HOME), or anywhere near production profiles/files/server. Earlier this
# defaulted to ``HERMES_HOME / webui-test-<hash>`` which wrote test state INTO
# ~/.hermes/profiles/<...>/ (observed: 144 leaked webui-test-* dirs in the real
# profile home). We now anchor the default under the OS temp dir, in a dedicated
# `hermes-webui-tests/` namespace, fully outside any production tree.
import tempfile as _tempfile
_TEST_STATE_ROOT = pathlib.Path(
    os.getenv('HERMES_WEBUI_TEST_STATE_ROOT', _tempfile.gettempdir())
) / 'hermes-webui-tests'
# ``os.getenv(name, default)`` returns "" (not the default) when the variable is
# exported but empty, and ``Path("").resolve()`` is the CURRENT DIRECTORY — so a
# bare ``HERMES_WEBUI_TEST_STATE_DIR=`` pointed the test state dir at the checkout
# and teardown rmtree'd the repo. Treat an empty (or whitespace-only) value as
# unset; a non-blank value is used exactly as given (a directory name may end in
# a space, and stripping it would select, then clean, the parent directory).
_TEST_STATE_DIR_RAW = os.getenv('HERMES_WEBUI_TEST_STATE_DIR') or ''
TEST_STATE_DIR = pathlib.Path(
    _TEST_STATE_DIR_RAW if _TEST_STATE_DIR_RAW.strip()
    else str(_TEST_STATE_ROOT / _hermes_root_guard.per_process_dir_name(
        _auto_state_dir_name(REPO_ROOT, TEST_PORT), TEST_PORT_PINNED, os.getpid()
    ))
).resolve()

# Belt and braces for an explicit value: never let the session fixture (which
# rmtrees the state dir at setup and teardown) delete the checkout, anything
# above it, or anything inside it (``tests``, ``static``, a relative path).
if (TEST_STATE_DIR == REPO_ROOT
        or TEST_STATE_DIR in REPO_ROOT.parents
        or REPO_ROOT in TEST_STATE_DIR.parents):
    raise RuntimeError(
        f"REFUSING TO RUN: test state dir {TEST_STATE_DIR} is the repo checkout "
        f"({REPO_ROOT}), one of its parents, or a directory inside it, so the "
        f"state-dir cleanup would delete repository files. Unset "
        f"HERMES_WEBUI_TEST_STATE_DIR (defaults to a temp dir) or point it "
        f"outside the checkout."
    )

# Production-proximity guard: refuse to run if the resolved test state dir lands
# inside the REAL Hermes home tree — a misconfigured HERMES_WEBUI_TEST_STATE_DIR
# pointing at ~/.hermes would let tests wipe/clobber production profiles,
# sessions, and credentials on teardown. We anchor on the literal user-home
# `~/.hermes` (NOT $HERMES_HOME): HERMES_HOME is frequently overridden to a
# profile dir or, during a test run, to TEST_STATE_DIR itself — comparing
# against it would either miss a real production path or false-trip when the
# test dir legitimately lives in /tmp. A test dir under the OS temp dir is always
# allowed even if it nominally sits below a temp-rooted HERMES_HOME.
_PROD_HERMES_HOME = (HOME / '.hermes').resolve()
_TEMP_ROOT = pathlib.Path(_tempfile.gettempdir()).resolve()
# The temp-root exception only holds when the temp root is itself OUTSIDE the
# production home. If TMPDIR is (mis)configured under ~/.hermes, a "temp" path is
# still a production path — don't let it suppress the guard.
_temp_root_is_safe = not (
    _TEMP_ROOT == _PROD_HERMES_HOME or _PROD_HERMES_HOME in _TEMP_ROOT.parents
)
_under_temp = _temp_root_is_safe and (
    TEST_STATE_DIR == _TEMP_ROOT or _TEMP_ROOT in TEST_STATE_DIR.parents
)
_under_prod = TEST_STATE_DIR == _PROD_HERMES_HOME or _PROD_HERMES_HOME in TEST_STATE_DIR.parents
if _under_prod and not _under_temp:
    raise RuntimeError(
        f"REFUSING TO RUN: test state dir {TEST_STATE_DIR} is inside the production "
        f"Hermes home {_PROD_HERMES_HOME}. Tests must never touch production files. "
        f"Unset HERMES_WEBUI_TEST_STATE_DIR (defaults to a temp dir) or point it "
        f"outside ~/.hermes."
    )

TEST_WORKSPACE = TEST_STATE_DIR / 'test-workspace'

# ── Sandboxed platform-default home ────────────────────────────────────────
# The Agent's root resolver (hermes_constants.get_default_hermes_root) treats any HERMES_HOME
# inside the platform default ``Path.home()/.hermes`` as a profile of that home. Hermes agent
# sessions export TMPDIR to a scratch dir under ~/.hermes, so a test's "temp" HERMES_HOME
# resolved the REAL root and hermes_cli.profiles.create_profile wrote a real
# ~/.hermes/profiles/<name>. Point HOME (and the Agent's HERMES_REAL_HOME) at a per-session
# directory beside the state dir for the whole session, server children included, so no test
# HERMES_HOME can resolve the real root wherever its temp dir lives. Windows' native root is
# %LOCALAPPDATA%\hermes, so LOCALAPPDATA moves into the sandbox too (on every platform, so
# children see one shape). Agent checkouts under the real homes are linked in so Agent discovery
# is unchanged; Playwright keeps its browser cache.
SANDBOX_HOME = TEST_STATE_DIR.with_name(TEST_STATE_DIR.name + '-home')
_SANDBOX_HOME_CREATED = not SANDBOX_HOME.exists()
_LOCALAPPDATA = pathlib.Path(os.environ.get('LOCALAPPDATA', '').strip() or HOME / 'AppData' / 'Local')
(SANDBOX_HOME / '.hermes').mkdir(parents=True, exist_ok=True)
(SANDBOX_HOME / 'AppData' / 'Local' / 'hermes').mkdir(parents=True, exist_ok=True)
# Playwright's default browser cache follows HOME (LOCALAPPDATA on Windows), which moves here: link the real caches
# in, so Playwright's own lookup (PLAYWRIGHT_BROWSERS_PATH, npm config, XDG_CACHE_HOME) is unchanged.
_PLAYWRIGHT_CACHES = (
    (HOME / '.cache' / 'ms-playwright', '.cache/ms-playwright'),
    (HOME / 'Library' / 'Caches' / 'ms-playwright', 'Library/Caches/ms-playwright'),
    (pathlib.Path(os.environ.get('LOCALAPPDATA') or HOME / 'AppData' / 'Local') / 'ms-playwright',
     'AppData/Local/ms-playwright'),
)
# api/startup.py's last discovery step also looks for the Agent at $XDG_DATA_HOME/hermes-agent (default
# ~/.local/share). HOME moves into the sandbox, so mirror that checkout at its HOME-relative place too; an
# XDG_DATA_HOME naming a directory outside HOME needs no link (the absolute variable still resolves it).
_XDG_AGENT = pathlib.Path(
    os.environ.get('XDG_DATA_HOME', '').strip() or HOME / '.local' / 'share').expanduser() / 'hermes-agent'
_HOME_DIR_LINKS = [
    (HOME / '.hermes/hermes-agent', '.hermes/hermes-agent'),
    (HOME / 'hermes-agent', 'hermes-agent'),
    (_LOCALAPPDATA / 'hermes/hermes-agent', 'AppData/Local/hermes/hermes-agent'),
]
if _XDG_AGENT.is_relative_to(HOME):
    _HOME_DIR_LINKS.append((_XDG_AGENT, _XDG_AGENT.relative_to(HOME).as_posix()))
_LINK_FAILED = _hermes_root_guard.link_real_dirs(SANDBOX_HOME, tuple(_HOME_DIR_LINKS) + _PLAYWRIGHT_CACHES)
_PLAYWRIGHT_FALLBACK = (WINDOWS and 'AppData/Local/ms-playwright' in _LINK_FAILED
                        and _hermes_root_guard.playwright_uses_default_cache(os.environ))
if _PLAYWRIGHT_FALLBACK:  # no symlink privilege: point Playwright at the original cache directly
    os.environ['PLAYWRIGHT_BROWSERS_PATH'] = str(_PLAYWRIGHT_CACHES[2][0])
_agent_override = _hermes_root_guard.agent_dir_override(_LINK_FAILED, _HOME_DIR_LINKS, os.environ)
if _agent_override is not None:
    os.environ['HERMES_WEBUI_AGENT_DIR'] = str(_agent_override)
for _path_var in ('HERMES_WEBUI_AGENT_DIR', 'HERMES_WEBUI_PYTHON'):  # '~' must keep meaning the real home
    if os.environ.get(_path_var, '').startswith('~'):
        os.environ[_path_var] = os.path.expanduser(os.environ[_path_var])
for _home_var in ('HOME', 'HERMES_REAL_HOME') + (('USERPROFILE',) if WINDOWS else ()):
    os.environ[_home_var] = str(SANDBOX_HOME)
os.environ['LOCALAPPDATA'] = str(SANDBOX_HOME / 'AppData' / 'Local')

# Publish at module level so api.config, _pytest_port.py, and any test module
# importing stateful API code during collection see the isolated test paths.
#
# Direct assignment is intentional for production-risk paths: tests that import
# api.config/api.models in the pytest process must never inherit the real
# ~/.hermes state tree before the server subprocess fixture starts.
os.environ['HERMES_WEBUI_TEST_PORT'] = str(TEST_PORT)
os.environ['HERMES_WEBUI_TEST_STATE_DIR'] = str(TEST_STATE_DIR)
os.environ['HERMES_WEBUI_STATE_DIR'] = str(TEST_STATE_DIR)
os.environ['HERMES_WEBUI_DEFAULT_WORKSPACE'] = str(TEST_WORKSPACE)
os.environ['HERMES_HOME'] = str(TEST_STATE_DIR)
# Never let a test process, or a server.py child that copies os.environ, install Agent
# dependencies into the test home (pm.install.lazy_installs_allowed / venv_sync.prepare_launch).
os.environ['HERMES_DISABLE_LAZY_INSTALLS'] = '1'
os.environ['HERMES_BASE_HOME'] = str(TEST_STATE_DIR)
# Hermes Agent sessions may inherit HERMES_CONFIG_PATH pointing at the live
# ~/.hermes/config.yaml.  Override it before any product modules are imported so
# tests that read/write config.yaml stay inside the isolated test home.
os.environ['HERMES_CONFIG_PATH'] = str(TEST_STATE_DIR / 'config.yaml')

# Model-selection env overrides must NOT leak from the runner into tests.
# get_effective_default_model() (api/config.py) treats HERMES_MODEL / OPENAI_MODEL
# / LLM_MODEL as the highest-priority default-model source — above the isolated
# test config. When the pytest process runs inside a live Hermes agent session,
# HERMES_MODEL is exported to the agent's runtime model (e.g. "opus-4.8"), which
# then overrides the sandbox config and pollutes the model picker/catalog. That
# broke test_sprint12 (default-model readback), test_issue1538 (Nous @nous:
# prefix invariant) and test_issue1567 (picker capacity/symmetry) whenever the
# suite ran on a box with HERMES_MODEL set. Strip them at module level so the
# isolated config is authoritative for the pytest process; the out-of-process
# test server env is scrubbed identically in the test_server fixture below.
for _model_env in ('HERMES_MODEL', 'OPENAI_MODEL', 'LLM_MODEL'):
    os.environ.pop(_model_env, None)

# From here on, a write-mode open/mkdir/rename/remove/rmtree/symlink/sqlite connect from this
# process that targets a real Hermes root raises, fails the test that did it, and fails the
# session. Best-effort: see the module docstring for what it does not see.
_hermes_root_guard.install([REPO_ROOT, TEST_STATE_DIR, SANDBOX_HOME, _tempfile.gettempdir()])


@pytest.fixture(autouse=True)
def _no_real_hermes_root_writes():
    """Fail the test that wrote (or tried to write) into the real Hermes root."""
    seen = len(_hermes_root_guard.VIOLATIONS)
    yield
    if len(_hermes_root_guard.VIOLATIONS) > seen:
        pytest.fail("test wrote into the real Hermes root: "
                    + "; ".join(_hermes_root_guard.VIOLATIONS[seen:]), pytrace=False)


def _record_guard_failure(session, problems: list) -> None:
    session.exitstatus = pytest.ExitCode.TESTS_FAILED
    message = "REAL HERMES ROOT CHANGED DURING THIS TEST RUN:\n  " + "\n  ".join(problems)
    reporter = session.config.pluginmanager.get_plugin('terminalreporter')
    if reporter is not None:
        from _pytest.reports import TestReport
        report = TestReport(
            nodeid='real-hermes-root-guard',
            location=('', 0, 'real Hermes root guard'),
            keywords={},
            outcome='failed',
            longrepr=message,
            when='collect',
        )
        reporter.stats.setdefault('error', []).append(report)
    else:
        sys.stderr.write(message + "\n")


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session, exitstatus):
    problems = _hermes_root_guard.finish()
    if problems:
        _record_guard_failure(session, problems)
    if _SANDBOX_HOME_CREATED:
        shutil.rmtree(SANDBOX_HOME, ignore_errors=True)  # links are removed, never followed


@pytest.fixture(autouse=True)
def _isolate_hermes_config_path():
    """Keep profile/.env side effects from leaking the live config path across tests."""
    isolated_config_path = str(TEST_STATE_DIR / 'config.yaml')
    os.environ['HERMES_CONFIG_PATH'] = isolated_config_path
    yield
    os.environ['HERMES_CONFIG_PATH'] = isolated_config_path


# TEST_STATE_DIR is both the live test server's state dir and the in-process
# HERMES_HOME of the default profile, so a state.db one test leaves there is
# inherited by every later test and by the server. A real Agent SessionDB opened
# there (for example by a fake-Agent streaming worker) creates the Agent schema,
# whose unique title index made test_gateway_sync's INSERT OR REPLACE fixtures
# silently delete their own rows. Tests that need a shared state.db create it
# themselves (see test_gateway_sync._ensure_state_db).
_SHARED_STATE_DB_FILES = tuple(
    TEST_STATE_DIR / f"state.db{suffix}" for suffix in ("", "-wal", "-shm", "-journal")
)


def _shared_state_db_identity():
    identity = []
    for path in _SHARED_STATE_DB_FILES:
        try:
            st = path.stat()
        except OSError:
            identity.append(None)
        else:
            identity.append((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
    return tuple(identity)


@pytest.fixture(autouse=True)
def _avoid_leaking_shared_state_db():
    """Remove a shared state.db that this test created or changed.

    The files are compared by identity (inode, size, mtime) before and after the
    test. When any of them differs, the whole family is removed: state.db and its
    -wal/-shm/-journal sidecars only make sense together, so a partial removal
    could leave a database next to a WAL from another generation. A file that was
    already there and that the test left untouched is not removed. Removing a file
    that a connection still holds open is safe on POSIX: SQLite skips the
    close-time checkpoint and WAL unlink for a database file that was unlinked,
    so a late close cannot delete the WAL of a database the next test creates.
    Where the OS refuses to unlink an open file (Windows), the file is left as before.

    The name sorts first among this file's autouse fixtures, and pytest orders
    same-scope autouse fixtures from one conftest by name, so this one is set up
    first and torn down last, after cleanup_test_sessions has talked to the server.
    """
    before = _shared_state_db_identity()
    yield
    # A background cwd sync (api.state_sync.sync_session_cwd_background) that the test started can still be about to
    # open SessionDB here; deleting first and letting it recreate state.db afterwards would leak the file to the next
    # test. Drain those threads before comparing. Nothing to drain when the module was never imported.
    state_sync = sys.modules.get('api.state_sync')
    if state_sync is not None and not state_sync.drain_cwd_syncs():
        pytest.fail('background cwd sync did not finish')
    after = _shared_state_db_identity()
    if after == before:
        return
    for path in _SHARED_STATE_DB_FILES:
        try:
            path.unlink()
        except OSError:
            pass


# A test that launches `sys.executable` with an env built from scratch drops the
# suite's HERMES_DISABLE_LAZY_INSTALLS. On a machine whose Hermes Agent is a
# PM-managed install, that subprocess then installs a full Agent environment
# (~1.1 GB) into the test's temp HOME, once per test. A full local suite left
# ~16 GB behind and filled the disk. CI has no Agent checkout, so it never shows
# there. Fail the offending test by name instead, so the fix (pass
# HERMES_DISABLE_LAZY_INSTALLS=1 in the subprocess env) is obvious.
_AGENT_INSTALL_GLOBS = (
    "installs/*/environments",
    "*/installs/*/environments",
    "*/*/installs/*/environments",
)
# Tests that fake a managed install (test_managed_profile_startup) leave a few KB
# here; a real environment is hundreds of MB. Only flag the real thing.
_AGENT_INSTALL_FLAG_BYTES = 50 * 1024 * 1024


def _tree_exceeds(root, limit):
    total = 0
    stack = [str(root)]
    while stack:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
                    if total > limit:
                        return True
            except OSError:
                continue
    return False


@pytest.fixture(autouse=True)
def _no_agent_environment_installed_into_tmp_path(request):
    yield
    tmp = request.node.funcargs.get("tmp_path") if hasattr(request.node, "funcargs") else None
    if tmp is None:
        return
    tmp_root = pathlib.Path(tmp).resolve()
    hits = [
        str(p)
        for pattern in _AGENT_INSTALL_GLOBS
        for p in pathlib.Path(tmp).glob(pattern)
        # Only trees that physically live under tmp_path: a test that symlinks an
        # installs/ or environments/ dir at the real ~/.hermes must not be flagged.
        if p.resolve().is_relative_to(tmp_root) and _tree_exceeds(p, _AGENT_INSTALL_FLAG_BYTES)
    ]
    if hits:
        pytest.fail(
            "a subprocess installed a Hermes Agent environment into this test's tmp_path "
            f"({hits[0]}); pass HERMES_DISABLE_LAZY_INSTALLS=1 in the subprocess env",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _reset_password_hash_cache():
    """Reset the memoized password-hash cache around every test (#5588).

    api.auth.get_password_hash() caches the resolved hash process-wide
    (_AUTH_HASH_CACHE / _AUTH_HASH_COMPUTED) for perf — it is NOT keyed on the
    HERMES_WEBUI_PASSWORD env var. A test that sets that env var (e.g.
    test_session_static_assets.test_session_static_auth_exemption) populates the
    cache with a real hash; monkeypatch pops the env var on teardown but the
    cache stays populated, so is_auth_enabled() reads stale True and later tests
    (e.g. test_issue803's profile-cookie helpers) fail with a spurious
    "requires a request handler when auth is enabled". Invalidate before AND
    after each test so neither a pre-existing cached value nor a value this test
    populates leaks across the isolation boundary. No-op when auth is off.
    """
    try:
        from api.auth import _invalidate_password_hash_cache
    except Exception:
        _invalidate_password_hash_cache = None
    if _invalidate_password_hash_cache:
        _invalidate_password_hash_cache()
    yield
    if _invalidate_password_hash_cache:
        _invalidate_password_hash_cache()


def _strip_leaked_webui_password_env() -> None:
    """Remove a leaked HERMES_WEBUI_PASSWORD between tests (#7168 review).

    bootstrap.py runs _load_repo_dotenv() at import time, which copies values
    from the developer's real repo .env straight into os.environ. When any
    test imports bootstrap mid-session (e.g. tests/test_bootstrap_foreground.py
    via its import_bootstrap fixture), a local .env containing
    HERMES_WEBUI_PASSWORD leaks into the process environment OUTSIDE
    monkeypatch's undo scope. Every later test then sees is_auth_enabled()
    True and no-handler cookie helpers raise spurious
    "build_profile_cookie requires a request handler" errors — exactly the
    #5588 failure shape, but sourced from the repo .env instead of the hash
    cache. Tests that legitimately enable auth set the var themselves AFTER
    this strip; an intentionally-empty value ("") is preserved so
    ctl.sh-style override semantics keep working.

    HERMES_COMMAND gets the same treatment (#7168 re-gate round 7): a local
    .env carrying HERMES_COMMAND leaks past bootstrap imports and redirects
    gateway_restart._resolve_hermes_command() away from its mocked
    shutil.which result, failing every later active-profile-restart test
    with a machine-specific CLI path. Upstream code has no
    HERMES_COMMAND override, so stripping a leaked value restores exact
    upstream semantics.
    """
    if os.environ.get("HERMES_WEBUI_PASSWORD") == "":
        pass  # intentional empty override preserved for the password var
    else:
        os.environ.pop("HERMES_WEBUI_PASSWORD", None)
    os.environ.pop("HERMES_COMMAND", None)


@pytest.fixture(autouse=True)
def _strip_leaked_webui_password():
    _strip_leaked_webui_password_env()
    yield
    _strip_leaked_webui_password_env()


@pytest.fixture(autouse=True)
def _invalidate_providers_cache():
    """Clear the /api/providers TTL cache around every test (#6010).

    get_providers() caches its response for 30s keyed on profile home +
    .env/config.yaml mtimes + config fingerprint. Tests that monkeypatch auth
    state (e.g. test_issue1202_oauth_provider_status) without changing those
    key inputs would receive a stale cached result from a sibling test,
    breaking test hermeticity in the full sharded suite. Clear before AND after
    each test so no cache entry leaks across the isolation boundary.
    """
    try:
        from api.providers import invalidate_providers_cache
    except Exception:
        invalidate_providers_cache = None
    if invalidate_providers_cache:
        invalidate_providers_cache()
    yield
    if invalidate_providers_cache:
        invalidate_providers_cache()


_MISSING = object()  # sentinel: api.profiles module not loaded pre-test


@pytest.fixture(autouse=True)
def _restore_profile_home_globals():
    """Restore HERMES_HOME / HERMES_BASE_HOME after every test.

    Several tests call ``api.profiles.switch_profile()`` (or set HERMES_HOME
    directly) which mutates ``os.environ['HERMES_HOME']`` IN PLACE — not via
    monkeypatch — so the change is not auto-reverted at test teardown. In the
    normal sequential run the next test usually re-establishes its own profile so
    the leak is masked, but under pytest-shard (or pytest-randomly) the leaked
    HERMES_HOME points at a deleted tmpdir and breaks any later test whose
    config/profile resolution reads it (e.g. test_title_aux_routing's
    background-worker profile routing, which then falls back to DEFAULT_CONFIG
    where ``model`` is an empty string). Snapshotting at the conftest level fixes
    the whole class at once, regardless of which test does the leaking.
    """
    saved_home = os.environ.get('HERMES_HOME')
    saved_base = os.environ.get('HERMES_BASE_HOME')
    # Snapshot the process-global active-profile name too. Several tests call
    # switch_profile() (process_wide=True), which mutates api.profiles._active_profile
    # in place and never restores it. In a sequential run the next test usually
    # re-establishes its own profile so the leak is masked, but a test that only
    # patches a profile-scoped *path* (e.g. config._models_cache_path) without
    # setting an active profile then resolves the LEAKED profile — e.g.
    # _get_models_cache_path() returns models_cache.<leaked>.json instead of the
    # patched default path. Restoring the name here fixes the whole class.
    prof_mod_pre = sys.modules.get('api.profiles')
    # Use a sentinel so we restore whenever the module was importable pre-test,
    # independent of the value (covers a hypothetical None, though _active_profile
    # defaults to 'default'). _MISSING means "module wasn't loaded" → skip restore.
    saved_active_profile = getattr(prof_mod_pre, '_active_profile', _MISSING) if prof_mod_pre else _MISSING
    # Re-derive the cached base-home global BEFORE the test runs too: a prior
    # test's teardown ordering (monkeypatch restoring sys.modules['api.profiles']
    # after this fixture's teardown) can leave the live module's
    # _DEFAULT_HERMES_HOME stale. Fixing it at setup time guarantees each test
    # starts from a base root that matches the current (restored) env.
    _rederive_default_hermes_home()
    yield
    for key, val in (('HERMES_HOME', saved_home), ('HERMES_BASE_HOME', saved_base)):
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val
    prof_mod_post = sys.modules.get('api.profiles')
    if prof_mod_post is not None and saved_active_profile is not _MISSING:
        prof_mod_post._active_profile = saved_active_profile
        # Also clear any leaked per-request thread-local profile (issue #798).
        try:
            prof_mod_post.clear_request_profile()
        except Exception:
            pass
    _rederive_default_hermes_home()


def _rederive_default_hermes_home():
    """Recompute api.profiles._DEFAULT_HERMES_HOME from the current env.

    api.profiles caches the base home at import time. A test that re-imports
    api.profiles under a temporary HERMES_BASE_HOME (e.g. test_profile_env_isolation)
    corrupts that global to a now-deleted tmpdir, making get_hermes_home_for_profile
    resolve later tests' profiles under the dead path. Re-deriving keeps it honest.
    """
    prof_mod = sys.modules.get('api.profiles')
    if prof_mod is not None and hasattr(prof_mod, '_resolve_base_hermes_home'):
        try:
            prof_mod._DEFAULT_HERMES_HOME = prof_mod._resolve_base_hermes_home()
        except Exception:
            pass

# ── Server script: always relative to repo root ───────────────────────────
SERVER_SCRIPT = REPO_ROOT / 'server.py'
if not SERVER_SCRIPT.exists():
    raise RuntimeError(
        f"server.py not found at {SERVER_SCRIPT}. "
        "Is conftest.py in the tests/ subdirectory of the repo?"
    )

# ── Hermes agent discovery (mirrors api/startup.py::_discover_agent_identity) ──
def _looks_like_pip_style_agent_root(path):
    """The pip-style marker set of api/startup.py::_looks_like_pip_style_agent_source_root."""
    if not (path / 'cron' / 'jobs.py').exists():
        return False
    if (path / 'hermes').exists():
        return True
    hermes_cli = path / 'hermes_cli'
    return (hermes_cli / '__init__.py').exists() or (hermes_cli / 'main.py').exists()


def _discover_agent_dir() -> pathlib.Path:
    """The Agent checkout this session runs against, as api/startup.py::_discover_agent_identity picks it.

    THE SAME candidates, order and validity rule as production: HERMES_WEBUI_AGENT_DIR, the
    authoritative list (HERMES_HOME, the repo sibling, the platform default home, ~/hermes-agent,
    /usr/local/lib/hermes-agent), then the fallbacks (HOME/.hermes, $XDG_DATA_HOME/hermes-agent —
    default ~/.local/share — and the system dirs). A candidate is valid with run_agent.py; when none
    has it, the pip-style marker set still counts (as production's last pass). The sandbox mirrors
    these real homes (see _HOME_DIR_LINKS), so this selection is the checkout the runtime discovers
    inside the session; a candidate only production knows would drift the bootstrap from the runtime.
    """
    explicit = (os.getenv('HERMES_WEBUI_AGENT_DIR') or '').strip()
    if explicit:
        p = pathlib.Path(explicit).expanduser()
        if (p / 'run_agent.py').exists() or _looks_like_pip_style_agent_root(p):
            return p.resolve()
    default_hermes_home = (_LOCALAPPDATA / 'hermes') if WINDOWS else (HOME / '.hermes')
    xdg_data_home = (os.getenv('XDG_DATA_HOME') or '').strip()
    candidates = [
        HERMES_HOME / 'hermes-agent',
        REPO_ROOT.parent / 'hermes-agent',
        REPO_ROOT.parent,
        default_hermes_home / 'hermes-agent',
        HOME / 'hermes-agent',
        pathlib.Path('/usr/local/lib/hermes-agent'),
        HOME / '.hermes' / 'hermes-agent',
        (pathlib.Path(xdg_data_home).expanduser() if xdg_data_home else HOME / '.local' / 'share') / 'hermes-agent',
        pathlib.Path('/opt/hermes-agent'),
        pathlib.Path('/usr/local/hermes-agent'),
        pathlib.Path('/usr/local/share/hermes-agent'),
    ]
    for p in candidates:
        if (p / 'run_agent.py').exists():
            return p.resolve()
    for p in candidates:
        if _looks_like_pip_style_agent_root(p):
            return p.resolve()
    return None

# ── Python discovery (mirrors api/config._discover_python) ────────────────
def _discover_python(agent_dir) -> str:
    if os.getenv('HERMES_WEBUI_PYTHON'):
        return os.getenv('HERMES_WEBUI_PYTHON')
    if agent_dir:
        for venv_dir in ('venv', '.venv'):
            for subdir, binary in (('bin', 'python'), ('Scripts', 'python.exe')):
                venv_py = agent_dir / venv_dir / subdir / binary
                if venv_py.exists():
                    return str(venv_py)
    for subdir, binary in (('bin', 'python'), ('Scripts', 'python.exe')):
        local_venv = REPO_ROOT / '.venv' / subdir / binary
        if local_venv.exists():
            return str(local_venv)
    return shutil.which('python3') or shutil.which('python') or 'python3'

HERMES_AGENT = _discover_agent_dir()
if HERMES_AGENT:  # before anything imports from it: its imports write bytecode beside the code
    _hermes_root_guard.register_agent_checkout(HERMES_AGENT)
VENV_PYTHON  = _discover_python(HERMES_AGENT)

# Work dir: agent dir if found, else repo root
WORKDIR = str(HERMES_AGENT) if HERMES_AGENT else str(REPO_ROOT)

# ── Agent availability detection ─────────────────────────────────────────────
# Tests that require hermes-agent modules (cron, skills, approval, chat/stream)
# are skipped when the agent isn't installed, instead of failing with 500 errors.
AGENT_AVAILABLE = HERMES_AGENT is not None

def _check_agent_modules():
    """Verify hermes-agent Python modules are actually importable."""
    if not HERMES_AGENT:
        return False
    # Check with the checkout on sys.path, the way the code under test sees it:
    # api.config appends the discovered Agent dir at import (later in this file),
    # and the server runs with the checkout as its working directory. Without it,
    # imports fall back to the venv's editable-install finder, which maps only the
    # top-level modules that existed at install time, so a module the Agent added
    # later (hermes_yaml, imported by cron.jobs) failed here and every
    # requires_agent_modules test skipped. Appended, never prepended, so WebUI's
    # own modules keep precedence; api.config's append is then a no-op.
    if str(HERMES_AGENT) not in sys.path:
        sys.path.append(str(HERMES_AGENT))
    try:
        import importlib
        # These are the modules that cause 500 errors when missing
        for mod in ['cron.jobs', 'tools.skills_tool']:
            importlib.import_module(mod)
        return True
    except (ImportError, ModuleNotFoundError):
        return False

AGENT_MODULES_AVAILABLE = _check_agent_modules()

# pytest marker: skip tests that need hermes-agent when it's not present
requires_agent = pytest.mark.skipif(
    not AGENT_AVAILABLE,
    reason="hermes-agent not found (skipping agent-dependent test)"
)
requires_agent_modules = pytest.mark.skipif(
    not AGENT_MODULES_AVAILABLE,
    reason="hermes-agent Python modules not importable (cron, skills_tool)"
)

def pytest_configure(config):
    _repo_git_guard.pytest_configure(config)  # records --basetemp for the guard (see tests/_real_repo_git_guard.py)
    if config.getoption('basetemp', default=None):  # pytest's temp tree may sit in a scratch dir under ~/.hermes
        _hermes_root_guard.allow(pathlib.Path(config.getoption('basetemp')).expanduser())
    config.addinivalue_line("markers", "requires_agent: skip when hermes-agent dir is not found")
    config.addinivalue_line("markers", "requires_agent_modules: skip when hermes-agent Python modules are not importable")
    config.addinivalue_line("markers", "requires_fcntl: skip when fcntl-backed file-descriptor operations are unavailable")
    config.addinivalue_line("markers", "requires_fork: skip when the platform lacks multiprocessing fork support")


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_report_collectionfinish(config, items):
    """Avoid pytest-shard's giant nodeid dump on sharded `-v` CI runs."""
    verbose = getattr(config.option, "verbose", 0)
    shard_total = getattr(config.option, "num_shards", 1)
    if shard_total > 1 and verbose > 0:
        config.option.verbose = 0
    try:
        yield
    finally:
        config.option.verbose = verbose


# ── Disable AWS IMDS probing for the pytest session ────────────────────────
# Background: when hermes-agent's bedrock_adapter / botocore credential chain
# runs during test execution (e.g. provider catalog enumeration triggered by
# api/config.py imports), botocore probes the EC2 Instance Metadata Service at
# 169.254.169.254 looking for an instance role. On VPS hosts where IMDS is
# reachable but rate-limited (HTTP 429) or non-responsive, this dominates wall
# time and turns a 161s test run into 600+s.
#
# Tests have no legitimate reason to call IMDS — the bedrock-related tests use
# explicit mocks or env-var creds. Setting AWS_EC2_METADATA_DISABLED before
# anything imports botocore is the supported way to silence the probe (matches
# the guard the hermes_cli/doctor.py command already uses in its parallel-probe
# block).
#
# Setting this here instead of in a fixture so it lands BEFORE any test-file
# imports trigger botocore initialisation.
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")

# ── Permanent os.execv guard for the pytest session ────────────────────────
# Several tests in tests/test_update_banner_fixes.py exercise
# api.updates._schedule_restart(), which spawns a DAEMON thread that sleeps
# for a short delay and then calls ``os.execv(sys.executable, sys.argv)``.
# Those tests monkeypatch ``os.execv`` to a no-op for the test scope, but
# monkeypatch teardown happens at test exit — if the daemon thread has not
# yet woken up by then (system load, GC pause, _apply_lock contention), the
# real ``os.execv`` is restored before the thread fires it. The daemon then
# REPLACES the pytest process image with a fresh ``pytest tests/ -q ...``
# invocation, looking from the outside like pytest "hangs at 99%" and then
# restarts the entire suite from 0% — a self-perpetuating loop.
#
# Daemon threads cannot be reliably joined from a test fixture (they live in
# ``api.updates`` module scope), so the only safe answer is to render
# ``os.execv`` permanently inert for the pytest session. Production code is
# unaffected because production never imports this conftest.
#
# Tests that need to verify execv WAS called still monkeypatch it themselves
# — their patched version takes precedence over this no-op wrapper for the
# test's lifetime, and the no-op only kicks in after teardown for daemon
# threads that wake up late.
_real_execv = os.execv

def _pytest_session_safe_execv(_exe, _args):  # pragma: no cover — never called in prod
    # Drop the call on the floor. A late-firing daemon thread from
    # _schedule_restart() must not be able to re-exec the pytest process.
    return None

os.execv = _pytest_session_safe_execv

# ── Hermetic network isolation ─────────────────────────────────────────────
# Tests must not reach the public internet. Outbound to Anthropic / OpenAI /
# Amazon / OpenRouter / etc. is forbidden by default. The test suite already
# mocks every legitimate outbound (probe_provider_endpoint, get_available_models,
# urlopen calls inside api/config.py), so a real outbound socket is either a
# missing mock, a leaked credential triggering an SDK init, or an unintended
# regression like the one PR #1970 introduced where a new code path bypassed
# an existing mock and tried to hit the real LM Studio host.
#
# This module-level monkey-patch wraps socket.create_connection so any
# non-loopback / non-RFC1918 / non-link-local / non-TEST-NET destination
# raises OSError("hermes test network isolation"). It also wraps
# socket.getaddrinfo: DNS is network, and an unbounded lookup on a slow CI
# resolver is as harmful as a connect. Only IP literals and localhost resolve;
# every other name fails at once with socket.gaierror, the way an unresolvable
# name does. Only the isolation tests themselves (test_conftest_network_isolation.py,
# test_conftest_dns_isolation.py) opt back in, via the `allow_outbound_network`
# fixture below; everything else mocks the network.
#
# Allowed destinations (silent pass-through):
#   - 127.0.0.0/8     loopback
#   - ::1             IPv6 loopback
#   - 192.168.0.0/16  RFC1918 private
#   - 10.0.0.0/8      RFC1918 private
#   - 172.16.0.0/12   RFC1918 private (16-31)
#   - 169.254.0.0/16  link-local (covers IMDS — already separately blocked
#                     by AWS_EC2_METADATA_DISABLED, but allowed at the socket
#                     layer because IMDS-using tests mock the response)
#   - 203.0.113.0/24  RFC5737 TEST-NET-3 (used as documentation IPs in tests)
#   - hostnames `localhost`, `*.local`, `*.test`, `*.example`, `*.example.com`
#     `*.example.net`, `*.example.org`, `*.invalid` (RFC2606/6761 reserved)
#     at the connect layer. Under the DNS guard only `localhost` and
#     `*.localhost` (and IP literals) resolve: a test that connects to one of
#     the other reserved names must stub socket.getaddrinfo itself.
#
# A test that opts in via the `allow_outbound_network` fixture sees the real
# socket.create_connection, socket.socket.connect and socket.getaddrinfo.
import socket as _hermes_test_socket
_REAL_CREATE_CONNECTION = _hermes_test_socket.create_connection
_REAL_SOCKET_CONNECT = _hermes_test_socket.socket.connect
_REAL_GETADDRINFO = _hermes_test_socket.getaddrinfo


def _hermes_addr_is_local(host: str) -> bool:
    """Return True for loopback / RFC1918 / link-local / reserved-TLD hosts."""
    if not isinstance(host, str):
        return False
    h = host.strip().lower()
    if not h:
        return False
    # IPv6 loopback / link-local
    # IPv6 unique-local: fc00::/7 — any address starting with fc?? or fd?? (?? = hex pair).
    # Loose "startswith('fc')" / "startswith('fd')" would also match the hostnames
    # "food.example.com" or "fdsa.test", so require the second char to be a hex
    # digit followed by either a colon or another hex digit (canonical IPv6 syntax).
    import re as _re
    if h in ('::1', '0:0:0:0:0:0:0:1') or h.startswith('fe80:') or _re.match(r'^f[cd][0-9a-f]{0,2}:', h):
        return True
    # Hostname allow-list (RFC2606/6761 reserved TLDs + localhost)
    if h == 'localhost' or h.endswith('.localhost'):
        return True
    if h.endswith('.local') or h.endswith('.test') or h.endswith('.invalid'):
        return True
    if h == 'example.com' or h.endswith('.example.com'):
        return True
    if h == 'example.net' or h.endswith('.example.net'):
        return True
    if h == 'example.org' or h.endswith('.example.org'):
        return True
    if h.endswith('.example'):
        return True
    # IPv4 — parse octets if it looks like a dotted quad
    if h[0].isdigit() and h.count('.') == 3:
        try:
            o1, o2, o3, o4 = [int(p) for p in h.split('.')]
        except ValueError:
            return False
        if o1 == 127:                          # loopback
            return True
        if o1 == 10:                           # RFC1918 10.0.0.0/8
            return True
        if o1 == 192 and o2 == 168:            # RFC1918 192.168.0.0/16
            return True
        if o1 == 172 and 16 <= o2 <= 31:       # RFC1918 172.16.0.0/12
            return True
        if o1 == 169 and o2 == 254:            # link-local 169.254.0.0/16
            return True
        if o1 == 203 and o2 == 0 and o3 == 113:  # RFC5737 TEST-NET-3
            return True
    return False


def _hermes_blocked_create_connection(address, *a, **kw):
    try:
        host = address[0]
    except (TypeError, IndexError):
        host = ""
    if _hermes_addr_is_local(host):
        return _REAL_CREATE_CONNECTION(address, *a, **kw)
    raise OSError(
        f"hermes test network isolation: outbound socket to {address!r} is blocked. "
        f"Tests should mock urllib.request.urlopen / requests / socket.create_connection. "
        f"If a test genuinely needs real outbound, request the allow_outbound_network fixture."
    )


def _hermes_blocked_socket_connect(self, address):
    try:
        host = address[0]
    except (TypeError, IndexError):
        host = ""
    if _hermes_addr_is_local(host):
        return _REAL_SOCKET_CONNECT(self, address)
    raise OSError(
        f"hermes test network isolation: socket.connect to {address!r} is blocked."
    )


def _hermes_dns_free_host(host) -> bool:
    """True when getaddrinfo() can answer without a DNS query: no host, an IP literal or localhost."""
    if host is None:
        return True
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "ignore")
    h = str(host).strip().strip("[]").lower()
    if not h or h == "localhost" or h.endswith(".localhost"):
        return True
    import ipaddress as _ipaddress
    try:
        _ipaddress.ip_address(h.split("%", 1)[0])
        return True
    except ValueError:
        if h.count(".") == 3 and all(c in "0123456789." for c in h):
            try:
                _hermes_test_socket.inet_aton(h)
                return True
            except OSError:
                pass
        return False


def _hermes_blocked_getaddrinfo(host, *a, **kw):
    # DNS is network too. Blocking only connects left real lookups in place: a code path that resolves a
    # hostname before connecting (the custom-provider SSRF pre-check does) waited on the runner's resolver,
    # with no timeout, and a slow CI resolver pushed the model-catalog rebuild past its 4 s budget, so
    # tests saw the budget fallback (test_credential_pool_providers, CI shard 4). Answer at once, the way an
    # unresolvable name answers; IP literals and localhost need no DNS and pass through.
    if _hermes_dns_free_host(host):
        return _REAL_GETADDRINFO(host, *a, **kw)
    raise _hermes_test_socket.gaierror(
        _hermes_test_socket.EAI_NONAME,
        f"hermes test network isolation: DNS lookup of {host!r} is blocked. "
        f"Mock socket.getaddrinfo, or request the allow_outbound_network fixture.",
    )


_hermes_test_socket.create_connection = _hermes_blocked_create_connection
_hermes_test_socket.socket.connect = _hermes_blocked_socket_connect
_hermes_test_socket.getaddrinfo = _hermes_blocked_getaddrinfo


@pytest.fixture
def allow_outbound_network(monkeypatch):
    """Opt-in to real outbound network for the duration of one test.

    Swaps `socket.create_connection`, `socket.socket.connect` and
    `socket.getaddrinfo` back to the real (unwrapped) implementations for this test only, then monkeypatch
    teardown restores the wrapped versions. Direct swap is more reliable
    than a module-global toggle on CI runners where wrapper-closure
    lookup semantics can surprise.

    Use sparingly. Only the isolation tests themselves use it; the previous
    test_dns_resolution_failure case was rewritten to mock socket.getaddrinfo
    instead, which is fully hermetic.
    """
    monkeypatch.setattr(_hermes_test_socket, "create_connection", _REAL_CREATE_CONNECTION)
    monkeypatch.setattr(_hermes_test_socket.socket, "connect", _REAL_SOCKET_CONNECT)
    monkeypatch.setattr(_hermes_test_socket, "getaddrinfo", _REAL_GETADDRINFO)
    yield


# ── Real-checkout git guard ─────────────────────────────────────────────────
# Installed once here, like the network guard above: see tests/_real_repo_git_guard.py.
from tests import _real_repo_git_guard as _repo_git_guard  # noqa: E402

from api.config import _AGENT_DIR as _PRODUCTION_AGENT_DIR  # noqa: E402  (the runtime's own discovery)

_repo_git_guard.install(REPO_ROOT, HERMES_AGENT, _PRODUCTION_AGENT_DIR)
pytest_runtest_logstart = _repo_git_guard.pytest_runtest_logstart
pytest_runtest_makereport = _repo_git_guard.pytest_runtest_makereport


@pytest.fixture
def allow_real_repo_git(monkeypatch):
    """Opt in to real mutating git against the checkout for one test."""
    monkeypatch.setattr(subprocess, 'Popen', _repo_git_guard.REAL_POPEN)
    yield


# ── Host git config isolation for the git-credential tests (#8931) ───────────
# Opt-in through ``pytestmark = pytest.mark.usefixtures("isolated_host_git_config")``
# (tests/test_update_git_security.py, tests/test_workspace_git.py). Why and how:
# tests/_git_host_config_isolation.py.
from tests import _git_host_config_isolation as _host_git_isolation  # noqa: E402


@pytest.fixture
def host_git(request, monkeypatch, tmp_path_factory):
    """The git a test's children would run without the isolation shim.

    Parametrize indirectly with ``EMULATED_HOST_WITH_SENTINEL_HELPERS`` to run
    the test on an emulated developer machine whose system and global git config
    name a sentinel credential helper.
    """
    if os.name == "nt":
        return None
    if getattr(request, "param", None) == _host_git_isolation.EMULATED_HOST_WITH_SENTINEL_HELPERS:
        real = _host_git_isolation.resolve_host_git()
        if real is None or not _host_git_isolation.git_supports_config_redirects(real.executable):
            pytest.skip("emulating host git config needs Git 2.32+ (GIT_CONFIG_SYSTEM)")
        return _host_git_isolation.emulate_host_with_sentinel_helpers(
            monkeypatch, tmp_path_factory.mktemp("emulated-host"),
        )
    return _host_git_isolation.resolve_host_git()


@pytest.fixture
def isolated_host_git_config(host_git, monkeypatch, tmp_path_factory):
    """Run this test's git children without the host's system/global git config.

    POSIX only: the shim is a shell script, which Windows' CreateProcess would not
    find as ``git``.
    """
    if host_git is None:
        return None
    # Real host git, even when host_git is the emulated one: its wrapper execs it.
    real = _host_git_isolation.resolve_host_git()
    _host_git_isolation.require_config_redirects((real or host_git).executable)
    return _host_git_isolation.isolate_git_from_host_config(
        monkeypatch, tmp_path_factory.mktemp("host-git-isolation"), host_git,
    )


# ── Environment isolation for tests ────────────────────────────────────────
# HERMES_WEBUI_SKIP_ONBOARDING is set by hosting providers (e.g. Agent37) and
# by some isolated test harnesses to short-circuit the onboarding wizard.
# When it leaks into the pytest environment, tests that exercise the wizard
# code paths (apply_onboarding_setup, etc.) fail because the function returns
# early without writing config files.
#
# This autouse fixture removes the variable for the test session. Tests that
# specifically need to validate the SKIP_ONBOARDING short-circuit can opt back
# in with `monkeypatch.setenv("HERMES_WEBUI_SKIP_ONBOARDING", "1")`.
@pytest.fixture(autouse=True, scope="session")
def _strip_skip_onboarding_env():
    prior = os.environ.pop("HERMES_WEBUI_SKIP_ONBOARDING", None)
    yield
    if prior is not None:
        os.environ["HERMES_WEBUI_SKIP_ONBOARDING"] = prior

def pytest_collection_modifyitems(config, items):
    """Auto-skip agent-dependent tests when hermes-agent is not available.

    Instead of requiring markers on every test function, we pattern-match
    test names to known categories that depend on hermes-agent modules.
    This keeps the test files clean and ensures new cron/skills tests
    get auto-skipped without manual annotation.
    """
    if AGENT_MODULES_AVAILABLE:
        return  # everything available, run all tests

    # Exact list of tests known to fail without hermes-agent.
    # These hit server endpoints that import cron.jobs, tools.skills_tool,
    # or require a running agent backend — returning 500 without the agent.
    _AGENT_DEPENDENT_TESTS = {
        # Cron endpoints (need cron.jobs module)
        'test_crons_list',
        'test_crons_list_has_required_fields',
        'test_crons_output_requires_job_id',
        'test_crons_output_real_job',
        'test_crons_run_nonexistent',
        'test_cron_create_success',
        'test_cron_update_unknown_job_404',
        'test_cron_delete_unknown_404',
        'test_crons_output_limit_param',
        'test_delivery_options_returns_200',
        'test_delivery_options_has_platforms',
        'test_delivery_options_structure',
        'test_delivery_options_includes_common_platforms',
        'test_delivery_options_local_label',
        'test_delivery_options_survives_the_authority_module_move',
        # Skills endpoints (need tools.skills_tool module)
        'test_skills_list',
        'test_skills_list_has_required_fields',
        'test_skills_content_known',
        'test_skills_content_requires_name',
        'test_skills_search_returns_subset',
        'test_skill_save_delete_roundtrip',
        'test_skill_delete_unknown_404',
        # Agent backend (need running AIAgent)
        'test_chat_stream_opens_successfully',
        'test_approval_submit_and_respond',
        # Security redaction (flaky — session state varies across test ordering)
        'test_api_sessions_list_redacts_titles',
        # Workspace path (macOS /tmp -> /private/tmp symlink)
        'test_new_session_inherits_workspace',
        'test_workspace_add_valid',
        'test_workspace_rename',
        'test_last_workspace_updates_on_session_update',
        'test_new_session_inherits_last_workspace',
    }

    skip_marker = pytest.mark.skip(reason="requires hermes-agent (not installed)")
    skipped = 0

    for item in items:
        if item.name in _AGENT_DEPENDENT_TESTS:
            item.add_marker(skip_marker)
            skipped += 1

    if skipped:
        print(f"\nWARNING: hermes-agent not found; {skipped} agent-dependent tests will be skipped\n")


# ── Helpers ──────────────────────────────────────────────────────────────────

def _post(base, path, body=None):
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(
        base + path, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {}


def _wait_for_server(base, timeout=45, proc=None, log_path=None):
    """Poll ``base/health`` until the server reports ready, or fail fast.

    Returns ``(True, "")`` once ``/health`` returns ``status == "ok"``.

    Returns ``(False, reason)`` when the server does not come up. ``reason`` is a
    human-readable diagnostic that, crucially, includes WHY when we can tell:

    * If ``proc`` is supplied and the subprocess has already exited, we stop
      polling immediately (no point waiting out the full timeout for a process
      that is already dead) and surface its exit code.
    * If ``log_path`` is supplied, the tail of the captured server stdout/stderr
      is included so an import error / bind failure / traceback is visible
      instead of a bare "did not start" message.

    The previous implementation polled for the whole timeout regardless of
    whether the process had died, and the server's output was discarded to
    ``DEVNULL`` — so a boot failure produced a generic timeout with no clue as
    to the cause, and every HTTP-dependent test then cascaded with
    ConnectionRefused. Capturing output + early-exit detection turns that opaque
    cascade into a single actionable failure.
    """
    deadline = time.time() + timeout
    last_err = "no successful /health response"
    while time.time() < deadline:
        # Fail fast if the server subprocess has already died — don't wait out
        # the full timeout polling a port nothing is listening on.
        if proc is not None and proc.poll() is not None:
            return False, _server_boot_diagnostic(
                f"server process exited early with code {proc.returncode}",
                log_path,
            )
        try:
            with urllib.request.urlopen(base + "/health", timeout=2) as r:
                if json.loads(r.read()).get("status") == "ok":
                    return True, ""
                last_err = "/health responded but status != 'ok'"
        except Exception as e:  # noqa: BLE001 — diagnostic capture, re-raised as text
            last_err = f"{type(e).__name__}: {e}"
            time.sleep(0.3)
    return False, _server_boot_diagnostic(
        f"timed out after {timeout}s waiting for /health (last: {last_err})",
        log_path,
    )


def _server_boot_diagnostic(headline, log_path):
    """Build a boot-failure message, appending the captured server log tail."""
    parts = [headline]
    if log_path is not None:
        try:
            text = pathlib.Path(log_path).read_text(encoding="utf-8", errors="replace")
            tail = "".join(text.splitlines(keepends=True)[-40:]).strip()
            if tail:
                parts.append("---- server output (last 40 lines) ----\n" + tail)
            else:
                parts.append("(server produced no output)")
        except Exception as e:  # noqa: BLE001
            parts.append(f"(could not read server log {log_path}: {e})")
    return "\n".join(parts)


def _kill_process_tree(pid):
    """Best-effort kill for a known fixture-owned or port-owning PID."""
    if not pid or pid <= 0:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                **({"creationflags": subprocess.CREATE_NO_WINDOW}),
            )
            return
        import signal

        os.kill(pid, signal.SIGKILL)
    except Exception:
        pass


def _kill_port_owner(port):
    """Best-effort free of TEST_PORT, using a Windows-native owner lookup."""
    try:
        if sys.platform != "win32":
            subprocess.run(["fuser", "-k", f"{port}/tcp"], capture_output=True, timeout=5)
            return

        creationflags = {"creationflags": subprocess.CREATE_NO_WINDOW}
        ps_cmd = (
            "$port = " + str(port) + "; "
            "$conn = Get-NetTCPConnection -LocalPort $port -ErrorAction SilentlyContinue | "
            "Where-Object { $_.LocalAddress -in @('127.0.0.1', '::1', '0.0.0.0', '::', '::ffff:127.0.0.1') } | "
            "Select-Object -First 1 -ExpandProperty OwningProcess; "
            "if ($conn) { $conn }"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=5,
            **creationflags,
        )
        pid_text = proc.stdout.strip()
        if not pid_text:
            proc = subprocess.run(
                ["netstat", "-ano", "-p", "tcp"],
                capture_output=True,
                text=True,
                timeout=5,
                **creationflags,
            )
            port_suffixes = (f":{port}", f"[::]:{port}", f"127.0.0.1:{port}", f"[::1]:{port}")
            for line in proc.stdout.splitlines():
                parts = line.split()
                if len(parts) < 5 or parts[0].upper() != "TCP":
                    continue
                local_addr = parts[1]
                state = parts[3].upper()
                owner_pid = parts[4]
                if state == "LISTENING" and any(local_addr.endswith(suffix) for suffix in port_suffixes):
                    pid_text = owner_pid
                    break
        if pid_text:
            _kill_process_tree(int(pid_text))
    except Exception:
        pass


def _rmtree_retry(path):
    """Remove a tree, retrying transient races (Linux + Windows).

    The retry loop covers two real failure modes seen in CI/local:
      * Windows: read-only bits / lingering handles (cleared via onexc/onerror).
      * Linux: `OSError [Errno 39] Directory not empty` — a background thread or
        daemon (model-metadata fetcher, session-events watcher, profile writer)
        creates a file inside the tree WHILE shutil.rmtree is walking it, so the
        parent rmdir fails even though we just emptied it. A short retry lets the
        racing writer settle; a final ignore_errors sweep guarantees teardown
        never fails the test over a pure cleanup race (the dir is abandoned test
        state, not an assertion target).
    """
    target = pathlib.Path(path)
    if not target.exists():
        return

    def _clear_readonly(_func, entry, _exc):
        try:
            os.chmod(entry, 0o666)
            _func(entry)
        except Exception:
            raise

    rmtree_kwargs = (
        {"onexc": _clear_readonly}
        if "onexc" in inspect.signature(shutil.rmtree).parameters
        else {"onerror": _clear_readonly}
    ) if sys.platform == "win32" else {}

    attempts = 5
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            shutil.rmtree(target, **rmtree_kwargs)
            return
        except FileNotFoundError:
            return
        except Exception as exc:
            last_exc = exc
            if attempt == attempts:
                break
            time.sleep(0.3)

    # Final fallback: a concurrent-writer race (Errno 39) shouldn't fail teardown.
    # Best-effort ignore_errors sweep; if anything remains it's abandoned test
    # state under HERMES_HOME, not something a test asserts on.
    shutil.rmtree(target, ignore_errors=True)
    if not target.exists():
        return
    leftovers = []
    try:
        leftovers = [child.name for child in list(target.iterdir())[:5]]
    except Exception:
        pass
    # Don't raise — log-and-continue. Raising here turns a benign cleanup race
    # into a spurious test ERROR (the behaviour #4283-area tests hit when a
    # model-metadata background fetch repopulated the profile dir mid-teardown).
    import warnings as _warnings
    leftover_note = f" leftovers={leftovers}" if leftovers else ""
    _warnings.warn(
        f"_rmtree_retry: could not fully remove {target} after {attempts} attempts"
        f"{leftover_note} (last_exc={last_exc!r}); left for OS temp cleanup.",
        stacklevel=2,
    )


# ── Session-scoped test server ────────────────────────────────────────────────

@pytest.fixture(scope="session", autouse=True)
def test_server():
    """
    Start an isolated test server on TEST_PORT with a clean state directory.
    Paths are discovered dynamically -- no hardcoded absolute path assumptions.
    """
    # Kill any leftover process on the test port before starting.
    # Stale servers from QA harness runs or prior test sessions cause
    # conftest to think the server is already up, producing false failures.
    # ONLY for a pinned port: an auto-allocated free port is unique to this
    # process and was just confirmed free, so there's nothing stale to reap —
    # and fuser -k on an ephemeral-range port could kill an unrelated client
    # socket or a concurrent run's process (see TEST_PORT_PINNED note).
    if TEST_PORT_PINNED:
        _kill_port_owner(TEST_PORT)
        import time as _time
        _time.sleep(0.5)  # brief pause to let the port release

    # Clean slate
    if TEST_STATE_DIR.exists():
        _rmtree_retry(TEST_STATE_DIR)
    TEST_STATE_DIR.mkdir(parents=True)
    TEST_WORKSPACE.mkdir(parents=True)

    # The test home starts with no skills: nothing from the real Hermes home is
    # linked or copied in, so the test server's skill writes stay in test state.

    # Isolated cron state
    (TEST_STATE_DIR / 'cron').mkdir(parents=True, exist_ok=True)

    # Expose TEST_STATE_DIR to the test process itself so that tests which write
    # directly to state.db (e.g. test_gateway_sync.py) always use the same path
    # as the server.  Other test files (test_auth_sessions.py) may override
    # HERMES_WEBUI_STATE_DIR for their own purposes, but HERMES_WEBUI_TEST_STATE_DIR
    # is reserved for this mapping and is never overridden by individual test files.
    # Export both port and state-dir as env vars so individual test files
    # can read them without importing conftest (avoids circular imports).
    os.environ.setdefault('HERMES_WEBUI_TEST_PORT', str(TEST_PORT))
    # os.environ already set at module level above; no-op here.

    env = os.environ.copy()
    # Strip ANY real credential env var so the test subprocess never inherits
    # production creds. The test server uses a mock/isolated config — no real
    # API calls are made, no real OAuth flow runs, no real cloud SDK should
    # ever be initialised with usable credentials.
    #
    # Without this strip, a stray credential left in the runner's env was
    # observed making outbound TLS to a real provider during test runs.
    # See investigation notes in pytest-pitfalls SKILL §B.3.
    _CRED_ENV_PREFIXES = (
        # LLM providers
        'OPENROUTER_API_KEY', 'OPENAI_API_KEY', 'OPENAI_BASE_URL',
        'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN',
        'GOOGLE_API_KEY', 'GOOGLE_APPLICATION_CREDENTIALS',
        'DEEPSEEK_API_KEY', 'XIAOMI_API_KEY',
        'XAI_API_KEY', 'MISTRAL_API_KEY', 'OLLAMA_API_KEY',
        'GROQ_API_KEY', 'TOGETHER_API_KEY', 'PERPLEXITY_API_KEY',
        'CEREBRAS_API_KEY', 'COHERE_API_KEY', 'FIREWORKS_API_KEY',
        'NOUS_API_KEY', 'NOVITA_API_KEY', 'TENCENT_API_KEY',
        'BIGMODEL_API_KEY', 'GLM_API_KEY', 'STEPFUN_API_KEY',
        'MINIMAX_API_KEY', 'LM_API_KEY', 'LMSTUDIO_API_KEY',
        'AZURE_OPENAI_API_KEY', 'AZURE_OPENAI_ENDPOINT',
        # AWS — must be stripped or botocore probes IMDS / picks up real creds
        'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN',
        'AWS_PROFILE', 'AWS_BEARER_TOKEN_BEDROCK',
        # Memory providers, telemetry, dashboards
        'MEM0_API_KEY', 'HONCHO_API_KEY', 'SUPERMEMORY_API_KEY',
        # Messaging / gateway
        'TELEGRAM_BOT_TOKEN', 'DISCORD_BOT_TOKEN', 'SLACK_BOT_TOKEN',
        'SIGNAL_API_TOKEN', 'WHATSAPP_API_TOKEN',
        # Browser / image-gen / search
        'FIRECRAWL_API_KEY', 'FAL_KEY', 'TAVILY_API_KEY',
        'SERPER_API_KEY', 'BRAVE_API_KEY',
        # Github tokens (PR/issue tools shouldn't be exercised in tests)
        'GH_TOKEN', 'GITHUB_TOKEN',
    )
    for _k in list(env):
        if any(_k.startswith(p) for p in _CRED_ENV_PREFIXES):
            del env[_k]
    # Model-selection overrides must not reach the test server either. They are
    # already popped from the pytest process env at module level, but strip them
    # explicitly here so the subprocess default model comes only from the isolated
    # config / HERMES_WEBUI_DEFAULT_MODEL below — never a runner-exported
    # HERMES_MODEL (get_effective_default_model gives these env vars top priority).
    for _model_env in ('HERMES_MODEL', 'OPENAI_MODEL', 'LLM_MODEL'):
        env.pop(_model_env, None)
    # Belt-and-suspenders: keep IMDS disabled in the spawn env too (we set it
    # at module level above for the pytest process, but make it explicit here
    # so it's never accidentally cleared by an env.update later).
    env["AWS_EC2_METADATA_DISABLED"] = "true"
    # Activate the same network-isolation block in the test_server subprocess
    # that conftest.py installs in the pytest process. server.py reads this
    # env var at import time and installs an identical socket-block guard.
    # Without this, the subprocess can make outbound requests that the
    # pytest-side block can't see.
    env["HERMES_WEBUI_TEST_NETWORK_BLOCK"] = "1"
    env.update({
        "HERMES_WEBUI_WORKSPACE_GIT_DESTRUCTIVE": "1",
        # Small archive-extraction cap so the zip-bomb guard is exercisable
        # against the out-of-process test server (the real 10x-upload default is
        # ~200MB — impractical to exceed in a test). 5MB is far above any other
        # test's archive payload, so only the bomb test trips it.
        "HERMES_WEBUI_MAX_EXTRACTED_MB":  "5",
        "HERMES_WEBUI_PORT":              str(TEST_PORT),
        "HERMES_WEBUI_HOST":              "127.0.0.1",
        "HERMES_WEBUI_STATE_DIR":         str(TEST_STATE_DIR),
        "HERMES_WEBUI_DEFAULT_WORKSPACE": str(TEST_WORKSPACE),
        "HERMES_WEBUI_DEFAULT_MODEL":     "openai/gpt-5.4-mini",
        "HERMES_HOME":                    str(TEST_STATE_DIR),
        "HERMES_CONFIG_PATH":             str(TEST_STATE_DIR / 'config.yaml'),
        # Belt-and-suspenders: HERMES_BASE_HOME hard-locks _DEFAULT_HERMES_HOME
        # in api/profiles.py to the test state dir regardless of profile switching
        # or any os.environ mutation that happens inside the server process.
        # Without this, a profile switch or active_profile file in the real
        # ~/.hermes can redirect _get_active_hermes_home() out of the sandbox,
        # causing onboarding writes (config.yaml, .env) to land in the production
        # ~/.hermes/profiles/webui/ and overwrite real API keys.
        "HERMES_BASE_HOME":               str(TEST_STATE_DIR),
        "HERMES_WEBUI_PASSWORD":          "",
    })

    # Pass agent dir if discovered so server.py doesn't have to re-discover
    if HERMES_AGENT:
        env["HERMES_WEBUI_AGENT_DIR"] = str(HERMES_AGENT)

    # Capture server stdout/stderr to a temp log instead of DEVNULL so a boot
    # failure (import error, port-bind race, traceback) is diagnosable. Without
    # this, _wait_for_server could only report a bare "did not start" timeout
    # and every HTTP-dependent test then cascaded with ConnectionRefused —
    # hundreds of opaque failures from a single root cause.
    import tempfile as _tempfile
    _server_log = pathlib.Path(_tempfile.gettempdir()) / f"hermes-webui-test-server-{TEST_PORT}.log"

    # Boot the server, retrying once if it dies early or fails to bind. Boot
    # failures here are most often transient (a port not yet released by a prior
    # session, a momentary import hiccup under load), so one clean retry with a
    # fresh port-kill turns an intermittent cascade into a reliable start.
    proc = None
    boot_attempts = 2
    last_reason = ""
    for _attempt in range(1, boot_attempts + 1):
        with open(_server_log, "w", encoding="utf-8") as _logf:
            proc = subprocess.Popen(
                [VENV_PYTHON, str(SERVER_SCRIPT)],
                cwd=WORKDIR,
                env=env,
                stdout=_logf,
                stderr=subprocess.STDOUT,
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}),
            )
        # 45s (up from 20s): server.py imports the full hermes-agent, which is
        # import-heavy and can exceed 20s on a loaded runner — the old timeout
        # turned a slow-but-fine boot into a whole-suite failure.
        ok, reason = _wait_for_server(TEST_BASE, timeout=45, proc=proc, log_path=_server_log)
        if ok:
            break
        last_reason = reason
        # Tear down the failed attempt and free the port before retrying.
        try:
            _kill_process_tree(proc.pid)
            proc.wait(timeout=5)
        except Exception:
            pass
        if _attempt < boot_attempts:
            if TEST_PORT_PINNED:
                _kill_port_owner(TEST_PORT)
            time.sleep(1.0)
    else:
        pytest.fail(
            f"Test server on port {TEST_PORT} did not start after {boot_attempts} attempts.\n"
            f"  reason    : {last_reason}\n"
            f"  server.py : {SERVER_SCRIPT}\n"
            f"  python    : {VENV_PYTHON}\n"
            f"  agent dir : {HERMES_AGENT}\n"
            f"  workdir   : {WORKDIR}\n"
            f"  log       : {_server_log}\n"
        )

    yield proc

    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc.pid)

    _rmtree_retry(TEST_STATE_DIR)


# ── Test base URL ─────────────────────────────────────────────────────────────

@pytest.fixture(scope="session")
def base_url():
    return TEST_BASE


# ── Per-test model cache invalidation ────────────────────────────────────────
# The TTL cache for get_available_models() persists across tests within the
# same process. Tests that modify cfg in-memory won't trigger the mtime path,
# so the cache must be explicitly invalidated after each test that exercises
# provider/model detection.

@pytest.fixture(autouse=True)
def _invalidate_models_cache_after_test():
    """Force the TTL cache to be cleared before and after every test.

    This prevents state bleed where a test that calls get_available_models()
    populates the cache with a particular config, and the next test sees stale
    results even though it has mutated _cfg_cache in-memory.
    """
    try:
        from api.config import invalidate_models_cache
        invalidate_models_cache()
    except Exception:
        pass
    yield
    try:
        from api.config import invalidate_models_cache
        invalidate_models_cache()
    except Exception:
        pass


# ── Per-test config disk-load state restore ──────────────────────────────────
# About a hundred tests point config._get_config_path at a temp file and call
# get_config(). The path-change branch then reloads _cfg_cache from that file
# and records it in _cfg_path. monkeypatch puts _get_config_path back, but
# _cfg_path, _cfg_mtime, _cfg_fingerprint and the cache contents are the
# reload's, so the NEXT test's get_config() sees another path change and
# reloads from disk over that test's in-memory cfg override (the path-change
# branch skips the override guard). test_issue1807_codex_provider_card_live_models
# -> test_issue2513_custom_provider_remote_models fails that way as a pair
# (`assert 'custom:alpha-proxy' in {}`) and passes in the full run only because
# the tests between them happen to reset the state.

def _config_load_state_guard():
    """Snapshot config's disk-load state; when resumed, put it back."""
    from api import config
    with config._cfg_lock:
        saved = (
            config._cfg_path,
            config._cfg_mtime,
            config._cfg_fingerprint,
            copy.deepcopy(config._cfg_cache),
        )
    yield
    with config._cfg_lock:
        config._cfg_path, config._cfg_mtime, config._cfg_fingerprint, cache = saved
        config._cfg_cache.clear()
        config._cfg_cache.update(cache)


@pytest.fixture(autouse=True)
def _restore_config_load_state():
    yield from _config_load_state_guard()


# ── Per-test hermes_cli module integrity guard ───────────────────────────────
# Several tests simulate "hermes_cli unavailable / CI without the package" by
# swapping sys.modules['hermes_cli'] for a stub whose __path__ is [] (e.g.
# test_byok_model_dropdown's _install_provider_model_ids sets
# `hermes_cli.__path__ = []`), by monkeypatch.delitem-ing it, or by installing a
# meta-path finder that raises ImportError for hermes_cli.* imports. monkeypatch
# usually restores these, BUT once the REAL hermes_cli module object has its
# __path__ emptied in place — or a submodule import is attempted while the stub /
# blocking finder is installed — Python caches the broken state: a later
# `import hermes_cli.profiles` can no longer find the subpackage (empty __path__)
# even after the module object itself is restored. That is the exact chronic
# full-suite poison behind the profile-resolution failures
# (test_profile_skills_stats, test_scheduled_jobs_profile_isolation,
# test_sprint10 crons) and the "Failed to load OpenAI Codex models from
# hermes_cli" TLS-test failure — all pass in isolation, all fail only after one
# of the poisoners has run earlier in the suite.
#
# This autouse guard captures the genuine on-disk hermes_cli package once, and
# after every test restores it if sys.modules has been left with a stub, a
# missing entry, or an emptied __path__ — and purges any poisoned hermes_cli.*
# submodule entries so the next importer re-imports them cleanly from disk.
_REAL_HERMES_CLI = sys.modules.get("hermes_cli")
_REAL_HERMES_CLI_PATH = (
    list(getattr(_REAL_HERMES_CLI, "__path__", []) or [])
    if _REAL_HERMES_CLI is not None
    else []
)
# hermes_state is a sibling top-level module in the SAME agent dir as hermes_cli
# (…/hermes-agent/hermes_state.py). The same "simulate agent-package
# unavailable" tests that poison hermes_cli also leave hermes_state unimportable
# (test_v050259_sessiondb_fd_leak's `from hermes_state import SessionDB` fails
# only in the full suite, never alone), so it needs the same restore guard.
_REAL_HERMES_STATE = sys.modules.get("hermes_state")

# Some tests (e.g. test_issue1574_cron_profile_lock._activate_spawn_fake_agent)
# repoint the agent at a FAKE dir by mutating os.environ + sys.path DIRECTLY
# (not via monkeypatch) and never restore them. A later test that spawns
# server.py as a subprocess inherits the poisoned HERMES_WEBUI_AGENT_DIR /
# PYTHONPATH and the child can't import hermes_cli — the chronic
# test_tls_support::test_tls_startup_failure_fallback_to_http full-suite failure
# (subprocess ModuleNotFoundError at cron/scheduler.py's `from
# hermes_cli._subprocess_compat import ...`). Snapshot the agent-path env + the
# real sys.path entries once so the guard below can restore them.
_AGENT_PATH_ENV_KEYS = ("HERMES_WEBUI_AGENT_DIR", "PYTHONPATH", "HERMES_WEBUI_PYTHON")
_REAL_AGENT_ENV = {k: os.environ.get(k) for k in _AGENT_PATH_ENV_KEYS}
# api.config appends the discovered Agent dir to sys.path at import time. Import it
# BEFORE the snapshot so the per-test restore keeps that entry: a snapshot without it
# stripped the Agent dir after the first test, and later Agent imports fell back to the
# venv's editable-install finder, which maps only modules that existed at install time.
import api.config as _api_config_for_agent_path  # noqa: E402,F401
_REAL_SYS_PATH = list(sys.path)

# Keep the Windows restart seams inert after the suite isolation snapshots.
from api import updates as _updates

_real_windows_restart_spawn = _updates._windows_restart_spawn
_real_windows_restart_exit = _updates._windows_restart_exit


def _pytest_session_safe_windows_restart_spawn(_args, **_kwargs):  # pragma: no cover
    return None


def _pytest_session_safe_windows_restart_exit(_code):  # pragma: no cover
    return None


_updates._windows_restart_spawn = _pytest_session_safe_windows_restart_spawn
_updates._windows_restart_exit = _pytest_session_safe_windows_restart_exit


def _hermes_cli_is_healthy() -> bool:
    mod = sys.modules.get("hermes_cli")
    if mod is None or mod is not _REAL_HERMES_CLI:
        return False
    path = getattr(mod, "__path__", None)
    return bool(isinstance(path, list) and len(path) > 0)


def _hermes_cli_submodules_snapshot() -> dict:
    """The on-disk hermes_cli.* submodules currently in sys.modules, by name."""
    return {
        name: mod
        for name, mod in list(sys.modules.items())
        if name.startswith("hermes_cli.")
        and "hermes_cli" in str(getattr(mod, "__file__", None) or "")
    }


def _restore_hermes_cli_submodules(snapshot: dict) -> None:
    """Put back every snapshotted hermes_cli submodule a test deleted or replaced.

    A test that deletes hermes_cli.* entries from sys.modules and restores only the
    package makes the next ``import hermes_cli.auth`` build a SECOND module object.
    Agent modules that bound the first copy at import time keep using it
    (agent/credential_pool.py does ``import hermes_cli.auth as auth_mod`` and imports
    write_credential_pool from it), while lazy importers get the new copy. The Agent's
    auth-store lock tracks re-entrancy per module object, and flock conflicts across
    file descriptors even in one process, so one thread then holds the lock through
    one copy and waits for it through the other until the 15 s lock timeout. In the
    full suite that surfaced as provider-test "Timed out waiting for auth store lock"
    failures and a catalog-rebuild thread holding the shared test state's auth.lock
    long enough to time out the test server's /api/onboarding/status. Restoring the
    original objects, and the parent-package attributes that point at them, keeps one
    copy per module for the rest of the run.

    Only modules present before the test are restored. Two cases that are therefore not
    covered:
    - a submodule first imported while a test has the originals removed is not in the
      snapshot and keeps the copies it bound, so such a test has to block the import
      (a meta-path finder with find_spec) or remove what it imported;
    - a submodule first imported inside a ``patch.dict(sys.modules, ...)`` block leaves
      sys.modules when the block exits but stays bound as an attribute on the real
      hermes_cli package.
    """
    for name, mod in snapshot.items():
        if sys.modules.get(name) is not mod:
            sys.modules[name] = mod
    # Parent attributes only once every entry is back: a child can be listed before its
    # package (the Agent's hermes_cli.left_core_migration.* are), and must be bound on the
    # restored package, not on whatever held the package's name at that point.
    for name, mod in snapshot.items():
        parent_name, _, attr = name.rpartition(".")
        parent = sys.modules.get(parent_name)
        if parent is not None and getattr(parent, attr, None) is not mod:
            try:
                setattr(parent, attr, mod)
            except Exception:
                pass


@pytest.fixture(autouse=True)
def _restore_hermes_cli_module():
    """Restore the real hermes_cli / hermes_state packages + agent-path env after
    any test that stubbed/blocked/repointed them.

    Fixes the chronic full-suite test-isolation poison where a test that
    simulates "agent package unavailable" (or repoints the agent at a fake dir)
    leaves the real package unimportable — via a stub swap, delitem, blocking
    meta-path finder, an emptied __path__, or a leaked HERMES_WEBUI_AGENT_DIR /
    PYTHONPATH / sys.path mutation. Later tests then fail to `import
    hermes_cli.profiles`, `import hermes_state`, or spawn a server subprocess
    that can't import the agent at all.
    """
    submodules = _hermes_cli_submodules_snapshot()
    yield
    if _REAL_HERMES_CLI is not None and not _hermes_cli_is_healthy():
        # Restore the genuine package object + its real __path__.
        try:
            _REAL_HERMES_CLI.__path__ = list(_REAL_HERMES_CLI_PATH)
        except Exception:
            pass
        sys.modules["hermes_cli"] = _REAL_HERMES_CLI
        # Drop poisoned submodule entries (stubs / partially-imported) so the
        # next `import hermes_cli.<sub>` re-imports the real module from disk.
        for _name in [n for n in list(sys.modules) if n.startswith("hermes_cli.")]:
            _sub = sys.modules.get(_name)
            _subfile = getattr(_sub, "__file__", None)
            if not _subfile or "hermes_cli" not in str(_subfile):
                sys.modules.pop(_name, None)
    # Keep one object per hermes_cli submodule (see _restore_hermes_cli_submodules).
    _restore_hermes_cli_submodules(submodules)
    # Restore hermes_state if a test swapped/removed it for a stub.
    if _REAL_HERMES_STATE is not None:
        if sys.modules.get("hermes_state") is not _REAL_HERMES_STATE:
            sys.modules["hermes_state"] = _REAL_HERMES_STATE
    # Restore leaked agent-path env vars (so a later server-subprocess spawn
    # inherits the real agent dir, not a prior test's fake one).
    for _k, _v in _REAL_AGENT_ENV.items():
        if os.environ.get(_k) != _v:
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v
    # Restore the real sys.path if a test stripped the agent dir from it.
    if sys.path != _REAL_SYS_PATH:
        sys.path[:] = _REAL_SYS_PATH


# ── hermes-agent API-drift compat: tools.approval._ApprovalEntry ─────────────
# The core agent (commit 14791b4d4e, released in v2026.9.7) split tools/approval.py
# into smart/human-wait/gateway-wait modules and dropped 43 back-compat facade
# re-exports — including the module-level ``tools.approval._ApprovalEntry`` alias.
# The class itself still exists, unchanged, at ``tools.approval_gateway_wait._ApprovalEntry``
# (identical ``__init__(self, data)`` contract: threading.Event + data dict + an
# auto-stamped request_id); Agent v0.23.6 moved that module to
# ``approval.gateway_wait`` with no compat name for the old path, so both are tried.
# Several webui gateway-approval tests reference
# ``_ApprovalEntry`` through ``tools.approval`` (its pre-split public location):
# on a box with the NEW agent installed the attribute is gone (AttributeError via
# the module's PEP-562 ``__getattr__``); on an OLD agent it is still present. No
# PRODUCTION webui code imports the dropped facade (verified: api/route_approvals.py
# and api/streaming.py import only surviving names), so this is purely test-side
# coupling to a moved internal symbol.
#
# This runs as an AUTOUSE fixture (not at conftest import time) because the agent
# dir is only added to sys.path by the earlier autouse guards / server fixture —
# ``tools.approval`` is not importable at conftest module load. The backfill is
# idempotent and only aliases the class when the installed agent lacks it, using
# the exact class object the agent uses internally. It keeps the tests working
# across both the pre-split and post-split agent without touching ~22 call sites,
# and is a no-op when tools.approval isn't importable (agent absent → tests skip).
@pytest.fixture(autouse=True)
def _backfill_approval_entry_facade():
    try:
        import tools.approval as _approval_mod
    except Exception:
        return  # agent not importable here → agent-dependent tests skip anyway
    if getattr(_approval_mod, "_ApprovalEntry", None) is None:
        try:
            from api.agent_compat import agent_attr

            _entry_cls = agent_attr(
                "tools.approval_gateway_wait", "_ApprovalEntry", "approval.gateway_wait"
            )
        except Exception:
            return  # unexpected layout → let tests skip/fail loudly, don't fake it
        _approval_mod._ApprovalEntry = _entry_cls


# ── Per-test session cleanup ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def cleanup_test_sessions():
    """
    Yields a list for tests to register created session IDs.
    Deletes all registered sessions after each test.
    Resets last_workspace to the test workspace to prevent state bleed.
    Resets show_cli_sessions to its default (off) so a test that toggles it
    on can't leak that setting into a sibling test under shard ordering — the
    root cause behind the intermittent gateway_sync StopIteration flake, where a
    session was occasionally absent from /api/sessions because show_cli_sessions
    was left in an unexpected state by a prior test in the same shard.
    """
    created: list[str] = []
    # Defense-in-depth: reset the CLI-session visibility setting to its default
    # BEFORE the test runs too, not only in teardown. Teardown-only reset relies
    # on every sibling test being wrapped by this fixture AND on its teardown
    # actually completing; a pre-test reset guarantees each test starts from a
    # known visibility state regardless of what a prior test left behind. The
    # primary root-cause fix for the gateway_sync row-absence flake is the
    # commit-reliable state.db content fingerprint in the cache keys
    # (api/models.py _sqlite_content_fingerprint) — this pre-reset is belt-and-
    # suspenders against setting bleed under shard ordering.
    try:
        _post(TEST_BASE, "/api/settings", {"show_cli_sessions": False})
    except Exception:
        pass
    try:
        from api.models import clear_cli_sessions_cache
        clear_cli_sessions_cache()
    except Exception:
        pass
    yield created

    for sid in created:
        try:
            _post(TEST_BASE, "/api/session/delete", {"session_id": sid})
        except Exception:
            pass

    try:
        _post(TEST_BASE, "/api/sessions/cleanup_zero_message")
    except Exception:
        pass

    try:
        last_ws_file = TEST_STATE_DIR / "last_workspace.txt"
        last_ws_file.write_text(str(TEST_WORKSPACE), encoding='utf-8')
    except Exception:
        pass

    # Reset the CLI-session visibility setting to its default so it never bleeds
    # across tests (33 gateway_sync tests flip it on; only ~30 reset it).
    try:
        _post(TEST_BASE, "/api/settings", {"show_cli_sessions": False})
    except Exception:
        pass
    try:
        from api.models import clear_cli_sessions_cache
        clear_cli_sessions_cache()
    except Exception:
        pass


# ── Convenience helpers ────────────────────────────────────────────────────────

def make_session_tracked(created_list, ws=None):
    """
    Create a session on the test server and register it for cleanup.

    Usage:
        def test_something(cleanup_test_sessions):
            sid, ws = make_session_tracked(cleanup_test_sessions)
    """
    body = {}
    if ws:
        body["workspace"] = str(ws)
    d = _post(TEST_BASE, "/api/session/new", body)
    sid = d["session"]["session_id"]
    ws_path = pathlib.Path(d["session"]["workspace"])
    created_list.append(sid)
    return sid, ws_path
