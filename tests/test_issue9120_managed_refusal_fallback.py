"""#9120: a custom provider no profile record owns uses the Agent's managed-scope record.

The Agent merges its managed scope (``HERMES_MANAGED_DIR`` / ``/etc/hermes``) over
the profile's config.yaml and strips the managed leaves from the profile file when
it saves, so a provider pinned there is invisible to WebUI. Only a named
``custom:<slug>`` that no profile record owns takes its address AND its key from
the managed record; a model picked under such a provider always goes to it. A
``model:`` section picks a provider and owns none. The catalog only adds providers.

"Master" below is the same code with the fallback switched off
(``_managed_provider_route`` returning None), computed in the same test: a setup
with its own record must give the identical (model, base_url, api_key) and
catalog either way, and the fallback must not even be consulted for it.
"""

from __future__ import annotations

import http.server
import json
import socket
import sys
import threading
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
import yaml

from api import config, models, profiles, routes

MANAGED_KEY = "sk-test-managed"
PROFILE_KEY = "sk-test-profile"
URL = "https://managed.invalid/v1"
PROFILE_URL = "https://profile.invalid/v1"
PID = "custom:litellm"
_ENV_NAMES = (
    "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "OPENROUTER_API_KEY",
    "LITELLM_API_KEY", "CORP_KEY", "CUSTOM_LITELLM_API_KEY", "CUSTOM_CORP_API_KEY",
    "MISTRAL_API_KEY", "TOGETHER_API_KEY", "CEREBRAS_API_KEY", "MANAGED_URL",
)
ISSUE_RECORD = {"api": URL, "key_env": "LITELLM_API_KEY", "models": ["m1", "m2"]}
MANAGED_ENV = "LITELLM_API_KEY=sk-test-managed\n"


def write_yaml(path, data):
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def _invalidate_managed_cache():
    managed_scope = sys.modules.get("hermes_cli.managed_scope")
    if managed_scope is not None and hasattr(managed_scope, "invalidate_managed_cache"):
        managed_scope.invalidate_managed_cache()


@pytest.fixture
def setup(monkeypatch, tmp_path):
    """An isolated root profile plus an (initially empty) managed directory."""
    home = tmp_path / "home"
    managed = tmp_path / "managed"
    work = tmp_path / "work"
    for path in (home, managed, work):
        path.mkdir()
    for name in _ENV_NAMES:
        # setenv first so the undo is recorded even when the runner has no value:
        # a loader that writes the variable later must not leak it into other tests.
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BASE_HOME", str(home))
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(home / "config.yaml"))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", home)
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(home))
    monkeypatch.setattr("api.paths.STARTUP_ENV", {})
    monkeypatch.setattr(config, "_models_cache_path", tmp_path / "models_cache.json")
    monkeypatch.setattr(config, "_LIVE_REBUILD_BUDGET_SECONDS", 0)
    monkeypatch.setattr(routes, "j", lambda h, data, status=200: (status, data))
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda *_a, **_kw: work)
    monkeypatch.setattr(routes, "_resolve_cli_toolsets", lambda: [])
    monkeypatch.setattr(routes, "_agent_runtime_barrier_response", lambda **kw: None)
    monkeypatch.setattr("api.state_sync.sync_session_cwd_background", lambda *a: None)

    def apply(profile=None, managed_config=None, managed_env=None, profile_env=None, auth=None,
              process_env=None):
        for name, value in (process_env or {}).items():
            monkeypatch.setenv(name, value)
        if profile is not None:
            write_yaml(home / "config.yaml", profile)
        if profile_env is not None:
            (home / ".env").write_text(profile_env, encoding="utf-8")
        if auth is not None:
            (home / "auth.json").write_text(json.dumps(auth), encoding="utf-8")
        if managed_config is not None:
            write_yaml(managed / "config.yaml", managed_config)
        if managed_env is not None:
            (managed / ".env").write_text(managed_env, encoding="utf-8")
        _invalidate_managed_cache()
        config.reload_config()
        config.invalidate_models_cache()

    _invalidate_managed_cache()
    yield SimpleNamespace(home=home, managed=managed, work=work, apply=apply)
    _invalidate_managed_cache()
    config.invalidate_models_cache()


@pytest.fixture
def installation(setup):
    pytest.importorskip("hermes_cli.managed_scope", reason="requires the Agent's managed scope")
    return setup


def chat(monkeypatch, work, model, provider):
    """POST /api/chat for one fresh session; returns (status, type, [(model, url, key)])."""
    session = models.Session(workspace=str(work), model=model, model_provider=provider)
    monkeypatch.setattr(routes, "get_session", lambda sid: session)
    monkeypatch.setattr(session, "save", lambda **kw: None)
    built = []

    class LocalAgent:
        def __init__(self, **kwargs):
            built.append((kwargs.get("model"), kwargs.get("base_url"), kwargs.get("api_key")))

        def run_conversation(self, **kw):
            return {
                "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}],
                "final_response": "ok",
                "completed": True,
            }

    monkeypatch.setattr(routes, "require_ai_agent_class", lambda: LocalAgent)
    status, result = routes._handle_chat_sync(
        SimpleNamespace(headers={}), {"session_id": session.session_id, "message": "hi"}
    )
    assert MANAGED_KEY not in repr(result) and PROFILE_KEY not in repr(result)
    return status, result.get("type"), built


