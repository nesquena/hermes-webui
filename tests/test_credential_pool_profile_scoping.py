"""Regression test: the credential-pool detection cache must be profile-scoped.

Guards the cross-profile leak Codex caught on #4247 — _CREDENTIAL_POOL_CACHE
was keyed by provider id alone, so a custom provider configured under profile A
made profile B (no pool entry) report has_key=True from a stale cache hit.
The cache key now includes the active profile's auth-store path.

Note: `_has_explicit_pool_credentials` does `from agent.credential_pool import
load_pool` at call time. The bundled `agent` package is importable locally but
NOT in CI's environment, so the test injects a stub `agent.credential_pool`
module into sys.modules rather than importing/monkeypatching the real one.
"""
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import api.config as config  # noqa: E402


class _FakeEntry:
    def __init__(self, source="config_yaml", label="custom:bothub", key_source="config_yaml"):
        self.source = source
        self.label = label
        self.key_source = key_source


class _FakePool:
    def __init__(self, entries):
        self._entries = entries

    def entries(self):
        return list(self._entries)


def test_has_explicit_pool_credentials_is_profile_scoped(monkeypatch):
    """A pool loaded under profile A must not satisfy a lookup under profile B."""
    config._CREDENTIAL_POOL_CACHE.clear()

    # Profile A's auth store has a custom:bothub pool entry; profile B has none.
    profile_pools = {
        "/tmp/profileA/auth.json": _FakePool([_FakeEntry()]),
        "/tmp/profileB/auth.json": _FakePool([]),
    }
    active = {"path": "/tmp/profileA/auth.json"}

    monkeypatch.setattr(config, "_get_auth_store_path", lambda: active["path"])
    monkeypatch.setattr(config, "_resolve_provider_alias", lambda p: p)

    # Inject a stub `agent.credential_pool` so the in-function import resolves
    # here regardless of whether the real bundled agent is installed (it is not
    # on CI). Build a stub `agent` parent package too if needed.
    def _fake_load_pool(provider):
        return profile_pools[active["path"]]

    fake_cp = types.ModuleType("agent.credential_pool")
    fake_cp.load_pool = _fake_load_pool
    fake_agent = sys.modules.get("agent")
    created_agent = False
    if fake_agent is None:
        fake_agent = types.ModuleType("agent")
        fake_agent.__path__ = []  # mark as package
        monkeypatch.setitem(sys.modules, "agent", fake_agent)
        created_agent = True
    monkeypatch.setitem(sys.modules, "agent.credential_pool", fake_cp)
    # If a real `agent` package exists, temporarily point its attribute too.
    if not created_agent:
        monkeypatch.setattr(fake_agent, "credential_pool", fake_cp, raising=False)

    # Under profile A: custom:bothub IS configured (real entry, not ambient gh_cli).
    active["path"] = "/tmp/profileA/auth.json"
    assert config._has_explicit_pool_credentials("custom:bothub") is True

    # Switch to profile B (no pool entry). It must NOT inherit A's cached pool.
    active["path"] = "/tmp/profileB/auth.json"
    assert config._has_explicit_pool_credentials("custom:bothub") is False

    # Back to A — still configured (its own cache key survives).
    active["path"] = "/tmp/profileA/auth.json"
    assert config._has_explicit_pool_credentials("custom:bothub") is True

    config._CREDENTIAL_POOL_CACHE.clear()


