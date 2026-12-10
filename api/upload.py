"""
Hermes Web UI -- File upload: multipart parser and upload handler.
"""
import errno
import mimetypes
import os
import re as _re
import stat
import tempfile
from pathlib import Path
from typing import NamedTuple

from api.config import MAX_UPLOAD_BYTES, STATE_DIR
from api.helpers import (
    arm_connection_close_if_body_pending,
    j,
    unreadable_content_length,
    unsupported_transfer_encoding,
)
from api.models import UNVERIFIABLE_SESSION_OWNER, get_session, session_owner_readings_readonly
from api.profiles import _profiles_match, get_active_profile_name as _get_active_profile_name
from api.workspace import (
    safe_resolve_ws,
    resolve_trusted_workspace,
    open_anchored_create_fd,
    make_anchored_dir,
    rmtree_anchored,
    unlink_anchored,
)


def _max_extracted_bytes() -> int:
    """Total-extracted-bytes cap for archive uploads (zip/tar-bomb guard).

    Independently tunable from the upload size cap via
    HERMES_WEBUI_MAX_EXTRACTED_MB; defaults to 10x the upload cap. Read at call
    time (not import) so the value reflects the running process's environment
    and is exercisable by tests against the out-of-process test server.
    """
    raw = os.getenv("HERMES_WEBUI_MAX_EXTRACTED_MB", "").strip()
    if raw:
        try:
            mb = float(raw)
            if mb > 0:
                return int(mb * 1024 * 1024)
        except ValueError:
            pass
    return 10 * MAX_UPLOAD_BYTES


# Back-compat module constant (some call sites / tests reference it). The
# authoritative value is _max_extracted_bytes(), read at extraction time.
_MAX_EXTRACTED_BYTES = 10 * MAX_UPLOAD_BYTES

# Member-count cap: a tiny archive with millions of (possibly empty) members
# slips under the byte cap but can exhaust inodes / file descriptors. Bound it.
# Module-level (read at call time) so tests can lower it.
_MAX_ARCHIVE_MEMBERS = 10000


def _reject_before_read(handler, message, status):
    """Reject without reading the body; close so unread bytes can't poison HTTP/1.1 reuse.

    Framing decides, exactly as at the other reject-before-read sites: every
    rejection raised by the preflight above (any ``Transfer-Encoding``, an
    unreadable or conflicting ``Content-Length``, an over-cap length) already
    declares a body and still closes. Only the boundary/`parse_multipart` rejection
    can fire on a request that declares none, and closing there dropped a healthy
    pooled connection -- on the wire, ``POST /api/upload`` with
    ``Content-Type: application/json`` and no ``Content-Length`` answered 400
    "No boundary in Content-Type" WITH ``Connection: close`` and the pipelined
    ``GET /api/health/agent`` was never served.
    """
    arm_connection_close_if_body_pending(handler)
    return j(handler, {'error': message}, status=status)


class _RejectBeforeRead(ValueError):
    """A rejection raised before any byte of the request body was consumed.

    Carries the status the caller must answer with. Subclasses ``ValueError`` so
    that if one ever escapes an unusual call path, each handler's existing
    ``except ValueError`` still answers 400 with the same message instead of
    turning it into a 500.
    """

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.message = message
        self.status = status


def _read_multipart_or_reject(handler):
    """Framing preflight + body read, shared by all four multipart handlers.

    Returns ``(fields, files)``. Raises ``_RejectBeforeRead`` when the request
    must be refused before its body is read -- the caller answers through
    ``_reject_before_read()``, which arms ``Connection: close`` first, because the
    declared body is still queued in ``rfile`` and a reused HTTP/1.1 connection
    would parse those bytes as the next request line.

    Framing is judged from the headers, not from a present ``Content-Length``:

    * ANY ``Transfer-Encoding`` is refused, ``identity`` included: ``http.server``
      decodes none of them (``rfile`` is the raw socket) and RFC 9112 section 6.3
      says a request whose final coding is not ``chunked`` has a length no
      recipient can determine. A coded request carries no usable Content-Length,
      so the old code read it as length 0, found no parts, and answered "No file
      field in request" with keep-alive intact -- leaving every payload byte on
      the socket to poison the next pooled request. A Content-Length sent BESIDE a
      coding does not rescue it: that pairing is the smuggling shape 6.3 rejects,
      and the coding still hides how the body is framed.
    * a non-numeric or oversized Content-Length cannot be read either, and
      ``parse_multipart()`` validates the boundary and the length before its
      first ``rfile.read()`` — so every raise below is still pre-read.
    * two DISAGREEING Content-Length headers read back as whichever came first,
      so ``Content-Length: 0`` ahead of the real length made the body invisible
      and left every byte of it on the socket. There is no honest length to
      drain, so the request is refused before ``rfile`` is touched.
    """
    content_type = handler.headers.get('Content-Type', '')
    coding = unsupported_transfer_encoding(handler)
    if coding is not None:
        raise _RejectBeforeRead(
            f'Unsupported Transfer-Encoding: {coding} '
            '(uploads must send an undecoded body with a Content-Length)',
            411,
        )
    if unreadable_content_length(handler):
        raise _RejectBeforeRead('Invalid Content-Length', 400)
    try:
        content_length = int(handler.headers.get('Content-Length', 0) or 0)
    except (TypeError, ValueError):
        raise _RejectBeforeRead('Invalid Content-Length', 400) from None
    if content_length > MAX_UPLOAD_BYTES:
        raise _RejectBeforeRead(
            f'File too large (max {MAX_UPLOAD_BYTES//1024//1024}MB)', 413)
    try:
        return parse_multipart(handler.rfile, content_type, content_length)
    except ValueError as exc:
        raise _RejectBeforeRead(str(exc), 400) from None


