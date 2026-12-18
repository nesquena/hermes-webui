"""Regression tests for #9687 — a built-in provider's display label persisted as model_provider.

The model picker groups Codex models under the display label ``"OpenAI Codex"``
(``_PROVIDER_DISPLAY["openai-codex"]``). When that label (or its lowercased,
space-separated form ``"openai codex"``) reached the server as a session
``model_provider``, the session persisted ``"openai codex"`` and the Agent
failed with a fake ``OPENAI CODEX_API_KEY`` error.

The fix maps an EXACT built-in display label back to its provider id ONCE, at
the session model resolution boundary (``_resolve_compatible_session_model_state``),
and only on a positive rule: the id must be the session's OWNING profile's own
configured provider (``model.provider``; the Agent's managed config overlay wins
when it sets one), and no entry in the active config, the owning profile's config or
the managed overlay may be named like the label (including any ``providers:`` or legacy
``custom_providers`` entry with an endpoint whose key or name matches once a leading
``custom:`` is dropped and spaces, underscores and dashes are folded; a legacy entry
named like the built-in id itself does not count). Everything else keeps the stored
value, as on master: a label for any other
provider, an unset or ``auto`` provider, an alias spelling, an unreadable config or
managed overlay, a managed overlay that sets the provider in a shape not read here,
no importable Agent reader, and any model that is not a bare id.
``_clean_session_model_provider`` stays a pure normalizer, so the re-cleans
downstream of resolution (``_repair_foreign_session_model_provider``, persistence)
can never remap a value the boundary kept. Session writes pass the owner's config
to the label check only, so the model repairs keep their pre-#9687 behaviour on
writes.
"""

import copy
import inspect
import sys
import types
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
_URL = "http://127.0.0.1:9/v1"
_PLAIN_YAML = "model:\n  provider: openai-codex\n  default: gpt-5.5\n"
_OPENROUTER_YAML = "model:\n  provider: openrouter\n  default: gpt-5.5\n"
# A custom provider named like the label, under a custom default provider.
_CUSTOM_LABEL_YAML = (
    "model:\n"
    "  provider: custom:openai-codex\n"
    "  default: m\n"
    "custom_providers:\n"
    "  - name: OpenAI Codex\n"
    "    base_url: http://127.0.0.1:9/v1\n"
    "    model: m\n"
)
# The same custom provider while the profile's configured provider IS openai-codex:
# only the custom-entry check keeps the label.
_CODEX_WITH_CUSTOM_LABEL_YAML = (
    "model:\n"
    "  provider: openai-codex\n"
    "  default: m\n"
    "custom_providers:\n"
    "  - name: OpenAI Codex\n"
    "    base_url: http://127.0.0.1:9/v1\n"
    "    model: m\n"
)


class _ManagedReader:
    """Stand-in for ``hermes_cli.managed_scope.load_managed_config``: returns ``overlay`` (or
    raises ``error``) and records each call's keyword arguments."""

    def __init__(self, module, original):
        self.module, self.original = module, original
        self.overlay, self.error, self.calls = {}, None, []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.overlay


@pytest.fixture(autouse=True)
def managed(monkeypatch):
    """Every test reads the managed overlay through this stand-in (an empty overlay unless the
    test sets one), so the rule is exercised the same way with any Agent and with none. The
    real reader stays reachable as ``managed.original``."""
    try:
        import hermes_cli.managed_scope as module
    except Exception:
        module = types.ModuleType("hermes_cli.managed_scope")
        monkeypatch.setitem(sys.modules, "hermes_cli.managed_scope", module)
    reader = _ManagedReader(module, getattr(module, "load_managed_config", None))
    monkeypatch.setattr(module, "load_managed_config", reader, raising=False)
    return reader


@pytest.fixture(autouse=True)
def plugin_providers_without_agent(monkeypatch):
    """Without an Agent the ``providers`` package is absent, and the mapper then keeps every value
    (it can't rule out a plugin alias). Give such runs an empty plugin list so the rule is exercised
    the same way with any Agent and with none; a real Agent's own list is left untouched."""
    try:
        import providers  # noqa: F401
    except Exception:
        module = types.ModuleType("providers")
        module.list_providers = lambda: []
        monkeypatch.setitem(sys.modules, "providers", module)


@pytest.fixture
def plain_config(monkeypatch):
    """Active (ambient) config: configured provider openai-codex, no custom providers."""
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


def _resolved_provider(monkeypatch, active_cfg, label, model="m", **kwargs):
    monkeypatch.setattr(config, "cfg", active_cfg)
    with patch("api.routes.get_available_models", _catalog_stub):
        return routes._resolve_compatible_session_model_state(model, label, **kwargs)[1]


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


# ── the reporter's case: the label of the profile's own provider maps ──────────


@pytest.mark.parametrize("label", ["OpenAI Codex", "openai codex", "  OPENAI   codex "])
def test_resolution_boundary_maps_builtin_display_label(plain_config, label):
    with patch("api.routes.get_available_models", _catalog_stub):
        model, provider, _changed = routes._resolve_compatible_session_model_state("gpt-5.5", label)
    assert (model, provider) == ("gpt-5.5", "openai-codex")


@pytest.mark.parametrize("label", ["openai codex", "OpenAI Codex"])
def test_reporter_case_maps_through_the_owning_profile_config(monkeypatch, label):
    """Profile model.provider openai-codex, stored label, bare model gpt-5.5."""
    owner = {"model": {"provider": "openai-codex", "default": "gpt-5.5"}}
    with patch("api.routes.get_available_models", _catalog_stub):
        monkeypatch.setattr(config, "cfg", {"model": {"provider": "openrouter", "default": "x"}})
        resolved = routes._resolve_compatible_session_model_state(
            "gpt-5.5", label, profile_provider=None, profile_default_model="gpt-5.5", profile_config=owner,
        )
    assert resolved[:2] == ("gpt-5.5", "openai-codex")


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


# ── the positive rule: only the profile's OWN configured provider ──────────────


@pytest.mark.parametrize("configured", ["openrouter", "anthropic", "custom:openai-codex", "moa"])
def test_a_label_for_another_provider_than_the_configured_one_is_kept(monkeypatch, configured):
    active = {"model": {"provider": configured, "default": "gpt-5.5"}}
    for label in ("openai codex", "OpenAI Codex"):
        assert _resolved_provider(monkeypatch, active, label, model="gpt-5.5") == "openai codex"
        assert config._builtin_provider_id_for_display_label(label) is None


_UNSET_SECTIONS = [
    {"provider": "auto", "base_url": _URL},
    {"provider": "", "base_url": _URL},
    {"provider": "  AUTO ", "base_url": _URL},
    {"base_url": _URL},
    {"provider": None, "base_url": _URL},
    {"provider": "auto"},
    {"provider": "auto", "base_url": "  "},
    {"provider": ""},
    {},
]
_UNSET_IDS = ["auto-url", "empty-url", "auto-spaced-url", "unset-url", "null-url",
              "auto", "auto-blank-url", "empty", "unset"]


