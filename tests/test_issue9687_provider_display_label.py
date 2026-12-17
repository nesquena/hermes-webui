"""Regression tests for #9687 — a built-in provider's display label persisted as model_provider.

The model picker groups Codex models under the display label ``"OpenAI Codex"``
(``_PROVIDER_DISPLAY["openai-codex"]``). When that label (or its lowercased,
space-separated form ``"openai codex"``) reached the server as a session
``model_provider``, the session persisted ``"openai codex"`` and the Agent
failed with a fake ``OPENAI CODEX_API_KEY`` error.

The fix maps an EXACT built-in display label back to its provider id ONCE, at
the session model resolution boundary (``_resolve_compatible_session_model_state``),
and only when the installed Agent itself, under the session's OWNING profile home,
says it can't route the stored value: ``resolve_provider`` rejects it as an unknown
provider and the named-custom-provider selector finds no entry in the owning (or
active) config. Any doubt keeps the value, as on master: no importable Agent, an
Agent older than the selector, a route, any other error. Known provider ids and
aliases, unknown labels and any configured custom entry named like the label are
kept too (maintainer constraint: no blanket display-name normalization).
``_clean_session_model_provider`` stays a pure normalizer, so the re-cleans
downstream of resolution (``_repair_foreign_session_model_provider``, persistence)
can never remap a custom identity the boundary preserved. Session writes pass the
owner's config and name to the label check only, so the model repairs keep their
pre-#9687 behaviour on writes.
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
    """Point every profile name at a temp home; call it with the config text (or None). The home
    carries SOUL.md, the marker of a home the Agent has initialised (the only kind the label
    check binds)."""
    home = tmp_path / "profile-home"
    home.mkdir()
    (home / "SOUL.md").write_text("probe\n", encoding="utf-8")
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


# ---------------------------------------------------------------------------
# The Agent decides. A label is mapped only when the installed Agent, under the session's
# owning profile home, rejects the stored value as an unknown provider AND its
# named-custom-provider selector finds no entry. Anything else keeps the value, as on master:
# no importable Agent, an Agent older than the selector, a route, any other error.
# ---------------------------------------------------------------------------

_URL = "http://127.0.0.1:9/v1"


class _FakeAgent:
    """A stand-in for the Agent's routing lookups, with the same contract: ``known`` is True for
    a value in *routes* (or in *home_routes* only while that home is bound); ``select`` routes
    values in *selected*. Every call records the bound home."""

    def __init__(self, routes=(), *, home_routes=None, selected=(), known_error=None,
                 select_error=None, bind_error=None):
        self.routes, self.home_routes, self.selected = set(routes), home_routes or {}, set(selected)
        self.known_error, self.select_error, self.bind_error = known_error, select_error, bind_error
        self.home, self.calls, self.configs = None, [], []

    def api(self):
        return self.known, self.select, self.set_home, self.reset_home

    def known(self, requested):
        self.calls.append(("known", requested, self.home))
        if self.known_error is not None:
            raise self.known_error
        return requested in self.routes or requested in self.home_routes.get(self.home, ())

    def select(self, requested, cfg):
        self.calls.append(("select", requested, self.home))
        self.configs.append(cfg)
        if self.select_error is not None:
            raise self.select_error
        return ("providers", requested) if requested in self.selected else None

    def set_home(self, home):
        if self.bind_error is not None:
            raise self.bind_error
        token, self.home = self.home, home
        return token

    def reset_home(self, token):
        self.home = token


def _builtin_tokens() -> set:
    return set(config._PROVIDER_DISPLAY) | set(config._PROVIDER_ALIASES) | set(config._PROVIDER_ALIASES.values())


@pytest.fixture(autouse=True)
def agent_routing(monkeypatch, tmp_path):
    """The real Agent's routing lookups when the installed Agent has them; otherwise the stand-in,
    which routes the built-in ids and aliases only, so the mapping tests also run in the
    Agent-free CI shape and on Agents older than the selector. The active home is a temp dir
    that exists (the check never binds a home that doesn't)."""
    active = tmp_path / "active-home"
    active.mkdir()
    (active / "SOUL.md").write_text("probe\n", encoding="utf-8")
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: active)
    route_api = getattr(config, "_agent_provider_route_api", lambda: None)
    if route_api() is None:
        monkeypatch.setattr(config, "_agent_provider_route_api", _FakeAgent(_builtin_tokens()).api, raising=False)


@pytest.fixture
def fake_agent(monkeypatch):
    """Install a stand-in built by the test: ``fake_agent(**kwargs)``."""
    def _install(**kwargs):
        kwargs.setdefault("routes", _builtin_tokens())
        agent = _FakeAgent(**kwargs)
        monkeypatch.setattr(config, "_agent_provider_route_api", agent.api, raising=False)
        return agent

    return _install