def parse_multipart(rfile, content_type, content_length) -> tuple:
    import re as _re, email.parser as _ep
    # Imported locally (not just module-level) so the function stays
    # self-contained — some tests exec() this function's source in an isolated
    # namespace, and a bare module global would NameError there.
    try:
        from api.config import MAX_UPLOAD_BYTES as _MAX_UPLOAD_BYTES
    except Exception:
        _MAX_UPLOAD_BYTES = 20 * 1024 * 1024
    m = _re.search(r'boundary=([^;\s]+)', content_type)
    if not m:
        raise ValueError('No boundary in Content-Type')
    boundary = m.group(1).strip('"').encode()
    # Centralized length guard for ALL upload callers: a missing/garbage or
    # NEGATIVE Content-Length must never reach rfile.read(<0), which reads the
    # stream unbounded (read(-1) == read-to-EOF) and bypasses the per-handler
    # size cap. Reject anything not in [0, MAX_UPLOAD_BYTES].
    try:
        length = int(content_length)
    except (TypeError, ValueError):
        raise ValueError('Invalid Content-Length') from None
    if length < 0:
        raise ValueError('Invalid Content-Length (negative)')
    if length > _MAX_UPLOAD_BYTES:
        raise ValueError(f'Upload too large (max {_MAX_UPLOAD_BYTES} bytes)')
    raw = rfile.read(length)
    fields = {}
    files = {}
    delimiter = b'--' + boundary
    parts = raw.split(delimiter)
    for part in parts[1:]:
        stripped = part.lstrip(b'\r\n')
        if stripped.startswith(b'--'):
            break
        sep = b'\r\n\r\n' if b'\r\n\r\n' in part else b'\n\n'
        if sep not in part:
            continue
        header_raw, body = part.split(sep, 1)
        if body.endswith(b'\r\n'):
            body = body[:-2]
        elif body.endswith(b'\n'):
            body = body[:-1]
        header_text = header_raw.lstrip(b'\r\n').decode('utf-8', errors='replace')
        msg = _ep.HeaderParser().parsestr(header_text)
        disp = msg.get('Content-Disposition', '')
        name_m = _re.search(r'name="([^"]*)"', disp)
        file_m = _re.search(r'filename="([^"]*)"', disp)
        if not name_m:
            continue
        name = name_m.group(1)
        if file_m:
            files[name] = (file_m.group(1), body)
        else:
            fields[name] = body.decode('utf-8', errors='replace')
    return fields, files


def _sanitize_upload_name(filename: str) -> str:
    safe_name = _re.sub(r'[^\w.\-]', '_', Path(filename).name)[:200]
    if not safe_name or safe_name.strip('.') == '':
        raise ValueError('Invalid filename')
    return safe_name


def _attachment_root() -> Path:
    """Return the configured upload inbox root, resolved by name.

    Plain chat attachments are transient context for the agent, not project
    source files.  Keep them out of the active workspace by default while still
    allowing operators to move the inbox with HERMES_WEBUI_ATTACHMENT_DIR.

    Security-sensitive readers must not use this: it re-resolves the
    configured spelling on every call, so a symlink planted later over the
    inbox or one of its ancestors moves it.  They use
    ``_trusted_attachment_root()``, which resolves once at server startup
    (#8590, #8786).
    """
    override = os.getenv('HERMES_WEBUI_ATTACHMENT_DIR', '').strip()
    if override:
        return Path(override).expanduser().resolve()
    return (STATE_DIR / 'attachments').resolve()


# mkdir() failures that mean the destination path can never become the inbox
# (and are therefore upload refusals): a symlink loop, or a path component
# that is not a directory. Every other errno out of mkdir() -- ENOSPC, EDQUOT,
# EROFS, EIO, EACCES -- is a server-side storage fault and propagates to
# handle_upload()'s HTTP500 branch. The same split classifies a root that
# fails during startup resolution/probe (see _classify_root_failure()).
_UPLOAD_REFUSAL_ERRNOS = frozenset({errno.ELOOP, errno.ENOTDIR})


class _AttachmentRootFailure(NamedTuple):
    """Why the startup-trusted attachment root is unavailable (#9231 gate).

    ``kind`` is ``'refusal'`` when the configured spelling can never name a
    usable inbox -- a symlink loop, a non-directory component, a path the OS
    rejects outright -- and ``'storage'`` when the server/storage side failed
    while resolving or probing the root (EIO, EACCES, ENOSPC, EDQUOT, EROFS,
    ...).  A refusal keeps the fail-closed 400 the upload handlers already
    answer; a storage fault is the operator's to see and becomes a logged
    500 with a restart diagnostic (see ``_session_attachment_dir``).
    ``detail`` is the operator-facing reason and ``errno`` the failing
    syscall's errno when the failure came from an ``OSError`` (None for
    RuntimeError/ValueError refusals).
    """

    kind: str
    detail: str
    errno: int | None


class AttachmentInboxStorageError(RuntimeError):
    """The startup-trusted inbox is unavailable after a server/storage fault.

    Raised instead of ``ValueError`` so the upload handlers'
    ``except Exception`` branch answers HTTP 500 and logs the traceback: a
    storage fault during startup root resolution is a server-side failure
    the operator must see, not a client mistake (a silent 400 would hide
    it).  The message carries the actionable diagnostic -- trust is
    established once at startup, so the inbox is only re-resolved after a
    restart.
    """


def _classify_root_failure(exc: BaseException) -> _AttachmentRootFailure:
    """Classify a startup root-resolution/probe failure (#9231 gate).

    Structural refusals stay refusals; every other failure is a storage
    fault.  The errno sets mirror ``_upload_destination()``'s mkdir()
    handling, so a root that fails at startup is classified exactly like a
    destination that fails at write time.
    """
    err = getattr(exc, 'errno', None)
    if isinstance(exc, OSError) and err in _UPLOAD_REFUSAL_ERRNOS:
        # ELOOP / ENOTDIR: the path can never become the inbox.
        return _AttachmentRootFailure('refusal', str(exc), err)
    if isinstance(exc, (RuntimeError, ValueError)):
        # macOS resolve() raises RuntimeError for a symlink loop, and a
        # spelling the OS rejects outright (embedded NUL) raises ValueError:
        # both are structural, never storage.
        return _AttachmentRootFailure('refusal', f'{type(exc).__name__}: {exc}', None)
    if isinstance(exc, OSError):
        return _AttachmentRootFailure('storage', str(exc), err)
    return _AttachmentRootFailure('storage', f'{type(exc).__name__}: {exc}', None)


