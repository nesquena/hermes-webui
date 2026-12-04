"""Creator/consumer contract on the effective backend identity (#9386 r5).

Review 2026-12-03T22:35:19Z accepted the r4 repairs (ambiguous direct-Modal creation,
omitted SSH port versus the effective default 22) and left three gaps in the native boundary:

1. ``_terminal_environment_creator_state`` skips an omitted ``TERMINAL_SSH_KEY`` slot, so an
   object created with another explicit key path is reported as ``match`` for a request that
   omits the key. The native ``SSHEnvironment`` keeps ``key_path`` (constructor default ``""``)
   and would build an explicit ``-i`` argument, so the effective identities disagree.
2. Evicting a terminal environment does not retire the dependent ``ShellFileOperations``
   wrapper cached by ``tools.file_tools`` for the same cache key. The wrapper's fast path only
   checks that the key exists in ``_active_environments``, so a recreated environment B answers
   terminal calls while the file consumer still drives the retired environment A.
3. The invalidation walk only visits the literal ``default`` / ``host-local-default`` keys. The
   current WebUI turn identity keys the environment ``session:<id>`` (profile-qualified when
   routed), so a backend change inside one session visits nothing and the old host's object is
   acquired again.

Contract under test: an omitted slot means the backend's effective default (not a wildcard);
the invalidation walk uses the acquisition keys the owning runtime actually uses; exact-object
retirement is coordinated with the dependent file wrapper, without invalidating a newer
replacement. Every r4 behaviour is preserved.
"""

import threading
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def _reset_identity_record():
    import api.streaming as streaming

    record = getattr(streaming, "_TERMINAL_ENV_IDENTITY_BY_KEY", None)
    if isinstance(record, dict):
        record.clear()
    yield
    if isinstance(record, dict):
        record.clear()


class _FakeEnv:
    """Terminal environment stand-in carrying the creation evidence a backend exposes."""

    def __init__(self, label="env", *, env_type=None, host=None, user=None,
                 port=None, key_path=None, image=None):
        self.label = label
        if env_type is not None:
            self.env_type = env_type
        if host is not None:
            self.host = host
        if user is not None:
            self.user = user
        if port is not None:
            self.port = port
        if key_path is not None:
            self.key_path = key_path
        if image is not None:
            self._image = image
        self.cleanup_calls = 0
        self.stop_calls = 0
        self.terminate_calls = 0

    def cleanup(self):
        self.cleanup_calls += 1

    def stop(self):
        self.stop_calls += 1

    def terminate(self):
        self.terminate_calls += 1


class _FakeFileOps:
    """``ShellFileOperations`` stand-in: it only records which env it drives."""

    def __init__(self, env):
        self.env = env


def _ssh_env(label, host, *, user="root", port=22, key_path=None):
    return _FakeEnv(label, env_type="ssh", host=host, user=user, port=port, key_path=key_path)


def _identity(**env):
    import api.streaming as streaming

    return streaming._terminal_backend_identity(env)


def _ssh_request(host, *, user="root", port=None, key=None):
    env = {"TERMINAL_ENV": "ssh", "TERMINAL_SSH_HOST": host, "TERMINAL_SSH_USER": user}
    if port is not None:
        env["TERMINAL_SSH_PORT"] = port
    if key is not None:
        env["TERMINAL_SSH_KEY"] = key
    return _identity(**env)


def _install(monkeypatch, environments, file_ops_cache=None):
    import api.streaming as streaming

    mod = SimpleNamespace(
        _active_environments=environments,
        _env_lock=threading.Lock(),
    )
    monkeypatch.setattr(streaming, "_terminal_tool_module", lambda: mod)
    if file_ops_cache is not None:
        fake = SimpleNamespace(
            _file_ops_cache=file_ops_cache,
            _file_ops_lock=threading.Lock(),
        )
        # raising=False: on a head without the seam the product cannot see the file cache at all,
        # so the cases fail on the behavioural assertion instead of on the harness.
        monkeypatch.setattr(streaming, "_file_ops_module", lambda: fake, raising=False)
    return mod


