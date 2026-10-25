"""Charts / transactions / Excel computed from datasets in the GCS bucket.

Thin layer over services/gcs_catalog (what is in the bucket, cached
downloads) that reuses the results page's own maths:
  * time series -> api/timeseries._system_series / _agent_series / _process_series
  * transactions -> services/transaction_stats (pooled per label, base vs test)
so the GCP Data page and the results page report the same numbers for the
same files.

The DB is only consulted for things the files do not carry -- agent process
patterns, CPU count (for agent CPU normalisation) and current verdicts --
and everything degrades gracefully when the run is not in this DB (EUC data,
another orchestrator's data): patterns then come from the EUC manifest or are
unavailable, CPU count defaults to 1.
"""
from __future__ import annotations

import io
from typing import Any, Dict, List, Optional

from orchestrator.services import gcs_catalog as cat

# Same metric list as the results page Charts tab.
SYSTEM_METRICS = [
    ("cpu_percent", "CPU %", "%"),
    ("memory_percent", "Memory %", "%"),
    ("memory_used_mb", "Memory used", "MB"),
    ("disk_read_rate_mbps", "Disk read", "MB/s"),
    ("disk_write_rate_mbps", "Disk write", "MB/s"),
    ("network_sent_rate_mbps", "Network send", "MB/s"),
    ("network_recv_rate_mbps", "Network recv", "MB/s"),
]
AGENT_METRICS = ("cpu_percent", "memory_percent", "disk_read_rate_mbps",
                 "disk_write_rate_mbps")


# ---------------------------------------------------------------------------
# DB-side enrichment (optional -- every lookup tolerates "not in this DB")
# ---------------------------------------------------------------------------
def enrich(session, datasets: List[Dict[str, Any]]) -> None:
    """Overlay current DB facts onto server datasets: verdict (may have been
    recomputed since export), agent set name, batch (grouped test) id + name,
    completion time, baseline name when its baseline is not in the bucket,
    the baseline's GCP "followed" flag, in_db flag."""
    from orchestrator.models.orm import (
        BaselineTestRunORM, TestBatchChildRunORM, TestBatchORM,
    )
    ids = {d["run_id"] for d in datasets
           if d.get("source") == "server" and isinstance(d.get("run_id"), int)}
    if not ids:
        return
    runs = {r.id: r for r in session.query(BaselineTestRunORM)
            .filter(BaselineTestRunORM.id.in_(ids)).all()}
    links = {c.baseline_test_run_id: c for c in session.query(TestBatchChildRunORM)
             .filter(TestBatchChildRunORM.baseline_test_run_id.in_(ids)).all()}
    batch_ids = {c.batch_id for c in links.values()}
    batches = ({b.id: b.name for b in session.query(TestBatchORM)
                .filter(TestBatchORM.id.in_(batch_ids)).all()} if batch_ids else {})
    parent_ids = {r.parent_run_id for r in runs.values() if r.parent_run_id} - set(runs)
    parents = ({r.id: r for r in session.query(BaselineTestRunORM)
                .filter(BaselineTestRunORM.id.in_(parent_ids)).all()} if parent_ids else {})
    parents.update(runs)
    for d in datasets:
        run = runs.get(d.get("run_id")) if d.get("source") == "server" else None
        d["in_db"] = run is not None
        if run is None:
            continue
        d["verdict_at_export"] = d.get("verdict")
        d["verdict"] = run.verdict.value if run.verdict else d.get("verdict")
        d["run_name"] = d.get("run_name") or run.name
        d["completed_at"] = run.completed_at.isoformat() if run.completed_at else None
        base = parents.get(run.parent_run_id) if run.parent_run_id else run
        if not d.get("baseline_name") and run.parent_run_id and base is not None:
            d["baseline_name"] = base.name
        d["baseline_followed"] = bool(base.gcp_followed) if base is not None else None
        link = links.get(run.id)
        if link is not None:
            d["agent_set"] = link.agent_set_name
        d["batch_id"] = link.batch_id if link else None
        d["batch_name"] = batches.get(link.batch_id) if link else None


