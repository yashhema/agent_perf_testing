"""Default Charts tab for baseline test runs.

Per-(server x load-profile) chart with a fixed set of series:
    1. System stats — base snapshot          (mean across cycles)
    2. System stats — initial (with-agent)   (mean across cycles)
    3. One series per agent on the run       (mean across cycles, summed
                                              across PIDs that match the
                                              agent's process_patterns)

Two outputs per chart:
    - chart series   : mean-of-cycles, 1-second buckets — clean visual.
    - stats table    : Avg / P50 / P75 / P95 / Max / Cycles / Worst cycle max
                       computed on POOLED RAW SAMPLES across all cycles
                       (matches the verdict logic in services/comparison.py
                       which pools cycles before computing Cohen's d).

Endpoints (all under /api/baseline-tests/{run_id}/default-charts):
    GET  /manifest                  — pickers
    GET  /data                      — one chart (4+ series + stats)
    POST /email                     — build xlsx + mailx
    GET  /export.xlsx               — download xlsx without emailing
"""
from __future__ import annotations

import importlib.util
import io
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from orchestrator.api.timeseries import (
    PROCESS_METRIC_FIELD,
    SYSTEM_METRICS,
    _load_stats_file,
    _resolve_agent_patterns,
)
from orchestrator.models.database import get_session
from orchestrator.models.orm import (
    AgentORM,
    BaselineExecutionResultORM,
    BaselineTestRunORM,
    BaselineTestRunTargetORM,
    LoadProfileORM,
    ServerORM,
    SubgroupAgentORM,
    TestBatchChildRunORM,
    TestBatchServerSnapshotStatusORM,
)
from orchestrator.services.auth import get_current_user
from orchestrator.services.base_stats import resolve_base_stats_by_cycle

router = APIRouter(
    prefix="/api/baseline-tests",
    tags=["default-charts"],
    dependencies=[Depends(get_current_user)],
)


# ---------------------------------------------------------------------------
# Sample extraction helpers
# ---------------------------------------------------------------------------
def _system_samples(stats: Dict[str, Any], metric: str) -> List[Tuple[float, float]]:
    out: List[Tuple[float, float]] = []
    for s in stats.get("samples") or []:
        v = s.get(metric)
        if v is None:
            continue
        out.append((float(s.get("elapsed_sec", 0.0)), float(v)))
    return out


def _agent_samples(stats: Dict[str, Any], metric: str, patterns: List[str],
                   cpu_count: int) -> List[Tuple[float, float]]:
    """Per-second points: sum of metric across PIDs matching any pattern.

    For cpu_percent, divides the per-process sum by cpu_count to put it on
    the same 0-100% host-capacity scale as system cpu_percent.
    """
    field = PROCESS_METRIC_FIELD.get(metric)
    if field is None or not patterns:
        return []
    compiled = []
    for pat in patterns:
        try:
            compiled.append(re.compile(pat))
        except re.error:
            continue
    if not compiled:
        return []
    divisor = cpu_count if metric == "cpu_percent" and cpu_count > 0 else 1
    out: List[Tuple[float, float]] = []
    for s in stats.get("samples") or []:
        total = 0.0
        for ps in s.get("process_stats", []) or []:
            name = ps.get("name") or ""
            if any(c.search(name) for c in compiled):
                total += ps.get(field, 0.0) or 0.0
        out.append((float(s.get("elapsed_sec", 0.0)), total / divisor))
    return out


def _bucket_mean(per_cycle: List[List[Tuple[float, float]]]) -> Tuple[List[float], List[float]]:
    """Mean across cycles, 1-second buckets, returns (xs, ys).

    Each input cycle is a list of (elapsed_sec, value). Buckets are aligned
    to integer seconds; missing seconds in a cycle are simply not counted.
    """
    sums: Dict[int, float] = defaultdict(float)
    counts: Dict[int, int] = defaultdict(int)
    for cycle in per_cycle:
        seen: set = set()
        for x, y in cycle:
            b = int(x)
            if b in seen:
                continue  # one sample per bucket per cycle
            seen.add(b)
            sums[b] += y
            counts[b] += 1
    if not sums:
        return [], []
    xs = sorted(sums.keys())
    ys = [round(sums[b] / counts[b], 3) for b in xs]
    return [float(x) for x in xs], ys


