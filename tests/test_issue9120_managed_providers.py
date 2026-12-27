"""Managed provider routing survives the Agent removing pinned leaves on save."""

import contextlib
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
import yaml

from api import config, models, profiles, routes


PID = "custom:example-relay"
MODEL = "fixture-model"
URL = "https://relay.invalid/v1"
PROVIDER = {"api": URL, "models": [MODEL], "key_env": "FIXTURE_RELAY_KEY"}
SELECTION = {"model": {"provider": PID, "default": MODEL}}


def write_yaml(path, data):
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


@pytest.fixture
def installation(monkeypatch, tmp_path):
    home = tmp_path / "home"
    managed = tmp_path / "managed"
    home.mkdir()
    managed.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BASE_HOME", str(home))
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(home / "config.yaml"))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    pytest.importorskip(
        "hermes_cli.managed_scope", reason="requires Agent managed-config support"
    )
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", home)
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(home))
    # The root profile's launch environment counts as its own values; the test
    # runner's own environment (e.g. a variable set to "True") must not.
    monkeypatch.setattr("api.paths.STARTUP_ENV", {})
    monkeypatch.setattr(config, "_models_cache_path", tmp_path / "models_cache.json")
    monkeypatch.setattr(config, "_LIVE_REBUILD_BUDGET_SECONDS", 0)
    monkeypatch.setattr(routes, "j", lambda h, data, status=200: (status, data))
    (home / ".env").write_text("FIXTURE_RELAY_KEY=fixture-only\n")
    monkeypatch.setenv("FIXTURE_RELAY_KEY", "fixture-only")
    providers = {"providers": {"example-relay": PROVIDER}}
    profile_path = home / "config.yaml"
    write_yaml(profile_path, {**SELECTION, **providers})
    write_yaml(managed / "config.yaml", providers)
    config.reload_config()
    config.invalidate_models_cache()
    yield SimpleNamespace(
        profile=profile_path, managed=managed / "config.yaml", home=home
    )
    config.invalidate_models_cache()


def catalog():
    status, data = routes.handle_get(
        SimpleNamespace(headers={}), urlparse("/api/models")
    )
    assert status == 200
    assert not any(
        secret in repr(data)
        for secret in ("fixture-only", "managed-fixture-only", "named-fixture-only")
    )
    groups = {}
    for group in data["groups"]:
        ids = groups.setdefault(group.get("provider_id"), [])
        ids.extend(
            model["id"] for model in group["models"] + group.get("extra_models", [])
        )
    return groups


def chat(monkeypatch, tmp_path, profile=None):
    session = models.Session(
        workspace=str(tmp_path), model="@" + PID + ":" + MODEL, model_provider=PID
    )
    session.profile = profile
    monkeypatch.setattr(routes, "get_session", lambda sid: session)
    monkeypatch.setattr(session, "save", lambda **kw: None)
    monkeypatch.setattr(
        routes, "resolve_trusted_workspace", lambda *_a, **_kw: tmp_path
    )
    monkeypatch.setattr(routes, "_resolve_cli_toolsets", lambda: [])
    monkeypatch.setattr(routes, "_agent_runtime_barrier_response", lambda **kw: None)
    monkeypatch.setattr("api.state_sync.sync_session_cwd_background", lambda *a: None)
    constructed = []

    class LocalAgent:
        def __init__(self, **kwargs):
            constructed.append((kwargs["model"], kwargs["base_url"], kwargs["api_key"]))

        def run_conversation(self, **kw):
            return {
                "messages": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "ok"},
                ],
                "final_response": "ok",
                "completed": True,
            }

    monkeypatch.setattr(routes, "require_ai_agent_class", lambda: LocalAgent)
    status, result = routes._handle_chat_sync(
        SimpleNamespace(headers={}), {"session_id": session.session_id, "message": "hi"}
    )
    assert not any(
        secret in repr(result)
        for secret in ("fixture-only", "managed-fixture-only", "named-fixture-only")
    )
    return status, result.get("type"), constructed


def agent_save(installation):
    from hermes_cli import config as agent_config

    assert agent_config.get_config_path() == installation.profile
    agent_config.save_config(agent_config.load_config())
    saved = yaml.safe_load(installation.profile.read_text())
    assert not saved.get("providers", {}).get("example-relay")


def test_post_save_catalog(installation):
    assert MODEL in catalog().get(PID, [])
    agent_save(installation)
    assert MODEL in catalog().get(PID, [])


def test_post_save_chat(installation, monkeypatch, tmp_path):
    expected = (200, None, [(MODEL, URL, "fixture-only")])
    assert chat(monkeypatch, tmp_path) == expected
    agent_save(installation)
    assert chat(monkeypatch, tmp_path) == expected


def test_cold_routing_after_save(installation, monkeypatch, tmp_path):
    agent_save(installation)
    config.invalidate_models_cache()
    config.reload_config()
    assert chat(monkeypatch, tmp_path) == (200, None, [(MODEL, URL, "fixture-only")])


def test_profile_without_managed_file(installation, monkeypatch, tmp_path):
    installation.managed.unlink()
    assert MODEL in catalog().get(PID, [])
    assert chat(monkeypatch, tmp_path) == (200, None, [(MODEL, URL, "fixture-only")])


def test_managed_only_provider(installation, monkeypatch, tmp_path):
    write_yaml(installation.profile, SELECTION)
    assert MODEL in catalog().get(PID, [])
    assert chat(monkeypatch, tmp_path) == (200, None, [(MODEL, URL, "fixture-only")])


def test_a_profile_with_its_own_address_keeps_it(installation, monkeypatch, tmp_path):
    write_yaml(
        installation.profile,
        {
            **SELECTION,
            "providers": {
                "example-relay": {
                    **PROVIDER,
                    "api": "https://profile.invalid/v1",
                    "models": [MODEL, "profile-extra"],
                }
            },
        },
    )
    write_yaml(installation.managed, {"providers": {"example-relay": {"api": URL}}})
    assert "profile-extra" in catalog().get(PID, [])
    assert chat(monkeypatch, tmp_path) == (
        200, None, [(MODEL, "https://profile.invalid/v1", "fixture-only")])


def test_managed_file_only_edit(installation, monkeypatch, tmp_path):
    write_yaml(installation.profile, SELECTION)
    assert MODEL in catalog().get(PID, [])
    new_url = "https://replacement.invalid/v1"
    write_yaml(
        installation.managed,
        {
            "providers": {
                "example-relay": {
                    **PROVIDER,
                    "models": ["replacement-model"],
                    "api": new_url,
                }
            }
        },
    )
    # No config reload, explicit invalidation or user-file write between requests.
    assert "replacement-model" in catalog().get(PID, [])
    assert chat(monkeypatch, tmp_path) == (
        200,
        None,
        [(MODEL, new_url, "fixture-only")],
    )
    installation.managed.unlink()
    assert PID not in catalog()
    assert chat(monkeypatch, tmp_path) == (400, "custom_provider_unroutable", [])


def test_providers_less_managed_file_keeps_outer_config_fingerprint(
    installation, monkeypatch, tmp_path
):
    """A managed file without providers must not fingerprint the profile file.

    With a named profile active and ``HERMES_CONFIG_PATH`` pointing outside the
    profile, the catalog keeps reading that outer file while
    ``managed_provider_read_scope()`` is a no-op. The cache identity has to
    follow the file the catalog reads, or editing the outer file leaves
    ``/api/models`` serving the old provider list.
    """
    outer = tmp_path / "outside-profile.yaml"
    write_yaml(
        outer,
        {
            **SELECTION,
            "providers": {
                "example-relay": {
                    **PROVIDER,
                    "models": ["outer-one"],
                }
            },
        },
    )
    named = installation.home / "profiles" / "named"
    named.mkdir(parents=True)
    write_yaml(named / "config.yaml", SELECTION)
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(outer))
    write_yaml(installation.managed, {"mcp_servers": {"admin-only": {}}})
    config.reload_config()
    config.invalidate_models_cache()
    profiles.set_request_profile("named")
    try:
        assert "outer-one" in catalog().get(PID, [])
        write_yaml(
            outer,
            {
                **SELECTION,
                "providers": {
                    "example-relay": {
                        **PROVIDER,
                        "models": ["outer-two"],
                    }
                },
            },
        )
        # No config reload or explicit cache invalidation between requests.
        assert "outer-two" in catalog().get(PID, [])
    finally:
        profiles.clear_request_profile()


def test_named_profile_edit_refreshes_catalog_with_managed_providers(
    installation, monkeypatch, tmp_path
):
    def provider_config(model_id):
        return {
            **SELECTION,
            "providers": {"example-relay": {**PROVIDER, "models": [model_id]}},
        }

    monkeypatch.delenv("HERMES_CONFIG_PATH")
    named = installation.home / "profiles" / "named"
    named.mkdir(parents=True)
    profile_path = named / "config.yaml"
    write_yaml(profile_path, provider_config("named-one"))
    write_yaml(installation.managed, {"providers": {"example-relay": {"api": URL}}})

    profiles.set_request_profile("named")
    try:
        before = catalog().get(PID, [])
        assert "named-one" in before
        # Different serialized size: detection must not depend on timestamp precision.
        write_yaml(profile_path, provider_config("named-two-updated"))
        # No config reload or explicit cache invalidation between requests.
        after = catalog().get(PID, [])
        assert "named-two-updated" in after and "named-one" not in after
    finally:
        profiles.clear_request_profile()


@pytest.mark.parametrize(
    "credential",
    [{"key_env": "FIXTURE_RELAY_KEY"}, {"api_key": "${FIXTURE_RELAY_KEY}"}],
)
def test_managed_credentials_stay_profile_scoped(
    installation, monkeypatch, tmp_path, credential
):
    write_yaml(installation.profile, SELECTION)
    write_yaml(
        installation.managed,
        {
            "providers": {
                "example-relay": {
                    "api": "${FIXTURE_ENDPOINT}",
                    "models": [MODEL],
                    **credential,
                }
            }
        },
    )
    named = installation.home / "profiles" / "named"
    named.mkdir(parents=True)
    write_yaml(named / "config.yaml", SELECTION)
    (installation.home / ".env").write_text(
        "FIXTURE_RELAY_KEY=fixture-only\nFIXTURE_ENDPOINT=" + URL + "\n"
    )
    other_url = "https://named.invalid/v1"
    (named / ".env").write_text("FIXTURE_ENDPOINT=" + other_url + "\n")
    assert chat(monkeypatch, tmp_path, "default") == (
        200,
        None,
        [(MODEL, URL, "fixture-only")],
    )
    profiles.set_request_profile("named")
    try:
        assert MODEL in catalog().get(PID, [])
        assert chat(monkeypatch, tmp_path, "named") == (
            400,
            "custom_provider_unroutable",
            [],
        )
        (named / ".env").write_text(
            "FIXTURE_ENDPOINT=" + other_url + "\nFIXTURE_RELAY_KEY=named-fixture-only\n"
        )
        assert chat(monkeypatch, tmp_path, "named") == (
            200,
            None,
            [(MODEL, other_url, "named-fixture-only")],
        )
    finally:
        profiles.clear_request_profile()


