# UI/UX Guide

This document summarizes UI/UX principles that are already visible in the
repository. It is a contributor guide, not a new design proposal. Source
documents include [`DESIGN.md`](../DESIGN.md), [`README.md`](../README.md),
[`THEMES.md`](../THEMES.md), [`docs/ui-ux/index.html`](ui-ux/index.html),
[`docs/ui-ux/two-stage-proposal.html`](ui-ux/two-stage-proposal.html), and
design comments in `static/style.css`.

Use this guide when a change touches layout, chat rendering, composer chrome,
navigation, theme/skin behavior, responsive behavior, or visual hierarchy. For
purely backend changes, use the runtime/state contracts instead.

## Product shape

Hermes WebUI is a browser workbench for Hermes Agent with near-CLI parity and a
simple implementation shape: Python on the server, vanilla JavaScript in the
browser, no build step, no bundler, and no frontend framework.

The primary layout is three-panel:

- left sidebar for sessions and navigation,
- center panel for chat,
- right panel for workspace file browsing and previews.

Model, profile, workspace, attachments, voice input, context usage, Stop, and
Send controls live in the composer footer. Settings and session-level tools live
in the Hermes Control Center. Preserve this shape unless the change explicitly
justifies a different interaction model.

## Core feeling: calm developer console

The main artifact is the conversation. Tool calls, thinking traces, context
compaction records, token usage, runtime status, and other internals are useful,
but they are transcript metadata. They should sit below user and assistant prose
in visual priority.

Prefer:

- quiet surfaces,
- clear spacing,
- restrained accent use,
- progressive disclosure for debugging detail,
- legible text over decorative chrome.

Avoid turning the interface into a demo page of colorful cards. Errors,
approvals, and other action-required states may be prominent because the user
must notice and respond to them.

## Conversation hierarchy

A chat turn should read as one coherent story:

1. User message: right-aligned, compact bubble.
2. Assistant content: left-aligned, prose-first, not a heavy bubble.
3. Tool, thinking, progress, and context traces: quiet disclosure rows inside or
   adjacent to the assistant turn.
4. Raw logs and verbose details: hidden until explicitly expanded.

Do not render every internal event as a first-class chat card. A turn that used
many tools should summarize the work as inspectable activity, not make the user
read a stack of unrelated-looking cards.

## Tool, thinking, and activity traces

Tool cards are debug event rows, not chat messages. Show the icon, name, short
target or preview, and status first. Arguments, result snippets, and long logs
belong behind expansion, with result snippets truncated and full output behind a
show-more affordance where needed.

Thinking and context cards should share the quiet metadata visual family. They
should not overpower assistant prose. Collapsed activity summaries should be
terse, for example `Activity: 4 tools`, and should not duplicate the thinking
area, list every tool name in the summary, or add redundant trailing count
badges.

Visible interim assistant progress is part of the live conversation timeline,
not raw debug detail. Compact Activity may collapse tool arguments, long tool
results, and low-level reasoning detail, but it must not make concise
user-visible progress text available only inside a collapsed disclosure.

A live Thinking card follows its own tail while reasoning streams: new text
scrolls into view when the card is open at its bottom, exactly like the message
pane. Scrolling up inside the card holds the reader's place (follow resumes on
returning to the bottom), and collapsing the card mid-stream pauses the inner
follow — expanding again restores it. Settled history cards never auto-scroll;
they open at the top like any other persisted content, and opening one must not
give it follow state: a persisted card that acquired a latch would chase its own
tail on any later re-render, such as a 1280px-to-390px reflow.

Opening a card is a transition, not an instant: the body animates from zero
height, so its position only becomes meaningful once `max-height` finishes
(`opacity` ends earlier and means nothing here). While that animation runs the
card is "settling" — no follow state is seeded and no streaming delta may move
it, so a reader who opens a long card and scrolls up is never yanked to the
bottom by text arriving mid-animation. A card closed again before the animation
ends stays unbound and re-measures on the next open.

Follow intent survives rebuilds in both directions: a collapsed following card
carries its latch across a scene-update rebuild and resumes follow when reopened
(never re-measured at its top and put on hold), and a rebuild that interrupts a
card's very first open lets the replacement body finish the open — it seeds
follow state from its real position instead of staying follow-less.

Automatic compression is a live-only context barrier, not a special branded
tool card. Render it as a centered, non-interactive divider with quiet horizontal
rules: `Compressing context` while the compression barrier is active and
`Context auto-compressed` when the agent has continued or the compression
completion event arrives. Do not give it a caret, click target, leading status
dot, or standalone running badge. In settled final history, remove live-only
automatic compression rows unless they explain a visible recovery or error
state.

The existing two-stage proposal in `docs/ui-ux/two-stage-proposal.html` records a
compatible direction for long turns: live work can be grouped as a worklog, then
settled history can collapse while the final answer reads as the calm
conclusion. Treat that page as an existing proposal, not as shipped behavior
unless the code and tests prove it is implemented.

