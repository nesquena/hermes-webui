import copy
import base64
import hashlib
import http.client
import ipaddress
import json
import logging
import math
import os
import secrets
import socket
import ssl
import sys
import threading
import time
import urllib.parse
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils

from api.config import get_config

logger = logging.getLogger(__name__)

_DEFAULT_SCOPES = ("openid", "profile", "email")
_TOKEN_AUTH_METHODS = ("auto", "client_secret_basic", "client_secret_post")
_PENDING_TTL_SECONDS = 600
_MAX_PENDING_FLOWS = 128
_CLOCK_SKEW_SECONDS = 60
_CACHE_TTL_SECONDS = 300
_EXEMPT_ORIGIN_PRIVATE_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)

_pending_lock = threading.Lock()
_pending_flows: dict[str, dict[str, Any]] = {}

_discovery_lock = threading.Lock()
_discovery_cache: dict[str, tuple[float, dict[str, Any]]] = {}

_jwks_lock = threading.Lock()
_jwks_cache: dict[str, tuple[float, dict[str, Any]]] = {}

_warned_allow_values: set[str] = set()

_ALLOW_VALUES_WHITESPACE_WARNING = (
    "webui_oidc.allow_values (HERMES_WEBUI_OIDC_ALLOW_VALUES) has one or more entries "
    "with internal whitespace; whitespace is not a value separator, so a value like "
    '"alice@example.com bob@example.com" is treated as a single entry. '
    'Use a comma-delimited scalar (e.g. "value1,value2") or a YAML array. '
    "If this is one intentional multi-word group, it is already correct and no action is needed."
)


class OIDCConfigError(Exception):
    pass


class OIDCAuthError(Exception):
    def __init__(self, message: str, *, status_code: int = 401):
        super().__init__(message)
        self.status_code = status_code


def is_oidc_enabled() -> bool:
    cfg = _resolve_oidc_config()
    return bool(
        cfg.get("issuer")
        and cfg.get("client_id")
        and cfg.get("allow_claim")
        and cfg.get("allow_values")
    )


