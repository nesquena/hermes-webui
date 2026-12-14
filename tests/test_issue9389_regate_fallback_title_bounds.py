"""Regate for #9389 — narrow two over-broad matches, keep the link repairs.

Review request (2026-12-14T08:36:02Z) at head bf7e2f14c:

1. ``_URL_SHAPED_FALLBACK_RE`` treated ``HTTP request debugging`` and
   ``HTTPS certificate renewal`` as URL fragments. With the title model
   unavailable, ``generate_session_title_for_session()`` returned no title for
   both, while current master returns their meaningful local titles and the
   manual regenerate caller maps the empty result to its 422 path.
2. ``_BARE_HOST_RE`` removed the ``example.com`` prefix from
   ``example.company``, so ``_fallback_title_from_exchange()`` returned
   ``pany`` where master returns ``example``.

Both #9389 repairs that were already accepted (link-heavy Korean opener,
URL-only opener) must survive, and real hrefs must keep being stripped.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import api.profiles as profiles_api  # noqa: E402
import api.streaming as streaming  # noqa: E402
from api.streaming import (  # noqa: E402
    _fallback_title_from_exchange,
    _is_generic_fallback_title,
    _strip_urls_for_script,
)


class _ProfileEnv:
    def __enter__(self):
        return None

    def __exit__(self, exc_type, exc, tb):
        return False


def _generate(opener: str, monkeypatch):
    """Drive the real generator with the title model unavailable."""
    monkeypatch.setattr(
        profiles_api, "profile_env_for_background_worker", lambda *a, **k: _ProfileEnv()
    )
    monkeypatch.setattr(streaming, "_aux_title_generation_enabled", lambda: True)
    monkeypatch.setattr(
        streaming, "_generate_llm_session_title_via_aux", lambda *a, **k: (None, "llm_empty", "")
    )
    session = MagicMock()
    session.messages = [
        {"role": "user", "content": opener},
        {"role": "assistant", "content": "Run the compose file."},
    ]
    session.session_id = "regate9389titles"
    return streaming.generate_session_title_for_session(session)


# ── (1) ordinary HTTP/HTTPS prose keeps its title ──────────────────────────

@pytest.mark.parametrize(
    "opener",
    ["HTTP request debugging", "HTTPS certificate renewal"],
)
def test_meaningful_http_topic_keeps_its_local_title(opener, monkeypatch):
    title, reason, _raw = _generate(opener, monkeypatch)
    # Measured on current master (abf27bf75) for the same two openers.
    assert title == opener
    assert reason == "local_summary:llm_empty"


# ── (2) a longer host suffix is not partially stripped ─────────────────────

def test_longer_host_suffix_is_not_partially_stripped():
    # `example.com` is a prefix of `example.company`; stripping it leaves `pany`.
    assert _strip_urls_for_script("example.company") == "example.company"
    assert _strip_urls_for_script("What is example.company about?") == "What is example.company about?"
    # Measured on current master: the first dot ends the local-title sentence.
    assert _fallback_title_from_exchange("example.company", "") == "example"
    assert _fallback_title_from_exchange("What is example.company about?", "") == "What example"


# ── controls: the accepted #9389 repairs and legitimate stripping ──────────

@pytest.mark.parametrize("title", ["https", "www", "https www", "https github", "https example"])
def test_scheme_fragments_stay_generic(title):
    assert _is_generic_fallback_title(title) is True


def test_url_only_opener_still_yields_no_title(monkeypatch):
    title, _reason, _raw = _generate("https://www.example.com/x", monkeypatch)
    assert title is None


def test_real_hrefs_are_still_stripped():
    assert "github.com" not in _strip_urls_for_script("see docs.github.com/en/rest for this")
    # A genuine multi-label host must lose nothing to the new suffix boundary.
    assert _strip_urls_for_script("see example.co.uk now") == "see   now"
    assert _fallback_title_from_exchange("example.com", "") == "Conversation topic"


def test_korean_opener_still_falls_back_to_the_placeholder(monkeypatch):
    title, _reason, _raw = _generate("이 모델을 어떻게 설정하나요", monkeypatch)
    assert title is None


def test_prose_openers_are_unchanged():
    assert (
        _fallback_title_from_exchange("How do I fix this Python bug in my code?", "Check the traceback.")
        == "How fix Python bug"
    )
    assert _is_generic_fallback_title("Node.js") is False
    assert _strip_urls_for_script("How do I fix this Node.js bug?") == "How do I fix this Node.js bug?"
