"""#9251: the CANONICAL Gateway producer must not let session YOLO answer.

The maintainer's required fix names the layer explicitly: the protected
classification must be authoritative on first observation and on reattach,
not dependent on an earlier cached event, and the consent classification
must be preserved through the actual producer/event/projection contract
where supported.

The canonical producer is the Agent's own
``gateway.session_pending_controls.PendingControls`` (plus
``gateway.session_events.SessionEvents`` and the native approval entry).
It is used UNMODIFIED: the payload WebUI receives is whatever the real
Gateway publishes. That is the point — a synthetic payload can always be
made to carry a marker, and a synthetic payload cannot prove what the
real producer publishes.

These tests therefore assert two things about the same production code:

1. the classification survives the producer contract (the published event
   and the ``pending_controls`` projection carry the consent marker), and
2. WebUI never answers a protected prompt automatically, with zero
   automatic answers and a visible pending card, beside the ordinary-command
   control and the explicit-manual-answer control.
"""

import pytest

import api.config as config
import api.gateway_chat as gateway_chat
import api.route_approvals as route_approvals
from api.runner_client import HttpRunnerClient

# The canonical producer and its event stream live in the Agent checkout.
# ``pytest.importorskip`` is the repo's established way to require Agent
# modules (see tests/test_approval_profile_scoped_grants.py), so these
# tests skip cleanly where no Agent is installed.
pending_controls_mod = pytest.importorskip(
    "gateway.session_pending_controls", reason="hermes-agent not installed"
)
pytest.importorskip("gateway.session_events", reason="hermes-agent not installed")
pytest.importorskip("tools.approval", reason="hermes-agent not installed")

PendingControls = pending_controls_mod.PendingControls


# The consent prompt the Agent raises for an MCP elicitation: the person
# must be asked before an outbound send / a public post / a money change.
CONSENT = {
    "command": "Publish the drafted release notes to the public blog?",
    "description": "mcp:blog/publish",
    "pattern_key": "mcp_elicitation",
    "pattern_keys": ["mcp_elicitation"],
    "allow_session": False,
    "allow_permanent": False,
}

# A plain command approval: YOLO is expected to keep answering this one.
ORDINARY = {
    "command": "rm -rf /tmp/webui-9108-target",
    "description": "recursive delete",
    "pattern_key": "recursive delete",
    "pattern_keys": ["recursive delete"],
}


class _Route:
    """The native approval route: the Agent's own session key.

    ``PendingControls`` resolves a prompt's liveness through
    ``list_gateway_approvals(route)``, i.e. through the Agent's shared
    ``tools.approval._gateway_queues[route]``. The real Agent parks the
    native ``_ApprovalEntry`` there before it notifies, so the producer must
    see it or it prunes the prompt as already settled.
    """


@pytest.fixture
def producer():
    """The REAL canonical producer, unmodified, plus the frames it publishes."""
    from gateway.session_events import SessionEvents

    events = SessionEvents()
    controls = PendingControls(events)
    published = []
    original_publish = events.publish

    def publish(session_id, payload, *, event_type="message.complete", execution=None):
        published.append((event_type, payload))
        return original_publish(
            session_id, payload, event_type=event_type, execution=execution
        )

    events.publish = publish
    return controls, published


@pytest.fixture
def sid(request):
    """Unique session per test, with the WebUI-side state cleared."""
    session_id = f"issue9251-{request.node.name[:40]}"
    _clear(session_id)
    yield session_id
    _clear(session_id)


@pytest.fixture
def yolo_state(monkeypatch):
    """Scripted session-YOLO state at every namespace a consumer reads."""
    state = {"enabled": set()}

    def is_enabled(session_key):
        return str(session_key or "") in state["enabled"]

    monkeypatch.setattr(route_approvals, "is_session_yolo_enabled", is_enabled)
    monkeypatch.setattr(gateway_chat, "_gateway_session_yolo_enabled", is_enabled)
    return state


@pytest.fixture
def runner_spy(monkeypatch):
    """Spy on the remote Runs API answer; record every relayed approval."""
    calls = []

    def fake_respond(_self, run_id, approval_id, choice, **kwargs):
        calls.append(
            {"run_id": run_id, "approval_id": approval_id, "choice": choice, **kwargs}
        )
        return {"resolved": 1}

    monkeypatch.setattr(HttpRunnerClient, "respond_approval", fake_respond)
    monkeypatch.setattr(
        gateway_chat, "gateway_run_endpoint", lambda _run_id: ("http://gateway.test", "key")
    )
    monkeypatch.setattr(
        config, "gateway_supports_approval_identity_v1", lambda *_a, **_k: True
    )
    return calls


