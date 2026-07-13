#!/usr/bin/env python3
"""Interactive load-generator / target health diagnostic.

Read-only. Logs into a chosen server over SSH/WinRM and checks everything the
orchestrator needs for a test to run. Built specifically to explain failures
like:

    "JMeter process <pid> is not running 5s after start.
     It may have crashed during initialization."

That error (orchestrator/infra/jmeter_controller.py) means JMeter launched and
got a PID, but the JVM died within 5 seconds. The usual causes are all on the
load generator: Java missing / broken, a bad JMX, JMX-referenced CSV/ops files
not deployed, disk full, no write permission on the runs dir, or a stale
process. This script probes every one of those and tails the newest JMeter log
so you can see the real stack trace.

IMPORTANT -- "worked in cycle 1, failed in cycle 2" and "no log written":
the loadgen is NOT snapshot-reverted between cycles, so state accumulates. A
JVM that dies in <5s with NO log almost always means it never initialised --
leaked java from the prior cycle holding RAM/PIDs, the OOM killer, a full /tmp
(no hsperfdata), or exhausted ulimits. A static problem (Java/CRLF/perms) would
have broken cycle 1 too, so if an earlier cycle passed, skip those and read the
"Cross-cycle degradation" section. This script checks all of that and, when the
jmeter binary won't run, auto-traces the launcher (file type, CRLF, bash -x,
standalone JVM smoke test).

Flow (matches the request):
  1. Pick a role:  target  (default)  or  load generator
  2. Pick which server (by number, or --host 0019, or --server <id>)
  3. Run all role-specific checks and print an OK / WARN / FAIL report.

When you pick a TARGET, the script ALSO resolves that target's load generator
(via default_loadgen_id) and runs the loadgen checks on it automatically -- so
one selection validates both boxes. JMeter runs on the loadgen, not the target,
so the "JMeter not running 5s after start" crash is found there even though the
error names the target. Use --no-loadgen to check only the target.

Config + credentials come from REPO/orchestrator/config (same convention as
troubleshoot_credentials.py / cleanup_targets.py).

Run from the repo root (agent_perf_testing/):

    python setup/diagnose_loadgen_target.py                 # fully interactive
    python setup/diagnose_loadgen_target.py --role target  --host 0019   # target + its loadgen
    python setup/diagnose_loadgen_target.py --role target  --host 0019 --no-loadgen
    python setup/diagnose_loadgen_target.py --role loadgen --host lg01    # loadgen only
    python setup/diagnose_loadgen_target.py --role loadgen --server 3
"""
from __future__ import annotations

import argparse
import socket
import sys
import traceback
from pathlib import Path
from typing import List, Optional

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine                        # noqa: E402
from sqlalchemy.orm import Session                          # noqa: E402

from orchestrator.config.credentials import CredentialsStore  # noqa: E402
from orchestrator.config.settings import load_config          # noqa: E402
from orchestrator.infra.remote_executor import create_executor  # noqa: E402
from orchestrator.models.enums import ServerRole              # noqa: E402
from orchestrator.models.orm import ServerORM                 # noqa: E402

WINRM_PORT = 5985
SSH_PORT = 22
TCP_TIMEOUT_SEC = 5

# Candidate JMeter install roots on the loadgen, most-likely first.
# /data/jmeter is where jmeter_kill.py is deployed (see jmeter_controller.py).
LINUX_JMETER_ROOTS = ["/data/jmeter", "/opt/jmeter"]
WIN_JMETER_ROOTS = [r"C:\jmeter", r"C:\data\jmeter", r"D:\jmeter"]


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
# Remote command helper
# ---------------------------------------------------------------------------
def run(executor, command: str, timeout: int = 30):
    """Execute a remote command, tolerating exceptions. Returns CommandResult
    or None on transport error."""
    try:
        return executor.execute(command, timeout_sec=timeout)
    except Exception as e:  # noqa: BLE001
        _check(f"command errored: {command[:60]}", "warn", str(e))
        return None


def _out(res) -> str:
    if res is None:
        return ""
    return (res.stdout or "").strip()


