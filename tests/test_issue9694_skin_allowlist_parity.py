"""#9694 — the server must accept every skin the UI offers.

The skin picker is built from ``_SKINS`` in ``static/boot.js``; the client
derives its accepted set as ``(value || name).toLowerCase()`` for each entry.
The server validates the same field against ``_SETTINGS_SKIN_VALUES`` in
``api/config.py`` and, on a miss, silently replaces the skin with the theme's
fallback (``default``) inside ``_normalize_appearance`` — on BOTH the
``save_settings()`` write path and the ``load_settings()`` read path.

The two lists drifted: Terracotta, GitHub, Codex, Hepburn and Neon were added
to the picker (and the pre-paint registries in ``index.html``/``share.html``)
but never to the server allowlist, so choosing one of them looked saved but
came back as ``default`` from the server. A browser's localStorage mirror hid
this; a fresh browser context did not.

These tests pin the lists together (parity) and prove every built-in skin
survives a real save → disk → load round trip under every base theme.
"""

import json
import re
from pathlib import Path

import pytest

import api.config as config

REPO = Path(__file__).resolve().parent.parent
BOOT_JS = (REPO / "static" / "boot.js").read_text(encoding="utf-8")
INDEX_HTML = (REPO / "static" / "index.html").read_text(encoding="utf-8")
SHARE_HTML = (REPO / "static" / "share.html").read_text(encoding="utf-8")


def _picker_skins() -> list[str]:
    """Skin ids the UI offers, derived exactly as boot.js derives _VALID_SKINS."""
    m = re.search(r"const _SKINS=\[(.*?)\n\];", BOOT_JS, re.S)
    assert m, "could not locate `const _SKINS=[...]` in static/boot.js"
    entries = re.findall(
        r"\{\s*name\s*:\s*(['\"])(.+?)\1\s*,(?:\s*value\s*:\s*(['\"])(.+?)\3\s*,)?",
        m.group(1),
    )
    skins = [(value or name).lower() for _q1, name, _q2, value in entries]
    # Guard against a silently-broken parser making the parity test vacuous:
    # every `name:` key in the array (any spacing or quote style) must parse.
    assert len(skins) == len(re.findall(r"\bname\s*:", m.group(1))), "unparsed _SKINS entries"
    assert len(skins) >= 20, f"suspiciously few skins parsed: {skins}"
    assert "default" in skins
    return skins


def _prepaint_skins(html: str, label: str) -> set[str]:
    """Skin ids accepted by an HTML pre-paint script's `skins={...}` registry."""
    m = re.search(r"skins=\{([^}]*)\}", html)
    assert m, f"could not locate the pre-paint `skins={{...}}` registry in {label}"
    return set(re.findall(r"'?([a-z0-9-]+)'?\s*:\s*1", m.group(1)))


PICKER_SKINS = _picker_skins()
THEMES = sorted(config._SETTINGS_THEME_VALUES)


# ── parity: the server accepts exactly what the UI offers ─────────────────

def test_picker_skins_are_unique():
    assert len(PICKER_SKINS) == len(set(PICKER_SKINS)), PICKER_SKINS


def test_every_offered_skin_is_accepted_by_server_validation():
    missing = sorted(set(PICKER_SKINS) - config._SETTINGS_SKIN_VALUES)
    assert not missing, (
        f"skins offered by the picker (static/boot.js _SKINS) but rejected by "
        f"api/config.py _SETTINGS_SKIN_VALUES: {missing}. The server silently "
        f"rewrites these to 'default' on save and load (#9694)."
    )


def test_server_allowlist_has_no_skin_the_ui_does_not_offer():
    extra = sorted(config._SETTINGS_SKIN_VALUES - set(PICKER_SKINS))
    assert not extra, (
        f"_SETTINGS_SKIN_VALUES accepts skins the picker does not offer: {extra}; "
        f"keep the server allowlist and static/boot.js _SKINS in sync."
    )


@pytest.mark.parametrize(
    "label,html",
    [("static/index.html", INDEX_HTML), ("static/share.html", SHARE_HTML)],
)
def test_prepaint_registries_match_picker(label, html):
    """The pre-paint scripts must restore the same skins, or a reload flashes default."""
    assert _prepaint_skins(html, label) == set(PICKER_SKINS)


@pytest.mark.parametrize("skin", PICKER_SKINS)
def test_normalize_appearance_keeps_every_offered_skin(skin):
    for theme in THEMES:
        assert config._normalize_appearance(theme, skin) == (theme, skin)
        # Case/whitespace tolerance is unchanged for the newly accepted ids too.
        assert config._normalize_appearance(theme, f"  {skin.upper()} ") == (theme, skin)


# ── round trip: save → settings.json → load for every built-in skin ───────

@pytest.fixture()
def settings_file(tmp_path, monkeypatch):
    """Isolate save_settings/load_settings onto a temp settings.json."""
    f = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", f)
    return f


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("skin", PICKER_SKINS)
def test_every_builtin_skin_round_trips_through_save_and_load(settings_file, skin, theme):
    saved = config.save_settings({"theme": theme, "skin": skin})
    assert (saved["theme"], saved["skin"]) == (theme, skin), "save_settings return value"

    on_disk = json.loads(settings_file.read_text(encoding="utf-8"))
    assert (on_disk.get("theme"), on_disk.get("skin")) == (theme, skin), "persisted JSON"

    loaded = config.load_settings()
    assert (loaded["theme"], loaded["skin"]) == (theme, skin), "load_settings after save"


@pytest.mark.parametrize("skin", PICKER_SKINS)
def test_skin_only_save_keeps_stored_theme(settings_file, skin):
    """A skin-only update must keep the stored theme and still accept the skin."""
    config.save_settings({"theme": "light", "skin": "default"})
    saved = config.save_settings({"skin": skin})
    assert (saved["theme"], saved["skin"]) == ("light", skin)
    loaded = config.load_settings()
    assert (loaded["theme"], loaded["skin"]) == ("light", skin)


# ── the allowlist is still an allowlist ───────────────────────────────────

@pytest.mark.parametrize("bogus", ["not-a-skin", "neon-", "terracotta2", "<script>"])
def test_unknown_skin_still_falls_back_to_theme_default(settings_file, bogus):
    saved = config.save_settings({"theme": "dark", "skin": bogus})
    assert (saved["theme"], saved["skin"]) == ("dark", "default")
    on_disk = json.loads(settings_file.read_text(encoding="utf-8"))
    assert on_disk.get("skin") == "default"
