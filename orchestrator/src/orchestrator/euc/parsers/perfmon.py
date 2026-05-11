"""Windows PerfMon (PDH-CSV) parser.

Splits counters into system metrics and per-process metrics. Process counters
with #N PID suffixes are aggregated by SUM across PIDs of the same image,
matching the project rule that one agent can spawn many processes.
"""

from __future__ import annotations

import csv
import re
import statistics
from pathlib import Path
from typing import Any

# \\HOST\Object(Instance)\Counter   OR   \\HOST\Object\Counter (no instance)
_COUNTER_RE = re.compile(r"^\\\\([^\\]+)\\(.+)$")
_OBJ_RE = re.compile(r"^([^()\\]+)(?:\(([^)]*)\))?\\(.+)$")
_PID_SUFFIX_RE = re.compile(r"#(\d+)$")

_SYSTEM_KEYS = {
    # canonical short-name : matcher fn(object, instance, counter)
    "cpu_total_pct":         lambda o, i, c: o == "Processor" and i == "_Total" and c == "% Processor Time",
    "mem_committed_pct":     lambda o, i, c: o == "Memory" and c == "% Committed Bytes In Use",
    "mem_committed_bytes":   lambda o, i, c: o == "Memory" and c == "Committed Bytes",
    "disk_bytes_per_sec":    lambda o, i, c: o == "PhysicalDisk" and i == "_Total" and c == "Disk Bytes/sec",
}

_PROCESS_COUNTERS = {
    "% Processor Time":   "cpu_pct",
    "Private Bytes":      "private_bytes",
    "IO Data Bytes/sec":  "io_data_bps",
    "IO Other Bytes/sec": "io_other_bps",
}


def _classify(path: str):
    """Return (kind, key_tuple) for a counter path or (None, None) to skip."""
    m = _COUNTER_RE.match(path)
    if not m:
        return None, None
    rest = m.group(2)
    m2 = _OBJ_RE.match(rest)
    if not m2:
        return None, None
    obj, inst, counter = m2.group(1), m2.group(2), m2.group(3)

    # System metric?
    for skey, matcher in _SYSTEM_KEYS.items():
        if matcher(obj, inst or "", counter):
            return "system", skey

    # NIC bytes total (variable instance name → keep instance in key)
    if obj == "Network Interface" and counter == "Bytes Total/sec":
        return "system", f"net_bytes_per_sec[{inst}]"

    # Per-process counter
    if obj == "Process" and counter in _PROCESS_COUNTERS:
        if not inst:
            return None, None
        m3 = _PID_SUFFIX_RE.search(inst)
        image = _PID_SUFFIX_RE.sub("", inst)
        pid_index = int(m3.group(1)) if m3 else 0
        return "process", (image, _PROCESS_COUNTERS[counter], pid_index)

    return None, None


def _to_float(s: str):
    if s is None:
        return None
    s = s.strip()
    if s == "":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _agg(series: list[float]) -> dict[str, float]:
    vals = [v for v in series if v is not None]
    if not vals:
        return {"mean": None, "p50": None, "p95": None, "max": None, "n": 0}
    vals_sorted = sorted(vals)
    def pct(p):
        if not vals_sorted:
            return None
        k = max(0, min(len(vals_sorted) - 1, int(round((p / 100.0) * (len(vals_sorted) - 1)))))
        return vals_sorted[k]
    return {
        "mean": statistics.fmean(vals),
        "p50": pct(50),
        "p95": pct(95),
        "max": max(vals),
        "n": len(vals),
    }


def parse_perfmon_csv(path: str | Path) -> dict[str, Any]:
    """Parse a PerfMon PDH-CSV file. Returns aggregated dict + cleaned time series."""
    path = Path(path)
    with path.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        rows = list(reader)

    if not rows or len(rows) < 2:
        raise ValueError(f"PerfMon CSV has no data rows: {path}")

    header = rows[0]
    # Classify each column (skip col 0 which is the timestamp)
    col_kinds = [None] * len(header)
    col_keys = [None] * len(header)
    server_name = None
    for i, h in enumerate(header[1:], start=1):
        m = _COUNTER_RE.match(h)
        if m and not server_name:
            server_name = m.group(1)
        kind, key = _classify(h)
        col_kinds[i] = kind
        col_keys[i] = key

    # Build time series. Track timestamps as seconds-from-start (col 0 is "MM:SS.0").
    timestamps_raw: list[str] = []
    # system_series[key] = list[float|None]
    system_series: dict[str, list] = {}
    # process_series[(image, counter)] = list[dict[pid_index -> float|None]]
    process_series: dict[tuple, list[dict]] = {}

    for r_idx, row in enumerate(rows[1:]):
        if not any(cell.strip() for cell in row):
            continue
        ts = row[0] if row else ""
        timestamps_raw.append(ts)
        # Per-row aggregation of process PIDs (sum same-image values at this timestamp)
        pid_bucket: dict[tuple, dict[int, float]] = {}
        for i in range(1, min(len(row), len(header))):
            kind = col_kinds[i]
            if kind is None:
                continue
            v = _to_float(row[i])
            if kind == "system":
                system_series.setdefault(col_keys[i], []).append(v)
            elif kind == "process":
                image, counter_short, pid_index = col_keys[i]
                pid_bucket.setdefault((image, counter_short), {})[pid_index] = v

        # Reduce per-row process buckets to a single summed value, append
        for key, by_pid in pid_bucket.items():
            vals = [v for v in by_pid.values() if v is not None]
            summed = sum(vals) if vals else None
            process_series.setdefault(key, []).append(summed)

    # Aggregate
    system_agg = {k: _agg(v) for k, v in system_series.items()}
    agents: dict[str, dict[str, Any]] = {}
    for (image, counter_short), series in process_series.items():
        agents.setdefault(image, {})[counter_short] = _agg(series)

    # Sample count + duration (very rough — assumes 60s spacing as observed)
    sample_count = len(timestamps_raw)
    duration_seconds = max(0, sample_count - 1) * 60.0

    return {
        "server_name": server_name,
        "sample_count": sample_count,
        "duration_seconds": duration_seconds,
        "system": system_agg,
        "agents": agents,
        "system_series": {
            "timestamps_raw": timestamps_raw,
            **{k: v for k, v in system_series.items()},
        },
    }


def write_cleaned_timeseries(parsed: dict, out_csv: str | Path) -> None:
    """Write the cleaned system time-series as a small CSV for the run-view charts."""
    out_csv = Path(out_csv)
    series = parsed["system_series"]
    timestamps = series["timestamps_raw"]
    keys = [k for k in series.keys() if k != "timestamps_raw"]
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["timestamp"] + keys)
        for i, ts in enumerate(timestamps):
            row = [ts]
            for k in keys:
                v = series[k][i] if i < len(series[k]) else None
                row.append("" if v is None else v)
            w.writerow(row)
