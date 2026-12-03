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


def _env_lines(home):
    """Raw (key, value) assignments in file order; ``export K`` stays distinct from ``K``."""
    path = home / ".env"
    out = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out.append((k, v))
    return out


def _env(home):
    return dict(_env_lines(home))


def _identity(home):
    """Changes whenever the file is rewritten (the writer always replaces the inode)."""
    st = (home / ".env").stat()
    return st.st_ino, st.st_mtime_ns, st.st_size


_BY_HAND = "Edit its Matrix settings by hand"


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
        ({"homeserver": "https://matrix.example.org/a b"}, "homeserver"),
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


def test_delete_removes_every_copy_of_form_owned_keys_and_keeps_other_lines_byte_for_byte(homes, monkeypatch):
    """The Agent's dotenv parser reads ``export KEY=`` lines and lets the last copy
    win, so any copy Remove skipped would keep the bot logging in."""
    homes, _active = homes
    owned = [b"MATRIX_HOMESERVER=https://old.example.org\n", b"export MATRIX_ACCESS_TOKEN=DUMMY_OLD_EXPORTED\n",
             b"MATRIX_ACCESS_TOKEN=DUMMY_OLD_PLAIN\r\n", b"  export\tMATRIX_PASSWORD = DUMMY_OLD_PW\n",
             b"MATRIX_ENCRYPTION=true\n", b"MATRIX_ALLOWED_USERS=@me:example.org\n", b"MATRIX_ACCESS_TOKEN=DUMMY_OLD_DUP\n"]
    kept = [b"# keep me  \r\n", b"MATRIX_DEVICE_ID=DEV1\n", b"export TELEGRAM_BOT_TOKEN=DUMMY_TG\n",
            b"# MATRIX_ACCESS_TOKEN=only-a-comment\n", b"MATRIX_RECOVERY_KEY=DUMMY_RECOVERY\n", b"\n", b"LAST_LINE_NO_EOL=1"]
    (homes["alpha"] / ".env").write_bytes(b"".join(line for pair in zip(owned, kept, strict=True) for line in pair))
    _status, before = _get("/api/channels/matrix")
    assert before["configured"] is True and before["has_access_token"] is True and before["has_password"] is True
    status, data = _post(monkeypatch, "/api/channels/matrix/delete", {"profile": "alpha"})
    assert status == 200, data
    assert data["configured"] is False and data["has_access_token"] is False and data["has_password"] is False
    assert (homes["alpha"] / ".env").read_bytes() == b"".join(kept)


def test_matrix_writes_leave_the_shared_process_env_alone(homes, monkeypatch):
    """The WebUI process env is shared: it holds the launcher's values and whatever
    profile .env was loaded into it, and every gateway the WebUI starts inherits it.
    Editing this profile's settings must neither add values to it nor delete any."""
    launch = {"MATRIX_ACCESS_TOKEN": "DUMMY_LAUNCH_TOKEN", "MATRIX_PASSWORD": "DUMMY_LAUNCH_PW",
              "MATRIX_HOMESERVER": "https://launch.example.org", "MATRIX_ENCRYPTION": "true",
              "MATRIX_HOME_ROOM": "!launch:example.org"}
    for key, value in launch.items():
        monkeypatch.setenv(key, value)
    for body in (_valid(), _valid(auth_method="password", access_token="", password=PW_A, home_room="")):
        status, data = _post(monkeypatch, "/api/channels/matrix", body)
        assert status == 200, data
    status, data = _post(monkeypatch, "/api/channels/matrix/delete", {"profile": "alpha"})
    assert status == 200, data
    assert {key: os.environ.get(key) for key in launch} == launch
    assert "MATRIX_USER_ID" not in os.environ and "MATRIX_ALLOWED_USERS" not in os.environ


