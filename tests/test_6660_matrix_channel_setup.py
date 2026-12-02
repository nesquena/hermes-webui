"""Profile-owned Matrix channel setup API (salvage of #6660 by @tylerthibault).

Narrow rebuild: settings + masked status written to the ACTIVE profile's
``.env`` with the MATRIX_* names the Agent's registered Matrix platform reads.
Lifecycle stays with the existing ``/api/gateway/*`` owner — no second
supervisor. Stdlib fakes only: tmp profile homes, no network, no subprocess.
"""
from __future__ import annotations

import json
import os
import pathlib
import stat
from urllib.parse import urlparse

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent

TOKEN_A = "syt_dummy_matrix_token_profile_a"
PW_A = "dummy-matrix-password-a"


class _FakeHandler:
    def __init__(self):
        self.status = None
        self.sent_headers: list[tuple[str, str]] = []
        self.body = bytearray()
        self.wfile = self
        self.headers = {}

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        self.sent_headers.append((key, value))

    def end_headers(self):
        pass

    def write(self, data):
        self.body.extend(data if isinstance(data, (bytes, bytearray)) else data.encode("utf-8"))

    def get_json(self):
        return json.loads(self.body.decode("utf-8"))


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """Two profile homes; ``active['name']`` selects the request's profile."""
    from api import profiles

    root = tmp_path / "hermes"
    homes = {"alpha": root / "profiles" / "alpha", "beta": root / "profiles" / "beta"}
    for home in homes.values():
        home.mkdir(parents=True)
    homes["beta"].joinpath(".env").write_text("# beta keeps its own\nOPENROUTER_API_KEY=DUMMY_BETA_KEY\n", encoding="utf-8")
    active = {"name": "alpha"}
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: active["name"])
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: homes[active["name"]])
    for key in [k for k in os.environ if k.startswith("MATRIX_")]:
        monkeypatch.delenv(key, raising=False)
    return homes, active


def _post(monkeypatch, path, body):
    from api import routes

    monkeypatch.setattr(routes, "_check_csrf", lambda handler: True)
    monkeypatch.setattr(routes, "read_body", lambda handler: body)
    handler = _FakeHandler()
    routes.handle_post(handler, urlparse(path))
    return handler.status, handler.get_json()


def _get(path):
    from api import routes

    handler = _FakeHandler()
    routes.handle_get(handler, urlparse(path))
    return handler.status, handler.get_json()


def _env(home):
    path = home / ".env"
    out = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k] = v
    return out


def _valid(**over):
    body = {
        "profile": "alpha",
        "homeserver": "https://matrix.example.org/",
        "auth_method": "access_token",
        "access_token": TOKEN_A,
        "user_id": "@bot:example.org",
        "e2ee_mode": "optional",
        "allowed_users": ["@me:example.org", "@me:example.org", "@ops:example.org:8448"],
        "home_room": "!Abc123_-xyz",
    }
    body.update(over)
    return body


def test_save_writes_only_active_profile_env_with_agent_contract_keys(homes, monkeypatch):
    homes, _active = homes
    beta_before = (homes["beta"] / ".env").read_bytes()
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid())
    assert status == 200, data
    env = _env(homes["alpha"])
    assert env["MATRIX_HOMESERVER"] == "https://matrix.example.org"
    assert env["MATRIX_ACCESS_TOKEN"] == TOKEN_A
    assert env["MATRIX_USER_ID"] == "@bot:example.org"
    assert env["MATRIX_E2EE_MODE"] == "optional"
    assert env["MATRIX_ALLOWED_USERS"] == "@me:example.org,@ops:example.org:8448"
    assert env["MATRIX_HOME_ROOM"] == "!Abc123_-xyz"
    assert "MATRIX_PASSWORD" not in env
    assert stat.S_IMODE((homes["alpha"] / ".env").stat().st_mode) == 0o600
    assert (homes["beta"] / ".env").read_bytes() == beta_before
    assert not (homes["alpha"].parent.parent / ".env").exists()


