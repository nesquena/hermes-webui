"""#7219: ``/api/session/import_cli`` must refresh a sidecar after context compression.

The refresh guard accepted a transcript of a different length only when the stored
rows were a value *prefix* of the fresh ones (or, at equal length, when the fresh
rows only added CLI tool metadata). Context compaction does not produce a prefix:
``ContextCompressor._assemble_compressed`` (agent/context_compressor.py) builds

    head (system + protected first rows) + SUMMARY row + tail (protected last rows)

so the row at the first summarized index is the handoff summary while the stored
row there is still the first original turn. The refreshed transcript is therefore
*shorter*, never a prefix, and ``changed`` stayed ``False``: the sidecar was never
replaced and the WebUI view stayed frozen on the pre-compression transcript —
the symptom #7219 reports.

These cases drive the real ``_handle_session_import_cli`` with the shapes the real
assembly produces (standalone summary row, and the ``merge_into_tail`` carrier that
folds the summary into a retained row). Only the CLI store, the profile gates and
the response sink are stubbed.

Behaviour pinned here:
* a compression assembly is accepted, and the sidecar is rebuilt from it;
* a hybrid session that lost a WebUI turn is still refused (the guard's original
  job — a WebUI-added turn must never be dropped silently);
* a plain truncation with no compaction marker is refused (a shorter transcript
  alone is not proof of compression);
* the growth and equal-length-enrichment paths keep working.

A later compression of an already-compressed session decays ``protect_first_n``
to zero, leaving a head of only the system row instead of the system row plus
protected first turns.
"""

from __future__ import annotations

from types import SimpleNamespace

SUMMARY_TEXT = "[context compaction summary] earlier turns condensed"
SUMMARY_END_MARKER = (
    "--- END OF CONTEXT SUMMARY — respond to the message below, not the summary above ---"
)
MERGED_PRIOR_CONTEXT_HEADER = "[PRIOR CONTEXT — for reference only; not a new message]"
MERGED_SUMMARY_DELIMITER = "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]"


def _transcript() -> list[dict]:
    """Nine stored rows: system prompt plus four user/assistant exchanges."""
    rows = [{"role": "system", "content": "sys prompt", "timestamp": 0.5}]
    for idx, role in enumerate(("user", "assistant") * 4, start=1):
        rows.append({"role": role, "content": f"turn {idx} ({role})", "timestamp": float(idx)})
    return rows


def _summary_row(summary_role: str = "assistant") -> dict:
    return {
        "role": summary_role,
        "content": SUMMARY_TEXT + "\n\n" + SUMMARY_END_MARKER,
        "_compressed_summary": True,
        "_compressed_summary_has_user_turn": False,
        "timestamp": 4.75,
    }


def _compressed_assembly(
    existing: list[dict], *, head: int = 2, tail: int = 4, merge_into_tail: bool = False
) -> list[dict]:
    """Mirror ``ContextCompressor._assemble_compressed`` on an already-stored transcript."""
    head_rows = [dict(row) for row in existing[:head]]
    tail_rows = [dict(row) for row in existing[-tail:]]
    for row in tail_rows:
        row["_compaction_tail"] = True
    if merge_into_tail:
        carrier = tail_rows[0]
        carrier["content"] = (
            MERGED_PRIOR_CONTEXT_HEADER
            + "\n"
            + str(carrier["content"])
            + "\n\n"
            + MERGED_SUMMARY_DELIMITER
            + "\n\n"
            + SUMMARY_TEXT
            + "\n\n"
            + SUMMARY_END_MARKER
        )
        carrier["_compressed_summary"] = True
        carrier["_compressed_summary_has_user_turn"] = False
        return head_rows + tail_rows
    return head_rows + [_summary_row()] + tail_rows


