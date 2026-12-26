"""Voice mode summary: extraction, settle attachment, and prompt variants."""

from pathlib import Path
from types import SimpleNamespace

import pytest

import api.models as models
from api.models import SESSIONS, Session, new_session
from api.routes import _local_agent_worker_kwargs
from api.streaming import (
    _attach_voice_summary_to_display,
    _extract_voice_summary_from_result,
    _new_turn_context_from_messages,
    _session_payload_with_full_messages,
    _settle_result_messages,
    _webui_ephemeral_system_prompt,
)


@pytest.fixture
def isolated_sessions(tmp_path, monkeypatch):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    SESSIONS.clear()
    yield
    SESSIONS.clear()


def _assistant(content):
    return {"role": "assistant", "content": content}


def _user(content="question"):
    return {"role": "user", "content": content}


def test_extracts_trailing_voice_summary_and_strips_content():
    messages = [_user(), _assistant("The technical answer.\n\n```voice-summary\nSpoken summary here.\n```")]

    speech = _extract_voice_summary_from_result(messages, enabled=True)

    assert speech == "Spoken summary here."
    assert messages[-1]["content"] == "The technical answer."


def test_no_block_returns_none_and_leaves_content():
    messages = [_user(), _assistant("Just an answer.")]

    assert _extract_voice_summary_from_result(messages, enabled=True) is None
    assert messages[-1]["content"] == "Just an answer."


def test_block_followed_by_text_is_not_extracted():
    content = "Answer.\n\n```voice-summary\nSpoken.\n```\n\nTrailing note."
    messages = [_user(), _assistant(content)]

    assert _extract_voice_summary_from_result(messages, enabled=True) is None
    assert messages[-1]["content"] == content


def test_only_the_last_assistant_row_is_considered():
    messages = [
        _user(),
        _assistant("Earlier segment.\n\n```voice-summary\nNot this one.\n```"),
        _assistant("Final answer without a block."),
    ]

    assert _extract_voice_summary_from_result(messages, enabled=True) is None
    assert "Not this one." in messages[1]["content"]
    assert messages[2]["content"] == "Final answer without a block."


def test_empty_speech_or_empty_answer_is_rejected():
    empty_speech = [_user(), _assistant("Answer.\n\n```voice-summary\n\n```")]
    empty_answer = [_user(), _assistant("```voice-summary\nOnly speech.\n```")]

    assert _extract_voice_summary_from_result(empty_speech, enabled=True) is None
    assert empty_speech[-1]["content"] == "Answer.\n\n```voice-summary\n\n```"
    assert _extract_voice_summary_from_result(empty_answer, enabled=True) is None
    assert empty_answer[-1]["content"] == "```voice-summary\nOnly speech.\n```"


def test_crlf_and_trailing_spaces_match():
    content = "Answer.\r\n\r\n```voice-summary  \r\nSpoken.\r\n```  \r\n"
    messages = [_user(), _assistant(content)]

    assert _extract_voice_summary_from_result(messages, enabled=True) == "Spoken."
    assert messages[-1]["content"] == "Answer."


def test_other_fence_tags_are_ignored():
    content = "Answer.\n\n```python\nprint('hi')\n```"
    messages = [_user(), _assistant(content)]

    assert _extract_voice_summary_from_result(messages, enabled=True) is None
    assert messages[-1]["content"] == content


def test_disabled_leaves_everything_unchanged():
    content = "Answer.\n\n```voice-summary\nSpoken.\n```"
    messages = [_user(), _assistant(content)]

    assert _extract_voice_summary_from_result(messages, enabled=False) is None
    assert messages[-1]["content"] == content


def test_attach_targets_last_assistant_row_only():
    messages = [
        _user(),
        {"role": "tool", "content": "tool output"},
        _assistant("Answer."),
    ]

    _attach_voice_summary_to_display(messages, "Spoken.")

    assert messages[-1]["speech"] == "Spoken."
    assert messages[-1]["speech_kind"] == "voice_summary"
    assert "speech" not in messages[0]
    assert "speech" not in messages[1]


