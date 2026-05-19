#!/usr/bin/env python3
"""Standalone credentials / connectivity troubleshooter.

Read-only. Does NOT revert snapshots, install agents, or touch the DB.
Use this when verify_agent_installer.py or the live test runner fails
with 'credentials rejected', 'connect_error', '401 Unauthorized',
'Authentication failed', etc, and you want to isolate WHICH layer is
broken without burning a snapshot revert.

For each selected target server, the script runs four independent
checks and reports each one independently:

  1. Credential resolution
     - Loads credentials.json from REPO/orchestrator/config (same
       convention as cleanup_targets.py, retake_snapshots.py,
       fetch_agent_versions.py).
     - Prints the lookup cascade (by_server_id -> by_os_type), which
       entry actually matched, the resolved username, and the resolved
       password in clear text.

  2. TCP reachability
     - Plain socket connect to the port the executor would use
       (5985 for Windows / WinRM, 22 for Linux / SSH).
     - Fails fast if the box is unreachable (network / firewall /
       wrong IP / server not powered on).

  3. Auth-only session
     - For Windows: opens a WinRM Session with the resolved creds and
       calls protocol.open_shell() to force auth WITHOUT running any
       command. Distinguishes 'auth fails' from 'command fails'.
     - For Linux: paramiko SSHClient.connect() then immediately closes.
     - For WinRM, repeats the test with transport='basic' to surface
       servers that only have Basic auth enabled.

  4. Trivial command
     - WinRM: run_cmd("hostname")
     - SSH:   exec_command("hostname && whoami")
     - Proves the shell actually works end-to-end.

Each check is reported as one of:
  ok | network_unreachable | auth_failed | command_failed |
  cred_missing | error

Run from the repo root (agent_perf_testing/):

    python setup/troubleshoot_credentials.py
    python setup/troubleshoot_credentials.py --server 7
    python setup/troubleshoot_credentials.py --servers 7,8
"""
from __future__ import annotations

import argparse
import socket
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine                                  # noqa: E402
from sqlalchemy.orm import Session                                    # noqa: E402

from orchestrator.config.credentials import CredentialsStore          # noqa: E402
from orchestrator.config.settings import load_config                  # noqa: E402
from orchestrator.models.enums import ServerRole                      # noqa: E402
from orchestrator.models.orm import ServerORM                         # noqa: E402


WINRM_PORT = 5985
SSH_PORT = 22
TCP_TIMEOUT_SEC = 5
AUTH_TIMEOUT_SEC = 10


# ---------------------------------------------------------------------------
# Pretty printing
# ---------------------------------------------------------------------------
def _section(title: str) -> None:
    bar = "=" * 78
    print(f"\n{bar}\n{title}\n{bar}")


def _check(label: str, status: str, detail: str = "") -> None:
    tag = {
        "ok": "[ OK ]",
        "fail": "[FAIL]",
        "warn": "[WARN]",
        "info": "[INFO]",
    }.get(status, "[ ?? ]")
    print(f"  {tag}  {label}")
    if detail:
        for line in str(detail).rstrip().splitlines():
            print(f"          {line}")


# ---------------------------------------------------------------------------
# Selection helpers
# ---------------------------------------------------------------------------
def _parse_ids(raw: str) -> List[int]:
    out: List[int] = []
    for token in (raw or "").replace(" ", "").split(","):
        if not token:
            continue
        out.append(int(token))
    return out


def _prompt_pick_servers(servers: List[ServerORM]) -> List[ServerORM]:
    print("\nTarget servers:")
    for i, s in enumerate(servers, start=1):
        os_label = (
            f"{s.os_family.value}/{(s.os_vendor_family or '?')}"
            f"/{(s.os_major_ver or '?')}"
        )
        print(f"  {i}. {s.hostname:30s}  ({s.ip_address}, {os_label})")
    raw = input("\nPick server numbers (e.g. 1,3 or 'all'): ").strip().lower()
    if raw in ("", "all"):
        return list(servers)
    idxs: List[int] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            a, b = token.split("-", 1)
            idxs.extend(range(int(a) - 1, int(b)))
        else:
            idxs.append(int(token) - 1)
    return [servers[i] for i in idxs if 0 <= i < len(servers)]


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------
def check_tcp(host: str, port: int) -> Dict[str, Any]:
    try:
        with socket.create_connection((host, port), timeout=TCP_TIMEOUT_SEC):
            return {"status": "ok",
                    "detail": f"connected to {host}:{port}"}
    except (socket.timeout, OSError) as e:
        return {"status": "fail",
                "tag": "network_unreachable",
                "detail": f"{host}:{port} unreachable -- {e}"}


