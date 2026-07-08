#!/usr/bin/env python3
"""Diagnose why the Default-Charts report's (b) Policy section is EMPTY.

Read-only. Section (b) is driven by
``export_default_charts._policy_rows(run_id)``, which only surfaces
``comparison_results`` rows where ``comparison_type='vs_baseline'`` AND
``result_data['rule_evaluations']`` is non-empty. So "empty (b)" has exactly
three causes, and this script tells you which one you have, per run:

  1. NO vs_baseline rows              -> recompute never wrote here (wrong DB,
                                         --dry-run only, or it aborted).
  2. Rows exist but ZERO rule evals   -> verdict=pending (empty stats) OR the
                                         tested agent has no active rules.
  3. Rows WITH rule evals (>0)        -> data is fine; the report is reading a
                                         different DB or exporting another run.

For each run it prints: run identity, comparison rows by type, every
vs_baseline row (target / load_profile / cycle / verdict / #rule_evaluations /
rule keys), and the tested agent(s) with their active-rule counts.

Usage (from repo root, agent_perf_testing/):
    python setup/diagnose_policy_rows.py 38 39
    python setup/diagnose_policy_rows.py 38 --db-url postgresql://orchestrator:orchestrator@127.0.0.1:5432/orchestrator
    python setup/diagnose_policy_rows.py 38 --config orchestrator/config/orchestrator.yaml
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))


def diagnose(session, run_id: int) -> None:
    from orchestrator.models.orm import (
        AgentORM,
        AnalysisRuleORM,
        BaselineTestRunORM,
        BaselineTestRunTargetORM,
        ComparisonResultORM,
        LoadProfileORM,
        ServerORM,
    )

    print("=" * 74)
    run = session.get(BaselineTestRunORM, run_id)
    if run is None:
        print(f"run #{run_id}: NOT FOUND in this database")
        return

    tt = run.test_type.value if run.test_type else None
    vd = run.verdict.value if run.verdict else None
    print(f"run #{run_id}  name={run.name!r}  test_type={tt}  "
          f"parent_run_id={run.parent_run_id}  run.verdict={vd}")

    # --- comparison rows by type ---
    all_rows = (session.query(ComparisonResultORM)
                .filter(ComparisonResultORM.baseline_test_run_id == run_id).all())
    by_type: dict = {}
    for r in all_rows:
        by_type[r.comparison_type] = by_type.get(r.comparison_type, 0) + 1
    print(f"  comparison_results by type: {by_type or '(NONE)'}")

    vb = [r for r in all_rows if r.comparison_type == "vs_baseline"]
    if not vb:
        print("  >>> CAUSE 1: NO vs_baseline rows for this run. Section (b) is empty.")
        print("      Fix: run recompute WITHOUT --dry-run, and confirm this is the "
              "same DB the report reads (see '# DB =' above).")
    else:
        srv = {s.id: s.hostname for s in session.query(ServerORM).all()}
        lpn = {lp.id: lp.name for lp in session.query(LoadProfileORM).all()}
        total_rules = 0
        print(f"  vs_baseline rows: {len(vb)}")
        print(f"    {'target':<22}{'load_profile':<16}{'cyc':>4} "
              f"{'verdict':<10}{'n_rules':>8}  rule_keys")
        for r in vb:
            evals = (r.result_data or {}).get("rule_evaluations") or []
            total_rules += len(evals)
            keys = sorted({(e.get("template_key") or e.get("rule_name") or "?")
                           for e in evals})
            v = (r.verdict.value if r.verdict is not None
                 and hasattr(r.verdict, "value") else str(r.verdict))
            print(f"    {str(srv.get(r.target_id, '?')):<22}"
                  f"{str(lpn.get(r.load_profile_id, '?')):<16}{r.cycle:>4} "
                  f"{v:<10}{len(evals):>8}  {','.join(keys[:6])}")
        print(f"  TOTAL rule_evaluations across vs_baseline rows: {total_rules}")
        if total_rules == 0:
            print("  >>> CAUSE 2: vs_baseline rows exist but hold ZERO rule "
                  "evaluations -> (b) empty.")
            print("      Either verdict=pending (empty/trimmed stats) or the tested "
                  "agent has no active rules (see below).")
        else:
            print("  >>> CAUSE 3: rule evaluations ARE present. The data is fine — "
                  "the report must be reading a DIFFERENT DB or exporting a "
                  "DIFFERENT run as 'current'. Confirm the exported run_id and DB.")

    # --- tested agents + active rule counts ---
    targets = (session.query(BaselineTestRunTargetORM)
               .filter(BaselineTestRunTargetORM.baseline_test_run_id == run_id).all())
    agent_ids = sorted({t.tested_agent_id for t in targets if t.tested_agent_id})
    print(f"  tested_agent_id(s): {agent_ids or '(none set on targets)'}")
    for aid in agent_ids:
        agent = session.get(AgentORM, aid)
        n = (session.query(AnalysisRuleORM)
             .filter(AnalysisRuleORM.agent_id == aid,
                     AnalysisRuleORM.is_active == True).count())  # noqa: E712
        name = getattr(agent, "name", "?")
        print(f"    agent #{aid} {name!r}: {n} active analysis rule(s)")
        if n == 0:
            print(f"      >>> agent #{aid} has NO active rules — the comparison stores "
                  "an empty rule_evaluations list, so (b) shows nothing for it. "
                  "Attach a rule preset to the agent, then recompute.")


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("run_ids", type=int, nargs="+", help="baseline_test_run id(s)")
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None, help="override DB url from config")
    args = p.parse_args()

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from orchestrator.config.settings import load_config

    config = load_config(args.config)
    url = args.db_url or config.database.url
    print(f"# DB = {url.split('@')[-1] if '@' in url else url}")

    engine = create_engine(url)
    with Session(engine) as session:
        for rid in args.run_ids:
            diagnose(session, rid)
    print("=" * 74)
    return 0


if __name__ == "__main__":
    sys.exit(main())
