#!/usr/bin/env python3
"""Create (or reset) a non-admin "user"-role account.

Idempotent: if the username already exists, its password/role/active flag are
updated in place. Password is bcrypt-hashed via the app's auth service, so this
is the correct way to create a login (a raw SQL INSERT cannot).

Run from the repo root (agent_perf_testing/) OR anywhere — the config path
defaults to orchestrator/config/orchestrator.yaml relative to this script:

    python setup/create_app_user.py
    python setup/create_app_user.py --username appuser --password appuser123 --role user
    python setup/create_app_user.py --config /path/to/orchestrator.yaml
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from orchestrator.config.settings import load_config  # noqa: E402
from orchestrator.models.database import init_db, get_session  # noqa: E402
from orchestrator.models.orm import UserORM  # noqa: E402
from orchestrator.services.auth import hash_password  # noqa: E402

DEFAULT_CONFIG = REPO / "orchestrator" / "config" / "orchestrator.yaml"


def main():
    ap = argparse.ArgumentParser(description="Create/reset an app login")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--username", default="appuser")
    ap.add_argument("--password", default="appuser123")
    ap.add_argument("--role", default="user", choices=["user", "admin"])
    ap.add_argument("--email", default=None)
    a = ap.parse_args()

    config = load_config(a.config)
    init_db(config.database.url, echo=False)

    gen = get_session()
    session = next(gen)
    try:
        user = session.query(UserORM).filter(UserORM.username == a.username).first()
        if user:
            user.password_hash = hash_password(a.password)
            user.role = a.role
            user.is_active = True
            if a.email:
                user.email = a.email
            action = "Updated existing"
        else:
            user = UserORM(
                username=a.username,
                password_hash=hash_password(a.password),
                email=a.email or f"{a.username}@orchestrator.local",
                role=a.role,
                is_active=True,
            )
            session.add(user)
            action = "Created"
        session.commit()
        print(f"{action} user: username='{a.username}' role='{a.role}' (password set)")
    finally:
        try:
            next(gen)
        except StopIteration:
            pass


if __name__ == "__main__":
    sys.exit(main())
