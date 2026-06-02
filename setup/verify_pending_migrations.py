#!/usr/bin/env python3
"""Read-only sanity check for the pending baseline-feature migrations.

Verifies, against the live DB, whether each of the five pending migrations
has been applied, and whether the main_agent_id backfill is ready / done.
Nothing is written - every query is read-only (inspector reflection +
SELECTs). Works on PostgreSQL (prod) and SQL Server / SQLite (dev) via the
SQLAlchemy inspector, so the same check runs everywhere.

What it checks (in dependency order - the order the migrations must run):

  1. add_grouped_tests_postgres.sql
       -> 5 tables exist: agent_installers, test_batches,
          test_batch_server_snapshot_status, test_batch_child_runs,
          test_batch_agent_step_status
  2. add_verifying_status_to_tbsss_postgres.sql
       -> the ck_tbsss_status CHECK on test_batch_server_snapshot_status
          allows 'verifying'
  3. add_singletime_live_action.sql
       -> agent_installers has singletime_setup + live_action columns
  4. add_monitored_directories_and_server_output_folders.sql
       -> agent_detection_rules.monitored_directories + servers.output_folders
  5. add_main_agent_id_to_baseline_test_runs.sql
       -> baseline_test_runs.main_agent_id column exists

  + backfill readiness: agents present, and how many baseline_test_runs
    rows still have NULL main_agent_id.

Exit code: 0 if every migration is applied; 1 if anything is pending or an
error occurred. The closing summary lists exactly which migrations still
need to run, in order.

Run from the repo root (agent_perf_testing/):

    python setup/verify_pending_migrations.py
    python setup/verify_pending_migrations.py --db-url postgresql://...
    python setup/verify_pending_migrations.py --config orchestrator/config/orchestrator.yaml
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine, inspect, text  # noqa: E402

from orchestrator.config.settings import load_config  # noqa: E402

OK = "[ OK ]"
NO = "[FAIL]"
WARN = "[WARN]"


def _has_table(insp, name: str) -> bool:
    try:
        return insp.has_table(name)
    except Exception:
        return name in set(insp.get_table_names())


def _columns(insp, table: str) -> set[str]:
    try:
        return {c["name"] for c in insp.get_columns(table)}
    except Exception:
        return set()


def _check_constraint_text(engine, insp, table: str) -> str:
    """Concatenated text of all CHECK constraints on `table` (best effort)."""
    try:
        ccs = insp.get_check_constraints(table)
        joined = " ".join((c.get("sqltext") or "") for c in ccs)
        if joined.strip():
            return joined
    except Exception:
        pass
    # Dialect fallbacks (inspector reflection of CHECK text is patchy).
    try:
        if engine.dialect.name == "postgresql":
            sql = text(
                "SELECT pg_get_constraintdef(c.oid) "
                "FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
                "WHERE t.relname = :t AND c.contype = 'c'"
            )
        elif engine.dialect.name in ("mssql", "pyodbc"):
            sql = text(
                "SELECT cc.definition FROM sys.check_constraints cc "
                "JOIN sys.tables tt ON tt.object_id = cc.parent_object_id "
                "WHERE tt.name = :t"
            )
        else:
            return ""
        with engine.connect() as conn:
            rows = conn.execute(sql, {"t": table}).fetchall()
        return " ".join(str(r[0]) for r in rows if r[0])
    except Exception:
        return ""


def _scalar(engine, sql: str):
    with engine.connect() as conn:
        return conn.execute(text(sql)).scalar()


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    args = p.parse_args()

    try:
        url = args.db_url or load_config(args.config).database.url
    except Exception as exc:  # noqa: BLE001
        print(f"{NO} could not load DB config: {exc}", file=sys.stderr)
        return 1

    try:
        engine = create_engine(url)
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001
        print(f"{NO} cannot connect to DB ({url!r}): {exc}", file=sys.stderr)
        return 1

    insp = inspect(engine)
    print(f"# Connected: dialect={engine.dialect.name}\n")

    pending: list[str] = []   # migration files still to run, in order
    errors: list[str] = []

    # ---- 1. grouped tests --------------------------------------------------
    gt_tables = [
        "agent_installers", "test_batches", "test_batch_server_snapshot_status",
        "test_batch_child_runs", "test_batch_agent_step_status",
    ]
    missing_tables = [t for t in gt_tables if not _has_table(insp, t)]
    if missing_tables:
        print(f"{NO} 1. grouped tests        missing: {', '.join(missing_tables)}")
        pending.append("add_grouped_tests_postgres.sql")
    else:
        print(f"{OK} 1. grouped tests        all 5 tables present")

    have_installers = _has_table(insp, "agent_installers")
    have_tbsss = _has_table(insp, "test_batch_server_snapshot_status")

    # ---- 2. verifying status -----------------------------------------------
    if not have_tbsss:
        print(f"{WARN} 2. verifying status     table test_batch_server_snapshot_status "
              f"absent -> run grouped tests first")
        pending.append("add_verifying_status_to_tbsss_postgres.sql")
    else:
        ctext = _check_constraint_text(engine, insp, "test_batch_server_snapshot_status")
        if not ctext:
            print(f"{WARN} 2. verifying status     could not read CHECK text on this "
                  f"dialect; verify manually")
            errors.append("verifying-status CHECK not readable")
        elif "verifying" in ctext.lower():
            print(f"{OK} 2. verifying status     'verifying' allowed in ck_tbsss_status")
        else:
            print(f"{NO} 2. verifying status     'verifying' NOT in ck_tbsss_status")
            pending.append("add_verifying_status_to_tbsss_postgres.sql")

    # ---- 3. singletime + live action ---------------------------------------
    if not have_installers:
        print(f"{WARN} 3. singletime/live      table agent_installers absent "
              f"-> run grouped tests first")
        pending.append("add_singletime_live_action.sql")
    else:
        cols = _columns(insp, "agent_installers")
        missing = [c for c in ("singletime_setup", "live_action") if c not in cols]
        if missing:
            print(f"{NO} 3. singletime/live      agent_installers missing: {', '.join(missing)}")
            pending.append("add_singletime_live_action.sql")
        else:
            print(f"{OK} 3. singletime/live      singletime_setup + live_action present")

    # ---- 4. monitored dirs + output folders --------------------------------
    m1 = "monitored_directories" in _columns(insp, "agent_detection_rules")
    m2 = "output_folders" in _columns(insp, "servers")
    if m1 and m2:
        print(f"{OK} 4. monitored dirs       monitored_directories + output_folders present")
    else:
        miss = []
        if not m1:
            miss.append("agent_detection_rules.monitored_directories")
        if not m2:
            miss.append("servers.output_folders")
        print(f"{NO} 4. monitored dirs       missing: {', '.join(miss)}")
        pending.append("add_monitored_directories_and_server_output_folders.sql")

    # ---- 5. main_agent_id --------------------------------------------------
    has_main_agent = "main_agent_id" in _columns(insp, "baseline_test_runs")
    if has_main_agent:
        print(f"{OK} 5. main_agent_id        baseline_test_runs.main_agent_id present")
    else:
        print(f"{NO} 5. main_agent_id        baseline_test_runs.main_agent_id missing")
        pending.append("add_main_agent_id_to_baseline_test_runs.sql")

    # ---- backfill readiness (informational) --------------------------------
    print()
    try:
        agent_count = _scalar(engine, "SELECT COUNT(*) FROM agents")
    except Exception as exc:  # noqa: BLE001
        agent_count = None
        errors.append(f"agents count failed: {exc}")
    if has_main_agent:
        try:
            total = _scalar(engine, "SELECT COUNT(*) FROM baseline_test_runs")
            nulls = _scalar(
                engine, "SELECT COUNT(*) FROM baseline_test_runs WHERE main_agent_id IS NULL")
            if agent_count in (0, None):
                print(f"{WARN} backfill: column ready but {agent_count} agents - backfill "
                      f"has nothing to assign from")
            elif nulls == 0:
                print(f"{OK} backfill: done - 0/{total} baseline_test_runs have NULL "
                      f"main_agent_id ({agent_count} agents)")
            else:
                print(f"{WARN} backfill: pending - {nulls}/{total} baseline_test_runs still "
                      f"NULL ({agent_count} agents). Run setup/backfill_main_agent_id.py")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"backfill readiness check failed: {exc}")
            print(f"{NO} backfill: readiness check error: {exc}")
    else:
        print(f"{WARN} backfill: main_agent_id column absent - run migration 5 first, "
              f"then setup/backfill_main_agent_id.py ({agent_count} agents present)")

    # ---- summary -----------------------------------------------------------
    print("\n" + "=" * 60)
    if errors:
        print("Errors / unverifiable items:")
        for e in errors:
            print(f"  - {e}")
    if not pending and not errors:
        print("OK - all 5 migrations are applied.")
        return 0
    if not pending and errors:
        print("Migrations look applied, but some checks could not be verified "
              "(see above). Review manually.")
        return 1
    # De-dupe while preserving order.
    seen: set[str] = set()
    ordered = [m for m in pending if not (m in seen or seen.add(m))]
    print("PENDING - run these migrations IN THIS ORDER on this DB:")
    for i, m in enumerate(ordered, 1):
        print(f"  {i}. orchestrator/migrations/{m}")
    if "add_main_agent_id_to_baseline_test_runs.sql" in ordered or not has_main_agent:
        print("  then: python setup/backfill_main_agent_id.py --dry-run  (then without --dry-run)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
