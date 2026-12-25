#!/usr/bin/env python3
"""
Headless Chromium gate: model-picker filtering must not detach a composing IME input.

WHY THIS EXISTS
  #8530's remaining failure is not focus policy; it is node lifetime. The picker
  filter used to clear the dropdown with innerHTML on every input event. During a
  real CJK composition that disconnected the search input, Chromium committed the
  preedit into the surviving value and then committed the final text again:
  preedit 模 -> update 模型 -> commit 模型 produced 模模型模型. An ordinary input
  attached to the document produced 模型, so this is picker-owned behavior.

WHAT IT CHECKS
  With the real server page in headless Chromium, drive CDP IME composition in:
    - an ordinary attached input control;
    - the composer model-picker search input;
    - the Settings model-picker search input.
  Every field must end with exactly 模型 after two composition updates and the
  commit. The picker checks also prove the original input node stayed connected
  and was never removed while its rows rebuilt; focus policy is covered by the
  picker focus suite because this gate is scoped to composition ownership.

SCOPE
  Agent-free, like tests/browser_smoke.py: real server.py on an ephemeral port
  with isolated temp state. No provider or Hermes Agent traffic is needed.

USAGE
  python tests/browser_model_picker_ime.py
  (Requires: playwright + chromium. Set MODEL_PICKER_IME_PORT to pin the port.)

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

PREEDIT_1 = "模"
PREEDIT_2 = "模型"
COMMIT = "模型"

SEED_JS = """() => {
  window.__seedImeModelOptions = (id) => {
    const sel = document.getElementById(id);
    sel.innerHTML = '';
    const group = document.createElement('optgroup');
    group.label = 'IME fixtures';
    group.dataset.provider = 'ime-fixture';
    for (const model of ['ime-fixture/model-one', 'ime-fixture/model-two', 'ime-fixture/model-three']) {
      const opt = document.createElement('option');
      opt.value = model;
      opt.textContent = model;
      group.appendChild(opt);
    }
    sel.appendChild(group);
    sel.value = 'ime-fixture/model-one';
  };
  window.__seedImeModelOptions('modelSelect');
  window.__seedImeModelOptions('settingsModel');
  if (!document.getElementById('imeOrdinaryControl')) {
    const control = document.createElement('input');
    control.id = 'imeOrdinaryControl';
    document.body.appendChild(control);
  }
  return true;
}"""

OPEN_COMPOSER_JS = """async () => {
  await toggleModelDropdown();
  await new Promise((resolve) => setTimeout(resolve, 80));
  return !!document.querySelector('#composerModelDropdown.open .model-search-input');
}"""

OPEN_SETTINGS_JS = """async () => {
  if (typeof closeModelDropdown === 'function') closeModelDropdown();
  // Show the static Settings pane as a DOM fixture without starting
  // loadSettingsPanel(): that data load deliberately repopulates the select
  // asynchronously, which is outside the picker composition contract under test.
  document.querySelector('main.main').classList.add('showing-settings');
  document.querySelectorAll('.settings-pane').forEach((pane) => pane.classList.remove('active'));
  document.getElementById('settingsPanePreferences').classList.add('active');
  window.__seedImeModelOptions('settingsModel');
  openSettingsModelDropdown();
  await new Promise((resolve) => setTimeout(resolve, 80));
  const dd = document.getElementById('settingsModelDropdown');
  const sel = document.getElementById('settingsModel');
  const pane = document.getElementById('settingsPanePreferences');
  return {
    input: !!document.querySelector('#settingsModelDropdown.open .model-search-input'),
    dropdown: !!dd,
    open: !!(dd && dd.classList.contains('open')),
    children: dd ? dd.children.length : -1,
    select: !!sel,
    options: sel ? sel.options.length : -1,
    pane: pane ? pane.className : '',
  };
}"""

PREPARE_FIELD_JS = """(selector) => {
  const input = document.querySelector(selector);
  if (!input) return {error: 'missing input'};
  input.value = '';
  input.focus();
  const probe = {input, removedInput: false};
  if (input.id !== 'imeOrdinaryControl') {
    const dropdown = input.closest('.model-dropdown');
    new MutationObserver((records) => {
      for (const record of records) {
        for (const node of record.removedNodes) {
          if (node === input || (node.contains && node.contains(input))) probe.removedInput = true;
        }
      }
    }).observe(dropdown, {childList: true, subtree: true});
  }
  window.__imeProbe = probe;
  return {focused: document.activeElement === input, connected: input.isConnected};
}"""

FIELD_STATE_JS = """() => {
  const probe = window.__imeProbe;
  const input = probe.input;
  return {
    value: input.value,
    focused: document.activeElement === input,
    connected: input.isConnected,
    removedInput: probe.removedInput,
    active: document.activeElement && (document.activeElement.id || document.activeElement.className || document.activeElement.tagName),
  };
}"""


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_health(base, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base + "/health", timeout=2) as response:
                if response.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.5)
    return False


def _ime_cycle(cdp, page):
    cdp.send("Input.imeSetComposition", {"text": PREEDIT_1, "selectionStart": 1, "selectionEnd": 1})
    page.wait_for_timeout(30)
    cdp.send("Input.imeSetComposition", {"text": PREEDIT_2, "selectionStart": 2, "selectionEnd": 2})
    page.wait_for_timeout(30)
    # Chromium exposes insertText rather than a separate Input.commitText CDP
    # method; with an active composition this is the commit edge.
    cdp.send("Input.insertText", {"text": COMMIT})
    page.wait_for_timeout(80)


def _check_field(cdp, page, label, selector):
    prepared = page.evaluate(PREPARE_FIELD_JS, selector)
    if not prepared.get("focused") or not prepared.get("connected"):
        return [f"  [{label}] setup: could not focus an attached input: {prepared}"]
    _ime_cycle(cdp, page)
    state = page.evaluate(FIELD_STATE_JS)
    failures = []
    if state["value"] != COMMIT:
        failures.append(f"  [{label}] committed {state['value']!r}, want {COMMIT!r}")
    if label != "ordinary input":
        if not state["connected"] or state["removedInput"]:
            failures.append(f"  [{label}] composing input node lifetime violated: {state}")
    if not failures:
        print(f"OK  {label}: multi-update composition committed once")
    return failures


def _run_browser_checks(browser, base):
    ctx = browser.new_context(base_url=base, viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto("/", wait_until="domcontentloaded")
    page.wait_for_selector("#modelSelect", state="attached", timeout=15000)
    page.wait_for_timeout(1000)
    if not page.evaluate(SEED_JS):
        ctx.close()
        return ["  setup: could not seed picker fixtures"]
    cdp = page.context.new_cdp_session(page)
    failures = []
    failures.extend(_check_field(cdp, page, "ordinary input", "#imeOrdinaryControl"))
    if not page.evaluate(OPEN_COMPOSER_JS):
        failures.append("  [composer picker] setup: dropdown did not open with a search input")
    else:
        failures.extend(_check_field(cdp, page, "composer picker", "#composerModelDropdown .model-search-input"))
    settings_open = page.evaluate(OPEN_SETTINGS_JS)
    if not settings_open.get("input"):
        failures.append(f"  [settings picker] setup: dropdown did not open with a search input: {settings_open}")
    else:
        failures.extend(_check_field(cdp, page, "settings picker", "#settingsModelDropdown .model-search-input"))
    for err in errors:
        failures.append(f"  page error: {err}")
    ctx.close()
    return failures


def main():
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("ERROR: playwright is not installed", file=sys.stderr)
        return 2

    port = int(os.environ.get("MODEL_PICKER_IME_PORT") or _free_port())
    base = f"http://127.0.0.1:{port}"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with tempfile.TemporaryDirectory(prefix="hermes-ime-home-") as home, tempfile.TemporaryDirectory(
        prefix="hermes-ime-state-"
    ) as state, tempfile.TemporaryDirectory(prefix="hermes-ime-workspace-") as workspace:
        env = os.environ.copy()
        # Same isolation contract as the other browser gates (e.g. browser_approval_first_click.py): no host
        # WebUI settings or provider keys, and every Hermes home/config path inside this run's temp dirs.
        # HERMES_BASE_HOME and HERMES_CONFIG_PATH must be pinned too: an inherited value outranks HERMES_HOME
        # and would point the server at the caller's real profile.
        for key in list(env):
            if key.upper().startswith("HERMES_WEBUI_") or key.endswith("_API_KEY"):
                env.pop(key, None)
        env.pop("API_SERVER_KEY", None)
        env.update(
            {
                "HERMES_HOME": home,
                "HERMES_BASE_HOME": home,
                "HERMES_CONFIG_PATH": os.path.join(home, "config.yaml"),
                "HERMES_WEBUI_STATE_DIR": state,
                "HERMES_WEBUI_DEFAULT_WORKSPACE": workspace,
                "HERMES_WEBUI_HOST": "127.0.0.1",
                "HERMES_WEBUI_PORT": str(port),
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
            }
        )
        server = subprocess.Popen(
            [sys.executable, "server.py"],
            cwd=root,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            if not _wait_for_health(base):
                print("ERROR: server did not become healthy", file=sys.stderr)
                return 2
            with sync_playwright() as playwright:
                launch_kwargs = {"headless": True}
                executable = os.environ.get("MODEL_PICKER_IME_CHROMIUM")
                if executable:
                    launch_kwargs["executable_path"] = executable
                try:
                    browser = playwright.chromium.launch(**launch_kwargs)
                except PlaywrightError as exc:
                    print(f"ERROR: could not launch Chromium: {exc}", file=sys.stderr)
                    return 2
                try:
                    failures = _run_browser_checks(browser, base)
                finally:
                    browser.close()
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)

    if failures:
        print("FAIL  model-picker IME regression:")
        print("\n".join(failures))
        return 1
    print("PASS  model-picker IME composition regression")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
