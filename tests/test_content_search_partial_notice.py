"""Regression: a non-finite search wait budget must not disable the timeout.

``HERMES_WEBUI_SEARCH_WAIT_SECONDS=nan`` passes ``float()`` and slips past the
``value < 1`` bound, so ``CONTENT_SEARCH_WAIT_SECONDS`` became NaN. The legacy
content-search handler derives its deadline from that value, and a NaN deadline
never satisfies ``remaining <= 0`` — a search queued behind a stuck scan then
waits forever instead of returning the matches it already has.

These checks fail on the pre-change code: it returned the NaN/inf value as-is.
"""

from __future__ import annotations

import math

import api.routes as routes


def _wait(monkeypatch, raw):
    if raw is None:
        monkeypatch.delenv("HERMES_WEBUI_SEARCH_WAIT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("HERMES_WEBUI_SEARCH_WAIT_SECONDS", raw)
    return routes._content_search_wait_seconds()


def test_nan_falls_back_to_default(monkeypatch):
    value = _wait(monkeypatch, "nan")
    assert math.isfinite(value) and value == 20.0


def test_infinity_falls_back_to_default(monkeypatch):
    for raw in ("inf", "-inf", "+inf"):
        value = _wait(monkeypatch, raw)
        assert math.isfinite(value) and value == 20.0, raw


def test_unparsable_and_too_small_keep_the_default(monkeypatch):
    for raw in ("", "   ", "abc", "0", "-5", "0.5"):
        value = _wait(monkeypatch, raw)
        assert math.isfinite(value) and value == 20.0, raw


def test_valid_values_survive_and_stay_capped(monkeypatch):
    assert _wait(monkeypatch, "5") == 5.0
    assert _wait(monkeypatch, " 42.5 ") == 42.5
    assert _wait(monkeypatch, "9999") == 600.0


def test_module_constant_is_finite(monkeypatch):
    monkeypatch.setenv("HERMES_WEBUI_SEARCH_WAIT_SECONDS", "nan")
    assert math.isfinite(routes._content_search_wait_seconds())
    assert math.isfinite(routes.CONTENT_SEARCH_WAIT_SECONDS)