def test_prompt_includes_selected_length_only():
    short = _webui_ephemeral_system_prompt(None, None, None, voice_summary="short")
    detailed = _webui_ephemeral_system_prompt(None, None, None, voice_summary="detailed")
    off = _webui_ephemeral_system_prompt(None, None, None)

    assert "voice-summary" in short
    assert "2-4 short" in short
    assert "Omit the block" not in short
    assert "Omit the block" not in detailed
    assert "2-4 short" not in detailed
    assert "up to 8 sentences" in detailed
    assert "voice-summary" not in off


def test_settle_strips_display_and_context_and_attaches_speech():
    result_messages = [
        _user("question"),
        _assistant("Technical answer.\n\n```voice-summary\nSpoken version.\n```"),
    ]
    session = SimpleNamespace(messages=[], context_messages=[])

    returned = _settle_result_messages(
        session,
        [],
        [],
        result_messages,
        "question",
        "webui",
        None,
        voice_summary="short",
    )

    assert returned[-1]["content"] == "Technical answer."
    final = session.messages[-1]
    assert final["role"] == "assistant"
    assert final["content"] == "Technical answer."
    assert final["speech"] == "Spoken version."

    context_assistant = [
        m for m in session.context_messages if m.get("role") == "assistant"
    ][-1]
    assert context_assistant["content"] == "Technical answer."
    assert "speech" not in context_assistant


def test_settle_without_the_flag_keeps_fence_like_content():
    content = "Answer.\n\n```voice-summary\nNot requested.\n```"
    result_messages = [_user("question"), _assistant(content)]
    session = SimpleNamespace(messages=[], context_messages=[])

    _settle_result_messages(
        session,
        [],
        [],
        result_messages,
        "question",
        "webui",
        None,
        voice_summary=None,
    )

    assert session.messages[-1]["content"] == content
    assert "speech" not in session.messages[-1]


def test_new_turn_context_strips_stale_voice_summary_fence():
    """A raw voice fence left in a historical assistant row must not reach the
    next turn's model context — there it would read as the required format and
    keep being emitted after voice mode was turned off."""
    history = [
        _user("question"),
        _assistant("Technical answer.\n\n```voice-summary\nSpoken version.\n```"),
    ]

    out = _new_turn_context_from_messages(history, "next question")

    assert out[-1]["content"] == "Technical answer."
    assert history[-1]["content"].endswith("```")


def test_new_turn_context_keeps_regular_fences_and_other_rows():
    history = [
        _user("question"),
        _assistant("Example:\n\n```python\nprint('x')\n```"),
        {"role": "tool", "content": '{"ok": true}'},
    ]

    out = _new_turn_context_from_messages(history, "next question")

    assert out[-2]["content"] == history[-2]["content"]
    assert out[-1] == history[-1]


def test_local_worker_kwargs_carry_voice_summary():
    detailed = _local_agent_worker_kwargs(
        model_provider=None,
        goal_related=False,
        moa_config=None,
        voice_summary="detailed",
    )
    absent = _local_agent_worker_kwargs(
        model_provider=None,
        goal_related=False,
        moa_config=None,
    )

    assert detailed["voice_summary"] == "detailed"
    assert "voice_summary" not in absent


def test_speech_survives_session_save_and_load(isolated_sessions):
    session = new_session()
    session.messages = [
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "Technical answer.", "speech": "Spoken version."},
    ]
    session.save()

    loaded = Session.load(session.session_id)

    assert loaded is not None
    assert loaded.messages[-1]["content"] == "Technical answer."
    assert loaded.messages[-1]["speech"] == "Spoken version."


def test_session_payload_carries_speech(isolated_sessions):
    session = new_session()
    session.messages = [
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "Technical answer.", "speech": "Spoken version."},
    ]

    payload = _session_payload_with_full_messages(session)

    assert payload["messages"][-1]["content"] == "Technical answer."
    assert payload["messages"][-1]["speech"] == "Spoken version."

def test_prompt_contains_exact_opening_fence():
    prompt = _webui_ephemeral_system_prompt(None, None, None, voice_summary="short")

    assert "```voice-summary" in prompt
    assert "opening line is exactly ```voice-summary" in prompt


