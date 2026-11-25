"""hwc: chat start can outlast a cold model catalog.

send() gives its /api/chat/start POST 120s instead of the 30s api() default,
because building a cold catalog can take over 100s. The server still builds the
catalog for every slash model id: it publishes the endpoint's advertised ids,
which decide whether the worker sends a full id such as "openai/gpt-5.4".
"""

from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]


class _CatalogConsulted(Exception):
    pass


def _resolve_with_catalog_sentinel(model: str, profile_provider: str):
    from api import routes

    def _sentinel(*_args, **_kwargs):
        raise _CatalogConsulted()

    with patch.object(routes, "get_available_models", _sentinel):
        return routes._resolve_compatible_session_model_state(
            model,
            None,
            profile_provider=profile_provider,
            profile_config={"model": {"provider": profile_provider}},
        )


@pytest.mark.parametrize(
    ("model", "profile_provider"),
    [
        ("openai/gpt-6-luna", "openrouter"),
        ("openai/gpt-6-luna", "custom"),
        ("openai/gpt-6-luna", "custom:my-proxy"),
        ("x-ai/grok-4.7", ""),
        ("@anthropic:anthropic/claude-x", "openrouter"),
    ],
)
def test_slash_id_still_consults_catalog(model, profile_provider):
    with pytest.raises(_CatalogConsulted):
        _resolve_with_catalog_sentinel(model, profile_provider)


def test_chat_start_post_waits_120s():
    text = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
    send_at = text.find("async function send(")
    assert send_at >= 0
    regen_at = text.find("async function startRegeneration(", send_at)
    assert regen_at > send_at
    send_body = text[send_at:regen_at]
    assert "timeoutMs:120000" in send_body
