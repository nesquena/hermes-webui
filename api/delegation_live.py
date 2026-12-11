"""Read-only live view of one session's delegated subagents.

``GET /api/session/delegates?session_id=<parent>`` answers "what are this
session's delegates doing right now?" without leaving the parent chat: each
child's goal, status, timing, the profile or route it ran as, and a bounded
tail of its live log.

Contract (see ``docs/architecture/delegate-visibility.md``):

* **Read-only.** No stop, steer or any write. Nothing here takes an Agent lock
  other than the registry's own short copy lock.
* **Exact linking only.** A delegation is shown under a parent only when one of
  these sources names that parent explicitly:

  ``registry``
      The Agent's in-process subagent registry (``owner_agent_session_id``).
      Present only when the run executes inside this WebUI process.
  ``ledger``
      The profile's durable ``async_delegations`` table (background
      delegations), opened read-only.
  ``transcript``
      ``delegate_task`` tool results stored in the parent transcript (they
      carry ``delegation_id``).

  Live log directories are never listed or guessed from goals or timing.
* **Fail closed on paths.** Delegation ids and task indexes come from those
  sources, are validated, and the log paths are built here under the parent
  profile's ``cache/delegation/live`` root (resolved, so a symlink cannot leave
  it). Nothing the client sends is used as a path.
* **Bounded.** At most ``MAX_DELEGATIONS`` delegations, ``MAX_TASKS`` tasks
  each, ``TAIL_BYTES`` of log per task, tails only for the most recent
  delegations, and a size cap on every file read.

The logs are credential-redacted by the Agent when written; the tail and goals
are passed through the WebUI's redaction again before they leave the server.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

MAX_DELEGATIONS = 10
MAX_TASKS = 16
TAIL_BYTES = 16 * 1024
TAIL_DELEGATIONS = 3
MANIFEST_MAX_BYTES = 256 * 1024
TOOL_RESULT_MAX_CHARS = 512 * 1024
TRANSCRIPT_SCAN_MESSAGES = 600
# A manifest still saying "running" whose log has not changed for this long,
# and which no live source confirms, is reported as "stale" instead of running.
STALE_AFTER_SECONDS = 15 * 60

_DELEGATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,96}$")
_TASK_LOG_RE = re.compile(r"task-(\d{1,4})\.log$")
_PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_RUNNING_STATES = frozenset({"running", "stalling", "finalizing"})
_MANIFEST_TIME_FMT = "%Y-%m-%d %H:%M:%S"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _redact(text: Any) -> str:
    text = str(text or "")
    if not text:
        return ""
    try:
        from api.helpers import _redact_text

        return _redact_text(text)
    except Exception:
        # The Agent already redacted these lines; if the WebUI's own pass is
        # unavailable, withhold rather than risk passing something through.
        logger.debug("delegate view: redaction unavailable", exc_info=True)
        return "[withheld: redaction unavailable]"


def _valid_delegation_id(value: Any) -> str | None:
    if isinstance(value, str) and _DELEGATION_ID_RE.fullmatch(value):
        return value
    return None


def _as_index(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and 0 <= value < MAX_TASKS:
        return value
    return None


def _manifest_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return time.mktime(time.strptime(value, _MANIFEST_TIME_FMT))
    except (ValueError, OverflowError):
        return None


def _route_label(route: Any) -> str | None:
    if isinstance(route, dict):
        label = route.get("label")
        if isinstance(label, str) and label.strip():
            return _redact(label.strip()[:80])
    return None


def _profile_from_home(home: Any) -> str | None:
    """Name the WebUI profile whose home is *home*; None when none matches exactly."""
    if not home:
        return None
    try:
        from api.profiles import get_hermes_home_for_profile

        path = Path(str(home)).resolve()
        candidates = ["default"]
        if Path(str(home)).parent.name == "profiles" and _PROFILE_NAME_RE.fullmatch(Path(str(home)).name):
            candidates.insert(0, Path(str(home)).name)
        for name in candidates:
            if Path(get_hermes_home_for_profile(name)).resolve() == path:
                return name
    except Exception:
        logger.debug("delegate view: cannot name profile home", exc_info=True)
    return None


def live_root_for_home(home: Path) -> Path:
    """Mirror the Agent's ``live_transcript_root``: a populated legacy
    ``delegation_cache/`` wins over ``cache/delegation/``."""
    legacy = home / "delegation_cache"
    try:
        if legacy.is_dir() and any(legacy.iterdir()):
            return legacy / "live"
    except OSError:
        pass
    return home / "cache" / "delegation" / "live"


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _read_bounded_text(path: Path, max_bytes: int) -> str | None:
    try:
        with open(path, "rb") as fh:
            data = fh.read(max_bytes + 1)
    except OSError:
        return None
    if len(data) > max_bytes:
        return None
    return data.decode("utf-8-sig", errors="replace")


def _read_tail(path: Path) -> tuple[str, bool, float | None] | None:
    """Last ``TAIL_BYTES`` of a log, starting on a line boundary."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            start = max(0, size - TAIL_BYTES)
            fh.seek(start)
            data = fh.read(TAIL_BYTES)
        mtime = path.stat().st_mtime
    except OSError:
        return None
    truncated = start > 0
    if truncated:
        cut = data.find(b"\n")
        data = data[cut + 1:] if cut >= 0 else b""
    return _redact(data.decode("utf-8", errors="replace")), truncated, mtime


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

