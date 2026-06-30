#!/usr/bin/env python3
"""Backfill main_agent_id for existing grouped tests (and their child runs).

The grouped test now declares a PRIMARY agent (test_batches.main_agent_id) — the
"agent of interest" join key for version-to-version / cross-test comparison —
which Phase B propagates to each child baseline_test_runs.main_agent_id.

Batches created before this feature have main_agent_id = NULL, and so do the
child runs they generated. This script backfills both, using ANY agent the
batch is testing (any agent in its agent sets), so existing setups keep working
and become comparable. It NEVER overwrites a non-NULL value.

  test_batches.main_agent_id        <- any agent in the batch's agent_set_ids
  baseline_test_runs.main_agent_id  <- the batch's main_agent_id (else any agent
                                       in that child's own agent_set)

Dry run by default; pass --apply to write.

    python setup/backfill_grouped_test_main_agent.py            # dry run
    python setup/backfill_grouped_test_main_agent.py --apply
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))


def _agents_in_sets(session, agent_set_ids):
    from orchestrator.models.orm import SubgroupAgentORM
    if not agent_set_ids:
        return []
    rows = (session.query(SubgroupAgentORM)
            .filter(SubgroupAgentORM.subgroup_def_id.in_(list(agent_set_ids))).all())
    return sorted({r.agent_id for r in rows})


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--apply", action="store_true", help="write (default dry run)")
    args = p.parse_args()

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from orchestrator.config.settings import load_config
    from orchestrator.models.orm import (
        TestBatchORM, TestBatchChildRunORM, BaselineTestRunORM,
    )

    url = args.db_url or load_config(args.config).database.url
    engine = create_engine(url)

    batches_set = 0
    children_set = 0
    with Session(engine) as session:
        batches = session.query(TestBatchORM).all()
        print(f"# {len(batches)} grouped test(s)\n")
        for b in batches:
            # Resolve the batch's primary agent ONCE (local var, so dry-run
            # mirrors apply exactly even though we don't mutate in dry-run).
            resolved_batch_main = b.main_agent_id
            if resolved_batch_main is None:
                ids = _agents_in_sets(session, b.agent_set_ids or [])
                resolved_batch_main = ids[0] if ids else None
                if resolved_batch_main is not None:
                    print(f"  [batch #{b.id}] main_agent_id -> {resolved_batch_main} "
                          f"(from sets {b.agent_set_ids})")
                    if args.apply:
                        b.main_agent_id = resolved_batch_main
                    batches_set += 1
                else:
                    print(f"  [batch #{b.id}] no agents in sets — left NULL")
            else:
                print(f"  [batch #{b.id}] already set ({b.main_agent_id})")

            # child runs — all inherit the batch's primary agent (fall back to
            # any agent in the child's own set only if the batch couldn't resolve)
            child_links = (session.query(TestBatchChildRunORM)
                           .filter(TestBatchChildRunORM.batch_id == b.id).all())
            for cl in child_links:
                child = session.get(BaselineTestRunORM, cl.baseline_test_run_id)
                if child is None or child.main_agent_id is not None:
                    continue
                resolved = resolved_batch_main
                if resolved is None:
                    ids = _agents_in_sets(session, [cl.agent_set_id])
                    resolved = ids[0] if ids else None
                if resolved is not None:
                    print(f"    [child run #{child.id}] main_agent_id -> {resolved}")
                    if args.apply:
                        child.main_agent_id = resolved
                    children_set += 1
        if args.apply:
            session.commit()

    print(f"\n# {'APPLIED' if args.apply else 'DRY RUN'}: "
          f"{batches_set} batch(es), {children_set} child run(s) set")
    if not args.apply and (batches_set or children_set):
        print("  Re-run with --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
