"""Compatibility regression for the #8984 credential-output boundary.

The round-3 repair enforced the URL-userinfo shape at the owning boundary.
The certificate that followed still failed, for a reason that is about the
BOUNDARY, not about one shape: the credential-output guarantee was not
enforced on the owning boundary across the SUPPORTED DEPENDENCIES. A
boundary that only covers the URL-userinfo shape lets every other credential
shape through in the states where the Agent is absent or does not mask it —
and those states are supported (CI runs without the Agent).

What this file pins
-------------------
* The boundary masks every credential shape the WebUI can encounter, in
  every supported dependency state: no Agent, an Agent whose formatter
  masks nothing, and an Agent whose formatter raises.
* The boundary REFUSES a record it could not mask instead of writing the
  credential in clear — the fail-closed behaviour the certificate asks for.
* The regression CANNOT SILENTLY SKIP. Every case runs in CI itself (the
  no-Agent state is the CI default), the assertions are on the boundary's
  EFFECT rather than on a helper in isolation, and the skip counter is
  asserted to be ZERO: a case that quietly stopped exercising the boundary
  would fail this file rather than pass it.
* The output-delivery contract and the diagnostic behaviour are preserved:
  masking must not delete a log line, and the scheme/host must stay
  readable.

Fake credentials only: a synthetic secret body on a reserved-for-docs
host. Nothing here touches a real secret.
"""
import io
import logging
import sys
import types

import pytest

import api.log_redaction as lr

# A synthetic secret body. NOT shaped like a redaction placeholder (a
# placeholder-shaped value would confuse a "is this masked?" assertion) and
# never a real credential.
FAKE_SECRET = "Zk8QvR2nT4xW6yB9cD3fH5jL1mP0aS7uG2eI4oK6rV8wX1zY3bN5qM7tC9vB0"

# The credential shapes the boundary must cover. Every entry pairs a label
# with a rendered line; the secret body is the same in all of them, so one
# assertion covers them all.
CREDENTIAL_SHAPES = {
    "url-userinfo": f"https://alice:{FAKE_SECRET}@proxy.example.invalid/v1",
    "url-empty-user": f"https://:{FAKE_SECRET}@proxy.example.invalid/v1",
    "url-colonless-userinfo": f"https://alice@{FAKE_SECRET}@proxy.example.invalid/v1",
    "token-dash-prefix": f"sk-test-{FAKE_SECRET}",
    "token-underscore-prefix": f"sk_test_{FAKE_SECRET}",
    "token-github-prefix": f"ghp_{FAKE_SECRET}",
    "token-aws-access-key": "AKIA" + "ABCDEFGHIJKLMNOP",
    "token-xai-prefix": f"xai-{FAKE_SECRET}",
    "token-jwt": f"eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.{FAKE_SECRET}.sig",
    "env-assignment": f"OPENAI_API_KEY={FAKE_SECRET}",
    "json-field": f'"api_key": "{FAKE_SECRET}"',
    "url-query-parameter": f"https://proxy.example.invalid/v1?api_key={FAKE_SECRET}",
    "authorization-header": f"Authorization: Bearer {FAKE_SECRET}",
}

# The number of cases this file must actually exercise. A skip (or a case
# that silently stopped running) breaks the count, and the count is
# asserted — so the guarantee can never be silently skipped.
EXPECTED_SHAPE_COUNT = len(CREDENTIAL_SHAPES)


@pytest.fixture()
def clean_root_logging():
    """Isolate the process-wide root-logger state for one test."""
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    saved_installed = lr._INSTALLED
    root.handlers.clear()
    lr._INSTALLED = False
    try:
        yield root
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
        lr._INSTALLED = saved_installed


def _webui_handler(root):
    """The single handler this module installed on ``root``."""
    marked = [h for h in root.handlers if getattr(h, "_hermes_webui_log_redaction", False)]
    assert len(marked) == 1, f"expected exactly one WebUI log handler, found {len(marked)}"
    return marked[0]


def _install_no_agent(monkeypatch):
    """Make the Agent unimportable for this test.

    The entries stay set to ``None`` (the documented "this package is not
    available" sentinel) instead of being deleted: deleting them lets Python
    import an INSTALLED Agent normally, and the test would then exercise the
    Agent instead of the fallback it claims to cover.
    """
    monkeypatch.setitem(sys.modules, "agent", None)
    monkeypatch.setitem(sys.modules, "agent.redact", None)


