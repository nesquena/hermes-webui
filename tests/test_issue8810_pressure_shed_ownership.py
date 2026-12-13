"""#8810: a pressure shed must not close a memory provider a live agent still uses.

Native ``AIAgent.release_clients()`` (Agent 2026-10-19+) ends with
``MemoryManager.release_soft()``, which runs ``shutdown_all()`` on every provider
instance the manager serves.  The pressure valve releases an agent's clients on
the way to dropping its transcript, so with a provider that hands one instance
to every agent of a profile (mnemosyne-hermes 0.7.1) the shed closed the client
under a peer that was still cached: the peer's next save failed with
``memory provider client is closed``.

The release is therefore split along the #8613 instance-lifetime protocol
(``api.memory_profile_scope.release_shed_agent_clients``):

* LLM clients always go;
* the provider is torn down only when this agent is its LAST holder, claimed
  atomically with the proof and run in the provider's own profile home;
* a construction acquiring the instance, or queued memory work, keeps it alive —
  and a refusal that is only queued work retains the release until that work
  drains (no third construction may be needed).

These tests drive the REAL ``MemoryManager`` (``release_soft`` ->
``claim_teardown`` -> bounded flush -> ``shutdown_all``) and the REAL pressure
release entry point, with the shared-instance provider from the #8613 suite.  The
oracles are the provider's own state (``shutdowns``, ``client.is_closed``), the
surviving agent's NEXT save, and — for the shared case — that the native
``release_clients()`` never ran at all.
"""
# ruff: noqa: F811  (pytest fixtures imported from the #8517 P0 module)
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from tests.test_issue8517_profile_scoped_memory import (  # noqa: F401 (fixtures)
    hc,
    homes,
)
from tests.test_issue8613_provider_instance_holders import (  # noqa: F401
    SharedInstanceProvider,
    _build,
    _pause_saves,
    _queue_paused_save,
    _shared_agent,
    holder_registry,
    make_holder_agent_cls,
)

import api.agent_cache_governance as governance
import api.memory_profile_scope as scope

mm_mod = pytest.importorskip("agent.memory_manager")
if not callable(getattr(getattr(mm_mod, "MemoryManager", None), "release_soft", None)):
    pytest.skip("installed Agent predates MemoryManager.release_soft", allow_module_level=True)


def _phased_agent_cls(provider_for_build, *, home, **kwargs):
    """The #8613 stand-in Agent plus the LLM-client phases of the native
    ``release_clients()``, so a release that must stop before the memory part can
    be observed: ``llm_clients`` counts the phases, and ``release_clients`` is
    the native-call spy the shared case asserts never ran.
    """
    base = make_holder_agent_cls(provider_for_build, home=home, **kwargs)

    class PhasedAgent(base):
        def __init__(self, *args, **kw):
            super().__init__(*args, **kw)
            self.llm_clients = 0
            self.native_releases = 0

        # The phases the native method runs before its memory release.
        def _drop_shared_client(self, close_fn):
            self.llm_clients += 1

        def _retire_shared_openai_client(self, client, *, reason=""):
            return None

        def _close_request_clients(self, reason=""):
            self.llm_clients += 1

        def _close_codex_session(self):
            return None

        def release_clients(self):
            # Native contract under test: LLM clients AND the memory provider.
            self.native_releases += 1
            self.llm_clients += 1
            if self._memory_manager is not None:
                self._memory_manager.release_soft()

    return PhasedAgent


def _build_phased(home, provider_for_build, session_id):
    agent, cacheable = scope.construct_profile_scoped_agent(
        _phased_agent_cls(provider_for_build, home=home),
        {"model": "m"},
        profile_home=str(home),
        session_id=session_id,
    )
    assert cacheable is True
    return agent


