"""#6310 residual — the synchronous chat route must apply the identity dedup.

Maintainer residual boundary (nesquena-hermes 2026-10-27, on issue #6310):

    The synchronous route still assigns IDs before replay dedup, and its
    deduplicated context assignment is subsequently replaced by
    ``_next_context_messages``. Those are source-traced boundaries that
    need route-level acceptance tests... Verify one retained ownership set
    across model context and display, both stale-user repair paths, a
    subsequent settlement, and streaming plus synchronous chat before
    treating the whole issue as resolved.

Root cause on current master: ``api/routes.py`` computes the identity dedup
(``_deduplicate_context_messages`` — the stable-id ownership repair shipped
in #8519) at the synchronous settle, but the assignment is overwritten a
few lines later by the raw ``_next_context_messages``. The streaming settle
(``api/streaming.py``) applies the same dedup as its final persistence
step; the synchronous route never does. A previous context that carries a
duplicate pair — same-id replay pollution, or id-less legacy rows —
therefore persists the duplicate into ``context_messages``: the display
merge collapses it, so the model-facing context diverges from the visible
transcript and the model is sent the repeated rows again.

Each test drives a REAL synchronous ``POST /api/chat`` against
``server.Handler`` on an ephemeral port and, as the parity oracle, the REAL
streaming worker, followed by a cold ``models.Session.load``. Only
inference is substituted: the fake Agent echoes the sent history verbatim
(the standard replay shape) and appends the new exchange.

Maintainer acceptance slice (nesquena-hermes 2026-10-31, on issue #6310):

    cover both stale-user repair paths through a subsequent settlement and
    cold reload, checking that model context and display retain the same
    stable current-row identity and chronological order.

The August-14 contract this closes:

    Both boundary and full-prefix stale-user repair paths must retain the
    result-owned row (or propagate one shared ID explicitly). A deep-copied
    repaired row can otherwise persist with ``id=None`` in context while
    display gets an integer ID.

Two Agent-return shapes drive the two repair paths over the real
synchronous route, each followed by a cold reload and a SECOND real
``POST /api/chat`` (the subsequent settlement): the boundary shape (the
Agent's role-sequence repair folds the prior user tail INTO the current
row, so the merged row sits at the previous-context boundary) and the
full-prefix shape (the whole projection echoed, the merged row appended
after it). A clean-history control proves the assertions discriminate the
pollution instead of over-firing.
"""

from __future__ import annotations

import copy
import http.client
import json
import sys
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _agent_class(sid, answer):
    """Fake Agent whose only substitution is inference.

    ``run_conversation`` echoes the sent conversation history verbatim
    (the standard replay shape the installed Agent produces) and appends
    the freshly submitted prompt plus its reply on top.
    """

    class FakeAgent:
        def __init__(self, **_kwargs):
            self.session_id = sid
            self.platform = "webui"
            self.model = "test-model"
            self.context_compressor = None
            self.ephemeral_system_prompt = None

        def run_conversation(
            self,
            user_message=None,
            conversation_history=None,
            persist_user_message=None,
            **_kwargs,
        ):
            prompt = persist_user_message if persist_user_message is not None else user_message
            msgs = [dict(r) for r in (conversation_history or []) if isinstance(r, dict)]
            msgs.append({"role": "user", "content": prompt})
            msgs.append({"role": "assistant", "content": answer})
            return {
                "messages": msgs,
                "final_response": answer,
                "completed": True,
                "current_turn_user_idx": len(msgs) - 2,
                "turn_id": "i6310-sync-turn",
            }

    return FakeAgent


def _state_patches(tmp_path, monkeypatch):
    from api import config as config_mod
    from api import models, routes

    state_dir = tmp_path / "state"
    session_dir = state_dir / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(routes, "get_session", models.get_session)
    monkeypatch.setattr(routes, "title_from", models.title_from)
    monkeypatch.setattr(
        config_mod, "get_config", lambda: {"model": "test-model", "provider": "test-provider"}
    )
    monkeypatch.setattr(
        routes, "get_config", lambda: {"model": "test-model", "provider": "test-provider"}
    )
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda value, **_kw: tmp_path)
    monkeypatch.setattr(routes, "load_settings", lambda: {})
    monkeypatch.setattr(routes, "_resolve_cli_toolsets", lambda: [])
    monkeypatch.setattr(config_mod, "_resolve_cli_toolsets", lambda *a, **k: [])


def _new_session(tmp_path, sid, history):
    from api import models

    session = models.Session(
        session_id=sid,
        workspace=str(tmp_path),
        messages=list(history),
        context_messages=list(history),
        model="test-model",
        model_provider="test-provider",
    )
    session.save(touch_updated_at=False)
    return session


def _contents(rows):
    return [r.get("content") for r in rows if isinstance(r, dict)]


def _sync_http_send(
    tmp_path,
    monkeypatch,
    sid,
    history,
    prompt,
    answer,
    reseed=True,
    agent_factory=None,
):
    """One real synchronous ``POST /api/chat``; returns the cold-reloaded session.

    ``reseed=False`` keeps whatever the previous request persisted for ``sid``
    on disk and sends a follow-up into it — the cold-load shape, where the
    previous turn's persisted result is this turn's input. ``agent_factory``
    substitutes a different inference seam (same signature as
    ``_agent_class``); the default echoes the sent history verbatim.
    """
    import server as server_mod
    from api import models

    _state_patches(tmp_path, monkeypatch)
    monkeypatch.setitem(
        sys.modules,
        "run_agent",
        SimpleNamespace(AIAgent=(agent_factory or _agent_class)(sid, answer)),
    )
    if reseed:
        _new_session(tmp_path, sid, history)
    else:
        # Force the follow-up to start from the DISK state the previous request
        # persisted, not an in-memory session object cached by this process.
        models.SESSIONS.pop(sid, None)
        assert models.Session.load(sid) is not None, (
            f"a cold follow-up needs the session {sid!r} persisted on disk"
        )

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server_mod.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=60)
        body = json.dumps(
            {"session_id": sid, "message": prompt, "workspace": str(tmp_path)}
        ).encode()
        conn.request("POST", "/api/chat", body=body, headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        payload = response.read()
        status = response.status
        conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert status == 200, payload
    return models.Session.load(sid)


def _worker_send(tmp_path, monkeypatch, sid, history, prompt, answer):
    """One real ``_run_agent_streaming`` send; returns the cold-reloaded session."""
    import queue
    from api import config as config_mod
    from api import models, profiles, routes, streaming

    state_dir = tmp_path / "state"
    session_dir = state_dir / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(config_mod, "get_config", lambda: {})
    monkeypatch.setattr(streaming, "get_config", lambda: {})
    monkeypatch.setattr(config_mod, "_resolve_cli_toolsets", lambda *a, **k: [])
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(streaming, "_build_session_db_for_stream", lambda _: None)
    monkeypatch.setattr(streaming, "resolve_model_provider", lambda *a, **k: ("test-model", None, None))
    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: _agent_class(sid, answer))

    session = _new_session(tmp_path, sid, history)
    config_mod.SESSION_AGENT_CACHE.clear()
    models.SESSIONS[sid] = session
    stream = sid + "-send"
    routes._prepare_chat_start_session_for_stream(
        session,
        msg=prompt,
        attachments=[],
        workspace=str(tmp_path),
        model="test-model",
        model_provider=None,
        stream_id=stream,
        started_at=10.0,
    )
    config_mod.STREAMS[stream] = queue.Queue()
    streaming._run_agent_streaming(sid, prompt, "test-model", str(tmp_path), stream, [])
    return models.Session.load(sid)


_CLEAN_HISTORY = [
    {"role": "user", "content": "Q1", "timestamp": 1.0, "id": 1},
    {"role": "assistant", "content": "A1", "timestamp": 2.0, "id": 2},
]

# A previous context carrying a duplicate pair. ``same-id`` models replay
# pollution that persisted an already-owned row twice under one durable id;
# ``idless`` models legacy/imported rows that never carried an id at all.
_DUPLICATE_HISTORIES = {
    "same-id": _CLEAN_HISTORY
    + [
        {"role": "user", "content": "Q1", "timestamp": 1.0, "id": 1},
        {"role": "assistant", "content": "A1", "timestamp": 2.0, "id": 2},
    ],
    "idless": _CLEAN_HISTORY
    + [
        {"role": "user", "content": "Q1", "timestamp": 1.0},
        {"role": "assistant", "content": "A1", "timestamp": 2.0},
    ],
}


@pytest.mark.parametrize("kind", ["same-id", "idless"])
def test_sync_chat_collapses_previous_context_duplicate_pair(tmp_path, monkeypatch, kind):
    """A duplicate pair in the previous context must not reach the model.

    The synchronous settle's identity dedup (``_deduplicate_context_messages``)
    is overwritten by the raw ``_next_context_messages`` on current master, so
    the pair survives into ``context_messages`` while the display merge
    collapses it — the model-facing context then diverges from the visible
    transcript and repeats rows the user already saw answered.
    """
    reloaded = _sync_http_send(
        tmp_path, monkeypatch, f"i6310-{kind}-sync", _DUPLICATE_HISTORIES[kind], "Q2", "A2"
    )
    assert reloaded is not None
    context_contents = _contents(reloaded.context_messages)
    assert context_contents.count("Q1") == 1, (
        f"the same-id/id-less duplicate Q1 must be collapsed out of the "
        f"synchronous model context; got {context_contents}"
    )
    assert context_contents.count("A1") == 1, (
        f"the same-id/id-less duplicate A1 must be collapsed out of the "
        f"synchronous model context; got {context_contents}"
    )
    # The retained row keeps its durable id.
    kept_q1 = [
        r for r in reloaded.context_messages if isinstance(r, dict) and r.get("content") == "Q1"
    ]
    assert kept_q1 and kept_q1[0].get("id") == 1, (
        f"the retained Q1 must keep its durable id; got {kept_q1}"
    )


def test_sync_chat_context_agrees_with_display_on_same_id_pair(tmp_path, monkeypatch):
    """One retained ownership set for the same-id pair.

    The display merge collapses a same-id pair by durable-id matching, so the
    model-facing context must report exactly the same occurrence set as the
    visible transcript after the settle (maintainer residual 2026-10-27:
    'Verify one retained ownership set across model context and display').
    The id-less pair is deliberately excluded here: the display merge's
    matching contract keeps rows without a durable id, which is a separate
    surface from the model-context residual this repair addresses.
    """
    reloaded = _sync_http_send(
        tmp_path, monkeypatch, "i6310-own-sync", _DUPLICATE_HISTORIES["same-id"], "Q2", "A2"
    )
    assert reloaded is not None
    context_contents = _contents(reloaded.context_messages)
    display_contents = _contents(reloaded.messages)
    assert context_contents == display_contents, (
        "context and display must report the same ownership set after the "
        f"synchronous settle; context={context_contents} display={display_contents}"
    )


def test_sync_chat_context_matches_streaming_settle(tmp_path, monkeypatch):
    """Parity oracle: the synchronous route must land the same retained set
    as the streaming settle for the same input.

    The streaming worker applies the identity dedup as its final persistence
    step; the synchronous route must not diverge from it (maintainer residual
    2026-10-27: 'streaming plus synchronous chat').
    """
    history = _DUPLICATE_HISTORIES["same-id"]
    sync_reloaded = _sync_http_send(
        tmp_path, monkeypatch, "i6310-parity-sync", history, "Q2", "A2"
    )
    stream_reloaded = _worker_send(
        tmp_path, monkeypatch, "i6310-parity-stream", history, "Q2", "A2"
    )
    assert sync_reloaded is not None and stream_reloaded is not None
    sync_contents = _contents(sync_reloaded.context_messages)
    stream_contents = _contents(stream_reloaded.context_messages)
    assert sync_contents == stream_contents, (
        "the synchronous route and the streaming settle must retain the same "
        f"ownership set; sync={sync_contents} stream={stream_contents}"
    )


def test_clean_history_still_settles_unchanged(tmp_path, monkeypatch):
    """Positive control: a duplicate-free previous context is untouched.

    The identity dedup must not collapse the legitimate current exchange or
    reorder anything on a clean history — proving the new assertions
    discriminate the duplicate case instead of over-collapsing.
    """
    reloaded = _sync_http_send(
        tmp_path, monkeypatch, "i6310-clean-sync", _CLEAN_HISTORY, "Q2", "A2"
    )
    assert reloaded is not None
    assert _contents(reloaded.context_messages) == ["Q1", "A1", "Q2", "A2"], (
        f"a clean history must settle unchanged; got {_contents(reloaded.context_messages)}"
    )


def _install_multimodal_current_turn_agent(monkeypatch, sid, answer="A2"):
    """Substitute the fake Agent so the CURRENT user row is multimodal.

    The image part rides only on the Agent's returned row (the HTTP fixture
    submits a text-only prompt) — exactly the shape the #8574 review probes:
    the sync image path must keep durable ownership of that row while the
    identity dedup shortens the historical prefix.
    """
    original_setitem = monkeypatch.setitem

    def setitem(mapping, key, value):
        if mapping is sys.modules and key == "run_agent":
            parent = _agent_class(sid, answer)

            class MultimodalCurrentTurnAgent(parent):
                def run_conversation(self, **kwargs):
                    result = super().run_conversation(**kwargs)
                    result["messages"][-2]["content"] = [
                        {"type": "text", "text": kwargs["persist_user_message"]},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                    ]
                    return result

            value = SimpleNamespace(AIAgent=MultimodalCurrentTurnAgent)
        return original_setitem(mapping, key, value)

    monkeypatch.setattr(monkeypatch, "setitem", setitem)


def _image_user_rows(rows):
    return [
        r
        for r in rows or []
        if isinstance(r, dict)
        and r.get("role") == "user"
        and isinstance(r.get("content"), list)
        and any(
            isinstance(part, dict)
            and part.get("type") in {"image", "image_url", "input_image"}
            for part in r["content"]
        )
    ]


