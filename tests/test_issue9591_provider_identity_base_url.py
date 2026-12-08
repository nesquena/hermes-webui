"""#9591: a Settings save from the group that lists a saved alias spelling keeps it.

The model picker lists the saved endpoint under the catalog's active provider,
``_resolve_configured_provider_id`` of the saved ``model.provider``. With the
Agent's alias table that is ``custom`` for ``ollama``, ``vllm`` and ``local``
(WebUI's own table also has ``local``). The page posts that group id with the
picked model. When the posted id is ``custom`` and the saved spelling is one of
those three, the save keeps the saved spelling, so it takes the same-provider
path: ``model.base_url`` and ``model.api_key`` stay as stored and only the
default model changes.

Everything else is master's behaviour: identical spellings, named
``custom:<name>`` groups, real switches (#4728), a pick from a separate
``providers.ollama`` group (test_issue9591_ollama_group_is_a_switch.py), and a
saved ``claude`` picked from the ``anthropic`` group.
"""

import io
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml

import api.config as config

PROXY_URL = "https://proxy.example.test/v1"
RELAY_URL = "https://relay.example.test/v1"
OLLAMA_URL = "http://127.0.0.1:11434/v1"
PAGE_ADVANCED = {"extra_body": {}, "api_key": "", "api_key_clear": False}
SAVED_KEY = "DUMMYKEY-SAVED"


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    import api.routes as routes

    old_cache = config._available_models_cache
    old_cache_ts = config._available_models_cache_ts
    path = tmp_path / "config.yaml"

    def _path():
        return Path(str(path))

    monkeypatch.setattr(config, "_get_config_path", _path)
    monkeypatch.setattr(routes, "_get_config_path", _path)
    yield path
    monkeypatch.undo()
    config.reload_config()
    config._available_models_cache = old_cache
    config._available_models_cache_ts = old_cache_ts


def _agent_alias_table(real_alias):
    """The installed Agent's table maps the local servers to ``custom``."""

    def _alias(name):
        key = str(name or "").strip().lower()
        if key in {"ollama", "vllm", "local"}:
            return "custom"
        if key in {"grok", "x-ai", "x.ai"}:
            return "xai"
        return real_alias(name)

    return _alias


def _webui_only_alias_table(name):
    """``_resolve_provider_alias`` when hermes_cli is not importable."""
    if not name:
        return name
    return config._PROVIDER_ALIASES.get(str(name).strip().lower(), name)


@pytest.fixture
def agent_aliases(monkeypatch):
    monkeypatch.setattr(config, "_resolve_provider_alias", _agent_alias_table(config._resolve_provider_alias))


@pytest.fixture(params=["agent", "webui-only"])
def alias_table(request, monkeypatch):
    """Run with the Agent's alias table and with WebUI's own (no Agent)."""
    if request.param == "agent":
        alias = _agent_alias_table(_webui_only_alias_table)
    else:
        alias = _webui_only_alias_table
        # Really no Agent: an importable one would still build the picker
        # groups, so hide hermes_cli and every submodule already loaded.
        for name in [m for m in list(sys.modules) if m == "hermes_cli" or m.startswith("hermes_cli.")]:
            monkeypatch.setitem(sys.modules, name, None)
        monkeypatch.setitem(sys.modules, "hermes_cli", None)
    monkeypatch.setattr(config, "_resolve_provider_alias", alias)
    return request.param


def _write(path, data):
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    config.reload_config()
    config.invalidate_models_cache()


def _block(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))["model"]


class _FakeHandler:
    """Minimal request handler for routes.handle_post."""

    def __init__(self, body):
        data = json.dumps(body).encode("utf-8")
        self.status = None
        self.sent_headers = []
        self.body = bytearray()
        self.wfile = self
        self.rfile = io.BytesIO(data)
        self.headers = {"Content-Length": str(len(data))}
        self.request = None
        self.client_address = ("127.0.0.1", 0)

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.sent_headers.append((name, value))

    def end_headers(self):
        pass

    def write(self, data):
        self.body.extend(data)

    def json_body(self):
        return json.loads(bytes(self.body).decode("utf-8"))


