"""Regression coverage for #8982: a raw-named custom provider with a non-string ``base_url``.

A ``providers.<key>`` record selected under its raw name (``model.provider: relay``, no
``custom:`` prefix) with a non-string ``base_url`` must give the context-length lookup no
key, through both real callers: GET ``/api/session`` hydration
(``_session_context_length_lookup_state`` then ``_resolve_context_length_for_session_model``)
and the model switch (``_invalidate_session_route_state_if_changed``). The lookup is replaced
by a recording stand-in, and nothing forces ``caller_key_only``: each caller decides it as
production does.

Master passed the malformed value on as the URL ``"123"`` and dropped the key, because that
URL was contacted and not owned. Reading the endpoint as "absent" must keep dropping the key,
not pair it with an empty URL. Absent, empty and valid endpoints are controls.
"""

import sys
import types

import pytest

import api.config as config
import api.routes as routes

_MODEL = "issue8982-raw-model"
_KEY = "sk-issue8982-raw-placeholder"
_GOOD_URL = "https://relay.example/v1"
_MALFORMED = [123, 1.5, ["https://relay.example/v1"]]


def _install_recorder(monkeypatch):
    calls = []
    mod = types.ModuleType("agent.model_metadata")

    def _fake(model, base_url="", *args, api_key=None, config_context_length=None, provider="",
              custom_providers=None, **kwargs):
        calls.append({"model": model, "base_url": base_url, "api_key": api_key, "provider": provider})
        return 128000

    mod.get_model_context_length = _fake
    if "agent" not in sys.modules:
        pkg = types.ModuleType("agent")
        pkg.__path__ = []
        monkeypatch.setitem(sys.modules, "agent", pkg)
    monkeypatch.setitem(sys.modules, "agent.model_metadata", mod)
    return calls


def _raw_cfg(record_url, *, absent=False):
    record = {"api_key": _KEY, "models": [_MODEL]}
    if not absent:
        record["base_url"] = record_url
    return {
        "model": {"default": _MODEL, "provider": "relay"},
        "providers": {"relay": record},
        "custom_providers": [],
    }


def _apply(monkeypatch, cfg):
    monkeypatch.setattr(config, "cfg", cfg)
    monkeypatch.setattr(config, "get_config", lambda *a, **k: cfg)


def _hydrate():
    """GET /api/session's two calls, in production order and with its caller_key_only rule."""
    model, provider, base_url, api_key = routes._session_context_length_lookup_state(_MODEL, "relay")
    routes._resolve_context_length_for_session_model(
        model,
        provider,
        base_url=base_url,
        api_key=api_key,
        caller_key_only=routes._session_context_lookup_uses_chat_route(provider),
    )


def _switch():
    """A model switch onto the raw-named record from another model."""
    session = types.SimpleNamespace(
        model="issue8982-previous-model",
        model_provider="relay",
        last_used_model=None,
        gateway_routing=None,
        gateway_routing_history=[],
        context_length=4096,
        threshold_tokens=1,
        last_prompt_tokens=1,
    )
    assert routes._invalidate_session_route_state_if_changed(session, model=_MODEL, provider="relay")


CALLERS = {"hydration": _hydrate, "model-switch": _switch}


@pytest.mark.parametrize("caller", sorted(CALLERS))
@pytest.mark.parametrize("malformed", _MALFORMED, ids=["int", "float", "list"])
def test_malformed_raw_record_gives_the_lookup_no_key(monkeypatch, caller, malformed):
    _apply(monkeypatch, _raw_cfg(malformed))
    calls = _install_recorder(monkeypatch)
    CALLERS[caller]()
    assert len(calls) == 1, calls  # the lookup ran, so the assertion below can't pass vacuously
    assert not calls[0]["api_key"], calls[0]


@pytest.mark.parametrize("caller", sorted(CALLERS))
@pytest.mark.parametrize("shape", ["absent", "empty"])
def test_absent_or_empty_endpoint_still_gives_no_key(monkeypatch, caller, shape):
    _apply(monkeypatch, _raw_cfg("", absent=shape == "absent"))
    calls = _install_recorder(monkeypatch)
    CALLERS[caller]()
    assert len(calls) == 1, calls
    assert not calls[0]["api_key"], calls[0]


@pytest.mark.parametrize("caller", sorted(CALLERS))
def test_valid_endpoint_keeps_its_own_key_and_url(monkeypatch, caller):
    _apply(monkeypatch, _raw_cfg(_GOOD_URL))
    calls = _install_recorder(monkeypatch)
    CALLERS[caller]()
    assert len(calls) == 1, calls
    assert (calls[0]["base_url"], calls[0]["api_key"]) == (_GOOD_URL, _KEY), calls[0]


