"""Regression coverage for #9389 — a link-led opener makes the language guard
read the link's Latin characters as conversation text, so a correct non-Latin
title is rejected and the local fallback names the chat after a URL fragment
(`https www`, `https github`).

Two independent mechanisms produce the same shape:

1. `_title_language_mismatch()` tallies the script of the *raw* opener. A single
   URL carries ~30 Latin characters, which can push a CJK/Hangul opener past the
   60% majority the classifier needs, so the title is rejected as
   `llm_language_mismatch_aux`.
2. `_fallback_title_from_exchange()` splits the opener on the first `.`, which
   is the dot in `https://www.example.com`, so the "sentence" becomes
   `https://www` and the Latin token scan yields `https www`.

The fix strips links (and bare domains/paths) before the script tally — never
from the title side — makes the fallback builder URL aware, and refuses to
persist a URL-shaped candidate.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


# ── mechanism 1: the script tally must ignore link characters ───────────────

KOREAN_WITH_LINKS = (
    "https://www.reddit.com/r/LocalLLaMA/comments/abc123/model_runs_local "
    "https://github.com/searxng/searxng/issues/6819 "
    "모델 데스크탑 실행 검토 중인데 어떻게 생각해?"
)


def test_link_heavy_korean_opener_is_cjk_dominant():
    """Links must not vote on the conversation's script."""
    from api.streaming import _dominant_script, _strip_links_for_script_tally

    assert _dominant_script(_strip_links_for_script_tally(KOREAN_WITH_LINKS)) == "cjk", (
        "the raw opener's Latin characters come from URLs the user never typed "
        "as words; after stripping links the Hangul text is the only signal"
    )


def test_correct_korean_title_is_accepted_for_a_link_led_opener():
    """The reporter's exact class: a correct Hangul title rejected because the
    opener's links flipped the classification to latin."""
    from api.streaming import _title_language_mismatch

    assert _title_language_mismatch(
        KOREAN_WITH_LINKS, "Reddit LocalLLaMA 모델 데스크탑 실행 검토"
    ) is False, (
        "the model returned the correct script; rejecting it is what forced the "
        "URL-shaped fallback title"
    )


def test_link_only_latin_opener_still_rejects_a_korean_title():
    """The guard must not simply switch off: a genuinely Latin opener keeps
    rejecting a Korean title."""
    from api.streaming import _title_language_mismatch

    latin_opener = (
        "https://www.reddit.com/r/LocalLLaMA/comments/abc123/model_runs_local "
        "https://github.com/searxng/searxng/issues/6819"
    )
    assert _title_language_mismatch(
        latin_opener, "모델 데스크탑 실행 검토"
    ) is True


def test_mixed_link_opener_does_not_fall_back_to_the_raw_text():
    """A link plus prose is still prose: the strip must not hand the tally back
    to the raw text just because some Latin survives in the user's own words."""
    from api.streaming import _title_language_mismatch

    opener = (
        "https://github.com/owner/phonetrack "
        "갤럭시 삼성 메시지 PhoneTrack 수신 문제"
    )
    assert _title_language_mismatch(
        opener, "갤럭시 삼성 메시지 PhoneTrack 수신 문제"
    ) is False, (
        "the opener's own Hangul and its borrowed product name are the same "
        "balance as the title, so the title is on-script"
    )


# ── mechanism 2: the fallback builder must be URL aware ─────────────────────

@pytest.mark.parametrize(
    "opener, expected",
    [
        ("https://github.com/owner/phonetrack", "phonetrack"),
        ("https://github.com/searxng/searxng/issues/6819", "searxng"),
        ("https://www.reddit.com/r/SomeSub/comments/abc", "SomeSub"),
        (
            "https://www.reddit.com/r/SomeSub/comments/abc/s/xyz987randomid",
            "SomeSub",
        ),
    ],
)
def test_fallback_names_the_link_topic_not_a_url_fragment(opener, expected):
    from api.streaming import _fallback_title_from_exchange

    got = _fallback_title_from_exchange(opener, "")
    assert got is not None
    assert "https" not in got.lower(), f"fallback still URL shaped: {got!r}"
    assert "www" not in got.lower(), f"fallback still URL shaped: {got!r}"
    assert expected.lower() in got.lower(), (
        f"expected the link's topic segment {expected!r}, got {got!r}"
    )


