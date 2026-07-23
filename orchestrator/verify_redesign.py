#!/usr/bin/env python3
"""Verification script for state machine redesign.

Checks every requirement from STATE_MACHINE_REDESIGN.md against the actual code.
Run from the orchestrator/ directory:
    python verify_redesign.py
"""

import sys
import os
import importlib
import inspect

# Add src to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "src"))

PASS = 0
FAIL = 0

def check(description, condition, detail=""):
    global PASS, FAIL
    if condition:
        print(f"  [PASS] {description}")
        PASS += 1
    else:
        print(f"  [FAIL] {description}")
        if detail:
            print(f"         {detail}")
        FAIL += 1


def section(title):
    print(f"\n{'='*60}")
    print(f"  {title}")
    print(f"{'='*60}")


# ============================================================
# 1. Imports
# ============================================================
section("1. Module Imports")

try:
    from orchestrator.models.enums import BaselineTestState, BaselineTargetState, BaselineTestType
    check("enums.py imports", True)
except Exception as e:
    check("enums.py imports", False, str(e))

try:
    from orchestrator.core.baseline_state_machine import (
        BASELINE_TRANSITIONS, RETRY_RESUME_STATE, transition, fail,
        update_current_profile, update_current_cycle,
    )
    check("baseline_state_machine.py imports", True)
except Exception as e:
    check("baseline_state_machine.py imports", False, str(e))

try:
    from orchestrator.core.baseline_orchestrator import BaselineOrchestrator
    check("baseline_orchestrator.py imports", True)
except Exception as e:
    check("baseline_orchestrator.py imports", False, str(e))

try:
    from orchestrator.core.baseline_execution import ExecutionResult, wait_for_ssh
    check("baseline_execution.py imports", True)
except Exception as e:
    check("baseline_execution.py imports", False, str(e))

try:
    from orchestrator.api.schemas import (
        BaselineTestRunCreate, BaselineTestRunCreateV2,
        BaselineTestRunResponse, SnapshotProfileDataResponse,
        ComparisonResultResponse,
    )
    check("schemas.py imports", True)
except Exception as e:
    check("schemas.py imports", False, str(e))

try:
    from orchestrator.models.orm import (
        BaselineTestRunORM, BaselineTestRunTargetORM,
        SnapshotProfileDataORM, ComparisonResultORM,
    )
    check("orm.py imports", True)
except Exception as e:
    check("orm.py imports", False, str(e))


# ============================================================
# 2. Enums — Section 5
# ============================================================
section("2. BaselineTestState Enum (Section 5.1)")

EXPECTED_TEST_STATES = {
    "created", "validating", "deploying_loadgen", "deploying_calibration",
    "calibrating", "generating", "deploying_testing", "executing",
    "storing", "comparing", "completed", "failed", "cancelled",
}
actual_test_states = {s.value for s in BaselineTestState}
check("All 13 test states present", actual_test_states == EXPECTED_TEST_STATES,
      f"Missing: {EXPECTED_TEST_STATES - actual_test_states}, Extra: {actual_test_states - EXPECTED_TEST_STATES}")

OLD_TEST_STATES = {"setting_up", "deploying", "setup_testing"}
check("Old states removed from BaselineTestState",
      OLD_TEST_STATES.isdisjoint(actual_test_states),
      f"Still present: {OLD_TEST_STATES & actual_test_states}")

section("2b. BaselineTargetState Enum (Section 5.2)")

EXPECTED_TARGET_STATES = {
    "pending", "deploying_calibration", "calibrating", "generating",
    "deploying_testing", "executing", "comparing", "storing",
    "completed", "failed", "skipped",
}
actual_target_states = {s.value for s in BaselineTargetState}
check("All 11 target states present", actual_target_states == EXPECTED_TARGET_STATES,
      f"Missing: {EXPECTED_TARGET_STATES - actual_target_states}, Extra: {actual_target_states - EXPECTED_TARGET_STATES}")

check("Old states removed from BaselineTargetState",
      OLD_TEST_STATES.isdisjoint(actual_target_states),
      f"Still present: {OLD_TEST_STATES & actual_target_states}")


# ============================================================
# 3. State Transitions — Section 6
# ============================================================
section("3. State Transitions (Section 6)")

EXPECTED_TRANSITIONS = {
    "created": {"validating", "cancelled"},
    "validating": {"deploying_loadgen", "failed", "cancelled"},
    "deploying_loadgen": {"deploying_calibration", "deploying_testing", "failed", "cancelled"},
    "deploying_calibration": {"calibrating", "failed", "cancelled"},
    "calibrating": {"generating", "failed", "cancelled"},
    "generating": {"deploying_calibration", "deploying_testing", "failed", "cancelled"},
    "deploying_testing": {"executing", "failed", "cancelled"},
    "executing": {"deploying_testing", "storing", "comparing", "failed", "cancelled"},
    "comparing": {"storing", "failed", "cancelled"},
    "storing": {"completed", "failed", "cancelled"},
    "completed": set(),
    "failed": set(),
    "cancelled": set(),
}

