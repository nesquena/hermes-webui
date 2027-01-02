"""Per-window profile selection (api/window_profile.py, static/window_profile.js).

The ``hermes_profile`` cookie is shared by every window and tab on a host. A
profile switch in one window (or opening another profile's session, which
auto-switches) re-scoped every other open window, whose next profile-scoped
call failed with ``409 session_profile_mismatch``. Each window now sends its
own profile (``X-Hermes-Profile`` header, or ``window_profile`` on GET), and
the cookie is only the default for a window that has not pinned one.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

import pytest

import api.window_profile as wp

REPO_ROOT = Path(__file__).resolve().parents[1]


class _Headers(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class _Handler:
    def __init__(self, method="GET", path="/api/sessions", headers=None):
        self.command = method
        self.path = path
        self.headers = _Headers(headers or {})


# ── read_window_profile_request ──────────────────────────────────────────────

def test_header_is_read_for_any_method():
    for method in ("GET", "POST", "PATCH", "DELETE"):
        h = _Handler(method, "/api/x", {"X-Hermes-Profile": " alpha "})
        assert wp.read_window_profile_request(h) == "alpha"


def test_query_param_is_read_for_get_and_head_only():
    assert wp.read_window_profile_request(_Handler("GET", "/api/chat/stream?stream_id=1&window_profile=alpha")) == "alpha"
    assert wp.read_window_profile_request(_Handler("HEAD", "/api/media?window_profile=alpha")) == "alpha"
    # A write never takes the profile from the URL: a cross-site form or link
    # can set a query string but not a custom header.
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert wp.read_window_profile_request(_Handler(method, "/api/session/new?window_profile=alpha")) is None


def test_header_wins_over_query_param():
    h = _Handler("GET", "/api/x?window_profile=beta", {"X-Hermes-Profile": "alpha"})
    assert wp.read_window_profile_request(h) == "alpha"


def test_no_window_profile_means_cookie_behaviour():
    assert wp.read_window_profile_request(_Handler("GET", "/api/sessions")) is None


# ── apply_window_profile ─────────────────────────────────────────────────────

@pytest.fixture
def profiles_home(tmp_path, monkeypatch):
    import api.profiles as p

    (tmp_path / "profiles" / "alpha").mkdir(parents=True)
    (tmp_path / "profiles" / "beta").mkdir(parents=True)
    monkeypatch.setattr(p, "_DEFAULT_HERMES_HOME", tmp_path)
    monkeypatch.setattr(p, "_is_isolated_profile_mode", lambda: False)
    p.clear_request_profile()
    yield tmp_path
    p.clear_request_profile()


@pytest.fixture
def auth_off(monkeypatch):
    import api.auth as auth

    monkeypatch.setattr(auth, "is_auth_enabled", lambda: False)


@pytest.fixture
def auth_on(monkeypatch):
    """Password auth on; the test sets the session verdict and the trusted binding."""
    import api.auth as auth

    state = {"session": True, "info": {"auth_type": "password"}}
    monkeypatch.setattr(auth, "is_auth_enabled", lambda: True)
    monkeypatch.setattr(wp, "_request_has_verified_session", lambda _h: state["session"])
    monkeypatch.setattr(auth, "ensure_trusted_auth_session", lambda _h: state["info"])
    return state


def _active():
    from api.profiles import get_active_profile_name

    return get_active_profile_name()


def test_apply_sets_request_profile(profiles_home, auth_off):
    from api.profiles import set_request_profile

    set_request_profile("beta")  # the shared cookie says beta
    assert wp.apply_window_profile(_Handler(), "alpha") is None
    assert _active() == "alpha"


def test_apply_none_keeps_cookie_profile(profiles_home, auth_off):
    from api.profiles import set_request_profile

    set_request_profile("beta")
    assert wp.apply_window_profile(_Handler(), None) is None
    assert _active() == "beta"


def test_default_and_root_alias_are_accepted(profiles_home, auth_off):
    assert wp.apply_window_profile(_Handler(), "default") is None
    assert _active() == "default"


@pytest.mark.parametrize("bad", ["", "../etc", "Alpha", "a" * 65, "alpha/../beta", "ghost"])
def test_invalid_or_unknown_profile_fails_closed(profiles_home, auth_off, bad):
    from api.profiles import set_request_profile

    set_request_profile("beta")
    status, body = wp.apply_window_profile(_Handler(), bad)
    assert status == 400
    assert body["code"] == "window_profile_invalid"
    # No silent fallback: the caller answers with the error, never runs the
    # route under the cookie profile.


def test_auth_on_without_session_ignores_window_profile(profiles_home, auth_on):
    """Public routes reach apply without a session; they must not run as a
    caller-chosen profile nor reveal whether it exists."""
    from api.profiles import set_request_profile

    auth_on["session"] = False
    set_request_profile("beta")
    assert wp.apply_window_profile(_Handler(), "alpha") is None
    assert _active() == "beta"
    assert wp.apply_window_profile(_Handler(), "ghost") is None  # no existence oracle


def test_auth_on_with_session_applies(profiles_home, auth_on):
    assert wp.apply_window_profile(_Handler(), "alpha") is None
    assert _active() == "alpha"


def test_auth_on_unknown_profile_rejected(profiles_home, auth_on):
    status, body = wp.apply_window_profile(_Handler(), "ghost")
    assert (status, body["code"]) == (400, "window_profile_invalid")


def test_trusted_bound_profile_mismatch_is_forbidden(profiles_home, auth_on):
    from api.profiles import set_request_profile

    auth_on["info"] = {"auth_type": "trusted", "bound_profile": "beta"}
    set_request_profile("beta")
    status, body = wp.apply_window_profile(_Handler(), "alpha")
    assert (status, body["code"]) == (403, "window_profile_forbidden")
    assert _active() == "beta"  # the binding is restored, never the requested profile


def test_trusted_bound_profile_match_is_allowed(profiles_home, auth_on):
    auth_on["info"] = {"auth_type": "trusted", "bound_profile": "alpha"}
    assert wp.apply_window_profile(_Handler(), "alpha") is None
    assert _active() == "alpha"


def test_auth_state_error_fails_closed(profiles_home, monkeypatch):
    import api.auth as auth

    def boom():
        raise RuntimeError("auth state unavailable")

    monkeypatch.setattr(auth, "is_auth_enabled", boom)
    status, body = wp.apply_window_profile(_Handler(), "alpha")
    assert (status, body["code"]) == (403, "window_profile_forbidden")


def test_isolated_profile_mode_ignores_window_profile(profiles_home, auth_off, monkeypatch):
    import api.profiles as p

    monkeypatch.setattr(p, "_is_isolated_profile_mode", lambda: True)
    assert wp.apply_window_profile(_Handler(), "ghost") is None


def test_server_applies_window_profile_after_auth():
    src = (REPO_ROOT / "server.py").read_text(encoding="utf-8")
    for marker in ("if not check_auth_or_close(self, parsed): return\n            if reject_window_profile(self): return",
                   "check_auth_or_close(self, parsed): return\n            if not _is_csp_report_post and reject_window_profile(self): return"):
        assert marker in src


def test_reject_sends_error_and_closes_connection(profiles_home, auth_off, monkeypatch):
    from api import helpers

    sent, armed = [], []
    monkeypatch.setattr(helpers, "j", lambda h, body, status=200, **kw: sent.append((status, body)))
    monkeypatch.setattr(helpers, "arm_connection_close_if_body_pending", lambda h: armed.append(h))
    bad = _Handler(headers={wp.WINDOW_PROFILE_HEADER: "ghost"})
    assert wp.reject_window_profile(bad) is True
    assert sent == [(400, {"error": "Unknown window profile", "code": "window_profile_invalid"})]
    assert armed == [bad]
    sent.clear()
    assert wp.reject_window_profile(_Handler(headers={wp.WINDOW_PROFILE_HEADER: "alpha"})) is False
    assert wp.reject_window_profile(_Handler()) is False
    assert sent == []


# ── Live server: two windows, one shared cookie jar ──────────────────────────

def _make_profiles():
    from tests.conftest import TEST_STATE_DIR

    for name in ("wp-alpha", "wp-beta"):
        (TEST_STATE_DIR / "profiles" / name).mkdir(parents=True, exist_ok=True)


def _request(opener, base_url, method, path, *, body=None, window=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base_url + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if window:
        req.add_header("X-Hermes-Profile", window)
    try:
        with opener.open(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw or b"{}")
        except ValueError:
            return e.code, {"raw": raw.decode("utf-8", "replace")}


def test_two_windows_keep_their_own_profile(base_url):
    """Regression: window A on alpha, window B switches the shared cookie to
    beta. Window A's next profile-scoped call must still run as alpha."""
    _make_profiles()
    jar = CookieJar()  # one browser = one cookie jar for both windows
    browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    # Window A switches to alpha (cookie = alpha) and creates a session there.
    status, _ = _request(browser, base_url, "POST", "/api/profile/switch", body={"name": "wp-alpha"})
    assert status == 200
    status, created = _request(browser, base_url, "POST", "/api/session/new", body={}, window="wp-alpha")
    assert status == 200, created
    sid = created["session"]["session_id"]
    assert created["session"].get("profile") == "wp-alpha"

    # Window B switches the shared cookie to beta.
    status, _ = _request(browser, base_url, "POST", "/api/profile/switch", body={"name": "wp-beta"}, window="wp-alpha")
    assert status == 200

    # Before the fix window A had no way to say which profile it was on: the
    # cookie decided, and its own session answered 409 session_profile_mismatch.
    status, body = _request(browser, base_url, "GET", f"/api/session?session_id={sid}&messages=0")
    assert status == 409 and body.get("code") == "session_profile_mismatch"

    # Window A sends its pinned profile and keeps working.
    status, body = _request(browser, base_url, "GET", f"/api/session?session_id={sid}&messages=0", window="wp-alpha")
    assert status == 200, body
    status, body = _request(browser, base_url, "GET", "/api/profile/active", window="wp-alpha")
    assert status == 200 and body.get("name") == "wp-alpha"
    # EventSource-style query parameter (GET only) works the same way.
    status, body = _request(browser, base_url, "GET", f"/api/session?session_id={sid}&messages=0&window_profile=wp-alpha")
    assert status == 200, body
    # A write from window A on its own session works too.
    status, body = _request(browser, base_url, "POST", "/api/session/rename",
                            body={"session_id": sid, "title": "still alpha"}, window="wp-alpha")
    assert status == 200, body

    # Window B is unaffected and served beta.
    status, body = _request(browser, base_url, "GET", "/api/profile/active", window="wp-beta")
    assert body.get("name") == "wp-beta"

    # A new window (no pin) opens with the last used profile: the cookie.
    status, body = _request(browser, base_url, "GET", "/api/profile/active")
    assert status == 200 and body.get("name") == "wp-beta"


