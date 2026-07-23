#!/usr/bin/env python3
"""Export test-run results to the common GCS storage area (CLI).

Thin wrapper over `orchestrator.services.gcs_export` -- the same code the Data
Export page uses. Bucket layout, identity and overwrite rules live in that
module and in `orchestrator/docs/COMMON_STORAGE_DECISIONS.md`.

Tracking: every `--execute` attempt (success or failure) is recorded in the
`gcs_export_events` table (the page and `list` read status from there). Dry runs
print a preview and write nothing.

Usage (run from the repo root)
------------------------------
    python setup/export_to_gcs.py list
    python setup/export_to_gcs.py export 41                 # dry-run preview
    python setup/export_to_gcs.py export 41 --execute
    python setup/export_to_gcs.py export 41 42 43 --execute
    python setup/export_to_gcs.py export 41 --execute --force    # replace baseline
    python setup/export_to_gcs.py batch 6 --execute             # baseline + all children

    # connection / location overrides
    --config <orchestrator.yaml>   --db-url <sqlalchemy url>   --results-dir <dir>
    --gcp-config orchestrator/config/gcs_export.json   --bucket --prefix --key-file
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))


def _kind_for(session, run_id: int) -> str:
    from orchestrator.models.orm import BaselineTestRunORM
    from orchestrator.models.enums import BaselineTestType
    run = session.get(BaselineTestRunORM, run_id)
    if run is not None and run.test_type == BaselineTestType.new_baseline:
        return "baseline"
    return "individual"


def _print_run_result(run_id: int, res: dict) -> None:
    print(f"\n=== run {run_id} ({res.get('kind')}) ===")
    for w in res.get("warnings", []):
        print(f"[warn] {w}", file=sys.stderr)
    for e in res.get("errors", []):
        print(f"[ERROR] {e}", file=sys.stderr)
    for host, h in (res.get("hosts") or {}).items():
        print(f"host   : {host}")
        for remote in h["files"]:
            print(f"  -> {remote}")
    for he in res.get("host_errors", []):
        print(f"[ERROR] {he.get('host')}: {he['message']}", file=sys.stderr)
    print(f"status : {res.get('status')}  "
          f"({res.get('files_uploaded', 0)} objects, {res.get('bytes', 0):,} B)")


def cmd_list(session) -> int:
    from orchestrator.models.orm import BaselineTestRunORM
    from orchestrator.services import gcs_export
    run_latest, _ = gcs_export.latest_events(session)
    runs = (session.query(BaselineTestRunORM)
            .order_by(BaselineTestRunORM.id.desc()).all())
    print(f"{'run':>5}  {'type':<28} {'template':<16} {'agent':<14} "
          f"{'status':<9} {'exported (UTC)':<22}")
    print("-" * 100)
    for run in runs:
        template = run.scenario.template_type.value if run.scenario else "?"
        agent = run.main_agent.name if run.main_agent else "-"
        ev = run_latest.get(run.id)
        st = ev["status"] if ev else "-"
        when = ev["exported_at"] if ev else "-"
        print(f"{run.id:>5}  {run.test_type.value:<28} {template:<16} "
              f"{agent:<14} {st:<9} {when:<22}")
    return 0


def _gcp_from_args(args):
    from orchestrator.services import gcs_export
    gcp_config_path = Path(args.gcp_config)
    gcp = gcs_export.load_gcp_config(gcp_config_path)
    bucket = args.bucket or gcp.get("bucket")
    prefix = args.prefix or gcp.get("prefix") or "agentperformancemanagement"
    if args.key_file:
        gcp["key_file"] = args.key_file
    return gcp, gcp_config_path, bucket, prefix


def cmd_export(session, args, results_dir: Path) -> int:
    from orchestrator.services import gcs_export
    gcp, gcp_config_path, bucket, prefix = _gcp_from_args(args)
    if args.execute and not bucket:
        raise SystemExit(f"no bucket configured -- set it in {gcp_config_path} or --bucket")

    exit_code = 0
    for run_id in args.run_ids:
        kind = _kind_for(session, run_id)
        res = gcs_export.export_run(
            session, run_id, kind=kind, gcp=gcp, bucket=bucket, prefix=prefix,
            results_dir=results_dir, gcp_config_path=gcp_config_path,
            execute=args.execute, force=args.force, triggered_by="cli")
        _print_run_result(run_id, res)
        if res.get("status") in ("failed", "partial"):
            exit_code = 1
    if args.execute:
        session.commit()
    else:
        print("\nDRY RUN -- nothing uploaded.  Re-run with --execute.")
    return exit_code


def cmd_batch(session, args, results_dir: Path) -> int:
    from orchestrator.services import gcs_export
    gcp, gcp_config_path, bucket, prefix = _gcp_from_args(args)
    if args.execute and not bucket:
        raise SystemExit(f"no bucket configured -- set it in {gcp_config_path} or --bucket")

    exit_code = 0
    for batch_id in args.batch_ids:
        res = gcs_export.export_batch(
            session, batch_id, gcp=gcp, bucket=bucket, prefix=prefix,
            results_dir=results_dir, gcp_config_path=gcp_config_path,
            execute=args.execute, force=args.force, triggered_by="cli")
        print(f"\n=== batch {batch_id} -> {res.get('status')} "
              f"({res.get('files_uploaded', 0)} objects) ===")
        for sub in res.get("sub", []):
            _print_run_result(sub["run_id"], sub)
        if res.get("status") in ("failed", "partial"):
            exit_code = 1
    if args.execute:
        session.commit()
    else:
        print("\nDRY RUN -- nothing uploaded.  Re-run with --execute.")
    return exit_code


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export test-run results to the common GCS storage area.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config",
                        default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    parser.add_argument("--db-url", default=None)
    parser.add_argument("--results-dir", default=None)
    parser.add_argument("--gcp-config",
                        default=str(REPO / "orchestrator" / "config" / "gcs_export.json"))
    sub = parser.add_subparsers(dest="command", required=True)

    lst = sub.add_parser("list", help="all runs with their latest export status")
    lst.set_defaults(func="list")

    for name, help_text, idarg in (("export", "export runs", "run_ids"),
                                   ("batch", "export a grouped test (baseline + children)", "batch_ids")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument(idarg, type=int, nargs="+")
        p.add_argument("--execute", action="store_true", help="actually upload (default: dry run)")
        p.add_argument("--force", action="store_true", help="replace an existing baseline")
        p.add_argument("--bucket")
        p.add_argument("--prefix")
        p.add_argument("--key-file")
        p.set_defaults(func=name)

    args = parser.parse_args(argv)

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from orchestrator.config.settings import load_config

    cfg = None
    if args.db_url:
        url = args.db_url
    else:
        cfg = load_config(args.config)
        url = cfg.database.url

    raw_results = args.results_dir or (cfg.results_dir if cfg else "results")
    results_dir = Path(raw_results)
    if not results_dir.is_absolute():
        for base in (REPO / "orchestrator", Path.cwd()):
            if (base / raw_results).is_dir():
                results_dir = base / raw_results
                break

    print(f"# DB          = {url.split('@')[-1] if '@' in url else url}")
    print(f"# results_dir = {results_dir}")

    engine = create_engine(url)
    with Session(engine) as session:
        if args.func == "list":
            return cmd_list(session)
        if args.func == "batch":
            return cmd_batch(session, args, results_dir)
        return cmd_export(session, args, results_dir)


if __name__ == "__main__":
    sys.exit(main())
