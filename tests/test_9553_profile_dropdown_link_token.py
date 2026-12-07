"""Regression tests for the active-profile check mark in the composer profile dropdown.

The "ACTIVE" badge and the check-mark SVG inside the composer profile dropdown used
``var(--link)`` with no fallback. ``--link`` is an allowed skin token (see the
allow-list in ``static/boot.js``), but no bundled theme or skin defines it, so both
elements rendered without a color/stroke and the check was invisible.

Fix: give both occurrences a local fallback to ``var(--accent)`` instead of defining
``--link`` in ``:root``. The skin keeps the ability to override ``--link``.

Issue: #9553
"""
import re
from pathlib import Path

ROOT = Path(__file__).parent.parent
PANELS_JS = (ROOT / "static" / "panels.js").read_text(encoding="utf-8")
STYLE_CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")

LINK_FALLBACK = "var(--link,var(--accent))"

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
        """The "ACTIVE" badge must not rely on an undefined --link token."""
        idx = PANELS_JS.find("const activeBadge = isActive")
        assert idx >= 0, "composer profile active badge not found in static/panels.js"
        # The composer dropdown badge is the one that carries the inline color.
        matches = [
            line
            for line in PANELS_JS.splitlines()
            if "const activeBadge = isActive" in line and "color:" in line
        ]
        assert matches, (
            "composer profile active badge with an inline color not found in "
            "static/panels.js"
        )
        badge = matches[0]
        assert f"color:{LINK_FALLBACK}" in badge, (
            "the composer profile ACTIVE badge must use "
            f"color:{LINK_FALLBACK} — --link is never defined, so a bare "
            "color:var(--link) makes the badge inherit the wrong color"
        )

    def test_every_link_occurrence_has_fallback_or_token_defined(self):
        """No bare ``var(--link)`` may survive in panels.js unless --link is defined."""
        offenders = _bare_link_occurrences(PANELS_JS)
        assert not offenders or LINK_DEFINED_IN_STYLE, (
            "static/panels.js uses var(--link) without a fallback and static/style.css "
            "never defines --link:\n" + "\n".join(offenders)
        )
