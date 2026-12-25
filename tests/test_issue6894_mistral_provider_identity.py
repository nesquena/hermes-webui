"""Regression tests for #6894 — Mistral models never appear even though the
API key is configured.

Root cause: a provider-identity split.  The WebUI keyed Mistral as
``mistralai`` (``api/providers.py:_PROVIDER_ENV_VAR``,
``api/config.py:_PROVIDER_MODELS`` / ``_PROVIDER_DISPLAY`` /
``_build_available_models_uncached`` env detection, ``api/routes.py:
_OPENAI_COMPAT_ENDPOINTS``, ``api/onboarding.py:
_SUPPORTED_PROVIDER_SETUPS``), while every agent-side surface —
``hermes_cli.models.provider_model_ids``, ``_MODELS_DEV_PREFERRED``,
``hermes_cli/config_defaults`` STT/TTS — answers to the bare slug
``mistral``.  Neither the WebUI's ``_PROVIDER_ALIASES`` nor the agent's
carried a ``mistralai`` ↔ ``mistral`` entry, so nothing normalised the pair.

Consequence: ``/api/models/live?provider=mistral`` succeeded (the agent
resolves that slug) while the cached ``/api/models`` catalog emitted a group
under ``provider_id: mistralai`` — a provider id the agent cannot resolve —
or dropped the group entirely.

The fix picks ONE canonical identity, ``mistral``, across key detection,
live discovery, catalog grouping, saved default, new-session state and
runtime dispatch, and keeps ``mistralai`` as a read-only alias so configs
written by earlier WebUI builds keep resolving.

Acceptance chain (maintainer's words): add key → ``/api/models`` contains
Mistral → save a Mistral default (via ``/api/default-model``, NOT
``/api/settings``) → start a new chat with the same provider.
"""

from __future__ import annotations

import io
import json
import sys
import types
from urllib.parse import urlparse

import pytest
import yaml

import api.config as config
import api.onboarding as onboarding
import api.profiles as profiles
import api.providers as providers
import api.routes as routes


# Live Mistral ids as the agent reports them.  ``mistral`` resolves;
# ``mistralai`` does not — that asymmetry is the whole bug.
_MISTRAL_LIVE_IDS = [
    "mistral-large-latest",
    "mistral-small-latest",
    "ministral-14b-2512",
    "devstral-medium-latest",
]


def _scrub_provider_env(monkeypatch) -> None:
    for var in (
        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY",
        "DEEPSEEK_API_KEY", "XAI_API_KEY", "GROQ_API_KEY",
        "MISTRAL_API_KEY", "OPENROUTER_API_KEY",
        "OLLAMA_CLOUD_API_KEY", "OLLAMA_API_KEY",
        "GLM_API_KEY", "KIMI_API_KEY", "MOONSHOT_API_KEY",
        "MINIMAX_API_KEY", "MINIMAX_CN_API_KEY",
        "XIAOMI_API_KEY",
        "OPENCODE_ZEN_API_KEY", "OPENCODE_GO_API_KEY",
        "NOUS_API_KEY", "NVIDIA_API_KEY", "LM_API_KEY", "LMSTUDIO_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)


def _install_fake_hermes_cli(monkeypatch) -> None:
    """Stub ``hermes_cli`` so provider discovery is deterministic offline.

    Mirrors the real agent's Mistral behaviour: ``provider_model_ids``
    resolves the bare ``mistral`` slug and returns nothing for any other
    spelling of it.
    """
    fake_pkg = types.ModuleType("hermes_cli")
    fake_pkg.__path__ = []

    fake_models = types.ModuleType("hermes_cli.models")
    fake_models.list_available_providers = lambda: [
        {"id": "mistral", "label": "Mistral", "aliases": [], "authenticated": True},
    ]
    fake_models.provider_model_ids = lambda pid: (
        list(_MISTRAL_LIVE_IDS) if str(pid or "").strip().lower() == "mistral" else []
    )

    fake_auth = types.ModuleType("hermes_cli.auth")
    fake_auth.get_auth_status = lambda _pid: {}

    monkeypatch.setitem(sys.modules, "hermes_cli", fake_pkg)
    monkeypatch.setitem(sys.modules, "hermes_cli.models", fake_models)
    monkeypatch.setitem(sys.modules, "hermes_cli.auth", fake_auth)
    monkeypatch.delitem(sys.modules, "agent.credential_pool", raising=False)
    monkeypatch.delitem(sys.modules, "agent", raising=False)

    config.invalidate_models_cache()


def _swap_in_test_config(extra_cfg: dict):
    old_cfg = dict(config.cfg)
    old_mtime = config._cfg_mtime
    config.cfg.clear()
    config.cfg["model"] = {}
    config.cfg.update(extra_cfg)
    try:
        config._cfg_mtime = config.Path(config._get_config_path()).stat().st_mtime
    except Exception:
        config._cfg_mtime = 0.0

    def _restore():
        config.cfg.clear()
        config.cfg.update(old_cfg)
        config._cfg_mtime = old_mtime

    return _restore


def _mistral_groups(catalog: dict) -> list[dict]:
    return [
        g for g in catalog.get("groups", [])
        if "mistral" in (g.get("provider_id") or "").lower()
        or "mistral" in (g.get("provider") or "").lower()
    ]


def _stub_provider_name_ambiguity_guard(monkeypatch) -> None:
    """Neutralise #8690's provider-name ambiguity guard for a repair test.

    #8690 landed on master after this branch forked: when two ``providers:``
    records claim one built-in name it refuses the route fail-closed BEFORE
    any record is chosen, which pre-empts the whole-record repair for the
    legacy spelling (the merge commit runs master's guard, the branch alone
    does not carry it). The repair stays live for the canonical spelling, for
    non-built-in slugs and for single-record shapes, and its own verdict is
    pinned unstubbed in :class:`TestAmbiguousNameRefusalCoexistsWithTheRepair`.
    On a tree without the guard this patch is a no-op (``raising=False``).
    """
    monkeypatch.setattr(
        config,
        "provider_name_ambiguity_verdict",
        lambda provider, _cfg=None: None,
        raising=False,
    )


# ────────────────────────────────────────────────────────────────────────
# Section 1 — one canonical identity in every WebUI table
# ────────────────────────────────────────────────────────────────────────


class TestSingleCanonicalIdentity:
    """Every table that names Mistral must use the same canonical slug."""

    def test_canonical_slug_is_mistral(self):
        from api.config import _canonicalise_provider_id, _resolve_provider_alias

        # _resolve_provider_alias lowercases and trims but does NOT fold
        # underscores, so ``mistral_ai`` only canonicalises through
        # _canonicalise_provider_id (which folds _ → -) below.
        for raw in ("mistral", "mistralai", "mistral-ai"):
            assert _resolve_provider_alias(raw) == "mistral", (
                f"{raw!r} must resolve to the canonical 'mistral' slug"
            )
        for raw in ("mistral", "Mistral", "MISTRAL", "mistralai", "MistralAI",
                    "mistral_ai", "mistral-ai"):
            assert _canonicalise_provider_id(raw) == "mistral", (
                f"{raw!r} must canonicalise to 'mistral'"
            )

    def test_canonicalisation_is_idempotent(self):
        from api.config import _canonicalise_provider_id

        for raw in ("mistralai", "MISTRAL_AI", "mistral-ai", "mistral"):
            once = _canonicalise_provider_id(raw)
            assert _canonicalise_provider_id(once) == once

    def test_legacy_alias_is_read_only(self):
        """``mistralai`` must be an alias, never a second canonical key."""
        from api.config import _PROVIDER_ALIASES, _PROVIDER_DISPLAY, _PROVIDER_MODELS

        assert _PROVIDER_ALIASES.get("mistralai") == "mistral"
        assert "mistralai" not in _PROVIDER_DISPLAY, (
            "'mistralai' must not be a second canonical display key"
        )
        assert "mistralai" not in _PROVIDER_MODELS, (
            "'mistralai' must not be a second canonical catalog key"
        )
        assert "mistral" in _PROVIDER_DISPLAY
        assert "mistral" in _PROVIDER_MODELS

    def test_env_var_table_uses_canonical_slug(self):
        assert providers._PROVIDER_ENV_VAR.get("mistral") == "MISTRAL_API_KEY"
        assert "mistralai" not in providers._PROVIDER_ENV_VAR

    def test_openai_compat_endpoint_uses_canonical_slug(self):
        assert routes._OPENAI_COMPAT_ENDPOINTS.get("mistral") == "https://api.mistral.ai/v1"
        assert "mistralai" not in routes._OPENAI_COMPAT_ENDPOINTS

    def test_onboarding_setup_uses_canonical_slug(self):
        assert "mistral" in onboarding._SUPPORTED_PROVIDER_SETUPS
        assert "mistralai" not in onboarding._SUPPORTED_PROVIDER_SETUPS
        assert onboarding._SUPPORTED_PROVIDER_SETUPS["mistral"]["env_var"] == "MISTRAL_API_KEY"

    def test_env_detection_adds_canonical_slug(self):
        with open("api/config.py", encoding="utf-8") as f:
            src = f.read()
        assert 'add("mistral")' in src, (
            "MISTRAL_API_KEY detection must add the canonical 'mistral' slug"
        )
        assert 'add("mistralai")' not in src, (
            "no detection path may add the non-canonical 'mistralai' slug"
        )


# ────────────────────────────────────────────────────────────────────────
# Section 2 — key detection and live discovery share the identity
# ────────────────────────────────────────────────────────────────────────


class TestKeyDetectionAndLiveDiscovery:
    def test_live_discovery_resolves_both_spellings(self, monkeypatch):
        """``_read_live_provider_model_ids`` tries the alias as a secondary
        candidate, so a legacy ``mistralai`` caller still gets the catalog."""
        _install_fake_hermes_cli(monkeypatch)
        for pid in ("mistral", "mistralai"):
            ids = config._read_live_provider_model_ids(pid)
            assert ids, f"live discovery returned nothing for {pid!r}"
            assert "mistral-large-latest" in ids

    def test_key_detection_uses_canonical_env_var(self, monkeypatch, tmp_path):
        _scrub_provider_env(monkeypatch)
        monkeypatch.setenv("MISTRAL_API_KEY", "fake-mistral-key")
        monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path)
        assert providers._provider_has_key("mistral") is True
        assert providers._provider_env_var_for("mistral") == "MISTRAL_API_KEY"

    def test_static_catalog_reports_canonical_provider_id(self, monkeypatch, tmp_path):
        """The network-free catalog is the cached /api/models surface: its
        group must carry the canonical provider id, not the alias."""
        _scrub_provider_env(monkeypatch)
        monkeypatch.setenv("MISTRAL_API_KEY", "fake-mistral-key")
        monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path)
        _install_fake_hermes_cli(monkeypatch)

        catalog = config._static_models_catalog_without_live_probes()
        groups = _mistral_groups(catalog)
        assert len(groups) == 1, (
            f"expected exactly one Mistral group, got "
            f"{[(g['provider'], g['provider_id']) for g in groups]}"
        )
        assert groups[0]["provider_id"] == "mistral", (
            f"catalog group must use the canonical 'mistral' id, got "
            f"{groups[0]['provider_id']!r}"
        )