def _invalidate(identity, session_id=None):
    import api.streaming as streaming

    try:
        return streaming._invalidate_stale_terminal_environments(identity, session_id=session_id)
    except TypeError:
        # Head without the session-aware signature: the walk cannot see the session key.
        return streaming._invalidate_stale_terminal_environments(identity)


def _native_get_file_ops(cache, environments, key):
    """Mirror the native ``_get_file_ops`` fast path: cached wrapper + live key wins."""
    cached = cache.get(key)
    if cached is not None and key in environments:
        return cached
    return None


# ---------------------------------------------------------------------------
# 1. An omitted SSH key means "no explicit key", not "any key"
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", ["default", "host-local-default"])
def test_omitted_ssh_key_does_not_authorize_a_creator_with_another_explicit_key(monkeypatch, key):
    environments = {}
    _install(monkeypatch, environments, file_ops_cache={})

    # Pending expectation for a request that omits the key (effective default: no -i argument).
    _invalidate(_ssh_request("host-a"))

    # The native factory publishes an SSH object built with another explicit key path.
    created = _ssh_env("ssh-other-key", "host-a", key_path="/home/deploy/.ssh/other_key")
    environments[key] = created

    _invalidate(_ssh_request("host-a"))

    assert key not in environments, (
        "an SSH object created with an explicit key path was retained for a request that omits "
        "TERMINAL_SSH_KEY, whose effective identity carries no -i argument"
    )
    assert created.cleanup_calls == 1


def test_omitted_ssh_key_keeps_a_creator_that_uses_the_backend_default(monkeypatch):
    environments = {}
    _install(monkeypatch, environments, file_ops_cache={})
    key = "default"

    _invalidate(_ssh_request("host-a"))
    created = _ssh_env("ssh-default-key", "host-a", key_path="")
    environments[key] = created

    _invalidate(_ssh_request("host-a"))

    assert environments.get(key) is created, "the backend-default key object must be reused"
    assert created.cleanup_calls == 0


def test_explicit_matching_key_is_still_retained(monkeypatch):
    environments = {}
    _install(monkeypatch, environments, file_ops_cache={})
    key = "default"

    _invalidate(_ssh_request("host-a", key="/home/deploy/.ssh/id_ed25519"))
    created = _ssh_env("ssh-explicit", "host-a", key_path="/home/deploy/.ssh/id_ed25519")
    environments[key] = created

    _invalidate(_ssh_request("host-a", key="/home/deploy/.ssh/id_ed25519"))

    assert environments.get(key) is created
    assert created.cleanup_calls == 0


def test_explicit_key_mismatch_is_still_invalidated(monkeypatch):
    environments = {}
    _install(monkeypatch, environments, file_ops_cache={})
    key = "default"

    _invalidate(_ssh_request("host-a", key="/home/deploy/.ssh/id_one"))
    created = _ssh_env("ssh-other", "host-a", key_path="/home/deploy/.ssh/id_two")
    environments[key] = created

    _invalidate(_ssh_request("host-a", key="/home/deploy/.ssh/id_one"))

    assert key not in environments
    assert created.cleanup_calls == 1


# ---------------------------------------------------------------------------
# 2. Exact-object retirement retires the dependent file wrapper
# ---------------------------------------------------------------------------

