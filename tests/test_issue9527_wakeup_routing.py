"""Deferred wakeup ownership across persisted compression continuations (#9527)."""

import json

import pytest

from api import background_process as bp
from api import config, models, profiles


@pytest.fixture
def persisted_queue(tmp_path, monkeypatch):
    assembly = pytest.importorskip("persistence_assembly")
    from persistence.conversation.sessions import NewSession

    monkeypatch.setattr(models, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(models, "SESSIONS", {})
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", tmp_path)
    monkeypatch.setattr(profiles, "_root_profile_name_cache", {"default", "renamed"})
    monkeypatch.setattr(profiles, "_root_profile_name_cache_loaded", True)
    monkeypatch.setattr(config, "DEFERRED_PROCESS_WAKEUPS", {})
    monkeypatch.setattr(config, "PENDING_BG_TASK_COMPLETIONS", set())
    launches = []

    def capture(sid, prompt, **kwargs):
        launches.append((sid, prompt, kwargs["process_id"]))

    monkeypatch.setattr(bp, "_start_server_side_wakeup_turn", capture)
    store = assembly.open_persistence(assembly.profile_scope(home=tmp_path), eager=True)

    def sidecar(sid, profile="default"):
        (tmp_path / f"{sid}.json").write_text(
            json.dumps({"session_id": sid, "profile": profile}), encoding="utf-8",
        )

    def create(sid, parent=None, *, source="webui"):
        store.sessions.create(NewSession(
            session_id=sid, source=source, parent_session_id=parent, profile_name="default",
        ))
        sidecar(sid)

    try:
        create("parent")
        yield store, create, sidecar, launches
    finally:
        store.close()


@pytest.fixture
def sibling_launches(persisted_queue):
    store, create, _, launches = persisted_queue
    store.sessions.end("parent", "compression")
    create("older", "parent")
    store.sessions.end("older", "idle_timeout")
    create("live", "parent")
    assert store.lineage.tip("parent") == "live"
    assert store.lineage.tip("older") == "older"
    return launches


def test_sibling_cannot_claim_the_parents_wakeup(sibling_launches):
    assert bp.record_deferred_wakeup("parent", "proc-1", "done", consumed_claimed_by_dispatch=True)
    config.PENDING_BG_TASK_COMPLETIONS.add("parent")

    assert bp.drain_deferred_wakeups_for_session("older") == 0
    assert sibling_launches == []
    assert "parent" in config.PENDING_BG_TASK_COMPLETIONS
    assert bp.claim_deferred_wakeups("parent") == [
        {"process_id": "proc-1", "wakeup_prompt": "done", "consumed_claimed_by_dispatch": True},
    ]


def test_preferred_sibling_can_recover_the_parents_wakeup(sibling_launches):
    assert bp.record_deferred_wakeup("parent", "proc-1", "done")
    assert bp.drain_deferred_wakeups_for_session("live") == 1
    assert sibling_launches == [("live", "done", "proc-1")]
    assert bp.drain_deferred_wakeups_for_session("live") == 0


@pytest.mark.parametrize("case", ["gateway", "active_parent", "other_profile", "closed"])
def test_ineligible_route_cannot_claim_a_webui_wakeup(persisted_queue, monkeypatch, case):
    store, create, sidecar, launches = persisted_queue
    store.sessions.end("parent", "compression")
    create("child", "parent", source="telegram" if case == "gateway" else "webui")
    if case == "active_parent":
        monkeypatch.setattr(config, "ACTIVE_RUNS", {})
        config.register_active_run("stream-9527", session_id="parent")
    elif case == "other_profile":
        sidecar("parent", profile="work")
    elif case == "closed":
        store.sessions.end("child", "user_exit")
    assert store.lineage.tip("parent") == "child"
    assert bp.record_deferred_wakeup("parent", "proc-1", "done")
    assert bp.drain_deferred_wakeups_for_session("child") == 0
    assert launches == []
    assert bp.claim_deferred_wakeups("parent") == [{"process_id": "proc-1", "wakeup_prompt": "done"}]


def test_renamed_root_can_recover_default_profile_wakeup(persisted_queue):
    store, create, sidecar, launches = persisted_queue
    store.sessions.end("parent", "compression")
    create("child", "parent")
    sidecar("child", profile="renamed")
    assert bp.record_deferred_wakeup("parent", "proc-1", "done")
    assert bp.drain_deferred_wakeups_for_session("child") == 1
    assert launches == [("child", "done", "proc-1")]


@pytest.mark.parametrize("publish_first, parked_on", [(False, "childtwo"), (True, "childthree")])
def test_survivor_delivered_once_across_publication(persisted_queue, publish_first, parked_on):
    from persistence.conversation.lineage import CompressionChild
    from persistence.conversation.messages import NewMessage

    store, _, sidecar, launches = persisted_queue

    def publish(parent, child):
        store.lineage.publish_compression_child(
            parent, CompressionChild(session_id=child, source="webui"),
            [NewMessage(role="user", content="summary")], require_compression_lease=False,
        )
        sidecar(child)

    publish("parent", "childone")
    publish("childone", "childtwo")
    if publish_first:
        publish("childtwo", "childthree")
    snapshot = store.lineage.tip("parent")
    assert bp.record_deferred_wakeup(snapshot, "proc-1", "first")
    assert bp.record_deferred_wakeup(snapshot, "proc-2", "survivor", consumed_claimed_by_dispatch=True)
    if not publish_first:
        publish("childtwo", "childthree")
    assert store.lineage.tip("parent") == "childthree"
    # The real drain re-parks the survivor. Admission retargeting is separate (#9380).
    assert bp.drain_deferred_wakeups_for_session(snapshot) == 1
    assert launches == [(snapshot, "first", "proc-1")]
    assert config.DEFERRED_PROCESS_WAKEUPS[parked_on] == [
        {"process_id": "proc-2", "wakeup_prompt": "survivor", "consumed_claimed_by_dispatch": True},
    ]
    assert bp.drain_deferred_wakeups_for_session("childthree") == 1
    assert bp.drain_deferred_wakeups_for_session("childthree") == 0
    assert launches == [(snapshot, "first", "proc-1"), ("childthree", "survivor", "proc-2")]
    assert bp.claim_deferred_wakeups(parked_on) == []
