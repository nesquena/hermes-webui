# Project Contracts

This document is a contributor-facing index for existing Hermes WebUI contracts,
RFCs, design constraints, and review expectations. It does not replace the
source documents and it does not mark proposals as implemented. Follow each
linked document's status and scope.

Use this file when starting a change so the relevant public contract is visible
before code is edited. This index focuses on documentation routing and
contributor guidance; it does not change runtime behavior or CI gates.

## Start here

- [`AGENTS.md`](../AGENTS.md): repository entry point for AI assistants,
  public-safety rules, and the short redline checklist.
- [`CONTRIBUTING.md`](../CONTRIBUTING.md): contribution style, verification,
  PR description expectations, UI evidence, and project-specific constraints.
- [`README.md`](../README.md): product overview, quick start, architecture map,
  feature inventory, and docs index.
- [`CHANGELOG.md`](../CHANGELOG.md): release history maintained by the release
  workflow. Read it for context, but do not edit it in ordinary contributor PRs;
  put release-note-ready wording in the PR body instead.

## Runtime, durability, and state contracts

- [`docs/architecture/model-picker-routing.md`](architecture/model-picker-routing.md):
  current contract for provider-scoped model identity, exact OpenRouter route
  matching, overflow promotion, routed fallback, and selected-row rendering.
  Start here before changing model-picker deduplication, restoration, or live
  catalog merging.
- [`docs/remote-workspaces.md`](remote-workspaces.md):
  architecture contract for remote terminal workspaces (SSH/Docker), target-side
  POSIX path preservation against macOS synthetic firmlink expansion, and
  per-profile isolation boundaries.
- [`docs/rfcs/webui-run-state-consistency-contract.md`](rfcs/webui-run-state-consistency-contract.md):
  proposed consistency rules for current WebUI streaming, recovery, replay,
  model-context reconstruction, compression, UI scene/cache, and sidebar metadata
  repairs. Start here for narrow fixes that keep the existing WebUI execution
  path.
- [`docs/rfcs/live-to-final-assistant-replies.md`](rfcs/live-to-final-assistant-replies.md):
  accepted product model for long-running assistant replies, live process text,
  tool activity, recovery, terminal outcomes, and final-answer boundaries. Start
  here for UI/UX changes to running-session assistant reply rendering.
- [`docs/rfcs/stable-assistant-turn-anchors.md`](rfcs/stable-assistant-turn-anchors.md):
  implemented presentation/reconciliation model that attaches live, settled,
  replayed, and recovered activity to one assistant-turn owner and projects one
  `activity_scene_v1` into Compact Worklog, Transparent Stream, or Final answer
  only. Remaining hardening stays tracked under #3400.
- [`docs/architecture/stable-assistant-turn-anchor-phase0.md`](architecture/stable-assistant-turn-anchor-phase0.md):
  cumulative implementation inventory for the Stable Assistant Turn Anchors
  work under #3926. Use it to distinguish shipped wiring from historical slice
  boundaries before changing live SSE, replay, settlement, `INFLIGHT`, or
  `renderMessages()` paths.
- [`docs/architecture/transcript-auto-follow-scroll.md`](architecture/transcript-auto-follow-scroll.md):
  implemented contract for transcript auto-follow: the pinned/unpinned state
  model, the input-tail capture and reader-resume re-pinning rules (including
  one-consumption-per-input and reader input outranking queued restores), and
  the `overscroll-behavior-y: none` rationale for `.messages`. Start here
  before changing the scroll listener, the settle writer, or the queued
  live-render restore paths.
- [`docs/rfcs/canonical-session-resolution.md`](rfcs/canonical-session-resolution.md):
  proposed contract for resolving URL routes, query parameters, localStorage,
  sidebar rows, and compression-lineage IDs to one canonical visible session
  target. Start here for session routing, boot restore, stale parent, or
  compression-tip selection changes.
- [`docs/rfcs/hermes-run-adapter-contract.md`](rfcs/hermes-run-adapter-contract.md):
  proposed event/control contract, runtime-state ownership matrix,
  acceptance-test catalog, and reversible migration gates for moving WebUI
  execution behind an adapter boundary. Use this for adapter-seam, control-plane,
  runner, sidecar, or execution-ownership work; do not treat it as authorization
  to implement those slices.
