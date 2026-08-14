#!/usr/bin/env python3
"""Is transaction data actually being COLLECTED for a run?  (read-only by default)

Answers one question end to end: for the run(s) you name, will the Transactions
tab / Excel "Transactions" sheet / the `stat_jtl_file_latency_impact` verdict
have real data — and if not, exactly which link in the chain is broken.

It checks, in the order the data actually flows:

  A. PREREQUISITES
     A1  the `server_steady_transactional` template exists in the DB enum
         (Postgres pg_enum / SQL Server CHECK constraint) and matches the code
     A2  the run's scenario template_type (and whether it emits file ops at all)
     A3  parent/base run present and using the SAME template (deltas are only
         meaningful base-vs-test on one template)
  B. TRANSACTION DATA (per server x load profile)
     B1  one execution row per (server, LP, cycle) with a non-NULL jtl_path
     B2  those JTL files exist on disk (resolved like the app resolves them)
     B3  the JTLs contain the real-latency labels (`file`, `networkclient`)
         with a non-zero sample count, and the op mix looks like the template
     B4  the BASE side resolves to JTLs too — using the very same
         services.base_stats.resolve_base_jtls_by_cycle the API uses, so this
         script and the Transactions tab can never disagree
     B5  a dry render of what GET /{run_id}/transactions would return
  C. SYSTEM / AGENT STATS (the other half of "all stats")
     C1  stats_path present + on disk, cpu_avg populated
     C2  per-target service_monitor_patterns non-empty (the COLLECTION gate)
     C3  tested_agent_id set, and the collection/attribution gates agree
  D. VERDICT WIRING
     D1  the tested agent has active analysis rules
     D2  it specifically has `stat_jtl_file_latency_impact` — agents created
         before that rule shipped do NOT have it, and without it the pooled
         response-time rule dilutes a real file-op regression into a PASS

WHAT --fix DOES (nothing is written without it):
  * adds the MISSING rule(s) only (`stat_jtl_file_latency_impact`, with the
    preset's threshold/severity) to agents that already have rules — it does
    NOT reapply the preset, so your tuned thresholds survive. Use
    `setup/fix_policy.py <ids> --force-rules` if you really want a full reset.
  * applies the whole preset to an agent that has ZERO rules.
  * with --recompute, re-runs the vs_baseline verdicts afterwards so the new
    rule is actually reflected in the report.
Everything else it can only diagnose (a missing JTL cannot be conjured, and the
DB enum migration is printed for you to run — it is DDL, not this tool's job).

Usage (from repo root, agent_perf_testing/):
    python setup/check_transaction_collection.py 41
    python setup/check_transaction_collection.py 41 42 --results-dir /data/project/orchestrator/results
    python setup/check_transaction_collection.py 41 --fix --recompute
    python setup/check_transaction_collection.py 41 --db-url sqlite:///local_test.db
Exit code 0 = every check passed, 1 = at least one FAIL, 2 = only WARNs.
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

TRANSACTIONAL_MEMBER = "server_steady_transactional"   # DB value (member NAME)
TRANSACTIONAL_VALUE = "server-steady-transactional"    # UI value
FILE_OP_TEMPLATES = {"server-steady", "server-steady-transactional",
                     "server-file-heavy"}
TX_RULE = "stat_jtl_file_latency_impact"

# Expected op mix (share of rows) per template, for the sanity comparison in B3.
EXPECTED_MIX = {
    "server-steady-transactional": {"work": 0.55, "file": 0.25, "networkclient": 0.10,
                                    "disk": 0.08, "cpu_spike": 0.01, "suspicious": 0.01},
    "server-steady": {"work": 0.68, "file": 0.10, "networkclient": 0.20,
                      "cpu_spike": 0.01, "suspicious": 0.01},
}

_results: List[Tuple[str, str, str]] = []   # (level, code, message)


def record(level: str, code: str, msg: str) -> None:
    _results.append((level, code, msg))
    print(f"  [{level:4}] {code:4} {msg}")


def ok(code, msg):
    record("OK", code, msg)


def warn(code, msg):
    record("WARN", code, msg)


def fail(code, msg):
    record("FAIL", code, msg)


def _load_sibling(name: str):
    """Load another setup/ script as a module so we can reuse its functions."""
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).with_name(name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Path resolution — same fallback chain as diagnose_transaction_latency.py, so
# a path that works there works here.
# ---------------------------------------------------------------------------
def make_resolver(results_dir: str):
    bases = [Path("."), Path(results_dir), REPO / "orchestrator",
             REPO / "orchestrator" / results_dir, REPO]

    def resolve(path) -> Optional[Path]:
        if not path:
            return None
        p = Path(path)
        if p.is_absolute():
            return p if p.exists() else None
        for b in bases:
            cand = b / path
            if cand.exists():
                return cand
        return None

    return resolve


def parse_jtl_labels(path: Path) -> Tuple[Dict[str, int], Dict[str, int], int]:
    """({label: samples}, {label: errors}, malformed_rows) for one JTL."""
    counts: Dict[str, int] = Counter()
    errs: Dict[str, int] = Counter()
    bad = 0
    with open(path, "r", newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if not header:
            return counts, errs, 0
        idx = {name: i for i, name in enumerate(header)}
        li, ei, si = idx.get("label"), idx.get("elapsed"), idx.get("success")
        if li is None or ei is None:
            return counts, errs, 0
        for row in reader:
            if len(row) <= max(li, ei):
                bad += 1
                continue
            label = row[li] or "(unlabelled)"
            try:
                float(row[ei])
            except ValueError:
                bad += 1
                continue
            counts[label] += 1
            if si is not None and si < len(row) and row[si].strip().lower() != "true":
                errs[label] += 1
    return counts, errs, bad


# ---------------------------------------------------------------------------
# A. Prerequisites
# ---------------------------------------------------------------------------
def check_db_enum(session, url: str) -> None:
    """A1 — does the DB know the transactional template value?"""
    from sqlalchemy import text
    dialect = url.split(":", 1)[0].split("+", 1)[0].lower()
    try:
        if dialect.startswith("postgres"):
            rows = session.execute(text(
                "SELECT enumlabel FROM pg_enum e JOIN pg_type t "
                "ON t.oid = e.enumtypid WHERE t.typname = 'templatetype'")).all()
            labels = {r[0] for r in rows}
            if not labels:
                warn("A1", "no 'templatetype' enum type found in this Postgres DB "
                           "(schema may predate it) — cannot verify.")
            elif TRANSACTIONAL_MEMBER in labels:
                ok("A1", f"DB enum templatetype contains '{TRANSACTIONAL_MEMBER}'.")
            else:
                fail("A1", f"DB enum templatetype is MISSING '{TRANSACTIONAL_MEMBER}' "
                           f"(has: {sorted(labels)}). Run, OUTSIDE a transaction:\n"
                           f"           ALTER TYPE templatetype ADD VALUE IF NOT EXISTS "
                           f"'{TRANSACTIONAL_MEMBER}';\n"
                           f"         then RESTART the orchestrator (enum read at import).")
        elif dialect.startswith("mssql"):
            rows = session.execute(text(
                "SELECT definition FROM sys.check_constraints cc "
                "JOIN sys.tables t ON t.object_id = cc.parent_object_id "
                "WHERE t.name = 'scenarios'")).all()
            blob = " ".join(r[0] or "" for r in rows)
            if not blob:
                warn("A1", "no CHECK constraint found on scenarios — cannot verify "
                           "(a NVARCHAR column without a constraint accepts anything).")
            elif TRANSACTIONAL_MEMBER in blob:
                ok("A1", f"scenarios CHECK constraint allows '{TRANSACTIONAL_MEMBER}'.")
            else:
                fail("A1", f"scenarios CHECK constraint does NOT allow "
                           f"'{TRANSACTIONAL_MEMBER}'. Run:\n"
                           f"           sqlcmd -S <server> -d <db> -i "
                           f"orchestrator/migrations/add_transactional_template.sql\n"
                           f"         then RESTART the orchestrator.")
        else:
            warn("A1", f"dialect '{dialect}' — no enum check implemented; skipped.")
    except Exception as exc:                      # diagnostics must never abort
        warn("A1", f"enum check could not run: {exc}")


def check_batch_linkage(session, run) -> List[int]:
    """A4 — is this run a grouped-test parent or child? Returns child run ids.

    A grouped test is a BATCH: the run you created is the OS parent, and the
    per-agent-set CHILD runs are separate baseline_test_runs. The agent, and
    therefore the whole policy verdict, lives on the children — checking only
    the parent tells you nothing about them.
    """
    try:
        from orchestrator.models.orm import TestBatchORM, TestBatchChildRunORM
    except ImportError:
        return []
    children: List[int] = []
    batches = (session.query(TestBatchORM)
               .filter(TestBatchORM.os_parent_test_id == run.id).all())
    for b in batches:
        rows = (session.query(TestBatchChildRunORM)
                .filter(TestBatchChildRunORM.batch_id == b.id)
                .order_by(TestBatchChildRunORM.execution_order).all())
        ids = [r.baseline_test_run_id for r in rows]
        children.extend(ids)
        if ids:
            ok("A4", f"run #{run.id} is the OS PARENT of batch #{b.id} "
                     f"'{b.name}' with {len(ids)} child run(s): {ids} "
                     f"({', '.join(r.agent_set_name for r in rows)}). The agent "
                     f"under test lives on those — check them: "
                     f"python setup/check_transaction_collection.py "
                     f"{' '.join(map(str, ids))}")
        else:
            warn("A4", f"run #{run.id} is the OS parent of batch #{b.id} but the "
                       f"batch has NO child runs recorded.")
    as_child = (session.query(TestBatchChildRunORM)
                .filter(TestBatchChildRunORM.baseline_test_run_id == run.id).first())
    if as_child:
        ok("A4", f"run #{run.id} is a CHILD of batch #{as_child.batch_id}, "
                 f"agent set '{as_child.agent_set_name}'.")
    if not batches and not as_child:
        ok("A4", f"run #{run.id} is a standalone run (not part of a test batch).")
    return sorted(set(children))


def check_scenario(run, label: str) -> Optional[str]:
    """A2 — template of this run; returns the template value."""
    scenario = run.scenario
    if scenario is None:
        fail("A2", f"{label}: run has no scenario — cannot determine template.")
        return None
    tt = getattr(scenario.template_type, "value", str(scenario.template_type))
    if tt == TRANSACTIONAL_VALUE:
        ok("A2", f"{label}: scenario #{scenario.id} '{scenario.name}' "
                 f"template={tt}.")
    elif tt in FILE_OP_TEMPLATES:
        warn("A2", f"{label}: template={tt} (not the transactional one). It DOES "
                   f"emit file ops, so transaction data still exists — just a "
                   f"smaller share of the load.")
    else:
        fail("A2", f"{label}: template={tt} emits ZERO file ops — there is no "
                   f"'file' transaction to measure, by design.")
    return tt


# ---------------------------------------------------------------------------
# B. Transaction data
# ---------------------------------------------------------------------------
def check_transactions(session, run, resolve, cfg_generated_dir: str,
                       template: Optional[str], strict_mix: bool) -> None:
    from orchestrator.models.orm import (
        BaselineExecutionResultORM, ServerORM, LoadProfileORM,
    )
    from orchestrator.services.base_stats import resolve_base_jtls_by_cycle
    from orchestrator.services.transaction_stats import (
        REAL_LATENCY_LABELS, pooled_label_stats, compare_label_stats,
    )

    exec_rows = (session.query(BaselineExecutionResultORM)
                 .filter(BaselineExecutionResultORM.baseline_test_run_id == run.id)
                 .order_by(BaselineExecutionResultORM.cycle).all())
    if not exec_rows:
        fail("B1", f"run #{run.id}: NO execution result rows at all — the run "
                   f"never produced results (state={getattr(run.state, 'value', run.state)}).")
        return

    srv = {s.id: s.hostname for s in session.query(ServerORM).all()}
    lpn = {lp.id: lp.name for lp in session.query(LoadProfileORM).all()}

    expected_cycles = run.cycle_count or 1
    lp_ids = sorted({lp.load_profile_id for lp in run.load_profiles}) or \
        sorted({e.load_profile_id for e in exec_rows})
    server_ids = sorted({t.target_id for t in run.targets}) or \
        sorted({e.server_id for e in exec_rows})

    by_group: Dict[Tuple[int, int], List] = defaultdict(list)
    for e in exec_rows:
        by_group[(e.server_id, e.load_profile_id)].append(e)

    # B1 — completeness of the execution grid
    missing_rows, no_jtl = [], []
    for sid in server_ids:
        for lpid in lp_ids:
            rows = by_group.get((sid, lpid), [])
            have = {r.cycle for r in rows}
            for c in range(1, expected_cycles + 1):
                if c not in have:
                    missing_rows.append(f"{srv.get(sid, sid)}/{lpn.get(lpid, lpid)}/c{c}")
            for r in rows:
                if not r.jtl_path:
                    no_jtl.append(f"{srv.get(sid, sid)}/{lpn.get(lpid, lpid)}/c{r.cycle}")
    if missing_rows:
        warn("B1", f"{len(missing_rows)} expected (server/LP/cycle) execution row(s) "
                   f"absent: {', '.join(missing_rows[:8])}"
                   f"{' ...' if len(missing_rows) > 8 else ''}")
    if no_jtl:
        fail("B1", f"{len(no_jtl)} execution row(s) have NULL jtl_path — no "
                   f"transaction data for them: {', '.join(no_jtl[:8])}"
                   f"{' ...' if len(no_jtl) > 8 else ''}")
    if not missing_rows and not no_jtl:
        ok("B1", f"{len(exec_rows)} execution row(s) across "
                 f"{len(server_ids)} server(s) x {len(lp_ids)} LP(s) x "
                 f"{expected_cycles} cycle(s), all with a jtl_path.")

    # B2/B3 — files on disk, and what is inside them
    all_missing, group_labels = 0, {}
    for (sid, lpid), rows in sorted(by_group.items()):
        tag = f"{srv.get(sid, sid)}/{lpn.get(lpid, lpid)}"
        pooled_counts, pooled_errs, missing_here, bad_rows = Counter(), Counter(), 0, 0
        for r in rows:
            if not r.jtl_path:
                continue
            rp = resolve(r.jtl_path)
            if rp is None:
                missing_here += 1
                continue
            c, e, bad = parse_jtl_labels(rp)
            pooled_counts.update(c)
            pooled_errs.update(e)
            bad_rows += bad
        all_missing += missing_here
        group_labels[(sid, lpid)] = pooled_counts

        if missing_here:
            fail("B2", f"{tag}: {missing_here} JTL file(s) recorded in the DB are "
                       f"NOT on disk (check --results-dir / the /data symlink).")
        total = sum(pooled_counts.values())
        if not total:
            fail("B3", f"{tag}: JTLs contain ZERO parsable samples.")
            continue

        missing_labels = [l for l in REAL_LATENCY_LABELS if not pooled_counts.get(l)]
        if missing_labels:
            fail("B3", f"{tag}: real-latency op(s) {missing_labels} produced NO "
                       f"samples — nothing agent-sensitive was measured. "
                       f"Labels seen: {sorted(pooled_counts)}")
        else:
            detail = ", ".join(
                f"{l}={pooled_counts[l]} ({pooled_errs.get(l, 0)} err)"
                for l in REAL_LATENCY_LABELS)
            ok("B3", f"{tag}: {total} samples; real-latency ops present — {detail}")
        if bad_rows:
            warn("B3", f"{tag}: {bad_rows} malformed JTL row(s) skipped.")

        # op-mix sanity vs the template's declared mix
        expected = EXPECTED_MIX.get(template or "")
        if expected:
            drift = []
            for op, share in expected.items():
                actual = pooled_counts.get(op, 0) / total
                if abs(actual - share) > 0.10:
                    drift.append(f"{op} {actual:.0%} vs {share:.0%}")
            if drift:
                (fail if strict_mix else warn)(
                    "B3", f"{tag}: op mix differs from '{template}': "
                          f"{'; '.join(drift)} — the CSV may have been generated "
                          f"under a different template (grouped children reuse "
                          f"the PARENT's CSV).")
            else:
                ok("B3", f"{tag}: op mix matches '{template}'.")

    if all_missing:
        warn("B2", f"{all_missing} JTL file(s) missing on disk in total — the "
                   f"Transactions tab will show the same warning.")

    # B4/B5 — the base side, resolved exactly the way the API resolves it
    for sid in server_ids:
        target = next((t for t in run.targets if t.target_id == sid), None)
        for lpid in lp_ids:
            tag = f"{srv.get(sid, sid)}/{lpn.get(lpid, lpid)}"
            # A new_baseline run IS the base — it has nothing to compare against
            # and that is correct, not a defect.
            if getattr(run.test_type, "value", run.test_type) == "new_baseline":
                ok("B4", f"{tag}: run is a new_baseline (it IS the base) — no "
                         f"comparison expected.")
                continue
            base_by_cycle = resolve_base_jtls_by_cycle(session, run, target, lpid)
            base_paths = [p for _c, p in sorted(base_by_cycle.items())]
            if not base_paths:
                (warn if run.parent_run_id is None else fail)(
                    "B4", f"{tag}: NO base JTL resolves — the Transactions tab "
                          f"will render test-only columns with no deltas "
                          f"(parent_run_id={run.parent_run_id}, "
                          f"compare_snapshot_id="
                          f"{getattr(target, 'compare_snapshot_id', None)}).")
                continue
            base_missing = [p for p in base_paths if resolve(p) is None]
            if base_missing:
                fail("B4", f"{tag}: {len(base_missing)} base JTL(s) missing on disk.")
            else:
                ok("B4", f"{tag}: base resolves to {len(base_paths)} JTL(s) "
                         f"(cycles {sorted(base_by_cycle)}).")

            # B5 — dry render of the endpoint payload.
            # transaction_stats.read_samples does Path(jtl_path).exists() on the
            # RAW DB value, so it only sees relative paths when the process CWD
            # happens to be the one they were written against. Feed it resolved
            # paths, and say so when the two differ — that difference is exactly
            # what decides whether the live endpoint finds the same data.
            test_paths = [r.jtl_path for r in by_group.get((sid, lpid), []) if r.jtl_path]
            raw_all = base_paths + test_paths
            unresolvable_raw = [p for p in raw_all if not Path(p).exists()]
            if unresolvable_raw:
                warn("B5", f"{tag}: {len(unresolvable_raw)}/{len(raw_all)} jtl_path "
                           f"value(s) are RELATIVE and do not resolve from this "
                           f"CWD ({Path.cwd()}). This script resolves them; the "
                           f"live endpoint does NOT — it resolves them against "
                           f"the orchestrator process's CWD (normally "
                           f"orchestrator/). Confirm the Transactions tab in the "
                           f"browser. e.g. {unresolvable_raw[0]}")
            res_base = [str(resolve(p)) for p in base_paths if resolve(p)]
            res_test = [str(resolve(p)) for p in test_paths if resolve(p)]
            try:
                rows_out = compare_label_stats(pooled_label_stats(res_base),
                                               pooled_label_stats(res_test))
            except Exception as exc:
                fail("B5", f"{tag}: building the transaction table raised {exc!r}.")
                continue
            real_rows = [r for r in rows_out if r.get("real_latency")]
            if not real_rows:
                fail("B5", f"{tag}: the Transactions table would have no "
                           f"real-latency rows.")
                continue
            print(f"         {tag} — what the Transactions tab will show:")
            print("           {:<14} {:>10} {:>10} {:>10} {:>9}".format(
                "label", "base p95", "test p95", "delta%", "samples"))
            for r in rows_out:
                mark = ">>" if r.get("is_probe") else ("*" if r.get("real_latency") else " ")
                b95 = r.get("base", {}).get("p95_ms") if r.get("base") else None
                t95 = r.get("test", {}).get("p95_ms") if r.get("test") else None
                dpct = r.get("delta_pct_p95_ms")
                n = (r.get("test") or {}).get("count")
                print("        {:<2} {:<14} {:>10} {:>10} {:>10} {:>9}".format(
                    mark,
                    str(r.get("label")),
                    "-" if b95 is None else f"{b95:.1f}",
                    "-" if t95 is None else f"{t95:.1f}",
                    "-" if dpct is None else f"{dpct:+.1f}%",
                    "-" if n is None else n))

    # Informational: the generated ops CSV is the INPUT side of the same
    # question — a CSV with no `file` rows can never yield file transactions.
    gen_root = Path(cfg_generated_dir) / str(run.id) / "ops_sequences"
    for base in (Path("."), REPO / "orchestrator", REPO):
        cand = base / gen_root
        if not cand.exists():
            continue
        csvs = sorted(cand.rglob("ops_sequence_*.csv"))
        if not csvs:
            break
        mix = Counter()
        with open(csvs[0], newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                mix[row.get("op_type", "?")] += 1
        tot = sum(mix.values()) or 1
        summary = ", ".join(f"{k} {v / tot:.0%}" for k, v in mix.most_common())
        rel = csvs[0].relative_to(base) if csvs[0].is_relative_to(base) else csvs[0]
        if template in FILE_OP_TEMPLATES and not mix.get("file"):
            fail("B0", f"ops CSV {rel} has NO 'file' rows although the template "
                       f"is '{template}' — the CSV was generated under a "
                       f"different template ({summary}).")
        else:
            ok("B0", f"ops CSV {rel}: {summary}")
        break


# ---------------------------------------------------------------------------
# C. System / agent stats
# ---------------------------------------------------------------------------
def check_stats(session, run, resolve) -> None:
    from orchestrator.models.orm import (
        BaselineExecutionResultORM, ServerORM, AgentORM,
    )
    exec_rows = (session.query(BaselineExecutionResultORM)
                 .filter(BaselineExecutionResultORM.baseline_test_run_id == run.id).all())
    no_stats = [e for e in exec_rows if not e.stats_path]
    gone = [e for e in exec_rows if e.stats_path and resolve(e.stats_path) is None]
    no_cpu = [e for e in exec_rows if e.cpu_avg is None]
    if no_stats:
        fail("C1", f"{len(no_stats)}/{len(exec_rows)} execution row(s) have NULL "
                   f"stats_path — the emulator collector produced nothing.")
    if gone:
        fail("C1", f"{len(gone)} stats file(s) recorded in the DB are not on disk.")
    if no_cpu:
        # KNOWN PRE-EXISTING BUG, not a property of this run:
        # baseline_orchestrator.py writes row.cpu_avg = summary_dict.get("cpu_avg"),
        # but summary_dict is asdict(StatsSummary), whose keys are the metric
        # names (cpu_percent, memory_percent, ...) each holding a MetricSummary.
        # There has never been a top-level "cpu_avg" key, so these columns are
        # NULL for every baseline run. The charts/verdicts read the stats JSON
        # instead and are unaffected; the dashboard CPU column and the Excel
        # raw-data cpu_* columns are the visible casualties.
        pct = "all" if len(no_cpu) == len(exec_rows) else str(len(no_cpu))
        warn("C1", f"{pct} of {len(exec_rows)} execution row(s) have cpu_avg = NULL "
                   f"— known pre-existing bug (baseline_orchestrator reads a "
                   f"'cpu_avg' key that StatsSummary never had; should be "
                   f"summary_dict['cpu_percent']['avg']). Charts/verdicts read "
                   f"the stats JSON and are unaffected; the dashboard CPU column "
                   f"and Excel cpu_* columns are blank.")
    if not (no_stats or gone or no_cpu):
        ok("C1", f"all {len(exec_rows)} execution row(s) have stats on disk and "
                 f"a populated cpu_avg.")

    # Per-process patterns only matter when there IS an agent under test. A
    # new_baseline measures the clean OS: empty patterns are correct there, and
    # system-wide CPU/mem/disk/net are collected regardless.
    agent_expected = bool([t for t in run.targets if t.tested_agent_id])
    is_baseline = getattr(run.test_type, "value", run.test_type) == "new_baseline"

    srv = {s.id: s for s in session.query(ServerORM).all()}
    for t in run.targets:
        server_obj = srv.get(t.target_id)
        host = getattr(server_obj, "hostname", t.target_id)
        pats = t.service_monitor_patterns or []
        srv_pats = getattr(server_obj, "service_monitor_patterns", None) or []
        if pats:
            ok("C2", f"{host}: collection patterns = {pats}")
        elif not agent_expected:
            ok("C2", f"{host}: service_monitor_patterns empty, but no agent is "
                     f"under test on this run"
                     + (" (new_baseline = clean OS)" if is_baseline else "")
                     + " — correct. System-wide stats are unaffected."
                     + (f" (server-level patterns exist: {srv_pats})"
                        if srv_pats else ""))
        else:
            fail("C2", f"{host}: service_monitor_patterns is EMPTY on the RUN "
                       f"TARGET row although an agent is under test — the "
                       f"emulator is configured from this column only "
                       f"(core/baseline_execution.py set_config, no fallback), "
                       f"so no per-process rows were recorded and per-agent "
                       f"CPU/mem will be 0."
                       + (f" NOTE: the SERVER row does have {srv_pats} — the "
                          f"per-run copy is what did not get populated."
                          if srv_pats else
                          " Fix the agent's detection-rule service_regex."))

        if not t.tested_agent_id:
            if is_baseline:
                ok("C3", f"{host}: no tested_agent_id, as expected for a "
                         f"new_baseline (clean OS, nothing installed).")
            else:
                warn("C3", f"{host}: tested_agent_id is NULL — per-agent "
                           f"attribution and the policy verdict have no agent "
                           f"to attach to. On a grouped test the agent lives on "
                           f"the CHILD runs; check those run ids (see A4).")
            continue
        agent = session.get(AgentORM, t.tested_agent_id)
        aname = getattr(agent, "name", t.tested_agent_id)
        try:
            from orchestrator.services.agent_set_config import (
                derive_collection_patterns_for_agent, resolve_attribution_patterns,
            )
            coll, _dirs = derive_collection_patterns_for_agent(
                session, server_obj, agent.id)
            attr, attr_src = resolve_attribution_patterns(session, agent, server_obj)
            if not coll:
                fail("C3", f"{host}/{aname}: COLLECTION gate empty (no detection "
                           f"rule service_regex matching this OS) — nothing was "
                           f"captured for this agent. process_patterns alone is "
                           f"NOT enough.")
            elif not attr:
                fail("C3", f"{host}/{aname}: ATTRIBUTION gate empty — captured "
                           f"rows cannot be labelled with this agent.")
            else:
                ok("C3", f"{host}/{aname}: both gates non-empty "
                         f"(collection={coll}, attribution={attr} "
                         f"via {attr_src}).")
        except Exception as exc:
            warn("C3", f"{host}/{aname}: gate check could not run ({exc}).")


# ---------------------------------------------------------------------------
# D. Verdict wiring
# ---------------------------------------------------------------------------
def check_rules(session, run, do_fix: bool, preset_key: str) -> bool:
    """Returns True if any rule was written (so the caller can recompute)."""
    from orchestrator.models.orm import AnalysisRuleORM, AgentORM
    from orchestrator.services.rule_templates import RULE_PRESETS
    from orchestrator.models.enums import RuleSeverity
    from orchestrator.services.rule_engine import apply_preset

    preset = RULE_PRESETS.get(preset_key)
    if preset is None:
        fail("D2", f"unknown preset '{preset_key}'.")
        return False
    wanted = {r.template_key: r for r in preset.rules}
    if TX_RULE not in wanted:
        warn("D2", f"preset '{preset_key}' does not contain {TX_RULE}; "
                   f"transaction latency will not gate the verdict.")

    agent_ids = sorted({t.tested_agent_id for t in run.targets if t.tested_agent_id})
    if not agent_ids:
        if getattr(run.test_type, "value", run.test_type) == "new_baseline":
            ok("D1", f"run #{run.id}: new_baseline — no agent, so no policy "
                     f"verdict is expected.")
        else:
            warn("D1", f"run #{run.id}: no tested_agent_id on any target — no "
                       f"policy verdict will be produced for THIS run. If this "
                       f"is a grouped-test parent, the agents are on its child "
                       f"runs (see A4) — check those ids instead.")
        return False

    changed = False
    for aid in agent_ids:
        agent = session.get(AgentORM, aid)
        aname = getattr(agent, "name", aid)
        rules = (session.query(AnalysisRuleORM)
                 .filter(AnalysisRuleORM.agent_id == aid,
                         AnalysisRuleORM.is_active == True).all())  # noqa: E712
        keys = {r.rule_template_key for r in rules}
        if not rules:
            fail("D1", f"agent #{aid} '{aname}' has ZERO active rules — every "
                       f"comparison passes vacuously and the Policy section stays "
                       f"empty.")
            if do_fix:
                n = apply_preset(session, aid, preset_key)
                changed = True
                print(f"         --fix: applied preset '{preset_key}' "
                      f"({n} rules) to agent #{aid}.")
            continue
        ok("D1", f"agent #{aid} '{aname}': {len(rules)} active rule(s).")

        if TX_RULE in keys:
            ok("D2", f"agent #{aid}: has {TX_RULE} — transaction latency gates "
                     f"the verdict.")
            continue
        fail("D2", f"agent #{aid}: MISSING {TX_RULE}. Without it a real file-op "
                   f"regression is diluted by the pooled response-time rule and "
                   f"reports PASS.")
        if do_fix and TX_RULE in wanted:
            pr = wanted[TX_RULE]
            session.add(AnalysisRuleORM(
                agent_id=aid,
                rule_template_key=TX_RULE,
                threshold_value=pr.threshold,
                severity=RuleSeverity(pr.severity),
                is_active=True,
            ))
            session.commit()
            changed = True
            print(f"         --fix: added {TX_RULE} (threshold={pr.threshold}, "
                  f"severity={pr.severity}) to agent #{aid} — existing rules "
                  f"left untouched.")
    return changed


# ---------------------------------------------------------------------------
def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("run_ids", type=int, nargs="+", help="baseline_test_run id(s)")
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None, help="override DB url from config")
    p.add_argument("--results-dir", default=None,
                   help="override results_dir for JTL/stats resolution")
    p.add_argument("--preset", default="standard",
                   help="preset to source rule thresholds from (default: standard)")
    p.add_argument("--fix", action="store_true",
                   help="write the safe repairs described in the docstring")
    p.add_argument("--recompute", action="store_true",
                   help="after --fix changed rules, recompute vs_baseline verdicts")
    p.add_argument("--strict-mix", action="store_true",
                   help="treat an op-mix deviation >10pp as FAIL, not WARN")
    p.add_argument("--no-base", action="store_true",
                   help="do not also check each run's parent (base) run")
    args = p.parse_args()

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from orchestrator.config.settings import load_config
    from orchestrator.models.orm import BaselineTestRunORM

    config = load_config(args.config)
    url = args.db_url or config.database.url
    results_dir = args.results_dir or config.results_dir
    resolve = make_resolver(results_dir)

    print(f"# DB          = {url.split('@')[-1] if '@' in url else url}")
    print(f"# results_dir = {results_dir}")
    print(f"# runs        = {args.run_ids}   fix={args.fix}   "
          f"recompute={args.recompute}\n")

    engine = create_engine(url)
    rules_changed_runs: List[int] = []
    suggested_children: set = set()
    with Session(engine) as session:
        print("=== A. PREREQUISITES")
        check_db_enum(session, url)

        for rid in args.run_ids:
            run = session.get(BaselineTestRunORM, rid)
            if run is None:
                fail("A2", f"run #{rid} not found.")
                continue
            print(f"\n### RUN #{run.id} '{run.name}'  "
                  f"type={getattr(run.test_type, 'value', run.test_type)}  "
                  f"state={getattr(run.state, 'value', run.state)}  "
                  f"parent_run_id={run.parent_run_id}  cycles={run.cycle_count}")
            template = check_scenario(run, f"run #{run.id}")
            batch_children = check_batch_linkage(session, run)
            suggested_children.update(c for c in batch_children
                                      if c not in args.run_ids)

            parent = (session.get(BaselineTestRunORM, run.parent_run_id)
                      if run.parent_run_id else None)
            ptt = None
            if parent is None:
                if getattr(run.test_type, "value", run.test_type) != "new_baseline":
                    warn("A3", f"run #{run.id}: no parent_run_id — the base falls "
                               f"back to the stored snapshot data.")
            else:
                ptt = check_scenario(parent, f"base run #{parent.id}")
                if ptt and template and ptt != template:
                    fail("A3", f"template MISMATCH: run #{run.id} is '{template}' "
                               f"but its base #{parent.id} is '{ptt}' — the "
                               f"comparison is not apples-to-apples.")
                elif ptt:
                    ok("A3", f"run #{run.id} and base #{parent.id} share "
                             f"template '{ptt}'.")

            print("\n=== B. TRANSACTION DATA — run #%d" % run.id)
            check_transactions(session, run, resolve, config.generated_dir,
                               template, args.strict_mix)

            print("\n=== C. SYSTEM / AGENT STATS — run #%d" % run.id)
            check_stats(session, run, resolve)

            print("\n=== D. VERDICT WIRING — run #%d" % run.id)
            if check_rules(session, run, args.fix, args.preset):
                rules_changed_runs.append(run.id)

            if parent is not None and not args.no_base:
                print(f"\n=== B'. TRANSACTION DATA — base run #{parent.id} "
                      f"(the other half of every delta)")
                check_transactions(session, parent, resolve, config.generated_dir,
                                   ptt, args.strict_mix)

        if rules_changed_runs and args.recompute:
            print("\n=== E. RECOMPUTE vs_baseline verdicts")
            recompute_comparisons = _load_sibling("recompute_comparisons")
            for rid in rules_changed_runs:
                print(f"\n--- run #{rid} ---")
                rc = recompute_comparisons.recompute(
                    session, config, rid, False, results_dir)
                if rc != 0:
                    warn("E", f"recompute for run #{rid} returned {rc}.")
        elif rules_changed_runs:
            print("\nNOTE: rules changed. Re-run with --recompute (or "
                  f"`python setup/fix_policy.py {' '.join(map(str, rules_changed_runs))}`) "
                  "so the verdicts reflect them.")

    if suggested_children:
        print(f"\nNOTE: grouped-test child run(s) not checked in this pass: "
              f"{sorted(suggested_children)}. The agent under test — and so the "
              f"whole policy verdict — lives on those runs. Re-run with:\n"
              f"  python setup/check_transaction_collection.py "
              f"{' '.join(map(str, sorted(suggested_children)))}")

    fails = [r for r in _results if r[0] == "FAIL"]
    warns = [r for r in _results if r[0] == "WARN"]
    print("\n" + "=" * 78)
    print(f"SUMMARY: {len(_results) - len(fails) - len(warns)} OK, "
          f"{len(warns)} WARN, {len(fails)} FAIL")
    for lvl, code, msg in fails + warns:
        print(f"  {lvl:4} {code:4} {msg.splitlines()[0]}")
    if fails:
        print("\nVERDICT: transaction data is NOT fully collected / usable — see FAILs.")
        return 1
    if warns:
        print("\nVERDICT: transaction data is collected, with caveats — see WARNs.")
        return 2
    print("\nVERDICT: transaction data is collected and fully wired.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
