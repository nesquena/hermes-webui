"""Settings/onboarding saves made for one profile stay out of the shared process env (#9187).

A save while browsing as a named profile used to write that profile's ``.env`` AND mutate the
server's ``os.environ`` (``_write_env_file`` set/popped every key; onboarding and self-hosted saves
``_reload_dotenv``'d the request profile's home). Every profile whose reads fall through to the
process env then saw that profile's values. Only the process profile's own saves update the live
env now; a named profile's turn reads its ``.env`` itself (``get_profile_runtime_env``).

All values are synthetic ``DUMMY_*`` sentinels; every home lives under ``tmp_path``.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import MappingProxyType

import pytest

import api.onboarding as onboarding
import api.paths as paths
import api.profiles as profiles
import api.providers as providers

REPO = Path(__file__).resolve().parents[1]

# Every name a test may make a writer set; registered with monkeypatch so teardown restores them.
WATCHED = (
    "OPENROUTER_API_KEY", "XAI_API_KEY", "LM_API_KEY", "LMSTUDIO_API_KEY", "DEEPSEEK_API_KEY",
    "MISTRAL_API_KEY", "SEARXNG_URL", "ROOT_OWN_KEY",
)
ROOT_ENV = {"ROOT_OWN_KEY": "DUMMY_ROOT_OWN", "XAI_API_KEY": "DUMMY_ROOT_XAI"}
BETA_ENV = {"XAI_API_KEY": "DUMMY_BETA_XAI", "SEARXNG_URL": "http://127.0.0.1:9/beta-searx",
            "DEEPSEEK_API_KEY": "DUMMY_BETA_DEEPSEEK"}
ALPHA_ENV = {"MISTRAL_API_KEY": "DUMMY_ALPHA_MISTRAL"}
NEW_KEY = "DUMMY_BETA_NEW_KEY_0123456789"


def _write_env(home: Path, values: dict) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / ".env").write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    (home / "config.yaml").write_text("model:\n  default: dummy-model\n", encoding="utf-8")


def _read_env(home: Path) -> dict:
    return profiles._read_profile_dotenv(home)


def _watched_env() -> dict:
    return {k: os.environ.get(k) for k in WATCHED}


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """Root (the process profile, its .env loaded at startup) + named alpha and beta."""
    root = tmp_path / "home" / ".hermes"
    _write_env(root, ROOT_ENV)
    _write_env(root / "profiles" / "alpha", ALPHA_ENV)
    _write_env(root / "profiles" / "beta", BETA_ENV)
    monkeypatch.delenv("HERMES_WEBUI_ISOLATED_PROFILE", raising=False)
    monkeypatch.delenv("HERMES_WEBUI_SKIP_ONBOARDING", raising=False)
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root)
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(root))
    monkeypatch.setattr(profiles, "_PROCESS_PROFILE_HOME", str(root))
    monkeypatch.setattr(profiles, "_active_profile", "default")
    for key in WATCHED:
        monkeypatch.delenv(key, raising=False)
    for key, value in ROOT_ENV.items():  # what startup's _reload_dotenv(root) left behind
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set(ROOT_ENV))
    # Keep onboarding off the shared config cache and status machinery.
    monkeypatch.setattr(onboarding, "reload_config", lambda: None)
    monkeypatch.setattr(onboarding, "get_onboarding_status", lambda: {})
    homes = {"default": root, "alpha": root / "profiles" / "alpha", "beta": root / "profiles" / "beta"}
    yield homes
    profiles.clear_request_profile()


def _act_as(monkeypatch, homes, name):
    profiles.set_request_profile(name)
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(homes[name] / "config.yaml"))
    return homes[name]


def _save_key(provider, env_var):
    result = providers.set_provider_key(provider, NEW_KEY)
    assert result.get("ok"), result
    return env_var


def _delete_xai():
    result = providers.remove_provider_key("x-ai")
    assert result.get("ok"), result
    return "XAI_API_KEY"


def _onboarding():
    onboarding.apply_onboarding_setup({"provider": "openrouter", "model": "openai/gpt-5.4-mini",
                                       "api_key": NEW_KEY, "confirm_overwrite": True})
    return "OPENROUTER_API_KEY"


def _self_hosted():
    result = onboarding.apply_self_hosted_provider_setup({
        "provider": "lmstudio", "model": "local-model", "base_url": "http://127.0.0.1:9/v1",
        "api_key": NEW_KEY})
    assert result.get("ok"), result
    return "LM_API_KEY"


WRITERS = {
    "provider_key": lambda: _save_key("openrouter", "OPENROUTER_API_KEY"),
    "provider_delete": _delete_xai,
    "onboarding_setup": _onboarding,
    "self_hosted_setup": _self_hosted,
}


# ── a save as named profile B: its .env only ─────────────────────────────────


@pytest.mark.parametrize("writer", sorted(WRITERS))
def test_a_named_profile_save_leaves_the_process_env_and_its_tracking_alone(tree, monkeypatch, writer):
    beta = _act_as(monkeypatch, tree, "beta")
    env_before = _watched_env()
    tracked_before = set(profiles._loaded_profile_env_keys)

    key = WRITERS[writer]()

    assert _watched_env() == env_before, "a save for another profile changed the shared process env"
    assert profiles._loaded_profile_env_keys == tracked_before, "the process profile's tracked keys changed"
    saved = _read_env(beta)
    if writer == "provider_delete":
        assert key not in saved, "the delete did not reach the profile's own .env"
    else:
        assert saved.get(key) == NEW_KEY, "the save did not reach the profile's own .env"
    # The other profiles' files are untouched.
    assert _read_env(tree["alpha"]) == ALPHA_ENV
    assert _read_env(tree["default"]) == ROOT_ENV


@pytest.mark.parametrize("writer", sorted(set(WRITERS) - {"provider_delete"}))
def test_the_named_profiles_next_turn_reads_its_saved_value_from_its_env(tree, monkeypatch, writer):
    beta = _act_as(monkeypatch, tree, "beta")
    key = WRITERS[writer]()
    profiles.clear_request_profile()
    # The env a streaming turn applies for this profile (api/streaming.py: get_profile_runtime_env).
    turn_env = profiles.get_profile_runtime_env(beta)
    assert turn_env.get(key) == NEW_KEY
    assert os.environ.get(key) is None, "the value reached the process env other profiles read"
    try:
        from agent.secret_scope import build_profile_secret_scope
    except Exception:
        return
    # The routed per-turn scope the reader fix binds reads the same file.
    assert build_profile_secret_scope(beta).get(key) == NEW_KEY


def test_onboarding_as_a_named_profile_does_not_load_its_other_values(tree, monkeypatch):
    _act_as(monkeypatch, tree, "beta")
    _onboarding()
    assert os.environ.get("SEARXNG_URL") is None, "the profile's whole .env was loaded into the process env"
    assert os.environ.get("DEEPSEEK_API_KEY") is None
    assert os.environ.get("ROOT_OWN_KEY") == "DUMMY_ROOT_OWN", "the process profile's own value was evicted"
    assert os.environ.get("XAI_API_KEY") == "DUMMY_ROOT_XAI"


# ── a save as the process profile: live, as before ───────────────────────────


@pytest.mark.parametrize("writer", sorted(WRITERS))
def test_a_process_profile_save_still_updates_the_process_env(tree, monkeypatch, writer):
    root = _act_as(monkeypatch, tree, "default")
    key = WRITERS[writer]()
    if writer == "provider_delete":
        assert os.environ.get(key) is None, "the process profile's removed key outlived its save"
        assert key not in _read_env(root)
    else:
        assert os.environ.get(key) == NEW_KEY, "the process profile's save no longer applies live"
        assert _read_env(root).get(key) == NEW_KEY
    if writer in ("onboarding_setup", "self_hosted_setup"):
        assert key in profiles._loaded_profile_env_keys, "the process profile's reload no longer tracks its keys"


# ── linking Claude Code credentials clears Anthropic keys in that profile only ──

ROOT_ANTHROPIC = {"ANTHROPIC_API_KEY": "DUMMY_ROOT_ANTHROPIC_KEY", "ANTHROPIC_TOKEN": "DUMMY_ROOT_ANTHROPIC_TOKEN"}
BETA_ANTHROPIC = {"ANTHROPIC_API_KEY": "DUMMY_BETA_ANTHROPIC_KEY", "ANTHROPIC_TOKEN": "DUMMY_BETA_ANTHROPIC_TOKEN"}


def _with_anthropic_keys(monkeypatch, homes, write_fails):
    """Root's Anthropic values in its .env and (loaded at startup) the process env; beta has its own."""
    _write_env(homes["default"], {**ROOT_ENV, **ROOT_ANTHROPIC})
    _write_env(homes["beta"], {**BETA_ENV, **BETA_ANTHROPIC})
    for key, value in ROOT_ANTHROPIC.items():
        monkeypatch.setenv(key, value)
    if write_fails:  # the locked process-env clear must not depend on the .env write succeeding
        def _fail(_env_path, _updates):
            raise RuntimeError("env write failed")

        monkeypatch.setattr(providers, "_write_env_file", _fail)