def agents_for(session, ds: Dict[str, Any]) -> List[Dict[str, Any]]:
    """[{name, patterns, source}] whose processes are attributed to an agent.
    Server: the run's scoped agents with the report's own attribution
    patterns. EUC: the collector manifest's process patterns."""
    if ds.get("source") == "euc":
        if ds.get("process_patterns") and ds.get("kind") == "agent":
            return [{"name": ds.get("agent") or "agent",
                     "patterns": ds["process_patterns"], "source": "euc manifest"}]
        return []
    if ds.get("kind") != "agent":
        return []
    from orchestrator.models.orm import AgentORM, BaselineTestRunORM, ServerORM
    from orchestrator.api.default_charts import _scoped_agent_ids
    from orchestrator.services.agent_set_config import resolve_attribution_patterns
    run = (session.get(BaselineTestRunORM, ds["run_id"])
           if isinstance(ds.get("run_id"), int) else None)
    server = session.get(ServerORM, ds["server_id"]) if ds.get("server_id") else None
    if run is None:
        # Run not in this DB (deleted, or exported by another orchestrator):
        # fall back to the manifest's main agent and its attribution patterns.
        agent = session.get(AgentORM, ds["main_agent_id"]) if ds.get("main_agent_id") else None
        if agent is None and ds.get("agent"):
            agent = session.query(AgentORM).filter(AgentORM.name == ds["agent"]).first()
        if agent is None:
            return []
        patterns, source = resolve_attribution_patterns(session, agent, server)
        return [{"name": agent.name, "patterns": list(patterns),
                 "source": f"{source} (main agent only -- run not in this DB)"}]
    out = []
    for aid in _scoped_agent_ids(session, run.id, run.targets):
        agent = session.get(AgentORM, aid)
        if agent is None:
            continue
        patterns, source = resolve_attribution_patterns(session, agent, server)
        out.append({"name": agent.name, "patterns": list(patterns), "source": source})
    return out


def cpu_count_for(session, ds: Dict[str, Any]) -> int:
    if ds.get("source") != "server" or not ds.get("server_id"):
        return 1
    from orchestrator.models.orm import ServerORM
    s = session.get(ServerORM, ds["server_id"])
    if s is not None and s.hardware_profile and s.hardware_profile.cpu_count:
        return int(s.hardware_profile.cpu_count)
    return 1


def lp_names(session, lp_ids) -> Dict[int, str]:
    from orchestrator.models.orm import LoadProfileORM
    ids = [i for i in lp_ids if i is not None]
    if not ids:
        return {}
    return {lp.id: lp.name for lp in session.query(LoadProfileORM)
            .filter(LoadProfileORM.id.in_(ids)).all()}


def ds_name(ds: Dict[str, Any]) -> str:
    """Dataset identity without the host (baseline id, or agent + version + set)."""
    if ds["kind"] == "baseline":
        return f"Baseline {ds.get('baseline_id')}"
    who = f"{ds.get('agent') or '?'} {ds.get('version') or ''}".strip()
    if ds.get("agent_set"):
        who += f" [{ds['agent_set']}]"
    return who


def ds_label(ds: Dict[str, Any]) -> str:
    return f"{ds_name(ds)} · {ds.get('host')}"


# ---------------------------------------------------------------------------
# time series
# ---------------------------------------------------------------------------
def _series_from(stats, metric: str, kind: str, cpu_count: int,
                 patterns: Optional[List[str]] = None,
                 process: Optional[str] = None):
    from orchestrator.api.timeseries import (
        _agent_series, _process_series, _system_series,
    )
    if kind == "system":
        return _system_series(stats, metric)
    if kind == "agent":
        xs, ys, _matched = _agent_series(stats, metric, patterns or [], cpu_count)
        return xs, ys
    return _process_series(stats, metric, process or "", cpu_count)


