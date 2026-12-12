"""The interim-update collapse toggle (#2403) is localized and plural-safe.

The toggle used to build its label by English string concatenation
('Show ' + n + ' earlier update' + 's') and a literal 'Collapse', so every
non-English locale saw English during long agent turns. The label now resolves
through show_earlier_update_one / show_earlier_updates /
interim_updates_collapse in every locale block.
"""

import json
import pathlib
import re
import subprocess
import textwrap

import pytest

REPO = pathlib.Path(__file__).parent.parent.resolve()
I18N_JS = REPO / "static" / "i18n.js"
MESSAGES_JS = (REPO / "static" / "messages.js").read_text(encoding="utf-8")

LOCALES = ["en", "it", "ja", "ru", "es", "de", "zh", "zh-Hant", "pt", "ko", "fr", "cs", "tr", "pl", "vi"]
KEYS = ["show_earlier_update_one", "show_earlier_updates", "interim_updates_collapse"]


def _extract_function(source: str, name: str) -> str:
    start = source.index(f"function {name}(")
    depth = 0
    for idx in range(source.index("{", start), len(source)):
        if source[idx] == "{":
            depth += 1
        elif source[idx] == "}":
            depth -= 1
            if depth == 0:
                return source[start : idx + 1]
    raise AssertionError(f"Could not extract {name}")


def _labels_by_locale() -> dict:
    helpers = "\n".join(
        _extract_function(MESSAGES_JS, name)
        for name in ("_interimCollapseShowLabel", "_interimCollapseHideLabel")
    )
    script = textwrap.dedent(
        f"""
        const vm = require('vm');
        const fs = require('fs');
        const store = {{}};
        const ctx = {{
          localStorage: {{getItem: k => store[k] ?? null, setItem: (k, v) => {{ store[k] = String(v); }}}},
          navigator: {{language: 'en', languages: ['en']}},
          document: {{documentElement: {{}}, querySelectorAll: () => []}},
        }};
        vm.createContext(ctx);
        vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, 'utf8'), ctx);
        vm.runInContext({json.dumps(helpers)}, ctx);
        const out = {{}};
        for (const loc of {json.dumps(LOCALES)}) {{
          ctx.__loc = loc;
          out[loc] = vm.runInContext(
            "setLocale(__loc); ({{one: _interimCollapseShowLabel(1), many: _interimCollapseShowLabel(7), hide: _interimCollapseHideLabel()}})",
            ctx,
          );
        }}
        out.__no_t = vm.runInNewContext(
          {json.dumps(helpers)} + "; ({{one: _interimCollapseShowLabel(1), many: _interimCollapseShowLabel(4), hide: _interimCollapseHideLabel()}})",
          {{}},
        );
        process.stdout.write(JSON.stringify(out));
        """
    )
    proc = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
    return json.loads(proc.stdout)


LABELS = _labels_by_locale()


def test_english_labels_are_pluralized():
    assert LABELS["en"] == {
        "one": "Show 1 earlier update",
        "many": "Show 7 earlier updates",
        "hide": "Collapse",
    }


@pytest.mark.parametrize("locale", [loc for loc in LOCALES if loc != "en"])
def test_locale_labels_are_translated_and_carry_the_count(locale):
    labels = LABELS[locale]
    for kind in ("one", "many", "hide"):
        assert labels[kind] != LABELS["en"][kind], f"{locale} {kind} label falls back to English"
    assert "1" in labels["one"]
    assert "7" in labels["many"]
    assert "{0}" not in labels["many"]


def test_helpers_fall_back_to_english_without_i18n():
    assert LABELS["__no_t"] == {
        "one": "Show 1 earlier update",
        "many": "Show 4 earlier updates",
        "hide": "Collapse",
    }


def test_toggle_call_sites_use_the_i18n_helpers():
    assert "' earlier update'+" not in MESSAGES_JS
    assert "toggle.textContent='Collapse'" not in MESSAGES_JS
    assert "toggle.textContent=_interimCollapseShowLabel(rehide.length)" in MESSAGES_JS
    assert "if(stillHidden) toggle.textContent=_interimCollapseShowLabel(stillHidden)" in MESSAGES_JS
    assert "toggle.textContent=_interimCollapseHideLabel()" in MESSAGES_JS


def test_every_locale_block_defines_the_keys_once():
    src = I18N_JS.read_text(encoding="utf-8")
    for key in KEYS:
        assert len(re.findall(rf"^\s+{key}: '", src, re.M)) == len(LOCALES), key
