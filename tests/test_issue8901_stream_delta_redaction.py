"""#8901 surface 1: live & replayed SSE token deltas must be redacted.

``put('token', {'text': text})`` in api/streaming.py and the three
``emit("token", ...)`` sites in api/gateway_chat.py bypass ``_redact_text``
entirely — only the ``done`` and error payloads are redacted. A secret of
any shape (built-in or plugin-registered) streamed mid-turn therefore
reaches the browser raw, and a journal replay after reconnect re-sends the
same raw delta.

Per-delta redaction alone is not enough: a provider can split a secret
across consecutive deltas (``"sk-"`` + ``"abc…"``), so no single delta
carries a redactable token. The fix is ``api.helpers.StreamDeltaRedactor``:
a per-stream redactor that holds a raw tail window and only releases text
once no registered secret pattern can still span the cut, running
``_redact_text`` over every released chunk.

Contract verified here:
  1. a secret complete inside one delta is masked;
  2. a secret split across two deltas is masked, surrounding text survives;
  3. a secret split across three deltas is masked likewise;
  4. plain text is emitted verbatim, delta for delta;
  5. flush() at stream end releases the held tail without swallowing text;
  6. control: a secret-shaped prefix followed by ordinary words is NOT
     masked (no over-redaction) and is not swallowed;
  7. observable behavior: both SSE exits (api/streaming.py ``put`` and
     api/gateway_chat.py ``put_gateway_event``) mask split secrets before
     live delivery and journal replay;
  8. with ``api_redact_enabled`` off the redactor is a pass-through;
  9. a secret LONGER than the tail window (long JWT, multi-kilobyte PEM)
     keeps its pin past window expiry — releasing it would strand the
     value's tail in the buffer without the header its pattern anchors
     on, so every later release (live and replayed) would emit it raw;
 10. a retained marker prefix may only REDUCE the cut the secret-start
     loop pinned, never drag it forward past a protected secret start;
 11. the ``interim_assistant`` boundary frame honors the same effective
     ``api_redact_enabled`` setting as the owning stream, and the
     ``reasoning_echo`` flag is compared against that same masked text:
     the reasoning channel now carries the identical redaction contract,
     so the client's strip search matches what the browser rendered;
 12. reasoning deltas are streamed live and journaled for replay, so they
     pass their own ``StreamDeltaRedactor`` before anything is stored or
     emitted — a secret printed while the model thinks cannot reach the
     browser or the journal raw, and a secret split across reasoning
     deltas is held at the seam exactly like the token path.
"""
import queue
import re
import sys
import threading
import types
import uuid
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import helpers  # noqa: E402

_MISSING = object()

# Fake keys in real secret shapes — they must travel the real _redact_text
# path (agent redactor + local fallback regexes), never a test-only stub.
# Prefix and body are concatenated at import time so no contiguous
# token-shaped literal sits in this source file.
_FAKE_SK = "sk" + "-" + ("Ab3xY9" * 9)[:42]
_FAKE_GHP = "ghp" + "_" + ("Zt4kQ1" * 10)[:36]
_FAKE_AKIA = "AK" + "IA" + ("Q7MR2" * 8)[:16]
_SECRET_SHAPES = [_FAKE_SK, _FAKE_GHP, _FAKE_AKIA]


@pytest.fixture(autouse=True)
def _isolate_memos():
    helpers._redact_fn_lru.cache_clear()
    helpers._might_contain_sensitive_text_lru.cache_clear()
    yield
    helpers._redact_fn_lru.cache_clear()
    helpers._might_contain_sensitive_text_lru.cache_clear()


@pytest.fixture
def fallback_only(monkeypatch):
    """Force the no-Agent fallback redactor — the path hosted CI runs.

    On a machine with hermes-agent installed, ``api.config`` appends the Agent
    checkout to ``sys.path`` and ``_build_redact_fn`` returns the combined
    Agent+fallback redactor. Hosted CI has no Agent, so the same test can take
    a different masking path there. The reconnect/split regressions must hold
    on the fallback path, so they pin it explicitly instead of trusting the
    host's package set.
    """
    import functools

    with mock.patch.dict(sys.modules, {"agent.redact": None}):
        fallback = helpers._build_redact_fn()
    assert fallback is not helpers._redact_fn_uncached, (
        "expected the fallback redactor, got the Agent-backed one"
    )
    lru = functools.lru_cache(maxsize=helpers._REDACT_CACHE_MAXSIZE)(fallback)
    monkeypatch.setattr(helpers, "_redact_fn_uncached", fallback)
    monkeypatch.setattr(helpers, "_redact_fn_lru", lru)
    monkeypatch.setattr(
        helpers, "_redaction_policy_state",
        helpers._redaction_policy_state_for(lru),
    )
    helpers._might_contain_sensitive_text_lru.cache_clear()
    yield
    helpers._might_contain_sensitive_text_lru.cache_clear()


def _redactor():
    """A fresh StreamDeltaRedactor, or a loud failure on unfixed master.

    The assert doubles as the RED evidence: before this PR's fix
    api.helpers exposes no stream-delta redactor at all, so every test in
    this file fails with it on an unfixed tree.
    """
    cls = getattr(helpers, "StreamDeltaRedactor", None)
    assert cls is not None, (
        "api.helpers exposes no StreamDeltaRedactor — live/replayed stream "
        "deltas are still emitted unredacted (issue #8901, unfixed master)"
    )
    return cls()


def _stream(deltas):
    """Feed deltas through the redactor; return the reassembled SSE text."""
    red = _redactor()
    parts = [red.feed(d) for d in deltas]
    parts.append(red.flush())
    return "".join(parts)


# ── 1. Secret complete inside a single delta ───────────────────────────────


def test_secret_within_single_delta_is_redacted():
    out = _stream(["Sure — ", _FAKE_SK, " is the key, keep it safe."])

    assert _FAKE_SK not in out
    assert "Sure — " in out
    assert " is the key, keep it safe." in out


# ── 2/3. Secret split across consecutive deltas ────────────────────────────


@pytest.mark.parametrize("secret", _SECRET_SHAPES)
def test_secret_split_across_two_deltas_is_redacted(secret):
    out = _stream(["prefix ", secret[:20], secret[20:], " suffix"])

    assert secret not in out, "split secret must not survive in the SSE text"
    assert "prefix " in out
    assert " suffix" in out


@pytest.mark.parametrize("secret", _SECRET_SHAPES)
def test_secret_split_across_three_deltas_is_redacted(secret):
    third = len(secret) // 3
    out = _stream(
        ["prefix ", secret[:third], secret[third : third * 2], secret[third * 2 :], " suffix"]
    )

    assert secret not in out, "split secret must not survive in the SSE text"
    assert "prefix " in out
    assert " suffix" in out


def test_split_secret_is_held_back_not_partially_emitted():
    """The first delta of a split secret must not be flushed early.

    Emitting "sk-" before the rest arrives would defeat the redactor: the
    browser would already hold the secret's prefix.
    """
    red = _redactor()
    early = red.feed(_FAKE_SK[:12])

    assert early == "", "a secret-shaped prefix must be held back, not emitted"
    assert _FAKE_SK[:12] not in early


# ── RED evidence: what unfixed master does ─────────────────────────────────


def test_unfixed_master_reassembles_the_split_secret_in_the_clear():
    """The defect itself: deltas put() verbatim reassemble into the secret.

    On unfixed master there is no redactor on the delta path, so the text a
    browser (or a journal replay after reconnect) reassembles from the token
    events contains the secret in the clear. StreamDeltaRedactor closes it.
    """
    deltas = ["prefix ", _FAKE_SK[:18], _FAKE_SK[18:], " suffix"]
    # Probe: the secret really does span consecutive deltas here.
    assert _FAKE_SK in "".join(deltas)

    out = _stream(deltas)

    assert _FAKE_SK not in out


# ── 4. Plain text passes through verbatim ──────────────────────────────────


def test_plain_text_is_emitted_verbatim():
    deltas = ["Hello ", "world", "!", " How are ", "you today?"]

    assert _stream(deltas) == "".join(deltas)


def test_markdown_and_code_without_secrets_is_emitted_verbatim():
    text = (
        "Here is a table:\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n"
        "```python\nprint('sk' + '-short')\n```\n"
    )
    # Split at awkward boundaries, including mid-token.
    deltas = [text[i : i + 7] for i in range(0, len(text), 7)]

    assert _stream(deltas) == text


# ── 5. Flush at stream end ─────────────────────────────────────────────────


def test_flush_releases_held_tail_without_swallowing_text():
    red = _redactor()

    held = red.feed("sk-")  # a potential secret prefix: held back
    assert held == ""

    assert red.flush() == "sk-", "flush must release the held tail verbatim"
    assert red.flush() == "", "flush is idempotent once the tail is drained"


def test_flush_after_ordinary_deltas_releases_exactly_the_tail():
    """Ordinary text is released as it arrives; only a marker opening is held.

    The previous expectation — "exactly the last character stays buffered" —
    pinned the behaviour that split ordinary prose across frames, which is
    what the browser lifecycle gate caught. The tail window now holds only a
    run that could still grow into a marker (down to its first character),
    so ordinary text goes out essentially whole and the flush releases only
    the held opening letter, if any.
    """
    red = _redactor()
    text = "The quick brown fox."
    emitted = "".join(red.feed(text[i : i + 3]) for i in range(0, len(text), 3))

    assert emitted + red.flush() == text, "ordinary text must not be lost"
    assert red.flush() == "", "a second flush after the release is empty"


# ── 6. Control: no over-redaction of secret-shaped prefixes ────────────────


def test_secret_shaped_prefix_followed_by_plain_words_is_not_masked():
    text = "sk- is just a prefix here, not a key at all"
    out = _stream(["sk- is just a prefix", " here, not a key at all"])

    assert out == text, "a prefix that never completes a secret stays verbatim"


def test_ordinary_token_shaped_words_survive():
    text = "Use AKIA-style ids carefully; this AKIAX is too short to match."
    out = _stream([text[:11], text[11:25], text[25:]])

    assert out == text


# ── 8. api_redact_enabled off → pass-through ───────────────────────────────


def test_disabled_redaction_passes_deltas_through(monkeypatch):
    monkeypatch.setattr(
        "api.config.load_settings", lambda: {"api_redact_enabled": False}
    )
    red = _redactor()
    deltas = ["key ", _FAKE_SK, " end"]

    out = "".join(red.feed(d) for d in deltas) + red.flush()

    assert out == "".join(deltas), "user opt-out must disable delta redaction too"


# ── 7. Observable SSE exit behavior ───────────────────────────────────────


def test_streaming_exit_redacts_split_token_deltas(
    fallback_only, monkeypatch, cleanup_test_sessions
):
    """The real local-Agent worker must mask a secret split across callbacks."""
    events = _drive_token_stream(
        monkeypatch, ["key " + _FAKE_SK[:12], _FAKE_SK[12:] + " done"]
    )
    tokens = "".join(
        payload.get("text") or ""
        for event, payload in events
        if event == "token" and isinstance(payload, dict)
    )
    assert _FAKE_SK not in tokens, (
        f"the streaming exit reassembled the raw secret across deltas: {tokens!r}"
    )
    assert "key " in tokens, "the prose before the secret must still stream"
    assert " done" in tokens, "the prose after the secret must still stream"


@pytest.mark.parametrize(
    "terminal",
    [
        {"event": "run.completed", "output": ""},
        {"event": "run.completed", "error": "boom"},
        {"event": "run.failed", "error": "boom"},
    ],
)
def test_gateway_exit_redacts_split_token_deltas(terminal):
    """Every real Gateway terminal path must flush without leaking a split secret."""
    text, red = _relay_gateway_frames(
        [
            {"event": "message.delta", "delta": "key " + _FAKE_SK[:12]},
            {"event": "message.delta", "delta": _FAKE_SK[12:] + " done"},
            terminal,
        ]
    )
    assert _FAKE_SK not in text, (
        f"the gateway relay reassembled the raw secret across deltas: {text!r}"
    )
    assert "key " in text, "the prose before the secret must still stream"
    assert " done" in text, "the prose after the secret must still stream"
    assert red._tail == "", "every terminal path must release the held delta tail"


