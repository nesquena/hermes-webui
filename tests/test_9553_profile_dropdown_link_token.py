"""Regression tests for the active-profile check mark in the composer profile dropdown.

The "ACTIVE" badge and the check-mark SVG inside the composer profile dropdown used
``var(--link)`` with no fallback. ``--link`` is an allowed skin token (see the
allow-list in ``static/boot.js``), but no bundled theme or skin defines it, so both
elements rendered without a color/stroke and the check was invisible.

Fix: give both occurrences a local fallback instead of defining ``--link`` in
``:root``. The check-mark SVG (non-text graphic) falls back to ``var(--accent)`` and
the small ACTIVE badge text falls back to the text-safe ``var(--accent-text)`` token,
which is the color the badge inherited from ``.profile-card-name.is-active``. A skin
that defines ``--link`` still overrides both.

Issue: #9553
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
PANELS_JS = (ROOT / "static" / "panels.js").read_text(encoding="utf-8")
STYLE_CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")

LINK_FALLBACK = "var(--link,var(--accent))"
BADGE_FALLBACK = "var(--link,var(--accent-text))"

# A ``var(--link)`` use is only safe when the token itself is defined somewhere.
# Here we look for a ``--link:`` declaration in style.css (themes/skins included).
LINK_DEFINED_IN_STYLE = re.search(r"--link\s*:", STYLE_CSS) is not None

# Group 1 is the character that follows the token name: "," means a fallback is
# present; ")" means a bare use with no fallback.
_LINK_VAR_RE = re.compile(r"var\(--link\s*([,)])")


def _bare_link_occurrences(source):
    """Return human-readable locations of every ``var(--link)`` without fallback."""
    offenders = []
    for lineno, line in enumerate(source.splitlines(), start=1):
        for match in _LINK_VAR_RE.finditer(line):
            if match.group(1) != ",":
                snippet = line.strip()
                if len(snippet) > 180:
                    snippet = snippet[:177] + "..."
                offenders.append(f"line {lineno}: {snippet}")
    return offenders


def _active_badge_line():
    """The composer profile ACTIVE badge line that carries the inline color."""
    matches = [
        line
        for line in PANELS_JS.splitlines()
        if "const activeBadge = isActive" in line and "color:" in line
    ]
    assert matches, (
        "composer profile active badge with an inline color not found in "
        "static/panels.js"
    )
    return matches[0]


def _badge_color_expression():
    match = re.search(r'color:(var\(--link[^;"]*\))', _active_badge_line())
    assert match, f"active badge has no inline var(--link...) color: {_active_badge_line()}"
    return match.group(1)


# ── light-theme resolved color / contrast ───────────────────────────────────


def _decls(body):
    return dict(re.findall(r"--([a-z0-9-]+)\s*:\s*([^;]+);", body))


def _light_palettes():
    """The default light palette, and each skin's light palette on top of it."""
    base = _decls(re.search(r"^  :root \{(.*?)\}", STYLE_CSS, re.M | re.S).group(1))
    overrides = {"default": {}}
    for pattern in (
        r':root\[data-skin="([a-z-]+)"\]\s*\{([^}]*)\}',
        r':root\[data-skin="([a-z-]+)"\]:not\(\.dark\)\s*\{([^}]*)\}',
    ):
        for match in re.finditer(pattern, STYLE_CSS):
            overrides.setdefault(match.group(1), {}).update(_decls(match.group(2)))
    return {name: dict(base, **values) for name, values in overrides.items()}


LIGHT_PALETTES = _light_palettes()

# Skins whose .panel-view paints --bg instead of sitting on the sidebar surface.
_PANEL_ON_BG_SKINS = set(
    re.findall(
        r':root\[data-skin="([a-z-]+)"\]\s+\.panel-view\{background:var\(--bg\)!important;\}',
        STYLE_CSS,
    )
)


def _color(value):
    """(rgb, alpha) for #rgb, #rrggbb, rgb(...) or rgba(...)."""
    value = value.strip()
    if value.startswith("#"):
        digits = value[1:]
        if len(digits) == 3:
            digits = "".join(c * 2 for c in digits)
        return tuple(int(digits[i : i + 2], 16) for i in (0, 2, 4)), 1.0
    parts = [float(x) for x in re.match(r"rgba?\(([^)]*)\)", value).group(1).split(",")]
    if len(parts) == 3:
        parts.append(1.0)
    return tuple(parts[:3]), parts[3]


def _luminance(rgb):
    def channel(v):
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = map(channel, rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a, b):
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _over(rgb, alpha, base):
    return tuple(c * alpha + b * (1 - alpha) for c, b in zip(rgb, base, strict=True))


