"""EUC upload storage helpers: paths, overwrite checks, parsing pipeline."""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import parsed_dir, raw_dir, upload_dir
from .parsers import parse_perfmon_csv, parse_procyon_csv
from .parsers.perfmon import write_cleaned_timeseries


def upload_exists(test_case: str, agent: str, version: str) -> bool:
    return upload_dir(test_case, agent, version).exists()


def existing_upload_info(test_case: str, agent: str, version: str) -> dict[str, Any] | None:
    summary_path = upload_dir(test_case, agent, version) / "summary.json"
    if not summary_path.exists():
        return None
    try:
        return json.loads(summary_path.read_text(encoding="utf-8"))
    except Exception:
        return {"error": "summary unreadable"}


def delete_upload_folder(test_case: str, agent: str, version: str) -> None:
    folder = upload_dir(test_case, agent, version)
    if folder.exists():
        shutil.rmtree(folder)


def save_and_parse_cycle(
    test_case: str, agent: str, version: str, cycle_number: int,
    procyon_bytes: bytes, procyon_filename: str,
    perfmon_bytes: bytes, perfmon_filename: str,
) -> dict[str, Any]:
    """Save raw files and produce parsed artifacts for one cycle. Returns parse summary."""
    r = raw_dir(test_case, agent, version)
    p = parsed_dir(test_case, agent, version)
    r.mkdir(parents=True, exist_ok=True)
    p.mkdir(parents=True, exist_ok=True)

    procyon_raw = r / f"procyon_cycle_{cycle_number}.csv"
    perfmon_raw = r / f"sysmetrics_cycle_{cycle_number}.csv"
    procyon_raw.write_bytes(procyon_bytes)
    perfmon_raw.write_bytes(perfmon_bytes)

    procyon = parse_procyon_csv(procyon_raw)
    perfmon = parse_perfmon_csv(perfmon_raw)

    (p / f"procyon_cycle_{cycle_number}.json").write_text(
        json.dumps(procyon, indent=2, default=str), encoding="utf-8",
    )
    # Strip the raw series before writing aggregated.json
    perfmon_for_db = {k: v for k, v in perfmon.items() if k != "system_series"}
    (p / f"stats_aggregated_cycle_{cycle_number}.json").write_text(
        json.dumps(perfmon_for_db, indent=2, default=str), encoding="utf-8",
    )
    write_cleaned_timeseries(perfmon, p / f"stats_cycle_{cycle_number}.csv")

    return {
        "cycle_number": cycle_number,
        "procyon_source_filename": procyon_filename,
        "perfmon_source_filename": perfmon_filename,
        "procyon": procyon,
        "perfmon_aggregated": perfmon_for_db,
    }


def write_summary(test_case: str, agent: str, version: str,
                  host: str, cycle_count: int, parsed_cycles: list[dict]) -> dict:
    folder = upload_dir(test_case, agent, version)
    summary = {
        "test_case": test_case,
        "agent": agent,
        "version": version,
        "host": host,
        "cycle_count": cycle_count,
        "uploaded_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "cycles": [
            {
                "cycle_number": c["cycle_number"],
                "procyon_run_id": c["procyon"].get("benchmark_run_id"),
                "overall_score": c["procyon"]["overall"].get("overall_score"),
                "server_name_from_stats": c["perfmon_aggregated"].get("server_name"),
                "sample_count": c["perfmon_aggregated"].get("sample_count"),
            }
            for c in parsed_cycles
        ],
    }
    (folder / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary
