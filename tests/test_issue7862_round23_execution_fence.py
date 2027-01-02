"""#7862 round 23 — the execution needs a fence, not only a deadline.

Greptile (2026-12-10, P1 "Accepted worker can be duplicated") on round 22:

    If the ordinary route pauses after recording acceptance but before
    ``thr.start()``, or regeneration pauses before releasing its worker, for
    more than 15 minutes, recovery treats the acceptance as expired and makes
    the continuation claimable again. The original route then starts its
    worker without another ownership check. A peer can therefore start a
    second goal turn for the same continuation.

The mechanism is real and reproduced here end to end: an acceptance is a
TIME, and a time cannot tell a dead owner from a FROZEN one (a suspended
process, a closed laptop lid, a peer whose clock runs ahead). Round 22 made
the acceptance durable so a peer refuses to adopt inside the window; once the
window expires the peer adopts and spends the continuation, and the owner's
worker used to launch with no check left to fail.

``confirm_goal_continuation_worker_launch()`` closes it: the worker proves
custody against the durable registry AS IT STARTS EXECUTING and discharges the
handoff in the same snapshot, so a takeover that completed while the owner was
frozen is visible and the launch is refused. The routes no longer discharge.

Every schedule runs REAL independent processes (separate interpreters, shared
durable registry, real ``fcntl.flock``), reusing the round-22 worker.
"""

from __future__ import annotations

import time

import pytest

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

PROMPT = "keep refining the release checklist"

from api.goal_continuation_store import (  # noqa: E402
    _ROLLBACK_RECEIPT_TTL_SECONDS as _TTL,
)

from tests.test_issue7862_round22_worker_acceptance import (  # noqa: E402
    _DISPATCH_TAIL,
    _WORKER_SOURCE_R22,
    _route_result,
    _wait_for_file,
    workers,  # noqa: F401  (pytest fixture)
)
from tests.test_issue7862_round22_worker_acceptance import _Worker as _R22Worker  # noqa: E402

# ── round-23 worker extensions ────────────────────────────────────────────
#
# * ``confirm`` — the real worker-side launch proof (verify + atomic
#   discharge).
# * ``route_launch_fenced`` — the REAL ordinary start route driven with a
#   worker that runs that proof before "executing", exactly like
#   ``_run_agent_streaming`` does. The recorder is the assertion surface: a
#   refused launch is never appended.

