"""Time-series chart + report-export endpoints for baseline test runs.

Reads stats files captured by the emulator (per-second CPU/mem/disk/net
samples plus per-process stats) and serves them as plottable series for
the results-page Charts tab. Also exposes the existing Excel exporter as
an HTTP download.

Stats file shape (see emulator/app/stats/collector.py):
    {
      "metadata": {...},
      "samples": [
        {
          "elapsed_sec": 0.0,
          "cpu_percent": 12.3, "memory_percent": 41.2,
          "memory_used_mb": ..., "disk_read_rate_mbps": ...,
          "network_sent_rate_mbps": ...,
          "process_stats": [{"name": "csagent", "pid": 1234,
                             "cpu_percent": 0.4, "memory_percent": 0.1,
                             "memory_rss_mb": 12.3}, ...]
        }, ...
      ],
      "summary": {...}
    }

Snapshot keys used by the manifest/data endpoints:
    "base"       — host-clean baseline stats (from compare_snapshot's
                   profile_data.stats_data)
    "agent:<id>" — initial stats from BaselineExecutionResult where
                   target.tested_agent_id == <id> (per server/cycle/LP)
    "initial"    — fallback when a target has no tested_agent_id
"""
from __future__ import annotations

import io
import json
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from orchestrator.models.database import get_session
from orchestrator.models.orm import (
    AgentDetectionRuleORM,
    AgentORM,
    BaselineExecutionResultORM,
    BaselineTestRunORM,
    BaselineTestRunTargetORM,
    LoadProfileORM,
    ServerORM,
    SubgroupAgentORM,
    TestBatchChildRunORM,
)
from orchestrator.services.agent_set_config import resolve_attribution_patterns
from orchestrator.services.base_stats import (
    resolve_base_jtls_by_cycle,
    resolve_base_stats_path,
)
from orchestrator.services.transaction_stats import (
    PROBE_LABEL,
    REAL_LATENCY_LABELS,
    compare_label_stats,
    label_timeseries,
    pooled_label_stats,
)
from orchestrator.services.auth import get_current_user


def _resolve_agent_patterns(
    session: Session, agent: AgentORM, server: ServerORM,
) -> tuple:
    """Report/dashboard ATTRIBUTION patterns for (agent, server.os).

    Thin wrapper over the single source of truth
    services.agent_set_config.resolve_attribution_patterns so the report and the
    verifier / pre-snapshot gate can never disagree. Kept under this name
    because api.default_charts imports it.
    """
    return resolve_attribution_patterns(session, agent, server)

router = APIRouter(
    prefix="/api/baseline-tests",
    tags=["baseline-charts"],
    dependencies=[Depends(get_current_user)],
)


SYSTEM_METRICS = [
    {"key": "cpu_percent",            "label": "CPU %",          "unit": "%",     "kinds": ["system", "agent", "process"]},
    {"key": "memory_percent",         "label": "Memory %",       "unit": "%",     "kinds": ["system", "agent", "process"]},
    {"key": "memory_used_mb",         "label": "Memory used",    "unit": "MB",    "kinds": ["system"]},
    {"key": "disk_read_rate_mbps",    "label": "Disk read",      "unit": "MB/s",  "kinds": ["system", "agent", "process"]},
    {"key": "disk_write_rate_mbps",   "label": "Disk write",     "unit": "MB/s",  "kinds": ["system", "agent", "process"]},
    {"key": "network_sent_rate_mbps", "label": "Network send",   "unit": "MB/s",  "kinds": ["system"]},
    {"key": "network_recv_rate_mbps", "label": "Network recv",   "unit": "MB/s",  "kinds": ["system"]},
]
# Per-process fields available in process_stats. Disk rate is per-process
# (io_counters delta); network stays system-only (psutil has no per-process
# network — would need nethogs/eBPF/ETW).
PROCESS_METRIC_FIELD = {
    "cpu_percent":          "cpu_percent",
    "memory_percent":       "memory_percent",
    "memory_rss_mb":        "memory_rss_mb",
    "disk_read_rate_mbps":  "disk_read_rate_mbps",
    "disk_write_rate_mbps": "disk_write_rate_mbps",
}


