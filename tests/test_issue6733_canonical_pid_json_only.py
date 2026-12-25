"""#6733 re-gate: the canonical ``gateway.pid`` reader must be JSON-only.

The maintainer's remaining item on PR #6733 (status reply of 2026-12-07) is:
"Remove the ``int(raw)`` fallback from canonical PID parsing; valid legacy
integer records already parse as JSON."

The fallback only widened what stale metadata could match: a canonical file
that valid JSON rejects (``+4242``, ``0004242``, ``4_242``) was still coerced
into a PID and then served as process-generation proof for the takeover
exemption in ``_subprocess_became_gateway``.  These tests pin the narrowing on
both levels: the parser contract (``_read_canonical_gateway_record`` returns
``None``) and the behavioural outcome (the restart child is not exempted, so
the timed-out child is terminated).
"""

import json
import time

import api.gateway_restart as gateway_restart


class _FakeProc:
    """Minimal stand-in for the restart subprocess (only ``pid`` is read)."""

    def __init__(self, pid=4242):
        self.pid = pid
        self.terminated = False
        self.killed = False


def _future_timestamp():
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()


def _write_runtime_status(home, **fields):
    (home / "gateway_state.json").write_text(json.dumps(fields), encoding="utf-8")


def _exemption_with_canonical_file(monkeypatch, home, canonical_text):
    """Arm the fixture and return ``_subprocess_became_gateway``'s verdict."""
    _write_runtime_status(
        home,
        gateway_state="running",
        pid=4242,
        start_time=990001,
        updated_at=_future_timestamp(),
    )
    (home / "gateway.pid").write_text(canonical_text, encoding="utf-8")
    monkeypatch.setattr(gateway_restart, "_live_process_start_fingerprint", lambda pid: 990001)
    return gateway_restart._subprocess_became_gateway(
        _FakeProc(), home, proc_started_at=time.time() - 60
    )


def test_non_json_integer_spellings_never_exempt_the_child(monkeypatch, tmp_path):
    """``+4242`` / ``0004242`` / ``4_242`` are not JSON; the fallback made them
    match, so a stale canonical file could exempt a genuinely hung child."""
    for canonical_text in ("+4242", "0004242", "4_242"):
        assert (
            _exemption_with_canonical_file(monkeypatch, tmp_path, canonical_text) is False
        ), f"canonical pid file {canonical_text!r} must not exempt the restart child"


def test_reader_rejects_non_json_integer_spellings(tmp_path):
    """Parser contract: only content ``json.loads`` accepts is a canonical PID."""
    for canonical_text in ("+4242", "0004242", "4_242"):
        (tmp_path / "gateway.pid").write_text(canonical_text, encoding="utf-8")
        assert (
            gateway_restart._read_canonical_gateway_record(tmp_path / "gateway.pid") is None
        ), f"canonical pid file {canonical_text!r} must not parse"


def test_legacy_bare_json_integer_still_exempts_the_child(monkeypatch, tmp_path):
    """Control: a legacy bare integer IS valid JSON, so it still parses."""
    assert _exemption_with_canonical_file(monkeypatch, tmp_path, "4242") is True


def test_reader_still_parses_legacy_bare_integer(tmp_path):
    (tmp_path / "gateway.pid").write_text("4242", encoding="utf-8")
    assert gateway_restart._read_canonical_gateway_record(tmp_path / "gateway.pid") == (
        4242,
        None,
        False,
    )


def test_json_object_record_still_exempts_the_child(monkeypatch, tmp_path):
    """Control: the JSON-object shape Hermes writes is unaffected."""
    record = json.dumps({"pid": 4242, "start_time": 990001})
    assert _exemption_with_canonical_file(monkeypatch, tmp_path, record) is True
