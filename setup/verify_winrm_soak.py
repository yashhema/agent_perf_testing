#!/usr/bin/env python3
"""WinRM soak / diagnostic prober.

Different from verify_winrm.py: that one is interactive and runs a
single end-to-end health check. This one is non-interactive and
hammers WinRM on a target in a loop so you can catch INTERMITTENT
failures — the kind that makes the batch worker die mid-install with
HTTPConnectionPool / max retries on /wsman.

Uses the SAME WinRMExecutor code path as the orchestrator
(infra/remote_executor.WinRMExecutor → pywinrm winrm.Session,
transport=ntlm, http://host:5985/wsman). If this script reproduces
the failure, the worker would have hit it too. If this stays green
forever, the worker's failure was either timing-bound (during
install) or environmental (firewall/NTLM only intermittent).

Targeting (pick exactly one):
    --server-id N               look up by ServerORM.id
    --hostname HOST             look up by ServerORM.hostname
    --host IP --user U --pw P   ad-hoc; no DB credentials lookup

Run modes:
    (default)        single probe, exit 0 on success / 1 on fail
    --loop SECS      probe every SECS seconds until --duration or Ctrl-C
    --duration MIN   stop the loop after MIN minutes (default: forever)
    --timeout SEC    per-probe timeout (default 10)
    --command STR    PS command to run each probe (default 'whoami')

Output:
    Per probe: ts, ok/FAIL, latency_ms, error
    Transcript: ~/.verify_winrm_soak/<ts>/transcript.log
    Summary on exit (loop only): total/ok/fail/fail timestamps

Usage examples:
    # one-shot
    python setup/verify_winrm_soak.py --hostname s4ll2tstapp0019

    # soak: probe every 2 seconds for 10 minutes
    python setup/verify_winrm_soak.py --hostname s4ll2tstapp0019 \\
        --loop 2 --duration 10

    # ad-hoc target (no DB)
    python setup/verify_winrm_soak.py --host 10.0.0.7 --user Administrator \\
        --pw 'P@ssw0rd' --loop 1 --duration 5
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
ORCH_SRC = os.path.join(REPO_ROOT, "orchestrator", "src")
if ORCH_SRC not in sys.path:
    sys.path.insert(0, ORCH_SRC)


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
class Tee:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fp = path.open("w", encoding="utf-8")

    def emit(self, line: str = "") -> None:
        ts = datetime.utcnow().strftime("%H:%M:%S.%f")[:-3]
        msg = f"[{ts}] {line}"
        print(msg)
        self.fp.write(msg + "\n")
        self.fp.flush()

    def close(self) -> None:
        try:
            self.fp.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Target resolution
# ---------------------------------------------------------------------------
@dataclass
class Target:
    host: str
    username: str
    password: str
    port: int = 5985
    server_id: Optional[int] = None
    hostname: Optional[str] = None


def resolve_from_db(args, log: Tee) -> Target:
    from orchestrator.config.credentials import CredentialsStore
    from orchestrator.config.settings import load_config
    from orchestrator.models.database import SessionLocal, init_db
    from orchestrator.models.orm import ServerORM

    config_path = os.path.join(REPO_ROOT, "orchestrator", "config", "orchestrator.yaml")
    config = load_config(config_path)
    init_db(config.database.url)
    cred_path = os.path.join(REPO_ROOT, "orchestrator", "config", "credentials.json")
    creds = CredentialsStore(cred_path)
    session = SessionLocal()
    try:
        if args.server_id is not None:
            server = session.get(ServerORM, args.server_id)
            if server is None:
                log.emit(f"FATAL: no ServerORM row with id={args.server_id}")
                sys.exit(2)
        else:
            server = (
                session.query(ServerORM)
                .filter(ServerORM.hostname == args.hostname)
                .first()
            )
            if server is None:
                log.emit(f"FATAL: no ServerORM row with hostname='{args.hostname}'")
                sys.exit(2)

        os_family = (
            server.os_family.value
            if hasattr(server.os_family, "value") else server.os_family
        )
        if os_family != "windows":
            log.emit(f"WARNING: server {server.hostname} os_family={os_family} (not windows). Continuing anyway.")

        cred = creds.get_server_credential(server.id, "windows")
        return Target(
            host=server.ip_address,
            username=cred.username,
            password=cred.password,
            port=5985,
            server_id=server.id,
            hostname=server.hostname,
        )
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------
def tcp_probe(host: str, port: int, timeout_sec: float) -> tuple[bool, str]:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout_sec)
    try:
        s.connect((host, port))
        return (True, "")
    except Exception as e:
        return (False, f"{type(e).__name__}: {e}")
    finally:
        try:
            s.close()
        except Exception:
            pass


def winrm_probe(target: Target, command: str, timeout_sec: int):
    """Returns (ok, latency_ms, exit_code, stdout_short, stderr_short, err)."""
    from orchestrator.infra.remote_executor import WinRMExecutor

    t0 = time.perf_counter()
    try:
        # Build a fresh executor each call — mirrors the worker's behavior
        # of opening one Session per (server, agent_set) and lets us catch
        # session-init failures (auth, listener gone, NTLM disabled) too.
        ex = WinRMExecutor(
            host=target.host,
            username=target.username,
            password=target.password,
            port=target.port,
        )
        result = ex.execute(command, timeout_sec=timeout_sec)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        return (
            True, latency_ms, result.exit_code,
            (result.stdout or "")[:120].replace("\n", " | "),
            (result.stderr or "")[:120].replace("\n", " | "),
            "",
        )
    except Exception as e:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        return (False, latency_ms, -1, "", "", f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    p = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=__doc__,
    )
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--server-id", type=int, help="ServerORM.id (DB lookup)")
    g.add_argument("--hostname", type=str, help="ServerORM.hostname (DB lookup)")
    g.add_argument("--host", type=str, help="ad-hoc IP/hostname (no DB)")
    p.add_argument("--user", type=str, help="username (required with --host)")
    p.add_argument("--pw", type=str, help="password (required with --host)")
    p.add_argument("--port", type=int, default=5985)
    p.add_argument("--loop", type=float, default=0.0,
                   help="probe interval in seconds (omit for one-shot)")
    p.add_argument("--duration", type=float, default=0.0,
                   help="loop duration in minutes (0 = until Ctrl-C)")
    p.add_argument("--timeout", type=int, default=10,
                   help="per-probe timeout seconds (default 10)")
    p.add_argument("--command", type=str, default="whoami",
                   help="command to run each probe (default 'whoami')")
    args = p.parse_args()

    if args.host and (not args.user or not args.pw):
        print("--host requires --user and --pw", file=sys.stderr)
        return 2

    ts = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    home = Path(os.path.expanduser("~"))
    log_dir = home / ".verify_winrm_soak" / ts
    log = Tee(log_dir / "transcript.log")

    log.emit(f"verify_winrm_soak.py  run={ts}")
    log.emit(f"Transcript: {log_dir / 'transcript.log'}")

    if args.host:
        target = Target(
            host=args.host, username=args.user, password=args.pw, port=args.port,
        )
    else:
        target = resolve_from_db(args, log)

    label = (
        f"{target.hostname} (id={target.server_id}) {target.host}:{target.port}"
        if target.hostname else f"{target.host}:{target.port}"
    )
    log.emit(f"Target: {label}  user={target.username}")
    log.emit(f"Command: {args.command!r}  per-probe timeout: {args.timeout}s")
    if args.loop > 0:
        log.emit(
            f"Loop: every {args.loop}s for "
            f"{('%.1f min' % args.duration) if args.duration > 0 else 'until Ctrl-C'}"
        )
    log.emit("")

    end_at = (
        datetime.utcnow() + timedelta(minutes=args.duration)
        if args.loop > 0 and args.duration > 0 else None
    )

    n_total, n_ok, n_fail = 0, 0, 0
    fail_log: list[str] = []

    try:
        while True:
            n_total += 1

            # TCP first — instant fail if listener gone
            tcp_ok, tcp_err = tcp_probe(target.host, target.port, timeout_sec=3)
            if not tcp_ok:
                n_fail += 1
                msg = f"#{n_total}  TCP FAIL  {tcp_err}"
                fail_log.append(msg)
                log.emit(msg)
            else:
                ok, latency, rc, out, err, exc = winrm_probe(
                    target, args.command, args.timeout,
                )
                if ok:
                    n_ok += 1
                    log.emit(
                        f"#{n_total}  OK  {latency} ms  rc={rc}  "
                        f"stdout={out!r}"
                        + (f"  stderr={err!r}" if err else "")
                    )
                else:
                    n_fail += 1
                    msg = f"#{n_total}  WinRM FAIL  after {latency} ms  {exc}"
                    fail_log.append(msg)
                    log.emit(msg)

            if args.loop <= 0:
                break
            if end_at is not None and datetime.utcnow() >= end_at:
                break
            time.sleep(args.loop)

    except KeyboardInterrupt:
        log.emit("")
        log.emit("Interrupted.")

    log.emit("")
    log.emit(f"=== Summary ===")
    log.emit(f"Total: {n_total}  OK: {n_ok}  FAIL: {n_fail}")
    if fail_log:
        log.emit("Failures:")
        for line in fail_log[-20:]:  # last 20
            log.emit(f"  {line}")
        if len(fail_log) > 20:
            log.emit(f"  ... and {len(fail_log) - 20} more (see transcript)")
    log.emit(f"Transcript: {log_dir / 'transcript.log'}")
    log.close()

    return 0 if n_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