def test_shared_env_writer_still_mirrors_and_pops_for_its_existing_callers(tmp_path, monkeypatch):
    from api.providers import _write_env_file

    monkeypatch.setenv("WEBUI_6660_PROBE_KEY", "before")  # restored after the test
    path = tmp_path / "shared-writer.env"
    _write_env_file(path, {"WEBUI_6660_PROBE_KEY": "DUMMY_PROBE"})
    assert os.environ["WEBUI_6660_PROBE_KEY"] == "DUMMY_PROBE"
    _write_env_file(path, {"WEBUI_6660_PROBE_KEY": None})
    assert "WEBUI_6660_PROBE_KEY" not in os.environ


def test_status_counts_export_lines_and_the_last_copy_wins(homes):
    homes, _active = homes
    (homes["alpha"] / ".env").write_text(
        "export MATRIX_HOMESERVER=https://hs.example.org\nexport MATRIX_ACCESS_TOKEN=DUMMY_EXPORTED_TOKEN\n"
        "MATRIX_E2EE_MODE=required\nMATRIX_E2EE_MODE=off\nMATRIX_PASSWORD=DUMMY_OLD_PW\nMATRIX_PASSWORD=\n",
        encoding="utf-8",
    )
    _status, data = _get("/api/channels/matrix")
    assert data["configured"] is True and data["homeserver"] == "https://hs.example.org"
    assert data["has_access_token"] is True and data["has_password"] is False
    assert data["e2ee_mode"] == "off"


def test_save_collapses_copies_and_switching_method_drops_every_old_secret(homes, monkeypatch):
    homes, _active = homes
    (homes["alpha"] / ".env").write_text(
        "export MATRIX_HOMESERVER=https://old.example.org\n# note\nMATRIX_HOMESERVER=https://older.example.org\n"
        "OTHER=1\nexport MATRIX_ACCESS_TOKEN=DUMMY_OLD_EXPORTED\nMATRIX_ACCESS_TOKEN=DUMMY_OLD_PLAIN\n",
        encoding="utf-8",
    )
    # A blank token keeps the saved one, exported or not.
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(access_token=""))
    assert status == 200, data
    assert data["has_access_token"] is True and data["homeserver"] == "https://matrix.example.org"
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(auth_method="password", access_token="", password=PW_A))
    assert status == 200, data
    assert data["has_access_token"] is False and data["auth_method"] == "password"
    assert _env_lines(homes["alpha"]) == [
        ("export MATRIX_HOMESERVER", "https://matrix.example.org"),  # first copy replaced in place, the other dropped
        ("OTHER", "1"),
        ("MATRIX_USER_ID", "@bot:example.org"),
        ("MATRIX_E2EE_MODE", "optional"),
        ("MATRIX_ALLOWED_USERS", "@me:example.org,@ops:example.org:8448"),
        ("MATRIX_HOME_ROOM", "!Abc123_-xyz"),
        ("MATRIX_PASSWORD", PW_A),
    ]


@pytest.mark.parametrize(
    "over, label",
    [
        ({"homeserver": "https://matrix.exa\x00mple.org"}, "homeserver"),
        ({"homeserver": "https://matrix.example.org/\x1b[0m"}, "homeserver"),
        ({"access_token": "syt_dummy\x00token"}, "access token"),
        ({"access_token": "syt_dummy\x7ftoken"}, "access token"),
        ({"user_id": "@bot\x00:example.org"}, "user ID"),
        ({"auth_method": "password", "access_token": "", "password": "dummy\x01pw"}, "password"),
        ({"password": "dummy\x00unused"}, "password"),  # validated even when the other method is chosen
        ({"home_room": "!room\x00:example.org"}, "home room"),
        ({"allowed_users": ["@me:example.org", "@ops\x00:example.org"]}, "allowed user"),
        ({"allowed_users": "@me:example.org\n@ops\t:example.org"}, "allowed user"),
    ],
)
def test_control_characters_are_rejected_in_every_field_before_any_write(homes, monkeypatch, over, label):
    homes, _active = homes
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(**over))
    assert status == 400, data
    assert label.lower() in data["error"].lower() and "control characters" in data["error"]
    assert not (homes["alpha"] / ".env").exists()


