"""The ``persistent`` reasoning mode: offered and sent only where it can run."""

from __future__ import annotations

import importlib
import json
import shutil
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse
from unittest.mock import patch

import pytest
import yaml

import api.config as config
import api.models as models
import api.profiles as profiles
from api.models import Session
from api.routes import handle_post
from tests import test_session_reasoning_effort as effort_tests

_DummyHandler = effort_tests._DummyHandler
_run_gateway_turn = effort_tests._run_gateway_turn
isolated_reasoning_profiles = effort_tests.isolated_reasoning_profiles
external_root_with_named_active = effort_tests.external_root_with_named_active

REPO = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


@pytest.fixture(autouse=True)
def _reload_config_after_test():
    yield
    config.reload_config()


_OFFICIAL = "https://api.openai.com/v1"


def _persistent_available(provider, model, base_url=None, api_mode=None):
    if provider.startswith("custom:"):  # The Agent prefers the named entry's own URL.
        provider, base_url = "custom", _OFFICIAL
    return (
        model == "gpt-6.3-astra"
        and provider in {"openai", "openai-codex", "custom"}
        and base_url in (None, "", _OFFICIAL)
        and api_mode in (None, "", "codex_responses")
    )


@pytest.fixture(autouse=True)
def agent_stubs(monkeypatch):
    """Stub the Agent's route rule and models.dev metadata."""
    rule = types.ModuleType("hermes_cli.reasoning_persistent")
    rule.persistent_available = _persistent_available
    monkeypatch.setitem(sys.modules, "hermes_cli.reasoning_persistent", rule)
    agent = types.ModuleType("agent")
    models_dev = types.ModuleType("agent.models_dev")
    models_dev.get_model_capabilities = lambda provider, model: SimpleNamespace(
        supports_reasoning=True
    )
    agent.models_dev = models_dev
    reasoning_effort = types.ModuleType("agent.reasoning_effort")
    reasoning_effort.is_gpt63_astra_model = lambda model: model == "gpt-6.3-astra"
    agent.reasoning_effort = reasoning_effort
    monkeypatch.setitem(sys.modules, "agent.reasoning_effort", reasoning_effort)
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.models_dev", models_dev)
    try:
        from hermes_constants import set_hermes_home_override  # noqa: F401
    except ImportError:  # No Agent installed (as in CI), or one too old to have it.
        homes = [str(profiles.get_active_hermes_home())]
        constants = types.ModuleType("hermes_constants")
        constants.get_hermes_home = lambda: Path(homes[-1])
        constants.set_hermes_home_override = homes.append
        constants.reset_hermes_home_override = lambda _token: homes.pop()
        monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    return rule


_RELAY = "https://relay.example/v1"


@pytest.mark.parametrize(
    "root_config, offered",
    [
        ({"model": {"provider": "openai", "base_url": _RELAY}}, False),
        ({"model": {"provider": "openai", "api_mode": "chat_completions"}}, False),
        ({"providers": {"openai": {"base_url": _RELAY}}}, False),
        ({"model": {"provider": "anthropic", "base_url": _RELAY,
                    "api_mode": "chat_completions"}}, True),
        ({"providers": {"openai": {"models": {"gpt-6.3-astra": {
            "reasoning_efforts": ["low", "high"]}}}}}, True),
        ({"model": {"provider": "openai", "api_mode": "responses"}}, True),
        ({"model": {"provider": "openai"}, "providers": ["bad"]}, True),
        ({"model_aliases": {"astra": {"model": "gpt-6.3-astra", "provider": "openai"}}}, True),
        ({"model_aliases": {"astra": {"model": "gpt-6.3-astra", "provider": "openai",
                                      "base_url": _RELAY}}}, False),
        ({"custom_providers": [{"name": "official", "base_url": _OFFICIAL}],
          "model_aliases": {"astra": {"model": "gpt-6.3-astra", "provider": "custom:official",
                                      "base_url": _RELAY}}}, False),
        ({"model": {"provider": "custom", "base_url": _RELAY, "api_mode": "chat_completions"},
          "model_aliases": {"astra": {"model": "gpt-6.3-astra", "provider": "custom",
                                      "base_url": _OFFICIAL}}}, True),
    ],
    ids=["model-base-url", "model-api-mode", "provider-base-url",
         "other-provider-block", "explicit-effort-list", "responses-spelling",
         "non-mapping-providers", "model-alias", "model-alias-base-url",
         "custom-alias-base-url", "alias-base-url-over-model-block"],
)
def test_persistent_follows_the_configured_route(
    isolated_reasoning_profiles, root_config, offered
):
    root, _work = isolated_reasoning_profiles
    (root / "config.yaml").write_text(yaml.safe_dump(root_config))
    config.reload_config()
    provider = "openai"
    if "model_aliases" in root_config:  # An alias pick carries an opaque provider.
        provider = config._public_model_alias_routes()["astra"]["route_provider"]

    status = config.get_reasoning_status(
        model_id="gpt-6.3-astra", provider_id=provider, effort_override="persistent"
    )

    assert status["reasoning_effort"] == ("persistent" if offered else "")
    assert ("persistent" in status["supported_efforts"]) is offered