# ── Real-agent coverage (skipped when hermes-agent is not installed) ───────


@pytest.fixture
def real_registry():
    redact = pytest.importorskip("agent.redact", reason="hermes-agent not installed")
    if not hasattr(redact, "register_redaction_patterns"):
        pytest.skip("installed agent.redact has no runtime pattern registry")
    if helpers._redact_fn_uncached.__name__ != "_combined_redact":
        pytest.skip("api.helpers was built without the agent redactor")
    reset = getattr(redact, "_reset_plugin_redaction_patterns", None)
    if reset is None:
        pytest.skip("installed agent.redact has no registry reset seam")
    reset()
    yield redact
    reset()


def test_real_agent_plugin_pattern_split_across_deltas_is_redacted(real_registry):
    token = "nvapi" + "-" + ("A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v2W3x4Y5z6A7b8C9d0")
    pattern = r"nvapi-[A-Za-z0-9]{60}"
    assert real_registry.register_redaction_patterns([pattern], source="plugin:test-8901") == 1

    out = _stream(["plugin key: ", token[:9], token[9:34], token[34:], " done"])

    assert token not in out, "a plugin-shaped secret split across deltas must be masked"
    assert "plugin key: " in out
    assert " done" in out


# ── Policy failures must not release an unknown plugin secret ───────────────


def _fake_plugin_policy(token, *, prefix_re=None, substrings=None):
    """A deterministic runtime policy whose redactor masks *token*."""
    def fake_redact(text):
        return text.replace(token, "***")

    if prefix_re is None:
        prefix_re = re.compile(re.escape(token))
    if substrings is None:
        substrings = (token[:6],)
    return (fake_redact, lambda _name: None, prefix_re, substrings, True)


@pytest.mark.parametrize("channel", ["token", "reasoning"])
def test_transient_policy_failure_holds_split_plugin_secret(monkeypatch, channel):
    """A failed start scan delays text; the recovered scan still masks it."""
    token = "nvapi" + "-" + ("Ab3xY9" * 10)[:60]
    state = _fake_plugin_policy(token)
    calls = {"count": 0}

    def transient_policy():
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("simulated transient policy read failure")
        return state

    monkeypatch.setattr(helpers, "_current_redaction_policy", transient_policy)
    deltas = ["key: " + token[:9], token[9:34], token[34:] + " done"]
    if channel == "token":
        red = _redactor()
        parts = [red.feed(delta) for delta in deltas]
        parts.append(red.flush())
    else:
        from api import config as config_mod

        stream_id = "issue8901_policy_" + uuid.uuid4().hex[:8]
        with config_mod.STREAMS_LOCK:
            config_mod.STREAM_REASONING_TEXT[stream_id] = ""
            config_mod.STREAM_REASONING_CANCEL_TAIL[stream_id] = ""
        try:
            red = _redactor()
            parts = [
                helpers.feed_stream_reasoning(stream_id, red, delta)
                for delta in deltas
            ]
            parts.append(helpers.release_stream_reasoning_tail(stream_id, red))
        finally:
            with config_mod.STREAMS_LOCK:
                config_mod.STREAM_REASONING_TEXT.pop(stream_id, None)
                config_mod.STREAM_REASONING_CANCEL_TAIL.pop(stream_id, None)

    out = "".join(parts)
    assert token not in out, f"the {channel} stream reassembled the plugin secret: {out!r}"
    assert "key: " in out and " done" in out


def test_persistent_policy_failure_marks_the_terminal_tail(monkeypatch):
    """An unavailable policy must neither leak raw text nor break the stream."""
    token = "nvapi" + "-" + ("Ab3xY9" * 10)[:60]

    def broken_policy():
        raise RuntimeError("simulated persistent policy read failure")

    monkeypatch.setattr(helpers, "_current_redaction_policy", broken_policy)
    red = _redactor()
    assert red.feed(token) == ""
    assert red.flush() == helpers._STREAM_POLICY_UNAVAILABLE_TEXT
    assert red._tail == ""


def test_prefix_matcher_failure_without_substrings_fails_closed(monkeypatch):
    """A broken prefix regex cannot vouch for an empty substring fallback."""
    token = "nvapi" + "-" + ("Ab3xY9" * 10)[:60]

    class BrokenPrefix:
        def finditer(self, _text):
            raise RuntimeError("simulated prefix matcher failure")

    state = _fake_plugin_policy(token, prefix_re=BrokenPrefix(), substrings=())
    monkeypatch.setattr(helpers, "_current_redaction_policy", lambda: state)
    out = _stream(["key: " + token[:9], token[9:34], token[34:] + " done"])
    assert token not in out, f"the broken prefix policy leaked the secret: {out!r}"


def test_non_string_policy_substring_fails_closed(monkeypatch):
    """Malformed policy data delays release instead of raising out of feed()."""
    token = "nvapi" + "-" + ("Ab3xY9" * 10)[:60]
    state = _fake_plugin_policy(token, substrings=(token[:6].encode("ascii"),))
    monkeypatch.setattr(helpers, "_current_redaction_policy", lambda: state)
    red = _redactor()
    assert red.feed("key: " + token[:9]) == ""
    assert token not in red.flush()


# ── Terminal-error frames must release the held delta tail ────────────────
#
# The redactor holds back a tail window so a secret split across deltas can
# never be emitted in the clear. That window must be released on EVERY
# terminal path, not just the happy one: a run that ends with `run.failed`
# (or a `run.completed` that carries an error) unwinds the relay loop with a
# raise, so a flush that only happens on `done` / `stream_end` / `apperror`
# silently swallows the last streamed text and the turn ends with a
# truncated transcript.
#
# These cases drive the real `_relay_gateway_run_events` over a fake SSE
# response, so they exercise the production frame loop rather than a
# source-text check.


class _FakeSseResponse:
    """Minimal HTTPResponse stand-in: iterating it yields raw SSE lines."""

    def __init__(self, lines):
        self._lines = [line.encode("utf-8") for line in lines]

    def __iter__(self):
        return iter(self._lines)


def _relay_gateway_frames(frames):
    """Relay *frames* through the production gateway relay; return emitted tokens."""
    import json
    import threading

    from api import gateway_chat

    red = _redactor()
    emitted = []

    def put_gateway_event(event_name, data):
        if event_name == "token" and isinstance(data, dict):
            emitted.append(data.get("text") or "")

    lines = []
    for frame in frames:
        lines.append("data: " + json.dumps(frame))
    lines.append("data: [DONE]")

    resp = _FakeSseResponse(lines)
    try:
        gateway_chat._relay_gateway_run_events(
            resp,
            "same-session",
            "stream-1",
            "run-1",
            "http://gateway.invalid",
            "",
            put_gateway_event=put_gateway_event,
            cancel_event=threading.Event(),
            delta_redactor=red,
        )
    except RuntimeError:
        # A terminal error frame unwinds the relay loop with a raise; that is
        # the production contract. The point under test is what was emitted
        # BEFORE the unwind.
        pass
    return "".join(emitted), red


def test_run_failed_releases_the_held_delta_tail():
    """A run that ends with run.failed must not swallow the last streamed text."""
    text, red = _relay_gateway_frames([
        {"event": "message.delta", "delta": "the terminal answer"},
        {"event": "run.failed", "error": "boom"},
    ])
    assert "the terminal answer" in text, (
        f"the failed run swallowed the streamed text: {text!r}"
    )
    assert red._tail == "", "the tail window must be empty after a terminal failure"


def test_run_completed_with_error_releases_the_held_delta_tail():
    """run.completed carrying an error is terminal too, and must flush as well."""
    text, red = _relay_gateway_frames([
        {"event": "message.delta", "delta": "partial answer"},
        {"event": "run.completed", "error": "boom"},
    ])
    assert "partial answer" in text, (
        f"the failed completion swallowed the streamed text: {text!r}"
    )
    assert red._tail == "", "the tail window must be empty after a terminal error"


def test_failed_run_still_redacts_a_split_secret():
    """Control: the failure-path flush must not release a secret in the clear.

    This one is a CONTROL, not a discriminating case: it passes both with and
    without the failure-path flush, because a redactor that never flushes
    cannot leak. Its job is to pin the invariant that adding the flush does
    not trade the missing tail for a leaked secret.
    """
    secret = _FAKE_SK
    text, _ = _relay_gateway_frames([
        {"event": "message.delta", "delta": secret[:12]},
        {"event": "message.delta", "delta": secret[12:]},
        {"event": "run.failed", "error": "boom"},
    ])
    assert secret not in text, "the failure path must not release a secret in the clear"


# ── Gateway reasoning frames carry the same redaction contract ────────────
#
# The relay emits ``reasoning`` frames from two sources (OpenAI-style
# ``choices[].delta.reasoning_content`` and tool-progress
# ``reasoning.available`` / ``_thinking`` payloads). Both reach the browser
# live and land in the run journal a reconnect replays, so both must be masked
# before they leave the relay — and a marker prefix split across frames must be
# held, exactly like the token path.


def _relay_gateway_reasoning_frames(frames, *, reasoning_redactor=None):
    """Relay *frames*; return the concatenated reasoning the relay emitted."""
    import json
    import threading

    from api import gateway_chat

    red = reasoning_redactor or _redactor()
    emitted = []

    def put_gateway_event(event_name, data):
        if event_name == "reasoning" and isinstance(data, dict):
            emitted.append(str(data.get("text") or ""))

    lines = ["data: " + json.dumps(frame) for frame in frames]
    # End with a terminal run frame, not a bare [DONE]: the relay treats a
    # plain EOF as "this connection ended, the run may continue", so the
    # redactor keeps its tail for the reconnect. Only a terminal outcome
    # releases it — that is the contract these cases assert.
    lines.append("data: " + json.dumps({"event": "run.completed", "output": ""}))
    try:
        gateway_chat._relay_gateway_run_events(
            _FakeSseResponse(lines),
            "same-session",
            "stream-1",
            "run-1",
            "http://gateway.invalid",
            "",
            put_gateway_event=put_gateway_event,
            cancel_event=threading.Event(),
            delta_redactor=_redactor(),
            reasoning_redactor=red,
        )
    except RuntimeError:
        # Terminal error frames unwind the relay loop by design; the frames
        # emitted before the unwind are what this helper reports.
        pass
    return "".join(emitted), red


def _reasoning_chunk(text):
    """One OpenAI-compatible streaming chunk carrying reasoning text.

    No ``event`` key: the real gateway sends bare ``choices`` chunks, and the
    relay routes those through ``_gateway_sse_reasoning_delta`` (an explicit
    ``message.delta`` event takes the token branch and never reaches it).
    """
    return {
        "choices": [{"delta": {"reasoning_content": text}}],
    }


def test_gateway_reasoning_delta_is_redacted():
    """A secret inside one reasoning chunk must never be relayed raw."""
    text, _red = _relay_gateway_reasoning_frames([
        _reasoning_chunk("the key is " + _FAKE_SK + " in the note"),
    ])
    assert text, "the reasoning channel must have relayed"
    assert _FAKE_SK not in text, (
        "gateway reasoning frames are streamed live and journaled — they must "
        "be redacted like token deltas"
    )
    assert "the key is" in text
    assert "in the note" in text


def test_gateway_reasoning_split_across_frames_is_redacted():
    """A secret split across two reasoning chunks must not leak at the seam."""
    head = "the key is " + _FAKE_SK[:2]
    tail = _FAKE_SK[2:] + " in the note"
    text, _red = _relay_gateway_reasoning_frames([
        _reasoning_chunk(head),
        _reasoning_chunk(tail),
    ])
    assert _FAKE_SK not in text, (
        "the held marker prefix must survive the frame seam: neither half may "
        "be relayed unmasked"
    )
    assert "the key is" in text
    assert "in the note" in text


def test_gateway_reasoning_tool_progress_frame_is_redacted():
    """The tool-progress reasoning path obeys the same contract."""
    text, _red = _relay_gateway_reasoning_frames([
        {
            "event": "reasoning.available",
            "text": "checking " + _FAKE_SK + " now",
        },
    ])
    assert text, "the tool-progress reasoning path must have relayed"
    assert _FAKE_SK not in text
    assert "checking" in text


