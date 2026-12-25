"""Regression coverage for the #7170 round-13 greptile findings (2026-12-19).

Two P1 findings on head af6433eb3:

1. "Reattach bypasses profile scope" / "Reattach bypasses profile endpoint
   capture" (``api/gateway_chat.py`` ``_resume_gateway_run_for_session``):
   reattachment called ``_gateway_endpoint_for_profile(session.profile)``
   WITHOUT the session-owner ``dispatch_home`` — the only capture site that
   bypassed the dispatch-scoped profile resolution that ``_gateway_session_endpoint``
   (fresh turns / regeneration) already uses. A persisted run belonging to an
   unconfigured named profile, while another named profile is process-active,
   got that process profile's ambient URL and key.

2. "Launcher key crosses endpoints" (``_gateway_endpoint_for_profile`` on a
   profile-selected URL): a named profile that sets its own Gateway URL but
   no key was paired with the launcher-exported Gateway key. The documented
   contract (docs/advanced-chat-setup.md, "The shared key is only ever sent
   to the shared Gateway") is: on a URL that is not the shared one, a profile
   sends its own key or none — never the launcher's. The same launcher key
   still authenticates the SHARED URL (round-2 F1 brick contract).
"""

import types

import pytest

import api.config as config
import api.gateway_chat as gateway_chat
import api.models as models
from api.config import STREAMS


@pytest.fixture(autouse=True)
def _clear_global_stream_registries():
    STREAMS.clear()
    config.ACTIVE_RUNS.clear()
    config.CANCEL_FLAGS.clear()
    config.STREAM_SESSION_OWNERS.clear()
    gateway_chat._STREAM_RUN_IDS.clear()
    gateway_chat._STREAM_RUN_LIFECYCLE.clear()
    gateway_chat._STREAM_ENDPOINTS.clear()
    yield
    STREAMS.clear()
    config.ACTIVE_RUNS.clear()
    config.CANCEL_FLAGS.clear()
    config.STREAM_SESSION_OWNERS.clear()


def _profile_home(tmp_path, name: str, *, env_lines: list[str] | None = None):
    home = tmp_path / "profiles" / name
    home.mkdir(parents=True, exist_ok=True)
    if env_lines:
        home.joinpath(".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    return home


def _session_for_profile(profile: str):
    return types.SimpleNamespace(profile=profile)


class _RecordingThread:
    """Stands in for ``threading.Thread``: records the launch, never runs the body."""

    launched: list = []

    def __init__(self, target=None, args=(), kwargs=None, **rest):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}
        self.__class__.launched.append(self)

    def start(self):
        pass


def _reattach_session(profile: str = "b"):
    """The attributes ``_resume_gateway_run_for_session`` reads (a restarted run)."""
    return types.SimpleNamespace(
        session_id="reattach-session",
        active_stream_id="reattach-stream",
        gateway_run={"stream_id": "reattach-stream", "run_id": "gateway-run-1"},
        pending_user_message="hello",
        model="test-model",
        model_provider="test-provider",
        workspace="test-workspace",
        pending_attachments=[],
        profile=profile,
        pending_started_at=1.0,
    )


# ---------------------------------------------------------------------------
# 1. Reattach must resolve the endpoint through the session-scoped capture.
# ---------------------------------------------------------------------------


def test_reattach_resolves_the_endpoint_with_the_session_scoped_capture(monkeypatch):
    """Reattachment must call ``_gateway_session_endpoint(session)`` (dispatch_home
    scope), not the unscoped ``_gateway_endpoint_for_profile(session.profile)``."""
    _RecordingThread.launched = []
    seen = []

    def session_scoped(session):
        seen.append(session)
        return ("http://scoped.invalid:8642", "scoped-key")

    def unscoped(profile, **kwargs):
        raise AssertionError(
            "reattach called the unscoped _gateway_endpoint_for_profile: a persisted run "
            "belonging to an unconfigured named profile would take the process profile's "
            "ambient Gateway pair (round-13 greptile P1)"
        )

    monkeypatch.setattr(gateway_chat, "_gateway_session_endpoint", session_scoped)
    monkeypatch.setattr(gateway_chat, "_gateway_endpoint_for_profile", unscoped)
    monkeypatch.setattr(gateway_chat.threading, "Thread", _RecordingThread)

    session = _reattach_session("b")
    assert gateway_chat._resume_gateway_run_for_session(session) is True

    assert seen == [session], "reattach did not resolve the endpoint from the session"
    worker = _RecordingThread.launched[-1]
    assert worker.kwargs.get("reattach_endpoint") == ("http://scoped.invalid:8642", "scoped-key")


