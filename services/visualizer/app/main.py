from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from .config import settings
from common.snapshots import (
    SnapshotError,
    collect_dashboard_views,
    list_snapshots,
    load_snapshot,
    write_snapshot,
)
from .data import get_dashboard_data

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("visualizer.main")

app = FastAPI(title="Carbonshift Live Visualizer")


class SnapshotExportRequest(BaseModel):
    """Optional label and source for exporting the currently displayed data."""

    label: str | None = Field(default=None, max_length=100)
    source_snapshot_id: str | None = None


def _snapshot_profile_catalog(views: dict[str, Any]) -> list[dict[str, Any]]:
    snapshot_views = (views["all"], *views["by_profile"].values())
    profiles = []
    for field in ("profile_catalog", "active_profiles"):
        for view in snapshot_views:
            candidate_profiles = view.get(field)
            if isinstance(candidate_profiles, list) and candidate_profiles:
                profiles = candidate_profiles
                break
        if profiles:
            break

    if not profiles:
        for profile_id, view in views["by_profile"].items():
            indicators = view.get("indicators")
            selected_profile = (
                indicators.get("selected_profile")
                if isinstance(indicators, dict)
                else None
            )
            profile = dict(selected_profile) if isinstance(selected_profile, dict) else {}
            if not profile.get("profile_id"):
                profile["profile_id"] = profile_id
            profiles.append(profile)

    visible_profiles = []
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        profile_id = profile.get("profile_id")
        profile_view = views["by_profile"].get(profile_id)
        indicators = profile_view.get("indicators") if isinstance(profile_view, dict) else None
        request_count = indicators.get("total_requests") if isinstance(indicators, dict) else None
        if isinstance(request_count, (int, float)) and request_count <= 0:
            continue
        visible_profiles.append(profile)
    return visible_profiles


def _merge_snapshot_actual_error_means(
    view: dict[str, Any],
    summary: dict[str, Any],
    selected_profile_id: str | None,
) -> dict[str, Any]:
    """Restore measured per-flavour error means from the paired client summary.

    Older dashboard snapshots predate ``indicators.by_flavour.actual_error_pct_avg``.
    Their paired summary sidecar retained actual-error means by task/flavour, so
    use those aggregates when serving a saved snapshot without rewriting it.
    """
    indicators = view.get("indicators")
    by_flavour = indicators.get("by_flavour") if isinstance(indicators, dict) else None
    clients = summary.get("clients")
    if not isinstance(by_flavour, dict) or not isinstance(clients, list):
        return view

    profile = next(
        (
            item
            for item in view.get("profile_catalog", [])
            if isinstance(item, dict) and item.get("profile_id") == selected_profile_id
        ),
        None,
    ) if selected_profile_id else None
    selected_task = profile.get("task_kind") if isinstance(profile, dict) else None
    canonical_names = {
        name.casefold(): name for name in by_flavour if isinstance(name, str)
    }
    totals: dict[str, list[float]] = {}

    for client in clients:
        if not isinstance(client, dict):
            continue
        task = client.get("task")
        client_summary = client.get("summary")
        if not isinstance(client_summary, dict):
            continue
        if selected_task is not None and task != selected_task:
            continue

        scheduler = client_summary.get("scheduler")
        active_profiles = scheduler.get("profiles") if isinstance(scheduler, dict) else None
        if selected_profile_id is not None and isinstance(active_profiles, dict):
            if active_profiles:
                if (
                    selected_profile_id not in active_profiles
                    or len(active_profiles) != 1
                ):
                    continue

        groups = client_summary.get("by_task_flavour")
        if not isinstance(groups, dict):
            continue
        for task_flavour, metrics in groups.items():
            if not isinstance(task_flavour, str) or not isinstance(metrics, dict):
                continue
            parts = task_flavour.split("/", 1)
            if len(parts) != 2 or (task is not None and parts[0] != task):
                continue
            name = canonical_names.get(parts[1].casefold())
            if name is None:
                continue
            actual_error = metrics.get("actual_error_pct_avg")
            if (
                isinstance(actual_error, bool)
                or not isinstance(actual_error, (int, float))
            ):
                continue
            count = metrics.get("actual_error_count")
            if count is None:
                count = metrics.get("completed", 0)
            if (
                isinstance(count, bool)
                or not isinstance(count, (int, float))
                or count <= 0
            ):
                continue
            aggregate = totals.setdefault(name, [0.0, 0.0])
            aggregate[0] += float(actual_error) * count
            aggregate[1] += count

    if not totals:
        return view
    updated_by_flavour = {
        name: (
            {
                **metrics,
                "actual_error_pct_avg": totals[name][0] / totals[name][1],
            }
            if (
                name in totals
                and isinstance(metrics, dict)
                and metrics.get("actual_error_pct_avg") is None
            )
            else metrics
        )
        for name, metrics in by_flavour.items()
    }
    return {
        **view,
        "indicators": {
            **indicators,
            "by_flavour": updated_by_flavour,
        },
    }


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/data")
def api_data(
    qos_profile_id: str | None = Query(default=None),
    snapshot_id: str | None = Query(default=None),
) -> JSONResponse:
    if snapshot_id is not None:
        try:
            snapshot, summary = load_snapshot(settings.snapshots_dir, snapshot_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Snapshot not found") from exc
        views = snapshot["views"]
        if qos_profile_id is None:
            data = views["all"]
        else:
            data = views["by_profile"].get(qos_profile_id)
            if data is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"QoS profile {qos_profile_id!r} is not available in this snapshot",
                )
        data = {
            **data,
            "profile_catalog": _snapshot_profile_catalog(views),
        }
        data = _merge_snapshot_actual_error_means(
            data,
            summary,
            qos_profile_id,
        )
        return JSONResponse(data)

    data = get_dashboard_data(qos_profile_id=qos_profile_id)
    return JSONResponse(data)


@app.get("/api/snapshots")
def api_snapshots() -> JSONResponse:
    return JSONResponse(list_snapshots(settings.snapshots_dir))


