"""Server-side log redaction for the Hermes WebUI server (issue #8984).

Background
----------
The WebUI server installs no logging handler. Agent library WARNINGs raised
inside the server process therefore fall through to Python's last-resort
stderr handler, *without* the Agent's RedactingFormatter. A provider base_url
that carries credentials (a URL whose userinfo part is
``alice:<password>@proxy.example.invalid``) is then written in
clear text to the server's stdout/stderr log — output that is often pasted
into bug reports.

Mechanism
---------
The Agent redacts at the formatter: ``agent.redact.RedactingFormatter`` masks
the userinfo part of a URL — the whole user-and-password pair in front of the
at-sign becomes asterisks — while the scheme and the host stay readable. Its own
entry points
(``gateway/run.py``, ``gateway/run_turn.py``, ``acp_adapter/entry.py``) install
it. WebUI embeds the Agent as a library, and nothing in ``server.py`` or
``api/`` called ``addHandler``/``setFormatter``/``basicConfig``/``dictConfig``,
so the root logger had no handlers after importing ``api.streaming`` /
``api.routes`` and anything at WARNING or above went to ``logging.lastResort``
on stderr, unredacted.

Design constraints
------------------
* Standard library only; no new dependencies.
* ``install_server_log_redaction()`` never raises — a logging setup failure
  must not block server startup (same rule as ``api/crash_visibility.py``).
* The visible log changes by masking only: ONE root handler on stderr at
  WARNING (``lastResort``'s level) with the default message format, so
  DEBUG/INFO still do not print and WARNING+ lines keep their exact shape.
* When the Agent is importable the record is formatted with
  ``agent.redact.RedactingFormatter`` — the Agent's full redaction policy,
  which masks far more than URLs. When it is not, it falls back to a
  plain ``logging.Formatter`` and still emits (the log must not vanish).
* The handler owns the server-log boundary, so it enforces the
  credential-output guarantee itself: the URL userinfo pair
  (``user:<password>@`` becomes ``***:***@``), a credential-named
  query parameter, a credential-named JSON/YAML field, a credential-named
  assignment, a ``Bearer`` token and the token shapes the WebUI's own
  patterns carry are masked on this handler's own output in EVERY
  dependency state — no Agent, an Agent build whose formatter does not mask
  them, or a formatter that raises. An assignment keeps its value when the
  key names a SETTING by its words (``TOKEN_LIMIT``, ``AUTH_METHOD``,
  ``SECRET_NAME``; an ordinary word that merely starts with a credential
  word such as ``TOKENIZER`` or ``prompt_tokens`` is not a credential name);
  a key that is itself a credential name (``PASSWORD``, ``OPENAI_API_KEY``)
  is masked whatever the value looks like. The value shape alone never
  exempts a password. The built-in mask is
  idempotent over the Agent's output, and an explicit Agent opt-out
  (``security.redact_secrets: false``) is honoured.
* Fail closed: a record whose text still carries a credential shape AFTER
  the boundary mask is REFUSED — the line is replaced with a refusal marker
  instead of the credential. A shape the boundary cannot mask never reaches
  the log in clear; the diagnostic line degrades, the secret does not. A
  non-secret diagnostic line is never refused or rewritten: the refusal
  marker is reserved for a line that still carries a credential shape the
  boundary could not mask.
* Idempotent: repeated calls (import + startup call, re-entry) install at
  most ONE handler — the handler is tagged so import ordering cannot stack a
  second copy onto the root logger.

The formatter is resolved at FORMAT time, not at install time
--------------------------------------------------------------
The Agent can become importable *after* the WebUI installed its handler: the
bootstrap transition in ``server.main()`` (``auto_install_agent_deps()``)
installs the Agent's missing dependencies later in the process's life, and a
PM-managed Agent is activated by ``managed_agent_startup`` before its
dependencies are on ``sys.path``.

A formatter frozen at install time freezes the *fallback* too: the handler
would keep the plain ``logging.Formatter`` for the rest of the process's life
and write credentials in clear on the WebUI's stderr channel — a privacy
regression that appears only on the bootstrap transition, while the ordinary
startup path (Agent importable from the start) masks correctly. That is why
the resolution lives in ``_DeferredRedactingFormatter``: it looks the Agent's
formatter up when a record is formatted, and an already-imported Agent is
found through ``sys.modules`` without any import attempt.

The credential-output guarantee is enforced at THIS boundary
-------------------------------------------------------------
The Agent's policy is the primary mask, but it is not guaranteed to cover
the issue's shape across the supported Agent range.
``RedactingFormatter.format`` only started calling ``redact_log_urls`` —
the strict URL pass that masks the whole userinfo pair — in Agent v0.23.2.
Older builds mask the password alone (``redact_sensitive_text`` passes
``user:pass@`` through unless the caller opts into
``redact_url_credentials``), v0.22.0 masks neither, and a host without the
Agent has no policy at all. Left to the Agent alone, those states write
``alice:<password>@proxy.example.invalid`` to the server log.

And the shape is not the only one. A credential reaches the server log in
many forms — a URL userinfo pair, a credential-named query parameter, a
credential-named JSON field, an ``OPENAI_API_KEY=`` assignment, a ``Bearer``
token, a vendor token prefix. The Agent's coverage of each depends on its
version and on whether the Agent is installed at all, so a boundary that
delegates the guarantee to the Agent holds only where the Agent's coverage
holds.

So the handler enforces the guarantee itself: whatever text the formatter
chain produces, the credential shapes are masked before the line reaches
the stream, by the WebUI's own layers plus the shared WebUI redactor
(``api.helpers.redact_log_text`` — the Agent's policy when the Agent is
importable, the WebUI's local fallback patterns otherwise, chained). The
mask is idempotent over the Agent's own output (re-masking an
already-masked value yields the same bytes), so a current Agent's line is
unchanged. An explicit Agent opt-out (``security.redact_secrets: false``)
still passes raw credentials through — the WebUI honours the operator's
policy rather than overriding it — and that opt-out is consulted only when
the Agent is importable, since without one there is no policy to honour.

When a shape still survives the mask — the boundary cannot mask it, or the
shared redactor is unreachable — the record is REFUSED rather than
written: the line is replaced with a refusal marker. That is the
fail-closed half of the guarantee: an unmaskable credential never reaches
the log in clear, and the diagnostic line degrades instead.

Not in scope: the Logs panel (``api/logs``) reads agent.log/errors.log/
gateway.log under HERMES_HOME/logs, which the Agent writes with its own
handlers; that path is unaffected.
"""
from __future__ import annotations