@pytest.mark.parametrize("polluted", [False, True])
def test_current_image_row_owns_turn_after_dedup(tmp_path, monkeypatch, polluted):
    """#8574 review (nesquena-hermes 2026-10-28): a multimodal current user
    row must survive the shrinking identity dedup with durable ownership.

    The sync image path mints a turn token, but before this repair the
    retained image row carried it only after ``_settle_current_turn_boundary``
    ran. When the identity dedup shortens the historical prefix (same-id
    replay pair removed), the authority's ``current_turn_user_idx`` no longer
    addresses the current row on the reduced list; the settle then
    materializes a SECOND plain-text copy of the prompt at the front while
    the original image row stays un-stamped — the current prompt is
    duplicated, moved before old history, and its ownership differs between
    display and model context.

    Repair (mirroring the streaming path's pre/post-dedup settlement in
    ``_settle_result_messages``): stamp the token onto the retained result
    row while the checkpoint index still addresses the original Agent
    result, so the token survives the shrinking dedup and the final settle
    locates the current row by token/retained-row authority. The
    empty-result fallback and the call-scoped protected rows stay intact.
    """
    sid = f"i8574-image-{'dup' if polluted else 'clean'}"
    _install_multimodal_current_turn_agent(monkeypatch, sid)
    history = _DUPLICATE_HISTORIES["same-id"] if polluted else _CLEAN_HISTORY
    reloaded = _sync_http_send(
        tmp_path, monkeypatch, sid, copy.deepcopy(history), "Q2", "A2"
    )
    assert reloaded is not None
    context = reloaded.context_messages
    display = reloaded.messages

    # --- model context: one multimodal current row, no plain-text echo ---
    plain_q2 = [
        r
        for r in context
        if isinstance(r, dict) and r.get("role") == "user" and r.get("content") == "Q2"
    ]
    assert not plain_q2, (
        "the settle must not materialize a second plain-text copy of the "
        "current prompt when the identity dedup shortens the historical "
        f"prefix; got {_contents(context)}"
    )
    image_rows = _image_user_rows(context)
    assert len(image_rows) == 1, (
        f"exactly one retained image user row must survive the dedup; "
        f"got {_contents(context)}"
    )
    current = image_rows[0]
    assert current.get("_active_turn_token"), (
        f"the retained image row must carry the active-turn token; got {current}"
    )
    assert type(current.get("id")) is int, (
        f"the retained image row must keep a valid stable id; got {current}"
    )
    assert context[2] is current and context[0]["content"] == "Q1", (
        f"the current row must stay after the retained history, not at the "
        f"front; got {_contents(context)}"
    )
    assert context[-1]["content"] == "A2", (
        f"the assistant reply must close the context; got {_contents(context)}"
    )
    if polluted:
        assert _contents(context).count("Q1") == 1 and _contents(context).count("A1") == 1, (
            f"the replayed duplicate pair must still be collapsed; "
            f"got {_contents(context)}"
        )

    # --- display: the normal exchange, with the SAME current-row ownership ---
    assert _contents(display) == ["Q1", "A1", "Q2", "A2"], (
        f"the display must show the normal Q1/A1/Q2/A2 exchange; "
        f"got {_contents(display)}"
    )
    display_current = [
        r
        for r in display
        if isinstance(r, dict)
        and r.get("role") == "user"
        and r.get("_active_turn_token") == current["_active_turn_token"]
    ]
    assert len(display_current) == 1, (
        "the display must carry exactly one current-turn row; "
        f"got {_contents(display)}"
    )
    assert display_current[0].get("id") == current["id"], (
        "display and model context must agree on the current row's stable "
        f"id; display={display_current[0].get('id')} "
        f"context={current.get('id')}"
    )


# ── #8574 gate certification RED, finding 1 ────────────────────────────
#
# Two committed turns that repeat the SAME prompt verbatim inside one
# timestamp bucket, each with its own durable id and its own active-turn
# token, and identical source/attachments (``_ts`` absent). The gate
# reproduced over real ``POST /api/chat`` + cold ``Session.load()``:
#
#   candidate cold model context starts with IDs 3, 2, 4, 5
#       — owner 1 is deleted and owner 3 moves before the first answer;
#   master (no persisted dedup) preserves 1, 2, 3, 4;
#   the display transcript retains BOTH owners on both trees.
#
# The token-bearing-user branch of ``_deduplicate_context_messages``
# replaced the earlier exact-key match BEFORE any distinct-durable-id check,
# so the second turn's row overwrote the first turn's row in place.
_DISTINCT_OWNER_HISTORY = [
    {
        "role": "user",
        "content": "higher",
        "timestamp": 100.0,
        "id": 1,
        "_source": "webui",
        "_active_turn_token": "s1:100",
    },
    {"role": "assistant", "content": "guess 50", "timestamp": 101.0, "id": 2},
    {
        "role": "user",
        "content": "higher",
        "timestamp": 100.0,
        "id": 3,
        "_source": "webui",
        "_active_turn_token": "s2:100",
    },
    {"role": "assistant", "content": "guess 75", "timestamp": 103.0, "id": 4},
]


def test_sync_chat_preserves_distinct_durable_user_owners(tmp_path, monkeypatch):
    """#8574 gate finding 1: distinct durable owners survive the persisted dedup.

    The synchronous settle now persists
    ``_deduplicate_context_messages``' reduced list. Its token-bearing-user
    branch replaced an earlier exact-key match (identical content, timestamp,
    source and attachments) before checking distinct ids or turn tokens, so
    the second committed turn's row overwrote the first turn's row: the
    model-facing context lost owner 1 and reordered owner 3 ahead of the
    first answer, while the visible transcript still showed both.

    Master keeps the raw list (1, 2, 3, 4), so the repair must restore that
    ownership without re-introducing the duplicate-pair collapse this PR
    fixes elsewhere.
    """
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8574-owner-sync",
        copy.deepcopy(_DISTINCT_OWNER_HISTORY),
        "lower",
        "guess 90",
    )
    assert reloaded is not None
    context = reloaded.context_messages
    display = reloaded.messages

    context_user_ids = [
        r.get("id") for r in context if isinstance(r, dict) and r.get("role") == "user"
    ]
    assert context_user_ids == [1, 3, 5], (
        "both independently owned historical user rows must survive the "
        "synchronous identity dedup with their durable ids, followed by the "
        f"new turn; got ids={context_user_ids} contents={_contents(context)}"
    )
    assert _contents(context) == [
        "higher",
        "guess 50",
        "higher",
        "guess 75",
        "lower",
        "guess 90",
    ], (
        "the model context must keep the historical order (owner 1 before its "
        f"answer, owner 3 before its answer); got {_contents(context)}"
    )
    # The display transcript is the ownership oracle: it retains both owners.
    assert _contents(display).count("higher") == 2, (
        "the display must retain both independently owned user rows; got "
        f"{_contents(display)}"
    )
    assert _contents(context).count("higher") == 2, (
        "the model context must agree with the display on how many 'higher' "
        f"turns it carries; got {_contents(context)}"
    )
    kept_tokens = [
        r.get("_active_turn_token")
        for r in context
        if isinstance(r, dict) and r.get("role") == "user" and r.get("content") == "higher"
    ]
    assert kept_tokens == ["s1:100", "s2:100"], (
        "each retained owner must keep its own active-turn token; got "
        f"{kept_tokens}"
    )


# ── #8574 gate certification RED, finding 2 ────────────────────────────
#
# Polluted same-id history, an Agent result that rewrites the first
# historical answer and returns a multimodal current user row. The
# fail-closed projection keeps the raw previous context; the persisted
# shrinking dedup then ran BEFORE boundary settlement, so the settle placed
# the current row from a stale ``current_turn_user_idx``:
#
#   candidate cold context = [Q2, Q1, A1]  (historical first row lost);
#   master retains          [Q1, A1, Q1, A1, Q2].
_POLLUTED_SAME_ID_HISTORY = [
    {"role": "user", "content": "Q1", "timestamp": 1.0, "id": 1},
    {"role": "assistant", "content": "A1", "timestamp": 2.0, "id": 2},
    {"role": "user", "content": "Q1", "timestamp": 1.0, "id": 1},
    {"role": "assistant", "content": "A1", "timestamp": 2.0, "id": 2},
]


def _install_rewriting_multimodal_agent(monkeypatch, sid, answer="A2"):
    """Agent that rewrites the first historical answer and returns an image row.

    Rewriting the first historical answer makes the returned conversation
    diverge from the projection this process sent, so
    ``_dedupe_replayed_context_messages`` fails closed and returns the raw
    previous context — the shape the #8574 gate used for its settlement
    ordering finding. The current user row stays multimodal so the sync image
    path mints a turn token, exactly as the gate probe did.
    """
    original_setitem = monkeypatch.setitem

    def setitem(mapping, key, value):
        if mapping is sys.modules and key == "run_agent":
            parent = _agent_class(sid, answer)

            class RewritingMultimodalAgent(parent):
                def run_conversation(self, **kwargs):
                    result = super().run_conversation(**kwargs)
                    msgs = result["messages"]
                    msgs[1]["content"] = "A1-rewritten"
                    msgs[-2]["content"] = [
                        {"type": "text", "text": kwargs["persist_user_message"]},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                    ]
                    return result

            value = SimpleNamespace(AIAgent=RewritingMultimodalAgent)
        return original_setitem(mapping, key, value)

    monkeypatch.setattr(monkeypatch, "setitem", setitem)


def test_sync_chat_settles_boundary_before_shrinking_dedup(tmp_path, monkeypatch):
    """#8574 gate finding 2: settle before AND after the shrinking dedup.

    The streaming settle (``_settle_result_messages``) runs
    ``_settle_current_turn_boundary`` on the replayed context BEFORE the
    identity dedup shrinks it and again AFTER. The synchronous route settled
    only once, after the shrink, so the authority's
    ``current_turn_user_idx`` (an index into the pre-shrink list) addressed
    the wrong slot and the current turn was materialized at the FRONT of the
    reduced history: the model context began with the new prompt and the
    historical first row was pushed behind it.

    Master (no persisted dedup) keeps [Q1, A1, Q1, A1, Q2]; the repaired
    candidate must keep the historical first row at the front too.
    """
    _install_rewriting_multimodal_agent(monkeypatch, "i8574-settle-sync")
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8574-settle-sync",
        copy.deepcopy(_POLLUTED_SAME_ID_HISTORY),
        "Q2",
        "A2",
    )
    assert reloaded is not None
    context = reloaded.context_messages
    contents = _contents(context)

    first = context[0]
    assert isinstance(first, dict) and first.get("role") == "user", (
        f"the first model-context row must be a historical user row; got {contents}"
    )
    assert first.get("content") == "Q1", (
        "the historical first row must survive at the front of the model "
        f"context after a fail-closed projection; got {contents}"
    )
    assert contents.count("Q2") == 1, (
        "the current prompt must be retained exactly once; got "
        f"{contents}"
    )
    assert context[-1] is not None and context[-1].get("content") == "Q2", (
        "the current turn must be settled at the tail of the retained "
        f"history, not spliced in front of it; got {contents}"
    )
    current = context[-1]
    assert current.get("_active_turn_token"), (
        "the settled current row must keep the active-turn token minted for "
        f"the image row; got {current}"
    )
    assert contents.count("Q1") == 1, (
        "the replayed same-id duplicate pair must still be collapsed out of "
        f"the model context; got {contents}"
    )


def test_streaming_worker_preserves_distinct_durable_user_owners(tmp_path, monkeypatch):
    """The shared helper fix must hold on the streaming settle too.

    ``_deduplicate_context_messages`` is one helper used by both paths; the
    gate noted the weakness already existed in streaming. Drive the REAL
    streaming worker with the same distinct-owner history and cold-reload.
    """
    stream_reloaded = _worker_send(
        tmp_path,
        monkeypatch,
        "i8574-owner-stream",
        copy.deepcopy(_DISTINCT_OWNER_HISTORY),
        "lower",
        "guess 90",
    )
    assert stream_reloaded is not None
    stream_user_ids = [
        r.get("id")
        for r in stream_reloaded.context_messages
        if isinstance(r, dict) and r.get("role") == "user"
    ]
    assert stream_user_ids == [1, 3, 5], (
        "the streaming settle must retain both independently owned user rows "
        f"with their durable ids; got ids={stream_user_ids} "
        f"contents={_contents(stream_reloaded.context_messages)}"
    )


# ── unit pins for the token-branch replacement semantics ───────────────
#
# The repair must not over-correct: a token-bearing row that is a mere
# replay of an already-retained row (same durable id, or a prior row with no
# durable id at all) must STILL supersede it. These shapes are what the
# token branch existed for.


def test_dedup_token_branch_keeps_distinct_durable_owners():
    """Unit pin for gate finding 1 at the helper boundary."""
    from api.streaming import _deduplicate_context_messages

    out = _deduplicate_context_messages(copy.deepcopy(_DISTINCT_OWNER_HISTORY))
    assert _contents(out) == ["higher", "guess 50", "higher", "guess 75"], (
        "two token-bearing user rows with distinct durable ids are "
        f"independently owned turns and must both survive; got {_contents(out)}"
    )
    assert [r.get("id") for r in out if r.get("role") == "user"] == [1, 3], (
        "each independently owned user row must keep its own durable id; got "
        f"{[r.get('id') for r in out if r.get('role') == 'user']}"
    )


def test_dedup_token_branch_still_replaces_a_matching_id_replay():
    """The token holder still supersedes a replay that shares its durable id."""
    from api.streaming import _deduplicate_context_messages

    rows = [
        {
            "role": "user",
            "content": "same prompt",
            "timestamp": 5.0,
            "id": 7,
            "_source": "webui",
            "_active_turn_token": "s1:5",
        },
        {"role": "assistant", "content": "first answer", "timestamp": 6.0, "id": 8},
        {
            "role": "user",
            "content": "same prompt",
            "timestamp": 5.0,
            "id": 7,
            "_source": "webui",
            "_active_turn_token": "s2:5",
        },
    ]
    out = _deduplicate_context_messages(rows)
    assert _contents(out) == ["same prompt", "first answer"], (
        "a token-bearing replay of the SAME durable id must still replace the "
        f"earlier row rather than duplicate it; got {_contents(out)}"
    )
    assert out[0].get("_active_turn_token") == "s2:5", (
        "the replacement row must be the token holder; got "
        f"{out[0].get('_active_turn_token')}"
    )


def test_dedup_token_branch_still_replaces_an_id_less_prior_row():
    """An id-less prior row keeps the legacy collapse (no ownership proof)."""
    from api.streaming import _deduplicate_context_messages

    rows = [
        {
            "role": "user",
            "content": "same prompt",
            "timestamp": 5.0,
            "_source": "webui",
            "_active_turn_token": "s1:5",
        },
        {
            "role": "user",
            "content": "same prompt",
            "timestamp": 5.0,
            "id": 9,
            "_source": "webui",
            "_active_turn_token": "s2:5",
        },
    ]
    out = _deduplicate_context_messages(rows)
    assert _contents(out) == ["same prompt"], (
        "a prior row without a durable id grants no independent ownership, so "
        f"the token holder must still replace it; got {_contents(out)}"
    )
    assert out[0].get("id") == 9 and out[0].get("_active_turn_token") == "s2:5", (
        f"the retained row must be the token holder; got {out[0]}"
    )