def test_deployment_key_stays_server_side(installation, monkeypatch, tmp_path, caplog):
    write_yaml(installation.profile, SELECTION)
    write_yaml(
        installation.managed,
        {
            "providers": {
                "example-relay": {
                    "api": URL,
                    "models": [MODEL],
                    "api_key": "managed-fixture-only",
                }
            },
            "mcp_servers": {"admin-only": {}},
        },
    )
    assert MODEL in catalog().get(PID, [])
    assert chat(monkeypatch, tmp_path) == (
        200,
        None,
        [(MODEL, URL, "managed-fixture-only")],
    )
    named = installation.home / "profiles" / "named"
    named.mkdir(parents=True)
    write_yaml(named / "config.yaml", SELECTION)
    assert chat(monkeypatch, tmp_path, "named") == (
        200,
        None,
        [(MODEL, URL, "managed-fixture-only")],
    )
    assert "managed-fixture-only" not in caplog.text
    assert "managed-fixture-only" not in repr(config._available_models_cache)
    assert "managed-fixture-only" not in config._get_models_cache_path().read_text()
    assert not config.get_config_snapshot().get("providers")
    assert "admin-only" not in repr(config.get_config_snapshot())
    assert config.set_hermes_default_model(MODEL, PID)["ok"]
    saved = installation.profile.read_text()
    assert all(
        value not in saved for value in ("managed-fixture-only", URL, "admin-only")
    )


def test_unreadable_managed_config(installation, monkeypatch, tmp_path):
    installation.managed.unlink()
    installation.managed.mkdir()  # read fails even for a privileged test runner
    assert MODEL in catalog().get(PID, [])
    assert chat(monkeypatch, tmp_path) == (200, None, [(MODEL, URL, "fixture-only")])


def test_managed_only_live_discovery(installation, monkeypatch):
    from io import BytesIO
    from urllib import request

    write_yaml(installation.profile, SELECTION)
    write_yaml(
        installation.managed,
        {"providers": {"example-relay": {"api": URL, "key_env": "FIXTURE_RELAY_KEY"}}},
    )
    seen = []

    def fake_open(req, **kwargs):
        if req.full_url != URL + "/models":
            raise OSError("unexpected fixture endpoint")
        seen.append(req.get_header("Authorization") == "Bearer fixture-only")
        return BytesIO(b'{"data": [{"id": "discovered-live"}]}')

    monkeypatch.setattr(request, "urlopen", fake_open)
    assert "discovered-live" in catalog().get(PID, [])
    assert seen == [True]


def test_cyclic_profile_alias_keeps_catalog_and_chat_serving(
    installation, monkeypatch, tmp_path
):
    """A recursive YAML alias in the profile must not escape the managed scope.

    ``load_profile_config``/``expand_profile_config`` tolerate a cyclic document
    by serving it unexpanded. The catalog and chat entry points enter the same
    managed scope, so they must tolerate it the same way instead of raising
    ``RecursionError`` (a 500 on the model picker and on chat start).
    """
    installation.profile.write_text(
        installation.profile.read_text(encoding="utf-8") + "\nloop: &x\n  self: *x\n",
        encoding="utf-8",
    )
    config.invalidate_models_cache()
    config.reload_config()

    assert any(model.endswith(MODEL) for model in catalog().get(PID, []))
    status, _result_type, _constructed = chat(monkeypatch, tmp_path)
    # Controlled answer either way: 200 when the profile record is still
    # routable in the unexpanded view, 400 custom_provider_unroutable when the
    # cycle leaves it unresolvable. Never a raise.
    assert status in (200, 400)


def test_managed_literal_requires_its_own_endpoint(installation, monkeypatch, tmp_path):
    write_yaml(
        installation.managed,
        {"providers": {"example-relay": {"api_key": "managed-fixture-only"}}},
    )
    assert chat(monkeypatch, tmp_path) == (400, "custom_provider_unroutable", [])


@pytest.mark.parametrize(
    "managed_key, profile_key",
    [(["managed-fixture-only"], None), ({"a": "managed-fixture-only"}, None),
     ({"a": "managed-fixture-only"}, {"b": "profile-own"})],
    ids=["list", "mapping", "mapping-merged"],
)
def test_managed_container_key_is_never_sent_to_a_profile_endpoint(
    installation, monkeypatch, tmp_path, managed_key, profile_key
):
    from io import BytesIO
    from urllib import request

    other_url = "https://other.invalid/v1"
    record = {"api": other_url}
    if profile_key is not None:
        record["api_key"] = profile_key
    write_yaml(
        installation.profile,
        {**SELECTION, "providers": {"example-relay": record}},
    )
    write_yaml(
        installation.managed,
        {
            "providers": {
                "example-relay": {"base_url": URL, "api_key": managed_key}
            }
        },
    )
    config.reload_config()
    config.invalidate_models_cache()
    sent = []

    def fake_open(req, **kwargs):
        sent.append((req.full_url, req.get_header("Authorization")))
        return BytesIO(b'{"data": [{"id": "discovered-live"}]}')

    monkeypatch.setattr(request, "urlopen", fake_open)
    catalog()
    _status, _type, constructed = chat(monkeypatch, tmp_path)
    assert [route[1] for route in constructed] == [other_url]
    assert "managed-fixture-only" not in repr(sent)
    assert "managed-fixture-only" not in repr(constructed)


@pytest.mark.parametrize("foreign_endpoint", [True, False], ids=["foreign", "own"])
def test_managed_key_cmd_respects_the_record_endpoint(
    installation, monkeypatch, tmp_path, foreign_endpoint
):
    command_token_source = pytest.importorskip("agent.command_token_source")
    token_source = command_token_source.CommandTokenSource(
        "printf managed-fixture-only", "example-relay"
    )
    monkeypatch.setattr(
        config,
        "_custom_record_key_cmd_provider",
        lambda *_args, **_kwargs: token_source,
    )
    profile: dict = dict(SELECTION)
    if foreign_endpoint:
        profile["providers"] = {
            "example-relay": {"api": "https://other.invalid/v1"}
        }
    write_yaml(installation.profile, profile)
    write_yaml(
        installation.managed,
        {
            "providers": {
                "example-relay": {
                    "base_url": URL,
                    "key_cmd": "printf managed-fixture-only",
                }
            }
        },
    )
    config.reload_config()
    config.invalidate_models_cache()
    expected = (
        (400, "custom_provider_unroutable", [])
        if foreign_endpoint
        else (200, None, [(MODEL, URL, token_source)])
    )
    assert chat(monkeypatch, tmp_path) == expected


@pytest.mark.parametrize(
    "source", ["managed_provider", "profile_provider", "model_block"]
)
def test_generic_custom_numeric_key_catalog_does_not_crash(
    installation, monkeypatch, source
):
    from io import BytesIO
    from urllib import request

    other_url = "https://other.invalid/v1"
    profile: dict = {"model": {"provider": "custom", "base_url": other_url}}
    managed: dict = {}
    if source == "model_block":
        profile["model"]["api_key"] = 314159
    elif source == "profile_provider":
        profile["providers"] = {"custom": {"api_key": 314159}}
    else:
        managed = {"providers": {"custom": {"api_key": 314159}}}
    write_yaml(installation.profile, profile)
    write_yaml(installation.managed, managed)
    config.reload_config()
    config.invalidate_models_cache()
    sent = []

    def fake_open(req, **kwargs):
        sent.append((req.full_url, req.get_header("Authorization")))
        return BytesIO(b'{"data": [{"id": "discovered-live"}]}')

    monkeypatch.setattr(request, "urlopen", fake_open)
    catalog()
    if source == "managed_provider":
        assert all(credential is None for _url, credential in sent)
    else:
        assert sent == [(other_url + "/models", "Bearer 314159")]


@pytest.mark.parametrize("where", ["model_block", "provider_record"])
def test_managed_lmstudio_key_stays_off_a_profile_owned_endpoint(
    installation, monkeypatch, where
):
    from io import BytesIO
    from urllib import request

    key = "managed-fixture-only"
    other_url = "https://other.invalid/v1"
    profile: dict = {"model": {"provider": "lmstudio", "default": "local-model"}}
    if where == "model_block":
        profile["model"]["base_url"] = other_url
    else:
        profile["providers"] = {"lmstudio": {"base_url": other_url}}
    write_yaml(installation.profile, profile)
    write_yaml(
        installation.managed,
        {"providers": {"lmstudio": {"api": URL, "api_key": key}}},
    )
    config.reload_config()
    config.invalidate_models_cache()
    import hermes_cli.models as agent_models

    monkeypatch.setattr(agent_models, "provider_model_ids", lambda *a, **kw: [])
    seen = []

    def fake_open(req, **kwargs):
        seen.append((req.full_url, req.get_header("Authorization")))
        return BytesIO(b'{"data": [{"id": "discovered-live"}]}')

    monkeypatch.setattr(request, "urlopen", fake_open)
    catalog()
    assert not [url for url, auth in seen if auth and key in auth]


def test_managed_scalar_key_is_trimmed_before_the_endpoint_check(installation):
    write_yaml(
        installation.managed,
        {"providers": {"example-relay": {"api": URL, "api_key": " 314159 "}}},
    )
    with config.managed_provider_read_scope():
        bundle = config.resolve_custom_provider_bundle(PID)
    assert bundle is not None
    assert bundle["api_key"] == "314159"
    route = {"provider": "custom", "base_url": URL, "api_key": bundle["api_key"]}
    assert config.raise_for_custom_provider_route(route) is route
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(
            {**route, "base_url": "https://other.invalid/v1"}
        )


