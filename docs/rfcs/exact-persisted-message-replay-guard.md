# Exact persisted-message replay guard

- **Status:** Proposed
- **Author:** @stefanpieter
- **Created:** 2026-07-27

## Problem

A WebUI display transcript can receive the same already-persisted assistant rows again during reconciliation. When those rows are replayed on successive turns, the sidecar grows approximately exponentially. This was observed in three sessions, including one with 591,595 rows from which a conservative repair retained 1,796 legitimate rows. The repeated rows carried the same stable message `id`, fractional timestamp, and complete payload.

The resulting sidecars and terminal `done` journals reached hundreds of megabytes to more than one gigabyte. Session loads, draft saves, stream-status reconstruction, and the watchdog then blocked on JSON I/O.

## Decision

`Session.save()` is the final persistence boundary and MUST remove from its persisted snapshot only exact duplicate message dictionaries that carry both forms of stable event identity evidence: an exact built-in scalar `id` and an exact built-in scalar `timestamp` (falling back to `_ts` only when `timestamp` is absent or blank). Supported scalar types are `str`, `int`, and finite `float`; strings must be nonblank. Booleans, subclasses, containers, and non-finite numbers are not identity evidence, and scalar types remain distinct.

Exactness is defined by a strict canonical-JSON fingerprint (`allow_nan=False`) and complete dictionary equality inside a type-tagged `(id, timestamp)` bucket. The fingerprint keeps many enriched variants of one stable event linear while the equality check makes hash collisions fail closed. Rows with the same `id` but different timestamps, metadata, content, or scalar identity types remain distinct. If either the `id` or timestamp evidence is invalid, blank, whitespace-only, or absent, the row remains untouched even when its role/content match; repeated identical user or assistant text can be legitimate.

The first occurrence is retained and ordering of every retained row is preserved. `Session.save()` does not rebind or mutate the live `messages` list: it deep-snapshots and guards the rows locally, then uses that one guarded value for payload serialization, persisted `message_count`, shrink comparison, backup construction, and the sidebar-index entry. Nested dict/list values are detached too, so a retained row mutation after the scan cannot change the bytes authorized by an earlier deletion decision. This preserves appends and mutations that arrive through an existing list alias while a save is scanning; a later serialized save can persist them. Sidecar replacement and publication of its matching sidebar-index projection are one ordered operation under the existing reentrant index-writer lock, so an older overlapping save cannot publish its frozen index entry after a newer sidecar/index pair. A warning records the number of replay rows omitted from the persisted snapshot.

Typed steer replay copies are a narrow exception to the stable-identity rule: collapse them only when they share the complete, non-null `session_id:steer_id` composite identity. `steer_id` is unique only within its session, so a bare `steer_id`, timestamp, or normalized text must never be used as the steer identity. Apply this guard after the stable-message guard when preparing shrink backups and when normalizing live/backup recovery candidates, so cleanup survives restart. Rows without a shared composite identity remain untouched, including rows missing either half of the pair.

An unsupported top-level `messages` container (for example a dict or string) is preserved on load but rejected by `Session.save()` before any sidecar or index replacement; it is never normalized into an empty transcript. Recovery compares live and backup **guarded** transcript counts. A stale backup whose only excess is exact replay rows is therefore a no-op, while a backup with genuinely unique excess is atomically restored from the guarded payload with a matching `message_count`. Failure while guarding either valid parsed recovery candidate is an explicit non-restoring `replay_guard_failed` result; it must never be converted to an unreadable `-1` count that lets a smaller stale backup replace a larger live transcript. When the existing shrink-backup safeguard runs, the sidecar snapshot's exact stable replay rows and identified steer replay rows are removed before its normal atomic `.bak` replacement. Recovery applies the same two guards when comparing candidates. This guard performs no additional post-save rewrite of `.bak`; outside that pre-existing shrink behavior, a backup remains byte-for-byte untouched, avoiding a new check-then-replace race with another writer.

## Compatibility

- No user-visible unique message is removed.
- Repeated non-steer rows lacking stable identity are preserved; steer rows without a shared `session_id:steer_id` composite identity are also preserved.
- Existing corrupted sessions require a one-time lossless repair; the guard prevents recurrence on later saves.
- The guard is intentionally at the shared save boundary so every mutation path receives the same protection.

## Verification

A regression test must prove that:

1. separated exact copies with the same nonblank `id` and timestamp collapse;
2. same-id rows with different timestamps or metadata survive;
3. identical rows without both forms of stable identity survive;
4. the persisted `message_count` matches the guarded message array;
5. the sidebar index describes the same guarded transcript snapshot;
6. a pre-existing backup remains byte-for-byte unchanged;
7. malformed identities never authorize deletion and scalar identity types remain separate;
8. an alias append that races the guard remains attached in memory and is persisted by a later save;
9. nested retained-row mutations after the guard cannot alter the current save's scan-time bytes;
10. dict/string top-level `messages` containers cannot be erased by a metadata save;
11. manual and startup recovery ignore duplicate-only backup excess while restoring unique excess from a guarded, count-matched payload;
12. overlapping saves cannot leave a newer sidecar paired with an older sidebar-index projection;
13. a replay-guard failure leaves live bytes unchanged and cannot authorize restoration of a smaller stale backup; and
14. backup preparation and recovery-candidate normalization use the same narrow steer replay guard without removing ambiguous rows.