@app.get("/api/snapshots/{snapshot_id}/summary")
def api_snapshot_summary(snapshot_id: str) -> JSONResponse:
    try:
        _, summary = load_snapshot(settings.snapshots_dir, snapshot_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Snapshot not found") from exc
    return JSONResponse(summary)


@app.post("/api/snapshots")
def api_export_snapshot(request: SnapshotExportRequest) -> JSONResponse:
    clients: list[dict[str, Any]] = []
    source_snapshot_id = request.source_snapshot_id
    if source_snapshot_id is not None:
        try:
            source_snapshot, source_summary = load_snapshot(
                settings.snapshots_dir,
                source_snapshot_id,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Source snapshot not found") from exc
        views = source_snapshot["views"]
        clients = source_summary["clients"]
        source = "visualizer-copy"
    else:
        views = collect_dashboard_views(get_dashboard_data)
        source = "visualizer-live"

    try:
        record = write_snapshot(
            snapshots_dir=settings.snapshots_dir,
            views=views,
            clients=clients,
            label=request.label,
            source=source,
            source_snapshot_id=source_snapshot_id,
        )
    except SnapshotError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(record, status_code=201)


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return HTML_TEMPLATE


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Carbonshift Visualizer</title>
  <!-- Plotly.js -->
  <script src="https://cdn.plot.ly/plotly-2.35.2.min.js"></script>
  <style>
    :root {
      color-scheme: dark;
      --bg-color: #0f172a;
      --card-bg: #1e293b;
      --card-border: #334155;
      --text-main: #f8fafc;
      --text-muted: #94a3b8;
      --accent-blue: #38bdf8;
      --accent-green: #4ade80;
      --accent-orange: #fb923c;
      --accent-red: #f87171;
      --fast-color: #2E7D32;
      --balanced-color: #C0A924;
      --accurate-color: #8D4516;
      --button-hover-bg: #334155;
      --button-hover-border: #475569;
      --plot-grid-color: #334155;
      --plot-zero-line-color: #475569;
      --plot-annotation-color: #94a3b8;
      --plot-hover-bg: #1e293b;
      --plot-slider-bg: #1e293b;
      --plot-slider-border: #334155;
      --plot-height: 420px;
    }
    :root[data-theme="light"] {
      color-scheme: light;
      --bg-color: #f1f5f9;
      --card-bg: #ffffff;
      --card-border: #cbd5e1;
      --text-main: #0f172a;
      --text-muted: #475569;
      --accent-blue: #0284c7;
      --accent-green: #16a34a;
      --accent-orange: #ea580c;
      --accent-red: #dc2626;
      --button-hover-bg: #e2e8f0;
      --button-hover-border: #94a3b8;
      --plot-grid-color: #e2e8f0;
      --plot-zero-line-color: #94a3b8;
      --plot-annotation-color: #64748b;
      --plot-hover-bg: #ffffff;
      --plot-slider-bg: #f1f5f9;
      --plot-slider-border: #cbd5e1;
    }
    * {
      box-sizing: border-box;
      margin: 0;
      padding: 0;
    }
    body {
      background-color: var(--bg-color);
      color: var(--text-main);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      padding: 20px 24px 60px 24px;
      line-height: 1.5;
    }
    header {
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      align-items: stretch;
      margin-bottom: 24px;
      padding-bottom: 16px;
      border-bottom: 1px solid var(--card-border);
      gap: 16px;
    }
    .header-title {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    h1 {
      font-size: 1.6rem;
      font-weight: 700;
      letter-spacing: -0.5px;
    }
    .badge {
      background-color: rgba(56, 189, 248, 0.15);
      color: var(--accent-blue);
      border: 1px solid rgba(56, 189, 248, 0.3);
      padding: 4px 10px;
      border-radius: 9999px;
      font-size: 0.8rem;
      font-weight: 600;
    }
    .controls {
      display: flex;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
      width: 100%;
    }
    #snapshot-status {
      width: 100%;
      text-align: left;
      font-size: 0.8rem;
      color: var(--text-muted);
    }
    #snapshot-status:empty {
      display: none;
    }
    .btn {
      background-color: var(--card-bg);
      color: var(--text-main);
      border: 1px solid var(--card-border);
      padding: 6px 14px;
      border-radius: 6px;
      font-size: 0.85rem;
      font-weight: 500;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .btn:hover {
      background-color: var(--button-hover-bg);
      border-color: var(--button-hover-border);
    }
    .btn.active {
      background-color: var(--accent-blue);
      color: #0f172a;
      border-color: var(--accent-blue);
      font-weight: 600;
    }
    .btn-toggle {
      background-color: rgba(74, 222, 128, 0.15);
      color: var(--accent-green);
      border-color: rgba(74, 222, 128, 0.3);
    }
    .btn-toggle.paused {
      background-color: rgba(248, 113, 113, 0.15);
      color: var(--accent-red);
      border-color: rgba(248, 113, 113, 0.3);
    }
    select, input[type="text"] {
      background-color: var(--card-bg);
      color: var(--text-main);
      border: 1px solid var(--card-border);
      padding: 6px 10px;
      border-radius: 6px;
      font-size: 0.85rem;
      cursor: pointer;
    }
    input[type="text"] {
      width: 140px;
      cursor: text;
    }

    /* KPI Cards Grid */
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 16px;
      margin-bottom: 24px;
    }
    .card {
      background-color: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 10px;
      padding: 16px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.2);
    }
    .card-label {
      font-size: 0.8rem;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      color: var(--text-muted);
      margin-bottom: 8px;
    }
    .card-value {
      font-size: 1.5rem;
      font-weight: 700;
      margin-bottom: 4px;
    }
    .card-value.saving-value {
      font-size: 2rem;
    }
    .card-subtext {
      font-size: 0.8rem;
      color: var(--text-muted);
    }
    .saving-positive {
      color: var(--accent-green);
    }
    .saving-negative {
      color: var(--accent-red);
    }

    /* Charts Section */
    .chart-container {
      background-color: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 10px;
      padding: 18px;
      margin-bottom: 24px;
      box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.2);
    }
    .chart-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 12px;
    }
    .chart-title {
      font-size: 1.1rem;
      font-weight: 600;
    }
    .chart-desc {
      font-size: 0.8rem;
      color: var(--text-muted);
    }
    .chart-current-metrics {
      display: flex;
      gap: 16px;
      flex-wrap: wrap;
      font-size: 0.8rem;
      color: var(--text-muted);
    }
    .chart-current-metrics strong {
      color: var(--text-main);
    }
    .plot-wrapper {
      width: 100%;
      height: var(--plot-height);
      min-height: var(--plot-height);
      overflow-x: auto;
    }
    .assignment-plot-wrapper {
      --plot-height: 630px;
    }
    .ci-strip-caption {
      margin: 0 100px 4px 50px;
      color: var(--text-muted);
      font-size: 0.72rem;
    }

    /* Tables & Breakdown Grid */
    .breakdown-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
      gap: 16px;
      margin-bottom: 24px;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 0.85rem;
      margin-top: 8px;
    }
    th, td {
      padding: 8px 12px;
      text-align: left;
      border-bottom: 1px solid var(--card-border);
    }
    th {
      color: var(--text-muted);
      font-weight: 600;
    }
    .flavour-dot {
      display: inline-block;
      width: 10px;
      height: 10px;
      border-radius: 50%;
      margin-right: 6px;
    }
  </style>
