"""Helpers for restarting the active-profile Hermes gateway."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from api.agent_health import GATEWAY_EXTERNALLY_MANAGED_MESSAGE, gateway_lifecycle_capability
from api.profiles import (
    _PROFILE_ID_RE,
    _is_root_profile,
    get_active_hermes_home,
    get_active_profile_name,
    get_hermes_home_for_profile,
)

logger = logging.getLogger(__name__)

_GATEWAY_RESTART_LOCK = threading.Lock()
_ACTIVE_RESTART_PROCS: set[subprocess.Popen] = set()
_ACTIVE_RESTART_LOCK = threading.Lock()


def reap_stray_restart_processes() -> int:
    """Poll and reap any exited gateway restart child processes still in registry.

    Unlike a process-wide SIGCHLD handler with waitpid(-1), this explicitly polls only
    Popen instances tracked by this module, preserving exit codes for synchronous
    callers elsewhere in the process.
    """
    reaped = 0
    with _ACTIVE_RESTART_LOCK:
        procs = list(_ACTIVE_RESTART_PROCS)
    for p in procs:
        try:
            if p.poll() is not None:
                with _ACTIVE_RESTART_LOCK:
                    _ACTIVE_RESTART_PROCS.discard(p)
                reaped += 1
        except Exception:
            pass
    return reaped


def _resolve_hermes_command() -> str:
    """Resolve the CLI path used for active-profile gateway restarts."""
    hermes_cmd = shutil.which("hermes")
    if hermes_cmd:
        return hermes_cmd

    sibling = Path(sys.executable).parent / "hermes"
    if sibling.exists():
        return str(sibling)
    return "hermes"


def _consume_stream(stream) -> None:
    """Drain a subprocess stream to prevent stdout/stderr pipe deadlocks."""
    try:
        while stream and stream.read(4096):
            pass
    except Exception:
        pass


def _release_lock() -> None:
    try:
        _GATEWAY_RESTART_LOCK.release()
    except RuntimeError:
        # The lock may already have been released by another path.
        pass


def _gateway_restart_profile_context(profile: str | None = None) -> tuple[Path, str | None]:
    """Return the HERMES_HOME and CLI profile arg for a gateway restart."""
    if profile is None:
        raw_profile = str(get_active_profile_name() or "default").strip()
        active_home = Path(get_active_hermes_home())
    else:
        raw_profile = str(profile or "")
        if not raw_profile or not _PROFILE_ID_RE.fullmatch(raw_profile):
            raise ValueError(f"Invalid profile for gateway restart: {profile!r}")
        active_home = Path(get_hermes_home_for_profile(raw_profile))

    if (
        raw_profile == "default"
        and active_home.name == "default"
        and active_home.parent.name == "profiles"
    ):
        return active_home, None
    if not raw_profile or not _PROFILE_ID_RE.fullmatch(raw_profile) or _is_root_profile(raw_profile):
        return active_home, "default"
    return active_home, raw_profile


def monitored_gateway_endpoint() -> str:
    """The monitored Gateway endpoint as an Agent-update confirmation names it (#8746).

    Normalised like the ownership proof (no userinfo, query or fragment);
    ``''`` means no remote URL and ``'unresolved'`` a URL that does not normalise.
    """
    try:
        from api import agent_health

        base = agent_health._remote_gateway_base_url()
        return "" if base is None else (agent_health._normalized_gateway_endpoint(base) or "unresolved")
    except Exception:
        return "unresolved"


def restart_active_profile_gateway(
    *,
    profile: str | None = None,
    quick_timeout_seconds: float = 2.0,
    background_wait_seconds: float = 240.0,
    expected_impact: dict | None = None,
) -> dict:
    """Run a non-blocking ``hermes gateway restart`` for the active profile.

    Returns a short status dict with these values:
    - completed: command finished quickly and succeeded.
    - in_progress: command did not finish within ``quick_timeout_seconds``.
    - failed: command finished quickly with non-zero exit status.
    - busy: restart already in progress from another caller.
    - external: the monitored Gateway is not controlled by this WebUI's local
      CLI (#8391); nothing was launched and nothing was restarted.
    - restart_blocked: ``expected_impact`` (the Gateway a forced Agent update
      was confirmed for, #8746) no longer matches this call's capability read,
      ``profile`` or the monitored endpoint; nothing was launched.
    """
    # Ownership policy runs BEFORE the lock and before any subprocess: a
    # Gateway WebUI does not control must never get a local replacement.
    capability = gateway_lifecycle_capability(profile=profile)
    if expected_impact is not None and (
        capability.get("managed") is not expected_impact.get("gateway_restart_managed")
        or profile != expected_impact.get("gateway_profile")
        or monitored_gateway_endpoint() != expected_impact.get("gateway_endpoint")
    ):
        logger.warning("Skipping gateway restart: it changed after the forced update was confirmed")
        return {
            "status": "restart_blocked",
            "message": "The Gateway changed after the update was confirmed; it was not restarted.",
            "lifecycle": capability,
        }
    if not capability.get("managed"):
        logger.info(
            "Skipping gateway restart: monitored Gateway is managed outside WebUI (%s)",
            capability.get("reason"),
        )
        return {
            "status": "external",
            "message": GATEWAY_EXTERNALLY_MANAGED_MESSAGE,
            "lifecycle": capability,
        }

    if not _GATEWAY_RESTART_LOCK.acquire(blocking=False):
        return {
            "status": "busy",
            "message": "Restart already in progress. Please wait a moment and try again.",
        }

    try:
        active_home, cli_profile = _gateway_restart_profile_context(profile)
        env = os.environ.copy()
        env["HERMES_HOME"] = str(active_home)
        hermes_cmd = _resolve_hermes_command()
        cmd = [hermes_cmd]
        if cli_profile is not None:
            cmd.extend(["--profile", cli_profile])
        cmd.extend(["gateway", "restart"])

        if cli_profile is None:
            logger.info(
                "Restarting gateway service via CLI command: %s gateway restart (HERMES_HOME=%s)",
                hermes_cmd,
                active_home,
            )
        else:
            logger.info(
                "Restarting gateway service via CLI command: %s --profile %s gateway restart (HERMES_HOME=%s)",
                hermes_cmd,
                cli_profile,
                active_home,
            )
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        # Register before the bounded synchronous wait: if communicate() raises
        # anything other than a timeout, this process still owns a child whose
        # liveness is unknown, so the reaper must be able to collect it. A
        # normally completing child is discarded right after communicate().
        with _ACTIVE_RESTART_LOCK:
            _ACTIVE_RESTART_PROCS.add(proc)

        try:
            stdout, stderr = proc.communicate(timeout=quick_timeout_seconds)
            with _ACTIVE_RESTART_LOCK:
                _ACTIVE_RESTART_PROCS.discard(proc)
            _release_lock()
            stdout = (stdout or "").strip()
            stderr = (stderr or "").strip()
            if proc.returncode == 0:
                logger.info("Gateway service restarted successfully: %s", stdout)
                return {
                    "status": "completed",
                    "message": "Gateway service restarted successfully",
                    "detail": stdout or stderr,
                }

            logger.error("Gateway service restart failed with code %s: %s", proc.returncode, stderr)
            return {
                "status": "failed",
                "message": f"Restart failed: {stderr or stdout}",
                "detail": stdout or stderr,
                "returncode": proc.returncode,
            }

        except subprocess.TimeoutExpired:
            logger.info(
                "Gateway restart is taking longer than %.1fs (likely draining in-flight runs);"
                " continuing in background",
                quick_timeout_seconds,
            )

            # Already registered above; the entry stays so a later reaper tick
            # can collect the child while its liveness is unknown.
            threading.Thread(target=_consume_stream, args=(proc.stdout,), daemon=True).start()
            threading.Thread(target=_consume_stream, args=(proc.stderr,), daemon=True).start()

            def _wait_and_release() -> None:
                try:
                    try:
                        proc.wait(timeout=background_wait_seconds)
                    except subprocess.TimeoutExpired:
                        logger.error(
                            "Gateway restart process timed out after %.1fs. Terminating process.",
                            background_wait_seconds,
                        )
                        try:
                            proc.terminate()
                            try:
                                proc.wait(timeout=5.0)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                try:
                                    proc.wait(timeout=5.0)
                                except subprocess.TimeoutExpired:
                                    logger.error(
                                        "Gateway restart process refused to die even after SIGKILL.",
                                    )
                        except Exception:
                            logger.exception("Failed to terminate timed out gateway restart process.")
                    except Exception:
                        logger.exception("Unexpected error while waiting for gateway restart process.")
                finally:
                    # Retire the process from the active restart registry only if its
                    # exit code is known or poll() confirms completion. If liveness is
                    # still unknown (poll() returns None or raises), keep the Popen
                    # registered so a later reap_stray_restart_processes() tick can collect it.
                    reaped = False
                    try:
                        reaped = proc.returncode is not None or proc.poll() is not None
                    except Exception:
                        reaped = False
                    if reaped:
                        with _ACTIVE_RESTART_LOCK:
                            _ACTIVE_RESTART_PROCS.discard(proc)
                    _release_lock()

            threading.Thread(target=_wait_and_release, daemon=True).start()
            return {
                "status": "in_progress",
                "message": "Gateway service restart initiated (in progress)",
            }
    except Exception as exc:
        _release_lock()
        logger.exception("Failed to run gateway restart command")
        return {
            "status": "failed",
            "message": f"Internal error running restart: {type(exc).__name__}: {exc}",
        }