_EXTRA_COMMANDS = r'''            elif cmd == "confirm":
                _reply(
                    ok=bool(
                        store.confirm_goal_continuation_worker_launch(
                            args["sid"],
                            args["attempt"],
                            args.get("stream", ""),
                            consumed=bool(args.get("consumed", False)),
                        )
                    )
                )
            elif cmd == "sweep_receipts":
                # Force the age-based sweep with ttl=0: the receipt of an
                # attempt whose handoff is already discharged becomes
                # collectable, which is the state the finding names.
                with store._LOCK:
                    swept = store._sweep_expired_receipts_unlocked(ttl_seconds=-1)
                _reply(swept=int(swept))
            elif cmd == "refuse_taken_over":
                # Drive the REAL refusal path (journal + session settle).
                import api.streaming as streaming

                streaming._refuse_taken_over_goal_worker(
                    args["stream"], args["sid"], args.get("attempt", "")
                )
                _reply(ok=True)
            elif cmd == "session_errors":
                import api.models as models

                loaded = models.Session.load(args["sid"])
                _reply(
                    errors=[
                        m
                        for m in ((loaded.messages if loaded else None) or [])
                        if isinstance(m, dict) and m.get("_error")
                    ],
                    pending=(
                        None
                        if loaded is None
                        else {
                            "active_stream_id": getattr(loaded, "active_stream_id", None),
                            "pending_user_message": getattr(
                                loaded, "pending_user_message", None
                            ),
                            "pending_started_at": getattr(
                                loaded, "pending_started_at", None
                            ),
                        }
                    ),
                )
            elif cmd == "sidebar_row":
                import api.models as models

                session_dir = Path(os.environ["GC_WORKER_STATE_DIR"]) / "sessions"
                models.SESSION_DIR = session_dir
                models.SESSION_INDEX_FILE = session_dir / "_index.json"
                models.SESSIONS.clear()
                rows = models.all_sessions(
                    include_lineage_metadata=False, sidebar_metadata_only=True
                )
                _reply(
                    row=next(
                        (row for row in rows if row.get("session_id") == args["sid"]),
                        None,
                    )
                )
            elif cmd == "make_stream":
                from api.config import STREAMS, STREAMS_LOCK, create_stream_channel

                channel = create_stream_channel()
                with STREAMS_LOCK:
                    STREAMS[args["stream"]] = channel
                _reply(ok=True)
            elif cmd == "run_events":
                from api.run_journal import read_run_events

                result = read_run_events(
                    args["sid"],
                    args["stream"],
                    session_dir=Path(os.environ["GC_WORKER_STATE_DIR"]) / "sessions",
                )
                events = (result or {}).get("events") or []
                _reply(
                    events=[
                        {"event": e.get("event"), "event_id": e.get("event_id")}
                        for e in events
                        if isinstance(e, dict)
                    ]
                )
            elif cmd == "fake_pending_session":
                import api.models as models

                session_dir = Path(os.environ["GC_WORKER_STATE_DIR"]) / "sessions"
                session_dir.mkdir(parents=True, exist_ok=True)
                models.SESSION_DIR = session_dir
                index = session_dir / "_index.json"
                models.SESSION_INDEX_FILE = index
                session = models.Session(
                    session_id=args["sid"],
                    title="Goal continuation",
                    workspace=str(session_dir / "ws"),
                    model="test-model",
                    model_provider="test-provider",
                    messages=[{"role": "user", "content": "earlier", "timestamp": 1}],
                )
                session.active_stream_id = args["stream"]
                session.pending_user_message = "run the next step"
                session.pending_started_at = 1
                session.save()
                _reply(ok=True)
            elif cmd == "subscribe_stream":
                # Subscribe BEFORE the refusal: the refusal releases the stream
                # registry, so the channel must be captured while it exists.
                from api.config import peek_stream

                channel = peek_stream(args["stream"])
                if channel is None:
                    _reply(ok=False)
                else:
                    subscribed, _snap = channel.subscribe_with_snapshot()
                    _STATE["subscribed:%s" % args["stream"]] = subscribed
                    _reply(ok=True)
            elif cmd == "drain_subscribed":
                subscribed = _STATE.get("subscribed:%s" % args["stream"])
                frames = []
                while subscribed is not None:
                    try:
                        item = subscribed.get_nowait()
                    except Exception:
                        break
                    frames.append(
                        [str(item[0]), item[1] if len(item) > 1 else None]
                    )
                _reply(frames=frames)
            elif cmd == "drain_stream":
                from api.config import peek_stream

                channel = peek_stream(args["stream"])
                frames = []
                if channel is not None:
                    if hasattr(channel, "subscribe_with_snapshot"):
                        src, _snap = channel.subscribe_with_snapshot()
                    else:
                        src = channel
                    while True:
                        try:
                            item = src.get_nowait()
                        except Exception:
                            break
                        frames.append(
                            [str(item[0]), item[1] if len(item) > 1 else None]
                        )
                _reply(frames=frames)
            elif cmd == "route_launch_fenced":
                import threading

                import api.models as models
                import api.routes as routes
                from api.goal_continuation_store import (
                    confirm_goal_continuation_worker_launch,
                )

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
                refused = []
                worker_called = threading.Event()
                routes._agent_runtime_barrier_response = lambda **kw: None
                routes.webui_gateway_chat_enabled = lambda _cfg: False

                def _recorder(session_id, msg, model, workspace, stream_id, attachments, **kwargs):
                    # Exactly what _run_agent_streaming does first: prove
                    # custody, or refuse to execute.
                    attempt = kwargs.pop("goal_continuation_attempt", "")
                    if attempt and not confirm_goal_continuation_worker_launch(
                        session_id, attempt, stream_id
                    ):
                        refused.append(attempt)
                        worker_called.set()
                        return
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
                        outcome["refused"] = list(refused)
                        outcome["stream_id"] = (
                            outcome.get("stream_id")
                            or (stream_ids[0] if stream_ids else None)
                        )
                        _STATE["route_outcome"] = outcome

                _STATE["route_thread"] = threading.Thread(target=_launch, daemon=True)
                _STATE["route_thread"].start()
                _reply(started=True)
'''