def post_default_model(model, provider, advanced=None):
    """POST /api/default-model the way the Settings page does."""
    from api.routes import handle_post

    body = {"model": model, "provider": provider}
    if advanced is not None:
        body["advanced"] = advanced
    handler = _FakeHandler(body)
    handle_post(handler, urlparse("http://127.0.0.1/api/default-model"))
    assert handler.status == 200, handler.json_body()
    return handler.json_body()


def _route(path):
    """The written provider, model and Base URL (the rows that decide where
    the next chat goes)."""
    block = dict(_block(path))
    block.pop("api_key", None)
    return block


def _catalog_group():
    """The group id the catalog lists the saved endpoint under."""
    return config._static_models_catalog_without_live_probes()["active_provider"]


def _saved(provider, base_url=OLLAMA_URL, default="llama3.1:8b", **extra):
    return {"model": {"provider": provider, "default": default, "base_url": base_url, "api_key": SAVED_KEY}, **extra}


# ── the saved alias spelling, picked from its own group ─────────────────────


@pytest.mark.parametrize("saved, posted", [("Ollama", "custom"), ("vllm", " Custom ")])
def test_spelling_case_and_padding_do_not_change_the_keep(config_file, agent_aliases, saved, posted):
    """The pair check is case-insensitive and ignores padding on both sides;
    the stored spelling is kept exactly as written."""
    _write(config_file, _saved(saved))
    post_default_model("qwen2.5:7b", posted, dict(PAGE_ADVANCED))
    assert _block(config_file) == {
        "provider": saved, "default": "qwen2.5:7b", "base_url": OLLAMA_URL, "api_key": SAVED_KEY,
    }


@pytest.mark.parametrize("saved", ["ollama", "vllm"])
def test_local_server_pick_from_custom_group_keeps_spelling_and_base_url(config_file, agent_aliases, saved):
    _write(config_file, _saved(saved))
    assert _catalog_group() == "custom"

    result = post_default_model("qwen2.5:7b", "custom", dict(PAGE_ADVANCED))

    assert _block(config_file) == {
        "provider": saved, "default": "qwen2.5:7b", "base_url": OLLAMA_URL, "api_key": SAVED_KEY,
    }
    assert result["provider"] == saved


def test_onboarding_ollama_shape_pick_from_custom_group_keeps_base_url(config_file, agent_aliases):
    """The Ollama setup also writes ``providers.ollama`` (api/onboarding.py).
    The catalog still lists the saved endpoint under ``custom``."""
    data = _saved("ollama", providers={"ollama": {"base_url": OLLAMA_URL}})
    _write(config_file, data)
    assert _catalog_group() == "custom"

    post_default_model("qwen2.5:7b", "custom", dict(PAGE_ADVANCED))

    assert _block(config_file) == {**data["model"], "default": "qwen2.5:7b"}


@pytest.mark.parametrize("record", [False, True], ids=["no-record", "anthropic-record"])
def test_claude_pick_from_anthropic_group_stays_masters_switch(config_file, alias_table, record):
    """Not a kept pair: keeping ``claude`` here breaks the next chat's route,
    and with a ``providers.anthropic`` record the saved key could reach that
    record's endpoint. The save is master's switch to ``anthropic``."""
    data = _saved("claude", base_url=PROXY_URL, default="claude-sonnet-4.5")
    if record:
        data["providers"] = {"anthropic": {"base_url": RELAY_URL, "models": ["claude-opus-4.6"]}}
    _write(config_file, data)
    assert _catalog_group() == "anthropic"

    post_default_model("claude-opus-4.6", "anthropic", dict(PAGE_ADVANCED))

    block = _block(config_file)
    assert block["provider"] == "anthropic"
    assert block["default"] == "claude-opus-4.6"
    assert block.get("base_url") != PROXY_URL


