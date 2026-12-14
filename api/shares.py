"""
Hermes Web UI -- public read-only share snapshots.

Stores a sanitized, immutable snapshot of a conversation under STATE_DIR/shares.
The snapshot is intentionally narrower than a full session export so public
links do not leak local workspace paths, profile details, or raw tool payloads.
"""

from __future__ import annotations

import base64
import errno
import html
import io
import json
import logging
import mimetypes
import os
import re
import secrets
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from api.config import STATE_DIR
from api.helpers import _json_response_body, redact_session_data, split_media_token_ref
# _redact_fn_cached is the ALWAYS-ON credential redactor (agent redactor with
# force=True + local fallback regex). Unlike redact_session_data it does NOT
# consult the user-toggleable api_redact_enabled setting — a public share is a
# hard safety boundary that must redact credentials even if the operator turned
# API-response redaction off.
from api.helpers import _redact_fn_cached as _force_redact_credentials

logger = logging.getLogger(__name__)

SHARES_DIR = STATE_DIR / "shares"
_SHARE_LOCK = threading.Lock()


def _ensure_share_dir() -> None:
    SHARES_DIR.mkdir(parents=True, exist_ok=True)


def _share_path(token: str) -> Path:
    token = str(token or "").strip()
    if not token:
        raise ValueError("share token is required")
    if not token.replace("-", "").replace("_", "").isalnum():
        raise ValueError("invalid share token")
    return SHARES_DIR / f"{token}.json"


