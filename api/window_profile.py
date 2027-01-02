"""Per-window profile selection.

The ``hermes_profile`` cookie (#798) is scoped to the host, so every browser
window and tab shares it. When one window switched profile (or opened a
session owned by another profile, which auto-switches), every other open
window was silently re-scoped to that profile, and its next profile-scoped
call failed with ``409 session_profile_mismatch``.

The browser now pins a profile per window (``static/window_profile.js``) and
sends it with every request:

* the ``X-Hermes-Profile`` header, for any method (fetch); and
* the ``window_profile`` query parameter, for ``GET``/``HEAD`` only
  (``EventSource`` and browser-initiated media loads cannot send headers).
  State-changing requests never read the query parameter: a custom header
  cannot be set by a cross-site form or link, so a link cannot pick the
  profile a write runs as.

The cookie is still written by ``/api/profile/switch``, but it is now only the
default for windows that have not pinned a profile yet (a new window opens
with the last used profile).

An explicit window profile fails closed. It is applied only after
authentication succeeded. With auth enabled it is ignored for requests that
carry no verified session, so a public route never gets a caller-chosen
profile and an unauthenticated client cannot probe which profiles exist. A
malformed or unknown name is rejected with ``400 window_profile_invalid``
instead of falling back to the cookie, and a profile the session may not use
(a trusted-auth ``bound_profile``) is rejected with ``403
window_profile_forbidden``. Isolated-profile deployments ignore it: the
process serves exactly one profile.
"""

from __future__ import annotations

import logging
from typing import Optional
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

WINDOW_PROFILE_HEADER = 'X-Hermes-Profile'
WINDOW_PROFILE_QUERY_PARAM = 'window_profile'
_QUERY_METHODS = frozenset({'GET', 'HEAD'})


def read_window_profile_request(handler) -> Optional[str]:
    """Return the raw window profile the request asked for, or None.

    The value is not validated here; :func:`apply_window_profile` does that
    after authentication.
    """
    headers = getattr(handler, 'headers', None)
    if headers is not None:
        try:
            raw = headers.get(WINDOW_PROFILE_HEADER)
        except Exception:
            raw = None
        if raw is not None:
            return str(raw).strip()
    method = str(getattr(handler, 'command', '') or '').upper()
    if method not in _QUERY_METHODS:
        return None
    try:
        query = parse_qs(urlparse(getattr(handler, 'path', '') or '').query, keep_blank_values=True)
    except Exception:
        return None
    values = query.get(WINDOW_PROFILE_QUERY_PARAM)
    if not values:
        return None
    return str(values[0]).strip()


def _profile_exists(name: str) -> bool:
    from api.profiles import _is_root_profile, _resolve_named_profile_home

    if name == 'default' or _is_root_profile(name):
        return True
    try:
        return _resolve_named_profile_home(name).is_dir()
    except Exception:
        return False


def _request_has_verified_session(handler) -> bool:
    from api.auth import parse_cookie, verify_session

    cookie_value = parse_cookie(handler)
    return bool(cookie_value and verify_session(cookie_value))


def apply_window_profile(handler, requested: Optional[str]) -> Optional[tuple[int, dict]]:
    """Make *requested* this request's profile, or say why it cannot be.

    Call after ``check_auth`` succeeded. Returns None when the request may
    proceed (applied, or nothing to apply), else ``(status, body)`` for the
    error response.
    """
    if requested is None:
        return None
    from api.profiles import (
        _PROFILE_ID_RE,
        _is_isolated_profile_mode,
        _profiles_match,
        get_active_profile_name,
        set_request_profile,
    )

    if _is_isolated_profile_mode():
        return None
    try:
        from api.auth import is_auth_enabled

        auth_on = is_auth_enabled()
    except Exception:
        logger.warning("Failed to read auth state for window profile", exc_info=True)
        return 403, {'error': 'Window profile could not be verified', 'code': 'window_profile_forbidden'}
    if auth_on:
        try:
            has_session = _request_has_verified_session(handler)
        except Exception:
            logger.warning("Failed to verify session for window profile", exc_info=True)
            has_session = False
        if not has_session:
            # Only public routes get here without a session (check_auth
            # answered 401 for every other path). They must not run as a
            # caller-chosen profile, and the answer must not reveal whether
            # the profile exists, so the value is dropped.
            return None
    name = requested
    if not (name == 'default' or _PROFILE_ID_RE.fullmatch(name)) or not _profile_exists(name):
        return 400, {'error': 'Unknown window profile', 'code': 'window_profile_invalid'}
    set_request_profile(name)
    # A trusted-auth session bound to a profile pins the thread-local to that
    # profile during check_auth; setting the window profile above replaced it.
    # Re-check the binding against the requested profile.
    try:
        from api.auth import ensure_trusted_auth_session

        info = ensure_trusted_auth_session(handler) if auth_on else None
    except Exception:
        logger.warning("Failed to read trusted auth session for window profile", exc_info=True)
        return 403, {'error': 'Window profile could not be verified', 'code': 'window_profile_forbidden'}
    bound = str((info or {}).get('bound_profile') or '').strip() or None
    if bound and not _profiles_match(bound, name):
        set_request_profile(bound)
        return 403, {'error': 'Profile is bound to the current session', 'code': 'window_profile_forbidden'}
    if not _profiles_match(get_active_profile_name(), name):
        return 403, {'error': 'Window profile could not be applied', 'code': 'window_profile_forbidden'}
    return None


def reject_window_profile(handler) -> bool:
    """Read and apply this request's window profile (call after ``check_auth``).

    Returns False when the request may proceed. On refusal it sends the error
    response and returns True. The body has not been read yet, so the
    connection is closed instead of reused (#7550).
    """
    error = apply_window_profile(handler, read_window_profile_request(handler))
    if not error:
        return False
    from api.helpers import arm_connection_close_if_body_pending, j

    arm_connection_close_if_body_pending(handler)
    j(handler, error[1], status=error[0])
    return True
