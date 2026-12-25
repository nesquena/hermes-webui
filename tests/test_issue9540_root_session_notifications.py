"""#9540 regression: a root-owned session keeps its completion wake when the
process-active (ambient) profile is a named profile that opted out.

``display.background_process_notifications`` is read for the profile that OWNS
the completed job's session. A session row whose ``profile`` is empty is a
legacy root-profile row (``api.profiles._profiles_match`` treats ``None`` as
``'default'``), not an unknown owner: it must read the root profile's config,
exactly like an explicit ``'default'`` row. Only a session that cannot be read
at all falls back to the ambient profile.

The case runs the real completion consumer (``_process_one``) against real
on-disk session metadata and real config files, so it holds on master (which
has no notifications gate and always wakes) and on any gate that resolves the
owner correctly.
"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict

import pytest

from tests._wakeup_helpers import FakeProcessRegistry, install_fake_registry


@pytest.mark.parametrize(
    "row_profile", [None, "default"], ids=["legacy-root-row", "explicit-root-row"]
)
def test_root_session_completion_wakes_despite_named_ambient_opt_out(
    tmp_path, monkeypatch, row_profile
):
    from api import background_process as bp
    from api import config as cfg
    from api import models, profiles, streaming

    root = tmp_path / "root-home"
    named = root / "profiles" / "other"
    sessions = root / "sessions"
    for directory in (root, named, sessions):
        directory.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text(
        "display:\n  background_process_notifications: 'on'\n", encoding="utf-8"
    )
    (named / "config.yaml").write_text(
        "display:\n  background_process_notifications: 'off'\n", encoding="utf-8"
    )

    # Root home on disk; the process-active profile is the named one.
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_BASE_HOME", str(root))
    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root)
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(root))
    monkeypatch.setattr(profiles, "_active_profile", "other")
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
    sid = "root-owned-session-9540"
    key = "root-owned-key-9540"
    pid = "root-owned-process-9540"
    (sessions / f"{sid}.json").write_text(
        json.dumps(
            {
                "session_id": sid,
                "profile": row_profile,
                "title": "Root-owned completion",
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

    # The seam this case depends on: the row is root-owned, the root home is the
    # root config, and the ambient resolver points at the named opt-out.
    assert profiles._profiles_match(row_profile, "default") is True
    assert profiles.get_hermes_home_for_profile("default") == root
    assert cfg._get_config_path() == named / "config.yaml"
    loaded = models.get_session(sid, metadata_only=True)
    assert loaded is not None and loaded.profile == row_profile
    assert not bp._session_has_active_turn(sid)

    try:
        bp._process_one(
            {
                "type": "completion",
                "session_id": pid,
                "session_key": key,
                "origin_ui_session_id": sid,
                "command": "root-owned-job",
                "exit_code": 0,
                "output": "root-owned-result",
                "completed_at": time.time(),
            }
        )
    finally:
        for timer in list(bp._PENDING_EMIT_TIMERS.values()):
            timer.cancel()
            timer.join(timeout=2)

    assert len(wakeups) == 1, "a root-owned completion must wake its session"
    assert sid in cfg.PENDING_BG_TASK_COMPLETIONS
    assert registry.is_completion_consumed(pid)
