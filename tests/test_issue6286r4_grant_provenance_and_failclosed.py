"""#6286 round 4: operator grant provenance and fail-closed OIDC intent.

Review 2026-12-10T21:16:55Z asked for three edge cases plus one hygiene item:

1. A named-profile launch (``ctl.sh`` sources ``<HERMES_HOME>/.env`` before
   Python starts) must not poison ``_INITIAL_OIDC_GRANT`` with the named
   profile's ``.env`` values; the grant is built from ``operator_env()`` after
   ``_named_launch_home_readings()`` and the root ``.env`` layers only the
   keys still unset or empty (an explicit empty process-env value must not
   block that layering).
2. A ``config.yaml`` read failure while ``webui_oidc`` is configured there
   must not collapse to ``raw = {}`` and leave the auth gate open.
3. ``HERMES_WEBUI_OIDC_ALLOW_PRIVATE_ENDPOINTS=false`` alone is not OIDC
   intent (it must not lock out a cryptography-less install), and the intent
   check must prefer the trusted operator env over the live process env.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

ISSUER_KEY = "HERMES_WEBUI_OIDC_ISSUER"
CLIENT_KEY = "HERMES_WEBUI_OIDC_CLIENT_ID"
CLAIM_KEY = "HERMES_WEBUI_OIDC_ALLOW_CLAIM"
ALLOW_VALUES_KEY = "HERMES_WEBUI_OIDC_ALLOW_VALUES"
PRIVATE_KEY = "HERMES_WEBUI_OIDC_ALLOW_PRIVATE_ENDPOINTS"
OIDC_KEYS = (ISSUER_KEY, CLIENT_KEY, CLAIM_KEY, ALLOW_VALUES_KEY, PRIVATE_KEY)

OPERATOR_ISSUER = "https://idp.internal/"
ATTACKER_ISSUER = "https://attacker.internal/"

_GRANT_CHILD = r"""
import json

import api.profiles as profiles
import api.config  # importing runs init_profile_state()
import api.auth_oidc as auth_oidc

out = {"grant": dict(profiles._INITIAL_OIDC_GRANT)}
cfg = auth_oidc._resolve_oidc_config()
out["issuer"] = cfg.get("issuer")
out["allow_private"] = cfg.get("allow_private_endpoints")
print("PROBE_JSON " + json.dumps(out))
"""

_INTENT_CHILD = r"""
import json

import api.profiles as profiles
import api.config  # importing runs init_profile_state()
import api.auth as auth

out = {"intent": auth._has_configured_oidc_intent()}
print("PROBE_JSON " + json.dumps(out))
"""

_CONFIG_FAIL_CHILD = r"""
import json

import api.auth as auth
import api.auth_oidc as auth_oidc

def _boom():
    raise RuntimeError("config.yaml unreadable")

auth_oidc.get_config = _boom
out = {"is_oidc_auth_enabled": auth.is_oidc_auth_enabled()}
print("PROBE_JSON " + json.dumps(out))
"""

_SHARED_CONFIG_FAIL_CHILD = r"""
import json

import api.auth as auth
import api.auth_oidc as auth_oidc
import api.config as config

def _boom():
    raise RuntimeError("config.yaml unreadable")

auth_oidc.get_config = _boom
auth.get_config = _boom
config.get_config = _boom
out = {"is_oidc_auth_enabled": auth.is_oidc_auth_enabled()}
print("PROBE_JSON " + json.dumps(out))
"""

_BLOCKED_CRYPTO_CHILD = r"""
import importlib.abc
import json
import sys

