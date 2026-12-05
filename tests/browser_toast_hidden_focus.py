#!/usr/bin/env python3
"""
Headless browser gate: a hidden toast's buttons leave the tab order.

WHY THIS EXISTS
  `#toast` stays in the DOM after it hides; `showToast()` only removes the
  `show` class. The error variant renders Copy and Dismiss buttons, and the
  stylesheet used to hide the toast with `opacity:0` alone, so after the toast
  timed out or was dismissed those invisible buttons were still keyboard
  focusable and exposed to assistive technology.

WHAT IT CHECKS (Chromium, real keyboard)
  - while an error toast is shown, Shift+Tab reaches its Dismiss button;
  - after it auto-dismisses, and after its Dismiss button is pressed, no
    Tab/Shift+Tab stop lands inside `#toast`, `.focus()` cannot move focus
    there, and the toast is `visibility:hidden`;
  - hiding still fades: right after Dismiss the toast is still visible while
    its opacity transition runs.

SCOPE
  Agent-free, like tests/browser_smoke.py: the real server.py on an ephemeral
  port with isolated temp state.

USAGE
  python tests/browser_toast_hidden_focus.py
  (Requires: playwright + chromium.)

EXIT CODES
  0 — every check passed
  1 — a check failed (regression)
  2 — environment/setup failure (server didn't boot, playwright missing, etc.)
"""
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PORT = int(os.getenv("TOAST_FOCUS_PORT") or _free_port())
BASE = f"http://127.0.0.1:{PORT}"
TAB_STOPS = 6
SETTLE_TIMEOUT_MS = 5000

TOAST_SHOWN = (
    "(() => { const cs = getComputedStyle($('toast'));"
    " return cs.visibility === 'visible' && cs.opacity === '1'; })()"
)
TOAST_FADED = "getComputedStyle($('toast')).opacity === '0'"

ACTIVE_IN_TOAST = "!!(document.activeElement && document.activeElement.closest('#toast'))"
ACTIVE_DESC = (
    "(() => { const a = document.activeElement; if (!a) return 'none';"
    " return (a.closest('#toast') ? '#toast ' : '') + a.tagName.toLowerCase()"
    " + (a.className ? '.' + String(a.className).split(' ')[0] : ''); })()"
)


