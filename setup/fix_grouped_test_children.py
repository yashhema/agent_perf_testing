#!/usr/bin/env python3
"""One-shot fix for grouped-test child runs created before the
test_batch_phase_b bug fixes:

  - test_type was 'new_baseline' (parent's value) instead of 'compare'
  - compare_snapshot_id was None (parent's None) instead of the parent
    OS root snapshot
  - service_monitor_patterns / output_folders were '[]' / None due to
    resolve_target_config masking by parent's empty values

For every BaselineTestRunORM that has a TestBatchChildRunORM link AND
test_type='new_baseline' AND state='created' (no execution started),
this script:

  1. Sets test_type='compare'
  2. For each target: compare_snapshot_id := parent_target.test_snapshot_id
  3. Recomputes service_monitor_patterns + output_folders via
     resolve_target_config with parent values coerced to None.

Skips children whose state has progressed past 'created' (refuses to
modify a run mid-execution).

Usage:
    python orchestrator/setup/fix_grouped_test_children.py            # dry-run
    python orchestrator/setup/fix_grouped_test_children.py --apply    # commit
"""
from __future__ import annotations
import argparse
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORCH_SRC = os.path.join(REPO_ROOT, "orchestrator", "src")
if ORCH_SRC not in sys.path:
    sys.path.insert(0, ORCH_SRC)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true",
                   help="Commit changes (default is dry-run).")
    args = p.parse_args()

    from orchestrator.config.settings import load_config
    from orchestrator.models.database import SessionLocal, init_db
    from orchestrator.models.enums import BaselineTestType, BaselineTestState
    from orchestrator.models.orm import (
        BaselineTestRunORM, BaselineTestRunTargetORM,
        ServerORM, TestBatchChildRunORM,
    )
    from orchestrator.services.agent_set_config import resolve_target_config

    config_path = os.path.join(REPO_ROOT, "orchestrator", "config", "orchestrator.yaml")
    config = load_config(config_path)
    init_db(config.database.url)
    session = SessionLocal()

    try:
        children = (
            session.query(BaselineTestRunORM)
            .join(TestBatchChildRunORM,
                  TestBatchChildRunORM.baseline_test_run_id == BaselineTestRunORM.id)
            .all()
        )
        if not children:
            print("No grouped-test children found. Nothing to do.")
            return 0

        n_fixed = 0
        for child in children:
            link = (
                session.query(TestBatchChildRunORM)
                .filter(TestBatchChildRunORM.baseline_test_run_id == child.id)
                .first()
            )
            if not link:
                continue
            print(f"\n--- Child #{child.id}: {child.name!r} (agent_set={link.agent_set_name!r})")
            print(f"    test_type={child.test_type}  state={child.state}  parent_run_id={child.parent_run_id}")
            if child.state != BaselineTestState.created:
                print("    SKIP: state is not 'created' (refuse to modify mid-execution)")
                continue
            if child.test_type == BaselineTestType.compare:
                print("    SKIP: already test_type=compare")
                continue

            parent = session.get(BaselineTestRunORM, child.parent_run_id)
            if parent is None:
                print(f"    SKIP: parent {child.parent_run_id} missing")
                continue
            parent_targets = {
                t.target_id: t for t in
                session.query(BaselineTestRunTargetORM)
                .filter(BaselineTestRunTargetORM.baseline_test_run_id == parent.id)
                .all()
            }

            print(f"    fixing test_type -> compare")
            child.test_type = BaselineTestType.compare

            child_targets = (
                session.query(BaselineTestRunTargetORM)
                .filter(BaselineTestRunTargetORM.baseline_test_run_id == child.id)
                .all()
            )
            for ct in child_targets:
                parent_tgt = parent_targets.get(ct.target_id)
                if parent_tgt is None:
                    print(f"    target_id={ct.target_id}: parent target missing — leaving as-is")
                    continue
                old_compare = ct.compare_snapshot_id
                ct.compare_snapshot_id = parent_tgt.test_snapshot_id
                server = session.get(ServerORM, ct.target_id)
                patterns, folders = resolve_target_config(
                    session, server,
                    agent_set_ids=[link.agent_set_id],
                    request_patterns=parent_tgt.service_monitor_patterns or None,
                    request_folders=parent_tgt.output_folders or None,
                )
                old_patterns = ct.service_monitor_patterns
                old_folders = ct.output_folders
                ct.service_monitor_patterns = patterns
                ct.output_folders = folders
                print(f"    target_id={ct.target_id}: "
                      f"compare_snapshot_id {old_compare} -> {ct.compare_snapshot_id}; "
                      f"patterns {old_patterns!r} -> {patterns!r}; "
                      f"folders {old_folders!r} -> {folders!r}")
            n_fixed += 1

        if args.apply:
            session.commit()
            print(f"\nCOMMITTED. Fixed {n_fixed} child(ren).")
        else:
            session.rollback()
            print(f"\nDRY-RUN. Would fix {n_fixed} child(ren). Re-run with --apply to commit.")

    finally:
        session.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