_WORKER_SOURCE_R23 = _WORKER_SOURCE_R22.replace(
    _DISPATCH_TAIL, _EXTRA_COMMANDS + _DISPATCH_TAIL
)
assert _WORKER_SOURCE_R23 != _WORKER_SOURCE_R22, (
    "the round-22 dispatch tail was not found: the round-23 commands would "
    "silently never run"
)


class _Worker(_R22Worker):
    """One live WebUI process with the round-23 command extensions."""

    def _worker_source(self) -> str:
        return _WORKER_SOURCE_R23


@pytest.fixture
def procs(request):
    tmp_path = request.getfixturevalue("tmp_path")
    opened: list[_Worker] = []

    def _open(name, clock_offset=0.0):
        worker = _Worker(tmp_path, name, clock_offset=clock_offset)
        opened.append(worker)
        return worker

    yield _open
    for worker in opened:
        worker.close()


# ── the store-level proof ─────────────────────────────────────────────────


class TestWorkerLaunchProof:
    """The launch is the discharge, and it refuses a taken-over admission."""

    def _admitted(self, procs, sid: str):
        owner = procs("owner")
        admitted = owner.call("arm_consume", sid=sid, prompt=PROMPT, attempt="att-A")
        assert admitted["outcome"] == "committed", admitted
        assert owner.call("bind", sid=sid, attempt="att-A", stream="stream-A")["ok"] is True
        return owner

    def test_a_live_owner_disclaims_the_handoff_in_the_proof(self, procs):
        """Custody proven -> True AND the handoff is spent in that snapshot."""
        sid = "sess-r23-confirm-live"
        owner = self._admitted(procs, sid)
        try:
            assert owner.call("accept", sid=sid, attempt="att-A", stream="stream-A")[
                "ok"
            ] is True
            assert owner.call("confirm", sid=sid, attempt="att-A", stream="stream-A")[
                "ok"
            ] is True
            dump = owner.call("dump")
            assert not any(k.startswith(f"{sid}\x00") for k in dump["handoffs"]), (
                "the launch proof did not discharge the handoff: a later restore "
                "would resurrect a continuation this worker is already running"
            )
        finally:
            owner.close()

    def test_a_taken_over_admission_is_refused(self, procs):
        """The peer adopted it while the owner was frozen -> the owner refuses."""
        sid = "sess-r23-confirm-taken-over"
        owner = self._admitted(procs, sid)
        peer = None
        try:
            assert owner.call("accept", sid=sid, attempt="att-A", stream="stream-A")[
                "ok"
            ] is True
            # The peer's clock is far enough ahead that the acceptance reads as
            # abandoned (frozen owner / clock skew), so it adopts and spends it.
            peer = procs("peer", clock_offset=2 * _TTL)
            assert peer.call("restore")["restored"] == 1
            assert peer.call(
                "consume_restored",
                sid=sid,
                prompt=PROMPT,
                continuation_id="",
                attempt="att-B",
            )["outcome"] == "committed"

            # The owner wakes up and takes its launch proof.
            assert owner.call("confirm", sid=sid, attempt="att-A", stream="stream-A")[
                "ok"
            ] is False, (
                "a worker whose continuation was already taken over took its "
                "launch proof successfully: the same intent would run twice"
            )
        finally:
            for worker in (peer, owner):
                if worker is not None:
                    worker.close()

    def test_an_ordinary_turn_is_not_blocked(self, procs):
        """No admission consumed -> the proof answers True (BRICK contract)."""
        owner = procs("owner")
        try:
            assert owner.call("confirm", sid="sess-r23-plain", attempt="att-plain")[
                "ok"
            ] is True
        finally:
            owner.close()