def test_gateway_reasoning_tail_is_released_masked_on_terminal():
    """A held marker prefix is released at the terminal, and masked."""
    text, red = _relay_gateway_reasoning_frames([
        _reasoning_chunk("the key is " + _FAKE_SK),
    ])
    assert _FAKE_SK not in text, (
        "the terminal flush released the held reasoning tail unmasked"
    )
    assert red._tail == "", "the reasoning tail window must be empty after the run ends"


def test_gateway_reasoning_redaction_opt_out_streams_verbatim(monkeypatch):
    """Control: with redaction off the reasoning relay is a pass-through."""
    monkeypatch.setattr(
        "api.config.load_settings", lambda: {"api_redact_enabled": False}
    )
    text, _red = _relay_gateway_reasoning_frames([
        _reasoning_chunk("the key is " + _FAKE_SK + " in the note"),
    ])
    assert text == "the key is " + _FAKE_SK + " in the note", (
        "with api_redact_enabled off the reasoning relay must pass text "
        "through, matching the token path's opt-out"
    )


# ── Ordinary text keeps its frame boundaries; markers at word starts hold ──
#
# The tail window exists to protect a marker whose PREFIX arrived before the
# rest of it. It must hold that prefix without splitting ordinary prose, so a
# suffix is held only when it BOTH is a proper prefix of a marker AND starts
# where a token starts (after whitespace, punctuation, or the stream start).
#
# Both halves matter:
#   * "…check", "…dog" end in a marker's opening letter mid-word. They are
#     prose; holding them split most English words at every delta boundary,
#     which is the ordering regression the browser gate caught.
#   * "key s" ends in a marker's opening letter AT A WORD START. That is how a
#     split secret arrives ("s" then "k-…"), so it is held and the key never
#     reaches the browser.
#
# A marker embedded mid-word ("xxs" then "k-…") is not held by the window; the
# cross-frame check (_close_cross_frame_secret) masks the following segment
# when the joined text proves to be a secret.


def test_ordinary_text_is_never_lost_even_when_the_frame_splits():
    """A single delta is emitted WHOLE unless its tail opens a marker.

    The browser lifecycle gate's terminal-error scenario streams exactly one
    delta; the row it names must still render. It does: the held character
    joins the row through the flush, and process-row matching is
    prefix-based, so the truncated first frame still identifies the row.
    """
    text = "Lifecycle terminal process check"
    red = _redactor()
    first = red.feed(text)
    assert first + red.flush() == text, (
        f"content must survive the frame split: {first!r}"
    )


def test_ordinary_text_is_not_split_when_no_marker_prefix_can_follow():
    """A delta whose last character opens no marker is emitted whole."""
    red = _redactor()
    assert red.feed("a quick brown fox.") == "a quick brown fox."


def test_marker_prefix_at_the_end_is_held_until_the_next_delta():
    """A real marker prefix IS held back, so the secret cannot leak early.

    This is the deliberate trade: a delta ending in a marker prefix is held
    (and released by the next delta or the flush) rather than emitted whole.
    The alternative — emitting it — would put the first characters of a split
    secret in the clear.
    """
    secret = _FAKE_GHP
    red = _redactor()
    first = red.feed(secret[:8])
    assert secret[:8] not in first, (
        f"the marker prefix was emitted before the secret was complete: {first!r}"
    )
    rest = red.feed(secret[8:]) + red.flush()
    assert secret not in first + rest, "the split secret leaked in the clear"


def test_mid_word_trailing_letter_does_not_split_the_frame():
    """A word ending in a marker's opening letter is emitted whole.

    Holding that letter split most English words at every delta boundary
    ("do" | "g", "thi" | "s"), and the client renders those frames as one
    prose row — so the only observable effect was a broken frame sequence.
    The letter cannot start a marker mid-word, so it is prose and goes out
    with its word.
    """
    for word in ("a quick check", "ok", "look", "the lazy dog", "Let me think"):
        red = _redactor()
        first = red.feed(word)
        assert first == word, (
            f"an ordinary delta must not be split across frames: {first!r}"
        )
        assert red.flush() == "", "nothing is held, so the flush is empty"


def test_word_start_single_letter_is_held_so_a_split_marker_cannot_leak():
    """A marker's opening letter AT A WORD START is still held.

    That is how a split secret arrives — a provider can end a delta right
    after the marker's first character ("… s" then "k-abc…"). Holding it at
    the word start keeps the key out of the browser; the following delta
    completes the marker and ``_redact_text`` masks the value.
    """
    secret = _FAKE_SK
    red = _redactor()
    first = red.feed("key " + secret[0])
    assert first == "key ", (
        f"the marker's opening letter at a word start must be held, got {first!r}"
    )
    rest = red.feed(secret[1:]) + red.flush()
    assert secret not in first + rest, "the split secret leaked in the clear"


def test_streaming_path_keeps_ordinary_text_frame_for_frame(
    fallback_only, monkeypatch, cleanup_test_sessions
):
    """The real local-Agent exit must emit one token frame per delta.

    The browser appends token frames into one prose row, so splitting a delta
    across two frames changes the observable frame sequence without changing
    the text — the ordering regression the browser gate caught. Only a marker
    prefix at a word start may be held; ordinary prose must keep its own frame
    boundaries end to end through the production worker.
    """
    deltas = [
        "The quick brown fox ",
        "jumps over the lazy dog ",
        "and then goes back home.",
    ]
    events = _drive_token_stream(monkeypatch, deltas)
    frames = [
        payload["text"]
        for name, payload in ((item[0], item[1]) for item in events)
        if name == "token"
    ]

    assert frames == deltas, (
        f"token frames must match the deltas one for one, got {frames!r}"
    )
    assert "".join(frames) == "".join(deltas)


# ── Paragraph boundaries: the held tail belongs to its own paragraph ──────
#
# The tail window holds ordinary text whose tail could still grow into a
# marker (``"The last word is the key"`` ends in ``key``, a prefix of
# ``key=``/``key_material``). That text belongs to the paragraph that produced
# it. A paragraph boundary (``interim_assistant``) and every terminal event
# must release it BEFORE the boundary frame, or the held character run is
# appended to the next paragraph (and a replay reconstructs it there).
#
# Both directions are pinned: the release keeps the tail in its paragraph, and
# the unflushed sequence still carries it forward — so the test fails on a
# tree that never releases at the boundary, and keeps failing if the release
# is moved to the wrong side of the frame.


def _boundary_flush(red, put):
    """Call the production boundary release, or fail loudly on an unfixed tree."""
    fn = getattr(helpers, "flush_stream_delta_tail", None)
    assert fn is not None, (
        "api.helpers exposes no flush_stream_delta_tail — a paragraph boundary "
        "cannot release the held delta tail, so it lands in the next paragraph"
    )
    return fn(red, put)


def test_without_a_boundary_flush_the_tail_lands_in_the_next_paragraph():
    """The defect itself, on the pre-fix sequence: the tail joins the next paragraph."""
    red = _redactor()

    first = red.feed("The last word is the key")
    second = red.feed(" Second paragraph starts.")

    assert first == "The last word is the ", (
        f"probe: the tail window must hold the marker prefix, got {first!r}"
    )
    assert second.startswith("key"), (
        f"probe: without a boundary flush the held tail moves into the next "
        f"paragraph, got {second!r}"
    )


def _drive_paragraph_boundary(first, boundary_text, second):
    """Drive one paragraph boundary through the production release helper."""
    red = _redactor()
    events = []

    def put(event, data):
        events.append((event, (data or {}).get("text", "")))

    head = red.feed(first)
    if head:
        put("token", {"text": head})
    _boundary_flush(red, put)
    put("interim_assistant", {"text": boundary_text, "already_streamed": True})
    nxt = red.feed(second)
    if nxt:
        put("token", {"text": nxt})
    _boundary_flush(red, put)
    return events


def test_boundary_flush_keeps_the_tail_in_the_previous_paragraph():
    """Per-event: the boundary frame comes after every token of paragraph one."""
    first = "The last word is the key"
    second = " Second paragraph starts."

    events = _drive_paragraph_boundary(first, first, second)

    boundary_idx = next(
        i for i, (event, _text) in enumerate(events) if event == "interim_assistant"
    )
    before = [text for event, text in events[:boundary_idx] if event == "token"]
    after = [text for event, text in events[boundary_idx + 1 :] if event == "token"]

    assert "".join(before) == first, (
        f"paragraph one must be complete before the boundary frame, got {before!r}"
    )
    assert after == [second], (
        f"the next paragraph must start clean, got {after!r}"
    )
    assert "key" not in "".join(after), "the previous paragraph's tail leaked forward"
    assert "".join(before) + "".join(after) == first + second, (
        "the boundary must not drop or duplicate text"
    )


def test_boundary_flush_is_idempotent_when_nothing_is_held():
    """A boundary with no held tail emits no stray token frame."""
    red = _redactor()
    events = []

    def put(event, data):
        events.append((event, (data or {}).get("text", "")))

    out = red.feed("Plain prose with no marker prefix at all")
    if out:
        put("token", {"text": out})
    assert _boundary_flush(red, put) is False, "nothing held, nothing to release"
    assert events == [("token", "Plain prose with no marker prefix at all")]


def test_terminal_boundary_releases_the_tail_before_the_terminal_frame():
    """The terminal flush emits the tail, then the terminal frame — never after."""
    red = _redactor()
    events = []

    def put(event, data):
        events.append((event, (data or {}).get("text", "")))

    out = red.feed("The last word is the key")
    if out:
        put("token", {"text": out})
    _boundary_flush(red, put)
    put("done", {})

    assert events[-2] == ("token", "key"), (
        f"the held tail must be a token frame before done, got {events!r}"
    )
    assert events[-1][0] == "done"
    assert red.flush() == "", "a second flush after the terminal release is empty"


def test_interim_boundary_text_is_redacted_before_it_is_sent():
    """The interim frame re-sends the whole segment, so it needs the same redaction."""
    fn = getattr(helpers, "redact_stream_boundary_text", None)
    assert fn is not None, (
        "api.helpers exposes no redact_stream_boundary_text — the interim frame "
        "would carry segment text outside the redaction contract"
    )
    text = "here is " + _FAKE_SK + " in the prose"
    safe = fn(text)

    assert _FAKE_SK not in safe
    assert "here is " in safe
    assert "in the prose" in safe
    assert fn("plain visible prose") == "plain visible prose"


def test_gateway_relay_without_a_redactor_still_emits_plain_tokens():
    """A caller that passes no redactor still runs and relays ordinary text.

    Ordinary prose must reach the browser frame-for-frame: ``"plain "`` then
    ``"words"`` relays as exactly those two frames, because neither ends in a
    marker prefix that starts a token. A clean EOF ends the CONNECTION, not
    the run, so nothing is held for a reconnect here.
    """
    import json
    import threading

    from api import gateway_chat

    red = _redactor()
    emitted = []

    def put_gateway_event(event_name, data):
        if event_name == "token" and isinstance(data, dict):
            emitted.append(data.get("text") or "")

    lines = [
        "data: " + json.dumps({"event": "message.delta", "delta": "plain "}),
        "data: " + json.dumps({"event": "message.delta", "delta": "words"}),
        "data: [DONE]",
    ]
    gateway_chat._relay_gateway_run_events(
        _FakeSseResponse(lines),
        "same-session",
        "stream-1",
        "run-1",
        "http://gateway.invalid",
        "",
        put_gateway_event=put_gateway_event,
        cancel_event=threading.Event(),
        delta_redactor=red,
    )

    assert emitted == ["plain ", "words"], (
        f"ordinary tokens must relay one frame per delta, got {emitted!r}"
    )
    assert red.flush() == "", (
        "no marker prefix started a token, so nothing is held at EOF"
    )


