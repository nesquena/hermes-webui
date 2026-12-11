"""#8797: a slow snapshot build must not block a revoke of the same session.

The share create handler builds the public snapshot inside the per-session share
lock (#8255 review, second and third round), so a slow build -- redaction, media
embedding, a large transcript -- occupies that lock for as long as it takes. A
revoke for the same session needs the same lock and answers 503 "Session busy"
once the 5s bound expires, even though the revoke itself is cheap.

The barrier here pauses the snapshot work deterministically (events, no sleep)
and a concurrent revoke has to finish while the build is still paused.

Controls keep the #8255 guarantees in view:
  * a writer that finishes while the snapshot is built must not be reverted,
  * a revoked token is never reused,
  * the durable sidecar's token wins and the resident token is only a fallback,
  * two concurrent creates of one session still agree on a single token,
  * the lock order and the bounded-contention answer stay as they were.
"""

from __future__ import annotations

import io
import json
import threading
import time
import urllib.parse
import uuid
from collections import OrderedDict

import pytest


class _FakeHandler:
    """Minimal BaseHTTPRequestHandler stand-in for ``routes.handle_post``."""

    def __init__(self, body_bytes: bytes = b""):
        self.status = None
        self.sent_headers = []
        self.body = bytearray()
        self.wfile = self
        self.rfile = io.BytesIO(body_bytes)
        self.headers = {"Content-Length": str(len(body_bytes))}
        self.request = None

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.sent_headers.append((name, value))

    def end_headers(self):
        pass

    def write(self, data):
        self.body.extend(data)

    def header(self, name):
        for key, value in self.sent_headers:
            if key.lower() == name.lower():
                return value
        return None

    def json_body(self):
        return json.loads(bytes(self.body).decode("utf-8"))


@pytest.fixture
def isolated_state(tmp_path, monkeypatch):
    """Keep the handler's sessions and share snapshots inside tmp_path."""
    import api.models as models
    import api.routes as routes
    import api.shares as shares

    sessions = OrderedDict()
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSIONS", sessions)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", tmp_path / "index.json")
    monkeypatch.setattr(routes, "SESSIONS", sessions)
    monkeypatch.setattr(shares, "SHARES_DIR", tmp_path / "shares")
    yield tmp_path
    assert not shares._SHARE_BUILDS, "an in-flight share ticket leaked after its request exited"


def _make_session(sid=None, *, title="old title", messages=None):
    sid = sid or f"s_8797_{uuid.uuid4().hex[:10]}"
    from api.models import Session

    session = Session(session_id=sid, title=title)
    session.messages = list(
        messages
        or [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ]
    )
    session.save(touch_updated_at=False)
    return sid


def _post(path, body):
    from api.routes import handle_post

    raw = json.dumps(body).encode()
    handler = _FakeHandler(raw)
    handle_post(handler, urllib.parse.urlparse(path))
    return handler.status, handler.json_body()


def _sidecar(sid):
    import api.models as models

    return json.loads((models.SESSION_DIR / f"{sid}.json").read_text(encoding="utf-8"))


def _concurrent_write(sid, title="NEW TITLE", extra="third message"):
    """A writer that saves while the share handler is busy."""
    from api.models import Session

    fresh = Session.load(sid)
    assert fresh is not None
    fresh.title = title
    fresh.messages = [*fresh.messages, {"role": "user", "content": extra}]
    fresh.save(touch_updated_at=False)


class _SnapshotBarrier:
    """Pause the snapshot build at a deterministic point.

    The build runs on its own thread; the test waits until the barrier reports
    that the build is inside the expensive work, then drives the concurrent
    request. Nothing here sleeps on a guess: the two events carry the
    interleaving.
    """

    def __init__(self, *, only_first=False):
        self.entered = threading.Event()
        self.resume = threading.Event()
        self.builds = 0
        self.only_first = only_first

    def install(self, monkeypatch, *, module="routes"):
        import api.routes as routes
        import api.shares as shares

        target = routes if module == "routes" else shares
        original = getattr(target, "build_share_snapshot", None)
        if original is None:
            original = shares.build_share_snapshot
            target = shares

        def build(session):
            self.builds += 1
            if not self.only_first or self.builds == 1:
                self.entered.set()
                assert self.resume.wait(30), "the snapshot barrier was never released"
            return original(session)

        monkeypatch.setattr(target, "build_share_snapshot", build)
        return original


