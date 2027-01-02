"""Regression tests for session-scoped steer identity and durable projection."""

import json
import threading

import pytest
from api.models import _project_state_db_message
from api.streaming import (
    _convert_legacy_pending_steers,
    _enqueue_webui_steer,
    _message_identity,
    _steer_display_occurrence_key,
)


def _require_agent_steer_parts():
    """Skip explicitly when the Agent's steer-part module is unavailable."""
    pytest.importorskip("agent.interrupt_control")


def _steer(session_id, steer_id, text="same steer text"):
    return {
        "role": "user",
        "content": text,
        "display_kind": "steer",
        "session_id": session_id,
        "steer_id": steer_id,
    }


def test_occurrence_key_requires_session_and_steer_id():
    first = _steer("session-a", "shared-id")
    second = _steer("session-b", "shared-id")

    assert _steer_display_occurrence_key(first, "session-a") != _steer_display_occurrence_key(second, "session-b")
    assert _steer_display_occurrence_key(_steer("session-a", None), "session-a") is None
    assert _steer_display_occurrence_key(_steer(None, "shared-id"), None) is None


def test_steer_identity_never_falls_back_to_text():
    first = _steer("session-a", "steer-1")
    second = _steer("session-a", "steer-2")

    assert _message_identity(first, "session-a") != _message_identity(second, "session-a")
    assert _message_identity(_steer("session-a", None), "session-a") is None


def test_state_db_projection_restores_steer_display_identity():
    row = {
        "id": 42,
        "role": "user",
        "content": "steer text",
        "timestamp": 1.0,
        "display_kind": "steer",
        "display_metadata": json.dumps({"steer_id": "steer-9"}),
    }
    available = set(row)
    projected = _project_state_db_message(
        row,
        available,
        "id",
        ["display_kind", "display_metadata"],
        session_id="session-a",
    )

    assert projected["display_kind"] == "steer"
    assert projected["session_id"] == "session-a"
    assert projected["steer_id"] == "steer-9"
    assert projected["display_metadata"] == {
        "steer_id": "steer-9", "session_id": "session-a"
    }


def test_steer_identity_requires_explicit_session_context():
    first = _steer("session-a", "shared-id")

    # A row's own owner is authoritative when the caller also supplies context,
    # but an omitted/None context must not silently turn a bare ID into identity.
    assert _steer_display_occurrence_key(first, None) is None
    assert _message_identity(first, None) is None
    assert _steer_display_occurrence_key(first, "session-a") == (
        "steer", "session-a:shared-id"
    )
    assert _steer_display_occurrence_key(first, "session-b") == (
        "steer", "session-a:shared-id"
    )
    assert _steer_display_occurrence_key(_steer(None, "shared-id"), "session-a") == (
        "steer", "session-a:shared-id"
    )

    row = {
        "id": 43,
        "role": "user",
        "content": "steer text",
        "timestamp": 1.0,
        "display_kind": "steer",
        "display_metadata": json.dumps({"steer_id": "steer-10"}),
    }
    projected = _project_state_db_message(
        row,
        set(row),
        "id",
        ["display_kind", "display_metadata"],
        session_id=None,
    )
    assert "steer_id" not in projected
    projected = _project_state_db_message(
        row,
        set(row),
        "id",
        ["display_kind", "display_metadata"],
        session_id="session-a",
    )
    assert projected["session_id"] == "session-a"
    assert projected["steer_id"] == "steer-10"


class _Part:
    def __init__(self, text, ticket=None, voice=None, steer_id=None, session_id=None):
        self.text = text
        self.ticket = ticket
        self.voice = voice
        self.steer_id = steer_id
        self.session_id = session_id

    def _replace(self, **changes):
        values = {
            "text": self.text,
            "ticket": self.ticket,
            "voice": self.voice,
            "steer_id": self.steer_id,
            "session_id": self.session_id,
        }
        values.update(changes)
        return _Part(**values)


class _QueueAgent:
    def __init__(self, parts):
        self._pending_steer_parts = list(parts)
        self._pending_steer = "\n".join(part.text for part in parts) or None
        self._pending_steer_lock = threading.Lock()


def test_pending_conversion_requires_session_and_keeps_gateway_ticket_separate():
    _require_agent_steer_parts()
    agent = _QueueAgent([_Part("legacy", ticket="gateway-ticket")])

    records = _convert_legacy_pending_steers(agent, "session-a", {0: "new-steer"})

    assert records == [{
        "index": 0,
        "session_id": "session-a",
        "steer_id": "new-steer",
        "converted": True,
    }]
    part = agent._pending_steer_parts[0]
    assert part.session_id == "session-a"
    assert part.steer_id == "new-steer"
    assert part.ticket == "gateway-ticket"