import logging
import re
import sys
import threading
import time
from typing import Optional, TextIO

__all__ = [
    "install_server_log_redaction",
    "is_installed",
    "refresh_server_log_redaction",
]

# Guard so repeated calls (import + explicit startup call, re-entry, or a test
# that re-imports) don't stack a second handler onto the root logger.
_INSTALLED = False
_INSTALL_LOCK = threading.Lock()

# Attribute tag marking the handler this module installed, so an install call
# can recognise its own handler on the root logger even if _INSTALLED was
# reset (e.g. across a test that snapshots module state).
_HANDLER_MARK = "_hermes_webui_log_redaction"


def is_installed() -> bool:
    """Return True once :func:`install_server_log_redaction` has run."""
    return _INSTALLED


def _agent_is_explicitly_unavailable() -> bool:
    """True when ``sys.modules["agent"]`` is the "not available" sentinel.

    ``sys.modules["agent"] = None`` is the documented way to make an import of
    the Agent package fail. It must be honoured even when a stale
    ``agent.redact`` entry is still in ``sys.modules``.
    """
    return "agent" in sys.modules and sys.modules["agent"] is None


def _agent_formatter_class_from_modules() -> Optional[type]:
    """The Agent's formatter class if it is ALREADY imported, else None.

    This is the cheap, always-current lookup: ``sys.modules`` reflects the
    Agent's availability at this instant, so an Agent that became importable
    after the handler was installed is picked up on the very next record — no
    import attempt and no cache to invalidate.
    """
    if _agent_is_explicitly_unavailable():
        return None
    module = sys.modules.get("agent.redact")
    if module is None:
        return None
    formatter_cls = getattr(module, "RedactingFormatter", None)
    return formatter_cls if isinstance(formatter_cls, type) else None


def _import_agent_formatter_class() -> Optional[type]:
    """Import the Agent's formatter class, or None when unavailable.

    WebUI embeds the Agent as a library; on a host without the Agent (or with
    an Agent build predating ``agent.redact.RedactingFormatter``) there is
    nothing to redact with and the caller falls back to a plain formatter.
    """
    if _agent_is_explicitly_unavailable():
        return None
    try:
        from agent.redact import RedactingFormatter
    except Exception:
        return None
    return RedactingFormatter if isinstance(RedactingFormatter, type) else None


def _resolve_agent_formatter_class() -> Optional[type]:
    """The Agent's formatter class, or None when it is not available.

    Consults ``sys.modules`` first (cheap and always current) and only then
    attempts the import.
    """
    return _agent_formatter_class_from_modules() or _import_agent_formatter_class()


# The credential shape issue #8984 is about: a URL whose userinfo part is
# ``user:<password>@host``. The Agent's formatter masks the whole pair —
# but only from Agent v0.23.2 on, when ``RedactingFormatter.format``
# started calling ``redact_log_urls``. Older builds mask the password alone
# (``redact_sensitive_text`` passes ``user:pass@`` through unless the caller
# opts into ``redact_url_credentials``), v0.22.0 masks neither, and a host
# without the Agent has no policy at all. The handler owns the server-log
# boundary, so it enforces the shape itself.
# The user name may be EMPTY: provider setup accepts
# ``https://:<empty>@host`` (a password with no user name) and saves it
# unchanged, so requiring a non-empty user name here would let that password
# reach the log in clear. Only the password is required.
_URL_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)([^/@\s]*):([^/@\s]+)@")

# A URL whose userinfo carries NO colon: ``https://<token>@host``. The plain
# ``user@host`` form is common and benign, so it is only masked when the URL
# carries a SECOND at-sign (``https://user@token@host``) — a shape a
# credential-bearing URL has and an ordinary one does not. The segment
# between the two at-signs is the credential.
_URL_DOUBLE_AT_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9+.\-]*://)([^/@\s]+@)([^/@\s]+)(@)"
)