def _registry_records(session_id: str) -> tuple[list[dict[str, Any]], bool | None]:
    """Live in-process children owned by *session_id*.

    Returns ``(records, available)``; ``available`` is None when the Agent
    registry is not importable in this process (a gateway-owned run, or a
    WebUI without the Agent on its path), which callers report as unknown.
    """
    try:
        from agent.subagents import registry as reg
    except Exception:
        return [], None
    out: list[dict[str, Any]] = []
    try:
        with reg._active_subagents_lock:
            records = list(reg._active_subagents.values())
        for record in records:
            if str(record.get("owner_agent_session_id") or "") != session_id:
                continue
            child = record.get("agent")
            log_path = str(getattr(child, "_live_transcript_path", "") or "")
            match = _TASK_LOG_RE.search(log_path)
            delegation_id = _valid_delegation_id(record.get("delegation_id"))
            if delegation_id is None and log_path:
                delegation_id = _valid_delegation_id(Path(log_path).parent.name)
            route = getattr(child, "_delegate_route", None)
            out.append({
                "delegation_id": delegation_id,
                "task_index": _as_index(int(match.group(1))) if match else None,
                "status": str(record.get("status") or "running"),
                "started_at": record.get("started_at") if isinstance(record.get("started_at"), (int, float)) else None,
                "tool_count": record.get("tool_count") if isinstance(record.get("tool_count"), int) else None,
                "model": record.get("model") if isinstance(record.get("model"), str) else None,
                "subagent_id": record.get("subagent_id") if isinstance(record.get("subagent_id"), str) else None,
                "child_session_id": str(getattr(child, "session_id", "") or "") or None,
                "profile": _profile_from_home(getattr(child, "_delegate_profile_home", None)),
                "route_label": _route_label(route),
            })
    except Exception:
        logger.debug("delegate view: registry read failed", exc_info=True)
        return [], None
    return out, True


def _readonly_connect(db_path: Path) -> sqlite3.Connection | None:
    try:
        if not db_path.exists():
            return None
        from api.agent_sessions import state_db_readonly_uri

        return sqlite3.connect(state_db_readonly_uri(db_path.resolve()), uri=True, timeout=2.0)
    except (OSError, sqlite3.Error):
        logger.debug("delegate view: cannot open %s", db_path, exc_info=True)
        return None


def _ledger_rows(conn: sqlite3.Connection | None, session_id: str) -> list[dict[str, Any]]:
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT delegation_id, state, delivery_state, dispatched_at, completed_at, result_json "
            "FROM async_delegations WHERE origin_ui_session_id = ? OR origin_session = ? "
            "OR parent_session_id = ? ORDER BY dispatched_at DESC LIMIT ?",
            (session_id, session_id, session_id, MAX_DELEGATIONS),
        ).fetchall()
    except sqlite3.Error:
        return []
    out = []
    for delegation_id, state, delivery, dispatched, completed, result_json in rows:
        did = _valid_delegation_id(delegation_id)
        if did is None:
            continue
        results = []
        if isinstance(result_json, str) and len(result_json) <= TOOL_RESULT_MAX_CHARS:
            try:
                results = _result_entries(json.loads(result_json))
            except ValueError:
                results = []
        out.append({
            "delegation_id": did,
            "state": state if isinstance(state, str) else None,
            "delivery_state": delivery if isinstance(delivery, str) else None,
            "dispatched_at": dispatched if isinstance(dispatched, (int, float)) else None,
            "completed_at": completed if isinstance(completed, (int, float)) else None,
            "results": results,
        })
    return out


def _child_sessions(conn: sqlite3.Connection | None, session_id: str) -> tuple[dict[str, str], set[str]]:
    """Stored children of *session_id*: ``({subagent_id: child id}, {child ids with messages})``.

    A child row is reserved before its first turn is persisted; until it has a
    message the WebUI cannot open it, so only children with messages are linked.
    """
    if conn is None:
        return {}, set()
    try:
        rows = conn.execute(
            "SELECT s.id, json_extract(s.model_config, '$._subagent_id'), "
            "EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id) FROM sessions s "
            "WHERE s.parent_session_id = ? AND s.source = 'subagent' LIMIT 500",
            (session_id,),
        ).fetchall()
    except sqlite3.Error:
        return {}, set()
    by_subagent = {str(sub): str(sid) for sid, sub, _ in rows if isinstance(sub, str) and sub and isinstance(sid, str)}
    readable = {str(sid) for sid, _, has in rows if isinstance(sid, str) and has}
    return by_subagent, readable