# ────────────────────────────────────────────────────────────────────────
# Section 3 — the maintainer's acceptance chain
# ────────────────────────────────────────────────────────────────────────


class TestAcceptanceChain:
    """add key → /api/models contains Mistral → save a Mistral default →
    start a new chat with the same provider."""

    def _build_catalog(self, monkeypatch, tmp_path, cfg_extra: dict) -> dict:
        _scrub_provider_env(monkeypatch)
        monkeypatch.setenv("MISTRAL_API_KEY", "fake-mistral-key")
        monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path)
        _install_fake_hermes_cli(monkeypatch)
        restore = _swap_in_test_config(cfg_extra)
        try:
            return config.get_available_models(force_refresh=True)
        finally:
            restore()

    def test_step1_catalog_contains_mistral_with_live_models(self, monkeypatch, tmp_path):
        catalog = self._build_catalog(
            monkeypatch, tmp_path,
            {"providers": {"mistral": {}}},
        )
        groups = _mistral_groups(catalog)
        assert len(groups) == 1, (
            f"expected exactly one Mistral group, got "
            f"{[(g['provider'], g['provider_id']) for g in groups]}"
        )
        group = groups[0]
        assert group["provider_id"] == "mistral", (
            f"group must use the canonical 'mistral' id, got {group['provider_id']!r}"
        )
        model_ids = [m["id"] for m in group.get("models", [])]
        assert "mistral-large-latest" in model_ids, (
            f"Mistral group must carry the live catalog, got {model_ids}"
        )
        assert "devstral-medium-latest" in model_ids, (
            f"Mistral group must carry the live catalog, got {model_ids}"
        )

    def test_step2_saving_default_keeps_canonical_provider(self, monkeypatch, tmp_path):
        """The UI persists through /api/default-model (not /api/settings)."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text("model: {}\n", encoding="utf-8")
        old_cfg = dict(config.cfg)
        old_mtime = config._cfg_mtime
        old_path = config._cfg_path
        monkeypatch.setattr(config, "_get_config_path", lambda: config_file)
        config.cfg.clear()
        config.cfg["model"] = {}
        config._cfg_path = config_file
        config._cfg_mtime = config_file.stat().st_mtime
        try:
            result = config.set_hermes_default_model(
                "mistral-large-latest", provider="mistral"
            )
            saved = yaml.safe_load(config_file.read_text(encoding="utf-8"))
        finally:
            config.cfg.clear()
            config.cfg.update(old_cfg)
            config._cfg_mtime = old_mtime
            config._cfg_path = old_path
            config.invalidate_models_cache()

        assert result["ok"] is True
        assert saved["model"]["provider"] == "mistral", (
            f"saved default must persist the canonical provider, got "
            f"{saved['model'].get('provider')!r}"
        )
        assert saved["model"]["default"] == "mistral-large-latest"

    def test_step2_default_model_route_persists_canonical_provider(self, monkeypatch, tmp_path):
        """Exercise the real POST /api/default-model route the UI calls."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text("model: {}\n", encoding="utf-8")
        old_cfg = dict(config.cfg)
        old_mtime = config._cfg_mtime
        old_path = config._cfg_path
        monkeypatch.setattr(config, "_get_config_path", lambda: config_file)
        config.cfg.clear()
        config.cfg["model"] = {}
        config._cfg_path = config_file
        config._cfg_mtime = config_file.stat().st_mtime
        try:
            body = json.dumps(
                {"model": "mistral-large-latest", "provider": "mistral"}
            ).encode("utf-8")
            handler = _FakeHandler(body_bytes=body)
            handled = routes.handle_post(handler, urlparse("/api/default-model"))
            saved = yaml.safe_load(config_file.read_text(encoding="utf-8"))
        finally:
            config.cfg.clear()
            config.cfg.update(old_cfg)
            config._cfg_mtime = old_mtime
            config._cfg_path = old_path
            config.invalidate_models_cache()

        assert handled is not False
        assert handler.status in (200, None), (
            f"POST /api/default-model failed with {handler.status}: "
            f"{handler.json_body()}"
        )
        payload = handler.json_body()
        assert payload.get("provider") == "mistral", (
            f"/api/default-model must answer with the canonical provider, got "
            f"{payload.get('provider')!r}"
        )
        assert saved["model"]["provider"] == "mistral", (
            f"/api/default-model must persist the canonical provider, got "
            f"{saved['model'].get('provider')!r}"
        )

    def test_step3_new_session_uses_the_same_provider(self, monkeypatch):
        """A new chat seeded from the picker's group must keep 'mistral'."""
        model, provider = routes._session_model_state_from_request(
            "mistral-large-latest", "mistral"
        )
        assert model == "mistral-large-latest"
        assert provider == "mistral", (
            f"new-session state must carry the canonical provider, got {provider!r}"
        )

        # The picker's @provider:model routing hint keeps its shape; what
        # matters is that the provider half is the canonical slug.
        model, provider = routes._session_model_state_from_request(
            "@mistral:mistral-large-latest", None
        )
        assert model == "@mistral:mistral-large-latest"
        assert provider == "mistral", (
            f"new-session state must carry the canonical provider, got {provider!r}"
        )

    def test_step3_runtime_dispatch_resolves_canonical_provider(self, monkeypatch):
        monkeypatch.setattr(config, "cfg", {
            "model": {"provider": "mistral", "default": "mistral-large-latest"},
            "providers": {"mistral": {"api_key": "fake-mistral-key"}},
            "custom_providers": [],
        })
        try:
            model, provider, base_url = config.resolve_model_provider(
                "@mistral:mistral-large-latest"
            )
        finally:
            config.reload_config()

        assert model == "mistral-large-latest"
        assert provider == "mistral", (
            f"runtime dispatch must resolve to the canonical provider, got {provider!r}"
        )

    def test_legacy_mistralai_config_still_resolves_to_canonical(self, monkeypatch, tmp_path):
        """A config.yaml written by an older WebUI keeps working."""
        _scrub_provider_env(monkeypatch)
        monkeypatch.setenv("MISTRAL_API_KEY", "fake-mistral-key")
        monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path)
        _install_fake_hermes_cli(monkeypatch)

        restore = _swap_in_test_config({
            "model": {"provider": "mistralai", "default": "mistral-large-latest"},
            "providers": {"mistralai": {"api_key": "fake-mistral-key"}},
        })
        try:
            catalog = config.get_available_models(force_refresh=True)
        finally:
            restore()

        groups = _mistral_groups(catalog)
        assert len(groups) == 1, (
            f"legacy 'mistralai' config must collapse to ONE group, got "
            f"{[(g['provider'], g['provider_id']) for g in groups]}"
        )
        assert groups[0]["provider_id"] == "mistral"
        assert catalog.get("active_provider") == "mistral"

    def test_full_chain_add_key_to_new_chat(self, monkeypatch, tmp_path):
        """The maintainer's acceptance chain, driven end-to-end.

        add key → /api/models contains Mistral → save a Mistral default via
        /api/default-model → start a new chat with the SAME provider id the
        picker emitted.  Every hop consumes the previous hop's output, so a
        break anywhere in the identity chain fails here.
        """
        config_file = tmp_path / "config.yaml"
        config_file.write_text("model: {}\n", encoding="utf-8")
        _scrub_provider_env(monkeypatch)
        monkeypatch.setenv("MISTRAL_API_KEY", "fake-mistral-key")
        monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path)
        _install_fake_hermes_cli(monkeypatch)

        old_cfg = dict(config.cfg)
        old_mtime = config._cfg_mtime
        old_path = config._cfg_path
        monkeypatch.setattr(config, "_get_config_path", lambda: config_file)
        config.cfg.clear()
        config.cfg["model"] = {}
        config.cfg["providers"] = {"mistral": {}}
        config._cfg_path = config_file
        config._cfg_mtime = config_file.stat().st_mtime
        try:
            # ── hop 1: /api/models contains Mistral ───────────────────────
            catalog = config.get_available_models(force_refresh=True)
            groups = _mistral_groups(catalog)
            assert len(groups) == 1, (
                f"expected exactly one Mistral group, got "
                f"{[(g['provider'], g['provider_id']) for g in groups]}"
            )
            provider_id = groups[0]["provider_id"]
            model_id = groups[0]["models"][0]["id"]

            # ── hop 2: save a Mistral default through /api/default-model ───
            body = json.dumps({"model": model_id, "provider": provider_id}).encode("utf-8")
            handler = _FakeHandler(body_bytes=body)
            routes.handle_post(handler, urlparse("/api/default-model"))
            saved = yaml.safe_load(config_file.read_text(encoding="utf-8"))

            assert saved["model"]["provider"] == provider_id, (
                f"saved default must keep the picker's provider id, got "
                f"{saved['model'].get('provider')!r} (picker emitted {provider_id!r})"
            )

            # ── hop 3: a new chat with the same provider ──────────────────
            new_model, new_provider = routes._session_model_state_from_request(
                model_id, provider_id
            )
            assert new_provider == provider_id
        finally:
            config.cfg.clear()
            config.cfg.update(old_cfg)
            config._cfg_mtime = old_mtime
            config._cfg_path = old_path
            config.invalidate_models_cache()

        assert provider_id == "mistral", (
            f"the whole chain must run on the canonical 'mistral' identity, "
            f"but the picker emitted {provider_id!r}"
        )


