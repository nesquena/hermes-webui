"""#9540 regression: a KNOWN owner whose config cannot be read keeps its wake.

The off-gate reads ``display.background_process_notifications`` for the
profile that owns the completed job's session. When that read fails, the gate
fails open like master (which has no gate and always wakes). It must not fall
back to the process-wide config: there the owner's ``${VAR}`` resolves
against the server's environment, which can say ``off`` while the owner's own
``.env`` says on, and the owner's wake would be dropped.

Drives the real completion consumer (``_process_one``) against real on-disk
session metadata, config files and ``.env`` files. The only fault is a
``PermissionError`` from ``api.profiles.profile_env_binding`` for the owner's
home.
"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from pathlib import Path

from tests._wakeup_helpers import FakeProcessRegistry, install_fake_registry

OWNER = "review9540"


def test_known_owner_config_read_error_keeps_the_wake(tmp_path, monkeypatch):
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
    # The owner's own .env says on; the server's environment says off.
    (owner / ".env").write_text("BG_NOTIFICATIONS=on\n", encoding="utf-8")
    (owner / "config.yaml").write_text(
        "display:\n  background_process_notifications: ${BG_NOTIFICATIONS}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_BASE_HOME", str(root))
    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.setenv("BG_NOTIFICATIONS", "off")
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
    sid = "owner-read-error-session-9540"
    key = "owner-read-error-key-9540"
    pid = "owner-read-error-process-9540"
    (sessions / f"{sid}.json").write_text(
        json.dumps(
            {
                "session_id": sid,
                "profile": OWNER,
                "title": "Owner config read error completion",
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

    # Preconditions: the owner is known and is the process-active profile, so
    # the process-wide view of its file resolves ${BG_NOTIFICATIONS} to off.
    assert profiles.get_hermes_home_for_profile(OWNER) == owner
    assert cfg._get_config_path() == owner / "config.yaml"
    process_view = cfg.get_config_for_profile_home(owner, isolate_config_override=True)
    assert process_view["display"]["background_process_notifications"] == "off"
    loaded = models.get_session(sid, metadata_only=True)
    assert loaded is not None and loaded.profile == OWNER
    assert not bp._session_has_active_turn(sid)

    real_binding = profiles.profile_env_binding
    binding_failures = []

    def owner_binding_failure(home):
        if Path(home).resolve() == owner.resolve():
            binding_failures.append(str(home))
            raise PermissionError("owner .env unreadable")
        return real_binding(home)

    monkeypatch.setattr(profiles, "profile_env_binding", owner_binding_failure)

    try:
        bp._process_one(
            {
                "type": "completion",
                "session_id": pid,
                "session_key": key,
                "origin_ui_session_id": sid,
                "command": "owner-read-error-job",
                "exit_code": 0,
                "output": "owner-read-error-result",
                "completed_at": time.time(),
            }
        )
    finally:
        for timer in list(bp._PENDING_EMIT_TIMERS.values()):
            timer.cancel()
            timer.join(timeout=2)

    assert binding_failures, "the owner's config read must actually have failed"
    assert registry.is_completion_consumed(pid)
    assert len(wakeups) == 1, (
        "a known owner whose config cannot be read keeps its wake, like master"
    )
    assert sid in cfg.PENDING_BG_TASK_COMPLETIONS
