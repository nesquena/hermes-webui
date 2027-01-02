"""#7862 round 22: ownership must extend THROUGH the worker's actual acceptance.

The maintainer's 12-07 status reply credited the prelaunch check but kept one
requirement open:

    "The new prelaunch check is credited; ownership must still extend through
    actual worker acceptance in ordinary and regeneration starts, including a
    successor completing after the last check and before the old worker
    accepts."

A prelaunch check is a READ. Between a passing check and the worker actually
accepting the turn there is a window in which a successor can complete its
takeover (a cold peer adopts the handoff, or a peer discharges it) — and the
old invocation still executed, which is two goal workers for one intent.

``accept_goal_continuation_admission()`` makes the acceptance the ownership
EVENT: it performs the same validation inside the registry transaction and,
when it passes, writes ``_handoff_accepted_at`` (and renews the liveness clock)
in that same durable snapshot. A restore that finds the stamp inside the window
must NOT convert the handoff into a claimable record, so a successor cannot
complete a takeover after the last route check.

Every schedule below runs REAL independent processes (separate interpreters,
separate registry memory, a shared durable file and the real ``fcntl.flock``),
reusing the round-16/17 worker design. The clock is shiftable, so the acceptance
window is measured without sleeping through a 15-minute lease.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

PROMPT = "keep refining the release checklist"

from api.goal_continuation_store import _ROLLBACK_RECEIPT_TTL_SECONDS as _TTL  # noqa: E402

from tests.test_issue7862_round17_findings import (  # noqa: E402
    _DISPATCH_TAIL,
    _WORKER_SOURCE_R17,
    _Worker as _Round17Worker,
)

# ── the round-22 worker extensions ────────────────────────────────────────
#
# * ``accept`` — the real atomic acceptance (verify + durable stamp).
# * ``reage_handoff`` — rewrites the durable handoff's LIVENESS clock to an
#   older stamp while keeping its acceptance stamp. That is the schedule the
#   maintainer describes: the bind lease has expired (so a peer's clock says
#   the owner is gone), but the acceptance is recent (so the owner is not).
#   Without a separate acceptance stamp the peer would adopt here.
# * ``worker_started_journal`` — the worker-written execution evidence the
#   restore reconciliation reads (``worker_started``).
# * ``route_launch_post_accept`` — the REAL ordinary chat-start route, parked
#   twice: before the acceptance commits (so the test can shift the clock) and
#   AFTER it commits but BEFORE ``thr.start()`` — the exact window the
#   maintainer names.
# * ``route_launch_regen_post_accept`` — the REAL regeneration route with the
#   same two stops, the second being after the acceptance and before the gated
#   worker is released.

_EXTRA_COMMANDS = r'''            elif cmd == "accept":
                _reply(
                    ok=bool(
                        store.accept_goal_continuation_admission(
                            args["sid"],
                            args["attempt"],
                            args.get("stream", ""),
                        )
                    )
                )
            elif cmd == "reage_handoff":
                # The bind lease is old; the acceptance is recent. Models the
                # "successor completing after the last check" clock schedule.
                from api.config import PENDING_GOAL_CONTINUATION_RECORDS

                key = (args["sid"], args["attempt"])
                with store._LOCK:
                    if key not in store._CONTINUATION_HANDOFF_TOKENS:
                        _reply(ok=False)
                    else:
                        store._CONTINUATION_HANDOFF_TOKENS[key][
                            "_handoff_minted_at"
                        ] = float(args["minted_at"])
                        _reply(
                            ok=bool(
                                store._write_registry_unlocked(
                                    PENDING_GOAL_CONTINUATION_RECORDS,
                                    context="test-reage",
                                )
                            )
                        )
            elif cmd == "worker_started_journal":
                from api.turn_journal import append_turn_journal_event

                append_turn_journal_event(
                    args["sid"],
                    {"event": "worker_started", "stream_id": args["stream"]},
                    session_dir=Path(os.environ["GC_WORKER_STATE_DIR"]) / "sessions",
                )
                _reply(ok=True)
            elif cmd == "route_launch_post_accept":
                import threading

                import api.models as models
                import api.routes as routes

                workspace = Path(args["workspace"])
                workspace.mkdir(parents=True, exist_ok=True)
                models.SESSION_DIR = Path(os.environ["GC_WORKER_STATE_DIR"]) / "sessions"
                routes.SESSION_DIR = models.SESSION_DIR
                index = models.SESSION_DIR / "_index.json"
                models.SESSION_INDEX_FILE = index
                routes.SESSION_INDEX_FILE = index
                session = models.Session(
                    session_id=args["sid"],
                    title="Goal continuation",
                    workspace=str(workspace),
                    model="test-model",
                    model_provider="test-provider",
                    messages=[{"role": "user", "content": "earlier", "timestamp": 1}],
                )
                session.save()

                captured = []
                # #7862 round 23: the route no longer performs a durable
                # discharge after the launch (the WORKER does, inside its own
                # custody proof), so the route can return before this thread is
                # scheduled. Wait for the recorder instead of relying on that
                # side work to yield the GIL.
                worker_called = threading.Event()
                routes._agent_runtime_barrier_response = lambda **kw: None
                routes.webui_gateway_chat_enabled = lambda _cfg: False

                def _recorder(session_id, msg, model, workspace, stream_id, attachments, **kwargs):
                    captured.append(kwargs)
                    worker_called.set()

                routes._run_agent_streaming = _recorder

                stream_ids = []
                real_prepare = routes._prepare_chat_start_session_for_stream

                def _capturing_prepare(*a, **kw):
                    stream_ids.append(kw.get("stream_id"))
                    return real_prepare(*a, **kw)

                routes._prepare_chat_start_session_for_stream = _capturing_prepare

                gate1 = Path(args["gate"])
                parked1 = Path(args["parked"])
                gate2 = Path(args["gate2"])
                parked2 = Path(args["parked2"])
                real_accept = routes.accept_goal_continuation_admission

                def _wait(which):
                    deadline = time.time() + float(args.get("gate_timeout", 60))
                    while which.exists() and time.time() < deadline:
                        time.sleep(0.02)

                def _gated_accept(*a, **kw):
                    # Stop 1: BEFORE the acceptance commits, so the test can
                    # shift this process's clock.
                    parked1.write_text("pre\n", encoding="utf-8")
                    _wait(gate1)
                    result = real_accept(*a, **kw)
                    if result:
                        # Stop 2: the acceptance IS durable and the worker has
                        # NOT been started yet.
                        parked2.write_text("post\n", encoding="utf-8")
                        _wait(gate2)
                    return result

                routes.accept_goal_continuation_admission = _gated_accept

                outcome = {}

                def _launch():
                    try:
                        response = routes._start_chat_stream_for_session(
                            session,
                            msg=args["prompt"],
                            workspace=str(workspace),
                            model="test-model",
                            model_provider="test-provider",
                            goal_continuation_id=args["continuation_id"],
                        )
                        outcome["status"] = int(response.get("_status", 200) or 200)
                        outcome["stream_id"] = response.get("stream_id")
                    except Exception as exc:
                        outcome["exception"] = type(exc).__name__
                    finally:
                        routes.accept_goal_continuation_admission = real_accept
                        routes._prepare_chat_start_session_for_stream = real_prepare
                        worker_called.wait(2.0)
                        outcome["workers"] = list(captured)
                        outcome["stream_id"] = (
                            outcome.get("stream_id")
                            or (stream_ids[0] if stream_ids else None)
                        )
                        _STATE["route_outcome"] = outcome

                _STATE["route_thread"] = threading.Thread(target=_launch, daemon=True)
                _STATE["route_thread"].start()
                _reply(started=True)
            elif cmd == "route_launch_regen_post_accept":
                import threading

                import api.models as models
                import api.routes as routes
                from api.session_ops import plan_regeneration

                workspace = Path(args["workspace"])
                workspace.mkdir(parents=True, exist_ok=True)
                models.SESSION_DIR = Path(os.environ["GC_WORKER_STATE_DIR"]) / "sessions"
                routes.SESSION_DIR = models.SESSION_DIR
                index = models.SESSION_DIR / "_index.json"
                models.SESSION_INDEX_FILE = index
                routes.SESSION_INDEX_FILE = index
                session = models.Session(
                    session_id=args["sid"],
                    title="Goal continuation",
                    workspace=str(workspace),
                    model="test-model",
                    model_provider="test-provider",
                    messages=[
                        {"role": "user", "content": args["prompt"], "timestamp": 1},
                        {"role": "assistant", "content": "prior answer", "timestamp": 2},
                    ],
                )
                session.save()
                plan = plan_regeneration(session, lock_held=True)

                captured = []
                # #7862 round 23: the route no longer performs a durable
                # discharge after the launch (the WORKER does, inside its own
                # custody proof), so the route can return before this thread is
                # scheduled. Wait for the recorder instead of relying on that
                # side work to yield the GIL.
                worker_called = threading.Event()
                routes._agent_runtime_barrier_response = lambda **kw: None
                routes.webui_gateway_chat_enabled = lambda _cfg: False

                def _recorder(session_id, msg, model, workspace, stream_id, attachments, **kwargs):
                    captured.append(kwargs)
                    worker_called.set()

                routes._run_agent_streaming = _recorder

                stream_ids = []
                real_prepare = routes._prepare_chat_start_session_for_stream

                def _capturing_prepare(*a, **kw):
                    stream_ids.append(kw.get("stream_id"))
                    return real_prepare(*a, **kw)

                routes._prepare_chat_start_session_for_stream = _capturing_prepare

                gate1 = Path(args["gate"])
                parked1 = Path(args["parked"])
                gate2 = Path(args["gate2"])
                parked2 = Path(args["parked2"])
                real_accept = routes.accept_goal_continuation_admission

                def _wait(which):
                    deadline = time.time() + float(args.get("gate_timeout", 60))
                    while which.exists() and time.time() < deadline:
                        time.sleep(0.02)

                def _gated_accept(*a, **kw):
                    parked1.write_text("pre\n", encoding="utf-8")
                    _wait(gate1)
                    result = real_accept(*a, **kw)
                    if result:
                        parked2.write_text("post\n", encoding="utf-8")
                        _wait(gate2)
                    return result

                routes.accept_goal_continuation_admission = _gated_accept

                outcome = {}

                def _launch():
                    try:
                        response = routes._start_chat_stream_for_session(
                            session,
                            msg=args["prompt"],
                            workspace=str(workspace),
                            model="test-model",
                            model_provider="test-provider",
                            goal_continuation_id=args["continuation_id"],
                            regeneration=plan.turn,
                        )
                        outcome["status"] = int(response.get("_status", 200) or 200)
                        outcome["stream_id"] = response.get("stream_id")
                    except Exception as exc:
                        outcome["exception"] = type(exc).__name__
                    finally:
                        routes.accept_goal_continuation_admission = real_accept
                        routes._prepare_chat_start_session_for_stream = real_prepare
                        worker_called.wait(2.0)
                        outcome["workers"] = list(captured)
                        outcome["stream_id"] = (
                            outcome.get("stream_id")
                            or (stream_ids[0] if stream_ids else None)
                        )
                        _STATE["route_outcome"] = outcome

                _STATE["route_thread"] = threading.Thread(target=_launch, daemon=True)
                _STATE["route_thread"].start()
                _reply(started=True)
'''

_WORKER_SOURCE_R22 = _WORKER_SOURCE_R17.replace(
    _DISPATCH_TAIL, _EXTRA_COMMANDS + _DISPATCH_TAIL
)
assert _WORKER_SOURCE_R22 != _WORKER_SOURCE_R17, (
    "the round-17 worker dispatch tail was not found: the round-22 commands "
    "would silently never run"
)


class _Worker(_Round17Worker):
    """One live WebUI process with the round-22 command extensions."""

    def _worker_source(self) -> str:
        return _WORKER_SOURCE_R22


@pytest.fixture
def workers(request):
    """Track every live worker so a failing assertion still reaps them."""
    tmp_path = request.getfixturevalue("tmp_path")
    opened: list[_Worker] = []

    def _open(name, clock_offset=0.0):
        worker = _Worker(tmp_path, name, clock_offset=clock_offset)
        opened.append(worker)
        return worker

    yield _open
    for worker in opened:
        worker.close()


def _wait_for_file(owner: _Worker, path: Path, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        assert owner.call("route_result")["done"] is False, (
            f"the route finished before it reached {path.name}: the schedule "
            "cannot exercise the acceptance window"
        )
        if path.exists():
            return
        time.sleep(0.05)
    raise AssertionError(f"the route never reached {path.name}")


def _route_result(owner: _Worker, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        reply = owner.call("route_result")
        if reply.get("done"):
            return reply["result"]
        time.sleep(0.05)
    raise AssertionError("the paused route never finished")


# ── store level: the durable acceptance stamp is the fence ────────────────


class TestAcceptanceStampFencesTheHandoff:
    """The acceptance must be an ownership EVENT, not just another read."""

    def _consumed_admission(self, workers, sid: str):
        owner = workers("owner")
        admitted = owner.call("arm_consume", sid=sid, prompt=PROMPT, attempt="att-A")
        assert admitted["outcome"] == "committed", (
            "the real admission did not commit: the schedule cannot start"
        )
        assert owner.call("bind", sid=sid, attempt="att-A", stream="stream-A")["ok"] is True
        return owner

    def test_a_restore_inside_the_window_refuses_to_adopt(self, workers):
        """The bind lease expired, but the owner ACCEPTED recently.

        Without a separate durable acceptance stamp this is exactly the
        maintainer's schedule: the peer's clock says the owner is gone (the
        mint clock is old), the last check already passed, and the peer adopts
        the handoff — then the old worker runs too.
        """
        sid = "sess-r22-accept-window"
        owner = self._consumed_admission(workers, sid)
        peer = None
        try:
            # The owner's worker ACCEPTS the admission (the ownership event).
            assert owner.call("accept", sid=sid, attempt="att-A", stream="stream-A")[
                "ok"
            ] is True
            dump = owner.call("dump")
            stamp = float(
                (dump["handoffs"].get(f"{sid}\x00att-A") or {}).get(
                    "_handoff_accepted_at"
                )
                or 0.0
            )
            assert stamp > 0, (
                "the acceptance left no durable stamp: a successor cannot tell "
                "an accepted admission from an abandoned one"
            )
            # The bind lease is now old (as if the check happened long ago),
            # while the acceptance stamp stays recent.
            assert (
                owner.call(
                    "reage_handoff",
                    sid=sid,
                    attempt="att-A",
                    minted_at=stamp - _TTL - 60,
                )["ok"]
                is True
            )

            # A peer's clock is far enough ahead that the OLD lease is expired
            # but still inside the acceptance window measured against the
            # acceptance stamp.
            peer = workers("peer", clock_offset=_TTL - 30)
            assert peer.call("restore")["restored"] == 0, (
                "a successor completed a takeover after the last check and "
                "before the old worker accepted: the acceptance stamp must "
                "fence the adoption for the rest of the ownership window "
                "(maintainer 12-07)"
            )
            dump = peer.call("dump")
            assert f"{sid}\x00att-A" in dump["handoffs"], (
                "the accepted handoff was consumed by the peer's restore: the "
                "owner's worker would then run beside the successor"
            )
        finally:
            for worker in (peer, owner):
                if worker is not None:
                    worker.close()

    def test_an_accepted_worker_that_executed_is_dropped_not_restored(self, workers):
        """Acceptance plus worker-written execution evidence spends the intent.

        The acceptance window must not preserve a handoff whose worker really
        ran: that would resurrect a continuation the turn already executed.
        """
        sid = "sess-r22-accept-executed"
        owner = self._consumed_admission(workers, sid)
        peer = None
        try:
            assert owner.call("accept", sid=sid, attempt="att-A", stream="stream-A")[
                "ok"
            ] is True
            dump = owner.call("dump")
            stamp = float(
                (dump["handoffs"].get(f"{sid}\x00att-A") or {}).get(
                    "_handoff_accepted_at"
                )
                or 0.0
            )
            # The acceptance window is still open on the clock, but the worker
            # wrote its execution row: execution dominates the window.
            assert (
                owner.call(
                    "reage_handoff",
                    sid=sid,
                    attempt="att-A",
                    minted_at=stamp - _TTL - 60,
                )["ok"]
                is True
            )
            assert (
                owner.call(
                    "worker_started_journal", sid=sid, stream="stream-A"
                )["ok"]
                is True
            )
            peer = workers("peer", clock_offset=_TTL - 30)
            assert peer.call("restore")["restored"] == 0
            dump = peer.call("dump")
            assert f"{sid}\x00att-A" not in dump["handoffs"], (
                "the handoff of an ACCEPTED and EXECUTED worker survived a "
                "restore: a later boot would resurrect a continuation the "
                "turn already ran"
            )
        finally:
            for worker in (peer, owner):
                if worker is not None:
                    worker.close()

    def test_an_acceptance_past_the_window_without_execution_is_recovered(self, workers):
        """Control: the stamp must not block recovery forever.

        An owner that accepted and died before executing leaves no execution
        evidence; once the acceptance is older than the reclaim window the
        intent must be claimable again, exactly like an abandoned admission.
        """
        sid = "sess-r22-accept-abandoned"
        owner = self._consumed_admission(workers, sid)
        peer = None
        try:
            assert owner.call("accept", sid=sid, attempt="att-A", stream="stream-A")[
                "ok"
            ] is True
            # The peer's clock is beyond the acceptance window AND beyond the
            # old lease: the owner is conclusively gone.
            peer = workers("peer", clock_offset=2 * _TTL + 120)
            assert peer.call("restore")["restored"] == 1, (
                "an accepted-but-never-executed admission was never recovered: "
                "the acceptance stamp blocked recovery forever"
            )
            dump = peer.call("dump")
            assert sid in dump["records"]
            assert not any(
                k.startswith(f"{sid}\x00") for k in dump["handoffs"]
            ), "the recovered admission left its spent handoff beside the record"
        finally:
            for worker in (peer, owner):
                if worker is not None:
                    worker.close()


# ── the REAL routes: accept before launch, on both start paths ────────────


class TestOrdinaryStartAcceptanceFence:
    def test_a_restore_inside_the_accept_window_never_runs_the_worker(self, workers):
        """Ordinary start: accept commits, then a successor's restore runs.

        The successor must not complete; the owner's single worker still runs
        (it owns the acceptance), and the route answers 200.
        """
        sid = "sess-r22-ordinary-window"
        owner = workers("owner")
        peer = None
        try:
            state_root = owner.state_dir
            gate1 = state_root / "r22-ordinary-gate1"
            parked1 = state_root / "r22-ordinary-parked1"
            gate2 = state_root / "r22-ordinary-gate2"
            parked2 = state_root / "r22-ordinary-parked2"
            gate1.write_text("hold\n", encoding="utf-8")
            gate2.write_text("hold\n", encoding="utf-8")
            cont_id = "a" * 32
            assert (
                owner.call("arm", sid=sid, prompt=PROMPT, continuation_id=cont_id)["ok"]
                is True
            )
            started = owner.call(
                "route_launch_post_accept",
                sid=sid,
                prompt=PROMPT,
                continuation_id=cont_id,
                workspace=str(state_root / "ws-ordinary"),
                gate=str(gate1),
                parked=str(parked1),
                gate2=str(gate2),
                parked2=str(parked2),
                gate_timeout=90,
            )
            assert started["started"] is True
            _wait_for_file(owner, parked1)

            # The owner's clock advances before the acceptance commits, so the
            # acceptance lands at a recent stamp while the bind lease is old.
            owner.call("set_clock", offset=_TTL)
            gate1.unlink(missing_ok=True)
            _wait_for_file(owner, parked2)

            # The successor completes its restore inside the window. With the
            # durable acceptance stamp it must not adopt.
            peer = workers("peer", clock_offset=2 * _TTL - 120)
            assert peer.call("restore")["restored"] == 0, (
                "a successor completed the takeover after the acceptance and "
                "before the worker started (maintainer 12-07)"
            )

            gate2.unlink(missing_ok=True)
            result = _route_result(owner)
            assert result.get("exception") is None, f"the route refused its own admission: {result}"
            assert int(result.get("status") or 0) == 200, result
            assert len(result.get("workers") or []) == 1, (
                "the accepted ordinary start lost its worker or ran it twice: "
                f"{result}"
            )
            assert (result["workers"][0] or {}).get("goal_related") is True
        finally:
            for worker in (peer, owner):
                if worker is not None:
                    worker.close()


class TestRegenerationStartAcceptanceFence:
    def test_a_restore_inside_the_accept_window_never_releases_the_worker(self, workers):
        """Regeneration start: accept commits, then a successor's restore runs."""
        sid = "sess-r22-regen-window"
        owner = workers("owner")
        peer = None
        try:
            state_root = owner.state_dir
            gate1 = state_root / "r22-regen-gate1"
            parked1 = state_root / "r22-regen-parked1"
            gate2 = state_root / "r22-regen-gate2"
            parked2 = state_root / "r22-regen-parked2"
            gate1.write_text("hold\n", encoding="utf-8")
            gate2.write_text("hold\n", encoding="utf-8")
            cont_id = "b" * 32
            assert (
                owner.call("arm", sid=sid, prompt=PROMPT, continuation_id=cont_id)["ok"]
                is True
            )
            started = owner.call(
                "route_launch_regen_post_accept",
                sid=sid,
                prompt=PROMPT,
                continuation_id=cont_id,
                workspace=str(state_root / "ws-regen"),
                gate=str(gate1),
                parked=str(parked1),
                gate2=str(gate2),
                parked2=str(parked2),
                gate_timeout=90,
            )
            assert started["started"] is True
            _wait_for_file(owner, parked1)
            owner.call("set_clock", offset=_TTL)
            gate1.unlink(missing_ok=True)
            _wait_for_file(owner, parked2)

            peer = workers("peer", clock_offset=2 * _TTL - 120)
            assert peer.call("restore")["restored"] == 0, (
                "a successor completed the takeover after the regeneration "
                "acceptance and before the gated worker was released "
                "(maintainer 12-07)"
            )

            gate2.unlink(missing_ok=True)
            result = _route_result(owner)
            assert result.get("exception") is None, f"the route refused its own admission: {result}"
            assert int(result.get("status") or 0) == 200, result
            assert len(result.get("workers") or []) == 1, (
                "the accepted regeneration lost its worker or ran it twice: "
                f"{result}"
            )
            assert (result["workers"][0] or {}).get("goal_related") is True
        finally:
            for worker in (peer, owner):
                if worker is not None:
                    worker.close()