def test_fallback_keeps_prose_when_the_opener_has_a_link_and_text():
    from api.streaming import _fallback_title_from_exchange

    got = _fallback_title_from_exchange(
        "https://github.com/searxng/searxng/issues/6819 check this compose setup",
        "",
    )
    assert got is not None
    assert "https" not in got.lower()
    assert "compose" in got.lower(), f"the prose was dropped: {got!r}"


# ── mechanism 3: a URL-shaped candidate is never persisted ─────────────────

@pytest.mark.parametrize(
    "candidate",
    [
        "https www",
        "https github",
        "https example",
        "https://www.example.com/x",
        "www.example.com",
        "https example.com",
    ],
)
def test_url_shaped_titles_are_refused(candidate):
    from api.streaming import _is_generic_fallback_title

    assert _is_generic_fallback_title(candidate) is True, (
        f"{candidate!r} is a URL fragment, not a title; leaving the title "
        "unsettled is better than locking in the fragment"
    )


@pytest.mark.parametrize(
    "candidate",
    [
        "SearXNG 이슈 6819 Compose 적용 가능성 확인",
        "GitHub Issue Triage",
        "phonetrack",
    ],
)
def test_real_titles_are_not_refused(candidate):
    from api.streaming import _is_generic_fallback_title

    assert _is_generic_fallback_title(candidate) is False


# ── review round 2: a link with no word-like segment stays unsettled ───────
#
# The first round used any non-noise path segment, so common links were named
# after an opaque id or a scaffolding word (`dQw4w9WgXcQ`, `status`, `abs`,
# `item`, a 40-character document id). Only a segment the author wrote with
# separators reads like words; the GitHub repository and subreddit shapes keep
# their own rules. Everything else returns None — an unsettled title is better
# than a fragment.

LINK_ONLY_CASES = [
    ("https://youtu.be/dQw4w9WgXcQ", None),
    ("https://x.com/someuser/status/1862345678901234567", None),
    (
        "https://docs.google.com/document/d/"
        "1A2b3C4d5E6f7G8h9I0jKlMnOpQrStUvWxYz_-abcd/edit",
        None,
    ),
    ("https://arxiv.org/abs/2411.01234", None),
    ("https://news.ycombinator.com/item?id=41234567", None),
    (
        "https://notion.so/team/Q4-Roadmap-3f2a9c1b7d8e4f5a9b0c1d2e3f4a5b6c",
        "Q4 Roadmap",
    ),
    ("https://github.com/nesquena/hermes-webui/pull/9394", "hermes-webui"),
    (
        "https://stackoverflow.com/questions/1234567/how-to-merge-two-dicts",
        "how to merge two dicts",
    ),
]


@pytest.mark.parametrize("opener, expected", LINK_ONLY_CASES)
def test_link_only_fallback_uses_only_word_like_segments(opener, expected):
    from api.streaming import _fallback_title_from_exchange

    assert _fallback_title_from_exchange(opener, "") == expected


def test_bare_domain_with_a_generic_suffix_does_not_flip_a_korean_opener():
    """`cs.stanford.edu` is a host too: the fixed TLD list missed `.edu` and
    left the host's Latin letters voting, so a correct Korean title was
    rejected as a language mismatch."""
    from api.streaming import _title_language_mismatch

    opener = "cs.stanford.edu/projects/foo 이 프로젝트 어떻게 생각해?"
    assert _title_language_mismatch(opener, "스탠포드 프로젝트 검토") is False


# ── review round 2: the link stripper's ordering and boundaries ────────────


