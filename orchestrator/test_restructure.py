#!/usr/bin/env python3
"""Local verification script for baseline test restructuring.

Tests ORM models, API schemas, and endpoint logic using SQLite in-memory.
No external database required.

Usage:
    cd orchestrator
    python test_restructure.py
"""

import sys
import os
import traceback

# Add src to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "src"))

from datetime import datetime

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

# --- Step 1: Test ORM model imports ---
print("=" * 60)
print("STEP 1: Testing imports")
print("=" * 60)

from orchestrator.models.database import Base
from orchestrator.models.enums import (
    BaselineTargetState,
    BaselineTestState,
    BaselineTestType,
    ExecutionMode,
    HypervisorType,
    OSFamily,
    ServerInfraType,
    TemplateType,
)
from orchestrator.models.orm import (
    BaselineTestRunLoadProfileORM,
    BaselineTestRunORM,
    BaselineTestRunTargetORM,
    LabORM,
    LoadProfileORM,
    PackageGroupORM,
    ScenarioORM,
    ServerORM,
    HardwareProfileORM,
    SnapshotORM,
    SnapshotBaselineORM,
    SnapshotGroupORM,
)

print("  [OK] All ORM imports successful")

from orchestrator.api.schemas import (
    BaselineTestRunCreateV2,
    BaselineTestRunLoadProfileEntry,
    BaselineTestRunLoadProfileResponse,
    BaselineTestRunResponse,
    BaselineTestRunTargetEntryV2,
    BaselineTestRunTargetResponse,
    BaselineTestRunUpdate,
)

print("  [OK] All schema imports successful")


# --- Step 2: Create in-memory SQLite database ---
print("\n" + "=" * 60)
print("STEP 2: Creating in-memory database + tables")
print("=" * 60)

engine = create_engine("sqlite:///:memory:", echo=False)
Base.metadata.create_all(engine)
SessionLocal = sessionmaker(bind=engine)

# Verify the new columns exist in SQLite
with engine.connect() as conn:
    # baseline_test_runs columns
    cols = conn.execute(text("PRAGMA table_info(baseline_test_runs)")).fetchall()
    col_names = {c[1] for c in cols}
    for required in ["name", "description", "parent_run_id"]:
        assert required in col_names, f"Missing column: baseline_test_runs.{required}"
    print(f"  [OK] baseline_test_runs: {len(cols)} columns including name, description, parent_run_id")

    # baseline_test_run_targets columns
    cols = conn.execute(text("PRAGMA table_info(baseline_test_run_targets)")).fetchall()
    col_names = {c[1] for c in cols}
    for required in ["state", "error_message", "current_load_profile_id"]:
        assert required in col_names, f"Missing column: baseline_test_run_targets.{required}"
    print(f"  [OK] baseline_test_run_targets: {len(cols)} columns including state, error_message, current_load_profile_id")

    # baseline_test_run_load_profiles columns
    cols = conn.execute(text("PRAGMA table_info(baseline_test_run_load_profiles)")).fetchall()
    col_names = {c[1] for c in cols}
    for required in ["duration_sec", "ramp_up_sec"]:
        assert required in col_names, f"Missing column: baseline_test_run_load_profiles.{required}"
    print(f"  [OK] baseline_test_run_load_profiles: {len(cols)} columns including duration_sec, ramp_up_sec")


# --- Step 3: Seed prerequisite data ---
print("\n" + "=" * 60)
print("STEP 3: Seeding test data")
print("=" * 60)

session = SessionLocal()

# Package group (required for lab)
pkg_group = PackageGroupORM(name="jmeter-5.6", description="JMeter")
session.add(pkg_group)
session.flush()

# Hardware profile
hw = HardwareProfileORM(
    name="test-hw", cpu_count=4, memory_gb=8.0,
    disk_type="ssd", disk_size_gb=100.0,
)
session.add(hw)
session.flush()

