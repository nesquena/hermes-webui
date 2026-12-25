# Session list profile filter contract

Current contract for the sidebar's profile filter: the tabs that list one
profile's sessions, or every profile's, next to the WebUI/CLI source tabs.
Start here before changing `_sessionProfileFilter` in `static/sessions.js`, the
`sessions_profile` / `profile_counts` fields of `/api/sessions`, or the old
"show sessions from other profiles" toggle it replaces.

## Behaviour

- When other profiles have sessions, the sidebar shows one tab per profile
  plus **All**, each with a count. The window's own profile comes first and is
  selected by default. The other profiles follow alphabetically, then All.
- Choosing a profile tab lists that profile's sessions (WebUI and CLI, through
  the source tabs). **All** lists every profile's sessions with their profile
  badge.
- Opening a row from another profile switches only this window to that profile
  (see `per-window-profile.md`); other windows are not affected.
- In isolated-profile mode, or when there is only one profile with sessions,
  no tabs are shown.

## State

| Layer | Owner | Meaning |
|---|---|---|
| `?sessions_profile=all\|<profile>` in the window URL | `static/sessions.js` | The selected tab. Absent means the window's own profile. |
| `_sessionProfileFilter` | `static/sessions.js` | The in-memory copy, read from the URL at boot and written back with `history.replaceState` on every change and render. |
| `_showAllProfiles` | `static/sessions.js` | Derived: true when rows may belong to another profile (All, or a profile other than the window's). Archive, hide and batch requests add the `all_profiles` + `profile` owner claim when it is set, as before. |

The filter is **per window**. It is not stored in `localStorage` and no
storage event syncs it, so two windows can show different filters, and
reloading keeps each one. It is distinct from the window's acting profile
(`?profile=`, `X-Hermes-Profile`). In-app navigation to `/session/<id>` keeps
it, because session URLs are built from the current URL's parameters, so a
link such as `/session/<id>?sessions_profile=all` opens already filtered.

Migration: the old shared `hermes-show-all-profiles` key is read once at boot.
If it was on and the URL does not choose a filter, that window starts on All.
The key is then removed and never written again.

## Server

`GET /api/sessions?all_profiles=1&sessions_profile=<profile>` lists one
profile's sessions from the aggregate:

- The narrowing runs at the profile-scope stage, **before** the profile-blind
  messaging dedupe (#1611), exactly like the default active-profile scope. The
  WebUI/CLI and archived counts therefore describe that profile.
- `profile_counts` (`{profile group: count}`) is returned with every aggregate
  response (`all_profiles=1`, with or without `sessions_profile`). Each profile
  is counted through the same steps as its own narrowed list: non-archived
  rows, messaging dedupe, CLI cap, visible and hidden filters, then the
  requested source bucket. A tab's count therefore matches what selecting it
  shows. Renamed-root aliases are folded into `default`, as in
  `sidebar_profile_group`.
- A malformed or unknown `sessions_profile` is rejected with `400` instead of
  listing every profile. Without `all_profiles=1`, or in isolated-profile
  mode, the parameter is ignored.
- `sessions_profile` is part of the session-list cache key.

The default view (the window's own profile) uses the plain active-profile list
until a response reports `other_profile_count > 0`. After that, the window
requests `all_profiles=1&sessions_profile=<own profile>`, so the list is
unchanged but the tabs get their counts.

## Tests

`tests/test_session_profile_filter.py` covers server narrowing, counts that
match the narrowed lists, the cache key, the fail-closed parameter parsing,
the live endpoint, and the client side via Node: links that open filtered,
tab rendering and order, URL-only state, the default-view fetch, hidden tabs,
the migration of the old key, and session URLs keeping the parameter.
