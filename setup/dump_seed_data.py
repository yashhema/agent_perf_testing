#!/usr/bin/env python3
"""Dump every orchestrator table to JSON and email the bundle.

DB-agnostic: uses SQLAlchemy ORM metadata and serializes rows as a
generic dict-per-row, so the dump is independent of postgres/mssql
syntax. Pair with `setup/load_seed_data.py` to load on the other side.

Run from the repo root (agent_perf_testing/) on the SOURCE database
(typically the RHEL postgres environment):

    python setup/dump_seed_data.py
    python setup/dump_seed_data.py --no-email
    python setup/dump_seed_data.py --output /tmp/seed.zip --email-to me@x

Tables are dumped in FK-safe order (Base.metadata.sorted_tables).
Each row becomes one JSON object inside `<table>.json`. Datetime,
date, Decimal, bytes, enums are normalized to JSON-friendly types.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import decimal
import enum
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from orchestrator.config.settings import load_config  # noqa: E402
from orchestrator.models.database import Base  # noqa: E402
from orchestrator.models import orm as _orm  # noqa: E402,F401  -- registers models
from sqlalchemy import create_engine, select  # noqa: E402


def to_json_safe(v):
    if v is None:
        return None
    if isinstance(v, (str, int, float, bool)):
        return v
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    if isinstance(v, dt.time):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return str(v)
    if isinstance(v, enum.Enum):
        return v.value if hasattr(v, "value") else str(v)
    if isinstance(v, (bytes, bytearray)):
        return {"__bytes_b64__": base64.b64encode(v).decode("ascii")}
    if isinstance(v, (list, tuple)):
        return [to_json_safe(x) for x in v]
    if isinstance(v, dict):
        return {str(k): to_json_safe(x) for k, x in v.items()}
    # Fallback: stringify
    return str(v)


def dump_table(engine, table) -> list[dict]:
    rows: list[dict] = []
    with engine.connect() as conn:
        result = conn.execute(select(table))
        cols = list(result.keys())
        for row in result:
            rows.append({c: to_json_safe(v) for c, v in zip(cols, row)})
    return rows


def mail_file(path: Path, recipient: str, body: str) -> int:
    if not shutil.which("mail"):
        print("  [error] 'mail' not installed. sudo dnf install mailx",
              file=sys.stderr)
        return 1
    cmd = ["mail", "-s", f"orchestrator seed dump — {path.name}",
           "-a", str(path), recipient]
    print(f"# mailing -> {recipient}")
    print(f"  cmd: {' '.join(cmd)}")
    proc = subprocess.run(cmd, input=body, text=True,
                          capture_output=True, timeout=300)
    if proc.returncode != 0:
        print(f"  [error] mail rc={proc.returncode}: {proc.stderr.strip()}",
              file=sys.stderr)
        return 1
    print("  mail sent.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"),
                   help="orchestrator yaml (uses database.url)")
    p.add_argument("--db-url", default=None,
                   help="override SQLAlchemy URL (skips --config)")
    p.add_argument("--output", type=Path,
                   default=REPO / "orchestrator" / "docs" / f"seed_dump.zip",
                   help="output zip path")
    p.add_argument("--email-to", default="rajesh.bhardwaj@fiserv.com",
                   help="recipient (default rajesh.bhardwaj@fiserv.com)")
    p.add_argument("--no-email", action="store_true", help="skip emailing")
    p.add_argument("--exclude", action="append", default=[],
                   help="table name(s) to skip (repeatable)")
    args = p.parse_args()

    if args.db_url:
        url = args.db_url
    else:
        cfg = load_config(args.config)
        url = cfg.database.url
    print(f"# source DB = {url.split('@')[-1] if '@' in url else url}")

    engine = create_engine(url)
    excluded = set(args.exclude)

    args.output.parent.mkdir(parents=True, exist_ok=True)

    summary: list[tuple[str, int]] = []
    with zipfile.ZipFile(args.output, "w", zipfile.ZIP_DEFLATED) as zf:
        # Sorted by FK dependency: parents first
        for table in Base.metadata.sorted_tables:
            if table.name in excluded:
                print(f"  skip  {table.name} (--exclude)")
                continue
            rows = dump_table(engine, table)
            payload = json.dumps(
                {"table": table.name, "row_count": len(rows), "rows": rows},
                indent=2, default=str,
            )
            zf.writestr(f"{table.name}.json", payload)
            summary.append((table.name, len(rows)))
            print(f"  dump  {table.name:<40} {len(rows):>8} rows")

        # Manifest with sorted-table order — used by loader
        manifest = {
            "version": 1,
            "table_order": [t.name for t in Base.metadata.sorted_tables
                            if t.name not in excluded],
            "summary": [{"table": n, "rows": c} for n, c in summary],
        }
        zf.writestr("MANIFEST.json", json.dumps(manifest, indent=2))

    size_kb = args.output.stat().st_size // 1024
    total_rows = sum(c for _, c in summary)
    print(f"\n# wrote {args.output} ({size_kb} KB, {total_rows} rows across "
          f"{len(summary)} tables)")

    if args.no_email or not args.email_to:
        print("# email skipped")
        return 0

    body = (
        f"Orchestrator seed dump.\n\n"
        f"Source DB : {url.split('@')[-1] if '@' in url else url}\n"
        f"Tables    : {len(summary)}\n"
        f"Rows      : {total_rows}\n"
        f"Zip size  : {size_kb} KB\n\n"
        f"Use setup/load_seed_data.py to load into another database.\n"
    )
    return mail_file(args.output, args.email_to, body)


if __name__ == "__main__":
    sys.exit(main())
