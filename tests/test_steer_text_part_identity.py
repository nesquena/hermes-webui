from api.streaming import _steer_deleted_identity


def test_text_part_list_identity_matches_plain_text():
    # Greptile 0/5 #28: a steer stored as a text-part list must normalize
    # to the same identity as the plain string, or the delete endpoint
    # (which used str() on the list) never matches it.
    assert _steer_deleted_identity([{"type": "text", "text": "continue"}]) == \
        _steer_deleted_identity("continue")
    assert _steer_deleted_identity(
        [{"type": "text", "text": "[OUT-OF-BAND USER MESSAGE] steer x [/OUT-OF-BAND USER MESSAGE]"}]
    ) == _steer_deleted_identity("steer x")
