"""Voice mode summary: extraction, settle attachment, and prompt variants."""

from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

import pytest

import api.models as models
from api.models import SESSIONS, Session, new_session
from api.routes import _local_agent_worker_kwargs, _settings_voice_summary_capability
from api.streaming import (
    _attach_voice_summary_to_display,
    _context_messages_for_new_turn,
    _extract_voice_summary_from_result,
    _new_turn_context_from_messages,
    _session_payload_with_full_messages,
    _settle_result_messages,
    _webui_ephemeral_system_prompt,
)
from tests.js_source_extract import extract_function
from tests.voice_mode_summary_fallback_keys import VOICE_MODE_SUMMARY_FALLBACK_KEYS
from tests.voice_mode_summary_harness import (
    run_extracted_predicate,
    run_picker_scenario,
    run_shell_cache_check,
    run_voice_summary_send,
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


def test_new_turn_context_strips_stale_voice_summary_fence_for_voice_turn():
    """A raw voice fence left in state.db by a recorded Short/Detailed turn must
    not reach the next turn's model context — there it would read as the required
    format and keep being emitted after voice mode was turned off."""
    history = [
        _user("question"),
        _assistant("Technical answer.\n\n```voice-summary\nSpoken version.\n```"),
    ]
    session = SimpleNamespace(
        messages=[
            _user("question"),
            {
                "role": "assistant",
                "content": "Technical answer.",
                "speech": "Spoken version.",
                "speech_kind": "voice_summary",
            },
        ],
        context_messages=history,
    )

    out = _new_turn_context_from_messages(
        history, "next question", {"Spoken version."}
    )

    assert out[-1]["content"] == "Technical answer."
    assert history[-1]["content"].endswith("```")
    assert _context_messages_for_new_turn(session, "next question")[-1]["content"] == "Technical answer."


def test_new_turn_context_keeps_fence_shaped_example_when_turn_was_not_voice():
    """An ordinary reply that happens to end in a voice-summary fence example
    must survive into the next turn; only turns with recorded voice-summary
    speech are cleaned."""
    example = "Here is the shape:\n\n```voice-summary\n<the spoken summary>\n```"
    history = [_user("question"), _assistant(example)]
    session = SimpleNamespace(
        messages=[_user("question"), _assistant(example)],
        context_messages=history,
    )

    out = _new_turn_context_from_messages(history, "next question")
    via_session = _context_messages_for_new_turn(session, "next question")

    assert out[-1]["content"] == example
    assert via_session[-1]["content"] == example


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


def test_shell_asset_urls_use_version_query_and_are_intercepted(tmp_path):
    root = Path(__file__).resolve().parent.parent
    index = (root / "static" / "index.html").read_text(encoding="utf-8")

    class Assets(HTMLParser):
        def __init__(self):
            super().__init__()
            self.urls = []

        def handle_starttag(self, tag, attrs):
            data = dict(attrs)
            if tag == "link" and data.get("rel") == "stylesheet" and data.get("href"):
                self.urls.append(data["href"])
            if tag == "script" and data.get("src"):
                self.urls.append(data["src"])

    parser = Assets()
    parser.feed(index)
    by_path = {url.split("?", 1)[0]: url for url in parser.urls}
    assert "vc=" not in index
    shell_urls = [
        "https://example.test/" + by_path[name]
        for name in ("static/style.css", "static/messages.js", "static/boot.js")
    ]
    for name in ("static/style.css", "static/messages.js", "static/boot.js"):
        assert by_path[name].endswith("?v=__WEBUI_VERSION__")
    intercepted = run_shell_cache_check(tmp_path, shell_urls)
    assert all(intercepted[url] for url in shell_urls), intercepted


def test_voice_summary_send_request_respects_voice_mode_and_backend_support(tmp_path):
    root = Path(__file__).resolve().parent.parent
    messages = (root / "static" / "messages.js").read_text(encoding="utf-8")
    source = extract_function(messages, "_voiceSummarySendRequested")
    cases = [
        ({"active": True, "supported": True, "storage": {"hermes-voice-mode-summary": "short"}}, "short"),
        ({"active": True, "supported": True, "storage": {"hermes-voice-mode-summary": "detailed"}}, "detailed"),
        ({"active": True, "supported": True, "storage": {"hermes-voice-mode-summary": "off"}}, None),
        ({"active": False, "supported": True, "storage": {"hermes-voice-mode-summary": "short"}}, None),
        ({"active": True, "supported": False, "storage": {"hermes-voice-mode-summary": "short"}}, None),
        ({"active": True, "supported": None, "storage": {"hermes-voice-mode-summary": "short"}}, None),
    ]
    for scenario, expected in cases:
        out = run_voice_summary_send(tmp_path, source, scenario)
        assert out["result"] == expected, (scenario, out)


def test_voice_mode_summary_copy_uses_english_fallback_only():
    root = Path(__file__).resolve().parent.parent
    i18n = (root / "static" / "i18n.js").read_text(encoding="utf-8")
    for key in VOICE_MODE_SUMMARY_FALLBACK_KEYS:
        assert i18n.count(f"{key}:") == 1, key
    assert "_locale[key] ?? LOCALES.en[key]" in i18n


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


def test_voice_picker_long_press_pointer_and_keyboard_behavior(tmp_path):
    out = run_picker_scenario(tmp_path)

    assert out["opened"] is True
    assert out["afterPointer"]["posts"] == [
        {"url": "/api/settings", "body": {"voice_mode_summary": "detailed"}}
    ]
    assert out["afterPointer"]["storage"]["hermes-voice-mode-summary"] == "detailed"
    assert out["afterPointer"]["select"] == "detailed"
    assert out["afterPointer"]["hidden"] is True
    assert out["keyboardOpened"] is True
    assert out["afterKeyboard"]["posts"][-1] == {
        "url": "/api/settings",
        "body": {"voice_mode_summary": "off"},
    }
    assert out["afterKeyboard"]["storage"]["hermes-voice-mode-summary"] == "off"
    assert out["afterKeyboard"]["select"] == "off"
    assert out["afterKeyboard"]["hidden"] is True
    assert out["afterKeyboard"]["deactivated"] == 1
    assert out["afterKeyboard"]["active"] is False
    assert out["afterKeyboard"]["prevented"] >= 2


def test_voice_picker_fails_closed_when_support_is_unknown(tmp_path):
    out = run_picker_scenario(tmp_path, supported=None)

    assert out["initialDisabled"] == [True, True, True]
    assert out["afterPointer"]["posts"] == []
    assert out["afterPointer"]["storage"]["hermes-voice-mode-summary"] == "off"
    assert out["afterPointer"]["select"] == "off"


def test_voice_summary_settings_blocked_unless_supported_legacy(tmp_path):
    root = Path(__file__).resolve().parent.parent
    panels = (root / "static" / "panels.js").read_text(encoding="utf-8")
    source = extract_function(panels, "_voiceSummaryBackendBlocked")
    cases = [
        (None, True),
        ({}, True),
        ({"voice_mode_summary_supported": False, "webui_chat_backend": "legacy"}, True),
        ({"voice_mode_summary_supported": True, "webui_chat_backend": "gateway"}, True),
        ({"voice_mode_summary_supported": True, "webui_chat_backend": "unknown"}, True),
        ({"voice_mode_summary_supported": True}, True),
        ({"voice_mode_summary_supported": True, "webui_chat_backend": "legacy"}, False),
    ]
    for settings, expected in cases:
        assert run_extracted_predicate(tmp_path, source, "_voiceSummaryBackendBlocked", settings) is expected, settings


def test_gateway_backend_clearly_disables_voice_summary(monkeypatch):
    import api.gateway_chat as gateway_chat
    import api.routes as routes

    monkeypatch.setattr(routes, "get_config", lambda: {})
    monkeypatch.setattr(gateway_chat, "webui_chat_backend_mode", lambda cfg: "legacy")
    assert _settings_voice_summary_capability() == ("legacy", True)
    monkeypatch.setattr(gateway_chat, "webui_chat_backend_mode", lambda cfg: "gateway")
    assert _settings_voice_summary_capability() == ("gateway", False)

    def boom(cfg):
        raise RuntimeError("backend config unavailable")

    monkeypatch.setattr(gateway_chat, "webui_chat_backend_mode", boom)
    assert _settings_voice_summary_capability() == ("unknown", False)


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