# ---------------------------------------------------------------------------
# Stats-file loader (cached per request — files are 100kB–10MB)
# ---------------------------------------------------------------------------
def _load_stats_file(path: Optional[str]) -> Optional[Dict[str, Any]]:
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        return None
    try:
        with p.open("r") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _downsample(xs: List[float], ys: List[float], max_points: int) -> tuple:
    n = len(xs)
    if n <= max_points or max_points <= 0:
        return xs, ys
    step = n / max_points
    out_x, out_y = [], []
    i = 0.0
    while int(i) < n:
        out_x.append(xs[int(i)])
        out_y.append(ys[int(i)])
        i += step
    return out_x, out_y


def _system_series(stats: Dict[str, Any], metric: str) -> tuple:
    samples = stats.get("samples") or []
    xs = [s.get("elapsed_sec", 0.0) for s in samples]
    ys = [s.get(metric) for s in samples]
    return xs, ys


def _agent_series(stats: Dict[str, Any], metric: str, patterns: List[str],
                  cpu_count: int = 1) -> tuple:
    """Sum metric across all processes whose name matches any pattern.

    For metric='cpu_percent', divides the summed per-process CPU by
    cpu_count to normalize to "% of host capacity" (0–100%). psutil
    reports per-process cpu_percent as a fraction of one core, so the
    raw sum can exceed 100% on multi-core hosts; this division puts it
    on the same scale as system-wide cpu_percent.

    Returns (xs, ys, matched_names).
    """
    field = PROCESS_METRIC_FIELD.get(metric)
    if field is None:
        return [], [], []
    compiled = []
    for pat in patterns or []:
        try:
            compiled.append(re.compile(pat))
        except re.error:
            continue
    samples = stats.get("samples") or []
    divisor = cpu_count if metric == "cpu_percent" and cpu_count > 0 else 1
    xs, ys = [], []
    matched: set = set()
    for s in samples:
        xs.append(s.get("elapsed_sec", 0.0))
        total = 0.0
        for ps in s.get("process_stats", []) or []:
            name = ps.get("name") or ""
            if any(c.search(name) for c in compiled):
                total += ps.get(field, 0.0) or 0.0
                matched.add(name)
        ys.append(round(total / divisor, 3))
    return xs, ys, sorted(matched)


def _process_series(stats: Dict[str, Any], metric: str, process_name: str,
                    cpu_count: int = 1) -> tuple:
    """Per-PID series; if multiple PIDs share a name, sums them.

    Same cpu_percent normalization as _agent_series.
    """
    field = PROCESS_METRIC_FIELD.get(metric)
    if field is None:
        return [], []
    divisor = cpu_count if metric == "cpu_percent" and cpu_count > 0 else 1
    samples = stats.get("samples") or []
    xs, ys = [], []
    for s in samples:
        xs.append(s.get("elapsed_sec", 0.0))
        total = 0.0
        for ps in s.get("process_stats", []) or []:
            if (ps.get("name") or "") == process_name:
                total += ps.get(field, 0.0) or 0.0
        ys.append(round(total / divisor, 3))
    return xs, ys


