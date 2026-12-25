# Hermes Web UI — Themes

Hermes Web UI splits **appearance** into two independent pickers:

- **Theme** — the mode: `System`, `Dark`, or `Light`. Drives the background,
  text, surface, and chrome colors.
- **Skin** — the accent palette: built-in skins ship as named keys. Drives only
  the `--accent` family (active states, links, focus rings, primary actions).

You pick one of each and they combine, so the look adapts to your environment
without losing your favorite accent — pure CSS, no Python changes needed.

---

## Switching Appearance

**Settings panel:** Click the gear icon → **Appearance**. The **Theme** card
toggles Light/Dark/System; the **Skin** grid offers the built-in accent palettes.
Preview is instant — the UI updates as you click.

**Slash command:** Type `/theme <name>` in the composer. The command accepts
both theme names (`system`, `dark`, `light`) and skin names (`default`, `ares`,
`mono`, `slate`, `poseidon`, `sisyphus`, `charizard`, `sienna`,
`catppuccin`, `nous`, `geist-contrast`, `zeus`). It updates the matching axis and leaves the other one
alone.

**Persistence:** Both choices are stored in `localStorage` for flicker-free
loading, and saved server-side via `POST /api/settings` (under `theme` and
`skin` keys in `settings.json`).

---

## Built-in Themes

| Theme | Description |
|-------|-------------|
| **System** (default) | Follows the OS `prefers-color-scheme` preference and updates live. |
| **Dark** | Deep dark surfaces, low-glare for long sessions. |
| **Light** | Bright surfaces with dark text, high contrast for daylight environments. |

The theme is applied as a class on `<html>`: `.dark` is present for dark mode,
absent for light. System mode tracks the OS preference at runtime.

---

## Built-in Skins

| Skin | Description |
|------|-------------|
| **Default** | The original Hermes gold accent. Warm and understated. |
| **Ares** | Fiery red. High-energy and assertive. |
| **Mono** | Neutral gray. Distraction-free, for deep focus. |
| **Slate** | Slate blue-gray. Subtle and grown-up. |
| **Poseidon** | Ocean blue. Calm and focused for long sessions. |
| **Sisyphus** | Vivid purple. Distinctive without being loud. |
| **Charizard** | Warm orange. Energetic and easy on the eyes. |
| **Sienna** | Warm clay and sand earth palette. Soft and natural. |
| **Catppuccin** | Catppuccin Latte/Mocha palette with Mauve accent. |
| **Nous** | Steel-blue accent with dashed technical surfaces. |
| **Geist Contrast** (`geist-contrast`) | Geist-inspired monochrome surfaces with a restrained dark-mode `#FFF175` accent. |
| **Zeus** | OLED-near-black dark surfaces that keep the default gold accent. Dark-focused; falls back to the default light palette in light mode. |
| **Graphite** | Neutral workbench grays. |
| **GitHub** | Graphite surfaces with blue and green accents. |
| **Codex** | Muted green accent on terminal-style surfaces. |
| **Terracotta** | Warm clay accent on cream or near-black IDE surfaces. |
| **Hepburn** | Magenta-rose palette. |
| **Neon** | Purple and cyan cyberpunk palette. Dark-first. |
| **Neon Soft** (`neon-soft`) | Neon's palette on lighter dark-mode surfaces. |
| **Neon Paint** (`neon-paint`) | Hot pink, electric cyan and warm amber on deep purple-gray. |
| **Verdigris** | Emerald and bronze dashboard palette. Dark-only. |

Each skin defines paired light + dark variants so it reads cleanly on either
theme. The skin is applied as `data-skin="<name>"` on `<html>` (the default
skin clears the attribute).

---

## Creating a Custom Skin

A skin is a small CSS block that overrides the accent variables for both the
light and dark variants:

```css
/* Light variant */
:root[data-skin="my-skin"] {
  --accent:           #2E7D32;                   /* Active states, links, primary buttons */
  --accent-hover:     #1B5E20;                   /* Hover */
  --accent-bg:        rgba(46,125,50,0.08);      /* Soft tinted backgrounds */
  --accent-bg-strong: rgba(46,125,50,0.15);      /* Highlighted backgrounds */
  --accent-text:      #1B5E20;                   /* Text on accent bg */
}

/* Dark variant — usually lighter or more saturated for contrast */
:root.dark[data-skin="my-skin"] {
  --accent:           #66BB6A;
  --accent-hover:     #43A047;
  --accent-bg:        rgba(102,187,106,0.08);
  --accent-bg-strong: rgba(102,187,106,0.15);
  --accent-text:      #66BB6A;
}
```

Two ways to ship it:

