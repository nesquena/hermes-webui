"""#8450: the granting mapped root must survive the local operation boundary.

Maintainer re-gate (2026-12-08, head ``4ccca0919``): the resolver's initial
rejection is not sufficient. A mapped session working BELOW its mapped root
resolves to a translated sub-directory; if that directory is replaced with a
symlink after resolution, consumers that treat the returned path as a new
independent trust root follow it and serve bytes outside the profile's mapped
roots. The check returned data outside the mapped roots in a disposable-file
replay through the production session resolver and the file-read handler.

The repair carries the GRANTING mapped root on the resolved view
(``local_workspace_anchor`` / ``local_workspace_tail``) and re-anchors local
requests at that root: descriptor-anchored file consumers refuse a swapped
directory inside the anchored ``O_NOFOLLOW`` walk, while list, folder-ZIP and
Git consumers re-check containment at use time (the remaining path-name
window is a maintainer follow-up, not a requirement of this PR).

This suite drives the production resolver and the production handlers. It
also pins the controls the maintainer called out: an allowed mapped-path
read, an unchanged no-map session, and an unchanged remote profile.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

workspace_mod = pytest.importorskip("api.workspace")
profiles = pytest.importorskip("api.profiles")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class _FakeHandler:
    def __init__(self):
        self.status = None
        self.body = bytearray()
        self.wfile = self
        self.headers = {}
        self.command = "GET"

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass

    def write(self, data):
        self.body.extend(data)

    def json_body(self):
        return json.loads(bytes(self.body).decode("utf-8"))

    def text_body(self) -> str:
        return bytes(self.body).decode("utf-8", "replace")


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Real profile homes: alice maps /workspace, bravo has no map, remote is ssh.

    ``mapped`` deliberately lives OUTSIDE the home directory and is saved for
    alice, so only the declared map can admit it. ``bob`` is a sibling the map
    does not cover. The session under test works at ``/workspace/project`` —
    BELOW the mapped root — so the resolver returns a translated
    sub-directory and the granting root has to travel with it.
    """
    home = tmp_path / "hermes-home"
    alice_home = home / "profiles" / "alice"
    bravo_home = home / "profiles" / "bravo"
    remote_home = home / "profiles" / "remote"
    for d in (alice_home, bravo_home, remote_home):
        d.mkdir(parents=True)

    mapped = tmp_path / "data" / "alice"
    (mapped / "project").mkdir(parents=True)
    (mapped / "project" / "file.txt").write_text("IN-PROJECT", encoding="utf-8")
    bob = tmp_path / "data" / "bob"
    bob.mkdir(parents=True)
    (bob / "secret.txt").write_text("BOB-SECRET", encoding="utf-8")
    bravo_ws = tmp_path / "data" / "bravo"
    bravo_ws.mkdir(parents=True)
    (bravo_ws / "file.txt").write_text("BRAVO-BYTES", encoding="utf-8")

    _write(
        alice_home / "config.yaml",
        "webui:\n  workspace_path_maps:\n    - agent: /workspace\n"
        f"      webui: {mapped}\n",
    )
    _write(bravo_home / "config.yaml", "terminal:\n  backend: local\n")
    _write(
        remote_home / "config.yaml",
        "terminal:\n  backend: ssh\n  cwd: /workspace\n",
    )

    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", home)
    monkeypatch.setattr(workspace_mod, "_home_path", lambda: home)
    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    saved = {"alice": [str(mapped)], "bravo": [str(bravo_ws)], "remote": []}
    monkeypatch.setattr(
        workspace_mod,
        "load_workspaces",
        lambda profile=None: [{"path": p} for p in saved.get(profile or "", [])],
    )
    return {
        "home": home,
        "mapped": mapped,
        "project": mapped / "project",
        "bob": bob,
        "bravo_ws": bravo_ws,
    }


def _resolve_view(monkeypatch, *, sid: str, workspace: str, profile: str):
    """Drive the production session resolver for one disposable session."""
    import api.models as models

    session = SimpleNamespace(
        session_id=sid, workspace=workspace, profile=profile
    )
    monkeypatch.setattr(models, "get_session", lambda _sid, metadata_only=False: session)
    monkeypatch.setattr(models, "state_db_has_session", lambda _sid: False)
    profiles.set_request_profile(profile)
    return models.get_session_for_file_ops(sid)


def _pin_view(monkeypatch, view, *, list_sessions: bool = False) -> None:
    """Consume the SAME resolved view, as the operation boundary does.

    ``_handle_list_dir`` looks sessions up through the plain ``routes.get_session``
    (its own import), while the file-ops handlers use
    ``routes.get_session_for_file_ops``. Pin the lookup the handler under test
    actually calls so the monkeypatch cannot mask a missing consumer boundary.
    """
    import api.routes as routes

    monkeypatch.setattr(routes, "get_session_for_file_ops", lambda _sid: view)
    if list_sessions:
        monkeypatch.setattr(routes, "get_session", lambda _sid: view)


