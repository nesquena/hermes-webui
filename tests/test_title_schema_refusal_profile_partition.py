"""Production-worker profile partition for the title schema-refusal memo (#9245).

The memo must be keyed by the *captured* owning-profile identity of the
session that owns the title request.  A background title worker runs under
``profile_env_for_background_worker``, which is a no-op for the default
profile, and the process-wide ``HERMES_HOME`` env mirror may at that moment
hold another profile's home.  The memo must never read that mirror as proof
of ownership: a negative capability decision recorded for profile A must not
change a default-profile title request.

These regressions drive the real production worker scope
(``_run_background_title_update``), including the concurrent case where a
named profile's worker is mirroring its home into the process environment
while the default profile's worker runs.  They stay green on frozen master
(which has no memo), go red on the unfixed integration because the memo key
resolves to profile A's home through the shared env mirror, and pass again on
the repaired candidate.
"""

import os
import threading
import types
from unittest.mock import MagicMock, patch

import pytest

from api import streaming

PROFILE_A = "profile-a"
ENDPOINT = "https://shared.example.test/v1"
MODEL = "same-model"

_SCHEMA_REJECTED = "{'error': {'message': \"Unsupported parameter: 'response_format'\"}}"


class _StatusError(Exception):
    def __init__(self, status_code, message=""):
        super().__init__(f"Error code: {status_code} - {message}")
        self.status_code = status_code


def _response(content):
    return types.SimpleNamespace(choices=[types.SimpleNamespace(
        message=types.SimpleNamespace(content=content), finish_reason="stop",
    )])


def _agent(create):
    client = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)),
    )
    agent = MagicMock()
    agent.api_mode = "chat_completions"
    agent.provider = "custom"
    agent.model = MODEL
    agent.base_url = ENDPOINT
    agent.reasoning_config = None
    agent._build_api_kwargs.return_value = {"model": MODEL, "messages": []}
    agent._ensure_primary_openai_client.return_value = client
    return agent


def _session(profile=None):
    from api.models import title_from

    messages = [
        {"role": "user", "content": "Explain the docker volume permission fix."},
        {"role": "assistant", "content": "Use a named volume with the right owner."},
    ]
    session = MagicMock()
    session.profile = profile
    session.session_id = f"s-9245-{profile or 'default'}"
    session.title = title_from(messages, "Untitled")
    session.llm_title_generated = False
    session.messages = messages
    # A MagicMock auto-creates any attribute, so the #8852/#9019 mark would read
    # as set and get_session would refuse this session.
    session._sidecar_names_other_session = None
    session.save = MagicMock()
    return session


def _run_title_worker(session, create):
    """Drive the real production background-title worker."""
    events = []
    with patch("api.streaming._aux_title_generation_enabled", return_value=True), \
         patch("api.streaming._aux_title_configured", return_value=False), \
         patch("api.streaming.get_session", return_value=session), \
         patch("api.streaming.SESSIONS", {}), \
         patch("api.streaming.LOCK", threading.Lock()):
        streaming._run_background_title_update(
            session.session_id,
            "Explain the docker volume permission fix.",
            "Use a named volume with the right owner.",
            session.title,
            lambda event, data: events.append((event, data)),
            agent=_agent(create),
        )
    return events


@pytest.fixture(autouse=True)
def _clear_memo_when_present():
    """Isolate tests; frozen master has no memo attribute yet."""
    memo = getattr(streaming, "_TITLE_SCHEMA_REFUSALS", None)
    lock = getattr(streaming, "_TITLE_SCHEMA_REFUSALS_LOCK", None)
    if memo is not None and lock is not None:
        with lock:
            memo.clear()
    yield
    memo = getattr(streaming, "_TITLE_SCHEMA_REFUSALS", None)
    lock = getattr(streaming, "_TITLE_SCHEMA_REFUSALS_LOCK", None)
    if memo is not None and lock is not None:
        with lock:
            memo.clear()


def test_default_profile_worker_does_not_inherit_a_concurrent_named_profiles_refusal():
    """A default-profile title worker must not reuse a named profile's refusal.

    Production sequence: profile A's background title worker mirrors its home
    into the process environment, records a schema refusal on the shared
    endpoint+model, and is still running.  The default profile's worker starts
    in that window.  The default profile never refused the schema, so it must
    probe the schema again instead of inheriting A's negative decision.
    """
    named_calls = []
    refusal_recorded = threading.Event()
    release_named = threading.Event()

    def named_create(**kwargs):
        named_calls.append("response_format" in kwargs)
        if "response_format" in kwargs:
            raise _StatusError(400, _SCHEMA_REJECTED)
        # The named worker's scope is still active here: its home is mirrored
        # into the process environment for the whole worker body.  The refusal
        # is already recorded, so this request is the memo hit that keeps the
        # worker inside the scope while the default worker runs.
        refusal_recorded.set()
        release_named.wait(30)
        return _response("Docker Volume Permissions")

    def run_named():
        # The first title records the refusal; the second one is sent while
        # the refusal is already remembered.
        _run_title_worker(_session(PROFILE_A), named_create)

    named_worker = threading.Thread(target=run_named)
    named_worker.start()
    try:
        assert refusal_recorded.wait(30), "the named profile worker never reached the request"
        # The named worker's home is what the default worker would wrongly read
        # from the process-wide mirror.
        assert PROFILE_A in str(os.environ.get("HERMES_HOME") or "")

        default_calls = []

        def default_create(**kwargs):
            default_calls.append("response_format" in kwargs)
            return _response("Default Profile Title")

        _run_title_worker(_session(None), default_create)
    finally:
        release_named.set()
        named_worker.join(30)

    # The default profile never refused the schema, so the schema must be sent.
    assert default_calls == [True]


@pytest.mark.skipif(
    getattr(streaming, "_TITLE_SCHEMA_REFUSALS", None) is None,
    reason="schema-refusal memo does not exist on the frozen master baseline",
)
def test_named_profile_worker_reuses_only_its_own_refusal():
    """Control: profile A's own worker may reuse profile A's decision.

    The same named-profile worker that recorded the refusal keeps skipping the
    schema, and a different named profile on the same endpoint+model still
    probes it.
    """
    own_calls = []

    def own_create(**kwargs):
        own_calls.append("response_format" in kwargs)
        if "response_format" in kwargs:
            raise _StatusError(400, _SCHEMA_REJECTED)
        return _response("Docker Volume Permissions")

    _run_title_worker(_session(PROFILE_A), own_create)
    # First attempt: schema, then the refused request resent without it.
    assert own_calls == [True, False]

    own_calls.clear()
    _run_title_worker(_session(PROFILE_A), own_create)
    # Same profile: the memo is reused, no schema is sent.
    assert own_calls == [False]

    other_calls = []

    def other_create(**kwargs):
        other_calls.append("response_format" in kwargs)
        return _response("Other Profile Title")

    _run_title_worker(_session("profile-b"), other_create)
    # Another profile on the same endpoint+model must probe the schema again.
    assert other_calls == [True]
