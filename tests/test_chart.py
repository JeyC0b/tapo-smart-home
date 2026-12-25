"""The labels of the chart axes. js/chart.js runs in Node.js here, without a browser."""

import json
import math
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parent.parent / "tapo" / "static" / "js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is not installed")

# Just enough of a page for app.js and chart.js to start. `charts` holds the height of the plot and its series as
# [unit, lowest value, highest value]; printed are the axes that the component would draw.
PAGE = """
const { readFileSync } = require('node:fs');
const { runInThisContext } = require('node:vm');
const start = [], components = {};
globalThis.window = globalThis;
globalThis.document = {
  getElementById: id => (id === 'app-state' ? { textContent: '{"lang": "cs"}' } : null),
  addEventListener: (name, fn) => { if (name === 'alpine:init') start.push(fn); },
};
globalThis.Alpine = { data: (name, make) => { components[name] = make; }, directive() {}, store() {} };
for (const file of process.argv.slice(2)) runInThisContext(readFileSync(file, 'utf8'), { filename: file });
for (const fn of start) fn();
console.log(JSON.stringify(charts.map(({ height, series }) => {
  const chart = components.chartWidget(() => ({ id: 1, kind: 'chart', config: {} }));
  chart.width = 600;
  chart.height = height;
  chart.data = {
    from: 0, to: 864e5, now: 864e5, bucket: 300,
    series: series.map(([unit, lo, hi]) => ({ name: 'x', unit, points: [[1e6, lo, lo, lo], [2e6, hi, hi, hi]] })),
  };
  return chart.layout.axes.map(({ ticks, labels }) => ({ ticks, labels }));
})));
"""


def axes(*charts):
    """For every chart (height, *series) the list of its axes."""
    data = json.dumps([{"height": height, "series": series} for height, *series in charts])
    r = subprocess.run([NODE, "-", str(JS / "app.js"), str(JS / "chart.js")], input=f"const charts = {data};\n{PAGE}",
                       capture_output=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_steps_of_two_and_a_half():
    """The line at -2.5 was labelled -3, the one at 0.25 was 0.3."""
    [[left]] = axes((200, ("°C", -3.9, 10.1)))
    assert left["ticks"] == [-5, -2.5, 0, 2.5, 5, 7.5, 10, 12.5]
    assert left["labels"] == ["-5,0", "-2,5", "0,0", "2,5", "5,0", "7,5", "10,0", "12,5"]

    # Two units: every axis has decimals of its own, and names its unit at the top.
    [[left, right]] = axes((200, ("W", -10, 130), ("kWh", 0.08, 1.4)))
    assert left["labels"] == ["-25", "0", "25", "50", "75", "100", "125", "150 W"]
    assert right["labels"] == ["0,00", "0,25", "0,50", "0,75", "1,00", "1,25", "1,50 kWh"]


def test_every_label_says_where_its_line_is():
    spans = [size * 10.0**exp for exp in range(-5, 5) for size in (1, 1.3, 2.2, 3.1, 4.7, 7.9)]
    charts = [(height, ("", lo, lo + span)) for height in (80, 110, 140, 170, 200) for lo in (-3.9, 0, 0.061, 998) for span in spans]
    kinds = set()
    for chart, [axis] in zip(charts, axes(*charts), strict=True):
        ticks, labels = axis["ticks"], axis["labels"]
        step = ticks[1] - ticks[0]
        kinds.add(round(step / 10 ** math.floor(math.log10(step) + 1e-6), 3))
        assert [float(label.replace("\xa0", "").replace(",", ".")) for label in labels] == pytest.approx(ticks, abs=step / 1000), chart
        # … and has no decimals that say nothing.
        assert "," not in labels[0] or any(not label.endswith("0") for label in labels), chart
    assert kinds == {1, 2, 2.5, 5}
