"""Regression coverage for #7399 re-review (2026-12-06T22:29:59Z).

Provider configuration changes must RETIRE the live-model requests and the
live-model catalog that belong to the previous provider configuration.

Defect on the reviewed head (`a5e6798e6`): `_fetchLiveModels()` coalesces live
requests by `profile::provider` only, and the shared producer writes
`_liveModelCache[cacheKey]` before any generation check. `_refreshModelDropdowns
AfterProviderChange()` clears the hydration slot but never retires those live
requests, so after a provider change:

1. the fresh caller JOINS the still-pending request from the old configuration
   (one live request instead of two), then
2. the old response fills `_liveModelCache` and is added to the select, and
3. the old response's `finally` can drop a NEWER pending owner.

Current master made two requests and applied only the new catalog (it discarded
a superseded response before caching), so this is a regression introduced by the
in-flight coalescing this PR added.

The tests execute the real `_fetchLiveModels()` (plus the real state declarations
and the real `_refreshModelDropdownsAfterProviderChange()` provider-change
helper, extracted from `static/ui.js` / `static/panels.js`) under node with a
controlled catalog transport: `fetch` returns a deferred per request, so the
harness decides exactly when the old and the new response land.

Contract under test:
- a retired response must not fill the cache, must not update the select, and
  must not clear a newer pending owner;
- same-generation coalescing is preserved (two callers share one request);
- the ordinary fetch (no provider change) still caches and applies;
- profile isolation is preserved (a caller armed for another profile never
  applies models to the active profile's select).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from tests.js_source_extract import extract_function

ROOT = Path(__file__).resolve().parents[1]
UI_SRC = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
PANELS_SRC = (ROOT / "static" / "panels.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(
    NODE is None,
    reason="node is required to execute the live-model retirement harness",
)

_STATE_START = "const _liveModelCache={};"
_STATE_END = "const _liveModelInFlight=new Map();"


def _state_block() -> str:
    """The three live-cache state declarations, exactly as shipped."""
    start = UI_SRC.index(_STATE_START)
    end = UI_SRC.index(_STATE_END, start) + len(_STATE_END)
    return UI_SRC[start:end]


def _retire_block() -> str:
    """`_retireLiveModelRequests` when the head has it (empty before the fix)."""
    if "function _retireLiveModelRequests(" not in UI_SRC:
        return ""
    return extract_function(UI_SRC, "_retireLiveModelRequests")


def _block() -> str:
    parts = [
        _state_block(),
        extract_function(UI_SRC, "_fetchLiveModels", prefix="async function"),
        _retire_block(),
        # Window export of the retirement hook, when present. The provider-change
        # helper in panels.js reaches it through `window`.
        (
            "if(typeof window!=='undefined'&&typeof _retireLiveModelRequests==='function')"
            " window._retireLiveModelRequests=_retireLiveModelRequests;"
        ),
        # Probe defined INSIDE the eval scope so the const declarations above
        # stay reachable (eval-scoped `const` is invisible to the driver).
        (
            ";globalThis.__liveProbe=()=>({cache:Object.assign({},_liveModelCache),"
            "inFlight:Array.from(_liveModelInFlight.keys()),"
            "pending:Array.from(_liveModelFetchPending)});"
        ),
    ]
    return "\n".join(parts)


def _panels_block() -> str:
    return extract_function(
        PANELS_SRC, "_refreshModelDropdownsAfterProviderChange"
    )


_DRIVER = r"""
const fs = require('fs');
const scenario = JSON.parse(process.argv[2] || '{}');
const blockSource = fs.readFileSync(process.argv[3], 'utf8');
const panelsSource = fs.readFileSync(process.argv[4], 'utf8');

function makeDeferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

async function drain() {
  for (let i = 0; i < 25; i++) await new Promise((r) => setImmediate(r));
}