# ── the real route, end to end ────────────────────────────────────────────


class TestOrdinaryStartLaunchProof:
    def test_a_frozen_owner_never_runs_beside_a_peer(self, procs):
        """The finding's own schedule, once the fence exists.

        The owner accepts and parks BEFORE ``thr.start()``; a peer whose clock
        runs ahead adopts and spends the continuation; the owner's gate is
        released. Its worker must now refuse instead of running a second turn.
        """
        sid = "sess-r23-frozen-owner"
        owner = procs("owner")
        peer = None
        try:
            state_root = owner.state_dir
            gate1 = state_root / "r23f-gate1"
            parked1 = state_root / "r23f-parked1"
            gate2 = state_root / "r23f-gate2"
            parked2 = state_root / "r23f-parked2"
            gate1.write_text("hold\n", encoding="utf-8")
            gate2.write_text("hold\n", encoding="utf-8")
            cont_id = "c" * 32

            assert owner.call("arm", sid=sid, prompt=PROMPT, continuation_id=cont_id)[
                "ok"
            ]
            assert owner.call(
                "route_launch_fenced",
                sid=sid,
                prompt=PROMPT,
                continuation_id=cont_id,
                workspace=str(state_root / "ws-r23f"),
                gate=str(gate1),
                parked=str(parked1),
                gate2=str(gate2),
                parked2=str(parked2),
                gate_timeout=90,
            )["started"]

            _wait_for_file(owner, parked1)
            gate1.unlink()
            # The acceptance is durable and the worker has NOT started.
            _wait_for_file(owner, parked2)
            dump = owner.call("dump")
            assert any(
                (v or {}).get("_handoff_accepted_at")
                for k, v in dump["handoffs"].items()
                if k.startswith(f"{sid}\x00")
            ), "the schedule never reached the accepted-but-not-launched window"

            peer = procs("peer", clock_offset=2 * _TTL)
            assert peer.call("restore")["restored"] == 1, (
                "the peer did not take the stale acceptance over: the schedule "
                "cannot reach the finding"
            )
            assert peer.call(
                "consume_restored",
                sid=sid,
                prompt=PROMPT,
                continuation_id=cont_id,
                attempt="att-B",
            )["outcome"] == "committed"

            gate2.unlink()
            result = _route_result(owner)

            assert result.get("exception") is None, result
            assert result.get("refused"), (
                "the frozen owner's worker still executed after a peer had "
                "taken the continuation over: two goal turns for one intent "
                f"({result})"
            )
            assert not result.get("workers"), (
                "the frozen owner ran a second turn for a continuation the peer "
                f"already spent ({result})"
            )
        finally:
            for worker in (peer, owner):
                if worker is not None:
                    worker.close()

    def test_a_live_owner_still_runs_once(self, procs):
        """Control: the fence must not cost a legitimate launch its worker."""
        sid = "sess-r23-live-owner"
        owner = procs("owner")
        try:
            state_root = owner.state_dir
            gate1 = state_root / "r23l-gate1"
            parked1 = state_root / "r23l-parked1"
            gate2 = state_root / "r23l-gate2"
            parked2 = state_root / "r23l-parked2"
            gate1.write_text("hold\n", encoding="utf-8")
            gate2.write_text("hold\n", encoding="utf-8")
            cont_id = "d" * 32

            assert owner.call("arm", sid=sid, prompt=PROMPT, continuation_id=cont_id)[
                "ok"
            ]
            assert owner.call(
                "route_launch_fenced",
                sid=sid,
                prompt=PROMPT,
                continuation_id=cont_id,
                workspace=str(state_root / "ws-r23l"),
                gate=str(gate1),
                parked=str(parked1),
                gate2=str(gate2),
                parked2=str(parked2),
                gate_timeout=90,
            )["started"]

            _wait_for_file(owner, parked1)
            gate1.unlink()
            _wait_for_file(owner, parked2)
            gate2.unlink()
            result = _route_result(owner)

            assert result.get("exception") is None, result
            assert len(result.get("workers") or []) == 1, (
                f"a live owner lost its single worker to the fence: {result}"
            )
            assert not result.get("refused"), result
            dump = owner.call("dump")
            assert not any(k.startswith(f"{sid}\x00") for k in dump["handoffs"]), (
                "the launched worker did not discharge its handoff"
            )
        finally:
            owner.close()