def _swap_to_symlink(directory: Path, target: Path) -> None:
    """Replace *directory* with a symlink to *target* after resolution."""
    directory.rename(directory.with_name(directory.name + "-real"))
    directory.symlink_to(target, target_is_directory=True)


def test_resolved_view_keeps_the_granting_root(world, monkeypatch):
    """The translated sub-directory is an operation root, not a trust root."""
    view = _resolve_view(
        monkeypatch, sid="s-view", workspace="/workspace/project", profile="alice"
    )

    assert Path(view.local_workspace) == world["project"].resolve()
    assert Path(view.local_workspace_anchor) == world["mapped"].resolve()
    assert view.local_workspace_tail == "project"


def test_allowed_mapped_subdirectory_read_returns_owner_bytes(world, monkeypatch):
    """Control: the allowed mapped path still reads normally."""
    import api.routes as routes

    view = _resolve_view(
        monkeypatch, sid="s-allowed", workspace="/workspace/project", profile="alice"
    )
    _pin_view(monkeypatch, view)

    handler = _FakeHandler()
    routes._handle_file_read(
        handler, urlparse("/api/file/read?session_id=s-allowed&path=file.txt")
    )

    assert handler.status == 200, handler.text_body()
    assert handler.json_body()["content"] == "IN-PROJECT"


def test_directory_swap_after_resolution_is_refused_on_read(world, monkeypatch):
    """The maintainer's replay: a swapped directory must not leak bob's bytes."""
    import api.routes as routes

    view = _resolve_view(
        monkeypatch, sid="s-swap-read", workspace="/workspace/project", profile="alice"
    )
    _swap_to_symlink(world["project"], world["bob"])
    _pin_view(monkeypatch, view)

    handler = _FakeHandler()
    routes._handle_file_read(
        handler, urlparse("/api/file/read?session_id=s-swap-read&path=secret.txt")
    )

    assert handler.status == 404, handler.text_body()
    assert "BOB-SECRET" not in handler.text_body()


def test_directory_swap_is_refused_on_save(world, monkeypatch):
    """Write side: a swapped directory must not redirect a save."""
    import api.routes as routes

    view = _resolve_view(
        monkeypatch, sid="s-swap-save", workspace="/workspace/project", profile="alice"
    )
    _swap_to_symlink(world["project"], world["bob"])
    _pin_view(monkeypatch, view)

    handler = _FakeHandler()
    routes._handle_file_save(
        handler,
        {
            "session_id": "s-swap-save",
            "path": "secret.txt",
            "content": "OVERWRITTEN",
        },
    )

    assert handler.status in (400, 404), handler.text_body()
    assert (world["bob"] / "secret.txt").read_text(encoding="utf-8") == "BOB-SECRET"


def test_directory_swap_is_refused_on_delete(world, monkeypatch):
    """Mutation side: a swapped directory must not reach the sibling root."""
    import api.routes as routes

    view = _resolve_view(
        monkeypatch, sid="s-swap-del", workspace="/workspace/project", profile="alice"
    )
    _swap_to_symlink(world["project"], world["bob"])
    _pin_view(monkeypatch, view)

    handler = _FakeHandler()
    routes._handle_file_delete(
        handler, {"session_id": "s-swap-del", "path": "secret.txt"}
    )

    assert handler.status in (400, 404), handler.text_body()
    assert (world["bob"] / "secret.txt").exists()


def test_directory_swap_is_refused_on_list(world, monkeypatch):
    """Listing side: a swapped directory must not enumerate the sibling root.

    ``_handle_list_dir`` resolves the session through its OWN
    ``routes.get_session`` import and then re-attaches the view. Binding only
    the file-ops lookup let this test's expected 404 happen at the session
    lookup, before the listing consumer ever saw the resolved view.
    """
    import api.routes as routes

    view = _resolve_view(
        monkeypatch, sid="s-swap-list", workspace="/workspace/project", profile="alice"
    )
    _swap_to_symlink(world["project"], world["bob"])
    _pin_view(monkeypatch, view, list_sessions=True)

    # The intended consumer boundary: the listing handler must re-attach the
    # very view the resolver produced (and then fail closed on the swap),
    # rather than answer a failed session lookup.
    consumed = []
    real_attach = routes.attach_local_workspace_view

    def _spy_attach(session):
        consumed.append(session)
        return real_attach(session)

    monkeypatch.setattr(routes, "attach_local_workspace_view", _spy_attach)

    handler = _FakeHandler()
    routes._handle_list_dir(
        handler, urlparse("/api/list?session_id=s-swap-list&path=.")
    )

    body = handler.text_body()
    assert handler.status == 404, body
    assert "secret.txt" not in body
    assert consumed and consumed[0] is view, "listing consumer boundary not reached"