def test_pool_cache_reloads_after_auth_store_rotation(monkeypatch, tmp_path):
    """An OAuth token rotated into auth.json must not be served stale (#9578).

    The agent rewrites auth.json when it refreshes a Claude OAuth token. The
    WebUI process keeps running, so the cached pool must notice the write and
    reload — without letting one profile's pool satisfy another's lookup.
    """
    import json
    import os

    config._CREDENTIAL_POOL_CACHE.clear()
    profile_a = tmp_path / "profileA" / "auth.json"
    profile_b = tmp_path / "profileB" / "auth.json"
    for path in (profile_a, profile_b):
        path.parent.mkdir()

    def write_token(path, token, mtime_ns):
        path.write_text(json.dumps({"credential_pool": {"anthropic": [{"access_token": token}]}}))
        os.utime(path, ns=(mtime_ns, mtime_ns))

    write_token(profile_a, "FAKE-TOKEN-A1", 1_000_000_000)
    write_token(profile_b, "FAKE-TOKEN-B1", 1_000_000_000)

    active = {"path": profile_a}
    loads = []
    monkeypatch.setattr(config, "_get_auth_store_path", lambda: active["path"])
    monkeypatch.setattr(config, "_resolve_provider_alias", lambda p: p)

    class _TokenEntry:
        source = "claude_code"
        label = "oauth"
        key_source = "auth.json"

        def __init__(self, token):
            self.access_token = token

        def to_dict(self):
            return {"access_token": self.access_token}

    def _fake_load_pool(provider):
        loads.append((str(active["path"]), provider))
        data = json.loads(Path(active["path"]).read_text())
        return _FakePool([_TokenEntry(e["access_token"]) for e in data["credential_pool"][provider]])

    fake_cp = types.ModuleType("agent.credential_pool")
    fake_cp.load_pool = _fake_load_pool
    fake_agent = sys.modules.get("agent")
    if fake_agent is None:
        fake_agent = types.ModuleType("agent")
        fake_agent.__path__ = []
        monkeypatch.setitem(sys.modules, "agent", fake_agent)
    else:
        monkeypatch.setattr(fake_agent, "credential_pool", fake_cp, raising=False)
    monkeypatch.setitem(sys.modules, "agent.credential_pool", fake_cp)

    def tokens():
        return [p["access_token"] for p in config._pool_entry_payloads("anthropic")]

    try:
        assert tokens() == ["FAKE-TOKEN-A1"]
        active["path"] = profile_b
        assert tokens() == ["FAKE-TOKEN-B1"]
        assert len(loads) == 2

        # Unchanged auth store: served from cache, no reload.
        active["path"] = profile_a
        assert tokens() == ["FAKE-TOKEN-A1"]
        assert len(loads) == 2

        # The agent rotates profile A's OAuth token while the WebUI keeps running.
        write_token(profile_a, "FAKE-TOKEN-A2", 2_000_000_000)
        assert tokens() == ["FAKE-TOKEN-A2"]
        assert len(loads) == 3

        # Profile B is untouched: its cached pool stays isolated and valid.
        active["path"] = profile_b
        assert tokens() == ["FAKE-TOKEN-B1"]
        assert len(loads) == 3
    finally:
        config._CREDENTIAL_POOL_CACHE.clear()


def test_pool_cache_reloads_after_rotation_during_load(monkeypatch, tmp_path):
    """A rotation that lands while load_pool() runs must not be cached as current.

    load_pool() reads the old token, then the agent rewrites auth.json before
    the load returns. The cache must not pair the old pool with the new file
    fingerprint; the next lookup has to return the rotated token.
    """
    import json
    import os

    config._CREDENTIAL_POOL_CACHE.clear()
    auth = tmp_path / "auth.json"

    def write_token(token, mtime_ns):
        auth.write_text(json.dumps({"credential_pool": {"anthropic": [{"access_token": token}]}}))
        os.utime(auth, ns=(mtime_ns, mtime_ns))

    write_token("FAKE-TOKEN-OLD", 1_000_000_000)
    monkeypatch.setattr(config, "_get_auth_store_path", lambda: auth)
    monkeypatch.setattr(config, "_resolve_provider_alias", lambda p: p)

    class _TokenEntry:
        source = "claude_code"
        label = "oauth"
        key_source = "auth.json"

        def __init__(self, token):
            self.access_token = token

        def to_dict(self):
            return {"access_token": self.access_token}

    rotations = iter([("FAKE-TOKEN-NEW", 2_000_000_000), ("FAKE-TOKEN-NEWER", 3_000_000_000)])
    loads = []

    def _fake_load_pool(provider):
        data = json.loads(auth.read_text())
        loads.append(provider)
        # The agent rotates the token after this load has read the old one.
        rotation = next(rotations, None)
        if rotation is not None:
            write_token(*rotation)
        return _FakePool([_TokenEntry(e["access_token"]) for e in data["credential_pool"][provider]])

    fake_cp = types.ModuleType("agent.credential_pool")
    fake_cp.load_pool = _fake_load_pool
    fake_agent = sys.modules.get("agent")
    if fake_agent is None:
        fake_agent = types.ModuleType("agent")
        fake_agent.__path__ = []
        monkeypatch.setitem(sys.modules, "agent", fake_agent)
    else:
        monkeypatch.setattr(fake_agent, "credential_pool", fake_cp, raising=False)
    monkeypatch.setitem(sys.modules, "agent.credential_pool", fake_cp)

    def tokens():
        return [p["access_token"] for p in config._pool_entry_payloads("anthropic")]

    try:
        # Both bounded load attempts saw a rotation mid-load; the last one
        # read FAKE-TOKEN-NEW while FAKE-TOKEN-NEWER was being written.
        assert tokens() == ["FAKE-TOKEN-NEW"]
        assert len(loads) == 2

        # The next lookup must reload and see the rotated token, not reuse
        # the pool that was read before the final write.
        assert tokens() == ["FAKE-TOKEN-NEWER"]
        assert len(loads) == 3

        # Now the file is stable, so the cache is reused.
        assert tokens() == ["FAKE-TOKEN-NEWER"]
        assert len(loads) == 3
    finally:
        config._CREDENTIAL_POOL_CACHE.clear()