def catalog():
    config.invalidate_models_cache()
    status, data = routes.handle_get(SimpleNamespace(headers={}), urlparse("/api/models"))
    assert status == 200
    assert MANAGED_KEY not in repr(data)
    return data["groups"]


def ids_for(groups, pid):
    """Model ids listed for ``pid``, with any ``@pid:`` prefix removed."""
    return [
        str(m["id"]).removeprefix(f"@{pid}:")
        for g in groups if g.get("provider_id") == pid
        for m in g.get("models", []) + g.get("extra_models", [])
    ]


class Spy:
    def __init__(self, monkeypatch):
        self.calls = []
        real = config._managed_provider_route
        monkeypatch.setattr(
            config, "_managed_provider_route",
            lambda pid, *a, **kw: self.calls.append(pid) or real(pid, *a, **kw),
        )


def as_master(monkeypatch, fn):
    """``fn()`` with the fallback switched off: master's behaviour."""
    with monkeypatch.context() as patch:
        patch.setattr(config, "_managed_provider_route", lambda *a, **kw: None)
        return fn()


# ── the #9120 reproduction ────────────────────────────────────────────────────


def test_managed_only_provider_routes_with_the_managed_record_and_is_listed(installation, monkeypatch):
    installation.apply(
        profile={"model": {"provider": PID, "default": "m1"}},
        managed_config={"providers": {"litellm": ISSUE_RECORD}},
        managed_env=MANAGED_ENV,
    )
    send = lambda: chat(monkeypatch, installation.work, "m1", PID)  # noqa: E731

    assert as_master(monkeypatch, send) == (400, "custom_provider_unroutable", [])
    master_groups = as_master(monkeypatch, catalog)
    assert "m2" not in ids_for(master_groups, PID)

    assert send() == (200, None, [("m1", URL, MANAGED_KEY)])
    groups = catalog()
    assert {"m1", "m2"} <= set(ids_for(groups, PID))
    assert groups[:len(master_groups)] == master_groups  # master's rows untouched, ours appended


def test_after_the_agent_saves_the_profile_the_route_survives(installation, monkeypatch):
    """The issue's steps: same block in both files, then the Agent's own save_config()."""
    block = {"providers": {"litellm": {"api": URL, "key_env": "LITELLM_API_KEY"}}}
    installation.apply(
        profile={"model": {"provider": PID, "default": "m1"}, **block},
        managed_config=block,
        managed_env=MANAGED_ENV,
    )
    send = lambda: chat(monkeypatch, installation.work, "m1", PID)  # noqa: E731
    assert send() == as_master(monkeypatch, send)  # the profile still owns it: master's route

    from hermes_cli import config as agent_config

    assert agent_config.get_config_path() == installation.home / "config.yaml"
    agent_config.save_config(agent_config.load_config())
    saved = yaml.safe_load((installation.home / "config.yaml").read_text()) or {}
    assert not ((saved.get("providers") or {}).get("litellm") or {}).get("api")
    config.reload_config()

    assert as_master(monkeypatch, send) == (400, "custom_provider_unroutable", [])
    assert send() == (200, None, [("m1", URL, MANAGED_KEY)])


def test_the_streaming_worker_routes_the_managed_record_and_not_the_ambient_runtime(
    installation, monkeypatch
):
    import api.streaming as streaming
    import hermes_cli.config_backend  # noqa: F401  (the harness swaps in a fake hermes_cli)
    from hermes_cli.managed_scope import load_managed_config, load_managed_env
    from tests.test_issue1806_named_custom_provider_resolution import (
        _setup_production_composed_runtime,
    )

    installation.apply(
        managed_config={"providers": {"litellm": ISSUE_RECORD}}, managed_env=MANAGED_ENV,
    )
    assert load_managed_config() and load_managed_env()
    ambient = {
        "provider": "custom", "base_url": "https://ambient.invalid/v1", "api_key": "sk-test-ambient",
        "api_mode": "anthropic_messages", "credential_pool": object(),
    }

    def run(session_id):
        stream_id, queue, captured, restore = _setup_production_composed_runtime(
            monkeypatch, {"model": {"provider": PID, "default": "m1"}}, ambient, session_id=session_id,
        )
        try:
            streaming.STREAMS[stream_id] = queue
            streaming._run_agent_streaming(
                session_id=session_id, msg_text="hi", model=f"@{PID}:m1",
                workspace=str(installation.work), stream_id=stream_id,
            )
        finally:
            streaming.STREAMS.pop(stream_id, None)
            streaming.AGENT_INSTANCES.pop(stream_id, None)
            restore()
        return captured

    assert "init_kwargs" not in as_master(monkeypatch, lambda: run("s9120-master"))
    built = run("s9120-fixed")["init_kwargs"]
    assert (built["model"], built["base_url"], built["api_key"]) == ("m1", URL, MANAGED_KEY)
    assert built["credential_pool"] is None and built["api_mode"] is None


