"""Regression coverage for #9053 — Compose overrides HERMES_HOME but not
HERMES_WRITE_SAFE_ROOT.

The agent image ships with ``HERMES_HOME=/opt/data`` **and**
``HERMES_WRITE_SAFE_ROOT=/opt/data`` (see the upstream agent Dockerfile).
The multi-container compose files move the agent home onto the shared
``hermes-home`` volume at ``/home/hermes/.hermes`` and override
``HERMES_HOME`` accordingly — but they left ``HERMES_WRITE_SAFE_ROOT`` at the
image default.

Result: the agent's own home is *outside* the configured safe root, so
``write_file``/``patch`` into the home is refused by the file-safety guard
(``agent/file_safety.py`` → ``get_safe_write_roots``). Auto-TTS and other
background writers fail silently.

The bounded fix (agreed with the maintainer) is to keep the safe root
consistent with the intended mounted home in every service that runs the
agent image — NOT to unset the guard and NOT to broaden it to ``/``.

Invariants pinned here:

- Every service that runs the agent image declares ``HERMES_HOME``.
- ...and declares ``HERMES_WRITE_SAFE_ROOT`` with the exact same value.
- The safe root is never broadened to ``/`` (which would defeat the guard).
- ``docs/docker.md`` documents the pairing requirement.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]

# The agent image — services running it execute agent code (gateway run,
# dashboard) and therefore inherit HERMES_WRITE_SAFE_ROOT semantics.
AGENT_IMAGE = "nousresearch/hermes-agent:latest"

MULTI_COMPOSE = (
    "docker-compose.two-container.yml",
    "docker-compose.three-container.yml",
)


def _agent_image_services(fname: str) -> dict[str, dict]:
    """Return every service in ``fname`` that runs the agent image."""
    data = yaml.safe_load((REPO / fname).read_text(encoding="utf-8"))
    services = data.get("services") or {}
    return {
        name: svc
        for name, svc in services.items()
        if isinstance(svc, dict) and svc.get("image") == AGENT_IMAGE
    }


def _env_map(service: dict) -> dict[str, str]:
    """Normalise a compose ``environment:`` block to a plain dict.

    Compose accepts both list form (``- KEY=value``) and mapping form
    (``KEY: value``); the compose files here use the list form.
    """
    env = service.get("environment") or {}
    if isinstance(env, dict):
        return {str(k): str(v) for k, v in env.items()}
    out: dict[str, str] = {}
    for item in env:
        text = str(item)
        if "=" in text:
            key, _, value = text.partition("=")
            out[key.strip()] = value.strip()
        else:
            out[text.strip()] = ""
    return out


# ── 1: paired HERMES_HOME / HERMES_WRITE_SAFE_ROOT (#9053) ────────────────


def test_agent_services_pair_home_with_write_safe_root():
    """Every service running the agent image must override
    HERMES_WRITE_SAFE_ROOT alongside HERMES_HOME, with the same value.

    Before #9053 the compose files overrode only HERMES_HOME, leaving the
    image default HERMES_WRITE_SAFE_ROOT=/opt/data in place — so writes into
    the mounted home (/home/hermes/.hermes) were refused by the file-safety
    guard.
    """
    seen = 0
    for fname in MULTI_COMPOSE:
        services = _agent_image_services(fname)
        assert services, (
            f"{fname}: expected at least one service running {AGENT_IMAGE}"
        )
        for name, svc in services.items():
            env = _env_map(svc)
            home = env.get("HERMES_HOME")
            safe_root = env.get("HERMES_WRITE_SAFE_ROOT")
            assert home, (
                f"{fname} service `{name}`: HERMES_HOME must be set explicitly "
                "so the pairing invariant below is meaningful."
            )
            assert safe_root is not None, (
                f"{fname} service `{name}`: HERMES_WRITE_SAFE_ROOT must be "
                "overridden alongside HERMES_HOME. The agent image defaults "
                f"it to /opt/data while the home lives at {home}, so the agent "
                "cannot write its own home (#9053)."
            )
            assert safe_root == home, (
                f"{fname} service `{name}`: HERMES_WRITE_SAFE_ROOT "
                f"({safe_root!r}) must match HERMES_HOME ({home!r}) — the safe "
                "root has to cover the mounted home, and nothing else (#9053)."
            )
            seen += 1
    assert seen >= 3, (
        f"expected the agent service in both compose files plus the dashboard "
        f"service to be covered, only found {seen}"
    )


def test_two_container_agent_service_pairs_vars():
    """Explicit check for the two-container topology's agent service."""
    services = _agent_image_services("docker-compose.two-container.yml")
    assert "hermes-agent" in services, (
        "two-container compose must define a hermes-agent service"
    )
    env = _env_map(services["hermes-agent"])
    assert env.get("HERMES_HOME") == "/home/hermes/.hermes"
    assert env.get("HERMES_WRITE_SAFE_ROOT") == "/home/hermes/.hermes"


