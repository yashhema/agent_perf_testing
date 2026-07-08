#!/usr/bin/env python3
"""Export Default Charts for a baseline test run as an .xlsx workbook.

Agent-of-interest layout (2026-07-06):
    Sheet 1  Summary   — run identity + MAIN-AGENT VERSION (this run vs the
                          compared run) + legend, (a) main-agent & system value
                          table (current_version vs previous_version + Δ%), (b) verdict/rule
                          outcomes for both runs, and a one-line coverage note.
    Per-metric sheets  — for each (server × load profile): a TRANSPOSED stats
                          table (series across columns), a clustered BAR chart
                          (Avg/P50/P95/P99/Max) and a LINE chart over time, both
                          showing only SYSTEM (total) + the MAIN agent, legend
                          below the plot, short series names.
    raw_<metric>       — the per-second values the line charts reference.
    Coverage (last)    — sample-count-per-(server×LP) completeness matrix.

Short series names (legend):
    base   = clean-OS baseline (parent run) · current_version = this run
    previous_version = the compare run.
    -> base_system, current_version_system, previous_version_system,
       current_version_<agent>, previous_version_<agent>.

Run from the repo root (agent_perf_testing/):

    python setup/export_default_charts.py 26
    python setup/export_default_charts.py 26 --compare-run 24
    python setup/export_default_charts.py 26 --output /tmp/run26-charts.xlsx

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
    ComparisonResultORM,
    LoadProfileORM,
    ServerORM,
)


HEADER_FILL = PatternFill("solid", fgColor="305496")
SUBHEADER_FILL = PatternFill("solid", fgColor="D9E1F2")
HEADER_FONT = Font(color="FFFFFF", bold=True)
BOLD = Font(bold=True)
NOTE_FONT = Font(italic=True, color="555555")
PASS_FILL = PatternFill("solid", fgColor="C6EFCE")
WARN_FILL = PatternFill("solid", fgColor="FFEB9C")
FAIL_FILL = PatternFill("solid", fgColor="FFC7CE")

CHART_ROW_SPAN = 18
# Stats shown as bar groups; Samples is a table-only row (not charted).
BAR_STATS = [("Avg", "avg"), ("P50", "p50"), ("P75", "p75"),
             ("P95", "p95"), ("P99", "p99"), ("Max", "max")]
TABLE_STATS = BAR_STATS + [("Samples", "n")]

# Ordering of the focused columns/series.
_RANK = {"base_system": 0, "current_version_system": 1, "previous_version_system": 2}

# Build marker — bump on each meaningful generator change. Stamped onto Sheet 1
# and printed at run time so you can PROVE which code produced a given report.
# If a regenerated file does not show this exact string, it was made by old code
# (stale checkout / cached download), not this build.
GENERATOR_BUILD = "2026-07-08.3 · gridsnap+span+version+percycle"


def _safe_sheet_name(name: str) -> str:
    bad = set('[]:*?/\\')
    out = "".join("_" if c in bad else c for c in name)
    return out[:31] or "Sheet"


def _short(name: Optional[str]) -> str:
    return "".join(ch for ch in (name or "").lower() if ch.isalnum())


def _series_tag(s: Dict[str, Any], main_shorts) -> Tuple[str, str, bool]:
    """(short_label, component, is_focus). Focus = system, or a TESTED agent.

    ``main_shorts`` is the set of short names of the agent(s) under test
    (BaselineTestRunTargetORM.tested_agent_id). When empty (none recorded) every
    agent is in focus so nothing silently disappears.
    """
    key = s.get("key", "")
    if key == "system_base":
        return ("base_system", "system", True)
    if key == "system_test":
        return ("current_version_system", "system", True)
    if key == "comver_system":
        return ("previous_version_system", "system", True)
    nm = _short(s.get("agent_name"))
    is_main = (not main_shorts) or (nm in main_shorts)
    if s.get("compare") and s.get("agent_id"):
        return (f"previous_version_{nm}", "agent", is_main)
    if s.get("agent_id"):
        return (f"current_version_{nm}", "agent", is_main)
    return (s.get("label", "?"), "other", False)


def _focus_ordered(series: List[Dict[str, Any]],
                   main_shorts) -> List[Tuple[str, Dict[str, Any]]]:
    """Focused series (system runs + TESTED agent(s)) as [(short_label, series)],
    ordered base_system, current_version_system, previous_version_system,
    current_version_<agent>, previous_version_<agent>."""
    tagged = [(short, s) for s in series
              for (short, _comp, is_focus) in [_series_tag(s, main_shorts)]
              if is_focus]

    def order_key(item: Tuple[str, Dict[str, Any]]):
        short = item[0]
        if short in _RANK:
            return (_RANK[short], short)
        if short.startswith("current_version_"):
            return (3, short)
        if short.startswith("previous_version_"):
            return (4, short)
        return (5, short)

    return sorted(tagged, key=order_key)


def _stat_of(focus: List[Tuple[str, Dict[str, Any]]], short: str, key: str):
    for sh, s in focus:
        if sh == short:
            return (s.get("stats") or {}).get(key)
    return None


# ---------------------------------------------------------------------------
# Raw time-series block (line chart references it)
# ---------------------------------------------------------------------------
def _snap_step(series_xy: List[Tuple[List[float], List[float]]]) -> int:
    """Infer the sample interval (seconds) from the median of each series' OWN
    median gap. Samples are ~evenly spaced but at fractional elapsed times;
    inferring from the MERGED axis would under-count (interleaved series look
    denser than they actually sample), which is exactly what produced the
    1-second holes / broken lines when every series was bucketed to int(x)."""
    per: List[int] = []
    for xs, _ in series_xy:
        s = sorted({int(round(x)) for x in (xs or [])})
        gaps = [b - a for a, b in zip(s, s[1:]) if b > a]
        if gaps:
            per.append(sorted(gaps)[len(gaps) // 2])
    if not per:
        return 1
    return max(1, int(sorted(per)[len(per) // 2]))


def _write_points_block(ws, start_row: int, title: str,
                        labels: List[str],
                        series_xy: List[Tuple[List[float], List[float]]]
                        ) -> Dict[str, Any]:
    ws.cell(row=start_row, column=1, value=title).font = BOLD
    # Snap every series onto ONE shared time grid at the inferred sample
    # interval. Bucketing to 1-second integers made each series/cycle land on
    # DIFFERENT seconds, so on the merged axis every line was riddled with empty
    # cells and Excel drew it broken. Snapping aligns them so the rows line up.
    step = _snap_step(series_xy)

    def _bucket(x: float) -> int:
        return int(round(x / step)) * step

    all_x: set = set()
    for xs, _ in series_xy:
        all_x.update(_bucket(x) for x in xs or [])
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
        acc: Dict[int, List[float]] = {}
        for x, y in zip(xs or [], ys or []):
            acc.setdefault(_bucket(x), []).append(y)
        # average when >1 sample snaps to the same grid point
        maps.append({b: round(sum(v) / len(v), 3) for b, v in acc.items()})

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


def _write_raw_block(ws, start_row: int, chart_data: Dict[str, Any],
                     main_shorts) -> Dict[str, Any]:
    """Write the focused per-cycle raw block; returns {'mean', 'next_row'}.

    Each series carries a ``cycles`` list (from _build_chart(include_cycles=
    True)). We emit ONE column per cycle so each cycle is plotted as its own
    line — a spike in a single cycle stays visible and the line chart matches
    the pooled stats table's Max. Series with no per-cycle data fall back to
    the mean-of-cycles line so nothing disappears.
    """
    focus = _focus_ordered(chart_data["series"], main_shorts)
    labels: List[str] = []
    series_xy: List[Tuple[List[float], List[float]]] = []
    for short, s in focus:
        cycles = s.get("cycles") or []
        if cycles:
            for cyc in cycles:
                labels.append(f"{short} · c{cyc.get('cycle')}")
                series_xy.append((cyc.get("x") or [], cyc.get("y") or []))
        else:
            labels.append(short)
            series_xy.append((s.get("x") or [], s.get("y") or []))
    title = (f"{chart_data['server_name']} · {chart_data['load_profile_name']} · "
             f"{chart_data['metric_label']}")
    coords = _write_points_block(ws, start_row, title, labels, series_xy)
    return {"mean": coords, "next_row": coords["next_row"]}


def _make_line_chart(raw_ws, coords: Dict[str, Any], title: str,
                     metric_label: str, metric_unit: str) -> LineChart:
    chart = LineChart()
    chart.title = title
    chart.height = 10
    chart.width = 22
    # Connect the line across any empty cells (e.g. series of different lengths
    # at the tail) instead of breaking it — belt-and-suspenders with the grid
    # snapping in _write_points_block.
    chart.display_blanks = "span"
    chart.y_axis.title = (f"{metric_label} ({metric_unit})"
                          if metric_unit else metric_label)
    chart.x_axis.title = "Elapsed (seconds)"
    chart.x_axis.delete = False
    chart.y_axis.delete = False
    chart.x_axis.tickLblPos = "low"
    chart.y_axis.tickLblPos = "nextTo"
    chart.x_axis.number_format = "0"
    # X axis is elapsed SECONDS with ~200 points (one per ~5s sample); show only
    # ~a dozen labels so they don't collide with each other or the legend.
    n_points = coords["data_last"] - coords["data_first"] + 1
    skip = max(1, n_points // 12)
    chart.x_axis.tickLblSkip = skip
    chart.x_axis.tickMarkSkip = skip
    # Legend in its own box below the plot (overlay=False = dedicated space).
    chart.legend.position = "b"
    chart.legend.overlay = False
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
                       raw_ws, raw_coords: Dict[str, Any],
                       main_shorts) -> int:
    """Transposed stats table (series in COLUMNS) + bar chart + line chart."""
    focus = _focus_ordered(chart_data["series"], main_shorts)
    metric_label = chart_data["metric_label"]
    metric_unit = chart_data["metric_unit"]
    title = (f"{chart_data['server_name']} · {chart_data['load_profile_name']} · "
             f"{metric_label}")
    ws.cell(row=start_row, column=1, value=title).font = BOLD

    # ---- Transposed stats table: columns = series, rows = stats ----
    hdr = start_row + 2
    hc = ws.cell(row=hdr, column=1, value=metric_label)
    hc.font = HEADER_FONT
    hc.fill = HEADER_FILL
    for j, (short, _s) in enumerate(focus, start=2):
        c = ws.cell(row=hdr, column=j, value=short)
        c.font = HEADER_FONT
        c.fill = HEADER_FILL
    for i, (lbl, key) in enumerate(TABLE_STATS, start=1):
        r = hdr + i
        ws.cell(row=r, column=1, value=lbl).font = BOLD
        for j, (_short, s) in enumerate(focus, start=2):
            ws.cell(row=r, column=j, value=(s.get("stats") or {}).get(key))
    table_last = hdr + len(TABLE_STATS)
    n_focus = len(focus)
    have_data = any((s.get("stats") or {}).get("n") for _, s in focus)

    anchor_col = get_column_letter(max(n_focus + 3, 4))
    anchor_row = start_row
    charts = 0

    # ---- Bar chart: Avg/P50/P95/P99/Max, series = the focused columns ----
    if n_focus and have_data:
        bar = BarChart()
        bar.type = "col"
        bar.grouping = "clustered"
        bar.title = f"{title} — Avg/P50/P95/P99/Max"
        bar.height = 8
        bar.width = 22
        bar.y_axis.title = (f"{metric_label} ({metric_unit})"
                            if metric_unit else metric_label)
        bar.y_axis.delete = False
        bar.x_axis.delete = False
        bar.legend.position = "b"
        bar.legend.overlay = False
        # header row (hdr) supplies series titles; stat rows Avg..Max are the
        # categories (exclude the Samples row).
        data = Reference(ws, min_col=2, max_col=1 + n_focus,
                         min_row=hdr, max_row=hdr + len(BAR_STATS))
        cats = Reference(ws, min_col=1, max_col=1,
                         min_row=hdr + 1, max_row=hdr + len(BAR_STATS))
        bar.add_data(data, titles_from_data=True)
        bar.set_categories(cats)
        ws.add_chart(bar, f"{anchor_col}{anchor_row}")
        anchor_row += CHART_ROW_SPAN
        charts += 1

    # ---- Line chart over time (focused series, legend below) ----
    if raw_coords["mean"]["has_data"]:
        line = _make_line_chart(raw_ws, raw_coords["mean"],
                                f"{title} — over time", metric_label, metric_unit)
        ws.add_chart(line, f"{anchor_col}{anchor_row}")
        anchor_row += CHART_ROW_SPAN
        charts += 1

    if charts == 0:
        ws.cell(row=table_last + 1, column=1,
                value="(no stats captured for this server × LP)"
                ).font = Font(italic=True, color="C00000")

    return max(table_last, anchor_row) + 2


def _build_metric_sheets(wb: Workbook, metric: Dict[str, Any],
                         charts: List[Dict[str, Any]],
                         main_shorts) -> Dict[str, Any]:
    chart_sheet_name = _safe_sheet_name(metric["label"])
    raw_sheet_name = _safe_sheet_name(f"raw_{metric['key']}")
    ws_chart = wb.create_sheet(chart_sheet_name)
    ws_raw = wb.create_sheet(raw_sheet_name)
    for ws in (ws_chart, ws_raw):
        ws.column_dimensions["A"].width = 16
        for col in range(2, 14):
            ws.column_dimensions[get_column_letter(col)].width = 16

    ws_chart.cell(row=1, column=1,
                  value=f"Default Charts — {metric['label']}").font = Font(bold=True, size=14)
    ws_chart.cell(row=2, column=1,
                  value="Per (server × load profile): transposed stats table "
                        "(series in columns), a bar chart (Avg/P50/P95/P99/Max) "
                        "and a line chart over time. Series = SYSTEM (total) + "
                        "the MAIN agent only."
                  ).alignment = Alignment(wrap_text=True, vertical="top")
    ws_chart.row_dimensions[2].height = 30
    ws_raw.cell(row=1, column=1,
                value=f"Raw per-second values — {metric['label']}").font = Font(bold=True, size=14)

    coverage: List[Dict[str, Any]] = []
    raw_row = 4
    chart_row = 4
    for ch in charts:
        coords = _write_raw_block(ws_raw, raw_row, ch, main_shorts)
        chart_row = _write_chart_block(ws_chart, chart_row, ch, ws_raw, coords, main_shorts)
        raw_row = coords["next_row"]
        total = sum(int((s.get("stats") or {}).get("n") or 0) for s in ch["series"])
        coverage.append({"server_name": ch["server_name"],
                         "lp_name": ch["load_profile_name"],
                         "sample_count": total,
                         "has_data": coords["mean"]["has_data"]})
    return {"coverage": coverage, "chart_sheet": chart_sheet_name}


def _delta_pct(cur, cmp_):
    if cur is None or cmp_ in (None, 0):
        return None
    try:
        return round((cur - cmp_) / cmp_ * 100.0, 1)
    except (TypeError, ZeroDivisionError):
        return None


def _verdict_tally(session: Session, run_id: int) -> Dict[str, int]:
    rows = (session.query(ComparisonResultORM)
            .filter(ComparisonResultORM.baseline_test_run_id == run_id,
                    ComparisonResultORM.comparison_type == "vs_baseline").all())
    out = {"passed": 0, "warning": 0, "failed": 0}
    for r in rows:
        v = r.verdict.value if r.verdict is not None and hasattr(r.verdict, "value") else str(r.verdict)
        if v in out:
            out[v] += 1
    return out


def _fill_for(verdict_value: Optional[str]):
    return {"passed": PASS_FILL, "warning": WARN_FILL,
            "failed": FAIL_FILL}.get(verdict_value or "")


def _policy_rows(session: Session, run_id: int) -> Dict[Tuple, Dict[str, Any]]:
    """{(target_id, lp_id, rule_key): rule_evaluation} for a run's vs_baseline
    comparisons — every analysis rule with its actual value + pass/fail."""
    rows = (session.query(ComparisonResultORM)
            .filter(ComparisonResultORM.baseline_test_run_id == run_id,
                    ComparisonResultORM.comparison_type == "vs_baseline").all())
    out: Dict[Tuple, Dict[str, Any]] = {}
    for r in rows:
        for e in (r.result_data or {}).get("rule_evaluations") or []:
            rk = e.get("template_key") or e.get("rule_name") or e.get("rule_id")
            out[(r.target_id, r.load_profile_id, rk)] = e
    return out


def _fmt_val(v, unit):
    if v is None:
        return None
    return f"{v} {unit}" if unit else v


def _pf_cell(ws, row: int, col: int, e: Optional[Dict[str, Any]]) -> None:
    """Write value (col) + PASS/FAIL (col+1) for one rule evaluation."""
    if e is None:
        ws.cell(row, col, value="—")
        ws.cell(row, col + 1, value="—")
        return
    ws.cell(row, col, value=_fmt_val(e.get("actual_value"), e.get("unit")))
    passed = e.get("passed")
    pf = "PASS" if passed else ("FAIL" if passed is not None else "?")
    c = ws.cell(row, col + 1, value=pf)
    if passed is True:
        c.fill = PASS_FILL
    elif passed is False:
        c.fill = FAIL_FILL


# ---------------------------------------------------------------------------
def _agent_version_for_run(session, run, agent_id) -> Optional[str]:
    """Installed/detected version of a SPECIFIC agent (the tested / main agent)
    for a run. Keys off ``agent_id`` — NOT run.main_agent_id, which can be a
    randomly-backfilled cross-test join key and point at the wrong agent. Tries
    the grouped test's install-time stamp first (most reliable), then any
    discovered versions recorded on the run's targets. Returns None if unknown.
    """
    if not agent_id:
        return None
    from orchestrator.models.orm import (
        BaselineTestRunTargetORM,
        TestBatchChildRunORM,
        TestBatchServerSnapshotStatusORM,
    )
    key = str(agent_id)
    # 1) install-time stamp from the grouped test (stamped in Phase A)
    link = (session.query(TestBatchChildRunORM)
            .filter(TestBatchChildRunORM.baseline_test_run_id == run.id).first())
    if link is not None:
        rows = (session.query(TestBatchServerSnapshotStatusORM)
                .filter(TestBatchServerSnapshotStatusORM.batch_id == link.batch_id,
                        TestBatchServerSnapshotStatusORM.agent_set_id == link.agent_set_id)
                .all())
        for r in rows:
            ipv = r.installed_package_versions or {}
            entry = ipv.get(key) if isinstance(ipv, dict) else None
            if entry and entry.get("version"):
                return str(entry["version"])
    # 2) discovered versions recorded on the run's targets, e.g.
    #    [{agent_id, name, version}, ...]
    tgts = (session.query(BaselineTestRunTargetORM)
            .filter(BaselineTestRunTargetORM.baseline_test_run_id == run.id).all())
    for t in tgts:
        for lst in (getattr(t, "initial_agent_versions", None),
                    getattr(t, "agent_versions", None)):
            if isinstance(lst, list):
                for e in lst:
                    if (isinstance(e, dict) and str(e.get("agent_id")) == key
                            and e.get("version")):
                        return str(e["version"])
    return None


def _build_summary_sheet(cover, session, run, cmp_run, main_agent,
                         cpu_charts, main_shorts) -> None:
    # Primary tested agent for the (a) value columns (first if several).
    primary_short = (sorted(main_shorts)[0] if main_shorts
                     else (_short(main_agent.name) if main_agent else None))
    cover.title = "Summary"
    cover.column_dimensions["A"].width = 26
    for col in "BCDEFG":
        cover.column_dimensions[col].width = 16
    cover.cell(1, 1, value=f"Default Charts — Run #{run.id}").font = Font(bold=True, size=16)
    cover.cell(2, 1, value=f"Run name: {run.name or '-'}")
    cover.cell(3, 1, value=f"Test type: {run.test_type.value if run.test_type else '-'}")
    cover.cell(4, 1, value=(f"Generated: {datetime.utcnow().isoformat(timespec='seconds')}Z"
                            f"   ·   generator build: {GENERATOR_BUILD}"))
    # Version of the MAIN agent (the one under test) for this run and the
    # compare run — resolved by the tested agent's id, so "what you're
    # comparing" is explicit on sheet 1.
    main_agent_id = main_agent.id if main_agent else None
    ver_cur = _agent_version_for_run(session, run, main_agent_id)
    ver_cmp = _agent_version_for_run(session, cmp_run, main_agent_id) if cmp_run else None
    cover.cell(5, 1, value=(
        f"Main agent: {main_agent.name if main_agent else '(none set)'}"
        f"  —  version: {ver_cur or '(not recorded)'}"))
    if cmp_run is not None:
        cover.cell(6, 1,
                   value=(f"Compared against: {cmp_run.name or ('run #' + str(cmp_run.id))} "
                          f"(run #{cmp_run.id})  —  version: {ver_cmp or '(not recorded)'}")
                   ).font = Font(bold=True, color="C00000")

    # Legend
    row = 8
    cover.cell(row, 1, value="Legend").font = Font(bold=True, size=12)
    row += 1
    legend = [
        ("base", "clean-OS baseline (parent OS run), no agent → base_system only"),
        ("current_version", f"current version — THIS run #{run.id}"),
        ("previous_version", f"previous version — {('run #' + str(cmp_run.id)) if cmp_run else '(no compare run)'}"),
        ("<run>_system", "total system CPU/metric for that run"),
        ("<run>_<agent>", "the tested agent's overhead, e.g. current_version_"
                          + (primary_short or "agent")),
    ]
    for name, desc in legend:
        cover.cell(row, 1, value=name).font = BOLD
        cover.cell(row, 2, value=desc)
        row += 1
    cover.column_dimensions["B"].width = 70
    row += 1

    cid = cmp_run.id if cmp_run else "-"
    agent_disp = main_agent.name if main_agent else "agent"

    # (a) Values: base + system + tested agent, current_version vs previous_version + Δ%
    cur_lbl = f"current_version (v{ver_cur})" if ver_cur else "current_version"
    cmp_lbl = f"previous_version (v{ver_cmp})" if ver_cmp else "previous_version"
    cover.cell(row, 1, value=f"(a) Results — {cur_lbl} vs {cmp_lbl} · "
               "CPU, mean of cycles").font = Font(bold=True, size=12)
    row += 1
    cover.cell(row, 1,
               value=("Δ% = (current_version − previous_version) / previous_version × 100.  Both runs share the "
                      "SAME clean-OS base (base_system, common parent OS run), so the "
                      "load context is identical and the comparison is like-for-like "
                      "— no load normalisation needed.")
               ).font = NOTE_FONT
    cover.row_dimensions[row].height = 28
    cover.cell(row, 1).alignment = Alignment(wrap_text=True, vertical="top")
    row += 1
    heads = ["Server / LP", "base_system",
             f"system current_version #{run.id}", f"system previous_version #{cid}", "Δ% sys",
             f"{agent_disp} current_version #{run.id}", f"{agent_disp} previous_version #{cid}", "Δ% agent"]
    for j, h in enumerate(heads, start=1):
        c = cover.cell(row, j, value=h)
        c.font = HEADER_FONT
        c.fill = HEADER_FILL
    row += 1
    magent = f"current_version_{primary_short}" if primary_short else None
    cagent = f"previous_version_{primary_short}" if primary_short else None
    for ch in cpu_charts:
        focus = _focus_ordered(ch["series"], main_shorts)
        base_v = _stat_of(focus, "base_system", "avg")
        sys_cur = _stat_of(focus, "current_version_system", "avg")
        sys_cmp = _stat_of(focus, "previous_version_system", "avg")
        ag_cur = _stat_of(focus, magent, "avg") if magent else None
        ag_cmp = _stat_of(focus, cagent, "avg") if cagent else None
        cover.cell(row, 1, value=f"{ch['server_name']} / {ch['load_profile_name']}")
        cover.cell(row, 2, value=base_v)
        cover.cell(row, 3, value=sys_cur)
        cover.cell(row, 4, value=sys_cmp)
        cover.cell(row, 5, value=_delta_pct(sys_cur, sys_cmp))
        cover.cell(row, 6, value=ag_cur)
        cover.cell(row, 7, value=ag_cmp)
        cover.cell(row, 8, value=_delta_pct(ag_cur, ag_cmp))
        row += 1
    row += 1

    # (b) Policy detail — every analysis rule, side by side per run
    cover.cell(row, 1, value=f"(b) Policy results — every rule, current_version #{run.id} vs "
               f"previous_version #{cid} (vs_baseline)").font = Font(bold=True, size=12)
    row += 1
    srv_name = {s.id: s.hostname for s in session.query(ServerORM).all()}
    lp_name = {lp.id: lp.name for lp in session.query(LoadProfileORM).all()}
    p_cur = _policy_rows(session, run.id)
    p_cmp = _policy_rows(session, cmp_run.id) if cmp_run else {}
    heads = ["Server / LP", "Policy (rule)", "Threshold",
             f"#{run.id} value", f"#{run.id}", f"#{cid} value", f"#{cid}"]
    for j, h in enumerate(heads, start=1):
        c = cover.cell(row, j, value=h)
        c.font = HEADER_FONT
        c.fill = HEADER_FILL
    row += 1
    keys = sorted(set(p_cur) | set(p_cmp),
                  key=lambda k: (srv_name.get(k[0], str(k[0])),
                                 lp_name.get(k[1], str(k[1])), str(k[2])))
    if not keys:
        cover.cell(row, 1, value="(no vs_baseline comparison results — the run may "
                   "need recompute: setup/recompute_comparisons.py)").font = NOTE_FONT
        row += 1
    for k in keys:
        e_cur = p_cur.get(k)
        e_cmp = p_cmp.get(k)
        ref = e_cur or e_cmp
        cover.cell(row, 1, value=f"{srv_name.get(k[0], k[0])} / {lp_name.get(k[1], k[1])}")
        cover.cell(row, 2, value=(ref.get("description") or ref.get("rule_name") or str(k[2])))
        cover.cell(row, 3, value=_fmt_val(ref.get("threshold"), ref.get("unit")))
        _pf_cell(cover, row, 4, e_cur)
        _pf_cell(cover, row, 6, e_cmp)
        row += 1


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
    # Order load profiles by intensity (low → medium → high) via CPU target,
    # not alphabetically.
    lps = (session.query(LoadProfileORM)
           .filter(LoadProfileORM.id.in_(lp_ids))
           .order_by(LoadProfileORM.target_cpu_range_min,
                     LoadProfileORM.name).all())
    agent_ids = _scoped_agent_ids(session, run_id, targets)
    agents = (session.query(AgentORM)
              .filter(AgentORM.id.in_(agent_ids))
              .order_by(AgentORM.name).all()) if agent_ids else []

    # The agent(s) under test come from the test DEFINITION —
    # BaselineTestRunTargetORM.tested_agent_id (dynamic, per target). Fall back
    # to main_agent_id (legacy) then to all scoped agents so nothing disappears.
    tested_ids = {t.tested_agent_id for t in targets if t.tested_agent_id}
    if not tested_ids and run.main_agent_id:
        tested_ids = {run.main_agent_id}
    tested_agents = (session.query(AgentORM).filter(AgentORM.id.in_(tested_ids)).all()
                     if tested_ids else [])
    main_shorts = {_short(a.name) for a in tested_agents}
    main_agent = (tested_agents[0] if len(tested_agents) == 1
                  else (session.get(AgentORM, run.main_agent_id)
                        if run.main_agent_id else None))
    cmp_run = (session.get(BaselineTestRunORM, compare_run_id)
               if compare_run_id is not None else None)

    metrics_to_emit = metrics or [m["key"] for m in SYSTEM_METRICS]

    wb = Workbook()
    cover = wb.active

    sheets_written = 0
    all_coverage: Dict[str, List[Dict[str, Any]]] = {}
    charts_by_metric: Dict[str, List[Dict[str, Any]]] = {}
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
                    _append_compare_series(
                        session, ch, compare_run_id, server, lp, metric_key,
                        include_cycles=True, include_system=True)
                charts.append(ch)
                if any((s.get("y") or []) for s in ch["series"]):
                    non_empty = True
        charts_by_metric[metric_key] = charts
        if not non_empty:
            all_coverage[metric_key] = [
                {"server_name": ch["server_name"], "lp_name": ch["load_profile_name"],
                 "sample_count": 0, "has_data": False} for ch in charts]
            continue
        result = _build_metric_sheets(wb, metric, charts, main_shorts)
        all_coverage[metric_key] = result["coverage"]
        sheets_written += 1

    # Sheet 1 — Summary (a + b + legend + one-line coverage note)
    cpu_key = next((m["key"] for m in SYSTEM_METRICS if "cpu" in m["key"].lower()),
                   metrics_to_emit[0] if metrics_to_emit else None)
    cpu_charts = charts_by_metric.get(cpu_key, [])
    _build_summary_sheet(cover, session, run, cmp_run, main_agent, cpu_charts, main_shorts)
    # One-line coverage note
    total_cells = sum(len(v) for v in all_coverage.values())
    empty_cells = sum(1 for v in all_coverage.values() for e in v if not e["has_data"])
    note_row = cover.max_row + 2
    cover.cell(note_row, 1,
               value=(f"Data coverage: {total_cells - empty_cells}/{total_cells} "
                      f"(metric × server × LP) cells captured data"
                      + (f" — {empty_cells} empty, see 'Coverage' sheet." if empty_cells
                         else " — see 'Coverage' sheet."))
               ).font = NOTE_FONT

    # Last sheet — Coverage matrix
    _build_coverage_sheet(wb, servers, lps, all_coverage)

    if sheets_written == 0 and not cpu_charts:
        wb.create_sheet("(no data)").cell(1, 1, value="No stats data available.")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return {"run_id": run_id, "out_path": str(out_path), "sheets": sheets_written,
            "servers": len(servers), "load_profiles": len(lps), "agents": len(agents)}


def _build_coverage_sheet(wb: Workbook, servers, lps,
                          all_coverage: Dict[str, List[Dict[str, Any]]]) -> None:
    ws = wb.create_sheet("Coverage")
    ws.column_dimensions["A"].width = 26
    for col in range(2, 12):
        ws.column_dimensions[get_column_letter(col)].width = 14
    ws.cell(1, 1, value="Coverage — captured stat samples per (server × LP)"
            ).font = Font(bold=True, size=14)
    ws.cell(2, 1, value="Sum of sample counts across all series in each chart. "
                        "Green ok · amber sparse (<30) · red none."
            ).font = NOTE_FONT
    row = 4
    for metric_key, coverage in all_coverage.items():
        metric = next((m for m in SYSTEM_METRICS if m["key"] == metric_key), {})
        ws.cell(row, 1, value=f"{metric.get('label', metric_key)}").font = Font(bold=True, size=12)
        row += 1
        ws.cell(row, 1, value="Server / LP").font = HEADER_FONT
        ws.cell(row, 1).fill = HEADER_FILL
        lp_cols: Dict[str, int] = {}
        for i, lp in enumerate(lps, start=2):
            lp_cols[lp.name] = i
            c = ws.cell(row, i, value=lp.name)
            c.font = HEADER_FONT
            c.fill = HEADER_FILL
        row += 1
        server_rows: Dict[str, int] = {}
        for srv in servers:
            ws.cell(row, 1, value=srv.hostname).font = BOLD
            server_rows[srv.hostname] = row
            row += 1
        for entry in coverage:
            r = server_rows.get(entry["server_name"])
            c = lp_cols.get(entry["lp_name"])
            if not r or not c:
                continue
            cell = ws.cell(r, c, value=entry["sample_count"])
            if not entry["has_data"]:
                cell.fill = FAIL_FILL
            elif entry["sample_count"] < 30:
                cell.fill = WARN_FILL
            else:
                cell.fill = PASS_FILL
        row += 2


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
    p.add_argument("--compare-run", type=int, default=None,
                   help="2nd run id to overlay (previous_version)")
    p.add_argument("--email-to", default=None,
                   help="recipient for mailx (omit to skip emailing)")
    p.add_argument("--metrics", default=None,
                   help="comma-separated metric keys (default: all)")
    args = p.parse_args()
    print(f"# generator build: {GENERATOR_BUILD}")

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
        result = export_default_charts(session, args.run_id, out_path, metrics,
                                       compare_run_id=args.compare_run)
    print(f"# exported -> {result['out_path']}  sheets={result['sheets']} "
          f"servers={result['servers']} lps={result['load_profiles']} "
          f"agents={result['agents']}")

    if args.email_to:
        body = (f"Default Charts report for baseline test run #{args.run_id}\n"
                f"sheets={result['sheets']} servers={result['servers']} "
                f"lps={result['load_profiles']} agents={result['agents']}\n")
        return mail_file(out_path, args.email_to, body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