def series(session, client, bucket: str, gcp: Dict[str, Any], catalog: Dict[str, Any],
           roots: List[str], *, lp: Optional[int], cycle: Optional[int], metric: str,
           kind: str = "system", agent: Optional[str] = None,
           process: Optional[str] = None, include_baseline: bool = True,
           max_points: int = 1500) -> Dict[str, Any]:
    """One chart: the chosen (lp, cycle, metric) for every selected dataset,
    plus each distinct baseline once (system/process series only -- a
    baseline has no agent processes)."""
    from orchestrator.api.timeseries import _downsample
    out: List[Dict[str, Any]] = []
    notes: List[str] = []
    baselines_done = set()
    unit = next((u for k, _l, u in SYSTEM_METRICS if k == metric), "")
    for root in roots:
        ds = cat.find_dataset(catalog, root)
        if ds is None:
            notes.append(f"not in bucket: {root}")
            continue
        cpu = cpu_count_for(session, ds)
        pairs = [(ds, False)]
        if include_baseline and kind != "agent" and ds["kind"] == "agent" \
                and ds.get("baseline_root") and ds["baseline_root"] not in baselines_done:
            base = cat.find_dataset(catalog, ds["baseline_root"])
            if base is None:
                notes.append(f"{ds_label(ds)}: its baseline is not in the bucket")
            elif base["root"] not in roots:
                pairs.append((base, True))
                baselines_done.add(base["root"])
        for d, is_base in pairs:
            f = cat.pick_file(d["stats_files"], lp, cycle)
            if f is None:
                notes.append(f"{ds_label(d)}: no stats file for LP {lp}")
                continue
            stats = cat.load_json(cat.fetch(client, bucket, f, gcp))
            if stats is None:
                notes.append(f"{ds_label(d)}: {f['name']} unreadable")
                continue
            patterns = None
            label_extra = ""
            if kind == "agent":
                agents = agents_for(session, d)
                if agent and agent != "*":
                    agents = [a for a in agents if a["name"] == agent]
                patterns = [p for a in agents for p in a["patterns"]]
                if not patterns:
                    who = agent if agent and agent != "*" else "its agents"
                    notes.append(f"{ds_label(d)}: no process patterns for {who} "
                                 f"-- agent series unavailable")
                    continue
                label_extra = f" · {agent if agent and agent != '*' else 'all agents'}"
            elif kind == "process":
                label_extra = f" · proc:{process}"
            xs, ys = _series_from(stats, metric, kind, cpu, patterns, process)
            xs, ys = _downsample(xs, ys, max_points)
            used_cycle = f["cycle"]
            out.append({
                "label": f"{ds_label(d)}{label_extra}"
                         + (f" (cycle {used_cycle})" if used_cycle != cycle else ""),
                "root": d["root"], "is_baseline": is_base or d["kind"] == "baseline",
                "x": xs, "y": ys, "summary": cat.summarize(ys),
                "cycle": used_cycle, "file": f["name"],
            })
    return {"series": out, "unit": unit, "notes": notes,
            "cpu_note": ("Agent CPU is normalised to % of host capacity using the "
                         "server's CPU count from this DB; 1 core is assumed when "
                         "the server is unknown." if kind != "system" else None)}


