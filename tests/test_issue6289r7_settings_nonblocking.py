"""Tests for #6289 r7: /api/settings must not pay the gateway probe on the request path.

Gate certificate 2026-12-10T01:27:48Z (RED): the Settings request path regressed
because ``api/routes.py`` synchronously refreshed the gateway version, so a
gateway that is slow, stalled or unreachable charged the whole
``_GATEWAY_AGENT_VERSION_DEADLINE`` budget to the caller.  Measured on this host
with a real ``routes.handle_get`` read (cold cache, control read with a fresh
entry as the baseline):

    gateway            master      head a2940b0ce
    healthy            0.66 s      0.77 s
    slow headers       0.39 s      2.16 s
    connection refused 0.39 s      2.08 s
    docker default     0.38 s      2.27 s

The contract exercised here is the one the review offered as the alternative to
the deadline: refresh off the request path and serve the last known result.  A
read therefore returns with the last published value (or no live value at all on
a cold cache) and schedules at most one background refresh per gateway.

The first four cases are defects on the pre-fix blob; the last two are controls.
"""

from __future__ import annotations

import http.server
import socket
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlparse
from unittest.mock import MagicMock, patch

import api.routes as routes
import api.updates as upd

BUDGET = getattr(upd, "_GATEWAY_AGENT_VERSION_DEADLINE", 1.5)
# The probe must add (almost) nothing to a Settings read.  The control read
# measures the handler's own pre-existing work, so the bound is differential.
MAX_PENALTY = 0.5


class _HealthyHandler(http.server.BaseHTTPRequestHandler):
    """A gateway that answers immediately."""

    requests = 0

    def do_GET(self) -> None:  # noqa: N802
        type(self).requests += 1
        body = b'{"version": "v-healthy"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