@pytest.fixture
def real_agent():
    """The installed Agent's routing lookups; skips where the Agent (or its selector) is absent."""
    api = getattr(config, "_agent_provider_route_api", lambda: None)()
    if api is None or getattr(api[0], "__self__", None).__class__ is _FakeAgent:
        pytest.skip("the installed Agent has no named_custom_provider_config_path")
    return api


def _resolved_provider(monkeypatch, custom_cfg, label, **kwargs):
    monkeypatch.setattr(config, "cfg", {**_NO_CUSTOM_CONFIG, **custom_cfg})
    with patch("api.routes.get_available_models", _catalog_stub):
        return routes._resolve_compatible_session_model_state("m", label, **kwargs)[1]


# ── with the real Agent: what it routes is kept, what it can't route is mapped ───────────────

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
def test_a_custom_entry_the_agent_routes_to_is_kept(real_agent, monkeypatch, custom_cfg, label, kept):
    select = real_agent[1]
    if select(kept, custom_cfg) is None:
        pytest.skip("this Agent does not route that spelling")   # then the master value would fail too
    assert _resolved_provider(monkeypatch, custom_cfg, label) == kept


@pytest.mark.parametrize(
    "custom_cfg",
    [
        {"custom_providers": [{"name": "openai-codex", "base_url": _URL, "model": "m"}]},
        {"providers": {"openai-codex": {"name": "OpenAI Codex"}}},
    ],
    ids=["legacy-entry-named-like-the-id", "builtin-settings-block-without-endpoint"],
)
def test_an_entry_the_agent_does_not_route_to_still_maps(real_agent, monkeypatch, custom_cfg):
    assert real_agent[1]("openai codex", custom_cfg) is None
    assert _resolved_provider(monkeypatch, custom_cfg, "OpenAI Codex") == "openai-codex"


def test_the_real_lookup_matches_resolve_provider(real_agent, tmp_path):
    """The check makes resolve_provider's own two lookups (alias table, registry) without calling
    it, so pin that it agrees with resolve_provider: known exactly where resolve_provider returns,
    unknown exactly where it raises its invalid_provider error. Run in a bound temp home, because
    resolve_provider's error hint loads (and initialises) the bound home's config."""
    from hermes_cli.auth import AuthError, resolve_provider
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    is_known = real_agent[0]
    values = ["openai codex", "openai-codex", "lm studio", "lmstudio", "nous portal", "openrouter", "custom",
              "codex", "nvidia nim", "xai grok oauth", "z.ai / glm", "definitely-not-a-provider"]
    token = set_hermes_home_override(str(tmp_path / "equivalence-home"))
    try:
        for value in values:
            try:
                resolve_provider(value)
                resolves = True
            except AuthError as exc:
                assert getattr(exc, "code", None) == "invalid_provider", (value, exc)
                resolves = False
            assert is_known(value) is resolves, value
    finally:
        reset_hermes_home_override(token)


def _home_snapshot(home):
    return {str(p.relative_to(home)): (p.is_dir(), p.stat().st_mtime_ns) for p in home.rglob("*")}


def test_the_real_lookups_write_nothing_into_an_initialised_home(real_agent, monkeypatch, tmp_path):
    """On a home the Agent has initialised, the check changes nothing."""
    from hermes_cli.config import ensure_hermes_home
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    owner = tmp_path / "owner-home"
    owner.mkdir()
    (owner / "config.yaml").write_text(_PLAIN_YAML, encoding="utf-8")
    token = set_hermes_home_override(str(owner))
    try:
        ensure_hermes_home()
    finally:
        reset_hermes_home_override(token)
    assert (owner / "SOUL.md").is_file()
    monkeypatch.setattr(config, "cfg", dict(_NO_CUSTOM_CONFIG))
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda _name: owner)
    config._agent_cannot_route_provider("openai codex", ({}, {}), "ownerlab")   # settle any first-load files
    before = _home_snapshot(owner)
    assert config._agent_cannot_route_provider("openai codex", ({}, {}), "ownerlab") is True
    assert _home_snapshot(owner) == before


def test_a_home_the_agent_never_initialised_is_not_bound_or_written(monkeypatch, fake_agent, tmp_path):
    fresh = tmp_path / "fresh-home"
    fresh.mkdir()
    (fresh / "config.yaml").write_text(_PLAIN_YAML, encoding="utf-8")
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda _name: fresh)
    agent = fake_agent()
    assert config._agent_cannot_route_provider("openai codex", ({}, {}), "fresh") is False
    assert agent.calls == [] and sorted(p.name for p in fresh.iterdir()) == ["config.yaml"]


