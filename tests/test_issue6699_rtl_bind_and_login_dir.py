"""Regression tests for PR #6699 — RTL listener stacking and login-page dir."""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

import pytest

import api.routes as routes

REPO_ROOT = Path(__file__).resolve().parent.parent
PANELS_JS = REPO_ROOT / "static" / "panels.js"


class _FakeHandler:
    def __init__(self) -> None:
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.wfile = io.BytesIO()
        self.command = "GET"
        self.path = "/login"
        self.client_address = ("127.0.0.1", 12345)
        self.request_version = "HTTP/1.1"

    def send_response(self, status: int) -> None:
        self.status = status

    def send_header(self, key: str, value: str) -> None:
        self.headers[key] = value

    def end_headers(self) -> None:
        pass


def _extract_bind_settings_rtl_fn() -> str:
    src = PANELS_JS.read_text(encoding="utf-8")
    match = re.search(
        r"function bindSettingsRtlPreference\(settings,\s*rtlCb\)\s*\{.*?\n\}",
        src,
        re.DOTALL,
    )
    assert match is not None, "bindSettingsRtlPreference not found in static/panels.js"
    return match.group(0)


def test_bind_settings_rtl_preference_does_not_stack_listeners() -> None:
    """Calling bindSettingsRtlPreference twice on one checkbox registers one listener."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")

    fn_src = _extract_bind_settings_rtl_fn()
    script = f"""
const listeners = [];
let autosaveCalls = 0;
let storageWrites = 0;
let classToggles = 0;
const storage = {{}};

global.localStorage = {{
  getItem: (k) => (k in storage ? storage[k] : null),
  setItem: (k, v) => {{
    storageWrites += 1;
    storage[k] = String(v);
  }},
}};
global.document = {{
  documentElement: {{
    classList: {{
      _set: new Set(),
      toggle(cls, force) {{
        classToggles += 1;
        if (force) this._set.add(cls);
        else this._set.delete(cls);
      }},
      contains(cls) {{
        return this._set.has(cls);
      }},
    }},
  }},
}};
global._schedulePreferencesAutosave = () => {{
  autosaveCalls += 1;
}};

{fn_src}

const cb = {{
  checked: false,
  addEventListener(type, fn) {{
    if (type === 'change') listeners.push(fn);
  }},
}};

bindSettingsRtlPreference({{ rtl: false }}, cb);
bindSettingsRtlPreference({{ rtl: false }}, cb);

storageWrites = 0;
classToggles = 0;
autosaveCalls = 0;
cb.checked = true;
for (const fn of listeners) fn();

console.log(JSON.stringify({{
  listenerCount: listeners.length,
  storageWrites,
  classToggles,
  autosaveCalls,
  rtlStored: storage['hermes-rtl'],
  hasClass: global.document.documentElement.classList.contains('chat-content-rtl'),
}}));
"""
    proc = subprocess.run(
        [node, "-e", script],
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(proc.stdout.strip())
    assert result["listenerCount"] == 1
    assert result["storageWrites"] == 1
    assert result["classToggles"] == 1
    assert result["autosaveCalls"] == 1
    assert result["rtlStored"] == "true"
    assert result["hasClass"] is True


def test_login_page_dir_attribute(monkeypatch: pytest.MonkeyPatch) -> None:
    """GET /login sets dir='rtl' for fa and dir='ltr' for en and all other locales."""
    import html as _html
    import api.auth as auth

    parsed = urlparse("/login")
    monkeypatch.setattr(auth, "is_password_auth_enabled", lambda: True)
    monkeypatch.setattr(routes, "_oidc_login_html", lambda _parsed: "")

    with mock.patch.object(routes, "load_settings", return_value={"language": "fa"}):
        handler_fa = _FakeHandler()
        routes.handle_get(handler_fa, parsed)
        html_fa = handler_fa.wfile.getvalue().decode("utf-8")
        assert handler_fa.status == 200
        assert '<html lang="fa-IR" dir="rtl">' in html_fa

    with mock.patch.object(routes, "load_settings", return_value={"language": "en"}):
        handler_en = _FakeHandler()
        routes.handle_get(handler_en, parsed)
        html_en = handler_en.wfile.getvalue().decode("utf-8")
        assert handler_en.status == 200
        assert '<html lang="en" dir="ltr">' in html_en

    for loc_key, entry in routes._LOGIN_LOCALE.items():
        if loc_key == "fa":
            continue
        with mock.patch.object(routes, "load_settings", return_value={"language": loc_key}):
            handler = _FakeHandler()
            routes.handle_get(handler, parsed)
            rendered = handler.wfile.getvalue().decode("utf-8")
            assert handler.status == 200
            expected_lang = _html.escape(entry["lang"])
            assert f'<html lang="{expected_lang}" dir="ltr">' in rendered