class _SlowHeaderHandler(http.server.BaseHTTPRequestHandler):
    """Status line now, then header-value bytes at 200 ms each."""

    slow_bytes = 20
    delay = 0.20
    requests = 0

    def do_GET(self) -> None:  # noqa: N802
        type(self).requests += 1
        try:
            self.wfile.write(b"HTTP/1.1 200 OK\r\n")
            self.wfile.write(b"X-Slow: ")
            self.wfile.flush()
            for _ in range(self.slow_bytes):
                self.wfile.write(b"a")
                self.wfile.flush()
                time.sleep(self.delay)
            body = b'{"version": "v-slow-header"}'
            self.wfile.write(b"\r\nContent-Type: application/json\r\n")
            self.wfile.write(b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n")
            self.wfile.write(body)
            self.wfile.flush()
        except Exception:
            return
        self.close_connection = True

    def log_message(self, *args: object) -> None:
        pass


def _serve(handler) -> http.server.ThreadingHTTPServer:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _refused_url() -> str:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


def _pin_gateway(monkeypatch, url: str) -> None:
    for var in (
        "GATEWAY_HEALTH_URL",
        "HERMES_GATEWAY_HEALTH_URL",
        "HERMES_API_URL",
        "HERMES_WEBUI_GATEWAY_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HERMES_GATEWAY_HEALTH_URL", url)


@contextmanager
def _isolated_state():
    """Reset the per-gateway cache and refresh bookkeeping, then restore it."""
    refresh = getattr(upd, "_gateway_refresh_threads", None)
    with upd._gateway_version_lock:
        saved_cache = upd._GATEWAY_AGENT_VERSION_CACHE
        upd._GATEWAY_AGENT_VERSION_CACHE = {}
        saved_refresh = dict(refresh) if isinstance(refresh, dict) else None
        if isinstance(refresh, dict):
            refresh.clear()
    try:
        yield
    finally:
        with upd._gateway_version_lock:
            upd._GATEWAY_AGENT_VERSION_CACHE = saved_cache
            if isinstance(refresh, dict) and saved_refresh is not None:
                refresh.clear()
                refresh.update(saved_refresh)


def _seed(key: str, value, age: float) -> None:
    with upd._gateway_version_lock:
        entries = dict(upd._GATEWAY_AGENT_VERSION_CACHE)
        entries[key] = (value, time.monotonic() - age)
        upd._GATEWAY_AGENT_VERSION_CACHE = entries


_CAPTURED: list[dict] = []


def _fake_j(_handler, data, status=200):
    _CAPTURED.append(dict(data))


@contextmanager
def _patched_routes():
    """Patch the settings loader and the JSON writer ONCE around an exercise.

    Entering the same patches from several threads lets them restore each
    other's mocks mid-flight, so every exercise wraps its whole body here.
    """
    _CAPTURED.clear()
    with patch("api.routes.load_settings", side_effect=lambda *a, **k: {}), \
            patch("api.routes.j", side_effect=_fake_j):
        yield _CAPTURED


def _read_settings() -> tuple[float, dict]:
    """Drive one real /api/settings read; the caller must hold _patched_routes."""
    handler = MagicMock()
    parsed = urlparse("/api/settings")
    started = time.monotonic()
    routes.handle_get(handler, parsed)
    elapsed = time.monotonic() - started
    return elapsed, (_CAPTURED[-1] if _CAPTURED else {})


def _concurrent_reads(n: int, collect: bool = False):
    """Drive n simultaneous /api/settings readers; return durations (and payloads)."""
    durations: list[float] = []
    payloads: list[dict] = []
    lock = threading.Lock()
    barrier = threading.Barrier(n)

    def reader() -> None:
        barrier.wait()
        elapsed, payload = _read_settings()
        with lock:
            durations.append(elapsed)
            if collect:
                payloads.append(payload)

    threads = [threading.Thread(target=reader) for _ in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30.0)
    if collect:
        return durations, payloads, threads
    return durations


def _wait_until(predicate, timeout: float, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def test_slow_header_gateway_does_not_delay_a_settings_read(monkeypatch):
    """A gateway that stalls in the headers must not be paid by the reader."""
    _SlowHeaderHandler.requests = 0
    server = _serve(_SlowHeaderHandler)
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        _pin_gateway(monkeypatch, url)
        with _patched_routes(), _isolated_state():
            key = upd._gateway_health_base_url()
            _seed(key, upd.AGENT_VERSION, 0.0)
            control_elapsed, _ = _read_settings()

            with upd._gateway_version_lock:
                upd._GATEWAY_AGENT_VERSION_CACHE = {}
            _SlowHeaderHandler.requests = 0
            cold_elapsed, payload = _read_settings()
            in_flight = _SlowHeaderHandler.requests

            assert _wait_until(lambda: _SlowHeaderHandler.requests >= 1, 2.0), (
                "a cache miss must schedule a background refresh"
            )
    finally:
        server.shutdown()
        server.server_close()

    penalty = cold_elapsed - control_elapsed
    assert penalty < MAX_PENALTY, (
        f"a cold Settings read paid {penalty:.2f}s for a gateway that stalls in the "
        f"headers (control {control_elapsed:.2f}s, cold {cold_elapsed:.2f}s): the "
        f"probe must run off the request path"
    )
    assert in_flight <= 1, f"the reader started {in_flight} probes"
    assert payload.get("agent_version") == upd.AGENT_VERSION, (
        "the source revision must still be published while the refresh is in flight"
    )


def test_unreachable_gateway_does_not_delay_a_settings_read(monkeypatch):
    """Connection-refused must be served from cache/background, not on the request."""
    _pin_gateway(monkeypatch, _refused_url())
    with _patched_routes(), _isolated_state():
        key = upd._gateway_health_base_url()
        _seed(key, upd.AGENT_VERSION, 0.0)
        control_elapsed, _ = _read_settings()

        with upd._gateway_version_lock:
            upd._GATEWAY_AGENT_VERSION_CACHE = {}
        cold_elapsed, payload = _read_settings()

    penalty = cold_elapsed - control_elapsed
    assert penalty < MAX_PENALTY, (
        f"a cold Settings read paid {penalty:.2f}s for an unreachable gateway "
        f"(control {control_elapsed:.2f}s, cold {cold_elapsed:.2f}s): the probe must "
        f"run off the request path"
    )
    assert payload.get("agent_version") == upd.AGENT_VERSION
    assert "agent_gateway_version" not in payload, (
        "no live version is known yet, so the payload must keep the source revision only"
    )


def test_stale_entry_is_served_immediately_and_refreshed_in_background(monkeypatch):
    """An expired entry must be served as the last known value, not block a refresh."""
    _HealthyHandler.requests = 0
    server = _serve(_HealthyHandler)
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        _pin_gateway(monkeypatch, url)
        with _patched_routes(), _isolated_state():
            key = upd._gateway_health_base_url()
            _seed(key, "v-stale", upd._GATEWAY_AGENT_VERSION_TTL + 1.0)
            fresh_control_seed = upd.AGENT_VERSION
            _seed(key, fresh_control_seed, 0.0)
            control_elapsed, _ = _read_settings()

            _seed(key, "v-stale", upd._GATEWAY_AGENT_VERSION_TTL + 1.0)
            stale_elapsed, stale_payload = _read_settings()

            published = _wait_until(
                lambda: upd._GATEWAY_AGENT_VERSION_CACHE.get(key, (None,))[0] == "v-healthy",
                3.0,
            )
            served_elapsed, served_payload = _read_settings()
    finally:
        server.shutdown()
        server.server_close()

    penalty = stale_elapsed - control_elapsed
    assert penalty < MAX_PENALTY, (
        f"serving a stale entry cost {penalty:.2f}s (control {control_elapsed:.2f}s, "
        f"stale {stale_elapsed:.2f}s): the last known value must be served immediately"
    )
    assert stale_payload.get("agent_gateway_version") == "v-stale", (
        "the last known live version must be published while the refresh runs, saw "
        f"{stale_payload.get('agent_gateway_version')!r}"
    )
    assert published, "the stale entry must schedule a background refresh that publishes"
    assert served_elapsed - control_elapsed < MAX_PENALTY
    assert served_payload.get("agent_gateway_version") == "v-healthy", (
        "after the refresh lands the new live version must be served, saw "
        f"{served_payload.get('agent_gateway_version')!r}"
    )


def test_concurrent_readers_share_one_background_probe(monkeypatch):
    """Eight cold readers must not each probe: one background refresh, fast reads.

    The control is the SAME eight-reader shape with a fresh entry, because the
    Settings handler already pays ~1.4 s of its own gateway work under eight
    concurrent readers on master (measured on a clean worktree), so a single-read
    control would be the wrong baseline.  A reachable-but-slow gateway is also
    unusable here: it masks the probe behind that same pre-existing work.
    """
    _SlowHeaderHandler.requests = 0
    server = _serve(_SlowHeaderHandler)
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        _pin_gateway(monkeypatch, url)
        with _patched_routes(), _isolated_state():
            key = upd._gateway_health_base_url()
            _seed(key, upd.AGENT_VERSION, 0.0)
            control_durations = _concurrent_reads(8)

            with upd._gateway_version_lock:
                upd._GATEWAY_AGENT_VERSION_CACHE = {}
            _SlowHeaderHandler.requests = 0
            cold_durations, payloads, threads = _concurrent_reads(8, collect=True)
            assert not any(t.is_alive() for t in threads), "readers never returned"

            published = _wait_until(
                lambda: key in upd._GATEWAY_AGENT_VERSION_CACHE, 6.0
            )
            requests_after = _SlowHeaderHandler.requests
            settled_elapsed, _ = _read_settings()
            requests_settled = _SlowHeaderHandler.requests
    finally:
        server.shutdown()
        server.server_close()

    assert len(cold_durations) == 8, f"expected eight readers, saw {len(cold_durations)}"
    worst = max(cold_durations) - max(control_durations)
    assert worst < MAX_PENALTY, (
        f"a concurrent reader paid {worst:.2f}s for the probe (no-probe control "
        f"{max(control_durations):.2f}s, reads "
        f"{[round(d, 2) for d in sorted(cold_durations)]})"
    )
    assert all(p.get("agent_version") == upd.AGENT_VERSION for p in payloads), (
        "every reader must publish the source revision while the refresh is in flight"
    )
    assert published, "the background refresh must publish a result for the gateway"
    assert requests_after == 1, (
        f"eight cold readers on one gateway must share a single probe, saw "
        f"{requests_after} requests"
    )
    assert requests_settled == requests_after, (
        "serving the published entry must not start another probe, saw "
        f"{requests_settled} requests"
    )
    assert settled_elapsed < max(control_durations) + MAX_PENALTY


def test_fresh_entry_does_not_schedule_a_probe(monkeypatch):
    """Control: a fresh entry is served from cache and never touches the gateway."""
    _HealthyHandler.requests = 0
    server = _serve(_HealthyHandler)
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        _pin_gateway(monkeypatch, url)
        with _patched_routes(), _isolated_state():
            key = upd._gateway_health_base_url()
            _seed(key, "v-fresh", 0.0)
            first_elapsed, first_payload = _read_settings()
            second_elapsed, second_payload = _read_settings()
            requests_seen = _HealthyHandler.requests
    finally:
        server.shutdown()
        server.server_close()

    assert first_payload.get("agent_gateway_version") == "v-fresh"
    assert second_payload.get("agent_gateway_version") == "v-fresh"
    assert requests_seen == 0, (
        f"a fresh entry must not probe the gateway, saw {requests_seen} requests"
    )
    assert second_elapsed - first_elapsed < MAX_PENALTY