# The startup trust decision per configured spelling: the resolved root, or
# the classified reason it is unavailable.  The reason is cached beside the
# root (not dropped) so an upload can tell a structural refusal from a
# server/storage fault instead of answering a silent 400 for both (#9231).
_TRUSTED_ATTACHMENT_ROOTS: dict[str, Path | _AttachmentRootFailure] = {}



def _attachment_root_cache_key() -> str:
    """The configured spelling the startup trust decision is cached under."""
    return os.getenv('HERMES_WEBUI_ATTACHMENT_DIR', '').strip() or str(STATE_DIR / 'attachments')


def _resolve_trusted_attachment_root(key: str) -> Path | _AttachmentRootFailure:
    """Resolve and probe *key* once, classifying any failure (#9231 gate).

    Returns the resolved root when it can be used as the inbox, otherwise a
    classified failure -- never a bare None, so the reason survives the cache.
    """
    try:
        resolved = Path(key).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        return _classify_root_failure(exc)
    # A resolved path is only trusted when it can actually be used as
    # the inbox. A symlink loop can resolve WITHOUT raising on some
    # platforms (macOS raises RuntimeError, Linux returns a path),
    # and the root is then unusable: mkdir() there fails with ELOOP
    # and the upload would surface as a 500 instead of a refusal.
    # stat() distinguishes the two cases by errno -- ENOENT means
    # "not created yet", which is fine (the upload creates it), while
    # ELOOP (and any other error) means the path can never be a
    # directory, so the root fails closed on every platform.
    try:
        usable = stat.S_ISDIR(os.stat(resolved).st_mode)
    except FileNotFoundError:
        usable = True
    except OSError as exc:
        return _classify_root_failure(exc)
    if not usable:
        # The path exists but is not a directory: structurally it can never
        # become the inbox.
        return _AttachmentRootFailure('refusal', f'{resolved} is not a directory', None)
    return resolved


def _trusted_attachment_root_entry() -> Path | _AttachmentRootFailure:
    """The startup trust decision for the active spelling, from one read of it.

    Reads the configured spelling once and returns its cache entry, resolving
    it on first use: the trusted root, or the classified reason it is
    unavailable.  A caller that needs both the root and the failure
    classification must take both from this one entry.  The spelling is
    process-wide and can change between two reads (profile work mirrors
    HERMES_WEBUI_ATTACHMENT_DIR into ``os.environ``), so a second read could
    classify another spelling's entry and turn a storage fault into a
    refusal (#9231).
    """
    key = _attachment_root_cache_key()
    entry = _TRUSTED_ATTACHMENT_ROOTS.get(key)
    if entry is None:
        # setdefault: if two requests resolve a new spelling at once, both
        # use the entry that was stored first.
        entry = _TRUSTED_ATTACHMENT_ROOTS.setdefault(key, _resolve_trusted_attachment_root(key))
    return entry


def _trusted_attachment_root() -> Path | None:
    """The attachment root as trusted at server startup, or None (#8590, #8786).

    Resolved once per configured spelling -- at import, i.e. server startup,
    since STATE_DIR and HERMES_WEBUI_ATTACHMENT_DIR are process-wide -- and
    never by name again: every reader contains paths under it by comparing
    against this resolved root (uploads, the vision allow-check) or by
    walking it no-follow (public shares), so a symlink planted later (e.g.
    inside a workspace that contains the inbox) cannot move it.  A root that
    cannot be resolved is None (fail closed): uploads refuse, shares drop it,
    and the vision allow-check stops allowing it.  The reason it is None is
    cached beside it, so an upload can tell a structural refusal from a
    server/storage fault (#9231) instead of answering a silent 400 for both;
    the upload path reads root and reason together through
    ``_trusted_attachment_root_entry()``.
    """
    entry = _trusted_attachment_root_entry()
    return entry if isinstance(entry, Path) else None


def _trusted_attachment_root_failure() -> _AttachmentRootFailure | None:
    """The cached startup failure for the active spelling, if there is one.

    This reads the configured spelling again, so it agrees with an earlier
    ``_trusted_attachment_root()`` call only while the spelling is unchanged.
    Code that needs the root and the failure for the same request uses
    ``_trusted_attachment_root_entry()`` instead.  Returns None when the root
    is available or the spelling has not been resolved yet.
    """
    entry = _TRUSTED_ATTACHMENT_ROOTS.get(_attachment_root_cache_key())
    return entry if isinstance(entry, _AttachmentRootFailure) else None


_trusted_attachment_root()


def _share_attachment_root() -> Path | None:
    """Backwards-compatible alias for :func:`_trusted_attachment_root`.

    The share reader used to own the startup-trusted root under this name
    (#8590). The root is now trusted by every reader that contains paths
    under it — shares, uploads and the vision allow-check (#8786) — so the
    implementation moved; the old name stays as an alias so anything that
    imported it keeps working.
    """
    return _trusted_attachment_root()


def _upload_destination(session_id: str, safe_name: str, dest_dir: Path | None = None) -> Path:
    dest_dir = dest_dir if dest_dir is not None else _session_attachment_dir(session_id)
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        # Only the errnos that mean "this path can never be the inbox" are
        # upload refusals: a symlink loop planted in the inbox (ELOOP) or a
        # path component that is not a directory (ENOTDIR). Everything else
        # that mkdir() can raise -- ENOSPC, EDQUOT, EROFS, EIO, EACCES -- is a
        # server-side storage fault, and must reach handle_upload()'s HTTP500
        # branch and its error log instead of being reported as a client
        # mistake (which would also hide it from the operator).
        if e.errno not in _UPLOAD_REFUSAL_ERRNOS:
            raise
        raise ValueError(f'Upload destination unavailable: {e.strerror or e}') from e
    dest = (dest_dir / safe_name).resolve()
    if not dest.is_relative_to(dest_dir):
        raise ValueError('Invalid upload destination')
    if dest.exists():
        stem = dest.stem
        suffix = dest.suffix
        for idx in range(1, 1000):
            candidate = (dest_dir / f'{stem}-{idx}{suffix}').resolve()
            if not candidate.is_relative_to(dest_dir):
                raise ValueError('Invalid upload destination')
            if not candidate.exists():
                return candidate
        raise ValueError('Too many uploads with the same filename')
    return dest