def _resolve_color(expr, palette):
    """Resolve ``var(--a, var(--b))`` against a token map; returns (rgb, alpha)."""
    expr = expr.strip()
    if expr.startswith("var("):
        match = re.fullmatch(r"var\(\s*--([a-z0-9-]+)\s*(?:,\s*(.*))?\)", expr)
        assert match, f"cannot parse CSS value expression: {expr!r}"
        token, fallback = match.group(1), match.group(2)
        if token in palette:
            return _resolve_color(palette[token], palette)
        assert fallback is not None, f"--{token} is undefined and has no fallback"
        return _resolve_color(fallback, palette)
    return _color(expr)


def _profile_panel_bg(skin, palette):
    token = "bg" if skin in _PANEL_ON_BG_SKINS else "sidebar"
    rgb, alpha = _color(palette[token])
    if alpha < 1:
        base, _ = _color(palette["bg"])
        return _over(rgb, alpha, base)
    return rgb


class TestProfileDropdownLinkToken:
    """The composer profile dropdown must render the active check with a fallback."""

    def test_check_svg_has_link_fallback(self):
        """The active check-mark SVG must not rely on an undefined --link token."""
        idx = PANELS_JS.find("const checkmark = p.name === active")
        assert idx >= 0, "active check-mark SVG not found in static/panels.js"
        line = PANELS_JS[idx:PANELS_JS.find("\n", idx)]
        assert f'stroke="{LINK_FALLBACK}"' in line, (
            "the profile-dropdown check-mark SVG must use "
            f'stroke="{LINK_FALLBACK}" — --link is never defined, so a bare '
            'stroke="var(--link)" leaves the SVG without a stroke'
        )

    def test_active_badge_has_link_fallback(self):
        """The ACTIVE badge must not rely on an undefined --link token, and its
        text-safe fallback must be --accent-text (not the non-text --accent)."""
        badge = _active_badge_line()
        assert f"color:{BADGE_FALLBACK}" in badge, (
            "the composer profile ACTIVE badge must use "
            f"color:{BADGE_FALLBACK} — --link is never defined, so a bare "
            "color:var(--link) makes the badge inherit the wrong color, and "
            "var(--accent) drops light-theme text contrast below 4.5:1"
        )

    def test_every_link_occurrence_has_fallback_or_token_defined(self):
        """No bare ``var(--link)`` may survive in panels.js unless --link is defined."""
        offenders = _bare_link_occurrences(PANELS_JS)
        assert not offenders or LINK_DEFINED_IN_STYLE, (
            "static/panels.js uses var(--link) without a fallback and static/style.css "
            "never defines --link:\n" + "\n".join(offenders)
        )


@pytest.mark.parametrize("skin", sorted(LIGHT_PALETTES))
def test_light_theme_badge_resolves_to_inherited_text_token(skin):
    """With --link undefined (every bundled theme), the badge resolves to the same
    --accent-text colour its parent .profile-card-name.is-active inherits."""
    palette = LIGHT_PALETTES[skin]
    assert "link" not in palette, f"--link is defined by the {skin} light palette"
    assert ".profile-card-name.is-active{color:var(--accent-text);}" in STYLE_CSS

    resolved, _alpha = _resolve_color(_badge_color_expression(), palette)
    inherited, _ = _color(palette["accent-text"])
    assert resolved == inherited, (
        f"{skin} light theme: badge resolves to {resolved} but the inherited "
        f"text colour is {inherited}"
    )


def test_default_light_theme_badge_meets_aa_text_contrast():
    """Default light theme: the resolved badge colour keeps >= 4.5:1 on the panel."""
    palette = LIGHT_PALETTES["default"]
    assert "link" not in palette
    text, _alpha = _resolve_color(_badge_color_expression(), palette)
    background = _profile_panel_bg("default", palette)
    ratio = _contrast(text, background)
    assert ratio >= 4.5, f"ACTIVE badge on the Profiles panel, default light: {ratio:.2f}:1"


def test_explicit_link_override_still_wins():
    """A skin that defines --link still overrides the fallback for the badge text."""
    expr = _badge_color_expression()
    assert expr.startswith("var(--link,"), f"badge colour must prefer --link: {expr}"
    palette = dict(LIGHT_PALETTES["default"], link="#123456")
    resolved, _alpha = _resolve_color(expr, palette)
    assert resolved == (0x12, 0x34, 0x56), (
        f"explicit --link override must win, badge resolved to {resolved}"
    )
