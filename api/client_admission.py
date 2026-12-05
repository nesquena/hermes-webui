"""Programmatic, request-scoped admission for the /client mount of an embedded WebUI."""
import re
from urllib.parse import urlparse

from api.helpers import j


def _client_path(path):
    return path == "/client" or path.startswith("/client/")


def access_log_path(handler):
    """Strip query fields at recording time, including for methods without an admission handler."""
    mounted = getattr(handler, "_client_log_path", None)
    if mounted is not None:
        return mounted
    target = getattr(handler, "path", None) or "-"
    if getattr(getattr(handler, "server", None), "client_admission", None) is None:
        return target
    try:
        path = urlparse(target).path
    except ValueError:
        return target.partition("?")[0]
    return path if _client_path(path) else target


def has_client_grant(handler):
    """A grant exists only inside synchronous dispatch of this exact request."""
    headers = getattr(handler, "_client_grant_headers", None)
    return headers is not None and headers is handler.headers


def _request_error(handler, parsed):
    from api.routes import _check_same_origin_browser_request

    extra_get = (handler.command == "GET" and parsed.path.startswith("/client/")
                 and parsed.path[len("/client"):] in getattr(handler.server, "client_get_paths", ()))
    if (handler.command not in ("GET", "POST") or not (parsed.path.startswith("/client/api/") or extra_get)
            or parsed.scheme or parsed.netloc or parsed.fragment or parsed.params):
        return 404
    credentials = handler.headers.get_all("Authorization", [])
    if len(credentials) != 1 or not re.fullmatch(r"Bearer [A-Za-z0-9._~+/-]+={0,2}", credentials[0]):
        return 401
    if handler.headers.get_all("Cookie", []) or not _check_same_origin_browser_request(handler):
        return 403
    return None


def serve_client_request(handler, parsed, route_func):
    admit = getattr(getattr(handler, "server", None), "client_admission", None)
    if admit is None or not _client_path(parsed.path):
        return False

    # Core errors and access logs for this mount do not need query parameters.
    original_path = handler.path
    handler._client_log_path = parsed.path
    handler.requestline = f"{handler.command} {parsed.path} {handler.request_version}"
    try:
        status = _request_error(handler, parsed)
        if status is not None:
            handler.path = parsed.path
            handler.close_connection = True
            j(handler, {"error": "Client access denied"}, status=status)
            return True

        with admit(handler, parsed) as query:
            try:
                if query is None:  # the provider already sent its denial
                    return True
                if not isinstance(query, str):
                    raise TypeError("Client admission must yield an approved query or None")
                route = parsed._replace(path=parsed.path[len("/client"):], query=query)
                handler._client_grant_headers = handler.headers
                handler.path = route.geturl()
                if route_func(handler, route) is False:
                    j(handler, {"error": "not found"}, status=404)
            finally:
                handler.__dict__.pop("_client_grant_headers", None)
                handler.path = original_path
    except Exception:
        handler.path = parsed.path
        handler.close_connection = True
        raise
    finally:
        del handler._client_log_path
    return True
