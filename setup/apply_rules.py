#!/usr/bin/env python3
"""Apply an analysis-rule preset (and optional system p95/p99 rules) to an agent.

WRITE script. A newly created agent has NO analysis rules, so every comparison
passes vacuously and the Default-Charts report's (b) Policy section is empty
(see setup/diagnose_policy_rows.py). This attaches a preset to the agent.

Presets (12 rules each — thresholds differ):
    standard | strict | lenient
    per-process statistical CPU/mem impact (Cliff's delta, verdict-driving),
    agent_cpu_avg + agent_cpu_p95, agent_mem_rss_avg + agent_mem_rss_max,
    and JTL app-perf (resp avg/p99 delta, throughput delta, error-rate delta).

apply_preset() DELETES the agent's existing analysis rules first, then adds the
preset's rules (idempotent — re-running resets the agent to the preset).

--with-system-p95-p99 additionally adds the system-wide sys_cpu_delta_p95 and
sys_cpu_delta_p99 rules (NOT in any preset — 'informational' by default) as
ACTIVE verdict rules, so system CPU p95/p99 overhead can fail a run.

After applying, recompute the affected runs so their stored verdicts pick up
the new rules:
    python setup/recompute_comparisons.py <run_ids>      # no --dry-run

Usage (from repo root, agent_perf_testing/):
    python setup/apply_rules.py 7 --dry-run
    python setup/apply_rules.py 7 --preset standard
    python setup/apply_rules.py 7 --preset strict --with-system-p95-p99
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

# Extra rules added by --with-system-p95-p99: (template_key, threshold, severity).
# These are system-wide CPU overhead percentiles, not part of any preset.
SYSTEM_P95_P99 = [
    ("sys_cpu_delta_p95", 8.0, "warning"),
    ("sys_cpu_delta_p99", 15.0, "critical"),
]


def apply(session, agent_id: int, preset_key: str, with_sys: bool,
          dry_run: bool) -> int:
    from orchestrator.models.enums import RuleSeverity
    from orchestrator.models.orm import AgentORM, AnalysisRuleORM
    from orchestrator.services.rule_engine import apply_preset
    from orchestrator.services.rule_templates import RULE_PRESETS, RULE_TEMPLATES

    agent = session.get(AgentORM, agent_id)
    if agent is None:
        print(f"agent #{agent_id} not found")
        return 1
    if preset_key not in RULE_PRESETS:
        print(f"unknown preset '{preset_key}'. choices: {', '.join(RULE_PRESETS)}")
        return 1

    existing = (session.query(AnalysisRuleORM)
                .filter(AnalysisRuleORM.agent_id == agent_id).count())
    preset = RULE_PRESETS[preset_key]
    extra = SYSTEM_P95_P99 if with_sys else []

    print(f"# agent #{agent_id} {agent.name!r}: {existing} existing analysis rule(s)")
    print(f"# will REPLACE with preset '{preset_key}' ({len(preset.rules)} rules)"
          + (f" + {len(extra)} system p95/p99 rule(s)" if extra else ""))
    for r in preset.rules:
        t = RULE_TEMPLATES.get(r.template_key)
        print(f"    {r.template_key:<30} thr={str(r.threshold):<8} sev={r.severity:<9}"
              f" ({t.statistic if t else '?'}/{t.data_source if t else '?'})")
    for (k, thr, sev) in extra:
        print(f"    {k:<30} thr={str(thr):<8} sev={sev:<9} (system verdict rule)")

    if dry_run:
        print("\n# DRY RUN — no writes.")
        return 0

    n = apply_preset(session, agent_id, preset_key)  # deletes existing, then commits
    added = 0
    for (k, thr, sev) in extra:
        if k not in RULE_TEMPLATES:
            print(f"    [skip] unknown template {k}")
            continue
        session.add(AnalysisRuleORM(
            agent_id=agent_id, rule_template_key=k, threshold_value=thr,
            severity=RuleSeverity(sev), is_active=True))
        added += 1
    session.commit()

    total = (session.query(AnalysisRuleORM)
             .filter(AnalysisRuleORM.agent_id == agent_id,
                     AnalysisRuleORM.is_active == True).count())  # noqa: E712
    print(f"\n# applied preset ({n} rules) + {added} system rule(s); "
          f"agent #{agent_id} now has {total} active rule(s).")
    print("# NEXT: python setup/recompute_comparisons.py <run_ids>   (no --dry-run)")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("agent_id", type=int, help="agent id to attach rules to")
    p.add_argument("--preset", default="standard",
                   help="standard | strict | lenient (default: standard)")
    p.add_argument("--with-system-p95-p99", action="store_true",
                   help="also add system sys_cpu_delta_p95/p99 as active verdict rules")
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None, help="override DB url from config")
    p.add_argument("--dry-run", action="store_true",
                   help="print what would be applied; no writes")
    args = p.parse_args()

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from orchestrator.config.settings import load_config

    config = load_config(args.config)
    url = args.db_url or config.database.url
    print(f"# DB = {url.split('@')[-1] if '@' in url else url}")

    engine = create_engine(url)
    with Session(engine) as session:
        return apply(session, args.agent_id, args.preset,
                     args.with_system_p95_p99, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
