#!/usr/bin/env python3
"""Standalone stats collector — produces the SAME stats.json as the emulator.

Why this exists
---------------
Two performance-monitoring worlds need one common storage area and one common
report:

  (a) server lab  — orchestrator + emulator + JMeter.  Stats come from the
      emulator's psutil collector; transaction timing comes from JMeter JTL.
  (b) EUC lab     — Procyon run manually on a laptop.  Transaction timing comes
      from the Procyon CSV; there was no stats collector equivalent.

This script is (b)'s stats collector.  It mirrors
`emulator/app/stats/collector.py` exactly — same sampling algorithm, same
rounding, same percentile function, same JSON shape — so a stats.json produced
here is byte-comparable with one produced by the emulator, and every downstream
parser / Excel exporter works unchanged.

Self-contained on purpose: no `orchestrator.*` imports, so it can be copied to
any laptop.  `start` needs only psutil; `upload` additionally needs
google-cloud-storage.

Usage
-----
    # 1. one collector run == one Procyon loop == one cycle
    python collect_stats.py start --cycle 1
    #    ... run ONE Procyon loop ...
    #    ... Ctrl-C (or kill) the collector ...

    # 2. later, push it
    python collect_stats.py upload --run <run_dir>            # dry-run
    python collect_stats.py upload --run <run_dir> --execute

    python collect_stats.py versions      # just probe agent versions and exit

Hard kills are survivable: every sample is flushed+fsynced to samples.jsonl as
it is taken.  A clean Ctrl-C/SIGTERM assembles stats.json immediately; after a
SIGKILL or a reboot, `upload` assembles it from whatever samples.jsonl holds.

Platform notes — we do what the server lab's emulator does, per platform
------------------------------------------------------------------------
Linux:   run with sudo (the emulator runs as root under systemd).  System CPU
         is read from /proc/stat directly.  Per-agent CPU/mem come from
         world-readable /proc/<pid>/{stat,status}; per-agent disk IO comes from
         /proc/<pid>/io which is root-only — without sudo it reads 0.0.
Windows: run elevated.  PPL-protected EDR processes deny per-process reads even
         elevated and record 0.0 — see README "Known gap"; validate on a real
         laptop before trusting per-agent numbers.
macOS:   runs but degraded: no Process.io_counters() (per-agent disk IO always
         0.0), sudo required to read other users' processes, and no Procyon —
         stats-only, not a supported lab platform.
All:     network is captured SYSTEM-WIDE only; no OS exposes per-process
         network bytes via psutil (matches the server lab).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCHEMA_VERSION = "1.0"
SAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]")

# Procyon writes:  {test_case}-{host}-{YYYYMMDD-HHMM}-loop-{N}.csv
# Same regex as orchestrator/src/orchestrator/euc/parsers/procyon.py
PROCYON_FILENAME_RE = re.compile(
    r"^(?P<test_case>[^-]+)-(?P<host>[^-]+)-(?P<ts>\d{8}-\d{4})-loop-(?P<loop>\d+)\.csv$",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def utc_now_iso() -> str:
    """Timestamp format used by the emulator collector.

    Produces exactly what `datetime.utcnow().isoformat() + "Z"` produces, but
    without the call that Python 3.12 deprecates.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z"


def sanitize(value: str) -> str:
    """Path-safe token.  Raw value is always kept in the manifest."""
    out = SAFE_CHARS.sub("_", str(value).strip())
    return out or "unknown"


def fs(path: Path) -> str:
    """Filesystem-safe string for `path`.

    Windows refuses paths over MAX_PATH (260) unless the extended-length
    prefix is used, and base_dir + run_id + a Procyon filename crosses that
    easily -- measured at 272 chars in testing.  The failure mode is a bare
    `WinError 3: The system cannot find the path specified`, which reads like
    a missing file rather than a length problem, so every filesystem call in
    this script goes through here.
    """
    resolved = str(Path(path).resolve())
    if sys.platform == "win32" and not resolved.startswith("\\\\?\\"):
        if resolved.startswith("\\\\"):                 # UNC share
            return "\\\\?\\UNC\\" + resolved[2:]
        return "\\\\?\\" + resolved
    return resolved


def lp(path: Path) -> Path:
    """Path object safe for long Windows paths -- see fs().

    Use for stat()/exists()/glob() on anything under base_dir; `fs()` covers
    the open()/copy()/mkdir() calls that take a string.
    """
    return Path(fs(path))