# ── #8574 gate certification RED, finding 2 ────────────────────────────
#
# ``user_exact_index`` names only the MOST RECENT same-exact-key owner. With
# two independently owned turns that repeat a prompt verbatim inside one
# timestamp bucket — ``_DISTINCT_OWNER_HISTORY`` (durable ids 1 and 3) — a
# durable REPLAY of the first owner (same id, same timestamp, same
# active-turn token: the shape a recovery/import path leaves behind after the
# second committed turn) was compared against owner 3, judged independently
# owned, and APPENDED. The same durable owner then reached the persisted model
# context twice while the display transcript kept one. A token-bearing
# collision must be resolved against EVERY retained same-key durable owner, so
# this replay collapses into owner 1's own slot.


def _user_ids(rows):
    return [
        r.get("id") for r in rows if isinstance(r, dict) and r.get("role") == "user"
    ]


def _replayed_first_owner_history():
    """``_DISTINCT_OWNER_HISTORY`` plus a durable replay of its first owner."""
    return copy.deepcopy(_DISTINCT_OWNER_HISTORY) + [
        copy.deepcopy(_DISTINCT_OWNER_HISTORY[0])
    ]


def test_dedup_token_branch_collapses_replay_of_the_earlier_owner():
    """Three-occurrence helper case: the replay updates its OWN slot.

    The replayed row is byte-identical to owner 1, so the exact index (which
    owner 3 republished) points at owner 3's slot; the independently-owned
    judgement then lets the replay fall through to the append. It must instead
    find owner 1 among ALL retained same-key owners and update that slot.
    """
    from api.streaming import _deduplicate_context_messages

    out = _deduplicate_context_messages(_replayed_first_owner_history())
    assert _contents(out) == ["higher", "guess 50", "higher", "guess 75"], (
        "a durable replay of an already-retained owner must collapse into that "
        f"owner's own slot, not append a third copy; got {_contents(out)}"
    )
    assert _user_ids(out) == [1, 3], (
        "owner 1 must appear exactly once, in its original slot, with owner 3 "
        f"untouched behind it; got ids={_user_ids(out)}"
    )
    assert out[0].get("_active_turn_token") == "s1:100" and out[0].get("id") == 1, (
        "the collapsed slot must keep its own durable id and active-turn token; "
        f"got {out[0]}"
    )
    assert out[2].get("id") == 3 and out[2].get("_active_turn_token") == "s2:100", (
        "the genuinely distinct owner must keep its own id, token and slot; "
        f"got {out[2]}"
    )


def test_dedup_token_branch_collapses_a_timestamp_shifted_owner_replay():
    """Same collapse when the replay's timestamp moved off the exact index."""
    from api.streaming import _deduplicate_context_messages

    rows = _replayed_first_owner_history()
    rows[-1]["timestamp"] = 250.0
    out = _deduplicate_context_messages(rows)
    assert _user_ids(out) == [1, 3], (
        "a replayed durable owner whose timestamp drifted must still collapse "
        f"into its own slot; got ids={_user_ids(out)} contents={_contents(out)}"
    )
    assert out[0].get("timestamp") == 250.0, (
        "the surviving row must be the newest (token-preferred) replay; got "
        f"{out[0].get('timestamp')}"
    )
    # Control: the same replay WITHOUT a token keeps collapsing on the
    # long-standing stable-id path.
    tokenless = _replayed_first_owner_history()
    tokenless[-1]["timestamp"] = 250.0
    tokenless[-1].pop("_active_turn_token")
    tokenless_out = _deduplicate_context_messages(tokenless)
    assert _user_ids(tokenless_out) == [1, 3], (
        "the tokenless control must keep the legacy collapse; got "
        f"ids={_user_ids(tokenless_out)}"
    )
    assert tokenless_out[0].get("timestamp") == 100.0, (
        "the tokenless replay must be dropped rather than replace its owner; "
        f"got {tokenless_out[0].get('timestamp')}"
    )


def test_dedup_token_branch_still_appends_a_genuinely_new_owner():
    """A token-bearing row matching no retained owner still appends."""
    from api.streaming import _deduplicate_context_messages

    rows = copy.deepcopy(_DISTINCT_OWNER_HISTORY) + [
        {
            "role": "user",
            "content": "higher",
            "timestamp": 100.0,
            "id": 9,
            "_source": "webui",
            "_active_turn_token": "s3:100",
        },
        {"role": "assistant", "content": "guess 110", "timestamp": 104.0, "id": 10},
    ]
    out = _deduplicate_context_messages(rows)
    assert _user_ids(out) == [1, 3, 9], (
        "a third independently owned turn with a distinct durable id must still "
        f"be appended; got ids={_user_ids(out)} contents={_contents(out)}"
    )
    assert _contents(out) == [
        "higher",
        "guess 50",
        "higher",
        "guess 75",
        "higher",
        "guess 110",
    ], f"the appended owner must keep the historical order; got {_contents(out)}"


# ── #8574 review P2: invalidate the superseded slot before rejecting an
#    invalid/idless owner ─────────────────────────────────────────────────
#
# ``_register_retained_owner_slot`` used to return on the incoming row's id
# BEFORE clearing the previous occupant of the slot being republished. The
# documented legacy exact-replacement path (a token-bearing user row with no
# valid ownership id replaces the earlier same-exact-key row) therefore left
# the superseded owner's ``(stable_id, slot)`` pair in the registry: a later
# timestamp-shifted replay of that superseded owner resolved against the
# stale mapping and overwrote the replacement inside ``deduped`` — the
# persisted model context lost the replacement row while the display
# transcript kept it. Boolean, negative, fractional and conflicting-alias
# ids all fail the same ownership check, so they all walked that path.


def _p2_user_row(content, timestamp, token, stable_id=None, **extra):
    """A user row with the given active-turn token and durable id."""
    row = {
        "role": "user",
        "content": content,
        "timestamp": timestamp,
        "_source": "webui",
        "_active_turn_token": token,
    }
    if stable_id is not None:
        row["id"] = stable_id
    row.update(extra)
    return row


# The review's minimal helper schedule: two independently owned turns that
# repeat ``higher`` verbatim inside one timestamp bucket (durable ids 1 and
# 3), an id-less token-bearing replacement of owner 3's row (the documented
# legacy exact-replacement path), then a timestamp-shifted replay of owner 3.
_P2_BASE_HISTORY = [
    _p2_user_row("higher", 100.0, "s1:100", 1),
    {"role": "assistant", "content": "guess 50", "timestamp": 101.0, "id": 2},
    _p2_user_row("higher", 100.0, "s2:100", 3),
    {"role": "assistant", "content": "guess 75", "timestamp": 103.0, "id": 4},
]
_P2_REPLAY_ROW = _p2_user_row("higher", 250.0, "s2:100", 3)

# Every shape that fails ``_stable_message_ownership_id`` reaches the same
# legacy replacement: a missing id, a boolean, a negative int, a non-integer
# float, and an ``id``/``message_id`` alias conflict. ``kept_id`` is what the
# retained replacement row must still carry afterwards.
_P2_INVALID_ID_ROWS = {
    "missing-id": ({"stable_id": None}, None),
    "boolean": ({"stable_id": True}, True),
    "negative": ({"stable_id": -7}, -7),
    "fractional": ({"stable_id": 3.5}, 3.5),
    "conflicting-alias": ({"stable_id": 11, "message_id": 12}, 11),
}


def _p2_schedule(replacement_kwargs):
    """The review's 4-step schedule with the given invalid-id replacement."""
    return copy.deepcopy(_P2_BASE_HISTORY) + [
        _p2_user_row("higher", 100.0, "s3:100", **replacement_kwargs),
        {"role": "assistant", "content": "guess 100", "timestamp": 105.0, "id": 6},
        copy.deepcopy(_P2_REPLAY_ROW),
    ]


def _sole_owner_history(replacement_row):
    """One durable owner (id 1 / ``s1:100``) followed by the given user row."""
    return [
        _p2_user_row("higher", 100.0, "s1:100", 1),
        {"role": "assistant", "content": "guess 50", "timestamp": 101.0, "id": 2},
        replacement_row,
        {"role": "assistant", "content": "guess 75", "timestamp": 103.0, "id": 4},
    ]


def test_dedup_sole_owner_keeps_the_takeover_of_its_own_id_less_replay():
    """An id-less replay of the occupant's own turn is that same turn.

    It carries the occupant's turn token, so it is NOT a distinct occurrence:
    the legacy in-place takeover stays and the turn never appears twice in the
    model context. (Boundary of the #8574 cold-follow-up retention guard.)
    """
    from api.streaming import _deduplicate_context_messages

    out = _deduplicate_context_messages(
        _sole_owner_history(_p2_user_row("higher", 100.0, "s1:100"))
    )
    assert _contents(out) == ["higher", "guess 50", "guess 75"], (
        f"an id-less replay carrying the occupant's own token must stay one "
        f"turn; got {_contents(out)}"
    )
    assert _user_ids(out) == [None], f"got ids={_user_ids(out)}"
    assert out[0].get("_active_turn_token") == "s1:100"


def test_dedup_sole_owner_keeps_the_takeover_of_its_own_invalid_id_replay():
    """The same boundary for an invalid (boolean) id carrying the same token."""
    from api.streaming import _deduplicate_context_messages

    out = _deduplicate_context_messages(
        _sole_owner_history(_p2_user_row("higher", 100.0, "s1:100", True))
    )
    assert _contents(out) == ["higher", "guess 50", "guess 75"], (
        f"an invalid-id replay carrying the occupant's own token must stay one "
        f"turn; got {_contents(out)}"
    )
    assert _user_ids(out) == [True], f"got ids={_user_ids(out)}"


@pytest.mark.parametrize(
    "replacement", [
        _p2_user_row("higher", 100.0, "s3:100"),
        _p2_user_row("higher", 100.0, "s3:100", True),
    ],
    ids=["id-less", "boolean-id"],
)
def test_dedup_sole_owner_survives_an_id_less_row_of_another_turn(replacement):
    """A different turn's id-less row must not delete the key's only owner.

    This is the helper-level shape of the maintainer's cold-follow-up loss
    (#8574 review, nesquena-hermes 2026-11-29): historical owner 1 / ``s1:100``
    was the exact key's ONLY durable owner and the legacy replacement removed
    it. A row carrying a DIFFERENT turn token is its own occurrence, so both
    survive.
    """
    from api.streaming import _deduplicate_context_messages

    out = _deduplicate_context_messages(_sole_owner_history(replacement))
    user_rows = [r for r in out if isinstance(r, dict) and r.get("role") == "user"]
    assert [(r.get("id"), r.get("_active_turn_token")) for r in user_rows] == [
        (1, "s1:100"),
        (replacement.get("id"), "s3:100"),
    ], f"got ids={_user_ids(out)}"
    assert _contents(out) == ["higher", "guess 50", "higher", "guess 75"], (
        f"got {_contents(out)}"
    )


def test_dedup_token_branch_invalid_id_replacement_invalidates_the_superseded_slot():
    """#8574 review P2: the 4-step schedule keeps the replacement AND the replay.

    Owner 3's row is replaced by an id-less token-bearing row (the documented
    legacy exact-replacement path). The superseded owner must stop being
    broadcast by the retained-slot registry at that moment, so the later
    timestamp-shifted replay of owner 3 can no longer resolve against owner
    3's old slot and overwrite the replacement: it appends instead.
    """
    from api.streaming import _deduplicate_context_messages

    out = _deduplicate_context_messages(_p2_schedule({}))
    assert _contents(out) == [
        "higher",
        "guess 50",
        "higher",
        "guess 75",
        "guess 100",
        "higher",
    ], (
        "the id-less replacement must survive in the slot the legacy "
        f"exact-replacement gave it, with the replay appended; got {_contents(out)}"
    )
    assert _user_ids(out) == [1, None, 3], (
        "owner 1 keeps its slot, the replacement keeps its id-less shape, and "
        f"the replay of owner 3 is appended; got ids={_user_ids(out)}"
    )
    assert out[2].get("_active_turn_token") == "s3:100" and "id" not in out[2], (
        "the retained replacement row must be the id-less token holder; got "
        f"{out[2]}"
    )
    assert out[-1].get("id") == 3 and out[-1].get("timestamp") == 250.0, (
        "the timestamp-shifted replay must be appended as its own row, never "
        f"merged into the replacement's slot; got {out[-1]}"
    )
    assert out[-1].get("_active_turn_token") == "s2:100", (
        "the appended replay must keep owner 3's active-turn token; got "
        f"{out[-1]}"
    )
    assert out[0].get("id") == 1 and out[0].get("_active_turn_token") == "s1:100", (
        "the other same-key owner must be untouched by the invalidation; got "
        f"{out[0]}"
    )


@pytest.mark.parametrize("kind", sorted(_P2_INVALID_ID_ROWS))
def test_dedup_token_branch_invalid_id_replacement_invalidates_the_superseded_slot_parametrized(
    kind,
):
    """Every id shape that fails the ownership check walks the same path.

    The reviewer confirmed boolean, negative, fractional and conflicting-alias
    ids all reach the legacy exact-replacement, so each must invalidate the
    superseded owner's slot entry exactly like the id-less row does.
    """
    from api.streaming import _deduplicate_context_messages

    replacement_kwargs, kept_id = _P2_INVALID_ID_ROWS[kind]
    out = _deduplicate_context_messages(_p2_schedule(replacement_kwargs))
    assert _contents(out) == [
        "higher",
        "guess 50",
        "higher",
        "guess 75",
        "guess 100",
        "higher",
    ], (
        f"the {kind} replacement must survive with the replay appended; got "
        f"{_contents(out)}"
    )
    assert _user_ids(out) == [1, kept_id, 3], (
        f"the {kind} replacement must keep its own id shape and the replay of "
        f"owner 3 must be appended; got ids={_user_ids(out)}"
    )
    assert out[2].get("_active_turn_token") == "s3:100", (
        f"the retained replacement row must be the {kind} token holder; got "
        f"{out[2]}"
    )
    assert out[-1].get("id") == 3 and out[-1].get("timestamp") == 250.0, (
        f"the {kind} case must append the replay instead of overwriting the "
        f"replacement; got {out[-1]}"
    )


