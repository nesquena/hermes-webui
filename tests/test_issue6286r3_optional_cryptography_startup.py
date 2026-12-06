"""#6286 round 3: a cryptography-less install must still start.

``requirements.txt`` lists ``cryptography`` for the optional OIDC/passkey
support, but the ``browser-smoke`` workflow installs only ``pyyaml`` and
``playwright`` and then boots ``server.py``.  ``server.py`` calls
``get_oidc_startup_warning()`` unconditionally at startup, so an unguarded
``from api import auth_oidc`` there aborts the process with
``ModuleNotFoundError: No module named 'cryptography'`` before the socket is
bound.

These cases pin the contract: the optional dependency may not brick startup.
When OIDC intent is configured but the dependency is missing, the warning has
to say the OIDC configuration is unusable and the authentication gate must
stay closed (401), instead of an open server.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import api.auth as auth

REPO_ROOT = Path(__file__).resolve().parents[1]

ISSUER_KEY = "HERMES_WEBUI_OIDC_" + "ISSUER"
CLIENT_KEY = "HERMES_WEBUI_OIDC_" + "CLIENT_ID"
CLAIM_KEY = "HERMES_WEBUI_OIDC_" + "ALLOW_CLAIM"
ALLOW_VALUES_KEY = "HERMES_WEBUI_OIDC_" + "ALLOW_VALUES"

OIDC_KEYS = (ISSUER_KEY, CLIENT_KEY, CLAIM_KEY, ALLOW_VALUES_KEY)

OPERATOR_ISSUER = "https://idp.internal/"

_BLOCKED_CHILD = r"""
import importlib.abc
import io
import json
import os
import sys
import urllib.parse

sys.path.insert(0, os.getcwd())

if os.environ.get("PROBE_BLOCK_CRYPTOGRAPHY") == "1":
    class _BlockCryptography(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "cryptography" or fullname.startswith("cryptography."):
                raise ModuleNotFoundError("No module named 'cryptography'")
            return None

    sys.meta_path.insert(0, _BlockCryptography())

import api.auth as auth  # noqa: E402

out = {}
try:
    out["warning"] = auth.get_oidc_startup_warning()
    out["warning_raised"] = None
except BaseException as exc:  # noqa: BLE001 - report the crash class
    out["warning"] = None
    out["warning_raised"] = type(exc).__name__


class _Handler:
    def __init__(self):
        self.headers = {}
        self.status = None
        self.wfile = io.BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, *args):
        return None

    def end_headers(self):
        return None


out["oidc_enabled"] = auth.is_oidc_auth_enabled()
out["auth_enabled"] = auth.is_auth_enabled()
handler = _Handler()
out["allowed"] = auth.check_auth(
    handler, urllib.parse.urlparse("http://example.com/api/sessions")
)
out["status"] = handler.status
print("PROBE_JSON " + json.dumps(out))
"""


def _run_blocked_child(tmp_path, extra_env=None, block_cryptography=True):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in OIDC_KEYS}
    for name in ("HERMES_BASE_HOME", "HERMES_CONFIG_PATH", "HERMES_WEBUI_PASSWORD"):
        env.pop(name, None)
    env["HERMES_HOME"] = str(home)
    env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["PROBE_BLOCK_CRYPTOGRAPHY"] = "1" if block_cryptography else "0"
    if extra_env:
        env.update(extra_env)

    proc = subprocess.run(
        [sys.executable, "-c", _BLOCKED_CHILD],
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
        "cryptography-blocked startup probe produced no verdict\n"
        f"stdout tail:\n{proc.stdout[-3000:]}\nstderr tail:\n{proc.stderr[-3000:]}"
    )
    return json.loads(marker[-1][len("PROBE_JSON "):])


def test_startup_without_cryptography_does_not_crash_when_oidc_is_unconfigured(tmp_path):
    result = _run_blocked_child(tmp_path)

    assert result["warning_raised"] is None
    assert result["warning"] is None
    assert result["oidc_enabled"] is False
    assert result["auth_enabled"] is False
    assert result["allowed"] is True


def test_startup_without_cryptography_reports_unusable_oidc_and_refuses_requests(tmp_path):
    result = _run_blocked_child(
        tmp_path,
        extra_env={
            ISSUER_KEY: OPERATOR_ISSUER,
            CLIENT_KEY: "webui-client",
            CLAIM_KEY: "email",
            ALLOW_VALUES_KEY: "ops@internal",
        },
    )

    assert result["warning_raised"] is None
    assert isinstance(result["warning"], str) and result["warning"].strip()
    assert "OIDC" in result["warning"]
    assert result["oidc_enabled"] is True
    assert result["auth_enabled"] is True
    assert result["allowed"] is False
    assert result["status"] == 401


def test_configured_oidc_still_resolves_without_a_warning(tmp_path):
    """Control: with the dependency present the resolved configuration wins."""
    result = _run_blocked_child(
        tmp_path,
        extra_env={
            ISSUER_KEY: OPERATOR_ISSUER,
            CLIENT_KEY: "webui-client",
            CLAIM_KEY: "email",
            ALLOW_VALUES_KEY: "ops@internal",
        },
        block_cryptography=False,
    )

    assert result["warning_raised"] is None
    assert result["warning"] is None
    assert result["oidc_enabled"] is True
    assert result["allowed"] is False


def test_missing_allow_values_is_still_reported_with_the_dependency(tmp_path):
    """Control: the partial-configuration warning keeps naming the missing field."""
    result = _run_blocked_child(
        tmp_path,
        extra_env={
            ISSUER_KEY: OPERATOR_ISSUER,
            CLIENT_KEY: "webui-client",
            CLAIM_KEY: "email",
        },
        block_cryptography=False,
    )

    assert result["warning_raised"] is None
    assert isinstance(result["warning"], str)
    assert "missing" in result["warning"]
    assert "allow_values" in result["warning"]


def test_warning_helper_survives_a_resolver_that_raises(monkeypatch):
    """A resolver failure with intent configured reports it instead of raising."""
    import api.auth_oidc as auth_oidc

    for key in OIDC_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(ISSUER_KEY, OPERATOR_ISSUER)

    def _boom(config_loader=None):
        raise RuntimeError("discovery metadata unreadable")

    monkeypatch.setattr(auth_oidc, "_resolve_oidc_config", _boom)

    warning = auth.get_oidc_startup_warning()

    assert isinstance(warning, str) and warning.strip()
    assert "could not be resolved" in warning
