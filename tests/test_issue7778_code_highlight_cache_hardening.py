"""#7778 cache hardening: language keys, UTF-8 budget, and empty-cache cost.

These tests execute the real cache helpers from ``static/ui.js`` in Node.  The
language cases reproduce the ``language-c++`` truncation; the budget cases
exercise the real writer's overwrite/eviction accounting; the empty-cache case
counts DOM queries rather than inferring the short-circuit from source text.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent.resolve()
UI_JS_PATH = REPO_ROOT / "static" / "ui.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(
    NODE is None or not UI_JS_PATH.exists(),
    reason="node or static/ui.js unavailable",
)


_DRIVER_SRC = r"""
const fs = require('fs');
const uiSrc = fs.readFileSync(process.argv[2], 'utf8');

function extractFunc(name) {
  const start = uiSrc.indexOf('function ' + name + '(');
  if (start < 0) return '';
  const rest = uiSrc.slice(start + 1);
  const nextFunction = rest.search(/\n(?:async\s+)?function\s+/);
  return nextFunction < 0 ? uiSrc.slice(start) : uiSrc.slice(start, start + 1 + nextFunction);
}
function sliceDecl(name) {
  const start = uiSrc.indexOf('const ' + name + '=');
  if (start < 0) return '';
  const end = uiSrc.indexOf('\n', start);
  return uiSrc.slice(start, end < 0 ? uiSrc.length : end);
}

const _CODE_HIGHLIGHT_TOKEN_RE = /<span\b[^>]*\bclass="[^"]*\btoken\b/i;
const _CODE_HIGHLIGHT_CACHE_MAX = 512;
const _CODE_HIGHLIGHT_CACHE_MAX_BYTES = 1048576;
const _codeHighlightCache = new Map();
let _codeHighlightCacheBytes = 0;

for (const name of [
  '_codeHighlightCacheKey', '_writeCodeHighlightCache',
  '_applyCachedCodeHighlights', '_prismGrammarSignature',
  '_codeHighlightLanguage', '_codeHighlightCacheUtf8Bytes',
]) {
  const fn = extractFunc(name);
  if (fn) eval(fn);
}

function makeBlock(cls, text, html) {
  const pre = {
    nodeName: 'PRE', className: cls, _attrs: {},
    hasAttribute(n) { return Object.prototype.hasOwnProperty.call(this._attrs, n); },
    setAttribute(n, v) { this._attrs[n] = String(v); },
  };
  return {
    nodeName: 'CODE', className: cls, textContent: text,
    _innerHTML: html, dataset: {}, parentElement: pre,
    get innerHTML() { return this._innerHTML; },
    set innerHTML(v) { this._innerHTML = String(v); },
  };
}
function resetCache() {
  _codeHighlightCache.clear();
  _codeHighlightCacheBytes = 0;
}
function tokenHtml(text) {
  return '<span class="token keyword">' + text + '</span>';
}
function entryBytes(block) {
  return Buffer.byteLength(_codeHighlightCacheKey(block), 'utf8')
    + Buffer.byteLength(block.innerHTML, 'utf8');
}
function apply(block, onQuery) {
  return _applyCachedCodeHighlights({
    querySelectorAll() {
      if (onQuery) onQuery();
      return [block];
    },
  });
}

const out = {};

// Same source, different language tokens must occupy different keys.  C++
// must be recognized as a complete token and normalized to cpp.
const c = makeBlock('language-c', 'int x;', '');
const cpp = makeBlock('language-c++', 'int x;', '');
const upperCpp = makeBlock('prefix language-C++ suffix', 'int x;', '');
const canonicalCpp = makeBlock('language-cpp', 'int x;', '');
out.cKey = _codeHighlightCacheKey(c);
out.cppKey = _codeHighlightCacheKey(cpp);
out.upperCppKey = _codeHighlightCacheKey(upperCpp);
out.canonicalCppKey = _codeHighlightCacheKey(canonicalCpp);

// A cached C++ block must hit a case-varied C++ block, and both <code> and
// <pre> must normalize to language-cpp without leaving a stray plus token.
resetCache();
const cppSeed = makeBlock('language-c++', 'int x;', tokenHtml('int') + ' x;');
_writeCodeHighlightCache(cppSeed);
const cppHit = makeBlock('language-C++', 'int x;', '');
cppHit.parentElement.className = 'language-C++';
out.cppCaseApplied = apply(cppHit);
out.cppCaseCodeClass = cppHit.className;
out.cppCasePreClass = cppHit.parentElement.className;
out.cppCaseHtml = cppHit.innerHTML;

// cpp and c++ are aliases under the shared language rule.
resetCache();
const canonicalSeed = makeBlock('language-cpp', 'int x;', tokenHtml('int') + ' x;');
_writeCodeHighlightCache(canonicalSeed);
const aliasHit = makeBlock('language-c++', 'int x;', '');
out.cppAliasApplied = apply(aliasHit);
out.cppAliasCodeClass = aliasHit.className;

