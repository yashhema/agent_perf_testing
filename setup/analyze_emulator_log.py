#!/usr/bin/env python3
"""Analyze emulator.log / emulator_err.log that were ALREADY copied to the
orchestrator by run_emulator_hang_diag.py / vm_reset_and_collect.py (the zips
under ./emulator_hang_diag and ./vm_reset_diag). Read-only.

Answers: when did the emulator start, when did it stop logging (= freeze
time), how often did a given error occur (default: the OSHI/WMI COM error
-2147221168 = 0x80040150 REGDB_E_READREGDB on Win32_LogicalDiskToPartition),
and did it start at test start (noise) or ramp up before the freeze (symptom)?

Run on the orchestrator from the repo root (py311env):

    # auto-discover every zip/log under ./emulator_hang_diag and ./vm_reset_diag
    python setup/analyze_emulator_log.py

    # specific files / folders / zips
    python setup/analyze_emulator_log.py vm_reset_diag/20261214_1400/s4wl2tstapp0006

    # also ask the target(s) for WMI-Activity + low-memory events (WinRM, read-only)
    python setup/analyze_emulator_log.py --events-run-id 107 --since "2026-12-14 10:30"

Options:
    --pattern REGEX     what to count (default '2147221168|Win32_LogicalDiskToPartition')
    --bucket-min N      histogram bucket size in minutes (default 10)
    --freeze "YYYY-MM-DD HH:MM"  mark this time in the histogram (default 2026-12-14 11:34)
"""
from __future__ import annotations

import argparse
import re
import sys
import tarfile
import zipfile
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[0]

TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})")
LEVEL_RE = re.compile(r"\b(WARN|ERROR|FATAL|SEVERE)\b")
BAD_RE = re.compile(r"OutOfMemory|Java heap space|GC overhead|StackOverflow|hs_err", re.I)
DEFAULT_PATTERN = r"2147221168|Win32_LogicalDiskToPartition"
LOG_NAMES = ("emulator.log", "emulator_err.log")


def is_wanted(name: str) -> bool:
    """emulator.log, emulator_err.log, rotated emulator_*prev_*.log, JVM
    gc_*.log(.N) and the per-sample stats journal *_samples.jsonl."""
    return ((name.startswith("emulator") and ".log" in name)
            or (name.startswith("gc_") and ".log" in name)
            or name.endswith("_samples.jsonl"))


# ------------------------------------------------------------ discovery ---
def iter_logs(paths: List[Path]) -> Iterable[Tuple[str, bytes]]:
    """Yield (label, bytes) for every emulator*.log found in the given
    files / folders / .zip / .tar.gz (recursing into folders)."""
    for p in paths:
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and (is_wanted(f.name) or f.suffix == ".zip"
                                    or f.name.endswith(".tar.gz")):
                    yield from iter_logs([f])
        elif p.suffix == ".zip":
            try:
                with zipfile.ZipFile(p) as z:
                    for n in z.namelist():
                        if is_wanted(Path(n).name):
                            yield f"{p}!{n}", z.read(n)
            except zipfile.BadZipFile:
                print(f"WARNING: bad zip {p}")
        elif p.name.endswith(".tar.gz"):
            try:
                with tarfile.open(p) as t:
                    for m in t.getmembers():
                        if m.isfile() and is_wanted(Path(m.name).name):
                            yield f"{p}!{m.name}", t.extractfile(m).read()
            except tarfile.TarError:
                print(f"WARNING: bad tar {p}")
        elif p.is_file():
            yield str(p), p.read_bytes()


