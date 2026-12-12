"""Tests for update banner fixes — #813 (conflict recovery) and #814 (restart after update).

Covers:
  - conflict error now includes 'conflict: True' flag and actionable git command (#813)
  - successful update returns 'restart_scheduled: True' (#814)
  - _schedule_restart() spawns a daemon thread, does not block (#814)
  - apply_force_update() returns ok on clean reset path (#813)
  - /api/updates/force route exists in routes.py (#813)
  - UI: _showUpdateError and forceUpdate functions exist in ui.js (#813)
  - UI: updateError element and btnForceUpdate element exist in index.html (#813)
  - UI: success toast says 'Restarting' not 'Reloading' (#814)
  - UI: reload timeout bumped to 2500 ms to allow server restart (#814)
"""

import pathlib
import re
import threading
import time
import sys
import os
import io
import json
import subprocess
import types
import functools

import pytest

REPO = pathlib.Path(__file__).parent.parent


def read(rel):
    return (REPO / rel).read_text(encoding='utf-8')


def extract_js_function(src: str, name: str) -> str:
    match = re.search(rf'(async\s+)?function\s+{re.escape(name)}\b', src)
    assert match, f"{name}() not found"
    open_paren = src.index("(", match.start())
    paren_depth = 1
    idx = open_paren + 1
    while paren_depth > 0 and idx < len(src):
        ch = src[idx]
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth -= 1
        idx += 1
    brace = src.index("{", idx)
    depth = 0
    end = None
    for idx in range(brace, len(src)):
        ch = src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = idx + 1
                break
    assert end is not None, f"{name}() body was not balanced"
    return src[match.start():end]


@pytest.fixture(autouse=True)
def _stub_pycache_purge(monkeypatch):
    """No-op the __pycache__ purge for the update/restart tests in this module.

    _schedule_restart() purges __pycache__ before os.execv() (#3774) so the
    re-exec'd process recompiles freshly-pulled source. The real purge walks
    REPO_ROOT + _AGENT_DIR on disk — slow (~0.4 s on the agent repo's ~17k
    files) and destructive — which blows these tests' tight restart-timing
    budgets and, worse, can delay the daemon thread past monkeypatch teardown
    so it fires the REAL os.execv and corrupts the pytest worker. These tests
    exercise restart coordination/locking, not the purge (which has dedicated
    coverage in test_pycache_purge.py), so stub it to a no-op. The wiring
    (purge happens before execv) is pinned by
    test_schedule_restart_purges_pycache_before_execv, which re-patches with a
    recording spy.
    """
    import api.updates as upd
    monkeypatch.setattr(upd, "_purge_agent_pycache", lambda *a, **k: None)


def _extract_summary_cache_js():
    src = read('static/ui.js')
    function_names = [
        '_summaryStorageByteLength',
        '_summaryCacheEntriesSortedByRecency',
        '_loadStoredUpdateSummaries',
        '_persistGeneratedSummaries',
        '_rememberGeneratedSummary',
    ]
    declarations = [
        line.strip()
        for line in src.splitlines()
        if line.startswith('const WHATS_NEW_SUMMARY_STORAGE_KEY')
        or line.startswith('const WHATS_NEW_SUMMARY_STORAGE_MAX_BYTES')
    ]
    functions = [extract_js_function(src, name) for name in function_names]
    return '\n'.join(declarations + functions)


def _parse_byte_expr(expr):
    expr = expr.strip()
    if re.fullmatch(r"\d+", expr):
        return int(expr)
    if re.fullmatch(r"(?:\d+\s*\*\s*)+\d+", expr):
        result = 1
        for piece in re.split(r"\s*\*\s*", expr):
            result *= int(piece)
        return result
    return None


# ── api/updates.py ────────────────────────────────────────────────────────────

class TestUpdateChecker:
    def test_build_compare_url_requires_all_pieces(self):
        import api.updates as upd

        assert upd._build_compare_url(
            'https://github.com/nesquena/hermes-webui', 'abc1234', 'def5678'
        ) == 'https://github.com/nesquena/hermes-webui/compare/abc1234...def5678'
        assert upd._build_compare_url(None, 'abc1234', 'def5678') is None
        assert upd._build_compare_url('https://github.com/nesquena/hermes-webui', None, 'def5678') is None
        assert upd._build_compare_url('https://github.com/nesquena/hermes-webui', 'abc1234', None) is None

    def test_build_compare_url_rejects_unsafe_remote_urls(self):
        import api.updates as upd

        assert upd._build_compare_url('javascript:alert(1)', 'abc1234', 'def5678') is None
        assert upd._build_compare_url('file:///tmp/hermes-webui', 'abc1234', 'def5678') is None
        assert upd._build_compare_url('https:github.com/nesquena/hermes-webui', 'abc1234', 'def5678') is None
        assert upd._build_compare_url('https://github.com/nesquena/hermes-webui', 'abc1234', 'def5678')

    def test_check_repo_includes_compare_url_from_normalized_remote_and_merge_base(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()

        def fake_run(args, cwd, timeout=10):
            if args[0] == 'fetch':
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            if args[:2] == ['rev-list', '--count']:
                return '2', True
            if args[0] == 'merge-base':
                return 'abcdef1234567890', True
            if args[:3] == ['rev-parse', '--short', 'abcdef1234567890']:
                return 'abcdef1', True
            if args[:3] == ['rev-parse', '--short', 'origin/master']:
                return 'def5678', True
            if args[:2] == ['remote', 'get-url']:
                return 'git@github.com:NousResearch/hermes-agent.git', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        result = upd._check_repo(tmp_path, 'agent')

        assert result['repo_url'] == 'https://github.com/NousResearch/hermes-agent'
        assert result['current_sha'] == 'abcdef1'
        assert result['latest_sha'] == 'def5678'
        assert result['compare_url'] == 'https://github.com/NousResearch/hermes-agent/compare/abcdef1...def5678'

    def test_check_repo_omits_compare_url_when_merge_base_missing(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()

        def fake_run(args, cwd, timeout=10):
            if args[0] == 'fetch':
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            if args[:2] == ['rev-list', '--count']:
                return '2', True
            if args[0] == 'merge-base':
                return 'fatal: no merge base', False
            if args[:3] == ['rev-parse', '--short', 'origin/master']:
                return 'def5678', True
            if args[:2] == ['remote', 'get-url']:
                return 'https://github.com/nesquena/hermes-webui.git', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        result = upd._check_repo(tmp_path, 'webui')

        assert result['current_sha'] is None
        assert result['latest_sha'] == 'def5678'
        assert result['compare_url'] is None

    def test_repo_url_strips_only_dot_git_suffix(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()

        def fake_run(args, cwd, timeout=10):
            if args[0] == 'fetch':
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            if args[:2] == ['rev-list', '--count']:
                return '0', True
            if args[0] == 'merge-base':
                return 'abcdef1234567890', True
            if args[:2] == ['rev-parse', '--short']:
                return 'abcdef1', True
            if args[:2] == ['remote', 'get-url']:
                return 'https://github.com/nesquena/hermes-webui.git', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        result = upd._check_repo(tmp_path, 'webui')

        assert result['repo_url'] == 'https://github.com/nesquena/hermes-webui'

    def test_repo_url_converts_ssh_and_strips_only_dot_git_suffix(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()

        def fake_run(args, cwd, timeout=10):
            if args[0] == 'fetch':
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/main', True
            if args[:2] == ['rev-list', '--count']:
                return '0', True
            if args[0] == 'merge-base':
                return 'abcdef1234567890', True
            if args[:2] == ['rev-parse', '--short']:
                return 'abcdef1', True
            if args[:2] == ['remote', 'get-url']:
                return 'git@github.com:NousResearch/hermes-agent.git', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        result = upd._check_repo(tmp_path, 'agent')

        assert result['repo_url'] == 'https://github.com/NousResearch/hermes-agent'

    def test_repo_url_strips_dot_git_before_trailing_slashes(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()

        def fake_run(args, cwd, timeout=10):
            if args[0] == 'fetch':
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            if args[:2] == ['rev-list', '--count']:
                return '2', True
            if args[0] == 'merge-base':
                return 'abcdef1234567890', True
            if args[:2] == ['rev-parse', '--short']:
                return 'abcdef1', True
            if args[:2] == ['remote', 'get-url']:
                return 'https://github.com/nesquena/hermes-webui.git/', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        result = upd._check_repo(tmp_path, 'webui')

        assert result['repo_url'] == 'https://github.com/nesquena/hermes-webui'

    def test_release_check_ignores_post_release_branch_commits(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()

        def fake_run(args, cwd, timeout=10):
            if args[0] == 'fetch':
                return '', True
            if args[:3] == ['tag', '--list', 'v*']:
                return 'v2026.5.7\nv2026.4.30', True
            if args[:3] == ['describe', '--tags', '--abbrev=0']:
                return 'v2026.5.7', True
            if args[:2] == ['remote', 'get-url']:
                return 'https://github.com/NousResearch/hermes-agent.git', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/main', True
            if args[:2] == ['rev-list', '--count']:
                return '16', True
            if args[0] == 'merge-base':
                return '3800972dd', True
            return '', False

        monkeypatch.setattr(upd, '_run_git', fake_run)
        result = upd._check_repo(tmp_path, 'agent')

        assert result['release_based'] is True
        assert result['current_version'] == 'v2026.5.7'
        assert result['latest_version'] == 'v2026.5.7'
        assert result['behind'] == 0

    def test_release_check_counts_release_gap(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()

        def fake_run(args, cwd, timeout=10):
            if args[0] == 'fetch':
                return '', True
            if args[:3] == ['tag', '--list', 'v*']:
                return 'v0.51.35\nv0.51.34\nv0.51.33', True
            if args[:3] == ['describe', '--tags', '--abbrev=0']:
                return 'v0.51.34', True
            if args == ['merge-base', '--is-ancestor', 'HEAD', 'v0.51.35']:
                return '', True
            if args[:2] == ['remote', 'get-url']:
                return 'https://github.com/nesquena/hermes-webui.git', True
            return '', False

        monkeypatch.setattr(upd, '_run_git', fake_run)
        result = upd._check_repo(tmp_path, 'webui')

        assert result['release_based'] is True
        assert result['current_version'] == 'v0.51.34'
        assert result['latest_version'] == 'v0.51.35'
        assert result['behind'] == 1
        assert result['branch'] == 'v0.51.35'

    def test_detect_agent_version_reads_copied_source_tree(self, tmp_path, monkeypatch):
        import api.updates as upd

        agent_dir = tmp_path / 'hermes-agent'
        package_dir = agent_dir / 'hermes_cli'
        package_dir.mkdir(parents=True)
        (package_dir / '__init__.py').write_text('__version__ = "0.14.0"\n', encoding='utf-8')

        monkeypatch.setattr(upd, '_AGENT_DIR', str(agent_dir))
        monkeypatch.setattr(upd, '_describe_git_version', lambda path: None)
        monkeypatch.setattr(upd, '_detect_agent_version_from_gateway_health', lambda: None)

        assert upd._detect_agent_version() == '0.14.0'

    def test_detect_agent_version_falls_back_to_gateway_health(self, monkeypatch):
        import api.updates as upd

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self):
                return b'{"status":"ok","platform":"hermes-agent","version":"0.14.1"}'

        seen = []

        def fake_urlopen(url, timeout=0):
            seen.append((url, timeout))
            return FakeResponse()

        monkeypatch.setattr(upd, '_AGENT_DIR', None)
        monkeypatch.setenv('GATEWAY_HEALTH_URL', 'http://hermes-agent:8642/health')
        monkeypatch.setattr(upd.urllib.request, 'urlopen', fake_urlopen)

        assert upd._detect_agent_version() == '0.14.1'
        assert seen == [('http://hermes-agent:8642/health', 0.75)]


class TestConflictError:
    """#813 — conflict error must include flag + recovery command."""

    @pytest.fixture(autouse=True)
    def _no_active_runs(self):
        """Start each test with no registered chat runs, and put them back after.

        These tests cover apply_update's merge-conflict branch, which runs after
        the #7293 run fence. Tests elsewhere in the same process can leave chat
        streams registered (a chat start whose worker thread is faked never
        unregisters its stream). The fence then refuses with "Cannot update ...
        while N WebUI agent runs are active" before any git step, and both tests
        fail whenever such a test ran earlier in the process. The registries are
        emptied in place, so every module holding a reference sees the same
        state, and restored afterwards so other tests see what they left.
        """
        from api import config as _config

        gateway_chat = sys.modules.get("api.gateway_chat")
        lifecycle = getattr(gateway_chat, "_STREAM_RUN_LIFECYCLE", None)
        registries = [
            (_config.STREAMS, _config.STREAMS_LOCK),
            (_config.PRE_ADMISSION_CLAIMS, _config.STREAMS_LOCK),
            (_config.ACTIVE_RUNS, _config.ACTIVE_RUNS_LOCK),
        ]
        if isinstance(lifecycle, dict):
            registries.append((lifecycle, threading.RLock()))
        saved = []
        for registry, lock in registries:
            with lock:
                saved.append(dict(registry))
                registry.clear()
        try:
            yield
        finally:
            for (registry, lock), contents in zip(registries, saved, strict=True):
                with lock:
                    registry.clear()
                    registry.update(contents)

    def test_conflict_returns_conflict_flag(self, tmp_path, monkeypatch):
        import api.updates as upd

        # Fake a repo with conflict markers in git status output
        (tmp_path / '.git').mkdir()
        conflict_status = 'UU some/file.py'

        calls = []
        def fake_run(args, cwd, timeout=10):
            calls.append(args)
            if args[:2] == ['status', '--porcelain']:
                return conflict_status, True
            if args[0] == 'fetch':
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)

        result = upd.apply_update('webui')
        assert result['ok'] is False
        assert result.get('conflict') is True, "conflict flag must be True"
        assert 'checkout' in result['message'] or 'pull' in result['message'], (
            "conflict message must include recovery command"
        )
        assert 'merge conflict' in result['message'].lower()

    def test_conflict_message_includes_git_command(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()

        def fake_run(args, cwd, timeout=10):
            if args[:2] == ['status', '--porcelain']:
                return 'AA conflict.txt', True
            if args[0] == 'fetch':
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)

        result = upd.apply_update('agent')
        # Message must be actionable — should mention git checkout or pull
        msg = result['message']
        assert 'git' in msg.lower(), f"message should mention git: {msg}"


class TestScheduleRestart:
    """#814 — _schedule_restart must exist and be non-blocking."""

    def test_schedule_restart_exists(self):
        from api.updates import _schedule_restart
        assert callable(_schedule_restart)

    def test_schedule_restart_is_nonblocking(self, monkeypatch):
        """_schedule_restart() must return immediately (spawns daemon thread)."""
        import api.updates as upd

        execv_called = []

        def fake_execv(exe, args):
            execv_called.append((exe, args))

        # Monkeypatch os.execv inside the module's thread closure
        import os as _os
        original_execv = _os.execv

        monkeypatch.setattr(sys, 'platform', 'linux')
        monkeypatch.setattr(upd, '_wait_until_restart_safe', lambda *a, **k: {'restart_blocked': False})
        monkeypatch.setattr(_os, 'execv', fake_execv)

        start = time.monotonic()
        upd._schedule_restart(delay=0.05)
        elapsed = time.monotonic() - start

        assert elapsed < 0.5, f"_schedule_restart must return immediately, took {elapsed:.2f}s"
        # Give the thread time to call execv
        time.sleep(0.2)
        assert execv_called, "_schedule_restart must eventually call os.execv"

    def test_schedule_restart_purges_pycache_before_execv(self, monkeypatch):
        """The restart thread must purge __pycache__ before re-exec (#3774).

        Pins the fix wiring: os.execv() replaces the process image without
        touching on-disk .pyc files, so stale bytecode could otherwise serve
        an old class definition after a self-update. Records the call order of
        _purge_agent_pycache vs os.execv and asserts the purge runs first.
        """
        import api.updates as upd

        events = []

        def spy_purge(repo_dir):
            events.append(("purge", repo_dir))

        def fake_execv(exe, args):
            events.append(("execv", exe))

        # Override the autouse no-op stub with a recording spy.
        monkeypatch.setattr(sys, 'platform', 'linux')
        monkeypatch.setattr(upd, '_wait_until_restart_safe', lambda *a, **k: {'restart_blocked': False})
        monkeypatch.setattr(upd, "_purge_agent_pycache", spy_purge)
        monkeypatch.setattr(os, "execv", fake_execv)

        upd._schedule_restart(delay=0.05)
        time.sleep(0.3)

        kinds = [kind for kind, _ in events]
        assert "purge" in kinds, "_schedule_restart must purge __pycache__"
        assert "execv" in kinds, "_schedule_restart must call os.execv"
        assert kinds.index("purge") < kinds.index("execv"), (
            "__pycache__ purge must happen BEFORE os.execv so the re-exec'd "
            "process recompiles from fresh source"
        )

    def test_reexec_drops_profile_dotenv_terminal_keys(self, monkeypatch, tmp_path):
        """The restart must drop profile-.env TERMINAL_* keys before re-exec.

        os.execv() and the Windows detached spawn both hand the live process
        environment to the successor. api.profiles._reload_dotenv() records
        the keys a profile .env wrote into that environment
        (_loaded_profile_env_keys), so without a strip the successor's
        launch-policy capture (_capture_launch_terminal_env) freezes a
        file-derived TERMINAL_* value as env-only launch policy. Launcher-set
        TERMINAL_* keys are absent from the record and must survive.
        """
        import api.profiles as profiles
        import api.updates as upd

        home = tmp_path / "home"
        home.mkdir()
        (home / ".env").write_text(
            "TERMINAL_SSH_HOST=old.example\nOTHER_SETTING=keep-me\n",
            encoding="utf-8",
        )
        # Model the launcher env: TERMINAL_ENV is launcher-set and survives.
        monkeypatch.setattr(profiles, "_INITIAL_PROCESS_ENV", {"TERMINAL_ENV": "ssh"})
        # No switch ran here: unknown loan owner keeps the launcher set.
        import api.streaming as _streaming
        monkeypatch.setattr(_streaming, "_LAUNCH_TERMINAL_ENV_OWNER", None)
        # Owner unpinned; the restart must not treat that as a switch.
        monkeypatch.setattr(profiles, "_PROCESS_PROFILE_HOME", None)
        monkeypatch.setenv("TERMINAL_ENV", "ssh")

        captured_env = {}

        def fake_execv(exe, args):
            captured_env.update(dict(os.environ))

        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(upd, "_wait_until_restart_safe", lambda *a, **k: {"restart_blocked": False})
        monkeypatch.setattr(os, "execv", fake_execv)
        # Isolate the record: pop nothing from ambient env at reload entry.
        monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set())

        # Snapshot ambient TERMINAL_* keys BEFORE the profile load: the
        # daemon thread runs in this process before teardown, so its real
        # pops are undone for genuine ambient keys, but profile-loaded keys
        # stay excluded from that restoration (cleanup targets, not
        # ambient state).
        seeded = {"TERMINAL_ENV"}
        ambient = {
            key: os.environ[key]
            for key in os.environ
            if key.startswith("TERMINAL_") and key not in seeded
        }
        profiles._reload_dotenv(home)
        # Live poison: the .env value IS in the environment the successor
        # would inherit, and the record knows both keys.
        assert os.environ["TERMINAL_SSH_HOST"] == "old.example"
        assert profiles._loaded_profile_env_keys >= {
            "TERMINAL_SSH_HOST",
            "OTHER_SETTING",
        }

        try:
            upd._schedule_restart(delay=0.05)
            deadline = time.monotonic() + 5.0
            while not captured_env and time.monotonic() < deadline:
                time.sleep(0.05)
            assert captured_env, "restart thread never reached os.execv"

            assert "TERMINAL_SSH_HOST" not in captured_env, (
                "profile-.env TERMINAL_* keys must be dropped before re-exec; "
                f"leaked into successor env: TERMINAL_SSH_HOST="
                f"{captured_env.get('TERMINAL_SSH_HOST')!r}"
            )
            assert captured_env.get("TERMINAL_ENV") == "ssh", (
                "launcher-set TERMINAL_* keys must survive the restart"
            )
            assert captured_env.get("OTHER_SETTING") == "keep-me", (
                "non-TERMINAL profile keys are not this strip's concern"
            )
        finally:
            os.environ.pop("OTHER_SETTING", None)
            os.environ.pop("TERMINAL_SSH_HOST", None)
            for key, value in ambient.items():
                if os.environ.get(key) != value:
                    os.environ[key] = value

    def test_reexec_restores_launcher_and_strips_turn_mirror_keys(self, monkeypatch, tmp_path):
        """Launcher-set TERMINAL_* values are restored; non-launcher keys are stripped.

        Two reviewer cases on the first cut (record-driven strip): a profile
        .env that overrides a launcher-set key made the restart delete the
        key entirely, losing the launcher's policy; and turn-mirror values
        (TERMINAL_CWD, mirrored settings) are not profile-.env keys, so they
        survived the strip and were freezable as launch policy. The cleanup
        anchors on _INITIAL_PROCESS_ENV instead: restore launcher-set values,
        strip everything else.
        """
        import api.profiles as profiles
        import api.updates as upd

        home = tmp_path / "home"
        home.mkdir()
        (home / ".env").write_text(
            "TERMINAL_ENV=docker\nTERMINAL_SSH_HOST=old.example\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            profiles,
            "_INITIAL_PROCESS_ENV",
            {"TERMINAL_ENV": "ssh", "TERMINAL_BACKEND": "local"},
        )
        # No switch ran here: unknown loan owner keeps the launcher set.
        import api.streaming as _streaming
        monkeypatch.setattr(_streaming, "_LAUNCH_TERMINAL_ENV_OWNER", None)
        # Owner unpinned; the restart must not treat that as a switch.
        monkeypatch.setattr(profiles, "_PROCESS_PROFILE_HOME", None)
        monkeypatch.setenv("TERMINAL_ENV", "docker")        # profile overwrote
        monkeypatch.setenv("TERMINAL_BACKEND", "local")     # launcher, untouched
        monkeypatch.setenv("TERMINAL_CWD", "/tmp/turn-ws")  # turn-mirror value

        captured_env = {}

        def fake_execv(exe, args):
            captured_env.update(dict(os.environ))

        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(upd, "_wait_until_restart_safe", lambda *a, **k: {"restart_blocked": False})
        monkeypatch.setattr(os, "execv", fake_execv)
        monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set())

        # Snapshot ambient TERMINAL_* keys BEFORE the profile load: the
        # daemon thread runs in this process before teardown, so its real
        # pops are undone for genuine ambient keys, but profile-loaded keys
        # stay excluded from that restoration (cleanup targets, not
        # ambient state).
        seeded = {"TERMINAL_ENV", "TERMINAL_BACKEND", "TERMINAL_CWD"}
        ambient = {
            key: os.environ[key]
            for key in os.environ
            if key.startswith("TERMINAL_") and key not in seeded
        }
        profiles._reload_dotenv(home)
        # Live poison: the profile overwrote the launcher key, and the
        # mirror key sits in the environment the successor would inherit.
        assert os.environ["TERMINAL_ENV"] == "docker"
        assert profiles._loaded_profile_env_keys >= {
            "TERMINAL_ENV",
            "TERMINAL_SSH_HOST",
        }

        try:
            upd._schedule_restart(delay=0.05)
            deadline = time.monotonic() + 5.0
            while not captured_env and time.monotonic() < deadline:
                time.sleep(0.05)
            assert captured_env, "restart thread never reached os.execv"

            assert captured_env.get("TERMINAL_ENV") == "ssh", (
                "the launcher-set value must be restored after a profile .env "
                f"override; successor got {captured_env.get('TERMINAL_ENV')!r}"
            )
            assert "TERMINAL_CWD" not in captured_env, (
                "turn-mirror values must be stripped before re-exec; "
                f"leaked: TERMINAL_CWD={captured_env.get('TERMINAL_CWD')!r}"
            )
            assert captured_env.get("TERMINAL_BACKEND") == "local"
            assert "TERMINAL_SSH_HOST" not in captured_env
        finally:
            os.environ.pop("TERMINAL_SSH_HOST", None)
            for key, value in ambient.items():
                if os.environ.get(key) != value:
                    os.environ[key] = value

    def test_reexec_after_owner_switch_strips_launcher_keys(self, monkeypatch, tmp_path):
        """A process-wide switch must not hand the launcher env to the new owner.

        The launch snapshot is a loan to the owner recorded at capture time
        (the comment on _capture_launch_terminal_env in api/streaming.py):
        a process-wide switch re-pins the owner and the gate hides the
        snapshot from the new owner within this process. A self-update
        re-exec would defeat that gate: _set_hermes_home persists the switch
        through os.environ (HERMES_HOME), so the successor's capture-time
        owner IS the switched-to home and a plain restore would freeze the
        launcher values as its policy. The alignment therefore strips
        launcher-set keys too when the live owner has moved off the
        recorded loan owner.
        """
        import api.profiles as profiles
        import api.updates as upd

        boot_home = tmp_path / "boot"      # the launcher's home (owner A)
        boot_home.mkdir()
        new_home = tmp_path / "switched"   # profile B: no terminal policy
        new_home.mkdir()
        (new_home / ".env").write_text(
            "TERMINAL_SSH_HOST=old.example\n",
            encoding="utf-8",
        )
        import api.streaming as _streaming

        monkeypatch.setattr(profiles, "_INITIAL_PROCESS_ENV", {"TERMINAL_ENV": "ssh"})
        # The loan owner recorded at capture time anchors the decision: it
        # is the launcher's home, the live owner has moved off it, and the
        # switch persists into the successor through HERMES_HOME.
        monkeypatch.setattr(_streaming, "_LAUNCH_TERMINAL_ENV_OWNER", str(boot_home))
        # The process-wide switch ran: owner re-pinned, HERMES_HOME persists
        # into the successor through the inherited environment.
        monkeypatch.setattr(profiles, "_PROCESS_PROFILE_HOME", str(new_home))
        monkeypatch.setenv("HERMES_HOME", str(new_home))
        monkeypatch.setenv("TERMINAL_ENV", "ssh")

        captured_env = {}

        def fake_execv(exe, args):
            captured_env.update(dict(os.environ))

        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(upd, "_wait_until_restart_safe", lambda *a, **k: {"restart_blocked": False})
        monkeypatch.setattr(os, "execv", fake_execv)
        monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set())

        seeded = {"TERMINAL_ENV"}
        ambient = {
            key: os.environ[key]
            for key in os.environ
            if key.startswith("TERMINAL_") and key not in seeded
        }
        profiles._reload_dotenv(new_home)
        assert os.environ["TERMINAL_SSH_HOST"] == "old.example"
        try:
            upd._schedule_restart(delay=0.05)
            deadline = time.monotonic() + 5.0
            while not captured_env and time.monotonic() < deadline:
                time.sleep(0.05)
            assert captured_env, "restart thread never reached os.execv"

            assert "TERMINAL_ENV" not in captured_env, (
                "launcher-set keys must not transfer to the switched-to owner; "
                f"leaked: TERMINAL_ENV={captured_env.get('TERMINAL_ENV')!r}"
            )
            assert "TERMINAL_SSH_HOST" not in captured_env
        finally:
            os.environ.pop("TERMINAL_SSH_HOST", None)
            for key, value in ambient.items():
                if os.environ.get(key) != value:
                    os.environ[key] = value

    def test_reexec_keeps_launcher_keys_for_the_recorded_owner(self, monkeypatch, tmp_path):
        """The recorded loan owner still gets the launcher set restored.

        Startup owner and raw HERMES_HOME can disagree: the startup owner is
        whoever init_profile_state pinned at boot (e.g. resolved from the
        sticky active_profile file), which the capture records as the loan
        owner. With that owner still live, a profile .env overwrite of a
        launcher key restores the launcher value across the restart instead
        of stripping it.
        """
        import api.profiles as profiles
        import api.updates as upd
        import api.streaming as _streaming

        startup_home = tmp_path / "startup"   # the pinned startup owner
        startup_home.mkdir()
        (startup_home / ".env").write_text(
            "TERMINAL_ENV=docker\nTERMINAL_SSH_HOST=old.example\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(profiles, "_INITIAL_PROCESS_ENV", {"TERMINAL_ENV": "ssh"})
        monkeypatch.setattr(_streaming, "_LAUNCH_TERMINAL_ENV_OWNER", str(startup_home))
        monkeypatch.setattr(profiles, "_PROCESS_PROFILE_HOME", str(startup_home))
        monkeypatch.setenv("TERMINAL_ENV", "docker")   # profile overwrote

        captured_env = {}

        def fake_execv(exe, args):
            captured_env.update(dict(os.environ))

        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(upd, "_wait_until_restart_safe", lambda *a, **k: {"restart_blocked": False})
        monkeypatch.setattr(os, "execv", fake_execv)
        monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set())

        seeded = {"TERMINAL_ENV"}
        ambient = {
            key: os.environ[key]
            for key in os.environ
            if key.startswith("TERMINAL_") and key not in seeded
        }
        profiles._reload_dotenv(startup_home)
        assert os.environ["TERMINAL_ENV"] == "docker"
        try:
            upd._schedule_restart(delay=0.05)
            deadline = time.monotonic() + 5.0
            while not captured_env and time.monotonic() < deadline:
                time.sleep(0.05)
            assert captured_env, "restart thread never reached os.execv"

            assert captured_env.get("TERMINAL_ENV") == "ssh", (
                "the recorded loan owner keeps the launcher policy across the "
                f"restart; successor got {captured_env.get('TERMINAL_ENV')!r}"
            )
            assert "TERMINAL_SSH_HOST" not in captured_env
        finally:
            os.environ.pop("TERMINAL_SSH_HOST", None)
            for key, value in ambient.items():
                if os.environ.get(key) != value:
                    os.environ[key] = value


class TestApplyUpdateRestartSafety:
    """Self-update must not re-exec while WebUI-owned runs are active (unless forced, #7293)."""

    def test_apply_update_refuses_when_stream_active(self, tmp_path, monkeypatch):
        import queue
        import api.updates as upd
        from api.config import STREAMS, STREAMS_LOCK

        (tmp_path / '.git').mkdir()
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        called = []
        monkeypatch.setattr(upd, '_run_git', lambda *a, **k: (called.append(a) or ('', True)))
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: (_ for _ in ()).throw(AssertionError('must not restart')))

        with STREAMS_LOCK:
            old = dict(STREAMS)
            STREAMS.clear()
            STREAMS['stream_active'] = queue.Queue()
        try:
            result = upd.apply_update('webui')
        finally:
            with STREAMS_LOCK:
                STREAMS.clear()
                STREAMS.update(old)

        assert result['ok'] is False
        assert result.get('active_streams') == 1
        # #7293: a registered stream counts as one WebUI-owned run, and the
        # refusal is no longer a dead end: an explicit force is offered.
        assert result.get('active_runs') == 1
        assert result.get('restart_blocked') is True
        assert result.get('force_available') is True
        assert '1 WebUI agent run is active' in result['message']
        assert called == []

    def test_force_update_refuses_when_stream_active(self, tmp_path, monkeypatch):
        import queue
        import api.updates as upd
        from api.config import STREAMS, STREAMS_LOCK

        (tmp_path / '.git').mkdir()
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        monkeypatch.setattr(upd, '_run_git', lambda *a, **k: (_ for _ in ()).throw(AssertionError('must not run git')))
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: (_ for _ in ()).throw(AssertionError('must not restart')))

        with STREAMS_LOCK:
            old = dict(STREAMS)
            STREAMS.clear()
            STREAMS['stream_active'] = queue.Queue()
        try:
            result = upd.apply_force_update('agent')
        finally:
            with STREAMS_LOCK:
                STREAMS.clear()
                STREAMS.update(old)

        assert result['ok'] is False
        assert result.get('active_streams') == 1
        # #7293: a registered stream counts as one WebUI-owned run, and the
        # refusal is no longer a dead end: an explicit force is offered.
        assert result.get('active_runs') == 1
        assert result.get('restart_blocked') is True
        assert result.get('force_available') is True
        # #8667/#8746: for a single WebUI run with zero Gateway runs, the refusal does not name Gateway.
        assert '1 agent run is active' in result['message']
        assert '(WebUI and Gateway)' not in result['message']

    def test_apply_update_refuses_when_active_run_without_stream(self, tmp_path, monkeypatch):
        import api.updates as upd
        from api.config import ACTIVE_RUNS, ACTIVE_RUNS_LOCK, STREAMS, STREAMS_LOCK

        (tmp_path / '.git').mkdir()
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        called = []
        monkeypatch.setattr(upd, '_run_git', lambda *a, **k: (called.append(a) or ('', True)))
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: (_ for _ in ()).throw(AssertionError('must not restart')))

        with STREAMS_LOCK:
            old_streams = dict(STREAMS)
            STREAMS.clear()
        with ACTIVE_RUNS_LOCK:
            old_runs = dict(ACTIVE_RUNS)
            ACTIVE_RUNS.clear()
            ACTIVE_RUNS['run_active'] = {'session_id': 's1', 'stream_id': 'missing-stream'}
        try:
            result = upd.apply_update('webui')
        finally:
            with ACTIVE_RUNS_LOCK:
                ACTIVE_RUNS.clear()
                ACTIVE_RUNS.update(old_runs)
            with STREAMS_LOCK:
                STREAMS.clear()
                STREAMS.update(old_streams)

        assert result['ok'] is False
        assert result.get('active_streams') == 0
        assert result.get('active_runs') == 1
        assert result.get('restart_blocked') is True
        assert result.get('force_available') is True  # #7293
        assert '1 WebUI agent run is active' in result['message']
        assert called == []

    def test_force_update_refuses_when_active_run_without_stream(self, tmp_path, monkeypatch):
        import api.updates as upd
        from api.config import ACTIVE_RUNS, ACTIVE_RUNS_LOCK, STREAMS, STREAMS_LOCK

        (tmp_path / '.git').mkdir()
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        monkeypatch.setattr(upd, '_run_git', lambda *a, **k: (_ for _ in ()).throw(AssertionError('must not run git')))
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: (_ for _ in ()).throw(AssertionError('must not restart')))

        with STREAMS_LOCK:
            old_streams = dict(STREAMS)
            STREAMS.clear()
        with ACTIVE_RUNS_LOCK:
            old_runs = dict(ACTIVE_RUNS)
            ACTIVE_RUNS.clear()
            ACTIVE_RUNS['run_active'] = {'session_id': 's1', 'stream_id': 'missing-stream'}
        try:
            result = upd.apply_force_update('agent')
        finally:
            with ACTIVE_RUNS_LOCK:
                ACTIVE_RUNS.clear()
                ACTIVE_RUNS.update(old_runs)
            with STREAMS_LOCK:
                STREAMS.clear()
                STREAMS.update(old_streams)

        assert result['ok'] is False
        assert result.get('active_streams') == 0
        assert result.get('active_runs') == 1
        assert result.get('restart_blocked') is True
        assert result.get('force_available') is True  # #7293
        # #8667/#8746: for a single WebUI run with zero Gateway runs, the refusal does not name Gateway.
        assert '1 agent run is active' in result['message']
        assert '(WebUI and Gateway)' not in result['message']

    def test_wait_until_restart_safe_waits_for_active_run_to_clear(self, monkeypatch):
        import api.updates as upd

        snapshots = [
            {'restart_blocked': True, 'active_streams': 0, 'active_runs': 1},
            {'restart_blocked': False, 'active_streams': 0, 'active_runs': 0},
        ]
        sleeps = []
        monkeypatch.setattr(upd, '_restart_blocker_snapshot', lambda: snapshots.pop(0))
        monkeypatch.setattr(upd.time, 'sleep', lambda seconds: sleeps.append(seconds))

        result = upd._wait_until_restart_safe(poll_seconds=0.25)

        assert result['restart_blocked'] is False
        assert sleeps == [0.25]