// Two individually-admissible ~520 KB key+html UTF-8 entries cannot coexist
// in 1 MiB once the key's full textContent is included in the charge.
resetCache();
const budgetA = makeBlock('language-a', 'é'.repeat(260000), '');
budgetA.innerHTML = tokenHtml('é'.repeat(260000));
const budgetB = makeBlock('language-b', 'é'.repeat(260000), '');
budgetB.innerHTML = tokenHtml('é'.repeat(260000));
_writeCodeHighlightCache(budgetA);
_writeCodeHighlightCache(budgetB);
out.budget = {
  size: _codeHighlightCache.size,
  hasA: _codeHighlightCache.has(_codeHighlightCacheKey(budgetA)),
  hasB: _codeHighlightCache.has(_codeHighlightCacheKey(budgetB)),
  bytes: _codeHighlightCacheBytes,
  expectedBytes: entryBytes(budgetB),
};

// A single oversized value is rejected before eviction and leaves the
// existing entry object and byte count untouched.
resetCache();
const small = makeBlock('language-small', 'ok', tokenHtml('ok'));
_writeCodeHighlightCache(small);
const smallEntry = _codeHighlightCache.get(_codeHighlightCacheKey(small));
const smallBytes = entryBytes(small);
const huge = makeBlock('language-huge', 'é'.repeat(525000), '');
huge.innerHTML = tokenHtml('é'.repeat(525000));
_writeCodeHighlightCache(huge);
out.oversized = {
  size: _codeHighlightCache.size,
  smallPreserved: _codeHighlightCache.get(_codeHighlightCacheKey(small)) === smallEntry,
  hugePresent: _codeHighlightCache.has(_codeHighlightCacheKey(huge)),
  bytes: _codeHighlightCacheBytes,
  expectedBytes: smallBytes,
};

// Overwrite subtracts the old value, refreshes FIFO order, and a later write
// evicts the true oldest entry while keeping the refreshed one.
resetCache();
const overwriteA = makeBlock('language-a', 'a'.repeat(200000), '');
overwriteA.innerHTML = tokenHtml('a'.repeat(200000));
const overwriteB = makeBlock('language-b', 'b'.repeat(200000), '');
overwriteB.innerHTML = tokenHtml('b'.repeat(200000));
_writeCodeHighlightCache(overwriteA);
_writeCodeHighlightCache(overwriteB);
overwriteA.innerHTML = tokenHtml('a'.repeat(100000));
_writeCodeHighlightCache(overwriteA);
out.overwrite = {
  bytesAfterOverwrite: _codeHighlightCacheBytes,
  expectedAfterOverwrite:
    entryBytes(overwriteA) + entryBytes(overwriteB),
  orderAfterOverwrite: Array.from(_codeHighlightCache.keys()).map(k => k.split('\0')[0]).join(','),
};
const overwriteC = makeBlock('language-c', 'c'.repeat(300000), '');
overwriteC.innerHTML = tokenHtml('c'.repeat(300000));
_writeCodeHighlightCache(overwriteC);
out.overwrite.afterThirdWrite = {
  size: _codeHighlightCache.size,
  hasA: _codeHighlightCache.has(_codeHighlightCacheKey(overwriteA)),
  hasB: _codeHighlightCache.has(_codeHighlightCacheKey(overwriteB)),
  hasC: _codeHighlightCache.has(_codeHighlightCacheKey(overwriteC)),
  bytes: _codeHighlightCacheBytes,
  expectedBytes:
    entryBytes(overwriteA) + entryBytes(overwriteC),
};

// Empty cache returns before touching the DOM.
resetCache();
let emptyQueries = 0;
out.empty = {
  applied: _applyCachedCodeHighlights({
    querySelectorAll() { emptyQueries++; return []; },
  }),
  queries: emptyQueries,
};

// The existing entry cap remains in force after byte accounting is added.
resetCache();
for (let i = 0; i < 513; i++) {
  const block = makeBlock('language-cap-' + i, 'x', tokenHtml('x'));
  _writeCodeHighlightCache(block);
}
out.entryCap = {
  size: _codeHighlightCache.size,
  firstPresent: _codeHighlightCache.has('\0x') || _codeHighlightCache.has('cap-0\0x'),
  lastPresent: Array.from(_codeHighlightCache.keys()).some(k => k.indexOf('cap-512\0') === 0),
};

// Without TextEncoder, accounting falls back to UTF-16 string length.
resetCache();
const RealTextEncoder = global.TextEncoder;
global.TextEncoder = undefined;
const fallback = makeBlock('language-fallback', 'é', tokenHtml('é'));
_writeCodeHighlightCache(fallback);
out.fallback = {
  bytes: _codeHighlightCacheBytes,
  expectedBytes: _codeHighlightCacheKey(fallback).length + fallback.innerHTML.length,
};
global.TextEncoder = RealTextEncoder;

