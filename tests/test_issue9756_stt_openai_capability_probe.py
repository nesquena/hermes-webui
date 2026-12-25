"""#9756: the STT capability probe must detect OpenAI audio with Agent >= 1.0.4.

Hermes Agent < v1.0.4 exposed ``_has_openai_audio_backend() -> bool`` on
``tools.transcription_tools``. Agent v1.0.4+ replaced it with
``_openai_audio_unavailable_reason() -> Optional[str]`` (returning ``None``
when usable credentials are present, or an explanation string otherwise),
and the implementation may reside in ``speech.transcription.transcriber``.
"""

import io
import json
import sys
import types

from api.upload import _stt_provider_capability_from_module, handle_transcribe_capability


def _stt_module(
    *,
    config=None,
    enabled=True,
    has_openai_sdk=True,
    has_backend=None,
    unavailable_reason=None,
):
    mod = types.ModuleType("tools.transcription_tools")
    cfg = {"provider": "openai"} if config is None else config
    mod.__dict__.update(
        {
            "_load_stt_config": lambda: cfg,
            "is_stt_enabled": lambda c=None: enabled,
            "_HAS_FASTER_WHISPER": False,
            "_HAS_OPENAI": has_openai_sdk,
            "_HAS_MISTRAL": False,
            "_has_local_command": lambda: False,
            "get_env_value": lambda name: "",
        }
    )
    if has_backend is not None:
        mod.__dict__["_has_openai_audio_backend"] = has_backend
    if unavailable_reason is not None:
        mod.__dict__["_openai_audio_unavailable_reason"] = unavailable_reason
    return mod


def _transcriber_module(monkeypatch, *, unavailable_reason=None, has_backend=None):
    mod = types.ModuleType("speech.transcription.transcriber")
    if unavailable_reason is not None:
        mod.__dict__["_openai_audio_unavailable_reason"] = unavailable_reason
    if has_backend is not None:
        mod.__dict__["_has_openai_audio_backend"] = has_backend
    monkeypatch.setitem(sys.modules, "speech.transcription.transcriber", mod)
    return mod


class _FakeHandler:
    def __init__(self):
        self.rfile = io.BytesIO(b"")
        self.wfile = io.BytesIO()
        self.headers = {}
        self.status = None

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass

    def payload(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def test_agent_v104_unavailable_reason_none_reports_openai_available(monkeypatch):
    monkeypatch.setitem(sys.modules, "speech.transcription.transcriber", None)
    stt = _stt_module(unavailable_reason=lambda: None)
    assert _stt_provider_capability_from_module(stt) == (True, "openai")


def test_agent_v104_autodetect_selects_openai_when_reason_is_none(monkeypatch):
    monkeypatch.setitem(sys.modules, "speech.transcription.transcriber", None)
    stt = _stt_module(config={}, unavailable_reason=lambda: None)
    assert _stt_provider_capability_from_module(stt) == (True, "openai")


def test_agent_v104_unavailable_reason_string_reports_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "speech.transcription.transcriber", None)
    stt = _stt_module(unavailable_reason=lambda: "No OpenAI API key configured")
    assert _stt_provider_capability_from_module(stt) == (False, "openai")

    stt_auto = _stt_module(config={}, unavailable_reason=lambda: "No OpenAI API key configured")
    assert _stt_provider_capability_from_module(stt_auto) == (False, "none")


def test_agent_v104_unavailable_reason_exception_reports_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "speech.transcription.transcriber", None)

    def boom():
        raise RuntimeError("credential store unavailable")

    stt = _stt_module(unavailable_reason=boom)
    assert _stt_provider_capability_from_module(stt) == (False, "openai")


def test_agent_v104_requires_openai_sdk_and_enabled_flag(monkeypatch):
    monkeypatch.setitem(sys.modules, "speech.transcription.transcriber", None)
    stt_no_sdk = _stt_module(has_openai_sdk=False, unavailable_reason=lambda: None)
    assert _stt_provider_capability_from_module(stt_no_sdk) == (False, "openai")

    stt_disabled = _stt_module(enabled=False, unavailable_reason=lambda: None)
    assert _stt_provider_capability_from_module(stt_disabled) == (False, "none")


def test_split_speech_transcriber_layout_fallback(monkeypatch):
    _transcriber_module(monkeypatch, unavailable_reason=lambda: None)
    stt = _stt_module()
    assert _stt_provider_capability_from_module(stt) == (True, "openai")

    _transcriber_module(monkeypatch, unavailable_reason=lambda: "missing credentials")
    assert _stt_provider_capability_from_module(stt) == (False, "openai")


def test_legacy_has_openai_audio_backend_still_decides(monkeypatch):
    _transcriber_module(monkeypatch, unavailable_reason=lambda: None)
    stt_false = _stt_module(has_backend=lambda: False)
    assert _stt_provider_capability_from_module(stt_false) == (False, "openai")

    stt_true = _stt_module(has_backend=lambda: True)
    assert _stt_provider_capability_from_module(stt_true) == (True, "openai")


def test_missing_both_helpers_in_all_layouts_reports_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "speech.transcription.transcriber", None)
    stt = _stt_module()
    assert _stt_provider_capability_from_module(stt) == (False, "openai")


def test_handle_transcribe_capability_endpoint_with_agent_v104(monkeypatch):
    monkeypatch.setitem(sys.modules, "speech.transcription.transcriber", None)
    fake_mod = _stt_module(unavailable_reason=lambda: None)
    tools_pkg = sys.modules.get("tools")
    if tools_pkg is None:
        tools_pkg = types.ModuleType("tools")
        tools_pkg.__path__ = []
        monkeypatch.setitem(sys.modules, "tools", tools_pkg)
    monkeypatch.setitem(sys.modules, "tools.transcription_tools", fake_mod)
    monkeypatch.setattr(tools_pkg, "transcription_tools", fake_mod, raising=False)

    handler = _FakeHandler()
    handle_transcribe_capability(handler)

    assert handler.status == 200
    assert handler.payload() == {"ok": True, "available": True, "provider": "openai"}
