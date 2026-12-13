"""Regression tests: a compression lineage must paint ONE sidebar row.

A conversation that compacts more than once leaves several messageful session
rows in one lineage. They inherit the same title from the same opening prompt,
and because compaction rewrites the head of the transcript the older segment is
NOT a prefix of the newer one. The sidebar therefore used to paint the same
headline twice with different transcripts behind each row.

``api.models._collapse_superseded_compression_segments_for_sidebar`` flags every
older messageful segment; the sidebar builder
(``api.routes._collapse_compression_lineage_rows``) drops the flagged rows,
leaving the newest segment — the tip the user continues — as the single visible
row. Rows are never deleted: they stay in the index, remain openable by session
id, and stay matchable by /api/sessions/search, which shares all_sessions().
"""

import os

import pytest

from api import models


def _row(sid, *, parent=None, msgs=10, ts=1.0, snapshot=False, live=False,
         source=None, reexposed_snapshot=False, end_reason=None, profile=None,
         segments=None):
    row = {
        "session_id": sid,
        "message_count": msgs,
        "updated_at": ts,
        "last_message_at": ts,
        "pre_compression_snapshot": snapshot,
    }
    if parent:
        row["parent_session_id"] = parent
    if source:
        row["session_source"] = source
    if end_reason:
        row["end_reason"] = end_reason
    if profile:
        row["profile"] = profile
    if segments:
        row["_compression_segment_count"] = segments
    if live:
        row["active_stream_id"] = "stream-1"
    if reexposed_snapshot:
        row["_show_pre_compression_snapshot"] = True
    return row


def _ids(rows):
    return sorted(str(r["session_id"]) for r in rows)


def _visible(rows):
    """Rows the sidebar actually paints (default-hidden ones removed)."""
    return [r for r in rows if not models._hide_from_default_sidebar(r)]


def _collapse(rows):
    """Mirror api.routes._collapse_compression_lineage_rows (flag, then drop).

    Mutates ``rows`` in place so callers can inspect what survived, matching how
    the sidebar builder replaces its scoped row list.
    """
    flagged = models._collapse_superseded_compression_segments_for_sidebar(rows)
    rows[:] = [r for r in flagged if not r.pop("_superseded_compression_segment", False)]
    return rows


@pytest.fixture(autouse=True)
def _clean_env():
    before = os.environ.pop("HERMES_WEBUI_COLLAPSE_LINEAGE", None)
    yield
    if before is None:
        os.environ.pop("HERMES_WEBUI_COLLAPSE_LINEAGE", None)
    else:
        os.environ["HERMES_WEBUI_COLLAPSE_LINEAGE"] = before


def test_chain_of_three_keeps_only_the_tip():
    rows = [
        _row("tip", parent="mid", msgs=30, ts=30.0),
        _row("mid", parent="old", msgs=20, ts=20.0),
        _row("old", msgs=10, ts=10.0, snapshot=True),
    ]
    _collapse(rows)
    # 'mid' is dropped as superseded; 'old' survives the model list but is hidden
    # from the sidebar by the pre-existing pre-compression snapshot rule.
    assert _ids(rows) == ["old", "tip"]
    assert _ids(_visible(rows)) == ["tip"]


def test_tip_is_the_newest_segment_not_the_fullest():
    rows = [
        _row("older-but-fatter", msgs=99, ts=10.0, end_reason="compression"),
        _row("newer-tip", parent="older-but-fatter", msgs=5, ts=20.0),
    ]
    _collapse(rows)
    assert _ids(rows) == ["newer-tip"]


def test_collapse_leaves_no_internal_flag_on_survivors():
    rows = [
        _row("tip", parent="mid", msgs=30, ts=30.0),
        _row("mid", msgs=20, ts=20.0, end_reason="compression"),
    ]
    _collapse(rows)
    assert all("_superseded_compression_segment" not in r for r in rows)


def test_live_row_exempts_its_whole_lineage():
    rows = [
        _row("tip", parent="mid", msgs=30, ts=30.0, live=True),
        _row("mid", msgs=20, ts=20.0, end_reason="compression"),
    ]
    _collapse(rows)
    assert _ids(_visible(rows)) == ["mid", "tip"]


def test_pending_turn_exempts_its_whole_lineage():
    rows = [
        _row("tip", parent="mid", msgs=30, ts=30.0),
        _row("mid", msgs=20, ts=20.0, end_reason="compression"),
    ]
    rows[1]["pending_user_message"] = "half-typed turn"
    _collapse(rows)
    assert _ids(_visible(rows)) == ["mid", "tip"]


def test_branch_fork_is_its_own_lineage():
    rows = [
        _row("forked", parent="base", msgs=30, ts=30.0, source="fork"),
        _row("base", msgs=20, ts=20.0, end_reason="compression"),
    ]
    _collapse(rows)
    assert _ids(_visible(rows)) == ["base", "forked"]