# ── setups master routes stay byte-identical ─────────────────────────────────


OTHER_URL = "https://other.invalid/v1"

MASTER_SETUPS = {
    "profile custom_providers row": dict(
        profile={"model": {"provider": "custom:corp", "default": "m1"},
                 "custom_providers": [{"name": "corp", "base_url": PROFILE_URL, "api_key": PROFILE_KEY,
                                       "models": ["m1"]}]},
        managed_config={"providers": {"corp": {"base_url": URL, "api_key": MANAGED_KEY, "models": ["m1"]}}},
        send=("m1", "custom:corp"),
    ),
    "provider in both the profile and the managed scope": dict(
        profile={"model": {"provider": PID, "default": "m1"},
                 "providers": {"litellm": {"api": PROFILE_URL, "key_env": "LITELLM_API_KEY", "models": ["m1"]}}},
        profile_env="LITELLM_API_KEY=sk-test-profile\n",
        process_env={"LITELLM_API_KEY": PROFILE_KEY},
        managed_config={"providers": {"litellm": ISSUE_RECORD}},
        managed_env=MANAGED_ENV,
        send=("m1", PID),
    ),
    "bare name with the model listed by another provider": dict(
        profile={"model": {"provider": "corp", "default": "m1"},
                 "providers": {"other": {"base_url": OTHER_URL, "api_key": "sk-test-other", "models": ["m1"]}}},
        managed_config={"providers": {"corp": {"base_url": URL, "api_key": MANAGED_KEY, "models": ["m1"]}}},
        send=("m1", "corp"),
        # The catalog may ADD the managed record as its own custom:corp group.
        extra_groups=["custom:corp"],
    ),
    "/v1 spellings": dict(
        profile={"model": {"provider": "custom:corp", "default": "m1"},
                 "providers": {"corp": {"base_url": "https://same.invalid/v1/", "api_key": PROFILE_KEY,
                                        "models": ["m1"]}}},
        managed_config={"providers": {"corp": {"base_url": "https://same.invalid", "api_key": MANAGED_KEY,
                                               "models": ["m1"]}}},
        send=("m1", "custom:corp"),
    ),
    "key_env set in both .env files": dict(
        profile={"model": {"provider": "custom:corp", "default": "m1"},
                 "providers": {"corp": {"base_url": PROFILE_URL, "key_env": "CORP_KEY", "models": ["m1"]}}},
        profile_env="CORP_KEY=sk-test-profile\n",
        process_env={"CORP_KEY": PROFILE_KEY},
        managed_config={"providers": {"corp": {"base_url": URL, "key_env": "CORP_KEY", "models": ["m1"]}}},
        managed_env="CORP_KEY=sk-test-managed\n",
        send=("m1", "custom:corp"),
    ),
    "profile switched the provider off": dict(
        profile={"model": {"provider": "custom:corp", "default": "m1"},
                 "providers": {"corp": {"base_url": PROFILE_URL, "api_key": PROFILE_KEY, "enabled": False}}},
        managed_config={"providers": {"corp": {"base_url": URL, "api_key": MANAGED_KEY, "models": ["m1"]}}},
        send=("m1", "custom:corp"),
        refused=True,
    ),
}


@pytest.mark.parametrize("name", list(MASTER_SETUPS))
def test_a_setup_master_routes_is_unchanged(installation, monkeypatch, name):
    setup = dict(MASTER_SETUPS[name])
    model, provider = setup.pop("send")
    extra_groups = setup.pop("extra_groups", [])
    refused = setup.pop("refused", False)
    installation.apply(**setup)
    send = lambda: chat(monkeypatch, installation.work, model, provider)  # noqa: E731

    master_chat = as_master(monkeypatch, send)
    master_groups = as_master(monkeypatch, catalog)
    spy = Spy(monkeypatch)
    assert send() == master_chat
    groups = catalog()
    assert groups[:len(master_groups)] == master_groups
    assert [g["provider_id"] for g in groups[len(master_groups):]] == extra_groups
    if refused:
        assert master_chat == (400, "custom_provider_unroutable", [])
    else:
        assert master_chat[0] == 200 and master_chat[2]  # master really routes this setup
        assert provider not in spy.calls  # its route never consults the fallback
        # Never the other provider's address, and a managed key only with its own address
        # (master's bare-name route reaches the managed record through the Agent itself).
        assert all(url != OTHER_URL and (key != MANAGED_KEY or url == URL) for _m, url, key in master_chat[2])