_LOG_SIGNATURES = [
    ("outofmemory", "JVM OutOfMemoryError -- raise heap (HEAP env) or reduce threads."),
    ("cannot create native thread", "Thread/ulimit exhaustion on the loadgen."),
    ("no such file", "JMX references a file that was not deployed (CSV / ops sequence)."),
    ("could not find file", "JMX or a referenced file is missing on the loadgen."),
    ("illegalargumentexception", "Bad -J property or malformed JMX argument."),
    ("could not find or load main class", "Broken JMeter install / classpath."),
    ("address already in use", "Port conflict -- a stale JMeter is still bound."),
    ("permission denied", "Write/exec permission problem on the loadgen."),
    ("connection refused", "Target emulator host:port not reachable from the loadgen."),
    ("end of stream", "Emulator dropped the connection (target side)."),
]


def _tail_and_scan(executor, logpath: str, lines: int = 40) -> None:
    """Tail a JMeter log and flag known crash signatures.

    A healthy log ends with a Summariser summary + clean shutdown hook; if the
    tail shows that and no error, the run actually SUCCEEDED (look elsewhere)."""
    _check(f"log: {logpath}", "info")
    txt = _out(run(executor, f"tail -{lines} {logpath}"))
    _check(f"tail (last {lines} lines)", "info", txt or "(empty)")
    low = txt.lower()
    hit = False
    for sig, msg in _LOG_SIGNATURES:
        if sig in low:
            _check(f"signature detected: '{sig}'", "fail", msg)
            hit = True
    if not hit:
        if "summariser" in low and "err:" in low and "err:     0" not in low.replace(",", ""):
            _check("Summariser shows request ERRORS", "warn",
                   "JMeter ran but requests failed -- inspect Err counts above.")
        elif "shutdown hook ended" in low or "summariser" in low:
            _check("this log looks like a SUCCESSFUL run", "ok",
                   "No startup error here. If this run id failed, the failing "
                   "target's log is a DIFFERENT file -- use --run-id.")
        else:
            _check("no known crash signature in tail", "warn",
                   "Read the full log; the error may be earlier than the tail.")


# ---------------------------------------------------------------------------
# Connectivity (shared by both roles)
# ---------------------------------------------------------------------------
def check_connectivity(executor, host: str, os_family: str) -> bool:
    port = WINRM_PORT if os_family == "windows" else SSH_PORT
    print("\n  -- Connectivity --")
    try:
        with socket.create_connection((host, port), timeout=TCP_TIMEOUT_SEC):
            _check(f"TCP {host}:{port} reachable", "ok")
    except (socket.timeout, OSError) as e:
        _check(f"TCP {host}:{port} unreachable", "fail", str(e))
        _check("Cannot continue -- fix network / power / firewall first.", "warn")
        return False

    res = run(executor, "hostname")
    if res is not None and res.success and _out(res):
        _check("authenticated shell (hostname)", "ok", f"remote hostname: {_out(res)}")
        return True
    _check("authenticated shell (hostname)", "fail",
           f"exit={getattr(res, 'exit_code', '?')} "
           f"stderr={getattr(res, 'stderr', '')!r}")
    _check("Credentials or WinRM/SSH service problem. "
           "Run troubleshoot_credentials.py for detail.", "warn")
    return False