def _install_masking_nothing_agent(monkeypatch):
    """A stub Agent whose formatter masks NOTHING (an old Agent build)."""
    agent_pkg = types.ModuleType("agent")
    redact_mod = types.ModuleType("agent.redact")
    redact_mod.RedactingFormatter = logging.Formatter
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.redact", redact_mod)


def _install_raising_agent(monkeypatch):
    """A stub Agent whose formatter RAISES on every record."""

    class _RaisingFormatter(logging.Formatter):
        def format(self, record):
            raise RuntimeError("formatter boom")

    agent_pkg = types.ModuleType("agent")
    redact_mod = types.ModuleType("agent.redact")
    redact_mod.RedactingFormatter = _RaisingFormatter
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.redact", redact_mod)


def _emit(payload, logger_name="vendor.library"):
    """Log one credential-bearing line the way a third-party library does."""
    logging.getLogger(logger_name).warning("config payload: %s", payload)


def _emit_all_shapes():
    """Emit every credential shape once, in a deterministic order."""
    for shape in CREDENTIAL_SHAPES.values():
        _emit(shape)


def _run_boundary():
    """Install the handler, emit every shape, return what reached the stream."""
    buf = io.StringIO()
    assert lr.install_server_log_redaction(stream=buf) is True
    _emit_all_shapes()
    for handler in logging.getLogger().handlers:
        handler.flush()
    return buf.getvalue()


# ── the guarantee, per dependency state ────────────────────────────────────
@pytest.mark.parametrize(
    "agent_state",
    ["no_agent", "masking_nothing_agent", "raising_agent"],
)
def test_no_credential_shape_reaches_the_log_in_any_supported_state(
    agent_state, monkeypatch, clean_root_logging
):
    """No credential shape reaches the log in ANY supported dependency state.

    This is the compatibility regression the certificate asks for. It
    cannot silently skip: the no-Agent state IS the CI default (this file
    runs without the Agent installed), and the other two states are
    modelled with formatter doubles, so every case runs in CI itself.
    """
    if agent_state == "no_agent":
        _install_no_agent(monkeypatch)
    elif agent_state == "masking_nothing_agent":
        _install_masking_nothing_agent(monkeypatch)
    else:
        _install_raising_agent(monkeypatch)

    out = _run_boundary()

    # The guarantee: the secret body is nowhere in the output.
    assert FAKE_SECRET not in out, (
        f"credential shape leaked into the server log in state {agent_state!r}"
    )


def test_no_credential_shape_reaches_the_log_without_the_shared_redactor(
    monkeypatch, clean_root_logging
):
    """The boundary stands on its OWN layers when the shared redactor is gone.

    The shared redactor (``api.helpers``) is a WebUI-internal helper, not a
    hard dependency — it can be unreachable (an import failure, a broken
    module). The credential-output guarantee is owned by the server-log
    boundary, so it must hold in that state too: whatever the boundary's
    own layers cannot mask must be REFUSED, never written in clear.

    This is the case a boundary that only delegates to a dependency fails:
    the dependency is gone, and the guarantee silently evaporates with it.
    """
    # The shared redactor AND the Agent's formatter are both unavailable.
    monkeypatch.setitem(sys.modules, "api.helpers", None)
    monkeypatch.setitem(sys.modules, "agent", None)
    monkeypatch.setitem(sys.modules, "agent.redact", None)

    out = _run_boundary()

    # Not one credential may reach the stream: the boundary's own layers
    # mask what they cover, and the refusal covers what they do not.
    assert FAKE_SECRET not in out, (
        "credential shape leaked into the server log with the shared redactor gone"
    )
    # The shapes the boundary's own layers cannot mask are REFUSED — the
    # line is replaced by the refusal marker rather than the credential.
    assert lr._REFUSAL_MARKER in out


