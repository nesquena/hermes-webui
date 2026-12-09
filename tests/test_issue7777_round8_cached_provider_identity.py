"""#7777 round 8 — a cache hit must keep the dedup prefix (provider identity).

Greptile review (2026-12-08, ``api/config.py:3182``): the cache-publication
path stores the builder's UNFILTERED groups (routing provenance must never see
the picker policy), and every cache read re-projects them into the picker view
via ``_picker_projection_from_cached_catalog``. That projection re-applies the
exclusion filter and the visible/overflow split, but NOT
``_deduplicate_model_ids()`` — the step that prefixes an id advertised by 2+
providers with ``@provider:``.

Cold responses carry the prefix, so the two rows are distinguishable. Warm
memory and disk responses served both providers under the same bare id: the
value can no longer say which provider the user picked, and resolution can
route the turn to the wrong backend after a cache hit.

Two providers advertising the same slash-qualified id is the exact shape the
finding names: ``_apply_provider_prefix`` deliberately skips ids containing
``/`` (already routable), so the collision survives until dedup runs.
"""

from __future__ import annotations

import pytest

from api import config


@pytest.fixture
def _two_colliding_providers(monkeypatch, tmp_path):
    """Drive the REAL builder with two providers sharing a slash-qualified id."""
    cfg = {
        "model": {"default": "google/gemma-4-27b", "provider": "alpha"},
        "providers": {
            "alpha": {
                "name": "Alpha",
                "api": "https://alpha.example.com",
                "transport": "chat_completions",
                "models_discovered": True,
                "models": {"google/gemma-4-27b": {}, "alpha-only": {}},
            },
            "beta": {
                "name": "Beta",
                "api": "https://beta.example.com",
                "transport": "chat_completions",
                "models_discovered": True,
                "models": {"google/gemma-4-27b": {}, "beta-only": {}},
            },
        },
    }
    monkeypatch.setattr(config, "cfg", cfg, raising=False)
    monkeypatch.setattr(config, "load_settings", lambda: {})
    monkeypatch.setattr(config, "_get_config_path", lambda: tmp_path / "config.yaml")
    monkeypatch.setattr(config, "_get_auth_store_path", lambda: tmp_path / "auth.json")
    monkeypatch.setattr(
        config, "_get_models_cache_path", lambda: tmp_path / "models_cache.json"
    )
    monkeypatch.setattr(config, "_models_cache_source_fingerprint", lambda: {"test": 1})
    monkeypatch.setattr(config, "reload_config_if_stale", lambda: None)
    monkeypatch.setattr(config, "reload_config", lambda: None)
    monkeypatch.setattr(config, "_cfg_mtime", 0.0, raising=False)
    monkeypatch.setattr(config, "_LIVE_REBUILD_BUDGET_SECONDS", 0.0, raising=False)
    monkeypatch.setattr(
        config,
        "_read_live_provider_model_ids",
        lambda pid: {
            "alpha": ["google/gemma-4-27b", "alpha-only"],
            "beta": ["google/gemma-4-27b", "beta-only"],
        }.get(pid, []),
    )
    config.invalidate_models_cache()


def _ids(payload, bucket="groups"):
    return [
        str(m.get("id"))
        for group in payload.get(bucket) or []
        for slot in ("models", "extra_models")
        for m in group.get(slot) or []
    ]


def _rows_by_provider(payload):
    return {
        str(g.get("provider_id")): [
            str(m.get("id")) for m in (g.get("models") or [])
        ]
        for g in payload.get("groups") or []
    }


def test_cached_reads_keep_the_dedup_prefix_for_colliding_ids(
    _two_colliding_providers,
):
    """cold / warm-memory / disk must agree, and all must stay distinguishable.

    The cold arm is the control: if the builder itself stopped deduplicating,
    this test must not be able to blame the cache.
    """
    cold = config.get_available_models(force_refresh=True)
    warm = config.get_available_models()
    config.invalidate_models_cache(delete_disk=False)
    disk = config.get_available_models()

    cold_ids = _ids(cold)
    assert len(cold_ids) == len(set(cold_ids)), (
        "control arm is broken: the cold builder produced duplicate ids, so "
        f"the cache arms cannot be judged ({sorted(cold_ids)})"
    )
    assert "@beta:google/gemma-4-27b" in cold_ids, (
        "control arm is broken: the cold builder did not prefix the second "
        f"provider's colliding id ({sorted(cold_ids)})"
    )

    for label, payload in (("warm", warm), ("disk", disk)):
        ids = _ids(payload)
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        assert not duplicates, (
            f"{label} read exposed duplicate model ids {duplicates}: the cached "
            "projection dropped _deduplicate_model_ids(), so two providers are "
            "indistinguishable and a selection can route through the wrong one"
        )
        assert "@beta:google/gemma-4-27b" in ids, (
            f"{label} read lost the @provider: prefix on the colliding id; the "
            f"row cannot preserve which provider the user picked ({sorted(ids)})"
        )

    assert _ids(warm) == cold_ids == _ids(disk), (
        "the picker view differs between cold, warm-memory and disk reads"
    )


def test_cached_reads_keep_canonical_ids_for_slash_command_resolution(
    _two_colliding_providers,
):
    """The picker view is deduped; the unfiltered view keeps canonical ids.

    ``/model google/gemma-4-27b`` must still resolve against the identity the
    user typed, so the projection may not leak its ``@provider:`` prefixes into
    ``_unfiltered_groups``.
    """
    config.get_available_models(force_refresh=True)
    warm = config.get_available_models()

    rows = _rows_by_provider(warm)
    canonical = _ids(warm, "_unfiltered_groups")
    assert canonical, (
        "a warm read that deduped the picker view must publish the canonical "
        "identities alongside it, or an explicit /model <id> stops resolving"
    )
    assert canonical.count("google/gemma-4-27b") == 2, (
        "the unfiltered view must carry the id under BOTH providers unchanged "
        f"({rows})"
    )
    assert "@beta:google/gemma-4-27b" not in canonical, (
        "the unfiltered view picked up the dedup prefix; /model with the typed "
        f"id would no longer match ({sorted(canonical)})"
    )