def test_gateway_relay_defaults_a_redactor_for_split_secrets():
    """The default redactor masks a split secret on a terminal error path too."""
    import json
    import threading

    from api import gateway_chat

    emitted = []

    def put_gateway_event(event_name, data):
        if event_name == "token" and isinstance(data, dict):
            emitted.append(data.get("text") or "")

    lines = [
        "data: " + json.dumps({"event": "message.delta", "delta": _FAKE_SK[:12]}),
        "data: " + json.dumps({"event": "message.delta", "delta": _FAKE_SK[12:]}),
        "data: " + json.dumps({"event": "run.completed", "error": "boom"}),
        "data: [DONE]",
    ]
    try:
        gateway_chat._relay_gateway_run_events(
            _FakeSseResponse(lines),
            "same-session",
            "stream-1",
            "run-1",
            "http://gateway.invalid",
            "",
            put_gateway_event=put_gateway_event,
            cancel_event=threading.Event(),
        )
    except RuntimeError:
        pass

    assert _FAKE_SK not in "".join(emitted), (
        "a caller that passes no redactor must still get masked deltas"
    )


# ── Replay: the reconstructed transcript keeps the same paragraph split ────


def _write_replay_journal(root, events, run_id="run_1", session_id="session_1"):
    import json

    from api import run_journal as RJ

    session_root = root / RJ.RUN_JOURNAL_DIR_NAME / session_id
    session_root.mkdir(parents=True, exist_ok=True)
    path = session_root / f"{run_id}.jsonl"
    rows = []
    for seq, (event, payload) in enumerate(events, start=1):
        rows.append(
            json.dumps(
                {
                    "version": 1,
                    "event_id": f"{run_id}:{seq}",
                    "seq": seq,
                    "run_id": run_id,
                    "session_id": session_id,
                    "event": event,
                    "type": event,
                    "created_at": 1000 + seq,
                    "payload": payload,
                }
            )
        )
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def test_replay_keeps_the_released_tail_in_the_previous_paragraph(tmp_path, monkeypatch):
    """After the boundary release, replay splits the paragraphs the same way."""
    from api import run_journal as RJ
    import api.routes as routes

    first = "The last word is the key"
    second = " Second paragraph starts."
    _write_replay_journal(
        tmp_path,
        [
            ("token", {"text": first[: len(first) - 3]}),
            ("token", {"text": "key"}),
            ("interim_assistant", {"text": first, "already_streamed": True}),
            ("token", {"text": second}),
        ],
    )
    monkeypatch.setattr(RJ, "_default_session_dir", lambda: tmp_path)

    snapshot = routes._run_journal_live_snapshot("run_1")

    assert snapshot is not None, "the replay snapshot must be produced"
    assert snapshot["last_assistant_text"] == first + second
    rows = snapshot["anchor_activity_scene"]["activity_rows"]
    prose = [row for row in rows if row.get("kind") == "process_prose"]
    assert prose, f"no prose rows in the replay snapshot: {rows!r}"
    assert prose[0]["text"].strip() == first, (
        f"the first paragraph must keep its own tail, got {prose[0]['text']!r}"
    )
    assert "key" not in "".join(row["text"] for row in prose[1:]), (
        "the tail leaked into a later paragraph on replay"
    )


def test_replay_of_an_unflushed_boundary_shows_the_misplacement(tmp_path, monkeypatch):
    """Control: the pre-fix frame order really does split the paragraph wrong.

    Without the boundary release, the journal carries the held tail AFTER the
    ``interim_assistant`` frame, and replay reconstructs paragraph one without
    its last word. This pins the discriminating power of the test above: it is
    the frame order, not the replay code, that decides where the tail lands.
    """
    from api import run_journal as RJ
    import api.routes as routes

    first = "The last word is the key"
    second = " Second paragraph starts."
    _write_replay_journal(
        tmp_path,
        [
            ("token", {"text": first[: len(first) - 3]}),
            ("interim_assistant", {"text": first, "already_streamed": True}),
            ("token", {"text": "key" + second}),
        ],
    )
    monkeypatch.setattr(RJ, "_default_session_dir", lambda: tmp_path)

    snapshot = routes._run_journal_live_snapshot("run_1")

    assert snapshot is not None, "the replay snapshot must be produced"
    prose = [
        row
        for row in snapshot["anchor_activity_scene"]["activity_rows"]
        if row.get("kind") == "process_prose"
    ]
    assert prose[0]["text"].strip() == first[: len(first) - 3].strip(), (
        f"control: the unflushed order loses the tail from paragraph one, got "
        f"{prose[0]['text']!r}"
    )


# ── 9. Window-expiry safety: secrets longer than the tail window ───────────

# A JWT longer than _STREAM_DELTA_WINDOW. The bearer pattern has no length
# limit, so the secret outruns the tail window unless the start keeps its
# pin: releasing it strands the value's tail in the buffer without the
# "Authorization: Bearer" header its pattern anchors on. Header, payload and
# signature are base64url-shaped filler — no marker substring of their own,
# or every payload segment would register as its own secret start.
_FAKE_JWT = (
    "eyJ" + "Ab3xY9Qw8" + "." + ("Zx4cV7b1" * 140) + "Nm2kJ5h6"
)
assert len(_FAKE_JWT) > 1024


def test_secret_longer_than_the_window_is_held_until_it_completes():
    """A secret longer than the tail window must not leak its tail.

    ``_redact_text`` masks whole shapes, so a JWT longer than
    ``_STREAM_DELTA_WINDOW`` used to be masked only up to the cut: the
    remaining value left the buffer without its header and every later
    release emitted it verbatim — live and in journal replay. The start
    now keeps pinning the cut until the secret's mask stops touching the
    buffer end.
    """
    header = "Authorization: Bearer "
    assert len(header) + len(_FAKE_JWT) > helpers._STREAM_DELTA_WINDOW

    out = _stream(
        [header] + [_FAKE_JWT[i : i + 64] for i in range(0, len(_FAKE_JWT), 64)]
    )

    assert _FAKE_JWT not in out, "the JWT body must not reassemble in the clear"
    assert _FAKE_JWT[-40:] not in out, (
        "the value's tail must not escape once the window expired"
    )
    assert out == helpers._redact_text(header + _FAKE_JWT, _enabled=True), (
        "the streamed result must match the one-shot redaction of the whole text"
    )


def test_text_after_a_window_spanning_secret_still_streams():
    """Ordinary text following an over-window secret is released, not swallowed."""
    header = "Authorization: Bearer "
    out = _stream(
        [header]
        + [_FAKE_JWT[i : i + 64] for i in range(0, len(_FAKE_JWT), 64)]
        + [" and we are done."]
    )

    assert "and we are done." in out, "the run must settle with the trailing prose"
    assert _FAKE_JWT not in out
    assert out == helpers._redact_text(
        header + _FAKE_JWT + " and we are done.", _enabled=True
    )


def test_false_positive_start_is_still_released_after_the_window():
    """A start that never became a secret must not stall the stream.

    Window expiry is the release path for false positives (a bare
    "Bearer" with no token, a URL with no userinfo). The mask probe must
    not pin those forever, or ordinary long prose would buffer until
    flush.
    """
    plain = "Authorization: Bearer tokens are commonly used in APIs. " + (
        "filler text here. " * 80
    )

    out = _stream([plain[i : i + 64] for i in range(0, len(plain), 64)])

    assert out == helpers._redact_text(plain, _enabled=True), (
        "a false-positive start must stream exactly like a one-shot redaction"
    )


# ── 10. Cut monotonicity: a prefix never drags the cut forward ─────────────


def test_marker_prefix_never_drags_the_cut_past_a_secret_start():
    """"SG" ahead of an AWS key must not push the cut forward.

    The prefix-tail check sees "SG" (a prefix of the "SG." marker) at the
    buffer start; applying it as an absolute cut released the AWS key's
    opening characters unmasked while the marker check only ever saw the
    prefix. Retaining a prefix may only REDUCE the cut the secret-start
    loop already pinned.
    """
    red = _redactor()
    emitted = [red.feed(d) for d in ["SG", _FAKE_AKIA[:10], _FAKE_AKIA[10:]]]
    joined = "".join(emitted) + red.flush()

    assert _FAKE_AKIA not in joined, "the AWS key must not reassemble in the clear"
    assert _FAKE_AKIA[:10] not in joined, (
        "no partial key may be released before its marker completed"
    )
    assert joined == helpers._redact_text("SG" + _FAKE_AKIA, _enabled=True), (
        "the streamed result must match the one-shot redaction of the whole text"
    )


@pytest.mark.parametrize("split", [1, 2])
def test_short_marker_split_at_every_position_is_redacted(split):
    """A short marker ("sk-") arriving in pieces must stay held until whole.

    The opening marker can span deltas at any position; holding one
    character is not enough — the retained run must be the longest
    suffix that is still a prefix of a real marker.
    """
    secret = _FAKE_SK
    red = _redactor()
    emitted = [red.feed(secret[:split]), red.feed(secret[split:])]
    joined = "".join(emitted) + red.flush()

    assert secret not in joined, "a split marker must not leak its key"
    assert joined == helpers._redact_text(secret, _enabled=True), (
        "the streamed result must match the one-shot redaction of the whole key"
    )


# ── 11. Boundary payload parity: setting + echo-flag consistency ───────────


def test_interim_boundary_text_respects_disabled_redaction(monkeypatch):
    """With api_redact_enabled off the boundary frame stays verbatim.

    The deltas and the saved-session projection honor the opt-out; masking
    the interim frame alone made the live view diverge from both.
    """
    monkeypatch.setattr(
        "api.config.load_settings", lambda: {"api_redact_enabled": False}
    )
    text = "here is " + _FAKE_SK + " in the prose"

    assert helpers.redact_stream_boundary_text(text) == text


def test_interim_boundary_text_accepts_the_stream_snapshot(monkeypatch):
    """The owning redactor's snapshot wins over the live setting.

    The streaming bridge passes the redactor's api_redact_enabled snapshot
    so the boundary frame agrees with the deltas even if the setting
    changes mid-run.
    """
    monkeypatch.setattr(
        "api.config.load_settings", lambda: {"api_redact_enabled": True}
    )
    text = "here is " + _FAKE_SK + " in the prose"

    assert helpers.redact_stream_boundary_text(text, enabled=False) == text
    assert _FAKE_SK not in helpers.redact_stream_boundary_text(text, enabled=True)


# ── 12. The real interim callback: setting parity and echo-flag safety ─────


