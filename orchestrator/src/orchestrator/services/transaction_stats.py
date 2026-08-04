"""Per-operation (per-JTL-label) transaction statistics.

The JMeter label IS the emulator operation type — the unified server-steady.jmx
names every sampler after its op (`work`, `file`, `disk`, `networkclient`,
`cpu_spike`, `suspicious`), so per-label latency is per-transaction-type latency.

Why this module exists: only some ops have a transaction time that an agent can
actually move.

    file          real write (+ optional zip). EDR scan-on-write and CTE
                  encrypt-on-write land here — THE probe.
    networkclient real HTTP round trip to the partner. Endpoint agents sit off
                  the network path, so this is the CONTROL.
    work, cpu, cpu_spike, disk, mem
                  wall-clock-deadline loops in the Java emulator — the handler
                  returns when the deadline expires, so latency is pinned to the
                  requested duration no matter what the agent does. LOAD, not signal.
    suspicious    real EDR-baiting work, then Thread.sleep(duration) masks it.

``services/jtl_parser.JtlParser`` already produces per-label avg/p90/p99, but not
p50/p95 and no time buckets, so this module reads the JTL once itself rather than
widening that parser (which feeds the comparison engine).

Consumers: api/timeseries.py (Transactions endpoint), the Transactions tab on the
results page, and setup/export_results.py (Transactions sheet).
"""
from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# Ops whose measured latency reflects real work and can therefore expose agent
# impact. Everything else is deadline- or sleep-pinned (see module docstring).
REAL_LATENCY_LABELS = ("file", "networkclient")

# Of those, the one that is actually a detector — networkclient is a control.
PROBE_LABEL = "file"


def _percentile(sorted_values: List[float], pct: float) -> float:
    """Nearest-rank percentile on an already-sorted list (matches JtlParser)."""
    if not sorted_values:
        return 0.0
    k = math.ceil((pct / 100.0) * len(sorted_values)) - 1
    k = max(0, min(k, len(sorted_values) - 1))
    return sorted_values[k]


def read_samples(jtl_path: str) -> Dict[str, List[Tuple[int, float, bool]]]:
    """Read a JTL into {label: [(timestamp_ms, elapsed_ms, success), ...]}.

    Returns {} when the file is missing or unreadable — a run whose JTL was
    pruned should degrade to "no data", never blow up a report.
    """
    if not jtl_path:
        return {}
    p = Path(jtl_path)
    if not p.exists():
        return {}

    samples: Dict[str, List[Tuple[int, float, bool]]] = {}
    try:
        with p.open("r", newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                try:
                    ts = int(row["timeStamp"])
                    elapsed = float(row["elapsed"])
                except (KeyError, TypeError, ValueError):
                    continue
                label = row.get("label") or "(unlabelled)"
                success = str(row.get("success", "")).strip().lower() == "true"
                samples.setdefault(label, []).append((ts, elapsed, success))
    except OSError:
        return {}
    return samples


def _stats_for(entries: List[Tuple[int, float, bool]]) -> Dict[str, float]:
    elapsed = sorted(e[1] for e in entries)
    count = len(elapsed)
    errors = sum(1 for e in entries if not e[2])
    duration_sec = 0.0
    if count > 1:
        duration_sec = (max(e[0] for e in entries) - min(e[0] for e in entries)) / 1000.0
    return {
        "count": count,
        "errors": errors,
        "error_rate_percent": round((errors / count) * 100, 2) if count else 0.0,
        "avg_ms": round(sum(elapsed) / count, 2) if count else 0.0,
        "p50_ms": round(_percentile(elapsed, 50), 2),
        "p90_ms": round(_percentile(elapsed, 90), 2),
        "p95_ms": round(_percentile(elapsed, 95), 2),
        "p99_ms": round(_percentile(elapsed, 99), 2),
        "max_ms": round(elapsed[-1], 2) if count else 0.0,
        "throughput_per_sec": round(count / duration_sec, 2) if duration_sec > 0 else 0.0,
    }


def label_stats(jtl_path: str) -> Dict[str, Dict[str, float]]:
    """Per-label latency summary for one JTL: {label: {count, avg_ms, p95_ms, ...}}."""
    return {label: _stats_for(entries)
            for label, entries in read_samples(jtl_path).items() if entries}


def pooled_label_stats(jtl_paths: List[str]) -> Dict[str, Dict[str, float]]:
    """Same as label_stats but pooling the raw samples of several JTLs.

    Cycles are pooled, not averaged — matching how services/comparison.py pools
    raw samples before computing effect sizes, so the table cannot disagree with
    the verdict.
    """
    pooled: Dict[str, List[Tuple[int, float, bool]]] = {}
    for path in jtl_paths:
        for label, entries in read_samples(path).items():
            pooled.setdefault(label, []).extend(entries)
    return {label: _stats_for(entries) for label, entries in pooled.items() if entries}


def label_timeseries(jtl_path: str, bucket_sec: int = 60) -> Dict[str, Dict[str, List[float]]]:
    """Per-label bucketed series: {label: {"t": [...], "p95_ms": [...], "count": [...]}}.

    ``t`` is seconds since the FIRST sample in the file, so a base run and a test
    run of the same duration overlay on one x-axis regardless of wall-clock time.
    """
    samples = read_samples(jtl_path)
    if not samples:
        return {}
    t0 = min(e[0] for entries in samples.values() for e in entries)

    series: Dict[str, Dict[str, List[float]]] = {}
    for label, entries in samples.items():
        buckets: Dict[int, List[float]] = {}
        for ts, elapsed, _ok in entries:
            idx = int((ts - t0) / 1000.0 // bucket_sec)
            buckets.setdefault(idx, []).append(elapsed)
        ordered = sorted(buckets)
        series[label] = {
            "t": [idx * bucket_sec for idx in ordered],
            "p95_ms": [round(_percentile(sorted(buckets[idx]), 95), 2) for idx in ordered],
            "count": [len(buckets[idx]) for idx in ordered],
        }
    return series


def compare_label_stats(
    base: Dict[str, Dict[str, float]],
    test: Dict[str, Dict[str, float]],
) -> List[Dict[str, object]]:
    """Join base and test per-label stats into rows with deltas.

    One row per label present on either side (missing side reported as None, not
    zero — "not measured" and "measured as zero" are different facts). Rows are
    ordered with the real-latency ops first, since they are the only ones whose
    delta means anything.
    """
    rows: List[Dict[str, object]] = []
    for label in sorted(set(base) | set(test)):
        b = base.get(label)
        t = test.get(label)
        row: Dict[str, object] = {
            "label": label,
            "real_latency": label in REAL_LATENCY_LABELS,
            "is_probe": label == PROBE_LABEL,
            "base": b,
            "test": t,
        }
        for metric in ("avg_ms", "p50_ms", "p95_ms", "p99_ms", "throughput_per_sec"):
            row[f"delta_pct_{metric}"] = _delta_pct(
                b.get(metric) if b else None, t.get(metric) if t else None,
            )
        row["delta_error_rate_pp"] = (
            round(t["error_rate_percent"] - b["error_rate_percent"], 2) if b and t else None
        )
        rows.append(row)

    rows.sort(key=lambda r: (not r["real_latency"], str(r["label"])))
    return rows


def _delta_pct(base_value: Optional[float], test_value: Optional[float]) -> Optional[float]:
    """Percent change test-vs-base, or None when either side is missing/zero."""
    if base_value is None or test_value is None or not base_value:
        return None
    return round((test_value - base_value) / base_value * 100.0, 2)