def test_email_is_removed_whole_before_the_domain_rule():
    from api.streaming import _strip_links_for_script_tally, _title_language_mismatch

    opener = "longaddress@example.com 이 메일 확인해줘"
    stripped = _strip_links_for_script_tally(opener)
    assert "longaddress" not in stripped, f"email local part survived: {stripped!r}"
    assert _title_language_mismatch(opener, "이 메일 확인") is False


def test_a_long_suffix_is_not_cut_into_a_domain_fragment():
    from api.streaming import _strip_links_for_script_tally, _fallback_title_from_exchange

    stripped = _strip_links_for_script_tally("example.company/project 이거 봐줘")
    assert "pany" not in stripped, f"partial host suffix survived: {stripped!r}"
    assert _fallback_title_from_exchange("example.company/project", "") is None


def test_markdown_link_does_not_eat_following_prose():
    from api.streaming import _strip_links_for_script_tally, _title_language_mismatch

    opener = "[link](https://example.com)请帮我分析这个问题"
    stripped = _strip_links_for_script_tally(opener)
    assert "请帮我分析这个问题" in stripped, f"the request was eaten: {stripped!r}"
    assert _title_language_mismatch(opener, "分析这个问题") is False


def test_agent_route_refuses_a_url_shaped_model_reply(monkeypatch):
    """The fallback was already refused; a model reply that is a URL must be
    refused on the generation path too, or 'Regenerate title' persists it."""
    from api import streaming

    monkeypatch.setattr(streaming, "_get_aux_title_config", lambda: {})
    monkeypatch.setattr(
        streaming,
        "generate_title_raw_via_agent",
        lambda *a, **k: ("https://www.example.com/x", "llm_stub"),
    )

    title, status, _ = streaming._generate_llm_session_title_for_agent(
        object(), "hello", "hi"
    )

    assert title is None
    assert status == "llm_invalid"


def test_aux_route_refuses_a_url_shaped_model_reply(monkeypatch):
    from api import streaming

    monkeypatch.setattr(streaming, "_get_aux_title_config", lambda: {})
    monkeypatch.setattr(
        streaming,
        "generate_title_raw_via_aux",
        lambda *a, **k: ("https://www.example.com/x", "llm_stub"),
    )

    title, status, _ = streaming._generate_llm_session_title_via_aux("hello", "hi")

    assert title is None
    assert status == "llm_invalid_aux"


# ── review round 3: the host policy covers every suffix, not a fixed list ──
#
# The refusal policy for a generated title used a fixed suffix list, so a bare
# host outside that list (`cs.stanford.edu`, `example.company`) became a
# settled title: the regenerate route persisted it, a reload returned it, and
# both automatic routes saved it with llm_title_generated=True. The host rule
# is now the same complete-host rule the user-side stripper uses, so a suffix
# is not a whitelist question.

# Suffixes outside the old fixed list, plus the ones that were already listed.
#
# `example.company` used to sit here as a bare two-label name. Review round 4
# made a bare `word.word` ambiguous (`Promise.all` and `example.com` are the
# same shape), so a bare two-label name is refused only on a known host suffix.
# The suffix-outside-the-list coverage is kept at full strength through a name
# that carries extra evidence: 3+ labels (`cs.stanford.edu`) or a path
# (`example.company/how-to-merge-two-dicts`). A bare `example.company` is now
# the accepted cheaper mistake — see
# `test_a_bare_two_label_name_off_the_known_suffixes_is_kept`.
OUTSIDE_OLD_SUFFIX_LIST = [
    "cs.stanford.edu",
    "example.company/how-to-merge-two-dicts",
]

# Hosts that were already refused by the old fixed list.
ALREADY_REFUSED_SUFFIXES = [
    "example.com",
    "docs.example.org",
]

# A dotted title that is NOT a host and must stay usable.
LEGITIMATE_DOTTED_TITLES = [
    "Node.js",
    "config.yaml",
    "README.md",
    "iPhone 15 Pro",
    "v1.2.3",
    "SearXNG 이슈",
]