# ────────────────────────────────────────────────────────────────────────
# Section 4 — a legacy raw record keeps its endpoint (#8664 review P2)
# ────────────────────────────────────────────────────────────────────────

_LEGACY_MISTRAL_RECORD = {
    "api_key": "legacy-record-canary",
    "base_url": "https://legacy-relay.example/v1",
    "models": ["mistral-small-latest"],
}
# The review's fixture: an unrelated active provider, a Mistral record
# written under the legacy ``mistralai`` key, and no ambient Mistral key.
_LEGACY_MISTRAL_CFG = {
    "model": {"provider": "anthropic", "default": "unrelated-model"},
    "providers": {"mistralai": dict(_LEGACY_MISTRAL_RECORD)},
}


def _static_catalog(monkeypatch, tmp_path, cfg_extra: dict) -> dict:
    """Network-free /api/models surface for *cfg_extra* (test cfg only)."""
    _scrub_provider_env(monkeypatch)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path)
    _install_fake_hermes_cli(monkeypatch)
    restore = _swap_in_test_config(cfg_extra)
    try:
        return config._static_models_catalog_without_live_probes()
    finally:
        restore()


class TestLegacyRecordEndpointRetention:
    """The catalog emits the canonical ``@mistral:`` option; the endpoint it
    must route to still lives on the legacy ``providers.mistralai`` record."""

    def test_canonical_option_resolves_to_the_legacy_endpoint(self, monkeypatch, tmp_path):
        catalog = _static_catalog(monkeypatch, tmp_path, _LEGACY_MISTRAL_CFG)
        groups = _mistral_groups(catalog)
        assert len(groups) == 1
        assert groups[0]["provider_id"] == "mistral"
        option = groups[0]["models"][0]["id"]
        assert option == "@mistral:mistral-small-latest", (
            f"static catalog must emit the canonical option, got {option!r}"
        )

        restore = _swap_in_test_config(_LEGACY_MISTRAL_CFG)
        try:
            resolved = config.resolve_model_provider(option)
        finally:
            restore()
        assert resolved == (
            "mistral-small-latest",
            "mistral",
            "https://legacy-relay.example/v1",
        ), (
            "the canonical option must keep routing to the legacy record's "
            f"endpoint, got {resolved!r}"
        )

    def test_base_url_lookup_finds_the_legacy_record_for_either_spelling(self):
        restore = _swap_in_test_config(_LEGACY_MISTRAL_CFG)
        try:
            for spelling in ("mistral", "mistralai"):
                assert config._raw_provider_key_for_provider_id(spelling) == "mistralai", (
                    f"{spelling!r} must resolve to the legacy raw config key"
                )
                assert config._get_provider_base_url(spelling) == (
                    "https://legacy-relay.example/v1"
                ), f"{spelling!r} lost the legacy record's endpoint"
        finally:
            restore()

    def test_legacy_option_from_an_older_build_still_keeps_its_endpoint(self):
        """A session stored by the frozen base carries ``@mistralai:...``."""
        restore = _swap_in_test_config(_LEGACY_MISTRAL_CFG)
        try:
            resolved = config.resolve_model_provider("@mistralai:mistral-small-latest")
        finally:
            restore()
        assert resolved == (
            "mistral-small-latest",
            "mistralai",
            "https://legacy-relay.example/v1",
        ), f"the legacy option must keep its endpoint, got {resolved!r}"

    def test_legacy_active_model_block_base_url_survives_canonical_request(self):
        """``model.provider: mistralai`` + ``model.base_url`` (the historical
        single-record shape) must still answer a canonical request."""
        restore = _swap_in_test_config({
            "model": {
                "provider": "mistralai",
                "default": "mistral-small-latest",
                "base_url": "https://legacy-relay.example/v1",
            },
            "providers": {"mistralai": {"api_key": "legacy-record-canary"}},
        })
        try:
            assert config._get_provider_base_url("mistral") == (
                "https://legacy-relay.example/v1"
            )
            assert config._get_provider_base_url("mistralai") == (
                "https://legacy-relay.example/v1"
            )
        finally:
            restore()

    def test_unrelated_provider_record_is_untouched(self):
        """The alias-aware lookup must not leak across providers."""
        restore = _swap_in_test_config({
            "model": {"provider": "anthropic", "default": "unrelated-model"},
            "providers": {
                "mistralai": dict(_LEGACY_MISTRAL_RECORD),
                "anthropic": {"base_url": "https://anthropic-relay.example/v1"},
            },
        })
        try:
            assert config._get_provider_base_url("anthropic") == (
                "https://anthropic-relay.example/v1"
            )
            assert config._get_provider_base_url("openai") is None
        finally:
            restore()


# ────────────────────────────────────────────────────────────────────────
# Section 5 — canonical+legacy record collision semantics (#8664 review)
# ────────────────────────────────────────────────────────────────────────

# Documented rule: when BOTH ``providers.mistral`` and ``providers.mistralai``
# exist, the FIRST record in config order owns the canonical identity — the
# same ``setdefault`` rule the catalog builders use for
# ``canonical_to_raw_provider_key`` — and the choice does NOT depend on which
# spelling the caller used. No stage may select a different record.
_COLLISION_CFG_LEGACY_FIRST = {
    "model": {"provider": "anthropic", "default": "unrelated-model"},
    "providers": {
        "mistralai": {
            "api_key": "legacy-record-canary",
            "base_url": "https://legacy-relay.example/v1",
            "models": ["mistral-small-latest"],
        },
        "mistral": {
            "api_key": "canonical-record-canary",
            "base_url": "https://api.mistral.ai/v1",
            "models": ["mistral-large-latest"],
        },
    },
}
_COLLISION_CFG_CANONICAL_FIRST = {
    "model": {"provider": "anthropic", "default": "unrelated-model"},
    "providers": {
        "mistral": {
            "api_key": "canonical-record-canary",
            "base_url": "https://api.mistral.ai/v1",
            "models": ["mistral-large-latest"],
        },
        "mistralai": {
            "api_key": "legacy-record-canary",
            "base_url": "https://legacy-relay.example/v1",
            "models": ["mistral-small-latest"],
        },
    },
}


