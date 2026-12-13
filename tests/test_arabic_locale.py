"""Arabic (ar) locale: registration, English key parity, value shapes and plurals."""
from collections import Counter
import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest


REPO = Path(__file__).resolve().parent.parent
I18N_JS = REPO / "static" / "i18n.js"


@pytest.fixture(scope="session", autouse=True)
def test_server():
    """Localization unit tests do not require an HTTP server."""


@pytest.fixture(autouse=True)
def cleanup_test_sessions():
    """No server sessions are created by this module."""


def extract_locale_block(src: str, locale_key: str) -> str:
    start_match = re.search(rf"^\s*{re.escape(locale_key)}\s*:\s*\{{", src, re.MULTILINE)
    assert start_match, f"{locale_key} locale block not found"
    start = start_match.end() - 1
    depth = 0
    quote = None
    escape = False
    for i in range(start, len(src)):
        ch = src[i]
        if escape:
            escape = False
            continue
        if quote:
            if ch == "\\":
                escape = True
            elif ch == quote:
                quote = None
            continue
        if ch in "'\"`":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start + 1 : i]
    raise AssertionError(f"{locale_key} locale block braces are not balanced")


def locale_keys(block: str) -> list[str]:
    return re.findall(r"^\s*([a-zA-Z0-9_]+)\s*:", block, re.MULTILINE)


VALUE_RE = re.compile(r"^\s+([a-zA-Z0-9_]+):\s*(.+?)(?:,\s*$|\s*$)", re.MULTILINE)


def _src() -> str:
    return I18N_JS.read_text(encoding="utf-8")


def test_arabic_locale_block_exists():
    ar = extract_locale_block(_src(), "ar")
    assert "_lang: 'ar'" in ar
    assert "_label: 'العربية'" in ar
    assert "_speech: 'ar-SA'" in ar


def test_arabic_locale_includes_representative_translations():
    ar = extract_locale_block(_src(), "ar")
    for entry in (
        "settings_title: 'الإعدادات'",
        "settings_label_language: 'اللغة'",
        "login_title: 'تسجيل الدخول'",
        "login_placeholder: 'كلمة المرور'",
        "tab_tasks: 'المهام'",
        "tab_skills: 'المهارات'",
        "tab_memory: 'الذاكرة'",
        "empty_title: 'كيف يمكنني مساعدتك؟'",
    ):
        assert entry in ar, f"missing expected Arabic translation: {entry}"


def test_arabic_locale_matches_english_key_set():
    src = _src()
    en_keys = set(locale_keys(extract_locale_block(src, "en")))
    ar_keys = set(locale_keys(extract_locale_block(src, "ar")))
    # workspace_artifact_source_session is English-owned: every non-English
    # locale inherits it through the t() fallback (#6067).
    assert sorted(en_keys - ar_keys) == ["workspace_artifact_source_session"]
    assert sorted(ar_keys - en_keys) == []


def test_arabic_locale_has_no_duplicate_keys():
    keys = locale_keys(extract_locale_block(_src(), "ar"))
    duplicates = sorted(k for k, n in Counter(keys).items() if n > 1)
    assert not duplicates, f"Arabic locale has duplicate keys: {duplicates}"


def test_arabic_locale_keys_use_standard_indentation():
    bad = [
        line.strip()
        for line in extract_locale_block(_src(), "ar").splitlines()
        if (m := re.match(r"^(\s*)[a-zA-Z0-9_]+\s*:", line)) and len(m.group(1)) != 4
    ]
    assert bad == []


def test_arabic_callable_values_mirror_english():
    src = _src()
    arrow_re = re.compile(r"^\s*\(?[a-zA-Z_,\s]*\)?\s*=>")
    helper_re = re.compile(r"^_i18n[A-Za-z]+$")

    def callable_keys(block):
        return {
            k for k, v in VALUE_RE.findall(block)
            if arrow_re.match(v.strip()) or helper_re.match(v.strip())
        }

    assert callable_keys(extract_locale_block(src, "en")) == callable_keys(
        extract_locale_block(src, "ar")
    )


def test_arabic_locale_preserves_placeholders():
    src = _src()
    placeholder_re = re.compile(
        r"(?<!\$)\{(?:[0-9]+|[A-Za-z_][A-Za-z0-9_]*)\}|\$\{[A-Za-z_][A-Za-z0-9_]*\}"
    )
    en = dict(VALUE_RE.findall(extract_locale_block(src, "en")))
    ar = dict(VALUE_RE.findall(extract_locale_block(src, "ar")))
    mismatched = [
        k for k, en_val in en.items()
        if k in ar and "=>" not in ar[k]
        and sorted(placeholder_re.findall(en_val)) != sorted(placeholder_re.findall(ar[k]))
    ]
    assert mismatched == []


_NODE_PROBE = r"""
const fs = require('fs');
const vm = require('vm');
const ctx = {
  localStorage: { getItem: () => null, setItem: () => {} },
  document: { documentElement: {}, querySelectorAll: () => [] },
  navigator: { languages: ['en-US'] },
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8') + ';globalThis.__L = LOCALES;', ctx);
const { en, ar } = ctx.__L;
const out = {
  missing: Object.keys(en).filter((k) => !(k in ar) && k !== 'workspace_artifact_source_session'),
  typeMismatch: Object.keys(en).filter((k) => k in ar && typeof en[k] !== typeof ar[k]),
  messages: [1, 2, 3, 10, 11, 99, 100, 103].map((n) => ar.n_messages(n)),
  summaries: [1, 2, 5, 12].map((n) => ar.tool_worklog_summary('read', 'done', n)),
  failed: ar.tool_action_label('shell', 'done', '', '', true),
};
process.stdout.write(JSON.stringify(out));
"""


def test_arabic_runtime_values_and_plural_forms():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    proc = subprocess.run(
        [node, "-e", _NODE_PROBE, str(I18N_JS)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["missing"] == []
    assert out["typeMismatch"] == []
    # 1 singular, 2 dual, 3-10 plural, 11-99 singular accusative, 100 singular,
    # and n % 100 in 3..10 (e.g. 103) back to the plural form.
    assert out["messages"] == [
        "رسالة واحدة", "رسالتان", "3 رسائل", "10 رسائل",
        "11 رسالة", "99 رسالة", "100 رسالة", "103 رسائل",
    ]
    assert out["summaries"] == [
        "تمت قراءة ملف", "تمت قراءة ملفين", "تمت قراءة 5 ملفات", "تمت قراءة 12 ملفًا",
    ]
    assert out["failed"] == "تعذر تشغيل أمر"