1. **In the repo (built-in):** add the block to `static/style.css` and register
   the skin name in the four lists described in
   [Contributing a Skin](#contributing-a-skin), then open a PR.

2. **Self-hosted (no fork):** use the WebUI extensions surface — see
   `docs/EXTENSIONS.md`. Drop your CSS in `HERMES_WEBUI_EXTENSION_DIR` and
   declare it in `HERMES_WEBUI_EXTENSION_STYLESHEET_URLS`. No code changes
   needed; the skin attribute can be set from your own JS.

   Extensions that register a skin through `window.registerHermesSkin()` may
   also set `scheme: "light"` or `scheme: "dark"` for light-only or dark-only
   skins. The saved Theme preference stays unchanged, but WebUI applies the
   matching effective base class while that skin is selected so System/Light or
   System/Dark does not mix incompatible base tokens into the skin.

### Tips

- **Test both themes.** A skin that pops on Dark can be illegible on Light.
  Always check `:root[data-skin]` (light) *and* `:root.dark[data-skin]` (dark).
- **Pick contrasting `--accent-text` on `--accent-bg`.** The strong variant
  appears behind small labels and chips; weak contrast there reads as blur.
- **The logo gradient uses `--accent` automatically**, so it adapts to your
  skin without any extra work.
- **The server only keeps skin names it knows.** `settings.json` stores a skin
  only if its name is in `_SETTINGS_SKIN_VALUES` (`api/config.py`). Any other
  name is replaced by the theme's fallback skin when settings are saved or
  loaded: `default`, or the mapped skin when a legacy theme name is migrated
  (for example `solarized` becomes `dark` with `poseidon`).

---

## Creating a Custom Theme

A full custom *theme* (a different overall mood, not just an accent change) is
a larger task than a skin: it has to redefine the core palette variables
(`--bg`, `--surface`, `--text`, `--border`, `--code-bg`, and friends) for one
or both modes. The contract is defined in the top `:root` and `:root.dark`
blocks of `static/style.css` — start there.

Most of the time, a custom **skin** is what you actually want. Reach for a
custom theme only when the existing Light/Dark modes don't fit (for example,
a high-contrast accessibility theme or an OLED black variant).

---

## Font Size

Right under Theme/Skin in **Settings → Appearance**: `Small`, `Default`,
`Large`. Applied as `data-font-size` on `<html>` and scales the WebUI's root
font size. Persists alongside theme and skin.

---

## Typography Tokens

The three font tokens are declared in `static/style.css`:

- `--font-ui`: user interface chrome, controls, composer chrome, labels, and
  ordinary non-code UI text
- `--font-conversation`: user/assistant message prose
- `--font-mono`: code, tool details, logs, identifiers, and terminal text

By default:

```css
--font-conversation: var(--font-ui);
--font-mono: ui-monospace,"SFMono-Regular","SF Mono",Menlo,Consolas,"Liberation Mono",monospace;
```

For CSS-based custom skins and extension stylesheets/scripts, override the three
font tokens directly (`--font-ui`, `--font-conversation`, `--font-mono`) on the
skin root (`:root[data-skin="..."]`), including any mode-specific variant.
`window.registerHermesSkin()` currently accepts only the documented design-token
allowlist (no `--font-*` tokens), so custom font families should be supplied via
CSS rather than skin registration.

Leaving `--font-conversation` untouched keeps prose coupled to `--font-ui`;
override it only when a different reading face is explicitly required. Avoid
hard-coded selector-level font declarations when one of these tokens already
expresses the intent.

---

## How It Works Internally

1. **Theme:** `document.documentElement.classList.toggle('dark', isDark)` —
   light mode removes the class. System mode tracks
   `matchMedia('(prefers-color-scheme: dark)')`. Extension-registered skins
   may declare a light/dark `scheme`; when selected, that scheme controls the
   effective `.dark` class without rewriting the saved Theme preference.
2. **Skin:** `document.documentElement.dataset.skin = name` (or remove the
   attribute for `default`).
3. **Font size:** `document.documentElement.dataset.fontSize = size` (or
   remove for `default`).
4. **No flash on load:** a tiny inline `<script>` in `<head>` reads
   `localStorage` before the stylesheet does, so the right look is applied
   before paint.
5. **Server sync:** preferences are saved via `POST /api/settings` and
   rehydrated on boot via `GET /api/settings`.

---

## Contributing a Skin

Skins are the easiest extension point: a CSS block plus one line in each of
four lists. To contribute one upstream:

1. Add your `:root[data-skin="name"]` and `:root.dark[data-skin="name"]`
   blocks to `static/style.css`.
2. Register the skin name in all four lists, which must stay identical:
   - `_SKINS` in `static/boot.js`, which feeds the Settings skin picker and the
     `/theme` command;
   - the pre-paint `skins={...}` map in the inline script of
     `static/index.html`;
   - the same map in `static/share.html`;
   - `_SETTINGS_SKIN_VALUES` in `api/config.py`, the server's allowlist. A
     name missing here looks saved in the browser, then comes back from the
     server as the theme's fallback skin (normally `default`).

   `tests/test_issue9694_skin_allowlist_parity.py` fails when the lists drift
   apart.
3. Test on desktop and mobile across both Light and Dark themes.
4. Open a PR.

For a custom *theme* (overriding the base palette), prefer opening an issue
first to discuss scope, since it touches many selectors.
