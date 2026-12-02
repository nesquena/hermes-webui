"""Programmatic, request-scoped admission for the /client mount of an embedded WebUI."""
from api.helpers import j


def has_client_grant(handler):
    """A grant exists only inside synchronous dispatch of this exact request."""
    headers = getattr(handler, "_client_grant_headers", None)
    return headers is not None and headers is handler.headers


def serve_client_request(handler, parsed, route_func):
    admit = getattr(getattr(handler, "server", None), "client_admission", None)
    if admit is None or not (parsed.path == "/client" or parsed.path.startswith("/client/")):
        return False

    # The application owns the grant's whole lifetime, including streamed writes and cleanup.
    # A denied mount request is terminal. It never falls back to a browser login or cookie.
    try:
        _dispatch(handler, parsed, route_func, admit)
    except Exception:
        handler.close_connection = True
        raise
    return True


def _dispatch(handler, parsed, route_func, admit):
    from api.routes import _check_same_origin_browser_request

    with admit(handler, parsed) as query:
        if query is None:  # the provider already sent its denial
            return
        credentials = handler.headers.get_all("Authorization", [])
        if (handler.command not in ("GET", "POST") or not parsed.path.startswith("/client/api/")
                or len(credentials) != 1 or not credentials[0].startswith("Bearer ")
                or not credentials[0][7:].strip() or handler.headers.get_all("Cookie", [])
                or parsed.scheme or parsed.netloc or parsed.fragment or parsed.params
                or not isinstance(query, str) or not _check_same_origin_browser_request(handler)):
            handler.close_connection = True
            j(handler, {"error": "Client access denied"}, status=403)
            return

        route = parsed._replace(path=parsed.path[len("/client"):], query=query)
        handler._client_grant_headers = handler.headers
        try:
            handler.path = route.geturl()
            if route_func(handler, route) is False:
                j(handler, {"error": "not found"}, status=404)
        finally:
            del handler._client_grant_headers
