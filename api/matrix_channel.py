"""Profile-owned Matrix channel setup (salvaged from #6660 by @tylerthibault).

Writes only the active profile's ``.env`` with the MATRIX_* names the Agent's
registered Matrix platform reads (plugins/platforms/matrix interactive_setup /
gateway_env; env wins over config.yaml ``matrix:``). Secrets are write-only:
status reports presence, never values. Starting or restarting the gateway
stays with the existing /api/gateway/* lifecycle owner.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from api import profiles
from api.providers import _load_env_file, _write_env_file

# Every key the form owns; delete removes exactly these and nothing else.
_KEYS = ("MATRIX_HOMESERVER", "MATRIX_ACCESS_TOKEN", "MATRIX_USER_ID", "MATRIX_PASSWORD",
         "MATRIX_E2EE_MODE", "MATRIX_ENCRYPTION", "MATRIX_ALLOWED_USERS", "MATRIX_HOME_ROOM")
_USER_RE = re.compile(r"@[A-Za-z0-9._=/+\-]+:[A-Za-z0-9.\-\[\]:]+")
_ROOM_RE = re.compile(r"![A-Za-z0-9._~+/=\-]+(?::[A-Za-z0-9.\-\[\]:]+)?")  # room v12 IDs have no :server
_ENV_UNSAFE = re.compile(r"[\s#'\"\\$`]")  # cannot survive an unquoted .env line
_E2EE_ALIASES = {"required": ("required", "require", "true", "1", "yes", "on"),
                 "optional": ("optional", "prefer", "preferred")}


class ProfileChanged(ValueError):
    """The form was loaded for another profile (profile switch / other tab): 409, nothing written."""


def _active():
    return str(profiles.get_active_profile_name() or "default"), profiles.get_active_hermes_home() / ".env"


def _e2ee_mode(env: dict) -> str:
    """The adapter's resolution: explicit MATRIX_E2EE_MODE, else legacy MATRIX_ENCRYPTION."""
    raw = (env.get("MATRIX_E2EE_MODE") or "").strip().lower()
    if not raw:
        return "required" if (env.get("MATRIX_ENCRYPTION") or "").strip().lower() in ("true", "1", "yes") else "off"
    return next((mode for mode, aliases in _E2EE_ALIASES.items() if raw in aliases), "off")


def matrix_status() -> dict:
    profile, env_path = _active()
    env = _load_env_file(env_path)
    token, password = bool(env.get("MATRIX_ACCESS_TOKEN")), bool(env.get("MATRIX_PASSWORD"))
    return {
        "profile": profile,
        "configured": bool(env.get("MATRIX_HOMESERVER") and (token or password)),  # adapter _is_connected
        "homeserver": env.get("MATRIX_HOMESERVER", ""),
        "user_id": env.get("MATRIX_USER_ID", ""),
        "auth_method": "password" if password and not token else "access_token",
        "has_access_token": token,
        "has_password": password,
        "e2ee_mode": _e2ee_mode(env),
        "allowed_users": [u.strip() for u in env.get("MATRIX_ALLOWED_USERS", "").split(",") if u.strip()],
        "home_room": env.get("MATRIX_HOME_ROOM", ""),
    }


def _env_path_for(payload):
    if not isinstance(payload, dict):
        raise ValueError("request body must be an object")
    profile, env_path = _active()
    if payload.get("profile") != profile:
        raise ProfileChanged("The active profile changed; reload the Matrix settings before saving.")
    return env_path


def save_matrix(payload) -> dict:
    env_path = _env_path_for(payload)
    text = {k: str(payload.get(k) or "").strip() for k in ("homeserver", "access_token", "user_id", "password", "home_room")}
    if any(ch in value for value in text.values() for ch in "\r\n"):
        raise ValueError("values must not contain newline characters")
    homeserver = text["homeserver"].rstrip("/")
    url = urlparse(homeserver)
    if (url.scheme not in ("https", "http") or not url.hostname or url.username or url.password or url.query
            or url.fragment or _ENV_UNSAFE.search(homeserver)
            or (url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"))):
        raise ValueError("homeserver must be an https:// URL (http:// only for localhost)")
    method = payload.get("auth_method")
    if method not in ("access_token", "password"):
        raise ValueError("auth_method must be access_token or password")
    label, secret = method.replace("_", " "), text[method]
    secret_key, other_key = (("MATRIX_ACCESS_TOKEN", "MATRIX_PASSWORD") if method == "access_token"
                             else ("MATRIX_PASSWORD", "MATRIX_ACCESS_TOKEN"))
    if _ENV_UNSAFE.search(secret):
        raise ValueError(f"{label} contains whitespace, quotes, #, $ or a backslash, which a .env line cannot store safely")
    if not secret and not _load_env_file(env_path).get(secret_key):
        raise ValueError(f"{label} is required")
    if (text["user_id"] and not _USER_RE.fullmatch(text["user_id"])) or (method == "password" and not text["user_id"]):
        raise ValueError("user ID must look like @bot:example.org (required for password login)")
    raw_users = payload.get("allowed_users")
    if not isinstance(raw_users, (list, str)):
        raise ValueError("allowed users must be a list of user IDs")
    users = []
    for user in (str(u).strip() for u in (raw_users.split(",") if isinstance(raw_users, str) else raw_users)):
        if user and not _USER_RE.fullmatch(user):
            raise ValueError(f"invalid allowed user ID: {user[:80]}")
        if user and user not in users:
            users.append(user)
    if not users:
        raise ValueError("at least one allowed user ID is required, e.g. @you:example.org")
    if text["home_room"] and not _ROOM_RE.fullmatch(text["home_room"]):
        raise ValueError("home room must be a room ID like !abc123:example.org")
    mode = payload.get("e2ee_mode", "off")
    if mode not in ("off", "optional", "required"):
        raise ValueError("e2ee_mode must be off, optional or required")
    updates = {
        "MATRIX_HOMESERVER": homeserver, "MATRIX_USER_ID": text["user_id"] or None, other_key: None,
        "MATRIX_E2EE_MODE": mode, "MATRIX_ENCRYPTION": None,  # an explicit mode supersedes the legacy flag
        "MATRIX_ALLOWED_USERS": ",".join(users), "MATRIX_HOME_ROOM": text["home_room"] or None,
    }
    if secret:
        updates[secret_key] = secret
    # Not mirrored into os.environ: the WebUI process env is inherited by
    # `hermes --profile <other> gateway ...`, which would log in as this bot.
    _write_env_file(env_path, updates, mirror_environ=False)
    return matrix_status()


def delete_matrix(payload) -> dict:
    _write_env_file(_env_path_for(payload), dict.fromkeys(_KEYS), mirror_environ=False)
    return matrix_status()