@pytest.mark.parametrize("malformed", _MALFORMED, ids=["int", "float", "list"])
def test_key_selection_withholds_a_malformed_records_key_without_the_resolver(monkeypatch, malformed):
    """The selection step on its own, as a caller that skips the resolver reaches it: a record that
    declares an endpoint but has no usable string URL must not hand over its key."""
    _apply(monkeypatch, _raw_cfg(malformed))
    calls = _install_recorder(monkeypatch)
    routes._resolve_context_length_for_session_model(_MODEL, "relay", base_url="", api_key="")
    assert len(calls) == 1, calls
    assert not calls[0]["api_key"], calls[0]


@pytest.mark.parametrize("malformed", _MALFORMED, ids=["int", "float", "list"])
def test_resolver_reads_a_malformed_endpoint_as_absent(monkeypatch, malformed):
    """The resolver reads the record's endpoint through ``_custom_record_base_url()``: a malformed
    value is "no endpoint", so the raw name resolves to its ``custom:`` route with no URL (which the
    merge refuses) instead of raising ``AttributeError`` on ``.strip()`` and falling back to the raw
    spelling. Master raised here; this pins the fold's resolver half on its own."""
    _apply(monkeypatch, _raw_cfg(malformed))
    assert config.resolve_model_provider(_MODEL) == (_MODEL, "custom:relay", None)


# --- the slash-prefixed spelling of a legacy custom_providers row, and the other endpoint fields ---------------


def _slash_cfg(record_url, *, absent=False):
    """A legacy ``custom_providers[]`` row reached through a ``<name>/<model>`` id while another provider
    is active, the cross-provider route in ``resolve_model_provider``."""
    row = {"name": "gate-relay", "api_key": _KEY}
    if not absent:
        row["base_url"] = record_url
    return {"model": {"provider": "openai"}, "providers": {}, "custom_providers": [row]}


_SLASH_MODEL = "gate-relay/issue8982-unlisted"


def _slash_hydrate():
    model, provider, base_url, api_key = routes._session_context_length_lookup_state(_SLASH_MODEL, "gate-relay")
    routes._resolve_context_length_for_session_model(
        model, provider, base_url=base_url, api_key=api_key,
        caller_key_only=routes._session_context_lookup_uses_chat_route(provider),
    )


@pytest.mark.parametrize("malformed", _MALFORMED, ids=["int", "float", "list"])
def test_slash_route_to_a_malformed_legacy_row_gives_no_key(monkeypatch, malformed):
    _apply(monkeypatch, _slash_cfg(malformed))
    calls = _install_recorder(monkeypatch)
    _slash_hydrate()
    assert len(calls) == 1, calls
    assert not calls[0]["api_key"], calls[0]


@pytest.mark.parametrize("shape", ["absent", "valid"])
def test_slash_route_controls(monkeypatch, shape):
    _apply(monkeypatch, _slash_cfg(_GOOD_URL, absent=shape == "absent"))
    calls = _install_recorder(monkeypatch)
    _slash_hydrate()
    assert len(calls) == 1, calls
    if shape == "absent":
        assert not calls[0]["api_key"], calls[0]
    else:
        assert (calls[0]["base_url"], calls[0]["api_key"]) == (_GOOD_URL, _KEY), calls[0]


@pytest.mark.parametrize("field", ["api", "url"])
def test_key_selection_withholds_the_key_for_every_endpoint_field(monkeypatch, field):
    """The selection guard covers every endpoint spelling the Agent reads, not only ``base_url``."""
    cfg = {"model": {"default": _MODEL, "provider": "relay"},
           "providers": {"relay": {field: 123, "api_key": _KEY, "models": [_MODEL]}}, "custom_providers": []}
    _apply(monkeypatch, cfg)
    assert routes._context_length_config_api_key_and_owner("relay", cfg) == ("", frozenset())


# --- legacy custom_providers rows reached under their raw name, and ``custom:<name>`` sessions ----------------


def _legacy_cfg(record_url, *, absent=False, active="openai"):
    """A legacy ``custom_providers[]`` row that lists the model, while another provider is active."""
    row = {"name": "side", "api_key": _KEY, "model": _MODEL}
    if not absent:
        row["base_url"] = record_url
    return {"model": {"provider": active}, "providers": {}, "custom_providers": [row]}


def _hydrate_as(model, provider):
    model, provider, base_url, api_key = routes._session_context_length_lookup_state(model, provider)
    routes._resolve_context_length_for_session_model(
        model, provider, base_url=base_url, api_key=api_key,
        caller_key_only=routes._session_context_lookup_uses_chat_route(provider),
    )


def _switch_as(model, provider):
    session = types.SimpleNamespace(
        model="issue8982-previous-model", model_provider=provider, last_used_model=None,
        gateway_routing=None, gateway_routing_history=[], context_length=4096,
        threshold_tokens=1, last_prompt_tokens=1,
    )
    assert routes._invalidate_session_route_state_if_changed(session, model=model, provider=provider)