def test_allowed_users_text_is_one_id_per_line_deduplicated_in_order(homes, monkeypatch):
    users = "@b:example.org\r\n@a:example.org\n\n@b:example.org, @c:example.org\n"
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(allowed_users=users))
    assert status == 200, data
    assert data["allowed_users"] == ["@b:example.org", "@a:example.org", "@c:example.org"]


@pytest.mark.parametrize(
    "over, label",
    [
        ({"homeserver": "https://" + "h" * 4100 + ".example.org"}, "homeserver"),
        ({"access_token": "t" * 4097}, "access token"),
        ({"user_id": "@" + "u" * 4100 + ":example.org"}, "user ID"),
        ({"auth_method": "password", "access_token": "", "password": "p" * 4097}, "password"),
        ({"home_room": "!" + "r" * 4100}, "home room"),
    ],
)
def test_oversized_fields_are_rejected_before_any_write(homes, monkeypatch, over, label):
    homes, _active = homes
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(**over))
    assert status == 400, data
    assert label.lower() in data["error"].lower() and "too long" in data["error"]
    assert not (homes["alpha"] / ".env").exists()


def test_allowed_users_are_capped_by_count_and_total_size(homes, monkeypatch):
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(access_token="t" * 4096))
    assert status == 200, data  # 4096 characters is still allowed
    users = [f"@u{i}:example.org" for i in range(256)]
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(allowed_users=users + users[:10]))
    assert status == 200, data
    assert data["allowed_users"] == users  # 256 distinct IDs, repeats dropped, order kept
    for too_big in ([*users, "@u256:example.org"], ["@" + "a" * 300 + f"{i}:example.org" for i in range(60)]):
        status, data = _post(monkeypatch, "/api/channels/matrix", _valid(allowed_users=too_big))
        assert status == 400 and "at most 256" in data["error"], data
    assert _get("/api/channels/matrix")[1]["allowed_users"] == users  # the rejected saves wrote nothing


def test_lines_inside_a_multiline_value_are_never_edited(homes, monkeypatch):
    """A form-owned line inside another key's quoted multi-line value is not an
    assignment. Editing it would break that value and drop the real token below."""
    homes, _active = homes
    (homes["alpha"] / ".env").write_text(
        'EXISTING_SCRIPT="echo before\nMATRIX_ACCESS_TOKEN=DUMMY_TOKEN_IN_SCRIPT\necho after"\n'
        "MATRIX_HOMESERVER=https://matrix.example.org\nMATRIX_ACCESS_TOKEN=DUMMY_ACTUAL_TOKEN\n",
        encoding="utf-8",
    )
    before, lines = _identity(homes["alpha"]), _env_lines(homes["alpha"])
    for path, body in (
        ("/api/channels/matrix", _valid(access_token="syt_dummy_replacement")),
        ("/api/channels/matrix", _valid(auth_method="password", access_token="", password=PW_A)),
        ("/api/channels/matrix/delete", {"profile": "alpha"}),
    ):
        status, data = _post(monkeypatch, path, body)
        assert status == 400 and _BY_HAND in data["error"], (path, data)
    assert _identity(homes["alpha"]) == before and _env_lines(homes["alpha"]) == lines
    _status, data = _get("/api/channels/matrix")
    assert data["editable"] is False and data["has_access_token"] is True
    assert "DUMMY_ACTUAL_TOKEN" not in json.dumps(data) and "DUMMY_TOKEN_IN_SCRIPT" not in json.dumps(data)