@pytest.mark.parametrize("source", ["profile-config", "session"])
def test_persistent_is_kept_on_a_supporting_route(source):
    cfg = {"agent": {"reasoning_effort": "persistent" if source == "profile-config" else "low"}}
    effort = config.resolve_session_reasoning_effort(
        cfg,
        session_effort="persistent" if source == "session" else None,
        model_id="gpt-6.3-astra",
        provider_id="openai-codex",
    )
    assert effort == "persistent"
    assert config.parse_reasoning_effort(effort) == {"enabled": True, "effort": "persistent"}


def test_run_keeps_persistent_when_the_configured_route_differs(isolated_reasoning_profiles):
    """Named provider on the official endpoint; the model block describes a relay."""
    root, _work = isolated_reasoning_profiles
    cfg = {
        "model": {"provider": "custom", "base_url": _RELAY, "api_mode": "chat_completions"},
        "custom_providers": [{"name": "official", "base_url": _OFFICIAL,
                              "api_mode": "codex_responses"}],
    }
    (root / "config.yaml").write_text(yaml.safe_dump(cfg))
    config.reload_config()
    assert config.resolve_session_reasoning_effort(
        cfg, session_effort="persistent", model_id="@custom:official:gpt-6.3-astra",
        provider_id="custom:official", base_url=_OFFICIAL,
    ) == "persistent"
    assert config.resolve_session_reasoning_effort(
        cfg, session_effort="persistent", model_id="gpt-6.3-astra",
        provider_id="custom", base_url=_OFFICIAL,
    ) == "persistent"


@pytest.mark.parametrize(
    "model, agent_has_rule, profile_effort, turn, shown",
    [
        ("gpt-6.2-astra", True, "high", "persistent", "high"),
        ("gpt-6.2-astra", True, "", "persistent", ""),
        ("gpt-6.2-astra", True, "persistent", "persistent", ""),
        ("gpt-5.5", True, "max", "persistent", "xhigh"),
        ("gpt-6.3-astra", False, "high", "", ""),
    ],
)
def test_saved_persistent_on_a_route_that_cannot_run_it(
    isolated_reasoning_profiles, monkeypatch, model, agent_has_rule, profile_effort, turn, shown
):
    root, _work = isolated_reasoning_profiles
    if not agent_has_rule:
        monkeypatch.setitem(sys.modules, "hermes_cli.reasoning_persistent", None)
    cfg = {"agent": {"reasoning_effort": profile_effort}} if profile_effort else {}
    (root / "config.yaml").write_text(yaml.safe_dump(cfg))
    config.reload_config()
    assert config.resolve_session_reasoning_effort(
        cfg, session_effort="persistent", model_id=model, provider_id="openai-codex"
    ) == turn
    status = config.get_reasoning_status(
        model_id=model, provider_id="openai-codex", effort_override="persistent"
    )
    assert status["reasoning_effort"] == shown
    assert "persistent" not in status["supported_efforts"]


