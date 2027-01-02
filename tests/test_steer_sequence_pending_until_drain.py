"""Steer acceptance and buffer draining are not the same as visible activation."""
from types import SimpleNamespace

import pytest
from api import streaming


def test_acceptance_waits_for_actual_steer_activation():
    SteerPart = pytest.importorskip("agent.interrupt_control").SteerPart

    events = []
    agent = SimpleNamespace(drained=False)

    def original_drain():
        agent.drained = True
        part = SteerPart(None, "guidance", steer_id="steer-1", session_id="session-1")
        agent._steer_last_drain = ("guidance", [part])
        return "guidance"

    agent._drain_pending_steer = original_drain
    streaming._install_webui_steer_hooks(
        agent,
        lambda event, data: events.append((event, data)),
        "session-1",
    )

    streaming._emit_acceptance(agent, "guidance", "session-1", "steer-1")

    # Acceptance is only a pending-queue acknowledgement. It must not emit the
    # stream-promotion phase before the agent has consumed the steer.
    assert agent.drained is False
    assert [(event, data["phase"]) for event, data in events] == [
        ("steer_delivered", "acceptance")
    ]

    agent._drain_pending_steer()

    # Looking at/removing a buffered steer is not enough: if no tool row can
    # take it, the browser must leave it pending. Activation is a separate
    # callback made after the standalone user row is appended for the response.
    assert agent.drained is True
    assert [(event, data["phase"]) for event, data in events] == [
        ("steer_delivered", "acceptance")
    ]

    agent._webui_steer_activated("guidance", "session-1")
    assert [(event, data["phase"]) for event, data in events] == [
        ("steer_delivered", "acceptance"),
        ("steer_delivered", "drain"),
    ]
    assert events[-1][1]["text"] == "guidance"
    assert events[-1][1]["session_id"] == "session-1"
    assert events[-1][1]["steer_id"] == "steer-1"