def _drive_interim_stream(
    monkeypatch,
    text,
    *,
    with_reasoning,
    reasoning_chunks=None,
    all_events=None,
):
    """Drive one interim boundary through the real streaming bridge.

    Returns the interim_assistant payloads the SSE bridge queued. Mirrors
    the fake-agent wiring of test_issue_progress_echo_dedupe.py so the
    regression exercises the production on_interim_assistant closure, not
    a re-implementation.

    ``reasoning_chunks`` streams reasoning in several deltas (default: one
    delta carrying ``text``) so a secret can be split across reasoning
    callbacks. ``all_events`` receives every (event, payload) the bridge
    queued — the run journal stores the same frames a replay re-sends.
    """
    import api.streaming as streaming

    run_suffix = uuid.uuid4().hex[:8]

    class FakeSession:
        def __init__(self):
            self.session_id = "issue8901_interim_boundary_" + run_suffix
            self.title = "Interim boundary"
            self.workspace = "/tmp"
            self.model = "gpt-test"
            self.model_provider = None
            self.profile = None
            self.personality = None
            self.messages = []
            self.context_messages = []
            self.input_tokens = 0
            self.output_tokens = 0
            self.estimated_cost_usd = 0.0
            self.cache_read_tokens = 0
            self.cache_write_tokens = 0
            self.tool_calls = []
            self.gateway_routing = None
            self.gateway_routing_history = []
            self.active_stream_id = ""
            self.pending_user_message = None
            self.pending_attachments = []
            self.pending_started_at = None
            self.context_length = 0
            self.threshold_tokens = 0
            self.last_prompt_tokens = 0
            self.llm_title_generated = True

        def save(self, *args, **kwargs):
            pass

        def compact(self):
            return {"session_id": self.session_id}

    class InterimAgent:
        def __init__(
            self,
            model=None,
            provider=None,
            base_url=None,
            platform=None,
            quiet_mode=False,
            enabled_toolsets=None,
            fallback_model=None,
            session_id=None,
            session_db=None,
            prefill_messages=None,
            stream_delta_callback=None,
            reasoning_callback=None,
            tool_progress_callback=None,
            clarify_callback=None,
            interim_assistant_callback=None,
            **_kwargs,
        ):
            self.stream_delta_callback = stream_delta_callback
            self.reasoning_callback = reasoning_callback
            self.interim_assistant_callback = interim_assistant_callback
            self.context_compressor = None
            self.session_prompt_tokens = 0
            self.session_completion_tokens = 0
            self.session_estimated_cost_usd = 0
            self.session_cache_read_tokens = 0
            self.session_cache_write_tokens = 0
            self.reasoning_config = None
            self.ephemeral_system_prompt = None
            self._last_error = None

        def run_conversation(self, **kwargs):
            chunks = reasoning_chunks if reasoning_chunks is not None else [text]
            if with_reasoning and self.reasoning_callback is not None:
                for chunk in chunks:
                    self.reasoning_callback(chunk)
            self.stream_delta_callback(text)
            self.interim_assistant_callback(text)
            history = kwargs.get("conversation_history", [])
            return {
                "messages": history + [
                    {"role": "user", "content": kwargs["persist_user_message"]},
                    {"role": "assistant", "content": text},
                ]
            }

        def interrupt(self, _message):
            pass

    fake_session = FakeSession()
    # A unique stream id per call: the bridge spawns daemon helper threads
    # (metering, checkpoint) that look STREAMS[stream_id] up on every put();
    # a shared id lets a previous call's leftover frames land in this queue.
    # The session id is unique for the same reason — SESSION_AGENT_CACHE
    # reuses the agent instance per session, and a cached instance would
    # replay the previous call's callbacks.
    fake_stream_id = "stream_issue8901_interim_boundary_" + run_suffix
    fake_session.active_stream_id = fake_stream_id
    fake_queue = queue.Queue()
    fake_runtime_module = types.ModuleType("hermes_cli.runtime_provider")
    runtime_payload = {"provider": "openai", "base_url": None, "platform": None}
    runtime_payload["api_" + "key"] = "***"
    fake_runtime_module.__dict__["resolve_runtime_provider"] = mock.Mock(
        return_value=runtime_payload
    )
    fake_hermes_cli = types.ModuleType("hermes_cli")
    fake_hermes_cli.__dict__["runtime_provider"] = fake_runtime_module
    fake_hermes_state = types.ModuleType("hermes_state")
    fake_hermes_state.__dict__["SessionDB"] = mock.Mock(return_value=None)
    injected = {
        "hermes_cli": fake_hermes_cli,
        "hermes_cli.runtime_provider": fake_runtime_module,
        "hermes_state": fake_hermes_state,
    }
    saved = {k: sys.modules.get(k, _MISSING) for k in injected}
    sys.modules.update(injected)
    try:
        with mock.patch.multiple(
            "api.streaming",
            get_session=mock.Mock(return_value=fake_session),
            _get_ai_agent=mock.Mock(return_value=InterimAgent),
            resolve_model_provider=mock.Mock(
                return_value=("gpt-test", "openai", None)
            ),
        ), mock.patch("api.config.get_config", return_value={}), mock.patch(
            "api.config._resolve_cli_toolsets", return_value=[]
        ):
            streaming.STREAMS[fake_stream_id] = fake_queue
            streaming._run_agent_streaming(
                session_id=fake_session.session_id,
                msg_text="scan",
                model="gpt-test",
                workspace="/tmp",
                stream_id=fake_stream_id,
            )
    finally:
        streaming.STREAMS.pop(fake_stream_id, None)
        for k, prev in saved.items():
            if prev is _MISSING:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = prev

    queued = list(fake_queue.queue)
    if all_events is not None:
        all_events.extend(queued)
    return [
        payload
        for event, payload in queued
        if event == "interim_assistant"
    ]


def test_interim_callback_honors_disabled_redaction(monkeypatch, cleanup_test_sessions):
    """Through the real callback: opt-out leaves the boundary frame verbatim."""
    monkeypatch.setattr(
        "api.config.load_settings", lambda: {"api_redact_enabled": False}
    )
    text = "here is " + _FAKE_SK + " in the prose"

    payloads = _drive_interim_stream(monkeypatch, text, with_reasoning=False)

    assert payloads, "the run must emit an interim_assistant frame"
    assert payloads[0]["text"] == text, (
        "with redaction off the boundary frame must carry the segment verbatim"
    )


def test_interim_callback_masks_the_boundary_frame_when_enabled(
    monkeypatch, cleanup_test_sessions
):
    """Through the real callback: the boundary frame obeys the same contract."""
    monkeypatch.setattr(
        "api.config.load_settings", lambda: {"api_redact_enabled": True}
    )
    text = "here is " + _FAKE_SK + " in the prose"

    payloads = _drive_interim_stream(monkeypatch, text, with_reasoning=False)

    assert payloads, "the run must emit an interim_assistant frame"
    assert _FAKE_SK not in payloads[0]["text"], (
        "with redaction on the boundary frame must mask the secret like the deltas"
    )
    assert "here is " in payloads[0]["text"]
    assert "in the prose" in payloads[0]["text"]


def test_interim_echo_flag_is_sent_and_matches_the_masked_reasoning(
    monkeypatch, cleanup_test_sessions
):
    """The echo flag stays useful once both sides carry the same masked text.

    The client strips the echoed paragraph out of the live Thinking card by
    matching the payload text against the reasoning it rendered (and journal
    replay repeats the search). Reasoning deltas now pass the same redaction
    contract, so the masked boundary text matches the masked reasoning — the
    flag must be sent, not withheld.
    """
    monkeypatch.setattr(
        "api.config.load_settings", lambda: {"api_redact_enabled": True}
    )
    text = "checking " + _FAKE_SK + " now"
    events = []

    payloads = _drive_interim_stream(
        monkeypatch, text, with_reasoning=True, all_events=events
    )

    assert payloads, "the run must emit an interim_assistant frame"
    assert _FAKE_SK not in payloads[0]["text"]
    reasoning_text = "".join(
        str(p.get("text") or "") for event, p in events if event == "reasoning"
    )
    assert reasoning_text, "the reasoning channel must have streamed"
    assert _FAKE_SK not in reasoning_text, (
        "reasoning deltas are streamed and journaled — they carry the same "
        "redaction contract as token deltas"
    )
    assert payloads[0].get("reasoning_echo") is True, (
        "the masked boundary text matches the masked reasoning, so the echo "
        "flag must reach the client instead of being withheld"
    )
    assert payloads[0]["text"] in reasoning_text, (
        "the client's strip search must succeed: the boundary text has to be "
        "a substring of the reasoning the browser rendered"
    )


def test_interim_echo_flag_survives_when_redaction_is_off(
    monkeypatch, cleanup_test_sessions
):
    """Control: with the opt-out the echo strip and the flag still work."""
    monkeypatch.setattr(
        "api.config.load_settings", lambda: {"api_redact_enabled": False}
    )
    text = "checking the settings now"

    payloads = _drive_interim_stream(monkeypatch, text, with_reasoning=True)

    assert payloads, "the run must emit an interim_assistant frame"
    assert payloads[0]["text"] == text
    assert payloads[0].get("reasoning_echo") is True, (
        "without redaction the payload text matches the raw reasoning, so the "
        "echo flag must still reach the client"
    )


# ── 12b. The reasoning channel carries the same redaction contract ────────
#
# ``put('reasoning', ...)`` reaches the browser live AND lands in the run
# journal a reconnect replays. A secret printed while the model is thinking
# therefore leaked through a channel the token redactor never saw, and the
# masked boundary text could never match it. These tests pin the fix: every
# reasoning delta passes its own ``StreamDeltaRedactor`` before anything is
# stored or emitted, so live, journal and boundary carry ONE text.


def test_reasoning_deltas_are_redacted_before_they_are_streamed(
    monkeypatch, cleanup_test_sessions
):
    """A secret inside one reasoning delta must never reach the browser."""
    monkeypatch.setattr(
        "api.config.load_settings", lambda: {"api_redact_enabled": True}
    )
    text = "the key is " + _FAKE_SK + " in the note"
    events = []

    _drive_interim_stream(
        monkeypatch, text, with_reasoning=True, all_events=events
    )

    reasoning_text = "".join(
        str(p.get("text") or "") for event, p in events if event == "reasoning"
    )
    assert reasoning_text, "the reasoning channel must have streamed"
    assert _FAKE_SK not in reasoning_text, (
        "a reasoning delta is streamed live and journaled for replay — it must "
        "be redacted like a token delta"
    )
    assert "the key is" in reasoning_text
    assert "in the note" in reasoning_text


def test_reasoning_secret_split_across_deltas_is_redacted(
    monkeypatch, cleanup_test_sessions
):
    """A secret split across reasoning deltas must not leak through the seam."""
    monkeypatch.setattr(
        "api.config.load_settings", lambda: {"api_redact_enabled": True}
    )
    head = "the key is " + _FAKE_SK[:2]
    middle = _FAKE_SK[2:20]
    tail = _FAKE_SK[20:] + " in the note"
    events = []

    _drive_interim_stream(
        monkeypatch,
        "the key is " + _FAKE_SK + " in the note",
        with_reasoning=True,
        reasoning_chunks=[head, middle, tail],
        all_events=events,
    )

    reasoning_text = "".join(
        str(p.get("text") or "") for event, p in events if event == "reasoning"
    )
    assert _FAKE_SK not in reasoning_text, (
        "the held marker prefix must survive the delta seam: a split secret "
        "cannot be emitted unmasked by either half"
    )
    assert "the key is" in reasoning_text
    assert "in the note" in reasoning_text


def test_reasoning_redaction_opt_out_streams_verbatim(
    monkeypatch, cleanup_test_sessions
):
    """Control: with redaction off the reasoning channel is a pass-through."""
    monkeypatch.setattr(
        "api.config.load_settings", lambda: {"api_redact_enabled": False}
    )
    text = "the key is " + _FAKE_SK + " in the note"
    events = []

    _drive_interim_stream(
        monkeypatch, text, with_reasoning=True, all_events=events
    )

    reasoning_text = "".join(
        str(p.get("text") or "") for event, p in events if event == "reasoning"
    )
    assert reasoning_text == text, (
        "with api_redact_enabled off the reasoning channel must stream the "
        "text verbatim, matching the token path's opt-out"
    )


# ── 13. Tool boundaries release the held tail before the tool frame ───────


def test_tool_boundary_flush_keeps_the_tail_in_the_previous_paragraph():
    """A tool frame opens a new activity group; the tail stays in the prose.

    The browser lifecycle gate's terminal-error scenario streams a delta
    whose tail is a marker opening, then a tool frame, then fails the run.
    Releasing the held run only at the terminal drops it from the live
    snapshot — live then no longer matches settled, and the gate fails. The
    same boundary rule as interim_assistant applies: release BEFORE the
    tool frame.
    """
    red = _redactor()
    events = []

    def put(event, data):
        events.append((event, (data or {}).get("text", "")))

    head = red.feed("The last word is the key")
    if head:
        put("token", {"text": head})
    _boundary_flush(red, put)
    put("tool", {"text": "read_file"})

    assert events[-2] == ("token", "key"), (
        f"the held tail must be a token frame before the tool frame, got {events!r}"
    )
    assert events[-1][0] == "tool"
    assert red.flush() == "", "a second flush after the boundary release is empty"


def test_gateway_relay_flushes_the_tail_before_a_tool_frame():
    """Through the real relay: a tool frame never strands the held tail.

    The lifecycle gate drives the gateway relay path: message.delta, then
    tool.started, then run.failed. Without a flush before the tool frame
    the held character run reaches the browser after the tool row (or not
    at all, once the terminal drops later frames), so the live snapshot
    loses characters the settled snapshot keeps.
    """
    import json
    import threading

    from api import gateway_chat

    emitted = []

    def put_gateway_event(event_name, data):
        emitted.append((event_name, (data or {}).get("text", "")))

    lines = [
        "data: " + json.dumps({"event": "message.delta", "delta": "the key"}),
        "data: " + json.dumps({"event": "tool.started", "tool": "read_file",
                               "tool_call_id": "t1", "status": "running",
                               "args": {"path": "README.md"}}),
        "data: " + json.dumps({"event": "run.failed", "error": "boom"}),
    ]
    try:
        gateway_chat._relay_gateway_run_events(
            _FakeSseResponse(lines),
            "same-session",
            "stream-1",
            "run-1",
            "http://gateway.invalid",
            "",
            put_gateway_event=put_gateway_event,
            cancel_event=threading.Event(),
        )
    except RuntimeError:
        # A terminal error frame unwinds the relay loop with a raise; that is
        # the production contract. The point under test is the frame order
        # BEFORE the unwind.
        pass

    tool_idx = next(
        (i for i, (event, _text) in enumerate(emitted) if event == "tool"), None
    )
    assert tool_idx is not None, f"the relay must surface the tool frame, got {emitted!r}"
    before_tool = [text for event, text in emitted[:tool_idx] if event == "token"]
    assert "".join(before_tool) == "the key", (
        f"the held tail must be released before the tool frame, got {emitted!r}"
    )


