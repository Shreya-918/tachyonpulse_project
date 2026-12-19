"""Render a self-contained static HTML flamegraph report (T1.7).

The output is one offline file: vendored ``d3`` and ``d3-flame-graph`` are inlined,
the C3 tree is embedded as JSON, and no network request is required to view it.
Assets live in ``pulse/engine/vendor`` and are unmodified copies from the Python 3.15
standard library's ``profiling.sampling`` package (see ``docs/third-party.md``).

Layer: ``pulse.engine`` (C0). Consumes C3 trees, never imports ``pulse.agent``.
"""
from __future__ import annotations

import html
import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

from pulse.engine.tree import TreeNode

_VENDOR_DIR = Path(__file__).resolve().parent / "vendor"
_DEFAULT_TITLE = "TachyonPulse Flamegraph"


@lru_cache(maxsize=1)
def _assets() -> tuple[str, str, str]:
    """Read the vendored assets once per process."""
    d3_js = (_VENDOR_DIR / "d3.min.js").read_text(encoding="utf-8")
    fg_js = (_VENDOR_DIR / "d3-flamegraph.min.js").read_text(encoding="utf-8")
    fg_css = (_VENDOR_DIR / "d3-flamegraph.css").read_text(encoding="utf-8")
    return d3_js, fg_js, fg_css


def _validate_tree(node: object, path: str = "root") -> None:
    if not isinstance(node, Mapping):
        raise TypeError(f"{path}: expected an object")
    name = node.get("name")
    if not isinstance(name, str):
        raise TypeError(f"{path}: 'name' must be a string")
    if not name:
        raise ValueError(f"{path}: 'name' must not be empty")
    value = node.get("value")
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{path}: 'value' must be an integer")
    if value < 0:
        raise ValueError(f"{path}: 'value' must be non-negative")
    children = node.get("children")
    if not isinstance(children, list):
        raise TypeError(f"{path}: 'children' must be a list")
    for index, child in enumerate(children):
        _validate_tree(child, f"{path}.children[{index}]")