def _run_concurrently(fn, *args):
    """Run ``fn`` on its own thread and return ``(result, elapsed_seconds)``."""
    box = {}

    def runner():
        started = time.monotonic()
        try:
            box["result"] = fn(*args)
        except BaseException as exc:  # noqa: BLE001 - the test reports it
            box["error"] = exc
        box["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=runner)
    thread.start()
    return thread, box


def _wait_for(thread, timeout=30):
    thread.join(timeout)
    assert not thread.is_alive(), "the worker thread did not finish"


# ── The reported defect ────────────────────────────────────────────────────


def test_a_revoke_is_not_blocked_by_a_slow_snapshot_build(isolated_state, monkeypatch):
    """The reported defect: a paused snapshot build must not starve a revoke.

    The build is paused inside the barrier while a revoke for the SAME session
    runs. On the pre-fix head the revoke waits for the share lock, hits the 5s
    bound and answers 503; here it has to answer 200 while the build is still
    paused.
    """
    sid = _make_session()
    barrier = _SnapshotBarrier()
    barrier.install(monkeypatch)

    create_thread, create_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": sid}
    )
    assert barrier.entered.wait(10), "the create never reached the snapshot build"

    revoke_thread, revoke_box = _run_concurrently(
        _post, "/api/share/revoke", {"session_id": sid}
    )
    # The revoke must finish while the snapshot build is still paused.
    _wait_for(revoke_thread, 10)
    assert "error" not in revoke_box, revoke_box.get("error")
    status, payload = revoke_box["result"]
    assert status == 200, payload

    barrier.resume.set()
    _wait_for(create_thread)
    assert "error" not in create_box, create_box.get("error")

    # The revoke answered while the build was paused, so it did not wait for
    # the lock bound (which is 5s) to expire.
    assert revoke_box["elapsed"] < 5.0, (
        f"the revoke waited {revoke_box['elapsed']:.3f}s for the share lock"
    )


def test_a_revoke_is_not_blocked_by_a_slow_media_embedding(isolated_state, monkeypatch, tmp_path):
    """The slow path is not only text: a media-heavy snapshot must not starve
    a revoke either. The build is paused inside the media embedding step."""
    import api.shares as shares

    sid = _make_session()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "ok.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    from api.models import Session

    session = Session.load(sid)
    session.workspace = str(workspace)
    session.messages = [
        {"role": "user", "content": "look MEDIA:ok.png"},
        {"role": "assistant", "content": "seen"},
    ]
    session.save(touch_updated_at=False)

    entered = threading.Event()
    resume = threading.Event()
    original = shares._embed_share_media

    def slow_embed(text, **kwargs):
        entered.set()
        assert resume.wait(30), "the media barrier was never released"
        return original(text, **kwargs)

    monkeypatch.setattr(shares, "_embed_share_media", slow_embed)

    create_thread, create_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": sid}
    )
    assert entered.wait(10), "the create never reached the media embedding"

    revoke_thread, revoke_box = _run_concurrently(
        _post, "/api/share/revoke", {"session_id": sid}
    )
    _wait_for(revoke_thread, 10)
    assert "error" not in revoke_box, revoke_box.get("error")
    status, payload = revoke_box["result"]
    assert status == 200, payload
    assert revoke_box["elapsed"] < 5.0, revoke_box["elapsed"]

    resume.set()
    _wait_for(create_thread)


def test_a_revoke_is_not_blocked_by_a_large_transcript(isolated_state, monkeypatch):
    """A large transcript is the third slow shape: many messages, each of them
    sanitized. The build is paused with the transcript in hand."""
    sid = _make_session(
        messages=[
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"message {i} " + "x" * 200}
            for i in range(200)
        ]
    )
    barrier = _SnapshotBarrier()
    barrier.install(monkeypatch)

    create_thread, create_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": sid}
    )
    assert barrier.entered.wait(10), "the create never reached the snapshot build"

    revoke_thread, revoke_box = _run_concurrently(
        _post, "/api/share/revoke", {"session_id": sid}
    )
    _wait_for(revoke_thread, 10)
    assert "error" not in revoke_box, revoke_box.get("error")
    status, payload = revoke_box["result"]
    assert status == 200, payload
    assert revoke_box["elapsed"] < 5.0, revoke_box["elapsed"]

    barrier.resume.set()
    _wait_for(create_thread)


# ── Controls: the #8255 guarantees must survive the smaller lock scope ────