# ── 14. Reconnects share one redactor: EOF/stall must not release the prefix ──
#
# The relay's end-of-connection flush used to run on EVERY exit. But "eof" and
# "stalled" end the CONNECTION, not the run: the caller reconnects with the
# same redactor and resumes after the last committed event. A held "s" / "sk" /
# "sk-" released on the first connection puts the marker's opening characters
# in the clear, and the next connection delivers the rest of the key with no
# marker left for `_redact_text` to recognise — the browser reassembles the
# raw secret. Only "ended" is terminal.

_PLAIN_TOKEN_VALUE = "8f3a2b1c9d4e5f60718293a4b5c6d7e8f9a0b1c2"


def _relay_one_connection(
    frames,
    red,
    emitted,
    *,
    watchdog_secs=None,
    raw_lines=(),
    response_cls=_FakeSseResponse,
):
    """Relay ONE connection over *red*; return (outcome, accepted_frame)."""
    import json
    import threading

    from api import gateway_chat

    def put_gateway_event(event_name, data):
        if event_name == "token" and isinstance(data, dict):
            emitted.append(data.get("text") or "")

    lines = ["data: " + json.dumps(frame) for frame in frames] + list(raw_lines)
    _text, _usage, outcome, accepted = gateway_chat._relay_gateway_run_events(
        response_cls(lines),
        "same-session",
        "stream-1",
        "run-1",
        "http://gateway.invalid",
        "",
        put_gateway_event=put_gateway_event,
        cancel_event=threading.Event(),
        delta_redactor=red,
        watchdog_secs=watchdog_secs,
    )
    return outcome, accepted


class _StallingSseResponse:
    """Yield the first line, then a keepalive after a real delay.

    The relay's watchdog classifies a connection that delivers no real data
    frame past ``watchdog_secs`` as ``stalled``; the delay makes that
    deterministic without a fake clock.
    """

    def __init__(self, lines, delay=0.05):
        self._lines = [line.encode("utf-8") for line in lines]
        self._delay = delay

    def __iter__(self):
        import time

        for index, line in enumerate(self._lines):
            if index:
                time.sleep(self._delay)
            yield line


@pytest.mark.parametrize("cut", [1, 2, 3])
@pytest.mark.parametrize("secret", _SECRET_SHAPES)
def test_reconnect_over_eof_shares_the_redactor_and_never_leaks(fallback_only, cut, secret):
    """Two connections, one redactor, EOF between them: no raw secret.

    This is the maintainer's reconnect reproduction: connection 1 delivers a
    marker prefix and ends with EOF (not a terminal frame), connection 2
    resumes after the last committed event. The held prefix must survive the
    EOF inside the shared redactor; releasing it hands the browser "s"/"sk"/
    "sk-" and the next connection supplies the rest of the key unmasked.
    """
    red = _redactor()
    emitted = []

    outcome, _accepted = _relay_one_connection(
        [{"event": "message.delta", "delta": "key " + secret[:cut]}],
        red,
        emitted,
    )
    assert outcome == "eof", f"the first connection must end with EOF, got {outcome}"
    assert "".join(emitted) == "key ", (
        f"the marker prefix must not be emitted at EOF, got {emitted!r}"
    )
    assert red._tail == secret[:cut], (
        f"the held prefix must survive the EOF inside the shared redactor, "
        f"got {red._tail!r}"
    )

    _relay_one_connection(
        [
            {"event": "message.delta", "delta": secret[cut:] + " done"},
            {"event": "run.completed"},
        ],
        red,
        emitted,
    )

    joined = "".join(emitted)
    assert secret not in joined, (
        f"the reconnected stream reassembled the raw secret: {joined!r}"
    )
    assert secret[-40:] not in joined, (
        f"the secret's tail escaped after the reconnect: {joined!r}"
    )
    assert " done" in joined, "the prose after the secret must still stream"
    assert red._tail == "", "the terminal flush must leave no held tail"


def test_stalled_connection_does_not_release_the_held_marker_prefix(fallback_only):
    """A watchdog stall ends the connection too; the tail must stay held."""
    red = _redactor()
    emitted = []

    outcome, _accepted = _relay_one_connection(
        [{"event": "message.delta", "delta": "key s"}],
        red,
        emitted,
        watchdog_secs=0.01,
        raw_lines=[": keepalive"],
        response_cls=_StallingSseResponse,
    )
    # The fake response delays before the keepalive, so the watchdog fires.
    assert outcome == "stalled", f"the watchdog must classify the stall, got {outcome}"
    assert "".join(emitted) == "key ", (
        f"a stalled connection must not release the held prefix, got {emitted!r}"
    )
    assert red._tail == "s"

    _relay_one_connection(
        [
            {"event": "message.delta", "delta": _FAKE_SK[1:] + " end"},
            {"event": "run.completed"},
        ],
        red,
        emitted,
    )

    joined = "".join(emitted)
    assert _FAKE_SK not in joined, f"the stall leaked the split key: {joined!r}"
    assert _FAKE_SK[-40:] not in joined


# ── 15. Split markers and env key names at EVERY position ──────────────────
#
# The maintainer's second reproduction: the prefix hold was case-sensitive and
# literal-only, and the env key-name pattern needs the WHOLE keyword. Splitting
# through those shapes leaked the value behind them. These cases enumerate
# every split position, not a sampled few.

_CASE_VARIANT_HEADERS = (
    "Authorization: Bearer ",
    "authorization: bearer ",
    "AUTHORIZATION: BEARER ",
    "Authorization: Bearer ",
)


@pytest.mark.parametrize("header", _CASE_VARIANT_HEADERS)
def test_every_split_of_the_authorization_header_stays_masked(fallback_only, header):
    """Every split position of the header must keep the value masked.

    The marker table stores the canonical lower-case spelling; a provider may
    capitalize it. A case-sensitive prefix check leaks 20 of the 22 split
    positions the maintainer drove through the real token frames.

    The value deliberately has NO marker of its own (``sk-`` etc.): with one,
    the value's own regex would mask it on the second delta and hide whether
    the split header kept its pin.
    """
    value = _PLAIN_TOKEN_VALUE

    for cut in range(1, len(header) + 1):
        out = _stream([header[:cut], header[cut:] + value])

        assert value not in out, (
            f"split at {cut} leaked the value behind the header: {out!r}"
        )
        assert value[-40:] not in out, (
            f"split at {cut} leaked the value's tail: {out!r}"
        )


@pytest.mark.parametrize(
    "name",
    [
        "OPENAI_API_KEY",
        "DB_PASSWORD",
        "PASSWORDS",
        "DB_PASSWORDS",
        "MY_TOKEN",
        "SERVICE_CREDENTIAL",
    ],
)
def test_every_split_of_an_env_key_name_keeps_the_value_pinned(fallback_only, name):
    """Every split inside an env key name must keep the value masked.

    The env key-name pattern only recognises a complete keyword, so a split
    inside the name leaves neither half matchable and the value behind it
    streams raw. No marker (``sk-`` etc.) is used here: the value has no
    shape of its own, so only the key name can pin it.
    """
    text = name + "=" + _PLAIN_TOKEN_VALUE

    for cut in range(1, len(name) + 1):
        out = _stream([text[:cut], text[cut:] + " tail"])

        assert _PLAIN_TOKEN_VALUE not in out, (
            f"split at {cut} leaked the value behind {name}: {out!r}"
        )
        assert _PLAIN_TOKEN_VALUE[-40:] not in out, (
            f"split at {cut} leaked the value's tail behind {name}: {out!r}"
        )


@pytest.mark.parametrize("name", ["myDB_PASSWORD", "theAPI_KEY", "svcCREDENTIAL"])
@pytest.mark.parametrize("gap", [0, 80])
def test_lowercase_prefixed_env_key_name_keeps_the_value_pinned(
    fallback_only, name, gap
):
    """A lowercase-prefixed assignment name is still a secret start.

    The one-shot fallback ``_ENV_RE`` has no left anchor, so
    ``myDB_PASSWORD=…`` is masked in the single-pass redactor. The stream
    hold must match that contract: the uppercase name run starts mid-word,
    so a token-boundary rule released the partial name, and enough
    whitespace before the value pushed it out of the 64-character emitted
    history, where the cross-frame check could no longer see it.
    """
    cut = len(name) - 4  # inside the keyword: neither half matches alone
    out = _stream(
        [name[:cut], name[cut:] + " " * gap, "=" + _PLAIN_TOKEN_VALUE]
    )

    assert _PLAIN_TOKEN_VALUE not in out, (
        f"split at {cut} leaked the value behind {name} (gap {gap}): {out!r}"
    )
    assert _PLAIN_TOKEN_VALUE[-40:] not in out


@pytest.mark.parametrize("name", ["PASSWORDS", "DB_PASSWORDS"])
def test_plural_password_key_names_mask_a_whole_delta(fallback_only, name):
    """The prefilter must flag plural PASSWORD keys before the tail is flushed."""
    out = _stream([name + "=" + _PLAIN_TOKEN_VALUE])
    assert _PLAIN_TOKEN_VALUE not in out, (
        f"a whole delta leaked the value behind {name}: {out!r}"
    )
    assert name + "=" in out


@pytest.mark.parametrize(
    "name,cut",
    [
        # 1/2/3-character cuts that land INSIDE the keyword: with the whole
        # keyword on the second delta the value would be pinned anyway, so
        # these cuts are the discriminating ones.
        ("API_KEY", 1),
        ("API_KEY", 2),
        ("API_KEY", 3),
        ("OPENAI_API_KEY", 10),  # "OPENAI_API" | "_KEY=…"
        ("OPENAI_API_KEY", 11),  # "OPENAI_API_" | "KEY=…"
        ("OPENAI_API_KEY", 13),  # "OPENAI_API_KE" | "Y=…"
    ],
)
def test_reconnect_holds_a_split_env_key_name(fallback_only, name, cut):
    """Through the relay: a split env key name pins the value across a reconnect."""
    text = name + "=" + _PLAIN_TOKEN_VALUE

    red = _redactor()
    emitted = []
    outcome, _accepted = _relay_one_connection(
        [{"event": "message.delta", "delta": text[:cut]}],
        red,
        emitted,
    )
    assert outcome == "eof"

    _relay_one_connection(
        [
            {"event": "message.delta", "delta": text[cut:] + " done"},
            {"event": "run.completed"},
        ],
        red,
        emitted,
    )

    joined = "".join(emitted)
    assert _PLAIN_TOKEN_VALUE not in joined, (
        f"the reconnected relay leaked the env value: {joined!r}"
    )
    assert _PLAIN_TOKEN_VALUE[-40:] not in joined
    assert " done" in joined


# ── 16. The streaming exit holds the same shapes ───────────────────────────
#
# The relay is not the only live path: api/streaming.py's token callback feeds
# the same SSE contract. Drive the REAL `_run_agent_streaming` with a fake
# agent whose stream_delta_callback fires on each piece, and assert the queued
# token frames never carry the raw value.


