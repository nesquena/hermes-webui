"""The silent retry must hand its rebuilt Agent a session DB handle it owns.

Drives the real `_run_agent_streaming` settlement path through the
`worker_scene` fixture; only the external Agent and the SessionDB constructor
are synthetic. The retry builds its Agent from the turn's kwargs, which still
carry the handle the FIRST attempt uses, and the eviction that retires the
replaced Agent closes the handle that Agent holds.
"""

import pytest

from api import streaming
from tests.test_silent_failure_worker_retry import (
    _runs,
    _silent_result,
    _user_row,
)
from tests.test_steer_worker_boundaries import worker_scene as worker_scene


@pytest.fixture(autouse=True)
def _enable_silent_retry(monkeypatch):
    monkeypatch.setenv("HERMES_WEBUI_SILENT_FAILURE_RETRY", "1")


class _SessionDbStub:
    """A stand-in SessionDB whose liveness ``_session_db_is_open`` can read."""

    def __init__(self, label):
        self.label = label
        self._conn = object()
        self.close_calls = 0

    def close(self):
        self.close_calls += 1
        self._conn = None


def test_the_retry_never_closes_the_session_db_its_agent_uses(
    worker_scene, monkeypatch,
):
    """The rebuilt Agent keeps a live connection once the turn settles.

    Both attempts previously shared one handle: the retry kept the open handle
    out of the turn's kwargs and discarded the fresh one, and the eviction that
    retired the replaced Agent then closed that shared handle under the retry.
    """
    scene = worker_scene
    base = streaming._get_ai_agent()
    built = []
    handles = []

    def make_db():
        handle = _SessionDbStub(len(handles))
        handles.append(handle)
        return handle

    class RecordingAgent(base):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._session_db = kwargs.get("session_db")
            built.append(self)

    def on_run():
        if _runs(scene) == 1:
            scene.result = _silent_result()
        else:
            scene.result = {"messages": [
                _user_row(), {"role": "assistant", "content": "Finished."},
            ]}

    scene.on_run = on_run
    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: RecordingAgent)
    monkeypatch.setattr(
        streaming, "_build_session_db_for_stream", lambda _path: make_db(),
    )
    # The boundary closes the superseded handle only when its lifecycle commit
    # succeeds; on any commit failure it deliberately returns without closing,
    # because uncommitted work may still need the connection. Whether that
    # commit succeeds depends on the installed Agent (an Agent older than
    # v0.18.0 has no context-local home override, so the commit raises and the
    # handle is kept open by design). Drive the commit-success path explicitly
    # so the assertion below tests the retry's ownership, not the environment.
    monkeypatch.setattr(
        streaming, "_lifecycle_commit_session_memory", lambda *a, **k: True,
    )
    monkeypatch.setattr(
        streaming, "_lifecycle_has_uncommitted_work", lambda _sid: False,
    )

    scene.run()

    assert _runs(scene) == 2, "the silent turn must have been retried"
    first, retry = built[0], built[1]
    assert retry._session_db is not None, "the retry Agent was built without a session DB"
    assert streaming._session_db_is_open(retry._session_db), (
        "the retry's session DB was closed under it; every write of the retry's "
        "answer would hit a closed connection"
    )
    assert retry._session_db is not first._session_db, (
        "the retry Agent must not share the replaced Agent's session DB handle"
    )
    assert not streaming._session_db_is_open(first._session_db), (
        "the handle the superseded Agent held must be closed at the session boundary"
    )
    stranded = [
        handle for handle in handles
        if handle is not retry._session_db
        and handle is not first._session_db
        and streaming._session_db_is_open(handle)
    ]
    assert not stranded, (
        "a superseded handle nobody holds was left open: "
        f"{[handle.label for handle in stranded]}"
    )