def test_remove_drops_a_bom_prefixed_first_line_and_keeps_the_bom(homes, monkeypatch):
    homes, _active = homes
    path = homes["alpha"] / ".env"
    path.write_bytes(b"\xef\xbb\xbfMATRIX_ACCESS_TOKEN=DUMMY_BOM_TOKEN\nMATRIX_HOMESERVER=https://hs.example.org\nOTHER=1\n")
    _status, data = _get("/api/channels/matrix")
    assert data["editable"] is True and data["has_access_token"] is True and data["configured"] is True
    status, data = _post(monkeypatch, "/api/channels/matrix/delete", {"profile": "alpha"})
    assert status == 200, data
    assert data["has_access_token"] is False and data["configured"] is False
    assert _env_lines(homes["alpha"]) == [("\ufeffOTHER", "1")]  # token gone, the BOM still leads the file
    path.write_bytes(b"\xef\xbb\xbfexport MATRIX_ACCESS_TOKEN=DUMMY_BOM_TOKEN\n")
    status, data = _post(monkeypatch, "/api/channels/matrix/delete", {"profile": "alpha"})
    assert status == 200, data
    assert path.stat().st_size == 0  # nothing left, so no BOM either


def test_a_quoted_key_file_is_refused_and_left_unchanged(homes, monkeypatch):
    homes, _active = homes
    (homes["alpha"] / ".env").write_text(
        "'MATRIX_ACCESS_TOKEN'=DUMMY_QUOTED_KEY_TOKEN\nMATRIX_HOMESERVER=https://hs.example.org\n", encoding="utf-8"
    )
    before = _identity(homes["alpha"])
    _status, data = _get("/api/channels/matrix")
    assert data["editable"] is False and data["has_access_token"] is True  # best effort: the Agent reads it
    assert "DUMMY_QUOTED_KEY_TOKEN" not in json.dumps(data)
    for path, body in (
        ("/api/channels/matrix/delete", {"profile": "alpha"}),
        ("/api/channels/matrix", _valid(auth_method="password", access_token="", password=PW_A)),
    ):
        status, data = _post(monkeypatch, path, body)
        assert status == 400 and _BY_HAND in data["error"], (path, data)
    assert _identity(homes["alpha"]) == before


def test_a_variable_reference_in_a_matrix_setting_makes_the_form_refuse_every_write(homes, monkeypatch):
    """The Agent expands the token to empty and logs in with the password. Read
    literally, the form would see a saved token and a blank save would drop the
    password, leaving the gateway with no usable credential."""
    homes, _active = homes
    (homes["alpha"] / ".env").write_text(
        "EMPTY_MATRIX_TOKEN=\nMATRIX_ACCESS_TOKEN=${EMPTY_MATRIX_TOKEN}\nMATRIX_PASSWORD=DUMMY_PW\n"
        "MATRIX_USER_ID=@bot:example.org\nMATRIX_HOMESERVER=https://matrix.example.org\n"
        "MATRIX_ALLOWED_USERS=@me:example.org\n",
        encoding="utf-8",
    )
    before, lines = _identity(homes["alpha"]), _env_lines(homes["alpha"])
    _status, shown = _get("/api/channels/matrix")
    assert shown["editable"] is False
    for path, body in (
        ("/api/channels/matrix", _valid(access_token="")),
        ("/api/channels/matrix", _valid(auth_method="password", access_token="", password="")),
        ("/api/channels/matrix/delete", {"profile": "alpha"}),
    ):
        status, data = _post(monkeypatch, path, body)
        assert status == 400 and _BY_HAND in data["error"], (path, data)
    assert _identity(homes["alpha"]) == before and _env_lines(homes["alpha"]) == lines


def test_an_unrelated_multiline_value_makes_the_form_refuse_every_write(homes, monkeypatch):
    homes, _active = homes
    (homes["alpha"] / ".env").write_text(
        "MATRIX_HOMESERVER=https://hs.example.org\nMATRIX_ACCESS_TOKEN=DUMMY_TOKEN\nNOTES=\"line one\nMORE=line two\"\n",
        encoding="utf-8",
    )
    before, lines = _identity(homes["alpha"]), _env_lines(homes["alpha"])
    for path, body in (
        ("/api/channels/matrix", _valid()),
        # The file problem is reported first, not "password is required".
        ("/api/channels/matrix", _valid(auth_method="password", access_token="", password="")),
        ("/api/channels/matrix/delete", {"profile": "alpha"}),
    ):
        status, data = _post(monkeypatch, path, body)
        assert status == 400 and _BY_HAND in data["error"], (path, data)
    assert _identity(homes["alpha"]) == before and _env_lines(homes["alpha"]) == lines