def build_authorization_redirect(
    request_base_url: str,
    next_path: str | None = None,
) -> str:
    cfg = _require_oidc_config()
    discovery = _get_discovery_document(cfg["issuer"])
    authorization_endpoint = str(discovery.get("authorization_endpoint") or "").strip()
    if not authorization_endpoint:
        raise OIDCConfigError("OIDC discovery document is missing authorization_endpoint")
    redirect_uri = _resolve_redirect_uri(cfg, request_base_url)
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    challenge = _b64u(hashlib.sha256(verifier.encode("ascii")).digest())
    _store_pending_flow(
        state,
        {
            "created_at": time.time(),
            "nonce": nonce,
            "code_verifier": verifier,
            "next_path": _safe_next_path(next_path),
        },
    )
    params = {
        "response_type": "code",
        "client_id": cfg["client_id"],
        "redirect_uri": redirect_uri,
        "scope": " ".join(cfg["scopes"]),
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return authorization_endpoint + "?" + urllib.parse.urlencode(params)


def complete_authorization_code_flow(
    request_base_url: str,
    state: str,
    code: str,
) -> dict[str, Any]:
    cfg = _require_oidc_config()
    pending = _consume_pending_flow(state)
    if pending is None:
        raise OIDCAuthError("Invalid OIDC state", status_code=401)
    discovery = _get_discovery_document(cfg["issuer"])
    discovery_issuer = str(discovery.get("issuer") or "").strip()
    if discovery_issuer and discovery_issuer != cfg["issuer"]:
        raise OIDCAuthError("OIDC discovery issuer did not match the configured issuer", status_code=502)
    token_endpoint = str(discovery.get("token_endpoint") or "").strip()
    if not token_endpoint:
        raise OIDCConfigError("OIDC discovery document is missing token_endpoint")
    redirect_uri = _resolve_redirect_uri(cfg, request_base_url)
    token_form = {
        "grant_type": "authorization_code",
        "client_id": cfg["client_id"],
        "code": code,
        "code_verifier": pending["code_verifier"],
        "redirect_uri": redirect_uri,
    }
    token_headers: dict[str, str] = {}
    if cfg.get("client_secret"):
        if _resolve_token_endpoint_auth(cfg, discovery) == "client_secret_basic":
            token_headers["Authorization"] = _basic_client_authorization(
                cfg["client_id"], cfg["client_secret"]
            )
            # RFC 6749 section 2.3: a single client authentication mechanism
            # per request — the Basic header already identifies the client.
            del token_form["client_id"]
        else:
            token_form["client_secret"] = cfg["client_secret"]
    token_response = _post_form_json(token_endpoint, token_form, headers=token_headers)
    id_token = str(token_response.get("id_token") or "").strip()
    if not id_token:
        raise OIDCAuthError("OIDC token response did not include an id_token", status_code=502)
    claims = _validate_id_token(
        id_token,
        client_id=cfg["client_id"],
        issuer=cfg["issuer"],
        nonce=pending["nonce"],
        jwks_uri=str(discovery.get("jwks_uri") or "").strip(),
    )
    _enforce_allowlist(
        claims,
        allow_claim=cfg.get("allow_claim"),
        allow_values=cfg.get("allow_values") or [],
    )
    return {
        "next_path": pending["next_path"],
        "subject": str(claims.get("sub") or ""),
        "email": str(claims.get("email") or ""),
        "claims": claims,
    }


def _resolve_oidc_config() -> dict[str, Any]:
    raw = {}
    try:
        cfg = get_config()
        value = cfg.get("webui_oidc") if isinstance(cfg, dict) else None
        if isinstance(value, dict):
            raw.update(value)
    except Exception:
        logger.debug("Failed to read webui_oidc config", exc_info=True)

    def pick(name: str, env_name: str) -> Any:
        env_value = os.getenv(env_name)
        return env_value if env_value is not None else raw.get(name)

    scopes = _normalize_scopes(pick("scopes", "HERMES_WEBUI_OIDC_SCOPES"))
    raw_allow = pick("allow_values", "HERMES_WEBUI_OIDC_ALLOW_VALUES")
    allow_values = _normalize_allow_values(raw_allow)
    if (
        raw_allow is not None
        and not isinstance(raw_allow, (list, tuple, set))
        and any(any(ch.isspace() for ch in v) for v in allow_values)
    ):
        key = str(raw_allow)
        if key not in _warned_allow_values:
            _warned_allow_values.add(key)
            logger.warning(_ALLOW_VALUES_WHITESPACE_WARNING)
    return {
        "issuer": str(pick("issuer", "HERMES_WEBUI_OIDC_ISSUER") or "").strip(),
        "client_id": str(pick("client_id", "HERMES_WEBUI_OIDC_CLIENT_ID") or "").strip(),
        "client_secret": str(pick("client_secret", "HERMES_WEBUI_OIDC_CLIENT_SECRET") or "").strip(),
        "redirect_uri": str(pick("redirect_uri", "HERMES_WEBUI_OIDC_REDIRECT_URI") or "").strip(),
        "scopes": scopes,
        "allow_claim": str(pick("allow_claim", "HERMES_WEBUI_OIDC_ALLOW_CLAIM") or "").strip(),
        "allow_values": allow_values,
        "token_auth_method": _normalize_token_auth_method(
            pick("token_auth_method", "HERMES_WEBUI_OIDC_TOKEN_AUTH_METHOD")
        ),
    }


def _require_oidc_config() -> dict[str, Any]:
    cfg = _resolve_oidc_config()
    if not cfg.get("issuer") or not cfg.get("client_id"):
        raise OIDCConfigError("Native OIDC login is not configured")
    if not cfg.get("allow_claim") or not cfg.get("allow_values"):
        raise OIDCConfigError(
            "Native OIDC login requires webui_oidc.allow_claim and allow_values"
        )
    return cfg


def _normalize_token_auth_method(raw: Any) -> str:
    value = str(raw or "").strip().lower()
    if not value:
        return "auto"
    if value in _TOKEN_AUTH_METHODS:
        return value
    # The config is resolved on every auth check, so warn once per distinct
    # unsupported value rather than once per request. The set is bounded:
    # values come from operator config, and past the cap we stay quiet.
    with _UNSUPPORTED_TOKEN_AUTH_WARNED_LOCK:
        first = (
            value not in _UNSUPPORTED_TOKEN_AUTH_WARNED
            and len(_UNSUPPORTED_TOKEN_AUTH_WARNED) < 32
        )
        if first:
            _UNSUPPORTED_TOKEN_AUTH_WARNED.add(value)
    if first:
        logger.warning(
            "Ignoring unsupported webui_oidc.token_auth_method %r; using auto", value
        )
    return "auto"


_UNSUPPORTED_TOKEN_AUTH_WARNED: set[str] = set()
_UNSUPPORTED_TOKEN_AUTH_WARNED_LOCK = threading.Lock()


def _resolve_token_endpoint_auth(cfg: dict[str, Any], discovery: dict[str, Any]) -> str:
    """Pick how the client secret is presented to the token endpoint.

    A configured method always wins. In auto mode, keep the historical
    client_secret_post behavior whenever the provider accepts it or does not
    publish token_endpoint_auth_methods_supported; switch to
    client_secret_basic only when the discovery document announces that
    client_secret_post is unavailable — the one case where the form-body
    secret is guaranteed to be rejected (RFC 6749 section 2.3.1 only requires
    servers to support HTTP Basic).
    """
    configured = str(cfg.get("token_auth_method") or "auto")
    if configured != "auto":
        return configured
    raw_methods = discovery.get("token_endpoint_auth_methods_supported")
    if not isinstance(raw_methods, list):
        return "client_secret_post"
    methods = {str(item).strip().lower() for item in raw_methods}
    if "client_secret_post" in methods:
        return "client_secret_post"
    if "client_secret_basic" in methods:
        return "client_secret_basic"
    return "client_secret_post"


def _basic_client_authorization(client_id: str, client_secret: str) -> str:
    # RFC 6749 section 2.3.1: the id and secret are each
    # application/x-www-form-urlencoded before forming the Basic credentials,
    # so reserved characters (":" in particular) stay unambiguous. quote_plus
    # implements that algorithm — space encodes to "+", not "%20".
    username = urllib.parse.quote_plus(client_id)
    password = urllib.parse.quote_plus(client_secret)
    credentials = f"{username}:{password}".encode("utf-8")
    return "Basic " + base64.b64encode(credentials).decode("ascii")


def _normalize_scopes(raw: Any) -> list[str]:
    items = _normalize_text_list(raw)
    if not items:
        return list(_DEFAULT_SCOPES)
    if "openid" not in items:
        items.insert(0, "openid")
    deduped = []
    seen = set()
    for item in items:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def _normalize_allow_values(raw: Any) -> list[str]:
    """Normalize allowlist values, splitting only on commas/newlines.

    Unlike ``_normalize_text_list`` (which also splits on whitespace), this
    preserves multi-word values such as OIDC group names containing spaces
    (e.g. ``"Hermes Users"`` stays as one entry).

    RFC 6749 §3.3 requires space-delimited scope strings, so
    ``_normalize_scopes`` must keep using ``_normalize_text_list`` -- this
    function is for allow-values only.
    """
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [value for value in (str(item).strip() for item in raw) if value]
    text = str(raw).replace("\n", ",")
    return [part.strip() for part in text.split(",") if part.strip()]


def _normalize_text_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        values = [str(item).strip() for item in raw]
    else:
        text = str(raw).replace("\n", ",")
        values = []
        for comma_part in text.split(","):
            values.extend(piece.strip() for piece in comma_part.split() if piece.strip())
    return [value for value in values if value]


def _safe_next_path(raw_path: str | None) -> str:
    path = str(raw_path or "").strip()
    if not path:
        return "/"
    if path[0] != "/":
        return "/"
    if path[1:2] in {"/", "\\"}:
        return "/"
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in path):
        return "/"
    return path