def test_status_masks_secrets_and_reports_presence(homes, monkeypatch):
    homes, _active = homes
    _post(monkeypatch, "/api/channels/matrix", _valid())
    status, data = _get("/api/channels/matrix")
    assert status == 200
    assert TOKEN_A not in json.dumps(data)
    assert data["profile"] == "alpha"
    assert data["configured"] is True
    assert data["has_access_token"] is True and data["has_password"] is False
    assert data["auth_method"] == "access_token"
    assert data["allowed_users"] == ["@me:example.org", "@ops:example.org:8448"]
    assert data["e2ee_mode"] == "optional"


def test_status_is_per_profile_and_legacy_encryption_maps_to_required(homes):
    homes, active = homes
    homes["beta"].joinpath(".env").write_text(
        "MATRIX_HOMESERVER=https://hs.example\nMATRIX_PASSWORD=x\nMATRIX_USER_ID=@b:hs.example\nMATRIX_ENCRYPTION=true\n",
        encoding="utf-8",
    )
    _status, alpha = _get("/api/channels/matrix")
    assert alpha["configured"] is False and alpha["homeserver"] == ""
    active["name"] = "beta"
    _status, beta = _get("/api/channels/matrix")
    assert beta["profile"] == "beta" and beta["configured"] is True
    assert beta["auth_method"] == "password" and beta["e2ee_mode"] == "required"
    assert "password" not in beta and "access_token" not in beta


def test_blank_secret_keeps_saved_value_and_switching_method_drops_the_other(homes, monkeypatch):
    homes, _active = homes
    _post(monkeypatch, "/api/channels/matrix", _valid())
    status, _ = _post(monkeypatch, "/api/channels/matrix", _valid(access_token="", e2ee_mode="off"))
    assert status == 200
    assert _env(homes["alpha"])["MATRIX_ACCESS_TOKEN"] == TOKEN_A
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(auth_method="password", access_token="", password=PW_A))
    assert status == 200, data
    env = _env(homes["alpha"])
    assert env["MATRIX_PASSWORD"] == PW_A and "MATRIX_ACCESS_TOKEN" not in env
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(auth_method="password", access_token="", password="", user_id=""))
    assert status == 400 and "user ID" in data["error"]


def test_explicit_e2ee_mode_replaces_legacy_encryption_flag(homes, monkeypatch):
    homes, _active = homes
    homes["alpha"].joinpath(".env").write_text("MATRIX_ENCRYPTION=true\nOTHER=1\n", encoding="utf-8")
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(e2ee_mode="off"))
    assert status == 200, data
    env = _env(homes["alpha"])
    assert env["MATRIX_E2EE_MODE"] == "off" and "MATRIX_ENCRYPTION" not in env and env["OTHER"] == "1"


@pytest.mark.parametrize(
    "over, needle",
    [
        ({"homeserver": "http://matrix.example.org"}, "homeserver"),
        ({"homeserver": "https://user:pw@matrix.example.org"}, "homeserver"),
        ({"homeserver": "https://matrix.example.org/#frag"}, "homeserver"),
        ({"homeserver": "ftp://matrix.example.org"}, "homeserver"),
        ({"user_id": "bot@example.org"}, "user ID"),
        ({"allowed_users": []}, "allowed user"),
        ({"allowed_users": ["@ok:example.org", "not-an-id"]}, "allowed user"),
        ({"home_room": "#alias:example.org"}, "home room"),
        ({"e2ee_mode": "maybe"}, "e2ee_mode"),
        ({"auth_method": "sso"}, "auth_method"),
        ({"access_token": "tok\nMATRIX_ALLOW_ALL_USERS=true"}, "newline"),
        ({"access_token": "has space # comment"}, "access token"),
        ({"auth_method": "password", "access_token": "", "password": "pa$$word"}, "password"),
    ],
)
def test_validation_rejects_before_any_write(homes, monkeypatch, over, needle):
    homes, _active = homes
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(**over))
    assert status == 400, data
    assert needle.lower() in data["error"].lower()
    assert not (homes["alpha"] / ".env").exists()


