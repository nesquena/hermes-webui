"""Regression: the inline-suggestions paragraph rides the ephemeral prompt.

The suggestion buttons only work when the model is asked for the ``suggestions``
block. That paragraph is WebUI-only and never persisted to history, so
``_webui_ephemeral_system_prompt()`` — the builder the streaming/in-process
turn uses — must carry it by default and drop it when
``HERMES_WEBUI_SUGGESTIONS`` opts the feature out process-wide.
"""

from api.streaming import (
    _WEBUI_PROGRESS_PROMPT,
    _WEBUI_SUGGESTIONS_PROMPT,
    _webui_ephemeral_system_prompt,
)


def test_suggestions_prompt_is_in_the_streaming_prompt_by_default(monkeypatch):
    monkeypatch.delenv("HERMES_WEBUI_SUGGESTIONS", raising=False)

    prompt = _webui_ephemeral_system_prompt(None)

    assert _WEBUI_PROGRESS_PROMPT in prompt
    assert _WEBUI_SUGGESTIONS_PROMPT in prompt
    assert "WebUI suggestion buttons" in prompt
    assert "`suggestions`" in prompt
    # Still marked as WebUI-only runtime text, not a persisted instruction.
    assert "not persisted to history" in _webui_ephemeral_system_prompt.__doc__


def test_suggestions_prompt_is_omitted_when_opted_out(monkeypatch):
    for value in ("0", "false", "no", "off", "disabled", " FALSE "):
        monkeypatch.setenv("HERMES_WEBUI_SUGGESTIONS", value)

        prompt = _webui_ephemeral_system_prompt(None)

        assert _WEBUI_PROGRESS_PROMPT in prompt
        assert _WEBUI_SUGGESTIONS_PROMPT not in prompt
        assert "WebUI suggestion buttons" not in prompt


def test_suggestions_prompt_stays_for_truthy_values(monkeypatch):
    for value in ("1", "true", "yes", "on"):
        monkeypatch.setenv("HERMES_WEBUI_SUGGESTIONS", value)

        prompt = _webui_ephemeral_system_prompt(None)

        assert _WEBUI_SUGGESTIONS_PROMPT in prompt