console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def driver_path(tmp_path_factory):
    path = tmp_path_factory.mktemp("code_cache_hardening_7778") / "driver.js"
    path.write_text(_DRIVER_SRC, encoding="utf-8")
    return path


def _run(driver_path) -> dict:
    result = subprocess.run(
        [NODE, str(driver_path), str(UI_JS_PATH)],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if result.returncode != 0:
        raise AssertionError(f"node driver failed: {result.stderr}")
    return json.loads(result.stdout)


def test_language_key_keeps_complete_cpp_token_and_normalizes_case(driver_path):
    out = _run(driver_path)
    assert out["cKey"] != out["cppKey"], (
        "C and C++ with identical source collapsed into the same cache key"
    )
    assert out["cppKey"].startswith("cpp\0"), (
        f"language-c++ did not normalize to cpp: {out['cppKey'].split(chr(0))[0]!r}"
    )
    assert out["upperCppKey"] == out["canonicalCppKey"], (
        "case-varied C++ and canonical cpp did not share the normalized key"
    )


def test_cpp_cache_hit_normalizes_code_and_pre_without_truncation(driver_path):
    out = _run(driver_path)
    assert out["cppCaseApplied"] == 1, "the case-varied C++ block missed its cache entry"
    assert out["cppCaseCodeClass"] == "language-cpp", (
        f"code class was truncated or malformed: {out['cppCaseCodeClass']!r}"
    )
    assert out["cppCasePreClass"] == "language-cpp", (
        f"pre class was truncated or malformed: {out['cppCasePreClass']!r}"
    )
    assert out["cppCaseHtml"] == '<span class="token keyword">int</span> x;'


def test_cpp_and_cpp_alias_share_a_cache_entry(driver_path):
    out = _run(driver_path)
    assert out["cppAliasApplied"] == 1, "language-c++ did not hit a language-cpp entry"
    assert out["cppAliasCodeClass"] == "language-cpp"


def test_total_utf8_budget_evicts_fifo_and_tracks_bytes(driver_path):
    out = _run(driver_path)
    budget = out["budget"]
    assert budget["size"] == 1, f"1 MiB budget retained {budget['size']} oversized-total entries"
    assert budget["hasA"] is False and budget["hasB"] is True, (
        "FIFO eviction did not remove the oldest entry"
    )
    assert budget["bytes"] == budget["expectedBytes"], (
        f"byte accounting is {budget['bytes']}, expected {budget['expectedBytes']}"
    )
    assert budget["bytes"] <= 1048576


def test_single_oversized_entry_is_rejected_without_evicting_existing(driver_path):
    out = _run(driver_path)
    oversized = out["oversized"]
    assert oversized["size"] == 1, "an oversized single entry was admitted"
    assert oversized["smallPreserved"] is True, "the existing entry was evicted or rewritten"
    assert oversized["hugePresent"] is False, "the oversized entry was cached"
    assert oversized["bytes"] == oversized["expectedBytes"], (
        "rejecting an oversized entry changed the byte accounting"
    )


def test_overwrite_recalculates_bytes_and_refreshes_fifo_order(driver_path):
    out = _run(driver_path)
    overwrite = out["overwrite"]
    assert overwrite["bytesAfterOverwrite"] == overwrite["expectedAfterOverwrite"], (
        "overwrite did not subtract the previous UTF-8 byte length"
    )
    assert overwrite["orderAfterOverwrite"] == "b,a", (
        "overwrite did not refresh FIFO insertion order"
    )
    third = overwrite["afterThirdWrite"]
    assert third["size"] == 2
    assert third["hasA"] is True and third["hasB"] is False and third["hasC"] is True, (
        "the later write did not evict the true oldest entry"
    )
    assert third["bytes"] == third["expectedBytes"], (
        "eviction did not subtract the evicted entry's UTF-8 byte length"
    )


def test_empty_cache_returns_before_querying_the_dom(driver_path):
    out = _run(driver_path)
    assert out["empty"] == {"applied": 0, "queries": 0}, (
        f"empty cache performed DOM traversal: {out['empty']!r}"
    )


def test_existing_entry_cap_still_applies(driver_path):
    out = _run(driver_path)
    assert out["entryCap"]["size"] == 512
    assert out["entryCap"]["firstPresent"] is False
    assert out["entryCap"]["lastPresent"] is True


def test_utf8_accounting_falls_back_to_string_length(driver_path):
    out = _run(driver_path)
    assert out["fallback"]["bytes"] == out["fallback"]["expectedBytes"], (
        "TextEncoder fallback did not use string length"
    )
