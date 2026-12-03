"""Profile-owned Matrix channel setup (salvaged from #6660 by @tylerthibault).

Writes only the active profile's ``.env`` with the MATRIX_* names the Agent's
registered Matrix platform reads (plugins/platforms/matrix interactive_setup /
gateway_env; env wins over config.yaml ``matrix:``). Secrets are write-only:
status reports presence, never values. Starting or restarting the gateway
stays with the existing /api/gateway/* lifecycle owner.
"""

from __future__ import annotations

import codecs
import contextlib
import os
import re
import tempfile
from urllib.parse import urlparse

from api import profiles

# Every key the form owns; delete removes exactly these and nothing else.
_KEYS = ("MATRIX_HOMESERVER", "MATRIX_ACCESS_TOKEN", "MATRIX_USER_ID", "MATRIX_PASSWORD",
         "MATRIX_E2EE_MODE", "MATRIX_ENCRYPTION", "MATRIX_ALLOWED_USERS", "MATRIX_HOME_ROOM")
# The scalar text fields and the labels their errors use.
_FIELDS = {"homeserver": "homeserver", "access_token": "access token", "user_id": "user ID",
           "password": "password", "home_room": "home room"}
_MAX_FIELD = 4096                            # characters per scalar field
_MAX_USERS, _MAX_USERS_CHARS = 256, 16384    # allow-list entries / total input size
_USER_RE = re.compile(r"@[A-Za-z0-9._=/+\-]+:[A-Za-z0-9.\-\[\]:]+")
_ROOM_RE = re.compile(r"![A-Za-z0-9._~+/=\-]+(?::[A-Za-z0-9.\-\[\]:]+)?")  # room v12 IDs have no :server
_ENV_UNSAFE = re.compile(r"[\s#'\"\\$`]")  # cannot survive an unquoted .env line
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_E2EE_ALIASES = {"required": ("required", "require", "true", "1", "yes", "on"),
                 "optional": ("optional", "prefer", "preferred")}
# Lines split like the Agent's dotenv parser (\r\n, \r or \n), endings kept so a
# rewrite can reproduce every other line byte-for-byte.
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
# The only lines the form edits (fail closed: one other line and it writes nothing).
# A quoted value must close on its own line; as in python-dotenv, \' and \" never
# close one, and a value is quoted when its first non-blank character is a quote.
_SIMPLE = re.compile(
    r"[ \t]*(?:#.*)?"                                             # blank or full-line comment
    r"|[ \t]*(?>(?P<export>export[ \t]+)?)(?P<key>[A-Za-z_][A-Za-z0-9_]*)[ \t]*=[^\S\r\n]*+"
    r"(?P<value>'(?:[^'\\]|\\'|\\(?!'))*'|\"(?:[^\"\\]|\\\"|\\(?!\"))*\"|(?![^\S\r\n]*['\"]).*)"
    r"(?:[^\S\r\n]*#.*)?[^\S\r\n]*"                               # optional inline comment
)
# Best-effort reading of lines outside that grammar, for status only.
_LOOSE = re.compile(r"[ \t]*(?:export[ \t]+)?'?(?P<key>[A-Za-z_][A-Za-z0-9_]*)'?[ \t]*=(?P<value>.*)")
# How python-dotenv reads a value: a quoted one decodes these escapes; an unquoted
# one ends where whitespace is followed by "#".
_QUOTED = re.compile(r"'(?:[^'\\]|\\'|\\(?!'))*'|\"(?:[^\"\\]|\\\"|\\(?!\"))*\"")
_ESCAPES = {"'": re.compile(r"\\[\\']"), '"': re.compile(r"\\[\\'\"abfnrtv]")}
_INLINE_COMMENT = re.compile(r"\s+#.*")
# Text after "KEY=" that is blanks then "#": python-dotenv 1.2.4 (the Agent on Python 3.14+)
# reads an empty value, 1.2.2 (below 3.14) reads the comment as the value.
_BLANK_THEN_COMMENT = re.compile(r"[^\S\r\n]+#")
_UNSUPPORTED = ("This profile's .env has lines this form can't safely edit, such as a multi-line "
                "value, a quoted key, or a Matrix setting with a ${VAR} reference or a blank value "
                "before a # comment. Edit its Matrix settings by hand.")


class ProfileChanged(ValueError):
    """The form was loaded for another profile (profile switch / other tab): 409, nothing written."""


def _active():
    return str(profiles.get_active_profile_name() or "default"), profiles.get_active_hermes_home() / ".env"


def _load(env_path):
    """(bom, lines, matches): the file split into lines (endings kept, one leading
    UTF-8 BOM set aside) and each line's ``_SIMPLE`` match, None where it has none."""
    try:
        text = env_path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        text = ""
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    lines = _LINE.findall(text[len(bom):])
    # The Agent strips every NUL from the file before parsing it, which can turn a
    # line that looks single-line here into a multi-line value there: never edit one.
    matches = [None if "\x00" in line else _SIMPLE.fullmatch(line.rstrip("\r\n")) for line in lines]
    # Never edit a file where the gateway may read an owned key differently from the form:
    # the Agent expands ${VAR} references (an empty expansion would still read as a saved
    # secret here), and the two supported python-dotenv versions read "KEY= # note" differently.
    return bom, lines, [None if match and match.group("key") in _KEYS and _ambiguous(line) else match
                        for line, match in zip(lines, matches, strict=True)]