def _write_json_atomic(path: Path, payload: dict) -> None:
    body = _json_response_body(payload, pretty=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f"{path.stem}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _share_message_text(message: dict) -> str:
    content = message.get("content") if isinstance(message, dict) else ""
    if isinstance(content, list):
        parts = []
        for item in content:
            if not isinstance(item, dict):
                # Non-dict list items (e.g. nested structures) are NOT plain text —
                # never stringify them into the public snapshot.
                continue
            if item.get("type") == "text":
                # Only append genuine string text — a dict-valued "text" (possible
                # via /api/session/import) must NOT be str()'d into the public
                # snapshot (that would publish structured/tool payload verbatim).
                _t = item.get("text")
                if isinstance(_t, str):
                    parts.append(_t)
        return "".join(parts).strip()
    if isinstance(content, str):
        return content.strip()
    # A dict/other structured content (e.g. a tool-result object) is NOT shareable
    # text — do NOT str() it (that would publish raw structured/tool payload).
    return ""


def _redact_share_paths(text: str, extra_paths) -> str:
    """Strip known local session/workspace/home paths out of public-share text.

    A workspace path or Hermes home can be embedded inside message prose (an
    agent quoting a file path, a traceback, etc.). Redact the concrete local
    paths so a public share never discloses the operator's filesystem layout.
    """
    if not isinstance(text, str) or not text:
        return text
    for p in extra_paths:
        if not p:
            continue
        p = str(p).strip()
        if len(p) >= 4 and p in text:
            text = text.replace(p, "[redacted-path]")
    return text


# Regex matching local MEDIA:<path> references — same pattern that
# _inlineMediaHtmlForRef() in ui.js handles when rendering messages.
# Excludes MEDIA: followed by http/https URLs so external images pass
# through unchanged.  file:// references are NOT matched here — they are
# always rejected at the public-share boundary (absolute, un-scoped).
# `data:` URIs DO match, and _replace_ref() always replaces them with
# _INLINE_DATA_PLACEHOLDER without touching the filesystem: feeding a multi-KB
# base64 blob to Path(...).resolve()/stat() raised OSError ENAMETOOLONG (errno
# 36) and 500'd share creation (#7949). _sanitize_message() already removes
# them in _placeholder_inline_data_uris(); the branch keeps direct callers safe.
_SHARE_MEDIA_RE = re.compile(
    r"MEDIA:(?!https?://)([^\s\)\]>]+)"
)

# Content-supplied inline data: URIs are never published in a public share.
# Their bytes are opaque to the credential redactor (base64 or %-encoding), and
# an image that renders hides whatever follows a valid header, so a public
# share replaces every one of them with this placeholder. Only the server-side
# embed of verified local files (_embed_share_media) may add data: URIs, and
# it runs after the placeholder pass.
_INLINE_DATA_PLACEHOLDER = "[*Inline attachment omitted from public share*]"
# Catch-all: a "data:" that starts a URI (followed by a type/subtype, ";" or
# ",") is removed through the end of its token, the first whitespace, angle
# bracket, paren, square bracket or backtick. Parameters are not parsed, so
# colon-bearing and quoted parameter forms are covered too, and each match
# consumes its whole token, which keeps the scan linear. Prose such as
# "data: 5 rows", "metadata:" or "data:key,value" is left alone.
_CONTENT_DATA_URI_RE = re.compile(
    r"\bdata:(?=[a-z0-9!#$&^_.+-]+/|[;,])[^\s<>()\[\]`]*",
    re.IGNORECASE,
)
# A whole markdown image whose destination is a data: URI, including the
# <angle-bracket> form and an optional title. The alt text stops at the next
# "![" and the destination at an unbalanced paren or newline, which keeps the
# scan linear; anything this misses is still caught by the passes below.
# "(?:<\s*)?" rather than "<?\s*": two adjacent optional whitespace runs
# backtrack quadratically on a long whitespace run.
_CONTENT_MD_DATA_IMAGE_RE = re.compile(
    r"!\[(?:[^\]!]|!(?!\[))*\]\(\s*(?:<\s*)?data:(?:[^()\n]|\([^()\n]*\))*\)",
    re.IGNORECASE,
)
# The share renderer's own image rule (renderMd matches ![alt](data:image/...)
# up to the first ")" across newlines, and shows a 64-character stub when the
# URI fails its strict check). Applied only to the text up to the last ")" so
# every opener finds a closer, which keeps it linear.
_CONTENT_MD_DATA_IMAGE_LOOSE_RE = re.compile(
    r"!\[(?:[^\]!]|!(?!\[))*\]\(data:image/[^)]*\)",
    re.IGNORECASE,
)
# A raw or entity-escaped <img ...> tag (renderMd decodes &lt;/&gt; first).
# The body stops only at ">" / "&gt;", exactly like renderMd's own tag
# recognizers (<img\b[^>]*> and <\/?[a-z][^>]*>), so a "<" or "&lt;" inside an
# attribute value cannot hide a tag from this pass that the renderer will
# still consume (and drop, together with any payload left in its attributes).
_CONTENT_IMG_TAG_RE = re.compile(
    r"(?:<|&lt;)\s*img\b(?:[^>&]|&(?!gt;))*(?:>|&gt;)",
    re.IGNORECASE,
)
# Quoted values of attributes that only ever hold text. An <img> is replaced
# when it contains a URI-shaped data: anywhere, or any "data:" outside these
# values, so an https image whose alt text says "metadata:" or "data: 5 rows"
# keeps rendering while every other data: still fails closed.
_IMG_TEXT_ATTR_RE = re.compile(
    r"(?<![\w:-])(?:alt|title|aria-label|aria-description)\s*=\s*(?:\"[^\"]*\"|'[^']*')",
    re.IGNORECASE,
)
_DATA_SCHEME_RE = re.compile(r"data:", re.IGNORECASE)
# A "data:" that starts a URI even inside a text attribute. Whitespace after
# the scheme is allowed because the browser's data: URL processor strips it.
# Used to replace the whole tag, so a newline-split URI cannot leave its
# payload behind in an alt or title value.
_DATA_URI_START_RE = re.compile(
    r"\bdata:\s*(?=[a-z0-9!#$&^_.+-]+/|[;,])", re.IGNORECASE
)

# Max size (in bytes) for files we'll embed as base64 in a share snapshot.
_SHARE_EMBED_MAX_BYTES = 512 * 1024  # 512 KiB

# Only these image MIME types may be embedded in public shares.
# Non-image files and SVG are NEVER embedded — embedding arbitrary file
# bytes circumvents the credential-redaction boundary that protects
# message prose, and a public share is not a file-transfer service.
# SVG is excluded because it is the only text-bearing type in this set;
# agent-authored SVGs can carry credentials in their text content which
# _redact_share_paths (which only touches message prose, not embedded
# bytes) cannot reach.
_SHARE_ALLOWED_MIME_TYPES: frozenset[str] = frozenset({
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
})

# SVG namespace URI used during sanitisation.
_SVG_NS = "http://www.w3.org/2000/svg"

# Pattern matching on* event-handler attributes.
_ON_ATTR_RE = re.compile(r"^on\w+$", re.IGNORECASE)

# Dangerous href/xlink:href schemes.
_DANGEROUS_HREF_RE = re.compile(r"^\s*javascript\s*:", re.IGNORECASE)

# Static placeholder emitted when a media reference cannot be embedded.
_PLACEHOLDER = "[*Local attachment omitted from public share*]"

# Magic byte signatures for allowed image formats — content-based validation
# that catches mismatched extensions (e.g. a .png that is actually a script).
# SVG is excluded here because it is validated by XML parsing in
# _sanitize_svg_bytes.
_IMAGE_MAGIC: dict[str, bytes] = {
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
    "image/gif": b"GIF8",
    "image/webp": b"RIFF",
}
# Offset for WebP magic: "RIFF" at 0, file size at 4, "WEBP" at 8.
_WEBP_MAGIC_OFFSET = 8
_WEBP_MAGIC = b"WEBP"


def _check_image_magic(data: bytes, mime_type: str) -> bool:
    """Verify *data* header bytes match the expected magic for *mime_type*.

    Returns ``True`` if the content is consistent with the claimed type.
    SVG is exempt because it is validated structurally by
    :func:`_sanitize_svg_bytes`.
    """
    if mime_type == "image/svg+xml":
        return True
    magic = _IMAGE_MAGIC.get(mime_type)
    if magic is None:
        return False
    if not data.startswith(magic):
        return False
    # Extra check for WebP: "WEBP" at offset 8.
    if mime_type == "image/webp":
        if len(data) < 12 or data[_WEBP_MAGIC_OFFSET:_WEBP_MAGIC_OFFSET + 4] != _WEBP_MAGIC:
            return False
    return True


def _sanitize_svg_bytes(data: bytes) -> bytes:
    """Strip script elements, on* handlers, and javascript: hrefs from SVG.

    SVG images served via ``<img src="data:image/svg+xml;base64,…">`` are
    sandboxed by modern browsers and script execution is blocked.  However,
    a sufficiently determined adversary with an older or exotic client may
    still extract credentials embedded in the SVG, so we strip the unsafe
    content at the server before it ever reaches a share page.

    Returns sanitised SVG bytes on success, or the original *data* unchanged
    if the content cannot be parsed as XML (fail-closed).
    """
    try:
        ET.register_namespace("", _SVG_NS)
        root = ET.fromstring(data.decode("utf-8", errors="replace"))
    except ET.ParseError:
        # Not valid XML — cannot sanitise safely.  Return a minimal empty SVG
        # so the <img> renders nothing rather than embedding un-sanitised bytes.
        return b'<svg xmlns="http://www.w3.org/2000/svg"/>'

    # Walk the tree depth-first, stripping on* attrs, dangerous hrefs,
    # and removing <script> children.
    def _walk(elem: ET.Element) -> None:
        for attr_name in list(elem.attrib):
            if _ON_ATTR_RE.match(attr_name):
                del elem.attrib[attr_name]
            elif attr_name in ("href", "xlink:href", "{http://www.w3.org/1999/xlink}href"):
                val = elem.attrib[attr_name]
                if _DANGEROUS_HREF_RE.match(val):
                    del elem.attrib[attr_name]

        for child in list(elem):
            tag = child.tag.split("}", 1)[-1] if "}" in child.tag else child.tag
            if tag == "script":
                elem.remove(child)
            else:
                _walk(child)

    _walk(root)

    buf = io.BytesIO()
    tree = ET.ElementTree(root)
    tree.write(buf, encoding="utf-8", xml_declaration=False)
    return buf.getvalue()


def _placeholder_inline_data_uris(text: str) -> str:
    """Replace every content-supplied inline ``data:`` URI with a placeholder.

    Covers markdown images (inline, ``<angle>``, titled), raw and
    entity-escaped ``<img>`` tags, ``MEDIA:data:`` tokens, and, as a final
    catch-all, a ``data:`` URI anywhere else (reference definitions, links,
    code, prose), whatever its declared type or letter case. Whole constructs
    are replaced first so the placeholder reads cleanly; the catch-all
    guarantees no data: URI survives. Never decodes or re-encodes a payload.

    Must run BEFORE :func:`_embed_share_media`, whose verified local-file
    ``<img src="data:...">`` output is the only data: URI a share may contain.
    """
    if not isinstance(text, str) or not text or not _DATA_SCHEME_RE.search(text):
        return text

    def _img_tag(m: re.Match) -> str:
        tag = m.group(0)
        if _DATA_URI_START_RE.search(tag):
            return _INLINE_DATA_PLACEHOLDER
        rest = _IMG_TEXT_ATTR_RE.sub("", tag)
        return _INLINE_DATA_PLACEHOLDER if _DATA_SCHEME_RE.search(rest) else tag

    def _media_ref(m: re.Match) -> str:
        parts = split_media_token_ref(m.string, m)
        if not parts or parts[0].strip()[:5].lower() != "data:":
            return m.group(0)
        return _INLINE_DATA_PLACEHOLDER + parts[1]

    # Applied only up to the last ">" or "&gt;" so every opener finds a
    # closer, which keeps the scan linear on unclosed "<img" runs. "&gt;"
    # contains no ">" character, so both are needed.
    entity_end = text.rfind("&gt;")
    cut = max(text.rfind(">") + 1, entity_end + 4 if entity_end >= 0 else 0)
    if cut:
        text = _CONTENT_IMG_TAG_RE.sub(_img_tag, text[:cut]) + text[cut:]
    text = _CONTENT_MD_DATA_IMAGE_RE.sub(_INLINE_DATA_PLACEHOLDER, text)
    cut = text.rfind(")") + 1
    if cut:
        text = (
            _CONTENT_MD_DATA_IMAGE_LOOSE_RE.sub(_INLINE_DATA_PLACEHOLDER, text[:cut])
            + text[cut:]
        )
    text = _SHARE_MEDIA_RE.sub(_media_ref, text)
    return _CONTENT_DATA_URI_RE.sub(_INLINE_DATA_PLACEHOLDER, text)


def _embed_share_media(
    text: str, *, allowed_roots: tuple[Path, ...] = (), trusted_roots: tuple[Path, ...] = ()
) -> str:
    """Find local MEDIA: references and replace them with inline <img> tags.

    Only paths that name a regular file inside at least one of
    *allowed_roots* are honoured.  Absolute paths outside the roots,
    ``file://`` URIs, ``..`` components, ANY symlinked component below a
    root, non-image MIME types, and files larger than
    ``_SHARE_EMBED_MAX_BYTES`` are all replaced with a static placeholder —
    no file content leaves the server.

    On POSIX the file is opened by walking from ``/`` through the resolved
    allowed root and on to the file one component at a time with
    ``O_NOFOLLOW``; its type, size and bytes all come from that SAME
    descriptor, so a concurrent writer inside a root cannot swap a directory
    or the file between validation and read (#6126).  On Windows the file is
    opened once and the OPENED handle's final path must lie inside the
    resolved root before anything is read from it.  Anything unverifiable
    fails closed.

    *allowed_roots* are resolved here; one that cannot be (symlink loop,
    EINVAL) is dropped.  *trusted_roots* were resolved at trust time (the
    attachment root, at startup) and are walked as given, never re-resolved
    by name, so a symlink planted later inside another root cannot redirect
    them (#8590).

    This runs BEFORE :func:`_redact_share_paths` so the concrete file path
    is still available for the allowed-roots check.
    """
    if not isinstance(text, str) or not text:
        return text

    windows = _share_platform_is_windows()
    configured: list = []
    allowed: list = []
    for root in allowed_roots:
        try:
            resolved = Path(root).resolve() if root else None
        except (OSError, RuntimeError, ValueError):
            resolved = None  # #8590: an unresolvable root is dropped, never a 500
        if resolved is not None:
            configured.append(root)
            allowed.append(resolved)
    configured += [r for r in trusted_roots if r]
    allowed += [r for r in trusted_roots if r]
    root_spellings = _share_root_spellings(configured, allowed, windows=windows)

    def _replace_ref(m: re.Match) -> str:
        parts = split_media_token_ref(text, m)
        if not parts:
            return m.group(0)
        raw, suffix = parts
        raw = raw.strip()
        if not raw:
            return m.group(0)

        # --- Inline data: URI — never embedded, never resolved as a path ------
        if raw[:5].lower() == "data:":
            return _INLINE_DATA_PLACEHOLDER + suffix

        # --- Resolve and validate against allowed roots -----------------------
        candidates = _share_ref_candidates(raw, allowed, root_spellings, windows=windows)
        if not candidates:
            return _PLACEHOLDER + suffix
        first_root, first_names = candidates[0]
        name = first_names[-1]

        # --- MIME allow-list (images only) ------------------------------------
        mime_type, _ = mimetypes.guess_type(os.path.join(str(first_root), *first_names))
        if not mime_type or mime_type not in _SHARE_ALLOWED_MIME_TYPES:
            return _PLACEHOLDER + suffix

        # --- Size guard + bounded read from ONE verified descriptor (#6126) ---
        data = _read_share_media(candidates, _SHARE_EMBED_MAX_BYTES, windows=windows)
        if data is None:
            return _PLACEHOLDER + suffix

        # --- Embed as base64 <img> -------------------------------------------
        try:
            # Content-based MIME validation: verify the actual file header
            # matches the claimed MIME type — catches extension-spoofed files
            # (e.g. a script renamed to .png).
            if not _check_image_magic(data, mime_type):
                return _PLACEHOLDER + suffix
            # Sanitise SVG content before embedding — SVG can carry
            # <script> elements and on* event handlers that could leak
            # credentials in the context of a public share page.
            if mime_type == "image/svg+xml":
                data = _sanitize_svg_bytes(data)
            b64 = base64.b64encode(data).decode("ascii")
            # HTML-escape the filename so a crafted name like
            # '"><script>alert(1)</script>' cannot break out of the
            # attribute and inject script into the share page.
            safe_name = html.escape(name, quote=True)
            return (
                f'<img src="data:{mime_type};base64,{b64}"'
                f' class="msg-media-img" alt="{safe_name}"'
                f' loading="lazy">'
            ) + suffix
        except (OSError, MemoryError):
            return _PLACEHOLDER + suffix

    return _SHARE_MEDIA_RE.sub(_replace_ref, text)


def _share_platform_is_windows() -> bool:
    """True on native Windows, where shares use the verify-after-open reader."""
    return os.name == "nt"


def _share_root_spellings(configured, allowed, *, windows: bool = False) -> list[tuple[Path, list[str]]]:
    """Lexical spellings of each allowed root as ``(resolved root, components)``.

    The resolved spelling and the configured absolute spelling both map onto
    the resolved root, so an absolute ref written against either works.  The
    root itself is trusted configuration; only names BELOW it are
    attacker-influenced, and those are never followed.  On Windows the
    components are ``normcase``-d (matching is case-insensitive, as before)
    and a ``\\\\?\\`` spelling is also accepted without its prefix.
    """
    import ntpath

    abspath = ntpath.abspath if windows else os.path.abspath
    spellings: list[tuple[Path, list[str]]] = []
    for conf, root in zip(configured, allowed, strict=True):
        texts = [str(root), abspath(str(conf))]
        if windows:
            texts += [plain for plain in map(_share_win_plain_path, texts) if plain]
        for text in texts:
            parts = _share_path_components(text, windows=windows)
            if parts is None or (windows and not ntpath.splitdrive(text)[0]):
                continue  # never widen a root to "/" on an odd spelling
            if windows:
                parts = [ntpath.normcase(part) for part in parts]
            if (root, parts) not in spellings:
                spellings.append((root, parts))
    return spellings


def _share_ref_candidates(raw: str, allowed, root_spellings, *, windows: bool = False) -> list[tuple[Path, list[str]]]:
    """Map *raw* to ``(allowed root, component names)`` pairs, lexically.

    No filesystem access happens here; the file is opened by
    :func:`_read_share_media`.

    - ``file://`` is always rejected (absolute, un-scoped).
    - Absolute paths (``/…``, ``~…``; on Windows also ``C:\\…`` and UNC)
      must sit lexically under a root spelling, by whole components.
    - Relative paths are anchored at each allowed root in turn so they
      don't silently anchor to the server's process CWD.
    - ``..`` refuses the whole ref; empty and ``.`` components are dropped.
    """
    import ntpath

    if raw.startswith("file://"):
        return []

    # Defensive length / newline guard (#7949). A real local attachment
    # path is short; an over-long or newline-bearing token (e.g. a
    # data:...;base64,<blob> URI that slipped past the caller) is never a
    # valid file and must never be handed to the filesystem (an
    # over-length name raises OSError ENAMETOOLONG, errno 36).
    # 4096 comfortably exceeds any real PATH_MAX-bounded attachment path.
    if len(raw) > 4096 or "\n" in raw or "\x00" in raw:
        return []

    if windows:
        absolute = raw[:1] in ("/", "\\", "~") or bool(ntpath.splitdrive(raw)[0])
    else:
        absolute = raw.startswith("/") or raw.startswith("~")

    # --- Absolute paths: lexical allow-list check against root spellings ----
    if absolute:
        try:
            # ``~user`` expansion looks the name up in the password
            # database; a malformed name (e.g. a lone surrogate) raises
            # UnicodeEncodeError, which must become the placeholder, not
            # fail the whole share snapshot (#6126 round 1).
            expanded = (ntpath.expanduser if windows else os.path.expanduser)(raw)
        except (OSError, ValueError, RuntimeError):
            return []
        if windows:
            if expanded.replace("/", "\\").startswith(("\\\\?\\", "\\\\.\\")):
                # ``\\?\C:\…`` / ``\\?\UNC\…`` -> plain; device namespaces -> refuse.
                expanded = _share_win_plain_path(expanded) or ""
            drive, rest = ntpath.splitdrive(expanded)
            anchored = bool(drive) and rest[:1] in ("/", "\\")
        else:
            anchored = os.path.isabs(expanded)
        parts = _share_path_components(expanded, windows=windows) if anchored else None
        if not parts:
            return []
        key = [ntpath.normcase(part) for part in parts] if windows else parts
        candidates = []
        for root, root_parts in root_spellings:
            depth = len(root_parts)
            if len(parts) > depth and key[:depth] == root_parts:
                candidates.append((root, parts[depth:]))
        return candidates

    # --- Relative paths: try each allowed root as the anchor -----------------
    parts = _share_path_components(raw, windows=windows)
    if not parts:
        return []
    return [(root, parts) for root in allowed]


def _share_path_components(path: str, *, windows: bool = False) -> list[str] | None:
    """Split a path into plain names for a descriptor walk.

    Empty and ``.`` components are dropped.  Any ``..`` refuses the whole
    path (``None``): it is never resolved, lexically or by the kernel (#6126).
    On Windows both separators split and a drive (``C:``) or UNC share
    (``\\\\server\\share``) is kept as the first component.
    """
    if windows:
        import ntpath

        drive, rest = ntpath.splitdrive(path)
        names = re.split(r"[\\/]", rest)
    else:
        drive, names = "", path.split("/")
    parts = [part for part in names if part not in ("", ".")]
    if ".." in parts:
        return None
    return [drive, *parts] if drive else parts


def _share_nofollow_open_supported() -> bool:
    """True when a rooted, descriptor-relative, no-follow open is available.

    The public-share embedder refuses every local file when this is False
    instead of falling back to a racy pathname read (#6126).  Evaluated per
    call (it is cheap) so it always reflects the live ``os`` module.
    """
    return (
        hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY")
        and os.open in getattr(os, "supports_dir_fd", ())
    )


# Open errors that mean "nothing usable is there" and may fall through to the
# next allowed root: missing, not a directory, a symlink refused by O_NOFOLLOW
# (ELOOP; EMLINK on FreeBSD), or a name this filesystem cannot hold
# (ENAMETOOLONG, e.g. eCryptfs encrypted names; #6126 round 4).  Anything else (EMFILE, ENFILE, EIO,
# ESTALE, ...) means something may be there that we failed to read, so it is
# terminal: falling through would substitute another root's namesake
# (#6126 round 3).
_SHARE_MISS_ERRNOS = frozenset(
    e
    for e in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG, getattr(errno, "EMLINK", None))
    if e is not None
)