def _session_attachment_dir(session_id: str, *, root: Path | None = None) -> Path:
    if root is None:
        # #8786: trust the inbox as resolved at server startup, never by name
        # again -- a symlink planted over the inbox or one of its ancestors
        # afterwards must not redirect uploads.  The resolved destination is
        # compared against the trusted root below, so a redirect fails closed;
        # an unresolvable root refuses the upload instead of falling back to
        # a by-name resolve, which would leave the hole open.  The root and
        # the failure classification come from one cache entry, read once:
        # the configured spelling can change between two reads (#9231).
        entry = _trusted_attachment_root_entry()
        if isinstance(entry, Path):
            root = entry
        else:
            failure = entry
            if failure.kind == 'storage':
                # #9231: a server/storage fault during startup resolution is
                # not a client mistake.  Raise a non-ValueError so the
                # handlers' except-Exception branch answers 500 and logs the
                # traceback, with the restart diagnostic: trust is
                # established once at startup, so the fault is only
                # re-resolved after a restart.
                raise AttachmentInboxStorageError(
                    'Attachment inbox is unavailable after a server storage '
                    f'fault during startup resolution ({failure.detail}); '
                    'repair the storage fault and restart the server to '
                    're-resolve the inbox'
                )
            # Structural refusal (symlink loop, non-directory component,
            # unparseable spelling): fail closed exactly as before.
            raise ValueError('Attachment inbox is unavailable')
    else:
        root = root.resolve()
    dest_dir = (root / _re.sub(r'[^\w.\-]', '_', str(session_id or 'session'))[:120]).resolve()
    if not dest_dir.is_relative_to(root):
        raise ValueError('Invalid attachment directory')
    return dest_dir


def _profile_visible_to_active_profile(session_profile) -> bool:
    """Return whether a recorded session owner is the active profile."""
    if not isinstance(session_profile, str):
        session_profile = None
    return _profiles_match(session_profile, _get_active_profile_name())


def _session_visible_to_active_profile(session) -> bool:
    """Return whether an upload target session belongs to the active profile."""
    return _profile_visible_to_active_profile(getattr(session, 'profile', None))


def _reject_invisible_session(handler, session) -> bool:
    if _session_visible_to_active_profile(session):
        return False
    j(handler, {'error': 'Session not found'}, status=404)
    return True


def _reject_invisible_session_before_load(handler, session_id) -> bool:
    """#8855: refuse another profile's upload target before ``get_session`` loads it.

    The upload routes take the session id from a multipart field, so the
    generic request-session guard never sees it, and each handler decided
    ownership on the loaded session. ``get_session`` runs ``Session.load``,
    which can collapse duplicate partials and save (a ``.bak`` too), and caches
    what it loads, so an upload refused with 404 still rewrote and cached
    another profile's session. A refused request must never write (#8094).

    This reads the owner of every stored copy a full load could serve
    (``session_owner_readings_readonly``, as #8834 does for the session routes)
    and answers the same 404 as the check after the load when none of them is
    visible; ownership it can't verify counts as not visible (fail closed). The
    refusal never depends on which copy the load would serve, because every
    invisible copy gets this one answer. Any visible copy, or no stored session
    at all (an unsafe id included), leaves the decision to the load as before,
    and the check after it stays as the backstop. True when a refusal was sent.
    """
    if not isinstance(session_id, str):
        return False
    readings = session_owner_readings_readonly(
        session_id, full_load=True, visible=_profile_visible_to_active_profile,
    )
    if not readings or any(
        reading is not UNVERIFIABLE_SESSION_OWNER and _profile_visible_to_active_profile(reading)
        for reading in readings
    ):
        return False
    j(handler, {'error': 'Session not found'}, status=404)
    return True


def _write_office_upload_sidecar(workspace: Path, dest: Path, file_bytes: bytes) -> dict | None:
    """Write a Markdown preview sidecar for supported Office uploads."""
    if dest.suffix.lower() not in {'.docx', '.xlsx', '.pptx'}:
        return None

    error_message = 'Office sidecar extraction failed'
    sidecar = dest.with_name(f'{dest.name}.md')
    sidecar_path = sidecar.resolve()
    created_sidecar = False
    try:
        from api.office_documents import preview_office_document

        preview = preview_office_document(dest.name, file_bytes)
        if not sidecar_path.is_relative_to(workspace.resolve()):
            raise ValueError('Invalid sidecar destination')
        sidecar_fd = open_anchored_create_fd(workspace, sidecar_path)
        created_sidecar = True
        with os.fdopen(sidecar_fd, 'w', encoding='utf-8', closefd=True) as sidecar_file:
            sidecar_file.write(str(preview.get('content') or ''))
        return {
            'filename': sidecar_path.name,
            'path': str(sidecar_path),
            'size': sidecar_path.stat().st_size,
            'preview_kind': preview.get('preview_kind'),
            'office_format': preview.get('office_format'),
        }
    except FileExistsError:
        return {'error': error_message}
    except Exception:
        if created_sidecar:
            try:
                unlink_anchored(workspace, sidecar_path)
            except FileNotFoundError:
                pass
            except Exception:
                pass
        return {'error': error_message}


