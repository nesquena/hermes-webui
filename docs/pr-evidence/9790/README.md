# PR #9790: controlled real-browser comparison

This is an isolated real-WebUI Chromium run with a disposable imported transcript,
actual CSS, browser layout, scroll positions, and the production scroll functions.
Neither geometry APIs nor scroll writes are mocked. The baseline serves
`static/ui.js` from `17be6646e^`; the candidate serves the branch's current file.
All other assets are identical. Auto-follow is off and transcript virtualization
is off in both versions.

## Scope and limitations

The trigger is **controlled stale-anchor injection**, not a replay of a private
user session: capture the real first viewport anchor, move the reader to the
middle of the transcript, and reuse the obsolete anchor identity/offset. Its
captured container height is refreshed from the real layout to isolate the
new top-landing guard from the older mobile content-growth veto. This proves
the resulting stale-anchor write is refused in an actual browser; it does not
establish how frequently a live activity-scene remount creates that snapshot.

Mobile means Chromium's coarse-pointer/touch emulation at 390px, not physical
Android or iOS Safari. Native anchoring computes to `none` on desktop/narrow
and `auto` on mobile. The separate above-viewport growth control increases a
real laid-out row by 120px, runs the production snapshot restore, then requires
the reader's reference row to stay within 3px after animation frames. It is not
an inference/SSE test. No live profile or production service was used.

## Results

| Viewport | Before: stale restore | After: stale restore | Growth control |
|---|---|---|---|
| Desktop 1440×1000 | 11371 → 0 | 11371 → 11371 | Reference row unchanged, both versions |
| Narrow 390×844 | 17343 → 0 | 17343 → 17343 | Reference row unchanged, both versions |
| Touch/mobile 390×844 | 16280 → 0 | 16280 → 16280 | Reference row unchanged, both versions |

Full measured geometry, browser UA, source hashes and outcomes: [results.json](results.json).
The source hashes bind runtime JavaScript; the candidate commit field identifies
the production code revision before the test-only additions were committed.

## Before/after images

| Viewport | Pre-fix result | Candidate result |
|---|---|---|
| Desktop | ![Desktop before](desktop-before.png) | ![Desktop after](desktop-after.png) |
| Narrow | ![Narrow before](narrow-before.png) | ![Narrow after](narrow-after.png) |
| Touch/mobile | ![Mobile before](mobile-before.png) | ![Mobile after](mobile-after.png) |

## Reproduce

With the same optional Playwright setup used by the other `tests/browser_*.py`
gates (`python -m playwright install chromium`), use the supported repository
virtualenv:

```sh
.venv/bin/python tests/browser_top_slam_guard.py \
  --baseline-ref '17be6646e^' --artifacts /path/to/disposable-artifacts
```

The gate starts/stops its own server, sanitizes the child environment through
`browser_child_env`, and writes screenshots plus `results.json`. It pins
`check_for_updates: false` in the disposable settings and fails the run if any
`/api/updates/check` request fires, so the boot-time update check can never run
`git fetch` against the checkout's refs. It requires
local Git history containing the baseline commit. It performs no inference.

The Node coverage is complementary: it executes both production scroll-write
sites for top-landing and legitimate realigns. Removing only the viewport-anchor
guard in an isolated source copy makes the four desktop/narrow/Android/iOS
repository assertions fail (4 failed, 4 passed); the candidate passes all 41
focused scroll regressions. Node UA mocks are not browser/device evidence.