# ---------------------------------------------------------------------------
# Manifest — what the user can pick from in the chart UI
# ---------------------------------------------------------------------------
@router.get("/{run_id}/timeseries/manifest")
def get_timeseries_manifest(run_id: int, session: Session = Depends(get_session)):
    run = session.get(BaselineTestRunORM, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Baseline test run not found")

    targets = list(run.targets)
    exec_rows = (session.query(BaselineExecutionResultORM)
                 .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id)
                 .all())

    server_ids = sorted({t.target_id for t in targets})
    servers = (session.query(ServerORM)
               .filter(ServerORM.id.in_(server_ids)).all()) if server_ids else []
    server_payload = [
        {
            "id": s.id,
            "hostname": s.hostname,
            "os_family": s.os_family.value if s.os_family else None,
            "os_vendor_family": s.os_vendor_family,
        }
        for s in servers
    ]
    target_os_families = sorted({s.os_family.value for s in servers if s.os_family})

    lp_ids = sorted({e.load_profile_id for e in exec_rows})
    lps = (session.query(LoadProfileORM)
           .filter(LoadProfileORM.id.in_(lp_ids)).all()) if lp_ids else []
    lp_payload = [{"id": lp.id, "name": lp.name} for lp in lps]

    cycles = sorted({e.cycle for e in exec_rows if e.cycle is not None})

    # Snapshot kinds are now just "base" (clean stats from compare snapshot)
    # and "initial" (with-agent stats from BaselineExecutionResult). Agent
    # selection is decoupled — the user picks an agent independently and
    # the data endpoint sums process_stats matching that agent's patterns
    # from whichever snapshot was selected.
    snapshots: List[Dict[str, Any]] = []
    if any(t.compare_snapshot_id for t in targets):
        snapshots.append({"key": "base", "label": "Base (clean snapshot)"})
    if exec_rows:
        snapshots.append({"key": "initial", "label": "Initial (with agent)"})

    # Scope the agent list strictly to this run:
    #   (a) agents in any AgentSet linked via TestBatchChildRunORM
    #   (b) tested_agent_id on any BaselineTestRunTargetORM in this run
    # Agents only present in the global Agents table but not used by this
    # test are intentionally omitted — the chart UI must not offer agents
    # that wouldn't appear in this test's stats.
    set_agent_ids: set = set()
    child_runs = (session.query(TestBatchChildRunORM)
                  .filter(TestBatchChildRunORM.baseline_test_run_id == run_id).all())
    if child_runs:
        agent_set_ids = [c.agent_set_id for c in child_runs]
        set_links = (session.query(SubgroupAgentORM)
                     .filter(SubgroupAgentORM.subgroup_def_id.in_(agent_set_ids)).all())
        set_agent_ids.update(link.agent_id for link in set_links)
    target_agent_ids = {t.tested_agent_id for t in targets if t.tested_agent_id}
    scoped_agent_ids = sorted(set_agent_ids | target_agent_ids)

    agents = (session.query(AgentORM)
              .filter(AgentORM.id.in_(scoped_agent_ids))
              .order_by(AgentORM.name).all()) if scoped_agent_ids else []
    detection_rules = (session.query(AgentDetectionRuleORM)
                       .filter(AgentDetectionRuleORM.agent_id.in_(scoped_agent_ids))
                       .all()) if scoped_agent_ids else []
    rules_by_agent: Dict[int, List[AgentDetectionRuleORM]] = {}
    for r in detection_rules:
        rules_by_agent.setdefault(r.agent_id, []).append(r)

    agent_payload = []
    for a in agents:
        # Bundle per-OS patterns from AgentDetectionRuleORM. For each OS
        # family in the run, find rules whose os_regex matches that OS
        # and collect their service_regex values. Falls back to the flat
        # process_patterns list when no detection rule covers that OS.
        os_patterns: Dict[str, List[str]] = {}
        for os_fam in target_os_families:
            matched: List[str] = []
            for rule in rules_by_agent.get(a.id, []):
                try:
                    rx = re.compile(rule.os_regex, re.IGNORECASE)
                except re.error:
                    continue
                if rx.search(os_fam) and rule.service_regex:
                    matched.append(rule.service_regex)
            os_patterns[os_fam] = matched or list(a.process_patterns or [])
        any_patterns = any(os_patterns.values()) or bool(a.process_patterns)
        agent_payload.append({
            "id": a.id,
            "name": a.name,
            "process_patterns": a.process_patterns or [],
            "os_patterns": os_patterns,
            "has_patterns": any_patterns,
        })

    # Discovered process names — peek at the first available stats file to
    # populate the process drill-down dropdown without forcing the user
    # to type names. Cheap because we only read one file.
    discovered_processes: List[str] = []
    for e in exec_rows:
        stats = _load_stats_file(e.stats_path)
        if stats:
            seen = set()
            for s in (stats.get("samples") or [])[:5]:
                for ps in s.get("process_stats", []) or []:
                    nm = ps.get("name")
                    if nm and nm not in seen:
                        seen.add(nm)
                        discovered_processes.append(nm)
            break

    return {
        "run_id": run_id,
        "test_type": run.test_type.value if run.test_type else None,
        "servers": server_payload,
        "load_profiles": lp_payload,
        "cycles": cycles,
        "snapshots": snapshots,
        "agents": agent_payload,
        "target_os_families": target_os_families,
        "metrics": SYSTEM_METRICS,
        "discovered_processes": discovered_processes,
    }


