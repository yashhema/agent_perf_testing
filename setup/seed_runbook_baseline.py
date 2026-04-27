#!/usr/bin/env python3
"""Seed an orchestrator DB with realistic baseline-compare data for runbook screenshots.

Use this AFTER dropping + recreating the DB and creating the schema
(Base.metadata.create_all). Run from the repo root (agent_perf_testing/):

    python setup/seed_runbook_baseline.py            # uses orchestrator/config/orchestrator.yaml
    python setup/seed_runbook_baseline.py --truncate # delete existing rows first

Creates:
- 1 lab (baseline_compare execution mode), 1 hardware profile
- 4 servers (3 targets + 1 loadgen) — ids 7, 9, 11, 3
- 4 agents (Falcon, Tanium, Defender, CTE) — ids 1..4
- Detection rules per agent (5+ rules total)
- 3 agent installers for Falcon — ids 4, 5, 6
- 3 agent sets — ids 1, 2, 3
- 3 load profiles
- Admin user (admin / admin)
- 1 completed OS baseline test (id 17) with snapshots + execution results
- 1 test batch (id 1) with snapshot statuses for all (server, agent_set) slots
- 2 completed compare child runs (ids 20, 21) with comparison results
  (so the /results page shows verdict + System CPU% card + detail modal)
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from orchestrator.config.settings import load_config  # noqa: E402
from orchestrator.models.database import Base  # noqa: E402
from orchestrator.models import orm as M  # noqa: E402
from orchestrator.models.enums import (  # noqa: E402
    AgentType, BaselineTargetState, BaselineTestState, BaselineTestType,
    BaselineType, DiskType, ExecutionMode, HypervisorType, OSFamily,
    ServerInfraType, ServerRole, TemplateType, Verdict,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def hash_pw(password: str) -> str:
    """Match the orchestrator's password hashing (services/auth.py uses raw bcrypt)."""
    import bcrypt
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def truncate_all(engine):
    """Delete every row in reverse FK order."""
    is_mssql = engine.dialect.name == "mssql"
    order = list(reversed(Base.metadata.sorted_tables))
    with engine.begin() as conn:
        if is_mssql:
            conn.execute(text("EXEC sp_msforeachtable 'ALTER TABLE ? NOCHECK CONSTRAINT ALL'"))
        for t in order:
            try:
                conn.execute(text(f"DELETE FROM {t.name}"))
            except Exception as e:
                print(f"  [warn] truncate {t.name}: {e}")
        if is_mssql:
            conn.execute(text("EXEC sp_msforeachtable 'ALTER TABLE ? CHECK CONSTRAINT ALL'"))
    print("# truncated all tables")


def with_identity_insert(engine, table_names, fn):
    """Run fn() inside a SET IDENTITY_INSERT ON / OFF block on SQL Server."""
    if engine.dialect.name != "mssql":
        return fn()
    # We open identity_insert on each table, run fn, then off.
    # Bulk approach: turn on for all listed before fn, off after.
    with engine.begin() as conn:
        for tn in table_names:
            conn.execute(text(f"SET IDENTITY_INSERT {tn} ON"))
    try:
        return fn()
    finally:
        with engine.begin() as conn:
            for tn in table_names:
                conn.execute(text(f"SET IDENTITY_INSERT {tn} OFF"))


# ---------------------------------------------------------------------------
# Seed
# ---------------------------------------------------------------------------

