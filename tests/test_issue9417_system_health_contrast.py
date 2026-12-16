"""Readability regression for the unavailable system-health row (#9417).

The numeric/ARIA repair marks an unmeasurable row with ``is-unavailable``.  An
earlier styling pass also put ``opacity:.62`` on the whole row, which dimmed the
10–11px metric-name text below the normal-text contrast criterion.  These cases
load the real stylesheet in Chromium and measure the composited label/background
pair, so a future whole-row opacity change cannot pass a source-only check.
"""

from __future__ import annotations

import html
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile

import pytest


ROOT = pathlib.Path(__file__).resolve().parent.parent
CSS_PATH = ROOT / "static" / "style.css"

_FIXTURE = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<script>
const params = new URLSearchParams(location.search);
if (params.get('dark') === '1') document.documentElement.classList.add('dark');
if (params.get('skin')) document.documentElement.setAttribute('data-skin', params.get('skin'));
</script>
<link rel="stylesheet" href="__CSS_URI__">
</head>
<body>
<div class="system-health-panel insights-card">
  <div class="system-health-metrics">
    <div class="system-health-metric is-unavailable" data-system-health-metric="cpu">
      <div class="system-health-label"><span>CPU</span><span class="system-health-value" data-system-health-value>—</span></div>
      <div class="system-health-bar" role="progressbar" aria-label="CPU usage" aria-valuemin="0" aria-valuemax="100" aria-valuetext="Unavailable"><div class="system-health-bar-fill"></div></div>
    </div>
  </div>
</div>
<pre id="probe">UNSET</pre>
<script>
const root = document.documentElement;
const row = document.querySelector('.system-health-metric');
const label = row.querySelector('.system-health-label');
const rowStyle = getComputedStyle(row);
const labelStyle = getComputedStyle(label);
const bodyStyle = getComputedStyle(document.body);
document.getElementById('probe').textContent = JSON.stringify({
  rootClass: root.className,
  rootSkin: root.getAttribute('data-skin'),
  innerWidth: window.innerWidth,
  fontSize: labelStyle.fontSize,
  opacity: Number(rowStyle.opacity),
  text: labelStyle.color,
  rowBg: rowStyle.backgroundColor,
  pageBg: bodyStyle.backgroundColor,
});
</script>
</body>
</html>
"""


def _chrome_shell() -> pathlib.Path | None:
    env = os.environ.get("CHROME_HEADLESS_SHELL")
    if env and pathlib.Path(env).is_file():
        return pathlib.Path(env)
    found = shutil.which("chrome-headless-shell")
    if found:
        return pathlib.Path(found)

    roots = []
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        roots.append(pathlib.Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]))
    roots.extend(
        [
            pathlib.Path.home() / ".cache" / "ms-playwright",
            pathlib.Path.home() / "Library" / "Caches" / "ms-playwright",
            pathlib.Path.home() / "AppData" / "Local" / "ms-playwright",
        ]
    )
    patterns = (
        "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        "chromium_headless_shell-*/chrome-linux/headless_shell",
        "chromium_headless_shell-*/chrome-headless-shell-mac-arm64/chrome-headless-shell",
        "chromium_headless_shell-*/chrome-headless-shell-mac-x64/chrome-headless-shell",
        "chromium_headless_shell-*/chrome-headless-shell-win64/chrome-headless-shell.exe",
        "chromium-*/chrome-linux/chrome",
        "chromium-*/chrome-mac/Chromium.app/Contents/MacOS/Chromium",
        "chromium-*/chrome-win/chrome.exe",
    )
    for root in roots:
        for pattern in patterns:
            matches = sorted(root.glob(pattern))
            if matches:
                return matches[-1]
    return None


def _rgb(value: str) -> tuple[float, float, float, float]:
    match = re.fullmatch(r"rgba?\(([^)]*)\)", value.strip())
    assert match, f"expected an rgb()/rgba() computed color, got {value!r}"
    parts = [float(part) for part in match.group(1).split(",")]
    assert len(parts) in (3, 4), value
    return parts[0], parts[1], parts[2], parts[3] if len(parts) == 4 else 1.0


def _over(
    fg: tuple[float, float, float, float],
    bg: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    alpha = fg[3] + bg[3] * (1 - fg[3])
    if alpha == 0:
        return 0.0, 0.0, 0.0, 0.0
    channels = tuple(
        (fg[index] * fg[3] + bg[index] * bg[3] * (1 - fg[3])) / alpha
        for index in range(3)
    )
    return channels[0], channels[1], channels[2], alpha


def _luminance(color: tuple[float, float, float, float]) -> float:
    def channel(value: float) -> float:
        value /= 255.0
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    red, green, blue, _ = color
    return 0.2126 * channel(red) + 0.7152 * channel(green) + 0.0722 * channel(blue)


def _contrast(
    fg: tuple[float, float, float, float],
    bg: tuple[float, float, float, float],
) -> float:
    high, low = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _measure(width: int, skin: str, dark: bool) -> dict:
    chrome = _chrome_shell()
    if chrome is None:
        pytest.skip("chrome-headless-shell is not installed")
    query = f"skin={skin}&dark={int(dark)}" if skin != "default" else f"dark={int(dark)}"
    with tempfile.TemporaryDirectory() as tmp:
        page = pathlib.Path(tmp) / "system-health.html"
        page.write_text(_FIXTURE.replace("__CSS_URI__", CSS_PATH.as_uri()), encoding="utf-8")
        proc = subprocess.run(
            [
                str(chrome),
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--headless",
                f"--window-size={width},900",
                "--dump-dom",
                f"{page.as_uri()}?{query}",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    assert proc.returncode == 0, proc.stderr[-500:]
    match = re.search(r'<pre id="probe">([^<]*)</pre>', proc.stdout)
    assert match, "Chromium did not return the contrast probe"
    payload = html.unescape(match.group(1)).strip()
    assert payload != "UNSET"
    return json.loads(payload)


@pytest.mark.parametrize("width", [1400, 390], ids=["desktop", "mobile"])
@pytest.mark.parametrize("skin", ["default", "geist-contrast"])
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_unavailable_system_health_label_meets_normal_text_contrast(width, skin, dark):
    row = _measure(width, skin, dark)

    assert row["innerWidth"] == width
    assert row["rootClass"] == ("dark" if dark else "")
    assert row["rootSkin"] == (None if skin == "default" else skin)
    assert row["fontSize"] in ("10px", "11px")

    page_bg = _rgb(row["pageBg"])
    row_bg = _rgb(row["rowBg"])
    text = _rgb(row["text"])
    opacity = float(row["opacity"])

    # ``opacity`` applies to the row as a group: composite the label over the
    # row first, then composite that group and the row background over the page.
    effective_bg = _over((*row_bg[:3], row_bg[3] * opacity), page_bg)
    text_on_row = _over(text, row_bg)
    effective_text = _over((*text_on_row[:3], text_on_row[3] * opacity), page_bg)
    ratio = _contrast(effective_text, effective_bg)

    assert ratio >= 4.5, (
        f"unavailable system-health label, {skin} {'dark' if dark else 'light'} "
        f"at {width}px: {ratio:.2f}:1 (opacity={opacity}, text={row['text']}, "
        f"row={row['rowBg']}, page={row['pageBg']})"
    )
