#!/usr/bin/env python3
"""Load a seed_dump.zip (from `dump_seed_data.py`) into the local DB.

DB-agnostic: inserts via raw SQLAlchemy `Table.insert()` calls in the
order the dumper recorded (FK-safe). Handles SQL Server `IDENTITY_INSERT`
automatically so primary keys from the source are preserved.

Run from the repo root (agent_perf_testing/):

    python setup/load_seed_data.py --input orchestrator/docs/seed_dump.zip
    python setup/load_seed_data.py --input ~/seed_dump.zip --truncate

`--truncate` empties each table before insert. Without it, existing
rows are kept (and unique-key collisions will surface as errors).

The destination database must already have the schema created
(Base.metadata.create_all on the empty DB).
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from orchestrator.config.settings import load_config  # noqa: E402
from orchestrator.models.database import Base  # noqa: E402
from orchestrator.models import orm as _orm  # noqa: E402,F401
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402


def from_json_safe(v, col_python_type=None):
    """Inverse of dumper's to_json_safe."""
    if isinstance(v, dict) and "__bytes_b64__" in v:
        return base64.b64decode(v["__bytes_b64__"])
    if isinstance(v, str) and col_python_type is dt.datetime:
        try:
            return dt.datetime.fromisoformat(v)
        except ValueError:
            return v
    if isinstance(v, str) and col_python_type is dt.date:
        try:
            return dt.date.fromisoformat(v)
        except ValueError:
            return v
    return v


def has_identity(table) -> bool:
    """Return True if any column on the table is an IDENTITY/autoincrement
    primary key — used to decide whether SET IDENTITY_INSERT is needed."""
    for c in table.primary_key.columns:
        if getattr(c, "autoincrement", False) and c.type.python_type is int:
            return True
    return False


def truncate(engine: Engine, table_names_in_reverse: list[str]):
    """Delete in reverse FK order so children go before parents."""
    is_mssql = engine.dialect.name == "mssql"
    with engine.begin() as conn:
        if is_mssql:
            conn.execute(text("EXEC sp_msforeachtable 'ALTER TABLE ? NOCHECK CONSTRAINT ALL'"))
        for tname in table_names_in_reverse:
            print(f"  truncate {tname}")
            conn.execute(text(f"DELETE FROM {tname}"))
        if is_mssql:
            conn.execute(text("EXEC sp_msforeachtable 'ALTER TABLE ? CHECK CONSTRAINT ALL'"))


def load_table(engine: Engine, table, rows: list[dict]):
    if not rows:
        return 0
    is_mssql = engine.dialect.name == "mssql"
    needs_identity_insert = is_mssql and has_identity(table)

    # Coerce row values back to native types for columns we can introspect
    col_types = {}
    for col in table.columns:
        try:
            col_types[col.name] = col.type.python_type
        except (NotImplementedError, AttributeError):
            col_types[col.name] = None

    coerced = []
    for r in rows:
        out = {}
        for k, v in r.items():
            out[k] = from_json_safe(v, col_types.get(k))
        coerced.append(out)

    with engine.begin() as conn:
        if needs_identity_insert:
            conn.execute(text(f"SET IDENTITY_INSERT {table.name} ON"))
        try:
            conn.execute(table.insert(), coerced)
        finally:
            if needs_identity_insert:
                conn.execute(text(f"SET IDENTITY_INSERT {table.name} OFF"))
    return len(coerced)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--input", type=Path, required=True,
                   help="seed_dump.zip from dump_seed_data.py")
    p.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"),
                   help="orchestrator yaml (uses database.url)")
    p.add_argument("--db-url", default=None,
                   help="override SQLAlchemy URL")
    p.add_argument("--truncate", action="store_true",
                   help="empty each table before loading")
    p.add_argument("--only", action="append", default=[],
                   help="only load these table(s) (repeatable)")
    p.add_argument("--skip", action="append", default=[],
                   help="skip these table(s) (repeatable)")
    args = p.parse_args()

    if not args.input.is_file():
        print(f"FATAL: input not found: {args.input}", file=sys.stderr)
        return 1

    if args.db_url:
        url = args.db_url
    else:
        cfg = load_config(args.config)
        url = cfg.database.url
    print(f"# dest DB = {url.split('@')[-1] if '@' in url else url}")

    engine = create_engine(url)
    only = set(args.only)
    skip = set(args.skip)

    table_by_name = {t.name: t for t in Base.metadata.sorted_tables}

    with zipfile.ZipFile(args.input, "r") as zf:
        manifest = json.loads(zf.read("MANIFEST.json"))
        order = manifest["table_order"]

        if args.truncate:
            print("# truncating tables (reverse FK order)...")
            truncate(engine, list(reversed(order)))

        total = 0
        for tname in order:
            if only and tname not in only:
                continue
            if tname in skip:
                print(f"  skip  {tname} (--skip)")
                continue
            table = table_by_name.get(tname)
            if table is None:
                print(f"  [warn] table {tname} not in current ORM, skipping")
                continue
            try:
                payload = json.loads(zf.read(f"{tname}.json"))
            except KeyError:
                print(f"  [warn] {tname}.json missing in dump")
                continue
            rows = payload.get("rows", [])
            try:
                n = load_table(engine, table, rows)
                total += n
                print(f"  load  {tname:<40} {n:>8} rows")
            except Exception as e:
                print(f"  [error] {tname}: {e}", file=sys.stderr)
                return 1

    print(f"\n# loaded {total} rows.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