## Typography and content

Use three explicit font tokens:

- `--font-ui`: shell chrome, controls, composer, labels, and ordinary UI text
- `--font-conversation`: user/assistant message prose; by default this is
  `var(--font-ui)` in `static/style.css`
- `--font-mono`: code, file paths, command lines, tool payloads, technical logs,
  and terminal output

Use semantic tokens for typography. Keep prose on `--font-conversation` by
default so it tracks `--font-ui` whenever a skin intentionally retunes UI type.
Override `--font-conversation` only for a skin that intentionally wants a
distinct prose face.
Conversation prose must remain the system sans by default. Do not introduce a
global conversation serif through the `--font-conversation` token or
selector-level overrides without explicit design approval plus code and test
evidence; keep distinct editorial prose typography explicitly opt-in or
skin-scoped.
Avoid hard-coding selector-level font stacks when a token already carries the
intent.

Keep scale tight. Avoid introducing near-duplicate one-off font sizes, colors,
radius values, or spacing values when an existing token works.

## Color, depth, and shape

Use one accent at a time. Semantic colors are for semantic state: success,
warning, error, and info. Do not mix many bright colors decoratively in the same
viewport.

Use almost no shadows in the transcript. Reserve shadows for popovers,
dropdowns, modals, and floating controls. Chat cards should usually use either a
subtle border or a subtle tint, not aggressive combinations of both.

Avoid stacks of nested rounded rectangles. Rows and list items should feel
compact; panels and cards may be slightly rounder; true pills are reserved for
chips and badges.

## Composer and controls

The composer is the command surface. Keep it legible, stable, and focused:

- no theatrical hover scaling for routine controls,
- no ambient chrome that crowds the model/workspace/profile controls,
- no new footer buttons on tight layouts without a clear value tradeoff,
- keep Stop/Send and context feedback easy to find while composing.

When adding a control, consider where users will find it on both wide desktop and
mobile. If a setting or quota/control surface does not fit in the composer, route
it through the appropriate Control Center panel instead of squeezing the footer.

### Inline follow-up suggestion buttons

When a reply ends by offering a real choice (a yes/no question, or 2-4
alternatives), the model appends one fenced ```suggestions``` block: a JSON array
of 1-6 short labels, at most 200 characters each, in the user's language. The
WebUI hides that block - in the live stream and in restored history alike - and
renders the labels as buttons directly below the reply that offered them
(`static/suggestions.js`).

- Only the newest assistant reply keeps live buttons. As soon as a later message
  exists the group renders disabled (`.inline-suggestions-stale`), and every
  group is disabled while a turn is running, so a click can never answer a
  question that is already settled.
- The first label is the primary button and carries the `Ctrl+Enter`
  (`⌘+Enter` on macOS) hint. The chord answers the newest reply only while the
  composer is empty; with text in it, the chord sends the typed message.
- A click sends the label as the user's message. An existing draft survives: its
  text comes back after the send, and its staged attachments are detached for the
  suggestion send and restored together with that text - an attachment staged for
  a draft is never uploaded with a suggestion.
- An invalid block (bad JSON, wrong shape, empty or oversized labels) fails safe:
  no buttons, raw block visible as ordinary content. A fence inside a user
  message is never turned into buttons.
- Group copy lives in the `en` locale (`suggestions_group_label`) and rides the
  existing fallback.
- `HERMES_WEBUI_SUGGESTIONS=0` (`false`/`no`/`off`/`disabled`) opts out
  process-wide: the server drops the prompt line that asks for the block and the
  client renders no buttons, so the raw block just stays visible.
