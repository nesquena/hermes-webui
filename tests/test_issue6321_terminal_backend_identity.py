"""Terminal backend identity in the agent cache signature (#6175, PR #6321).

The contract under test:

* ``_terminal_backend_identity()`` returns a canonical fingerprint of the
  terminal backend fields (backend type plus every same-type endpoint/image
  field).
* ``_compute_agent_cache_signature()`` embeds that fingerprint so a backend
  switch (SSH endpoint or container image) mints a new agent instead of
  reusing an agent built on the stale backend, while an unchanged identity
  keeps the signature stable.
"""

import pytest


def _identity(**env):
    import api.streaming as streaming

    return streaming._terminal_backend_identity(env)


def _signature(env):
    import api.streaming as streaming

    return streaming._compute_agent_cache_signature(
        "model-x",
        None,
        None,
        None,
        {},
        prefill_context={},
        safe_profile_runtime_env=dict(env),
    )


@pytest.mark.parametrize(
    "field,old_value,new_value",
    [
        ("TERMINAL_SSH_HOST", "old-host", "new-host"),
        ("TERMINAL_SSH_USER", "root", "deploy"),
        ("TERMINAL_SSH_PORT", "22", "2222"),
        ("TERMINAL_SSH_KEY", "/keys/a", "/keys/b"),
    ],
)
def test_signature_changes_with_the_ssh_endpoint_identity(field, old_value, new_value):
    base = {"TERMINAL_ENV": "ssh", "TERMINAL_SSH_HOST": "old-host"}
    old = dict(base, **{field: old_value})
    new = dict(base, **{field: new_value})
    assert _signature(old) != _signature(new)


@pytest.mark.parametrize(
    "field",
    [
        "TERMINAL_DOCKER_IMAGE",
        "TERMINAL_SINGULARITY_IMAGE",
        "TERMINAL_MODAL_IMAGE",
        "TERMINAL_DAYTONA_IMAGE",
    ],
)
def test_signature_changes_with_the_container_image(field):
    old = {"TERMINAL_ENV": "docker", field: "image-a"}
    new = {"TERMINAL_ENV": "docker", field: "image-b"}
    assert _signature(old) != _signature(new)


def test_signature_is_stable_for_an_unchanged_identity():
    env = {
        "TERMINAL_ENV": "ssh",
        "TERMINAL_SSH_HOST": "host",
        "TERMINAL_SSH_PORT": "22",
        "TERMINAL_DOCKER_IMAGE": "img",
    }
    assert _signature(env) == _signature(dict(env))


def test_identity_covers_the_backend_type_alone():
    assert _identity(TERMINAL_ENV="ssh") != _identity(TERMINAL_ENV="local")
    assert _identity(TERMINAL_ENV="ssh") != _identity()
