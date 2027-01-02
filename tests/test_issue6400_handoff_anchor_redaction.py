"""Spec for the #6400 maintainer review of 2026-12-13 (#6382 fresh-session handoff).

Three defects on the create response / metadata projection:

1. ``_session_compression_marker_key()`` returns the raw marker payload
   (``role:ts:content``), so the hidden compression summary prose is persisted in
   ``handoff_consumed_anchor`` and emitted by ``Session.compact()`` (which feeds
   ``_index.json`` and metadata responses). The fix hashes the canonical payload
   with SHA-256 so both sides still derive the same opaque digest, and omits
   ``handoff_consumed_anchor`` from ``Session.compact()`` while keeping it in
   ``METADATA_FIELDS`` for server-side eligibility.
2. ``_handle_session_handoff`` returns ``s.compact() | {"messages": ...}``
   directly, bypassing ``public_session_projection``.
3. ``Session.__init__`` leaves ``handoff_consumed_anchor=""`` as ``""`` instead
   of normalizing it to ``None``.

Every defect is paired with a control that must behave identically before and after.
"""
import copy
import hashlib
import json

import pytest

import api.models as models
from api import routes
from api.models import Session, new_session


SUMMARY = "[context compaction] CONFIDENTIAL-SUMMARY-PROSE-6382"
COMPRESSED = [
    {"role": "assistant", "content": SUMMARY, "_ts": 99.5},
    {"role": "user", "content": "What is the capital of France?", "timestamp": 100.0},
    {"role": "assistant", "content": "The capital of France is Paris.", "timestamp": 101.0},
]
MESSAGES = [
    {"role": "user", "content": "latest question", "timestamp": 92.0},
    {"role": "assistant", "content": "latest answer", "timestamp": 93.0},
]
EXPECTED_ANCHOR = hashlib.sha256(f"assistant:99.5:{SUMMARY}".encode("utf-8")).hexdigest()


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


def _source():
    s = new_session()
    s.context_messages = copy.deepcopy(COMPRESSED)
    s.messages = copy.deepcopy(MESSAGES)
    s.save()
    return s


def _post(sid, caps):
    routes._handle_session_handoff(object(), {"session_id": sid})
    return caps.get("status"), caps.get("payload") or {}


def _cold(sid):
    models.SESSIONS.clear()
    return Session.load(sid)


# ── 1. persisted anchor is an opaque SHA-256 digest ─────────────────────────
def test_persisted_anchor_is_sha256_digest_not_summary_text(env):
    source = _source()

    status, payload = _post(source.session_id, env)
    assert status == 200, payload

    child = _cold(payload["session"]["session_id"])
    anchor = child.handoff_consumed_anchor
    assert anchor == EXPECTED_ANCHOR
    assert "CONFIDENTIAL-SUMMARY-PROSE-6382" not in str(anchor)


def test_compact_response_and_index_omit_anchor_but_sidecar_keeps_it(env):
    source = _source()

    status, payload = _post(source.session_id, env)
    assert status == 200, payload

    resp = payload["session"]
    assert "handoff_consumed_anchor" not in resp
    assert "CONFIDENTIAL-SUMMARY-PROSE-6382" not in json.dumps(resp)

    child = _cold(resp["session_id"])
    compact = child.compact()
    assert "handoff_consumed_anchor" not in compact
    assert "CONFIDENTIAL-SUMMARY-PROSE-6382" not in json.dumps(compact)
    # Control: sibling provenance metadata stays in the public projection.
    assert compact.get("handoff_source_session_id") == source.session_id

    index_text = (models.SESSION_DIR / "_index.json").read_text(encoding="utf-8")
    assert "handoff_consumed_anchor" not in index_text
    assert "CONFIDENTIAL-SUMMARY-PROSE-6382" not in index_text

    # Kept on disk for server-side eligibility checks.
    raw = json.loads((models.SESSION_DIR / f"{child.session_id}.json").read_text(encoding="utf-8"))
    assert raw.get("handoff_consumed_anchor") == EXPECTED_ANCHOR


# ── 2. create response goes through public_session_projection ───────────────
def test_handoff_response_passes_through_public_session_projection(env, monkeypatch):
    calls = []

    def _spy(d):
        calls.append(d)
        out = dict(d)
        out["__projected_marker__"] = True
        return out

    monkeypatch.setattr(routes, "public_session_projection", _spy)
    source = _source()

    status, payload = _post(source.session_id, env)
    assert status == 200, payload
    assert calls, "handoff create response bypassed public_session_projection"
    assert payload["session"].get("__projected_marker__") is True
    # Control: the rest of the response contract is intact.
    assert payload["session"]["session_id"]
    assert payload["handoff_source"] == source.session_id
    assert payload["handoff_compressed"] is True


# ── 3. repeat guard survives cold reload after the digest change ────────────
def test_repeat_handoff_refusal_and_recompression_allowance_after_cold_reload(env):
    source = _source()
    status, payload = _post(source.session_id, env)
    assert status == 200, payload
    child_sid = payload["session"]["session_id"]

    _cold(child_sid)
    status2, payload2 = _post(child_sid, env)
    assert status2 == 400, payload2

    child = _cold(child_sid)
    child.context_messages = list(child.context_messages) + [
        {"role": "assistant", "content": "[context compaction] Second compression.", "_ts": 200.25},
    ]
    child.messages = list(child.messages) + [
        {"role": "user", "content": "follow-up question", "timestamp": 201.0},
        {"role": "assistant", "content": "follow-up answer", "timestamp": 202.0},
    ]
    child.save()
    models.SESSIONS.clear()

    status3, payload3 = _post(child_sid, env)
    assert status3 == 200, payload3


# ── 4. anchor normalization ─────────────────────────────────────────────────
def test_empty_and_blank_anchor_normalize_to_none(env):
    assert Session(title="empty", handoff_consumed_anchor="").handoff_consumed_anchor is None
    assert Session(title="blank", handoff_consumed_anchor="   ").handoff_consumed_anchor is None
    # Control: a real anchor is preserved (trimmed).
    assert Session(title="keep", handoff_consumed_anchor=" abc ").handoff_consumed_anchor == "abc"
