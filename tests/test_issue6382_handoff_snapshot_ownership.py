"""Spec for the #6400 maintainer direction of 2026-12-03 (#6382 fresh-session handoff).

Two requests remain open on the API stage:

1. "eligibility, exchange selection and copied context/provenance must come from one
   source snapshot owned by the canonical session mutation boundary" — the route loads a
   separate object with ``Session.load()`` and reads every field from it, so a turn that
   starts (or a save that lands) between that load and the snapshot is invisible to the
   eligibility gate, to the newest-exchange selection and to the copied context.

2. "retain production-shaped compression metadata in the repeat-handoff regression" —
   the guard's consumed identity must mean the same thing on the source and on the
   destination. The existing regression seeds ``context_messages`` by hand and never
   sets ``compression_anchor_message_key``, the shape the compression pipeline writes.

Every defect case is paired with a control that must behave identically before and after.
"""
import copy
import json

import pytest

import api.models as models
from api import routes
from api.models import Session, new_session


COMPRESSED = [
    {"role": "assistant", "content": "[context compaction] Summary of previous conversation.", "_ts": 99.5},
    {"role": "user", "content": "What is the capital of France?", "timestamp": 100.0},
    {"role": "assistant", "content": "The capital of France is Paris.", "timestamp": 101.0},
]

MESSAGES = [
    {"role": "user", "content": "older question", "timestamp": 90.0},
    {"role": "assistant", "content": "older answer", "timestamp": 91.0},
    {"role": "user", "content": "latest question", "timestamp": 92.0},
    {"role": "assistant", "content": "latest answer", "timestamp": 93.0},
]

# Shape the streaming compression path persists (api/streaming.py::_compression_anchor_message_key).
PRODUCTION_ANCHOR = {"role": "assistant", "ts": 93.0, "text": "latest answer", "attachments": 0}


@pytest.fixture
def env(tmp_path, monkeypatch):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    index_file = session_dir / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(routes, "SESSION_DIR", session_dir)
    models.SESSIONS.clear()
    monkeypatch.setattr(routes, "publish_session_list_changed", lambda *a, **k: None)
    monkeypatch.setattr(routes, "_session_visible_to_active_profile", lambda *a, **k: True)
    caps = {}

    def _capture(handler, payload, status=200, **kw):
        caps.clear()
        caps.update(payload=payload, status=status)
        return True

    monkeypatch.setattr(routes, "j", _capture)
    monkeypatch.setattr("api.helpers.j", _capture)
    yield caps
    models.SESSIONS.clear()


def _source(messages=None, ctx=None, **over):
    s = new_session(**over)
    s.context_messages = copy.deepcopy(ctx if ctx is not None else COMPRESSED)
    s.messages = copy.deepcopy(messages if messages is not None else MESSAGES)
    s.save()
    return s


def _post(sid, caps):
    routes._handle_session_handoff(object(), {"session_id": sid})
    return caps.get("status"), caps.get("payload") or {}


def _cold(sid):
    models.SESSIONS.clear()
    return Session.load(sid)


def _park_stale_load(monkeypatch, canonical, stale):
    """Register *canonical* as the live session and make ``Session.load`` return *stale*."""
    models.SESSIONS[canonical.session_id] = canonical
    original_load = models.Session.load

    def _fake_load(sid, *a, **k):
        if sid == canonical.session_id:
            return copy.deepcopy(stale)
        return original_load(sid, *a, **k)

    monkeypatch.setattr(models.Session, "load", staticmethod(_fake_load))


# ── 1. eligibility is decided on the owned snapshot ─────────────────────────
def test_eligibility_uses_the_owned_source_snapshot(env, monkeypatch):
    source = _source()
    stale = copy.deepcopy(source)
    stale.active_stream_id = None
    source.active_stream_id = "stream-live"
    _park_stale_load(monkeypatch, source, stale)

    status, payload = _post(source.session_id, env)

    assert status == 400, payload
    assert "stream" in str(payload.get("error", "")).lower()


