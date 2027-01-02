"""Steer tombstone TTL must not weaken persisted deletion filtering."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import node_config

ROOT = Path(__file__).resolve().parent.parent
NODE, NODE_AVAILABLE = node_config()


def _script() -> str:
    source = (ROOT / "static" / "commands.js").read_text(encoding="utf-8")
    filter_start = source.index("window._applySteerDeleteFilter=function(){")
    filter_end = source.index("// Catch-all: filter deleted steers", filter_start)
    filter_fn = source[filter_start:filter_end]
    purge_start = source.find("function _purgeSteerTombstones(")
    purge = ""
    if purge_start >= 0:
        purge_end = source.index("function _steerIsDeleted(", purge_start)
        purge = source[purge_start:purge_end]
    ttl = re.search(r"const\s+_STEER_TOMBSTONE_TTL_MS\s*=\s*(\d+)\s*;", source)
    assert ttl, "commands.js must define _STEER_TOMBSTONE_TTL_MS"
    ttl_ms = int(ttl.group(1))
    key_start = source.index("function _steerCompositeKey(")
    key_end = source.index("function _newSteerId(", key_start)
    key_fn = source[key_start:key_end]
    return f"""
const window = {{}};
{key_fn}
const _steerDeletedTombstones = new Map([
  ['sid:old-steer', Date.now() - {ttl_ms + 1000}],
  ['sid:persistent-steer', Infinity],
]);
const _STEER_TOMBSTONE_TTL_MS = {ttl_ms};
function _stripSteerOobWrapper(s) {{ return String(s || '').trim(); }}
{purge}
{filter_fn}
const S = {{
  session: {{ session_id: 'sid' }},
  messages: [
    {{ role: 'user', content: 'Old Text', display_kind: 'steer', session_id: 'sid', steer_id: 'old-steer' }},
    {{ role: 'user', content: 'Persistent Text', display_kind: 'steer', session_id: 'sid', steer_id: 'persistent-steer' }},
  ],
}};
window._applySteerDeleteFilter();
console.log(JSON.stringify({{
  messages: S.messages.map(m => m.content),
  tombstones: Array.from(_steerDeletedTombstones.keys()),
}}));
"""


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_expired_race_tombstone_does_not_hide_row_but_database_tombstone_does():
    result = subprocess.run([NODE, "-e", _script()], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout.strip().splitlines()[-1])
    assert output == {
        "messages": ["Old Text"],
        "tombstones": ["sid:persistent-steer"],
    }, output
