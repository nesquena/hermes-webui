"""Configured-default ownership signal for the new-chat provider path (#8527)."""
from __future__ import annotations

import pytest

from api import config, models, routes


MODEL = "anthropic/claude-sonnet-5.5"


def _ownership(**kwargs):
    return config._configured_default_ownership_state(
        kwargs.pop("model", MODEL),
        kwargs.pop("raw_provider", "or-general"),
        kwargs.pop("active_provider", "custom:or-general"),
        kwargs.pop("cfg", {}),
        **kwargs,
    )


@pytest.mark.parametrize(
    "case, expected",
    [
        ("static-built-in-visible", "owned"),
        ("static-custom-configured", "owned"),
        ("fallback-declared", "owned"),
        ("raw-key-bound-exposed-provider-differs", "known-mismatch"),
        ("configured-allowlist-live-incomplete", "owned"),
        ("built-in-absent-static", "unknown"),
        ("ambiguous-endpoint", "unknown"),
        ("raw-identity-cannot-bind", "unknown"),
        ("no-declared-source", "unknown"),
        ("named-custom-configured-no-live", "owned"),
        ("custom-record-configured-model", "owned"),
        ("credential-pool-complete", "owned"),
        ("base-url-and-key-no-catalog", "unknown"),
        ("live-complete-contains", "owned"),
        ("live-complete-absent", "known-mismatch"),
        ("live-never-probed", "unknown"),
        ("live-truncated", "unknown"),
        ("live-failed-empty", "unknown"),
    ],
)
def test_configured_default_ownership_authority_table(case, expected):
    cfg: dict = {}
    raw_provider = "or-general"
    active_provider = "custom:or-general"
    live_models = None
    live_complete = None
    live_failed = None
    pool_providers = None

    if case == "static-built-in-visible":
        raw_provider = active_provider = "openai"
        cfg = {"model": {"default": "gpt-5.5", "provider": "openai"}}
    elif case == "static-custom-configured":
        cfg = {
            "model": {"default": MODEL, "provider": raw_provider},
            "providers": {raw_provider: {"models": [MODEL]}},
        }
    elif case == "fallback-declared":
        cfg = {"fallback_providers": [{"provider": raw_provider, "model": MODEL}]}
    elif case == "raw-key-bound-exposed-provider-differs":
        active_provider = "openrouter"
        cfg = {"providers": {raw_provider: {"models": [MODEL]}}}
    elif case == "configured-allowlist-live-incomplete":
        cfg = {"providers": {raw_provider: {"models": [MODEL]}}}
        live_models = {active_provider: []}
        live_complete = {active_provider: False}
    elif case == "built-in-absent-static":
        raw_provider = active_provider = "openai"
    elif case == "ambiguous-endpoint":
        raw_provider = active_provider = "custom"
        cfg = {"model": {"default": MODEL, "provider": "custom", "base_url": "https://example.invalid/v1"}}
    elif case == "raw-identity-cannot-bind":
        active_provider = "openrouter"
    elif case == "no-declared-source":
        raw_provider = active_provider = "custom"
    elif case == "named-custom-configured-no-live":
        cfg = {"custom_providers": [{"name": "Or General", "models": [MODEL]}]}
    elif case == "custom-record-configured-model":
        cfg = {"custom_providers": [{"name": "Or General", "model": MODEL}]}
    elif case == "credential-pool-complete":
        pool_providers = {active_provider}
    elif case == "base-url-and-key-no-catalog":
        cfg = {
            "providers": {
                raw_provider: {"base_url": "https://example.invalid/v1", "api_key": "dummy"},
            },
        }
    elif case == "live-complete-contains":
        live_models = {active_provider: [MODEL]}
        live_complete = {active_provider: True}
    elif case == "live-complete-absent":
        live_models = {active_provider: ["other-model"]}
        live_complete = {active_provider: True}
    elif case == "live-never-probed":
        cfg = {"providers": {raw_provider: {"base_url": "https://example.invalid/v1", "api_key": "dummy"}}}
    elif case == "live-truncated":
        live_models = {active_provider: []}
        live_complete = {active_provider: False}
        live_failed = {active_provider}
    elif case == "live-failed-empty":
        live_models = {active_provider: []}
        live_complete = {active_provider: False}
        live_failed = {active_provider}

    assert _ownership(
        model="gpt-5.5" if case == "static-built-in-visible" else MODEL,
        raw_provider=raw_provider,
        active_provider=active_provider,
        cfg=cfg,
        live_models_by_provider=live_models,
        live_complete_by_provider=live_complete,
        live_failed_by_provider=live_failed,
        credential_pool_providers=pool_providers,
    ) == expected