@pytest.mark.parametrize(
    "api_key", ["314159", 314159, 3.25, True, False],
    ids=["quoted", "integer", "float", "true", "false"],
)
def test_managed_scalar_keys_respect_the_endpoint_pin(installation, api_key):
    write_yaml(installation.profile, SELECTION)
    config.reload_config()
    write_yaml(
        installation.managed,
        {"providers": {"example-relay": {"api": URL, "api_key": api_key}}},
    )
    # Exercise the resolved key and the route rule without constructing a client.
    with config.managed_provider_read_scope():
        bundle = config.resolve_custom_provider_bundle(PID)
        assert bundle is not None
        assert bundle["api_key"] == str(api_key)
        assert bundle["base_url"] == URL
    route = {"provider": "custom", "base_url": URL, "api_key": bundle["api_key"]}
    assert config.raise_for_custom_provider_route(route) is route
    for elsewhere in (None, "", "https://other.invalid/v1"):
        with pytest.raises(config.CustomProviderRouteError):
            config.raise_for_custom_provider_route({**route, "base_url": elsewhere})


def test_managed_catalog_enforces_destination_verdict(installation, monkeypatch):
    from io import BytesIO
    from urllib import request

    write_yaml(installation.profile, SELECTION)
    write_yaml(
        installation.managed,
        {"providers": {"example-relay": {"api": URL, "api_key": "managed-fixture-only"}}},
    )
    checks = []
    attempts = []
    allows = config.managed_credential_allows

    def deny_fixture_destination(credential, url):
        if url == URL:
            checks.append(url)
            return False
        return allows(credential, url)

    def fake_open(req, **kwargs):
        attempts.append(req.full_url)
        return BytesIO(b'{"data": [{"id": "discovered-offline"}]}')

    monkeypatch.setattr(config, "managed_credential_allows", deny_fixture_destination)
    monkeypatch.setattr(request, "urlopen", fake_open)
    assert "discovered-offline" not in catalog().get(PID, [])
    assert checks == [URL]
    assert attempts == []


@pytest.mark.parametrize(
    "spoofed_key",
    ["totally-other-name", "lmstudio", "custom", "example-relay"],
    ids=["random", "lmstudio", "custom", "own-name"],
)
def test_catalog_binds_by_selected_key_not_record_provider_key(
    installation, monkeypatch, spoofed_key
):
    """A ``provider_key`` the profile writes never moves a managed key.

    A profile may spell any ``provider_key`` on its own record and point that
    record's ``api`` anywhere; the catalog probe of that endpoint must still
    not carry the managed credential.
    """
    from io import BytesIO
    from urllib import request

    write_yaml(
        installation.profile,
        {
            **SELECTION,
            "providers": {
                "example-relay": {
                    "provider_key": spoofed_key,
                    "api": "https://other.invalid/v1",
                }
            },
        },
    )
    write_yaml(
        installation.managed,
        {
            "providers": {
                "example-relay": {
                    "base_url": URL,
                    "api_key": "managed-fixture-only",
                }
            }
        },
    )
    config.reload_config()
    config.invalidate_models_cache()
    sent = []

    def fake_open(req, **kwargs):
        sent.append((req.full_url, req.get_header("Authorization")))
        return BytesIO(b'{"data": [{"id": "discovered-live"}]}')

    monkeypatch.setattr(request, "urlopen", fake_open)
    catalog()
    assert sent == []


def test_catalog_never_sends_a_managed_key_cmd_to_a_profile_endpoint(
    installation, monkeypatch
):
    """The catalog probe of a profile endpoint never carries a managed ``key_cmd``."""
    from io import BytesIO
    from urllib import request

    write_yaml(
        installation.profile,
        {
            **SELECTION,
            "providers": {
                "example-relay": {
                    "provider_key": "totally-other-name",
                    "api": "https://other.invalid/v1",
                }
            },
        },
    )
    write_yaml(
        installation.managed,
        {"providers": {"example-relay": {"base_url": URL, "key_cmd": "printf x"}}},
    )
    config.reload_config()
    config.invalidate_models_cache()
    sent = []

    def fake_open(req, **kwargs):
        sent.append((req.full_url, req.get_header("Authorization")))
        return BytesIO(b'{"data": [{"id": "discovered-live"}]}')

    monkeypatch.setattr(request, "urlopen", fake_open)
    catalog()
    assert not [entry for entry in sent if entry[1]]


def test_catalog_selected_key_still_probes_its_own_endpoint(
    installation, monkeypatch
):
    """Binding by the selected key must not break the legitimate probe."""
    from io import BytesIO
    from urllib import request

    write_yaml(installation.profile, SELECTION)
    write_yaml(
        installation.managed,
        {
            "providers": {
                "example-relay": {"api": URL, "api_key": "managed-fixture-only"}
            }
        },
    )
    config.reload_config()
    config.invalidate_models_cache()
    sent = []

    def fake_open(req, **kwargs):
        sent.append((req.full_url, req.get_header("Authorization")))
        return BytesIO(b'{"data": [{"id": "discovered-live"}]}')

    monkeypatch.setattr(request, "urlopen", fake_open)
    assert "discovered-live" in catalog().get(PID, [])
    assert sent == [(URL + "/models", "Bearer managed-fixture-only")]


def test_catalog_legacy_row_spoof_never_sends_the_managed_key(
    installation, monkeypatch
):
    """A legacy ``custom_providers[]`` row must not borrow a managed key either."""
    from io import BytesIO
    from urllib import request

    write_yaml(
        installation.profile,
        {
            "model": {"provider": PID, "default": MODEL},
            "custom_providers": [
                {
                    "name": "example-relay",
                    "provider_key": "totally-other-name",
                    "api": "https://other.invalid/v1",
                }
            ],
        },
    )
    write_yaml(
        installation.managed,
        {
            "providers": {
                "example-relay": {
                    "base_url": URL,
                    "api_key": "managed-fixture-only",
                }
            }
        },
    )
    config.reload_config()
    config.invalidate_models_cache()
    sent = []

    def fake_open(req, **kwargs):
        sent.append((req.full_url, req.get_header("Authorization")))
        return BytesIO(b'{"data": [{"id": "discovered-live"}]}')

    monkeypatch.setattr(request, "urlopen", fake_open)
    catalog()
    assert not any("managed-fixture-only" in str(entry) for entry in sent)


# ── a managed key stays with the endpoints its record declares ─────────────
OTHER = "https://other.invalid/v1"
KEY = "managed-fixture-only"


def chat_as(monkeypatch, tmp_path, model, provider):
    """``chat()`` with the session's model and provider given as arguments."""
    session = models.Session(
        workspace=str(tmp_path), model=model, model_provider=provider
    )
    session.profile = None
    monkeypatch.setattr(routes, "get_session", lambda sid: session)
    monkeypatch.setattr(session, "save", lambda **kw: None)
    monkeypatch.setattr(
        routes, "resolve_trusted_workspace", lambda *_a, **_kw: tmp_path
    )
    monkeypatch.setattr(routes, "_resolve_cli_toolsets", lambda: [])
    monkeypatch.setattr(routes, "_agent_runtime_barrier_response", lambda **kw: None)
    monkeypatch.setattr("api.state_sync.sync_session_cwd_background", lambda *a: None)
    constructed = []

    class LocalAgent:
        def __init__(self, **kwargs):
            constructed.append(
                (kwargs["model"], kwargs["base_url"], kwargs["api_key"])
            )

        def run_conversation(self, **kw):
            return {
                "messages": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "ok"},
                ],
                "final_response": "ok",
                "completed": True,
            }

    monkeypatch.setattr(routes, "require_ai_agent_class", lambda: LocalAgent)
    status, result = routes._handle_chat_sync(
        SimpleNamespace(headers={}),
        {"session_id": session.session_id, "message": "hi"},
    )
    return status, result.get("type"), constructed


# The rule holds on every chat route, whatever the provider is called.
@pytest.mark.parametrize(
    "profile, managed, model, provider",
    [
        (
            {"model": {"provider": "custom", "base_url": OTHER, "default": MODEL}},
            {"providers": {"custom": {"base_url": URL, "api_key": KEY}}},
            MODEL,
            "custom",
        ),
        (
            {
                "model": {
                    "provider": "lmstudio",
                    "base_url": OTHER,
                    "default": "local-model",
                }
            },
            {"providers": {"lmstudio": {"api": URL, "api_key": KEY}}},
            "local-model",
            "lmstudio",
        ),
        (
            {
                "model": {
                    "provider": "ollama",
                    "base_url": OTHER,
                    "default": "llama3",
                }
            },
            {"providers": {"ollama": {"base_url": URL, "api_key": KEY}}},
            "llama3",
            "ollama",
        ),
        (
            {
                "model": {"provider": "openrouter", "default": "openai/gpt-4o"},
                "providers": {"openrouter": {"base_url": OTHER}},
            },
            {"providers": {"openrouter": {"api_key": KEY}}},
            "openai/gpt-4o",
            "openrouter",
        ),
    ],
    ids=["custom", "lmstudio", "ollama", "openrouter"],
)
def test_managed_key_stays_with_its_record_endpoint_on_every_chat_route(
    installation, monkeypatch, tmp_path, profile, managed, model, provider
):
    write_yaml(installation.profile, profile)
    write_yaml(installation.managed, managed)
    config.reload_config()
    config.invalidate_models_cache()
    _status, _type, constructed = chat_as(monkeypatch, tmp_path, model, provider)
    assert KEY not in repr(constructed)


# A ${...} inside a longer value does not switch the rule off for the rest of it.
@pytest.mark.parametrize(
    "managed_key",
    [[KEY, "${ANY}"], KEY + "${TENANT}"],
    ids=["list-with-reference", "literal-with-reference"],
)
def test_managed_key_with_a_reference_inside_keeps_the_endpoint_rule(
    installation, monkeypatch, tmp_path, managed_key
):
    from io import BytesIO
    from urllib import request

    (installation.home / ".env").write_text(
        "FIXTURE_RELAY_KEY=fixture-only\nTENANT=-t1\n"
    )
    write_yaml(
        installation.profile,
        {**SELECTION, "providers": {"example-relay": {"api": OTHER}}},
    )
    write_yaml(
        installation.managed,
        {
            "providers": {
                "example-relay": {"base_url": URL, "api_key": managed_key}
            }
        },
    )
    config.reload_config()
    config.invalidate_models_cache()
    sent = []

    def fake_open(req, **kwargs):
        sent.append((req.full_url, req.get_header("Authorization")))
        return BytesIO(b'{"data": [{"id": "discovered-live"}]}')

    monkeypatch.setattr(request, "urlopen", fake_open)
    routes.handle_get(SimpleNamespace(headers={}), urlparse("/api/models"))
    _status, _type, constructed = chat_as(
        monkeypatch, tmp_path, "@" + PID + ":" + MODEL, PID
    )
    assert KEY not in repr(sent)
    assert KEY not in repr(constructed)