@pytest.mark.parametrize("host", OUTSIDE_OLD_SUFFIX_LIST + ALREADY_REFUSED_SUFFIXES)
def test_bare_host_outside_the_old_suffix_list_is_refused(host):
    """The suffix policy is a host rule, not a whitelist."""
    from api.streaming import _is_generic_fallback_title, _is_url_shaped_title

    assert _is_url_shaped_title(host) is True, (
        f"{host!r} is a bare host; it names nothing"
    )
    assert _is_generic_fallback_title(host) is True


@pytest.mark.parametrize("title", LEGITIMATE_DOTTED_TITLES)
def test_legitimate_dotted_titles_are_not_refused(title):
    """A filename or product name that only looks like a host stays usable."""
    from api.streaming import _is_generic_fallback_title, _is_url_shaped_title

    assert _is_url_shaped_title(title) is False, (
        f"{title!r} is not a host and must not be refused"
    )
    assert _is_generic_fallback_title(title) is False


@pytest.mark.parametrize("host", OUTSIDE_OLD_SUFFIX_LIST)
def test_regenerate_refuses_a_bare_host_outside_the_old_suffix_list(monkeypatch, host):
    """The manual regenerate route must not persist a bare host.

    The opener is a link with no word-like segment, so the local fallback has
    no topic to offer either: the model reply is the only candidate, and a
    bare host must not become the title.
    """
    from api import streaming

    class _ProfileEnv:
        def __enter__(self):
            return None

        def __exit__(self, exc_type, exc, tb):
            return False

    import api.profiles as profiles_api

    monkeypatch.setattr(
        profiles_api, "profile_env_for_background_worker", lambda *a, **k: _ProfileEnv()
    )
    monkeypatch.setattr(
        streaming, "_aux_title_generation_enabled", lambda: True
    )
    # The model answers with the bare host.
    monkeypatch.setattr(
        streaming, "generate_title_raw_via_aux", lambda *a, **k: (host, "llm_stub")
    )

    class _Session:
        session_id = "sid-9389"
        title = "Untitled"
        messages = [
            {"role": "user", "content": "cs.stanford.edu/projects/foo"},
            {"role": "assistant", "content": ""},
        ]

    title, status, _raw = streaming.generate_session_title_for_session(_Session())

    assert title is None, f"{host!r} must not become the title"
    assert status in ("llm_invalid_aux", "llm_empty_title", "empty_title"), status


@pytest.mark.parametrize("host", OUTSIDE_OLD_SUFFIX_LIST)
def test_regenerate_refuses_a_bare_host_and_the_session_keeps_its_title(
    monkeypatch, tmp_path, host
):
    """A refused host must not overwrite the stored title, on disk either.

    The regenerate path persists through the same helper the sidebar uses, so
    this drives the real route, the real persistence helper and a real
    save/reload: the session that comes back from disk must still carry the
    previous title, not the bare host.
    """
    from api import models, routes, streaming

    class _ProfileEnv:
        def __enter__(self):
            return None

        def __exit__(self, exc_type, exc, tb):
            return False

    import api.profiles as profiles_api

    monkeypatch.setattr(
        profiles_api, "profile_env_for_background_worker", lambda *a, **k: _ProfileEnv()
    )
    monkeypatch.setattr(streaming, "_aux_title_generation_enabled", lambda: True)
    monkeypatch.setattr(
        streaming, "generate_title_raw_via_aux", lambda *a, **k: (host, "llm_stub")
    )

    # Real save/reload against a scratch session store.
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)

    from api.models import Session

    sid = "sid-9389-reload"
    session = Session(sid)
    session.messages = [
        {"role": "user", "content": "cs.stanford.edu/projects/foo"},
        {"role": "assistant", "content": ""},
    ]
    session.title = "Previous title"
    session.save(touch_updated_at=False)

    monkeypatch.setattr(
        routes, "_get_or_materialize_session", lambda s: session
    )

    # Drive the real route so the persistence helper is exercised.
    import io as _io
    import json as _json
    from urllib.parse import urlparse

    class _Handler:
        def __init__(self, raw: bytes):
            self.status = None
            self.sent_headers = []
            self.body = bytearray()
            self.wfile = self
            self.rfile = _io.BytesIO(raw)
            self.headers = {"Content-Length": str(len(raw))}
            self.request = None

        def send_response(self, status):
            self.status = status

        def send_header(self, name, value):
            self.sent_headers.append((name, value))

        def end_headers(self):
            pass

        def write(self, data):
            self.body.extend(data)

        def header(self, name):
            for key, value in self.sent_headers:
                if key.lower() == name.lower():
                    return value
            return None

        def json_body(self):
            return _json.loads(bytes(self.body).decode("utf-8"))

    raw = _json.dumps({"session_id": sid}).encode("utf-8")
    handler = _Handler(raw)
    routes.handle_post(
        handler, urlparse("http://localhost/api/session/title/regenerate")
    )

    assert handler.status == 422, (
        f"a bare host must not be persisted, got {handler.status}"
    )

    reloaded = Session.load(sid)
    assert reloaded is not None
    assert reloaded.title == "Previous title", (
        f"the stored title changed to {reloaded.title!r}"
    )
    assert not getattr(reloaded, "llm_title_generated", False), (
        "a refused host must not mark the title as successfully generated"
    )