# ---------------------------------------------------------------------------
# Data — return one or more series
# ---------------------------------------------------------------------------
@router.get("/{run_id}/timeseries/data")
def get_timeseries_data(
    run_id: int,
    server_id: int = Query(..., description="Target server id"),
    load_profile_id: int = Query(..., description="Load profile id"),
    cycle: int = Query(..., description="Cycle number"),
    snapshot_key: str = Query(..., description="'base' | 'initial'"),
    metric: str = Query(..., description="Metric key (cpu_percent, etc.)"),
    series_kind: str = Query("system", description="'system' | 'agent' | 'process'"),
    agent_id: Optional[int] = Query(None, description="Required when series_kind='agent'"),
    process_name: Optional[str] = Query(None, description="Required when series_kind='process'"),
    max_points: int = Query(1500, ge=10, le=10000),
    compare_run_id: Optional[int] = Query(
        None, description="Optional 2nd run to overlay the SAME agent series from "
                          "(must share the base; only applies to series_kind='agent')"),
    session: Session = Depends(get_session),
):
    run = session.get(BaselineTestRunORM, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Baseline test run not found")

    target = (session.query(BaselineTestRunTargetORM)
              .filter(BaselineTestRunTargetORM.baseline_test_run_id == run_id,
                      BaselineTestRunTargetORM.target_id == server_id)
              .first())
    if not target:
        raise HTTPException(status_code=404, detail="Target not found in this run")

    server_obj = session.get(ServerORM, server_id)
    server_name = server_obj.hostname if server_obj else f"#{server_id}"
    lp_obj = session.get(LoadProfileORM, load_profile_id)
    lp_name = lp_obj.name if lp_obj else f"LP#{load_profile_id}"
    cpu_count = (server_obj.hardware_profile.cpu_count
                 if server_obj and server_obj.hardware_profile
                 and server_obj.hardware_profile.cpu_count else 1)

    # Resolve stats file path based on snapshot_key
    stats_path: Optional[str] = None
    if snapshot_key == "base":
        # Prefer the parent OS test's own execution results (per-run,
        # collision-free) over snapshot_profile_data, which is keyed by snapshot
        # only and can hold the wrong base run after a re-run overwrote it.
        # See services/base_stats.
        stats_path = resolve_base_stats_path(
            session, run, target, load_profile_id, cycle)
        if stats_path is None and not target.compare_snapshot_id:
            raise HTTPException(status_code=404,
                detail="Run has no base/compare data")
    else:
        # 'initial' or 'agent:<id>' both point to the BaselineExecutionResult
        # row for this (run, server, lp, cycle). We don't filter by agent_id
        # because each (server, cycle) has at most one execution row.
        er = (session.query(BaselineExecutionResultORM)
              .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id,
                      BaselineExecutionResultORM.server_id == server_id,
                      BaselineExecutionResultORM.load_profile_id == load_profile_id,
                      BaselineExecutionResultORM.cycle == cycle)
              .first())
        if er:
            stats_path = er.stats_path

    stats = _load_stats_file(stats_path)
    if stats is None:
        return {"series": [], "warning": f"No stats file for snapshot={snapshot_key} server={server_id} cycle={cycle} lp={load_profile_id}"}

    matched_processes: List[str] = []
    pattern_source: Optional[str] = None
    patterns_used: List[str] = []
    if series_kind == "system":
        xs, ys = _system_series(stats, metric)
    elif series_kind == "agent":
        if agent_id is None:
            raise HTTPException(status_code=400,
                detail="series_kind='agent' requires agent_id")
        agent = session.get(AgentORM, agent_id)
        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent #{agent_id} not found")
        patterns_used, pattern_source = _resolve_agent_patterns(session, agent, server_obj)
        xs, ys, matched_processes = _agent_series(
            stats, metric, patterns_used, cpu_count)
    elif series_kind == "process":
        if not process_name:
            raise HTTPException(status_code=400,
                detail="series_kind='process' requires process_name")
        xs, ys = _process_series(stats, metric, process_name, cpu_count)
        matched_processes = [process_name]
    else:
        raise HTTPException(status_code=400, detail=f"Unknown series_kind: {series_kind}")

    xs, ys = _downsample(xs, ys, max_points)

    metric_meta = next((m for m in SYSTEM_METRICS if m["key"] == metric), {})
    label_bits = [server_name, f"LP:{lp_name}", f"cycle {cycle}", snapshot_key]
    if series_kind == "process" and process_name:
        label_bits.append(f"proc:{process_name}")
    elif series_kind == "agent" and agent_id is not None:
        a = session.get(AgentORM, agent_id)
        label_bits.append(f"agent:{a.name if a else agent_id}")

    series_list = [{
        "id": "-".join(label_bits + [metric]),
        "label": " · ".join(label_bits + [metric_meta.get("label", metric)]),
        "metric": metric,
        "unit": metric_meta.get("unit", ""),
        "snapshot_key": snapshot_key,
        "series_kind": series_kind,
        "process_name": process_name,
        "server_id": server_id,
        "cycle": cycle,
        "load_profile_id": load_profile_id,
        "x": xs,
        "y": ys,
        "sample_count": len(xs),
        "matched_processes": matched_processes,
        "server_name": server_name,
        "lp_name": lp_name,
        "cpu_count": cpu_count,
        "pattern_source": pattern_source,
        "patterns_used": patterns_used,
        "server_os_family": (server_obj.os_family.value
                             if server_obj and server_obj.os_family else None),
    }]

    # --- optional cross-test overlay: the SAME agent series from another run ---
    # Only for agent series (base/system are the shared common base). The 2nd run
    # must be comparable (same base + primary agent), enforced via default_charts.
    if compare_run_id is not None and series_kind == "agent" and agent_id is not None:
        from orchestrator.api.default_charts import _comparable_runs, _run_label
        if compare_run_id in {r.id for r in _comparable_runs(session, run)}:
            cmp_er = (session.query(BaselineExecutionResultORM)
                      .filter(BaselineExecutionResultORM.baseline_test_run_id == compare_run_id,
                              BaselineExecutionResultORM.server_id == server_id,
                              BaselineExecutionResultORM.load_profile_id == load_profile_id,
                              BaselineExecutionResultORM.cycle == cycle)
                      .first())
            cmp_stats = _load_stats_file(cmp_er.stats_path) if cmp_er else None
            if cmp_stats is not None:
                cxs, cys, cmatched = _agent_series(
                    cmp_stats, metric, patterns_used, cpu_count)
                cxs, cys = _downsample(cxs, cys, max_points)
                cmp_run = session.get(BaselineTestRunORM, compare_run_id)
                cmp_label = _run_label(session, cmp_run) if cmp_run else f"run #{compare_run_id}"
                series_list.append({
                    "id": f"cmp{compare_run_id}-" + "-".join(label_bits + [metric]),
                    "label": " · ".join(label_bits + [metric_meta.get("label", metric)])
                             + f" · [{cmp_label}]",
                    "metric": metric, "unit": metric_meta.get("unit", ""),
                    "snapshot_key": snapshot_key, "series_kind": "agent",
                    "process_name": None, "server_id": server_id, "cycle": cycle,
                    "load_profile_id": load_profile_id, "x": cxs, "y": cys,
                    "sample_count": len(cxs), "matched_processes": cmatched,
                    "server_name": server_name, "lp_name": lp_name,
                    "cpu_count": cpu_count, "pattern_source": pattern_source,
                    "patterns_used": patterns_used,
                    "compare": True, "compare_run_id": compare_run_id,
                    "server_os_family": (server_obj.os_family.value
                                         if server_obj and server_obj.os_family else None),
                })

    return {"series": series_list}


