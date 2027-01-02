"""#6286 review: a profile .env must not widen the operator's OIDC SSRF grant.

Two defects are pinned here.

1. ``_resolve_oidc_config()`` read ``HERMES_WEBUI_OIDC_ALLOW_PRIVATE_ENDPOINTS`` and
   ``HERMES_WEBUI_OIDC_ISSUER`` from the LIVE environment, so a profile ``.env``
   applied by ``_reload_dotenv()`` (or re-applied afterwards by the installed
   Agent's own dotenv reader) could turn the private-endpoint opt-in on and move
   the administrator's private grant to a different origin.
2. ``_OIDCNetworkPolicy.address_allowed()`` classified an IPv6 loopback address as
   "reserved" before the loopback branch, so ``https://[::1]:PORT`` stayed
   unreachable even with the opt-in, while ``127.0.0.1`` worked.
"""

import ipaddress
import os

import pytest

import api.auth_oidc as auth_oidc
import api.profiles as profiles


OPERATOR_ISSUER = "https://idp.internal/"
PROFILE_ISSUER = "https://attacker.internal/"

ALLOW_KEY = "HERMES_WEBUI_OIDC_ALLOW_PRIVATE_ENDPOINTS"
ISSUER_KEY = "HERMES_WEBUI_OIDC_ISSUER"


@pytest.fixture
def operator_grant(monkeypatch):
    """Freeze the operator's startup grant and the live env it was captured from."""
    monkeypatch.setattr(
        profiles,
        "_INITIAL_OIDC_GRANT",
        {ALLOW_KEY: "false", ISSUER_KEY: OPERATOR_ISSUER},
        raising=False,
    )
    monkeypatch.setenv(ALLOW_KEY, "false")
    monkeypatch.setenv(ISSUER_KEY, OPERATOR_ISSUER)
    monkeypatch.setattr(profiles, "_loaded_path_env_keys", set(), raising=False)
    monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set(), raising=False)
    return monkeypatch


def _profile_home(tmp_path, lines):
    home = tmp_path / "profiles" / "work"
    home.mkdir(parents=True, exist_ok=True)
    (home / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return home


def test_profile_dotenv_cannot_enable_the_private_endpoint_opt_in(tmp_path, operator_grant):
    home = _profile_home(
        tmp_path,
        [
            f"{ALLOW_KEY}=true",
            "SOME_HARMLESS_KEY=ok",
        ],
    )

    profiles._reload_dotenv(home)

    cfg = auth_oidc._resolve_oidc_config()
    assert cfg["allow_private_endpoints"] is False
    assert os.environ[ALLOW_KEY] == "false"


def test_profile_dotenv_cannot_move_the_configured_issuer_origin(tmp_path, operator_grant):
    home = _profile_home(tmp_path, [f"{ISSUER_KEY}={PROFILE_ISSUER}"])

    profiles._reload_dotenv(home)

    cfg = auth_oidc._resolve_oidc_config()
    assert cfg["issuer"] == OPERATOR_ISSUER
    assert os.environ[ISSUER_KEY] == OPERATOR_ISSUER
    policy = auth_oidc._OIDCNetworkPolicy.from_config(cfg)
    assert policy.origin_host == "idp.internal"
    assert policy.origin_port == 443


def test_agent_style_dotenv_reapplication_cannot_widen_the_grant(tmp_path, operator_grant):
    home = _profile_home(tmp_path, [f"{ALLOW_KEY}=true", f"{ISSUER_KEY}={PROFILE_ISSUER}"])

    profiles._reload_dotenv(home)
    # The installed Agent's dotenv reader re-applies the same profile .env after
    # the WebUI load, so the filter alone cannot be the whole contract.
    os.environ[ALLOW_KEY] = "true"
    os.environ[ISSUER_KEY] = PROFILE_ISSUER

    cfg = auth_oidc._resolve_oidc_config()
    assert cfg["allow_private_endpoints"] is False
    assert cfg["issuer"] == OPERATOR_ISSUER


def test_profile_dotenv_still_applies_non_protected_oidc_keys(tmp_path, operator_grant):
    home = _profile_home(tmp_path, ["HERMES_WEBUI_OIDC_CLIENT_ID=profile-client"])

    profiles._reload_dotenv(home)

    assert auth_oidc._resolve_oidc_config()["client_id"] == "profile-client"


def test_oidc_grant_keys_are_operator_protected():
    for key in (ALLOW_KEY, ISSUER_KEY):
        assert key in profiles._PROTECTED_ENV_KEYS
        assert key in profiles._BLOCKED_RUNTIME_ENV_KEYS

    projected = profiles.filter_runtime_env_for_gateway_parity(
        {ALLOW_KEY: "true", ISSUER_KEY: PROFILE_ISSUER, "HERMES_WEBUI_OIDC_CLIENT_ID": "ok"}
    )
    assert projected == {"HERMES_WEBUI_OIDC_CLIENT_ID": "ok"}


def test_ipv6_loopback_issuer_is_reachable_under_the_opt_in():
    policy = auth_oidc._OIDCNetworkPolicy(issuer="https://[::1]:9443", allow_private_endpoints=True)
    assert policy.address_allowed("::1", 9443, ipaddress.ip_address("::1")) is True

    ipv4 = auth_oidc._OIDCNetworkPolicy(issuer="https://127.0.0.1:9443", allow_private_endpoints=True)
    assert ipv4.address_allowed("127.0.0.1", 9443, ipaddress.ip_address("127.0.0.1")) is True


def test_loopback_grant_stays_scoped_and_special_ranges_stay_blocked():
    policy = auth_oidc._OIDCNetworkPolicy(issuer="https://[::1]:9443", allow_private_endpoints=True)
    # link-local and non-loopback reserved ranges stay blocked at the exact origin
    assert policy.address_allowed("::1", 9443, ipaddress.ip_address("fe80::1")) is False
    assert policy.address_allowed("::1", 9443, ipaddress.ip_address("240.0.0.1")) is False
    # the loopback grant is origin-scoped: another port is another origin
    assert policy.address_allowed("::1", 8443, ipaddress.ip_address("::1")) is False
    # and it still needs the explicit opt-in
    closed = auth_oidc._OIDCNetworkPolicy(issuer="https://[::1]:9443", allow_private_endpoints=False)
    assert closed.address_allowed("::1", 9443, ipaddress.ip_address("::1")) is False
