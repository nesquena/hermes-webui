"""#9591: the main Settings save compares providers by identity, not spelling.

The Settings picker lists the saved endpoint under its resolved provider id:
``provider: claude`` is shown in the ``anthropic`` group and ``provider: ollama``
(which the Agent aliases to ``custom``) in the generic ``custom`` group. The page
posts that group id with the picked model. A pick from that group is the saved
provider, so the save keeps the stored spelling and ``model.base_url``; only a
real provider change drops the old provider's ``base_url`` (#4728).

A real provider change also drops the previous provider's saved ``api_key``
override, before the request's own advanced options are applied.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

import api.config as config
from api.config import set_hermes_default_model

PROXY_URL = "https://proxy.example.test/v1"
RELAY_URL = "https://relay.example.test/v1"
GATEWAY_URL = "https://gateway.example.test/v1"
OLLAMA_URL = "http://127.0.0.1:11434/v1"
PAGE_ADVANCED = {"extra_body": {}, "api_key": "", "api_key_clear": False}


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    old_cache = config._available_models_cache
    old_cache_ts = config._available_models_cache_ts
    path = tmp_path / "config.yaml"
    monkeypatch.setattr(config, "_get_config_path", lambda: Path(str(path)))
    yield path
    monkeypatch.undo()
    config.reload_config()
    config._available_models_cache = old_cache
    config._available_models_cache_ts = old_cache_ts


@pytest.fixture
def ollama_aliases_to_custom(monkeypatch):
    """The Agent's alias table maps ``ollama`` to ``custom``; pin it so the
    result doesn't depend on whether hermes_cli is importable here."""
    real_alias = config._resolve_provider_alias

    def _alias(name):
        if str(name or "").strip().lower() == "ollama":
            return "custom"
        return real_alias(name)

    monkeypatch.setattr(config, "_resolve_provider_alias", _alias)


def _write(path, data):
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    config.reload_config()
    config.invalidate_models_cache()


def _block(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))["model"]


def _ollama_shape(base_url=OLLAMA_URL, **model_extra):
    """The config the Ollama setup writes (api/onboarding.py)."""
    return {
        "model": {"provider": "ollama", "default": "llama3.1:8b", "base_url": base_url, **model_extra},
        "providers": {"ollama": {"base_url": base_url}},
    }


def _relay(api_key=None):
    entry = {"name": "relay", "base_url": RELAY_URL, "models": ["relay-model", "relay-model-2"]}
    if api_key:
        entry["api_key"] = api_key
    return entry


# ── same provider, other spelling ────────────────────────────────────────────


def test_ollama_pick_from_custom_group_keeps_ollama_and_base_url(config_file, ollama_aliases_to_custom):
    _write(config_file, _ollama_shape())
    result = set_hermes_default_model("qwen2.5:7b", provider="custom")
    assert _block(config_file) == {"provider": "ollama", "default": "qwen2.5:7b", "base_url": OLLAMA_URL}
    assert result["provider"] == "ollama"


def test_claude_proxy_pick_of_other_anthropic_model_keeps_claude_and_base_url(config_file):
    _write(config_file, {"model": {"provider": "claude", "default": "claude-sonnet-4.5", "base_url": PROXY_URL}})
    set_hermes_default_model("claude-opus-4.6", provider="anthropic")
    assert _block(config_file) == {"provider": "claude", "default": "claude-opus-4.6", "base_url": PROXY_URL}


def test_alias_spelling_in_the_request_is_the_saved_provider(config_file):
    _write(config_file, {"model": {"provider": "anthropic", "default": "claude-sonnet-4.5", "base_url": PROXY_URL}})
    set_hermes_default_model("claude-opus-4.6", provider="claude")
    assert _block(config_file) == {"provider": "anthropic", "default": "claude-opus-4.6", "base_url": PROXY_URL}


def test_same_model_resave_with_group_id_is_unchanged(config_file, ollama_aliases_to_custom):
    data = _ollama_shape(api_key="DUMMYKEY-O")
    _write(config_file, data)
    set_hermes_default_model("llama3.1:8b", provider="custom")
    assert _block(config_file) == data["model"]


