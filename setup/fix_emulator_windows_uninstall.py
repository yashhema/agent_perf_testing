#!/usr/bin/env python3
"""One-shot fix for the Windows emulator PackageGroupMember's
uninstall_command. Adds a kill step before Remove-Item so file locks
from a running java.exe don't block the cleanup.

Does the same thing as migrations/fix_emulator_windows_uninstall.sql
but via SQLAlchemy — avoids psql/shell quoting pitfalls and shows a
clear before/after diff.

Usage (from the repo root or setup/):
    python setup/fix_emulator_windows_uninstall.py            # dry-run preview
    python setup/fix_emulator_windows_uninstall.py --apply    # actually commit
"""

import argparse
import os
import sys

SETUP_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SETUP_DIR)
ORCH_SRC = os.path.join(REPO_ROOT, "orchestrator", "src")
if os.path.isdir(ORCH_SRC) and ORCH_SRC not in sys.path:
    sys.path.insert(0, ORCH_SRC)


NEW_UNINSTALL = (
    'powershell -Command "'
    "$ErrorActionPreference='SilentlyContinue'; "
    'Stop-Process -Name java -Force; '
    'Stop-Process -Name javaw -Force; '
    "Get-Process | Where-Object { $_.Path -like 'D:\\emulator\\*' } "
    "| Stop-Process -Force; "
    'Start-Sleep -Seconds 3; '
    "Remove-Item -Recurse -Force 'D:\\emulator'"
    '"'
)


def _resolve_db_url() -> str:
    """Same logic as manage_snapshots.py: prefer ORCHESTRATOR_DB_URL,
    then orchestrator/config/orchestrator.yaml."""
    env_url = os.environ.get("ORCHESTRATOR_DB_URL")
    if env_url:
        return env_url
    orch_yaml = os.path.join(REPO_ROOT, "orchestrator", "config", "orchestrator.yaml")
    if os.path.isfile(orch_yaml):
        import yaml
        with open(orch_yaml) as f:
            raw = yaml.safe_load(f) or {}
        db_url = (raw.get("database") or {}).get("url")
        if db_url:
            return db_url
    raise SystemExit(
        "Could not resolve DB URL. Set ORCHESTRATOR_DB_URL or ensure "
        "orchestrator/config/orchestrator.yaml has database.url."
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true",
                    help="Commit the update (default is dry-run preview only).")
    ap.add_argument("--member-id", type=int, default=None,
                    help="Target a specific PackageGroupMember.id instead of "
                         "auto-finding by group name + os_match_regex.")
    args = ap.parse_args()

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from orchestrator.models.orm import PackageGroupMemberORM, PackageGroupORM

    db_url = _resolve_db_url()
    # Mask password in log
    print(f"DB URL: {db_url.split('@')[-1] if '@' in db_url else db_url}")
    engine = create_engine(db_url)
    Session = sessionmaker(bind=engine)
    session = Session()

    try:
        if args.member_id is not None:
            members = session.query(PackageGroupMemberORM).filter(
                PackageGroupMemberORM.id == args.member_id,
            ).all()
        else:
            members = (
                session.query(PackageGroupMemberORM)
                .join(PackageGroupORM, PackageGroupORM.id == PackageGroupMemberORM.package_group_id)
                .filter(PackageGroupORM.name == "emulator-default")
                .filter(PackageGroupMemberORM.os_match_regex.like("%windows%"))
                .all()
            )

        if not members:
            print("No matching PackageGroupMember found. Nothing to do.")
            return 1
        if len(members) > 1:
            print(f"Multiple candidates matched ({[m.id for m in members]}). "
                  f"Re-run with --member-id <id> to target a specific one.")
            for m in members:
                print(f"  id={m.id}  regex={m.os_match_regex!r}  root={m.root_install_path!r}")
            return 1

        member = members[0]
        print(f"Target member: id={member.id}, regex={member.os_match_regex!r}, "
              f"root_install_path={member.root_install_path!r}")
        print("\n--- OLD uninstall_command ---")
        print(repr(member.uninstall_command))
        print("\n--- NEW uninstall_command ---")
        print(repr(NEW_UNINSTALL))

        if member.uninstall_command == NEW_UNINSTALL:
            print("\nAlready up to date. Nothing to do.")
            return 0

        if not args.apply:
            print("\nDry run — rerun with --apply to commit.")
            return 0

        member.uninstall_command = NEW_UNINSTALL
        session.commit()
        print("\n[OK] Committed. Verify:")
        session.refresh(member)
        print(f"  id={member.id}  uninstall_command={member.uninstall_command!r}")
        return 0
    finally:
        session.close()
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
