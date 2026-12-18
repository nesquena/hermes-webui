"""Profile-scoped model shortcuts: journal-derived usage and atomic pins.

Only model identities, counts and timestamps leave this module. Legacy journals
lack source metadata; only native writable WebUI sessions qualify for fallback.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

PERIOD_DAYS = 30
LIMIT = MAX_PINS = 6
MAX_PROVIDER_LEN = 100
MAX_MODEL_LEN = 300
_scan_cache = {}
_scan_lock = threading.RLock()
# Journal I/O is incremental, so unrelated profiles should not wait behind a
# full scan. Fixed stripes avoid an unbounded lock registry while keeping the
# common one-profile-per-request path independent.
_scan_key_locks = tuple(threading.RLock() for _ in range(32))
_pin_lock = threading.RLock()
logger = logging.getLogger(__name__)
_SAFE_ID = re.compile(r'^[A-Za-z0-9_.-]+$')


class PreferencesError(ValueError):
    """Invalid request or damaged preferences; never overwrite damaged data."""


def _request_profile():
    from api.profiles import get_active_profile_name
    return get_active_profile_name() or 'default'


def _canonical_profile_owner(profile):
    """Canonical owner identity for stored preferences.

    api.profiles treats a renamed root profile as the SAME owner as the legacy
    'default' alias (#1612: ``_is_root_profile`` / ``_profiles_match``).  Keying
    the pin store on the raw request string instead would silently switch stores
    the moment the root profile is renamed — the old file stays on disk, the new
    code just reads a different path, and every existing pin looks lost.  Resolve
    the alias through the canonical contract so both names share one store.
    """
    name = profile.strip() if isinstance(profile, str) and profile.strip() else 'default'
    from api.profiles import _is_root_profile
    return 'default' if _is_root_profile(name) else name


def _state_dir():
    from api.config import STATE_DIR
    return Path(STATE_DIR)


def _pins_file(state_dir):
    profile = _request_profile()
    if not isinstance(profile, str) or not _SAFE_ID.fullmatch(profile) or profile in ('.', '..'):
        raise PreferencesError('Invalid profile')
    owner = _canonical_profile_owner(profile)
    root = Path(state_dir)
    if owner != 'default':
        root = root / 'model_preferences' / owner
    return root / 'model_preferences.json'


def _is_valid_model_identity(model, provider):
    return (isinstance(model, str) and isinstance(provider, str)
            and 0 < len(model.strip()) <= MAX_MODEL_LEN
            and 0 < len(provider.strip()) <= MAX_PROVIDER_LEN
            and not any(ord(c) < 32 for c in model + provider))


def _normalize_model(model, provider):
    model = model.strip()
    for prefix in (f'@{provider}:', f'{provider}/'):
        if model.startswith(prefix):
            return model[len(prefix):]
    return model


def _identity(model, provider):
    if not _is_valid_model_identity(model, provider):
        raise PreferencesError('model and provider must be non-empty strings')
    provider = provider.strip()
    model = _normalize_model(model, provider)
    if not _is_valid_model_identity(model, provider):
        raise PreferencesError('Invalid model identity')
    return model, provider


def _stored_identity(model, provider):
    """Validate an identity read back from disk WITHOUT normalising it again.

    ``set_pin`` already wrote the canonical identity; re-running
    ``_normalize_model`` on read strips a ``<provider>/`` model namespace a
    second time (``openrouter/auto`` became ``auto``), so the returned pin no
    longer matches the stored one and repeating the identical POST appends a
    second identity — 400, then a 503 GET on the duplicated store.
    """
    if not _is_valid_model_identity(model, provider):
        raise PreferencesError(
            'Saved model preferences are damaged; existing file was preserved'
        )
    return model.strip(), provider.strip()


def _read_pins_path(path):
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return []
    try:
        data = json.loads(raw)
        items = data['pins']
        if not isinstance(items, list) or len(items) > MAX_PINS:
            raise ValueError()
        pins, seen = [], set()
        for p in items:
            model, provider = _stored_identity(p['model'], p['provider'])
            if (model, provider) in seen:
                raise ValueError()
            seen.add((model, provider))
            pins.append({'model': model, 'provider': provider})
        return pins
    except (ValueError, TypeError, KeyError):
        raise PreferencesError('Saved model preferences are damaged; existing file was preserved') from None


def read_pins(state_dir):
    return _read_pins_path(_pins_file(state_dir))


@contextmanager
def _locked_path(path, prepare=None):
    with _pin_lock:
        # The liveness check and the directory creation share the store lock
        # with ``delete_profile_store()`` (which rmtrees the store under this
        # same lock): a check outside it could pass and then recreate the
        # directory of a profile deleted in between, and a mkdir outside it
        # would resurrect the store before any check could see it.
        if prepare is not None:
            prepare()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, 'a') as lock:
            try:
                import fcntl
            except ImportError:  # Windows: process-level RLock still serializes.
                fcntl = None
            if fcntl:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _write_pins_path(path, pins):
    fd, name = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump({'pins': pins}, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        if hasattr(os, 'O_DIRECTORY'):
            dfd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _require_live_profile_store():
    """Refuse a pin write whose named profile home no longer exists (#8622).

    A browser tab left open on a deleted profile still sends that profile's
    cookie: the request profile is a valid NAME, but the profile is gone.
    Writing would recreate ``STATE_DIR/model_preferences/<owner>/`` — the very
    store ``delete_profile_store()`` removed — and a same-name recreate would
    then inherit the resurrected pins, filling the allowance with models that
    may no longer exist.  Runs UNDER the store lock and BEFORE the directory is
    created (see ``_locked_path``), so a delete that commits first can never be
    undone by a late write.

    Liveness is resolved through the repo's own profile resolver
    (``api.profiles._resolve_named_profile_home``), the same resolver the
    deletion path uses, so both agree on which homes exist.  An unresolvable
    name fails closed.  The root alias maps to the shared 'default' store, whose
    home (the Hermes root) always exists, so only named profiles are gated;
    the default profile and every ordinary named profile keep working.
    """
    owner = _canonical_profile_owner(_request_profile())
    if owner == 'default':
        return
    from api.profiles import _resolve_named_profile_home
    try:
        home = _resolve_named_profile_home(owner)
    except ValueError:
        raise PreferencesError('Unknown profile') from None
    if not home.is_dir():
        raise PreferencesError('Profile no longer exists')


def set_pin(state_dir, model, provider, pinned):
    model, provider = _identity(model, provider)
    if not isinstance(pinned, bool):
        raise PreferencesError('pinned must be a boolean')
    path = _pins_file(state_dir)
    with _locked_path(path, prepare=_require_live_profile_store):
        pins = _read_pins_path(path)
        entry = {'model': model, 'provider': provider}
        if pinned and entry not in pins:
            if len(pins) >= MAX_PINS:
                raise PreferencesError('At most 6 models can be pinned; unpin one first')
            pins.append(entry)
        elif not pinned and entry in pins:
            pins.remove(entry)
        _write_pins_path(path, pins)
        return pins


def delete_profile_store(profile):
    """Drop a deleted named profile's pin store (#8622).

    Pins live under ``STATE_DIR/model_preferences/<owner>`` — OUTSIDE the
    profile home — so removing the profile directory leaves them behind, and
    recreating a profile with the same name resurrects the deleted profile's
    pins, filling the allowance with models that may no longer exist.  The
    store layout and the owner alias contract stay in this module; callers
    (the profile-deletion path) only name the profile.

    Returns True when a store directory was removed, False when there was
    nothing to remove or the name is not a deletable named profile (the root
    alias shares the 'default' store and can never be deleted). A failing
    removal raises so the caller can report a partial success: the profile
    was deleted, but the separate store could not be removed.
    """
    name = profile.strip() if isinstance(profile, str) and profile.strip() else ''
    if not name or not _SAFE_ID.fullmatch(name) or name in ('.', '..'):
        return False
    from api.profiles import _is_root_profile
    if _is_root_profile(name):
        return False
    owner = _canonical_profile_owner(name)
    if owner == 'default' or owner != name:
        return False
    root = _state_dir() / 'model_preferences'
    store = root / owner
    with _pin_lock:
        # Never traverse links when deleting a profile-owned store, including
        # a link at the shared parent. Refusal must not be reported as success.
        if root.is_symlink() or store.is_symlink() or store.resolve().parent != root.resolve():
            raise PreferencesError('Refusing to remove a linked profile pin store')
        if not store.exists():
            return False
        shutil.rmtree(store)
    return True


def _native_writable_sessions(session_dir, profile):
    from api.profiles import _profiles_match
    try:
        entries = json.loads((session_dir / '_index.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        return set()
    if not isinstance(entries, list):
        raise PreferencesError('Invalid session index')
    result = set()
    for e in entries:
        if not isinstance(e, dict):
            continue
        sid = e.get('session_id')
        if not isinstance(sid, str) or not _SAFE_ID.fullmatch(sid) or sid in ('.', '..'):
            continue
        # Alias match, not a raw string compare: a renamed root profile owns the
        # same sessions the legacy 'default' tag names (api/profiles contract).
        if not _profiles_match(e.get('profile'), profile):
            continue
        # A parent link is lineage provenance, not automation provenance:
        # /api/session/branch (and the compression-recovery continuation) create
        # an ordinary writable WebUI session that carries parent_session_id with
        # session_source="fork". Automation children that also carry a parent
        # link stay excluded via read_only / is_cli_session / the source check
        # below (subagent children are recovered view-only, CLI imports are CLI).
        if e.get('read_only') or e.get('is_cli_session'):
            continue
        sources = [e.get(k) for k in ('source_tag', 'raw_source', 'session_source')]
        if any(s and s not in ('webui', 'fork') for s in sources):
            continue
        if (session_dir / f'{sid}.json').is_file():
            result.add(sid)
    return result


def _dedupe_key(sid, event):
    key = event.get('stream_id') or event.get('turn_id')
    return (sid, key) if isinstance(key, str) and key else None


# Runtime-injected messages: notifier headers and cron notices. Matched only as a
# leading header so ordinary prose that merely mentions them still counts as real
# usage. The variation selector is stripped before matching because the cron
# notice emoji may appear as U+26A0 alone or U+26A0 U+FE0F.
_NOTIFIER_HEADERS = (
    '[ASYNC DELEGATION BATCH COMPLETE — ',
    '[ASYNC DELEGATION TASK FAILED — ',
    '[ASYNC DELEGATION COMPLETE — ',
    '[IMPORTANT: Background process ',
    '[Background process ',
    '⚠ Cron ',
    'Cronjob Response: ',
)


def _automation_turn(event):
    """True when the turn was injected by the runtime rather than typed by a user.

    ``source`` is deliberately ignored: injected notifiers reach the journal
    through the ordinary WebUI submit path on some flows, and cron-owned sessions
    carry no source metadata at all, so a source-only guard misses them.
    """
    content = event.get('content')
    if not isinstance(content, str):
        return False
    text = content.strip()
    if text == '[SILENT]':
        return True
    return text.replace('\ufe0f', '').startswith(_NOTIFIER_HEADERS)


def _empty_journal_state():
    return {
        'signature': None,
        'offset': 0,
        'head': b'',
        'tail': b'',
        'submitted': {},
        'future': {},
        'compensated': set(),
    }


_SAMPLE_BYTES = 64


def _journal_signature(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _prefix_samples_match(f, state):
    """Verify the cached prefix bytes are still intact before resuming at offset.

    On filesystems that recycle inodes across unlink+create (such as ext4) or
    when a file is rewritten in place with a larger size, ``(dev, ino)`` stays
    identical and ``size > previous_size`` is true even though the prefix
    changed completely. Sampling both the start and the bytes immediately before
    the saved offset catches replacement/in-place rewrite in O(1) without
    re-reading the whole file.
    """
    offset = state['offset']
    if offset == 0:
        return True
    head = state['head']
    tail = state['tail']
    if not head:
        return False
    f.seek(0)
    if f.read(len(head)) != head:
        return False
    if tail:
        tail_start = max(0, offset - len(tail))
        f.seek(tail_start)
        if f.read(len(tail)) != tail:
            return False
    return True


def _record_prefix_samples(f, state):
    offset = state['offset']
    if offset <= 0:
        state['head'] = b''
        state['tail'] = b''
        return
    head_len = min(offset, _SAMPLE_BYTES)
    f.seek(0)
    state['head'] = f.read(head_len)
    tail_len = min(offset, _SAMPLE_BYTES)
    f.seek(offset - tail_len)
    state['tail'] = f.read(tail_len)


def _scan_usage(state_dir, profile, now, journal_cache):
    from api.profiles import _profiles_match
    sessions = Path(state_dir) / 'sessions'
    native = _native_writable_sessions(sessions, profile)
    submitted, compensated = {}, set()
    cutoff = now - PERIOD_DAYS * 86400
    seen = set()
    # One directory traversal, not one glob scan per session (quadratic).
    for shard in (sessions / '_turn_journal').glob('*.jsonl'):
        path_key = str(shard)
        seen.add(path_key)
        sid = shard.stem.split('~', 1)[0]
        if sid not in native:
            continue
        try:
            st = shard.stat()
        except FileNotFoundError:
            continue
        signature = _journal_signature(st)
        state = journal_cache.get(path_key)
        if state is None:
            state = _empty_journal_state()
            journal_cache[path_key] = state
        previous = state['signature']
        if previous != signature:
            # Journals are append-only. Reuse the parsed prefix only when the
            # same file grew AND the sampled prefix bytes still match; inode
            # reuse, replacement, truncation or in-place rewrite is rescanned
            # so stale offsets cannot survive a rewritten journal.
            can_append = (previous is not None and previous[:2] == signature[:2]
                          and signature[2] > previous[2])
            if not can_append:
                state = _empty_journal_state()
                journal_cache[path_key] = state
            try:
                with shard.open('rb') as f:
                    if can_append and not _prefix_samples_match(f, state):
                        state = _empty_journal_state()
                        journal_cache[path_key] = state
                    f.seek(state['offset'])
                    while True:
                        line_start = f.tell()
                        raw_line = f.readline()
                        if not raw_line:
                            break
                        terminated = raw_line.endswith(b'\n')
                        state['offset'] = f.tell()
                        line = raw_line.decode('utf-8', errors='replace')
                        try:
                            e = json.loads(line)
                        except (ValueError, TypeError):
                            if not terminated:
                                # A writer may be mid-append. Re-read this
                                # partial row when the file grows.
                                state['offset'] = line_start
                            continue
                        if not isinstance(e, dict) or e.get('session_id', sid) != sid:
                            continue
                        key = _dedupe_key(sid, e)
                        if key is None:
                            continue
                        if e.get('event') == 'interrupted' and e.get('reason') == 'start_compensated':
                            state['compensated'].add(key)
                            continue
                        if e.get('event') != 'submitted':
                            continue
                        if e.get('source') not in (None, '', 'webui', 'fork'):
                            continue
                        # Same alias contract as the index filter above.  An event
                        # with no profile stamp inherits its session's owner, which
                        # the index filter already resolved: legacy journals predate
                        # the profile field, and re-tagging history is not this
                        # module's job.  A tagged row must alias-match the active
                        # profile, so a renamed root still owns its 'default' rows.
                        row_profile = e.get('profile')
                        if row_profile and not _profiles_match(row_profile, profile):
                            continue
                        if _automation_turn(e):
                            continue
                        ts = e.get('created_at')
                        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
                            continue
                        if ts < cutoff:
                            continue
                        try:
                            model, provider = _identity(e.get('model'), e.get('model_provider') or e.get('provider'))
                        except PreferencesError:
                            continue
                        # Store metadata only, not journal message bodies.
                        candidate = (ts, model, provider)
                        # A concurrent send appended after ``now`` was captured
                        # has ``ts > now``. Keep it in ``future`` instead of
                        # dropping it after advancing ``offset``, so later scans
                        # promote it once ``now >= ts`` without re-reading.
                        target = state['future'] if ts > now else state['submitted']
                        if key not in target or candidate < target[key]:
                            target[key] = candidate
                    _record_prefix_samples(f, state)
            except FileNotFoundError:
                journal_cache.pop(path_key, None)
                continue
            state['signature'] = signature
        # Promote previously future-dated candidates that are now within
        # ``[cutoff, now]`` (e.g. a send written concurrently with an earlier
        # scan whose ``now`` was captured slightly earlier).
        if state['future']:
            still_future = {}
            for key, candidate in state['future'].items():
                if candidate[0] > now:
                    still_future[key] = candidate
                elif candidate[0] >= cutoff:
                    if key not in state['submitted'] or candidate < state['submitted'][key]:
                        state['submitted'][key] = candidate
            state['future'] = still_future
        # The window only moves forward in normal operation. Dropping expired
        # metadata bounds the incremental summary; a clock rollback clears the
        # cache in _compute_usage and forces a fresh scan.
        state['submitted'] = {key: candidate for key, candidate in state['submitted'].items()
                              if candidate[0] >= cutoff}
        for key, candidate in state['submitted'].items():
            if key not in submitted or candidate < submitted[key]:
                submitted[key] = candidate
        compensated.update(state['compensated'])
    for path_key in list(journal_cache):
        if path_key not in seen:
            del journal_cache[path_key]
    agg = {}
    for key, (ts, model, provider) in submitted.items():
        if key in compensated:
            continue
        row = agg.setdefault((model, provider), dict(model=model, provider=provider, count=0, last_used=ts))
        row['count'] += 1
        row['last_used'] = max(ts, row['last_used'])
    # Do not truncate before the browser filters unavailable models and pins.
    return sorted(agg.values(), key=lambda r: (-r['count'], -r['last_used'], r['provider'], r['model']))


def _usage_stamp(root):
    sessions = root / 'sessions'
    index = sessions / '_index.json'
    try:
        st = index.stat()
        index_stamp = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        index_stamp = None
    jdir = sessions / '_turn_journal'
    try:
        jst = jdir.stat()
        jdir_stamp = (jst.st_dev, jst.st_ino, jst.st_mtime_ns)
    except FileNotFoundError:
        jdir_stamp = None
    return (index_stamp, jdir_stamp)


def _journals_changed(journal_cache):
    """Cheap stat-only check for whether any cached journal file was replaced or grew.

    Appending to an existing journal updates the file's size/mtime without
    modifying ``_index.json`` or ``_turn_journal``'s directory mtime, and a
    reset/rewrite inside one coarse FS tick can preserve ``_index.json``'s
    stamp while changing a journal file's signature.
    """
    for path_key, state in journal_cache.items():
        try:
            st = os.stat(path_key)
        except FileNotFoundError:
            return True
        if state['signature'] != _journal_signature(st):
            return True
    return False


def _compute_usage(state_dir):
    profile = _request_profile()
    root = Path(state_dir).resolve()
    key = (str(root), profile)
    key_lock = _scan_key_locks[hash(key) % len(_scan_key_locks)]
    with key_lock:
        now = time.time()
        stamp = _usage_stamp(root)
        with _scan_lock:
            hit = _scan_cache.get(key)
        has_due_future = bool(
            hit and any(
                candidate[0] <= now
                for state in hit.get('journals', {}).values()
                for candidate in state.get('future', {}).values()
            )
        )
        if (hit and hit['stamp'] == stamp and 0 <= now - hit['now'] < 15
                and not has_due_future and not _journals_changed(hit.get('journals', {}))):
            return hit['rows']
        # Index saves change ``stamp`` constantly but do not change journal
        # contents. Keep the per-file summaries across those misses; only a
        # clock rollback needs a clean slate.
        journal_cache = hit.get('journals') if hit and now >= hit['now'] else {}
        rows = _scan_usage(root, profile, now, journal_cache)
        with _scan_lock:
            if len(_scan_cache) > 64:
                _scan_cache.clear()
            _scan_cache[key] = {'now': now, 'stamp': stamp, 'rows': rows, 'journals': journal_cache}
        return rows


def get_preferences():
    state = _state_dir()
    return dict(profile=_request_profile(), pins=read_pins(state), usage=_compute_usage(state),
                period_days=PERIOD_DAYS, limit=LIMIT)


def apply_preferences(model, provider, pinned):
    state = _state_dir()
    profile = _request_profile()
    pins = set_pin(state, model, provider, pinned)
    try:
        usage = _compute_usage(state)
    except Exception:
        # The pin write has already committed. A usage-refresh failure must not
        # turn that successful mutation into a 400/503 for the browser.
        logger.exception("model usage refresh failed after saving pins")
        usage = []
    return dict(profile=profile, pins=pins, usage=usage,
                period_days=PERIOD_DAYS, limit=LIMIT)