def test_retained_owner_slot_lookup_names_the_occupant_until_the_replacement():
    """Helper pin: the retained-slot lookup still names the occupant.

    Before any replacement, the lookup for owner 3 must return the slot owner
    3 actually occupies (the review's "the retained slot's lookup still points
    at that occupant before the replacement" check). Registering the invalid
    replacement of that slot must then invalidate ONLY the superseded entry:
    owner 1 — a different, still-valid owner of the same key — keeps its own
    slot, and a subsequent VALID registration still republishes the slot.
    """
    from api.streaming import (
        _message_replay_key,
        _register_retained_owner_slot,
        _retained_owner_slot_for,
    )

    first_owner = _p2_user_row("higher", 100.0, "s1:100", 1)
    second_owner = _p2_user_row("higher", 100.0, "s2:100", 3)
    key = _message_replay_key(second_owner)
    slots = {}
    _register_retained_owner_slot(key, first_owner, 0, slots)
    _register_retained_owner_slot(key, second_owner, 2, slots)

    assert _retained_owner_slot_for(key, second_owner, slots) == 2, (
        "before the replacement the retained-slot lookup must still name the "
        f"slot owner 3 occupies; got {slots}"
    )
    assert _retained_owner_slot_for(key, first_owner, slots) == 0, (
        f"owner 1 must keep its own slot; got {slots}"
    )

    # The id-less replacement of slot 2 invalidates ONLY the superseded entry.
    id_less = {"role": "user", "content": "higher"}
    _register_retained_owner_slot(key, id_less, 2, slots)
    assert _retained_owner_slot_for(key, second_owner, slots) is None, (
        "the superseded owner must stop being broadcast once its slot is "
        f"republished, even by an id-less replacement; got {slots}"
    )
    assert _retained_owner_slot_for(key, first_owner, slots) == 0, (
        "invalidating the superseded slot must not disturb another still-valid "
        f"owner of the same key; got {slots}"
    )

    # Control: a VALID registration still republishes the slot for its own id.
    third_owner = _p2_user_row("higher", 100.0, "s3:100", 9)
    _register_retained_owner_slot(key, third_owner, 2, slots)
    assert _retained_owner_slot_for(key, third_owner, slots) == 2, (
        f"a valid owner must republish the slot for itself; got {slots}"
    )
    assert _retained_owner_slot_for(key, first_owner, slots) == 0, (
        f"owner 1 must still be addressable; got {slots}"
    )


@pytest.mark.parametrize("kind", ["missing-id", "boolean"])
def test_sync_chat_retains_the_superseded_slot_replacement(tmp_path, monkeypatch, kind):
    """#8574 review P2 over the real route: display AND context keep the row.

    The reviewer's original repro: a real synchronous ``POST /api/chat`` whose
    seeded history carries the 4-step schedule (two independently owned
    ``higher`` turns, an invalid-id token-bearing replacement of the second,
    then a timestamp-shifted replay of the replaced owner), followed by a cold
    ``Session.load``. The persisted model context used to drop the replacement
    row — the replay resolved against the superseded owner's stale slot entry
    and overwrote it — while the display transcript kept it. Both arrays must
    now retain the replacement row and append the replay.
    """
    replacement_kwargs, kept_id = _P2_INVALID_ID_ROWS[kind]
    sid = f"i8574-stale-slot-{kind}"
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        sid,
        _p2_schedule(replacement_kwargs),
        "lower",
        "guess 90",
    )
    assert reloaded is not None
    context = reloaded.context_messages
    display = reloaded.messages

    for label, rows in (("model context", context), ("display transcript", display)):
        kept = [
            r
            for r in rows
            if isinstance(r, dict) and r.get("_active_turn_token") == "s3:100"
        ]
        assert len(kept) == 1, (
            f"the {label} must retain the {kind} replacement row exactly once; "
            f"got ids={_user_ids(rows)} contents={_contents(rows)}"
        )
        assert kept[0].get("id") == kept_id, (
            f"the retained replacement row in the {label} must keep its {kind} "
            f"id shape; got {kept[0]}"
        )
        replay = [
            r
            for r in rows
            if isinstance(r, dict)
            and r.get("id") == 3
            and r.get("timestamp") == 250.0
        ]
        assert len(replay) == 1, (
            f"the {label} must append the timestamp-shifted replay of owner 3 "
            f"exactly once; got ids={_user_ids(rows)} contents={_contents(rows)}"
        )

    context_higher = _contents(context).count("higher")
    assert context_higher == 3, (
        "the model context must carry owner 1, the retained replacement and "
        f"the appended replay; got contents={_contents(context)}"
    )
    assert _contents(context)[-2:] == ["lower", "guess 90"], (
        "the current turn must still settle at the tail of the context; got "
        f"{_contents(context)}"
    )
    assert _user_ids(context) == [1, kept_id, 3, 8], (
        "the model context must keep owner 1, the replacement (its own id "
        f"shape), the appended replay and the new turn; got ids={_user_ids(context)}"
    )


def test_sync_chat_cold_follow_up_collapses_replayed_owner(tmp_path, monkeypatch):
    """#8574 finding 2 over the real route: cold follow-up, no re-seed.

    Request 1 seeds two independently owned turns plus a durable replay of the
    first owner. Its persisted result then becomes the INPUT of request 2 — a
    real follow-up ``POST /api/chat`` on the same session, cold-loaded from
    disk with no re-seeding. The replay must collapse into owner 1's own slot,
    so the model context and the display transcript each carry exactly one row
    per owner, in the same order.
    """
    sid = "i8574-replay-followup"
    first = _sync_http_send(
        tmp_path,
        monkeypatch,
        sid,
        _replayed_first_owner_history(),
        "lower",
        "guess 90",
    )
    assert first is not None
    first_ids = _user_ids(first.context_messages)
    assert first_ids == [1, 3, 5], (
        "request 1 must persist one row per owner plus the new turn; got "
        f"ids={first_ids} contents={_contents(first.context_messages)}"
    )
    assert _contents(first.context_messages).count("higher") == 2, (
        "the replayed owner must be collapsed out of the persisted context; got "
        f"{_contents(first.context_messages)}"
    )

    second = _sync_http_send(
        tmp_path,
        monkeypatch,
        sid,
        first.context_messages,
        "even lower",
        "guess 95",
        reseed=False,
    )
    assert second is not None
    context = second.context_messages
    display = second.messages

    assert _user_ids(context) == [1, 3, 5, 7], (
        "the cold follow-up must keep exactly one row per owner, in order, "
        f"followed by the new turn; got ids={_user_ids(context)} "
        f"contents={_contents(context)}"
    )
    assert _contents(context) == [
        "higher",
        "guess 50",
        "higher",
        "guess 75",
        "lower",
        "guess 90",
        "even lower",
        "guess 95",
    ], f"the cold follow-up context order drifted; got {_contents(context)}"
    assert _contents(context).count("higher") == 2, (
        "the model context must not carry the replayed owner twice; got "
        f"{_contents(context)}"
    )
    assert _user_ids(display) == [1, 3, 5, 7], (
        "the display transcript must agree on owner count and order; got "
        f"ids={_user_ids(display)} contents={_contents(display)}"
    )
    assert _contents(display).count("higher") == 2, (
        "the display must retain exactly the two independently owned turns; got "
        f"{_contents(display)}"
    )


# ────────────────────────────────────────────────────────────────────────
# #8574 review P2-2 (nesquena-hermes 2026-11-02): a repeated id-less user
# turn on LEGACY history must survive the sync route's dedup.
# ────────────────────────────────────────────────────────────────────────
#
# Reviewer's repro: history `higher / guess 50 / higher / guess 75` with no
# WebUI ids, then a new prompt. `POST /api/chat` used to persist a context
# WITHOUT the second `higher` (5 rows) while the transcript kept it (6 rows);
# master's sync route keeps both. Ids are minted on the Agent's result copies,
# but the dedup ran on the raw, unowned prefix, so the two genuine turns
# looked like one replay.

_P2_2_LEGACY_HISTORY = [
    {"role": "user", "content": "higher", "timestamp": 100.0},
    {"role": "assistant", "content": "guess 50", "timestamp": 101.0},
    {"role": "user", "content": "higher", "timestamp": 102.0},
    {"role": "assistant", "content": "guess 75", "timestamp": 103.0},
]


def test_sync_chat_keeps_a_repeated_idless_legacy_turn(tmp_path, monkeypatch):
    """Both genuine `higher` turns must reach the persisted context."""
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8574-p2-2-legacy-repeat",
        _P2_2_LEGACY_HISTORY,
        "lower",
        "guess 90",
    )
    assert reloaded is not None
    context = reloaded.context_messages
    display = reloaded.messages

    context_higher = _contents(context).count("higher")
    display_higher = _contents(display).count("higher")
    assert context_higher == 2, (
        "the model context must keep BOTH genuine legacy `higher` turns; "
        f"got {context_higher} in {_contents(context)}"
    )
    assert display_higher == 2, (
        f"the display transcript must also keep both; got {_contents(display)}"
    )
    # The row counts must agree: this is the divergence the finding is about.
    assert len(context) == len(display), (
        "the persisted context and the display transcript must not diverge on "
        f"row count; got context={len(context)} display={len(display)}"
    )


def test_sync_chat_still_collapses_a_real_replay(tmp_path, monkeypatch):
    """Control: an ID-BEARING replay must still collapse (no over-splitting)."""
    history = [
        {"role": "user", "content": "status?", "timestamp": 100.0, "id": 11},
        {"role": "assistant", "content": "all green", "timestamp": 101.0, "id": 12},
        {"role": "user", "content": "status?", "timestamp": 100.0, "id": 11},
        {"role": "assistant", "content": "all green", "timestamp": 101.0, "id": 12},
    ]
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8574-p2-2-replay-control",
        history,
        "next",
        "ok",
    )
    assert reloaded is not None
    assert _contents(reloaded.context_messages).count("status?") == 1, (
        "the same-id replay must still collapse to one row; got "
        f"{_contents(reloaded.context_messages)}"
    )# ────────────────────────────────────────────────────────────────────────
# #8574 review P2-3 (nesquena-hermes 2026-11-03): a content group with ONE
# already-owned occurrence + ONE distinct UNOWNED occurrence must still be
# reconciled. `_reconcile_prefix_occurrence_ownership` skipped valid-ID rows
# before counting distinct exact keys, so the mixed group looked like a
# singleton and the identity dedup collapsed a genuine user turn.
# ────────────────────────────────────────────────────────────────────────


def test_sync_chat_keeps_a_repeated_turn_when_the_first_exchange_owns_ids(tmp_path, monkeypatch):
    """Arm A: only the first historical exchange already owns ids."""
    history = copy.deepcopy(_P2_2_LEGACY_HISTORY)
    history[0]["id"], history[1]["id"] = 1, 2
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8574-p2-3-mixed-first",
        history,
        "lower",
        "guess 90",
    )
    assert reloaded is not None
    expected = ["higher", "guess 50", "higher", "guess 75", "lower", "guess 90"]
    assert _contents(reloaded.messages) == expected
    assert _contents(reloaded.context_messages) == expected

    # A cold follow-up on the PERSISTED result, no re-seed: request 1 minted
    # ownership for the distinct unowned occurrence, and that ownership must
    # survive as independently owned rows through the next real request.
    follow_up = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8574-p2-3-mixed-first",
        reloaded.context_messages,
        "even lower",
        "guess 95",
        reseed=False,
    )
    assert follow_up is not None
    expected_follow_up = expected + ["even lower", "guess 95"]
    assert _contents(follow_up.messages) == expected_follow_up
    assert _contents(follow_up.context_messages) == expected_follow_up


def test_sync_chat_keeps_a_repeated_turn_when_the_second_exchange_owns_ids(tmp_path, monkeypatch):
    """Arm B: only the second historical exchange already owns ids."""
    history = copy.deepcopy(_P2_2_LEGACY_HISTORY)
    history[2]["id"], history[3]["id"] = 3, 4
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8574-p2-3-mixed-second",
        history,
        "lower",
        "guess 90",
    )
    assert reloaded is not None
    expected = ["higher", "guess 50", "higher", "guess 75", "lower", "guess 90"]
    assert _contents(reloaded.messages) == expected
    assert _contents(reloaded.context_messages) == expected

    # The cold follow-up (no re-seed) must keep the ownership minted for the
    # distinct unowned occurrence alongside the durable ids of exchange 2.
    follow_up = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8574-p2-3-mixed-second",
        reloaded.context_messages,
        "even lower",
        "guess 95",
        reseed=False,
    )
    assert follow_up is not None
    expected_follow_up = expected + ["even lower", "guess 95"]
    assert _contents(follow_up.messages) == expected_follow_up
    assert _contents(follow_up.context_messages) == expected_follow_up

# ────────────────────────────────────────────────────────────────────────
# #8574 review P2-3 helper-boundary pins: the distinct-occurrence count must
# span owned rows too, and an unowned replay of an owned exact key must
# reconcile onto its owner instead of being over-split.
# ────────────────────────────────────────────────────────────────────────


def test_reconcile_counts_owned_rows_when_identifying_distinct_occurrences():
    """A mixed group is TWO distinct occurrences, not a singleton."""
    from api.streaming import _deduplicate_context_messages
    from api.streaming import _reconcile_prefix_occurrence_ownership

    rows = [
        {"role": "user", "content": "higher", "timestamp": 100.0, "id": 1},
        {"role": "assistant", "content": "guess 50", "timestamp": 101.0, "id": 2},
        {"role": "user", "content": "higher", "timestamp": 102.0},
        {"role": "assistant", "content": "guess 75", "timestamp": 103.0},
    ]
    out = _reconcile_prefix_occurrence_ownership(copy.deepcopy(rows), [])
    assert [r.get("id") for r in out] == [1, 2, 3, None], (
        "the owned rows must keep their ids and the distinct unowned occurrence "
        "must be minted an id above every real id in play; got "
        f"{[r.get('id') for r in out]}"
    )
    deduped = _deduplicate_context_messages(out)
    assert _contents(deduped) == [
        "higher", "guess 50", "higher", "guess 75",
    ], (
        "with its own ownership the unowned occurrence must survive the dedup; "
        f"got {_contents(deduped)}"
    )