class TestSuccessfulUpdateReturnsRestartScheduled:
    """#814 — successful apply_update must return restart_scheduled: True."""

    def test_apply_update_returns_restart_scheduled(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()

        def fake_run(args, cwd, timeout=10):
            if args[0] == 'fetch':
                return '', True
            if args[0] == 'tag':
                return '', True
            if args[:2] == ['status', '--porcelain']:
                return '', True   # clean tree
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            if args[0] == 'pull':
                return 'Already up to date.', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        # Don't actually restart
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: None)

        result = upd.apply_update('webui')
        assert result['ok'] is True
        assert result.get('restart_scheduled') is True, (
            "successful update must set restart_scheduled: True"
        )

    def test_apply_update_pulls_latest_release_tag_when_updates_are_release_based(
        self, tmp_path, monkeypatch
    ):
        import api.updates as upd

        (tmp_path / '.git').mkdir()
        ran = []

        def fake_run(args, cwd, timeout=10):
            ran.append(args)
            if args[0] == 'fetch':
                return '', True
            if args[0] == 'tag':
                return 'v0.51.106\nv0.51.105\nv0.51.104', True
            if args == ['describe', '--tags', '--abbrev=0']:
                return 'v0.51.105', True
            if args == ['merge-base', '--is-ancestor', 'v0.51.106', 'HEAD']:
                return '', False
            if args[:2] == ['status', '--porcelain']:
                return '', True
            if args[0] == 'pull':
                return 'Updating release tag', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: None)

        result = upd.apply_update('webui')
        assert result['ok'] is True
        assert ['fetch', 'origin', '--quiet', '--tags', '--force'] in ran
        assert ['pull', '--ff-only', 'origin', 'v0.51.106'] in ran
        assert ['rev-parse', '--abbrev-ref', '@{upstream}'] not in ran

    def test_apply_update_falls_back_to_tracking_branch_without_release_tags(
        self, tmp_path, monkeypatch
    ):
        import api.updates as upd

        (tmp_path / '.git').mkdir()
        ran = []

        def fake_run(args, cwd, timeout=10):
            ran.append(args)
            if args[0] == 'fetch':
                return '', True
            if args[0] == 'tag':
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'fork/feature-branch', True
            if args[:2] == ['status', '--porcelain']:
                return '', True
            if args[0] == 'pull':
                return 'Already up to date.', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: None)
        monkeypatch.setattr(
            'api.updates.restart_active_profile_gateway',
            lambda **kwargs: {'status': 'completed', 'message': 'Gateway service restarted successfully'},
        )

        result = upd.apply_update('agent')
        assert result['ok'] is True
        assert ['pull', '--ff-only', 'fork', 'feature-branch'] in ran


class TestApplyForceUpdate:
    """#813 — apply_force_update must reset hard and return ok."""

    def test_apply_force_update_ok(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()
        ran = []

        def fake_run(args, cwd, timeout=10):
            ran.append(args)
            if args[0] == 'fetch':
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            if args[0] == 'checkout':
                return '', True
            if args[0] == 'reset':
                return '', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: None)

        result = upd.apply_force_update('webui')
        assert result['ok'] is True
        assert result.get('restart_scheduled') is True

        git_cmds = [r[0] for r in ran]
        assert 'reset' in git_cmds, "force update must call git reset --hard"
        assert 'checkout' in git_cmds, "force update must call git checkout . to clear conflicts"

    def test_apply_force_update_proceeds_when_clean_fails(self, tmp_path, monkeypatch):
        """#4914 — a `git clean -fd` failure must NOT abort the force update.

        On Windows a reserved-device-name file (nul/con/prn/aux/com1-9/lpt1-9)
        can land in the working tree (e.g. `> nul` under Git Bash) and git can't
        delete it, so `clean -fd` exits non-zero. The reset --hard still applies
        the update, so clean failure must be non-fatal.
        """
        import api.updates as upd

        (tmp_path / '.git').mkdir()
        ran = []

        def fake_run(args, cwd, timeout=10):
            ran.append(args)
            if args[0] == 'fetch':
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            if args[0] == 'checkout':
                return '', True
            if args[0] == 'clean':
                # Simulate the Windows reserved-name failure.
                return "warning: failed to remove nul: Invalid argument", False
            if args[0] == 'reset':
                return '', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: None)

        result = upd.apply_force_update('webui')

        # Clean failed, but reset --hard succeeded → the force update must STILL
        # succeed (clean failure is non-fatal, #4914).
        assert result['ok'] is True, (
            f"force update must not abort on git clean failure (#4914): {result}"
        )
        assert result.get('restart_scheduled') is True
        git_cmds = [r[0] for r in ran]
        assert 'clean' in git_cmds, "force update should still attempt git clean"
        assert 'reset' in git_cmds, (
            "force update must proceed to git reset --hard even after clean failed"
        )

    def test_apply_force_update_rejects_unknown_target(self, tmp_path, monkeypatch):
        import api.updates as upd
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        result = upd.apply_force_update('invalid')
        assert result['ok'] is False