def load_config_file(path: Path) -> Dict[str, Any]:
    """Load .json directly; .yaml/.yml via PyYAML if it happens to be installed."""
    if not path.exists():
        raise SystemExit(f"config not found: {path}")
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore
        except ImportError:
            raise SystemExit(
                f"{path} is YAML but PyYAML is not installed.\n"
                f"Either 'pip install --user pyyaml' or use a .json config."
            )
        return yaml.safe_load(text) or {}
    return json.loads(text)


def percentile(sorted_data: List[float], percent: int) -> float:
    """Identical to StatsCollector._percentile — linear interpolation.

    Kept character-for-character equivalent so summaries match the emulator's.
    """
    if not sorted_data:
        return 0.0
    k = (len(sorted_data) - 1) * percent / 100
    f = int(k)
    c = f + 1 if f + 1 < len(sorted_data) else f
    if f == c:
        return sorted_data[f]
    return sorted_data[f] * (c - k) + sorted_data[c] * (k - f)


# ---------------------------------------------------------------------------
# agent version probing
# ---------------------------------------------------------------------------
def run_version_command(entry: Dict[str, Any], timeout: int = 60) -> Dict[str, Any]:
    """Run one agent's version command and capture the result.

    A failure is recorded, never fatal — a laptop missing one agent must not
    abort the whole collection.  Raw stdout is always kept so a wrong
    version_regex can be re-applied later without re-running anything.
    """
    name = entry.get("name") or "unnamed"
    cmd = entry.get("version_cmd")
    shell_kind = (entry.get("shell") or "sh").lower()

    result: Dict[str, Any] = {
        "name": name,
        "main": bool(entry.get("main")),
        "version_cmd": cmd,
        "shell": shell_kind,
        "version": None,
        "stdout": "",
        "stderr": "",
        "returncode": None,
        "error": None,
    }
    if not cmd:
        result["error"] = "no version_cmd configured"
        return result

    if shell_kind == "powershell":
        argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd]
        use_shell = False
    elif shell_kind == "cmd":
        argv = ["cmd", "/c", cmd]
        use_shell = False
    else:
        argv = cmd
        use_shell = True

    try:
        proc = subprocess.run(
            argv, shell=use_shell, capture_output=True, text=True, timeout=timeout,
        )
        result["stdout"] = (proc.stdout or "").strip()
        result["stderr"] = (proc.stderr or "").strip()
        result["returncode"] = proc.returncode
    except subprocess.TimeoutExpired:
        result["error"] = f"timed out after {timeout}s"
        return result
    except Exception as exc:                                   # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    raw = result["stdout"]
    pattern = entry.get("version_regex")
    if pattern:
        try:
            match = re.search(pattern, raw)
            if match:
                result["version"] = (match.group(1) if match.groups() else match.group(0)).strip()
            else:
                result["error"] = "version_regex did not match stdout"
        except re.error as exc:
            result["error"] = f"bad version_regex: {exc}"
    elif raw:
        result["version"] = raw.splitlines()[0].strip()

    if result["version"] is None and result["error"] is None:
        result["error"] = "command produced no output"
    return result


