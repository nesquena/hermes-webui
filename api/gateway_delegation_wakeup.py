"""Wake WebUI sessions for async-delegation completions delivered by the Gateway.

With the Gateway chat backend the agent runs in the Gateway process, so its
``async_delegation`` completions never reach this process's
``process_registry.completion_queue`` (``api.background_process`` drain).
For api_server sessions the Gateway instead persists each completion as a
delivery row in the profile's state.db (``display_kind`` ``async_delegation_complete``,
or ``hidden`` for presentation-suppressed notices) and deliberately starts no turn: the client owns the next turn
(``gateway.wake.persist_delegation_delivery``). Without a consumer here the
parent agent only sees the result when the user next types.

This poller leases those rows with the Agent's reservation API
(``SessionDB.reserve_caller_history_deliveries``, or the storage interface's
``handle.messages.reserve_caller_history_deliveries``) when present, or tracks
consumed row IDs on the WebUI sidecar (with read-only ``state.db`` queries that
check for newer active assistant turns across the compression lineage) on
upstream Hermes Agents that only expose ``append_delegation_delivery``. It
copies each result once into
the session's model-facing ``context_messages`` (keyed by row id, tagged
``_source: process_wakeup`` so the transcript shows it as a wakeup notice, not a
user turn), and starts a wakeup turn whose prompt is a FIXED nudge. The results
and the lease (``delegation_reservation``, bound to the wake turn's stream id)
are written by ``start_session_turn``'s ``on_admitted`` hook, under the session
lock, in the same save that admits the wake turn: a turn that loses the race to
a human send publishes nothing. Only the worker of THAT stream settles the
lease: committed once the Gateway accepts the run (runs API: run id admitted;
legacy transport: response opened), released if the turn ends before that. The
sidecar keeps the lease until settlement succeeds; a failed database commit is
retried by the next poll. A restart before settlement reattaches the run and
settles it, or the lease expires and the next poll retries. Refused wakes, and
wakes the Gateway never accepted, back off per session.
Without either the lease API or ``append_delegation_delivery`` the poller stays
inert.
Rows rewound away (``active = 0``) are never scanned, and rows that predate the
session's last clear/truncation (``delegation_cutoff_ts``) are retired, not published.
"""
from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

POLL_INTERVAL_S = 5.0
BACKOFF_MAX_S = 300.0
RESERVATION_OWNER = "hermes-webui"
RESERVATION_TTL_S = 120.0
WAKE_PROMPT = ("[IMPORTANT: A delegated subagent is reporting back. Its result is already in your "
               "conversation history above; review it and continue the task. If that result carries "
               "recovery evidence (an owner exit, a \"Last persisted unit status\" line, a RE-DISPATCH "
               "list), read it first: keep the results it recorded, resume only the work it lists as "
               "unfinished, starting each from its transcript tail and existing worktree, and do not "
               "retry a side effect whose outcome is unrecorded.]")
_LEASE_API = ("reserve_caller_history_deliveries", "commit_caller_history_deliveries",
                 "release_caller_history_deliveries")
# Rows older than this at first sight are left for the next user turn to fold.
MAX_ROW_AGE_S = 6 * 3600
_MAX_CONSUMED_IDS = 512

_THREAD: threading.Thread | None = None
_STOP = threading.Event()
_LOCK = threading.Lock()
_BACKOFF: dict[tuple[str, str], tuple[int, float]] = {}  # (db, state sid) -> (failures, retry at)
_FLOOR: dict[str, int] = {}  # db -> lowest message id the next poll scans (rowid high-water mark)
_UNOWNED: dict[str, set[str]] = {}  # db -> state sids with no WebUI sidecar of that profile: never pin the floor
_SIDECAR_SESSION_FLOOR: dict[str, dict[str, int]] = {}  # db -> {state sid: highest settled delivery row id}

_PENDING_SQL = (
    "SELECT session_id, MIN(id) FROM messages NOT INDEXED WHERE id >= ? AND role = 'user'"
    " AND display_kind IN ('async_delegation_complete', 'hidden') AND COALESCE(active, 1) = 1"
    " AND coalesce(json_extract(display_metadata, '$.delegation_id'), '') != ''"
    " AND json_extract(display_metadata, '$.caller_history_consumed') IS NULL"
    " AND timestamp >= ? GROUP BY session_id"
)
_PENDING_ROWS_SQL = (
    "SELECT id, session_id FROM messages NOT INDEXED WHERE id >= ? AND role = 'user'"
    " AND display_kind IN ('async_delegation_complete', 'hidden') AND COALESCE(active, 1) = 1"
    " AND coalesce(json_extract(display_metadata, '$.delegation_id'), '') != ''"
    " AND json_extract(display_metadata, '$.caller_history_consumed') IS NULL"
    " AND timestamp >= ? ORDER BY id"
)


def _profile_state_dbs() -> list[tuple[str, Path]]:
    from api.profiles import _DEFAULT_HERMES_HOME

    base = Path(_DEFAULT_HERMES_HOME)
    out = [("default", base / "state.db")]
    profiles_dir = base / "profiles"
    if profiles_dir.is_dir():
        out += [(p.name, p / "state.db") for p in sorted(profiles_dir.iterdir()) if p.is_dir()]
    return [(name, path) for name, path in out if path.is_file()]


def _pending_session_ids(db_path: Path, since: float) -> list[str]:
    """Sessions with pending deliveries. Scans only ids >= the lowest id still pending
    last time (a rowid range), so the steady-state poll is O(new rows), not O(table)."""
    import sqlite3

    key = str(db_path)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        top = conn.execute("SELECT coalesce(max(id), 0) FROM messages").fetchone()[0]
        rows = conn.execute(_PENDING_SQL, (_FLOOR.get(key, 0), since)).fetchall()
    finally:
        conn.close()
    # Rows stay pending until committed, so the lowest pending id is a safe floor. Rows of sessions this
    # poller never wakes (no sidecar of the profile) would pin it forever, so they are left out.
    unowned = _UNOWNED.get(key, ())
    _FLOOR[key] = min((r[1] for r in rows if r[0] not in unowned), default=top + 1)
    return [r[0] for r in rows]


