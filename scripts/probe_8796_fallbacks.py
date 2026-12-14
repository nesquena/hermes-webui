"""#8796: the fallback behaviour must be IDENTICAL before and after the reuse.

Run this on BOTH the baseline (master) tree and the candidate tree and diff
the output. Any line that differs is a behaviour change.

Covers the four control groups the issue names:
  missing     -- no sidecar yet
  corrupt     -- the sidecar is not JSON
  unreadable  -- the sidecar exists but cannot be read
  oversized   -- the metadata alone overflows the prefix budget

Plus the preservation outcomes that must not change:
  reasoning effort, share pair, message count marker, shrink backup.
"""
import json
import os
import pathlib
import stat
import sys
import tempfile
import traceback
from collections import OrderedDict

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import api.models as M  # noqa: E402


def _msgs(n):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(n)]


def _out(label, value):
    print(f"{label}: {value}")


def _session_store(d):
    sdir = pathlib.Path(d) / "sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    return sdir


def case_missing(sdir):
    """No sidecar on disk yet: the save creates it and must not raise."""
    sid = "ctl-missing"
    s = M.Session(session_id=sid, title="T", workspace=str(sdir.parent), model="glm",
                  messages=_msgs(1))
    try:
        s.save()
        _out("missing.save", "ok")
    except Exception as exc:
        _out("missing.save", f"raised {type(exc).__name__}")
    _out("missing.file_exists", (sdir / f"{sid}.json").exists())
    _out("missing.persisted_effort", repr(M._persisted_reasoning_effort(sdir / f"{sid}.json")))
    _out("missing.persisted_share", repr(M._persisted_share_fields(sdir / f"{sid}.json")))


def case_corrupt(sdir):
    """A sidecar that is not JSON: no usable values, and the save still lands."""
    sid = "ctl-corrupt"
    s = M.Session(session_id=sid, title="T", workspace=str(sdir.parent), model="glm",
                  messages=_msgs(3))
    s.save()
    path = sdir / f"{sid}.json"
    path.write_text("{ this is not json", encoding="utf-8")
    try:
        s.save()
        _out("corrupt.save", "ok")
    except Exception as exc:
        _out("corrupt.save", f"raised {type(exc).__name__}")
    _out("corrupt.persisted_effort", repr(M._persisted_reasoning_effort(path)))
    _out("corrupt.persisted_share", repr(M._persisted_share_fields(path)))
    _out("corrupt.prefix_count", repr(M._prefix_message_count(path)))
    _out("corrupt.file_exists", path.exists())


def case_unreadable(sdir):
    """A sidecar that exists but cannot be read: the consumer contracts."""
    sid = "ctl-unreadable"
    s = M.Session(session_id=sid, title="T", workspace=str(sdir.parent), model="glm",
                  messages=_msgs(2))
    s.save()
    path = sdir / f"{sid}.json"
    os.chmod(path, 0o000)
    try:
        try:
            value = M._persisted_reasoning_effort(path)
            _out("unreadable.persisted_effort", repr(value))
        except Exception as exc:
            _out("unreadable.persisted_effort", f"raised {type(exc).__name__}")
        try:
            value = M._persisted_share_fields(path)
            _out("unreadable.persisted_share", repr(value))
        except Exception as exc:
            _out("unreadable.persisted_share", f"raised {type(exc).__name__}")
        try:
            value = M._prefix_message_count(path)
            _out("unreadable.prefix_count", repr(value))
        except Exception as exc:
            _out("unreadable.prefix_count", f"raised {type(exc).__name__}")
        try:
            s.save()
            _out("unreadable.save", "ok")
        except Exception as exc:
            _out("unreadable.save", f"raised {type(exc).__name__}")
    finally:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def case_oversized(sdir):
    """Metadata alone larger than the prefix budget: the full parse answers."""
    sid = "ctl-oversized"
    s = M.Session(session_id=sid, title="T", workspace=str(sdir.parent), model="glm",
                  messages=_msgs(2))
    s.save()
    path = sdir / f"{sid}.json"
    body = json.loads(path.read_text(encoding="utf-8"))
    ordered = {
        "session_id": body.get("session_id"),
        "reasoning_effort": "high",
        "share_token": "tok-oversized",
        "share_created_at": 1700000000.0,
        "blob": "x" * (M._METADATA_PREFIX_MAX_BYTES + 1024),
        "message_count": body.get("message_count"),
        "_mc_v": body.get("_mc_v"),
        "messages": body.get("messages") or [],
    }
    path.write_text(json.dumps(ordered, ensure_ascii=False, indent=2), encoding="utf-8")
    _out("oversized.prefix_is_none", M._read_metadata_json_prefix(path) is None)
    try:
        value = M._persisted_reasoning_effort(path)
        _out("oversized.persisted_effort", repr(value))
    except Exception as exc:
        _out("oversized.persisted_effort", f"raised {type(exc).__name__}")
    try:
        value = M._persisted_share_fields(path)
        _out("oversized.persisted_share", repr(value))
    except Exception as exc:
        _out("oversized.persisted_share", f"raised {type(exc).__name__}")
    try:
        value = M._prefix_message_count(path)
        _out("oversized.prefix_count", repr(value))
    except Exception as exc:
        _out("oversized.prefix_count", f"raised {type(exc).__name__}")
    try:
        s.save()
        _out("oversized.save", "ok")
    except Exception as exc:
        _out("oversized.save", f"raised {type(exc).__name__}")


def case_preservation(sdir):
    """Preservation outcomes: effort, share pair, marker, shrink backup."""
    sid = "ctl-preserve"
    s = M.Session(session_id=sid, title="T", workspace=str(sdir.parent), model="glm",
                  messages=_msgs(5))
    s.save()
    path = sdir / f"{sid}.json"
    _out("preserve.marker_count", repr(M._prefix_message_count(path)))
    _out("preserve.persisted_effort", repr(M._persisted_reasoning_effort(path)))
    _out("preserve.persisted_share", repr(M._persisted_share_fields(path)))

    # An UNMARKED file must still fall back.
    body = json.loads(path.read_text(encoding="utf-8"))
    body.pop("_mc_v", None)
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    _out("preserve.unmarked_count", repr(M._prefix_message_count(path)))

    # Shrink must still leave a recoverable backup.
    s2 = M.Session(session_id="ctl-shrink", title="T", workspace=str(sdir.parent), model="glm",
                   messages=_msgs(5))
    s2.save()
    bak = sdir / "ctl-shrink.json.bak"
    s2.messages = _msgs(2)
    s2.save()
    _out("preserve.shrink_bak_exists", bak.exists())
    if bak.exists():
        backed = json.loads(bak.read_text(encoding="utf-8"))
        _out("preserve.shrink_bak_count", len(backed.get("messages") or []))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        sdir = _session_store(d)
        old_dir, old_sessions, old_index = M.SESSION_DIR, M.SESSIONS, M.SESSION_INDEX_FILE
        M.SESSION_DIR = sdir
        M.SESSIONS = OrderedDict()
        M.SESSION_INDEX_FILE = sdir / "_index.json"
        try:
            case_missing(sdir)
            case_corrupt(sdir)
            case_unreadable(sdir)
            case_oversized(sdir)
            case_preservation(sdir)
        except Exception:
            traceback.print_exc()
            raise
        finally:
            M.SESSION_DIR, M.SESSIONS, M.SESSION_INDEX_FILE = old_dir, old_sessions, old_index
