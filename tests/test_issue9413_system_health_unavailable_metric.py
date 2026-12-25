"""Behavioural coverage for #9413: an unmeasurable system-health metric must
read as the "—" placeholder, never as a real "0%".

The root cause was `Number(metric && metric.percent)`: when `metric` is `null`
the expression yields `null`, and `Number(null)` is `0` — a finite number, so
the guard `if(!Number.isFinite(percent)) return null` never fired and the card
rendered a genuine-looking zero for a metric that could not be measured.

These cases drive the *real* functions out of `static/ui.js` in Node (the repo
pattern: extract the production function, run it against a DOM shim), so a
Python mirror of the logic can never make them pass.

Covered:
  1. `disk: null` under a "Partial" badge — Disk reads "—", CPU/RAM still read
     their real percentages.
  2. All-unavailable (CPU/RAM/Disk all null) — every row reads "—" and no row
     reports a numeric `aria-valuenow`.
  3. A genuine `{percent: 0}` — still reads "0%" and still reports
     `aria-valuenow="0"`.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import textwrap

import pytest


ROOT = pathlib.Path(__file__).resolve().parent.parent
UI_PATH = ROOT / "static" / "ui.js"
NODE = shutil.which("node")
requires_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


_DRIVER = textwrap.dedent(
    """\
    'use strict';
    const fs = require('node:fs');
    const vm = require('node:vm');
    const assert = require('node:assert/strict');

    const source = fs.readFileSync(process.argv[2], 'utf8');

    // Extract a top-level `function NAME(...)` body from the real ui.js.
    function extractFn(name) {
      const start = source.indexOf(`\\nfunction ${name}(`);
      assert.notEqual(start, -1, `${name}() not found in ui.js`);
      let i = source.indexOf('{', start);
      let depth = 0;
      let inString = null;
      let escaped = false;
      let inLineComment = false;
      let inBlockComment = false;
      for (; i < source.length; i++) {
        const ch = source[i];
        const nxt = source[i + 1] || '';
        if (inLineComment) { if (ch === '\\n') inLineComment = false; continue; }
        if (inBlockComment) { if (ch === '*' && nxt === '/') inBlockComment = false; continue; }
        if (inString) {
          if (escaped) { escaped = false; continue; }
          if (ch === '\\\\') { escaped = true; continue; }
          if (ch === inString) inString = null;
          continue;
        }
        if (ch === '/' && nxt === '/') { inLineComment = true; continue; }
        if (ch === '/' && nxt === '*') { inBlockComment = true; continue; }
        if (ch === '\\'' || ch === '"' || ch === '`') { inString = ch; continue; }
        if (ch === '{') depth += 1;
        if (ch === '}') {
          depth -= 1;
          if (depth === 0) return source.slice(start + 1, i + 1);
        }
      }
      throw new Error(`could not extract ${name}`);
    }

    function makeClassList() {
      const set = new Set();
      return {
        _set: set,
        add(c) { set.add(c); },
        remove(c) { set.delete(c); },
        toggle(c, on) {
          const want = on === undefined ? !set.has(c) : Boolean(on);
          if (want) set.add(c); else set.delete(c);
          return want;
        },
        contains(c) { return set.has(c); },
      };
    }

    function makeEl() {
      return {
        style: {},
        classList: makeClassList(),
        dataset: {},
        _attrs: {},
        textContent: '',
        title: '',
        setAttribute(name, value) { this._attrs[name] = String(value); },
        getAttribute(name) {
          return Object.prototype.hasOwnProperty.call(this._attrs, name)
            ? this._attrs[name]
            : null;
        },
        hasAttribute(name) {
          return Object.prototype.hasOwnProperty.call(this._attrs, name);
        },
        removeAttribute(name) { delete this._attrs[name]; },
        querySelector() { return null; },
        querySelectorAll() { return []; },
      };
    }

    // Build the three metric rows the production markup declares.
    function makeRow(name) {
      const row = makeEl();
      const label = makeEl();
      const bar = makeEl();
      const fill = makeEl();
      row._children = {label, bar, fill};
      row.querySelector = (selector) => {
        if (selector === '[data-system-health-value]') return label;
        if (selector === '.system-health-bar') return bar;
        if (selector === '.system-health-bar-fill') return fill;
        return null;
      };
      row._name = name;
      return row;
    }

    function buildContext(rows, statusEl, panelEl) {
      const context = vm.createContext({
        console,
        Number,
        Math,
        String,
        Object,
        window: {},
        document: {
          querySelector(selector) {
            const m = /^\\[data-system-health-metric="([^"]+)"\\]$/.exec(selector);
            if (m) return rows[m[1]] || null;
            return null;
          },
          getElementById(id) {
            if (id === 'systemHealthStatus') return statusEl;
            if (id === 'systemHealthPanel') return panelEl;
            return null;
          },
        },
      });
      for (const name of [
        '_systemHealthPercent',
        '_formatSystemHealthPercent',
        '_formatSystemHealthBytes',
        '_updateSystemHealthMetric',
        'setSystemHealthUnavailable',
        'renderSystemHealth',
      ]) {
        vm.runInContext(extractFn(name), context, {filename: `ui.js:${name}`});
      }
      // The production code calls the global `$` helper.
      vm.runInContext(
        "const $=id=>document.getElementById(id);",
        context,
        {filename: 'ui.js:$'},
      );
      return context;
    }

    function snapshot(rows) {
      const out = {};
      for (const [name, row] of Object.entries(rows)) {
        const bar = row._children.bar;
        out[name] = {
          label: row._children.label.textContent,
          title: row._children.label.title,
          barAttrs: {...bar._attrs},
          fillWidth: row._children.fill.style.width,
          classes: [...row.classList._set],
        };
      }
      return out;
    }

    const scenario = process.argv[3] || 'partial';
    const rows = {cpu: makeRow('cpu'), memory: makeRow('memory'), disk: makeRow('disk')};
    const statusEl = makeEl();
    const panelEl = makeEl();
    const context = buildContext(rows, statusEl, panelEl);

    if (scenario === 'partial') {
      // API answered, but the disk metric could not be measured.
      context.renderSystemHealth({
        status: 'partial',
        available: true,
        cpu: {percent: 12.5},
        memory: {percent: 40},
        disk: null,
      });
    } else if (scenario === 'unavailable') {
      context.setSystemHealthUnavailable('Unavailable');
    } else if (scenario === 'zero') {
      // A genuine zero reading must stay 0%.
      context.renderSystemHealth({
        status: 'ok',
        available: true,
        cpu: {percent: 0},
        memory: {percent: 12.5},
        disk: {percent: 40},
      });
    } else if (scenario === 'null-percent') {
      // The metric object exists but carries no percentage.
      context.renderSystemHealth({
        status: 'partial',
        available: true,
        cpu: {percent: null},
        memory: {percent: 12.5},
        disk: {percent: 40},
      });
    } else if (scenario === 'empty-percent') {
      context.renderSystemHealth({
        status: 'partial',
        available: true,
        cpu: {percent: ''},
        memory: {percent: 12.5},
        disk: {percent: 40},
      });
    } else if (scenario === 'ram-bytes') {
      // A measurable RAM row with byte accounting: the title must keep the
      // human-readable byte breakdown (bytes win over the percentage).
      context.renderSystemHealth({
        status: 'ok',
        available: true,
        cpu: {percent: 12.5},
        memory: {percent: 40, used_bytes: 536870912, total_bytes: 1073741824},
        disk: {percent: 40},
      });
    } else if (scenario === 'recovery') {
      // Reuse the same rows across a measured -> unavailable -> real-zero
      // sequence so stale ARIA attributes cannot survive a state transition.
      const transitions = [];
      context.renderSystemHealth({
        status: 'ok', available: true,
        cpu: {percent: 12.5}, memory: {percent: 40}, disk: {percent: 40},
      });
      transitions.push({stage: 'measured', rows: snapshot(rows)});
      context.renderSystemHealth({
        status: 'partial', available: true,
        cpu: null, memory: {percent: 40}, disk: {percent: 40},
      });
      transitions.push({stage: 'unavailable', rows: snapshot(rows)});
      context.renderSystemHealth({
        status: 'ok', available: true,
        cpu: {percent: 0}, memory: {percent: 40}, disk: {percent: 40},
      });
      transitions.push({stage: 'zero', rows: snapshot(rows)});
      console.log(JSON.stringify({scenario, transitions}));
      process.exit(0);
    } else if (scenario === 'percent-fn') {
      // Direct unit check of the parsing helper.
      const results = {};
      const inputs = [
        ['null', null],
        ['undefined', undefined],
        ['empty', {}],
        ['percent-null', {percent: null}],
        ['percent-undefined', {percent: undefined}],
        ['percent-empty-string', {percent: ''}],
        ['percent-zero', {percent: 0}],
        ['percent-zero-float', {percent: 0.0}],
        ['percent-number', {percent: 42.35}],
      ];
      for (const [label, value] of inputs) {
        const raw = context._systemHealthPercent(value);
        results[label] = raw === null ? null : raw;
      }
      console.log(JSON.stringify({percentFn: results}));
      process.exit(0);
    } else {
      throw new Error(`unknown scenario: ${scenario}`);
    }

    console.log(JSON.stringify({
      scenario,
      status: statusEl.textContent,
      panelClasses: [...panelEl.classList._set],
      rows: snapshot(rows),
    }));
    """
)


def _run_driver(scenario: str) -> dict:
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".cjs", encoding="utf-8", delete=False) as f:
        f.write(_DRIVER)
        driver = f.name
    try:
        result = subprocess.run(
            [NODE, driver, str(UI_PATH), scenario],
            cwd=str(ROOT),
            text=True,
            capture_output=True,
            timeout=30.0,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"node harness failed: {result.stderr or result.stdout}")
        return json.loads(result.stdout.strip())
    finally:
        pathlib.Path(driver).unlink(missing_ok=True)


@requires_node
def test_system_health_percent_helper_distinguishes_unavailable_from_real_zero():
    """`_systemHealthPercent` must return null for anything unmeasurable.

    The historic bug: `Number(null)` is `0`, so a missing metric was reported
    as a genuine zero. A real `{percent: 0}` must still be `0`.
    """
    data = _run_driver("percent-fn")
    results = data["percentFn"]

    for label in (
        "null",
        "undefined",
        "empty",
        "percent-null",
        "percent-undefined",
        "percent-empty-string",
    ):
        assert results[label] is None, f"{label} must be unavailable (null), got {results[label]!r}"

    assert results["percent-zero"] == 0, "a genuine zero must stay 0"
    assert results["percent-zero-float"] == 0, "a genuine zero float must stay 0"
    assert results["percent-number"] == 42.4, "a real percentage must survive rounding"


@requires_node
def test_system_health_partial_badge_renders_unavailable_disk_as_em_dash():
    """`disk: null` under a "Partial" badge must read "—", not "0%".

    CPU and RAM keep their real readings, so the fix cannot be a blanket
    "everything is unavailable" change.
    """
    data = _run_driver("partial")

    assert data["status"] == "Partial"
    disk = data["rows"]["disk"]
    assert disk["label"] == "—", f"unavailable disk must read the em dash, got {disk['label']!r}"
    assert "is-unavailable" in disk["classes"], (
        "the unavailable metric row must carry the is-unavailable class, "
        f"got {disk['classes']}"
    )
    assert "aria-valuenow" not in disk["barAttrs"], (
        "an unavailable metric must not report a numeric aria-valuenow, "
        f"got {disk['barAttrs']}"
    )
    assert disk["barAttrs"].get("aria-valuetext") == "Unavailable"
    assert disk["fillWidth"] in ("", "0%") or disk["fillWidth"].endswith("0%"), (
        f"the unavailable fill must not look like a measured value, got {disk['fillWidth']!r}"
    )

    cpu = data["rows"]["cpu"]
    assert cpu["label"] == "12.5%", f"a measurable CPU must keep its percentage, got {cpu['label']!r}"
    assert cpu["barAttrs"].get("aria-valuenow") == "12.5"
    assert "is-unavailable" not in cpu["classes"]

    memory = data["rows"]["memory"]
    assert memory["label"] == "40%", f"a measurable RAM must keep its percentage, got {memory['label']!r}"
    assert memory["barAttrs"].get("aria-valuenow") == "40"
    assert "is-unavailable" not in memory["classes"]


@requires_node
def test_system_health_all_unavailable_renders_every_metric_as_em_dash():
    """The whole snapshot failing must not announce three zero readings."""
    data = _run_driver("unavailable")

    assert data["status"] == "Unavailable"
    for name in ("cpu", "memory", "disk"):
        row = data["rows"][name]
        assert row["label"] == "—", f"{name} must read the em dash, got {row['label']!r}"
        assert "is-unavailable" in row["classes"], f"{name} row must be marked unavailable"
        assert "aria-valuenow" not in row["barAttrs"], (
            f"{name} must not report a numeric aria-valuenow when unavailable, "
            f"got {row['barAttrs']}"
        )


@requires_node
def test_system_health_real_zero_percent_still_reads_zero_percent():
    """A genuine `{percent: 0}` must keep reading 0% and keep its aria value."""
    data = _run_driver("zero")

    cpu = data["rows"]["cpu"]
    assert cpu["label"] == "0%", f"a real zero must read 0%, got {cpu['label']!r}"
    assert cpu["barAttrs"].get("aria-valuenow") == "0", (
        f"a real zero must keep aria-valuenow=0, got {cpu['barAttrs']}"
    )
    assert "is-unavailable" not in cpu["classes"], "a real zero is not an unavailable metric"
    assert cpu["fillWidth"] == "0%"


@requires_node
def test_system_health_metric_recovers_through_unavailable_to_real_zero():
    """The same DOM row must not retain stale state across recovery transitions."""
    data = _run_driver("recovery")
    measured, unavailable, zero = data["transitions"]

    cpu = measured["rows"]["cpu"]
    assert cpu["label"] == "12.5%"
    assert cpu["title"] == "12.5%"
    assert "is-unavailable" not in cpu["classes"]
    assert cpu["fillWidth"] == "12.5%"
    assert cpu["barAttrs"].get("aria-valuenow") == "12.5"
    assert "aria-valuetext" not in cpu["barAttrs"]

    cpu = unavailable["rows"]["cpu"]
    assert cpu["label"] == "—"
    assert cpu["title"] == "Not measured"
    assert "is-unavailable" in cpu["classes"]
    assert cpu["fillWidth"] in ("", "0%")
    assert "aria-valuenow" not in cpu["barAttrs"]
    assert cpu["barAttrs"].get("aria-valuetext") == "Unavailable"

    cpu = zero["rows"]["cpu"]
    assert cpu["label"] == "0%"
    assert cpu["title"] == "0%"
    assert "is-unavailable" not in cpu["classes"]
    assert cpu["fillWidth"] == "0%"
    assert cpu["barAttrs"].get("aria-valuenow") == "0"
    assert "aria-valuetext" not in cpu["barAttrs"]


@requires_node
@pytest.mark.parametrize("scenario", ["null-percent", "empty-percent"])
def test_system_health_metric_without_a_percentage_is_unavailable(scenario):
    """`{percent: null}` and `{percent: ''}` are unmeasurable too."""
    data = _run_driver(scenario)

    cpu = data["rows"]["cpu"]
    assert cpu["label"] == "—", f"{scenario} must read the em dash, got {cpu['label']!r}"
    assert "is-unavailable" in cpu["classes"]
    assert "aria-valuenow" not in cpu["barAttrs"]
    assert cpu["fillWidth"] in ("", "0%")


def test_system_health_unavailable_state_is_expressed_in_source():
    """The production source must carry the unavailable affordances.

    A behavioural test alone can pass with a throwaway implementation, so the
    markup/style contract is pinned as well.
    """
    ui_js = UI_PATH.read_text(encoding="utf-8")
    style_css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")

    assert "is-unavailable" in ui_js, (
        "ui.js must mark an unmeasurable metric row with the is-unavailable class"
    )
    assert "aria-valuetext" in ui_js, (
        "ui.js must announce an unmeasurable metric with aria-valuetext, not a numeric aria-valuenow"
    )
    assert "removeAttribute('aria-valuenow')" in ui_js or 'removeAttribute("aria-valuenow")' in ui_js, (
        "ui.js must drop the numeric aria-valuenow when the metric is unavailable"
    )
    assert ".system-health-metric.is-unavailable" in style_css, (
        "style.css must mute the unavailable metric row"
    )


@requires_node
def test_system_health_unavailable_row_tooltip_explains_the_em_dash():
    """Hovering an unavailable metric must say why, not echo the "—" glyph.

    #9417 review note: the muted row got its own look, but its `title` stayed
    "—", so a hover gave no reason. The tooltip has to explain the placeholder
    while the visible label keeps reading "—".
    """
    partial = _run_driver("partial")
    disk = partial["rows"]["disk"]

    assert disk["label"] == "—", f"the visible placeholder must stay the em dash, got {disk['label']!r}"
    assert disk["title"] == "Not measured", (
        "an unavailable row must explain itself on hover, "
        f"got {disk['title']!r}"
    )
    assert disk["title"] != disk["label"], "the tooltip must not be the bare em dash"

    unavailable = _run_driver("unavailable")
    for name in ("cpu", "memory", "disk"):
        row = unavailable["rows"][name]
        assert row["label"] == "—", f"{name} must still read the em dash, got {row['label']!r}"
        assert row["title"] == "Not measured", (
            f"{name} must explain the unavailable state on hover, got {row['title']!r}"
        )


@requires_node
def test_system_health_available_row_tooltip_is_unchanged():
    """Measurable rows must keep the exact tooltip they had before #9417.

    Percentage-only rows show the percentage; rows with byte accounting show
    the used/total byte breakdown.
    """
    partial = _run_driver("partial")
    assert partial["rows"]["cpu"]["title"] == "12.5%", (
        f"measurable CPU tooltip must stay its percentage, got {partial['rows']['cpu']['title']!r}"
    )
    assert partial["rows"]["memory"]["title"] == "40%", (
        f"measurable RAM tooltip must stay its percentage, got {partial['rows']['memory']['title']!r}"
    )

    zero = _run_driver("zero")
    assert zero["rows"]["cpu"]["title"] == "0%", (
        f"a genuine zero tooltip must stay 0%, got {zero['rows']['cpu']['title']!r}"
    )

    ram_bytes = _run_driver("ram-bytes")
    assert ram_bytes["rows"]["memory"]["title"] == "512 MB / 1.0 GB", (
        "a measurable row with byte accounting must keep the used/total tooltip, "
        f"got {ram_bytes['rows']['memory']['title']!r}"
    )
