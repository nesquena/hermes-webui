"""Regression coverage for paginated workspace directory listings."""

import os
from types import SimpleNamespace
from urllib.parse import urlencode, urlparse

import pytest

from api import routes
import api.workspace as workspace


def _make_files(directory, count, prefix="entry-"):
    for index in range(count):
        (directory / f"{prefix}{index:03d}.txt").write_text("x", encoding="utf-8")


def test_list_route_passes_cursor_and_returns_page_metadata(monkeypatch, tmp_path):
    session = SimpleNamespace(session_id="paging-session", workspace=str(tmp_path))
    monkeypatch.setattr(routes, "get_session", lambda _sid: session)
    monkeypatch.setattr(routes, "resolve_implicit_workspace_with_recovery", lambda stored, _last, **_kwargs: (tmp_path, False))
    monkeypatch.setattr(routes, "j", lambda _handler, payload, **_kwargs: payload)
    seen = []

    def list_page(root, rel, cursor):
        seen.append((root, rel, cursor))
        return {"entries": [], "has_more": True, "cursor": "next"}

    monkeypatch.setattr(routes, "list_dir_page", list_page)
    result = routes._handle_list_dir(object(), urlparse("/api/list?session_id=paging-session&path=.&cursor=previous"))
    assert seen == [(tmp_path, ".", "previous")]
    assert result["has_more"] is True and result["cursor"] == "next"


def test_list_dir_page_has_exact_200_and_201_boundaries(tmp_path):
    exactly = tmp_path / "exactly"
    exactly.mkdir()
    _make_files(exactly, 200)
    page = workspace.list_dir_page(exactly)
    assert len(page["entries"]) == 200
    assert page["has_more"] is False
    assert page["cursor"] is None

    larger = tmp_path / "larger"
    larger.mkdir()
    _make_files(larger, 201)
    first = workspace.list_dir_page(larger)
    second = workspace.list_dir_page(larger, cursor=first["cursor"])
    assert len(first["entries"]) == 200
    assert first["has_more"] is True
    assert [entry["name"] for entry in second["entries"]] == ["entry-200.txt"]
    assert second["has_more"] is False
    assert second["cursor"] is None