def probe_agents(agents: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Probe every configured agent; return (all results, the main one)."""
    results = [run_version_command(a) for a in agents]
    main = next((r for r in results if r["main"]), None)
    if main is None and results:
        main = results[0]
    return results, main


# ---------------------------------------------------------------------------
# sampling — mirrors emulator/app/stats/collector.py
# ---------------------------------------------------------------------------
class Sampler:
    """One sample per call to `sample()`, with the emulator's exact maths."""

    def __init__(self, patterns: List[str]) -> None:
        import psutil  # imported here so `upload` works without psutil

        self.psutil = psutil
        self.compiled: List[re.Pattern] = []
        for pattern in patterns:
            try:
                self.compiled.append(re.compile(pattern))
            except re.error as exc:
                print(f"[warn] invalid process pattern {pattern!r}: {exc}", file=sys.stderr)

        self._start_time: Optional[float] = None
        self._last_sample_time: Optional[float] = None
        self._prev_cpu_times: Optional[tuple] = None
        self._last_disk_read = 0
        self._last_disk_write = 0
        self._last_net_sent = 0
        self._last_net_recv = 0
        self._prev_proc_io: Dict[int, Tuple[int, int]] = {}

    def start(self) -> None:
        self._start_time = time.time()
        self._last_sample_time = self._start_time
        # Prime the counters so the first sample's rates are not a spike from
        # boot-time totals.  The emulator primes them the same way.
        self._read_cpu_percent()
        disk_io = self.psutil.disk_io_counters()
        net_io = self.psutil.net_io_counters()
        self._last_disk_read = disk_io.read_bytes if disk_io else 0
        self._last_disk_write = disk_io.write_bytes if disk_io else 0
        self._last_net_sent = net_io.bytes_sent if net_io else 0
        self._last_net_recv = net_io.bytes_recv if net_io else 0
        for proc in self.psutil.process_iter(["pid", "name", "cpu_percent"]):
            pass  # first cpu_percent() call per process always returns 0.0

    def _read_cpu_percent(self) -> float:
        """/proc/stat on Linux, psutil elsewhere — same as the emulator."""
        try:
            with open("/proc/stat", "r") as handle:
                line = handle.readline()
            parts = line.split()
            times = tuple(int(x) for x in parts[1:9])
            if self._prev_cpu_times is None:
                self._prev_cpu_times = times
                return 0.0
            prev = self._prev_cpu_times
            self._prev_cpu_times = times
            deltas = tuple(t - p for t, p in zip(times, prev))
            idle = deltas[3] + deltas[4]          # idle + iowait
            total = sum(deltas)
            if total == 0:
                return 0.0
            return round((1.0 - idle / total) * 100, 1)
        except FileNotFoundError:
            return self.psutil.cpu_percent(interval=None)

    def _process_stats(self, time_delta: float) -> List[Dict[str, Any]]:
        """Per-process rows for names matching the configured patterns.

        Protected / anti-tamper agents deny io_counters(); that is caught and
        the rate stays 0.0, exactly as the emulator does.  On Windows this is
        also true of PPL-protected EDR processes — see README, 'Known gap'.
        """
        results: List[Dict[str, Any]] = []
        if not self.compiled:
            return results
        psutil = self.psutil
        seen_pids = set()
        for proc in psutil.process_iter(
            ["pid", "name", "cpu_percent", "memory_percent", "memory_info"]
        ):
            try:
                pname = proc.info["name"] or ""
                for pattern in self.compiled:
                    if not pattern.search(pname):
                        continue
                    mem_info = proc.info.get("memory_info")
                    rss_mb = (mem_info.rss / (1024 * 1024)) if mem_info else 0.0
                    pid = proc.info["pid"]
                    seen_pids.add(pid)

                    dr_rate = dw_rate = 0.0
                    try:
                        io = proc.io_counters()
                        read_b, write_b = io.read_bytes, io.write_bytes
                        prev = self._prev_proc_io.get(pid)
                        if prev is not None and time_delta > 0:
                            dr_rate = max(0.0, (read_b - prev[0]) / time_delta / (1024 * 1024))
                            dw_rate = max(0.0, (write_b - prev[1]) / time_delta / (1024 * 1024))
                        self._prev_proc_io[pid] = (read_b, write_b)
                    except (psutil.AccessDenied, psutil.NoSuchProcess, AttributeError, OSError):
                        pass

                    results.append({
                        "name": pname,
                        "pid": pid,
                        "cpu_percent": round(proc.info.get("cpu_percent", 0.0) or 0.0, 2),
                        "memory_percent": round(proc.info.get("memory_percent", 0.0) or 0.0, 2),
                        "memory_rss_mb": round(rss_mb, 2),
                        "disk_read_rate_mbps": round(dr_rate, 3),
                        "disk_write_rate_mbps": round(dw_rate, 3),
                    })
                    break                       # one match per process is enough
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        for pid in list(self._prev_proc_io):    # prune dead pids
            if pid not in seen_pids:
                del self._prev_proc_io[pid]
        return results

    def sample(self) -> Optional[Dict[str, Any]]:
        psutil = self.psutil
        try:
            current_time = time.time()
            elapsed_sec = current_time - (self._start_time or current_time)
            time_delta = current_time - (self._last_sample_time or current_time)
            if time_delta <= 0:
                time_delta = 1.0

            cpu_percent = self._read_cpu_percent()
            memory = psutil.virtual_memory()
            disk_io = psutil.disk_io_counters()
            net_io = psutil.net_io_counters()

            disk_read = disk_io.read_bytes if disk_io else 0
            disk_write = disk_io.write_bytes if disk_io else 0
            net_sent = net_io.bytes_sent if net_io else 0
            net_recv = net_io.bytes_recv if net_io else 0

            disk_read_rate = (disk_read - self._last_disk_read) / time_delta / (1024 * 1024)
            disk_write_rate = (disk_write - self._last_disk_write) / time_delta / (1024 * 1024)
            net_sent_rate = (net_sent - self._last_net_sent) / time_delta / (1024 * 1024)
            net_recv_rate = (net_recv - self._last_net_recv) / time_delta / (1024 * 1024)

            self._last_disk_read = disk_read
            self._last_disk_write = disk_write
            self._last_net_sent = net_sent
            self._last_net_recv = net_recv
            self._last_sample_time = current_time

            return {
                "timestamp": utc_now_iso(),
                "elapsed_sec": round(elapsed_sec, 2),
                "cpu_percent": round(cpu_percent, 2),
                "memory_percent": round(memory.percent, 2),
                "memory_used_mb": round(memory.used / (1024 * 1024), 2),
                "memory_available_mb": round(memory.available / (1024 * 1024), 2),
                "disk_read_bytes": disk_read,
                "disk_write_bytes": disk_write,
                "disk_read_rate_mbps": round(max(0, disk_read_rate), 3),
                "disk_write_rate_mbps": round(max(0, disk_write_rate), 3),
                "network_sent_bytes": net_sent,
                "network_recv_bytes": net_recv,
                "network_sent_rate_mbps": round(max(0, net_sent_rate), 3),
                "network_recv_rate_mbps": round(max(0, net_recv_rate), 3),
                "process_stats": self._process_stats(time_delta),
            }
        except Exception as exc:                                # noqa: BLE001
            print(f"[warn] error collecting sample: {exc}", file=sys.stderr)
            return None


# ---------------------------------------------------------------------------
# summary — mirrors StatsCollector._calculate_summary
# ---------------------------------------------------------------------------
SUMMARY_METRICS = [
    "cpu_percent", "memory_percent",
    "disk_read_rate_mbps", "disk_write_rate_mbps",
    "network_sent_rate_mbps", "network_recv_rate_mbps",
]


def _stat_block(values: List[float]) -> Dict[str, float]:
    ordered = sorted(values)
    return {
        "avg": round(statistics.mean(values), 2),
        "min": round(min(values), 2),
        "max": round(max(values), 2),
        "p50": round(percentile(ordered, 50), 2),
        "p90": round(percentile(ordered, 90), 2),
        "p95": round(percentile(ordered, 95), 2),
        "p99": round(percentile(ordered, 99), 2),
    }


def calculate_summary(samples: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not samples:
        return {}
    summary: Dict[str, Any] = {}
    for metric in SUMMARY_METRICS:
        values = [s[metric] for s in samples if metric in s]
        if values:
            summary[metric] = _stat_block(values)

    proc_data: Dict[str, Dict[str, List[float]]] = {}
    for sample in samples:
        for proc in sample.get("process_stats", []):
            bucket = proc_data.setdefault(proc["name"], {"cpu": [], "mem": [], "rss": []})
            bucket["cpu"].append(proc["cpu_percent"])
            bucket["mem"].append(proc["memory_percent"])
            bucket["rss"].append(proc["memory_rss_mb"])

    if proc_data:
        summary["process_stats"] = {
            pname: {mkey: _stat_block(vals) for mkey, vals in metrics.items() if vals}
            for pname, metrics in proc_data.items()
        }
    return summary


# ---------------------------------------------------------------------------
# run directory
# ---------------------------------------------------------------------------
def read_samples(run_dir: Path) -> List[Dict[str, Any]]:
    """Read samples.jsonl, tolerating a truncated final line after a hard kill."""
    path = run_dir / "samples.jsonl"
    samples: List[Dict[str, Any]] = []
    if not lp(path).exists():
        return samples
    with open(fs(path), "r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                samples.append(json.loads(line))
            except json.JSONDecodeError:
                print(f"[warn] dropping truncated sample at line {lineno} "
                      f"(expected after a hard kill)", file=sys.stderr)
    return samples


def assemble_stats(run_dir: Path) -> Path:
    """Build stats.json from the manifest + samples.jsonl. Idempotent."""
    manifest_path = run_dir / "_run_manifest.json"
    manifest = json.loads(Path(fs(manifest_path)).read_text(encoding="utf-8"))
    samples = read_samples(run_dir)
    if not samples:
        raise SystemExit(f"no samples in {run_dir} - nothing to assemble")

    started_at = manifest.get("started_at")
    ended_at = manifest.get("ended_at") or samples[-1]["timestamp"]
    duration = samples[-1]["elapsed_sec"] if samples else 0.0

    # The emulator sleeps the FULL interval after each sample, so the real
    # period is interval + collection cost. On a laptop with many processes
    # that cost is ~1.5s, so a configured 5s yields ~6.5s in practice. We keep
    # the emulator's semantics deliberately and record what actually happened,
    # rather than silently claiming the configured value.
    observed = None
    if len(samples) > 1:
        span = samples[-1]["elapsed_sec"] - samples[0]["elapsed_sec"]
        observed = round(span / (len(samples) - 1), 2)

    data = {
        "metadata": {
            "test_id": manifest["run_id"],
            "test_run_id": manifest["run_id"],
            "scenario_id": manifest.get("test_case") or "",
            "mode": "normal",
            "started_at": started_at,
            "ended_at": ended_at,
            "duration_sec": round(duration, 2),
            "collect_interval_sec": manifest.get("interval_sec", 5.0),
            "total_samples": len(samples),
        },
        "samples": samples,
        "summary": calculate_summary(samples),
    }
    host = sanitize(manifest.get("host") or "unknown")
    out = run_dir / host / "stats" / "stats.json"
    Path(fs(out.parent)).mkdir(parents=True, exist_ok=True)
    Path(fs(out)).write_text(json.dumps(data, indent=2), encoding="utf-8")

    manifest["ended_at"] = ended_at
    manifest["duration_sec"] = round(duration, 2)
    manifest["total_samples"] = len(samples)
    manifest["observed_interval_sec"] = observed
    Path(fs(manifest_path)).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# start
# ---------------------------------------------------------------------------
def cmd_start(args: argparse.Namespace) -> int:
    config = load_config_file(Path(args.config))
    base_dir = Path(config.get("base_dir") or "./collected").expanduser()
    interval = float(config.get("interval_sec", 5))
    patterns: List[str] = list(config.get("processes") or [])

    agents_file = config.get("agents_file")
    agents_cfg: List[Dict[str, Any]] = []
    if agents_file:
        agents_path = Path(agents_file)
        if not agents_path.is_absolute():
            agents_path = Path(args.config).parent / agents_path
        agents_cfg = list(load_config_file(agents_path).get("agents") or [])

    hostname = socket.gethostname()
    test_case = args.test_case or config.get("test_case") or "unknown"

    print(f"probing {len(agents_cfg)} agent version command(s)...")
    agent_results, main_agent = probe_agents(agents_cfg)
    for res in agent_results:
        if res["version"]:
            print(f"  {res['name']}: {res['version']}")
        else:
            print(f"  {res['name']}: FAILED - {res['error']}", file=sys.stderr)

    is_base = bool(args.base)
    if is_base:
        agent_label, version_label = "none", "baseline"
    else:
        agent_label = (main_agent or {}).get("name") or "unknown"
        version_label = (main_agent or {}).get("version") or "unknown"
        if version_label == "unknown":
            print("[warn] main agent version could not be determined; "
                  "recorded as 'unknown'.  Use --base if this is a clean run.",
                  file=sys.stderr)
        if not config.get("base_id"):
            print("[warn] this is a CHILD run but config has no 'base_id'. "
                  "Collection will proceed, but upload will refuse until you "
                  "set it to the baseline run's run_id.", file=sys.stderr)

    started = datetime.now(timezone.utc)
    run_id = (f"{sanitize(hostname)}_{sanitize(test_case)}_c{args.cycle}"
              f"_{started.strftime('%Y%m%dT%H%M%SZ')}")
    run_dir = base_dir / run_id
    host_dir = run_dir / sanitize(hostname)
    Path(fs(host_dir / "stats")).mkdir(parents=True, exist_ok=True)
    Path(fs(host_dir / "transactions")).mkdir(parents=True, exist_ok=True)

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "source": "standalone_collector",
        "lab": config.get("lab") or "euc",
        "test_case": test_case,
        "run_kind": "base" if is_base else "child",
        "baseline_run_id": args.run_id if is_base else None,
        "base_id": config.get("base_id"),
        "host": hostname,
        "cycle": args.cycle,
        "interval_sec": interval,
        "processes": patterns,
        "main_agent_name": agent_label,
        "main_agent_version": version_label,
        "main_agent_version_source": "version_cmd (self-probed, not install-stamped)",
        "agents": agent_results,
        "platform": {"system": sys.platform, "python": sys.version.split()[0]},
        "started_at": utc_now_iso(),
        "started_epoch": started.timestamp(),
        "ended_at": None,
        "note": args.note,
    }
    Path(fs(run_dir / "_run_manifest.json")).write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    print(f"\nrun_id : {run_id}")
    print(f"dir    : {run_dir}")
    print(f"agent  : {agent_label} {version_label}")
    print(f"cycle  : {args.cycle}   interval: {interval}s")
    print(f"watching {len(patterns)} process pattern(s)")
    print("\ncollecting - run ONE Procyon loop now, then Ctrl-C to stop.\n")

    stop = {"flag": False}

    def handle_signal(signum, _frame):                          # noqa: ANN001
        stop["flag"] = True
        print(f"\nsignal {signum} received - finishing current sample...")

    signal.signal(signal.SIGINT, handle_signal)
    for extra in ("SIGTERM", "SIGBREAK"):        # SIGBREAK: Windows Ctrl-Break
        if hasattr(signal, extra):
            signal.signal(getattr(signal, extra), handle_signal)

    sampler = Sampler(patterns)
    sampler.start()
    count = 0
    jsonl = run_dir / "samples.jsonl"
    try:
        with open(fs(jsonl), "a", encoding="utf-8") as handle:
            while not stop["flag"]:
                sample = sampler.sample()
                if sample:
                    handle.write(json.dumps(sample) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())     # survive a hard kill
                    count += 1
                    if count % 12 == 0:
                        print(f"  {count} samples  "
                              f"(cpu {sample['cpu_percent']}%  mem {sample['memory_percent']}%)")
                slept = 0.0
                while slept < interval and not stop["flag"]:
                    time.sleep(min(0.5, interval - slept))
                    slept += 0.5
    except KeyboardInterrupt:
        pass

    manifest["ended_at"] = utc_now_iso()
    Path(fs(run_dir / "_run_manifest.json")).write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    if count == 0:
        print("\nno samples collected - nothing written.", file=sys.stderr)
        return 1

    out = assemble_stats(run_dir)
    final = json.loads(Path(fs(run_dir / "_run_manifest.json")).read_text(encoding="utf-8"))
    observed = final.get("observed_interval_sec")
    print(f"\n{count} samples -> {out}")
    if observed and observed > interval * 1.25:
        print(f"[note] configured interval {interval}s, observed {observed}s "
              f"(sampling this many processes costs real time)")
    print(f"\nnext:  python {Path(sys.argv[0]).name} upload --run \"{run_dir}\"")
    return 0


# ---------------------------------------------------------------------------
# procyon pickup
# ---------------------------------------------------------------------------
def find_procyon_csvs(config: Dict[str, Any], manifest: Dict[str, Any]) -> List[Path]:
    """Locate the Procyon CSV(s) belonging to this collection window.

    Matched on (a) mtime inside [started, ended + grace] and (b) hostname in the
    Procyon filename when the filename parses.  Both are advisory: anything in
    the configured directory within the window is taken, because Procyon's
    hostname formatting is not guaranteed to equal socket.gethostname().
    """
    paths: List[Path] = []
    raw = config.get("procyon_paths") or config.get("procyon_dir")
    if not raw:
        return paths
    entries = raw if isinstance(raw, list) else [raw]

    started = manifest.get("started_epoch") or 0
    grace = float(config.get("procyon_grace_sec", 900))
    ended_iso = manifest.get("ended_at")
    ended = time.time()
    if ended_iso:
        try:
            ended = datetime.strptime(ended_iso, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
                tzinfo=timezone.utc).timestamp()
        except ValueError:
            pass

    for entry in entries:
        path = Path(entry).expanduser()
        if lp(path).is_file():
            paths.append(path)
            continue
        if not lp(path).is_dir():
            print(f"[warn] procyon path not found: {path}", file=sys.stderr)
            continue
        for candidate in sorted(lp(path).glob("*.csv")):
            mtime = candidate.stat().st_mtime
            if started - 60 <= mtime <= ended + grace:
                paths.append(candidate)
    return paths


def describe_procyon(path: Path) -> Dict[str, Any]:
    """Filename metadata + a light content peek. Never fatal."""
    info: Dict[str, Any] = {"file": path.name, "bytes": lp(path).stat().st_size}
    match = PROCYON_FILENAME_RE.match(path.name)
    if match:
        info.update({
            "test_case": match.group("test_case"),
            "host": match.group("host"),
            "run_timestamp": match.group("ts"),
            "loop_number": int(match.group("loop")),
        })
    try:
        with open(fs(path), "r", newline="", encoding="utf-8-sig") as handle:
            rows = list(csv.reader(handle))
        info["rows"] = len(rows)
        if rows:
            info["columns"] = len(rows[0])
    except Exception as exc:                                    # noqa: BLE001
        info["parse_error"] = f"{type(exc).__name__}: {exc}"
    return info


# ---------------------------------------------------------------------------
# upload
# ---------------------------------------------------------------------------
def bucket_paths(manifest: Dict[str, Any], prefix: str) -> Dict[str, str]:
    """Object-path prefix for this run.

    Common structure, identical in both labs -- see README:

        <prefix>/<lab>/<template>/baseline/<baseline_run_id>/<host>/{stats,transactions}/
        <prefix>/<lab>/<template>/<agent>/<version>/<host>/{stats,transactions}/

    `<lab>` is 'euc' (this tool) or 'server' (orchestrator export).  Host sits
    ABOVE stats/transactions to match how the orchestrator already writes
    results on disk: results/<run>/server_<id>/{stats,jtl}/.

    Deliberately NO date level under <version>: an agent version is one
    dataset, so re-testing it must land on the same object paths and overwrite.
    A date level would make a re-test on a later day a sibling instead of a
    replacement, and honouring overwrite would then require delete rights.
    The date is recorded in _run_manifest.json, and retention can rank versions
    by object update time, which list_blobs returns for free.
    """
    lab = sanitize(manifest.get("lab") or "euc")
    template = sanitize(manifest.get("test_case") or "unknown")
    host = sanitize(manifest.get("host") or "unknown")
    root = f"{prefix.strip('/')}/{lab}/{template}"

    if manifest.get("run_kind") == "base":
        # Baseline is identified by a short run id the operator chooses (like a
        # test-case number), NOT by the long local run_id.  Agent runs then name
        # that number as their base_id.
        run_root = f"{root}/baseline/{sanitize(manifest.get('baseline_run_id') or 1)}"
    else:
        # A child must name the baseline it compares against.  Silently
        # self-referencing would file it under a baseline that does not exist,
        # where nothing would ever find it.
        if not manifest.get("base_id"):
            raise SystemExit(
                "this is an AGENT run but config has no 'base_id'.\n"
                "Set base_id to the run id of the baseline it compares against "
                "(the one collected with --base), then re-run upload.\n"
                "If this WAS the baseline, re-collect it with --base."
            )
        agent = sanitize(manifest.get("main_agent_name") or "unknown")
        version = sanitize(manifest.get("main_agent_version") or "unknown")
        if version == "unknown":
            raise SystemExit(
                "main agent version is 'unknown' -- refusing to upload.\n"
                "Version is the identity of an agent dataset here; filing it "
                "under 'unknown' would collide with every other failed probe.\n"
                "Fix the version_cmd in the agents file and re-run 'versions'."
            )
        run_root = f"{root}/{agent}/{version}"

    return {
        "run_root": f"{run_root}/{host}",
        "stats": f"{run_root}/{host}/stats",
        "transactions": f"{run_root}/{host}/transactions",
    }


def cmd_upload(args: argparse.Namespace) -> int:
    config = load_config_file(Path(args.config))
    run_dir = Path(args.run).expanduser()
    manifest_path = run_dir / "_run_manifest.json"
    if not lp(manifest_path).exists():
        raise SystemExit(f"not a collector run dir (no _run_manifest.json): {run_dir}")
    manifest = json.loads(Path(fs(manifest_path)).read_text(encoding="utf-8"))

    host_dir = run_dir / sanitize(manifest.get("host") or "unknown")
    stats_json = host_dir / "stats" / "stats.json"
    if not lp(stats_json).exists():
        print("stats.json missing - assembling from samples.jsonl "
              "(expected after a hard kill)")
        stats_json = assemble_stats(run_dir)
        manifest = json.loads(Path(fs(manifest_path)).read_text(encoding="utf-8"))

    # Pull the Procyon CSV(s) into the run dir so the upload is self-contained.
    tx_dir = host_dir / "transactions"
    Path(fs(tx_dir)).mkdir(parents=True, exist_ok=True)
    found = find_procyon_csvs(config, manifest)
    for src in found:
        dest = tx_dir / src.name
        if not lp(dest).exists():
            shutil.copy2(fs(src), fs(dest))
    tx_files = sorted(lp(tx_dir).glob("*.csv"))
    manifest["procyon_files"] = [describe_procyon(p) for p in tx_files]
    Path(fs(manifest_path)).write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    if not tx_files:
        print("[warn] no Procyon CSV found for this window - uploading stats only.",
              file=sys.stderr)

    gcp = config.get("gcp") or {}
    bucket_name = args.bucket or gcp.get("bucket")
    if not bucket_name:
        raise SystemExit("no bucket configured (config.gcp.bucket or --bucket)")
    prefix = args.prefix or gcp.get("prefix") or "raw/v1"
    paths = bucket_paths(manifest, prefix)

    plan: List[Tuple[Path, str]] = [
        (manifest_path, f"{paths['run_root']}/_run_manifest.json"),
        (stats_json, f"{paths['stats']}/stats.json"),
    ]
    plan += [(p, f"{paths['transactions']}/{p.name}") for p in tx_files]

    print(f"\nbucket : gs://{bucket_name}")
    print(f"run    : {manifest['run_id']}  ({manifest.get('run_kind')})")
    print(f"agent  : {manifest.get('main_agent_name')} {manifest.get('main_agent_version')}\n")
    for local, remote in plan:
        print(f"  {lp(local).stat().st_size:>10,} B  ->  {remote}")

    if not args.execute:
        print("\nDRY RUN - nothing uploaded.  Re-run with --execute.")
        return 0

    try:
        from google.cloud import storage                        # type: ignore
        from google.oauth2 import service_account               # type: ignore
    except ImportError:
        raise SystemExit(
            "google-cloud-storage is not installed.\n"
            "  pip install --user google-cloud-storage"
        )

    key_file = gcp.get("key_file")
    if key_file:
        key_path = Path(key_file)
        if not key_path.is_absolute():
            key_path = Path(args.config).parent / key_path
        if not lp(key_path).exists():
            raise SystemExit(f"gcp.key_file not found: {key_path}")
        creds = service_account.Credentials.from_service_account_file(str(key_path))
        client = storage.Client(project=gcp.get("project_id"), credentials=creds)
    else:
        client = storage.Client(project=gcp.get("project_id"))   # ADC

    bucket = client.bucket(bucket_name)

    # An agent version is one dataset: re-testing it REPLACES what is there.
    # A baseline run id is not -- overwriting one silently would invalidate
    # every agent run that already compares against it, so it must be explicit.
    existing = list(client.list_blobs(bucket_name, prefix=paths["run_root"] + "/",
                                      max_results=1))
    if existing:
        if manifest.get("run_kind") == "base" and not args.force:
            raise SystemExit(
                f"baseline run id {manifest.get('baseline_run_id')} already exists "
                f"at {paths['run_root']}/\n"
                f"Agent runs may already compare against it. Re-collect with a "
                f"different --run-id, or pass --force to overwrite deliberately."
            )
        print(f"[note] replacing existing data at {paths['run_root']}/")

    for local, remote in plan:
        blob = bucket.blob(remote)
        # No per-object skip: an agent version is one dataset, so re-testing it
        # must REPLACE what is there. The baseline guard above is what protects
        # the case where overwriting would invalidate other people's data.
        # Stored verbatim, NOT gzipped: the corpus is small, and gzip
        # costs console preview / gsutil cat / any dumb reader while
        # buying nothing for BigQuery (gzip is not splittable, and
        # stats.json is a single nested document BigQuery cannot load
        # either way -- that needs a curated Parquet zone).
        blob.upload_from_filename(fs(local))
        print(f"  uploaded: {remote}")

    bucket.blob(f"{paths['run_root']}/_UPLOAD_COMPLETE").upload_from_string(
        utc_now_iso(), content_type="text/plain")
    print("\ndone.")
    return 0


# ---------------------------------------------------------------------------
# versions (probe only)
# ---------------------------------------------------------------------------
def cmd_versions(args: argparse.Namespace) -> int:
    config = load_config_file(Path(args.config))
    agents_file = config.get("agents_file")
    if not agents_file:
        raise SystemExit("config has no agents_file")
    agents_path = Path(agents_file)
    if not agents_path.is_absolute():
        agents_path = Path(args.config).parent / agents_path
    agents_cfg = list(load_config_file(agents_path).get("agents") or [])

    results, main = probe_agents(agents_cfg)
    for res in results:
        marker = "*" if res["main"] else " "
        if res["version"]:
            print(f"{marker} {res['name']:<24} {res['version']}")
        else:
            print(f"{marker} {res['name']:<24} FAILED: {res['error']}")
            if res["stderr"]:
                print(f"    stderr: {res['stderr'][:200]}")
    if main:
        print(f"\nmain agent: {main['name']} = {main['version'] or 'UNKNOWN'}")
    return 0


# ---------------------------------------------------------------------------
def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Standalone stats collector (emulator-compatible stats.json).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", default="config.json", help="config file (.json or .yaml)")
    sub = parser.add_subparsers(dest="command", required=True)

    start = sub.add_parser("start", help="collect until killed (one cycle)")
    start.add_argument("--cycle", type=int, required=True, help="cycle / Procyon loop number")
    start.add_argument("--test-case", help="override config test_case")
    start.add_argument("--base", action="store_true",
                       help="this is the clean baseline run (no agent)")
    start.add_argument("--run-id", type=int, default=1,
                       help="baseline run id (with --base); like a test-case "
                            "number. Agent runs reference it as base_id. Default 1")
    start.add_argument("--note", help="free-text note stored in the manifest")
    start.set_defaults(func=cmd_start)

    upload = sub.add_parser("upload", help="push a finished run to GCS")
    upload.add_argument("--run", required=True, help="run directory created by start")
    upload.add_argument("--bucket", help="override config gcp.bucket")
    upload.add_argument("--prefix", help="override config gcp.prefix")
    upload.add_argument("--execute", action="store_true", help="actually upload (default: dry run)")
    upload.add_argument("--force", action="store_true", help="overwrite existing objects")
    upload.set_defaults(func=cmd_upload)

    versions = sub.add_parser("versions", help="probe agent versions and exit")
    versions.set_defaults(func=cmd_versions)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