def _anthropic_env() -> dict:
    return {key: os.environ.get(key) for key in ROOT_ANTHROPIC}


@pytest.mark.parametrize("write_fails", [False, True], ids=["env-written", "env-write-fails"])
def test_linking_anthropic_for_a_named_profile_leaves_the_process_env_alone(tree, monkeypatch, write_fails):
    import api.oauth as oauth

    _with_anthropic_keys(monkeypatch, tree, write_fails)
    root_env_before = (tree["default"] / ".env").read_bytes()
    beta = _act_as(monkeypatch, tree, "beta")

    oauth._link_anthropic_credentials(beta)

    assert _anthropic_env() == ROOT_ANTHROPIC, "a named profile's link cleared the server's Anthropic env"
    assert (tree["default"] / ".env").read_bytes() == root_env_before
    assert not (tree["default"] / "auth.json").exists()
    assert _read_env(beta) == (BETA_ENV if not write_fails else {**BETA_ENV, **BETA_ANTHROPIC})
    marker = json.loads((beta / "auth.json").read_text(encoding="utf-8"))["credential_pool"]["anthropic"][0]
    assert marker["source"] == "claude_code_linked"


@pytest.mark.parametrize("write_fails", [False, True], ids=["env-written", "env-write-fails"])
def test_linking_anthropic_for_the_process_profile_still_clears_the_process_env(tree, monkeypatch, write_fails):
    import api.oauth as oauth

    _with_anthropic_keys(monkeypatch, tree, write_fails)
    root = _act_as(monkeypatch, tree, "default")

    oauth._link_anthropic_credentials(root)

    assert _anthropic_env() == {key: None for key in ROOT_ANTHROPIC}, "the process profile's link left stale values"
    assert _read_env(root) == (ROOT_ENV if not write_fails else {**ROOT_ENV, **ROOT_ANTHROPIC})
    assert _read_env(tree["beta"]) == {**BETA_ENV, **BETA_ANTHROPIC}