def test_pooled_key_rotation_is_unchanged(installation, monkeypatch):
    url = "https://pool.invalid/v1"
    rows = [
        {"id": f"row{tag}", "label": tag, "auth_type": "api_key", "priority": index,
         "source": "manual", "access_token": f"sk-test-pool-{tag}", "base_url": url}
        for index, tag in enumerate("ab")
    ]
    auth = {"version": 1, "providers": {}, "credential_pool": {"custom:corp": rows}}
    installation.apply(
        profile={"model": {"provider": "custom:corp", "default": "m1"},
                 "custom_providers": [{"name": "corp", "base_url": url, "model": "m1"}],
                 "credential_pool_strategies": {"custom:corp": "round_robin"}},
        managed_config={"providers": {"corp": {"base_url": URL, "api_key": MANAGED_KEY}}},
    )

    def four_turns():
        installation.apply(auth=auth)
        return [chat(monkeypatch, installation.work, "m1", "custom:corp")[2][0][2] for _ in range(4)]

    master = as_master(monkeypatch, four_turns)
    assert set(master) == {"sk-test-pool-a", "sk-test-pool-b"}  # the pool really rotates
    spy = Spy(monkeypatch)
    assert four_turns() == master
    assert "custom:corp" not in spy.calls


# ── a managed key only ever goes to its own record's address ─────────────────


@pytest.mark.parametrize("managed_config, managed_env, profile_env", [
    ({"providers": {"litellm": {"api_key": MANAGED_KEY}}}, "", ""),
    ({"providers": {"litellm": {"api": "${MANAGED_URL}", "api_key": MANAGED_KEY}}}, "MANAGED_URL=" + URL + "\n", ""),
    ({"providers": {"litellm": {"api": URL, "key_env": "LITELLM_API_KEY"}}}, "", "LITELLM_API_KEY=sk-test-profile\n"),
    ({"providers": {"litellm": {"api": URL, "api_key": "${LITELLM_API_KEY}"}}}, "", "LITELLM_API_KEY=sk-test-profile\n"),
    ({"providers": {"litellm": {"api": URL, "api_key": "Bearer ${LITELLM_API_KEY}"}}}, "LITELLM_API_KEY=x\n", ""),
    ({"providers": {"litellm": {"api": URL, "key_cmd": "printf sk-test-managed"}}}, "", ""),
    ({"providers": {"litellm": {"api": URL, "credential_pool": "litellm"}}}, "", ""),
    ({"providers": {"litellm": {"api": URL, "acp_command": "managed-acp"}}}, "", ""),
    ({"providers": {"litellm": {"api": URL, "key_env": "LITELLM_API_KEY"}}}, "LITELLM_API_KEY=${CORP_KEY}\n", ""),
    ({"providers": {"litellm": {"api": URL, "api_key": MANAGED_KEY},
                    "LiteLLM": {"api": "https://twin.invalid/v1", "api_key": MANAGED_KEY}}}, "", ""),
], ids=["no address", "templated address", "key only in the profile .env",
        "template only in the profile .env", "partial template", "key_cmd", "credential pool",
        "acp transport", "templated managed value", "two records claim it"])
def test_no_fallback_without_a_managed_address_and_managed_key(
    installation, monkeypatch, managed_config, managed_env, profile_env
):
    installation.apply(
        profile={"model": {"provider": PID, "default": "m1"}},
        managed_config=managed_config, managed_env=managed_env, profile_env=profile_env,
        process_env={"LITELLM_API_KEY": PROFILE_KEY, "CORP_KEY": PROFILE_KEY},  # never borrowed either
    )
    send = lambda: chat(monkeypatch, installation.work, "m1", PID)  # noqa: E731
    master_groups = as_master(monkeypatch, catalog)
    assert send() == as_master(monkeypatch, send) == (400, "custom_provider_unroutable", [])
    assert catalog() == master_groups


@pytest.mark.parametrize("name", ["mistral", "together", "cerebras", "copilot"])
def test_a_managed_key_needs_its_own_address(installation, monkeypatch, name):
    """A key-only record (the official address implied) never sends the key anywhere."""
    pid = f"custom:{name}"
    installation.apply(
        profile={"model": {"provider": pid, "default": "m1"}},
        managed_config={"providers": {name: {"api_key": MANAGED_KEY}}},
    )
    send = lambda: chat(monkeypatch, installation.work, "m1", pid)  # noqa: E731
    assert send() == as_master(monkeypatch, send)
    assert send()[0] == 400
    if name != "copilot":  # copilot is a built-in WebUI provider, not a custom name
        installation.apply(managed_config={"providers": {name: {"base_url": URL, "api_key": MANAGED_KEY}}})
        assert send() == (200, None, [("m1", URL, MANAGED_KEY)])


