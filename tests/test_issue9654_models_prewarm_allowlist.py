"""Regression coverage for #9654: an active-endpoint pre-warm must not widen a pinned allowlist.

When a custom provider's ``base_url`` is also the top-level ``model.base_url``,
step 4 of ``get_available_models()`` probes that endpoint live and records the
catalog under the provider's own key. A provider that pins its picker with
``discover_models: false`` plus a ``models:`` allowlist must keep exactly its
configured models — the shared pre-warm serves other consumers, it is not a
licence to widen this provider's list.

The pre-fix branch only skipped the probe when the pre-warm was absent
(``if _live_models is None``), so a pre-warmed catalog was appended in full and
the curated allowlist was silently replaced by the whole live catalog.
"""

import pytest


def _mock_named_catalog(monkeypatch, model_ids):
    """Mock the named-custom HTTP boundary, not the retired raw-ID producer."""
    import json
    import socket
    import urllib.request

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"data": [{"id": mid} for mid in model_ids]}).encode()

    requests = []

    def probe(request, **_kwargs):
        requests.append(request.full_url)
        assert request.full_url == "https://llm.example.com/v1/models"
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", probe)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
    ])
    return requests


def _provider_group(payload: dict, provider_id: str) -> dict:
    for group in payload.get("groups", []):
        if group.get("provider_id") == provider_id:
            return group
    raise AssertionError(f"provider group {provider_id!r} not found: {payload.get('groups')!r}")


def _setup_active_endpoint_provider(monkeypatch, tmp_path, provider_cfg, live_ids):
    """Wire a provider whose base_url is also the top-level model.base_url.

    That overlap is what makes step 4 (the active-endpoint probe) pre-warm the
    live catalog under the provider's own key.
    """
    import api.config as config

    cfg = {
        "model": {
            "default": "model-a",
            "provider": "custom:custom-llm",
            "base_url": "https://llm.example.com/v1",
        },
        "providers": {"custom:custom-llm": provider_cfg},
    }
    monkeypatch.setattr(config, "cfg", cfg, raising=False)
    monkeypatch.setattr(config, "_get_config_path", lambda: tmp_path / "config.yaml")
    monkeypatch.setattr(config, "_get_auth_store_path", lambda: tmp_path / "auth.json")
    monkeypatch.setattr(config, "_get_models_cache_path", lambda: tmp_path / "models_cache.json")
    monkeypatch.setattr(config, "_models_cache_source_fingerprint", lambda: {"test": "fingerprint"})
    monkeypatch.setattr(config, "reload_config_if_stale", lambda: None)
    monkeypatch.setattr(config, "reload_config", lambda: None)
    monkeypatch.setattr(config, "_cfg_mtime", 0.0, raising=False)
    monkeypatch.setattr(config, "_LIVE_REBUILD_BUDGET_SECONDS", 0.0, raising=False)
    requests = _mock_named_catalog(monkeypatch, live_ids)
    config.invalidate_models_cache()
    return config, requests


def test_pinned_allowlist_survives_active_endpoint_prewarm(monkeypatch, tmp_path):
    """`discover_models: false` keeps exactly the allowlist when step 4 pre-warmed live IDs."""
    provider_cfg = {
        "name": "Custom LLM",
        "base_url": "https://llm.example.com/v1",
        "api_key": "***",
        "discover_models": False,
        "models": {"model-a": {}, "model-b": {}},
    }
    live_ids = ["model-a", "model-b", "model-c", "model-d", "model-e"]
    config, requests = _setup_active_endpoint_provider(monkeypatch, tmp_path, provider_cfg, live_ids)

    payload = config.get_available_models(force_refresh=True)
    group = _provider_group(payload, "custom:custom-llm")
    ids = [m["id"] for m in group["models"]]

    assert ids == ["model-a", "model-b"]
    # The active-endpoint probe still ran (it feeds other consumers); the
    # pinned provider simply must not adopt its result.
    assert requests == ["https://llm.example.com/v1/models"]


def test_pinned_allowlist_survives_prewarm_string_form(monkeypatch, tmp_path):
    """The Agent-compatible string opt-out (`discover_models: "false"`) behaves the same."""
    provider_cfg = {
        "name": "Custom LLM",
        "base_url": "https://llm.example.com/v1",
        "api_key": "***",
        "discover_models": "false",
        "models": {"model-a": {}, "model-b": {}},
    }
    live_ids = ["model-a", "model-b", "model-c"]
    config, requests = _setup_active_endpoint_provider(monkeypatch, tmp_path, provider_cfg, live_ids)

    payload = config.get_available_models(force_refresh=True)
    group = _provider_group(payload, "custom:custom-llm")
    ids = [m["id"] for m in group["models"]]

    assert ids == ["model-a", "model-b"]
    assert requests == ["https://llm.example.com/v1/models"]


