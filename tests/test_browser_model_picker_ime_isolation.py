"""The model-picker IME browser gate must launch its server fully isolated.

``tests/browser_model_picker_ime.py`` starts ``server.py`` with a copy of the caller's
environment. Overriding only ``HERMES_HOME`` is not enough: an inherited
``HERMES_BASE_HOME`` or ``HERMES_CONFIG_PATH`` outranks it, so running the gate from a
shell with a real profile would point the server at that profile. This drives the
driver's real ``main()`` with the server launch captured (no browser, no server) and
checks the environment it hands to ``server.py``, matching the contract the other
browser gates already follow.
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest

DRIVER = pathlib.Path(__file__).with_name("browser_model_picker_ime.py")

pytestmark = pytest.mark.skipif(not DRIVER.exists(), reason="model-picker IME browser gate not present")


def _load_driver():
    spec = importlib.util.spec_from_file_location("browser_model_picker_ime_under_test", DRIVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ime_gate_server_env_stays_inside_its_temp_dirs(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    caller = tmp_path / "caller-profile"
    caller.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(caller))
    monkeypatch.setenv("HERMES_BASE_HOME", str(caller))
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(caller / "config.yaml"))
    monkeypatch.setenv("HERMES_WEBUI_SETTINGS_FILE", str(caller / "settings.json"))
    monkeypatch.setenv("HERMES_WEBUI_PASSWORD", "caller-password")
    monkeypatch.setenv("EXAMPLE_PROVIDER_API_KEY", "caller-key")
    monkeypatch.setenv("API_SERVER_KEY", "caller-server-key")

    driver = _load_driver()
    launches = []

    class CapturedServer:
        def __init__(self, args, cwd=None, env=None, **kwargs):
            launches.append({"args": list(args), "env": dict(env or {})})

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(driver.subprocess, "Popen", CapturedServer)
    monkeypatch.setattr(driver, "_wait_for_health", lambda base, timeout=90: False)

    assert driver.main() == 2  # health never comes up: the driver stops before any browser work
    assert len(launches) == 1
    env = launches[0]["env"]

    home = pathlib.Path(env["HERMES_HOME"])
    assert home != caller and caller not in home.parents
    assert pathlib.Path(env["HERMES_BASE_HOME"]) == home
    assert pathlib.Path(env["HERMES_CONFIG_PATH"]).parent == home
    for path_key in ("HERMES_WEBUI_STATE_DIR", "HERMES_WEBUI_DEFAULT_WORKSPACE"):
        assert caller not in pathlib.Path(env[path_key]).parents
    assert "HERMES_WEBUI_SETTINGS_FILE" not in env
    assert "HERMES_WEBUI_PASSWORD" not in env
    assert "EXAMPLE_PROVIDER_API_KEY" not in env
    assert "API_SERVER_KEY" not in env
    assert str(caller) not in "\n".join(f"{k}={v}" for k, v in env.items())