for state_val, expected_targets in EXPECTED_TRANSITIONS.items():
    state = BaselineTestState(state_val)
    actual_targets = {s.value for s in BASELINE_TRANSITIONS.get(state, [])}
    check(f"Transitions from '{state_val}'", actual_targets == expected_targets,
          f"Expected: {expected_targets}, Got: {actual_targets}")

check("All states have transition entries",
      set(BASELINE_TRANSITIONS.keys()) == set(BaselineTestState),
      f"Missing: {set(BaselineTestState) - set(BASELINE_TRANSITIONS.keys())}")


# ============================================================
# 4. RETRY_RESUME_STATE — Section 9
# ============================================================
section("4. Retry Resume Mapping (Section 9)")

EXPECTED_RETRY = {
    "validating": "validating",
    "deploying_loadgen": "deploying_loadgen",
    "deploying_calibration": "deploying_calibration",
    "deploying_testing": "deploying_testing",
    "calibrating": "deploying_calibration",
    "executing": "deploying_testing",
    "generating": "generating",
    "comparing": "comparing",
    "storing": "storing",
}

for failed_val, resume_val in EXPECTED_RETRY.items():
    failed_state = BaselineTestState(failed_val)
    expected_resume = BaselineTestState(resume_val)
    actual_resume = RETRY_RESUME_STATE.get(failed_state)
    check(f"Retry {failed_val} -> {resume_val}", actual_resume == expected_resume,
          f"Got: {actual_resume}")

# Every non-terminal state must be in the mapping
NON_TERMINAL = {s for s in BaselineTestState if s.value not in ("completed", "failed", "cancelled")}
check("Every non-terminal state in RETRY_RESUME_STATE",
      NON_TERMINAL == set(RETRY_RESUME_STATE.keys()),
      f"Missing: {NON_TERMINAL - set(RETRY_RESUME_STATE.keys())}")


# ============================================================
# 5. ORM Fields — Section 5.3 + Section 13/18
# ============================================================
section("5. ORM Fields (Sections 5.3, 13, 18)")

# BaselineTestRunORM
check("BaselineTestRunORM.current_cycle exists",
      hasattr(BaselineTestRunORM, "current_cycle"))
check("BaselineTestRunORM.cycle_count exists",
      hasattr(BaselineTestRunORM, "cycle_count"))
check("BaselineTestRunORM.failed_at_state exists",
      hasattr(BaselineTestRunORM, "failed_at_state"))

# SnapshotProfileDataORM
check("SnapshotProfileDataORM.cycle exists",
      hasattr(SnapshotProfileDataORM, "cycle"))

# Check unique constraint name
spd_constraints = [c.name for c in SnapshotProfileDataORM.__table__.constraints
                   if hasattr(c, 'name') and c.name]
check("SnapshotProfileDataORM has uq_snapshot_profile_cycle constraint",
      "uq_snapshot_profile_cycle" in spd_constraints,
      f"Constraints: {spd_constraints}")
check("Old uq_snapshot_profile constraint removed",
      "uq_snapshot_profile" not in spd_constraints)

# ComparisonResultORM
check("ComparisonResultORM.cycle exists",
      hasattr(ComparisonResultORM, "cycle"))
cr_constraints = [c.name for c in ComparisonResultORM.__table__.constraints
                  if hasattr(c, 'name') and c.name]
check("ComparisonResultORM has uq_baseline_comparison_cycle constraint",
      "uq_baseline_comparison_cycle" in cr_constraints,
      f"Constraints: {cr_constraints}")

# ExecutionResult
check("ExecutionResult.cycle field exists",
      "cycle" in [f.name for f in ExecutionResult.__dataclass_fields__.values()]
      if hasattr(ExecutionResult, '__dataclass_fields__')
      else hasattr(ExecutionResult, 'cycle'))


# ============================================================
# 6. Schemas — Section 7 (API)
# ============================================================
section("6. API Schemas (Step 7)")

# BaselineTestRunCreate
check("BaselineTestRunCreate has cycle_count",
      "cycle_count" in BaselineTestRunCreate.model_fields)

# BaselineTestRunCreateV2
check("BaselineTestRunCreateV2 has cycle_count",
      "cycle_count" in BaselineTestRunCreateV2.model_fields)

# BaselineTestRunResponse
check("BaselineTestRunResponse has current_cycle",
      "current_cycle" in BaselineTestRunResponse.model_fields)
check("BaselineTestRunResponse has cycle_count",
      "cycle_count" in BaselineTestRunResponse.model_fields)
check("BaselineTestRunResponse has failed_at_state",
      "failed_at_state" in BaselineTestRunResponse.model_fields)

# SnapshotProfileDataResponse
check("SnapshotProfileDataResponse has cycle",
      "cycle" in SnapshotProfileDataResponse.model_fields)

# ComparisonResultResponse
check("ComparisonResultResponse has cycle",
      "cycle" in ComparisonResultResponse.model_fields)


# ============================================================
# 7. Orchestrator Methods — Section 8 (What Each State Does)
# ============================================================
section("7. Orchestrator Methods (Section 8)")

EXPECTED_METHODS = [
    "_do_validation",
    "_do_deploying_loadgen",
    "_do_deploying_calibration",
    "_do_calibration",
    "_do_generation",
    "_do_deploying_testing",
    "_do_execution",
    "_do_comparison",
    "_do_storing",
]

for method_name in EXPECTED_METHODS:
    check(f"BaselineOrchestrator.{method_name} exists",
          hasattr(BaselineOrchestrator, method_name))

# Removed methods
REMOVED_METHODS = ["_do_setup", "_do_deploying", "_do_setup_testing"]
for method_name in REMOVED_METHODS:
    check(f"Removed: BaselineOrchestrator.{method_name}",
          not hasattr(BaselineOrchestrator, method_name))

# Removed class attributes
check("Removed: TARGET_PHASE_ORDER",
      not hasattr(BaselineOrchestrator, "TARGET_PHASE_ORDER"))
check("Removed: TARGET_TO_RUN_STATE",
      not hasattr(BaselineOrchestrator, "TARGET_TO_RUN_STATE"))
check("Removed: target_past_phase",
      not hasattr(BaselineOrchestrator, "target_past_phase"))

# New helpers
NEW_HELPERS = [
    "_next_test_iteration",
    "_next_cal_iteration",
    "_kill_jmeter_all_loadgens",
    "_check_dirty_snapshot",
    "_validate_remote_file",
    "_save_execution_result",
    "_load_single_execution_result",
]
for helper in NEW_HELPERS:
    check(f"BaselineOrchestrator.{helper} exists",
          hasattr(BaselineOrchestrator, helper))

# Preserved helpers
PRESERVED = [
    "_load_context", "_set_target_state", "_sudo_upload",
    "_deploy_calibration_csv", "_deploy_stored_jmx_data",
    "_create_generator_for_template",
    "_setup_pool", "_destroy_pool", "_cleanup_pools",
    "_build_work_extra_properties",
]
for helper in PRESERVED:
    check(f"Preserved: BaselineOrchestrator.{helper}",
          hasattr(BaselineOrchestrator, helper))


# ============================================================
# 8. Iteration Helpers — Section 10
# ============================================================
section("8. Iteration Helpers (Section 10)")

class FakeTestRun:
    def __init__(self, lp_id, cycle, cycle_count):
        self.current_load_profile_id = lp_id
        self.current_cycle = cycle
        self.cycle_count = cycle_count

class FakeLP:
    def __init__(self, id):
        self.id = id

lps = [FakeLP(10), FakeLP(20), FakeLP(30)]

# _next_test_iteration tests
tr = FakeTestRun(10, 1, 3)
result = BaselineOrchestrator._next_test_iteration(tr, lps)
check("next_test: LP=10 C=1/3 -> (10, 2)", result == (10, 2))

tr = FakeTestRun(10, 3, 3)
result = BaselineOrchestrator._next_test_iteration(tr, lps)
check("next_test: LP=10 C=3/3 -> (20, 1)", result == (20, 1))

tr = FakeTestRun(30, 3, 3)
result = BaselineOrchestrator._next_test_iteration(tr, lps)
check("next_test: LP=30 C=3/3 -> None (done)", result is None)

tr = FakeTestRun(20, 1, 1)
result = BaselineOrchestrator._next_test_iteration(tr, lps)
check("next_test: LP=20 C=1/1 -> (30, 1)", result == (30, 1))

tr = FakeTestRun(30, 1, 1)
result = BaselineOrchestrator._next_test_iteration(tr, lps)
check("next_test: LP=30 C=1/1 -> None", result is None)

# _next_cal_iteration tests
tr = FakeTestRun(10, 1, 1)
result = BaselineOrchestrator._next_cal_iteration(tr, lps)
check("next_cal: LP=10 -> 20", result == 20)

tr = FakeTestRun(20, 1, 1)
result = BaselineOrchestrator._next_cal_iteration(tr, lps)
check("next_cal: LP=20 -> 30", result == 30)