def _result_entries(payload: Any) -> list[dict[str, Any]]:
    """Per-task facts from a ``delegate_task`` result (or ledger result)."""
    if not isinstance(payload, dict):
        return []
    entries = payload.get("results")
    if not isinstance(entries, list):
        return []
    out = []
    for entry in entries[:MAX_TASKS * 4]:
        if not isinstance(entry, dict):
            continue
        index = _as_index(entry.get("task_index"))
        if index is None:
            continue
        status = entry.get("status")
        out.append({
            "task_index": index,
            "status": status if isinstance(status, str) else None,
            "subagent_id": entry.get("subagent_id") if isinstance(entry.get("subagent_id"), str) else None,
            "route_label": _route_label(entry.get("route")),
            "duration_seconds": entry.get("duration_seconds")
            if isinstance(entry.get("duration_seconds"), (int, float)) else None,
        })
    return out


def _transcript_delegations(messages: Iterable[Any]) -> list[dict[str, Any]]:
    """``delegate_task`` results stored in the parent transcript, oldest first."""
    found: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "tool":
            continue
        if (message.get("name") or message.get("tool_name")) != "delegate_task":
            continue
        content = message.get("content")
        if not isinstance(content, str) or not content.lstrip().startswith("{"):
            continue
        if len(content) > TOOL_RESULT_MAX_CHARS:
            continue
        try:
            payload = json.loads(content)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        ids = []
        did = _valid_delegation_id(payload.get("delegation_id"))
        if did:
            ids.append(did)
        units = payload.get("units")
        if isinstance(units, list):
            for unit in units[:MAX_DELEGATIONS]:
                if isinstance(unit, dict):
                    uid = _valid_delegation_id(unit.get("delegation_id"))
                    if uid and uid not in ids:
                        ids.append(uid)
        results = _result_entries(payload)
        background = payload.get("status") == "dispatched"
        for did in ids:
            found.append({"delegation_id": did, "results": results, "background": background})
    return found


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------

def _read_manifest(root: Path, delegation_id: str) -> dict[str, Any] | None:
    path = root / delegation_id / "manifest.json"
    if not _inside(path, root):
        return None
    text = _read_bounded_text(path, MANIFEST_MAX_BYTES)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("delegation_id") not in (None, delegation_id):
        return None
    return data