def _pending_session_ids_sidecar(db_path: Path, since: float) -> list[str]:
    """Read-only rowid-range scan for sidecar-tracked wakeups (no state.db writes)."""
    import sqlite3

    key = str(db_path)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        top = int(conn.execute("SELECT coalesce(max(id), 0) FROM messages").fetchone()[0] or 0)
        if top < _FLOOR.get(key, 0) - 1:
            _FLOOR.pop(key, None)
            _SIDECAR_SESSION_FLOOR.pop(key, None)
        rows = conn.execute(_PENDING_ROWS_SQL, (_FLOOR.get(key, 0), since)).fetchall()
    finally:
        conn.close()
    settled = _SIDECAR_SESSION_FLOOR.get(key, {})
    unowned = _UNOWNED.get(key, ())
    pending = [(int(rid), str(sid)) for rid, sid in rows if int(rid) > settled.get(str(sid), 0)]
    _FLOOR[key] = min((rid for rid, sid in pending if sid not in unowned), default=top + 1)
    out: list[str] = []
    seen: set[str] = set()
    for _rid, sid in pending:
        if sid not in seen:
            seen.add(sid)
            out.append(sid)
    return out


class _StoreLeaseDB:
    """Caller-history delivery lease verbs over an ``open_persistence`` handle."""

    def __init__(self, handle):
        self._handle = handle

    def reserve_caller_history_deliveries(self, session_id, owner, ttl_seconds, limit=None):
        return self._handle.messages.reserve_caller_history_deliveries(
            session_id, owner, ttl_seconds, limit=limit
        )

    def commit_caller_history_deliveries(self, reservation_token_or_ids, owner):
        return self._handle.messages.commit_caller_history_deliveries(
            reservation_token_or_ids, owner
        )

    def release_caller_history_deliveries(
        self, session_id=None, row_ids=None, *, reservation_token=None, owner=None
    ):
        return self._handle.messages.release_caller_history_deliveries(
            session_id, row_ids, reservation_token=reservation_token, owner=owner
        )

    def close(self) -> None:
        self._handle.close()


def _session_db_cls():
    from hermes_state import SessionDB

    return SessionDB


def _has_lease_api(obj) -> bool:
    return obj is not None and all(callable(getattr(obj, name, None)) for name in _LEASE_API)


def _storage_lease_api_available() -> bool:
    try:
        from persistence.conversation.messages import MessageRepository
        from persistence_assembly import open_persistence, profile_scope
    except Exception:
        return False
    return callable(open_persistence) and callable(profile_scope) and _has_lease_api(MessageRepository)


def _use_storage_interface(cls) -> bool:
    """True when *cls* is absent or the deprecated ``hermes_state`` stand-in without the lease API."""
    if _has_lease_api(cls):
        return False
    return cls is None or getattr(cls, "__module__", None) == "hermes_state"


def _claim_api_available() -> bool:
    try:
        cls = _session_db_cls()
    except ImportError:
        cls = None
    except Exception:
        return False
    if _has_lease_api(cls):
        return True
    return _use_storage_interface(cls) and _storage_lease_api_available()


def _delivery_rows_api_available() -> bool:
    """True when the installed Agent writes delegation delivery rows (upstream main without lease API)."""
    try:
        cls = _session_db_cls()
    except ImportError:
        cls = None
    except Exception:
        return False
    if cls is not None and callable(getattr(cls, "append_delegation_delivery", None)):
        return True
    if _use_storage_interface(cls):
        try:
            from persistence.conversation.messages import MessageRepository
            from persistence_assembly import open_persistence, profile_scope
        except Exception:
            return False
        return (
            callable(open_persistence)
            and callable(profile_scope)
            and callable(getattr(MessageRepository, "append_delegation_delivery", None))
        )
    return False


def _open_lease_db(db_path: Path):
    """Open *db_path* through legacy ``SessionDB`` or the storage interface's ``open_persistence``."""
    try:
        cls = _session_db_cls()
    except ImportError:
        cls = None
    if cls is not None and _has_lease_api(cls):
        return cls(db_path)
    if _use_storage_interface(cls) and _storage_lease_api_available():
        from persistence_assembly import open_persistence, profile_scope

        return _StoreLeaseDB(open_persistence(profile_scope(home=Path(db_path).parent), eager=True))
    if cls is None:
        raise ImportError("hermes_state.SessionDB is unavailable")
    return cls(db_path)


class OwnershipUnknown(Exception):
    """A sidecar could not be read: ownership is retried next poll, never recorded as unowned."""


def _sidecar_profile_matches(sidecar: Path, profile: str) -> bool:
    import json
    from api.profiles import _profiles_match

    try:
        data = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OwnershipUnknown(str(sidecar)) from exc
    return isinstance(data, dict) and _profiles_match(data.get("profile"), profile)


def _webui_session_id(db_path: Path, session_id: str, profile: str) -> str | None:
    """The WebUI sidecar of *profile* that owns *session_id*, following compression lineage upward."""
    import sqlite3
    from api.config import SESSION_DIR

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        sid, seen = session_id, set()
        while sid and sid not in seen:
            sidecar = Path(SESSION_DIR) / f"{sid}.json"
            if sidecar.is_file():
                return sid if _sidecar_profile_matches(sidecar, profile) else None
            seen.add(sid)
            row = conn.execute(
                "SELECT p.id FROM sessions s JOIN sessions p ON p.id = s.parent_session_id"
                " WHERE s.id = ? AND p.end_reason = 'compression'", (sid,)).fetchone()
            sid = row[0] if row else None
        return None
    finally:
        conn.close()