def test_listing_paths_stay_relative_to_the_operation_root(world, monkeypatch):
    """Entry paths are relative to the operation root and round-trip cleanly.

    Re-adding the translated tail on the way back would target
    ``anchor/project/project/...`` (the greptile re-gate finding).
    """
    import api.routes as routes

    view = _resolve_view(
        monkeypatch, sid="s-list-rel", workspace="/workspace/project", profile="alice"
    )
    _pin_view(monkeypatch, view, list_sessions=True)

    handler = _FakeHandler()
    routes._handle_list_dir(
        handler, urlparse("/api/list?session_id=s-list-rel&path=.")
    )

    assert handler.status == 200, handler.text_body()
    paths = {entry["path"] for entry in handler.json_body()["entries"]}
    assert paths == {"file.txt"}, paths

    # The browser sends the returned path back unchanged.
    read = _FakeHandler()
    routes._handle_file_read(
        read, urlparse("/api/file/read?session_id=s-list-rel&path=file.txt")
    )
    assert read.status == 200, read.text_body()
    assert read.json_body()["content"] == "IN-PROJECT"


def test_request_cannot_climb_out_of_the_operation_root(world, monkeypatch):
    """``../`` must not reach a sibling directory inside the mapped root.

    The anchor confines the session to the profile's mapped roots, but the
    operation root confines it to its own workspace: ``../other`` from
    ``/workspace/project`` is ``/workspace/other``, not an aliased path
    beneath the translated root.
    """
    import api.routes as routes

    other = world["mapped"] / "other"
    other.mkdir()
    (other / "secret.txt").write_text("SIBLING", encoding="utf-8")

    view = _resolve_view(
        monkeypatch, sid="s-trav", workspace="/workspace/project", profile="alice"
    )
    _pin_view(monkeypatch, view)

    handler = _FakeHandler()
    routes._handle_file_read(
        handler,
        urlparse(
            "/api/file/read?session_id=s-trav&path=..%2Fother%2Fsecret.txt"
        ),
    )

    assert handler.status == 404, handler.text_body()
    assert "SIBLING" not in handler.text_body()


def test_quoted_filename_is_not_retargeted(world, monkeypatch):
    """A literal quote in a name is part of the name, not a wrapper.

    ``rebase_workspace_rel`` rejects traversal shapes without normalizing the
    name. With both ``'notes.txt'`` (literal quotes) and ``notes.txt``
    present, deleting the quoted entry must not delete the plain one.
    """
    import api.routes as routes

    quoted = world["project"] / "'notes.txt'"
    quoted.write_text("QUOTED", encoding="utf-8")
    plain = world["project"] / "notes.txt"
    plain.write_text("PLAIN", encoding="utf-8")

    view = _resolve_view(
        monkeypatch, sid="s-quoted", workspace="/workspace/project", profile="alice"
    )
    _pin_view(monkeypatch, view)

    handler = _FakeHandler()
    routes._handle_file_delete(
        handler, {"session_id": "s-quoted", "path": "'notes.txt'"}
    )

    assert handler.status == 200, handler.text_body()
    assert not quoted.exists()
    assert plain.exists()
    assert plain.read_text(encoding="utf-8") == "PLAIN"


def test_no_map_session_read_is_unchanged(world, monkeypatch):
    """Control: a profile with no declared map keeps the direct-path contract."""
    import api.routes as routes

    view = _resolve_view(
        monkeypatch,
        sid="s-nomap",
        workspace=str(world["bravo_ws"]),
        profile="bravo",
    )
    assert Path(view.local_workspace) == world["bravo_ws"].resolve()
    assert view.local_workspace_anchor is None
    assert view.local_workspace_tail == ""

    _pin_view(monkeypatch, view)
    handler = _FakeHandler()
    routes._handle_file_read(
        handler, urlparse("/api/file/read?session_id=s-nomap&path=file.txt")
    )

    assert handler.status == 200, handler.text_body()
    assert handler.json_body()["content"] == "BRAVO-BYTES"


def test_remote_profile_is_not_translated(world, monkeypatch):
    """Control: a remote/SSH workspace keeps its target-side path and no anchor."""
    view = _resolve_view(
        monkeypatch,
        sid="s-remote",
        workspace="/workspace/project",
        profile="remote",
    )

    assert Path(view.local_workspace) == Path("/workspace/project")
    assert view.local_workspace_anchor is None
    assert view.local_workspace_tail == ""