def _drive_token_stream(
    monkeypatch, deltas, *, reasoning_events=None, reasoning_deltas=None,
    stop_after_reasoning=False, return_session=False,
):
    """Drive *deltas* through the real streaming bridge; return queued events."""
    import api.streaming as streaming

    run_suffix = uuid.uuid4().hex[:8]

    class FakeSession:
        def __init__(self):
            self.session_id = "issue8901_token_split_" + run_suffix
            self.title = "Token split"
            self.workspace = "/tmp"
            self.model = "gpt-test"
            self.model_provider = None
            self.profile = None
            self.personality = None
            self.messages = []
            self.context_messages = []
            self.input_tokens = 0
            self.output_tokens = 0
            self.estimated_cost_usd = 0.0
            self.cache_read_tokens = 0
            self.cache_write_tokens = 0
            self.tool_calls = []
            self.gateway_routing = None
            self.gateway_routing_history = []
            self.active_stream_id = ""
            self.pending_user_message = None
            self.pending_attachments = []
            self.pending_started_at = None
            self.context_length = 0
            self.threshold_tokens = 0
            self.last_prompt_tokens = 0
            self.llm_title_generated = True

        def save(self, *args, **kwargs):
            pass

        def compact(self):
            return {"session_id": self.session_id}

    class TokenAgent:
        def __init__(
            self,
            model=None,
            provider=None,
            base_url=None,
            platform=None,
            quiet_mode=False,
            enabled_toolsets=None,
            fallback_model=None,
            session_id=None,
            session_db=None,
            prefill_messages=None,
            stream_delta_callback=None,
            reasoning_callback=None,
            tool_progress_callback=None,
            clarify_callback=None,
            interim_assistant_callback=None,
            **_kwargs,
        ):
            self.stream_delta_callback = stream_delta_callback
            self.reasoning_callback = reasoning_callback
            self.tool_progress_callback = tool_progress_callback
            self.interim_assistant_callback = interim_assistant_callback
            self.context_compressor = None
            self.session_prompt_tokens = 0
            self.session_completion_tokens = 0
            self.session_estimated_cost_usd = 0
            self.session_cache_read_tokens = 0
            self.session_cache_write_tokens = 0
            self.reasoning_config = None
            self.ephemeral_system_prompt = None
            self._last_error = None

        def run_conversation(self, **kwargs):
            assert self.stream_delta_callback is not None
            for event in reasoning_events or []:
                assert self.tool_progress_callback is not None
                self.tool_progress_callback(*event)
            for piece in reasoning_deltas or []:
                assert self.reasoning_callback is not None
                self.reasoning_callback(piece)
            if stop_after_reasoning:
                assert streaming.cancel_stream(fake_stream_id) is True
            for piece in deltas:
                self.stream_delta_callback(piece)
            history = kwargs.get("conversation_history", [])
            return {
                "messages": history + [
                    {"role": "user", "content": kwargs["persist_user_message"]},
                    {"role": "assistant", "content": "".join(deltas)},
                ]
            }

        def interrupt(self, _message):
            pass

    fake_session = FakeSession()
    fake_stream_id = "stream_issue8901_token_split_" + run_suffix
    fake_session.active_stream_id = fake_stream_id
    fake_queue = queue.Queue()
    fake_runtime_module = types.ModuleType("hermes_cli.runtime_provider")
    runtime_payload = {"provider": "openai", "base_url": None, "platform": None}
    runtime_payload["api_" + "key"] = "***"
    fake_runtime_module.__dict__["resolve_runtime_provider"] = mock.Mock(
        return_value=runtime_payload
    )
    fake_hermes_cli = types.ModuleType("hermes_cli")
    fake_hermes_cli.__dict__["runtime_provider"] = fake_runtime_module
    fake_hermes_state = types.ModuleType("hermes_state")
    fake_hermes_state.__dict__["SessionDB"] = mock.Mock(return_value=None)
    injected = {
        "hermes_cli": fake_hermes_cli,
        "hermes_cli.runtime_provider": fake_runtime_module,
        "hermes_state": fake_hermes_state,
    }
    saved = {k: sys.modules.get(k, _MISSING) for k in injected}
    sys.modules.update(injected)
    try:
        with mock.patch.multiple(
            "api.streaming",
            get_session=mock.Mock(return_value=fake_session),
            _get_ai_agent=mock.Mock(return_value=TokenAgent),
            resolve_model_provider=mock.Mock(
                return_value=("gpt-test", "openai", None)
            ),
        ), mock.patch("api.config.get_config", return_value={}), mock.patch(
            "api.config._resolve_cli_toolsets", return_value=[]
        ):
            streaming.STREAMS[fake_stream_id] = fake_queue
            streaming._run_agent_streaming(
                session_id=fake_session.session_id,
                msg_text="scan",
                model="gpt-test",
                workspace="/tmp",
                stream_id=fake_stream_id,
            )
    finally:
        streaming.STREAMS.pop(fake_stream_id, None)
        for k, prev in saved.items():
            if prev is _MISSING:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = prev

    events = list(fake_queue.queue)
    if return_session:
        return events, fake_session
    return events


@pytest.mark.parametrize("cut", [1, 2, 3])
def test_streaming_path_holds_a_marker_prefix_across_token_callbacks(
    fallback_only, monkeypatch, cleanup_test_sessions, cut
):
    """The live streaming exit must not emit a split marker's prefix."""
    secret = _FAKE_SK
    events = _drive_token_stream(
        monkeypatch, ["key " + secret[:cut], secret[cut:] + " done"]
    )

    tokens = "".join(
        payload.get("text") or ""
        for event, payload in events
        if event == "token" and isinstance(payload, dict)
    )

    assert secret not in tokens, (
        f"the streaming exit reassembled the raw secret across deltas: {tokens!r}"
    )
    assert secret[-40:] not in tokens
    assert "key " in tokens, "the prose before the secret must still stream"
    assert " done" in tokens, "the prose after the secret must still stream"


def test_streaming_reasoning_available_frames_keep_one_redactor_window(
    fallback_only, monkeypatch, cleanup_test_sessions
):
    """Consecutive reasoning frames must not flush a split marker between feeds."""
    head = "the key is " + _FAKE_SK[:3]
    body = _FAKE_SK[3:]
    events = _drive_token_stream(
        monkeypatch,
        ["done"],
        reasoning_events=[
            ("reasoning.available", None, head, None),
            ("reasoning.available", None, body, None),
        ],
    )

    reasoning = "".join(
        payload.get("text") or ""
        for event, payload in events
        if event == "reasoning" and isinstance(payload, dict)
    )
    assert body[:-1] not in reasoning, (
        f"a reasoning frame must not release the marker before the next feed: {reasoning!r}"
    )
    assert _FAKE_SK not in reasoning
    assert "the key is " in reasoning, "the prose before the key must still stream"


def test_local_agent_real_stop_persists_the_held_reasoning_tail(
    fallback_only, monkeypatch, cleanup_test_sessions
):
    """The local Agent callback feeds the same Stop projection as Gateway workers."""
    events, session = _drive_token_stream(
        monkeypatch,
        [],
        reasoning_deltas=["Let me think"],
        stop_after_reasoning=True,
        return_session=True,
    )
    partials = [
        msg for msg in session.messages
        if isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("_partial")
    ]
    assert partials, "real Stop must persist a partial assistant message"
    assert partials[-1].get("reasoning") == "Let me think", (
        f"local Agent Stop lost the held reasoning tail: {partials[-1]!r}"
    )
    assert any(event == "cancel" for event, _payload in events)


@pytest.mark.parametrize("cut", [10, 11])
def test_streaming_path_holds_a_split_env_key_name(
    fallback_only, monkeypatch, cleanup_test_sessions, cut
):
    """The live streaming exit must pin an env value behind a split key name."""
    text = "OPENAI_API_KEY=" + _PLAIN_TOKEN_VALUE

    events = _drive_token_stream(
        monkeypatch, [text[:cut], text[cut:] + " done"]
    )
    tokens = "".join(
        payload.get("text") or ""
        for event, payload in events
        if event == "token" and isinstance(payload, dict)
    )

    assert _PLAIN_TOKEN_VALUE not in tokens, (
        f"the streaming exit leaked the env value across deltas: {tokens!r}"
    )
    assert _PLAIN_TOKEN_VALUE[-40:] not in tokens
    assert " done" in tokens