def _run_refresh(monkeypatch, existing_messages: list[dict], fresh_messages: list[dict]):
    """Drive the real import refresh; return (session, saved_calls, payload)."""
    import api.routes as routes

    existing = SimpleNamespace(
        session_id="issue7219-cli-refresh",
        profile="default",
        messages=[dict(row) for row in existing_messages],
        source_tag="cli",
        raw_source="cli",
        session_source="cli",
        source_label="CLI",
        parent_session_id=None,
        read_only=False,
        compact=lambda: {"session_id": "issue7219-cli-refresh"},
    )
    saved: list[dict] = []
    existing.save = lambda **kwargs: saved.append(kwargs)

    monkeypatch.setattr(routes.Session, "load", lambda _sid: existing)
    monkeypatch.setattr(routes, "_refuse_cross_profile_import_cli_before_load", lambda *_a, **_k: False)
    monkeypatch.setattr(routes, "_import_cli_existing_session_refusal", lambda *_a, **_k: False)
    monkeypatch.setattr(routes, "_resolve_cli_import_metadata", lambda *_a, **_k: {})
    monkeypatch.setattr(routes, "get_cli_session_messages", lambda *_a, **_k: fresh_messages)
    monkeypatch.setattr(routes, "_is_subagent_child_session_id", lambda _sid: False)
    monkeypatch.setattr(routes, "publish_session_list_changed", lambda *_a, **_k: None)
    monkeypatch.setattr(routes, "public_session_projection", lambda payload: payload)
    captured: dict = {}
    monkeypatch.setattr(
        routes, "j", lambda _handler, payload, **_kwargs: captured.setdefault("payload", payload)
    )

    routes._handle_session_import_cli(None, {"session_id": existing.session_id})
    return existing, saved, captured.get("payload")


def test_compressed_assembly_replaces_the_frozen_sidecar(monkeypatch):
    """head + standalone SUMMARY + tail is a legitimate compression of the stored rows."""
    stored = _transcript()
    fresh = _compressed_assembly(stored)

    existing, saved, payload = _run_refresh(monkeypatch, stored, fresh)

    assert existing.messages == fresh
    assert saved == [{"touch_updated_at": False}]
    assert payload["imported"] is False


def test_compression_summary_merged_into_a_tail_carrier_refreshes(monkeypatch):
    """merge_into_tail folds the summary into a retained row; the live text still survives."""
    stored = _transcript()
    fresh = _compressed_assembly(stored, merge_into_tail=True)

    existing, saved, payload = _run_refresh(monkeypatch, stored, fresh)

    assert existing.messages == fresh
    assert saved == [{"touch_updated_at": False}]


def test_hybrid_session_webui_turn_survives_a_compressed_cli_refresh(monkeypatch):
    """A WebUI-added turn the CLI source never saw must not be dropped silently."""
    stored = _transcript()
    stored.append({"role": "user", "content": "sent from the WebUI", "timestamp": 99.0})
    fresh = _compressed_assembly(stored[:-1])

    existing, saved, payload = _run_refresh(monkeypatch, stored, fresh)

    assert existing.messages == stored
    assert saved == []


def test_truncation_without_a_compaction_marker_is_refused(monkeypatch):
    """A shorter transcript alone is not proof of compaction — keep the guard fail-closed."""
    stored = _transcript()
    fresh = [dict(row) for row in stored[:5]]

    existing, saved, payload = _run_refresh(monkeypatch, stored, fresh)

    assert existing.messages == stored
    assert saved == []


def test_compression_with_a_diverging_head_is_refused(monkeypatch):
    """A rewrite inside the protected head is divergence, not compaction."""
    stored = _transcript()
    fresh = _compressed_assembly(stored)
    fresh[1] = dict(fresh[1], content="a different first user turn")

    existing, saved, payload = _run_refresh(monkeypatch, stored, fresh)

    assert existing.messages == stored
    assert saved == []


def test_compression_that_swallows_a_webui_row_is_refused(monkeypatch):
    """The stored tail must be the assembly's tail — an extra stored row means a lost turn."""
    stored = _transcript()
    stored.insert(6, {"role": "assistant", "content": "WebUI-only reply", "timestamp": 5.5})
    fresh = _compressed_assembly(_transcript())

    existing, saved, payload = _run_refresh(monkeypatch, stored, fresh)

    assert existing.messages == stored
    assert saved == []