@pytest.mark.parametrize(
    "content, editable",
    [
        ("# comment\n\n  export MATRIX_HOMESERVER = https://hs.example.org # inline\r\n", True),
        ("A='it\\'s' # c\nB=\"say \\\"hi\\\"\"\nC=\nD=unquoted 'with\" quotes\n", True),
        ("\ufeffA=1\nB=2", True),
        ('NOTES="line one\nMORE=line two"\n', False),  # multi-line value (its second line alone looks fine)
        ("'MATRIX_ACCESS_TOKEN'=x\n", False),  # quoted key
        ('A= "x\nB="y"\n', False),  # blanks, then a quote that does not close on its line
        ("A='a\\' # note\nB='x'\n", False),  # \' does not close a single-quoted value
        ('A="a\\" # note\nB="x"\n', False),  # \" does not close a double-quoted value
        ('A="x" trailing\n', False),
        ("JUST_A_KEY\n", False),
        ("export =1\n", False),
        ("my.key=1\n", False),
        ("A=1\n\ufeffB=2\n", False),  # a BOM is only allowed at the very start
        ("A=\x00'x\nB=1'\n", False),  # the Agent drops NULs first, so this is a multi-line value
        ("A=1\x00\n", False),
        # The Agent expands ${VAR}; an owned key using one is never edited, quoted or not.
        ("MATRIX_ACCESS_TOKEN=${EMPTY_MATRIX_TOKEN}\n", False),
        ("export MATRIX_PASSWORD='${PW}'\n", False),
        ('MATRIX_E2EE_MODE="${MODE:-required}" # c\n', False),
        ("OTHER=${HOME}/x\nMATRIX_HOMESERVER=https://hs.example.org\n", True),  # not a Matrix setting
        # python-dotenv 1.2.2 and 1.2.4 read a Matrix setting written blank-then-# differently.
        ("MATRIX_E2EE_MODE= # later\n", False),
        ("export MATRIX_ACCESS_TOKEN =\t# todo\n", False),
        ("MATRIX_PASSWORD=\u00a0# x\n", False),
        ("MATRIX_E2EE_MODE=#x\n", True),  # no blank before "#": both read "#x"
        ("NOTES= # c\nMATRIX_HOMESERVER=https://hs.example.org\n", True),  # not a Matrix setting
    ],
)
def test_get_reports_whether_the_form_can_edit_the_file(homes, content, editable):
    homes, _active = homes
    assert _get("/api/channels/matrix")[1]["editable"] is True  # no file yet
    (homes["alpha"] / ".env").write_text(content, encoding="utf-8", newline="")
    status, data = _get("/api/channels/matrix")
    assert status == 200 and data["editable"] is editable


def test_inline_comment_on_e2ee_survives_a_save_that_does_not_touch_it(homes, monkeypatch):
    """The Agent reads ``required # pinned`` as ``required``. If the form showed it as
    off, posting the form back unchanged would silently turn encryption off."""
    homes, _active = homes
    (homes["alpha"] / ".env").write_text(
        "MATRIX_HOMESERVER=https://matrix.example.org\nMATRIX_ACCESS_TOKEN=DUMMY_TOKEN\n"
        "MATRIX_E2EE_MODE=required # pinned\nMATRIX_ALLOWED_USERS=@me:example.org\n",
        encoding="utf-8",
    )
    _status, shown = _get("/api/channels/matrix")
    # What the UI posts when nothing was changed: the shown values, secrets left blank.
    body = {key: shown[key] for key in ("profile", "homeserver", "auth_method", "user_id", "allowed_users",
                                        "home_room", "e2ee_mode")}
    status, data = _post(monkeypatch, "/api/channels/matrix", {**body, "access_token": "", "password": ""})
    assert status == 200, data
    # The E2EE line was not part of the change, so it is left byte-for-byte, comment included.
    assert _env(homes["alpha"])["MATRIX_E2EE_MODE"] == "required # pinned"
    assert shown["e2ee_mode"] == data["e2ee_mode"] == "required"