# Lab
lab = LabORM(
    name="test-lab",
    jmeter_package_grpid=pkg_group.id,
    loadgen_snapshot_id=1,  # placeholder
    hypervisor_type=HypervisorType.vsphere,
    hypervisor_manager_url="https://vcenter.local",
    hypervisor_manager_port=443,
    execution_mode=ExecutionMode.baseline_compare,
)
session.add(lab)
session.flush()
print(f"  [OK] Lab created: id={lab.id}, name={lab.name}, mode={lab.execution_mode.value}")

# Servers (target + loadgen)
target_srv = ServerORM(
    hostname="target-01", ip_address="10.0.0.1",
    os_family=OSFamily.linux, lab_id=lab.id,
    hardware_profile_id=hw.id,
    server_infra_type=ServerInfraType.vsphere_vm,
    server_infra_ref={"vm_id": "vm-100"},
    default_loadgen_id=None,  # will set after creating loadgen
)
session.add(target_srv)
session.flush()

loadgen_srv = ServerORM(
    hostname="loadgen-01", ip_address="10.0.0.2",
    os_family=OSFamily.linux, lab_id=lab.id,
    hardware_profile_id=hw.id,
    server_infra_type=ServerInfraType.vsphere_vm,
    server_infra_ref={"vm_id": "vm-200"},
)
session.add(loadgen_srv)
session.flush()

target_srv.default_loadgen_id = loadgen_srv.id
session.flush()

target_srv2 = ServerORM(
    hostname="target-02", ip_address="10.0.0.3",
    os_family=OSFamily.linux, lab_id=lab.id,
    hardware_profile_id=hw.id,
    server_infra_type=ServerInfraType.vsphere_vm,
    server_infra_ref={"vm_id": "vm-300"},
    default_loadgen_id=loadgen_srv.id,
)
session.add(target_srv2)
session.flush()
print(f"  [OK] Servers: target-01 (id={target_srv.id}), target-02 (id={target_srv2.id}), loadgen-01 (id={loadgen_srv.id})")

# Load profiles
lp_low = LoadProfileORM(
    name="low", target_cpu_range_min=20, target_cpu_range_max=40,
    duration_sec=300, ramp_up_sec=30,
)
lp_med = LoadProfileORM(
    name="medium", target_cpu_range_min=40, target_cpu_range_max=60,
    duration_sec=600, ramp_up_sec=60,
)
session.add_all([lp_low, lp_med])
session.flush()
print(f"  [OK] Load profiles: low (id={lp_low.id}), medium (id={lp_med.id})")

# Snapshots (minimal — for snapshot references)
snap1 = SnapshotORM(
    name="clean-os-target01", server_id=target_srv.id,
    provider_snapshot_id="snap-001", provider_ref={"id": "snap-001"},
)
snap2 = SnapshotORM(
    name="clean-os-target02", server_id=target_srv2.id,
    provider_snapshot_id="snap-002", provider_ref={"id": "snap-002"},
)
session.add_all([snap1, snap2])
session.flush()
print(f"  [OK] Snapshots: snap1 (id={snap1.id}), snap2 (id={snap2.id})")

session.commit()


# --- Step 4: Test V2 Create (auto-scenario, multi-target, duration overrides) ---
print("\n" + "=" * 60)
print("STEP 4: Testing BaselineTestRunORM creation (V2 flow)")
print("=" * 60)

# Simulate what the V2 endpoint does: auto-create scenario, create run with new fields
auto_scenario = ScenarioORM(
    name="auto_test_20260317_120000",
    lab_id=lab.id,
    template_type=TemplateType.server_normal,
    has_base_phase=True,
    has_initial_phase=False,
    has_dbtest=False,
    load_generator_package_grp_id=pkg_group.id,
)
session.add(auto_scenario)
session.flush()
print(f"  [OK] Auto scenario created: id={auto_scenario.id}, name={auto_scenario.name}")

# Create test run with new fields (name, description)
test_run = BaselineTestRunORM(
    name="Win2022 CrowdStrike v7.18 baseline",
    description="Initial baseline capture for CrowdStrike v7.18 on Windows Server 2022",
    lab_id=lab.id,
    scenario_id=auto_scenario.id,
    test_type=BaselineTestType.new_baseline,
    parent_run_id=None,
)
session.add(test_run)
session.flush()
print(f"  [OK] Test run created: id={test_run.id}, name='{test_run.name}'")
assert test_run.name == "Win2022 CrowdStrike v7.18 baseline"
assert test_run.parent_run_id is None