@pytest.mark.parametrize("record, expected_key", [
    ({"api": URL, "api_key": MANAGED_KEY}, MANAGED_KEY),
    ({"url": URL, "api_key": "${env:LITELLM_API_KEY}"}, MANAGED_KEY),
    ({"base_url": URL, "api_key_env": "LITELLM_API_KEY"}, MANAGED_KEY),
    ({"api": URL, "api_key": "${CORP_KEY}", "key_env": "LITELLM_API_KEY"}, MANAGED_KEY),
    ({"api": URL}, config.KEYLESS_CUSTOM_API_KEY),
], ids=["literal", "env template", "api_key_env", "key_env after an unset template", "keyless"])
def test_the_key_comes_from_the_managed_record_or_the_managed_env(installation, monkeypatch, record, expected_key):
    installation.apply(
        profile={"model": {"provider": PID, "default": "m1"}},
        profile_env="LITELLM_API_KEY=sk-test-profile\n",
        process_env={"LITELLM_API_KEY": PROFILE_KEY},
        managed_config={"providers": {"litellm": record}},
        managed_env=MANAGED_ENV,
    )
    assert chat(monkeypatch, installation.work, "m1", PID) == (200, None, [("m1", URL, expected_key)])
    custom = config._custom_provider_runtime_bundle_with_provenance(PID, None, None)[1]
    assert custom["keyless"] is (expected_key == config.KEYLESS_CUSTOM_API_KEY)


def test_a_managed_custom_providers_row_supplies_the_whole_connection(installation):
    row = {"name": "litellm", "base_url": URL, "api_key": MANAGED_KEY, "api_mode": "codex_responses"}
    installation.apply(
        profile={"model": {"provider": PID, "default": "m1"}}, managed_config={"custom_providers": [row]},
    )
    bundle = config._custom_provider_runtime_bundle_with_provenance(PID, None, None)[0]
    assert {k: bundle[k] for k in ("base_url", "api_key", "api_mode")} == {
        k: row[k] for k in ("base_url", "api_key", "api_mode")
    }


def test_the_fallback_ignores_the_ambient_runtime_connection(installation):
    installation.apply(managed_config={"providers": {"litellm": {"api": URL, "api_key": MANAGED_KEY}}})
    ambient = {
        "provider": "custom", "base_url": "https://ambient.invalid", "api_key": "sk-test-ambient",
        "api_mode": "anthropic_messages", "credential_pool": object(), "acp_command": "x",
    }
    bundle = config.merge_custom_provider_runtime_bundle(
        PID, ambient["api_key"], ambient["base_url"], ambient, lookup_provider=PID,
    )
    assert bundle == {
        "provider": "custom", "base_url": URL, "api_key": MANAGED_KEY, "api_mode": None,
        "acp_command": None, "acp_args": None, "credential_pool": None, "route_error": None,
    }


# ── catalog ──────────────────────────────────────────────────────────────────


def test_the_catalog_only_adds_groups(installation, monkeypatch):
    installation.apply(
        profile={"model": {"provider": "custom:corp", "default": "m1"},
                 "custom_providers": [{"name": "corp", "base_url": PROFILE_URL, "api_key": PROFILE_KEY,
                                       "models": ["m1", "shared"]}]},
        managed_config={"providers": {"litellm": {**ISSUE_RECORD, "models": ["shared", "m2"]},
                                      "corp": {"base_url": URL, "api_key": MANAGED_KEY, "models": ["x"]}}},
        managed_env=MANAGED_ENV,
    )
    master = as_master(monkeypatch, catalog)
    fixed = catalog()
    assert fixed[:len(master)] == master
    assert [g["provider_id"] for g in fixed[len(master):]] == [PID]
    assert ids_for(fixed, PID) == ["m2", "shared"]
    assert chat(monkeypatch, installation.work, f"@{PID}:m2", PID) == (200, None, [("m2", URL, MANAGED_KEY)])


@pytest.mark.parametrize("model", ["openai/gpt-4o", "vendor/model:free", "m2"])
def test_a_picked_model_goes_to_the_managed_provider_and_not_the_active_one(installation, monkeypatch, model):
    # What the browser sends: the picker's ``@custom:<slug>:`` prefix is removed first.
    installation.apply(
        profile={"model": {"provider": "deepseek", "default": "deepseek-chat", "base_url": PROFILE_URL}},
        managed_config={"providers": {"litellm": {**ISSUE_RECORD, "models": [model]}}},
        managed_env=MANAGED_ENV,
        profile_env="DEEPSEEK_API_KEY=sk-test-profile\n",
        process_env={"DEEPSEEK_API_KEY": PROFILE_KEY},
    )
    assert ids_for(catalog(), PID) == [model]
    assert chat(monkeypatch, installation.work, model, PID) == (200, None, [(model, URL, MANAGED_KEY)])


def test_the_active_managed_provider_lists_all_its_models(installation, monkeypatch):
    # With another provider set up, master lists the active one with its default model alone.
    installation.apply(
        profile={"model": {"provider": PID, "default": "m1"},
                 "custom_providers": [{"name": "corp", "base_url": PROFILE_URL, "api_key": PROFILE_KEY,
                                       "models": ["x"]}]},
        managed_config={"providers": {"litellm": ISSUE_RECORD}},
        managed_env=MANAGED_ENV,
    )
    assert ids_for(as_master(monkeypatch, catalog), PID) == ["m1"]
    groups = catalog()
    assert ids_for(groups, PID) == ["m1", "m2"]
    assert [g["provider_id"] for g in groups].count(PID) == 1


