"""Regression tests for #9687 — a built-in provider's display label persisted as model_provider.

The model picker groups Codex models under the display label ``"OpenAI Codex"``
(``_PROVIDER_DISPLAY["openai-codex"]``). When that label (or its lowercased,
space-separated form ``"openai codex"``) reached the server as a session
``model_provider``, the session persisted ``"openai codex"`` and the Agent
failed with a fake ``OPENAI CODEX_API_KEY`` error.

The fix maps an EXACT built-in display label back to its provider id ONCE, at
the session model resolution boundary (``_resolve_compatible_session_model_state``),
against the session's OWNING profile config. It preserves ``custom:`` ids, known
provider ids and aliases, unknown labels, and any configured custom provider
whose name/key is that label (maintainer constraint: no blanket display-name
normalization). ``_clean_session_model_provider`` stays a pure normalizer, so
the re-cleans downstream of resolution (``_repair_foreign_session_model_provider``,
persistence) can never remap a custom identity the boundary preserved.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import pytest

import api.config as config
import api.models as models
import api.profiles as profiles
import api.routes as routes
from api.models import Session, model_explicit_pick_signature

_NO_CUSTOM_CONFIG = {"model": {"provider": "openai-codex", "default": "gpt-5.5"}}
_PROFILE = "named9687"
_PLAIN_YAML = "model:\n  provider: openai-codex\n  default: gpt-5.5\n"
_CUSTOM_LABEL_YAML = (
    "model:\n"
    "  provider: custom:openai-codex\n"
    "  default: m\n"
    "custom_providers:\n"
    "  - name: OpenAI Codex\n"
    "    base_url: http://127.0.0.1:9/v1\n"
    "    model: m\n"
)


@pytest.fixture
def plain_config(monkeypatch):
    """Active (ambient) config with no custom providers at all."""
    monkeypatch.setattr(config, "cfg", dict(_NO_CUSTOM_CONFIG))


@pytest.fixture
def profile_home(tmp_path, monkeypatch):
    """Point every profile name at a temp home; call it with the config text (or None)."""
    home = tmp_path / "profile-home"
    home.mkdir()
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda _name: home)

    def _write(config_text):
        if config_text is not None:
            (home / "config.yaml").write_text(config_text, encoding="utf-8")
        return home

    return _write


def _catalog_stub(**_kwargs):
    return {
        "active_provider": "openai-codex",
        "default_model": "gpt-5.5",
        "groups": [
            {
                "provider": "OpenAI Codex",
                "provider_id": "openai-codex",
                "models": [{"id": "gpt-5.5", "label": "GPT-5.5"}],
            }
        ],
    }


# ── route drivers ───────────────────────────────────────────────────────────────


def _drive_chat_start(monkeypatch, tmp_path, *, stored_provider, body):
    """In-process /api/chat/start up to ``_start_run``; returns the kwargs it got."""
    session = SimpleNamespace(
        session_id="chat9687",
        profile=_PROFILE,
        workspace=str(tmp_path),
        model="m",
        model_provider=stored_provider,
        messages=[],
        context_messages=[],
        pending_user_message=None,
        save=lambda *a, **k: None,
    )
    captured = {}

    def _start_run(_s, **kwargs):
        captured.update(kwargs)
        return {"stream_id": "chat9687-stream"}

    monkeypatch.setattr(routes, "get_available_models", _catalog_stub)
    monkeypatch.setattr(routes, "get_active_profile_name", lambda: _PROFILE)
    monkeypatch.setattr(routes, "_get_or_materialize_session", lambda *_a, **_k: session)
    monkeypatch.setattr(routes, "_resolve_chat_workspace_with_recovery", lambda *_a, **_k: str(tmp_path))
    monkeypatch.setattr(routes, "_start_run", _start_run)
    monkeypatch.setattr(routes, "j", lambda _h, payload, **_k: payload)
    result = routes._handle_chat_start(
        None, {"session_id": session.session_id, "message": "continue", **body}
    )
    assert result == {"stream_id": "chat9687-stream"}, result
    return captured


def _drive_session_update(monkeypatch, *, stored_provider, body):
    """In-process POST /api/session/update for a session owned by ``_PROFILE``."""
    sid = f"update9687_{uuid.uuid4().hex[:8]}"
    session = Session(
        session_id=sid,
        title="t",
        model="m",
        model_provider=stored_provider,
        profile=_PROFILE,
    )
    session.save = MagicMock()
    monkeypatch.setattr(routes, "_resolve_context_length_for_session_model", lambda *a, **k: None)
    monkeypatch.setattr(routes, "get_available_models", _catalog_stub)
    try:
        with patch("api.routes._check_csrf", return_value=True), \
             patch("api.routes.read_body", return_value={"session_id": sid, "workspace": "/tmp", **body}), \
             patch("api.routes.get_session", return_value=session), \
             patch("api.routes.resolve_trusted_workspace", return_value="/tmp"), \
             patch("api.routes.j", side_effect=lambda h, payload, status=200: True):
            assert routes.handle_post(MagicMock(), urlparse("/api/session/update")) is True
    finally:
        # The route publishes the saved session into the shared cache.
        published = models.SESSIONS.pop(sid, None)
    assert published is session, "the route must have updated this very session"
    session.save.assert_called_once()
    return session


def _drive_session_new(monkeypatch, body):
    """In-process POST /api/session/new; returns the kwargs ``new_session`` got."""
    created = []

    class _NewSession:
        def __init__(self, profile):
            self.session_id = "new9687"
            self.profile = profile
            self.messages = []

        def compact(self):
            return {"session_id": self.session_id, "profile": self.profile}

    def _new_session(**kwargs):
        created.append(kwargs)
        return _NewSession(kwargs.get("profile"))

    handler = SimpleNamespace(command="POST", headers={})
    monkeypatch.setattr(routes, "get_available_models", _catalog_stub)
    monkeypatch.setattr(routes, "read_body", lambda _h: body)
    monkeypatch.setattr(routes, "_check_csrf", lambda _h: True)
    monkeypatch.setattr(routes, "_csrf_exempt_path", lambda _p: False)
    monkeypatch.setattr(routes, "_guard_request_session_visibility", lambda *_a, **_k: True)
    monkeypatch.setattr(routes, "new_session", _new_session)
    monkeypatch.setattr(routes, "j", lambda *_a, **_k: True)
    monkeypatch.setattr(routes, "bad", lambda _h, msg, code=400: pytest.fail(f"bad: {msg} {code}"))
    sessions_before = frozenset(models.SESSIONS)
    routes.handle_post(handler, urlparse("/api/session/new"))
    for sid in frozenset(models.SESSIONS) - sessions_before:
        models.SESSIONS.pop(sid, None)
    assert len(created) == 1
    return created[0]


# ── the cleaner is a pure normalizer ─────────────────────────────────────────────


@pytest.mark.parametrize("label", ["OpenAI Codex", "openai codex", "  OPENAI   codex "])
def test_clean_session_model_provider_does_not_map_labels(plain_config, label):
    """Every downstream re-clean must be a no-op for identities (master behaviour)."""
    assert routes._clean_session_model_provider(label) == label.strip().lower()


def test_repair_foreign_session_model_provider_keeps_a_preserved_custom_label(plain_config):
    """The repair step re-cleans its inputs without any profile config: it must not remap."""
    session = SimpleNamespace(model="m", model_provider="openai codex")
    provider = routes._repair_foreign_session_model_provider(
        session,
        requested_model="m",
        requested_provider="openai codex",
        resolved_model="m",
        resolved_provider="openai codex",
        explicit_model_pick=True,
        profile_provider="custom:openai-codex",
    )
    assert provider == "openai codex"


# ── the resolution boundary maps built-in labels ────────────────────────────────


@pytest.mark.parametrize("label", ["OpenAI Codex", "openai codex", "  OPENAI   codex "])
def test_resolution_boundary_maps_builtin_display_label(plain_config, label):
    with patch("api.routes.get_available_models", _catalog_stub):
        _model, provider, _changed = routes._resolve_compatible_session_model_state("gpt-5.5", label)
    assert provider == "openai-codex"


@pytest.mark.parametrize("label", ["OpenAI Codex", "openai codex"])
def test_session_update_model_state_persists_canonical_provider(plain_config, label):
    with patch("api.routes.get_available_models", _catalog_stub):
        model, provider = routes._session_model_state_from_request("gpt-5.5", label)
    assert (model, provider) == ("gpt-5.5", "openai-codex")


@pytest.mark.parametrize("label", ["OpenAI Codex", "openai codex"])
def test_session_route_update_writes_canonical_provider_on_session(plain_config, monkeypatch, label):
    """Reporter's sequence: custom:hog_local -> back to Codex via the 'OpenAI Codex' group."""
    monkeypatch.setattr(routes, "_resolve_context_length_for_session_model", lambda *a, **k: None)
    session = SimpleNamespace(
        model="hog-model",
        model_provider="custom:hog_local",
        last_used_model="hog-model",
        gateway_routing=None,
        gateway_routing_history=[],
        context_length=None,
        threshold_tokens=None,
        last_prompt_tokens=None,
    )
    with patch("api.routes.get_available_models", _catalog_stub):
        routes._invalidate_session_route_state_if_changed(
            session, model="gpt-5.5", provider=label,
        )
    assert session.model == "gpt-5.5"
    assert session.model_provider == "openai-codex"