async function runScenario() {
  // node prints console.debug to stdout, which would corrupt the JSON trace.
  console.debug = (...parts) => process.stderr.write(parts.map(String).join(' ') + '\n');
  globalThis.window = globalThis;
  globalThis.S = { activeProfile: 'alpha' };
  globalThis.document = { baseURI: 'http://hermes.test/' };
  globalThis.location = { href: 'http://hermes.test/' };

  // Controlled catalog transport: one deferred per /api/models/live request.
  const requests = [];
  globalThis.fetch = (href) => {
    const defer = makeDeferred();
    const url = new URL(href);
    requests.push({
      provider: url.searchParams.get('provider'),
      defer,
    });
    return defer.promise;
  };

  // Sink stub: records what the decision actually hands to the select.
  const applied = [];
  var _addLiveModelsToSelect = (provider, models, sel) => {
    applied.push({ provider: provider, models: models.slice() });
    return models.length;
  };
  var _redirectIfUnauth = () => false;
  var syncModelChip = () => {};
  // The dropdown-request generation the caller owns (ui.js declares it next to
  // populateModelDropdown; the harness plays the caller and bumps it exactly as
  // the provider refresh path does).
  var _modelDropdownRequestSeq = 0;

  // Provider-change helper seams (panels.js touches these through `window`).
  let hydrationClears = 0;
  let refreshStarts = 0;
  let slashInvalidations = 0;
  window._trackModelCatalogHydration = () => { hydrationClears++; window._modelDropdownReady = null; };
  window._modelDropdownReady = null;
  window._ensureModelDropdownReady = () => { refreshStarts++; return Promise.resolve(); };
  window._invalidateSlashModelCache = () => { slashInvalidations++; };

  eval(blockSource);
  eval(panelsSource);

  const probe = () => window.__liveProbe();

  const trace = [];
  const snap = (label) => {
    trace.push({
      label: label,
      requests: requests.length,
      missing: missingSettles.slice(),
      applied: applied.map((a) => ({ provider: a.provider, models: a.models.slice() })),
      cache: probe().cache,
      inFlight: probe().inFlight,
      pending: probe().pending,
      hydrationClears: hydrationClears,
      refreshStarts: refreshStarts,
      slashInvalidations: slashInvalidations,
    });
  };

  const waits = [];
  const startLive = (op) => {
    _modelDropdownRequestSeq = op.requestSeq;
    globalThis.S.activeProfile = op.activeProfile || 'alpha';
    waits.push(_fetchLiveModels(op.provider, {}, op.requestSeq, op.requestedProfile));
  };
  const missingSettles = [];
  const settle = async (index, models) => {
    if (!requests[index]) {
      // Pre-fix head: the replacement joined the retired request, so this
      // transport slot never existed. Record it instead of crashing so the
      // assertions can name the defect.
      missingSettles.push(index);
      await drain();
      return;
    }
    requests[index].defer.resolve({
      ok: true,
      json: async () => ({ models: models }),
    });
    await drain();
  };

  for (const op of scenario.ops) {
    if (op.op === 'live') {
      startLive(op);
      await drain();
    } else if (op.op === 'refresh') {
      _refreshModelDropdownsAfterProviderChange();
      await drain();
    } else if (op.op === 'settle') {
      await settle(op.request, op.models);
    } else if (op.op === 'await') {
      await waits[op.wait];
      await drain();
    } else if (op.op === 'snap') {
      snap(op.label);
    } else {
      throw new Error('unknown op ' + op.op);
    }
  }
  await Promise.all(waits.map((p) => p.catch(() => null)));
  await drain();
  process.stdout.write(JSON.stringify(trace));
}