class TestAgentUpdateRequiresGatewayRestart:
    """Agent updates must prove gateway restart before returning ok=True."""

    def test_agent_gateway_restart_retries_one_transient_failure(self, monkeypatch):
        import api.updates as upd

        restart_results = iter([
            {'status': 'failed', 'message': 'Restart failed: bad file descriptor'},
            {'status': 'completed', 'message': 'Gateway service restarted successfully'},
        ])
        restart_calls = []
        sleeps = []

        def fake_restart(*, profile=None):
            restart_calls.append(profile)
            return next(restart_results)

        monkeypatch.setattr(upd, 'restart_active_profile_gateway', fake_restart)
        monkeypatch.setattr(upd.time, 'sleep', sleeps.append)
        monkeypatch.setattr(upd, 'get_active_profile_gateway_running_pid', lambda *, profile=None: 101)

        ok, result = upd._ensure_gateway_restart_for_agent_update()

        assert ok is True
        assert result['status'] == 'completed'
        assert result['retry_attempted'] is True
        assert 'bad file descriptor' in result['initial_failure']
        assert restart_calls == ['default', 'default']
        assert sleeps == [upd._AGENT_GATEWAY_RESTART_RETRY_DELAY_S]

    def test_agent_gateway_restart_retry_busy_stays_fail_closed(self, monkeypatch):
        import api.updates as upd

        restart_results = iter([
            {'status': 'failed', 'message': 'Restart failed: first'},
            {'status': 'busy', 'message': 'Restart already in progress'},
        ])
        sleeps = []
        gateway_pid_calls = []

        monkeypatch.setattr(upd, 'restart_active_profile_gateway', lambda **kwargs: next(restart_results))
        monkeypatch.setattr(upd.time, 'sleep', sleeps.append)
        monkeypatch.setattr(
            upd,
            'get_active_profile_gateway_running_pid',
            lambda *, profile=None: gateway_pid_calls.append(profile) or 101,
        )

        ok, result = upd._ensure_gateway_restart_for_agent_update()

        assert ok is False
        assert result['status'] == 'busy'
        assert result['retry_attempted'] is True
        assert 'first' in result['initial_failure']
        assert sleeps == [upd._AGENT_GATEWAY_RESTART_RETRY_DELAY_S]
        assert gateway_pid_calls == ['default']

    def test_agent_gateway_restart_accepts_verified_process_replacement_after_retry_failure(self, monkeypatch):
        import api.updates as upd

        timeline = []
        restart_results = iter([
            {'status': 'failed', 'message': 'Restart failed: first'},
            {'status': 'failed', 'message': 'Restart failed: retry'},
        ])
        sleeps = []
        gateway_pids = iter([101, 202])

        def fake_restart(*, profile=None):
            timeline.append('restart')
            return next(restart_results)

        def fake_gateway_pid(*, profile=None):
            pid = next(gateway_pids)
            timeline.append(f'pid:{pid}')
            return pid

        monkeypatch.setattr(upd, 'restart_active_profile_gateway', fake_restart)
        monkeypatch.setattr(upd.time, 'sleep', sleeps.append)
        monkeypatch.setattr(upd, 'get_active_profile_gateway_running_pid', fake_gateway_pid)

        ok, result = upd._ensure_gateway_restart_for_agent_update()

        assert ok is True
        assert result['status'] == 'completed'
        assert result['retry_attempted'] is True
        assert result['process_replaced'] is True
        assert 'first' in result['initial_failure']
        assert 'retry' in result['retry_failure']
        assert timeline == ['pid:101', 'restart', 'restart', 'pid:202']
        assert sleeps == [
            upd._AGENT_GATEWAY_RESTART_RETRY_DELAY_S,
            upd._AGENT_GATEWAY_RESTART_RETRY_DELAY_S,
        ]

    def test_agent_gateway_restart_fails_closed_after_retry_and_health_check(self, monkeypatch):
        import api.updates as upd

        restart_results = iter([
            {'status': 'failed', 'message': 'Restart failed: first'},
            {'status': 'failed', 'message': 'Restart failed: retry'},
        ])
        restart_calls = []
        sleeps = []

        def fake_restart(*, profile=None):
            restart_calls.append(profile)
            return next(restart_results)

        monkeypatch.setattr(upd, 'restart_active_profile_gateway', fake_restart)
        monkeypatch.setattr(upd.time, 'sleep', sleeps.append)
        monkeypatch.setattr(upd, 'get_active_profile_gateway_running_pid', lambda *, profile=None: 101)

        ok, result = upd._ensure_gateway_restart_for_agent_update()

        assert ok is False
        assert result['status'] == 'failed'
        assert result['retry_attempted'] is True
        assert 'Restart failed: first' in result['message']
        assert 'Restart failed: retry' in result['message']
        assert restart_calls == ['default', 'default']
        assert sleeps == [
            upd._AGENT_GATEWAY_RESTART_RETRY_DELAY_S,
            upd._AGENT_GATEWAY_RESTART_RETRY_DELAY_S,
        ]

    def test_agent_gateway_restart_default_retry_cannot_use_sticky_named_profile(self, monkeypatch):
        import api.updates as upd

        default_restart_results = iter([
            {'status': 'failed', 'message': 'Restart failed: default first'},
            {'status': 'failed', 'message': 'Restart failed: default retry'},
        ])
        restart_profiles = []

        def fake_restart(*, profile=None):
            effective_profile = profile or 'sticky-work'
            restart_profiles.append(effective_profile)
            if effective_profile == 'sticky-work':
                return {'status': 'completed', 'message': 'wrong profile restarted'}
            return next(default_restart_results)

        monkeypatch.setattr(upd, 'get_active_profile_name', lambda: 'default')
        monkeypatch.setattr(upd, 'restart_active_profile_gateway', fake_restart)
        monkeypatch.setattr(upd.time, 'sleep', lambda seconds: None)
        monkeypatch.setattr(upd, 'get_active_profile_gateway_running_pid', lambda *, profile=None: 101)

        ok, result = upd._ensure_gateway_restart_for_agent_update()

        assert ok is False
        assert restart_profiles == ['default', 'default']
        assert result['status'] == 'failed'
        assert 'default first' in result['message']
        assert 'default retry' in result['message']

    def test_agent_gateway_restart_real_profile_seam_unchanged_default_pid_fails(
        self,
        monkeypatch,
        tmp_path,
    ):
        from api import agent_health, gateway_restart, profiles
        import api.updates as upd

        root_home = tmp_path / ".hermes"
        sticky_home = root_home / "profiles" / "work"
        sticky_home.mkdir(parents=True)
        calls = {"popen": [], "pid_paths": []}

        class FailedRestartProcess:
            returncode = 7

            def communicate(self, timeout=None):
                return "", "restart failed"

        class PathStrictGatewayStatus:
            def get_running_pid(self, pid_path=None, cleanup_stale=False):
                path = pathlib.Path(pid_path) if pid_path is not None else None
                calls["pid_paths"].append(path)
                if path == root_home / "gateway.pid":
                    return 101
                if path == sticky_home / "gateway.pid":
                    return 202
                return None

        def fake_popen(args, stdout=None, stderr=None, text=True, env=None):
            calls["popen"].append((args, dict(env or {})))
            return FailedRestartProcess()

        monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root_home)
        monkeypatch.setattr(profiles, "_active_profile", "work")
        monkeypatch.setattr(gateway_restart, "_GATEWAY_RESTART_LOCK", threading.Lock())
        monkeypatch.setattr(gateway_restart.shutil, "which", lambda cmd: "/mock/bin/hermes")
        monkeypatch.setattr(gateway_restart.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(agent_health, "_gateway_status_module", lambda: PathStrictGatewayStatus())
        monkeypatch.setattr(upd.time, 'sleep', lambda seconds: None)

        profiles.set_request_profile("default")
        try:
            ok, result = upd._ensure_gateway_restart_for_agent_update()
        finally:
            profiles.clear_request_profile()

        assert ok is False
        assert result["status"] == "failed"
        assert calls["pid_paths"] == [root_home / "gateway.pid", root_home / "gateway.pid"]
        assert [call[0] for call in calls["popen"]] == [
            ["/mock/bin/hermes", "--profile", "default", "gateway", "restart"],
            ["/mock/bin/hermes", "--profile", "default", "gateway", "restart"],
        ]
        assert [call[1]["HERMES_HOME"] for call in calls["popen"]] == [str(root_home), str(root_home)]

    def test_agent_gateway_restart_legacy_implicit_sticky_pid_change_fails_closed(
        self,
        monkeypatch,
        tmp_path,
    ):
        from api import agent_health, gateway_restart, profiles
        import api.updates as upd

        root_home = tmp_path / ".hermes"
        sticky_home = root_home / "profiles" / "work"
        sticky_home.mkdir(parents=True)
        calls = {"popen": [], "implicit_pid": 0}

        class FailedRestartProcess:
            returncode = 7

            def communicate(self, timeout=None):
                return "", "restart failed"

        class LegacyImplicitStickyGatewayStatus:
            def __init__(self):
                self._pids = iter([201, 202])

            def get_running_pid(self, cleanup_stale=False):
                calls["implicit_pid"] += 1
                return next(self._pids)

        def fake_popen(args, stdout=None, stderr=None, text=True, env=None):
            calls["popen"].append((args, dict(env or {})))
            return FailedRestartProcess()

        monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root_home)
        monkeypatch.setattr(profiles, "_active_profile", "work")
        monkeypatch.setattr(gateway_restart, "_GATEWAY_RESTART_LOCK", threading.Lock())
        monkeypatch.setattr(gateway_restart.shutil, "which", lambda cmd: "/mock/bin/hermes")
        monkeypatch.setattr(gateway_restart.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(agent_health, "_gateway_status_module", LegacyImplicitStickyGatewayStatus)
        monkeypatch.setattr(upd.time, 'sleep', lambda seconds: None)

        profiles.set_request_profile("default")
        try:
            ok, result = upd._ensure_gateway_restart_for_agent_update()
        finally:
            profiles.clear_request_profile()

        assert ok is False
        assert result["status"] == "failed"
        assert calls["implicit_pid"] == 0
        assert [call[0] for call in calls["popen"]] == [
            ["/mock/bin/hermes", "--profile", "default", "gateway", "restart"],
            ["/mock/bin/hermes", "--profile", "default", "gateway", "restart"],
        ]
        assert [call[1]["HERMES_HOME"] for call in calls["popen"]] == [str(root_home), str(root_home)]

    def test_agent_gateway_restart_kwargs_wrapper_pid_change_fails_closed(
        self,
        monkeypatch,
        tmp_path,
    ):
        from api import agent_health, gateway_restart, profiles
        import api.updates as upd

        root_home = tmp_path / ".hermes"
        sticky_home = root_home / "profiles" / "work"
        sticky_home.mkdir(parents=True)
        calls = {"popen": [], "ambient_pid": 0}

        class FailedRestartProcess:
            returncode = 7

            def communicate(self, timeout=None):
                return "", "restart failed"

        class AmbientKwargsGatewayStatus:
            def __init__(self):
                self._pids = iter([201, 202])

            def get_running_pid(self, **kwargs):
                calls["ambient_pid"] += 1
                return next(self._pids)

        def fake_popen(args, stdout=None, stderr=None, text=True, env=None):
            calls["popen"].append((args, dict(env or {})))
            return FailedRestartProcess()

        monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root_home)
        monkeypatch.setattr(profiles, "_active_profile", "work")
        monkeypatch.setattr(gateway_restart, "_GATEWAY_RESTART_LOCK", threading.Lock())
        monkeypatch.setattr(gateway_restart.shutil, "which", lambda cmd: "/mock/bin/hermes")
        monkeypatch.setattr(gateway_restart.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(agent_health, "_gateway_status_module", AmbientKwargsGatewayStatus)
        monkeypatch.setattr(upd.time, 'sleep', lambda seconds: None)

        profiles.set_request_profile("default")
        try:
            ok, result = upd._ensure_gateway_restart_for_agent_update()
        finally:
            profiles.clear_request_profile()

        assert ok is False
        assert result["status"] == "failed"
        assert calls["ambient_pid"] == 0
        assert [call[0] for call in calls["popen"]] == [
            ["/mock/bin/hermes", "--profile", "default", "gateway", "restart"],
            ["/mock/bin/hermes", "--profile", "default", "gateway", "restart"],
        ]
        assert [call[1]["HERMES_HOME"] for call in calls["popen"]] == [str(root_home), str(root_home)]

    def test_agent_gateway_restart_wrapped_kwargs_pid_change_fails_closed(
        self,
        monkeypatch,
        tmp_path,
    ):
        from api import agent_health, gateway_restart, profiles
        import api.updates as upd

        root_home = tmp_path / ".hermes"
        sticky_home = root_home / "profiles" / "work"
        sticky_home.mkdir(parents=True)
        calls = {"popen": [], "ambient_pid": 0}

        class FailedRestartProcess:
            returncode = 7

            def communicate(self, timeout=None):
                return "", "restart failed"

        def declared_pid_reader(pid_path=None, *, cleanup_stale=True):
            raise AssertionError("wrapped declaration must not be followed")

        class WrappedKwargsGatewayStatus:
            def __init__(self):
                self._pids = iter([201, 202])

            @functools.wraps(declared_pid_reader)
            def get_running_pid(self, **kwargs):
                calls["ambient_pid"] += 1
                return next(self._pids)

        def fake_popen(args, stdout=None, stderr=None, text=True, env=None):
            calls["popen"].append((args, dict(env or {})))
            return FailedRestartProcess()

        monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root_home)
        monkeypatch.setattr(profiles, "_active_profile", "work")
        monkeypatch.setattr(gateway_restart, "_GATEWAY_RESTART_LOCK", threading.Lock())
        monkeypatch.setattr(gateway_restart.shutil, "which", lambda cmd: "/mock/bin/hermes")
        monkeypatch.setattr(gateway_restart.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(agent_health, "_gateway_status_module", WrappedKwargsGatewayStatus)
        monkeypatch.setattr(upd.time, 'sleep', lambda seconds: None)

        profiles.set_request_profile("default")
        try:
            ok, result = upd._ensure_gateway_restart_for_agent_update()
        finally:
            profiles.clear_request_profile()

        assert ok is False
        assert result["status"] == "failed"
        assert calls["ambient_pid"] == 0
        assert [call[0] for call in calls["popen"]] == [
            ["/mock/bin/hermes", "--profile", "default", "gateway", "restart"],
            ["/mock/bin/hermes", "--profile", "default", "gateway", "restart"],
        ]
        assert [call[1]["HERMES_HOME"] for call in calls["popen"]] == [str(root_home), str(root_home)]

    def test_agent_gateway_restart_wrapped_args_pid_change_fails_closed(
        self,
        monkeypatch,
        tmp_path,
    ):
        from api import agent_health, gateway_restart, profiles
        import api.updates as upd

        root_home = tmp_path / ".hermes"
        sticky_home = root_home / "profiles" / "work"
        sticky_home.mkdir(parents=True)
        calls = {"popen": [], "ambient_pid": 0}

        class FailedRestartProcess:
            returncode = 7

            def communicate(self, timeout=None):
                return "", "restart failed"

        def declared_pid_reader(pid_path=None, *, cleanup_stale=True):
            raise AssertionError("wrapped declaration must not be followed")

        class WrappedArgsGatewayStatus:
            def __init__(self):
                self._pids = iter([201, 202])

            @functools.wraps(declared_pid_reader)
            def get_running_pid(self, *args):
                calls["ambient_pid"] += 1
                return next(self._pids)

        def fake_popen(args, stdout=None, stderr=None, text=True, env=None):
            calls["popen"].append((args, dict(env or {})))
            return FailedRestartProcess()

        monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root_home)
        monkeypatch.setattr(profiles, "_active_profile", "work")
        monkeypatch.setattr(gateway_restart, "_GATEWAY_RESTART_LOCK", threading.Lock())
        monkeypatch.setattr(gateway_restart.shutil, "which", lambda cmd: "/mock/bin/hermes")
        monkeypatch.setattr(gateway_restart.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(agent_health, "_gateway_status_module", WrappedArgsGatewayStatus)
        monkeypatch.setattr(upd.time, 'sleep', lambda seconds: None)

        profiles.set_request_profile("default")
        try:
            ok, result = upd._ensure_gateway_restart_for_agent_update()
        finally:
            profiles.clear_request_profile()

        assert ok is False
        assert result["status"] == "failed"
        assert calls["ambient_pid"] == 0
        assert [call[0] for call in calls["popen"]] == [
            ["/mock/bin/hermes", "--profile", "default", "gateway", "restart"],
            ["/mock/bin/hermes", "--profile", "default", "gateway", "restart"],
        ]
        assert [call[1]["HERMES_HOME"] for call in calls["popen"]] == [str(root_home), str(root_home)]

    def test_agent_gateway_restart_shifted_positional_only_pid_path_is_bound(
        self,
        monkeypatch,
        tmp_path,
    ):
        from api import agent_health, gateway_restart, profiles
        import api.updates as upd

        root_home = tmp_path / ".hermes"
        sticky_home = root_home / "profiles" / "work"
        sticky_home.mkdir(parents=True)
        calls = {"popen": [], "pid_paths": [], "ambient_pid": 0}

        class FailedRestartProcess:
            returncode = 7

            def communicate(self, timeout=None):
                return "", "restart failed"

        class ShiftedPositionalOnlyGatewayStatus:
            def get_running_pid(self, ambient=None, pid_path=None, /, *, cleanup_stale=True):
                if pid_path is None:
                    calls["ambient_pid"] += 1
                    return 202
                path = pathlib.Path(pid_path)
                calls["pid_paths"].append(path)
                if path == root_home / "gateway.pid":
                    return 101
                return None

        def fake_popen(args, stdout=None, stderr=None, text=True, env=None):
            calls["popen"].append((args, dict(env or {})))
            return FailedRestartProcess()

        monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root_home)
        monkeypatch.setattr(profiles, "_active_profile", "work")
        monkeypatch.setattr(gateway_restart, "_GATEWAY_RESTART_LOCK", threading.Lock())
        monkeypatch.setattr(gateway_restart.shutil, "which", lambda cmd: "/mock/bin/hermes")
        monkeypatch.setattr(gateway_restart.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(agent_health, "_gateway_status_module", ShiftedPositionalOnlyGatewayStatus)
        monkeypatch.setattr(upd.time, 'sleep', lambda seconds: None)

        profiles.set_request_profile("default")
        try:
            ok, result = upd._ensure_gateway_restart_for_agent_update()
        finally:
            profiles.clear_request_profile()

        assert ok is False
        assert result["status"] == "failed"
        assert calls["ambient_pid"] == 0
        assert calls["pid_paths"] == [root_home / "gateway.pid", root_home / "gateway.pid"]
        assert [call[0] for call in calls["popen"]] == [
            ["/mock/bin/hermes", "--profile", "default", "gateway", "restart"],
            ["/mock/bin/hermes", "--profile", "default", "gateway", "restart"],
        ]
        assert [call[1]["HERMES_HOME"] for call in calls["popen"]] == [str(root_home), str(root_home)]

    def test_agent_gateway_restart_isolated_default_home_omits_profile_flag(
        self,
        monkeypatch,
        tmp_path,
    ):
        from api import agent_health, gateway_restart, profiles
        import api.updates as upd

        base_home = tmp_path / ".hermes"
        isolated_home = base_home / "profiles" / "default"
        isolated_home.mkdir(parents=True)
        calls = {"popen": [], "pid_paths": []}

        class FailedRestartProcess:
            returncode = 7

            def communicate(self, timeout=None):
                return "", "restart failed"

        class PathStrictGatewayStatus:
            def get_running_pid(self, pid_path=None, cleanup_stale=False):
                path = pathlib.Path(pid_path) if pid_path is not None else None
                calls["pid_paths"].append(path)
                if path == isolated_home / "gateway.pid":
                    return 101
                return None

        def fake_popen(args, stdout=None, stderr=None, text=True, env=None):
            calls["popen"].append((args, dict(env or {})))
            return FailedRestartProcess()

        monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(isolated_home))
        monkeypatch.setattr(profiles, "_INITIAL_ISOLATED_PROFILE_OPT_IN", "1")
        monkeypatch.setattr(gateway_restart, "_GATEWAY_RESTART_LOCK", threading.Lock())
        monkeypatch.setattr(gateway_restart.shutil, "which", lambda cmd: "/mock/bin/hermes")
        monkeypatch.setattr(gateway_restart.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(agent_health, "_gateway_status_module", lambda: PathStrictGatewayStatus())
        monkeypatch.setattr(upd.time, 'sleep', lambda seconds: None)

        ok, result = upd._ensure_gateway_restart_for_agent_update()

        assert ok is False
        assert result["status"] == "failed"
        assert calls["pid_paths"] == [isolated_home / "gateway.pid", isolated_home / "gateway.pid"]
        assert [call[0] for call in calls["popen"]] == [
            ["/mock/bin/hermes", "gateway", "restart"],
            ["/mock/bin/hermes", "gateway", "restart"],
        ]
        assert [call[1]["HERMES_HOME"] for call in calls["popen"]] == [
            str(isolated_home),
            str(isolated_home),
        ]

    def test_apply_update_agent_requires_gateway_restart(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()
        ran = []
        gateway_restarts = []

        def fake_run(args, cwd, timeout=10):
            ran.append(args)
            if args[0] == 'fetch':
                return '', True
            if args[0] == 'tag':
                return '', True
            if args[:2] == ['status', '--porcelain']:
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            if args[0] == 'pull':
                return 'Already up to date.', True
            return '', True

        def fake_gateway_restart(*, profile=None):
            gateway_restarts.append(profile)
            return {'status': 'completed', 'message': 'Gateway service restarted successfully'}

        monkeypatch.setattr(upd, '_run_git', fake_run)
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: None)
        monkeypatch.setattr('api.updates.restart_active_profile_gateway', fake_gateway_restart)

        result = upd.apply_update('agent')
        assert result['ok'] is True
        assert result['target'] == 'agent'
        assert result['restart_scheduled'] is True
        assert result['gateway_restart'] == 'completed'
        assert gateway_restarts == ['default']

    def test_apply_update_agent_stash_conflict_success_invokes_gateway_restart(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()
        gateway_restarts = []
        ran = []

        def fake_run(args, cwd, timeout=10):
            ran.append(args)
            if args[0] == 'fetch':
                return '', True
            if args[0] == 'tag':
                return '', True
            if args[:2] == ['status', '--porcelain']:
                return 'M file', True
            if args[:2] == ['status', '--porcelain', '--untracked-files=no']:
                return 'M file', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            if args[:2] == ['rev-parse', '--short']:
                return 'abc1234', True
            if args[:2] == ['stash', 'push']:
                return '', True
            if args[:2] == ['stash', 'apply']:
                return '', False
            if args[0] == 'stash':
                return '', True
            if args[:3] == ['reset', '--hard', 'HEAD']:
                return '', True
            if args[0] == 'pull':
                return 'Updating', True
            return '', True

        def fake_gateway_restart(*, profile=None):
            gateway_restarts.append(profile)
            return {'status': 'in_progress', 'message': 'Gateway service restart initiated (in progress)'}

        monkeypatch.setattr(upd, '_run_git', fake_run)
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: None)
        monkeypatch.setattr('api.updates.restart_active_profile_gateway', fake_gateway_restart)

        result = upd.apply_update('agent')
        assert result['ok'] is True
        assert result['stash_conflict'] is True
        assert result['target'] == 'agent'
        assert result['restart_scheduled'] is True
        assert result['gateway_restart'] == 'in_progress'
        assert gateway_restarts == ['default']

    def test_apply_update_agent_without_gateway_restart_result_fails(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()

        def fake_run(args, cwd, timeout=10):
            if args[0] == 'fetch':
                return '', True
            if args[0] == 'tag':
                return '', True
            if args[:2] == ['status', '--porcelain']:
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            if args[:2] == ['rev-parse', '--short', 'origin/master']:
                return 'abc1234', True
            if args[0] == 'pull':
                return 'Already up to date.', True
            return '', True

        restart_calls = []
        monkeypatch.setattr(upd, '_run_git', fake_run)
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: (_ for _ in ()).throw(AssertionError('must not restart')))
        monkeypatch.setattr('api.updates.restart_active_profile_gateway', lambda **kwargs: (
            restart_calls.append(kwargs.get('profile')),
            {'status': 'busy', 'message': 'Restart already in progress. Please wait a moment and try again.'},
        )[1])

        result = upd.apply_update('agent')
        assert result['ok'] is False
        assert 'restart_scheduled' not in result
        assert result['target'] == 'agent'
        assert result['gateway_restart'] == 'busy'
        assert 'hermes gateway restart' in result['message']
        assert restart_calls == ['default']

    def test_apply_force_update_agent_uses_gateway_restart_status(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()
        ran = []

        def fake_run(args, cwd, timeout=10):
            ran.append(args)
            if args[0] == 'fetch':
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            if args[0] == 'checkout':
                return '', True
            if args[0] == 'reset':
                return '', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: None)
        monkeypatch.setattr('api.updates.restart_active_profile_gateway', lambda **kwargs: {'status': 'completed', 'message': 'Gateway service restarted successfully'})

        result = upd.apply_force_update('agent')
        assert result['ok'] is True
        assert result['target'] == 'agent'
        assert result['restart_scheduled'] is True
        assert result['gateway_restart'] == 'completed'

    def test_apply_force_update_agent_fails_when_gateway_restart_busy(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()

        def fake_run(args, cwd, timeout=10):
            if args[0] == 'fetch':
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            if args[0] == 'checkout':
                return '', True
            if args[0] == 'reset':
                return '', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: (_ for _ in ()).throw(AssertionError('must not restart')))
        monkeypatch.setattr(
            'api.updates.restart_active_profile_gateway',
            lambda **kwargs: {'status': 'busy', 'message': 'Restart already in progress. Please wait a moment and try again.'},
        )

        result = upd.apply_force_update('agent')
        assert result['ok'] is False
        assert result['target'] == 'agent'
        assert result['gateway_restart'] == 'busy'
        assert 'hermes gateway restart' in result['message']

    def test_apply_update_webui_does_not_call_gateway_restart(self, tmp_path, monkeypatch):
        import api.updates as upd

        (tmp_path / '.git').mkdir()
        monkeypatch.setattr(
            'api.updates.restart_active_profile_gateway',
            lambda: (_ for _ in ()).throw(AssertionError('helper must not run for webui updates')),
        )

        def fake_run(args, cwd, timeout=10):
            if args[0] == 'fetch':
                return '', True
            if args[0] == 'tag':
                return '', True
            if args[:2] == ['status', '--porcelain']:
                return '', True
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'origin/master', True
            if args[0] == 'pull':
                return 'Already up to date.', True
            return '', True

        monkeypatch.setattr(upd, '_run_git', fake_run)
        monkeypatch.setattr(upd, 'REPO_ROOT', tmp_path)
        monkeypatch.setattr(upd, '_AGENT_DIR', tmp_path)
        monkeypatch.setattr(upd, '_schedule_restart', lambda delay=2.0: None)

        result = upd.apply_update('webui')
        assert result['ok'] is True
        assert result['target'] == 'webui'
        assert result['restart_scheduled'] is True


# ── api/routes.py ─────────────────────────────────────────────────────────────

class TestForceUpdateRoute:
    """#813 — /api/updates/force route must exist in routes.py."""

    def test_force_route_exists(self):
        src = read('api/routes.py')
        assert '"/api/updates/force"' in src, (
            "routes.py must handle POST /api/updates/force"
        )
        assert 'apply_force_update' in src, (
            "routes.py must import and call apply_force_update"
        )


class TestHealthRouteContract:
    def test_health_payload_includes_server_started_at(self):
        src = read('api/routes.py')
        health_start = src.index('def _handle_health')
        payload_start = src.index('payload = {', health_start)
        payload_end = src.index('if "oldest_run_age_seconds" in run_check:', payload_start)
        payload = src[payload_start:payload_end]
        assert '"server_started_at": SERVER_START_TIME' in payload, (
            "/health must expose server_started_at sourced from SERVER_START_TIME"
        )
        assert '"uptime_seconds": round(time.time() - SERVER_START_TIME, 1)' in payload, (
            "/health must keep exposing uptime_seconds alongside server_started_at"
        )


class TestUpdateSummaryRouteModelSelection:
    """Update summaries should use a known text auxiliary model before main model fallback."""

    def test_summary_route_prefers_documented_compression_auxiliary_model(self):
        src = read('api/routes.py')

        assert 'get_text_auxiliary_client' in src
        assert '"compression"' in src
        assert '"update_summary"' not in src
        assert 'main_runtime=main_runtime' in src
        assert 'update summary auxiliary model failed; falling back to main model' in src
        assert 'require_ai_agent_class()' in src

    def test_summary_route_auxiliary_model_uses_active_profile_env(self, monkeypatch, tmp_path):
        import api.config as cfg
        import api.profiles as profiles
        import api.routes as routes
        import api.updates as updates

        class FakeHandler:
            def __init__(self, payload):
                raw = json.dumps(payload).encode('utf-8')
                self.headers = {'Content-Length': str(len(raw))}
                self.rfile = io.BytesIO(raw)
                self.wfile = io.BytesIO()
                self.status = None

            def send_response(self, status):
                self.status = status

            def send_header(self, _key, _value):
                pass

            def end_headers(self):
                pass

            def response_payload(self):
                return json.loads(self.wfile.getvalue().decode('utf-8'))

        captured = {}
        profile_home = tmp_path / 'profiles' / 'work'
        fake_skill_module = types.ModuleType('tools.skills_tool')
        setattr(fake_skill_module, 'HERMES_HOME', 'default-home')
        setattr(fake_skill_module, 'SKILLS_DIR', 'default-home/skills')
        monkeypatch.setitem(sys.modules, 'tools.skills_tool', fake_skill_module)

        monkeypatch.setattr(profiles, 'get_hermes_home_for_profile', lambda profile: profile_home)
        monkeypatch.setattr(
            profiles,
            'get_profile_runtime_env',
            lambda home: {'HERMES_TEST_PROFILE_ENV': 'work-runtime'},
        )
        monkeypatch.setattr(cfg, 'get_effective_default_model', lambda: 'openai/test-main')

        def fake_resolve_model_provider(model):
            thread_env = getattr(cfg._thread_ctx, 'env', {})
            captured['model_resolution_env'] = {
                'HERMES_HOME': os.environ.get('HERMES_HOME'),
                'HERMES_TEST_PROFILE_ENV': os.environ.get('HERMES_TEST_PROFILE_ENV'),
                'THREAD_HERMES_HOME': thread_env.get('HERMES_HOME'),
                'THREAD_HERMES_TEST_PROFILE_ENV': thread_env.get('HERMES_TEST_PROFILE_ENV'),
            }
            return model, 'openai', 'https://example.test/v1'

        monkeypatch.setattr(cfg, 'resolve_model_provider', fake_resolve_model_provider)
        monkeypatch.setattr(cfg, 'resolve_custom_provider_connection', lambda provider: (None, None))

        fake_runtime_provider = types.ModuleType('hermes_cli.runtime_provider')
        fake_runtime_provider.resolve_runtime_provider = lambda requested=None: {
            'api_key': 'fake-key',
            'provider': requested or 'openai',
            'base_url': 'https://example.test/v1',
        }
        fake_hermes_cli = types.ModuleType('hermes_cli')
        fake_hermes_cli.__path__ = []
        fake_hermes_cli.runtime_provider = fake_runtime_provider
        monkeypatch.setitem(sys.modules, 'hermes_cli', fake_hermes_cli)
        monkeypatch.setitem(sys.modules, 'hermes_cli.runtime_provider', fake_runtime_provider)

        class FakeAuxClient:
            class chat:
                class completions:
                    @staticmethod
                    def create(model, messages):
                        captured['aux_create'] = {'model': model, 'messages': messages}
                        return types.SimpleNamespace(
                            choices=[
                                types.SimpleNamespace(
                                    message=types.SimpleNamespace(
                                        content='Notice: Profile-routed update summaries work.'
                                    )
                                )
                            ]
                        )

        def fake_get_text_auxiliary_client(task, main_runtime=None):
            thread_env = getattr(cfg._thread_ctx, 'env', {})
            captured['aux_env'] = {
                'HERMES_HOME': os.environ.get('HERMES_HOME'),
                'HERMES_TEST_PROFILE_ENV': os.environ.get('HERMES_TEST_PROFILE_ENV'),
                'THREAD_HERMES_HOME': thread_env.get('HERMES_HOME'),
                'THREAD_HERMES_TEST_PROFILE_ENV': thread_env.get('HERMES_TEST_PROFILE_ENV'),
                'SKILL_MODULE_HOME': getattr(fake_skill_module, 'HERMES_HOME'),
                'SKILL_MODULE_DIR': getattr(fake_skill_module, 'SKILLS_DIR'),
            }
            captured['aux_task'] = task
            captured['main_runtime'] = dict(main_runtime or {})
            return FakeAuxClient(), 'profile-compression-model'

        fake_auxiliary_client = types.ModuleType('agent.auxiliary_client')
        fake_auxiliary_client.get_text_auxiliary_client = fake_get_text_auxiliary_client
        fake_agent = types.ModuleType('agent')
        fake_agent.__path__ = []
        fake_agent.auxiliary_client = fake_auxiliary_client
        monkeypatch.setitem(sys.modules, 'agent', fake_agent)
        monkeypatch.setitem(sys.modules, 'agent.auxiliary_client', fake_auxiliary_client)

        with updates._cache_lock:
            updates._summary_cache.clear()

        monkeypatch.setenv('HERMES_HOME', 'default-home')
        monkeypatch.setenv('HERMES_TEST_PROFILE_ENV', 'default-runtime')

        body = {
            'target': 'webui',
            'updates': {
                'webui': {
                    'behind': 1,
                    'current_sha': 'profile-env-before',
                    'latest_sha': f'profile-env-after-{time.time_ns()}',
                    'compare_url': 'https://example.test/compare',
                },
            },
        }
        handler = FakeHandler(body)

        profiles.set_request_profile('work')
        try:
            routes.handle_post(handler, types.SimpleNamespace(path='/api/updates/summary'))
        finally:
            profiles.clear_request_profile()

        assert handler.status == 200
        payload = handler.response_payload()
        assert payload['generated_by'] == 'llm'
        assert captured['aux_task'] == 'compression'
        assert captured['model_resolution_env'] == {
            'HERMES_HOME': str(profile_home),
            'HERMES_TEST_PROFILE_ENV': 'work-runtime',
            'THREAD_HERMES_HOME': str(profile_home),
            'THREAD_HERMES_TEST_PROFILE_ENV': 'work-runtime',
        }
        assert captured['aux_env'] == {
            'HERMES_HOME': str(profile_home),
            'HERMES_TEST_PROFILE_ENV': 'work-runtime',
            'THREAD_HERMES_HOME': str(profile_home),
            'THREAD_HERMES_TEST_PROFILE_ENV': 'work-runtime',
            'SKILL_MODULE_HOME': profile_home,
            'SKILL_MODULE_DIR': profile_home / 'skills',
        }
        assert captured['aux_create']['model'] == 'profile-compression-model'
        assert fake_skill_module.HERMES_HOME == 'default-home'
        assert fake_skill_module.SKILLS_DIR == 'default-home/skills'
        assert os.environ.get('HERMES_HOME') == 'default-home'
        assert os.environ.get('HERMES_TEST_PROFILE_ENV') == 'default-runtime'


class TestUiJsUpdateBanner:
    """#813 + #814 — UI must show persistent error, force button, and correct toast."""

    def test_show_update_error_function_exists(self):
        src = read('static/ui.js')
        assert 'function _showUpdateError' in src, (
            "_showUpdateError() must be defined in ui.js"
        )

    def test_force_update_function_exists(self):
        src = read('static/ui.js')
        assert 'function forceUpdate' in src or 'async function forceUpdate' in src, (
            "forceUpdate() must be defined in ui.js"
        )

    def test_force_update_uses_confirm_dialog_not_native(self):
        """forceUpdate() must use showConfirmDialog(), not the banned native confirm()."""
        src = read('static/ui.js')
        m = re.search(r'function forceUpdate\b.*?\n\}', src, re.DOTALL)
        assert m, "forceUpdate() not found"
        fn = m.group(0)
        assert 'showConfirmDialog' in fn, (
            "forceUpdate() must use showConfirmDialog() not the native confirm() "
            "(native confirm is banned by test_sprint33)"
        )
        assert 'confirm(' not in fn.replace('showConfirmDialog(', ''), (
            "forceUpdate() must not use native confirm()"
        )

    def test_force_update_calls_api_updates_force(self):
        src = read('static/ui.js')
        m = re.search(r'function forceUpdate\b.*?\n\}', src, re.DOTALL)
        assert m, "forceUpdate() not found"
        fn = m.group(0)
        assert '/api/updates/force' in fn, (
            "forceUpdate() must POST to /api/updates/force"
        )

    def test_success_toast_says_restarting(self):
        src = read('static/ui.js')
        m = re.search(r'function applyUpdates\b.*?\n\}', src, re.DOTALL)
        assert m, "applyUpdates() not found"
        fn = m.group(0)
        assert 'restarting' in fn.lower(), (
            "success toast must mention 'restarting' (server self-restarts after update)"
        )
        assert 'Reloading' not in fn, (
            "success toast must not say 'Reloading' — server restarts, page reloads after"
        )

    def test_reload_uses_health_poll_not_blind_timeout(self):
        """applyUpdates must use _waitForServerThenReload() instead of a blind setTimeout.

        A fixed setTimeout race-loses against slow hardware or reverse proxies
        that return 502 immediately when the upstream socket is down.
        The polling approach retries until /health responds OK.
        """
        src = read('static/ui.js')
        m = re.search(r'function applyUpdates\b.*?\n\}', src, re.DOTALL)
        assert m, "applyUpdates() not found"
        fn = m.group(0)
        assert '_waitForServerThenReload' in fn, (
            "applyUpdates() must call _waitForServerThenReload() instead of a blind "
            "setTimeout reload — blind timeouts race-lose against slow restarts and "
            "reverse proxies that 502 immediately on restart."
        )
        assert 'setTimeout(()=>location.reload' not in fn, (
            "applyUpdates() must not use a fixed setTimeout reload — use _waitForServerThenReload()."
        )

    def test_wait_for_server_then_reload_is_defined(self):
        """_waitForServerThenReload() must actually exist — the original PR
        referenced it from applyUpdates()/forceUpdate() without defining it,
        which would have thrown ReferenceError on 'Update Now'."""
        src = read('static/ui.js')
        assert re.search(r'(async\s+)?function\s+_waitForServerThenReload\b', src), (
            "_waitForServerThenReload() is called but not defined — this breaks "
            "the Update Now flow entirely (ReferenceError at runtime)."
        )

    def test_wait_for_server_polls_health(self):
        """_waitForServerThenReload() must fetch health to determine readiness."""
        src = read('static/ui.js')
        m = re.search(r'function\s+_waitForServerThenReload\b.*?\n\}', src, re.DOTALL)
        assert m, "_waitForServerThenReload() not found"
        fn = m.group(0)
        assert "new URL('health'" in fn, (
            "_waitForServerThenReload must poll the mount-relative health endpoint "
            "to detect server readiness"
        )
        assert 'location.reload' in fn, (
            "_waitForServerThenReload must call location.reload() once the server is ready"
        )

    def test_wait_for_server_requires_new_process_identity(self):
        src = read('static/ui.js')
        fn = extract_js_function(src, '_waitForServerThenReload')
        assert 'baselineServerIdentity' in fn, (
            "_waitForServerThenReload() should capture and compare a baseline process identity"
        )
        compact = re.sub(r'\s+', '', fn)
        assert 'baselineServerIdentity.serverStartedAt!==null&&nextServerIdentity.serverStartedAt!==null&&nextServerIdentity.serverStartedAt!==baselineServerIdentity.serverStartedAt' in compact, (
            "_waitForServerThenReload() should compare server_started_at when it is available"
        )
        assert 'baselineServerIdentity.uptimeSeconds!==null&&nextServerIdentity.uptimeSeconds!==null&&nextServerIdentity.uptimeSeconds<baselineServerIdentity.uptimeSeconds' in compact, (
            "_waitForServerThenReload() should fall back to uptime_seconds when server_started_at is unavailable"
        )
        assert 'baselineServerIdentity===null' in compact, (
            "_waitForServerThenReload() should fallback to existing behavior when baseline is unavailable"
        )

    def test_wait_for_server_reloads_on_outage_when_uptime_only_not_lower(self):
        """Codex regression (#3713): when BOTH baseline and replacement expose only
        uptime_seconds (server_started_at stripped) and the replacement's uptime is
        NOT strictly lower than a very-low baseline, the `uptime < baseline` check
        never fires. A SUSTAINED restart outage (>=2 consecutive failed/non-OK probes)
        followed by a healthy response is the reliable restart signal in that case —
        without it the user is stranded on the restart banner until they manually
        reload. The >=2 threshold + outage reset on a healthy old-server response
        prevent a single transient network blip from reloading onto the old process."""
        src = read('static/ui.js')
        fn = extract_js_function(src, '_waitForServerThenReload')
        compact = re.sub(r'\s+', '', fn)
        # Outage counter incremented on thrown fetch errors AND non-OK responses.
        assert '_consecutiveOutages++' in compact, (
            "the /health probe must count failed/non-OK responses as outage evidence"
        )
        # Sustained-outage threshold (>=2) gates the uptime-only fallback — not a single blip.
        assert '_consecutiveOutages>=2' in compact, (
            "the outage fallback must require >=2 consecutive outages so a single "
            "transient blip can't trigger a premature reload onto the old server"
        )
        assert '_restartOutageObserved()&&' in compact, (
            "_waitForServerThenReload() must gate the uptime-only reload on a sustained outage"
        )
        # Outage evidence resets when the OLD server answers healthy (blip, not restart).
        assert '_consecutiveOutages=0' in compact, (
            "a healthy pre-restart-process response must reset the outage counter so "
            "unrelated blips can't accumulate into a false positive"
        )
        assert ('baselineServerIdentity.serverStartedAt===null&&nextServerIdentity.serverStartedAt===null'
                in compact), (
            "the outage fallback must be scoped to the uptime-only-on-both-sides case"
        )


    def test_wait_for_server_fallbacks_to_ready_on_missing_baseline(self):
        """Healthy /health should reload immediately when baseline identity is missing."""
        src = read('static/ui.js')
        normalize_fn = extract_js_function(src, '_normalizeHealthServerIdentity')
        identity_fn = extract_js_function(src, '_healthResponseServerIdentity')
        wait_fn = extract_js_function(src, '_waitForServerThenReload')

        script = f"""
let now = 0;
let reloads = 0;
let fetches = 0;
const responses = [
  {{ ok: true, data: {{ status: 'ok', server_started_at: null, uptime_seconds: 120 }} }},
];
global.window = {{}};
global.document = {{ baseURI: 'http://127.0.0.1:8788/' }};
global.location = {{ reload: () => {{ reloads += 1; }} }};
global.$ = () => null;
global.Date = {{ now: () => now }};
global.setTimeout = (cb, ms) => {{ now += ms || 0; cb(); return 0; }};
global.fetch = async () => {{
  fetches += 1;
  const next = responses.shift();
  if (!next) throw new Error('unexpected extra fetch');
  return {{
    ok: next.ok,
    json: async () => next.data,
  }};
}};
{normalize_fn}
{identity_fn}
{wait_fn}
(async () => {{
  await _waitForServerThenReload({{ interval: 1, maxMs: 10, baselineServerIdentity: null }});
  if (fetches !== 1) throw new Error('expected fallback baseline to reload on first healthy probe, got '+fetches);
  if (reloads !== 1) throw new Error('expected exactly one reload on first healthy probe, got '+reloads);
}})().catch(err => {{ console.error(err.stack || err.message); process.exit(1); }});
"""
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_wait_for_server_ignores_old_identity_and_reloads_on_new_identity(self):
        """Healthy /health from the old process should not reload until identity changes."""
        src = read('static/ui.js')
        normalize_fn = extract_js_function(src, '_normalizeHealthServerIdentity')
        identity_fn = extract_js_function(src, '_healthResponseServerIdentity')
        wait_fn = extract_js_function(src, '_waitForServerThenReload')

        script = f"""
let now = 0;
let reloads = 0;
let fetches = 0;
const responses = [
  {{ ok: true, data: {{ status: 'ok', server_started_at: '1001.234', uptime_seconds: 1000 }} }},
  {{ ok: true, data: {{ status: 'ok', server_started_at: '1001.234', uptime_seconds: 2000 }} }},
  {{ ok: true, data: {{ status: 'ok', server_started_at: '1001.235', uptime_seconds: 2010 }} }},
];
global.window = {{}};
global.document = {{ baseURI: 'http://127.0.0.1:8788/' }};
global.location = {{ reload: () => {{ reloads += 1; }} }};
global.$ = () => null;
global.Date = {{ now: () => now }};
global.setTimeout = (cb, ms) => {{ now += ms || 0; cb(); return 0; }};
global.fetch = async () => {{
  fetches += 1;
  const next = responses.shift();
  if (!next) throw new Error('unexpected extra fetch');
  return {{
    ok: next.ok,
    json: async () => next.data,
  }};
}};
{normalize_fn}
{identity_fn}
{wait_fn}
(async () => {{
  await _waitForServerThenReload({{ interval: 1, maxMs: 20, baselineServerIdentity: {{ serverStartedAt: '1001.234', uptimeSeconds: 999 }} }});
  if (fetches !== 3) throw new Error('expected old-process health to be ignored before identity changes, got '+fetches);
  if (reloads !== 1) throw new Error('expected exactly one reload after new identity, got '+reloads);
}})().catch(err => {{ console.error(err.stack || err.message); process.exit(1); }});
"""
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_wait_for_server_falls_back_to_uptime_when_started_at_is_missing(self):
        src = read('static/ui.js')
        normalize_fn = extract_js_function(src, '_normalizeHealthServerIdentity')
        identity_fn = extract_js_function(src, '_healthResponseServerIdentity')
        wait_fn = extract_js_function(src, '_waitForServerThenReload')

        script = f"""
let now = 0;
let reloads = 0;
let fetches = 0;
const responses = [
  {{ ok: true, data: {{ status: 'ok', server_started_at: null, uptime_seconds: 120 }} }},
  {{ ok: true, data: {{ status: 'ok', server_started_at: null, uptime_seconds: 2 }} }},
];
global.window = {{}};
global.document = {{ baseURI: 'http://127.0.0.1:8788/' }};
global.location = {{ reload: () => {{ reloads += 1; }} }};
global.$ = () => null;
global.Date = {{ now: () => now }};
global.setTimeout = (cb, ms) => {{ now += ms || 0; cb(); return 0; }};
global.fetch = async () => {{
  fetches += 1;
  const next = responses.shift();
  if (!next) throw new Error('unexpected extra fetch');
  return {{
    ok: next.ok,
    json: async () => next.data,
  }};
}};
{normalize_fn}
{identity_fn}
{wait_fn}
(async () => {{
  await _waitForServerThenReload({{ interval: 1, maxMs: 20, baselineServerIdentity: {{ serverStartedAt: null, uptimeSeconds: 120 }} }});
  if (fetches !== 2) throw new Error('expected uptime fallback to wait for a lower uptime, got '+fetches);
  if (reloads !== 1) throw new Error('expected exactly one reload after uptime fallback identified a new process, got '+reloads);
}})().catch(err => {{ console.error(err.stack || err.message); process.exit(1); }});
"""
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_wait_for_server_accepts_new_started_at_when_baseline_lacked_one(self):
        src = read('static/ui.js')
        normalize_fn = extract_js_function(src, '_normalizeHealthServerIdentity')
        identity_fn = extract_js_function(src, '_healthResponseServerIdentity')
        wait_fn = extract_js_function(src, '_waitForServerThenReload')

        script = f"""
let now = 0;
let reloads = 0;
let fetches = 0;
const responses = [
  {{ ok: true, data: {{ status: 'ok', server_started_at: '1001.300', uptime_seconds: 120 }} }},
];
global.window = {{}};
global.document = {{ baseURI: 'http://127.0.0.1:8788/' }};
global.location = {{ reload: () => {{ reloads += 1; }} }};
global.$ = () => null;
global.Date = {{ now: () => now }};
global.setTimeout = (cb, ms) => {{ now += ms || 0; cb(); return 0; }};
global.fetch = async () => {{
  fetches += 1;
  const next = responses.shift();
  if (!next) throw new Error('unexpected extra fetch');
  return {{
    ok: next.ok,
    json: async () => next.data,
  }};
}};
{normalize_fn}
{identity_fn}
{wait_fn}
(async () => {{
  await _waitForServerThenReload({{ interval: 1, maxMs: 20, baselineServerIdentity: {{ serverStartedAt: null, uptimeSeconds: 120 }} }});
  if (fetches !== 1) throw new Error('expected new server_started_at to trigger reload on first healthy probe, got '+fetches);
  if (reloads !== 1) throw new Error('expected exactly one reload when replacement server exposes server_started_at, got '+reloads);
}})().catch(err => {{ console.error(err.stack || err.message); process.exit(1); }});
"""
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_wait_for_server_reloads_when_replacement_health_has_no_identity_fields(self):
        src = read('static/ui.js')
        normalize_fn = extract_js_function(src, '_normalizeHealthServerIdentity')
        identity_fn = extract_js_function(src, '_healthResponseServerIdentity')
        wait_fn = extract_js_function(src, '_waitForServerThenReload')

        script = f"""
let now = 0;
let reloads = 0;
let fetches = 0;
const responses = [
  {{ ok: true, data: {{ status: 'ok', server_started_at: null, uptime_seconds: null }} }},
];
global.window = {{}};
global.document = {{ baseURI: 'http://127.0.0.1:8788/' }};
global.location = {{ reload: () => {{ reloads += 1; }} }};
global.$ = () => null;
global.Date = {{ now: () => now }};
global.setTimeout = (cb, ms) => {{ now += ms || 0; cb(); return 0; }};
global.fetch = async () => {{
  fetches += 1;
  const next = responses.shift();
  if (!next) throw new Error('unexpected extra fetch');
  return {{
    ok: next.ok,
    json: async () => next.data,
  }};
}};
{normalize_fn}
{identity_fn}
{wait_fn}
(async () => {{
  await _waitForServerThenReload({{ interval: 1, maxMs: 20, baselineServerIdentity: {{ serverStartedAt: '1001.234', uptimeSeconds: null }} }});
  if (fetches !== 1) throw new Error('expected identity-less healthy replacement to trigger reload on first probe, got '+fetches);
  if (reloads !== 1) throw new Error('expected exactly one reload when replacement health exposes no identity fields, got '+reloads);
}})().catch(err => {{ console.error(err.stack || err.message); process.exit(1); }});
"""
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_wait_for_server_reloads_when_full_baseline_loses_all_identity_fields(self):
        src = read('static/ui.js')
        normalize_fn = extract_js_function(src, '_normalizeHealthServerIdentity')
        identity_fn = extract_js_function(src, '_healthResponseServerIdentity')
        wait_fn = extract_js_function(src, '_waitForServerThenReload')

        script = f"""
let now = 0;
let reloads = 0;
let fetches = 0;
const responses = [
  {{ ok: true, data: {{ status: 'ok', server_started_at: null, uptime_seconds: null }} }},
];
global.window = {{}};
global.document = {{ baseURI: 'http://127.0.0.1:8788/' }};
global.location = {{ reload: () => {{ reloads += 1; }} }};
global.$ = () => null;
global.Date = {{ now: () => now }};
global.setTimeout = (cb, ms) => {{ now += ms || 0; cb(); return 0; }};
global.fetch = async () => {{
  fetches += 1;
  const next = responses.shift();
  if (!next) throw new Error('unexpected extra fetch');
  return {{
    ok: next.ok,
    json: async () => next.data,
  }};
}};
{normalize_fn}
{identity_fn}
{wait_fn}
(async () => {{
  await _waitForServerThenReload({{ interval: 1, maxMs: 20, baselineServerIdentity: {{ serverStartedAt: '1001.234', uptimeSeconds: 120 }} }});
  if (fetches !== 1) throw new Error('expected full-baseline identity loss to trigger reload on first probe, got '+fetches);
  if (reloads !== 1) throw new Error('expected exactly one reload when replacement health drops all identity fields after a full baseline, got '+reloads);
}})().catch(err => {{ console.error(err.stack || err.message); process.exit(1); }});
"""
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_wait_for_server_reloads_when_baseline_started_at_degrades_to_uptime_only(self):
        src = read('static/ui.js')
        normalize_fn = extract_js_function(src, '_normalizeHealthServerIdentity')
        identity_fn = extract_js_function(src, '_healthResponseServerIdentity')
        wait_fn = extract_js_function(src, '_waitForServerThenReload')

        script = f"""
let now = 0;
let reloads = 0;
let fetches = 0;
const responses = [
  {{ ok: true, data: {{ status: 'ok', server_started_at: null, uptime_seconds: 12 }} }},
];
global.window = {{}};
global.document = {{ baseURI: 'http://127.0.0.1:8788/' }};
global.location = {{ reload: () => {{ reloads += 1; }} }};
global.$ = () => null;
global.Date = {{ now: () => now }};
global.setTimeout = (cb, ms) => {{ now += ms || 0; cb(); return 0; }};
global.fetch = async () => {{
  fetches += 1;
  const next = responses.shift();
  if (!next) throw new Error('unexpected extra fetch');
  return {{
    ok: next.ok,
    json: async () => next.data,
  }};
}};
{normalize_fn}
{identity_fn}
{wait_fn}
(async () => {{
  await _waitForServerThenReload({{ interval: 1, maxMs: 20, baselineServerIdentity: {{ serverStartedAt: '1001.234', uptimeSeconds: 120 }} }});
  if (fetches !== 1) throw new Error('expected uptime-only healthy replacement to trigger reload on first probe, got '+fetches);
  if (reloads !== 1) throw new Error('expected exactly one reload when started_at degrades to uptime-only health, got '+reloads);
}})().catch(err => {{ console.error(err.stack || err.message); process.exit(1); }});
"""
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_apply_and_force_updates_capture_identity(self):
        src = read('static/ui.js')
        apply_fn = re.search(r'function\s+applyUpdates\b.*?\n\}', src, re.DOTALL)
        force_fn = re.search(r'function\s+forceUpdate\b.*?\n\}', src, re.DOTALL)
        assert apply_fn, "applyUpdates() not found"
        assert force_fn, "forceUpdate() not found"
        apply_body = apply_fn.group(0)
        force_body = force_fn.group(0)
        assert '_readHealthServerIdentity()' in apply_body, (
            "applyUpdates() must call _readHealthServerIdentity() before reload wait"
        )
        assert '_readHealthServerIdentity()' in force_body, (
            "forceUpdate() must call _readHealthServerIdentity() before reload wait"
        )
        assert '_waitForServerThenReload({baselineServerIdentity})' in apply_body, (
            "applyUpdates() must pass baselineServerIdentity to _waitForServerThenReload()"
        )
        assert '_waitForServerThenReload({baselineServerIdentity})' in force_body, (
            "forceUpdate() must pass baselineServerIdentity to _waitForServerThenReload()"
        )
        assert apply_body.index('_readHealthServerIdentity()') < apply_body.index('_waitForServerThenReload({baselineServerIdentity})'), (
            "applyUpdates() must capture baseline before reload scheduling"
        )
        assert force_body.index('_readHealthServerIdentity()') < force_body.index("const res=await api('/api/updates/force'"), (
            "forceUpdate() must capture baseline before force POST"
        )

    def test_health_identity_helper_prefers_server_started_at_and_keeps_uptime_fallback(self):
        src = read('static/ui.js')
        normalize_fn = extract_js_function(src, '_normalizeHealthServerIdentity')
        identity_fn = extract_js_function(src, '_healthResponseServerIdentity')

        script = f"""
{normalize_fn}
{identity_fn}
const preferred = _healthResponseServerIdentity({{ server_started_at: '1001.234', uptime_seconds: 900 }});
if (!preferred || preferred.serverStartedAt !== '1001.234') {{
  throw new Error('expected server_started_at to be the preferred identity field');
}}
if (preferred.uptimeSeconds !== 900) {{
  throw new Error('expected uptime_seconds to remain available for fallback comparisons');
}}
const fallback = _healthResponseServerIdentity({{ server_started_at: null, uptime_seconds: 120 }});
if (!fallback || fallback.serverStartedAt !== null || fallback.uptimeSeconds !== 120) {{
  throw new Error('expected uptime_seconds fallback identity when server_started_at is unavailable');
}}
if (_healthResponseServerIdentity({{ server_started_at: null, uptime_seconds: null }}) !== null) {{
  throw new Error('expected null identity when /health exposes neither started_at nor uptime');
}}
"""
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_refresh_session_handles_restart_mode(self):
        """When _restartingForUpdate flag is set, refreshSession() must do a
        full page reload rather than hit /api/session (which will 502 while
        the server is down)."""
        src = read('static/ui.js')
        m = re.search(r'async function refreshSession\b.*?\n\}', src, re.DOTALL)
        assert m, "refreshSession() not found"
        fn = m.group(0)
        assert '_restartingForUpdate' in fn and 'location.reload' in fn, (
            "refreshSession() must check the restart flag and bypass /api/session "
            "when the server is mid-restart."
        )

    def test_conflict_response_shows_force_button(self):
        src = read('static/ui.js')
        m = re.search(r'function _showUpdateError\b.*?\n\}', src, re.DOTALL)
        assert m, "_showUpdateError() not found"
        fn = m.group(0)
        assert 'conflict' in fn or 'diverged' in fn, (
            "_showUpdateError must check res.conflict / res.diverged to show force button"
        )
        assert 'btnForceUpdate' in fn or 'forceBtn' in fn, (
            "_showUpdateError must reference the force update button"
        )
        assert 'forceBtn.disabled=false' in fn, (
            "_showUpdateError must re-enable a force button hidden by a manual WebUI notice"
        )
        assert 'clearLockBtn.disabled=false' in fn, (
            "_showUpdateError must re-enable a clear-lock recovery button"
        )
        assert '_updateRecoveryGeneration' in fn, (
            "_showUpdateError must invalidate older update-check recovery state"
        )

    def test_error_displayed_persistently_not_just_toast(self):
        src = read('static/ui.js')
        m = re.search(r'function _showUpdateError\b.*?\n\}', src, re.DOTALL)
        assert m
        fn = m.group(0)
        assert 'updateError' in fn, (
            "_showUpdateError must write to the #updateError element for persistent display"
        )


# Update payloads for checkUpdatesNow() and the target list the shared
# formatter must produce for each of them (#8283). The Settings summary
# template (settings_updates_available_targets) only wraps that list: the
# formatter owns the count and the unit ("WebUI: 2 releases").
SETTINGS_UPDATE_CASES = {
    'one_release': (
        {'webui': {'behind': 1, 'release_based': True, 'current_version': 'v0.52.0',
                   'latest_version': 'v0.52.1', 'latest_tag': 'v0.52.1'},
         'agent': {'behind': 0}},
        'WebUI (v0.52.0 -> v0.52.1): 1 release',
    ),
    'two_releases': (
        {'webui': {'behind': 2, 'release_based': True, 'current_version': 'v0.52.0',
                   'latest_version': 'v0.52.2', 'latest_tag': 'v0.52.2'},
         'agent': {'behind': 0}},
        'WebUI (v0.52.0 -> v0.52.2): 2 releases',
    ),
    'one_update': (
        {'webui': {'behind': 1, 'branch': 'origin/master'}, 'agent': {'behind': 0}},
        'WebUI (origin/master): 1 update',
    ),
    'three_updates': (
        {'webui': {'behind': 0}, 'agent': {'behind': 3, 'branch': 'origin/main'}},
        'Agent (origin/main): 3 updates',
    ),
    'webui_and_agent': (
        {'webui': {'behind': 2, 'release_based': True, 'current_version': 'v0.52.0',
                   'latest_version': 'v0.52.2', 'latest_tag': 'v0.52.2'},
         'agent': {'behind': 3, 'branch': 'origin/main'}},
        'WebUI (v0.52.0 -> v0.52.2): 2 releases, Agent (origin/main): 3 updates',
    ),
    'tag_suffix': (
        {'webui': {'behind': 1, 'branch': 'origin/master', 'latest_tag': 'v0.52.1'},
         'agent': {'behind': 0}},
        'WebUI (origin/master): 1 update',
    ),
    'manual_update': (
        {'webui': {'no_git': True, 'manual_update': True, 'behind': 1, 'release_based': True,
                   'current_version': 'v0.51.833', 'latest_version': 'v0.51.913'},
         'agent': None},
        'WebUI (v0.51.833 -> v0.51.913): 1 release',
    ),
    'agent_no_git': (
        {'webui': {'behind': 1, 'branch': 'origin/master'}, 'agent': {'no_git': True}},
        'WebUI (origin/master): 1 update',
    ),
    'up_to_date': (
        {'webui': {'behind': 0, 'latest_tag': 'v0.52.1'}, 'agent': {'behind': 0}},
        None,
    ),
}

_SETTINGS_UPDATE_STATUS_DRIVER = r"""
const fs = require('fs');
const vm = require('vm');
const elements = {
  btnCheckUpdatesNow: { disabled: false },
  checkUpdatesLabel: { textContent: '' },
  checkUpdatesSpinner: { style: { display: 'none' } },
  checkUpdatesStatus: { textContent: '', style: { color: '' } },
};
let apiData = null;
const ctx = {
  console,
  window: {},
  localStorage: { getItem: () => null, setItem: () => {} },
  document: { documentElement: { lang: '' }, querySelectorAll: () => [] },
  $: (id) => elements[id] || null,
  api: async () => JSON.parse(JSON.stringify(apiData)),
  _showUpdateBanner: () => {},
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(__I18N_PATH__, 'utf8'), ctx);
vm.runInContext(__HELPERS__, ctx);
const cases = __CASES__;
(async () => {
  const out = {};
  for (const lang of Object.keys(vm.runInContext('LOCALES', ctx))) {
    vm.runInContext('setLocale(' + JSON.stringify(lang) + ')', ctx);
    const status = {};
    for (const [name, payload] of Object.entries(cases)) {
      apiData = payload;
      elements.checkUpdatesStatus.textContent = '';
      await ctx.checkUpdatesNow();
      status[name] = elements.checkUpdatesStatus.textContent;
    }
    const values = vm.runInContext(`({
      template: t('settings_updates_available_targets'),
      hasCountKey: Object.prototype.hasOwnProperty.call(LOCALES[${JSON.stringify(lang)}], 'settings_updates_available'),
      manual: t('settings_update_manual_docker', 'docker pull ghcr.io/nesquena/hermes-webui:latest'),
      noGit: t('settings_update_no_git'),
      tag: t('settings_latest_tag_suffix').replace('{0}', 'v0.52.1'),
      upToDate: t('settings_up_to_date'),
    })`, ctx);
    out[lang] = { status, values };
  }
  process.stdout.write(JSON.stringify(out));
})().catch(err => { console.error(err && err.stack || err); process.exit(1); });
"""


def _render_settings_update_status(cases, *, with_formatter=True):
    """Run the real checkUpdatesNow() with the real static/i18n.js in every locale.

    Returns {locale: {'status': {case: text}, 'values': {...}}}.
    """
    ui_src = read('static/ui.js')
    panels_src = read('static/panels.js')
    helpers = [
        extract_js_function(ui_src, '_updateTargetArrowNamesTag'),
        extract_js_function(ui_src, '_formatManualUpdateInstruction'),
        extract_js_function(ui_src, '_formatUpdateCheckError'),
        extract_js_function(panels_src, 'checkUpdatesNow'),
    ]
    if with_formatter:
        helpers.insert(0, extract_js_function(ui_src, '_formatUpdateTargetStatus'))
    script = (
        _SETTINGS_UPDATE_STATUS_DRIVER
        .replace('__I18N_PATH__', json.dumps(str(REPO / 'static' / 'i18n.js')))
        .replace('__HELPERS__', json.dumps('\n'.join(helpers)))
        .replace('__CASES__', json.dumps(cases))
    )
    proc = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True, encoding='utf-8')
    return json.loads(proc.stdout)


