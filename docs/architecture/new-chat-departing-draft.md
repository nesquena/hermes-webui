# New Chat departing-composer draft contract

This document records the runtime contract for **what New Chat does with the
composer of the chat it is leaving** (`newSession()` in `static/sessions.js`).
It describes shipped behavior and changes no runtime behavior. It was added
because the #9552 review flagged the behavior as undocumented: the save now runs
on a path that never persisted drafts before, and its steer exception is not
obvious from the call site.

Start here before changing draft autosave, the New Chat button path, or
uncertain-steer draft recovery.

## Why New Chat saves the departing composer

The draft autosave debounce (`_draftSaveTimer`) is a single global handle, not
one per session. Before #9552, New Chat replaced `S.session` without saving the
outgoing composer, so a draft typed in the last ~400 ms before the click was
lost: the first keystroke in the new chat cancelled the pending timer through
that shared handle. `loadSession()` (sidebar switch) already persisted the
outgoing composer immediately; New Chat now mirrors it.

## What is saved

Captured before `S.session` is replaced, then POSTed through
`_saveComposerDraftNow()`:

- the composer text (`#msg`) exactly as typed, empty included;
- the staged attachment list (`S.pendingFiles`) as a copy;
- the goal-continuation token, only when
  `_peekRestoredGoalContinuationDraft()` reports one whose text still matches
  the composer. A token that belongs to different text is not carried over.

The save is awaited before the new session is created, so the departing draft
cannot be clobbered by the new chat's own autosave.

## The steer exception

A Gateway steer whose outcome is unknown (`gateway_steer_uncertain`, or a
network failure with no HTTP reply) may already own the departing payload: the
submit path cleared the composer, and the steer response path is responsible for
persisting or retiring the owned draft offscreen. Re-saving in that state would
either write the empty post-submit snapshot over a newer saved draft or bump the
draft revision that the retire path identifies its draft by.

`_steerOwnsDepartingDraft(sid, text, files)` (static/commands.js) therefore
reports whether the departing save must be skipped. It skips only for:

- the exact retiring payload (text **and** files, at the same revision), or
- an owned payload that is recorded as durably saved
  (`owned.saved !== false`) and still matches the composer, or
- an unsettled steer whose composer is still empty (the cleared snapshot).

The durability requirement matters: the uncertain-steer restore path now awaits
`_steerPersistDraftForOwner()` and records `saved` on the owned entry. Ownership
alone is not proof of persistence, so an owned payload that never reached the
draft store is saved normally by New Chat instead of being skipped.

Any other visible text is newer user input and is saved normally.

## When the save fails

A rejected draft POST must not block the new chat. The failure is routed through
`_handleComposerDraftPostFailure()` for its usual retry/notice behavior and the
session is still created. There is no client-side queue of failed departing
saves: the new chat opens regardless.