@pytest.mark.parametrize("label", ["OpenAI Codex", "openai codex"])
def test_chat_start_resolution_chain_canonicalises_label_and_pick_signature(plain_config, label):
    """Mirror /api/chat/start: resolve -> repair -> explicit-pick signature."""
    profile_cfg = dict(_NO_CUSTOM_CONFIG)
    session = SimpleNamespace(model="gpt-5.5", model_provider="custom:hog_local")
    with patch("api.routes.get_available_models", _catalog_stub):
        model, provider, _normalized = routes._resolve_compatible_session_model_state(
            "gpt-5.5",
            label,
            profile_provider="openai-codex",
            profile_default_model="gpt-5.5",
            profile_config=profile_cfg,
            explicit_model_pick=True,
        )
        provider = routes._repair_foreign_session_model_provider(
            session,
            requested_model="gpt-5.5",
            requested_provider=label,
            resolved_model=model,
            resolved_provider=provider,
            explicit_model_pick=True,
            profile_provider="openai-codex",
        )
    assert (model, provider) == ("gpt-5.5", "openai-codex")
    assert model_explicit_pick_signature(model, provider) == "gpt-5.5\x1fopenai-codex"


def test_chat_start_heals_a_previously_poisoned_session_provider(plain_config):
    """A session already persisted as 'openai codex' resolves to openai-codex on the next send."""
    with patch("api.routes.get_available_models", _catalog_stub):
        model, provider, _normalized = routes._resolve_compatible_session_model_state(
            "gpt-5.5",
            "openai codex",  # chat/start falls back to the stored s.model_provider
            profile_provider="openai-codex",
            profile_default_model="gpt-5.5",
            profile_config=dict(_NO_CUSTOM_CONFIG),
        )
    assert (model, provider) == ("gpt-5.5", "openai-codex")