def test_growing_prefix_refresh_still_applies(monkeypatch):
    """Regression control: the pre-existing growth path is untouched."""
    stored = _transcript()
    fresh = [dict(row) for row in stored]
    fresh.append({"role": "assistant", "content": "a fresh CLI reply", "timestamp": 10.0})

    existing, saved, payload = _run_refresh(monkeypatch, stored, fresh)

    assert existing.messages == fresh
    assert saved == [{"touch_updated_at": False}]


def test_equal_length_tool_metadata_enrichment_still_applies(monkeypatch):
    """Regression control: the #1772 same-length enrichment still rebuilds the sidecar."""
    stored = [
        {"role": "user", "content": "run it", "timestamp": 1.0},
        {"role": "assistant", "content": "", "timestamp": 2.0},
        {"role": "tool", "content": '{"output": "ok"}', "timestamp": 3.0},
    ]
    fresh = [
        dict(stored[0]),
        {
            "role": "assistant",
            "content": "",
            "timestamp": 2.0,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "terminal", "arguments": '{"command": "printf ok"}'},
                }
            ],
        },
        dict(stored[2], tool_call_id="call_1", tool_name="terminal"),
    ]

    existing, saved, payload = _run_refresh(monkeypatch, stored, fresh)

    assert existing.messages == fresh
    assert saved == [{"touch_updated_at": False}]


def test_later_compression_with_a_decayed_head_refreshes(monkeypatch):
    """A second compression decays the protected head to the system row only and still refreshes."""
    stored = _compressed_assembly(_transcript(), head=3, tail=4)
    fresh = _compressed_assembly(stored, head=1, tail=4)

    existing, saved, payload = _run_refresh(monkeypatch, stored, fresh)

    assert existing.messages == fresh
    assert saved == [{"touch_updated_at": False}]


def test_later_compression_merged_into_a_tail_carrier_refreshes(monkeypatch):
    """A second compression with merge_into_tail and a decayed head still refreshes."""
    stored = _compressed_assembly(_transcript(), head=3, tail=4)
    fresh = _compressed_assembly(stored, head=1, tail=4, merge_into_tail=True)

    existing, saved, payload = _run_refresh(monkeypatch, stored, fresh)

    assert existing.messages == fresh
    assert saved == [{"touch_updated_at": False}]


def test_first_compression_with_a_protected_head_still_refreshes(monkeypatch):
    """Control: the non-decayed first compression (head=3, tail=4) continues to refresh."""
    stored = _transcript()
    fresh = _compressed_assembly(stored, head=3, tail=4)

    existing, saved, payload = _run_refresh(monkeypatch, stored, fresh)

    assert existing.messages == fresh
    assert saved == [{"touch_updated_at": False}]


def test_later_compression_that_would_drop_a_webui_turn_is_refused(monkeypatch):
    """A second compression must still be refused if it would drop a WebUI-authored turn."""
    first = _compressed_assembly(_transcript(), head=3, tail=4)
    stored = first + [{"role": "user", "content": "sent from the WebUI", "timestamp": 99.0}]
    fresh = _compressed_assembly(first, head=1, tail=4)

    existing, saved, payload = _run_refresh(monkeypatch, stored, fresh)

    assert existing.messages == stored
    assert saved == []


def test_later_compression_with_a_rewritten_decayed_head_is_refused(monkeypatch):
    """A second compression whose decayed system-row head was rewritten is refused."""
    stored = _compressed_assembly(_transcript(), head=3, tail=4)
    fresh = _compressed_assembly(stored, head=1, tail=4)
    fresh[0] = dict(fresh[0], content="rewritten system prompt")

    existing, saved, payload = _run_refresh(monkeypatch, stored, fresh)

    assert existing.messages == stored
    assert saved == []