def test_discovered_catalog_still_uses_live_prewarm(monkeypatch, tmp_path):
    """The pre-warm stays authoritative for a provider that did NOT pin (models_discovered)."""
    provider_cfg = {
        "name": "Custom LLM",
        "base_url": "https://llm.example.com/v1",
        "api_key": "***",
        "models_discovered": True,
        "models": {"model-a": {"supports_vision": True}},
    }
    live_ids = ["model-a", "model-b", "model-c"]
    config, requests = _setup_active_endpoint_provider(monkeypatch, tmp_path, provider_cfg, live_ids)

    payload = config.get_available_models(force_refresh=True)
    group = _provider_group(payload, "custom:custom-llm")
    ids = [m["id"] for m in group["models"]]

    assert ids == live_ids
    assert requests == ["https://llm.example.com/v1/models"]


def test_metadata_only_mapping_keeps_live_prewarm(monkeypatch, tmp_path):
    """A dict-shaped ``models`` mapping without flags is per-model metadata, not a pin.

    The Hermes setup flow persists entries like
    ``{model-a: {supports_vision: true}}``; treating those keys as an
    allowlist would collapse the picker to the saved default while
    ``/api/models/live`` keeps the full catalog. The shared pre-warm must
    stay visible (#9654 review).
    """
    provider_cfg = {
        "name": "Custom LLM",
        "base_url": "https://llm.example.com/v1",
        "api_key": "***",
        "models": {"model-z": {"supports_vision": True}},
    }
    live_ids = ["model-a", "model-b", "model-c"]
    config, requests = _setup_active_endpoint_provider(monkeypatch, tmp_path, provider_cfg, live_ids)

    payload = config.get_available_models(force_refresh=True)
    group = _provider_group(payload, "custom:custom-llm")
    ids = [m["id"] for m in group["models"]]

    # Pre-warmed live catalog first, then the configured entry as a sticky
    # fallback (it is not part of the live catalog here).
    assert ids == ["model-a", "model-b", "model-c", "model-z"]
    assert requests == ["https://llm.example.com/v1/models"]


def test_list_allowlist_without_discover_flag_stays_pinned(monkeypatch, tmp_path):
    """A list-shaped ``models`` is a plain allowlist even without `discover_models: false`."""
    provider_cfg = {
        "name": "Custom LLM",
        "base_url": "https://llm.example.com/v1",
        "api_key": "***",
        "models": ["model-a", "model-b"],
    }
    live_ids = ["model-a", "model-b", "model-c"]
    config, requests = _setup_active_endpoint_provider(monkeypatch, tmp_path, provider_cfg, live_ids)

    payload = config.get_available_models(force_refresh=True)
    group = _provider_group(payload, "custom:custom-llm")
    ids = [m["id"] for m in group["models"]]

    assert ids == ["model-a", "model-b"]
    assert requests == ["https://llm.example.com/v1/models"]


def test_discovered_mapping_with_explicit_optout_stays_pinned(monkeypatch, tmp_path):
    """`discover_models: false` re-pins even a `models_discovered` mapping (Agent opt-out wins)."""
    provider_cfg = {
        "name": "Custom LLM",
        "base_url": "https://llm.example.com/v1",
        "api_key": "***",
        "models_discovered": True,
        "discover_models": False,
        "models": {"model-a": {}, "model-b": {}},
    }
    live_ids = ["model-a", "model-b", "model-c"]
    config, requests = _setup_active_endpoint_provider(monkeypatch, tmp_path, provider_cfg, live_ids)

    payload = config.get_available_models(force_refresh=True)
    group = _provider_group(payload, "custom:custom-llm")
    ids = [m["id"] for m in group["models"]]

    assert ids == ["model-a", "model-b"]
    assert requests == ["https://llm.example.com/v1/models"]


def test_discover_false_without_models_keeps_only_singular_model(monkeypatch, tmp_path):
    """`discover_models: false` disables discovery even without a plural `models:` field."""
    provider_cfg = {
        "name": "Custom LLM",
        "base_url": "https://llm.example.com/v1",
        "api_key": "***",
        "model": "model-a",
        "discover_models": False,
    }
    live_ids = ["model-a", "model-b", "model-c"]
    config, requests = _setup_active_endpoint_provider(monkeypatch, tmp_path, provider_cfg, live_ids)

    payload = config.get_available_models(force_refresh=True)
    group = _provider_group(payload, "custom:custom-llm")

    assert [m["id"] for m in group["models"]] == ["model-a"]
    assert requests == ["https://llm.example.com/v1/models"]