# Add targets with per-target state
t1 = BaselineTestRunTargetORM(
    baseline_test_run_id=test_run.id,
    target_id=target_srv.id,
    loadgenerator_id=loadgen_srv.id,
    partner_id=loadgen_srv.id,
    test_snapshot_id=snap1.id,
)
t2 = BaselineTestRunTargetORM(
    baseline_test_run_id=test_run.id,
    target_id=target_srv2.id,
    loadgenerator_id=loadgen_srv.id,
    partner_id=loadgen_srv.id,
    test_snapshot_id=snap2.id,
)
session.add_all([t1, t2])
session.flush()
print(f"  [OK] Targets created: t1.state={t1.state.value}, t2.state={t2.state.value}")
assert t1.state == BaselineTargetState.pending
assert t2.state == BaselineTargetState.pending
assert t1.error_message is None
assert t1.current_load_profile_id is None

# Add load profiles with duration overrides
lpl1 = BaselineTestRunLoadProfileORM(
    baseline_test_run_id=test_run.id,
    load_profile_id=lp_low.id,
    duration_sec=120,   # override: 120s instead of LP default 300s
    ramp_up_sec=None,   # NULL = use LP default 30s
)
lpl2 = BaselineTestRunLoadProfileORM(
    baseline_test_run_id=test_run.id,
    load_profile_id=lp_med.id,
    duration_sec=None,   # NULL = use LP default 600s
    ramp_up_sec=45,      # override: 45s instead of LP default 60s
)
session.add_all([lpl1, lpl2])
session.flush()
print(f"  [OK] Load profile links: lpl1 duration_sec={lpl1.duration_sec} (override 120), lpl2 ramp_up_sec={lpl2.ramp_up_sec} (override 45)")
assert lpl1.duration_sec == 120
assert lpl1.ramp_up_sec is None
assert lpl2.duration_sec is None
assert lpl2.ramp_up_sec == 45

session.commit()


# --- Step 5: Test duration override resolution (like _load_context) ---
print("\n" + "=" * 60)
print("STEP 5: Testing duration override resolution")
print("=" * 60)

lp_links = session.query(BaselineTestRunLoadProfileORM).filter(
    BaselineTestRunLoadProfileORM.baseline_test_run_id == test_run.id,
).all()

duration_overrides = {}
for lpl in lp_links:
    lp = session.get(LoadProfileORM, lpl.load_profile_id)
    duration_overrides[lp.id] = (
        lpl.duration_sec if lpl.duration_sec is not None else lp.duration_sec,
        lpl.ramp_up_sec if lpl.ramp_up_sec is not None else lp.ramp_up_sec,
    )

print(f"  Duration overrides: {duration_overrides}")
# lp_low: duration override 120, ramp_up use default 30
assert duration_overrides[lp_low.id] == (120, 30), f"Expected (120, 30), got {duration_overrides[lp_low.id]}"
# lp_med: duration use default 600, ramp_up override 45
assert duration_overrides[lp_med.id] == (600, 45), f"Expected (600, 45), got {duration_overrides[lp_med.id]}"
print("  [OK] Duration overrides resolved correctly")


# --- Step 6: Test per-target state transitions ---
print("\n" + "=" * 60)
print("STEP 6: Testing per-target state transitions")
print("=" * 60)

# Simulate state machine: setting_up -> calibrating -> failed (for t2)
t1.state = BaselineTargetState.setting_up
t2.state = BaselineTargetState.setting_up
session.commit()
print(f"  Both targets -> setting_up: t1={t1.state.value}, t2={t2.state.value}")

t1.state = BaselineTargetState.calibrating
t2.state = BaselineTargetState.failed
t2.error_message = "Emulator unreachable on 10.0.0.3:8080"
session.commit()
print(f"  t1 -> calibrating, t2 -> failed: t1={t1.state.value}, t2={t2.state.value}")
assert t2.error_message == "Emulator unreachable on 10.0.0.3:8080"