def test_same_model_resave_with_stored_spelling_is_unchanged(config_file):
    data = _ollama_shape(api_key="DUMMYKEY-O")
    _write(config_file, data)
    set_hermes_default_model("llama3.1:8b", provider="ollama")
    assert _block(config_file) == data["model"]


def test_bare_custom_endpoint_of_a_named_provider_keeps_saved_pair(config_file):
    """The picker lists a bare ``custom`` endpoint that is a named record's URL
    under that record's group (``custom:relay``)."""
    _write(config_file, {
        "model": {"provider": "custom", "default": "relay-model", "base_url": RELAY_URL, "api_key": "DUMMYKEY-P"},
        "custom_providers": [_relay()],
    })
    set_hermes_default_model("relay-model-2", provider="custom:relay")
    assert _block(config_file) == {
        "provider": "custom", "default": "relay-model-2", "base_url": RELAY_URL, "api_key": "DUMMYKEY-P",
    }


def _gateway_config():
    """Two named records on one URL (#7176): the picker groups the saved
    endpoint under the record that owns the saved default model."""
    return {
        "model": {"provider": "custom", "default": "model-b", "base_url": GATEWAY_URL, "api_key": "DUMMYKEY-G"},
        "custom_providers": [
            {"name": "gw-a", "base_url": GATEWAY_URL, "models": ["model-a"]},
            {"name": "gw-b", "base_url": GATEWAY_URL, "models": ["model-b", "model-b2"]},
        ],
    }


def test_shared_url_pick_from_saved_records_group_is_same_provider(config_file):
    _write(config_file, _gateway_config())
    set_hermes_default_model("model-b2", provider="custom:gw-b")
    assert _block(config_file) == {
        "provider": "custom", "default": "model-b2", "base_url": GATEWAY_URL, "api_key": "DUMMYKEY-G",
    }


def test_shared_url_pick_from_other_records_group_is_a_switch(config_file):
    _write(config_file, _gateway_config())
    set_hermes_default_model("@custom:gw-a:model-a", provider="custom:gw-a")
    assert _block(config_file) == {"provider": "custom:gw-a", "default": "model-a", "base_url": GATEWAY_URL}


def test_shared_url_pick_of_unlisted_model_keeps_the_saved_records_route(config_file):
    """A live-listed model that neither record names: a bare ``custom`` would
    route it to the first record on the URL, so the save names the record."""
    _write(config_file, _gateway_config())
    set_hermes_default_model("model-live", provider="custom:gw-b")
    assert _block(config_file) == {
        "provider": "custom:gw-b", "default": "model-live", "base_url": GATEWAY_URL, "api_key": "DUMMYKEY-G",
    }
    assert config.resolve_model_provider("model-live")[1] == "custom:gw-b"


def test_aliased_saved_provider_on_a_named_records_url_switching_to_that_record(
    config_file, ollama_aliases_to_custom,
):
    """``ollama`` saved on the URL a named record also uses: a pick from the
    record's group is that record, with its own connection, not the saved one."""
    _write(config_file, {
        "model": {"provider": "ollama", "default": "llama3.1:8b", "base_url": RELAY_URL, "api_key": "DUMMYKEY-O"},
        "providers": {"ollama": {"base_url": RELAY_URL}},
        "custom_providers": [_relay(api_key="DUMMYKEY-R")],
    })
    set_hermes_default_model("relay-model", provider="custom:relay")
    block = _block(config_file)
    assert block["provider"] == "custom:relay"
    assert block["default"] == "relay-model"
    assert "api_key" not in block


# ── shapes that already keep their URL ───────────────────────────────────────


def test_lmstudio_shape_unchanged(config_file):
    _write(config_file, {
        "model": {"provider": "lmstudio", "default": "llama3.1:8b", "base_url": "http://127.0.0.1:1234/v1"},
        "providers": {"lmstudio": {"base_url": "http://127.0.0.1:1234/v1"}},
    })
    set_hermes_default_model("qwen2.5:7b", provider="lmstudio")
    assert _block(config_file) == {
        "provider": "lmstudio", "default": "qwen2.5:7b", "base_url": "http://127.0.0.1:1234/v1",
    }