class _ShareMediaRefused(Exception):
    """Terminal refusal of a share media ref: emit the placeholder and do NOT
    try the ref under another allowed root (#6126 round 1)."""


def _share_dir_open_flags() -> int:
    """Open flags for the directory descriptors of the no-follow walk.

    On Linux these are ``O_PATH`` descriptors: they need only SEARCH
    permission on the parent, exactly like a pathname lookup, so an image
    beneath an execute-only (``0111``) directory or root still embeds.  They
    can only serve as ``dir_fd`` anchors; the final file is still opened with
    read flags.  Elsewhere (no ``O_PATH``) the directory must be readable
    (#6126 round 1).
    """
    import sys

    flags = os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    if sys.platform.startswith("linux") and hasattr(os, "O_PATH"):
        return flags | os.O_PATH
    # macOS defines O_SEARCH (search-only directory open); prefer it so an
    # execute-only directory keeps working without read permission (#6126 r2).
    o_search = getattr(os, "O_SEARCH", 0)
    if o_search:
        return flags | o_search
    return flags | os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)


def _share_openat_dir(dir_fd: int, name: str, dir_flags: int) -> int:
    """Open directory *name* relative to *dir_fd* and return the new descriptor.

    *dir_fd* is closed only once the new descriptor exists, so on an exception
    the caller still owns (and closes) exactly one descriptor.
    """
    next_fd = os.open(name, dir_flags, dir_fd=dir_fd)
    try:
        os.close(dir_fd)
    except OSError:
        pass
    return next_fd


