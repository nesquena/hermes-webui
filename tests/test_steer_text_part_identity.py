"""Steer text is display content, never an identity key."""
from api.streaming import _steer_composite_identity


def test_missing_steer_id_cannot_be_normalized_from_text():
    # Text-part lists and OOB frames may identify a row for rendering, but they
    # cannot turn an ID-less row into an identified steer.
    assert _steer_composite_identity("session-a", None) is None
    assert _steer_composite_identity(None, "steer-1") is None


def test_same_bare_id_is_distinct_across_sessions():
    assert _steer_composite_identity("session-a", "shared") == "session-a:shared"
    assert _steer_composite_identity("session-b", "shared") == "session-b:shared"
    assert _steer_composite_identity("session-a", "shared") != _steer_composite_identity("session-b", "shared")
