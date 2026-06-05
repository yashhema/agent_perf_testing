"""Baseline-compare execution engine.

Executes a multi-target test with barriers between phases, following the
live_compare execution.py._execute_cycle pattern.

For each load profile:
  1. Restore all targets to snapshot      (BARRIER)
  2. Deploy + configure all targets       (BARRIER)
  3. Start JMeter on all targets          (BARRIER)
  4. Single wait for duration             (BARRIER)
  5. Stop + collect from all targets
"""

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

from orchestrator.config.credentials import CredentialsStore
from orchestrator.config.settings import AppConfig
from orchestrator.infra.emulator_client import EmulatorClient
from orchestrator.infra.hypervisor import HypervisorProvider
from orchestrator.infra.jmeter_controller import JMeterController
from orchestrator.infra.remote_executor import RemoteExecutor, create_executor
from orchestrator.models.orm import (
    BaselineTestRunORM,
    LabORM,
    LoadProfileORM,
    ScenarioORM,
    ServerORM,
    SnapshotORM,
)
from orchestrator.services.jtl_parser import JtlParser
from orchestrator.services.package_manager import PackageDeployer, PackageResolver
from orchestrator.services.stats_parser import StatsParser

logger = logging.getLogger(__name__)


@dataclass
class ExecutionResult:
    """Result from executing one load profile on one snapshot.

    Used by the orchestrator for per-LP per-cycle results.
    The cycle field tracks which cycle this result belongs to.
    """
    stats_path: str
    jtl_path: str
    stats_summary: dict
    jmx_test_case_data_path: str
    jmeter_log_path: str = ""
    emulator_log_path: str = ""
    jtl_total_requests: int = 0
    jtl_total_errors: int = 0
    jtl_success_rate_pct: float = 0.0
    cycle: int = 1


def wait_for_ssh(host: str, os_family: str = "linux", timeout_sec: int = 120, poll_sec: int = 5) -> None:
    """Wait for SSH (Linux) or WinRM (Windows) to become reachable after snapshot restore."""
    import socket
    port = 5985 if os_family == "windows" else 22
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            sock = socket.create_connection((host, port), timeout=5)
            sock.close()
            return
        except (socket.timeout, ConnectionRefusedError, OSError):
            time.sleep(poll_sec)
    raise TimeoutError(f"Port {port} not reachable on {host} after {timeout_sec}s")


# WinRM/SSH listener grace: on fresh boot the hypervisor reports
# powerState=running long before user-mode services (especially
# Windows WinRM) bind their listeners. Without this sleep, wait_for_ssh
# can spend its entire 120s budget racing against WinRM init and time
# out on a healthy VM. Matches setup/verify_winrm.py's do_revert sleep.
POST_POWER_GRACE_SEC = 30

# Stability gate: a box that boots, answers, then reboots again (a pending
# reboot baked into a snapshot, or a reboot requested by an install step) must
# be waited OUT, not raced. Require the listener reachable continuously for
# STABLE_WINDOW_SEC; keep waiting (absorbing reboots) up to STABILIZE_TIMEOUT_SEC
# before declaring a suspected reboot loop. (Tuned 2026-06-05: 45s / 300s.)
STABLE_WINDOW_SEC = 45
STABILIZE_TIMEOUT_SEC = 300


def _port_reachable(host: str, port: int, timeout_sec: int = 5) -> bool:
    import socket
    try:
        socket.create_connection((host, port), timeout=timeout_sec).close()
        return True
    except (socket.timeout, ConnectionRefusedError, OSError):
        return False