def test_unknown_window_profile_is_rejected_not_downgraded(base_url):
    _make_profiles()
    opener = urllib.request.build_opener()
    status, body = _request(opener, base_url, "GET", "/api/profile/active", window="wp-ghost")
    assert status == 400 and body.get("code") == "window_profile_invalid"
    status, body = _request(opener, base_url, "GET", "/api/profile/active", window="../x")
    assert status == 400 and body.get("code") == "window_profile_invalid"


# ── Client module (node) ─────────────────────────────────────────────────────

NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_client_wrapper_sends_window_profile():
    src = (REPO_ROOT / "static" / "window_profile.js").read_text(encoding="utf-8")
    script = """
const calls=[]; const sources=[]; let out_beaconUnpinned=0;
class FakeHeaders{constructor(init){this.m={};if(init instanceof FakeHeaders)Object.assign(this.m,init.m);else Object.entries(init||{}).forEach(([k,v])=>this.m[k.toLowerCase()]=v);}
  has(k){return k.toLowerCase() in this.m;} set(k,v){this.m[k.toLowerCase()]=v;} get(k){return this.m[k.toLowerCase()]||null;}}
globalThis.Headers=FakeHeaders;
globalThis.location={origin:'http://h:1',href:'http://h:1/session/abc',reload(){globalThis.reloaded=true;}};
globalThis.document={baseURI:'http://h:1/'};
globalThis.window=globalThis; window.name='';
window.fetch=(url,opts)=>{calls.push({url:String(url),opts});return Promise.resolve({status:200,headers:{get:()=>''}});};
window.EventSource=function(url,cfg){sources.push(String(url));};
window.EventSource.CLOSED=2;
const beacons=[];
Object.defineProperty(globalThis,'navigator',{value:{sendBeacon(url,data){beacons.push(String(url));return true;}},configurable:true,writable:true});
eval(SRC);
navigator.sendBeacon('api/terminal/close',{type:'application/json'});
out_beaconUnpinned=beacons.length;
const out={};
fetch('api/sessions');
out.unpinned=calls[0].opts&&calls[0].opts.headers?String(calls[0].opts.headers.get('X-Hermes-Profile')):null;
out.pinBad=HermesWindowProfile.pin('../x');
out.pinOk=HermesWindowProfile.pin('alpha');
out.name=window.name;
fetch('api/sessions',{headers:{'Content-Type':'application/json'}});
out.header=calls[1].opts.headers.get('X-Hermes-Profile');
out.ctKept=calls[1].opts.headers.get('Content-Type');
fetch('https://other.example/api');
out.crossOrigin=calls[2].opts&&calls[2].opts.headers?calls[2].opts.headers.get('X-Hermes-Profile'):null;
fetch('api/x',{headers:{'X-Hermes-Profile':'beta'}});
out.explicit=calls[3].opts.headers.get('X-Hermes-Profile');
new EventSource('api/chat/stream?stream_id=1');
out.es=sources[0];
out.esClosed=EventSource.CLOSED;
const before=calls.length;
out.beaconUnpinnedNative=out_beaconUnpinned;
out.beaconPinnedReturn=navigator.sendBeacon('api/terminal/close',{type:'application/json'});
const bc=calls[before];
out.beaconFetch=bc?{url:bc.url,method:bc.opts.method,keepalive:bc.opts.keepalive,header:bc.opts.headers['X-Hermes-Profile'],ct:bc.opts.headers['Content-Type']}:null;
out.beaconNativeCount=beacons.length;
navigator.sendBeacon('https://other.example/x',null);
out.beaconCrossNative=beacons.length;
out.query=hermesWindowProfileQuery();
out.withProfile=HermesWindowProfile.withProfile('api/media?path=a');
window.name='someone-elses-target';
out.foreignNameKept=HermesWindowProfile.pin('beta')===false&&window.name==='someone-elses-target';
out.foreignNotRead=HermesWindowProfile.get();
console.log(JSON.stringify(out));
""".replace("SRC", json.dumps(src))
    res = subprocess.run([NODE], input=script, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.strip().splitlines()[-1])
    assert out["unpinned"] in (None, "null")
    assert out["pinBad"] is False and out["pinOk"] is True
    assert out["name"] == "hermes-profile:alpha"
    assert out["header"] == "alpha"
    assert out["ctKept"] == "application/json"
    assert out["crossOrigin"] is None
    assert out["explicit"] == "beta"
    assert out["es"] == "http://h:1/api/chat/stream?stream_id=1&window_profile=alpha"
    assert out["esClosed"] == 2
    # sendBeacon cannot carry the header: with a pin it becomes a keepalive fetch.
    assert out["beaconUnpinnedNative"] == 1
    assert out["beaconPinnedReturn"] is True
    assert out["beaconFetch"] == {
        "url": "api/terminal/close", "method": "POST", "keepalive": True,
        "header": "alpha", "ct": "application/json",
    }
    assert out["beaconNativeCount"] == 1
    assert out["beaconCrossNative"] == 2
    assert out["query"] == "&window_profile=alpha"
    assert out["withProfile"] == "http://h:1/api/media?path=a&window_profile=alpha"
    assert out["foreignNameKept"] is True
    assert out["foreignNotRead"] == ""


