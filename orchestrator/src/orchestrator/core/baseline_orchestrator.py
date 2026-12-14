"""Baseline-compare orchestrator.

Drives the full lifecycle of a baseline-compare test run through states:
  new_baseline:       validating -> deploying_loadgen -> deploying_calibration
                      -> calibrating -> generating -> deploying_testing -> executing
                      -> storing -> completed
  compare:            validating -> deploying_loadgen -> deploying_testing
                      -> executing -> comparing -> storing -> completed
  compare_with_new_calibration:
                      validating -> deploying_loadgen -> deploying_calibration
                      -> calibrating -> generating -> deploying_testing -> executing
                      -> comparing -> storing -> completed

Per-LP per-cycle state transitions with snapshot revert on every cycle.
Strict barriers: any target fails -> test fails immediately.
"""

import dataclasses
import json
import logging
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from orchestrator.config.credentials import CredentialsStore
from orchestrator.config.settings import AppConfig
from orchestrator.core import baseline_state_machine as sm
from orchestrator.core.baseline_execution import (
    ExecutionResult, log_vm_status_or_ignore, wait_for_ssh,
    wait_for_ssh_with_reset_retry,
)
from orchestrator.core.baseline_validation import BaselinePreFlightValidator
from orchestrator.core.calibration import CalibrationContext, CalibrationEngine
from orchestrator.infra.emulator_client import EmulatorClient
from orchestrator.infra.hypervisor import create_hypervisor_provider
from orchestrator.infra.jmeter_controller import JMeterController
from orchestrator.infra.remote_executor import create_executor
from orchestrator.models.enums import (
    BaselineTargetState, BaselineTestState, BaselineTestType, TemplateType, Verdict,
)
from orchestrator.models.orm import (
    BaselineTestRunLoadProfileORM,
    BaselineTestRunORM,
    BaselineTestRunTargetORM,
    CalibrationResultORM,
    LabORM,
    LoadProfileORM,
    ScenarioORM,
    ServerORM,
    SnapshotORM,
    SnapshotProfileDataORM,
)
from orchestrator.models.database import SessionLocal
from orchestrator.services.discovery import DiscoveryService
from orchestrator.services.package_manager import PackageDeployer, PackageResolver
from orchestrator.services.jtl_parser import JtlParser
from orchestrator.services.stats_parser import StatsParser

logger = logging.getLogger(__name__)


def _vm_state_suffix(provider, server_ref: dict) -> str:
    """Return a human-readable suffix describing the VM's power state.
    Safe to call from except blocks — swallows hypervisor API errors.
    Used to enrich sanity-check failure detail so the UI shows power
    state, not just 'port not reachable'."""
    try:
        vm = provider.get_vm_status(server_ref)
        return f" | hypervisor reports VM name={vm.name} status={vm.status} uptime_sec={vm.uptime_sec}"
    except Exception as e:
        return f" | get_vm_status failed: {e}"


def _try_single_recovery(
    provider, server_ref: dict, host: str, os_family: str, action: str,
) -> tuple:
    """Apply one recovery action (power_on or hard_reset), wait for VM
    ready, sleep for listener-bind grace, then wait for SSH/WinRM.
    Returns:
        (ok_bool, failure_step_or_None, error_detail_or_None)
    Safe to call from except blocks — swallows hypervisor API errors."""
    from orchestrator.core.baseline_execution import (
        POST_POWER_GRACE_SEC, wait_for_ssh as _wait,
    )
    import time as _time

    try:
        if action == "power_on":
            provider.power_on(server_ref)
        elif action == "hard_reset":
            provider.hard_reset(server_ref)
        else:
            return False, "invalid_action", f"unknown action {action!r}"
    except Exception as e:
        return False, f"{action}_call", str(e)

    try:
        ready = provider.wait_for_vm_ready(server_ref, timeout_sec=180)
    except Exception as e:
        return False, "wait_for_vm_ready", str(e)
    if not ready:
        return False, "wait_for_vm_ready", "did not reach running in 180s"

    logger.info(
        "Recovery: %s + wait_for_vm_ready ok; sleeping %ds for "
        "WinRM/SSH listener to bind before probing", action, POST_POWER_GRACE_SEC,
    )
    _time.sleep(POST_POWER_GRACE_SEC)

    try:
        _wait(host, os_family=os_family, timeout_sec=120)
    except Exception as e:
        return False, "wait_for_ssh", str(e)

    return True, None, None


def _attempt_vm_recovery(
    provider, server_ref: dict, host: str, os_family: str, target_label: str,
) -> tuple:
    """Recover from SSH/WinRM timeout after a revert. One-shot hard_reset,
    matching verify_winrm.py semantics exactly. Returns:
        (recovered_bool, detail_suffix_str, recovery_check_row_or_None)

    Safe to call from except blocks — swallows hypervisor API errors,
    never raises."""
    state = "unknown"
    state_str = "status=unknown"
    try:
        vm = provider.get_vm_status(server_ref)
        state = vm.status
        state_str = f"status={vm.status} uptime_sec={vm.uptime_sec}"
    except Exception as e:
        logger.warning("VM recovery: get_vm_status failed: %s", e)
        state_str = f"status=unknown (get_vm_status failed: {e})"

    logger.warning(
        "Sanity-check recovery: VM %s; issuing hard_reset", state_str,
    )
    ok, failure_step, err = _try_single_recovery(
        provider, server_ref, host, os_family, "hard_reset",
    )

    if ok:
        return True, (
            f" | VM was {state} post-revert; recovered via hard_reset"
        ), {
            "target": target_label, "check": "connectivity_recovery", "status": "pass",
            "detail": (
                f"VM was {state} post-revert; recovery succeeded via hard_reset; "
                f"{'WinRM' if os_family == 'windows' else 'SSH'} to {host} "
                f"now reachable"
            ),
        }

    return False, (
        f" | VM was {state} post-revert; hard_reset recovery failed at "
        f"{failure_step} ({err})"
    ), {
        "target": target_label, "check": "connectivity_recovery", "status": "fail",
        "detail": (
            f"VM was {state} post-revert; hard_reset recovery exhausted. "
            f"Failed at {failure_step}: {err}"
        ),
    }