# ── route level: the session's OWNING profile config decides ───────────────────


@pytest.mark.parametrize("explicit", [True, False], ids=["explicit-pick", "follow-up"])
@pytest.mark.parametrize(
    "body",
    [{}, {"model": "m", "model_provider": "OpenAI Codex"}],
    ids=["stored-provider", "client-label"],
)
def test_chat_start_keeps_profile_custom_identity_through_repair(
    plain_config, profile_home, monkeypatch, tmp_path, explicit, body
):
    """Ambient config has no custom provider; the session's profile has one named 'OpenAI Codex'.

    Regression case: resolution preserved it, then
    ``_repair_foreign_session_model_provider`` re-cleaned it WITHOUT the profile
    config and ``_start_run`` received ``openai-codex``.
    """
    profile_home(_CUSTOM_LABEL_YAML)
    captured = _drive_chat_start(
        monkeypatch, tmp_path,
        stored_provider="openai codex",
        body={**body, "explicit_model_pick": explicit},
    )
    assert captured["model_provider"] == "openai codex"


def test_chat_start_heals_a_stored_poisoned_provider_end_to_end(
    plain_config, profile_home, monkeypatch, tmp_path
):
    profile_home(_PLAIN_YAML)
    captured = _drive_chat_start(
        monkeypatch, tmp_path, stored_provider="openai codex", body={},
    )
    assert captured["model_provider"] == "openai-codex"