def _unchanged_body(shown, **over):
    """What the UI posts when nothing was changed: the shown values, secrets left blank."""
    body = {key: shown[key] for key in ("profile", "homeserver", "auth_method", "user_id", "allowed_users",
                                        "home_room", "e2ee_mode")}
    return {**body, "access_token": "", "password": "", **over}


def test_legacy_encryption_on_reads_as_required_and_an_unchanged_save_keeps_it(homes, monkeypatch):
    """The Agent's env bridge treats MATRIX_ENCRYPTION=on as true (is_truthy_value)."""
    homes, _active = homes
    (homes["alpha"] / ".env").write_text(
        "MATRIX_HOMESERVER=https://matrix.example.org\nMATRIX_ACCESS_TOKEN=DUMMY_TOKEN\n"
        "MATRIX_ENCRYPTION=on\nMATRIX_ALLOWED_USERS=@me:example.org\n",
        encoding="utf-8",
    )
    _status, shown = _get("/api/channels/matrix")
    assert shown["e2ee_mode"] == "required"
    status, data = _post(monkeypatch, "/api/channels/matrix", _unchanged_body(shown, allowed_users=["@me:example.org",
                                                                                                    "@ops:example.org"]))
    assert status == 200, data
    env = _env(homes["alpha"])
    assert env["MATRIX_ENCRYPTION"] == "on" and "MATRIX_E2EE_MODE" not in env
    assert env["MATRIX_ALLOWED_USERS"] == "@me:example.org,@ops:example.org"


def test_a_save_that_keeps_the_shown_mode_writes_no_e2ee_keys(homes, monkeypatch):
    """With no E2EE line in .env the form shows off, but config.yaml may set
    platforms.matrix.e2ee_mode, which the form cannot see. An unchanged save must not
    write MATRIX_E2EE_MODE=off over it; a real change still writes the mode."""
    homes, _active = homes
    (homes["alpha"] / ".env").write_text(
        "MATRIX_HOMESERVER=https://matrix.example.org\nMATRIX_ACCESS_TOKEN=DUMMY_TOKEN\n"
        "MATRIX_ALLOWED_USERS=@me:example.org\n",
        encoding="utf-8",
    )
    _status, shown = _get("/api/channels/matrix")
    assert shown["e2ee_mode"] == "off"
    status, data = _post(monkeypatch, "/api/channels/matrix", _unchanged_body(shown, home_room="!Abc123_-xyz"))
    assert status == 200, data
    env = _env(homes["alpha"])
    assert "MATRIX_E2EE_MODE" not in env and "MATRIX_ENCRYPTION" not in env
    assert env["MATRIX_HOME_ROOM"] == "!Abc123_-xyz"
    status, data = _post(monkeypatch, "/api/channels/matrix", _unchanged_body(shown, e2ee_mode="required"))
    assert status == 200, data
    assert _env(homes["alpha"])["MATRIX_E2EE_MODE"] == "required"


def test_a_matrix_setting_written_as_blank_then_a_comment_locks_the_form(homes, monkeypatch):
    """python-dotenv 1.2.2 (the Agent below Python 3.14) reads ``KEY= # note`` as
    "# note"; 1.2.4 reads it as empty. The form can't know which one the gateway
    runs, so it shows the weaker state (no saved token, no encryption) and writes nothing."""
    homes, _active = homes
    (homes["alpha"] / ".env").write_text(
        "MATRIX_HOMESERVER=https://matrix.example.org\nMATRIX_ACCESS_TOKEN= # todo\n"
        "MATRIX_ALLOWED_USERS=@me:example.org\n",
        encoding="utf-8",
    )
    before, lines = _identity(homes["alpha"]), _env_lines(homes["alpha"])
    _status, shown = _get("/api/channels/matrix")
    assert shown["editable"] is False
    assert shown["has_access_token"] is False and shown["configured"] is False
    status, data = _post(monkeypatch, "/api/channels/matrix", _unchanged_body(shown, access_token=TOKEN_A))
    assert status == 400 and _BY_HAND in data["error"]
    assert _identity(homes["alpha"]) == before and _env_lines(homes["alpha"]) == lines