def wait_for_stable_transport(
    host: str,
    os_family: str = "linux",
    *,
    stable_window_sec: int = STABLE_WINDOW_SEC,
    overall_timeout_sec: int = STABILIZE_TIMEOUT_SEC,
    poll_sec: int = 5,
    grace_sec: int = POST_POWER_GRACE_SEC,
) -> None:
    """Wait until SSH/WinRM is reachable AND STAYS reachable for
    `stable_window_sec` continuously. A drop after earlier success resets the
    window, so this absorbs a box that boots, answers, then reboots (a pending
    or step-requested reboot). Bounded by `overall_timeout_sec`.

    Pass grace_sec=0 when chaining after a wait that already slept the listener
    grace (e.g. post_revert_wait_for_ssh).

    Raises TimeoutError if the box never holds a stable window in time
    (suspected reboot loop / never finished booting)."""
    port = 5985 if os_family == "windows" else 22
    if grace_sec:
        logger.info(
            "wait_for_stable_transport: grace %ds before probing %s:%d",
            grace_sec, host, port,
        )
        time.sleep(grace_sec)
    logger.info(
        "wait_for_stable_transport: require %s:%d reachable continuously for "
        "%ds (overall timeout %ds)",
        host, port, stable_window_sec, overall_timeout_sec,
    )
    deadline = time.time() + overall_timeout_sec
    stable_since = None
    while time.time() < deadline:
        now = time.time()
        if _port_reachable(host, port):
            if stable_since is None:
                stable_since = now
                logger.info(
                    "wait_for_stable_transport: %s:%d up — starting %ds "
                    "stability window", host, port, stable_window_sec,
                )
            elif now - stable_since >= stable_window_sec:
                logger.info(
                    "wait_for_stable_transport: %s:%d stable for %ds — "
                    "proceeding", host, port, stable_window_sec,
                )
                return
        else:
            if stable_since is not None:
                logger.warning(
                    "wait_for_stable_transport: %s:%d dropped after %.0fs — box "
                    "bounced (reboot?), resetting stability window",
                    host, port, now - stable_since,
                )
            stable_since = None
        time.sleep(poll_sec)
    raise TimeoutError(
        f"{host}:{port} never held a {stable_window_sec}s stable window within "
        f"{overall_timeout_sec}s after revert — suspected reboot loop or the "
        f"box never finished booting."
    )


def post_revert_wait_for_ssh(
    provider,
    server_ref: dict,
    host: str,
    os_family: str,
    timeout_sec: int = 120,
) -> None:
    """Canonical post-revert SSH/WinRM gate — the verify_winrm.py pattern
    applied to every revert site.

    Call AFTER provider.restore_snapshot + provider.wait_for_vm_ready
    have already returned. Performs:
        1. sleep POST_POWER_GRACE_SEC (applies to Windows AND Linux so
           every revert behaves the same — guest services need grace
           even on Linux after a cold boot).
        2. wait_for_ssh(host, os_family, timeout_sec).
        3. On failure: escalation ladder via _recover_unreachable_vm.
           stopped -> power_on then hard_reset.
           running -> hard_reset only.
        4. On ladder exhaust: raise TimeoutError with full context
           describing what was tried.

    This is the single entry point every revert site should call. Do
    NOT bypass with a bare wait_for_ssh after a revert — that was the
    bug pattern we're eliminating.
    """
    logger.info(
        "post_revert_wait_for_ssh: sleeping %ds for SSH/WinRM listener "
        "to bind (host=%s, os=%s)",
        POST_POWER_GRACE_SEC, host, os_family,
    )
    time.sleep(POST_POWER_GRACE_SEC)

    try:
        wait_for_ssh(host, os_family=os_family, timeout_sec=timeout_sec)
        return
    except TimeoutError as first_err:
        logger.warning(
            "post_revert_wait_for_ssh: initial wait failed on %s: %s. "
            "Triggering recovery ladder.", host, first_err,
        )
        log_vm_status_or_ignore(
            provider, server_ref,
            f"post_revert initial wait timeout host={host}",
        )

    try:
        action = _recover_unreachable_vm(
            provider, server_ref, host, os_family,
            ssh_wait_sec=timeout_sec, ready_wait_sec=180,
        )
        logger.info(
            "post_revert_wait_for_ssh: recovered via %s on %s", action, host,
        )
    except TimeoutError as ladder_err:
        full = (
            f"SSH/WinRM unreachable on {host} ({os_family}) after revert. "
            f"Initial wait: {first_err}. Recovery ladder failed: "
            f"{ladder_err}. Failing."
        )
        logger.error(full)
        log_vm_status_or_ignore(
            provider, server_ref,
            f"post_revert recovery ladder exhausted host={host}",
        )
        raise TimeoutError(full) from first_err


