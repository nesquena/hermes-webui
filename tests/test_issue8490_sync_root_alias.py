"""HTTP-level regression for the #8490 sync path (2026-11-23 review).

The 2026-11-23 maintainer review noted that the non-streaming ``/api/chat``
path still resolved a chat with no ``profile`` to the REQUEST's cookie
profile, while its own comment claimed it resolved "the same way the
streaming worker does". Under a ROOT ALIAS cookie (``default``, or a renamed
root) the sync path therefore bound the turn to that alias, and the two
execution paths disagreed about who owns a legacy chat.

This file drives the REAL request path — the cookie is parsed by the REAL
``get_profile_cookie()``, applied to the request thread's profile TLS by the
REAL ``set_request_profile()``, and the sync handler resolves the turn
profile from that state — and asserts the turn binds the ROOT identity.

Not covered here: the streaming path (see
``tests/test_issue8490_legacy_root_chat_worker.py``) and the HTTP session
visibility guard, which is an independent layer that already cross-matches
the root alias through ``_profiles_match``.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from tests.test_issue8452_docker_session_profile import (
    _session_context,
    _sync_sentinel,
)


def _drive_sync_chat_with_cookie(
    monkeypatch, tmp_path, agent_cls, *, profile, cookie_value, session_id,
):
    """Drive ``POST /api/chat`` the way server.py does for a request.

    server.py reads the profile cookie, calls ``set_request_profile()`` (which
    sets the REQUEST THREAD's profile TLS) and only then routes to the
    handler. This reproduces that sequence exactly, so the handler resolves
    its profile from the same state a real request would.
    """
    import sys

    import api.config as config
    import api.models as models
    import api.profiles as profiles
    import api.routes as routes
    from api.helpers import get_profile_cookie, get_profile_cookie_name

    state_dir = tmp_path / "state"
    session_dir = state_dir / "sessions"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(routes, "get_session", models.get_session)
    monkeypatch.setattr(routes, "title_from", models.title_from)
    monkeypatch.setattr(config, "get_config", lambda: {"model": "test-model", "provider": "test-provider"})
    monkeypatch.setattr(routes, "get_config", lambda: {"model": "test-model", "provider": "test-provider"})
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda value, **_kw: tmp_path)
    monkeypatch.setattr(routes, "load_settings", lambda: {})
    monkeypatch.setattr(routes, "_resolve_cli_toolsets", lambda: [])

    session = models.Session(
        session_id=session_id,
        workspace=str(tmp_path),
        messages=[],
        context_messages=[],
        model="test-model",
        model_provider="test-provider",
        profile=profile,
    )
    session.save(touch_updated_at=False)
    monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=agent_cls))

    cookie_name = get_profile_cookie_name()

    class Handler:
        def __init__(self):
            self.headers = {"Cookie": f"{cookie_name}={cookie_value}"}
            self.status = None
            self.wfile = SimpleNamespace(write=lambda _body: None)

        def send_response(self, status):
            self.status = status

        def send_header(self, _name, _value):
            return None

        def end_headers(self):
            return None

    handler = Handler()

    # The REAL cookie parse + the REAL per-request profile TLS, exactly as
    # server.py's do_POST does before routing.
    resolved_cookie = get_profile_cookie(handler)
    assert resolved_cookie == cookie_value, (
        "the test's cookie did not survive the real cookie parser; the "
        f"observation seam did not fire (parsed {resolved_cookie!r})"
    )
    profiles.set_request_profile(resolved_cookie)
    import api.streaming as _st
    _real_res = _st._resolve_turn_profile_name
    def _dbg_res(sess):
        r = _real_res(sess)
        print("DIAG resolve_turn_profile_name ->", repr(r))
        return r
    _st._resolve_turn_profile_name = _dbg_res
    _real_set = _st._set_turn_session_identity
    def _dbg_set(sid, workspace="", profile_name=None):
        print("DIAG set_turn_session_identity profile_name =", repr(profile_name))
        return _real_set(sid, workspace=workspace, profile_name=profile_name)
    _st._set_turn_session_identity = _dbg_set
    try:
        routes._handle_chat_sync(
            handler,
            {"session_id": session.session_id, "message": "hello", "workspace": str(tmp_path)},
        )
    finally:
        profiles.clear_request_profile()
    return handler


@pytest.mark.parametrize("root_alias", ["default", "renamed-root"])
def test_sync_chat_legacy_root_alias_cookie_binds_no_profile(
    monkeypatch, tmp_path, root_alias,
):
    """A legacy chat under a ROOT ALIAS cookie binds NO profile.

    The root profile's aliases ('default', or a renamed root) are the SAME
    home as a chat with no ``profile``. Binding the alias as the turn's
    identity made the sync path disagree with the streaming worker, which
    resolves such a chat to None (the root profile).
    """
    sc = _session_context(monkeypatch)
    monkeypatch.delenv("HERMES_SESSION_PROFILE", raising=False)

    observed: dict[str, object] = {}
    agent_cls = _sync_sentinel(observed)

    handler = _drive_sync_chat_with_cookie(
        monkeypatch, tmp_path, agent_cls,
        profile=None,          # the legacy chat: no profile stamped
        cookie_value=root_alias,
        session_id=f"f8490legacy-{root_alias}",
    )

    assert handler.status == 200
    assert observed["ctx_profile"] == "", (
        "a legacy chat under a root-alias cookie must bind the ROOT identity "
        "(no profile), not the cookie's alias; observed "
        f"{observed.get('ctx_profile')!r}"
    )
    assert observed["resolved_profile"] == "", (
        "get_session_env() must resolve the root identity for a legacy chat; "
        f"observed {observed.get('resolved_profile')!r}"
    )
    assert observed["env_profile"] is None, (
        "a legacy chat must not publish any profile into the process env; "
        f"observed {observed.get('env_profile')!r}"
    )
    # Nothing leaked after the turn.
    assert sc._SESSION_PROFILE.get() is sc._UNSET
    assert os.environ.get("HERMES_SESSION_PROFILE") is None


def test_sync_chat_named_profile_still_binds_its_own_profile(
    monkeypatch, tmp_path,
):
    """The fix must not disturb a NAMED chat.

    A chat whose own record carries a profile keeps that profile, whatever
    the request's cookie says — the session's own record is the owner.
    """
    sc = _session_context(monkeypatch)
    monkeypatch.delenv("HERMES_SESSION_PROFILE", raising=False)

    observed: dict[str, object] = {}
    agent_cls = _sync_sentinel(observed)

    handler = _drive_sync_chat_with_cookie(
        monkeypatch, tmp_path, agent_cls,
        profile="work",
        cookie_value="default",
        session_id="f8490named-work",
    )

    assert handler.status == 200
    assert observed["ctx_profile"] == "work", (
        "a named chat must keep its own profile; observed "
        f"{observed.get('ctx_profile')!r}"
    )
    assert observed["resolved_profile"] == "work"
    assert observed["env_profile"] == "work"
    assert sc._SESSION_PROFILE.get() is sc._UNSET
    assert os.environ.get("HERMES_SESSION_PROFILE") is None
