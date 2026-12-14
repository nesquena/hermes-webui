"""Regression coverage for stale-runtime error diagnostics (#6547).

The stale-Agent-runtime guard already knows the revision it compared against.
Formatting the client-facing 409 message must reuse those two values, never
spawn extra Git commands, never print a commit author email, and must say
"on-disk revision unreadable" instead of echoing the loaded SHA as if it had
been read from disk.
"""

from __future__ import annotations

from pathlib import Path

import pytest


def _prime_guard(monkeypatch, tmp_path: Path, *, old: str, fresh):
    from api import agent_runtime

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(agent_runtime, "_AGENT_SOURCE_DIR", agent_dir)
    monkeypatch.setattr(agent_runtime, "_AGENT_MODULE_PATH", agent_dir / "run_agent.py")
    monkeypatch.setattr(agent_runtime, "_AGENT_REVISION", old)
    monkeypatch.setattr(agent_runtime, "_HERMES_HOME", home)
    monkeypatch.setattr(agent_runtime, "_AGENT_PYTHON", None)

    def reader(*args, **kwargs):
        if isinstance(fresh, BaseException):
            raise fresh
        return fresh

    monkeypatch.setattr(agent_runtime, "_read_agent_revision", reader)
    return agent_runtime


def test_stale_message_reports_compared_short_revisions_without_more_git(
    monkeypatch, tmp_path: Path
):
    old = "1111111122222222333333334444444455555555"
    fresh = "aaaaaaaaabbbbbbbbccccccccddddddddeeeeeeee"
    runtime = _prime_guard(monkeypatch, tmp_path, old=old, fresh=fresh)

    extra_calls = []

    def forbidden_run(*args, **kwargs):
        extra_calls.append(args)
        raise AssertionError("formatting the stale message must not invoke git")

    monkeypatch.setattr(runtime.subprocess, "run", forbidden_run)

    with pytest.raises(runtime.AgentRuntimeChangedError) as excinfo:
        runtime.ensure_agent_runtime_current()

    message = str(excinfo.value)
    assert "(loaded 11111111, on-disk aaaaaaaa)" in message
    assert "Hermes Agent was updated while Hermes WebUI was running" in message
    assert "Restart Hermes WebUI manually" in message
    assert "@" not in message
    assert extra_calls == []


def test_stale_message_reports_unreadable_revision_without_self_comparison(
    monkeypatch, tmp_path: Path
):
    old = "1111111122222222333333334444444455555555"
    runtime = _prime_guard(monkeypatch, tmp_path, old=old, fresh=None)

    with pytest.raises(runtime.AgentRuntimeChangedError) as excinfo:
        runtime.ensure_agent_runtime_current()

    message = str(excinfo.value)
    assert "(loaded 11111111, on-disk revision unreadable)" in message
    assert "was 11111111, now" not in message
    assert "@" not in message


def test_format_stale_message_is_pure_and_tolerates_missing_sides(monkeypatch):
    from api import agent_runtime

    formatter = getattr(agent_runtime, "_format_stale_message", None)
    assert callable(formatter), "expected a pure _format_stale_message(old, fresh)"

    def forbidden_run(*args, **kwargs):
        raise AssertionError("the formatter must not invoke git")

    monkeypatch.setattr(agent_runtime.subprocess, "run", forbidden_run)

    message = formatter("abcdef1234567890", "1234567890abcdef")
    assert "(loaded abcdef12, on-disk 12345678)" in message
    assert "Hermes Agent was updated while Hermes WebUI was running" in message
    assert "Restart Hermes WebUI manually" in message
    assert "@" not in message

    unreadable = formatter("abcdef1234567890", None)
    assert "(loaded abcdef12, on-disk revision unreadable)" in unreadable
    assert "was abcdef12, now" not in unreadable

    unknown = formatter(None, "1234567890abcdef")
    assert "(loaded ?, on-disk 12345678)" in unknown


def test_matching_revision_stays_a_control_no_raise(monkeypatch, tmp_path: Path):
    same = "1111111122222222333333334444444455555555"
    runtime = _prime_guard(monkeypatch, tmp_path, old=same, fresh=same)
    runtime.ensure_agent_runtime_current()