class TestCanonicalLegacyRecordRefusal:
    """Both records enabled — EVERY spelling is refused (#8664 review, 2026-12-03).

    One canonical identity needs one unambiguous configured destination. A
    dual-record config is therefore not resolved by config order, by the
    requested spelling, or by identical values: routing, onboarding and the
    ambiguity guard all refuse ``mistral`` / ``mistralai`` / ``mistral-ai`` with
    the same actionable conflict message.
    """

    def test_every_spelling_is_refused_in_both_orders(self):
        for label, cfg_extra in (
            ("legacy-first", _COLLISION_CFG_LEGACY_FIRST),
            ("canonical-first", _COLLISION_CFG_CANONICAL_FIRST),
        ):
            restore = _swap_in_test_config(cfg_extra)
            try:
                for spelling in ("mistral", "mistralai", "mistral-ai"):
                    with pytest.raises(config.AmbiguousCustomProviderError) as excinfo:
                        config._raw_provider_key_for_provider_id(spelling)
                    message = excinfo.value.message
                    assert "'mistral'" in message and "'mistralai'" in message, (
                        f"{label}/{spelling}: the refusal must NAME both records; "
                        f"got {message!r}"
                    )
                    assert "enabled: false" in message, (
                        f"{label}/{spelling}: the refusal must say how to repair it"
                    )
            finally:
                restore()

    def test_identical_records_are_not_exempt(self):
        identical = {
            "model": {},
            "providers": {
                "mistral": {"api_key": "same-canary", "base_url": "https://same.example/v1"},
                "mistralai": {"api_key": "same-canary", "base_url": "https://same.example/v1"},
            },
        }
        restore = _swap_in_test_config(identical)
        try:
            for spelling in ("mistral", "mistralai", "mistral-ai"):
                with pytest.raises(config.AmbiguousCustomProviderError):
                    config._raw_provider_key_for_provider_id(spelling)
                verdict = config.provider_name_ambiguity_verdict(spelling)
                assert (
                    verdict is not None
                    and verdict["reason"] == config.PROVIDER_NAME_AMBIGUOUS
                ), (
                    f"{spelling}: identical-valued records are still two enabled "
                    f"claimants; got {verdict!r}"
                )
        finally:
            restore()

    def test_endpoint_lookup_reports_no_configured_endpoint(self):
        """A read-only endpoint lookup must not pick one of the two records."""
        restore = _swap_in_test_config(_COLLISION_CFG_LEGACY_FIRST)
        try:
            for spelling in ("mistral", "mistralai", "mistral-ai"):
                assert config._get_provider_base_url(spelling) is None, (
                    f"{spelling}: a dual-record config has no unambiguous endpoint"
                )
        finally:
            restore()

    def test_single_legacy_record_is_not_a_collision(self):
        """Legacy-only config: one record, one endpoint, no ambiguity."""
        restore = _swap_in_test_config(_LEGACY_MISTRAL_CFG)
        try:
            assert config._get_provider_base_url("mistral") == (
                "https://legacy-relay.example/v1"
            )
            assert config._get_provider_base_url("mistralai") == (
                "https://legacy-relay.example/v1"
            )
        finally:
            restore()


_DISABLED_LEGACY_FIRST_CFG = {
    "model": {"provider": "anthropic", "default": "unrelated-model"},
    "providers": {
        "mistralai": {
            "enabled": False,
            "api_key": "legacy-record-canary",
            "base_url": "https://legacy-relay.example/v1",
            "models": ["mistral-small-latest"],
        },
        "mistral": {
            "api_key": "canonical-record-canary",
            "base_url": "https://api.mistral.ai/v1",
            "models": ["mistral-large-latest"],
        },
    },
}


class TestDisabledLegacyRecordFirst:
    """A ``enabled: false`` legacy record sorted FIRST must not own the route
    (#8664 review, 2026-11-23).  The disabled row is invisible to the Agent's
    resolver, so the enabled canonical record wins regardless of config order::

        providers:
          mistralai: {enabled: false, api_key: <old>, base_url: https://old/v1}
          mistral:   {api_key: <current>, base_url: https://current/v1}

    Both ``model.provider: mistral`` and an ``@mistral:mistral-small-latest``
    pick must resolve to the ENABLED record (current key + current endpoint).
    """

    def test_raw_key_resolver_skips_the_disabled_legacy_record(self):
        restore = _swap_in_test_config(_DISABLED_LEGACY_FIRST_CFG)
        try:
            for spelling in ("mistral", "mistralai"):
                raw_key = config._raw_provider_key_for_provider_id(spelling)
                assert raw_key == "mistral", (
                    f"{spelling!r} must resolve to the ENABLED 'mistral' record, "
                    f"got {raw_key!r}"
                )
                provider_cfg = config._get_provider_cfg(raw_key)
                assert provider_cfg.get("api_key") == "canonical-record-canary", (
                    f"the resolved record must carry the CURRENT key, got {provider_cfg!r}"
                )
        finally:
            restore()

    def test_endpoint_and_dispatch_use_the_enabled_record(self):
        restore = _swap_in_test_config(_DISABLED_LEGACY_FIRST_CFG)
        try:
            assert config._get_provider_base_url("mistral") == (
                "https://api.mistral.ai/v1"
            ), "the endpoint must come from the ENABLED record, not the disabled alias"
            resolved = config.resolve_model_provider("@mistral:mistral-small-latest")
            assert resolved == (
                "mistral-small-latest",
                "mistral",
                "https://api.mistral.ai/v1",
            ), f"dispatch must use the ENABLED record, got {resolved!r}"
        finally:
            restore()

    def test_static_catalog_selects_the_enabled_record(self, monkeypatch, tmp_path):
        """The catalog's ``canonical_to_raw_provider_key`` slot (setdefault,
        first record wins) must be the ENABLED record too, or the picker and
        the route disagree: the picker would open the disabled alias's group
        while the runtime routes through the enabled record."""
        catalog = _static_catalog(monkeypatch, tmp_path, _DISABLED_LEGACY_FIRST_CFG)
        groups = _mistral_groups(catalog)
        assert len(groups) == 1, (
            f"expected exactly one Mistral group, got "
            f"{[(g['provider'], g['provider_id']) for g in groups]}"
        )
        model_ids = [m["id"] for m in groups[0]["models"]]
        assert "@mistral:mistral-large-latest" in model_ids
        # The catalog's record identity (the setdefault slot) is the enabled
        # canonical record: ITS model leads the group.  When the disabled
        # legacy alias wins the slot, the legacy record's model leads instead.
        assert model_ids[0] == "@mistral:mistral-large-latest", (
            f"catalog identity must be the ENABLED record (its model leads the "
            f"group), got {model_ids}"
        )

    def test_onboarding_selector_skips_the_disabled_legacy_record(self):
        providers_cfg = _DISABLED_LEGACY_FIRST_CFG["providers"]
        for spelling in ("mistral", "mistralai"):
            raw_key = onboarding._canonical_equivalent_provider_key(
                spelling, providers_cfg
            )
            assert raw_key == "mistral", (
                f"onboarding selector must resolve {spelling!r} to the ENABLED "
                f"'mistral' record, got {raw_key!r}"
            )

    def test_bare_model_name_never_lands_on_the_disabled_record(self):
        """The bare-model scan of ``providers:`` must skip the disabled alias
        too: the disabled legacy record carries a leftover models list, and it
        must not hijack a bare model name that only it lists."""
        restore = _swap_in_test_config(_DISABLED_LEGACY_FIRST_CFG)
        try:
            resolved = config.resolve_model_provider("mistral-small-latest")
            assert resolved[0] == "mistral-small-latest"
            assert resolved[1] != "mistralai", (
                f"bare-model route must NOT land on the disabled legacy record, "
                f"got provider={resolved[1]!r}"
            )
        finally:
            restore()


# ────────────────────────────────────────────────────────────────────────
# Section 6 — onboarding keeps accepting the legacy selector (#8664 P2)
# ────────────────────────────────────────────────────────────────────────