def test_legacy_local_spelling_keeps_url_and_is_rewritten_to_custom(config_file):
    _write(config_file, {"model": {"provider": "local", "default": "llama3.1:8b", "base_url": OLLAMA_URL}})
    set_hermes_default_model("qwen2.5:7b", provider="custom")
    assert _block(config_file) == {"provider": "custom", "default": "qwen2.5:7b", "base_url": OLLAMA_URL}


# ── real provider switches (#4728) ───────────────────────────────────────────


def test_switch_openai_with_url_to_anthropic_drops_url(config_file):
    _write(config_file, {"model": {"provider": "openai", "default": "gpt-5.4-mini", "base_url": "https://api.openai.com/v1"}})
    set_hermes_default_model("claude-sonnet-4.5", provider="anthropic", advanced=dict(PAGE_ADVANCED))
    assert _block(config_file) == {"provider": "anthropic", "default": "claude-sonnet-4.5"}


def test_switch_from_ollama_to_named_custom_provider_gets_its_own_url(config_file, ollama_aliases_to_custom):
    _write(config_file, {**_ollama_shape(), "custom_providers": [_relay()]})
    set_hermes_default_model("@custom:relay:relay-model", provider="custom:relay")
    assert _block(config_file) == {"provider": "custom:relay", "default": "relay-model", "base_url": RELAY_URL}


def test_switch_to_openai_keeps_the_openai_default_url_rule(config_file):
    _write(config_file, {"model": {"provider": "anthropic", "default": "claude-sonnet-4.5", "base_url": PROXY_URL}})
    set_hermes_default_model("gpt-5.4-mini", provider="openai")
    block = _block(config_file)
    assert (block["provider"], block["base_url"]) == ("openai", "https://api.openai.com/v1")


# ── ${VAR} references (#8032) ────────────────────────────────────────────────


def test_env_ref_base_url_kept_on_same_provider_pick(config_file, monkeypatch, ollama_aliases_to_custom):
    monkeypatch.setenv("HERMES_TEST_9591_URL", OLLAMA_URL)
    _write(config_file, _ollama_shape(base_url="${HERMES_TEST_9591_URL}"))
    set_hermes_default_model("qwen2.5:7b", provider="custom")
    assert _block(config_file) == {
        "provider": "ollama", "default": "qwen2.5:7b", "base_url": "${HERMES_TEST_9591_URL}",
    }


def test_env_ref_provider_kept_on_same_provider_pick(config_file, monkeypatch):
    monkeypatch.setenv("HERMES_TEST_9591_PROVIDER", "claude")
    _write(config_file, {"model": {
        "provider": "${HERMES_TEST_9591_PROVIDER}", "default": "claude-sonnet-4.5", "base_url": PROXY_URL,
    }})
    set_hermes_default_model("claude-opus-4.6", provider="anthropic")
    assert _block(config_file) == {
        "provider": "${HERMES_TEST_9591_PROVIDER}", "default": "claude-opus-4.6", "base_url": PROXY_URL,
    }


# ── the saved api_key override follows the provider ──────────────────────────


@pytest.mark.parametrize("relay_key", [None, "DUMMYKEY-R"], ids=["relay-without-key", "relay-with-key"])
def test_provider_switch_drops_previous_saved_api_key_override(config_file, relay_key):
    _write(config_file, {
        "model": {"provider": "anthropic", "default": "claude-sonnet-4.5", "api_key": "DUMMYKEY-P"},
        "custom_providers": [_relay(relay_key)],
    })
    set_hermes_default_model("@custom:relay:relay-model", provider="custom:relay")
    assert _block(config_file) == {"provider": "custom:relay", "default": "relay-model", "base_url": RELAY_URL}


def test_provider_switch_keeps_api_key_sent_with_the_same_save(config_file):
    _write(config_file, {
        "model": {"provider": "anthropic", "default": "claude-sonnet-4.5", "api_key": "DUMMYKEY-P"},
        "custom_providers": [_relay()],
    })
    set_hermes_default_model(
        "@custom:relay:relay-model", provider="custom:relay", advanced=dict(PAGE_ADVANCED, api_key="DUMMYKEY-NEW"),
    )
    assert _block(config_file)["api_key"] == "DUMMYKEY-NEW"