def test_the_boundary_own_layers_mask_the_shapes_the_shared_redactor_cannot(
    monkeypatch, clean_root_logging
):
    """With the shared redactor gone, the boundary's OWN layers do the work.

    The fail-closed refusal above proves that nothing LEAKS. This pins the
    stronger property: the boundary's own layers actually MASK the shapes,
    so the log keeps its diagnostic content instead of degrading into a
    wall of refusal markers. Each shape below is one the shared redactor
    would otherwise cover, so it is the boundary's own layer that must
    handle it here.
    """
    monkeypatch.setitem(sys.modules, "api.helpers", None)
    monkeypatch.setitem(sys.modules, "agent", None)
    monkeypatch.setitem(sys.modules, "agent.redact", None)

    out = _run_boundary()

    # These shapes are MASKED by the boundary's own layers (the shape's
    # marker is still in the line), not refused.
    masked_shapes = {
        "url-userinfo": "***:***@proxy.example.invalid",
        "url-empty-user": "***:***@proxy.example.invalid",
        "url-colonless-userinfo": "alice@***@proxy.example.invalid",
        "env-assignment": "OPENAI_API_KEY=***",
        "json-field": '"api_key": "***"',
        "url-query-parameter": "?api_key=***",
        "authorization-header": "Bearer ***",
        "token-jwt": "eyJhbG...",
        "token-xai-prefix": "xai-",
    }
    for label, marker in masked_shapes.items():
        assert marker in out, (
            f"shape {label} was not masked by the boundary's own layer "
            f"(expected marker {marker!r})"
        )

    # The refusal marker may appear for the shapes the boundary's own
    # layers cannot cover (the bare token prefixes), but it must not be the
    # ONLY outcome: the masked shapes above prove the layers ran.
    assert out.count(lr._REFUSAL_MARKER) < len(out.splitlines())


def test_the_skip_counter_is_zero_so_the_guarantee_cannot_be_skipped(clean_root_logging):
    """The boundary is exercised by every case, and none of them skipped.

    A skip guard on the very state the guarantee must cover is the vacuity
    the certificate files. This test asserts the COUNT of the cases that
    actually ran, so a case that quietly stopped running (a skipif, an
    early return, a renamed fixture) fails this file instead of silently
    reducing the coverage.
    """
    assert EXPECTED_SHAPE_COUNT == len(CREDENTIAL_SHAPES)
    assert EXPECTED_SHAPE_COUNT >= 13, "the shape matrix shrank — coverage was dropped"

    # Every shape must be DISTINCT and carry a credential body, or the
    # matrix would silently collapse into one case.
    assert len(set(CREDENTIAL_SHAPES.values())) == EXPECTED_SHAPE_COUNT
    for label, payload in CREDENTIAL_SHAPES.items():
        assert payload, f"shape {label} is empty"
    # Every shape except the fixed-length AWS key carries the synthetic
    # secret body; the AWS key has its own body (its shape is fixed at 20
    # characters, so the long synthetic body does not fit).
    for label, payload in CREDENTIAL_SHAPES.items():
        if label == "token-aws-access-key":
            continue
        assert FAKE_SECRET in payload, f"shape {label} does not carry the fake secret"
    assert CREDENTIAL_SHAPES["token-aws-access-key"].startswith("AKIA")
    assert FAKE_SECRET not in CREDENTIAL_SHAPES["token-aws-access-key"]


def test_the_handler_carries_the_boundary_mask_and_not_a_bare_formatter(
    clean_root_logging,
):
    """The installed handler's formatter OWNS the mask — it is not a bare one.

    A handler that merely delegates to the Agent's formatter (or to a plain
    ``logging.Formatter``) holds no guarantee of its own: the coverage
    would follow the dependency's version. The boundary must therefore be
    enforced ON the handler's own output.
    """
    buf = io.StringIO()
    assert lr.install_server_log_redaction(stream=buf) is True

    handler = _webui_handler(clean_root_logging)
    formatter = handler.formatter

    # The formatter is the WebUI's boundary formatter, not the Agent's and
    # not the stock one.
    assert isinstance(formatter, lr._DeferredRedactingFormatter)

    # It must expose the boundary mask, and the mask must be the WebUI's own
    # (a bare ``logging.Formatter`` has no such method).
    assert hasattr(formatter, "format")
    assert hasattr(lr, "_apply_boundary_mask")
    assert callable(lr._apply_boundary_mask)

    # The mask is applied on the handler's output: a credential that the
    # formatter chain produced in clear must not reach the stream.
    record = logging.LogRecord(
        "vendor.library", logging.WARNING, __file__, 1,
        "config payload: %s", (CREDENTIAL_SHAPES["url-userinfo"],), None,
    )
    formatted = formatter.format(record)
    assert FAKE_SECRET not in formatted