# ---------------------------------------------------------------------------
# transactions (JTL, server lab only)
# ---------------------------------------------------------------------------
def transactions(client, bucket: str, gcp: Dict[str, Any], catalog: Dict[str, Any],
                 ds: Dict[str, Any], lp: Optional[int]) -> Dict[str, Any]:
    """Per-operation latency for one dataset + LP, all cycles pooled, vs its
    baseline -- same pooling as the results page Transactions tab."""
    from orchestrator.services.transaction_stats import (
        compare_label_stats, pooled_label_stats,
    )
    test_files = [f for f in ds["jtl_files"] if f["lp"] == lp and f["name"].endswith(".jtl")]
    base = cat.find_dataset(catalog, ds["baseline_root"]) if ds.get("baseline_root") else None
    if ds["kind"] == "baseline":
        base_files, base = [], None
    else:
        base_files = ([f for f in base["jtl_files"] if f["lp"] == lp and f["name"].endswith(".jtl")]
                      if base else [])
    notes = []
    if not test_files:
        notes.append("No JTL in the bucket for this dataset / load profile "
                     "(EUC datasets carry Procyon CSVs, not JTLs).")
    if ds["kind"] == "agent" and not base_files:
        notes.append("No baseline JTL in the bucket -- deltas cannot be computed.")
    test_paths = [str(cat.fetch(client, bucket, f, gcp)) for f in test_files]
    base_paths = [str(cat.fetch(client, bucket, f, gcp)) for f in base_files]
    rows = compare_label_stats(pooled_label_stats(base_paths), pooled_label_stats(test_paths))
    return {"rows": rows, "notes": notes,
            "cycles": sorted({f["cycle"] for f in test_files}),
            "base_cycles": sorted({f["cycle"] for f in base_files})}


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------
def _summary_rows(session, client, bucket, gcp, catalog, ds, lpn) -> Dict[str, List[list]]:
    """System + agent rows for every stats file of one dataset (vs baseline)."""
    sys_rows, agent_rows = [], []
    base = cat.find_dataset(catalog, ds["baseline_root"]) if (
        ds["kind"] == "agent" and ds.get("baseline_root")) else None
    cpu = cpu_count_for(session, ds)
    agents = agents_for(session, ds)
    for f in ds["stats_files"]:
        stats = cat.load_json(cat.fetch(client, bucket, f, gcp))
        if stats is None:
            continue
        bstats = None
        if base is not None:
            bf = cat.pick_file(base["stats_files"], f["lp"], f["cycle"])
            bstats = cat.load_json(cat.fetch(client, bucket, bf, gcp)) if bf else None
        lp_label = lpn.get(f["lp"], f"LP {f['lp']}") if f["lp"] is not None else "-"
        for key, label, unit in SYSTEM_METRICS:
            t = cat.summarize(_series_from(stats, key, "system", cpu)[1])
            b = (cat.summarize(_series_from(bstats, key, "system", cpu)[1])
                 if bstats else {"avg": None, "p95": None, "max": None})
            sys_rows.append([ds_label(ds), ds["host"], lp_label, f["cycle"],
                             label if unit in label else f"{label} ({unit})", b["avg"], t["avg"],
                             cat.delta_pct(b["avg"], t["avg"]),
                             b["p95"], t["p95"], cat.delta_pct(b["p95"], t["p95"]),
                             t["max"]])
        for a in agents:
            for key in AGENT_METRICS:
                t = cat.summarize(_series_from(stats, key, "agent", cpu, a["patterns"])[1])
                agent_rows.append([ds_label(ds), ds["host"], lp_label, f["cycle"],
                                   a["name"], key, t["avg"], t["p95"], t["max"],
                                   ", ".join(a["patterns"])])
    return {"system": sys_rows, "agent": agent_rows}


