"""Regression coverage for the compact conversation-outline endpoint (#9789).

Two properties are locked in here:

1. SECURITY — the outline excerpt must never leak secret material. The excerpt
   is built by redacting the user message and then trimming to the panel's
   60-char window. Redacting the FULL message before trimming is what makes a
   long secret (e.g. a private-key block whose closing marker sits past the
   trim point) get scrubbed: the block redactor needs to see the closing marker
   to recognize the block. Truncating first would sever that marker, and the
   block redactor keeps an unterminated block verbatim. (The higher
   ``_redact_text`` pipeline is also backed by a hermes-agent layer that masks
   this on some interpreters; redacting the full message is the version-
   independent guarantee.) ``test_outline_excerpt_redacts_long_private_key``
   exercises the real ``api.helpers._redact_text`` the endpoint calls;
   ``test_block_redactor_requires_the_end_marker`` pins the block-redactor
   fragility the fix removes.

2. ORDER — ``test_outline_endpoint_redacts_before_trimming`` guards the endpoint
   source so the buggy truncate-then-redact ordering cannot silently return.

The background-warm stale-snapshot guard (rejectIfStale) is covered by
``tests/test_outline_warm_reject_if_stale.py`` (Node harness).
"""

from pathlib import Path

ROOT = Path(__file__).parent.parent
ROUTES_PY = (ROOT / "api" / "routes.py").read_text(encoding="utf-8")

# A realistic long OpenSSH private key: the body alone is well past the old
# 240-char truncation window, so its END marker falls outside a truncated prefix.
_PRIVATE_KEY_BODY = "AAAAE" + "vJ8kQ2mRbY3hN7pLwXcDeFgHiJkMnOpqrStUvWxyZ0123456789" * 8
_PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    + _PRIVATE_KEY_BODY
    + "\n-----END OPENSSH PRIVATE KEY-----"
)
_KEY_FRAGMENT = "vJ8kQ2mRbY3"  # a distinctive slice of the key body


def _outline_excerpt(message: str) -> str:
    """Reproduce the endpoint's excerpt computation exactly: redact the FULL
    message, collapse whitespace, trim to the 60-char panel window. This mirrors
    the ``?outline=1`` branch in ``_handle_session_get``."""
    from api.helpers import _redact_text
    redacted = _redact_text(message, _enabled=True)
    redacted = " ".join(redacted.split())
    return redacted[:60] + ("…" if len(redacted) > 60 else "")


def test_outline_excerpt_redacts_long_private_key():
    """The endpoint's redact-then-trim excerpt must not leak the key.

    A private key longer than any trim window is fully scrubbed because the
    redactor sees the whole block (BEGIN + END markers) before trimming.
    """
    excerpt = _outline_excerpt(_PRIVATE_KEY)
    assert "BEGIN OPENSSH" not in excerpt, excerpt
    assert _KEY_FRAGMENT not in excerpt, excerpt
    # The redactor replaces the whole block, so the excerpt is just the marker.
    assert "PRIVATE KEY" in excerpt  # i.e. "[REDACTED PRIVATE KEY]"


def test_block_redactor_requires_the_end_marker():
    """The fragility the fix removes, pinned at the layer that causes it.

    The private-key BLOCK redactor (``_redact_private_key_blocks``) only scrubs
    a key when it can see the closing END marker; an unterminated block — what
    truncating to a fixed width produces — is kept verbatim. That is why the
    endpoint must redact the FULL message before trimming. Stable across Python
    versions: the higher ``_redact_text`` pipeline is additionally backed by a
    hermes-agent layer that happens to mask the truncation on some interpreters,
    but the block redactor's contract (and the endpoint's safety requirement) is
    version-independent.
    """
    from api.helpers import _redact_private_key_blocks
    truncated = _PRIVATE_KEY[:240]  # END marker is beyond char 240
    assert "-----END" not in truncated
    kept = _redact_private_key_blocks(truncated)
    # Unterminated block is KEPT — the fragment survives; that is the leak.
    assert _KEY_FRAGMENT in kept
    assert "BEGIN OPENSSH" in kept
    # The full block, END marker intact, is scrubbed.
    assert _redact_private_key_blocks(_PRIVATE_KEY) == "[REDACTED PRIVATE KEY]"
    # And the endpoint's redact-then-trim excerpt is therefore safe.
    assert _KEY_FRAGMENT not in _outline_excerpt(_PRIVATE_KEY)


def test_outline_endpoint_redacts_before_trimming():
    """Source-order guard: the ?outline=1 branch must redact the full message
    (``_redact_text(_otext, …)``), never a truncated prefix
    (``_redact_text(_otext[:…])``). Prevents the truncation bug from returning.
    """
    assert "_redact_text(_otext, _enabled=_outline_redact)" in ROUTES_PY, (
        "outline excerpt must redact the full message text"
    )
    assert "_redact_text(_otext[" not in ROUTES_PY, (
        "outline excerpt must not truncate before redacting (leaks long secrets)"
    )