</head>
<body>

  <header>
    <div class="header-title">
      <h1>Carbonshift Scheduler Monitor</h1>
      <span class="badge" id="live-badge">● Live Polling</span>
    </div>

    <div class="controls">
      <label for="source-select" style="font-size:0.85rem; color:var(--text-muted);">Data:</label>
      <select id="source-select" onchange="setDataSource(this.value)">
        <option value="live">Live data</option>
        <option value="snapshot">Choose snapshot</option>
      </select>
      <select id="snapshot-select" aria-label="Saved snapshot" onchange="selectSnapshot(this.value)" disabled>
        <option value="">No snapshots available</option>
      </select>

      <label for="profile-select" style="font-size:0.85rem; color:var(--text-muted);">QoS profile:</label>
      <select id="profile-select" onchange="selectProfile(this.value)"></select>

      <input id="snapshot-label" type="text" maxlength="100" placeholder="Snapshot name" aria-label="Snapshot name">
      <button id="export-snapshot-btn" class="btn" onclick="exportSnapshot()">Export snapshot</button>
      <a id="summary-download-btn" class="btn" hidden>Download summary</a>

      <span style="font-size:0.85rem; color:var(--text-muted);">Slots:</span>
      <button class="btn time-filter" data-range="24" onclick="setTimeRange(24)">Last 24</button>
      <button class="btn time-filter" data-range="48" onclick="setTimeRange(48)">Last 48</button>
      <button class="btn time-filter" data-range="72" onclick="setTimeRange(72)">Last 72</button>
      <button class="btn time-filter active" data-range="all" onclick="setTimeRange('all')">All</button>

      <span style="font-size:0.85rem; color:var(--text-muted); margin-left: 8px;">Bin:</span>
      <select id="resample-select" onchange="updateResampling()">
        <option value="1">1 Slot (Raw)</option>
        <option value="2">2 Slots</option>
        <option value="4">4 Slots</option>
      </select>

      <button id="toggle-refresh-btn" class="btn btn-toggle" onclick="toggleAutoRefresh()">Pause</button>
      <button id="theme-toggle-btn" class="btn" onclick="toggleTheme()">Use light theme</button>
      <button class="btn" onclick="fetchData()">⟳ Refresh</button>
    </div>
    <span id="snapshot-status" role="status"></span>
  </header>

  <!-- Key Metrics Row -->
  <section class="kpi-grid">
    <div class="card">
      <div class="card-label">Current Time Slot</div>
      <div class="card-value" id="kpi-current-slot">-</div>
      <div class="card-subtext" id="kpi-global-slot">Global: -</div>
    </div>
    <div class="card">
      <div class="card-label">Assigned Requests</div>
      <div class="card-value" id="kpi-assigned-count">0</div>
      <div class="card-subtext" id="kpi-assigned-breakdown">0 pending</div>
    </div>
    <div class="card">
      <div class="card-label">Actual Carbon vs Baseline</div>
      <div class="card-value saving-value" id="kpi-actual-saving">-</div>
      <div class="card-subtext">Carbon saving percentage compared to baseline</div>
    </div>
    <div class="card">
      <div class="card-label">Avg per-request Exec Time</div>
      <div class="card-value" id="kpi-avg-exec-time">-</div>
      <div class="card-subtext" id="kpi-baseline-exec-time">Baseline: -</div>
    </div>
  </section>

  <!-- Plot 1: Stacked Assignment Plot -->
  <section class="chart-container">
    <div class="chart-header">
      <div>
        <div class="chart-title">Assignment Timeline</div>
        <div class="chart-desc">Selected-profile assignments, with capacity tiers and carbon intensity shown separately.</div>
      </div>
    </div>
    <div class="ci-strip-caption">Carbon intensity by slot · g (future slots use forecast)</div>
    <div id="assignment-plot" class="plot-wrapper assignment-plot-wrapper"></div>
  </section>

  <!-- Plot 2: Average Error Over Slots -->
  <section class="chart-container">
    <div class="chart-header">
      <div>
        <div class="chart-title">Error Tracking by Slot</div>
        <div class="chart-desc">Bars show scheduled-slot contributions. Error lines snapshot the latest state in each slot; later assignments and execution results do not rewrite earlier points. The window line applies the configured future, past, and decayed-past ranges.</div>
      </div>
      <div class="chart-current-metrics">
        <span id="plot-error-avg-label">Current all-profile cumulative error: <strong id="plot-global-error-avg">-</strong></span>
        <span>Current window error avg: <strong id="plot-window-error-avg">-</strong></span>
      </div>
    </div>
    <div id="error-plot" class="plot-wrapper"></div>
  </section>

  <!-- Plot 3: Input Requests & Carbon Forecast Wave -->
  <section class="chart-container">
    <div class="chart-header">
      <div>
        <div class="chart-title">Input Load & Carbon Intensity Wave</div>
        <div class="chart-desc">Arrived requests by arrival slot vs forecasted and observed carbon intensity</div>
      </div>
    </div>
    <div id="input-plot" class="plot-wrapper"></div>
  </section>

  <!-- Detailed Breakdowns -->
  <section class="breakdown-grid">
    <div class="card">
      <div class="card-label">Quality of Service details</div>
      <table>
        <thead>
          <tr>
            <th>Flavour</th>
            <th>Count</th>
            <th>Avg Time</th>
            <th>Baseline Time</th>
            <th>Duration<br><small>estimated / actual mean</small></th>
            <th>Error<br><small>estimated / actual mean</small></th>
          </tr>
        </thead>
        <tbody id="flavour-table-body">
          <tr><td colspan="6" style="text-align:center;">Loading...</td></tr>
        </tbody>
      </table>
      <table>
        <tbody>
          <tr><td>Selected QoS Profile</td><td id="info-profile">All profiles</td></tr>
          <tr><td>Error Semantics</td><td id="info-error-semantics">-</td></tr>
          <tr><td>Error Window (past/future/decay)</td><td id="info-error-window">-</td></tr>
          <tr><td>Profile / All-profile Error Avg</td><td id="info-global-error">-</td></tr>
          <tr><td>Selected Profile Threshold</td><td id="info-error-threshold">Not applicable</td></tr>
        </tbody>
      </table>
    </div>
    <div class="card">
      <div class="card-label">Scheduler and Horizon details</div>
      <table>
        <tbody>
          <tr><td>Forecasted Pending Cost</td><td id="info-pending-cost">-</td></tr>
          <tr><td>Completed Requests</td><td id="info-completed-reqs">-</td></tr>
          <tr><td>In-progress Requests</td><td id="info-dispatched-reqs">-</td></tr>
          <tr><td>Failed Requests</td><td id="info-failed-reqs">-</td></tr>
          <tr><td>Pending Requests</td><td id="info-pending-reqs">-</td></tr>
          <tr><td>Actual Carbon Cost</td><td id="info-actual-carbon-cost">-</td></tr>
          <tr><td>Baseline Carbon Cost</td><td id="info-baseline-carbon-cost">-</td></tr>
        </tbody>
      </table>
    </div>
  </section>

  <script>
    let rawData = null;
    let selectedRange = 'all';
    let selectedProfileId = '';
    let dataMode = 'live';
    let selectedSnapshotId = '';
    let dataSourceGeneration = 0;
    let snapshots = [];
    let dataRequestGeneration = 0;
    let resampleBin = 1;
    let autoRefresh = true;
    let refreshTimer = null;
    let resizeRenderTimer = null;
    let assignmentPlotRelayoutHandler = null;
    let selectedTheme = 'dark';

    const FLAVOUR_COLORS = {
      'Fast': '#2E7D32',
      'Balanced': '#C0A924',
      'Accurate': '#8D4516'
    };
    const CARBON_INTENSITY_COLOR = '#1f77b4';
    const CARBON_INTENSITY_COLORSCALE = [
      [0, '#14532d'],
      [0.125, '#15803d'],
      [0.25, '#4d7c0f'],
      [0.375, '#854d0e'],
      [0.5, '#9a3412'],
      [0.75, '#7f1d1d'],
      [1, '#2b110c'],
    ];
    const ERROR_COLOR = '#d81b60';
    const WINDOW_ERROR_COLOR = '#f97316';

    function flavourColor(name) {
      return FLAVOUR_COLORS[name] || '#7f7f7f';
    }

    function chartTheme() {
      const styles = getComputedStyle(document.documentElement);
      return {
        text: styles.getPropertyValue('--text-main').trim(),
        grid: styles.getPropertyValue('--plot-grid-color').trim(),
        zeroLine: styles.getPropertyValue('--plot-zero-line-color').trim(),
        annotation: styles.getPropertyValue('--plot-annotation-color').trim(),
        hoverBackground: styles.getPropertyValue('--plot-hover-bg').trim(),
        sliderBackground: styles.getPropertyValue('--plot-slider-bg').trim(),
        sliderBorder: styles.getPropertyValue('--plot-slider-border').trim(),
      };
    }

    function toggleTheme() {
      selectedTheme = selectedTheme === 'dark' ? 'light' : 'dark';
      document.documentElement.dataset.theme = selectedTheme;
      document.getElementById('theme-toggle-btn').textContent =
        selectedTheme === 'dark' ? 'Use light theme' : 'Use dark theme';
      if (rawData) renderAll();
    }

    function plotUiRevision(chartName, viewMode = '') {
      // Plotly.react rebuilds each figure every poll. Keep its revision stable
      // for this chart/profile so Plotly retains user zoom, legend visibility,
      // and other interactions instead of treating every poll as a new plot.
      // A different profile is a different view and gets its own revision.
      const profileKey = selectedProfileId || 'all-profiles';
      return `carbonshift:${chartName}:${profileKey}:${viewMode}`;
    }

    async function fetchData() {
      const requestGeneration = ++dataRequestGeneration;
      if (dataMode === 'snapshot' && !selectedSnapshotId) return;
      try {
        const url = new URL('/api/data', window.location.origin);
        if (selectedProfileId) url.searchParams.set('qos_profile_id', selectedProfileId);
        if (dataMode === 'snapshot') url.searchParams.set('snapshot_id', selectedSnapshotId);
        const resp = await fetch(url);
        if (!resp.ok) throw new Error(`Dashboard request failed with HTTP ${resp.status}`);
        const data = await resp.json();
        if (requestGeneration !== dataRequestGeneration) return;
        rawData = data;
        const activeProfiles = (rawData.active_profiles || [])
          .filter(profile => profile && profile.active === true);
        const responseProfileId = rawData.indicators.qos_profile_id || '';
        const nextProfileId = activeProfiles.length === 1
          ? activeProfiles[0].profile_id
          : responseProfileId;
        if (nextProfileId !== selectedProfileId) {
          selectedProfileId = nextProfileId;
          renderProfileSelector(activeProfiles, selectedProfileId);
          fetchData();
          return;
        }
        renderProfileSelector(activeProfiles, selectedProfileId);
        renderAll();
        renderSourceState();
      } catch (e) {
        console.error("Fetch error:", e);
        document.getElementById('snapshot-status').textContent = String(e);
      }
    }

    async function refreshSnapshots() {
      const response = await fetch('/api/snapshots');
      if (!response.ok) throw new Error(`Snapshot list failed with HTTP ${response.status}`);
      snapshots = await response.json();
      const selector = document.getElementById('snapshot-select');
      selector.replaceChildren();

      if (snapshots.length === 0) {
        const option = document.createElement('option');
        option.value = '';
        option.textContent = 'No snapshots available';
        selector.appendChild(option);
        selectedSnapshotId = '';
      } else {
        for (const snapshot of snapshots) {
          const option = document.createElement('option');
          option.value = snapshot.snapshot_id;
          const capturedAt = new Date(snapshot.captured_at_utc).toLocaleString();
          option.textContent = `${capturedAt} · ${snapshot.label || snapshot.source}`;
          selector.appendChild(option);
        }
        if (!snapshots.some(snapshot => snapshot.snapshot_id === selectedSnapshotId)) {
          selectedSnapshotId = snapshots[0].snapshot_id;
        }
        selector.value = selectedSnapshotId;
      }
      renderSourceState();
      if (dataMode === 'snapshot' && selectedSnapshotId) fetchData();
    }

    function setDataSource(mode) {
      if (mode !== dataMode) {
        dataSourceGeneration += 1;
        document.getElementById('snapshot-status').textContent = '';
        selectedProfileId = '';
      }
      dataMode = mode;
      if (dataMode === 'snapshot' && !selectedSnapshotId && snapshots.length > 0) {
        selectedSnapshotId = snapshots[0].snapshot_id;
      }
      document.getElementById('snapshot-select').disabled =
        dataMode !== 'snapshot' || snapshots.length === 0;
      syncRefreshTimer();
      renderSourceState();
      fetchData();
    }

    function selectSnapshot(snapshotId) {
      if (snapshotId !== selectedSnapshotId) selectedProfileId = '';
      selectedSnapshotId = snapshotId;
      renderSourceState();
      fetchData();
    }

    function renderSourceState() {
      const snapshotMode = dataMode === 'snapshot';
      const selector = document.getElementById('snapshot-select');
      selector.disabled = !snapshotMode || snapshots.length === 0;
      const summaryLink = document.getElementById('summary-download-btn');
      summaryLink.hidden = !snapshotMode || !selectedSnapshotId;
      if (selectedSnapshotId) {
        summaryLink.href = `/api/snapshots/${encodeURIComponent(selectedSnapshotId)}/summary`;
        summaryLink.download = `${selectedSnapshotId}_summary.json`;
      }
      if (snapshotMode) {
        const selected = snapshots.find(snapshot => snapshot.snapshot_id === selectedSnapshotId);
        document.getElementById('live-badge').textContent =
          selected ? `◆ Snapshot · ${selected.label || selected.captured_at_utc}` : '◆ Choose a snapshot';
      } else {
        document.getElementById('live-badge').textContent =
          autoRefresh ? '● Live Polling' : '⏸ Paused';
      }
    }

    function renderProfileSelector(activeProfiles, selectedId) {
      const selector = document.getElementById('profile-select');
      selector.replaceChildren();

      if (activeProfiles.length > 1) {
        const allOption = document.createElement('option');
        allOption.value = '';
        allOption.textContent = 'All profiles';
        selector.appendChild(allOption);
      } else if (activeProfiles.length === 0) {
        const emptyOption = document.createElement('option');
        emptyOption.value = '';
        emptyOption.textContent = 'No active profiles';
        selector.appendChild(emptyOption);
      }

      for (const profile of activeProfiles) {
        const option = document.createElement('option');
        option.value = profile.profile_id;
        option.textContent = profile.task_kind
          ? `${profile.profile_id} · ${profile.task_kind}`
          : profile.profile_id;
        selector.appendChild(option);
      }
      selector.disabled = activeProfiles.length === 0;
      selector.value = selectedId;
    }

    function selectProfile(profileId) {
      selectedProfileId = profileId;
      fetchData();
    }

    function toggleAutoRefresh() {
      if (dataMode !== 'live') return;
      autoRefresh = !autoRefresh;
      const btn = document.getElementById('toggle-refresh-btn');
      btn.textContent = autoRefresh ? 'Pause' : 'Resume';
      btn.className = autoRefresh ? 'btn btn-toggle' : 'btn btn-toggle paused';
      syncRefreshTimer();
      renderSourceState();
    }

    function syncRefreshTimer() {
      const shouldPoll = dataMode === 'live' && autoRefresh;
      const button = document.getElementById('toggle-refresh-btn');
      button.disabled = dataMode !== 'live';
      button.textContent = dataMode !== 'live' ? 'Polling off' : (autoRefresh ? 'Pause' : 'Resume');
      button.className = autoRefresh && dataMode === 'live' ? 'btn btn-toggle' : 'btn btn-toggle paused';
      if (shouldPoll && !refreshTimer) {
        refreshTimer = setInterval(fetchData, 2000);
      } else if (!shouldPoll && refreshTimer) {
        clearInterval(refreshTimer);
        refreshTimer = null;
      }
    }

    async function exportSnapshot() {
      const status = document.getElementById('snapshot-status');
      const button = document.getElementById('export-snapshot-btn');
      const exportGeneration = dataSourceGeneration;
      if (dataMode === 'snapshot' && !selectedSnapshotId) {
        status.textContent = 'Select a saved snapshot before exporting.';
        return;
      }
      button.disabled = true;
      status.textContent = 'Saving snapshot...';
      try {
        const response = await fetch('/api/snapshots', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            label: document.getElementById('snapshot-label').value.trim() || null,
            source_snapshot_id: dataMode === 'snapshot' ? selectedSnapshotId : null,
          }),
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.detail || `Export failed with HTTP ${response.status}`);
        if (dataMode === 'snapshot' && exportGeneration === dataSourceGeneration) {
          selectedSnapshotId = result.snapshot_id;
        }
        await refreshSnapshots();
        if (exportGeneration === dataSourceGeneration) {
          status.textContent = `Saved ${result.snapshot_filename}`;
        }
      } catch (e) {
        console.error("Snapshot export error:", e);
        if (exportGeneration === dataSourceGeneration) status.textContent = String(e);
      } finally {
        button.disabled = false;
      }
    }

    function setTimeRange(range) {
      selectedRange = range;
      document.querySelectorAll('.time-filter').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.range === String(range));
      });
      renderAll();
    }

    function updateResampling() {
      resampleBin = parseInt(document.getElementById('resample-select').value) || 1;
      renderAll();
    }

    function displaySlotValue(slot) {
      if (slot === null || slot === undefined || slot === '') return slot;
      const numeric = Number(slot);
      return Number.isFinite(numeric) ? numeric + 1 : slot;
    }

    function displaySlotAxis(slots) {
      return slots.map(displaySlotValue);
    }

    function slotAxisClockTicks(slots, plot) {
      const origin = Date.parse(plot.slot_zero_start_utc || '');
      const slotMinutes = Number(plot.slot_minutes);
      if (!slots || slots.length === 0 || !Number.isFinite(origin) ||
          !Number.isFinite(slotMinutes) || slotMinutes <= 0) {
        return {};
      }

      const maxLabels = 12;
      const step = Math.max(1, Math.ceil((slots.length - 1) / (maxLabels - 1)));
      const indexes = [];
      for (let index = 0; index < slots.length; index += step) indexes.push(index);
      if (indexes[indexes.length - 1] !== slots.length - 1) indexes.push(slots.length - 1);

      const pad2 = value => String(value).padStart(2, '0');
      const tickvals = indexes.map(index => Number(slots[index]));
      const ticktext = tickvals.map(slot => {
        // Displayed slots are one-based; the provider timestamp anchors engine slot zero.
        const utc = new Date(origin + (slot - 1) * slotMinutes * 60 * 1000);
        return `${slot}<br>${pad2(utc.getUTCHours())}:${pad2(utc.getUTCMinutes())} ` +
          `${pad2(utc.getUTCDate())}/${pad2(utc.getUTCMonth() + 1)}`;
      });
      return { tickmode: 'array', tickvals, ticktext, tickfont: { size: 10 } };
    }

    function filterAndResample(slots, arrays, binSize) {
      if (!slots || slots.length === 0) return { slots: [], arrays: arrays.map(() => []) };
      
      let startIdx = 0;
      let endIdx = slots.length;

      if (selectedRange !== 'all') {
        const count = parseInt(selectedRange);
        startIdx = Math.max(0, slots.length - count);
      }

      const fSlots = slots.slice(startIdx, endIdx);
      const fArrays = arrays.map(arr => arr.slice(startIdx, endIdx));

      if (binSize <= 1 || fSlots.length === 0) {
        return { slots: displaySlotAxis(fSlots), arrays: fArrays };
      }

      // Bin aggregation
      const bSlots = [];
      const bArrays = arrays.map(() => []);

      for (let i = 0; i < fSlots.length; i += binSize) {
        const chunkSlots = fSlots.slice(i, i + binSize);
        bSlots.push(chunkSlots[0]); // representative slot label
        
        for (let aIdx = 0; aIdx < fArrays.length; aIdx++) {
          const chunkVals = fArrays[aIdx].slice(i, i + binSize);
          const validVals = chunkVals.filter(v => v !== null && v !== undefined);
          if (validVals.length === 0) {
            bArrays[aIdx].push(null);
          } else {
            const sum = validVals.reduce((acc, v) => acc + Number(v), 0);
            bArrays[aIdx].push(sum / validVals.length);
          }
        }
      }

      return { slots: displaySlotAxis(bSlots), arrays: bArrays };
    }

    function renderAll() {
      if (!rawData) return;
      renderKPIs(rawData.indicators);
      renderAssignmentPlot(rawData.assignment_plot, rawData.error_plot);
      renderErrorPlot(rawData.error_plot);
      renderInputPlot(rawData.input_plot);
    }

    function renderKPIs(ind) {
      document.getElementById('kpi-current-slot').textContent = `Slot ${displaySlotValue(ind.current_slot)}`;
      const globalSlot = ind.global_slot !== null && ind.global_slot !== undefined ? displaySlotValue(ind.global_slot) : null;
      document.getElementById('kpi-global-slot').textContent = globalSlot !== null ? `Global Epoch Slot: ${globalSlot}` : `Local Horizon: ${ind.total_slots}`;
      document.getElementById('kpi-assigned-count').textContent = ind.scheduled_requests;
      document.getElementById('kpi-assigned-breakdown').textContent =
        `${ind.completed_requests} completed, ${ind.dispatched_requests} in progress, ${ind.failed_requests} failed, ${ind.pending_requests} awaiting assignment · ${ind.total_requests} total`;
      
      const savingEl = document.getElementById('kpi-actual-saving');
      if (ind.actual_carbon_saving_pct !== null && ind.actual_carbon_saving_pct !== undefined) {
        const isPos = ind.actual_carbon_saving_pct >= 0;
        savingEl.textContent = `${ind.actual_carbon_saving_pct}%`;
        savingEl.className = isPos
          ? 'card-value saving-value saving-positive'
          : 'card-value saving-value saving-negative';
      } else {
        savingEl.textContent = '-';
        savingEl.className = 'card-value saving-value';
      }

      document.getElementById('kpi-avg-exec-time').textContent = ind.overall_avg_exec_sec ? `${(ind.overall_avg_exec_sec * 1000).toFixed(1)} ms` : '-';
      document.getElementById('kpi-baseline-exec-time').textContent = ind.overall_baseline_exec_sec ? `Baseline: ${(ind.overall_baseline_exec_sec * 1000).toFixed(1)} ms` : 'Baseline: -';

      // Table & Side info
      const tbody = document.getElementById('flavour-table-body');
      tbody.innerHTML = '';
      const formatEstimate = (value, range, format) => {
        if (value !== null && value !== undefined) return format(value);
        if (Array.isArray(range) && range.length === 2) {
          return `${format(range[0])}–${format(range[1])}`;
        }
        return '-';
      };
      const formatEstimateActual = (estimate, range, actual, format) => {
        const estimateText = formatEstimate(estimate, range, format);
        const actualText = actual !== null && actual !== undefined ? format(actual) : '-';
        return `${estimateText} / ${actualText}`;
      };
      for (const [flv, st] of Object.entries(ind.by_flavour || {})) {
        const dotColor = flavourColor(flv);
        const tr = document.createElement('tr');
        tr.innerHTML = `
          <td><span class="flavour-dot" style="background:${dotColor};"></span>${flv}</td>
          <td>${st.count}</td>
          <td>${st.avg_exec_sec ? (st.avg_exec_sec * 1000).toFixed(1) + ' ms' : '-'}</td>
          <td>${st.baseline_avg_sec ? (st.baseline_avg_sec * 1000).toFixed(1) + ' ms' : '-'}</td>
          <td>${formatEstimateActual(
            st.estimated_duration_sec,
            st.estimated_duration_range_sec,
            st.avg_exec_sec,
            value => `${(Number(value) * 1000).toFixed(1)} ms`,
          )}</td>
          <td>${formatEstimateActual(
            st.estimated_error_pct,
            st.estimated_error_range_pct,
            st.actual_error_pct_avg,
            value => `${Number(value).toFixed(2)}%`,
          )}</td>
        `;
        tbody.appendChild(tr);
      }

      const displayedError = ind.qos_profile_id ? ind.profile_error_avg : ind.global_error_avg;
      document.getElementById('info-profile').textContent = ind.qos_profile_id || 'All profiles';
      document.getElementById('info-error-semantics').textContent = ind.error_semantics || '-';
      const window = ind.error_window;
      document.getElementById('info-error-window').textContent = window
        ? `${window.past_slots} / ${window.future_slots} / ${window.past_decay_slots}`
        : '-';
      document.getElementById('info-global-error').textContent =
        displayedError !== null && displayedError !== undefined ? `${displayedError}%` : '-';
      document.getElementById('info-error-threshold').textContent =
        ind.max_error_threshold !== null && ind.max_error_threshold !== undefined
          ? `${Number(ind.max_error_threshold).toFixed(2)}%`
          : 'Not applicable';
      document.getElementById('info-completed-reqs').textContent = ind.completed_requests;
      document.getElementById('info-dispatched-reqs').textContent = ind.dispatched_requests;
      document.getElementById('info-failed-reqs').textContent = ind.failed_requests;
      document.getElementById('info-pending-reqs').textContent = ind.pending_requests;
      document.getElementById('info-pending-cost').textContent =
        ind.forecasted_pending_carbon_cost !== null &&
        ind.forecasted_pending_carbon_cost !== undefined
          ? `${Number(ind.forecasted_pending_carbon_cost).toFixed(2)} gCO₂`
          : '-';
      document.getElementById('info-actual-carbon-cost').textContent =
        ind.actual_carbon_cost !== null && ind.actual_carbon_cost !== undefined
          ? `${Number(ind.actual_carbon_cost).toFixed(2)} gCO₂`
          : '-';
      document.getElementById('info-baseline-carbon-cost').textContent =
        ind.actual_baseline_carbon_cost !== null && ind.actual_baseline_carbon_cost !== undefined
          ? `${Number(ind.actual_baseline_carbon_cost).toFixed(2)} gCO₂`
          : '-';
    }

    function filteredErrorHistory(plot) {
      if (!plot.slots || plot.slots.length === 0) {
        return { slots: [], cumulative: [], window: [] };
      }

      let historyStartIdx = 0;
      if (selectedRange !== 'all') {
        historyStartIdx = Math.max(0, plot.slots.length - parseInt(selectedRange));
      }
      const historyStartSlot = plot.slots[historyStartIdx];
      const historyEndSlot = plot.slots[plot.slots.length - 1];
      const historyIndexes = (plot.error_history_slots || [])
        .map((slot, index) => ({ slot, index }))
        .filter(({ slot }) => slot >= historyStartSlot && slot <= historyEndSlot);

      return {
        slots: displaySlotAxis(historyIndexes.map(({ slot }) => slot)),
        cumulative: historyIndexes.map(({ index }) => plot.error_history[index]),
        window: historyIndexes.map(({ index }) => plot.window_error_history[index]),
      };
    }

    function carbonIntensityStripData(plot) {
      let startIndex = 0;
      if (selectedRange !== 'all') {
        startIndex = Math.max(0, plot.slots.length - parseInt(selectedRange));
      }

      const slots = plot.slots.slice(startIndex);
      const values = [];
      const tooltips = [];
      for (let offset = 0; offset < slots.length; offset += 1) {
        const index = startIndex + offset;
        const slot = slots[offset];
        const observed = plot.carbon_intensity_actual[index];
        const forecast = plot.carbon_intensity_forecast[index];
        const observedValue = observed !== null && observed !== undefined &&
          Number.isFinite(Number(observed)) ? Number(observed) : null;
        const forecastValue = forecast !== null && forecast !== undefined &&
          Number.isFinite(Number(forecast)) ? Number(forecast) : null;
        const isFuture = Number(slot) > Number(plot.current_slot);
        const source = isFuture && forecastValue !== null
          ? 'Forecast'
          : observedValue !== null
            ? 'Observed'
            : forecastValue !== null
              ? 'Forecast'
              : null;
        const value = source === 'Observed' ? observedValue
          : source === 'Forecast' ? forecastValue
            : null;
        values.push(value);
        tooltips.push(value === null
          ? `Slot ${displaySlotValue(slot)} · no carbon-intensity value available`
          : `Slot ${displaySlotValue(slot)} · ${source}: ${value.toFixed(2)} gCO₂/kWh`);
      }

      return {
        slots: displaySlotAxis(slots),
        values,
        tooltips,
      };
    }

    function updateCarbonIntensityStripLabels() {
      const graph = document.getElementById('assignment-plot');
      if (!Array.isArray(graph.data)) return;

      const traceIndex = graph.data.findIndex(trace => trace.name === 'Carbon Intensity by Slot');
      const range = graph._fullLayout?.xaxis?.range;
      const plotWidth = graph._fullLayout?._size?.w;
      if (traceIndex < 0 || !Array.isArray(range) || !Number.isFinite(plotWidth)) return;

      const rangeWidth = Math.abs(Number(range[1]) - Number(range[0]));
      if (!Number.isFinite(rangeWidth) || rangeWidth <= 0) return;

      const texttemplate = plotWidth / rangeWidth >= 28 ? '%{text}' : '';
      if (graph.data[traceIndex].texttemplate !== texttemplate) {
        Plotly.restyle(graph, { texttemplate }, [traceIndex]);
      }
    }

    function renderAssignmentPlot(plot, errorPlot) {
      const flavourCount = plot.flavours.length;
      const theme = chartTheme();
      const showProfileError = Boolean(selectedProfileId);
      const errorHistory = showProfileError ? filteredErrorHistory(errorPlot) : null;
      const showGlobalSlotOccupancy = Boolean(
        selectedProfileId && plot.global_slot_occupancy_visible_by_default
      );
      const uiRevision = plotUiRevision(
        'assignments',
        showGlobalSlotOccupancy ? 'multiple-active-profiles' : 'single-active-profile',
      );
      const filtered = filterAndResample(
        plot.slots,
        [
          ...plot.flavour_counts,
          plot.global_slot_occupancy,
          plot.carbon_intensity_forecast,
          plot.carbon_intensity_actual,
        ],
        resampleBin
      );

      const slots = filtered.slots;
      const flavourSeries = filtered.arrays.slice(0, flavourCount);
      const [globalOccupancy, ciForecast, ciActual] = filtered.arrays.slice(flavourCount);
      const ciStrip = carbonIntensityStripData(plot);
      const assignmentPlot = document.getElementById('assignment-plot');
      const plotWidth = assignmentPlot._fullLayout?._size?.w ??
        Math.max(0, assignmentPlot.clientWidth - 150);
      const range = assignmentPlot._fullLayout?.xaxis?.range;
      const rangeWidth = Array.isArray(range)
        ? Math.abs(Number(range[1]) - Number(range[0]))
        : ciStrip.slots.length;
      const showCIValues = ciStrip.slots.length > 0 &&
        Number.isFinite(rangeWidth) && rangeWidth > 0 &&
        plotWidth / rangeWidth >= 28;
      const traces = plot.flavours.map((name, index) => ({
        x: slots,
        y: flavourSeries[index],
        name,
        type: 'bar',
        marker: { color: flavourColor(name) },
        hovertemplate: 'Slot %{x}<br>Requests: %{y}<extra></extra>',
      }));
      if (showProfileError) {
        traces.push({
          x: slots,
          y: globalOccupancy,
          name: 'Global Slot Occupancy',
          type: 'scatter',
          mode: 'lines+markers',
          // Start hidden for one active profile and shown for multiple
          // profiles. A legend click is remembered by `uirevision` after this.
          visible: showGlobalSlotOccupancy ? true : 'legendonly',
          marker: { size: 4, color: '#cbd5e1' },
          line: { color: '#cbd5e1', width: 1.5, dash: 'dash' },
          hovertemplate: 'Slot %{x}<br>Requests: %{y}<extra></extra>',
        });
      }
      traces.push(
        {
          x: slots,
          y: ciForecast,
          name: 'Carbon Intensity (Forecast)',
          type: 'scatter',
          mode: 'lines',
          line: { color: CARBON_INTENSITY_COLOR, width: 2, dash: 'dot' },
          yaxis: 'y2',
          hovertemplate: 'Slot %{x}<br>%{y:.2f} gCO₂/kWh<extra></extra>',
        },
        {
          x: slots,
          y: ciActual,
          name: 'Carbon Intensity (Observed)',
          type: 'scatter',
          mode: 'lines+markers',
          marker: { size: 5, color: CARBON_INTENSITY_COLOR },
          line: { color: CARBON_INTENSITY_COLOR, width: 2.2 },
          yaxis: 'y2',
          hovertemplate: 'Slot %{x}<br>%{y:.2f} gCO₂/kWh<extra></extra>',
        }
      );
      if (ciStrip.slots.length > 0) {
        traces.push({
          x: ciStrip.slots,
          y: ['CI'],
          z: [ciStrip.values],
          customdata: [ciStrip.tooltips],
          text: [ciStrip.values.map(value => value === null ? '' : `${Math.round(value)} g`)],
          texttemplate: showCIValues ? '%{text}' : '',
          textfont: { size: 10, color: '#f8fafc' },
          type: 'heatmap',
          colorscale: CARBON_INTENSITY_COLORSCALE,
          zmin: 0,
          zmax: 400,
          xgap: 2,
          ygap: 2,
          showscale: false,
          hoverongaps: true,
          hovertemplate: '%{customdata}<extra></extra>',
          name: 'Carbon Intensity by Slot',
          showlegend: false,
          xaxis: 'x2',
          yaxis: 'y4',
        });
      }
      if (showProfileError && errorHistory.slots.length > 0) {
        traces.push({
          x: errorHistory.slots,
          y: errorHistory.cumulative,
          name: `${errorPlot.error_avg_label} (last per slot)`,
          type: 'scatter',
          mode: 'lines+markers',
          connectgaps: false,
          marker: { size: 5, color: ERROR_COLOR },
          line: { color: ERROR_COLOR, width: 2.5 },
          yaxis: 'y3',
          hovertemplate: `Slot %{x}<br>${errorPlot.error_avg_label}: %{y:.2f}%<extra></extra>`,
        });
      }

      // Capacity tier shape lines: omit the implicit baseline x1 band and
      // label each subsequent tier by the request count where the next multiplier
      // starts taking effect.
      const shapes = [];
      const annotations = [];
      if (
        showProfileError &&
        errorPlot.max_error_threshold !== null &&
        errorPlot.max_error_threshold !== undefined
      ) {
        const threshold = Number(errorPlot.max_error_threshold);
        shapes.push({
          type: 'line',
          xref: 'paper',
          yref: 'y3',
          x0: 0,
          x1: 1,
          y0: threshold,
          y1: threshold,
          opacity: 0.35,
          line: { color: ERROR_COLOR, width: 1.5, dash: 'dash' }
        });
        annotations.push({
          xref: 'paper',
          yref: 'y3',
          x: 0.01,
          y: threshold,
          xanchor: 'left',
          yanchor: 'bottom',
          text: `Thresh: ${threshold.toFixed(4)}`,
          showarrow: false,
          font: { size: 10, color: ERROR_COLOR }
        });
      }
      if (plot.capacity_tiers && plot.capacity_tiers.length > 0) {
        const tiers = plot.capacity_tiers.filter(tier => tier && typeof tier === 'object');
        if (tiers.length > 0) {
          const baselineIndex = tiers.findIndex(tier => Number(tier.multiplier) === 1);
          const startIndex = baselineIndex >= 0 ? baselineIndex + 1 : 0;

          for (let i = startIndex; i < tiers.length; i++) {
            const tier = tiers[i];
            const previousTier = i > 0 ? tiers[i - 1] : null;
            const threshold = previousTier && previousTier.max_requests != null && previousTier.max_requests !== undefined
              ? Number(previousTier.max_requests)
              : null;

            if (threshold === null || !Number.isFinite(threshold)) continue;

            shapes.push({
              type: 'line',
              xref: 'paper',
              x0: 0,
              x1: 1,
              y0: threshold,
              y1: threshold,
              line: { color: theme.annotation, width: 1.2, dash: 'dash' }
            });
            annotations.push({
              xref: 'paper',
              x: 0.99,
              y: threshold,
              xanchor: 'right',
              yanchor: 'bottom',
              text: `cap > ${threshold} (x${tier.multiplier})`,
              showarrow: false,
              font: { size: 10, color: theme.annotation }
            });
          }
        }
      }

      const layout = {
        uirevision: uiRevision,
        barmode: 'stack',
        paper_bgcolor: 'transparent',
        plot_bgcolor: 'transparent',
        font: { color: theme.text, family: 'inherit' },
        hoverlabel: { bgcolor: theme.hoverBackground, font: { color: theme.text } },
        margin: { l: 50, r: 100, t: 30, b: 82 },
        legend: { uirevision: uiRevision, orientation: 'h', x: 0, y: 1.15 },
        xaxis: {
          title: plot.slot_zero_start_utc ? 'Slot / UTC time' : 'Slot',
          gridcolor: theme.grid,
          ...slotAxisClockTicks(slots, plot),
          rangeslider: {
            visible: true,
            thickness: 0.05,
            bgcolor: theme.sliderBackground,
            bordercolor: theme.sliderBorder,
          }
        },
        xaxis2: {
          overlaying: 'x',
          matches: 'x',
          anchor: 'y4',
          side: 'top',
          showticklabels: false,
          ticks: '',
          showgrid: false,
          zeroline: false,
          showline: false
        },
        yaxis: {
          domain: [0, 0.86],
          title: 'Requests Scheduled',
          gridcolor: theme.grid,
          zerolinecolor: theme.zeroLine
        },
        yaxis2: {
          title: 'Carbon Intensity (gCO₂/kWh)',
          overlaying: 'y',
          side: 'right',
          showgrid: false,
          anchor: 'free',
          autoshift: true,
          color: CARBON_INTENSITY_COLOR
        },
        ...(showProfileError ? {
          yaxis3: {
            title: 'Error (%)',
            overlaying: 'y',
            side: 'right',
            showgrid: false,
            anchor: 'free',
            autoshift: true,
            color: ERROR_COLOR
          }
        } : {}),
        yaxis4: {
          domain: [0.9, 1],
          anchor: 'x2',
          type: 'category',
          categoryorder: 'array',
          categoryarray: ['CI'],
          showticklabels: false,
          ticks: '',
          showgrid: false,
          zeroline: false,
          fixedrange: true
        },
        shapes: shapes,
        annotations: annotations
      };

      const config = { responsive: true, displayModeBar: true, scrollZoom: true };
      Plotly.react(assignmentPlot, traces, layout, config).then(() => {
        if (assignmentPlotRelayoutHandler === null) {
          assignmentPlotRelayoutHandler = updateCarbonIntensityStripLabels;
          assignmentPlot.on('plotly_relayout', assignmentPlotRelayoutHandler);
        }
        updateCarbonIntensityStripLabels();
      });
    }

    function renderErrorPlot(plot) {
      const theme = chartTheme();
      const uiRevision = plotUiRevision('errors');
      document.getElementById('plot-error-avg-label').firstChild.textContent =
        `Current ${plot.error_avg_label.toLowerCase()}: `;
      document.getElementById('plot-global-error-avg').textContent =
        plot.displayed_error_avg !== null && plot.displayed_error_avg !== undefined
          ? `${plot.displayed_error_avg}%`
          : '-';
      document.getElementById('plot-window-error-avg').textContent =
        plot.window_error_avg !== null && plot.window_error_avg !== undefined
          ? `${plot.window_error_avg}%`
          : '-';

      const filtered = filterAndResample(
        plot.slots,
        plot.error_by_flavour,
        resampleBin
      );
      const slots = filtered.slots;

      const errorHistory = filteredErrorHistory(plot);

      const traces = plot.flavours.map((name, index) => ({
        x: slots,
        y: filtered.arrays[index],
        name: `${name} (Slot Contrib)`,
        type: 'bar',
        marker: { color: flavourColor(name) },
        hovertemplate: 'Slot %{x}<br>Error Contribution: %{y:.2f}%<extra></extra>',
      }));
      if (errorHistory.slots.length > 0) {
        traces.push(
          {
            x: errorHistory.slots,
            y: errorHistory.window,
            name: 'Window Error Avg (last per slot)',
            type: 'scatter',
            mode: 'lines+markers',
            connectgaps: false,
            marker: { size: 5, color: WINDOW_ERROR_COLOR },
            line: { color: WINDOW_ERROR_COLOR, width: 2.2 },
            hovertemplate: 'Slot %{x}<br>Window Error Avg: %{y:.2f}%<extra></extra>',
          },
          {
            x: errorHistory.slots,
            y: errorHistory.cumulative,
            name: `${plot.error_avg_label} (last per slot)`,
            type: 'scatter',
            mode: 'lines+markers',
            connectgaps: false,
            marker: { size: 5, color: ERROR_COLOR },
            line: { color: ERROR_COLOR, width: 2.5 },
            hovertemplate: `Slot %{x}<br>${plot.error_avg_label}: %{y:.2f}%<extra></extra>`,
          }
        );
      }

      const shapes = [];
      const annotations = [];

      const thresholds = plot.qos_profile_id
        ? [{
            profile_id: plot.qos_profile_id,
            threshold: plot.max_error_threshold,
          }]
        : (plot.profile_thresholds || []);
      thresholds.forEach(profile => {
        if (profile.threshold === null || profile.threshold === undefined) return;
        const threshold = Number(profile.threshold);
        const label = plot.qos_profile_id
          ? `Thresh: ${threshold.toFixed(4)}`
          : `${profile.profile_id}: Thresh: ${threshold.toFixed(4)}`;
        shapes.push({
          type: 'line',
          xref: 'paper',
          x0: 0,
          x1: 1,
          y0: threshold,
          y1: threshold,
          opacity: 0.35,
          line: { color: ERROR_COLOR, width: 1.5, dash: 'dash' }
        });
        annotations.push({
          xref: 'paper',
          x: 0.01,
          y: threshold,
          xanchor: 'left',
          yanchor: 'bottom',
          text: label,
          showarrow: false,
          font: { size: 10, color: ERROR_COLOR }
        });
      });

      const layout = {
        uirevision: uiRevision,
        barmode: 'stack',
        paper_bgcolor: 'transparent',
        plot_bgcolor: 'transparent',
        font: { color: theme.text, family: 'inherit' },
        hoverlabel: { bgcolor: theme.hoverBackground, font: { color: theme.text } },
        margin: { l: 50, r: 50, t: 30, b: 82 },
        legend: { uirevision: uiRevision, orientation: 'h', x: 0, y: 1.15 },
        xaxis: {
          title: plot.slot_zero_start_utc ? 'Slot / UTC time' : 'Slot',
          gridcolor: theme.grid,
          ...slotAxisClockTicks(slots, plot),
          rangeslider: {
            visible: true,
            thickness: 0.05,
            bgcolor: theme.sliderBackground,
            bordercolor: theme.sliderBorder,
          }
        },
        yaxis: {
          title: 'Error (%)',
          gridcolor: theme.grid,
          zerolinecolor: theme.zeroLine,
          fixedrange: false
        },
        shapes: shapes,
        annotations: annotations
      };

      const config = { responsive: true, displayModeBar: true, scrollZoom: true };
      Plotly.react('error-plot', traces, layout, config);
    }

    function renderInputPlot(plot) {
      const theme = chartTheme();
      const uiRevision = plotUiRevision('inputs');
      const filtered = filterAndResample(
        plot.slots,
        [plot.arrived_requests, plot.carbon_intensity_forecast, plot.carbon_intensity_actual],
        resampleBin
      );
      const slots = filtered.slots;
      const [arrived, ciForecast, ciActual] = filtered.arrays;

      const traces = [
        {
          x: slots,
          y: arrived,
          name: 'Arrived Requests',
          type: 'bar',
          marker: { color: '#9ca3af', opacity: 0.75 },
          hovertemplate: 'Slot %{x}<br>Requests: %{y}<extra></extra>',
        },
        {
          x: slots,
          y: ciForecast,
          name: 'Forecast CI',
          type: 'scatter',
          mode: 'lines',
          line: { color: CARBON_INTENSITY_COLOR, width: 2, dash: 'dot' },
          yaxis: 'y2',
          hovertemplate: 'Slot %{x}<br>%{y:.2f} gCO₂/kWh<extra></extra>',
        },
        {
          x: slots,
          y: ciActual,
          name: 'Observed CI',
          type: 'scatter',
          mode: 'lines+markers',
          marker: { size: 4, color: CARBON_INTENSITY_COLOR },
          line: { color: CARBON_INTENSITY_COLOR, width: 2 },
          yaxis: 'y2',
          hovertemplate: 'Slot %{x}<br>%{y:.2f} gCO₂/kWh<extra></extra>',
        }
      ];

      const layout = {
        uirevision: uiRevision,
        paper_bgcolor: 'transparent',
        plot_bgcolor: 'transparent',
        font: { color: theme.text, family: 'inherit' },
        hoverlabel: { bgcolor: theme.hoverBackground, font: { color: theme.text } },
        margin: { l: 50, r: 50, t: 30, b: 82 },
        legend: { uirevision: uiRevision, orientation: 'h', x: 0, y: 1.15 },
        xaxis: {
          title: plot.slot_zero_start_utc ? 'Slot / UTC time' : 'Slot',
          gridcolor: theme.grid,
          ...slotAxisClockTicks(slots, plot),
          rangeslider: {
            visible: true,
            thickness: 0.05,
            bgcolor: theme.sliderBackground,
            bordercolor: theme.sliderBorder,
          }
        },
        yaxis: {
          title: 'Requests Arrived',
          gridcolor: theme.grid,
          zerolinecolor: theme.zeroLine
        },
        yaxis2: {
          title: 'Carbon Intensity (gCO₂/kWh)',
          overlaying: 'y',
          side: 'right',
          showgrid: false,
          color: CARBON_INTENSITY_COLOR
        }
      };

      const config = { responsive: true, displayModeBar: true, scrollZoom: true };
      Plotly.react('input-plot', traces, layout, config);
    }

    // The visualizer is intentionally usable without CarbonShift; live data
    // requests degrade to the empty/cached dashboard while snapshots stay local.
    refreshSnapshots().catch(error => {
      console.error("Snapshot list error:", error);
      document.getElementById('snapshot-status').textContent = String(error);
    });
    fetchData();
    syncRefreshTimer();
    window.addEventListener('resize', () => {
      if (resizeRenderTimer !== null) clearTimeout(resizeRenderTimer);
      resizeRenderTimer = setTimeout(() => {
        resizeRenderTimer = null;
        if (rawData) renderAll();
      }, 150);
    });
  </script>
</body>
</html>
"""
