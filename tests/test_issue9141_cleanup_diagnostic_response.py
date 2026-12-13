"""Issue #9141: cleanup diagnostics must survive update-response composition.

The gate's same-input observation found the Windows job cleanup awareness
retained by the frozen master's update responses (because its old
classification echoed the teardown error) and absent from the repaired
integration: a completed command was correctly reported as a success, but its
sanitized ``windows job cleanup:`` note never reached the response the panel
renders.

These tests drive the real response consumer, ``api.updates.apply_update``,
with only the process/network runner and the restart sink doubled. The
retention tests are written against both the frozen wording and the repaired
one, so they pass on frozen master and fail on the integration that dropped the
note; the classification assertions fail on frozen master because the old
success/failure repair is not what they pin.
"""

import os
import subprocess
from pathlib import Path

import pytest

import api.updates as updates

NOTE = 'windows job cleanup: CloseHandle failed (WinError 6)'
FATAL_FF = 'fatal: Not possible to fast-forward, aborting.'
# Frozen master reports the teardown as ``git failed to start: job close
# unconfirmed ...``; the repaired path reports the warning and the sanitized
# note. Any of these proves the response still names the cleanup problem.
CLEANUP_WORDING = (
    'job close unconfirmed',
    'job cleanup could not be confirmed',
    'windows job cleanup:',
)


def _reports_cleanup(response: dict) -> bool:
    message = str((response or {}).get('message') or '').lower()
    return any(wording in message for wording in CLEANUP_WORDING)


def _timeout_with_note(argv):
    """The timeout re-raise shape: note on the cause, deadline on the error."""
    cause = subprocess.TimeoutExpired(argv, 60, output='partial output', stderr='')
    cause.add_note(NOTE)
    try:
        raise cause
    except subprocess.TimeoutExpired:
        raise subprocess.TimeoutExpired(
            argv, 60, output='partial output', stderr='',
        ) from cause


def _unconfirmed_close(*, returncode=0, stderr=FATAL_FF, note=NOTE):
    """The success-path teardown error as ``run_network_command_windows`` raises it."""
    error = OSError('job close unconfirmed after a successful command')
    if returncode is not None:
        error.returncode = returncode
    error.stdout = ''
    error.stderr = stderr
    if note:
        error.add_note(note)
    return error


def _git_init(path: Path) -> None:
    env = {
        **os.environ,
        'GIT_AUTHOR_NAME': 'test', 'GIT_AUTHOR_EMAIL': 'test@example.invalid',
        'GIT_COMMITTER_NAME': 'test', 'GIT_COMMITTER_EMAIL': 'test@example.invalid',
    }
    subprocess.run(['git', 'init', '-q', str(path)], check=True, env=env)
    (path / 'tracked.txt').write_text('x')
    subprocess.run(['git', '-C', str(path), 'add', 'tracked.txt'], check=True, env=env)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'init'], check=True, env=env)


@pytest.fixture
def stubbed_git_preflight(monkeypatch):
    monkeypatch.setattr(updates, '_resolve_git_executable', lambda: 'git')
    monkeypatch.setattr(updates, 'repository_git_proxy_blocks', lambda *a, **k: False)
    monkeypatch.setattr(updates, 'clean_git_env', lambda: {})
    monkeypatch.setattr(updates, 'trusted_git_credential_config', lambda *a, **k: ())
    monkeypatch.setattr(updates, 'noninteractive_git_env', lambda *a, **k: {})
    monkeypatch.setattr(updates, 'noninteractive_git_argv', lambda args, **k: ['git', *args])


def _run_apply_with_network(monkeypatch, tmp_path, *, raise_on, exc_factory):
    """Call the real ``apply_update`` with one network command replaced."""
    _git_init(tmp_path)
    restarts = []

    def runner(argv, *, cwd, env, timeout):
        command = next((a for a in argv if a in {'fetch', 'pull', 'push', 'ls-remote'}), None)
        if command == raise_on:
            raise exc_factory(argv)
        if command == 'pull':
            return subprocess.CompletedProcess(argv, 0, 'Already up to date.', '')
        return subprocess.CompletedProcess(argv, 0, '', '')

    monkeypatch.setattr(updates, '_run_network_git', runner)
    monkeypatch.setattr(updates, 'REPO_ROOT', tmp_path)
    monkeypatch.setattr(updates, '_select_apply_compare_ref', lambda *a, **k: 'origin/master')
    monkeypatch.setattr(updates, '_schedule_restart', lambda *a, **k: restarts.append(1))
    monkeypatch.setattr(
        updates, '_restart_blocker_snapshot',
        lambda *a, **k: {
            'restart_blocked': False, 'active_streams': 0, 'active_runs': 0,
            'blocking_stream_ids': [], 'blocking_run_ids': [],
        },
    )
    result = updates.apply_update('webui')
    assert updates._apply_lock.acquire(blocking=False)
    updates._apply_lock.release()
    return result, restarts


