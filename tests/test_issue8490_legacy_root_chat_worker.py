"""Worker-level regression for the 2026-11-23 #8490 review suggestion.

The 2026-11-18 fix (b2e159df) made ``_resolve_turn_profile_name()`` return
``None`` for a legacy chat and made ``_run_agent_streaming`` call it instead
of ``get_active_profile_name()``. The test that shipped with that fix only
exercised the HELPER and the SOURCE TEXT of the worker:

    tests/test_issue8490_legacy_root_chat.py::test_legacy_root_session_resolves_no_profile_even_when_another_tab_is_active
    tests/test_issue8490_legacy_root_chat.py::test_streaming_turn_uses_the_session_owner_for_its_resolved_name

Neither one runs a turn. A later change could keep the helper intact and
restore the old process-wide fallback somewhere else inside the worker, and
every shipped test would stay green.

This file closes that gap: it drives the REAL streaming worker through the
existing ``_StreamingScene`` helper with a legacy (profile-less) chat while
another tab's named profile is active, and asserts on what the worker
actually binds, publishes and reads:

* the turn's bound identity stays ROOT (not the other tab's ``work``);
* the process-env mirror publishes nothing for this turn;
* the credential/connection scope is resolved with the turn's OWN profile
  (``None``), never the concurrent tab's;
* the compression continuation stamp does not inherit the other tab's profile.

Every assertion is made from inside the worker's own turn (the sentinel
Agent runs where the real Agent would run), so a fallback restored anywhere in
the worker changes the observed values.
"""

from __future__ import annotations

import importlib
import os

from tests.test_issue8452_docker_session_profile import (  # noqa: F401
    _install_mcp_discovery_stub,
    _session_context,
    _StreamingScene,
)


def _streaming():
    return importlib.import_module("api.streaming")


def test_legacy_chat_turn_binds_root_while_another_tab_is_active(
    monkeypatch, tmp_path,
):
    """A legacy chat runs as ROOT while another tab has ``work`` active.

    This is the WORKER-level version of the 2026-11-18 finding: the previous
    regression only called the helper, so a fallback restored inside the
    worker went unnoticed. Here the real ``_run_agent_streaming`` runs a
    legacy turn and the sentinel Agent observes the identity the worker
    actually bound.
    """
    sc = _session_context(monkeypatch)
    monkeypatch.delenv("HERMES_SESSION_PROFILE", raising=False)

    # Another tab has the named profile ``work`` active, process-wide. This is
    # the state the old fallback read (``get_active_profile_name()`` on the
    # worker thread cannot see the request thread's TLS, so it returned exactly
    # this process-wide value).
    import api.profiles as profiles

    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "work")
    monkeypatch.setattr(profiles, "_active_profile", "work", raising=False)

    scene = _StreamingScene(
        monkeypatch, tmp_path,
        profile=None,            # the legacy chat: no profile stamped
        active_profile_name="work",  # the other tab's active profile
        tag="legacy-root-worker",
    )

    scene.run()

    # The turn's own identity is ROOT. Not "work" — that belongs to the other
    # tab, and adopting it would run a root chat in another profile's Docker
    # container while its config still comes from the root home.
    assert scene.observed["ctx_profile"] == "", (
        "a legacy chat must bind the ROOT identity for the whole turn, never "
        f"the concurrent tab's profile; observed {scene.observed.get('ctx_profile')!r}"
    )
    assert scene.observed["resolved_profile"] == "", (
        "get_session_env() must resolve the root identity for a legacy chat; "
        f"observed {scene.observed.get('resolved_profile')!r}"
    )
    # The process-env mirror publishes NOTHING for a profile-less turn — it
    # never publishes the other tab's value.
    assert scene.observed["env_profile"] is None, (
        "a legacy chat must not publish any profile into the process env; "
        f"observed {scene.observed.get('env_profile')!r}"
    )
    # The thread env carries no profile either (an explicit "" would MASK the
    # process-env fallback in get_session_env).
    assert scene.observed["thread_env_profile"] is None, (
        "a legacy chat's thread env must omit HERMES_SESSION_PROFILE; "
        f"observed {scene.observed.get('thread_env_profile')!r}"
    )

    # Nothing leaked after the turn.
    assert sc._SESSION_PROFILE.get() is sc._UNSET
    assert os.environ.get("HERMES_SESSION_PROFILE") is None