@pytest.mark.parametrize("host", OUTSIDE_OLD_SUFFIX_LIST)
def test_agent_route_refuses_a_bare_host_outside_the_old_suffix_list(monkeypatch, host):
    """The agent route must refuse a bare host just like the aux route."""
    from api import streaming

    monkeypatch.setattr(streaming, "_get_aux_title_config", lambda: {})
    monkeypatch.setattr(
        streaming,
        "generate_title_raw_via_agent",
        lambda *a, **k: (host, "llm_stub"),
    )

    title, status, _ = streaming._generate_llm_session_title_for_agent(
        object(), "hello", "hi"
    )

    assert title is None
    assert status == "llm_invalid"


@pytest.mark.parametrize("host", OUTSIDE_OLD_SUFFIX_LIST)
def test_aux_route_refuses_a_bare_host_outside_the_old_suffix_list(monkeypatch, host):
    """The aux route must refuse a bare host just like the agent route."""
    from api import streaming

    monkeypatch.setattr(streaming, "_get_aux_title_config", lambda: {})
    monkeypatch.setattr(
        streaming,
        "generate_title_raw_via_aux",
        lambda *a, **k: (host, "llm_stub"),
    )

    title, status, _ = streaming._generate_llm_session_title_via_aux("hello", "hi")

    assert title is None
    assert status == "llm_invalid_aux"


@pytest.mark.parametrize("host", OUTSIDE_OLD_SUFFIX_LIST)
def test_both_automatic_routes_never_save_a_bare_host(monkeypatch, tmp_path, host):
    """End to end through the automatic title worker: the session that lands
    on disk must not carry the bare host, and must not be marked as a
    successfully generated title."""
    from api import models, streaming

    # Real save/reload: the session is written to a scratch store and read
    # back, so the assertion is about what a reload returns, not about an
    # in-memory attribute.
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)

    from api.models import Session

    sid = "sid-9389-auto"
    session = Session(sid)
    session.messages = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
    ]
    session.title = "Untitled"
    session.save(touch_updated_at=False)

    monkeypatch.setattr(streaming, "_get_aux_title_config", lambda: {})
    monkeypatch.setattr(
        streaming,
        "generate_title_raw_via_agent",
        lambda *a, **k: (host, "llm_stub"),
    )
    monkeypatch.setattr(
        streaming,
        "generate_title_raw_via_aux",
        lambda *a, **k: (host, "llm_stub"),
    )
    monkeypatch.setattr(
        streaming, "_aux_title_generation_enabled", lambda: True
    )

    class _ProfileEnv:
        def __enter__(self):
            return None

        def __exit__(self, exc_type, exc, tb):
            return False

    import api.profiles as profiles_api

    monkeypatch.setattr(
        profiles_api, "profile_env_for_background_worker", lambda *a, **k: _ProfileEnv()
    )

    events = []
    streaming._run_background_title_update(
        session_id=sid,
        user_text="hello",
        assistant_text="hi",
        placeholder_title="Untitled",
        put_event=lambda kind, data: events.append((kind, data)),
        agent=object(),
    )

    reloaded = Session.load(sid)
    assert reloaded is not None
    assert reloaded.title != host, (
        f"the bare host {host!r} was persisted as the session title"
    )
    assert not getattr(reloaded, "llm_title_generated", False), (
        "a refused host must not mark the title as successfully generated"
    )


