"""Expired-answer contract for PR #9056 (maintainer review 2026-12-26T01:19:24Z).

Review on ``df9f32ee1``: after a completed stable check, a later experimental
check (past ``CACHE_TTL``) makes the real publisher prune the expired stable
answer. With both workers finished and the queue empty, the real stable GET
still answers ``pending: true`` with ``stale_key: true`` and null targets, and
the extracted production ``checkUpdatesNow()`` then records 241 cache-only GET
attempts against that payload with zero POSTs, "Checking..." and the same
saved continuation.

Contract pinned here:

1. ``cached_update_status()`` distinguishes an unavailable/expired answer with
   no running or queued work for the requested key from genuine pending work.
   Genuine pending (key running or queued) keeps ``pending: true`` and the
   requested key's null targets.
2. The same manual click starts the existing forced check when its continuation
   answers unavailable, and an empty unavailable answer is never rendered as
   "Up to date." Controls keep valid cached-result retrieval cache-only,
   terminal failures as failures, and the disabled-auto contract untouched.
"""

from __future__ import annotations

import threading
import time

from api import updates
from tests.test_issue9056_manual_force_completion import _run_node
from tests.test_issue9056_continuation_key_expiry import _consumer_script

STABLE_URL = "/api/updates/check?channel=stable&include_agent=1"
STABLE_COMPLETE = {
    "webui": {"behind": 7, "release_based": True},
    "agent": {"behind": 0, "ignored": False},
}
UNAVAILABLE = {
    "pending": False,
    "cached": True,
    "unavailable": True,
    "stale_key": True,
    "channel": "stable",
    "include_agent": True,
    "webui": None,
    "agent": None,
    "checked_at": 123,
}
PENDING_STABLE = {"pending": True, "channel": "stable", "include_agent": True}


def _reset_cache(monkeypatch, **overrides):
    """Start from an empty cache and an idle queue, isolating every module map."""
    cache = {
        'webui': None,
        'agent': None,
        'checked_at': 0,
        'include_agent': True,
        'channel': 'stable',
    }
    cache.update(overrides)
    monkeypatch.setattr(updates, '_update_cache', dict(cache))
    monkeypatch.setattr(updates, '_update_cache_by_key', {})
    monkeypatch.setattr(updates, '_manual_update_checks', {})
    monkeypatch.setattr(updates, '_update_check_failures', {})
    monkeypatch.setattr(updates, '_check_in_progress', False)
    monkeypatch.setattr(updates, '_running_key', None)
    monkeypatch.setattr(updates, '_refresh_queue', [])
    monkeypatch.setattr(updates, '_refresh_event', None)
    monkeypatch.setattr(updates, '_refresh_thread', None)
    return cache


def _drain_background():
    """Join chained refresh threads until the queue is completely drained."""
    deadline = time.time() + 10
    while time.time() < deadline:
        thread = getattr(updates, '_refresh_thread', None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.1, deadline - time.time()))
        elif not getattr(updates, '_check_in_progress', False):
            break
        else:
            time.sleep(0.01)


def _publish_pruned_stable_state(monkeypatch):
    """Reproduce the review scenario: stable answered, expired, pruned by experimental."""
    _reset_cache(monkeypatch)
    old = time.time() - updates.CACHE_TTL - 100
    stable_entry = {
        'webui': {'name': 'webui', 'behind': 1, 'channel': 'stable'},
        'agent': {'name': 'agent', 'behind': 0, 'channel': 'stable'},
        'checked_at': old,
        'include_agent': True,
        'channel': 'stable',
    }
    updates._update_cache_by_key[('stable', True)] = dict(stable_entry)
    updates._update_cache.update(dict(stable_entry))
    # Real publisher: prunes the expired stable answer and publishes experimental.
    updates._publish_update_cache(
        {'name': 'webui', 'behind': 3, 'channel': 'experimental'},
        {'name': 'agent', 'behind': 0, 'channel': 'stable'},
        True,
        'experimental',
    )
    assert ('stable', True) not in updates._update_cache_by_key, (
        'fixture: the real publisher did not prune the expired stable answer'
    )
    assert updates._check_in_progress is False and not updates._refresh_queue


# ── Defect 1: expired/pruned answer with no work is not pending ────────────────


def test_expired_pruned_answer_is_unavailable_not_pending(monkeypatch):
    _publish_pruned_stable_state(monkeypatch)

    answer = updates.cached_update_status(channel='stable', include_agent=True)

    assert answer.get('pending') is not True, (
        f'an expired answer with no work in flight still claims pending: {answer}'
    )
    assert answer.get('unavailable') is True, (
        f'the unavailable/expired answer is not distinguished: {answer}'
    )
    assert answer.get('disabled') is not True, answer
    assert answer.get('webui') is None and answer.get('agent') is None, answer
    assert answer.get('channel') == 'stable' and answer.get('include_agent') is True, answer
    # The cache-only read must not start work either.
    assert updates._check_in_progress is False and not updates._refresh_queue


# ── Control 1: genuine running work for the key stays pending ─────────────────