def test_env_refs_survive_a_pick_from_the_saved_group(config_file, agent_aliases, monkeypatch):
    """The catalog groups the expanded config, so does the save; the raw
    ``${VAR}`` references are written back as they were (#8032)."""
    monkeypatch.setenv("HERMES_TEST_9591_PROVIDER", "ollama")
    monkeypatch.setenv("HERMES_TEST_9591_URL", OLLAMA_URL)
    _write(config_file, {"model": {
        "provider": "${HERMES_TEST_9591_PROVIDER}", "default": "llama3.1:8b",
        "base_url": "${HERMES_TEST_9591_URL}", "api_key": SAVED_KEY,
    }})
    assert _catalog_group() == "custom"

    post_default_model("qwen2.5:7b", "custom", dict(PAGE_ADVANCED))

    assert _block(config_file) == {
        "provider": "${HERMES_TEST_9591_PROVIDER}", "default": "qwen2.5:7b",
        "base_url": "${HERMES_TEST_9591_URL}", "api_key": SAVED_KEY,
    }


def test_same_model_resave_from_the_group_is_unchanged(config_file, agent_aliases):
    data = _saved("ollama")
    _write(config_file, data)
    post_default_model("llama3.1:8b", "custom", dict(PAGE_ADVANCED))
    assert _block(config_file) == data["model"]


def test_same_model_resave_with_stored_spelling_is_unchanged(config_file, agent_aliases):
    data = _saved("ollama", providers={"ollama": {"base_url": OLLAMA_URL}})
    _write(config_file, data)
    post_default_model("llama3.1:8b", "ollama", dict(PAGE_ADVANCED))
    assert _block(config_file) == data["model"]


def test_legacy_local_spelling_keeps_url_and_is_rewritten_to_custom(config_file, alias_table):
    """Master already keeps this one; ``local`` is still written as ``custom`` (#1384)."""
    _write(config_file, _saved("local"))
    assert _catalog_group() == "custom"
    post_default_model("qwen2.5:7b", "custom", dict(PAGE_ADVANCED))
    assert _block(config_file) == {
        "provider": "custom", "default": "qwen2.5:7b", "base_url": OLLAMA_URL, "api_key": SAVED_KEY,
    }


# ── the save follows the catalog, with and without the Agent ────────────────


@pytest.mark.parametrize("record", [False, True], ids=["no-record", "providers-record"])
@pytest.mark.parametrize("saved", ["ollama", "vllm", "local"])
def test_save_keeps_the_saved_provider_exactly_when_the_catalog_lists_it_in_the_posted_group(
    config_file, alias_table, saved, record,
):
    url = OLLAMA_URL
    data = _saved(saved, base_url=url)
    if record:
        data["providers"] = {saved: {"base_url": url}}
    _write(config_file, data)
    posted = "custom"
    group = _catalog_group()

    post_default_model("picked-model", posted, dict(PAGE_ADVANCED))

    block = _block(config_file)
    if group == posted:
        kept_as = "custom" if saved == "local" else saved  # #1384
        assert block == {"provider": kept_as, "default": "picked-model", "base_url": url, "api_key": SAVED_KEY}
    else:
        # Listed under its own spelling (no Agent) or a named record's group
        # (``providers.vllm`` is ``custom:vllm``): master's switch path.
        assert group in {saved, f"custom:{saved}"}
        assert block["provider"] == posted
        if saved != "local":  # master keeps a ``local`` URL via the resolver
            assert "base_url" not in block


@pytest.mark.parametrize("saved", ["ollama", "vllm"])
def test_without_the_agent_the_saved_spelling_is_the_group_and_keeps_master_path(config_file, monkeypatch, saved):
    monkeypatch.setattr(config, "_resolve_provider_alias", _webui_only_alias_table)
    data = _saved(saved)
    _write(config_file, data)
    assert _catalog_group() == saved

    post_default_model("qwen2.5:7b", saved, dict(PAGE_ADVANCED))
    assert _block(config_file) == {**data["model"], "default": "qwen2.5:7b"}

    post_default_model("llama3.1:8b", "custom", dict(PAGE_ADVANCED))
    assert _route(config_file) == {"provider": "custom", "default": "llama3.1:8b"}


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