def _open_share_file_nofollow(root: Path, names: list[str], dir_flags: int, file_flags: int) -> int | None:
    """Open ``root/names...`` without following any symlink at or below *root*.

    *root* is the already-resolved (realpath) allowed root.  It is NOT opened
    by pathname: the walk starts at ``/`` and opens every component of the
    resolved root relative to the previous directory descriptor with
    ``O_NOFOLLOW``, so an ancestor of a nested root (an attachments root inside
    a writable workspace) swapped for a symlink after resolution fails the
    walk instead of redirecting the root descriptor (#6126 round 1).  A root
    configured through a symlink still works because its realpath has none.
    The names below the root are then walked the same way.  Returns the final
    descriptor (caller closes it) or ``None``.
    """
    root_text = str(root)
    root_names = _share_path_components(root_text)
    if root_names is None or not root_text.startswith("/"):
        return None
    try:
        dir_fd = os.open("/", dir_flags)
    except PermissionError:
        return None
    except OSError as exc:
        if exc.errno in _SHARE_MISS_ERRNOS:
            return None
        raise _ShareMediaRefused from None  # EMFILE, EIO, ...: terminal (#6126 r4)
    except ValueError:
        return None
    try:
        try:
            for name in root_names:
                dir_fd = _share_openat_dir(dir_fd, name, dir_flags)
            # An O_PATH/O_SEARCH descriptor opens even a root we cannot SEARCH
            # (mode 000).  Probe "." through the pinned root so an unsearchable
            # root stays a miss that falls through to the next allowed root, as
            # pathname reads did; denials BELOW a searchable root remain
            # terminal (#6126 r2).
            probe_fd = os.open(".", dir_flags, dir_fd=dir_fd)
        except PermissionError:
            return None  # root unreachable or unsearchable: a miss
        except OSError as exc:
            if exc.errno in _SHARE_MISS_ERRNOS:
                return None  # root missing or redirected: a miss
            raise _ShareMediaRefused from None  # EMFILE, EIO, ...: terminal (#6126 r3)
        except ValueError:
            return None
        try:
            os.close(probe_fd)
        except OSError:
            pass  # a close failure is not a lookup result
        try:
            for name in names[:-1]:
                dir_fd = _share_openat_dir(dir_fd, name, dir_flags)
            if os.stat in os.supports_dir_fd and os.stat in os.supports_follow_symlinks:
                # Skip a socket, FIFO, device or symlink without opening it, as
                # master's is_file() probe did: opening a socket fails (ENXIO,
                # EOPNOTSUPP) and opening a device can have side effects.  The
                # no-follow open + fstat below stay authoritative (#6126 r4).
                import stat as _stat

                if not _stat.S_ISREG(os.stat(names[-1], dir_fd=dir_fd, follow_symlinks=False).st_mode):
                    return None
            return os.open(names[-1], file_flags, dir_fd=dir_fd)
        except PermissionError:
            # EACCES/EPERM below the root: something is there but cannot be
            # read.  Terminal, so a namesake in a later root is never
            # substituted for it (#6126 round 1).
            raise _ShareMediaRefused from None
        except OSError as exc:
            if exc.errno in _SHARE_MISS_ERRNOS:
                return None  # missing, or a symlinked component: a miss
            raise _ShareMediaRefused from None  # EMFILE, EIO, ...: terminal (#6126 r3)
        except ValueError:
            return None
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


def _read_share_media_nofollow(candidates, limit: int) -> bytes | None:
    """Return the bytes of the first regular file among *candidates*.

    Each candidate is ``(allowed root, component names)``.  The file is opened
    with :func:`_open_share_file_nofollow`; type and size come from ``fstat``
    on that descriptor and at most ``limit + 1`` bytes are read from it, so a
    file that grows after ``fstat`` is refused rather than embedded (#6126).
    Like the old ``is_file()`` probe, an entry that cannot be opened (missing,
    symlinked component) or is not a regular file falls through to the next
    root.  Permission denied below a root is terminal (never substitute a
    later root's namesake); an unsupported platform, an oversize file or a
    read error also return ``None`` and the caller emits the placeholder.
    """
    if not _share_nofollow_open_supported():
        return None
    import stat as _stat

    common = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    dir_flags = _share_dir_open_flags()
    file_flags = common | getattr(os, "O_NOCTTY", 0)  # O_NONBLOCK: never block on a FIFO
    for root, names in candidates:
        if not names:
            continue
        try:
            fd = _open_share_file_nofollow(root, names, dir_flags, file_flags)
        except _ShareMediaRefused:
            return None
        if fd is None:
            continue
        try:
            st = os.fstat(fd)
            if not _stat.S_ISREG(st.st_mode):
                continue
            return _share_read_fd_capped(fd, st.st_size, limit)
        except (OSError, MemoryError):
            return None
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    return None


def _share_read_fd_capped(fd: int, size: int, limit: int) -> bytes | None:
    """Read a regular file of ``fstat`` size *size* from *fd*, at most *limit* bytes.

    Refuses (``None``) when *size* is over the cap, and reads at most
    ``limit + 1`` bytes from the SAME descriptor so a file that grows after
    ``fstat`` is refused rather than embedded (#6126).
    """
    if size > limit:
        return None
    chunks = []
    remaining = limit + 1
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    return data if len(data) <= limit else None


def _read_share_media(candidates, limit: int, *, windows: bool = False) -> bytes | None:
    """Platform switch for the share media reader (#6126)."""
    if windows:
        return _read_share_media_windows(candidates, limit)
    return _read_share_media_nofollow(candidates, limit)


# --- Windows: verify-after-open (#6126 round 1) --------------------------------
#
# Windows has no ``dir_fd``/``O_NOFOLLOW`` walk.  Instead the file is opened ONCE
# (following whatever junctions/symlinks the path holds), and the path of the
# object that was ACTUALLY opened -- ``GetFinalPathNameByHandleW`` on the
# descriptor's handle -- must lie inside the trusted resolved root by whole
# components before ``fstat`` and the capped read happen on that same
# descriptor.  A swap before the open is caught by the final-path check; a swap
# after it cannot change the opened object.  Anything unverifiable (API
# failure, device or volume-GUID namespace, unexpected shape, any exception)
# fails closed to the placeholder.

_SHARE_WIN_DRIVE_RE = re.compile(r"[A-Za-z]:\\")
# DOS device names are devices in every directory (``C:\\ws\\nul.png`` is NUL
# on older Windows); never open them.
_SHARE_WIN_DEVICE_STEM_RE = re.compile(
    r"(?i)(con|prn|aux|nul|clock\$|conin\$|conout\$|(com|lpt)[0-9\u00b9\u00b2\u00b3])"
)


def _share_win_plain_path(path: str) -> str | None:
    """Return a Win32 path as a plain ``C:\\…`` or ``\\\\server\\share\\…`` path.

    Strips the ``\\\\?\\`` prefix (``\\\\?\\UNC\\`` maps to ``\\\\``).  Returns
    ``None`` for device (``\\\\.\\``), volume-GUID, ``GLOBALROOT``, NT
    (``\\??\\``), relative, drive-relative or rooted-without-drive paths,
    and for any ``.``/``..`` component: those are unverifiable.
    """
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    path = path.replace("/", "\\")
    if path.startswith("\\\\?\\UNC\\"):
        path = "\\\\" + path[8:]
    elif path.startswith("\\\\?\\"):
        path = path[4:]
        if not _SHARE_WIN_DRIVE_RE.match(path):
            return None  # \\?\Volume{…}\, \\?\GLOBALROOT\…: not a DOS path
    if path.startswith("\\\\"):
        server, _, rest = path[2:].partition("\\")
        share = rest.partition("\\")[0]
        if server in ("", ".", "?") or not share:
            return None  # \\.\device, a leftover namespace, or a bare server
    elif not _SHARE_WIN_DRIVE_RE.match(path):
        return None
    if any(part in (".", "..") for part in path.split("\\")):
        return None
    return path