class TestUpdateBannerUx:
    def test_update_banner_includes_release_labels(self):
        src = read('static/ui.js')
        assert 'function _formatUpdateTargetStatus' in src
        assert 'info.release_based' in src
        assert 'info.current_version' in src
        assert 'info.latest_version' in src
        assert "_formatUpdateTargetStatus('WebUI',data.webui)" in src
        assert "_formatUpdateTargetStatus('Agent',data.agent)" in src

    def test_settings_update_check_uses_same_repo_branch_formatter(self):
        src = read('static/panels.js')
        m = re.search(r'async function checkUpdatesNow\b.*?\n\}', src, re.DOTALL)
        assert m, "checkUpdatesNow() not found"
        fn = m.group(0)
        assert '_formatUpdateTargetStatus' in fn
        assert "formatUpdatePart('WebUI',data.webui)" in fn
        assert "formatUpdatePart('Agent',data.agent)" in fn
        assert "data.webui&&data.webui.no_git&&!data.webui.manual_update" in fn

    def test_check_updates_now_tag_fallback_is_webui_first_and_spaced(self):
        """PR #6859 — the tag suffix must keep the WebUI-first chain and an
        explicit space before the localized suffix on both status branches.

        Pins the two frontend shapes the backend tests cannot see: the source
        ORDER (WebUI tag data wins over agent tag data) and the separator that
        needed the follow-up spacing commit. NO latest_version fallback: on
        the stable up-to-date payload it holds the CURRENT tag, which would
        mislabel it as "Latest" (review item S1) — the backend emits
        latest_tag on both payload shapes instead.
        """
        src = read('static/panels.js')
        m = re.search(r'async function checkUpdatesNow\b.*?\n\}', src, re.DOTALL)
        assert m, "checkUpdatesNow() not found"
        fn = m.group(0)
        # Frontend must use latest_tag only — no latest_version fallback.
        assert 'data.webui.latest_tag' in fn, 'WebUI tag chain missing'
        assert 'data.agent.latest_tag' in fn, 'agent tag chain missing'
        assert fn.index('data.webui.latest_tag') < fn.index('data.agent.latest_tag'), (
            'WebUI tag data must be preferred over agent tag data'
        )
        assert 'latest_version' not in fn, (
            'latest_version fallback must be gone (S1: it holds the CURRENT '
            'tag on the stable up-to-date payload and would mislabel "Latest")'
        )
        # Both the updates-available and up-to-date branches must append the
        # suffix with an explicit space (never a cramped '·').
        assert fn.count("' ' + t('settings_latest_tag_suffix')") == 2, (
            'both status branches must append the tag suffix with a leading space'
        )

    def test_check_updates_now_renders_tag_suffix_spaced_and_webui_first(self):
        """Behavioral twin: checkUpdatesNow() must render ' · Latest tag: …'
        with the space, prefer the WebUI tag over the agent tag, fall back to
        latest_version on the release path, and omit the suffix when no tag
        data exists anywhere.
        """
        ui_src = read('static/ui.js')
        panels_src = read('static/panels.js')
        format_fn = extract_js_function(ui_src, '_formatUpdateTargetStatus') + '\n' + extract_js_function(ui_src, '_updateTargetArrowNamesTag')
        instruction_fn = extract_js_function(ui_src, '_formatManualUpdateInstruction')
        error_fn = extract_js_function(ui_src, '_formatUpdateCheckError')
        check_fn = extract_js_function(panels_src, 'checkUpdatesNow')
        script = f"""
global.window = {{}};
const state = {{
  btnCheckUpdatesNow: {{ disabled: false }},
  checkUpdatesLabel: {{ textContent: '' }},
  checkUpdatesSpinner: {{ style: {{ display: 'none' }} }},
  checkUpdatesStatus: {{ textContent: '', style: {{ color: '' }} }},
}};
let apiData = {{
  webui: {{ latest_tag: 'v0.51.913', behind: 1 }},
  agent: {{ latest_tag: 'v9.9.9', behind: 2 }},
}};
function $(id) {{ return state[id] || null; }}
function t(key, ...args) {{
  const values = {{
    settings_checking: 'Checking',
    settings_check_now: 'Check now',
    settings_updates_available_targets: '{{0}} available',
    settings_update_no_git: 'Cannot check for updates',
    settings_update_manual_docker: 'Manual update required: run {{0}}, then recreate the container.',
    settings_up_to_date: 'Up to date',
    settings_update_check_failed: 'Check failed',
    settings_latest_tag_suffix: '· Latest tag: {{0}}',
  }};
  // Match the real t(): numbered placeholders are only interpolated when
  // args are passed — callers of settings_latest_tag_suffix do the {0}
  // substitution themselves, so the placeholder must survive t() intact.
  if(!args.length) return values[key] || key;
  return (values[key] || key).replace(/\\{{(\\d+)\\}}/g, (_, i) => args[Number(i)] ?? '');
}}
async function api() {{ return apiData; }}
function _showUpdateBanner() {{}}
{format_fn}
{instruction_fn}
{error_fn}
{check_fn}
(async () => {{
  // Branch path, both tags present → WebUI tag wins, spaced suffix.
  await checkUpdatesNow();
  const txt = state.checkUpdatesStatus.textContent;
  if(txt.indexOf('v0.51.913') === -1) throw new Error('webui tag missing: '+txt);
  if(txt.indexOf('v9.9.9') !== -1) throw new Error('agent tag must not win over webui: '+txt);
  if(txt.indexOf(' · Latest tag: v0.51.913') === -1) throw new Error('tag suffix must be spaced: '+txt);
  // Release path (stable channel): backend now emits latest_tag on the
  // release payload too — no latest_version fallback in the frontend (S1).
  apiData = {{ webui: {{ latest_tag: 'v0.51.900', behind: 1 }}, agent: null }};
  state.checkUpdatesStatus.textContent = '';
  await checkUpdatesNow();
  if(state.checkUpdatesStatus.textContent.indexOf(' · Latest tag: v0.51.900') === -1) throw new Error('release-path fallback failed: '+state.checkUpdatesStatus.textContent);
  // Up-to-date branch also carries the suffix.
  apiData = {{ webui: {{ latest_tag: 'v0.51.913', behind: 0 }}, agent: null }};
  state.checkUpdatesStatus.textContent = '';
  await checkUpdatesNow();
  if(state.checkUpdatesStatus.textContent.indexOf('Up to date · Latest tag: v0.51.913') === -1) throw new Error('up-to-date branch must show spaced tag suffix: '+state.checkUpdatesStatus.textContent);
  // #6859 fold r3: the suffix is dropped ONLY when the tag's own target arrow names it.
  apiData = {{ webui: {{ latest_tag: 'v0.52.1', behind: 0 }}, agent: {{ behind: 1, branch: 'origin/fix-v0.52.1' }} }};
  state.checkUpdatesStatus.textContent = '';
  await checkUpdatesNow();
  if(state.checkUpdatesStatus.textContent.indexOf(' · Latest tag: v0.52.1') === -1) throw new Error('agent branch containing the tag must not hide it: '+state.checkUpdatesStatus.textContent);
  apiData = {{ webui: {{ latest_tag: 'v0.52.1', behind: 0 }}, agent: {{ behind: 1, release_based: true, current_version: 'v0.52.9', latest_version: 'v0.52.10', latest_tag: 'v0.52.10' }} }};
  state.checkUpdatesStatus.textContent = '';
  await checkUpdatesNow();
  if(state.checkUpdatesStatus.textContent.indexOf(' · Latest tag: v0.52.1') === -1) throw new Error('agent v0.52.10 must not hide webui v0.52.1: '+state.checkUpdatesStatus.textContent);
  apiData = {{ webui: {{ latest_tag: 'v0.52.1', behind: 1, release_based: true, current_version: 'v0.52.0', latest_version: 'v0.52.1' }}, agent: null }};
  state.checkUpdatesStatus.textContent = '';
  await checkUpdatesNow();
  if(state.checkUpdatesStatus.textContent.indexOf('Latest tag') !== -1) throw new Error('arrow already names the tag; suffix must be skipped: '+state.checkUpdatesStatus.textContent);
  // No tag fields anywhere → no suffix.
  apiData = {{ webui: {{ behind: 1 }}, agent: null }};
  state.checkUpdatesStatus.textContent = '';
  await checkUpdatesNow();
  if(state.checkUpdatesStatus.textContent.indexOf('Latest tag') !== -1) throw new Error('no-tags payload must omit suffix: '+state.checkUpdatesStatus.textContent);
}})().catch(err => {{ console.error(err.message); process.exit(1); }});
"""
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_check_updates_status_wraps_on_narrow_viewports(self):
        """PR #6859 review — mixed updates-available + tag suffix must wrap.

        The production status (`WebUI: 1 update, Agent: 2 updates available
        · Latest tag: v0.51.913`) is wider than a ~296–351 px phone
        content area. Pin
        both the real checkUpdatesNow() string and the CSS wrap rules so a
        later refactor cannot restore nowrap overflow.
        """
        css = read('static/style.css')
        global_rule = re.search(r'#checkUpdatesStatus\{[^}]*\}', css)
        assert global_rule, '#checkUpdatesStatus rule missing'
        global_compact = global_rule.group(0).replace(' ', '')
        assert 'white-space:nowrap' not in global_compact, (
            'global #checkUpdatesStatus must not force a single unbreakable line'
        )
        assert 'white-space:normal' in global_compact
        assert 'overflow-wrap:anywhere' in global_compact
        assert 'min-width:0' in global_compact

        # Search every 768px block: master has other (nested) 768px blocks earlier in the file, e.g. the #6978
        # todo tray, so the first match is not necessarily the one carrying this override.
        medias = list(re.finditer(
            r'@media\s*\(\s*max-width\s*:\s*768px\s*\)\s*\{',
            css,
        ))
        assert medias, '@media (max-width: 768px) missing'
        mobile_rule = None
        for media in medias:
            open_brace = media.end() - 1
            depth = 0
            end = None
            for idx in range(open_brace, len(css)):
                if css[idx] == '{':
                    depth += 1
                elif css[idx] == '}':
                    depth -= 1
                    if depth == 0:
                        end = idx
                        break
            assert end is not None
            mobile_block = css[open_brace:end + 1]
            mobile_rule = re.search(r'#checkUpdatesStatus\{[^}]*\}', mobile_block)
            if mobile_rule:
                break
        assert mobile_rule, (
            '#checkUpdatesStatus wrap override missing from the 768px block'
        )
        mobile_compact = mobile_rule.group(0).replace(' ', '')
        assert 'white-space:normal' in mobile_compact
        assert 'overflow-wrap:anywhere' in mobile_compact
        assert 'min-width:0' in mobile_compact

        ui_src = read('static/ui.js')
        panels_src = read('static/panels.js')
        format_fn = extract_js_function(ui_src, '_formatUpdateTargetStatus') + '\n' + extract_js_function(ui_src, '_updateTargetArrowNamesTag')
        instruction_fn = extract_js_function(ui_src, '_formatManualUpdateInstruction')
        error_fn = extract_js_function(ui_src, '_formatUpdateCheckError')
        check_fn = extract_js_function(panels_src, 'checkUpdatesNow')
        script = f"""
global.window = {{}};
const state = {{
  btnCheckUpdatesNow: {{ disabled: false }},
  checkUpdatesLabel: {{ textContent: '' }},
  checkUpdatesSpinner: {{ style: {{ display: 'none' }} }},
  checkUpdatesStatus: {{ textContent: '', style: {{ color: '' }} }},
}};
const apiData = {{
  webui: {{ latest_tag: 'v0.51.913', behind: 1 }},
  agent: {{ latest_tag: 'v9.9.9', behind: 2 }},
}};
function $(id) {{ return state[id] || null; }}
function t(key, ...args) {{
  const values = {{
    settings_checking: 'Checking',
    settings_check_now: 'Check now',
    settings_updates_available_targets: '{{0}} available',
    settings_update_no_git: 'Cannot check for updates',
    settings_update_manual_docker: 'Manual update required: run {{0}}, then recreate the container.',
    settings_up_to_date: 'Up to date',
    settings_update_check_failed: 'Check failed',
    settings_latest_tag_suffix: '· Latest tag: {{0}}',
  }};
  if(!args.length) return values[key] || key;
  return (values[key] || key).replace(/\\{{(\\d+)\\}}/g, (_, i) => args[Number(i)] ?? '');
}}
async function api() {{ return apiData; }}
function _showUpdateBanner() {{}}
{format_fn}
{instruction_fn}
{error_fn}
{check_fn}
(async () => {{
  await checkUpdatesNow();
  const txt = state.checkUpdatesStatus.textContent;
  const expected = 'WebUI: 1 update, Agent: 2 updates available · Latest tag: v0.51.913';
  if(txt !== expected) throw new Error('narrow-viewport production status mismatch: '+txt);
}})().catch(err => {{ console.error(err.message); process.exit(1); }});
"""
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_settings_update_status_names_the_unit_once_in_every_locale(self):
        """#8283: the formatter's list ("WebUI: 2 releases") used to go into a
        count template, which rendered "WebUI: 2 releases update(s) available".
        Run the real checkUpdatesNow() with the real locale strings and check
        the complete status for one/several releases, one/several branch updates
        and WebUI plus Agent, keeping the tag-suffix, manual-update, no-git and
        up-to-date behaviour.
        """
        cases = {name: payload for name, (payload, _) in SETTINGS_UPDATE_CASES.items()}
        rendered = _render_settings_update_status(cases)

        en = rendered['en']['status']
        assert en['one_release'] == 'WebUI (v0.52.0 -> v0.52.1): 1 release available'
        assert en['two_releases'] == 'WebUI (v0.52.0 -> v0.52.2): 2 releases available'
        assert en['one_update'] == 'WebUI (origin/master): 1 update available'
        assert en['three_updates'] == 'Agent (origin/main): 3 updates available'
        assert en['webui_and_agent'] == (
            'WebUI (v0.52.0 -> v0.52.2): 2 releases, Agent (origin/main): 3 updates available'
        )
        assert en['tag_suffix'] == (
            'WebUI (origin/master): 1 update available ·\u00a0Latest\u00a0tag:\u00a0v0.52.1'
        )
        assert en['manual_update'] == (
            'WebUI (v0.51.833 -> v0.51.913): 1 release available · Manual update required: '
            'run docker pull ghcr.io/nesquena/hermes-webui:latest, then recreate the container.'
        )
        assert en['agent_no_git'] == (
            "WebUI (origin/master): 1 update available · Can't check for updates (not a git checkout)"
        )
        assert en['up_to_date'] == 'Up to date \u2713 ·\u00a0Latest\u00a0tag:\u00a0v0.52.1'

        # Every locale: the template wraps the formatter's list once and adds no unit.
        for lang, data in rendered.items():
            status, values = data['status'], data['values']
            template = values['template']
            assert template.count('{0}') == 1 and '{count}' not in template, (lang, template)
            assert not values['hasCountKey'], f'{lang} still defines settings_updates_available'
            # Count-style plural markers ("update(s)", "aggiornamento/i") belong to a count template.
            assert not re.search(r'\(\w{1,3}\)|/\w\b', template.replace('{0}', '')), (lang, template)
            expected = {
                name: template.replace('{0}', targets)
                for name, (_, targets) in SETTINGS_UPDATE_CASES.items()
                if targets is not None
            }
            for name in ('one_release', 'two_releases', 'one_update', 'three_updates', 'webui_and_agent'):
                # The formatter's English unit words, one per target, are the only ones in the line.
                units = re.findall(r'(?i)\b(?:release|update)s?\b', status[name])
                assert len(units) == SETTINGS_UPDATE_CASES[name][1].count(':'), (lang, status[name])
            expected['tag_suffix'] += ' ' + values['tag']
            expected['manual_update'] += ' · ' + values['manual']
            expected['agent_no_git'] += ' · ' + values['noGit']
            expected['up_to_date'] = values['upToDate'] + ' ' + values['tag']
            assert status == expected, lang

    def test_settings_update_status_fallback_formatter_keeps_the_unit(self):
        """Without ui.js's formatter the panels.js fallback must add the unit
        itself, since the summary template no longer does (#8283)."""
        rendered = _render_settings_update_status({
            'one': {'webui': {'behind': 1}, 'agent': None},
            'several': {'webui': {'behind': 2}, 'agent': {'behind': 1}},
        }, with_formatter=False)
        assert rendered['en']['status'] == {
            'one': 'WebUI: 1 update available',
            'several': 'WebUI: 2 updates, Agent: 1 update available',
        }

    def test_manual_webui_no_git_updates_are_bannerable_but_plain_no_git_stays_hidden(self):
        src = read('static/ui.js')
        format_fn = extract_js_function(src, '_formatUpdateTargetStatus')
        instruction_fn = extract_js_function(src, '_formatManualUpdateInstruction')
        script = f"""
function t(key, ...args) {{
  const values = {{ settings_update_manual_docker: 'Manual update required: run {{0}}, then recreate the container.' }};
  return (values[key] || key).replace(/\{{(\d+)\}}/g, (_, i) => args[Number(i)] ?? '');
}}
{format_fn}
{instruction_fn}
const manual=_formatUpdateTargetStatus('WebUI', {{
  no_git: true,
  manual_update: true,
  behind: 1,
  release_based: true,
  current_version: 'v0.51.833',
  latest_version: 'v0.51.913',
}});
if(manual !== 'WebUI (v0.51.833 -> v0.51.913): 1 release') throw new Error('manual webui update must be bannerable: '+manual);
const instruction=_formatManualUpdateInstruction({{ no_git: true, manual_update: true, behind: 1 }});
if(!instruction || instruction.indexOf('docker pull ghcr.io/nesquena/hermes-webui:latest') === -1) throw new Error('manual webui update must include pull guidance: '+instruction);
if(_formatManualUpdateInstruction({{ no_git: true, behind: 1 }}) !== null) throw new Error('plain no-git webui must not show manual guidance');
if(_formatUpdateTargetStatus('WebUI', {{ no_git: true, behind: 1 }}) !== null) throw new Error('plain no-git webui must stay hidden');
""".strip()
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_manual_webui_banner_hides_apply_button(self):
        src = read('static/ui.js')
        format_fn = extract_js_function(src, '_formatUpdateTargetStatus')
        instruction_fn = extract_js_function(src, '_formatManualUpdateInstruction')
        show_fn = extract_js_function(src, '_showUpdateBanner')
        script = f"""
const state = {{
  updateBanner: {{ classList: {{ added: false, add() {{ this.added = true; }}, remove() {{ this.removed = true; }} }} }},
  updateMsg: {{ textContent: '' }},
  btnApplyUpdate: {{ disabled: false, style: {{ display: '' }} }},
  btnForceUpdate: {{ disabled: false, style: {{ display: 'inline-block' }}, dataset: {{ target: 'agent' }} }},
  btnClearUpdateLock: {{ disabled: false, style: {{ display: 'inline-block' }}, dataset: {{ target: 'agent' }} }},
  updateWhatsNewLinks: {{ style: {{ display: 'none' }}, replaceChildren() {{ this.cleared = true; }} }},
}};
global.window = {{}};
global.$ = (id) => state[id] || null;
global._renderUpdateWhatsNewLinks = () => {{}};
global.t = (key, ...args) => {{
  const values = {{ settings_update_manual_docker: 'Manual update required: run {{0}}, then recreate the container.' }};
  return (values[key] || key).replace(/\{{(\d+)\}}/g, (_, i) => args[Number(i)] ?? '');
}};
{format_fn}
{instruction_fn}
{show_fn}
_showUpdateBanner({{
  webui: {{
    no_git: true,
    manual_update: true,
    behind: 1,
    release_based: true,
    current_version: 'v0.51.833',
    latest_version: 'v0.51.913',
    compare_url: 'https://github.com/nesquena/hermes-webui/compare/current-sha...latest-sha',
  }},
  agent: null,
}});
if(state.updateMsg.textContent.indexOf('WebUI') === -1) throw new Error('manual update must still render banner text');
if(state.updateMsg.textContent.indexOf('docker pull ghcr.io/nesquena/hermes-webui:latest') === -1) throw new Error('manual update must render pull guidance');
if(state.btnApplyUpdate.style.display !== 'none') throw new Error('manual webui update must hide the apply button');
if(state.btnApplyUpdate.disabled !== true) throw new Error('manual webui update must disable the apply button');
if(state.btnForceUpdate.style.display !== 'none') throw new Error('manual webui update must hide the force button');
if(state.btnForceUpdate.disabled !== true) throw new Error('manual webui update must disable the force button');
if(state.btnClearUpdateLock.style.display !== 'none') throw new Error('manual webui update must hide the clear lock button');
if(state.btnClearUpdateLock.disabled !== true) throw new Error('manual webui update must disable the clear lock button');
if(state.updateBanner.classList.added !== true) throw new Error('manual update must show the banner');

state.btnForceUpdate.disabled = false;
state.btnForceUpdate.style.display = 'inline-block';
state.btnForceUpdate.dataset.target = 'agent';
state.btnClearUpdateLock.disabled = false;
state.btnClearUpdateLock.style.display = 'inline-block';
state.btnClearUpdateLock.dataset.target = 'agent';
_showUpdateBanner({{
  webui: {{ no_git: true, manual_update: true, behind: 1, channel: 'experimental' }},
  agent: {{ behind: 1 }},
}});
if(state.btnForceUpdate.style.display !== 'inline-block' || state.btnForceUpdate.disabled) throw new Error('manual WebUI notice must preserve Agent force recovery');
if(state.btnClearUpdateLock.style.display !== 'inline-block' || state.btnClearUpdateLock.disabled) throw new Error('manual WebUI notice must preserve Agent lock recovery');
""".strip()
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_manual_webui_banner_clears_stale_agent_recovery_on_recheck(self):
        src = read('static/ui.js')
        format_fn = extract_js_function(src, '_formatUpdateTargetStatus')
        instruction_fn = extract_js_function(src, '_formatManualUpdateInstruction')
        show_fn = extract_js_function(src, '_showUpdateBanner')
        script = f"""
const state = {{
  updateBanner: {{ classList: {{ added: false, add() {{ this.added = true; }}, remove() {{ this.removed = true; }} }} }},
  updateMsg: {{ textContent: '' }},
  btnApplyUpdate: {{ disabled: false, style: {{ display: '' }} }},
  btnForceUpdate: {{ disabled: false, style: {{ display: 'inline-block' }}, dataset: {{ target: 'agent' }} }},
  btnClearUpdateLock: {{ disabled: false, style: {{ display: 'inline-block' }}, dataset: {{ target: 'agent' }} }},
  updateWhatsNewLinks: {{ style: {{ display: 'none' }}, replaceChildren() {{ this.cleared = true; }} }},
}};
global.window = {{ _updateRecoveryGeneration: 1 }};
global.$ = (id) => state[id] || null;
global._renderUpdateWhatsNewLinks = () => {{}};
global.t = (key, ...args) => {{
  const values = {{ settings_update_manual_docker: 'Manual update required: run {{0}}, then recreate the container.' }};
  return (values[key] || key).replace(/\\{{(\\d+)}}/g, (_, i) => args[Number(i)] ?? '');
}};
{format_fn}
{instruction_fn}
{show_fn}
// A cached result predating the failure must not clear buttons that the
// subsequent failed update just armed.
_showUpdateBanner({{
  cached: true,
  webui: {{ no_git: true, manual_update: true, behind: 1 }},
  agent: {{ behind: 1, recovery: {{ force: false, clear_lock: false }} }},
}});
if(state.btnForceUpdate.style.display !== 'inline-block' || state.btnForceUpdate.disabled) throw new Error('cached result must not clear fresh force recovery');
if(state.btnClearUpdateLock.style.display !== 'inline-block' || state.btnClearUpdateLock.disabled) throw new Error('cached result must not clear fresh lock recovery');
// An older fresh check must not clear buttons armed after that check started.
_showUpdateBanner({{
  webui: {{ no_git: true, manual_update: true, behind: 1 }},
  agent: {{ behind: 1, recovery: {{ force: false, clear_lock: false }} }},
}}, 0);
if(state.btnForceUpdate.style.display !== 'inline-block' || state.btnForceUpdate.disabled) throw new Error('older check must not clear fresh force recovery');
if(state.btnClearUpdateLock.style.display !== 'inline-block' || state.btnClearUpdateLock.disabled) throw new Error('older check must not clear fresh lock recovery');
// A fresh check from the current recovery generation that positively reports both recovery conditions gone clears
// the buttons that a previous in-page failure had armed.
_showUpdateBanner({{
  webui: {{ no_git: true, manual_update: true, behind: 1 }},
  agent: {{ behind: 1, recovery: {{ force: false, clear_lock: false }} }},
}}, 1);
if(state.btnForceUpdate.style.display !== 'none') throw new Error('resolved conflict must clear the stale force button');
if(state.btnForceUpdate.disabled !== true) throw new Error('resolved conflict must disable the stale force button');
if(state.btnForceUpdate.dataset.target !== '') throw new Error('resolved conflict must drop the stale force target');
if(state.btnClearUpdateLock.style.display !== 'none') throw new Error('removed lock must clear the stale lock button');
if(state.btnClearUpdateLock.disabled !== true) throw new Error('removed lock must disable the stale lock button');
if(state.btnClearUpdateLock.dataset.target !== '') throw new Error('removed lock must drop the stale lock target');
// The same failure context still present keeps both buttons armed.
state.btnForceUpdate.disabled = false;
state.btnForceUpdate.style.display = 'inline-block';
state.btnForceUpdate.dataset.target = 'agent';
state.btnClearUpdateLock.disabled = false;
state.btnClearUpdateLock.style.display = 'inline-block';
state.btnClearUpdateLock.dataset.target = 'agent';
_showUpdateBanner({{
  webui: {{ no_git: true, manual_update: true, behind: 1 }},
  agent: {{ behind: 1, recovery: {{ force: true, clear_lock: true }} }},
}});
if(state.btnForceUpdate.style.display !== 'inline-block' || state.btnForceUpdate.disabled) throw new Error('persisting conflict must keep the force recovery');
if(state.btnClearUpdateLock.style.display !== 'inline-block' || state.btnClearUpdateLock.disabled) throw new Error('persisting lock must keep the lock recovery');
// An inconclusive probe (null) must never clear a recovery button.
_showUpdateBanner({{
  webui: {{ no_git: true, manual_update: true, behind: 1 }},
  agent: {{ behind: 1, recovery: {{ force: null, clear_lock: null }} }},
}});
if(state.btnForceUpdate.style.display !== 'inline-block' || state.btnForceUpdate.disabled) throw new Error('inconclusive probe must not clear the force recovery');
if(state.btnClearUpdateLock.style.display !== 'inline-block' || state.btnClearUpdateLock.disabled) throw new Error('inconclusive probe must not clear the lock recovery');
""".strip()
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_settings_manual_webui_update_includes_pull_guidance(self):
        ui_src = read('static/ui.js')
        panels_src = read('static/panels.js')
        format_fn = extract_js_function(ui_src, '_formatUpdateTargetStatus') + '\n' + extract_js_function(ui_src, '_updateTargetArrowNamesTag')
        instruction_fn = extract_js_function(ui_src, '_formatManualUpdateInstruction')
        error_fn = extract_js_function(ui_src, '_formatUpdateCheckError')
        check_fn = extract_js_function(panels_src, 'checkUpdatesNow')
        script = f"""
const state = {{
  btnCheckUpdatesNow: {{ disabled: false }},
  checkUpdatesLabel: {{ textContent: '' }},
  checkUpdatesSpinner: {{ style: {{ display: 'none' }} }},
  checkUpdatesStatus: {{ textContent: '', style: {{ color: '' }} }},
}};
let apiData = {{
  webui: {{
    no_git: true,
    manual_update: true,
    behind: 1,
    release_based: true,
    current_version: 'v0.51.833',
    latest_version: 'v0.51.913',
  }},
  agent: null,
}};
function $(id) {{ return state[id] || null; }}
global.window = {{}};
function t(key, ...args) {{
  const values = {{
    settings_checking: 'Checking',
    settings_check_now: 'Check now',
    settings_updates_available_targets: '{{0}} available',
    settings_update_no_git: 'Cannot check for updates',
    settings_update_manual_docker: 'Manual update required: run {{0}}, then recreate the container.',
    settings_up_to_date: 'Up to date',
    settings_update_check_failed: 'Check failed',
  }};
  return (values[key] || key).replace(/\{{(\d+)\}}/g, (_, i) => args[Number(i)] ?? '');
}}
async function api() {{ return apiData; }}
function _showUpdateBanner() {{}}
{format_fn}
{instruction_fn}
{error_fn}
{check_fn}
(async () => {{
  await checkUpdatesNow();
  if(state.checkUpdatesStatus.textContent.indexOf('docker pull ghcr.io/nesquena/hermes-webui:latest') === -1) throw new Error('settings manual update must render pull guidance: '+state.checkUpdatesStatus.textContent);
  if(state.checkUpdatesStatus.style.color !== 'var(--accent)') throw new Error('manual update should stay in available state');
  apiData = {{ webui: {{ no_git: true, behind: 1 }}, agent: null }};
  state.checkUpdatesStatus.textContent = '';
  await checkUpdatesNow();
  if(state.checkUpdatesStatus.textContent.indexOf('docker pull') !== -1) throw new Error('plain no-git must not show manual guidance');
  if(state.checkUpdatesStatus.textContent !== 'Cannot check for updates') throw new Error('plain no-git should keep cannot-check status: '+state.checkUpdatesStatus.textContent);
}})().catch(err => {{ console.error(err.message); process.exit(1); }});
""".strip()
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)


