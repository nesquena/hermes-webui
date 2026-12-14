"""Regression: Android Firefox's phantom fine pointer must not disable the keyboard inset."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BOOT_JS_PATH = REPO / "static" / "boot.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

ANDROID_PHONE_UA = "Mozilla/5.0 (Android 14; Mobile; rv:160.0) Gecko/160.0 Firefox/160.0"
IPHONE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"
ANDROID_TABLET_UA = "Mozilla/5.0 (Android 14; Tablet; rv:160.0) Gecko/160.0 Firefox/160.0"
DESKTOP_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:160.0) Gecko/160.0 Firefox/160.0"

_DRIVER_SRC = r"""
const fs = require('fs');
const boot = fs.readFileSync(process.argv[2], 'utf8');
const scenario = JSON.parse(process.argv[3]);

function extractFunc(name) {
  const marker = 'function ' + name + '(';
  const start = boot.indexOf(marker);
  if (start < 0) return '';
  let i = boot.indexOf('{', start);
  let depth = 1;
  i++;
  while (depth > 0 && i < boot.length) {
    if (boot[i] === '{') depth++;
    else if (boot[i] === '}') depth--;
    i++;
  }
  if (depth !== 0) throw new Error('could not extract ' + name);
  return boot.slice(start, i);
}

const helpers = [
  '_hasFinePointerCoexisting',
  '_isTouchOnlyDevice',
  '_isTouchKeyboardViewport',
  '_plausibleVisualViewport',
  '_syncKeyboardBottomInset',
].map(extractFunc).filter(Boolean).join('\n');

function matchMedia(q) {
  if (q === '(hover:none) and (pointer:coarse)') return {matches: scenario.touchPrimary, media: q};
  if (q === '(pointer:coarse)') return {matches: scenario.touchPrimary, media: q};
  if (q === '(any-pointer:fine)') return {matches: scenario.anyFine, media: q};
  if (q === '(pointer:fine)') return {matches: scenario.fine, media: q};
  return {matches: false, media: q};
}
const navigator = {userAgent: scenario.userAgent};
const window = {
  innerHeight: 800,
  innerWidth: 412,
  visualViewport: {height: 560, width: 412, offsetTop: 0, offsetLeft: 0, scale: scenario.scale || 1},
};
const values = {};
const document = {
  documentElement: {
    style: {
      setProperty(name, value) { values[name] = value; },
      removeProperty(name) { delete values[name]; },
    },
  },
};

eval(helpers);
_syncKeyboardBottomInset();
process.stdout.write(JSON.stringify({
  inset: values['--keyboard-bottom-inset'] || '',
  touchOnly: _isTouchOnlyDevice(),
  keyboardViewport: _isTouchKeyboardViewport(),
}));
"""


def _run_case(
    tmp_path: Path,
    *,
    user_agent: str,
    touch_primary: bool,
    any_fine: bool,
    fine: bool,
    scale: float = 1,
) -> dict:
    driver = tmp_path / "driver.js"
    driver.write_text(_DRIVER_SRC, encoding="utf-8")
    scenario = {
        "userAgent": user_agent,
        "touchPrimary": touch_primary,
        "anyFine": any_fine,
        "fine": fine,
        "scale": scale,
    }
    result = subprocess.run(
        [NODE, str(driver), str(BOOT_JS_PATH), json.dumps(scenario)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("user_agent", [ANDROID_PHONE_UA, IPHONE_UA], ids=["android", "iphone"])
def test_phone_phantom_fine_pointer_still_gets_keyboard_inset(tmp_path, user_agent):
    """Gecko Android can report any-pointer:fine on a phone with no fine primary pointer."""
    result = _run_case(
        tmp_path,
        user_agent=user_agent,
        touch_primary=True,
        any_fine=True,
        fine=False,
    )
    assert result["keyboardViewport"] is True
    assert result["inset"] == "240px"


@pytest.mark.parametrize("fine", [False, True])
def test_android_tablet_with_fine_pointer_does_not_get_keyboard_inset(tmp_path, fine):
    """The tablet/hardware-pointer guard remains intact."""
    result = _run_case(
        tmp_path,
        user_agent=ANDROID_TABLET_UA,
        touch_primary=True,
        any_fine=True,
        fine=fine,
    )
    assert result["keyboardViewport"] is False
    assert result["inset"] == ""


def test_android_tablet_without_fine_pointer_gets_keyboard_inset(tmp_path):
    """A tablet with only touch input remains eligible for the software-keyboard inset."""
    result = _run_case(
        tmp_path,
        user_agent=ANDROID_TABLET_UA,
        touch_primary=True,
        any_fine=False,
        fine=False,
    )
    assert result["keyboardViewport"] is True
    assert result["inset"] == "240px"


def test_desktop_viewport_does_not_get_keyboard_inset(tmp_path):
    result = _run_case(
        tmp_path,
        user_agent=DESKTOP_UA,
        touch_primary=False,
        any_fine=True,
        fine=True,
    )
    assert result["keyboardViewport"] is False
    assert result["inset"] == ""


def test_phone_pinch_zoom_still_clears_keyboard_inset(tmp_path):
    """The existing pinch-zoom guard wins even when phone touch detection is correct."""
    result = _run_case(
        tmp_path,
        user_agent=ANDROID_PHONE_UA,
        touch_primary=True,
        any_fine=True,
        fine=False,
        scale=1.2,
    )
    assert result["keyboardViewport"] is True
    assert result["inset"] == ""
