"""All terminal worker exits must close Steer and preserve accepted guidance."""
import threading
import types
from concurrent.futures import ThreadPoolExecutor

import pytest
from api import config, streaming
from tests import test_steer_worker_boundaries as boundaries
from tests._jsfn import node_config

worker_scene = boundaries.worker_scene
NODE, NODE_AVAILABLE = node_config()


@pytest.mark.parametrize('outcome', ['success', 'returned-error', 'exception'])
def test_terminal_exit_fences_before_event_and_keeps_guidance(worker_scene, monkeypatch, outcome):
    scene = worker_scene
    observed = []
    put = scene.events.put_nowait

    def observe(item):
        if item[0] in ('done', 'apperror'):
            observed.append(config.ACTIVE_RUNS.get('run', {}).get('phase'))
        return put(item)

    monkeypatch.setattr(scene.events, 'put_nowait', observe)

    def running():
        scene.agent.session_id = 'compressed-child'
        scene.agent.steer('retained guidance', steer_id='steer-retained', session_id='original')
        if outcome == 'exception':
            raise RuntimeError('terminal worker failure')
        if outcome == 'returned-error':
            scene.result = {'messages': [], 'error': 'terminal worker failure'}
        else:
            # The real Agent consumes this slot into its returned result.
            text = scene.agent._drain_pending_steer()
            scene.result = {'messages': [
                {'role': 'user', 'content': 'Do the task.'},
                {'role': 'assistant', 'content': 'Finished.'},
            ], 'pending_steer': text}

    scene.on_run = running
    scene.run()
    assert observed and all(phase == 'finalizing' for phase in observed)
    events = list(scene.events.queue)
    leftovers = [data['text'] for event, data in events if event == 'pending_steer_leftover']
    assert leftovers == ['retained guidance']
    assert next(i for i, item in enumerate(events) if item[0] == 'pending_steer_leftover') < next(i for i, item in enumerate(events) if item[0] in ('done', 'apperror'))
    assert scene.agent.pending == []


def test_cancel_emits_pending_leftover_before_cancel(worker_scene):
    """Stop must drain accepted guidance before the relay sees cancel."""
    scene = worker_scene
    reached, release = threading.Event(), threading.Event()

    def running():
        scene.agent.steer('retained guidance', steer_id='steer-retained', session_id='original')
        reached.set()
        assert release.wait(5), 'cancel barrier timed out'

    scene.on_run = running
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(scene.run)
        try:
            assert reached.wait(5), 'worker never reached the cancel boundary'
            assert streaming.cancel_stream('run') is True
        finally:
            release.set()
        worker.result(timeout=10)

    events = list(scene.events.queue)
    leftover_indices = [i for i, item in enumerate(events)
                        if item[0] == 'pending_steer_leftover']
    cancel_indices = [i for i, item in enumerate(events) if item[0] == 'cancel']
    assert leftover_indices and cancel_indices, events
    assert max(leftover_indices) < min(cancel_indices), events
    assert [item[1]['text'] for item in events
            if item[0] == 'pending_steer_leftover'] == ['retained guidance']
    assert scene.agent.pending == []


def test_cancel_restores_multiple_pending_steers_individually(worker_scene):
    """Cancel must restore each unhandled steer, not one joined leftover blob."""
    scene = worker_scene
    reached, release = threading.Event(), threading.Event()

    def running():
        scene.agent.steer('first steer', steer_id='steer-first', session_id='original')
        scene.agent.steer('second steer', steer_id='steer-second', session_id='original')
        reached.set()
        assert release.wait(5), 'cancel barrier timed out'

    scene.on_run = running
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(scene.run)
        try:
            assert reached.wait(5), 'worker never reached the cancel boundary'
            assert streaming.cancel_stream('run') is True
        finally:
            release.set()
        worker.result(timeout=10)

    events = list(scene.events.queue)
    leftover_indices = [i for i, item in enumerate(events)
                        if item[0] == 'pending_steer_leftover']
    cancel_indices = [i for i, item in enumerate(events) if item[0] == 'cancel']
    leftovers = [item[1]['text'] for item in events
                 if item[0] == 'pending_steer_leftover']
    assert leftovers == ['first steer', 'second steer'], events
    assert leftover_indices and cancel_indices, events
    assert max(leftover_indices) < min(cancel_indices), events


