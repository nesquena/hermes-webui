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


@pytest.mark.parametrize('use_dir_fd', [False, True])
@pytest.mark.parametrize('case', ['rank', 'case-ties'])
def test_page_boundary_preserves_order(monkeypatch, tmp_path, use_dir_fd, case):
    if use_dir_fd and not workspace._DIR_FD_OK:
        pytest.skip('anchored directory enumeration unavailable')
    monkeypatch.setattr(workspace, '_DIR_FD_OK', use_dir_fd)
    if case == 'rank':
        root = tmp_path / 'workspace'
        root.mkdir()
        external = tmp_path / 'outside.txt'
        external.write_text('x', encoding='utf-8')
        try:
            for index in range(199):
                (root / f'link-{index:03d}').symlink_to(external)
        except (OSError, NotImplementedError):
            pytest.skip('symlink creation unavailable')
        (root / 'folder').mkdir()
        (root / 'only-file.txt').write_text('x', encoding='utf-8')
        first = workspace.list_dir_page(root)
        second = workspace.list_dir_page(root, cursor=first['cursor'])
        assert len(first['entries'] + second['entries']) == 201
        assert first['entries'][-1]['name'] == 'folder'
        assert second['entries'][0]['name'] == 'only-file.txt'
        assert second['entries'][0]['workspace_sort_rank'] == 2
    else:
        _make_files(tmp_path, 199, prefix='0-')
        (tmp_path / 'A.txt').write_text('a')
        (tmp_path / 'a.txt').write_text('a')
        if (tmp_path / 'A.txt').samefile(tmp_path / 'a.txt'):
            pytest.skip('case-insensitive filesystem')
        try:
            (tmp_path / 'broken').symlink_to(tmp_path / 'missing')
        except (OSError, NotImplementedError):
            pytest.skip('symlink creation unavailable')
        first = workspace.list_dir_page(tmp_path)
        second = workspace.list_dir_page(tmp_path, cursor=first['cursor'])
        assert first['entries'][-1]['name'] == 'A.txt'
        assert [entry['name'] for entry in second['entries']] == ['a.txt']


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


def test_escape_list_route_passes_cursor_and_returns_page_metadata(monkeypatch, tmp_path):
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


def test_list_route_rejects_bad_cursor(monkeypatch, tmp_path):
    session = SimpleNamespace(session_id='s', workspace=str(tmp_path))
    monkeypatch.setattr(routes, 'get_session', lambda _sid: session)
    monkeypatch.setattr(routes, 'resolve_implicit_workspace_with_recovery', lambda *_args, **_kwargs: (tmp_path, False))
    monkeypatch.setattr(routes, 'bad', lambda _handler, message, status=400: (status, message))
    assert routes._handle_list_dir(object(), urlparse('/api/list?session_id=s&cursor=garbage'))[0] == 400


@pytest.mark.parametrize('use_dir_fd', [False, True])
@pytest.mark.parametrize('non_utf8', [False, True])
def test_listing_page_boundaries_with_workspace_paths(monkeypatch, tmp_path, use_dir_fd, non_utf8):
    if use_dir_fd and not workspace._DIR_FD_OK:
        pytest.skip('anchored directory enumeration unavailable')
    if non_utf8 and os.name != 'posix':
        pytest.skip('non-UTF-8 path bytes require POSIX')
    root = tmp_path / (os.fsdecode(b'workspace-\xff') if non_utf8 else 'workspace')
    root.mkdir()
    _make_files(root, 200)
    monkeypatch.setattr(workspace, '_DIR_FD_OK', use_dir_fd)
    exact = workspace.list_dir_page(root)
    assert len(exact['entries']) == 200 and not exact['has_more'] and exact['cursor'] is None
    (root / 'entry-200.txt').write_text('x', encoding='utf-8')
    first = workspace.list_dir_page(root)
    assert len(first['entries']) == 200 and first['has_more']
    second = workspace.list_dir_page(root, cursor=first['cursor'])
    assert [entry['name'] for entry in second['entries']] == ['entry-200.txt']
    assert second['cursor'] is None and not second['has_more']