def test_session_ownership_applies_only_to_the_profiles_configured_pair(monkeypatch):
    monkeypatch.setattr(models, "_profile_default_model_state", lambda profile=None: (MODEL, "or-general"))
    calls = []
    monkeypatch.setattr(
        config,
        "get_cached_configured_default_ownership",
        lambda profile=None: calls.append(profile) or {"model": MODEL, "provider": "or-general", "state": "owned"},
    )

    assert models._configured_default_ownership_for_profile("work", MODEL, "or-general") == "owned"
    assert calls == ["work"]
    assert models._configured_default_ownership_for_profile("work", "other-model", "or-general") == "not-applicable"
    assert models._configured_default_ownership_for_profile("work", MODEL, "openrouter") == "not-applicable"
    assert models._configured_default_ownership_for_profile("work", MODEL, "custom:other") == "not-applicable"
    assert calls == ["work"]


@pytest.mark.parametrize(
    "state, expected_provider",
    [
        ("owned", "custom:or-general"),
        ("known-mismatch", None),
        ("unknown", None),
    ],
)
def test_session_create_helper_accepts_the_catalog_provider_id(
    monkeypatch, tmp_path, state, expected_provider
):
    """The catalog's resolved custom id names the configured raw provider."""
    import api.profiles as profiles

    monkeypatch.setattr(
        models, "_profile_default_model_state", lambda profile=None: (MODEL, "or-general")
    )
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda profile=None: tmp_path)
    monkeypatch.setattr(
        config,
        "get_config_for_profile_home",
        lambda *args, **kwargs: {
            "custom_providers": [{"name": "Or General", "models": [MODEL]}],
        },
    )
    monkeypatch.setattr(
        config,
        "get_cached_configured_default_ownership",
        lambda profile=None: {
            "model": MODEL,
            "provider": "or-general",
            "resolved_provider": "custom:or-general",
            "state": state,
        },
    )
    monkeypatch.setattr(
        routes,
        "_session_model_state_from_request",
        lambda model, provider: (model, provider),
    )
    monkeypatch.setattr(routes, "get_active_profile_name", lambda: "work")

    assert routes._session_create_model_state(
        {"profile": "work", "model": MODEL, "model_provider": "custom:or-general"}
    ) == (MODEL, expected_provider)


def test_session_create_helper_keeps_distinct_custom_provider_routes(monkeypatch, tmp_path):
    """Underscore folding must not merge two separately configured custom routes."""
    import api.profiles as profiles

    monkeypatch.setattr(
        models, "_profile_default_model_state", lambda profile=None: (MODEL, "team_a")
    )
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda profile=None: tmp_path)
    monkeypatch.setattr(
        config,
        "get_config_for_profile_home",
        lambda *args, **kwargs: {
            "custom_providers": [
                {"name": "team_a", "models": [MODEL]},
                {"name": "team-a", "models": [MODEL]},
            ],
        },
    )
    monkeypatch.setattr(
        config,
        "get_cached_configured_default_ownership",
        lambda profile=None: {
            "model": MODEL,
            "provider": "team_a",
            "resolved_provider": "custom:team_a",
            "state": "unknown",
        },
    )
    monkeypatch.setattr(
        routes,
        "_session_model_state_from_request",
        lambda model, provider: (model, provider),
    )
    monkeypatch.setattr(routes, "get_active_profile_name", lambda: "work")

    assert routes._session_create_model_state(
        {"profile": "work", "model": MODEL, "model_provider": "custom:team-a"}
    ) == (MODEL, "custom:team-a")


@pytest.mark.parametrize("state", ["owned", "known-mismatch", "unknown"])
def test_session_create_helper_keeps_only_owned_default_provider(monkeypatch, state):
    monkeypatch.setattr(routes, "_session_model_state_from_request", lambda *args: (MODEL, "or-general"))
    monkeypatch.setattr(models, "_configured_default_ownership_for_profile", lambda profile, model, provider: state)
    monkeypatch.setattr(routes, "get_active_profile_name", lambda: "work")

    model, provider = routes._session_create_model_state({"profile": "work"})

    assert model == MODEL
    assert provider == ("or-general" if state == "owned" else None)


def test_session_create_helper_leaves_an_explicit_non_default_pick_alone(monkeypatch):
    monkeypatch.setattr(routes, "_session_model_state_from_request", lambda *args: ("other-model", "openrouter"))
    monkeypatch.setattr(models, "_profile_default_model_state", lambda profile=None: (MODEL, "or-general"))
    monkeypatch.setattr(
        config,
        "get_cached_configured_default_ownership",
        lambda profile=None: (_ for _ in ()).throw(AssertionError("explicit pick must not read ownership")),
    )

    assert routes._session_create_model_state({"profile": "work"}) == ("other-model", "openrouter")