def test_reattach_of_unconfigured_profile_ignores_another_profiles_ambient_pair(
    tmp_path, monkeypatch
):
    """The observable consequence: another named profile's mirrored (process-env)
    Gateway pair must not be used for the reattached session's endpoint."""
    import api.profiles as profiles_mod

    profile_b_home = _profile_home(tmp_path, "b")  # no Gateway settings of its own
    monkeypatch.setattr(
        profiles_mod,
        "_loaded_profile_env_keys",
        {"HERMES_WEBUI_GATEWAY_API_KEY", "HERMES_WEBUI_GATEWAY_BASE_URL"},
    )
    monkeypatch.setenv("HERMES_WEBUI_GATEWAY_API_KEY", "KEY_FOR_PROFILE_A")
    monkeypatch.setenv("HERMES_WEBUI_GATEWAY_BASE_URL", "http://profile-a.invalid:8642")
    monkeypatch.setattr(gateway_chat, "_process_profile_is_root", lambda: False)
    monkeypatch.setattr(models, "_get_profile_home", lambda profile: profile_b_home)
    monkeypatch.setattr(gateway_chat.threading, "Thread", _RecordingThread)

    session = _reattach_session("b")
    expected = gateway_chat._gateway_session_endpoint(session)

    _RecordingThread.launched = []
    assert gateway_chat._resume_gateway_run_for_session(session) is True

    endpoint = _RecordingThread.launched[-1].kwargs.get("reattach_endpoint")
    assert endpoint == expected, (
        "reattach resolved its endpoint differently from the session-scoped capture"
    )
    assert endpoint != ("http://profile-a.invalid:8642", "KEY_FOR_PROFILE_A"), (
        f"reattach sent the request to another profile's Gateway with its key: {endpoint!r}"
    )
    assert endpoint[1] == "", f"reattach borrowed another profile's ambient key: {endpoint!r}"


# ---------------------------------------------------------------------------
# 2. The launcher key is only ever sent to the shared Gateway URL.
# ---------------------------------------------------------------------------


def test_launcher_key_is_not_paired_with_a_profile_selected_url(tmp_path, monkeypatch):
    """A profile that sets its OWN Gateway URL and no key must send no key:
    the launcher credential belongs to the shared Gateway only."""
    import api.profiles as profiles_mod

    profile_b_home = _profile_home(
        tmp_path,
        "b",
        env_lines=['HERMES_WEBUI_GATEWAY_BASE_URL="http://profile-b.invalid:8642"'],
    )
    monkeypatch.setattr(profiles_mod, "_loaded_profile_env_keys", set())
    monkeypatch.setenv("HERMES_WEBUI_GATEWAY_API_KEY", "launcher-key")
    monkeypatch.delenv("API_SERVER_KEY", raising=False)
    monkeypatch.delenv("HERMES_WEBUI_GATEWAY_BASE_URL", raising=False)
    monkeypatch.setattr(models, "_get_profile_home", lambda profile: profile_b_home)

    endpoint = gateway_chat._gateway_session_endpoint(_session_for_profile("b"))
    assert endpoint == ("http://profile-b.invalid:8642", ""), (
        f"a profile-selected URL was paired with the launcher credential: {endpoint!r}"
    )


def test_launcher_key_still_authenticates_the_shared_url(tmp_path, monkeypatch):
    """The round-2 F1 brick contract is unchanged: an unconfigured profile that
    resolves to the SHARED URL keeps the launcher-provided key."""
    import api.profiles as profiles_mod

    profile_b_home = _profile_home(tmp_path, "b")  # no Gateway settings of its own
    monkeypatch.setattr(profiles_mod, "_loaded_profile_env_keys", set())
    monkeypatch.setenv("HERMES_WEBUI_GATEWAY_API_KEY", "launcher-key")
    monkeypatch.delenv("API_SERVER_KEY", raising=False)
    monkeypatch.delenv("HERMES_WEBUI_GATEWAY_BASE_URL", raising=False)
    monkeypatch.setattr(gateway_chat, "_process_profile_is_root", lambda: True)
    monkeypatch.setattr(models, "_get_profile_home", lambda profile: profile_b_home)

    endpoint = gateway_chat._gateway_session_endpoint(_session_for_profile("b"))
    assert endpoint[1] == "launcher-key", (
        f"the launcher key no longer authenticates the shared URL: {endpoint!r}"
    )