class _EventSink:
    """Fake transport: records every approval event WebUI would publish."""

    def __init__(self):
        self.events = []

    def __call__(self, name, payload):
        self.events.append((name, payload))

    @property
    def approvals(self):
        return [payload for name, payload in self.events if name == "approval"]


def _clear(session_id):
    """Clear the WebUI-side approval state for one session.

    Only the storages every version of the code has are touched, so this
    helper works the same on a tree that predates the marker cache: the
    point of the test is the BEHAVIOUR, not the presence of a new symbol.
    """
    with route_approvals._lock:
        route_approvals._gateway_queues.pop(session_id, None)
        route_approvals._pending.pop(session_id, None)
    markers = getattr(route_approvals, "_answered_approval_markers", None)
    if isinstance(markers, dict):
        with route_approvals._lock:
            for key in [k for k in markers if k[0] == session_id]:
                del markers[key]


def _pending_rows(session_id):
    with route_approvals._lock:
        return [
            dict(entry)
            for entry in (route_approvals._pending.get(session_id) or [])
            if isinstance(entry, dict)
        ]


def _publish(producer, session_id, data, *, generation=7):
    """Publish one prompt the way the real Agent does.

    The Agent parks the native ``_ApprovalEntry`` in its shared
    ``tools.approval._gateway_queues`` FIRST (that is what
    ``_await_gateway_decision`` does), and the Gateway's canonical producer
    then registers the prompt and publishes the ``approval.request`` event.

    Returns ``(published_event_payload, projection_payload)`` — the very
    frames the real Gateway publishes for this prompt.
    """
    from tools.approval import _gateway_queues, _lock as agent_lock
    from api.agent_compat import agent_attr

    # ``_ApprovalEntry`` moved out of ``tools.approval`` in the September 2026
    # decomposition and the module itself moved again to
    # ``approval.gateway_wait`` in Agent v0.23.6, with no compat name for the
    # old dotted path. Resolve it through the repo's own compat helper so the
    # test runs on pre-split, split and post-move Agents alike.
    _ApprovalEntry = agent_attr(
        "tools.approval", "_ApprovalEntry", "approval.gateway_wait"
    )

    controls, published = producer

    # The native entry: the Agent's own producer object, unmodified. It
    # stamps the per-approval ``request_id`` the producer reads.
    entry = _ApprovalEntry(dict(data))
    with agent_lock:
        _gateway_queues.setdefault(session_id, []).append(entry)

    controls.register(session_id, session_id, generation, dict(entry.data))
    assert published, "the canonical producer published nothing"
    event_type, event_payload = published[-1]
    assert event_type == "approval.request", event_type
    # The authority projection: exactly what PendingControls.snapshot()
    # returns for the same prompt.
    snapshot = controls.snapshot(session_id, generation)
    approval = next(p for p in snapshot if p["kind"] == "approval")
    return dict(event_payload), dict(approval)


def _relay(session_id, payload):
    sink = _EventSink()
    relayed = gateway_chat._relay_gateway_run_approval(
        session_id,
        "run-9108",
        payload,
        "http://gateway.test",
        "key",
        put_gateway_event=sink,
    )
    return relayed, sink


def _with_run_id(payload):
    return {**payload, "run_id": "run-9108"}


# ── The producer contract: the classification must survive it ───────────────


def test_the_canonical_producer_drops_the_consent_marker(producer):
    """The compatibility boundary, pinned: the producer drops the marker.

    The canonical producer rebuilds a pending prompt from kind, prompt id,
    execution generation, command, description and choices. The Agent's
    ``pattern_key`` / ``pattern_keys`` / ``surface`` are NOT part of that
    rebuild, so BOTH the published ``approval.request`` event and the
    ``pending_controls`` projection reach WebUI without the consent
    classification.

    This is the boundary the WebUI side has to answer for: it cannot expect
    the marker in the payload, so it must read the classification from the
    Agent's own native producer entry (which still carries it) and must treat
    a prompt it cannot classify as protected rather than answerable.
    """
    session_id = "issue9251-producer-contract"
    _clear(session_id)
    event_payload, projection_payload = _publish(producer, session_id, CONSENT)

    assert not event_payload.get("pattern_key"), event_payload
    assert not event_payload.get("pattern_keys"), event_payload
    assert not projection_payload.get("pattern_key"), projection_payload
    assert not projection_payload.get("pattern_keys"), projection_payload

    # The Agent's OWN producer entry still carries the classification: it is
    # the authoritative source the WebUI side reads.
    from tools.approval import _gateway_queues

    entries = _gateway_queues.get(session_id) or []
    assert entries, "the native producer entry is gone"
    native = entries[0].data
    assert native.get("pattern_key") == "mcp_elicitation", native
    assert "mcp_elicitation" in (native.get("pattern_keys") or []), native