- [`docs/architecture/agent-api-contract.md`](architecture/agent-api-contract.md):
  current audit of WebUI dependencies on the hermes-agent source checkout and
  the replacement API/client surfaces needed before source mounts can be removed.
  Start here for issue #2491 and Docker/source-boundary migration slices.
- [`docs/rfcs/turn-journal.md`](rfcs/turn-journal.md): proposed crash-safe
  write-ahead journal for browser-originated chat turns.
- [`docs/rfcs/webui-pending-intent-controls.md`](rfcs/webui-pending-intent-controls.md):
  proposed control-surface companion to the long-running-session reply model for
  Queue, Steer, Stop-and-send, Interrupt, and leftover-steer inputs submitted
  while an agent run is active. Start here for busy-composer behavior, pending
  queued messages, interrupt replacement, steer visibility, or leftover-steer
  recovery changes.
- [`docs/architecture/run-journal-after-seq-index.md`](architecture/run-journal-after-seq-index.md):
  current derived-index lifecycle for `after_seq` replay reads: when the bounded
  offset index is used, which checks invalidate it, how append-only growth extends
  it, and why failed-appends and regrowth require checkpoint-content validation.
- [`docs/rfcs/README.md`](rfcs/README.md): RFC conventions and current RFC index.
- [`docs/rfcs/session-sse-contract-v1.md`](rfcs/session-sse-contract-v1.md):
  proposed contract vocabulary, cursor/resume semantics, replay identity, snapshot
  fallback, event taxonomy, and implementation gates for the per-session SSE
  stream `GET /api/sessions/{session_id}/events` (#4812). Distinct from the
  existing global session-list stream `GET /api/sessions/events`. Start here for
  any work that touches per-session SSE, `Last-Event-ID` replay, or session
  lifecycle event delivery. The Phase 1 **server route and journal relay** for
  `GET /api/sessions/{session_id}/events` are implemented; broader client,
  platform, and semantic-taxonomy claims in the RFC remain behind the recorded
  proof gates. Prefer the RFC's **Authoritative emitted events** table (live
  `/api/chat/stream` wire names) over the aspirational semantic taxonomy when
  writing clients against current source.