def test_reconcile_reconciles_an_unowned_replay_onto_its_owner():
    """An unowned replay of an owned exact key is NOT over-split."""
    from api.streaming import _deduplicate_context_messages
    from api.streaming import _reconcile_prefix_occurrence_ownership

    rows = [
        {"role": "user", "content": "status?", "timestamp": 100.0, "id": 11},
        {"role": "assistant", "content": "all green", "timestamp": 101.0, "id": 12},
        # an unowned REPLAY of the first exact key ...
        {"role": "user", "content": "status?", "timestamp": 100.0},
        # ... beside a genuinely distinct unowned occurrence
        {"role": "user", "content": "status?", "timestamp": 102.0},
    ]
    out = _reconcile_prefix_occurrence_ownership(copy.deepcopy(rows), [])
    assert [r.get("id") for r in out] == [11, 12, 11, 13], (
        "the unowned replay must reconcile onto owner 11 and only the distinct "
        "occurrence may mint a fresh id; got "
        f"{[r.get('id') for r in out]}"
    )
    deduped = _deduplicate_context_messages(copy.deepcopy(out))
    assert _contents(deduped) == ["status?", "all green", "status?"], (
        "the same-exact-key replay must still collapse while the distinct "
        f"occurrence survives; got {_contents(deduped)}"
    )


def test_reconcile_leaves_a_single_exact_key_group_untouched():
    """One exact key is a replay, owned or not: the group stays untouched."""
    from api.streaming import _deduplicate_context_messages
    from api.streaming import _reconcile_prefix_occurrence_ownership

    rows = [
        {"role": "user", "content": "status?", "timestamp": 100.0, "id": 11},
        {"role": "user", "content": "status?", "timestamp": 100.0},
    ]
    out = _reconcile_prefix_occurrence_ownership(copy.deepcopy(rows), [])
    assert out == rows, (
        "a group whose rows share ONE exact key must be left untouched so the "
        f"legacy collapse still collapses it; got {out}"
    )
    deduped = _deduplicate_context_messages(copy.deepcopy(out))
    assert _contents(deduped) == ["status?"], (
        "the owned-plus-unowned same-exact-key pair must still collapse to one "
        f"row; got {_contents(deduped)}"
    )


def test_reconcile_never_touches_a_current_turn_row():
    """A row the CURRENT turn owns is never re-identified."""
    from api.streaming import _reconcile_prefix_occurrence_ownership

    rows = [
        {"role": "user", "content": "higher", "timestamp": 100.0, "id": 1},
        {
            "role": "user",
            "content": "higher",
            "timestamp": 102.0,
            "_active_turn_token": "s:102",
        },
    ]
    out = _reconcile_prefix_occurrence_ownership(copy.deepcopy(rows), [])
    assert out[1].get("id") is None, (
        "the current-turn row must not be stamped with ownership; got "
        f"{out[1]}"
    )
    assert out[1].get("_active_turn_token") == "s:102", (
        "the current-turn token must survive untouched; got {out[1]}"
    )


def test_reconcile_shares_one_synthetic_id_per_unowned_exact_key():
    """Duplicates of one unowned exact key share an id so they collapse."""
    from api.streaming import _deduplicate_context_messages
    from api.streaming import _reconcile_prefix_occurrence_ownership

    rows = [
        {"role": "user", "content": "higher", "timestamp": 100.0},
        {"role": "user", "content": "higher", "timestamp": 102.0},
        {"role": "user", "content": "higher", "timestamp": 102.0},
    ]
    out = _reconcile_prefix_occurrence_ownership(copy.deepcopy(rows), [])
    assert [r.get("id") for r in out] == [1, 2, 2], (
        "duplicates of one unowned exact key must share a single synthetic id; "
        "got "
        f"{[r.get('id') for r in out]}"
    )
    deduped = _deduplicate_context_messages(copy.deepcopy(out))
    assert _contents(deduped) == ["higher", "higher"], (
        "the shared-id duplicates must still collapse while the distinct "
        f"occurrence survives; got {_contents(deduped)}"
    )


# ────────────────────────────────────────────────────────────────────────
# #8574 review P2 (nesquena-hermes 2026-11-04, head 724b4c79): two narrower
# ownership-retention schedules.
#
# 1. A HISTORICAL token is not necessarily the current-turn token. The
#    reconcile skipped every row carrying ``_active_turn_token`` before
#    building its occurrence groups, so a previous turn's token-bearing owner
#    hid its group from the count and a genuine second turn was collapsed.
#
# 2. An already-retained owner must resolve its OWN slot before it may
#    overwrite a DIFFERENT invalid/id-less exact-key occupant.
#
# The two halves of (1) are proven independently: the historical owner is
# COUNTED (the group is split and the distinct occurrence is minted an id),
# and the current turn's own row is still PROTECTED (never re-identified).
# ────────────────────────────────────────────────────────────────────────

# The review's schedule: legacy history whose FIRST user row carries a
# durable id AND a HISTORICAL turn token, plus a first assistant that owns
# id 2. The second exchange is an unowned, distinct occurrence.
_P2_HISTORICAL_TOKEN_HISTORY = [
    {
        "role": "user",
        "content": "higher",
        "timestamp": 100.0,
        "id": 1,
        "_active_turn_token": "historical:100",
    },
    {"role": "assistant", "content": "guess 50", "timestamp": 101.0, "id": 2},
    {"role": "user", "content": "higher", "timestamp": 102.0},
    {"role": "assistant", "content": "guess 75", "timestamp": 103.0},
]


def test_reconcile_counts_a_historical_token_bearing_owner():
    """A historical token-bearing owner is counted in its occurrence group."""
    from api.streaming import _deduplicate_context_messages
    from api.streaming import _reconcile_prefix_occurrence_ownership

    # The settle knows THIS turn's prompt ("lower"); the historical rows carry
    # a different prompt ("higher"), so the current-turn row can be told apart
    # from the historical token-bearing owner by the submitted prompt.
    out = _reconcile_prefix_occurrence_ownership(
        copy.deepcopy(_P2_HISTORICAL_TOKEN_HISTORY), [], {"token": None, "text": "lower"}
    )
    ids = [r.get("id") for r in out]
    assert ids[0] == 1 and ids[1] == 2, (
        "the historical token-bearing owner must keep its own id; got "
        f"{ids}"
    )
    assert ids[2] is not None, (
        "the distinct unowned occurrence must be minted an id: the historical "
        "token-bearing owner must be COUNTED in its group instead of hiding "
        f"it; got {ids}"
    )
    assert ids[2] != 1, (
        "the minted id must not collide with the historical owner; got "
        f"{ids}"
    )
    assert out[0].get("_active_turn_token") == "historical:100", (
        "the historical owner must keep its own token; got "
        f"{out[0]}"
    )
    deduped = _deduplicate_context_messages(copy.deepcopy(out))
    assert _contents(deduped) == ["higher", "guess 50", "higher", "guess 75"], (
        "with the historical owner counted, the distinct occurrence must "
        f"survive the dedup; got {_contents(deduped)}"
    )


def test_reconcile_without_current_turn_authority_keeps_the_legacy_protection():
    """Control: with no current-turn proof every token-bearing row is safe."""
    from api.streaming import _reconcile_prefix_occurrence_ownership

    out = _reconcile_prefix_occurrence_ownership(
        copy.deepcopy(_P2_HISTORICAL_TOKEN_HISTORY), []
    )
    assert out[0].get("id") == 1, (
        "the historical owner must keep its own id; got "
        f"{out[0]}"
    )
    assert out[2].get("id") is None, (
        "without a current-turn proof no row may be re-identified: the "
        "pre-review contract protects every token-bearing row; got "
        f"{out[2]}"
    )


def test_reconcile_still_protects_the_current_turn_row():
    """The CURRENT turn's own row is never re-identified."""
    from api.streaming import _reconcile_prefix_occurrence_ownership

    rows = [
        {
            "role": "user",
            "content": "higher",
            "timestamp": 100.0,
            "id": 1,
            "_active_turn_token": "historical:100",
        },
        {
            "role": "user",
            "content": "lower",
            "timestamp": 102.0,
            "_active_turn_token": "current:200",
        },
    ]
    out = _reconcile_prefix_occurrence_ownership(
        copy.deepcopy(rows), [], {"token": "current:200", "text": "lower"}
    )
    assert out[1].get("id") is None, (
        "the current turn's own row must not be stamped with ownership; got "
        f"{out[1]}"
    )
    assert out[1].get("_active_turn_token") == "current:200", (
        "the current-turn token must survive untouched; got "
        f"{out[1]}"
    )
    assert out[0].get("id") == 1, (
        "the historical owner must keep its own id; got "
        f"{out[0]}"
    )


def test_reconcile_protects_the_current_turn_row_by_prompt_text():
    """A tokenless current turn is still protected, by its submitted prompt."""
    from api.streaming import _reconcile_prefix_occurrence_ownership

    rows = [
        {
            "role": "user",
            "content": "higher",
            "timestamp": 100.0,
            "id": 1,
            "_active_turn_token": "historical:100",
        },
        {
            "role": "user",
            "content": "lower",
            "timestamp": 102.0,
            "_active_turn_token": "current:200",
        },
    ]
    # No current-turn token in hand: the prompt text is the only proof.
    out = _reconcile_prefix_occurrence_ownership(
        copy.deepcopy(rows), [], {"token": None, "text": "lower"}
    )
    assert out[1].get("id") is None, (
        "the current turn's own row must not be stamped with ownership; got "
        f"{out[1]}"
    )


def test_sync_chat_keeps_a_repeated_turn_after_a_historical_token_owner(
    tmp_path, monkeypatch
):
    """The real route keeps both genuine turns behind a historical token."""
    history = copy.deepcopy(_P2_HISTORICAL_TOKEN_HISTORY)
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8574-p2-historical-token",
        history,
        "lower",
        "guess 90",
    )
    assert reloaded is not None
    expected = ["higher", "guess 50", "higher", "guess 75", "lower", "guess 90"]
    assert _contents(reloaded.messages) == expected, (
        f"the display transcript must keep both genuine turns; got "
        f"{_contents(reloaded.messages)}"
    )
    assert _contents(reloaded.context_messages) == expected, (
        "the persisted model context must keep BOTH genuine turns: a "
        "historical token is not necessarily the current-turn token, and the "
        f"historical owner must be counted; got {_contents(reloaded.context_messages)}"
    )


def test_sync_chat_historical_token_control_without_the_token(tmp_path, monkeypatch):
    """Control: the identical schedule without the historical token passes."""
    history = copy.deepcopy(_P2_HISTORICAL_TOKEN_HISTORY)
    history[0].pop("_active_turn_token", None)
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8574-p2-historical-token-control",
        history,
        "lower",
        "guess 90",
    )
    assert reloaded is not None
    expected = ["higher", "guess 50", "higher", "guess 75", "lower", "guess 90"]
    assert _contents(reloaded.messages) == expected
    assert _contents(reloaded.context_messages) == expected


# ── #8574 review P2 (nesquena-hermes 2026-11-04): the extended replay ──────
#
# The committed schedule PLUS another copy of the timestamp-250 replay row,
# stamped with timestamp=100.0, appended after it. The helper used to retain
# user IDs [1,3,3] and tokens [s1:100,s2:100,s2:100]: the id-less s3:100
# replacement was lost and owner 3 appeared twice.

_P2_EXTENDED_REPLAY_ROW = {
    "role": "user",
    "content": "higher",
    "timestamp": 100.0,
    "_source": "webui",
    "_active_turn_token": "s2:100",
    "id": 3,
}


def _p2_extended_schedule():
    """The committed 4-step schedule plus the extra timestamp-100.0 replay."""
    rows = _p2_schedule({})
    rows.append(copy.deepcopy(_P2_EXTENDED_REPLAY_ROW))
    return rows


def test_dedup_resolves_an_existing_owner_before_replacing_an_exact_key_occupant():
    """The extended replay must not overwrite a DIFFERENT exact-key occupant."""
    from api.streaming import _deduplicate_context_messages

    out = _deduplicate_context_messages(_p2_extended_schedule())
    ids = _user_ids(out)
    tokens = [
        r.get("_active_turn_token")
        for r in out
        if isinstance(r, dict) and r.get("role") == "user"
    ]
    assert ids == [1, None, 3], (
        "the retained ownership must be owner 1, the id-less s3:100 "
        "replacement and owner 3 exactly once; got "
        f"ids={ids} tokens={tokens}"
    )
    assert tokens == ["s1:100", "s3:100", "s2:100"], (
        "the id-less s3:100 replacement must survive: an incoming owner that "
        "already holds a retained slot resolves ITS OWN slot instead of "
        f"overwriting a different exact-key occupant; got tokens={tokens}"
    )
    replacement = [
        r
        for r in out
        if isinstance(r, dict) and r.get("_active_turn_token") == "s3:100"
    ]
    assert len(replacement) == 1 and "id" not in replacement[0], (
        "the retained replacement must keep its id-less shape; got "
        f"{replacement}"
    )


def test_dedup_still_replaces_an_exact_key_occupant_without_a_retained_owner():
    """Control: with NO retained owner the legacy replacement is preserved."""
    from api.streaming import _deduplicate_context_messages

    out = _deduplicate_context_messages(_p2_schedule({}))
    ids = _user_ids(out)
    assert ids == [1, None, 3], (
        "without a retained owner for the incoming row, the legacy exact-key "
        f"replacement must still apply; got ids={ids}"
    )
    replacement = [
        r
        for r in out
        if isinstance(r, dict) and r.get("_active_turn_token") == "s3:100"
    ]
    assert len(replacement) == 1 and "id" not in replacement[0], (
        "the id-less replacement must keep its shape; got "
        f"{replacement}"
    )


