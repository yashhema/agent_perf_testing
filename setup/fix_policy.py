#!/usr/bin/env python3
"""ONE-SHOT setup: make the report's Policy (pass/fail) section work for a run.

You give it the run id(s). It does the whole thing end to end so you don't have
to run the individual scripts:

    1. finds the tested (main) agent(s) for the run(s)
    2. if an agent has NO analysis rules, applies a preset (default: standard)
       — an agent with no rules makes every comparison pass vacuously and the
       Policy section stays empty. Agents that already have rules are left
       alone (use --force-rules to reapply).
    3. recomputes each run's vs_baseline verdicts against the correct base
    4. verifies the Policy section will now populate and prints a summary

This is a ONE-TIME repair for older runs. New runs on the current orchestrator
already do steps 2-3 automatically (new agents now get the 'standard' preset on
creation), so you should not need this for fresh tests.

Usage (from repo root, agent_perf_testing/):
    python setup/fix_policy.py 38 39
    python setup/fix_policy.py 38 39 --preset strict --with-system-p95-p99
    python setup/fix_policy.py 38 39 --dry-run       # show the plan, no writes
    python setup/fix_policy.py 38 39 --force-rules    # reapply preset even if rules exist
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))


def _load_sibling(name: str):
    """Load another setup/ script as a module so we can reuse its functions."""
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).with_name(name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tested_agent_ids(session, run_ids):
    from orchestrator.models.orm import BaselineTestRunTargetORM
    rows = (session.query(BaselineTestRunTargetORM)
            .filter(BaselineTestRunTargetORM.baseline_test_run_id.in_(run_ids)).all())
    return sorted({t.tested_agent_id for t in rows if t.tested_agent_id})


def _policy_row_count(session, run_id):
    """(vs_baseline rows, total rule_evaluations) for a run."""
    from orchestrator.models.orm import ComparisonResultORM
    rows = (session.query(ComparisonResultORM)
            .filter(ComparisonResultORM.baseline_test_run_id == run_id,
                    ComparisonResultORM.comparison_type == "vs_baseline").all())
    n_rules = sum(len((r.result_data or {}).get("rule_evaluations") or [])
                  for r in rows)
    return len(rows), n_rules


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("run_ids", type=int, nargs="+", help="baseline_test_run id(s)")
    p.add_argument("--preset", default="standard",
                   help="standard | strict | lenient (default: standard)")
    p.add_argument("--with-system-p95-p99", action="store_true",
                   help="also add system sys_cpu_delta_p95/p99 as verdict rules")
    p.add_argument("--force-rules", action="store_true",
                   help="reapply the preset even if the agent already has rules")
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None, help="override DB url from config")
    p.add_argument("--results-dir", default=None,
                   help="override results_dir for stats-file resolution")
    p.add_argument("--dry-run", action="store_true",
                   help="show the full plan; write nothing")
    args = p.parse_args()

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from orchestrator.config.settings import load_config
    from orchestrator.models.orm import AnalysisRuleORM

    apply_rules = _load_sibling("apply_rules")
    recompute_comparisons = _load_sibling("recompute_comparisons")

    config = load_config(args.config)
    url = args.db_url or config.database.url
    results_dir = args.results_dir or config.results_dir
    print(f"# DB      = {url.split('@')[-1] if '@' in url else url}")
    print(f"# runs    = {args.run_ids}   preset={args.preset}   dry_run={args.dry_run}\n")

    engine = create_engine(url)
    with Session(engine) as session:
        # ---- Step 1: which agent(s) ----
        agent_ids = _tested_agent_ids(session, args.run_ids)
        print(f"=== STEP 1: tested (main) agent(s) for runs {args.run_ids}: "
              f"{agent_ids or '(NONE — targets have no tested_agent_id!)'}")
        if not agent_ids:
            print("  Cannot proceed: no tested agent found on these runs.")
            return 1

        # ---- Step 2: ensure each agent has rules ----
        print("\n=== STEP 2: analysis rules")
        for aid in agent_ids:
            have = (session.query(AnalysisRuleORM)
                    .filter(AnalysisRuleORM.agent_id == aid,
                            AnalysisRuleORM.is_active == True).count())  # noqa: E712
            if have and not args.force_rules:
                print(f"  agent #{aid}: already has {have} active rule(s) — leaving as is "
                      "(use --force-rules to reapply).")
                continue
            print(f"  agent #{aid}: applying preset '{args.preset}'"
                  + (" (+system p95/p99)" if args.with_system_p95_p99 else "") + " ...")
            rc = apply_rules.apply(session, aid, args.preset,
                                   args.with_system_p95_p99, args.dry_run)
            if rc != 0:
                print(f"  [error] applying rules to agent #{aid} failed; aborting.")
                return rc

        # ---- Step 3: recompute each run ----
        print("\n=== STEP 3: recompute vs_baseline verdicts")
        for rid in args.run_ids:
            print(f"\n--- run #{rid} ---")
            rc = recompute_comparisons.recompute(
                session, config, rid, args.dry_run, results_dir)
            if rc != 0:
                print(f"  [warn] recompute for run #{rid} returned {rc} "
                      "(see message above).")

        # ---- Step 4: verify ----
        print("\n=== STEP 4: verify Policy section")
        if args.dry_run:
            print("  (dry-run — no changes were made; run again without --dry-run "
                  "to apply, then this will show the populated counts.)")
            return 0
        ok = True
        for rid in args.run_ids:
            n_rows, n_rules = _policy_row_count(session, rid)
            status = "OK" if n_rules > 0 else "STILL EMPTY"
            if n_rules == 0:
                ok = False
            print(f"  run #{rid}: {n_rows} vs_baseline row(s), {n_rules} policy "
                  f"finding(s)  -> {status}")
        print("\n# DONE. " + (
            "Policy section will now populate — regenerate the report."
            if ok else
            "Some runs still have 0 findings — run "
            "'python setup/diagnose_policy_rows.py " +
            " ".join(map(str, args.run_ids)) + "' to see why "
            "(likely empty/pending stats)."))
        return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