def test_a_writer_that_finishes_during_the_build_is_not_reverted(
    isolated_state, monkeypatch
):
    """#8255's core guarantee: a writer that saves while the snapshot is built
    must not be reverted by the share handler's own save.

    The share fields are patched into the sidecar instead of the whole session
    being saved, so this holds even though the build now runs outside the lock.
    """
    from api.models import Session
    from api.shares import load_share

    sid = _make_session()
    barrier = _SnapshotBarrier()
    barrier.install(monkeypatch)

    create_thread, create_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": sid}
    )
    assert barrier.entered.wait(10), "the create never reached the snapshot build"

    # The writer finishes while the snapshot build is paused.
    _concurrent_write(sid, title="NEW TITLE", extra="third message")

    barrier.resume.set()
    _wait_for(create_thread)
    assert "error" not in create_box, create_box.get("error")
    status, payload = create_box["result"]
    assert status == 200, payload

    persisted = Session.load(sid)
    assert persisted is not None
    assert persisted.title == "NEW TITLE"
    assert len(persisted.messages) == 3
    # And the token the create published is the one the sidecar records.
    assert persisted.share_token == payload["share"]["token"]
    assert load_share(payload["share"]["token"]) is not None


def test_a_revoked_token_is_not_reused(isolated_state, monkeypatch):
    """#8399: a revoked token must never be republished."""
    from api.shares import load_share

    sid = _make_session()
    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    first = payload["share"]["token"]
    assert load_share(first) is not None

    status, payload = _post("/api/share/revoke", {"session_id": sid})
    assert status == 200, payload
    assert load_share(first) is None

    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    second = payload["share"]["token"]
    assert second != first, "the revoked link was republished under its old token"
    assert load_share(first) is None, "the old URL became readable again"
    assert load_share(second) is not None
    assert _sidecar(sid)["share_token"] == second


def test_the_durable_token_wins_and_the_resident_token_is_only_a_fallback(
    isolated_state, monkeypatch
):
    """#8255's current-token authority, unchanged by the smaller lock scope.

    The durable sidecar's token is reused when it names a live link; a session
    whose sidecar lost the token falls back to the resident copy's token.
    """
    import api.models as models
    import api.routes as routes
    import api.shares as shares
    from api.models import Session

    sid = _make_session()
    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    token = payload["share"]["token"]

    # The resident copy without a token, the durable sidecar with one (#8255).
    stale = Session.load(sid)
    assert stale.share_token == token
    stale.share_token = None
    stale.share_created_at = None
    models.SESSIONS[sid] = stale

    captured = {}
    real_write = routes.write_share_snapshot

    def write_wrapper(snapshot, *, token="", source_session_id="", build=None):
        captured["token"] = token
        return real_write(
            snapshot, token=token, source_session_id=source_session_id, build=build
        )

    monkeypatch.setattr(routes, "write_share_snapshot", write_wrapper)
    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    assert captured["token"] == token, "the durable token was not reused"
    assert payload["share"]["token"] == token

    # The sidecar lost the token while the link stayed live: the resident
    # token is the fallback (#8255 third round).
    shares.write_share_snapshot(
        {"title": "t", "messages": [], "message_count": 0},
        token="tok-resident",
        source_session_id=sid,
    )
    assert shares.load_share("tok-resident") is not None
    resident = Session.load(sid)
    resident.share_token = "tok-resident"
    resident.share_created_at = 11.0
    models.SESSIONS[sid] = resident
    # The durable sidecar lost the token while the link stayed live.
    sidecar = _sidecar(sid)
    sidecar["share_token"] = None
    sidecar["share_created_at"] = None
    path = models.SESSION_DIR / f"{sid}.json"
    path.write_text(json.dumps(sidecar), encoding="utf-8")
    assert _sidecar(sid)["share_token"] is None

    captured.clear()
    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    assert captured["token"] == "tok-resident"
    assert payload["share"]["token"] == "tok-resident"