@pytest.mark.parametrize("model", ["shared", "m1", "other/x"])
def test_the_active_managed_provider_serves_a_model_another_provider_also_lists(installation, monkeypatch, model):
    installation.apply(
        profile={"model": {"provider": PID, "default": "m1"},
                 "providers": {"other": {"base_url": PROFILE_URL, "api_key": PROFILE_KEY,
                                         "models": ["shared", "m1", "x"]}}},
        managed_config={"providers": {"litellm": {**ISSUE_RECORD, "models": ["m1", "shared", "other/x"]}}},
        managed_env=MANAGED_ENV,
    )
    assert model in ids_for(catalog(), PID)
    assert chat(monkeypatch, installation.work, model, PID) == (200, None, [(model, URL, MANAGED_KEY)])


@pytest.mark.parametrize("left", [{"api_key": PROFILE_KEY}, {"api_mode": "chat_completions"}])
def test_a_managed_model_saved_as_the_default_keeps_working(installation, monkeypatch, left):
    # Saving a default keeps the previous provider's ``api_key`` and ``api_mode`` in ``model:``.
    installation.apply(
        profile={"model": {"provider": "custom", "default": "q", "base_url": PROFILE_URL, **left}},
        managed_config={"providers": {"litellm": ISSUE_RECORD}},
        managed_env=MANAGED_ENV,
    )
    config.set_hermes_default_model(f"@{PID}:m2", PID)
    saved = yaml.safe_load((installation.home / "config.yaml").read_text(encoding="utf-8"))["model"]
    assert saved == {"provider": PID, "default": "m2", **left}
    assert sorted(ids_for(catalog(), PID)) == ["m1", "m2"]
    assert chat(monkeypatch, installation.work, "m2", PID) == (200, None, [("m2", URL, MANAGED_KEY)])


OTHER_CONNECTION = {
    "address and key": {"model": {"base_url": PROFILE_URL, "api_key": PROFILE_KEY}},
    "address": {"model": {"base_url": PROFILE_URL}},
    "address that isn't text": {"model": {"base_url": 5}},
    "unnamed custom record": {"providers": {"custom": {"base_url": PROFILE_URL, "api_key": PROFILE_KEY}}},
}


@pytest.mark.parametrize("left", list(OTHER_CONNECTION))
def test_a_connection_left_in_the_model_section_doesnt_own_the_provider(installation, monkeypatch, left):
    profile = {**OTHER_CONNECTION[left], "model": {
        "provider": PID, "default": "m1", **OTHER_CONNECTION[left].get("model", {})}}
    installation.apply(
        profile=profile, managed_config={"providers": {"litellm": ISSUE_RECORD}}, managed_env=MANAGED_ENV,
    )
    for model in ("m1", "m2"):
        assert chat(monkeypatch, installation.work, model, PID) == (200, None, [(model, URL, MANAGED_KEY)])
    ambient = {"provider": "custom", "base_url": PROFILE_URL, "api_key": PROFILE_KEY}
    bundle, custom = config._custom_provider_runtime_bundle_with_provenance(PID, PROFILE_KEY, PROFILE_URL, ambient)
    assert (bundle["base_url"], bundle["api_key"]) == (URL, MANAGED_KEY)
    assert PROFILE_KEY not in repr((bundle, custom)) and PROFILE_URL not in repr((bundle, custom))
    if left != "address that isn't text":  # the model list can't be read then, as on master
        assert ids_for(catalog(), PID) == ["m1", "m2"]


@pytest.mark.parametrize("managed", [
    {"api": URL, "key_env": "CORP_KEY"},  # no value in the managed .env
    {"key_env": "LITELLM_API_KEY"},  # no address
    {"api": URL, "key_cmd": "false"},
    None,
], ids=["key without a value", "no address", "key_cmd", "no record of that name"])
@pytest.mark.parametrize("left", list(OTHER_CONNECTION))
def test_without_a_usable_managed_record_the_route_is_masters(installation, monkeypatch, left, managed):
    profile = {**OTHER_CONNECTION[left], "model": {
        "provider": PID, "default": "m1", **OTHER_CONNECTION[left].get("model", {})}}
    installation.apply(
        profile=profile, managed_config={"providers": {"litellm" if managed else "other": managed or ISSUE_RECORD}},
        managed_env=MANAGED_ENV,
    )
    send = lambda: chat(monkeypatch, installation.work, "m1", PID)  # noqa: E731
    result = send()
    assert result == as_master(monkeypatch, send)
    assert result[0] == (400 if left == "address that isn't text" else 200)


def test_a_new_profile_with_a_managed_default_doesnt_use_the_earlier_address(installation, monkeypatch):
    installation.apply(
        profile={"model": {"provider": "deepseek", "default": "deepseek-chat", "base_url": PROFILE_URL}},
        managed_config={"providers": {"litellm": ISSUE_RECORD}},
        managed_env=MANAGED_ENV,
    )
    profiles._write_model_defaults_to_config(installation.home, default_model="m2", model_provider=PID)
    installation.apply()
    for model in ("m1", "m2"):
        assert chat(monkeypatch, installation.work, model, PID) == (200, None, [(model, URL, MANAGED_KEY)])


