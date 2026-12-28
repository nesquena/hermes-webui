"""Large-string redaction memo is policy-scoped and bounded.

``_redact_fn_cached`` memoizes strings up to 16,384 characters in
``_redact_fn_lru``. Strings above that cap dominate the cost of a large
session (measured: 59 large strings, 29 unique, 1.68 s per request on a real
22 MB session), so they are memoized in a second store belonging to the same
redaction policy state.

That store is only safe because it is BOUND TO THE POLICY:

* ``agent.redact.register_redaction_patterns()`` lets a plugin extend the
  secret matcher at runtime (rebinds ``_PREFIX_RE``/``_PREFIX_SUBSTRINGS``);
* ``register_vault_redaction_value()`` adds an exact vault secret to a
  per-profile registry and rebinds NO prefix global.

``_sync_redaction_policy()`` builds a fresh memo whenever the policy identity
moves (prefix objects or vault registry digest), so a blob primed before such
a registration is never served again — and an in-flight computation under the
old policy lands in the retired memo.

Contract verified here:
  1. a large string is redacted exactly like the uncached redactor;
  2. a repeated call on the same large string is a memo hit (one redactor
     call) and never touches the small-string LRU;
  3. plugin pattern registration retires the memo (fail-closed);
  4. vault value registration retires the memo (fail-closed);
  5. the memo is bounded by entry count, per-entry size and retained bytes;
  6. an in-flight old-policy result is never served after registration;
  7. production-registry regression: prime a large string carrying a token the
     redactor does not know yet, register a runtime pattern for it, and the
     NEXT ``redact_session_data`` response is redacted.
"""
import functools
import inspect
import sys
import threading
import types
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import helpers  # noqa: E402
from api.helpers import (  # noqa: E402
    _LargeRedactionMemo,
    _REDACT_CACHE_MAX_TEXT_LEN,
    _redact_fn_cached,
    _redact_fn_uncached,
    _redact_text,
    redact_session_data,
)

SECRET = "gh" + "p_" + "0123456789abcdefghijklmnopqrstuvwxyzAB"


@pytest.fixture(autouse=True)
def _isolate_small_cache():
    """Start and finish with an empty small-string LRU."""
    helpers._redact_fn_lru.cache_clear()
    yield
    helpers._redact_fn_lru.cache_clear()