# Filter out failed targets (like execution engine does)
active_targets = [t for t in [t1, t2] if t.state != BaselineTargetState.failed]
assert len(active_targets) == 1
assert active_targets[0].target_id == target_srv.id
print(f"  [OK] Active targets after filtering: {len(active_targets)} (target-01 only)")

t1.state = BaselineTargetState.executing
t1.current_load_profile_id = lp_low.id
session.commit()
print(f"  t1 -> executing, current_lp={lp_low.name}")

t1.state = BaselineTargetState.completed
session.commit()
print(f"  t1 -> completed")
print("  [OK] Per-target state transitions work correctly")


# --- Step 7: Test Pydantic response serialization ---
print("\n" + "=" * 60)
print("STEP 7: Testing Pydantic response serialization")
print("=" * 60)

session.refresh(test_run)

# Test target response
tr = BaselineTestRunTargetResponse.model_validate(t1)
print(f"  Target response: state={tr.state}, error_message={tr.error_message}, current_lp_id={tr.current_load_profile_id}")
assert tr.state == BaselineTargetState.completed
assert tr.current_load_profile_id == lp_low.id

# Test target 2 (failed)
tr2 = BaselineTestRunTargetResponse.model_validate(t2)
print(f"  Target2 response: state={tr2.state}, error_message='{tr2.error_message}'")
assert tr2.state == BaselineTargetState.failed
assert "Emulator unreachable" in tr2.error_message

# Test LP link response
lplr = BaselineTestRunLoadProfileResponse.model_validate(lpl1)
print(f"  LP link response: lp_id={lplr.load_profile_id}, duration_sec={lplr.duration_sec}, ramp_up_sec={lplr.ramp_up_sec}")
assert lplr.duration_sec == 120
assert lplr.ramp_up_sec is None

# Test full run response (with nested targets + load_profiles)
rr = BaselineTestRunResponse.model_validate(test_run)
print(f"  Run response: id={rr.id}, name='{rr.name}', targets={len(rr.targets)}, load_profiles={len(rr.load_profiles)}")
assert rr.name == "Win2022 CrowdStrike v7.18 baseline"
assert rr.parent_run_id is None
assert len(rr.targets) == 2
assert len(rr.load_profiles) == 2
# Check target states in response
states = {t.target_id: t.state for t in rr.targets}
assert states[target_srv.id] == BaselineTargetState.completed
assert states[target_srv2.id] == BaselineTargetState.failed
print("  [OK] Pydantic serialization works correctly with all new fields")


# --- Step 8: Test parent_run relationship (compare mode) ---
print("\n" + "=" * 60)
print("STEP 8: Testing parent_run relationship (compare mode)")
print("=" * 60)

# Mark original run as completed
test_run.state = BaselineTestState.completed
session.commit()

# Create a compare run referencing the parent
compare_run = BaselineTestRunORM(
    name="Compare after CrowdStrike upgrade to v7.19",
    description="Compare against baseline from v7.18",
    lab_id=lab.id,
    scenario_id=test_run.scenario_id,  # reuse parent scenario
    test_type=BaselineTestType.compare,
    parent_run_id=test_run.id,
)
session.add(compare_run)
session.flush()
print(f"  Compare run created: id={compare_run.id}, parent_run_id={compare_run.parent_run_id}")

# Verify relationship
assert compare_run.parent_run is not None
assert compare_run.parent_run.id == test_run.id
assert compare_run.parent_run.name == "Win2022 CrowdStrike v7.18 baseline"
print(f"  [OK] parent_run relationship: {compare_run.parent_run.name}")

# Verify child_runs backref
session.refresh(test_run)
child_runs = test_run.child_runs
assert len(child_runs) == 1
assert child_runs[0].id == compare_run.id
print(f"  [OK] child_runs backref: {len(child_runs)} child run(s)")

# Copy load profiles from parent (like V2 endpoint does for compare mode)
parent_lp_links = session.query(BaselineTestRunLoadProfileORM).filter(
    BaselineTestRunLoadProfileORM.baseline_test_run_id == test_run.id,
).all()
for plpl in parent_lp_links:
    session.add(BaselineTestRunLoadProfileORM(
        baseline_test_run_id=compare_run.id,
        load_profile_id=plpl.load_profile_id,
        duration_sec=plpl.duration_sec,
        ramp_up_sec=plpl.ramp_up_sec,
    ))