def _live_webui_sid(webui_sid: str, profile: str) -> str | None:
    """*webui_sid*, or its compression continuation's sidecar; None when it is sealed without one.
    A sealed parent is never reopened by a wake (the rows stay for the next turn's fold)."""
    from api.compression_continuation import durable_compression_continuation
    from api.config import SESSION_DIR
    from api.models import SessionFileNamesOtherSession, get_session

    try:
        session = get_session(webui_sid)
    except SessionFileNamesOtherSession:
        # #9019: the sidecar holds another session's body, so its owner can't be verified.
        # Retry next poll without a warning; never wake it or record it as another profile's.
        raise OwnershipUnknown(webui_sid) from None
    sealed, tip = durable_compression_continuation(session)
    if not sealed:
        return webui_sid
    sidecar = Path(SESSION_DIR) / f"{tip}.json" if tip else None
    return tip if sidecar is not None and sidecar.is_file() and _sidecar_profile_matches(sidecar, profile) else None


class ClearedSinceReserve(Exception):
    """The session was cleared/truncated between reserve and admission: publish nothing."""


def _server_sync_state(webui_sid: str) -> tuple[bool, int]:
    """Return ``(gateway_history_synced, delegation_server_seen_id)`` under the session lock."""
    from api.config import _get_session_agent_lock
    from api.models import SessionFileNamesOtherSession, get_session

    with _get_session_agent_lock(webui_sid):
        try:
            session = get_session(webui_sid)
        except SessionFileNamesOtherSession:
            raise OwnershipUnknown(webui_sid) from None
        seen = getattr(session, "delegation_server_seen_id", 0)
        seen_id = seen if isinstance(seen, int) and not isinstance(seen, bool) and seen > 0 else 0
        return bool(getattr(session, "gateway_history_synced", False)), seen_id


def _is_server_synced(webui_sid: str) -> bool:
    """True when *webui_sid*'s sidecar is synced to Gateway server-managed history."""
    return _server_sync_state(webui_sid)[0]


def _cutoff(webui_sid: str) -> float:
    """Time of the session's last clear/truncation (0 when never): older delivery rows are retired."""
    from api.config import _get_session_agent_lock
    from api.models import SessionFileNamesOtherSession, get_session

    with _get_session_agent_lock(webui_sid):
        try:
            session = get_session(webui_sid)
        except SessionFileNamesOtherSession:
            # #9041: the sidecar now holds another session's body, so this
            # session's owner cannot be verified. The pre-reserve reader
            # (_live_webui_sid) already reports this as OwnershipUnknown; the
            # readers that run after the reserve must agree, or the poll logs a
            # WARNING on every sweep and the reserved rows stay leased for the
            # whole reservation TTL.
            raise OwnershipUnknown(webui_sid) from None
        return float(getattr(session, "delegation_cutoff_ts", None) or 0.0)


def _row_timestamps(db_path: Path, ids) -> dict:
    import sqlite3

    ids = [int(i) for i in ids]
    if not ids:
        return {}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        return dict(conn.execute(f"SELECT id, timestamp FROM messages WHERE id IN ({','.join('?' * len(ids))})",
                                 ids).fetchall())
    finally:
        conn.close()


def _stale_ids(db_path: Path, rows: list[dict], cutoff: float) -> list:
    """Ids of *rows* written at or before *cutoff* (the session was cleared after them)."""
    if cutoff <= 0 or not rows:
        return []
    ts = _row_timestamps(db_path, [r["id"] for r in rows])
    return [r["id"] for r in rows if float(ts.get(r["id"]) or 0.0) <= cutoff]


def _start_wakeup(webui_sid: str, on_admitted) -> bool:
    """True once the wake turn is persisted as the session's pending turn."""
    from api.models import SessionFileNamesOtherSession
    from api.routes import start_session_turn

    try:
        resp = start_session_turn(webui_sid, WAKE_PROMPT, source="process_wakeup",
                                  on_admitted=on_admitted) or {}
    except ClearedSinceReserve:
        return False
    except SessionFileNamesOtherSession:
        # #9041: the session's sidecar was swapped for another session's body
        # between the reserve and the wake. The owner cannot be verified, so
        # this is the same condition the pre-reserve reader reports as
        # OwnershipUnknown -- not a wake failure worth a WARNING on every
        # sweep. Let the caller release the reservation and retry quietly.
        raise OwnershipUnknown(webui_sid) from None
    except Exception:
        logger.warning("gateway delegation wakeup raised for %s", webui_sid, exc_info=True)
        return False
    status = int(resp.get("_status", 200) or 200)
    if status == 404 and resp.get("reason") == "session_owner_unknown":
        raise OwnershipUnknown(webui_sid)
    if status >= 400 and status != 409:
        logger.warning("gateway delegation wakeup failed for %s: %s %r", webui_sid, status, resp.get("error"))
    return status < 400 and bool(resp.get("stream_id"))


def _publish_results(s, rows: list[dict], reservation: dict) -> None:
    """Append each reserved result once to *s*'s model-facing context and record the lease.

    Runs as ``on_admitted`` under the session lock; the caller's chat-start save persists it
    together with the admitted wake turn (and its launch-failure rollback undoes it)."""
    context = list(getattr(s, "context_messages", None) or [])
    if not context:
        context = [m for m in (getattr(s, "messages", None) or []) if isinstance(m, dict)
                   and m.get("role") in ("user", "assistant") and not m.get("_error")]
    have = {m.get("_delegation_delivery_id") for m in context if isinstance(m, dict)}
    added = [{"role": "user", "content": r["content"], "_source": "process_wakeup",
              "_delegation_delivery_id": r["id"], "timestamp": time.time()}
             for r in rows if r["id"] not in have]
    s.context_messages = context + added
    s.delegation_reservation = reservation


def _record_outcome(res: dict, accepted: bool) -> None:
    """Back-off bookkeeping for a settled wake: accepted resets it, unaccepted bumps it."""
    key = (str(res.get("db")), str(res.get("sid")))
    if accepted:
        _BACKOFF.pop(key, None)
        return
    fails = _BACKOFF.get(key, (0, 0.0))[0] + 1
    _BACKOFF[key] = (fails, time.time() + min(BACKOFF_MAX_S, POLL_INTERVAL_S * 2 ** fails))