@pytest.mark.parametrize("model_section", _UNSET_SECTIONS, ids=_UNSET_IDS)
@pytest.mark.parametrize("label", ["OpenAI Codex", "LM Studio", "Mixture of Agents"])
def test_an_unset_or_auto_configured_provider_keeps_the_value(monkeypatch, model_section, label):
    """With or without ``model.base_url``: no configured provider equals a built-in id."""
    active = {"model": {"default": "m", **model_section}}
    assert _resolved_provider(monkeypatch, active, label) == label.lower()


@pytest.mark.parametrize("active", [{}, {"model": "gpt-5.5"}, {"model": None}], ids=["no-model", "bare-model", "null"])
def test_a_config_without_a_model_section_keeps_the_value(monkeypatch, active):
    assert _resolved_provider(monkeypatch, active, "OpenAI Codex") == "openai codex"


@pytest.mark.parametrize("configured", ["chatgpt", "chatgpt-codex", "openai_codex", "openai codex", "codex"])
def test_an_alias_spelling_of_the_configured_provider_keeps_the_value(monkeypatch, configured):
    """Exact id equality only: an alias spelling keeps master behaviour."""
    active = {"model": {"provider": configured, "default": "gpt-5.5"}}
    assert _resolved_provider(monkeypatch, active, "OpenAI Codex", model="gpt-5.5") == "openai codex"


@pytest.mark.parametrize("configured", ["openai-codex", "OpenAI-Codex", "  openai-codex  "])
def test_the_configured_provider_is_compared_lowercased_and_stripped(monkeypatch, configured):
    active = {"model": {"provider": configured, "default": "gpt-5.5"}}
    assert _resolved_provider(monkeypatch, active, "OpenAI Codex", model="gpt-5.5") == "openai-codex"


@pytest.mark.parametrize(
    "model_section",
    [{"provider": "openai-codex", "base_url": _URL}, {"provider": "openai-codex"}],
    ids=["with-base-url", "without-base-url"],
)
def test_the_configured_provider_maps_with_or_without_its_own_base_url(monkeypatch, model_section):
    active = {"model": {"default": "m", **model_section}}
    assert _resolved_provider(monkeypatch, active, "OpenAI Codex") == "openai-codex"


# ── the OWNING profile's config decides, not the active one ────────────────────


def test_the_owner_config_decides_over_the_active_config(monkeypatch):
    monkeypatch.setattr(config, "cfg", {"model": {"provider": "openrouter"}})
    assert config._builtin_provider_id_for_display_label("OpenAI Codex", {"model": {"provider": "openai-codex"}}) \
        == "openai-codex"
    monkeypatch.setattr(config, "cfg", dict(_NO_CUSTOM_CONFIG))
    assert config._builtin_provider_id_for_display_label("OpenAI Codex", {"model": {"provider": "openrouter"}}) is None


def test_an_empty_owner_config_is_not_replaced_by_the_active_one(plain_config):
    """Only a missing owner config (None) falls back to the active config."""
    assert config._builtin_provider_id_for_display_label("OpenAI Codex", {}) is None
    assert config._builtin_provider_id_for_display_label("OpenAI Codex", None) == "openai-codex"


def test_chat_start_heals_a_stored_poisoned_provider_end_to_end(
    plain_config, profile_home, monkeypatch, tmp_path
):
    profile_home(_PLAIN_YAML)
    captured = _drive_chat_start(
        monkeypatch, tmp_path, stored_provider="openai codex", body={},
    )
    assert captured["model_provider"] == "openai-codex"


def test_chat_start_keeps_the_label_when_the_owner_configures_another_provider(
    plain_config, profile_home, monkeypatch, tmp_path
):
    profile_home(_OPENROUTER_YAML)
    captured = _drive_chat_start(
        monkeypatch, tmp_path, stored_provider="openai codex", body={},
    )
    assert captured["model_provider"] == "openai codex"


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


@pytest.mark.parametrize(
    "active_provider, owner_yaml, expected",
    [("openrouter", _PLAIN_YAML, "openai-codex"), ("openai-codex", _OPENROUTER_YAML, "openai codex")],
    ids=["owner-configures-codex", "only-active-configures-codex"],
)
def test_session_update_route_uses_the_owning_profile_config(
    profile_home, monkeypatch, active_provider, owner_yaml, expected
):
    monkeypatch.setattr(config, "cfg", {"model": {"provider": active_provider, "default": "gpt-5.5"}})
    profile_home(owner_yaml)
    session = _drive_session_update(
        monkeypatch,
        stored_provider="custom:hog_local",
        body={"model": "m", "model_provider": "OpenAI Codex"},
    )
    assert session.model_provider == expected


@pytest.mark.parametrize(
    "active_provider, owner_yaml, expected",
    [("openrouter", _PLAIN_YAML, "openai-codex"), ("openai-codex", _OPENROUTER_YAML, "openai codex")],
    ids=["owner-configures-codex", "only-active-configures-codex"],
)
def test_session_new_route_uses_the_requested_profile_config(
    profile_home, monkeypatch, active_provider, owner_yaml, expected
):
    monkeypatch.setattr(config, "cfg", {"model": {"provider": active_provider, "default": "gpt-5.5"}})
    profile_home(owner_yaml)
    created = _drive_session_new(
        monkeypatch, {"profile": _PROFILE, "model": "m", "model_provider": "OpenAI Codex"},
    )
    assert created["model_provider"] == expected


def test_session_new_route_maps_label_for_a_profile_without_such_custom(
    plain_config, profile_home, monkeypatch
):
    profile_home(_PLAIN_YAML)
    created = _drive_session_new(
        monkeypatch, {"profile": _PROFILE, "model": "m", "model_provider": "OpenAI Codex"},
    )
    assert created["model_provider"] == "openai-codex"


def test_profile_without_config_file_falls_back_to_the_active_config(plain_config, profile_home, monkeypatch):
    """No config.yaml for the owner: the active config (openai-codex here) is the one checked."""
    profile_home(None)
    session = _drive_session_update(
        monkeypatch,
        stored_provider="custom:hog_local",
        body={"model": "m", "model_provider": "OpenAI Codex"},
    )
    assert session.model_provider == "openai-codex"


# ── a custom entry named like the label keeps the value ────────────────────────


@pytest.mark.parametrize("owner_yaml", [_CUSTOM_LABEL_YAML, _CODEX_WITH_CUSTOM_LABEL_YAML],
                         ids=["custom-default", "codex-default"])
@pytest.mark.parametrize("explicit", [True, False], ids=["explicit-pick", "follow-up"])
@pytest.mark.parametrize(
    "body",
    [{}, {"model": "m", "model_provider": "OpenAI Codex"}],
    ids=["stored-provider", "client-label"],
)
def test_chat_start_keeps_profile_custom_identity_through_repair(
    plain_config, profile_home, monkeypatch, tmp_path, explicit, body, owner_yaml
):
    """Ambient config has no custom provider; the session's profile has one named 'OpenAI Codex'.

    Regression case: resolution preserved it, then
    ``_repair_foreign_session_model_provider`` re-cleaned it WITHOUT the profile
    config and ``_start_run`` received ``openai-codex``.
    """
    profile_home(owner_yaml)
    captured = _drive_chat_start(
        monkeypatch, tmp_path,
        stored_provider="openai codex",
        body={**body, "explicit_model_pick": explicit},
    )
    assert captured["model_provider"] == "openai codex"


