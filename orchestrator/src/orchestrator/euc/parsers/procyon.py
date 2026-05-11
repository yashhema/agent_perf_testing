"""Procyon Office Productivity benchmark CSV parser."""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any

_FILENAME_RE = re.compile(
    r"^(?P<test_case>[^-]+)-(?P<host>[^-]+)-(?P<ts>\d{8}-\d{4})-loop-(?P<loop>\d+)\.csv$",
    re.IGNORECASE,
)

_OVERALL_KEYS = {
    "OfficeProductivityScore": "overall_score",
    "OfficeProductivityWordOverallScore": "word_score",
    "OfficeProductivityExcelOverallScore": "excel_score",
    "OfficeProductivityPowerpointOverallScore": "ppt_score",
    "OfficeProductivityOutlookOverallScore": "outlook_score",
}

_DROP_COLS = {"name", "description", "passIndex"}


def _maybe_float(v: str):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except ValueError:
        return v


def parse_procyon_csv(path: str | Path) -> dict[str, Any]:
    """Parse a Procyon-output CSV into one flat record.

    Collapses the multiple sparse rows (overall-scores row with passIndex=-1
    and per-task-timings row with passIndex=0) into one merged dict by taking
    the first non-empty value for each column.
    """
    path = Path(path)
    with path.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        rows = list(reader)

    if not rows:
        raise ValueError(f"Empty Procyon CSV: {path}")

    headers = rows[0]
    merged: dict[str, str] = {}
    for row in rows[1:]:
        if not any(cell.strip() for cell in row):
            continue
        for h, v in zip(headers, row):
            if h in _DROP_COLS:
                continue
            v = (v or "").strip()
            if v and h not in merged:
                merged[h] = v

    run_id = merged.pop("benchmarkRunId", None)

    overall: dict[str, Any] = {}
    per_task: dict[str, Any] = {}
    for k, v in merged.items():
        fv = _maybe_float(v)
        if k in _OVERALL_KEYS:
            overall[_OVERALL_KEYS[k]] = fv
        else:
            per_task[k] = fv

    meta = {}
    m = _FILENAME_RE.match(path.name)
    if m:
        meta = {
            "test_case": m.group("test_case"),
            "host": m.group("host"),
            "run_timestamp": m.group("ts"),
            "loop_number": int(m.group("loop")),
        }

    return {
        "meta": meta,
        "benchmark_run_id": run_id,
        "overall": overall,
        "per_task": per_task,
    }