tr = FakeTestRun(30, 1, 1)
result = BaselineOrchestrator._next_cal_iteration(tr, lps)
check("next_cal: LP=30 -> None (done)", result is None)


# ============================================================
# 9. State Machine Functions
# ============================================================
section("9. State Machine Functions")

check("fail() saves failed_at_state",
      "failed_at" in inspect.getsource(fail))
check("update_current_cycle() exists and sets current_cycle",
      "current_cycle" in inspect.getsource(update_current_cycle))


# ============================================================
# 10. No Old State References in Baseline Code
# ============================================================
section("10. No Old State References in Baseline Code")

import re

BASELINE_FILES = [
    "src/orchestrator/core/baseline_orchestrator.py",
    "src/orchestrator/core/baseline_state_machine.py",
    "src/orchestrator/api/baseline_test_runs.py",
]

OLD_PATTERNS = [
    r"BaselineTestState\.setting_up",
    r"BaselineTestState\.deploying\b",  # not deploying_loadgen etc
    r"BaselineTestState\.setup_testing",
    r"BaselineTargetState\.setting_up",
    r"BaselineTargetState\.deploying\b",
    r"BaselineTargetState\.setup_testing",
    r"'setting_up'",
    r"'setup_testing'",
]

for filepath in BASELINE_FILES:
    full_path = os.path.join(os.path.dirname(__file__), filepath)
    if not os.path.exists(full_path):
        check(f"File exists: {filepath}", False)
        continue
    with open(full_path, "r") as f:
        content = f.read()
    found = []
    for pat in OLD_PATTERNS:
        matches = re.findall(pat, content)
        if matches:
            found.extend(matches)
    check(f"No old state refs in {filepath}", len(found) == 0,
          f"Found: {found}")


# ============================================================
# 11. State Flow Simulation — Section 7 (all 3 test types)
# ============================================================
section("11. State Flow Validation (Section 7)")

def validate_flow(name, flow):
    """Check that each transition in the flow is allowed by BASELINE_TRANSITIONS."""
    for i in range(len(flow) - 1):
        from_state = BaselineTestState(flow[i])
        to_state = BaselineTestState(flow[i + 1])
        allowed = BASELINE_TRANSITIONS.get(from_state, [])
        if to_state not in allowed:
            check(f"{name}: {flow[i]} -> {flow[i+1]}", False,
                  f"Not in allowed: {[s.value for s in allowed]}")
            return
    check(f"{name}: all transitions valid ({len(flow)-1} transitions)", True)

# new_baseline with 2 LPs, cycle_count=2
validate_flow("new_baseline (2 LP, 2 cycles)", [
    "created", "validating", "deploying_loadgen",
    # cal LP1
    "deploying_calibration", "calibrating", "generating",
    # cal LP2
    "deploying_calibration", "calibrating", "generating",
    # test LP1 C1, C2
    "deploying_testing", "executing",
    "deploying_testing", "executing",
    # test LP2 C1, C2
    "deploying_testing", "executing",
    "deploying_testing", "executing",
    # store
    "storing", "completed",
])

# compare with 2 LPs, cycle_count=2
validate_flow("compare (2 LP, 2 cycles)", [
    "created", "validating", "deploying_loadgen",
    # test LP1 C1, C2
    "deploying_testing", "executing",
    "deploying_testing", "executing",
    # test LP2 C1, C2
    "deploying_testing", "executing",
    "deploying_testing", "executing",
    # compare + store
    "comparing", "storing", "completed",
])

# compare_with_new_calibration
validate_flow("compare_with_new_cal (2 LP, 2 cycles)", [
    "created", "validating", "deploying_loadgen",
    # cal LP1
    "deploying_calibration", "calibrating", "generating",
    # cal LP2
    "deploying_calibration", "calibrating", "generating",
    # test LP1 C1, C2
    "deploying_testing", "executing",
    "deploying_testing", "executing",
    # test LP2 C1, C2
    "deploying_testing", "executing",
    "deploying_testing", "executing",
    # compare + store
    "comparing", "storing", "completed",
])

# cycle_count=1 (equivalent to old behavior)
validate_flow("new_baseline (1 LP, 1 cycle — old behavior)", [
    "created", "validating", "deploying_loadgen",
    "deploying_calibration", "calibrating", "generating",
    "deploying_testing", "executing",
    "storing", "completed",
])


# ============================================================
# Summary
# ============================================================
print(f"\n{'='*60}")
print(f"  RESULTS: {PASS} passed, {FAIL} failed")
print(f"{'='*60}")

if FAIL > 0:
    sys.exit(1)
else:
    print("  All checks passed!")
    sys.exit(0)
