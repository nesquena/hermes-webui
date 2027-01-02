"""Append-only WebUI run event journal helpers.

This is the first #1925 journal/replay slice.  It mirrors SSE events emitted by
the existing in-process streaming path without changing execution ownership.
"""
from __future__ import annotations

import bisect
import contextlib
import gzip
import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import threading
import time
import weakref
from copy import deepcopy
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

try:  # Native Windows uses its byte-range lock instead.
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - native Windows
    _fcntl = None
try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None

logger = logging.getLogger(__name__)

RUN_JOURNAL_DIR_NAME = "_run_journal"
# Archived runs live in a sibling directory as ``<sid>/<run_id>.jsonl.gz``.
# Retention never unlinks a run: it compresses and MOVES the live file here, so
# a wrong retention decision costs one compressed copy instead of the data.
RUN_JOURNAL_ARCHIVE_DIR_NAME = "_run_journal_archive"
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
# Stray archive temp entries: ``.{run}.jsonl.gz.tmp.{pid}`` — the exact shape
# ``_archive_run_file`` creates. Matched as the FULL shape (leading dot, a
# run-id segment, ``.jsonl.gz.tmp.``, digits-only suffix) so a COMPLETED
# archive whose run id merely contains ``.gz.tmp.`` (e.g. ``r.gz.tmp.x.jsonl.gz``)
# can never be deleted as debris by the next sweep: substring matching would do
# exactly that.
_ARCHIVE_TEMP_RE = re.compile(r"^\.[A-Za-z0-9_.-]+\.jsonl\.gz\.tmp\.\d+$")
# Prune-claim entries: ``.{canonical}.prune-claim.{pid}`` — the exact shape
# ``_prune_archive_entry`` creates (canonical ends ``.jsonl.gz``). Anchored at
# BOTH ends: an unanchored ``find(".prune-claim.")`` also matched a CANONICAL
# archive whose run id itself contains the marker (e.g. run id
# ``.r.jsonl.gz.prune-claim.999`` -> ``.r.jsonl.gz.prune-claim.999.jsonl.gz``),
# and recovery "restored" that archive under ``r.jsonl.gz`` — renaming the
# run's only copy to a name its readers never resolve.
#
# Anchoring disambiguates by construction: canonical names always END in
# ``.jsonl.gz`` while claims always END in ``.prune-claim.<digits>``, so the
# two grammars are suffix-disjoint and no accepted run id can make one parse
# as the other.
_ARCHIVE_CLAIM_RE = re.compile(
    r"^\.(?P<original>[A-Za-z0-9_.-]+\.jsonl\.gz)\.prune-claim\.(?P<pid>\d+)$"
)
_WRITER_LOCKS: dict[tuple[str, str, str], threading.Lock] = {}
_WRITER_LOCKS_GUARD = threading.Lock()
# Next sequence per path; a complete append publishes it under the per-path
# lock. Cold writers validate and repair an uncommitted EOF tail before reuse;
# hot writers avoid rereading the growing file. Signatures fold in the live
# inode plus the run's ARCHIVE identity (`_archive_cache_signature`) so a
# change to either copy forces the cold path. The shared dict mutex also
# protects structural access against cross-path deletion/eviction.
_SEQ_CACHE: dict[str, int] = {}
_SEQ_CACHE_SIGNATURES: dict[str, tuple[int, ...]] = {}
_SEQ_CACHE_LOCK = threading.Lock()
# Summary callers only need terminal state and the latest cursor. Re-parsing a
# completed journal's full payload (which can include multi-megabyte tool or
# session results) on every status/reconnect probe is needless. This process
# cache is keyed by a complete stat identity, so it is never used after an
# atomic replacement, append, truncate, or same-path file recreation.
_SUMMARY_CACHE_MAX_ENTRIES = 128
_SUMMARY_CACHE: OrderedDict[str, tuple[tuple[int, int, int, int, int], dict]] = OrderedDict()
_SUMMARY_CACHE_LOCK = threading.Lock()
# Run-id -> journal-file resolution. Both ``find_run_file`` and
# ``find_run_summary`` locate the file with ``glob("*/{run_id}.jsonl")``, which
# walks every session directory under the journal root, and both are reachable
# from every SSE poll / reconnect probe. Measured at ~7 ms per call with 645
# session directories, against ~0.02 ms once the path is known -- the walk, not
# the parse, was the remaining hot spot for a busy WebUI.
# A journal's path is stable for its lifetime, so this cache keeps
# ``(session_id, path)`` and revalidates with a single ``stat``. A vanished file
# invalidates the entry and falls back to the glob, so a removed-then-recreated
# run still resolves. LRU-bounded like ``_SUMMARY_CACHE``.
_RUN_PATH_CACHE_MAX_ENTRIES = 256
_RUN_PATH_CACHE: OrderedDict[tuple[str, str], tuple[str, str]] = OrderedDict()
_RUN_PATH_CACHE_LOCK = threading.Lock()
# Events that mark a run terminal in the journal / summary sense.
TERMINAL_SSE_EVENTS = frozenset({"done", "cancel", "apperror", "error", "stream_end"})
# Events that should close an SSE relay drain loop. `done` is intentionally
# excluded: background title generation and `stream_end` are emitted after
# `done`, and breaking early would drop them. `apperror` is included because
# it terminates with no trailing `stream_end`.
SSE_RELAY_CLOSE_EVENTS = frozenset({"stream_end", "cancel", "apperror", "error"})
# Back-compat alias used by older call sites / tests.
_TERMINAL_SSE_EVENTS = TERMINAL_SSE_EVENTS
# Events that are live-UI-only telemetry with no recovery value in the run
# journal. They are skipped at WRITE time (never durably journaled, so they
# cannot bloat the journal on marathon runs) and filtered at REPLAY time (so
# legacy journals that already contain a backlog never stream it to a
# reconnecting browser tab). Readers deliberately do NOT filter: cursor math
# (``cursor_event_missing`` bound) and the offline-gap coverage check count
# journal seqs and must keep seeing every row.
REPLAY_SKIPPED_SSE_EVENTS = frozenset({"metering"})
_FSYNC_MODE_ENV = "HERMES_WEBUI_RUN_JOURNAL_FSYNC"
_FSYNC_MODE_EAGER = "eager"
_FSYNC_MODE_TERMINAL_ONLY = "terminal-only"
_SESSION_REPLAY_MAX_BYTES = 4 * 1024 * 1024
_SESSION_REPLAY_MAX_ROWS = 4096
_SESSION_REPLAY_READ_CHUNK_BYTES = 64 * 1024
_SNAPSHOT_ARGS_MAX_ITEMS = 64
_SNAPSHOT_ARGS_MAX_DEPTH = 8
_SNAPSHOT_ARGS_MAX_STRING_CHARS = 8192
_SNAPSHOT_ARGS_MAX_TOTAL_CHARS = 64 * 1024
_SNAPSHOT_ARGS_TRUNCATED_SUFFIX = "...[truncated]"

# ── Archival retention (#7613) ──────────────────────────────────────────────
# `delete_run_journal` has exactly one call site — session deletion — so a
# long-lived or pinned session accumulates one `{run_id}.jsonl` per run forever
# (measured at 916 MB of completed-run logs on the reporter's install, 6.28 GB
# on another). Retention therefore needs a periodic pass.
#
# It ARCHIVES rather than unlinks. Deletion gated on inferred durability (is
# this run settled? was the session persisted? does the sidecar still reference
# it?) proved to have too many ways to be wrong, and every miss was data loss.
# Compressing and moving the file costs one compressed copy when the
# classification is wrong, and the read paths fall back to the archive, so even
# a false positive stays recoverable.
#
#   * `ttl_days`              — run file's own mtime older than the TTL
#   * `max_runs_per_session`  — beyond the newest N runs in the session
#   * `max_bytes_per_session` — retained live bytes beyond the session budget
#
# The caps only decide WHEN to archive. Nothing here is a correctness cliff.
RUN_JOURNAL_SWEEP_ENV = "HERMES_WEBUI_RUN_JOURNAL_SWEEP"
_RETENTION_TTL_ENV = "HERMES_WEBUI_RUN_JOURNAL_RETENTION_TTL_DAYS"
_RETENTION_MAX_RUNS_ENV = "HERMES_WEBUI_RUN_JOURNAL_RETENTION_MAX_RUNS_PER_SESSION"
_RETENTION_MAX_BYTES_ENV = "HERMES_WEBUI_RUN_JOURNAL_RETENTION_MAX_BYTES_PER_SESSION"
_RETENTION_TTL_SETTING = "run_journal_retention_ttl_days"
_RETENTION_MAX_RUNS_SETTING = "run_journal_retention_max_runs_per_session"
_RETENTION_MAX_BYTES_SETTING = "run_journal_retention_max_bytes_per_session"
# Archive pruning is the ONLY destructive step, and runs on its own, much
# longer clock. 0 = never prune (archives are kept forever).
_RETENTION_ARCHIVE_TTL_ENV = "HERMES_WEBUI_RUN_JOURNAL_ARCHIVE_TTL_DAYS"
_RETENTION_ARCHIVE_TTL_SETTING = "run_journal_archive_ttl_days"
DEFAULT_RUN_JOURNAL_RETENTION_TTL_DAYS = 14.0
DEFAULT_RUN_JOURNAL_RETENTION_MAX_RUNS_PER_SESSION = 40
DEFAULT_RUN_JOURNAL_RETENTION_MAX_BYTES_PER_SESSION = 256 * 1024 * 1024
DEFAULT_RUN_JOURNAL_ARCHIVE_TTL_DAYS = 0.0
_RETENTION_TTL_MAX_DAYS = 3650.0
_RETENTION_MAX_RUNS_LIMIT = 100_000
_RETENTION_MAX_BYTES_LIMIT = 100 * 1024 * 1024 * 1024  # 100 GiB
_SWEEP_DISABLED_VALUES = frozenset({"0", "false", "no", "off", "disabled", "none"})
# Minimum spacing between retention sweeps when driven by the shared
# maintenance tick (``api.background_process._reaper_loop`` via
# ``maybe_sweep_run_journal``). The tick itself fires far more often; this gate
# keeps the sweep hourly and, on a fresh process, delays the first pass so boot
# never competes with a large scan. State lives in the tick owner, not here.
RETENTION_SWEEP_INTERVAL_SECS = 3600.0
RETENTION_FIRST_SWEEP_DELAY_SECS = 60.0
# A run file must be untouched for this long before ANY cap can archive it.
# The run's writer can append post-terminal rows (metering / stream_end /
# title generation arrive around the terminal row), and a just-settled run may
# still be replayed to a reconnecting client; both want a settlement window.
_RETENTION_MIN_QUIESCENT_SECONDS = 3600.0
# Per-sweep cap on bytes handed to the archiver, so one tick never stalls on a
# large backlog (a 6 GB journal drains over several hourly passes instead of
# blocking the reaper). Only limits how fast we archive, never what we archive.
_RETENTION_ARCHIVE_BYTES_PER_SWEEP = 512 * 1024 * 1024
# gzip level: 6 keeps the compressor fast (~58 MB/s measured on real journals)
# for an 11% final size; the sweeper is off the request path, but it still must
# not monopolise a core in a small container.
_ARCHIVE_GZIP_LEVEL = 6
# Bounded row-window read used by terminal classification. Walks the file
# backwards and stops at the first VERIFIED terminal row: the common case
# (terminal row near EOF) reads one chunk; a multi-MB single row (giant
# `apperror` payload) needs the walk to cross its payload to reach its own
# prefix. Files whose terminal row sits further back than this budget are
# treated as non-terminal (fail closed — a missed archive is safe).
_RETENTION_VERIFY_MAX_BYTES = 64 * 1024 * 1024
_RETENTION_VERIFY_CHUNK_BYTES = 256 * 1024
_RETENTION_MARKER_BYTES = b'"terminal":true'
# A serialized run row always starts with this exact byte prefix (compact
# separators; key order fixed by `append_run_event`; `json.dumps` escapes
# quotes inside string values, and ids are restricted to [A-Za-z0-9_.-], so
# these bytes can only occur at a row start). Both protocol versions are
# accepted: legacy producers wrote ``"version":1``; ``append_run_event`` has
# written ``"version":2`` (gapless publication) since the protocol upgrade, and
# a classifier pinned to 1 silently never archives a current journal.
_RETENTION_ROW_START_BYTES = b'{"version":'
# Serialized run-row header, anchored at the row start (``re.match``).
# Groups: 1 = event_id, 2 = seq, 3 = run_id, 4 = session_id, 5 = terminal flag.
# Mirrors `append_run_event`'s compact serialization exactly; `created_at`
# permits the full float character set `json.dumps` can emit.
_RETENTION_HEADER_RE = re.compile(
    rb'\{"version":[12],'
    rb'"event_id":"([^"\\]{1,300})",'
    rb'"seq":(\d{1,20}),'
    rb'"run_id":"([^"\\]{1,300})",'
    rb'"session_id":"([^"\\]{1,300})",'
    rb'"event":"[^"\\]{0,300}",'
    rb'"type":"[^"\\]{0,300}",'
    rb'"created_at":[-0-9.eE+]{1,64},'
    rb'"terminal":(true|false),'
)
# How far back a candidate marker may hunt for its row start. A genuine
# terminal row carries the marker in its first ~500 bytes; a nested
# `"terminal":true` inside a payload is rejected by the ownership-checked
# header parse (see `_verify_terminal_row_at`).
_RETENTION_ROW_START_HUNT_BYTES = 64 * 1024
_RETENTION_HEADER_MAX_BYTES = 8 * 1024
# dir_fd + O_NOFOLLOW primitives (Linux/macOS) — the same pattern
# `api/workspace.py` uses. Where they are unavailable (Windows) the sweep is
# disabled entirely rather than falling back to path-based moves that a
# directory swap can redirect.
_DIR_FD_OK = os.open in getattr(os, "supports_dir_fd", set())
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
# Sweep scheduling state, shared by the maintenance tick and manual callers.
# ``None`` = this process has not yet armed its first-pass delay;
# otherwise it is the wall-clock time the last sweep was started.
_SWEEP_LAST_STARTED: float | None = None
_SWEEP_THREAD_LOCK = threading.Lock()
# Serializes sweep bodies: the maintenance tick and any explicit caller never
# scan (and archive) concurrently.
_SWEEP_RUN_LOCK = threading.Lock()
# Per-SESSION locks, so session deletion coordinates with the sweep for ITS
# session instead of waiting on the whole pass. The sweep holds the global lock
# above across all sessions (which may include up to 512 MiB of compression and
# pruning), so taking that lock on the delete path would stall a request thread
# behind unrelated sessions' work. Deletion takes only its own session's lock,
# and the sweep ACQUIRES THAT LOCK NON-BLOCKINGLY: a session being deleted is
# simply skipped by the current pass (fail closed — never archive into a session
# that is being removed).
#
# Entries are WEAK references: a lock is only needed while some caller actually
# holds or wants it, and an installation with ongoing session churn would
# otherwise accumulate one lock per session id forever. A dead (unreferenced)
# entry is dropped opportunistically on every lookup/eviction, so the registry
# tracks live coordination only.
_SESSION_LOCKS: "weakref.WeakValueDictionary[str, threading.Lock]" = weakref.WeakValueDictionary()
_SESSION_LOCKS_GUARD = threading.Lock()


def _session_lock_for(session_root: Path, session_id: str) -> threading.Lock:
    """Return the lock coordinating one session's sweep with its deletion.

    The registry holds WEAK references, so entries for sessions nobody is
    coordinating anymore are collected automatically (the lock itself stays
    alive while a caller holds the returned reference).
    """
    key = f"{session_root}\x00{session_id}"
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SESSION_LOCKS[key] = lock
        return lock


def _default_session_dir() -> Path:
    from api.models import SESSION_DIR

    return Path(SESSION_DIR)


def _dir_identity_matches(path: str | os.PathLike, identity: tuple[int, int]) -> bool:
    """True when ``path`` still resolves to the recorded ``(st_dev, st_ino)``.

    Used to verify a claim made by rename on platforms without pinned handles:
    the rename resolves the parent pathname, so this second look proves whether
    the claim landed in the directory the caller captured. A mismatch means a
    swap occurred; callers restore the entry and fail closed.
    """
    try:
        st = os.stat(path)
    except OSError:
        return False
    return (int(st.st_dev), int(st.st_ino)) == identity


def _validate_id(value: str, field: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or not _SAFE_ID_RE.fullmatch(cleaned):
        raise ValueError(f"invalid {field}")
    return cleaned


def _run_path(session_id: str, run_id: str, session_dir: Path | None = None) -> Path:
    sid = _validate_id(session_id, "session_id")
    rid = _validate_id(run_id, "run_id")
    root = Path(session_dir) if session_dir is not None else _default_session_dir()
    return root / RUN_JOURNAL_DIR_NAME / sid / f"{rid}.jsonl"


def _lock_for(path: Path) -> threading.Lock:
    key = (str(path.parent), path.name, str(os.getpid()))
    with _WRITER_LOCKS_GUARD:
        lock = _WRITER_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _WRITER_LOCKS[key] = lock
        return lock


def _fd_unlinked(fd: int) -> bool:
    try:
        return os.fstat(fd).st_nlink == 0
    except OSError:
        return False


@contextmanager
def _journal_process_lock(fd: int, path: Path, *, shared: bool = False, reopen: bool = False):
    """Settle cooperating processes before seed/read/write/rollback.

    POSIX locks the held journal inode. Native Windows uses a companion byte
    lock; keep that file in place while this journal exists so waiters share it.
    Unsupported lock backends fail closed before journal mutation.

    ``reopen`` (writers only): the retention sweep (#7613) holds this same lock
    while it archives a journal and then UNLINKS the live file. A writer that
    opened the path before that unlink and acquires the lock after it holds an
    orphaned inode; a row written there is lost. With ``reopen`` the lock is
    re-taken on a freshly opened path instead (seqs continue from the archive
    via ``_prepare_journal_append``). Yields the fd actually locked.
    """
    if _fcntl is not None:
        # Bounded: the last attempt always yields, so the caller's ``as fd``
        # rebinding (and its close) covers whichever descriptor is locked.
        for attempt in range(8):
            _fcntl.flock(fd, _fcntl.LOCK_SH if shared else _fcntl.LOCK_EX)
            if reopen and not shared and attempt < 7 and _fd_unlinked(fd):
                _fcntl.flock(fd, _fcntl.LOCK_UN)
                os.close(fd)
                fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_RDWR, 0o600)
                _fsync_parent_dir(path)
                continue
            try:
                yield fd
            finally:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
            return
    if _msvcrt is not None:
        lock_fd = os.open(str(path) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock_fd, 'r+b', buffering=0) as lock_file:
            if os.fstat(lock_fd).st_size == 0:
                lock_file.write(b'\0')
            lock_file.seek(0)
            _msvcrt.locking(lock_fd, _msvcrt.LK_LOCK, 1)
            try:
                yield fd
            finally:
                lock_file.seek(0)
                _msvcrt.locking(lock_fd, _msvcrt.LK_UNLCK, 1)
        return
    raise OSError('cross-process run journal locking is unavailable')


def _held_journal_signature(fd: int) -> tuple[int, int, int, int, int]:
    stat = os.fstat(fd)
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _archive_cache_signature(path: Path | None) -> tuple[int, ...] | None:
    """Identity/generation of ``path``'s archive for append-cache validity.

    The cached next seq is derived from BOTH copies readers union (archived
    prefix + live suffix), so the cache key must be invalidated by a change to
    EITHER: a damaged, replaced, pruned, or newly created archive beside an
    untouched live file must miss the cache and re-run the canonical archive-
    prefix authority before another append is acknowledged (acknowledging into
    a union no reader can recover is exactly the failure this closes). Returns
    an empty tuple when there is provably no archive, the archive's stat
    identity when one exists, and ``None`` when its state cannot be
    established — callers must treat the cache as invalid then (fail closed).
    ``lstat`` (no symlink follow) keeps the present/absent/unknown three-state
    the rest of the module uses; ``ctime_ns`` catches a same-inode, same-size
    rewrite the way `_summary_cache_signature` does, and an atomic replace
    changes the inode.
    """
    archived = _archive_path_for(path) if path is not None else None
    if archived is None:
        return ()
    try:
        st = os.lstat(archived)
    except FileNotFoundError:
        return ()
    except OSError:
        return None
    return (
        int(st.st_dev),
        int(st.st_ino),
        int(st.st_size),
        int(st.st_mtime_ns),
        int(st.st_ctime_ns),
    )


def _summary_cache_signature(path: Path) -> tuple[int, int, int, int, int] | None:
    """Return the complete filesystem identity used for summary-cache validity.

    Includes ``st_ctime_ns`` so a same-inode, same-size rewrite that restores the
    original ``mtime_ns`` (e.g. an atomic replace) still invalidates the cache —
    ctime advances on any metadata/content change and cannot be forged back.
    Falls back to the archived copy (#7613) so an archived run's summary can
    still be cached, and when BOTH copies exist (crash window / re-created run)
    folds both stats into the signature so a change to either invalidates the
    cached merged summary. The key stays the live path.
    """
    live_stat = None
    try:
        live_stat = path.stat()
    except OSError:
        pass
    archived = _archive_path_for(path)
    archive_stat = None
    if archived is not None:
        try:
            archive_stat = archived.stat()
        except OSError:
            archive_stat = None
    if live_stat is None and archive_stat is None:
        return None
    if live_stat is None:
        live_stat = archive_stat
    try:
        return (
            int(live_stat.st_dev),
            int(live_stat.st_ino),
            int(live_stat.st_size) + (int(archive_stat.st_size) if archive_stat else 0),
            max(int(live_stat.st_mtime_ns), int(archive_stat.st_mtime_ns) if archive_stat else 0),
            max(int(live_stat.st_ctime_ns), int(archive_stat.st_ctime_ns) if archive_stat else 0),
        )
    except OSError:
        return None


def _get_cached_summary(path: Path) -> dict | None:
    signature = _summary_cache_signature(path)
    if signature is None:
        return None
    key = str(path)
    with _SUMMARY_CACHE_LOCK:
        cached = _SUMMARY_CACHE.get(key)
        if cached is None:
            return None
        cached_signature, summary = cached
        if cached_signature != signature:
            _SUMMARY_CACHE.pop(key, None)
            return None
        _SUMMARY_CACHE.move_to_end(key)
        return deepcopy(summary)