# ── the root-launch exception (a sticky named process profile, launched from root) ─────────────


def _launch(monkeypatch, homes, *, process, initial, startup_env):
    monkeypatch.setattr(profiles, "_PROCESS_PROFILE_HOME", str(homes[process]))
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", initial)
    monkeypatch.setattr(paths, "STARTUP_ENV", MappingProxyType(dict(startup_env)))


@pytest.mark.parametrize("initial", ["", "root"])
def test_a_root_save_still_rotates_a_key_the_root_launch_env_held(tree, monkeypatch, initial):
    _launch(monkeypatch, tree, process="alpha", initial=str(tree["default"]) if initial else "",
            startup_env={"XAI_API_KEY": "DUMMY_ROOT_XAI"})
    _act_as(monkeypatch, tree, "default")
    assert providers.set_provider_key("x-ai", NEW_KEY).get("ok")
    assert os.environ.get("XAI_API_KEY") == NEW_KEY
    assert providers.remove_provider_key("x-ai").get("ok")
    assert os.environ.get("XAI_API_KEY") is None, "a root key removed in Settings outlived its save"


def test_a_root_save_adds_no_new_key_under_a_named_process_profile(tree, monkeypatch):
    _launch(monkeypatch, tree, process="alpha", initial="", startup_env={"XAI_API_KEY": "DUMMY_ROOT_XAI"})
    _act_as(monkeypatch, tree, "default")
    assert providers.set_provider_key("openrouter", NEW_KEY).get("ok")
    assert os.environ.get("OPENROUTER_API_KEY") is None, "a root-only key reached the named process profile"