def test_three_container_agent_and_dashboard_services_pair_vars():
    """Both agent-image services in the three-container topology must pair
    the two variables — the dashboard runs agent code too."""
    services = _agent_image_services("docker-compose.three-container.yml")
    assert "hermes-agent" in services
    assert "hermes-dashboard" in services
    for name in ("hermes-agent", "hermes-dashboard"):
        env = _env_map(services[name])
        assert env.get("HERMES_HOME") == "/home/hermes/.hermes"
        assert env.get("HERMES_WRITE_SAFE_ROOT") == "/home/hermes/.hermes", (
            f"three-container `{name}`: HERMES_WRITE_SAFE_ROOT must be paired "
            "with HERMES_HOME (#9053)"
        )


# ── 2: the guard must not be broadened or disabled ─────────────────────────


def test_write_safe_root_is_not_broadened_to_root():
    """The fix must keep the safe root narrow. ``/`` (or an empty value,
    which disables the root check) would re-open the hole #9053 is about."""
    for fname in MULTI_COMPOSE:
        services = _agent_image_services(fname)
        for name, svc in services.items():
            env = _env_map(svc)
            safe_root = env.get("HERMES_WRITE_SAFE_ROOT")
            assert safe_root is not None, (
                f"{fname} service `{name}`: HERMES_WRITE_SAFE_ROOT must be set "
                "explicitly so the guard cannot silently fall back to the image "
                "default (#9053)."
            )
            assert safe_root not in ("", "/"), (
                f"{fname} service `{name}`: HERMES_WRITE_SAFE_ROOT must stay a "
                "real directory prefix — '/' or an empty value disables the "
                "file-safety guard (#9053)."
            )


# ── 3: documentation of the pairing requirement ───────────────────────────


def test_docs_docker_documents_write_safe_root_pairing():
    """docs/docker.md must tell users that HERMES_HOME and
    HERMES_WRITE_SAFE_ROOT have to be overridden together when they move
    the agent home, and must not recommend '/'."""
    src = (REPO / "docs" / "docker.md").read_text(encoding="utf-8")
    assert "HERMES_WRITE_SAFE_ROOT" in src, (
        "docs/docker.md must document HERMES_WRITE_SAFE_ROOT — moving the "
        "agent home without pairing it breaks agent self-writes (#9053)."
    )
    assert "HERMES_HOME" in src

    lines = src.splitlines()

    # (a) A dedicated section must exist for this failure mode — a heading
    #     that names both the symptom and the variable. A bare mention in the
    #     issue list is not documentation.
    headings = [
        line.strip() for line in lines
        if line.strip().startswith("#") and "9053" in line
        and "HERMES_WRITE_SAFE_ROOT" in line
    ]
    assert headings, (
        "docs/docker.md must have a troubleshooting section whose heading "
        "names HERMES_WRITE_SAFE_ROOT and issue #9053, so users hitting the "
        "silent auto-TTS failure can find the fix by searching the symptom."
    )

    # (b) The section must show the concrete paired assignment — a home value
    #     and a safe-root value that are equal.
    assignments = {
        line.strip().lstrip("-").strip()
        for line in lines
    }
    assert "HERMES_HOME=/home/hermes/.hermes" in assignments, (
        "docs/docker.md must show the concrete HERMES_HOME assignment used by "
        "the multi-container compose files."
    )
    assert "HERMES_WRITE_SAFE_ROOT=/home/hermes/.hermes" in assignments, (
        "docs/docker.md must show the matching HERMES_WRITE_SAFE_ROOT "
        "assignment — the two are only correct as a pair (#9053)."
    )

    # (c) Must not advertise '/' as a safe root value. Compare whole lines so a
    #     legitimate mention of the image default (/opt/data) does not trip it.
    for line in lines:
        stripped = line.strip().lstrip("-").strip()
        assert stripped != "HERMES_WRITE_SAFE_ROOT=/", (
            "docs/docker.md must not suggest HERMES_WRITE_SAFE_ROOT=/ — that "
            "disables the write guard."
        )


def test_compose_files_document_the_pairing_inline():
    """Users read the compose file first; the pairing note must be inline
    next to the HERMES_HOME override, not only in the docs."""
    for fname in MULTI_COMPOSE:
        src = (REPO / fname).read_text(encoding="utf-8")
        assert "HERMES_WRITE_SAFE_ROOT" in src, (
            f"{fname}: must document HERMES_WRITE_SAFE_ROOT inline so users "
            "moving the home see the pairing requirement where they edit it "
            "(#9053)."
        )