# ---------------------------------------------------------------------------
# Load-generator checks
# ---------------------------------------------------------------------------
def check_loadgen_linux(executor, run_id: Optional[int] = None) -> None:
    print("\n  -- Java --")
    res = run(executor, "java -version 2>&1")
    if res is not None and res.success and "version" in _out(res).lower():
        _check("java present", "ok", _out(res))
    else:
        _check("java NOT usable", "fail",
               "JMeter cannot start without Java. Install a JRE/JDK or fix "
               f"PATH/JAVA_HOME. Output:\n{_out(res)}")
    jh = _out(run(executor, "echo JAVA_HOME=$JAVA_HOME"))
    _check(jh or "JAVA_HOME=(unset)", "info")

    print("\n  -- JMeter binary --")
    jmeter_bin = None
    # explicit candidate paths first
    for root in LINUX_JMETER_ROOTS:
        cand = f"{root}/bin/jmeter"
        r = run(executor, f"test -x {cand} && echo FOUND || echo NO")
        if "FOUND" in _out(r):
            jmeter_bin = cand
            _check(f"found executable: {cand}", "ok")
            break
    if not jmeter_bin:
        r = run(executor, "command -v jmeter || true")
        if _out(r):
            jmeter_bin = _out(r).splitlines()[0]
            _check(f"found on PATH: {jmeter_bin}", "ok")
    if not jmeter_bin:
        _check("jmeter binary NOT found", "fail",
               f"Looked in {LINUX_JMETER_ROOTS} and PATH. Deployment/package "
               "group may not have installed JMeter on this loadgen.")
    else:
        r = run(executor, f"{jmeter_bin} --version 2>&1 | head -20", timeout=45)
        txt = _out(r)
        if r is not None and ("Apache JMeter" in txt or "Copyright" in txt):
            _check("jmeter --version runs", "ok", txt)
        else:
            _check("jmeter --version FAILED to run", "fail",
                   "Binary exists but won't execute. NOTE: if an earlier cycle "
                   "ran fine, this is almost never a static install issue (Java/"
                   "CRLF/perms) -- look at the Cross-cycle section below.\n" + txt)
            # --- auto deep-trace (was the manual follow-up; now inline) ---
            print("\n     .. deep trace of the failing launcher ..")
            _check("shebang (head -1)", "info", _out(run(executor, f"head -1 {jmeter_bin}")))
            _check("file type", "info", _out(run(executor, f"file {jmeter_bin}")))
            crlf = _out(run(executor, f"head -3 {jmeter_bin} | grep -c $'\\r' || echo 0"))
            if crlf and crlf.strip() not in ("0", ""):
                _check("CRLF line endings detected", "fail",
                       "Windows line endings -- run: dos2unix " + jmeter_bin)
            _check("bash -x trace (last 25 lines = failing step)", "info",
                   _out(run(executor, f"bash -x {jmeter_bin} --version 2>&1 | tail -25", timeout=45)))
            # Can the JVM even start standalone with a small heap right now?
            jv = _out(run(executor, "java -Xmx512m -version 2>&1"))
            _check("java -Xmx512m -version (JVM alloc smoke test)",
                   "ok" if "version" in jv.lower() else "fail",
                   jv or "JVM cannot start even standalone -- resource exhaustion "
                   "(RAM/threads) or broken Java. See Cross-cycle section.")

    print("\n  -- python3 + kill script (used to stop JMeter) --")
    r = run(executor, "python3 --version 2>&1")
    _check("python3", "ok" if (r and r.success) else "warn", _out(r))
    r = run(executor, "test -f /data/jmeter/bin/jmeter_kill.py && echo YES || echo NO")
    _check("/data/jmeter/bin/jmeter_kill.py deployed",
           "ok" if "YES" in _out(r) else "warn",
           "" if "YES" in _out(r) else "stop() will fail to reap the JVM.")

    print("\n  -- Disk space (full disk => JVM/JTL write fails at startup) --")
    r = run(executor, "df -h /data /opt /tmp / 2>/dev/null | sort -u")
    _check("df -h", "info", _out(r))
    r = run(executor, "df -P /data 2>/dev/null || df -P /opt 2>/dev/null")
    for line in _out(r).splitlines()[1:]:
        cols = line.split()
        if len(cols) >= 5:
            usep = cols[4].rstrip("%")
            if usep.isdigit() and int(usep) >= 95:
                _check(f"{cols[5] if len(cols) > 5 else cols[0]} is {cols[4]} full",
                       "fail", "Very likely the cause. Free space and retry.")

    print("\n  -- Memory (JVM can die instantly on OOM at heap alloc) --")
    r = run(executor, "free -m 2>/dev/null || cat /proc/meminfo | head -3")
    _check("free -m", "info", _out(r))

    print("\n  -- Runs dir writable --")
    for root in LINUX_JMETER_ROOTS:
        r = run(executor,
                f"test -d {root} && touch {root}/.diag_write_test 2>/dev/null "
                f"&& echo WRITABLE && rm -f {root}/.diag_write_test || echo NO")
        if "WRITABLE" in _out(r):
            _check(f"{root} writable", "ok")
        elif "NO" in _out(r):
            _check(f"{root} exists but NOT writable (or missing)", "warn",
                   "JMeter -l/-j paths under here will fail if not writable.")

    print("\n  -- Live JMeter / java processes (stale leftovers) --")
    r = run(executor, "pgrep -af '[j]meter' || echo none")
    _check("running jmeter", "info", _out(r))
    r = run(executor, "pgrep -af '[j]ava' || echo none")
    _check("running java", "info", _out(r))

    # ---- Cross-cycle degradation: why run 2/2 dies after run 1/2 passed ----
    # The loadgen is NOT snapshot-reverted between cycles, so leaked processes,
    # OOM, full /tmp, or exhausted ulimits from cycle 1 make cycle 2's JVM die
    # instantly (no log). If an earlier cycle worked, THIS is where to look.
    print("\n  -- Cross-cycle degradation (run 2 fails after run 1 passed) --")

    # (a) leaked JMETER still alive from a prior cycle (age + RSS).
    #     Match JMeter specifically (ApacheJMeter / jmeter path) -- a bare
    #     "java" is usually the emulator and is EXPECTED to be long-running.
    r = run(executor,
            "ps -eo pid,etimes,rss,args | grep -iE 'ApacheJMeter|/jmeter/bin|[j]meter -n' "
            "| grep -v grep || echo none")
    leftovers = _out(r)
    stale = [ln for ln in leftovers.splitlines()
             if ln.strip() and ln.strip() != "none" and (ln.split() and ln.split()[1].isdigit()
             and int(ln.split()[1]) > 120)]
    _check("leftover JMeter (pid etimes rss cmd)",
           "fail" if stale else "ok",
           (leftovers if leftovers.strip() != "none" else "none") +
           ("\n>> JMeter processes older than 120s are cycle-1 leftovers not "
            "reaped by jmeter_kill.py; they hold RAM/PIDs and starve cycle 2."
            if stale else ""))
    # any other long-lived java (emulator etc) -- informational only
    r = run(executor, "ps -eo pid,etimes,args | grep -i '[j]ava' | grep -iv jmeter || echo none")
    _check("other java (emulator etc -- expected)", "info", _out(r))

    # (b) OOM killer firing on the new JVM
    r = run(executor,
            "dmesg -T 2>/dev/null | grep -iE 'out of memory|killed process|oom' | tail -8 "
            "|| journalctl -k --no-pager 2>/dev/null | grep -iE 'out of memory|killed process' | tail -8 "
            "|| echo unavailable")
    oom = _out(r)
    if oom and oom != "unavailable" and oom.strip():
        _check("OOM killer activity found", "fail",
               oom + "\n>> the kernel is killing the JVM at startup -- reduce heap/"
               "threads, reap leftovers, or add RAM.")
    else:
        _check("OOM killer scan", "info",
               "no OOM entries (or dmesg restricted -- try as root)")

    # (c) /tmp full -> JVM cannot create hsperfdata/temp -> dies fast, no log
    r = run(executor, "df -Ph /tmp 2>/dev/null | tail -1")
    _check("/tmp usage", "info", _out(r))
    r = run(executor, "df -P /tmp 2>/dev/null | tail -1")
    cols = _out(r).split()
    if len(cols) >= 5 and cols[4].rstrip("%").isdigit() and int(cols[4].rstrip("%")) >= 95:
        _check(f"/tmp is {cols[4]} full", "fail", "JVM temp writes fail -> instant death, no log.")

    # (d) accumulated run artifacts eating the disk
    r = run(executor, "du -sh /data/jmeter/runs 2>/dev/null || echo '?'")
    _check("size of /data/jmeter/runs (accumulates every cycle)", "info", _out(r))

    # (e) ulimits vs current usage (leaked threads/fds -> 'cannot create thread')
    r = run(executor, "bash -lc 'ulimit -u; ulimit -n' 2>/dev/null")
    _check("ulimit  max-user-procs / open-files", "info", _out(r))
    r = run(executor, "echo procs=$(ps -eLf 2>/dev/null | wc -l) open_fds=$(lsof 2>/dev/null | wc -l)")
    _check("current thread / fd counts", "info", _out(r))

    # If we know the run id, inspect that exact run dir. Real layout is
    # /data/jmeter/runs/baseline_<run>/lg_<lg>/target_<srv>/{test.jmx,results.jtl,jmeter.log}
    if run_id is not None:
        print(f"\n  -- Run dir for baseline_{run_id} --")
        base = f"/data/jmeter/runs/baseline_{run_id}"
        _check(f"ls -laR {base}", "info",
               _out(run(executor, f"ls -laR {base} 2>/dev/null")) or "(missing -- JMX may never have deployed)")
        # flag empty / missing JMX or ops CSV (a common 5s-crash cause)
        r = run(executor, f"find {base} -name test.jmx -size 0 2>/dev/null")
        if _out(r):
            _check("test.jmx is EMPTY (0 bytes)", "fail",
                   "JMeter exits immediately on an empty/invalid JMX -- redeploy.")
        r = run(executor, f"find {base} -name 'ops_sequence_*.csv' -size 0 2>/dev/null")
        if _out(r):
            _check("ops_sequence CSV is EMPTY (0 bytes)", "warn", _out(r))

    # When a run id is given, tail THAT run's own log(s) -- the loadgen is
    # shared, so the globally-newest log may belong to a later, successful run.
    if run_id is not None:
        print(f"\n  -- jmeter.log(s) for baseline_{run_id} (THE actual crash reason) --")
        base = f"/data/jmeter/runs/baseline_{run_id}"
        logs = _out(run(executor, f"find {base} -name jmeter.log 2>/dev/null"))
        if logs.strip():
            for lf in logs.splitlines():
                _tail_and_scan(executor, lf, lines=60)
        else:
            _check(f"NO jmeter.log under {base}", "fail",
                   "JMeter died before it could open its log -- almost always a "
                   "missing/empty test.jmx or ops CSV (see run-dir listing above), "
                   "or the process never launched. Check orchestrator stderr for "
                   "that run too.")
    else:
        print("\n  -- Newest jmeter.log (may be a LATER run on this shared loadgen) --")
        find_cmd = (
            "find /data/jmeter/runs /opt/jmeter /tmp -name '*.log' "
            "-printf '%T@ %p\\n' 2>/dev/null | sort -nr | head -1 | cut -d' ' -f2-"
        )
        latest = _out(run(executor, find_cmd))
        if latest:
            _check("tip: pass --run-id <N> to see the FAILED run's log, not the newest",
                   "info")
            _tail_and_scan(executor, latest, lines=40)
        else:
            _check("no JMeter log found", "warn",
                   "None written yet, or logs live elsewhere. Pass --run-id <N>.")