def _ambiguous(line: str) -> bool:
    """True when the value after ``KEY=`` may not be what the gateway reads (see ``_load``)."""
    raw = line.rstrip("\r\n").split("=", 1)[1]
    return "${" in raw or bool(_BLANK_THEN_COMMENT.match(raw))


def _dotenv_value(raw: str) -> str:
    """The value python-dotenv reads from the text after ``KEY=``.

    ``KEY= # note`` reads as empty, the 1.2.4 reading (1.2.2 reads "# note"). A form-owned
    key written that way makes the file read-only for the form (``_load``), and
    ``_values`` reads an E2EE mode written that way as not encrypting.
    """
    if _BLANK_THEN_COMMENT.match(raw):
        return ""
    raw = raw.lstrip()
    quoted = _QUOTED.match(raw)
    if quoted:
        escapes = _ESCAPES[raw[0]]
        return escapes.sub(lambda m: codecs.decode(m.group(0), "unicode-escape"), quoted.group(0)[1:-1])
    if raw[:1] in ("'", '"'):  # the quote does not close on this line (a file the form won't edit)
        return raw.strip().strip('"').strip("'")
    return _INLINE_COMMENT.sub("", raw).rstrip()


def _values(lines, matches) -> dict:
    """KEY -> value as the Agent reads it: ``export KEY=`` lines count, the last copy
    wins; lines outside ``_SIMPLE`` are read on a best-effort basis."""
    values = {}
    for line, match in zip(lines, matches, strict=True):  # matches holds one entry per line
        match = match or _LOOSE.match(line)
        if match and match.group("key"):
            # Everything after the first "=", blanks included (keys never contain "=").
            raw = line.rstrip("\r\n").split("=", 1)[1]
            key = match.group("key")
            if key == "MATRIX_E2EE_MODE" and _BLANK_THEN_COMMENT.match(raw):
                # 1.2.2 reads "# note", an explicit mode that resolves to off; 1.2.4 reads
                # empty and falls back to MATRIX_ENCRYPTION. Never show encryption that one
                # of them doesn't have.
                values[key] = "off"
            else:
                values[key] = _dotenv_value(raw)
    return values


def _read_env(env_path) -> tuple[dict, bool]:
    """(values, editable): see ``_values``; editable is False when the form won't write the file."""
    try:
        _bom, lines, matches = _load(env_path)
    except (OSError, UnicodeError):
        return {}, False
    return _values(lines, matches), all(matches)


def _write_owned(env_path, updates: dict, require: tuple[str, str] | None = None,
                 e2ee_mode: str | None = None) -> None:
    """Apply ``updates`` (``None`` removes) to form-owned keys in one atomic 0600 replace.

    Refuses (ValueError, nothing written) unless every line is blank, a comment or
    a ``_SIMPLE`` single-line assignment, and, when ``require`` is ``(KEY, message)``,
    unless KEY has a value in the file as it is under the lock (a blank secret keeps
    the saved one only if it is still there). Every copy of an updated key counts,
    ``export KEY=`` lines included, because the Agent reads them all and the last
    one wins: a removal drops every copy, a new value replaces the first copy and
    drops the rest, and a missing key is appended. All other lines, and a leading
    BOM while any line remains, are kept byte-for-byte. Unlike ``_write_env_file``
    this never sets or pops ``os.environ``, which every gateway launch inherits.

    When ``e2ee_mode`` is given and equals the mode the file already resolves to, the
    two E2EE keys are left exactly as they are. The form can only show what this
    file says (not config.yaml's ``platforms.matrix.e2ee_mode``, nor ``${VAR}``
    values), so a save that did not change the mode must not rewrite it.
    """
    from api.streaming import _ENV_LOCK  # the lock _write_env_file holds for these files

    with _ENV_LOCK:
        try:
            bom, lines, matches = _load(env_path)
        except UnicodeDecodeError:
            raise ValueError(_UNSUPPORTED) from None
        if not all(matches):
            raise ValueError(_UNSUPPORTED)
        current = _values(lines, matches)
        if require and not current.get(require[0]):
            raise ValueError(require[1])
        if e2ee_mode is not None and _e2ee_mode(current) == e2ee_mode:
            updates = {k: v for k, v in updates.items() if k not in ("MATRIX_E2EE_MODE", "MATRIX_ENCRYPTION")}
        out, placed = [], set()
        for line, match in zip(lines, matches, strict=True):  # matches holds one entry per line
            key = match.group("key") if match else None
            if match is None or key not in updates:
                out.append(line)
            elif updates[key] is not None and key not in placed:
                placed.add(key)
                eol = "\r\n" if line.endswith("\r\n") else "\n"
                out.append(f"{match.group('export') and 'export ' or ''}{key}={updates[key]}{eol}")
        added = [f"{key}={value}\n" for key, value in updates.items() if value is not None and key not in placed]
        if added:
            if out and not out[-1].endswith(("\n", "\r")):
                out[-1] += "\n"
            if out and out[-1].strip():
                out.append("\n")
            out += added
        if out == lines:
            return
        body = "".join(out)
        data = (bom + body if body else "").encode("utf-8")
        env_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(env_path.parent), prefix=".env_", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, env_path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


