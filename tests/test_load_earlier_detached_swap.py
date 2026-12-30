"""Regression coverage for load-older wiring during detached render swaps."""

import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

REPO = Path(__file__).resolve().parents[1]
UI_JS = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _run_node(source: str) -> dict:
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed:\n{proc.stderr}")
    return json.loads(proc.stdout.strip())


@_node_tests
def test_detached_swap_wires_new_indicator_not_stale_live_indicator():
    api = function_body(UI_JS, "_wireMessageWindowLoadEarlierButton")
    src = r"""
    let loads=0;
    const oldIndicator={onclick:null};
    const newIndicator={onclick:null};
    const document={getElementById(id){return id==='loadOlderIndicator'?oldIndicator:null;}};
    const $=id=>document.getElementById(id);
    function _loadOlderMessages(){loads++;}
    const detached={
      querySelector(selector){return selector==='#loadOlderIndicator'?newIndicator:null;}
    };
    """ + api + r"""
    _wireMessageWindowLoadEarlierButton(detached);
    if(typeof newIndicator.onclick!=='function') throw new Error('new detached indicator was not wired');
    if(oldIndicator.onclick) throw new Error('stale live indicator was wired');
    newIndicator.onclick();
    if(loads!==1) throw new Error('load older did not run exactly once');
    console.log(JSON.stringify({loads,oldWired:!!oldIndicator.onclick,newWired:!!newIndicator.onclick}));
    """
    result = _run_node(src)
    assert result == {"loads": 1, "oldWired": False, "newWired": True}


def test_both_render_paths_wire_the_built_inner():
    assert UI_JS.count("_wireMessageWindowLoadEarlierButton(inner);") == 2