def test_eviction_retires_the_dependent_file_ops_wrapper(monkeypatch):
    key = "default"
    env_a = _ssh_env("ssh-a", "host-a")
    environments = {key: env_a}
    file_ops_cache = {key: _FakeFileOps(env_a)}
    _install(monkeypatch, environments, file_ops_cache=file_ops_cache)

    # First sight adopts the running environment as the baseline for backend A.
    _invalidate(_ssh_request("host-a"))
    assert _native_get_file_ops(file_ops_cache, environments, key) is not None

    # Backend change: A is retired (exact object) ...
    _invalidate(_ssh_request("host-b"))
    assert key not in environments
    assert env_a.cleanup_calls == 1

    # ... and the native runtime publishes B under the same key.
    env_b = _ssh_env("ssh-b", "host-b")
    environments[key] = env_b

    wrapper = _native_get_file_ops(file_ops_cache, environments, key)
    assert wrapper is None or wrapper.env is env_b, (
        "the file consumer still drives the retired environment A while the terminal registry "
        f"holds B (wrapper env={getattr(wrapper, 'env', None)!r})"
    )


def test_newer_file_ops_wrapper_survives_the_next_check(monkeypatch):
    key = "default"
    env_a = _ssh_env("ssh-a", "host-a")
    environments = {key: env_a}
    file_ops_cache = {key: _FakeFileOps(env_a)}
    _install(monkeypatch, environments, file_ops_cache=file_ops_cache)

    _invalidate(_ssh_request("host-a"))
    _invalidate(_ssh_request("host-b"))
    env_b = _ssh_env("ssh-b", "host-b")
    environments[key] = env_b
    file_ops_cache[key] = _FakeFileOps(env_b)
    newer = file_ops_cache[key]

    _invalidate(_ssh_request("host-b"))

    assert environments.get(key) is env_b
    assert file_ops_cache.get(key) is newer, "a newer replacement wrapper must not be retired"
    assert env_b.cleanup_calls == 0


def test_file_wrapper_for_a_dead_environment_is_retired_even_without_eviction(monkeypatch):
    key = "default"
    env_a = _ssh_env("ssh-a", "host-a")
    env_b = _ssh_env("ssh-b", "host-a")
    environments = {key: env_b}
    file_ops_cache = {key: _FakeFileOps(env_a)}
    _install(monkeypatch, environments, file_ops_cache=file_ops_cache)

    _invalidate(_ssh_request("host-a"))

    assert environments.get(key) is env_b, "the live environment must be retained"
    assert file_ops_cache.get(key) is None or file_ops_cache[key].env is env_b


# ---------------------------------------------------------------------------
# 3. The walk uses the acquisition key the runtime actually uses
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", ["session:s-1", "profile:work:session:s-1"])
def test_session_scoped_environment_key_is_visited(monkeypatch, key):
    env_a = _ssh_env("ssh-a", "host-a")
    environments = {key: env_a}
    _install(monkeypatch, environments, file_ops_cache={})

    _invalidate(_ssh_request("host-a"), session_id="s-1")
    assert environments.get(key) is env_a

    _invalidate(_ssh_request("host-b"), session_id="s-1")

    assert key not in environments, (
        f"the session-scoped cache key {key!r} was not visited, so the old host's environment "
        "was retained for the changed backend"
    )
    assert env_a.cleanup_calls == 1


def test_session_scoped_check_leaves_other_sessions_alone(monkeypatch):
    other = _ssh_env("ssh-other-session", "host-a")
    environments = {"session:s-2": other}
    _install(monkeypatch, environments, file_ops_cache={})

    _invalidate(_ssh_request("host-b"), session_id="s-1")

    assert environments.get("session:s-2") is other
    assert other.cleanup_calls == 0


def test_session_scoped_wrapper_is_retired_with_its_environment(monkeypatch):
    key = "session:s-1"
    env_a = _ssh_env("ssh-a", "host-a")
    environments = {key: env_a}
    file_ops_cache = {key: _FakeFileOps(env_a)}
    _install(monkeypatch, environments, file_ops_cache=file_ops_cache)

    _invalidate(_ssh_request("host-a"), session_id="s-1")
    _invalidate(_ssh_request("host-b"), session_id="s-1")

    assert key not in environments
    assert file_ops_cache.get(key) is None or file_ops_cache[key].env is not env_a