def _json_for_script(value: object) -> str:
    """Serialize compact JSON that is safe to place inside a ``<script>`` tag."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (
        text.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _format_rate(rate_hz: float) -> str:
    if isinstance(rate_hz, float) and rate_hz.is_integer():
        rate_hz = int(rate_hz)
    return f"{rate_hz} Hz"


def _meta_html(
    tree: Mapping[str, object],
    *,
    session_id: str | None,
    pid: int | None,
    rate_hz: float | None,
    captured_at: str | None,
) -> str:
    items: list[tuple[str, str]] = []
    if pid is not None:
        items.append(("PID", str(pid)))
    if rate_hz is not None:
        items.append(("Rate", _format_rate(rate_hz)))
    if captured_at is not None:
        items.append(("Captured", str(captured_at)))
    if session_id is not None:
        items.append(("Session", str(session_id)))
    items.append(("Samples", f"{tree['value']:,}"))
    return "".join(
        f'<span class="chip"><span class="chip-label">{html.escape(label)}</span>'
        f'<span class="chip-value">{html.escape(value)}</span></span>'
        for label, value in items
    )


_REPORT_CSS = """
:root {
  color-scheme: light;
  --bg: #f1f5f9;
  --panel: #ffffff;
  --ink: #0f172a;
  --muted: #64748b;
  --line: #e2e8f0;
  --accent: #0f766e;
}
* { box-sizing: border-box; }
html, body { margin: 0; min-height: 100%; }
body {
  background: var(--bg);
  color: var(--ink);
  font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
  padding: 24px;
}
main, .report-header { max-width: 1600px; margin: 0 auto; }
.report-header {
  align-items: flex-start;
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 16px;
  display: flex;
  flex-wrap: wrap;
  gap: 16px 24px;
  justify-content: space-between;
  margin-bottom: 16px;
  padding: 20px 24px;
}
.eyebrow {
  color: var(--accent);
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.12em;
  margin: 0 0 4px;
  text-transform: uppercase;
}
h1 { font-size: 24px; line-height: 1.2; margin: 0; overflow-wrap: anywhere; }
.meta { display: flex; flex-wrap: wrap; gap: 8px; }
.chip {
  background: #f8fafc;
  border: 1px solid var(--line);
  border-radius: 999px;
  display: inline-flex;
  font-size: 12px;
  gap: 6px;
  padding: 5px 10px;
}
.chip-label { color: var(--muted); }
.chip-value { font-variant-numeric: tabular-nums; font-weight: 600; }
.toolbar {
  align-items: center;
  display: flex;
  justify-content: space-between;
  margin: 0 4px 8px;
}
.hint { color: var(--muted); font-size: 12px; }
button {
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 8px;
  color: var(--ink);
  cursor: pointer;
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  padding: 6px 12px;
}
button:hover { border-color: var(--accent); color: var(--accent); }
.chart-card {
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 16px;
  min-height: 320px;
  overflow: auto;
  padding: 16px;
}
#chart { min-height: 260px; width: 100%; }
.d3-flame-graph-label { font-family: inherit; font-size: 11px; line-height: 1.4; }
#chart g.frame[name="root"] .d3-flame-graph-label { display: none !important; }
.tip {
  background: #0f172a;
  border-radius: 8px;
  box-shadow: 0 10px 24px rgba(15, 23, 42, 0.25);
  color: #f8fafc;
  font-size: 12px;
  line-height: 1.45;
  max-width: 420px;
  padding: 8px 10px;
  pointer-events: none;
  position: absolute;
  z-index: 20;
}
.tip[hidden] { display: none; }
.tip-name { font-weight: 700; overflow-wrap: anywhere; }
.tip-detail { color: #cbd5e1; font-variant-numeric: tabular-nums; }
@media (max-width: 640px) {
  body { padding: 12px; }
  .report-header { padding: 16px; }
  h1 { font-size: 20px; }
}
"""

_APP_JS = """
const data = FLAMEGRAPH_DATA;
const chartEl = document.getElementById("chart");
const tipEl = document.getElementById("tip");

function percent(value, total) {
  return total > 0 ? ((100 * value) / total).toFixed(2) : "0.00";
}

const tooltip = function () {};
tooltip.show = function (d, element) {
  const name = document.createElement("div");
  name.className = "tip-name";
  name.textContent = d.data.name;
  const detail = document.createElement("div");
  detail.className = "tip-detail";
  detail.textContent =
    d.data.value.toLocaleString() + " samples (" + percent(d.data.value, data.value) + "%)";
  tipEl.replaceChildren(name, detail);
  tipEl.hidden = false;
  const rect = element && element.getBoundingClientRect ? element.getBoundingClientRect() : null;
  const event = window.event;
  let x = event && typeof event.pageX === "number"
    ? event.pageX
    : (rect ? rect.left + window.scrollX : 12);
  let y = event && typeof event.pageY === "number"
    ? event.pageY
    : (rect ? rect.bottom + window.scrollY : 12);
  x += 12;
  y += 12;
  const maxX = window.scrollX + document.documentElement.clientWidth - tipEl.offsetWidth - 8;
  const maxY = window.scrollY + document.documentElement.clientHeight - tipEl.offsetHeight - 8;
  tipEl.style.left = Math.max(8, Math.min(x, maxX)) + "px";
  tipEl.style.top = Math.max(8, Math.min(y, maxY)) + "px";
};
tooltip.hide = function () {
  tipEl.hidden = true;
};
tooltip.destroy = function () {
  tipEl.remove();
};

const chart = flamegraph()
  .width(Math.max(320, chartEl.clientWidth))
  .cellHeight(20)
  .transitionDuration(200)
  .minFrameSize(1)
  .selfValue(false)
  .tooltip(tooltip)
  .setColorMapper(function (d, defaultColor) {
    return d.depth === 0 ? "transparent" : defaultColor;
  });

function render() {
  chart.width(Math.max(320, chartEl.clientWidth));
  d3.select(chartEl).datum(data).call(chart);
}

document.getElementById("reset-zoom").addEventListener("click", function () {
  chart.resetZoom();
});

let resizeTimer = null;
window.addEventListener("resize", function () {
  window.clearTimeout(resizeTimer);
  resizeTimer = window.setTimeout(render, 100);
});

render();
"""


def render_static(
    tree: TreeNode,
    *,
    title: str = _DEFAULT_TITLE,
    session_id: str | None = None,
    pid: int | None = None,
    rate_hz: float | None = None,
    captured_at: str | None = None,
    output: str | Path | None = None,
) -> str:
    """Render a C3 tree to one self-contained HTML document.

    The HTML is returned as a string. If ``output`` is given (for example
    ``runs/<id>/report.html``), the file is also written as UTF-8 with parent
    directories created. ``pid``, ``rate_hz``, ``captured_at`` and ``session_id``
    become report metadata chips; the root sample count is always shown.
    """
    _validate_tree(tree)
    if tree.get("name") != "root":
        raise ValueError("tree root name must be 'root'")

    d3_js, fg_js, fg_css = _assets()
    data_json = _json_for_script(tree)
    safe_title = html.escape(title)
    meta_html = _meta_html(
        tree,
        session_id=session_id,
        pid=pid,
        rate_hz=rate_hz,
        captured_at=captured_at,
    )
    app_js = f"const FLAMEGRAPH_DATA = {data_json};\n{_APP_JS}"

    document = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="generator" content="TachyonPulse">
<title>{safe_title}</title>
<style>
{fg_css}
{_REPORT_CSS}
</style>
</head>
<body>
<header class="report-header">
  <div>
    <p class="eyebrow">TachyonPulse profile</p>
    <h1>{safe_title}</h1>
  </div>
  <div class="meta">{meta_html}</div>
</header>
<main>
  <div class="toolbar">
    <span class="hint">Click a frame to zoom &middot; hover for samples &middot; fully offline</span>
    <button id="reset-zoom" type="button">Reset zoom</button>
  </div>
  <section class="chart-card" aria-label="Flame graph">
    <div id="chart"></div>
  </section>
</main>
<div id="tip" class="tip" role="tooltip" hidden></div>
<script>
{d3_js}
</script>
<script>
{fg_js}
</script>
<script>
{app_js}
</script>
</body>
</html>
"""

    if output is not None:
        path = Path(output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(document, encoding="utf-8", newline="\n")
    return document
