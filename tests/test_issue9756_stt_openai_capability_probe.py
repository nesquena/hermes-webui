"""#9756: the STT capability probe must match Agent >= v1.0.4 OpenAI policy.

Hermes Agent < v1.0.4 exposed ``_has_openai_audio_backend() -> bool`` on
``tools.transcription_tools`` and allowed cloud API keys during auto-detect.
Agent v1.0.4+ replaced it with ``_openai_audio_unavailable_reason() -> Optional[str]``
(returning ``None`` when OpenAI audio credentials are usable, else a reason string),
``_nous_stt_ready() -> bool`` (passive managed-Nous check), and
``_explicit_stt_selection(stt_config) -> Optional[str]`` — and changed auto-detect
so an unset ``stt.provider`` only uses managed Nous STT or a free local backend
(never auto-selecting paid cloud API keys).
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
    has_faster_whisper=False,
    has_local_command=False,
    has_backend=None,
    unavailable_reason=None,
    nous_stt_ready=None,
    explicit_selection=None,
    env_values=None,
):
    cfg = {"provider": "openai"} if config is None else config
    env_map = env_values or {}
    mod = types.ModuleType("tools.transcription_tools")
    mod.__dict__.update(
        {
            "_load_stt_config": lambda: cfg,
            "is_stt_enabled": lambda c=None: enabled,
            "_HAS_FASTER_WHISPER": has_faster_whisper,
            "_HAS_OPENAI": has_openai_sdk,
            "_HAS_MISTRAL": False,
            "_has_local_command": lambda: has_local_command,
            "get_env_value": lambda name: env_map.get(name, ""),
        }
    )
    if has_backend is not None:
        mod.__dict__["_has_openai_audio_backend"] = has_backend
    if unavailable_reason is not None:
        mod.__dict__["_openai_audio_unavailable_reason"] = unavailable_reason
    if nous_stt_ready is not None:
        mod.__dict__["_nous_stt_ready"] = nous_stt_ready
    if explicit_selection is not None:
        mod.__dict__["_explicit_stt_selection"] = explicit_selection
    return mod


def _set_raw_stt_selection(monkeypatch, value):
    fake_helpers = types.ModuleType("tools.tool_backend_helpers")
    fake_helpers.__dict__["read_selection"] = lambda section: value if section == "stt" else None
    monkeypatch.setitem(sys.modules, "tools.tool_backend_helpers", fake_helpers)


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


# --- Regression tests: PASS on frozen master, FAIL on pre-fix PR #9757, PASS after fix ---


def test_agent_v104_autodetect_does_not_select_openai_from_unavailable_reason_alone():
    """Unset stt.provider must never auto-select OpenAI via _openai_audio_unavailable_reason.

    Agent >= v1.0.4's _get_provider({}) only auto-selects managed Nous STT
    (_nous_stt_ready()) or a free local backend. Calling _openai_audio_unavailable_reason()
    during auto-detect violates that policy and reports OpenAI as available when the
    Agent itself resolves 'none'.
    """
    called = []

    def reason():
        called.append(True)
        return None

    stt = _stt_module(
        config={},
        unavailable_reason=reason,
        nous_stt_ready=lambda: False,
    )
    assert _stt_provider_capability_from_module(stt) == (False, "none")
    assert called == []


def test_agent_v104_autodetect_without_nous_helper_stays_unavailable():
    """Even if _nous_stt_ready is absent on a v1.0.4+ stub, unset provider stays unavailable."""
    stt = _stt_module(config={}, unavailable_reason=lambda: None)
    assert _stt_provider_capability_from_module(stt) == (False, "none")


def test_agent_v104_autodetect_does_not_select_other_cloud_keys_when_unset():
    """Auto-detect on Agent >= v1.0.4 must not bill GROQ_API_KEY when stt.provider is unset."""
    stt = _stt_module(
        config={},
        unavailable_reason=lambda: "not configured",
        nous_stt_ready=lambda: False,
        env_values={"GROQ_API_KEY": "gsk_test_key"},
    )
    assert _stt_provider_capability_from_module(stt) == (False, "none")


# --- Intended-repair tests: FAIL on frozen master, PASS after fix ---


def test_agent_v104_explicit_openai_unavailable_reason_none_reports_available(monkeypatch):
    _set_raw_stt_selection(monkeypatch, "openai")
    stt = _stt_module(
        config={"provider": "openai"},
        unavailable_reason=lambda: None,
        nous_stt_ready=lambda: False,
    )
    assert _stt_provider_capability_from_module(stt) == (True, "openai")


def test_agent_v104_explicit_nous_normalizes_to_openai():
    called = []

    def reason():
        called.append(True)
        return None

    stt = _stt_module(
        config={"provider": "nous"},
        unavailable_reason=reason,
        nous_stt_ready=lambda: True,
        explicit_selection=lambda cfg: "openai" if str(cfg.get("provider", "")).lower() == "nous" else cfg.get("provider"),
    )
    assert _stt_provider_capability_from_module(stt) == (True, "openai")
    assert called == []

    stt_unavail = _stt_module(
        config={"provider": "nous"},
        unavailable_reason=reason,
        nous_stt_ready=lambda: False,
    )
    assert _stt_provider_capability_from_module(stt_unavail) == (False, "openai")
    assert called == []


def test_agent_v104_use_gateway_and_raw_nous_selection_stay_passive(monkeypatch):
    """Managed Nous configs must never invoke _openai_audio_unavailable_reason()."""
    called = []

    def reason():
        called.append(True)
        return None

    stt_gateway = _stt_module(
        config={"provider": "openai", "use_gateway": True},
        unavailable_reason=reason,
        nous_stt_ready=lambda: False,
    )
    assert _stt_provider_capability_from_module(stt_gateway) == (False, "openai")
    assert called == []

    fake_helpers = types.ModuleType("tools.tool_backend_helpers")
    fake_helpers.__dict__["read_selection"] = lambda section: "nous" if section == "stt" else None
    monkeypatch.setitem(sys.modules, "tools.tool_backend_helpers", fake_helpers)

    stt_raw_nous = _stt_module(
        config={"provider": "openai"},
        unavailable_reason=reason,
        nous_stt_ready=lambda: True,
    )
    assert _stt_provider_capability_from_module(stt_raw_nous) == (True, "openai")
    assert called == []


def test_agent_v104_raw_unset_selection_stays_passive(monkeypatch):
    """When raw config has no stt selection, _openai_audio_unavailable_reason() hits managed auth."""
    called = []

    def reason():
        called.append(True)
        return None

    fake_helpers = types.ModuleType("tools.tool_backend_helpers")
    fake_helpers.__dict__["read_selection"] = lambda section: None
    monkeypatch.setitem(sys.modules, "tools.tool_backend_helpers", fake_helpers)

    stt = _stt_module(
        config={"provider": "openai"},
        unavailable_reason=reason,
        nous_stt_ready=lambda: False,
    )
    assert _stt_provider_capability_from_module(stt) == (False, "openai")
    assert called == []


def test_agent_v104_autodetect_selects_openai_only_when_nous_stt_ready():
    stt_ready = _stt_module(
        config={},
        unavailable_reason=lambda: "should not be consulted during auto-detect",
        nous_stt_ready=lambda: True,
    )
    assert _stt_provider_capability_from_module(stt_ready) == (True, "openai")

    # Default-seeded {"provider": "local"} where _explicit_stt_selection returns None
    # follows the same managed-Nous-then-local auto-detect policy as Agent _get_provider().
    stt_default_local = _stt_module(
        config={"provider": "local"},
        unavailable_reason=lambda: "should not be consulted",
        nous_stt_ready=lambda: True,
        explicit_selection=lambda cfg: None,
    )
    assert _stt_provider_capability_from_module(stt_default_local) == (True, "openai")


def test_agent_v104_autodetect_falls_back_to_local_when_nous_not_ready():
    stt_local = _stt_module(
        config={},
        has_faster_whisper=True,
        unavailable_reason=lambda: None,
        nous_stt_ready=lambda: False,
    )
    assert _stt_provider_capability_from_module(stt_local) == (True, "local")


def test_agent_v104_explicit_openai_unavailable_reason_string_reports_unavailable(monkeypatch):
    _set_raw_stt_selection(monkeypatch, "openai")
    stt = _stt_module(
        config={"provider": "openai"},
        unavailable_reason=lambda: "No OpenAI API key configured",
    )
    assert _stt_provider_capability_from_module(stt) == (False, "openai")


def test_agent_v104_unavailable_reason_exception_reports_unavailable(monkeypatch):
    _set_raw_stt_selection(monkeypatch, "openai")

    def boom():
        raise RuntimeError("credential store unavailable")

    stt = _stt_module(config={"provider": "openai"}, unavailable_reason=boom)
    assert _stt_provider_capability_from_module(stt) == (False, "openai")


def test_agent_v104_requires_openai_sdk_and_enabled_flag(monkeypatch):
    _set_raw_stt_selection(monkeypatch, "openai")
    stt_no_sdk = _stt_module(
        config={"provider": "openai"},
        has_openai_sdk=False,
        unavailable_reason=lambda: None,
    )
    assert _stt_provider_capability_from_module(stt_no_sdk) == (False, "openai")

    stt_no_sdk_nous = _stt_module(
        config={},
        has_openai_sdk=False,
        nous_stt_ready=lambda: True,
    )
    assert _stt_provider_capability_from_module(stt_no_sdk_nous) == (False, "none")

    stt_disabled = _stt_module(
        config={"provider": "openai"},
        enabled=False,
        unavailable_reason=lambda: None,
    )
    assert _stt_provider_capability_from_module(stt_disabled) == (False, "none")


def test_legacy_has_openai_audio_backend_preserves_explicit_and_autodetect():
    """Pre-v1.0.4 Agents with _has_openai_audio_backend keep existing behavior."""
    stt_false = _stt_module(config={"provider": "openai"}, has_backend=lambda: False)
    assert _stt_provider_capability_from_module(stt_false) == (False, "openai")

    stt_true = _stt_module(config={"provider": "openai"}, has_backend=lambda: True)
    assert _stt_provider_capability_from_module(stt_true) == (True, "openai")

    stt_legacy_auto = _stt_module(config={}, has_backend=lambda: True)
    assert _stt_provider_capability_from_module(stt_legacy_auto) == (True, "openai")


def test_missing_both_helpers_does_not_leak_installed_transcriber(monkeypatch):
    """A stub lacking both OpenAI helpers must stay unavailable even if speech.transcription.transcriber is loaded."""
    fake_installed = types.ModuleType("speech.transcription.transcriber")
    fake_installed.__dict__["_openai_audio_unavailable_reason"] = lambda: None
    monkeypatch.setitem(sys.modules, "speech.transcription.transcriber", fake_installed)

    stt = _stt_module(config={"provider": "openai"})
    assert _stt_provider_capability_from_module(stt) == (False, "openai")


def test_handle_transcribe_capability_endpoint_with_agent_v104(monkeypatch):
    _set_raw_stt_selection(monkeypatch, "openai")
    fake_mod = _stt_module(
        config={"provider": "openai"},
        unavailable_reason=lambda: None,
        nous_stt_ready=lambda: False,
    )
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
