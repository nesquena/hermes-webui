# Per-window profile contract

Current contract for how a request picks its profile when several browser
windows or tabs use different profiles at once. Start here before changing
`api/window_profile.py`, `static/window_profile.js`, the `hermes_profile`
cookie, or the profile switch paths in the browser.

## Problem

The `hermes_profile` cookie (#798) is scoped to the host, so every window and
tab shares it. Switching profile in one window (or opening a session owned by
another profile, which auto-switches) re-scoped every other open window. Their
next profile-scoped call failed with `409 session_profile_mismatch` ("Session
belongs to a different profile"), while their profile chip still showed the old
profile.

## State layers

| Layer | Owner | Meaning |
|---|---|---|
| `window.name` = `hermes-profile:<name>` | `static/window_profile.js` | The profile pinned by this browsing context. Survives reloads and in-tab navigation; not shared with other tabs; each iframe has its own. |
| `hermes_profile` cookie | `/api/profile/switch` | The last used profile. Only the default for a window that has no pin yet. |
| Request thread-local | `api.profiles.set_request_profile()` | The profile this request runs as. |

A window pins its profile when boot resolves the active profile, on an explicit
switch (`switchToProfile`), and on the session-load auto-switch. It only replaces
a `window.name` it owns or an empty one.

## Transport

- `fetch()` to the same origin sends the `X-Hermes-Profile` header. Any method.
  `sendBeacon()` cannot set headers, so a pinned window sends beacons as a
  keepalive `fetch()` instead.
- `EventSource` and browser-loaded URLs (media, workspace file previews and
  downloads, the JSON export link) cannot send headers; they
  carry `window_profile=<name>` in the query string. The server reads the query
  parameter on `GET`/`HEAD` only. Writes never read it, so a cross-site form or
  link cannot pick the profile a write runs as.
- Cross-origin requests never get the header or parameter.

## Server rules (fail closed)

The window profile is applied in `do_GET` and `_handle_write` after
`check_auth` succeeded, and before the route runs:

1. No header or parameter: the cookie profile is used (unchanged behaviour).
2. Isolated-profile deployments ignore the value: the process serves one profile.
3. If the auth state cannot be read: `403 window_profile_forbidden`.
4. Auth enabled and no verified session (only public routes get this far): the
   value is dropped, so a public route never runs as a caller-chosen profile
   and an unauthenticated client cannot probe which profiles exist.
5. A malformed or unknown name: `400 window_profile_invalid`. There is no
   fallback to the cookie profile.
6. A trusted-auth session bound to a profile (`bound_profile`) that differs:
   `403 window_profile_forbidden`, and the request profile is reset to the bound
   one.
7. Otherwise the request runs as the window profile.

When the browser gets `400 window_profile_invalid` (the pinned profile was
deleted in another window), it clears the pin and reloads once, so the window
falls back to the last used profile.

## New windows

A window with no pin is served the cookie profile, i.e. the last used one, and
pins it at boot. Boot still restores the last opened chat (shared
`localStorage`), and opening a chat owned by another profile auto-switches that
window, as before.

## Tests

`tests/test_window_profile.py` covers the request parsing, every rule above,
the `409 session_profile_mismatch` regression with two windows on one cookie
jar, and the client wrapper.