def test_session_update_route_keeps_profile_custom_identity(plain_config, profile_home, monkeypatch):
    profile_home(_CUSTOM_LABEL_YAML)
    session = _drive_session_update(
        monkeypatch,
        stored_provider="custom:hog_local",
        body={"model": "m", "model_provider": "OpenAI Codex"},
    )
    assert session.model_provider == "openai codex"


def test_session_update_route_maps_label_when_profile_has_no_such_custom(
    plain_config, profile_home, monkeypatch
):
    profile_home(_PLAIN_YAML)
    session = _drive_session_update(
        monkeypatch,
        stored_provider="custom:hog_local",
        body={"model": "m", "model_provider": "OpenAI Codex"},
    )
    assert session.model_provider == "openai-codex"


def test_session_update_route_heals_a_stored_poisoned_provider(plain_config, profile_home, monkeypatch):
    """A model-only update re-resolves the stored provider and heals it."""
    profile_home(_PLAIN_YAML)
    session = _drive_session_update(
        monkeypatch, stored_provider="openai codex", body={"model": "m"},
    )
    assert session.model_provider == "openai-codex"


def test_session_new_route_resolves_against_the_requested_profile(plain_config, profile_home, monkeypatch):
    profile_home(_CUSTOM_LABEL_YAML)
    created = _drive_session_new(
        monkeypatch, {"profile": _PROFILE, "model": "m", "model_provider": "OpenAI Codex"},
    )
    assert created["model_provider"] == "openai codex"


def test_session_new_route_maps_label_for_a_profile_without_such_custom(
    plain_config, profile_home, monkeypatch
):
    profile_home(_PLAIN_YAML)
    created = _drive_session_new(
        monkeypatch, {"profile": _PROFILE, "model": "m", "model_provider": "OpenAI Codex"},
    )
    assert created["model_provider"] == "openai-codex"


def test_profile_without_config_file_still_maps_label(plain_config, profile_home, monkeypatch):
    """No config.yaml at all means nothing is configured there to protect."""
    profile_home(None)
    session = _drive_session_update(
        monkeypatch,
        stored_provider="custom:hog_local",
        body={"model": "m", "model_provider": "OpenAI Codex"},
    )
    assert session.model_provider == "openai-codex"


# ── guard rails: legitimate identities are preserved ───────────────────────────


@pytest.mark.parametrize(
    "custom_cfg",
    [
        {"custom_providers": [{"name": "OpenAI Codex", "base_url": "http://127.0.0.1:9/v1", "model": "m"}]},
        {"providers": {"openai codex": {"base_url": "http://127.0.0.1:9/v1", "model": "m"}}},
        {"providers": {"my-proxy": {"name": "OpenAI Codex", "base_url": "http://127.0.0.1:9/v1"}}},
    ],
    ids=["custom_providers-name", "providers-key", "providers-name"],
)
def test_configured_custom_provider_named_like_label_is_preserved(monkeypatch, custom_cfg):
    monkeypatch.setattr(config, "cfg", {**_NO_CUSTOM_CONFIG, **custom_cfg})
    with patch("api.routes.get_available_models", _catalog_stub):
        for label in ("OpenAI Codex", "openai codex"):
            assert routes._resolve_compatible_session_model_state("m", label)[1] == "openai codex"