def _resolve_redirect_uri(cfg: dict[str, Any], request_base_url: str) -> str:
    explicit = str(cfg.get("redirect_uri") or "").strip()
    if explicit:
        return explicit
    return request_base_url.rstrip("/") + "/api/auth/oidc/callback"


def _store_pending_flow(state: str, payload: dict[str, Any]) -> None:
    now = time.time()
    with _pending_lock:
        _prune_pending_flows(now)
        _trim_pending_flows()
        _pending_flows[state] = payload


def _consume_pending_flow(state: str) -> dict[str, Any] | None:
    now = time.time()
    with _pending_lock:
        _prune_pending_flows(now)
        payload = _pending_flows.pop(state, None)
    return payload


def _prune_pending_flows(now: float) -> None:
    expired = [
        state
        for state, payload in _pending_flows.items()
        if now - float(payload.get("created_at") or 0) > _PENDING_TTL_SECONDS
    ]
    for state in expired:
        _pending_flows.pop(state, None)


def _trim_pending_flows() -> None:
    overflow = len(_pending_flows) - _MAX_PENDING_FLOWS + 1
    if overflow <= 0:
        return
    oldest = sorted(
        _pending_flows,
        key=lambda state: float(_pending_flows[state].get("created_at") or 0),
    )
    for state in oldest[:overflow]:
        _pending_flows.pop(state, None)