# ── static/index.html ─────────────────────────────────────────────────────────

class TestIndexHtmlBanner:
    """#813 — update banner HTML must include error element and force button."""

    def test_update_error_element_exists(self):
        src = read('static/index.html')
        assert 'id="updateError"' in src, (
            "index.html must have #updateError element for persistent error display"
        )

    def test_force_update_button_exists(self):
        src = read('static/index.html')
        assert 'id="btnForceUpdate"' in src, (
            "index.html must have #btnForceUpdate button (hidden by default)"
        )

    def test_force_update_button_hidden_by_default(self):
        src = read('static/index.html')
        m = re.search(r'id="btnForceUpdate"[^>]*>', src)
        assert m, "#btnForceUpdate not found"
        tag = m.group(0)
        assert 'display:none' in tag, (
            "#btnForceUpdate must be hidden by default (display:none)"
        )


class TestClearLockButton:
    """PR #5688 follow-up: clear-lock button must exist in index.html and be
    hidden by default. Without this, the v2 frontend recovery path is dead --
    $('btnClearUpdateLock') returns null at runtime so the lock-only error
    branch in _showUpdateError() never reveals a clickable affordance (P1).
    """

    def test_clear_lock_button_exists(self):
        src = read('static/index.html')
        assert 'id="btnClearUpdateLock"' in src, (
            "index.html must have #btnClearUpdateLock button (hidden by "
            "default) -- PR #5688 v2 frontend path"
        )

    def test_clear_lock_button_hidden_by_default(self):
        src = read('static/index.html')
        m = re.search(r'id="btnClearUpdateLock"[^>]*>', src)
        assert m, "#btnClearUpdateLock not found"
        tag = m.group(0)
        assert 'display:none' in tag, (
            "#btnClearUpdateLock must be hidden by default (display:none)"
        )

    def test_clear_lock_button_calls_applyClearUpdateLock_handler(self):
        src = read('static/index.html')
        m = re.search(r'id="btnClearUpdateLock"[^>]*>', src)
        assert m, "#btnClearUpdateLock not found"
        tag = m.group(0)
        assert 'applyClearUpdateLock(this)' in tag, (
            "#btnClearUpdateLock onclick must invoke applyClearUpdateLock"
        )