def _cache_summary(
    path: Path,
    summary: dict,
    *,
    expected_signature: tuple[int, int, int, int, int] | None = None,
) -> None:
    signature = _summary_cache_signature(path)
    # The pre-read signature is an enforced TOCTOU precondition. In particular,
    # a journal created after a missing-file read has ``None -> signature`` and
    # must not cache the empty/unknown result under the new file's identity.
    if signature is None or signature != expected_signature:
        return
    key = str(path)
    with _SUMMARY_CACHE_LOCK:
        _SUMMARY_CACHE[key] = (signature, deepcopy(summary))
        _SUMMARY_CACHE.move_to_end(key)
        while len(_SUMMARY_CACHE) > _SUMMARY_CACHE_MAX_ENTRIES:
            _SUMMARY_CACHE.popitem(last=False)


def _discard_cached_summary(path: Path) -> None:
    with _SUMMARY_CACHE_LOCK:
        _SUMMARY_CACHE.pop(str(path), None)


def _archive_path_for(live_path: Path) -> Path | None:
    """Map a live run-file path to its archive sibling, or None when not run-shaped."""
    if live_path.suffix != ".jsonl" or live_path.parent.parent.name != RUN_JOURNAL_DIR_NAME:
        return None
    return (
        live_path.parent.parent.parent
        / RUN_JOURNAL_ARCHIVE_DIR_NAME
        / live_path.parent.name
        / f"{live_path.stem}.jsonl.gz"
    )