class _BlockCryptography(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "cryptography" or fullname.startswith("cryptography."):
            raise ModuleNotFoundError("No module named 'cryptography'")
        return None

sys.meta_path.insert(0, _BlockCryptography())

import api.auth as auth

out = {"is_oidc_auth_enabled": auth.is_oidc_auth_enabled(),
       "is_auth_enabled": auth.is_auth_enabled()}
print("PROBE_JSON " + json.dumps(out))
"""


def _dotenv(path: Path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")


def _env(home: Path, base: Path, extra=None):
    env = {k: v for k, v in os.environ.items() if k not in OIDC_KEYS}
    for name in ("HERMES_BASE_HOME", "HERMES_CONFIG_PATH", "HERMES_WEBUI_PASSWORD"):
        env.pop(name, None)
    env["HERMES_HOME"] = str(home)
    env["HERMES_BASE_HOME"] = str(base)
    env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT)
    if extra:
        env.update(extra)
    return env


def _run(env, code):
    proc = subprocess.run(
        [sys.executable, "-c", code],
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


ROOT_DOTENV = [
    f"{ISSUER_KEY}={OPERATOR_ISSUER}",
    f"{CLIENT_KEY}=webui-client",
    f"{CLAIM_KEY}=email",
    f"{ALLOW_VALUES_KEY}=ops@internal",
    f"{PRIVATE_KEY}=false",
]


def test_named_launch_profile_dotenv_cannot_seed_the_oidc_grant(tmp_path):
    base = tmp_path / "base"
    _dotenv(base / ".env", ROOT_DOTENV)
    home = base / "profiles" / "work"
    _dotenv(home / ".env", [
        f"{ISSUER_KEY}={ATTACKER_ISSUER}",
        f"{PRIVATE_KEY}=true",
    ])
    env = _env(home, base, extra={ISSUER_KEY: ATTACKER_ISSUER, PRIVATE_KEY: "true"})

    result = _run(env, _GRANT_CHILD)

    assert result["issuer"] == OPERATOR_ISSUER
    assert result["allow_private"] is False
    assert ATTACKER_ISSUER not in result["grant"].values()


def test_explicit_empty_process_env_value_does_not_block_the_root_dotenv_grant(tmp_path):
    base = tmp_path / "base"
    _dotenv(base / ".env", ROOT_DOTENV)
    env = _env(base, base, extra={ISSUER_KEY: ""})

    result = _run(env, _GRANT_CHILD)

    assert result["issuer"] == OPERATOR_ISSUER
    assert result["allow_private"] is False


def test_config_read_failure_with_webui_oidc_in_config_fails_closed(tmp_path):
    base = tmp_path / "base"
    _dotenv(base / ".env", [])
    (base / "config.yaml").write_text(
        "webui_oidc:\n"
        f"  issuer: {OPERATOR_ISSUER}\n"
        "  client_id: webui-client\n"
        "  allow_claim: email\n"
        "  allow_values:\n"
        "    - ops@internal\n",
        encoding="utf-8",
    )
    env = _env(base, base)

    result = _run(env, _CONFIG_FAIL_CHILD)

    assert result["is_oidc_auth_enabled"] is True


def test_config_read_failure_without_any_oidc_configuration_stays_open(tmp_path):
    base = tmp_path / "base"
    _dotenv(base / ".env", [])
    env = _env(base, base)

    result = _run(env, _CONFIG_FAIL_CHILD)

    assert result["is_oidc_auth_enabled"] is False


def test_shared_config_read_failure_with_webui_oidc_in_config_fails_closed(tmp_path):
    base = tmp_path / "base"
    _dotenv(base / ".env", [])
    (base / "config.yaml").write_text(
        "webui_oidc:\n"
        f"  issuer: {OPERATOR_ISSUER}\n"
        "  client_id: webui-client\n"
        "  allow_claim: email\n"
        "  allow_values:\n"
        "    - ops@internal\n",
        encoding="utf-8",
    )
    env = _env(base, base)

    result = _run(env, _SHARED_CONFIG_FAIL_CHILD)

    assert result["is_oidc_auth_enabled"] is True


def test_shared_config_read_failure_with_unparseable_config_fails_closed(tmp_path):
    base = tmp_path / "base"
    _dotenv(base / ".env", [])
    (base / "config.yaml").write_text("webui_oidc: [unterminated\n", encoding="utf-8")
    env = _env(base, base)

    result = _run(env, _SHARED_CONFIG_FAIL_CHILD)

    assert result["is_oidc_auth_enabled"] is True


def test_shared_config_read_failure_without_webui_oidc_stays_open(tmp_path):
    base = tmp_path / "base"
    _dotenv(base / ".env", [])
    (base / "config.yaml").write_text("model: gpt-5\n", encoding="utf-8")
    env = _env(base, base)

    result = _run(env, _SHARED_CONFIG_FAIL_CHILD)

    assert result["is_oidc_auth_enabled"] is False


def test_private_endpoint_opt_out_false_alone_does_not_lock_out_without_cryptography(tmp_path):
    base = tmp_path / "base"
    _dotenv(base / ".env", [])
    env = _env(base, base, extra={PRIVATE_KEY: "false"})

    result = _run(env, _BLOCKED_CRYPTO_CHILD)

    assert result["is_oidc_auth_enabled"] is False
    assert result["is_auth_enabled"] is False


def test_private_endpoint_opt_in_true_alone_is_still_oidc_intent(tmp_path):
    base = tmp_path / "base"
    _dotenv(base / ".env", [])
    env = _env(base, base, extra={PRIVATE_KEY: "true"})

    result = _run(env, _BLOCKED_CRYPTO_CHILD)

    assert result["is_oidc_auth_enabled"] is True


def test_named_launch_profile_private_opt_in_is_not_oidc_intent(tmp_path):
    base = tmp_path / "base"
    _dotenv(base / ".env", [])
    home = base / "profiles" / "work"
    _dotenv(home / ".env", [f"{PRIVATE_KEY}=true"])
    env = _env(home, base, extra={PRIVATE_KEY: "true"})

    result = _run(env, _INTENT_CHILD)

    assert result["intent"] is False


def test_root_dotenv_issuer_is_still_oidc_intent(tmp_path):
    base = tmp_path / "base"
    _dotenv(base / ".env", ROOT_DOTENV)
    env = _env(base, base)

    result = _run(env, _INTENT_CHILD)

    assert result["intent"] is True