def test_local_agent_stop_cannot_snapshot_between_feed_and_snapshot_input_updates(
    fallback_only, monkeypatch, cleanup_test_sessions
):
    """Local Agent feed + projection + mirror share the Stop sync boundary.

    Greptile round-4: the local Agent callback advanced its reasoning redactor,
    refreshed STREAM_REASONING_CANCEL_TAIL and only later appended the released
    text to STREAM_REASONING_TEXT — all outside STREAMS_LOCK. A Stop between
    those steps could snapshot a pair from different moments and persist
    truncated reasoning. Pause at snapshot_tail() (after feed(), before the
    projection/mirror writes) while a REAL cancel_stream() runs; the Stop must
    block on the producer's lock and then persist the complete reasoning.
    """
    import traceback
    import api.streaming as streaming
    from api import config as config_mod

    # Keep this test's own agent out of LRU-eviction side effects on agents
    # cached by earlier tests in the same process (the shard runs thousands).
    monkeypatch.setattr(config_mod, "SESSION_AGENT_CACHE_MAX", 10**6)

    run_suffix = uuid.uuid4().hex[:8]
    stream_id = "stream_issue8901_midfeed_" + run_suffix
    entered = threading.Event()
    resume = threading.Event()
    gate = threading.Event()
    original_snapshot_tail = streaming.StreamDeltaRedactor.snapshot_tail
    paused = {"hit": False}

    def paused_snapshot_tail(self):
        value = original_snapshot_tail(self)
        if not paused["hit"]:
            paused["hit"] = True
            entered.set()
            assert resume.wait(30), "snapshot_tail pause timed out"
        return value

    # Patch the class bound in api.streaming, not helpers.StreamDeltaRedactor:
    # another test reloads api.helpers, which replaces the module attribute
    # while streaming keeps the class object it imported at module load.
    monkeypatch.setattr(
        streaming.StreamDeltaRedactor, "snapshot_tail", paused_snapshot_tail
    )

    class FakeSession:
        def __init__(self):
            self.session_id = "issue8901_midfeed_" + run_suffix
            self.title = "Mid-feed stop"
            self.workspace = "/tmp"
            self.model = "gpt-test"
            self.model_provider = None
            self.profile = None
            self.personality = None
            self.messages = []
            self.context_messages = []
            self.input_tokens = 0
            self.output_tokens = 0
            self.estimated_cost_usd = 0.0
            self.cache_read_tokens = 0
            self.cache_write_tokens = 0
            self.tool_calls = []
            self.gateway_routing = None
            self.gateway_routing_history = []
            self.active_stream_id = stream_id
            self.pending_user_message = "scan"
            self.pending_attachments = []
            self.pending_started_at = None
            self.context_length = 0
            self.threshold_tokens = 0
            self.last_prompt_tokens = 0
            self.llm_title_generated = True

        def save(self, *args, **kwargs):
            pass

        def compact(self):
            return {"session_id": self.session_id}

    class PausingAgent:
        def __init__(
            self,
            *,
            stream_delta_callback=None,
            reasoning_callback=None,
            tool_progress_callback=None,
            clarify_callback=None,
            interim_assistant_callback=None,
            **_kwargs,
        ):
            self.stream_delta_callback = stream_delta_callback
            self.reasoning_callback = reasoning_callback
            self.tool_progress_callback = tool_progress_callback
            self.interim_assistant_callback = interim_assistant_callback
            self.context_compressor = None
            self.session_prompt_tokens = 0
            self.session_completion_tokens = 0
            self.session_estimated_cost_usd = 0
            self.session_cache_read_tokens = 0
            self.session_cache_write_tokens = 0
            self.reasoning_config = None
            self.ephemeral_system_prompt = None
            self._last_error = None

        def run_conversation(self, **kwargs):
            assert self.reasoning_callback is not None
            self.reasoning_callback("Let me think")
            # Keep the worker from racing to a successful writeback between
            # releasing the feed lock and Stop returning.
            if not gate.wait(30):
                raise AssertionError("worker gate timed out")
            history = kwargs.get("conversation_history", [])
            return {
                "messages": history + [
                    {"role": "user", "content": kwargs["persist_user_message"]},
                    {"role": "assistant", "content": "done"},
                ]
            }

        def interrupt(self, _message):
            pass

    fake_session = FakeSession()
    fake_queue = queue.Queue()
    fake_runtime_module = types.ModuleType("hermes_cli.runtime_provider")
    runtime_payload = {"provider": "openai", "base_url": None, "platform": None}
    runtime_payload["api_" + "key"] = "***"
    fake_runtime_module.__dict__["resolve_runtime_provider"] = mock.Mock(
        return_value=runtime_payload
    )
    fake_hermes_cli = types.ModuleType("hermes_cli")
    fake_hermes_cli.__dict__["runtime_provider"] = fake_runtime_module
    fake_hermes_state = types.ModuleType("hermes_state")
    fake_hermes_state.__dict__["SessionDB"] = mock.Mock(return_value=None)
    injected = {
        "hermes_cli": fake_hermes_cli,
        "hermes_cli.runtime_provider": fake_runtime_module,
        "hermes_state": fake_hermes_state,
    }
    saved_modules = {k: sys.modules.get(k, _MISSING) for k in injected}
    sys.modules.update(injected)
    try:
        with mock.patch.multiple(
            "api.streaming",
            get_session=mock.Mock(return_value=fake_session),
            _get_ai_agent=mock.Mock(return_value=PausingAgent),
            resolve_model_provider=mock.Mock(
                return_value=("gpt-test", "openai", None)
            ),
        ), mock.patch("api.config.get_config", return_value={}), mock.patch(
            "api.config._resolve_cli_toolsets", return_value=[]
        ):
            with config_mod.STREAMS_LOCK:
                streaming.STREAMS[stream_id] = fake_queue
                # Production publishes the launch-phase claim with the STREAMS
                # entry; without it a background orphan reaper (started by
                # earlier tests in the same process) can reap this stream
                # before the worker admits itself.
                config_mod.publish_pre_admission_claim(stream_id, streams_lock_held=True)
            worker_errors = []

            def _run_worker():
                try:
                    streaming._run_agent_streaming(
                        session_id=fake_session.session_id,
                        msg_text="scan",
                        model="gpt-test",
                        workspace="/tmp",
                        stream_id=stream_id,
                    )
                except BaseException:
                    worker_errors.append(traceback.format_exc())

            worker = threading.Thread(target=_run_worker, daemon=True)
            worker.start()
            if not entered.wait(20):
                _frames = sys._current_frames()
                _stacks = "".join(
                    f"--- thread {tid} ---\n" + "".join(traceback.format_stack(frame))
                    for tid, frame in _frames.items()
                )
                _cancel_flag = streaming.CANCEL_FLAGS.get(stream_id)
                _state = {
                    "in_streams": stream_id in streaming.STREAMS,
                    "agent_registered": streaming.AGENT_INSTANCES.get(stream_id) is not None,
                    "projection_has_key": stream_id in config_mod.STREAM_REASONING_CANCEL_TAIL,
                    "mirror_has_key": stream_id in config_mod.STREAM_REASONING_TEXT,
                    "cancel_set": _cancel_flag.is_set() if _cancel_flag is not None else None,
                    "queue": list(fake_queue.queue),
                }
                raise AssertionError(
                    "local worker must reach the reasoning feed's snapshot_tail "
                    f"call; state={_state!r}; worker_errors={worker_errors!r}; "
                    f"stacks={_stacks}"
                )

            stop_started = threading.Event()
            stop_done = threading.Event()
            stop_result = []

            def _stop():
                stop_started.set()
                stop_result.append(streaming.cancel_stream(stream_id))
                stop_done.set()

            stopper = threading.Thread(target=_stop, daemon=True)
            stopper.start()
            assert stop_started.wait(10), "Stop thread must start"
            assert not stop_done.wait(0.5), (
                "local Stop returned while the reasoning feed sat between the "
                "redactor advance and the projection/mirror updates"
            )
            resume.set()
            assert stop_done.wait(20), (
                "local Stop must complete after the feed critical section"
            )
            assert stop_result == [True], "real Stop must cancel the local stream"
            gate.set()
            worker.join(20)
            assert not worker.is_alive(), "local worker must exit after Stop"
    finally:
        streaming.STREAMS.pop(stream_id, None)
        try:
            config_mod.PRE_ADMISSION_CLAIMS.pop(stream_id, None)
        except Exception:
            pass
        for _registry_name in (
            "CANCEL_FLAGS",
            "STREAM_PARTIAL_TEXT",
            "STREAM_REASONING_TEXT",
            "STREAM_REASONING_CANCEL_TAIL",
            "STREAM_LIVE_TOOL_CALLS",
            "STREAM_LAST_EVENT_ID",
            "AGENT_INSTANCES",
        ):
            _registry = getattr(streaming, _registry_name, None)
            if isinstance(_registry, dict):
                _registry.pop(stream_id, None)
        for k, prev in saved_modules.items():
            if prev is _MISSING:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = prev

    partials = [
        msg for msg in fake_session.messages
        if isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("_partial")
    ]
    assert partials, "real Stop must persist a partial assistant message"
    assert partials[-1].get("reasoning") == "Let me think", (
        "local Stop interleaving must persist the COMPLETE reasoning, got "
        f"{partials[-1]!r}"
    )


# ── 17. Greptile P1 round: unterminated PEM, mid-word split markers, policy ──
#
# Three P1 findings on the review head:
#   1. An unterminated PEM block (BEGIN arrived, END has not) whose body outruns
#      _STREAM_DELTA_PEM_WINDOW: _mask_runs_to_buffer_end sees masked == segment
#      (the fallback redactor deliberately keeps a BEGIN-without-END block
#      unchanged) and classifies it as a false positive, so the cut unpins and
#      every later marker-free body delta streams raw.
#   2. A marker split inside a word (…AK | IAQ7…, i.e. the AKIA marker cut
#      mid-word): the prefix tail is released because
#      _prefix_starts_at_word_boundary fails, yet the one-shot
#      pass masks the joined text mid-word (_EMBEDDED_AWS_ACCESS_KEY_RE and
#      _AUTH_HDR_RE have no left anchor), so the partial marker and body leak
#      before the cross-frame check can see a complete shape.
#   3. A policy secret split 95/1 with _PREFIX_SUBSTRINGS empty: _stream_secret_starts
#      only records a complete policy match, and _STREAM_MARKER_PREFIXES holds no
#      literal for the plugin prefix, so the head is released, _emitted_tail drops
#      it, and _close_cross_frame_secret never sees the whole secret.


def test_unterminated_pem_body_is_held_past_the_pem_window(fallback_only):
    """PEM BEGIN with no END yet: body beyond the PEM window must stay pinned.

    The fallback redactor keeps a BEGIN-without-END block unchanged, so a
    masked==segment verdict at the window edge is NOT a false positive — the
    base64 body is a live secret whose END may arrive with a later delta.
    Releasing it streams the marker-free body in the clear.
    """
    body = ("Q7MR2A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v2W3x4Y5z6" * 400)
    pem = "-----BEGIN PRIVATE KEY-----\n" + body  # END never arrives in-stream
    assert len(pem) > helpers._STREAM_DELTA_PEM_WINDOW

    red = _redactor()
    emitted = [red.feed(pem[i : i + 512]) for i in range(0, len(pem), 512)]
    mid = "".join(emitted)

    assert "-----BEGIN" not in mid, "the PEM header must not stream before its END"
    assert body[-120:] not in mid, (
        "the marker-free PEM body leaked once the buffer passed the PEM window"
    )


def test_mid_word_split_aws_key_never_releases_the_marker_head(fallback_only):
    """A split AWS key whose marker sits mid-word must not leak either half.

    The one-shot pass masks an embedded AKIA key (_EMBEDDED_AWS_ACCESS_KEY_RE
    has no left anchor), so the split can legally begin mid-word; the tail
    window must therefore hold the marker prefix mid-word too instead of
    releasing "AK" and the following body before the cross-frame check sees a
    complete shape.
    """
    secret = _FAKE_AKIA  # "AKIA" + 16 body chars
    out = _stream(["xx" + secret[:2], secret[2:12], secret[12:] + " tail"])

    assert secret not in out, "the split AWS key must not reassemble in the clear"
    assert secret[:12] not in out, (
        f"the marker head and body prefix leaked mid-word: {out!r}"
    )


@pytest.mark.parametrize("scheme", ["Bearer", "Bot"])
def test_mid_word_split_authorization_header_prefix_is_held(fallback_only, scheme):
    """A split Authorization header whose marker sits mid-word holds the prefix.

    _AUTH_HDR_RE matches without a left anchor, so a provider may split the
    Bearer/Bot header inside a word (``xxxAuthorization: Be`` | ``arer …``);
    the first frame must release only the prose before the marker, never the
    partial header.
    """
    value = _PLAIN_TOKEN_VALUE
    red = _redactor()
    first = red.feed("xxxAuthorization: " + scheme[:2])

    assert first == "xxx", (
        f"the split header prefix must be held, got {first!r}"
    )
    rest = red.feed(scheme[2:] + " " + value + " done") + red.flush()
    out = first + rest
    assert value not in out, "the header value must not reassemble in the clear"
    assert value[-40:] not in out
    assert "Authorization: " + scheme[:2] not in first, (
        f"the partial header streamed raw in the first frame: {first!r}"
    )


def test_policy_secret_split_with_empty_substrings_stays_held(monkeypatch):
    """A policy secret split 95/1 with substrings=() must not lose its start.

    With _PREFIX_SUBSTRINGS empty and a matcher that only recognises the
    complete secret, _stream_secret_starts records nothing until the whole
    token arrives; the released head then falls out of the 64-char emitted
    window, so the tail reassembles in the clear. The policy's literal prefix
    must pin the cut from the first frame.
    """
    token = "nvapi" + "-" + ("Ab3xY9" * 16)[:89]  # 95 chars; needs the full {89} body
    pattern = r"nvapi-[A-Za-z0-9]{89}"
    state = _fake_plugin_policy(token, prefix_re=re.compile(pattern), substrings=())
    monkeypatch.setattr(helpers, "_current_redaction_policy", lambda: state)

    out = _stream([token[:94], token[94:] + " done"])

    assert token not in out, "the split policy secret reassembled in the clear"
    assert token[30:] not in out, (
        "the policy secret's tail escaped once the head left the emitted window"
    )
    assert " done" in out, "the prose after the secret must still stream"


@pytest.mark.parametrize("split", range(1, 7))
def test_policy_secret_split_inside_compiled_literal_prefix(monkeypatch, split):
    """Every split inside the Agent-compiled policy literal must stay pinned.

    ``_PREFIX_RE`` wraps each accepted prefix in a non-capturing group. When
    ``_PREFIX_SUBSTRINGS`` is empty, scanning only complete extracted literals
    releases a head split inside ``nvapi-``; the following body chunks then
    fall out of the bounded cross-frame window before the whole token matches.
    """
    token = "nvapi" + "-" + ("Ab3xY9" * 16)[:89]
    pattern = (
        r"(?<![A-Za-z0-9_-])"
        r"((?:nvapi-[A-Za-z0-9]{89})|(?:sk-[A-Za-z0-9]{32}))"
    )
    state = _fake_plugin_policy(token, prefix_re=re.compile(pattern), substrings=())
    monkeypatch.setattr(helpers, "_current_redaction_policy", lambda: state)

    out = _stream([token[:split], token[split:50], token[50:] + " done"])

    assert token not in out, "the split policy secret reassembled in the clear"
    assert token[:50] not in out, (
        "the compiled policy pattern released its head and first body chunk in the clear"
    )
    assert token[30:50] not in out, (
        "the compiled policy pattern lost its start after the first two characters"
    )
    assert " done" in out, "the prose after the secret must still stream"


def test_mid_word_split_redaction_keeps_ordinary_prose_whole(fallback_only):
    """Control: the mid-word hold must not split ordinary words.

    Only the marker families the one-shot pass masks WITHOUT a left anchor
    (embedded AKIA, embedded Authorization header) may be held mid-word; words
    ending in other markers' opening letters ("check"→ck, "dog"→g, "break"→ak
    is NOT a marker prefix here) keep their frames.
    """
    for word in ("a quick check", "ok", "look", "the lazy dog", "Let me think"):
        red = _redactor()
        first = red.feed(word)
        assert first == word, (
            f"an ordinary delta must not be split across frames: {first!r}"
        )
        assert red.flush() == "", "nothing is held, so the flush is empty"