@pytest.mark.parametrize(
    "models_value",
    [
        pytest.param('["model-a", "model-b"]', id="json-array-string"),
        pytest.param("['model-a', 'model-b']", id="python-literal-string"),
    ],
)
def test_serialized_allowlist_survives_active_endpoint_prewarm(monkeypatch, tmp_path, models_value):
    """Stringified arrays are allowlists on `/api/models/live` and must pin `/api/models` too."""
    provider_cfg = {
        "name": "Custom LLM",
        "base_url": "https://llm.example.com/v1",
        "api_key": "***",
        "models": models_value,
    }
    live_ids = ["model-a", "model-b", "model-c"]
    config, requests = _setup_active_endpoint_provider(monkeypatch, tmp_path, provider_cfg, live_ids)

    payload = config.get_available_models(force_refresh=True)
    group = _provider_group(payload, "custom:custom-llm")

    assert [m["id"] for m in group["models"]] == ["model-a", "model-b"]
    assert requests == ["https://llm.example.com/v1/models"]


def test_legacy_sentinel_keys_are_not_exposed_as_models(monkeypatch, tmp_path):
    """Legacy in-mapping sentinels must not become selectable model IDs."""
    provider_cfg = {
        "name": "Custom LLM",
        "base_url": "https://llm.example.com/v1",
        "api_key": "***",
        "discover_models": False,
        "models": {
            "model-a": {},
            "__explicit_model_allowlist__": True,
            "__discovered_model_catalog__": True,
            " ": {},
        },
    }
    live_ids = ["model-a", "model-b", "model-c"]
    config, requests = _setup_active_endpoint_provider(monkeypatch, tmp_path, provider_cfg, live_ids)

    payload = config.get_available_models(force_refresh=True)
    group = _provider_group(payload, "custom:custom-llm")

    assert [m["id"] for m in group["models"]] == ["model-a"]
    assert requests == ["https://llm.example.com/v1/models"]


def test_sentinel_only_pin_does_not_reinject_prewarmed_catalog(monkeypatch, tmp_path):
    """A pin with no real IDs must not fall back to the pre-warmed live catalog."""
    provider_cfg = {
        "name": "Custom LLM",
        "base_url": "https://llm.example.com/v1",
        "api_key": "***",
        "discover_models": False,
        "models": {
            "__explicit_model_allowlist__": True,
            "__discovered_model_catalog__": True,
        },
    }
    live_ids = ["model-a", "model-b", "model-c"]
    config, requests = _setup_active_endpoint_provider(monkeypatch, tmp_path, provider_cfg, live_ids)

    payload = config.get_available_models(force_refresh=True)

    assert not any(
        group.get("provider_id") == "custom:custom-llm"
        for group in payload.get("groups", [])
    )
    assert requests == ["https://llm.example.com/v1/models"]


def test_metadata_only_mapping_without_prewarm_keeps_static_catalog(monkeypatch, tmp_path):
    """Native static catalogs must not gain a live probe when no pre-warm exists (#8428)."""
    provider_cfg = {
        "name": "Custom LLM",
        "base_url": "https://llm.example.com/v1",
        "api_key": "***",
        "models": {"model-z": {"supports_vision": True}},
    }
    live_ids = ["model-a", "model-b", "model-c"]
    config, requests = _setup_active_endpoint_provider(monkeypatch, tmp_path, provider_cfg, live_ids)
    config.cfg["model"].pop("base_url")

    payload = config.get_available_models(force_refresh=True)
    group = _provider_group(payload, "custom:custom-llm")

    assert [m["id"] for m in group["models"]] == ["model-z"]
    assert requests == []


def test_legacy_discovered_sentinel_without_prewarm_uses_live_catalog(monkeypatch, tmp_path):
    """The legacy discovered-catalog sentinel must defer to live discovery like the entry flag."""
    provider_cfg = {
        "name": "Custom LLM",
        "base_url": "https://llm.example.com/v1",
        "api_key": "***",
        "models": {
            "model-a": {},
            "__discovered_model_catalog__": True,
        },
    }
    live_ids = ["model-a", "model-b", "model-c"]
    config, requests = _setup_active_endpoint_provider(monkeypatch, tmp_path, provider_cfg, live_ids)
    config.cfg["model"].pop("base_url")

    payload = config.get_available_models(force_refresh=True)
    group = _provider_group(payload, "custom:custom-llm")

    assert [m["id"] for m in group["models"]] == live_ids
    assert requests == ["https://llm.example.com/v1/models"]
