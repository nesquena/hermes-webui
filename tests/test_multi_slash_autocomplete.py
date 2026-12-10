"""Tests for multi-slash composer autocomplete: active / token is the last token-initial slash."""
import os
import re
import shutil
import subprocess

import pytest

_SRC = os.path.join(os.path.dirname(__file__), "..")


def test_active_slash_scans_backward():
    js = open(os.path.join(_SRC, "static/commands.js"), encoding="utf-8").read()
    m = re.search(r"function _activeSlashCommandOffset\(text\)\{(.*?)\n\}", js, re.DOTALL)
    assert m, "_activeSlashCommandOffset not found"
    fn = m.group(0)
    assert "text.length-1" in fn or "text.length - 1" in fn
    assert "i>=0" in fn or "i >= 0" in fn


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_multiple_slash_commands_select_latest_offset():
    js = open(os.path.join(_SRC, "static/commands.js"), encoding="utf-8").read()
    m = re.search(r"function _activeSlashCommandOffset\(text\)\{(.*?)\n\}", js, re.DOTALL)
    assert m
    script = (
        m.group(0)
        + "\nconsole.log(JSON.stringify(["
        + "_activeSlashCommandOffset('/ob'),"
        + "_activeSlashCommandOffset('/obsidian /zo'),"
        + "_activeSlashCommandOffset('/obsidian ~/tmp /zot'),"
        + "_activeSlashCommandOffset('https://example.com/a /help')"
        + "]));"
    )
    out = subprocess.check_output(["node", "-e", script], text=True).strip()
    assert out == "[0,10,16,22]"