def test_custom_provider_in_session_profile_config_is_preserved(plain_config):
    """The guard also honours the session's profile config, not only the active one."""
    profile_cfg = {
        **_NO_CUSTOM_CONFIG,
        "custom_providers": [{"name": "OpenAI Codex", "base_url": "http://127.0.0.1:9/v1", "model": "m"}],
    }
    with patch("api.routes.get_available_models", _catalog_stub):
        _model, provider, _normalized = routes._resolve_compatible_session_model_state(
            "m", "OpenAI Codex", profile_config=profile_cfg,
        )
    assert provider == "openai codex"


def test_builtin_settings_block_with_display_name_does_not_block_mapping(monkeypatch):
    """providers.openai-codex is the built-in's own settings, not a custom identity."""
    monkeypatch.setattr(
        config, "cfg", {**_NO_CUSTOM_CONFIG, "providers": {"openai-codex": {"name": "OpenAI Codex"}}},
    )
    with patch("api.routes.get_available_models", _catalog_stub):
        assert routes._resolve_compatible_session_model_state("m", "OpenAI Codex")[1] == "openai-codex"


@pytest.mark.parametrize(
    "value, expected",
    [
        ("custom:hog_local", "custom:hog_local"),
        ("openai-codex", "openai-codex"),
        ("OpenAI-Codex", "openai-codex"),
        ("Foo Bar", "foo bar"),
        ("OpenAI Codex Pro", "openai codex pro"),
        ("codex", "codex"),
        ("openai", "openai"),
        ("xai", "xai"),
        ("chatgpt", "chatgpt"),
        ("default", None),
        ("", None),
    ],
)
def test_non_label_values_are_unchanged(plain_config, value, expected):
    assert routes._clean_session_model_provider(value) == expected
    if expected and not expected.startswith("custom:"):
        with patch("api.routes.get_available_models", _catalog_stub):
            assert routes._resolve_compatible_session_model_state("m", value)[1] == expected


def test_qualified_custom_model_hint_keeps_custom_provider(plain_config):
    assert routes._clean_session_model_provider("@custom:hog_local:qwen3") == "custom:hog_local"


# ── every built-in display label round-trips ───────────────────────────────────


def _known_provider_tokens() -> set:
    known = set(config._PROVIDER_DISPLAY) | set(config._PROVIDER_MODELS)
    known |= set(config._PROVIDER_ALIASES) | set(config._PROVIDER_ALIASES.values())
    try:
        from hermes_cli.models import _PROVIDER_ALIASES as agent_aliases

        known |= set(agent_aliases) | set(agent_aliases.values())
    except Exception:
        pass
    return known


def _label_key(value) -> str:
    return " ".join(str(value or "").split()).lower()


@pytest.mark.parametrize("provider_id", sorted(config._PROVIDER_DISPLAY))
def test_every_builtin_display_label_round_trips_to_its_id(plain_config, provider_id):
    label = config._PROVIDER_DISPLAY[provider_id]
    key = _label_key(label)
    if key == provider_id:
        pytest.skip(f"label {label!r} already equals its id")
    if key in _known_provider_tokens():
        pytest.skip(f"label {label!r} is itself a known provider id/alias; never remapped")
    same_label = [pid for pid, lbl in config._PROVIDER_DISPLAY.items() if _label_key(lbl) == key]
    if len(same_label) != 1:
        pytest.skip(f"label {label!r} is ambiguous across {same_label}")
    with patch("api.routes.get_available_models", _catalog_stub):
        for value in (label, key):
            assert routes._resolve_compatible_session_model_state("m", value)[1] == provider_id
