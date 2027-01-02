"""Shared JS function-body extractor for the node-harness regression tests.

The naive brace counter (count every ``{``/``}``) trips on braces inside
strings, template literals, regular expressions, or comments.  This scanner
skips those lexical regions and counts braces only in real code state.  Template
literal expressions are skipped as balanced units, so braces in template text
cannot terminate the surrounding function early.
"""

import re
import shutil
from pathlib import Path


_REGEX_PREFIX_KEYWORDS = {
    "await", "case", "delete", "else", "in", "instanceof", "of",
    "return", "typeof", "void", "yield",
}


def _regex_can_start(src: str, index: int) -> bool:
    """Return whether a slash at ``index`` begins a regex literal."""
    j = index - 1
    while j >= 0 and src[j].isspace():
        j -= 1
    if j < 0:
        return True
    if src[j] in "=(:,![{;?!&|+-*%^~<>}":
        return True
    word = re.search(r"([A-Za-z_$][\w$]*)$", src[max(0, j - 24):j + 1])
    return bool(word and word.group(1) in _REGEX_PREFIX_KEYWORDS)


def _skip_string(src: str, index: int, quote: str) -> int:
    index += 1
    while index < len(src):
        if src[index] == "\\":
            index += 2
            continue
        if src[index] == quote:
            return index + 1
        index += 1
    return index


def _skip_regex(src: str, index: int) -> int:
    index += 1
    in_class = False
    while index < len(src):
        ch = src[index]
        if ch == "\\":
            index += 2
            continue
        if ch == "\n":
            return index
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            return index + 1
        index += 1
    return index


def _skip_line_comment(src: str, index: int) -> int:
    end = src.find("\n", index + 2)
    return len(src) if end < 0 else end


def _skip_block_comment(src: str, index: int) -> int:
    end = src.find("*/", index + 2)
    return len(src) if end < 0 else end + 2


def _skip_template(src: str, index: int) -> int:
    """Skip a template literal, including nested expressions/templates."""
    index += 1
    while index < len(src):
        ch = src[index]
        if ch == "\\":
            index += 2
            continue
        if ch == "`":
            return index + 1
        if ch == "$" and index + 1 < len(src) and src[index + 1] == "{":
            index = _skip_template_expression(src, index + 2)
            continue
        index += 1
    return index


def _skip_template_expression(src: str, index: int) -> int:
    """Skip through the closing brace of a ``${...}`` expression."""
    depth = 1
    while index < len(src):
        ch = src[index]
        nxt = src[index + 1] if index + 1 < len(src) else ""
        if ch in ("'", '"'):
            index = _skip_string(src, index, ch)
            continue
        if ch == "`":
            index = _skip_template(src, index)
            continue
        if ch == "/" and nxt == "/":
            index = _skip_line_comment(src, index)
            continue
        if ch == "/" and nxt == "*":
            index = _skip_block_comment(src, index)
            continue
        if ch == "/" and nxt not in ("/", "*") and _regex_can_start(src, index):
            index = _skip_regex(src, index)
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return index


def _braced_block_end(src: str, brace: int, label: str = "block") -> int:
    """Return the index immediately after a lexical JavaScript block."""
    depth = 0
    i = brace
    n = len(src)
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if ch in ("'", '"'):
            i = _skip_string(src, i, ch)
            continue
        if ch == "`":
            i = _skip_template(src, i)
            continue
        if ch == "/" and nxt == "/":
            i = _skip_line_comment(src, i)
            continue
        if ch == "/" and nxt == "*":
            i = _skip_block_comment(src, i)
            continue
        if ch == "/" and nxt not in ("/", "*") and _regex_can_start(src, i):
            i = _skip_regex(src, i)
            continue
        if ch == "{":
            depth += 1
            i += 1
            continue
        if ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
            i += 1
            continue
        i += 1
    raise AssertionError(f"{label} not closed")


def function_body(src: str, name: str) -> str:
    """Return the full ``function name(...) { ... }`` source text.

    The result starts at the ``function`` keyword and ends at the matching
    close brace, so callers can assert on either the signature or the body.
    """
    match = re.search(
        rf"(?m)^\s*(?:async\s+)?function\s+{re.escape(name)}\s*\(", src
    )
    assert match is not None, f"{name} not found"
    start = match.start()
    # Skip the parameter list so a default value like ``options={}`` is not
    # mistaken for the start of the function body.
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
    end = _braced_block_end(src, brace, f"{name} body")
    return src[start:end]


def registration_body(src: str, anchor: str) -> str:
    """Return a complete event-registration block using the shared lexer."""
    start = src.find(anchor)
    assert start != -1, f"registration anchor not found: {anchor}"
    brace = src.find("{", start)
    assert brace != -1, f"registration body not found: {anchor}"
    end = _braced_block_end(src, brace, "registration body")
    close = src.find(");", end)
    assert close != -1, f"registration close not found: {anchor}"
    return src[start:close + 2]


def node_config():
    """Return ``(node_executable, available)`` with the standard fallback."""
    node = shutil.which("node") or str(Path.home() / ".local/bin/node")
    return node, Path(node).exists()
