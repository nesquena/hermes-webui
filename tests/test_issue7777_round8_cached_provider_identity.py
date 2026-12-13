"""#7777 round 8 — a cache hit must keep the dedup prefix (provider identity).

Greptile review (2026-12-08, ``api/config.py:3182``): the cache-publication
path stores the builder's UNFILTERED groups (routing provenance must never see
the picker policy), and every cache read re-projects them into the picker view
via ``_picker_projection_from_cached_catalog``. That projection re-applied the
exclusion filter and the visible/overflow split, but NOT
``_deduplicate_model_ids()`` — the step that prefixes an id advertised by 2+
providers with ``@provider:``.

A cold response carried the prefix, so the rows were distinguishable. A warm
memory or disk response served both providers under the same bare id: the value
could no longer say which provider the user picked, and resolution could route
the turn to the wrong backend after a cache hit.

Two providers advertising the same slash-qualified id is the exact shape the
finding names: ``_apply_provider_prefix`` deliberately skips ids containing
``/`` (already routable), so the collision survives until dedup runs.

These tests drive the projection directly with a synthetic cached payload
rather than through the real catalog builder. The builder fixture was tried
first and rejected on evidence: which providers it detects (and therefore
whether a configured provider keeps its bare id or becomes ``custom:<name>``)
depends on ambient credential/plugin state, so the end-to-end assertions
flipped between local and CI runs — and in the ``custom_providers`` shape the
builder prefixes every model before the collision exists, leaving the test
green with the fix reverted (vacuous green). The unit seam is deterministic and
is exactly where the defect lived.
"""

from __future__ import annotations

import copy

import pytest

from api import config

MODEL = "google/gemma-4-27b"


@pytest.fixture(autouse=True)
def _empty_picker_excludes(monkeypatch):
    """Keep the projection's exclusion step inert; these tests are about identity."""
    monkeypatch.setattr(config, "load_settings", lambda: {})


def _cached_payload():
    """The builder's unfiltered routing catalog, in the shape the cache stores.

    Both rows arrive under the SAME bare id — ``_apply_provider_prefix`` only
    prefixes ids without a ``/`` — which is precisely the state the projection
    has to resolve.
    """
    return {
        "active_provider": "openrouter",
        "default_model": None,
        "groups": [
            {
                "provider": "OpenRouter",
                "provider_id": "openrouter",
                "models": [
                    {"id": MODEL, "label": MODEL},
                    {"id": "openrouter-only", "label": "openrouter-only"},
                ],
            },
            {
                "provider": "Gemini",
                "provider_id": "gemini",
                "models": [
                    {"id": MODEL, "label": MODEL},
                    {"id": "gemini-only", "label": "gemini-only"},
                ],
            },
        ],
    }


def _ids(payload, bucket="groups"):
    return [
        str(m.get("id"))
        for group in payload.get(bucket) or []
        for slot in ("models", "extra_models")
        for m in group.get(slot) or []
    ]


def _rows(payload, bucket="groups"):
    return [
        (str(group.get("provider_id") or ""), [str(m.get("id")) for m in (group.get("models") or [])])
        for group in payload.get(bucket) or []
    ]


def test_the_cache_stores_the_unfiltered_universe():
    """The cached ``groups`` ARE the builder's unfiltered groups (the premise).

    If this ever stops holding, the projection tests below are describing a
    state the cache cannot produce.
    """
    builder_payload = {
        "groups": [
            {"provider_id": "gemini", "models": [{"id": "@gemini:" + MODEL}]},
            {"provider_id": "openrouter", "models": [{"id": MODEL}]},
        ],
        "_unfiltered_groups": [
            {"provider_id": "gemini", "models": [{"id": MODEL}]},
            {"provider_id": "openrouter", "models": [{"id": MODEL}]},
        ],
    }
    cached = config._unfiltered_catalog_for_cache(builder_payload)
    assert cached["groups"] is builder_payload["_unfiltered_groups"], (
        "the cache published the deduped picker groups; provenance and the "
        "projection would then both read a picker view"
    )
    assert "_unfiltered_groups" not in cached


def test_cached_projection_dedups_ids_shared_by_two_providers():
    """The picker view must never hand the browser two rows with the same id."""
    projected = config._picker_projection_from_cached_catalog(
        copy.deepcopy(_cached_payload())
    )
    assert projected is not None

    rows = _rows(projected)
    flat = [mid for _, ids in rows for mid in ids]
    assert len(flat) == len(set(flat)), (
        "the cached projection served the colliding id twice: both providers are "
        "indistinguishable and a selection can route through the wrong one "
        f"({rows})"
    )

    collision = [
        (pid, mid)
        for pid, ids in rows
        for mid in ids
        if mid == MODEL or mid.endswith(":" + MODEL)
    ]
    assert len(collision) == 2, f"both providers must still be listed ({rows})"
    prefixed = [(pid, mid) for pid, mid in collision if mid != MODEL]
    assert len(prefixed) == 1, (
        f"exactly one row keeps the canonical id and the other is prefixed ({collision})"
    )
    pid, mid = prefixed[0]
    assert mid.startswith("@") and pid and pid in mid, (
        f"the prefixed row names a foreign provider ({pid!r} vs {mid!r}); the "
        "row cannot preserve which provider the user picked"
    )


def test_cached_projection_keeps_the_canonical_view_untouched():
    """``_unfiltered_groups`` keeps the builder's ids, prefixes and all absent."""
    projected = config._picker_projection_from_cached_catalog(
        copy.deepcopy(_cached_payload())
    )
    canonical = _ids(projected, "_unfiltered_groups")

    assert canonical.count(MODEL) == 2, (
        "the canonical view must keep the typed id under both providers, or "
        f"`/model {MODEL}` stops resolving after a cache hit ({canonical})"
    )
    leaked = [i for i in canonical if i.startswith("@") and i.endswith(":" + MODEL)]
    assert not leaked, (
        "the cache leaked its dedup prefixes into the canonical view "
        f"({canonical})"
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