def _recover_unreachable_vm(
    provider, server_ref: dict, host: str, os_family: str,
    ssh_wait_sec: int = 120, ready_wait_sec: int = 180,
) -> str:
    """Recover from SSH/WinRM timeout after a snapshot revert.

    One-shot hard_reset, matching setup/verify_winrm.py's do_revert
    semantics exactly. On providers where the VM is already stopped,
    hard_reset falls through to power_on internally (Proxmox+Vultr
    log-and-continue on the stop step; vSphere checks powerState
    first) — so a single hard_reset handles both 'stopped' and
    'hung running' states without needing a separate power_on rung.

    Returns 'hard_reset' on success. Raises TimeoutError if recovery
    failed.
    """
    # Log current state for diagnostics. Don't branch on it — the
    # action is the same either way.
    try:
        vm = provider.get_vm_status(server_ref)
        logger.info(
            "Recovery pre-check: VM name=%s status=%s uptime_sec=%s",
            vm.name, vm.status, vm.uptime_sec,
        )
    except Exception as e:
        logger.warning("Recovery pre-check: get_vm_status failed: %s", e)

    logger.info("Recovery: issuing hard_reset on %s", host)
    try:
        provider.hard_reset(server_ref)
    except Exception as e:
        raise TimeoutError(f"hard_reset raised: {e}") from e

    try:
        ready = provider.wait_for_vm_ready(server_ref, timeout_sec=ready_wait_sec)
    except Exception as e:
        raise TimeoutError(f"hard_reset ok but wait_for_vm_ready raised: {e}") from e
    if not ready:
        raise TimeoutError(
            f"hard_reset ok but VM did not reach running in {ready_wait_sec}s"
        )

    logger.info(
        "Recovery: hard_reset + wait_for_vm_ready ok; sleeping %ds for "
        "SSH/WinRM listener to bind before probing",
        POST_POWER_GRACE_SEC,
    )
    time.sleep(POST_POWER_GRACE_SEC)

    try:
        wait_for_ssh(host, os_family=os_family, timeout_sec=ssh_wait_sec)
    except TimeoutError as e:
        raise TimeoutError(
            f"hard_reset ok, VM running, but post-reset wait_for_ssh failed: {e}"
        ) from e

    logger.info("Recovery succeeded via hard_reset on %s", host)
    return "hard_reset"


def log_vm_status_or_ignore(provider, server_ref: dict, context: str) -> None:
    """Best-effort VM power-state log for diagnosing SSH/WinRM timeouts.

    Never raises — if the provider call fails, logs 'unknown' with the
    underlying error. Safe to call from except blocks without masking
    the real exception being raised.
    """
    try:
        vm = provider.get_vm_status(server_ref)
        logger.warning(
            "VM power state [%s]: name=%s status=%s uptime_sec=%s",
            context, vm.name, vm.status, vm.uptime_sec,
        )
    except Exception as e:
        logger.warning(
            "VM power state [%s]: unknown (get_vm_status failed: %s)",
            context, e,
        )