def _run_onboarding_setup(tmp_path, monkeypatch, provider: str, model: str):
    """Drive the real ``apply_onboarding_setup`` against a real temp
    config.yaml. Returns (saved_settings_calls, written_config)."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text("model: {}\n", encoding="utf-8")

    monkeypatch.setattr("api.onboarding._get_config_path", lambda: config_path)
    monkeypatch.setattr("api.onboarding._get_active_hermes_home", lambda: tmp_path)
    monkeypatch.setattr("api.onboarding._write_env_file", lambda p, d: None)
    monkeypatch.setattr("api.onboarding._provider_api_key_present", lambda *a: True)
    monkeypatch.setattr("api.onboarding.reload_config", lambda: None)
    # Keep the test hermetic: the status tail is not what this finding is
    # about, and it would otherwise re-read the developer's real config.
    monkeypatch.setattr(
        "api.onboarding.get_onboarding_status", lambda: {"completed": True}
    )
    settings_calls: list[dict] = []
    monkeypatch.setattr(
        "api.onboarding.save_settings", lambda s: settings_calls.append(dict(s)) or s
    )

    onboarding.apply_onboarding_setup({
        "provider": provider,
        "model": model,
        "api_key": "",
        "confirm_overwrite": True,
    })
    written = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    return settings_calls, written


class TestLegacyOnboardingSelector:
    """``mistralai`` used to be a supported setup key; the request must keep
    taking the real setup path instead of the unsupported early completion."""

    def test_legacy_mistralai_request_writes_provider_and_endpoint(self, tmp_path, monkeypatch):
        settings_calls, written = _run_onboarding_setup(
            tmp_path, monkeypatch, "mistralai", "mistral-large-latest"
        )
        assert written["model"]["provider"] == "mistral", (
            f"legacy selector must persist the canonical provider, got "
            f"{written['model'].get('provider')!r}"
        )
        assert written["model"]["default"] == "mistral-large-latest"
        assert written["model"]["base_url"] == "https://api.mistral.ai/v1"
        assert settings_calls == [], (
            "a supported legacy selector must NOT take the unsupported "
            f"early-completion path, got {settings_calls!r}"
        )

    def test_legacy_alias_spellings_are_accepted_too(self, tmp_path, monkeypatch):
        for spelling in ("mistral-ai", "mistral_ai", "MistralAI"):
            settings_calls, written = _run_onboarding_setup(
                tmp_path, monkeypatch, spelling, "mistral-large-latest"
            )
            assert written["model"]["provider"] == "mistral", (
                f"{spelling!r} must fold onto the canonical setup"
            )
            assert written["model"]["base_url"] == "https://api.mistral.ai/v1"
            assert settings_calls == []

    def test_canonical_mistral_request_still_writes_endpoint(self, tmp_path, monkeypatch):
        settings_calls, written = _run_onboarding_setup(
            tmp_path, monkeypatch, "mistral", "mistral-large-latest"
        )
        assert written["model"]["provider"] == "mistral"
        assert written["model"]["base_url"] == "https://api.mistral.ai/v1"
        assert settings_calls == []

    def test_genuinely_unsupported_provider_still_early_completes(self, tmp_path, monkeypatch):
        """Over-normalisation guard: a provider with no supported setup must
        keep the mark-complete-and-pass-through behaviour."""
        for provider in ("copilot", "openai-codex"):
            settings_calls, written = _run_onboarding_setup(
                tmp_path, monkeypatch, provider, "some-model"
            )
            assert written["model"] == {}, (
                f"{provider!r} must not write a model block, got {written['model']!r}"
            )
            assert settings_calls == [{"onboarding_completed": True}], (
                f"{provider!r} must still early-complete onboarding"
            )


class _FakeHandler:
    """Minimal BaseHTTPRequestHandler stand-in for routes.handle_post."""

    def __init__(self, body_bytes: bytes = b""):
        self.status = None
        self.sent_headers = []
        self.body = bytearray()
        self.wfile = self
        self.rfile = io.BytesIO(body_bytes)
        self.headers = {"Content-Length": str(len(body_bytes))}
        self.request = None

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.sent_headers.append((name, value))

    def end_headers(self):
        pass

    def write(self, data):
        self.body.extend(data)

    def json_body(self):
        return json.loads(bytes(self.body).decode("utf-8"))


# ────────────────────────────────────────────────────────────────────────
# Section 7 — the two round-2 findings (#8664 review 2026-11-02)
# ────────────────────────────────────────────────────────────────────────
#
# P2-1: the final connection bundle must come from ONE record. With both
# ``providers.mistralai`` and ``providers.mistral`` present, the catalog emits
# a canonical ``@mistral:`` option while the native resolver picks its
# credential by EXACT spelling, so the endpoint and the key could come from
# different records. The bundle now re-attaches the credential (and the
# endpoint) to the record the endpoint resolution already chose.
#
# P2-2: onboarding must reuse an EXISTING configured key. ``_provider_api_key_present``
# did an exact ``providers.<provider>`` lookup, so a legacy ``providers.mistralai``
# record read as "no key configured" once the selector was canonicalised to
# ``mistral``. The detection now resolves the record canonically, the same way
# the catalog and the endpoint lookup do.

_COLLISION_LEGACY_FIRST_PAIR = {
    "model": {"provider": "anthropic", "default": "unrelated-model"},
    "providers": {
        "mistralai": {
            "api_key": "legacy-record-canary",
            "base_url": "https://legacy-relay.example/v1",
        },
        "mistral": {
            "api_key": "canonical-record-canary",
            "base_url": "https://canonical-relay.example/v1",
        },
    },
}
_COLLISION_CANONICAL_FIRST_PAIR = {
    "model": {"provider": "anthropic", "default": "unrelated-model"},
    "providers": {
        "mistral": {
            "api_key": "canonical-record-canary",
            "base_url": "https://canonical-relay.example/v1",
        },
        "mistralai": {
            "api_key": "legacy-record-canary",
            "base_url": "https://legacy-relay.example/v1",
        },
    },
}


def _final_bundle_inputs(option: str) -> tuple:
    """The ``(provider, api_key, base_url, runtime)`` a caller passes to
    ``merge_custom_provider_runtime_bundle`` for *option*, with the native
    resolver picking its credential by EXACT spelling.

    Call inside an active ``_swap_in_test_config`` so the resolution reads the
    same config the assertion will.
    """
    _model, provider, webui_base_url = config.resolve_model_provider(option)
    providers_cfg = config.cfg.get("providers") or {}
    entry = providers_cfg.get(provider) if isinstance(providers_cfg, dict) else None
    native_key = (
        str(entry.get("api_key") or "").strip() if isinstance(entry, dict) else ""
    ) or None
    runtime = {
        "provider": provider,
        "api_key": native_key,
        "base_url": webui_base_url,
    }
    return provider, native_key, webui_base_url, runtime


def _final_bundle_for(cfg_extra: dict, option: str):
    """Emitted option -> endpoint selection -> native credential -> bundle.

    The native resolver is asked for the same provider id the WebUI resolved
    and picks its credential by EXACT spelling, which is the split this
    finding is about.
    """
    restore = _swap_in_test_config(cfg_extra)
    try:
        _model, provider, webui_base_url = config.resolve_model_provider(option)
        providers_cfg = config.cfg.get("providers") or {}
        entry = providers_cfg.get(provider) if isinstance(providers_cfg, dict) else None
        native_key = (
            str(entry.get("api_key") or "").strip()
            if isinstance(entry, dict)
            else ""
        ) or None
        bundle = config.merge_custom_provider_runtime_bundle(
            provider,
            native_key,
            webui_base_url,
            {"provider": provider, "api_key": native_key, "base_url": webui_base_url},
        )
        return bundle
    finally:
        restore()


class TestFinalBundleRecordOwnership:
    """P2-1 is enforced by refusal (#8664 review, 2026-12-03).

    Two enabled records claiming the identity never reach a merge: the bundle
    is terminal, so endpoint and credential cannot come from different records.
    """

    def test_bundle_never_mixes_two_records(self):
        for label, cfg_extra in (
            ("legacy-first", _COLLISION_LEGACY_FIRST_PAIR),
            ("canonical-first", _COLLISION_CANONICAL_FIRST_PAIR),
        ):
            for option in (
                "@mistral:mistral-small-latest",
                "@mistralai:mistral-small-latest",
                "@mistral-ai:mistral-small-latest",
            ):
                restore = _swap_in_test_config(cfg_extra)
                try:
                    bundle = config.merge_custom_provider_runtime_bundle(
                        *_final_bundle_inputs(option)
                    )
                finally:
                    restore()
                verdict = bundle.get(config.CUSTOM_ROUTE_ERROR_FIELD)
                assert (
                    verdict is not None
                    and verdict.get("reason") == config.PROVIDER_NAME_AMBIGUOUS
                ), f"{label} {option}: a dual-record bundle must be refused"
                assert bundle["api_key"] is None, (
                    f"{label} {option}: a refused bundle must not carry a key"
                )
                assert bundle["base_url"] is None, (
                    f"{label} {option}: a refused bundle must not carry an endpoint"
                )

    def test_single_record_config_is_untouched(self):
        """A config with no collision must keep exactly what it declared."""
        cfg_extra = {
            "model": {"provider": "anthropic", "default": "unrelated-model"},
            "providers": {
                "mistralai": {
                    "api_key": "legacy-record-canary",
                    "base_url": "https://legacy-relay.example/v1",
                },
            },
        }
        bundle = _final_bundle_for(cfg_extra, "@mistral:mistral-small-latest")
        assert bundle["api_key"] == "legacy-record-canary"
        assert bundle["base_url"] == "https://legacy-relay.example/v1"

    def test_truly_keyless_owner_never_borrows_the_sibling_key(self):
        """A keyless record beside a keyed sibling is refused, not merged.

        The old repair attached the owner's keyless authority; the current rule
        refuses the dual-record config outright, so the sibling's inline key can
        never reach a bundle built for this identity.
        """
        cfg_extra = {
            "model": {"provider": "anthropic", "default": "unrelated-model"},
            "providers": {
                "mistralai": {"base_url": "https://legacy-relay.example/v1"},
                "mistral": {
                    "api_key": "sibling-record-canary",
                    "base_url": "https://canonical-relay.example/v1",
                },
            },
        }
        restore = _swap_in_test_config(cfg_extra)
        try:
            bundle = config.merge_custom_provider_runtime_bundle(
                "mistral",
                "sibling-record-canary",
                "https://canonical-relay.example/v1",
                {
                    "provider": "mistral",
                    "api_key": "sibling-record-canary",
                    "base_url": "https://canonical-relay.example/v1",
                },
            )
        finally:
            restore()
        assert bundle.get(config.CUSTOM_ROUTE_ERROR_FIELD) is not None, (
            "a dual-record config must be refused, not merged"
        )
        assert bundle["api_key"] is None, (
            "a refused route must never carry the sibling's inline key"
        )
        assert bundle["base_url"] is None, (
            "a refused route must never carry an endpoint"
        )

class TestOwnerWithoutEndpointNeverBorrowsTheSiblingURL:
    """P1 "key reaches another endpoint" is now enforced by refusal.

    The old repair could pair the first record's key with the sibling's relay
    URL. The current rule refuses the dual-record config before any record is
    chosen, so a key can never reach an endpoint its record did not name.
    """

    def test_keyed_owner_without_endpoint_keeps_one_coherent_authority(self):
        cfg_extra = {
            "model": {"provider": "anthropic", "default": "unrelated-model"},
            "providers": {
                "mistralai": {"api_key": "owner-key-canary"},
                "mistral": {
                    "api_key": "sibling-key-canary",
                    "base_url": "https://sibling-relay.example/v1",
                },
            },
        }
        restore = _swap_in_test_config(cfg_extra)
        try:
            bundle = config.merge_custom_provider_runtime_bundle(
                "mistral",
                "sibling-key-canary",
                "https://sibling-relay.example/v1",
                {
                    "provider": "mistral",
                    "api_key": "sibling-key-canary",
                    "base_url": "https://sibling-relay.example/v1",
                },
            )
        finally:
            restore()
        verdict = bundle.get(config.CUSTOM_ROUTE_ERROR_FIELD)
        assert verdict is not None, "a dual-record route must be refused"
        assert verdict.get("reason") == config.PROVIDER_NAME_AMBIGUOUS
        assert bundle["api_key"] is None, (
            "no credential may survive a refused route, let alone the owner's "
            f"key on the sibling's relay; got {bundle['api_key']!r}"
        )
        assert bundle["base_url"] is None, (
            f"a refused route must carry no endpoint; got {bundle['base_url']!r}"
        )

class TestAmbiguousNameRefusalCoexistsWithTheRepair:
    """The #8690 guard and #8664 selection now share ONE rule.

    Two enabled records claiming the Mistral identity are refused for every
    spelling, in both config orders. The bundle is terminal: it carries no
    endpoint, no credential and no side fields, so no consumer can send a mix
    of the two records — and the same rule governs routing, the picker and
    onboarding.
    """

    @pytest.mark.parametrize(
        "label,cfg_extra",
        [
            ("legacy-first", _COLLISION_LEGACY_FIRST_PAIR),
            ("canonical-first", _COLLISION_CANONICAL_FIRST_PAIR),
        ],
    )
    @pytest.mark.parametrize("spelling", ["mistral", "mistralai", "mistral-ai"])
    def test_every_spelling_is_terminal(self, label, cfg_extra, spelling):
        restore = _swap_in_test_config(cfg_extra)
        try:
            bundle = config.merge_custom_provider_runtime_bundle(
                *_final_bundle_inputs(f"@{spelling}:mistral-small-latest")
            )
        finally:
            restore()
        verdict = bundle.get(config.CUSTOM_ROUTE_ERROR_FIELD)
        assert verdict is not None, (
            f"{label}/{spelling}: a dual-record route must be refused, "
            f"got bundle {bundle!r}"
        )
        assert verdict.get("reason") == config.PROVIDER_NAME_AMBIGUOUS, (
            f"{label}/{spelling}: expected the name-ambiguity verdict; "
            f"got {verdict.get('reason')!r}"
        )
        assert bundle["base_url"] is None, (
            f"{label}/{spelling}: a refused route must not keep an endpoint; "
            f"got {bundle['base_url']!r}"
        )
        assert bundle["api_key"] is None, (
            f"{label}/{spelling}: a refused route must not keep a credential; "
            f"got {bundle['api_key']!r}"
        )
        for field in config.CUSTOM_CONNECTION_SIDE_FIELDS:
            assert bundle[field] is None, (
                f"{label}/{spelling}: a refused route must not keep {field}; "
                f"got {bundle[field]!r}"
            )


class TestLegacyOnboardingReusesStoredKey:
    """P2-2: an existing configured key must satisfy onboarding."""

    def test_existing_legacy_key_is_reused(self, tmp_path):
        """Real ``_provider_api_key_present`` — NOT the hardcoded True stub."""
        config_path = tmp_path / "config.yaml"
        config_path.write_text(
            yaml.safe_dump({
                "model": {},
                "providers": {"mistralai": {"api_key": "legacy-record-canary"}},
            }),
            encoding="utf-8",
        )
        providers_cfg = {"mistralai": {"api_key": "legacy-record-canary"}}
        assert onboarding._provider_api_key_present(
            "mistral", {"providers": providers_cfg}, {}
        ), (
            "a stored providers.mistralai key must satisfy the canonical "
            "mistral selector"
        )

    def test_genuinely_missing_key_is_still_rejected(self):
        assert not onboarding._provider_api_key_present(
            "mistral", {"providers": {}}, {}
        ), "an absent key must never be treated as present"
        assert not onboarding._provider_api_key_present(
            "mistral", {"providers": {"mistral": {"api_key": "   "}}}, {}
        ), "a blank key must never be treated as present"

    def test_unrelated_record_key_does_not_satisfy(self):
        assert not onboarding._provider_api_key_present(
            "mistral",
            {"providers": {"openrouter": {"api_key": "other-record-canary"}}},
            {},
        ), "a different provider's key must not satisfy this selector"


class TestDualRecordBundleIsRefused:
    """P2-1 is now enforced by refusal, not by repair (#8664 review, 2026-12-03).

    A dual-record config no longer has an "owning record": every spelling is
    terminal, so endpoint, key, protocol and pool can never come from two
    records because nothing is sent at all.
    """

    _LEGACY = {
        "base_url": "https://legacy-relay.example/v1",
        "api_key": "legacy-owner-canary",
        "api_mode": "anthropic_messages",
    }
    _CANONICAL = {
        "base_url": "https://canonical-relay.example/v1",
        "api_key": "canonical-sibling-canary",
        "api_mode": "chat_completions",
    }

    def _bundle(self, providers, request_spelling):
        restore = _swap_in_test_config({"model": {}, "providers": providers})
        try:
            sibling = providers["mistral"]
            bundle = config.merge_custom_provider_runtime_bundle(
                request_spelling,
                sibling["api_key"],
                sibling["base_url"],
                {
                    "provider": "mistral",
                    "api_key": sibling["api_key"],
                    "base_url": sibling["base_url"],
                    "api_mode": sibling["api_mode"],
                },
            )
            return bundle
        finally:
            restore()

    @pytest.mark.parametrize("order", ["legacy-first", "canonical-first"])
    @pytest.mark.parametrize("spelling", ["mistral", "mistralai", "mistral-ai"])
    def test_no_field_comes_from_either_record(self, order, spelling):
        providers = (
            {"mistralai": self._LEGACY, "mistral": self._CANONICAL}
            if order == "legacy-first"
            else {"mistral": self._CANONICAL, "mistralai": self._LEGACY}
        )
        bundle = self._bundle(providers, spelling)
        verdict = bundle.get(config.CUSTOM_ROUTE_ERROR_FIELD)
        assert (
            verdict is not None
            and verdict.get("reason") == config.PROVIDER_NAME_AMBIGUOUS
        ), (
            f"{order}/{spelling}: a dual-record bundle must be a terminal "
            f"refusal; got {verdict!r}"
        )
        for field in (
            "base_url",
            "api_key",
            "api_mode",
            *config.CUSTOM_CONNECTION_SIDE_FIELDS,
        ):
            assert bundle.get(field) is None, (
                f"{order}/{spelling}: a refused bundle must not carry {field}; "
                f"got {bundle.get(field)!r}"
            )


class TestNonCollidingCredentialAuthority:
    """P2-2 (review 2026-11-03): without a collision the resolver's credential
    authority must survive — an ambient or pool key is not ours to replace."""

    def test_ambient_key_is_not_replaced_by_the_inline_key(self):
        restore = _swap_in_test_config({
            "model": {},
            "providers": {
                "openrouter": {
                    "base_url": "https://openrouter.example/v1",
                    "api_key": "inline-record-canary",
                },
            },
        })
        try:
            bundle = config.merge_custom_provider_runtime_bundle(
                "openrouter",
                "ambient-resolver-canary",
                "https://openrouter.example/v1",
                {
                    "provider": "openrouter",
                    "api_key": "ambient-resolver-canary",
                    "base_url": "https://openrouter.example/v1",
                },
            )
        finally:
            restore()
        assert bundle["api_key"] == "ambient-resolver-canary", (
            "a non-colliding provider must keep the credential the resolver "
            f"selected; got {bundle['api_key']!r}"
        )

    def test_pool_key_is_not_replaced_by_the_inline_key(self):
        restore = _swap_in_test_config({
            "model": {},
            "providers": {
                "openrouter": {
                    "base_url": "https://openrouter.example/v1",
                    "api_key": "inline-record-canary",
                    "credential_pool": "openrouter-pool",
                },
            },
        })
        try:
            bundle = config.merge_custom_provider_runtime_bundle(
                "openrouter",
                "pool-resolver-canary",
                "https://openrouter.example/v1",
                {
                    "provider": "openrouter",
                    "api_key": "pool-resolver-canary",
                    "base_url": "https://openrouter.example/v1",
                    "credential_pool": "openrouter-pool",
                },
            )
        finally:
            restore()
        assert bundle["api_key"] == "pool-resolver-canary", (
            "a pool-selected credential must survive on a non-colliding record; "
            f"got {bundle['api_key']!r}"
        )

    def test_single_record_addressed_by_the_other_spelling_still_resolves(self):
        """No sibling exists, yet the canonical spelling resolves nothing —
        the record's own key must still be attached."""
        restore = _swap_in_test_config({
            "model": {},
            "providers": {
                "mistralai": {
                    "base_url": "https://legacy-relay.example/v1",
                    "api_key": "legacy-record-canary",
                },
            },
        })
        try:
            bundle = config.merge_custom_provider_runtime_bundle(
                "mistral",
                None,
                "https://legacy-relay.example/v1",
                {"provider": "mistral", "base_url": "https://legacy-relay.example/v1"},
            )
        finally:
            restore()
        assert bundle["api_key"] == "legacy-record-canary", (
            "the single record that owns this canonical slug declares a key, so "
            f"the bundle must carry it; got {bundle['api_key']!r}"
        )


class TestMistralIdentityRefusalAcrossSurfaces:
    """The one-destination rule holds on every surface (#8664, 2026-12-03).

    Routing, onboarding and the picker must agree: two enabled records claiming
    the Mistral identity are refused, while single-record, disabled-duplicate
    and environment-key-only configurations keep working.
    """

    _URL_A = "https://legacy-relay.example/v1"
    _URL_B = "https://canonical-relay.example/v1"

    def _pair(self, order):
        legacy = {
            "api_key": "legacy-record-canary",
            "base_url": self._URL_A,
            "models": ["relay-only-model-a"],
        }
        canonical = {
            "api_key": "canonical-record-canary",
            "base_url": self._URL_B,
            "models": ["relay-only-model-b"],
        }
        return (
            {"mistralai": legacy, "mistral": canonical}
            if order == "legacy-first"
            else {"mistral": canonical, "mistralai": legacy}
        )

    @pytest.mark.parametrize("order", ["legacy-first", "canonical-first"])
    @pytest.mark.parametrize("spelling", ["mistral", "mistralai", "mistral-ai"])
    def test_onboarding_refuses_every_spelling(self, order, spelling):
        cfg = {"model": {}, "providers": self._pair(order)}
        with pytest.raises(onboarding.AmbiguousCustomProviderError) as excinfo:
            onboarding._provider_api_key_present(spelling, cfg, {})
        assert "'mistral'" in excinfo.value.message

    def test_picker_does_not_bind_either_record(self, monkeypatch, tmp_path):
        cfg_extra = {"model": {}, "providers": self._pair("legacy-first")}
        catalog = _static_catalog(monkeypatch, tmp_path, cfg_extra)
        groups = _mistral_groups(catalog)
        model_ids = [
            m.get("id", "")
            for group in groups
            for m in group.get("models", [])
        ]
        assert not any("relay-only-model" in model_id for model_id in model_ids), (
            "a dual-record identity must not bind the picker to either record; "
            f"got {model_ids}"
        )

    def test_keyless_relay_stays_keyless_with_ambient_vendor_key(self, monkeypatch):
        """The vendor MISTRAL_API_KEY belongs to api.mistral.ai, not a relay."""
        monkeypatch.setenv("MISTRAL_API_KEY", "ambient-vendor-canary")
        restore = _swap_in_test_config({
            "model": {},
            "providers": {
                "mistral": {"base_url": "https://keyless-relay.example/v1"},
            },
        })
        try:
            bundle = config.merge_custom_provider_runtime_bundle(
                "mistral",
                "ambient-vendor-canary",
                "https://keyless-relay.example/v1",
                {
                    "provider": "mistral",
                    "api_key": "ambient-vendor-canary",
                    "base_url": "https://keyless-relay.example/v1",
                },
            )
        finally:
            restore()
        assert bundle["api_key"] == config._CUSTOM_NO_AUTH_PLACEHOLDER, (
            "a keyless Mistral relay must keep its own keyless signal even when "
            f"an ambient MISTRAL_API_KEY is present; got {bundle['api_key']!r}"
        )
        assert bundle["base_url"] == "https://keyless-relay.example/v1"

    def test_environment_key_only_provider_still_works(self):
        """No providers record at all: the ambient key alone is still valid."""
        assert onboarding._provider_api_key_present(
            "mistral", {"providers": {}}, {"MISTRAL_API_KEY": "ambient-canary"}
        )

    def test_disabled_duplicate_keeps_the_live_record(self):
        providers_cfg = {
            "mistralai": {"enabled": False, "api_key": "old-canary"},
            "mistral": {"api_key": "live-canary", "base_url": self._URL_B},
        }
        restore = _swap_in_test_config({"model": {}, "providers": providers_cfg})
        try:
            for spelling in ("mistral", "mistralai", "mistral-ai"):
                assert (
                    config._raw_provider_key_for_provider_id(spelling) == "mistral"
                ), f"{spelling}: the enabled record must own the identity"
            assert onboarding._provider_api_key_present(
                "mistral", {"providers": providers_cfg}, {}
            )
        finally:
            restore()


# ────────────────────────────────────────────────────────────────────────
# Section 12 — credential shortcuts and live discovery must refuse too
# (#8664 review 2026-12-07, head 0db51fb)
# ────────────────────────────────────────────────────────────────────────
#
# The refusal rule reached routing, the stored-key path and the picker, but two
# consumers still accepted a dual-record config:
#
#   * onboarding's credential shortcuts. ``_provider_api_key_present`` returned
#     True on an environment key or a ``model.api_key`` BEFORE the conflict
#     check, and ``apply_onboarding_setup`` skipped the helper entirely when the
#     request supplied a key — so real setup wrote config.yaml.
#   * live discovery. The broad ``except Exception`` around the raw-key lookup
#     swallowed ``AmbiguousCustomProviderError`` and continued with the
#     canonical spelling, returning a live-only catalog for an identity that
#     routing refuses.
#
# Both now refuse before the shortcut / before cache reuse and discovery, with
# routing's actionable message. Single-record, disabled-duplicate and
# environment-only configurations keep working.

_DUAL_PROVIDERS = {
    "mistralai": {
        "api_key": "legacy-record-canary",
        "base_url": "https://legacy-relay.example/v1",
    },
    "mistral": {
        "api_key": "canonical-record-canary",
        "base_url": "https://canonical-relay.example/v1",
    },
}


def _run_real_onboarding_setup(tmp_path, monkeypatch, body, cfg_doc=None, dotenv=None):
    """Drive the REAL ``apply_onboarding_setup`` against a real temp config.yaml.

    Unlike ``_run_onboarding_setup`` this does NOT stub
    ``_provider_api_key_present``: the credential shortcuts are exactly what the
    refusal has to outrank. Returns ``(result_or_exc, before, after)`` where the
    two strings are the config.yaml document before and after the call.
    """
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(cfg_doc if cfg_doc is not None else {"model": {}}),
        encoding="utf-8",
    )
    if dotenv:
        (tmp_path / ".env").write_text(dotenv, encoding="utf-8")
    monkeypatch.setattr("api.onboarding._get_config_path", lambda: config_path)
    monkeypatch.setattr("api.onboarding._get_active_hermes_home", lambda: tmp_path)
    monkeypatch.setattr("api.onboarding._write_env_file", lambda p, d: None)
    monkeypatch.setattr("api.onboarding.reload_config", lambda: None)
    monkeypatch.setattr(
        "api.onboarding.get_onboarding_status", lambda: {"completed": True}
    )
    monkeypatch.setattr("api.onboarding.save_settings", lambda s: s)
    before = config_path.read_text(encoding="utf-8")
    try:
        result = onboarding.apply_onboarding_setup(body)
    except onboarding.AmbiguousCustomProviderError as exc:
        return exc, before, config_path.read_text(encoding="utf-8")
    return result, before, config_path.read_text(encoding="utf-8")


class TestCredentialShortcutsCannotBypassTheRefusal:
    """An ambient / model-block key says nothing about WHICH record owns setup."""

    @pytest.mark.parametrize("spelling", ["mistral", "mistralai", "mistral-ai"])
    def test_environment_key_does_not_hide_the_conflict(self, monkeypatch, spelling):
        _scrub_provider_env(monkeypatch)
        with pytest.raises(onboarding.AmbiguousCustomProviderError) as excinfo:
            onboarding._provider_api_key_present(
                spelling,
                {"model": {}, "providers": _DUAL_PROVIDERS},
                {"MISTRAL_API_KEY": "ambient-vendor-canary"},
            )
        assert "'mistral'" in excinfo.value.message

    @pytest.mark.parametrize("spelling", ["mistral", "mistralai", "mistral-ai"])
    def test_model_block_key_does_not_hide_the_conflict(self, monkeypatch, spelling):
        _scrub_provider_env(monkeypatch)
        with pytest.raises(onboarding.AmbiguousCustomProviderError):
            onboarding._provider_api_key_present(
                spelling,
                {
                    "model": {"api_key": "model-block-canary"},
                    "providers": _DUAL_PROVIDERS,
                },
                {},
            )

    def test_stored_record_key_still_refuses(self):
        """Control: this path already refused before this round."""
        with pytest.raises(onboarding.AmbiguousCustomProviderError):
            onboarding._provider_api_key_present(
                "mistral", {"model": {}, "providers": _DUAL_PROVIDERS}, {}
            )


class TestSetupWritesRefuseBeforeTouchingConfig:
    """``apply_onboarding_setup`` must not write for any credential shortcut."""

    _BODY = {
        "provider": "mistral",
        "model": "mistral-large-latest",
        "confirm_overwrite": True,
    }

    def _assert_refused_without_write(self, exc, before, after):
        assert isinstance(exc, onboarding.AmbiguousCustomProviderError), (
            f"expected the routing conflict, got {exc!r}"
        )
        assert "'mistral'" in exc.message
        assert after == before, "a refused setup must not rewrite config.yaml"

    def test_submitted_key_does_not_write(self, tmp_path, monkeypatch):
        _scrub_provider_env(monkeypatch)
        exc, before, after = _run_real_onboarding_setup(
            tmp_path,
            monkeypatch,
            {**self._BODY, "api_key": "submitted-key-canary"},
            cfg_doc={"model": {}, "providers": _DUAL_PROVIDERS},
        )
        self._assert_refused_without_write(exc, before, after)

    def test_environment_key_does_not_write(self, tmp_path, monkeypatch):
        _scrub_provider_env(monkeypatch)
        exc, before, after = _run_real_onboarding_setup(
            tmp_path,
            monkeypatch,
            {**self._BODY, "api_key": ""},
            cfg_doc={"model": {}, "providers": _DUAL_PROVIDERS},
            dotenv="MISTRAL_API_KEY=" + "ambient-vendor-canary" + "\n",
        )
        self._assert_refused_without_write(exc, before, after)

    def test_model_block_key_does_not_write(self, tmp_path, monkeypatch):
        _scrub_provider_env(monkeypatch)
        exc, before, after = _run_real_onboarding_setup(
            tmp_path,
            monkeypatch,
            {**self._BODY, "api_key": ""},
            cfg_doc={
                "model": {"api_key": "model-block-canary"},
                "providers": _DUAL_PROVIDERS,
            },
        )
        self._assert_refused_without_write(exc, before, after)

    def test_single_record_setup_still_writes(self, tmp_path, monkeypatch):
        """Control: a lone legacy record must keep the successful setup path."""
        _scrub_provider_env(monkeypatch)
        result, before, after = _run_real_onboarding_setup(
            tmp_path,
            monkeypatch,
            {**self._BODY, "api_key": "fresh-key-canary"},
            cfg_doc={
                "model": {},
                "providers": {"mistralai": {"api_key": "legacy-record-canary"}},
            },
        )
        assert not isinstance(result, Exception), f"setup failed: {result!r}"
        written = yaml.safe_load(after)
        assert written["model"]["provider"] == "mistral"
        assert written["model"]["default"] == "mistral-large-latest"

    def test_disabled_duplicate_setup_still_writes(self, tmp_path, monkeypatch):
        """Control: ``enabled: false`` records claim nothing, so setup proceeds."""
        _scrub_provider_env(monkeypatch)
        result, before, after = _run_real_onboarding_setup(
            tmp_path,
            monkeypatch,
            {**self._BODY, "api_key": "fresh-key-canary"},
            cfg_doc={
                "model": {},
                "providers": {
                    "mistralai": {
                        "enabled": False,
                        "api_key": "retired-record-canary",
                    },
                    "mistral": {"api_key": "live-record-canary"},
                },
            },
        )
        assert not isinstance(result, Exception), f"setup failed: {result!r}"
        written = yaml.safe_load(after)
        assert written["model"]["provider"] == "mistral"

    def test_environment_only_setup_still_writes(self, tmp_path, monkeypatch):
        """Control: no providers record at all — the ambient key is enough."""
        _scrub_provider_env(monkeypatch)
        result, before, after = _run_real_onboarding_setup(
            tmp_path,
            monkeypatch,
            {**self._BODY, "api_key": ""},
            cfg_doc={"model": {}, "providers": {}},
            dotenv="MISTRAL_API_KEY=" + "ambient-only-canary" + "\n",
        )
        assert not isinstance(result, Exception), f"setup failed: {result!r}"
        written = yaml.safe_load(after)
        assert written["model"]["provider"] == "mistral"


class TestStatusCannotReportReadyOnAnAmbiguousIdentity:
    """The status surface must surface the conflict, not ``ready``."""

    def test_environment_key_status_is_incomplete_not_ready(self, monkeypatch, tmp_path):
        _scrub_provider_env(monkeypatch)
        # Pin the agent-availability probe: on a runner without the Agent
        # checkout ``_HERMES_FOUND`` is False and ``agent_unavailable``
        # outranks the provider state. This test is about the provider state.
        monkeypatch.setattr(onboarding, "_HERMES_FOUND", True)
        monkeypatch.setattr(
            "api.onboarding._get_active_hermes_home", lambda: tmp_path
        )
        monkeypatch.setattr(
            "api.onboarding._load_env_file",
            lambda _path: {"MISTRAL_API_KEY": "ambient-vendor-canary"},
        )
        status = onboarding._status_from_runtime(
            {
                "model": {
                    "provider": "mistral",
                    "default": "mistral-large-latest",
                },
                "providers": _DUAL_PROVIDERS,
            },
            imports_ok=True,
        )
        assert status["provider_ready"] is False, (
            "an ambient key must not make a dual-record identity look ready"
        )
        assert status["chat_ready"] is False
        assert status["setup_state"] == "provider_incomplete"
        assert (
            status["provider_note_key"]
            == "onboarding_notice_provider_identity_ambiguous"
        )
        assert "'mistral'" in status["provider_note"]


class TestLiveRebuildDoesNotReadEitherRecord:
    """Refresh must not restore models from a dual-record identity.

    Greptile review 2026-12-08: ``mistral`` stays in ``detected_providers`` via
    the active provider / ambient key, so the live rebuild could still fall
    back to ``_get_provider_cfg("mistral")`` and surface one record's
    configured models for an identity routing refuses.
    """

    def test_live_rebuild_ignores_either_records_models(self, monkeypatch, tmp_path):
        _scrub_provider_env(monkeypatch)
        monkeypatch.setenv("MISTRAL_API_KEY", "fake-mistral-key")
        monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path)
        _install_fake_hermes_cli(monkeypatch)
        restore = _swap_in_test_config({
            "model": {
                "provider": "mistral",
                "default": "mistral-large-latest",
            },
            "providers": {
                "mistralai": {
                    "api_key": "legacy-record-canary",
                    "base_url": "https://legacy-relay.example/v1",
                    "models": ["relay-only-model-a"],
                },
                "mistral": {
                    "api_key": "canonical-record-canary",
                    "base_url": "https://canonical-relay.example/v1",
                    "models": ["relay-only-model-b"],
                },
            },
        })
        try:
            catalog = config.get_available_models(force_refresh=True)
        finally:
            restore()
        groups = _mistral_groups(catalog)
        model_ids = [
            m.get("id", "")
            for group in groups
            for m in group.get("models", [])
        ]
        assert not any("relay-only-model" in model_id for model_id in model_ids), (
            "the live rebuild must not read either record's configured models; "
            f"got {model_ids}"
        )