def check_loadgen_windows(executor) -> None:
    print("\n  -- Java --")
    r = run(executor, "java -version 2>&1")
    txt = _out(r)
    _check("java present", "ok" if "version" in txt.lower() else "fail",
           txt or "Java not on PATH -- JMeter cannot start.")

    print("\n  -- JMeter binary --")
    jmeter_bin = None
    for root in WIN_JMETER_ROOTS:
        cand = f"{root}\\bin\\jmeter.bat"
        r = run(executor, f'if exist "{cand}" (echo FOUND) else (echo NO)')
        if "FOUND" in _out(r):
            jmeter_bin = cand
            _check(f"found: {cand}", "ok")
            break
    if not jmeter_bin:
        _check("jmeter.bat NOT found", "fail",
               f"Looked in {WIN_JMETER_ROOTS}.")
    else:
        r = run(executor, f'"{jmeter_bin}" --version', timeout=45)
        t = _out(r)
        _check("jmeter --version runs",
               "ok" if ("Apache JMeter" in t or "Copyright" in t) else "fail", t)

    print("\n  -- Disk space --")
    r = run(executor,
            'powershell -Command "Get-PSDrive -PSProvider FileSystem | '
            'Select-Object Name,@{n=\'FreeGB\';e={[math]::Round($_.Free/1GB,1)}},'
            '@{n=\'UsedGB\';e={[math]::Round($_.Used/1GB,1)}} | Format-Table -Auto | Out-String"')
    _check("drives", "info", _out(r))

    print("\n  -- Live java / jmeter processes --")
    r = run(executor, 'tasklist /FI "IMAGENAME eq java.exe" /NH')
    _check("java.exe", "info", _out(r) or "(none)")

    print("\n  -- Newest JMeter log --")
    ps = ('powershell -Command "Get-ChildItem -Path %s -Recurse -Filter *.log '
          '-ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Desc | '
          'Select-Object -First 1 -Expand FullName"')
    roots = ",".join(f"'{r}'" for r in WIN_JMETER_ROOTS)
    r = run(executor, ps % roots)
    latest = _out(r)
    if latest:
        _check(f"latest log: {latest}", "info")
        r = run(executor, f'powershell -Command "Get-Content -Tail 40 \'{latest}\'"')
        _check("log tail", "info", _out(r) or "(empty)")
    else:
        _check("no JMeter log found", "warn")