def seed(session: Session, engine):
    is_mssql = engine.dialect.name == "mssql"
    now = datetime.utcnow()

    # 1) PackageGroups (jmeter, emulator) — IDs not pinned, FK-only
    pg_jmeter = M.PackageGroupORM(name="jmeter-5.6", description="Apache JMeter 5.6", created_at=now)
    pg_emulator = M.PackageGroupORM(name="emulator-1.0", description="Workload emulator", created_at=now)
    session.add_all([pg_jmeter, pg_emulator])
    session.flush()

    # 2) BaselineORM (loadgen base snapshot, referenced by Lab)
    bl_loadgen = M.BaselineORM(
        name="loadgen-rhel9-base",
        os_family=OSFamily.linux, os_vendor_family="rhel", os_major_ver="9",
        baseline_type=BaselineType.proxmox,
        provider_ref={"vmid": 1000, "node": "pve-01", "snapshot": "loadgen-base"},
        created_at=now,
    )
    session.add(bl_loadgen)
    session.flush()

    # 3) Lab (baseline_compare mode)
    lab = M.LabORM(
        name="local-baseline-lab",
        description="Local baseline-compare lab for runbook screenshots",
        jmeter_package_grpid=pg_jmeter.id,
        emulator_package_grp_id=pg_emulator.id,
        loadgen_snapshot_id=bl_loadgen.id,
        hypervisor_type=HypervisorType.proxmox,
        hypervisor_manager_url="https://pve.lab.local",
        hypervisor_manager_port=8006,
        execution_mode=ExecutionMode.baseline_compare,
        created_at=now,
    )
    session.add(lab)
    session.flush()
    print(f"# lab id={lab.id} (baseline_compare)")

    # 4) Hardware profile
    hw = M.HardwareProfileORM(
        name="4cpu-8gb-50gb-ssd",
        cpu_count=4, cpu_model="Intel Xeon E5-2670", memory_gb=8.0,
        disk_type=DiskType.ssd, disk_size_gb=50.0, nic_speed_mbps=1000,
        vendor="Proxmox VM",
    )
    session.add(hw)
    session.flush()

    # 5) Servers — pin ids 3 (loadgen), 7, 9, 11 (targets) per the runbook narrative
    # Build via raw SQL with IDs to keep the user's narrative consistent
    servers_data = [
        dict(id=3,  hostname="lab-loadgen-01",   ip="10.10.4.13",  role=ServerRole.loadgen,
             os_vendor="rhel", os_major="9", os_minor="3"),
        dict(id=7,  hostname="lab-rhel9-target-01", ip="10.10.4.17", role=ServerRole.target,
             os_vendor="rhel", os_major="9", os_minor="3"),
        dict(id=9,  hostname="lab-rhel8-target-01", ip="10.10.4.19", role=ServerRole.target,
             os_vendor="rhel", os_major="8", os_minor="9"),
        dict(id=11, hostname="lab-win2022-target-01", ip="10.10.4.21", role=ServerRole.target,
             os_vendor="windows_server", os_major="2022", os_minor=None),
    ]

    def insert_servers():
        for s in servers_data:
            srv = M.ServerORM(
                id=s["id"],
                hostname=s["hostname"], ip_address=s["ip"],
                os_family=OSFamily.windows if s["os_vendor"].startswith("windows") else OSFamily.linux,
                os_vendor_family=s["os_vendor"], os_major_ver=s["os_major"], os_minor_ver=s["os_minor"],
                lab_id=lab.id, hardware_profile_id=hw.id, role=s["role"],
                server_infra_type=ServerInfraType.proxmox_vm,
                server_infra_ref={"vmid": 1000 + s["id"], "node": "pve-01"},
                created_at=now,
            )
            session.add(srv)
        session.flush()

    with_identity_insert(engine, ["servers"], insert_servers)
    print(f"# servers seeded: ids 3, 7, 9, 11")

    # 6) Snapshots for each target (root + OS-baseline + group)
    # Pinned ids so test batch refers to deterministic snapshot ids
    def insert_root_snapshots():
        for sid in (7, 9, 11):
            snap = M.SnapshotORM(
                id=100 + sid,
                name=f"os-root-server-{sid}",
                description=f"Clean OS root for server {sid}",
                server_id=sid,
                provider_snapshot_id=f"root-{sid}",
                provider_ref={"snapshot": f"root-{sid}"},
                is_baseline=True,
                created_at=now - timedelta(days=14),
            )
            session.add(snap)
        session.flush()

    with_identity_insert(engine, ["snapshots"], insert_root_snapshots)

    # update servers with root_snapshot_id
    for sid in (7, 9, 11):
        srv = session.get(M.ServerORM, sid)
        srv.root_snapshot_id = 100 + sid
    session.flush()

    # 7) Agents — pin ids 1..4
    agents_data = [
        dict(id=1, name="Falcon",   vendor="CrowdStrike", typ=AgentType.edr,
             desc="CrowdStrike Falcon EDR", proc=["falcon-sensor","cs*"], svc=["CSFalcon*"], dk="crowdstrike"),
        dict(id=2, name="Tanium",   vendor="Tanium",      typ=AgentType.edr,
             desc="Tanium Endpoint Platform", proc=["TaniumClient","TaniumCX"], svc=["TaniumClient*"], dk="tanium"),
        dict(id=3, name="Defender", vendor="Microsoft",   typ=AgentType.av,
             desc="Microsoft Defender for Endpoint", proc=["MsMpEng"], svc=["WinDefend"], dk="defender"),
        dict(id=4, name="CTE",      vendor="Thales",      typ=AgentType.dlp,
             desc="Thales CipherTrust Transparent Encryption", proc=["secfsd","vmd"], svc=["secfs"], dk="cte"),
    ]

    def insert_agents():
        for a in agents_data:
            session.add(M.AgentORM(
                id=a["id"], name=a["name"], vendor=a["vendor"], agent_type=a["typ"],
                description=a["desc"], process_patterns=a["proc"],
                service_patterns=a["svc"], discovery_key=a["dk"],
                is_active=True, created_at=now,
            ))
        session.flush()

    with_identity_insert(engine, ["agents"], insert_agents)
    print(f"# agents seeded: ids 1..4")

    # 8) Detection rules
    rules = [
        # Falcon — RHEL + Windows
        (1, "rhel|rocky|centos", "bash",
         "^(falcon-sensor|falconctl|falcon-doctor)",
         "sudo /opt/CrowdStrike/falconctl -g --version", None),
        (1, "windows", "powershell",
         "^(CSFalconService|CSAgent)",
         "sc query CSFalconService", None),
        # Tanium — RHEL + Windows
        (2, "rhel|rocky|centos", "bash",
         "^(TaniumClient|TaniumCX)",
         "/opt/Tanium/TaniumClient/TaniumClient version", None),
        (2, "windows", "powershell",
         "^(TaniumClient|TaniumCX)",
         "Get-Service TaniumClient | Select Status", None),
        # Defender (Windows only)
        (3, "windows", "powershell",
         "^(MsMpEng|WinDefend)",
         "Get-MpComputerStatus | Select AMProductVersion", None),
        # CTE — RHEL with monitored dirs (file-watching agent)
        (4, "rhel|rocky|centos", "bash",
         "^(secfsd|vmd)", "/usr/bin/vmd --version",
         ["/var/cte/data", "/var/cte/archive"]),
    ]
    for agent_id, os_re, cmd_t, svc_re, vc, dirs in rules:
        session.add(M.AgentDetectionRuleORM(
            agent_id=agent_id, os_regex=os_re, cmd_type=cmd_t,
            service_regex=svc_re, version_cmd=vc, monitored_directories=dirs,
        ))
    session.flush()
    print(f"# detection rules: {len(rules)}")

    # 9) Agent installers for Falcon — pin ids 4, 5, 6
    installers_data = [
        dict(id=4, os_re="rhel/9", url="https://artifacts.lab/falcon/falcon-sensor-7.10-9.x86_64.rpm",
             ext_path="/tmp/falcon",
             install=[{"name":"install-rpm","cmd":"sudo dnf install -y {agent_package}"},
                      {"name":"start","cmd":"sudo systemctl enable --now falcon-sensor"}],
             status="systemctl is-active falcon-sensor"),
        dict(id=5, os_re="rhel/8", url="https://artifacts.lab/falcon/falcon-sensor-7.10-8.x86_64.rpm",
             ext_path="/tmp/falcon",
             install=[{"name":"install-rpm","cmd":"sudo dnf install -y {agent_package}"},
                      {"name":"start","cmd":"sudo systemctl enable --now falcon-sensor"}],
             status="systemctl is-active falcon-sensor"),
        dict(id=6, os_re="windows/2019|2022",
             url="https://artifacts.lab/falcon/falcon-sensor-7.10.exe",
             ext_path="C:\\falcon",
             install=[{"name":"install-msi","cmd":"{agent_package} /install /quiet"},
                      {"name":"start","cmd":"sc start CSFalconService"}],
             status="sc query CSFalconService | findstr RUNNING"),
    ]

    def insert_installers():
        for ins in installers_data:
            session.add(M.AgentInstallerORM(
                id=ins["id"], agent_id=1,
                os_match_regex=ins["os_re"],
                agent_package_url=ins["url"],
                agent_package_download_command=f"curl -fsSL {{agent_package_url}} -o {ins['ext_path']}/agent",
                agent_package_extraction_path=ins["ext_path"],
                install_command=ins["install"],
                status_command=ins["status"],
                command_timeout_sec=1800, created_at=now,
            ))
        session.flush()

    with_identity_insert(engine, ["agent_installers"], insert_installers)
    print(f"# installers seeded for Falcon: ids 4, 5, 6")

    # 10) Subgroup definitions (agent sets) — pin ids 1, 2, 3
    sets_data = [
        dict(id=1, name="Falcon Only",       desc="EDR baseline — CrowdStrike alone",     agents=[1]),
        dict(id=2, name="Falcon + Tanium",    desc="Combined CS sensor + Tanium client",   agents=[1, 2]),
        dict(id=3, name="Defender + CTE",     desc="Microsoft Defender + Thales CTE",      agents=[3, 4]),
    ]

    def insert_sets():
        for s in sets_data:
            session.add(M.SubgroupDefinitionORM(
                id=s["id"], name=s["name"], description=s["desc"], created_at=now,
            ))
        session.flush()

    with_identity_insert(engine, ["subgroup_definitions"], insert_sets)
    for s in sets_data:
        for aid in s["agents"]:
            session.add(M.SubgroupAgentORM(subgroup_def_id=s["id"], agent_id=aid))
    session.flush()
    print(f"# agent sets: 3")

    # 11) Load profiles
    lps = [
        M.LoadProfileORM(name="LP-low",    target_cpu_range_min=15.0, target_cpu_range_max=25.0,
                         duration_sec=300, ramp_up_sec=30),
        M.LoadProfileORM(name="LP-medium", target_cpu_range_min=40.0, target_cpu_range_max=50.0,
                         duration_sec=300, ramp_up_sec=30),
        M.LoadProfileORM(name="LP-high",   target_cpu_range_min=70.0, target_cpu_range_max=80.0,
                         duration_sec=300, ramp_up_sec=30),
    ]
    session.add_all(lps)
    session.flush()
    lp_low, lp_med, lp_high = lps
    print(f"# load profiles: {[lp.id for lp in lps]}")

    # 12) Scenario (referenced by baseline test runs)
    scenario = M.ScenarioORM(
        name="server-normal-baseline-compare",
        lab_id=lab.id, template_type=TemplateType.server_normal,
        load_generator_package_grp_id=pg_jmeter.id,
        has_base_phase=True, has_initial_phase=True, has_dbtest=False,
        created_at=now,
    )
    session.add(scenario)
    session.flush()

    # 13) Admin user
    session.add(M.UserORM(
        username="admin", password_hash=hash_pw("admin"),
        email="admin@local", role="admin", is_active=True, created_at=now,
    ))
    session.flush()
    print(f"# admin user: admin / admin")

    # 14) OS baseline test (id=17, completed)
    def insert_os_baseline():
        session.add(M.BaselineTestRunORM(
            id=17, name="rhel9-os-baseline-Q2-2026", description="Reference OS baseline for RHEL 9",
            lab_id=lab.id, scenario_id=scenario.id,
            test_type=BaselineTestType.new_baseline,
            state=BaselineTestState.completed, current_cycle=2, cycle_count=2,
            verdict=Verdict.passed,
            created_at=now - timedelta(days=10),
            started_at=now - timedelta(days=10),
            completed_at=now - timedelta(days=10, hours=-2),
        ))
        session.flush()

    with_identity_insert(engine, ["baseline_test_runs"], insert_os_baseline)

    # OS baseline test snapshots (one per target) — ids 200..202
    def insert_os_test_snapshots():
        for i, sid in enumerate((7, 9, 11)):
            session.add(M.SnapshotORM(
                id=200 + i,
                name=f"os-baseline-{sid}",
                description="OS baseline test snapshot",
                server_id=sid, parent_id=100 + sid,
                provider_snapshot_id=f"os-baseline-{sid}",
                provider_ref={"snapshot": f"os-baseline-{sid}"},
                is_baseline=False, created_at=now - timedelta(days=10),
            ))
        session.flush()

    with_identity_insert(engine, ["snapshots"], insert_os_test_snapshots)

    # Targets + LPs for OS baseline
    for i, sid in enumerate((7, 9, 11)):
        session.add(M.BaselineTestRunTargetORM(
            baseline_test_run_id=17, target_id=sid, loadgenerator_id=3,
            test_snapshot_id=200 + i, state=BaselineTargetState.completed,
            os_kind="rhel" if sid != 11 else "windows",
            os_major_ver="9" if sid == 7 else ("8" if sid == 9 else "2022"),
        ))
    for lp in lps:
        session.add(M.BaselineTestRunLoadProfileORM(
            baseline_test_run_id=17, load_profile_id=lp.id,
        ))
    session.flush()

    # Execution results for OS baseline (per server x LP x cycle)
    for sid in (7, 9, 11):
        for lp in lps:
            for cyc in (1, 2):
                session.add(M.BaselineExecutionResultORM(
                    baseline_test_run_id=17, server_id=sid, load_profile_id=lp.id, cycle=cyc,
                    status="completed", thread_count=120,
                    cpu_avg=22.5 + cyc, cpu_p50=21.0, cpu_p95=35.0, cpu_min=8.0, cpu_max=48.0,
                    mem_avg=42.0,
                    jtl_total_requests=12000, jtl_total_errors=4, jtl_success_rate_pct=99.97,
                    started_at=now - timedelta(days=10, hours=-1),
                    completed_at=now - timedelta(days=10, hours=-2),
                ))
    session.flush()
    print(f"# OS baseline test seeded: id=17, 3 targets x 3 LPs x 2 cycles")

    # 15) Test batch (id=1) — grouped test on top of OS baseline 17
    def insert_batch():
        session.add(M.TestBatchORM(
            id=1, name="rhel9-grouped-test-Q2-2026",
            description="Grouped test exercising 3 agent sets across the OS baseline",
            lab_id=lab.id, os_parent_test_id=17,
            os_baseline_snapshot_name="os-baseline",
            server_ids=[7, 9, 11], agent_set_ids=[1, 2, 3],
            status="completed",
            created_at=now - timedelta(days=5),
            started_at=now - timedelta(days=5),
            completed_at=now - timedelta(days=5, hours=-6),
        ))
        session.flush()

    with_identity_insert(engine, ["test_batches"], insert_batch)

    # Snapshot statuses (Phase A) — every (server, agent_set) slot
    snap_id_seq = 300
    for sid in (7, 9, 11):
        for set_id in (1, 2, 3):
            # Create a snapshot for this slot
            session.add(M.SnapshotORM(
                id=snap_id_seq, name=f"set{set_id}-server{sid}",
                description=f"Phase A snapshot for set {set_id} on server {sid}",
                server_id=sid, parent_id=100 + sid,
                provider_snapshot_id=f"batch1-set{set_id}-srv{sid}",
                provider_ref={"snapshot": f"batch1-set{set_id}-srv{sid}"},
                created_at=now - timedelta(days=5),
            ))
            session.add(M.TestBatchServerSnapshotStatusORM(
                batch_id=1, server_id=sid, agent_set_id=set_id,
                status="completed", snapshot_id=snap_id_seq,
                started_at=now - timedelta(days=5),
                completed_at=now - timedelta(days=5, hours=-1),
            ))
            snap_id_seq += 1
    session.flush()

    # 16) Child runs (compare) for each agent set — ids 20, 21, 22
    def insert_children():
        for offset, set_id in enumerate((1, 2, 3)):
            session.add(M.BaselineTestRunORM(
                id=20 + offset, name=f"compare-set{set_id}",
                description=f"Compare run for set {set_id}",
                lab_id=lab.id, scenario_id=scenario.id,
                test_type=BaselineTestType.compare, parent_run_id=17,
                state=BaselineTestState.completed, current_cycle=2, cycle_count=2,
                verdict=Verdict.passed if set_id != 3 else Verdict.warning,
                created_at=now - timedelta(days=5),
                started_at=now - timedelta(days=5, hours=-1),
                completed_at=now - timedelta(days=5, hours=-6),
            ))
        session.flush()

    with_identity_insert(engine, ["baseline_test_runs"], insert_children)

    for offset, set_id in enumerate((1, 2, 3)):
        session.add(M.TestBatchChildRunORM(
            batch_id=1, agent_set_id=set_id,
            agent_set_name=sets_data[set_id - 1]["name"],
            baseline_test_run_id=20 + offset, execution_order=offset + 1,
        ))
        # Targets, LPs, execution results for child runs
        for i, sid in enumerate((7, 9, 11)):
            session.add(M.BaselineTestRunTargetORM(
                baseline_test_run_id=20 + offset, target_id=sid, loadgenerator_id=3,
                test_snapshot_id=200 + i,  # the OS baseline snapshot id reused
                compare_snapshot_id=200 + i,
                state=BaselineTargetState.completed,
            ))
        for lp in lps:
            session.add(M.BaselineTestRunLoadProfileORM(
                baseline_test_run_id=20 + offset, load_profile_id=lp.id,
            ))
            for sid in (7, 9, 11):
                for cyc in (1, 2):
                    session.add(M.BaselineExecutionResultORM(
                        baseline_test_run_id=20 + offset, server_id=sid, load_profile_id=lp.id, cycle=cyc,
                        status="completed", thread_count=120,
                        cpu_avg=27.0 + cyc + (2.0 * offset),
                        cpu_p50=25.0 + offset, cpu_p95=42.0 + offset,
                        cpu_min=10.0, cpu_max=55.0 + offset,
                        mem_avg=46.0,
                        jtl_total_requests=11500 - 100 * offset,
                        jtl_total_errors=5 + offset,
                        jtl_success_rate_pct=99.95 - 0.02 * offset,
                        started_at=now - timedelta(days=5, hours=-1),
                        completed_at=now - timedelta(days=5, hours=-2),
                    ))
    session.flush()

    # 17) Comparison results (results page) — one pooled row per (target, LP)
    for offset in range(3):
        run_id = 20 + offset
        for sid in (7, 9, 11):
            for lp in lps:
                base_cpu = 22.5
                init_cpu = 27.0 + 2.0 * offset
                delta_pct = round((init_cpu - base_cpu) / base_cpu * 100, 1)
                verdict = Verdict.passed
                if delta_pct > 25:
                    verdict = Verdict.warning
                if delta_pct > 35:
                    verdict = Verdict.failed
                session.add(M.ComparisonResultORM(
                    baseline_test_run_id=run_id, target_id=sid, load_profile_id=lp.id,
                    cycle=2, comparison_type="vs_baseline",
                    verdict=verdict, violation_count=0 if verdict == Verdict.passed else 1,
                    summary_text=f"CPU avg: base {base_cpu:.1f}% vs initial {init_cpu:.1f}% (Δ {delta_pct}%)",
                    result_data={
                        "cpu_avg": {"base": base_cpu, "initial": init_cpu, "delta_pct": delta_pct},
                        "cpu_p50": {"base": 21.0, "initial": 25.0 + offset, "delta_pct": delta_pct + 2},
                        "cpu_p95": {"base": 35.0, "initial": 42.0 + offset, "delta_pct": delta_pct + 4},
                        "cpu_p99": {"base": 41.0, "initial": 50.0 + offset, "delta_pct": delta_pct + 5},
                        "cpu_max": {"base": 48.0, "initial": 55.0 + offset, "delta_pct": delta_pct + 3},
                        "throughput_delta_pct": -2.0 - offset,
                        "cohens_d": 0.45 + 0.1 * offset,
                        "rule_evaluations": [
                            {"rule": "agent_cpu_avg", "threshold": 10.0, "observed": delta_pct,
                             "verdict": verdict.value, "severity": "critical"},
                            {"rule": "jtl_throughput_delta_pct", "threshold": -5.0,
                             "observed": -2.0 - offset, "verdict": "passed", "severity": "warning"},
                        ],
                    },
                    created_at=now - timedelta(days=5, hours=-3),
                ))
    session.flush()
    print(f"# comparison results: 3 child runs x 3 targets x 3 LPs = 27 pooled rows")

    session.commit()
    print("\n# DONE.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--truncate", action="store_true", help="delete all rows first")
    args = p.parse_args()

    if args.db_url:
        url = args.db_url
    else:
        cfg = load_config(args.config)
        url = cfg.database.url
    print(f"# DB = {url.split('@')[-1] if '@' in url else url}")

    engine = create_engine(url)

    if args.truncate:
        truncate_all(engine)

    with Session(engine) as session:
        try:
            seed(session, engine)
        except Exception:
            session.rollback()
            raise

    return 0


if __name__ == "__main__":
    sys.exit(main())