def decode(b: bytes) -> str:
    if b[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return b.decode("utf-16", errors="replace")
    return b.decode("utf-8", errors="replace")


def ts_of(line: str) -> Optional[datetime]:
    m = TS_RE.search(line[:60])
    if not m:
        return None
    try:
        return datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def signature(line: str) -> str:
    """Strip timestamp / pid / thread so identical messages group together."""
    s = line.split(" : ", 1)[1] if " : " in line else line
    s = re.sub(r"\d+", "#", s)
    return s.strip()[:160]


# ------------------------------------------------------------- journals ---
def analyze_journal(label: str, text: str) -> None:
    """Per-sample stats journal: when did samples stop, and what did the last
    minutes look like (system + monitored agent processes)?"""
    import json
    print("\n" + "=" * 100)
    print(f"{label}  (stats journal)")
    rows, metas = [], []
    for ln in text.splitlines():
        try:
            o = json.loads(ln)
        except ValueError:
            continue
        (metas if "_meta" in o else rows).append(o)
    for m in metas:
        print(f"  meta: {m}")
    if not rows:
        print("  no samples")
        return
    print(f"  {len(rows)} samples, first {rows[0].get('timestamp')}  last {rows[-1].get('timestamp')}")
    if not any(m.get("_meta") == "collection_stopped" for m in metas):
        print("  NO 'collection_stopped' marker -> collection never stopped cleanly "
              "(JVM hung/killed or box froze); the last sample is the last moment it was alive")
    print("  last 10 samples:  timestamp | cpu% | mem% | availMB | diskW MB/s | top agent procs (cpu%/rssMB)")
    for r in rows[-10:]:
        procs = sorted(r.get("process_stats") or [], key=lambda p: -(p.get("cpu_percent") or 0))[:3]
        ptxt = ", ".join(f"{p.get('name')} {p.get('cpu_percent')}/{p.get('memory_rss_mb')}" for p in procs)
        print(f"    {r.get('timestamp')} | {r.get('cpu_percent')} | {r.get('memory_percent')} | "
              f"{r.get('memory_available_mb')} | {r.get('disk_write_rate_mbps')} | {ptxt}")
    mins = [r.get("memory_available_mb") for r in rows if isinstance(r.get("memory_available_mb"), (int, float))]
    cpus = [r.get("cpu_percent") for r in rows if isinstance(r.get("cpu_percent"), (int, float))]
    if mins:
        print(f"  min available memory over the run: {min(mins)} MB; peak CPU {max(cpus) if cpus else '?'}%")


# ------------------------------------------------------------- analysis ---
def analyze(label: str, text: str, pat: re.Pattern, bucket_min: int,
            freeze: Optional[datetime]) -> None:
    lines = text.splitlines()
    print("\n" + "=" * 100)
    print(f"{label}\n  {len(lines)} lines, {len(text) / 1024:.0f} KB")
    if not lines:
        print("  (empty)")
        return

    stamped = [(ts_of(ln), ln) for ln in lines]
    with_ts = [(t, ln) for t, ln in stamped if t]
    print("  first lines:")
    for ln in lines[:3]:
        print(f"    {ln[:200]}")
    print("  last lines (logging stopped here = freeze time if the JVM hung):")
    for ln in lines[-3:]:
        print(f"    {ln[:200]}")
    if with_ts:
        first_t, last_t = with_ts[0][0], with_ts[-1][0]
        print(f"  time span: {first_t}  ->  {last_t}   ({last_t - first_t})")
        if freeze:
            gap = freeze - last_t
            print(f"  last timestamped line vs freeze mark {freeze}: "
                  f"{'BEFORE' if gap.total_seconds() > 0 else 'after'} by {abs(gap)}")

    # pattern occurrences
    hits = [(t, ln) for t, ln in stamped if pat.search(ln)]
    print(f"\n  pattern /{pat.pattern}/: {len(hits)} line(s)")
    if hits:
        print(f"    first: {hits[0][1][:220]}")
        print(f"    last:  {hits[-1][1][:220]}")
        hit_ts = [t for t, _ in hits if t]
        if hit_ts and with_ts:
            start = with_ts[0][0]
            mins = (hit_ts[0] - start).total_seconds() / 60
            print(f"    first occurrence {mins:.1f} min after log start "
                  f"({'from the start -> likely steady noise' if mins < 3 else 'NOT from the start -> started later'})")
            hist = Counter()
            for t in hit_ts:
                b = t - timedelta(minutes=t.minute % bucket_min, seconds=t.second)
                hist[b] += 1
            # include empty buckets across the whole log span
            b = with_ts[0][0].replace(second=0) - timedelta(minutes=with_ts[0][0].minute % bucket_min)
            end = with_ts[-1][0]
            peak = max(hist.values())
            print(f"    per {bucket_min}-min bucket:")
            while b <= end:
                n = hist.get(b, 0)
                bar = "#" * max(0, round(40 * n / peak)) if peak else ""
                mark = ""
                if freeze and b <= freeze < b + timedelta(minutes=bucket_min):
                    mark = "   <== freeze"
                print(f"      {b:%m-%d %H:%M}  {n:6d}  {bar}{mark}")
                b += timedelta(minutes=bucket_min)

    # top WARN/ERROR signatures
    lv = [ln for _, ln in stamped if LEVEL_RE.search(ln[:120])]
    print(f"\n  WARN/ERROR lines: {len(lv)}; top 10 distinct messages:")
    for sig, n in Counter(signature(ln) for ln in lv).most_common(10):
        print(f"    {n:7d}  {sig}")

    bad = [ln for _, ln in stamped if BAD_RE.search(ln)]
    print(f"\n  OutOfMemory / GC overhead / StackOverflow lines: {len(bad)}")
    for ln in bad[:5]:
        print(f"    {ln[:220]}")

    # exception class names (stack-trace headers)
    exc = Counter(m.group(0) for ln in lines
                  for m in [re.search(r"\b[\w.]+(Exception|Error)\b", ln)] if m)
    if exc:
        print("  exception/error class names (top 8):")
        for name, n in exc.most_common(8):
            print(f"    {n:7d}  {name}")


# ------------------------------------------------------- remote events ---
EVENTS_PS = (
    "$s=[datetime]'{since}';$e=[datetime]'{until}';"
    "$q=@(@{{LogName='Microsoft-Windows-WMI-Activity/Operational';Id=5612,5858;StartTime=$s;EndTime=$e}},"
    "@{{LogName='System';ProviderName='Microsoft-Windows-Resource-Exhaustion-Detector';StartTime=$s;EndTime=$e}},"
    "@{{LogName='System';Id=6008,41,1074,6005,6006;StartTime=$s}});"
    "foreach($f in $q){{Get-WinEvent -FilterHashtable $f -MaxEvents 60 -EA SilentlyContinue|Sort-Object TimeCreated|"
    "%{{'{{0:s}} [{{1}}] {{2}} {{3}}' -f $_.TimeCreated,$_.LogName.Split('/')[0],$_.Id,"
    "(($_.Message -replace '\\s+',' ').Substring(0,[Math]::Min(220,$_.Message.Length)))}}}}"
)


def remote_events(args) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    sys.path.insert(0, str(HERE))
    import run_emulator_hang_diag as diag
    from orchestrator.config.credentials import CredentialsStore
    from orchestrator.config.settings import load_config
    from orchestrator.infra.remote_executor import WinRMExecutor

    cfg = load_config(str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    creds = CredentialsStore(str(REPO / "orchestrator" / "config" / "credentials.json"))
    ns = argparse.Namespace(run_id=args.events_run_id, servers=args.events_servers,
                            host=args.events_host)
    with Session(create_engine(cfg.database.url)) as session:
        servers = diag.resolve_servers(session, ns)
    script = EVENTS_PS.format(since=args.since, until=args.until)
    tmp = Path("_events_query.ps1")
    tmp.write_text(script, encoding="utf-8")
    try:
        for s in servers:
            print("\n" + "=" * 100)
            print(f"EVENTS on {s.hostname} ({s.ip_address}) {args.since} .. {args.until}")
            cred = creds.get_server_credential(s.id, "windows")
            if cred is None:
                print("  no credential")
                continue
            try:
                ex = WinRMExecutor(s.ip_address, cred.username, cred.password)
                ex.upload(str(tmp), r"C:\Windows\Temp\_events_query.ps1")
                r = ex.execute(r'powershell -NoProfile -ExecutionPolicy Bypass -File '
                               r'"C:\Windows\Temp\_events_query.ps1"', timeout_sec=180)
                out = r.stdout.strip()
                print(out if out else "  (no matching events: no WMI quota/failed-query, low-memory or "
                                      "unexpected-shutdown events in the window)")
                if r.stderr.strip():
                    print("  stderr: " + r.stderr.strip()[:500])
                ex.close()
            except Exception as e:
                print(f"  FAIL: {type(e).__name__}: {e}")
        print("\n  legend: WMI 5612 = provider exceeded memory quota, 5858 = failed WMI query "
              "(ResultCode), Resource-Exhaustion 2004 = low virtual memory, 6008 = unexpected "
              "shutdown, 41 = Kernel-Power (hard reset), 1074/6006/6005 = clean restart/stop/start")
    finally:
        tmp.unlink(missing_ok=True)


# ----------------------------------------------------------------- main ---
def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("paths", nargs="*", help="files / folders / zips (default: ./emulator_hang_diag ./vm_reset_diag)")
    p.add_argument("--pattern", default=DEFAULT_PATTERN)
    p.add_argument("--bucket-min", type=int, default=10)
    p.add_argument("--freeze", default="2026-12-14 11:34", help="time to mark; '' to disable")
    p.add_argument("--events-run-id", type=int, help="also pull Windows events from this run's targets via WinRM")
    p.add_argument("--events-servers", help="... or these server ids")
    p.add_argument("--events-host", help="... or these IPs/hostnames")
    p.add_argument("--since", default="2026-12-14 10:00", help="event window start (target local time)")
    p.add_argument("--until", default="2026-12-14 12:00",
                   help="end of window for WMI / low-memory events (reboot events use no end)")
    args = p.parse_args()

    sys.path.insert(0, str(REPO / "orchestrator" / "src"))
    freeze = datetime.strptime(args.freeze, "%Y-%m-%d %H:%M") if args.freeze else None
    pat = re.compile(args.pattern)

    paths = [Path(x) for x in args.paths] or [d for d in (Path("emulator_hang_diag"), Path("vm_reset_diag"))
                                              if d.exists()]
    found = 0
    if paths:
        for label, data in iter_logs(paths):
            found += 1
            if label.endswith("_samples.jsonl"):
                analyze_journal(label, decode(data))
            else:
                analyze(label, decode(data), pat, args.bucket_min, freeze)
    if not found:
        print(f"No emulator.log / emulator_err.log found under {[str(x) for x in paths] or '(nothing)'}")

    if args.events_run_id or args.events_servers or args.events_host:
        remote_events(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
