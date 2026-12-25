"""Embedded streaming turns resolve a named profile's personality under that
profile's own env binding (#8641 follow-up).

The Gateway path was fixed first: a personality defined as ``${VAR}`` in a
named profile's ``config.yaml`` must expand from that profile's ``.env``, never
from the server process environment. The embedded in-process worker reads its
config through the same unbound ``get_config_for_profile_home`` reader on a
detached thread, so it has the same exposure.
"""

from types import SimpleNamespace

import pytest

import api.config as api_config
from api import profiles as profiles_mod
from api import streaming

OWNED = "OWNED_PROFILE_ENV_PERSONALITY_CANARY"
FOREIGN = "FOREIGN_PROCESS_ENV_PERSONALITY_CANARY"


def _base_home(tmp_path, monkeypatch, active_profile="default"):
    """Re-root the native profile resolver at a one-shot base home."""
    base = tmp_path / "base-home"
    (base / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(profiles_mod, "_DEFAULT_HERMES_HOME", base)
    profiles_mod._invalidate_root_profile_cache()
    profiles_mod._invalidate_list_profiles_cache()
    monkeypatch.setattr(profiles_mod, "_active_profile", active_profile)
    monkeypatch.setattr(profiles_mod._tls, "profile", None, raising=False)
    return base


def _write_owner(base, name, definition, dotenv=None):
    home = base / "profiles" / name
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(
        "agent:\n  personalities:\n    same-name: " + definition + "\n",
        encoding="utf-8",
    )
    if dotenv:
        (home / ".env").write_text(dotenv, encoding="utf-8")
    return home


def test_unbound_reader_leaks_process_env(tmp_path, monkeypatch):
    """Pre-fix evidence: the unbound reader falls back to ``os.getenv``."""
    base = _base_home(tmp_path, monkeypatch)
    home = _write_owner(
        base, "owner-a", "${PERSONALITY_TEXT}", "PERSONALITY_TEXT=%s\n" % OWNED
    )
    monkeypatch.setenv("PERSONALITY_TEXT", FOREIGN)

    cfg = api_config.get_config_for_profile_home(home, isolate_config_override=True)

    assert cfg["agent"]["personalities"]["same-name"] == FOREIGN


def test_embedded_personality_reads_owner_dotenv_not_process_env(tmp_path, monkeypatch):
    """The streaming path resolves the owner's ``${VAR}`` from the owner's .env."""
    base = _base_home(tmp_path, monkeypatch)
    home = _write_owner(
        base, "owner-a", "${PERSONALITY_TEXT}", "PERSONALITY_TEXT=%s\n" % OWNED
    )
    monkeypatch.setenv("PERSONALITY_TEXT", FOREIGN)
    fallback = api_config.get_config_for_profile_home(home, isolate_config_override=True)
    session = SimpleNamespace(profile="owner-a", personality="same-name")

    prompt = streaming._resolve_session_personality_prompt(session, fallback)

    assert prompt == OWNED
    assert FOREIGN not in (prompt or "")


def test_embedded_personality_undefined_ref_stays_unresolved(tmp_path, monkeypatch):
    """A reference the owner does not define must not borrow the server value."""
    base = _base_home(tmp_path, monkeypatch)
    home = _write_owner(base, "owner-a", "${NOT_IN_OWNER_DOTENV}")
    monkeypatch.setenv("NOT_IN_OWNER_DOTENV", FOREIGN)
    fallback = api_config.get_config_for_profile_home(home, isolate_config_override=True)
    session = SimpleNamespace(profile="owner-a", personality="same-name")

    prompt = streaming._resolve_session_personality_prompt(session, fallback)

    assert prompt == "${NOT_IN_OWNER_DOTENV}"
    assert FOREIGN not in (prompt or "")


def test_embedded_personality_root_session_binds_root_env_not_process_env(tmp_path, monkeypatch):
    """Root/default sessions bind root's own env, never the mirrored process env.

    A named-profile worker mirrors its ``.env`` into ``os.environ``; the root
    read must expand ``${VAR}`` from the launch-time snapshot under root's own
    ``.env`` (``profile_env_binding(root_home)``), not from that mirrored
    value or from the caller's ambient ``_cfg``.
    """
    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    base = _base_home(tmp_path, monkeypatch, active_profile="default")
    (base / "config.yaml").write_text(
        "agent:\n  personalities:\n    same-name: ${PERSONALITY_TEXT}\n",
        encoding="utf-8",
    )
    (base / ".env").write_text("PERSONALITY_TEXT=ROOT_OWNED_CANARY\n", encoding="utf-8")
    monkeypatch.setenv("PERSONALITY_TEXT", "NAMED_PROFILE_MIRROR_CANARY")
    api_config.reload_config()
    session = SimpleNamespace(profile="default", personality="same-name")
    fallback = {"agent": {"personalities": {"same-name": "NAMED_PROFILE_MIRROR_CANARY"}}}

    prompt = streaming._resolve_session_personality_prompt(session, fallback)

    assert prompt == "ROOT_OWNED_CANARY"
    assert "NAMED_PROFILE_MIRROR_CANARY" not in (prompt or "")


def test_embedded_personality_builtin_defaults_survive_for_named_owner(tmp_path, monkeypatch):
    """A named owner that defines only one personality still gets the built-ins."""
    base = _base_home(tmp_path, monkeypatch)
    home = _write_owner(base, "owner-a", "OWNED_ONLY_DEFINITION")
    fallback = api_config.get_config_for_profile_home(home, isolate_config_override=True)
    session = SimpleNamespace(profile="owner-a", personality="concise")

    prompt = streaming._resolve_session_personality_prompt(session, fallback)

    assert prompt and prompt.startswith("You are a concise assistant")


def test_embedded_personality_active_named_owner_reads_owner_dotenv(tmp_path, monkeypatch):
    """The owner's own .env binds even when the owner IS the process-active profile.

    The ambient config path (owner home == ambient home) answers with the
    process-env-expanded cache, so an owner-scoped ``bind_profile_env`` read
    must expand the raw file under the owner's binding instead of borrowing
    the server value.
    """
    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    base = _base_home(tmp_path, monkeypatch, active_profile="owner-a")
    home = _write_owner(
        base, "owner-a", "${PERSONALITY_TEXT}", "PERSONALITY_TEXT=%s\n" % OWNED
    )
    monkeypatch.setenv("PERSONALITY_TEXT", FOREIGN)
    api_config.reload_config()
    fallback = api_config.get_config_for_profile_home(home, isolate_config_override=True)
    session = SimpleNamespace(profile="owner-a", personality="same-name")

    prompt = streaming._resolve_session_personality_prompt(session, fallback)

    assert prompt == OWNED
    assert FOREIGN not in (prompt or "")


@pytest.mark.parametrize("owner_read", ["raises", "non-dict"])
def test_embedded_personality_unreadable_owner_defines_no_personality(
    tmp_path, monkeypatch, owner_read
):
    """An owner that cannot be read fails closed to no personality.

    The caller's fallback ``_cfg`` is unbound (its ``${VAR}`` may already have
    expanded from the server environment), and the Gateway read answers ``{}``
    for the same owner. The embedded read must not fall back to it.
    """
    base = _base_home(tmp_path, monkeypatch)
    _write_owner(base, "owner-a", "OWNED_DEFINITION")
    fallback = {"agent": {"personalities": {"same-name": FOREIGN}}}

    if owner_read == "raises":
        def _boom(*_a, **_kw):
            raise RuntimeError("owner config unreadable")

        monkeypatch.setattr(api_config, "get_config_for_profile_home", _boom)
    else:
        monkeypatch.setattr(
            api_config, "get_config_for_profile_home", lambda *_a, **_kw: None
        )
    session = SimpleNamespace(profile="owner-a", personality="same-name")

    prompt = streaming._resolve_session_personality_prompt(session, fallback)

    assert prompt is None

