"""HSTS is operator-owned, never profile-owned, including Windows aliases."""
import os

import pytest

import api.profiles as profiles

HSTS = "HERMES_WEBUI_HSTS_MAX_AGE"
PROFILE_KEYS = [
    HSTS,
    pytest.param(HSTS.lower(), marks=pytest.mark.skipif(os.name != "nt", reason="Windows environment identity")),
    pytest.param("Hermes_Webui_Hsts_Max_Age", marks=pytest.mark.skipif(os.name != "nt", reason="Windows environment identity")),
]


@pytest.mark.parametrize("key", PROFILE_KEYS)
@pytest.mark.parametrize("operator", [None, "0", "600"])
def test_profile_reload_preserves_operator_hsts(monkeypatch, tmp_path, key, operator):
    profile = tmp_path / "profile"
    empty = tmp_path / "empty"
    profile.mkdir()
    empty.mkdir()
    (profile / ".env").write_text(f"{key}=86400\nHSTS_TEST_PROFILE_VALUE=loaded\n", encoding="utf-8")
    monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set())
    monkeypatch.delenv("HSTS_TEST_PROFILE_VALUE", raising=False)
    if operator is None:
        monkeypatch.delenv(HSTS, raising=False)
    else:
        monkeypatch.setenv(HSTS, operator)

    profiles._reload_dotenv(profile)
    assert os.environ.get(HSTS) == operator
    assert all(k.upper() != HSTS for k in profiles._loaded_profile_env_keys)
    assert os.environ["HSTS_TEST_PROFILE_VALUE"] == "loaded"
    profiles._reload_dotenv(empty)
    assert os.environ.get(HSTS) == operator
    assert "HSTS_TEST_PROFILE_VALUE" not in os.environ


@pytest.mark.parametrize("key", PROFILE_KEYS)
def test_profile_runtime_env_excludes_hsts(tmp_path, key):
    (tmp_path / ".env").write_text(f"{key}=86400\nTERMINAL_TIMEOUT=5\n", encoding="utf-8")
    env = profiles.get_profile_runtime_env(tmp_path)
    assert key not in env
    assert env["TERMINAL_TIMEOUT"] == "5"


@pytest.mark.parametrize("key", PROFILE_KEYS)
def test_runtime_parity_filter_independently_excludes_hsts(key):
    filtered = profiles.filter_runtime_env_for_gateway_parity({key: "86400", "TERMINAL_TIMEOUT": "5"})
    assert key not in filtered
    assert filtered["TERMINAL_TIMEOUT"] == "5"


@pytest.mark.parametrize("context", ["background", "request"])
@pytest.mark.parametrize("raise_in_body", [False, True])
def test_runtime_context_keeps_hsts_and_restores_unrelated_env(monkeypatch, tmp_path, context, raise_in_body):
    from api.config import _thread_ctx

    home = tmp_path / "worker"
    home.mkdir()
    (home / ".env").write_text(f"{HSTS}=86400\nTERMINAL_TIMEOUT=5\n", encoding="utf-8")
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda name: home)
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "worker")
    monkeypatch.setenv(HSTS, "0")
    monkeypatch.setenv("TERMINAL_TIMEOUT", "9")
    original_home = os.environ.get("HERMES_HOME")
    original_thread_env = getattr(_thread_ctx, "env", {}).copy()
    scope = profiles.profile_env_for_background_worker("worker", scope_skill_modules=False) if context == "background" else profiles.profile_env_for_active_request()

    try:
        with scope:
            assert os.environ[HSTS] == "0"
            assert os.environ["TERMINAL_TIMEOUT"] == "5"
            assert HSTS not in _thread_ctx.env
            if raise_in_body:
                raise RuntimeError("fixture body interruption")
    except RuntimeError as exc:
        assert raise_in_body and str(exc) == "fixture body interruption"
    assert os.environ[HSTS] == "0"
    assert os.environ["TERMINAL_TIMEOUT"] == "9"
    assert os.environ.get("HERMES_HOME") == original_home
    assert getattr(_thread_ctx, "env", {}) == original_thread_env


@pytest.mark.skipif(os.name == "nt", reason="POSIX names are case-sensitive")
def test_posix_lowercase_env_key_stays_distinct(monkeypatch, tmp_path):
    key = HSTS.lower()
    monkeypatch.setenv(HSTS, "0")
    monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set())
    (tmp_path / ".env").write_text(f"{key}=86400\n", encoding="utf-8")
    profiles._reload_dotenv(tmp_path)
    assert os.environ[HSTS] == "0"
    assert profiles.get_profile_runtime_env(tmp_path)[key] == "86400"
    assert profiles.filter_runtime_env_for_gateway_parity({key: "86400"})[key] == "86400"
    profiles._reload_dotenv(tmp_path / "missing")


@pytest.mark.skipif(os.name != "nt", reason="native Windows environment identity")
def test_windows_existing_guard_aliases_are_also_protected(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_WEBUI_ISOLATED_PROFILE", "1")
    monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set())
    (tmp_path / ".env").write_text("hermes_webui_isolated_profile=0\n", encoding="utf-8")
    profiles._reload_dotenv(tmp_path)
    assert os.environ["HERMES_WEBUI_ISOLATED_PROFILE"] == "1"
    assert "hermes_webui_isolated_profile" not in profiles.get_profile_runtime_env(tmp_path)
    assert profiles.filter_runtime_env_for_gateway_parity({"home": "fixture-bad-home", "hermes_webui_isolated_profile": "0"}) == {}