# A credential-named QUERY parameter of a URL. The Agent's ``redact_log_urls``
# masks these, but only from v0.23.2 on and only through the Agent's own
# policy; the WebUI's boundary must hold without the Agent.
_CREDENTIAL_QUERY_NAMES = (
    "api_key", "apikey", "api-key", "key", "token", "access_token",
    "refresh_token", "id_token", "secret", "client_secret", "password",
    "passwd", "auth", "authorization", "session", "sig", "signature",
)
_CREDENTIAL_QUERY_RE = re.compile(
    r"([?&](?:" + "|".join(re.escape(n) for n in _CREDENTIAL_QUERY_NAMES) + r")=)([^&#\s]+)",
    re.IGNORECASE,
)

# A credential-named JSON/YAML field: ``"api_key": "value"``. The colon form
# is what a JSON document carries, and the WebUI's own config is JSON, so the
# ``=``-only assignment pattern of the shared fallback does not cover it.
_CREDENTIAL_FIELD_RE = re.compile(
    r"(?i)([\"']?(?:api_?key|apikey|access_?token|refresh_?token|id_?token|"
    r"api_?secret|client_?secret|secret_?key|private_?key|auth_?token|"
    r"password|passwd|secret|token|auth)[\"']?\s*:\s*)([\"'])((?:\\.|(?!\2)[^\\\n])*)\2"
)

# A credential-named ASSIGNMENT: ``OPENAI_API_KEY=<value>``. The shared
# redactor covers it, but the boundary's own layers must cover it too: when
# the shared redactor is unreachable (or raises), this is the shape that
# would otherwise reach the log in clear.
_CREDENTIAL_ASSIGNMENT_RE = re.compile(
    r"(?i)\b([A-Z0-9_]{0,50}(?:API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTHORIZATION|AUTH)[A-Z0-9_]{0,50})\s*=\s*([^\s]+)"
)

# A credential-NAMED assignment is classified by its WORDS, not by a
# substring: the credential word must be a whole word segment (so
# ``TOKENIZER``, ``AUTHOR``, ``num_tokens`` and ``REDACT_SECRETS`` carry no
# credential word and are never treated as credential names), and a setting
# suffix after the credential word means the key names a SETTING
# (``TOKEN_LIMIT``, ``AUTH_METHOD``, ``SECRET_NAME``), not a credential.
# A key that is itself a credential name (``PASSWORD``, ``OPENAI_API_KEY``,
# ``SERVICE_PASSWORD``) is masked whatever the value looks like.
_CREDENTIAL_KEY_WORDS = frozenset({
    "apikey", "token", "secret", "password", "passwd", "credential",
    "auth", "authorization",
})
_NON_CREDENTIAL_KEY_SUFFIX_WORDS = frozenset({
    "limit", "ttl", "timeout", "budget", "interval", "retries", "retry",
    "threshold", "count", "num", "number", "size", "len", "length", "ms",
    "seconds", "minutes", "hours", "bytes", "port", "depth", "level",
    "mode", "policy", "enabled", "disabled", "switch", "type", "kind",
    "source", "method", "backend", "provider", "name", "header", "rotation",
    "alg", "algorithm", "ref", "reference", "min", "max", "age", "bucket",
    "capacity", "status", "state", "scope", "scopes", "version", "format",
    "path", "url", "endpoint", "host", "scheme", "cache", "window", "rate",
    "strategy", "verifier", "check", "required", "supported", "default",
    "config",
})


def _key_words(key: str) -> list[str]:
    """Split a key into lower-case word segments.

    Handles snake_case (``API_KEY_TTL``), UPPER_SNAKE and camelCase
    (``authToken`` -> ``auth_token``; ``apiKey`` -> ``api_key``) so a
    camelCase credential name is never mistaken for a single ordinary word.
    """
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    return [w for w in re.split(r"[^a-z0-9]+", s.lower()) if w]


def _credential_key_kind(key: str) -> str | None:
    """Classify an assignment key by its words.

    Returns ``credential`` when the key names a credential itself (the last
    credential word ends the key: ``PASSWORD``, ``OPENAI_API_KEY``,
    ``AUTH_TOKEN``), ``setting`` when a credential word is followed by a
    setting suffix (``TOKEN_LIMIT``, ``AUTH_METHOD``, ``SECRET_NAME``), and
    None when the key carries no whole credential word at all
    (``TOKENIZER``, ``AUTHOR``, ``num_tokens``, ``REDACT_SECRETS``).
    """
    words = _key_words(key)
    for index in range(len(words) - 1, -1, -1):
        word = words[index]
        if word == "key" and index > 0 and words[index - 1] == "api":
            pass
        elif word not in _CREDENTIAL_KEY_WORDS:
            continue
        suffix = words[index + 1:]
        if not suffix:
            return "credential"
        if suffix[0] in _NON_CREDENTIAL_KEY_SUFFIX_WORDS:
            return "setting"
        return "credential"
    return None