def test_idle_source_in_both_arms_is_still_accepted(env, monkeypatch):
    source = _source()
    stale = copy.deepcopy(source)
    _park_stale_load(monkeypatch, source, stale)

    status, payload = _post(source.session_id, env)

    assert status == 200, payload


# ── 2. the newest exchange is selected from the owned snapshot ──────────────
def test_newest_exchange_is_selected_from_the_owned_snapshot(env, monkeypatch):
    source = _source()
    stale = copy.deepcopy(source)
    source.messages = list(MESSAGES) + [
        {"role": "user", "content": "still waiting", "timestamp": 94.0},
    ]
    _park_stale_load(monkeypatch, source, stale)

    status, payload = _post(source.session_id, env)

    assert status == 400, payload


def test_completed_newest_exchange_in_both_arms_is_accepted(env, monkeypatch):
    source = _source()
    stale = copy.deepcopy(source)
    _park_stale_load(monkeypatch, source, stale)

    status, payload = _post(source.session_id, env)

    assert status == 200, payload
    new_sid = payload["session"]["session_id"]
    fresh = _cold(new_sid)
    assert any("latest answer" == str(m.get("content")) for m in fresh.context_messages if isinstance(m, dict))


# ── 3. the copied context comes from the same snapshot ─────────────────────
def test_copied_context_comes_from_the_owned_snapshot(env, monkeypatch):
    source = _source()
    stale = copy.deepcopy(source)
    canonical_ctx = [{"role": "assistant", "content": "[context compaction] CANONICAL summary.", "_ts": 99.5}]
    stale_ctx = [{"role": "assistant", "content": "[context compaction] STALE summary.", "_ts": 99.5}]
    source.context_messages = copy.deepcopy(canonical_ctx)
    stale.context_messages = copy.deepcopy(stale_ctx)
    _park_stale_load(monkeypatch, source, stale)

    status, payload = _post(source.session_id, env)

    assert status == 200, payload
    new_sid = payload["session"]["session_id"]
    fresh = _cold(new_sid)
    dumped = json.dumps(fresh.context_messages)
    assert "CANONICAL summary." in dumped
    assert "STALE summary." not in dumped


# ── 4. production-shaped compression anchor vs the repeat guard ────────────
def test_repeat_handoff_with_production_compression_anchor_is_refused(env):
    source = _source()
    source.compression_anchor_message_key = dict(PRODUCTION_ANCHOR)
    source.save()

    status, payload = _post(source.session_id, env)
    assert status == 200, payload
    new_sid = payload["session"]["session_id"]

    _cold(new_sid)
    status2, payload2 = _post(new_sid, env)

    assert status2 == 400, payload2


def test_repeat_handoff_is_allowed_after_a_new_compression(env):
    source = _source()
    source.compression_anchor_message_key = dict(PRODUCTION_ANCHOR)
    source.save()

    status, payload = _post(source.session_id, env)
    assert status == 200, payload
    new_sid = payload["session"]["session_id"]

    child = _cold(new_sid)
    child.context_messages = list(child.context_messages) + [
        {"role": "assistant", "content": "[context compaction] Second compression in the handoff session.", "_ts": 200.25},
    ]
    child.compression_anchor_message_key = {
        "role": "assistant", "ts": 200.25, "text": "Second compression", "attachments": 0,
    }
    child.messages = list(child.messages) + [
        {"role": "user", "content": "follow-up question", "timestamp": 201.0},
        {"role": "assistant", "content": "follow-up answer", "timestamp": 202.0},
    ]
    child.save()
    models.SESSIONS.clear()

    status2, payload2 = _post(new_sid, env)

    assert status2 == 200, payload2


def test_first_handoff_from_a_production_shaped_source_is_accepted(env):
    source = _source()
    source.compression_anchor_message_key = dict(PRODUCTION_ANCHOR)
    source.save()

    status, payload = _post(source.session_id, env)

    assert status == 200, payload