# ── Regression: sequential webui+agent update — restart coordination ──────────

class TestSequentialUpdateRestartCoordination:
    """Regression guard for the two-target race: when both webui and agent
    have updates, the client POSTs them sequentially (webui → agent). The
    first update's success schedules a restart timer; without coordination
    that timer fires while the second update's git-pull is still running,
    killing it mid-stream and leaving the second repo partial.

    Fix: `_schedule_restart` must acquire `_apply_lock` before calling
    `os.execv`, so a pending second update always completes first.
    """

    def test_schedule_restart_waits_for_apply_lock(self, monkeypatch):
        """The restart thread must wait for any in-flight update before
        calling execv. Exercised by holding _apply_lock from another thread
        and verifying execv is delayed until the lock is released."""
        import api.updates as upd
        import threading as _th
        import time as _t

        execv_called = _th.Event()
        execv_time = []

        def fake_execv(exe, args):
            execv_time.append(_t.monotonic())
            execv_called.set()

        monkeypatch.setattr(sys, 'platform', 'linux')
        monkeypatch.setattr(upd, '_wait_until_restart_safe', lambda *a, **k: {'restart_blocked': False})
        monkeypatch.setattr(os, 'execv', fake_execv)

        # Hold _apply_lock from another thread (simulating an in-flight
        # second update) for 0.4 s.
        release_time = []
        lock_held = _th.Event()

        def holder():
            with upd._apply_lock:
                lock_held.set()
                _t.sleep(0.4)
                release_time.append(_t.monotonic())

        holder_thread = _th.Thread(target=holder, daemon=True)
        holder_thread.start()
        lock_held.wait(timeout=2)

        # Schedule a restart with a short delay. The lock is held;
        # the restart thread should block on it.
        upd._schedule_restart(delay=0.05)
        _t.sleep(0.15)
        assert not execv_called.is_set(), (
            "execv called while _apply_lock was still held by another "
            "thread — restart must wait for in-flight updates to finish"
        )

        # Let the holder release.
        holder_thread.join(timeout=2)
        assert release_time, "holder didn't release the lock"

        # execv should fire shortly after the lock release.
        assert execv_called.wait(timeout=2), (
            "execv never fired after _apply_lock was released"
        )
        assert execv_time[0] >= release_time[0], (
            f"execv fired before lock was released "
            f"(execv={execv_time[0]}, release={release_time[0]})"
        )

    def test_schedule_restart_still_fires_when_no_update_in_flight(self, monkeypatch):
        """Sanity: with nothing holding the lock, restart still fires promptly."""
        import api.updates as upd
        import time as _t

        execv_called = []
        def fake_execv(exe, args):
            execv_called.append(True)
        monkeypatch.setattr(sys, 'platform', 'linux')
        monkeypatch.setattr(upd, '_wait_until_restart_safe', lambda *a, **k: {'restart_blocked': False})
        monkeypatch.setattr(os, 'execv', fake_execv)

        upd._schedule_restart(delay=0.05)
        _t.sleep(0.25)
        assert execv_called, (
            "restart must still fire when _apply_lock is free"
        )