# ---------------------------------------------------------------------------
# Target checks
# ---------------------------------------------------------------------------
def check_target_linux(executor) -> None:
    print("\n  -- Emulator install --")
    r = run(executor, "test -d /opt/emulator && echo YES || echo NO")
    _check("/opt/emulator present", "ok" if "YES" in _out(r) else "warn", _out(r))
    r = run(executor, "pgrep -af '[e]mulator' || echo none")
    _check("emulator process", "info", _out(r))

    print("\n  -- Output / stats dirs writable --")
    for d in ["/opt/emulator/output", "/opt/emulator/stats"]:
        r = run(executor,
                f"test -d {d} && touch {d}/.diag 2>/dev/null && echo W && rm -f {d}/.diag || echo NO")
        _check(f"{d}", "ok" if "W" in _out(r) else "warn", _out(r))

    print("\n  -- Disk space --")
    _check("df -h", "info", _out(run(executor, "df -h /opt / /tmp 2>/dev/null | sort -u")))

    print("\n  -- python3 --")
    r = run(executor, "python3 --version 2>&1")
    _check("python3", "ok" if (r and r.success) else "warn", _out(r))


def check_target_windows(executor) -> None:
    print("\n  -- Emulator install --")
    r = run(executor, 'if exist "C:\\emulator" (echo YES) else (echo NO)')
    _check("C:\\emulator present", "ok" if "YES" in _out(r) else "warn", _out(r))
    r = run(executor, 'tasklist /FI "IMAGENAME eq *emulator*" /NH 2>NUL')
    _check("emulator process", "info", _out(r) or "(none)")

    print("\n  -- Disk space --")
    r = run(executor,
            'powershell -Command "Get-PSDrive -PSProvider FileSystem | '
            'Select Name,@{n=\'FreeGB\';e={[math]::Round($_.Free/1GB,1)}} | '
            'Format-Table -Auto | Out-String"')
    _check("drives", "info", _out(r))


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------
def pick_role(cli_role: Optional[str]) -> ServerRole:
    if cli_role:
        return ServerRole.loadgen if cli_role == "loadgen" else ServerRole.target
    print("\nWhat do you want to check?")
    print("  1. Target server  (also auto-checks its load generator)")
    print("  2. Load generator only")
    while True:
        raw = input("Pick 1 or 2: ").strip()
        if raw == "1":
            return ServerRole.target
        if raw == "2":
            return ServerRole.loadgen


