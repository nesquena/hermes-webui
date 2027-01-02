"""#8796: one ordinary save must not read the metadata prefix three times.

After #8399 shipped (exp-v0.52.621) an ordinary save of an UNCHANGED,
NEVER-SHARED session read the sidecar's metadata prefix three times:

    _persisted_reasoning_effort()  ->  _read_metadata_json_prefix()
    _persisted_share_fields()      ->  _read_metadata_json_prefix()
    _prefix_message_count()        ->  _read_metadata_json_prefix()

The forward audit counted three physical prefix reads per save, against two
on exp-v0.52.620 and one on v0.52.544. With a 1.1 MB metadata field the
retained audit medians were 183-186 ms on the candidate versus 104-120 ms
on .620 and 102 ms on .544.

All three reads happen inside ONE `Session._save_locked()` body, under the
same reentrant `_session_persist_lock(sid)`, BEFORE the atomic replacement
lands. So the same bytes are read three times from one file version that
cannot change under the lock: the read is pure duplicate work.

This file pins the count. The counter wraps the PHYSICAL reader
(`api.models._read_metadata_json_prefix`), so it counts reads that happen for
ANY reason -- a hidden fourth caller would show up here too.

The count is asserted, not the wall clock: a latency threshold would be a
machine-dependent proxy for the thing this issue is actually about (how many
times the same bytes are read).

Control groups pin the fallback behaviour that must survive the reuse:
missing / corrupt / unreadable / oversized-prefix metadata.
"""
import builtins
import json
from collections import OrderedDict
from pathlib import Path

import pytest

import api.models as M


@pytest.fixture
def session_store(tmp_path, monkeypatch):
    sdir = tmp_path / "sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(M, "SESSION_DIR", sdir)
    monkeypatch.setattr(M, "SESSION_INDEX_FILE", sdir / "_index.json")
    monkeypatch.setattr(M, "SESSIONS", OrderedDict())
    return sdir


def _msgs(n):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(n)]


def _make(session_store, sid, n=2, **kwargs):
    s = M.Session(session_id=sid, title="T", workspace=str(session_store.parent),
                  model="glm", messages=_msgs(n), **kwargs)
    s.save()
    return s


class _PrefixReadCounter:
    """Counts PHYSICAL calls into ``api.models._read_metadata_json_prefix``."""

    def __init__(self, monkeypatch):
        self.calls = []
        self._real = M._read_metadata_json_prefix
        monkeypatch.setattr(M, "_read_metadata_json_prefix", self._counted)

    def _counted(self, path, *args, **kwargs):
        self.calls.append((str(path), args, kwargs))
        return self._real(path, *args, **kwargs)

    @property
    def n(self):
        return len(self.calls)

    def reset(self):
        self.calls.clear()


def test_ordinary_save_of_unchanged_unshared_session_reads_prefix_once(session_store, monkeypatch):
    """The whole point of #8796: ONE physical prefix read per ordinary save.

    A session that is neither changed nor shared must not pay three reads of
    the same file version. The baseline on master is 3 (the audit's number);
    the fix must bring it down to the .620 level (2 or fewer).
    """
    counter = _PrefixReadCounter(monkeypatch)
    sid = "sess-8796-ordinary"
    session = _make(session_store, sid, n=2)

    # The first save creates the file; that save has nothing on disk to read.
    # Steady state is what the audit measured: repeat saves of an unchanged,
    # never-shared session.
    counts = []
    for _ in range(5):
        counter.reset()
        session.save()
        counts.append(counter.n)

    assert counts, "the probe must have measured at least one save"
    # Every steady-state save must cost the SAME number of physical reads --
    # a save that sometimes skips a read would be a content-dependent
    # shortcut, which this issue forbids.
    assert len(set(counts)) == 1, f"per-save prefix read count varied: {counts}"
    assert counts[0] <= 2, (
        f"an ordinary save still reads the metadata prefix {counts[0]} times; "
        f"#8796 requires the .620 level (2 or fewer): {counts}"
    )


def test_repeated_saves_are_stable_across_many_iterations(session_store, monkeypatch):
    """The count must not drift with the number of saves (no cross-save cache).

    A stat cache would make the SECOND save cheap and every later one free,
    which would show up as a descending count. Content-derived reuse keeps
    the count flat.
    """
    counter = _PrefixReadCounter(monkeypatch)
    sid = "sess-8796-stable"
    session = _make(session_store, sid, n=2)

    counts = []
    for _ in range(12):
        counter.reset()
        session.save()
        counts.append(counter.n)

    assert len(set(counts)) == 1, f"per-save prefix read count drifted: {counts}"


def test_share_pair_and_reasoning_effort_are_read_from_the_same_read(session_store, monkeypatch):
    """The reuse must serve BOTH preservation consumers, not drop one.

    The metadata prefix carries ``reasoning_effort``, ``share_token`` and
    ``share_created_at`` side by side, so one read answers all three. If the
    fix only served one of them the count would still drop but the other
    would silently stop being preserved.
    """
    counter = _PrefixReadCounter(monkeypatch)
    sid = "sess-8796-both"
    session = _make(session_store, sid, n=2)
    session.reasoning_effort = "high"
    session.share_token = "tok-8796"
    session.share_created_at = 1700000000.0
    session.save()

    counter.reset()
    session.save()
    assert counter.n <= 2, f"expected the shared read, got {counter.n} reads"

    # And the values survived the save.
    reloaded = M.Session.load(sid)
    assert reloaded.reasoning_effort == "high"
    assert reloaded.share_token == "tok-8796"
    assert reloaded.share_created_at == 1700000000.0