def check_winrm_auth(host: str, username: str, password: str,
                     transport: str = "ntlm") -> Dict[str, Any]:
    try:
        import winrm
    except ImportError as e:
        return {"status": "fail", "tag": "error",
                "detail": f"pywinrm not installed: {e}"}
    endpoint = f"http://{host}:{WINRM_PORT}/wsman"
    try:
        session = winrm.Session(
            endpoint,
            auth=(username, password),
            transport=transport,
            read_timeout_sec=AUTH_TIMEOUT_SEC + 5,
            operation_timeout_sec=AUTH_TIMEOUT_SEC,
        )
        shell_id = session.protocol.open_shell()
        try:
            session.protocol.close_shell(shell_id)
        except Exception:
            pass
        return {"status": "ok",
                "detail": f"WinRM ({transport}) auth succeeded -- "
                          f"opened+closed shell on {endpoint}"}
    except Exception as e:
        msg = str(e)
        if "401" in msg or "credentials were rejected" in msg.lower():
            tag = "auth_failed"
        else:
            tag = "error"
        return {"status": "fail", "tag": tag,
                "detail": f"WinRM ({transport}) failed: {msg}"}


def check_winrm_command(host: str, username: str, password: str,
                        transport: str = "ntlm") -> Dict[str, Any]:
    try:
        import winrm
    except ImportError as e:
        return {"status": "fail", "tag": "error",
                "detail": f"pywinrm not installed: {e}"}
    endpoint = f"http://{host}:{WINRM_PORT}/wsman"
    try:
        session = winrm.Session(
            endpoint,
            auth=(username, password),
            transport=transport,
            read_timeout_sec=AUTH_TIMEOUT_SEC + 5,
            operation_timeout_sec=AUTH_TIMEOUT_SEC,
        )
        res = session.run_cmd("hostname")
        out = res.std_out.decode("utf-8", errors="replace").strip()
        err = res.std_err.decode("utf-8", errors="replace").strip()
        if res.status_code == 0 and out:
            return {"status": "ok",
                    "detail": f"hostname returned: '{out}' (exit=0)"}
        return {"status": "fail", "tag": "command_failed",
                "detail": f"exit={res.status_code} stdout='{out}' stderr='{err}'"}
    except Exception as e:
        return {"status": "fail", "tag": "command_failed",
                "detail": f"exception running hostname: {e}"}


def check_ssh_auth(host: str, username: str, password: str) -> Dict[str, Any]:
    try:
        import paramiko
    except ImportError as e:
        return {"status": "fail", "tag": "error",
                "detail": f"paramiko not installed: {e}"}
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            hostname=host, port=SSH_PORT, username=username,
            password=password, timeout=AUTH_TIMEOUT_SEC,
            allow_agent=False, look_for_keys=False,
        )
        client.close()
        return {"status": "ok",
                "detail": f"SSH auth succeeded as {username}@{host}"}
    except paramiko.AuthenticationException as e:
        return {"status": "fail", "tag": "auth_failed",
                "detail": f"SSH auth rejected: {e}"}
    except Exception as e:
        return {"status": "fail", "tag": "error",
                "detail": f"SSH connect error: {e}"}


def check_ssh_command(host: str, username: str, password: str) -> Dict[str, Any]:
    try:
        import paramiko
    except ImportError as e:
        return {"status": "fail", "tag": "error",
                "detail": f"paramiko not installed: {e}"}
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            hostname=host, port=SSH_PORT, username=username,
            password=password, timeout=AUTH_TIMEOUT_SEC,
            allow_agent=False, look_for_keys=False,
        )
        try:
            stdin, stdout, stderr = client.exec_command(
                "hostname && whoami", timeout=AUTH_TIMEOUT_SEC,
            )
            out = stdout.read().decode("utf-8", errors="replace").strip()
            err = stderr.read().decode("utf-8", errors="replace").strip()
            rc = stdout.channel.recv_exit_status()
            if rc == 0 and out:
                return {"status": "ok",
                        "detail": f"command output:\n{out}"}
            return {"status": "fail", "tag": "command_failed",
                    "detail": f"exit={rc} stdout='{out}' stderr='{err}'"}
        finally:
            client.close()
    except Exception as e:
        return {"status": "fail", "tag": "command_failed",
                "detail": f"exception: {e}"}