# ---------------------------------------------------------------------------
# Transactions — per-operation (per-JTL-label) latency, base vs test
# ---------------------------------------------------------------------------
@router.get("/{run_id}/transactions")
def get_transaction_stats(
    run_id: int,
    server_id: int = Query(..., description="Target server id"),
    load_profile_id: int = Query(..., description="Load profile id"),
    cycle: Optional[int] = Query(
        None, description="Cycle number. Omit to pool the raw samples of every cycle "
                          "(matches how the verdict pools cycles)."),
    bucket_sec: int = Query(60, ge=5, le=600, description="Chart bucket size in seconds"),
    session: Session = Depends(get_session),
):
    """Per-operation transaction latency for one (server, load profile).

    The JMeter label is the emulator op type, so this is latency per business
    operation. Only `file` and `networkclient` do real (non-deadline-pinned)
    work — the other ops are reported for completeness but their latency cannot
    move no matter what the agent does. See services/transaction_stats.py.
    """
    run = session.get(BaselineTestRunORM, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Baseline test run not found")

    target = next((t for t in run.targets if t.target_id == server_id), None)
    server_obj = session.get(ServerORM, server_id)
    lp = session.get(LoadProfileORM, load_profile_id)

    q = (session.query(BaselineExecutionResultORM)
         .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id,
                 BaselineExecutionResultORM.server_id == server_id,
                 BaselineExecutionResultORM.load_profile_id == load_profile_id))
    if cycle is not None:
        q = q.filter(BaselineExecutionResultORM.cycle == cycle)
    exec_rows = q.order_by(BaselineExecutionResultORM.cycle).all()

    test_jtls = [r.jtl_path for r in exec_rows if r.jtl_path]
    cycles_used = [r.cycle for r in exec_rows if r.jtl_path]

    base_by_cycle = resolve_base_jtls_by_cycle(session, run, target, load_profile_id)
    if cycle is not None and base_by_cycle:
        # Exact cycle if captured, else the lowest — base data is often captured
        # once and reused across cycles (same policy as resolve_base_stats_path).
        chosen = base_by_cycle.get(cycle) or base_by_cycle[min(base_by_cycle)]
        base_jtls = [chosen]
    else:
        base_jtls = [p for _c, p in sorted(base_by_cycle.items())]

    base_stats = pooled_label_stats(base_jtls)
    test_stats = pooled_label_stats(test_jtls)

    notes: List[str] = []
    if not test_jtls:
        notes.append("No JTL recorded for this run / server / load profile.")
    if not base_jtls:
        notes.append("No base JTL available — deltas cannot be computed.")
    missing = [p for p in test_jtls + base_jtls if p and not Path(p).exists()]
    if missing:
        notes.append(f"{len(missing)} JTL file(s) referenced in the DB are missing on disk.")

    # Chart series only for the ops whose latency is real; charting a
    # deadline-pinned op would draw a flat line and invite a wrong conclusion.
    series: Dict[str, Dict[str, Any]] = {}
    base_series = label_timeseries(base_jtls[0], bucket_sec) if base_jtls else {}
    test_series = label_timeseries(test_jtls[0], bucket_sec) if test_jtls else {}
    for label in REAL_LATENCY_LABELS:
        if label in base_series or label in test_series:
            series[label] = {
                "base": base_series.get(label),
                "test": test_series.get(label),
            }

    return {
        "run_id": run_id,
        "server_id": server_id,
        "server_name": server_obj.hostname if server_obj else str(server_id),
        "load_profile_id": load_profile_id,
        "load_profile_name": lp.name if lp else str(load_profile_id),
        "cycle": cycle,
        "cycles_used": cycles_used,
        "pooled": cycle is None,
        "bucket_sec": bucket_sec,
        "base_available": bool(base_jtls),
        "real_latency_labels": list(REAL_LATENCY_LABELS),
        "probe_label": PROBE_LABEL,
        "rows": compare_label_stats(base_stats, test_stats),
        "series": series,
        "series_note": ("Chart shows cycle "
                        f"{cycles_used[0] if cycles_used else '?'} only; the table pools "
                        "all cycles." if cycle is None and len(cycles_used) > 1 else None),
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# Excel report download (delegates to setup/export_results.py)
# ---------------------------------------------------------------------------
@router.get("/{run_id}/export.xlsx")
def export_results_xlsx(
    run_id: int,
    compare_run_id: Optional[int] = Query(
        None, description="Optional 2nd run to show side by side in Execution Stats "
        "(same base + primary agent — see /comparable-runs)."),
    session: Session = Depends(get_session),
):
    run = session.get(BaselineTestRunORM, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Baseline test run not found")

    # Import here so the heavy openpyxl dep isn't loaded for non-export traffic.
    import importlib.util
    repo_root = Path(__file__).resolve().parents[4]
    export_script = repo_root / "setup" / "export_results.py"
    if not export_script.exists():
        raise HTTPException(status_code=500,
            detail=f"Exporter not found at {export_script}")
    spec = importlib.util.spec_from_file_location("export_results", export_script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]

    with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
        out_path = Path(tmp.name)
    try:
        mod.export(session, run_id, out_path, compare_run_id=compare_run_id)
        data = out_path.read_bytes()
    finally:
        try:
            out_path.unlink()
        except OSError:
            pass

    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", (run.name or f"run-{run_id}"))
    cmp_suffix = f"-vs-{compare_run_id}" if compare_run_id else ""
    filename = f"results-{run_id}-{safe_name}{cmp_suffix}.xlsx"
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