class BaselineOrchestrator:
    """Orchestrates baseline-compare test runs with multi-target support.

    Uses per-LP per-cycle state transitions with strict barriers.
    """

    def __init__(self, config: AppConfig, credentials: CredentialsStore):
        self._config = config
        self._credentials = credentials
        self._stats_parser = StatsParser()
        self._jtl_parser = JtlParser()

    @staticmethod
    def _ensure_upload(executor, local_path: str, remote_path: str) -> None:
        """Upload a file via SFTP, creating parent directory if needed."""
        if remote_path.startswith("/"):
            remote_dir = remote_path.rsplit("/", 1)[0]
            executor.execute(f"mkdir -p {remote_dir}")
        elif "\\" in remote_path:
            pass  # Windows — PowerShell handles dirs
        executor.upload(local_path, remote_path)

    # ------------------------------------------------------------------
    # Iteration helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _next_test_iteration(test_run, load_profiles):
        """Determine next LP + cycle for testing phase.

        Returns (next_lp_id, next_cycle) or None if done.
        """
        current_lp = test_run.current_load_profile_id
        current_cycle = test_run.current_cycle
        cycle_count = test_run.cycle_count
        lp_ids = [lp.id for lp in load_profiles]

        if current_cycle < cycle_count:
            return (current_lp, current_cycle + 1)

        current_idx = lp_ids.index(current_lp)
        if current_idx + 1 < len(lp_ids):
            return (lp_ids[current_idx + 1], 1)

        return None  # all done

    @staticmethod
    def _next_cal_iteration(test_run, load_profiles):
        """Determine next LP for calibration phase (always 1 cycle).

        Returns next_lp_id or None if done.
        """
        current_lp = test_run.current_load_profile_id
        lp_ids = [lp.id for lp in load_profiles]

        current_idx = lp_ids.index(current_lp)
        if current_idx + 1 < len(lp_ids):
            return lp_ids[current_idx + 1]

        return None  # all done

    # ------------------------------------------------------------------
    # Main run loop
    # ------------------------------------------------------------------
    def run(self, session: Session, baseline_test_id: int) -> None:
        """Execute a baseline-compare test run through all states until terminal."""
        test_run = session.get(BaselineTestRunORM, baseline_test_id)
        if not test_run:
            raise ValueError(f"BaselineTestRun {baseline_test_id} not found")

        targets = session.query(BaselineTestRunTargetORM).filter(
            BaselineTestRunTargetORM.baseline_test_run_id == test_run.id,
        ).all()
        target_count = len(targets)

        logger.info(
            "Starting baseline test run %d (type=%s, targets=%d, cycle_count=%d)",
            test_run.id, test_run.test_type.value, target_count, test_run.cycle_count,
        )

        try:
            while test_run.state not in (
                BaselineTestState.completed,
                BaselineTestState.failed,
                BaselineTestState.cancelled,
            ):
                session.refresh(test_run)
                state = test_run.state

                if state == BaselineTestState.created:
                    sm.transition(session, test_run, BaselineTestState.validating)

                elif state == BaselineTestState.validating:
                    self._do_validation(session, test_run)

                elif state == BaselineTestState.deploying_loadgen:
                    self._do_deploying_loadgen(session, test_run)

                elif state == BaselineTestState.deploying_calibration:
                    self._do_deploying_calibration(session, test_run)

                elif state == BaselineTestState.calibrating:
                    self._do_calibration(session, test_run)

                elif state == BaselineTestState.generating:
                    self._do_generation(session, test_run)

                elif state == BaselineTestState.deploying_testing:
                    self._do_deploying_testing(session, test_run)

                elif state == BaselineTestState.executing:
                    self._do_execution(session, test_run)

                elif state == BaselineTestState.comparing:
                    self._do_comparison(session, test_run)

                elif state == BaselineTestState.storing:
                    self._do_storing(session, test_run)

        except Exception as e:
            logger.exception("Baseline test run %d failed: %s", test_run.id, e)
            # Kill JMeter on all loadgens if we were executing
            try:
                if test_run.state in (BaselineTestState.executing,):
                    self._kill_jmeter_all_loadgens(session, test_run)
            except Exception as kill_err:
                logger.warning("JMeter cleanup failed: %s", kill_err)
            # Session may be in a rolled-back state after a DB error
            try:
                session.rollback()
            except Exception:
                pass
            sm.fail(session, test_run, str(e))
        finally:
            self._cleanup_pools(session, test_run)

    # ------------------------------------------------------------------
    # Helper: load common entities
    # ------------------------------------------------------------------
    def _load_context(self, session: Session, test_run: BaselineTestRunORM):
        """Load all related entities for a test run.

        Returns:
            (lab, scenario, targets, load_profiles, duration_overrides) where:
            - targets is a list of (target_orm, server, loadgen, test_snapshot, compare_snapshot) tuples
            - duration_overrides is Dict[lp_id, (duration_sec, ramp_up_sec)] with resolved values
        """
        lab = session.get(LabORM, test_run.lab_id)
        scenario = session.get(ScenarioORM, test_run.scenario_id)

        target_orms = session.query(BaselineTestRunTargetORM).filter(
            BaselineTestRunTargetORM.baseline_test_run_id == test_run.id,
        ).all()

        targets = []
        for t in target_orms:
            server = session.get(ServerORM, t.target_id)
            loadgen = session.get(ServerORM, t.loadgenerator_id)
            test_snapshot = session.get(SnapshotORM, t.test_snapshot_id)
            compare_snapshot = (
                session.get(SnapshotORM, t.compare_snapshot_id)
                if t.compare_snapshot_id else None
            )
            targets.append((t, server, loadgen, test_snapshot, compare_snapshot))

        lp_links = session.query(BaselineTestRunLoadProfileORM).filter(
            BaselineTestRunLoadProfileORM.baseline_test_run_id == test_run.id,
        ).all()
        load_profiles = [
            session.get(LoadProfileORM, lpl.load_profile_id)
            for lpl in lp_links
        ]

        # Resolve duration overrides: NULL = use LP default
        duration_overrides: Dict[int, Tuple[int, int]] = {}
        for lpl in lp_links:
            lp = session.get(LoadProfileORM, lpl.load_profile_id)
            duration_overrides[lp.id] = (
                lpl.duration_sec if lpl.duration_sec is not None else lp.duration_sec,
                lpl.ramp_up_sec if lpl.ramp_up_sec is not None else lp.ramp_up_sec,
            )

        return lab, scenario, targets, load_profiles, duration_overrides

    # ------------------------------------------------------------------
    # Helper: per-target state tracking
    # ------------------------------------------------------------------
    @staticmethod
    def _set_target_state(
        session: Session,
        target_orm: BaselineTestRunTargetORM,
        state: BaselineTargetState,
        error_message: str = None,
        load_profile_id: int = None,
    ) -> None:
        """Update per-target state, error_message, and current_load_profile_id."""
        target_orm.state = state
        if error_message is not None:
            target_orm.error_message = error_message
        if load_profile_id is not None:
            target_orm.current_load_profile_id = load_profile_id
        session.commit()

    # ------------------------------------------------------------------
    # Helper: kill JMeter on all loadgens
    # ------------------------------------------------------------------
    def _kill_jmeter_all_loadgens(self, session: Session, test_run: BaselineTestRunORM) -> None:
        """Kill JMeter processes on ALL unique loadgens used by this test."""
        lab, scenario, targets, _, _ = self._load_context(session, test_run)
        seen_loadgens = set()
        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            if loadgen.id in seen_loadgens:
                continue
            seen_loadgens.add(loadgen.id)
            try:
                loadgen_cred = self._credentials.get_server_credential(
                    loadgen.id, loadgen.os_family.value,
                )
                loadgen_exec = create_executor(
                    os_family=loadgen.os_family.value,
                    host=loadgen.ip_address,
                    username=loadgen_cred.username,
                    password=loadgen_cred.password,
                )
                try:
                    loadgen_exec.execute("pkill -f jmeter || true")
                    logger.info("Killed JMeter on loadgen %s", loadgen.hostname)
                finally:
                    loadgen_exec.close()
            except Exception as e:
                logger.warning("Failed to kill JMeter on %s: %s", loadgen.hostname, e)

    # ------------------------------------------------------------------
    # Helper: dirty snapshot check
    # ------------------------------------------------------------------
    def _check_dirty_snapshot(self, executor, server: ServerORM, snapshot_name: str) -> None:
        """Check for pre-existing artifacts after snapshot revert. Raises if dirty."""
        if server.os_family.value == "windows":
            from orchestrator.app import app_config
            wc = app_config.windows
            dirs_to_check = [wc.emulator_output_dir, wc.emulator_stats_dir]
            proc_cmd = 'powershell -Command "Get-Process -Name *emulator* -ErrorAction SilentlyContinue | Select-Object -First 1 | ForEach-Object { $_.Id }"'
        else:
            dirs_to_check = ["/data/emulator/output", "/data/emulator/stats"]
            # Use [e]mulator trick to avoid matching the grep/pgrep command itself.
            # Use -c to get a count instead of PIDs (cleaner check).
            proc_cmd = "pgrep -f '[e]mulator' -c 2>/dev/null || echo 0"

        dirty_details = []

        for d in dirs_to_check:
            if server.os_family.value == "windows":
                result = executor.execute(
                    f'powershell -Command "if (Test-Path \'{d}\') {{ (Get-ChildItem \'{d}\' -Recurse | Measure-Object).Count }} else {{ 0 }}"'
                )
            else:
                result = executor.execute(
                    f"find {d} -type f 2>/dev/null | head -1 | wc -l"
                )
            stdout_val = result.stdout.strip()
            if stdout_val not in ("0", ""):
                try:
                    count = int(stdout_val)
                    if count > 0:
                        dirty_details.append(f"files in {d} (count={count})")
                        logger.warning("Dirty check %s: %d files in %s", server.hostname, count, d)
                except ValueError:
                    dirty_details.append(f"files in {d} (raw={stdout_val!r})")

        # Check for running emulator process
        result = executor.execute(proc_cmd)
        proc_stdout = result.stdout.strip()
        # Parse count from last line
        lines = [l.strip() for l in proc_stdout.splitlines() if l.strip()]
        proc_count_str = lines[-1] if lines else "0"
        try:
            proc_count = int(proc_count_str)
        except ValueError:
            proc_count = 0
            logger.warning("Dirty check %s: unexpected pgrep output: %r", server.hostname, proc_stdout)

        if proc_count > 0:
            # Log the actual process details for debugging
            ps_result = executor.execute("ps -eo pid,cmd | grep '[e]mulator' 2>/dev/null || true")
            logger.warning("Dirty check %s: %d emulator process(es) found. ps output: %s",
                           server.hostname, proc_count, ps_result.stdout.strip())
            dirty_details.append(f"emulator process running (count={proc_count}, ps={ps_result.stdout.strip()!r})")

        if dirty_details:
            details = ", ".join(dirty_details)
            raise RuntimeError(
                f"Dirty snapshot detected on {server.hostname} after revert to '{snapshot_name}'. "
                f"Pre-existing artifacts found: {details}. "
                f"Run retake_snapshots.py to fix."
            )

    # ------------------------------------------------------------------
    # Helper: pending-reboot (boot-stability) check
    # ------------------------------------------------------------------
    def _check_pending_reboot(self, executor, server: ServerORM, snapshot_name: str) -> None:
        """Reject a snapshot that reboots itself on boot. Raises if pending.

        Fail-fast, high-confidence signals only -- see core/reboot_state.py."""
        from orchestrator.core.reboot_state import check_pending_reboot
        check_pending_reboot(
            executor, server.os_family.value, server.hostname, snapshot_name,
        )

    # ------------------------------------------------------------------
    # Helper: dirty loadgen check
    # ------------------------------------------------------------------
    def _check_dirty_loadgen(self, executor, loadgen: ServerORM, test_run_id: int) -> List[str]:
        """Check for stale artifacts on a loadgen. Returns list of issues found (empty = clean)."""
        issues = []

        # Check for running JMeter processes (use [j]meter to avoid matching grep itself)
        result = executor.execute("pgrep -f '[j]meter' -c 2>/dev/null || echo 0")
        lines = [l.strip() for l in result.stdout.splitlines() if l.strip()]
        count_str = lines[-1] if lines else "0"
        try:
            count = int(count_str)
            if count > 0:
                issues.append(f"{count} stale JMeter process(es) running")
        except ValueError:
            pass

        # Check for stale run dirs from previous tests
        result = executor.execute("ls -d /data/jmeter/runs/baseline_* 2>/dev/null | head -5")
        if result.success and result.stdout.strip():
            dirs = result.stdout.strip().split("\n")
            # Filter out the current test's dir
            stale = [d for d in dirs if f"baseline_{test_run_id}" not in d]
            if stale:
                issues.append(f"stale run dirs from previous tests: {', '.join(stale)}")

        # Check for running emulator processes on loadgen
        result = executor.execute("pgrep -f '[e]mulator' -c 2>/dev/null || echo 0")
        lines = [l.strip() for l in result.stdout.splitlines() if l.strip()]
        emu_count_str = lines[-1] if lines else "0"
        try:
            emu_count = int(emu_count_str)
            if emu_count > 0:
                # Emulator on loadgen is expected for pool templates — just note it
                issues.append(f"emulator process running ({emu_count} process(es)) — expected for pool templates")
        except ValueError:
            pass

        return issues

    # ------------------------------------------------------------------
    # Sanity check (pre-flight + connectivity + dirty checks)
    # ------------------------------------------------------------------
    def sanity_check(self, session: Session, test_run_id: int) -> Dict:
        """Run all pre-flight, connectivity, and dirty state checks without starting the test.

        Returns a dict with:
            passed: bool
            checks: list of {target, check, status, detail}
        """
        test_run = session.get(BaselineTestRunORM, test_run_id)
        if not test_run:
            return {"passed": False, "checks": [{"target": "system", "check": "test_run", "status": "fail", "detail": f"Test run {test_run_id} not found"}]}

        lab, scenario, targets, load_profiles, duration_overrides = self._load_context(session, test_run)
        checks = []
        all_passed = True

        # 1. Pre-flight validation
        try:
            validator = BaselinePreFlightValidator(
                credentials=self._credentials,
                emulator_port=self._config.emulator.emulator_api_port,
            )
            result = validator.validate(session, test_run)
            if result.passed:
                checks.append({"target": "system", "check": "pre_flight_validation", "status": "pass", "detail": "All pre-flight checks passed"})
            else:
                all_passed = False
                error_msgs = "; ".join(f"[{e.check}] {e.message}" for e in result.errors)
                checks.append({"target": "system", "check": "pre_flight_validation", "status": "fail", "detail": error_msgs})
        except Exception as e:
            all_passed = False
            checks.append({"target": "system", "check": "pre_flight_validation", "status": "fail", "detail": str(e)})

        # 2. cycle_count validation
        if test_run.cycle_count < 1:
            all_passed = False
            checks.append({"target": "system", "check": "cycle_count", "status": "fail", "detail": f"cycle_count={test_run.cycle_count} (must be >= 1)"})
        else:
            checks.append({"target": "system", "check": "cycle_count", "status": "pass", "detail": f"cycle_count={test_run.cycle_count}"})

        # 3. Package DB validation — check for bad characters in commands
        try:
            resolver = PackageResolver()
            pkg_grp_ids = [lab.jmeter_package_grpid]
            if lab.emulator_package_grp_id:
                pkg_grp_ids.append(lab.emulator_package_grp_id)

            # Get a sample server to resolve packages
            sample_target = targets[0] if targets else None
            if sample_target:
                sample_server = sample_target[1]  # server from first target tuple
                for grp_id in pkg_grp_ids:
                    try:
                        pkgs = resolver.resolve(session, [grp_id], sample_server)
                        for pkg in pkgs:
                            bad_fields = []
                            for field_name in ("extraction_command", "run_command", "status_command",
                                               "root_install_path", "install_command", "uninstall_command"):
                                val = getattr(pkg, field_name, None)
                                if val and ("\n" in val or "\r" in val):
                                    bad_fields.append(field_name)
                            if bad_fields:
                                all_passed = False
                                checks.append({"target": "system", "check": "package_db_values", "status": "fail",
                                               "detail": f"Package '{pkg.group_name}' (member {pkg.member_id}): "
                                                         f"newline/CR in fields: {', '.join(bad_fields)}. "
                                                         f"Fix in DB — these will break SSH commands."})
                            else:
                                checks.append({"target": "system", "check": "package_db_values", "status": "pass",
                                               "detail": f"Package '{pkg.group_name}': all command fields clean"})
                    except Exception as e:
                        all_passed = False
                        checks.append({"target": "system", "check": "package_db_values", "status": "fail",
                                       "detail": f"Package group {grp_id} resolution failed: {e}"})
        except Exception as e:
            all_passed = False
            checks.append({"target": "system", "check": "package_db_values", "status": "fail", "detail": str(e)})

        # 4. Hypervisor connectivity
        try:
            hyp_cred = self._credentials.get_hypervisor_credential(lab.hypervisor_type.value)
            provider = create_hypervisor_provider(
                hypervisor_type=lab.hypervisor_type.value,
                url=lab.hypervisor_manager_url,
                port=lab.hypervisor_manager_port,
                credential=hyp_cred,
            )
            checks.append({"target": "hypervisor", "check": "connectivity", "status": "pass", "detail": f"{lab.hypervisor_type.value} at {lab.hypervisor_manager_url}"})
        except Exception as e:
            all_passed = False
            checks.append({"target": "hypervisor", "check": "connectivity", "status": "fail", "detail": str(e)})

        # 4. Loadgen checks (per unique loadgen)
        #    If clean_snapshot_id exists: revert to it first, then check SSH only
        #    (JMeter/emulator will be installed during deploying_loadgen)
        #    If no clean snapshot: check current state as-is
        seen_loadgens = set()
        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            if loadgen.id in seen_loadgens:
                continue
            seen_loadgens.add(loadgen.id)
            lg_label = f"loadgen:{loadgen.hostname}"

            # Revert loadgen to clean snapshot if available
            if loadgen.clean_snapshot_id:
                clean_snap = session.get(SnapshotORM, loadgen.clean_snapshot_id)
                if clean_snap:
                    try:
                        logger.info("Sanity check: reverting loadgen %s to clean snapshot '%s'",
                                    loadgen.hostname, clean_snap.name)
                        new_ip = provider.restore_snapshot(loadgen.server_infra_ref, clean_snap.provider_ref)
                        provider.wait_for_vm_ready(loadgen.server_infra_ref)
                        if new_ip and new_ip != loadgen.ip_address:
                            loadgen.ip_address = new_ip
                            session.commit()
                        # Listener-bind grace (same reason as target path).
                        from orchestrator.core.baseline_execution import POST_POWER_GRACE_SEC as _GRACE
                        logger.info(
                            "Sanity-check loadgen: VM ready; sleeping %ds for listener bind",
                            _GRACE,
                        )
                        time.sleep(_GRACE)
                        # Post-revert SSH/WinRM wait with automatic
                        # hard_reset recovery — one shot per revert.
                        try:
                            wait_for_ssh(loadgen.ip_address, os_family=loadgen.os_family.value, timeout_sec=120)
                            revert_detail = f"Reverted to '{clean_snap.name}', SSH OK"
                        except Exception as wait_err:
                            log_vm_status_or_ignore(
                                provider, loadgen.server_infra_ref,
                                f"sanity-check loadgen post-revert wait failed host={loadgen.ip_address}",
                            )
                            recovered, detail_suffix, recovery_row = _attempt_vm_recovery(
                                provider, loadgen.server_infra_ref,
                                loadgen.ip_address, loadgen.os_family.value, lg_label,
                            )
                            if recovery_row:
                                checks.append(recovery_row)
                            if not recovered:
                                raise RuntimeError(
                                    f"Post-revert SSH/WinRM unreachable and auto-recovery failed: "
                                    f"{wait_err}{detail_suffix}"
                                )
                            revert_detail = (
                                f"Reverted to '{clean_snap.name}', SSH OK (via auto-recovery)"
                                f"{detail_suffix}"
                            )
                        checks.append({"target": lg_label, "check": "clean_snapshot_revert", "status": "pass",
                                       "detail": revert_detail})
                        # After revert to clean snapshot: JMeter/emulator are gone (expected).
                        # They will be installed during deploying_loadgen. No further checks needed.
                        checks.append({"target": lg_label, "check": "jmeter_binary", "status": "info",
                                       "detail": "Will be installed during deploying_loadgen"})
                        checks.append({"target": lg_label, "check": "dirty_state", "status": "pass",
                                       "detail": "Clean (reverted to clean snapshot)"})

                        # Infrastructure checks on reverted loadgen
                        try:
                            lg_cred = self._credentials.get_server_credential(loadgen.id, loadgen.os_family.value)
                            lg_exec = create_executor(
                                os_family=loadgen.os_family.value,
                                host=loadgen.ip_address,
                                username=lg_cred.username,
                                password=lg_cred.password,
                            )
                            try:
                                checks.extend(self._check_infra_prerequisites(lg_exec, lg_label, loadgen.os_family.value))
                            finally:
                                lg_exec.close()
                        except Exception as e:
                            all_passed = False
                            checks.append({"target": lg_label, "check": "infra_prerequisites", "status": "fail", "detail": str(e)})

                        continue
                    except Exception as e:
                        all_passed = False
                        log_vm_status_or_ignore(
                            provider, loadgen.server_infra_ref,
                            f"sanity-check loadgen revert failed host={loadgen.ip_address}",
                        )
                        state_suffix = _vm_state_suffix(provider, loadgen.server_infra_ref)
                        checks.append({"target": lg_label, "check": "clean_snapshot_revert", "status": "fail",
                                       "detail": f"{e}{state_suffix}"})
                        continue
                else:
                    checks.append({"target": lg_label, "check": "clean_snapshot_revert", "status": "warn",
                                   "detail": f"clean_snapshot_id={loadgen.clean_snapshot_id} but DB record not found"})

            # No clean snapshot — check current state as-is
            try:
                loadgen_cred = self._credentials.get_server_credential(loadgen.id, loadgen.os_family.value)
                loadgen_exec = create_executor(
                    os_family=loadgen.os_family.value,
                    host=loadgen.ip_address,
                    username=loadgen_cred.username,
                    password=loadgen_cred.password,
                )
                try:
                    # SSH connectivity
                    checks.append({"target": lg_label, "check": "ssh_connectivity", "status": "pass",
                                   "detail": f"SSH to {loadgen.ip_address} OK"})

                    # JMeter binary
                    jmeter_check = loadgen_exec.execute("/data/jmeter/bin/jmeter --version")
                    if jmeter_check.success:
                        checks.append({"target": lg_label, "check": "jmeter_binary", "status": "pass",
                                       "detail": "jmeter --version OK"})
                    else:
                        checks.append({"target": lg_label, "check": "jmeter_binary", "status": "info",
                                       "detail": "JMeter not installed (will be deployed during deploying_loadgen)"})

                    # Dirty state check
                    issues = self._check_dirty_loadgen(loadgen_exec, loadgen, test_run.id)
                    if issues:
                        for issue in issues:
                            if "stale JMeter" in issue:
                                checks.append({"target": lg_label, "check": "dirty_state", "status": "warn",
                                               "detail": f"{issue} (will be killed on start)"})
                            elif "stale run dirs" in issue:
                                checks.append({"target": lg_label, "check": "dirty_state", "status": "warn",
                                               "detail": issue})
                            else:
                                checks.append({"target": lg_label, "check": "dirty_state", "status": "info",
                                               "detail": issue})
                    else:
                        checks.append({"target": lg_label, "check": "dirty_state", "status": "pass",
                                       "detail": "Clean"})

                    # Infrastructure checks
                    checks.extend(self._check_infra_prerequisites(loadgen_exec, lg_label, loadgen.os_family.value))
                finally:
                    loadgen_exec.close()
            except Exception as e:
                all_passed = False
                checks.append({"target": lg_label, "check": "ssh_connectivity", "status": "fail",
                               "detail": str(e)})

        # 5. Target checks (per target): revert to snapshot FIRST, then check
        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            target_label = f"target:{server.hostname}"

            # 5a. Snapshot exists on hypervisor
            try:
                provider.snapshot_exists(server.server_infra_ref, test_snapshot.provider_ref)
                checks.append({"target": target_label, "check": "snapshot_exists", "status": "pass", "detail": f"Snapshot '{test_snapshot.name}' found on hypervisor"})
            except Exception as e:
                all_passed = False
                checks.append({"target": target_label, "check": "snapshot_exists", "status": "fail", "detail": f"Snapshot check failed: {e}"})
                continue  # Can't revert if snapshot doesn't exist

            # 5b. Revert to test snapshot
            try:
                checks.append({"target": target_label, "check": "snapshot_revert", "status": "info", "detail": f"Reverting to '{test_snapshot.name}'..."})
                new_ip = provider.restore_snapshot(server.server_infra_ref, test_snapshot.provider_ref)
                provider.wait_for_vm_ready(server.server_infra_ref)
                actual_ip = server.ip_address
                if new_ip and new_ip != server.ip_address:
                    actual_ip = new_ip
                    server.ip_address = new_ip
                    session.commit()
                # Listener-bind grace: wait_for_vm_ready returns on
                # powerState=running, but user-mode services (notably
                # Windows WinRM) bind late. Sleeping here gives them a
                # head start and prevents the initial wait_for_ssh from
                # racing against WinRM init on slow images.
                from orchestrator.core.baseline_execution import POST_POWER_GRACE_SEC
                logger.info(
                    "Sanity-check: VM ready; sleeping %ds for WinRM/SSH listener to bind",
                    POST_POWER_GRACE_SEC,
                )
                time.sleep(POST_POWER_GRACE_SEC)
                checks.append({"target": target_label, "check": "snapshot_revert", "status": "pass", "detail": f"Reverted to '{test_snapshot.name}'"})
            except Exception as e:
                all_passed = False
                checks.append({"target": target_label, "check": "snapshot_revert", "status": "fail", "detail": f"Revert failed: {e}"})
                continue

            # 5c. Wait for SSH/WinRM after revert. On failure, query VM
            # power state and include it in the UI detail. If the VM is
            # stopped, auto-issue power_on once and retry — fixes the
            # common case where a revert leaves the VM powered off.
            try:
                actual_ip = server.ip_address
                wait_for_ssh(actual_ip, os_family=server.os_family.value, timeout_sec=120)
                checks.append({"target": target_label, "check": "connectivity", "status": "pass", "detail": f"{'WinRM' if server.os_family.value == 'windows' else 'SSH'} to {actual_ip} OK after revert"})
            except Exception as e:
                log_vm_status_or_ignore(
                    provider, server.server_infra_ref,
                    f"sanity-check target connectivity failed host={actual_ip}",
                )
                recovered, detail_suffix, recovery_row = _attempt_vm_recovery(
                    provider, server.server_infra_ref, actual_ip,
                    server.os_family.value, target_label,
                )
                if recovered:
                    checks.append({"target": target_label, "check": "connectivity", "status": "pass",
                                   "detail": f"{'WinRM' if server.os_family.value == 'windows' else 'SSH'} to {actual_ip} OK after revert (via auto-recovery){detail_suffix}"})
                    if recovery_row:
                        checks.append(recovery_row)
                else:
                    all_passed = False
                    checks.append({"target": target_label, "check": "connectivity", "status": "fail",
                                   "detail": f"Not reachable after revert: {e}{detail_suffix}"})
                    if recovery_row:
                        checks.append(recovery_row)
                    continue

            # 5d. Dirty snapshot check (on the REVERTED snapshot state)
            try:
                target_cred = self._credentials.get_server_credential(server.id, server.os_family.value)
                target_exec = create_executor(
                    os_family=server.os_family.value,
                    host=server.ip_address,
                    username=target_cred.username,
                    password=target_cred.password,
                )
                try:
                    self._check_dirty_snapshot(target_exec, server, test_snapshot.name)
                    checks.append({"target": target_label, "check": "dirty_state", "status": "pass", "detail": "Snapshot is clean (no stale emulator artifacts after revert)"})
                except RuntimeError as e:
                    all_passed = False
                    checks.append({"target": target_label, "check": "dirty_state", "status": "fail", "detail": str(e)})
                try:
                    self._check_pending_reboot(target_exec, server, test_snapshot.name)
                    checks.append({"target": target_label, "check": "pending_reboot", "status": "pass", "detail": "Snapshot is boot-stable (no pending reboot after revert)"})
                except RuntimeError as e:
                    all_passed = False
                    checks.append({"target": target_label, "check": "pending_reboot", "status": "fail", "detail": str(e)})
                finally:
                    # Infrastructure checks (run regardless of dirty state)
                    checks.extend(self._check_infra_prerequisites(target_exec, target_label, server.os_family.value))
                    target_exec.close()
            except Exception as e:
                all_passed = False
                checks.append({"target": target_label, "check": "infra_prerequisites", "status": "fail", "detail": str(e)})

        return {"passed": all_passed, "checks": checks}

    # ------------------------------------------------------------------
    # Helper: check infrastructure prerequisites (sudo, Java, firewall)
    # ------------------------------------------------------------------
    def _check_infra_prerequisites(self, executor, label: str, os_family: str) -> list:
        """Check passwordless sudo, Java 17+, and firewall port on a machine.

        Returns a list of check dicts to append to the sanity check results.
        """
        results = []
        emu_port = self._config.emulator.emulator_api_port

        if os_family == "windows":
            # Windows: check Java 17+ and firewall rule

            # 1. Java 17+ — prefer `java --version` (Java 9+, stdout, Microsoft
            # OpenJDK 17 supported). `-version` writes to stderr and is mangled
            # by PowerShell's native-command error handling.
            try:
                java_result = executor.execute(
                    'powershell -Command "try { java --version 2>&1 | Out-String } '
                    'catch { \'NOTFOUND\' }"'
                )
                java_out = ((java_result.stdout or "") + (java_result.stderr or "")).strip()
                import re
                ver_re = re.compile(r'(?:openjdk|java)\s+(?:version\s+")?(\d+)')
                if java_result.success and java_out and "NOTFOUND" not in java_out:
                    m = ver_re.search(java_out)
                    if m and int(m.group(1)) >= 17:
                        results.append({"target": label, "check": "java_version", "status": "pass",
                                        "detail": f"Java {m.group(1)}+ ({java_out.splitlines()[0]})"})
                    else:
                        # Check standard install paths
                        path_result = executor.execute(
                            'powershell -Command "'
                            "$found = Get-Item 'C:\\Program Files\\Microsoft\\jdk-17*\\bin\\java.exe' "
                            "-ErrorAction SilentlyContinue | Select-Object -First 1; "
                            'if ($found) { & $found.FullName --version 2>&1 | Out-String | Write-Host } '
                            'else { Write-Host NOTFOUND }"'
                        )
                        path_out = (path_result.stdout or "")
                        if path_result.success and "NOTFOUND" not in path_out:
                            results.append({"target": label, "check": "java_version", "status": "warn",
                                            "detail": f"Java 17 installed but not default in PATH ({java_out.splitlines()[0] if java_out else ''})"})
                        else:
                            results.append({"target": label, "check": "java_version", "status": "fail",
                                            "detail": f"Java found but not 17+ ({java_out.splitlines()[0] if java_out else ''})"})
                else:
                    results.append({"target": label, "check": "java_version", "status": "fail",
                                    "detail": "Java not installed"})
            except Exception as e:
                results.append({"target": label, "check": "java_version", "status": "fail", "detail": str(e)})

            # 1b. WinRM service: Running + StartType=Automatic.
            # A Windows snapshot taken while WinRM was running but set to
            # Manual start will come back after revert with 5985 closed
            # until an interactive login — every test cycle times out.
            # Detect this at sanity time so the admin re-runs server-prep
            # instead of discovering it mid-test.
            try:
                winrm_result = executor.execute(
                    'powershell -Command "'
                    "$s = Get-Service WinRM -ErrorAction SilentlyContinue; "
                    "if (-not $s) { Write-Host 'NOTFOUND'; exit }; "
                    "Write-Host \"$($s.Status)|$($s.StartType)\""
                    '"'
                )
                lines = [l.strip() for l in winrm_result.stdout.splitlines() if l.strip()]
                last = lines[-1] if lines else ""
                if last == "NOTFOUND":
                    results.append({"target": label, "check": "winrm_service", "status": "fail",
                                    "detail": "WinRM service not installed on target"})
                else:
                    parts = last.split("|")
                    status, start_type = (parts[0], parts[1]) if len(parts) == 2 else (last, "")
                    if status == "Running" and start_type == "Automatic":
                        results.append({"target": label, "check": "winrm_service", "status": "pass",
                                        "detail": "WinRM Running + StartType=Automatic"})
                    elif status == "Running":
                        results.append({"target": label, "check": "winrm_service", "status": "fail",
                                        "detail": f"WinRM running but StartType={start_type!r} — reboots will come up with 5985 closed. Re-run server-prep or: Set-Service WinRM -StartupType Automatic"})
                    else:
                        results.append({"target": label, "check": "winrm_service", "status": "fail",
                                        "detail": f"WinRM not running (Status={status!r}, StartType={start_type!r})"})
            except Exception as e:
                results.append({"target": label, "check": "winrm_service", "status": "fail", "detail": str(e)})

            # 2. Firewall rule — if firewall is disabled on every profile,
            # port is reachable without a rule so treat as pass (matches the
            # server-prep _check_firewall_8080 / _open_firewall_inline logic).
            try:
                fw_result = executor.execute(
                    'powershell -Command "'
                    "$enabled = @(Get-NetFirewallProfile -ErrorAction SilentlyContinue "
                    "| Where-Object { $_.Enabled -eq $true }).Count; "
                    "if (-not $enabled) { Write-Host 'FIREWALL_OFF'; exit }; "
                    f"(Get-NetFirewallRule -DisplayName 'Emulator {emu_port}' "
                    '-ErrorAction SilentlyContinue | Measure-Object).Count"'
                )
                lines = [l.strip() for l in fw_result.stdout.splitlines() if l.strip()]
                last = lines[-1] if lines else "0"
                if last == "FIREWALL_OFF":
                    results.append({"target": label, "check": "firewall_port", "status": "pass",
                                    "detail": f"Windows firewall disabled on all profiles — port {emu_port} reachable"})
                elif last != "0":
                    results.append({"target": label, "check": "firewall_port", "status": "pass",
                                    "detail": f"Firewall rule for port {emu_port} exists"})
                else:
                    results.append({"target": label, "check": "firewall_port", "status": "fail",
                                    "detail": f"No firewall rule for port {emu_port}"})
            except Exception as e:
                results.append({"target": label, "check": "firewall_port", "status": "fail", "detail": str(e)})
            return results

        # Linux checks
        # 1. Passwordless sudo
        try:
            sudo_result = executor.execute("sudo -n whoami 2>&1")
            lines = [l.strip() for l in sudo_result.stdout.splitlines() if l.strip()]
            got = lines[-1] if lines else ""
            if sudo_result.success and "root" in got:
                results.append({"target": label, "check": "passwordless_sudo", "status": "pass",
                                "detail": "sudo -n whoami returns root"})
            else:
                results.append({"target": label, "check": "passwordless_sudo", "status": "fail",
                                "detail": f"sudo -n whoami failed — got: {got!r}"})
        except Exception as e:
            results.append({"target": label, "check": "passwordless_sudo", "status": "fail", "detail": str(e)})

        # 2. Java 17+
        try:
            java_result = executor.execute("java -version 2>&1 | head -1")
            java_out = java_result.stdout.strip()
            if java_result.success and java_out:
                import re
                m = re.search(r'"(\d+)', java_out)
                if m:
                    major = int(m.group(1))
                    if major >= 17:
                        results.append({"target": label, "check": "java_version", "status": "pass",
                                        "detail": f"Java {major} ({java_out})"})
                    else:
                        results.append({"target": label, "check": "java_version", "status": "fail",
                                        "detail": f"Java {major} found but need 17+ ({java_out})"})
                else:
                    results.append({"target": label, "check": "java_version", "status": "warn",
                                    "detail": f"Could not parse Java version: {java_out}"})
            else:
                results.append({"target": label, "check": "java_version", "status": "fail",
                                "detail": "Java not installed"})
        except Exception as e:
            results.append({"target": label, "check": "java_version", "status": "fail", "detail": str(e)})

        # 3. Firewall port open
        try:
            fw_result = executor.execute(
                f"sudo firewall-cmd --list-ports 2>/dev/null | grep -q {emu_port} && echo OPEN || "
                f"sudo iptables -C INPUT -p tcp --dport {emu_port} -j ACCEPT 2>/dev/null && echo OPEN || "
                f"echo CLOSED"
            )
            status = fw_result.stdout.strip().split('\n')[-1].strip()
            if "OPEN" in status:
                results.append({"target": label, "check": "firewall_port", "status": "pass",
                                "detail": f"Port {emu_port}/tcp is open"})
            else:
                results.append({"target": label, "check": "firewall_port", "status": "fail",
                                "detail": f"Port {emu_port}/tcp is NOT open"})
        except Exception as e:
            results.append({"target": label, "check": "firewall_port", "status": "fail", "detail": str(e)})

        # 4. Data disk: /data exists, writable, output folders exist (Linux only)
        if os_family != "windows":
            try:
                # Check /data exists and is a directory
                dir_check = executor.execute("test -d /data && echo EXISTS || echo MISSING")
                if "MISSING" in dir_check.stdout:
                    results.append({"target": label, "check": "data_disk", "status": "fail",
                                    "detail": "/data directory does not exist"})
                else:
                    # Check writable by current user
                    write_check = executor.execute(
                        "echo test > /data/_sanity_write_test && rm /data/_sanity_write_test && echo WRITABLE || echo NOWRITE"
                    )
                    write_status = write_check.stdout.strip().split('\n')[-1].strip()
                    if "WRITABLE" not in write_status:
                        results.append({"target": label, "check": "data_writable", "status": "fail",
                                        "detail": f"/data not writable by SSH user: {write_check.stderr.strip()}"})
                    else:
                        results.append({"target": label, "check": "data_writable", "status": "pass",
                                        "detail": "/data writable by SSH user"})

                    # Check output folders exist
                    check_cmd = " && ".join(f"test -d {f}" for f in ["/data/output1", "/data/output2", "/data/output3"])
                    dir_result = executor.execute(f"{check_cmd} && echo DIRS_OK || echo DIRS_MISSING")
                    dir_status = dir_result.stdout.strip().split('\n')[-1].strip()
                    if "DIRS_OK" in dir_status:
                        results.append({"target": label, "check": "data_folders", "status": "pass",
                                        "detail": "/data/output1,2,3 exist"})
                    else:
                        results.append({"target": label, "check": "data_folders", "status": "fail",
                                        "detail": "output folders missing in /data"})

                    # Check can create deployment dirs (jmeter-pkg, emulator-pkg)
                    deploy_check = executor.execute(
                        "mkdir -p /data/_sanity_deploy_test && rm -rf /data/_sanity_deploy_test && echo OK || echo FAIL"
                    )
                    deploy_status = deploy_check.stdout.strip().split('\n')[-1].strip()
                    if "OK" in deploy_status:
                        results.append({"target": label, "check": "data_deploy_writable", "status": "pass",
                                        "detail": "can create dirs under /data"})
                    else:
                        results.append({"target": label, "check": "data_deploy_writable", "status": "fail",
                                        "detail": f"cannot create dirs under /data: {deploy_check.stderr.strip()}"})

                    # Check disk space (warn if < 10GB free)
                    df_check = executor.execute("df --output=avail /data 2>/dev/null | tail -1")
                    try:
                        avail_kb = int(df_check.stdout.strip())
                        avail_gb = avail_kb / (1024 * 1024)
                        if avail_gb < 10:
                            results.append({"target": label, "check": "data_space", "status": "warn",
                                            "detail": f"/data has only {avail_gb:.1f} GB free"})
                        else:
                            results.append({"target": label, "check": "data_space", "status": "pass",
                                            "detail": f"/data has {avail_gb:.1f} GB free"})
                    except (ValueError, TypeError):
                        results.append({"target": label, "check": "data_space", "status": "warn",
                                        "detail": f"could not parse disk space: {df_check.stdout.strip()}"})
            except Exception as e:
                results.append({"target": label, "check": "data_disk", "status": "fail", "detail": str(e)})

        return results

    # ------------------------------------------------------------------
    # Helper: validate file exists on remote
    # ------------------------------------------------------------------
    @staticmethod
    def _validate_remote_file(executor, path: str, description: str) -> None:
        """Check that a file exists on the remote and has size > 0."""
        result = executor.execute(f"test -f {path} && stat --printf='%s' {path}")
        if not result.success:
            raise RuntimeError(f"Validation failed: {description} not found at {path}")
        try:
            size = int(result.stdout.strip())
            if size == 0:
                raise RuntimeError(f"Validation failed: {description} at {path} is empty (0 bytes)")
        except ValueError:
            pass  # Some systems don't support --printf, file exists if test -f passed

    # ------------------------------------------------------------------
    # State: VALIDATING
    # ------------------------------------------------------------------
    def _do_validation(self, session: Session, test_run: BaselineTestRunORM) -> None:
        validator = BaselinePreFlightValidator(
            credentials=self._credentials,
            emulator_port=self._config.emulator.emulator_api_port,
        )
        result = validator.validate(session, test_run)

        if not result.passed:
            error_msgs = "; ".join(f"[{e.check}] {e.message}" for e in result.errors)
            sm.fail(session, test_run, f"Validation failed: {error_msgs}")
            return

        # Validate cycle_count
        if test_run.cycle_count < 1:
            sm.fail(session, test_run, f"Invalid cycle_count: {test_run.cycle_count} (must be >= 1)")
            return

        sm.transition(session, test_run, BaselineTestState.deploying_loadgen)

    # ------------------------------------------------------------------
    # State: DEPLOYING_LOADGEN (one-time gate)
    # ------------------------------------------------------------------
    def _get_orchestrator_url(self) -> str:
        """Build the orchestrator's own HTTP URL for WinRM file pulls."""
        import socket
        host = socket.gethostname()
        try:
            ip = socket.gethostbyname(host)
        except socket.gaierror:
            ip = "127.0.0.1"
        return f"http://{ip}:8000"

    def _do_deploying_loadgen(self, session: Session, test_run: BaselineTestRunORM) -> None:
        """Revert loadgens to clean snapshot, then install JMeter (and emulator if needed)."""
        lab, scenario, targets, load_profiles, duration_overrides = self._load_context(session, test_run)

        resolver = PackageResolver()
        deployer = PackageDeployer(use_sudo=False)
        needs_pool = scenario.template_type in self._POOL_HEAP_PERCENT

        # Create hypervisor provider for loadgen revert
        hyp_cred = self._credentials.get_hypervisor_credential(lab.hypervisor_type.value)
        provider = create_hypervisor_provider(
            hypervisor_type=lab.hypervisor_type.value,
            url=lab.hypervisor_manager_url,
            port=lab.hypervisor_manager_port,
            credential=hyp_cred,
        )

        seen_loadgens = set()
        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            if loadgen.id in seen_loadgens:
                continue
            seen_loadgens.add(loadgen.id)

            # Revert loadgen to clean snapshot (if one exists)
            if loadgen.clean_snapshot_id:
                clean_snap = session.get(SnapshotORM, loadgen.clean_snapshot_id)
                if clean_snap:
                    logger.info("Reverting loadgen %s to clean snapshot '%s'",
                                loadgen.hostname, clean_snap.name)
                    new_ip = provider.restore_snapshot(loadgen.server_infra_ref, clean_snap.provider_ref)
                    provider.wait_for_vm_ready(loadgen.server_infra_ref)
                    if new_ip and new_ip != loadgen.ip_address:
                        logger.info("Loadgen %s IP changed: %s -> %s",
                                    loadgen.hostname, loadgen.ip_address, new_ip)
                        loadgen.ip_address = new_ip
                        session.commit()

                    def _re_revert_loadgen(_lg=loadgen, _snap=clean_snap):
                        _ip = provider.restore_snapshot(_lg.server_infra_ref, _snap.provider_ref)
                        provider.wait_for_vm_ready(_lg.server_infra_ref)
                        return _ip

                    new_host = wait_for_ssh_with_reset_retry(
                        host=loadgen.ip_address,
                        os_family=loadgen.os_family.value,
                        timeout_sec=120,
                        reset_retry_cfg=self._config.reset_retry,
                        provider=provider,
                        server_infra_ref=loadgen.server_infra_ref,
                        test_run_id=test_run.id,
                        server_id=loadgen.id,
                        stage_name="deploying_loadgen",
                        cycle_number=1,
                        restore_entry_snapshot=_re_revert_loadgen,
                        session_factory=SessionLocal,
                    )
                    if new_host and new_host != loadgen.ip_address:
                        loadgen.ip_address = new_host
                        session.commit()
                    logger.info("Loadgen %s reverted and reachable", loadgen.hostname)
                else:
                    logger.warning("Loadgen %s has clean_snapshot_id=%d but record not found, skipping revert",
                                   loadgen.hostname, loadgen.clean_snapshot_id)
            else:
                logger.info("Loadgen %s has no clean snapshot, skipping revert (kill stale processes only)",
                            loadgen.hostname)

            loadgen_cred = self._credentials.get_server_credential(
                loadgen.id, loadgen.os_family.value,
            )
            loadgen_exec = create_executor(
                os_family=loadgen.os_family.value,
                host=loadgen.ip_address,
                username=loadgen_cred.username,
                password=loadgen_cred.password,
            )
            try:
                # Clean slate: kill stale processes and remove old installations
                loadgen_exec.execute("pgrep -f '[j]meter' | xargs -r kill -9 2>/dev/null; true")
                loadgen_exec.execute("pgrep -f '[e]mulator' | xargs -r kill -9 2>/dev/null; true")

                # Remove old dirs — try multiple approaches
                for d in ["/data/jmeter", "/data/emulator"]:
                    loadgen_exec.execute(f"rm -rf {d} 2>&1 || true")
                    # Verify it's actually gone
                    check = loadgen_exec.execute(f"test -e {d} && echo EXISTS || echo GONE")
                    status = check.stdout.strip().split('\n')[-1].strip()
                    if status == "EXISTS":
                        # Last resort: try removing contents and the dir separately
                        loadgen_exec.execute(f"rm -rf {d}/* 2>&1; rmdir {d} 2>&1 || true")
                        check2 = loadgen_exec.execute(f"test -e {d} && echo EXISTS || echo GONE")
                        status2 = check2.stdout.strip().split('\n')[-1].strip()
                        if status2 == "EXISTS":
                            logger.warning("Could not remove %s on %s — will attempt deploy anyway", d, loadgen.hostname)
                        else:
                            logger.info("Removed %s on %s (second attempt)", d, loadgen.hostname)
                    else:
                        logger.info("Removed %s on %s", d, loadgen.hostname)

                # Install JMeter
                jmeter_packages = resolver.resolve(
                    session, [lab.jmeter_package_grpid], loadgen,
                )
                for pkg in jmeter_packages:
                    if pkg.status_command:
                        installed = deployer.check_status(loadgen_exec, pkg)
                        if installed:
                            logger.info("JMeter already installed on %s", loadgen.hostname)
                            continue
                    deployer.deploy(loadgen_exec, pkg)
                    logger.info("Deployed JMeter to %s", loadgen.hostname)

                # Validate JMeter binary
                jmeter_check = loadgen_exec.execute("/data/jmeter/bin/jmeter --version")
                if not jmeter_check.success:
                    raise RuntimeError(f"JMeter validation failed on {loadgen.hostname}: {jmeter_check.stderr}")

                # Deploy emulator on loadgen too (needed as /networkclient partner)
                if needs_pool and lab.emulator_package_grp_id:
                    emu_packages = resolver.resolve(
                        session, [lab.emulator_package_grp_id], loadgen,
                    )
                    emu_installed = deployer.check_status_any(
                        session, loadgen_exec, [lab.emulator_package_grp_id], loadgen,
                    )
                    if emu_installed:
                        logger.info("Emulator already installed on loadgen %s", loadgen.hostname)
                    else:
                        deployer.deploy_all(loadgen_exec, emu_packages)
                        logger.info("Deployed emulator to loadgen %s", loadgen.hostname)

                    # Start emulator on loadgen (512 MB heap — JMeter needs the rest)
                    for pkg in emu_packages:
                        if pkg.run_command:
                            lg_start_cmd = f"{pkg.run_command} 512" if loadgen.os_family.value != "windows" else pkg.run_command
                            logger.info("Starting emulator on loadgen %s: %s", loadgen.hostname, lg_start_cmd)
                            result = loadgen_exec.execute(lg_start_cmd, timeout_sec=60)
                            if not result.success:
                                raise RuntimeError(
                                    f"Emulator start on loadgen {loadgen.hostname} failed: {result.stderr}"
                                )

                    # Validate emulator responding on loadgen
                    # start.sh already does a 30s health check, so if we get here it should be up.
                    # Do a quick verify — if start.sh passed, this is just a confirmation.
                    emu_port = self._config.emulator.emulator_api_port
                    logger.info("Verifying emulator on loadgen %s (port %d)...", loadgen.hostname, emu_port)

                    # Check if emulator process is running
                    proc_check = loadgen_exec.execute("pgrep -f '[e]mulator.jar' -c 2>/dev/null || echo 0")
                    proc_count = proc_check.stdout.strip().split('\n')[-1].strip()
                    logger.info("Emulator process count on %s: %s", loadgen.hostname, proc_count)

                    # Check if port is listening
                    port_check = loadgen_exec.execute(f"ss -tlnp | grep :{emu_port} || echo 'port not listening'")
                    logger.info("Port %d status on %s: %s", emu_port, loadgen.hostname, port_check.stdout.strip())

                    # Health check via curl/wget/python
                    health_result = loadgen_exec.execute(
                        f"curl -sf http://localhost:{emu_port}/health 2>&1 || "
                        f"wget -qO- http://localhost:{emu_port}/health 2>&1 || "
                        f"python3 -c \"import urllib.request; print(urllib.request.urlopen('http://localhost:{emu_port}/health').read().decode())\" 2>&1"
                    )
                    if health_result.success:
                        logger.info("Emulator health check passed on loadgen %s", loadgen.hostname)
                    else:
                        # Log everything for debugging
                        log_check = loadgen_exec.execute("tail -20 ~/emulator.log 2>/dev/null || tail -20 /data/emulator/emulator.log 2>/dev/null || echo 'no log'")
                        logger.error("Emulator log on %s: %s", loadgen.hostname, log_check.stdout.strip())
                        raise RuntimeError(
                            f"Emulator health check failed on loadgen {loadgen.hostname}. "
                            f"proc_count={proc_count}, port_check={port_check.stdout.strip()}, "
                            f"health_stdout={health_result.stdout.strip()}, health_stderr={health_result.stderr.strip()}"
                        )
            finally:
                loadgen_exec.close()

        # Transition based on test type
        if test_run.test_type in (
            BaselineTestType.new_baseline,
            BaselineTestType.compare_with_new_calibration,
        ):
            # Set current LP to first
            sm.update_current_profile(session, test_run, load_profiles[0].id)
            sm.transition(session, test_run, BaselineTestState.deploying_calibration)
        else:
            # compare: skip calibration, go to testing
            sm.update_current_profile(session, test_run, load_profiles[0].id)
            sm.update_current_cycle(session, test_run, 1)
            sm.transition(session, test_run, BaselineTestState.deploying_testing)

    # ------------------------------------------------------------------
    # Robust snapshot restore with retry + validation
    # ------------------------------------------------------------------
    @staticmethod
    def _restore_with_retry(
        provider, server_infra_ref, snap_provider_ref, snap_name, hostname,
        expected_snapshot_id=None, max_revert_attempts=3, max_power_on_attempts=2,
    ) -> Optional[str]:
        """Revert snapshot with retries + validation + power-on retries.

        Returns new_ip if changed (Vultr), else None.
        Raises RuntimeError if all attempts fail.
        """
        new_ip = None
        for revert_attempt in range(1, max_revert_attempts + 1):
            logger.info(
                "Restoring snapshot '%s' on %s (revert attempt %d/%d)",
                snap_name, hostname, revert_attempt, max_revert_attempts,
            )
            try:
                new_ip = provider.restore_snapshot(server_infra_ref, snap_provider_ref)
            except Exception as e:
                logger.warning("Revert attempt %d failed for %s: %s", revert_attempt, hostname, e)
                if revert_attempt == max_revert_attempts:
                    raise RuntimeError(
                        f"Snapshot restore failed on {hostname} after {max_revert_attempts} attempts: {e}"
                    )
                import time
                time.sleep(10)
                continue

            # Validate revert completed (if provider supports current snapshot query)
            if expected_snapshot_id:
                current = provider.get_current_snapshot_id(server_infra_ref)
                if current and current != expected_snapshot_id:
                    logger.warning(
                        "Snapshot validation failed on %s: expected=%s, current=%s (attempt %d)",
                        hostname, expected_snapshot_id, current, revert_attempt,
                    )
                    if revert_attempt == max_revert_attempts:
                        raise RuntimeError(
                            f"Snapshot validation failed on {hostname}: "
                            f"expected={expected_snapshot_id}, got={current}"
                        )
                    continue
                elif current:
                    logger.info("Snapshot validated on %s: current=%s", hostname, current)

            # Power on with retries
            vm_ready = False
            for power_attempt in range(1, max_power_on_attempts + 1):
                logger.info(
                    "Waiting for VM ready on %s (power attempt %d/%d)",
                    hostname, power_attempt, max_power_on_attempts,
                )
                vm_ready = provider.wait_for_vm_ready(server_infra_ref, timeout_sec=180)
                if vm_ready:
                    break
                logger.warning("VM %s not ready. Trying explicit power on...", hostname)
                try:
                    provider.power_on(server_infra_ref)
                except Exception as e:
                    logger.warning("Power on attempt failed for %s: %s", hostname, e)

            if vm_ready:
                logger.info("VM %s is ready after revert attempt %d", hostname, revert_attempt)
                return new_ip

            logger.warning(
                "VM %s not ready after revert attempt %d. Will retry full revert.",
                hostname, revert_attempt,
            )

        raise RuntimeError(
            f"VM {hostname} not reachable after {max_revert_attempts} revert attempts "
            f"with {max_power_on_attempts} power-on attempts each. Check hypervisor console."
        )

    # ------------------------------------------------------------------
    # State: DEPLOYING_CALIBRATION (per LP)
    # ------------------------------------------------------------------
    def _do_deploying_calibration(self, session: Session, test_run: BaselineTestRunORM) -> None:
        """Set up targets and loadgen for one calibration LP."""
        lab, scenario, targets, load_profiles, duration_overrides = self._load_context(session, test_run)

        current_lp_id = test_run.current_load_profile_id
        current_lp = session.get(LoadProfileORM, current_lp_id)

        resolver = PackageResolver()
        deployer = PackageDeployer(use_sudo=False)
        orchestrator_url = self._get_orchestrator_url()

        hyp_cred = self._credentials.get_hypervisor_credential(lab.hypervisor_type.value)
        provider = create_hypervisor_provider(
            hypervisor_type=lab.hypervisor_type.value,
            url=lab.hypervisor_manager_url,
            port=lab.hypervisor_manager_port,
            credential=hyp_cred,
        )

        # Set all target states
        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            self._set_target_state(
                session, target_orm, BaselineTargetState.deploying_calibration,
                load_profile_id=current_lp_id,
            )

        # ── LP-level setup (loadgen, per target) ──
        artifacts_dir = Path(self._config.artifacts_dir)

        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            loadgen_cred = self._credentials.get_server_credential(
                loadgen.id, loadgen.os_family.value,
            )
            loadgen_exec = create_executor(
                os_family=loadgen.os_family.value,
                host=loadgen.ip_address,
                username=loadgen_cred.username,
                password=loadgen_cred.password,
            )
            try:
                # Kill stale JMeter for this target's IP (every target, not just first per loadgen)
                jmeter_ctrl = JMeterController(
                    executor=loadgen_exec,
                    jmeter_bin="/data/jmeter/bin/jmeter",
                    os_family=loadgen.os_family.value,
                )
                jmeter_ctrl.kill_for_target(server.ip_address)

                run_dir = f"/data/jmeter/runs/baseline_{test_run.id}/lg_{loadgen.id}/target_{server.id}"

                # Create/clean run dir
                loadgen_exec.execute(f"rm -rf {run_dir}")
                loadgen_exec.execute(f"mkdir -p {run_dir}")


                # Upload JMX template (unified server-steady.jmx for all server templates)
                local_jmx = str(artifacts_dir / "jmx" / self._jmx_filename_for(scenario))
                loadgen_exec.upload(local_jmx, f"{run_dir}/test.jmx")

                # Upload kill script
                local_kill_script = str(artifacts_dir / "scripts" / "jmeter_kill.py")
                self._ensure_upload(loadgen_exec, local_kill_script, "/data/jmeter/bin/jmeter_kill.py")
                loadgen_exec.execute("chmod +x /data/jmeter/bin/jmeter_kill.py")

                # Upload calibration CSV
                self._deploy_calibration_csv(
                    loadgen_exec, run_dir, scenario, test_run.id, server.id,
                )

                # Validate files
                self._validate_remote_file(loadgen_exec, f"{run_dir}/test.jmx", "JMX template")
                self._validate_remote_file(loadgen_exec, f"{run_dir}/calibration_ops.csv", "Calibration CSV")
                self._validate_remote_file(loadgen_exec, "/data/jmeter/bin/jmeter_kill.py", "Kill script")
            finally:
                loadgen_exec.close()

        # ── Per-cycle setup (target): revert + deploy emulator — PARALLEL ──
        # Calibration is always 1 cycle per LP
        is_first_lp = (load_profiles[0].id == current_lp_id)
        emulator_port = self._config.emulator.emulator_api_port
        emu_grp_id = lab.emulator_package_grp_id
        scenario_id = test_run.scenario_id
        reset_retry_cfg = self._config.reset_retry
        test_run_id = test_run.id

        def _deploy_one_cal_target(target_info):
            """Revert snapshot + deploy emulator on one target. Own DB session for discovery."""
            (target_orm_id, server_id, server_hostname, server_ip,
             server_os_family, server_infra_ref, snap_provider_ref, snap_name) = target_info

            thread_session = SessionLocal()
            try:
                # Revert snapshot with retry + validation + power-on retry
                new_ip = BaselineOrchestrator._restore_with_retry(
                    provider, server_infra_ref, snap_provider_ref,
                    snap_name, server_hostname,
                )
                actual_ip = server_ip
                if new_ip and new_ip != server_ip:
                    actual_ip = new_ip
                    srv = thread_session.get(ServerORM, server_id)
                    srv.ip_address = new_ip
                    thread_session.commit()

                def _re_revert_cal():
                    return BaselineOrchestrator._restore_with_retry(
                        provider, server_infra_ref, snap_provider_ref,
                        snap_name, server_hostname,
                    )

                new_host = wait_for_ssh_with_reset_retry(
                    host=actual_ip,
                    os_family=server_os_family,
                    timeout_sec=180,
                    reset_retry_cfg=reset_retry_cfg,
                    provider=provider,
                    server_infra_ref=server_infra_ref,
                    test_run_id=test_run_id,
                    server_id=server_id,
                    stage_name="deploying_calibration",
                    cycle_number=1,
                    restore_entry_snapshot=_re_revert_cal,
                    session_factory=SessionLocal,
                )
                if new_host and new_host != actual_ip:
                    actual_ip = new_host
                    srv = thread_session.get(ServerORM, server_id)
                    srv.ip_address = new_host
                    thread_session.commit()

                # Discovery (first LP only)
                if is_first_lp:
                    try:
                        discovery_dir = Path(__file__).resolve().parent.parent.parent.parent / "discovery"
                        discovery = DiscoveryService(self._credentials, discovery_dir)
                        scenario_obj = thread_session.get(ScenarioORM, scenario_id)
                        agents = list(scenario_obj.agents) if scenario_obj else []
                        srv = thread_session.get(ServerORM, server_id)
                        disc_result = discovery._discover_target(srv, agents)
                        t_orm = thread_session.get(BaselineTestRunTargetORM, target_orm_id)
                        if disc_result.os_discovery:
                            t_orm.os_kind = disc_result.os_discovery.os_kind
                            t_orm.os_major_ver = disc_result.os_discovery.os_major_ver
                            t_orm.os_minor_ver = disc_result.os_discovery.os_minor_ver
                        if disc_result.agent_discoveries:
                            t_orm.agent_versions = {
                                d.agent_name: d.discovered_version
                                for d in disc_result.agent_discoveries
                            }
                        thread_session.commit()
                    except Exception as e:
                        logger.warning("Discovery failed for %s (non-fatal): %s", server_hostname, e)

                # Clean slate + emulator deploy
                target_cred = self._credentials.get_server_credential(server_id, server_os_family)
                target_exec = create_executor(
                    os_family=server_os_family,
                    host=actual_ip,
                    username=target_cred.username,
                    password=target_cred.password,
                    orchestrator_url=orchestrator_url,
                )
                try:
                    # Safety: kill stale emulator + clean dirs before dirty check
                    if server_os_family == "windows":
                        from orchestrator.app import app_config
                        wc = app_config.windows
                        target_exec.execute('powershell -Command "Stop-Process -Name *emulator* -Force -ErrorAction SilentlyContinue"')
                        target_exec.execute(
                            'powershell -Command "'
                            f"Remove-Item -Recurse -Force -ErrorAction SilentlyContinue '{wc.emulator_output_dir}\\*';"
                            f"Remove-Item -Recurse -Force -ErrorAction SilentlyContinue '{wc.emulator_stats_dir}\\*'"
                            '"'
                        )
                    else:
                        target_exec.execute("pgrep -f '[e]mulator' | xargs -r kill -9 2>/dev/null; true")
                        target_exec.execute("rm -rf /data/emulator/output/* /data/emulator/stats/* 2>/dev/null; true")

                    self._check_dirty_snapshot(target_exec, thread_session.get(ServerORM, server_id), snap_name)
                    self._check_pending_reboot(target_exec, thread_session.get(ServerORM, server_id), snap_name)

                    if emu_grp_id:
                        emu_packages = resolver.resolve(
                            thread_session, [emu_grp_id], thread_session.get(ServerORM, server_id),
                        )
                        deployer.deploy_all(target_exec, emu_packages)
                        for pkg in emu_packages:
                            if pkg.run_command:
                                start_cmd = pkg.run_command
                                result = target_exec.execute(start_cmd, timeout_sec=60)
                                if not result.success:
                                    raise RuntimeError(f"Emulator start failed on {server_hostname}: {result.stderr}")

                    # Validate emulator responding (via SSH to avoid firewall issues)
                    time.sleep(5)
                    health_result = target_exec.execute(
                        f"curl -sf http://localhost:{emulator_port}/health || "
                        f"curl -sf http://127.0.0.1:{emulator_port}/health"
                    )
                    if health_result.success:
                        logger.info("Emulator health check passed on %s (via SSH)", server_hostname)
                    else:
                        raise RuntimeError(
                            f"Emulator health check failed on {server_hostname}: {health_result.stderr}"
                        )
                finally:
                    target_exec.close()

                return (server_hostname, None)
            except Exception as e:
                logger.error("Deploy calibration failed for %s: %s\n%s", server_hostname, e, traceback.format_exc())
                return (server_hostname, str(e))
            finally:
                thread_session.close()

        # Build plain data tuples for thread function
        deploy_tasks = []
        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            deploy_tasks.append((
                target_orm.id, server.id, server.hostname, server.ip_address,
                server.os_family.value, server.server_infra_ref,
                test_snapshot.provider_ref, test_snapshot.name,
            ))

        # Run all target deploys in parallel
        errors = []
        hostname_to_target = {
            server.hostname: target_orm
            for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets
        }
        with ThreadPoolExecutor(max_workers=len(deploy_tasks)) as pool:
            futures = {pool.submit(_deploy_one_cal_target, t): t for t in deploy_tasks}
            for future in as_completed(futures):
                hostname, err = future.result()
                if err:
                    errors.append(f"[{hostname}] {err}")
                    t_orm = hostname_to_target.get(hostname)
                    if t_orm:
                        session.expire(t_orm)
                        self._set_target_state(
                            session, t_orm, BaselineTargetState.failed,
                            error_message=f"[LP={current_lp.name}] {err}",
                        )

        # Strict barrier: any failure -> test fails
        if errors:
            raise RuntimeError(
                f"Deploy calibration failed for {len(errors)}/{len(deploy_tasks)} target(s) "
                f"[LP={current_lp.name}]:\n" + "\n".join(errors)
            )

        # Refresh main session after parallel threads committed changes
        session.expire_all()

        # ── BARRIER: all targets deployed for calibration ──
        sm.transition(session, test_run, BaselineTestState.calibrating)

    # ------------------------------------------------------------------
    # State: CALIBRATING (single LP, parallel per target)
    # ------------------------------------------------------------------
    def _do_calibration(self, session: Session, test_run: BaselineTestRunORM) -> None:
        lab, scenario, targets, load_profiles, duration_overrides = self._load_context(session, test_run)

        current_lp_id = test_run.current_load_profile_id
        current_lp = session.get(LoadProfileORM, current_lp_id)

        emulator_port = self._config.emulator.emulator_api_port
        needs_pool = scenario.template_type in self._POOL_HEAP_PERCENT
        cal_config = self._config.calibration
        stats_interval = self._config.stats.collect_interval_sec
        results_dir = self._config.results_dir
        test_run_id = test_run.id
        scenario_template = scenario.template_type

        def _calibrate_one_target(target_info):
            (target_orm_id, server_id, server_hostname, server_ip,
             server_os_family, loadgen_id, loadgen_ip, loadgen_os_family,
             partner_id, output_folders, service_monitor_patterns,
             lp_id, lp_name, lp_cpu_min, lp_cpu_max, lp_ramp, lp_duration) = target_info

            thread_session = SessionLocal()
            if cal_config.method == "v2":
                from orchestrator.core.calibration_v2 import DistributionCalibrationEngine
                calibration_engine = DistributionCalibrationEngine(cal_config)
            else:
                calibration_engine = CalibrationEngine(cal_config)
            try:
                loadgen_cred = self._credentials.get_server_credential(loadgen_id, loadgen_os_family)
                loadgen_exec = create_executor(
                    os_family=loadgen_os_family,
                    host=loadgen_ip,
                    username=loadgen_cred.username,
                    password=loadgen_cred.password,
                )
                try:
                    em_client = EmulatorClient(host=server_ip, port=emulator_port)

                    # Configure emulator
                    partner_fqdn = "localhost"
                    if partner_id and partner_id != server_id:
                        partner_server = thread_session.get(ServerORM, partner_id)
                        partner_fqdn = partner_server.ip_address
                    if output_folders:
                        out_folders = [f.strip() for f in output_folders.split(",") if f.strip()]
                    elif server_os_family == "windows":
                        from orchestrator.app import app_config
                        out_folders = [app_config.windows.emulator_output_dir]
                    else:
                        out_folders = ["/data/emulator/output"]
                    logger.info(
                        "Emulator set_config (calibration) host=%s: output_folders=%s "
                        "(source=%s)", server_hostname, out_folders,
                        "target.output_folders" if output_folders else "default",
                    )
                    em_client.set_config(
                        output_folders=out_folders,
                        partner={"fqdn": partner_fqdn, "port": emulator_port},
                        stats={"default_interval_sec": stats_interval},
                        service_monitor_patterns=service_monitor_patterns,
                    )

                    jmeter_ctrl = JMeterController(
                        executor=loadgen_exec,
                        jmeter_bin="/data/jmeter/bin/jmeter",
                        os_family=loadgen_os_family,
                    )
                    jmeter_ctrl.kill_for_target(server_ip)

                    # Template -J overrides (e.g. intensity for the transactional
                    # template). MUST match what _do_execution passes, otherwise
                    # the calibrated thread count would not reproduce.
                    extra_props = BaselineOrchestrator._template_extra_properties(scenario_template)
                    if extra_props:
                        logger.info(
                            "Calibration for %s: template %s JMeter properties %s",
                            server_hostname, scenario_template.value, extra_props,
                        )
                    if needs_pool:
                        BaselineOrchestrator._setup_pool(em_client, scenario_template)

                    run_dir = f"/data/jmeter/runs/baseline_{test_run_id}/lg_{loadgen_id}/target_{server_id}"

                    lp = thread_session.get(LoadProfileORM, lp_id)
                    server_orm = thread_session.get(ServerORM, server_id)
                    test_run_orm = thread_session.get(BaselineTestRunORM, test_run_id)

                    ctx = CalibrationContext(
                        server=server_orm,
                        load_profile=lp,
                        emulator_client=em_client,
                        jmeter_controller=jmeter_ctrl,
                        jmx_path=f"{run_dir}/test.jmx",
                        ops_sequence_path=f"{run_dir}/calibration_ops.csv",
                        emulator_port=emulator_port,
                        test_run_id=test_run_id,
                        results_dir=results_dir,
                        extra_properties=extra_props,
                    )

                    # Look up previous profile's calibration for this server
                    # to use as starting hint (skip redundant bracket probes)
                    prev_threads = 0
                    prev_cals = thread_session.query(CalibrationResultORM).filter(
                        CalibrationResultORM.baseline_test_run_id == test_run_id,
                        CalibrationResultORM.server_id == server_id,
                        CalibrationResultORM.status == "completed",
                        CalibrationResultORM.load_profile_id != lp_id,
                    ).order_by(CalibrationResultORM.thread_count.desc()).all()
                    # Pick the highest completed thread count that's below our target
                    for pc in prev_cals:
                        if pc.thread_count and pc.thread_count > 0:
                            prev_threads = pc.thread_count
                            logger.info(
                                "Using previous calibration hint: server=%s, "
                                "prev_profile=%s, prev_threads=%d",
                                server_hostname, pc.load_profile_id, prev_threads,
                            )
                            break

                    thread_count = calibration_engine.calibrate(
                        thread_session, test_run_orm, ctx,
                        start_from_threads=prev_threads,
                    )
                    logger.info(
                        "Calibrated: server=%s, profile='%s', thread_count=%d",
                        server_hostname, lp_name, thread_count,
                    )
                finally:
                    loadgen_exec.close()
                    try:
                        em_client.close()
                    except Exception:
                        pass

                return (server_hostname, None)
            except Exception as e:
                logger.error(
                    "Calibration failed for %s: %s\n%s",
                    server_hostname, e, traceback.format_exc(),
                )
                return (server_hostname, str(e))
            finally:
                thread_session.close()

        # Prepare tasks — single LP only
        dur, ramp = duration_overrides.get(current_lp.id, (current_lp.duration_sec, current_lp.ramp_up_sec))
        cal_tasks = []
        for target_orm, server, loadgen, test_snapshot, _ in targets:
            self._set_target_state(session, target_orm, BaselineTargetState.calibrating)
            cal_tasks.append((
                target_orm.id, server.id, server.hostname, server.ip_address,
                server.os_family.value, loadgen.id, loadgen.ip_address,
                loadgen.os_family.value, target_orm.partner_id,
                target_orm.output_folders, target_orm.service_monitor_patterns,
                current_lp.id, current_lp.name, current_lp.target_cpu_range_min,
                current_lp.target_cpu_range_max, ramp, dur,
            ))

        hostname_to_target = {
            server.hostname: target_orm
            for target_orm, server, loadgen, test_snapshot, _ in targets
        }

        # Group targets by loadgen — serialize within each group to avoid
        # JMeter interference on shared loadgens (start/stop overlap).
        # Different loadgens still run in parallel.
        from collections import defaultdict
        loadgen_groups = defaultdict(list)
        for task in cal_tasks:
            loadgen_ip = task[6]  # loadgen_ip is at index 6
            loadgen_groups[loadgen_ip].append(task)

        def _run_loadgen_group(group_tasks):
            """Calibrate targets sharing a loadgen one at a time."""
            group_results = []
            for task in group_tasks:
                hostname, err = _calibrate_one_target(task)
                group_results.append((hostname, err))
                if err:
                    break  # Strict barrier: stop group on first failure
            return group_results

        errors = []
        with ThreadPoolExecutor(max_workers=len(loadgen_groups)) as pool:
            futures = {
                pool.submit(_run_loadgen_group, tasks): lg_ip
                for lg_ip, tasks in loadgen_groups.items()
            }
            for future in as_completed(futures):
                for hostname, err in future.result():
                    if err:
                        errors.append(f"[{hostname}] {err}")
                        t_orm = hostname_to_target.get(hostname)
                        if t_orm:
                            session.expire(t_orm)
                            self._set_target_state(
                                session, t_orm, BaselineTargetState.failed,
                                error_message=f"[LP={current_lp.name}] {err}",
                            )

        # Strict barrier: any failure -> test fails
        if errors:
            raise RuntimeError(
                f"Calibration failed for {len(errors)}/{len(cal_tasks)} target(s) "
                f"[LP={current_lp.name}]:\n" + "\n".join(errors)
            )

        session.expire_all()
        sm.transition(session, test_run, BaselineTestState.generating)

    # ------------------------------------------------------------------
    # State: GENERATING (single LP, parallel per target)
    # ------------------------------------------------------------------
    def _do_generation(self, session: Session, test_run: BaselineTestRunORM) -> None:
        lab, scenario, targets, load_profiles, duration_overrides = self._load_context(session, test_run)

        current_lp_id = test_run.current_load_profile_id
        current_lp = session.get(LoadProfileORM, current_lp_id)

        import sys
        gen_root = str(Path(__file__).resolve().parents[4] / "db-assets")
        if gen_root not in sys.path:
            sys.path.insert(0, gen_root)
        from generator.generators.ops_sequence_generator import OpsSequenceGenerator

        test_run_id = test_run.id
        generated_dir = self._config.generated_dir

        def _generate_one_target(target_info):
            (server_id, server_hostname, loadgen_id, loadgen_ip,
             loadgen_os_family, lp_id, lp_name, lp_duration) = target_info

            thread_session = SessionLocal()
            try:
                loadgen_cred = self._credentials.get_server_credential(loadgen_id, loadgen_os_family)
                loadgen_exec = create_executor(
                    os_family=loadgen_os_family,
                    host=loadgen_ip,
                    username=loadgen_cred.username,
                    password=loadgen_cred.password,
                )
                try:
                    run_dir = f"/data/jmeter/runs/baseline_{test_run_id}/lg_{loadgen_id}/target_{server_id}"

                    cal = thread_session.query(CalibrationResultORM).filter(
                        CalibrationResultORM.baseline_test_run_id == test_run_id,
                        CalibrationResultORM.server_id == server_id,
                        CalibrationResultORM.load_profile_id == lp_id,
                    ).first()
                    if not cal:
                        raise RuntimeError(f"No calibration result for server {server_id} / profile {lp_id}")
                    thread_count = cal.thread_count

                    seq_count = OpsSequenceGenerator.calculate_sequence_length(
                        thread_count=thread_count, duration_sec=lp_duration,
                    )

                    gen = self._create_generator_for_template(scenario, str(test_run_id), lp_name)
                    ops = gen.generate(seq_count)

                    local_dir = Path(generated_dir) / str(test_run_id) / "ops_sequences" / str(server_id)
                    local_dir.mkdir(parents=True, exist_ok=True)
                    local_path = str(local_dir / f"ops_sequence_{lp_name}.csv")
                    gen.write_csv(ops, local_path)

                    remote_path = f"{run_dir}/ops_sequence_{lp_name}.csv"
                    loadgen_exec.upload(local_path, remote_path)

                    # Validate
                    self._validate_remote_file(loadgen_exec, remote_path, f"Ops sequence for {lp_name}")

                    logger.info(
                        "Generated ops sequence for server %s: %s (%d rows, threads=%d) profile '%s'",
                        server_hostname, local_path, seq_count, thread_count, lp_name,
                    )
                finally:
                    loadgen_exec.close()
                return (server_hostname, None)
            except Exception as e:
                logger.error("Generation failed for %s: %s\n%s", server_hostname, e, traceback.format_exc())
                return (server_hostname, str(e))
            finally:
                thread_session.close()

        # Prepare tasks — single LP
        dur, _ = duration_overrides.get(current_lp.id, (current_lp.duration_sec, current_lp.ramp_up_sec))
        gen_tasks = []
        for target_orm, server, loadgen, test_snapshot, _ in targets:
            self._set_target_state(session, target_orm, BaselineTargetState.generating)
            gen_tasks.append((
                server.id, server.hostname, loadgen.id, loadgen.ip_address,
                loadgen.os_family.value, current_lp.id, current_lp.name, dur,
            ))

        hostname_to_target = {
            server.hostname: target_orm
            for target_orm, server, loadgen, test_snapshot, _ in targets
        }

        # Run generation in parallel — strict barrier
        errors = []
        with ThreadPoolExecutor(max_workers=len(gen_tasks)) as pool:
            futures = {pool.submit(_generate_one_target, t): t for t in gen_tasks}
            for future in as_completed(futures):
                hostname, err = future.result()
                if err:
                    errors.append(f"[{hostname}] {err}")
                    t_orm = hostname_to_target.get(hostname)
                    if t_orm:
                        session.expire(t_orm)
                        self._set_target_state(
                            session, t_orm, BaselineTargetState.failed,
                            error_message=f"[LP={current_lp.name}] {err}",
                        )

        if errors:
            raise RuntimeError(
                f"Generation failed for {len(errors)}/{len(gen_tasks)} target(s) "
                f"[LP={current_lp.name}]:\n" + "\n".join(errors)
            )

        # Determine next state
        next_cal_lp = self._next_cal_iteration(test_run, load_profiles)
        if next_cal_lp is not None:
            # More calibration LPs
            sm.update_current_profile(session, test_run, next_cal_lp)
            sm.transition(session, test_run, BaselineTestState.deploying_calibration)
        else:
            # All cal done -> first test LP, cycle 1
            sm.update_current_profile(session, test_run, load_profiles[0].id)
            sm.update_current_cycle(session, test_run, 1)
            sm.transition(session, test_run, BaselineTestState.deploying_testing)

    # ------------------------------------------------------------------
    # State: DEPLOYING_TESTING (per LP x cycle)
    # ------------------------------------------------------------------
    def _do_deploying_testing(self, session: Session, test_run: BaselineTestRunORM) -> None:
        """Set up targets and loadgen for one test cycle."""
        lab, scenario, targets, load_profiles, duration_overrides = self._load_context(session, test_run)

        current_lp_id = test_run.current_load_profile_id
        current_lp = session.get(LoadProfileORM, current_lp_id)
        current_cycle = test_run.current_cycle

        resolver = PackageResolver()
        deployer = PackageDeployer(use_sudo=False)
        orchestrator_url = self._get_orchestrator_url()
        artifacts_dir = Path(self._config.artifacts_dir)

        hyp_cred = self._credentials.get_hypervisor_credential(lab.hypervisor_type.value)
        provider = create_hypervisor_provider(
            hypervisor_type=lab.hypervisor_type.value,
            url=lab.hypervisor_manager_url,
            port=lab.hypervisor_manager_port,
            credential=hyp_cred,
        )

        # Set all target states
        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            self._set_target_state(
                session, target_orm, BaselineTargetState.deploying_testing,
                load_profile_id=current_lp_id,
            )

        is_first_cycle = (current_cycle == 1)

        # ── LP-level setup (first cycle of each LP only) ──
        if is_first_cycle:
            for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
                loadgen_cred = self._credentials.get_server_credential(
                    loadgen.id, loadgen.os_family.value,
                )
                loadgen_exec = create_executor(
                    os_family=loadgen.os_family.value,
                    host=loadgen.ip_address,
                    username=loadgen_cred.username,
                    password=loadgen_cred.password,
                )
                try:
                    run_dir = f"/data/jmeter/runs/baseline_{test_run.id}/lg_{loadgen.id}/target_{server.id}"

                    # Clean run dir (remove previous LP's artifacts)
                    loadgen_exec.execute(f"rm -rf {run_dir}")
                    loadgen_exec.execute(f"mkdir -p {run_dir}")
    

                    # Upload JMX template. All server templates share
                    # server-steady.jmx — the ops CSV decides the op mix, so this
                    # must NOT be derived from the template name.
                    jmx_template_name = self._jmx_filename_for(scenario)
                    local_jmx = str(artifacts_dir / "jmx" / jmx_template_name)
                    loadgen_exec.upload(local_jmx, f"{run_dir}/test.jmx")

                    # Upload kill script
                    local_kill_script = str(artifacts_dir / "scripts" / "jmeter_kill.py")
                    self._ensure_upload(loadgen_exec, local_kill_script, "/data/jmeter/bin/jmeter_kill.py")
                    loadgen_exec.execute("chmod +x /data/jmeter/bin/jmeter_kill.py")

                    # Upload ops sequence CSV from local copy (or stored data for compare)
                    if test_run.test_type == BaselineTestType.compare and compare_snapshot:
                        self._deploy_stored_jmx_data(
                            session, loadgen_exec, run_dir, compare_snapshot, [current_lp],
                        )
                    else:
                        local_ops = str(
                            Path(self._config.generated_dir) / str(test_run.id)
                            / "ops_sequences" / str(server.id) / f"ops_sequence_{current_lp.name}.csv"
                        )
                        loadgen_exec.upload(local_ops, f"{run_dir}/ops_sequence_{current_lp.name}.csv")

                    # Validate files
                    self._validate_remote_file(loadgen_exec, f"{run_dir}/test.jmx", "JMX template")
                    self._validate_remote_file(
                        loadgen_exec, f"{run_dir}/ops_sequence_{current_lp.name}.csv",
                        f"Ops sequence for {current_lp.name}",
                    )
                    self._validate_remote_file(loadgen_exec, "/data/jmeter/bin/jmeter_kill.py", "Kill script")
                finally:
                    loadgen_exec.close()

        # ── Per-cycle setup (every cycle) ──

        # Kill stale JMeter + clean previous cycle artifacts on loadgens
        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            loadgen_cred = self._credentials.get_server_credential(
                loadgen.id, loadgen.os_family.value,
            )
            loadgen_exec = create_executor(
                os_family=loadgen.os_family.value,
                host=loadgen.ip_address,
                username=loadgen_cred.username,
                password=loadgen_cred.password,
            )
            try:
                run_dir = f"/data/jmeter/runs/baseline_{test_run.id}/lg_{loadgen.id}/target_{server.id}"

                # Kill stale JMeter for this target's IP
                jmeter_ctrl = JMeterController(
                    executor=loadgen_exec,
                    jmeter_bin="/data/jmeter/bin/jmeter",
                    os_family=loadgen.os_family.value,
                )
                jmeter_ctrl.kill_for_target(server.ip_address)

                # Clean previous cycle artifacts (fixed names on loadgen)
                loadgen_exec.execute(f"rm -f {run_dir}/results.jtl {run_dir}/jmeter.log")
            finally:
                loadgen_exec.close()

        # Revert + deploy emulator on each target — PARALLEL
        emulator_port = self._config.emulator.emulator_api_port
        emu_grp_id = lab.emulator_package_grp_id
        reset_retry_cfg = self._config.reset_retry
        test_run_id = test_run.id
        cycle_number = current_cycle

        def _deploy_one_test_target(target_info):
            """Revert snapshot + deploy emulator on one target for testing."""
            (server_id, server_hostname, server_ip, server_os_family,
             server_infra_ref, snap_provider_ref, snap_name) = target_info

            thread_session = SessionLocal()
            try:
                # Revert snapshot with retry + validation + power-on retry
                new_ip = BaselineOrchestrator._restore_with_retry(
                    provider, server_infra_ref, snap_provider_ref,
                    snap_name, server_hostname,
                )
                actual_ip = server_ip
                if new_ip and new_ip != server_ip:
                    actual_ip = new_ip
                    srv = thread_session.get(ServerORM, server_id)
                    srv.ip_address = new_ip
                    thread_session.commit()

                def _re_revert_test():
                    return BaselineOrchestrator._restore_with_retry(
                        provider, server_infra_ref, snap_provider_ref,
                        snap_name, server_hostname,
                    )

                new_host = wait_for_ssh_with_reset_retry(
                    host=actual_ip,
                    os_family=server_os_family,
                    timeout_sec=180,
                    reset_retry_cfg=reset_retry_cfg,
                    provider=provider,
                    server_infra_ref=server_infra_ref,
                    test_run_id=test_run_id,
                    server_id=server_id,
                    stage_name="deploying_testing",
                    cycle_number=cycle_number,
                    restore_entry_snapshot=_re_revert_test,
                    session_factory=SessionLocal,
                )
                if new_host and new_host != actual_ip:
                    actual_ip = new_host
                    srv = thread_session.get(ServerORM, server_id)
                    srv.ip_address = new_host
                    thread_session.commit()

                target_cred = self._credentials.get_server_credential(server_id, server_os_family)
                target_exec = create_executor(
                    os_family=server_os_family,
                    host=actual_ip,
                    username=target_cred.username,
                    password=target_cred.password,
                    orchestrator_url=orchestrator_url,
                )
                try:
                    # Safety: kill stale emulator + clean dirs before dirty check
                    if server_os_family == "windows":
                        from orchestrator.app import app_config
                        wc = app_config.windows
                        target_exec.execute('powershell -Command "Stop-Process -Name *emulator* -Force -ErrorAction SilentlyContinue"')
                        target_exec.execute(
                            'powershell -Command "'
                            f"Remove-Item -Recurse -Force -ErrorAction SilentlyContinue '{wc.emulator_output_dir}\\*';"
                            f"Remove-Item -Recurse -Force -ErrorAction SilentlyContinue '{wc.emulator_stats_dir}\\*'"
                            '"'
                        )
                    else:
                        target_exec.execute("pgrep -f '[e]mulator' | xargs -r kill -9 2>/dev/null; true")
                        target_exec.execute("rm -rf /data/emulator/output/* /data/emulator/stats/* 2>/dev/null; true")

                    self._check_dirty_snapshot(target_exec, thread_session.get(ServerORM, server_id), snap_name)
                    self._check_pending_reboot(target_exec, thread_session.get(ServerORM, server_id), snap_name)

                    if emu_grp_id:
                        emu_packages = resolver.resolve(
                            thread_session, [emu_grp_id], thread_session.get(ServerORM, server_id),
                        )
                        deployer.deploy_all(target_exec, emu_packages)
                        for pkg in emu_packages:
                            if pkg.run_command:
                                start_cmd = pkg.run_command
                                result = target_exec.execute(start_cmd, timeout_sec=60)
                                if not result.success:
                                    raise RuntimeError(f"Emulator start failed on {server_hostname}: {result.stderr}")

                    # Validate emulator responding (via SSH to avoid firewall issues)
                    time.sleep(5)
                    health_result = target_exec.execute(
                        f"curl -sf http://localhost:{emulator_port}/health || "
                        f"curl -sf http://127.0.0.1:{emulator_port}/health"
                    )
                    if health_result.success:
                        logger.info("Emulator health check passed on %s (via SSH)", server_hostname)
                    else:
                        raise RuntimeError(
                            f"Emulator health check failed on {server_hostname}: {health_result.stderr}"
                        )
                finally:
                    target_exec.close()

                return (server_hostname, None)
            except Exception as e:
                logger.error("Deploy testing failed for %s: %s\n%s", server_hostname, e, traceback.format_exc())
                return (server_hostname, str(e))
            finally:
                thread_session.close()

        deploy_tasks = []
        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            deploy_tasks.append((
                server.id, server.hostname, server.ip_address, server.os_family.value,
                server.server_infra_ref, test_snapshot.provider_ref, test_snapshot.name,
            ))

        errors = []
        hostname_to_target = {
            server.hostname: target_orm
            for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets
        }
        with ThreadPoolExecutor(max_workers=len(deploy_tasks)) as pool:
            futures = {pool.submit(_deploy_one_test_target, t): t for t in deploy_tasks}
            for future in as_completed(futures):
                hostname, err = future.result()
                if err:
                    errors.append(f"[{hostname}] {err}")
                    t_orm = hostname_to_target.get(hostname)
                    if t_orm:
                        session.expire(t_orm)
                        self._set_target_state(
                            session, t_orm, BaselineTargetState.failed,
                            error_message=f"[LP={current_lp.name}, cycle={current_cycle}] {err}",
                        )

        if errors:
            raise RuntimeError(
                f"Deploy testing failed for {len(errors)}/{len(deploy_tasks)} target(s) "
                f"[LP={current_lp.name}, cycle={current_cycle}]:\n" + "\n".join(errors)
            )

        session.expire_all()

        # ── BARRIER: all targets ready for execution ──
        sm.transition(session, test_run, BaselineTestState.executing)

    # ------------------------------------------------------------------
    # State: EXECUTING (single LP, single cycle — inlined)
    # ------------------------------------------------------------------
    def _do_execution(self, session: Session, test_run: BaselineTestRunORM) -> None:
        lab, scenario, targets, load_profiles, duration_overrides = self._load_context(session, test_run)

        current_lp_id = test_run.current_load_profile_id
        current_lp = session.get(LoadProfileORM, current_lp_id)
        current_cycle = test_run.current_cycle
        needs_pool = scenario.template_type in self._POOL_HEAP_PERCENT
        emulator_port = self._config.emulator.emulator_api_port

        eff_duration, eff_ramp_up = duration_overrides.get(
            current_lp.id, (current_lp.duration_sec, current_lp.ramp_up_sec),
        )

        logger.info(
            "Executing LP='%s' cycle=%d/%d on %d targets (duration=%ds, ramp_up=%ds)",
            current_lp.name, current_cycle, test_run.cycle_count,
            len(targets), eff_duration, eff_ramp_up,
        )

        # Set target states
        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            self._set_target_state(session, target_orm, BaselineTargetState.executing)

        # Monitored agents under test in this run (folds child-run agent sets +
        # per-target tested_agent). Empty for a plain base/OS run -> the Agent
        # Startup + presence gate below is skipped for base captures.
        from orchestrator.core.live_action import resolve_run_agent_ids
        from orchestrator.core.agent_startup import run_agent_startup
        from orchestrator.services.agent_presence import detect_agent
        from orchestrator.models.orm import AgentORM
        run_agent_ids = resolve_run_agent_ids(
            session, test_run.id, [t[0] for t in targets])

        # ── Phase A: Configure emulators + start stats ──
        target_resources = []
        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            target_cred = self._credentials.get_server_credential(server.id, server.os_family.value)
            target_exec = create_executor(
                os_family=server.os_family.value,
                host=server.ip_address,
                username=target_cred.username,
                password=target_cred.password,
                orchestrator_url=self._get_orchestrator_url(),
            )
            em_client = EmulatorClient(host=server.ip_address, port=emulator_port)

            # ── Agent Startup + presence gate (agent captures only) ──
            # The test snapshot is disk-only (memory=False), so after revert an
            # agent whose service isn't auto-start comes back DEAD. Run each
            # monitored agent's Agent Startup steps, then hard-verify presence:
            # a target that should have the agent but doesn't is failed FAST
            # rather than silently recording 0 stats. Base/OS captures
            # captures have run_agent_ids empty and are skipped. NOTE: in
            # baseline-compare the per-target tested_agent_id is None — the
            # agents come from the run's subgroup (run_agent_ids), so we gate on
            # run_agent_ids, NOT tested_agent_id (which was wrong and skipped).
            logger.info(
                "PREFLIGHT GATE [build=agent_startup2] reached for %s: "
                "tested_agent_id=%s run_agent_ids=%s -> %s",
                server.hostname, target_orm.tested_agent_id, run_agent_ids,
                "RUN startup+presence" if run_agent_ids
                else "SKIP (run has no agents -> base/OS capture)")
            if run_agent_ids:
                # Persist Agent Startup step output + presence-gate diagnostics
                # under results/<run>/preflight/ so they show in the Logs tab.
                preflight_dir = (Path(self._config.results_dir) / str(test_run.id)
                                 / "preflight" / f"server_{server.id}")
                preflight_dir.mkdir(parents=True, exist_ok=True)
                for aid in run_agent_ids:
                    ok, reason = run_agent_startup(
                        session, target_exec, server, aid, target_cred,
                        log_dir=preflight_dir / f"agent_startup_{aid}")
                    if not ok:
                        raise RuntimeError(
                            f"Agent Startup failed on {server.hostname} for agent "
                            f"id={aid}: {reason}")
                for aid in run_agent_ids:
                    agent_obj = session.get(AgentORM, aid)
                    if agent_obj is None:
                        continue
                    pres = detect_agent(session, target_exec, server, agent_obj)
                    try:
                        (preflight_dir / f"presence_{aid}_{agent_obj.name}.txt").write_text(
                            pres.diagnostics or "", encoding="utf-8", errors="replace")
                    except Exception:
                        pass
                    # matched_rule_ids empty => agent has no detection rule for
                    # this OS (not expected on this target) => don't gate on it.
                    if pres.matched_rule_ids and not pres.running:
                        raise RuntimeError(
                            f"Agent '{agent_obj.name}' is NOT running on "
                            f"{server.hostname} after revert to '{test_snapshot.name}' "
                            f"(and Agent Startup). The snapshot is disk-only — set the "
                            f"service to auto-start or add Agent Startup steps, then "
                            f"re-snapshot. Aborting to avoid 0-stat results.\n"
                            f"{pres.diagnostics}")
                logger.info("Pre-flight OK on %s: monitored agents running (%s)",
                            server.hostname, run_agent_ids)

            # Configure emulator
            partner_fqdn = "localhost"
            if target_orm.partner_id and target_orm.partner_id != server.id:
                partner_server = session.get(ServerORM, target_orm.partner_id)
                partner_fqdn = partner_server.ip_address
            if target_orm.output_folders:
                out_folders = [f.strip() for f in target_orm.output_folders.split(",") if f.strip()]
            elif server.os_family.value == "windows":
                from orchestrator.app import app_config
                out_folders = [app_config.windows.emulator_output_dir]
            else:
                out_folders = ["/data/emulator/output"]
            logger.info(
                "Emulator set_config (execution) host=%s: output_folders=%s "
                "(source=%s)", server.hostname, out_folders,
                "target.output_folders" if target_orm.output_folders else "default",
            )
            em_client.set_config(
                output_folders=out_folders,
                partner={"fqdn": partner_fqdn, "port": emulator_port},
                stats={"default_interval_sec": self._config.stats.collect_interval_sec},
                service_monitor_patterns=target_orm.service_monitor_patterns,
            )

            # Get thread_count
            if test_run.test_type == BaselineTestType.compare:
                profile_data = session.query(SnapshotProfileDataORM).filter(
                    SnapshotProfileDataORM.snapshot_id == compare_snapshot.id,
                    SnapshotProfileDataORM.load_profile_id == current_lp.id,
                ).first()
                if not profile_data:
                    raise RuntimeError(f"No stored profile data for compare snapshot / profile {current_lp.id}")
                thread_count = profile_data.thread_count
            else:
                cal = session.query(CalibrationResultORM).filter(
                    CalibrationResultORM.baseline_test_run_id == test_run.id,
                    CalibrationResultORM.server_id == server.id,
                    CalibrationResultORM.load_profile_id == current_lp.id,
                ).first()
                if not cal:
                    raise RuntimeError(f"No calibration result for server {server.id} / profile {current_lp.id}")
                thread_count = cal.thread_count

            # Start stats
            start_resp = em_client.start_test(
                test_run_id=str(test_run.id),
                scenario_id=scenario.name,
                mode="normal",
                collect_interval_sec=self._config.stats.collect_interval_sec,
                thread_count=thread_count,
                duration_sec=eff_duration,
            )
            test_id = start_resp.get("test_id", f"baseline-{test_run.id}-lp{current_lp.id}-srv{server.id}")

            # Template -J overrides (same values calibration ran with) + pool setup
            extra_props = self._template_extra_properties(scenario.template_type)
            if extra_props:
                logger.info(
                    "Execution for %s: template %s JMeter properties %s",
                    server.hostname, scenario.template_type.value, extra_props,
                )
            if needs_pool:
                self._setup_pool(em_client, scenario.template_type)

            loadgen_cred = self._credentials.get_server_credential(loadgen.id, loadgen.os_family.value)
            loadgen_exec = create_executor(
                os_family=loadgen.os_family.value,
                host=loadgen.ip_address,
                username=loadgen_cred.username,
                password=loadgen_cred.password,
            )
            jmeter_ctrl = JMeterController(
                executor=loadgen_exec,
                jmeter_bin="/data/jmeter/bin/jmeter",
                os_family=loadgen.os_family.value,
            )

            run_dir = f"/data/jmeter/runs/baseline_{test_run.id}/lg_{loadgen.id}/target_{server.id}"

            target_resources.append({
                "target_orm": target_orm,
                "server": server,
                "loadgen": loadgen,
                "test_snapshot": test_snapshot,
                "compare_snapshot": compare_snapshot,
                "target_exec": target_exec,
                "em_client": em_client,
                "test_id": test_id,
                "loadgen_exec": loadgen_exec,
                "jmeter_ctrl": jmeter_ctrl,
                "thread_count": thread_count,
                "extra_props": extra_props,
                "run_dir": run_dir,
            })

        # ── Phase B: Start JMeter on all targets ──
        jmeter_pids = []
        for tr in target_resources:
            server = tr["server"]
            try:
                ops_path = f"{tr['run_dir']}/ops_sequence_{current_lp.name}.csv"
                pid = tr["jmeter_ctrl"].start(
                    jmx_path=f"{tr['run_dir']}/test.jmx",
                    jtl_path=f"{tr['run_dir']}/results.jtl",
                    log_path=f"{tr['run_dir']}/jmeter.log",
                    thread_count=tr["thread_count"],
                    ramp_up_sec=eff_ramp_up,
                    duration_sec=86400,
                    target_host=server.ip_address,
                    target_port=emulator_port,
                    ops_sequence_path=ops_path,
                    extra_properties=tr["extra_props"],
                )
                jmeter_pids.append(pid)
                logger.info("Started JMeter for %s (pid=%s)", server.hostname, pid)
            except Exception as e:
                # Kill ALL JMeter on this loadgen
                try:
                    tr["loadgen_exec"].execute("pkill -f jmeter || true")
                except Exception:
                    pass
                raise RuntimeError(f"JMeter start failed on {server.hostname}: {e}")

        # ── Phase C: Wait (load test) + Live Action concurrently ──
        # Live Action runs alongside the load test; we sleep the load-test
        # window and then JOIN the workers, so the test is not finished until
        # all cycles complete (window = max(load duration, live-action total)).
        #
        # Agents only exist for grouped-test CHILD runs (via the child run's
        # agent SET) — a standalone baseline run has no agents, so no Live
        # Action runs there. One worker per (target server x agent that has a
        # live_action installer for that OS).
        live_action_handle = None
        la_agent_ids = []  # also reused by Phase E (post-run report); bind early
        try:
            from orchestrator.core.live_action import (
                resolve_run_agent_ids, start_live_action_workers,
            )
            la_agent_ids = resolve_run_agent_ids(
                session, test_run.id, [tr["target_orm"] for tr in target_resources])
            la_entries = []
            for tr in target_resources:
                results_dir = (Path(self._config.results_dir) / str(test_run.id)
                               / f"server_{tr['server'].id}")
                for aid in la_agent_ids:
                    la_entries.append({"server": tr["server"], "agent_id": aid,
                                       "results_dir": results_dir})
            if la_entries:
                live_action_handle = start_live_action_workers(
                    session, la_entries,
                    credentials=self._credentials,
                    orchestrator_url=self._get_orchestrator_url(),
                )
        except Exception as la_err:  # never let live action break the test
            logger.warning("Live action start failed (non-fatal): %s", la_err)

        total_wait = eff_ramp_up + eff_duration
        logger.info("Waiting %ds (ramp_up=%d + duration=%d)", total_wait, eff_ramp_up, eff_duration)
        # Same total wait as the former time.sleep(total_wait), but each target's
        # emulator is probed every _MONITOR_INTERVAL_SEC and the result recorded
        # (results/<run>/server_<id>/monitor/), so a hang is timestamped and the
        # last good sample survives even if the box freezes. Never raises.
        self._wait_with_monitor(test_run, target_resources, current_lp, current_cycle,
                                total_wait, emulator_port)

        if live_action_handle is not None:
            live_action_handle.join()  # hold completion until all cycles done
            for line in live_action_handle.summary_lines():
                logger.info("Live action: %s", line)

        # ── Phase D: Stop + collect from all targets ──
        try:
            for i, tr in enumerate(target_resources):
                server = tr["server"]
                loadgen = tr["loadgen"]
                try:
                    # Stop JMeter
                    tr["jmeter_ctrl"].stop(jmeter_pids[i], jtl_path=f"{tr['run_dir']}/results.jtl")

                    # Stop emulator stats
                    tr["em_client"].stop_test(tr["test_id"])
                    stats_json = tr["em_client"].get_all_stats(test_run_id=str(test_run.id))

                    # Save stats (cycle-keyed)
                    results_base = Path(self._config.results_dir) / str(test_run.id) / f"server_{server.id}"
                    stats_dir = results_base / "stats"
                    stats_dir.mkdir(parents=True, exist_ok=True)
                    stats_path = str(stats_dir / f"lp{current_lp.id}_cycle{current_cycle}_stats.json")
                    with open(stats_path, "w", encoding="utf-8") as f:
                        json.dump(stats_json, f, indent=2)

                    # Download JTL (cycle-keyed local path)
                    jtl_dir = results_base / "jtl"
                    jtl_dir.mkdir(parents=True, exist_ok=True)
                    local_jtl = str(jtl_dir / f"lp{current_lp.id}_cycle{current_cycle}.jtl")
                    tr["loadgen_exec"].download(f"{tr['run_dir']}/results.jtl", local_jtl)

                    # Validate JTL
                    jtl_result = self._jtl_parser.parse(local_jtl)
                    success_rate = 100.0 - jtl_result.error_rate_percent
                    jtl_min = self._config.stats.jtl_min_success_rate_pct
                    logger.info(
                        "JTL: %s / LP='%s' / cycle=%d: %d requests, %d errors, %.2f%% success (threshold=%.1f%%)",
                        server.hostname, current_lp.name, current_cycle,
                        jtl_result.total_requests, jtl_result.total_errors, success_rate, jtl_min,
                    )
                    if jtl_result.total_requests == 0:
                        raise RuntimeError(
                            f"[LP={current_lp.name}, cycle={current_cycle}] "
                            f"JTL validation FAILED for {server.hostname}: 0 requests"
                        )
                    if success_rate < jtl_min:
                        raise RuntimeError(
                            f"[LP={current_lp.name}, cycle={current_cycle}] "
                            f"JTL validation FAILED for {server.hostname}: "
                            f"success rate {success_rate:.2f}% < {jtl_min:.1f}%"
                        )

                    # Download logs (non-fatal)
                    logs_dir = results_base / "logs"
                    logs_dir.mkdir(parents=True, exist_ok=True)
                    local_jmeter_log = str(logs_dir / f"lp{current_lp.id}_cycle{current_cycle}_jmeter.log")
                    try:
                        tr["loadgen_exec"].download(f"{tr['run_dir']}/jmeter.log", local_jmeter_log)
                    except Exception as e:
                        logger.warning("Failed to download JMeter log (non-fatal): %s", e)
                        local_jmeter_log = ""

                    local_emulator_log = str(logs_dir / f"lp{current_lp.id}_cycle{current_cycle}_emulator_logs.tar.gz")
                    try:
                        tr["em_client"].download_logs(local_emulator_log)
                    except Exception as e:
                        logger.warning("Failed to download emulator logs (non-fatal): %s", e)
                        local_emulator_log = ""

                    # Compute stats summary
                    samples = stats_json.get("samples", [])
                    trimmed = self._stats_parser.trim_samples(
                        samples,
                        self._config.stats.stats_trim_start_sec,
                        self._config.stats.stats_trim_end_sec,
                    )
                    stats_summary = self._stats_parser.compute_summary(trimmed)

                    # Save JMX data (shared across cycles)
                    jmx_dir = results_base / "jmx_data"
                    jmx_dir.mkdir(parents=True, exist_ok=True)
                    local_jmx_data = str(jmx_dir / f"lp{current_lp.id}_ops_sequence.csv")
                    if not Path(local_jmx_data).exists():
                        ops_path = f"{tr['run_dir']}/ops_sequence_{current_lp.name}.csv"
                        tr["loadgen_exec"].download(ops_path, local_jmx_data)

                    # Destroy pool if allocated
                    if tr["extra_props"] and needs_pool:
                        self._destroy_pool(tr["em_client"])

                    # Store result in manifest + DB (cycle-keyed)
                    self._save_execution_result(
                        test_run.id, server.id, current_lp.id, current_cycle,
                        ExecutionResult(
                            stats_path=stats_path,
                            jtl_path=local_jtl,
                            stats_summary=stats_summary,
                            jmx_test_case_data_path=local_jmx_data,
                            jmeter_log_path=local_jmeter_log,
                            emulator_log_path=local_emulator_log,
                            jtl_total_requests=jtl_result.total_requests,
                            jtl_total_errors=jtl_result.total_errors,
                            jtl_success_rate_pct=round(success_rate, 2),
                        ),
                        thread_count=tr["thread_count"],
                    )

                    logger.info(
                        "Execution complete: %s LP='%s' cycle=%d",
                        server.hostname, current_lp.name, current_cycle,
                    )
                finally:
                    # Mark this target's resources as closed
                    tr["_closed"] = True
                    tr["target_exec"].close()
                    try:
                        tr["loadgen_exec"].close()
                    except Exception:
                        pass
                    try:
                        tr["em_client"].close()
                    except Exception:
                        pass
        finally:
            # Clean up any resources not yet closed (targets not reached in Phase D)
            for tr in target_resources:
                if tr.get("_closed"):
                    continue
                try:
                    tr["target_exec"].close()
                except Exception:
                    pass
                try:
                    tr["loadgen_exec"].close()
                except Exception:
                    pass
                try:
                    tr["em_client"].close()
                except Exception:
                    pass

        # ── Phase E: Post-Test Report (orchestrator-side, after the test) ──
        # For each (target x agent) with a post_run_step installer, run one
        # orchestrator step that prints JSON and store it on the per-cycle
        # execution result for display. Runs before the Live Action abort check
        # so the report is captured even on a failing run. Never fatal.
        try:
            self._run_and_store_post_run_reports(
                test_run.id, target_resources, la_agent_ids,
                current_lp.id, current_cycle,
            )
        except Exception as pr_err:  # noqa: BLE001 — reporting must not break the run
            logger.warning("Post-run report phase failed (non-fatal): %s", pr_err)

        # Live Action abort → fail the run. Done HERE (after Phase D
        # collection + resource teardown) so the run fails cleanly with the
        # measured data preserved, rather than leaving JMeter/stats running.
        if live_action_handle is not None and live_action_handle.any_abort_failure:
            raise RuntimeError(
                "Live Action failed (abort step): "
                + "; ".join(live_action_handle.summary_lines())
            )

        # Determine next state
        next_iter = self._next_test_iteration(test_run, load_profiles)
        if next_iter is not None:
            next_lp_id, next_cycle = next_iter
            sm.update_current_profile(session, test_run, next_lp_id)
            sm.update_current_cycle(session, test_run, next_cycle)
            sm.transition(session, test_run, BaselineTestState.deploying_testing)
        elif test_run.test_type == BaselineTestType.new_baseline:
            sm.transition(session, test_run, BaselineTestState.storing)
        else:
            sm.transition(session, test_run, BaselineTestState.comparing)

    # ------------------------------------------------------------------
    # State: COMPARING (all LPs x cycles)
    # ------------------------------------------------------------------
    def _do_comparison(self, session: Session, test_run: BaselineTestRunORM) -> None:
        lab, scenario, targets, load_profiles, _duration_overrides = self._load_context(session, test_run)

        from orchestrator.services.comparison import ComparisonEngine
        from orchestrator.services.base_stats import resolve_base_for_comparison
        comparison_engine = ComparisonEngine(self._config)

        is_option_b = (test_run.test_type == BaselineTestType.compare_with_new_calibration)
        overall_verdict = Verdict.passed

        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            self._set_target_state(session, target_orm, BaselineTargetState.comparing)

            for lp in load_profiles:
                # Base for the verdict: prefer the parent OS run's OWN execution
                # results (per-run, collision-free) over snapshot_profile_data,
                # which is keyed by snapshot only and can hold a different base
                # run's data after an overwrite. Pooled across cycles, symmetric
                # with the test side. See services/base_stats.
                base_stats_paths, base_jtl_path = resolve_base_for_comparison(
                    session, test_run, target_orm, lp.id)
                if not base_stats_paths:
                    logger.warning(
                        "No base data for profile '%s' (server %s) — parent run "
                        "%s / snapshot '%s' had no stats; skipping comparison",
                        lp.name, server.hostname, test_run.parent_run_id,
                        compare_snapshot.name if compare_snapshot else "-",
                    )
                    continue

                # Pool ALL cycles' execution stats into one comparison
                # row. Per-cycle comparisons inflate variance noise (one
                # cycle can pass while the other fails on the same load);
                # pooling gives a single stable Cohen's d across the full
                # sample window.
                cycle_stats: list[str] = []
                cycle_jtls: list[str] = []
                for cycle in range(1, test_run.cycle_count + 1):
                    exec_result = self._load_single_execution_result(
                        test_run.id, server.id, lp.id, cycle,
                    )
                    if not exec_result:
                        logger.warning(
                            "No execution result for server %s / LP='%s' / cycle=%d",
                            server.hostname, lp.name, cycle,
                        )
                        continue
                    if exec_result.stats_path:
                        cycle_stats.append(exec_result.stats_path)
                    if exec_result.jtl_path:
                        cycle_jtls.append(exec_result.jtl_path)

                if not cycle_stats:
                    logger.warning(
                        "No stats files for server %s / LP='%s' across "
                        "%d cycles; skipping comparison",
                        server.hostname, lp.name, test_run.cycle_count,
                    )
                    continue

                comparison_mode = "option_b" if is_option_b else "option_a"
                results_dir = str(
                    Path(self._config.results_dir) / str(test_run.id)
                    / f"server_{server.id}" / "comparison"
                )
                Path(results_dir).mkdir(parents=True, exist_ok=True)

                verdict = comparison_engine.run_baseline_comparison(
                    session=session,
                    baseline_test=test_run,
                    server_id=server.id,
                    load_profile_id=lp.id,
                    test_stats_path=cycle_stats,    # pooled
                    test_jtl_path=cycle_jtls,       # pooled
                    baseline_stats_path=base_stats_paths,   # pooled across cycles
                    baseline_jtl_path=base_jtl_path,
                    comparison_mode=comparison_mode,
                    results_dir=results_dir,
                    cycle=0,                        # 0 = pooled
                    comparison_type="vs_baseline",
                )

                if verdict == Verdict.failed:
                    overall_verdict = Verdict.failed
                elif verdict == Verdict.warning and overall_verdict != Verdict.failed:
                    overall_verdict = Verdict.warning

                # Dual comparison: vs previous agent run (if configured) — also pooled
                if target_orm.prev_run_snapshot_id:
                    prev_data = session.query(SnapshotProfileDataORM).filter(
                        SnapshotProfileDataORM.snapshot_id == target_orm.prev_run_snapshot_id,
                        SnapshotProfileDataORM.load_profile_id == lp.id,
                    ).first()
                    if prev_data:
                        prev_results_dir = str(
                            Path(self._config.results_dir) / str(test_run.id)
                            / f"server_{server.id}" / "comparison_vs_previous"
                        )
                        Path(prev_results_dir).mkdir(parents=True, exist_ok=True)

                        comparison_engine.run_baseline_comparison(
                            session=session,
                            baseline_test=test_run,
                            server_id=server.id,
                            load_profile_id=lp.id,
                            test_stats_path=cycle_stats,
                            test_jtl_path=cycle_jtls,
                            baseline_stats_path=prev_data.stats_data,
                            baseline_jtl_path=prev_data.jtl_data,
                            comparison_mode=comparison_mode,
                            results_dir=prev_results_dir,
                            cycle=0,
                            comparison_type="vs_previous",
                        )

        test_run.verdict = overall_verdict
        session.commit()
        sm.transition(session, test_run, BaselineTestState.storing)

    # ------------------------------------------------------------------
    # State: STORING (all LPs x cycles)
    # ------------------------------------------------------------------
    @staticmethod
    def _count_stats_samples(path: Optional[str]) -> Optional[int]:
        """Sample count in a stats JSON, or None if unreadable/missing."""
        if not path:
            return None
        try:
            p = Path(path)
            if not p.exists():
                return None
            return len(json.loads(p.read_text()).get("samples") or [])
        except (OSError, json.JSONDecodeError, ValueError):
            return None

    def _warn_base_overwrite(self, existing, exec_result, server, lp, cycle) -> None:
        """Loudly flag when a base row is overwritten by a materially different
        sample window (a different-duration base OS run clobbering the stored
        one). Non-blocking — only makes the silent clobber visible."""
        old_n = self._count_stats_samples(existing.stats_data)
        new_n = self._count_stats_samples(exec_result.stats_path)
        if old_n and new_n and (new_n > 1.5 * old_n or new_n < 0.67 * old_n):
            logger.warning(
                "BASE OVERWRITE with a DIFFERENT sample window on snapshot %s "
                "(server %s, LP '%s', cycle %d): existing base had %d samples, "
                "new base has %d (%.1fx). A base OS test of a different duration "
                "is replacing the stored base; compares reading this snapshot "
                "will now use the NEW base. Prefer per-run base via parent_run_id "
                "(services/base_stats).",
                existing.snapshot_id, server.hostname, lp.name, cycle,
                old_n, new_n, (new_n / old_n) if old_n else 0.0,
            )

    def _do_storing(self, session: Session, test_run: BaselineTestRunORM) -> None:
        lab, scenario, targets, load_profiles, _duration_overrides = self._load_context(session, test_run)

        all_targets_ok = True

        for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
            self._set_target_state(session, target_orm, BaselineTargetState.storing)

            try:
                for lp in load_profiles:
                    for cycle in range(1, test_run.cycle_count + 1):
                        exec_result = self._load_single_execution_result(
                            test_run.id, server.id, lp.id, cycle,
                        )
                        if not exec_result:
                            continue

                        # Determine source_snapshot_id and thread_count
                        if test_run.test_type == BaselineTestType.compare:
                            source_snapshot_id = compare_snapshot.id
                            compare_data = session.query(SnapshotProfileDataORM).filter(
                                SnapshotProfileDataORM.snapshot_id == compare_snapshot.id,
                                SnapshotProfileDataORM.load_profile_id == lp.id,
                            ).first()
                            if not compare_data:
                                continue
                            thread_count = compare_data.thread_count
                            jmx_path = compare_data.jmx_test_case_data
                        else:
                            source_snapshot_id = None
                            cal = session.query(CalibrationResultORM).filter(
                                CalibrationResultORM.baseline_test_run_id == test_run.id,
                                CalibrationResultORM.server_id == server.id,
                                CalibrationResultORM.load_profile_id == lp.id,
                            ).first()
                            if not cal:
                                continue
                            thread_count = cal.thread_count
                            jmx_path = exec_result.jmx_test_case_data_path

                        summary_dict = (
                            dataclasses.asdict(exec_result.stats_summary)
                            if dataclasses.is_dataclass(exec_result.stats_summary)
                            else exec_result.stats_summary
                        )

                        # Upsert on (snapshot_id, load_profile_id, cycle)
                        existing = session.query(SnapshotProfileDataORM).filter(
                            SnapshotProfileDataORM.snapshot_id == test_snapshot.id,
                            SnapshotProfileDataORM.load_profile_id == lp.id,
                            SnapshotProfileDataORM.cycle == cycle,
                        ).first()

                        if existing:
                            # Guard: base data is keyed by (snapshot, LP, cycle)
                            # and re-running a base OS test on the SAME snapshot
                            # overwrites it. If the new sample window differs
                            # materially, a DIFFERENT-duration base is clobbering
                            # the old one (the 15-min→2-hr bug) — surface it.
                            self._warn_base_overwrite(
                                existing, exec_result, server, lp, cycle)
                            existing.thread_count = thread_count
                            existing.jmx_test_case_data = jmx_path
                            existing.stats_data = exec_result.stats_path
                            existing.stats_summary = summary_dict
                            existing.jtl_data = exec_result.jtl_path
                            existing.source_snapshot_id = source_snapshot_id
                        else:
                            profile_data = SnapshotProfileDataORM(
                                snapshot_id=test_snapshot.id,
                                load_profile_id=lp.id,
                                cycle=cycle,
                                thread_count=thread_count,
                                jmx_test_case_data=jmx_path,
                                stats_data=exec_result.stats_path,
                                stats_summary=summary_dict,
                                jtl_data=exec_result.jtl_path,
                                source_snapshot_id=source_snapshot_id,
                            )
                            session.add(profile_data)

                self._set_target_state(session, target_orm, BaselineTargetState.completed)
                logger.info(
                    "Stored profile data for server %s, snapshot '%s' (id=%d)",
                    server.hostname, test_snapshot.name, test_snapshot.id,
                )
            except Exception as e:
                logger.error("Storing failed for %s: %s", server.hostname, e)
                self._set_target_state(
                    session, target_orm, BaselineTargetState.failed,
                    error_message=str(e),
                )
                all_targets_ok = False

        if not all_targets_ok:
            raise RuntimeError("Storing failed for one or more targets")

        # Mark snapshot as baseline only after ALL targets succeed
        if test_run.test_type == BaselineTestType.new_baseline:
            for target_orm, server, loadgen, test_snapshot, compare_snapshot in targets:
                test_snapshot.is_baseline = True

        session.commit()
        sm.transition(session, test_run, BaselineTestState.completed)

    # ------------------------------------------------------------------
    # Helper: create generator based on template_type
    # ------------------------------------------------------------------
    # Well-known source file IDs matching emulator package contents.
    # Same IDs used by SequenceGenerationService._get_normal_file_ids().
    _NORMAL_FILE_IDS = [
        "rfc791", "rfc793", "rfc2616", "rfc7230", "rfc7231",
        "rfc7540", "rfc8446", "rfc9110", "sample_doc_001", "sample_doc_002",
    ]
    _CONFIDENTIAL_FILE_IDS = ["conf001", "conf002", "conf003"]

    @staticmethod
    def _create_generator_for_template(
        scenario: ScenarioORM, test_run_id: str, load_profile_name: str,
    ):
        """Instantiate the correct ops sequence generator based on template_type.

        All server generators output the unified CSV schema (seq_id, op_type,
        + file columns) compatible with server-steady.jmx.
        """
        import sys
        gen_root = str(Path(__file__).resolve().parents[4] / "db-assets")
        if gen_root not in sys.path:
            sys.path.insert(0, gen_root)
        from generator.generators.ops_sequence_generator import (
            ServerNormalOpsGenerator,
            ServerSteadyOpsGenerator,
            ServerSteadyTransactionalOpsGenerator,
            ServerFileHeavyOpsGenerator,
            DbLoadOpsGenerator,
        )
        from orchestrator.models.enums import TemplateType

        template = scenario.template_type
        if template == TemplateType.server_steady:
            return ServerSteadyOpsGenerator(
                test_run_id=test_run_id, load_profile=load_profile_name,
            )
        elif template == TemplateType.server_steady_transactional:
            return ServerSteadyTransactionalOpsGenerator(
                test_run_id=test_run_id, load_profile=load_profile_name,
            )
        elif template == TemplateType.server_file_heavy:
            return ServerFileHeavyOpsGenerator(
                test_run_id=test_run_id, load_profile=load_profile_name,
                normal_files=BaselineOrchestrator._NORMAL_FILE_IDS,
                confidential_files=BaselineOrchestrator._CONFIDENTIAL_FILE_IDS,
            )
        elif template == TemplateType.db_load:
            return DbLoadOpsGenerator(
                test_run_id=test_run_id, load_profile=load_profile_name,
            )
        else:
            # server_normal and any unknown template
            return ServerNormalOpsGenerator(test_run_id, load_profile_name)

    def _deploy_calibration_csv(
        self, loadgen_exec, run_dir: str, scenario: ScenarioORM,
        test_run_id: int, server_id: int,
    ) -> None:
        """Generate and upload a large calibration CSV (500K rows) for binary search."""
        cal_gen = self._create_generator_for_template(scenario, "calibration", "calibration")
        cal_ops = cal_gen.generate(500000)
        local_cal = str(
            Path(self._config.generated_dir) / str(test_run_id)
            / "calibration" / f"server_{server_id}" / "calibration_ops.csv"
        )
        Path(local_cal).parent.mkdir(parents=True, exist_ok=True)
        cal_gen.write_csv(cal_ops, local_cal)
        loadgen_exec.upload(local_cal, f"{run_dir}/calibration_ops.csv")

    def _deploy_stored_jmx_data(
        self,
        session: Session,
        loadgen_exec,
        run_dir: str,
        compare_snapshot: SnapshotORM,
        load_profiles: List[LoadProfileORM],
    ) -> None:
        """Upload stored JMX test case CSVs from compare_snapshot to loadgen."""
        for lp in load_profiles:
            profile_data = session.query(SnapshotProfileDataORM).filter(
                SnapshotProfileDataORM.snapshot_id == compare_snapshot.id,
                SnapshotProfileDataORM.load_profile_id == lp.id,
            ).first()
            if profile_data and profile_data.jmx_test_case_data:
                remote_path = f"{run_dir}/ops_sequence_{lp.name}.csv"
                loadgen_exec.upload(profile_data.jmx_test_case_data, remote_path)
                logger.info(
                    "Deployed stored JMX data for profile '%s' from snapshot '%s'",
                    lp.name, compare_snapshot.name,
                )

    # ------------------------------------------------------------------
    # During-run monitor (Phase C)
    # ------------------------------------------------------------------
    _MONITOR_INTERVAL_SEC = 60
    _MONITOR_HTTP_TIMEOUT_SEC = 10
    _MONITOR_TCP_TIMEOUT_SEC = 5
    _MONITOR_LOG_EVERY = 10          # INFO heartbeat line every N healthy polls

    @staticmethod
    def _tcp_probe(host: str, port: int, timeout: float) -> str:
        import socket
        try:
            socket.create_connection((host, port), timeout=timeout).close()
            return "ok"
        except ConnectionRefusedError:
            return "refused"
        except (socket.timeout, TimeoutError):
            return "timeout"
        except OSError as e:
            return f"error:{e.__class__.__name__}"

    @staticmethod
    def _monitor_verdict(rec: dict) -> str:
        """Plain-English read of a failed probe."""
        t_emu, t_mgmt = rec.get("tcp_emulator"), rec.get("tcp_mgmt")
        if t_emu == "ok":
            return "emulator port accepts TCP but HTTP does not answer -> JVM hung (OS alive)"
        if t_mgmt == "ok":
            return f"emulator port {t_emu}, remote-mgmt port ok -> emulator process down/stuck, OS alive"
        return f"emulator port {t_emu}, remote-mgmt port {t_mgmt} -> whole box unresponsive / unreachable"

    def _monitor_poll(self, tr: dict, client: 'EmulatorClient', emulator_port: int) -> dict:
        server = tr["server"]
        rec = {"ts": datetime.now().isoformat(timespec="seconds")}
        t0 = time.monotonic()
        try:
            client.health_check()
            rec["health"] = "ok"
        except Exception as e:
            rec["health"] = type(e).__name__
        rec["health_ms"] = int((time.monotonic() - t0) * 1000)

        if rec["health"] == "ok":
            try:
                recent = client.get_recent_stats(count=1)
                rec["total_samples"] = recent.get("total_samples")
                rec["is_collecting"] = recent.get("is_collecting")
                samples = recent.get("samples") or []
                if samples:
                    smp = samples[-1]
                    rec["sample"] = {k: smp.get(k) for k in (
                        "timestamp", "cpu_percent", "memory_percent", "memory_used_mb",
                        "memory_available_mb", "disk_read_rate_mbps", "disk_write_rate_mbps",
                        "network_sent_rate_mbps", "network_recv_rate_mbps")}
                    rec["process_stats"] = smp.get("process_stats")
            except Exception as e:
                rec["stats_error"] = type(e).__name__
        else:
            mgmt_port = 5985 if server.os_family and server.os_family.value == "windows" else 22
            rec["tcp_emulator"] = self._tcp_probe(server.ip_address, emulator_port,
                                                  self._MONITOR_TCP_TIMEOUT_SEC)
            rec["tcp_mgmt"] = self._tcp_probe(server.ip_address, mgmt_port,
                                              self._MONITOR_TCP_TIMEOUT_SEC)
            rec["verdict"] = self._monitor_verdict(rec)
        return rec

    def _wait_with_monitor(self, test_run, target_resources: list, current_lp, current_cycle: int,
                           total_wait: float, emulator_port: int) -> None:
        """Wait exactly like time.sleep(total_wait) (deadline-based, so probe
        time is not added), probing every target's emulator every
        _MONITOR_INTERVAL_SEC. Read-only towards the targets (GET /health and
        GET /api/v1/stats/recent?count=1). Writes one JSON line per probe to
        results/<run>/server_<id>/monitor/lp<lp>_cycle<n>_monitor.jsonl and logs
        state changes (UNRESPONSIVE / recovered) with a TCP-level verdict.
        Never raises; any monitor problem degrades to a plain wait."""
        deadline = time.monotonic() + total_wait
        mon = {}
        try:
            for tr in target_resources:
                server = tr["server"]
                mdir = (Path(self._config.results_dir) / str(test_run.id)
                        / f"server_{server.id}" / "monitor")
                mdir.mkdir(parents=True, exist_ok=True)
                mon[server.id] = {
                    "tr": tr,
                    "file": mdir / f"lp{current_lp.id}_cycle{current_cycle}_monitor.jsonl",
                    "client": EmulatorClient(host=server.ip_address, port=emulator_port,
                                             timeout_sec=self._MONITOR_HTTP_TIMEOUT_SEC),
                    "polls": 0, "fails": 0, "ok_streak": 0,
                    "down_since": None, "first_fail": None, "last_ok": None,
                }
        except Exception as e:
            logger.warning("Run monitor setup failed (non-fatal, plain wait): %s", e)
            for m in mon.values():
                try:
                    m["client"].close()
                except Exception:
                    pass
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
            return

        logger.info("Run monitor: probing %d emulator(s) every %ds during the %ds wait (LP='%s' cycle=%d)",
                    len(mon), self._MONITOR_INTERVAL_SEC, int(total_wait), current_lp.name, current_cycle)
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(self._MONITOR_INTERVAL_SEC, remaining))
                # Skip a probe that could overrun the deadline on a hung target
                if deadline - time.monotonic() < 2 * self._MONITOR_HTTP_TIMEOUT_SEC:
                    continue
                for m in mon.values():
                    host = m["tr"]["server"].hostname
                    try:
                        rec = self._monitor_poll(m["tr"], m["client"], emulator_port)
                    except Exception as e:
                        rec = {"ts": datetime.now().isoformat(timespec="seconds"),
                               "health": "monitor_error", "error": repr(e)}
                    m["polls"] += 1
                    try:
                        with open(m["file"], "a", encoding="utf-8") as f:
                            f.write(json.dumps(rec, default=str) + "\n")
                    except Exception:
                        pass
                    if rec.get("health") == "ok":
                        if m["down_since"]:
                            logger.warning("Run monitor: %s emulator RECOVERED at %s (was unresponsive since %s)",
                                           host, rec["ts"], m["down_since"])
                            m["down_since"] = None
                        m["last_ok"] = rec["ts"]
                        m["ok_streak"] += 1
                        if m["ok_streak"] % self._MONITOR_LOG_EVERY == 1:
                            smp = rec.get("sample") or {}
                            logger.info("Run monitor: %s ok (health %dms) cpu=%s%% mem=%s%% avail=%sMB samples=%s",
                                        host, rec["health_ms"], smp.get("cpu_percent"),
                                        smp.get("memory_percent"), smp.get("memory_available_mb"),
                                        rec.get("total_samples"))
                    else:
                        m["fails"] += 1
                        m["ok_streak"] = 0
                        if not m["first_fail"]:
                            m["first_fail"] = rec["ts"]
                        if not m["down_since"]:
                            m["down_since"] = rec["ts"]
                            logger.warning("Run monitor: %s emulator UNRESPONSIVE at %s (health=%s after %sms; "
                                           "last ok %s): %s", host, rec["ts"], rec.get("health"),
                                           rec.get("health_ms"), m["last_ok"], rec.get("verdict", ""))
        finally:
            for m in mon.values():
                try:
                    m["client"].close()
                except Exception:
                    pass
                logger.info("Run monitor summary: %s polls=%d failed=%d first_fail=%s last_ok=%s%s -> %s",
                            m["tr"]["server"].hostname, m["polls"], m["fails"], m["first_fail"],
                            m["last_ok"], " STILL DOWN" if m["down_since"] else "", m["file"])

    # ------------------------------------------------------------------
    # Pool helpers
    # ------------------------------------------------------------------
    _POOL_HEAP_PERCENT = {
        TemplateType.server_steady: 0.5,
        TemplateType.server_steady_transactional: 0.5,
        TemplateType.server_file_heavy: 0.3,
    }

    # Per-template JMeter -J properties. The JMX carries defaults
    # (__P(intensity,0.8), __P(cpu_ms,200), __P(think_ms,100)); anything set
    # here overrides them for BOTH calibration and execution — they must match,
    # or the calibrated thread count would not reproduce during the real run.
    _TEMPLATE_JMETER_PROPERTIES = {
        # Transactional template halves the CPU burned per `work` request so
        # the CPU target is reached with a mix dominated by real transactions.
        TemplateType.server_steady_transactional: {"intensity": "0.5"},
    }

    @staticmethod
    def _template_extra_properties(template_type: 'TemplateType') -> Optional[dict]:
        """Extra -J properties for a template, or None when it uses JMX defaults."""
        props = BaselineOrchestrator._TEMPLATE_JMETER_PROPERTIES.get(template_type)
        return dict(props) if props else None

    @staticmethod
    def _jmx_filename_for(scenario: ScenarioORM) -> str:
        """Map scenario.template_type to the JMX filename in artifacts/jmx/.

        All server templates share the unified server-steady.jmx — the ops
        CSV decides the op mix, the Switch Controller dispatches on op_type.
        Mirrors Orchestrator._resolve_jmx_filename (live-compare mode).
        """
        template = scenario.template_type
        template_val = template.value if hasattr(template, "value") else str(template)
        if template_val == "db-load":
            db_type = getattr(scenario, "db_type", None)
            db_suffix = db_type.value if db_type and hasattr(db_type, "value") else (db_type or "postgresql")
            return f"db-load-{db_suffix}.jmx"
        return "server-steady.jmx"

    @staticmethod
    def _setup_pool(em_client: 'EmulatorClient', template_type: 'TemplateType') -> None:
        pct = BaselineOrchestrator._POOL_HEAP_PERCENT.get(template_type, 0.5)
        logger.info("%s: requesting pool allocation at %.0f%% of JVM heap", template_type.value, pct * 100)
        result = em_client.allocate_pool_by_heap_percent(pct)
        logger.info("%s: pool allocated — %s", template_type.value, result)

    @staticmethod
    def _destroy_pool(em_client: 'EmulatorClient') -> None:
        try:
            result = em_client.destroy_pool()
            logger.info("Pool destroyed — %s", result)
        except Exception as e:
            logger.warning("Pool destroy failed (non-fatal): %s", e)

    def _cleanup_pools(self, session: Session, test_run: 'BaselineTestRunORM') -> None:
        try:
            lab, scenario, targets, _, _ = self._load_context(session, test_run)
            if scenario.template_type not in self._POOL_HEAP_PERCENT:
                return
            emulator_port = self._config.emulator.emulator_api_port
            for _, server, _, _, _ in targets:
                try:
                    em_client = EmulatorClient(host=server.ip_address, port=emulator_port)
                    self._destroy_pool(em_client)
                except Exception as e:
                    logger.debug("Pool cleanup for %s skipped: %s", server.hostname, e)
        except Exception as e:
            logger.debug("Pool cleanup skipped (context unavailable): %s", e)

    # ------------------------------------------------------------------
    # Execution result persistence (cycle-keyed manifests)
    # ------------------------------------------------------------------
    def _save_execution_result(
        self, test_run_id: int, server_id: int, lp_id: int, cycle: int,
        result: ExecutionResult, thread_count: int = None,
    ) -> None:
        """Save one execution result to the manifest AND the database."""
        results_base = Path(self._config.results_dir) / str(test_run_id) / f"server_{server_id}"
        results_base.mkdir(parents=True, exist_ok=True)
        manifest_path = results_base / "execution_manifest.json"

        # Load existing manifest
        manifest = {}
        if manifest_path.exists():
            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)

        summary_dict = (
            dataclasses.asdict(result.stats_summary)
            if dataclasses.is_dataclass(result.stats_summary)
            else result.stats_summary
        )

        key = f"lp{lp_id}_cycle{cycle}"
        manifest[key] = {
            "stats_path": result.stats_path,
            "jtl_path": result.jtl_path,
            "stats_summary": summary_dict,
            "jmx_test_case_data_path": result.jmx_test_case_data_path,
            "jtl_total_requests": result.jtl_total_requests,
            "jtl_total_errors": result.jtl_total_errors,
            "jtl_success_rate_pct": result.jtl_success_rate_pct,
        }

        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)

        # Persist to database
        try:
            from orchestrator.models.orm import BaselineExecutionResultORM
            db_session = SessionLocal()
            try:
                existing = db_session.query(BaselineExecutionResultORM).filter_by(
                    baseline_test_run_id=test_run_id,
                    server_id=server_id,
                    load_profile_id=lp_id,
                    cycle=cycle,
                ).first()

                if existing:
                    row = existing
                else:
                    row = BaselineExecutionResultORM(
                        baseline_test_run_id=test_run_id,
                        server_id=server_id,
                        load_profile_id=lp_id,
                        cycle=cycle,
                    )
                    db_session.add(row)

                row.status = "completed"
                row.thread_count = thread_count
                row.cpu_avg = summary_dict.get("cpu_avg")
                row.cpu_p50 = summary_dict.get("cpu_p50")
                row.cpu_p95 = summary_dict.get("cpu_p95")
                row.cpu_min = summary_dict.get("cpu_min")
                row.cpu_max = summary_dict.get("cpu_max")
                row.mem_avg = summary_dict.get("mem_avg")
                row.jtl_total_requests = result.jtl_total_requests
                row.jtl_total_errors = result.jtl_total_errors
                row.jtl_success_rate_pct = result.jtl_success_rate_pct
                row.stats_path = result.stats_path
                row.jtl_path = result.jtl_path
                row.completed_at = datetime.utcnow()

                db_session.commit()
            finally:
                db_session.close()
        except Exception as e:
            logger.warning("Failed to save execution result to DB: %s", e)

    def _run_and_store_post_run_reports(
        self, test_run_id: int, target_resources: list, agent_ids: list,
        lp_id: int, cycle: int,
    ) -> None:
        """Phase E: run each agent's post_run_step (orchestrator-side) after the
        load test and store the captured JSON on the per-cycle execution result.

        Per (target server x agent with a post_run_step installer): one step
        runs on the orchestrator, prints a JSON object, which we store under
        BaselineExecutionResultORM.post_run_report keyed by agent id, and also
        dump to a results-dir file. Never raises — a broken report can't fail an
        otherwise-good run (mirrors the Live Action policy)."""
        if not agent_ids:
            return
        from orchestrator.core.post_run_report import run_post_run_reports
        from orchestrator.models.orm import BaselineExecutionResultORM

        db_session = SessionLocal()
        try:
            # Build the (server, agent) work list with a per-agent log dir.
            by_server: dict = {}
            targets = []
            for tr in target_resources:
                server = tr["server"]
                results_base = (Path(self._config.results_dir) / str(test_run_id)
                                / f"server_{server.id}")
                for aid in agent_ids:
                    log_dir = (results_base / "post_run_report"
                               / f"lp{lp_id}_cycle{cycle}" / f"agent_{aid}")
                    targets.append({"server": server, "agent_id": aid,
                                    "log_dir": log_dir})

            results = run_post_run_reports(
                db_session, targets, credentials=self._credentials,
            )
            if not results:
                return

            # Aggregate per server: {agent_id: {agent_name, report, error}}.
            for res in results:
                by_server.setdefault(res["server_id"], {})[str(res["agent_id"])] = {
                    "agent_name": res["agent_name"],
                    "report": res["report"],
                    "error": res["error"],
                }

            for server_id, agent_map in by_server.items():
                # File dump alongside the other per-server results.
                try:
                    out_dir = (Path(self._config.results_dir) / str(test_run_id)
                               / f"server_{server_id}" / "post_run_report")
                    out_dir.mkdir(parents=True, exist_ok=True)
                    with open(out_dir / f"lp{lp_id}_cycle{cycle}.json", "w",
                              encoding="utf-8") as f:
                        json.dump(agent_map, f, indent=2)
                except Exception as e:  # noqa: BLE001
                    logger.warning("post-run report file dump failed: %s", e)

                row = db_session.query(BaselineExecutionResultORM).filter_by(
                    baseline_test_run_id=test_run_id, server_id=server_id,
                    load_profile_id=lp_id, cycle=cycle,
                ).first()
                if row is not None:
                    row.post_run_report = agent_map
            db_session.commit()
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to run/store post-run reports: %s", e)
        finally:
            db_session.close()

    def _load_single_execution_result(
        self, test_run_id: int, server_id: int, lp_id: int, cycle: int,
    ) -> Optional[ExecutionResult]:
        """Load one execution result from the manifest."""
        results_base = Path(self._config.results_dir) / str(test_run_id) / f"server_{server_id}"
        manifest_path = results_base / "execution_manifest.json"

        if not manifest_path.exists():
            return None

        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)

        key = f"lp{lp_id}_cycle{cycle}"
        data = manifest.get(key)
        if not data:
            return None

        return ExecutionResult(
            stats_path=data["stats_path"],
            jtl_path=data["jtl_path"],
            stats_summary=data["stats_summary"],
            jmx_test_case_data_path=data["jmx_test_case_data_path"],
            jtl_total_requests=data.get("jtl_total_requests", 0),
            jtl_total_errors=data.get("jtl_total_errors", 0),
            jtl_success_rate_pct=data.get("jtl_success_rate_pct", 0.0),
        )