def wait_for_ssh_with_reset_retry(
    *,
    host: str,
    os_family: str,
    timeout_sec: int,
    reset_retry_cfg,            # ResetRetryConfig
    provider,                   # HypervisorProvider
    server_infra_ref: dict,
    test_run_id: int,
    server_id: int,
    stage_name: str,
    cycle_number: int,
    restore_entry_snapshot,     # Callable[[], Optional[str]]: reverts to stage entry snapshot, returns new_ip if changed
    session_factory,            # Callable[[], Session]: yields a fresh DB session (thread-safe use)
) -> Optional[str]:
    """Wait for SSH/WinRM; on timeout, attempt one hypervisor hard reset + revert + re-wait.

    Returns:
        None if the initial wait succeeded.
        The new IP (or original host) if the retry succeeded — caller must
        use it because the VM may have come up on a new IP after the reset.

    Raises:
        TimeoutError: the underlying SSH/WinRM wait timed out and either
            the retry is disabled, already exhausted, or the retry also
            failed. The test run should fail when this is raised.

    See orchestrator/docs/VM_RESET_RETRY_DESIGN.md.
    """
    from orchestrator.models.orm import TestRunStageRetryORM

    # Post-power listener-bind grace. Apply to both Windows and Linux
    # for parity with setup/verify_winrm.py's do_revert behavior — the
    # hypervisor reports powerState=running before guest services are
    # ready, and verifying every revert this way prevents the initial
    # wait_for_ssh from racing against service startup.
    logger.info(
        "wait_for_ssh_with_reset_retry: sleeping %ds for SSH/WinRM "
        "listener to bind before initial probe (host=%s, os=%s)",
        POST_POWER_GRACE_SEC, host, os_family,
    )
    time.sleep(POST_POWER_GRACE_SEC)

    try:
        wait_for_ssh(host, os_family=os_family, timeout_sec=timeout_sec)
        return None
    except TimeoutError as first_err:
        log_vm_status_or_ignore(
            provider, server_infra_ref,
            f"{stage_name} cycle={cycle_number} initial-wait-timeout host={host}",
        )
        if not getattr(reset_retry_cfg, "enabled", True):
            msg = (
                f"SSH/WinRM unreachable on {host} ({os_family}) after "
                f"initial wait: {first_err}. Recovery disabled in config "
                f"(reset_retry.enabled=false) — no power_on/hard_reset "
                f"attempted. Stage failed."
            )
            logger.warning(msg)
            raise TimeoutError(msg) from first_err

        # Count prior retry rows for audit/logging only. No cap — every
        # revert + SSH check pair is entitled to its own ladder run. The
        # ladder itself is internally bounded (at most power_on then
        # hard_reset), so there's no infinite-loop risk. The old cap was
        # making user retries (where the test_run_id/cycle repeat) skip
        # recovery entirely, which defeats the purpose.
        with session_factory() as s:
            prior = s.query(TestRunStageRetryORM).filter(
                TestRunStageRetryORM.test_run_id == test_run_id,
                TestRunStageRetryORM.server_id == server_id,
                TestRunStageRetryORM.stage_name == stage_name,
                TestRunStageRetryORM.cycle_number == cycle_number,
            ).count()
        if prior > 0:
            logger.info(
                "Recovery audit: %d prior retry row(s) exist for "
                "(test_run=%d, server=%d, stage=%s, cycle=%d). "
                "Proceeding with ladder anyway (no cap).",
                prior, test_run_id, server_id, stage_name, cycle_number,
            )

        trigger_reason = (
            f"SSH/WinRM timeout after revert on {host} "
            f"(stage={stage_name}, cycle={cycle_number}): {first_err}"
        )
        logger.warning("Triggering VM recovery ladder: %s", trigger_reason)

        # Recovery ladder: power_on -> hard_reset (if stopped), or
        # hard_reset only (if running/unknown). Helper does the full
        # sequence including wait_for_vm_ready + wait_for_ssh. Raises
        # TimeoutError only when the whole ladder exhausts.
        reset_wait = getattr(reset_retry_cfg, "wait_sec", 180)
        recovery_action = None
        try:
            recovery_action = _recover_unreachable_vm(
                provider, server_infra_ref, host, os_family,
                ssh_wait_sec=reset_wait, ready_wait_sec=reset_wait,
            )
            log_vm_status_or_ignore(
                provider, server_infra_ref,
                f"{stage_name} cycle={cycle_number} post-{recovery_action}",
            )
        except TimeoutError as ladder_err:
            logger.error(
                "VM recovery ladder failed for server=%d: %s",
                server_id, ladder_err,
            )
            log_vm_status_or_ignore(
                provider, server_infra_ref,
                f"{stage_name} cycle={cycle_number} ladder-failed host={host}",
            )
            # Last-ditch: revert to stage entry snapshot and wait. This
            # gives the stage one more chance from a clean slate before
            # we bail. If this also fails, the stage fails.
            try:
                new_ip = restore_entry_snapshot()
            except Exception as e:
                full_msg = (
                    f"SSH/WinRM unreachable on {host} ({os_family}) and "
                    f"recovery failed. Initial wait: {first_err}. Recovery "
                    f"ladder tried and failed: {ladder_err}. Last-ditch "
                    f"entry-snapshot revert raised: {e}. Stage failed."
                )
                logger.error(full_msg)
                with session_factory() as s:
                    s.add(TestRunStageRetryORM(
                        test_run_id=test_run_id, server_id=server_id,
                        stage_name=stage_name, cycle_number=cycle_number,
                        outcome="reset_ok_retry_failed",
                        trigger_reason=trigger_reason,
                        log_ref=f"ladder failed ({ladder_err}); entry-snapshot revert raised: {e}",
                    ))
                    s.commit()
                raise TimeoutError(full_msg) from first_err
            post_host = new_ip or host
            try:
                wait_for_ssh(post_host, os_family=os_family, timeout_sec=reset_wait)
            except TimeoutError as third_err:
                full_msg = (
                    f"SSH/WinRM unreachable on {post_host} ({os_family}) and "
                    f"recovery failed. Initial wait: {first_err}. Recovery "
                    f"ladder tried and failed: {ladder_err}. Last-ditch "
                    f"entry-snapshot revert succeeded but post-revert "
                    f"wait_for_ssh also timed out: {third_err}. Stage failed."
                )
                logger.error(full_msg)
                log_vm_status_or_ignore(
                    provider, server_infra_ref,
                    f"{stage_name} cycle={cycle_number} post-revert-wait-timeout host={post_host}",
                )
                with session_factory() as s:
                    s.add(TestRunStageRetryORM(
                        test_run_id=test_run_id, server_id=server_id,
                        stage_name=stage_name, cycle_number=cycle_number,
                        outcome="reset_ok_retry_failed",
                        trigger_reason=trigger_reason,
                        log_ref=f"ladder failed ({ladder_err}); post-revert wait_for_ssh failed: {third_err}",
                    ))
                    s.commit()
                raise TimeoutError(full_msg) from third_err
            recovery_action = "entry_snapshot_revert"
        except Exception as e:
            # Any non-TimeoutError from the helper is a provider-layer
            # error (get_vm_status raised with non-Exception, etc.).
            # Record and re-raise with context.
            full_msg = (
                f"SSH/WinRM unreachable on {host} ({os_family}). Initial "
                f"wait: {first_err}. Recovery helper raised provider-layer "
                f"error: {e}. Stage failed."
            )
            logger.error(full_msg)
            with session_factory() as s:
                s.add(TestRunStageRetryORM(
                    test_run_id=test_run_id, server_id=server_id,
                    stage_name=stage_name, cycle_number=cycle_number,
                    outcome="reset_failed",
                    trigger_reason=trigger_reason,
                    log_ref=f"recovery helper error: {e}",
                ))
                s.commit()
            raise TimeoutError(full_msg) from first_err

        post_host = host

        with session_factory() as s:
            s.add(TestRunStageRetryORM(
                test_run_id=test_run_id, server_id=server_id,
                stage_name=stage_name, cycle_number=cycle_number,
                outcome="reset_ok_retry_succeeded",
                trigger_reason=trigger_reason,
                log_ref=f"action={recovery_action}; wait_sec={reset_wait}; post_host={post_host}",
            ))
            s.commit()
        logger.info(
            "VM recovery (%s) recovered server=%d stage=%s cycle=%d (new_host=%s)",
            recovery_action, server_id, stage_name, cycle_number, post_host,
        )
        return post_host


