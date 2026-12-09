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

Assertions are written against INVARIANTS (two rows, distinct ids, the prefix
belongs to the row's own provider), never a fixed provider spelling: in a
full-suite shard an earlier test can leave this provider resolved as
``custom:beta`` rather than ``beta``, and a literal ``@beta:...`` assertion
turns that environment difference into a false red on the control arm.
"""

from __future__ import annotations

import copy

import pytest

from api import config

MODEL = "google/gemma-4-27b"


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


def _collision_rows(payload):
    """``[(provider_id, id)]`` for every row that is MODEL, bare or prefixed."""
    rows = []
    for group in payload.get("groups") or []:
        pid = str(group.get("provider_id") or "")
        for slot in ("models", "extra_models"):
            for m in group.get(slot) or []:
                mid = str(m.get("id") or "")
                if mid == MODEL or mid.endswith(":" + MODEL):
                    rows.append((pid, mid))
    return rows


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

    cold_rows = _collision_rows(cold)
    assert len(cold_rows) == 2, (
        f"control arm: expected one row per provider for {MODEL}, got {cold_rows}"
    )
    cold_ids = [mid for _, mid in cold_rows]
    assert len(set(cold_ids)) == 2, (
        "control arm is broken: the cold builder served the colliding id under "
        f"the same value twice, so the cache arms cannot be judged ({cold_rows})"
    )

    for label, payload in (("warm", warm), ("disk", disk)):
        rows = _collision_rows(payload)
        ids = [mid for _, mid in rows]
        assert len(rows) == 2, (
            f"{label} read lost a provider's row for {MODEL} ({rows})"
        )
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        assert not duplicates, (
            f"{label} read exposed duplicate model ids {duplicates}: the cached "
            "projection dropped _deduplicate_model_ids(), so two providers are "
            "indistinguishable and a selection can route through the wrong one "
            f"({rows})"
        )
        prefixed = [(pid, mid) for pid, mid in rows if mid != MODEL]
        assert len(prefixed) == 1, (
            f"{label} read must leave exactly one canonical id and prefix the "
            f"other ({rows})"
        )
        pid, mid = prefixed[0]
        assert mid.startswith("@") and pid and pid in mid, (
            f"{label} read prefixed the colliding id with a foreign provider "
            f"({pid!r} vs {mid!r}); the row cannot preserve the selection"
        )

    # Compare as multisets: the projection now mirrors the builder's ordering
    # pass (asserted on its own below), and an ambient provider group in a
    # full-suite shard must not turn a content check into an ordering red.
    assert sorted(_ids(warm)) == sorted(_ids(cold)) == sorted(_ids(disk)), (
        "the picker view differs between cold, warm-memory and disk reads"
    )
    assert sorted(_collision_rows(warm)) == sorted(_collision_rows(cold)) == sorted(
        _collision_rows(disk)
    ), "the colliding rows differ between cold, warm-memory and disk reads"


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

    canonical = _ids(warm, "_unfiltered_groups")
    assert canonical, (
        "a warm read that deduped the picker view must publish the canonical "
        "identities alongside it, or an explicit /model <id> stops resolving"
    )
    assert canonical.count(MODEL) == 2, (
        "the unfiltered view must carry the id under BOTH providers unchanged "
        f"({_collision_rows(warm)})"
    )
    leaked = [i for i in canonical if i.startswith("@") and i.endswith(":" + MODEL)]
    assert not leaked, (
        "the unfiltered view picked up dedup prefixes; /model with the typed "
        f"id would no longer match ({sorted(canonical)})"
    )


def test_cached_projection_applies_the_builders_model_ordering():
    """A cache hit must serve the same row ORDER, not just the same set.

    Custom/aggregator groups arrive in machine insertion order and the cold
    builder natural-sorts them whole (``_sort_picker_group_models``). The
    projection skipped that pass, so the Show-more order of a cached catalog
    differed from the cold one.
    """
    cached = {
        "active_provider": "custom:alpha",
        "default_model": None,
        "groups": [
            {
                "provider": "Alpha",
                "provider_id": "custom:alpha",
                "models": [{"id": "zeta-2"}, {"id": "alpha-10"}, {"id": "mid-1"}],
            }
        ],
    }
    projected = config._picker_projection_from_cached_catalog(copy.deepcopy(cached))
    assert projected is not None
    ids = [m["id"] for m in projected["groups"][0]["models"]]
    assert ids == ["alpha-10", "mid-1", "zeta-2"], (
        "the cached projection served machine order; a warm read would show a "
        f"different Show-more order than the cold build ({ids})"
    )
