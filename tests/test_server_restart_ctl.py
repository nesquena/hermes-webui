import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from api import config as api_config
from api.routes import (
    _SERVER_RESTART_LOCK,
    _detect_server_mode,
    _handle_server_restart,
)


class TestServerRestartCtl(unittest.TestCase):
    def setUp(self):
        if _SERVER_RESTART_LOCK.locked():
            _SERVER_RESTART_LOCK.release()

    def tearDown(self):
        if _SERVER_RESTART_LOCK.locked():
            _SERVER_RESTART_LOCK.release()

    def _write_ctl_files(self, tmpdir: str, *, pid: int | None = None, repo_root: str | None = None) -> dict[str, str]:
        base = Path(tmpdir)
        pid_file = base / "webui.pid"
        state_file = base / "webui.ctl.env"
        actual_pid = os.getpid() if pid is None else pid
        actual_root = str(api_config.REPO_ROOT) if repo_root is None else repo_root
        pid_file.write_text(str(actual_pid), encoding="utf-8")
        state_file.write_text(
            f'PID={actual_pid}\nREPO_ROOT="{actual_root}"\n',
            encoding="utf-8",
        )
        return {
            "HERMES_WEBUI_PID_FILE": str(pid_file),
            "HERMES_WEBUI_CTL_STATE_FILE": str(state_file),
        }

    def test_detect_server_mode_docker(self):
        with patch("os.path.isfile", side_effect=lambda p: p == "/.dockerenv"):
            self.assertEqual(_detect_server_mode(), "Docker")

    def test_detect_server_mode_systemd(self):
        with patch("os.path.isfile", return_value=False):
            with patch.dict(os.environ, {"INVOCATION_ID": "abc-123"}):
                self.assertEqual(_detect_server_mode(), "systemd")

    def test_detect_server_mode_native_app(self):
        with patch("os.path.isfile", return_value=False):
            with patch.dict(os.environ, {"HERMES_WEBUI_NATIVE_APP": "1"}, clear=True):
                self.assertEqual(_detect_server_mode(), "native-app")

    def test_detect_server_mode_foreground_fallback(self):
        with patch("os.path.isfile", return_value=False):
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(_detect_server_mode(), "foreground")

    def test_handle_server_restart_refused_when_not_ctl_owned(self):
        handler = MagicMock()
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {
                "HERMES_WEBUI_PID_FILE": str(Path(tmpdir) / "missing.pid"),
                "HERMES_WEBUI_CTL_STATE_FILE": str(Path(tmpdir) / "missing.ctl.env"),
            }
            with patch.dict(os.environ, env, clear=True):
                with patch("api.routes.j") as mock_j:
                    res = _handle_server_restart(handler)
                    self.assertTrue(res)
                    mock_j.assert_called_once()
                    args, kwargs = mock_j.call_args
                    payload = args[1]
                    self.assertFalse(payload["ok"])
                    self.assertIn("Cannot restart", payload["error"])
                    self.assertEqual(payload["mode"], "foreground")
                    self.assertEqual(kwargs.get("status"), 400)

    def test_handle_server_restart_busy_429(self):
        handler = MagicMock()
        with tempfile.TemporaryDirectory() as tmpdir:
            env = self._write_ctl_files(tmpdir)
            _SERVER_RESTART_LOCK.acquire()
            try:
                with patch.dict(os.environ, env, clear=True):
                    with patch("api.routes.j") as mock_j:
                        res = _handle_server_restart(handler)
                        self.assertTrue(res)
                        mock_j.assert_called_once()
                        args, kwargs = mock_j.call_args
                        payload = args[1]
                        self.assertFalse(payload["ok"])
                        self.assertIn("already in progress", payload["error"])
                        self.assertEqual(kwargs.get("status"), 429)
            finally:
                _SERVER_RESTART_LOCK.release()

    def test_handle_server_restart_ctl_missing_500(self):
        handler = MagicMock()
        with tempfile.TemporaryDirectory() as tmpdir:
            env = self._write_ctl_files(tmpdir)
            with patch.dict(os.environ, env, clear=True):
                with patch("api.routes.j") as mock_j:
                    with patch("pathlib.Path.is_file", return_value=False):
                        res = _handle_server_restart(handler)
                        self.assertTrue(res)
                        mock_j.assert_called_once()
                        args, kwargs = mock_j.call_args
                        payload = args[1]
                        self.assertFalse(payload["ok"])
                        self.assertIn("ctl.sh not found", payload["error"])
                        self.assertEqual(kwargs.get("status"), 500)
                        self.assertFalse(_SERVER_RESTART_LOCK.locked())

    def test_handle_server_restart_success(self):
        handler = MagicMock()
        with tempfile.TemporaryDirectory() as tmpdir:
            env = self._write_ctl_files(tmpdir)
            with patch.dict(os.environ, env, clear=True):
                with patch("api.routes.j") as mock_j:
                    with patch("threading.Thread") as mock_thread_cls:
                        mock_thread = MagicMock()
                        mock_thread_cls.return_value = mock_thread
                        res = _handle_server_restart(handler)
                        self.assertTrue(res)
                        mock_j.assert_called_once()
                        args, _kwargs = mock_j.call_args
                        payload = args[1]
                        self.assertTrue(payload["ok"])
                        self.assertEqual(payload["status"], "restarting")
                        self.assertIn("server_started_at", payload)
                        mock_thread.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