OTHER = {"name": "corp", "base_url": PROFILE_URL, "api_key": PROFILE_KEY, "models": ["m1"]}


@pytest.mark.parametrize("profile, advanced", [
    ({"model": {"provider": "deepseek", "default": "d", "base_url": PROFILE_URL}}, None),
    ({"model": {"provider": "deepseek", "default": "d"}, "custom_providers": [OTHER]}, None),
    ({"model": {"provider": "deepseek", "default": "d"}, "custom_providers": [
        {**OTHER, "name": "Foo Bar"}, {**OTHER, "name": "foo-bar"}]}, None),
    ({"model": {"provider": "deepseek", "default": "d"}, "auxiliary": {"compression": {
        "provider": "custom:corp", "model": "x", "base_url": PROFILE_URL}}}, None),
    ({"model": {"provider": "deepseek", "default": "d"}}, {"base_url": PROFILE_URL, "timeout": "30"}),
], ids=["active provider", "other provider with the model", "two others with one name",
        "task's earlier provider", "options dialog"])
def test_an_auxiliary_task_saves_no_other_address_for_a_managed_provider(installation, profile, advanced):
    installation.apply(
        profile=profile, managed_config={"providers": {"litellm": ISSUE_RECORD}}, managed_env=MANAGED_ENV,
    )
    config.set_auxiliary_model("compression", PID, f"@{PID}:m1", advanced=advanced)
    saved = yaml.safe_load((installation.home / "config.yaml").read_text(encoding="utf-8"))["auxiliary"]["compression"]
    assert saved == {"provider": PID, "model": "m1", **({"timeout": 30} if advanced else {})}


@pytest.mark.parametrize("advanced, saved_url", [(None, PROFILE_URL), ({"base_url": OTHER_URL}, OTHER_URL)])
def test_an_auxiliary_task_keeps_the_address_of_a_profile_provider(installation, advanced, saved_url):
    installation.apply(
        profile={"model": {"provider": "deepseek", "default": "d"}, "custom_providers": [{**OTHER, "name": "litellm"}]},
        managed_config={"providers": {"litellm": ISSUE_RECORD}}, managed_env=MANAGED_ENV,
    )
    config.set_auxiliary_model("compression", PID, "m1", advanced=advanced)
    saved = yaml.safe_load((installation.home / "config.yaml").read_text(encoding="utf-8"))["auxiliary"]["compression"]
    assert saved["base_url"] == saved_url


def test_a_provider_the_given_config_switches_off_isnt_listed(installation):
    installation.apply(profile={}, managed_config={"providers": {"litellm": ISSUE_RECORD}}, managed_env=MANAGED_ENV)
    assert [pid for pid, _, _ in config._managed_only_providers({})] == [PID]
    assert list(config._managed_only_providers({"providers": {"litellm": {"enabled": False}}})) == []


def test_the_list_without_live_probes_has_the_managed_models_too(installation):
    # Shown while a slow rebuild finishes in the background.
    installation.apply(
        profile={"model": {"provider": "deepseek", "default": "deepseek-chat"}},
        managed_config={"providers": {"litellm": ISSUE_RECORD}},
        managed_env=MANAGED_ENV,
        profile_env="DEEPSEEK_API_KEY=sk-test-profile\n",
    )
    assert ids_for(config._static_models_catalog_without_live_probes()["groups"], PID) == ["m1", "m2"]


@pytest.mark.parametrize("active", [PID, "deepseek"])  # an already listed group, and a new one
def test_a_managed_list_keeps_labels_the_rest_of_a_long_list_and_a_failed_read(installation, active):
    names = [f"m{n}" for n in range(80)]
    installation.apply(
        profile={"model": {"provider": active, "default": "m0"},
                 "custom_providers": [{"name": "corp", "base_url": PROFILE_URL, "api_key": PROFILE_KEY,
                                       "models": ["x"]}]},
        managed_config={"providers": {"litellm": {
            "base_url": "http://127.0.0.1:9/v1", "key_env": "LITELLM_API_KEY", "models_discovered": True,
            "models": [{"id": name, "label": f"Model {name}"} for name in names]}}},
        managed_env=MANAGED_ENV,
    )
    groups = [g for g in catalog() if g["provider_id"] == PID]
    assert len(groups) == 1 and groups[0]["extra_models"] and groups[0]["models_endpoint_error"]
    assert sorted(ids_for(groups, PID)) == sorted(names)  # each once
    labels = {m["id"].removeprefix(f"@{PID}:"): m["label"] for m in groups[0]["models"] + groups[0]["extra_models"]}
    assert labels["m7"] == "Model m7"