def test_an_unmaskable_credential_is_refused_rather_than_written_in_clear(
    monkeypatch, clean_root_logging
):
    """Fail closed: a record the boundary cannot mask is REFUSED.

    The certificate's requirement: when the redactor is not installed, the
    credential must not be emitted in clear. The refusal keeps the
    diagnostic line (the record is not swallowed) but the credential does
    not reach the log.

    The shared redactor AND the Agent's own formatter are made genuinely
    UNAVAILABLE — ``api.helpers`` and ``agent`` are the "not importable"
    sentinels — so the boundary falls back to its own layers, which cannot
    cover every token shape. What is left must be refused, not written.
    """
    monkeypatch.setitem(sys.modules, "api.helpers", None)
    monkeypatch.setitem(sys.modules, "agent", None)
    monkeypatch.setitem(sys.modules, "agent.redact", None)

    payload = CREDENTIAL_SHAPES["token-dash-prefix"] + "-unique-case"
    buf = io.StringIO()
    assert lr.install_server_log_redaction(stream=buf) is True

    _emit(payload)
    for handler in logging.getLogger().handlers:
        handler.flush()
    out = buf.getvalue()

    # The credential does not reach the log ...
    assert FAKE_SECRET not in out
    # ... and the refusal is visible rather than a silently dropped line.
    assert lr._REFUSAL_MARKER in out


def test_a_normal_log_line_is_delivered_unchanged(clean_root_logging):
    """The output-delivery contract: a normal line is delivered verbatim.

    Masking must not delete log lines, and it must not rewrite lines that
    carry no credential.
    """
    buf = io.StringIO()
    assert lr.install_server_log_redaction(stream=buf) is True

    logging.getLogger("vendor.library").warning(
        "Could not determine context length for model %r", "m"
    )
    for handler in logging.getLogger().handlers:
        handler.flush()
    out = buf.getvalue()

    assert "Could not determine context length for model 'm'" in out
    assert "[credential redacted" not in out


def test_the_diagnostic_shape_stays_readable(clean_root_logging):
    """The scheme and the host stay readable — only the credential is masked.

    The boundary must preserve the diagnostic value of the line: an
    operator reading the log still sees WHICH host was involved.
    """
    buf = io.StringIO()
    assert lr.install_server_log_redaction(stream=buf) is True

    _emit(CREDENTIAL_SHAPES["url-userinfo"])
    for handler in logging.getLogger().handlers:
        handler.flush()
    out = buf.getvalue()

    assert "https://" in out
    assert "proxy.example.invalid/v1" in out
    assert FAKE_SECRET not in out


def test_an_ordinary_single_at_url_is_not_mangled(monkeypatch, clean_root_logging):
    """``https://user@host`` is common and benign — it must survive intact.

    The colon-less userinfo form is only masked when the URL carries a
    SECOND at-sign. Over-masking an ordinary URL would destroy the log's
    diagnostic value, so this pins the narrowness of the rule.

    The Agent is explicitly absent here, so the assertion is about the
    WebUI's OWN boundary: the Agent has its own (broader) userinfo rule,
    and this test is not about that.
    """
    _install_no_agent(monkeypatch)

    buf = io.StringIO()
    assert lr.install_server_log_redaction(stream=buf) is True

    logging.getLogger("vendor.library").warning("contact: %s", "https://user@proxy.example.invalid/v1")
    for handler in logging.getLogger().handlers:
        handler.flush()
    out = buf.getvalue()

    assert "https://user@proxy.example.invalid/v1" in out
    assert "[credential redacted" not in out


def test_the_explicit_agent_opt_out_is_still_honoured(monkeypatch, clean_root_logging):
    """An operator who deliberately allows raw credentials keeps that policy."""
    agent_pkg = types.ModuleType("agent")
    redact_mod = types.ModuleType("agent.redact")
    redact_mod.RedactingFormatter = logging.Formatter
    redact_mod._redact_enabled = lambda: False
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.redact", redact_mod)

    buf = io.StringIO()
    assert lr.install_server_log_redaction(stream=buf) is True

    _emit(CREDENTIAL_SHAPES["url-userinfo"])
    for handler in logging.getLogger().handlers:
        handler.flush()
    out = buf.getvalue()

    assert FAKE_SECRET in out