def handle_upload(handler):
    import traceback as _tb
    try:
        try:
            fields, files = _read_multipart_or_reject(handler)
        except _RejectBeforeRead as rejection:
            return _reject_before_read(handler, rejection.message, rejection.status)
        session_id = fields.get('session_id', '')
        if 'file' not in files:
            return j(handler, {'error': 'No file field in request'}, status=400)
        filename, file_bytes = files['file']
        if not filename:
            return j(handler, {'error': 'No filename in upload'}, status=400)
        if _reject_invisible_session_before_load(handler, session_id):
            return True
        try:
            s = get_session(session_id)
        except KeyError:
            return j(handler, {'error': 'Session not found'}, status=404)
        if _reject_invisible_session(handler, s):
            return True
        safe_name = _sanitize_upload_name(filename)
        dest_dir = _session_attachment_dir(session_id)
        dest = _upload_destination(session_id, safe_name, dest_dir)
        # #3398-style TOCTOU hardening, mirrored from the workspace upload
        # path: O_CREAT|O_EXCL|O_NOFOLLOW anchored open so a raced duplicate
        # cannot be silently overwritten and a raced symlink subpath cannot
        # redirect the write outside the attachment dir.
        try:
            _wfd = open_anchored_create_fd(dest_dir, dest)
        except FileExistsError:
            return j(handler, {'error': f'Upload destination already exists: {safe_name}'}, status=409)
        except (ValueError, OSError):
            return j(handler, {'error': 'Upload destination rejected'}, status=403)
        with os.fdopen(_wfd, 'wb', closefd=True) as _wfh:
            _wfh.write(file_bytes)
        mime = mimetypes.guess_type(safe_name)[0] or 'application/octet-stream'
        return j(handler, {
            'filename': dest.name,
            'path': str(dest),
            'size': dest.stat().st_size,
            'mime': mime,
            'is_image': mime.startswith('image/'),
        })
    except ValueError as e:
        return j(handler, {'error': str(e)}, status=400)
    except Exception:
        print('[webui] upload error: ' + _tb.format_exc(), flush=True)
        return j(handler, {'error': 'Upload failed'}, status=500)


def extract_archive(file_bytes: bytes, filename: str, workspace: Path):
    """Extract a zip or tar archive into the workspace.

    Returns a dict with ``extracted`` (int), ``files`` (list[str]).
    Raises ValueError on zip-slip or unsupported format.
    """
    import zipfile, tarfile, io, os

    cap = _max_extracted_bytes()
    name = Path(filename).name
    stem = Path(filename).stem  # strip .zip / .tar.gz etc.

    if name.lower().endswith(('.zip',)):
        _mode = 'zip'
    elif name.lower().endswith(('.tar', '.tar.gz', '.tgz', '.tar.bz2', '.tbz2', '.tar.xz', '.txz')):
        _mode = 'tar'
    else:
        raise ValueError(f'Unsupported archive format: {filename}')

    # Determine destination directory — use archive stem as folder name
    dest_dir = safe_resolve_ws(workspace, stem)
    # Avoid overwriting existing files by appending a suffix (bounded — astronomically
    # unlikely to collide, but never spin forever).
    if dest_dir.exists():
        import string, random
        for _ in range(1000):
            if not dest_dir.exists():
                break
            suffix = ''.join(random.choices(string.digits, k=3))
            dest_dir = safe_resolve_ws(workspace, stem).with_name(stem + '_' + suffix)
        else:
            raise ValueError('Could not allocate a unique extraction directory')
    # #3398: create the extraction root race-safely under the true workspace root.
    make_anchored_dir(workspace, dest_dir)

    extracted_files = []
    total_extracted = 0

    try:
        if _mode == 'zip':
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
                members = zf.infolist()
                # #8823: the central directory is already fully parsed, so count
                # the file members the loop below would extract and reject an
                # over-cap archive BEFORE creating a single member file (the
                # in-loop check stays as defence in depth). Inside the try, so
                # the cleanup below still removes the empty dest_dir.
                if sum(1 for m in members if not m.is_dir()) > _MAX_ARCHIVE_MEMBERS:
                    raise ValueError(
                        f'Archive has too many files (> {_MAX_ARCHIVE_MEMBERS}). '
                        f'Possible archive bomb.'
                    )
                for member in members:
                    # Skip directories
                    if member.is_dir():
                        continue
                    if len(extracted_files) >= _MAX_ARCHIVE_MEMBERS:
                        raise ValueError(
                            f'Archive has too many files (> {_MAX_ARCHIVE_MEMBERS}). '
                            f'Possible archive bomb.'
                        )
                    # Zip-slip protection
                    member_path = (dest_dir / member.filename).resolve()
                    if not member_path.is_relative_to(dest_dir.resolve()):
                        raise ValueError(f'Zip-slip blocked: {member.filename}')
                    # Zip-bomb protection: track actual extracted bytes (not declared file_size)
                    if total_extracted > cap:
                        raise ValueError(
                            f'Extraction too large ({total_extracted // (1024*1024)} MB > '
                            f'{cap // (1024*1024)} MB limit). '
                            f'Possible zip bomb.'
                        )
                    # #3398: open_anchored_create_fd creates intermediate dirs
                    # race-safely under the true workspace root (anchored mkdirat),
                    # so no pathname member_path.parent.mkdir() before it (which
                    # could be redirected outside by a raced symlink component).
                    _mfd = open_anchored_create_fd(workspace, member_path)
                    with zf.open(member) as src, os.fdopen(_mfd, 'wb', closefd=True) as dst:
                        _chunk_size = 65536
                        while True:
                            chunk = src.read(_chunk_size)
                            if not chunk:
                                break
                            total_extracted += len(chunk)
                            if total_extracted > cap:
                                raise ValueError(
                                    f'Extraction too large (> '
                                    f'{cap // (1024*1024)} MB limit). '
                                    f'Possible zip bomb.'
                                )
                            dst.write(chunk)
                    extracted_files.append(str(member_path.relative_to(workspace.resolve())))

        elif _mode == 'tar':
            with tarfile.open(fileobj=io.BytesIO(file_bytes)) as tf:
                members = tf.getmembers()
                # #8823: same up-front member-count precheck as the zip branch,
                # counting exactly what the loop extracts (regular files).
                if sum(1 for m in members if m.isfile()) > _MAX_ARCHIVE_MEMBERS:
                    raise ValueError(
                        f'Archive has too many files (> {_MAX_ARCHIVE_MEMBERS}). '
                        f'Possible archive bomb.'
                    )
                for member in members:
                    if not member.isfile():
                        continue
                    if len(extracted_files) >= _MAX_ARCHIVE_MEMBERS:
                        raise ValueError(
                            f'Archive has too many files (> {_MAX_ARCHIVE_MEMBERS}). '
                            f'Possible archive bomb.'
                        )
                    # Tar-slip protection
                    member_path = (dest_dir / member.name).resolve()
                    if not member_path.is_relative_to(dest_dir.resolve()):
                        raise ValueError(f'Tar-slip blocked: {member.name}')
                    # Tar-bomb protection: track actual extracted bytes (not declared size)
                    if total_extracted > cap:
                        raise ValueError(
                            f'Extraction too large ({total_extracted // (1024*1024)} MB > '
                            f'{cap // (1024*1024)} MB limit). '
                            f'Possible zip bomb.'
                        )
                    # #3398: anchored member create makes intermediate dirs
                    # race-safely; no pathname member_path.parent.mkdir() first.
                    src_obj = tf.extractfile(member)
                    if src_obj:
                        # #3398: fd-anchored member create under the TRUE workspace root.
                        _mfd = open_anchored_create_fd(workspace, member_path)
                        with src_obj as src, os.fdopen(_mfd, 'wb', closefd=True) as dst:
                            _chunk_size = 65536
                            while True:
                                chunk = src.read(_chunk_size)
                                if not chunk:
                                    break
                                total_extracted += len(chunk)
                                if total_extracted > cap:
                                    raise ValueError(
                                        f'Extraction too large (> '
                                        f'{cap // (1024*1024)} MB limit). '
                                        f'Possible zip bomb.'
                                    )
                                dst.write(chunk)
                    extracted_files.append(str(member_path.relative_to(workspace.resolve())))
    except Exception:
        # Clean up partially-extracted directory to avoid orphaned folders
        try:
            rmtree_anchored(workspace, dest_dir)
        except Exception:
            pass
        raise

    return {'extracted': len(extracted_files), 'files': extracted_files, 'dest': str(dest_dir)}