class BaselineExecutionEngine:
    """Executes baseline-compare tests with multi-target barrier pattern."""

    def __init__(
        self,
        config: AppConfig,
        credentials: CredentialsStore,
        hypervisor: HypervisorProvider,
    ):
        self._config = config
        self._credentials = credentials
        self._hypervisor = hypervisor
        self._resolver = PackageResolver()
        self._deployer = PackageDeployer()
        self._stats_parser = StatsParser()
        self._jtl_parser = JtlParser()
        self._orchestrator_url = self._build_orchestrator_url()
        self._trim_start_sec = config.stats.stats_trim_start_sec
        self._trim_end_sec = config.stats.stats_trim_end_sec
        self._jtl_min_success_rate = config.stats.jtl_min_success_rate_pct

    @staticmethod
    def _build_orchestrator_url() -> str:
        """Build orchestrator's own HTTP URL for WinRM file pulls."""
        import socket as _socket
        host = _socket.gethostname()
        try:
            ip = _socket.gethostbyname(host)
        except _socket.gaierror:
            ip = "127.0.0.1"
        return f"http://{ip}:8000"

    def execute(
        self,
        session: Session,
        baseline_test: BaselineTestRunORM,
        target_configs: List[Dict],
        lab: LabORM,
        scenario: ScenarioORM,
        load_profiles: List[LoadProfileORM],
        duration_overrides: Optional[Dict[int, tuple]] = None,
    ) -> Dict[int, Dict[int, ExecutionResult]]:
        """Execute test on all targets for all load profiles with barriers.

        Args:
            session: DB session
            baseline_test: The BaselineTestRunORM
            target_configs: List of dicts with keys:
                target_orm, server, loadgen, test_snapshot, compare_snapshot,
                thread_counts (Dict[lp_id, int]), jmx_data_paths (Dict[lp_id, str])
            lab: Lab configuration
            scenario: Scenario configuration
            load_profiles: Load profiles to execute
            duration_overrides: Dict of lp_id -> (duration_sec, ramp_up_sec).
                NULL/missing = use LP defaults.

        Returns:
            Dict of server_id -> Dict of load_profile_id -> ExecutionResult
        """
        if duration_overrides is None:
            duration_overrides = {}
        emulator_port = self._config.emulator.emulator_api_port
        # results[server_id][lp_id] = ExecutionResult
        results: Dict[int, Dict[int, ExecutionResult]] = {}
        for tc in target_configs:
            results[tc["server"].id] = {}

        for lp in load_profiles:
            # Resolve duration overrides for this load profile
            eff_duration, eff_ramp_up = duration_overrides.get(
                lp.id, (lp.duration_sec, lp.ramp_up_sec),
            )

            logger.info(
                "Executing profile '%s' on %d targets (duration=%ds, ramp_up=%ds)",
                lp.name, len(target_configs), eff_duration, eff_ramp_up,
            )

            baseline_test.current_load_profile_id = lp.id
            session.commit()

            # ── Phase 1: Restore all targets to snapshot ──
            for tc in target_configs:
                server = tc["server"]
                test_snapshot = tc["test_snapshot"]
                logger.info("Reverting %s to snapshot '%s'", server.hostname, test_snapshot.name)
                new_ip = self._hypervisor.restore_snapshot(
                    server.server_infra_ref, test_snapshot.provider_ref,
                )
                self._hypervisor.wait_for_vm_ready(server.server_infra_ref)
                if new_ip and new_ip != server.ip_address:
                    logger.info("IP changed: %s -> %s", server.ip_address, new_ip)
                    server.ip_address = new_ip
                    session.commit()
                wait_for_ssh(server.ip_address, os_family=server.os_family.value)
            # ── BARRIER: all targets restored ──

            # ── Phase 2: Deploy + configure + start stats on all targets ──
            # Import helper for server_steady extra_properties
            from orchestrator.core.baseline_orchestrator import BaselineOrchestrator

            # Track per-target resources for later phases
            target_resources = []
            for tc in target_configs:
                server = tc["server"]
                loadgen = tc["loadgen"]
                target_orm = tc["target_orm"]

                target_cred = self._credentials.get_server_credential(
                    server.id, server.os_family.value,
                )
                target_executor = create_executor(
                    os_family=server.os_family.value,
                    host=server.ip_address,
                    username=target_cred.username,
                    password=target_cred.password,
                    orchestrator_url=self._orchestrator_url,
                )

                # Deploy emulator if needed
                self._deploy_emulator_if_needed(session, target_executor, lab, server)

                # Clean emulator dirs
                self._clean_emulator_dirs(target_executor, server)

                # Configure emulator
                em_client = EmulatorClient(
                    host=server.ip_address, port=emulator_port,
                )
                partner_fqdn = "localhost"
                if target_orm.partner_id and target_orm.partner_id != server.id:
                    partner_server = session.get(ServerORM, target_orm.partner_id)
                    partner_fqdn = partner_server.ip_address

                # Output folders from target config (comma-separated)
                if target_orm.output_folders:
                    out_folders = [f.strip() for f in target_orm.output_folders.split(",") if f.strip()]
                elif server.os_family.value == "windows":
                    from orchestrator.app import app_config
                    out_folders = [app_config.windows.emulator_output_dir]
                else:
                    out_folders = ["/opt/emulator/output"]

                em_client.set_config(
                    output_folders=out_folders,
                    partner={"fqdn": partner_fqdn, "port": emulator_port},
                    stats={
                        "default_interval_sec": self._config.stats.collect_interval_sec,
                    },
                    service_monitor_patterns=target_orm.service_monitor_patterns,
                )

                # Start emulator stats collection
                start_resp = em_client.start_test(
                    test_run_id=str(baseline_test.id),
                    scenario_id=scenario.name,
                    mode="normal",
                    collect_interval_sec=self._config.stats.collect_interval_sec,
                    thread_count=tc["thread_counts"][lp.id],
                    duration_sec=eff_duration,
                )
                test_id = start_resp.get("test_id", f"baseline-{baseline_test.id}-lp{lp.id}-srv{server.id}")

                # Prepare loadgen executor
                loadgen_cred = self._credentials.get_server_credential(
                    loadgen.id, loadgen.os_family.value,
                )
                loadgen_executor = create_executor(
                    os_family=loadgen.os_family.value,
                    host=loadgen.ip_address,
                    username=loadgen_cred.username,
                    password=loadgen_cred.password,
                )
                jmeter_ctrl = JMeterController(
                    executor=loadgen_executor,
                    jmeter_bin="/opt/jmeter/bin/jmeter",
                    os_family=loadgen.os_family.value,
                )

                target_resources.append({
                    "tc": tc,
                    "target_executor": target_executor,
                    "em_client": em_client,
                    "test_id": test_id,
                    "loadgen_executor": loadgen_executor,
                    "jmeter_ctrl": jmeter_ctrl,
                })
            # ── BARRIER: all targets configured and collecting stats ──

            # ── Phase 3: Start JMeter on all targets ──
            jmeter_pids = []
            for tr in target_resources:
                tc = tr["tc"]
                server = tc["server"]
                loadgen = tc["loadgen"]
                run_dir = (
                    f"/opt/jmeter/runs/baseline_{baseline_test.id}"
                    f"/lg_{loadgen.id}/target_{server.id}"
                )

                # For templates using /work: allocate pool on emulator, build extra JMeter props
                extra_props = None
                if tc.get("needs_pool"):
                    BaselineOrchestrator._setup_pool(tr["em_client"], tc["template_type"])
                    extra_props = BaselineOrchestrator._build_work_extra_properties()

                pid = tr["jmeter_ctrl"].start(
                    jmx_path=f"{run_dir}/test.jmx",
                    jtl_path=f"{run_dir}/results_{lp.name}.jtl",
                    log_path=f"{run_dir}/jmeter_{lp.name}.log",
                    thread_count=tc["thread_counts"][lp.id],
                    ramp_up_sec=eff_ramp_up,
                    duration_sec=86400,  # 24h — orchestrator controls end, not JMeter
                    target_host=server.ip_address,
                    target_port=emulator_port,
                    ops_sequence_path=tc["jmx_data_paths"][lp.id],
                    extra_properties=extra_props,
                )
                jmeter_pids.append(pid)
                logger.info("Started JMeter for %s (pid=%s)", server.hostname, pid)
            # ── BARRIER: all JMeter instances running ──

            # ── Phase 4: Single wait for all ──
            # JMeter runs indefinitely (duration_sec=3600); orchestrator controls the end.
            total_wait = eff_ramp_up + eff_duration
            logger.info("Waiting %ds for test (ramp_up=%d + duration=%d), then stopping JMeter",
                        total_wait, eff_ramp_up, eff_duration)
            time.sleep(total_wait)

            # ── Phase 5: Stop + collect from all targets ──
            for i, tr in enumerate(target_resources):
                tc = tr["tc"]
                server = tc["server"]
                loadgen = tc["loadgen"]

                try:
                    # Stop JMeter
                    run_dir = (
                        f"/opt/jmeter/runs/baseline_{baseline_test.id}"
                        f"/lg_{tc['loadgen'].id}/target_{server.id}"
                    )
                    jtl_path = f"{run_dir}/results_{lp.name}.jtl"
                    tr["jmeter_ctrl"].stop(jmeter_pids[i], jtl_path=jtl_path)

                    # Stop emulator and collect stats
                    tr["em_client"].stop_test(tr["test_id"])
                    stats_json = tr["em_client"].get_all_stats(
                        test_run_id=str(baseline_test.id),
                    )

                    # Save stats to disk
                    results_base = Path(self._config.results_dir) / str(baseline_test.id) / f"server_{server.id}"
                    stats_dir = results_base / "stats"
                    stats_dir.mkdir(parents=True, exist_ok=True)
                    stats_path = str(stats_dir / f"lp{lp.id}_stats.json")

                    with open(stats_path, "w", encoding="utf-8") as f:
                        json.dump(stats_json, f, indent=2)

                    # Download JTL from loadgen
                    jtl_dir = results_base / "jtl"
                    jtl_dir.mkdir(parents=True, exist_ok=True)
                    local_jtl = str(jtl_dir / f"lp{lp.id}.jtl")
                    run_dir = (
                        f"/opt/jmeter/runs/baseline_{baseline_test.id}"
                        f"/lg_{loadgen.id}/target_{server.id}"
                    )
                    remote_jtl = f"{run_dir}/results_{lp.name}.jtl"
                    tr["loadgen_executor"].download(remote_jtl, local_jtl)

                    # Validate JTL: check that enough requests succeeded
                    jtl_result = self._jtl_parser.parse(local_jtl)
                    success_rate = 100.0 - jtl_result.error_rate_percent
                    logger.info(
                        "JTL validation for %s / profile '%s': "
                        "%d total requests, %d errors, "
                        "success rate=%.2f%% (threshold=%.1f%%)",
                        server.hostname, lp.name,
                        jtl_result.total_requests, jtl_result.total_errors,
                        success_rate, self._jtl_min_success_rate,
                    )
                    if jtl_result.total_requests == 0:
                        raise RuntimeError(
                            f"JTL validation FAILED for {server.hostname} / "
                            f"profile '{lp.name}': JTL file contains 0 requests. "
                            f"JMeter may not have started or emulator was unreachable."
                        )
                    if success_rate < self._jtl_min_success_rate:
                        # Log per-label breakdown for diagnostics
                        for label, lr in jtl_result.per_label.items():
                            if lr.errors > 0:
                                logger.error(
                                    "  label '%s': %d/%d failed (%.1f%% error rate)",
                                    label, lr.errors, lr.count, lr.error_rate_percent,
                                )
                        raise RuntimeError(
                            f"JTL validation FAILED for {server.hostname} / "
                            f"profile '{lp.name}': success rate {success_rate:.2f}% "
                            f"is below threshold {self._jtl_min_success_rate:.1f}%. "
                            f"({jtl_result.total_errors}/{jtl_result.total_requests} "
                            f"requests failed). Stats data from this run is unreliable."
                        )

                    # Download JMeter log from loadgen
                    logs_dir = results_base / "logs"
                    logs_dir.mkdir(parents=True, exist_ok=True)
                    local_jmeter_log = str(logs_dir / f"lp{lp.id}_jmeter.log")
                    remote_jmeter_log = f"{run_dir}/jmeter_{lp.name}.log"
                    try:
                        tr["loadgen_executor"].download(remote_jmeter_log, local_jmeter_log)
                        logger.info("Downloaded JMeter log: %s", local_jmeter_log)
                    except Exception as e:
                        logger.warning("Failed to download JMeter log (non-fatal): %s", e)
                        local_jmeter_log = ""

                    # Download emulator logs from target
                    local_emulator_log = str(logs_dir / f"lp{lp.id}_emulator_logs.tar.gz")
                    try:
                        tr["em_client"].download_logs(local_emulator_log)
                        logger.info("Downloaded emulator logs: %s", local_emulator_log)
                    except Exception as e:
                        logger.warning("Failed to download emulator logs (non-fatal): %s", e)
                        local_emulator_log = ""

                    # Compute stats summary
                    samples = stats_json.get("samples", [])
                    trimmed = self._stats_parser.trim_samples(
                        samples, self._trim_start_sec, self._trim_end_sec,
                    )
                    stats_summary = self._stats_parser.compute_summary(trimmed)

                    # Save JMX test case data path
                    jmx_dir = results_base / "jmx_data"
                    jmx_dir.mkdir(parents=True, exist_ok=True)
                    local_jmx = str(jmx_dir / f"lp{lp.id}_ops_sequence.csv")
                    remote_jmx = tc["jmx_data_paths"][lp.id]
                    tr["loadgen_executor"].download(remote_jmx, local_jmx)

                    results[server.id][lp.id] = ExecutionResult(
                        stats_path=stats_path,
                        jtl_path=local_jtl,
                        stats_summary=stats_summary,
                        jmx_test_case_data_path=local_jmx,
                        jmeter_log_path=local_jmeter_log,
                        emulator_log_path=local_emulator_log,
                        jtl_total_requests=jtl_result.total_requests,
                        jtl_total_errors=jtl_result.total_errors,
                        jtl_success_rate_pct=round(success_rate, 2),
                    )

                    logger.info(
                        "Profile '%s' execution complete for %s. Stats: %s",
                        lp.name, server.hostname, stats_path,
                    )
                finally:
                    tr["target_executor"].close()
                    try:
                        tr["loadgen_executor"].close()
                    except Exception:
                        pass
                    try:
                        tr["em_client"].close()
                    except Exception:
                        pass

        return results

    def _deploy_emulator_if_needed(
        self,
        session: Session,
        executor: RemoteExecutor,
        lab: LabORM,
        server: ServerORM,
    ) -> None:
        """Deploy emulator to target if not already installed."""
        if not lab.emulator_package_grp_id:
            return

        installed = self._deployer.check_status_any(
            session, executor, [lab.emulator_package_grp_id], server,
        )
        if installed:
            logger.info("Emulator already installed on %s, skipping deploy", server.hostname)
            return

        emu_packages = self._resolver.resolve(
            session, [lab.emulator_package_grp_id], server,
        )
        self._deployer.deploy_all(executor, emu_packages)
        logger.info("Deployed emulator to %s", server.hostname)

        # Start the emulator after deployment
        for pkg in emu_packages:
            if pkg.run_command:
                start_cmd = f"sudo {pkg.run_command}" if server.os_family.value != "windows" else pkg.run_command
                logger.info("Starting emulator on %s: %s", server.hostname, start_cmd)
                result = executor.execute(start_cmd, timeout_sec=60)
                if not result.success:
                    raise RuntimeError(
                        f"Emulator start failed on {server.hostname}: {result.stderr}"
                    )

    def _clean_emulator_dirs(
        self, executor: RemoteExecutor, server: ServerORM,
    ) -> None:
        """Clean emulator output/stats directories for a fresh run."""
        if server.os_family.value == "windows":
            from orchestrator.app import app_config
            wc = app_config.windows
            cmd = (
                'powershell -Command "'
                f"Remove-Item -Recurse -Force -ErrorAction SilentlyContinue '{wc.emulator_output_dir}\\*';"
                f"Remove-Item -Recurse -Force -ErrorAction SilentlyContinue '{wc.emulator_stats_dir}\\*'"
                '"'
            )
        else:
            cmd = "sudo rm -rf /opt/emulator/output/* /opt/emulator/stats/*"
        try:
            executor.execute(cmd)
        except Exception as e:
            logger.warning("Clean command failed on %s: %s", server.hostname, e)