def _get_discovery_document(issuer: str) -> dict[str, Any]:
    discovery_url = _discovery_url_for_issuer(issuer)
    cached = _cache_get(_discovery_lock, _discovery_cache, discovery_url)
    if cached is not None:
        return cached
    data = _fetch_json(discovery_url)
    if not isinstance(data, dict):
        raise OIDCAuthError("OIDC discovery response was not a JSON object", status_code=502)
    _cache_put(_discovery_lock, _discovery_cache, discovery_url, data)
    return data


def _discovery_url_for_issuer(issuer: str) -> str:
    if issuer.endswith("/.well-known/openid-configuration"):
        return issuer
    return issuer.rstrip("/") + "/.well-known/openid-configuration"


def _get_jwks_document(jwks_uri: str, *, force_refresh: bool = False) -> dict[str, Any]:
    if not jwks_uri:
        raise OIDCConfigError("OIDC discovery document is missing jwks_uri")
    if force_refresh:
        with _jwks_lock:
            _jwks_cache.pop(jwks_uri, None)
    else:
        cached = _cache_get(_jwks_lock, _jwks_cache, jwks_uri)
        if cached is not None:
            return cached
    data = _fetch_json(jwks_uri)
    if not isinstance(data, dict):
        raise OIDCAuthError("OIDC JWKS response was not a JSON object", status_code=502)
    _cache_put(_jwks_lock, _jwks_cache, jwks_uri, data)
    return data


def _cache_get(
    lock: threading.Lock,
    cache: dict[str, tuple[float, dict[str, Any]]],
    key: str,
) -> dict[str, Any] | None:
    now = time.time()
    with lock:
        entry = cache.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if expires_at <= now:
            cache.pop(key, None)
            return None
        return copy.deepcopy(value)


