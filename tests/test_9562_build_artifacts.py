"""Generated wheel build files must not break the handoff ownership guard."""

import pytest

from tests import test_8529_direct_launch_managed_relaunch as handoff_test


def _write_reader(root, relative):
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(handoff_test.HANDOFF, encoding="utf-8")


def test_root_build_artifacts_do_not_count_as_live_readers(tmp_path, monkeypatch):
    _write_reader(tmp_path, "managed_agent_startup.py")
    _write_reader(tmp_path, "build/lib/managed_agent_startup.py")
    _write_reader(tmp_path, "dist/managed_agent_startup.py")
    monkeypatch.setattr(handoff_test, "WEBUI_ROOT", tmp_path)

    handoff_test.test_relaunch_handoff_is_private_to_managed_agent_startup()


def test_build_named_source_directory_is_still_checked(tmp_path, monkeypatch):
    _write_reader(tmp_path, "managed_agent_startup.py")
    _write_reader(tmp_path, "api/build/unexpected_reader.py")
    monkeypatch.setattr(handoff_test, "WEBUI_ROOT", tmp_path)

    with pytest.raises(AssertionError, match="api/build/unexpected_reader.py"):
        handoff_test.test_relaunch_handoff_is_private_to_managed_agent_startup()