# ── review round 3: the link topic uses the same complete-host rule ────────


def test_bare_host_link_topic_matches_its_https_form():
    """`example.company/how-to-merge-two-dicts` names the same topic as its
    `https://` form — the old fixed suffix list gave the bare form nothing."""
    from api.streaming import _first_link_topic

    bare = _first_link_topic("example.company/how-to-merge-two-dicts")
    full = _first_link_topic("https://example.company/how-to-merge-two-dicts")

    assert bare == full == "how to merge two dicts"


def test_bare_host_link_topic_outside_the_old_suffix_list():
    """A suffix outside the old list is still a host with a topic."""
    from api.streaming import _first_link_topic

    assert (
        _first_link_topic("example.company/how-to-merge-two-dicts")
        == "how to merge two dicts"
    )
    assert _first_link_topic("cs.stanford.edu/how-to-merge-two-dicts") == (
        "how to merge two dicts"
    )


def test_opaque_link_ids_still_refuse_a_topic():
    """The complete-host rule must not weaken the opaque-id refusal."""
    from api.streaming import _first_link_topic

    assert _first_link_topic("https://youtu.be/dQw4w9WgXcQ") == ""
    assert _first_link_topic("https://x.com/someuser/status/1862345678901234567") == ""


def test_repository_and_subreddit_link_topics_are_kept():
    """The repository and subreddit shapes keep their own rules."""
    from api.streaming import _first_link_topic

    assert _first_link_topic("github.com/owner/phonetrack") == "phonetrack"
    assert _first_link_topic("reddit.com/r/SomeSub/comments/abc") == "SomeSub"


def test_fallback_topic_from_a_bare_host_outside_the_old_suffix_list():
    """The local fallback names the link's topic for a bare host too."""
    from api.streaming import _fallback_title_from_exchange

    assert (
        _fallback_title_from_exchange(
            "example.company/how-to-merge-two-dicts", ""
        )
        == "how to merge two dicts"
    )


def test_a_filename_does_not_claim_the_first_links_topic():
    """A filename that only looks like a host is not a link.

    `README.md` before a real link must not take the link's topic: the
    complete-host rule has to skip the filename exceptions, or the bare-host
    branch swallows the topic the user actually pasted.
    """
    from api.streaming import _first_link_topic

    assert (
        _first_link_topic("README.md 然后 github.com/owner/phonetrack")
        == "phonetrack"
    )
    assert (
        _first_link_topic("config.yaml 打开 https://github.com/owner/phonetrack")
        == "phonetrack"
    )
    assert _first_link_topic("Node.js 教程 github.com/owner/phonetrack") == (
        "phonetrack"
    )


# ── review round 4: a code name must not be mistaken for a host ─────────────
#
# The complete-host rule judged *any* single `word.word` title as a host, so a
# code name or a product name was refused just like `cs.stanford.edu`. The
# reviewer's cheaper mistake: a bare two-label name is refused only when its
# suffix is a known host suffix, and the complete-host rule needs extra
# evidence — 3+ labels, a path or a port — before it decides on its own.

# Single `word.word` titles that are code names, library paths or product
# names. None of them is a host, and all of them must stay usable titles.
CODE_NAME_TITLES = [
    "Promise.all",
    "Object.keys",
    "JSON.stringify",
    "os.path",
    "torch.nn",
    "np.array",
    "pandas.DataFrame",
    "Mr.Robot",
    "git.config",
    "user.email",
]

