#!/usr/bin/env python3
"""Are file operations happening, and what's their latency? (per run)  READ-ONLY.

For each run it parses the run's JMeter JTL files and reports, per
(server x load profile):
  * the operation MIX by label (work / file / networkclient / ...), so you can
    confirm file ops are actually firing and how many;
  * per-label response-time percentiles (avg / p50 / p90 / p95 / p99 ms) — the
    'file' label is your real transaction time (write + encrypt + scan), the
    only server-steady op whose latency reflects agent impact.

Then it prints a COMPARISON of the focus label's latency across the runs, base
first (each compare run's parent OS run is auto-included), so you can see the
agent's effect on request-processing time:

    server / LP        base #17 (p50/p95/p99)   #36 (...)   #35 (...)

Usage (run on the box where the tool lives; paths resolve to results_dir):
    python setup/diagnose_transaction_latency.py 36 35
    python setup/diagnose_transaction_latency.py 36 35 --results-dir /data/project/orchestrator/results
    python setup/diagnose_transaction_latency.py 36 35 --label file --db-url sqlite:///local_test.db
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))


def make_resolver(results_dir: str):
    bases = [Path("."), Path(results_dir), REPO / "orchestrator",
             REPO / "orchestrator" / results_dir, REPO]

    def resolve(path):
        if not path:
            return None
        p = Path(path)
        if p.is_absolute():
            return p if p.exists() else None
        for b in bases:
            cand = b / path
            if cand.exists():
                return cand
        return None

    return resolve


def _pct(sorted_vals: List[float], p: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_vals[0]
    k = (p / 100.0) * (n - 1)
    f, c = int(k), min(int(k) + 1, n - 1)
    if f == c:
        return sorted_vals[f]
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def _label_stats(times: List[float], errs: int) -> Dict[str, float]:
    s = sorted(times)
    n = len(s)
    return {
        "n": n,
        "errs": errs,
        "avg": round(sum(s) / n, 1) if n else 0.0,
        "p50": round(_pct(s, 50), 1),
        "p90": round(_pct(s, 90), 1),
        "p95": round(_pct(s, 95), 1),
        "p99": round(_pct(s, 99), 1),
        "max": round(s[-1], 1) if n else 0.0,
    }


def parse_jtl_by_label(path: Path) -> Tuple[Dict[str, List[float]], Dict[str, int]]:
    """Return ({label: [elapsed_ms]}, {label: error_count}) for one JTL file."""
    by_label: Dict[str, List[float]] = defaultdict(list)
    errs: Dict[str, int] = defaultdict(int)
    with open(path, "r", newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if not header:
            return by_label, errs
        idx = {name: i for i, name in enumerate(header)}
        li, ei, si = idx.get("label"), idx.get("elapsed"), idx.get("success")
        if li is None or ei is None:
            return by_label, errs
        for row in reader:
            if len(row) <= max(li, ei):
                continue
            label = row[li]
            try:
                by_label[label].append(float(row[ei]))
            except ValueError:
                continue
            if si is not None and si < len(row) and row[si].strip().lower() != "true":
                errs[label] += 1
    return by_label, errs


def collect_run(session, run_id, resolve):
    """{ (server_id, lp_id): {label: stats} } pooled across cycles, plus meta."""
    from orchestrator.models.orm import (
        BaselineTestRunORM, BaselineExecutionResultORM, ServerORM, LoadProfileORM,
    )
    run = session.get(BaselineTestRunORM, run_id)
    if run is None:
        return None
    exec_rows = (session.query(BaselineExecutionResultORM)
                 .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id).all())
    srv = {s.id: s.hostname for s in session.query(ServerORM).all()}
    lpn = {lp.id: lp.name for lp in session.query(LoadProfileORM).all()}

    groups: Dict[Tuple[int, int], List[str]] = defaultdict(list)
    for e in exec_rows:
        if e.jtl_path:
            groups[(e.server_id, e.load_profile_id)].append(e.jtl_path)

    out: Dict[Tuple[int, int], Dict[str, Dict]] = {}
    missing = 0
    for key, paths in groups.items():
        pooled: Dict[str, List[float]] = defaultdict(list)
        errs: Dict[str, int] = defaultdict(int)
        for p in paths:
            rp = resolve(p)
            if rp is None:
                missing += 1
                continue
            bl, er = parse_jtl_by_label(rp)
            for lab, ts in bl.items():
                pooled[lab].extend(ts)
            for lab, c in er.items():
                errs[lab] += c
        out[key] = {lab: _label_stats(ts, errs.get(lab, 0)) for lab, ts in pooled.items()}
    return {"run": run, "srv": srv, "lpn": lpn, "groups": out, "missing": missing}


def print_run(data, focus: str) -> None:
    run = data["run"]
    print("=" * 90)
    print(f"RUN #{run.id} '{run.name}'  parent_run_id={run.parent_run_id}")
    if data["missing"]:
        print(f"  WARNING: {data['missing']} JTL file(s) not found on disk "
              "(check --results-dir)")
    for (sid, lpid), labels in sorted(
            data["groups"].items(),
            key=lambda kv: (data["srv"].get(kv[0][0], ""), data["lpn"].get(kv[0][1], ""))):
        host = data["srv"].get(sid, sid)
        lp = data["lpn"].get(lpid, lpid)
        total = sum(v["n"] for v in labels.values())
        print(f"\n  {host} / {lp}   (total {total} requests)")
        # Per-label latency table for EVERY op — so you can see at a glance
        # which transactions have real data (n>0, latency non-zero) and which
        # don't. The focus op is marked with '>>'.
        print("    {:>2} {:<14} {:>8} {:>5} {:>8} {:>7} {:>7} {:>7} {:>7}".format(
            "", "op / label", "count", "err", "avg", "p50", "p95", "p99", "max"))
        for lab in sorted(labels, key=lambda x: -labels[x]["n"]):
            s = labels[lab]
            mark = ">>" if lab == focus else "  "
            print("    {:>2} {:<14} {:>8} {:>5} {:>8} {:>7} {:>7} {:>7} {:>7}".format(
                mark, lab, s["n"], s["errs"], s["avg"], s["p50"],
                s["p95"], s["p99"], s["max"]))
        if focus not in labels or not labels[focus]["n"]:
            print(f"    >> '{focus}' op: NONE fired here — no transaction data for it")


def print_comparison(reports: Dict[int, dict], base_id: Optional[int],
                     run_ids: List[int], focus: str) -> None:
    print("\n" + "=" * 90)
    print(f"# COMPARISON — '{focus}' latency p50/p95/p99 (ms), per server / LP")
    cols = ([base_id] if base_id is not None else []) + [r for r in run_ids if r != base_id]
    cols = [c for c in cols if c in reports]
    header = "  {:26}".format("server / LP")
    for c in cols:
        tag = "base #" if c == base_id else "#"
        header += "  {:>22}".format(f"{tag}{c}")
    print(header)
    # union of (server,lp) keys across reports, labelled by name
    keys = set()
    for c in cols:
        keys |= set(reports[c]["groups"].keys())
    any_rep = reports[cols[0]]
    for (sid, lpid) in sorted(keys, key=lambda k: (any_rep["srv"].get(k[0], ""),
                                                   any_rep["lpn"].get(k[1], ""))):
        host = any_rep["srv"].get(sid, sid)
        lp = any_rep["lpn"].get(lpid, lpid)
        line = "  {:26}".format(f"{host}/{lp}")
        for c in cols:
            f = reports[c]["groups"].get((sid, lpid), {}).get(focus)
            cell = (f"{f['p50']}/{f['p95']}/{f['p99']}" if f and f["n"] else "-")
            line += "  {:>22}".format(cell)
        print(line)
    print("\n(If base #<parent> < the agent runs on p95/p99, the agent is adding "
          f"request-processing latency on the '{focus}' operation.)")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("run_ids", type=int, nargs="*", default=[36, 35],
                   help="run ids to inspect (default: 36 35)")
    p.add_argument("--label", default="file",
                   help="operation label to focus latency on (default: file)")
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--results-dir", default=None)
    p.add_argument("--no-base", action="store_true",
                   help="do not auto-include each run's parent OS (base) run")
    args = p.parse_args()

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from orchestrator.config.settings import load_config

    cfg = load_config(args.config) if not args.db_url else None
    url = args.db_url or cfg.database.url
    results_dir = args.results_dir or (cfg.results_dir if cfg else "results")
    resolve = make_resolver(results_dir)
    print(f"# DB={url.split('@')[-1] if '@' in url else url}  results_dir={results_dir}  "
          f"focus_label={args.label}\n")

    engine = create_engine(url)
    with Session(engine) as session:
        reports: Dict[int, dict] = {}
        base_id = None
        want = list(args.run_ids)
        # Auto-include each run's parent (the base) unless disabled.
        if not args.no_base:
            from orchestrator.models.orm import BaselineTestRunORM
            for rid in args.run_ids:
                r = session.get(BaselineTestRunORM, rid)
                if r is not None and r.parent_run_id and r.parent_run_id not in want:
                    want.append(r.parent_run_id)
                    base_id = r.parent_run_id
        for rid in want:
            data = collect_run(session, rid, resolve)
            if data is None:
                print(f"run #{rid} not found")
                continue
            reports[rid] = data
            print_run(data, args.label)
        if len(reports) >= 2:
            print_comparison(reports, base_id, args.run_ids, args.label)
    return 0


if __name__ == "__main__":
    sys.exit(main())