def test_loopback_http_homeserver_and_v12_room_ids_are_accepted(homes, monkeypatch):
    homes, _active = homes
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(homeserver="http://127.0.0.1:8008", home_room="!roomv11:example.org:8448"))
    assert status == 200, data
    assert _env(homes["alpha"])["MATRIX_HOMESERVER"] == "http://127.0.0.1:8008"


def test_first_save_requires_a_secret(homes, monkeypatch):
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(access_token=""))
    assert status == 400 and "access token" in data["error"].lower()


def test_profile_mismatch_is_409_and_writes_nothing(homes, monkeypatch):
    homes, active = homes
    active["name"] = "beta"
    beta_before = (homes["beta"] / ".env").read_bytes()
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(profile="alpha"))
    assert status == 409, data
    status, _ = _post(monkeypatch, "/api/channels/matrix", {k: v for k, v in _valid().items() if k != "profile"})
    assert status == 409, "a body without the form's profile must not write either"
    status, _ = _post(monkeypatch, "/api/channels/matrix/delete", {"profile": "alpha"})
    assert status == 409
    assert (homes["beta"] / ".env").read_bytes() == beta_before
    assert not (homes["alpha"] / ".env").exists()


def test_saved_values_are_not_mirrored_into_process_env(homes, monkeypatch):
    """The WebUI process env is inherited by `hermes --profile <other> gateway …`;
    a mirrored token would let a sibling profile's gateway log in as this bot."""
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid())
    assert status == 200, data
    assert "MATRIX_ACCESS_TOKEN" not in os.environ
    assert "MATRIX_HOMESERVER" not in os.environ


def test_delete_removes_only_form_owned_keys_and_pops_stale_process_env(homes, monkeypatch):
    homes, _active = homes
    _post(monkeypatch, "/api/channels/matrix", _valid())
    with (homes["alpha"] / ".env").open("a", encoding="utf-8") as fh:
        fh.write("# keep me\nMATRIX_DEVICE_ID=DEV1\nTELEGRAM_BOT_TOKEN=DUMMY_TG\nMATRIX_ENCRYPTION=true\n")
    monkeypatch.setenv("MATRIX_ACCESS_TOKEN", "DUMMY_STALE_LAUNCH_TOKEN")
    status, data = _post(monkeypatch, "/api/channels/matrix/delete", {"profile": "alpha"})
    assert status == 200, data
    assert data["configured"] is False
    env = _env(homes["alpha"])
    assert not any(k in env for k in ("MATRIX_HOMESERVER", "MATRIX_ACCESS_TOKEN", "MATRIX_USER_ID", "MATRIX_ALLOWED_USERS", "MATRIX_HOME_ROOM", "MATRIX_E2EE_MODE", "MATRIX_ENCRYPTION"))
    assert env["MATRIX_DEVICE_ID"] == "DEV1" and env["TELEGRAM_BOT_TOKEN"] == "DUMMY_TG"
    assert "# keep me" in (homes["alpha"] / ".env").read_text(encoding="utf-8")
    assert "MATRIX_ACCESS_TOKEN" not in os.environ


def test_channel_routes_are_behind_the_global_csrf_gate():
    from api import routes

    for path in ("/api/channels/matrix", "/api/channels/matrix/delete"):
        assert not routes._csrf_exempt_path(path)


def test_no_second_gateway_supervisor_or_restart_route():
    routes_src = (REPO / "api" / "routes.py").read_text(encoding="utf-8")
    assert "/api/channels/matrix/restart" not in routes_src
    assert not (REPO / "api" / "channel_gateway_supervisor.py").exists()
    assert "HERMES_WEBUI_MATRIX_GATEWAY_ENABLED" not in routes_src
    assert "start_gateway_supervisor" not in (REPO / "server.py").read_text(encoding="utf-8")