def test_legacy_chat_turn_resolves_credentials_in_the_root_scope(
    monkeypatch, tmp_path,
):
    """The credential/connection scope must use the turn's OWN profile.

    ``profile_scope_for_detached_worker()`` is what applies a named profile's
    ``.env`` to the process env for the credential resolution — and a named
    profile's env carries the API key, the connection bundle and the
    compression stamp. A legacy chat must resolve all three in the ROOT
    scope; resolving them under the concurrent tab's ``work`` scope would
    hand the root chat the other profile's credential.
    """
    _session_context(monkeypatch)
    monkeypatch.delenv("HERMES_SESSION_PROFILE", raising=False)

    import api.profiles as profiles

    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "work")
    monkeypatch.setattr(profiles, "_active_profile", "work", raising=False)

    observed_scopes: list[object] = []
    real_scope = profiles.profile_scope_for_detached_worker

    def _recording_scope(profile_name, *args, **kwargs):
        observed_scopes.append(profile_name)
        return real_scope(profile_name, *args, **kwargs)

    monkeypatch.setattr(
        profiles, "profile_scope_for_detached_worker", _recording_scope,
    )

    scene = _StreamingScene(
        monkeypatch, tmp_path,
        profile=None,
        active_profile_name="work",
        tag="legacy-root-scope",
    )
    scene.run()

    assert observed_scopes, (
        "the worker never entered a profile scope for credential resolution — "
        "the observation seam did not fire, so this test proves nothing"
    )
    assert "work" not in observed_scopes, (
        "the legacy chat resolved its credential/connection scope under the "
        f"CONCURRENT tab's profile; observed scopes {observed_scopes!r}"
    )
    assert all(
        scope in (None, "") for scope in observed_scopes
    ), (
        "a legacy chat must resolve credentials in the ROOT scope only; "
        f"observed scopes {observed_scopes!r}"
    )


def test_legacy_chat_resolves_the_connection_bundle_in_the_root_scope(
    monkeypatch, tmp_path,
):
    """The CONNECTION bundle must be resolved for the turn's own profile.

    ``_resolve_runtime_connection_bundle()`` takes the resolved profile name
    and resolves the endpoint/credential pair under it. A legacy chat must
    pass ``None`` — resolving it under the concurrent tab's ``work`` would
    pair the root chat's config with the other profile's connection.
    """
    _session_context(monkeypatch)
    monkeypatch.delenv("HERMES_SESSION_PROFILE", raising=False)

    import api.profiles as profiles

    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "work")
    monkeypatch.setattr(profiles, "_active_profile", "work", raising=False)

    observed: list[object] = []
    streaming = _streaming()
    real_bundle = streaming._resolve_runtime_connection_bundle

    def _recording_bundle(*args, **kwargs):
        observed.append(kwargs.get("profile_name"))
        return real_bundle(*args, **kwargs)

    monkeypatch.setattr(
        streaming, "_resolve_runtime_connection_bundle", _recording_bundle,
    )

    scene = _StreamingScene(
        monkeypatch, tmp_path,
        profile=None,
        active_profile_name="work",
        tag="legacy-root-connection",
    )
    scene.run()

    assert observed, (
        "the worker never resolved a connection bundle — the observation "
        "seam did not fire, so this test proves nothing"
    )
    assert "work" not in observed, (
        "the legacy chat resolved its CONNECTION bundle under the concurrent "
        f"tab's profile; observed {observed!r}"
    )
    assert all(
        name in (None, "") for name in observed
    ), (
        "a legacy chat must resolve its connection bundle in the ROOT scope "
        f"only; observed {observed!r}"
    )


def test_legacy_chat_compression_stamp_does_not_inherit_the_other_profile(
    monkeypatch, tmp_path,
):
    """The compression continuation must not be stamped with another profile.

    When a turn compresses, the continuation session inherits the turn's
    profile so its memory writes land in the right home. A legacy chat's
    continuation must stay profile-less — stamping the concurrent tab's
    ``work`` would move the root chat's memory into the other profile.

    The stamp site is ``if not s.profile and _resolved_profile_name:
    s.profile = _resolved_profile_name`` in the compression-migration block.
    The sentinel Agent reports a ROTATED ``session_id``, which is what makes
    the worker enter that block, and the assertion reads the session's own
    ``profile`` attribute afterwards — the value that was actually written.
    """
    _session_context(monkeypatch)
    monkeypatch.delenv("HERMES_SESSION_PROFILE", raising=False)

    import api.profiles as profiles

    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "work")
    monkeypatch.setattr(profiles, "_active_profile", "work", raising=False)

    scene = _StreamingScene(
        monkeypatch, tmp_path,
        profile=None,
        active_profile_name="work",
        tag="legacy-root-stamp",
    )
    # Make the worker believe the turn compressed: the Agent reports a
    # rotated session id, which is the worker's compression signal.
    rotated_sid = f"{scene.session_id}-continued"

    class _RotatedAgent(scene.agent_cls):
        session_id = rotated_sid

    scene.agent_cls = _RotatedAgent
    # The worker builds the Agent through the patched ``_get_ai_agent`` hook,
    # which the scene installed against the ORIGINAL class.
    monkeypatch.setattr(
        _streaming(), "_get_ai_agent", lambda: _RotatedAgent,
    )

    # The ownership migration needs a durable session file; the point of this
    # test is the STAMP that happens before it, so a migration refusal must
    # not swallow the observation. Capture the stamp at its write site.
    streaming = _streaming()
    stamped: list[object] = []
    real_migrate = streaming._migrate_compression_session_ownership

    def _recording_migrate(session, old_sid, new_sid, agent_lock):
        stamped.append(getattr(session, "profile", None))
        return real_migrate(session, old_sid, new_sid, agent_lock)

    monkeypatch.setattr(
        streaming, "_migrate_compression_session_ownership", _recording_migrate,
    )

    scene.run()

    assert stamped, (
        "the turn never reached the compression-migration block — the "
        "observation seam did not fire, so this test proves nothing"
    )
    assert "work" not in stamped, (
        "the legacy chat's compression continuation was stamped with the "
        f"CONCURRENT tab's profile; observed {stamped!r}"
    )
