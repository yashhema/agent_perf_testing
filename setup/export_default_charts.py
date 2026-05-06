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
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

try:
    from openpyxl import Workbook
    from openpyxl.chart import LineChart, Reference
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
except ImportError:
    print("ERROR: openpyxl not installed. Run:\n    pip install openpyxl",
          file=sys.stderr)
    sys.exit(2)

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from orchestrator.api.default_charts import (  # noqa: E402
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
    LoadProfileORM,
    ServerORM,
)


HEADER_FILL = PatternFill("solid", fgColor="305496")
SUBHEADER_FILL = PatternFill("solid", fgColor="D9E1F2")
HEADER_FONT = Font(color="FFFFFF", bold=True)
BOLD = Font(bold=True)


def _safe_sheet_name(name: str) -> str:
    bad = set('[]:*?/\\')
    out = "".join("_" if c in bad else c for c in name)
    return out[:31] or "Sheet"


def _write_chart_block(ws, start_row: int, chart_data: Dict[str, Any]) -> int:
    """Lay out one (server x lp) chart block on `ws`.

    Returns the next free row after the block (incl. spacing).

    Block layout:
        Row N      : title row
        Row N+1    : series header (Time(s), then one column per series)
        Row N+2..  : data rows
        Stats table directly to the right of the chart, then chart embedded
        below the data block.
    """
    series = chart_data["series"]
    metric_label = chart_data["metric_label"]
    metric_unit = chart_data["metric_unit"]
    server_name = chart_data["server_name"]
    lp_name = chart_data["load_profile_name"]

    title = f"{server_name}  ·  LP: {lp_name}  ·  {metric_label}"
    ws.cell(row=start_row, column=1, value=title).font = BOLD
    cycles = chart_data.get("cycles") or []
    ws.cell(row=start_row, column=6,
            value=f"Cycles: {len(cycles)}  CPU cores: {chart_data.get('cpu_count')}"
                  f"  Unit: {metric_unit or '-'}").font = Font(italic=True, color="555555")

    # Build a unified time index — union of all xs across series, sorted.
    all_x: set = set()
    for s in series:
        all_x.update(int(x) for x in s.get("x") or [])
    times = sorted(all_x)

    header_row = start_row + 2
    ws.cell(row=header_row, column=1, value="Time (s)").font = HEADER_FONT
    ws.cell(row=header_row, column=1).fill = HEADER_FILL
    for i, s in enumerate(series, start=2):
        c = ws.cell(row=header_row, column=i, value=s["label"])
        c.font = HEADER_FONT
        c.fill = HEADER_FILL

    # Series x->y maps for fast lookup
    maps: List[Dict[int, float]] = []
    for s in series:
        m: Dict[int, float] = {}
        for x, y in zip(s.get("x") or [], s.get("y") or []):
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
    if not times:
        # Avoid an empty chart referencing data_first..data_first-1
        data_last = data_first

    # Native Excel line chart
    if times:
        chart = LineChart()
        chart.title = title
        chart.y_axis.title = f"{metric_label} ({metric_unit})" if metric_unit else metric_label
        chart.x_axis.title = "Elapsed (seconds)"
        chart.height = 9
        chart.width = 22
        n_series = len(series)
        data_ref = Reference(ws, min_col=2, max_col=1 + n_series,
                             min_row=header_row, max_row=data_last)
        cats_ref = Reference(ws, min_col=1, max_col=1,
                             min_row=data_first, max_row=data_last)
        chart.add_data(data_ref, titles_from_data=True)
        chart.set_categories(cats_ref)
        # Anchor chart to the right of the stats table
        chart_anchor_col = get_column_letter(2 + n_series + 9)
        ws.add_chart(chart, f"{chart_anchor_col}{start_row}")

    # Stats table — placed to the right of the data columns (col offset = n_series + 3)
    n_series = len(series)
    stats_col = n_series + 3
    stat_keys = ["avg", "p50", "p75", "p95", "max", "worst_cycle_max", "cycles", "n"]
    stat_labels = ["Avg", "P50", "P75", "P95", "Max", "WorstCycMax", "Cycles", "Samples"]
    ws.cell(row=header_row, column=stats_col, value="Series").font = HEADER_FONT
    ws.cell(row=header_row, column=stats_col).fill = HEADER_FILL
    for j, lbl in enumerate(stat_labels, start=1):
        c = ws.cell(row=header_row, column=stats_col + j, value=lbl)
        c.font = HEADER_FONT
        c.fill = HEADER_FILL
    for i, s in enumerate(series):
        r = header_row + 1 + i
        ws.cell(row=r, column=stats_col, value=s["label"]).font = BOLD
        st = s.get("stats") or {}
        for j, k in enumerate(stat_keys, start=1):
            ws.cell(row=r, column=stats_col + j, value=st.get(k))

    # Compute next start row — leave room for the embedded chart (~18 rows)
    block_height = max(len(times) + 4, 22)
    return start_row + block_height + 2


def _build_metric_sheet(wb: Workbook, metric: Dict[str, Any],
                        charts: List[Dict[str, Any]]):
    sheet_name = _safe_sheet_name(metric["label"])
    ws = wb.create_sheet(sheet_name)
    ws.column_dimensions["A"].width = 11
    for col in range(2, 30):
        ws.column_dimensions[get_column_letter(col)].width = 16

    ws.cell(row=1, column=1, value=f"Default Charts — {metric['label']}").font = Font(bold=True, size=14)
    ws.cell(row=2, column=1,
            value="One chart per (server × load profile). Series = system base, "
                  "system test, and one per agent. Chart shows mean-of-cycles "
                  "(1s buckets); stats table is computed on raw samples pooled "
                  "across cycles.").alignment = Alignment(wrap_text=True, vertical="top")
    ws.row_dimensions[2].height = 36

    row = 4
    for ch in charts:
        row = _write_chart_block(ws, row, ch)


def export_default_charts(session: Session, run_id: int, out_path: Path,
                          metrics: Optional[List[str]] = None) -> Dict[str, Any]:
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
    cover.column_dimensions["A"].width = 60

    sheets_written = 0
    for metric_key in metrics_to_emit:
        metric = next((m for m in SYSTEM_METRICS if m["key"] == metric_key), None)
        if metric is None:
            continue
        # Build all charts for this metric
        charts: List[Dict[str, Any]] = []
        non_empty = False
        for server in servers:
            for lp in lps:
                ch = _build_chart(session, run_id, server, lp, metric_key, agents)
                charts.append(ch)
                if any((s.get("y") or []) for s in ch["series"]):
                    non_empty = True
        if not non_empty:
            continue
        _build_metric_sheet(wb, metric, charts)
        sheets_written += 1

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
