#!/usr/bin/env python3
"""Export a completed baseline test run as an Excel report and email it.

Reads from the orchestrator DB (configured backend, postgres or mssql)
and produces a multi-sheet .xlsx covering:

  Sheet 1  Summary           — run metadata, overall verdict, target list
  Sheet 2  Comparison Rows   — one row per (target, load_profile)
                                 with verdict, summary, key metrics
  Sheet 3  Rule Evaluations  — every rule from every comparison flattened
                                 (template_key, threshold, observed, verdict, p-value, effect size)
  Sheet 4  Execution Stats   — per-cycle CPU/memory/JTL stats
  Sheet 5  Transactions      — per-operation latency (base vs test) from the JTLs
  Sheet 6  Transaction Latency — probe-op p95 over time, base vs test, + chart
  Sheet 7  Run Configuration — load profiles, targets, scenario, lab

Run from the repo root (agent_perf_testing/):

    python setup/export_results.py 20
    python setup/export_results.py 20 --no-email
    python setup/export_results.py 20 --output /tmp/run20.xlsx --email-to me@x

Prereq: pip install openpyxl  (mailx for emailing on RHEL).
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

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

from orchestrator.config.settings import load_config  # noqa: E402
from orchestrator.models import orm as M  # noqa: E402,F401  -- registers models
from orchestrator.models.database import Base  # noqa: E402,F401
from orchestrator.services.base_stats import resolve_base_jtls_by_cycle  # noqa: E402
from orchestrator.services.transaction_stats import (  # noqa: E402
    PROBE_LABEL,
    compare_label_stats,
    label_timeseries,
    pooled_label_stats,
)


# ---------------------------------------------------------------------------
# Style helpers
# ---------------------------------------------------------------------------

HEADER_FILL = PatternFill("solid", fgColor="305496")
HEADER_FONT = Font(color="FFFFFF", bold=True)
PASS_FILL = PatternFill("solid", fgColor="C6EFCE")
WARN_FILL = PatternFill("solid", fgColor="FFEB9C")
FAIL_FILL = PatternFill("solid", fgColor="FFC7CE")


def verdict_fill(verdict):
    if verdict is None:
        return None
    v = verdict.value if hasattr(verdict, "value") else str(verdict)
    if v == "passed":
        return PASS_FILL
    if v == "warning":
        return WARN_FILL
    if v == "failed":
        return FAIL_FILL
    return None


def passfail(passed):
    """Map a rule finding's boolean `passed` flag to (text, fill).

    Rule evaluations are serialized with a boolean `passed` (see
    comparison.py); there is no per-rule "verdict"/"observed" key. Returns
    empty text / no fill when the flag is missing so partial data still
    renders."""
    if passed is True:
        return "passed", PASS_FILL
    if passed is False:
        return "failed", FAIL_FILL
    return "", None


def iter_findings(comparisons):
    """Yield (comparison, evaluation dict) for every rule of every comparison."""
    for c in comparisons:
        rd = c.result_data or {}
        for e in (rd.get("rule_evaluations") or []):
            yield c, e


def write_header(ws, headers: list[str], row: int = 1):
    for c, h in enumerate(headers, start=1):
        cell = ws.cell(row=row, column=c, value=h)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = ws.cell(row=row + 1, column=1)


def autosize(ws, min_w: int = 10, max_w: int = 60):
    for col in ws.columns:
        col_letter = get_column_letter(col[0].column)
        longest = max(
            (len(str(c.value)) if c.value is not None else 0) for c in col
        )
        ws.column_dimensions[col_letter].width = max(min_w, min(longest + 2, max_w))


# ---------------------------------------------------------------------------
# Sheet builders
# ---------------------------------------------------------------------------

def _delta_pct(primary, compare):
    """Percent change of primary vs a comparison baseline. None when either
    side is missing or the baseline is zero."""
    if primary is None or compare in (None, 0):
        return None
    try:
        return round((primary - compare) / compare * 100.0, 2)
    except (TypeError, ZeroDivisionError):
        return None


def build_summary(ws, run, targets, verdict_counts, comparisons, compare_label=None):
    ws.title = "Summary"
    rows = [
        ("Run id", run.id),
        ("Name", run.name),
        ("Description", run.description),
        ("Test type", run.test_type.value if run.test_type else None),
        ("Lab", run.lab.name if run.lab else None),
        ("Scenario", run.scenario.name if run.scenario else None),
        ("Parent run id", run.parent_run_id),
        ("State", run.state.value if run.state else None),
        ("Verdict", run.verdict.value if run.verdict else None),
        ("Cycle count", run.cycle_count),
        ("Created", run.created_at),
        ("Started", run.started_at),
        ("Completed", run.completed_at),
        ("Targets", ", ".join(t.target.hostname for t in targets) if targets else None),
    ]
    if compare_label:
        rows.append(("Compared against", compare_label))
    rows += [
        ("", ""),
        ("Comparison verdicts", ""),
        ("  passed", verdict_counts.get("passed", 0)),
        ("  warning", verdict_counts.get("warning", 0)),
        ("  failed", verdict_counts.get("failed", 0)),
    ]
    for r, (k, v) in enumerate(rows, start=1):
        ws.cell(row=r, column=1, value=k).font = Font(bold=True)
        c = ws.cell(row=r, column=2, value=v)
        if k == "Verdict":
            f = verdict_fill(run.verdict)
            if f:
                c.fill = f
                c.font = Font(bold=True)

    # Policy Findings — every rule from every comparison, with pass/fail
    # visible here on the first sheet. Full per-rule detail (category, unit,
    # description) also lives on the Rule Evaluations sheet.
    r = len(rows) + 2
    ws.cell(row=r, column=1, value="Policy Findings").font = Font(bold=True, size=12)
    r += 1
    fnd_headers = ["target", "load_profile", "cycle", "rule",
                   "severity", "threshold", "observed", "pass/fail"]
    for col, h in enumerate(fnd_headers, start=1):
        cell = ws.cell(row=r, column=col, value=h)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
    r += 1
    for c, e in iter_findings(comparisons):
        ws.cell(row=r, column=1, value=c.target.hostname if c.target else None)
        ws.cell(row=r, column=2, value=c.load_profile.name if c.load_profile else None)
        ws.cell(row=r, column=3, value=c.cycle)
        ws.cell(row=r, column=4, value=e.get("rule_name") or e.get("template_key"))
        ws.cell(row=r, column=5, value=e.get("severity"))
        ws.cell(row=r, column=6, value=e.get("threshold"))
        ws.cell(row=r, column=7, value=e.get("actual_value"))
        text, fill = passfail(e.get("passed"))
        pf = ws.cell(row=r, column=8, value=text)
        if fill:
            pf.fill = fill
        r += 1
    autosize(ws)


def build_comparisons(ws, comparisons):
    ws.title = "Comparison Rows"
    headers = ["target", "load_profile", "cycle", "comparison_type",
               "verdict", "violation_count", "summary",
               "cpu_avg base / initial / Δ%",
               "cpu_p95 base / initial / Δ%",
               "cpu_p99 base / initial / Δ%",
               "cpu_max base / initial / Δ%",
               "throughput Δ%", "Cohen's d"]
    write_header(ws, headers)
    for row_idx, c in enumerate(comparisons, start=2):
        rd = c.result_data or {}
        def fmt(metric):
            m = rd.get(metric) or {}
            if not m:
                return ""
            return f"{m.get('base','-')} / {m.get('initial','-')} / {m.get('delta_pct','-')}"
        ws.cell(row=row_idx, column=1, value=c.target.hostname if c.target else None)
        ws.cell(row=row_idx, column=2, value=c.load_profile.name if c.load_profile else None)
        ws.cell(row=row_idx, column=3, value=c.cycle)
        ws.cell(row=row_idx, column=4, value=c.comparison_type)
        v_cell = ws.cell(row=row_idx, column=5, value=c.verdict.value if c.verdict else None)
        f = verdict_fill(c.verdict)
        if f:
            v_cell.fill = f
        ws.cell(row=row_idx, column=6, value=c.violation_count)
        ws.cell(row=row_idx, column=7, value=c.summary_text)
        ws.cell(row=row_idx, column=8, value=fmt("cpu_avg"))
        ws.cell(row=row_idx, column=9, value=fmt("cpu_p95"))
        ws.cell(row=row_idx, column=10, value=fmt("cpu_p99"))
        ws.cell(row=row_idx, column=11, value=fmt("cpu_max"))
        ws.cell(row=row_idx, column=12, value=rd.get("throughput_delta_pct"))
        ws.cell(row=row_idx, column=13, value=rd.get("cohens_d"))
    autosize(ws)


def build_rule_evaluations(ws, comparisons):
    ws.title = "Rule Evaluations"
    headers = ["target", "load_profile", "cycle", "rule", "category",
               "severity", "threshold", "observed", "unit", "pass/fail",
               "description"]
    write_header(ws, headers)
    row_idx = 2
    for c, e in iter_findings(comparisons):
        ws.cell(row=row_idx, column=1, value=c.target.hostname if c.target else None)
        ws.cell(row=row_idx, column=2, value=c.load_profile.name if c.load_profile else None)
        ws.cell(row=row_idx, column=3, value=c.cycle)
        ws.cell(row=row_idx, column=4, value=e.get("rule_name") or e.get("template_key"))
        ws.cell(row=row_idx, column=5, value=e.get("category"))
        ws.cell(row=row_idx, column=6, value=e.get("severity"))
        ws.cell(row=row_idx, column=7, value=e.get("threshold"))
        ws.cell(row=row_idx, column=8, value=e.get("actual_value"))
        ws.cell(row=row_idx, column=9, value=e.get("unit"))
        text, fill = passfail(e.get("passed"))
        v_cell = ws.cell(row=row_idx, column=10, value=text)
        if fill:
            v_cell.fill = fill
        ws.cell(row=row_idx, column=11, value=e.get("description"))
        row_idx += 1
    autosize(ws)


def build_execution_stats(ws, exec_results, compare_lookup=None, compare_label=None):
    ws.title = "Execution Stats"
    headers = ["server", "load_profile", "cycle", "status", "thread_count",
               "cpu_avg", "cpu_p50", "cpu_p95", "cpu_min", "cpu_max",
               "mem_avg", "jtl_total_requests", "jtl_total_errors",
               "jtl_success_rate_pct", "started_at", "completed_at"]
    lbl = compare_label or "compare"
    if compare_lookup is not None:
        # Side-by-side vs the comparison run, matched by (server, LP, cycle).
        headers += [f"cmp cpu_avg [{lbl}]", "Δ cpu_avg %",
                    "cmp cpu_p95", "Δ cpu_p95 %",
                    "cmp mem_avg", "Δ mem_avg %"]
    write_header(ws, headers)
    for r, e in enumerate(exec_results, start=2):
        ws.cell(row=r, column=1, value=e.server.hostname if e.server else None)
        ws.cell(row=r, column=2, value=e.load_profile.name if e.load_profile else None)
        ws.cell(row=r, column=3, value=e.cycle)
        ws.cell(row=r, column=4, value=e.status)
        ws.cell(row=r, column=5, value=e.thread_count)
        ws.cell(row=r, column=6, value=e.cpu_avg)
        ws.cell(row=r, column=7, value=e.cpu_p50)
        ws.cell(row=r, column=8, value=e.cpu_p95)
        ws.cell(row=r, column=9, value=e.cpu_min)
        ws.cell(row=r, column=10, value=e.cpu_max)
        ws.cell(row=r, column=11, value=e.mem_avg)
        ws.cell(row=r, column=12, value=e.jtl_total_requests)
        ws.cell(row=r, column=13, value=e.jtl_total_errors)
        ws.cell(row=r, column=14, value=e.jtl_success_rate_pct)
        ws.cell(row=r, column=15, value=e.started_at)
        ws.cell(row=r, column=16, value=e.completed_at)
        if compare_lookup is not None:
            key = (
                e.server.hostname if e.server else None,
                e.load_profile.name if e.load_profile else None,
                e.cycle,
            )
            ce = compare_lookup.get(key)
            ws.cell(row=r, column=17, value=ce.cpu_avg if ce else None)
            ws.cell(row=r, column=18, value=_delta_pct(e.cpu_avg, ce.cpu_avg if ce else None))
            ws.cell(row=r, column=19, value=ce.cpu_p95 if ce else None)
            ws.cell(row=r, column=20, value=_delta_pct(e.cpu_p95, ce.cpu_p95 if ce else None))
            ws.cell(row=r, column=21, value=ce.mem_avg if ce else None)
            ws.cell(row=r, column=22, value=_delta_pct(e.mem_avg, ce.mem_avg if ce else None))
    autosize(ws)


def build_transactions(ws, ws_chart, session, run, exec_results):
    """Per-operation transaction latency, base vs test, one block per server × LP.

    The JMeter label IS the emulator operation, so this is latency per business
    operation. Only `file` and `networkclient` do real work — every other op is
    a wall-clock-deadline loop whose latency cannot move regardless of the agent
    — so only those rows carry a meaningful delta. Rows are flagged accordingly
    rather than filtered, so nothing looks hidden.

    Raw samples are POOLED across cycles (not averaged), matching how the
    verdict pools cycles in services/comparison.py.
    """
    ws.title = "Transactions"
    headers = ["server", "load_profile", "operation", "real latency?",
               "base count", "test count",
               "base avg ms", "test avg ms", "Δ avg %",
               "base p95 ms", "test p95 ms", "Δ p95 %",
               "base p99 ms", "test p99 ms", "Δ p99 %",
               "base err %", "test err %", "Δ err pp"]
    write_header(ws, headers)

    groups: dict = {}
    for e in exec_results:
        groups.setdefault((e.server_id, e.load_profile_id), []).append(e)

    ws_chart.title = "Transaction Latency"
    row = 2
    chart_row = 1
    for (server_id, lp_id), rows_in_group in sorted(groups.items()):
        first = rows_in_group[0]
        server_name = first.server.hostname if first.server else str(server_id)
        lp_name = first.load_profile.name if first.load_profile else str(lp_id)
        target = next((t for t in run.targets if t.target_id == server_id), None)

        test_jtls = [r.jtl_path for r in rows_in_group if r.jtl_path]
        base_by_cycle = resolve_base_jtls_by_cycle(session, run, target, lp_id)
        base_jtls = [p for _c, p in sorted(base_by_cycle.items())]

        table = compare_label_stats(pooled_label_stats(base_jtls),
                                    pooled_label_stats(test_jtls))
        if not table:
            ws.cell(row=row, column=1, value=server_name)
            ws.cell(row=row, column=2, value=lp_name)
            ws.cell(row=row, column=3, value="(no JTL data)")
            row += 1
            continue

        for tr in table:
            b, t = tr.get("base"), tr.get("test")
            ws.cell(row=row, column=1, value=server_name)
            ws.cell(row=row, column=2, value=lp_name)
            label_cell = ws.cell(row=row, column=3, value=tr["label"])
            if tr["is_probe"]:
                label_cell.font = Font(bold=True)
            ws.cell(row=row, column=4,
                    value="yes — agent-sensitive" if tr["real_latency"]
                    else "no — deadline-pinned")
            ws.cell(row=row, column=5, value=b["count"] if b else None)
            ws.cell(row=row, column=6, value=t["count"] if t else None)
            for col, metric in ((7, "avg_ms"), (10, "p95_ms"), (13, "p99_ms")):
                ws.cell(row=row, column=col, value=b[metric] if b else None)
                ws.cell(row=row, column=col + 1, value=t[metric] if t else None)
                d = tr.get(f"delta_pct_{metric}")
                cell = ws.cell(row=row, column=col + 2, value=d)
                # Only colour the ops where a delta actually means something.
                if d is not None and tr["real_latency"]:
                    cell.fill = FAIL_FILL if d > 10 else (WARN_FILL if d > 5 else PASS_FILL)
            ws.cell(row=row, column=16, value=b["error_rate_percent"] if b else None)
            ws.cell(row=row, column=17, value=t["error_rate_percent"] if t else None)
            ws.cell(row=row, column=18, value=tr.get("delta_error_rate_pp"))
            row += 1
        row += 1  # blank line between groups

        # Latency-over-time chart for the probe op (first cycle of each side).
        chart_row = _write_transaction_chart(
            ws_chart, server_name, lp_name,
            base_jtls[0] if base_jtls else None,
            test_jtls[0] if test_jtls else None,
            chart_row,
        )

    autosize(ws)


def _write_transaction_chart(ws, server_name, lp_name, base_jtl, test_jtl, top_row):
    """Write per-minute p95 columns for the probe op and anchor a line chart.

    One block per (server, load profile), stacked vertically: data in columns
    A–C, chart anchored at column E of the same row. Returns the next free row.
    """
    base_series = label_timeseries(base_jtl, 60).get(PROBE_LABEL) if base_jtl else None
    test_series = label_timeseries(test_jtl, 60).get(PROBE_LABEL) if test_jtl else None
    if not test_series:
        return top_row

    title = f"{server_name} · {lp_name} · {PROBE_LABEL} p95 (ms)"
    ws.cell(row=top_row, column=1, value=title).font = Font(bold=True)
    hdr_row = top_row + 1
    for c, h in enumerate(["minute", "base p95 ms", "test p95 ms"], start=1):
        cell = ws.cell(row=hdr_row, column=c, value=h)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT

    base_by_t = dict(zip(base_series["t"], base_series["p95_ms"])) if base_series else {}
    test_by_t = dict(zip(test_series["t"], test_series["p95_ms"]))
    minutes = sorted(set(base_by_t) | set(test_by_t))
    for i, t in enumerate(minutes):
        ws.cell(row=hdr_row + 1 + i, column=1, value=int(t // 60))
        ws.cell(row=hdr_row + 1 + i, column=2, value=base_by_t.get(t))
        ws.cell(row=hdr_row + 1 + i, column=3, value=test_by_t.get(t))

    last_row = hdr_row + len(minutes)
    chart = LineChart()
    chart.title = title
    chart.y_axis.title = "p95 latency (ms)"
    chart.x_axis.title = "minute"
    chart.height, chart.width = 8, 16
    chart.add_data(Reference(ws, min_col=2, max_col=3,
                             min_row=hdr_row, max_row=last_row), titles_from_data=True)
    chart.set_categories(Reference(ws, min_col=1, min_row=hdr_row + 1, max_row=last_row))
    ws.add_chart(chart, ws.cell(row=top_row, column=5).coordinate)

    # Leave room for the chart itself (~17 rows tall) before the next block.
    return max(last_row, top_row + 17) + 2


def build_configuration(ws, run, targets, lps):
    ws.title = "Run Configuration"
    write_header(ws, ["Targets — server, snapshot, agent_set"])
    r = 2
    for t in targets:
        ws.cell(row=r, column=1, value=t.target.hostname if t.target else None)
        ws.cell(row=r, column=2, value=t.test_snapshot.name if t.test_snapshot else None)
        ws.cell(row=r, column=3, value=t.tested_agent.name if t.tested_agent else None)
        ws.cell(row=r, column=4, value=t.state.value if t.state else None)
        r += 1
    r += 1
    ws.cell(row=r, column=1, value="Load Profiles").font = Font(bold=True)
    r += 1
    for h, c in zip(["name", "cpu_min%", "cpu_max%", "duration_sec", "ramp_up_sec"], range(1, 6)):
        cell = ws.cell(row=r, column=c, value=h)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
    r += 1
    for lp in lps:
        ws.cell(row=r, column=1, value=lp.load_profile.name)
        ws.cell(row=r, column=2, value=lp.load_profile.target_cpu_range_min)
        ws.cell(row=r, column=3, value=lp.load_profile.target_cpu_range_max)
        ws.cell(row=r, column=4, value=lp.duration_sec or lp.load_profile.duration_sec)
        ws.cell(row=r, column=5, value=lp.ramp_up_sec or lp.load_profile.ramp_up_sec)
        r += 1
    autosize(ws)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def export(session: Session, run_id: int, out_path: Path,
           compare_run_id: int = None) -> dict:
    run = session.get(M.BaselineTestRunORM, run_id)
    if run is None:
        raise SystemExit(f"baseline_test_run id {run_id} not found")

    comparisons = (session.query(M.ComparisonResultORM)
                   .filter(M.ComparisonResultORM.baseline_test_run_id == run_id)
                   .order_by(M.ComparisonResultORM.target_id,
                             M.ComparisonResultORM.load_profile_id,
                             M.ComparisonResultORM.cycle).all())
    exec_results = (session.query(M.BaselineExecutionResultORM)
                    .filter(M.BaselineExecutionResultORM.baseline_test_run_id == run_id)
                    .order_by(M.BaselineExecutionResultORM.server_id,
                              M.BaselineExecutionResultORM.load_profile_id,
                              M.BaselineExecutionResultORM.cycle).all())
    targets = list(run.targets)
    lps = list(run.load_profiles)

    # Optional cross-test comparison: pull the 2nd run's execution stats and
    # key them by (server hostname, load_profile name, cycle) so the Execution
    # Stats sheet can show them side by side. Missing/mismatched run => ignored.
    compare_label = None
    compare_lookup = None
    if compare_run_id:
        cmp_run = session.get(M.BaselineTestRunORM, compare_run_id)
        if cmp_run is not None:
            compare_label = cmp_run.name or f"run #{cmp_run.id}"
            cmp_exec = (session.query(M.BaselineExecutionResultORM)
                        .filter(M.BaselineExecutionResultORM.baseline_test_run_id
                                == compare_run_id).all())
            compare_lookup = {}
            for ce in cmp_exec:
                key = (
                    ce.server.hostname if ce.server else None,
                    ce.load_profile.name if ce.load_profile else None,
                    ce.cycle,
                )
                compare_lookup[key] = ce

    verdict_counts: dict[str, int] = {}
    for c in comparisons:
        v = c.verdict.value if c.verdict else "none"
        verdict_counts[v] = verdict_counts.get(v, 0) + 1

    wb = Workbook()
    build_summary(wb.active, run, targets, verdict_counts, comparisons, compare_label)
    build_comparisons(wb.create_sheet(), comparisons)
    build_rule_evaluations(wb.create_sheet(), comparisons)
    build_execution_stats(wb.create_sheet(), exec_results,
                          compare_lookup, compare_label)
    build_transactions(wb.create_sheet(), wb.create_sheet(), session, run, exec_results)
    build_configuration(wb.create_sheet(), run, targets, lps)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return {
        "run_id": run.id,
        "name": run.name,
        "verdict": run.verdict.value if run.verdict else None,
        "comparisons": len(comparisons),
        "exec_results": len(exec_results),
        "verdict_counts": verdict_counts,
    }


def mail_file(path: Path, recipient: str, body: str) -> int:
    if not shutil.which("mail"):
        print("  [error] 'mail' not installed. sudo dnf install mailx",
              file=sys.stderr)
        return 1
    cmd = ["mail", "-s", f"Test results — {path.name}",
           "-a", str(path), recipient]
    print(f"# mailing -> {recipient}")
    print(f"  cmd: {' '.join(cmd)}")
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
    p.add_argument("run_id", type=int, help="baseline_test_run id")
    p.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--output", type=Path, default=None,
                   help="output xlsx path (default: orchestrator/docs/results-<run_id>-<ts>.xlsx)")
    p.add_argument("--compare-run", type=int, default=None,
                   help="2nd baseline_test_run id to show side by side in Execution Stats")
    p.add_argument("--email-to", default="rajesh.bhardwaj@fiserv.com",
                   help="recipient (default rajesh.bhardwaj@fiserv.com)")
    p.add_argument("--no-email", action="store_true", help="skip emailing")
    args = p.parse_args()

    if args.db_url:
        url = args.db_url
    else:
        cfg = load_config(args.config)
        url = cfg.database.url

    if args.output is None:
        ts = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
        args.output = REPO / "orchestrator" / "docs" / f"results-{args.run_id}-{ts}.xlsx"

    print(f"# DB     = {url.split('@')[-1] if '@' in url else url}")
    print(f"# run_id = {args.run_id}")
    print(f"# output = {args.output}")

    engine = create_engine(url)
    with Session(engine) as session:
        info = export(session, args.run_id, args.output,
                      compare_run_id=args.compare_run)

    size_kb = args.output.stat().st_size // 1024
    print(f"# wrote {args.output} ({size_kb} KB)")
    print(f"  verdict     : {info['verdict']}")
    print(f"  comparisons : {info['comparisons']}")
    print(f"  exec rows   : {info['exec_results']}")
    print(f"  counts      : {info['verdict_counts']}")

    if args.no_email or not args.email_to:
        return 0

    body = (
        f"Test results for run {info['run_id']} — {info['name']}\n\n"
        f"Verdict      : {info['verdict']}\n"
        f"Comparisons  : {info['comparisons']}\n"
        f"  passed     : {info['verdict_counts'].get('passed', 0)}\n"
        f"  warning    : {info['verdict_counts'].get('warning', 0)}\n"
        f"  failed     : {info['verdict_counts'].get('failed', 0)}\n"
        f"Execution rows: {info['exec_results']}\n\n"
        f"See attached spreadsheet for full breakdown:\n"
        f"  Sheet 1  Summary\n"
        f"  Sheet 2  Comparison Rows (per target × load profile)\n"
        f"  Sheet 3  Rule Evaluations (every rule per slot)\n"
        f"  Sheet 4  Execution Stats (per cycle)\n"
        f"  Sheet 5  Run Configuration\n"
    )
    return mail_file(args.output, args.email_to, body)


if __name__ == "__main__":
    sys.exit(main())