class TestLiveDiscoveryRefusesTheConflict:
    """``/api/models/live`` must report the conflict, never a catalog."""

    def _call(self, monkeypatch, cfg, provider="mistral"):
        import types as _types

        import api.config as c
        import api.routes as r

        r._clear_live_models_cache()
        monkeypatch.setattr(c, "get_config", lambda: cfg)
        monkeypatch.setattr(
            c, "_get_providers_cfg", lambda: cfg.get("providers") or {}
        )
        # Do NOT stub ``_resolve_provider_alias``: ``_canonicalise_provider_id``
        # calls it to fold ``mistralai`` onto ``mistral``, and stubbing it to
        # identity would make the dual records look like two unrelated
        # providers instead of one claimed identity.

        responses: list[tuple[dict, int]] = []

        def _fake_j(_handler, payload, **kw):
            responses.append((payload, kw.get("status", 200)))
            return payload

        monkeypatch.setattr(r, "j", _fake_j)

        calls: list[str] = []
        fake_pkg = _types.ModuleType("hermes_cli")
        fake_pkg.__path__ = []
        fake_models = _types.ModuleType("hermes_cli.models")

        def _pmi(pid):
            calls.append(str(pid))
            return (
                list(_MISTRAL_LIVE_IDS)
                if str(pid or "").strip().lower() == "mistral"
                else []
            )

        fake_models.provider_model_ids = _pmi
        fake_models.list_available_providers = lambda: []
        monkeypatch.setitem(sys.modules, "hermes_cli", fake_pkg)
        monkeypatch.setitem(sys.modules, "hermes_cli.models", fake_models)

        parsed = _types.SimpleNamespace(query=f"provider={provider}")
        r._handle_live_models(object(), parsed)
        return responses, calls

    @pytest.mark.parametrize("spelling", ["mistral", "mistralai", "mistral-ai"])
    def test_dual_record_discovery_reports_the_conflict(self, monkeypatch, spelling):
        cfg = {"model": {}, "providers": _DUAL_PROVIDERS}
        responses, calls = self._call(monkeypatch, cfg, provider=spelling)
        assert responses, "handler must produce a response"
        payload, status = responses[-1]
        assert status == 400, f"the conflict must be a terminal 4xx, got {status}"
        assert payload.get("type") == "custom_provider_ambiguous"
        assert "'mistral'" in (payload.get("error") or "")
        assert "enabled: false" in (payload.get("error") or ""), (
            "the message must keep routing's actionable repair text"
        )
        assert payload.get("models") == [], (
            f"a refused identity must not return a catalog; got {payload!r}"
        )
        assert calls == [], (
            "live discovery must not run for an ambiguous identity; "
            f"provider_model_ids was called with {calls!r}"
        )

    def test_dual_record_discovery_does_not_serve_the_cache(self, monkeypatch):
        """The refusal runs BEFORE cache reuse, not after it."""
        import api.routes as r

        r._set_cached_live_models(
            r._live_models_cache_key("mistral"),
            {
                "provider": "mistral",
                "models": [{"id": "stale-cache-model", "label": "Stale"}],
                "count": 1,
            },
        )
        try:
            responses, calls = self._call(
                monkeypatch, {"model": {}, "providers": _DUAL_PROVIDERS}
            )
        finally:
            r._clear_live_models_cache()
        payload, status = responses[-1]
        assert status == 400
        assert payload.get("models") == [], (
            f"a cached catalog must not mask the conflict; got {payload!r}"
        )
        assert calls == []

    def test_single_record_discovery_still_works(self, monkeypatch):
        """Control: one enabled record keeps ordinary live discovery."""
        cfg = {
            "model": {},
            "providers": {"mistralai": {"api_key": "legacy-record-canary"}},
        }
        responses, calls = self._call(monkeypatch, cfg)
        payload, status = responses[-1]
        assert status == 200
        model_ids = [m["id"] for m in payload.get("models", [])]
        assert "mistral-large-latest" in model_ids, (
            f"single-record discovery must still return the live catalog; got {model_ids}"
        )
        assert calls == ["mistral"]