def _percentile(sorted_vals: List[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return sorted_vals[f]
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def _pooled_stats(per_cycle: List[List[Tuple[float, float]]]) -> Dict[str, Any]:
    """Stats on raw samples pooled across cycles, plus worst-cycle-max."""
    pooled: List[float] = []
    per_cycle_max: List[float] = []
    cycles_with_data = 0
    for cyc in per_cycle:
        ys = [y for _, y in cyc]
        if not ys:
            continue
        cycles_with_data += 1
        pooled.extend(ys)
        per_cycle_max.append(max(ys))
    if not pooled:
        return {"n": 0, "cycles": 0, "avg": None, "p50": None, "p75": None,
                "p95": None, "p99": None, "max": None, "worst_cycle_max": None}
    pooled.sort()
    return {
        "n": len(pooled),
        "cycles": cycles_with_data,
        "avg": round(sum(pooled) / len(pooled), 3),
        "p50": round(_percentile(pooled, 50), 3),
        "p75": round(_percentile(pooled, 75), 3),
        "p95": round(_percentile(pooled, 95), 3),
        "p99": round(_percentile(pooled, 99), 3),
        "max": round(pooled[-1], 3),
        "worst_cycle_max": round(max(per_cycle_max), 3) if per_cycle_max else None,
    }


# ---------------------------------------------------------------------------
# Data assembly — used by both the API and the Excel exporter
# ---------------------------------------------------------------------------
def _scoped_agent_ids(session: Session, run_id: int,
                      targets: List[BaselineTestRunTargetORM]) -> List[int]:
    set_agent_ids: set = set()
    child_runs = (session.query(TestBatchChildRunORM)
                  .filter(TestBatchChildRunORM.baseline_test_run_id == run_id).all())
    if child_runs:
        agent_set_ids = [c.agent_set_id for c in child_runs]
        set_links = (session.query(SubgroupAgentORM)
                     .filter(SubgroupAgentORM.subgroup_def_id.in_(agent_set_ids)).all())
        set_agent_ids.update(link.agent_id for link in set_links)
    target_agent_ids = {t.tested_agent_id for t in targets if t.tested_agent_id}
    return sorted(set_agent_ids | target_agent_ids)


# ---------------------------------------------------------------------------
# Cross-test comparison (version-to-version) — requires a COMMON BASE
# ---------------------------------------------------------------------------
# Two tests are comparable only when they share the same OS baseline (common
# base) AND the same primary agent. In the schema that is: same parent_run_id
# (the OS parent test, whose baseline snapshot is the shared "System (base)")
# and same main_agent_id. The base is shown once; the other test's AGENT series
# are ADDED alongside so you see base + Agent(run A) + Agent(run B).
def _run_version_label(session: Session, run: BaselineTestRunORM) -> Optional[str]:
    """Best-effort installed package version of the run's primary agent, for a
    'v1 vs v2' label. Resolved via the grouped test's snapshot-status rows.
    Returns None if not resolvable."""
    if run.main_agent_id is None:
        return None
    link = (session.query(TestBatchChildRunORM)
            .filter(TestBatchChildRunORM.baseline_test_run_id == run.id).first())
    if link is None:
        return None
    rows = (session.query(TestBatchServerSnapshotStatusORM)
            .filter(TestBatchServerSnapshotStatusORM.batch_id == link.batch_id,
                    TestBatchServerSnapshotStatusORM.agent_set_id == link.agent_set_id)
            .all())
    key = str(run.main_agent_id)
    for r in rows:
        ipv = r.installed_package_versions or {}
        entry = ipv.get(key) if isinstance(ipv, dict) else None
        if entry and entry.get("version"):
            return str(entry["version"])
    return None


def _run_label(session: Session, run: BaselineTestRunORM) -> str:
    ver = _run_version_label(session, run)
    base = run.name or f"run #{run.id}"
    return f"{base} (v: {ver})" if ver else base


def _comparable_runs(session: Session, run: BaselineTestRunORM) -> List[BaselineTestRunORM]:
    """Runs sharing this run's COMMON BASE (same parent_run_id) and same primary
    agent (main_agent_id), excluding itself. Empty when the run has no common
    base to anchor a comparison."""
    if run.parent_run_id is None or run.main_agent_id is None:
        return []
    return (session.query(BaselineTestRunORM)
            .filter(BaselineTestRunORM.id != run.id,
                    BaselineTestRunORM.parent_run_id == run.parent_run_id,
                    BaselineTestRunORM.main_agent_id == run.main_agent_id)
            .order_by(BaselineTestRunORM.created_at).all())


def _append_compare_series(session: Session, chart: Dict[str, Any],
                           compare_run_id: int, server: ServerORM,
                           lp: LoadProfileORM, metric: str,
                           include_cycles: bool = False,
                           include_system: bool = False) -> None:
    """Append the compare run's AGENT series (relabeled) to an existing chart.

    The base ('System (base)') is common, so it is never duplicated. The
    compare run's own SYSTEM (test) series is appended only when
    ``include_system`` is True (used by the Excel export so it can show
    comver_system); the live UI keeps its original agent-only overlay. Mutates
    chart."""
    cmp_run = session.get(BaselineTestRunORM, compare_run_id)
    if cmp_run is None:
        return
    cmp_agent_ids = _scoped_agent_ids(session, compare_run_id, list(cmp_run.targets))
    cmp_agents = (session.query(AgentORM)
                  .filter(AgentORM.id.in_(cmp_agent_ids))
                  .order_by(AgentORM.name).all()) if cmp_agent_ids else []
    cmp_chart = _build_chart(session, compare_run_id, server, lp, metric,
                             cmp_agents, include_cycles=include_cycles)
    label = _run_label(session, cmp_run)
    appended = 0
    for s in cmp_chart["series"]:
        is_cmp_system = s.get("key") == "system_test"
        if not s.get("agent_id") and not (include_system and is_cmp_system):
            continue  # agent series always; compare system only when asked
        s2 = dict(s)
        if is_cmp_system:
            s2["key"] = "comver_system"
            s2["label"] = f"System · [{label}]"
        else:
            s2["key"] = f"cmp{compare_run_id}_{s2['key']}"
            s2["label"] = f"{s2['label']} · [{label}]"
        s2["compare"] = True
        s2["compare_run_id"] = compare_run_id
        s2["compare_run_label"] = label
        chart["series"].append(s2)
        appended += 1
    chart["compare_run"] = {"id": compare_run_id, "label": label,
                            "series_added": appended}


def _resolve_base_stats_paths(session: Session,
                              run: Optional[BaselineTestRunORM],
                              target: BaselineTestRunTargetORM,
                              load_profile_id: int) -> Dict[int, str]:
    """Cycle -> base stats path for one target's base.

    Prefers the parent OS test's own execution results (per-run, collision-free)
    over the shared snapshot_profile_data, which is keyed by snapshot only and
    can hold the WRONG base run's data after a re-run overwrote it. See
    services/base_stats.resolve_base_stats_by_cycle.
    """
    return resolve_base_stats_by_cycle(session, run, target, load_profile_id)


def _resolve_initial_stats_paths(session: Session, run_id: int, server_id: int,
                                 load_profile_id: int) -> Dict[int, str]:
    rows = (session.query(BaselineExecutionResultORM)
            .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id,
                    BaselineExecutionResultORM.server_id == server_id,
                    BaselineExecutionResultORM.load_profile_id == load_profile_id)
            .all())
    return {r.cycle: r.stats_path for r in rows if r.stats_path}


def _build_chart(session: Session, run_id: int, server: ServerORM,
                 lp: LoadProfileORM, metric: str,
                 agents: List[AgentORM],
                 include_cycles: bool = False) -> Dict[str, Any]:
    """Assemble one chart's series + stats for (server, load_profile, metric).

    When ``include_cycles`` is True, each series additionally carries a
    ``cycles`` list — one entry per cycle with that cycle's own
    ``{cycle, x, y, stats}`` (x/y bucketed for the single cycle, stats
    computed on that cycle's raw samples). This is opt-in so the existing
    API endpoint and live UI (which only want the mean-of-cycles view)
    keep their original payload shape.
    """
    target = (session.query(BaselineTestRunTargetORM)
              .filter(BaselineTestRunTargetORM.baseline_test_run_id == run_id,
                      BaselineTestRunTargetORM.target_id == server.id)
              .first())
    cpu_count = (server.hardware_profile.cpu_count
                 if server.hardware_profile and server.hardware_profile.cpu_count
                 else 1)

    run = session.get(BaselineTestRunORM, run_id)
    base_paths = _resolve_base_stats_paths(session, run, target, lp.id) if target else {}
    initial_paths = _resolve_initial_stats_paths(session, run_id, server.id, lp.id)

    # Cycle list = union of cycles seen on the initial side. For the base
    # side, fall back to whatever cycle was stored (often just cycle 1).
    cycles = sorted(initial_paths.keys()) or sorted(base_paths.keys())

    base_per_cycle: List[List[Tuple[float, float]]] = []
    init_per_cycle: List[List[Tuple[float, float]]] = []
    agent_per_cycle: Dict[int, List[List[Tuple[float, float]]]] = {a.id: [] for a in agents}

    # Same samples keyed by cycle number, for the optional per-cycle breakdown.
    # The mean/pooled computations below don't care about cycle identity, so
    # these run alongside the existing lists without changing their behaviour.
    base_by_cycle: Dict[int, List[Tuple[float, float]]] = {}
    init_by_cycle: Dict[int, List[Tuple[float, float]]] = {}
    agent_by_cycle: Dict[int, Dict[int, List[Tuple[float, float]]]] = {a.id: {} for a in agents}

    for cyc in cycles:
        # Base
        path = base_paths.get(cyc) or (next(iter(base_paths.values()), None))
        stats = _load_stats_file(path) if path else None
        if stats:
            samples = _system_samples(stats, metric)
            base_per_cycle.append(samples)
            base_by_cycle[cyc] = samples

        # Initial (system + agents pull from same file)
        path = initial_paths.get(cyc)
        stats = _load_stats_file(path) if path else None
        if stats:
            samples = _system_samples(stats, metric)
            init_per_cycle.append(samples)
            init_by_cycle[cyc] = samples
            for a in agents:
                patterns, _ = _resolve_agent_patterns(session, a, server)
                a_samples = _agent_samples(stats, metric, patterns, cpu_count)
                agent_per_cycle[a.id].append(a_samples)
                agent_by_cycle[a.id][cyc] = a_samples

    metric_meta = next((m for m in SYSTEM_METRICS if m["key"] == metric), {})
    series: List[Dict[str, Any]] = []

    bx, by = _bucket_mean(base_per_cycle)
    series.append({
        "key": "system_base",
        "label": "System (base)",
        "x": bx, "y": by,
        "stats": _pooled_stats(base_per_cycle),
    })
    ix, iy = _bucket_mean(init_per_cycle)
    series.append({
        "key": "system_test",
        "label": "System (test)",
        "x": ix, "y": iy,
        "stats": _pooled_stats(init_per_cycle),
    })
    for a in agents:
        ax, ay = _bucket_mean(agent_per_cycle[a.id])
        series.append({
            "key": f"agent_{a.id}",
            "label": f"Agent: {a.name}",
            "agent_id": a.id,
            "agent_name": a.name,
            "x": ax, "y": ay,
            "stats": _pooled_stats(agent_per_cycle[a.id]),
        })

    if include_cycles:
        def _per_cycle_payload(
            by_cycle: Dict[int, List[Tuple[float, float]]]
        ) -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            for c in cycles:
                cyc_samples = by_cycle.get(c)
                if not cyc_samples:
                    continue
                cx, cy = _bucket_mean([cyc_samples])
                out.append({"cycle": c, "x": cx, "y": cy,
                            "stats": _pooled_stats([cyc_samples])})
            return out

        # series order is fixed: [system_base, system_test, agent_0, agent_1, ...]
        series[0]["cycles"] = _per_cycle_payload(base_by_cycle)
        series[1]["cycles"] = _per_cycle_payload(init_by_cycle)
        for idx, a in enumerate(agents):
            series[2 + idx]["cycles"] = _per_cycle_payload(agent_by_cycle[a.id])

    return {
        "server_id": server.id,
        "server_name": server.hostname,
        "load_profile_id": lp.id,
        "load_profile_name": lp.name,
        "metric": metric,
        "metric_label": metric_meta.get("label", metric),
        "metric_unit": metric_meta.get("unit", ""),
        "cpu_count": cpu_count,
        "cycles": cycles,
        "series": series,
    }


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------
@router.get("/{run_id}/default-charts/manifest")
def get_default_charts_manifest(run_id: int,
                                session: Session = Depends(get_session)):
    run = session.get(BaselineTestRunORM, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Baseline test run not found")

    targets = list(run.targets)
    server_ids = sorted({t.target_id for t in targets})
    servers = (session.query(ServerORM)
               .filter(ServerORM.id.in_(server_ids))
               .order_by(ServerORM.hostname).all()) if server_ids else []
    server_payload = [{"id": s.id, "hostname": s.hostname} for s in servers]

    exec_rows = (session.query(BaselineExecutionResultORM)
                 .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id)
                 .all())
    lp_ids = sorted({e.load_profile_id for e in exec_rows})
    lps = (session.query(LoadProfileORM)
           .filter(LoadProfileORM.id.in_(lp_ids))
           .order_by(LoadProfileORM.name).all()) if lp_ids else []
    lp_payload = [{"id": lp.id, "name": lp.name} for lp in lps]

    agent_ids = _scoped_agent_ids(session, run_id, targets)
    agents = (session.query(AgentORM)
              .filter(AgentORM.id.in_(agent_ids))
              .order_by(AgentORM.name).all()) if agent_ids else []
    agent_payload = [
        {"id": a.id, "name": a.name,
         "has_patterns": bool(a.process_patterns)}
        for a in agents
    ]

    mailx_available = shutil.which("mail") is not None

    return {
        "run_id": run_id,
        "run_name": run.name,
        "servers": server_payload,
        "load_profiles": lp_payload,
        "agents": agent_payload,
        "metrics": SYSTEM_METRICS,
        "mailx_available": mailx_available,
    }


# ---------------------------------------------------------------------------
# Data — one chart at a time
# ---------------------------------------------------------------------------
@router.get("/{run_id}/comparable-runs")
def get_comparable_runs(run_id: int, session: Session = Depends(get_session)):
    """Other test runs that can be compared with this one — same COMMON BASE
    (parent_run_id) and same primary agent (main_agent_id). Populates the
    'Compare with' picker."""
    run = session.get(BaselineTestRunORM, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Baseline test run not found")
    runs = _comparable_runs(session, run)
    return {
        "run_id": run_id,
        "this_version": _run_version_label(session, run),
        "main_agent_id": run.main_agent_id,
        "runs": [
            {"id": r.id, "name": r.name, "label": _run_label(session, r),
             "version": _run_version_label(session, r),
             "status": r.state.value if getattr(r, "state", None) else None,
             "created_at": r.created_at.isoformat() if r.created_at else None}
            for r in runs
        ],
    }


@router.get("/{run_id}/default-charts/data")
def get_default_chart_data(
    run_id: int,
    server_id: int = Query(...),
    load_profile_id: int = Query(...),
    metric: str = Query(...),
    compare_run_id: Optional[int] = Query(
        None, description="Optional 2nd run to overlay (must share the base)"),
    session: Session = Depends(get_session),
):
    run = session.get(BaselineTestRunORM, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Baseline test run not found")
    server = session.get(ServerORM, server_id)
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    lp = session.get(LoadProfileORM, load_profile_id)
    if not lp:
        raise HTTPException(status_code=404, detail="Load profile not found")
    if metric not in PROCESS_METRIC_FIELD and \
       not any(m["key"] == metric for m in SYSTEM_METRICS):
        raise HTTPException(status_code=400, detail=f"Unknown metric: {metric}")

    agent_ids = _scoped_agent_ids(session, run_id, list(run.targets))
    agents = (session.query(AgentORM)
              .filter(AgentORM.id.in_(agent_ids))
              .order_by(AgentORM.name).all()) if agent_ids else []
    chart = _build_chart(session, run_id, server, lp, metric, agents)

    if compare_run_id is not None:
        # Only allow a comparison that shares the common base + primary agent.
        allowed = {r.id for r in _comparable_runs(session, run)}
        if compare_run_id not in allowed:
            raise HTTPException(
                status_code=400,
                detail=("compare_run_id is not comparable with this run "
                        "(needs the same base / parent test and primary agent)"))
        _append_compare_series(session, chart, compare_run_id, server, lp, metric)
    return chart


# ---------------------------------------------------------------------------
# Captured-processes view — "what processes did we actually monitor, per agent?"
# ---------------------------------------------------------------------------
# Answers the recurring "are we even capturing this agent?" question at a
# glance: for each (server, load-profile, agent) it lists the DISTINCT process
# names that the agent's patterns matched in the captured stats, with their
# CPU/memory contribution. An agent with an empty list is exactly why its
# report column reads 0 — the pattern matched no process. (Disk/network are
# host-level counters, not per-process, so this view is CPU/memory only.)
def _aggregate_captured(stats_list: List[Dict[str, Any]],
                        patterns: List[str]) -> List[Dict[str, Any]]:
    compiled = []
    for p in patterns:
        try:
            compiled.append(re.compile(p))
        except re.error:
            continue
    agg: Dict[str, Dict[str, List[float]]] = {}
    for stats in stats_list:
        for s in stats.get("samples") or []:
            for ps in s.get("process_stats") or []:
                name = ps.get("name") or ""
                if not name or not compiled or not any(c.search(name) for c in compiled):
                    continue
                a = agg.setdefault(name, {"cpu": [], "mem_pct": [], "mem_mb": []})
                a["cpu"].append(ps.get("cpu_percent", 0.0) or 0.0)
                a["mem_pct"].append(ps.get("memory_percent", 0.0) or 0.0)
                a["mem_mb"].append(ps.get("memory_rss_mb", 0.0) or 0.0)
    out: List[Dict[str, Any]] = []
    for name, a in sorted(agg.items()):
        cpu, mp, mm = a["cpu"], a["mem_pct"], a["mem_mb"]
        out.append({
            "process": name,
            "samples": len(cpu),
            "cpu_avg": round(sum(cpu) / len(cpu), 3) if cpu else 0.0,
            "cpu_max": round(max(cpu), 3) if cpu else 0.0,
            "mem_pct_avg": round(sum(mp) / len(mp), 3) if mp else 0.0,
            "mem_pct_max": round(max(mp), 3) if mp else 0.0,
            "mem_mb_max": round(max(mm), 3) if mm else 0.0,
        })
    return out


@router.get("/{run_id}/default-charts/captured-processes")
def get_captured_processes(run_id: int, session: Session = Depends(get_session)):
    run = session.get(BaselineTestRunORM, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Baseline test run not found")

    targets = list(run.targets)
    server_ids = sorted({t.target_id for t in targets})
    servers = (session.query(ServerORM)
               .filter(ServerORM.id.in_(server_ids))
               .order_by(ServerORM.hostname).all()) if server_ids else []

    exec_rows = (session.query(BaselineExecutionResultORM)
                 .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id)
                 .all())
    lp_ids = sorted({e.load_profile_id for e in exec_rows})
    lps = (session.query(LoadProfileORM)
           .filter(LoadProfileORM.id.in_(lp_ids))
           .order_by(LoadProfileORM.name).all()) if lp_ids else []

    agent_ids = _scoped_agent_ids(session, run_id, targets)
    agents = (session.query(AgentORM)
              .filter(AgentORM.id.in_(agent_ids))
              .order_by(AgentORM.name).all()) if agent_ids else []

    rows: List[Dict[str, Any]] = []
    for server in servers:
        for lp in lps:
            initial_paths = _resolve_initial_stats_paths(session, run_id, server.id, lp.id)
            stats_list = [st for st in
                          (_load_stats_file(p) for p in initial_paths.values() if p)
                          if st]
            process_stats_present = any(
                "process_stats" in s
                for st in stats_list for s in (st.get("samples") or [])
            )
            for a in agents:
                patterns, source = _resolve_agent_patterns(session, a, server)
                captured = _aggregate_captured(stats_list, patterns)
                rows.append({
                    "server_id": server.id,
                    "server_name": server.hostname,
                    "load_profile_id": lp.id,
                    "load_profile_name": lp.name,
                    "agent_id": a.id,
                    "agent_name": a.name,
                    "patterns": patterns,
                    "pattern_source": source,
                    "has_stats": bool(stats_list),
                    "process_stats_present": process_stats_present,
                    "captured": captured,
                    "captured_any": bool(captured),
                })

    return {
        "run_id": run_id,
        "run_name": run.name,
        "note": ("Per-process CPU/memory only. Disk and network are host-level "
                 "counters (not per-process), so there is no per-agent disk/net. "
                 "An agent with no captured processes will read 0 in every "
                 "CPU/memory report — fix its detection-rule service_regex or "
                 "process_patterns so a pattern matches a running process."),
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# Excel build (delegates to setup/export_default_charts.py)
# ---------------------------------------------------------------------------
def _load_exporter():
    repo_root = Path(__file__).resolve().parents[4]
    script = repo_root / "setup" / "export_default_charts.py"
    if not script.exists():
        raise HTTPException(status_code=500,
            detail=f"Exporter not found at {script}")
    spec = importlib.util.spec_from_file_location("export_default_charts", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


@router.get("/{run_id}/default-charts/export.xlsx")
def export_default_charts(run_id: int,
                          compare_run_id: Optional[int] = Query(None),
                          session: Session = Depends(get_session)):
    run = session.get(BaselineTestRunORM, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Baseline test run not found")
    if compare_run_id is not None:
        allowed = {r.id for r in _comparable_runs(session, run)}
        if compare_run_id not in allowed:
            raise HTTPException(status_code=400,
                detail="compare_run_id is not comparable with this run")
    mod = _load_exporter()
    with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
        out_path = Path(tmp.name)
    try:
        mod.export_default_charts(session, run_id, out_path,
                                  compare_run_id=compare_run_id)
        data = out_path.read_bytes()
    finally:
        try:
            out_path.unlink()
        except OSError:
            pass
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", (run.name or f"run-{run_id}"))
    fname = f"default-charts-{run_id}-{safe}.xlsx"
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.post("/{run_id}/default-charts/email")
def email_default_charts(run_id: int,
                         payload: Dict[str, Any] = Body(...),
                         session: Session = Depends(get_session)):
    email = (payload or {}).get("email", "").strip()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="A valid email address is required")
    if not shutil.which("mail"):
        raise HTTPException(status_code=503,
            detail="'mail' (mailx) is not installed on the orchestrator host")

    run = session.get(BaselineTestRunORM, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Baseline test run not found")

    compare_run_id = (payload or {}).get("compare_run_id")
    if compare_run_id is not None:
        allowed = {r.id for r in _comparable_runs(session, run)}
        if compare_run_id not in allowed:
            raise HTTPException(status_code=400,
                detail="compare_run_id is not comparable with this run")

    mod = _load_exporter()
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", (run.name or f"run-{run_id}"))
    with tempfile.NamedTemporaryFile(
        suffix=f"_default-charts-{run_id}-{safe}.xlsx", delete=False
    ) as tmp:
        out_path = Path(tmp.name)
    try:
        mod.export_default_charts(session, run_id, out_path,
                                  compare_run_id=compare_run_id)
        body = (
            f"Default Charts report for baseline test run #{run_id}"
            f" ({run.name}).\n\nAttached: {out_path.name}\n"
        )
        cmd = ["mail", "-s", f"Default Charts — run #{run_id} {run.name}",
               "-a", str(out_path), email]
        proc = subprocess.run(cmd, input=body, text=True,
                              capture_output=True, timeout=300)
        if proc.returncode != 0:
            raise HTTPException(status_code=500,
                detail=f"mail rc={proc.returncode}: {proc.stderr.strip()}")
    finally:
        try:
            out_path.unlink()
        except OSError:
            pass

    return {"sent": True, "email": email, "run_id": run_id}