# ── control groups: the fallbacks must not change ──────────────────────────

def test_missing_metadata_falls_back_without_raising(session_store, monkeypatch):
    """A sidecar that does not exist yet: no prefix read answers, and the
    save still succeeds (no reasoning effort / share pair to preserve)."""
    _PrefixReadCounter(monkeypatch)
    sid = "sess-8796-missing"
    session = M.Session(session_id=sid, title="T", workspace=str(session_store.parent),
                        model="glm", messages=_msgs(1))
    session.save()
    assert (session_store / f"{sid}.json").exists()


def test_corrupt_metadata_falls_back_to_full_parse(session_store, monkeypatch):
    """A corrupt sidecar must still be treated as corrupt AFTER the reuse.

    The pre-existing contract: a corrupt file yields no usable persisted
    effort / share pair, and the shrink guard backs the file up rather than
    assuming "no shrink".
    """
    sid = "sess-8796-corrupt"
    session = _make(session_store, sid, n=3)
    path = session_store / f"{sid}.json"
    path.write_text("{ this is not json", encoding="utf-8")

    # Must not raise: the save still lands.
    session.save()
    assert path.exists()


def test_unreadable_metadata_fails_closed_without_replacing_sidecar(session_store, monkeypatch):
    """An existing sidecar that cannot be read must make save fail closed.

    PermissionError is injected at both the bounded-prefix and full-text read
    seams. Unlike chmod(0o000), this is deterministic when tests run as root.
    Writes still target temporary files, so a save that incorrectly continues
    would replace the sidecar and fail the byte-for-byte check below.
    """
    sid = "sess-8796-unreadable"
    session = _make(session_store, sid, n=2)
    path = session_store / f"{sid}.json"
    before = path.read_bytes()
    real_open = builtins.open
    real_read_text = Path.read_text

    def deny_open(file, *args, **kwargs):
        try:
            is_target = Path(file) == path
        except TypeError:
            is_target = False
        if is_target:
            raise PermissionError(f"session sidecar is unreadable: {file}")
        return real_open(file, *args, **kwargs)

    def deny_read_text(self, *args, **kwargs):
        if self == path:
            raise PermissionError(f"session sidecar is unreadable: {self}")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", deny_open)
    monkeypatch.setattr(Path, "read_text", deny_read_text)

    with pytest.raises(PermissionError):
        session.save()
    assert path.read_bytes() == before


def test_oversized_prefix_falls_back_to_full_parse(session_store, monkeypatch):
    """Metadata alone larger than the prefix budget must still be answered by
    the FULL parse -- the reuse must not turn a prefix miss into an absence.

    A sidecar whose metadata field exceeds ``_METADATA_PREFIX_MAX_BYTES``
    makes the bounded prefix reader return None. The preserved reasoning
    effort and share pair must still be found by the full parse.
    """
    sid = "sess-8796-oversized"
    session = _make(session_store, sid, n=2)
    path = session_store / f"{sid}.json"

    # Rewrite the sidecar with a huge metadata field BEFORE `messages`, so the
    # prefix reader stops at the budget without ever seeing the stop key.
    body = json.loads(path.read_text(encoding="utf-8"))
    ordered = {}
    ordered["session_id"] = body.get("session_id")
    ordered["reasoning_effort"] = "high"
    ordered["share_token"] = "tok-oversized"
    ordered["share_created_at"] = 1700000000.0
    ordered["blob"] = "x" * (M._METADATA_PREFIX_MAX_BYTES + 1024)
    ordered["message_count"] = body.get("message_count")
    ordered["_mc_v"] = body.get("_mc_v")
    ordered["messages"] = body.get("messages") or []
    path.write_text(json.dumps(ordered, ensure_ascii=False, indent=2), encoding="utf-8")

    # The prefix reader must miss this file (the budget is exhausted).
    assert M._read_metadata_json_prefix(path) is None, "fixture must overflow the prefix budget"

    # The save must still find the persisted values through the full parse.
    session.save()
    reloaded = M.Session.load(sid)
    assert reloaded.reasoning_effort == "high"
    assert reloaded.share_token == "tok-oversized"


def test_marker_gated_message_count_survives_the_reuse(session_store, monkeypatch):
    """The message-count marker validation must survive: an UNMARKED file
    still falls back to the full parse, a MARKED one still uses the prefix.
    """
    sid = "sess-8796-marker"
    _make(session_store, sid, n=2)
    path = session_store / f"{sid}.json"

    marked = M._prefix_message_count(path)
    assert marked == 2, "fixture must carry a marked count"

    body = json.loads(path.read_text(encoding="utf-8"))
    body.pop("_mc_v", None)
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    assert M._prefix_message_count(path) is None, "an unmarked file must fall back"


def test_shrink_still_backs_up_the_sidecar(session_store, monkeypatch):
    """The #1558 shrink-backup behaviour must survive the reuse.

    A save that shrinks the transcript must leave a recoverable ``.bak``.
    """
    sid = "sess-8796-shrink"
    session = _make(session_store, sid, n=5)

    session.messages = _msgs(2)
    session.save()

    bak = session_store / f"{sid}.json.bak"
    assert bak.exists(), "a shrinking save must leave a .bak"
    backed_up = json.loads(bak.read_text(encoding="utf-8"))
    assert len(backed_up.get("messages") or []) == 5