@pytest.mark.parametrize("owner_yaml", [_CUSTOM_LABEL_YAML, _CODEX_WITH_CUSTOM_LABEL_YAML],
                         ids=["custom-default", "codex-default"])
def test_session_update_route_keeps_profile_custom_identity(plain_config, profile_home, monkeypatch, owner_yaml):
    profile_home(owner_yaml)
    session = _drive_session_update(
        monkeypatch,
        stored_provider="custom:hog_local",
        body={"model": "m", "model_provider": "OpenAI Codex"},
    )
    assert session.model_provider == "openai codex"


@pytest.mark.parametrize("owner_yaml", [_CUSTOM_LABEL_YAML, _CODEX_WITH_CUSTOM_LABEL_YAML],
                         ids=["custom-default", "codex-default"])
def test_session_new_route_resolves_against_the_requested_profile(plain_config, profile_home, monkeypatch,
                                                                    owner_yaml):
    profile_home(owner_yaml)
    created = _drive_session_new(
        monkeypatch, {"profile": _PROFILE, "model": "m", "model_provider": "OpenAI Codex"},
    )
    assert created["model_provider"] == "openai codex"


@pytest.mark.parametrize(
    "custom_cfg",
    [
        {"custom_providers": [{"name": "OpenAI Codex", "base_url": _URL, "model": "m"}]},
        {"providers": {"openai codex": {"base_url": _URL, "model": "m"}}},
        {"providers": {"my-proxy": {"name": "OpenAI Codex", "base_url": _URL}}},
    ],
    ids=["custom_providers-name", "providers-key", "providers-name"],
)
def test_configured_custom_provider_named_like_label_is_preserved(monkeypatch, custom_cfg):
    """The active config configures openai-codex AND a custom entry named like its label."""
    monkeypatch.setattr(config, "cfg", {**_NO_CUSTOM_CONFIG, **custom_cfg})
    with patch("api.routes.get_available_models", _catalog_stub):
        for label in ("OpenAI Codex", "openai codex"):
            assert routes._resolve_compatible_session_model_state("m", label)[1] == "openai codex"


def test_custom_provider_in_session_profile_config_is_preserved(plain_config):
    """The guard also honours the session's profile config, not only the active one."""
    profile_cfg = {
        **_NO_CUSTOM_CONFIG,
        "custom_providers": [{"name": "OpenAI Codex", "base_url": _URL, "model": "m"}],
    }
    with patch("api.routes.get_available_models", _catalog_stub):
        _model, provider, _normalized = routes._resolve_compatible_session_model_state(
            "m", "OpenAI Codex", profile_config=profile_cfg,
        )
    assert provider == "openai codex"


def test_a_custom_entry_in_the_active_config_keeps_the_owners_label(monkeypatch):
    """The owner configures openai-codex; a custom entry named like the label in the ACTIVE config
    still keeps the value."""
    monkeypatch.setattr(config, "cfg", {
        "model": {"provider": "openrouter"},
        "custom_providers": [{"name": "OpenAI Codex", "base_url": _URL}],
    })
    assert config._builtin_provider_id_for_display_label("OpenAI Codex", dict(_NO_CUSTOM_CONFIG)) is None


def test_builtin_settings_block_with_display_name_does_not_block_mapping(monkeypatch):
    """providers.openai-codex is the built-in's own settings, not a custom identity."""
    monkeypatch.setattr(
        config, "cfg", {**_NO_CUSTOM_CONFIG, "providers": {"openai-codex": {"name": "OpenAI Codex"}}},
    )
    with patch("api.routes.get_available_models", _catalog_stub):
        assert routes._resolve_compatible_session_model_state("m", "OpenAI Codex")[1] == "openai-codex"


# ── independent review 6392945181: entries the Agent reaches from the spaced spelling ────────
# The profile configures openai-codex, so a label of any other built-in is kept by the
# positive rule; the two entries the Agent never routes the label to still let it map.

_AGENT_ROUTES = [
    ({"providers": {"lm-studio": {"base_url": _URL, "model": "m"}}}, "LM Studio", "lm studio"),
    ({"providers": {"nous-portal": {"base_url": _URL, "model": "m"}}}, "Nous Portal", "nous portal"),
    ({"providers": {"aws-bedrock": {"base_url": _URL, "model": "m"}}}, "AWS Bedrock", "aws bedrock"),
    ({"custom_providers": [{"name": "nvidia-nim", "base_url": _URL, "model": "m"}]}, "NVIDIA NIM", "nvidia nim"),
    ({"providers": {"lm-studio": {"baseUrl": _URL}}}, "LM Studio", "lm studio"),
    ({"providers": {"custom:lm-studio": {"base_url": _URL}}}, "LM Studio", "lm studio"),
    ({"providers": {"proxy": {"name": "custom:lm-studio", "base_url": _URL}}}, "LM Studio", "lm studio"),
    ({"custom_providers": [{"name": "custom:lm-studio", "base_url": _URL}]}, "LM Studio", "lm studio"),
    ({"custom_providers": [{"name": "lm-studio", "baseUrl": _URL}]}, "LM Studio", "lm studio"),
]
_AGENT_ROUTE_IDS = [
    "providers-lm-studio", "providers-nous-portal", "providers-aws-bedrock", "legacy-nvidia-nim",
    "providers-baseUrl", "providers-custom-key", "providers-custom-name", "legacy-custom-name", "legacy-baseUrl",
]


@pytest.mark.parametrize("custom_cfg, label, kept", _AGENT_ROUTES, ids=_AGENT_ROUTE_IDS)
def test_custom_entry_the_agent_routes_to_is_preserved(monkeypatch, custom_cfg, label, kept):
    assert _resolved_provider(monkeypatch, {**_NO_CUSTOM_CONFIG, **custom_cfg}, label) == kept


@pytest.mark.parametrize(
    "custom_cfg",
    [
        {"custom_providers": [{"name": "openai-codex", "base_url": _URL, "model": "m"}]},
        {"providers": {"openai-codex": {"name": "OpenAI Codex"}}},
    ],
    ids=["legacy-entry-named-like-the-id", "builtin-settings-block-without-endpoint"],
)
def test_entry_the_agent_does_not_route_to_still_maps(monkeypatch, custom_cfg):
    assert _resolved_provider(monkeypatch, {**_NO_CUSTOM_CONFIG, **custom_cfg}, "OpenAI Codex") == "openai-codex"


# ── a providers: entry with an endpoint, named like the label once spellings are folded ──
# On the current Agent, with model.provider lmstudio and providers.lm-studio carrying a base_url,
# a stored "lm studio" reaches that endpoint while "lmstudio" reaches the built-in's default one,
# so the label is kept. Without an endpoint "lm studio" is an unknown provider and still maps.

_LMSTUDIO_CONFIGURED = {"model": {"provider": "lmstudio", "default": "m"}}


