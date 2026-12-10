"""Managed provider routing survives the Agent removing pinned leaves on save."""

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


def test_managed_wins_per_leaf(installation, monkeypatch, tmp_path):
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
    assert chat(monkeypatch, tmp_path) == (200, None, [(MODEL, URL, "fixture-only")])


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

    outer = tmp_path / "outside-profile.yaml"
    write_yaml(outer, provider_config("outer-only"))
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(outer))
    named = installation.home / "profiles" / "named"
    named.mkdir(parents=True)
    profile_path = named / "config.yaml"
    write_yaml(profile_path, provider_config("named-one"))
    write_yaml(installation.managed, {"providers": {"example-relay": {"api": URL}}})

    profiles.set_request_profile("named")
    try:
        before = catalog().get(PID, [])
        assert "named-one" in before and "outer-only" not in before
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
    status, result_type, constructed = chat(monkeypatch, tmp_path)
    assert (status, result_type, constructed) == (
        400,
        "custom_provider_unroutable",
        [],
    )
    assert sent == []
    assert "managed-fixture-only" not in repr(sent)
    assert "managed-fixture-only" not in repr(constructed)


@pytest.mark.parametrize("foreign_endpoint", [True, False], ids=["foreign", "own"])
def test_managed_key_cmd_respects_the_record_endpoint(
    installation, monkeypatch, tmp_path, foreign_endpoint
):
    token_source = object()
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
        assert sent == []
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
        assert config._managed_record_allows_destination(
            bundle["record"], URL, origin=bundle["record_origin"]
        )
        assert not config._managed_record_allows_destination(
            bundle["record"], "https://other.invalid/v1", origin=bundle["record_origin"]
        )


@pytest.mark.parametrize(
    "api_key", ["314159", 314159, 3.25, True, False, 0],
    ids=["quoted", "integer", "float", "true", "false", "zero"],
)
def test_managed_scalar_keys_respect_the_endpoint_pin(installation, api_key):
    write_yaml(
        installation.managed,
        {"providers": {"example-relay": {"api": URL, "api_key": api_key}}},
    )
    # Exercise the resolved key and the record pin without constructing a client.
    with config.managed_provider_read_scope():
        bundle = config.resolve_custom_provider_bundle(PID)
        assert bundle is not None
        assert bundle["api_key"] == str(api_key)
        assert bundle["base_url"] == URL
        assert config._managed_record_allows_destination(
            bundle["record"], URL, origin=bundle["record_origin"]
        )
        assert not config._managed_record_allows_destination(
            bundle["record"], None, origin=bundle["record_origin"]
        )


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
    allows_destination = config._managed_record_allows_destination

    def deny_fixture_destination(record, base_url, *, origin=None):
        if base_url == URL:
            checks.append(base_url)
            return False
        return allows_destination(record, base_url, origin=origin)

    def fake_open(req, **kwargs):
        attempts.append(req.full_url)
        return BytesIO(b'{"data": [{"id": "discovered-offline"}]}')

    monkeypatch.setattr(config, "_managed_record_allows_destination", deny_fixture_destination)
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
    """The catalog probe binds the managed rule by the SELECTED mapping key.

    A profile may spell any ``provider_key`` on its own record and point that
    record's ``api`` anywhere. Reading the record's ``provider_key`` for the
    destination lookup made the lookup miss, so an administrator-owned
    credential was probed against the profile's endpoint. The catalog must
    resolve the real ``providers:`` key the way chat resolution does.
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


def test_catalog_key_cmd_form_binds_by_selected_key(installation, monkeypatch):
    """A ``key_cmd`` managed credential is bound by the same selected key."""
    from io import BytesIO
    from urllib import request

    monkeypatch.setattr(
        config,
        "_custom_record_key_cmd_provider",
        lambda *_args, **_kwargs: "cmd-token",
    )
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
    assert sent == []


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

    assert MODEL in catalog().get(PID, [])
    status, _result_type, _constructed = chat(monkeypatch, tmp_path)
    # Controlled answer either way: 200 when the profile record is still
    # routable in the unexpanded view, 400 custom_provider_unroutable when the
    # cycle leaves it unresolvable. Never a raise.
    assert status in (200, 400)


# ── round-5 review (head 09743233): three blocking items ─────────────────────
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


# Blocking 1 — the rule must sit where every chat bundle passes, not below the
# `custom:<name>` early return in _custom_provider_runtime_bundle_with_provenance.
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


# Blocking 2 — a ${...} anywhere in the value must not switch the rule off for
# the rest of it.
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


# Blocking 3 — a profile row naming a managed key keeps its own route; the
# record's own `provider_key` field must not stand in for a selected origin.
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


# Greptile P1 on bb94c4eb3 — the chokepoint check must judge the record the route
# actually selected, not one re-derived from the rewritten provider name.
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
# A managed record may hold only a credential: its provider's default endpoint
# must stay routable while a profile-supplied endpoint stays refused. Route
# resolution normalises the provider name before building the bundle, so the
# binding check must match the record the route resolved to, not the literal
# spelling the profile or the session happens to carry.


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
    """A record with a managed key and no endpoint must not refuse the default.

    The provider's own default endpoint is routable for such a record; the
    empty endpoint set used to refuse it, turning every chat on that provider
    into a 400.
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
    """Route resolution normalises the provider name; the rule must follow it.

    The managed key is bound to the endpoint its record declares, whatever
    spelling the profile or the session uses for the same provider. The key
    must never reach the profile-supplied endpoint.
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


# ── round-6 review: the empty-endpoint exception must compare URLs, not names ──
#
# A managed record may hold only a credential, and its provider's default route
# must stay usable. The exception that keeps that default route must not be
# steered by the provider SPELLING: route resolution rewrites names
# (``local`` -> ``custom``, alias and case folding), so a check that compares
# the profile's spelling with the resolved record name lets the profile URL
# through under a different spelling and the managed key follows it.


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

    The managed record supplies the runtime key and declares no endpoint, so
    the only routable endpoint is the provider's own default. A ``model.base_url``
    the profile wrote is not that default, whatever the provider is called.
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
    assert status != 200, (status, constructed)
    assert constructed == []
    assert KEY not in repr(constructed)


def test_the_empty_endpoint_exception_compares_the_resolved_url_not_the_name(
    installation,
):
    """Direct predicate check: same spellings differ by URL, different spellings agree.

    ``model.provider`` is deliberately a spelling the resolver rewrites, so a
    name comparison would allow the profile URL. The predicate must refuse on
    the URL and allow the provider default.
    """
    write_yaml(
        installation.profile,
        {"model": {"provider": "local", "base_url": OTHER, "default": "m1"}},
    )
    write_yaml(installation.managed, {"providers": {"custom": {"api_key": KEY}}})
    config.reload_config()
    config.invalidate_models_cache()
    with config.managed_provider_read_scope(None):
        record = config._get_providers_cfg().get("custom")
        assert (
            config._managed_record_allows_destination(record, OTHER, origin="custom")
            is False
        )
        assert (
            config._managed_record_allows_destination(
                record, "https://api.example.invalid/v1", origin="custom"
            )
            is True
        )
