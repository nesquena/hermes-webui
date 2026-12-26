"""Shared JS function-body extractor for the node-harness regression tests.

The naive brace counter (count every ``{``/``}``) trips on a brace inside a
string literal or comment. ``renderMessages`` is ~2000 lines and carries several,
so the body never "closed" and the assertions errored at extraction (the
"body did not close" / "body not found" failures across the scroll tests). This
scanner skips line/block comments and single/double-quoted strings, and counts
braces in real code state. Backticks are skipped and braces inside template
literals (including ``${...}`` expressions) are counted as code braces —
``renderMessages``' template literals balance under this counting, so the body
closes at the real function end. A template-literal stack that SKIPS those braces
leaves the depth one short and the body never closes.
"""

import re
import shutil
from pathlib import Path


def function_body(src: str, name: str) -> str:
    """Return the full ``function name(...) { ... }`` source text via a state-aware
    brace scan. Returns from the ``function`` keyword through the matching close
    brace, so callers can assert on either the signature or the body."""
    match = re.search(
        rf"(?m)^\s*(?:async\s+)?function\s+{re.escape(name)}\s*\(", src
    )
    assert match is not None, f"{name} not found"
    start = match.start()
    # Skip the parameter list so a default value like `options={}` is not mistaken
    # for the start of the function body — otherwise the first `{` is the default's
    # opening brace and the body closes at its `}`, truncating the function.
    paren = src.find("(", start)
    assert paren != -1, f"{name} params not found"
    pdepth = 0
    close = -1
    for idx in range(paren, len(src)):
        if src[idx] == "(":
            pdepth += 1
        elif src[idx] == ")":
            pdepth -= 1
            if pdepth == 0:
                close = idx
                break
    assert close != -1, f"{name} params did not close"
    brace = src.find("{", close)
    assert brace != -1, f"{name} body not found"
    depth = 0
    i = brace
    n = len(src)
    in_str = None          # active quote char or None
    in_line_comment = False
    in_block_comment = False
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_str is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        # Real code state.
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch in ("'", '"'):
            in_str = ch
            i += 1
            continue
        if ch == "`":
            i += 1
            continue
        if ch == "{":
            depth += 1
            i += 1
            continue
        if ch == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
            i += 1
            continue
        i += 1
    raise AssertionError(f"{name} body not closed")


def node_config():
    """Return ``(node_executable, available)`` with the standard fallback."""
    node = shutil.which("node") or str(Path.home() / ".local/bin/node")
    return node, Path(node).exists()