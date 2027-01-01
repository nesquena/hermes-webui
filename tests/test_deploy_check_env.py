"""Tests for the reverse-proxy deployment's pre-start guard.

``deploy/check-env.sh`` runs as the systemd unit's ``ExecStartPre`` and refuses
to boot when ``.env`` contradicts the backend address the unit needs
(``127.0.0.1:8788``). ``.env`` wins over the unit because ``start.sh`` sources
it after inheriting ``Environment=`` values and ``bootstrap.py`` loads it again,
so a stale port there surfaces only as a silent 502. An EMPTY assignment is
rejected too: it still reaches the app and binds every interface.

Each case runs the real script against a temporary ``.env``; nothing on the
host is read or written.
"""

import subprocess
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "deploy" / "check-env.sh"


def run_check(env_file: Path | None):
    env = {
        "PATH": "/usr/bin:/bin",
        "HERMES_WEBUI_ENV_FILE": str(env_file) if env_file is not None else "/nonexistent/.env",
    }
    return subprocess.run(
        [str(SCRIPT)], env=env, text=True, capture_output=True, timeout=15.0
    )


def write_env(tmp_path: Path, body: str) -> Path:
    path = tmp_path / ".env"
    path.write_text(body)
    return path


def test_absent_env_file_passes(tmp_path):
    result = run_check(tmp_path / "missing.env")
    assert result.returncode == 0, result.stderr


def test_env_without_the_guarded_keys_passes(tmp_path):
    path = write_env(tmp_path, "HERMES_WEBUI_PASSWORD=hunter2\nOTHER=1\n")
    result = run_check(path)
    assert result.returncode == 0, result.stderr


def test_matching_values_pass(tmp_path):
    path = write_env(
        tmp_path,
        "HERMES_WEBUI_PORT=8788\nHERMES_WEBUI_HOST=127.0.0.1\n",
    )
    result = run_check(path)
    assert result.returncode == 0, result.stderr


def test_conflicting_port_is_refused(tmp_path):
    path = write_env(tmp_path, "HERMES_WEBUI_PORT=8787\n")
    result = run_check(path)
    assert result.returncode == 1
    assert "HERMES_WEBUI_PORT=8787" in result.stderr
    assert "8788" in result.stderr


def test_conflicting_host_is_refused(tmp_path):
    path = write_env(tmp_path, "HERMES_WEBUI_HOST=0.0.0.0\n")
    result = run_check(path)
    assert result.returncode == 1
    assert "HERMES_WEBUI_HOST=0.0.0.0" in result.stderr


@pytest.mark.parametrize("key", ["HERMES_WEBUI_HOST", "HERMES_WEBUI_PORT"])
def test_empty_assignment_is_refused(tmp_path, key):
    # `KEY=` is present but empty: it still reaches the app (os.getenv's default
    # applies only when the variable is UNSET) and an empty host binds 0.0.0.0.
    path = write_env(tmp_path, f"{key}=\n")
    result = run_check(path)
    assert result.returncode == 1
    assert f"{key}=" in result.stderr
    assert "empty" in result.stderr.lower()


def test_last_assignment_wins(tmp_path):
    # A sourced .env applies every line, so the LAST assignment is the value
    # the app would run with — a later correct line clears an earlier wrong one.
    path = write_env(
        tmp_path,
        "HERMES_WEBUI_PORT=8787\nHERMES_WEBUI_PORT=8788\n",
    )
    result = run_check(path)
    assert result.returncode == 0, result.stderr


def test_last_assignment_can_reintroduce_the_conflict(tmp_path):
    path = write_env(
        tmp_path,
        "HERMES_WEBUI_PORT=8788\nHERMES_WEBUI_PORT=8787\n",
    )
    result = run_check(path)
    assert result.returncode == 1
    assert "HERMES_WEBUI_PORT=8787" in result.stderr


def test_export_prefix_and_quotes_are_parsed(tmp_path):
    # `export KEY="value"` is accepted by both readers: bootstrap strips the
    # prefix and the quotes, and the guard must read the same value.
    # NOTE: no trailing inline comment here — bootstrap._load_repo_dotenv()
    # does not strip them, so `KEY=8788 # note` reaches int() with the comment
    # attached and fails at startup. The guard's own comment stripping only
    # affects its comparison, not what the app will parse.
    path = write_env(
        tmp_path,
        'export HERMES_WEBUI_HOST="127.0.0.1"\n'
        "export HERMES_WEBUI_PORT='8788'\n",
    )
    result = run_check(path)
    assert result.returncode == 0, result.stderr


def test_quoted_conflicting_value_is_still_refused(tmp_path):
    path = write_env(tmp_path, 'HERMES_WEBUI_HOST="0.0.0.0" # expose\n')
    result = run_check(path)
    assert result.returncode == 1
    assert "HERMES_WEBUI_HOST=0.0.0.0" in result.stderr