@pytest.mark.parametrize(
    "providers",
    [
        {"lm-studio": {"base_url": _URL, "model": "m"}},
        {"lm_studio": {"url": _URL}},
        {"LM-Studio": {"api": _URL}},
        {"lm__studio": {"base_url": _URL}},
        {"proxy": {"name": "LM_Studio", "base_url": _URL}},
        {"proxy": {"name": "lm - studio", "url": _URL}},
        {"Custom:LM_Studio": {"api": _URL}},
    ],
    ids=["lm-studio-base_url", "lm_studio-url", "LM-Studio-api", "double-underscore", "name-underscored",
         "name-spaced-dash", "custom-prefix-underscored"],
)
@pytest.mark.parametrize("label", ["lm studio", "LM Studio", "  lm   studio "])
def test_a_providers_entry_with_an_endpoint_named_like_the_label_keeps_it(monkeypatch, providers, label):
    active = {**_LMSTUDIO_CONFIGURED, "providers": providers}
    assert _resolved_provider(monkeypatch, active, label) == label.strip().lower()


@pytest.mark.parametrize(
    "providers",
    [
        {"lm-studio": {"model": "m"}},
        {"lm-studio": {"base_url": "", "url": "  ", "api": None}},
        {"lm-studio": {"name": "lm-studio", "default_model": "m"}},
        {"lmstudio": {"base_url": _URL}},
        {"lm-studio": _URL},
    ],
    ids=["no-endpoint", "blank-endpoints", "named-settings-block", "unfolded-id-key", "not-a-mapping"],
)
def test_a_providers_entry_without_an_endpoint_still_maps(monkeypatch, providers):
    """No endpoint (or a key that is not the label's spelling): "lm studio" is an unknown
    provider to the Agent, so it maps to the configured lmstudio."""
    active = {**_LMSTUDIO_CONFIGURED, "providers": providers}
    assert _resolved_provider(monkeypatch, active, "lm studio") == "lmstudio"


@pytest.mark.parametrize("source", ["active", "owner", "managed"])
def test_the_folded_endpoint_rule_reads_every_config(monkeypatch, managed, source):
    entry = {"providers": {"lm-studio": {"base_url": _URL}}}
    active, owner = dict(_LMSTUDIO_CONFIGURED), dict(_LMSTUDIO_CONFIGURED)
    if source == "active":
        active.update(entry)
    elif source == "owner":
        owner.update(entry)
    else:
        managed.overlay = entry
    monkeypatch.setattr(config, "cfg", active)
    assert config._builtin_provider_id_for_display_label("lm studio", owner) is None
    managed.overlay = {}
    monkeypatch.setattr(config, "cfg", dict(_LMSTUDIO_CONFIGURED))
    assert config._builtin_provider_id_for_display_label("lm studio", dict(_LMSTUDIO_CONFIGURED)) == "lmstudio"


@pytest.mark.parametrize(
    "block, expected",
    [
        ({"base_url": _URL}, "openai codex"),
        ({"url": _URL}, "openai codex"),
        ({"api": _URL}, "openai codex"),
        ({"name": "OpenAI Codex", "base_url": "  "}, "openai-codex"),
    ],
    ids=["base_url", "url", "api", "blank-base_url"],
)
def test_a_builtin_keyed_entry_counts_only_with_an_endpoint(monkeypatch, block, expected):
    """providers.openai-codex with its own endpoint: the Agent sends "openai codex" there, so it
    is kept; the same block without an endpoint is the built-in's settings and still maps."""
    active = {**_NO_CUSTOM_CONFIG, "providers": {"openai-codex": block}}
    assert _resolved_provider(monkeypatch, active, "OpenAI Codex") == expected


def test_session_update_route_keeps_a_label_the_owners_endpoint_entry_matches(plain_config, profile_home,
                                                                               monkeypatch):
    profile_home(
        "model:\n  provider: lmstudio\n  default: m\nproviders:\n  lm-studio:\n"
        "    base_url: http://127.0.0.1:9/v1\n"
    )
    session = _drive_session_update(
        monkeypatch, stored_provider="custom:hog_local", body={"model": "m", "model_provider": "LM Studio"},
    )
    assert session.model_provider == "lm studio"


# ── the same rule over 'custom:' names, camelCase endpoints and legacy entries ──────────────
# With the configured provider being the label's own built-in, the current Agent routes the stored
# label to each of these user entries (each checked in an isolated home), so the label is kept.
# A legacy entry named like the built-in id is the exception: that name is the built-in's, the
# Agent never routes the label there, so the label still maps.

_NVIDIA_CONFIGURED = {"model": {"provider": "nvidia", "default": "m"}}
_RESIDUAL_SHAPES = [
    (_LMSTUDIO_CONFIGURED, {"providers": {"lm-studio": {"baseUrl": _URL}}}, "LM Studio"),
    (_LMSTUDIO_CONFIGURED, {"providers": {"custom:lm-studio": {"base_url": _URL}}}, "LM Studio"),
    (_LMSTUDIO_CONFIGURED, {"providers": {"proxy": {"name": "custom:lm-studio", "base_url": _URL}}}, "LM Studio"),
    (_LMSTUDIO_CONFIGURED, {"custom_providers": [{"name": "lm-studio", "base_url": _URL}]}, "LM Studio"),
    (_LMSTUDIO_CONFIGURED, {"custom_providers": [{"name": "lm-studio", "baseUrl": _URL}]}, "LM Studio"),
    (_LMSTUDIO_CONFIGURED, {"custom_providers": [{"name": "custom:lm-studio", "base_url": _URL}]}, "LM Studio"),
    (_NVIDIA_CONFIGURED, {"custom_providers": [{"name": "nvidia-nim", "base_url": _URL}]}, "NVIDIA NIM"),
    (_LMSTUDIO_CONFIGURED, {"custom_providers": [{"name": "Custom:LM-Studio", "url": _URL}]}, "LM Studio"),
]
_RESIDUAL_IDS = ["providers-baseUrl", "providers-key-custom-prefix", "providers-name-custom-prefix",
                 "legacy-lm-studio-base_url", "legacy-lm-studio-baseUrl", "legacy-name-custom-prefix",
                 "legacy-nvidia-nim", "legacy-name-custom-prefix-mixed-case"]


@pytest.mark.parametrize("configured, entries, label", _RESIDUAL_SHAPES, ids=_RESIDUAL_IDS)
def test_a_custom_or_legacy_entry_the_agent_routes_the_label_to_keeps_it(monkeypatch, configured, entries, label):
    assert _resolved_provider(monkeypatch, {**configured, **entries}, label) == label.lower()