@pytest.mark.parametrize(
    "root_config",
    [{}, {"providers": {"openai": {"models": {"gpt-6.3-astra": {
        "reasoning_efforts": ["low", "high"]}}}}}],
    ids=["no-effort-list", "explicit-effort-list"],
)
def test_only_a_status_read_asks_the_availability_rule(
    isolated_reasoning_profiles, agent_stubs, root_config
):
    root, _work = isolated_reasoning_profiles
    (root / "config.yaml").write_text(yaml.safe_dump(root_config))
    config.reload_config()
    calls = []

    def recording(*args, **kwargs):
        calls.append(args)
        return True

    agent_stubs.persistent_available = recording

    assert config.resolve_session_reasoning_effort(
        root_config, session_effort="high", model_id="gpt-6.3-astra", provider_id="openai"
    ) == "high"
    assert calls == []

    config.get_reasoning_status(model_id="gpt-6.3-astra", provider_id="openai")
    assert calls


@pytest.mark.parametrize(
    "model, accepted", [("gpt-6.2-astra", False), ("gpt-6.3-astra", True)]
)
@pytest.mark.parametrize("named", [True, False], ids=["model-in-body", "session-model"])
def test_picking_persistent_saves_only_on_a_supporting_route(
    isolated_reasoning_profiles, tmp_path, model, accepted, named
):
    root, _work = isolated_reasoning_profiles
    session = Session(
        session_id="persistent-pick", profile="default", model=model,
        model_provider="openai-codex", workspace=str(tmp_path), reasoning_effort="high",
        messages=[{"role": "user", "content": "hi"}],
    )
    session.save(touch_updated_at=False)
    models.SESSIONS[session.session_id] = session
    body = {"effort": "persistent", "session_id": session.session_id}
    if named:
        body.update(model=model, provider="openai-codex")
    else:
        # A profile default of the opposite eligibility must not decide.
        default = "gpt-6.2-astra" if accepted else "gpt-6.3-astra"
        (root / "config.yaml").write_text(
            yaml.safe_dump({"model": {"provider": "openai-codex", "default": default}})
        )
        config.reload_config()
    before = (root / "config.yaml").read_text()
    handler = _DummyHandler(body, command="POST")
    with patch("api.routes._session_id_visible_to_request_profile", return_value=True):
        handle_post(handler, urlparse("/api/reasoning"))
    saved = Session.load(session.session_id).reasoning_effort
    if accepted:
        assert handler.status == 200
        assert handler.payload()["reasoning_effort"] == "persistent"
        assert saved == "persistent"
        written = yaml.safe_load((root / "config.yaml").read_text())
        assert written["agent"]["reasoning_effort"] == "persistent"
    else:
        assert handler.status == 400
        assert handler.payload()["error"] == (
            "Persistent reasoning needs GPT-6.3 Astra on an OpenAI or "
            "ChatGPT/Codex route and a Hermes Agent that supports it."
        )
        assert saved == "high"
        assert (root / "config.yaml").read_text() == before


@pytest.mark.parametrize(
    "named",
    [{}, {"model": "gpt-6.3-astra", "provider": "openai"}],
    ids=["session-model", "model-in-body"],
)
def test_session_route_pick_ignores_the_request_base_url(
    isolated_reasoning_profiles, tmp_path, named
):
    root, _work = isolated_reasoning_profiles
    (root / "config.yaml").write_text(
        yaml.safe_dump({"model": {"provider": "openai", "base_url": _RELAY}})
    )
    config.reload_config()
    session = Session(
        session_id="persistent-relay", profile="default", model="gpt-6.3-astra",
        model_provider="openai", workspace=str(tmp_path), reasoning_effort="high",
        messages=[{"role": "user", "content": "hi"}],
    )
    session.save(touch_updated_at=False)
    models.SESSIONS[session.session_id] = session
    before = (root / "config.yaml").read_text()
    handler = _DummyHandler(
        {"effort": "persistent", "session_id": session.session_id,
         "base_url": "https://api.openai.com/v1", **named},
        command="POST",
    )
    with patch("api.routes._session_id_visible_to_request_profile", return_value=True):
        handle_post(handler, urlparse("/api/reasoning"))
    assert handler.status == 400
    assert Session.load(session.session_id).reasoning_effort == "high"
    assert (root / "config.yaml").read_text() == before