def test_cancel_relay_preserves_ticketed_gateway_steer(monkeypatch):
    """The cancel relay must not consume a gateway-owned buffered transfer."""
    monkeypatch.setattr(streaming, "get_session", lambda sid: types.SimpleNamespace(active_stream_id=None))
    monkeypatch.setattr(streaming, "session_writeback_owner", lambda sid: "run")
    ticketed = types.SimpleNamespace(ticket="gateway-claim", text="gateway steer")
    agent = types.SimpleNamespace(
        _pending_steer_parts=[ticketed],
        pending=[ticketed.text],
    )

    def drain_leftover():
        return None

    def drain_pending():
        agent.pending.clear()
        agent._pending_steer_parts.clear()
        return ticketed.text

    agent._drain_leftover_steer = drain_leftover
    agent._drain_pending_steer = drain_pending
    events = []
    q = types.SimpleNamespace(put_nowait=lambda item: events.append(item))

    streaming._emit_cancel_pending_steer_leftovers(agent, q, "session", "run")

    assert agent.pending == ["gateway steer"]
    assert agent._pending_steer_parts == [ticketed]
    assert events == []


def test_cancel_relay_restores_unpromoted_steers_separately(monkeypatch):
    """Accepted steers left by an earlier drain must survive Stop too."""
    monkeypatch.setattr(streaming, "get_session", lambda sid: types.SimpleNamespace(active_stream_id=None))
    monkeypatch.setattr(streaming, "session_writeback_owner", lambda sid: "run")
    agent = types.SimpleNamespace(
        _pending_steer_parts=[],
        pending=[],
        _webui_steer_unpromoted=[("first steer", "steer-first"), ("second steer", "steer-second")],
        _drain_leftover_steer=lambda: None,
        _drain_pending_steer=lambda: None,
    )
    events = []
    q = types.SimpleNamespace(put_nowait=lambda item: events.append(item))

    streaming._emit_cancel_pending_steer_leftovers(agent, q, "session", "run")

    assert [item[1]["text"] for item in events] == ["first steer", "second steer"]
    assert agent._webui_steer_unpromoted == []


def test_cancel_relay_preserves_multiple_pending_steer_parts(monkeypatch):
    """Cancel returns each original steer separately, without newline splitting."""
    monkeypatch.setattr(streaming, "get_session", lambda sid: types.SimpleNamespace(active_stream_id=None))
    monkeypatch.setattr(streaming, "session_writeback_owner", lambda sid: "run")
    parts = [
        types.SimpleNamespace(ticket=None, text="first steer", steer_id="steer-first", session_id="session"),
        types.SimpleNamespace(ticket=None, text="second steer\nwith a newline", steer_id="steer-second", session_id="session"),
    ]
    agent = types.SimpleNamespace(
        _pending_steer_parts=list(parts),
        pending=[part.text for part in parts],
    )

    def drain_leftover():
        agent._pending_steer_parts.clear()
        agent.pending.clear()
        agent._steer_last_drain = ("\n".join(part.text for part in parts), parts)
        return agent._steer_last_drain[0]

    agent._drain_leftover_steer = drain_leftover
    agent._drain_pending_steer = lambda: None
    events = []
    q = types.SimpleNamespace(put_nowait=lambda item: events.append(item))

    streaming._emit_cancel_pending_steer_leftovers(agent, q, "session", "run")

    assert [item[1]["text"] for item in events] == [
        "first steer", "second steer\nwith a newline"
    ]


