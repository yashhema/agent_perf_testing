#!/usr/bin/env python3
"""Inspect a baseline test run's snapshot lineage + base-stats contamination.

Built to answer: "is the base snapshot for run <N> actually clean, or
does its stats file contain agent processes (e.g. Tanium)?"

Output:
  - One row per (target server, test snapshot, compare snapshot) showing
    snapshot names, who-was-tested, and when each snapshot was taken.
  - For each compare (base) snapshot, lists the stored stats files per
    LP/cycle and PEEKS each file: counts process_stats samples, lists
    distinct process names that appear, and flags any name matching the
    process_patterns of any Agent in the DB.
  - Same peek for the BaselineExecutionResult.stats_path (initial side).

Run:
    python setup/inspect_baseline_run.py 26
    python setup/inspect_baseline_run.py 26 --no-email
    python setup/inspect_baseline_run.py 26 --email-to me@x

Prereq: orchestrator DB reachable. Mail via local mailx (RHEL).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from orchestrator.config.settings import load_config  # noqa: E402
from orchestrator.models import orm as M  # noqa: E402,F401  -- registers models
from orchestrator.models.database import Base  # noqa: E402,F401


PEEK_BYTES_LIMIT = 50 * 1024 * 1024   # don't peek files >50MB
PEEK_SAMPLE_STRIDE = 10                # peek every 10th sample for speed

# Stats paths in the DB are stored as repo-relative strings like
# "results/24/server_7/stats/lp1_cycle1_stats.json". Resolution order:
#   1. as-is (absolute path)
#   2. CWD + path
#   3. each ancestor of CWD + path (up to filesystem root)
#   4. REPO/ + path  (script lives in <REPO>/setup/)
#   5. REPO/orchestrator/ + path
EXTRA_BASES: list[Path] = [REPO, REPO / "orchestrator"]


def _resolve_stats_path(path: str) -> Path | None:
    if not path:
        return None
    p = Path(path)
    if p.is_absolute() and p.exists():
        return p
    cwd = Path.cwd()
    candidates: list[Path] = [cwd / p]
    cur = cwd
    while cur != cur.parent:
        cur = cur.parent
        candidates.append(cur / p)
    for base in EXTRA_BASES:
        candidates.append(base / p)
    for c in candidates:
        if c.exists():
            return c
    return None


def _read_stats_file(path: str | None) -> dict | None:
    if not path:
        return None
    resolved = _resolve_stats_path(path)
    if resolved is None:
        return None
    try:
        if resolved.stat().st_size > PEEK_BYTES_LIMIT:
            return {"_too_big": resolved.stat().st_size, "_resolved": str(resolved)}
        with resolved.open("r") as f:
            data = json.load(f)
        data["_resolved"] = str(resolved)
        return data
    except (OSError, json.JSONDecodeError) as e:
        return {"_error": str(e), "_resolved": str(resolved)}


def _collect_process_names(stats: dict | None) -> dict:
    """Return {name: max_cpu_seen} across all sampled process_stats rows."""
    if not stats or "_error" in stats or "_too_big" in stats:
        return {}
    out: dict[str, float] = {}
    samples = stats.get("samples") or []
    for i, s in enumerate(samples):
        if i % PEEK_SAMPLE_STRIDE:
            continue
        for ps in s.get("process_stats") or []:
            name = ps.get("name")
            if not name:
                continue
            cpu = ps.get("cpu_percent") or 0.0
            if name not in out or cpu > out[name]:
                out[name] = cpu
    return out


def _agent_match_index(session: Session) -> list[tuple[int, str, list[re.Pattern]]]:
    """All AgentORM rows with compiled process_patterns regexes."""
    idx = []
    for a in session.query(M.AgentORM).all():
        pats = a.process_patterns or []
        compiled = []
        for p in pats:
            try:
                compiled.append(re.compile(p))
            except re.error:
                pass
        if compiled:
            idx.append((a.id, a.name, compiled))
    return idx


def _agents_matching(name: str, idx) -> list[str]:
    hits = []
    for aid, aname, pats in idx:
        if any(p.search(name) for p in pats):
            hits.append(f"{aname} (#{aid})")
    return hits


def inspect(session: Session, run_id: int) -> str:
    """Build a plain-text report. Returns the full string."""
    run = session.get(M.BaselineTestRunORM, run_id)
    if run is None:
        return f"baseline_test_run id {run_id} not found.\n"

    lines: list[str] = []
    p = lines.append

    p(f"== Baseline Test Run #{run.id} ==")
    p(f"  name        : {run.name}")
    p(f"  test_type   : {run.test_type.value if run.test_type else '-'}")
    p(f"  state       : {run.state.value if run.state else '-'}")
    p(f"  verdict     : {run.verdict.value if run.verdict else '-'}")
    p(f"  created_at  : {run.created_at}")
    p(f"  completed_at: {run.completed_at}")
    p("")

    agent_idx = _agent_match_index(session)
    p(f"-- Known agents in DB (with process_patterns): {len(agent_idx)} --")
    for aid, aname, pats in agent_idx:
        p(f"   #{aid:<4} {aname:<30} patterns={[p.pattern for p in pats]}")
    p("")

    targets = list(run.targets)
    p(f"-- Targets ({len(targets)}) --")
    for t in targets:
        srv = t.target
        p(f"  target_id={t.target_id}  hostname={srv.hostname if srv else '?'}")
        p(f"    tested_agent_id      = {t.tested_agent_id}")

        # Test snapshot
        ts = t.test_snapshot
        p(f"    test_snapshot_id     = {t.test_snapshot_id}  "
          f"name={ts.name if ts else '-'}  "
          f"taken_at={ts.created_at if ts else '-'}")

        # Compare (base) snapshot
        cs = t.compare_snapshot
        p(f"    compare_snapshot_id  = {t.compare_snapshot_id}  "
          f"name={cs.name if cs else '-'}  "
          f"taken_at={cs.created_at if cs else '-'}")
        if cs is None:
            p("    (no compare snapshot — nothing to peek for base)")
        else:
            # Per-LP/cycle stats files for the compare (base) snapshot
            pds = (session.query(M.SnapshotProfileDataORM)
                   .filter(M.SnapshotProfileDataORM.snapshot_id == cs.id)
                   .order_by(M.SnapshotProfileDataORM.load_profile_id,
                             M.SnapshotProfileDataORM.cycle).all())
            p(f"    base profile_data rows = {len(pds)}")
            for pd in pds:
                lp = session.get(M.LoadProfileORM, pd.load_profile_id)
                p(f"      LP={lp.name if lp else pd.load_profile_id} "
                  f"cycle={pd.cycle} stats_data={pd.stats_data!r}")
                stats = _read_stats_file(pd.stats_data)
                if stats is None:
                    p(f"        [stats file NOT FOUND — checked CWD={Path.cwd()}, "
                      f"REPO={REPO}, REPO/orchestrator]")
                    continue
                if "_error" in stats:
                    p(f"        [error reading {stats.get('_resolved','?')}: {stats['_error']}]")
                    continue
                if "_too_big" in stats:
                    p(f"        [{stats.get('_resolved','?')} too big: {stats['_too_big']} bytes]")
                    continue
                p(f"        resolved -> {stats.get('_resolved','?')}")
                names = _collect_process_names(stats)
                meta = stats.get("metadata") or {}
                p(f"        samples={meta.get('total_samples', '?')} "
                  f"duration_sec={meta.get('duration_sec', '?')} "
                  f"distinct_proc_names={len(names)}")
                # Show the top processes by max CPU% seen
                top = sorted(names.items(), key=lambda kv: -kv[1])[:25]
                # Flag agent matches
                flagged = []
                for nm, cpu in top:
                    matches = _agents_matching(nm, agent_idx)
                    flag = f"  <-- MATCHES AGENT(S): {', '.join(matches)}" if matches else ""
                    flagged.append(f"          {nm:<35} max_cpu%={cpu:<6.2f}{flag}")
                if flagged:
                    p("        Top processes (max CPU%, * = agent regex match):")
                    for line in flagged:
                        p(line)
                # Summary: any agent contamination?
                contam = sorted({
                    a for nm in names
                    for a in _agents_matching(nm, agent_idx)
                })
                if contam:
                    p(f"        *** BASE STATS CONTAINS AGENT-MATCHING PROCESSES: "
                      f"{', '.join(contam)} ***")

        # Initial (with-agent) execution stats
        exec_rows = (session.query(M.BaselineExecutionResultORM)
                     .filter(M.BaselineExecutionResultORM.baseline_test_run_id == run_id,
                             M.BaselineExecutionResultORM.server_id == t.target_id)
                     .order_by(M.BaselineExecutionResultORM.load_profile_id,
                               M.BaselineExecutionResultORM.cycle).all())
        p(f"    initial execution rows = {len(exec_rows)}")
        for e in exec_rows:
            lp = session.get(M.LoadProfileORM, e.load_profile_id)
            p(f"      LP={lp.name if lp else e.load_profile_id} "
              f"cycle={e.cycle} status={e.status} stats_path={e.stats_path!r}")
            stats = _read_stats_file(e.stats_path)
            if stats is None:
                p(f"        [stats file NOT FOUND — checked CWD={Path.cwd()}, "
                  f"REPO={REPO}, REPO/orchestrator]")
                continue
            if "_error" in stats:
                p(f"        [error reading {stats.get('_resolved','?')}: {stats['_error']}]")
                continue
            p(f"        resolved -> {stats.get('_resolved','?')}")
            names = _collect_process_names(stats)
            meta = stats.get("metadata") or {}
            p(f"        samples={meta.get('total_samples', '?')} "
              f"duration_sec={meta.get('duration_sec', '?')} "
              f"distinct_proc_names={len(names)}")
            contam = sorted({
                a for nm in names
                for a in _agents_matching(nm, agent_idx)
            })
            if contam:
                p(f"        Agents detected in this stats file: {', '.join(contam)}")
            else:
                p("        No agent-matching processes detected.")

        p("")

    return "\n".join(lines)


def mail_text(body: str, recipient: str, subject: str) -> int:
    if not shutil.which("mail"):
        print("  [error] 'mail' not installed. sudo dnf install mailx", file=sys.stderr)
        return 1
    cmd = ["mail", "-s", subject, recipient]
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
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_id", type=int)
    ap.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    ap.add_argument("--db-url", default=None)
    ap.add_argument("--email-to", default="rajesh.bhardwaj@fiserv.com")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--output", type=Path, default=None,
                    help="also write the report to this file")
    args = ap.parse_args()

    if args.db_url:
        url = args.db_url
    else:
        cfg = load_config(args.config)
        url = cfg.database.url

    print(f"# DB     = {url.split('@')[-1] if '@' in url else url}")
    print(f"# run_id = {args.run_id}")

    engine = create_engine(url)
    with Session(engine) as session:
        report = inspect(session, args.run_id)

    print(report)

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8")
        print(f"# wrote {args.output}")

    if args.no_email or not args.email_to:
        return 0

    subject = f"Base-snapshot inspection — run {args.run_id}"
    return mail_text(report, args.email_to, subject)


if __name__ == "__main__":
    sys.exit(main())