# Two-label titles whose suffix is a file extension: the file-suffix exemption
# must keep working, so these stay usable for the same reason as before.
FILE_SUFFIX_TITLES = [
    "Node.js",
    "config.yaml",
    "console.log",
]

# Hosts that carry extra evidence (3+ labels, or a path), so the complete-host
# rule still refuses them on its own.
HOST_TITLES_WITH_EVIDENCE = [
    "cs.stanford.edu",
    "example.company/how-to-merge-two-dicts",
]


@pytest.mark.parametrize("title", CODE_NAME_TITLES + FILE_SUFFIX_TITLES)
def test_a_code_name_or_filename_title_is_not_refused(title):
    """`Promise.all` is a code name, not a host: it must stay a usable title."""
    from api.streaming import _is_generic_fallback_title, _is_url_shaped_title

    assert _is_url_shaped_title(title) is False, (
        f"{title!r} is a code name or a filename, not a host"
    )
    assert _is_generic_fallback_title(title) is False


@pytest.mark.parametrize("title", HOST_TITLES_WITH_EVIDENCE)
def test_a_host_with_extra_evidence_is_still_refused(title):
    """3+ labels or a path is extra evidence, so the host rule still applies."""
    from api.streaming import _is_generic_fallback_title, _is_url_shaped_title

    assert _is_url_shaped_title(title) is True, (
        f"{title!r} carries extra evidence and is a host"
    )
    assert _is_generic_fallback_title(title) is True


@pytest.mark.parametrize(
    "title",
    [
        "example.com",
        "example.org",
        "example.io",
        "example.dev",
        "example.co",
    ],
)
def test_a_bare_two_label_name_on_a_known_host_suffix_is_refused(title):
    """A bare two-label name is refused only on a known host suffix."""
    from api.streaming import _is_generic_fallback_title, _is_url_shaped_title

    assert _is_url_shaped_title(title) is True, (
        f"{title!r} is a bare host on a known suffix; it names nothing"
    )
    assert _is_generic_fallback_title(title) is True


def test_a_bare_two_label_name_off_the_known_suffixes_is_kept():
    """The accepted cost of the trade-off: a bare `example.company` has no
    extra evidence and no known suffix, so it stays a usable title."""
    from api.streaming import _is_generic_fallback_title, _is_url_shaped_title

    assert _is_url_shaped_title("example.company") is False
    assert _is_generic_fallback_title("example.company") is False


# ── review round 5: the fallback stripper must use the same host rule ───────
#
# `_is_bare_host_name` keeps a code name (`Promise.all`, `os.path`) as a usable
# title, but `_strip_bare_host` still removed every `word.word`, so an opener
# that only said `Promise.all` lost its fallback title entirely. Both sides now
# share one host predicate; these tests pin the fallback side and the agreement
# between the two.


@pytest.mark.parametrize("title", CODE_NAME_TITLES + FILE_SUFFIX_TITLES)
def test_the_fallback_stripper_keeps_a_code_name(title):
    """A code name is text, not a link: the tally must still see its letters."""
    from api.streaming import _strip_links_for_script_tally

    assert _strip_links_for_script_tally(title) == title, (
        f"{title!r} is a code name or a filename, not a host"
    )


@pytest.mark.parametrize(
    "title", HOST_TITLES_WITH_EVIDENCE + ["example.com", "example.org"]
)
def test_the_fallback_stripper_still_removes_a_host(title):
    """The same rule still removes real hosts, evidence or known suffix."""
    from api.streaming import _strip_links_for_script_tally

    assert _strip_links_for_script_tally(title) == "", (
        f"{title!r} is a host; its characters must not vote"
    )


@pytest.mark.parametrize("title", CODE_NAME_TITLES)
def test_a_code_name_still_produces_a_fallback_title(title):
    """With the title model unavailable, a code topic must still get a name."""
    from api.streaming import _fallback_title_from_exchange, _is_generic_fallback_title

    got = _fallback_title_from_exchange(title, "")
    assert got, f"{title!r} is a code topic; the fallback must still name it"
    assert _is_generic_fallback_title(got) is False


