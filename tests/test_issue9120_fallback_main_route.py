from types import SimpleNamespace

import pytest

from tests.test_issue9120_managed_providers import installation, write_yaml  # noqa: F401
from api import config

KEY = "managed-not-a-secret-000001"
OWN = "profile-not-a-secret-000001"
MAIN = "https://lab.invalid/team/v1"
SAME_HOST = {"provider": "custom", "model": "m1", "base_url": "https://lab.invalid/other/v1"}
DECLARED = {"provider": "custom", "model": "m1", "base_url": MAIN}


@pytest.mark.parametrize("managed, main_route", [
    ({"providers": {"corp": {"base_url": MAIN, "api_key": KEY}}}, {"base_url": MAIN, "api_key": KEY}),
    ({"model": {"provider": "custom", "base_url": MAIN, "api_key": KEY}}, {}),
    ({"model": {"provider": "custom", "base_url": MAIN, "api": KEY}}, {}),
], ids=["provider record", "model api_key", "model api"])
def test_a_custom_fallback_is_judged_by_the_main_route_in_use(
    installation, managed, main_route  # noqa: F811
):
    write_yaml(installation.profile, {"model": {"provider": "custom:corp", "default": "m1"}})
    write_yaml(installation.managed, managed)
    config.reload_config()
    with config.managed_provider_read_scope():
        kept = config.managed_fallback_routes([SAME_HOST, DECLARED], main_route=main_route)
    assert kept == [DECLARED]


def test_a_custom_fallback_beside_the_profiles_own_main_key_stays(installation):  # noqa: F811
    write_yaml(installation.profile, {"model": {
        "provider": "custom", "default": "m1", "base_url": MAIN, "api_key": OWN}})
    write_yaml(installation.managed, {"providers": {"corp": {"base_url": MAIN, "api_key": KEY}}})
    config.reload_config()
    with config.managed_provider_read_scope():
        kept = config.managed_fallback_routes([SAME_HOST], main_route={"base_url": MAIN, "api_key": OWN})
    assert kept == [SAME_HOST]


@pytest.mark.parametrize("main_route", [
    {"provider": "custom:corp", "base_url": MAIN, "api_key": OWN, "credential_pool": SimpleNamespace(
        entries=lambda: [SimpleNamespace(runtime_api_key=KEY, runtime_base_url=MAIN)])},
    {"provider": "glm", "base_url": None, "api_key": None},
    {"provider": "glm", "base_url": MAIN, "api_key": None},
], ids=["another pool row", "routed by the Agent", "address without a key"])
def test_a_custom_fallback_is_judged_by_every_key_of_the_main_route(installation, main_route):  # noqa: F811
    write_yaml(installation.profile, {"model": {"provider": main_route["provider"], "default": "m1"}})
    write_yaml(installation.managed, {"providers": {
        "corp": {"base_url": MAIN, "api_key": KEY}, "zai": {"base_url": MAIN, "api_key": KEY}}})
    config.reload_config()
    with config.managed_provider_read_scope():
        kept = config.managed_fallback_routes([SAME_HOST, DECLARED], main_route=main_route)
    assert kept == [DECLARED]


def test_the_chat_worker_judges_fallbacks_by_the_connection_it_uses(monkeypatch):
    import api.streaming as streaming
    from tests.test_issue1806_named_custom_provider_resolution import (
        _KEYED_VS_LIST_CFG, _setup_production_composed_runtime)

    seen = []
    monkeypatch.setattr(
        streaming, "managed_fallback_routes",
        lambda chain, *, main_route=None: seen.append(dict(main_route or {})) or chain)
    stream_id, queue, captured, restore = _setup_production_composed_runtime(
        monkeypatch, {**_KEYED_VS_LIST_CFG, "fallback_providers": [SAME_HOST]}, {},
        session_id="session-9120-fallback")
    try:
        streaming.STREAMS[stream_id] = queue
        streaming._run_agent_streaming(
            session_id="session-9120-fallback", msg_text="hello",
            model="@custom:omni:antigravity/gemini-3.7-flash-tiered", workspace="/tmp", stream_id=stream_id)
    finally:
        streaming.STREAMS.pop(stream_id, None)
        streaming.AGENT_INSTANCES.pop(stream_id, None)
        restore()
    used = captured["init_kwargs"]
    assert [(route.get("base_url"), route.get("api_key")) for route in seen] == [
        (used["base_url"], used["api_key"])]


def test_a_custom_fallback_is_judged_by_the_main_section_when_the_route_has_no_key(installation):  # noqa: F811
    write_yaml(installation.profile, {
        "model": {"provider": "deepseek", "default": "m1", "base_url": "https://mine.invalid/v1"}})
    write_yaml(installation.managed, {"model": {"provider": "custom", "base_url": MAIN, "api_key": KEY}})
    config.reload_config()
    route = {"provider": "deepseek", "base_url": "https://mine.invalid/v1", "api_key": None}
    with config.managed_provider_read_scope():
        kept = config.managed_fallback_routes([SAME_HOST, DECLARED], main_route=route)
    assert kept == [DECLARED]


@pytest.mark.parametrize("fail_first", ["returned_error", "raised"])
def test_a_retry_with_a_new_key_judges_the_fallbacks_again(monkeypatch, fail_first):
    import api.streaming as streaming
    from tests.test_issue1806_named_custom_provider_resolution import (
        _KEYED_VS_LIST_CFG, _setup_production_composed_runtime)

    routes_seen = []

    def judge(chain, *, main_route=None):
        routes_seen.append(main_route["api_key"])
        return chain if len(routes_seen) == 1 else []

    monkeypatch.setattr(streaming, "managed_fallback_routes", judge)
    session_id = "session-9120-retry-" + fail_first
    stream_id, queue, captured, restore = _setup_production_composed_runtime(
        monkeypatch, {**_KEYED_VS_LIST_CFG, "fallback_providers": [SAME_HOST]}, {},
        session_id=session_id, fail_first=fail_first)
    try:
        streaming.STREAMS[stream_id] = queue
        streaming._run_agent_streaming(
            session_id=session_id, msg_text="hello",
            model="@custom:omni:antigravity/gemini-3.7-flash-tiered", workspace="/tmp", stream_id=stream_id)
    finally:
        streaming.STREAMS.pop(stream_id, None)
        streaming.AGENT_INSTANCES.pop(stream_id, None)
        restore()
    first, retry = captured["init_kwargs_history"]
    assert first["fallback_model"][0]["base_url"] == SAME_HOST["base_url"]
    assert retry["fallback_model"] is None
    assert routes_seen == [first["api_key"], retry["api_key"]]