# A value that is a credential body, not a setting value: a vendor token
# prefix, a JWT, or a long random run with no separator. Used only to keep a
# credential from hiding under a setting name (``TOKEN_LIMIT=<token>``); a
# number, a boolean word, a mode name or a path is a setting.
_OPAQUE_TOKEN_PREFIX_RE = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9_-])(?:"
    r"sk[-_]|ghp_|github_pat_|gho_|ghu_|ghs_|ghr_|xox[baprs]-|AIza|pplx-|"
    r"fal_|fc-|bb_live_|gAAAA|AKIA|xai-|eyJ|hf_|r8_|npm_|pypi-|tvly-|"
    r"exa_|gsk_|syt_|mem0_|brv_"
    r")"
)


def _looks_like_opaque_secret(value: str) -> bool:
    """True when a setting value is a credential body rather than a setting.

    A setting key (``TOKEN_LIMIT``, ``AUTH_METHOD``, ``SECRET_NAME``)
    carries a number, a boolean word, a mode name or a path. A value that is
    a token shape or a long random body is still masked, so a credential
    cannot hide under a setting name.
    """
    value = value.strip().strip("\"'")
    if not value:
        return False
    if _OPAQUE_TOKEN_PREFIX_RE.search(value):
        return True
    if len(value) < 16:
        return False
    if any(ch in value for ch in "_-:/."):
        return False
    classes = sum((
        any(c.islower() for c in value),
        any(c.isupper() for c in value),
        any(c.isdigit() for c in value),
    ))
    return classes >= 2


def _is_diagnostic_assignment(key: str, value: str) -> bool:
    """True when an assignment key names a setting and its value is not a secret.

    Decided by the key WORD semantics, never by the value shape alone: a
    short or numeric value under a credential name (``PASSWORD``, ``TOKEN``,
    ``SERVICE_PASSWORD``) is still a credential and stays masked. A key with
    no whole credential word (``TOKENIZER``, ``AUTHOR``, ``REDACT_SECRETS``)
    or with a setting suffix (``TOKEN_LIMIT``, ``AUTH_METHOD``,
    ``SECRET_NAME``) keeps a plain value.
    """
    kind = _credential_key_kind(key)
    if kind == "credential":
        return False
    return not _looks_like_opaque_secret(value)


# Token shapes the shared fallback does NOT cover but the Agent does: a JWT
# (base64 of a JSON object, so it always starts with ``eyJ``) and xAI's
# ``xai-`` key. Without the Agent these would reach the log in clear, so
# the boundary masks them itself.
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_=-]{4,}){0,2}")
_XAI_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_-])xai-[A-Za-z0-9_-]{10,}")


def _mask_url_userinfo(text: str) -> str:
    """Mask the URL userinfo pair: the user-and-password part in front of
    the at-sign becomes asterisks, scheme and host stay readable.

    The same shape the Agent's ``RedactingFormatter`` produces, so the
    output is identical whether the mask came from the Agent or from here
    (re-masking an already-masked pair is a no-op). Standard library only.
    """
    if "://" not in text or "@" not in text:
        return text
    text = _URL_USERINFO_RE.sub(lambda m: m.group(1) + "***:***@", text)
    # The colon-less userinfo form: only a URL with a SECOND at-sign carries
    # a credential there, so an ordinary ``https://user@host`` is untouched.
    text = _URL_DOUBLE_AT_RE.sub(lambda m: m.group(1) + m.group(2) + "***" + m.group(4), text)
    return text


def _mask_credential_query_params(text: str) -> str:
    """Mask a credential-named query parameter of a URL."""
    if "?" not in text:
        return text
    return _CREDENTIAL_QUERY_RE.sub(lambda m: m.group(1) + "***", text)


def _mask_credential_fields(text: str) -> str:
    """Mask a credential-named JSON/YAML field value."""
    if ":" not in text:
        return text
    return _CREDENTIAL_FIELD_RE.sub(lambda m: m.group(1) + m.group(2) + "***" + m.group(2), text)


