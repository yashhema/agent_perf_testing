#!/usr/bin/env python3
"""Seed the database with realistic dummy data for runbook screenshots.

Creates: labs, hardware profiles, load profiles, servers (targets + loadgens),
agents with detection rules, agent sets, snapshot groups.

Usage:
    python seed_dummy_data.py
    python seed_dummy_data.py --clean   # delete all and re-seed
"""

import argparse
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
ORCH_SRC = os.path.join(REPO_ROOT, "orchestrator", "src")
if ORCH_SRC not in sys.path:
    sys.path.insert(0, ORCH_SRC)


def seed(session, clean=False):
    from orchestrator.models.orm import (
        AgentORM, AgentDetectionRuleORM,
        BaselineExecutionResultORM, BaselineTestRunLoadProfileORM,
        BaselineTestRunORM, BaselineTestRunTargetORM,
        CalibrationResultORM,
        HardwareProfileORM, LabORM, LoadProfileORM,
        ScenarioORM, ServerORM,
        SnapshotBaselineORM, SnapshotGroupORM, SnapshotORM,
        SnapshotProfileDataORM,
        SubgroupAgentORM, SubgroupDefinitionORM, UserORM,
    )
    from orchestrator.models.enums import (
        AgentType, BaselineTestState, BaselineTestType, BaselineTargetState,
        DBType, DiskType, ExecutionMode, HypervisorType,
        OSFamily, ServerInfraType, ServerRole, TemplateType,
    )
    from orchestrator.services.auth import hash_password

    if clean:
        print("Cleaning existing data...")
        for model in [
            BaselineExecutionResultORM, CalibrationResultORM,
            BaselineTestRunLoadProfileORM, BaselineTestRunTargetORM, BaselineTestRunORM,
            SnapshotProfileDataORM,
            SubgroupAgentORM, SubgroupDefinitionORM,
            AgentDetectionRuleORM, AgentORM,
            SnapshotGroupORM, SnapshotBaselineORM, SnapshotORM,
            ServerORM, LoadProfileORM, HardwareProfileORM, LabORM,
        ]:
            try:
                session.query(model).delete()
            except Exception:
                session.rollback()
        session.commit()
        print("Done cleaning.")

    # --- Admin user ---
    if not session.query(UserORM).filter(UserORM.username == "admin").first():
        session.add(UserORM(username="admin", password_hash=hash_password("admin"), role="admin"))
        session.flush()
        print("Created admin user (admin/admin)")

    # --- Lab ---
    lab = session.query(LabORM).filter(LabORM.name == "Lab-Mock-Local").first()
    if not lab:
        lab = LabORM(
            name="Lab-Mock-Local",
            hypervisor_type=HypervisorType.mock,
            execution_mode=ExecutionMode.baseline_compare,
            hypervisor_manager_url="localhost",
            hypervisor_manager_port=8000,
            jmeter_package_grpid=1,
            loadgen_snapshot_id=1,
        )
        session.add(lab)
        session.flush()
        print(f"Created lab: {lab.name} (ID={lab.id})")

    # --- Hardware profiles ---
    hw_names = [
        ("Standard 8vCPU 16GB", 8, 16, "ssd", 200),
        ("Standard 4vCPU 8GB", 4, 8, "ssd", 100),
    ]
    hw_map = {}
    for name, cores, mem, disk, size in hw_names:
        hw = session.query(HardwareProfileORM).filter(HardwareProfileORM.name == name).first()
        if not hw:
            hw = HardwareProfileORM(
                name=name, cpu_count=cores, memory_gb=mem,
                disk_type=DiskType(disk), disk_size_gb=size,
            )
            session.add(hw)
            session.flush()
            print(f"Created hardware profile: {name} (ID={hw.id})")
        hw_map[name] = hw

    # --- Load profiles ---
    lp_specs = [
        ("Low", 20.0, 40.0, 300, 60),
        ("Medium", 40.0, 60.0, 300, 60),
        ("High", 60.0, 80.0, 300, 60),
    ]
    for name, cpu_min, cpu_max, dur, ramp in lp_specs:
        if not session.query(LoadProfileORM).filter(LoadProfileORM.name == name).first():
            session.add(LoadProfileORM(
                name=name, target_cpu_range_min=cpu_min, target_cpu_range_max=cpu_max,
                duration_sec=dur, ramp_up_sec=ramp,
            ))
            session.flush()
            print(f"Created load profile: {name}")

    # --- Servers ---
    servers_spec = [
        # (hostname, ip, role, os_family, os_vendor, os_major, hw_name, infra_ref)
        ("srv-rocky1", "10.200.157.159", "target", "linux", "rocky", "9", "Standard 8vCPU 16GB",
         {"vm_name": "srv-rocky1"}),
        ("srv-rocky2", "10.200.157.107", "target", "linux", "rocky", "9", "Standard 8vCPU 16GB",
         {"vm_name": "srv-rocky2"}),
        ("srv-win2022", "10.200.157.160", "target", "windows", "windows_server", "2022", "Standard 8vCPU 16GB",
         {"vm_name": "srv-win2022"}),
        ("loadgen1", "10.200.157.106", "loadgen", "linux", "rocky", "9", "Standard 4vCPU 8GB",
         {"vm_name": "loadgen1"}),
        ("loadgen2", "10.200.157.108", "loadgen", "linux", "rocky", "9", "Standard 4vCPU 8GB",
         {"vm_name": "loadgen2"}),
    ]
    srv_map = {}
    for hostname, ip, role, os_fam, os_vendor, os_major, hw_name, infra_ref in servers_spec:
        srv = session.query(ServerORM).filter(ServerORM.hostname == hostname).first()
        if not srv:
            srv = ServerORM(
                hostname=hostname, ip_address=ip,
                role=ServerRole(role), os_family=OSFamily(os_fam),
                os_vendor_family=os_vendor, os_major_ver=os_major,
                lab_id=lab.id,
                hardware_profile_id=hw_map[hw_name].id,
                server_infra_type=ServerInfraType.mock_vm,
                server_infra_ref=infra_ref,
            )
            session.add(srv)
            session.flush()
            print(f"Created server: {hostname} (ID={srv.id}, role={role})")
        srv_map[hostname] = srv

    # Set default loadgens
    if srv_map.get("srv-rocky1") and srv_map.get("loadgen1"):
        srv_map["srv-rocky1"].default_loadgen_id = srv_map["loadgen1"].id
    if srv_map.get("srv-rocky2") and srv_map.get("loadgen2"):
        srv_map["srv-rocky2"].default_loadgen_id = srv_map["loadgen2"].id
    session.flush()

    # --- Agents ---
    agents_spec = [
        ("CrowdStrike", "CrowdStrike Inc.", AgentType.edr, [
            ("rhel|rocky|centos", "bash", "falcon-sensor*", "sudo /opt/CrowdStrike/falconctl -g --version"),
            ("windows", "powershell", "CrowdStrike*", "(Get-ItemProperty 'HKLM:\\SOFTWARE\\CrowdStrike\\*').Version"),
        ]),
        ("Tanium", "Tanium Inc.", AgentType.monitoring, [
            ("rhel|rocky|centos", "bash", "TaniumClient*", "rpm -q TaniumClient"),
            ("windows", "powershell", "Tanium*", "(Get-Service TaniumClient).DisplayName"),
        ]),
        ("Thales CTE", "Thales Group", AgentType.dlp, [
            ("rhel|rocky|centos", "bash", "vorvos*", "voradmin -v"),
            ("windows", "powershell", "VorvosAgent*", "voradmin -v"),
        ]),
        ("PkWare", "PKWARE Inc.", AgentType.dlp, [
            ("rhel|rocky|centos", "bash", "pkware*", "pkzip --version"),
            ("windows", "powershell", "PKWARE*", "pkzip --version"),
        ]),
        ("Guardium", "IBM", AgentType.monitoring, [
            ("rhel|rocky|centos", "bash", "guardium*", "/usr/local/guardium/guard_setup -v"),
            ("windows", "powershell", "GuardiumAgent*", "guard_setup -v"),
        ]),
    ]
    agent_map = {}
    for name, vendor, atype, rules in agents_spec:
        agent = session.query(AgentORM).filter(AgentORM.name == name).first()
        if not agent:
            agent = AgentORM(name=name, vendor=vendor, agent_type=atype, is_active=True)
            session.add(agent)
            session.flush()
            for os_regex, cmd_type, service_regex, version_cmd in rules:
                session.add(AgentDetectionRuleORM(
                    agent_id=agent.id, os_regex=os_regex, cmd_type=cmd_type,
                    service_regex=service_regex, version_cmd=version_cmd,
                ))
            session.flush()
            print(f"Created agent: {name} (ID={agent.id}) with {len(rules)} detection rules")
        agent_map[name] = agent

    # --- Agent Sets (Subgroup Definitions) ---
    sets_spec = [
        ("CrowdStrike Only", ["CrowdStrike"]),
        ("Tanium Only", ["Tanium"]),
        ("CrowdStrike + Tanium", ["CrowdStrike", "Tanium"]),
        ("CS + Tanium + PkWare", ["CrowdStrike", "Tanium", "PkWare"]),
        ("CS + Tanium + Thales CTE", ["CrowdStrike", "Tanium", "Thales CTE"]),
        ("CS + Tanium + Guardium", ["CrowdStrike", "Tanium", "Guardium"]),
    ]
    sgdef_map = {}
    for name, agent_names in sets_spec:
        sgdef = session.query(SubgroupDefinitionORM).filter(SubgroupDefinitionORM.name == name).first()
        if not sgdef:
            sgdef = SubgroupDefinitionORM(name=name)
            session.add(sgdef)
            session.flush()
            for aname in agent_names:
                if aname in agent_map:
                    session.add(SubgroupAgentORM(subgroup_def_id=sgdef.id, agent_id=agent_map[aname].id))
            session.flush()
            print(f"Created agent set: {name} (ID={sgdef.id}) — agents: {', '.join(agent_names)}")
        sgdef_map[name] = sgdef

    session.flush()

    # --- Fake snapshots + root_snapshot_id for target servers ---
    # Create root snapshots for each target so they appear as "ready"
    target_servers = [s for s in srv_map.values() if s.role == ServerRole.target]
    root_snaps = {}
    for srv in target_servers:
        existing_root = session.query(SnapshotORM).filter(
            SnapshotORM.server_id == srv.id,
            SnapshotORM.name.like(f"root-%"),
            SnapshotORM.is_archived == False,
        ).first()
        if existing_root:
            root_snaps[srv.id] = existing_root
            continue

        root_snap = SnapshotORM(
            name=f"root-{srv.hostname}",
            description=f"Root OS snapshot for {srv.hostname}",
            server_id=srv.id,
            provider_snapshot_id=f"mock-root-{srv.id}",
            provider_ref={"snapshot_name": f"root-{srv.hostname}", "snapshot_id": f"mock-root-{srv.id}"},
            is_baseline=True,
        )
        session.add(root_snap)
        session.flush()
        srv.root_snapshot_id = root_snap.id
        root_snaps[srv.id] = root_snap
        print(f"Created root snapshot: root-{srv.hostname} (ID={root_snap.id}) on {srv.hostname}")

    session.flush()

    # --- Snapshot baselines (OS Level groups) for each target ---
    for srv in target_servers:
        existing_bl = session.query(SnapshotBaselineORM).filter(
            SnapshotBaselineORM.server_id == srv.id,
        ).first()
        if existing_bl:
            continue

        bl = SnapshotBaselineORM(
            server_id=srv.id,
            snapshot_id=root_snaps[srv.id].id,
            name=f"Clean OS {srv.hostname}",
            description=f"Clean OS state for {srv.hostname}",
        )
        session.add(bl)
        session.flush()
        print(f"Created snapshot baseline: {bl.name} (ID={bl.id})")

        # Create subgroup instances (SnapshotGroupORM) for CrowdStrike Only
        cs_def = sgdef_map.get("CrowdStrike Only")
        if cs_def:
            sg = SnapshotGroupORM(
                baseline_id=bl.id,
                subgroup_def_id=cs_def.id,
                name="CrowdStrike Only",
                description="CrowdStrike-only agent set",
            )
            session.add(sg)
            session.flush()
            print(f"  Created subgroup instance: {sg.name} (ID={sg.id})")

    session.flush()

    # --- Scenario for baseline test ---
    scenario = session.query(ScenarioORM).filter(ScenarioORM.name == "Seed Baseline Scenario").first()
    if not scenario:
        # Need a package group for the scenario — create a minimal one if needed
        from orchestrator.models.orm import PackageGroupORM
        pg = session.query(PackageGroupORM).first()
        if not pg:
            pg = PackageGroupORM(name="Seed-JMeter", description="Seed JMeter package group")
            session.add(pg)
            session.flush()

        scenario = ScenarioORM(
            name="Seed Baseline Scenario",
            lab_id=lab.id,
            template_type=TemplateType.server_steady,
            has_base_phase=True,
            has_initial_phase=True,
            load_generator_package_grp_id=pg.id,
        )
        session.add(scenario)
        session.flush()
        print(f"Created scenario: {scenario.name} (ID={scenario.id})")

    # --- Completed baseline test run ---
    from datetime import datetime, timedelta
    existing_baseline_test = session.query(BaselineTestRunORM).filter(
        BaselineTestRunORM.test_type == BaselineTestType.new_baseline,
        BaselineTestRunORM.state == BaselineTestState.completed,
    ).first()

    if not existing_baseline_test and len(target_servers) >= 2:
        loadgens = [s for s in srv_map.values() if s.role == ServerRole.loadgen]
        lps = session.query(LoadProfileORM).all()

        baseline_test = BaselineTestRunORM(
            name="Seed Baseline — OS Level",
            description="Auto-seeded completed baseline for CLI testing",
            lab_id=lab.id,
            scenario_id=scenario.id,
            test_type=BaselineTestType.new_baseline,
            state=BaselineTestState.completed,
            cycle_count=2,
            current_cycle=2,
            started_at=datetime.utcnow() - timedelta(hours=3),
            completed_at=datetime.utcnow() - timedelta(hours=1),
        )
        session.add(baseline_test)
        session.flush()
        print(f"Created completed baseline test: #{baseline_test.id}")

        # Link load profiles
        for lp in lps:
            session.add(BaselineTestRunLoadProfileORM(
                baseline_test_run_id=baseline_test.id,
                load_profile_id=lp.id,
                duration_sec=300,
                ramp_up_sec=60,
            ))
        session.flush()

        # Add targets + execution results + profile data
        for i, srv in enumerate(target_servers[:2]):
            lg = loadgens[min(i, len(loadgens) - 1)]
            root_snap = root_snaps[srv.id]

            target_orm = BaselineTestRunTargetORM(
                baseline_test_run_id=baseline_test.id,
                target_id=srv.id,
                loadgenerator_id=lg.id,
                partner_id=lg.id,
                test_snapshot_id=root_snap.id,
                state=BaselineTargetState.completed,
                os_kind=srv.os_vendor_family,
                os_major_ver=srv.os_major_ver,
            )
            session.add(target_orm)
            session.flush()

            for lp in lps:
                for cycle in range(1, 3):
                    # Execution result
                    session.add(BaselineExecutionResultORM(
                        baseline_test_run_id=baseline_test.id,
                        server_id=srv.id,
                        load_profile_id=lp.id,
                        cycle=cycle,
                        status="completed",
                        thread_count=50 + i * 10,
                        cpu_avg=35.0 + i * 5 + cycle * 2,
                        cpu_p50=34.0 + i * 5,
                        cpu_p95=42.0 + i * 5,
                        cpu_min=20.0,
                        cpu_max=55.0 + i * 5,
                        mem_avg=2048.0 + i * 512,
                        jtl_total_requests=50000,
                        jtl_total_errors=10,
                        jtl_success_rate_pct=99.98,
                        started_at=datetime.utcnow() - timedelta(hours=2),
                        completed_at=datetime.utcnow() - timedelta(hours=1, minutes=30),
                    ))

                    # Calibration result
                    session.add(CalibrationResultORM(
                        baseline_test_run_id=baseline_test.id,
                        server_id=srv.id,
                        os_type=srv.os_family,
                        load_profile_id=lp.id,
                        thread_count=50 + i * 10,
                        status="completed",
                        phase="completed",
                    ))

                    # Profile data on root snapshot (so compare tests can find baseline data)
                    existing_pd = session.query(SnapshotProfileDataORM).filter(
                        SnapshotProfileDataORM.snapshot_id == root_snap.id,
                        SnapshotProfileDataORM.load_profile_id == lp.id,
                        SnapshotProfileDataORM.cycle == cycle,
                    ).first()
                    if not existing_pd:
                        session.add(SnapshotProfileDataORM(
                            snapshot_id=root_snap.id,
                            load_profile_id=lp.id,
                            cycle=cycle,
                            thread_count=50 + i * 10,
                            stats_summary={
                                "cpu_avg": 35.0 + i * 5 + cycle * 2,
                                "mem_avg": 2048.0 + i * 512,
                            },
                        ))

        session.flush()
        print(f"  Added {len(target_servers[:2])} targets with execution results and profile data")

    session.commit()
    print("\nSeed complete!")
    print(f"  Lab: {lab.name} (hypervisor_type=mock)")
    print(f"  Servers: {len(srv_map)} ({sum(1 for s in srv_map.values() if s.role == ServerRole.target)} targets, "
          f"{sum(1 for s in srv_map.values() if s.role == ServerRole.loadgen)} loadgens)")
    print(f"  Agents: {len(agent_map)}")
    print(f"  Agent Sets: {len(sgdef_map)}")
    print(f"  Load Profiles: {len(lp_specs)}")
    print(f"  Root snapshots: {len(root_snaps)}")
    if existing_baseline_test:
        print(f"  Baseline test: #{existing_baseline_test.id} (already existed)")
    else:
        print(f"  Baseline test: created with 2 targets, 3 LPs, 2 cycles")


def main():
    parser = argparse.ArgumentParser(description="Seed database with dummy data for runbook screenshots")
    parser.add_argument("--clean", action="store_true", help="Delete all existing data first")
    args = parser.parse_args()

    from orchestrator.models.database import SessionLocal, init_db
    from orchestrator.config.settings import load_config

    config_path = os.environ.get("ORCH_CONFIG") or os.path.join(REPO_ROOT, "orchestrator", "config", "orchestrator.yaml")
    config = load_config(config_path)
    init_db(config.database.url)

    # Auto-create tables for SQLite (development)
    if "sqlite" in config.database.url:
        from orchestrator.models.database import engine, Base
        from orchestrator.models import orm as _  # noqa: register all models
        Base.metadata.create_all(engine)

    session = SessionLocal()
    try:
        seed(session, clean=args.clean)
    finally:
        session.close()


if __name__ == "__main__":
    main()
