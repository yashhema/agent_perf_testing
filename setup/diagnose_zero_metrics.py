#!/usr/bin/env python3
"""Diagnose why disk / network usage shows up as 0 in the charts.

Disk and network are reported as *rates* (MB/s) derived by the emulator
collector (emulator/app/stats/collector.py) from psutil counters:

    rate = max(0, (counter_now - counter_prev) / time_delta) / (1024*1024)

So a persistent 0 has only a few possible causes:

  1. psutil.disk_io_counters() / net_io_counters() returned None on the
     target (common on some Linux VMs/containers where /proc/diskstats is
     empty, and historically on Windows with disk perf counters disabled)
     -> the *_bytes counters stay 0 every sample -> every rate is 0.
  2. The counters never advanced because the workload generated no real
     disk / network I/O.
  3. A counter reset/wrap (e.g. a snapshot revert mid-capture) produced a
     negative delta that max(0, ...) clamped to 0.

This script answers the first question you need: are the zeros already in
the *captured stats JSON*, or are they introduced later?  It is READ-ONLY.

Two modes:

  Offline scan (default) — point it at a run; it loads every stats file
  the run references (initial via BaselineExecutionResult.stats_path, base
  via SnapshotProfileData.stats_data) and reports, per file and per metric,
  whether the rate columns AND the underlying byte counters are all-zero,
  constant, or populated.  This pinpoints capture-vs-downstream.

  Omit the run id to AUTO-SCAN every baseline test run, one by one (full
  detail per run), with a grand summary listing the runs that show
  zero/suspect disk-network data.

      python setup/diagnose_zero_metrics.py             # scan ALL runs
      python setup/diagnose_zero_metrics.py 26          # scan one run
      python setup/diagnose_zero_metrics.py 26 --db-url sqlite:///local_test.db

  Live probe (--probe) — run directly ON a target box (or anywhere) to
  check whether psutil's counters are None / actually advancing:

      python setup/diagnose_zero_metrics.py --probe
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

RATE_FIELDS = [
    "disk_read_rate_mbps", "disk_write_rate_mbps",
    "network_sent_rate_mbps", "network_recv_rate_mbps",
]
BYTE_FIELDS = [
    "disk_read_bytes", "disk_write_bytes",
    "network_sent_bytes", "network_recv_bytes",
]
# Sanity-reference fields that are normally non-zero — if these are also
# empty the file simply has no usable samples (not a disk/net-specific bug).
REF_FIELDS = ["cpu_percent", "memory_percent"]


# ---------------------------------------------------------------------------
# Offline scan
# ---------------------------------------------------------------------------
def _gather_stats_paths(session, run_id: int) -> List[Tuple[str, str]]:
    """Return [(label, path)] for every stats file the run references."""
    from orchestrator.models.orm import (  # noqa: E402
        BaselineExecutionResultORM,
        BaselineTestRunTargetORM,
        SnapshotProfileDataORM,
    )

    out: List[Tuple[str, str]] = []

    exec_rows = (session.query(BaselineExecutionResultORM)
                 .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id)
                 .all())
    for e in exec_rows:
        if e.stats_path:
            out.append((f"initial  server={e.server_id} lp={e.load_profile_id} "
                        f"cycle={e.cycle}", e.stats_path))

    targets = (session.query(BaselineTestRunTargetORM)
               .filter(BaselineTestRunTargetORM.baseline_test_run_id == run_id)
               .all())
    for t in targets:
        if not t.compare_snapshot_id:
            continue
        rows = (session.query(SnapshotProfileDataORM)
                .filter(SnapshotProfileDataORM.snapshot_id == t.compare_snapshot_id)
                .all())
        for r in rows:
            if r.stats_data:
                out.append((f"base     snap={t.compare_snapshot_id} "
                            f"lp={r.load_profile_id} cycle={r.cycle}", r.stats_data))
    return out


def _column_summary(samples: List[Dict[str, Any]], field: str) -> Optional[Dict[str, Any]]:
    vals = [s.get(field) for s in samples if s.get(field) is not None]
    if not vals:
        return None
    return {
        "min": min(vals),
        "max": max(vals),
        "nonzero": sum(1 for v in vals if v),
        "count": len(vals),
        "constant": min(vals) == max(vals),
    }


def _analyze_file(path: str) -> Dict[str, Any]:
    p = Path(path)
    if not p.exists():
        return {"path": path, "exists": False}
    try:
        data = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError) as e:
        return {"path": path, "exists": True, "error": str(e)}
    samples = data.get("samples") or []
    cols: Dict[str, Optional[Dict[str, Any]]] = {}
    for f in RATE_FIELDS + BYTE_FIELDS + REF_FIELDS:
        cols[f] = _column_summary(samples, f)
    return {"path": path, "exists": True, "samples": len(samples), "cols": cols}


def _verdict(info: Dict[str, Any]) -> str:
    if not info.get("exists"):
        return "FILE MISSING on disk"
    if info.get("error"):
        return f"UNREADABLE: {info['error']}"
    if not info.get("samples"):
        return "NO SAMPLES in file"
    cols = info["cols"]
    # Are the rate columns entirely zero?
    rates_zero = all(
        (cols[f] is None) or (cols[f]["nonzero"] == 0) for f in RATE_FIELDS
    )
    if not rates_zero:
        return "OK — disk/network rates contain non-zero data"
    # Rates are all zero. Distinguish the cause via the byte counters.
    bytes_constant = all(
        (cols[f] is None) or cols[f]["constant"] for f in BYTE_FIELDS
    )
    bytes_zero = all(
        (cols[f] is None) or (cols[f]["max"] == 0) for f in BYTE_FIELDS
    )
    ref_ok = any(cols[f] and cols[f]["nonzero"] for f in REF_FIELDS)
    if bytes_zero:
        return ("ZERO — byte counters are 0 every sample: psutil "
                "disk_io_counters()/net_io_counters() almost certainly "
                "returned None on the target (run --probe there)")
    if bytes_constant:
        return ("ZERO — byte counters never advanced (constant): no real "
                "disk/network I/O during capture, or counters frozen")
    # Counters moved but rates still zero -> downstream/calc problem.
    detail = "" if ref_ok else " (cpu/mem also empty — file may be unusable)"
    return ("SUSPECT — byte counters advance but rates are 0: rate "
            "calculation / clamping issue, not a capture gap" + detail)


def _all_run_ids(session) -> List[int]:
    """Every baseline test run id, ascending. Used by the all-scan mode."""
    from orchestrator.models.orm import BaselineTestRunORM  # noqa: E402
    rows = (session.query(BaselineTestRunORM.id)
            .order_by(BaselineTestRunORM.id).all())
    return [r[0] for r in rows]


def _report_run(session, run_id: int) -> Optional[Tuple[int, int]]:
    """Print full per-file detail for one run. Returns (zero_count,
    file_count), or None if the run references no stats files."""
    paths = _gather_stats_paths(session, run_id)
    if not paths:
        return None

    print(f"# Zero-metric diagnosis for run #{run_id} — {len(paths)} stats file(s)\n")
    zero_count = 0
    for label, path in paths:
        info = _analyze_file(path)
        verdict = _verdict(info)
        if verdict.startswith(("ZERO", "SUSPECT")):
            zero_count += 1
        print(f"[{label}]")
        print(f"  path   : {path}")
        if info.get("exists") and not info.get("error"):
            cols = info["cols"]
            for f in RATE_FIELDS:
                c = cols[f]
                if c is None:
                    print(f"  {f:<26}: (field absent)")
                else:
                    print(f"  {f:<26}: max={c['max']:<10} "
                          f"nonzero={c['nonzero']}/{c['count']}")
            for f in BYTE_FIELDS:
                c = cols[f]
                if c is not None:
                    span = c["max"] - c["min"]
                    print(f"  {f:<26}: span={span} "
                          f"({'advancing' if span else 'constant'})")
        print(f"  VERDICT: {verdict}\n")

    print("# Summary")
    print(f"  {zero_count}/{len(paths)} file(s) show zero/suspect disk-network data.")
    return zero_count, len(paths)


def run_offline(session, run_id: int) -> int:
    res = _report_run(session, run_id)
    if res is None:
        print(f"No stats files referenced by run #{run_id}. "
              "Check the run id and that it has executed.")
        return 1
    zero_count, _ = res
    if zero_count:
        print("  Next: run this script with --probe on an affected target to "
              "confirm whether psutil counters are None / not advancing.")
    return 0


def run_offline_all(session) -> int:
    """Auto-discover every baseline test run and scan each, one by one."""
    run_ids = _all_run_ids(session)
    if not run_ids:
        print("No baseline test runs found in the DB.")
        return 1

    print(f"# Scanning ALL {len(run_ids)} baseline test run(s): {run_ids}\n")
    scanned = 0
    skipped: List[int] = []
    bad_runs: List[int] = []
    total_zero = 0
    for rid in run_ids:
        print("=" * 70)
        res = _report_run(session, rid)
        if res is None:
            print(f"=== run #{rid}: no stats files - skipped ===\n")
            skipped.append(rid)
            continue
        scanned += 1
        zero_count, _ = res
        if zero_count:
            bad_runs.append(rid)
            total_zero += zero_count
        print()

    print("=" * 70)
    print("# Grand summary")
    print(f"  runs in DB        : {len(run_ids)}")
    print(f"  scanned (w/ stats): {scanned}")
    print(f"  skipped (no stats): {len(skipped)}"
          + (f" -> {skipped}" if skipped else ""))
    if bad_runs:
        print(f"  runs with zero/suspect disk-network data: {bad_runs} "
              f"({total_zero} file(s) total)")
        print("  Next: run this script with --probe on an affected target to "
              "confirm whether psutil counters are None / not advancing.")
    else:
        print("  no runs show zero/suspect disk-network data.")
    return 0


# ---------------------------------------------------------------------------
# Live probe
# ---------------------------------------------------------------------------
def run_probe(interval: float) -> int:
    try:
        import psutil
    except ImportError:
        print("psutil not installed here — install it on the target and retry.")
        return 2

    d0 = psutil.disk_io_counters()
    n0 = psutil.net_io_counters()
    print(f"# psutil live probe ({interval}s window)\n")
    print(f"  disk_io_counters() -> {'None' if d0 is None else 'present'}")
    print(f"  net_io_counters()  -> {'None' if n0 is None else 'present'}")
    time.sleep(interval)
    d1 = psutil.disk_io_counters()
    n1 = psutil.net_io_counters()

    rc = 0
    if d0 is None or d1 is None:
        print("\n  DISK: counters are None on this host -> disk rates will "
              "ALWAYS be 0. (Linux: empty /proc/diskstats / container; "
              "Windows: enable disk perf counters.)")
        rc = 1
    else:
        dr = d1.read_bytes - d0.read_bytes
        dw = d1.write_bytes - d0.write_bytes
        print(f"\n  DISK delta: read={dr} bytes  write={dw} bytes  "
              f"-> {'advancing' if (dr or dw) else 'NOT advancing (idle?)'}")
    if n0 is None or n1 is None:
        print("  NET : counters are None on this host -> network rates will "
              "ALWAYS be 0.")
        rc = 1
    else:
        ns = n1.bytes_sent - n0.bytes_sent
        nr = n1.bytes_recv - n0.bytes_recv
        print(f"  NET  delta: sent={ns} bytes  recv={nr} bytes  "
              f"-> {'advancing' if (ns or nr) else 'NOT advancing (idle?)'}")
    return rc


# ---------------------------------------------------------------------------
def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("run_id", type=int, nargs="?",
                   help="baseline test run id to scan. Omit to scan ALL runs "
                        "one by one. Not needed with --probe.")
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--probe", action="store_true",
                   help="run a live psutil counter probe instead of scanning a run")
    p.add_argument("--interval", type=float, default=2.0,
                   help="probe window in seconds (default 2.0)")
    args = p.parse_args()

    if args.probe:
        return run_probe(args.interval)

    from sqlalchemy import create_engine  # noqa: E402
    from sqlalchemy.orm import Session  # noqa: E402
    from orchestrator.config.settings import load_config  # noqa: E402
    from orchestrator.models import orm as M  # noqa: E402,F401

    if args.db_url:
        url = args.db_url
    else:
        url = load_config(args.config).database.url

    engine = create_engine(url)
    with Session(engine) as session:
        if args.run_id is None:
            return run_offline_all(session)
        return run_offline(session, args.run_id)


if __name__ == "__main__":
    sys.exit(main())