runScenario().catch((error) => {
  process.stderr.write(String((error && error.stack) || error));
  process.exit(1);
});
"""


@pytest.fixture(scope="module")
def driver_path(tmp_path_factory):
    path = tmp_path_factory.mktemp("issue7399-retirement-driver") / "driver.js"
    path.write_text(_DRIVER, encoding="utf-8")
    return str(path)


def _run(driver_path, ops):
    block = _block()
    panels = _panels_block()
    tmpdir = Path(tempfile.mkdtemp(prefix="issue7399-"))
    block_path = tmpdir / "ui_block.js"
    panels_path = tmpdir / "panels_block.js"
    block_path.write_text(block, encoding="utf-8")
    panels_path.write_text(panels, encoding="utf-8")
    try:
        process = subprocess.run(
            [
                NODE,
                driver_path,
                json.dumps({"ops": ops}),
                str(block_path),
                str(panels_path),
            ],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if process.returncode != 0:
        raise RuntimeError(process.stderr.strip() or process.stdout.strip())
    return {entry["label"]: entry for entry in json.loads(process.stdout)}


def test_provider_change_retires_the_pending_live_request(driver_path):
    """Defect A: the replacement must not join the retired request, and the
    retired response must neither fill the cache nor reach the select."""
    trace = _run(
        driver_path,
        [
            {"op": "live", "provider": "omni", "requestSeq": 1, "requestedProfile": "alpha"},
            {"op": "snap", "label": "pending"},
            {"op": "refresh"},
            {"op": "live", "provider": "omni", "requestSeq": 2, "requestedProfile": "alpha"},
            {"op": "snap", "label": "replacement-started"},
            {"op": "settle", "request": 0, "models": ["omni:old-a", "omni:old-b"]},
            {"op": "snap", "label": "old-landed"},
            {"op": "settle", "request": 1, "models": ["omni:new-a"]},
            {"op": "snap", "label": "new-landed"},
        ],
    )

    assert trace["pending"]["requests"] == 1
    # The provider refresh reaches the retirement hook (hydrated slot cleared,
    # live requests retired).
    assert trace["replacement-started"]["hydrationClears"] >= 1

    # A replacement caller must start a NEW request instead of joining the
    # retired one: master made two requests.
    assert trace["replacement-started"]["requests"] == 2, (
        "the caller after the provider change joined the retired live request "
        f"(requests={trace['replacement-started']['requests']})"
    )

    # The retired (old) response must not be cached, applied, or marked pending.
    old_landed = trace["old-landed"]
    assert "alpha::omni" not in old_landed["cache"], (
        f"the retired live catalog filled the cache: {old_landed['cache']}"
    )
    assert old_landed["applied"] == [], (
        f"the retired live catalog reached the select: {old_landed['applied']}"
    )

    # The replacement's catalog is the one that wins.
    new_landed = trace["new-landed"]
    assert new_landed["cache"] == {"alpha::omni": ["omni:new-a"]}
    assert new_landed["applied"] == [{"provider": "omni", "models": ["omni:new-a"]}]


def test_late_retired_response_does_not_clear_a_newer_pending_owner(driver_path):
    """Defect B: the retired response landing while its replacement is still
    pending must not drop the newer owner nor the provider's pending mark."""
    trace = _run(
        driver_path,
        [
            {"op": "live", "provider": "omni", "requestSeq": 1, "requestedProfile": "alpha"},
            {"op": "refresh"},
            {"op": "live", "provider": "omni", "requestSeq": 2, "requestedProfile": "alpha"},
            {"op": "settle", "request": 0, "models": ["omni:old-a"]},
            {"op": "snap", "label": "old-landed-while-new-pending"},
            {"op": "settle", "request": 1, "models": ["omni:new-a"]},
            {"op": "snap", "label": "new-landed"},
        ],
    )

    mid = trace["old-landed-while-new-pending"]
    assert mid["requests"] == 2
    assert "alpha::omni" not in mid["cache"]
    assert mid["applied"] == []
    # The retired request's teardown must leave the newer pending owner alone.
    assert "alpha::omni" in mid["inFlight"], (
        "the retired response cleared the newer in-flight owner"
    )
    assert "omni" in mid["pending"], (
        "the retired response cleared the newer pending-provider mark"
    )

    new_landed = trace["new-landed"]
    assert new_landed["cache"] == {"alpha::omni": ["omni:new-a"]}
    assert new_landed["inFlight"] == []
    assert new_landed["pending"] == []


def test_same_generation_coalescing_is_preserved(driver_path):
    """Control: two callers of the same generation still share one request."""
    trace = _run(
        driver_path,
        [
            {"op": "live", "provider": "omni", "requestSeq": 1, "requestedProfile": "alpha"},
            {"op": "live", "provider": "omni", "requestSeq": 1, "requestedProfile": "alpha"},
            {"op": "snap", "label": "joined"},
            {"op": "settle", "request": 0, "models": ["omni:live-a"]},
            {"op": "snap", "label": "settled"},
        ],
    )
    assert trace["joined"]["requests"] == 1, "same-generation coalescing was broken"
    assert trace["settled"]["cache"] == {"alpha::omni": ["omni:live-a"]}
    # Both callers apply their shared response.
    assert trace["settled"]["applied"] == [
        {"provider": "omni", "models": ["omni:live-a"]},
        {"provider": "omni", "models": ["omni:live-a"]},
    ]


def test_ordinary_fetch_still_caches_and_applies(driver_path):
    """Control: the ordinary (non-overlapping) fetch behaves as before."""
    trace = _run(
        driver_path,
        [
            {"op": "live", "provider": "omni", "requestSeq": 1, "requestedProfile": "alpha"},
            {"op": "settle", "request": 0, "models": ["omni:live-a"]},
            {"op": "snap", "label": "done"},
        ],
    )
    done = trace["done"]
    assert done["requests"] == 1
    assert done["cache"] == {"alpha::omni": ["omni:live-a"]}
    assert done["applied"] == [{"provider": "omni", "models": ["omni:live-a"]}]
    assert done["pending"] == []


def test_profile_isolation_is_preserved(driver_path):
    """Control: a caller armed for another profile never applies to the active
    profile's select, and the cache stays profile-scoped."""
    trace = _run(
        driver_path,
        [
            {"op": "live", "provider": "omni", "requestSeq": 1, "requestedProfile": "beta"},
            {"op": "settle", "request": 0, "models": ["omni:beta-a"]},
            {"op": "snap", "label": "done"},
        ],
    )
    done = trace["done"]
    assert done["applied"] == []
    assert done["cache"] == {"beta::omni": ["omni:beta-a"]}