session.flush()

compare_lps = session.query(BaselineTestRunLoadProfileORM).filter(
    BaselineTestRunLoadProfileORM.baseline_test_run_id == compare_run.id,
).all()
assert len(compare_lps) == 2
print(f"  [OK] Copied {len(compare_lps)} load profile links from parent (including overrides)")

# Serialize compare run
session.commit()
session.refresh(compare_run)
crr = BaselineTestRunResponse.model_validate(compare_run)
assert crr.parent_run_id == test_run.id
assert len(crr.load_profiles) == 2
print(f"  [OK] Compare run serializes correctly: parent_run_id={crr.parent_run_id}")


# --- Step 9: Test V2 schema validation ---
print("\n" + "=" * 60)
print("STEP 9: Testing V2 Pydantic schema validation")
print("=" * 60)

# Valid create request
v2_req = BaselineTestRunCreateV2(
    name="Test baseline",
    template_type=TemplateType.server_normal,
    test_type=BaselineTestType.new_baseline,
    targets=[
        BaselineTestRunTargetEntryV2(server_id=1, test_snapshot_id=1),
        BaselineTestRunTargetEntryV2(server_id=2, test_snapshot_id=2, loadgenerator_id=3),
    ],
    load_profiles=[
        BaselineTestRunLoadProfileEntry(load_profile_id=1, duration_sec=120),
        BaselineTestRunLoadProfileEntry(load_profile_id=2),
    ],
)
print(f"  [OK] V2 create request valid: name='{v2_req.name}', {len(v2_req.targets)} targets, {len(v2_req.load_profiles)} LPs")

# Validate duration constraints
try:
    bad_req = BaselineTestRunLoadProfileEntry(load_profile_id=1, duration_sec=0)
    print("  [FAIL] Should have rejected duration_sec=0")
    sys.exit(1)
except Exception as e:
    print(f"  [OK] Correctly rejected duration_sec=0: {type(e).__name__}")

# Update schema
upd = BaselineTestRunUpdate(name="Updated name")
assert upd.name == "Updated name"
assert upd.description is None
print(f"  [OK] Update schema: name='{upd.name}', description={upd.description}")


# --- Step 10: Test cascade delete ---
print("\n" + "=" * 60)
print("STEP 10: Testing cascade delete (state=created only)")
print("=" * 60)

# Create a run in "created" state to delete
del_run = BaselineTestRunORM(
    name="To be deleted",
    lab_id=lab.id,
    scenario_id=auto_scenario.id,
    test_type=BaselineTestType.new_baseline,
)
session.add(del_run)
session.flush()
del_run_id = del_run.id

# Add target + LP
session.add(BaselineTestRunTargetORM(
    baseline_test_run_id=del_run.id,
    target_id=target_srv.id,
    loadgenerator_id=loadgen_srv.id,
    partner_id=loadgen_srv.id,
    test_snapshot_id=snap1.id,
))
session.add(BaselineTestRunLoadProfileORM(
    baseline_test_run_id=del_run.id,
    load_profile_id=lp_low.id,
))
session.commit()
print(f"  Created run id={del_run_id} with 1 target + 1 LP")

# Delete it
session.delete(del_run)
session.commit()

# Verify cascade
remaining_targets = session.query(BaselineTestRunTargetORM).filter(
    BaselineTestRunTargetORM.baseline_test_run_id == del_run_id,
).count()
remaining_lps = session.query(BaselineTestRunLoadProfileORM).filter(
    BaselineTestRunLoadProfileORM.baseline_test_run_id == del_run_id,
).count()
assert remaining_targets == 0
assert remaining_lps == 0
print(f"  [OK] Cascade delete: targets={remaining_targets}, LPs={remaining_lps}")


# --- Done ---
session.close()
print("\n" + "=" * 60)
print("ALL TESTS PASSED")
print("=" * 60)