AS_CALLERS = {"hydration": _hydrate_as, "model-switch": _switch_as}
LEGACY_ROUTES = {
    "listed": (_MODEL, "side", "openai"),
    "slash-openai": ("side/issue8982-unlisted", "side", "openai"),
    "slash-openrouter": ("side/issue8982-unlisted", "side", "openrouter"),
}


@pytest.mark.parametrize("caller", sorted(AS_CALLERS))
@pytest.mark.parametrize("route", sorted(LEGACY_ROUTES))
@pytest.mark.parametrize("malformed", _MALFORMED, ids=["int", "float", "list"])
def test_malformed_legacy_row_under_its_raw_name_gives_no_key(monkeypatch, caller, route, malformed):
    model, provider, active = LEGACY_ROUTES[route]
    _apply(monkeypatch, _legacy_cfg(malformed, active=active))
    calls = _install_recorder(monkeypatch)
    AS_CALLERS[caller](model, provider)
    assert len(calls) == 1, calls
    assert not calls[0]["api_key"], calls[0]


# Master's lookup for well-formed legacy rows: (provider, URL, key sent). The fold must leave every row
# unchanged. Master already sends an endpoint-less row's own key with no URL on some routes; that is
# master's behaviour, not something the fold adds, and it stays as it was.
_LEGACY_CONTROLS = {
    ("absent", "listed", "hydration"): ("side", "", True),
    ("absent", "listed", "model-switch"): ("side", "", True),
    ("absent", "slash-openai", "hydration"): ("custom:side", "", False),
    ("absent", "slash-openai", "model-switch"): ("side", "", False),
    ("absent", "slash-openrouter", "hydration"): ("openrouter", "", False),
    ("absent", "slash-openrouter", "model-switch"): ("side", "", True),
    ("valid", "listed", "hydration"): ("side", _GOOD_URL, True),
    ("valid", "listed", "model-switch"): ("side", _GOOD_URL, True),
    ("valid", "slash-openai", "hydration"): ("custom:side", _GOOD_URL, True),
    ("valid", "slash-openai", "model-switch"): ("side", _GOOD_URL, True),
    ("valid", "slash-openrouter", "hydration"): ("openrouter", "", False),
    ("valid", "slash-openrouter", "model-switch"): ("side", _GOOD_URL, True),
}


@pytest.mark.parametrize("shape, route, caller", sorted(_LEGACY_CONTROLS))
def test_well_formed_legacy_rows_look_up_exactly_as_master_did(monkeypatch, shape, route, caller):
    model, provider, active = LEGACY_ROUTES[route]
    _apply(monkeypatch, _legacy_cfg(_GOOD_URL, absent=shape == "absent", active=active))
    calls = _install_recorder(monkeypatch)
    AS_CALLERS[caller](model, provider)
    assert len(calls) == 1, calls
    got = (calls[0]["provider"], calls[0]["base_url"] or "", bool(calls[0]["api_key"]))
    assert got == _LEGACY_CONTROLS[(shape, route, caller)], calls[0]
    if got[2]:
        assert calls[0]["api_key"] == _KEY, calls[0]


def _custom_cfg(kind, record_url):
    if kind == "providers":
        return {"model": {"provider": "openai"},
                "providers": {"relay": {"base_url": record_url, "api_key": _KEY, "models": [_MODEL]}},
                "custom_providers": []}
    return {"model": {"provider": "openai"}, "providers": {},
            "custom_providers": [{"name": "relay", "base_url": record_url, "api_key": _KEY, "model": _MODEL}]}


@pytest.mark.parametrize("caller", sorted(AS_CALLERS))
@pytest.mark.parametrize("kind", ["providers", "legacy"])
@pytest.mark.parametrize("malformed", _MALFORMED, ids=["int", "float", "list"])
def test_custom_session_on_a_malformed_record_gets_no_url_and_no_key(monkeypatch, caller, kind, malformed):
    """A ``custom:<name>`` session reaches the resolver's ``@custom:`` hint path, which must read the
    record's endpoint as absent too, not stringify it into a URL."""
    _apply(monkeypatch, _custom_cfg(kind, malformed))
    calls = _install_recorder(monkeypatch)
    AS_CALLERS[caller](_MODEL, "custom:relay")
    assert len(calls) == 1, calls
    assert (calls[0]["base_url"] or "", bool(calls[0]["api_key"])) == ("", False), calls[0]


@pytest.mark.parametrize("malformed", _MALFORMED, ids=["int", "float", "list"])
def test_custom_hint_resolves_a_malformed_legacy_row_without_an_endpoint(monkeypatch, malformed):
    _apply(monkeypatch, _custom_cfg("legacy", malformed))
    assert config.resolve_model_provider(f"@custom:relay:{_MODEL}") == (_MODEL, "custom:relay", None)