def _share_win_canonical(path: str) -> str | None:
    """``normcase``-d plain form of *path* without a trailing separator, or None."""
    import ntpath

    plain = _share_win_plain_path(path)
    if plain is None:
        return None
    # ntpath.normcase IS os.path.normcase on Windows; named explicitly so the
    # comparison is identical when the Windows branch is unit-tested elsewhere.
    return ntpath.normcase(plain).rstrip("\\")


def _share_win_is_within(final_path: str, trusted_root: str) -> bool:
    """True when *final_path* lies strictly inside canonical *trusted_root*.

    Component boundary: ``C:\\a\\bc\\x.png`` is NOT inside ``C:\\a\\b``.
    """
    final = _share_win_canonical(final_path)
    return bool(final) and final.startswith(trusted_root + "\\") and len(final) > len(trusted_root) + 1


def _share_win_name_ok(name: str) -> bool:
    """A single plain file/dir name: no separator, drive/stream colon or device."""
    if not name or any(ch in name for ch in ("\\", "/", ":")):
        return False
    return not _SHARE_WIN_DEVICE_STEM_RE.fullmatch(name.split(".", 1)[0].rstrip(" "))


def _share_win_final_path_api():
    """``kernel32.GetFinalPathNameByHandleW`` with explicit prototypes."""
    import ctypes
    from ctypes import wintypes

    fn = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    fn.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    fn.restype = wintypes.DWORD
    return fn


def _share_win_final_path(handle) -> str | None:
    """Final normalized DOS path of an open handle, or ``None`` on any failure.

    ``FILE_NAME_NORMALIZED | VOLUME_NAME_DOS`` (flags ``0``): junctions and
    symlinks are resolved and the result usually carries a ``\\\\?\\`` prefix.
    """
    import ctypes

    fn = _share_win_final_path_api()
    size = 512
    for _ in range(3):
        buf = ctypes.create_unicode_buffer(size)
        needed = int(fn(handle, buf, size, 0))
        if needed <= 0:
            return None  # API failure
        if needed < size:
            return buf[:needed]
        if needed > 65536:
            return None
        size = needed + 1  # too small: ``needed`` includes the terminator
    return None


def _read_share_media_windows(candidates, limit: int) -> bytes | None:
    """Windows reader: open once, verify the OPENED file, read the same fd.

    For each ``(resolved root, names)`` candidate the file is opened with
    ``O_RDONLY|O_BINARY``.  A missing file, or an entry an advisory ``stat``
    shows is not a regular file (a directory: ``_wopen`` reports EACCES for
    one), falls through to the next root without being opened; every other
    outcome is final: the handle's final path must be inside the
    root (component boundary, ``normcase`` on both sides), ``fstat`` must
    report a regular file, and then at most ``limit + 1`` bytes are read from
    that descriptor.  Any exception or unverifiable result returns ``None``
    (placeholder); the descriptor is always closed.
    """
    import stat as _stat

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    for root, names in candidates:
        if not names:
            continue
        root_text = str(root)
        trusted = _share_win_canonical(root_text)
        if trusted is None or not all(_share_win_name_ok(name) for name in names):
            return None
        path = root_text.rstrip("\\/") + "\\" + "\\".join(names)
        try:
            # Advisory only: containment, type and size are verified on the
            # OPENED handle below (#6126 r5).
            if not _stat.S_ISREG(os.stat(path).st_mode):
                continue  # a directory or device where the image should be: a miss
            fd = os.open(path, flags)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except Exception:
            return None  # permission denied, invalid name, ...: terminal
        try:
            import msvcrt

            final_path = _share_win_final_path(msvcrt.get_osfhandle(fd))
            if final_path is None or not _share_win_is_within(final_path, trusted):
                return None
            st = os.fstat(fd)
            if not _stat.S_ISREG(st.st_mode):
                continue
            return _share_read_fd_capped(fd, st.st_size, limit)
        except Exception:
            return None
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    return None


def _sanitize_message(
    message: dict, *, redact_paths=(), allowed_roots: tuple[Path, ...] = (), trusted_roots: tuple[Path, ...] = ()
) -> dict | None:
    if not isinstance(message, dict):
        return None
    role = str(message.get("role") or "").strip().lower()
    if role not in {"user", "assistant"}:
        return None
    # Public boundary: hidden internal rows (delegation_wakeup handoffs) are
    # private model plumbing and must never appear in a share
    # (#quiet-delegation gate review).
    from api.process_event_utils import is_hidden_transcript_row

    if is_hidden_transcript_row(message):
        return None
    text = _share_message_text(message)
    if not text:
        return None
    # ALWAYS-ON hardening for the public boundary, independent of any setting:
    # (1) force credential redaction, (2) placeholder content-supplied inline
    # data: URIs, (3) embed allowed local media, (4) strip known local paths.
    text = _force_redact_credentials(text)
    # The placeholder pass runs on exactly the text the embed receives, so no
    # content-supplied data: URI reaches the snapshot or can pose as embed
    # output, and the embed's own <img src="data:..."> is never rewritten.
    text = _placeholder_inline_data_uris(text)
    # Embed local media BEFORE path redaction so the concrete path is still
    # available for file reads.  MEDIA: references become self-contained data
    # URIs — or a static placeholder if the path is outside the allowed roots.
    text = _embed_share_media(text, allowed_roots=allowed_roots, trusted_roots=trusted_roots)
    text = _redact_share_paths(text, redact_paths)
    if not text.strip():
        return None
    sanitized = {
        "role": role,
        "content": text,
    }
    ts = message.get("timestamp")
    if isinstance(ts, (int, float)):
        sanitized["timestamp"] = ts
    return sanitized


def _public_share_payload(payload: dict) -> dict:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        messages = []
    public = {
        "title": str(payload.get("title") or "Untitled"),
        "messages": messages,
        "message_count": int(payload.get("message_count") or len(messages)),
    }
    created_at = payload.get("created_at")
    updated_at = payload.get("updated_at")
    if isinstance(created_at, (int, float)):
        public["created_at"] = created_at
    if isinstance(updated_at, (int, float)):
        public["updated_at"] = updated_at
    return public


def build_share_snapshot(session) -> dict:
    raw_dict = getattr(session, "__dict__", {}) or {}
    # redact_session_data respects the api_redact_enabled setting; keep it as a
    # first pass, but the per-message sanitizer below applies ALWAYS-ON credential
    # + path redaction that does NOT depend on that setting (the public boundary
    # must hold even if the operator disabled api_redact_enabled).
    safe_session = redact_session_data(raw_dict)
    # Concrete local paths to scrub from any message prose / title.
    redact_paths = []
    for key in ("workspace", "worktree_path", "worktree_repo_root"):
        val = raw_dict.get(key)
        if val:
            redact_paths.append(str(val))
    try:
        from api.profiles import get_active_hermes_home
        redact_paths.append(str(get_active_hermes_home()))
    except Exception:
        pass
    try:
        redact_paths.append(str(Path.home()))
    except Exception:
        pass
    # Collect allowed roots for _embed_share_media: only files inside the
    # session workspace or the attachments root may be embedded.  This is
    # the hard security boundary that prevents arbitrary file reads through
    # crafted MEDIA: references in message text.
    _allowed_roots: list[Path] = []
    _ws = raw_dict.get("workspace")
    if _ws and isinstance(_ws, str) and _ws.strip():
        _allowed_roots.append(Path(_ws.strip()))
    # The attachment root is trusted as resolved at startup, never re-resolved
    # by name here: it may sit inside the workspace, where anyone who can
    # write could plant a symlink redirecting it (#8590).
    _trusted_roots: tuple[Path, ...] = ()
    try:
        from api.upload import _share_attachment_root
        _trusted_roots = tuple(r for r in (_share_attachment_root(),) if r is not None)
    except Exception:
        pass
    _allowed_roots_tuple: tuple[Path, ...] = tuple(_allowed_roots)
    safe_messages = []
    for raw in safe_session.get("messages") or []:
        sanitized = _sanitize_message(
            raw, redact_paths=redact_paths, allowed_roots=_allowed_roots_tuple,
            trusted_roots=_trusted_roots,
        )
        if sanitized:
            safe_messages.append(sanitized)
    if not safe_messages:
        raise ValueError("This conversation has no shareable messages yet.")
    # Only accept a genuine string title — a dict-valued title (possible via
    # /api/session/import) must not be str()'d into the public snapshot.
    _raw_title = safe_session.get("title")
    _raw_title = _raw_title if isinstance(_raw_title, str) else "Untitled"
    title = _force_redact_credentials(_raw_title or "Untitled")
    title = _placeholder_inline_data_uris(title)
    title = _redact_share_paths(title, redact_paths) or "Untitled"
    return {
        "title": title,
        "messages": safe_messages,
        "message_count": len(safe_messages),
    }