def _build_delegation(
    delegation_id: str,
    root: Path,
    *,
    sources: list[str],
    live: list[dict[str, Any]],
    results: list[dict[str, Any]],
    ledger: dict[str, Any] | None,
    children: dict[str, str],
    readable: set[str],
    with_tail: bool,
    now: float,
    background: bool = False,
) -> dict[str, Any]:
    manifest = _read_manifest(root, delegation_id) or {}
    tasks: dict[int, dict[str, Any]] = {}

    manifest_tasks = manifest.get("tasks") if isinstance(manifest.get("tasks"), list) else []
    for task in manifest_tasks[:MAX_TASKS * 4]:
        if not isinstance(task, dict):
            continue
        index = _as_index(task.get("index"))
        if index is None:
            continue
        tasks[index] = {
            "index": index,
            "goal": _redact(str(task.get("goal") or "")[:500]),
            "status": task.get("status") if isinstance(task.get("status"), str) else None,
            "exit_reason": task.get("exit_reason") if isinstance(task.get("exit_reason"), str) else None,
            "model": task.get("model") if isinstance(task.get("model"), str) else None,
        }
    for entry in results:
        task = tasks.setdefault(entry["task_index"], {"index": entry["task_index"]})
        if entry.get("status"):
            task["status"] = entry["status"]
        for key in ("subagent_id", "route_label", "duration_seconds"):
            if entry.get(key) is not None:
                task[key] = entry[key]
    for record in live:
        index = record.get("task_index")
        if index is None:
            continue
        task = tasks.setdefault(index, {"index": index})
        task["status"] = record.get("status") or "running"
        task["live"] = True
        for key in ("started_at", "tool_count", "model", "subagent_id", "child_session_id", "profile", "route_label"):
            if record.get(key) is not None:
                task[key] = record[key]

    started = _manifest_epoch(manifest.get("started"))
    completed = _manifest_epoch(manifest.get("completed"))
    if ledger:
        started = started or ledger.get("dispatched_at")
        completed = completed or ledger.get("completed_at")
    ledger_live = bool(ledger and (ledger.get("state") or "") in _RUNNING_STATES)

    out_tasks = []
    for index in sorted(tasks)[:MAX_TASKS]:
        task = tasks[index]
        if not task.get("child_session_id") and task.get("subagent_id") in children:
            task["child_session_id"] = children[task["subagent_id"]]
        if task.get("child_session_id") not in readable:
            task["child_session_id"] = None
        log_path = root / delegation_id / f"task-{index}.log"
        tail = None
        last_activity = None
        if _inside(log_path, root):
            if with_tail:
                read = _read_tail(log_path)
                if read is not None:
                    tail = {"text": read[0], "truncated": read[1]}
                    last_activity = read[2]
            else:
                try:
                    last_activity = log_path.stat().st_mtime
                except OSError:
                    last_activity = None
        status = task.get("status") or "unknown"
        if status in _RUNNING_STATES and not task.get("live") and not ledger_live:
            # Only the manifest says so. Trust it while the log is moving; a
            # silent log with no live source is reported as stale, never as a
            # confident "running" that would keep the client polling forever.
            if last_activity is None or now - last_activity > STALE_AFTER_SECONDS:
                status = "stale"
        task["status"] = status
        task["running"] = status in _RUNNING_STATES
        task["last_activity_at"] = last_activity
        task["tail"] = tail
        task.setdefault("profile", None)
        task.setdefault("route_label", None)
        task["profile_source"] = "live" if task.get("profile") else None
        out_tasks.append(task)

    return {
        "delegation_id": delegation_id,
        "sources": sources,
        "background": bool(ledger) or background,
        "state": ledger.get("state") if ledger else None,
        "delivery_state": ledger.get("delivery_state") if ledger else None,
        "started_at": started,
        "completed_at": completed,
        "model": manifest.get("model") if isinstance(manifest.get("model"), str) else None,
        "log_available": bool(manifest),
        "tasks": out_tasks,
        "running": sum(1 for t in out_tasks if t["running"]),
    }


def session_delegates(
    session_id: str,
    *,
    home: Path,
    messages: Iterable[Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Read-only snapshot of *session_id*'s delegations under profile *home*."""
    now = time.time() if now is None else now
    root = live_root_for_home(Path(home))

    live, registry_available = _registry_records(session_id)
    conn = _readonly_connect(Path(home) / "state.db")
    try:
        ledger = _ledger_rows(conn, session_id)
        children, readable = _child_sessions(conn, session_id)
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    msgs = list(messages or [])[-TRANSCRIPT_SCAN_MESSAGES:]
    transcript = _transcript_delegations(msgs)

    order: list[str] = []
    info: dict[str, dict[str, Any]] = {}

    def note(did: str | None, source: str) -> dict[str, Any] | None:
        if did is None:
            return None
        if did not in info:
            info[did] = {"sources": [], "live": [], "results": [], "ledger": None, "background": False}
            order.append(did)
        if source not in info[did]["sources"]:
            info[did]["sources"].append(source)
        return info[did]

    # Newest first: transcript results are oldest-first, ledger rows newest-first.
    for item in reversed(transcript):
        slot = note(item["delegation_id"], "transcript")
        if slot is not None:
            slot["background"] = slot["background"] or item["background"]
            if item["results"] and not slot["results"]:
                slot["results"] = item["results"]
    for row in ledger:
        slot = note(row["delegation_id"], "ledger")
        if slot is not None:
            slot["ledger"] = row
            if row["results"] and not slot["results"]:
                slot["results"] = row["results"]
    for record in live:
        slot = note(record.get("delegation_id"), "registry")
        if slot is not None:
            slot["live"].append(record)

    def is_live(did: str) -> bool:
        slot = info[did]
        return bool(slot["live"]) or bool(
            slot["ledger"] and (slot["ledger"].get("state") or "") in _RUNNING_STATES
        )

    # Live delegations first, then discovery order (newest first). sorted() is stable.
    ranked = sorted(order, key=lambda did: 0 if is_live(did) else 1)[:MAX_DELEGATIONS]

    delegations = []
    for position, did in enumerate(ranked):
        slot = info[did]
        delegation = _build_delegation(
            did,
            root,
            sources=slot["sources"],
            live=slot["live"],
            results=slot["results"],
            ledger=slot["ledger"],
            children=children,
            readable=readable,
            with_tail=position < TAIL_DELEGATIONS,
            background=slot["background"],
            now=now,
        )
        delegations.append(delegation)

    return {
        "session_id": session_id,
        "status": "ok",
        "live_registry": registry_available,
        "running": sum(d["running"] for d in delegations),
        "delegations": delegations,
        "poll_after_ms": 3000,
    }