def test_mid_body_example_fence_does_not_hijack_final_summary():
    content = """Here is the shape:

```voice-summary
<the spoken summary>
```

Then the technical explanation.

```voice-summary
The real spoken summary.
```"""
    expected = """Here is the shape:

```voice-summary
<the spoken summary>
```

Then the technical explanation."""
    messages = [_user(), _assistant(content)]

    speech = _extract_voice_summary_from_result(messages, enabled=True)

    assert speech == "The real spoken summary."
    assert messages[-1]["content"] == expected


def test_voice_mode_active_state_is_persisted_for_refresh():
    boot = (Path(__file__).resolve().parent.parent / "static" / "boot.js").read_text(encoding="utf-8")

    assert "hermes-voice-mode-active" in boot
    assert "_restoreVoiceModeActive" in boot
    assert "localStorage.setItem('hermes-voice-mode-active','true')" in boot
    assert "localStorage.removeItem('hermes-voice-mode-active')" in boot
    assert "localStorage.getItem('hermes-voice-mode-active')" in boot

def test_auto_read_speaks_summary_for_non_mic_turns():
    boot = (Path(__file__).resolve().parent.parent / "static" / "boot.js").read_text(encoding="utf-8")
    override = boot.split("window.autoReadLastAssistant=function(){", 1)[1]
    override = override.split("if(_origAutoRead)", 1)[0]
    assert "dataset.speechText" in override
    assert "_speakResponse" in override


def test_speak_response_rearm_is_optional():
    boot = (Path(__file__).resolve().parent.parent / "static" / "boot.js").read_text(encoding="utf-8")
    fn = boot.split("function _speakResponse(opts)", 1)[1].split("\n  }", 1)[0]
    assert "_rearm" in fn
    assert "if(_rearm)" in fn


def test_voice_turn_watchdog_recovers_without_done_hook():
    boot = (Path(__file__).resolve().parent.parent / "static" / "boot.js").read_text(encoding="utf-8")

    assert "_voiceTurnWatchStart" in boot
    assert "voiceTurnSpoken" in boot
    # A second auto-read must not cancel the watchdog's utterance.
    assert "if(_voiceModeActive&&_voiceModeState==='speaking') return;" in boot


def test_send_arms_voice_turn_watch_and_assets_cache_bust():
    root = Path(__file__).resolve().parent.parent
    messages = (root / "static" / "messages.js").read_text(encoding="utf-8")
    index = (root / "static" / "index.html").read_text(encoding="utf-8")

    assert "_voiceModeNoteTurnStarted" in messages
    assert "_voiceSummaryModeForSend" in messages
    assert "boot.js?v=__WEBUI_VERSION__&vc=12" in index
    assert "messages.js?v=__WEBUI_VERSION__&vc=12" in index


def test_fallback_voice_summary_when_model_omits_fence():
    result_messages = [
        _user("question"),
        _assistant(
            "**Water** is blue because it absorbs red light.\n\n"
            "| Color | Behavior |\n|---|---|\n| red | absorbed |\n| blue | scattered |\n\n"
            "Rocks are hard because their minerals form rigid crystal lattices. "
            "That structure resists deformation."
        ),
    ]
    session = SimpleNamespace(messages=[], context_messages=[])

    _settle_result_messages(
        session,
        [],
        [],
        result_messages,
        "question",
        "webui",
        None,
        voice_summary="short",
    )

    final = session.messages[-1]
    assert final["role"] == "assistant"
    assert final["content"].startswith("**Water**")
    assert final["speech"]
    assert final["speech_kind"] == "voice_summary"
    assert "| Color |" not in final["speech"]
    assert "absorbs red light" in final["speech"]


