# Grok / xAI reasoning effort contract

This document records the runtime contract for how Hermes WebUI classifies Grok
model IDs, determines their supported reasoning-effort ladders, hides the
disabled (`None`) option in the composer, and coerces stored or requested effort
values. It describes shipped behavior and changes no runtime behavior. It was
added following the #6497 review to document the user-facing reasoning-chip and
effort-coercion rules alongside the code.

Start here before changing Grok model-ID matching, the effort ladders, or how
explicit provider/model `reasoning_efforts` declarations interact with Grok
coercion.

## Why Grok models are gated by prefix

xAI's Grok models do not share a single reasoning-effort surface: only a
specific set of models accept a `reasoning_effort` parameter on the wire, and
the `grok-4.6` family supports `xhigh` whereas earlier effort-capable Grok
models cap at `high`. Unversioned `grok-4`, `grok-4-fast`, pre-4 models, and
newer/unknown IDs such as `grok-4.7` or `grok-5` expose no reasoning dial in
the Agent, so WebUI must not advertise a chip or send an effort field for them.

## Model identity normalization and supported prefixes

Before matching, `_grok_model_identity` in `api/config.py` strips any provider
routing hint and vendor path (for example `@xai:` or `x-ai/`), lowercases the
remainder, replaces `_` with `-`, and normalizes `grok-<major>-<minor>` to
`grok-<major>.<minor>` (so `grok-4-5` is read as `grok-4.5`).

`_grok_reasoning_profile` then matches the normalized identity as a prefix
against the five effort-capable prefixes:

- `grok-3-mini`
- `grok-4.20-multi-agent`
- `grok-4.3`
- `grok-4.5`
- `grok-4.6`

Because matching is prefix-based on the normalized identity, `grok-4.5x` counts
as a `grok-4.5` ID, while lookalikes that do not start with one of those
prefixes (such as `grok-45`, `grok45`, `grok4x`, or `notgrok-4.5`) do not match.

## Effort ladders and no-dial IDs

- **`grok-4.6` family** (`grok-4.6` or `grok-4.6-*`): `low`, `medium`, `high`,
  `xhigh`.
- **Other supported prefixes** (`grok-3-mini`, `grok-4.20-multi-agent`,
  `grok-4.3`, `grok-4.5`): `low`, `medium`, `high`.
- **Unsupported levels**: `minimal` and `max` are never included in any Grok
  ladder.
- **Every other Grok ID** (`grok-4`, `grok-4-fast`, `grok-4-0709`, `grok-4.7`,
  `grok-5`, and pre-4 IDs such as `grok-3`, `grok-2`, `grok-1`, `grok-beta`):
  gets no dial — empty `supported_efforts`, no reasoning chip in the composer,
  and effort coercion returns `""`.

## No Off switch on any supported route

Neither xAI effort vocabulary includes `"none"`, so `can_disable` is `False`
for every supported Grok prefix (`grok-4.3`, `grok-3-mini`, and
`grok-4.20-multi-agent` included). The request builder sends no disable field,
the composer hides the `None` option, and a stored `"none"` coerces to `""` so
the provider's default reasoning effort applies.

## Coercion and explicit config declarations

When coercing a requested or stored effort in `coerce_reasoning_effort_for_model`:

- No-dial Grok IDs always coerce to `""`.
- `"none"` on any supported Grok route coerces to `""` (provider default).
- Other valid levels clamp down to the nearest weaker supported level inside the
  intersection of the model's Grok ladder and any explicit `reasoning_efforts`
  declaration (or the weakest supported level when the requested effort is below
  the floor).
- Explicit declarations are read by `_explicit_configured_reasoning_efforts` from
  both config stores: `providers.<id>.models.<model>.reasoning_efforts` (and
  provider-level `providers.<id>.reasoning_efforts`) as well as
  `custom_providers[].reasoning_efforts` (and its per-model `models` entries).
- If an explicit declaration is present and its intersection with the model's
  Grok ladder is empty (for example, only `minimal` or `none`), coercion returns
  `""` instead of falling back to the family ladder.
- With no explicit declaration, the family ceiling decides (`xhigh` for
  `grok-4.6`, `high` for the other four prefixes).

## Provenance

The prefix list and both effort vocabularies mirror the installed Agent's
`agent.model_metadata` and `agent.reasoning_effort` modules. At runtime,
`_grok_reasoning_profile` imports the Agent's helpers and vocabularies when
available and falls back to the mirrored constants in `api/config.py` if the
Agent package is not importable.

## Decision points in `api/config.py`

- `_grok_model_identity`: strips routing hints and vendor paths, normalizes
  delimiters, and extracts the canonical Grok model identity.
- `_grok_reasoning_profile`: determines whether the identity is effort-capable,
  selects the `grok-4.6` or legacy ladder, and derives `can_disable` from the
  vocabulary.
- `_explicit_configured_reasoning_efforts`: reads explicit `reasoning_efforts`
  overrides from both `providers` and `custom_providers` config stores before
  coercion clamps within the intersection.