@pytest.mark.parametrize("source", ["active", "owner", "managed"])
def test_the_legacy_endpoint_rule_reads_every_config(monkeypatch, managed, source):
    entry = {"custom_providers": [{"name": "custom:lm-studio", "baseUrl": _URL}]}
    active, owner = dict(_LMSTUDIO_CONFIGURED), dict(_LMSTUDIO_CONFIGURED)
    if source == "active":
        active.update(entry)
    elif source == "owner":
        owner.update(entry)
    else:
        managed.overlay = entry
    monkeypatch.setattr(config, "cfg", active)
    assert config._builtin_provider_id_for_display_label("lm studio", owner) is None
    managed.overlay = {}
    monkeypatch.setattr(config, "cfg", dict(_LMSTUDIO_CONFIGURED))
    assert config._builtin_provider_id_for_display_label("lm studio", dict(_LMSTUDIO_CONFIGURED)) == "lmstudio"


@pytest.mark.parametrize(
    "entries",
    [
        {"custom_providers": [{"name": "lm-studio", "model": "m"}]},
        {"custom_providers": [{"name": "lm-studio", "base_url": "  ", "baseUrl": ""}]},
        {"custom_providers": [{"name": "lmstudio", "base_url": _URL}]},
        {"providers": {"custom:lmstudio": {"base_url": _URL}}},
        {"custom_providers": [{"name": "Lab", "provider_key": "lm-studio", "url": _URL}]},
    ],
    ids=["legacy-no-endpoint", "legacy-blank-endpoints", "legacy-unfolded-id-name", "providers-custom-id-key",
         "legacy-provider_key-only"],
)
def test_an_entry_without_an_endpoint_or_another_identity_still_maps(monkeypatch, entries):
    """No endpoint, or an identity that is not the label's: the Agent rejects "lm studio" as an
    unknown provider, so it maps. A legacy entry's own ``provider_key`` is not an identity: the
    Agent's legacy list view drops it."""
    assert _resolved_provider(monkeypatch, {**_LMSTUDIO_CONFIGURED, **entries}, "LM Studio") == "lmstudio"


@pytest.mark.parametrize(
    "entry",
    [
        {"name": "openai-codex", "base_url": _URL},
        {"name": "openai_codex", "baseUrl": _URL},
        {"name": "custom:openai-codex", "url": _URL},
        {"name": "Lab", "provider_key": "openai-codex", "api": _URL},
    ],
    ids=["legacy-id-name", "legacy-id-underscored", "legacy-id-custom-prefix", "legacy-id-provider_key"],
)
def test_a_legacy_entry_named_like_the_builtin_id_still_maps(monkeypatch, entry):
    """The Agent never routes "openai codex" to a legacy entry named like the openai-codex id."""
    active = {**_NO_CUSTOM_CONFIG, "custom_providers": [entry]}
    assert _resolved_provider(monkeypatch, active, "OpenAI Codex") == "openai-codex"


# ── the Agent's managed config overlay ──────────────────────────────────────────


def test_the_managed_overlay_is_read_in_strict_mode(plain_config, managed):
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") == "openai-codex"
    assert managed.calls == [{"strict": True}]


@pytest.mark.parametrize(
    "profile_provider, overlay_provider, expected",
    [
        ("openrouter", "openai-codex", "openai-codex"),
        ("openai-codex", "openrouter", None),
        (None, "openai-codex", "openai-codex"),
        ("openai-codex", "auto", None),
        ("openai-codex", "", None),
        ("openai-codex", None, None),
    ],
    ids=["overlay-sets-codex", "overlay-sets-other", "profile-unset", "overlay-auto", "overlay-empty",
         "overlay-null"],
)
def test_a_managed_model_provider_wins_over_the_profiles(plain_config, managed, profile_provider,
                                                          overlay_provider, expected):
    managed.overlay = {"model": {"provider": overlay_provider}}
    owner = {"model": {"provider": profile_provider, "default": "gpt-5.5"}}
    assert config._builtin_provider_id_for_display_label("OpenAI Codex", owner) == expected


@pytest.mark.parametrize(
    "overlay",
    [{"model": {"default": "gpt-5.5"}}, {"model": {}}, {"terminal": {"backend": "local"}}],
    ids=["model-without-provider", "empty-model", "other-keys"],
)
def test_a_managed_overlay_that_does_not_set_the_provider_leaves_the_profiles(plain_config, managed, overlay):
    managed.overlay = overlay
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") == "openai-codex"


@pytest.mark.parametrize(
    "overlay",
    [
        {"provider": "openai-codex"},
        {"provider": "moa"},
        {"provider": ""},
        {"provider": None, "model": {"provider": "openai-codex"}},
        {"model": "gpt-5.5"},
        {"model": None},
        {"model": ["gpt-5.5"]},
        {"model": {"default": {"model": "gpt-5.5", "provider": "openai-codex"}}},
        {"model": {"default": {"model": "gpt-5.5"}}},
        {"model": {"provider": "openai-codex", "default": {"model": "gpt-5.5"}}},
        {"model": {"model": {"provider": "moa"}}},
        {"model": {"name": {"provider": "moa"}}},
    ],
    ids=["root-codex", "root-moa", "root-empty", "root-null-with-model-provider", "model-str", "model-null",
         "model-list", "default-dict-codex", "default-dict-no-provider", "default-dict-with-provider",
         "model-model-dict", "model-name-dict"],
)
def test_a_managed_provider_shape_not_read_here_keeps_the_value(plain_config, managed, monkeypatch, overlay):
    """A root-level ``provider``, a ``model`` that is not a mapping, or a mapping under
    ``model.default`` (or its ``model``/``name`` aliases): the Agent can lift a provider out of
    each, so the configured provider can't be told for certain and the value is kept."""
    managed.overlay = overlay
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None
    assert _resolved_provider(monkeypatch, dict(_NO_CUSTOM_CONFIG), "OpenAI Codex") == "openai codex"


@pytest.mark.parametrize(
    "overlay",
    [
        {"providers": {"moa-proxy": {"name": "Mixture of Agents", "base_url": _URL, "default_model": "m"}}},
        {"custom_providers": [{"name": "Mixture of Agents", "base_url": _URL}]},
        {"model": {"provider": "moa"}, "custom_providers": [{"name": "Mixture of Agents", "base_url": _URL}]},
    ],
    ids=["providers-name", "custom_providers-name", "with-managed-moa-provider"],
)
def test_a_managed_custom_provider_named_like_the_label_keeps_the_value(plain_config, managed, overlay):
    """Review round 11: a managed-only custom provider named 'Mixture of Agents' must not become
    ``moa``, even where the profile's configured provider is moa."""
    owner = {"model": {"provider": "moa", "default": "m"}}
    managed.overlay = overlay
    assert config._builtin_provider_id_for_display_label("mixture of agents", owner) is None
    managed.overlay = {}
    assert config._builtin_provider_id_for_display_label("mixture of agents", owner) == "moa"   # control