def test_disk_cache_round_trip_preserves_the_bounded_signal(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "_models_cache_path", tmp_path / "models_cache.json")
    monkeypatch.setattr(config, "_models_cache_source_fingerprint", lambda: {"isolated": True})
    monkeypatch.setattr(config, "_current_webui_version", lambda: "test-version")
    signal = {"model": MODEL, "provider": "or-general", "state": "known-mismatch"}
    cache = {
        "active_provider": "openrouter",
        "default_model": MODEL,
        "configured_model_badges": {},
        "groups": [],
        "configured_default_ownership": signal,
    }

    config._save_models_cache_to_disk(cache)
    loaded = config._load_models_cache_from_disk()

    assert loaded is not None
    assert loaded["configured_default_ownership"] == signal


def test_cached_signal_reader_is_profile_bound_and_never_rebuilds(monkeypatch):
    import api.profiles as profiles

    signal = {"model": MODEL, "provider": "or-general", "resolved_provider": None, "state": "owned"}
    cache = {
        "active_provider": "or-general",
        "default_model": MODEL,
        "configured_model_badges": {},
        "groups": [],
        "configured_default_ownership": signal,
    }
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "work")
    monkeypatch.setattr(config, "_models_cache_source_fingerprint", lambda: {"profile": "work"})
    monkeypatch.setattr(config, "_models_cache_provenance", (cache, {"profile": "other"}))
    monkeypatch.setattr(config, "_load_models_cache_from_disk", lambda: None)
    monkeypatch.setattr(
        config,
        "get_available_models",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not rebuild")),
    )

    assert config.get_cached_configured_default_ownership("other") is None
    assert config.get_cached_configured_default_ownership("work") is None

    monkeypatch.setattr(config, "_models_cache_provenance", (cache, {"profile": "work"}))
    assert config.get_cached_configured_default_ownership("work") == signal


def test_static_catalog_computes_owned_and_unknown_signals(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "_get_auth_store_path", lambda: tmp_path / "missing-auth.json")
    monkeypatch.setattr("api.providers._provider_has_key", lambda provider: False)
    monkeypatch.setattr(
        config,
        "cfg",
        {
            "model": {"default": MODEL, "provider": "or-general", "base_url": "https://example.invalid/v1"},
            "providers": {"or-general": {"base_url": "https://example.invalid/v1", "api_key": "dummy"}},
        },
    )

    unknown = config._static_models_catalog_without_live_probes()
    assert unknown["configured_default_ownership"]["state"] == "unknown"

    config.cfg["providers"]["or-general"]["models"] = [MODEL]
    owned = config._static_models_catalog_without_live_probes()
    assert owned["configured_default_ownership"]["state"] == "owned"


def test_static_catalog_marks_raw_key_to_other_provider_as_mismatch(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "_get_auth_store_path", lambda: tmp_path / "missing-auth.json")
    monkeypatch.setattr("api.providers._provider_has_key", lambda provider: False)
    monkeypatch.setattr(
        config,
        "cfg",
        {
            "model": {"default": MODEL, "provider": "or-general"},
            "providers": {"or-general": {"models": [MODEL]}},
        },
    )
    monkeypatch.setattr(config, "_resolve_configured_provider_id", lambda *args, **kwargs: "openrouter")

    catalog = config._static_models_catalog_without_live_probes()

    assert catalog["configured_default_ownership"]["state"] == "known-mismatch"


def test_live_catalog_uses_only_complete_probe_results(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "_get_auth_store_path", lambda: tmp_path / "missing-auth.json")
    monkeypatch.setattr("api.providers._provider_has_key", lambda provider: False)
    monkeypatch.setattr(config, "_models_cache_path", tmp_path / "models_cache.json")
    monkeypatch.setattr(config, "_models_cache_source_fingerprint", lambda: {"isolated": True})
    monkeypatch.setattr(config, "_current_webui_version", lambda: "test-version")
    monkeypatch.setattr(
        config,
        "cfg",
        {
            "model": {"default": MODEL, "provider": "or-general", "base_url": "https://example.invalid/v1"},
            "providers": {"or-general": {"base_url": "https://example.invalid/v1", "api_key": "dummy"}},
        },
    )
    try:
        config._cfg_mtime = config.Path(config._get_config_path()).stat().st_mtime
    except Exception:
        config._cfg_mtime = 0.0

    import json
    import urllib.request

    class ProbeResponse:
        def __init__(self, payload):
            self.payload = payload
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return json.dumps(self.payload).encode("utf-8")

    outcomes = [
        ({"data": [{"id": MODEL}]}, "owned"),
        ({"data": [{"id": "other-model"}]}, "known-mismatch"),
        (RuntimeError("probe failed"), "unknown"),
    ]
    for payload, expected in outcomes:
        config.invalidate_models_cache()
        if isinstance(payload, Exception):
            def fail_probe(*args, _error=payload, **kwargs):
                raise _error
            monkeypatch.setattr(urllib.request, "urlopen", fail_probe)
        else:
            monkeypatch.setattr(
                urllib.request,
                "urlopen",
                lambda *args, _payload=payload, **kwargs: ProbeResponse(_payload),
            )
        catalog = config.get_available_models(force_refresh=True)
        assert catalog["configured_default_ownership"]["state"] == expected