class ShareLinkOwnedElsewhere(Exception):
    """The share link a session names was published by another conversation (#8734)."""


class ShareSnapshotSuperseded(Exception):
    """A newer snapshot is already published for this conversation (#8797 follow-up).

    The publish is monotonic per conversation: a build that reserved an older
    share generation must not replace a snapshot published under a newer one,
    so the write is refused and the newer snapshot stays live.
    """


class ShareBuildCancelled(Exception):
    """A revoke of this conversation cancelled the build while it was running.

    The ticket is rechecked inside the snapshot write's own lock (#9411), so the
    refusal is ordered against every successful revoke: a build a revoke caught
    never publishes, whichever of the two reached the writer first.
    """


class ShareLineageTooLong(ValueError):
    """The compression chain is too long to prove one logical conversation.

    Root-only cancellation silently truncates at the walk bound, which lets the
    original and newest sections name different roots. New builds must refuse
    this incomplete ancestry. Revocation of an existing snapshot may still use
    the bounded prefix: ownership is checked against the snapshot, and the
    prefix plus the snapshot's recorded source lineage reaches builds on both
    newer and older sections.
    """

    def __init__(self, message: str, *, root: str, members):
        super().__init__(message)
        self.root = root
        self.members = frozenset(members)


SHARE_OWNED_ELSEWHERE_MESSAGE = "This share link belongs to another conversation, so nothing was changed."
_COMPRESSION_MARKERS = ("pre_compression_snapshot", "pre_compression_continuation_session_id")

#: The process-local share fence (#8797 follow-up).
#:
#: One monotonic integer orders every publish and revoke in the process. A
#: build reserves its generation before the slow snapshot work starts, so a
#: build that started later always carries a larger value and wins the writer's
#: comparison, whichever order the two reach the publish step in.
#:
#: The integer alone cannot invalidate a build that began without a live
#: token: there is no snapshot under that empty token to re-read at publish
#: time. Each in-flight build therefore also owns a short-lived ticket, keyed
#: by its conversation. A successful revoke marks that conversation's active
#: tickets cancelled. Tickets are unregistered when their request finishes, so
#: this state is bounded by the builds currently in flight, not by history.
#:
#: Both structures live only in this process. After a restart every in-flight
#: build died with the old process, and the first reservation seeds itself from
#: the stored snapshot. After a teardown, an old build still carries a value
#: this process handed out earlier, strictly below any later reservation.
_SHARE_FENCE_LOCK = threading.Lock()
_SHARE_FENCE_VALUE = 0
_SHARE_BUILDS: dict[str, set["_ShareBuild"]] = {}


class _ShareBuild:
    """One in-flight snapshot build and its revocation state.

    ``root`` is kept as the convenient single-key form, but revocation uses the
    complete ``lineage`` set. A root alone is not stable while a compression
    chain is being edited: deleting an intermediate section changes the root a
    later walk reaches, and a chain past the safety bound used to truncate to a
    different root at each end. The recorded set still intersects after either
    change, so a revoke cannot lose an already-running build (#9430 follow-up).
    """

    __slots__ = ("session_id", "generation", "cancelled", "root", "lineage")

    def __init__(self, session_id: str, generation: int, root: str = "", lineage=None):
        self.session_id = session_id
        self.generation = generation
        self.cancelled = False
        self.root = root or session_id
        self.lineage = frozenset(lineage or ((session_id,) if session_id else ()))


#: The bound on how far a lineage walk follows a compression chain.
#:
#: A chain is as long as its conversation, and every continuation adds one link.
#: The cap keeps a pathological or corrupt session store from turning a share
#: request into an unbounded read. New builds fail closed past it: silently
#: truncating makes different sections resolve to different roots and lets a
#: build publish after a successful revoke (#9430 follow-up). Revocation keeps
#: the bounded prefix so an existing link can still be taken down.
_LOGICAL_CONVERSATION_MAX_MEMBERS = 64


def _logical_conversation_lineage(session_id: str) -> tuple[str, frozenset[str]]:
    """Return ``(root, member_ids)`` for one compression conversation.

    Forks are excluded: a fork names a source session but is a separate
    conversation with its own link (:func:`_chain_parent`), so it is its own
    root. Unreadable records stop the walk; cycles stop when a parent repeats.
    A chain that still has another parent after the safety bound raises
    :class:`ShareLineageTooLong` rather than returning incomplete ancestry.
    """
    sid = str(session_id or "").strip()
    if not sid:
        return "", frozenset()
    current = sid
    seen = {sid}
    for _ in range(_LOGICAL_CONVERSATION_MAX_MEMBERS):
        record = _session_record(current)
        if not isinstance(record, dict):
            return current, frozenset(seen)
        parent = str(_chain_parent(record) or "").strip()
        if not parent or parent in seen:
            return current, frozenset(seen)
        seen.add(parent)
        current = parent
    record = _session_record(current)
    if isinstance(record, dict):
        parent = str(_chain_parent(record) or "").strip()
        if parent and parent not in seen:
            raise ShareLineageTooLong(
                "conversation lineage exceeds the safe limit; refusing to build a share",
                root=current,
                members=seen,
            )
    return current, frozenset(seen)


def _revocation_lineage(session_id: str) -> tuple[str, frozenset[str]]:
    """Return the proven prefix used to cancel builds while revoking a link.

    A new snapshot needs complete ancestry, but an existing snapshot already
    carries its own owner and source lineage. Refusing to write its revoked
    marker just because the chain grew would leave a public link live. The
    bounded prefix reaches builds on newer sections; the snapshot's stored
    lineage (or the owner's bounded ancestry for a legacy snapshot) reaches
    builds on older sections.
    """
    try:
        return _logical_conversation_lineage(session_id)
    except ShareLineageTooLong as exc:
        logger.warning(
            "Conversation lineage for %s exceeds the safe limit; "
            "using bounded ancestry to revoke the existing share",
            session_id,
        )
        return exc.root, exc.members


def logical_conversation_root(session_id: str) -> str:
    """The topmost session id of the compression chain ``session_id`` belongs to.

    A share link is published for a conversation, and compression continues that
    same conversation under a NEW session id: the continuation inherits its
    parent's link (see :func:`_link_owned_by_other_conversation`), so every
    section of one chain is one logical conversation. The root remains the
    convenient compatibility form; revocation itself compares the full lineage
    set so ancestor deletion and the safety bound cannot make two sections of
    the same conversation compare unequal.
    """
    root, _ = _logical_conversation_lineage(session_id)
    return root


def logical_conversation_members(session_id: str) -> frozenset[str]:
    """Every section id proven to belong to ``session_id``'s conversation."""
    _, members = _logical_conversation_lineage(session_id)
    return members


def _reserve_share_generation_locked(stored_generation: int = 0) -> int:
    """Reserve while the caller holds ``_SHARE_FENCE_LOCK``."""
    global _SHARE_FENCE_VALUE
    _SHARE_FENCE_VALUE = max(_SHARE_FENCE_VALUE, int(stored_generation or 0)) + 1
    return _SHARE_FENCE_VALUE


def reserve_share_generation(stored_generation: int = 0) -> int:
    """Reserve the next share generation, seeded above ``stored_generation``.

    Called by every publish and every revoke. The returned value is strictly
    greater than ``stored_generation`` and strictly greater than every value
    this process has handed out before, so two operations never share a value
    and a later reservation always supersedes an earlier one.

    Seeding from the stored snapshot is what makes a restart safe: the counter
    starts at zero in a fresh process, but the first reservation reads the
    snapshot's own generation and starts above it, so a published snapshot is
    never "ahead" of the process that is about to replace it.
    """
    with _SHARE_FENCE_LOCK:
        return _reserve_share_generation_locked(stored_generation)


def begin_share_build(
    session_id: str, stored_generation: int = 0, *, root: str = ""
) -> _ShareBuild:
    """Reserve a generation and register an in-flight build atomically.

    Registration shares the counter's lock so a revoke cannot slip between
    reservation and registration and miss a build that was already starting.

    ``root`` defaults to the top of this session's compression chain, resolved
    here BEFORE the fence lock: that walk reads sidecars, and a revoke must never
    wait on it. Callers that already resolved it pass it in.
    """
    sid = str(session_id or "").strip()
    chain_root, lineage = _logical_conversation_lineage(sid)
    anchor = str(root or "").strip() or chain_root or sid
    with _SHARE_FENCE_LOCK:
        build = _ShareBuild(
            sid,
            _reserve_share_generation_locked(stored_generation),
            anchor or sid,
            lineage,
        )
        if sid:
            _SHARE_BUILDS.setdefault(sid, set()).add(build)
        return build


