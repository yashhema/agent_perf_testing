#!/usr/bin/env python3
"""Export Default Charts for a baseline test run as an .xlsx workbook.

Layout:
    One sheet per metric (CPU, Memory, Network, ...).
    Each sheet contains, for every (server x load_profile) combination:
        - a data block (mean-of-cycles series, 1-second buckets)
        - a native Excel line chart over that block
        - a pooled-stats table (Avg/P50/P75/P95/Max/Cycles/WorstCycleMax)
          for each series in that chart, computed on raw samples pooled
          across cycles (matches verdict logic in services/comparison.py).

Series in every chart:
    - System (base)
    - System (test)
    - Agent: <name>      (one per agent on the run)

Run from the repo root (agent_perf_testing/):

    python setup/export_default_charts.py 26
    python setup/export_default_charts.py 26 --output /tmp/run26-charts.xlsx
    python setup/export_default_charts.py 26 --email-to me@x

Prereq: pip install openpyxl  (mailx for emailing on RHEL).
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

try:
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
except ImportError:
    print("ERROR: openpyxl not installed. Run:\n    pip install openpyxl",
          file=sys.stderr)
    sys.exit(2)

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from orchestrator.api.default_charts import (  # noqa: E402
    _append_compare_series,
    _build_chart,
    _run_label,
    _scoped_agent_ids,
)
from orchestrator.api.timeseries import SYSTEM_METRICS  # noqa: E402
from orchestrator.config.settings import load_config  # noqa: E402
from orchestrator.models import orm as M  # noqa: E402,F401
from orchestrator.models.database import Base  # noqa: E402,F401
from orchestrator.models.orm import (  # noqa: E402
    AgentORM,
    BaselineExecutionResultORM,
    BaselineTestRunORM,
    LoadProfileORM,
    ServerORM,
)


HEADER_FILL = PatternFill("solid", fgColor="305496")
SUBHEADER_FILL = PatternFill("solid", fgColor="D9E1F2")
HEADER_FONT = Font(color="FFFFFF", bold=True)
BOLD = Font(bold=True)
CYCLE_FONT = Font(italic=True, color="555555")

# Vertical rows a 9cm-tall chart occupies — used to stack the mean chart and
# the per-cycle charts down the right-hand column without overlap.
CHART_ROW_SPAN = 18


def _safe_sheet_name(name: str) -> str:
    bad = set('[]:*?/\\')
    out = "".join("_" if c in bad else c for c in name)
    return out[:31] or "Sheet"


def _write_points_block(ws, start_row: int, title: str, subtitle: str,
                        labels: List[str],
                        series_xy: List[Tuple[List[float], List[float]]]
                        ) -> Dict[str, Any]:
    """Write a generic 'Time (s) + one column per series' table.

    Returns coordinates a chart Reference needs to point back at this block:
    {header_row, data_first, data_last, n_series, has_data, next_row}.
    """
    ws.cell(row=start_row, column=1, value=title).font = BOLD
    if subtitle:
        ws.cell(row=start_row, column=6, value=subtitle).font = CYCLE_FONT

    all_x: set = set()
    for xs, _ in series_xy:
        all_x.update(int(x) for x in xs or [])
    times = sorted(all_x)

    header_row = start_row + 2
    hc = ws.cell(row=header_row, column=1, value="Time (s)")
    hc.font = HEADER_FONT
    hc.fill = HEADER_FILL
    for i, lbl in enumerate(labels, start=2):
        c = ws.cell(row=header_row, column=i, value=lbl)
        c.font = HEADER_FONT
        c.fill = HEADER_FILL

    maps: List[Dict[int, float]] = []
    for xs, ys in series_xy:
        m: Dict[int, float] = {}
        for x, y in zip(xs or [], ys or []):
            m[int(x)] = y
        maps.append(m)

    data_first = header_row + 1
    for r_off, t in enumerate(times):
        row = data_first + r_off
        ws.cell(row=row, column=1, value=t)
        for i, m in enumerate(maps, start=2):
            v = m.get(t)
            if v is not None:
                ws.cell(row=row, column=i, value=v)
    data_last = data_first + max(len(times), 1) - 1

    return {
        "header_row": header_row,
        "data_first": data_first,
        "data_last": data_last,
        "n_series": len(labels),
        "has_data": bool(times),
        "next_row": start_row + max(len(times) + 4, 6) + 2,
    }


def _write_raw_block(ws, start_row: int, chart_data: Dict[str, Any]) -> Dict[str, Any]:
    """Write the mean-of-cycles block plus one block per cycle onto the raw sheet.

    Returns {"mean": coords, "cycles": [{"cycle", "coords"}...], "next_row"}.
    """
    series = chart_data["series"]
    server_name = chart_data["server_name"]
    lp_name = chart_data["load_profile_name"]
    metric_label = chart_data["metric_label"]
    metric_unit = chart_data["metric_unit"]
    cycles = chart_data.get("cycles") or []

    base_title = f"{server_name}  ·  LP: {lp_name}  ·  {metric_label}"
    subtitle = (f"Cycles: {len(cycles)}  CPU cores: {chart_data.get('cpu_count')}"
                f"  Unit: {metric_unit or '-'}")

    # Mean-of-cycles block
    labels = [s["label"] for s in series]
    series_xy = [(s.get("x") or [], s.get("y") or []) for s in series]
    mean_coords = _write_points_block(
        ws, start_row, f"{base_title}  —  mean of cycles", subtitle,
        labels, series_xy)

    # One block per cycle
    row = mean_coords["next_row"]
    cycle_blocks: List[Dict[str, Any]] = []
    for c in cycles:
        c_labels: List[str] = []
        c_series_xy: List[Tuple[List[float], List[float]]] = []
        for s in series:
            entry = next((e for e in (s.get("cycles") or [])
                          if e.get("cycle") == c), None)
            if entry is None:
                continue
            c_labels.append(s["label"])
            c_series_xy.append((entry.get("x") or [], entry.get("y") or []))
        if not c_labels:
            continue
        coords = _write_points_block(
            ws, row, f"{base_title}  —  cycle {c}", subtitle,
            c_labels, c_series_xy)
        cycle_blocks.append({"cycle": c, "coords": coords})
        row = coords["next_row"]

    return {"mean": mean_coords, "cycles": cycle_blocks, "next_row": row}


def _style_time_chart(chart, title: str, metric_label: str,
                      metric_unit: str) -> None:
    """Apply titles + force axis tick labels (the scale values) to render.

    openpyxl leaves x_axis.delete / y_axis.delete unset on a fresh chart, and
    Excel then draws the axis line + title but HIDES the numeric tick labels —
    which is why the charts showed no values on either axis. Setting delete to
    False (plus tick-label position / tick marks) makes the X = elapsed-seconds
    and Y = measurement scales visible.
    """
    chart.title = title
    chart.height = 9
    chart.width = 22
    chart.y_axis.title = (f"{metric_label} ({metric_unit})"
                          if metric_unit else metric_label)
    chart.x_axis.title = "Elapsed (seconds)"
    chart.x_axis.delete = False
    chart.y_axis.delete = False
    chart.x_axis.tickLblPos = "low"
    chart.y_axis.tickLblPos = "nextTo"
    chart.x_axis.majorTickMark = "out"
    chart.y_axis.majorTickMark = "out"
    chart.x_axis.number_format = "0"


def _make_line_chart(raw_ws, coords: Dict[str, Any], title: str,
                     metric_label: str, metric_unit: str) -> LineChart:
    """Build a styled LineChart referencing one block on the raw sheet."""
    chart = LineChart()
    _style_time_chart(chart, title, metric_label, metric_unit)
    n_series = coords["n_series"]
    data_ref = Reference(raw_ws, min_col=2, max_col=1 + n_series,
                         min_row=coords["header_row"],
                         max_row=coords["data_last"])
    cats_ref = Reference(raw_ws, min_col=1, max_col=1,
                         min_row=coords["data_first"],
                         max_row=coords["data_last"])
    chart.add_data(data_ref, titles_from_data=True)
    chart.set_categories(cats_ref)
    return chart


def _write_chart_block(ws, start_row: int, chart_data: Dict[str, Any],
                       raw_ws, raw_coords: Dict[str, Any]) -> int:
    """Place the stats table (pooled + per-cycle rows) and the charts
    (mean-of-cycles + one per cycle) for one (server × lp) on the metric sheet.

    Charts reference cells on `raw_ws` (separate sheet) so the chart sheet
    stays clean. Returns the next free row.
    """
    series = chart_data["series"]
    metric_label = chart_data["metric_label"]
    metric_unit = chart_data["metric_unit"]
    server_name = chart_data["server_name"]
    lp_name = chart_data["load_profile_name"]
    cycles = chart_data.get("cycles") or []
    mean_coords = raw_coords["mean"]

    title = f"{server_name}  ·  LP: {lp_name}  ·  {metric_label}"
    ws.cell(row=start_row, column=1, value=title).font = BOLD
    raw_link = f"{raw_ws.title}!A{mean_coords['header_row']}"
    ws.cell(row=start_row, column=6,
            value=f"Cycles: {len(cycles)}  CPU cores: {chart_data.get('cpu_count')}"
                  f"  Unit: {metric_unit or '-'}  Raw: {raw_link}"
            ).font = CYCLE_FONT

    # ---- Stats table: pooled row per series, then per-cycle rows ----
    stats_col = 1
    pooled_keys = ["avg", "p50", "p75", "p95", "p99", "max", "worst_cycle_max", "cycles", "n"]
    # Per-cycle rows: worst-cycle-max / cycle-count are meaningless for a
    # single cycle, so those two columns are left blank (None).
    cycle_keys = ["avg", "p50", "p75", "p95", "p99", "max", None, None, "n"]
    stat_labels = ["Series / cycle", "Avg", "P50", "P75", "P95", "P99", "Max",
                   "WorstCycMax", "Cycles", "Samples"]
    header_row = start_row + 2
    for j, lbl in enumerate(stat_labels):
        c = ws.cell(row=header_row, column=stats_col + j, value=lbl)
        c.font = HEADER_FONT
        c.fill = HEADER_FILL

    r = header_row
    for s in series:
        r += 1
        ws.cell(row=r, column=stats_col, value=s["label"]).font = BOLD
        st = s.get("stats") or {}
        for j, k in enumerate(pooled_keys, start=1):
            ws.cell(row=r, column=stats_col + j, value=st.get(k))
        for entry in (s.get("cycles") or []):
            r += 1
            ws.cell(row=r, column=stats_col,
                    value=f"    cycle {entry.get('cycle')}").font = CYCLE_FONT
            cst = entry.get("stats") or {}
            for j, k in enumerate(cycle_keys, start=1):
                if k is None:
                    continue
                ws.cell(row=r, column=stats_col + j, value=cst.get(k))
    table_last_row = r

    # ---- Charts: mean-of-cycles + one per cycle, stacked down the right ----
    anchor_col = get_column_letter(stats_col + len(stat_labels) + 2)
    anchor_row = start_row
    charts_added = 0
    if mean_coords["has_data"]:
        chart = _make_line_chart(raw_ws, mean_coords,
                                 f"{title} — mean of cycles",
                                 metric_label, metric_unit)
        ws.add_chart(chart, f"{anchor_col}{anchor_row}")
        anchor_row += CHART_ROW_SPAN
        charts_added += 1
    for cb in raw_coords["cycles"]:
        if not cb["coords"]["has_data"]:
            continue
        chart = _make_line_chart(raw_ws, cb["coords"],
                                 f"{title} — cycle {cb['cycle']}",
                                 metric_label, metric_unit)
        ws.add_chart(chart, f"{anchor_col}{anchor_row}")
        anchor_row += CHART_ROW_SPAN
        charts_added += 1

    # ---- Agent-focused bar chart: the AGENT is the point of the test, but on
    # the shared line chart its ~0.4% overhead is invisible under the ~65%
    # System line. This clustered bar chart plots ONLY the agent series'
    # scalar stats (Avg/P50/P95/P99/Max) on their own scale, so this-run vs
    # compare-run is finally readable at a glance. ----
    agent_series = [s for s in series if str(s.get("label", "")).startswith("Agent:")]
    bar_keys = ["avg", "p50", "p95", "p99", "max"]
    bar_key_labels = ["Avg", "P50", "P95", "P99", "Max"]
    if agent_series:
        blk = table_last_row + 2
        ws.cell(row=blk, column=stats_col,
                value=f"Agent {metric_label} — bar data (this vs compare)").font = BOLD
        hdr = blk + 1
        hc = ws.cell(row=hdr, column=stats_col, value="Agent series")
        hc.font = HEADER_FONT
        hc.fill = HEADER_FILL
        for j, bl in enumerate(bar_key_labels, start=1):
            c = ws.cell(row=hdr, column=stats_col + j, value=bl)
            c.font = HEADER_FONT
            c.fill = HEADER_FILL
        rr = hdr
        for s in agent_series:
            st = s.get("stats") or {}
            if not st.get("n"):
                continue
            rr += 1
            ws.cell(row=rr, column=stats_col, value=s["label"])
            for j, mk in enumerate(bar_keys, start=1):
                ws.cell(row=rr, column=stats_col + j, value=st.get(mk))
        n_agent_rows = rr - hdr
        if n_agent_rows > 0:
            bar = BarChart()
            bar.type = "col"
            bar.grouping = "clustered"
            bar.title = f"{title} — agent {metric_label} (this vs compare)"
            bar.height = 8
            bar.width = 22
            bar.y_axis.title = (f"{metric_label} ({metric_unit})"
                                if metric_unit else metric_label)
            bar.x_axis.delete = False
            bar.y_axis.delete = False
            # rows = agent series (each becomes a clustered group of bars);
            # categories = the stat names (Avg/P50/P95/P99/Max).
            data = Reference(ws, min_col=stats_col, max_col=stats_col + len(bar_keys),
                             min_row=hdr + 1, max_row=hdr + n_agent_rows)
            cats = Reference(ws, min_col=stats_col + 1, max_col=stats_col + len(bar_keys),
                             min_row=hdr, max_row=hdr)
            bar.add_data(data, titles_from_data=True, from_rows=True)
            bar.set_categories(cats)
            ws.add_chart(bar, f"{anchor_col}{anchor_row}")
            anchor_row += CHART_ROW_SPAN
            charts_added += 1
        table_last_row = rr

    if charts_added == 0:
        ws.cell(row=table_last_row + 1, column=stats_col,
                value="(no stats data captured for this server × LP — check "
                      "BaselineExecutionResult.stats_path and the base data "
                      "for the parent OS run / compare snapshot)"
                ).font = Font(italic=True, color="C00000")

    charts_bottom = anchor_row
    return max(table_last_row, charts_bottom) + 2


def _build_metric_sheets(wb: Workbook, metric: Dict[str, Any],
                         charts: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Create one '<MetricLabel>' chart sheet and one 'raw_<key>' raw-data sheet.

    Returns a coverage summary {server_name, lp_name, sample_count} per chart.
    """
    chart_sheet_name = _safe_sheet_name(metric["label"])
    raw_sheet_name = _safe_sheet_name(f"raw_{metric['key']}")

    ws_chart = wb.create_sheet(chart_sheet_name)
    ws_raw = wb.create_sheet(raw_sheet_name)

    for ws in (ws_chart, ws_raw):
        ws.column_dimensions["A"].width = 14
        for col in range(2, 14):
            ws.column_dimensions[get_column_letter(col)].width = 16

    ws_chart.cell(row=1, column=1,
                  value=f"Default Charts — {metric['label']}").font = Font(bold=True, size=14)
    ws_chart.cell(row=2, column=1,
                  value=f"Per (server × load profile): a stats table (pooled "
                        f"row per series + one row per cycle) and charts "
                        f"(mean-of-cycles, then one per cycle). Raw per-second "
                        f"values live on the '{raw_sheet_name}' sheet."
                  ).alignment = Alignment(wrap_text=True, vertical="top")
    ws_chart.row_dimensions[2].height = 30

    ws_raw.cell(row=1, column=1,
                value=f"Raw mean-of-cycles per-second values — {metric['label']}"
                ).font = Font(bold=True, size=14)
    ws_raw.cell(row=2, column=1,
                value="Per (server × load profile): a 'mean of cycles' block "
                      "followed by one block per cycle. Time column is elapsed "
                      "seconds since test start; series columns are the values "
                      "for that second."
                ).alignment = Alignment(wrap_text=True, vertical="top")
    ws_raw.row_dimensions[2].height = 30

    coverage: List[Dict[str, Any]] = []
    raw_row = 4
    chart_row = 4
    for ch in charts:
        coords = _write_raw_block(ws_raw, raw_row, ch)
        chart_row = _write_chart_block(ws_chart, chart_row, ch, ws_raw, coords)
        raw_row = coords["next_row"]
        # Sample-count coverage entry — sum across all series
        total_samples = 0
        for s in ch["series"]:
            st = s.get("stats") or {}
            total_samples += int(st.get("n") or 0)
        coverage.append({
            "server_name": ch["server_name"],
            "lp_name": ch["load_profile_name"],
            "sample_count": total_samples,
            "has_data": coords["mean"]["has_data"],
        })
    return {"coverage": coverage,
            "chart_sheet": chart_sheet_name,
            "raw_sheet": raw_sheet_name}