def _held_reservation(webui_sid: str, stream_id) -> dict | None:
    from api.config import _get_session_agent_lock
    from api.models import SessionFileNamesOtherSession, get_session

    with _get_session_agent_lock(webui_sid):
        try:
            session = get_session(webui_sid)
        except SessionFileNamesOtherSession:
            # #9041: same as _cutoff -- the sidecar names another session, so
            # the lease holder cannot be verified. Reporting OwnershipUnknown
            # keeps the poll quiet and lets the caller release the lease
            # instead of waiting out the reservation TTL.
            raise OwnershipUnknown(webui_sid) from None
        res = getattr(session, "delegation_reservation", None)
    if not isinstance(res, dict) or (stream_id is not None and res.get("stream_id") != stream_id):
        return None
    return res


def _clear_reservation(webui_sid: str, token: str, **mark) -> None:
    """Drop (or, with *mark*, annotate) the sidecar lease if it is still *token*'s."""
    from api.config import _get_session_agent_lock
    from api.models import get_session

    with _get_session_agent_lock(webui_sid):
        s = get_session(webui_sid)
        res = getattr(s, "delegation_reservation", None)
        if isinstance(res, dict) and res.get("token") == token:
            s.delegation_reservation = {**res, **mark} if mark else None
            s.save(touch_updated_at=False)


def _advance_sidecar_session_floor(db_path_or_str, state_sid: str, row_ids) -> None:
    ids = [int(i) for i in (row_ids or ()) if isinstance(i, int) and not isinstance(i, bool) and i > 0]
    if not ids:
        return
    key = str(db_path_or_str)
    per_db = _SIDECAR_SESSION_FLOOR.setdefault(key, {})
    top = max(ids)
    if top > per_db.get(state_sid, 0):
        per_db[state_sid] = top


def _is_compression_continuation_edge(
    parent_id: str, child_model_config, child_source, child_session_source
) -> bool:
    """True when a child of a compressed parent continues that chat rather than branching/resetting/delegating."""
    from api.agent_sessions import _branch_markers

    if str(child_source or "").strip().lower() == "tool":
        return False
    if str(child_session_source or "").strip().lower() == "fork":
        return False
    marker_state, child_markers = _branch_markers({"model_config": child_model_config})
    if marker_state == "unknown":
        return False
    pid = str(parent_id or "").strip()
    if pid and pid in child_markers.values():
        return False
    return True


def _compression_lineage_ids(conn, session_id: str) -> list[str]:
    """All session ids in *session_id*'s compression chain (ancestors and descendants, never forks)."""
    import sqlite3

    found = [session_id]
    seen = {session_id}
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
        if "parent_session_id" not in cols or "end_reason" not in cols:
            return found
        mc_expr = "c.model_config" if "model_config" in cols else "NULL"
        src_expr = "c.source" if "source" in cols else "NULL"
        ssrc_expr = "c.session_source" if "session_source" in cols else "NULL"
        cur = session_id
        while cur:
            row = conn.execute(
                f"SELECT p.id, {mc_expr}, {src_expr}, {ssrc_expr}"
                " FROM sessions c JOIN sessions p ON p.id = c.parent_session_id"
                " WHERE c.id = ? AND p.end_reason = 'compression'",
                (cur,),
            ).fetchone()
            if not row or not row[0]:
                break
            nxt = str(row[0])
            if nxt in seen or not _is_compression_continuation_edge(nxt, row[1], row[2], row[3]):
                break
            seen.add(nxt)
            found.append(nxt)
            cur = nxt
        frontier = [session_id]
        while frontier:
            cur = frontier.pop()
            rows = conn.execute(
                f"SELECT c.id, {mc_expr}, {src_expr}, {ssrc_expr}"
                " FROM sessions p JOIN sessions c ON c.parent_session_id = p.id"
                " WHERE p.id = ? AND p.end_reason = 'compression'",
                (cur,),
            ).fetchall()
            for child_id, child_mc, child_src, child_ssrc in rows:
                cid = str(child_id or "")
                if not cid or cid in seen:
                    continue
                if not _is_compression_continuation_edge(cur, child_mc, child_src, child_ssrc):
                    continue
                seen.add(cid)
                found.append(cid)
                frontier.append(cid)
    except sqlite3.OperationalError:
        return found
    return found


