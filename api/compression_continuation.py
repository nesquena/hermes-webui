"""Read-only routing hints for externally compressed WebUI sessions.

SQLite owns compression lineage; sidecar snapshot flags may predate a
Desktop/CLI rotation. Never reopen a sealed parent or mutate Agent state here.
"""
import inspect
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def _is_local_interactive_persisted_source(source):
    return isinstance(source, str) and source in {
        "webui", "tui", "cli", "desktop", "acp",
    }


class _StoreCompressionReads:
    """``SessionDB``'s compression reads over the storage interface's read-only handle."""

    def __init__(self, opened):
        self._opened = opened
        self._reader = opened.__enter__()

    def get_session(self, session_id):
        record = self._reader.sessions.get(session_id)
        return None if record is None else record.as_session_row()

    def get_compression_tip(self, session_id):
        return str(self._reader.lineage.tip(session_id))

    def get_compression_lineage(self, session_id):
        return [str(sid) for sid in self._reader.lineage.lineage(session_id)]

    def close(self):
        self._opened.__exit__(None, None, None)


def open_compression_reads(path):
    """A read-only handle on one profile's ``state.db`` with ``get_session``,
    ``get_compression_tip`` and ``get_compression_lineage``; the caller closes it.

    Agents whose ``hermes_state.SessionDB`` carries those reads keep it. On newer
    Agents ``hermes_state.SessionDB`` is a deprecated stand-in without them, and
    the reads go through ``persistence_assembly.open_persistence_reader`` (never
    creates or migrates the store). Any other ``SessionDB`` is returned as is,
    so a missing read keeps the callers' legacy fallbacks.
    """
    try:
        from hermes_state import SessionDB
    except ImportError:
        SessionDB = None
    stand_in = SessionDB is None or (
        getattr(SessionDB, "__module__", None) == "hermes_state"
        and not callable(getattr(SessionDB, "get_compression_tip", None))
    )
    if stand_in:
        try:
            from persistence_assembly import open_persistence_reader
        except ImportError:
            open_persistence_reader = None
        if open_persistence_reader is not None:
            return _StoreCompressionReads(open_persistence_reader(Path(path)))
    if SessionDB is None:
        raise ImportError("hermes_state.SessionDB is unavailable")
    return SessionDB(path, read_only=True)


def compression_seal_state(session):
    """Return (sealed, resumable_tip, state), without making a recovery write.

    ``state`` separates a confirmed dead lineage from one that merely could
    not be confirmed on this pass — callers that DESTROY queued state on a
    null tip (wakeup admission drops a 404 and clears the whole deferred
    queue) must not treat a transient read outcome as deletion:

      "unsealed"          -- not a durable compression parent; (False, None).
      "open"              -- sealed with a resumable tip; (True, tip).
      "closed_confirmed"  -- sealed; the tip row was read cleanly and is
                             explicitly closed (session_reset etc.), deleted,
                             or structurally invalid. Terminal.
      "unconfirmed"       -- sealed, but the tip could not be confirmed this
                             pass: no tip row yet (rotation may still be
                             mid-write), the tip churned between reads, or a
                             read failed after the seal was found. Retryable.

    A known sealed parent without a safe tip stays sealed (no sidecar fallback).
    Older Agent installations without this read API retain legacy behavior.
    """
    from api.profiles import _PROFILE_ID_RE, _resolve_profile_home_for_name

    sid = str(getattr(session, "session_id", "") or "")
    profile = str(getattr(session, "profile", None) or "default")
    if not sid or (profile != "default" and not _PROFILE_ID_RE.fullmatch(profile)):
        return False, None, "unsealed"
    db = None
    sealed = False
    try:
        path = Path(_resolve_profile_home_for_name(profile)) / "state.db"
        if not path.is_file():
            return False, None, "unsealed"
        db = open_compression_reads(path)
        # Establish the complete read API before accepting SQLite authority.
        # Old Agents must retain legacy sidecar recovery, not a sealed null tip.
        for name in ('get_session', 'get_compression_tip'):
            method = getattr(db, name, None)
            if not callable(method):
                return False, None, "unsealed"
            try:
                inspect.signature(method).bind(sid)
            except (TypeError, ValueError):
                return False, None, "unsealed"
        parent = db.get_session(sid)
        if not parent or parent.get("end_reason") != "compression":
            return False, None, "unsealed"
        sealed = True
        tip = db.get_compression_tip(sid)
        if not tip or tip == sid:
            # No tip row yet. The rotation write may still be landing; a
            # missing tip is not a confirmed deletion.
            return True, None, "unconfirmed"

        def _closed_or_churn():
            # A terminal classification is only valid while the durable tip
            # pointer still names the row being classified. If a newer
            # rotation published a different tip mid-read, the lineage moved
            # under us: retryable, never terminal (#9380 round-4, finding 1).
            if db.get_compression_tip(sid) != tip:
                return True, None, "unconfirmed"
            return True, None, "closed_confirmed"

        child = db.get_session(tip)
        if not child:
            # The durable tip names a row that is gone: confirmed deletion.
            return _closed_or_churn()
        if not _is_local_interactive_persisted_source(child.get("source")):
            return _closed_or_churn()
        for row in (parent, child):
            if row.get("profile_name") not in (None, "", profile):
                return _closed_or_churn()
        # Only the observed automatic idle closure is resumable here. Explicit
        # resets/closures and unknown future reasons must not become redirects.
        reason = child.get("end_reason")
        if reason == "compression":
            # The continuation itself was rotated again — ordinary
            # compression, not an explicit reset or deletion. The durable tip
            # pointer is about to name the grandchild; revalidate rather than
            # terminate, so queued wakeups are never cleared for a live
            # lineage (#9380 round-4, finding 1).
            return True, None, "unconfirmed"
        if reason not in (None, "", "idle_timeout"):
            return _closed_or_churn()
        if child.get("ended_at") is not None and reason != "idle_timeout":
            return _closed_or_churn()
        if db.get_compression_tip(sid) != tip:
            # The tip changed under us mid-read: a newer rotation is in
            # flight. Retryable, not terminal.
            return True, None, "unconfirmed"
        return True, tip, "open"
    except (ImportError, AttributeError, TypeError):
        return sealed, None, ("unconfirmed" if sealed else "unsealed")
    except Exception:
        logger.debug("Could not resolve durable compression continuation", exc_info=True)
        return sealed, None, ("unconfirmed" if sealed else "unsealed")
    finally:
        if db is not None:
            db.close()


