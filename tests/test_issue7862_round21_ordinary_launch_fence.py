"""#7862 re-gate round 21: the ORDINARY-start post-bind launch fence.

The 11-27 status reply on head ``481ef1c8b`` still lists one open item:
"Fence goal-attempt ownership through actual worker acceptance, including
takeover after the last route check and before worker release."

Round 17 closed that window for the REGENERATION route (its gated worker is
held until an ownership revalidation passes). The ORDINARY chat-start route
had no equivalent fence: ``record_goal_continuation_stream()`` renews the
ownership lease and releases its file transaction, and the very next
statement is ``thr.start()`` — a peer that takes the admission over inside
that window still got a second goal worker for one intent.

The fix mirrors the regeneration fence: revalidate
``goal_continuation_attempt_owns_admission`` after the durable binding and
before ``thr.start()``; a refused launch raises
``_GoalContinuationCommitFailed`` so the surrounding except compensates the
start exactly like a failed binding.

The schedule below reuses the round-16/17 separate-process worker design
(real interpreters, shared durable file, real ``fcntl.flock``). The route is
parked by wrapping the route's own ``record_goal_continuation_stream``
reference: the REAL binding commits first, then the route blocks before
``thr.start()`` — precisely the successful-bind-to-worker-start window.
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

_EXTRA_COMMANDS = r'''            elif cmd == "route_launch_post_bind":
                # Drive the REAL ordinary chat-start route. The park hook is
                # the route's OWN binding reference: the real
                # record_goal_continuation_stream commits the stream identity
                # and releases its file transaction, then this wrapper parks
                # the route BEFORE thr.start() — the exact window in which a
                # peer can take the admission over.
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
                routes._agent_runtime_barrier_response = lambda **kw: None
                routes.webui_gateway_chat_enabled = lambda _cfg: False

                def _recorder(session_id, msg, model, workspace, stream_id, attachments, **kwargs):
                    captured.append(kwargs)

                routes._run_agent_streaming = _recorder

                stream_ids = []
                real_prepare = routes._prepare_chat_start_session_for_stream

                def _capturing_prepare(*a, **kw):
                    stream_ids.append(kw.get("stream_id"))
                    return real_prepare(*a, **kw)

                routes._prepare_chat_start_session_for_stream = _capturing_prepare

                gate = Path(args["gate"])
                parked = Path(args["parked"])
                real_bind = routes.record_goal_continuation_stream

                def _gated_bind(*a, **kw):
                    result = real_bind(*a, **kw)
                    if result:
                        # The durable binding committed; park before the
                        # worker starts so a peer takeover lands inside the
                        # successful-bind-to-worker-start window.
                        parked.write_text("parked\n", encoding="utf-8")
                        deadline = time.time() + float(args.get("gate_timeout", 60))
                        while gate.exists() and time.time() < deadline:
                            time.sleep(0.02)
                    return result

                routes.record_goal_continuation_stream = _gated_bind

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
                        routes.record_goal_continuation_stream = real_bind
                        routes._prepare_chat_start_session_for_stream = real_prepare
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

_WORKER_SOURCE_R21 = _WORKER_SOURCE_R17.replace(
    _DISPATCH_TAIL, _EXTRA_COMMANDS + _DISPATCH_TAIL
)
assert _WORKER_SOURCE_R21 != _WORKER_SOURCE_R17, (
    "the round-17 worker dispatch tail was not found: the round-21 command "
    "would silently never run"
)


class _Worker(_Round17Worker):
    """One live WebUI process with the round-21 command extension."""

    def _worker_source(self) -> str:
        return _WORKER_SOURCE_R21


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


def _wait_for_parked(owner: _Worker, parked: Path, timeout: float = 30.0) -> None:
    """Wait until the ordinary route is parked between its bind and start."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        assert owner.call("route_result")["done"] is False, (
            "the ordinary route finished before it parked: the schedule "
            "cannot exercise the successful-bind-to-worker-start window"
        )
        if parked.exists():
            return
        time.sleep(0.05)
    raise AssertionError("the ordinary route never parked after its binding")


