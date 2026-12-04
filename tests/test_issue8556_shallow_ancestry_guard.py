"""Issue #8556 follow-up: a shallow graph must not authorize a rewind.

Review 2026-12-03T23:35:25Z: a depth-limited checkout can contain both the
installed commit and the stable release while still hiding the edge that joins
them. ``git merge-base --is-ancestor`` then answers "no" for both directions,
so ``_head_contains_ref()`` and ``_can_fast_forward_to()`` both report false and
the branch looks genuinely diverged:

``A (v0.52.5) -> B (exp-v0.52.6)``

A depth-1 tag clone at ``B`` followed by a depth-1 fetch of ``A`` holds both
commits but cannot traverse the hidden edge. The apply side therefore selects
``v0.52.5`` and the rewind guard, which consults the same incomplete ancestry,
permits the destructive reset: the production force update rewinds ``B`` to
``A`` and schedules a restart even though ``A`` is an ancestor of ``B``. That
violates the existing rule that switching to a slower channel keeps the
installed version until that channel catches up.

Contract pinned here:

* a negative ancestry answer from an incomplete (shallow) graph is not proof of
  divergence and must not authorize the destructive reset;
* the shallow checkout is left untouched (same HEAD, no restart scheduled) and
  the force update reports failure instead of pretending to succeed;
* the same graph with complete history keeps its existing ``refused_rewind``
  outcome (control that passes before and after the repair);
* a shallow checkout that really is *behind* the release still applies, so the
  guard cannot degenerate into "refuse every shallow checkout".

Repositories are throwaway file remotes. Production fetch, ancestry checks and
the reset are exercised for real; only restart scheduling is captured.
"""

import subprocess

import pytest

import api.updates as updates

pytestmark = pytest.mark.usefixtures("isolated_host_git_config")

STABLE = 'v0.52.5'
EXPERIMENTAL = 'exp-v0.52.6'