def continuation_closure_state(session, continuation_sid):
    """Classify a sidecar-verified continuation's durable row, fail-closed.

    The sidecar fallback of wakeup lineage resolution has no durable seal to
    consult, so the continuation's own profile-DB row decides whether an edge
    may redirect a turn onto it. Same vocabulary as
    :func:`compression_seal_state`:

      "unsealed"          -- no durable authority to consult (no profile
                             ``state.db``, or an old Agent without the read
                             API): callers keep the legacy sidecar behaviour.
      "open"              -- row read cleanly and the conversation is
                             resumable, or it rotated again (ordinary
                             compression: the caller keeps walking).
      "closed_confirmed"  -- row read cleanly and explicitly closed: the row
                             is gone (confirmed deletion), or ``end_reason`` is
                             a terminal one (``session_reset`` etc.) or
                             ``ended_at`` is set without the observed idle
                             closure. Never authorizes a redirect.
      "unconfirmed"       -- the row could not be read or classified on this
                             pass (failed read). Unknown is not allowed, so
                             this must not authorize a redirect either, but it
                             is not terminal — the refusal is retryable.
    """
    from api.profiles import _PROFILE_ID_RE, _resolve_profile_home_for_name

    sid = str(continuation_sid or "")
    profile = str(getattr(session, "profile", None) or "default")
    if not sid or (profile != "default" and not _PROFILE_ID_RE.fullmatch(profile)):
        return "unsealed"
    db = None
    try:
        path = Path(_resolve_profile_home_for_name(profile)) / "state.db"
        if not path.is_file():
            return "unsealed"
        db = open_compression_reads(path)
        if not callable(getattr(db, "get_session", None)):
            return "unsealed"
        row = db.get_session(sid)
        if not row:
            # The durable row is gone: confirmed deletion, like a missing
            # durable tip in compression_seal_state.
            return "closed_confirmed"
        # Only the observed automatic idle closure is resumable: explicit
        # resets/closures and unknown future reasons are terminal.
        reason = row.get("end_reason")
        if reason == "compression":
            return "open"
        if reason not in (None, "", "idle_timeout"):
            return "closed_confirmed"
        if row.get("ended_at") is not None and reason != "idle_timeout":
            return "closed_confirmed"
        return "open"
    except (ImportError, AttributeError, TypeError):
        return "unsealed"
    except Exception:
        logger.debug(
            "Could not classify compression continuation closure", exc_info=True
        )
        return "unconfirmed"
    finally:
        if db is not None:
            db.close()


def durable_compression_continuation(session):
    """Return (sealed, resumable tip), without making a recovery write.

    Thin wrapper over :func:`compression_seal_state` for callers that do not
    distinguish a confirmed-closed tip from an unconfirmable one. Callers
    that discard or clear queued wakeup state on a null tip must use the
    three-value form and refuse retryably on "unconfirmed".
    """
    sealed, tip, _state = compression_seal_state(session)
    return sealed, tip