def pick_server(servers: List[ServerORM],
                cli_server: Optional[int],
                cli_host: Optional[str]) -> Optional[ServerORM]:
    if cli_server is not None:
        for s in servers:
            if s.id == cli_server:
                return s
        print(f"No {servers[0].role.value if servers else ''} server with id={cli_server}.")
        return None
    if cli_host:
        matches = [s for s in servers if cli_host.lower() in (s.hostname or "").lower()
                   or cli_host in (s.ip_address or "")]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            print(f"No server hostname/ip contains '{cli_host}'.")
            return None
        print(f"'{cli_host}' matched several; be more specific:")
        servers = matches  # fall through to interactive over the narrowed set

    print("\nServers:")
    for i, s in enumerate(servers, start=1):
        osf = s.os_family.value if s.os_family else "?"
        print(f"  {i}. id={s.id:<4} {s.hostname:30s} {s.ip_address:16s} ({osf})")
    raw = input("\nPick a server number: ").strip()
    if not raw.isdigit():
        return None
    idx = int(raw) - 1
    return servers[idx] if 0 <= idx < len(servers) else None


# ---------------------------------------------------------------------------
# Loadgen resolution + reusable per-server diagnostic
# ---------------------------------------------------------------------------
def resolve_loadgen(session, target: ServerORM) -> Optional[ServerORM]:
    """Find the load generator that serves a target.

    Uses ServerORM.default_loadgen_id (the same field the orchestrator falls
    back to when a run has no per-test loadgenerator_id override -- see
    baseline_test_runs.py). A specific test run may override this, but the
    default is the right answer for a standalone probe.
    """
    if not target.default_loadgen_id:
        return None
    return session.get(ServerORM, target.default_loadgen_id)