class TestUpdateCompareSource:
    def test_simulated_update_check_payload_includes_both_safe_compare_urls(self):
        src = read('api/routes.py')
        assert '"repo_url": "https://github.com/nesquena/hermes-webui"' in src
        assert '"compare_url": "https://github.com/nesquena/hermes-webui/compare/abc1234...def5678"' in src
        assert '"repo_url": "https://github.com/NousResearch/hermes-agent"' in src
        assert '"compare_url": "https://github.com/NousResearch/hermes-agent/compare/aaa0001...bbb0002"' in src

    def test_update_banner_html_uses_multi_target_links_container(self):
        src = read('static/index.html')
        assert 'id="updateWhatsNewLinks"' in src
        assert 'id="updateWhatsNew"' not in src

    def test_update_banner_frontend_uses_data_driven_compare_helpers(self):
        src = read('static/ui.js')
        assert 'function _isSafeUpdateCompareUrl(url)' in src
        assert 'function _updateCompareUrl(info)' in src
        assert 'function _updateWhatsNewTargets(data)' in src
        assert 'function _renderUpdateWhatsNewLinks(data)' in src
        assert "$('updateWhatsNewLinks')" in src
        assert "compare_url" in src
        assert "repo_url+'/compare/'+currentSha+'...'+latestSha" in src
        assert "_isSafeUpdateCompareUrl(compareUrl)?compareUrl:null" in src
        assert "_renderUpdateWhatsNewLinks(data);" in src
        assert "data.webui.repo_url" not in src
        assert "$('updateWhatsNew')" not in src

    def test_update_banner_clears_stale_links_when_no_updates_remain(self):
        src = read('static/ui.js')
        start = src.find('function _showUpdateBanner(data,recoveryGenerationAtCheck=null)')
        assert start != -1, "_showUpdateBanner not found"
        fn = src[start:src.find('function dismissUpdate()', start)]
        empty_idx = fn.find('if(!parts.length)')
        assert empty_idx != -1, "_showUpdateBanner must handle empty update payloads"
        empty_block = fn[empty_idx:fn.find('return;', empty_idx) + len('return;')]
        assert '_renderUpdateWhatsNewLinks(data);' in empty_block
        assert "classList.remove('visible')" in empty_block

    def test_manual_up_to_date_check_clears_update_banner(self):
        src = read('static/panels.js')
        up_to_date_idx = src.find("settings_up_to_date")
        assert up_to_date_idx != -1, "manual update up-to-date branch not found"
        block = src[up_to_date_idx:up_to_date_idx + 300]
        assert "_showUpdateBanner(data,_recoveryGenerationAtCheck)" in block


