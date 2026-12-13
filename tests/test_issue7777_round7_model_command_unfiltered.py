"""#7777 round 7 — `/model` resolves against the response it just fetched.

Review 6192467822 (2026-12-04): with the previous global unfiltered list
empty, fetching the current response and running `/model openai/gpt-4.1`
applied the sibling `gpt-4.1`; priming the global made the same check pass.
`_buildModelCandidates` consulted `window._unfilteredModelGroups`, rather
than the unfiltered identities in the response the command just fetched.

This file spawns ``node`` on the real ``static/commands.js``, extracts the
functions under test, and drives them with a synthetic catalog — the pattern
used by ``tests/test_issue7777_round6_js_alias_ownership.py``.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
COMMANDS_JS = REPO_ROOT / "static" / "commands.js"

NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


_DRIVER_SRC = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');

// ── extract a top-level function by name (brace-matched) ──────────────────
function extractFunc(name) {
  const re = new RegExp('(?:async\\s+)?function\\s+' + name + '\\s*\\(');
  const m = re.exec(src);
  if (!m) throw new Error(name + ' not found');
  const start = m.index;
  let i = src.indexOf('{', start);
  let depth = 1; i++;
  while (depth > 0 && i < src.length) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') depth--;
    i++;
  }
  return src.slice(start, i);
}

global.window = global;
eval(extractFunc('_looksLikeVersionedModel'));
eval(extractFunc('_buildModelCandidates'));
eval(extractFunc('_bestModelMatch'));

// The picker projection hides `openai/gpt-4.1`; the unfiltered universe
// carries both the full identity and its bare sibling.
const filtered = [{
  provider_id: 'custom:alpha',
  models: [{ id: 'gpt-4.1', label: 'gpt-4.1' }],
}];
const unfiltered = [{
  provider_id: 'custom:alpha',
  models: [
    { id: 'openai/gpt-4.1', label: 'openai/gpt-4.1' },
    { id: 'gpt-4.1', label: 'gpt-4.1' },
    { id: 'keep', label: 'keep' },
  ],
}];

function resolve(globalGroups, responseGroups) {
  window._unfilteredModelGroups = globalGroups;
  const { options } = _buildModelCandidates(null, filtered, responseGroups);
  return {
    ids: options.map(o => o.value),
    match: _bestModelMatch(options, 'openai/gpt-4.1'),
  };
}

const out = {
  emptyGlobalWithResponse: resolve([], unfiltered),
  primedGlobalWithResponse: resolve(unfiltered, unfiltered),
  emptyGlobalWithoutResponse: resolve([], null),
  primedGlobalWithoutResponse: resolve(unfiltered, null),
};
console.log(JSON.stringify(out));
"""


def _run(tmp_path):
    assert NODE is not None
    driver = tmp_path / "driver.js"
    driver.write_text(_DRIVER_SRC, encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(driver), str(COMMANDS_JS)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"node driver failed:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_model_resolves_against_the_fetched_response_with_an_empty_global(tmp_path):
    """The global is empty (picker never loaded); the response still wins."""
    out = _run(tmp_path)
    assert "openai/gpt-4.1" in out["emptyGlobalWithResponse"]["ids"], (
        "the candidates omitted the unfiltered identity the response shipped"
    )
    assert out["emptyGlobalWithResponse"]["match"] == "openai/gpt-4.1", (
        "`/model openai/gpt-4.1` fell back to the sibling `gpt-4.1` because "
        "the candidate set ignored the fetched response's unfiltered groups"
    )


def test_a_primed_global_does_not_change_the_outcome(tmp_path):
    """Priming the global must not be required for the same query to pass."""
    out = _run(tmp_path)
    assert out["primedGlobalWithResponse"]["match"] == "openai/gpt-4.1"
    # Folding both sources must not duplicate the candidate.
    assert out["primedGlobalWithResponse"]["ids"].count("openai/gpt-4.1") == 1


def test_the_global_remains_a_fallback_when_the_response_has_none(tmp_path):
    """A caller that only has the last-rendered catalog still resolves."""
    out = _run(tmp_path)
    assert out["primedGlobalWithoutResponse"]["match"] == "openai/gpt-4.1"


def test_an_empty_global_and_no_response_keeps_the_old_limited_candidates(tmp_path):
    """Control: with neither source there is nothing to resolve against."""
    out = _run(tmp_path)
    assert "openai/gpt-4.1" not in out["emptyGlobalWithoutResponse"]["ids"]
    assert out["emptyGlobalWithoutResponse"]["match"] is None