def test_reexposed_fuller_snapshot_is_left_alone():
    """The split-brain case: a fuller snapshot was deliberately re-shown."""
    rows = [
        _row("tip", parent="snap", msgs=10, ts=30.0),
        _row("snap", msgs=99, ts=10.0, snapshot=True, reexposed_snapshot=True),
    ]
    _collapse(rows)
    assert _ids(_visible(rows)) == ["snap", "tip"]


def test_single_messageful_row_is_untouched():
    rows = [_row("only", msgs=5, ts=5.0)]
    _collapse(rows)
    assert _ids(_visible(rows)) == ["only"]


def test_unrelated_sessions_are_untouched():
    rows = [_row("a", msgs=5, ts=5.0), _row("b", msgs=5, ts=4.0)]
    _collapse(rows)
    assert _ids(_visible(rows)) == ["a", "b"]


def test_empty_lineage_segments_do_not_trigger_collapse():
    rows = [
        _row("tip", parent="empty", msgs=5, ts=5.0),
        _row("empty", msgs=0, ts=4.0, end_reason="compression"),
    ]
    _collapse(rows)
    assert _ids(rows) == ["empty", "tip"]


def test_env_kill_switch_disables_the_collapse(monkeypatch):
    monkeypatch.setenv("HERMES_WEBUI_COLLAPSE_LINEAGE", "0")
    rows = [
        _row("tip", parent="mid", msgs=30, ts=30.0),
        _row("mid", msgs=20, ts=20.0, end_reason="compression"),
    ]
    _collapse(rows)
    assert _ids(_visible(rows)) == ["mid", "tip"]


def test_a_lineage_without_compression_evidence_is_untouched():
    """An ordinary parent/child pair is not a compression lineage.

    A delegated child whose ``relationship_type`` has not been enriched yet looks
    like a plain row naming its parent. Collapsing there dropped the parent and
    stranded the child in neither sidebar group (#8791).
    """
    rows = [
        _row("kid", parent="parent", msgs=2, ts=20.0),
        _row("parent", msgs=2, ts=10.0),
    ]
    _collapse(rows)
    assert _ids(_visible(rows)) == ["kid", "parent"]


def test_two_profiles_sharing_a_lineage_root_keep_their_own_tips():
    """One profile's tip must never be flagged in the other's place (#8791).

    Both rows carry the SAME explicit lineage root, so they land in one group
    unless profile is part of the grouping key. With separate roots this test
    passed even with profile removed from the key, which is the regression it
    claims to cover.
    """
    rows = [
        _row("beta-tip", msgs=2, ts=50.0, profile="beta", segments=2),
        _row("alpha-tip", msgs=2, ts=20.0, profile="default", segments=2),
    ]
    for row in rows:
        row["_lineage_root_id"] = "shared-root"
    _collapse(rows)
    assert _ids(_visible(rows)) == ["alpha-tip", "beta-tip"]


def test_collapse_stays_inside_one_profile():
    rows = [
        _row("beta-mid", msgs=2, ts=40.0, profile="beta", end_reason="compression"),
        _row("beta-tip", parent="beta-mid", msgs=2, ts=50.0, profile="beta"),
        _row("alpha-mid", msgs=2, ts=10.0, profile="default", end_reason="compression"),
        _row("alpha-tip", parent="alpha-mid", msgs=2, ts=20.0, profile="default"),
    ]
    _collapse(rows)
    assert _ids(_visible(rows)) == ["alpha-tip", "beta-tip"]


def test_reexposed_snapshot_exemption_survives_the_internal_flag_strip():
    """The exemption must still hold on the path the sidebar builder takes.

    ``all_sessions()`` strips ``_show_pre_compression_snapshot`` before it
    returns, and the sidebar builder collapses only afterwards. Reading the
    stripped flag inside the collapse made this exemption unreachable, so a
    deliberately re-exposed fuller snapshot was collapsed away anyway.
    """
    rows = [
        _row("tip", parent="snap", msgs=10, ts=30.0),
        _row("snap", msgs=99, ts=10.0, snapshot=True),
        _row("mid", parent="snap", msgs=20, ts=20.0, end_reason="compression"),
    ]
    rows[1]["_show_pre_compression_snapshot"] = True
    models._strip_sidebar_internal_flags(rows)
    assert all("_show_pre_compression_snapshot" not in r for r in rows)
    out = models._collapse_superseded_compression_segments_for_sidebar(rows)
    assert not [r for r in out if r.get("_superseded_compression_segment")]


def test_sidebar_builder_strips_the_exemption_flag_from_its_rows():
    """The carried decision is internal and must not reach the response."""
    from api import routes

    rows = [
        _row("tip", parent="snap", msgs=10, ts=30.0),
        _row("snap", msgs=99, ts=10.0, snapshot=True),
    ]
    rows[1]["_lineage_collapse_exempt"] = True
    out = routes._collapse_compression_lineage_rows(rows)
    assert all("_lineage_collapse_exempt" not in r for r in out)
    assert _ids(out) == ["snap", "tip"]