def test_pending_conversion_does_not_cross_session_boundaries(monkeypatch):
    _require_agent_steer_parts()
    from api import streaming

    part = _Part("other", steer_id="other-steer", session_id="session-b")
    agent = _QueueAgent([part])
    conversion_calls = []
    original_convert = streaming._steer_part_with_identity

    def record_conversion(*args, **kwargs):
        conversion_calls.append(args)
        return original_convert(*args, **kwargs)

    monkeypatch.setattr(streaming, "_steer_part_with_identity", record_conversion)

    assert _convert_legacy_pending_steers(agent, "session-a", {0: "new-steer"}) == []
    assert conversion_calls == [], "the foreign-session part must be rejected before conversion"
    assert agent._pending_steer_parts[0] is part
    assert part.session_id == "session-b"
    assert part.steer_id == "other-steer"


def test_pending_conversion_preserves_unowned_nonnumeric_identity():
    _require_agent_steer_parts()
    part = _Part("already identified", steer_id="non-numeric")
    agent = _QueueAgent([part])

    assert _convert_legacy_pending_steers(agent, "session-a", {0: "new-steer"}) == []
    assert agent._pending_steer_parts[0] is part
    assert agent._pending_steer_parts[0].session_id is None
    assert agent._pending_steer_parts[0].steer_id == "non-numeric"


def test_pending_conversion_with_requested_ids_only_touches_requested_entries():
    _require_agent_steer_parts()
    first = _Part("first")
    second = _Part("second")
    agent = _QueueAgent([first, second])

    records = _convert_legacy_pending_steers(agent, "session-a", {0: "new-first"})

    assert records == [{
        "index": 0, "session_id": "session-a", "steer_id": "new-first", "converted": True,
    }]
    assert agent._pending_steer_parts[0].steer_id == "new-first"
    assert agent._pending_steer_parts[1] is second
    assert second.session_id is None and second.steer_id is None


def test_import_endpoint_refuses_ambiguous_active_and_cached_agents(monkeypatch):
    _require_agent_steer_parts()
    from types import SimpleNamespace
    from api import config, streaming
    from tests.test_real_steer import _captured_response, _make_handler

    active = _QueueAgent([_Part("active legacy")])
    cached = _QueueAgent([_Part("cached legacy")])
    active.session_id = cached.session_id = "session-a"
    session = SimpleNamespace(active_stream_id="run")
    monkeypatch.setattr(streaming, "get_session", lambda sid: session)
    monkeypatch.setattr(config, "AGENT_INSTANCES", {"run": active})
    monkeypatch.setattr(config, "SESSION_AGENT_CACHE", {"session-a": (cached, "sig")})
    handler = _make_handler()

    streaming._handle_legacy_pending_steer_import(
        handler,
        {"session_id": "session-a", "pending": [{"index": 0, "steer_id": "new-steer"}]},
        "session-a",
    )

    assert _captured_response(handler) == {
        "ok": True, "pending_steers": [], "ambiguous": True,
    }
    assert active._pending_steer_parts[0].steer_id is None
    assert cached._pending_steer_parts[0].steer_id is None


def test_enqueue_passes_session_steer_and_gateway_identity_explicitly():
    class Agent:
        def __init__(self):
            self.calls = []

        def steer(self, text, *, ticket=None, voice=None, steer_id=None, session_id=None):
            self.calls.append((text, ticket, steer_id, session_id))
            return True

    agent = Agent()
    accepted, steer_id = _enqueue_webui_steer(
        agent, "text", "session-a", "steer-1", ticket="gateway-ticket"
    )

    assert accepted is True
    assert steer_id == "steer-1"
    assert agent.calls == [("text", "gateway-ticket", "steer-1", "session-a")]


def test_browser_message_identity_key_uses_steer_composite_identity():
    import subprocess
    from pathlib import Path
    import pytest
    from tests._jsfn import function_body, node_config

    root = Path(__file__).resolve().parents[1]
    node, available = node_config()
    if not available:
        pytest.skip("node is required for the browser identity harness")
    messages = (root / "static" / "messages.js").read_text(encoding="utf-8")
    commands = (root / "static" / "commands.js").read_text(encoding="utf-8")
    script = function_body(commands, "_steerCompositeKey") + "\n" + function_body(
        messages, "_messageIdentityKey"
    ) + r"""
const rows = [
  {role:'user',content:'same',display_kind:'steer',session_id:'session-a',steer_id:'one',timestamp:1},
  {role:'user',content:'same',display_kind:'steer',session_id:'session-a',steer_id:'two',timestamp:1},
  {role:'user',content:'same',display_kind:'steer',session_id:'session-a',steer_id:null,timestamp:1},
  {role:'user',content:'same',timestamp:1},
];
console.log(JSON.stringify(rows.map(_messageIdentityKey)));
"""
    result = subprocess.run([node, "-e", script], text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1]) == [
        "steer:session-a:one",
        "steer:session-a:two",
        "",
        "user|1|same",
    ]