def test_sync_chat_cold_route_retains_the_replacement_under_the_extended_replay(
    tmp_path, monkeypatch
):
    """Over the real route: the replacement and the owner both survive."""
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8574-p2-extended-replay",
        _p2_extended_schedule(),
        "lower",
        "guess 90",
    )
    assert reloaded is not None
    # The model context carries the retained ownership: owner 1, the id-less
    # s3:100 replacement and owner 3 exactly ONCE, followed by this turn's
    # own prompt. The display transcript keeps BOTH owner-3 rows - the
    # original occurrence and its timestamp-shifted replay are two rows of
    # the visible transcript.
    context_users = [
        r
        for r in reloaded.context_messages
        if isinstance(r, dict) and r.get("role") == "user"
    ]
    assert _user_ids(reloaded.context_messages)[:3] == [1, None, 3], (
        "the model context must carry owner 1, the id-less s3:100 replacement "
        "and owner 3 exactly once; got "
        f"ids={_user_ids(reloaded.context_messages)}"
    )
    assert len(context_users) == 4, (
        "the model context must not carry a second copy of owner 3; got "
        f"{_user_ids(reloaded.context_messages)}"
    )
    for label, rows in (
        ("model context", reloaded.context_messages),
        ("display transcript", reloaded.messages),
    ):
        kept = [
            r
            for r in rows
            if isinstance(r, dict) and r.get("_active_turn_token") == "s3:100"
        ]
        assert len(kept) == 1, (
            f"the {label} must retain the id-less s3:100 replacement exactly "
            f"once; got ids={_user_ids(rows)} contents={_contents(rows)}"
        )
        assert "id" not in kept[0], (
            f"the retained replacement in the {label} must keep its id-less "
            f"shape; got {kept[0]}"
        )


# ────────────────────────────────────────────────────────────────────────
# #8574 review P2 (nesquena-hermes 2026-11-06, head 216b49ee6): a tokenless
# MIRROR of a historical token owner, and the cold follow-up that follows a
# retained replacement.
#
# The occurrence identity added on 2026-11-04 counts the token-bearing owner
# and its tokenless exact mirror as different occurrences, and the owner was
# excluded from the exact-key registry — so the mirror received a FRESH id and
# the identity dedup retained BOTH copies of one turn.
# ────────────────────────────────────────────────────────────────────────

# The maintainer's route fixture: a historical token owner followed by its
# tokenless exact mirror (identical content/timestamp/source/attachments).
_P2_TOKENLESS_MIRROR_HISTORY = [
    {
        "role": "user",
        "content": "higher",
        "timestamp": 100.0,
        "id": 1,
        "_active_turn_token": "historical:100",
    },
    {"role": "assistant", "content": "guess 50", "timestamp": 101.0, "id": 2},
    {"role": "user", "content": "higher", "timestamp": 100.0},
    {"role": "assistant", "content": "guess 50", "timestamp": 101.0},
]


def test_reconcile_reconciles_a_tokenless_mirror_onto_its_owner():
    """A tokenless exact mirror is NOT an independent owner."""
    from api.streaming import _deduplicate_context_messages
    from api.streaming import _reconcile_prefix_occurrence_ownership

    out = _reconcile_prefix_occurrence_ownership(
        copy.deepcopy(_P2_TOKENLESS_MIRROR_HISTORY),
        [],
        {"token": None, "text": "lower"},
    )
    assert [r.get("id") for r in out][:2] == [1, 2], (
        "the historical token owner keeps its id; got "
        f"{[r.get('id') for r in out]}"
    )
    assert out[2].get("id") == 1, (
        "the tokenless exact mirror must reconcile onto its established "
        "owner's id instead of being minted an independent one; got "
        f"{out[2]}"
    )
    deduped = _deduplicate_context_messages(copy.deepcopy(out))
    assert _contents(deduped) == ["higher", "guess 50"], (
        "the mirror must collapse into its owner instead of surviving as a "
        f"second copy; got {_contents(deduped)}"
    )


def test_sync_chat_keeps_a_tokenless_mirror_from_becoming_a_second_owner(
    tmp_path, monkeypatch
):
    """Over the real route the mirror collapses; only one `higher` survives.

    The display transcript keeps BOTH rows - the mirror is a real row of the
    visible history - while the MODEL-facing context collapses the mirror
    into its owner, so the model is not sent the same turn twice.
    """
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8574-p2-tokenless-mirror",
        _P2_TOKENLESS_MIRROR_HISTORY,
        "lower",
        "guess 90",
    )
    assert reloaded is not None
    assert _contents(reloaded.context_messages) == [
        "higher",
        "guess 50",
        "lower",
        "guess 90",
    ], (
        "the tokenless exact mirror must not become a second owner: the "
        "persisted context must carry one `higher`; got "
        f"{_contents(reloaded.context_messages)}"
    )
    assert _contents(reloaded.messages) == [
        "higher",
        "guess 50",
        "higher",
        "guess 50",
        "lower",
        "guess 90",
    ], (
        "the display transcript keeps both rows of the visible history; got "
        f"{_contents(reloaded.messages)}"
    )


def _user_owner_pairs(rows):
    """The ``(id, token)`` ownership pair of every user row on a surface."""
    return [
        (r.get("id"), r.get("_active_turn_token"))
        for r in rows
        if isinstance(r, dict) and r.get("role") == "user"
    ]


def test_sync_chat_cold_follow_up_retains_the_replacement(tmp_path, monkeypatch):
    """The complete accepted ownership set survives every cold follow-up.

    #8574 review (nesquena-hermes 2026-11-29): the earlier form of this test
    only asserted that the ``s3:100`` replacement was present and that *some*
    ``higher`` reached the context. That permitted the maintainer's cold
    follow-up ownership loss: on the second request the id-less ``s3:100``
    row arrived with the same exact key as historical owner 1 / ``s1:100``,
    reached the legacy exact-key replacement and overwrote that owner, so the
    model-facing context lost ID 1 while the display transcript kept it.

    The test now pins the COMPLETE accepted ownership set as ``(id, token)``
    in order on BOTH surfaces, the ordered contents, and the new exchange at
    the tail - across a second and a third cold follow-up (no re-seed).
    """
    sid = "i8574-p2-cold-followup"
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        sid,
        _p2_extended_schedule(),
        "lower",
        "guess 90",
    )
    assert reloaded is not None
    # Request 1: the accepted shape the maintainer signed off on.
    first_context_rows = reloaded.context_messages
    first_display_rows = reloaded.messages
    assert _user_owner_pairs(first_context_rows) == [
        (1, "s1:100"),
        (None, "s3:100"),
        (3, "s2:100"),
        (9, None),
    ], (
        "request 1 must retain owner 1, the id-less s3:100 replacement, owner "
        "3 and the new turn, in order; got "
        f"owners={_user_owner_pairs(first_context_rows)}"
    )
    assert _contents(first_context_rows) == [
        "higher",
        "guess 50",
        "higher",
        "guess 75",
        "guess 100",
        "higher",
        "lower",
        "guess 90",
    ], (
        f"request 1 context contents drifted; got {_contents(first_context_rows)}"
    )
    assert _user_owner_pairs(first_display_rows) == [
        (1, "s1:100"),
        (3, "s2:100"),
        (None, "s3:100"),
        (3, "s2:100"),
        (9, None),
    ], (
        "the display transcript keeps every visible row, including both "
        "owner-3 occurrences; got "
        f"owners={_user_owner_pairs(first_display_rows)}"
    )
    first_display_contents = _contents(first_display_rows)

    follow_up = _sync_http_send(
        tmp_path,
        monkeypatch,
        sid,
        copy.deepcopy(first_context_rows),
        "done",
        "finished",
        reseed=False,
    )
    assert follow_up is not None
    assert _user_owner_pairs(follow_up.context_messages) == [
        (1, "s1:100"),
        (None, "s3:100"),
        (3, "s2:100"),
        (9, None),
        (15, None),
    ], (
        "the cold follow-up must retain the COMPLETE accepted ownership set "
        "- historical owner 1 / s1:100 included - followed by the new turn; "
        f"got owners={_user_owner_pairs(follow_up.context_messages)}"
    )
    assert _contents(follow_up.context_messages) == _contents(first_context_rows) + [
        "done",
        "finished",
    ], (
        "the cold follow-up context must be the retained history in order "
        "followed by the new exchange; got "
        f"{_contents(follow_up.context_messages)}"
    )
    assert [
        r.get("content") for r in follow_up.context_messages[-2:]
        if isinstance(r, dict)
    ] == ["done", "finished"], (
        "the new exchange must sit at the tail of the model context; got "
        f"{_contents(follow_up.context_messages)}"
    )
    assert _user_owner_pairs(follow_up.messages) == _user_owner_pairs(
        first_display_rows
    ) + [(15, None)], (
        "the display transcript must keep every visible historical owner and "
        f"the new turn; got owners={_user_owner_pairs(follow_up.messages)}"
    )
    assert _contents(follow_up.messages) == first_display_contents + [
        "done",
        "finished",
    ], (
        "the display transcript must keep its visible history in order "
        f"followed by the new exchange; got {_contents(follow_up.messages)}"
    )

    # A THIRD cold follow-up on the same persisted session: the same ownership
    # set must survive another build/settle round.
    third = _sync_http_send(
        tmp_path,
        monkeypatch,
        sid,
        copy.deepcopy(follow_up.context_messages),
        "again",
        "ok",
        reseed=False,
    )
    assert third is not None
    assert _user_owner_pairs(third.context_messages) == [
        (1, "s1:100"),
        (None, "s3:100"),
        (3, "s2:100"),
        (9, None),
        (15, None),
        (23, None),
    ], (
        "the third cold request must still carry the complete accepted "
        f"ownership set; got owners={_user_owner_pairs(third.context_messages)}"
    )
    assert _contents(third.context_messages) == _contents(
        follow_up.context_messages
    ) + ["again", "ok"], (
        "the third cold request context must be the retained history in order "
        f"followed by the new exchange; got {_contents(third.context_messages)}"
    )
    assert _user_owner_pairs(third.messages) == _user_owner_pairs(
        follow_up.messages
    ) + [(23, None)], (
        "the display transcript of the third cold request must keep every "
        f"visible historical owner; got owners={_user_owner_pairs(third.messages)}"
    )
    assert _contents(third.messages) == _contents(follow_up.messages) + [
        "again",
        "ok",
    ], (
        "the display transcript of the third cold request must be the visible "
        f"history followed by the new exchange; got {_contents(third.messages)}"
    )


# ────────────────────────────────────────────────────────────────────────
# #8574 review P1 (greptile-apps[bot] 2026-11-13, head dec6a01ba): "Earlier
# repeated prompts disappear".
#
# The history carries two genuine legacy ``higher`` turns with no WebUI ids,
# this turn's submitted prompt is also ``higher``, and the Agent returns a
# projection that does NOT match the sent history. ``_current_turn_row_ids()``
# treated EVERY historical user row matching the submitted prompt as the
# current turn's own row, so both historical turns skipped ownership repair
# and the final identity dedup deleted the second ``higher`` from the
# model-facing context while the display transcript kept it.
# ────────────────────────────────────────────────────────────────────────

_P1_REPEATED_PROMPT_HISTORY = [
    {"role": "user", "content": "higher", "timestamp": 100.0},
    {"role": "assistant", "content": "guess 50", "timestamp": 101.0},
    {"role": "user", "content": "higher", "timestamp": 102.0},
    {"role": "assistant", "content": "guess 75", "timestamp": 103.0},
]


def _changed_history_agent_class(sid, answer):
    """Fake Agent that rewrites a HISTORICAL answer inside its return.

    The only substitution is inference: the Agent returns the sent history
    with one historical assistant answer replaced, then appends the freshly
    submitted prompt plus its reply. That is the reviewer's shape — a
    projection that does not match the sent history, so the settle's replay
    check keeps the raw pre-turn context without protected rows.
    """

    class ChangedHistoryAgent:
        def __init__(self, **_kwargs):
            self.session_id = sid
            self.platform = "webui"
            self.model = "test-model"
            self.context_compressor = None
            self.ephemeral_system_prompt = None

        def run_conversation(
            self,
            user_message=None,
            conversation_history=None,
            persist_user_message=None,
            **_kwargs,
        ):
            prompt = (
                persist_user_message if persist_user_message is not None else user_message
            )
            msgs = [dict(r) for r in (conversation_history or []) if isinstance(r, dict)]
            for row in msgs:
                if row.get("role") == "assistant" and row.get("content") == "guess 75":
                    row["content"] = "totally unrelated"
                    break
            msgs.append({"role": "user", "content": prompt})
            msgs.append({"role": "assistant", "content": answer})
            return {
                "messages": msgs,
                "final_response": answer,
                "completed": True,
                "current_turn_user_idx": len(msgs) - 2,
                "turn_id": "i8574-p1-turn",
            }

    return ChangedHistoryAgent


def test_sync_chat_keeps_every_historical_occurrence_of_a_repeated_prompt(
    tmp_path, monkeypatch
):
    """A repeated submitted prompt must not erase earlier genuine turns.

    Two id-less legacy ``higher`` turns sit in the history at DIFFERENT
    timestamps and this turn submits ``higher`` again while the Agent changes
    a historical answer. The current-turn proof used to match every row whose
    text equalled the submitted prompt, so both historical turns were treated
    as the current turn's own rows: they skipped ownership repair, and the
    final identity dedup collapsed the second ``higher`` out of the persisted
    model context while the display transcript kept it.
    """
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8574-p1-repeated-prompt",
        _P1_REPEATED_PROMPT_HISTORY,
        "higher",
        "guess 90",
        agent_factory=_changed_history_agent_class,
    )
    assert reloaded is not None
    context = reloaded.context_messages
    display = reloaded.messages

    context_higher = _contents(context).count("higher")
    display_higher = _contents(display).count("higher")
    assert context_higher == 2, (
        "the model context must keep BOTH genuine historical `higher` turns "
        "when the submitted prompt repeats them; got "
        f"{context_higher} in {_contents(context)}"
    )
    assert display_higher == 3, (
        "the display transcript keeps the two historical turns plus this "
        f"turn's own prompt; got {display_higher} in {_contents(display)}"
    )
    # The retained history must keep its ordered shape in the model context.
    assert _contents(context) == ["higher", "guess 50", "higher", "guess 75"], (
        "the persisted context must carry the complete retained history in "
        f"order; got {_contents(context)}"
    )
    # Each retained occurrence is INDEPENDENTLY OWNED, which is what keeps the
    # identity dedup from collapsing a genuine turn the display still shows.
    kept = [
        r for r in context if isinstance(r, dict) and r.get("content") == "higher"
    ]
    kept_ids = [r.get("id") for r in kept]
    assert len(kept_ids) == 2 and all(kept_ids) and kept_ids[0] != kept_ids[1], (
        "both retained historical occurrences must carry distinct ownership "
        f"ids; got ids={kept_ids} rows={kept}"
    )
    # The historical user rows the display keeps are the ones the model
    # context must keep: the two surfaces agree on the retained history.
    display_higher_rows = [
        r for r in display if isinstance(r, dict) and r.get("content") == "higher"
    ]
    assert len(display_higher_rows) == 3, (
        "the display transcript must keep the two historical turns and this "
        f"turn's prompt; got {_contents(display)}"
    )


