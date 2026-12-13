"""Real installed-resolver regression for #8664 review P2-1 (2026-11-03).

Round 3 of the whole-record ownership finding: when a canonical+legacy
"providers:" collision is split, the FINAL connection bundle a caller hands
the client must be ONE record's COMPLETE runtime authority — endpoint,
credential, wire protocol, credential pool and ACP transport — and a field
the owning record does not declare must take the OWNING record's default,
never the sibling's value.

These tests drive the merge through the REAL installed resolver
(hermes_cli.runtime_provider from the installed Hermes agent), exactly as
the maintainer's replay harness did: the native resolver computes the input
_rt a handoff sees (it picks its credential/protocol/pool by EXACT
spelling — the SIBLING when the requested spelling is not the owner), the
WebUI merge is fed that input, and the resulting bundle is asserted against
the REAL resolver's authority for the OWNING record (resolve_runtime_provider
(requested=<owner>)). No hand-written approximation of the resolver is
involved anywhere.

The suite SKIPS when the installed Hermes agent is not importable: a
hand-rolled stand-in would be exactly the approximation this finding
rejects, so there is no fake fallback.

Matrix: four split shapes x both config orders x both requested spellings.
  (a) key/URL identical, declared wire protocols differ (protocol-only split)
  (b) owner declares no api_mode (must get its OWN default, not the sibling's)
  (c) owner is truly keyless (must not inherit the sibling's inline key)
  (d) owner declares no credential pool while the sibling's pool resolves
Plus the non-colliding precedence controls (ambient key and pool key survive)
and the different-spelling single-record repair, all through the real resolver.

Round 5 (review 2026-11-06, "Same endpoint/mode does not establish
credential ownership") adds the shapes where the two records share endpoint
AND protocol AND differ only in HOW the owning record declares its
credential — ``key_env`` / ``key_cmd`` / ``credential_pool`` / no credential
at all — which the inline-only ``key_split`` check could not see.
"""

from __future__ import annotations

import pathlib
import sys

import pytest

import api.config as config


# The installed Hermes agent that ships the real native resolver. The webui
# normally runs inside this venv, so this is also what production sees.
# Resolved portably (env var -> HERMES_HOME -> repo sibling -> ~/.hermes) so
# this guard does not pin a contributor's personal path and still runs on CI.
sys.path.insert(0, str(pathlib.Path(__file__).parent))
from conftest import HERMES_AGENT as _REAL_AGENT_ROOT  # noqa: E402

if _REAL_AGENT_ROOT is not None and str(_REAL_AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(_REAL_AGENT_ROOT))


def _real_hermes_available() -> bool:
    try:
        import hermes_cli.runtime_provider  # noqa: F401
        import agent.credential_pool  # noqa: F401
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _real_hermes_available(),
    reason="installed Hermes agent (real native resolver) not importable",
)


# ---------------------------------------------------------------------
# hermetic agent-side state
# ---------------------------------------------------------------------