@pytest.mark.parametrize("blank", [" ", "\t", "\u00a0"])
def test_an_e2ee_mode_written_as_blank_then_a_comment_never_shows_encryption(homes, monkeypatch, blank):
    """With MATRIX_ENCRYPTION=true, a 1.2.2 Agent reads the explicit mode "# later" and
    runs with encryption off; a 1.2.4 Agent falls back to the flag. The form must not
    claim encryption the gateway may not have, nor save over the ambiguous line."""
    homes, _active = homes
    (homes["alpha"] / ".env").write_text(
        f"MATRIX_HOMESERVER=https://matrix.example.org\nMATRIX_ACCESS_TOKEN=DUMMY_TOKEN\n"
        f"MATRIX_E2EE_MODE={blank}# later\nMATRIX_ENCRYPTION=true\nMATRIX_ALLOWED_USERS=@me:example.org\n",
        encoding="utf-8",
    )
    before, lines = _identity(homes["alpha"]), _env_lines(homes["alpha"])
    _status, shown = _get("/api/channels/matrix")
    assert shown["e2ee_mode"] == "off" and shown["editable"] is False
    status, data = _post(monkeypatch, "/api/channels/matrix", _unchanged_body(shown, e2ee_mode="required"))
    assert status == 400 and _BY_HAND in data["error"]
    assert _identity(homes["alpha"]) == before and _env_lines(homes["alpha"]) == lines


# Single editable lines and the value python-dotenv reads for them (checked against
# python-dotenv itself below when it is installed).
# python-dotenv 1.2.4 reads blanks-then-# as empty; 1.2.2 reads the comment as the value.
# Only a key the form doesn't own stays editable written that way.
_BLANKS_THEN_COMMENT = "MATRIX_DEVICE_ID= # after the blanks this is a comment"
_DOTENV_VALUES = [
    ("MATRIX_E2EE_MODE=required # pinned", "MATRIX_E2EE_MODE", "required"),
    ("MATRIX_HOMESERVER=https://hs.example.org\t# tab before the comment", "MATRIX_HOMESERVER", "https://hs.example.org"),
    ("MATRIX_ALLOWED_USERS=@a:example.org,@b:example.org   #team", "MATRIX_ALLOWED_USERS", "@a:example.org,@b:example.org"),
    ("export MATRIX_HOME_ROOM = !room:example.org # r", "MATRIX_HOME_ROOM", "!room:example.org"),
    ("MATRIX_USER_ID='@bot:example.org' # quoted", "MATRIX_USER_ID", "@bot:example.org"),
    ('MATRIX_ACCESS_TOKEN="tok\\"en" # escaped quote', "MATRIX_ACCESS_TOKEN", 'tok"en'),
    ("MATRIX_PASSWORD='it\\'s'", "MATRIX_PASSWORD", "it's"),
    ('MATRIX_PASSWORD="a\\tb # not a comment"', "MATRIX_PASSWORD", "a\tb # not a comment"),
    ("MATRIX_ENCRYPTION=true#no-blank-so-not-a-comment", "MATRIX_ENCRYPTION", "true#no-blank-so-not-a-comment"),
    ("MATRIX_E2EE_MODE=   optional   ", "MATRIX_E2EE_MODE", "optional"),
    ("MATRIX_HOMESERVER=", "MATRIX_HOMESERVER", ""),
    (_BLANKS_THEN_COMMENT, "MATRIX_DEVICE_ID", ""),
]