# An Authorization header carrying a Bearer token. The shared redactor
# covers it, but the boundary's own layers must cover it too: when the
# shared redactor is unreachable (or raises), this is the shape that would
# otherwise reach the log in clear.
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)([^\s'\",\]\)]+)")

# A Bearer value must look like a token before it is masked: a short or
# symbolic value is not a credential. The Agent's own rule requires at
# least 20 opaque characters.
_BEARER_MIN_VALUE_LEN = 20


def _mask_bearer_tokens(text: str) -> str:
    """Mask the token of an ``Authorization: Bearer <token>`` header."""
    if "earer" not in text:
        return text

    def _replace(match):
        value = match.group(2)
        if len(value) < _BEARER_MIN_VALUE_LEN:
            return match.group(0)
        return f"{match.group(1)}***"

    return _BEARER_RE.sub(_replace, text)


def _mask_credential_assignments(text: str) -> str:
    """Mask a credential-named assignment's value.

    A value under a setting key (``TOKEN_LIMIT``, ``AUTH_METHOD``,
    ``SECRET_NAME``) keeps its value so the line stays diagnostic; a key
    that is itself a credential name (``PASSWORD``, ``TOKEN``,
    ``OPENAI_API_KEY``) is masked whatever the value looks like.
    """
    if "=" not in text:
        return text

    def _replace(match):
        if _is_diagnostic_assignment(match.group(1), match.group(2)):
            return match.group(0)
        return f"{match.group(1)}=***"

    return _CREDENTIAL_ASSIGNMENT_RE.sub(_replace, text)


# A complete private-key block: the armour BEGIN line, the body, the END
# line. It must be masked as ONE unit BEFORE any assignment layer runs: a
# line like ``client_secret=<armour BEGIN line>`` is an assignment
# to the credential-name scanner, and masking only its value token removes
# the BEGIN marker the private-key pattern needs, leaving the key body in
# clear (greptile P1 on the round-6 message pass). Unterminated blocks are
# kept as-is, mirroring ``api.helpers._redact_private_key_blocks``.
_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN[A-Z ]*PRIVATE KEY-----(?:[\s\S]*?-----END[A-Z ]*PRIVATE KEY-----()|[\s\S]*)"
)
# An END line that survived the mask means a block's body may still be in
# clear (its BEGIN line was rewritten). Used by the fail-closed check.
_PRIVATE_KEY_RESIDUAL_RE = re.compile(r"-----END[A-Z ]*PRIVATE KEY-----")


def _mask_private_key_blocks(text: str) -> str:
    """Mask a complete private-key block as one unit."""
    if "PRIVATE KEY" not in text:
        return text

    def _replace(match):
        return "[REDACTED PRIVATE KEY]" if match.group(1) is not None else match.group(0)

    return _PRIVATE_KEY_BLOCK_RE.sub(_replace, text)


def _mask_boundary_shapes(text: str) -> str:
    """The boundary's own shape floor, without the shared redactor.

    Every layer is idempotent, so this runs both BEFORE a formatter sees the
    record (a dependency policy that truncates a quoted value at an escaped
    quote would otherwise hand the boundary a value it can no longer see
    whole) and again on the formatted output. A private-key block runs FIRST:
    masking an assignment before the block would eat the BEGIN marker and
    expose the key body.
    """
    text = _mask_private_key_blocks(text)
    text = _mask_url_userinfo(text)
    text = _mask_credential_query_params(text)
    text = _mask_credential_fields(text)
    text = _mask_credential_assignments(text)
    text = _mask_bearer_tokens(text)
    text = _mask_builtin_token_shapes(text)
    return text


def _record_with_message(record: logging.LogRecord, message: str) -> logging.LogRecord:
    """A copy of ``record`` whose message is already ``message``.

    The record is cloned rather than mutated: the same LogRecord object is
    handed to every handler, and this handler must not rewrite what another
    handler formats.
    """
    clone = logging.makeLogRecord(record.__dict__)
    clone.msg = message
    clone.args = None
    return clone


# The owning boundary's own mask. It runs on the handler's output in EVERY
# state — no Agent, an Agent whose policy skips a shape, a formatter that
# raises — so the guarantee does not depend on the dependency's coverage.
#
# Four layers, applied in order:
#
# 1. The shared WebUI redactor (``api.helpers.redact_log_text``): the Agent's
#    policy when the Agent is importable, the local fallback patterns
#    otherwise, chained. This covers the token shapes (``sk-``, ``ghp_``,
#    ``AKIA``, ``Bearer``, ``sk_test_`` …) and the ``KEY=value`` assignments.
# 2. The URL userinfo pair — the shape issue #8984 is about, which the
#    Agent's ``redact_sensitive_text`` leaves alone unless the caller opts
#    into ``redact_url_credentials``.
# 3. The credential-named query parameter and JSON/YAML field, which the
#    Agent masks only from v0.23.2 on (``redact_log_urls``) and only in the
#    ``=``/``:`` assignment form the fallback does not cover.
# 4. The token shapes the shared fallback does NOT carry but the Agent does
#    — a JWT and xAI's ``xai-`` key — so a host without the Agent does not
#    lose the coverage the Agent would have provided.
#
# Every layer is idempotent over the previous one's output: masking an
# already-masked value yields the same bytes, so a current Agent's line is
# unchanged by the floor.
def _mask_builtin_token_shapes(text: str) -> str:
    """Mask the token shapes the shared fallback does not cover."""
    if "eyJ" in text:
        text = _JWT_RE.sub(lambda m: f"{m.group(0)[:6]}...{m.group(0)[-4:]}", text)
    if "xai-" in text:
        text = _XAI_TOKEN_RE.sub(lambda m: f"xai-{m.group(0)[4:10]}...{m.group(0)[-4:]}", text)
    return text


def _record_message(record: logging.LogRecord) -> Optional[str]:
    """The record's unformatted message, or None when it cannot be rendered."""
    try:
        return record.getMessage()
    except Exception:
        return None


def _apply_boundary_mask(text: str, original: str | None = None) -> str:
    """Apply the WebUI's own credential mask to text bound for the log.

    ``original`` is the record's unformatted message when the caller has it.
    The Agent's formatter can mask a credential-NAMED assignment on the name
    alone before this function runs; the original lets the log entry point
    restore a plain diagnostic value (a number, a boolean word) that the
    assignment guard would otherwise only see as ``***`` (#8984 review).

    The shared redactor is called inside the guard, so a redactor that
    RAISES does not propagate out of the formatter: a raising formatter
    would drop the record (logging swallows the exception and the line
    never reaches the stream), which would lose the diagnostic. The
    built-in layers still run in that state, and the residual check in
    the caller refuses what they could not cover.
    """
    if not text:
        return text
    try:
        from api.helpers import redact_log_text
    except Exception:
        redact_log_text = None
    if redact_log_text is not None:
        try:
            text = redact_log_text(text)
        except Exception:
            # The shared redactor failed on this text. Fall through to the
            # built-in layers; the caller's residual check refuses whatever
            # they do not cover.
            pass
    text = _mask_boundary_shapes(text)
    if original:
        try:
            from api.helpers import (
                _restore_non_secret_colon_assignments,
                _restore_non_secret_env_assignments,
            )

            text = _restore_non_secret_env_assignments(original, text)
            text = _restore_non_secret_colon_assignments(original, text)
        except Exception:
            pass
    return text


def _boundary_mask_available() -> bool:
    """True when the shared redactor (the token-shape layer) is usable.

    False means the boundary cannot mask the token shapes, so a record that
    still carries one must be REFUSED rather than written in clear.
    """
    try:
        from api.helpers import redact_log_text  # noqa: F401
    except Exception:
        return False
    return True


# A record whose text still carries a credential shape after the boundary
# mask is REFUSED, not written. This is the fail-closed state the issue
# names: when the mask could not be applied, the credential must not be
# emitted in clear.
_REFUSAL_MARKER = "[credential redacted: masking unavailable]"

# The shapes the boundary must never let through in clear. They mirror the
# mask layers above: a URL that still carries a userinfo pair, a URL whose
# query still carries a credential-named parameter, a credential-named
# field whose value is still readable, and a token shape the shared
# redactor is responsible for.
#
# The token shapes are detected by the shared redactor itself: if masking
# the text again would CHANGE it, the first pass did not cover it — that is
# a residual credential, whatever the shape.
def _residual_credential(text: str) -> bool:
    """True when ``text`` still carries a credential shape in clear.

    Used for the fail-closed refusal: after the boundary mask ran, a text
    that still matches a credential shape must not be written to the log.

    A masked value (``***``, or the shared redactor's head/tail form such
    as ``sk-tes...HHHH``) is NOT residual — the mask's own output must not
    be mistaken for an unmasked credential, or every masked line would be
    refused and the log would lose its diagnostics.

    The detection is per shape and never "would masking change this
    text": that test misfires on a value that is already masked but still
    looks like a maskable shape.
    """
    if not text:
        return False
    if "://" in text and "@" in text:
        for match in _URL_USERINFO_RE.finditer(text):
            # The password segment is the one between the last colon and
            # the at-sign; a fully masked one (``***``) is already safe.
            if not _is_masked_value(match.group(3)):
                return True
        for match in _URL_DOUBLE_AT_RE.finditer(text):
            if not _is_masked_value(match.group(3)):
                return True
    if "?" in text:
        for match in _CREDENTIAL_QUERY_RE.finditer(text):
            if not _is_masked_value(match.group(2)):
                return True
    if ":" in text:
        for match in _CREDENTIAL_FIELD_RE.finditer(text):
            if not _is_masked_value(match.group(3)):
                return True
    if "=" in text:
        for match in _CREDENTIAL_ASSIGNMENT_RE.finditer(text):
            if _is_diagnostic_assignment(match.group(1), match.group(2)):
                continue
            if not _is_masked_value(match.group(2)):
                return True
    if "earer" in text:
        for match in _BEARER_RE.finditer(text):
            if len(match.group(2)) >= _BEARER_MIN_VALUE_LEN and not _is_masked_value(
                match.group(2)
            ):
                return True
    # A token shape in clear. The detector requires a real token body, so
    # a masked placeholder (``***``) or the redactor's head/tail form
    # (``sk-tes...HHHH``) does not match.
    if _TOKEN_SHAPE_RE.search(text) is not None:
        return True
    if "eyJ" in text and _JWT_RE.search(text) is not None:
        return True
    if "xai-" in text and _XAI_TOKEN_RE.search(text) is not None:
        return True
    # A private-key END line that survived the mask: an earlier layer may
    # have rewritten the BEGIN line, leaving the body in clear.
    if "PRIVATE KEY" in text and _PRIVATE_KEY_RESIDUAL_RE.search(text) is not None:
        return True
    return False


def _is_masked_value(value: str) -> bool:
    """True when ``value`` is a masked placeholder rather than a credential.

    The mask writes ``***`` (and the shared redactor writes a head/tail
    form such as ``sk-tes...HHHH``), so a value made only of asterisks, or
    one that carries the redactor's ellipsis form, is already masked.
    """
    if not value:
        return False
    stripped = value.strip()
    if stripped and set(stripped) <= {"*"}:
        return True
    # The shared redactor's head/tail mask (``abc...wxyz``) is not a
    # credential: the secret material itself is gone.
    if "..." in stripped:
        return True
    return False


# A conservative token-shape detector, used only when the shared redactor
# is unreachable (the degraded boundary). It matches the vendor prefixes
# the fallback masks, without claiming to be exhaustive.
_TOKEN_SHAPE_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"sk-[A-Za-z0-9_-]{10,}"
    r"|sk_[A-Za-z0-9_]{10,}"
    r"|sk_live_[A-Za-z0-9]{10,}"
    r"|sk_test_[A-Za-z0-9]{10,}"
    r"|ghp_[A-Za-z0-9]{10,}"
    r"|github_pat_[A-Za-z0-9_]{10,}"
    r"|gho_[A-Za-z0-9]{10,}"
    r"|ghu_[A-Za-z0-9]{10,}"
    r"|ghs_[A-Za-z0-9]{10,}"
    r"|ghr_[A-Za-z0-9]{10,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|AIza[A-Za-z0-9_-]{30,}"
    r"|pplx-[A-Za-z0-9]{10,}"
    r"|fal_[A-Za-z0-9_-]{10,}"
    r"|fc-[A-Za-z0-9]{10,}"
    r"|bb_live_[A-Za-z0-9_-]{10,}"
    r"|gAAAA[A-Za-z0-9_=-]{20,}"
    r"|AKIA[A-Z0-9]{16}"
    r"|rk_live_[A-Za-z0-9]{10,}"
    r"|SG\.[A-Za-z0-9_-]{10,}"
    r"|hf_[A-Za-z0-9]{10,}"
    r"|r8_[A-Za-z0-9]{10,}"
    r"|npm_[A-Za-z0-9]{10,}"
    r"|pypi-[A-Za-z0-9_-]{10,}"
    r"|dop_v1_[A-Za-z0-9]{10,}"
    r"|doo_v1_[A-Za-z0-9]{10,}"
    r"|am_[A-Za-z0-9_-]{10,}"
    r"|tvly-[A-Za-z0-9]{10,}"
    r"|exa_[A-Za-z0-9]{10,}"
    r"|gsk_[A-Za-z0-9]{10,}"
    r"|syt_[A-Za-z0-9]{10,}"
    r"|retaindb_[A-Za-z0-9]{10,}"
    r"|hsk-[A-Za-z0-9]{10,}"
    r"|mem0_[A-Za-z0-9]{10,}"
    r"|brv_[A-Za-z0-9]{10,}"
    r")(?:[A-Za-z0-9_-]*)"
)





