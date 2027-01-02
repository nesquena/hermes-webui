"""Regression: the search fallback must surface ``partial`` results.

The legacy endpoint cancels its scan after the wait budget and answers with
``partial: true``. ``_contentSearchFallback`` merged the hits and dropped the
flag, so a large store or a busy scan slot looked like a complete answer and the
user silently missed conversations that were never scanned.

These source guards fail on the pre-change code: the fallback body had no
``partial`` read and no notice at all.
"""

from __future__ import annotations

import re
from pathlib import Path

SESSIONS_JS = (Path(__file__).parent.parent / "static" / "sessions.js").read_text(encoding="utf-8")


def _brace_body_after(src: str, marker: str) -> str:
    start = src.find(marker)
    assert start >= 0, f"marker not found: {marker}"
    brace = src.find("{", start)
    assert brace >= 0, f"body brace not found: {marker}"
    depth, i = 1, brace + 1
    while i < len(src) and depth:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
        i += 1
    assert depth == 0, f"body did not close: {marker}"
    return src[brace + 1 : i - 1]


def test_fallback_reads_partial_and_announces_it():
    body = _brace_body_after(SESSIONS_JS, "async function _contentSearchFallback(")
    assert re.search(r"data\s*&&\s*data\.partial|data\.partial", body), (
        "the fallback must read the endpoint's partial flag"
    )
    assert "_setContentSearchNotice(" in body, "the fallback must show an incomplete-search notice"


def test_notice_helper_is_identity_stable_and_removable():
    body = _brace_body_after(SESSIONS_JS, "function _setContentSearchNotice(")
    assert "contentSearchNotice" in body, "the notice needs a stable element id"
    assert "textContent" in body, "the notice text must be plain text, not innerHTML"
    assert "remove()" in body, "an empty text must clear the notice"


def test_new_search_clears_the_previous_notice():
    body = _brace_body_after(SESSIONS_JS, "function _startContentSearchSSE(")
    assert "_setContentSearchNotice('')" in body, "a new query must not inherit the old notice"