- Gateway session transport (`webui_gateway_session_transport` = `local`/`unix`)
  has a known gap: the canonical session protocol's `prompt.submit` carries only
  the session id, input id and user text - there is no field for an ephemeral
  system prompt - so the suggestion paragraph never reaches the model on those
  chats. In-process turns, the non-streaming `POST /api/chat` fallback (via the
  agent's ephemeral slot) and the Runs API / chat-completions gateway paths
  (`prefill_messages`) do send it; closing the session-transport gap needs an
  Agent-side protocol extension.

### Composer sizing

The composer grows with its content up to a 200px cap. Where the browser supports
`field-sizing: content` (the stylesheet sets it on `textarea#msg`, with
`field-sizing: fixed` while the placeholder shows) CSS owns that; everywhere else
the JavaScript fallback (`autoResize()` in `static/messages.js`) measures, and it
runs on every keystroke - so treat it as a hot path and keep these invariants when
touching it (regression coverage:
`tests/test_long_session_composer_typing_latency.py`, which derives every
dimension from `static/style.css`, and
`tests/test_issue5514_composer_grow_scroll_pin.py`):

- A single-row append that already fits its box skips the height round trip. That
  round trip reads `scrollHeight`, which forces a synchronous layout of the whole
  document, so its cost grows with the rendered transcript - this is the
  long-session typing-lag class. Do not remove the skip.
- The skip's ceiling is the textarea's natural ONE-ROW height (`line-height` +
  vertical padding + borders) or the CSS `min-height`, whichever is larger.
  Compare against that natural row, never against `min-height` alone: the natural
  row follows the appearance font size (44px at the 16px default, 48px at
  `data-font-size=large`, 51px at `xlarge`), while `min-height` stays 44px, so a
  min-height-only ceiling silently disables the skip for the larger sizes.
- Everything else still fully remeasures: an oversized composer, a replacement, a
  shrink, a multi-line append, and session/draft restore.
- Non-pixel computed values (a percentage, `calc()`, `auto`) fail closed to the
  full resize rather than enabling the skip from a bogus pixel parse.

## Responsive behavior

Mobile is not an afterthought. The repository documents a responsive layout with
a hamburger sidebar, mobile-accessible top tabs, a right-edge file slide-over,
full-height chat/composer behavior on phones, and touch-friendly controls.

For UI changes, verify the relevant states:

- wide desktop,
- ordinary laptop width,
- narrow/mobile width,
- open and closed side panels when relevant,
- long chat content and live streaming when relevant.

Controls should remain usable at touch sizes, and mobile navigation should not
steal chat height unnecessarily.

### Keyboard and assistive-tech behavior on closed mobile panels

On the compact off-canvas bands, the closed sidebar and workspace drawer stay
laid out so their slide-out can animate, which would otherwise leave their whole
subtree in the tab order. Three layers keep a closed mobile panel out of the
keyboard sequence, and changes to this area must keep all three:

1. The panel takes the `inert` attribute the moment it closes
   (`_setPanelInert()` in `static/boot.js`, set by `closeMobileSidebar()` and
   `_setWorkspacePanelMode()`), so the 250 ms closing window is inert too — not
   just the settled state.
2. `visibility:hidden`, delayed past the slide-out
   (`visibility 0s linear .25s` in `static/style.css`), removes the settled
   subtree from the tab order without cutting the transform transition.
3. `pointer-events:none` keeps the parked panel from swallowing clicks aimed at
   the chat underneath it.

Focus handling when a mobile panel closes out from under a focused control
(`_releaseFocusFromClosedPanel()`) follows the same split as the desktop drawer:

- an explicit dismiss (the "Close menu" X, the overlay, the drawer's Close,
  tapping outside the drawer) returns focus to the control that opened the panel
  — the hamburger, or the band-appropriate workspace toggle;
- content-selection closes (picking a session or a panel item) leave focus on
  the composer, which those paths already move it to.

Browser probes that drive real key events are the only coverage that sees this:
a computed-style or `tabIndex` assertion cannot observe the browser refusing or
stranding a `focus()` call, and a static source assertion cannot observe a path
the probes never take. Keep both halves when adding a case.

## Themes and skins

Theme and skin work should use the existing variable system. `THEMES.md` points
to the core palette variables in `static/style.css`; skin comments in the CSS
show the expected pattern for full palette rewrites and accent-only changes.

Current implementation has two appearance axes, sourced from `static/boot.js`:
`theme` is only `light`, `dark`, or `system` and resolves to the `.dark` class
for dark mode; `skin` is a separate axis applied with `data-skin` and currently
includes `default`, `ares`, `mono`, `slate`, `poseidon`, `sisyphus`,
`charizard`, `sienna`, `catppuccin`, `nous`, and `geist-contrast` / Geist Contrast. `slate` is both an active skin
and a legacy theme-name migration target; `solarized`, `monokai`, `nord`, and
`oled` are legacy theme names mapped to current theme/skin pairs. Do not follow
stale `data-theme`-only guidance without first proving the current
`static/boot.js`, `static/index.html`, and `static/style.css` contracts still
support it.

Do not hardcode new colors, radii, shadows, or typography values into isolated
components when a token or existing variable can carry the intent. If a token is
missing, explain why a new one is needed.

## Evidence expected for UI changes

For any interface or interaction change:

- include before/after images or a short video,
- mention the tested viewport sizes and responsive states,
- reference the affected visual inventory or design source when applicable,
- add or update tests for behavior, state persistence, or regression-prone DOM
  structure where practical,
- keep stable class or data hooks when they help future visual regression tests.

## Do / don't summary

Do:

- keep the conversation primary,
- collapse noisy internals by default when settled,
- make debugging details accessible without making them visually dominant,
- use existing tokens, variables, and component patterns,
- protect action-required states such as errors and approvals.

Don't:

- make every tool call look like a separate chat message,
- add decorative color or motion without a user-facing reason,
- introduce a frontend framework, bundler, or build step for ordinary UI work,
- hide important recovery, error, or approval state,
- treat proposal mockups as shipped behavior without code/test evidence.