@pytest.mark.parametrize(
    "profile_entry, overlay",
    [
        ({"moa": {"name": "Mixture of Agents"}}, {"providers": {"moa": {"base_url": _URL}}}),
        ({"moa": {"base_url": _URL}}, {"providers": {"moa": {"name": "Mixture of Agents"}}}),
    ],
    ids=["name-in-profile-endpoint-managed", "endpoint-in-profile-name-managed"],
)
@pytest.mark.parametrize("layer", ["owner", "active"])
def test_a_custom_entry_split_across_profile_and_managed_layers_keeps_the_value(
    monkeypatch, managed, profile_entry, overlay, layer
):
    """Review round 12 (1): the Agent deep-merges the managed overlay into the profile config, so
    a providers.moa entry whose name and endpoint sit in different layers is one custom endpoint
    named like the label. Neither layer alone has both; the merged copy does, so it is kept."""
    plain = {"model": {"provider": "moa", "default": "m"}}
    split = {**plain, "providers": profile_entry}
    owner, active = (split, dict(plain)) if layer == "owner" else (dict(plain), split)
    monkeypatch.setattr(config, "cfg", active)
    managed.overlay = overlay
    assert config._builtin_provider_id_for_display_label("mixture of agents", owner) is None
    # Controls: either half alone is not a custom endpoint named like the label, so it maps.
    managed.overlay = {}
    assert config._builtin_provider_id_for_display_label("mixture of agents", owner) == "moa"
    monkeypatch.setattr(config, "cfg", dict(plain))
    managed.overlay = overlay
    if "name" in overlay["providers"]["moa"]:
        assert config._builtin_provider_id_for_display_label("mixture of agents", dict(plain)) == "moa"


def test_an_unmergeable_overlay_keeps_the_value(plain_config, managed, monkeypatch):
    """If the overlay can't be merged the way the Agent merges it, nothing is mapped (fail closed)."""
    owner = {"model": {"provider": "moa", "default": "m"}}
    managed.overlay = {"providers": {"other": {"base_url": _URL}}}
    assert config._builtin_provider_id_for_display_label("mixture of agents", owner) == "moa"   # control

    def _boom(*_a, **_k):
        raise RuntimeError("merge failed")

    monkeypatch.setattr(config, "_agent_config_deep_merge", _boom)
    assert config._builtin_provider_id_for_display_label("mixture of agents", owner) is None


_MERGE_CASES = [
    ({"a": {"x": 1, "y": 2}}, {"a": {"y": 3}}),
    ({"a": {"x": 1}}, {"a": None}),
    ({"a": 1}, {"a": {"x": 2}}),
    ({"providers": {"moa": {"name": "N"}}}, {"providers": {"moa": {"base_url": _URL}}}),
    ({"custom_providers": [{"name": "A"}]}, {"custom_providers": [{"name": "B"}]}),
    ({}, {"model": {"provider": "moa"}}),
]


@pytest.mark.parametrize("base, override", _MERGE_CASES)
def test_the_merge_mirror_matches_the_agents_semantics(monkeypatch, base, override):
    """The no-Agent mirror merges exactly like hermes_cli.config._deep_merge (and like the
    installed Agent's own copy when one is importable)."""
    expected = {
        str(_MERGE_CASES[0][0]): {"a": {"x": 1, "y": 3}},
        str(_MERGE_CASES[1][0]): {"a": {"x": 1}},
        str(_MERGE_CASES[2][0]): {"a": {"x": 2}},
        str(_MERGE_CASES[3][0]): {"providers": {"moa": {"name": "N", "base_url": _URL}}},
        str(_MERGE_CASES[4][0]): {"custom_providers": [{"name": "B"}]},
        str(_MERGE_CASES[5][0]): {"model": {"provider": "moa"}},
    }[str(base)]
    try:
        from hermes_cli.config import _deep_merge as agent_merge
    except ImportError:
        agent_merge = None
    if agent_merge is not None:
        assert agent_merge(copy.deepcopy(base), copy.deepcopy(override)) == expected
    monkeypatch.setitem(sys.modules, "hermes_cli.config", None)   # force the mirror
    assert config._agent_config_deep_merge(copy.deepcopy(base), copy.deepcopy(override)) == expected
    with pytest.raises(TypeError):
        config._agent_config_deep_merge(None, override)


@pytest.mark.parametrize(
    "where",
    ["profile-providers-name", "profile-legacy-name", "managed-providers-name", "managed-legacy-name"],
)
@pytest.mark.parametrize("template", ["${env:MOA_LABEL}", "${MOA_LABEL}"])
def test_a_templated_custom_provider_name_keeps_the_value(plain_config, managed, monkeypatch, where, template):
    """Review round 12 (2): the Agent expands ${VAR} / ${env:VAR} in a provider name, so a templated
    name may resolve to 'Mixture of Agents'. The literal comparison can't see that, so any
    Agent-expandable name keeps the stored label (master's behaviour) instead of mapping it."""
    monkeypatch.setenv("MOA_LABEL", "Mixture of Agents")
    owner = {"model": {"provider": "moa", "default": "m"}}
    native = {"providers": {"moa-proxy": {"name": template, "base_url": _URL}}}
    legacy = {"custom_providers": [{"name": template, "base_url": _URL}]}
    entry = native if where.endswith("providers-name") else legacy
    if where.startswith("profile"):
        owner = {**owner, **entry}
    else:
        managed.overlay = entry
    assert config._builtin_provider_id_for_display_label("mixture of agents", owner) is None


@pytest.mark.parametrize(
    "entry",
    [
        {"providers": {"moa-proxy": {"name": "Something Else", "base_url": _URL}}},
        {"custom_providers": [{"name": "Something Else", "base_url": _URL}]},
        {"providers": {"moa-proxy": {"name": "${file:/x}", "base_url": _URL}}},
        {"providers": {"moa-proxy": {"name": "$MOA_LABEL", "base_url": _URL}}},
    ],
    ids=["native-literal", "legacy-literal", "file-source-not-expanded", "bare-dollar-not-expanded"],
)
def test_a_literal_or_unexpanded_other_name_still_maps(plain_config, entry):
    """Controls for round 12 (2): a literal name for another provider, or a reference the Agent
    leaves verbatim, is not the label, so the configured moa still maps."""
    owner = {"model": {"provider": "moa", "default": "m"}, **entry}
    assert config._builtin_provider_id_for_display_label("mixture of agents", owner) == "moa"


def test_a_missing_managed_reader_module_keeps_the_value(plain_config, monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_cli.managed_scope", None)
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None
    assert _resolved_provider(monkeypatch, dict(_NO_CUSTOM_CONFIG), "OpenAI Codex") == "openai codex"


def test_a_managed_module_without_the_reader_keeps_the_value(plain_config, managed, monkeypatch):
    monkeypatch.delattr(managed.module, "load_managed_config")
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


def test_a_reader_without_strict_mode_keeps_the_value(plain_config, managed, monkeypatch):
    """Older Agents' reader takes no ``strict`` argument; their default mode can fail open."""
    monkeypatch.setattr(managed.module, "load_managed_config", lambda: {})
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


@pytest.mark.parametrize("error", [OSError("unreadable"), ValueError("not a mapping"), RuntimeError("boom")],
                         ids=["os-error", "value-error", "runtime-error"])
def test_a_managed_reader_that_raises_keeps_the_value(plain_config, managed, error):
    managed.error = error
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


@pytest.mark.parametrize("result", [None, [], ["model"], "model: x", 0], ids=["none", "empty-list", "list", "str", "zero"])
def test_a_managed_reader_result_that_is_not_a_mapping_keeps_the_value(plain_config, managed, result):
    managed.overlay = result
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


@pytest.fixture
def real_managed_reader(managed, monkeypatch, tmp_path):
    """The installed Agent's own reader, pointed at a temp managed dir; skips where the Agent
    has no reader with a strict mode (older Agents, the Agent-free CI shape)."""
    original = managed.original
    if original is None or "strict" not in inspect.signature(original).parameters:
        pytest.skip("the installed Agent has no load_managed_config(strict=...)")
    monkeypatch.setattr(managed.module, "load_managed_config", original)
    managed_dir = tmp_path / "managed"
    managed_dir.mkdir()
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed_dir))

    def _write(text):
        (managed_dir / "config.yaml").write_text(text, encoding="utf-8")

    return _write