def test_in_flight_key_still_answers_pending(monkeypatch):
    _reset_cache(monkeypatch)
    ready = threading.Event()
    barrier = threading.Barrier(2)

    def slow_check(path, name, channel=updates.DEFAULT_UPDATE_CHANNEL):
        ready.set()
        barrier.wait(timeout=5)
        return {'name': name, 'behind': 1, 'channel': channel, 'stub': True}

    monkeypatch.setattr(updates, '_check_repo', slow_check)

    worker = threading.Thread(
        target=lambda: updates.check_for_updates(
            force=True, channel='stable', include_agent=True, wait=0.1,
        )
    )
    worker.start()
    try:
        assert ready.wait(timeout=5), 'stable worker never started'

        answer = updates.cached_update_status(channel='stable', include_agent=True)
        assert answer.get('pending') is True, (
            f'a running refresh for the requested key no longer reads as pending: {answer}'
        )
        assert answer.get('unavailable') is not True, answer
    finally:
        barrier.wait(timeout=5)
        worker.join(timeout=10)
        _drain_background()


# ── Control 1b: another key's refresh does not make this key look pending ─────


def test_other_key_refresh_does_not_make_this_key_pending(monkeypatch):
    _reset_cache(monkeypatch)
    old = time.time() - updates.CACHE_TTL - 100
    updates._update_cache.update({
        'webui': {'name': 'webui', 'behind': 3, 'channel': 'experimental'},
        'agent': {'name': 'agent', 'behind': 0, 'channel': 'stable'},
        'checked_at': old,
        'include_agent': True,
        'channel': 'experimental',
    })
    ready = threading.Event()
    barrier = threading.Barrier(2)

    def slow_check(path, name, channel=updates.DEFAULT_UPDATE_CHANNEL):
        ready.set()
        barrier.wait(timeout=5)
        return {'name': name, 'behind': 3, 'channel': channel, 'stub': True}

    monkeypatch.setattr(updates, '_check_repo', slow_check)

    worker = threading.Thread(
        target=lambda: updates.check_for_updates(
            force=True, channel='experimental', include_agent=True, wait=0.1,
        )
    )
    worker.start()
    try:
        assert ready.wait(timeout=5), 'experimental worker never started'

        # Nothing is running or queued for the stable key.
        answer = updates.cached_update_status(channel='stable', include_agent=True)
        assert answer.get('pending') is not True, (
            f'another key in flight was reported as pending work for stable: {answer}'
        )
        assert answer.get('unavailable') is True, answer
    finally:
        barrier.wait(timeout=5)
        worker.join(timeout=10)
        _drain_background()


# ── Control 2: a valid cached answer stays complete ───────────────────────────


def test_valid_cached_answer_stays_complete(monkeypatch):
    _reset_cache(
        monkeypatch,
        channel='stable',
        include_agent=True,
        checked_at=time.time(),
        webui={'name': 'webui', 'behind': 4, 'channel': 'stable'},
        agent={'name': 'agent', 'behind': 0, 'channel': 'stable'},
    )

    answer = updates.cached_update_status(channel='stable', include_agent=True)

    assert answer.get('pending') is not True, answer
    assert answer.get('unavailable') is not True, answer
    assert answer.get('webui', {}).get('behind') == 4, answer
    assert answer.get('agent', {}).get('behind') == 0, answer


# ── Control 3: terminal failures stay failures ────────────────────────────────


def test_terminal_failure_is_not_reported_as_unavailable(monkeypatch):
    _publish_pruned_stable_state(monkeypatch)
    monkeypatch.setattr(
        updates,
        '_update_check_failures',
        {
            ('stable', True): {
                'error': 'update check failed: boom',
                'failed_at': time.time(),
                'channel': 'stable',
                'include_agent': True,
            }
        },
    )

    answer = updates.cached_update_status(channel='stable', include_agent=True)

    assert answer.get('failed') is True, answer
    assert answer.get('unavailable') is not True, answer
    assert 'boom' in str(answer.get('error') or ''), answer


# ── Defect 2: an unavailable continuation must start the forced check ─────────


def test_unavailable_continuation_starts_the_forced_check():
    result = _run_node(
        _consumer_script(
            post_payload=STABLE_COMPLETE,
            get_payloads=[UNAVAILABLE],
            continuation=STABLE_URL,
            override=None,
            selector="stable",
            ignore_agent=False,
        )
    )

    assert result["postCount"] == 1, (
        f"an unavailable continuation swallowed the manual click: {result['requests']}"
    )
    assert result["requests"][0] == {"url": STABLE_URL, "method": "GET"}, (
        f"the click must try the continuation before falling through: {result['requests']}"
    )
    assert result["requests"][-1]["method"] == "POST", (
        f"no forced POST followed the unavailable continuation: {result['requests']}"
    )
    assert result["postBodies"][0].get("force") is True, result["postBodies"]
    assert "WebUI: 7 updates" in result["statusText"], (
        f"the manual result was not rendered: {result['statusText']!r}"
    )
    assert "Up to date" not in result["statusText"], (
        f"the unavailable answer was rendered as up to date: {result['statusText']!r}"
    )
    assert result["bannerCalls"] == 1, "the completed answer must fire the banner"
    assert result["continuation"] is None


# ── Defect 3: an unavailable answer is never rendered as "Up to date." ────────


def test_unavailable_answer_after_pending_is_never_up_to_date():
    result = _run_node(
        _consumer_script(
            post_payload=PENDING_STABLE,
            get_payloads=[UNAVAILABLE],
            continuation=None,
            override=None,
            selector="stable",
            ignore_agent=False,
        )
    )

    assert result["postCount"] == 1, f"the manual click did not start its check: {result['requests']}"
    assert "Up to date" not in result["statusText"], (
        f"an empty unavailable answer was rendered as up to date: {result['statusText']!r}"
    )
    assert result["statusText"], "the panel must report the unavailable answer, not stay silent"
    assert result["bannerCalls"] == 0, "no banner may fire from an unavailable payload"
    assert result["continuation"] is None