def end_share_build(build: _ShareBuild) -> None:
    """Unregister a build on every exit path, including refusal and failure."""
    with _SHARE_FENCE_LOCK:
        active = _SHARE_BUILDS.get(build.session_id)
        if active is not None:
            active.discard(build)
            if not active:
                _SHARE_BUILDS.pop(build.session_id, None)


def share_build_is_current(build: _ShareBuild) -> bool:
    """Whether no successful revoke has cancelled this in-flight build."""
    with _SHARE_FENCE_LOCK:
        if build.cancelled:
            return False
        active = _SHARE_BUILDS.get(build.session_id)
        return active is not None and build in active


def _has_active_share_builds() -> bool:
    with _SHARE_FENCE_LOCK:
        return bool(_SHARE_BUILDS)


def invalidate_share_builds(
    session_id: str, *, root: str = "", lineage=None
) -> None:
    """Cancel builds already in flight for one conversation, not future ones.

    The conversation here is the logical one a share link represents, not the
    single session id the request named: a compression continuation inherits its
    parent's link, so a revoke issued on either section must also invalidate the
    builds already running under the other one (#8797 follow-up, per-conversation
    contract).

    Only ACTIVE builds are inspected. That map holds the requests currently in
    flight, so the cancellation pass is memory-only and never walks the session
    store while holding ``_SHARE_FENCE_LOCK``. The caller resolves the bounded
    lineage before taking ``_SHARE_LOCK``; that reads only this conversation's
    chain, not thousands of unrelated transcripts (#9411 review). Each build
    records the complete chain lineage when it starts; intersection survives
    deletion of an intermediate ancestor and does not depend on both ends
    resolving to the same root.

    ``root`` and ``lineage`` are the caller's already-resolved conversation.
    This function never reads a sidecar. Callers that omit the lineage get the
    same bounded, fail-closed resolution as a build start.
    """
    sid = str(session_id or "").strip()
    if not sid:
        return
    anchor = str(root or "").strip() or sid
    members = (
        frozenset(lineage)
        if lineage is not None
        else logical_conversation_members(sid)
    )
    with _SHARE_FENCE_LOCK:
        for builds in _SHARE_BUILDS.values():
            for build in tuple(builds):
                if (
                    build.session_id == sid
                    or build.root == anchor
                    or bool(members & build.lineage)
                ):
                    build.cancelled = True


def stored_share_generation(token: str) -> int:
    """The generation recorded in the snapshot under ``token``, or 0.

    Read without the share lock: the caller pins this before a slow build and
    re-reads it at the publish step, so a revoke or a newer publish that lands
    in between is visible as a higher stored value. A missing, unreadable or
    malformed snapshot reads as 0 -- it carries no generation, so it cannot
    make a build stale.
    """
    token = str(token or "").strip()
    if not token:
        return 0
    try:
        path = _share_path(token)
    except ValueError:
        return 0
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return 0
    return _share_generation_of(payload)