def test_a_root_save_stays_in_its_file_under_a_named_launch_home(tree, monkeypatch):
    _launch(monkeypatch, tree, process="alpha", initial=str(tree["alpha"]),
            startup_env={"XAI_API_KEY": "DUMMY_ROOT_XAI"})
    _act_as(monkeypatch, tree, "default")
    assert providers.set_provider_key("x-ai", NEW_KEY).get("ok")
    assert os.environ.get("XAI_API_KEY") == "DUMMY_ROOT_XAI"


def test_the_root_launch_exception_covers_no_named_profile(tree, monkeypatch):
    _launch(monkeypatch, tree, process="alpha", initial="", startup_env={"XAI_API_KEY": "DUMMY_ROOT_XAI"})
    _act_as(monkeypatch, tree, "beta")
    assert providers.set_provider_key("x-ai", NEW_KEY).get("ok")
    assert os.environ.get("XAI_API_KEY") == "DUMMY_ROOT_XAI"


# ── a named profile's saved LM Studio key reaches its reasoning probe ────────
# The probe (api/config.py _get_lmstudio_reasoning_probe_api_key) read the env aliases from os.environ,
# which held a named save only through the old leak. A non-process profile's alias now comes from the
# mapping its turns run under (its own .env over the launch layer; never the root .env).

LM_EFFORTS = ["low", "medium", "high"]