@pytest.mark.parametrize(
    ("model_block", "extra", "picked", "group"),
    [
        ({"provider": "anthropic", "default": "claude-sonnet-4.5"}, {}, "claude-opus-4.6", "anthropic"),
        ({"provider": "claude", "default": "claude-sonnet-4.5", "base_url": PROXY_URL}, {}, "claude-opus-4.6", "anthropic"),
        (
            {"provider": "ollama", "default": "llama3.1:8b", "base_url": OLLAMA_URL},
            {"providers": {"ollama": {"base_url": OLLAMA_URL}}},
            "qwen2.5:7b",
            "custom",
        ),
    ],
    ids=["anthropic", "claude-in-anthropic-group", "ollama-in-custom-group"],
)
def test_same_provider_save_keeps_saved_api_key(
    config_file, ollama_aliases_to_custom, model_block, extra, picked, group
):
    _write(config_file, {"model": {**model_block, "api_key": "DUMMYKEY-S"}, **extra})
    set_hermes_default_model(picked, provider=group, advanced=dict(PAGE_ADVANCED))
    block = _block(config_file)
    assert block["api_key"] == "DUMMYKEY-S"
    assert block["provider"] == model_block["provider"]
    assert block.get("base_url") == model_block.get("base_url")


def test_switch_openai_with_key_to_anthropic_drops_key(config_file):
    _write(config_file, {"model": {
        "provider": "openai", "default": "gpt-5.4-mini", "base_url": "https://api.openai.com/v1", "api_key": "DUMMYKEY-O",
    }})
    set_hermes_default_model("claude-sonnet-4.5", provider="anthropic", advanced=dict(PAGE_ADVANCED))
    assert _block(config_file) == {"provider": "anthropic", "default": "claude-sonnet-4.5"}


def test_env_ref_api_key_kept_on_same_provider_save(config_file, monkeypatch):
    monkeypatch.setenv("HERMES_TEST_9591_KEY", "DUMMYKEY-ENV")
    _write(config_file, {"model": {
        "provider": "claude", "default": "claude-sonnet-4.5", "base_url": PROXY_URL, "api_key": "${HERMES_TEST_9591_KEY}",
    }})
    set_hermes_default_model("claude-opus-4.6", provider="anthropic", advanced=dict(PAGE_ADVANCED))
    assert _block(config_file)["api_key"] == "${HERMES_TEST_9591_KEY}"


def test_env_ref_api_key_dropped_on_provider_switch(config_file, monkeypatch):
    monkeypatch.setenv("HERMES_TEST_9591_KEY", "DUMMYKEY-ENV")
    _write(config_file, {
        "model": {"provider": "anthropic", "default": "claude-sonnet-4.5", "api_key": "${HERMES_TEST_9591_KEY}"},
        "custom_providers": [_relay()],
    })
    set_hermes_default_model("@custom:relay:relay-model", provider="custom:relay", advanced=dict(PAGE_ADVANCED))
    assert "api_key" not in _block(config_file)


# ── end to end: post the group the real picker lists the model under ────────


class _ModelsEndpoint(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"object": "list", "data": [{"id": "llama3.1:8b"}, {"id": "qwen2.5:7b"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002 - BaseHTTPRequestHandler signature
        pass


@pytest.fixture
def local_endpoint():
    server = HTTPServer(("127.0.0.1", 0), _ModelsEndpoint)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    server.shutdown()
    server.server_close()


def _picker_group_for(model_id):
    config.invalidate_models_cache()
    catalog = config.get_available_models()
    for group in catalog.get("groups", []):
        ids = [str(m.get("id") or "") for m in group.get("models", [])]
        if model_id in ids:
            return group.get("provider_id"), catalog.get("active_provider")
    raise AssertionError(f"{model_id} not listed by the picker")


def test_ollama_shape_pick_from_the_pickers_own_group_keeps_base_url(config_file, local_endpoint):
    _write(config_file, _ollama_shape(base_url=local_endpoint))
    group, active = _picker_group_for("qwen2.5:7b")
    assert group == active  # the endpoint's models are listed under the saved provider's group

    set_hermes_default_model("qwen2.5:7b", provider=group)

    assert _block(config_file) == {"provider": "ollama", "default": "qwen2.5:7b", "base_url": local_endpoint}
    assert _picker_group_for("qwen2.5:7b") == (group, active)