# ── doubt keeps the stored value ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("label", ["OpenAI Codex", "LM Studio", "Nous Portal"])
def test_without_the_agent_routing_functions_nothing_is_mapped(plain_config, monkeypatch, label):
    monkeypatch.setattr(config, "_agent_provider_route_api", lambda: None)
    assert config._builtin_provider_id_for_display_label(label) is None
    assert _resolved_provider(monkeypatch, {}, label) == label.lower()


def test_a_value_the_agent_resolves_is_kept(plain_config, fake_agent):
    """A plugin name or alias (including one kept out of the catalog) resolves in the Agent."""
    fake_agent(routes=_builtin_tokens() | {"openai codex"})
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


@pytest.mark.parametrize(
    "error", [RuntimeError("boom"), KeyError("registry"), OSError("plugin dir")],
    ids=["runtime-error", "key-error", "os-error"],
)
def test_a_lookup_that_raises_keeps_the_value(plain_config, fake_agent, error):
    fake_agent(known_error=error)
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


def test_a_selector_route_keeps_the_value(plain_config, fake_agent):
    fake_agent(selected={"openai codex"})
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


def test_a_failing_selector_keeps_the_value(plain_config, fake_agent):
    fake_agent(select_error=RuntimeError("selector unavailable"))
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


# ── a model section with its own catch-all endpoint: the Agent routes any name there ──────────

_CATCH_ALL_SECTIONS = [
    {"provider": "auto", "base_url": _URL},
    {"provider": "", "base_url": _URL},
    {"provider": "  AUTO ", "base_url": _URL},
    {"base_url": _URL},
]
_CATCH_ALL_IDS = ["auto", "empty", "auto-spaced", "unset"]


@pytest.mark.parametrize("model_section", _CATCH_ALL_SECTIONS, ids=_CATCH_ALL_IDS)
@pytest.mark.parametrize("label", ["OpenAI Codex", "LM Studio", "Mixture of Agents"])
def test_a_catch_all_model_endpoint_keeps_the_value(monkeypatch, model_section, label):
    """``model.provider`` auto/unset plus a ``model.base_url``: the Agent's local-endpoint rung
    sends any provider name to that endpoint, so the stored label already works and is kept."""
    section = {"default": "m", **model_section}
    assert _resolved_provider(monkeypatch, {"model": section}, label) == label.lower()


@pytest.mark.parametrize("label", ["OpenAI Codex", "Mixture of Agents"])
def test_the_owning_profiles_catch_all_endpoint_keeps_the_value(plain_config, label):
    owner = {"model": {"provider": "auto", "default": "m", "base_url": _URL}}
    assert config._builtin_provider_id_for_display_label(label, owner) is None
    assert config._builtin_provider_id_for_display_label(label) is not None   # control: maps


@pytest.mark.parametrize(
    "model_section",
    [{"provider": "openai-codex", "base_url": _URL}, {"provider": "auto"}, {"provider": "auto", "base_url": "  "}],
    ids=["named-provider-with-base-url", "auto-without-base-url", "auto-blank-base-url"],
)
def test_a_model_section_without_a_catch_all_endpoint_still_maps(monkeypatch, model_section):
    """The reporter's shape (a named provider) and an auto section with no endpoint of its own."""
    section = {"default": "m", **model_section}
    assert _resolved_provider(monkeypatch, {"model": section}, "OpenAI Codex") == "openai-codex"


def test_gateway_chat_start_keeps_a_label_the_catch_all_endpoint_routes(monkeypatch, tmp_path, profile_home):
    """A gateway-backed session on an auto + local base_url profile with a stored MoA label keeps
    the label (the Agent routes it to the endpoint) instead of becoming a 409 MoA override."""
    data = {"model": {"provider": "auto", "default": "m", "base_url": _URL}, "webui_chat_backend": "gateway"}
    profile_home("model:\n  provider: auto\n  default: m\n  base_url: " + _URL + "\nwebui_chat_backend: gateway\n")
    monkeypatch.setattr(config, "cfg", dict(data))
    monkeypatch.setattr(config, "get_config", lambda: data, raising=False)
    monkeypatch.setattr(routes, "get_config", lambda: data, raising=False)
    monkeypatch.setattr(routes, "bad", lambda _h, msg, status=400: {"error": msg, "status": status})
    captured = _drive_chat_start(monkeypatch, tmp_path, stored_provider="mixture of agents", body={})
    assert captured["model_provider"] == "mixture of agents"


def test_a_home_that_cannot_be_bound_keeps_the_value(plain_config, fake_agent):
    fake_agent(bind_error=RuntimeError("scope mismatch"))
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


def test_an_unknown_label_with_no_route_maps(plain_config, fake_agent):
    agent = fake_agent()
    assert config._builtin_provider_id_for_display_label("OpenAI Codex", {}) == "openai-codex"
    assert [c[0] for c in agent.calls] == ["known", "select", "select"]   # active + owner configs