def test_list_dir_page_uses_workspace_rank(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    external = tmp_path / "outside.txt"
    external.write_text("x", encoding="utf-8")
    try:
        for index in range(199):
            (root / f"link-{index:03d}").symlink_to(external)
    except OSError:
        pytest.skip("symlink creation unavailable")
    (root / "folder").mkdir()
    (root / "only-file.txt").write_text("x", encoding="utf-8")

    first = workspace.list_dir_page(root)
    second = workspace.list_dir_page(root, cursor=first["cursor"])
    entries = first["entries"] + second["entries"]

    assert len(entries) == 201
    assert second["entries"][0]["workspace_sort_rank"] == 2
    assert first["entries"][-1]["name"] == "folder"
    assert second["entries"][0]["name"] == "only-file.txt"


def test_list_dir_page_validates_signed_directory_cursor(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    _make_files(root, 201)
    other = tmp_path / "other"
    other.mkdir()
    first = workspace.list_dir_page(root)
    cursor = first["cursor"]

    payload, mac = cursor.split('.')
    tampered = payload + '.' + ('0' if mac[0] != '0' else '1') + mac[1:]
    with pytest.raises(workspace.WorkspaceDirectoryCursorError):
        workspace.list_dir_page(root, cursor=tampered)
    with pytest.raises(workspace.WorkspaceDirectoryCursorError):
        workspace.list_dir_page(other, cursor=cursor)


def test_list_dir_page_keyset_remains_unique_after_mutation(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    _make_files(root, 205)
    first = workspace.list_dir_page(root)
    removed = [entry["name"] for entry in first["entries"][:2]]
    for name in removed:
        (root / name).unlink()
    late_names = {"zz-new-0.txt", "zz-new-1.txt"}
    for name in late_names:
        (root / name).write_text("x", encoding="utf-8")

    second = workspace.list_dir_page(root, cursor=first["cursor"])
    first_names = {entry["name"] for entry in first["entries"]}
    second_names = {entry["name"] for entry in second["entries"]}
    assert not first_names & second_names
    assert {f"entry-{index:03d}.txt" for index in range(200, 205)} <= second_names
    assert late_names <= second_names


def test_escape_list_route_pages_virtual_read_only_entries(monkeypatch, tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "external"
    outside.mkdir()
    try:
        (root / "escape").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable")
    session_id = "paging-session"
    grant = workspace.authorize_escape_target(root, session_id, "escape")
    monkeypatch.setattr(routes, "get_session_for_file_ops", lambda _sid: SimpleNamespace(workspace=str(root)))
    monkeypatch.setattr(routes, "j", lambda _handler, payload, **_kwargs: payload)
    seen = []

    def list_page(directory, rel, cursor):
        seen.append((directory, rel, cursor))
        return {"entries": [{"name": "file.txt", "path": "file.txt", "type": "file"}], "has_more": True, "cursor": "next"}

    monkeypatch.setattr(workspace, "list_dir_page", list_page)
    result = routes._handle_escape_list_dir(object(), urlparse("/api/escape/list?" + urlencode({"session_id": session_id, "token": grant["token"], "path": "escape", "cursor": "previous"})))
    assert seen == [(outside, ".", "previous")]
    assert result["has_more"] is True and result["cursor"] == "next"


def test_case_ties_and_filtered_links_cross_page_boundary(tmp_path, monkeypatch):
    _make_files(tmp_path, 199, prefix='0-')
    (tmp_path / 'A.txt').write_text('a')
    (tmp_path / 'a.txt').write_text('a')
    if (tmp_path / 'A.txt').samefile(tmp_path / 'a.txt'):
        pytest.skip('case-insensitive filesystem')
    try:
        (tmp_path / 'broken').symlink_to(tmp_path / 'missing')
    except (OSError, NotImplementedError):
        pytest.skip('symlink creation unavailable')
    for anchored in (False, True) if workspace._DIR_FD_OK else (False,):
        monkeypatch.setattr(workspace, '_DIR_FD_OK', anchored)
        first = workspace.list_dir_page(tmp_path)
        second = workspace.list_dir_page(tmp_path, cursor=first['cursor'])
        assert first['entries'][-1]['name'] == 'A.txt'
        assert [entry['name'] for entry in second['entries']] == ['a.txt']


def test_list_route_rejects_bad_cursor(monkeypatch, tmp_path):
    session = SimpleNamespace(session_id='s', workspace=str(tmp_path))
    monkeypatch.setattr(routes, 'get_session', lambda _sid: session)
    monkeypatch.setattr(routes, 'resolve_implicit_workspace_with_recovery', lambda *_args, **_kwargs: (tmp_path, False))
    monkeypatch.setattr(routes, 'bad', lambda _handler, message, status=400: (status, message))
    assert routes._handle_list_dir(object(), urlparse('/api/list?session_id=s&cursor=garbage'))[0] == 400


@pytest.mark.skipif(os.name != 'posix', reason='non-UTF-8 path bytes require POSIX')
@pytest.mark.parametrize('use_dir_fd', [False, True])
def test_listing_pages_workspace_with_non_utf8_path(monkeypatch, tmp_path, use_dir_fd):
    if use_dir_fd and not workspace._DIR_FD_OK:
        pytest.skip('anchored directory enumeration unavailable')
    root = tmp_path / os.fsdecode(b'workspace-\xff')
    root.mkdir()
    _make_files(root, 201)
    monkeypatch.setattr(workspace, '_DIR_FD_OK', use_dir_fd)
    monkeypatch.setattr(routes, 'get_session', lambda _sid: SimpleNamespace(session_id='s', workspace=str(root)))
    monkeypatch.setattr(routes, 'resolve_implicit_workspace_with_recovery', lambda *_args, **_kwargs: (root, False))
    monkeypatch.setattr(routes, 'j', lambda _handler, payload, **_kwargs: payload)
    monkeypatch.setattr(routes, 'bad', lambda _handler, message, status=400: {'error': message, 'status': status})

    first = routes._handle_list_dir(object(), urlparse('/api/list?session_id=s&path=.'))
    assert len(first['entries']) == 200 and first['has_more']
    second = routes._handle_list_dir(object(), urlparse('/api/list?' + urlencode({'session_id': 's', 'path': '.', 'cursor': first['cursor']})))
    assert [entry['name'] for entry in second['entries']] == ['entry-200.txt']
    assert second['cursor'] is None and not second['has_more']