def test_the_real_reader_with_no_overlay_lets_the_label_map(plain_config, real_managed_reader):
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") == "openai-codex"


def test_the_real_reader_keeps_a_managed_custom_provider_named_like_the_label(plain_config, real_managed_reader):
    real_managed_reader(
        "providers:\n  moa-proxy:\n    name: Mixture of Agents\n    base_url: http://127.0.0.1:9/v1\n"
        "    default_model: m\n"
    )
    owner = {"model": {"provider": "moa", "default": "m"}}
    assert config._builtin_provider_id_for_display_label("mixture of agents", owner) is None


def test_the_real_reader_managed_provider_wins(plain_config, real_managed_reader):
    real_managed_reader("model:\n  provider: openrouter\n")
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


@pytest.mark.parametrize("text", ["model: [unclosed\n", "- a list\n"], ids=["yaml-error", "not-a-mapping"])
def test_the_real_reader_keeps_the_value_for_a_malformed_overlay(plain_config, managed, real_managed_reader, text):
    """The default (non-strict) mode reads a malformed managed file as no overlay at all; strict
    mode raises, so the value is kept."""
    real_managed_reader(text)
    assert managed.original() == {}             # the default mode fails open
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


def test_gateway_chat_start_keeps_a_managed_custom_moa_label(monkeypatch, tmp_path, profile_home, managed):
    """Review round 11 shape: gateway-backed profile whose configured provider is moa, with a
    managed-only custom provider named 'Mixture of Agents'. The stored label is kept (as on
    master) instead of becoming a 409 MoA override."""
    data = {"model": {"provider": "moa", "default": "m"}, "webui_chat_backend": "gateway"}
    profile_home("model:\n  provider: moa\n  default: m\nwebui_chat_backend: gateway\n")
    managed.overlay = {"providers": {"moa-proxy": {"name": "Mixture of Agents", "base_url": _URL}}}
    monkeypatch.setattr(config, "cfg", dict(data))
    monkeypatch.setattr(config, "get_config", lambda: data, raising=False)
    monkeypatch.setattr(routes, "get_config", lambda: data, raising=False)
    monkeypatch.setattr(routes, "bad", lambda _h, msg, status=400: {"error": msg, "status": status})
    captured = _drive_chat_start(monkeypatch, tmp_path, stored_provider="mixture of agents", body={})
    assert captured["model_provider"] == "mixture of agents"


def test_gateway_chat_start_keeps_a_label_on_a_catch_all_endpoint(monkeypatch, tmp_path, profile_home):
    """A gateway-backed session on an auto + local base_url profile with a stored MoA label keeps
    the label instead of becoming a 409 MoA override."""
    data = {"model": {"provider": "auto", "default": "m", "base_url": _URL}, "webui_chat_backend": "gateway"}
    profile_home("model:\n  provider: auto\n  default: m\n  base_url: " + _URL + "\nwebui_chat_backend: gateway\n")
    monkeypatch.setattr(config, "cfg", dict(data))
    monkeypatch.setattr(config, "get_config", lambda: data, raising=False)
    monkeypatch.setattr(routes, "get_config", lambda: data, raising=False)
    monkeypatch.setattr(routes, "bad", lambda _h, msg, status=400: {"error": msg, "status": status})
    captured = _drive_chat_start(monkeypatch, tmp_path, stored_provider="mixture of agents", body={})
    assert captured["model_provider"] == "mixture of agents"


# ── other doubt keeps the stored value ──────────────────────────────────────────


def test_an_unreadable_active_config_preserves_the_value(plain_config, monkeypatch):
    def broken():
        raise OSError("config unreadable")

    monkeypatch.setattr(config, "get_config", broken)
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None
    assert config._builtin_provider_id_for_display_label("OpenAI Codex", dict(_NO_CUSTOM_CONFIG)) is None


def test_a_label_two_built_ins_share_is_not_mapped(plain_config, monkeypatch):
    monkeypatch.setattr(config, "_PROVIDER_DISPLAY", {**config._PROVIDER_DISPLAY, "codex-twin": "OpenAI Codex"})
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


def test_a_plugin_provider_named_like_the_label_is_not_mapped(plain_config, monkeypatch):
    monkeypatch.setattr(config, "_is_plugin_model_provider", lambda key: key == "openai codex")
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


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


# ── every built-in display label round-trips when it is the configured provider ─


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
def test_every_builtin_display_label_round_trips_to_its_id(monkeypatch, provider_id):
    label = config._PROVIDER_DISPLAY[provider_id]
    key = _label_key(label)
    if key == provider_id:
        pytest.skip(f"label {label!r} already equals its id")
    if key in _known_provider_tokens():
        pytest.skip(f"label {label!r} is itself a known provider id/alias; never remapped")
    same_label = [pid for pid, lbl in config._PROVIDER_DISPLAY.items() if _label_key(lbl) == key]
    if len(same_label) != 1:
        pytest.skip(f"label {label!r} is ambiguous across {same_label}")
    own = {"model": {"provider": provider_id, "default": "m"}}
    other = {"model": {"provider": "openrouter" if provider_id != "openrouter" else "anthropic", "default": "m"}}
    for value in (label, key):
        assert _resolved_provider(monkeypatch, own, value) == provider_id
        assert _resolved_provider(monkeypatch, other, value) == key


# ---------------------------------------------------------------------------
# On a session write the owner config reaches the label guard only. Before #9687 a write
# never ran the model repairs against a profile config, so a pick outside a provider's
# pinned ``models`` list was stored as picked; it must still be.
# ---------------------------------------------------------------------------

_PINNED_LAB = {
    "model": {"provider": "custom:lab", "default": "saved-a"},
    "custom_providers": [{"name": "lab", "base_url": _URL, "model": "saved-a", "models": ["saved-a"]}],
}
_PINNED_LAB_YAML = """\
model:
  provider: custom:lab
  default: saved-a
custom_providers:
  - name: lab
    base_url: http://127.0.0.1:9/v1
    model: saved-a
    models: [saved-a]
"""


def test_session_write_keeps_a_pick_outside_the_pinned_models(monkeypatch):
    monkeypatch.setattr(config, "cfg", dict(_PINNED_LAB))
    with patch("api.routes.get_available_models", _catalog_stub):
        state = routes._session_model_state_from_request(
            "@custom:lab:live-b", "custom:lab", label_profile_config=dict(_PINNED_LAB),
        )
    assert state == ("@custom:lab:live-b", "custom:lab")