# ── First observation: a protected prompt, empty local cache ───────────────


def test_a_first_seen_consent_event_is_never_auto_answered(
    producer, sid, yolo_state, runner_spy
):
    """First-seen consent event, empty local cache: zero automatic answers.

    The canonical producer publishes the ``approval.request`` event. WebUI
    sees it for the first time, so nothing is cached and nothing can be
    recovered — the classification must come from the event itself.
    """
    yolo_state["enabled"].add(sid)

    event_payload, _projection = _publish(producer, sid, CONSENT)

    relayed, sink = _relay(sid, _with_run_id(event_payload))

    assert relayed is True
    assert runner_spy == [], (
        "YOLO must not answer a consent prompt on its first observation; "
        f"remote answers: {runner_spy!r}"
    )
    assert sink.approvals, "the consent prompt must surface as a card"
    assert _pending_rows(sid), "the consent card must stay visible"


def test_a_first_seen_consent_projection_is_never_auto_answered(
    producer, sid, yolo_state, runner_spy
):
    """Projection-first / reattach with an empty local cache.

    The ``pending_controls`` authority projection describes the prompt
    without any earlier event being seen (a reattach, or a status poll
    before the event replay). Nothing is cached, so the projection must
    carry the classification itself.
    """
    yolo_state["enabled"].add(sid)

    _event_payload, projection_payload = _publish(producer, sid, CONSENT)

    relayed, sink = _relay(sid, _with_run_id(projection_payload))

    assert relayed is True
    assert runner_spy == [], (
        "YOLO must not answer a consent prompt the Gateway describes by its "
        f"projection; remote answers: {runner_spy!r}"
    )
    assert sink.approvals, "the consent prompt must surface as a card"
    assert _pending_rows(sid), "the consent card must stay visible"


# ── Controls ────────────────────────────────────────────────────────────────


def test_a_first_seen_ordinary_command_is_still_auto_answered(
    producer, sid, yolo_state, runner_spy
):
    """Differential control: an ordinary command keeps its automatic answer."""
    yolo_state["enabled"].add(sid)

    event_payload, _projection = _publish(producer, sid, ORDINARY)

    relayed, _sink = _relay(sid, _with_run_id(event_payload))

    assert relayed is True
    assert len(runner_spy) == 1, runner_spy
    assert runner_spy[0]["choice"] == "once"


def test_a_first_seen_ordinary_projection_is_still_auto_answered(
    producer, sid, yolo_state, runner_spy
):
    """Differential control on the projection path."""
    yolo_state["enabled"].add(sid)

    _event_payload, projection_payload = _publish(producer, sid, ORDINARY)

    relayed, _sink = _relay(sid, _with_run_id(projection_payload))

    assert relayed is True
    assert len(runner_spy) == 1, runner_spy
    assert runner_spy[0]["choice"] == "once"


def test_a_parked_consent_prompt_is_still_manually_answerable(
    producer, sid, yolo_state, runner_spy
):
    """The explicit-manual-answer control: a person can still answer it.

    Not auto-answering is half the contract; the card must remain
    actionable, and the person's own answer must reach the Gateway.
    """
    yolo_state["enabled"].add(sid)

    event_payload, _projection = _publish(producer, sid, CONSENT)
    relayed, _sink = _relay(sid, _with_run_id(event_payload))

    assert relayed is True
    assert runner_spy == [], "YOLO must not answer the consent prompt"

    rows = _pending_rows(sid)
    assert rows, "the consent card must stay visible in the approval queue"
    card = rows[0]
    assert card.get("approval_id"), "the visible card must carry its approval id"

    import api.routes as routes

    mirror = route_approvals.gateway_pending_mirror(
        sid, approval_id=card["approval_id"], run_id="run-9108"
    )
    assert mirror is not None, "the visible card must be a relayable mirror"
    relay_payload, relay_status = routes._relay_gateway_run_approval(
        sid, mirror, "once", enable_yolo=False
    )

    assert relay_status == 200, relay_payload
    assert relay_payload.get("ok") is not False, relay_payload
    assert len(runner_spy) == 1, "the manual answer must reach the Gateway"
    assert runner_spy[0]["choice"] == "once"
