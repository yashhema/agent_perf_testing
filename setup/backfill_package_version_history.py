#!/usr/bin/env python3
"""Seed package_version_history for existing agent installers.

The package-version-history feature keeps each agent build as an entry in
agent_installers.package_version_history; the top-level agent_package_* columns
remain the ACTIVE version. Installers created before the feature have a NULL
history. This script seeds a single history entry for each such installer from
its current package fields, so no in-flight build is lost and the list-driven
form has something to show.

For each installer with empty/NULL package_version_history:
  - create ONE entry {version, agent_package_url, agent_package_download_command,
    agent_package_extraction_path, agent_package_extraction_command,
    date_of_move=now}
  - version label = existing package_version, else --default-version (default
    "v1")
  - set package_version + package_version_moved_at to match.

READ defaults to a dry run; pass --apply to write. Idempotent: installers that
already have a non-empty history are skipped.

    python setup/backfill_package_version_history.py            # dry run
    python setup/backfill_package_version_history.py --apply
    python setup/backfill_package_version_history.py --apply --default-version 1.0
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--default-version", default="v1",
                   help="version label for seeded entries (default 'v1')")
    p.add_argument("--apply", action="store_true",
                   help="write changes (default is a dry run)")
    args = p.parse_args()

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from orchestrator.config.settings import load_config
    from orchestrator.models.orm import AgentInstallerORM

    url = args.db_url or load_config(args.config).database.url
    engine = create_engine(url)

    seeded = 0
    skipped = 0
    with Session(engine) as session:
        installers = session.query(AgentInstallerORM).all()
        print(f"# {len(installers)} installer(s) found\n")
        for inst in installers:
            if inst.package_version_history:
                skipped += 1
                print(f"  [skip] installer #{inst.id} (agent {inst.agent_id}) "
                      f"already has {len(inst.package_version_history)} version(s)")
                continue
            label = inst.package_version or args.default_version
            now = datetime.utcnow()
            entry = {
                "version": label,
                "agent_package_url": inst.agent_package_url,
                "agent_package_download_command": inst.agent_package_download_command,
                "agent_package_extraction_path": inst.agent_package_extraction_path,
                "agent_package_extraction_command": inst.agent_package_extraction_command,
                "date_of_move": now.isoformat(),
            }
            print(f"  [seed] installer #{inst.id} (agent {inst.agent_id}) "
                  f"-> version {label!r} from {inst.agent_package_url}")
            if args.apply:
                inst.package_version_history = [entry]
                inst.package_version = label
                inst.package_version_moved_at = now
            seeded += 1
        if args.apply:
            session.commit()

    print(f"\n# {'APPLIED' if args.apply else 'DRY RUN'}: "
          f"{seeded} seeded, {skipped} skipped")
    if not args.apply and seeded:
        print("  Re-run with --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