def diagnose_server(credentials: CredentialsStore, server: ServerORM,
                    role: ServerRole, run_id: Optional[int] = None) -> bool:
    """Connect to one server and run its role-specific checks.

    Returns True if connectivity succeeded (checks ran), False otherwise.
    """
    os_family = server.os_family.value if server.os_family else "linux"
    _section(f"{role.value.upper()} check -- {server.hostname} "
             f"(id={server.id}, {server.ip_address}, {os_family})")

    cred = credentials.get_server_credential(server.id, os_family)
    if cred is None:
        _check("No credentials resolved for this server", "fail",
               "Fix credentials.json (by_server_id / by_os_type).")
        return False

    executor = create_executor(
        os_family=os_family,
        host=server.ip_address,
        username=cred.username,
        password=cred.password,
    )
    try:
        if not check_connectivity(executor, server.ip_address, os_family):
            return False
        if role == ServerRole.loadgen:
            if os_family == "windows":
                check_loadgen_windows(executor)
            else:
                check_loadgen_linux(executor, run_id=run_id)
        else:
            (check_target_windows if os_family == "windows" else check_target_linux)(executor)
        return True
    except Exception:
        _section("UNEXPECTED ERROR")
        print(traceback.format_exc())
        return False
    finally:
        try:
            executor.close()
        except Exception:
            pass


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
    p.add_argument("--role", choices=["target", "loadgen"], default=None)
    p.add_argument("--server", type=int, default=None, help="server id")
    p.add_argument("--host", default=None,
                   help="hostname/ip substring, e.g. 0019")
    p.add_argument("--no-loadgen", action="store_true",
                   help="when checking a target, do NOT also check its load generator")
    p.add_argument("--run-id", type=int, default=None,
                   help="baseline test_run id of the failed run; inspects "
                        "/data/jmeter/runs/baseline_<id>/ and tails its jmeter.log")
    args = p.parse_args()

    cfg = load_config(args.config)
    db_url = args.db_url or cfg.database.url
    cred_path = args.credentials or str(REPO / "orchestrator" / "config" / "credentials.json")
    print(f"# config:      {Path(args.config).resolve()}")
    print(f"# db url:      {db_url}")
    print(f"# credentials: {Path(cred_path).resolve()} (exists={Path(cred_path).exists()})")
    credentials = CredentialsStore(cred_path)

    role = pick_role(args.role)

    engine = create_engine(db_url)
    with Session(engine) as session:
        servers = (session.query(ServerORM)
                   .filter(ServerORM.role == role)
                   .order_by(ServerORM.hostname).all())
        if not servers:
            print(f"No {role.value}-role servers found in DB.")
            return 1

        server = pick_server(servers, args.server, args.host)
        if server is None:
            print("No server selected. Exiting.")
            return 1

        # 1) Check the selected server.
        diagnose_server(credentials, server, role, run_id=args.run_id)

        # 2) If it's a target, also check the load generator that serves it --
        #    that's where JMeter actually runs, and where the
        #    "JMeter not running 5s after start" crash lives.
        if role == ServerRole.target and not args.no_loadgen:
            loadgen = resolve_loadgen(session, server)
            if loadgen is None:
                _section(f"LOAD GENERATOR for {server.hostname}")
                _check("No default_loadgen_id set on this target", "warn",
                       "Cannot auto-resolve the loadgen. A specific test run may "
                       "pass a loadgenerator_id override; set default_loadgen_id "
                       "or re-run with --role loadgen --host <loadgen>.")
            else:
                print(f"\n>>> Target {server.hostname} is served by load generator "
                      f"'{loadgen.hostname}' (id={loadgen.id}) -- checking it now.")
                diagnose_server(credentials, loadgen, ServerRole.loadgen, run_id=args.run_id)

    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