- [`docs/architecture/models-cache-invalidation.md`](architecture/models-cache-invalidation.md):
  current contract for the `/api/models` catalog cache identity: the
  `config.yaml`, `auth.json`, and catalog source-fingerprint axes, the
  one-directional volatile-key deny-lists (auth rotation and Codex's
  `models_cache.json` refresh timestamps), the stat-identity fallbacks, and the
  schema/version stamps. Start here before changing model-catalog caching, the
  `/api/models` cache keys, or the Codex catalog dependency (#2443, #7540).
- [`docs/architecture/send-path-model-provider.md`](architecture/send-path-model-provider.md):
  current contract for which provider the browser routes an outgoing chat turn
  to: the `_modelProviderForSend()` precedence order (explicit `@provider:model`
  tag → dropdown provider **with** session-scoped pick evidence → the loaded
  session's own provider → persisted state → `null`), why a bare dropdown match
  is not intent after a restore, and the lifecycle of the picker's explicit-pick
  marker. Start here before changing provider precedence for outgoing turns,
  the picker's pick evidence, or restored-session provider resolution
  (#7860, #7865).
- [`docs/architecture/live-models-allowlist.md`](architecture/live-models-allowlist.md):
  current contract for how `/api/models/live` filters a custom provider's
  upstream catalog: the four signals in evaluation order (discovered catalog
  defers to the live probe, explicit plural `models:` allowlist filters,
  singular `model:` never gates, no allowlist shows the full catalog), the
  serialized-list shapes `hermes config set` persists, the deliberate
  empty-allowlist-is-not-configured rule, and the probe-failure fallback.
  Start here before changing custom-provider model filtering or
  discovery-vs-allowlist semantics (#7165, #7404).
- [`docs/architecture/profile-home-resolve-cache.md`](architecture/profile-home-resolve-cache.md):
  current contract for the call-scoped memoization around
  `_resolve_profile_home_param()` in `api/workspace.py`: what it caches, the
  one-hot-loop scope (`_load_cli_sessions_uncached`) versus every other call
  site getting fresh resolution, and the freshness guarantee that a symlink
  retarget or transient resolve fallback is always observed on the next call.
  Start here before widening this cache's scope or adding a similar
  call-scoped cache elsewhere (#7636).
- [`docs/architecture/session-archive-cross-profile.md`](architecture/session-archive-cross-profile.md):
  current contract for `POST /api/session/archive`: the request fields
  (`all_profiles` plus the required validated `profile` owner claim), the rule
  that the route owns its own profile boundary because it is exempt from the
  generic request-session guard (so an archived foreign session stays
  restorable), the invariant that a refused archive never mutates the sidecar,
  the profile-limit matrix, and the 400/403/404/409 failure responses.
  Start here before changing the archive handler, the all-profiles archive
  path, or session profile-visibility rules (#7549, #7731).
- [`docs/architecture/session-channel-lifecycle.md`](architecture/session-channel-lifecycle.md):
  current contract for the per-session SSE channel and the per-turn stream lifecycle: the state
  layers and their authoritative writers, the writer-side subscriber-liveness signal plus the
  channel collection rules (`GRACE`, `IDLE_TTL`, queue-stall and writer-staleness), the single
  orphan predicate shared by `chat/start` admission, busy reporting and the reaper, the
  launch-phase claim that covers registration-to-admission, and the lock discipline
  (`STREAMS_LOCK → ACTIVE_RUNS_LOCK`). Start here before changing subscriber liveness, channel
  collection, stream registration, or orphan reclaim (#7302).

- [`docs/architecture/async-delegation-ledger-owner.md`](architecture/async-delegation-ledger-owner.md):
  owner-ledger resolution and the claim-bound ACK/release/retry/replay scope for
  async-delegation completions (#7214).

When a change touches streaming, recovery, replay, compression, context
reconstruction, cancellation, approval/clarify, session metadata, or run state,
read the relevant RFC before editing. In the PR description, name the state layer
or event/control surface affected and include a regression test or manual
verification for the relevant invariant.

Proposed RFCs are review guardrails, not implementation authorization. Do not
implement RFC fragments unless the task or tracking issue explicitly asks for
that slice.

## UI, UX, and theme contracts

- [`DESIGN.md`](../DESIGN.md): design tokens and the current calm-console
  direction: conversation first, quiet metadata, restrained accents, and
  progressive disclosure for debugging detail.
- [`docs/UIUX-GUIDE.md`](UIUX-GUIDE.md): contributor-facing synthesis of the
  repository's UI/UX principles, sourced from existing project docs and code
  comments.
- [`docs/ui-ux/index.html`](ui-ux/index.html): message-area inventory wired to
  the real app stylesheet.
- [`docs/ui-ux/two-stage-proposal.html`](ui-ux/two-stage-proposal.html):
  existing two-stage chat UX proposal for issue #536.
- [`THEMES.md`](../THEMES.md): theme and skin guidance; the core palette
  variable contract lives in `static/style.css`.

Current appearance has a theme axis (`light`, `dark`, `system`) and a separate
skin axis (`default`, `ares`, `mono`, `slate`, `poseidon`, `sisyphus`,
`charizard`, `sienna`, `catppuccin`, `nous`, `geist-contrast`) in
`static/boot.js` and `static/style.css`. Do not follow stale `data-theme`-only theme guidance unless
the current code and tests prove that model still applies.

For UI or UX work, include before/after evidence, verify relevant responsive
states, and prefer stable class/data hooks over one-off visual behavior.

## Choosing the relevant contract

Before editing, identify which contract family the task exercises. This is a
routing check, not a request to read every document in the repository. Read the
documents that match the touched subsystem.

Use this lightweight note in an issue comment, draft PR, task note, or AI-agent
handoff when it helps clarify scope:

```markdown
## Contract Routing

Task type:
Touched areas:
Relevant public docs:
- `AGENTS.md`
- `CONTRIBUTING.md`
- `docs/CONTRACTS.md`
- <subsystem-specific documents>
Scope boundaries:
Evidence needed before claiming done:
```

For small, obvious fixes, keep this short. The goal is to avoid routing mistakes,
not to create process overhead.

## Contract changes

Changing contract documents, RFC guidance, or contract tests changes review
expectations for future contributors. A PR that intentionally changes an
existing contract should include a `Contract Change` section in its PR body with:

- the previous contract,
- the new contract,
- the affected docs and tests,
- the compatibility or migration reason.

Contract tests and corresponding docs must move together. Tests that encode
product semantics must not silently redefine the contract by asserting the
opposite behavior without updating the public docs and naming the change in the
PR body.

The static tests for this guidance are advisory coverage. They pin contributor
wording so the rule stays visible. This advisory coverage is not an automated
policy gate; static coverage is not an automated policy gate and does not enforce
PR-body content on GitHub. A future release-time or CI check could
surface contract-affecting diffs whose PR body lacks `Contract Routing`, but this
document only defines the review expectation.

## Auxiliary-title request injection and omission

Auxiliary title generation is routed through the Agent's
`title_generation` auxiliary task. Its effective provider, model, and base URL
form one request contract: the reasoning-compatibility gate and the LLM request
must consume that same resolved route. The unresolved-route compatibility
path described below is an exception.

- A configured explicit provider/model/base URL is injected into the auxiliary
  request. A caller-supplied route does not receive the configured task API key.
- A `@provider:model` title model is parsed with the shared picker grammar
  and sent without its prefix. Its provider names the route only when the
  configured provider is implicit (blank, `auto` or `local`); a concrete
  configured provider keeps its route, endpoint and key. The provider-name
  ambiguity check judges that same provider.
- A blank provider plus an explicit base URL and non-picker model is an
  Agent-custom route. Preserve its blank provider, model, and URL; never borrow
  the main chat provider or model.
- An explicit provider with a blank model uses the Agent's authoritative
  auxiliary default. If the Agent has no default, preserve the blank model; do
  not substitute the WebUI picker catalog or the main route.
- A blank implicit/auto route is resolved using the Agent's full
  `title_generation` availability and fallback policy before WebUI injects
  request controls, `auxiliary.title_generation.prefer_fast_model` included.
  When that preflight selects a route, the main route or a configured
  fallback, the Agent-selected provider/model/endpoint classifies those
  controls rather than an unavailable main route, and the request stays
  `provider: auto` with the profile's main runtime and only the title task's
  model override, never that route's explicit provider, endpoint or key. The
  Agent then selects the route itself, with its own credentials and
  transport, and keeps its HTTP-failure recovery: a 401 or 402 from the
  selected route moves on to the next configured fallback.
- If only the Agent's main-route candidate is available (its full resolver is
  missing or raises ImportError, or selects a route but names no provider or
  no model for it), the request is that candidate's provider, endpoint,
  key and transport, without that fallback; a title-model override changes
  only the model. On this route and on the automatic one above, a selected
  fallback included, the override applies as on the Agent's own automatic
  route: an OpenRouter-format `vendor/model` override gives way to the
  route's own model when that model has no `/` and OpenRouter does not serve
  the route.
- Unresolved-route compatibility exception, distinct from the automatic
  resolution above: if the Agent offers no main-route candidate at all (no
  `_main_route_target()`, an empty candidate, or an error other than
  ImportError while resolving), the request stays implicit (`provider` unset,
  or `auto` for the legacy `local` spelling, with the title task's model
  override and no endpoint), while WebUI's own `resolve_model_provider()`
  guess classifies the request controls. That guess is not the Agent's
  route, so on this path the gate and the request can name different routes.
  If the preflight runs and finds no available route, the request names no
  provider or model, leaving the task to the Agent's own configuration, and
  request controls are omitted.
- An inherited main route retains the main model's resolved transport
  (`api_mode`, including `anthropic_messages`), even when title_generation
  specifies only a model override. An explicit title-task `api_key` or
  `api_mode` overrides the inherited main route. Both travel in the main
  runtime the request hands to the Agent's automatic route. An inherited
  limit, unchanged by this route handling: when an automatic title task
  inherits a registered `custom:<name>` main provider, the Agent takes the key
  from that provider's entry, so the title task's `api_key` does not reach
  the wire on that path.
- A fallback provider retains its own selected endpoint, API key and transport
  (including named-custom fallback overrides), as the Agent builds it; WebUI
  never copies a fallback's credentials into the request. Title-task `api_key`
  and `api_mode` belong to the primary route; they cannot override the
  fallback.
  A fallback with no key of its own on the primary's origin borrows the
  primary's key by the Agent's same-origin rule, which for a title with a task
  key is that task key.
- Reasoning suppression (`reasoning: {"enabled": false}`) is requested on
  every effective route, custom and local endpoints and every spelling of a
  provider ID included, as on `master`; the installed Agent turns it into the
  route's own wire control (for example top-level `reasoning_effort: "none"`
  on a custom endpoint, plus `think: false` on Ollama). It is omitted only on
  routes known to reject it (OpenAI, Azure OpenAI and Azure AI Foundry, and
  Anthropic models on OpenRouter, by URL or by the `openrouter` provider) and
  on a route with no resolved model (fail closed). MiniMax `reasoning_split`
  remains a separate transport control keyed to a verified MiniMax route (a
  MiniMax host, or with no URL one of the Agent's MiniMax provider IDs, China
  included), not to the generic reasoning-suppression capability.
- The title JSON schema (`response_format`) is not route-gated: every
  auxiliary title request asks for it on the same request route, beside any
  reasoning controls, and is resent once without it only when the endpoint
  refuses the schema (`docs/advanced-chat-setup.md`).

Release batches should list included contract-affecting PRs explicitly so
reviewers can distinguish ordinary green-CI fixes from changes that update the
project's product or runtime guardrails.

## PR preparation checklist

Before opening or updating a PR, verify `CONTRIBUTING.md` against the actual PR
body. This checklist applies even when code and tests are already done.

Required checks:

- The PR solves one logical problem.
- The PR body contains all required sections from `CONTRIBUTING.md`:
  `Thinking Path`, `What Changed`, `Why It Matters`, `Verification`,
  `Risks / Follow-ups`, and `Model Used`.
- `Model Used` discloses provider/model and notable agent/tool use, or says
  `None -- human-authored`.
- UI/UX changes include before/after evidence and responsive-state coverage.
- Runtime/streaming changes name the state layer or invariant being changed and
  list the regression or manual invariant check.
- Contract-affecting PRs include `Contract Routing`; intentional contract
  changes also include `Contract Change`.
- Onboarding/setup validation used isolated `HERMES_HOME` and
  `HERMES_WEBUI_STATE_DIR`, unless the human operator explicitly requested real
  state.
- Docs updates are included or explicitly not needed, and release-note-worthy
  changes are described in the PR body rather than by editing `CHANGELOG.md`.
- After the GitHub write, read the PR back and verify the headings rendered as
  intended.

Green CI plus a focused diff is not sufficient if the PR description or evidence
does not match the touched subsystem.

## Setup, onboarding, and operational references

- [`TESTING.md`](../TESTING.md): automated test command and manual browser test
  plan.
- [`ARCHITECTURE.md`](../ARCHITECTURE.md): API, module layout, and design
  constraints.
- [`docs/onboarding.md`](onboarding.md): first-run wizard and provider setup.
- [`docs/onboarding-agent-checklist.md`](onboarding-agent-checklist.md): safety
  rules for assistant-led install, reinstall, bootstrap, provider setup, local
  model setup, Docker onboarding, and WSL onboarding.
- [`docs/docker.md`](docker.md): Docker compose setup, common failures, and
  bind-mount migration.
- [`docs/troubleshooting.md`](troubleshooting.md): diagnostic flows for common
  failures.
- [`docs/EXTENSIONS.md`](EXTENSIONS.md): administrator-controlled WebUI
  extension injection.
- [`docs/scripts-panel.md`](scripts-panel.md): the Tasks panel's Scripts
  subtab — the active profile's `~/.hermes/scripts/` directory, the
  read-only endpoints, and the containment rules.

## Quick redline checklist

Before opening a change for review, confirm:

- The change solves one logical problem; unrelated refactors are split out.
- `AGENTS.md`, this index, and any linked contract for the touched subsystem were
  read before editing.
- Behavior, setup, architecture, testing, or workflow changes update the relevant
  docs; release-note-ready changes include PR-body release-note wording while
  `CHANGELOG.md` is left to release commits.
- UI/UX changes include before/after evidence and cover relevant desktop,
  narrow, and mobile states.
- Runtime, streaming, recovery, replay, compression, or sidebar changes state
  which layer they mutate and include a regression for the invariant.
- New dependencies, build tools, frameworks, or long-lived processes are avoided
  unless the benefit and rollback story are explicit.
- Onboarding/setup validation uses isolated `HERMES_HOME` and
  `HERMES_WEBUI_STATE_DIR` unless the human operator explicitly asks to use real
  state.
- Secrets, private paths, local-only workflows, and personal notes stay out of
  tracked docs and examples.

## Future evolution

This index is not intended to make the first contract set final. Future PRs may
add, revise, split, or retire contracts when real issues, implementation changes,
RFC decisions, contributor feedback, or review experience show that guidance is
incomplete or stale.

Potential follow-up areas include session import/export, cron, extensions,
security boundaries, Docker/runtime isolation, and lightweight checks that keep
key contract links from drifting.