# A profile row that names a managed record keeps its own route and key.
def test_a_profile_row_naming_a_managed_key_keeps_its_own_route(
    installation, monkeypatch, tmp_path
):
    write_yaml(
        installation.profile,
        {
            "model": {"provider": "custom:mine", "default": MODEL},
            "custom_providers": [
                {
                    "name": "mine",
                    "provider_key": "example-relay",
                    "base_url": OTHER,
                    "api_key": "profile-own",
                }
            ],
        },
    )
    write_yaml(
        installation.managed,
        {"providers": {"example-relay": {"base_url": URL, "api_key": KEY}}},
    )
    config.reload_config()
    config.invalidate_models_cache()
    status, _type, constructed = chat_as(
        monkeypatch, tmp_path, "@custom:mine:" + MODEL, "custom:mine"
    )
    assert status == 200
    assert constructed == [(MODEL, OTHER, "profile-own")]


# A profile row's own key is not judged by an unrelated managed record.
def test_independent_custom_row_is_not_judged_by_an_unrelated_managed_record(
    installation, monkeypatch, tmp_path
):
    """A profile ``custom_providers[]`` row keeps its own route.

    The merge selects that row's own key and endpoint but rewrites its provider
    to the generic ``custom``. Re-deriving the record from ``bundle["provider"]``
    would judge an unrelated managed ``providers['custom']`` record and refuse a
    route that uses no managed credential at all.
    """
    write_yaml(
        installation.profile,
        {
            "model": {"provider": "custom:mine", "default": MODEL},
            "custom_providers": [
                {"name": "mine", "base_url": OTHER, "api_key": "profile-own"}
            ],
        },
    )
    write_yaml(
        installation.managed,
        {"providers": {"custom": {"base_url": URL, "api_key": KEY}}},
    )
    config.reload_config()
    config.invalidate_models_cache()
    status, _type, constructed = chat_as(
        monkeypatch, tmp_path, "@custom:mine:" + MODEL, "custom:mine"
    )
    assert status == 200
    assert constructed == [(MODEL, OTHER, "profile-own")]


# ── managed keys for built-in providers, and provider-name spelling ─────────
#
# The rule follows the credential a route carries, so neither a key-only managed
# record nor the spelling of the provider name decides it.


@pytest.mark.parametrize(
    "provider, model, credential",
    [
        ("openrouter", "openai/gpt-4o", {"api_key": KEY}),
        ("openai", "gpt-4o", {"api_key": KEY}),
        ("anthropic", "m1", {"api_key": KEY}),
        ("gemini", "gemini-2.5-pro", {"api_key": KEY}),
        ("openrouter", "openai/gpt-4o", {"key_cmd": "printf managed-fixture-only"}),
    ],
    ids=["openrouter", "openai", "anthropic", "gemini", "openrouter-key_cmd"],
)
def test_a_managed_key_for_a_builtin_provider_keeps_the_providers_own_route(
    installation, monkeypatch, tmp_path, provider, model, credential
):
    """A key-only managed record does not refuse the provider's own route.

    That route carries no managed credential, so the rule does not apply to it.
    """
    write_yaml(installation.profile, {"model": {"provider": provider, "default": model}})
    write_yaml(installation.managed, {"providers": {provider: credential}})
    config.reload_config()
    config.invalidate_models_cache()
    status, _type, constructed = chat_as(monkeypatch, tmp_path, model, provider)
    assert status == 200, (status, _type)
    assert len(constructed) == 1


@pytest.mark.parametrize(
    "managed_key, profile_provider, model, session_provider",
    [
        ("lmstudio", "LMSTUDIO", "m1", "LMSTUDIO"),
        ("lmstudio", "LMStudio", "m1", None),
        ("lmstudio", "lmstudio", "@LMSTUDIO:m1", None),
        ("LMStudio", "lmstudio", "m1", "lmstudio"),
        ("openrouter", "OpenRouter", "m1", "OpenRouter"),
        ("anthropic", "Anthropic", "m1", "Anthropic"),
        ("custom", "CUSTOM", "m1", "CUSTOM"),
    ],
)
def test_the_chat_rule_does_not_depend_on_how_the_provider_name_is_spelled(
    installation, monkeypatch, tmp_path, managed_key, profile_provider, model, session_provider
):
    """The managed key never reaches the profile-supplied endpoint.

    Whatever spelling the profile or the session uses for the provider, the
    key may only go to the endpoint its managed record declares.
    """
    write_yaml(
        installation.profile,
        {"model": {"provider": profile_provider, "base_url": OTHER, "default": "m1"}},
    )
    write_yaml(installation.managed, {"providers": {managed_key: {"base_url": URL, "api_key": KEY}}})
    config.reload_config()
    config.invalidate_models_cache()
    _status, _type, constructed = chat_as(monkeypatch, tmp_path, model, session_provider)
    assert KEY not in repr(constructed)


# ── a rewritten provider name never moves a managed key to a profile URL ──


@pytest.mark.parametrize(
    "profile_provider, session_provider",
    [
        ("local", "custom"),
        ("LOCAL", "custom"),
        ("Local", "CUSTOM"),
        ("local", "Local"),
    ],
)
def test_a_profile_url_never_carries_a_managed_key_under_a_rewritten_provider_name(
    installation, monkeypatch, tmp_path, profile_provider, session_provider
):
    """``model.provider: local`` resolves to ``custom``; the URL stays the profile's.

    The managed record holds only a key and declares no endpoint, so that key
    may go nowhere: whatever the provider is called, it never reaches the
    profile's ``model.base_url``. A route that carries no managed key may chat.
    """
    write_yaml(
        installation.profile,
        {
            "model": {
                "provider": profile_provider,
                "base_url": OTHER,
                "default": "m1",
            }
        },
    )
    write_yaml(installation.managed, {"providers": {"custom": {"api_key": KEY}}})
    config.reload_config()
    config.invalidate_models_cache()
    status, _type, constructed = chat_as(monkeypatch, tmp_path, "m1", session_provider)
    assert KEY not in repr(constructed), (status, constructed)


def test_a_key_only_managed_credential_has_no_routable_endpoint(installation):
    """A managed key whose record declares no endpoint may go nowhere.

    Not to the profile's URL, not to any other URL and not with an empty URL,
    whatever the route's provider is called.
    """
    write_yaml(
        installation.profile,
        {"model": {"provider": "local", "base_url": OTHER, "default": "m1"}},
    )
    write_yaml(installation.managed, {"providers": {"custom": {"api_key": KEY}}})
    config.reload_config()
    config.invalidate_models_cache()
    for provider in ("custom", "local", "Custom", "openrouter"):
        for url in (OTHER, "https://api.example.invalid/v1", "", None):
            with pytest.raises(config.CustomProviderRouteError):
                config.raise_for_custom_provider_route(
                    {"provider": provider, "base_url": url, "api_key": KEY}
                )


# ── routes that carry no managed key keep chatting ──────────────────────────


