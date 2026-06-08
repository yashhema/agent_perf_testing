#!/usr/bin/env python3
r"""Diagnose why no files were created in a target's monitored / output
directories during a (grouped) baseline test run.

Files land in the agent's monitored dirs (e.g. C:\CTE_Test_data\STD_Encryption)
ONLY when this whole chain holds:

    JMeter ops-sequence CSV has op_type=file rows  (the workload mix)
      -> each file row's output_folder_idx points at a configured folder
        -> target's output_folders is set (else emulator POST /file 400s)
          -> the load phase (Phase C) actually executed
            -> emulator file_builder.build() writes the file
              -> (CTE guardpoint then ENCRYPTS it in place — overhead measured)

CTE/encryption does NOT create files; it only transforms ones the emulator
writes. So empty dirs => the file-write workload never landed there. This
script checks every link and prints a classified verdict.

READ-ONLY: no DB writes, no revert, no target contact.

PATH NOTE: BaselineExecutionResultORM.stats_path/jtl_path are stored RELATIVE
to results_dir. Run from the orchestrator dir, or pass --results-dir:

    cd orchestrator && python ../setup/diagnose_no_files.py --run-id 31 --os-baseline-id 17
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter
from pathlib import Path
from typing import List, Optional

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine                                  # noqa: E402
from sqlalchemy.orm import Session                                    # noqa: E402

from orchestrator.config.settings import load_config                 # noqa: E402
from orchestrator.models.orm import (                                # noqa: E402
    AgentDetectionRuleORM,
    AgentORM,
    BaselineExecutionResultORM,
    BaselineTestRunLoadProfileORM,
    BaselineTestRunORM,
    BaselineTestRunTargetORM,
    LoadProfileORM,
    ScenarioORM,
    ServerORM,
    TestBatchChildRunORM,
    TestBatchORM,
)


# ---------------------------------------------------------------------------
# Pretty printing
# ---------------------------------------------------------------------------
def _section(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def _check(label: str, status: str, detail: str = "") -> None:
    tag = {"ok": "[ OK ]", "fail": "[FAIL]", "warn": "[WARN]",
           "info": "[INFO]"}.get(status, "[ -- ]")
    print(f"  {tag}  {label}")
    if detail:
        for line in str(detail).rstrip().splitlines():
            print(f"           {line}")


# Findings accumulate the likely root cause(s) for the closing verdict.
FINDINGS: List[str] = []


def _csv_list(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [p.strip() for p in value.split(",") if p.strip()]


# ---------------------------------------------------------------------------
# OS-matched monitored dirs for an agent (mirror of agent_set_config logic)
# ---------------------------------------------------------------------------
def _agent_monitored_dirs(session: Session, agent_id: int,
                          server: ServerORM) -> List[str]:
    import re
    os_str = ""
    if server is not None:
        vf = server.os_vendor_family or ""
        of = server.os_family.value if server.os_family else ""
        os_str = f"{vf} {of}".strip().lower()
    out: List[str] = []
    rules = (session.query(AgentDetectionRuleORM)
             .filter(AgentDetectionRuleORM.agent_id == agent_id).all())
    for rule in rules:
        rx = rule.os_regex or ""
        try:
            if rx and not re.search(rx, os_str, re.IGNORECASE):
                continue
        except re.error:
            pass
        if rule.monitored_directories:
            out.extend(rule.monitored_directories)
    # dedupe preserve order
    seen = set()
    return [d for d in out if not (d in seen or seen.add(d))]


# ---------------------------------------------------------------------------
# Section 1: run + batch + OS-baseline context
# ---------------------------------------------------------------------------
def analyze_context(session, run_id, os_baseline_id):
    _section(f"1. Context — child run #{run_id} + OS baseline #{os_baseline_id}")
    run = session.get(BaselineTestRunORM, run_id)
    if run is None:
        _check(f"baseline_test_run #{run_id} not found", "fail")
        return None, None
    state = run.state.value if hasattr(run.state, "value") else run.state
    _check(f"run #{run_id} name={run.name!r} type="
           f"{getattr(run.test_type, 'value', run.test_type)} state={state}", "ok")
    _check(f"scenario_id={run.scenario_id} parent_run_id={run.parent_run_id} "
           f"started={run.started_at} completed={run.completed_at}", "info")

    # Scenario template_type decides the op mix — and whether file ops exist AT
    # ALL. (All server templates share server-steady.jmx; the ops-sequence CSV,
    # generated per template_type, is what actually contains/omits file ops.)
    scen = session.get(ScenarioORM, run.scenario_id)
    if scen is not None:
        tt = str(getattr(scen.template_type, "value", scen.template_type))
        # Mixes from db-assets/generator/.../ops_sequence_generator.py
        FILE_MIX = {"server-steady": "10% file", "server-file-heavy": "30% file"}
        NO_FILE_MIX = {"server-normal": "40% cpu / 30% mem / 30% disk — NO file ops",
                       "db-load": "DB ops — NO file workload"}
        if tt in NO_FILE_MIX:
            _check(f"scenario #{scen.id} {scen.name!r} template_type={tt!r} "
                   f"({NO_FILE_MIX[tt]})", "fail",
                   "This template issues NO file operations, so the monitored / "
                   "output dirs are ALWAYS empty for it — regardless of "
                   "output_folders or CTE. To get file workload, use a "
                   "'server-steady' or 'server-file-heavy' scenario.")
            FINDINGS.append(f"scenario template_type={tt!r} emits NO file "
                            "operations — no files can ever be written")
        elif tt in FILE_MIX:
            _check(f"scenario #{scen.id} {scen.name!r} template_type={tt!r} "
                   f"({FILE_MIX[tt]}) — DOES issue file ops; expect files in "
                   "output_folders (confirm in §2/§5 JTL).", "ok")
        else:
            _check(f"scenario #{scen.id} {scen.name!r} template_type={tt!r} — "
                   "unknown file-op mix; inspect the ops generator.", "warn")

    # batch linkage
    child = (session.query(TestBatchChildRunORM)
             .filter(TestBatchChildRunORM.baseline_test_run_id == run_id).first())
    if child is not None:
        batch = session.get(TestBatchORM, child.batch_id)
        bstat = getattr(batch, "status", "?") if batch else "?"
        _check(f"grouped batch #{child.batch_id} status={bstat} "
               f"agent_set={child.agent_set_name!r} order={child.execution_order}", "info")
        if bstat == "running" and state == "completed":
            _check("batch still 'running' but child 'completed' — Phase C "
                   "state desync (separate bug; not why files are missing)", "warn")

    osb = session.get(BaselineTestRunORM, os_baseline_id)
    if osb is not None:
        ostate = osb.state.value if hasattr(osb.state, "value") else osb.state
        _check(f"OS baseline #{os_baseline_id} name={osb.name!r} state={ostate}", "info")
    return run, osb


# ---------------------------------------------------------------------------
# Section 2: did the load phase actually run?
# ---------------------------------------------------------------------------
def analyze_execution(session, run_id):
    _section("2. Did the load phase (Phase C) actually execute?")
    rows = (session.query(BaselineExecutionResultORM)
            .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id)
            .order_by(BaselineExecutionResultORM.server_id,
                      BaselineExecutionResultORM.load_profile_id,
                      BaselineExecutionResultORM.cycle).all())
    if not rows:
        _check("no baseline_execution_results rows for this run", "fail",
               "The load phase produced no execution records → JMeter likely "
               "never ran (or the run died before Phase C). With no load, no "
               "file operations are issued, so the monitored dirs stay empty.")
        FINDINGS.append("load phase produced no execution results (Phase C did "
                        "not run / did not complete)")
        return rows
    _check(f"{len(rows)} execution result row(s) found", "ok")
    for r in rows:
        _check(f"server={r.server_id} lp={r.load_profile_id} cycle={r.cycle} "
               f"status={r.status} reqs={r.jtl_total_requests} "
               f"errors={r.jtl_total_errors} success%={r.jtl_success_rate_pct}",
               "info")
        _check(f"    jtl_path={r.jtl_path}  stats_path={r.stats_path}", "info")
        if r.jtl_total_requests in (0, None):
            FINDINGS.append(f"execution row (srv={r.server_id} lp={r.load_profile_id} "
                            f"cyc={r.cycle}) recorded 0 JMeter requests")
    return rows


# ---------------------------------------------------------------------------
# Section 3: load profiles
# ---------------------------------------------------------------------------
def analyze_load_profiles(session, run_id):
    _section("3. Load profiles")
    links = (session.query(BaselineTestRunLoadProfileORM)
             .filter(BaselineTestRunLoadProfileORM.baseline_test_run_id == run_id).all())
    if not links:
        _check("no load profiles linked to this run", "fail")
        FINDINGS.append("run has no load profiles linked")
        return
    for lk in links:
        lp = session.get(LoadProfileORM, lk.load_profile_id)
        nm = lp.name if lp else "?"
        dur = lk.duration_sec if lk.duration_sec is not None else (lp.duration_sec if lp else "?")
        _check(f"lp #{lk.load_profile_id} {nm!r} duration={dur}s "
               f"ramp={lk.ramp_up_sec if lk.ramp_up_sec is not None else (lp.ramp_up_sec if lp else '?')}s",
               "ok")
        if nm and "steady" in nm.lower():
            _check("'steady' profile → the file-op share is whatever the steady "
                   "ops-sequence mix defines; if that mix has no file ops, dirs "
                   "stay empty (checked in §5).", "info")


# ---------------------------------------------------------------------------
# Section 4: targets + output_folders + monitored dirs
# ---------------------------------------------------------------------------
def analyze_targets(session, run_id):
    _section("4. Targets — output_folders + agent monitored directories")
    targets = (session.query(BaselineTestRunTargetORM)
               .filter(BaselineTestRunTargetORM.baseline_test_run_id == run_id).all())
    if not targets:
        _check("no targets for this run", "fail")
        FINDINGS.append("run has no targets")
        return targets
    for t in targets:
        srv = session.get(ServerORM, t.target_id)
        host = srv.hostname if srv else f"id={t.target_id}"
        _check(f"target {host} (id={t.target_id}) state="
               f"{getattr(t.state, 'value', t.state)}", "ok")

        folders = _csv_list(t.output_folders)
        if folders:
            _check(f"target.output_folders (RESOLVED, used by emulator): {folders}", "ok")
        else:
            _check("target.output_folders is EMPTY", "fail",
                   "The emulator is given no output_folders → POST /file returns "
                   "400 and NO file is written, regardless of the workload mix.")
            FINDINGS.append(f"target {host}: output_folders is empty "
                            "(emulator cannot write files)")

        # server-level fallback
        if srv is not None and srv.output_folders:
            _check(f"server.output_folders (fallback): {_csv_list(srv.output_folders)}", "info")

        # tested agent monitored dirs
        aid = t.tested_agent_id
        if aid is None:
            _check("target.tested_agent_id is NULL — cannot derive monitored dirs "
                   "from an agent", "warn")
        else:
            agent = session.get(AgentORM, aid)
            mdirs = _agent_monitored_dirs(session, aid, srv)
            _check(f"tested agent #{aid} "
                   f"({getattr(agent, 'name', '?')}) monitored_directories: "
                   f"{mdirs or '[]'}", "ok" if mdirs else "warn")
            if not mdirs:
                FINDINGS.append(f"target {host}: tested agent #{aid} has no "
                                "OS-matched monitored_directories")
            elif folders and set(mdirs) - set(folders):
                _check("monitored dirs NOT all present in output_folders — files "
                       "may write to folders the agent doesn't watch/encrypt", "warn",
                       f"in monitored but not output_folders: {sorted(set(mdirs) - set(folders))}")
    return targets


# ---------------------------------------------------------------------------
# Section 5: on-disk workload + results evidence
# ---------------------------------------------------------------------------
def _resolve_path(results_root: Path, raw: Optional[str]) -> Optional[Path]:
    """Resolve a DB-stored jtl/stats path, trying the common bases."""
    if not raw:
        return None
    raw = str(raw)
    for cand in (Path(raw), results_root / raw, results_root.parent / raw,
                 Path.cwd() / raw):
        if cand.exists():
            return cand
    return None


def analyze_workload_files(results_root: Path, run_id, exec_rows=None):
    _section(f"5. On-disk workload + results  (results_dir={results_root})")
    found_any_jtl = False

    # --- Preferred: follow the DB-stored jtl_path from each execution row ---
    seen_jtl = set()
    for r in (exec_rows or []):
        jp = _resolve_path(results_root, getattr(r, "jtl_path", None))
        if jp and jp not in seen_jtl:
            seen_jtl.add(jp)
            found_any_jtl = True
            _analyze_jtl(jp)
        elif getattr(r, "jtl_path", None):
            _check(f"jtl_path {r.jtl_path!r} (from DB) not found on this host",
                   "warn", "It may live on the loadgen (/opt/jmeter/runs/"
                   f"baseline_{run_id}/) or under a different results_dir.")

    # --- Fallback: scan the run dir for artifacts ---
    run_dir = results_root / str(run_id)
    if run_dir.exists():
        for ops in sorted(run_dir.rglob("*ops_sequence*.csv")):
            _analyze_ops_csv(ops)
        for jtl in sorted(run_dir.rglob("*.jtl")):
            if jtl not in seen_jtl:
                found_any_jtl = True
                _analyze_jtl(jtl)

    if not found_any_jtl:
        _check("no JTL results located on this host", "warn",
               "Could not confirm file-op execution from disk. Check the JTL on "
               f"the loadgen: /opt/jmeter/runs/baseline_{run_id}/results_*.jtl "
               "(grep ',file,' to count file samplers), or the emulator stats at "
               "the stats_path printed in §2. If file samplers ran with success, "
               "the files WERE written — then check the on-target path / CTE "
               "encryption-in-place / post-run revert wiping them.")
        FINDINGS.append("could not locate JTL/ops-CSV on this host to confirm "
                        "whether the workload included file operations (check the "
                        "loadgen JTL or the DB stats_path)")


def _analyze_ops_csv(path: Path) -> None:
    try:
        with path.open(newline="", encoding="utf-8", errors="replace") as fh:
            reader = csv.DictReader(fh)
            optypes = Counter()
            folder_idx = Counter()
            for row in reader:
                op = (row.get("op_type") or "").strip().lower()
                optypes[op] += 1
                if op == "file":
                    folder_idx[(row.get("output_folder_idx") or "").strip()] += 1
    except Exception as e:
        _check(f"ops csv {path.name}: parse error {e}", "warn")
        return
    total = sum(optypes.values())
    nfile = optypes.get("file", 0)
    if nfile == 0:
        _check(f"ops csv {path.name}: {total} ops, {nfile} FILE ops", "fail",
               f"mix={dict(optypes)} — this workload issues NO file operations, "
               "so nothing is ever written to the monitored dirs.")
        FINDINGS.append(f"ops-sequence {path.name} has 0 file operations "
                        "(workload mix is CPU/mem/disk only)")
    else:
        _check(f"ops csv {path.name}: {total} ops, {nfile} FILE ops "
               f"({100*nfile/total:.1f}%)", "ok",
               f"mix={dict(optypes)}; file output_folder_idx distribution={dict(folder_idx)}")
        if "" in folder_idx or None in folder_idx:
            _check("some file ops have a blank output_folder_idx (emulator falls "
                   "back to random/none — may not hit the monitored dirs)", "warn")


def _analyze_jtl(path: Path) -> None:
    try:
        with path.open(newline="", encoding="utf-8", errors="replace") as fh:
            reader = csv.DictReader(fh)
            if reader.fieldnames is None:
                _check(f"jtl {path.name}: empty", "warn")
                return
            label_key = next((k for k in reader.fieldnames if k.lower() == "label"), None)
            ok_key = next((k for k in reader.fieldnames if k.lower() == "success"), None)
            rc_key = next((k for k in reader.fieldnames if k.lower() in ("responsecode", "responsemessage")), None)
            total = 0
            file_total = 0
            file_ok = 0
            sample_err = []
            for row in reader:
                total += 1
                lbl = (row.get(label_key) or "").strip().lower() if label_key else ""
                if lbl == "file":
                    file_total += 1
                    success = (row.get(ok_key) or "").strip().lower() if ok_key else ""
                    if success == "true":
                        file_ok += 1
                    elif len(sample_err) < 3 and rc_key:
                        sample_err.append(row.get(rc_key) or "")
    except Exception as e:
        _check(f"jtl {path.name}: parse error {e}", "warn")
        return

    if total == 0:
        _check(f"jtl {path.name}: 0 samples", "warn")
        return
    if file_total == 0:
        _check(f"jtl {path.name}: {total} samples, 0 'file' samplers", "fail",
               "JMeter ran but issued no file operations → workload mix had no "
               "file ops (confirms §5 ops-csv).")
        FINDINGS.append(f"JTL {path.name}: no 'file' samplers were executed")
    elif file_ok == 0:
        _check(f"jtl {path.name}: {file_total} 'file' samplers, ALL FAILED", "fail",
               f"file ops ran but every one failed (sample codes: {sample_err}). "
               "Most likely the emulator rejected POST /file (e.g. output_folders "
               "missing/invalid → HTTP 400), so no file was written.")
        FINDINGS.append(f"JTL {path.name}: all {file_total} file ops failed "
                        "(emulator rejected writes — check output_folders)")
    else:
        _check(f"jtl {path.name}: {file_total} 'file' samplers, {file_ok} succeeded",
               "ok",
               "File ops succeeded server-side. If the dirs still look empty on "
               "the target, check: (a) you're looking at the right path, (b) CTE "
               "moved/encrypted the files in place, (c) post-run revert/cleanup "
               "wiped them.")


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------
def verdict():
    _section("VERDICT — most likely reason no files were created")
    if not FINDINGS:
        print("  No blocking cause detected from config + artifacts. If file ops "
              "succeeded in the JTL, the files were written — verify the on-target "
              "path / CTE encryption-in-place / post-run cleanup.")
        return
    seen = set()
    for f in FINDINGS:
        if f in seen:
            continue
        seen.add(f)
        print(f"  • {f}")
    print("\n  Fix the FIRST applicable item above, then re-run. Reminder: CTE "
          "encryption never creates files — the emulator does, under JMeter file "
          "ops landing in output_folders.")


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run-id", type=int, default=31,
                   help="child baseline_test_run id (the CTE test). Default 31.")
    p.add_argument("--os-baseline-id", type=int, default=17,
                   help="parent OS baseline_test_run id (context). Default 17.")
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--results-dir", default=None,
                   help="override results_dir (default: from config; relative "
                        "paths resolve from the current working dir)")
    args = p.parse_args()

    cfg = load_config(args.config)
    db_url = args.db_url or cfg.database.url
    results_root = Path(args.results_dir or getattr(cfg, "results_dir", "results"))
    print(f"# config:      {Path(args.config).resolve()}")
    print(f"# db url:      {db_url}")
    print(f"# results_dir: {results_root} (resolved: {results_root.resolve()})")
    print(f"# run-id={args.run_id}  os-baseline-id={args.os_baseline_id}")

    engine = create_engine(db_url)
    with Session(engine) as session:
        run, _osb = analyze_context(session, args.run_id, args.os_baseline_id)
        if run is None:
            return 1
        exec_rows = analyze_execution(session, args.run_id)
        analyze_load_profiles(session, args.run_id)
        analyze_targets(session, args.run_id)
        analyze_workload_files(results_root, args.run_id, exec_rows)
        verdict()
    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
