"""#9540 regression: the session's owning profile is the profile whose config
file the server process itself loaded, and its file opts out of background
completion notifications.

``display.background_process_notifications`` is read for the profile that OWNS
the completed job's session: its own config file, with ``${VAR}`` resolved
under that profile's own ``.env`` binding. That has to hold for the
process-active profile too, not only for other named profiles: its in-memory
view is process-bound, so a reference resolved there can follow the server's
environment instead of the owner's ``.env``.

Each case drives the real completion consumer (``_process_one``) against real
on-disk session metadata, real config files and the real profile ``.env``
reader. The opt-out cases must not start a wake; the control (the owner's
``.env`` says on while the process environment says off) must.
"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict

import pytest

from tests._wakeup_helpers import FakeProcessRegistry, install_fake_registry

OWNER = "review9540"


@pytest.mark.parametrize(
    "file_value, owner_env, process_env, expect_wake",
    [
        ("'off'", "BG_NOTIFICATIONS=on", "on", False),
        ("${BG_NOTIFICATIONS}", "BG_NOTIFICATIONS=off", "on", False),
        ("${BG_NOTIFICATIONS}", "BG_NOTIFICATIONS=on", "off", True),
    ],
    ids=["literal-off", "owner-env-off-process-on", "control-owner-env-on-process-off"],
)
def test_process_active_owner_reads_its_own_file_and_env(
    tmp_path, monkeypatch, file_value, owner_env, process_env, expect_wake
):
    from api import background_process as bp
    from api import config as cfg
    from api import models, profiles, streaming

    root = tmp_path / "root-home"
    owner = root / "profiles" / OWNER
    sessions = root / "sessions"
    for directory in (root, owner, sessions):
        directory.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text(
        "display:\n  background_process_notifications: 'on'\n", encoding="utf-8"
    )
    (owner / ".env").write_text(owner_env + "\n", encoding="utf-8")
    (owner / "config.yaml").write_text(
        "display:\n  background_process_notifications: " + file_value + "\n",
        encoding="utf-8",
    )

    # The owner IS the process-active profile, and the server's environment
    # disagrees with the owner's .env.
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_BASE_HOME", str(root))
    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.setenv("BG_NOTIFICATIONS", process_env)
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root)
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(root))
    monkeypatch.setattr(profiles, "_active_profile", OWNER)
    monkeypatch.setattr(profiles, "_tls", threading.local())
    profiles.clear_request_profile()
    cache: dict = {}
    monkeypatch.setattr(cfg, "_cfg_cache", cache)
    monkeypatch.setattr(cfg, "cfg", cache)
    monkeypatch.setattr(cfg, "_cfg_path", None)
    monkeypatch.setattr(cfg, "_cfg_mtime", 0.0)
    monkeypatch.setattr(cfg, "_cfg_fingerprint", None)
    monkeypatch.setattr(cfg, "_yaml_file_cache", {})

    session_cache: OrderedDict = OrderedDict()
    for module in (cfg, models):
        monkeypatch.setattr(module, "SESSION_DIR", sessions)
        monkeypatch.setattr(module, "SESSION_INDEX_FILE", sessions / "_index.json")
        monkeypatch.setattr(module, "SESSIONS", session_cache)
    sid = "matching-owner-session-9540"
    key = "matching-owner-key-9540"
    pid = "matching-owner-process-9540"
    (sessions / f"{sid}.json").write_text(
        json.dumps(
            {
                "session_id": sid,
                "profile": OWNER,
                "title": "Process-active owner completion",
                "created_at": 1.0,
                "updated_at": 1.0,
                "messages": [],
                "tool_calls": [],
                "message_count": 0,
            }
        ),
        encoding="utf-8",
    )
    for name, value in {
        "PROCESS_SESSION_INDEX": {key: sid},
        "BG_TASK_COMPLETE_EVENTS_SEEN": {},
        "PENDING_BG_TASK_COMPLETIONS": set(),
        "DEFERRED_PROCESS_WAKEUPS": {},
        "ACTIVE_RUNS": {},
        "STREAMS": {},
        "STREAM_SESSION_OWNERS": {},
    }.items():
        monkeypatch.setattr(cfg, name, value)
        if hasattr(streaming, name):
            monkeypatch.setattr(streaming, name, value)
    monkeypatch.setattr(cfg, "LAST_RUN_FINISHED_AT", 0.0)
    for name in ("_LAST_EMIT_TS", "_PENDING_EMIT_PAYLOADS", "_PENDING_EMIT_TIMERS"):
        monkeypatch.setattr(bp, name, {})
    registry = FakeProcessRegistry()
    registry.register(pid, key)
    install_fake_registry(monkeypatch, registry)
    wakeups = []
    monkeypatch.setattr(bp, "_emit_to_session_streams", lambda *a, **k: 1)
    monkeypatch.setattr(
        bp, "_start_server_side_wakeup_turn", lambda *a, **k: wakeups.append((a, k))
    )

    # The seam: the owning profile's file is the file the process loaded.
    assert profiles.get_hermes_home_for_profile(OWNER) == owner
    assert cfg._get_config_path() == owner / "config.yaml"
    assert cfg.isolated_profile_config_path(owner) == owner / "config.yaml"
    loaded = models.get_session(sid, metadata_only=True)
    assert loaded is not None and loaded.profile == OWNER
    assert not bp._session_has_active_turn(sid)
    assert bp._background_notifications_off(sid) is (not expect_wake)

    try:
        bp._process_one(
            {
                "type": "completion",
                "session_id": pid,
                "session_key": key,
                "origin_ui_session_id": sid,
                "command": "matching-owner-job",
                "exit_code": 0,
                "output": "matching-owner-result",
                "completed_at": time.time(),
            }
        )
    finally:
        for timer in list(bp._PENDING_EMIT_TIMERS.values()):
            timer.cancel()
            timer.join(timeout=2)

    assert registry.is_completion_consumed(pid)
    if expect_wake:
        assert len(wakeups) == 1, "an owner whose own .env says on must still wake"
        assert sid in cfg.PENDING_BG_TASK_COMPLETIONS
    else:
        assert not wakeups, "the owning profile opted out; no completion wake is allowed"
        assert sid not in cfg.PENDING_BG_TASK_COMPLETIONS