def _git(repo, *args):
    subprocess.run(
        ['git', *args], cwd=str(repo), check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _commit(repo, message):
    tracked = repo / 'APP'
    tracked.write_text(f'{message}\n', encoding='utf-8')
    _git(repo, 'add', 'APP')
    _git(repo, 'commit', '-q', '-m', message)


def _rev(repo, ref):
    out = subprocess.run(
        ['git', 'rev-parse', f'{ref}^{{commit}}'], cwd=str(repo), check=True,
        capture_output=True, text=True,
    )
    return out.stdout.strip()


def _is_shallow(repo):
    out = subprocess.run(
        ['git', 'rev-parse', '--is-shallow-repository'], cwd=str(repo), check=True,
        capture_output=True, text=True,
    )
    return out.stdout.strip() == 'true'


def _source_with_stable_then_experimental(tmp_path):
    """Build ``A (v0.52.5) -> B (exp-v0.52.6)`` and return the source repo."""
    source = tmp_path / 'source'
    source.mkdir()
    _git(source, 'init', '-q', '-b', 'master')
    _git(source, 'config', 'user.email', 't@t.co')
    _git(source, 'config', 'user.name', 'Test')
    _commit(source, 'release v0.52.5')
    _git(source, 'tag', STABLE)
    _commit(source, 'experimental-only release')
    _git(source, 'tag', EXPERIMENTAL)
    return source


def _source_with_two_stable_releases(tmp_path):
    """Build ``v0.52.2 -> ... -> v0.52.5`` and return the source repo."""
    source = tmp_path / 'source'
    source.mkdir()
    _git(source, 'init', '-q', '-b', 'master')
    _git(source, 'config', 'user.email', 't@t.co')
    _git(source, 'config', 'user.name', 'Test')
    for message, tag in (
        ('release v0.52.2', 'v0.52.2'),
        ('release v0.52.3', None),
        ('release v0.52.4', None),
        ('release v0.52.5', STABLE),
    ):
        _commit(source, message)
        if tag:
            _git(source, 'tag', tag)
    return source


def _install_force_update_doubles(monkeypatch, repo, restarts):
    """Capture restart scheduling only; fetch, ancestry and reset stay real."""
    monkeypatch.setattr(updates, 'REPO_ROOT', repo)
    monkeypatch.setattr(updates, '_schedule_restart', lambda *a, **k: restarts.append(1))


def _shallow_clone_at(repo, source, ref, name):
    clone = repo / name
    subprocess.run(
        ['git', 'clone', '-q', '--no-local', '--depth', '1', '--branch', ref,
         str(source), str(clone)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    _git(clone, 'config', 'user.email', 't@t.co')
    _git(clone, 'config', 'user.name', 'Test')
    return clone


def test_shallow_checkout_ahead_of_the_stable_tag_is_not_rewound(tmp_path, monkeypatch):
    """The review schedule: hidden ancestry must not authorize the reset."""
    source = _source_with_stable_then_experimental(tmp_path)
    stable_sha = _rev(source, STABLE)

    clone = _shallow_clone_at(tmp_path, source, EXPERIMENTAL, 'clone')
    # Bring only the release commit: both commits are present, the edge is not.
    _git(clone, 'fetch', '-q', '--depth', '1', 'origin', 'tag', STABLE)
    assert _is_shallow(clone), 'this arm must stay a shallow checkout'
    head_before = _rev(clone, 'HEAD')
    assert head_before != stable_sha

    restarts = []
    _install_force_update_doubles(monkeypatch, clone, restarts)

    result = updates._apply_force_update_inner('webui', 'stable')

    assert _rev(clone, 'HEAD') == head_before, (
        'a negative ancestry answer from an incomplete graph must not rewind '
        f'the checkout: {result!r}'
    )
    assert restarts == [], (
        f'a refused force update must not schedule a restart: {restarts!r}'
    )
    assert result.get('ok') is False, (
        f'the force update must report the refusal, not success: {result!r}'
    )
    assert result.get('message'), f'the refusal must explain itself: {result!r}'


def test_complete_history_ahead_of_the_stable_tag_is_not_rewound(tmp_path, monkeypatch):
    """Control: the same graph with full history keeps ``refused_rewind``."""
    source = _source_with_stable_then_experimental(tmp_path)

    clone = tmp_path / 'clone'
    subprocess.run(
        ['git', 'clone', '-q', '--no-local', '--branch', 'master',
         str(source), str(clone)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    _git(clone, 'config', 'user.email', 't@t.co')
    _git(clone, 'config', 'user.name', 'Test')
    assert not _is_shallow(clone), 'this control must have complete history'
    head_before = _rev(clone, 'HEAD')

    restarts = []
    _install_force_update_doubles(monkeypatch, clone, restarts)

    result = updates._apply_force_update_inner('webui', 'stable')

    assert _rev(clone, 'HEAD') == head_before, f'must not rewind: {result!r}'
    assert restarts == [], f'must not restart: {result!r}'


def test_shallow_checkout_behind_the_stable_tag_still_applies(tmp_path, monkeypatch):
    """Control: a shallow checkout that really is behind must still update.

    Without this arm, "refuse an indeterminate graph" and "refuse every shallow
    checkout" produce the same green on the rewind case above.
    """
    source = _source_with_two_stable_releases(tmp_path)
    stable_sha = _rev(source, STABLE)

    clone = _shallow_clone_at(tmp_path, source, 'v0.52.2', 'clone')
    _git(clone, 'fetch', '-q', '--depth', '1', 'origin', 'tag', STABLE)
    assert _is_shallow(clone), 'this arm must stay a shallow checkout'
    assert _rev(clone, 'HEAD') != stable_sha

    restarts = []
    _install_force_update_doubles(monkeypatch, clone, restarts)

    result = updates._apply_force_update_inner('webui', 'stable')

    assert result.get('ok') is True, (
        f'a shallow checkout behind the release must still update: {result!r}'
    )
    assert _rev(clone, 'HEAD') == stable_sha, (
        f'the checkout must land on the stable tag: {result!r}'
    )
    assert len(restarts) == 1, f'the restart is scheduled exactly once: {restarts!r}'
