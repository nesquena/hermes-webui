"""hwc: slash ids on openrouter or custom skip the catalog.

send() and startRegeneration() wait 120s. A cold catalog can outlast the
default client timeout. An empty profile is not a native-id profile: it still
consults the catalog. An explicit openai-codex provider is not replaced by an
openrouter profile.
"""

from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _resolve_without_catalog(model: str, profile_provider: str):
    from api import routes

    def _boom(*_args, **_kwargs):
        raise AssertionError("live catalog must not run")

    with patch.object(routes, "get_available_models", _boom):
        return routes._resolve_compatible_session_model_state(
            model,
            None,
            profile_provider=profile_provider,
        )


def test_openrouter_slash_id_skips_catalog():
    effective, provider, changed = _resolve_without_catalog(
        "openai/gpt-6-luna",
        "openrouter",
    )
    assert effective == "openai/gpt-6-luna"
    assert provider == "openrouter"
    assert changed is False


def test_custom_slash_id_skips_catalog():
    effective, provider, changed = _resolve_without_catalog(
        "openai/gpt-6-luna",
        "custom",
    )
    assert effective == "openai/gpt-6-luna"
    assert provider == "custom"
    assert changed is False


def test_named_custom_profile_slash_id_skips_catalog():
    effective, provider, changed = _resolve_without_catalog(
        "openai/gpt-6-luna",
        "custom:lmstudio",
    )
    assert effective == "openai/gpt-6-luna"
    assert provider == "custom:lmstudio"
    assert changed is False


def test_empty_profile_slash_id_uses_catalog():
    from api import routes

    with patch.object(routes, "get_available_models") as catalog:
        catalog.return_value = {
            "active_provider": "anthropic",
            "default_model": "claude-sonnet-4.6",
            "groups": [],
        }
        effective, provider, changed = routes._resolve_compatible_session_model_state(
            "openai/gpt-5.4-mini",
            None,
            profile_provider="",
        )
    catalog.assert_called()
    assert effective == "claude-sonnet-4.6"
    assert changed is True
    assert provider in {None, ""}


def test_empty_profile_codex_slash_id_uses_catalog():
    from api import routes

    with patch.object(routes, "get_available_models") as catalog:
        catalog.return_value = {
            "active_provider": "openai-codex",
            "default_model": "gpt-5.4",
            "groups": [],
        }
        effective, provider, changed = routes._resolve_compatible_session_model_state(
            "openai/gpt-5.4-mini",
            None,
            profile_provider="",
        )
    catalog.assert_called()
    assert effective == "gpt-5.4"
    assert provider == "openai-codex"
    assert changed is True


def test_explicit_codex_provider_is_not_replaced_by_openrouter_profile():
    from api import routes

    with patch.object(routes, "get_available_models") as catalog:
        catalog.return_value = {
            "active_provider": "openai-codex",
            "default_model": "gpt-5.4",
            "groups": [],
        }
        effective, provider, changed = routes._resolve_compatible_session_model_state(
            "openai/gpt-5.4-mini",
            "openai-codex",
            profile_provider="openrouter",
        )
    catalog.assert_called()
    assert effective == "gpt-5.4"
    assert provider == "openai-codex"
    assert changed is True


def test_chat_start_post_waits_120s():
    text = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
    send_at = text.find("async function send(")
    assert send_at >= 0
    regen_at = text.find("async function startRegeneration(", send_at)
    assert regen_at > send_at
    send_body = text[send_at:regen_at]
    assert "timeoutMs:120000" in send_body
    regen_end = text.find("\nasync function ", regen_at + 1)
    regen_body = text[regen_at:regen_end if regen_end > regen_at else regen_at + 4000]
    assert "timeoutMs:120000" in regen_body