def _max_active_assistant_id_conn(conn, state_sid: str) -> int:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'messages'").fetchone() is None:
        return 0
    lineage = _compression_lineage_ids(conn, state_sid)
    marks = ",".join("?" * len(lineage))
    row = conn.execute(
        f"SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id IN ({marks})"
        " AND role = 'assistant' AND COALESCE(active, 1) = 1"
        " AND COALESCE(display_kind, '') NOT IN ('failed_turn', 'hidden')",
        tuple(lineage),
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _max_active_assistant_id(db_path: Path, state_sid: str) -> int:
    import sqlite3

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        return _max_active_assistant_id_conn(conn, state_sid)
    finally:
        conn.close()


def _state_db_for_session(session) -> Path | None:
    """Resolve *session*'s profile ``state.db`` path using the same scan list as the poller."""
    from api.profiles import _profiles_match

    profile = getattr(session, "profile", None) or "default"
    for name, db_path in _profile_state_dbs():
        if _profiles_match(profile, name):
            return db_path
    return None


def _max_active_assistant_id_for_session(session) -> int:
    """Best-effort read-only latest active visible assistant ID across *session*'s compression lineage."""
    if session is None:
        return 0
    sids: list[str] = []
    for attr in ("session_id", "agent_session_id"):
        val = str(getattr(session, attr, None) or "").strip()
        if val and val not in sids:
            sids.append(val)
    if not sids:
        return 0
    try:
        db_path = _state_db_for_session(session)
        if db_path is None or not Path(db_path).is_file():
            return 0
        import sqlite3

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            top = 0
            for sid in sids:
                val = _max_active_assistant_id_conn(conn, sid)
                if val > top:
                    top = val
            return top
        finally:
            conn.close()
    except Exception:
        return 0


def record_server_history_boundary(session) -> int:
    """Advance ``session.delegation_server_seen_id`` to the latest server-history assistant row."""
    if session is None:
        return 0
    raw_prev = getattr(session, "delegation_server_seen_id", 0)
    prev = raw_prev if isinstance(raw_prev, int) and not isinstance(raw_prev, bool) and raw_prev > 0 else 0
    live = _max_active_assistant_id_for_session(session)
    if live > prev:
        session.delegation_server_seen_id = live
        return live
    return prev


def mark_gateway_history_unsynced(session) -> None:
    """Snapshot the server-history assistant boundary before clearing ``gateway_history_synced``."""
    if session is None:
        return
    if bool(getattr(session, "gateway_history_synced", False)):
        record_server_history_boundary(session)
    session.gateway_history_synced = False


def _read_sidecar_candidates(
    db_path: Path, state_sid: str, since: float, *, check_assistant: bool = True
) -> tuple[list[dict], int]:
    import sqlite3

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        max_assistant = _max_active_assistant_id_conn(conn, state_sid) if check_assistant else 0
        raw = conn.execute(
            "SELECT id, session_id, content, timestamp FROM messages"
            " WHERE session_id = ? AND role = 'user'"
            " AND display_kind IN ('async_delegation_complete', 'hidden')"
            " AND COALESCE(active, 1) = 1"
            " AND coalesce(json_extract(display_metadata, '$.delegation_id'), '') != ''"
            " AND json_extract(display_metadata, '$.caller_history_consumed') IS NULL"
            " AND timestamp >= ? ORDER BY id",
            (state_sid, since),
        ).fetchall()
    finally:
        conn.close()
    rows = [
        {"id": int(rid), "session_id": str(sid), "content": content, "timestamp": float(ts or 0.0)}
        for rid, sid, content, ts in raw
    ]
    return rows, max_assistant


def _live_sidecar_state(
    db_path: Path, state_sid: str, row_ids, *, check_assistant: bool
) -> tuple[set[int], int]:
    """Re-read which candidate *row_ids* remain active unconsumed deliveries (and latest assistant id)."""
    import sqlite3

    ids = [int(i) for i in (row_ids or ()) if isinstance(i, int) and not isinstance(i, bool) and i > 0]
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'messages'").fetchone() is None:
            return set(), 0
        active_ids: set[int] = set()
        if ids:
            marks = ",".join("?" * len(ids))
            raw = conn.execute(
                f"SELECT id FROM messages WHERE session_id = ? AND id IN ({marks})"
                " AND role = 'user'"
                " AND display_kind IN ('async_delegation_complete', 'hidden')"
                " AND COALESCE(active, 1) = 1"
                " AND coalesce(json_extract(display_metadata, '$.delegation_id'), '') != ''"
                " AND json_extract(display_metadata, '$.caller_history_consumed') IS NULL",
                (state_sid, *ids),
            ).fetchall()
            active_ids = {int(r[0]) for r in raw}
        max_assistant = _max_active_assistant_id_conn(conn, state_sid) if check_assistant else 0
        return active_ids, max_assistant
    finally:
        conn.close()


def _rewound_and_assistant_state(
    db_path: Path, state_sid: str, row_ids, *, check_assistant: bool
) -> tuple[set[int], int]:
    """Return ``(rewound_ids, max_assistant_id)`` from one read-only state.db check for lease mode."""
    import sqlite3

    ids = [int(i) for i in (row_ids or ()) if isinstance(i, int) and not isinstance(i, bool) and i > 0]
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        msg_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
        if not msg_cols:
            return set(), 0
        rewound_ids: set[int] = set()
        if ids and "active" in msg_cols:
            marks = ",".join("?" * len(ids))
            raw = conn.execute(
                f"SELECT id FROM messages WHERE session_id = ? AND id IN ({marks})"
                " AND COALESCE(active, 1) = 0",
                (state_sid, *ids),
            ).fetchall()
            rewound_ids = {int(r[0]) for r in raw}
        max_assistant = _max_active_assistant_id_conn(conn, state_sid) if check_assistant else 0
        return rewound_ids, max_assistant
    finally:
        conn.close()


def _sidecar_state(webui_sid: str) -> tuple[float, set[int], dict | None, bool, int]:
    from api.config import _get_session_agent_lock
    from api.models import SessionFileNamesOtherSession, get_session

    with _get_session_agent_lock(webui_sid):
        try:
            session = get_session(webui_sid)
        except SessionFileNamesOtherSession:
            raise OwnershipUnknown(webui_sid) from None
        cutoff = float(getattr(session, "delegation_cutoff_ts", None) or 0.0)
        consumed = {
            int(i) for i in (getattr(session, "delegation_consumed_ids", None) or ())
            if isinstance(i, int) and not isinstance(i, bool) and i > 0
        }
        res = getattr(session, "delegation_reservation", None)
        synced = bool(getattr(session, "gateway_history_synced", False))
        raw_seen = getattr(session, "delegation_server_seen_id", 0)
        seen_id = raw_seen if isinstance(raw_seen, int) and not isinstance(raw_seen, bool) and raw_seen > 0 else 0
        return cutoff, consumed, (dict(res) if isinstance(res, dict) else None), synced, seen_id


def _mark_sidecar_consumed_if_synced(webui_sid: str, row_ids) -> bool:
    """Durably record server-history-answered row IDs on the sidecar; False if session is no longer synced."""
    from api.config import _get_session_agent_lock
    from api.models import SessionFileNamesOtherSession, get_session

    added = [int(i) for i in (row_ids or ()) if isinstance(i, int) and not isinstance(i, bool) and i > 0]
    if not added:
        return True
    with _get_session_agent_lock(webui_sid):
        try:
            s = get_session(webui_sid)
        except SessionFileNamesOtherSession:
            raise OwnershipUnknown(webui_sid) from None
        raw_seen = getattr(s, "delegation_server_seen_id", 0)
        seen_id = raw_seen if isinstance(raw_seen, int) and not isinstance(raw_seen, bool) and raw_seen > 0 else 0
        if not bool(getattr(s, "gateway_history_synced", False)) and any(i > seen_id for i in added):
            return False
        existing = [
            int(i) for i in (getattr(s, "delegation_consumed_ids", None) or ())
            if isinstance(i, int) and not isinstance(i, bool) and i > 0
        ]
        merged = sorted(set(existing) | set(added))
        if len(merged) > _MAX_CONSUMED_IDS:
            merged = merged[-_MAX_CONSUMED_IDS:]
        if merged == existing:
            return True
        s.delegation_consumed_ids = merged
        s.save(touch_updated_at=False)
        return True


def _settle_sidecar_reservation(webui_sid: str, stream_id, token: str, accepted: bool) -> dict | None:
    from api.config import _get_session_agent_lock
    from api.models import SessionFileNamesOtherSession, get_session

    with _get_session_agent_lock(webui_sid):
        try:
            s = get_session(webui_sid)
        except SessionFileNamesOtherSession:
            raise OwnershipUnknown(webui_sid) from None
        res = getattr(s, "delegation_reservation", None)
        if not isinstance(res, dict) or res.get("mode") != "sidecar" or res.get("token") != token:
            return None
        if stream_id is not None and res.get("stream_id") != stream_id:
            return None
        effective_accepted = accepted or bool(res.get("accepted"))
        if effective_accepted:
            existing = [
                int(i) for i in (getattr(s, "delegation_consumed_ids", None) or ())
                if isinstance(i, int) and not isinstance(i, bool) and i > 0
            ]
            added = [
                int(i) for i in (res.get("row_ids") or ())
                if isinstance(i, int) and not isinstance(i, bool) and i > 0
            ]
            merged = sorted(set(existing) | set(added))
            if len(merged) > _MAX_CONSUMED_IDS:
                merged = merged[-_MAX_CONSUMED_IDS:]
            s.delegation_consumed_ids = merged
        s.delegation_reservation = None
        s.save(touch_updated_at=False)
        return {**res, "accepted": effective_accepted}


def settle_reservation(webui_sid: str, stream_id, accepted: bool) -> None:
    """Commit (Gateway accepted the wake run) or release the lease of *stream_id*'s wake turn.

    Only the stream the lease was published with may settle it, so a concurrent human turn
    never consumes it. The sidecar keeps the lease until settlement succeeds; an accepted
    database lease whose commit failed is marked and re-committed by the next poll. Never raises."""
    res = None
    try:
        res = _held_reservation(webui_sid, stream_id)
        if res is None:
            return
        if res.get("mode") == "sidecar":
            settled = _settle_sidecar_reservation(webui_sid, stream_id, res["token"], accepted)
            if settled is not None:
                _record_outcome(settled, bool(settled.get("accepted")))
                if settled.get("accepted"):
                    _advance_sidecar_session_floor(settled["db"], settled["sid"], settled.get("row_ids") or ())
            return
        # A lease already accepted (its commit failed earlier) is never released by a later teardown.
        accepted = accepted or bool(res.get("accepted"))
        db = _open_lease_db(Path(res["db"]))
        try:
            if accepted:
                db.commit_caller_history_deliveries(res["token"], res["owner"])
            else:
                db.release_caller_history_deliveries(reservation_token=res["token"], owner=res["owner"])
        finally:
            db.close()
    except Exception:
        logger.warning("gateway delegation reservation settle failed for %s", webui_sid, exc_info=True)
        if accepted and res is not None:
            try:
                _clear_reservation(webui_sid, res["token"], accepted=True)
            except Exception:
                logger.warning("gateway delegation reservation mark failed for %s", webui_sid, exc_info=True)
        return
    _record_outcome(res, accepted)
    try:
        _clear_reservation(webui_sid, res["token"])
    except Exception:
        logger.warning("gateway delegation reservation clear failed for %s", webui_sid, exc_info=True)


def _retry_accepted_commit(webui_sid: str) -> bool:
    """Re-commit a lease whose wake run the Gateway accepted but whose commit failed.
    True while it is still unsettled (the session must not be re-reserved)."""
    res = _held_reservation(webui_sid, None)
    if res is None or not res.get("accepted"):
        return False
    settle_reservation(webui_sid, res.get("stream_id"), accepted=True)
    return _held_reservation(webui_sid, None) is not None


def _profile_uses_gateway(profile: str) -> bool:
    """True when *profile*'s wake turns go to the Gateway worker that settles the lease.

    Same resolution as the wake's routing and the worker's endpoint: the profile's own runtime env applies.
    Runner-owned turns (``HERMES_WEBUI_RUNTIME_ADAPTER=runner-local``, read by ``_start_run`` from the process
    env) never reach that worker, so they are not woken: their rows stay for the next turn's fold."""
    from api import profiles as _profiles
    from api.config import get_config_for_profile_home
    from api.gateway_chat import webui_gateway_chat_enabled
    from api.runtime_adapter import runtime_adapter_runner_enabled

    if runtime_adapter_runner_enabled():
        return False
    home = _profiles.get_hermes_home_for_profile(profile)
    environ = {k: v for k, v in os.environ.items() if k not in _profiles._loaded_profile_env_keys}
    environ.update(_profiles.filter_runtime_env_for_gateway_parity(_profiles.get_profile_runtime_env(home)))
    return webui_gateway_chat_enabled(get_config_for_profile_home(home), environ)


def _claim_and_wake(db_path: Path, state_sid: str, webui_sid: str) -> int:
    """Reserve the session's pending rows, store them once, and wake with a fixed prompt.

    The Gateway worker commits the lease once the run is accepted (``settle_reservation``).
    """
    from api.background_process import _session_has_active_turn

    key = (str(db_path), state_sid)
    if _BACKOFF.get(key, (0, 0.0))[1] > time.time() or _session_has_active_turn(webui_sid):
        return 0  # rows stay pending: the running turn's successor folds them, or a later poll
    if _retry_accepted_commit(webui_sid):
        return 0
    db = _open_lease_db(db_path)
    try:
        server_synced, server_seen_id = _server_sync_state(webui_sid)
        cutoff = _cutoff(webui_sid)
        reserved = db.reserve_caller_history_deliveries(state_sid, RESERVATION_OWNER, RESERVATION_TTL_S)
        try:
            stale = set(_stale_ids(db_path, reserved, cutoff))  # cleared away since: retire, never publish
            live_max_assistant = _max_active_assistant_id(db_path, state_sid) if (server_synced and reserved) else 0
            max_assistant = max(server_seen_id, live_max_assistant)
            live_answered = [
                r["id"] for r in reserved
                if isinstance(r.get("content"), str)
                and r["content"].strip()
                and r["id"] not in stale
                and server_seen_id < r["id"] <= live_max_assistant
            ]
            if live_answered:
                cur_synced, cur_seen = _server_sync_state(webui_sid)
                if not cur_synced and any(rid > cur_seen for rid in live_answered):
                    token = next((r.get("reservation_token") for r in reserved if r.get("reservation_token")), None)
                    if token:
                        db.release_caller_history_deliveries(reservation_token=token, owner=RESERVATION_OWNER)
                    return 0
            rows = [
                r for r in reserved
                if isinstance(r.get("content"), str)
                and r["content"].strip()
                and r["id"] not in stale
                and r["id"] > max_assistant
            ]
            blank = [r["id"] for r in reserved if r not in rows]
            if blank:  # nothing to deliver (blank, pre-clear, or already answered on a server-history session)
                db.commit_caller_history_deliveries(blank, RESERVATION_OWNER)
            if not rows:
                return 0
            lease = {"db": str(db_path), "sid": state_sid, "token": rows[0]["reservation_token"],
                     "owner": RESERVATION_OWNER}

            def on_admitted(s, stream_id):
                # Under the session lock: a clear, Agent rewind, or server-history answer since reserve
                # must not publish stale results.
                if float(getattr(s, "delegation_cutoff_ts", None) or 0.0) != cutoff:
                    raise ClearedSinceReserve(webui_sid)
                raw_seen = getattr(s, "delegation_server_seen_id", 0)
                live_seen_id = raw_seen if isinstance(raw_seen, int) and not isinstance(raw_seen, bool) and raw_seen > 0 else 0
                rewound_ids, live_max_assistant = _rewound_and_assistant_state(
                    db_path,
                    state_sid,
                    [r["id"] for r in rows],
                    check_assistant=bool(getattr(s, "gateway_history_synced", False)),
                )
                effective_max = max(live_seen_id, live_max_assistant)
                still_pending = [
                    r for r in rows
                    if r["id"] not in rewound_ids and r["id"] > effective_max
                ]
                if not still_pending:
                    raise ClearedSinceReserve(webui_sid)
                _publish_results(s, still_pending, {**lease, "stream_id": stream_id})

            if _start_wakeup(webui_sid, on_admitted):
                return 1  # the wake turn's worker settles the lease and the back-off
            # Not admitted: nothing was published (or the launch rollback removed it).
            now_cutoff = _cutoff(webui_sid)
            now_synced, now_seen_id = _server_sync_state(webui_sid)
            retired = set(_stale_ids(db_path, rows, now_cutoff)) if now_cutoff != cutoff else set()
            rewound_ids, live_max_assistant = _rewound_and_assistant_state(
                db_path, state_sid, [r["id"] for r in rows], check_assistant=now_synced
            )
            retired.update(rewound_ids)
            effective_max = max(now_seen_id, live_max_assistant)
            retired.update(r["id"] for r in rows if r["id"] <= effective_max)
            if retired:
                db.commit_caller_history_deliveries(sorted(retired), RESERVATION_OWNER)
                db.release_caller_history_deliveries(reservation_token=lease["token"], owner=RESERVATION_OWNER)
                return 0  # cleared, rewound, or already answered, not refused: no back-off
            db.release_caller_history_deliveries(reservation_token=lease["token"], owner=RESERVATION_OWNER)
            _record_outcome(lease, accepted=False)
            return 0
        except OwnershipUnknown:
            # #9041: the session's sidecar was swapped for another session's
            # body after the rows were reserved. Nothing may be delivered to
            # that conversation, so the reservation is released instead of being
            # parked until RESERVATION_TTL_S -- the rows stay deliverable once
            # the file is repaired.
            token = next((r.get("reservation_token") for r in reserved if r.get("reservation_token")), None)
            if token:
                db.release_caller_history_deliveries(reservation_token=token, owner=RESERVATION_OWNER)
            raise
    finally:
        db.close()


def _claim_and_wake_sidecar(db_path: Path, state_sid: str, webui_sid: str, since: float) -> int:
    """Read-only state.db check + sidecar consumption tracking when Agent lacks the lease API."""
    from api.background_process import _session_has_active_turn

    key = (str(db_path), state_sid)
    if _BACKOFF.get(key, (0, 0.0))[1] > time.time() or _session_has_active_turn(webui_sid):
        return 0
    if _retry_accepted_commit(webui_sid):
        return 0
    cutoff, consumed_ids, existing_res, server_synced, server_seen_id = _sidecar_state(webui_sid)
    if (
        isinstance(existing_res, dict)
        and existing_res.get("mode") == "sidecar"
        and float(existing_res.get("expires_at") or 0.0) > time.time()
    ):
        return 0
    candidates, live_max_assistant = _read_sidecar_candidates(
        db_path, state_sid, since, check_assistant=server_synced
    )
    max_assistant = max(server_seen_id, live_max_assistant)
    rows = [
        r for r in candidates
        if r["id"] not in consumed_ids
        and r["id"] > max_assistant
        and (cutoff <= 0 or float(r.get("timestamp") or 0.0) > cutoff)
        and isinstance(r.get("content"), str)
        and r["content"].strip()
    ]
    if server_synced and live_max_assistant > 0:
        answered_ids = [
            r["id"] for r in candidates
            if r["id"] not in consumed_ids and r["id"] <= live_max_assistant
        ]
        if answered_ids and not _mark_sidecar_consumed_if_synced(webui_sid, answered_ids):
            return 0
    if not rows:
        _advance_sidecar_session_floor(db_path, state_sid, [r["id"] for r in candidates])
        return 0
    lease = {
        "mode": "sidecar",
        "db": str(db_path),
        "sid": state_sid,
        "row_ids": [r["id"] for r in rows],
        "token": uuid.uuid4().hex,
        "owner": RESERVATION_OWNER,
        "expires_at": time.time() + RESERVATION_TTL_S,
    }

    def on_admitted(s, stream_id):
        # Re-check cutoff, consumed ids, active delivery rows, durable server-history boundary,
        # and (when server-synced) newer assistant turns under the session lock before publishing.
        if float(getattr(s, "delegation_cutoff_ts", None) or 0.0) != cutoff:
            raise ClearedSinceReserve(webui_sid)
        live_consumed = {
            int(i) for i in (getattr(s, "delegation_consumed_ids", None) or ())
            if isinstance(i, int) and not isinstance(i, bool) and i > 0
        }
        raw_seen = getattr(s, "delegation_server_seen_id", 0)
        live_seen_id = raw_seen if isinstance(raw_seen, int) and not isinstance(raw_seen, bool) and raw_seen > 0 else 0
        live_active_ids, live_max_assistant = _live_sidecar_state(
            db_path,
            state_sid,
            [r["id"] for r in rows],
            check_assistant=bool(getattr(s, "gateway_history_synced", False)),
        )
        effective_max = max(live_seen_id, live_max_assistant)
        still_pending = [
            r for r in rows
            if r["id"] not in live_consumed
            and r["id"] in live_active_ids
            and r["id"] > effective_max
        ]
        if not still_pending:
            raise ClearedSinceReserve(webui_sid)
        _publish_results(
            s,
            still_pending,
            {**lease, "row_ids": [r["id"] for r in still_pending], "stream_id": stream_id},
        )

    if _start_wakeup(webui_sid, on_admitted):
        return 1
    now_cutoff, now_consumed, _, now_synced, now_seen_id = _sidecar_state(webui_sid)
    if now_cutoff != cutoff:
        return 0
    live_active_ids, live_max_assistant = _live_sidecar_state(
        db_path, state_sid, [r["id"] for r in rows], check_assistant=now_synced
    )
    if now_synced and live_max_assistant > 0:
        race_answered = [
            r["id"] for r in rows
            if r["id"] not in now_consumed and r["id"] <= live_max_assistant
        ]
        if race_answered and not _mark_sidecar_consumed_if_synced(webui_sid, race_answered):
            return 0
    effective_max = max(now_seen_id, live_max_assistant)
    if all(
        r["id"] in now_consumed
        or r["id"] not in live_active_ids
        or r["id"] <= effective_max
        for r in rows
    ):
        _advance_sidecar_session_floor(db_path, state_sid, [r["id"] for r in candidates])
        return 0
    _record_outcome(lease, accepted=False)
    return 0


def poll_once(since: float) -> int:
    use_lease_api = _claim_api_available()
    if not use_lease_api and not _delivery_rows_api_available():
        return 0
    woken = 0
    for profile, db_path in _profile_state_dbs():
        try:
            if not _profile_uses_gateway(profile):
                continue  # in-process profiles never get Gateway deliveries: don't scan their state.db
            session_ids = (
                _pending_session_ids(db_path, since)
                if use_lease_api
                else _pending_session_ids_sidecar(db_path, since)
            )
        except Exception:
            logger.debug("gateway delegation poll failed for profile %s", profile, exc_info=True)
            continue
        for sid in session_ids:
            try:
                webui_sid = _webui_session_id(db_path, sid, profile)
                if webui_sid:
                    unowned = _UNOWNED.get(str(db_path))
                    if unowned and sid in unowned:  # gained a sidecar since (import): its rows pin the floor again
                        unowned.discard(sid)
                        _FLOOR.pop(str(db_path), None)  # rescan once; the floor already moved past its rows
                    webui_sid = _live_webui_sid(webui_sid, profile)
                    if webui_sid:
                        woken += (
                            _claim_and_wake(db_path, sid, webui_sid)
                            if use_lease_api
                            else _claim_and_wake_sidecar(db_path, sid, webui_sid, since)
                        )
                else:  # not this profile's WebUI session: its rows must not pin the scan floor
                    _UNOWNED.setdefault(str(db_path), set()).add(sid)
            except OwnershipUnknown:
                _UNOWNED.get(str(db_path), set()).discard(sid)
                logger.debug("gateway delegation ownership unreadable for %s; retrying", sid, exc_info=True)
            except Exception:
                logger.warning("gateway delegation wakeup raised for %s", sid, exc_info=True)
    return woken


def _loop() -> None:
    since = time.time() - MAX_ROW_AGE_S
    while not _STOP.wait(POLL_INTERVAL_S):
        poll_once(since)


def start_gateway_delegation_poller() -> bool:
    """Start the poller (any profile may chat through the Gateway; checked per row). Never raises."""
    global _THREAD
    try:
        has_lease = _claim_api_available()
        if not has_lease and not _delivery_rows_api_available():
            logger.info("gateway delegation poller inactive: installed Hermes Agent lacks delegation delivery support")
            return False
        with _LOCK:
            if _THREAD is not None and _THREAD.is_alive():
                return False
            _STOP.clear()
            _THREAD = threading.Thread(target=_loop, name="hermes-webui-gateway-deleg-wakeup", daemon=True)
            _THREAD.start()
        if not has_lease:
            logger.info("gateway delegation poller started in read-only sidecar-tracked mode")
        return True
    except Exception:
        logger.warning("gateway delegation poller failed to start", exc_info=True)
        return False


def stop_gateway_delegation_poller(timeout: float = 2.0) -> None:
    _STOP.set()
    th = _THREAD
    if th is not None and th.is_alive():
        th.join(timeout=timeout)