def _big(secret: str, size: int) -> str:
    """String of exactly ``size`` characters carrying ``secret`` near the middle.

    The secret sits at the midpoint so truncating the filler never drops it
    (the old helper appended the secret after ``size`` characters of filler,
    which silently truncated it out and made the "secret absent" assertion
    vacuous).
    """
    unit = "lorem ipsum dolor sit amet "
    filler = unit * (size // len(unit) + 2)
    wrapped = f" {secret} "  # stub prefix matcher needs word boundaries
    head = filler[: size // 2]
    tail = filler[: size - len(head) - len(wrapped)]
    text = head + wrapped + tail
    assert len(text) == size and secret in text
    return text


# ── 1/2. Memoization within one policy ──────────────────────────────────────

_STUB_SOURCE = r'''
import re

_BUILTIN = r"zzbuiltin_[A-Za-z0-9]{12,}"
_PLUGIN_PREFIX_PATTERNS = []
_VAULT_REDACTION_VALUES = {}
CALLS = []
GATE = {}


def _compile(patterns):
    return re.compile(r"(?<![A-Za-z0-9_-])(" + "|".join(patterns) + r")(?![A-Za-z0-9_-])")


_PREFIX_RE = _compile([_BUILTIN])
_PREFIX_SUBSTRINGS = ("zzbuiltin_",)


def vault_scope():
    return "profile-test"


def vault_values(scope):
    return tuple(_VAULT_REDACTION_VALUES.get(scope) or ())


def register_vault_redaction_value(value):
    _VAULT_REDACTION_VALUES.setdefault(vault_scope(), {})[value] = None


def redact_sensitive_text(text, force=False):
    CALLS.append(text)
    prefix_re, substrings = _PREFIX_RE, _PREFIX_SUBSTRINGS  # snapshot, like one call does
    vault = vault_values(vault_scope())
    gate = GATE.pop(text, None)
    if gate is not None:
        gate["barrier"].wait()  # the OLD policy is snapshotted
        gate["release"].wait(5)
    for value in vault:
        if value in text:
            text = text.replace(value, "[vault-redacted]")
    if any(p in text for p in substrings):
        text = prefix_re.sub("[stub-redacted]", text)
    return text


def register_redaction_patterns(patterns, source="plugin"):
    global _PREFIX_RE, _PREFIX_SUBSTRINGS
    _PLUGIN_PREFIX_PATTERNS.extend(patterns)
    combined = [_BUILTIN] + _PLUGIN_PREFIX_PATTERNS
    _PREFIX_RE = _compile(combined)
    _PREFIX_SUBSTRINGS = tuple(p.split("[", 1)[0] for p in combined)
    return len(patterns)
'''

_STUB_TOKEN = "acme_live_" + "Q7r8S9t0U1v2W3x4"
_STUB_PATTERN = r"acme_live_[A-Za-z0-9]{16}"
_VAULT_SECRET = "hunter2-" + "vault-password-9f8e7d"


def _stub_agent_module(source=_STUB_SOURCE):
    module = types.ModuleType("agent.redact")
    exec(compile(source, "<stub agent.redact>", "exec"), module.__dict__)
    return module


def _build_with_stub(module):
    agent_module = types.ModuleType("agent")
    agent_module.redact = module
    stub_modules = {"agent": agent_module, "agent.redact": module}
    with mock.patch.dict(sys.modules, stub_modules):
        return helpers._build_redact_fn(), stub_modules


@pytest.fixture
def stub_redactor():
    """api.helpers redacts through a stub agent module (no reload)."""
    module = _stub_agent_module()
    redact_fn, stub_modules = _build_with_stub(module)
    assert redact_fn.__name__ == "_combined_redact"
    lru = functools.lru_cache(maxsize=64)(redact_fn)
    with mock.patch.dict(sys.modules, stub_modules), mock.patch.object(
        helpers, "_redact_fn_uncached", redact_fn
    ), mock.patch.object(helpers, "_redact_fn_lru", lru):
        helpers._redact_fn_lru.cache_clear()
        yield module
        helpers._redact_fn_lru.cache_clear()


def test_large_string_redaction_matches_uncached():
    text = _big(SECRET, _REDACT_CACHE_MAX_TEXT_LEN + 5000)
    assert len(text) > _REDACT_CACHE_MAX_TEXT_LEN
    assert _redact_fn_cached(text) == _redact_fn_uncached(text)
    assert SECRET not in _redact_fn_cached(text)


def test_large_string_is_memoized_within_one_policy(stub_redactor):
    token = "zzbuiltin_" + "A" * 16  # the stub's builtin pattern redacts it
    text = _big(token, _REDACT_CACHE_MAX_TEXT_LEN + 7000)

    first = _redact_fn_cached(text)
    assert token not in first
    assert stub_redactor.CALLS.count(text) == 1

    second = _redact_fn_cached(text)
    assert second == first
    assert stub_redactor.CALLS.count(text) == 1, "second call must be a memo hit"

    info = helpers._redact_fn_lru.cache_info()
    assert info.hits == 0 and info.misses == 0 and info.currsize == 0, (
        "large string reached the small-string LRU"
    )


def test_small_strings_still_use_the_small_cache():
    small = f"small text {SECRET}"
    assert len(small) <= _REDACT_CACHE_MAX_TEXT_LEN
    first = _redact_fn_cached(small)
    second = _redact_fn_cached(small)
    assert first == second
    assert SECRET not in first
    assert helpers._redact_fn_lru.cache_info().hits >= 1


# ── 3/4. Policy changes retire the memo ─────────────────────────────────────


def test_plugin_registration_retires_the_large_memo(stub_redactor):
    text = _big(_STUB_TOKEN, _REDACT_CACHE_MAX_TEXT_LEN + 3000)
    primed = _redact_fn_cached(text)
    assert _STUB_TOKEN in primed, "the stub does not know this token shape yet"
    assert stub_redactor.CALLS.count(text) == 1

    assert stub_redactor.register_redaction_patterns([_STUB_PATTERN]) == 1

    after = _redact_fn_cached(text)
    assert _STUB_TOKEN not in after
    assert stub_redactor.CALLS.count(text) == 2, "memo was not retired by the registration"


def test_vault_registration_retires_the_large_memo(stub_redactor):
    text = _big(_VAULT_SECRET, _REDACT_CACHE_MAX_TEXT_LEN + 3000)
    assert _VAULT_SECRET in _redact_fn_cached(text)
    assert stub_redactor.CALLS.count(text) == 1

    stub_redactor.register_vault_redaction_value(_VAULT_SECRET)

    after = _redact_fn_cached(text)
    assert _VAULT_SECRET not in after, "a vault secret registered after priming was served"
    assert "[vault-redacted]" in after


def test_unreadable_vault_state_serves_no_cached_redaction(stub_redactor):
    """Unknown vault state must never grant authority to a cache.

    An owner whose scope/registry cannot be read reports the unreadable
    fingerprint; while it is in force neither the small LRU nor the large memo
    may serve or store a redaction.
    """
    text = _big(_VAULT_SECRET, _REDACT_CACHE_MAX_TEXT_LEN + 3000)
    small = f"small text {_VAULT_SECRET}"

    # The registry exists (register_vault_redaction_value is present) but
    # cannot be located/read: `_vault_registry_state()` must report unknown.
    with mock.patch.object(helpers, "_vault_registry_owner", lambda _m: (None, None)):
        assert helpers._vault_registry_state()[0] == helpers._VAULT_REGISTRY_UNREADABLE
        first = _redact_fn_cached(text)
        second = _redact_fn_cached(text)
        assert first == second
        assert stub_redactor.CALLS.count(text) == 2, (
            "unreadable vault state served a cached large string"
        )
        assert helpers._current_redaction_policy()[6]._bytes == 0

        _redact_fn_cached(small)
        _redact_fn_cached(small)
        assert helpers._redact_fn_lru.cache_info().currsize == 0, (
            "unreadable vault state populated the small-string LRU"
        )


def test_in_flight_old_policy_result_is_not_served_after_registration(stub_redactor):
    """A thread computes TEXT under the old policy, a registration lands while
    it is inside the redactor, and its stale result must not be served."""
    text = _big(_STUB_TOKEN, _REDACT_CACHE_MAX_TEXT_LEN + 2000)
    barrier = threading.Barrier(2, timeout=5)
    release = threading.Event()
    stub_redactor.GATE[text] = {"barrier": barrier, "release": release}
    results = {}

    def compute_under_old_policy():
        results["a"] = _redact_fn_cached(text)

    worker = threading.Thread(target=compute_under_old_policy, daemon=True)
    worker.start()
    try:
        barrier.wait()
        assert stub_redactor.register_redaction_patterns([_STUB_PATTERN]) == 1
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert results["a"] == text, "precondition: A really computed under the old policy"

    after = _redact_fn_cached(text)
    assert _STUB_TOKEN not in after, "a pre-registration result was served after registration"


# ── 5. Bounds ───────────────────────────────────────────────────────────────


def test_large_memo_is_bounded_by_entries_and_bytes():
    memo = _LargeRedactionMemo(maxsize=2, max_retained_bytes=1 << 20)
    memo.put(b"a", "x" * 100)
    memo.put(b"b", "y" * 100)
    assert memo.get(b"a") == "x" * 100  # refresh recency
    memo.put(b"c", "z" * 100)
    assert memo.get(b"b") is None, "oldest entry must be evicted"
    assert memo.get(b"a") == "x" * 100 and memo.get(b"c") == "z" * 100

    tight = _LargeRedactionMemo(maxsize=8, max_retained_bytes=1024)
    tight.put(b"big", "x" * 1024)  # over the retained budget
    assert tight.get(b"big") is None
    assert tight._bytes == 0

    per_entry = _LargeRedactionMemo(maxsize=8, max_retained_bytes=1 << 20)
    oversized = "x" * (helpers._REDACT_LARGE_CACHE_MAX_ENTRY_BYTES + 1)
    per_entry.put(b"huge", oversized)
    assert per_entry.get(b"huge") is None


def test_large_memo_miss_is_none_not_a_module_global_sentinel():
    """The miss value is a value, not an `object()` compared with `is`.

    Another test in the same pytest session reloads `api.helpers`; that
    rebinds every module global while this test module still holds the old
    objects, so an identity-compared sentinel read as a HIT on every miss.
    """
    memo = _LargeRedactionMemo()
    assert memo.get(b"absent") is None
    memo.put(b"key", "redacted")
    assert memo.get(b"key") == "redacted"
    assert memo.get(b"other") is None


def test_oversized_string_still_redacts_without_being_retained():
    text = _big(SECRET, helpers._REDACT_LARGE_CACHE_MAX_ENTRY_BYTES + 1000)
    out = _redact_fn_cached(text)
    assert SECRET not in out
    assert out == _redact_fn_uncached(text)
    memo = helpers._current_redaction_policy()[6]
    assert memo._bytes == 0


# ── 7. Production-registry regression ───────────────────────────────────────
# Uses the REAL installed agent.redact registry (skipped when the agent is not
# importable): the module-level `_redact_fn_uncached` is `_combined_redact`
# only when `agent.redact` imported at helpers import time.

_RUNTIME_TOKEN = "nvapi-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v2W3x4Y5z6A7b8C9d0"
_RUNTIME_PATTERN = r"nvapi-[A-Za-z0-9]{60}"


@pytest.fixture
def agent_registry():
    redact = pytest.importorskip("agent.redact", reason="hermes-agent not installed")
    if not hasattr(redact, "register_redaction_patterns"):
        pytest.skip("installed agent.redact has no runtime pattern registry")
    # The regression is only meaningful when api.helpers redacts through the
    # SAME agent.redact module the registry lives in. A test that reloads
    # api.helpers under a stub agent.redact and never rebuilds it against the
    # real module breaks that for the rest of the session (as the agent
    # redactor or as fallback-only); report the cause here instead of an
    # opaque output diff after registration or a silent skip.
    bound = inspect.getclosurevars(helpers._redact_fn_uncached).nonlocals.get(
        "redact_sensitive_text"
    )
    if bound is not redact.redact_sensitive_text:
        where = (
            f"{bound.__module__}.{bound.__qualname__}"
            if callable(bound)
            else f"{helpers._redact_fn_uncached.__name__} (no agent redactor)"
        )
        pytest.fail(
            f"api.helpers redacts through {where}, not the live "
            "agent.redact.redact_sensitive_text: an earlier test left "
            "api.helpers bound to a stub agent.redact"
        )
    reset = getattr(redact, "_reset_plugin_redaction_patterns", None)
    if reset is None:
        pytest.skip("installed agent.redact has no registry reset seam")
    reset()
    yield redact
    reset()


def test_runtime_pattern_registration_is_honored_for_large_strings(agent_registry):
    """Prime → register → the next response must be redacted (fail-closed)."""
    # A marker the WebUI prefilter already trips on, so the large string goes
    # through the redactor both before and after registration.
    text = ("see https://example.invalid/docs lorem ipsum " * 500) + _RUNTIME_TOKEN + " tail"
    assert len(text) > _REDACT_CACHE_MAX_TEXT_LEN
    assert helpers._might_contain_sensitive_text(text)

    # Sanity: the installed registry does not know this token shape yet.
    # If it ever does, the test still proves the cache path stays honest.
    primed = _redact_text(text, _enabled=True)
    session_before = redact_session_data(
        {"messages": [{"role": "assistant", "content": text}]}
    )
    assert session_before["messages"][0]["content"] == primed

    accepted = agent_registry.register_redaction_patterns([_RUNTIME_PATTERN], source="test-7276")
    assert accepted == 1, "the registry rejected the probe pattern"

    oracle = _redact_fn_uncached(text)
    assert _RUNTIME_TOKEN not in oracle, "the registered pattern is not effective"

    assert _redact_text(text, _enabled=True) == oracle
    session_after = redact_session_data(
        {"messages": [{"role": "assistant", "content": text}]}
    )
    assert _RUNTIME_TOKEN not in session_after["messages"][0]["content"]
    assert session_after["messages"][0]["content"] == oracle