def _agent_redaction_disabled() -> bool:
    """True when the Agent is present and its policy opts out of redaction.

    ``agent.redact._redact_enabled`` is the Agent's own effective switch
    (``security.redact_secrets: false`` / ``HERMES_REDACT_SECRETS=false``)
    and it exists across the supported Agent range. An operator who
    deliberately allows raw credentials in logs must not be overridden
    here, so the built-in mask stands down for that policy. Only an
    ALREADY-IMPORTED ``agent.redact`` is consulted (no import attempt); a
    missing or failing predicate reads as "not disabled" — the safe
    direction.
    """
    module = sys.modules.get("agent.redact")
    if module is None:
        return False
    predicate = getattr(module, "_redact_enabled", None)
    if not callable(predicate):
        return False
    try:
        return not predicate()
    except Exception:
        return False


class _DeferredRedactingFormatter(logging.Formatter):
    """Format each record with the Agent's formatter when it is available.

    The Agent's ``RedactingFormatter`` is resolved when a record is FORMATTED,
    not when the handler is installed, because the Agent can become importable
    after the WebUI installed its handler (the bootstrap transition that
    installs missing Agent dependencies runs after server startup). A formatter
    frozen at install time would keep the plain fallback forever and write
    credentials in clear.

    While the Agent is unavailable the record is formatted with the plain
    ``logging.Formatter`` — the log line must never disappear.

    The handler owns the server-log boundary, so the #8984 credential shape
    (the URL userinfo pair) is masked on this handler's own output whatever
    the Agent's state: a missing Agent, an Agent build whose formatter does
    not mask userinfo, and a formatter that raises are all covered. The
    boundary's own floor runs BEFORE the formatter as well: an Agent policy
    that truncates a quoted value at an escaped quote would otherwise hand
    the boundary a value it cannot see whole. Every layer is idempotent, so
    the floor also runs on the formatted output, and it stands down when the
    Agent's policy explicitly opts out of redaction.
    """

    # Minimum delay between two failed IMPORT attempts, so a busy log cannot
    # turn the import into a hot path. An already-imported Agent is still
    # found immediately through ``sys.modules`` — only the import attempt
    # waits.
    _RETRY_INTERVAL_SECONDS = 0.5

    def __init__(self) -> None:
        super().__init__()
        self._agent_formatter: Optional[logging.Formatter] = None
        self._next_import_attempt_at = 0.0
        # Guards the resolution against re-entry: importing the Agent can
        # emit a log record (an Agent module warning), which would format
        # through this handler again while the import is still in flight.
        self._resolving = False

    def _agent_formatter_or_none(self) -> Optional[logging.Formatter]:
        """The Agent's formatter instance, or None while it is unavailable."""
        if self._agent_formatter is not None:
            return self._agent_formatter
        if self._resolving:
            # Re-entered while resolving: format plainly instead of
            # recursing into the import that is already in flight.
            return None

        formatter_cls = _agent_formatter_class_from_modules()
        if formatter_cls is None:
            now = time.monotonic()
            if now < self._next_import_attempt_at:
                return None
            self._resolving = True
            try:
                formatter_cls = _import_agent_formatter_class()
            finally:
                self._resolving = False
            if formatter_cls is None:
                self._next_import_attempt_at = time.monotonic() + self._RETRY_INTERVAL_SECONDS
                return None

        self._resolving = True
        try:
            self._agent_formatter = formatter_cls()
        except Exception:
            # A formatter that cannot even be constructed is treated as
            # unavailable; the plain fallback keeps the line alive.
            self._next_import_attempt_at = time.monotonic() + self._RETRY_INTERVAL_SECONDS
            return None
        finally:
            self._resolving = False
        return self._agent_formatter

    def format(self, record: logging.LogRecord) -> str:
        # The boundary's own floor runs on the MESSAGE before any formatter:
        # the Agent's policy can truncate a quoted credential value at an
        # escaped quote, after which no later layer can see the whole value.
        # An explicit opt-out pins the unchanged path here too, so the
        # operator's policy is not overridden before it is consulted.
        if not _agent_redaction_disabled():
            message = _record_message(record)
            if message:
                premasked = _mask_boundary_shapes(message)
                if premasked != message:
                    record = _record_with_message(record, premasked)
        try:
            return self._format(record)
        except Exception:
            # A formatter that raises makes logging DROP the record (the
            # exception is swallowed by the handler and the line never
            # reaches the stream), which loses the diagnostic entirely.
            # Fall back to a plain rendering — the boundary guarantee is
            # applied again below, and the fail-closed refusal still
            # protects the credential.
            try:
                text = super().format(record)
            except Exception:
                return _REFUSAL_MARKER
            try:
                masked = _apply_boundary_mask(text, original=_record_message(record))
            except Exception:
                return _REFUSAL_MARKER
            if _residual_credential(masked):
                return _REFUSAL_MARKER
            return masked

    def _format(self, record: logging.LogRecord) -> str:
        text: Optional[str] = None
        agent_formatter = self._agent_formatter_or_none()
        if agent_formatter is not None:
            try:
                text = agent_formatter.format(record)
            except Exception:
                # A failing Agent formatter must not swallow the record —
                # fall through to the plain path below.
                text = None
        if text is None:
            text = super().format(record)
        if _agent_redaction_disabled():
            # The operator's explicit policy: raw credentials are allowed.
            return text
        # The boundary guarantee: whatever produced the text above, the
        # credential shapes never land in clear. The mask runs on this
        # handler's own output, so it holds in every dependency state — no
        # Agent, an Agent build whose policy skips a shape, or a formatter
        # that raises.
        masked = _apply_boundary_mask(text, original=_record_message(record))
        if _residual_credential(masked):
            # Fail closed: the mask did not cover what is still in the
            # text, so the credential is REFUSED rather than written. A
            # diagnostic line is never lost — the refusal marker says what
            # happened — but the credential does not reach the log.
            return _REFUSAL_MARKER
        return masked

    def refresh(self) -> bool:
        """Re-resolve the Agent's formatter now; True when one is in use."""
        self._next_import_attempt_at = 0.0
        return self._agent_formatter_or_none() is not None