def test_window_profile_script_loads_before_app_scripts():
    html = (REPO_ROOT / "static" / "index.html").read_text(encoding="utf-8")
    pos = html.find('src="static/window_profile.js?v=__WEBUI_VERSION__"')
    assert pos != -1
    for later in ("static/ui.js", "static/workspace.js", "static/sessions.js", "static/boot.js"):
        assert pos < html.find(f'src="{later}?v=__WEBUI_VERSION__"')
    sw = (REPO_ROOT / "static" / "sw.js").read_text(encoding="utf-8")
    assert "'./static/window_profile.js' + VQ" in sw


def test_profile_switch_sites_pin_the_window():
    pin = "HermesWindowProfile.pin(S.activeProfile)"
    assert pin in (REPO_ROOT / "static" / "panels.js").read_text(encoding="utf-8")
    assert pin in (REPO_ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
    boot = (REPO_ROOT / "static" / "boot.js").read_text(encoding="utf-8")
    assert "if (activeProfileState.status === 'resolved') {" in boot and pin in boot


def test_browser_loaded_urls_carry_the_window_profile():
    """URLs the browser loads itself (img/iframe src, downloads, new tabs) cannot
    send the header, so their builders add the window_profile parameter."""
    ws = (REPO_ROOT / "static" / "workspace.js").read_text(encoding="utf-8")
    start = ws.index("function _workspaceRouteForPath(")
    body = ws[start:ws.index("function _workspaceRouteForPathRel(")]
    assert "HermesWindowProfile.withProfile(href)" in body
    boot = (REPO_ROOT / "static" / "boot.js").read_text(encoding="utf-8")
    start = boot.index("function _buildSessionExportUrl(")
    assert "HermesWindowProfile.withProfile(url.href)" in boot[start:start + 600]
