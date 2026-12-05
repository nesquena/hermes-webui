"""Regression coverage for #9389 — a chat opened with a link was named `https www`.

Two independent paths produced the same shape:

1. `_title_language_mismatch()` measured the writing script of the *raw*
   opener. A single URL carries roughly thirty Latin characters the user never
   typed as words, which pushed a Hangul/CJK opener past the 60% majority
   `_dominant_script()` needs; the model's correct non-Latin title was then
   rejected as `llm_language_mismatch_aux` and the local fallback ran instead.
2. The fallback split the opener on the first `.`, which is the dot in
   `https://www.example.com`, so the "sentence" became `https://www` and the
   token scan produced `https www`. `_is_generic_fallback_title()` only knew
   the string `conversation topic`, so the fragment was persisted with HTTP 200.

The link-aware strip is applied to the *user side only*: the title side keeps
every character, so a title that is a URL stays invalid.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

# Imported at module scope, not through `getattr`, so the whole file fails to
# collect if the helper disappears — a vacuous pass is worse than a red test.
from api.streaming import (  # noqa: E402
    _dominant_script,
    _fallback_title_from_exchange,
    _is_generic_fallback_title,
    _strip_urls_for_script,
    _title_language_mismatch,
)

# Synthetic version of the opener measured in the issue: two links followed by
# a Hangul request. The raw text is Latin-majority only because of the links.
KOREAN_OPENER = (
    "https://www.reddit.com/r/LocalLLaMA/comments/abc123/model_release "
    "https://github.com/searxng/searxng/issues/6819 "
    "이 모델을 데스크탑에서 돌려보고 싶은데 어떻게 설정해야 하나요?"
)
KOREAN_TITLE = "레딧 LocalLLaMA 모델 데스크탑 실행 검토"


# ── the helper ─────────────────────────────────────────────────────────────

def test_strip_removes_links_domains_and_emails():
    stripped = _strip_urls_for_script(KOREAN_OPENER)
    assert "reddit.com" not in stripped
    assert "github.com" not in stripped
    assert "http" not in stripped
    assert "이 모델을" in stripped

    assert "github.com" not in _strip_urls_for_script("see docs.github.com/en/rest for this")
    assert "example.com" not in _strip_urls_for_script("mail longaddress@example.com today")
    assert "longaddress" not in _strip_urls_for_script("mail longaddress@example.com today")


def test_strip_leaves_prose_untouched():
    for text in (
        "Uber bloqueou minha conta",
        "How do I fix this Python bug?",
        "i.e. this one, e.g. that one",
    ):
        assert _strip_urls_for_script(text) == text


# ── (a) the script guard no longer reads link characters as language ───────

def test_links_flip_the_raw_script_tally_but_not_the_stripped_one():
    # The mechanism from the issue: the raw opener is Latin-majority, the text
    # the user actually wrote is not.
    assert _dominant_script(KOREAN_OPENER) == "latin"
    assert _dominant_script(_strip_urls_for_script(KOREAN_OPENER)) == "cjk"


def test_link_heavy_korean_opener_accepts_the_korean_title():
    assert _title_language_mismatch(KOREAN_OPENER, KOREAN_TITLE) is False


def test_link_only_latin_opener_still_rejects_a_korean_title():
    # Stripping links must not switch the cross-script guard off: with no prose
    # left there is nothing to accept a non-Latin title against.
    opener = "https://www.example.com/a-b https://github.com/owner/repo"
    assert _title_language_mismatch(opener, KOREAN_TITLE) is True


# ── (b) the fallback no longer builds a title out of the URL ────────────────

@pytest.mark.parametrize(
    "opener",
    [
        "https://www.example.com/x",
        "https://github.com/owner/repo",
        "https://example.com",
        "www.example.com/x",
        "https://www.example.com/x !!!",
    ],
)
def test_fallback_never_returns_a_url_fragment(opener):
    title = _fallback_title_from_exchange(opener, "Sure, here you go.")
    assert title != "https www"
    if title is not None:
        assert "http" not in title.lower()
        assert "https" not in title.lower()
    # Link-only openers now fall through to the existing generic label, which
    # the routes already refuse to persist; anything else must not be generic.
    assert title in (None, "Conversation topic")


def test_fallback_still_names_a_link_plus_question():
    title = _fallback_title_from_exchange(
        "https://github.com/owner/phonetrack how do I install this tracker?",
        "Run the compose file.",
    )
    # Same title as the same question asked without the link.
    assert title == _fallback_title_from_exchange("how do I install this tracker?", "")
    assert title == "how install tracker"


# ── (c) URL-shaped candidates are generic, real topics are not ─────────────

@pytest.mark.parametrize(
    "title",
    ["https", "www", "https www", "https github", "https example", "Conversation topic"],
)
def test_url_shaped_titles_are_generic(title):
    assert _is_generic_fallback_title(title) is True


@pytest.mark.parametrize(
    "title",
    ["Uber bloqueou minha conta", "PhoneTrack install on Galaxy", "GitHub Issue Triage"],
)
def test_real_topics_are_not_generic(title):
    assert _is_generic_fallback_title(title) is False


# ── (d) prose-only openers keep today's behavior ───────────────────────────

def test_prose_opener_keeps_dominant_script_and_fallback():
    opener = "How do I fix this Python bug in my code?"
    assert _dominant_script(opener) == "latin"
    # Pre-#9389 output for this prose opener, unchanged by the URL strip.
    assert _fallback_title_from_exchange(opener, "Check the traceback.") == "How fix Python bug"
    assert _fallback_title_from_exchange("Uber bloqueou minha conta. Preciso de ajuda", "") == (
        "Uber bloqueou minha conta"
    )
    # A dotted product name is prose, not a link: it must survive the strip and
    # must not be mistaken for a bare host.
    assert _strip_urls_for_script("How do I fix this Node.js bug?") == (
        "How do I fix this Node.js bug?"
    )
    assert _is_generic_fallback_title("Node.js") is False


def test_non_latin_prose_opener_keeps_fallback():
    # No Latin tokens in the head, so the pre-existing placeholder stands.
    assert _fallback_title_from_exchange("이 모델을 어떻게 설정하나요", "") == "Conversation topic"