def _iter_installed_handlers():
    """Yield the WebUI handlers currently on the root logger."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARK, False):
            yield handler


def refresh_server_log_redaction() -> int:
    """Re-resolve the Agent's formatter on the installed handler(s).

    The bootstrap transition makes the Agent importable after the WebUI
    installed its handler; this forces the lookup to happen immediately
    instead of waiting for the retry interval. Returns the number of handlers
    that now use the Agent's formatter.
    """
    refreshed = 0
    for handler in _iter_installed_handlers():
        formatter = getattr(handler, "formatter", None)
        if isinstance(formatter, _DeferredRedactingFormatter) and formatter.refresh():
            refreshed += 1
    return refreshed


def install_server_log_redaction(*, stream: Optional[TextIO] = None) -> bool:
    """Install ONE root handler on stderr that masks credentials in logs.

    The handler sits at WARNING — ``logging.lastResort``'s level — with the
    default message format, so the visible log stays the same apart from
    masking. When the Agent is importable the record is formatted with
    ``agent.redact.RedactingFormatter`` (the same formatter the Agent's own
    entry points install); otherwise a plain ``logging.Formatter`` is used and
    the record still lands on the stream. The lookup happens per record, so an
    Agent that becomes importable later (the bootstrap transition) is picked
    up without reinstalling the handler.

    The URL-userinfo credential shape of issue #8984 is masked on this
    handler's output in every state — no Agent, an Agent whose formatter
    does not mask it, or a formatter that raises — unless the Agent's own
    policy explicitly opts out of redaction.

    Parameters
    ----------
    stream:
        Where records are written. Defaults to ``sys.stderr`` (redirected
        into the WebUI log file by the bootstrap). Tests inject a buffer.

    Returns True if it installed on this call, False if it was already active.
    """
    global _INSTALLED
    with _INSTALL_LOCK:
        root = logging.getLogger()
        if _INSTALLED or any(
            getattr(h, _HANDLER_MARK, False) for h in root.handlers
        ):
            _INSTALLED = True
            return False

        try:
            handler = logging.StreamHandler(sys.stderr if stream is None else stream)
            handler.setLevel(logging.WARNING)
            # The Agent's formatter is resolved when a record is formatted —
            # see _DeferredRedactingFormatter.
            handler.setFormatter(_DeferredRedactingFormatter())
            setattr(handler, _HANDLER_MARK, True)
            root.addHandler(handler)
        except Exception:
            # A logging setup failure must never block server startup.
            return False
        _INSTALLED = True
        return True
