"""Tests for issue #9342: non-lexical config path comparisons against _cfg_path."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from api import config


def test_same_config_file_handles_none_and_distinct_files(tmp_path: Path) -> None:
    cfg_a = tmp_path / "a.yaml"
    cfg_b = tmp_path / "b.yaml"
    cfg_a.write_text("model: {}\n", encoding="utf-8")
    cfg_b.write_text("model: {}\n", encoding="utf-8")

    assert config._same_config_file(None, cfg_a) is False
    assert config._same_config_file(cfg_a, None) is False
    assert config._same_config_file(None, None) is False
    assert config._same_config_file(cfg_a, cfg_a) is True
    assert config._same_config_file(cfg_a, cfg_b) is False


def test_same_config_file_handles_relative_and_dotdot_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("model: {}\n", encoding="utf-8")

    monkeypatch.chdir(nested)
    rel_path = Path("..") / "config.yaml"
    dotdot_abs = nested / ".." / "config.yaml"

    assert config._same_config_file(cfg_file, rel_path) is True
    assert config._same_config_file(cfg_file, dotdot_abs) is True
    assert config._same_config_file(rel_path, dotdot_abs) is True


def test_same_config_file_handles_nonexistent_paths_via_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    missing_abs = tmp_path / "future-config.yaml"

    monkeypatch.chdir(nested)
    missing_rel = Path("..") / "future-config.yaml"

    assert config._same_config_file(missing_abs, missing_rel) is True


def test_same_config_file_handles_symlinked_path(tmp_path: Path) -> None:
    target = tmp_path / "real-config.yaml"
    target.write_text("model: {}\n", encoding="utf-8")
    link = tmp_path / "link-config.yaml"
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"Symlinks not permitted in this environment: {exc}")

    assert config._same_config_file(target, link) is True
    assert config._same_config_file(link, target) is True


def test_relative_hermes_config_path_does_not_trigger_spurious_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nested = tmp_path / "sub"
    nested.mkdir()
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("model:\n  default: test-model\n", encoding="utf-8")

    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_file))
    config.reload_config()

    monkeypatch.chdir(nested)
    monkeypatch.setenv("HERMES_CONFIG_PATH", os.path.join("..", "config.yaml"))

    with patch.object(config, "_refresh_config_cache", wraps=config._refresh_config_cache) as spy:
        loaded = config.get_config()
        snap = config.get_config_snapshot()
        config.reload_config_if_stale()

    assert spy.call_count == 0
    assert loaded.get("model", {}).get("default") == "test-model"
    assert snap.get("model", {}).get("default") == "test-model"


def test_symlinked_hermes_config_path_does_not_trigger_spurious_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("model:\n  default: symlink-model\n", encoding="utf-8")
    link = tmp_path / "symlink-config.yaml"
    try:
        link.symlink_to(cfg_file)
    except OSError as exc:
        pytest.skip(f"Symlinks not permitted in this environment: {exc}")

    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_file))
    config.reload_config()

    monkeypatch.setenv("HERMES_CONFIG_PATH", str(link))

    with patch.object(config, "_refresh_config_cache", wraps=config._refresh_config_cache) as spy:
        loaded = config.get_config()
        snap = config.get_config_snapshot()
        config.reload_config_if_stale()

    assert spy.call_count == 0
    assert loaded.get("model", {}).get("default") == "symlink-model"
    assert snap.get("model", {}).get("default") == "symlink-model"


def test_retargeted_symlink_plus_direct_path_invalidates_cache_with_same_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_a = tmp_path / "a.yaml"
    cfg_b = tmp_path / "b.yaml"
    cfg_a.write_text("model:\n  default: model-a\n", encoding="utf-8")
    cfg_b.write_text("model:\n  default: model-b\n", encoding="utf-8")
    shared_mtime = cfg_a.stat().st_mtime
    os.utime(cfg_b, (shared_mtime, shared_mtime))

    active_link = tmp_path / "active.yaml"
    try:
        active_link.symlink_to(cfg_a)
    except OSError as exc:
        pytest.skip(f"Symlinks not permitted in this environment: {exc}")

    monkeypatch.setenv("HERMES_CONFIG_PATH", str(active_link))
    config.reload_config()
    assert config.get_config().get("model", {}).get("default") == "model-a"

    active_link.unlink()
    active_link.symlink_to(cfg_b)
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_b))

    loaded = config.get_config()
    snap = config.get_config_snapshot()
    assert loaded.get("model", {}).get("default") == "model-b"
    assert snap.get("model", {}).get("default") == "model-b"


def test_retargeted_symlink_same_spelling_invalidates_cache_with_same_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_a = tmp_path / "a.yaml"
    cfg_b = tmp_path / "b.yaml"
    cfg_a.write_text("model:\n  default: model-a\n", encoding="utf-8")
    cfg_b.write_text("model:\n  default: model-b\n", encoding="utf-8")
    shared_mtime_ns = cfg_a.stat().st_mtime_ns
    os.utime(cfg_b, ns=(shared_mtime_ns, shared_mtime_ns))

    active_link = tmp_path / "active.yaml"
    try:
        active_link.symlink_to(cfg_a)
    except OSError as exc:
        pytest.skip(f"Symlinks not permitted in this environment: {exc}")

    monkeypatch.setenv("HERMES_CONFIG_PATH", str(active_link))
    config.reload_config()
    assert config.get_config().get("model", {}).get("default") == "model-a"

    active_link.unlink()
    active_link.symlink_to(cfg_b)

    assert config.get_config().get("model", {}).get("default") == "model-b"


def test_cyclic_symlink_or_runtime_error_returns_false_without_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_a = tmp_path / "a.yaml"
    cfg_b = tmp_path / "b.yaml"

    def _raise_loop(self: Path, strict: bool = False) -> Path:
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(Path, "resolve", _raise_loop)
    assert config._config_file_identity(cfg_a) is None
    assert config._same_config_file(cfg_a, cfg_b) is False


def test_models_cache_invalidation_only_on_same_file_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nested = tmp_path / "sub"
    nested.mkdir()
    cfg_a = tmp_path / "a.yaml"
    cfg_b = tmp_path / "b.yaml"
    cfg_a.write_text("model:\n  default: model-a\n", encoding="utf-8")
    cfg_b.write_text("model:\n  default: model-b\n", encoding="utf-8")

    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_a))
    config.reload_config()

    monkeypatch.chdir(nested)
    with patch.object(config, "_delete_models_cache_on_disk") as delete_spy:
        # Reloading the same file through a relative alias should still bust the models cache.
        monkeypatch.setenv("HERMES_CONFIG_PATH", os.path.join("..", "a.yaml"))
        config.reload_config()
        assert delete_spy.call_count == 1

        # Switching to a different config file should NOT bust the models disk cache.
        monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_b))
        config.reload_config()
        assert delete_spy.call_count == 1


def test_atomic_replacement_same_target_preserves_in_memory_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("model:\n  default: disk-a\n", encoding="utf-8")
    initial_mtime = cfg_file.stat().st_mtime

    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_file))
    config.reload_config()
    loaded = config.get_config()
    assert loaded.get("model", {}).get("default") == "disk-a"

    loaded["model"]["default"] = "runtime-override"
    assert config._cfg_has_in_memory_overrides() is True

    tmp_replacement = tmp_path / "config.yaml.tmp"
    tmp_replacement.write_text("model:\n  default: disk-b-replacement\n", encoding="utf-8")
    os.utime(tmp_replacement, (initial_mtime + 10, initial_mtime + 10))
    os.replace(tmp_replacement, cfg_file)

    assert config.get_config().get("model", {}).get("default") == "runtime-override"
    assert config.get_config_snapshot().get("model", {}).get("default") == "runtime-override"


def test_in_place_edit_same_target_preserves_in_memory_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("model:\n  default: disk-a\n", encoding="utf-8")
    initial_mtime = cfg_file.stat().st_mtime

    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_file))
    config.reload_config()
    loaded = config.get_config()
    loaded["model"]["default"] = "runtime-override"
    assert config._cfg_has_in_memory_overrides() is True

    cfg_file.write_text("model:\n  default: disk-b-inplace\n", encoding="utf-8")
    os.utime(cfg_file, (initial_mtime + 10, initial_mtime + 10))

    assert config.get_config().get("model", {}).get("default") == "runtime-override"
    assert config.get_config_snapshot().get("model", {}).get("default") == "runtime-override"


def test_true_config_switch_discards_in_memory_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_a = tmp_path / "a.yaml"
    cfg_b = tmp_path / "b.yaml"
    cfg_a.write_text("model:\n  default: disk-a\n", encoding="utf-8")
    cfg_b.write_text("model:\n  default: disk-b\n", encoding="utf-8")

    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_a))
    config.reload_config()
    loaded = config.get_config()
    loaded["model"]["default"] = "runtime-override"
    assert config._cfg_has_in_memory_overrides() is True

    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_b))
    assert config.get_config().get("model", {}).get("default") == "disk-b"
    assert config.get_config_snapshot().get("model", {}).get("default") == "disk-b"


def test_atomic_replacement_same_target_reloads_without_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("model:\n  default: disk-a\n", encoding="utf-8")
    initial_mtime_ns = cfg_file.stat().st_mtime_ns

    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_file))
    config.reload_config()
    assert config.get_config().get("model", {}).get("default") == "disk-a"

    # Equal-length payload and identical st_mtime_ns ensure _load_yaml_config_file_raw()
    # invalidates on file identity (st_dev, st_ino) rather than returning stale YAML.
    tmp_replacement = tmp_path / "config.yaml.tmp"
    tmp_replacement.write_text("model:\n  default: disk-b\n", encoding="utf-8")
    os.utime(tmp_replacement, ns=(initial_mtime_ns, initial_mtime_ns))
    os.replace(tmp_replacement, cfg_file)

    assert config.get_config().get("model", {}).get("default") == "disk-b"
    assert config.get_config_snapshot().get("model", {}).get("default") == "disk-b"


def test_hardlink_alias_then_atomic_replacement_preserves_in_memory_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_a = tmp_path / "a.yaml"
    cfg_b = tmp_path / "b.yaml"
    cfg_a.write_text("model:\n  default: disk-a\n", encoding="utf-8")
    initial_mtime = cfg_a.stat().st_mtime
    os.link(cfg_a, cfg_b)

    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_a))
    config.reload_config()
    assert config.get_config().get("model", {}).get("default") == "disk-a"

    # Select hardlink alias B and read through it (no reload expected).
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_b))
    with patch.object(config, "_refresh_config_cache", wraps=config._refresh_config_cache) as spy:
        loaded = config.get_config()
    assert spy.call_count == 0
    assert loaded.get("model", {}).get("default") == "disk-a"

    # Mutate in-memory override only after B is selected, then atomically replace B.
    loaded["model"]["default"] = "runtime-override"
    assert config._cfg_has_in_memory_overrides() is True

    tmp_replacement = tmp_path / "b.yaml.tmp"
    tmp_replacement.write_text("model:\n  default: disk-b-replacement\n", encoding="utf-8")
    os.utime(tmp_replacement, (initial_mtime + 10, initial_mtime + 10))
    os.replace(tmp_replacement, cfg_b)

    assert config.get_config().get("model", {}).get("default") == "runtime-override"
    assert config.get_config_snapshot().get("model", {}).get("default") == "runtime-override"

    # Control: switching to a genuinely distinct file C still discards the override.
    cfg_c = tmp_path / "c.yaml"
    cfg_c.write_text("model:\n  default: disk-c\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_c))
    assert config.get_config().get("model", {}).get("default") == "disk-c"


def test_concurrent_refresh_isolates_accepted_alias_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adding an accepted alias to an older snapshot must not leak into a newer load."""
    cfg_a = tmp_path / "a.yaml"
    cfg_b = tmp_path / "b.yaml"
    cfg_c = tmp_path / "c.yaml"
    cfg_a.write_text("model:\n  default: disk-a\n", encoding="utf-8")
    cfg_c.write_text("model:\n  default: disk-c\n", encoding="utf-8")
    os.link(cfg_a, cfg_b)

    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_a))
    config.reload_config()

    entered_match = threading.Event()
    release_match = threading.Event()
    orig_same_target = config._same_config_target

    def _paused_same_target(a, b):
        res = orig_same_target(a, b)
        if res and not entered_match.is_set():
            entered_match.set()
            assert release_match.wait(timeout=5.0), "timed out waiting for concurrent reload"
        return res

    results: list[bool] = []
    errors: list[BaseException] = []

    def _reader() -> None:
        try:
            results.append(config._matches_cached_config_file(cfg_b))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    with patch.object(config, "_same_config_target", side_effect=_paused_same_target):
        t = threading.Thread(target=_reader)
        t.start()
        assert entered_match.wait(timeout=5.0), "reader did not reach _same_config_target"

        # Concurrently load unrelated config C (replaces _cfg_identity_state with a new tuple)
        # and set an in-memory override on C before the reader finishes adding B to its old set.
        monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_c))
        config.reload_config()
        loaded_c = config.get_config()
        loaded_c["model"]["default"] = "override-c"

        release_match.set()
        t.join(timeout=5.0)
        assert not t.is_alive()

    assert not errors
    assert results == [True]

    # The new _cfg_identity_state for C must NOT contain B in its accepted_targets,
    # so reading B must load disk-a instead of returning C's in-memory override.
    _, _, current_accepted = config._cfg_identity_state
    assert cfg_b.resolve() not in current_accepted
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(cfg_b))
    assert config.get_config().get("model", {}).get("default") == "disk-a"