def test_reconcile_does_not_treat_a_repeated_historical_prompt_as_current():
    """Only the Agent's OWN row is the current turn, never a repeated prompt.

    #8574 review P1 (greptile-apps[bot] 2026-11-13): two genuine historical
    ``higher`` turns sit at different timestamps and the submitted prompt is
    ``higher`` again. The prompt-text proof used to mark BOTH historical rows
    as the current turn's own rows, so they skipped ownership repair. Here the
    settle appended the Agent's row for this turn (shared object, id 9): the
    historical occurrences must still be counted and minted their own ids.
    """
    from api.streaming import _deduplicate_context_messages
    from api.streaming import _reconcile_prefix_occurrence_ownership

    history = [
        {"role": "user", "content": "higher", "timestamp": 100.0},
        {"role": "assistant", "content": "guess 50", "timestamp": 101.0},
        {"role": "user", "content": "higher", "timestamp": 102.0},
        {"role": "assistant", "content": "guess 75", "timestamp": 103.0},
    ]
    agent_current = {"role": "user", "content": "higher", "timestamp": 104.0, "id": 9}
    agent_answer = {"role": "assistant", "content": "guess 90", "timestamp": 105.0, "id": 10}
    # The settle persists the Agent's very row objects, so the current turn's
    # row is shared between the reconciled list and the Agent's return.
    result_messages = copy.deepcopy(history) + [agent_current, agent_answer]
    settled = copy.deepcopy(history) + [agent_current, agent_answer]

    out = _reconcile_prefix_occurrence_ownership(
        settled, result_messages, {"token": None, "text": "higher"}
    )
    assert _user_ids(out) == [11, 12, 9], (
        "both historical occurrences must be minted distinct ownership ids "
        "above every real id in play while the Agent's own row keeps id 9; "
        f"got ids={_user_ids(out)}"
    )
    assert out[4] is agent_current and out[4].get("id") == 9, (
        "the current turn's own row must never be re-identified; got "
        f"{out[4]}"
    )
    deduped = _deduplicate_context_messages(copy.deepcopy(out))
    assert _contents(deduped).count("higher") == 3, (
        "with distinct ownership every genuine occurrence must survive the "
        f"identity dedup; got {_contents(deduped)}"
    )


def test_reconcile_stamps_history_when_the_current_row_is_not_in_the_list():
    """Control: the raw-context fail-closed shape still gets its ownership.

    When the Agent changes a historical answer the settle keeps the raw
    pre-turn context verbatim, so the current turn's row is NOT part of the
    reconciled list. The prompt proof must then protect nothing: every
    historical occurrence of the repeated prompt is repaired.
    """
    from api.streaming import _deduplicate_context_messages
    from api.streaming import _reconcile_prefix_occurrence_ownership

    history = [
        {"role": "user", "content": "higher", "timestamp": 100.0},
        {"role": "assistant", "content": "guess 50", "timestamp": 101.0},
        {"role": "user", "content": "higher", "timestamp": 102.0},
        {"role": "assistant", "content": "guess 75", "timestamp": 103.0},
    ]
    # The Agent's return carries this turn's own row (id 9) plus a REWRITTEN
    # historical answer, so no returned row is a member of the settled list.
    result_messages = copy.deepcopy(history)
    result_messages[3]["content"] = "totally unrelated"
    result_messages.append({"role": "user", "content": "higher", "timestamp": 104.0, "id": 9})
    result_messages.append(
        {"role": "assistant", "content": "guess 90", "timestamp": 105.0, "id": 10}
    )

    out = _reconcile_prefix_occurrence_ownership(
        copy.deepcopy(history), result_messages, {"token": None, "text": "higher"}
    )
    ids = _user_ids(out)
    assert len(ids) == 2 and all(ids) and ids[0] != ids[1], (
        "both historical occurrences must be minted distinct ownership ids "
        f"when the current turn's row is absent; got ids={ids}"
    )
    deduped = _deduplicate_context_messages(copy.deepcopy(out))
    assert _contents(deduped) == ["higher", "guess 50", "higher", "guess 75"], (
        "the complete retained history must survive the identity dedup; got "
        f"{_contents(deduped)}"
    )


# ────────────────────────────────────────────────────────────────────────
# #8574 gate certification RED (nesquena-hermes 2026-12-04): "historical user
# turns disappear from persisted model context".
#
# The model-facing dedup compared the DISPLAY identity (``_message_identity``
# normalizes whitespace and truncates the text at 500 characters). Two genuine
# historical turns whose prompts agree on the first 500 characters but differ
# afterwards are two different instructions to the model, and the dedup deleted
# one of them from ``context_messages`` while the display transcript kept both.
#
# These cases pass on frozen master (whose sync route never applies the dedup)
# and failed on the pre-repair head. They drive the REAL route over HTTP and a
# cold load, then assert the complete ordered historical inputs on BOTH
# surfaces.
# ────────────────────────────────────────────────────────────────────────

# A prompt whose first 500 characters are identical and whose tails differ.
_LONG_PROMPT_PREFIX = "MARK" + "X" * 496


def _long_history(tail, *, second_id=None, second_ts=100.0):
    """Two same-clock historical turns differing only past character 500."""
    first = {
        "role": "user",
        "content": _LONG_PROMPT_PREFIX + "AAA",
        "timestamp": 100.0,
        "id": 1,
        "_source": "webui",
    }
    second = {
        "role": "user",
        "content": _LONG_PROMPT_PREFIX + tail,
        "timestamp": second_ts,
        "_source": "webui",
    }
    if second_id is not None:
        second["id"] = second_id
    return [
        first,
        {"role": "assistant", "content": "A1", "timestamp": 101.0, "id": 2},
        second,
        {"role": "assistant", "content": "A2", "timestamp": 103.0, "id": 4},
    ]


def _historical_user_contents(rows):
    """The ordered contents of the long historical user inputs."""
    return [
        r.get("content")
        for r in rows
        if isinstance(r, dict)
        and r.get("role") == "user"
        and str(r.get("content", "")).startswith("MARK")
    ]


@pytest.mark.parametrize(
    "history",
    [
        pytest.param(_long_history("BBB"), id="id-less-second-turn"),
        pytest.param(_long_history("BBB", second_id=3), id="owned-second-turn"),
        pytest.param(_long_history("BBB", second_ts=200.0), id="distinct-clock"),
    ],
)
def test_sync_chat_keeps_historical_inputs_that_differ_past_500_chars(
    tmp_path, monkeypatch, history
):
    """Both historical inputs must reach the model context and survive a reload.

    Real ``POST /api/chat`` plus a cold follow-up with no re-seed: the model
    context must carry BOTH distinct historical prompts in order, exactly as the
    display transcript does. Content that differs only past character 500 is
    still two different instructions to the model.
    """
    sid = "i8574-long-history-" + str(abs(hash(repr(history))) % 100000)
    reloaded = _sync_http_send(
        tmp_path, monkeypatch, sid, copy.deepcopy(history), "newq", "newa"
    )
    assert reloaded is not None
    assert _historical_user_contents(reloaded.context_messages) == [
        _LONG_PROMPT_PREFIX + "AAA",
        _LONG_PROMPT_PREFIX + "BBB",
    ], (
        "both historical inputs must reach the model context; got "
        f"{_historical_user_contents(reloaded.context_messages)}"
    )

    # A cold follow-up reads the persisted context back from disk and settles
    # on top of it: the loss reproduced on this second request.
    follow_up = _sync_http_send(
        tmp_path,
        monkeypatch,
        sid,
        copy.deepcopy(reloaded.context_messages),
        "q2",
        "a2",
        reseed=False,
    )
    assert follow_up is not None
    for label, rows in (
        ("model context", follow_up.context_messages),
        ("display transcript", follow_up.messages),
    ):
        assert _historical_user_contents(rows) == [
            _LONG_PROMPT_PREFIX + "AAA",
            _LONG_PROMPT_PREFIX + "BBB",
        ], (
            f"the cold follow-up must retain both distinct historical inputs in "
            f"the {label}; got {_historical_user_contents(rows)}"
        )


def test_dedup_keeps_distinct_model_content_that_shares_the_first_500_chars():
    """The dedup's own comparison must see the complete model-visible content."""
    from api.streaming import _deduplicate_context_messages

    history = _long_history("BBB")
    out = _deduplicate_context_messages(copy.deepcopy(history))
    assert _contents(out) == [
        _LONG_PROMPT_PREFIX + "AAA",
        "A1",
        _LONG_PROMPT_PREFIX + "BBB",
        "A2",
    ], (
        "two rows whose model-visible content differs past character 500 are "
        f"distinct turns; got {_contents(out)}"
    )


def test_dedup_still_collapses_a_genuine_long_replay():
    """Control: an identical long row is still one occurrence."""
    from api.streaming import _deduplicate_context_messages

    history = _long_history("AAA")
    out = _deduplicate_context_messages(copy.deepcopy(history))
    assert _contents(out) == [_LONG_PROMPT_PREFIX + "AAA", "A1", "A2"], (
        "an id-less replay carrying byte-identical content must still collapse; "
        f"got {_contents(out)}"
    )


# ── #8574 review (nesquena-hermes 2026-12-09) ────────────────────────────
#
# The earlier historical user row names its own turn with an active-turn
# token but carries NO stable id; the later historical row repeats the same
# text at a DIFFERENT timestamp and DOES carry valid id 3. The ownership
# reconcile deliberately keeps the earlier row id-less (its token already
# names its turn), so the identity dedup's per-key ownership list held only
# ``None`` and rejected the later valid owner: the persisted model context
# lost that later historical input while the display transcript kept it.
# ─────────────────────────────────────────────────────────────────────────

_P3_IDLESS_TOKEN_THEN_OWNER_HISTORY = [
    {
        "role": "user",
        "content": "higher",
        "timestamp": 100.0,
        "_active_turn_token": "historical:100",
    },
    {"role": "assistant", "content": "guess 50", "timestamp": 101.0, "id": 2},
    {"role": "user", "content": "higher", "timestamp": 102.0, "id": 3},
    {"role": "assistant", "content": "guess 75", "timestamp": 103.0, "id": 4},
]


def test_reconcile_and_dedup_keep_a_later_owner_behind_an_idless_token_owner():
    """The later valid owner must survive behind an id-less token owner."""
    from api.streaming import _deduplicate_context_messages
    from api.streaming import _reconcile_prefix_occurrence_ownership

    reconciled = _reconcile_prefix_occurrence_ownership(
        copy.deepcopy(_P3_IDLESS_TOKEN_THEN_OWNER_HISTORY),
        [],
        {"token": "current:200", "text": "lower"},
    )
    assert _user_owner_pairs(reconciled) == [
        (None, "historical:100"),
        (3, None),
    ], (
        "the earlier token-bearing row keeps its id-less shape and the later "
        f"row keeps id 3; got owners={_user_owner_pairs(reconciled)}"
    )
    deduped = _deduplicate_context_messages(copy.deepcopy(reconciled))
    assert _user_owner_pairs(deduped) == [(None, "historical:100"), (3, None)], (
        "the later independent historical input must survive the identity "
        f"dedup; got owners={_user_owner_pairs(deduped)}"
    )
    assert _contents(deduped) == ["higher", "guess 50", "higher", "guess 75"], (
        f"the complete ordered context must survive; got {_contents(deduped)}"
    )


def test_reconcile_and_dedup_keep_multiple_owners_behind_an_idless_token_owner():
    """A third repeated prompt is independent of both retained owner shapes."""
    from api.streaming import _deduplicate_context_messages
    from api.streaming import _reconcile_prefix_occurrence_ownership

    history = [
        *copy.deepcopy(_P3_IDLESS_TOKEN_THEN_OWNER_HISTORY),
        {"role": "user", "content": "higher", "timestamp": 104.0, "id": 5},
        {"role": "assistant", "content": "guess 90", "timestamp": 105.0, "id": 6},
    ]
    reconciled = _reconcile_prefix_occurrence_ownership(
        copy.deepcopy(history),
        [],
        {"token": "current:200", "text": "lower"},
    )
    expected = [(None, "historical:100"), (3, None), (5, None)]
    assert _user_owner_pairs(reconciled) == expected, (
        f"the reconcile dropped a repeated owner: {_user_owner_pairs(reconciled)}"
    )
    deduped = _deduplicate_context_messages(copy.deepcopy(reconciled))
    assert _user_owner_pairs(deduped) == expected, (
        "the third valid owner must be independent of both the id-less token "
        f"owner and id 3; got {_user_owner_pairs(deduped)}"
    )
    assert _contents(deduped) == [
        "higher", "guess 50", "higher", "guess 75", "higher", "guess 90"
    ], f"the complete three-turn context must survive; got {_contents(deduped)}"


def test_sync_chat_keeps_a_later_owner_behind_an_idless_token_owner(
    tmp_path, monkeypatch
):
    """Over the real route and a cold load both ordered inputs survive."""
    sid = "i8574-p3-idless-token-then-owner"
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        sid,
        copy.deepcopy(_P3_IDLESS_TOKEN_THEN_OWNER_HISTORY),
        "lower",
        "guess 90",
    )
    assert reloaded is not None
    expected = ["higher", "guess 50", "higher", "guess 75", "lower", "guess 90"]
    assert _contents(reloaded.context_messages) == expected, (
        "the persisted model context must keep BOTH historical inputs and this "
        f"turn; got {_contents(reloaded.context_messages)}"
    )
    context_pairs = _user_owner_pairs(reloaded.context_messages)
    assert context_pairs[:2] == [(None, "historical:100"), (3, None)], (
        "the earlier token owner stays id-less and the later valid owner keeps "
        f"id 3, in order; got owners={context_pairs}"
    )
    assert _contents(reloaded.messages) == expected, (
        f"the display transcript must agree; got {_contents(reloaded.messages)}"
    )

    follow_up = _sync_http_send(
        tmp_path,
        monkeypatch,
        sid,
        copy.deepcopy(reloaded.context_messages),
        "done",
        "finished",
        reseed=False,
    )
    assert follow_up is not None
    follow_pairs = _user_owner_pairs(follow_up.context_messages)
    assert follow_pairs[:2] == [(None, "historical:100"), (3, None)], (
        "a cold follow-up must keep the same ordered ownership set; got "
        f"owners={follow_pairs}"
    )
    assert _contents(follow_up.context_messages) == expected + ["done", "finished"], (
        "the cold follow-up context must be the retained history in order "
        f"followed by the new exchange; got {_contents(follow_up.context_messages)}"
    )