def test_delete_uses_the_complete_steer_identity():
    """Deleting one steer must not erase identical steers from earlier turns."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "api" / "routes.py").read_text(encoding="utf-8")
    assert "dual_key = f\"{session_id}:{steer_id}\"" in src, \
        "delete-steer must use session_id:steer_id, not text"
    assert "_row_steer_key" in src, "row matching must remain identity-based"


def test_cancel_guard_emits_late_pending_leftover(worker_scene):
    """A worker settlement after Stop must still publish its leftover."""
    scene = worker_scene
    reached, release = threading.Event(), threading.Event()

    def running():
        scene.agent.session_id = 'compressed-child'
        scene.agent.steer('late guidance', steer_id='steer-late', session_id='original')
        # The cancel helper snapshots this no-drain instance. The worker's
        # local agent still has the pending steer and settles it after Stop.
        config.AGENT_INSTANCES['run'] = types.SimpleNamespace(
            session_id='compressed-child', interrupt=lambda reason: None)
        reached.set()
        assert release.wait(5), 'late-settlement barrier timed out'

    scene.on_run = running
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(scene.run)
        try:
            assert reached.wait(5), 'worker never reached the late-settlement boundary'
            assert streaming.cancel_stream('run') is True
        finally:
            release.set()
        worker.result(timeout=10)

    events = list(scene.events.queue)
    cancel_indices = [i for i, item in enumerate(events) if item[0] == 'cancel']
    late_leftovers = [i for i, item in enumerate(events)
                      if item[0] == 'pending_steer_leftover'
                      and item[1]['text'] == 'late guidance']
    assert cancel_indices and late_leftovers, events
    assert min(late_leftovers) > min(cancel_indices), events
    assert scene.agent.pending == []


def test_completion_hands_back_pending_steers_one_at_a_time(worker_scene):
    """Completion must not silently turn unhandled steers into the current response."""
    scene = worker_scene

    def running():
        scene.agent.session_id = 'compressed-child'
        scene.agent.steer('first steer', steer_id='steer-first', session_id='original')
        scene.agent.steer('second steer', steer_id='steer-second', session_id='original')

        def drain_leftover():
            with scene.agent.pending_lock:
                if not scene.agent.pending:
                    return None
                part = scene.agent.pending.pop(0)
                scene.agent._steer_last_drain = (part.text, [part])
                return part.text

        scene.agent._drain_leftover_steer = drain_leftover

    scene.on_run = running
    scene.run()
    events = list(scene.events.queue)
    delivered = [data['text'] for event, data in events if event == 'steer_delivered']
    leftovers = [data['text'] for event, data in events if event == 'pending_steer_leftover']
    assert delivered == [], f'delivered={delivered}'
    assert leftovers == ['first steer', 'second steer'], f'events={list(scene.events.queue)}'
    assert scene.agent.pending == []


def test_finalizer_joined_leftover_preserves_original_steer_parts(worker_scene):
    """The real finalizer joins leftover text; WebUI must not lose part identity."""
    scene = worker_scene

    def on_init():
        agent = scene.agent
        agent._pending_steer_parts = []
        agent._pending_steer = None

        def steer(text, *, ticket=None, voice=None, steer_id=None, session_id=None):
            agent._pending_steer_parts.append(
                types.SimpleNamespace(
                    ticket=ticket, text=text, voice=voice,
                    steer_id=steer_id, session_id=session_id,
                )
            )
            agent.pending.append(text)
            return True

        def drain_leftover():
            parts = list(agent._pending_steer_parts)
            remaining = [part for part in parts if part.ticket is not None]
            agent._pending_steer_parts = remaining
            agent.pending = [part.text for part in remaining]
            drained = [part for part in parts if part.ticket is None]
            agent._steer_last_drain = (
                "\n".join(part.text for part in drained) or None, drained
            )
            return agent._steer_last_drain[0]

        agent.steer = steer
        agent._drain_leftover_steer = drain_leftover

    def running():
        scene.agent.session_id = "compressed-child"
        scene.agent.steer("first steer", steer_id="steer-first", session_id="original")
        scene.agent.steer("second steer", steer_id="steer-second", session_id="original")
        text = scene.agent._drain_leftover_steer()
        scene.result = {
            "messages": [
                {"role": "user", "content": "Do the task."},
                {"role": "assistant", "content": "Finished."},
            ],
            "pending_steer": text,
        }

    scene.on_init = on_init
    scene.on_run = running
    scene.run()

    leftovers = [
        data["text"]
        for event, data in scene.events.queue
        if event == "pending_steer_leftover"
    ]
    assert leftovers == ["first steer", "second steer"], leftovers


def test_terminal_settlement_preserves_ticketed_gateway_steer(worker_scene):
    """WebUI settlement must not consume a transfer owned by a gateway claim."""
    scene = worker_scene

    def on_init():
        agent = scene.agent
        agent._pending_steer_parts = []
        agent._pending_steer = None

        def drain_leftover():
            parts = list(agent._pending_steer_parts)
            remaining = [part for part in parts if part.ticket is not None]
            agent._pending_steer_parts = remaining
            agent.pending = [part.text for part in remaining]
            drained = [part for part in parts if part.ticket is None]
            agent._steer_last_drain = (
                "\n".join(part.text for part in drained) or None, drained
            )
            return agent._steer_last_drain[0]

        agent._drain_leftover_steer = drain_leftover

    def running():
        scene.agent.session_id = "compressed-child"
        ticketed = types.SimpleNamespace(ticket="gateway-claim", text="gateway steer")
        scene.agent._pending_steer_parts.append(ticketed)
        scene.agent.pending.append(ticketed.text)
        scene.result = {
            "messages": [
                {"role": "user", "content": "Do the task."},
                {"role": "assistant", "content": "Finished."},
            ],
        }

    scene.on_init = on_init
    scene.on_run = running
    scene.run()

    assert [part.text for part in scene.agent._pending_steer_parts] == ["gateway steer"]
    assert scene.agent.pending == ["gateway steer"]
    assert not [
        data for event, data in scene.events.queue
        if event == "pending_steer_leftover" and data.get("text") == "gateway steer"
    ]


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_finalizing_response_preserves_browser_live_stream_without_popup():
    import subprocess
    from pathlib import Path
    source = (Path(__file__).parents[1] / 'static/commands.js').read_text()
    fn = source[source.index('async function _trySteer('):source.index('async function cmdTitle(')]
    predicate = source[source.index('function _steerFallbackIsDeadRun('):source.index('function _steerOwnerStreamIsCurrent(')]
    script = r'''
const assert=require('node:assert/strict');
const window={_steerPending:[]};
function _newSteerId(){return 'steer-test';}
function _showSteerIndicator(){return {id:'steer-test'};}
const _steerUncertainBySid=new Map(),_steerDraftRevision=()=>0;
const _steerUncertainDrop=(sid,e)=>{const set=_steerUncertainBySid.get(sid);return !!set&&set.delete(e);};
const S={session:{session_id:'s',active_stream_id:'run'},activeStreamId:'run',busy:true,pendingFiles:[]};
const INFLIGHT={s:{stream_id:'run'}},inp={value:''};
const toasts=[],recoveries=[];
const $=()=>inp,t=x=>x,showToast=(m)=>toasts.push(m);
const _steerTextWithPendingFiles=async x=>x,_steerOwnerIsCurrent=()=>true,_steerRestoreText=x=>x;
const _steerFailureMessageKey=x=>x,_showSteerRecovery=(...args)=>recoveries.push(args);
const _steerClearCurrentOwnerDeadRun=()=>{S.busy=false;S.activeStreamId=null;delete INFLIGHT.s};
const api=async()=>({accepted:false,fallback:'not_running',stream_id:'run'});
(async()=>{
assert.equal(await _trySteer('guidance',true),false);
assert.equal(S.busy,true);assert.equal(S.activeStreamId,'run');
assert.equal(INFLIGHT.s.stream_id,'run');assert.equal(inp.value,'guidance');
assert.equal(toasts.length,0);
assert.equal(recoveries.length,0);
})().catch(e=>{console.error(e);process.exit(1)});
'''
    subprocess.run([NODE, '-e', fn+predicate+script],check=True,timeout=15)
