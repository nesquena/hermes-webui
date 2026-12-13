"""#9540 regression: a still-running process's heartbeat is not a completion.

With ``display.background_process_notifications: off`` the next-turn drain
suppresses the agent wake and emits the completion card itself (the display
half). That card must only ever describe a COMPLETED process: a ``heartbeat``
event (the native producer's "still running, here is new output" notice) must
not be projected into a completion card, with the setting on or off.

The case runs the real next-turn consumer (``_drain_webui_process_notifications``)
against real on-disk session metadata and a real root-profile config file, with
a heartbeat shaped like the native producer's. Master has no notifications gate
and never cards a heartbeat, so the case holds there too.
"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict

import pytest

from tests._wakeup_helpers import FakeProcessRegistry, install_fake_registry


@pytest.mark.parametrize("preference", ["off", "on"])
def test_next_turn_drain_never_cards_a_running_process_heartbeat(
    tmp_path, monkeypatch, preference
):
    from api import background_process as bp
    from api import config as cfg
    from api import models, profiles, streaming

    root = tmp_path / "root-home"
    sessions = root / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text(
        f"display:\n  background_process_notifications: '{preference}'\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_BASE_HOME", str(root))
    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root)
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(root))
    monkeypatch.setattr(profiles, "_active_profile", "default")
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
    sid = "heartbeat-owner-session-9540"
    key = "heartbeat-owner-key-9540"
    pid = "heartbeat-process-9540"
    (sessions / f"{sid}.json").write_text(
        json.dumps(
            {
                "session_id": sid,
                "profile": "default",
                "title": "Long-running job",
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
    for name in ("_LAST_EMIT_TS", "_PENDING_EMIT_PAYLOADS", "_PENDING_EMIT_TIMERS"):
        monkeypatch.setattr(bp, name, {})

    registry = FakeProcessRegistry()
    registry.register(pid, key)
    install_fake_registry(monkeypatch, registry)

    cards = []
    frames = []
    monkeypatch.setattr(
        bp,
        "_emit_bg_task_complete_events_coalesced",
        lambda session_id, payload: cards.append((session_id, payload)) or 1,
    )
    monkeypatch.setattr(
        bp,
        "_emit_to_session_streams",
        lambda session_id, event, data: frames.append((session_id, event)) or 1,
    )

    started = time.time() - 120
    registry.completion_queue.put(
        {
            # Shape of the native producer's heartbeat: identity fields plus
            # the output since the last tick. The process has not exited.
            "event_id": "hb-9540-1",
            "type": "heartbeat",
            "session_id": pid,
            "session_key": key,
            "origin_ui_session_id": sid,
            "command": "long-running-job",
            "seq": 1,
            "interval": 60,
            "elapsed": 120,
            "output": "still working\n",
            "omitted": 0,
            "started_at": started,
        }
    )

    try:
        out = streaming._drain_webui_process_notifications(sid)
    finally:
        for timer in list(bp._PENDING_EMIT_TIMERS.values()):
            timer.cancel()
            timer.join(timeout=2)

    assert out == [], "a heartbeat is not a completion notification"
    assert cards == [], "a running process's heartbeat must not become a completion card"
    assert frames == [], "no completion frame may reach the session streams for a heartbeat"