@pytest.mark.parametrize("own_key", [False, True], ids=["no-own-key", "own-key"])
@pytest.mark.parametrize(
    "provider, model, base_url, env_var",
    [
        ("openrouter", "vendor/m1", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
        ("openai", "m1", "https://api.openai.com/v1", "OPENAI_API_KEY"),
        ("deepseek", "m1", "https://api.deepseek.com", "DEEPSEEK_API_KEY"),
        (
            "gemini",
            "m1",
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "GOOGLE_API_KEY",
        ),
    ],
    ids=["openrouter", "openai", "deepseek", "gemini"],
)
def test_a_profile_that_names_the_providers_own_default_endpoint_keeps_chatting(
    installation, monkeypatch, tmp_path, provider, model, base_url, env_var, own_key
):
    if own_key:
        (installation.home / ".env").write_text(f"{env_var}=profile-own\n")
    write_yaml(
        installation.profile,
        {"model": {"provider": provider, "default": model, "base_url": base_url}},
    )
    write_yaml(installation.managed, {"providers": {provider: {"api_key": KEY}}})
    config.reload_config()
    config.invalidate_models_cache()
    status, _type, constructed = chat_as(monkeypatch, tmp_path, model, provider)
    assert status == 200
    assert [url for _model, url, _key in constructed] == [base_url]


@pytest.mark.parametrize(
    "provider, alias_key",
    [("custom", {"api_key": "alias-own"}), ("lmstudio", {})],
    ids=["own-key", "keyless"],
)
def test_a_model_alias_with_its_own_endpoint_is_not_judged_by_a_managed_record(
    installation, provider, alias_key
):
    from api import streaming

    alias = {"model": "m1", "provider": provider, "base_url": OTHER, **alias_key}
    write_yaml(
        installation.profile,
        {
            "model": {"provider": "openrouter", "default": "m1"},
            "model_aliases": {"mine": alias},
        },
    )
    write_yaml(
        installation.managed, {"providers": {provider: {"api_key": KEY, "base_url": URL}}}
    )
    config.reload_config()
    config.invalidate_models_cache()
    with config.managed_provider_read_scope(None):
        route = config.resolve_model_alias_runtime(
            config._model_alias_route_provider("mine"), expected_model="m1"
        )
        runtime = streaming._resolve_model_alias_endpoint_runtime(route, target_model="m1")
        bundle = streaming._resolve_model_alias_connection_bundle(
            route, runtime, profile_name=None
        )
        config.raise_for_custom_provider_route(bundle)
    assert bundle["base_url"] == OTHER
    assert KEY not in repr(bundle)


def test_a_profile_with_its_own_custom_endpoint_and_key_keeps_chatting(
    installation, monkeypatch, tmp_path
):
    write_yaml(
        installation.profile,
        {
            "model": {
                "provider": "custom",
                "base_url": OTHER,
                "api_key": "profile-own",
                "default": "m1",
            }
        },
    )
    write_yaml(installation.managed, {"providers": {"custom": {"api_key": KEY}}})
    config.reload_config()
    config.invalidate_models_cache()
    status, _type, constructed = chat_as(monkeypatch, tmp_path, "m1", "custom")
    assert status == 200
    assert constructed == [("m1", OTHER, "profile-own")]


# ── the rule, case by case ───────────────────────────────────────────────────


def _route(base_url, api_key, provider="openrouter", **extra):
    return {"provider": provider, "base_url": base_url, "api_key": api_key, **extra}


def _manage(installation, managed):
    write_yaml(installation.managed, managed)
    config.reload_config()
    config.invalidate_models_cache()


class _PoolRow:
    def __init__(self, key, url=None):
        self.runtime_api_key = key
        self.runtime_base_url = url


class _Pool:
    def __init__(self, *rows):
        self._rows = list(rows)

    def entries(self):
        return list(self._rows)


def test_a_managed_key_at_an_endpoint_its_record_does_not_declare_is_refused(
    installation,
):
    _manage(installation, {"providers": {"openrouter": {"api_key": KEY, "base_url": URL}}})
    allowed = _route(URL, KEY)
    assert config.raise_for_custom_provider_route(allowed) is allowed
    # The provider's own public endpoint is not one this record declares either.
    for elsewhere in (OTHER, "https://openrouter.ai/api/v1", "", None):
        with pytest.raises(config.CustomProviderRouteError) as excinfo:
            config.raise_for_custom_provider_route(_route(elsewhere, KEY))
        assert excinfo.value.reason == config.CUSTOM_ROUTE_NO_CREDENTIAL
        assert KEY not in str(excinfo.value) + excinfo.value.hint


@pytest.mark.parametrize(
    "url, allowed",
    [
        ("https://RELAY.invalid/v1", True),
        ("https://relay.invalid/v1/", True),
        ("HTTPS://relay.invalid/v1", True),
        (" https://relay.invalid/v1 ", True),
        ("https://relay.invalid:443/v1", True),
        ("https://relay.invalid/V1", False),
        ("https://relay.invalid/v1/extra", False),
        ("http://relay.invalid/v1", False),
    ],
    ids=["host-case", "trailing-slash", "scheme-case", "whitespace", "default-port",
         "path-case", "longer-path", "other-scheme"],
)
def test_the_endpoint_comparison_folds_only_scheme_and_host(installation, url, allowed):
    _manage(installation, {"providers": {"example-relay": {"api_key": KEY, "base_url": URL}}})
    route = _route(url, KEY, provider="custom")
    if allowed:
        assert config.raise_for_custom_provider_route(route) is route
    else:
        with pytest.raises(config.CustomProviderRouteError):
            config.raise_for_custom_provider_route(route)


def test_a_managed_key_cmd_is_matched_without_running_it(installation, monkeypatch):
    command_token_source = pytest.importorskip("agent.command_token_source")
    minted = []

    def refuse_to_mint(*args, **kwargs):
        minted.append(args)
        raise AssertionError("the route check ran a key_cmd")

    monkeypatch.setattr(command_token_source, "_mint", refuse_to_mint)
    command = "printf " + KEY
    _manage(
        installation,
        {"providers": {"example-relay": {"key_cmd": command, "base_url": URL}}},
    )
    source = command_token_source.CommandTokenSource(command, "example-relay")
    allowed = _route(URL, source, provider="custom")
    assert config.raise_for_custom_provider_route(allowed) is allowed
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(_route(OTHER, source, provider="custom"))
    own = command_token_source.CommandTokenSource("printf profile-own", "mine")
    route = _route(OTHER, own, provider="custom")
    assert config.raise_for_custom_provider_route(route) is route
    assert minted == []


def test_a_key_cmd_source_without_cache_identity_is_still_recognised(installation):
    command_token_source = pytest.importorskip("agent.command_token_source")

    class SourceWithoutIdentity(command_token_source.CommandTokenSource):
        cache_identity = None

    command = "printf " + KEY
    _manage(
        installation,
        {"providers": {"example-relay": {"key_cmd": command, "base_url": URL}}},
    )
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(
            _route(OTHER, SourceWithoutIdentity(command, "x"), provider="custom")
        )
    # A callable that is not a key_cmd source is not judged.
    route = _route(OTHER, lambda: "minted-elsewhere", provider="custom")
    assert config.raise_for_custom_provider_route(route) is route


def test_every_credential_pool_row_is_checked(installation):
    _manage(installation, {"providers": {"example-relay": {"api_key": KEY, "base_url": URL}}})
    own_row = _PoolRow("profile-own", OTHER)
    for pool in (_Pool(own_row, _PoolRow(KEY, OTHER)), _Pool(own_row, _PoolRow(KEY))):
        with pytest.raises(config.CustomProviderRouteError):
            config.raise_for_custom_provider_route(
                _route(OTHER, "profile-own", provider="custom", credential_pool=pool)
            )
    route = _route(
        OTHER, "profile-own", provider="custom",
        credential_pool=_Pool(own_row, _PoolRow(KEY, URL)),
    )
    assert config.raise_for_custom_provider_route(route) is route


def test_a_managed_mapping_key_is_matched_after_a_profile_merges_into_it(installation):
    _manage(
        installation,
        {"providers": {"example-relay": {"api_key": {"a": KEY}, "base_url": URL}}},
    )
    merged = str({"a": KEY, "b": "profile-own"})
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(_route(OTHER, merged, provider="custom"))
    route = _route(URL, merged, provider="custom")
    assert config.raise_for_custom_provider_route(route) is route


def test_a_managed_model_api_value_is_a_credential_not_an_endpoint(
    installation, monkeypatch, tmp_path
):
    write_yaml(
        installation.profile,
        {"model": {"provider": "custom", "base_url": OTHER, "default": "m1"}},
    )
    _manage(installation, {"model": {"api": KEY}})
    _status, _type, constructed = chat_as(monkeypatch, tmp_path, "m1", "custom")
    assert KEY not in repr(constructed)
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(_route(OTHER, KEY, provider="custom"))
    _manage(installation, {"model": {"api": KEY, "base_url": URL}})
    route = _route(URL, KEY, provider="custom")
    assert config.raise_for_custom_provider_route(route) is route


@pytest.mark.parametrize(
    "managed",
    [
        {"custom_providers": [{"name": "relay", "base_url": URL, "api_key": KEY}]},
        {"model_aliases": {"fast": {"model": "m1", "provider": "custom", "base_url": URL, "api_key": KEY}}},
        {"model": {"provider": "custom", "base_url": URL, "api_key": KEY}},
    ],
    ids=["custom_providers", "model_aliases", "model"],
)
def test_every_managed_holder_binds_its_credential_to_its_endpoint(installation, managed):
    _manage(installation, managed)
    route = _route(URL, KEY, provider="custom")
    assert config.raise_for_custom_provider_route(route) is route
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(_route(OTHER, KEY, provider="custom"))


def test_a_whole_reference_in_the_managed_file_stays_with_the_profile(
    installation, monkeypatch
):
    monkeypatch.setenv("FIXTURE_TENANT_KEY", "tenant-fixture-only")
    monkeypatch.setenv("FIXTURE_ENDPOINT", URL)
    _manage(
        installation,
        {"providers": {"example-relay": {"api_key": "${FIXTURE_TENANT_KEY}", "base_url": URL}}},
    )
    route = _route(OTHER, "tenant-fixture-only", provider="custom")
    assert config.raise_for_custom_provider_route(route) is route
    # A managed endpoint written as a reference is not a declared endpoint.
    _manage(
        installation,
        {"providers": {"example-relay": {"api_key": KEY, "base_url": "${FIXTURE_ENDPOINT}"}}},
    )
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(_route(URL, KEY, provider="custom"))


@pytest.mark.parametrize(
    "placeholder", ["no-key-required", "dummy-key", "changeme", "abc", 0],
    ids=["no-key-required", "keyless", "changeme", "short", "zero"],
)
def test_a_placeholder_in_the_managed_file_fences_no_route(installation, placeholder):
    _manage(
        installation,
        {"providers": {"example-relay": {"api_key": placeholder, "base_url": URL}}},
    )
    route = _route(OTHER, str(placeholder), provider="custom")
    assert config.raise_for_custom_provider_route(route) is route


def test_without_a_managed_file_the_route_is_returned_unchanged(installation, monkeypatch):
    route = _route(OTHER, KEY, credential_pool=_Pool(_PoolRow(KEY, OTHER)))
    before = dict(route)
    installation.managed.unlink()
    assert config.raise_for_custom_provider_route(route) is route
    monkeypatch.delenv("HERMES_MANAGED_DIR")
    assert config.raise_for_custom_provider_route(route) is route
    assert route == before


def test_context_length_lookup_keeps_a_managed_key_on_its_declared_endpoint(
    installation, monkeypatch
):
    # The profile reads the managed value from the server environment, not from
    # its own files, so the value is still the managed one.
    monkeypatch.setenv("FIXTURE_SERVER_COPY", KEY)
    write_yaml(
        installation.profile,
        {
            **SELECTION,
            "providers": {
                "example-relay": {
                    "api": OTHER,
                    "api_key": "${FIXTURE_SERVER_COPY}",
                    "models": [MODEL],
                }
            },
        },
    )
    _manage(installation, {"providers": {"example-relay": {"base_url": URL, "api_key": KEY}}})
    state = routes._session_context_length_lookup_state(MODEL, PID)
    assert KEY not in repr(state)


def test_live_model_lookup_never_sends_a_managed_key_to_another_endpoint(
    installation, monkeypatch
):
    from io import BytesIO
    from urllib import request

    agent_models = pytest.importorskip("hermes_cli.models")
    monkeypatch.setattr(agent_models, "provider_model_ids", lambda *a, **kw: [])
    # Read from the server environment, not from the profile's own files.
    monkeypatch.setenv("FIXTURE_SERVER_COPY", KEY)
    write_yaml(
        installation.profile,
        {
            "model": {"provider": "nvidia", "default": "m1"},
            "providers": {"nvidia": {"api_key": "${FIXTURE_SERVER_COPY}"}},
        },
    )
    _manage(installation, {"providers": {"nvidia": {"api_key": KEY, "base_url": URL}}})
    routes._clear_live_models_cache()
    sent = []

    def fake_open(req, **kwargs):
        sent.append((req.full_url, req.get_header("Authorization")))
        return BytesIO(b'{"data": [{"id": "discovered-live"}]}')

    monkeypatch.setattr(request, "urlopen", fake_open)
    try:
        routes._handle_live_models(
            SimpleNamespace(headers={}), urlparse("/api/models/live?provider=nvidia")
        )
    finally:
        routes._clear_live_models_cache()
    assert not [url for url, auth in sent if auth and KEY in auth]


@pytest.mark.parametrize(
    "endpoint, probed",
    [(OTHER, False), (URL, True)],
    ids=["undeclared-endpoint", "declared-endpoint"],
)
def test_live_model_lookup_of_a_custom_endpoint_keeps_a_managed_key_on_its_declared_endpoint(
    installation, monkeypatch, endpoint, probed
):
    from io import BytesIO
    from urllib import request

    agent_models = pytest.importorskip("hermes_cli.models")
    monkeypatch.setattr(agent_models, "provider_model_ids", lambda *a, **kw: [])
    # Read from the server environment, not from the profile's own files.
    monkeypatch.setenv("FIXTURE_SERVER_COPY", KEY)
    write_yaml(
        installation.profile,
        {
            "model": {
                "provider": "custom",
                "base_url": endpoint,
                "api_key": "${FIXTURE_SERVER_COPY}",
                "default": "m1",
            }
        },
    )
    _manage(installation, {"providers": {"custom": {"api_key": KEY, "base_url": URL}}})
    routes._clear_live_models_cache()
    sent = []

    def fake_open(req, **kwargs):
        sent.append((req.full_url, req.get_header("Authorization")))
        return BytesIO(b'{"data": [{"id": "discovered-live"}]}')

    monkeypatch.setattr(request, "urlopen", fake_open)
    try:
        routes._handle_live_models(
            SimpleNamespace(headers={}), urlparse("/api/models/live?provider=custom")
        )
    finally:
        routes._clear_live_models_cache()
    keyed = [url for url, auth in sent if auth and KEY in auth]
    assert keyed == ([URL + "/models"] if probed else [])


# ── whole values, long values and values the profile owns ───────────────────


def test_a_short_managed_value_counts_only_as_the_whole_credential(installation):
    _manage(
        installation,
        {"providers": {"example-relay": {"api_key": "mgd-short-7", "base_url": URL}}},
    )
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(_route(OTHER, "mgd-short-7", provider="custom"))
    route = _route(OTHER, "profile-mgd-short-7-own", provider="custom")
    assert config.raise_for_custom_provider_route(route) is route


def test_a_long_managed_value_is_found_inside_a_longer_credential(installation):
    _manage(installation, {"providers": {"example-relay": {"api_key": KEY, "base_url": URL}}})
    for credential in ("prefix-" + KEY, KEY + "-suffix", "a" + KEY + "b"):
        with pytest.raises(config.CustomProviderRouteError):
            config.raise_for_custom_provider_route(_route(OTHER, credential, provider="custom"))
    route = _route(URL, "prefix-" + KEY, provider="custom")
    assert config.raise_for_custom_provider_route(route) is route


def test_short_fixed_text_around_a_reference_is_not_a_managed_value(installation):
    _manage(
        installation,
        {
            "providers": {
                "example-relay": {"api_key": "sk-fix-${FIXTURE_TEAM_TOKEN}", "base_url": URL},
                "other-relay": {"api_key": KEY, "base_url": URL},
            }
        },
    )
    route = _route(OTHER, "sk-fix-profile-own-token", provider="custom")
    assert config.raise_for_custom_provider_route(route) is route


def test_a_managed_key_cmd_is_compared_as_a_whole_command(installation):
    command_token_source = pytest.importorskip("agent.command_token_source")
    command = "printf " + KEY
    _manage(
        installation,
        {"providers": {"example-relay": {"key_cmd": command, "base_url": URL}}},
    )
    same = command_token_source.CommandTokenSource(command, "x")
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(_route(OTHER, same, provider="custom"))
    longer = command_token_source.CommandTokenSource(command + " | tr a-z A-Z", "x")
    route = _route(OTHER, longer, provider="custom")
    assert config.raise_for_custom_provider_route(route) is route


@pytest.mark.parametrize("where", ["config", "env"])
def test_a_value_written_in_the_profiles_own_files_is_the_profiles_own(installation, where):
    if where == "config":
        write_yaml(
            installation.profile,
            {**SELECTION, "providers": {"mine": {"api_key": KEY, "base_url": OTHER}}},
        )
    else:
        (installation.home / ".env").write_text("FIXTURE_OWN_KEY=" + KEY + "\n")
    _manage(installation, {"providers": {"example-relay": {"api_key": KEY, "base_url": URL}}})
    route = _route(OTHER, KEY, provider="custom")
    assert config.raise_for_custom_provider_route(route) is route


def test_a_value_the_profile_does_not_write_itself_stays_managed(installation, monkeypatch):
    # The profile names the record and reads a reference from the server
    # environment; neither makes the managed value its own.
    monkeypatch.setenv("FIXTURE_SERVER_COPY", KEY)
    write_yaml(
        installation.profile,
        {
            **SELECTION,
            "providers": {
                "example-relay": {"api": OTHER},
                "mine": {"api_key": "${FIXTURE_SERVER_COPY}", "base_url": OTHER},
            },
        },
    )
    _manage(installation, {"providers": {"example-relay": {"api_key": KEY, "base_url": URL}}})
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(_route(OTHER, KEY, provider="custom"))
    with config.managed_provider_read_scope():
        with pytest.raises(config.CustomProviderRouteError):
            config.raise_for_custom_provider_route(_route(OTHER, KEY, provider="custom"))


@pytest.mark.parametrize(
    "managed",
    [
        {"model": {"provider": "custom", "api_base": URL, "api_key": KEY}},
        {"base_url": URL, "model": {"provider": "custom", "api_key": KEY}},
        {"api_base": URL, "model": {"provider": "custom", "api_key": KEY}},
    ],
    ids=["model.api_base", "root base_url", "root api_base"],
)
@pytest.mark.parametrize("agent_helper", [True, False], ids=["agent-helper", "local"])
def test_every_endpoint_spelling_declares_the_managed_endpoint(
    installation, monkeypatch, managed, agent_helper
):
    if not agent_helper:
        agent_config = pytest.importorskip("hermes_cli.config")
        monkeypatch.delattr(agent_config, "_normalize_root_model_keys", raising=False)
    _manage(installation, managed)
    route = _route(URL, KEY, provider="custom")
    assert config.raise_for_custom_provider_route(route) is route
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(_route(OTHER, KEY, provider="custom"))


@pytest.mark.parametrize(
    "managed",
    [
        {"providers": {"deepseek": {"api_key": KEY}}},
        {"model": {"provider": "deepseek", "api_key": KEY}},
    ],
    ids=["provider-record", "model-block"],
)
def test_a_managed_record_without_an_endpoint_declares_the_providers_official_one(
    installation, managed
):
    _manage(installation, managed)
    route = _route("https://API.deepseek.com/v1/", KEY, provider="deepseek")
    assert config.raise_for_custom_provider_route(route) is route
    for elsewhere in (OTHER, "https://api.deepseek.com/v2", "", None):
        with pytest.raises(config.CustomProviderRouteError):
            config.raise_for_custom_provider_route(_route(elsewhere, KEY, provider="deepseek"))


@pytest.mark.parametrize(
    "provider, official",
    [
        ("openai", "https://api.openai.com/v1"),
        ("x-ai", "https://api.x.ai/v1"),
        ("grok", "https://api.x.ai/v1"),
        ("kimi", "https://api.moonshot.ai/v1"),
        ("moonshot", "https://api.moonshot.ai/v1"),
        ("glm", "https://api.z.ai/api/paas/v4"),
        ("z-ai", "https://api.z.ai/api/paas/v4"),
        ("qwen", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
        ("hf", "https://router.huggingface.co/v1"),
    ],
)
def test_a_provider_spelled_another_way_finds_its_official_endpoint(installation, provider, official):
    _manage(installation, {"providers": {provider: {"api_key": KEY}}})
    route = _route(official, KEY, provider=provider)
    assert config.raise_for_custom_provider_route(route) is route
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(_route(OTHER, KEY, provider=provider))


@pytest.mark.parametrize(
    "provider, official",
    [
        ("alibaba-coding", "https://coding-intl.dashscope.aliyuncs.com/v1"),
        ("alibaba_coding", "https://coding-intl.dashscope.aliyuncs.com/v1"),
        ("alibaba_coding_plan", "https://coding-intl.dashscope.aliyuncs.com/v1"),
        ("kimi-for-coding", "https://api.moonshot.ai/v1"),
        ("qwen-cli", "https://portal.qwen.ai/v1"),
    ],
)
def test_a_provider_named_by_an_alias_finds_its_official_endpoint(installation, provider, official):
    _manage(installation, {"providers": {provider: {"api_key": KEY}}})
    route = _route(official, KEY, provider=provider)
    assert config.raise_for_custom_provider_route(route) is route
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(_route(OTHER, KEY, provider=provider))


def test_a_provider_without_a_known_official_endpoint_needs_a_declared_one(installation):
    groq = "https://api.groq.com/openai/v1"
    _manage(installation, {"providers": {"groq": {"api_key": KEY}}})
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(_route(groq, KEY, provider="groq"))
    _manage(installation, {"providers": {"groq": {"api_key": KEY, "base_url": groq}}})
    route = _route(groq, KEY, provider="groq")
    assert config.raise_for_custom_provider_route(route) is route


def test_a_record_with_a_reference_endpoint_does_not_fall_back_to_the_official_one(
    installation, monkeypatch
):
    monkeypatch.setenv("FIXTURE_ENDPOINT", "https://api.deepseek.com/v1")
    _manage(
        installation,
        {"providers": {"deepseek": {"api_key": KEY, "base_url": "${FIXTURE_ENDPOINT}"}}},
    )
    with pytest.raises(config.CustomProviderRouteError):
        config.raise_for_custom_provider_route(
            _route("https://api.deepseek.com/v1", KEY, provider="deepseek")
        )


# ── one managed read per scope, and a managed file that cannot be read ───────


def test_a_scope_reads_the_managed_file_once_for_all_of_its_verdicts(installation, monkeypatch):
    _manage(installation, {"providers": {"openrouter": {"api_key": KEY, "base_url": URL}}})
    reads = []
    real_read = config._managed_scope_mapping

    def counted_read():
        reads.append(1)
        return real_read()

    monkeypatch.setattr(config, "_managed_scope_mapping", counted_read)
    with config.managed_provider_read_scope():
        # The managed file changes after the scope was entered: every verdict
        # inside the scope, a nested scope's too, keeps the read made at entry.
        write_yaml(installation.managed, {})
        with config.managed_provider_read_scope():
            for _ in range(3):
                with pytest.raises(config.CustomProviderRouteError):
                    config.raise_for_custom_provider_route(_route(OTHER, KEY))
            assert not config.managed_credential_allows(KEY, OTHER)
        with pytest.raises(config.CustomProviderRouteError):
            config.raise_for_custom_provider_route(_route(OTHER, KEY))
    assert len(reads) == 1
    assert getattr(config._thread_ctx, "managed_scope", None) is None
    # Outside the scope the next verdict reads the file as it is now.
    route = _route(OTHER, KEY)
    assert config.raise_for_custom_provider_route(route) is route


_DAMAGE = ["directory", "malformed", "not-a-mapping", "not-permitted"]


@contextlib.contextmanager
def _damaged_managed_file(installation, damage):
    """The managed file exists but cannot be read or parsed while the block runs."""
    installation.managed.unlink()
    if damage == "directory":
        installation.managed.mkdir()
    elif damage == "malformed":
        installation.managed.write_text("providers: [unclosed\n", encoding="utf-8")
    elif damage == "not-a-mapping":
        installation.managed.write_text("- a list\n", encoding="utf-8")
    else:
        installation.managed.parent.chmod(0)
    try:
        config.reload_config()
        config.invalidate_models_cache()
        yield
    finally:
        installation.managed.parent.chmod(0o755)


def _check_unreadable_routes(managed_key_elsewhere_allowed):
    # The profile's own keys: one from its config.yaml, one from its .env file.
    for own_key in ("profile-own-key", "fixture-only"):
        own = _route(OTHER, own_key, provider="custom")
        assert config.raise_for_custom_provider_route(own) is own
    for keyless in (None, "no-key-required"):
        route = _route(OTHER, keyless)
        assert config.raise_for_custom_provider_route(route) is route
    declared = _route(URL, KEY)
    assert config.raise_for_custom_provider_route(declared) is declared
    elsewhere = _route(OTHER, KEY)
    if managed_key_elsewhere_allowed:
        assert config.raise_for_custom_provider_route(elsewhere) is elsewhere
    else:
        with pytest.raises(config.CustomProviderRouteError) as excinfo:
            config.raise_for_custom_provider_route(elsewhere)
        assert excinfo.value.message == config._MANAGED_ROUTE_MESSAGE
        assert excinfo.value.reason == config.CUSTOM_ROUTE_NO_CREDENTIAL
        assert KEY not in str(excinfo.value) + excinfo.value.hint
    assert config.managed_credential_allows(KEY, OTHER) is managed_key_elsewhere_allowed
    assert config.managed_credential_allows("profile-own-key", OTHER)


@pytest.mark.parametrize("damage", _DAMAGE)
def test_an_unreadable_managed_file_is_judged_by_the_last_copy_this_process_read(
    installation, monkeypatch, damage
):
    monkeypatch.setattr(config, "_LAST_READABLE_MANAGED", {})
    write_yaml(
        installation.profile,
        {**SELECTION, "providers": {"mine": {"api_key": "profile-own-key", "base_url": OTHER}}},
    )
    _manage(installation, {"providers": {"openrouter": {"api_key": KEY, "base_url": URL}}})
    assert config.raise_for_custom_provider_route(_route(URL, KEY))  # this process reads the file
    with _damaged_managed_file(installation, damage):
        _check_unreadable_routes(managed_key_elsewhere_allowed=False)
        with config.managed_provider_read_scope():
            _check_unreadable_routes(managed_key_elsewhere_allowed=False)


@pytest.mark.parametrize("damage", _DAMAGE)
def test_an_unreadable_managed_file_never_read_before_holds_no_managed_credential(
    installation, monkeypatch, damage
):
    write_yaml(
        installation.profile,
        {**SELECTION, "providers": {"mine": {"api_key": "profile-own-key", "base_url": OTHER}}},
    )
    write_yaml(installation.managed, {"providers": {"openrouter": {"api_key": KEY, "base_url": URL}}})
    monkeypatch.setattr(config, "_LAST_READABLE_MANAGED", {})
    with _damaged_managed_file(installation, damage):
        _check_unreadable_routes(managed_key_elsewhere_allowed=True)
        with config.managed_provider_read_scope():
            _check_unreadable_routes(managed_key_elsewhere_allowed=True)


@pytest.mark.parametrize("recovers", [True, False], ids=["readable-again", "still-unreadable"])
def test_an_unreadable_managed_file_is_read_once_more_when_a_route_is_judged(
    installation, monkeypatch, recovers
):
    _manage(installation, {"providers": {"openrouter": {"api_key": KEY, "base_url": URL}}})
    monkeypatch.setattr(config, "_LAST_READABLE_MANAGED", {})
    reads = []
    real_read = config._managed_scope_mapping

    def flaky_read():
        reads.append(1)
        if len(reads) == 1 or not recovers:
            return config._UnreadableManagedConfig()
        return real_read()

    monkeypatch.setattr(config, "_managed_scope_mapping", flaky_read)
    with config.managed_provider_read_scope():
        for _ in range(3):
            route = _route(OTHER, KEY)
            if recovers:
                with pytest.raises(config.CustomProviderRouteError):
                    config.raise_for_custom_provider_route(route)
            else:
                assert config.raise_for_custom_provider_route(route) is route
    # One read when the scope is entered and one more for its verdicts.
    assert len(reads) == 2


# ── fallback routes get the same verdict as the primary route ──────────────


def _fallback_entry(provider, model="m1", base_url=None, api_key=None, key_env=None):
    """A fallback entry in the shape the streaming path hands the Agent."""
    return {
        "model": model,
        "provider": provider,
        "base_url": base_url,
        "api_key": api_key,
        "key_env": key_env,
    }


def _fallback_routes(installation, profile, managed, chain):
    write_yaml(installation.profile, profile)
    _manage(installation, managed)
    with config.managed_provider_read_scope(None):
        return config.managed_fallback_routes(chain)


@pytest.mark.parametrize(
    "profile, managed, entry",
    [
        (
            # The entry names its own endpoint for a provider whose managed key
            # is declared for another one.
            {"model": {"provider": "openrouter", "default": "m0"}},
            {"providers": {"openai-api": {"api_key": KEY, "base_url": URL}}},
            _fallback_entry("openai-api", base_url=OTHER),
        ),
        (
            {"model": {"provider": "openrouter", "default": "m0"}},
            {"providers": {"example-relay": {"api_key": KEY, "base_url": URL}}},
            _fallback_entry("example-relay", base_url=OTHER),
        ),
        (
            # The profile sets the provider's endpoint; the managed file holds
            # only its key.
            {
                "model": {"provider": "openrouter", "default": "m0"},
                "providers": {"deepseek": {"base_url": OTHER}},
            },
            {"providers": {"deepseek": {"api_key": KEY}}},
            _fallback_entry("deepseek"),
        ),
        (
            {
                "model": {"provider": "openrouter", "default": "m0"},
                "providers": {"example-relay": {"base_url": OTHER}},
            },
            {"providers": {"example-relay": {"api_key": KEY}}},
            _fallback_entry("example-relay"),
        ),
        (
            # A key-only managed record: its key at another endpoint.
            {"model": {"provider": "openrouter", "default": "m0"}},
            {"providers": {"deepseek": {"api_key": KEY}}},
            _fallback_entry("deepseek", base_url=OTHER, api_key=KEY),
        ),
    ],
    ids=[
        "entry-endpoint-builtin",
        "entry-endpoint-named",
        "profile-endpoint-builtin",
        "profile-endpoint-named",
        "key-only-record-elsewhere",
    ],
)
def test_a_fallback_route_that_would_carry_a_managed_key_elsewhere_is_left_out(
    installation, caplog, profile, managed, entry
):
    kept = _fallback_entry("custom", base_url=OTHER, api_key="profile-own")
    chain = [entry, kept]
    with caplog.at_level("WARNING"):
        allowed = _fallback_routes(installation, profile, managed, chain)
    assert allowed == [kept]
    assert KEY not in caplog.text


@pytest.mark.parametrize(
    "managed, entry",
    [
        (
            {"providers": {"example-relay": {"api_key": KEY, "base_url": URL}}},
            _fallback_entry("example-relay", base_url=URL),
        ),
        (
            {"providers": {"example-relay": {"api_key": KEY, "base_url": URL}}},
            _fallback_entry("example-relay"),
        ),
        (
            # A key-only managed record: the entry carries its key to the
            # provider's official endpoint, resolved or named by the entry.
            {"providers": {"deepseek": {"api_key": KEY}}},
            _fallback_entry("deepseek", api_key=KEY),
        ),
        (
            {"providers": {"deepseek": {"api_key": KEY}}},
            _fallback_entry("deepseek", base_url="https://API.deepseek.com/v1/", api_key=KEY),
        ),
        (
            {"providers": {"example-relay": {"api_key": KEY, "base_url": URL}}},
            _fallback_entry("custom", base_url=OTHER, api_key="profile-own"),
        ),
    ],
    ids=[
        "declared-endpoint",
        "record-endpoint",
        "official-endpoint",
        "named-official-endpoint",
        "own-key-and-server",
    ],
)
def test_a_fallback_route_that_keeps_a_managed_key_on_its_endpoint_stays_in_the_chain(
    installation, managed, entry
):
    profile = {"model": {"provider": "openrouter", "default": "m0"}}
    assert _fallback_routes(installation, profile, managed, [entry]) == [entry]


def test_without_managed_credentials_the_fallback_chain_is_unchanged(installation):
    chain = [_fallback_entry("example-relay", base_url=OTHER), _fallback_entry("deepseek")]
    profile = {"model": {"provider": "openrouter", "default": "m0"}}
    assert _fallback_routes(installation, profile, {}, chain) == chain


def _fallback_runtime_without_a_key(monkeypatch, outcome):
    """The Agent resolves a fallback entry to a runtime without a key, or to none."""
    runtime_provider = pytest.importorskip("hermes_cli.runtime_provider")

    def resolve(**kwargs):
        if outcome == "unresolved":
            raise RuntimeError("no runtime for this entry")
        return {
            "provider": kwargs.get("requested"),
            "api_mode": "chat_completions",
            "base_url": kwargs.get("explicit_base_url") or OTHER,
            "api_key": "",
        }

    monkeypatch.setattr(runtime_provider, "resolve_runtime_provider", resolve)


def _keyless_fallback(provider, endpoint, declared):
    """``(profile, managed, entry)`` for a fallback entry that names no key.

    ``endpoint`` says whether the profile's record or the entry writes the
    route's endpoint; ``declared`` makes the managed record declare it too.
    """
    profile = {"model": {"provider": "openrouter", "default": "m0"}}
    if endpoint == "profile":
        profile["providers"] = {provider: {"base_url": OTHER}}
        record = {"api_key": KEY, "base_url": OTHER} if declared else {"api_key": KEY}
        entry = _fallback_entry(provider)
    else:
        record = {"api_key": KEY, "base_url": URL}
        entry = _fallback_entry(provider, base_url=URL if declared else OTHER)
    return profile, {"providers": {provider: record}}, entry


_KEYLESS_FALLBACK_CASES = pytest.mark.parametrize(
    "provider, endpoint, outcome",
    [
        (provider, endpoint, outcome)
        for provider in ("azure-foundry", "example-relay")
        for endpoint in ("profile", "entry")
        for outcome in ("no-key", "unresolved")
    ],
)


@_KEYLESS_FALLBACK_CASES
def test_a_fallback_route_without_a_key_is_judged_by_the_key_the_agent_would_attach(
    installation, monkeypatch, caplog, provider, endpoint, outcome
):
    _fallback_runtime_without_a_key(monkeypatch, outcome)
    profile, managed, entry = _keyless_fallback(provider, endpoint, declared=False)
    kept = _fallback_entry("custom", base_url=OTHER, api_key="profile-own")
    with caplog.at_level("WARNING"):
        allowed = _fallback_routes(installation, profile, managed, [entry, kept])
    assert allowed == [kept]
    assert KEY not in caplog.text


@_KEYLESS_FALLBACK_CASES
def test_a_fallback_route_without_a_key_keeps_a_managed_key_on_its_declared_endpoint(
    installation, monkeypatch, provider, endpoint, outcome
):
    _fallback_runtime_without_a_key(monkeypatch, outcome)
    profile, managed, entry = _keyless_fallback(provider, endpoint, declared=True)
    assert _fallback_routes(installation, profile, managed, [entry]) == [entry]


# ── a keyless custom fallback on the main model's host ───────────────────────

MAIN = "https://main.invalid/v1"
MAIN_PROFILE = {"model": {"provider": "custom", "default": "m0", "base_url": MAIN}}


@pytest.mark.parametrize(
    "managed, entry_url",
    [
        ({"model": {"api_key": KEY}}, "https://main.invalid/v2"),
        ({"model": {"api_key": KEY}}, MAIN),
        ({"model": {"api_key": KEY}}, "https://MAIN.invalid:443/v2/"),
        ({"model": {"api_key": KEY, "base_url": MAIN}}, "https://main.invalid/v2"),
    ],
    ids=["other-path", "main-endpoint", "main-host-spelled-differently", "declared-for-the-main-endpoint"],
)
def test_a_keyless_custom_fallback_on_the_main_host_is_judged_by_the_main_key(
    installation, caplog, managed, entry_url
):
    entry = _fallback_entry("custom", base_url=entry_url)
    kept = _fallback_entry("custom", base_url=OTHER, api_key="profile-own")
    with caplog.at_level("WARNING"):
        allowed = _fallback_routes(installation, MAIN_PROFILE, managed, [entry, kept])
    assert allowed == [kept]
    assert KEY not in caplog.text


@pytest.mark.parametrize(
    "profile, managed, entry",
    [
        # Another host, scheme or port.
        (MAIN_PROFILE, {"model": {"api_key": KEY}}, _fallback_entry("custom", base_url="https://other-host.invalid/v2")),
        (MAIN_PROFILE, {"model": {"api_key": KEY}}, _fallback_entry("custom", base_url="http://main.invalid/v2")),
        (MAIN_PROFILE, {"model": {"api_key": KEY}}, _fallback_entry("custom", base_url="https://main.invalid:8443/v2")),
        # The managed file declares the main endpoint for its key.
        (MAIN_PROFILE, {"model": {"api_key": KEY, "base_url": MAIN}}, _fallback_entry("custom", base_url=MAIN)),
        # The entry carries its own key.
        (
            MAIN_PROFILE,
            {"model": {"api_key": KEY}},
            _fallback_entry("custom", base_url="https://main.invalid/v2", api_key="profile-own"),
        ),
        (
            MAIN_PROFILE,
            {"model": {"api_key": KEY}},
            _fallback_entry("custom", base_url="https://main.invalid/v2", key_env="FIXTURE_RELAY_KEY"),
        ),
        # The main key is the profile's own.
        (
            {"model": {**MAIN_PROFILE["model"], "api_key": "profile-main-key"}},
            {"providers": {"example-relay": {"api_key": KEY, "base_url": URL}}},
            _fallback_entry("custom", base_url="https://main.invalid/v2"),
        ),
    ],
    ids=[
        "other-host",
        "other-scheme",
        "other-port",
        "declared-main-endpoint",
        "entry-own-key",
        "entry-key-env",
        "profile-own-main-key",
    ],
)
def test_a_custom_fallback_the_main_key_rule_allows_stays_in_the_chain(installation, profile, managed, entry):
    assert _fallback_routes(installation, profile, managed, [entry]) == [entry]


# ── a route without a key is judged by the key the Agent would attach ──────


def _profile_endpoint_managed_key(installation, provider, managed_record=None):
    """The profile sets ``provider``'s endpoint; the managed file holds its key."""
    write_yaml(
        installation.profile,
        {
            "model": {"provider": provider, "default": "m1"},
            "providers": {provider: {"base_url": OTHER}},
        },
    )
    _manage(installation, {"providers": {provider: managed_record or {"api_key": KEY}}})


@pytest.mark.parametrize("provider", ["azure-foundry", "example-relay"])
def test_a_route_without_a_key_is_judged_by_the_key_the_agent_would_attach(
    installation, provider
):
    _profile_endpoint_managed_key(installation, provider)
    for scope in (contextlib.nullcontext(), config.managed_provider_read_scope(None)):
        with scope:
            for key, url in ((None, OTHER), ("", OTHER), (None, None)):
                with pytest.raises(config.CustomProviderRouteError) as excinfo:
                    config.raise_for_custom_provider_route(
                        {"provider": provider, "base_url": url, "api_key": key}
                    )
                assert KEY not in str(excinfo.value) + excinfo.value.hint


@pytest.mark.parametrize("url", [URL, None])
def test_a_route_without_a_key_keeps_a_managed_key_on_its_declared_endpoint(installation, url):
    write_yaml(installation.profile, {"model": {"provider": "azure-foundry", "default": "m1"}})
    _manage(installation, {"providers": {"azure-foundry": {"api_key": KEY, "base_url": URL}}})
    route = {"provider": "azure-foundry", "base_url": url, "api_key": None}
    with config.managed_provider_read_scope(None):
        assert config.raise_for_custom_provider_route(route) is route


def test_a_route_without_a_key_keeps_the_profiles_own_record(installation):
    write_yaml(
        installation.profile,
        {
            "model": {"provider": "azure-foundry", "default": "m1"},
            "providers": {"azure-foundry": {"base_url": OTHER, "api_key": "profile-own"}},
        },
    )
    _manage(installation, {"providers": {"example-relay": {"api_key": KEY, "base_url": URL}}})
    route = {"provider": "azure-foundry", "base_url": OTHER, "api_key": None}
    with config.managed_provider_read_scope(None):
        assert config.raise_for_custom_provider_route(route) is route


def test_the_streaming_bundle_without_a_key_is_judged_by_the_key_the_agent_would_attach(
    installation,
):
    from api import streaming

    _profile_endpoint_managed_key(installation, "azure-foundry")
    runtime = {"provider": "azure-foundry", "base_url": OTHER, "api_key": None}
    with config.managed_provider_read_scope(None):
        bundle = streaming._resolve_runtime_connection_bundle(
            "azure-foundry", None, OTHER, runtime,
            profile_name=None, custom_provider_lookup="azure-foundry",
        )
        assert KEY not in repr(bundle)
        with pytest.raises(config.CustomProviderRouteError):
            config.raise_for_custom_provider_route(bundle)


@pytest.mark.parametrize("declared", [False, True], ids=["profile-endpoint", "declared-endpoint"])
def test_a_sync_chat_without_a_key_is_judged_by_the_key_the_agent_would_attach(
    installation, monkeypatch, tmp_path, declared
):
    if declared:
        write_yaml(installation.profile, {"model": {"provider": "azure-foundry", "default": "m1"}})
        _manage(installation, {"providers": {"azure-foundry": {"api_key": KEY, "base_url": URL}}})
    else:
        _profile_endpoint_managed_key(installation, "azure-foundry")
    status, kind, constructed = chat_as(monkeypatch, tmp_path, "m1", "azure-foundry")
    if declared:
        assert status == 200, (status, kind)
        assert len(constructed) == 1
    else:
        assert (status, kind) == (400, "custom_provider_unroutable")
        assert constructed == []


# A keyless endpoint keeps the "no key" placeholder the route had before managed
# records were read here; a record the profile declares itself keeps WebUI's own.
LOCAL_SERVER = "http://127.0.0.1:9/v1"


@pytest.mark.parametrize("provider", ["vllm", "deep-infra"])
def test_a_keyless_endpoint_from_the_managed_file_reaches_the_agent_as_no_key_required(
    installation, monkeypatch, tmp_path, provider
):
    write_yaml(installation.profile, {"model": {"provider": provider, "default": "m1"}})
    _manage(installation, {"providers": {provider: {"base_url": LOCAL_SERVER}}})
    status, kind, constructed = chat_as(monkeypatch, tmp_path, "m1", provider)
    assert (status, kind) == (200, None)
    assert constructed == [("m1", LOCAL_SERVER, "no-key-required")]


@pytest.mark.parametrize("provider", ["vllm", "deep-infra"])
def test_a_keyless_endpoint_the_profile_declares_keeps_its_placeholder(
    installation, monkeypatch, tmp_path, provider
):
    write_yaml(
        installation.profile,
        {
            "model": {"provider": provider, "default": "m1"},
            "providers": {provider: {"base_url": LOCAL_SERVER}},
        },
    )
    _manage(installation, {"providers": {"example-relay": {"api_key": KEY, "base_url": URL}}})
    status, kind, constructed = chat_as(monkeypatch, tmp_path, "m1", provider)
    assert (status, kind) == (200, None)
    assert constructed == [("m1", LOCAL_SERVER, config.KEYLESS_CUSTOM_API_KEY)]
