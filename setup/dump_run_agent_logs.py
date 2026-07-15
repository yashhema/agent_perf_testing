#!/usr/bin/env python3
"""Dump the full agent (Tanium by default) story for a baseline run from the
on-disk logs + DB, per target server. Answers "was the agent running at install
time / after revert, and did stats get captured?" without hunting through
folders. Read-only.

For each target it prints:
  1. DB context: tested_agent, stored service_monitor_patterns.
  2. INSTALL-TIME (artifacts/batch_logs/<batch>/<server>/<set>/verify_running/):
     summary.txt + the per-agent probe + the agent's rows from the process table
     -> was the agent RUNNING when the snapshot was taken.
  3. RUN-TIME (results/<run>/preflight/server_<id>/): Agent Startup step output +
     presence_*.txt -> was it running after revert (new pre-flight gate).
  4. STATS CAPTURE (results/<run>/server_<id>/stats/*.json): how many
     process_stats rows matched the agent -> did the run actually record it.

Run on the ORCHESTRATOR box (where artifacts/ + results/ live):

    python setup/dump_run_agent_logs.py 46
    python setup/dump_run_agent_logs.py 46 --agent tanium
    python setup/dump_run_agent_logs.py 46 --base-dir /opt/fiserv/myproj/agent_perf_testing/orchestrator
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine                                   # noqa: E402
from sqlalchemy.orm import Session                                     # noqa: E402

from orchestrator.config.settings import load_config                   # noqa: E402
from orchestrator.models.orm import (                                  # noqa: E402
    AgentORM, ServerORM, BaselineTestRunTargetORM, TestBatchChildRunORM,
    BaselineExecutionResultORM,
)
from orchestrator.services.agent_presence import resolve_stat_patterns  # noqa: E402


def _p(s=""):
    print(s)


def _bar(title):
    _p("\n" + "=" * 78)
    _p(title)
    _p("=" * 78)


def _tail(path: Path, n: int):
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as e:
        return f"<could not read {path}: {e}>"
    return "\n".join(lines[-n:]) if lines else "(empty)"


def _find_dir(cands):
    for c in cands:
        if c and Path(c).is_dir():
            return Path(c)
    return None


def _resolve_roots(cfg, base_dir):
    """Return (artifacts_root, results_root) trying sensible locations."""
    bases = [base_dir, str(REPO / "orchestrator"), str(REPO), "."]
    art = _find_dir([str(Path(b) / "artifacts" / "batch_logs") for b in bases if b])
    rd = cfg.results_dir
    if Path(rd).is_absolute():
        res = Path(rd) if Path(rd).is_dir() else None
    else:
        res = _find_dir([str(Path(b) / rd) for b in bases if b])
    return art, res


def _match_names(patterns, procstats):
    comp = []
    for p in patterns:
        try:
            comp.append(re.compile(p))
        except re.error:
            pass
    hits, names = 0, {}
    for ps in procstats:
        nm = ps.get("name", "")
        names[nm] = names.get(nm, 0) + 1
        if any(c.search(nm) for c in comp):
            hits += 1
    return hits, names


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_id", type=int)
    ap.add_argument("--agent", default="tanium", help="agent name substring (default: tanium)")
    ap.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    ap.add_argument("--db-url", default=None)
    ap.add_argument("--base-dir", default=None,
                    help="dir containing artifacts/ and results/ (default: auto)")
    ap.add_argument("--tail", type=int, default=60)
    a = ap.parse_args()

    cfg = load_config(a.config)
    db_url = a.db_url or cfg.database.url
    art_root, res_root = _resolve_roots(cfg, a.base_dir)
    _p(f"# run={a.run_id} agent~'{a.agent}' db={db_url}")
    _p(f"# artifacts/batch_logs root: {art_root or 'NOT FOUND'}")
    _p(f"# results root:              {res_root or 'NOT FOUND'} (cfg.results_dir={cfg.results_dir})")

    eng = create_engine(db_url)
    with Session(eng) as s:
        agent = next((x for x in s.query(AgentORM).all()
                      if a.agent.lower() in (x.name or "").lower()
                      or a.agent.lower() in (x.vendor or "").lower()), None)
        if not agent:
            _p(f"No agent matches '{a.agent}'.")
            return 1

        links = (s.query(TestBatchChildRunORM)
                 .filter(TestBatchChildRunORM.baseline_test_run_id == a.run_id).all())
        batch_ids = sorted({link.batch_id for link in links})
        set_ids = sorted({link.agent_set_id for link in links})
        _p(f"# batches for this run: {batch_ids or '(none — standalone/OS run?)'}  "
           f"agent_sets: {set_ids}")

        targets = (s.query(BaselineTestRunTargetORM)
                   .filter(BaselineTestRunTargetORM.baseline_test_run_id == a.run_id).all())
        if not targets:
            _p("No targets for this run.")
            return 1

        for t in targets:
            srv = s.get(ServerORM, t.target_id)
            if not srv:
                continue
            _bar(f"SERVER {srv.hostname} (id={srv.id})  tested_agent_id={t.tested_agent_id}")
            ta = s.get(AgentORM, t.tested_agent_id) if t.tested_agent_id else None
            _p(f"  tested_agent: {ta.name if ta else 'NULL'}   "
               f"(dumping for '{agent.name}')")
            _p(f"  stored service_monitor_patterns: {t.service_monitor_patterns}")
            patterns, _src = resolve_stat_patterns(s, agent, srv)

            # ---- 2. INSTALL-TIME verify_running ----
            _p("\n  -- INSTALL-TIME: verify_running (was the agent running before snapshot?) --")
            found_vr = False
            if art_root:
                for bid in batch_ids:
                    for setid in set_ids:
                        vr = art_root / str(bid) / str(srv.id) / str(setid) / "verify_running"
                        if not vr.is_dir():
                            continue
                        found_vr = True
                        summ = vr / "summary.txt"
                        if summ.exists():
                            _p(f"    [summary] {summ}")
                            for ln in _tail(summ, a.tail).splitlines():
                                _p(f"      {ln}")
                        for probe in vr.glob(f"agent_*{agent.name.split()[0]}*"):
                            _p(f"    [probe] {probe.name}")
                            for ln in _tail(probe, a.tail).splitlines():
                                _p(f"      {ln}")
                        pe = vr / "process_enumeration.txt"
                        if pe.exists():
                            txt = pe.read_text(encoding="utf-8", errors="replace")
                            hits = [l for l in txt.splitlines()
                                    if agent.name.split()[0].lower() in l.lower()]
                            _p(f"    [process table rows matching '{agent.name.split()[0]}']: "
                               f"{len(hits)}")
                            for l in hits[:15]:
                                _p(f"      {l.strip()}")
            if not found_vr:
                _p("    (no verify_running logs found — batch install may not have run "
                   "for this server, or artifacts root is wrong; use --base-dir)")

            # ---- 3. RUN-TIME preflight (Agent Startup + presence gate) ----
            _p("\n  -- RUN-TIME: preflight (Agent Startup + presence after revert) --")
            pf = (res_root / str(a.run_id) / "preflight" / f"server_{srv.id}") if res_root else None
            if pf and pf.is_dir():
                for f in sorted(pf.rglob("*")):
                    if f.is_file():
                        _p(f"    [{f.relative_to(pf)}]")
                        for ln in _tail(f, a.tail).splitlines():
                            _p(f"      {ln}")
            else:
                _p("    (no preflight logs — this run predates the Agent Startup/gate "
                   "code, or the orchestrator wasn't restarted with it.)")

            # ---- 4. STATS CAPTURE ----
            _p("\n  -- STATS CAPTURE: did the run record agent process_stats? --")
            rows = (s.query(BaselineExecutionResultORM)
                    .filter(BaselineExecutionResultORM.baseline_test_run_id == a.run_id,
                            BaselineExecutionResultORM.server_id == srv.id).all())
            if not rows:
                _p("    (no execution-result rows for this server in the run.)")
            for er in rows:
                peek = "no stats_path"
                if er.stats_path and Path(er.stats_path).exists():
                    try:
                        data = json.loads(Path(er.stats_path).read_text(encoding="utf-8"))
                        samples = data.get("samples") or []
                        allps = [ps for smp in samples for ps in (smp.get("process_stats") or [])]
                        hits, names = _match_names(patterns, allps)
                        top = sorted(names.items(), key=lambda kv: -kv[1])[:8]
                        peek = (f"{len(samples)} samples, {hits} process_stats match "
                                f"{patterns}; names: {', '.join(n for n, _ in top) or '(none)'}")
                    except Exception as e:
                        peek = f"stats read error: {e}"
                elif er.stats_path:
                    peek = f"stats_path missing on disk: {er.stats_path}"
                _p(f"    LP={er.load_profile_id} cycle={er.cycle} cpu_avg={er.cpu_avg} "
                   f"mem_avg={er.mem_avg} -> {peek}")

    _p("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
