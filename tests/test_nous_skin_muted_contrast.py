"""Nous skin secondary text must stay legible (WCAG 1.4.3, 4.5:1).

``--muted`` colours session metadata, labels, hints and timestamps, and
``--em`` colours italic message prose. The Nous palette shipped both at
~3.2-3.5:1 in dark mode and ~3.9-4.3:1 for ``--muted`` in light mode.
"""

import re
from pathlib import Path

import pytest

CSS = (Path(__file__).resolve().parents[1] / "static" / "style.css").read_text(encoding="utf-8")


def _tokens(selector):
    match = re.search(re.escape(selector) + r"\{([^{}]*)\}", CSS)
    assert match, f"missing {selector} token block"
    return dict(re.findall(r"(--[\w-]+):\s*([^;]+);", match.group(1)))


def _luminance(hex_colour):
    value = hex_colour.strip().lstrip("#")
    channels = [int(value[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(fg, bg):
    hi, lo = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


@pytest.mark.parametrize("selector", [':root[data-skin="nous"]', ':root.dark[data-skin="nous"]'])
@pytest.mark.parametrize("fg", ["--muted", "--em"])
@pytest.mark.parametrize("bg", ["--bg", "--sidebar", "--surface", "--code-bg"])
def test_nous_secondary_text_meets_aa_on_every_surface(selector, fg, bg):
    tokens = _tokens(selector)
    ratio = _contrast(tokens[fg], tokens[bg])
    assert ratio >= 4.5, f"{selector} {fg} {tokens[fg]} on {bg} {tokens[bg]} is {ratio:.2f}:1"