def export_default_charts(session: Session, run_id: int, out_path: Path,
                          metrics: Optional[List[str]] = None,
                          compare_run_id: Optional[int] = None) -> Dict[str, Any]:
    run = session.get(BaselineTestRunORM, run_id)
    if not run:
        raise ValueError(f"Baseline test run #{run_id} not found")

    targets = list(run.targets)
    server_ids = sorted({t.target_id for t in targets})
    servers = (session.query(ServerORM)
               .filter(ServerORM.id.in_(server_ids))
               .order_by(ServerORM.hostname).all())
    exec_rows = (session.query(BaselineExecutionResultORM)
                 .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id)
                 .all())
    lp_ids = sorted({e.load_profile_id for e in exec_rows})
    lps = (session.query(LoadProfileORM)
           .filter(LoadProfileORM.id.in_(lp_ids))
           .order_by(LoadProfileORM.name).all())
    agent_ids = _scoped_agent_ids(session, run_id, targets)
    agents = (session.query(AgentORM)
              .filter(AgentORM.id.in_(agent_ids))
              .order_by(AgentORM.name).all()) if agent_ids else []

    metrics_to_emit = metrics or [m["key"] for m in SYSTEM_METRICS]

    wb = Workbook()
    # Cover sheet
    cover = wb.active
    cover.title = "Cover"
    cover.cell(1, 1, value=f"Default Charts — Run #{run.id}").font = Font(bold=True, size=16)
    cover.cell(2, 1, value=f"Run name: {run.name or '-'}")
    cover.cell(3, 1, value=f"Test type: {run.test_type.value if run.test_type else '-'}")
    cover.cell(4, 1, value=f"Generated: {datetime.utcnow().isoformat(timespec='seconds')}Z")
    cover.cell(5, 1, value=f"Servers: {len(servers)} · Load profiles: {len(lps)} · Agents: {len(agents)}")
    if compare_run_id is not None:
        cmp_run = session.get(BaselineTestRunORM, compare_run_id)
        if cmp_run is not None:
            cover.cell(6, 1,
                       value=f"Compared against: {_run_label(session, cmp_run)} "
                             f"(run #{compare_run_id}) — shared base"
                       ).font = Font(bold=True, color="C00000")
    cover.column_dimensions["A"].width = 60

    sheets_written = 0
    all_coverage: Dict[str, List[Dict[str, Any]]] = {}
    for metric_key in metrics_to_emit:
        metric = next((m for m in SYSTEM_METRICS if m["key"] == metric_key), None)
        if metric is None:
            continue
        charts: List[Dict[str, Any]] = []
        non_empty = False
        for server in servers:
            for lp in lps:
                ch = _build_chart(session, run_id, server, lp, metric_key,
                                  agents, include_cycles=True)
                if compare_run_id is not None:
                    # Add the 2nd test's agent series (shared base shown once).
                    _append_compare_series(
                        session, ch, compare_run_id, server, lp, metric_key,
                        include_cycles=True)
                charts.append(ch)
                if any((s.get("y") or []) for s in ch["series"]):
                    non_empty = True
        if not non_empty:
            # Still record coverage so the Cover sheet shows the full grid
            # was attempted — empty cells make the missing-data problem
            # visible to the operator.
            all_coverage[metric_key] = [
                {"server_name": ch["server_name"],
                 "lp_name": ch["load_profile_name"],
                 "sample_count": 0, "has_data": False}
                for ch in charts]
            continue
        result = _build_metric_sheets(wb, metric, charts)
        all_coverage[metric_key] = result["coverage"]
        sheets_written += 1

    # Legend / definitions — what "base", "test1" and "test2" mean, so the
    # charts are self-explanatory.
    parent = session.get(BaselineTestRunORM, run.parent_run_id) if run.parent_run_id else None
    cmp_run2 = (session.get(BaselineTestRunORM, compare_run_id)
                if compare_run_id is not None else None)
    defs_row = 7
    cover.cell(defs_row, 1, value="Legend / definitions").font = Font(bold=True, size=12)
    defs_row += 1
    legend = [
        ("System (base)",
         "Clean-OS baseline — the parent OS test"
         + (f" #{parent.id} '{parent.name or '-'}'" if parent else "")
         + ", no agent installed. (Read from the parent run's own results.)"),
        ("System (test1)",
         f"THIS run #{run.id} '{run.name or '-'}' — the system with agents installed."),
        ("Agent: <name>",
         f"Per-agent overhead within THIS run #{run.id} — the point of the test."),
    ]
    if cmp_run2 is not None:
        legend.append((
            "Agent: <name> · [test2]",
            f"The COMPARE run #{cmp_run2.id} '{cmp_run2.name or '-'}' (test2) — its "
            "agent series shown alongside for version-to-version comparison."))
    for name, desc in legend:
        cover.cell(defs_row, 1, value=name).font = BOLD
        cover.cell(defs_row, 2, value=desc)
        defs_row += 1
    cover.column_dimensions["B"].width = 95

    # Coverage diagnostic on the Cover sheet — one matrix per metric
    # showing sample_count per (server × LP). Empty cells are obvious.
    cover_row = defs_row + 1
    for metric_key, coverage in all_coverage.items():
        metric = next((m for m in SYSTEM_METRICS if m["key"] == metric_key), {})
        cover.cell(row=cover_row, column=1,
                   value=f"Coverage — {metric.get('label', metric_key)}"
                   ).font = Font(bold=True, size=12)
        cover_row += 1
        # Headers: server name in col A, one LP per column
        cover.cell(row=cover_row, column=1, value="Server / LP").font = HEADER_FONT
        cover.cell(row=cover_row, column=1).fill = HEADER_FILL
        lp_cols: Dict[str, int] = {}
        for i, lp in enumerate(lps, start=2):
            lp_cols[lp.name] = i
            c = cover.cell(row=cover_row, column=i, value=lp.name)
            c.font = HEADER_FONT
            c.fill = HEADER_FILL
        cover_row += 1
        # One row per server
        server_rows: Dict[str, int] = {}
        for srv in servers:
            cover.cell(row=cover_row, column=1, value=srv.hostname).font = BOLD
            server_rows[srv.hostname] = cover_row
            cover_row += 1
        # Fill in sample counts; mark empty cells red
        for entry in coverage:
            r = server_rows.get(entry["server_name"])
            c = lp_cols.get(entry["lp_name"])
            if not r or not c:
                continue
            cell = cover.cell(row=r, column=c, value=entry["sample_count"])
            if not entry["has_data"]:
                cell.fill = PatternFill("solid", fgColor="FFC7CE")  # red — no data
            elif entry["sample_count"] < 30:
                cell.fill = PatternFill("solid", fgColor="FFEB9C")  # amber — sparse
            else:
                cell.fill = PatternFill("solid", fgColor="C6EFCE")  # green — ok
        cover_row += 2

    if sheets_written == 0:
        ws = wb.create_sheet("(no data)")
        ws.cell(1, 1, value="No stats data available for any metric.")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return {
        "run_id": run_id,
        "out_path": str(out_path),
        "sheets": sheets_written,
        "servers": len(servers),
        "load_profiles": len(lps),
        "agents": len(agents),
    }