def test_session_update_route_keeps_a_pick_outside_the_pinned_models(profile_home, monkeypatch):
    profile_home(_PINNED_LAB_YAML)
    monkeypatch.setattr(config, "cfg", dict(_PINNED_LAB))  # the owner is also the active profile
    session = _drive_session_update(
        monkeypatch,
        stored_provider="custom:lab",
        body={"model": "@custom:lab:live-b", "model_provider": "custom:lab"},
    )
    assert (session.model, session.model_provider) == ("@custom:lab:live-b", "custom:lab")


def test_session_new_route_keeps_a_pick_outside_the_pinned_models(profile_home, monkeypatch):
    profile_home(_PINNED_LAB_YAML)
    monkeypatch.setattr(config, "cfg", dict(_PINNED_LAB))  # the owner is also the active profile
    created = _drive_session_new(
        monkeypatch, {"model": "@custom:lab:live-b", "model_provider": "custom:lab", "profile": _PROFILE},
    )
    assert (created.get("model"), created.get("model_provider")) == ("@custom:lab:live-b", "custom:lab")


# ---------------------------------------------------------------------------
# Only a bare model id is considered. An unqualified slash model ("acme/model") never sends
# an unknown provider to the Agent: model_with_provider_context drops it and the configured
# endpoint serves the chat. An empty model resolves the configured default; an "@provider:"
# qualifier names its own provider. The stored label is kept as on master in all of them.
# ---------------------------------------------------------------------------

_SLASH_MODEL = "acme/working-model"


def _mapped_labels():
    """(label, id) for every built-in display label the guard could map (label key != id)."""
    builtin = set(config._PROVIDER_DISPLAY) | set(config._PROVIDER_ALIASES) | set(config._PROVIDER_ALIASES.values())
    out = []
    for provider_id, label in config._PROVIDER_DISPLAY.items():
        key = config._provider_display_label_key(label)
        if key != provider_id and key not in builtin:
            out.append((label, provider_id))
    return out


@pytest.mark.parametrize("label", ["OpenAI Codex", "LM Studio", "Mixture of Agents"])
def test_a_slash_model_keeps_the_stored_label(plain_config, label):
    with patch("api.routes.get_available_models", _catalog_stub):
        provider = routes._resolve_compatible_session_model_state(_SLASH_MODEL, label)[1]
    assert provider == label.lower()


def test_a_slash_model_session_write_keeps_the_stored_label(plain_config):
    with patch("api.routes.get_available_models", _catalog_stub):
        assert routes._session_model_state_from_request(_SLASH_MODEL, "OpenAI Codex") == (_SLASH_MODEL, "openai codex")


def test_the_runtime_hint_drops_every_mappable_label_for_a_slash_model(plain_config):
    """Pins the coupling the guard relies on: for an unqualified slash model the runtime hint
    builder drops each stored label, so the label can't be what breaks the chat."""
    labels = _mapped_labels()
    assert labels
    for label, _provider_id in labels:
        assert config.model_with_provider_context(_SLASH_MODEL, label.lower()) == _SLASH_MODEL, label


def test_a_bare_model_still_maps(plain_config):
    with patch("api.routes.get_available_models", _catalog_stub):
        assert routes._resolve_compatible_session_model_state("gpt-5.5", "OpenAI Codex")[1] == "openai-codex"


_NOT_BARE_MODELS = ["", "   ", _SLASH_MODEL, "@openrouter:acme/working-model", "@openai-codex:gpt-5.5",
                    "@custom:lab:m"]


@pytest.mark.parametrize("model", _NOT_BARE_MODELS, ids=["empty", "blank", "slash", "at-openrouter-slash",
                                                         "at-codex", "at-custom"])
@pytest.mark.parametrize("label", ["OpenAI Codex", "LM Studio", "Mixture of Agents"])
def test_a_model_that_is_not_a_bare_id_keeps_masters_routing(plain_config, monkeypatch, model, label):
    with patch("api.routes.get_available_models", _catalog_stub):
        calls = []
        real = config._builtin_provider_id_for_display_label
        monkeypatch.setattr(config, "_builtin_provider_id_for_display_label",
                            lambda *a, **k: calls.append(a) or real(*a, **k))
        resolved = routes._resolve_compatible_session_model_state(model, label)
        monkeypatch.setattr(config, "_builtin_provider_id_for_display_label", lambda *a, **k: None)
        without_mapping = routes._resolve_compatible_session_model_state(model, label)
    assert calls == []
    assert resolved == without_mapping


# ── R13 (A2): a label a plugin model provider declares as an alias is the plugin's ───────


def _install_plugin_providers(monkeypatch, profiles_or_error):
    """Stand-in ``providers`` package: ``list_providers()`` returns the given profiles (or
    raises the given error). Plugin-ID discovery is isolated so its cache is never filled."""
    module = types.ModuleType("providers")

    def list_providers():
        if isinstance(profiles_or_error, Exception):
            raise profiles_or_error
        return list(profiles_or_error)

    module.list_providers = list_providers
    monkeypatch.setitem(sys.modules, "providers", module)
    monkeypatch.setattr(config, "_is_plugin_model_provider", lambda _key: False)


_RELAY = SimpleNamespace(name="review-codex-relay", aliases=("openai codex",))


@pytest.mark.parametrize("label", ["openai codex", "OpenAI Codex", "  OPENAI   codex "])
def test_a_label_a_plugin_declares_as_an_alias_is_kept(plain_config, monkeypatch, label):
    """Codex r13: with model.provider openai-codex and a plugin aliasing "openai codex", the Agent
    routes that label to the plugin, so the label must not be rewritten to openai-codex."""
    _install_plugin_providers(monkeypatch, [_RELAY])
    assert config._builtin_provider_id_for_display_label(label) is None
    assert _resolved_provider(monkeypatch, dict(_NO_CUSTOM_CONFIG), label, model="relay-model") != "openai-codex"


@pytest.mark.parametrize("label", ["openai codex", "OpenAI Codex"])
def test_a_plugin_aliased_label_keeps_masters_stored_value(plain_config, monkeypatch, label):
    _install_plugin_providers(monkeypatch, [_RELAY])
    assert _resolved_provider(monkeypatch, dict(_NO_CUSTOM_CONFIG), label, model="relay-model") == "openai codex"


def test_a_plugin_alias_for_another_label_does_not_block_mapping(plain_config, monkeypatch):
    """The reporter's heal still works when plugins declare unrelated aliases (or none)."""
    _install_plugin_providers(monkeypatch, [
        SimpleNamespace(name="other-relay", aliases=("lm studio",)),
        SimpleNamespace(name="no-aliases", aliases=None),
        SimpleNamespace(name="no-attr"),
    ])
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") == "openai-codex"


def test_unreadable_plugin_providers_keep_the_value(plain_config, monkeypatch):
    """If the plugin list can't be read, a plugin alias can't be ruled out: preserve (fail closed)."""
    _install_plugin_providers(monkeypatch, RuntimeError("plugin discovery failed"))
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None