def test_a_managed_file_edit_alone_refreshes_the_catalog(installation):
    installation.apply(
        profile={"model": {"provider": PID, "default": "m1"}},
        managed_config={"providers": {"litellm": ISSUE_RECORD}},
        managed_env=MANAGED_ENV,
    )
    assert "m2" in ids_for(catalog(), PID)
    write_yaml(installation.managed / "config.yaml",
               {"providers": {"litellm": {**ISSUE_RECORD, "models": ["m1", "replacement-model"]}}})
    # No WebUI reload or cache invalidation between the two requests.
    status, data = routes.handle_get(SimpleNamespace(headers={}), urlparse("/api/models"))
    assert "replacement-model" in ids_for(data["groups"], PID)


def test_a_managed_env_edit_alone_refreshes_the_catalog(installation):
    installation.apply(
        profile={"model": {"provider": PID, "default": "m1"}},
        managed_config={"providers": {"litellm": ISSUE_RECORD}},
        managed_env="",
    )
    assert "m2" not in ids_for(catalog(), PID)  # its key isn't there yet
    (installation.managed / ".env").write_text(MANAGED_ENV, encoding="utf-8")
    status, data = routes.handle_get(SimpleNamespace(headers={}), urlparse("/api/models"))
    assert "m2" in ids_for(data["groups"], PID)


def test_silent_managed_addresses_keep_the_profile_models_listed(installation, monkeypatch):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = json.dumps({"data": [{"id": "m1"}, {"id": "live"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    silent = [socket.create_server(("127.0.0.1", 0)) for _ in range(2)]  # accept, never answer
    try:
        monkeypatch.setattr(config, "_LIVE_REBUILD_BUDGET_SECONDS", 2.0)
        monkeypatch.setattr(config, "CUSTOM_MODELS_ENDPOINT_TIMEOUT_SECONDS", 2.0)
        installation.apply(
            profile={"model": {"provider": "custom:corp", "default": "m1"},
                     "custom_providers": [{"name": "corp", "api_key": PROFILE_KEY,
                                           "base_url": f"http://127.0.0.1:{server.server_address[1]}/v1"}]},
            managed_config={"providers": {
                f"gateway{n}": {"base_url": f"http://127.0.0.1:{s.getsockname()[1]}/v1", "api_key": MANAGED_KEY}
                for n, s in enumerate(silent)
            }},
        )
        assert sorted(ids_for(catalog(), "custom:corp")) == ["live", "m1"]
    finally:
        for s in silent:
            s.close()
        catalog()  # waits for the background retry, so it can't outlive this test
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("default, ids", [
    ({}, ["live-a", "live-b"]),
    ({"default_model": "own"}, ["live-a", "live-b", "own"]),  # a default model isn't a list
    ({"models": {"old": {}}, "models_discovered": True}, ["live-a", "live-b", "old"]),  # a saved live list
    ({"key_env": ""}, ["live-a", "live-b"]),  # no key: none is sent
])
def test_a_managed_provider_without_models_is_probed_at_its_own_address_with_its_own_key(
    installation, default, ids,
):
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append((self.path, self.headers.get("Authorization")))
            body = json.dumps({"data": [{"id": "live-a"}, {"id": "live-b"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        address = f"http://127.0.0.1:{server.server_address[1]}/v1"
        installation.apply(
            profile={"model": {"provider": "custom:corp", "default": "m1"},
                     "custom_providers": [{"name": "corp", "base_url": PROFILE_URL, "api_key": PROFILE_KEY,
                                           "models": ["m1"]}]},
            managed_config={"providers": {"litellm": {"api": address, "key_env": "LITELLM_API_KEY", **default}}},
            managed_env=MANAGED_ENV,
            profile_env="LITELLM_API_KEY=sk-test-profile\n",
            process_env={"LITELLM_API_KEY": PROFILE_KEY},
        )
        assert sorted(ids_for(catalog(), PID)) == sorted(ids)
    finally:
        server.shutdown()
        server.server_close()
    assert seen == [("/v1/models", None if "key_env" in default else f"Bearer {MANAGED_KEY}")]


# ── degrade cleanly ──────────────────────────────────────────────────────────


def test_without_the_managed_scope_module_master_behaviour_stands(setup, monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_cli.managed_scope", None)  # import fails
    setup.apply(
        profile={"model": {"provider": PID, "default": "m1"}},
        managed_config={"providers": {"litellm": ISSUE_RECORD}},
        managed_env=MANAGED_ENV,
    )
    assert config._managed_provider_route(PID) is None
    assert "managed" not in config._models_cache_source_fingerprint()
    bundle = config.merge_custom_provider_runtime_bundle(PID, None, None, {}, lookup_provider=PID)
    assert bundle["route_error"]["reason"] == config.CUSTOM_ROUTE_UNOWNED
    groups = []
    config._add_managed_provider_groups(groups, config.cfg, lambda *a: pytest.fail("probed"))
    assert groups == []


def test_without_a_managed_directory_nothing_changes(setup, monkeypatch):
    monkeypatch.delenv("HERMES_MANAGED_DIR")
    setup.apply(profile={"model": {"provider": PID, "default": "m1"}})
    assert config._managed_provider_route(PID) is None
    assert "managed" not in config._models_cache_source_fingerprint()
    assert chat(monkeypatch, setup.work, "m1", PID) == (400, "custom_provider_unroutable", [])