def _scrub_provider_env(monkeypatch) -> None:
    for var in (
        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY",
        "GEMINI_API_KEY", "DEEPSEEK_API_KEY", "XAI_API_KEY",
        "GROQ_API_KEY", "MISTRAL_API_KEY", "OPENROUTER_API_KEY",
        "OLLAMA_CLOUD_API_KEY", "OLLAMA_API_KEY", "GLM_API_KEY",
        "KIMI_API_KEY", "MOONSHOT_API_KEY", "MINIMAX_API_KEY",
        "MINIMAX_CN_API_KEY", "NOUS_API_KEY", "NVIDIA_API_KEY",
        "LM_API_KEY", "LMSTUDIO_API_KEY", "XIAOMI_API_KEY",
        "OPENCODE_ZEN_API_KEY", "OPENCODE_GO_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)


def _swap_in_test_config(extra_cfg: dict):
    """Swap api.config.cfg for the test, returning a restore callback."""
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


def _stub_provider_name_ambiguity_guard(monkeypatch) -> None:
    """Neutralise #8690's provider-name ambiguity guard for a repair test.

    #8690 landed on master after this branch forked: when two ``providers:``
    records claim one built-in name it refuses the route fail-closed BEFORE
    any record is chosen, which pre-empts the whole-record repair for the
    legacy spelling (the merge commit runs master's guard, the branch alone
    does not carry it). The repair stays live for the canonical spelling, for
    non-built-in slugs and for single-record shapes; the guard's own verdict
    is pinned unstubbed in
    ``test_issue6894_mistral_provider_identity.TestAmbiguousNameRefusalCoexistsWithTheRepair``.
    On a tree without the guard this patch is a no-op (``raising=False``).
    """
    monkeypatch.setattr(
        config,
        "provider_name_ambiguity_verdict",
        lambda provider, _cfg=None: None,
        raising=False,
    )


def _synthetic_pool(provider: str, key: str):
    """Real CredentialPool with one synthetic api_key entry."""
    from agent.credential_pool import CredentialPool, PooledCredential

    return CredentialPool(provider, [
        PooledCredential(
            provider=provider,
            id="synthetic-1",
            label="synthetic",
            auth_type="api_key",
            priority=1,
            source="manual",
            access_token=key,
        ),
    ])


@pytest.fixture
def native(monkeypatch):
    """Point the REAL installed resolver at the swapped WebUI config and a
    hermetic (synthetic-pool-only) credential state. Returns a callable that
    resolves a provider id through the REAL resolver with that state."""
    import hermes_cli.runtime_provider as rp
    import hermes_cli.config as cfg_mod
    import agent.credential_pool as acp

    _scrub_provider_env(monkeypatch)
    state = {"pools": {}}

    def current_cfg() -> dict:
        providers = config.cfg.get("providers") or {}
        return {
            "model": dict(config.cfg.get("model") or {}),
            "providers": dict(providers),
        }

    monkeypatch.setattr(cfg_mod, "load_config", current_cfg)
    monkeypatch.setattr(cfg_mod, "load_config_readonly", current_cfg)
    monkeypatch.setattr(rp, "load_config", current_cfg)
    monkeypatch.setattr(acp, "_load_config_safe", current_cfg)

    def fake_load_pool(pool_key):
        return state["pools"].get(str(pool_key or "").strip().lower())

    monkeypatch.setattr(rp, "load_pool", fake_load_pool)

    def set_pool(pool_key: str, pool):
        state["pools"][str(pool_key or "").strip().lower()] = pool

    def resolve(provider_id: str) -> dict:
        return rp.resolve_runtime_provider(requested=provider_id)

    resolve.set_pool = set_pool
    return resolve


_OWNER_SIDE_FIELDS = ("base_url", "api_key", "api_mode", "credential_pool")


# ---------------------------------------------------------------------
# the four split shapes x two config orders x two spellings
# ---------------------------------------------------------------------


class TestCompleteAuthorityMatrix:
    """Every split shape, order and spelling produces a terminal bundle.

    The old matrix asserted the merge handed the client ONE record's complete
    authority. A dual-record config is now refused before any record is chosen,
    so the only correct bundle carries nothing at all.
    """

    _SIBLING = {
        "protocol-only": {
            "api_key": "shared-key-canary",
            "base_url": "https://relay.example/v1",
            "api_mode": "anthropic_messages",
        },
        "owner-no-mode": {
            "api_key": "sibling-key-canary",
            "base_url": "https://sibling-relay.example/v1",
            "api_mode": "anthropic_messages",
        },
        "keyless-owner": {
            "api_key": "sibling-inline-canary",
            "base_url": "https://sibling-relay.example/v1",
            "api_mode": "anthropic_messages",
        },
        "sibling-only-pool": {
            "api_key": "sibling-inline-canary",
            "base_url": "https://sibling-relay.example/v1",
            "credential_pool": "mistral",
        },
    }

    @pytest.mark.parametrize("shape", sorted(_SIBLING))
    @pytest.mark.parametrize("order", ["legacy-first", "canonical-first"])
    @pytest.mark.parametrize("spelling", ["mistral", "mistralai", "mistral-ai"])
    def test_final_bundle_is_terminal(self, native, shape, order, spelling):
        sibling = self._SIBLING[shape]
        legacy = {"base_url": "https://owner-relay.example/v1"}
        providers_cfg = (
            {"mistralai": legacy, "mistral": dict(sibling)}
            if order == "legacy-first"
            else {"mistral": dict(sibling), "mistralai": legacy}
        )
        restore = _swap_in_test_config({
            "model": {"provider": "anthropic", "default": "unrelated-model"},
            "providers": providers_cfg,
        })
        try:
            # The installed resolver does not answer the hyphen spelling; the
            # runtime input is irrelevant because the merge must refuse
            # before it reads any field.
            native_rt = native("mistral")
            bundle = config.merge_custom_provider_runtime_bundle(
                spelling,
                native_rt.get("api_key"),
                native_rt.get("base_url"),
                native_rt,
            )
        finally:
            restore()
        verdict = bundle.get(config.CUSTOM_ROUTE_ERROR_FIELD)
        assert verdict is not None, (
            f"{shape}/{order}/{spelling}: a dual-record bundle must be refused"
        )
        assert verdict.get("reason") == config.PROVIDER_NAME_AMBIGUOUS
        for field in _OWNER_SIDE_FIELDS:
            assert bundle.get(field) is None, (
                f"{shape}/{order}/{spelling}: a refused bundle must not carry "
                f"{field}; got {bundle.get(field)!r}"
            )

    def test_protocol_only_split_is_refused_too(self, native):
        """Key and URL identical, protocols differ — still two claimants."""
        providers_cfg = {
            "mistralai": {
                "api_key": "shared-key-canary",
                "base_url": "https://relay.example/v1",
                "api_mode": "chat_completions",
            },
            "mistral": {
                "api_key": "shared-key-canary",
                "base_url": "https://relay.example/v1",
                "api_mode": "anthropic_messages",
            },
        }
        restore = _swap_in_test_config({
            "model": {"provider": "anthropic", "default": "unrelated-model"},
            "providers": providers_cfg,
        })
        try:
            native_rt = native("mistral")
            bundle = config.merge_custom_provider_runtime_bundle(
                "mistral",
                native_rt.get("api_key"),
                native_rt.get("base_url"),
                native_rt,
            )
        finally:
            restore()
        assert bundle.get(config.CUSTOM_ROUTE_ERROR_FIELD) is not None
        assert bundle["api_mode"] is None

# ---------------------------------------------------------------------
# non-colliding precedence, through the real resolver (P2-2 preservation)
# ---------------------------------------------------------------------


class TestNonCollidingPrecedenceRealResolver:
    """P2-2 preservation through the real resolver: a single record, resolved
    by the exact spelling that names it, must keep the credential the caller's
    resolution carried (an ambient or pool key) — the repair must not fire and
    replace it with the record's inline key. And the different-spelling single
    record must still be repairable: no sibling exists, yet the canonical
    spelling resolves nothing, and the OWNING record's own authority (verified
    by the real resolver) is what the bundle carries."""

    def test_ambient_key_survives_on_single_record(self, native):
        """Single providers.mistralai record with an inline key; the caller
        already resolved an AMBIENT key for the exact spelling. No sibling,
        no disagreement, no repair — the ambient key is the resolver's
        authority and must survive."""
        restore = _swap_in_test_config({
            "model": {},
            "providers": {
                "mistralai": {
                    "base_url": "https://legacy-relay.example/v1",
                    "api_key": "inline-record-canary",
                },
            },
        })
        try:
            # The exact spelling resolves the record through the real resolver.
            record_rt = native("mistralai")
            assert record_rt.get("api_key") == "inline-record-canary"
            bundle = config.merge_custom_provider_runtime_bundle(
                "mistralai",
                "ambient-resolver-canary",
                "https://legacy-relay.example/v1",
                {
                    "provider": "mistralai",
                    "api_key": "ambient-resolver-canary",
                    "base_url": "https://legacy-relay.example/v1",
                },
            )
        finally:
            restore()
        assert bundle["api_key"] == "ambient-resolver-canary", (
            "a non-colliding provider must keep the credential the caller's ",
            "resolution selected, not the record's inline key; got "
            f"{bundle['api_key']!r}"
        )

    def test_pool_key_survives_on_single_record(self):
        """Single record with a pool; the caller resolved a POOL-selected key.
        No sibling, so the pool key must survive the inline declaration.
        (Same guard, pool variant.)"""
        restore = _swap_in_test_config({
            "model": {},
            "providers": {
                "mistralai": {
                    "base_url": "https://legacy-relay.example/v1",
                    "api_key": "inline-record-canary",
                    "credential_pool": "some-pool",
                },
            },
        })
        try:
            bundle = config.merge_custom_provider_runtime_bundle(
                "mistralai",
                "pool-resolver-canary",
                "https://legacy-relay.example/v1",
                {
                    "provider": "mistralai",
                    "api_key": "pool-resolver-canary",
                    "base_url": "https://legacy-relay.example/v1",
                    "credential_pool": "some-pool",
                },
            )
        finally:
            restore()
        assert bundle["api_key"] == "pool-resolver-canary", (
            "a pool-selected credential must survive on a non-colliding record; ",
            f"got {bundle['api_key']!r}"
        )

    def test_single_record_other_spelling_equals_owner_native_authority(self, native):
        """Different-spelling single record: no sibling exists, yet the real
        resolver cannot answer the canonical spelling; the bundle the merge
        builds must equal the OWNING record's complete native authority
        (resolve_runtime_provider on the owner itself)."""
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
            # What the owner is: the real resolver's authority for the owning
            # record (the oracle the maintainer used for this exact finding).
            owner_rt = native("mistralai")
            # The WebUI-side runtime for the different spelling: it sees no
            # exact record, so the credential the resolver produced is empty.
            webui_rt = {"provider": "mistral", "base_url": "https://legacy-relay.example/v1"}
            bundle = config.merge_custom_provider_runtime_bundle(
                "mistral", None, "https://legacy-relay.example/v1", webui_rt,
            )
        finally:
            restore()
        for field in _OWNER_SIDE_FIELDS:
            assert bundle[field] == owner_rt.get(field), (
                f"single-record different-spelling: bundle['{field}'] = "
                f"{bundle[field]!r} but the owning record's native authority is "
                f"{owner_rt.get(field)!r}"
            )
        assert owner_rt.get("api_mode") == "chat_completions"

    def test_non_colliding_owner_spelling_is_untouched(self, native):
        """The owning spelling on a single record must leave the resolver's
        input alone entirely — no split, no repair, byte-for-byte the values
        the caller resolved."""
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
            rt = native("mistralai")
            bundle = config.merge_custom_provider_runtime_bundle(
                "mistralai", rt.get("api_key"), rt.get("base_url"), rt,
            )
        finally:
            restore()
        assert bundle["base_url"] == rt.get("base_url")
        assert bundle["api_key"] == rt.get("api_key")
        assert bundle["api_mode"] == rt.get("api_mode")



# ---------------------------------------------------------------------
# round 5 (2026-11-06): same endpoint/mode is NOT credential ownership
# ---------------------------------------------------------------------


class TestCredentialOwnershipIsProvenanceNotEndpoint:
    """Credential provenance cannot split across a refused dual-record route.

    Each shape below used to hand the caller the SIBLING's credential because
    the owner declared its credential through key_env / key_cmd / a pool / not
    at all. The dual-record config is now refused, so no credential travels.
    """

    _URL = "https://relay.example/v1"

    def _owner_variants(self, tmp_path):
        token = tmp_path / "owner-token.txt"
        token.write_text("owner-cmd-canary", encoding="utf-8")
        return {
            "key_env": {"key_env": "PR8664_OWNER_KEY_ENV", "base_url": self._URL},
            "keyless": {"base_url": self._URL},
            "key_cmd": {"key_cmd": f"cat {token}", "base_url": self._URL},
            "pool": {"credential_pool": "mistralai", "base_url": self._URL},
        }

    @pytest.mark.parametrize("variant", ["key_env", "keyless", "key_cmd", "pool"])
    @pytest.mark.parametrize("order", ["legacy-first", "canonical-first"])
    @pytest.mark.parametrize("spelling", ["mistral", "mistralai", "mistral-ai"])
    def test_no_credential_crosses_a_dual_record_route(
        self, native, monkeypatch, tmp_path, variant, order, spelling
    ):
        monkeypatch.setenv("PR8664_OWNER_KEY_ENV", "owner-env-canary")
        owner = self._owner_variants(tmp_path)[variant]
        sibling = {"api_key": "sibling-inline-canary", "base_url": self._URL}
        providers_cfg = (
            {"mistralai": owner, "mistral": sibling}
            if order == "legacy-first"
            else {"mistral": sibling, "mistralai": owner}
        )
        restore = _swap_in_test_config({
            "model": {"provider": "anthropic", "default": "unrelated-model"},
            "providers": providers_cfg,
        })
        try:
            # The installed resolver does not answer the hyphen spelling; the
            # runtime input is irrelevant because the merge must refuse
            # before it reads any field.
            native_rt = native("mistral")
            bundle = config.merge_custom_provider_runtime_bundle(
                spelling,
                native_rt.get("api_key"),
                native_rt.get("base_url"),
                native_rt,
            )
        finally:
            restore()
        assert bundle.get(config.CUSTOM_ROUTE_ERROR_FIELD) is not None, (
            f"{variant}/{order}/{spelling}: a dual-record route must be refused"
        )
        assert bundle["api_key"] is None, (
            f"{variant}/{order}/{spelling}: no credential may cross a refused route"
        )
        for field in _OWNER_SIDE_FIELDS:
            assert bundle.get(field) is None