def test_two_concurrent_creates_of_one_session_agree_on_one_token(
    isolated_state, monkeypatch
):
    """Concurrent creates of the same session must not issue two live links."""
    import api.routes as routes
    from api.shares import load_share

    sid = _make_session()
    resolver = routes._resolve_share_session_pair
    import copy as _copy

    snapshot, stored, meta = resolver(sid, None)
    copies = [
        (_copy.copy(snapshot), _copy.copy(stored), _copy.deepcopy(meta)),
        (_copy.copy(snapshot), _copy.copy(stored), _copy.deepcopy(meta)),
    ]

    def resolve_preexisting(request_sid, handler):
        if copies:
            return copies.pop(0)
        return resolver(request_sid, handler)

    monkeypatch.setattr(routes, "_resolve_share_session_pair", resolve_preexisting)
    tokens = []
    for _ in range(2):
        status, payload = _post("/api/share/create", {"session_id": sid})
        assert status == 200, payload
        tokens.append(payload["share"]["token"])
        assert load_share(tokens[-1]) is not None

    status, payload = _post("/api/share/revoke", {"session_id": sid})
    assert status == 200, payload
    observable = [token for token in tokens if load_share(token) is not None]
    assert not observable, (
        f"{len(observable)} issued snapshot(s) remain readable after a completed revoke"
    )
    assert tokens[0] == tokens[1]


def test_the_published_snapshot_may_precede_the_persisted_state(isolated_state, monkeypatch):
    """The published snapshot and the persisted state are two different things.

    #8797 moved the snapshot build out of the share lock, so a writer that
    lands DURING the build is part of the persisted state but not of the
    published snapshot. The persisted state is always the newest one (the
    persist patches only the share fields into the newest sidecar), and the
    published snapshot is the conversation as it was when the build read it.

    This test pins that relationship, so a future change to the lock scope
    cannot silently make the two diverge in the other direction (a snapshot
    that is NEWER than the state that was persisted).
    """
    from api.models import Session
    from api.shares import load_share

    sid = _make_session()
    barrier = _SnapshotBarrier()
    barrier.install(monkeypatch)

    create_thread, create_box = _run_concurrently(
        _post, "/api/share/create", {"session_id": sid}
    )
    assert barrier.entered.wait(10), "the create never reached the snapshot build"

    # The writer lands while the snapshot build is paused.
    _concurrent_write(sid, title="NEW TITLE", extra="third message")

    barrier.resume.set()
    _wait_for(create_thread)
    assert "error" not in create_box, create_box.get("error")
    status, payload = create_box["result"]
    assert status == 200, payload

    persisted = Session.load(sid)
    assert persisted is not None
    # The persisted state is the newest one: the writer was not reverted.
    assert persisted.title == "NEW TITLE"
    assert len(persisted.messages) == 3

    shared = load_share(payload["share"]["token"])
    assert shared is not None
    # The published snapshot is the state the build read, so it holds the
    # conversation as it was BEFORE that writer landed.
    assert shared["message_count"] == 2
    assert shared["title"] == "old title"


def test_the_lock_order_and_the_bounded_contention_answer_stay(isolated_state, monkeypatch):
    """The share lock is still taken with the same 5s bound, and a contended
    request still answers 503 instead of hanging."""
    import api.config as config
    import api.routes as routes

    assert config.SHARE_SESSION_LOCK_TIMEOUT_SECONDS == 5.0

    sid = _make_session()

    # Another holder keeps the share lock busy: the create has to give up
    # after the bound instead of hanging.
    held = routes._get_session_share_lock(sid)
    assert held.acquire(timeout=5)
    try:
        started = time.monotonic()
        status, payload = _post("/api/share/create", {"session_id": sid})
        elapsed = time.monotonic() - started
    finally:
        held.release()

    assert status == 503, payload
    assert payload.get("error") == "Session busy, try again"
    # It answered at the bound, not later.
    assert elapsed < 20, elapsed


def test_the_share_lock_is_taken_after_the_agent_lock(isolated_state, monkeypatch):
    """The lock order stays agent -> share.

    The cleanup path takes the agent lock first and then the share lock, so a
    share handler may only take the share lock on its own: taking the agent
    lock while holding the share lock would invert the order and deadlock
    against that path.
    """
    import api.routes as routes

    sid = _make_session()
    order = []
    real_agent = routes._get_session_agent_lock
    real_share = routes._get_session_share_lock

    def agent_lock(session_id):
        order.append("agent")
        return real_agent(session_id)

    def share_lock(session_id):
        order.append("share")
        return real_share(session_id)

    monkeypatch.setattr(routes, "_get_session_agent_lock", agent_lock)
    monkeypatch.setattr(routes, "_get_session_share_lock", share_lock)

    status, payload = _post("/api/share/create", {"session_id": sid})
    assert status == 200, payload
    # The share handler takes the share lock and never the agent lock.
    assert order == ["share"], order
