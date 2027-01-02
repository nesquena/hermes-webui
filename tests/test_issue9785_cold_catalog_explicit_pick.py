"""Cold models cache must not replace an explicitly picked model (#9785)."""

from __future__ import annotations

import json
from urllib.parse import urlparse

import pytest

import api.config as config
import api.profiles as profiles
import api.routes as routes
from api.models import SESSIONS, Session, model_explicit_pick_signature
from tests.test_issue7738_stale_session_overwrite import (
    _capture_post,
    _FakeHandler,
    _isolate_session_store,
)

_MODEL = "@openai-codex:gpt-5.5"
_PROVIDER = "openai-codex"
_DEFAULT = ("anthropic", "claude-sonnet-4")


def _observe_both_surfaces(
    tmp_path,
    monkeypatch,
    default_provider,
    default_model,
    model,
    provider,
    signature,
    profile_config=None,
):
    """Return the (model, provider) pairs reported by GET and by a wakeup turn.

    With ``profile_config``, the session belongs to a named profile whose
    ``config.yaml`` holds it.
    """
    profile = None
    if profile_config is not None:
        profile = "work"
        profile_home = tmp_path / "profile"
        profile_home.mkdir()
        # JSON is valid YAML.
        (profile_home / "config.yaml").write_text(json.dumps(profile_config), encoding="utf-8")
        monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda _name: profile_home)
        monkeypatch.setattr(routes, "_get_active_profile_name", lambda: profile)
    monkeypatch.setattr(config, "cfg", {"model": {"provider": default_provider, "default": default_model}})
    config.invalidate_models_cache()
    monkeypatch.setattr(config, "_load_models_cache_from_disk", lambda: None)
    _isolate_session_store(tmp_path, monkeypatch)
    session = Session(
        session_id="cold_catalog_pick",
        workspace=str(tmp_path),
        model=model,
        model_provider=provider,
        model_explicit_pick_signature=signature,
        profile=profile,
    )
    session.save()
    SESSIONS.clear()

    response = _capture_post(monkeypatch, {})
    routes.handle_get(
        _FakeHandler(),
        urlparse(f"/api/session?session_id={session.session_id}&messages=0&resolve_model=1"),
    )
    assert response["status"] == 200, response["payload"]
    shown = response["payload"]["session"]

    started = {}

    def _start(s, **kwargs):
        started.update(kwargs)
        return {"stream_id": "x", "session_id": s.session_id}

    monkeypatch.setattr(routes, "_start_chat_stream_for_session", _start)
    # tmp_path is not a trusted workspace.
    monkeypatch.setattr(routes, "_resolve_chat_workspace_with_recovery", lambda s, requested: s.workspace)
    routes.start_session_turn(
        session.session_id, "[IMPORTANT: Background process done]", source="process_wakeup"
    )

    return (shown["model"], shown["model_provider"]), (started["model"], started["model_provider"])


@pytest.mark.parametrize(
    "default_provider, default_model, model, provider",
    [
        (*_DEFAULT, _MODEL, _PROVIDER),
        ("openai-codex", "gpt-5.5", "@anthropic:claude-sonnet-4", "anthropic"),
    ],
    ids=["codex-pick-on-anthropic-default", "anthropic-pick-on-codex-default"],
)
def test_cold_catalog_keeps_explicit_cross_provider_pick(
    tmp_path, monkeypatch, default_provider, default_model, model, provider
):
    shown, started = _observe_both_surfaces(
        tmp_path,
        monkeypatch,
        default_provider,
        default_model,
        model,
        provider,
        model_explicit_pick_signature(model, provider),
    )

    assert shown == (model, provider)
    assert started == (model, provider)


@pytest.mark.parametrize(
    "signature",
    [
        None,
        model_explicit_pick_signature("@openai-codex:gpt-5.4", _PROVIDER),
        model_explicit_pick_signature(_MODEL, "openai"),
    ],
    ids=["missing", "different-model", "different-provider"],
)
def test_cold_catalog_repairs_model_without_a_current_pick(tmp_path, monkeypatch, signature):
    shown, started = _observe_both_surfaces(
        tmp_path, monkeypatch, *_DEFAULT, _MODEL, _PROVIDER, signature
    )

    assert shown[0] == "claude-sonnet-4"
    assert started[0] == "claude-sonnet-4"


@pytest.mark.parametrize(
    "profile_config, model, provider, expected",
    [
        (
            {"model": {"provider": _DEFAULT[0], "default": _DEFAULT[1]}},
            "gpt-5.5",
            None,
            (_DEFAULT[1], _DEFAULT[0]),
        ),
        (
            {
                "model": {"provider": "custom:lab", "default": "new-model"},
                "custom_providers": [
                    {
                        "name": "lab",
                        "base_url": "http://lab.invalid/v1",
                        "model": "new-model",
                        "models": ["new-model"],
                    }
                ],
            },
            "@custom:lab:old-model",
            "custom:lab",
            ("@custom:lab:new-model", "custom:lab"),
        ),
    ],
    ids=["pick-without-provider", "removed-custom-model"],
)
def test_cold_catalog_stored_pick_keeps_config_based_repairs(
    tmp_path, monkeypatch, profile_config, model, provider, expected
):
    shown, started = _observe_both_surfaces(
        tmp_path,
        monkeypatch,
        profile_config["model"]["provider"],
        profile_config["model"]["default"],
        model,
        provider,
        model_explicit_pick_signature(model, provider),
        profile_config=profile_config,
    )

    assert shown == expected
    assert started == expected
