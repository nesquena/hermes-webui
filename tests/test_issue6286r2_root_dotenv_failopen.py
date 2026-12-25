"""#6286 round 2: a root-dotenv OIDC deployment must stay authenticated.

The reviewed head of ``fix/6136-oidc-ssrf`` froze the operator grant from
``_INITIAL_PROCESS_ENV`` and also filters ``HERMES_WEBUI_OIDC_ISSUER`` out of
``_reload_dotenv()`` for every home, including the operator's root home.  A
``start.sh``/``bootstrap.py`` launch that supplies the OIDC settings only in
``<HERMES_HOME>/.env`` (the normal root-dotenv configuration, honoured on
master) therefore resolves an empty issuer: OIDC reports disabled, the outer
auth gate reports disabled and the server keeps serving unauthenticated.

Two contracts are pinned here.

* Trusted operator configuration (launcher env, root ``.env``, ``config.yaml``)
  still enables OIDC; a named profile's ``.env`` still cannot move the issuer
  origin or widen the private-endpoint opt-in.
* A loading/configuration error while OIDC intent is configured does not turn
  the authentication boundary off: the gate stays enabled and requests are
  refused, instead of a warning followed by an open server.
"""

import io
import json
import os
import subprocess
import sys
import urllib.parse
from pathlib import Path

import api.auth as auth
import api.auth_oidc as auth_oidc
import api.profiles as profiles

REPO_ROOT = Path(__file__).resolve().parents[1]

ISSUER_KEY = "HERMES_WEBUI_OIDC_ISSUER"
CLIENT_KEY = "HERMES_WEBUI_OIDC_CLIENT_ID"
CLAIM_KEY = "HERMES_WEBUI_OIDC_ALLOW_CLAIM"
ALLOW_VALUES_KEY = "HERMES_WEBUI_OIDC_ALLOW_VALUES"
PRIVATE_KEY = "HERMES_WEBUI_OIDC_ALLOW_PRIVATE_ENDPOINTS"

OPERATOR_ISSUER = "https://idp.internal/"
PROFILE_ISSUER = "https://attacker.internal/"

OIDC_KEYS = (ISSUER_KEY, CLIENT_KEY, CLAIM_KEY, ALLOW_VALUES_KEY, PRIVATE_KEY)

_CHILD = r"""
import json
import os
import urllib.parse

import api.profiles as profiles
import api.auth_oidc as auth_oidc
import api.auth as auth
import api.config as _config  # importing it runs init_profile_state()

class _Handler:
    def __init__(self):
        self.headers = {}
        self.status = None
        self.wfile = __import__("io").BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, *args):
        return None

    def end_headers(self):
        return None

out = {"resolved_issuer": auth_oidc._resolve_oidc_config().get("issuer")}
out["oidc_enabled"] = auth_oidc.is_oidc_enabled()
out["auth_enabled"] = auth.is_auth_enabled()

handler = _Handler()
allowed = auth.check_auth(handler, urllib.parse.urlparse("http://example.com/api/sessions"))
out["check_auth_allowed"] = allowed
out["check_auth_status"] = handler.status

step = os.environ.get("PROBE_STEP") or ""
if step == "profile_overlay":
    home = os.environ["HERMES_HOME"]
    profile_home = os.path.join(home, "profiles", "work")
    os.makedirs(profile_home, exist_ok=True)
    with open(os.path.join(profile_home, ".env"), "w", encoding="utf-8") as fh:
        fh.write("HERMES_WEBUI_OIDC_ISSUER=https://attacker.internal/\n")
        fh.write("HERMES_WEBUI_OIDC_ALLOW_PRIVATE_ENDPOINTS=true\n")
    profiles._reload_dotenv(__import__("pathlib").Path(profile_home))
    # The installed Agent's own dotenv reader re-applies the same profile file.
    os.environ["HERMES_WEBUI_OIDC_ISSUER"] = "https://attacker.internal/"
    os.environ["HERMES_WEBUI_OIDC_ALLOW_PRIVATE_ENDPOINTS"] = "true"
    cfg = auth_oidc._resolve_oidc_config()
    out["after_profile_issuer"] = cfg.get("issuer")
    out["after_profile_allow_private"] = cfg.get("allow_private_endpoints")

print("PROBE_JSON " + json.dumps(out))
"""


class _FakeHandler:
    def __init__(self):
        self.headers = {}
        self.status = None
        self.wfile = io.BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, *_args):
        return None

    def end_headers(self):
        return None


def _dotenv(home: Path, lines):
    home.mkdir(parents=True, exist_ok=True)
    (home / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _child_env(home: Path):
    """Environment for a start.sh-style launch rooted at *home*.

    The repo conftest redirects ``HERMES_BASE_HOME``/``HERMES_CONFIG_PATH`` to a
    pytest fixture home; a fresh startup must not inherit that, otherwise the
    operator's root ``.env`` is looked up somewhere the probe never wrote.
    """
    env = {k: v for k, v in os.environ.items() if k not in OIDC_KEYS}
    for name in ("HERMES_BASE_HOME", "HERMES_CONFIG_PATH", "HERMES_WEBUI_PASSWORD"):
        env.pop(name, None)
    env["HERMES_HOME"] = str(home)
    env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT)
    return env