def _open_archive_entry(archive_path: Path) -> "os.fdopen | None":
    """Open an archived run file through PINNED directory handles (fail closed).

    Path-based validation followed by ``gzip.open()`` on the same mutable
    pathname is check-then-use: a swap of the entry (or of its session
    directory) between the check and the open makes the open follow a symlink
    out of ``_run_journal_archive`` and serve an external file as journal rows.

    This opener closes that window by pinning everything it depends on:

      * the archive root and the per-session directory are opened with
        ``O_NOFOLLOW | O_DIRECTORY`` (a symlinked component is refused), and the
        session handle is verified to live under the pinned root handle;
      * the entry itself is opened with ``O_NOFOLLOW`` relative to the pinned
        session handle, and must be a regular file.

    Every subsequent read happens through those descriptors, so nothing a
    concurrent actor does to the pathnames can redirect it. Returns a binary
    file object (the caller closes it), or None when the archive is absent,
    not contained, or cannot be pinned.
    """
    if not _DIR_FD_OK or not archive_path.name.endswith(".jsonl.gz"):
        return None
    if not _SAFE_ID_RE.fullmatch(archive_path.parent.name):
        return None
    archive_root = archive_path.parent.parent
    root_fd = session_fd = entry_fd = None
    try:
        root_fd = os.open(str(archive_root), os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
        session_fd = os.open(
            archive_path.parent.name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=root_fd
        )
        # `session_fd` came from an openat against the pinned root handle, so it
        # IS the root's child directory by construction — no path re-resolution
        # happens anywhere below this point.
        entry_fd = os.open(archive_path.name, os.O_RDONLY | _O_NOFOLLOW, dir_fd=session_fd)
        st = os.fstat(entry_fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(entry_fd)
            return None
        fh = os.fdopen(entry_fd, "rb")
        entry_fd = None  # ownership handed to fh
        return fh
    except OSError:
        return None
    finally:
        for fd in (entry_fd, session_fd, root_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _archive_read_allowed(archive_path: Path) -> bool:
    """True when ``archive_path`` is an archive entry inside the journal tree.

    Pre-flight containment for callers that only need a cheap existence/typing
    answer (discovery, listing). It is NOT sufficient on its own before a read:
    a check here and an open later is check-then-use, so reads go through
    :func:`_open_archive_entry`, which pins the whole path. Kept as a single
    source of truth for "is this shaped like a contained archive entry".
    """
    archive_root = archive_path.parent.parent
    if not archive_path.name.endswith(".jsonl.gz"):
        return False
    try:
        if not _SAFE_ID_RE.fullmatch(archive_path.parent.name):
            return False
        if archive_root.is_symlink() or archive_path.parent.is_symlink():
            return False
        if not archive_root.is_dir() or not archive_path.parent.is_dir():
            return False
        root_real = os.path.realpath(archive_root)
        session_real = os.path.realpath(archive_path.parent)
        if session_real != root_real and not session_real.startswith(root_real + os.sep):
            return False
        if archive_path.is_symlink() or not archive_path.is_file():
            return False
    except OSError:
        return False
    return True


def _read_run_file_text(path: Path) -> str | None:
    """Read a run file as text, transparently falling back to its archived copy.

    Resolution order per run:
      * the live ``.jsonl`` file alone when only it exists (the normal case);
      * the archived ``.jsonl.gz`` alone when the run has been archived;
      * when BOTH exist — only possible across a crash window (archive
        published but the live unlink did not run) or when a writer re-created
        a run path after it was archived — the UNION in journal order: archive
        rows first, then any live rows whose seq continues past the archive's
        last seq. An append-only run can never legitimately have live rows at
        or below the archived max, so those are the archive's own copy of the
        same rows and re-reading them would only duplicate seqs.

    The archive never shadows newer live data: once a writer re-creates a run
    path, its appended rows are always part of what readers see. Returns None
    when neither copy exists or is readable.
    """
    if path.suffix == ".gz":
        return _read_gz_text(path)
    live_text = None
    try:
        # Reversible decode: a crash-truncated UTF-8 sequence at live EOF is
        # the same uncommitted torn tail the byte scanner tolerates. A strict
        # read raises on a readable run; surrogateescape preserves the exact
        # bytes so this merge stays lossless and downstream readers surface a
        # malformed trailing row instead of failing the whole read.
        live_text = path.read_text(encoding="utf-8", errors="surrogateescape")
    except FileNotFoundError:
        pass
    except OSError:
        return None
    archived = _archive_path_for(path)
    if archived is None:
        return live_text
    if live_text is None:
        return _read_gz_text(archived)
    archive_text = _read_gz_text(archived)
    if not archive_text:
        return live_text
    return _merge_archive_and_live_text(archive_text, live_text, path=path)


def _scan_archive_prefix(text: str, session_id: str, run_id: str) -> tuple[list[dict], str | None]:
    """Apply the scanner's own contract to durable archive bytes (fail closed).

    The prefix that may supply append or dedup authority is exactly what
    ``_scan_validated_journal`` accepts: identity, protocol ordering (including
    the stateful version2→version1 downgrade rule), event/type agreement, and
    terminal metadata. ``recovery_torn_tail`` is the one tolerated stop — an
    uncommitted crash tail after a valid prefix. Any other failure returns its
    reason: rows past the failure point never carry authority, and callers
    that would CREATE rows must refuse rather than acknowledge appends into a
    union no reader can recover. The encode side is reversible
    (``surrogateescape``) so bytes decoded losslessly by ``_read_gz_text``
    reach the scanner exactly as stored and the torn-tail rule applies to the
    ORIGINAL bytes.
    """
    events, malformed, _prefix_bytes = _scan_validated_journal(
        io.BytesIO((text or "").encode("utf-8", errors="surrogateescape")),
        session_id,
        run_id,
        keep_prefix_on_error=True,
    )
    if malformed and malformed[0]["reason"] != "recovery_torn_tail":
        return events, malformed[0]["reason"]
    return events, None


def _archive_committed_text(archive_text: str) -> str:
    """Drop an archive copy's UNCOMMITTED torn EOF tail, keeping committed rows.

    An archive is a byte copy of a live journal, and a live journal can end with
    an unterminated torn row (a crash mid-append) that the scanner TOLERATES as
    ``recovery_torn_tail``. A merge that appends live suffix rows after those
    bytes gives them a terminating newline for free, promoting them into a
    malformed COMPLETE row that fails the whole run's validation. Those bytes
    were never a committed row, so the union drops them — exactly the rows the
    writer never acknowledged. A final line that DOES parse is a complete row
    and is kept whole (the scanner validates it, not this helper).
    """
    if not archive_text or archive_text.endswith("\n"):
        return archive_text
    cut = archive_text.rfind("\n")
    try:
        json.loads(archive_text[cut + 1:])
    except (json.JSONDecodeError, ValueError):
        return archive_text[: cut + 1]
    return archive_text


def _split_lines_newline_only(text: str, *, keepends: bool = False) -> list[str]:
    """Split journal text on ``\\n`` ONLY — separators inside payloads are data.

    ``str.splitlines()`` also breaks on U+0085 / U+2028 / U+2029, all legal
    RAW characters inside a JSON string (``json.dumps(ensure_ascii=False)``
    only escapes C0 controls), so a row carrying one splits through it. The
    fragments then reconstruct into a broken row — the separator becomes a
    newline, an invalid raw character inside the JSON string — and cold
    recovery fails the whole run. Durable rows are ``\\n``-terminated by
    construction and every durable-byte reader (the binary scanners) already
    iterates on ``\\n``; the string-side helpers mirror that exactly so
    archival can never change what the stored bytes mean.
    """
    parts = text.split("\n")
    if not keepends:
        return parts
    rows = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        rows.append(parts[-1])
    return rows


def _merge_archive_and_live_text(
    archive_text: str, live_text: str, *, path: Path | None = None,
) -> str:
    """Union archived rows with the live rows that continue past them.

    Rows are matched by ``seq``. The archived maximum comes from the canonical
    scan of the committed archive bytes (``_scan_archive_prefix``): only rows
    the scanner would accept set it, so damaged metadata can neither suppress a
    genuine live suffix nor supply append/dedup authority. Tolerated torn
    archive tail bytes are dropped rather than promoted into a malformed
    complete row when the suffix is joined (``_archive_committed_text``), and
    the live EOF boundary is preserved the same way — the union must not
    terminate an uncommitted torn live fragment either. An unparseable live row
    is still kept: the journal tolerates malformed rows and the readers
    surface them.
    """
    session_id = run_id = None
    if path is not None:
        session_id, run_id = path.parent.name, path.stem
    committed = _archive_committed_text(archive_text)
    max_archived_seq = 0
    if session_id is None:
        # No identity context to validate against: legacy weak skim (no
        # in-tree caller reaches this shape; kept for standalone safety).
        for raw in _split_lines_newline_only(committed):
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                seq = int(json.loads(stripped).get("seq") or 0)
            except (json.JSONDecodeError, AttributeError, TypeError, ValueError):
                continue
            if seq > max_archived_seq:
                max_archived_seq = seq
    else:
        events, _fatal = _scan_archive_prefix(committed, session_id, run_id)
        if events:
            max_archived_seq = int(events[-1]["seq"])
    kept: list[str] = []
    for raw in _split_lines_newline_only(live_text):
        if not raw.strip():
            continue
        try:
            seq = int(json.loads(raw).get("seq") or 0)
        except (json.JSONDecodeError, AttributeError, TypeError, ValueError):
            kept.append(raw)
            continue
        if seq > max_archived_seq:
            kept.append(raw)
    if not kept:
        return archive_text
    body = "\n".join(kept)
    joiner = "" if (not committed or committed.endswith("\n")) else "\n"
    # Preserve the LIVE file's EOF boundary: when the union ends with the live
    # file's own final (unterminated) line, do not invent a terminator for it —
    # that is what promoted an uncommitted torn live fragment into a malformed
    # complete row and failed the whole run's cold recovery.
    tail_newline = "\n"
    if not live_text.endswith("\n"):
        last_raw = next(
            (raw for raw in reversed(_split_lines_newline_only(live_text)) if raw.strip()), None
        )
        if last_raw is not None and kept[-1] == last_raw:
            tail_newline = ""
    return committed + joiner + body + tail_newline


def _read_gz_text(archive_path: Path) -> str | None:
    """Read an archived run file, opening it through pinned handles (fail closed)."""
    fh = _open_archive_entry(archive_path)
    if fh is None:
        return None
    try:
        with fh:
            with gzip.GzipFile(fileobj=fh, mode="rb") as gz:
                # Reversible decode: a crash-truncated UTF-8 sequence at the
                # archive's EOF must survive losslessly so the byte scanner's
                # tolerated-torn-tail rule can still see it — a strict decode
                # discards the WHOLE run (the live file is gone by then) and
                # every later append refuses. surrogateescape round-trips
                # byte-exactly through the matching encode sites and is NOT
                # replacement decoding: the scanner still rejects complete
                # corruption on the bytes it rebuilds.
                return gz.read().decode("utf-8", errors="surrogateescape")
    except FileNotFoundError:
        return None
    except (OSError, EOFError, UnicodeDecodeError):
        # A corrupt archive must never be treated as "no events": the live file
        # is already gone in that case, so surface it loudly and let callers
        # fall back to their recovery paths on an empty read.
        logger.warning("Run-journal archive unreadable: %s", archive_path, exc_info=True)
        return None


def _read_jsonl(path: Path) -> tuple[list[dict], list[dict]]:
    events: list[dict] = []
    malformed: list[dict] = []
    text = _read_run_file_text(path)
    if text is None:
        return events, malformed
    lines = _split_lines_newline_only(text)
    for line_no, raw in enumerate(lines, start=1):
        if not raw.strip():
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            malformed.append({"line": line_no, "raw": raw})
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
        else:
            malformed.append({"line": line_no, "raw": raw})
    return events, malformed


_AFTER_SEQ_INDEX_MAX_PATHS = 64
_AFTER_SEQ_INDEX_STRIDE = 256
# Per-entry overhead charged against the malformed-diagnostic budget, in bytes.
# A cached malformed diagnostic dict holds the raw UTF-8 row plus the Python
# dict, key strings, and list-slot overhead. Empirically that is ~112x the raw
# row size for short rows; 200 bytes is a conservative floor that prevents a
# flood of tiny malformed rows from exhausting memory while staying within a
# raw-bytes budget.
_AFTER_SEQ_INDEX_MALFORMED_ENTRY_OVERHEAD = 200
# The path LRU alone does not bound memory: one malformed row can be arbitrarily
# large. Keep at most 1 MiB of *effective* malformed bytes per indexed path,
# where each entry costs its raw UTF-8 length plus a per-entry overhead. Beyond
# this budget the current response remains complete, but that path is not cached.
_AFTER_SEQ_INDEX_MAX_MALFORMED_BYTES = 1024 * 1024
_after_seq_index: "OrderedDict[str, dict]" = OrderedDict()
_after_seq_index_lock = threading.Lock()
class _AfterSeqFence:
    """Delete-generation fence for one indexed path, with a reader lifetime.

    ``generation`` is bumped by every confirmed ``delete_run_journal`` covering
    the path; ``readers`` counts the in-flight indexed reads that captured it.

    A fence may only be retired once NO reader can still publish through it
    (``readers == 0``) and no cached entry still needs it (the key is absent
    from ``_after_seq_index``). Popping a live fence — during a delete, during
    an LRU eviction, or from a reader's own exit path — would let an older
    reader compare equal again and republish its stale entry, so every retire
    site goes through ``_retire_after_seq_fence_if_idle``.
    """

    __slots__ = ("generation", "readers")

    def __init__(self) -> None:
        self.generation = 0
        self.readers = 0


# Per-path delete fences. ``delete_run_journal`` bumps the generation for every
# removed path; an in-flight indexed read that started before the delete must
# not store its (now stale) entry afterwards. Records are retired when no
# reader can publish through them, so repeated read/delete lifecycles and
# paths evicted by the LRU do not accumulate process state.
_after_seq_delete_gen: "dict[str, _AfterSeqFence]" = {}


def _retire_after_seq_fence_if_idle(key: str) -> None:
    """Drop ``key``'s fence once no reader and no cached entry needs it.

    Caller MUST hold ``_after_seq_index_lock``.
    """
    fence = _after_seq_delete_gen.get(key)
    if fence is None:
        return
    if fence.readers <= 0 and key not in _after_seq_index:
        del _after_seq_delete_gen[key]


def _release_after_seq_fence(key: str) -> None:
    """End one indexed read's claim on ``key``'s fence.

    Caller MUST hold ``_after_seq_index_lock``.
    """
    fence = _after_seq_delete_gen.get(key)
    if fence is None:
        return
    fence.readers -= 1
    _retire_after_seq_fence_if_idle(key)


def _read_jsonl_after_seq_indexed(path: Path, after_seq) -> tuple[list[dict], list[dict]] | None:
    """Tail read for ``after_seq`` via a per-path byte-offset checkpoint index.

    Returns exactly what ``_read_jsonl`` would (all events, all malformed rows
    with absolute line numbers) minus events at or below ``after_seq``, which
    the caller filters anyway. Returns None whenever equivalence cannot be
    guaranteed (archive/gz, CR bytes, identity change, shrink, bad seq);
    the caller then takes the full-parse path.

    Holds this path's delete fence for the whole read: the claim is taken
    before the file is opened and released in ``finally``, so an in-flight
    reader keeps its fence alive (a delete may bump it but must never retire
    it) on every exit and exception path.
    """
    if path.suffix == ".gz":
        return None
    archived = _archive_path_for(path)
    if archived is not None and os.path.lexists(archived):
        return None
    key = str(path)
    # Claim the fence BEFORE opening: any delete that lands from here until the
    # store-time check must be observable through this same fence object, and
    # the claim keeps the fence from being retired underneath us.
    with _after_seq_index_lock:
        fence = _after_seq_delete_gen.get(key)
        if fence is None:
            fence = _AfterSeqFence()
            _after_seq_delete_gen[key] = fence
        fence.readers += 1
        delete_gen_at_start = fence.generation
    try:
        return _indexed_tail_read(path, key, after_seq, fence, delete_gen_at_start)
    finally:
        with _after_seq_index_lock:
            _release_after_seq_fence(key)


def _indexed_tail_read(
    path: Path, key: str, after_seq, fence: "_AfterSeqFence", delete_gen_at_start: int,
) -> tuple[list[dict], list[dict]] | None:
    """Body of :func:`_read_jsonl_after_seq_indexed` under an already-claimed fence."""
    archived = _archive_path_for(path)
    try:
        threshold = int(after_seq)
        with open(path, "rb") as fh:
            st = os.fstat(fh.fileno())
            with _after_seq_index_lock:
                idx = _after_seq_index.pop(key, None)
            if idx is not None and (
                idx["id"] != (st.st_dev, st.st_ino)
                or st.st_size < idx["size"]
                # A speculative reader may have indexed a complete row just
                # before the producer's failed fsync rolled it back. Later
                # committed rows can regrow the same inode to the exact old
                # size; size-only validation would then skip them. ctime is
                # the filesystem's same-inode change counter, so unchanged
                # size with a different ctime must rebuild from real bytes.
                or (st.st_size == idx["size"] and st.st_ctime_ns != idx.get("ctime"))
                or len(idx.get("sigs", ())) != len(idx["offs"])
                or "_segment_hash" not in idx
            ):
                idx = None
            if idx is None:
                idx = {"id": (st.st_dev, st.st_ino), "ctime": st.st_ctime_ns, "size": 0,
                       "maxes": [float("-inf")], "offs": [0], "sigs": [b""],
                       "_segment_hash": hashlib.sha256(),
                       "lines": [0], "malformed": [], "malformed_bytes": 0, "rows": 0}
            pos = bisect.bisect_right(idx["maxes"], threshold) - 1
            start, line_no = idx["offs"][pos], idx["lines"][pos]
            segment_start = idx["offs"][pos - 1] if start else 0
            fh.seek(segment_start)
            snapshot = fh.read()
            # BufferedReader.read() may span several raw reads. If the producer
            # rolls back and regrows between them, this buffer is not a coherent
            # snapshot even though its segment happens to authenticate. Reject
            # any observed producer generation change and take the full-reader
            # fallback rather than splicing an old offset into new rows.
            if _held_journal_signature(fh.fileno()) != (
                    st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns):
                return None
            if start:
                # A size/ctime pair still cannot distinguish ordinary growth
                # from rollback followed by larger regrowth. Validate the
                # bounded segment leading to this checkpoint against the bytes
                # originally indexed. A discarded transient row changes that
                # digest even when replacement rows preserve its endpoint;
                # ordinary append-only growth leaves it intact. Coarse ctime
                # resolution therefore cannot hide the same replay omission.
                # Validate and replay from ONE coherent snapshot: a rollback and
                # regrowth between separate segment and suffix reads could make
                # an old cached offset point into a later producer generation.
                segment_end = start - segment_start
                segment = memoryview(snapshot)[:segment_end]
                if (len(segment) != segment_end
                        or hashlib.sha256(segment).digest() != idx["sigs"][pos]
                        or snapshot[segment_end - 1:segment_end] != b"\n"):
                    return None
                del segment
                data = snapshot[segment_end:]
                del snapshot
            else:
                data = snapshot
    except FileNotFoundError:
        return None
    except (OSError, TypeError, ValueError):
        return None
    if b"\r" in data:
        return None
    events: list[dict] = []
    # Serve fresh diagnostic dictionaries: callers own their response, so a
    # malformed row coming from the cached prefix must never alias the dict
    # stored in ``_after_seq_index`` (nor a previous response's dict). The
    # full reader returns independent dicts on every call; an indexed read
    # must too, or an in-process caller edit would rewrite the shared index
    # and change a later replay's diagnostics without any journal change.
    malformed = [dict(m) for m in idx["malformed"] if m["line"] <= line_no]
    off = start
    prefix_max = idx["maxes"][pos]
    for raw_b in data.split(b"\n"):
        line_no += 1
        line_end = off + len(raw_b) + 1
        complete = line_end <= start + len(data)
        extend = complete and line_end > idx["size"]
        raw = raw_b.decode("utf-8", errors="surrogateescape")
        if extend:
            # Continue the digest from the prior checkpoint through every new
            # byte, including blank/malformed rows and their newline. Checkpoints
            # retain one digest per complete stride; a later read can therefore
            # rehash only that bounded segment rather than the whole journal.
            idx["_segment_hash"].update(data[max(off, idx["size"]) - start:line_end - start])
        if raw.strip():
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                try:
                    seq = int(parsed.get("seq") or 0)
                except (TypeError, ValueError):
                    return None
                prefix_max = max(prefix_max, seq)
                if seq > threshold:
                    events.append(parsed)
                if extend:
                    idx["rows"] += 1
                    if idx["rows"] % _AFTER_SEQ_INDEX_STRIDE == 0:
                        idx["maxes"].append(prefix_max)
                        idx["offs"].append(line_end)
                        idx["sigs"].append(idx["_segment_hash"].digest())
                        idx["_segment_hash"] = hashlib.sha256()
                        idx["lines"].append(line_no)
            else:
                # The response's dict belongs to the caller; store a separate
                # copy in the index so neither side can mutate the other.
                entry = {"line": line_no, "raw": raw}
                malformed.append(entry)
                if extend:
                    idx["malformed"].append(dict(entry))
                    idx["malformed_bytes"] += len(raw_b) + _AFTER_SEQ_INDEX_MALFORMED_ENTRY_OVERHEAD
        if extend:
            idx["size"] = line_end
        off = line_end
    if archived is not None and os.path.lexists(archived):
        return None
    # This is the stat captured before scanning; later same-size rewrites with
    # a newer ctime invalidate above. A larger ordinary append may extend the
    # old checkpoints, so its newly observed ctime becomes the saved baseline.
    idx["ctime"] = st.st_ctime_ns
    with _after_seq_index_lock:
        # If a delete ran while we were parsing, our entry is stale: the file
        # may have been removed and re-created at the same path on a reused
        # inode. Drop it rather than publish a stale entry. Compare through the
        # SAME fence object we claimed — a delete bumps this fence in place, so
        # an older reader can never compare equal again.
        if _after_seq_delete_gen.get(key) is not fence or fence.generation != delete_gen_at_start:
            return events, malformed
        if idx["malformed_bytes"] > _AFTER_SEQ_INDEX_MAX_MALFORMED_BYTES:
            _after_seq_index.pop(key, None)
        else:
            _after_seq_index[key] = idx
            while len(_after_seq_index) > _AFTER_SEQ_INDEX_MAX_PATHS:
                evicted_key, _ = _after_seq_index.popitem(last=False)
                # An LRU-evicted path may retire its fence only when no reader
                # still publishes through it; the outer ``finally`` releases
                # this reader's own claim and retires then.
                _retire_after_seq_fence_if_idle(evicted_key)
    return events, malformed


def _parse_run_journal_event_id(raw: str | None) -> tuple[str | None, int | None]:
    raw = str(raw or "").strip()
    if not raw:
        return None, None
    if ":" in raw:
        run_id, tail = raw.rsplit(":", 1)
    else:
        run_id, tail = None, raw
    try:
        seq = max(0, int(tail))
    except (TypeError, ValueError):
        return run_id or None, None
    return run_id or None, seq


def _snapshot_args_take_budget(budget: dict[str, int], amount: int) -> int:
    remaining = max(0, int(budget.get("remaining") or 0))
    take = min(remaining, max(0, amount))
    budget["remaining"] = remaining - take
    return take


def _bound_snapshot_args_string(value: str, budget: dict[str, int]) -> str:
    max_chars = min(len(value), _SNAPSHOT_ARGS_MAX_STRING_CHARS)
    take = _snapshot_args_take_budget(budget, max_chars)
    out = value[:take]
    if take < len(value):
        suffix_take = _snapshot_args_take_budget(budget, len(_SNAPSHOT_ARGS_TRUNCATED_SUFFIX))
        out += _SNAPSHOT_ARGS_TRUNCATED_SUFFIX[:suffix_take]
    return out


def _bound_run_journal_snapshot_value(value: Any, budget: dict[str, int], depth: int) -> Any:
    if budget.get("remaining", 0) <= 0:
        return None
    if isinstance(value, str):
        return _bound_snapshot_args_string(value, budget)
    if isinstance(value, dict):
        if depth >= _SNAPSHOT_ARGS_MAX_DEPTH:
            return {}
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _SNAPSHOT_ARGS_MAX_ITEMS or budget.get("remaining", 0) <= 0:
                break
            bounded_key = _bound_snapshot_args_string(str(key), budget)
            if not bounded_key:
                continue
            out[bounded_key] = _bound_run_journal_snapshot_value(item, budget, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        if depth >= _SNAPSHOT_ARGS_MAX_DEPTH:
            return []
        return [
            _bound_run_journal_snapshot_value(item, budget, depth + 1)
            for item in value[:_SNAPSHOT_ARGS_MAX_ITEMS]
            if budget.get("remaining", 0) > 0
        ]
    if isinstance(value, (bool, int, float)) or value is None:
        try:
            _snapshot_args_take_budget(budget, len(json.dumps(value)))
        except (TypeError, ValueError):
            return None
        return value
    return _bound_snapshot_args_string(str(value), budget)


def bound_run_journal_snapshot_args(args: Any) -> Any:
    """Return recovery tool args with realistic values intact and pathological payloads bounded."""
    if args is None:
        return {}
    budget = {"remaining": _SNAPSHOT_ARGS_MAX_TOTAL_CHARS}
    return _bound_run_journal_snapshot_value(args, budget, 0)


def _terminal_state_for_event(event_name: str, payload) -> str | None:
    name = str(event_name or "")
    if name == "done" or name == "stream_end":
        if isinstance(payload, dict):
            explicit_state = str(payload.get("terminal_state") or "").strip().lower()
            if explicit_state in {"tool_limit_reached"}:
                return explicit_state
        return "completed"
    if name == "cancel":
        return "interrupted-by-user"
    if name in {"apperror", "error"}:
        err_type = str((payload or {}).get("type") or "").strip().lower() if isinstance(payload, dict) else ""
        if err_type == "tool_limit_reached":
            return "tool_limit_reached"
        if err_type in {"cancelled", "canceled"}:
            return "interrupted-by-user"
        if err_type == "interrupted":
            return "interrupted-by-crash"
        return "errored"
    return None


def _run_journal_fsync_mode() -> str:
    raw = os.environ.get(_FSYNC_MODE_ENV, _FSYNC_MODE_TERMINAL_ONLY)
    mode = str(raw or "").strip().lower()
    if mode in {_FSYNC_MODE_EAGER, _FSYNC_MODE_TERMINAL_ONLY}:
        return mode
    return _FSYNC_MODE_TERMINAL_ONLY


def _should_fsync_event(terminal_state: str | None) -> bool:
    if _run_journal_fsync_mode() == _FSYNC_MODE_EAGER:
        return True
    return bool(terminal_state)


def _fsync_parent_dir(path: Path) -> None:
    try:
        dir_fd = os.open(path.parent, getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def _event_created_at(event: dict, *, fallback: float = 0.0) -> float:
    try:
        return float(event.get("created_at") or fallback)
    except (TypeError, ValueError):
        return fallback


@contextlib.contextmanager
def _run_journal_file_bytes(path: Path):
    """Yield a binary reader for a run file: live ``.jsonl`` or archived ``.jsonl.gz``.

    A context manager because the archived branch opens a PINNED raw descriptor
    (:func:`_open_archive_entry`) and wraps it in ``gzip.GzipFile``: Python's
    ``GzipFile.close()`` deliberately does NOT close a caller-supplied
    ``fileobj`` (the caller may want to read further members), so wrapping
    without owning the raw handle would leave the descriptor's closure to
    refcount finalization — wrong on non-refcounting runtimes and fragile under
    constructor errors or abandonment. Both owners are therefore nested here
    explicitly, so the descriptor closes on normal return, on a replay-limit
    ``ValueError``, on corrupt-gzip ``OSError``, and on generator close.

    Raises FileNotFoundError when neither copy exists. The both-exist case is
    handled by the caller via :func:`_read_run_file_text` (it needs row-level
    merging); this opener is for streaming reads of a single copy. Archived
    copies are opened through pinned directory handles so a concurrent path
    swap cannot redirect the read outside the archive tree.
    """
    if path.suffix == ".gz" or path.name.endswith(".jsonl.gz"):
        raw = _open_archive_entry(path)
        if raw is None:
            raise FileNotFoundError(str(path))
        with raw:
            with gzip.GzipFile(fileobj=raw, mode="rb") as gz:
                yield gz
        return
    try:
        live = path.open("rb")
    except FileNotFoundError:
        archived = _archive_path_for(path)
        if archived is None:
            raise
        raw = _open_archive_entry(archived)
        if raw is None:
            # Preserve the "neither copy exists" contract of the live branch.
            raise FileNotFoundError(str(archived)) from None
        with raw:
            with gzip.GzipFile(fileobj=raw, mode="rb") as gz:
                yield gz
        return
    with live:
        yield live


def _iter_bounded_raw_jsonl_lines(path: Path, *, max_bytes: int, retained_bytes: int = 0):
    line_no = 0
    buffered = bytearray()
    total_bytes = int(retained_bytes)
    live_exists = path.exists()
    archived = _archive_path_for(path)
    if live_exists and archived is not None and archived.exists():
        # Crash-window / re-created-run case (both copies on disk): fall back to
        # the merged full text so the bounded iteration sees the union rather
        # than one copy's rows. Rare by construction — see `_read_run_file_text`.
        merged = _read_run_file_text(path)
        if merged is None:
            return
        for raw in _split_lines_newline_only(merged, keepends=True):
            # Reversible encode mirrors the lossless decode: lone surrogates
            # reproduce the ORIGINAL bytes so the replay path sees exactly what
            # is stored (and its strict per-row decode still fails closed).
            raw_bytes = raw.encode("utf-8", errors="surrogateescape")
            line_no += 1
            total_bytes += len(raw_bytes)
            if total_bytes > max_bytes:
                raise ValueError("replay_limit_bytes")
            yield line_no, raw_bytes, total_bytes
        return
    try:
        with _run_journal_file_bytes(path) as fh:
            while True:
                chunk = fh.read(_SESSION_REPLAY_READ_CHUNK_BYTES)
                if not chunk:
                    if buffered:
                        if total_bytes + len(buffered) > max_bytes:
                            raise ValueError("replay_limit_bytes")
                        line_no += 1
                        total_bytes += len(buffered)
                        yield line_no, bytes(buffered), total_bytes
                    return
                start = 0
                while start < len(chunk):
                    newline = chunk.find(b"\n", start)
                    if newline == -1:
                        buffered.extend(chunk[start:])
                        if total_bytes + len(buffered) > max_bytes:
                            raise ValueError("replay_limit_bytes")
                        break
                    buffered.extend(chunk[start : newline + 1])
                    if total_bytes + len(buffered) > max_bytes:
                        raise ValueError("replay_limit_bytes")
                    line_no += 1
                    total_bytes += len(buffered)
                    yield line_no, bytes(buffered), total_bytes
                    buffered.clear()
                    start = newline + 1
    except FileNotFoundError:
        return


def append_run_event(
    session_id: str,
    run_id: str,
    event_name: str,
    payload=None,
    *,
    session_dir: Path | None = None,
    seq: int | None = None,
    created_at: float | None = None,
) -> dict:
    """Append one durable run event and fsync it according to the journal policy."""
    path = _run_path(session_id, run_id, session_dir=session_dir)
    payload = payload if payload is not None else {}
    event_name = str(event_name or "").strip()
    if not event_name:
        raise ValueError("event_name is required")
    with _lock_for(path):
        key = str(path)
        with _SEQ_CACHE_LOCK:
            cached_next = _SEQ_CACHE.get(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        created_file = not path.exists()
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_RDWR, 0o600)
        try:
            with _journal_process_lock(fd, path, reopen=True) as fd:
                # Inspect the same inode that will receive the write. Only a cold
                # cache seeds/repairs from disk; ordinary appends stay O(1).
                signature = _held_journal_signature(fd)
                size = signature[2]
                # Fold the archive's identity/generation into the cache key: a
                # cached next seq is a union derivation (archived prefix + live
                # suffix), so an archive change — damage, replacement, prune, or
                # creation — beside an untouched live file must force the cold
                # path and re-run the canonical archive-prefix authority. None =
                # archive state unknown: never trust a cached acknowledgement
                # (fail closed).
                archive_signature = _archive_cache_signature(path)
                cache_signature = (
                    None if archive_signature is None else signature + archive_signature
                )
                with _SEQ_CACHE_LOCK:
                    if cache_signature is None or _SEQ_CACHE_SIGNATURES.get(key) != cache_signature:
                        cached_next = None
                if cached_next is None:
                    with os.fdopen(os.dup(fd), "rb") as fh:
                        fh.seek(0)
                        next_seq, repair_size, add_newline = _prepare_journal_append(
                            fh, str(session_id), str(run_id), size, path=path,
                        )
                else:
                    next_seq, repair_size, add_newline = cached_next, size, False
                assigned_seq = int(seq) if seq is not None else next_seq
                terminal_state = _terminal_state_for_event(event_name, payload)
                event = {
                    "version": 2,
                    "event_id": f"{run_id}:{assigned_seq}",
                    "seq": assigned_seq,
                    "run_id": str(run_id),
                    "session_id": str(session_id),
                    "event": event_name,
                    "type": event_name,
                    "created_at": float(created_at if created_at is not None else time.time()),
                    "terminal": bool(terminal_state),
                    "terminal_state": terminal_state,
                    "payload": payload,
                }
                # Encode before mutating the file or publishing a sequence. JSON's
                # ASCII escapes preserve lone provider surrogates without losing a
                # row or replacing content; normal Unicode stays readable on disk.
                line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
                try:
                    encoded = line.encode("utf-8")
                except UnicodeEncodeError:
                    encoded = (json.dumps(event, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
                if add_newline:
                    encoded = b"\n" + encoded
                try:
                    if repair_size != size:
                        os.ftruncate(fd, repair_size)
                    remaining = memoryview(encoded)
                    while remaining:
                        written = os.write(fd, remaining)
                        if written <= 0:
                            raise OSError("run journal write made no progress")
                        remaining = remaining[written:]
                    if _should_fsync_event(terminal_state):
                        os.fsync(fd)
                except BaseException:
                    # No buffered close can flush a partial row after this rollback.
                    # Even if rollback itself fails, evict the cache so a later
                    # append must inspect/repair the actual file before proceeding.
                    with _SEQ_CACHE_LOCK:
                        _SEQ_CACHE.pop(key, None)
                        _SEQ_CACHE_SIGNATURES.pop(key, None)
                    _discard_cached_summary(path)
                    os.ftruncate(fd, repair_size)
                    raise
                with _SEQ_CACHE_LOCK:
                    _SEQ_CACHE[key] = max(next_seq, assigned_seq + 1)
                    if archive_signature is None:
                        # Archive state could not be established at entry: a
                        # live-only signature would let a later append trust an
                        # acknowledgement this pass could not derive. Drop the
                        # entry — the next append must re-derive from disk.
                        _SEQ_CACHE_SIGNATURES.pop(key, None)
                    else:
                        # Live identity post-write (matches the next append's
                        # pre-write stat) + the archive identity this pass
                        # actually derived from. A change to either misses.
                        _SEQ_CACHE_SIGNATURES[key] = (
                            _held_journal_signature(fd) + archive_signature
                        )
                _discard_cached_summary(path)
        finally:
            os.close(fd)
        if created_file:
            _fsync_parent_dir(path)
        return event


class RunJournalWriter:
    """Stateful writer for one WebUI stream/run."""

    def __init__(self, session_id: str, run_id: str, *, session_dir: Path | None = None):
        self.session_id = _validate_id(session_id, "session_id")
        self.run_id = _validate_id(run_id, "run_id")
        self.session_dir = Path(session_dir) if session_dir is not None else None

    def append_sse_event(self, event_name: str, payload=None) -> dict | None:
        # Live-UI-only telemetry (metering) has no recovery value in the journal:
        # nothing reads those rows back for recovery, and journaling them at ~10 Hz
        # on marathon runs balloons the durable file (12+ MB of a single 18 MB run
        # was metering). Skip the write entirely and return None so callers'
        # journal-id plumbing (``(journaled or {}).get("event_id")``) is untouched.
        # Not reserving a seq keeps the remaining journaled seqs contiguous, which
        # the offline-gap coverage and replay-cursor contiguity checks rely on.
        if str(event_name or "").strip() in REPLAY_SKIPPED_SSE_EVENTS:
            return None
        # Allocate the sequence inside the same per-path transaction that writes
        # the row. Reserving here, then releasing the lock before append, lets a
        # concurrent writer put a higher sequence on disk first.
        return append_run_event(
            self.session_id,
            self.run_id,
            event_name,
            payload or {},
            session_dir=self.session_dir,
        )


# Blocking prompt-tool names whose journal rows are settled by a later
# ``tool_complete`` row for the same tool. ``clarify`` is a blocking tool call:
# the tool's completion row (user answered, timed out, or was cancelled)
# terminates that prompt's lifecycle, so replaying the prompt row after the
# settle point only resurrects a dead card. ``approval`` is deliberately NOT
# listed: approvals are a queue (``pending_count`` > 1 is a real shape) and a
# single name-level settle row cannot prove every queued prompt resolved.
REPLAY_PROMPT_TOOL_NAMES = frozenset({"clarify"})
# Prompt row names that participate in replay filtering at all. ``approval``
# rows carry no tool name (they are notification-queue events, not tool
# calls), so the prompt-row gate keys on the SSE event name directly.
# ``approval`` is settled ONLY by the run's terminal row: approvals are a
# queue (#527, pending_count > 1) and the respond path writes no journal row,
# so no per-entry settle evidence exists.
REPLAY_PROMPT_EVENT_NAMES = frozenset({"clarify", "approval"})


def settled_prompt_events(events) -> set[tuple[str, int]]:
    """Return ``(run_id, seq)`` keys for prompt-settling journal rows.

    A row settles a prompt when it is a ``tool_complete`` whose payload names a
    blocking prompt tool (see ``REPLAY_PROMPT_TOOL_NAMES``) — the tool call that
    asked the question has finished, whether by answer, timeout, or cancel.
    Malformed rows are skipped (they contribute no evidence), never raise.
    """
    settled: set[tuple[str, int]] = set()
    for event in events or []:
        if not isinstance(event, dict):
            continue
        name = str(event.get("event") or event.get("type") or "")
        if name != "tool_complete":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if str(payload.get("name") or "") not in REPLAY_PROMPT_TOOL_NAMES:
            continue
        try:
            seq = int(event.get("seq") or 0)
        except (TypeError, ValueError):
            continue
        if seq <= 0:
            continue
        run_id = str(event.get("run_id") or "") or _run_id_from_event_id(
            event.get("event_id")
        )
        settled.add((run_id, seq))
    return settled


def terminal_settled_prompt_events(events) -> dict[tuple[str, int], int]:
    """Return ``{(run_id, prompt_seq): terminal_seq}`` for prompt rows proven
    dead by their run's terminal row.

    Approvals cannot be settled per-entry: the respond path runs on the HTTP
    thread and writes no journal row (verified against a real resolved
    approval: the next row after ``approval`` was the tool's own
    ``tool_complete``), and parallel approvals (#527) make any
    tool-complete-to-approval pairing unsound. What IS sound is the run's
    terminal row: once the run is done/cancelled/errored, no tool can still be
    blocking on a prompt, so every prompt row BEFORE the first terminal row
    of the same run is dead. Prompt rows AFTER the terminal row (late
    notifications) stay visible. Only rows carrying ``terminal: true`` count
    as evidence; malformed rows contribute nothing (fail open).
    """
    settled: dict[tuple[str, int], int] = {}
    pending: dict[str, list[tuple[int, str]]] = {}
    for event in events or []:
        if not isinstance(event, dict):
            continue
        name = str(event.get("event") or event.get("type") or "")
        try:
            seq = int(event.get("seq") or 0)
        except (TypeError, ValueError):
            continue
        run_id = str(event.get("run_id") or "") or _run_id_from_event_id(
            event.get("event_id")
        )
        if name in TERMINAL_SSE_EVENTS and event.get("terminal") is True and seq > 0:
            # Every prompt row seen so far in this run (seq < terminal seq)
            # is now settled at this terminal seq.
            for prompt_seq, _n in pending.get(run_id) or []:
                key = (run_id, prompt_seq)
                if key not in settled:
                    settled[key] = seq
            pending[run_id] = []
        elif name in REPLAY_PROMPT_EVENT_NAMES and seq > 0:
            pending.setdefault(run_id, []).append((seq, name))
    return settled


def journal_replay_prompt_visible(
    event, settled_prompts, terminal_settled=None
) -> bool:
    """Return True when a prompt row (clarify/approval) should still be replayed.

    Two independent settle proofs, both scoped to the SAME run (journal seqs
    are causal within a run; session replay aggregates several runs whose seqs
    are not comparable):

    * ``settled_prompts`` — ``tool_complete`` rows for blocking prompt TOOLS
      (clarify). A completed clarify tool call proves that prompt dead.
      Kind-scoped: this evidence is consulted ONLY for clarify-kind rows —
      it never settles an approval (whose lifecycle it says nothing about).
    * ``terminal_settled`` — the run's terminal row (done/cancel/apperror/
      error/stream_end with ``terminal: true``). Nothing can still be
      blocking once the run ended, so every prompt row before it is dead.
      This is the ONLY sound proof for approval rows (queue semantics, no
      per-entry journal evidence on resolve).

    A prompt with no settle evidence stays visible: a reconnecting tab must
    still be able to answer it. Fails open on malformed input (visible).
    """
    if not isinstance(event, dict):
        return True
    name = str(event.get("event") or event.get("type") or "")
    if name not in REPLAY_PROMPT_EVENT_NAMES:
        return True
    try:
        seq = int(event.get("seq") or 0)
    except (TypeError, ValueError):
        return True
    if seq <= 0:
        return True
    run_id = str(event.get("run_id") or "") or _run_id_from_event_id(
        event.get("event_id")
    )
    # Kind-scoped: ``settled_prompts`` holds ``tool_complete`` rows for
    # blocking prompt TOOLS (clarify). That evidence proves only a clarify
    # lifecycle ended — it says nothing about an approval entry, so an
    # approval must never consult it. A mixed journal (pending approval +
    # completed clarify in the same run) would otherwise drop the still
    # answerable approval card; approvals settle ONLY via the same-run
    # terminal proof below.
    if name in REPLAY_PROMPT_TOOL_NAMES:
        for settle_run, settle_seq in settled_prompts or ():
            if settle_run == run_id and settle_seq >= seq:
                return False
    if terminal_settled is not None:
        terminal_seq = terminal_settled.get((run_id, seq))
        if terminal_seq is not None:
            return False
    return True


def _run_id_from_event_id(event_id) -> str:
    """Extract the run id from ``<run_id>:<seq>``; empty string when unusable."""
    raw = str(event_id or "")
    if not raw or ":" not in raw:
        return ""
    return raw.rsplit(":", 1)[0]


def journal_replay_visible(event) -> bool:
    """Return True when a journal row should be streamed to a reconnecting tab.

    Live-UI-only telemetry rows (see ``REPLAY_SKIPPED_SSE_EVENTS``) carry no
    recovery value — replaying a metering backlog only re-paints a stale TPS
    number while multiplying the reconnect burst size. Writers no longer journal
    them, but legacy journals may already contain them, so the replay emit sites
    filter through this predicate. Non-dict rows are passed through (visible) so
    an unexpected shape can never silently swallow user-visible output.
    """
    if not isinstance(event, dict):
        return True
    name = str(event.get("event") or event.get("type") or "")
    return name not in REPLAY_SKIPPED_SSE_EVENTS


def _scan_validated_journal(
    lines, session_id: str, run_id: str, *, writer_seed: bool = False,
    keep_prefix_on_error: bool = False,
) -> tuple[list[dict], list[dict], int]:
    """Validate rows; return the last complete prefix byte offset for tail repair.

    ``keep_prefix_on_error`` swaps the all-or-nothing failure shape for callers
    that must know how far a stream validated before it failed (archive
    sequence authority): the canonically-valid prefix is returned alongside
    the fatal reason instead of being discarded.
    """
    events: list[dict] = []
    line_no = 0
    prefix_bytes = 0
    last_seq = 0
    gapless_started = False
    try:
        for current_line, raw in enumerate(lines, start=1):
            line_no = current_line
            if not raw.strip():
                prefix_bytes += len(raw)
                continue
            try:
                event = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                torn_utf8 = (
                    isinstance(exc, UnicodeDecodeError)
                    and exc.reason == "unexpected end of data"
                    and exc.end == len(raw)
                )
                if not raw.endswith(b"\n") and (isinstance(exc, json.JSONDecodeError) or torn_utf8):
                    return events, [{"line": line_no, "reason": "recovery_torn_tail"}], prefix_bytes
                raise ValueError("recovery_malformed_row") from exc
            seq = event.get("seq") if isinstance(event, dict) else None
            # Version1 (or absent version) was written by the legacy producer,
            # which consumed sequences on failed writes. Preserve increasing
            # legacy cursor IDs; version2 declares gapless publication. Once
            # upgraded, a run cannot downgrade its validation contract.
            version = event.get('version', 1) if isinstance(event, dict) else None
            if type(version) is not int or version not in (1, 2) or (gapless_started and version != 2):
                raise ValueError('recovery_protocol_version')
            gapless_started = gapless_started or version == 2
            sequence_valid = (type(seq) is int and seq > last_seq and (
                writer_seed or version == 1 or seq == last_seq + 1
            ))
            if not isinstance(event, dict) or (
                not sequence_valid
                or event.get("event_id") != f"{run_id}:{seq}"
                or event.get("run_id") != run_id
                or event.get("session_id") != session_id
            ):
                raise ValueError("recovery_identity_or_sequence")
            name = event.get("event")
            if not isinstance(name, str) or not name or event.get("type", name) != name:
                raise ValueError("recovery_event_type")
            terminal_state = _terminal_state_for_event(name, event.get("payload"))
            if (event.get("terminal") is not bool(terminal_state)
                    or event.get("terminal_state") != terminal_state):
                raise ValueError("recovery_terminal_identity")
            events.append(event)
            last_seq = seq
            prefix_bytes += len(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        if keep_prefix_on_error:
            return events, [{"line": line_no, "reason": str(exc)}], prefix_bytes
        return [], [{"line": line_no, "reason": str(exc)}], 0
    return events, [], prefix_bytes


def _resolve_claim_hidden_archive(path: Path, archived: Path, *, holding: bool) -> bool:
    """True iff a canonical archive for ``path`` is PRESENT after claim recovery.

    Three-state ``lstat`` first: present / absent / unknown (unknown refuses —
    the module rule is that only a confirmed absence may permit a lenient
    step). On absence, a matching crash-left prune claim is recognized as
    RETAINED HISTORY: the only way an archive entry leaves its canonical name
    is a prune claiming it (``.{name}.prune-claim.{pid}``), and only a crash
    leaves the claim behind. Treating canonical-absence as "no archive" let a
    continuing writer restart at seq 1 while the run's real history sat under
    the claim; when the sweep later restored it, readers union archive+live by
    seq and masked every acknowledged row at or below the restored maximum.

    Restoration runs under the shared archive authority and never outside it:
    a LIVE prune holds that lock across [claim -> unlink], so a claim visible
    while holding is always crash debris — and an authority that cannot be
    held refuses rather than acknowledge into hidden history.
    """
    try:
        os.lstat(archived)
        return True
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise ValueError("archive_sequence_unavailable") from exc
    try:
        names = os.listdir(archived.parent)
    except FileNotFoundError:
        # The archive directory itself is gone: nothing can be retained
        # under a claim, so an absent canonical is provably "no archive".
        return False
    except OSError as exc:
        raise ValueError("archive_sequence_unavailable") from exc
    claims = []
    for name in names:
        m = _ARCHIVE_CLAIM_RE.fullmatch(name)
        if m is not None and m.group("original") == archived.name:
            claims.append(name)
    if not claims:
        return False
    if not holding:
        # History may sit under a claim this append cannot restore under the
        # shared authority: refuse rather than restart at 1 into a union that
        # will mask the acknowledged rows when the claim is restored.
        raise ValueError("archive_sequence_unavailable")
    dir_fd = _open_archive_session_dir_pinned(path)
    if dir_fd is None:
        raise ValueError("archive_sequence_unavailable")
    try:
        # Newest generation first: `_restore_prune_claim` links a claim back
        # under the canonical name and drops later restores as redundant
        # (link fails closed on EEXIST) — an archive only ever grows, so the
        # newest bytes must win the name.
        aged: list[tuple[float, str]] = []
        for name in claims:
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                aged.append((float(st.st_mtime), name))
        for _mtime, name in sorted(aged, reverse=True):
            _restore_prune_claim(name, archived.name, dir_fd)
        try:
            os.stat(archived.name, dir_fd=dir_fd, follow_symlinks=False)
            return True
        except FileNotFoundError:
            # Restore could not publish the entry (left in place; the sweep
            # retries): the retained history is still hidden -> refuse.
            raise ValueError("archive_sequence_unavailable") from None
        except OSError as exc:
            raise ValueError("archive_sequence_unavailable") from exc
    finally:
        os.close(dir_fd)


def _archived_next_seq(path: Path | None) -> int:
    """Next seq after the archived copy of ``path`` (#7613).

    Returns 1 only when there is provably NO archive to continue from. When an
    archive exists but its last sequence cannot be established — corrupt,
    unreadable, unpinnable, or carrying no row that may claim a sequence for
    THIS run — this refuses with ``archive_sequence_unavailable`` instead of
    restarting at 1: readers union archive + live by seq and drop live rows at
    or below the archived maximum, so a restarted sequence would be written to
    disk but never read, masking the stored history.

    The whole read runs under ``_archive_run_authority`` — the same cross-process
    authority the finite-TTL prune holds across [live-absence re-check ->
    delete]. A suffix can therefore never commit from a prefix that is then
    deleted (or vice versa): the writer either seeds before the prune's step
    (its live file exists, so the re-check keeps the archive) or after the
    delete (nothing left to split from). Only the canonically-valid prefix
    (``_scan_archive_prefix`` — the scanner's own contract) seeds; any failure
    past it refuses, and a tolerated uncommitted torn tail does not
    invalidate the prefix before it.

    Canonical-absence itself is resolved under the authority first: a
    crash-left prune claim hides the entry under its claim name, so "no
    canonical file" only means "no archive" after the claim scan (see
    ``_resolve_claim_hidden_archive``) — which restores matching claims or
    refuses. Restarting at 1 beside restored history is exactly the
    acknowledged-then-masked failure this closes.
    """
    archived = _archive_path_for(path) if path is not None else None
    if archived is None:
        return 1
    with _archive_run_authority(path) as holding:
        # lstat (no symlink follow) gives a true three-state: present / absent /
        # unknown. `Path.exists()` collapses permission errors into "absent",
        # which would let an unreadable archive restart the sequence at 1.
        if not _resolve_claim_hidden_archive(path, archived, holding=holding):
            return 1
        if _prune_authority_possible() and not holding:
            # An archive entry exists and this platform can prune: seeding
            # without the shared authority could read a prefix the prune is
            # about to delete. Refuse rather than risk a split (see docstring).
            raise ValueError("archive_sequence_unavailable")
        text = _read_gz_text(archived)
        if text is None:
            # The entry resolved above; a failed read is a corrupt/unpinnable
            # copy, or one that vanished through interference. Re-resolve
            # once — a vanished entry may again be sitting under a claim, and
            # "genuinely gone" still needs the claim scan before seq 1.
            if not _resolve_claim_hidden_archive(path, archived, holding=holding):
                return 1
            text = _read_gz_text(archived)
            if text is None:
                raise ValueError("archive_sequence_unavailable") from None
        session_id, run_id = path.parent.name, path.stem
        events, fatal = _scan_archive_prefix(text or "", session_id, run_id)
        if fatal is not None:
            # The stored bytes fail the scanner's own contract past the valid
            # prefix (identity, ordering/gapless rules — including the
            # version2→version1 downgrade refusal — event/type agreement, or
            # terminal metadata). No reader can recover a union built on top
            # of them, so an acknowledged append would be unrecoverable:
            # refuse rather than write into a run nothing can read back.
            raise ValueError("archive_sequence_unavailable")
        if not events:
            # A READABLE archive yielded no canonically valid row: empty,
            # every row malformed, or rows naming another run / protocol. The
            # stored bytes are real but their last seq cannot be established,
            # so refuse rather than restart at 1 and mask them — the same
            # fail-closed rule as the unreadable case above.
            raise ValueError("archive_sequence_unavailable")
        return int(events[-1]["seq"]) + 1


def _prepare_journal_append(
    lines, session_id: str, run_id: str, size: int, *, path: Path | None = None,
) -> tuple[int, int, bool]:
    """Plan first-process tail repair and reseeding before any bytes are changed.

    The seed is derived from the UNION contract readers apply — archived prefix
    plus live continuity — not from whichever copy happens to have rows: the
    canonical archive-prefix authority (``_archived_next_seq``) is consulted on
    EVERY append that can see an archive, even when the live scan already
    produced rows. A damaged or unreadable archive refuses HERE — before the
    truncate/write below — because a row acknowledged beside it lands in a
    union no reader can recover (live rows alone do not start at seq 1, so
    validated recovery stays empty). A healthy archive yields its next seq so a
    re-created suffix continues the union; a tolerated uncommitted torn tail
    (archive or live) does not refuse; and 1 is returned only when there is
    provably no archive.
    """
    events, malformed, prefix_bytes = _scan_validated_journal(
        lines, session_id, run_id, writer_seed=True,
    )
    if malformed and malformed[0]["reason"] != "recovery_torn_tail":
        raise ValueError(malformed[0]["reason"])
    archived_next = _archived_next_seq(path)
    if events:
        next_seq = max(int(events[-1]["seq"]) + 1, archived_next)
    else:
        next_seq = archived_next
    if malformed:
        return next_seq, prefix_bytes, False
    if size:
        lines.seek(-1, os.SEEK_END)
        return next_seq, size, lines.read(1) != b"\n"
    return next_seq, size, False


def _read_validated_recovery_events(
    path: Path, session_id: str, run_id: str,
) -> tuple[list[dict], list[dict]]:
    """Validate a complete durable run, tolerating an uncommitted torn EOF tail."""
    try:
        # Client replay caps are not durable-recovery limits. Read incrementally
        # without splitting lines or dropping a valid run's terminal snapshot.
        # Recovery must not observe a complete terminal row between write and
        # a failed fsync/rollback in this process. Writer seeding calls the
        # scanner directly while holding this same lock, avoiding reentrancy.
        # Open first so an absent journal cannot retain a reader-only registry
        # lock that deletion (no directory to remove) cannot evict. Do not read
        # any bytes until the existing-file append transaction has settled.
        with path.open("rb") as lines, _lock_for(path):
            with _journal_process_lock(lines.fileno(), path, shared=True):
                archived = _archive_path_for(path)
                archive_text = _read_gz_text(archived) if archived is not None and archived.exists() else None
                if archive_text:
                    # Both copies exist (#7613 crash window, or a run appended
                    # to after archival): validate the UNION in journal order —
                    # the live file alone is a suffix whose seqs do not start
                    # at 1 and would fail contiguity.
                    live_text = lines.read().decode("utf-8", errors="surrogateescape")
                    merged = _merge_archive_and_live_text(archive_text, live_text, path=path)
                    lines = io.BytesIO(merged.encode("utf-8", errors="surrogateescape"))
                events, malformed, _prefix_bytes = _scan_validated_journal(lines, session_id, run_id)
                return events, malformed
    except FileNotFoundError:
        pass
    # Archived (#7613): the live file is gone, the compressed copy is the run.
    archived = _archive_path_for(path)
    archive_text = _read_gz_text(archived) if archived is not None else None
    if not archive_text:
        return [], []
    events, malformed, _prefix_bytes = _scan_validated_journal(
        io.BytesIO(archive_text.encode("utf-8", errors="surrogateescape")), session_id, run_id,
    )
    return events, malformed


def read_run_events(
    session_id: str,
    run_id: str,
    *,
    after_seq: int | None = None,
    max_seq: int | None = None,
    session_dir: Path | None = None,
    validated_recovery: bool = False,
) -> dict:
    path = _run_path(session_id, run_id, session_dir=session_dir)
    if validated_recovery:
        events, malformed = _read_validated_recovery_events(path, str(session_id), str(run_id))
    else:
        indexed = _read_jsonl_after_seq_indexed(path, after_seq) if after_seq is not None else None
        events, malformed = indexed if indexed is not None else _read_jsonl(path)
    if after_seq is not None:
        events = [event for event in events if int(event.get("seq") or 0) > int(after_seq)]
    if max_seq is not None:
        events = [event for event in events if int(event.get("seq") or 0) <= int(max_seq)]
    return {
        "session_id": str(session_id),
        "run_id": str(run_id),
        "events": events,
        "malformed": malformed,
    }


def select_authoritative_terminal_event(events: Iterable[dict]) -> dict | None:
    """Return the terminal event that owns the run's settled outcome.

    ``stream_end`` is transport closure, so a preceding semantic terminal event
    (done, cancel, or error) remains authoritative. Among semantic terminal
    events, the latest journal row wins.
    """
    terminal_events = [
        event
        for event in events
        if isinstance(event, dict) and event.get("terminal")
    ]
    return next(
        (
            event
            for event in reversed(terminal_events)
            if event.get("event") != "stream_end"
        ),
        terminal_events[-1] if terminal_events else None,
    )


def runtime_model_from_events(session_id: str, stream_id: str, events: Iterable[dict]) -> dict | None:
    """Project only observed serving identity for this journal owner.

    A fallback warning or malformed later observation invalidates old evidence;
    the configured selection and free-text status never supply serving identity.
    """
    observed = None
    for event in events:
        if not isinstance(event, dict) or event.get("session_id") != session_id or event.get("run_id") != stream_id:
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            if event.get("event") == "runtime_model":
                observed = None
            continue
        if event.get("event") == "warning" and payload.get("type") == "fallback":
            observed = None
        elif event.get("event") == "runtime_model":
            observed = None
            if (payload.get("session_id") != session_id or payload.get("stream_id") != stream_id
                or not isinstance(payload.get("model"), str) or not payload["model"].strip()
                or not isinstance(payload.get("fallback_active"), bool)
                or payload.get("phase") not in ("observed_output", "route_observed")):
                continue
            observed = {key: payload[key] for key in (
                "session_id", "stream_id", "model", "fallback_active", "phase")}
            if isinstance(payload.get("provider"), str) and payload["provider"].strip():
                observed["provider"] = payload["provider"]
    return observed


def _summary_from_events(session_id: str, run_id: str, events: Iterable[dict]) -> dict:
    ordered = [event for event in events if isinstance(event, dict)]
    last = ordered[-1] if ordered else None
    terminal = select_authoritative_terminal_event(ordered)
    status = terminal.get("terminal_state") if terminal else ("running" if ordered else "unknown")
    return {
        "session_id": str(session_id),
        "run_id": str(run_id),
        "stream_id": str(run_id),
        "event_count": len(ordered),
        "last_seq": int((last or {}).get("seq") or 0),
        "last_event_id": (last or {}).get("event_id"),
        "terminal": bool(terminal),
        "terminal_state": status,
        "last_event": (last or {}).get("event"),
        "runtime_model": runtime_model_from_events(session_id, run_id, ordered),
    }


def latest_run_summary(session_id: str, run_id: str, *, session_dir: Path | None = None) -> dict:
    path = _run_path(session_id, run_id, session_dir=session_dir)
    cached = _get_cached_summary(path)
    if cached is not None:
        return cached
    pre_read_signature = _summary_cache_signature(path)
    events, _malformed = _read_jsonl(path)
    summary = _summary_from_events(session_id, run_id, events)
    _cache_summary(path, summary, expected_signature=pre_read_signature)
    return summary


def session_journal_fingerprint(session_id: str, *, session_dir: Path | None = None) -> tuple[int, float, int]:
    """Cheap, bounded fingerprint of a session's run journal: (file_count, max_mtime, total_size).

    Reads only directory + per-file stat metadata (never parses journal bodies), so it stays
    O(runs) and cannot be tipped over by a large ``done`` row. Used to detect that the journal
    advanced during an idle live-subscribe wait — a run that starts AND finishes inside a single
    keepalive tick leaves the journal changed but never materializes a live in-memory stream, so a
    no-cursor idle subscriber would otherwise miss it until a manual refresh. Returns (0, 0.0, 0)
    when the session has no journal yet. Invalid ids resolve to the empty fingerprint rather than
    raising so callers can probe unconditionally.
    """
    try:
        sid = _validate_id(session_id, "session_id")
    except ValueError:
        return (0, 0.0, 0)
    root = Path(session_dir) if session_dir is not None else _default_session_dir()
    session_root = root / RUN_JOURNAL_DIR_NAME / sid
    if not session_root.exists():
        return (0, 0.0, 0)
    count = 0
    max_mtime = 0.0
    total_size = 0
    for path in session_root.glob("*.jsonl"):
        try:
            st = path.stat()
        except OSError:
            continue
        count += 1
        total_size += st.st_size
        if st.st_mtime > max_mtime:
            max_mtime = st.st_mtime
    return (count, max_mtime, total_size)


def _archive_contained_session_dirs(archive_root: Path) -> list[Path]:
    """Archive session dirs that provably stay inside the archive root.

    Mirrors the live sweep's containment discipline: a session directory that is
    a symlink (or resolves outside the archive root) is never trusted, so a
    swapped pathname cannot make repository readers serve an external file as
    journal data.
    """
    try:
        if not archive_root.is_dir() or archive_root.is_symlink():
            return []
        root_real = os.path.realpath(archive_root)
        out: list[Path] = []
        for entry in sorted(archive_root.iterdir()):
            if not _SAFE_ID_RE.fullmatch(entry.name):
                continue
            if entry.is_symlink() or not entry.is_dir():
                continue
            try:
                resolved = os.path.realpath(entry)
            except OSError:
                continue
            if resolved != root_real and not resolved.startswith(root_real + os.sep):
                continue
            out.append(entry)
        return out
    except OSError:
        return []


def _glob_archived_run_paths(journal_root: Path, run_id: str) -> list[Path]:
    """Archived ``<rid>.jsonl.gz`` paths for a run id, as archive-dir Paths.

    Only session directories that pass :func:`_archive_contained_session_dirs`
    are searched, and the returned path is re-checked to be inside the archive
    root — archived reads fail closed rather than following a symlinked
    directory out of the journal tree.
    """
    archive_root = journal_root.parent / RUN_JOURNAL_ARCHIVE_DIR_NAME
    out: list[Path] = []
    for session_dir in _archive_contained_session_dirs(archive_root):
        candidate = session_dir / f"{run_id}.jsonl.gz"
        try:
            if candidate.is_symlink() or not candidate.is_file():
                continue
        except OSError:
            continue
        out.append(candidate)
    return sorted(out)


def _resolve_run_file(run_id: str, root: Path) -> tuple[str, Path] | None:
    """Locate one run's journal file, reusing the last resolution while it lives.

    ``glob("*/{run_id}.jsonl")`` walks every session directory under the journal
    root on every call (~7 ms with 645 directories) and both ``find_run_file``
    and ``find_run_summary`` sit on per-poll paths. A journal's path is stable for
    its lifetime, so hold ``(session_id, path)`` and revalidate with a single
    ``stat``. If the file vanished (journal deleted) drop the entry and fall back
    to the glob, so a removed-then-recreated run still resolves.
    """
    cache_key = (str(root), run_id)
    with _RUN_PATH_CACHE_LOCK:
        cached = _RUN_PATH_CACHE.get(cache_key)
        if cached is not None:
            _RUN_PATH_CACHE.move_to_end(cache_key)
    if cached is not None:
        session_id, cached_path = cached
        path = Path(cached_path)
        try:
            path.stat()
        except OSError:
            # The journal is gone: resolve from scratch so a re-created run wins.
            with _RUN_PATH_CACHE_LOCK:
                _RUN_PATH_CACHE.pop(cache_key, None)
        else:
            return session_id, path
    journal_root = root / RUN_JOURNAL_DIR_NAME
    for path in journal_root.glob(f"*/{run_id}.jsonl"):
        session_id = path.parent.name
        with _RUN_PATH_CACHE_LOCK:
            _RUN_PATH_CACHE[cache_key] = (session_id, str(path))
            _RUN_PATH_CACHE.move_to_end(cache_key)
            while len(_RUN_PATH_CACHE) > _RUN_PATH_CACHE_MAX_ENTRIES:
                _RUN_PATH_CACHE.popitem(last=False)
        return session_id, path
    return None


def find_run_summary(run_id: str, *, session_dir: Path | None = None) -> dict | None:
    rid = _validate_id(run_id, "run_id")
    root = Path(session_dir) if session_dir is not None else _default_session_dir()
    resolved = _resolve_run_file(rid, root)
    if resolved is not None:
        session_id, path = resolved
        summary = _get_cached_summary(path)
        if summary is None:
            pre_read_signature = _summary_cache_signature(path)
            events, _malformed = _read_jsonl(path)
            summary = _summary_from_events(session_id, rid, events)
            _cache_summary(path, summary, expected_signature=pre_read_signature)
        summary["path"] = str(path)
        return summary
    # No live journal: fall back to the archived copies (#7613) — a long-idle
    # run's rows are compressed, and every reader must still find them.
    journal_root = root / RUN_JOURNAL_DIR_NAME
    for path in _glob_archived_run_paths(journal_root, rid):
        session_id = path.parent.name
        summary = _get_cached_summary(path)
        if summary is None:
            pre_read_signature = _summary_cache_signature(path)
            events, _malformed = _read_jsonl(path)
            summary = _summary_from_events(session_id, rid, events)
            _cache_summary(path, summary, expected_signature=pre_read_signature)
        summary["path"] = str(path)
        return summary
    return None


def find_run_file(run_id: str, *, session_dir: Path | None = None) -> tuple[str, Path] | None:
    """Locate a run journal file by run id WITHOUT parsing its body.

    Hot callers that immediately read the full journal (the live-snapshot
    rebuild) must not pay :func:`find_run_summary`'s full-file parse first:
    on a long live run the file holds tens of thousands of rows and parsing
    it twice per rebuild dominated the snapshot cost. Returns
    ``(session_id, path)`` for the first match, or ``None`` when the run id
    is invalid or no journal exists. Archived copies (#7613) return the LIVE
    path they would occupy, so callers keep one addressing scheme and the
    read helpers resolve archive fallback themselves.
    """
    try:
        rid = _validate_id(run_id, "run_id")
    except ValueError:
        return None
    root = Path(session_dir) if session_dir is not None else _default_session_dir()
    resolved = _resolve_run_file(rid, root)
    if resolved is not None:
        return resolved
    journal_root = root / RUN_JOURNAL_DIR_NAME
    for archived in _glob_archived_run_paths(journal_root, rid):
        live_path = journal_root / archived.parent.name / f"{rid}.jsonl"
        return archived.parent.name, live_path
    return None


def _session_run_paths(root: Path, sid: str, session_root: Path) -> list[Path]:
    """Every run file for a session (live + archived) as LIVE-style paths.

    Returns the same ``<sid>/<rid>.jsonl`` addressing the readers already use,
    one entry per run id (a run present in both places appears once — the read
    helpers merge those copies). Sorted by name so replay ordering matches
    upstream's ``sorted(glob)`` behavior.
    """
    paths: dict[str, Path] = {}
    try:
        for path in session_root.glob("*.jsonl"):
            paths[path.stem] = path
    except OSError:
        pass
    archive_session_root = root / RUN_JOURNAL_ARCHIVE_DIR_NAME / sid
    # Containment: only a real (non-symlinked) session directory inside the
    # archive root is searched, and each entry must pass `_archive_read_allowed`.
    try:
        if _SAFE_ID_RE.fullmatch(sid) and not archive_session_root.is_symlink():
            for archived in sorted(archive_session_root.glob("*.jsonl.gz")):
                if not _archive_read_allowed(archived):
                    continue
                stem = archived.name[: -len(".jsonl.gz")]
                if stem not in paths:
                    paths[stem] = session_root / f"{stem}.jsonl"
    except OSError:
        pass
    return [paths[key] for key in sorted(paths)]


def _all_session_foreign_run_paths(root: Path, sid: str, run_id: str) -> list[Path]:
    """Live + archived paths for ``run_id`` in sessions OTHER than ``sid``.

    Mirrors the live-only glob it replaces, extended so an archived run under a
    foreign session still reports ``cursor_session_mismatch`` instead of a bare
    ``cursor_run_missing``.
    """
    found: list[Path] = []
    journal_root = root / RUN_JOURNAL_DIR_NAME
    try:
        found.extend(p for p in journal_root.glob(f"*/{run_id}.jsonl") if p.parent.name != sid)
    except OSError:
        pass
    if not found:
        try:
            found.extend(
                p for p in _glob_archived_run_paths(journal_root, run_id) if p.parent.name != sid
            )
        except OSError:
            pass
    return found


def _run_file_mtime(path: Path) -> float:
    """mtime of a run file's live or archived copy; 0.0 when neither exists."""
    try:
        return path.stat().st_mtime
    except OSError:
        archived = _archive_path_for(path)
        if archived is None:
            return 0.0
        try:
            return archived.stat().st_mtime
        except OSError:
            return 0.0


def read_session_run_events(
    session_id: str,
    *,
    after_event_id: str | None = None,
    session_dir: Path | None = None,
    max_bytes: int = _SESSION_REPLAY_MAX_BYTES,
    max_rows: int = _SESSION_REPLAY_MAX_ROWS,
) -> dict:
    """Replay durable run-journal rows for one session after an opaque cursor."""
    sid = _validate_id(session_id, "session_id")
    cursor_run_id, cursor_seq = _parse_run_journal_event_id(after_event_id)
    raw_cursor = str(after_event_id or "").strip()
    if raw_cursor and cursor_run_id is not None:
        try:
            cursor_run_id = _validate_id(cursor_run_id, "run_id")
        except ValueError:
            cursor_seq = None
    if raw_cursor:
        try:
            if int(raw_cursor.rsplit(":", 1)[-1]) < 0:
                cursor_seq = None
        except (TypeError, ValueError):
            pass
    if raw_cursor and (cursor_run_id is None or cursor_seq is None or cursor_seq <= 0):
        return {
            "session_id": sid,
            "cursor_run_id": cursor_run_id,
            "cursor_seq": cursor_seq,
            "status": "cursor_invalid",
            "events": [],
        }
    if not raw_cursor:
        return {
            "session_id": sid,
            "cursor_run_id": None,
            "cursor_seq": None,
            "status": "ok",
            "events": [],
        }
    root = Path(session_dir) if session_dir is not None else _default_session_dir()
    session_root = root / RUN_JOURNAL_DIR_NAME / sid
    runs: list[tuple[float, str, list[dict]]] = []
    retained_rows = 0
    retained_bytes = 0
    for path in _session_run_paths(root, sid, session_root):
        run_id = path.stem
        try:
            run_id = _validate_id(run_id, "run_id")
        except ValueError:
            continue
        events: list[dict] = []
        expected_seq = 1
        try:
            for _line_no, raw, total_bytes in _iter_bounded_raw_jsonl_lines(
                path,
                max_bytes=max_bytes,
                retained_bytes=retained_bytes,
            ):
                retained_bytes = total_bytes
                if not raw.strip():
                    continue
                try:
                    event = json.loads(raw.decode("utf-8"))
                    seq = int(event.get("seq")) if isinstance(event, dict) else 0
                except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
                    return {"session_id": sid, "cursor_run_id": cursor_run_id, "cursor_seq": cursor_seq, "status": "replay_malformed", "events": []}
                if (
                    seq != expected_seq
                    or event.get("event_id") != f"{run_id}:{seq}"
                    or event.get("run_id") != run_id
                    or event.get("session_id") != sid
                ):
                    return {"session_id": sid, "cursor_run_id": cursor_run_id, "cursor_seq": cursor_seq, "status": "replay_noncontiguous", "events": []}
                expected_seq += 1
                retained_rows += 1
                if retained_rows > max_rows:
                    return {"session_id": sid, "cursor_run_id": cursor_run_id, "cursor_seq": cursor_seq, "status": "replay_limit_rows", "events": []}
                events.append(event)
        except FileNotFoundError:
            continue
        except ValueError as exc:
            if str(exc) == "replay_limit_bytes":
                return {"session_id": sid, "cursor_run_id": cursor_run_id, "cursor_seq": cursor_seq, "status": "replay_limit_bytes", "events": []}
            raise
        created_at = min((_event_created_at(event) for event in events), default=_run_file_mtime(path))
        runs.append((created_at, run_id, events))
    runs.sort(key=lambda run: (run[0], run[1]))
    cursor_index = next((index for index, (_created_at, run_id, _events) in enumerate(runs) if run_id == cursor_run_id), None)
    if cursor_index is None:
        # Look for the same run id under ANOTHER session (live or archived) to
        # distinguish "cursor belongs to a different session" from "gone".
        foreign_paths = _all_session_foreign_run_paths(root, sid, cursor_run_id) if cursor_run_id else []
        foreign_session_id = next((path.parent.name for path in foreign_paths), "")
        status = "cursor_run_missing"
        if foreign_session_id:
            status = "cursor_session_mismatch"
        return {
            "session_id": sid,
            "cursor_run_id": cursor_run_id,
            "cursor_seq": cursor_seq,
            "status": status,
            "events": [],
        }
    cursor_events = runs[cursor_index][2]
    if cursor_seq is None or cursor_seq > len(cursor_events):
        return {"session_id": sid, "cursor_run_id": cursor_run_id, "cursor_seq": cursor_seq, "status": "cursor_event_missing", "events": []}
    replay_events = [event for event in cursor_events if event["seq"] > cursor_seq]
    for _created_at, _run_id, events in runs[cursor_index + 1:]:
        replay_events.extend(events)
    return {
        "session_id": sid,
        "cursor_run_id": cursor_run_id,
        "cursor_seq": cursor_seq,
        "status": "ok",
        "events": replay_events,
    }


def delete_run_journal(session_id: str, *, session_dir: Path | None = None) -> bool:
    """Remove the entire per-session run-journal directory (``_run_journal/{sid}/``).

    The run journal stores one directory per session containing a ``{rid}.jsonl``
    file per run, so removing the session's directory clears every run's full
    request/response payloads. The session's archived runs (#7613) are removed
    too: an archived ``.jsonl.gz`` is a compressed copy of those same payloads,
    and leaving it behind would break this helper's deletion contract (a
    "deleted" session must not leave recoverable transcripts on disk).
    Invalid/empty ids and a missing directory are a no-op so callers can invoke
    this unconditionally on delete. Returns ``True`` if a directory was
    removed, ``False`` otherwise.
    """
    sid = str(session_id or "").strip()
    # Reject path-traversal ids: the regex below permits dots, so a bare "." or
    # ".." would resolve `root / RUN_JOURNAL_DIR_NAME / sid` to the journal ROOT
    # (or its parent) and rmtree the wrong directory. The route call site only
    # passes real sids, but this is a public helper — guard it directly.
    if sid in (".", "..") or not sid or "/" in sid or "\\" in sid or not _SAFE_ID_RE.fullmatch(sid):
        return False
    root = Path(session_dir) if session_dir is not None else _default_session_dir()
    session_journal_dir = root / RUN_JOURNAL_DIR_NAME / sid
    # Serialize with the retention sweep for THIS session. Archive publication
    # and session deletion have no other shared lock: without this, a sweep can
    # publish an archive AFTER this deletion's listing snapshot and, if it lands
    # after the final re-list, leave a recoverable transcript behind after the
    # session was deleted. The lock is PER-SESSION (not the global sweep lock):
    # the sweep holds the global lock across every session — up to 512 MiB of
    # compression and pruning — and this deletion runs on the request path, so
    # waiting on the global pass could stall the delete request behind unrelated
    # sessions. The sweep takes this session's lock NON-BLOCKINGLY, so it skips
    # (rather than races) a session that is being deleted. Held across BOTH the
    # archive removal and the live-directory removal so no publication can
    # interleave a sweep anywhere inside the deletion window.
    with _session_lock_for(root, sid):
        # Remove the LIVE journal directory FIRST and the archives SECOND.
        # `_session_lock_for` is a threading lock: it excludes a sweep in THIS
        # process and nothing else. Another WebUI process sharing the state dir
        # (an old and a new process overlapping across a restart) can sweep
        # mid-delete. With the live tree removed first a sweep cannot start
        # archiving it; with the archive removal SECOND, an in-flight
        # publication — even one paused mid-archive after compressing — still
        # lands before that step removes it. Archive-first left a readable
        # `.jsonl.gz` behind whenever a sweep ran between the two steps (a
        # "deleted" session whose transcript still read back).
        #
        # A path-based ``shutil.rmtree`` here is check-then-use: the existence
        # check resolves the pathname, then the recursive delete resolves it
        # AGAIN, so a directory swapped to a symlink in between makes rmtree
        # destroy a foreign tree. The journal root is pinned (O_NOFOLLOW), the
        # session entry is opened relative to it with O_NOFOLLOW, and the tree is
        # then cleared fd-relatively and removed by name from the pinned root.
        removed = _remove_live_session_tree(root, sid)
        # Remove the session's archives through PINNED, no-follow handles: a
        # symlinked `_run_journal_archive` (or a symlinked session dir inside it)
        # would otherwise make this delete a foreign directory. When the handles
        # cannot be acquired, nothing inside that root is trusted, so the archive
        # side is left alone. Run this even when the live tree was already
        # absent (`removed` reports only the live side) — a "deleted" session
        # must not leave recoverable transcripts on disk.
        _remove_archive_session_tree(root, sid)
        if not removed:
            return False
    # Evict any writer locks the removed runs left behind. `_lock_for` keys are
    # ``(str(path.parent), path.name, pid)`` and every run file for this session
    # lives directly under ``session_journal_dir``, so drop all keys whose parent
    # dir matches — pid-independent — to keep `_WRITER_LOCKS` from growing forever.
    # Guard on confirmed removal: `rmtree(ignore_errors=True)` can silently leave
    # the directory (locked files on Windows, permission transients). If the files
    # still exist their locks are still live — evicting them would hand a later
    # `_lock_for` caller a brand-new Lock, breaking mutual exclusion with a writer
    # still holding the old one.
    if removed:
        dir_key = str(session_journal_dir)
        with _WRITER_LOCKS_GUARD:
            for key in [k for k in _WRITER_LOCKS if k[0] == dir_key]:
                del _WRITER_LOCKS[key]
        # Drop cached next-seq entries for the removed runs too. Every run file
        # for this session lives directly under ``session_journal_dir``, so its
        # cache key's parent dir matches. Without this, a run re-created at the
        # same path would resume the stale cached seq instead of restarting at 1.
        # Hold ``_SEQ_CACHE_LOCK`` — the SAME mutex append publication takes —
        # so a concurrent append on another path
        # cannot mutate the dict mid-iteration (``dictionary changed size``).
        with _SEQ_CACHE_LOCK:
            for cache in (_SEQ_CACHE, _SEQ_CACHE_SIGNATURES):
                for cache_key in [entry for entry in cache if str(Path(entry).parent) == dir_key]:
                    del cache[cache_key]
        with _SUMMARY_CACHE_LOCK:
            for cache_key in [entry for entry in _SUMMARY_CACHE if str(Path(entry).parent) == dir_key]:
                del _SUMMARY_CACHE[cache_key]
        # Drop the run-id -> path resolutions for the removed runs. An entry would
        # self-invalidate on its next stat, but holding it is pointless and a run
        # re-created under the same id must not be served the old directory's
        # session id. The values hold the path, so match on that rather than the
        # key (which is the journal root, not the per-run directory).
        with _RUN_PATH_CACHE_LOCK:
            for cache_key in [
                key
                for key, value in _RUN_PATH_CACHE.items()
                if str(Path(value[1]).parent) == dir_key
            ]:
                del _RUN_PATH_CACHE[cache_key]
        # Drop the after-seq offset-index entries for the removed runs too. The
        # index retains derived malformed-row diagnostics in-process; after a
        # confirmed deletion those diagnostics must not stay resident (a run
        # re-created at the same path must not inherit them). Same parent-dir
        # match as the caches above; `_after_seq_index` is keyed by the full
        # run-file path, so its entries' parent equals ``dir_key`` exactly.
        # Also bump the per-path delete generation so any in-flight indexed
        # read that started before this delete will not store a stale entry.
        with _after_seq_index_lock:
            for cache_key in [
                entry
                for entry in _after_seq_index
                if str(Path(entry).parent) == dir_key
            ]:
                del _after_seq_index[cache_key]
            # Bump the fence for every key that could belong to this session,
            # including keys currently in-flight (popped by a reader but not yet
            # stored back). An in-flight reader checks its captured generation
            # against this same fence object before storing its entry. Bump in
            # place — never pop an ACTIVE fence: popping a live token lets an
            # older reader compare equal again and republish its stale entry.
            for gen_key in [
                k for k in _after_seq_delete_gen
                if str(Path(k).parent) == dir_key
            ]:
                _after_seq_delete_gen[gen_key].generation += 1
            # Only fences no reader can publish through may be retired now.
            # The index entries for this session are already gone, so an idle
            # fence here has no further use and would otherwise accumulate for
            # the process lifetime across repeated read/delete lifecycles.
            for gen_key in [
                k for k in _after_seq_delete_gen
                if str(Path(k).parent) == dir_key
            ]:
                _retire_after_seq_fence_if_idle(gen_key)
    return removed


# ── Archival retention ------------------------------------------------------------------


def _archive_dir(root: Path) -> Path:
    """Archive root for a session-directories root (sibling of the journal root)."""
    return root / RUN_JOURNAL_ARCHIVE_DIR_NAME


def _archive_path(session_id: str, run_id: str, session_dir: Path | None = None) -> Path:
    """Path of an archived run: ``<root>/_run_journal_archive/<sid>/<run_id>.jsonl.gz``."""
    sid = _validate_id(session_id, "session_id")
    rid = _validate_id(run_id, "run_id")
    root = Path(session_dir) if session_dir is not None else _default_session_dir()
    return _archive_dir(root) / sid / f"{rid}.jsonl.gz"


def _remove_archive_session_tree(session_root: Path, session_id: str) -> None:
    """Delete ``_run_journal_archive/<sid>/`` through pinned, no-follow handles.

    The pinned session handle is opened relative to a pinned ROOT handle
    (``_open_archive_session_dir_no_follow``), so neither a symlinked archive
    root nor a symlinked session directory can redirect the deletion outside the
    journal tree. The session ENTRY is then removed from the pinned root handle
    by name, after its contents were cleared fd-relatively.

    This is a privacy path (session deletion must not leave recoverable
    transcripts), so a missing/unguarded handle is not fatal: it means there is
    no trusted archive directory to clear.
    """
    opened = _open_archive_root_no_follow(session_root)
    if opened is None:
        return
    root_fd, _parent_synced = opened
    session_fd = None
    try:
        try:
            session_fd = os.open(
                session_id, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=root_fd
            )
        except OSError:
            return
        _remove_dir_tree(session_fd)
    finally:
        if session_fd is not None:
            try:
                os.close(session_fd)
            except OSError:
                pass
        try:
            os.rmdir(session_id, dir_fd=root_fd)
        except OSError:
            pass
        try:
            os.close(root_fd)
        except OSError:
            pass


def _remove_live_session_tree(session_root: Path, session_id: str) -> bool:
    """Delete ``_run_journal/<sid>/`` through pinned, no-follow handles.

    A path-based ``shutil.rmtree`` is check-then-use on a destructive
    operation: the existence check and the recursive delete each resolve the
    same mutable pathname, so a directory swapped to a symlink in between sends
    the delete outside the journal tree. Here the journal ROOT is pinned with
    ``O_NOFOLLOW``, the session entry is opened relative to that pinned handle
    with ``O_NOFOLLOW`` (so a symlinked session dir is refused), the tree is
    cleared fd-relatively, and the entry is finally removed by name from the
    pinned root — no pathname is re-resolved at any point.

    Returns True when the session directory was removed, False when it was
    absent or could not be trusted.
    """
    if not _DIR_FD_OK:
        # The platform cannot pin at all (Windows). This is a PRIVACY path:
        # returning False would leave the deleted session's recoverable
        # transcripts on disk. Fall back to a path-based removal (which still
        # refuses a symlinked root), because leaving the data is the worse
        # failure here and the pinned form is simply unavailable.
        return _remove_session_tree_by_path(session_root, session_id)
    root_fd = _open_dir_no_follow(session_root / RUN_JOURNAL_DIR_NAME)
    if root_fd is None:
        # Pinnable platform, but the root is absent or itself a symlink: refuse.
        return False
    session_fd = None
    removed = False
    try:
        try:
            session_fd = os.open(
                session_id, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=root_fd
            )
        except OSError:
            return False
        _remove_dir_tree(session_fd)
        try:
            os.close(session_fd)
            session_fd = None
            os.rmdir(session_id, dir_fd=root_fd)
            removed = True
        except OSError:
            pass
    finally:
        if session_fd is not None:
            try:
                os.close(session_fd)
            except OSError:
                pass
        try:
            os.close(root_fd)
        except OSError:
            pass
    return removed


def _remove_session_tree_by_path(session_root: Path, session_id: str) -> bool:
    """Remove ``_run_journal/<sid>/`` on platforms that cannot pin handles.

    Windows has no ``dir_fd``/``O_NOFOLLOW``, so the fd-relative deletion used on
    POSIX is unavailable. A plain ``shutil.rmtree`` on the checked pathname is
    check-then-use on a destructive operation: the containment checks and the
    recursive delete independently resolve the same mutable path, so a path
    swapped for a symlink (or Windows reparse point) in between redirects the
    delete outside the journal tree.

    Instead, every destructive step here acts on a private name THIS call
    created with an atomic rename:

      1. the session entry is CLAIMED by renaming it to
         ``.<sid>.delete-claim.<pid>.<random>`` — rename operates on the entry
         itself (never follows the final component), and the name is
         unpredictable, so nothing else can be mutating what we hold;
      2. the claim is verified with ``lstat`` — a link that was swapped in is
         removed as an entry (its target is never entered);
      3. the parent directory's identity is re-checked against the identity
         captured before the claim: if the journal root itself was swapped, the
         claim is RESTORED and deletion fails closed;
      4. the tree is cleared bottom-up, recursing into a subdirectory only after
         it too has been claimed by rename and verified (an entry-level rename
         moves a swapped-in link as a link, never its target).

    Debris from a deletion interrupted between (1) and (4) is recognized by its
    claim prefix and finished by the next deletion of the same session.

    Used exclusively by the privacy deletion path, where leaving a deleted
    session's transcripts behind is the worse failure: the pinned form is used
    whenever the platform offers it (see ``_remove_live_session_tree``).
    """
    journal_root = session_root / RUN_JOURNAL_DIR_NAME
    try:
        root_st = os.lstat(journal_root)
    except OSError:
        return False
    if (
        stat.S_ISLNK(root_st.st_mode)
        or not stat.S_ISDIR(root_st.st_mode)
        or _path_is_junction(journal_root)
    ):
        return False
    root_identity = (int(root_st.st_dev), int(root_st.st_ino))

    removed_any = False
    claim_prefix = f".{session_id}.delete-claim."
    # 1. Finish debris left by an interrupted deletion of this same session.
    #    Debris is re-claimed with an atomic entry-level rename before it is
    #    touched, exactly like the live entry below, so no destructive step
    #    ever resolves a separately-checked name. Each claim is then verified
    #    against the root identity captured up front: the rename resolves the
    #    root pathname, so a root swapped before it puts a FOREIGN entry under
    #    our claim name — restore it and fail closed rather than clear it.
    try:
        with os.scandir(journal_root) as it:
            debris = [e.name for e in it if e.name.startswith(claim_prefix)]
    except OSError:
        return False
    for name in debris:
        full = os.path.join(str(journal_root), name)
        reclaimed = f"{full}.reclaim.{os.getpid()}.{os.urandom(4).hex()}"
        try:
            os.rename(full, reclaimed)
        except OSError:
            continue
        if not _dir_identity_matches(journal_root, root_identity):
            try:
                os.rename(reclaimed, full)
            except OSError:
                pass
            return removed_any
        try:
            reclaimed_st = os.lstat(reclaimed)
        except OSError:
            continue
        if stat.S_ISLNK(reclaimed_st.st_mode) or _path_is_junction(reclaimed):
            _unlink_link_entry(reclaimed)
            removed_any = True
        elif stat.S_ISDIR(reclaimed_st.st_mode):
            if _clear_claimed_tree(reclaimed):
                removed_any = True
        else:
            try:
                os.unlink(reclaimed)
                removed_any = True
            except OSError:
                pass

    # 2. Claim the live session entry (entry-level rename, never follows).
    claim = os.path.join(
        str(journal_root), f"{claim_prefix}{os.getpid()}.{os.urandom(4).hex()}"
    )
    try:
        os.rename(os.path.join(str(journal_root), session_id), claim)
    except OSError:
        # Nothing live to remove (already gone, or not claimable).
        return removed_any

    # 3. Verify the claim landed where the check said it would. A parent swap
    #    between the identity capture and the claim would have moved a FOREIGN
    #    entry into our claim name; restore it and fail closed.
    if not _dir_identity_matches(journal_root, root_identity):
        try:
            os.rename(claim, os.path.join(str(journal_root), session_id))
        except OSError:
            pass
        return removed_any
    try:
        claim_st = os.lstat(claim)
    except OSError:
        return removed_any
    if stat.S_ISLNK(claim_st.st_mode) or _path_is_junction(claim):
        # A link was swapped in for the session entry: remove the ENTRY only.
        return _unlink_link_entry(claim) or removed_any
    if not stat.S_ISDIR(claim_st.st_mode):
        return _unlink_link_entry(claim) or removed_any
    ok = _clear_claimed_tree(claim)
    return ok or removed_any


def _entry_is_link(entry: os.DirEntry) -> bool:
    """True when a directory entry is a symlink (or Windows junction)."""
    try:
        if entry.is_symlink():
            return True
    except OSError:
        return False
    is_junction = getattr(entry, "is_junction", None)
    if is_junction is None:
        return False
    try:
        return bool(is_junction())
    except OSError:
        return False


def _path_is_junction(path: str) -> bool:
    """True when ``path`` is a Windows junction (False elsewhere)."""
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is None:
        return False
    try:
        return bool(isjunction(path))
    except OSError:
        return False


def _unlink_link_entry(path: str) -> bool:
    """Remove a link/junction ENTRY without following it; True on success.

    POSIX removes a symlink with ``unlink``; Windows removes a directory
    symlink or junction with ``rmdir`` (the reparse point itself). Neither form
    resolves the entry's target.
    """
    try:
        os.unlink(path)
        return True
    except OSError:
        pass
    try:
        os.rmdir(path)
        return True
    except OSError:
        return False


def _clear_claimed_tree(claim_path: str) -> bool:
    """Clear a privately-claimed directory and remove it; True when removed.

    Every entry is claimed by rename before it is touched: subdirectories are
    renamed to a private name INSIDE the claim (an entry-level rename can only
    ever move a swapped-in link as a link), verified with ``lstat``, recursed
    into only if they are still real directories, then removed with ``rmdir``.
    Links are unlinked as entries and never entered. No operation here resolves
    a name that was checked separately from its use.
    """
    try:
        with os.scandir(claim_path) as it:
            entries = list(it)
    except OSError:
        return False
    for entry in entries:
        full = os.path.join(claim_path, entry.name)
        if _entry_is_link(entry):
            _unlink_link_entry(full)
            continue
        if entry.is_dir(follow_symlinks=False):
            sub = f"{full}.rm-claim.{os.getpid()}.{os.urandom(4).hex()}"
            try:
                os.rename(full, sub)
            except OSError:
                continue
            try:
                sub_st = os.lstat(sub)
            except OSError:
                continue
            if stat.S_ISLNK(sub_st.st_mode) or _path_is_junction(sub):
                _unlink_link_entry(sub)
                continue
            if not stat.S_ISDIR(sub_st.st_mode):
                _unlink_link_entry(sub)
                continue
            _clear_claimed_tree(sub)
            try:
                os.rmdir(sub)
            except OSError:
                pass
        else:
            try:
                os.unlink(full)
            except OSError:
                pass
    try:
        os.rmdir(claim_path)
        return True
    except OSError:
        return False


def _open_dir_no_follow(path: Path) -> int | None:
    """Open a directory as a stable handle (``O_NOFOLLOW``); None when unavailable.

    The returned fd pins the *inode* of ``path``: every later operation done
    relative to it acts on that directory no matter what the pathname is swapped
    to. A symlinked final component is refused (``ELOOP``) — the journal only
    ever creates real directories.
    """
    try:
        return os.open(str(path), os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
    except OSError:
        return None


def _prune_authority_possible() -> bool:
    """True when the archive prune can run on this platform (mirrors the sweep gates)."""
    return bool(_DIR_FD_OK) and _fcntl is not None


def _open_archive_session_dir_pinned(live_path: Path) -> int | None:
    """Pinned handle for a run's ARCHIVE session directory, or None.

    Resolves ``_run_journal_archive/<sid>`` exactly the way an archive READ does
    (root and session opened with ``O_NOFOLLOW``, session relative to the pinned
    root), so the directory locked here is the directory whose entry the caller
    is about to read. None when any component is missing or untrustworthy.
    """
    archive_entry = _archive_path_for(live_path)
    if archive_entry is None or not _DIR_FD_OK:
        return None
    root = archive_entry.parent.parent
    root_fd = session_fd = None
    try:
        root_fd = os.open(str(root), os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
        session_fd = os.open(
            archive_entry.parent.name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=root_fd
        )
        fd = session_fd
        session_fd = None  # ownership handed to the caller
        return fd
    except OSError:
        return None
    finally:
        for fd in (session_fd, root_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


@contextmanager
def _flock_dir_exclusive(dir_fd: int, *, blocking: bool = True):
    """Hold a cross-process lock on ``dir_fd``; yields False when it cannot be taken."""
    if _fcntl is None:
        yield False
        return
    flags = _fcntl.LOCK_EX if blocking else _fcntl.LOCK_EX | _fcntl.LOCK_NB
    try:
        _fcntl.flock(dir_fd, flags)
    except OSError:
        yield False
        return
    try:
        yield True
    finally:
        try:
            _fcntl.flock(dir_fd, _fcntl.LOCK_UN)
        except OSError:
            pass


@contextmanager
def _archive_run_authority(live_path: Path):
    """Cross-process authority for a run whose live file may not exist (#7613).

    Archival leaves the run's live file ABSENT, so the live inode cannot
    coordinate a writer that must re-seed from the archive with the prune that
    may delete that same archive. Both sides instead share a lock on the run's
    ARCHIVE session directory — an object that exists for as long as the archive
    they contend over:

      * a writer that has to seed from the archive holds it across the seed
        read, so any prune checking afterwards sees a live counterpart (the
        writer's file was created before the seed) and keeps the prefix;
      * the prune holds it across [live-absence re-check -> delete], so no
        writer can seed inside that window: the writer either seeded before
        (prefix kept) or re-seeds after the delete and starts a fresh journal.
        A committed suffix split from its archived prefix cannot exist.

    Yields True when the lock is held. False means the lock could not be
    established; a caller that would have to seed from an archive on a
    prune-capable platform must refuse (see `_archived_next_seq`).
    """
    if not _prune_authority_possible():
        yield False
        return
    fd = _open_archive_session_dir_pinned(live_path)
    if fd is None:
        # No archive session directory (nothing to delete, nothing to seed
        # from — same directory) or it cannot be pinned: no lock, caller
        # decides (refuse when an archive was actually present).
        yield False
        return
    try:
        with _flock_dir_exclusive(fd) as holding:
            yield holding
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _remove_dir_tree(dir_fd: int, *, attempts: int = 3) -> bool:
    """Recursively remove a directory's contents via fd-relative operations.

    Used by ``delete_run_journal`` to clear a session's archive directory: every
    entry is listed/stat'ed/unlinked relative to ``dir_fd`` and subdirectories
    are recursed through ``O_NOFOLLOW`` handles, so nothing a concurrent actor
    does to the pathnames can redirect the deletion outside the pinned tree.
    Symlinked entries are unlinked as links (never followed).

    The listing is repeated until the directory comes back EMPTY (bounded by
    ``attempts``), so an entry published between the listing and the final
    rmdir — the check-then-use shape this deletion must not have — is caught by
    the next pass instead of leaving a recoverable transcript behind. Returns
    True when the directory ended up empty.
    """
    for _ in range(max(1, attempts)):
        try:
            names = sorted(os.listdir(dir_fd))
        except OSError:
            return False
        if not names:
            return True
        for name in names:
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                sub_fd = None
                try:
                    sub_fd = os.open(
                        name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=dir_fd
                    )
                except OSError:
                    # Symlinked or unopenable "directory": unlink the entry itself.
                    try:
                        os.unlink(name, dir_fd=dir_fd)
                    except OSError:
                        pass
                    continue
                try:
                    _remove_dir_tree(sub_fd, attempts=attempts)
                finally:
                    try:
                        os.close(sub_fd)
                    except OSError:
                        pass
                try:
                    os.rmdir(name, dir_fd=dir_fd)
                except OSError:
                    pass
            else:
                try:
                    os.unlink(name, dir_fd=dir_fd)
                except OSError:
                    pass
    try:
        return not os.listdir(dir_fd)
    except OSError:
        return False


def _open_archive_root_no_follow(session_root: Path, *, create: bool = False) -> tuple[int, bool] | None:
    """Open the ARCHIVE ROOT as a pinned handle, refusing symlinked roots.

    Every archive operation that writes, deletes, or prunes must be relative to
    a trusted root. If ``_run_journal_archive`` itself is a symlink (or a
    non-directory), following it would place archives, deletions, or prunes
    outside the journal tree — the sweep would move a run out of the tree and
    then the (correctly) containment-checked readers could not find it, and
    ``delete_run_journal``/pruning would remove foreign files.

    Returns ``(fd, parent_synced)``. ``parent_synced`` reports whether the
    PARENT of a freshly created root was fsynced: a new directory's NAME is only
    durable once its parent is synced, so the caller's durability gate must fold
    this in before it may drop a live file (a crash could otherwise lose the
    root's directory entry and the whole subtree beneath it). ``True`` when the
    root already existed (nothing new to sync) or the sync succeeded.

    ``create=True`` best-effort creates the root first (mkdir of a symlink entry
    fails harmlessly). Returns None when the root is missing (``create=False``),
    is not a real directory, or cannot be pinned. Callers fail closed on None.
    """
    archive_root = _archive_dir(session_root)
    created = False
    if create:
        existed = archive_root.exists() and not archive_root.is_symlink()
        try:
            archive_root.mkdir(parents=True, exist_ok=True)
            created = not existed
        except OSError:
            pass
    if archive_root.is_symlink():
        return None
    fd = _open_dir_no_follow(archive_root)
    if fd is None:
        return None
    parent_synced = True
    if created:
        parent_synced = _fsync_dir_by_path(archive_root.parent)
    return fd, parent_synced


def _fsync_dir_by_path(path: Path) -> bool:
    """Best-effort fsync of a directory by path (no-follow); False on failure.

    Used only for freshly created directories, where the point is making the new
    NAME durable in its parent. The path is only ever a real directory the
    retention code just created, and the result is not part of a destructive
    decision, so a failure is logged rather than raised.
    """
    fd = _open_dir_no_follow(path)
    if fd is None:
        return False
    try:
        os.fsync(fd)
        return True
    except OSError:
        logger.debug("Run-journal directory fsync failed: %s", path, exc_info=True)
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _fsync_archive_dir_chain(session_fd: int, root_fd: int) -> bool:
    """Sync the archive directory chain (session dir + root) that leads to an entry.

    A newly created directory is not durable until its PARENT is synced, so an
    entry published inside it can vanish across a crash even though the entry
    itself was fsynced. Both handles are already pinned (no path resolution), so
    this cannot be redirected. Returns False when either sync fails — the caller
    keeps the live file in that case.
    """
    ok = True
    for fd in (session_fd, root_fd):
        if fd is None or fd < 0:
            continue
        try:
            os.fsync(fd)
        except OSError:
            ok = False
    return ok


def _open_archive_session_dir_no_follow(session_root: Path, session_id: str, *, create: bool = False) -> int | None:
    """Pinned handle for ``_run_journal_archive/<sid>`` under a pinned ROOT.

    ``O_NOFOLLOW`` on both components means a symlinked root, a symlinked
    session dir, or a mid-pass swap cannot redirect anything. The session entry
    is opened RELATIVE to the pinned root handle (openat), so it is the root's
    child by construction. Returns None when either component is untrustworthy.
    """
    opened = _open_archive_root_no_follow(session_root, create=create)
    if opened is None:
        return None
    root_fd, _parent_synced = opened
    session_fd = None
    try:
        if create:
            try:
                os.mkdir(session_id, 0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
            except OSError:
                pass
        session_fd = os.open(
            session_id, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=root_fd
        )
        return session_fd
    except OSError:
        return None
    finally:
        if session_fd is None:
            try:
                os.close(root_fd)
            except OSError:
                pass


def _archive_run_file(
    source_path: Path,
    archive_path: Path,
    source_fd: int,
    archive_fd: int,
    expected_signature: tuple[int, int, int, int, int],
    *,
    archive_root_fd: int = -1,
    chain_synced_before: bool = True,
) -> int:
    """Archive one run under the journal's CROSS-PROCESS lock (see `_archive_run_file_locked`).

    `_lock_for` is pid-scoped and cannot see a writer in another process; that
    writer takes the inode's flock (`_journal_process_lock`) for every append.
    Holding the same lock here for the whole archive — identity check through
    unlink — means a concurrent append either lands before (identity changes,
    the archive is skipped) or waits until the live file is gone and re-opens
    the path (``reopen=True``) instead of writing into an orphaned inode. A
    platform without a lock backend fails closed (the live file is kept).
    """
    try:
        lock_fd = os.open(source_path.name, os.O_RDONLY | _O_NOFOLLOW, dir_fd=source_fd)
    except OSError:
        return 0
    try:
        with _journal_process_lock(lock_fd, source_path):
            return _archive_run_file_locked(
                source_path,
                archive_path,
                source_fd,
                archive_fd,
                expected_signature,
                archive_root_fd=archive_root_fd,
                chain_synced_before=chain_synced_before,
            )
    except OSError:
        return 0
    finally:
        try:
            os.close(lock_fd)
        except OSError:
            pass


def _archive_run_file_locked(
    source_path: Path,
    archive_path: Path,
    source_fd: int,
    archive_fd: int,
    expected_signature: tuple[int, int, int, int, int],
    *,
    archive_root_fd: int = -1,
    chain_synced_before: bool = True,
) -> int:
    """Compress ``source_path`` into ``archive_path`` and drop the live file.

    Returns bytes reclaimed (0 = skipped). This is the ONLY step that removes a
    live run file, and it is crash-safe by construction:

      1. compress the live file to a temp entry INSIDE the pinned archive dir,
      2. fsync the temp,
      3. verify the compressed copy decompresses to the exact source bytes,
      4. atomically rename temp -> final (``os.replace``, same filesystem),
      5. fsync the archive directory,
      6. only then unlink the live file (fd-relative, signature re-checked).

    A crash before step 6 leaves the live file untouched and a stray temp that
    the next pass cleans up. If any step fails, the live file survives — a
    missed archive is always safe, and a wrong classification costs one
    compressed copy rather than the run.

    The live file's stat identity is re-checked under the caller's path lock so
    a trailing append aborts the archive instead of racing it. The archive is
    written through pinned directory handles on BOTH sides, so a swapped
    pathname cannot redirect either end.
    """
    name = source_path.name
    # 1. Re-verify identity under the lock before doing any work.
    try:
        st = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
    except OSError:
        return 0
    if _stat_signature(st) != expected_signature:
        return 0

    tmp_name = f".{name}.gz.tmp.{os.getpid()}"
    try:
        # 2. Compress + fsync into the pinned archive directory.
        src_fd = os.open(name, os.O_RDONLY | _O_NOFOLLOW, dir_fd=source_fd)
        tmp_fd = None
        try:
            tmp_fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW,
                0o600,
                dir_fd=archive_fd,
            )
            with os.fdopen(src_fd, "rb", closefd=False) as src, os.fdopen(
                tmp_fd, "wb", closefd=False
            ) as dst:
                with gzip.GzipFile(fileobj=dst, mode="wb", compresslevel=_ARCHIVE_GZIP_LEVEL) as gz:
                    shutil.copyfileobj(src, gz, _RETENTION_VERIFY_CHUNK_BYTES)
            os.fsync(tmp_fd)
        finally:
            # closefd=False above keeps ownership here; close exactly once each.
            for fd in (tmp_fd, src_fd):
                if fd is None:
                    continue
                try:
                    os.close(fd)
                except OSError:
                    pass

        # 3. Verify the compressed copy reproduces the source exactly. The
        #    source bytes are read through the SAME pinned descriptor path, so
        #    nothing can substitute a different file between the two reads.
        if not _archive_reproduces_source(tmp_name, archive_fd, name, source_fd):
            _unlink_archive_entry(tmp_name, archive_fd)
            return 0

        # 4. Atomic publish (never clobber), then 5. fsync the archive dir.
        #    os.link fails with FileExistsError when an archive for this run id
        #    is already present. That happens after a crash window (archive
        #    published, live unlink did not run) or a racing attempt. The
        #    stored archive may be REPLACED only by a VERIFIED superset:
        #      * "equal"  — it already IS the live bytes: keep it, drop the
        #                    temp;
        #      * "prefix" — it is a byte-exact prefix of the live bytes (the
        #                    run grew after the archive was published): the
        #                    freshly verified copy contains every archived
        #                    row, so publishing it is safe;
        #      * "other"  — the live file is a SEPARATE SUFFIX (the run was
        #                    archived and then appended to again) or a side is
        #                    unreadable. Replacing would destroy the archived
        #                    prefix, so BOTH copies are kept: the readers
        #                    union them, and a missed archive is safe.
        try:
            os.link(tmp_name, archive_path.name, src_dir_fd=archive_fd, dst_dir_fd=archive_fd)
        except FileExistsError:
            relation = _archive_relation_to_source(archive_path.name, archive_fd, name, source_fd)
            if relation == "equal":
                _unlink_archive_entry(tmp_name, archive_fd)
            elif relation == "prefix":
                os.replace(
                    tmp_name, archive_path.name, src_dir_fd=archive_fd, dst_dir_fd=archive_fd
                )
            else:
                _unlink_archive_entry(tmp_name, archive_fd)
                return 0
        else:
            _unlink_archive_entry(tmp_name, archive_fd)
        # 5. Durability gate. The live file is the ONLY copy until the archive
        #    entry AND the directories that lead to it are on stable storage. A
        #    failed fsync means exactly that (power loss could leave the archive
        #    unpublished/empty while the live file is gone), so the live file is
        #    KEPT: a missed archive is safe, a lost run is not. Callers treat 0
        #    as "skipped".
        try:
            os.fsync(archive_fd)
        except OSError:
            logger.warning(
                "Run-journal archive fsync failed for %s; keeping the live file",
                archive_path,
                exc_info=True,
            )
            _unlink_archive_entry(tmp_name, archive_fd)
            return 0
        # The archive-directory chain (root, session dir) may have been newly
        # created by this pass; sync it so the entry's directory entry survives a
        # crash too. Failure here is NOT fatal for the same reason as above —
        # the entry itself is already synced — but the newly created parent may
        # not be, so treat it like the entry-level failure and keep the live file.
        if not chain_synced_before or not _fsync_archive_dir_chain(archive_fd, archive_root_fd):
            logger.warning(
                "Run-journal archive directory fsync failed for %s; keeping the live file",
                archive_path,
                exc_info=True,
            )
            return 0

        # 6. Drop the live file (only now), re-checking identity one last time.
        try:
            st = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        except OSError:
            return 0
        if _stat_signature(st) != expected_signature:
            return 0
        try:
            os.unlink(name, dir_fd=source_fd)
        except OSError:
            return 0
    except OSError:
        _unlink_archive_entry(f".{name}.gz.tmp.{os.getpid()}", archive_fd)
        return 0

    # Confirmed archive: the caller counts these bytes and drops the cached
    # summary for the (now gone) live path. A later append at the same path
    # re-creates the live file and `_prepare_journal_append` seeds its seq
    # from the archive, so the run continues at N+1 rather than restarting at 1.
    return int(st.st_size)


def _stat_identity(st: os.stat_result) -> tuple[int, int, int, int]:
    """Identity that survives a rename: ``(dev, ino, size, mtime_ns)``.

    Used to verify a prune CLAIM. ``st_ctime_ns`` cannot be part of this check
    because the claim itself is made by renaming the entry, and a rename bumps
    ctime by definition — including it would reject every legitimate claim.
    Replacing an entry goes through unlink/rename-over, which always lands a
    different inode (and any rewrite moves size or mtime), so a replacement is
    still detected.
    """
    return (int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))


def _prune_archive_entry(name: str, checked_stat: os.stat_result, dir_fd: int) -> bool:
    """Delete an aged archive entry by CLAIMING it first, then verifying.

    The age check ``stat()``s a mutable NAME, so a concurrent sweep that
    completes/replaces the archive at that path between the check and the
    unlink would otherwise see its freshly published copy — the only retained
    copy after archival — deleted. A last-moment identity re-check only narrows
    that window; it does not close it.

    Instead the entry is atomically CLAIMED by renaming it to a private name,
    so from that instant nothing else can mutate what we hold. The claim is then
    verified against the signature the age check recorded:

      * same identity  -> it is provably the aged entry -> unlink the claim;
      * different      -> we claimed a REPLACEMENT someone published after the
                          check -> restore it without ever clobbering the
                          canonical name (``link`` fails closed on EEXIST; an
                          archive only ever grows, so if the name was taken
                          again the newer copy supersedes this one and the
                          claim is dropped).

    Returns True only when the aged entry was removed.
    """
    claim = f".{name}.prune-claim.{os.getpid()}"
    try:
        os.rename(name, claim, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError:
        # Vanished (another sweep pruned/replaced it) — nothing to do.
        return False
    try:
        st = os.stat(claim, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or _stat_identity(st) != _stat_identity(checked_stat):
        # Not the entry the age check saw: put it back. `link` restores the
        # exact inode and fails closed (EEXIST) rather than clobbering a newer
        # archive published at the canonical name.
        _restore_prune_claim(claim, name, dir_fd)
        return False
    return _unlink_archive_entry(claim, dir_fd)


def _restore_prune_claim(claim: str, name: str, dir_fd: int) -> None:
    """Undo a prune claim: restore ``claim`` to ``name``, else drop it safely.

    Restoring uses ``link`` (never clobbers): when the canonical name is free
    the claimed inode goes back — a resurrected archive only over-retains. When
    a newer archive already occupies the name, the claim is redundant (readers
    resolve the canonical entry) and is dropped. On any other failure the claim
    file is LEFT IN PLACE: a stray dot-file is recoverable, a deleted archive
    is not — and the next sweep's cleanup re-tries it.
    """
    try:
        os.link(claim, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
        os.unlink(claim, dir_fd=dir_fd)
    except FileExistsError:
        try:
            os.unlink(claim, dir_fd=dir_fd)
        except OSError:
            pass
    except OSError:
        logger.warning("Run-journal prune claim left in place (restore failed): %s", claim, exc_info=True)


def _entry_state_at(dir_fd: int, name: str) -> str:
    """Three-state existence check for ``name`` in the directory ``dir_fd``.

    Returns exactly one of:
      * ``"present"`` — the entry exists (a symlinked entry counts: the
        caller's rule is "keep the archive while ANY live counterpart is
        present");
      * ``"absent"``  — a CONFIRMED ``FileNotFoundError``: only this state
        may let a destructive step proceed;
      * ``"unknown"`` — any other error (``PermissionError``, ``EIO``, a
        race). The unreadable case must NOT be folded into ``absent``: doing
        so let the archive TTL prune delete a prefix whose live counterpart
        still existed, and an unknown live state must preserve the archive.
    """
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return "present"
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unknown"


def _unlink_archive_entry(name: str, dir_fd: int) -> bool:
    try:
        os.unlink(name, dir_fd=dir_fd)
        return True
    except OSError:
        return False


def _archive_relation_to_source(
    gz_name: str,
    gz_dir_fd: int,
    source_name: str,
    source_fd: int,
) -> str:
    """Classify an existing archive against the live source bytes.

    Returns one of:

      * ``"equal"``  — the archive decompresses to EXACTLY the live bytes;
      * ``"prefix"`` — the archive is a byte-exact PREFIX of the live bytes
        (the run grew after the archive was published), so a freshly built
        full copy is a verified superset and may replace it;
      * ``"other"``  — the live file is a separate SUFFIX (the run was
        archived, then appended to again at the same path) or either side is
        unreadable/corrupt. Replacing the archive would destroy rows only it
        holds, so BOTH copies must be kept (readers union them).

    Streams in fixed chunks (never buffering a multi-MB run in memory).
    """
    try:
        gz_fd = os.open(gz_name, os.O_RDONLY | _O_NOFOLLOW, dir_fd=gz_dir_fd)
    except OSError:
        return "other"
    try:
        src_fd = os.open(source_name, os.O_RDONLY | _O_NOFOLLOW, dir_fd=source_fd)
    except OSError:
        try:
            os.close(gz_fd)
        except OSError:
            pass
        return "other"
    try:
        with os.fdopen(gz_fd, "rb", closefd=False) as gz_raw, os.fdopen(
            src_fd, "rb", closefd=False
        ) as src:
            with gzip.GzipFile(fileobj=gz_raw, mode="rb") as gz:
                while True:
                    want = gz.read(_RETENTION_VERIFY_CHUNK_BYTES)
                    if not want:
                        # Archive ended: "equal" when the live file is done
                        # too, "prefix" when it continues past the archive.
                        return "equal" if src.read(1) == b"" else "prefix"
                    have = b""
                    while len(have) < len(want):
                        chunk = src.read(len(want) - len(have))
                        if not chunk:
                            break
                        have += chunk
                    if want != have:
                        return "other"
    except (OSError, EOFError, gzip.BadGzipFile):
        return "other"
    finally:
        for fd in (gz_fd, src_fd):
            try:
                os.close(fd)
            except OSError:
                pass


def _archive_reproduces_source(
    gz_name: str,
    gz_dir_fd: int,
    source_name: str,
    source_fd: int,
) -> bool:
    """True when ``gz_name`` (in ``gz_dir_fd``) decompresses to exactly the source bytes.

    Delegates to :func:`_archive_relation_to_source` (single streaming
    implementation, so the two checks can never drift). A mismatch means a
    truncated, corrupt, or superseded archive, so the archive is never
    preferred over the live file.
    """
    return _archive_relation_to_source(gz_name, gz_dir_fd, source_name, source_fd) == "equal"


def _stat_signature(st: os.stat_result) -> tuple[int, int, int, int, int]:
    """Complete filesystem identity used to prove a run file is unchanged.

    Any append, rewrite, or same-path recreation moves at least one component
    (``ctime`` advances on every metadata/content change and cannot be forged
    back), so a mismatch between classification and archive means the file was
    not quiescent and must be left alone.
    """
    return (
        int(st.st_dev),
        int(st.st_ino),
        int(st.st_size),
        int(st.st_mtime_ns),
        int(st.st_ctime_ns),
    )


def _read_run_span(path: Path, offset: int, length: int, file_fd: int | None) -> bytes | None:
    """Read ``length`` bytes at ``offset`` from a run file; None on failure.

    ``file_fd`` (fd mode) is the run file opened relative to the pinned session
    directory handle, so the read cannot be redirected by a path swap;
    otherwise the file is opened by path.
    """
    try:
        if file_fd is not None:
            return os.pread(file_fd, max(0, length), offset)
        with path.open("rb") as fh:
            fh.seek(offset)
            return fh.read(length)
    except OSError:
        return None


def _verify_terminal_row_at(
    path: Path, marker_pos: int, size: int, *, file_fd: int | None = None
) -> bool:
    """Prove a COMPLETE top-level terminal journal row owns the marker at ``marker_pos``.

    Hunts backwards for the row start, requires it to begin at a line boundary,
    schema-matches the row header, cross-checks its ids against the path, and —
    the part that matters for a destructive/archival decision — requires the row
    to be **complete**: the row must terminate with a newline at/inside the
    file, so a journal truncated mid-row (the shape most likely to be the only
    copy of something) is NOT classified as terminal. Returns False when it
    cannot prove terminality (fail closed: a missed archive is safe).
    """
    hunt_start = max(0, marker_pos - _RETENTION_ROW_START_HUNT_BYTES - 1)
    # Read from the hunt window to EOF: the completeness check below must see the
    # row's terminating newline, which can sit beyond the marker in a large row.
    tail = _read_run_span(path, hunt_start, size - hunt_start, file_fd)
    if tail is None:
        return False
    search_end = marker_pos - hunt_start
    for _attempt in range(8):  # bounded: real headers sit immediately before the marker
        start_idx = tail.rfind(_RETENTION_ROW_START_BYTES, 0, search_end)
        if start_idx == -1:
            return False
        at_line_start = (
            tail[start_idx - 1 : start_idx] == b"\n" if start_idx > 0 else hunt_start == 0
        )
        if at_line_start:
            header = tail[start_idx : start_idx + _RETENTION_HEADER_MAX_BYTES]
            match = _RETENTION_HEADER_RE.match(header)
            if match:
                event_id, seq_text, row_run_id, row_session_id, terminal_flag = match.group(
                    1, 2, 3, 4, 5
                )
                if terminal_flag == b"true":
                    stem = path.stem.encode()
                    parent = path.parent.name.encode()
                    if row_run_id == stem and row_session_id == parent:
                        try:
                            seq = int(seq_text)
                        except ValueError:
                            return False
                        if event_id == f"{path.stem}:{seq}".encode():
                            # COMPLETENESS: the row must end with a newline
                            # before EOF, and it must parse as a standalone
                            # JSON object. A row truncated mid-write fails this
                            # and is treated as non-terminal.
                            nl = tail.find(b"\n", start_idx)
                            if nl == -1:
                                return False
                            row_bytes = tail[start_idx:nl]
                            try:
                                parsed = json.loads(row_bytes.decode("utf-8"))
                            except (UnicodeDecodeError, ValueError):
                                return False
                            if not isinstance(parsed, dict):
                                return False
                            # The row's terminal metadata must MATCH the shape
                            # the writer produces for this event — the same
                            # function `append_run_event` consults. A merely
                            # non-empty state is not enough: unknown states
                            # (e.g. "approval-pending"), states inconsistent
                            # with the event (done + "errored"), and
                            # active/resumed-style states must NOT classify as
                            # terminal, or an in-flight run could be archived.
                            expected_state = _terminal_state_for_event(
                                str(parsed.get("event") or ""), parsed.get("payload")
                            )
                            if expected_state is None:
                                return False
                            if parsed.get("terminal") is not True:
                                return False
                            if parsed.get("terminal_state") != expected_state:
                                return False
                            return True
                # A verified non-terminal / foreign header is not this file's
                # terminal row; keep walking earlier candidates.
        search_end = start_idx
    return False


def _journal_file_is_terminal(path: Path, size: int, *, file_fd: int | None = None) -> bool:
    """Return True when the run file provably contains a COMPLETE terminal row.

    Walks the file backwards in bounded chunks, stopping at the first VERIFIED
    terminal row — the common case (terminal row near EOF) reads one chunk. The
    backward walk matters: a multi-megabyte single row (giant ``apperror``
    payload) carries its marker inside its header, so the scan must cross the
    row to reach it. Files whose terminal row sits deeper than the scan budget,
    or whose candidate row is truncated, return False and are left alone.
    """
    if size <= 0:
        return False
    remaining = min(size, _RETENTION_VERIFY_MAX_BYTES)
    overlap = len(_RETENTION_MARKER_BYTES) - 1
    pos = size
    carry = b""
    carry_abs_start: int | None = None
    while remaining > 0 and pos > 0:
        span = min(_RETENTION_VERIFY_CHUNK_BYTES, remaining)
        span_start = max(0, pos - span)
        data = _read_run_span(path, span_start, pos - span_start, file_fd)
        if data is None:
            return False
        buf = data + carry
        data_len = len(data)
        search_end = len(buf)
        while True:
            idx = buf.rfind(_RETENTION_MARKER_BYTES, 0, search_end)
            if idx == -1:
                break
            if idx < data_len:
                abs_pos = span_start + idx
            elif carry_abs_start is not None:
                abs_pos = carry_abs_start + (idx - data_len)
            else:
                abs_pos = -1
            if abs_pos >= 0 and _verify_terminal_row_at(path, abs_pos, size, file_fd=file_fd):
                return True
            search_end = idx
        remaining -= pos - span_start
        carry = data[:overlap]
        carry_abs_start = span_start
        pos = span_start
    return False


def _resolve_retention_cap(
    env_name: str,
    setting_name: str,
    settings: dict,
    *,
    kind: type,
    default,
    minimum,
    maximum,
):
    """Resolve one cap: env var > settings.json > default (mirrors ``_resolve_session_ttl``).

    A value of 0 is valid and disables that one cap. An explicitly supplied
    value that cannot be parsed or is out of range DISABLES the cap (resolves to
    0) instead of falling through to the next source: a typo must never silently
    re-enable the operation the operator tried to change — an invalid archive
    TTL must not fall back to a finite settings value and delete archives, and a
    negative live cap must not fall back to the enabled defaults. An empty
    string counts as "not supplied" (container env passthrough commonly
    materialises unset variables as ``""``).
    """
    disabled = 0.0 if kind is float else 0
    for raw in (os.getenv(env_name), settings.get(setting_name)):
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        if isinstance(raw, bool):
            return disabled
        try:
            value = float(raw) if kind is float else int(str(raw).strip())
        except (TypeError, ValueError):
            return disabled
        if minimum <= value <= maximum:
            return value
        return disabled
    return default


def resolve_run_journal_retention_caps() -> dict:
    """Current retention caps as ``{"ttl_days", "max_runs_per_session", "max_bytes_per_session"}``."""
    settings: dict = {}
    try:
        from api.config import load_settings

        loaded = load_settings()
        if isinstance(loaded, dict):
            settings = loaded
    except Exception:
        # Retention must never depend on config import health; defaults stand.
        settings = {}
    return {
        "ttl_days": _resolve_retention_cap(
            _RETENTION_TTL_ENV,
            _RETENTION_TTL_SETTING,
            settings,
            kind=float,
            default=DEFAULT_RUN_JOURNAL_RETENTION_TTL_DAYS,
            minimum=0.0,
            maximum=_RETENTION_TTL_MAX_DAYS,
        ),
        "max_runs_per_session": _resolve_retention_cap(
            _RETENTION_MAX_RUNS_ENV,
            _RETENTION_MAX_RUNS_SETTING,
            settings,
            kind=int,
            default=DEFAULT_RUN_JOURNAL_RETENTION_MAX_RUNS_PER_SESSION,
            minimum=0,
            maximum=_RETENTION_MAX_RUNS_LIMIT,
        ),
        "max_bytes_per_session": _resolve_retention_cap(
            _RETENTION_MAX_BYTES_ENV,
            _RETENTION_MAX_BYTES_SETTING,
            settings,
            kind=int,
            default=DEFAULT_RUN_JOURNAL_RETENTION_MAX_BYTES_PER_SESSION,
            minimum=0,
            maximum=_RETENTION_MAX_BYTES_LIMIT,
        ),
        "archive_ttl_days": _resolve_retention_cap(
            _RETENTION_ARCHIVE_TTL_ENV,
            _RETENTION_ARCHIVE_TTL_SETTING,
            settings,
            kind=float,
            default=DEFAULT_RUN_JOURNAL_ARCHIVE_TTL_DAYS,
            minimum=0.0,
            maximum=_RETENTION_TTL_MAX_DAYS,
        ),
    }


def _cleanup_archive_temps(archive_fd: int) -> None:
    """Recover stray archive-directory debris left by an interrupted pass.

    Two shapes, both matched by their FULL anchored grammar:

      * ``.{run}.jsonl.gz.tmp.{pid}`` — an aborted archive attempt (the live
        file survived, so the temp is garbage). Matched as the FULL shape so a
        COMPLETED archive whose run id merely contains ``.gz.tmp.`` (e.g.
        ``r.gz.tmp.x.jsonl.gz``) is never deleted as debris;
      * ``.{canonical}.prune-claim.{pid}`` — a prune that was interrupted after
        claiming an entry (crash/power loss between ``rename`` and ``unlink``).
        The claimed entry may be the ONLY copy of that run, so it is RESTORED
        to its canonical name (never deleted); if the canonical name is
        occupied the claim is a redundant older copy and is dropped. The
        restore is serialized with the shared archive authority (a busy
        authority defers it to the next pass): it must never race a writer
        restoring/seeding from — or a prune claiming — the same entry.

    Both matchers are anchored end-to-end. An unanchored ``find`` on the claim
    marker also matched a CANONICAL archive whose run id contains the marker
    (``.r.jsonl.gz.prune-claim.999.jsonl.gz``), and recovery would rename that
    archive to a name its readers never resolve. The anchored claim grammar is
    suffix-disjoint from canonical names (which always end ``.jsonl.gz``), so
    no accepted run id can make one parse as the other.
    """
    try:
        names = sorted(os.listdir(archive_fd))
    except OSError:
        return
    for name in names:
        if _ARCHIVE_TEMP_RE.fullmatch(name):
            _unlink_archive_entry(name, archive_fd)
            continue
        m = _ARCHIVE_CLAIM_RE.fullmatch(name)
        if m is None:
            continue
        original = m.group("original")
        try:
            st = os.stat(name, dir_fd=archive_fd, follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        # A claim is only restorable when it is OLDER than the prune window —
        # a live prune holds its claim only for microseconds, so anything past
        # the settlement window is debris from an interrupted pass.
        if time.time() - float(st.st_mtime) < _RETENTION_MIN_QUIESCENT_SECONDS:
            continue
        # Serialize the restoration with the shared archive authority (the
        # same lock a re-seeding writer or a live prune holds): a claim a
        # writer is restoring from — or a canonical name a seed is about to
        # read — must not be raced. A busy authority defers this claim to the
        # next pass; a claim visible while holding is always crash debris (a
        # live prune holds the lock across [claim -> unlink]).
        with _flock_dir_exclusive(archive_fd, blocking=False) as holding:
            if not holding:
                continue
            _restore_prune_claim(name, original, archive_fd)


def _sweep_session_entries(
    session_root: Path,
    session_journal_dir: Path,
    session_fd: int,
    archive_fd: int,
    caps: dict,
    now: float,
    counters: dict,
    budget: dict,
    *,
    archive_root_fd: int = -1,
    chain_synced_before: bool = True,
) -> None:
    """Body of one session sweep; every operation is fd-relative to ``session_fd``.

    Listing, stat, classification reads, and the final archive move all act on
    the pinned directory handle, so nothing the pathname is swapped to mid-pass
    can redirect any of them.
    """
    try:
        names = sorted(os.listdir(session_fd))
    except OSError:
        counters["errors"] += 1
        return
    entries: list[tuple[str, os.stat_result]] = []
    for name in names:
        if not name.endswith(".jsonl"):
            continue
        # The run id must be a plain filename segment (the same character class
        # as session ids). A filename can never contain "/", but this also
        # rejects the "." / ".." shapes before they can reach `_archive_path`.
        if not _SAFE_ID_RE.fullmatch(name[: -len(".jsonl")]):
            continue
        try:
            st = os.stat(name, dir_fd=session_fd, follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        counters["files_scanned"] += 1
        entries.append((name, st))
    # Newest first: the caps keep the most recent runs live.
    entries.sort(key=lambda entry: (entry[1].st_mtime_ns, entry[0]), reverse=True)

    ttl_days = float(caps["ttl_days"])
    max_runs = int(caps["max_runs_per_session"])
    max_bytes = int(caps["max_bytes_per_session"])
    retained_bytes = 0
    size_cap_exceeded = False
    # Runs the persisted session still needs for recovery stay LIVE: a release that predates the archive format
    # (rolling back to v0.52.492, for one) reads only live journals, so archiving the one copy of a pending answer
    # would lose it there. Read lazily, once per session, only when a run is due for archival.
    session_refs = None
    for rank, (name, st) in enumerate(entries):
        size = int(st.st_size)
        archived = False
        if budget["remaining"] > 0:
            age_seconds = now - float(st.st_mtime)
            # Settlement window: never archive a file a writer may still be
            # appending to (post-terminal `metering` / `stream_end` rows arrive
            # around the terminal row) or a client may still be reconnecting to.
            if age_seconds >= _RETENTION_MIN_QUIESCENT_SECONDS:
                over_ttl = ttl_days > 0 and age_seconds > ttl_days * 86400.0
                over_count = max_runs > 0 and rank >= max_runs
                # Size cap: archive from the newest-first prefix once the retained
                # budget would be exceeded, and keep archiving everything older
                # than the first overflow (sticky) so the live set is a contiguous
                # newest-first prefix. The newest run (rank 0) is exempt so a
                # session always keeps its most recent anchor; the TTL still
                # archives it once it is old enough.
                over_size = False
                if max_bytes > 0 and rank > 0:
                    if size_cap_exceeded or (retained_bytes + size) > max_bytes:
                        size_cap_exceeded = True
                        over_size = True
                if over_ttl or over_count or over_size:
                    if session_refs is None:
                        session_refs = _session_sidecar_run_refs(
                            session_root, session_journal_dir.name, any_marker_keeps_all=False
                        )
                    if session_refs is _KEEP_ALL_RUNS or name[: -len(".jsonl")] in session_refs:
                        counters["retained_referenced"] += 1
                    else:
                        archived = _try_archive_entry(
                            session_root,
                            session_journal_dir,
                            name,
                            st,
                            session_fd,
                            archive_fd,
                            counters,
                            size,
                            age_seconds,
                            budget,
                            archive_root_fd=archive_root_fd,
                            chain_synced_before=chain_synced_before,
                        )
        if not archived:
            # Everything that stays live — including a run that could not be
            # proven terminal — counts against the per-session budget.
            retained_bytes += size


def _try_archive_entry(
    session_root: Path,
    session_journal_dir: Path,
    name: str,
    st: os.stat_result,
    session_fd: int,
    archive_fd: int,
    counters: dict,
    size: int,
    age_seconds: float,
    budget: dict,
    *,
    archive_root_fd: int = -1,
    chain_synced_before: bool = True,
) -> bool:
    """Attempt to archive one eligible run; True when it was archived.

    ``chain_synced_before`` is False when the archive root/session directory was
    freshly created but its parent could not be synced: the durability gate then
    keeps the live file, because the new directory NAME (and everything under it)
    could vanish across a crash.
    """
    try:
        file_fd = os.open(name, os.O_RDONLY | _O_NOFOLLOW, dir_fd=session_fd)
    except OSError:
        return False
    try:
        if not _journal_file_is_terminal(
            session_journal_dir / name, int(st.st_size), file_fd=file_fd
        ):
            counters["retained_open"] += 1
            return False
    finally:
        try:
            os.close(file_fd)
        except OSError:
            pass
    # Archive under the same per-path lock appends use, so a trailing write
    # either lands before (identity changes -> skip) or waits until the move is
    # done. NOTE: the seq/summary caches are intentionally NOT evicted here —
    # `_read_jsonl` merges the archive back in, so a hypothetical post-archive
    # append still continues seqs correctly (N+1, not a restart at 1).
    path = session_journal_dir / name
    with _lock_for(path):
        archived_bytes = _archive_run_file(
            path,
            _archive_path(session_journal_dir.name, path.stem, session_root),
            session_fd,
            archive_fd,
            _stat_signature(st),
            archive_root_fd=archive_root_fd,
            chain_synced_before=chain_synced_before,
        )
        if archived_bytes > 0:
            # Cached summary keyed on the (now gone) live file is stale; drop it
            # so the next read re-derives from the archive.
            # `_summary_cache_signature` also falls back to the archive, so a
            # later read re-caches correctly.
            _discard_cached_summary(path)
    if archived_bytes > 0:
        counters["archived_files"] += 1
        counters["archived_bytes"] += archived_bytes
        budget["remaining"] -= archived_bytes
        logger.debug(
            "Run-journal retention archived %s (%s bytes, age %.1fd)",
            path,
            archived_bytes,
            age_seconds / 86400.0,
        )
        return True
    counters["skipped_files"] += 1
    return False


def _open_archive_dir(session_root: Path, session_id: str) -> tuple[int, int]:
    """Open (creating if needed) the pinned archive dir for a session.

    Returns ``(root_fd, session_fd)`` — both pinned with ``O_NOFOLLOW`` (the
    session entry via openat against the pinned root), so a symlinked
    ``_run_journal_archive`` cannot make the sweep move a run out of the journal
    tree — where the containment-checked readers would then refuse it and
    recovery would silently see no events. The root handle is returned too so the
    durability gate can sync the whole directory chain that leads to a new entry,
    together with ``parent_synced``: False means the root was freshly created but
    its PARENT (``sessions/``) could not be synced, so the gate must keep the
    live file until that name is durable.

    Raises OSError when it cannot be pinned; the caller treats that as
    "skip this run" (fail closed).
    """
    opened = _open_archive_root_no_follow(session_root, create=True)
    if opened is None:
        raise OSError("cannot open archive root")
    root_fd, parent_synced = opened
    session_fd = None
    try:
        session_created = False
        try:
            os.mkdir(session_id, 0o700, dir_fd=root_fd)
            session_created = True
        except OSError:
            pass
        session_fd = os.open(session_id, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=root_fd)
        return root_fd, session_fd, (parent_synced and (not session_created or _fsync_dir_via_fd(root_fd)))
    except OSError:
        try:
            os.close(root_fd)
        except OSError:
            pass
        raise OSError(f"cannot open archive dir for session {session_id}") from None


def _fsync_dir_via_fd(dir_fd: int) -> bool:
    """fsync an already-pinned directory handle; False on failure."""
    try:
        os.fsync(dir_fd)
        return True
    except OSError:
        logger.debug("Run-journal directory fsync failed (fd %s)", dir_fd, exc_info=True)
        return False


def _sweep_run_journal_session(
    session_root: Path,
    journal_root_fd: int,
    session_name: str,
    caps: dict,
    now: float,
    counters: dict,
    budget: dict,
) -> None:
    """Archive eligible runs inside one session's journal dir.

    The session directory is opened RELATIVE to the pinned live-root handle
    (``O_NOFOLLOW``), so neither a symlinked session entry nor a root pathname
    swapped after the pin can redirect anything: the pass acts on the directory
    the root handle names. Inside, every stat, classification read, and move is
    fd-relative to the session handle, so a swap of any pathname part-way
    through cannot redirect those either. Sessions that cannot be opened are
    skipped (fail closed).
    """
    try:
        session_fd = os.open(
            session_name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=journal_root_fd
        )
    except OSError:
        return
    session_journal_dir = session_root / RUN_JOURNAL_DIR_NAME / session_name
    archive_fd = -1
    archive_root_fd = -1
    chain_synced = True
    try:
        archive_root_fd, archive_fd, chain_synced = _open_archive_dir(
            session_root, session_name
        )
        _cleanup_archive_temps(archive_fd)
        _sweep_session_entries(
            session_root,
            session_journal_dir,
            session_fd,
            archive_fd,
            caps,
            now,
            counters,
            budget,
            archive_root_fd=archive_root_fd,
            chain_synced_before=chain_synced,
        )
    except OSError:
        pass
    finally:
        for fd in (archive_fd, archive_root_fd, session_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _live_run_state_locked(
    live_root: Path, session_name: str, run_stem: str, holder: dict
) -> str:
    """Three-state live state for ``<session>/<run_stem>.jsonl`` — under the lock.

    Callers MUST hold ``_lock_for`` for that run's live path. The state is
    (re)read HERE, inside that lock, because anything the prune learned earlier
    in the pass can be stale by now: a writer may have created the live root,
    the session directory, or the run's suffix since. ``holder`` caches the
    live-root fd for the whole prune; when the root was absent at pass start,
    the pin is retried here — still under the lock — so a tree created
    mid-pass is seen before any destructive step.

    Returns ``"present"`` / ``"absent"`` / ``"unknown"``; only a confirmed
    ``"absent"`` (``FileNotFoundError`` at every level, observed under the
    lock) may let the caller prune. A symlinked or unreadable root/session is
    ``"unknown"`` and keeps the archive (fail closed).
    """
    fd = int(holder.get("fd", -1))
    if fd < 0:
        try:
            fd = os.open(str(live_root), os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
        except FileNotFoundError:
            return "absent"
        except OSError:
            return "unknown"
        holder["fd"] = fd
    try:
        session_fd = os.open(
            session_name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=fd
        )
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unknown"
    try:
        return _entry_state_at(session_fd, f"{run_stem}.jsonl")
    finally:
        try:
            os.close(session_fd)
        except OSError:
            pass


def _recover_archive_claims(session_root: Path) -> None:
    """Restore/clear stale archive debris across EVERY archived session.

    Claim recovery (and stray-temp cleanup) must not depend on live-session
    enumeration: a session that exists only in the archive — its live
    directory was removed, or this machine never had one — is not visited by
    the per-session sweep, so a claim left by an interrupted prune would hide
    the run's ONLY copy under a dot-prefixed name forever. This walks the
    pinned archive root directly (independent of the live root and of the
    sweep's live-root early return), taking each session's lock
    non-blockingly so an in-flight deletion is skipped, not raced.
    """
    opened = _open_archive_root_no_follow(session_root)
    if opened is None:
        return
    root_fd, _parent_synced = opened
    try:
        try:
            names = sorted(os.listdir(root_fd))
        except OSError:
            return
        for name in names:
            if name.startswith(".") or not _SAFE_ID_RE.fullmatch(name):
                continue  # dot-prefixed: this module's own deletion debris
            session_lock = _session_lock_for(session_root, name)
            if not session_lock.acquire(blocking=False):
                continue
            try:
                try:
                    st = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISDIR(st.st_mode):
                    continue
                try:
                    session_fd = os.open(
                        name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=root_fd
                    )
                except OSError:
                    continue
                try:
                    _cleanup_archive_temps(session_fd)
                finally:
                    try:
                        os.close(session_fd)
                    except OSError:
                        pass
            finally:
                session_lock.release()
    finally:
        try:
            os.close(root_fd)
        except OSError:
            pass


_KEEP_ALL_RUNS = object()


def _session_sidecar_run_refs(session_root: Path, session_id: str, *, any_marker_keeps_all: bool = True):
    """The run ids the persisted session still needs, read once: a set, or ``_KEEP_ALL_RUNS``.

    ``_KEEP_ALL_RUNS`` when the sidecar exists but is not a plain, readable, parseable file (an unreadable reference
    is UNKNOWN, not absent), and for a recovery marker: any marker when ``any_marker_keeps_all`` (the archive-TTL
    prune guard's long-standing rule), otherwise only a marker without a ``_journal_retry_stream_id``. The lazy
    retry reads exactly that run, in every release since the marker gained the id, so a marker WITH the id adds just
    that run: a marker can stay flagged forever behind a later normal assistant turn (the retry stops at that turn),
    and keep-all would then switch the live-journal caps off for the session. An empty set only for a CONFIRMED
    missing sidecar, or one that references no run. See ``_session_sidecar_keeps_run`` for why each field counts.
    """
    sidecar = session_root / f"{session_id}.json"
    try:
        st = sidecar.lstat()
    except FileNotFoundError:
        return frozenset()
    except OSError:
        return _KEEP_ALL_RUNS
    if not stat.S_ISREG(st.st_mode):
        return _KEEP_ALL_RUNS
    try:
        raw = sidecar.read_text(encoding="utf-8")
    except FileNotFoundError:
        return frozenset()
    except OSError:
        return _KEEP_ALL_RUNS
    try:
        data = json.loads(raw)
    except ValueError:
        return _KEEP_ALL_RUNS
    if not isinstance(data, dict):
        return _KEEP_ALL_RUNS
    refs = set()
    active = str(data.get("active_stream_id") or "")
    if active:
        refs.add(active)
    for message in data.get("messages") or []:
        if not isinstance(message, dict):
            continue
        retry = str(message.get("_journal_retry_stream_id") or "")
        if message.get("_pending_journal_recovery") and (any_marker_keeps_all or not retry):
            return _KEEP_ALL_RUNS
        if retry:
            refs.add(retry)
    return frozenset(refs)


def _session_sidecar_keeps_run(session_root: Path, session_id: str, run_id: str) -> bool:
    """True while the persisted session still needs this run's journal.

    A crash or restart leaves ``active_stream_id`` / ``pending_user_message``
    set on the session sidecar, and the answer is recovered lazily on the
    session's next full load (``_repair_stale_pending`` ->
    ``_append_journaled_partial_output``). Until then the run journal — possibly
    already archived — holds the ONLY copy, so an archive-TTL prune must keep
    it. The same applies while any message still carries the recovery marker or
    a retry pointer at this run.

    Fail closed: a sidecar that exists but is not a plain, readable, parseable
    file keeps the archive (an unreadable reference is UNKNOWN, not absent).
    Only a CONFIRMED missing sidecar — the session was deleted, so nothing can
    ever recover from the archive — lets the prune proceed.
    """
    refs = _session_sidecar_run_refs(session_root, session_id)
    return refs is _KEEP_ALL_RUNS or str(run_id) in refs


def _prune_run_journal_archive(session_root: Path, caps: dict, now: float, counters: dict) -> None:
    """Delete archived runs older than the archive TTL (the ONLY destructive step).

    Disabled by default (`archive_ttl_days = 0`), so a stock install never
    deletes anything the retention feature touched.

    Every entry is reached through PINNED, no-follow handles: the archive root
    is pinned once, each session directory is opened relative to it with
    ``O_NOFOLLOW``, and pruning happens fd-relatively inside that handle. A
    symlinked archive root or session directory therefore cannot make the prune
    delete files outside the journal tree.

    An archive is pruned ONLY when its run has no live counterpart: the live
    journal is append-only, so a run whose archive was written and then grew
    again has a newer LIVE suffix whose seqs continue from the archived prefix.
    Pruning that prefix would make the surviving rows noncontiguous and session
    replay would fail with ``replay_noncontiguous``. The check and the prune
    run under the run's writer lock, so an append cannot slip between them.

    The live-counterpart check pins the LIVE ROOT once (``O_NOFOLLOW``) and
    opens each session relative to that handle: resolving ``_run_journal/<sid>``
    through the mutable pathname would let a swapped root substitute a foreign
    tree, conclude the run has no live suffix, and delete the stored prefix.
    A live root that is present but cannot be pinned (symlink, unopenable)
    keeps every archive — a prune must fail closed.
    """
    ttl_days = float(caps.get("archive_ttl_days") or 0.0)
    if ttl_days <= 0:
        return
    if not _prune_authority_possible():
        # No cross-process archive authority (no dir_fd support, or no flock):
        # the delete could race a writer that must re-seed from this same
        # archive — its live file may not exist yet, so the live inode cannot
        # coordinate it. Fail closed: never prune where the authority is
        # missing (mirrors the sweep's own backend gates).
        logger.info(
            "Run-journal archive prune disabled: cross-process archive authority is unavailable"
        )
        return
    live_root = session_root / RUN_JOURNAL_DIR_NAME
    # Pin the LIVE root once for the whole prune. When it exists but cannot be
    # pinned, skip pruning entirely (fail closed): the live-counterpart check
    # is what protects live suffix pairs, so it may not run on an untrusted
    # pathname.
    live_root_fd = -1
    try:
        if live_root.exists() or live_root.is_symlink():
            live_root_fd = _open_dir_no_follow(live_root)
            if live_root_fd is None:
                return
    except OSError:
        return
    opened = _open_archive_root_no_follow(session_root)
    if opened is None:
        try:
            os.close(live_root_fd)
        except OSError:
            pass
        return
    root_fd, _parent_synced = opened
    try:
        try:
            names = sorted(os.listdir(root_fd))
        except OSError:
            return
        cutoff = now - ttl_days * 86400.0
        for name in names:
            if not _SAFE_ID_RE.fullmatch(name):
                continue
            session_fd = None
            try:
                session_fd = os.open(
                    name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=root_fd
                )
            except OSError:
                continue
            # The live state is read INSIDE each run's writer lock below (via
            # `_live_run_state_locked`). Anything captured earlier — even a
            # session handle opened just before this lock — is already stale:
            # a writer can create the live root, the session directory, and
            # the run's suffix at any moment, and a check against that stale
            # view misses it and prunes the archived prefix out from under
            # its live suffix. `holder` caches the live-root pin for the
            # whole prune; a root that was absent at pass start (fd -1) is
            # re-pinned under the lock so a tree created mid-pass is seen.
            holder = {"fd": live_root_fd}
            try:
                for entry in sorted(os.listdir(session_fd)):
                    if not entry.endswith(".jsonl.gz"):
                        continue
                    run_stem = entry[: -len(".jsonl.gz")]
                    try:
                        st = os.stat(entry, dir_fd=session_fd, follow_symlinks=False)
                    except OSError:
                        continue
                    if float(st.st_mtime) >= cutoff:
                        continue
                    # Keep the archive while the run still has live rows: a
                    # prefix must not be pruned out from under a live suffix.
                    # Only a CONFIRMED absence observed UNDER the writer lock
                    # may proceed to the destructive step: an unreadable or
                    # symlinked live state is UNKNOWN and keeps the archive
                    # (fail closed).
                    #
                    # The [re-check -> delete] step also runs under the CROSS-
                    # PROCESS archive authority (a flock on this session
                    # directory handle — the same object a re-seeding writer
                    # locks via `_archive_run_authority`). The live file is
                    # ABSENT here by definition, so the writer's live-inode
                    # flock cannot coordinate it: without this lock a writer
                    # could seed from the archive (committing a suffix) inside
                    # the window between the check and the unlink, and the
                    # delete would split prefix from suffix permanently.
                    #
                    # Lock ORDER mirrors the writer (`_lock_for` first, then
                    # the archive authority) so the two can never deadlock, and
                    # the authority take is non-blocking: a busy authority
                    # (another process seeding/pruning) just keeps the archive
                    # this pass.
                    live_path = live_root / name / f"{run_stem}.jsonl"
                    with _lock_for(live_path):
                        with _flock_dir_exclusive(session_fd, blocking=False) as holding:
                            if not holding:
                                # Cannot take the authority: leave the archive.
                                continue
                            if (
                                _live_run_state_locked(live_root, name, run_stem, holder)
                                != "absent"
                            ):
                                continue
                            # The live file may be gone while the SESSION still
                            # needs the run: a crash or restart leaves the
                            # sidecar pointing at it and the answer is recovered
                            # lazily on the session's next full load. The
                            # archive is the only remaining copy until then.
                            if _session_sidecar_keeps_run(session_root, name, run_stem):
                                continue
                            # Identity is re-asserted inside the unlink (see
                            # `_prune_archive_entry`): a name republished since
                            # the age check must survive.
                            if _prune_archive_entry(entry, st, session_fd):
                                counters["pruned_archives"] += 1
            finally:
                fd = int(holder.get("fd", -1))
                if fd >= 0 and fd != live_root_fd:
                    # Re-pinned mid-pass: close it here. The outer finally
                    # still owns (and closes) the pass-start pin.
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if session_fd is not None:
                    try:
                        os.close(session_fd)
                    except OSError:
                        pass
    finally:
        for fd in (root_fd, live_root_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


def sweep_run_journal(
    *,
    session_dir: Path | None = None,
    ttl_days: float | None = None,
    max_runs_per_session: int | None = None,
    max_bytes_per_session: int | None = None,
    now: float | None = None,
) -> dict:
    """Archive run journals past the age / count / size caps (#7613).

    An archive, not a delete: eligible runs are compressed into
    ``_run_journal_archive/`` and the live file is only dropped once the
    compressed copy is proven to decompress back to the exact bytes. Read paths
    fall back to the archive, so a wrong classification stays recoverable.
    Non-terminal runs are never touched. Caps may be passed explicitly (0
    disables one cap; tests rely on this) or left ``None`` to resolve env var >
    settings.json > default via ``resolve_run_journal_retention_caps``.

    Returns a counters dict (``archived_files``, ``archived_bytes``,
    ``files_scanned``, ``retained_open``, ``pruned_archives``,
    ``sessions_scanned``, ``skipped_files``, ``errors``, ``caps``).
    """
    root = Path(session_dir) if session_dir is not None else _default_session_dir()
    caps = resolve_run_journal_retention_caps()
    if ttl_days is not None:
        caps["ttl_days"] = max(0.0, float(ttl_days))
    if max_runs_per_session is not None:
        caps["max_runs_per_session"] = max(0, int(max_runs_per_session))
    if max_bytes_per_session is not None:
        caps["max_bytes_per_session"] = max(0, int(max_bytes_per_session))
    counters = {
        "archived_files": 0,
        "archived_bytes": 0,
        "files_scanned": 0,
        "retained_open": 0,
        "retained_referenced": 0,
        "pruned_archives": 0,
        "sessions_scanned": 0,
        "skipped_files": 0,
        "errors": 0,
        "caps": dict(caps),
    }
    journal_root = root / RUN_JOURNAL_DIR_NAME
    if not _DIR_FD_OK:
        # Fail closed: pinned directory-relative operations are what make the
        # move race-safe. Where the platform cannot provide them (Windows),
        # retention is disabled entirely rather than falling back to path-based
        # moves a directory swap can redirect.
        logger.info(
            "Run-journal retention disabled: this platform has no dir_fd support "
            "(pinned-directory moves unavailable)"
        )
        return counters
    if _fcntl is None and _msvcrt is None:
        # No cross-process lock backend: appends cannot coordinate with an
        # archive, so an unlink here could detach a writer's inode (data loss).
        # Fail closed — sweep nothing until a lock backend is available.
        logger.info(
            "Run-journal retention disabled: cross-process run journal locking "
            "is unavailable on this platform"
        )
        return counters
    # Pin the LIVE journal root with O_NOFOLLOW for the whole pass. Refusing a
    # symlinked root matters: following one would sweep ANOTHER tree's journal
    # (archiving its runs into this profile's archive and removing the foreign
    # originals), and a root swapped part-way through cannot redirect anything
    # because enumeration and every per-session open go through this handle.
    journal_root_fd = _open_dir_no_follow(journal_root)
    if journal_root_fd is None:
        # No live root (or it cannot be trusted): the archival sweep has
        # nothing to do, but archive-only recovery still must run — a claim
        # left by an interrupted prune in a session that exists ONLY in the
        # archive would otherwise stay hidden forever.
        try:
            _recover_archive_claims(root)
        except Exception:
            counters["errors"] += 1
            logger.warning("Run-journal archive claim recovery failed", exc_info=True)
        return counters
    try:
        try:
            names = sorted(os.listdir(journal_root_fd))
        except OSError:
            counters["errors"] += 1
            return counters
        session_names: list[str] = []
        for name in names:
            # Dot-prefixed entries are this module's own in-progress deletion
            # debris (``.<sid>.delete-claim.*``); they are not sessions and must
            # never be archived or swept as one.
            if name.startswith(".") or not _SAFE_ID_RE.fullmatch(name):
                continue
            try:
                st = os.stat(name, dir_fd=journal_root_fd, follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISDIR(st.st_mode):
                continue
            session_names.append(name)
        sweep_now = time.time() if now is None else float(now)
        budget = {"remaining": _RETENTION_ARCHIVE_BYTES_PER_SWEEP}
        with _SWEEP_RUN_LOCK:
            for session_name in session_names:
                counters["sessions_scanned"] += 1
                # Skip a session whose deletion is in flight: publishing an
                # archive into it would race that deletion (and, if it landed
                # after the deletion's final sweep of the directory, leave a
                # recoverable transcript behind). Non-blocking, so the sweep
                # never waits on a deletion either.
                session_lock = _session_lock_for(root, session_name)
                if not session_lock.acquire(blocking=False):
                    counters["skipped_files"] += 1
                    continue
                try:
                    _sweep_run_journal_session(
                        root, journal_root_fd, session_name, caps, sweep_now, counters, budget
                    )
                except Exception:
                    counters["errors"] += 1
                    logger.warning(
                        "Run-journal retention sweep failed for session %s",
                        session_name,
                        exc_info=True,
                    )
                finally:
                    session_lock.release()
            try:
                _prune_run_journal_archive(root, caps, sweep_now, counters)
            except Exception:
                counters["errors"] += 1
                logger.warning("Run-journal archive prune failed", exc_info=True)
            # Recovery also covers sessions that exist ONLY in the archive
            # while other sessions are live: the per-session sweep above only
            # visits live-enumerated sessions, so it cannot see them.
            try:
                _recover_archive_claims(root)
            except Exception:
                counters["errors"] += 1
                logger.warning("Run-journal archive claim recovery failed", exc_info=True)
    finally:
        try:
            os.close(journal_root_fd)
        except OSError:
            pass
    if counters["archived_files"]:
        logger.info(
            "Run-journal retention archived %d file(s) / %d bytes across %d session(s)",
            counters["archived_files"],
            counters["archived_bytes"],
            counters["sessions_scanned"],
        )
    return counters


def run_journal_sweep_enabled() -> bool:
    """False when ``HERMES_WEBUI_RUN_JOURNAL_SWEEP`` is set to a disabled value."""
    raw = os.getenv(RUN_JOURNAL_SWEEP_ENV, "").strip().lower()
    return raw not in _SWEEP_DISABLED_VALUES


def maybe_sweep_run_journal(now: float | None = None) -> dict | None:
    """Run one retention sweep if due; return its counters, or None when not due.

    Called from the shared maintenance tick in ``api.background_process``
    alongside the SessionChannel reaper — the sweep is hourly and never runs on
    any request path. Gating state lives here so any caller — the tick, a test,
    a manual invocation — shares it.
    """
    global _SWEEP_LAST_STARTED
    if not run_journal_sweep_enabled():
        return None
    tick_now = time.time() if now is None else float(now)
    with _SWEEP_THREAD_LOCK:
        if _SWEEP_LAST_STARTED is None:
            # Fresh process: arm so the first pass is due after
            # RETENTION_FIRST_SWEEP_DELAY_SECS (never during boot itself),
            # then one sweep per RETENTION_SWEEP_INTERVAL_SECS after that.
            _SWEEP_LAST_STARTED = tick_now - (
                RETENTION_SWEEP_INTERVAL_SECS - RETENTION_FIRST_SWEEP_DELAY_SECS
            )
            return None
        if tick_now - _SWEEP_LAST_STARTED < RETENTION_SWEEP_INTERVAL_SECS:
            return None
        _SWEEP_LAST_STARTED = tick_now
    try:
        return sweep_run_journal()
    except Exception:
        logger.warning("Run-journal retention sweep failed", exc_info=True)
        return None


def _reset_run_journal_sweep_schedule() -> None:
    """Forget the sweep schedule so the next due-check re-arms the boot delay.

    Used by tests to prove the first-pass delay independently of process age.
    """
    global _SWEEP_LAST_STARTED
    with _SWEEP_THREAD_LOCK:
        _SWEEP_LAST_STARTED = None


def stale_interrupted_event(session_id: str, run_id: str, *, after_seq: int | None = None) -> dict | None:
    summary = latest_run_summary(session_id, run_id)
    if summary.get("terminal") or not summary.get("event_count"):
        return None
    seq = int(summary.get("last_seq") or 0) + 1
    if after_seq is not None and seq <= int(after_seq):
        return None
    payload = {
        "type": "interrupted",
        "recovery_control": True,
        "message": "The live worker stopped before this run finished.",
        "hint": "The transcript was restored to the last journaled event. Start a new turn if you still need the task to continue.",
        "session_id": session_id,
        "stream_id": run_id,
        "journal_last_seq": summary.get("last_seq"),
    }
    return {
        "version": 1,
        "event_id": f"{run_id}:{seq}",
        "seq": seq,
        "run_id": run_id,
        "session_id": session_id,
        "event": "apperror",
        "type": "apperror",
        "created_at": time.time(),
        "terminal": True,
        "terminal_state": "lost-worker-bookkeeping",
        "payload": payload,
        "synthetic": True,
    }