class _LmStudio:
    """A localhost LM Studio stand-in: reasoning capabilities only with a bearer, every request recorded."""

    def __init__(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        auth_log = self.auth = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                token = self.headers.get("Authorization")
                auth_log.append(token)
                ok = self.path == "/api/v1/models" and bool(token)
                body = {"models": [{"key": "auth-model", "capabilities": {
                    "reasoning": {"allowed_options": LM_EFFORTS}}}]} if ok else {"error": "unauthorized"}
                self.send_response(200 if ok else 401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *args):
                return None

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base = f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def lm(tree, monkeypatch):
    import api.config as config

    saved = (dict(config.cfg), config._cfg_mtime, config._cfg_path, config._cfg_fingerprint)
    monkeypatch.setattr(profiles, "_ROOT_ENV_LAUNCH_READINGS", {}, raising=False)
    config.invalidate_models_cache()
    server = _LmStudio()
    try:
        yield server
    finally:
        server.close()
        config.cfg.clear()
        config.cfg.update(saved[0])
        config._cfg_mtime, config._cfg_path, config._cfg_fingerprint = saved[1:]
        config.invalidate_models_cache()


def _reasoning_as(monkeypatch, home, base):
    """get_reasoning_status for the request profile, the shared config cache holding its config."""
    import api.config as config

    monkeypatch.setattr(config, "_get_config_path", lambda: home / "config.yaml")
    config.reload_config()
    config.invalidate_models_cache()
    return config.get_reasoning_status(model_id="auth-model", provider_id="lmstudio", base_url=base)


def _save_lmstudio(base, api_key=NEW_KEY):
    result = onboarding.apply_self_hosted_provider_setup({
        "provider": "lmstudio", "model": "auth-model", "base_url": base, "api_key": api_key})
    assert result.get("ok"), result


@pytest.mark.parametrize("alias", ["LM_API_KEY", "LMSTUDIO_API_KEY"])
def test_a_named_profiles_lm_studio_key_reaches_its_reasoning_probe(tree, monkeypatch, lm, alias):
    beta = _act_as(monkeypatch, tree, "beta")
    if alias == "LM_API_KEY":
        _save_lmstudio(lm.base)  # the Settings/onboarding save
    else:
        _save_lmstudio(lm.base, api_key="")
        providers._write_env_file(beta / ".env", {alias: NEW_KEY})  # the legacy alias in its own .env
    assert os.environ.get(alias) is None, "precondition: the save stays out of the process env"
    status = _reasoning_as(monkeypatch, beta, lm.base)
    assert lm.auth == [f"Bearer {NEW_KEY}"], "the probe did not send the profile's own saved key"
    assert status["supported_efforts"] == LM_EFFORTS


def test_a_named_profiles_probe_never_sends_the_root_env_key(tree, monkeypatch, lm):
    providers._write_env_file(tree["default"] / ".env", {"LM_API_KEY": "DUMMY_ROOT_LM"})
    assert os.environ.get("LM_API_KEY") == "DUMMY_ROOT_LM", "precondition: root's key is in the process env"
    beta = _act_as(monkeypatch, tree, "beta")
    _save_lmstudio(lm.base, api_key="")  # beta's endpoint, no key of its own
    status = _reasoning_as(monkeypatch, beta, lm.base)
    assert lm.auth == [None], "root's .env key was sent to a named profile's endpoint"
    assert status["supported_efforts"] == []


def test_a_named_profiles_probe_keeps_an_operator_export_and_config_precedence(tree, monkeypatch, lm):
    monkeypatch.setattr(paths, "STARTUP_ENV", MappingProxyType({"LMSTUDIO_API_KEY": "DUMMY_OPERATOR_LM"}))
    monkeypatch.setenv("LMSTUDIO_API_KEY", "DUMMY_OPERATOR_LM")
    beta = _act_as(monkeypatch, tree, "beta")
    _save_lmstudio(lm.base, api_key="")
    _reasoning_as(monkeypatch, beta, lm.base)
    assert lm.auth[-1] == "Bearer DUMMY_OPERATOR_LM", "a named profile lost the shared launch export"
    # A key in the profile's config still wins over its .env alias.
    providers._write_env_file(beta / ".env", {"LM_API_KEY": NEW_KEY})
    (beta / "config.yaml").write_text(
        (beta / "config.yaml").read_text(encoding="utf-8").replace(
            "    base_url:", "    api_key: DUMMY_BETA_CONFIG_LM\n    base_url:", 1), encoding="utf-8")
    _reasoning_as(monkeypatch, beta, lm.base)
    assert lm.auth[-1] == "Bearer DUMMY_BETA_CONFIG_LM"


def test_the_process_profiles_probe_still_reads_the_process_env(tree, monkeypatch, lm):
    root = _act_as(monkeypatch, tree, "default")
    _save_lmstudio(lm.base)
    assert os.environ.get("LM_API_KEY") == NEW_KEY
    status = _reasoning_as(monkeypatch, root, lm.base)
    assert lm.auth == [f"Bearer {NEW_KEY}"]
    assert status["supported_efforts"] == LM_EFFORTS


# ── through the real routes: two named profiles on a real server ─────────────


def _agent_dir():
    try:
        import hermes_constants
    except Exception:
        return None
    return str(Path(hermes_constants.__file__).resolve().parent)


def _request(url, *, profile=None, body=None):
    headers = {"Content-Type": "application/json"}
    if profile:
        headers["Cookie"] = f"hermes_profile={profile}"
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def _has_key(base, profile, provider):
    status, payload = _request(base + "/api/providers", profile=profile)
    assert status == 200, payload
    cards = {card["id"]: card for card in payload["providers"]}
    return bool(cards.get(provider, {}).get("has_key"))


def test_saves_through_the_real_routes_stay_with_their_profile(tmp_path):
    run = tmp_path / "run"
    root = run / "home" / ".hermes"
    _write_env(root, {"ROOT_OWN_KEY": "DUMMY_ROOT_OWN", "XAI_API_KEY": "DUMMY_ROOT_XAI"})
    _write_env(root / "profiles" / "alpha", ALPHA_ENV)
    _write_env(root / "profiles" / "beta", BETA_ENV)
    for sub in ("state", "tmp", "workspace"):
        (run / sub).mkdir(parents=True, exist_ok=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {
        "PATH": "/usr/bin:/bin", "HOME": str(run / "home"), "TMPDIR": str(run / "tmp"), "LANG": "C.UTF-8",
        "HERMES_HOME": str(root), "HERMES_BASE_HOME": str(root),
        "HERMES_WEBUI_STATE_DIR": str(run / "state"), "HERMES_WEBUI_DEFAULT_WORKSPACE": str(run / "workspace"),
        "HERMES_WEBUI_HOST": "127.0.0.1", "HERMES_WEBUI_PORT": str(port), "HERMES_WEBUI_PASSWORD": "",
        "HERMES_WEBUI_SKIP_ONBOARDING": "1", "HERMES_WEBUI_TEST_NETWORK_BLOCK": "1",
        "HERMES_DISABLE_LAZY_INSTALLS": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9",
    }
    agent_dir = _agent_dir()
    if agent_dir:
        env["HERMES_WEBUI_AGENT_DIR"] = agent_dir
    log_path = tmp_path / "server.log"
    proc = None
    try:
        with log_path.open("w") as log:
            proc = subprocess.Popen([sys.executable, str(REPO / "server.py")], cwd=str(REPO), env=env,
                                    stdout=log, stderr=subprocess.STDOUT)
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 60
        while True:
            assert proc.poll() is None, log_path.read_text()[-3000:]
            try:
                with urllib.request.urlopen(base + "/health", timeout=1) as response:
                    if response.status == 200:
                        break
            except OSError:
                pass
            assert time.monotonic() < deadline, log_path.read_text()[-3000:]
            time.sleep(0.1)

        # Control: the process profile's own delete still applies live (its startup value is gone).
        assert _has_key(base, None, "x-ai") is True, "precondition: root's startup key"
        status, payload = _request(base + "/api/providers/delete", profile="default", body={"provider": "x-ai"})
        assert status == 200, payload
        assert _has_key(base, None, "x-ai") is False, "the process profile's delete no longer applies live"

        # Settings provider-key save as beta.
        status, payload = _request(base + "/api/providers", profile="beta",
                                   body={"provider": "openrouter", "api_key": NEW_KEY})
        assert status == 200, payload
        # Self-hosted provider save as beta (master reloaded beta's whole .env here).
        status, payload = _request(base + "/api/providers/self-hosted", profile="beta",
                                   body={"provider": "lmstudio", "model": "local-model",
                                         "base_url": "http://127.0.0.1:9/v1", "api_key": NEW_KEY})
        assert status == 200, payload

        beta_env = _read_env(root / "profiles" / "beta")
        assert beta_env.get("OPENROUTER_API_KEY") == NEW_KEY and beta_env.get("LM_API_KEY") == NEW_KEY
        observed = {who: {p: _has_key(base, cookie, p) for p in ("openrouter", "lmstudio", "deepseek")}
                    for who, cookie in (("default", None), ("alpha", "alpha"), ("beta", "beta"))}
        assert observed["default"] == {"openrouter": False, "lmstudio": False, "deepseek": False}, observed
        assert observed["alpha"] == {"openrouter": False, "lmstudio": False, "deepseek": False}, observed
        assert observed["beta"] == {"openrouter": True, "lmstudio": True, "deepseek": True}, observed
        # beta's next turn applies its own .env (the streaming turn's source), which holds the values.
        turn_env = profiles.get_profile_runtime_env(root / "profiles" / "beta")
        assert turn_env.get("OPENROUTER_API_KEY") == NEW_KEY and turn_env.get("LM_API_KEY") == NEW_KEY
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