def _e2ee_mode(env: dict) -> str:
    """The adapter's resolution: explicit MATRIX_E2EE_MODE, else legacy MATRIX_ENCRYPTION."""
    raw = (env.get("MATRIX_E2EE_MODE") or "").strip().lower()
    if not raw:
        # The Agent's env bridge uses is_truthy_value (utils/env.py TRUTHY_STRINGS).
        return "required" if (env.get("MATRIX_ENCRYPTION") or "").strip().lower() in ("true", "1", "yes", "on") else "off"
    return next((mode for mode, aliases in _E2EE_ALIASES.items() if raw in aliases), "off")


def matrix_status() -> dict:
    profile, env_path = _active()
    env, editable = _read_env(env_path)
    token, password = bool(env.get("MATRIX_ACCESS_TOKEN")), bool(env.get("MATRIX_PASSWORD"))
    return {
        "profile": profile,
        "editable": editable,  # False: the form refuses to write this file (best-effort values)
        "configured": bool(env.get("MATRIX_HOMESERVER") and (token or password)),  # adapter _is_connected
        "has_any": any(key in env for key in _KEYS),  # Remove has something to delete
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


def _allowed_users(raw) -> list[str]:
    """One user ID per line (commas also separate); de-duplicated in order."""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError("allowed users must be a list of user IDs")
    too_many = f"allowed users: at most {_MAX_USERS} IDs and 16 KiB in total"
    if len(raw) + sum(map(len, raw)) > _MAX_USERS_CHARS:
        raise ValueError(too_many)
    users = []
    for user in (part.strip() for item in raw for part in re.split(r"[\r\n,]", item)):
        if _CONTROL.search(user):
            raise ValueError("allowed user IDs must not contain control characters")
        if user and not _USER_RE.fullmatch(user):
            raise ValueError(f"invalid allowed user ID: {user[:80]}")
        if user:
            users.append(user)
    users = list(dict.fromkeys(users))
    if not users:
        raise ValueError("at least one allowed user ID is required, e.g. @you:example.org")
    if len(users) > _MAX_USERS:
        raise ValueError(too_many)
    return users


def save_matrix(payload) -> dict:
    env_path = _env_path_for(payload)
    if not _read_env(env_path)[1]:  # say so before any field error; _write_owned re-checks under the lock
        raise ValueError(_UNSUPPORTED)
    text = {}
    for field, label in _FIELDS.items():
        value = str(payload.get(field) or "").strip()
        if len(value) > _MAX_FIELD:
            raise ValueError(f"{label} is too long (at most {_MAX_FIELD} characters)")
        if _CONTROL.search(value):
            raise ValueError(f"{label} must not contain newlines or other control characters")
        text[field] = value
    homeserver = text["homeserver"].rstrip("/")
    url = urlparse(homeserver)
    if (url.scheme not in ("https", "http") or not url.hostname or url.username or url.password or url.query
            or url.fragment or _ENV_UNSAFE.search(homeserver)
            or (url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"))):
        raise ValueError("homeserver must be an https:// URL (http:// only for localhost)")
    method = payload.get("auth_method")
    if method not in ("access_token", "password"):
        raise ValueError("auth_method must be access_token or password")
    label, secret = _FIELDS[method], text[method]
    secret_key, other_key = (("MATRIX_ACCESS_TOKEN", "MATRIX_PASSWORD") if method == "access_token"
                             else ("MATRIX_PASSWORD", "MATRIX_ACCESS_TOKEN"))
    if _ENV_UNSAFE.search(secret):
        raise ValueError(f"{label} contains whitespace, quotes, #, $ or a backslash, which a .env line cannot store safely")
    if (text["user_id"] and not _USER_RE.fullmatch(text["user_id"])) or (method == "password" and not text["user_id"]):
        raise ValueError("user ID must look like @bot:example.org (required for password login)")
    users = _allowed_users(payload.get("allowed_users"))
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
    # A blank secret keeps the saved one, judged under the lock against the file as it
    # is then: another tab may have switched the login method and removed it meanwhile.
    _write_owned(env_path, updates, require=None if secret else (secret_key, f"{label} is required"),
                 e2ee_mode=mode)
    return matrix_status()


def delete_matrix(payload) -> dict:
    _write_owned(_env_path_for(payload), dict.fromkeys(_KEYS))
    return matrix_status()
