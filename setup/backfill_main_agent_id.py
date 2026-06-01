#!/usr/bin/env python3
"""Backfill baseline_test_runs.main_agent_id with a random existing agent.

The `main_agent_id` column is added NULLABLE (see
migrations/add_main_agent_id_to_baseline_test_runs.sql) so the ALTER works on
a non-empty table. This script then populates existing rows so the
cross-test comparison feature has data to work with: each baseline test run
gets a main_agent_id picked at random from the agents already in the DB.

READ-vs-WRITE: this WRITES to the DB. Defaults to only touching rows where
main_agent_id IS NULL; use --all to (re)assign every row. Use --dry-run to
preview without committing.

Run from the repo root (agent_perf_testing/):

    python setup/backfill_main_agent_id.py                 # fill NULLs only
    python setup/backfill_main_agent_id.py --dry-run        # preview
    python setup/backfill_main_agent_id.py --all --seed 42  # reassign all, reproducible
    python setup/backfill_main_agent_id.py --db-url sqlite:///orchestrator/local_test.db
"""
from __future__ import annotations

import argparse
import random
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from orchestrator.config.settings import load_config  # noqa: E402
from orchestrator.models import orm as M  # noqa: E402,F401
from orchestrator.models.orm import AgentORM, BaselineTestRunORM  # noqa: E402


def backfill(session: Session, *, only_null: bool, dry_run: bool,
             rng: random.Random) -> int:
    agents = session.query(AgentORM).order_by(AgentORM.id).all()
    if not agents:
        print("ERROR: no agents found in the DB — nothing to assign from.",
              file=sys.stderr)
        return 1
    agent_ids = [a.id for a in agents]
    agent_name = {a.id: a.name for a in agents}
    print(f"# {len(agent_ids)} agent(s) available: "
          f"{', '.join(f'{a.id}:{a.name}' for a in agents)}\n")

    q = session.query(BaselineTestRunORM)
    if only_null:
        q = q.filter(BaselineTestRunORM.main_agent_id.is_(None))
    runs = q.order_by(BaselineTestRunORM.id).all()

    if not runs:
        scope = "with NULL main_agent_id" if only_null else "at all"
        print(f"No baseline test runs {scope} — nothing to backfill.")
        return 0

    changed = 0
    for run in runs:
        chosen = rng.choice(agent_ids)
        before = run.main_agent_id
        print(f"  run #{run.id:<5} {str(run.name or '-')[:32]:<32} "
              f"main_agent_id {before} -> {chosen} ({agent_name[chosen]})")
        if not dry_run:
            run.main_agent_id = chosen
        changed += 1

    if dry_run:
        session.rollback()
        print(f"\n# DRY RUN — {changed} run(s) would be updated. No changes committed.")
    else:
        session.commit()
        print(f"\n# Committed — {changed} run(s) updated.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--all", action="store_true",
                   help="reassign every run (default: only rows where main_agent_id IS NULL)")
    p.add_argument("--dry-run", action="store_true",
                   help="preview assignments without committing")
    p.add_argument("--seed", type=int, default=None,
                   help="seed the RNG for reproducible assignments")
    args = p.parse_args()

    url = args.db_url or load_config(args.config).database.url
    rng = random.Random(args.seed)

    engine = create_engine(url)
    with Session(engine) as session:
        return backfill(session, only_null=not args.all,
                        dry_run=args.dry_run, rng=rng)


if __name__ == "__main__":
    sys.exit(main())
