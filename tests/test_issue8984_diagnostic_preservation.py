"""Diagnostic-preservation regression for the #8984 server log boundary.

The credential-output boundary must mask credentials WITHOUT rewriting
non-secret diagnostic content. A setting key that merely carries a
credential word (``TOKEN_LIMIT``, ``AUTH_METHOD``, ``SECRET_NAME``), an
ordinary word that starts with one (``TOKENIZER``, ``AUTHOR``,
``num_tokens``) or a token-count key (``prompt_tokens``) names a setting,
not a credential, so its value must reach the log unchanged. A key that is
itself a credential name (``PASSWORD``, ``OPENAI_API_KEY``,
``SERVICE_PASSWORD``) stays masked whatever the value looks like.

The tests drive the production server-log handler when the branch installs
one, and the plain root handler otherwise, so the same assertions run on a
frozen master that has no redacting handler and on the integration branch.
Only public entry points are used: no PR-added private helper is imported.

Fake credentials only; nothing here touches a real secret.
"""
import io
import logging

import pytest

try:
    import api.log_redaction as lr
except Exception:  # frozen master has no server-log redaction module
    lr = None


@pytest.fixture()
def clean_root_logging():
    """Isolate the process-wide root-logger state for one test."""
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    saved_installed = getattr(lr, "_INSTALLED", None)
    root.handlers.clear()
    root.setLevel(logging.WARNING)
    if lr is not None:
        lr._INSTALLED = False
    try:
        yield root
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
        if lr is not None:
            lr._INSTALLED = saved_installed


def _drive_server_log(root, line):
    """Run one line through the production server-log path; return the output."""
    buf = io.StringIO()
    if lr is not None:
        assert lr.install_server_log_redaction(stream=buf) is True
    else:
        # Frozen master installs no server-log handler: the production
        # formatter is the plain one, which delivers the line verbatim.
        handler = logging.StreamHandler(buf)
        handler.setLevel(logging.WARNING)
        handler.setFormatter(logging.Formatter())
        root.addHandler(handler)
    logging.getLogger("vendor.diagnostic").warning("%s", line)
    for handler in root.handlers:
        handler.flush()
    return buf.getvalue()


# ── 1. non-secret diagnostics are delivered verbatim ───────────────────────
#
# Each line is a non-secret diagnostic an operator needs: token counts, a
# tokenizer name, a mode/source/name setting, a password policy, a colon
# field. None carries a credential. The boundary must leave every one of
# them readable and must never refuse the line.
DIAGNOSTIC_LINES = (
    "usage: prompt_tokens=120 completion_tokens=50 total_tokens=170",
    "tokenizer=gpt2 tokenizer_name=gpt2",
    "request: auth_method=none api_key_source=env secret_name=prod-db",
    "auth_backend=local credential_provider=aws",
    "policy: PASSWORD_MIN_LENGTH=8 PASSWORD_MAX_AGE=90",
    "settings: token_type=Bearer author=alice",
    "cache: token_bucket=100 secret_rotation=manual secret_backend=vault",
    "config: secret_ref=env:OPENAI_API_KEY",
    "id_token_alg=RS256 access_token_type=opaque",
    "colon: secret_name: prod-db token_limit: 4096 auth_method: none",
    'quoted colon: secret_name: "prod-db"',
    'json: {"token_limit": "4096", "token_count": "12"}',
    "redaction: REDACT_SECRETS=off AUTH_ENABLED=false",
    "budget: max_tokens=8192 max_token_count=100 token_max=4096",
    "counts: num_tokens=12 secret_count=3 secret_len=32",
    "tokenizer: gpt2 (tokenizer_mode=auto)",
)


@pytest.mark.parametrize("line", DIAGNOSTIC_LINES)
def test_non_secret_diagnostic_line_is_delivered_verbatim(clean_root_logging, line):
    """A non-secret diagnostic line must not be rewritten or refused."""
    out = _drive_server_log(clean_root_logging, line)
    assert line in out, f"diagnostic content was altered: {out!r}"
    assert "[credential redacted" not in out


def test_diagnostic_delivery_contract_no_line_is_swallowed(clean_root_logging):
    """The documented contract: masking never deletes or rewrites a clean line.

    Every diagnostic line is delivered whole, in order, with no refusal
    marker. This is the contract docs/troubleshooting.md states for a
    non-secret log line.
    """
    payload = " | ".join(DIAGNOSTIC_LINES)
    out = _drive_server_log(clean_root_logging, payload)
    assert payload in out
    assert "[credential redacted" not in out


# ── 2. the credential protection still holds ───────────────────────────────
#
# The preservation fix must not open a hole: a credential body under a
# credential name, a URL userinfo pair, a Bearer token, a JWT, a token
# prefix or a private-key block stays out of the log in clear. On a frozen
# master (no redacting handler) these fail on the assertion — the credential
# is written in clear — not on a missing symbol.
FAKE_SECRET = "FAKE-SECRET-1234567890"
CREDENTIAL_CASES = (
    ("url-userinfo", f"provider https://alice:{FAKE_SECRET}@proxy.example.invalid/v1"),
    ("url-empty-user", f"provider https://:{FAKE_SECRET}@proxy.example.invalid/v1"),
    ("assignment", f"OPENAI_API_KEY={FAKE_SECRET}"),
    ("password", "auth failed: PASSWORD=FAKE-PW"),
    ("numeric-password", "auth failed: PASSWORD=123456789012"),
    ("service-password", "auth failed: SERVICE_PASSWORD=FAKE-PW"),
    ("json-field", f'{{"api_key": "{FAKE_SECRET}"}}'),
    ("query", f"https://proxy.example.invalid/v1?api_key={FAKE_SECRET}"),
    ("bearer", "Authorization: Bearer " + "A" * 40),
    ("jwt", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.sig"),
    ("xai", "xai-FAKE-PASSWORD-123456"),
    ("private-key", "-----BEGIN RSA PRIVATE KEY-----\nFAKE-BODY-123\n-----END RSA PRIVATE KEY-----"),
)


@pytest.mark.parametrize("label,line", CREDENTIAL_CASES)
def test_credential_never_reaches_the_log_in_clear(clean_root_logging, label, line):
    """The intended protection: no credential body in the log output."""
    out = _drive_server_log(clean_root_logging, line)
    assert FAKE_SECRET not in out, f"{label}: credential leaked in clear: {out!r}"
    assert "FAKE-PW" not in out, f"{label}: short password leaked in clear: {out!r}"
    assert "123456789012" not in out, f"{label}: numeric password leaked in clear: {out!r}"
    assert "FAKE-BODY-123" not in out, f"{label}: private key body leaked in clear: {out!r}"
    assert "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.sig" not in out
    assert "A" * 40 not in out, f"{label}: bearer token leaked in clear: {out!r}"
    assert "xai-FAKE-PASSWORD-123456" not in out


CAMELCASE_CREDENTIAL_CASES = (
    ("camel-authToken", "authToken=short1", "short1"),
    ("camel-clientSecret", "clientSecret=pw123", "pw123"),
    ("camel-accessToken", "accessToken=1234", "1234"),
    ("camel-apiKey", "apiKey=abc12", "abc12"),
)


@pytest.mark.parametrize("label,line,secret", CAMELCASE_CREDENTIAL_CASES)
def test_camelcase_credential_names_stay_masked(clean_root_logging, label, line, secret):
    """CamelCase credential names must not be restored as ordinary words."""
    assert secret
    out = _drive_server_log(clean_root_logging, line)
    assert secret not in out, f"{label}: camelCase credential leaked in clear: {out!r}"