def test_dedup_collapses_an_idless_token_copy_that_has_no_clock():
    """Control: without a clock, a token-bearing copy is still one occurrence.

    The cancel/state-db projection can carry the SAME row twice — one copy
    id-less with the turn token, the other with a durable id, both with no
    timestamp. A valid id alone must not turn that pair into two turns: the
    missing clock cannot separate two occurrences, so the legacy collapse
    stands.
    """
    from api.streaming import _deduplicate_context_messages

    rows = [
        {"role": "user", "content": "PRIOR_Q1", "_active_turn_token": "s1:1"},
        {
            "role": "user",
            "content": "PRIOR_Q1",
            "id": 1,
            "_source": "state_db",
        },
    ]
    out = _deduplicate_context_messages(copy.deepcopy(rows))
    assert _contents(out) == ["PRIOR_Q1"], (
        "an id-less token copy with no clock is a replay of the same row, not "
        f"an independent occurrence; got {_contents(out)}"
    )
    assert out[0].get("_active_turn_token") == "s1:1" and "id" not in out[0], (
        f"the retained row must stay the token-bearing first copy; got {out[0]}"
    )


# ── #6310 maintainer acceptance: both stale-user repair paths ────────────
#
# The installed Agent's role-sequence repair can concatenate the prior
# user context with the submitted current turn as ``<stale>\n\n<current>``.
# Two return shapes reach the WebUI's repair sites, and the maintainer's
# August-14 contract requires BOTH to keep one shared current-row identity
# across model context and display:
#
#   boundary    — the merged row sits AT the previous-context boundary (the
#                 unanswered tail row is replaced), so
#                 ``_settle_existing_current_turn_user_row`` /
#                 ``_proven_tail_merge_exchange`` own the current row;
#   full-prefix — the whole projection is echoed and the merged row is
#                 appended after it, so
#                 ``_messages_have_prefix(result, previous_context)`` holds
#                 and the current turn is the proven suffix.
#
# Each shape is driven over the REAL synchronous route, then cold-reloaded
# and settled a SECOND time (a real follow-up ``POST /api/chat`` with no
# re-seed), which is the "subsequent settlement" the acceptance text
# demands: the identity the repair established must survive it.

_STALE_PRIOR_TAIL = "please use the larger context model"
_STALE_CURRENT_TURN = "can you summarize the release blockers?"
_STALE_POLLUTED = f"{_STALE_PRIOR_TAIL}\n\n{_STALE_CURRENT_TURN}"
_STALE_FIRST_ANSWER = "sure, checking that now."
_STALE_FOLLOW_UP = "and the migration window?"
_STALE_SECOND_ANSWER = "the window is Tuesday 02:00 UTC."
_STALE_HISTORY = [
    {"role": "user", "content": "earlier question", "timestamp": 0.0, "id": 10},
    {"role": "assistant", "content": "earlier answer", "timestamp": 1.0, "id": 11},
    {"role": "user", "content": _STALE_PRIOR_TAIL, "timestamp": 2.0, "id": 20},
]
_STALE_EXPECTED_ORDER = [
    "earlier question",
    "earlier answer",
    _STALE_PRIOR_TAIL,
    _STALE_CURRENT_TURN,
    _STALE_FIRST_ANSWER,
    _STALE_FOLLOW_UP,
    _STALE_SECOND_ANSWER,
]


def _install_stale_user_agent(monkeypatch, sid, shape):
    """Substitute the fake Agent so the FIRST turn's user row is stale-merged.

    ``shape`` selects which repair path the Agent's return drives
    (``boundary`` or ``full-prefix``); ``clean`` is the positive control
    whose turns are never polluted. Only the first turn carries the merge —
    the follow-up returns an ordinary current row, so the subsequent
    settlement measures whether the identity the repair established
    survived it rather than re-running the repair.
    """
    original_setitem = monkeypatch.setitem
    turns = []

    def setitem(mapping, key, value):
        if mapping is sys.modules and key == "run_agent":
            turns.append(1)
            first_turn = len(turns) == 1
            answer = _STALE_FIRST_ANSWER if first_turn else _STALE_SECOND_ANSWER
            parent = _agent_class(sid, answer)
            if shape != "clean" and first_turn:

                class StaleUserAgent(parent):
                    def run_conversation(self, **kwargs):
                        result = super().run_conversation(**kwargs)
                        msgs = result["messages"]
                        if shape == "boundary":
                            # The Agent's consecutive-user repair folds the
                            # unanswered tail INTO the current row and drops
                            # the standalone tail row: the merged row lands
                            # at the previous-context boundary.
                            msgs[-3] = {"role": "user", "content": _STALE_POLLUTED}
                            del msgs[-2]
                            result["current_turn_user_idx"] = len(msgs) - 2
                        else:
                            # The whole projection is echoed and the merged
                            # current row is appended after it.
                            msgs[-2]["content"] = _STALE_POLLUTED
                        return result

                value = SimpleNamespace(AIAgent=StaleUserAgent)
            else:
                value = SimpleNamespace(AIAgent=parent)
        return original_setitem(mapping, key, value)

    monkeypatch.setattr(monkeypatch, "setitem", setitem)


def _stale_user_rows(rows, content):
    return [
        r
        for r in rows or []
        if isinstance(r, dict) and r.get("role") == "user" and r.get("content") == content
    ]


def _assert_shared_current_row(reloaded, content, label):
    """Model context and display must carry ONE shared row for ``content``.

    Pins the August-14 identity contract on a single current row: the same
    integer id on both surfaces (never ``id=None`` in context while display
    holds an integer), the same active-turn token, and the same row (same
    position) — not merely the same text.
    """
    context = reloaded.context_messages
    display = reloaded.messages
    context_rows = _stale_user_rows(context, content)
    display_rows = _stale_user_rows(display, content)
    assert len(context_rows) == 1, (
        f"the model context must carry exactly one {label} row; got "
        f"{_contents(context)}"
    )
    assert len(display_rows) == 1, (
        f"the display transcript must carry exactly one {label} row; got "
        f"{_contents(display)}"
    )
    context_row = context_rows[0]
    display_row = display_rows[0]
    assert type(context_row.get("id")) is int, (
        f"the {label} row must keep a stable integer id in the model context "
        f"(a deep-copied repair row with id=None desynchronises the surfaces); "
        f"got id={context_row.get('id')!r} in {_contents(context)}"
    )
    assert type(display_row.get("id")) is int, (
        f"the {label} row must keep a stable integer id on the display "
        f"surface; got id={display_row.get('id')!r} in {_contents(display)}"
    )
    assert context_row["id"] == display_row["id"], (
        f"model context and display must share ONE integer id for the {label} "
        f"row; context={context_row['id']!r} display={display_row['id']!r}"
    )
    assert (
        context_row.get("_active_turn_token") == display_row.get("_active_turn_token")
    ), (
        f"model context and display must carry the SAME active-turn token for "
        f"the {label} row; context={context_row.get('_active_turn_token')!r} "
        f"display={display_row.get('_active_turn_token')!r}"
    )
    context_idx = next(i for i, r in enumerate(context) if r is context_row)
    display_idx = next(i for i, r in enumerate(display) if r is display_row)
    assert context_idx == display_idx, (
        f"the {label} row must be the SAME row (same position) in model "
        f"context and display; context index={context_idx} display "
        f"index={display_idx} context={_contents(context)} "
        f"display={_contents(display)}"
    )


def _assert_stale_user_surfaces_agree(reloaded, label):
    """Both surfaces must keep one chronological order, pollution-free."""
    context_contents = _contents(reloaded.context_messages)
    display_contents = _contents(reloaded.messages)
    assert context_contents == _STALE_EXPECTED_ORDER, (
        f"the model context must keep the repaired chronological order after "
        f"the {label} settle; got {context_contents}"
    )
    assert display_contents == _STALE_EXPECTED_ORDER, (
        f"the display transcript must keep the same chronological order as "
        f"the model context after the {label} settle; got {display_contents}"
    )
    for surface, rows in (
        ("model context", reloaded.context_messages),
        ("display", reloaded.messages),
    ):
        for row in rows:
            content = row.get("content") if isinstance(row, dict) else None
            assert _STALE_POLLUTED not in str(content), (
                f"the stale-merged <prior tail>\\n\\n<current> row must not "
                f"survive on the {surface} after the {label} settle; got "
                f"{content!r}"
            )


@pytest.mark.parametrize("shape", ["boundary", "full-prefix", "clean"])
def test_stale_user_repair_keeps_current_row_identity_across_settlement(
    tmp_path, monkeypatch, shape
):
    """#6310 acceptance: both stale-user repair paths, subsequent settlement.

    Request 1 drives a REAL ``POST /api/chat`` whose Agent returns the
    current user row as ``<stale>\\n\\n<current>`` in the shape the
    parametrized path owns. The persisted state is then cold-reloaded and
    settled a SECOND time by a real follow-up request. After that
    subsequent settlement the model context and the display transcript must
    still retain the SAME stable current-row identity — one integer id, one
    active-turn token, one row, one chronological order — for the repaired
    turn and for the follow-up turn. The ``clean`` parameter is the
    positive control: the same history with an unpolluted Agent must settle
    unchanged, so a regression on one path cannot hide behind the other.
    """
    sid = f"i6310-stale-user-{shape}"
    _install_stale_user_agent(monkeypatch, sid, shape)
    first = _sync_http_send(
        tmp_path,
        monkeypatch,
        sid,
        copy.deepcopy(_STALE_HISTORY),
        _STALE_CURRENT_TURN,
        _STALE_FIRST_ANSWER,
    )
    assert first is not None
    # Cold reload + subsequent settlement: a second real POST /api/chat into
    # the state request 1 persisted, with no re-seed.
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        sid,
        first.context_messages,
        _STALE_FOLLOW_UP,
        _STALE_SECOND_ANSWER,
        reseed=False,
    )
    assert reloaded is not None
    _assert_stale_user_surfaces_agree(reloaded, shape)
    _assert_shared_current_row(reloaded, _STALE_CURRENT_TURN, "repaired stale-user")
    _assert_shared_current_row(reloaded, _STALE_FOLLOW_UP, "follow-up")
    if shape != "clean":
        # The repair must actually have fired on the polluted turn: the
        # prior tail is retained as history and the current turn is the
        # clean submitted prompt on BOTH surfaces.
        for surface, rows in (
            ("model context", reloaded.context_messages),
            ("display", reloaded.messages),
        ):
            contents = _contents(rows)
            assert contents.count(_STALE_PRIOR_TAIL) == 1, (
                f"the prior user tail must be retained exactly once as "
                f"history on the {surface}; got {contents}"
            )
            assert contents.count(_STALE_CURRENT_TURN) == 1, (
                f"the repaired current turn must appear exactly once on the "
                f"{surface}; got {contents}"
            )


# ── PR #8658 Greptile P1 regressions ───────────────────────────────────


def _same_text_image_history(first_image, second_image):
    """Legacy image turns with no saved id or clock and identical text."""
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "compare these images"},
                {"type": "image_url", "image_url": {"url": first_image}},
            ],
        },
        {"role": "assistant", "content": "first image answer"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "compare these images"},
                {"type": "image_url", "image_url": {"url": second_image}},
            ],
        },
        {"role": "assistant", "content": "second image answer"},
    ]


def test_dedup_keeps_same_text_legacy_turns_with_different_images():
    """The model-facing key must include structured image content."""
    from api.streaming import _deduplicate_context_messages

    history = _same_text_image_history(
        "data:image/png;base64,AAAA", "data:image/png;base64,BBBB"
    )
    out = _deduplicate_context_messages(copy.deepcopy(history))
    assert _contents(out) == _contents(history), (
        "same-text legacy user turns carrying different images are distinct "
        f"model inputs; got {_contents(out)}"
    )


def test_sync_chat_persists_same_text_legacy_turns_with_different_images(
    tmp_path, monkeypatch
):
    """The real sync route must persist both image-bearing historical turns."""
    history = _same_text_image_history(
        "data:image/png;base64,AAAA", "data:image/png;base64,BBBB"
    )
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8658-distinct-legacy-images",
        copy.deepcopy(history),
        "what changed?",
        "the second image changed",
    )
    assert reloaded is not None
    historical = _contents(reloaded.context_messages)[:4]
    assert historical == _contents(history), (
        "the persisted model context must keep both legacy image turns in "
        f"order; got {historical}"
    )


def _idless_token_owner_replay_history():
    """A, B, replay A, replay B with same text and same exact clock."""
    first = _p2_user_row("repeat this prompt", 100.0, "turn-a", 1)
    second = _p2_user_row("repeat this prompt", 100.0, "turn-b")
    return [
        first,
        {"role": "assistant", "content": "answer a", "id": 2},
        second,
        {"role": "assistant", "content": "answer b", "id": 3},
        copy.deepcopy(first),
        {"role": "assistant", "content": "answer a", "id": 2},
        copy.deepcopy(second),
        {"role": "assistant", "content": "answer b", "id": 3},
    ]


def test_dedup_finds_retained_idless_owner_by_turn_token_after_replay():
    """Replaying A must not hide B's retained id-less row from replay B."""
    from api.streaming import _deduplicate_context_messages

    out = _deduplicate_context_messages(_idless_token_owner_replay_history())
    assert _contents(out) == [
        "repeat this prompt",
        "answer a",
        "repeat this prompt",
        "answer b",
    ], f"the retained B owner must be found instead of appended; got {_contents(out)}"
    assert _user_owner_pairs(out) == [(1, "turn-a"), (None, "turn-b")], (
        f"one retained row per original turn must survive; got {_user_owner_pairs(out)}"
    )


def test_sync_chat_does_not_persist_replayed_prompt_twice(tmp_path, monkeypatch):
    """The real sync route must save A, B rather than A, B, B."""
    reloaded = _sync_http_send(
        tmp_path,
        monkeypatch,
        "i8658-idless-token-owner-replay",
        _idless_token_owner_replay_history(),
        "next prompt",
        "next answer",
    )
    assert reloaded is not None
    assert _contents(reloaded.context_messages) == [
        "repeat this prompt",
        "answer a",
        "repeat this prompt",
        "answer b",
        "next prompt",
        "next answer",
    ], f"the persisted context duplicated the replayed prompt; got {_contents(reloaded.context_messages)}"