def test_ollama_pick_from_the_pickers_own_group_keeps_base_url(config_file, local_endpoint, alias_table):
    data = _saved("ollama", base_url=local_endpoint)
    _write(config_file, data)
    group, active = _picker_group_for("qwen2.5:7b")
    assert group == active == ("custom" if alias_table == "agent" else "ollama")

    post_default_model("qwen2.5:7b", group, dict(PAGE_ADVANCED))

    assert _block(config_file) == {**data["model"], "default": "qwen2.5:7b"}
    assert _picker_group_for("qwen2.5:7b") == (group, active)


# ── unchanged from master ────────────────────────────────────────────────────


def test_lmstudio_shape_unchanged(config_file):
    _write(config_file, {
        "model": {"provider": "lmstudio", "default": "llama3.1:8b", "base_url": "http://127.0.0.1:1234/v1"},
        "providers": {"lmstudio": {"base_url": "http://127.0.0.1:1234/v1"}},
    })
    post_default_model("qwen2.5:7b", "lmstudio")
    assert _block(config_file) == {
        "provider": "lmstudio", "default": "qwen2.5:7b", "base_url": "http://127.0.0.1:1234/v1",
    }


def test_switch_openai_with_url_to_anthropic_drops_url(config_file):
    _write(config_file, {"model": {"provider": "openai", "default": "gpt-5.4-mini", "base_url": "https://api.openai.com/v1"}})
    post_default_model("claude-sonnet-4.5", "anthropic", dict(PAGE_ADVANCED))
    assert _block(config_file) == {"provider": "anthropic", "default": "claude-sonnet-4.5"}


def test_switch_from_ollama_to_named_custom_provider_gets_its_own_url(config_file, agent_aliases):
    _write(config_file, {**_saved("ollama"), "custom_providers": [
        {"name": "relay", "base_url": RELAY_URL, "models": ["relay-model"]},
    ]})
    post_default_model("@custom:relay:relay-model", "custom:relay")
    assert _route(config_file) == {"provider": "custom:relay", "default": "relay-model", "base_url": RELAY_URL}


def test_switch_to_openai_keeps_the_openai_default_url_rule(config_file):
    _write(config_file, {"model": {"provider": "anthropic", "default": "claude-sonnet-4.5", "base_url": PROXY_URL}})
    post_default_model("gpt-5.4-mini", "openai")
    block = _block(config_file)
    assert (block["provider"], block["base_url"]) == ("openai", "https://api.openai.com/v1")


def test_the_alias_spelling_posted_for_a_canonical_saved_provider_is_a_switch(config_file):
    """The picker never posts ``claude``; an alias spelling in the request is
    not the saved group, so this stays master's switch."""
    _write(config_file, {"model": {"provider": "anthropic", "default": "claude-sonnet-4.5", "base_url": PROXY_URL}})
    post_default_model("claude-opus-4.6", "claude")
    assert _block(config_file) == {"provider": "claude", "default": "claude-opus-4.6"}


def test_unresolvable_saved_group_keeps_master_path(config_file, agent_aliases, monkeypatch):
    """Any failure computing the saved group is master's behaviour."""
    _write(config_file, _saved("ollama"))

    def _boom(*args, **kwargs):
        if kwargs.get("resolve_alias", True):
            raise RuntimeError("resolver failed")
        return real(*args, **kwargs)

    real = config._resolve_configured_provider_id
    monkeypatch.setattr(config, "_resolve_configured_provider_id", _boom)
    post_default_model("qwen2.5:7b", "custom", dict(PAGE_ADVANCED))
    assert _route(config_file) == {"provider": "custom", "default": "qwen2.5:7b"}