# ── the production wiring ─────────────────────────────────────────────────


class TestProductionWiring:
    """The proof must run BEFORE the worker produces any execution evidence."""

    def test_the_worker_proves_custody_before_it_reports_started(self):
        import api.streaming as streaming

        src = open(streaming.__file__, encoding="utf-8").read()
        body = src[src.index("def _run_agent_streaming("):]
        proof = body.index("confirm_goal_continuation_worker_launch(")
        # A worker that journals ``worker_started`` first has already told the
        # restore path (``_stream_executed_durably``) that it executed, so the
        # proof would arrive too late to matter.
        started = body.index('"event": "worker_started"')
        assert proof < started, (
            "the worker takes its custody proof after it reports worker_started: "
            "recovery would read the turn as executed before the fence ran"
        )

    def test_both_in_process_launch_paths_hand_the_attempt_to_the_worker(self):
        import re

        import api.routes as routes

        src = re.sub(r"\s+", " ", open(routes.__file__, encoding="utf-8").read())
        handed = re.findall(
            r"worker_kwargs\[\"goal_continuation_attempt\"\]\s*=\s*_worker_attempt",
            src,
        )
        assert len(handed) == 2, (
            "expected the ordinary start and the regeneration start to hand the "
            f"attempt to their in-process worker; found {len(handed)}"
        )


# ── review round 2 on the round-23 code ───────────────────────────────────