@pytest.mark.parametrize("line, key, expected", _DOTENV_VALUES)
def test_form_reads_values_like_python_dotenv(tmp_path, line, key, expected):
    from api import matrix_channel

    path = tmp_path / "matrix-values"
    path.write_text("OTHER=1\n" + line + "\n", encoding="utf-8")
    values, editable = matrix_channel._read_env(path)
    assert editable is True and values[key] == expected


@pytest.mark.parametrize("line, key, expected", _DOTENV_VALUES)
def test_expected_values_are_what_python_dotenv_reads(line, key, expected):
    import importlib.metadata
    import io
    import re

    dotenv = pytest.importorskip("dotenv")
    if line == _BLANKS_THEN_COMMENT:
        found = re.match(r"(\d+)\.(\d+)\.(\d+)", importlib.metadata.version("python-dotenv"))
        if found is None or tuple(int(part) for part in found.groups()) < (1, 2, 4):
            pytest.skip("python-dotenv < 1.2.4 reads the comment as the value; the form uses the 1.2.4 reading")
    assert dotenv.dotenv_values(stream=io.StringIO(line + "\n"), interpolate=False)[key] == expected


def test_a_stale_blank_token_save_cannot_drop_both_secrets(homes, monkeypatch):
    """Tab A was loaded with a saved token and saves with the token left blank while
    tab B switches the profile to password login. A's save must judge "blank keeps
    the saved token" against the file as it is under the lock, after B's write, and
    refuse, instead of removing B's password and leaving no secret at all."""
    from api import streaming

    homes, _active = homes
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid())
    assert status == 200 and data["has_access_token"] is True, data
    real_lock, fired = streaming._ENV_LOCK, []

    class _BLandsFirst:
        """The first time A's save takes the env lock, B's whole save runs first."""

        def __enter__(self):
            if not fired:
                fired.append(True)
                b_status, b_data = _post(monkeypatch, "/api/channels/matrix",
                                         _valid(auth_method="password", access_token="", password=PW_A))
                assert b_status == 200 and b_data["has_password"] and not b_data["has_access_token"], b_data
            return real_lock.__enter__()

        def __exit__(self, *exc):
            return real_lock.__exit__(*exc)

    monkeypatch.setattr(streaming, "_ENV_LOCK", _BLandsFirst())
    status, data = _post(monkeypatch, "/api/channels/matrix", _valid(access_token=""))
    assert fired, "the interleaving never happened"
    assert status == 400 and "access token is required" in data["error"], data
    after = _get("/api/channels/matrix")[1]
    assert after["configured"] is True and after["has_password"] is True and after["auth_method"] == "password"


def test_status_reports_whether_any_form_owned_key_is_present(homes):
    homes, _active = homes
    assert _get("/api/channels/matrix")[1]["has_any"] is False  # no file
    for content, has_any in (
        ("OTHER=1\nMATRIX_ACCESS_TOKEN=DUMMY_LEFTOVER_TOKEN\n", True),  # a secret but no homeserver
        ("export MATRIX_HOME_ROOM=!room:example.org\n", True),
        ("MATRIX_ENCRYPTION=\n", True),  # present, if empty: Remove still has a line to delete
        ("OTHER=1\nMATRIX_DEVICE_ID=DEV1\nMATRIX_RECOVERY_KEY=DUMMY_RECOVERY\n", False),  # not form-owned
    ):
        (homes["alpha"] / ".env").write_text(content, encoding="utf-8")
        status, data = _get("/api/channels/matrix")
        assert status == 200 and data["configured"] is False and data["has_any"] is has_any, content
        assert "DUMMY_LEFTOVER_TOKEN" not in json.dumps(data) and "DUMMY_RECOVERY" not in json.dumps(data)


def test_line_check_stays_fast_on_long_runs_of_blanks():
    import time

    from api import matrix_channel

    line = "KEY=" + " " * 20000 + "'"
    start = time.perf_counter()
    assert matrix_channel._SIMPLE.fullmatch(line) is None
    assert time.perf_counter() - start < 0.5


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