def _route_result(owner: _Worker, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        reply = owner.call("route_result")
        if reply.get("done"):
            return reply["result"]
        time.sleep(0.05)
    raise AssertionError("the paused ordinary route never finished")


class TestOrdinaryStartPostBindLaunchFence:
    def test_a_takeover_after_the_ordinary_bind_refuses_the_launch(self, workers):
        sid = "sess-r21-post-bind"
        late = _TTL + 120
        owner = workers("owner")
        peer = None
        try:
            state_root = owner.state_dir
            gate = state_root / "r21-gate"
            parked = state_root / "r21-parked"
            gate.write_text("hold\n", encoding="utf-8")
            cont_id = "e" * 32
            assert (
                owner.call("arm", sid=sid, prompt=PROMPT, continuation_id=cont_id)[
                    "ok"
                ]
                is True
            )

            started = owner.call(
                "route_launch_post_bind",
                sid=sid,
                prompt=PROMPT,
                continuation_id=cont_id,
                workspace=str(state_root / "ws-owner"),
                gate=str(gate),
                parked=str(parked),
                gate_timeout=90,
            )
            assert started["started"] is True
            _wait_for_parked(owner, parked)

            # The owner never renews again: its lease expires and a cold peer
            # legitimately takes the admission over — AFTER the durable bind.
            peer = workers("peer", clock_offset=late)
            assert peer.call("restore")["restored"] == 1, (
                "an abandoned admission was not recovered: the takeover half "
                "of the schedule cannot start"
            )
            dump = peer.call("dump")
            assert not any(
                k.startswith(f"{sid}\x00") for k in dump["handoffs"]
            ), "the takeover did not consume the durable admission handoff"

            # The owner resumes: without a fence its very next statement is
            # thr.start(), and a second goal worker runs for one intent.
            gate.unlink(missing_ok=True)
            result = _route_result(owner)

            assert not result.get("workers"), (
                "the ordinary route started its worker after a peer took the "
                "admission over: the bind renewed a timestamp, but age "
                "without revoking the old invocation is not a fence through "
                "launch (status-reply 11-27)"
            )
            assert result.get("exception") == "_GoalContinuationCommitFailed", (
                f"the route acknowledged a taken-over admission: {result}"
            )
            # The refused launch was compensated like a failed start: no
            # stream registration survives for a turn that must not run.
            stream_id = str(result.get("stream_id") or "")
            if stream_id:
                deadline = time.time() + 20
                while time.time() < deadline:
                    if owner.call("stream_state", stream_id=stream_id)["live"] is False:
                        break
                    time.sleep(0.05)
                else:
                    raise AssertionError(
                        "the stream registries were never released: the "
                        "refused launch did not compensate its registration"
                    )
        finally:
            for worker in (peer, owner):
                if worker is not None:
                    worker.close()

    def test_an_uncontested_ordinary_start_still_launches(self, workers):
        """Control: with no takeover the fence passes and the worker runs."""
        sid = "sess-r21-uncontested"
        owner = workers("owner")
        try:
            state_root = owner.state_dir
            gate = state_root / "r21-ok-gate"
            parked = state_root / "r21-ok-parked"
            gate.write_text("hold\n", encoding="utf-8")
            cont_id = "f" * 32
            assert (
                owner.call("arm", sid=sid, prompt=PROMPT, continuation_id=cont_id)[
                    "ok"
                ]
                is True
            )
            started = owner.call(
                "route_launch_post_bind",
                sid=sid,
                prompt=PROMPT,
                continuation_id=cont_id,
                workspace=str(state_root / "ws-owner"),
                gate=str(gate),
                parked=str(parked),
                gate_timeout=90,
            )
            assert started["started"] is True
            _wait_for_parked(owner, parked)

            # Nobody takes the admission over: releasing the gate must run
            # the worker and answer a normal 200.
            gate.unlink(missing_ok=True)
            result = _route_result(owner)
            assert result.get("exception") is None, (
                f"the ownership fence over-refused a launch this attempt owns: {result}"
            )
            assert int(result.get("status") or 0) == 200, result
            assert result.get("workers"), (
                "the uncontested ordinary start lost its worker: the fence "
                "must only fire on a real takeover"
            )
        finally:
            owner.close()