def test_voice_mode_picker_long_press_markup_and_gesture():
    root = Path(__file__).resolve().parent.parent
    index = (root / "static" / "index.html").read_text(encoding="utf-8")
    boot = (root / "static" / "boot.js").read_text(encoding="utf-8")
    css = (root / "static" / "style.css").read_text(encoding="utf-8")

    assert 'id="voiceModePicker"' in index
    assert 'data-value="off"' in index
    assert 'data-value="short"' in index
    assert 'data-value="detailed"' in index
    assert 'aria-haspopup="listbox"' in index
    assert 'aria-controls="voiceModePicker"' in index

    assert "function _voicePickerDown(event)" in boot
    assert "setTimeout(function(){" in boot
    assert "},450);" in boot
    assert "function _voicePickerOptionAt" in boot
    assert "function _applyVoiceSummaryMode" in boot
    assert "api('/api/settings',{method:'POST'" in boot
    assert "if(_voicePickerSuppressClick)" in boot
    assert "function _voicePickerCancel" in boot
    assert "if(value==='off'&&_voiceModeActive) _deactivate();" in boot
    assert "_voicePickerTouchStart" in boot
    assert "_voicePickerTouchEnd" in boot
    assert "if(event.cancelable) event.preventDefault();" in boot
    assert "voice-mode-picker-option" in css
    assert "function _voicePickerKeydown(" in boot
    assert "event.key==='ArrowDown'" in boot
    assert "event.key==='Escape'" in boot
    assert "summaryPicker.addEventListener('keydown',_voicePickerKeydown)" in boot


def test_gateway_backend_clearly_disables_voice_summary():
    root = Path(__file__).resolve().parent.parent
    routes = (root / "api" / "routes.py").read_text(encoding="utf-8")
    boot = (root / "static" / "boot.js").read_text(encoding="utf-8")
    panels = (root / "static" / "panels.js").read_text(encoding="utf-8")
    messages = (root / "static" / "messages.js").read_text(encoding="utf-8")

    assert "voice_mode_summary_supported" in routes
    assert 'settings["webui_chat_backend"] = webui_chat_backend_mode(get_config())' in routes
    assert '"feature": "voice_mode_summary"' in routes
    assert "gateway_mode_unsupported" in routes
    assert "window._voiceModeSummarySupported" in boot
    assert "webui_chat_backend" in panels
    assert "window._voiceModeSummarySupported===false" in messages


def test_voice_turn_baseline_avoids_previous_answer():
    boot = (Path(__file__).resolve().parent.parent / "static" / "boot.js").read_text(encoding="utf-8")

    assert "function _voiceTurnBaselineIndex(" in boot
    assert "function _voiceLastAssistantRowForTurn(" in boot
    assert "_voiceTurnBaseline=_voiceTurnBaselineIndex();" in boot
    assert "_voiceTurnBaselineSid=null;" in boot
    assert "currentSid!==_voiceTurnBaselineSid" in boot
    assert "S._bootReady" in boot
    assert "setTimeout(startWhenReady,250)" in boot
    assert "_voiceRestorePending=true;" in boot
    assert "_voiceModeState==='thinking'||_voiceModeState==='listening'||_voiceRestorePending" in boot
    assert "const rows=document.querySelectorAll" not in boot.split("function _voiceTurnWatchStart(){", 1)[1].split("},250);", 1)[0]


def test_browser_tts_chunker_caps_cjk_and_no_space_text():
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    boot = (Path(__file__).resolve().parent.parent / "static" / "boot.js").read_text(encoding="utf-8")
    fn = boot.split("  function _splitBrowserTtsText(text, maxLen){", 1)[1].split("\n  function _armBrowserTtsRecovery", 1)[0]
    fn = "function _splitBrowserTtsText(text, maxLen){" + fn
    samples = [
        "这是一个没有空格的很长中文句子。" * 30,
        "a" * 500,
        "word " * 100,
    ]
    for sample in samples:
        script = fn + "\nconsole.log(JSON.stringify(_splitBrowserTtsText(" + json.dumps(sample) + ",180)));"
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=20)
        assert proc.returncode == 0, proc.stderr
        chunks = json.loads(proc.stdout)
        assert chunks, sample[:20]
        assert all(len(chunk) <= 180 for chunk in chunks), [len(c) for c in chunks]
        assert "".join(chunks).replace(" ", "") == sample.replace(" ", "")