def _wait_for_health(timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(BASE + "/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.5)
    return False


def _wait_until(page, expression, timeout_ms):
    """Poll ``expression`` with page.evaluate (the app's CSP has no 'unsafe-eval')."""
    deadline = time.time() + timeout_ms / 1000
    while time.time() < deadline:
        if page.evaluate(expression):
            return True
        page.wait_for_timeout(50)
    return False


def _tab_stops(page, key):
    page.evaluate("document.activeElement && document.activeElement.blur()")
    stops = []
    for _ in range(TAB_STOPS):
        page.keyboard.press(key)
        stops.append(page.evaluate(ACTIVE_DESC))
    return stops


def _assert_unreachable(page, label):
    failures = []
    state = page.evaluate(
        "(() => { const el = $('toast'); const cs = getComputedStyle(el);"
        " return {show: el.classList.contains('show'), visibility: cs.visibility,"
        " buttons: el.querySelectorAll('button').length}; })()"
    )
    if state["show"]:
        failures.append(f"  [{label}] toast still has the show class")
    if state["buttons"] != 2:
        failures.append(f"  [{label}] expected the stale Copy/Dismiss markup to remain, got {state}")
    if state["visibility"] != "hidden":
        failures.append(f"  [{label}] hidden toast is visibility:{state['visibility']}, expected hidden")
    for key in ("Shift+Tab", "Tab"):
        stops = _tab_stops(page, key)
        if any(s.startswith("#toast") for s in stops):
            failures.append(f"  [{label}] {key} reached the hidden toast: {stops}")
    page.evaluate("document.activeElement && document.activeElement.blur()")
    page.evaluate("$('toast').querySelectorAll('button').forEach(b => b.focus())")
    if page.evaluate(ACTIVE_IN_TOAST):
        failures.append(f"  [{label}] .focus() moved focus onto a hidden toast button")
    return failures


def _check(browser):
    failures = []
    ctx = browser.new_context(base_url=BASE, viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto("/", wait_until="domcontentloaded")
    page.wait_for_selector("#msg", timeout=15000)
    if not _wait_until(page, "typeof showToast === 'function' && !!$('toast')", 15000):
        ctx.close()
        return ["  the app did not initialize"]
    page.wait_for_timeout(1000)

    # Shown: the error toast's buttons are reachable (positive control).
    page.evaluate("showToast('Save failed: disk full', 60000, 'error')")
    if not _wait_until(page, TOAST_SHOWN, SETTLE_TIMEOUT_MS):
        failures.append("  [shown] the error toast never finished fading in")
    stops = _tab_stops(page, "Shift+Tab")
    if not any(s.startswith("#toast button.toast-dismiss") for s in stops):
        failures.append(f"  [shown] Shift+Tab never reached the visible Dismiss button: {stops}")

    # Dismissed with its own button: still fades, then leaves the tab order.
    page.evaluate("$('toast').querySelector('.toast-dismiss').focus()")
    page.keyboard.press("Enter")
    fading = page.evaluate(
        "(() => { const el = $('toast'); return {show: el.classList.contains('show'),"
        " visibility: getComputedStyle(el).visibility, opacity: Number(getComputedStyle(el).opacity)}; })()"
    )
    if fading["show"] or fading["visibility"] != "visible" or not fading["opacity"] > 0:
        failures.append(f"  [dismiss] toast did not fade out after Dismiss: {fading}")
    if not _wait_until(page, TOAST_FADED, SETTLE_TIMEOUT_MS):
        failures.append("  [dismiss] the toast never finished fading out")
    failures.extend(_assert_unreachable(page, "dismiss"))

    # Auto-dismissed by its timer.
    page.evaluate("showToast('Save failed: disk full', 300, 'error')")
    if not _wait_until(page, TOAST_SHOWN, SETTLE_TIMEOUT_MS):
        failures.append("  [timeout] the error toast never finished fading in")
    if not _wait_until(page, "!$('toast').classList.contains('show') && " + TOAST_FADED, SETTLE_TIMEOUT_MS):
        failures.append("  [timeout] the toast never auto-dismissed")
    failures.extend(_assert_unreachable(page, "timeout"))

    for err in errors:
        failures.append(f"  pageerror: {err}")
    if not failures:
        print("OK  hidden toast buttons are out of the tab order (dismiss + timeout)")
    ctx.close()
    return failures


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: playwright not installed", file=sys.stderr)
        return 2

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    server_py = os.path.join(repo_root, "server.py")
    state_dir = tempfile.mkdtemp(prefix="hermes-toast-focus-")
    env = os.environ.copy()
    for k in list(env):
        if k.endswith("_API_KEY"):
            env.pop(k, None)
    env.update({
        "HERMES_WEBUI_PORT": str(PORT),
        "HERMES_WEBUI_HOST": "127.0.0.1",
        "HERMES_WEBUI_STATE_DIR": state_dir,
        "HERMES_HOME": state_dir,
        "HERMES_BASE_HOME": state_dir,
        "HERMES_WEBUI_SKIP_ONBOARDING": "1",
        "HERMES_WEBUI_AGENT_DIR": os.path.join(state_dir, "no-agent"),
    })

    log = open(os.path.join(state_dir, "server.log"), "w")
    proc = subprocess.Popen(
        [sys.executable, server_py], cwd=repo_root, env=env,
        stdout=log, stderr=subprocess.STDOUT,
        **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}),
    )
    try:
        if not _wait_for_health(timeout=60):
            print("SETUP FAIL: server did not become healthy in 30s", file=sys.stderr)
            log.flush()
            with open(os.path.join(state_dir, "server.log")) as f:
                print(f.read()[-2000:], file=sys.stderr)
            return 2

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]
            )
            failures = _check(browser)
            browser.close()

        if failures:
            print("\nTOAST HIDDEN FOCUS FAILED:", file=sys.stderr)
            print("\n".join(failures), file=sys.stderr)
            return 1
        print("\nTOAST HIDDEN FOCUS PASSED")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


if __name__ == "__main__":
    sys.exit(main())