def build_xlsx(session, client, bucket: str, gcp: Dict[str, Any],
               catalog: Dict[str, Any], roots: List[str]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    chosen = [d for d in (cat.find_dataset(catalog, r) for r in roots) if d]
    lpn = lp_names(session, {lp for d in chosen for lp in d["load_profiles"]})
    wb = Workbook()
    head_fill = PatternFill("solid", fgColor="1F3864")
    head_font = Font(bold=True, color="FFFFFF")

    def sheet(title: str, header: List[str], rows: List[list], first: bool = False):
        ws = wb.active if first else wb.create_sheet()
        ws.title = title
        ws.append(header)
        for c in ws[1]:
            c.fill, c.font = head_fill, head_font
            c.alignment = Alignment(wrap_text=True, vertical="top")
        for r in rows:
            ws.append(r)
        ws.freeze_panes = "A2"
        if rows:
            ws.auto_filter.ref = ws.dimensions
        for i, h in enumerate(header, start=1):
            width = max([len(str(h))] + [len(str(r[i - 1])) for r in rows[:200]
                                         if i - 1 < len(r) and r[i - 1] is not None])
            ws.column_dimensions[get_column_letter(i)].width = min(60, max(10, width + 2))
        return ws

    sheet("Datasets",
          ["Dataset", "Lab", "Template", "Kind", "Baseline", "Agent", "Version",
           "Agent set", "Verdict", "Run id", "Run name", "Host", "Cycles",
           "Completed", "Exported", "Complete", "GCS path"],
          [[ds_label(d), d["lab"], d["template"], d["kind"],
            d.get("baseline_name") or d.get("baseline_id"), d.get("agent"),
            d.get("version"), d.get("agent_set"), d.get("verdict"), d.get("run_id"),
            d.get("run_name"), d["host"], d.get("cycle_count"), d.get("completed_at"),
            d.get("exported_at"), "yes" if d["complete"] else "NO", d["root"]]
           for d in chosen], first=True)

    sys_rows, agent_rows, txn_rows = [], [], []
    pivot: Dict[tuple, Dict[str, list]] = {}         # raw averages
    pivot_delta: Dict[tuple, Dict[str, list]] = {}   # delta % vs each dataset's own baseline
    for d in chosen:
        part = _summary_rows(session, client, bucket, gcp, catalog, d, lpn)
        sys_rows += part["system"]
        for r in part["system"]:
            pivot.setdefault((r[1], r[2], r[4]), {}).setdefault(ds_name(d), []).append(r[6])
            pivot_delta.setdefault((r[1], r[2], r[4]), {}).setdefault(ds_name(d), []).append(r[7])
        agent_rows += part["agent"]
        for lp in d["load_profiles"]:
            t = transactions(client, bucket, gcp, catalog, d, lp)
            for r in t["rows"]:
                b, x = r.get("base") or {}, r.get("test") or {}
                txn_rows.append([
                    ds_label(d), d["host"], lpn.get(lp, f"LP {lp}"), r["label"],
                    "probe" if r["is_probe"] else ("real" if r["real_latency"] else "pinned"),
                    b.get("count"), x.get("count"), b.get("avg_ms"), x.get("avg_ms"),
                    r.get("delta_pct_avg_ms"), b.get("p95_ms"), x.get("p95_ms"),
                    r.get("delta_pct_p95_ms"), b.get("p99_ms"), x.get("p99_ms"),
                    r.get("delta_pct_p99_ms"), x.get("error_rate_percent"),
                    r.get("delta_error_rate_pp")])

    sheet("System stats",
          ["Dataset", "Host", "Load profile", "Cycle", "Metric", "Base avg", "Avg",
           "Δ avg %", "Base p95", "p95", "Δ p95 %", "Max"], sys_rows)
    sheet("Agent processes",
          ["Dataset", "Host", "Load profile", "Cycle", "Agent", "Metric", "Avg",
           "p95", "Max", "Patterns"], agent_rows)
    sheet("Transactions",
          ["Dataset", "Host", "Load profile", "Operation", "Latency kind",
           "Base count", "Count", "Base avg ms", "Avg ms", "Δ avg %", "Base p95 ms",
           "p95 ms", "Δ p95 %", "Base p99 ms", "p99 ms", "Δ p99 %", "Error %",
           "Δ error pp"], txn_rows)

    # Side-by-side: one column per dataset, rows = (host, LP, metric) averaged
    # over cycles -- the "version vs version" view.
    # Version comparison: one column per dataset (agent + version + set).
    # "avg" = raw averages (fair when the versions share a baseline);
    # "delta" = change vs each version's OWN baseline (fair across baselines).
    labels = list(dict.fromkeys(ds_name(d) for d in chosen))

    def pivot_rows(pv):
        rows = []
        for (host, lp_label, metric), per in sorted(pv.items()):
            vals = []
            for lab in labels:
                xs = [v for v in per.get(lab, []) if v is not None]
                vals.append(round(sum(xs) / len(xs), 3) if xs else None)
            rows.append([host, lp_label, metric] + vals)
        return rows

    sheet("Compare (avg)", ["Host", "Load profile", "Metric"] + labels, pivot_rows(pivot))
    sheet("Compare (delta vs base)", ["Host", "Load profile", "Metric"]
          + [f"{lab} (Δ%)" for lab in labels], pivot_rows(pivot_delta))

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
