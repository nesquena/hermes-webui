"""Behavioral coverage for the outline background-warm stale-snapshot guard (#9789).

Greptile flagged that ``_warmFullTranscriptForOutline`` called
``_ensureAllMessagesLoaded()`` WITHOUT ``rejectIfStale``, so a late full-history
snapshot could overwrite ``S.messages`` after the panel was already usable — a
prompt sent (or a reply completed) while the background load was in flight would
vanish. The fix passes ``{rejectIfStale: true}`` and skips the render-window
expand when the load resolves stale (``false``), mirroring the jump path.

This drives the REAL ``_warmFullTranscriptForOutline`` out of ``static/outline.js``
in Node with a mocked ``_ensureAllMessagesLoaded`` and asserts both halves:
the option is forwarded, and a stale resolve leaves the transcript alone.
"""

from pathlib import Path
import json
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).parent.parent
OUTLINE_JS = ROOT / "static" / "outline.js"

DRIVER = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const m = src.match(/function _warmFullTranscriptForOutline[\s\S]*?\n\}/);
if (!m) { console.error('function _warmFullTranscriptForOutline not found'); process.exit(1); }

// --- mocked environment (defined before eval so the function resolves them) ---
let expandCalled = 0;
let capturedOpts = null;
let resolveValue = true;
const S = { busy: false, activeStreamId: null, session: { session_id: 'sid1' } };
let _messagesTruncated = true;
function _expandOutlineRenderWindow() { expandCalled++; }
function _ensureAllMessagesLoaded(opts) {
  capturedOpts = opts;
  return Promise.resolve(resolveValue);
}

eval(m[0]);  // define the real function under test

function scenario(value) {
  return new Promise((resolve) => {
    resolveValue = value;
    expandCalled = 0;
    capturedOpts = null;
    _warmFullTranscriptForOutline('sid1');
    setTimeout(() => resolve({
      rejectIfStaleForwarded: !!(capturedOpts && capturedOpts.rejectIfStale),
      expanded: expandCalled,
    }), 5);
  });
}

(async () => {
  const fresh = await scenario(true);   // full transcript loaded ok
  const stale = await scenario(false);  // transcript changed mid-load -> rejected
  console.log(JSON.stringify({ fresh, stale }));
})().catch((e) => { console.error(e); process.exit(1); });
"""


def _run_node():
    node = shutil.which("node")
    if not node:
        return None
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
        fh.write(DRIVER)
        driver = fh.name
    try:
        proc = subprocess.run(
            [node, driver, str(OUTLINE_JS)],
            capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)
    finally:
        Path(driver).unlink(missing_ok=True)


def test_warm_forwards_reject_if_stale_and_skips_stale_snapshot():
    result = _run_node()
    if result is None:
        return  # node unavailable; source-level contract still checked below
    # The option must be forwarded so a mid-load transcript change is rejected.
    assert result["fresh"]["rejectIfStaleForwarded"] is True
    assert result["stale"]["rejectIfStaleForwarded"] is True
    # Fresh load -> render window expands. Stale load -> it must NOT (the live
    # transcript is left alone; this is the race Greptile flagged).
    assert result["fresh"]["expanded"] == 1
    assert result["stale"]["expanded"] == 0


def test_warm_passes_reject_if_stale_option():
    """Source-level contract: the warm path opts into rejectIfStale and bails on
    a stale resolve. (Complements the behavioral test above for node-less runs.)
    """
    src = OUTLINE_JS.read_text(encoding="utf-8")
    start = src.index("function _warmFullTranscriptForOutline")
    body = src[start:start + src[start:].index("\n}") + 2]
    assert "_ensureAllMessagesLoaded({ rejectIfStale: true })" in body
    assert "if (loaded === false) return;" in body