def test_the_stripper_and_the_title_rule_agree_on_hosts():
    """One host policy: whatever the stripper removes whole, the title rule refuses."""
    from api.streaming import _is_url_shaped_title, _strip_links_for_script_tally

    for name in CODE_NAME_TITLES + FILE_SUFFIX_TITLES:
        assert _strip_links_for_script_tally(name) == name
        assert _is_url_shaped_title(name) is False
    for name in HOST_TITLES_WITH_EVIDENCE:
        assert _strip_links_for_script_tally(name) == ""
        assert _is_url_shaped_title(name) is True


# ── review round 5: a UUID is an id, not a topic ────────────────────────────
#
# `_words_from_link_segment` split a hyphenated segment before asking whether
# it was an id, so a UUID lost only its last block and the remaining hex blocks
# (`6ba7b810 9dad 11d1 80b4`) passed the word check and became a chat name.

UUID_SEGMENT = "6ba7b810-9dad-11d1-80b4-00c04fd430c8"


def test_a_uuid_segment_is_not_word_like():
    from api.streaming import _words_from_link_segment

    assert _words_from_link_segment(UUID_SEGMENT) == ""


def test_a_uuid_is_not_a_usable_link_label():
    from api.streaming import _is_usable_link_label

    assert _is_usable_link_label(UUID_SEGMENT) is False


@pytest.mark.parametrize(
    "opener",
    [
        f"https://chatgpt.com/c/{UUID_SEGMENT}",
        f"https://example.com/c/{UUID_SEGMENT}",
        f"https://notion.so/team/{UUID_SEGMENT}",
    ],
)
def test_a_link_whose_only_topic_is_a_uuid_has_no_fallback_title(opener):
    """Leaving the title unsettled beats naming the chat after an id."""
    from api.streaming import _fallback_title_from_exchange

    assert _fallback_title_from_exchange(opener, "") is None


@pytest.mark.parametrize(
    "segment,expected",
    [
        ("how-to-merge-two-dicts", "how to merge two dicts"),
        ("Q4-Roadmap-3f2a9c1b7d8e4f5a9b0c1d2e3f4a5b6c", "Q4 Roadmap"),
        ("fix-uuid-parsing", "fix uuid parsing"),
    ],
)
def test_a_separated_word_segment_is_still_word_like(segment, expected):
    """The UUID guard must not reject ordinary hyphenated slugs."""
    from api.streaming import _words_from_link_segment

    assert _words_from_link_segment(segment) == expected


# ── a multi-part host must not hide behind a file suffix ────────────────────
#
# `_LINK_FILE_SUFFIXES` exempted any name ending in `sh`, so the real host
# `docs.astral.sh` was accepted as a title while `cs.stanford.edu` was refused.
# A file suffix only exempts a single-dot filename shape; with two or more
# dots the suffix must also be a host suffix, or the name is a host.


def test_a_multipart_host_with_a_file_suffix_is_refused():
    from api.streaming import _is_url_shaped_title, _strip_links_for_script_tally

    assert _is_url_shaped_title("docs.astral.sh") is True
    assert _strip_links_for_script_tally("docs.astral.sh") == ""


def test_a_multipart_host_with_a_file_suffix_has_no_fallback_title():
    from api.streaming import _fallback_title_from_exchange

    assert _fallback_title_from_exchange("docs.astral.sh", "") is None


@pytest.mark.parametrize(
    "name",
    ["Node.js", "config.yaml", "x.sh", "example.sh", "foo.test.ts", "a.b.py"],
)
def test_a_filename_shape_is_still_kept(name):
    """The file-suffix exemption still covers filename shapes at any depth."""
    from api.streaming import _is_url_shaped_title, _strip_links_for_script_tally

    assert _is_url_shaped_title(name) is False, f"{name!r} is a filename, not a host"
    assert _strip_links_for_script_tally(name) == name