def _session_record(sid) -> dict | None:
    """``sid``'s sidecar, or None when it is absent, unreadable or names another session."""
    try:
        from api import models

        if not models.is_safe_session_id(sid):
            return None
        data = json.loads((models.SESSION_DIR / f"{sid}.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) and data.get("session_id") == sid else None


def _chain_parent(record):
    """The parent a record names as a lineage link, or "" for none or a fork.

    A fork (``/api/session/branch``) also names its source as parent, but it is
    a separate conversation with its own link, so it is not a chain link. The
    value is returned as stored: only a parent equal to the owner's id, type
    included, links the two records.
    """
    if record.get("session_source") == "fork":
        return ""
    return record.get("parent_session_id") or ""


def _link_owned_by_other_conversation(payload, session_id: str) -> bool:
    """True only for a live snapshot published by a different conversation that
    still exists, when neither side is part of a compression chain (#8734).

    A compression continuation inherits its parent's link, so either side of a
    chain can hold a link the other published. A record counts as part of a
    chain when it carries a compression marker or names a parent other than as
    a fork. A snapshot with no owner, an owner that is gone, and a record that
    cannot be read keep the behaviour from before this check.
    """
    if not isinstance(payload, dict) or payload.get("revoked_at"):
        return False
    owner = payload.get("source_session_id")
    if not session_id or owner == session_id:
        return False
    owner_record = _session_record(owner)
    if owner_record is None or any(owner_record.get(k) for k in _COMPRESSION_MARKERS) or _chain_parent(owner_record):
        return False
    acting = _session_record(session_id) or {}
    return not (any(acting.get(k) for k in _COMPRESSION_MARKERS) or _chain_parent(acting) == owner)


def _share_generation_of(payload) -> int:
    """The generation recorded in a stored snapshot, or 0 when it carries none.

    A snapshot written before the generation existed reads as 0, so it never
    blocks a first generationized publish and never lets an old build win a
    comparison against a newer one.
    """
    if not isinstance(payload, dict):
        return 0
    raw = payload.get("share_generation")
    if raw is None:
        return 0
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _snapshot_source_lineage(payload) -> frozenset[str]:
    """The publisher's proven lineage stored on a snapshot, if present."""
    if not isinstance(payload, dict):
        return frozenset()
    raw = payload.get("source_lineage")
    if not isinstance(raw, (list, tuple)):
        return frozenset()
    return frozenset(
        item.strip() for item in raw if isinstance(item, str) and item.strip()
    )


def _share_owner_hint(path: Path) -> str:
    """Read the snapshot owner before taking the share lock.

    Revocation may need the owner's ancestry to cancel builds on older
    sections. That sidecar walk must stay outside ``_SHARE_LOCK``; the snapshot
    is re-read under the lock before any tombstone is written.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("source_session_id") or "").strip()


def _normalized_share_generation(value) -> int:
    """``value`` as a non-negative generation, or 0 when it is not one."""
    if value is None:
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def write_share_snapshot(
    snapshot: dict,
    *,
    token: str = "",
    source_session_id: str = "",
    build: "_ShareBuild | None" = None,
) -> dict:
    """Persist a prebuilt share snapshot under ``token`` (or a fresh one).

    Split out of :func:`create_or_refresh_share` so the caller can build the
    snapshot outside a lock (redaction and media embedding can take seconds on a
    large session) and take the lock only around token resolution, this write and
    the token persist (#8255 review).

    The snapshot carries its own share generation under
    ``snapshot["share_generation"]`` (#8797 follow-up): the per-conversation
    ordering key of the publish. The caller reserves that generation before
    the slow work starts, so the write compares it against the generation the
    stored snapshot already carries. A snapshot published under a NEWER
    generation is never replaced by one built under an older one, so the
    publish is monotonic per conversation and an older, slower build cannot
    overwrite a newer published snapshot.

    The stored payload also records the publisher's proven ``source_lineage``.
    It is internal metadata, never part of :func:`_public_share_payload`, and
    lets a later revoke cancel builds on older sections even after the active
    tip's bounded ancestry walk can no longer reach them. Refreshing the same
    live token unions the existing snapshot's lineage, so deleting an
    intermediate section cannot shrink the cancellation reach.

    The comparison also covers the case the route's fence cannot see: a build
    that reaches this writer without going through the route (or with a token
    the route resolved differently) still cannot replace a snapshot published
    under a newer generation. A revoked snapshot is a separate rule (#8399):
    the tombstone is kept and a fresh token is minted -- but only for a build
    that is still current. A build whose ticket was cancelled by a successful
    revoke is refused inside this same lock, so it can neither mint a
    replacement link nor revive a revoked one.
    """
    share_generation = _normalized_share_generation(snapshot.get("share_generation"))
    source_lineage = (
        build.lineage
        if build is not None
        else logical_conversation_members(str(source_session_id or ""))
    )
    with _SHARE_LOCK:
        # The final ticket check belongs to this locked step, not only to the
        # caller's pre-check (#9411). The route checks the ticket under a
        # PER-SESSION lock; a revoke of another section of the same conversation
        # takes ``_SHARE_LOCK`` instead, so it can cancel this build in between.
        # Without this recheck the cancelled build publishes anyway: with no
        # token it mints a fresh link, and with a now-revoked token the tombstone
        # branch below mints one too -- both readable after a successful revoke.
        if build is not None and not share_build_is_current(build):
            raise ShareBuildCancelled(
                "the share was revoked while the snapshot was being prepared"
            )
        _ensure_share_dir()
        token = str(token or "").strip()
        existing = None
        path = _share_path(token) if token else None
        if path is not None and path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                logger.debug("Ignoring malformed share snapshot at %s", path, exc_info=True)
                existing = None
            if isinstance(existing, dict):
                # The ownership check comes first (#8734): a link that belongs
                # to another conversation is refused as such, whatever the
                # generations are.
                if _link_owned_by_other_conversation(existing, str(source_session_id or "")):
                    raise ShareLinkOwnedElsewhere(SHARE_OWNED_ELSEWHERE_MESSAGE)
                if existing.get("revoked_at"):
                    # The link was revoked: republishing this token would bring
                    # the old URL back to life for anyone who kept it, without
                    # issuing a new one. Keep the tombstone and mint a fresh
                    # token instead (#8399 review).
                    #
                    # An in-flight build whose token was revoked while it ran
                    # never reaches this branch: the route re-reads the stored
                    # generation before it publishes and refuses the build
                    # there. Reaching here means a genuinely new share, which
                    # is allowed to replace the tombstone with a new token.
                    token = ""
                    path = None
                    existing = None
                elif _share_generation_of(existing) > share_generation:
                    # A newer snapshot is already published under this token.
                    # This build is older, so it must not replace the newer
                    # one.
                    raise ShareSnapshotSuperseded(
                        "a newer share snapshot is already published for this conversation"
                    )
        if isinstance(existing, dict):
            # A refresh must not forget ancestry that was proven when the live
            # snapshot was first published. An intermediate section may have
            # been deleted since then, so the current walk can be shorter.
            source_lineage = set(source_lineage)
            source_lineage.update(_snapshot_source_lineage(existing))
        if path is None:
            token = secrets.token_urlsafe(18)
            path = _share_path(token)
        now = time.time()
        payload = {
            "token": token,
            "source_session_id": str(source_session_id or ""),
            "title": snapshot["title"],
            "messages": snapshot["messages"],
            "message_count": snapshot["message_count"],
            "created_at": now,
            "updated_at": now,
            "revoked_at": None,
            "share_generation": share_generation,
            "source_lineage": sorted(source_lineage),
        }
        if isinstance(existing, dict):
            payload["created_at"] = existing.get("created_at") or now
        _write_json_atomic(path, payload)
    return {
        "share_token": token,
        "share_title": payload["title"],
        "share_message_count": payload["message_count"],
        "share_created_at": payload["created_at"],
        "share_updated_at": payload["updated_at"],
        "share_generation": payload["share_generation"],
    }


def create_or_refresh_share(session) -> dict:
    snapshot = build_share_snapshot(session)
    return write_share_snapshot(
        snapshot,
        token=str(getattr(session, "share_token", "") or ""),
        source_session_id=str(getattr(session, "session_id", "") or ""),
    )


def _share_owner_exists(payload: dict) -> bool:
    """True while the conversation that published ``payload`` still exists (#8837).

    Every share create since sharing shipped has written the owner's sidecar
    (``SESSION_DIR/<sid>.json``) before returning the link, external sessions
    included (they get a metadata-only sidecar), and every snapshot records that
    ``source_session_id``. So a stat of that one path answers the question. The
    sidecar is never opened: this runs for anonymous requests, and a sidecar can
    be tens of MiB. A snapshot without a valid owner id, or whose owner's sidecar
    is gone (the conversation was deleted, including by a delete from before
    this check existed), is not served.
    """
    sid = payload.get("source_session_id")
    if not isinstance(sid, str) or not sid:
        return False
    try:
        from api import models

        if not models.is_safe_session_id(sid):
            return False
        return (models.SESSION_DIR / f"{sid}.json").is_file()
    except Exception:
        logger.debug("Failed to check the owner of a share snapshot", exc_info=True)
        return False


def load_share(token: str) -> dict | None:
    """The public view of a share, or ``None`` (the caller answers 404).

    A refused snapshot (revoked, or its conversation no longer exists) gives the
    same ``None`` as an unknown token (#8837).
    """
    try:
        path = _share_path(token)
    except ValueError:
        return None
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logger.warning("Failed to read share snapshot %s", path, exc_info=True)
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("revoked_at"):
        return None
    if not _share_owner_exists(payload):
        return None
    return _public_share_payload(payload)


def revoke_share_owned_by(token: str, session_id: str) -> bool:
    """Revoke the snapshot under ``token`` if ``session_id`` published it (#8837).

    For deleting a conversation. A compression continuation inherits its
    parent's token, and refreshing its share rewrites the snapshot under that
    token with the continuation as owner; deleting the parent must not revoke
    that link, so only a snapshot this session owns is touched.

    Returns True when no unrevoked snapshot of ``session_id`` remains under
    ``token`` (revoked now or before, absent, unparseable, or owned by another
    session), False when the snapshot could not be read or the revoke could not
    be written; the caller then refuses the delete.
    """
    token = str(token or "").strip()
    session_id = str(session_id or "").strip()
    if not token or not session_id:
        return True
    try:
        path = _share_path(token)
    except ValueError:
        return True  # nothing can be stored under an invalid token
    # Resolve the complete lineage BEFORE taking the share lock (#9430). A new
    # build needs complete ancestry, but revoking an existing snapshot must not
    # leave the link public just because compression later grew the chain past
    # the bound. The fallback keeps the proven prefix for build cancellation;
    # the exact-owner check below remains the authority for this delete path.
    chain_root, chain_lineage = _revocation_lineage(session_id)
    with _SHARE_LOCK:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return True
        except UnicodeDecodeError:
            return True  # load_share() cannot decode it either, so it serves nothing
        except Exception:
            logger.warning("Failed to read share snapshot %s to revoke it", path, exc_info=True)
            return False
        try:
            payload = json.loads(raw)
        except ValueError:
            return True  # load_share() cannot parse it either, so it serves nothing
        if not isinstance(payload, dict) or payload.get("revoked_at"):
            return True
        if str(payload.get("source_session_id") or "") != session_id:
            return True
        payload["revoked_at"] = time.time()
        # #8797 follow-up: a revoke bumps the snapshot's own generation, under
        # the share lock that serializes every publish and revoke of this
        # snapshot. An in-flight build that reserved an older generation is
        # then refused at its publish step instead of minting a replacement
        # over the revocation.
        payload["share_generation"] = reserve_share_generation(
            _share_generation_of(payload)
        )
        try:
            _write_json_atomic(path, payload)
        except Exception:
            logger.warning("Failed to revoke share snapshot %s", path, exc_info=True)
            return False
        cancel_lineage = set(chain_lineage)
        cancel_lineage.update(_snapshot_source_lineage(payload))
        invalidate_share_builds(
            session_id, root=chain_root, lineage=cancel_lineage
        )
    return True


def revoke_share(session) -> bool:
    token = str(getattr(session, "share_token", "") or "").strip()
    if not token:
        return False
    session_id = str(getattr(session, "session_id", "") or "").strip()
    try:
        path = _share_path(token)
    except ValueError:
        return False
    # Resolve both the acting section and the snapshot owner's ancestry before
    # taking the share lock. The owner may be an older section whose parent has
    # a tokenless build in flight; the acting tip's bounded prefix cannot reach
    # that parent once enough continuations accumulate below the owner.
    owner_hint = _share_owner_hint(path)
    owner_lineage = frozenset()
    if owner_hint and owner_hint != session_id:
        _, owner_lineage = _revocation_lineage(owner_hint)
    # Use the same bounded-prefix fallback as the delete path. The snapshot's
    # owner check below remains the authority for a user-facing revoke, so a
    # copied token from another conversation is still refused.
    chain_root, chain_lineage = _revocation_lineage(session_id)
    with _SHARE_LOCK:
        if path.exists():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            if _link_owned_by_other_conversation(payload, str(getattr(session, "session_id", "") or "")):
                raise ShareLinkOwnedElsewhere(SHARE_OWNED_ELSEWHERE_MESSAGE)
            cancel_lineage = set(chain_lineage)
            cancel_lineage.update(owner_lineage)
            cancel_lineage.update(_snapshot_source_lineage(payload))
            owner = str(payload.get("source_session_id") or "").strip()
            if owner:
                cancel_lineage.add(owner)
            payload["revoked_at"] = time.time()
            # #8797 follow-up: bump the snapshot's own generation under the
            # share lock, so an in-flight build that reserved an older value
            # cannot publish over this revocation.
            payload["share_generation"] = reserve_share_generation(
                _share_generation_of(payload)
            )
            _write_json_atomic(path, payload)
            invalidate_share_builds(
                session_id,
                root=chain_root,
                lineage=cancel_lineage,
            )
    return True