def test_a_deleted_owner_profile_keeps_the_value_and_is_not_recreated(plain_config, monkeypatch, fake_agent,
                                                                      tmp_path):
    gone = tmp_path / "profiles" / "deleted"
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda _name: gone)
    agent = fake_agent()
    assert config._builtin_provider_id_for_display_label("OpenAI Codex", {}, "deleted") is None
    assert agent.calls == [] and not gone.exists()


def test_an_unreadable_active_config_preserves_the_value(plain_config, monkeypatch):
    def broken():
        raise OSError("config unreadable")

    monkeypatch.setattr(config, "get_config", broken)
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


def test_a_label_two_built_ins_share_is_not_mapped(plain_config, monkeypatch):
    monkeypatch.setattr(config, "_PROVIDER_DISPLAY", {**config._PROVIDER_DISPLAY, "codex-twin": "OpenAI Codex"})
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


def test_a_plugin_provider_named_like_the_label_is_not_mapped(plain_config, monkeypatch):
    monkeypatch.setattr(config, "_is_plugin_model_provider", lambda key: key == "openai codex")
    assert config._builtin_provider_id_for_display_label("OpenAI Codex") is None


# ── the Agent answers under the session's OWNING profile home ───────────────────────────────


def test_the_agent_is_asked_under_the_owning_profile_home(plain_config, profile_home, fake_agent):
    home = profile_home(_PLAIN_YAML)
    agent = fake_agent()
    assert config._builtin_provider_id_for_display_label("  OpenAI   Codex ", {}, _PROFILE) == "openai-codex"
    assert {c[2] for c in agent.calls} == {str(home)}            # resolve and select ran in that home
    assert agent.calls[0][1] == "openai   codex"                  # the stored value, not the label key
    assert agent.home is None                                     # the binding is undone


def test_without_an_owner_the_active_profile_home_is_bound(plain_config, monkeypatch, fake_agent, tmp_path):
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path / "active-home")
    agent = fake_agent()
    config._builtin_provider_id_for_display_label("OpenAI Codex")
    assert {c[2] for c in agent.calls} == {str(tmp_path / "active-home")}


def test_a_plugin_alias_installed_in_the_owning_profile_only_is_kept(plain_config, profile_home, fake_agent):
    home = profile_home(_PLAIN_YAML)
    fake_agent(home_routes={str(home): {"openai codex"}})
    assert config._builtin_provider_id_for_display_label("OpenAI Codex", {}, _PROFILE) is None
    assert config._builtin_provider_id_for_display_label("OpenAI Codex", {}, None) == "openai-codex"


def test_the_selector_gets_copies_of_both_configs(plain_config, fake_agent):
    owner = {"custom_providers": [{"name": "lab", "base_url": _URL}]}
    agent = fake_agent()
    config._builtin_provider_id_for_display_label("OpenAI Codex", owner)
    assert agent.configs[1] == owner and agent.configs[1] is not owner
    assert agent.configs[0] == config.cfg and agent.configs[0] is not config.cfg


def test_the_session_update_route_asks_under_the_sessions_owner_home(plain_config, profile_home, fake_agent,
                                                                     monkeypatch):
    home = profile_home(_PLAIN_YAML)
    fake_agent(home_routes={str(home): {"openai codex"}})
    session = _drive_session_update(
        monkeypatch, stored_provider="custom:hog_local", body={"model": "m", "model_provider": "OpenAI Codex"},
    )
    assert session.model_provider == "openai codex"


def test_the_session_new_route_asks_under_the_requested_profile_home(plain_config, profile_home, fake_agent,
                                                                     monkeypatch):
    home = profile_home(_PLAIN_YAML)
    fake_agent(home_routes={str(home): {"openai codex"}})
    created = _drive_session_new(
        monkeypatch, {"model": "m", "model_provider": "OpenAI Codex", "profile": _PROFILE},
    )
    assert created.get("model_provider") == "openai codex"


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
# An unqualified slash model ("acme/model") never sends an unknown provider to the Agent:
# model_with_provider_context drops it and the configured endpoint serves the chat, so the
# stored label is kept as on master.
# ---------------------------------------------------------------------------

_SLASH_MODEL = "acme/working-model"


def _mapped_labels():
    """(label, id) for every built-in display label the guard would map (label key != id)."""
    out = []
    for provider_id, label in config._PROVIDER_DISPLAY.items():
        key = config._provider_display_label_key(label)
        if key != provider_id and key not in _builtin_tokens():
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


# Codex r9: any model that isn't a bare id keeps master's routing. An empty model resolves the
# configured default; an "@provider:" qualifier names its own provider (with "Mixture of Agents"
# mapped to moa, an "@openrouter:" pick would enter the MoA path instead). The label check is not
# consulted, so the resolved pair is exactly what it is with no label mapping at all.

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