def mail_file(path: Path, recipient: str, body: str) -> int:
    if not shutil.which("mail"):
        print("  [error] 'mail' not installed. sudo dnf install mailx",
              file=sys.stderr)
        return 1
    cmd = ["mail", "-s", f"Default Charts — {path.name}", "-a", str(path), recipient]
    print(f"# mailing -> {recipient}\n  cmd: {' '.join(cmd)}")
    proc = subprocess.run(cmd, input=body, text=True,
                          capture_output=True, timeout=300)
    if proc.returncode != 0:
        print(f"  [error] mail rc={proc.returncode}: {proc.stderr.strip()}",
              file=sys.stderr)
        return 1
    print("  mail sent.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("run_id", type=int)
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--output", type=Path, default=None)
    p.add_argument("--email-to", default=None,
                   help="recipient for mailx (omit to skip emailing)")
    p.add_argument("--metrics", default=None,
                   help="comma-separated metric keys (default: all)")
    args = p.parse_args()

    if args.db_url:
        url = args.db_url
    else:
        cfg = load_config(args.config)
        url = cfg.database.url

    engine = create_engine(url)
    metrics = [m.strip() for m in args.metrics.split(",")] if args.metrics else None

    if args.output:
        out_path = args.output
    else:
        ts = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
        out_path = REPO / "orchestrator" / "docs" / f"default-charts-{args.run_id}-{ts}.xlsx"

    with Session(engine) as session:
        result = export_default_charts(session, args.run_id, out_path, metrics)
    print(f"# exported -> {result['out_path']}  "
          f"sheets={result['sheets']} servers={result['servers']} "
          f"lps={result['load_profiles']} agents={result['agents']}")

    if args.email_to:
        body = (f"Default Charts report for baseline test run #{args.run_id}\n"
                f"sheets={result['sheets']} servers={result['servers']} "
                f"lps={result['load_profiles']} agents={result['agents']}\n")
        return mail_file(out_path, args.email_to, body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
