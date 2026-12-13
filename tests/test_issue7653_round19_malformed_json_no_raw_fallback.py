"""#7653 round 19 — malformed JSON-shaped input must not reach the raw-prose fallback.

The re-review at ``1e06bfaa7`` verified the occurrence repairs and left one
conservative-classification requirement unmet::

    _tool_result_is_error('terminal', '{"exit_code": 0, "error": null} trailing')
    # Actual: True
    # Expected conservative fallback: False

Cause: ``_decode_tool_result_payload()`` rejects malformed JSON-like input by
returning ``None`` — its docstring promises "Never fall back to a substring
scan here — a truncated payload can still contain the literal ``\"error\"``
key text" — but ``_tool_result_is_error()`` treated every ``None`` the same
way and ran the raw-text substring heuristic on it. The literal ``"error"``
key alone was therefore enough to mark an unclassified result failed, which
contradicts both the helper's documented malformed-input behaviour and the
PR description. It is a pre-existing leftover, not a regression from the two
latest commits.

These tests drive the REAL production classifier; no mirrored copies.
"""

from __future__ import annotations

import json

from api.streaming import _tool_result_is_error


# ---------------------------------------------------------------------------
# Main assertion — the reviewer's exact input
# ---------------------------------------------------------------------------


def test_malformed_json_with_error_null_key_is_not_an_error():
    """A complete ``"error": null`` key plus trailing invalid text stays unclassified."""
    raw = '{"exit_code": 0, "error": null} trailing'
    assert _tool_result_is_error('terminal', raw) is False


def test_truncated_json_error_key_is_not_an_error():
    """A truncated payload carrying the ``"error"`` key must not be scanned."""
    assert _tool_result_is_error('terminal', '{"error": "boom"') is False


def test_malformed_json_failed_key_is_not_an_error():
    """The ``"failed"`` key text alone cannot classify a malformed payload."""
    assert _tool_result_is_error('terminal', '{"failed": true, "output"') is False


def test_malformed_json_error_prefix_is_not_an_error():
    """An ``Error``-looking JSON-shaped payload must not take the prose path."""
    assert _tool_result_is_error('terminal', '{"output": "Error: nope", ') is False


# ---------------------------------------------------------------------------
# Controls — the raw-prose fallback must survive for genuinely non-JSON text
# ---------------------------------------------------------------------------


def test_plain_error_prefixed_prose_still_fails():
    """Non-JSON prose keeps mirroring the Agent's ``Error`` prefix heuristic."""
    assert _tool_result_is_error('terminal', 'Error: something broke') is True


def test_plain_prose_with_error_marker_still_fails():
    """Non-JSON prose mentioning ``"error"`` still classifies as failed."""
    assert _tool_result_is_error('terminal', 'plain prose mentioning "error"') is True


def test_plain_prose_with_failed_marker_still_fails():
    """Non-JSON prose mentioning ``"failed"`` still classifies as failed."""
    assert _tool_result_is_error('terminal', 'output said "failed" to open') is True


def test_list_shaped_text_keeps_prose_fallback():
    """List text is not JSON-object-shaped, so the prose heuristic still applies."""
    assert _tool_result_is_error('terminal', '["error", "failed"]') is True


# ---------------------------------------------------------------------------
# Controls — valid structured classification must not regress
# ---------------------------------------------------------------------------


def test_structured_terminal_nonzero_exit_still_fails():
    """A real structured terminal failure keeps classifying."""
    raw = json.dumps({"output": "boom", "exit_code": 3, "error": None})
    assert _tool_result_is_error('terminal', raw) is True


def test_canonical_success_shape_still_succeeds():
    """``{"exit_code": 0, "error": null}`` — the happy path — stays green."""
    raw = json.dumps({"output": "hello-world", "exit_code": 0, "error": None})
    assert _tool_result_is_error('terminal', raw) is False


def test_explicit_success_true_override_is_authoritative():
    """The authoritative explicit ``success: True`` override must survive."""
    raw = json.dumps({"success": True, "error": "ignored"})
    assert _tool_result_is_error('some_tool', raw) is False


def test_explicit_is_error_true_still_fails():
    """An explicit ``is_error: true`` always fails."""
    raw = json.dumps({"is_error": True, "exit_code": 0})
    assert _tool_result_is_error('terminal', raw) is True


def test_success_false_still_fails():
    """``success: false`` still classifies as failed."""
    raw = json.dumps({"success": False, "error": "nope"})
    assert _tool_result_is_error('some_tool', raw) is True


def test_non_empty_error_value_still_fails():
    """A non-empty decoded ``error`` value still classifies."""
    raw = json.dumps({"error": "file not found"})
    assert _tool_result_is_error('some_tool', raw) is True


def test_dict_payload_is_unaffected():
    """A dict ``function_result`` bypasses decoding entirely and stays correct."""
    assert _tool_result_is_error('terminal', {"exit_code": 0, "error": None}) is False
    assert _tool_result_is_error('terminal', {"exit_code": 3, "error": None}) is True