def _cache_put(
    lock: threading.Lock,
    cache: dict[str, tuple[float, dict[str, Any]]],
    key: str,
    value: dict[str, Any],
) -> None:
    with lock:
        cache[key] = (time.time() + _CACHE_TTL_SECONDS, copy.deepcopy(value))


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that dials a validated IP while preserving hostname for SNI/Host."""

    def __init__(
        self,
        host: str,
        port: int,
        address: str,
        timeout: float = 10.0,
    ):
        super().__init__(host, port=port, timeout=timeout)
        self._pinned_address = address

    def connect(self) -> None:
        sys.audit("http.client.connect", self, self.host, self.port)
        sock = socket.create_connection(
            (self._pinned_address, self.port),
            self.timeout,
            self.source_address,
        )
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


def _pinned_connection(
    host: str,
    port: int,
    address: str,
    timeout: float = 10.0,
) -> http.client.HTTPSConnection:
    return _PinnedHTTPSConnection(host, port, address, timeout=timeout)


def _verify_pinned_peer(conn: http.client.HTTPSConnection, expected_address: str) -> None:
    sock = getattr(conn, "sock", None)
    if sock is None:
        raise OIDCAuthError(
            f"OIDC endpoint peer address could not be verified for {expected_address}",
            status_code=502,
        )
    try:
        peer_info = sock.getpeername()
    except OSError as exc:
        raise OIDCAuthError(
            f"OIDC endpoint peer address could not be verified for {expected_address}",
            status_code=502,
        ) from exc
    peer_raw = str(peer_info[0]) if peer_info else ""
    peer_ip = _parse_ip_address(peer_raw)
    peer_ip = getattr(peer_ip, "ipv4_mapped", None) or peer_ip
    expected_ip = _parse_ip_address(expected_address)
    expected_ip = getattr(expected_ip, "ipv4_mapped", None) or expected_ip
    if peer_ip is None or expected_ip is None or peer_ip != expected_ip:
        raise OIDCAuthError(
            f"OIDC endpoint peer address {peer_raw!r} did not match approved address {expected_address!r}",
            status_code=502,
        )


def _pinned_request_json(
    method: str,
    url: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    reach_error_message: str,
    invalid_json_message: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    approved_addresses = _validate_outbound_oidc_url(url)
    split = urllib.parse.urlsplit(url)
    host = str(split.hostname or "").strip()
    port = split.port if split.port is not None else 443
    path = split.path or "/"
    if split.query:
        path = f"{path}?{split.query}"

    request_headers = dict(headers or {})
    request_headers.setdefault("Connection", "close")

    raw_body: bytes | None = None
    last_connect_error: Exception | None = None
    for address in approved_addresses:
        conn = _pinned_connection(host, port, address, timeout=timeout)
        try:
            try:
                conn.connect()
            except ssl.SSLCertVerificationError as exc:
                raise OIDCAuthError(reach_error_message, status_code=502) from exc
            except (OSError, ssl.SSLError) as exc:
                last_connect_error = exc
                continue

            _verify_pinned_peer(conn, address)

            try:
                conn.request(method, path, body=body, headers=request_headers)
                resp = conn.getresponse()
                status = int(resp.status)
                payload_bytes = resp.read()
            except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
                raise OIDCAuthError(reach_error_message, status_code=502) from exc

            if status < 200 or status >= 300:
                raise OIDCAuthError(reach_error_message, status_code=502)

            raw_body = payload_bytes
            break
        finally:
            conn.close()
    else:
        raise OIDCAuthError(reach_error_message, status_code=502) from last_connect_error

    try:
        payload = json.loads(
            raw_body.decode("utf-8"),
            parse_constant=_reject_non_finite_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise OIDCAuthError(invalid_json_message, status_code=502) from exc
    return payload if isinstance(payload, dict) else {}


def _fetch_json(url: str) -> dict[str, Any]:
    return _pinned_request_json(
        "GET",
        url,
        headers={"Accept": "application/json"},
        reach_error_message=f"Failed to reach OIDC endpoint: {url}",
        invalid_json_message=f"OIDC endpoint returned invalid JSON: {url}",
    )


def _post_form_json(
    url: str,
    form_data: dict[str, Any],
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    body = urllib.parse.urlencode(form_data).encode("utf-8")
    request_headers = {
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    if headers:
        request_headers.update(headers)
    return _pinned_request_json(
        "POST",
        url,
        body=body,
        headers=request_headers,
        reach_error_message="Failed to exchange the OIDC authorization code",
        invalid_json_message="OIDC token endpoint returned invalid JSON",
    )


def _validate_outbound_oidc_url(url: str) -> list[str]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise OIDCAuthError("OIDC endpoint URLs must use https", status_code=502)
    if parsed.username or parsed.password:
        raise OIDCAuthError("OIDC endpoint URLs must not contain credentials", status_code=502)
    hostname = str(parsed.hostname or "").strip()
    if not hostname:
        raise OIDCAuthError("OIDC endpoint URL was missing a hostname", status_code=502)
    try:
        port = parsed.port if parsed.port is not None else 443
    except ValueError as exc:
        raise OIDCAuthError("OIDC endpoint URL had an invalid port", status_code=502) from exc
    if port <= 0:
        raise OIDCAuthError("OIDC endpoint URL had an invalid port", status_code=502)

    exempt = _is_exempt_issuer_origin(parsed)
    literal_ip = _parse_ip_address(hostname)
    if literal_ip is not None:
        if _is_disallowed_oidc_ip(literal_ip, allow_private=exempt):
            if exempt:
                raise OIDCAuthError(
                    f"OIDC endpoint address {literal_ip} is not an authorized address for the configured issuer origin",
                    status_code=502,
                )
            raise OIDCAuthError(
                "OIDC endpoint URLs must not target private or local addresses",
                status_code=502,
            )
        return [str(literal_ip)]

    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise OIDCAuthError(
            f"OIDC endpoint host {hostname} could not be resolved to an approved address",
            status_code=502,
        ) from exc

    if not infos:
        raise OIDCAuthError(
            f"OIDC endpoint host {hostname} could not be resolved to an approved address",
            status_code=502,
        )

    approved: list[str] = []
    rejected: list[str] = []
    seen_approved: set[str] = set()
    seen_rejected: set[str] = set()
    for info in infos:
        sockaddr = info[4] if len(info) > 4 else None
        raw_ip = str(sockaddr[0]).strip() if isinstance(sockaddr, (tuple, list)) and sockaddr else ""
        address = _parse_ip_address(raw_ip)
        if address is None:
            raise OIDCAuthError(
                f"OIDC endpoint host {hostname} could not be resolved to an approved address",
                status_code=502,
            )
        ip_str = str(address)
        if _is_disallowed_oidc_ip(address, allow_private=exempt):
            if ip_str not in seen_rejected:
                seen_rejected.add(ip_str)
                rejected.append(ip_str)
        elif ip_str not in seen_approved:
            seen_approved.add(ip_str)
            approved.append(ip_str)

    if rejected:
        if exempt:
            if approved:
                raise OIDCAuthError(
                    f"OIDC endpoint host {hostname} resolved to a non-authorized address",
                    status_code=502,
                )
            raise OIDCAuthError(
                f"OIDC endpoint host {hostname} resolved to an address that is not an authorized address for the configured issuer origin",
                status_code=502,
            )
        raise OIDCAuthError(
            "OIDC endpoint URLs must not target private or local addresses",
            status_code=502,
        )

    if not approved:
        raise OIDCAuthError(
            f"OIDC endpoint host {hostname} could not be resolved to an approved address",
            status_code=502,
        )
    return approved


def _is_exempt_issuer_origin(target: urllib.parse.ParseResult) -> bool:
    """Return True when target matches the canonical origin of the configured OIDC issuer.

    The issuer is explicitly configured by the administrator (via
    ``webui_oidc.issuer`` or the ``HERMES_WEBUI_OIDC_ISSUER`` env var) and
    is already trusted with authentication tokens.

    Exemption is strictly scoped to the exact canonical origin (scheme,
    normalized hostname, and effective port, defaulting to 443 for HTTPS)
    to prevent discovery documents from pointing to arbitrary private
    services on other ports or hosts.
    """
    try:
        cfg = _resolve_oidc_config()
        issuer_raw = str(cfg.get("issuer") or "").strip()
        if not issuer_raw:
            return False
        issuer = urllib.parse.urlparse(issuer_raw)
        if not issuer.hostname:
            return False
        issuer_origin = (
            issuer.scheme.lower(),
            issuer.hostname.lower(),
            issuer.port if issuer.port is not None else 443,
        )
        target_origin = (
            target.scheme.lower(),
            (target.hostname or "").lower(),
            target.port if target.port is not None else 443,
        )
        return target_origin == issuer_origin
    except Exception:
        logger.debug("Failed to resolve OIDC config for issuer origin exemption", exc_info=True)
        return False


def _parse_ip_address(value: str):
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _is_disallowed_oidc_ip(address, *, allow_private: bool = False) -> bool:
    candidate = getattr(address, "ipv4_mapped", None) or address
    if (
        candidate.is_loopback
        or candidate.is_link_local
        or candidate.is_multicast
        or candidate.is_unspecified
        or candidate.is_reserved
        or getattr(candidate, "is_site_local", False)
    ):
        return True
    if allow_private and any(candidate in net for net in _EXEMPT_ORIGIN_PRIVATE_NETWORKS):
        return False
    return candidate.is_private or not candidate.is_global


def _reject_non_finite_json_constant(value: str):
    raise ValueError(f"OIDC JSON contained unsupported constant: {value}")


def _validate_id_token(
    token: str,
    *,
    client_id: str,
    issuer: str,
    nonce: str,
    jwks_uri: str,
) -> dict[str, Any]:
    header, claims, signed, signature = _parse_jwt(token)
    alg = str(header.get("alg") or "").strip()
    if not alg or alg == "none":
        raise OIDCAuthError("OIDC id_token uses an unsupported signing algorithm")
    jwks = _get_jwks_document(jwks_uri)
    try:
        public_key = _select_public_key(jwks, header)
    except OIDCAuthError as exc:
        if "did not contain the signing key" not in str(exc):
            raise
        jwks = _get_jwks_document(jwks_uri, force_refresh=True)
        public_key = _select_public_key(jwks, header)
    _verify_jwt_signature(public_key, alg, signed, signature)
    _validate_registered_claims(claims, client_id=client_id, issuer=issuer, nonce=nonce)
    if not str(claims.get("sub") or "").strip():
        raise OIDCAuthError("OIDC id_token did not include a subject")
    return claims


def _parse_jwt(token: str) -> tuple[dict[str, Any], dict[str, Any], bytes, bytes]:
    parts = token.split(".")
    if len(parts) != 3:
        raise OIDCAuthError("OIDC id_token was not a JWT")
    header_b64, payload_b64, signature_b64 = parts
    try:
        header = json.loads(
            _b64u_decode(header_b64),
            parse_constant=_reject_non_finite_json_constant,
        )
        claims = json.loads(
            _b64u_decode(payload_b64),
            parse_constant=_reject_non_finite_json_constant,
        )
        signature = _b64u_decode_bytes(signature_b64)
    except Exception as exc:
        raise OIDCAuthError("OIDC id_token could not be decoded") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise OIDCAuthError("OIDC id_token payload was malformed")
    signed = f"{header_b64}.{payload_b64}".encode("ascii")
    return header, claims, signed, signature


def _select_public_key(jwks: dict[str, Any], header: dict[str, Any]):
    keys = jwks.get("keys")
    if not isinstance(keys, list) or not keys:
        raise OIDCAuthError("OIDC JWKS did not contain any signing keys", status_code=502)
    kid = str(header.get("kid") or "").strip()
    alg = str(header.get("alg") or "").strip()
    matches = []
    for key in keys:
        if not isinstance(key, dict):
            continue
        if key.get("use") not in (None, "sig"):
            continue
        if kid and str(key.get("kid") or "").strip() != kid:
            continue
        if key.get("alg") not in (None, alg):
            continue
        if not _jwk_matches_alg_family(key, alg):
            continue
        matches.append(key)
    if not matches:
        raise OIDCAuthError("OIDC JWKS did not contain the signing key for this id_token", status_code=502)
    return _jwk_to_public_key(matches[0])


def _jwk_matches_alg_family(jwk: dict[str, Any], alg: str) -> bool:
    kty = str(jwk.get("kty") or "").strip()
    if alg.startswith("RS"):
        return kty == "RSA"
    if alg.startswith("ES"):
        return kty == "EC" and str(jwk.get("crv") or "").strip() == _ec_curve_for_alg(alg)
    return True


def _ec_curve_for_alg(alg: str) -> str:
    return {
        "ES256": "P-256",
        "ES384": "P-384",
        "ES512": "P-521",
    }.get(alg, "")


def _jwk_to_public_key(jwk: dict[str, Any]):
    kty = str(jwk.get("kty") or "").strip()
    if kty == "RSA":
        n = _int_from_b64u(jwk.get("n"))
        e = _int_from_b64u(jwk.get("e"))
        return rsa.RSAPublicNumbers(e, n).public_key()
    if kty == "EC":
        crv = str(jwk.get("crv") or "").strip()
        curve = {
            "P-256": ec.SECP256R1(),
            "P-384": ec.SECP384R1(),
            "P-521": ec.SECP521R1(),
        }.get(crv)
        if curve is None:
            raise OIDCAuthError(f"Unsupported OIDC EC curve: {crv}", status_code=502)
        x = _int_from_b64u(jwk.get("x"))
        y = _int_from_b64u(jwk.get("y"))
        return ec.EllipticCurvePublicNumbers(x, y, curve).public_key()
    raise OIDCAuthError(f"Unsupported OIDC key type: {kty}", status_code=502)


def _verify_jwt_signature(public_key, alg: str, signed: bytes, signature: bytes) -> None:
    try:
        if alg == "RS256":
            public_key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
            return
        if alg == "RS384":
            public_key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA384())
            return
        if alg == "RS512":
            public_key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA512())
            return
        if alg == "ES256":
            public_key.verify(_jose_ecdsa_signature_to_der(signature, 32), signed, ec.ECDSA(hashes.SHA256()))
            return
        if alg == "ES384":
            public_key.verify(_jose_ecdsa_signature_to_der(signature, 48), signed, ec.ECDSA(hashes.SHA384()))
            return
        if alg == "ES512":
            public_key.verify(_jose_ecdsa_signature_to_der(signature, 66), signed, ec.ECDSA(hashes.SHA512()))
            return
    except InvalidSignature as exc:
        raise OIDCAuthError("OIDC id_token signature verification failed") from exc
    raise OIDCAuthError(f"Unsupported OIDC signing algorithm: {alg}", status_code=502)


def _jose_ecdsa_signature_to_der(signature: bytes, part_size: int) -> bytes:
    if len(signature) != part_size * 2:
        raise OIDCAuthError("OIDC id_token ECDSA signature was malformed")
    r = int.from_bytes(signature[:part_size], "big")
    s = int.from_bytes(signature[part_size:], "big")
    return utils.encode_dss_signature(r, s)


def _validate_registered_claims(
    claims: dict[str, Any],
    *,
    client_id: str,
    issuer: str,
    nonce: str,
) -> None:
    now = time.time()
    if str(claims.get("iss") or "").strip() != issuer:
        raise OIDCAuthError("OIDC id_token issuer did not match the configured issuer")
    aud = claims.get("aud")
    if isinstance(aud, list):
        audiences = [str(item) for item in aud]
    elif aud is None:
        audiences = []
    else:
        audiences = [str(aud)]
    if client_id not in audiences:
        raise OIDCAuthError("OIDC id_token audience did not include this client")
    if len(audiences) > 1 and str(claims.get("azp") or "").strip() not in {"", client_id}:
        raise OIDCAuthError("OIDC id_token azp did not match this client")
    exp = _coerce_numeric_claim(claims, "exp")
    if exp is None or exp < now - _CLOCK_SKEW_SECONDS:
        raise OIDCAuthError("OIDC id_token has expired")
    nbf = _coerce_numeric_claim(claims, "nbf")
    if nbf is not None and nbf > now + _CLOCK_SKEW_SECONDS:
        raise OIDCAuthError("OIDC id_token is not valid yet")
    iat = _coerce_numeric_claim(claims, "iat")
    if iat is not None and iat > now + _CLOCK_SKEW_SECONDS:
        raise OIDCAuthError("OIDC id_token has an invalid issued-at time")
    if str(claims.get("nonce") or "").strip() != nonce:
        raise OIDCAuthError("OIDC id_token nonce did not match the login request")


def _coerce_numeric_claim(claims: dict[str, Any], name: str) -> float | None:
    value = claims.get(name)
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise OIDCAuthError(f"OIDC id_token claim {name} was not numeric") from exc
    if not math.isfinite(number):
        raise OIDCAuthError(f"OIDC id_token claim {name} was not numeric")
    return number


def _enforce_allowlist(
    claims: dict[str, Any],
    *,
    allow_claim: str,
    allow_values: list[str],
) -> None:
    if not allow_claim:
        return
    claim_value = _get_claim_path(claims, allow_claim)
    if claim_value is None:
        raise OIDCAuthError("OIDC identity is not allowed", status_code=403)
    actual_values = _claim_values(claim_value)
    if allow_values:
        if not any(value in actual_values for value in allow_values):
            raise OIDCAuthError("OIDC identity is not allowed", status_code=403)
        return
    if not actual_values:
        raise OIDCAuthError("OIDC identity is not allowed", status_code=403)


def _get_claim_path(claims: dict[str, Any], dotted_key: str) -> Any:
    current: Any = claims
    for part in dotted_key.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _claim_values(value: Any) -> set[str]:
    if isinstance(value, (list, tuple, set)):
        return {str(item) for item in value if str(item).strip()}
    if isinstance(value, dict):
        return {str(item) for item in value.values() if str(item).strip()}
    text = str(value or "").strip()
    return {text} if text else set()


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(data: str) -> str:
    return _b64u_decode_bytes(data).decode("utf-8")


def _b64u_decode_bytes(data: str) -> bytes:
    padded = data + "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _int_from_b64u(data: Any) -> int:
    if not data:
        raise OIDCAuthError("OIDC JWKS key was missing a required parameter", status_code=502)
    return int.from_bytes(_b64u_decode_bytes(str(data)), "big")
