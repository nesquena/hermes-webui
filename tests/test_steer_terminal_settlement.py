"""All terminal worker exits must close Steer and preserve accepted guidance."""
import pytest
from api import config
from tests import test_steer_worker_boundaries as boundaries

worker_scene = boundaries.worker_scene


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
        scene.agent.steer('retained guidance')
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


def test_cancel_leftover_helper_queues_before_cancel():
    """_cancel_stream_impl must settle accepted pending steers before
    queuing 'cancel' — the relay stops on cancel and the browser
    closes its EventSource, so leftovers queued later are lost."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "api" / "streaming.py").read_text(encoding="utf-8")
    assert "def _emit_cancel_pending_steer_leftovers" in src
    assert "_emit_cancel_pending_steer_leftovers(agent, q, _cancel_session_id)" in src
    assert "if event in ('done', 'apperror', 'stream_end', 'cancel'):" in src, (
        "worker put('cancel') must settle pending steers"
    )
    helper = src[src.index("def _emit_cancel_pending_steer_leftovers"):src.index("def _cancel_stream_impl")]
    assert "drain()" in helper, "helper must DRAIN the queue (clearing it), not read _pending_steer_parts"
    assert "last_drained_steer_parts" in helper, "helper must split per-steer like _settle_pending_steer"


def test_delete_only_removes_most_recent_matching_steer():
    """Deleting one steer must not erase identical steers from earlier
    turns — text alone cannot distinguish them."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "api" / "routes.py").read_text(encoding="utf-8")
    assert "_last_match_idx" in src, "delete-steer must remove only the most recent matching row"
    streaming = (pathlib.Path(__file__).resolve().parent.parent / "api" / "streaming.py").read_text(encoding="utf-8")
    assert "_deleted_last_idx" in streaming, "merge must drop only the most recent occurrence per deleted identity"


def test_cancel_guard_allows_pending_steer_leftover():
    """Terminal settlement on Stop must emit pending_steer_leftover —
    the cancel guard must not drop it (only cancel/apperror were
    allowed before)."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "api" / "streaming.py").read_text(encoding="utf-8")
    assert "event not in ('cancel', 'apperror', 'pending_steer_leftover')" in src, (
        "cancel guard must allow pending_steer_leftover through"
    )


def test_completion_drains_all_pending_steers_into_stream(worker_scene, monkeypatch):
    """Joe's general rule: on completion, pending steers drain into the
    stream (steer-labeled prompt boxes) — never left in the pending box.
    Two pending steers must both emit steer_delivered at settle, with
    no pending_steer_leftover events. Force the splitter unavailable so
    stand-ins without agent.interrupt_control still deliver the text."""
    import builtins

    real_import = builtins.__import__

    def missing_interrupt_control(name, *args, **kwargs):
        if name == "agent.interrupt_control":
            raise ImportError("simulated missing agent.interrupt_control")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_interrupt_control)
    scene = worker_scene

    def running():
        scene.agent.session_id = 'compressed-child'
        scene.agent.steer('first steer')
        scene.agent.steer('second steer')
        # No manual drain: the settle boundary must drain ALL remaining.

    scene.on_run = running
    scene.run()
    events = list(scene.events.queue)
    delivered = [data['text'] for event, data in events if event == 'steer_delivered']
    leftovers = [data['text'] for event, data in events if event == 'pending_steer_leftover']
    # The fake joins pending into one text, so the drain emits one joined
    # delivery (the real agent splits into per-steer parts). The invariant:
    # everything drains into the stream, nothing is left over.
    assert delivered and 'first steer' in delivered[0] and 'second steer' in delivered[0], \
        f"delivered={delivered}"
    assert leftovers == [], f"leftovers={leftovers}"
    assert scene.agent.pending == []
    assert getattr(scene.agent, '_webui_steer_unpromoted', []) == [], \
        "unpromoted queue must be empty after completion drain"


def test_finalizing_response_preserves_browser_live_stream():
    import subprocess
    from pathlib import Path
    source = (Path(__file__).parents[1] / 'static/commands.js').read_text()
    fn = source[source.index('async function _trySteer('):source.index('async function cmdTitle(')]
    predicate = source[source.index('function _steerFallbackIsDeadRun('):source.index('function _steerOwnerStreamIsCurrent(')]
    script = r'''
const assert=require('node:assert/strict');
const _steerUncertainBySid=new Map(),_steerDraftRevision=()=>0;
const _steerUncertainDrop=(sid,e)=>{const set=_steerUncertainBySid.get(sid);return !!set&&set.delete(e);};
const S={session:{session_id:'s',active_stream_id:'run'},activeStreamId:'run',busy:true,pendingFiles:[]};
const INFLIGHT={s:{stream_id:'run'}},inp={value:''};
const $=()=>inp,t=x=>x,showToast=()=>{};
const _steerTextWithPendingFiles=async x=>x,_steerOwnerIsCurrent=()=>true,_steerRestoreText=x=>x;
const _steerFailureMessageKey=x=>x,_showSteerRecovery=()=>{};
const _steerClearCurrentOwnerDeadRun=()=>{S.busy=false;S.activeStreamId=null;delete INFLIGHT.s};
const api=async()=>({accepted:false,fallback:'not_running',stream_id:'run'});
(async()=>{
assert.equal(await _trySteer('guidance',true),false);
assert.equal(S.busy,true);assert.equal(S.activeStreamId,'run');
assert.equal(INFLIGHT.s.stream_id,'run');assert.equal(inp.value,'guidance');
})().catch(e=>{console.error(e);process.exit(1)});
'''
    subprocess.run(['node','-e',fn+predicate+script],check=True,timeout=15)