class TestRound2Findings:
    """The three P1s filed against the round-23 code itself."""

    def test_a_consumed_attempt_with_a_swept_receipt_is_refused(self, procs):
        """Aged receipt + merged-away handoff must not read as an ordinary turn.

        A peer's takeover merges this process's handoff away, and the attempt's
        receipt is only an aged entry the sweep may drop. Treating "no token,
        no receipt" as an ordinary turn let this worker run the continuation
        the peer already claimed.
        """
        sid = "sess-r23-swept-receipt"
        owner = procs("owner")
        try:
            assert owner.call(
                "arm_consume", sid=sid, prompt=PROMPT, attempt="att-A"
            )["outcome"] == "committed"
            assert owner.call("bind", sid=sid, attempt="att-A", stream="stream-A")["ok"]
            assert owner.call("accept", sid=sid, attempt="att-A", stream="stream-A")["ok"]
            # The launch discharges the handoff; the receipt is still there.
            assert owner.call(
                "confirm", sid=sid, attempt="att-A", stream="stream-A", consumed=True
            )["ok"] is True
            before = owner.call("dump")
            assert any(
                k.startswith(f"{sid}\x00") for k in before["memory_receipts"]
            ), f"the consume left no receipt to age out: {before['memory_receipts']}"
            assert owner.call("sweep_receipts")["swept"] >= 1, (
                "the schedule could not age the receipt out: nothing to test"
            )
            after = owner.call("dump")
            assert not any(
                k.startswith(f"{sid}\x00") for k in after["memory_receipts"]
            ), f"the sweep did not remove this attempt's receipt: {after['memory_receipts']}"
            assert not any(
                k.startswith(f"{sid}\x00") for k in after["memory_handoffs"]
            ), f"the discharge left a handoff behind: {after['memory_handoffs']}"

            assert owner.call(
                "confirm", sid=sid, attempt="att-A", stream="stream-A", consumed=True
            )["ok"] is False, (
                "a worker whose continuation was consumed ran as an ordinary turn "
                "once its receipt aged out: it would execute the peer's turn"
            )
            # The same call for a start that consumed nothing stays ordinary.
            assert owner.call(
                "confirm", sid=sid, attempt="att-A", stream="stream-A", consumed=False
            )["ok"] is True
        finally:
            owner.close()

    def test_the_refusal_is_journalled_and_settles_the_session(self, procs):
        """The refusal is a terminal outcome, not a live-only frame.

        The route already answered 200 for this stream id. If the browser missed
        the frame, a reconnect must find the refusal in the run journal, and the
        session must not be left holding the launch's pending markers.
        """
        sid = "sess-r23-refusal"
        stream = "stream-r23-refusal"
        owner = procs("owner")
        try:
            assert owner.call("fake_pending_session", sid=sid, stream=stream)["ok"]
            assert owner.call("make_stream", stream=stream)["ok"]
            assert owner.call("subscribe_stream", stream=stream)["ok"]
            assert owner.call(
                "refuse_taken_over", sid=sid, stream=stream, attempt="att-A"
            )["ok"]

            frames = owner.call("drain_subscribed", stream=stream)["frames"]
            kinds = [f[0] for f in frames]
            assert "apperror" in kinds, (
                f"the takeover refusal never reached the live channel: {kinds}"
            )
            payload = next(f[1] for f in frames if f[0] == "apperror")
            assert payload.get("type") == "goal_continuation_takeover", payload

            events = owner.call("run_events", sid=sid, stream=stream)["events"]
            assert any(
                e.get("event") == "apperror" and e.get("event_id")
                for e in events
            ), (
                "the refusal was not journalled with an event id: a browser that "
                f"missed the live frame cannot replay it ({events})"
            )

            state = owner.call("session_errors", sid=sid)
            assert len(state["errors"]) == 1, state
            assert state["pending"]["active_stream_id"] is None, state
            assert state["pending"]["pending_user_message"] is None, state
            assert state["pending"]["pending_started_at"] is None, state
        finally:
            owner.close()

    def test_the_refusal_does_not_clear_a_newer_turn(self, procs):
        """A late refusal owns only its own stream, not the session's current turn."""
        sid = "sess-r23-refusal-newer-turn"
        owner = procs("owner")
        try:
            assert owner.call("make_stream", stream="stream-new")["ok"]
            assert owner.call(
                "fake_pending_session", sid=sid, stream="stream-new"
            )["ok"]
            assert owner.call(
                "refuse_taken_over",
                sid=sid,
                stream="stream-old",
                attempt="att-A",
            )["ok"]

            state = owner.call("session_errors", sid=sid)
            assert state["pending"]["active_stream_id"] == "stream-new", state
            assert state["pending"]["pending_user_message"] == "run the next step", state
            assert state["pending"]["pending_started_at"] == 1, state
            assert state["errors"] == [], (
                "the old stream's refusal was appended to the newer turn"
            )
        finally:
            owner.close()

    def test_the_refusal_does_not_spend_a_recoverable_handoff(self, procs):
        """A refused worker never ran, so its terminal frame is not execution proof.

        The handoff is deliberately aged past the ownership window and bound to
        the refused stream. A cold peer must still adopt it: the refusal's
        ``apperror`` / ``interrupted`` rows are replayable terminal evidence, but
        they are not evidence that a worker executed the continuation.
        """
        sid = "sess-r23-refusal-recoverable"
        stream = "stream-r23-refused-old"
        owner = procs("owner")
        peer = None
        try:
            assert owner.call(
                "arm_consume", sid=sid, prompt=PROMPT, attempt="att-A"
            )["outcome"] == "committed"
            assert owner.call(
                "bind", sid=sid, attempt="att-A", stream=stream
            )["ok"]
            assert owner.call(
                "reage_handoff",
                sid=sid,
                attempt="att-A",
                minted_at=time.time() - _TTL - 60,
            )["ok"]
            assert owner.call(
                "refuse_taken_over", sid=sid, stream=stream, attempt="att-A"
            )["ok"]

            from api.run_journal import RunJournalWriter

            RunJournalWriter(
                sid, stream, session_dir=owner.state_dir / "sessions"
            ).append_sse_event("stream_end", {"session_id": sid})
            events = owner.call("run_events", sid=sid, stream=stream)["events"]
            assert any(
                e.get("event") == "apperror" for e in events
            ), events
            assert events[-1].get("event") == "stream_end", events

            peer = procs("peer")
            assert peer.call("restore")["restored"] == 1, (
                "the refusal's journal rows made a never-started worker look "
                "executed, so cold recovery dropped the continuation"
            )
            dump = peer.call("dump")
            assert sid in dump["records"], dump
            assert not any(k.startswith(sid + "\x00") for k in dump["handoffs"]), dump
        finally:
            for worker in (peer, owner):
                if worker is not None:
                    worker.close()

    def test_a_stream_end_without_refusal_is_execution_evidence(self, procs):
        """A lone transport close still proves the worker reached execution.

        The round-3 refusal repair excluded ``stream_end`` when it followed
        only a takeover refusal. The predicate also excluded a journal whose
        ONLY row was ``stream_end``, so a worker whose ``worker_started`` write
        failed became claimable again on cold restore.
        """
        sid = "sess-r23-stream-end-only"
        stream = "stream-r23-end-only"
        owner = procs("owner")
        peer = None
        try:
            assert owner.call(
                "arm_consume", sid=sid, prompt=PROMPT, attempt="att-A"
            )["outcome"] == "committed"
            assert owner.call(
                "bind", sid=sid, attempt="att-A", stream=stream
            )["ok"]
            assert owner.call(
                "reage_handoff",
                sid=sid,
                attempt="att-A",
                minted_at=time.time() - _TTL - 60,
            )["ok"]

            from api.run_journal import RunJournalWriter

            RunJournalWriter(
                sid, stream, session_dir=owner.state_dir / "sessions"
            ).append_sse_event("stream_end", {"session_id": sid})
            events = owner.call("run_events", sid=sid, stream=stream)["events"]
            assert [e.get("event") for e in events] == ["stream_end"], events

            peer = procs("peer")
            assert peer.call("restore")["restored"] == 0, (
                "a lone stream_end was treated as a never-started worker, so "
                "cold recovery made an executed continuation claimable again"
            )
            dump = peer.call("dump")
            assert sid not in dump["records"], dump
        finally:
            for worker in (peer, owner):
                if worker is not None:
                    worker.close()

    def test_the_refusal_updates_the_sidebar_index_after_eviction(self, procs):
        """A fresh process must list the refused stream as settled, not pending."""
        sid = "sess-r23-refusal-index"
        stream = "stream-r23-refusal-index"
        owner = procs("owner")
        peer = None
        try:
            assert owner.call("fake_pending_session", sid=sid, stream=stream)["ok"]
            assert owner.call("make_stream", stream=stream)["ok"]
            assert owner.call(
                "refuse_taken_over", sid=sid, stream=stream, attempt="att-A"
            )["ok"]

            peer = procs("peer")
            row = peer.call("sidebar_row", sid=sid)["row"]
            assert row is not None, "the refused session disappeared from the sidebar"
            assert row.get("active_stream_id") is None, row
            assert row.get("pending_user_message") is None, row
            assert row.get("has_pending_user_message") is False, row
        finally:
            for worker in (peer, owner):
                if worker is not None:
                    worker.close()