# ---------------------------------------------------------------------------
# Per-server probe
# ---------------------------------------------------------------------------
def probe_server(server: ServerORM, credentials: CredentialsStore) -> None:
    os_family = server.os_family.value if server.os_family else "linux"
    _section(
        f"Server {server.id}: {server.hostname}  "
        f"({server.ip_address}, os_family={os_family})"
    )

    # Step 1 -- credential resolution
    raw = credentials.raw_data
    servers_section = raw.get("servers", {}) if isinstance(raw, dict) else {}
    by_id_keys = sorted((servers_section.get("by_server_id") or {}).keys())
    by_os_keys = sorted((servers_section.get("by_os_type") or {}).keys())
    cred = credentials.get_server_credential(server.id, os_family)
    by_id = servers_section.get("by_server_id", {}) or {}
    by_os = servers_section.get("by_os_type", {}) or {}
    matched = None
    if str(server.id) in by_id:
        matched = f"by_server_id[{server.id}]"
    elif os_family in by_os:
        matched = f"by_os_type[{os_family}]"

    print("  -- Step 1: credential resolution --")
    _check(f"lookup cascade tried: by_server_id[{server.id}] -> "
           f"by_os_type[{os_family}]", "info")
    _check(f"available keys: by_server_id={by_id_keys}, "
           f"by_os_type={by_os_keys}", "info")
    if cred is None:
        _check("No credentials matched for this server", "fail",
               "Fix credentials.json then re-run. Skipping remaining checks.")
        return
    _check(f"matched entry:  {matched}", "ok")
    _check(f"username:       {cred.username}", "info")
    _check(f"password:       {cred.password}", "info")

    # Step 2 -- TCP reachability
    port = WINRM_PORT if os_family == "windows" else SSH_PORT
    print(f"\n  -- Step 2: TCP reachability to {server.ip_address}:{port} --")
    r = check_tcp(server.ip_address, port)
    _check(f"socket connect", "ok" if r["status"] == "ok" else "fail",
           r["detail"])
    if r["status"] != "ok":
        _check("Skipping auth + command checks (network unreachable)", "warn")
        return

    # Steps 3 + 4 -- auth + command
    if os_family == "windows":
        for transport in ("ntlm", "basic"):
            print(f"\n  -- Step 3: WinRM auth (transport={transport}) --")
            r = check_winrm_auth(server.ip_address, cred.username,
                                 cred.password, transport=transport)
            _check(f"open_shell on http://{server.ip_address}:5985/wsman",
                   "ok" if r["status"] == "ok" else "fail", r["detail"])
            if r["status"] == "ok":
                print(f"\n  -- Step 4: WinRM command (transport={transport}) --")
                r2 = check_winrm_command(server.ip_address, cred.username,
                                         cred.password, transport=transport)
                _check("run_cmd('hostname')",
                       "ok" if r2["status"] == "ok" else "fail", r2["detail"])
                if r2["status"] == "ok":
                    return  # All four steps passed -- stop probing.
    else:
        print(f"\n  -- Step 3: SSH auth --")
        r = check_ssh_auth(server.ip_address, cred.username, cred.password)
        _check(f"connect as {cred.username}@{server.ip_address}:22",
               "ok" if r["status"] == "ok" else "fail", r["detail"])
        if r["status"] == "ok":
            print(f"\n  -- Step 4: SSH command --")
            r2 = check_ssh_command(server.ip_address, cred.username,
                                   cred.password)
            _check("exec_command('hostname && whoami')",
                   "ok" if r2["status"] == "ok" else "fail", r2["detail"])


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--credentials", default=None,
                   help="path to credentials.json "
                        "(default: REPO/orchestrator/config/credentials.json)")
    p.add_argument("--server", type=int, default=None,
                   help="probe a single server by id (skip interactive picker)")
    p.add_argument("--servers", default=None,
                   help="comma-separated server ids (skip interactive picker)")
    args = p.parse_args()

    cfg = load_config(args.config)
    db_url = args.db_url or cfg.database.url
    default_cred = REPO / "orchestrator" / "config" / "credentials.json"
    cred_path = args.credentials or str(default_cred)
    cred_path_obj = Path(cred_path).resolve()
    print(f"# config:       {Path(args.config).resolve()}")
    print(f"# db url:       {db_url}")
    print(f"# credentials:  {cred_path_obj} (exists={cred_path_obj.exists()})")
    credentials = CredentialsStore(cred_path)
    raw = credentials.raw_data
    servers_section = raw.get("servers", {})
    print(f"# creds top-level keys={sorted(raw.keys())}")
    print(f"# servers.by_server_id keys="
          f"{sorted((servers_section.get('by_server_id') or {}).keys())}")
    print(f"# servers.by_os_type keys="
          f"{sorted((servers_section.get('by_os_type') or {}).keys())}")

    engine = create_engine(db_url)
    with Session(engine) as session:
        all_targets = (session.query(ServerORM)
                       .filter(ServerORM.role == ServerRole.target)
                       .order_by(ServerORM.hostname).all())
        if not all_targets:
            print("No target-role servers found in DB.")
            return 1

        if args.server is not None:
            picked = [s for s in all_targets if s.id == args.server]
            if not picked:
                print(f"No target server with id={args.server}.")
                return 1
        elif args.servers:
            ids = set(_parse_ids(args.servers))
            picked = [s for s in all_targets if s.id in ids]
            if not picked:
                print(f"No target servers matched ids={sorted(ids)}.")
                return 1
        else:
            picked = _prompt_pick_servers(all_targets)
            if not picked:
                print("No servers picked. Exiting.")
                return 0

        for server in picked:
            try:
                probe_server(server, credentials)
            except Exception as e:
                _section(f"UNEXPECTED ERROR probing {server.hostname}")
                print(traceback.format_exc())

    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