def _authorize_escape(routes, sid: str, path: str) -> _FakeHandler:
    """POST one escape authorization with the ordinary browser provenance."""
    handler = _FakeHandler()
    handler.command = "POST"
    handler.headers = {"Origin": "http://test.local", "Host": "test.local"}
    routes._handle_escape_authorize(
        handler,
        urlparse("/api/escape/authorize"),
        body={"session_id": sid, "path": path},
    )
    return handler


def test_mapped_subdirectory_escape_round_trip_stays_operation_relative(
    world, monkeypatch, tmp_path
):
    """Authorize → list → returned-path read uses OPERATION-relative coordinates.

    The granting-anchor coordinates (``project/escape``) are internal to
    authorization and IO. The browser stores the grant under the authorize
    response ``path`` and navigates with the item path it clicked (``escape``);
    if the response carried the translated subdirectory prefix the grant
    lookup misses and the entry paths, sent back unchanged, would gain the
    prefix a second time and 404. Drive the production handlers end to end.
    """
    import api.routes as routes

    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (outside / "note.txt").write_text("OUTSIDE-NOTE", encoding="utf-8")
    (world["project"] / "escape").symlink_to(outside, target_is_directory=True)

    view = _resolve_view(
        monkeypatch,
        sid="s-esc-subdir",
        workspace="/workspace/project",
        profile="alice",
    )
    assert view.local_workspace_tail == "project"
    _pin_view(monkeypatch, view)

    authorize = _authorize_escape(routes, "s-esc-subdir", "escape")
    assert authorize.status == 200, authorize.text_body()
    grant = authorize.json_body()
    # Browser-visible: the path it clicked, not the translated prefix.
    assert grant["path"] == "escape", grant
    assert grant["is_dir"] is True

    listed = _FakeHandler()
    routes._handle_escape_list_dir(
        listed,
        urlparse(
            f"/api/escape/list?session_id=s-esc-subdir&token={grant['token']}"
            f"&path={grant['path']}"
        ),
    )
    assert listed.status == 200, listed.text_body()
    listing = listed.json_body()
    assert listing["path"] == "escape", listing
    assert listing["virtual_root"] == "escape", listing
    entries = {entry["name"]: entry for entry in listing["entries"]}
    assert entries["note.txt"]["path"] == "escape/note.txt", entries

    # The browser sends the listed path back unchanged.
    read = _FakeHandler()
    routes._handle_escape_file_read(
        read,
        urlparse(
            f"/api/escape/file/read?session_id=s-esc-subdir&token={grant['token']}"
            f"&path={entries['note.txt']['path']}"
        ),
    )
    assert read.status == 200, read.text_body()
    payload = read.json_body()
    assert payload["path"] == "escape/note.txt", payload
    assert payload["content"] == "OUTSIDE-NOTE"
    assert payload["escape_read_only"] is True


def test_mapped_root_escape_round_trip_is_unchanged(world, monkeypatch, tmp_path):
    """Control: at the mapped root there is no translated tail to project."""
    import api.routes as routes

    outside = tmp_path / "outside-root-dir"
    outside.mkdir()
    (outside / "note.txt").write_text("ROOT-NOTE", encoding="utf-8")
    (world["mapped"] / "escape").symlink_to(outside, target_is_directory=True)

    view = _resolve_view(
        monkeypatch, sid="s-esc-root", workspace="/workspace", profile="alice"
    )
    assert view.local_workspace_tail == ""
    _pin_view(monkeypatch, view)

    authorize = _authorize_escape(routes, "s-esc-root", "escape")
    assert authorize.status == 200, authorize.text_body()
    grant = authorize.json_body()
    assert grant["path"] == "escape", grant

    listed = _FakeHandler()
    routes._handle_escape_list_dir(
        listed,
        urlparse(
            f"/api/escape/list?session_id=s-esc-root&token={grant['token']}"
            f"&path={grant['path']}"
        ),
    )
    assert listed.status == 200, listed.text_body()
    listing = listed.json_body()
    assert listing["path"] == "escape", listing
    assert listing["virtual_root"] == "escape", listing
    entries = {entry["name"]: entry for entry in listing["entries"]}
    assert entries["note.txt"]["path"] == "escape/note.txt", entries

    read = _FakeHandler()
    routes._handle_escape_file_read(
        read,
        urlparse(
            f"/api/escape/file/read?session_id=s-esc-root&token={grant['token']}"
            f"&path={entries['note.txt']['path']}"
        ),
    )
    assert read.status == 200, read.text_body()
    payload = read.json_body()
    assert payload["path"] == "escape/note.txt", payload
    assert payload["content"] == "ROOT-NOTE"