class TestWhatsNewSummaryToggle:
    def test_settings_default_and_persistence_allow_whats_new_summary_toggle(self):
        src = read('api/config.py')
        assert '"whats_new_summary_enabled": False' in src
        bool_keys_start = src.find('_SETTINGS_BOOL_KEYS')
        assert bool_keys_start != -1
        bool_keys = src[bool_keys_start:src.find('}', bool_keys_start)]
        assert '"whats_new_summary_enabled"' in bool_keys

    def test_settings_panel_places_summary_toggle_next_to_update_check(self):
        src = read('static/index.html')
        check_idx = src.find('id="settingsCheckUpdates"')
        summary_idx = src.find('id="settingsWhatsNewSummary"')
        assert check_idx != -1, "settingsCheckUpdates checkbox missing"
        assert summary_idx != -1, "settingsWhatsNewSummary checkbox missing"
        assert check_idx < summary_idx, "summary toggle should sit after the update-check toggle"
        nearby = src[summary_idx:summary_idx + 900]
        assert 'settings_label_whats_new_summary' in nearby
        assert 'settings_desc_whats_new_summary' in nearby

    def test_settings_js_loads_saves_and_boots_summary_toggle(self):
        panels = read('static/panels.js')
        boot = read('static/boot.js')
        assert "$('settingsWhatsNewSummary')" in panels
        assert 'payload.whats_new_summary_enabled' in panels
        assert 'settings.whats_new_summary_enabled' in panels
        assert 'body.whats_new_summary_enabled' in panels
        assert 'window._whatsNewSummaryEnabled' in boot
        assert 'whats_new_summary_enabled' in boot

    def test_update_banner_summary_flow_keeps_diff_links_after_summary(self):
        src = read('static/ui.js')
        assert 'function _renderUpdateSummaryPanel' in src
        assert 'async function showWhatsNewSummary' in src
        assert "api('/api/updates/summary'" in src
        assert 'updateSummaryDiffLinks' in src
        assert 'Regular diff comparison' in src
        assert 'updateSummarySections' in src
        assert 'Generate WebUI update summary' in src
        assert 'Generate Agent update summary' in src
        assert 'View generated WebUI update summary' in src
        assert 'View generated Agent update summary' in src
        assert 'Re-generate WebUI update summary' in src
        assert 'Re-generate Agent update summary' in src
        assert 'window._whatsNewGeneratedSummaries' in src
        assert 'sessionStorage' in src
        assert 'hermes-whats-new-generated-summaries' in src
        assert 'function _loadStoredUpdateSummaries' in src
        assert 'function _persistGeneratedSummaries' in src
        assert 'function _pruneGeneratedSummaries' in src
        assert 'function _updateSummarySignature' in src
        assert 'function _updateSummaryButtonLabel' in src
        assert 'showWhatsNewSummary(target.key)' in src
        assert 'target?{[target]:data[target]}:data' in src
        assert 'target:target||null' in src
        assert '_renderUpdateWhatsNewLinks(data,{mode' in src
        assert 'window._whatsNewSummaryEnabled' in src

    def test_update_banner_summary_cache_has_byte_cap_constant_within_bounds(self):
        src = read('static/ui.js')
        assert "const WHATS_NEW_SUMMARY_STORAGE_KEY='hermes-whats-new-generated-summaries';" in src
        cap_match = re.search(r"const WHATS_NEW_SUMMARY_STORAGE_MAX_BYTES\s*=\s*([^;\n]+)", src)
        assert cap_match, "cap constant should be declared in static/ui.js"
        key_index = src.find("const WHATS_NEW_SUMMARY_STORAGE_KEY='hermes-whats-new-generated-summaries';")
        cap_index = src.find("const WHATS_NEW_SUMMARY_STORAGE_MAX_BYTES", key_index)
        assert cap_index != -1 and cap_index > key_index and cap_index - key_index < 200
        cap_value = _parse_byte_expr(cap_match.group(1))
        assert cap_value is not None
        assert 200 * 1024 <= cap_value <= 256 * 1024

    def test_summary_storage_byte_length_fallback_counts_utf8_bytes(self):
        runtime = _extract_summary_cache_js()
        script = f"""
{runtime}
global.TextEncoder = undefined;
if(_summaryStorageByteLength('abc') !== 3) throw new Error('ASCII byte count should match length');
if(_summaryStorageByteLength('é') !== 2) throw new Error('Latin-1 should count as two UTF-8 bytes');
if(_summaryStorageByteLength('漢') !== 3) throw new Error('BMP CJK should count as three UTF-8 bytes');
if(_summaryStorageByteLength('😀') !== 4) throw new Error('astral symbols should count as four UTF-8 bytes');
""".strip()
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_summary_cache_recency_sort_does_not_mutate_input_entries(self):
        runtime = _extract_summary_cache_js()
        script = f"""
{runtime}
const entries = [
  ['zeta', {{ updatedAt: 1 }}],
  ['webui', {{}}],
  ['agent', {{}}],
];
const sorted = _summaryCacheEntriesSortedByRecency(entries);
if(entries[0][0] !== 'zeta' || entries[1][0] !== 'webui' || entries[2][0] !== 'agent') throw new Error('sort helper must not mutate caller entries');
if(sorted[0][0] !== 'zeta') throw new Error('updated entries should sort before legacy fallback entries');
if(sorted[1][0] !== 'webui' || sorted[2][0] !== 'agent') throw new Error('legacy fallback order should prefer webui then agent');
""".strip()
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_persist_generated_summaries_bounds_aggregate_cache_size(self):
        runtime = _extract_summary_cache_js()
        script = f"""
const store = {{}};
{runtime}
global.window = {{}};
global.sessionStorage = {{
  getItem: (key) => {{
    return Object.prototype.hasOwnProperty.call(store,key)?store[key]:null;
  }},
  setItem: (key, value) => {{
    store[key] = value;
  }},
  removeItem: (key) => {{
    delete store[key];
  }},
}};
const summarySize = Math.floor(WHATS_NEW_SUMMARY_STORAGE_MAX_BYTES * 0.5);
window._whatsNewGeneratedSummaries = {{
  webui: {{
    signature: 'abc|def|1|https://example.test/webui',
    payload: {{ summary: 'w'.repeat(summarySize) }},
    updatedAt: 200,
  }},
  agent: {{
    signature: 'abc|def|1|https://example.test/agent',
    payload: {{ summary: 'a'.repeat(summarySize) }},
    updatedAt: 100,
  }},
}};
_persistGeneratedSummaries();
const stored = sessionStorage.getItem(WHATS_NEW_SUMMARY_STORAGE_KEY);
if(!stored) throw new Error('expected persisted summary cache');
if(_summaryStorageByteLength(stored) > WHATS_NEW_SUMMARY_STORAGE_MAX_BYTES) throw new Error('summary cache exceeds max bytes');
const parsed = JSON.parse(stored);
if(!parsed.webui) throw new Error('expected most recent summary to persist');
if(Object.keys(parsed).length !== 1) throw new Error('expected cap-pruned aggregate cache to retain one entry');
""".strip()
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_persist_generated_summaries_skips_single_oversized_summary(self):
        runtime = _extract_summary_cache_js()
        script = f"""
const store = {{}};
{runtime}
global.window = {{}};
global.sessionStorage = {{
  getItem: (key) => {{
    return Object.prototype.hasOwnProperty.call(store,key)?store[key]:null;
  }},
  setItem: (key, value) => {{
    store[key] = value;
  }},
  removeItem: (key) => {{
    delete store[key];
  }},
}};
window._whatsNewGeneratedSummaries = {{
  webui: {{
    signature: 'abc|def|1|https://example.test/webui',
    payload: {{ summary: 'z'.repeat(WHATS_NEW_SUMMARY_STORAGE_MAX_BYTES + 1000) }},
    updatedAt: 200,
  }},
}};
_persistGeneratedSummaries();
const stored = sessionStorage.getItem(WHATS_NEW_SUMMARY_STORAGE_KEY);
if(stored === null) throw new Error('expected persist to run');
const parsed = JSON.parse(stored);
if(parsed && Object.keys(parsed).length) throw new Error('expected oversized entry to be skipped');
if(window._whatsNewGeneratedSummaries && Object.keys(window._whatsNewGeneratedSummaries).length) throw new Error('expected oversized entry removed from memory');
""".strip()
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_persist_generated_summaries_keeps_small_webui_and_agent_summaries(self):
        runtime = _extract_summary_cache_js()
        script = f"""
const store = {{}};
{runtime}
global.window = {{}};
global.sessionStorage = {{
  getItem: (key) => {{
    return Object.prototype.hasOwnProperty.call(store,key)?store[key]:null;
  }},
  setItem: (key, value) => {{
    store[key] = value;
  }},
  removeItem: (key) => {{
    delete store[key];
  }},
}};
window._whatsNewGeneratedSummaries = {{
  webui: {{
    signature: 'abc|def|1|https://example.test/webui',
    payload: {{ summary: 'webui summary' }},
    updatedAt: 300,
  }},
  agent: {{
    signature: 'abc|def|1|https://example.test/agent',
    payload: {{ summary: 'agent summary' }},
    updatedAt: 200,
  }},
}};
_persistGeneratedSummaries();
const loaded = _loadStoredUpdateSummaries();
if(!loaded.webui || !loaded.agent) throw new Error('expected both small summaries');
""".strip()
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_persist_generated_summaries_tolerates_setitem_failure(self):
        runtime = _extract_summary_cache_js()
        script = f"""
const store = {{}};
{runtime}
global.window = {{}};
global.sessionStorage = {{
  getItem: (key) => {{
    return Object.prototype.hasOwnProperty.call(store,key)?store[key]:null;
  }},
  setItem: () => {{
    throw new Error('quota exceeded');
  }},
  removeItem: (key) => {{
    delete store[key];
  }},
}};
window._whatsNewGeneratedSummaries = {{
  webui: {{
    signature: 'abc|def|1|https://example.test/webui',
    payload: {{ summary: 'ok' }},
    updatedAt: 100,
  }},
}};
_persistGeneratedSummaries();
if(!window._whatsNewGeneratedSummaries || !window._whatsNewGeneratedSummaries.webui) throw new Error('expected in-memory cache to remain after storage failure');
""".strip()
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

    def test_summary_endpoint_and_prompt_are_human_readable_not_technical(self):
        routes = read('api/routes.py')
        updates = read('api/updates.py')
        assert '"/api/updates/summary"' in routes
        assert 'summarize_update_payload' in routes
        assert 'def summarize_update_payload' in updates
        assert 'human-readable' in updates
        assert 'avoid technical jargon' in updates
        assert 'regular diff comparison' in updates
        assert 'Return only prefixed bullets' in updates
        assert 'def _format_update_summary_sections' in updates

    def test_update_summary_formats_llm_text_into_stable_sections(self):
        from api.updates import summarize_update_payload

        payload = {
            'webui': {'behind': 2, 'current_sha': 'abc', 'latest_sha': 'def', 'compare_url': 'https://example.test/webui'},
            'agent': {'behind': 1, 'current_sha': 'aaa', 'latest_sha': 'bbb', 'compare_url': 'https://example.test/agent'},
        }
        result = summarize_update_payload(
            payload,
            llm_callback=lambda _system, _prompt: 'The settings panel is easier to understand. Update prompts are clearer.',
            use_cache=False,
        )
        assert result['summary_sections'][0]['title'] == "What you'll notice"
        assert result['summary_sections'][1]['title'] == 'Worth knowing'
        assert result['summary_sections'][0]['items']
        assert result['summary_sections'][1]['items']
        assert 'regular diff comparison' not in ' '.join(result['summary_sections'][1]['items']).lower()
        assert 'What you\'ll notice' in result['summary']
        assert 'Worth knowing' in result['summary']
        assert '- The settings panel is easier to understand.' in result['summary']

    def test_update_summary_deduplicates_notice_items_from_worth_knowing(self):
        from api.updates import summarize_update_payload

        payload = {
            'webui': {'behind': 2, 'current_sha': 'abc', 'latest_sha': 'def', 'compare_url': 'https://example.test/webui'},
        }
        result = summarize_update_payload(
            payload,
            llm_callback=lambda _system, _prompt: 'The settings panel is easier to understand. Update prompts are clearer.',
            use_cache=False,
        )
        notice_items = result['summary_sections'][0]['items']
        worth_section = next((section for section in result['summary_sections'] if section['title'] == 'Worth knowing'), None)

        assert notice_items == [
            'The settings panel is easier to understand.',
            'Update prompts are clearer.',
        ]
        assert worth_section is None
        assert 'Worth knowing' not in result['summary']
        assert 'This summary covers WebUI' not in result['summary']

    def test_update_summary_deduplicates_repeated_agent_summary_bullets(self):
        from api.updates import summarize_update_payload

        duplicate_menu_item = (
            'The `hermes tools` menus should open noticeably faster, especially when checking available tools or auth state.'
        )
        duplicate_quality_item = (
            'These updates are small quality-of-life improvements focused on smoother messaging and less waiting in the CLI.'
        )
        result = summarize_update_payload(
            {
                'agent': {
                    'behind': 2,
                    'current_sha': 'abc',
                    'latest_sha': 'def',
                    'compare_url': 'https://example.test/agent',
                },
            },
            llm_callback=lambda _system, _prompt: '\n'.join(
                [
                    'Slack thread commands now also work with `!cmd`, giving you an easier fallback when slash commands are awkward or unavailable.',
                    duplicate_menu_item,
                    duplicate_quality_item,
                    duplicate_menu_item,
                    duplicate_quality_item,
                ]
            ),
            use_cache=False,
        )
        sections = {section['title']: section['items'] for section in result['summary_sections']}

        assert duplicate_menu_item in sections["What you'll notice"]
        assert duplicate_quality_item in sections["What you'll notice"]
        assert 'Worth knowing' not in sections
        assert result['summary'].count(duplicate_menu_item) == 1
        assert result['summary'].count(duplicate_quality_item) == 1

    def test_update_summary_keeps_all_categorized_notice_and_worth_bullets(self):
        from api.updates import summarize_update_payload

        result = summarize_update_payload(
            {'webui': {'behind': 8, 'current_sha': 'abc', 'latest_sha': 'def', 'compare_url': 'https://example.test/webui'}},
            llm_callback=lambda _system, _prompt: '\n'.join(
                [
                    'Notice: The settings panel loads faster.',
                    'Notice: Update prompts are easier to read.',
                    'Notice: Chat status is clearer during reconnects.',
                    'Notice: Tool results stay grouped by source.',
                    'Notice: Mobile controls remain visible.',
                    'Worth knowing: Some labels were renamed to match the new flow.',
                    'Worth knowing: The full diff is still available from the update banner.',
                ]
            ),
            use_cache=False,
        )
        sections = {section['title']: section['items'] for section in result['summary_sections']}

        assert sections["What you'll notice"] == [
            'The settings panel loads faster.',
            'Update prompts are easier to read.',
            'Chat status is clearer during reconnects.',
            'Tool results stay grouped by source.',
            'Mobile controls remain visible.',
        ]
        assert sections['Worth knowing'] == [
            'Some labels were renamed to match the new flow.',
            'The full diff is still available from the update banner.',
        ]

    def test_update_summary_keeps_unknown_prefixed_bullets_as_notice(self):
        from api.updates import summarize_update_payload

        result = summarize_update_payload(
            {'webui': {'behind': 3, 'current_sha': 'abc', 'latest_sha': 'def', 'compare_url': 'https://example.test/webui'}},
            llm_callback=lambda _system, _prompt: '\n'.join(
                [
                    'Notice: The settings panel loads faster.',
                    'Caveat: Restart once after applying the update.',
                    'Action required: Reopen the update banner if the summary was already cached.',
                    'Worth knowing: The full diff is still available from the update banner.',
                ]
            ),
            use_cache=False,
        )
        sections = {section['title']: section['items'] for section in result['summary_sections']}

        assert sections["What you'll notice"] == [
            'The settings panel loads faster.',
            'Caveat: Restart once after applying the update.',
            'Action required: Reopen the update banner if the summary was already cached.',
        ]
        assert sections['Worth knowing'] == [
            'The full diff is still available from the update banner.',
        ]

    def test_update_summary_panel_is_scrollable_for_long_summaries(self):
        style = read('static/style.css')

        assert '#updateSummaryScroll{max-height:min(34vh,260px);overflow:auto;overscroll-behavior:contain;scrollbar-gutter:stable;scrollbar-width:thin;scrollbar-color:var(--accent) transparent;}' in style
        assert '#updateSummaryPanel.update-summary-expanded #updateSummaryScroll{max-height:min(75vh,560px);}' in style

    def test_update_summary_many_updates_caps_commit_input_and_discloses_scope(self, monkeypatch):
        import api.updates as upd

        subjects = [f'Commit subject {idx}' for idx in range(1, 25)]
        monkeypatch.setattr(
            upd,
            '_commit_subjects_for_update_with_limit',
            lambda _info, *, limit=24: (subjects[:limit], True),
        )
        prompts = []

        def fake_llm(_system, prompt):
            prompts.append(prompt)
            return '\n'.join([
                'Notice: Several user-facing fixes are ready.',
                'Notice: Settings and update messaging should be easier to understand.',
                'Notice: The update flow should feel safer and clearer.',
                'Notice: Mobile update controls should stay reachable.',
                'Worth knowing: Some lower-level cleanup supports the visible update changes.',
            ])

        result = upd.summarize_update_payload(
            {
                'webui': {
                    'behind': 57,
                    'current_sha': 'abc',
                    'latest_sha': 'def',
                    'compare_url': 'https://example.test/webui',
                }
            },
            target='webui',
            llm_callback=fake_llm,
            use_cache=False,
        )

        assert len(subjects) == 24
        assert prompts
        assert 'Showing latest 24 of 57 commit subjects; summarize trends, not every commit.' in prompts[0]
        assert 'Commit subject 24' in prompts[0]
        assert 'Commit subject 25' not in prompts[0]
        sections = {section['title']: section['items'] for section in result['summary_sections']}
        assert sections["What you'll notice"] == [
            'Several user-facing fixes are ready.',
            'Settings and update messaging should be easier to understand.',
            'The update flow should feel safer and clearer.',
            'Mobile update controls should stay reachable.',
        ]
        assert sections['Worth knowing'] == [
            'Some lower-level cleanup supports the visible update changes.',
            'WebUI has 57 updates; this summary uses the latest 24 commit subjects, with the full comparison still available in the diff link.',
        ]
        assert result['targets'][0]['commits_truncated'] is True

    def test_update_summary_cache_reuses_same_update_summary(self):
        import api.updates as upd

        upd._summary_cache.clear()
        calls = []
        payload = {
            'webui': {'behind': 2, 'current_sha': 'abc', 'latest_sha': 'def', 'compare_url': 'https://example.test/webui'},
        }

        def fake_llm(_system, _prompt):
            calls.append(True)
            return f'- Stable cached summary #{len(calls)}'

        first = upd.summarize_update_payload(payload, llm_callback=fake_llm)
        second = upd.summarize_update_payload(payload, llm_callback=fake_llm)
        changed = upd.summarize_update_payload(
            {'webui': {'behind': 3, 'current_sha': 'abc', 'latest_sha': 'xyz', 'compare_url': 'https://example.test/webui2'}},
            llm_callback=fake_llm,
        )
        assert len(calls) == 2
        assert second['summary'] == first['summary']
        assert second['cached'] is True
        assert changed['summary'] != first['summary']

    def test_update_summary_cache_is_bounded_lru(self):
        import api.updates as upd

        upd._summary_cache.clear()
        calls = []

        def payload(n):
            return {
                'webui': {
                    'behind': n + 1,
                    'current_sha': f'old-{n}',
                    'latest_sha': f'new-{n}',
                    'compare_url': f'https://example.test/webui/{n}',
                },
            }

        def fake_llm(_system, prompt):
            calls.append(prompt)
            return f'- Generated summary #{len(calls)}'

        try:
            for i in range(upd._SUMMARY_CACHE_MAX):
                upd.summarize_update_payload(payload(i), llm_callback=fake_llm)

            assert len(upd._summary_cache) == upd._SUMMARY_CACHE_MAX
            assert len(calls) == upd._SUMMARY_CACHE_MAX

            first_again = upd.summarize_update_payload(payload(0), llm_callback=fake_llm)
            assert first_again['cached'] is True
            assert len(calls) == upd._SUMMARY_CACHE_MAX

            upd.summarize_update_payload(payload(upd._SUMMARY_CACHE_MAX), llm_callback=fake_llm)
            assert len(upd._summary_cache) == upd._SUMMARY_CACHE_MAX

            still_cached = upd.summarize_update_payload(payload(0), llm_callback=fake_llm)
            assert still_cached['cached'] is True
            assert len(calls) == upd._SUMMARY_CACHE_MAX + 1

            evicted = upd.summarize_update_payload(payload(1), llm_callback=fake_llm)
            assert evicted['cached'] is False
            assert len(calls) == upd._SUMMARY_CACHE_MAX + 2
        finally:
            upd._summary_cache.clear()

    def test_update_summary_can_be_generated_per_target_and_cached_separately(self):
        import api.updates as upd

        upd._summary_cache.clear()
        calls = []
        payload = {
            'webui': {'behind': 2, 'current_sha': 'web-a', 'latest_sha': 'web-b', 'compare_url': 'https://example.test/webui'},
            'agent': {'behind': 1, 'current_sha': 'agent-a', 'latest_sha': 'agent-b', 'compare_url': 'https://example.test/agent'},
        }

        def fake_llm(_system, prompt):
            calls.append(prompt)
            if 'Agent:' in prompt:
                return '- Agent startup is clearer.'
            return '- WebUI settings are easier to use.'

        webui = upd.summarize_update_payload(payload, target='webui', llm_callback=fake_llm)
        agent = upd.summarize_update_payload(payload, target='agent', llm_callback=fake_llm)
        webui_again = upd.summarize_update_payload(payload, target='webui', llm_callback=fake_llm)

        assert len(calls) == 2
        assert webui['target'] == 'webui'
        assert agent['target'] == 'agent'
        assert [t['name'] for t in webui['targets']] == ['webui']
        assert [t['name'] for t in agent['targets']] == ['agent']
        assert 'WebUI settings are easier to use.' in webui['summary']
        assert 'Agent startup is clearer.' in agent['summary']
        assert webui_again['cached'] is True
        assert webui_again['summary'] == webui['summary']


# ── Regression: force button reset on retry ──────────────────────────────────

class TestForceButtonResetOnRetry:
    """#813 UX: if a prior update attempt showed the force button (conflict),
    the next call to applyUpdates() must reset it — otherwise a subsequent
    non-conflict error (e.g. network) leaves the stale force button visible
    pointing at the wrong target."""

    def test_apply_updates_resets_force_button_at_start(self):
        src = read('static/ui.js')
        m = re.search(r'async function applyUpdates\b.*?\n\}', src, re.DOTALL)
        assert m, "applyUpdates() not found"
        fn = m.group(0)
        # The reset must appear BEFORE the main update loop, so it runs on
        # every retry — not only on first invocation.
        setup, _, rest = fn.partition('const targets=')
        assert 'btnForceUpdate' in setup, (
            "applyUpdates must reset btnForceUpdate visibility before "
            "starting the update loop (stale conflict state otherwise "
            "persists across retries)"
        )
        assert "display='none'" in setup or "display = 'none'" in setup, (
            "applyUpdates setup must hide btnForceUpdate via display:none"
        )


def test_force_update_confirm_discloses_untracked_file_deletion():
    """#4310: destructive force-update copy must include untracked files."""
    src = read('static/ui.js')
    m = re.search(r'async function forceUpdate\b.*?\n\}', src, re.DOTALL)
    assert m, "forceUpdate() not found"
    fn = m.group(0)
    assert 'delete untracked files' in fn, (
        "forceUpdate confirmation must disclose that git clean -fd deletes "
        "untracked files before the hard reset"
    )


# ── #785: Manual 'Check for Updates' button ───────────────────────────────────

class TestCheckForUpdatesButton:
    """#785: Ensure the 'Check for Updates' button is wired up correctly."""

    def test_checkUpdatesNow_defined_in_panels(self):
        """checkUpdatesNow() function must exist in panels.js."""
        src = read('static/panels.js')
        assert 'function checkUpdatesNow' in src or 'async function checkUpdatesNow' in src, (
            "checkUpdatesNow() not found in panels.js"
        )

    def test_btnCheckUpdatesNow_in_html(self):
        """Button element with id='btnCheckUpdatesNow' must exist in index.html."""
        src = read('static/index.html')
        assert 'id="btnCheckUpdatesNow"' in src, (
            "btnCheckUpdatesNow element not found in index.html"
        )

    def test_checkUpdatesBlock_css_exists(self):
        """CSS rules for #checkUpdatesBlock and .btn-tiny must exist in style.css."""
        src = read('static/style.css')
        assert '#checkUpdatesBlock' in src, (
            "#checkUpdatesBlock CSS selector not found in style.css"
        )
        assert '.btn-tiny' in src, (
            ".btn-tiny CSS selector not found in style.css"
        )

    def test_check_now_i18n_key_exists(self):
        """settings_check_now i18n key must exist in all locale blocks."""
        src = read('static/i18n.js')
        count = src.count('settings_check_now')
        assert count >= 5, (
            f"settings_check_now found in only {count} locale blocks (expected ≥5: en, ru, es, zh, zh-Hant)"
        )