# --- retention: pass on frozen master, fail on the integration that dropped it


def test_completed_fetch_cleanup_diagnostic_survives_the_response(
    tmp_path, monkeypatch, stubbed_git_preflight,
):
    """A completed fetch whose job close is unconfirmed must report that."""
    result, _ = _run_apply_with_network(
        monkeypatch, tmp_path,
        raise_on='fetch', exc_factory=lambda argv: _unconfirmed_close(returncode=0),
    )

    assert _reports_cleanup(result), result


def test_failed_pull_cleanup_diagnostic_survives_the_response(
    tmp_path, monkeypatch, stubbed_git_preflight,
):
    """A real pull failure must keep the cleanup note through the diagnosis."""
    result, _ = _run_apply_with_network(
        monkeypatch, tmp_path,
        raise_on='pull', exc_factory=lambda argv: _unconfirmed_close(returncode=128),
    )

    assert _reports_cleanup(result), result


def test_timeout_cleanup_diagnostic_survives_the_response(
    tmp_path, monkeypatch, stubbed_git_preflight,
):
    """The deadline stays first, and the note on the timeout's cause survives."""
    result, _ = _run_apply_with_network(
        monkeypatch, tmp_path,
        raise_on='fetch', exc_factory=_timeout_with_note,
    )

    assert result['ok'] is False, result
    assert 'cancelled after 60s' in result['message']
    assert NOTE in result['message']
    assert result['message'].index('cancelled after 60s') < result['message'].index(NOTE)


# --- the repaired classification must carry the same diagnostic


def test_completed_command_stays_a_success_with_the_sanitized_note(
    tmp_path, monkeypatch, stubbed_git_preflight,
):
    result, restarts = _run_apply_with_network(
        monkeypatch, tmp_path,
        raise_on='fetch', exc_factory=lambda argv: _unconfirmed_close(returncode=0),
    )

    assert result['ok'] is True, result
    assert 'updated successfully' in result['message']
    assert 'windows job cleanup: CloseHandle failed (WinError 6)' in result['message']
    assert 'git failed to start' not in result['message']
    assert restarts, 'a completed update still schedules the restart'


def test_failed_command_stays_a_failure_with_the_sanitized_note(
    tmp_path, monkeypatch, stubbed_git_preflight,
):
    result, restarts = _run_apply_with_network(
        monkeypatch, tmp_path,
        raise_on='pull', exc_factory=lambda argv: _unconfirmed_close(returncode=128),
    )

    assert result['ok'] is False, result
    assert 'fast-forward update is not possible' in result['message'].lower()
    assert 'windows job cleanup: CloseHandle failed (WinError 6)' in result['message']
    assert restarts == [], 'a failed update must not schedule the restart'


def test_cleanup_note_is_scrubbed_before_it_reaches_the_response(
    tmp_path, monkeypatch, stubbed_git_preflight,
):
    leaked = 'ghp_' + 'A' * 36
    result, _ = _run_apply_with_network(
        monkeypatch, tmp_path,
        raise_on='fetch',
        exc_factory=lambda argv: _unconfirmed_close(
            returncode=0, note=f'windows job cleanup: helper echoed {leaked}',
        ),
    )

    assert 'windows job cleanup:' in result['message']
    assert leaked not in result['message']
    assert 'credential.' not in result['message']


def test_response_without_cleanup_diagnostics_is_unchanged(
    tmp_path, monkeypatch, stubbed_git_preflight,
):
    result, _ = _run_apply_with_network(
        monkeypatch, tmp_path,
        raise_on='never',
        exc_factory=lambda argv: subprocess.CompletedProcess(argv, 0, '', ''),
    )

    assert result['ok'] is True
    assert result['message'] == 'webui updated successfully'