def test_gateway_turn_keeps_persistent_with_a_profile_env_endpoint(
    isolated_reasoning_profiles, tmp_path, monkeypatch
):
    _root, work = isolated_reasoning_profiles
    monkeypatch.delenv("WORK_OPENAI_URL", raising=False)
    with (work / "config.yaml").open("a") as handle:
        handle.write("model:\n  provider: openai\n  base_url: ${WORK_OPENAI_URL}\n")
    (work / ".env").write_text(f"WORK_OPENAI_URL={_OFFICIAL}\n")
    session = Session(
        session_id="persistent-gateway", profile="work", model="gpt-6.3-astra",
        model_provider="openai", workspace=str(tmp_path),
        reasoning_effort="persistent",
    )
    captured, _events = _run_gateway_turn(
        session, "persistent-gateway-stream", tmp_path, monkeypatch, runs_api=False,
    )
    assert captured[0][3]["reasoning_effort"] == "persistent"
    assert captured[0][3]["model_options"]["reasoning"] == {"enabled": True, "effort": "persistent"}


def test_persistent_status_uses_the_active_profile_effort(external_root_with_named_active):
    assert config.get_reasoning_status(
        model_id="gpt-6.2-astra", provider_id="openai-codex", effort_override="persistent"
    )["reasoning_effort"] == "high"


@pytest.mark.parametrize("model", ["gpt-6.3-astra", None], ids=["named-model", "default-model"])
@pytest.mark.parametrize("endpoint, offered", [(_OFFICIAL, True), (_RELAY, False)])
def test_status_read_expands_the_endpoint_from_the_active_profile_env(
    isolated_reasoning_profiles, monkeypatch, model, endpoint, offered
):
    _root, work = isolated_reasoning_profiles
    monkeypatch.setattr(profiles, "_active_profile", "work")
    monkeypatch.delenv("HERMES_CONFIG_PATH")
    monkeypatch.delenv("WORK_OPENAI_URL", raising=False)
    (work / "config.yaml").write_text(yaml.safe_dump({"model": {
        "provider": "openai", "default": "gpt-6.3-astra", "base_url": "${WORK_OPENAI_URL}"}}))
    (work / ".env").write_text(f"WORK_OPENAI_URL={endpoint}\n")
    config.reload_config()

    status = config.get_reasoning_status(
        model_id=model, provider_id=model and "openai", effort_override="persistent"
    )

    assert status["reasoning_effort"] == ("persistent" if offered else "")


def test_persistent_is_not_offered_when_the_profile_home_cannot_be_set(
    isolated_reasoning_profiles, monkeypatch
):
    def refuse(_home):
        raise RuntimeError("profile switch refused")

    monkeypatch.setattr("hermes_constants.set_hermes_home_override", refuse)
    status = config.get_reasoning_status(
        model_id="gpt-6.3-astra", provider_id="openai-codex", effort_override="persistent"
    )
    assert "persistent" not in status["supported_efforts"]
    assert status["reasoning_effort"] == "low"


def test_status_read_checks_the_route_under_the_active_profile(
    isolated_reasoning_profiles, agent_stubs, monkeypatch
):
    hermes_constants = importlib.import_module("hermes_constants")
    _root, work = isolated_reasoning_profiles
    monkeypatch.setattr(profiles, "_active_profile", "work")
    seen = []

    def recording(provider, model, base_url=None, api_mode=None):
        seen.append(Path(hermes_constants.get_hermes_home()))
        return _persistent_available(provider, model)

    agent_stubs.persistent_available = recording
    before = hermes_constants.get_hermes_home()
    config.get_reasoning_status(model_id="gpt-6.3-astra", provider_id="openai-codex")
    assert seen and {home.resolve() for home in seen} == {work.resolve()}
    assert hermes_constants.get_hermes_home() == before


_AUTOCOMPLETE_DRIVER = r"""
const fs = require('fs'), vm = require('vm');
const context = vm.createContext({
  t: k => k, window: {}, localStorage: {getItem: () => null, setItem(){}},
  document: {addEventListener(){}, getElementById: () => null},
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
(async () => {
  const out = [];
  for (const supported of JSON.parse(process.argv[2])) {
    vm.runInContext('var _currentReasoningEffortsSupported=' + JSON.stringify(supported), context);
    const rows = await vm.runInContext("getSlashAutocompleteMatches('/reasoning p')", context);
    out.push(rows.map(r => r.value));
  }
  process.stdout.write(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_autocomplete_offers_persistent_only_where_supported():
    result = subprocess.run(
        [NODE, "-e", _AUTOCOMPLETE_DRIVER, str(REPO / "static" / "commands.js"),
         json.dumps([["max", "persistent"], ["max"], None])],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [["persistent"], [], []]