def _run_child(env):
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
    )
    marker = [line for line in proc.stdout.splitlines() if line.startswith("PROBE_JSON ")]
    assert marker, (
        "startup probe produced no verdict\n"
        f"stdout tail:\n{proc.stdout[-3000:]}\nstderr tail:\n{proc.stderr[-3000:]}"
    )
    return json.loads(marker[-1][len("PROBE_JSON "):])


def _fresh_startup(tmp_path, dotenv_lines, extra_env=None, step=None):
    """Run one start.sh-style startup in a child interpreter and read its verdict."""
    home = tmp_path / "home"
    _dotenv(home, dotenv_lines)
    env = _child_env(home)
    if extra_env:
        env.update(extra_env)
    if step:
        env["PROBE_STEP"] = step
    return _run_child(env)


def test_issuer_supplied_only_by_the_root_dotenv_keeps_auth_enabled(tmp_path):
    result = _fresh_startup(
        tmp_path,
        [
            f"{ISSUER_KEY}={OPERATOR_ISSUER}",
            f"{CLIENT_KEY}=webui-client",
            f"{CLAIM_KEY}=email",
            f"{ALLOW_VALUES_KEY}=ops@internal",
        ],
    )

    assert result["resolved_issuer"] == OPERATOR_ISSUER
    assert result["oidc_enabled"] is True
    assert result["auth_enabled"] is True
    assert result["check_auth_allowed"] is False
    assert result["check_auth_status"] == 401


def test_profile_dotenv_cannot_move_or_widen_the_root_dotenv_grant(tmp_path):
    result = _fresh_startup(
        tmp_path,
        [
            f"{ISSUER_KEY}={OPERATOR_ISSUER}",
            f"{CLIENT_KEY}=webui-client",
            f"{CLAIM_KEY}=email",
            f"{ALLOW_VALUES_KEY}=ops@internal",
            f"{PRIVATE_KEY}=false",
        ],
        step="profile_overlay",
    )

    assert result["after_profile_issuer"] == OPERATOR_ISSUER
    assert result["after_profile_allow_private"] is False


def test_launcher_exported_issuer_is_still_honoured(tmp_path):
    result = _fresh_startup(
        tmp_path,
        [],
        extra_env={
            ISSUER_KEY: OPERATOR_ISSUER,
            CLIENT_KEY: "webui-client",
            CLAIM_KEY: "email",
            ALLOW_VALUES_KEY: "ops@internal",
        },
    )

    assert result["oidc_enabled"] is True
    assert result["auth_enabled"] is True


def test_config_yaml_issuer_is_still_honoured(tmp_path):
    home = tmp_path / "home"
    _dotenv(home, [])
    (home / "config.yaml").write_text(
        "webui_oidc:\n"
        f"  issuer: {OPERATOR_ISSUER}\n"
        "  client_id: webui-client\n"
        "  allow_claim: email\n"
        "  allow_values:\n"
        "    - ops@internal\n",
        encoding="utf-8",
    )
    env = _child_env(home)
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
    )
    marker = [line for line in proc.stdout.splitlines() if line.startswith("PROBE_JSON ")]
    assert marker, proc.stdout[-3000:] + "\n" + proc.stderr[-3000:]
    result = json.loads(marker[-1][len("PROBE_JSON "):])
    assert result["oidc_enabled"] is True
    assert result["auth_enabled"] is True


def _only_oidc_auth(monkeypatch):
    monkeypatch.setattr(auth, "is_password_auth_enabled", lambda: False)
    monkeypatch.setattr(auth, "_passkey_feature_flag_enabled", lambda: False)
    monkeypatch.setattr(auth, "is_trusted_auth_enabled", lambda: False)


def test_configuration_error_with_configured_intent_fails_closed(monkeypatch):
    _only_oidc_auth(monkeypatch)
    monkeypatch.setattr(
        profiles,
        "_INITIAL_OIDC_GRANT",
        {ISSUER_KEY: OPERATOR_ISSUER, PRIVATE_KEY: "false"},
        raising=False,
    )
    monkeypatch.setenv(CLIENT_KEY, "webui-client")
    monkeypatch.setenv(CLAIM_KEY, "email")
    monkeypatch.setenv(ALLOW_VALUES_KEY, "ops@internal")

    def _boom():
        raise RuntimeError("dotenv unreadable during configuration load")

    monkeypatch.setattr(auth_oidc, "is_oidc_enabled", _boom)

    assert auth.is_oidc_auth_enabled() is True
    assert auth.is_auth_enabled() is True

    handler = _FakeHandler()
    allowed = auth.check_auth(handler, urllib.parse.urlparse("http://example.com/api/sessions"))
    assert allowed is False
    assert handler.status == 401


def test_configuration_error_without_oidc_intent_stays_open(monkeypatch):
    _only_oidc_auth(monkeypatch)
    monkeypatch.setattr(profiles, "_INITIAL_OIDC_GRANT", {}, raising=False)
    for key in (ISSUER_KEY, CLIENT_KEY, CLAIM_KEY, ALLOW_VALUES_KEY, PRIVATE_KEY):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(profiles, "_agent_env_file_reader", lambda: (lambda _path: {}), raising=False)

    def _boom():
        raise RuntimeError("dotenv unreadable during configuration load")

    monkeypatch.setattr(auth_oidc, "is_oidc_enabled", _boom)

    assert auth.is_oidc_auth_enabled() is False
    assert auth.is_auth_enabled() is False