def _wait_for(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def _released_exactly_once(provider, timeout: float = 10.0) -> None:
    assert _wait_for(lambda: provider.shutdowns >= 1, timeout), (
        "the provider was never released after the queued work drained: the retained "
        "release was dropped, and only another agent's boundary could release it"
    )
    time.sleep(0.2)  # a second (double) release would land here
    assert provider.shutdowns == 1, f"released {provider.shutdowns} times"
    assert provider.client.is_closed is True


# ── (a) a live peer keeps the provider ──────────────────────────────────────

def test_a_shed_agent_never_closes_the_provider_a_live_peer_still_holds(
    hc, homes, holder_registry
):
    """Two agents of one profile share the instance. Shedding the first must not
    run the native release at all: its memory half would shut the instance down
    under the peer, whose next save goes through that very client."""
    provider = SharedInstanceProvider()
    first = _build_phased(homes["alpha"], lambda: provider, "8810-peer-a")
    peer = _build_phased(homes["alpha"], lambda: provider, "8810-peer-b")

    governance.soft_release_transcript(first, session_id="8810-peer-a")

    assert first._session_messages == [], "the shed transcript was kept"
    assert first.native_releases == 0, (
        "the pressure shed called release_clients() while a live peer held the instance"
    )
    assert first.llm_clients >= 1, "the shed agent kept its LLM clients"
    assert provider.shutdowns == 0, "a shared provider was torn down under a live agent"
    assert provider.client.is_closed is False

    # ORACLE: the peer's next save lands through the shared client.
    peer.save("the peer still owns the provider")
    assert provider.writes == ["the peer still owns the provider"]


def test_the_last_holder_is_released_and_the_instance_is_claimable_again(
    hc, homes, holder_registry
):
    """The sole holder may go: the provider is torn down with the claim, and the
    next construction re-initialises the instance exactly as after a session-end
    teardown."""
    provider = SharedInstanceProvider()
    agent = _build_phased(homes["alpha"], lambda: provider, "8810-sole")
    assert scope.agent_is_last_provider_holder(agent)[0] is True

    governance.soft_release_transcript(agent, session_id="8810-sole")

    assert agent.llm_clients >= 1, "the last holder kept its LLM clients"
    assert agent.native_releases == 0, "the release re-ran the native method"
    assert provider.shutdowns == 1
    assert provider.client.is_closed is True

    rebuilt = _build_phased(homes["alpha"], lambda: provider, "8810-sole-again")
    rebuilt.save("after re-acquisition")
    assert provider.writes == ["after re-acquisition"]


# ── (b) a construction acquiring the instance blocks the teardown ───────────

def test_a_construction_acquiring_the_instance_keeps_it_alive_through_a_shed(
    hc, homes, holder_registry
):
    """The new constructor has finished its native initialisation but has not
    registered yet. The shed must wait for it (bounded) and then leave the
    instance up: a teardown here closes the client the new agent just acquired."""
    provider = SharedInstanceProvider()
    old = _build_phased(homes["alpha"], lambda: provider, "8810-acq-old")

    initialised = threading.Event()
    proceed = threading.Event()

    def pause_after_native_init():
        initialised.set()
        assert proceed.wait(30), "the paused construction was never resumed"

    built: list = []

    def build():
        built.append(
            _build(
                homes["alpha"],
                lambda: provider,
                "8810-acq-new",
                after_init=pause_after_native_init,
            )
        )

    builder = threading.Thread(target=build, name="8810-acquisition", daemon=True)
    builder.start()
    assert initialised.wait(30), "the constructor never initialised its native manager"

    shed = threading.Thread(
        target=lambda: governance.soft_release_transcript(old, session_id="8810-acq-old"),
        name="8810-shed",
        daemon=True,
    )
    shed.start()
    proceed.set()
    builder.join(30)
    shed.join(30)
    assert not builder.is_alive() and not shed.is_alive()

    survivor = built[0]
    assert old.native_releases == 0, (
        "the shed ran the native release while a construction was acquiring the instance"
    )
    assert provider.shutdowns == 0, "the provider was torn down under the agent being built"
    survivor.save("save after the construction won the instance")
    assert provider.writes == ["save after the construction won the instance"]


# ── (c) queued memory work retains the release until it drains ──────────────

def test_a_shed_agents_queued_save_delays_the_release_until_it_drains(
    hc, homes, holder_registry
):
    """The sole holder is shed while its own save is still writing through the
    provider. The release must be refused now (the save would lose its client)
    and must run on its own once that save has landed — no third construction."""
    provider = _pause_saves(SharedInstanceProvider())
    agent = _build_phased(homes["alpha"], lambda: provider, "8810-queued")
    _queue_paused_save(agent, provider, "the shed turn", hc)

    governance.soft_release_transcript(agent, session_id="8810-queued")

    assert provider.shutdowns == 0, "the provider was torn down under a queued save"
    assert provider.client.is_closed is False

    provider.save_resume.set()
    assert provider.save_landed.wait(30), "the queued save never completed"
    assert provider.writes == ["the shed turn"]
    _released_exactly_once(provider)


def test_an_aborted_release_that_keeps_the_handle_never_touches_the_provider(
    hc, homes, holder_registry
):
    """The aborted-release path keeps the handle because a pending extraction is
    still delivered through its provider; even as the last holder, that release
    must be clients-only."""
    provider = SharedInstanceProvider()
    agent = _build_phased(homes["alpha"], lambda: provider, "8810-abort")
    assert scope.agent_is_last_provider_holder(agent)[0] is True

    governance._release_agent_clients(
        agent, session_id="8810-abort", release_provider=False
    )

    assert agent.native_releases == 0, "a clients-only release ran the memory release"
    assert agent.llm_clients >= 1, "the LLM clients were not released"
    assert provider.shutdowns == 0
    assert provider.client.is_closed is False
    agent.save("the pending extraction can still be delivered")
    assert provider.writes == ["the pending extraction can still be delivered"]


# ── (d) native LLM work that is independent of provider teardown (#8810 P2) ──

def test_a_running_prepared_compaction_pass_is_cancelled_by_the_shed(
    hc, homes, holder_registry
):
    """Native ``release_clients()`` also drops prepared-compaction state, which
    cancels the running pass. A clients-only release that copied only the client
    phases left that pass running (and its prepared transcript attached) while
    the session was shed; the peer's provider must still survive."""
    pc = pytest.importorskip("agent.prepared_compaction")
    provider = SharedInstanceProvider()
    first = _build_phased(homes["alpha"], lambda: provider, "8810-compact-a")
    peer = _build_phased(homes["alpha"], lambda: provider, "8810-compact-b")

    state = pc.PreparedCompaction()
    window = pc._Window(
        session_id="8810-compact-a", compress_start=0, compress_end=2, identities=()
    )
    token = pc._PendingPass(window)
    state._pending = token
    first.context_compressor = SimpleNamespace(prepared_compaction=state)

    # The pass in flight: it can only publish until its cancellation event fires.
    woke = threading.Event()
    pass_thread = threading.Thread(
        target=lambda: (token.cancelled.wait(10), woke.set()),
        name="8810-prepared-pass",
        daemon=True,
    )
    pass_thread.start()

    governance.soft_release_transcript(first, session_id="8810-compact-a")

    assert token.cancelled.is_set(), "the pending prepared-compaction pass kept running"
    assert token.cancel_reason == "agent_released"
    assert state._pending is None, "the prepared pass stayed attached to the compressor"
    assert woke.wait(10), "the pass never observed its cancellation"
    assert provider.shutdowns == 0, "the peer's provider was torn down with the shed"

    peer.save("the peer still owns the provider")
    assert provider.writes == ["the peer still owns the provider"]


@pytest.fixture
def prepared_compaction_phase(monkeypatch):
    """Record every native ``release_for_agent`` call the adapter makes."""
    pc = pytest.importorskip("agent.prepared_compaction")
    calls: list = []
    monkeypatch.setattr(pc, "release_for_agent", lambda agent: calls.append(agent), raising=False)
    return calls


def test_every_clients_only_branch_cancels_prepared_compaction(
    hc, homes, holder_registry, prepared_compaction_phase
):
    """The phase is part of the release contract, not of the last-holder path:
    a shared provider, queued memory work, an aborted release and a refused
    teardown all go through the clients-only cleanup and must all carry it."""
    calls = prepared_compaction_phase

    # (1) shared provider: another agent still holds the instance.
    provider = SharedInstanceProvider()
    shared_first = _build_phased(homes["alpha"], lambda: provider, "8810-b-shared-a")
    _build_phased(homes["alpha"], lambda: provider, "8810-b-shared-b")
    governance.soft_release_transcript(shared_first, session_id="8810-b-shared-a")
    assert calls == [shared_first], "the shared-holder branch skipped release_for_agent"
    assert provider.shutdowns == 0

    # (2) queued memory work: the teardown is refused and the release retained.
    paused = _pause_saves(SharedInstanceProvider())
    queued = _build_phased(homes["alpha"], lambda: paused, "8810-b-queued")
    _queue_paused_save(queued, paused, "the shed turn", hc)
    governance.soft_release_transcript(queued, session_id="8810-b-queued")
    assert calls[-1] is queued, "the queued-work branch skipped release_for_agent"
    assert paused.shutdowns == 0
    paused.save_resume.set()
    assert paused.save_landed.wait(30)

    # (3) aborted release: the handle is kept for a pending extraction.
    aborted = _build_phased(homes["alpha"], lambda: SharedInstanceProvider(), "8810-b-aborted")
    governance._release_agent_clients(
        aborted, session_id="8810-b-aborted", release_provider=False
    )
    assert calls[-1] is aborted, "the aborted branch skipped release_for_agent"

    # (4) refused teardown: the provider's profile home cannot be resolved.
    unscoped_provider = SharedInstanceProvider()
    unscoped = _build_phased(homes["alpha"], lambda: unscoped_provider, "8810-b-unscoped")
    unscoped._memory_manager._bound_scope = {}
    unscoped._memory_manager._home_key = None
    governance.soft_release_transcript(unscoped, session_id="8810-b-unscoped")
    assert calls[-1] is unscoped, "the refused-teardown branch skipped release_for_agent"
    assert unscoped_provider.shutdowns == 0, "a refused teardown still closed the provider"


class _PreparedCompressor:
    """The slice of ``ContextCompressor`` the native prepare-ahead path reads.

    ``maybe_prepare`` gates on the prompt band, plans the window, then copies this
    object (``_worker_copy``) into the pass, so the three events are shared with the
    worker on purpose: the test can park the real summarizer and release it later.
    """

    def __init__(self, session_id: str) -> None:
        self._session_id = session_id
        self._micro_compact_enabled = False
        self.awaiting_real_usage_after_compression = False
        self._fallback_compression_streak = 0
        self.last_prompt_tokens = 9500  # inside the 12% band of threshold_tokens
        self.threshold_tokens = 10000
        self._summary_failure_cooldown_until = 0.0
        self._previous_summary = ""
        self._last_summary_error = None
        self._active_compression_telemetry: dict = {}
        self.prepared_compaction = None  # the test plugs the native state in
        self.summary_started = threading.Event()
        self.summary_may_finish = threading.Event()
        self.summary_finished = threading.Event()

    def _plan_compaction_window(self, messages):
        return list(messages), [], 0, len(messages)

    def _drop_blank_echoes(self, messages):
        return list(messages)

    def _derive_auto_focus_topic(self, messages):
        return None

    def _scan_window_handoffs(self, working, start, end, rows):
        return SimpleNamespace(
            tail_start=end, turns_to_summarize=[{"role": "user", "content": "summarize me"}]
        )

    def _begin_compression_telemetry(self, *, current_tokens=None):
        self._active_compression_telemetry = {}

    def _generate_summary(self, turns, focus_topic=None):
        self.summary_started.set()
        self.summary_may_finish.wait(30)
        self.summary_finished.set()
        return "a prepared summary the shed must not publish"


def test_a_turn_end_pass_started_by_the_native_hook_is_cancelled_by_the_shed(
    hc, homes, holder_registry
):
    """The clients-only release must cancel a pass that the REAL turn-end hook started.

    Driving ``maybe_prepare(..., "turn-end")`` exercises what a hand-built
    ``_PendingPass`` cannot: the native gates, the worker thread and its contextvars,
    the slot budget, and the pass's own publication check after the summarizer
    returns. A cancelled pass must wind down without publishing, and the peer that
    still holds the provider must keep saving.
    """
    pc = pytest.importorskip("agent.prepared_compaction")
    provider = SharedInstanceProvider()
    agent = _build_phased(homes["alpha"], lambda: provider, "8810-turn-end-a")
    peer = _build_phased(homes["alpha"], lambda: provider, "8810-turn-end-b")

    state = pc.PreparedCompaction()
    compressor = _PreparedCompressor("8810-turn-end-a")
    compressor.prepared_compaction = state
    agent.context_compressor = compressor
    agent.compression_enabled = True
    agent._persist_disabled = False
    agent._oneshot_session = False  # a live chat turn, not a `chat -q` one-shot

    messages = [
        {"role": "user", "content": "turn one " + "x" * 80},
        {"role": "assistant", "content": "turn two " + "y" * 80},
    ]
    thread = pc.maybe_prepare(agent, messages, origin="turn-end")
    assert thread is not None, "the native turn-end hook refused to start a prepared pass"
    token = state._pending
    assert token is not None, "the started pass is not attached to the compressor"
    assert compressor.summary_started.wait(10), "the pass never reached the summarizer"

    governance.soft_release_transcript(agent, session_id="8810-turn-end-a")

    assert token.cancelled.is_set(), "the shed left the native pass running"
    assert token.cancel_reason == "agent_released", "the shed used another cancel reason"
    assert state._pending is None, "the cancelled pass stayed attached to the compressor"

    parked = time.monotonic()
    compressor.summary_may_finish.set()  # the summarizer returns after the shed
    thread.join(10)
    assert not thread.is_alive(), "the pass did not wind down after the shed"
    assert time.monotonic() - parked < 10, "the pass outlived its bound"
    assert compressor.summary_finished.is_set(), "the pass never finished its call"
    assert token.done.is_set(), "the pass never signalled completion"
    assert state._entry is None, "the cancelled pass published its summary after the shed"
    assert provider.shutdowns == 0, "the peer's provider was torn down with the shed"

    peer.save("the peer still owns the provider")
    assert provider.writes == ["the peer still owns the provider"]