def handle_upload_extract(handler):
    """Handle archive upload and extraction."""
    import traceback as _tb
    try:
        try:
            fields, files = _read_multipart_or_reject(handler)
        except _RejectBeforeRead as rejection:
            return _reject_before_read(handler, rejection.message, rejection.status)
        session_id = fields.get('session_id', '')
        if 'file' not in files:
            return j(handler, {'error': 'No file field in request'}, status=400)
        filename, file_bytes = files['file']
        if not filename:
            return j(handler, {'error': 'No filename in upload'}, status=400)
        if _reject_invisible_session_before_load(handler, session_id):
            return True
        try:
            s = get_session(session_id)
        except KeyError:
            return j(handler, {'error': 'Session not found'}, status=404)
        if _reject_invisible_session(handler, s):
            return True
        session_dir = _session_attachment_dir(session_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        result = extract_archive(file_bytes, filename, session_dir)
        return j(handler, {'ok': True, **result})
    except ValueError as e:
        return j(handler, {'error': str(e)}, status=400)
    except Exception:
        print('[webui] upload extract error: ' + _tb.format_exc(), flush=True)
        return j(handler, {'error': 'Archive extraction failed'}, status=500)


# The only outcome that means "the provider ran cleanly and returned nothing to
# transcribe" is the message transcription_tools raises *after* the exit code has
# been checked:
#   Command STT provider wrote no output file at <path> and produced no stdout
# Match that complete message form and nothing else. A crash-shaped error embeds
# the child's stderr, which can quote the same words ("produced no stdout"), so a
# substring match would turn real failures into a successful silent clip. This is
# also not proof the audio was decoded and found silent: it is only proof the
# provider exited cleanly without producing a transcript.
_NO_SPEECH_ERROR_RE = _re.compile(
    r"^command stt provider wrote no output file at \S(?:.*\S)? and produced no stdout\.?$",
    _re.IGNORECASE,
)


def _is_no_speech_error(message):
    # A trailing/leading newline in a wrapped diagnostic would turn the form match
    # into a miss, so compare the stripped single-line message only.
    text = (message or "").strip()
    if not text:
        return False
    return _NO_SPEECH_ERROR_RE.match(text) is not None


def handle_transcribe(handler):
    import traceback as _tb
    temp_path = None
    try:
        try:
            fields, files = _read_multipart_or_reject(handler)
        except _RejectBeforeRead as rejection:
            return _reject_before_read(handler, rejection.message, rejection.status)
        if 'file' not in files:
            return j(handler, {'error': 'No file field in request'}, status=400)
        filename, file_bytes = files['file']
        if not filename:
            return j(handler, {'error': 'No filename in upload'}, status=400)
        safe_name = _sanitize_upload_name(filename)
        suffix = Path(safe_name).suffix or '.webm'
        with tempfile.NamedTemporaryFile(prefix='webui-stt-', suffix=suffix, delete=False) as tmp:
            temp_path = tmp.name
            tmp.write(file_bytes)
        try:
            from tools.transcription_tools import transcribe_audio
        except ImportError:
            return j(handler, {'error': 'Speech-to-text is unavailable on this server'}, status=503)
        result = transcribe_audio(temp_path)
        if not result.get('success'):
            msg = str(result.get('error') or 'Transcription failed')
            if _is_no_speech_error(msg):
                # The provider ran cleanly and produced no transcript — a normal
                # outcome when the mic opens before the user speaks or auto-stop
                # fires on an empty room. Answering 400 here made the client report
                # a failure for a clip that never had anything to transcribe.
                return j(handler, {'ok': True, 'transcript': '', 'no_speech': True})
            status = 503 if 'unavailable' in msg.lower() or 'not configured' in msg.lower() else 400
            return j(handler, {'error': msg}, status=status)
        transcript = str(result.get('transcript') or '').strip()
        return j(handler, {'ok': True, 'transcript': transcript})
    except ValueError as e:
        return j(handler, {'error': str(e)}, status=400)
    except Exception:
        print('[webui] transcribe error: ' + _tb.format_exc(), flush=True)
        return j(handler, {'error': 'Transcription failed'}, status=500)
    finally:
        if temp_path:
            try:
                Path(temp_path).unlink(missing_ok=True)
            except Exception:
                pass


def _stt_provider_capability_from_module(stt):
    """Return (available, provider) for a loaded transcription_tools module."""
    try:
        load_cfg = getattr(stt, "_load_stt_config", None)
        stt_config = load_cfg() if callable(load_cfg) else {}
        cfg_dict = stt_config if isinstance(stt_config, dict) else {}
        is_enabled = getattr(stt, "is_stt_enabled", None)
        if callable(is_enabled) and not is_enabled(stt_config):
            return False, "none"

        # Some tests and future agent releases expose the provider decision as a
        # single helper. Use it when the lower-level capability flags are not
        # available. The current agent module exposes the flags below, so the
        # normal path mirrors _get_provider() without triggering its lazy local
        # STT install side effect during a passive web page probe.
        has_internal_flags = any(
            hasattr(stt, name)
            for name in ("_HAS_FASTER_WHISPER", "_HAS_OPENAI", "_HAS_MISTRAL")
        )
        get_provider = getattr(stt, "_get_provider", None)
        if callable(get_provider) and not has_internal_flags:
            provider = str(get_provider(stt_config) or "none")
            return provider not in ("", "none"), provider or "none"

        def env(name):
            getter = getattr(stt, "get_env_value", None)
            try:
                if callable(getter):
                    return str(getter(name) or "").strip()
            except Exception:
                return ""
            return os.getenv(name, "").strip()

        def has_local_command():
            helper = getattr(stt, "_has_local_command", None)
            try:
                return bool(helper()) if callable(helper) else False
            except Exception:
                return False

        def has_browser_audio_converter():
            # Older agents define the ffmpeg resolver on transcription_tools itself.
            # Later agents moved it to tools.transcription_audio without
            # re-exporting it, and Agent v0.23.6 moved that module to
            # speech.transcription.audio with no compat name for the old path
            # (transcription_tools imports it, so it's already loaded). Ask the
            # Agent's own resolver in every layout, so the probe agrees with what
            # /api/transcribe will do (#8909).
            helper = getattr(stt, "_find_ffmpeg_binary", None)
            if not callable(helper):
                from api.agent_compat import agent_attr

                try:
                    helper = agent_attr(
                        "tools.transcription_audio",
                        "_find_ffmpeg_binary",
                        "speech.transcription.audio",
                        None,
                    )
                except Exception:
                    helper = None
            try:
                return bool(helper()) if callable(helper) else False
            except Exception:
                return False

        def has_openai_audio():
            helper = getattr(stt, "_has_openai_audio_backend", None)
            try:
                return bool(helper()) if callable(helper) else False
            except Exception:
                return False

        def local_command_available():
            # The browser sends WebM/Ogg blobs; the local-command path converts
            # non-WAV input through ffmpeg before invoking the command.
            return has_local_command() and has_browser_audio_converter()

        def command_provider_available(provider):
            resolver = getattr(stt, "_resolve_command_stt_provider_config", None)
            try:
                return callable(resolver) and resolver(provider, cfg_dict) is not None
            except Exception:
                return False

        def resolve_provider(provider):
            if provider == "local":
                if bool(getattr(stt, "_HAS_FASTER_WHISPER", False)):
                    return "local"
                if local_command_available():
                    return "local_command"
                return "none"
            if provider == "local_command":
                if local_command_available():
                    return "local_command"
                if bool(getattr(stt, "_HAS_FASTER_WHISPER", False)):
                    return "local"
                return "none"
            if provider == "groq":
                return "groq" if bool(getattr(stt, "_HAS_OPENAI", False)) and bool(env("GROQ_API_KEY")) else "none"
            if provider == "openai":
                return "openai" if bool(getattr(stt, "_HAS_OPENAI", False)) and has_openai_audio() else "none"
            if provider == "mistral":
                return "mistral" if bool(getattr(stt, "_HAS_MISTRAL", False)) and bool(env("MISTRAL_API_KEY")) else "none"
            if provider == "xai":
                try:
                    from api.agent_compat import agent_attr

                    # Agent v0.23.6 moved the resolver to hermes_cli.auth_xai and
                    # removed tools/xai_http.py (no compat name).
                    resolve_xai_http_credentials = agent_attr(
                        "tools.xai_http", "resolve_xai_http_credentials", "hermes_cli.auth_xai"
                    )

                    return "xai" if resolve_xai_http_credentials().get("api_key") else "none"
                except Exception:
                    return "none"
            if provider == "elevenlabs":
                return "elevenlabs" if bool(env("ELEVENLABS_API_KEY")) else "none"
            if command_provider_available(provider):
                return provider
            return "none"

        explicit = "provider" in cfg_dict
        if explicit:
            configured = str(cfg_dict.get("provider") or "local")
            provider = resolve_provider(configured)
            return provider != "none", provider if provider != "none" else configured

        for candidate in ("local", "local_command", "groq", "openai", "mistral", "xai", "elevenlabs"):
            # Command (custom) STT providers are intentionally omitted from this
            # auto-detect tuple to mirror the agent's _get_provider() (transcription_tools.py),
            # which only auto-selects local > groq > openai and never auto-picks a command
            # provider. A command-backed STT activates only via an explicit stt.provider.
            # Do NOT add command providers here without matching the agent, or the WebUI
            # probe will diverge from what the agent actually resolves.
            provider = resolve_provider(candidate)
            if provider != "none":
                return True, provider
        return False, "none"
    except Exception:
        return False, "none"



def _stt_provider_capability():
    """Return (available, provider) for a cheap server-side STT capability probe."""
    try:
        import tools.transcription_tools as stt
    except ImportError:
        return False, "none"
    return _stt_provider_capability_from_module(stt)


def handle_transcribe_capability(handler):
    available, provider = _stt_provider_capability()
    return j(handler, {"ok": True, "available": bool(available), "provider": provider})


def handle_workspace_upload(handler):
    """Upload a file into a session's workspace directory.

    Form fields:
        session_id – target session
        path       – subdirectory within the workspace (default: '')
    File:
        file – the uploaded file(s)
    """
    import traceback as _tb
    try:
        try:
            fields, files = _read_multipart_or_reject(handler)
        except _RejectBeforeRead as rejection:
            return _reject_before_read(handler, rejection.message, rejection.status)
        session_id = fields.get('session_id', '')
        subpath = fields.get('path', '')

        if not session_id:
            return j(handler, {'error': 'Missing session_id'}, status=400)

        if not files:
            return j(handler, {'error': 'No file field in request'}, status=400)

        # Validate session (#8855: ownership first, so a refusal never loads it)
        if _reject_invisible_session_before_load(handler, session_id):
            return True
        try:
            session = get_session(session_id)
        except KeyError:
            return j(handler, {'error': 'Session not found'}, status=404)
        if _reject_invisible_session(handler, session):
            return True

        # Resolve workspace root using the session profile, not the ambient request profile.
        try:
            workspace = resolve_trusted_workspace(
                session.workspace, profile=getattr(session, "profile", None)
            )
        except TypeError:
            workspace = resolve_trusted_workspace(session.workspace)

        # Resolve target subdirectory within workspace
        target_dir = safe_resolve_ws(workspace, subpath) if subpath else workspace
        # safe_resolve_ws intentionally permits in-workspace symlinks pointing
        # outside the root (read trust model). For an UPLOAD target that's not
        # acceptable: a planted symlink subpath would let mkdir() + writes create
        # files OUTSIDE the workspace. Require the resolved target to be inside
        # the workspace before creating anything. (is_relative_to is True for the
        # workspace==target equality case, so the normal subpath='' path passes.)
        if not target_dir.resolve().is_relative_to(workspace.resolve()):
            return j(handler, {'error': 'Upload target escapes workspace'}, status=403)
        # #3398: create the upload target dir race-safely under the workspace root
        # (anchored mkdirat) so a raced symlink subpath can't mkdir outside.
        try:
            make_anchored_dir(workspace, target_dir)
        except (ValueError, OSError):
            return j(handler, {'error': 'Upload target escapes workspace'}, status=403)

        results = []
        for _field_name, (filename, file_bytes) in files.items():
            if not filename:
                continue

            safe_name = _sanitize_upload_name(filename)
            dest = safe_resolve_ws(target_dir, safe_name)

            # Path traversal guard (belt-and-suspenders: safe_resolve_ws above is
            # the authoritative guard and raises ValueError on traversal; this
            # check catches any edge case where the resolved path escapes).
            if not dest.resolve().is_relative_to(workspace.resolve()):
                return j(handler, {'error': f'Path traversal blocked: {safe_name}'}, status=403)

            # Deduplicate: append -1, -2, etc. if file already exists
            if dest.exists():
                stem = dest.stem
                suffix = dest.suffix
                for idx in range(1, 1000):
                    candidate = safe_resolve_ws(target_dir, f'{stem}-{idx}{suffix}')
                    if not candidate.resolve().is_relative_to(workspace.resolve()):
                        return j(handler, {'error': 'Path traversal blocked'}, status=403)
                    if not candidate.exists():
                        dest = candidate
                        break
                else:
                    return j(handler, {'error': 'Too many uploads with the same filename'}, status=400)

            # #3398 TOCTOU hardening: create the destination via an anchored
            # openat-walk from the true workspace root with O_CREAT|O_EXCL|
            # O_NOFOLLOW, so a symlink raced into any path component after the
            # containment checks above cannot redirect the write outside the
            # workspace. The dedup loop guarantees `dest` does not exist.
            try:
                _wfd = open_anchored_create_fd(workspace, dest.resolve())
            except FileExistsError:
                return j(handler, {'error': f'Upload destination already exists: {safe_name}'}, status=409)
            except (ValueError, OSError):
                return j(handler, {'error': f'Path traversal blocked: {safe_name}'}, status=403)
            with os.fdopen(_wfd, 'wb', closefd=True) as _wfh:
                _wfh.write(file_bytes)
            mime = mimetypes.guess_type(safe_name)[0] or 'application/octet-stream'

            # For archives, optionally extract into the target directory.
            # Suffix set MUST match extract_archive()'s supported formats, else
            # accepted-but-unlisted archives (.tar/.tbz2/.txz) silently land as
            # raw files instead of extracting.
            is_archive = safe_name.lower().endswith(('.zip', '.tar', '.tar.gz', '.tgz', '.tar.bz2', '.tbz2', '.tar.xz', '.txz'))
            if is_archive:
                import zipfile, tarfile, traceback as _extract_tb
                try:
                    extraction = extract_archive(file_bytes, safe_name, target_dir)
                    # Remove the archive file after successful extraction
                    try:
                        unlink_anchored(workspace, dest.resolve())
                    except FileNotFoundError:
                        pass
                    results.append({
                        'filename': safe_name,
                        'path': str(extraction.get('dest', target_dir)),
                        'size': len(file_bytes),
                        'is_image': False,
                        'extracted': True,
                        'extracted_files': extraction.get('files', []),
                        'extracted_count': extraction.get('extracted', 0),
                    })
                    continue
                except (zipfile.BadZipFile, tarfile.TarError, ValueError) as e:
                    # Extraction failed — remove the archive file (no partial
                    # content left behind) and surface the error to the user.
                    try:
                        unlink_anchored(workspace, dest.resolve())
                    except FileNotFoundError:
                        pass
                    print(f'[webui] workspace upload extract error: {e}', flush=True)
                    results.append({
                        'filename': safe_name,
                        'path': str(target_dir),
                        'size': len(file_bytes),
                        'mime': mime,
                        'is_image': False,
                        'extracted': False,
                        'extract_error': str(e) or 'Archive extraction failed',
                    })
                    continue
                except Exception:
                    print('[webui] workspace upload extract error: ' + _extract_tb.format_exc(), flush=True)
                    try:
                        unlink_anchored(workspace, dest.resolve())
                    except FileNotFoundError:
                        pass
                    results.append({
                        'filename': safe_name,
                        'path': str(target_dir),
                        'size': len(file_bytes),
                        'mime': mime,
                        'is_image': False,
                        'extracted': False,
                        'extract_error': 'Archive extraction failed',
                    })
                    continue

            sidecar = _write_office_upload_sidecar(workspace, dest, file_bytes)
            results.append({
                'filename': dest.name,
                'path': str(dest),
                'size': dest.stat().st_size,
                'mime': mime,
                'is_image': mime.startswith('image/'),
                'extracted': False,
                **({'sidecar': sidecar} if sidecar and 'error' not in sidecar else {}),
                **({'sidecar_error': sidecar['error']} if sidecar and 'error' in sidecar else {}),
            })

        if len(results) == 1:
            return j(handler, results[0])
        return j(handler, {'files': results, 'count': len(results)})
    except ValueError as e:
        return j(handler, {'error': str(e)}, status=400)
    except Exception:
        print('[webui] workspace upload error: ' + _tb.format_exc(), flush=True)
        return j(handler, {'error': 'Upload failed'}, status=500)
