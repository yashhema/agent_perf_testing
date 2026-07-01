"""Phase A worker for Test Batches (GROUPED_TEST_DESIGN.md section 4).

Public API:
    run_phase_a(batch_id: int) -> None

Spawned as a daemon thread by POST /test-batches. Uses its own DB
session. Never raises — terminal errors translate to batch.status=
'failed' + failure_reason.

Outer loop: agent_sets (submission order).
Inner loop: servers (parallel via ThreadPoolExecutor).
Per (server, agent_set):
    1. revert server to OS baseline (reuse _restore_with_retry)
    2. for each agent (ordered by agent_id): one install attempt;
       on failure, one full retry; on retry failure, row + batch fail
    3. take snapshot via SnapshotManager; update row.snapshot_id

Any failure -> batch fails -> cancel pending work. Cancellation check
runs between agent_sets.
"""

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from orchestrator.core.agent_installer_runner import (
    run_command_list, run_single, run_step_list, make_file_archive_url,
)
from orchestrator.core.baseline_orchestrator import BaselineOrchestrator
from orchestrator.infra.hypervisor import create_hypervisor_provider
from orchestrator.infra.remote_executor import create_executor
from orchestrator.models.database import SessionLocal
from orchestrator.models.orm import (
    AgentInstallerORM,
    LabORM,
    ServerORM,
    SnapshotORM,
    SubgroupDefinitionORM,
    TestBatchAgentStepStatusORM,
    TestBatchORM,
    TestBatchServerSnapshotStatusORM,
)
from orchestrator.core.baseline_execution import wait_for_stable_transport
from orchestrator.core.reboot_state import check_pending_reboot
from orchestrator.services.agent_presence import (
    detect_agent, enumerate_processes, build_enumerate_command,
    check_stats_monitoring_ready, detect_agent_version,
)
from orchestrator.services.snapshot_manager import SnapshotManager

logger = logging.getLogger(__name__)

_LOG_ROOT = Path("artifacts") / "batch_logs"
_MAX_SNAPSHOT_NAME_LEN = 80
_STEP_TIMEOUT_SEC = 1800

# Substrings (in repr of an exception) that mean "the WinRM/SSH transport
# went away mid-call" — typically the agent installer rebooted the VM,
# bounced WinRM, or reset the firewall. Treated as recoverable: wait for
# the listener to come back, recreate the executor, retry the step once.
_CONNECTIVITY_HINTS = (
    "HTTPConnectionPool", "Max retries exceeded", "Connection aborted",
    "ConnectionRefusedError", "ConnectionResetError", "ConnectionError",
    "EOFError", "TimeoutError", "Read timed out",
    "WinRMTransportError", "WSManFault", "InvalidCredentialsError",
    "NoValidConnectionsError", "Unable to connect",
    "/wsman", "TransportError", "BrokenPipeError",
    "SSHException",  # paramiko top-level
)


def _is_connectivity_error(exc: BaseException) -> bool:
    s = f"{type(exc).__name__}: {exc}"
    return any(h in s for h in _CONNECTIVITY_HINTS)


def _make_executor(server, cred):
    return create_executor(
        os_family=server.os_family.value,
        host=server.ip_address,
        username=cred.username,
        password=cred.password,
    )


def _wait_for_transport_back(provider, server, timeout_sec: int = 300):
    """Run the canonical post-revert ladder so a rebooting/installing VM
    has a chance to bring SSH/WinRM back before we retry."""
    from orchestrator.core.baseline_execution import post_revert_wait_for_ssh
    os_family = (
        server.os_family.value
        if hasattr(server.os_family, "value") else server.os_family
    )
    post_revert_wait_for_ssh(
        provider, server.server_infra_ref, server.ip_address,
        os_family, timeout_sec=timeout_sec,
    )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def run_phase_a(batch_id: int) -> None:
    """Daemon-thread entry point. Opens own session. Never raises."""
    session = SessionLocal()
    try:
        _run(session, batch_id)
    except Exception as e:
        logger.exception("phase_a worker crashed for batch %s", batch_id)
        try:
            _mark_batch_failed(session, batch_id, f"worker crashed: {e}")
        except Exception:
            logger.exception("failed to mark batch %s failed after crash", batch_id)
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------

def _run(session: Session, batch_id: int) -> None:
    from orchestrator import app as _app  # late import avoids circular
    creds = _app.credentials

    batch = session.get(TestBatchORM, batch_id)
    if batch is None:
        logger.error("batch %s not found", batch_id)
        return
    if batch.status != "pending":
        logger.warning(
            "batch %s not pending (status=%s) - skipping", batch_id, batch.status,
        )
        return

    batch.status = "generating_snapshots"
    batch.started_at = datetime.utcnow()
    session.commit()

    lab = session.get(LabORM, batch.lab_id)
    provider = create_hypervisor_provider(
        hypervisor_type=lab.hypervisor_type.value,
        url=lab.hypervisor_manager_url,
        port=lab.hypervisor_manager_port,
        credential=creds.get_hypervisor_credential(lab.hypervisor_type.value),
    )
    snap_mgr = SnapshotManager(creds)

    for agent_set_id in batch.agent_set_ids:
        if _is_cancelled(session, batch_id):
            logger.info("batch %s cancelled - stopping", batch_id)
            return

        agent_set = session.get(SubgroupDefinitionORM, agent_set_id)
        server_ids = list(batch.server_ids)

        results: dict = {}
        with ThreadPoolExecutor(max_workers=max(1, len(server_ids))) as pool:
            futures = {
                pool.submit(
                    _process_server,
                    batch_id, agent_set_id, sid,
                    lab_id=lab.id, provider=provider, snap_mgr=snap_mgr,
                ): sid for sid in server_ids
            }
            for fut in as_completed(futures):
                sid = futures[fut]
                try:
                    results[sid] = fut.result()
                except Exception as e:
                    logger.exception(
                        "server %s crashed in agent_set %s", sid, agent_set_id,
                    )
                    results[sid] = (False, f"server worker crashed: {e}")

        failures = [(sid, err) for sid, (ok, err) in results.items() if not ok]
        if failures:
            reason = f"agent_set={agent_set.name}: " + "; ".join(
                f"server_id={sid}: {err}" for sid, err in failures
            )
            _mark_batch_failed(session, batch_id, reason)
            return

    batch = session.get(TestBatchORM, batch_id)
    batch.status = "creating_tests"
    session.commit()
    logger.info("batch %s phase A complete; awaiting Phase B", batch_id)


# ---------------------------------------------------------------------------
# Per-(server, agent_set) inner loop
# ---------------------------------------------------------------------------

def _process_server(
    batch_id: int,
    agent_set_id: int,
    server_id: int,
    *,
    lab_id: int,
    provider,
    snap_mgr: SnapshotManager,
) -> Tuple[bool, Optional[str]]:
    """One thread per server. Opens own session. Returns (ok, error)."""
    from orchestrator import app as _app
    creds = _app.credentials

    session = SessionLocal()
    try:
        row = (
            session.query(TestBatchServerSnapshotStatusORM)
            .filter_by(
                batch_id=batch_id, server_id=server_id,
                agent_set_id=agent_set_id,
            )
            .one()
        )
        # Phase A retry: skip slots already completed in a prior attempt.
        if row.status == "completed":
            logger.info(
                "batch %s server %s agent_set %s already completed - skipping",
                batch_id, server_id, agent_set_id,
            )
            return (True, None)

        batch = session.get(TestBatchORM, batch_id)
        server = session.get(ServerORM, server_id)
        lab = session.get(LabORM, lab_id)
        agent_set = session.get(SubgroupDefinitionORM, agent_set_id)

        # --- revert ---
        row.status = "reverting"
        row.started_at = datetime.utcnow()
        session.commit()

        os_baseline = _resolve_os_baseline(
            session, server_id, batch.os_parent_test_id,
        )
        if os_baseline is None:
            return _row_fail(
                session, row,
                f"OS baseline snapshot not found for server {server_id} "
                f"in parent test {batch.os_parent_test_id} (precheck should have caught)",
            )

        try:
            BaselineOrchestrator._restore_with_retry(
                provider,
                server.server_infra_ref,
                os_baseline.provider_ref,
                os_baseline.name,
                server.hostname,
                expected_snapshot_id=os_baseline.provider_snapshot_id,
            )
        except RuntimeError as e:
            return _row_fail(session, row, f"revert failed: {e}")

        session.refresh(server)  # picks up Vultr IP change if any
        cred = creds.get_server_credential(server.id, server.os_family.value)

        # --- boot-stability gate -------------------------------------------
        # After a revert the box often does ONE reboot (a pending reboot baked
        # into the snapshot, or one requested by an install step). Wait for the
        # transport to come up AND STAY up before we touch it, so we don't race
        # a settling box and thrash the install through retries. Only then probe
        # for a *persistent* pending reboot (a genuinely dirty snapshot that
        # never settles); a box that is briefly unprobeable is NOT failed.
        try:
            wait_for_stable_transport(server.ip_address, server.os_family.value)
        except TimeoutError as e:
            return _row_fail(
                session, row, f"target never stabilized after revert: {e}",
            )

        # executor_box is mutable so step closures see the post-recovery
        # session if the install reboots the VM and we recreate the
        # underlying winrm.Session / paramiko.SSHClient mid-flight.
        executor_box = [_make_executor(server, cred)]

        try:
            check_pending_reboot(
                executor_box[0], server.os_family.value,
                server.hostname, os_baseline.name,
            )
        except RuntimeError as e:
            return _row_fail(session, row, str(e))

        # --- install each agent in order ---
        row.status = "installing"
        session.commit()

        from orchestrator.models.orm import AgentORM
        agent_ids = sorted(a.agent_id for a in agent_set.agents)
        installed_versions: dict = {}
        try:
            for agent_id in agent_ids:
                row.current_agent_id = agent_id
                session.commit()
                installer = _pick_installer(session, agent_id, server)
                if installer is None:
                    return _row_fail(
                        session, row, f"no installer for agent {agent_id}",
                    )
                ok, reason = _install_agent_with_retry(
                    session, batch_id, server_id, agent_set_id, agent_id,
                    installer=installer, executor_box=executor_box,
                    provider=provider, server=server, cred=cred,
                )
                if not ok:
                    return _row_fail(session, row, f"agent {agent_id}: {reason}")
                # Record the exact package version installed for this agent so
                # results trace back to the build even if the installer's active
                # version is switched later. Also capture the agent's
                # SELF-REPORTED version (via the detection rule's version_cmd)
                # so results can be grouped/compared by real version and a bad
                # install (label != reported) can be spotted. version_cmd is
                # optional — detected_version stays None when unset.
                agent_orm = session.get(AgentORM, agent_id)
                detected_version = None
                if agent_orm is not None:
                    try:
                        detected_version = detect_agent_version(
                            session, executor_box[0], server, agent_orm,
                        )
                    except Exception as e:  # never block install on this
                        logger.warning(
                            "detect_agent_version failed for agent %s: %s",
                            agent_id, e,
                        )
                installed_versions[str(agent_id)] = {
                    "version": installer.package_version,
                    "url": installer.agent_package_url,
                    "detected_version": detected_version,
                }
            row.installed_package_versions = installed_versions
            session.commit()

            # --- verify running BEFORE snapshot ---
            # Active process-presence check via agent_detection_rules.service_regex
            # (mirrors api/admin.py server-prep Step 10 + setup/snapshot_tester).
            row.status = "verifying"
            row.current_agent_id = None
            session.commit()

            ok, reason = _verify_agents_running(
                session, batch_id, server_id, agent_set_id,
                server=server, agent_set=agent_set,
                executor_box=executor_box, provider=provider, cred=cred,
            )
            if not ok:
                return _row_fail(session, row, reason)

            # --- stats-collection readiness BEFORE snapshot ---
            # An agent whose monitored patterns match no live process will
            # record CPU/memory as 0 in every report. Refuse to bake such a
            # target into a snapshot — fail now with the full process table so
            # the operator can fix the pattern (see agent_presence.py).
            ok, reason = _verify_stats_readiness(
                session, batch_id, server_id, agent_set_id,
                server=server, agent_set=agent_set, executor_box=executor_box,
            )
            if not ok:
                return _row_fail(session, row, reason)
        finally:
            try:
                executor_box[0].close()
            except Exception:
                pass

        # --- snapshot ---
        row.status = "snapshotting"
        row.current_agent_id = None
        session.commit()

        snap_name = _build_snapshot_name(batch_id, server.hostname, agent_set.name)
        try:
            snap = snap_mgr.take_snapshot(
                session, server, lab, snap_name,
                description=f"batch {batch_id} / {agent_set.name}",
            )
        except Exception as e:
            return _row_fail(session, row, f"snapshot failed: {e}")

        row.snapshot_id = snap.id
        row.status = "completed"
        row.completed_at = datetime.utcnow()
        session.commit()
        return (True, None)
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Per-agent install with one retry
# ---------------------------------------------------------------------------

def _install_agent_with_retry(
    session: Session,
    batch_id: int,
    server_id: int,
    agent_set_id: int,
    agent_id: int,
    *,
    installer: AgentInstallerORM,
    executor_box: list,
    provider,
    server,
    cred,
) -> Tuple[bool, Optional[str]]:
    for attempt in (1, 2):
        ok, step, err = _install_agent_once(
            session, batch_id, server_id, agent_set_id, agent_id,
            installer=installer, executor_box=executor_box,
            provider=provider, server=server, cred=cred,
            attempt=attempt,
        )
        if ok:
            return (True, None)
        if attempt == 2:
            return (False, f"step='{step}' failed after retry: {err}")
    return (False, "unreachable")


def _agent_param_store():
    """File-backed per-agent parameter store (sibling of credentials JSON)."""
    from orchestrator.config.agent_parameters import (
        AgentParameterStore, default_store_path,
    )
    config_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))))),
        "config", "orchestrator.yaml")
    cred_path = os.path.join(os.path.dirname(config_path), "credentials.json")
    return AgentParameterStore(default_store_path(cred_path))


def _agent_param_env(agent_id: int):
    """Build (env, param_types, redact_values) for an agent's step injection."""
    from orchestrator.config.agent_parameters import build_injection
    return build_injection(_agent_param_store(), agent_id)


def _install_agent_once(
    session,
    batch_id: int,
    server_id: int,
    agent_set_id: int,
    agent_id: int,
    *,
    installer: AgentInstallerORM,
    executor_box: list,
    provider,
    server,
    cred,
    attempt: int,
) -> Tuple[bool, Optional[str], Optional[str]]:
    """Returns (ok, failed_step_or_None, error_or_None)."""
    timeout = installer.command_timeout_sec or _STEP_TIMEOUT_SEC
    has_script = bool(installer.script_package_url)

    agent_pkg_path = (
        installer.agent_package_extraction_path.rstrip("/")
        + "/" + _url_basename(installer.agent_package_url)
    )
    placeholders = {
        "agent_package_url": installer.agent_package_url,
        "agent_package": agent_pkg_path,
        "agent_extract_dir": installer.agent_package_extraction_path,
    }
    if has_script:
        script_pkg_path = (
            installer.script_package_extraction_path.rstrip("/")
            + "/" + _url_basename(installer.script_package_url)
        )
        placeholders.update({
            "script_package_url": installer.script_package_url,
            "script_package": script_pkg_path,
            "script_extract_dir": installer.script_package_extraction_path,
        })

    ctx = (batch_id, server_id, agent_set_id, agent_id, attempt)
    rec = (provider, server, cred, executor_box)

    r = _do_step_recoverable(
        session, ctx, "download_agent", rec,
        lambda: run_single(
            installer.agent_package_download_command,
            executor=executor_box[0], placeholders=placeholders,
            log_dir=_log_dir(*ctx[:-1], "download_agent", attempt),
            timeout_sec=timeout,
        ),
    )
    if not r.success:
        return (False, "download_agent", r.failure_reason)

    if installer.agent_package_extraction_command and installer.agent_package_extraction_command.strip():
        r = _do_step_recoverable(
            session, ctx, "extract_agent", rec,
            lambda: run_single(
                installer.agent_package_extraction_command,
                executor=executor_box[0], placeholders=placeholders,
                log_dir=_log_dir(*ctx[:-1], "extract_agent", attempt),
                timeout_sec=timeout,
            ),
        )
        if not r.success:
            return (False, "extract_agent", r.failure_reason)
    else:
        _record_skipped(session, ctx, "extract_agent")

    if has_script:
        r = _do_step_recoverable(
            session, ctx, "download_script", rec,
            lambda: run_single(
                installer.script_package_download_command,
                executor=executor_box[0], placeholders=placeholders,
                log_dir=_log_dir(*ctx[:-1], "download_script", attempt),
                timeout_sec=timeout,
            ),
        )
        if not r.success:
            return (False, "download_script", r.failure_reason)
        r = _do_step_recoverable(
            session, ctx, "extract_script", rec,
            lambda: run_single(
                installer.script_package_extraction_command,
                executor=executor_box[0], placeholders=placeholders,
                log_dir=_log_dir(*ctx[:-1], "extract_script", attempt),
                timeout_sec=timeout,
            ),
        )
        if not r.success:
            return (False, "extract_script", r.failure_reason)
    else:
        _record_skipped(session, ctx, "download_script")
        _record_skipped(session, ctx, "extract_script")

    # Parameter dictionary injected into the install list AND SingleTime steps
    # (the same env as SingleTime/Live Action): per-agent params +
    # AGENT_PARAMS_JSON, MONITORED_DIRS_JSON, file_archive_url, and — for
    # where=orchestrator steps — the target host + creds. Built once here so the
    # install_command list and singletime_setup share it.
    inst_os = (server.os_family.value
               if hasattr(server.os_family, "value") else server.os_family)
    inst_env, inst_ptypes, inst_redact = _agent_param_env(agent_id)
    from orchestrator.services.agent_set_config import derive_directories_for_agent
    inst_dirs = derive_directories_for_agent(session, server, agent_id)

    def _reboot_handler(wait_sec: int):
        """Multi-reboot support: caller-supplied callback for run_command_list.
        Closes the dead executor, runs the canonical post-revert ladder to
        wait for the listener back, then recreates the executor and returns
        it so subsequent commands in the install list use a fresh session.
        Mutates executor_box so later steps (status_check) also pick it up."""
        try:
            executor_box[0].close()
        except Exception:
            pass
        _wait_for_transport_back(provider, server, timeout_sec=wait_sec)
        # First-contact isn't enough: a box mid multi-reboot can answer once
        # then go down again, which makes the NEXT command fail and forces a
        # full install-list retry (re-firing this reboot command -> the loop we
        # saw). Require the transport to STAY up before handing back a fresh
        # executor. grace_sec=0: _wait_for_transport_back already slept the grace.
        wait_for_stable_transport(
            server.ip_address, server.os_family.value, grace_sec=0,
        )
        executor_box[0] = _make_executor(server, cred)
        return executor_box[0]

    r = _do_step_recoverable(
        session, ctx, "install", rec,
        lambda: run_command_list(
            installer.install_command,
            executor=executor_box[0], placeholders=placeholders,
            log_dir=_log_dir(*ctx[:-1], "install", attempt),
            timeout_sec=timeout,
            reboot_handler=_reboot_handler,
            os_family=inst_os, env=inst_env, param_types=inst_ptypes,
            redact_values=inst_redact,
            target_credential=(cred.username, cred.password),
            target_host=server.ip_address,
            monitored_directories=inst_dirs,
            file_archive_url=make_file_archive_url(),
        ),
    )
    if not r.success:
        return (False, "install", r.failure_reason)

    r = _do_step_recoverable(
        session, ctx, "status_check", rec,
        lambda: run_single(
            installer.status_command,
            executor=executor_box[0], placeholders=placeholders,
            log_dir=_log_dir(*ctx[:-1], "status_check", attempt),
            timeout_sec=timeout,
        ),
    )
    if not r.success:
        return (False, "status_check", r.failure_reason)

    # SingleTime Setup — runs once between install and the load test.
    # (AGENT_SETUP_AND_LIVE_ACTION_DESIGN.md §7.) Steps execute on target or
    # orchestrator with the per-agent parameter dictionary env-injected.
    st_cfg = installer.singletime_setup or {}
    st_steps = st_cfg.get("steps") if isinstance(st_cfg, dict) else None
    if st_steps:
        # Reuse the install-time parameter bundle (inst_os/inst_env/inst_ptypes/
        # inst_redact/inst_dirs) — identical injection for SingleTime steps.
        r = _do_step_recoverable(
            session, ctx, "singletime_setup", rec,
            lambda: run_step_list(
                st_steps,
                executor=executor_box[0], os_family=inst_os,
                env=inst_env, param_types=inst_ptypes, redact_values=inst_redact,
                log_dir=_log_dir(*ctx[:-1], "singletime_setup", attempt),
                timeout_sec=timeout,
                target_credential=(cred.username, cred.password),
                target_host=server.ip_address,
                monitored_directories=inst_dirs,
                file_archive_url=make_file_archive_url(),
            ),
        )
        if not r.success:
            return (False, "singletime_setup", r.failure_reason)

    return (True, None, None)


def _do_step(session, ctx, step: str, run_fn):
    batch_id, server_id, agent_set_id, agent_id, attempt = ctx
    log_dir = _log_dir(batch_id, server_id, agent_set_id, agent_id, step, attempt)
    row = TestBatchAgentStepStatusORM(
        batch_id=batch_id, server_id=server_id, agent_set_id=agent_set_id,
        agent_id=agent_id, step=step, attempt=attempt,
        status="running", started_at=datetime.utcnow(),
    )
    session.add(row)
    session.commit()
    try:
        result = run_fn(log_dir)
    except Exception as e:
        row.status = "failed"
        row.error_message = f"exception: {e}"
        row.completed_at = datetime.utcnow()
        session.commit()
        raise
    row.status = "succeeded" if result.success else "failed"
    row.completed_at = datetime.utcnow()
    if not result.success:
        row.error_message = result.failure_reason
    session.commit()
    return result


def _do_step_recoverable(session, ctx, step: str, recovery_ctx, run_fn):
    """Like _do_step but tolerates one mid-step WinRM/SSH outage.

    On a connectivity-class exception, runs post_revert_wait_for_ssh
    (the same recovery ladder revert paths use), recreates the
    executor in executor_box, then retries run_fn ONCE with the fresh
    session. The single TestBatchAgentStepStatusORM row reflects the
    final outcome (no second row for the recovered attempt).

    recovery_ctx = (provider, server, cred, executor_box).

    run_fn is parameterless — it should read executor_box[0] each
    call so the retry uses the recreated session.
    """
    provider, server, cred, executor_box = recovery_ctx
    batch_id, server_id, agent_set_id, agent_id, attempt = ctx
    row = TestBatchAgentStepStatusORM(
        batch_id=batch_id, server_id=server_id, agent_set_id=agent_set_id,
        agent_id=agent_id, step=step, attempt=attempt,
        status="running", started_at=datetime.utcnow(),
    )
    session.add(row)
    session.commit()

    try:
        result = run_fn()
    except Exception as e:
        if not _is_connectivity_error(e):
            row.status = "failed"
            row.error_message = f"exception: {e}"
            row.completed_at = datetime.utcnow()
            session.commit()
            raise
        logger.warning(
            "step '%s' agent=%d server=%d: connectivity lost mid-call (%s); "
            "waiting for transport to come back",
            step, agent_id, server_id, e,
        )
        try:
            executor_box[0].close()
        except Exception:
            pass
        try:
            _wait_for_transport_back(provider, server)
            executor_box[0] = _make_executor(server, cred)
        except Exception as ww:
            row.status = "failed"
            row.error_message = (
                f"connectivity recovery failed after step '{step}': {ww}"
            )
            row.completed_at = datetime.utcnow()
            session.commit()
            raise
        logger.info(
            "step '%s' agent=%d server=%d: transport back; retrying with "
            "fresh executor", step, agent_id, server_id,
        )
        try:
            result = run_fn()
        except Exception as e2:
            row.status = "failed"
            row.error_message = f"exception after recovery: {e2}"
            row.completed_at = datetime.utcnow()
            session.commit()
            raise

    row.status = "succeeded" if result.success else "failed"
    row.completed_at = datetime.utcnow()
    if not result.success:
        row.error_message = result.failure_reason
    session.commit()
    return result


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _pick_installer(session, agent_id: int, server: ServerORM):
    os_str = (
        f"{(server.os_vendor_family or '').strip()}"
        f"/{(server.os_major_ver or '').strip()}"
    )
    for inst in session.query(AgentInstallerORM).filter_by(agent_id=agent_id).all():
        try:
            if re.search(inst.os_match_regex, os_str):
                return inst
        except re.error:
            continue
    return None


def _verify_agents_running(
    session, batch_id, server_id, agent_set_id,
    *, server, agent_set, executor_box, provider, cred,
) -> Tuple[bool, Optional[str]]:
    """Probe each agent in agent_set; refuse to snapshot if any not running.
    Always dumps full process table + per-agent probe output to disk for
    post-mortem visibility.

    Tolerant of connectivity loss: if a probe raises a transport error
    (installer rebooted the box just before verify), waits for the
    listener to come back via the same post_revert ladder, recreates
    the executor, and retries the probe once.
    """
    log_dir = (
        _LOG_ROOT / str(batch_id) / str(server_id) / str(agent_set_id)
        / "verify_running"
    )
    log_dir.mkdir(parents=True, exist_ok=True)

    os_family = (
        server.os_family.value
        if hasattr(server.os_family, "value") else server.os_family
    )

    def _with_recovery(label, fn):
        try:
            return fn(executor_box[0])
        except Exception as e:
            if not _is_connectivity_error(e):
                raise
            logger.warning(
                "verify_running %s: connectivity lost (%s); waiting", label, e,
            )
            try: executor_box[0].close()
            except Exception: pass
            _wait_for_transport_back(provider, server)
            executor_box[0] = _make_executor(server, cred)
            logger.info("verify_running %s: transport back; retrying", label)
            return fn(executor_box[0])

    # Always dump the live process table first — invaluable when a probe
    # comes up "not running" but the binary is actually present.
    try:
        proc_dump = _with_recovery(
            "enumerate", lambda ex: enumerate_processes(ex, os_family),
        )
    except Exception as e:
        proc_dump = f"<process enumeration failed even after recovery: {e}>"

    # Prepend a header that states the command we ran AND exactly which service
    # patterns the per-agent probes will search for, so the dump explains itself
    # (no source-reading needed to know "what are we even looking for here").
    from orchestrator.models.orm import AgentORM, AgentDetectionRuleORM
    det_os_str = (
        f"{(server.os_vendor_family or '').strip()} {os_family}"
    ).strip().lower()
    hdr = [
        "===== process enumeration =====",
        f"command run: {build_enumerate_command(os_family)}",
        "purpose: full process/service table, captured BEFORE the per-agent",
        "         running-probes, so you can see whether each agent's process",
        "         is present at all even when the service probe prints NONE.",
        f"os_str (detection rules matched against): {det_os_str!r}",
        "the per-agent probes will search for these service patterns:",
    ]
    for sa in agent_set.agents:
        a = session.get(AgentORM, sa.agent_id)
        if a is None:
            hdr.append(f"  - agent_id={sa.agent_id}: NOT found in DB")
            continue
        a_rules = (
            session.query(AgentDetectionRuleORM)
            .filter(AgentDetectionRuleORM.agent_id == a.id)
            .all()
        )
        if not a_rules:
            hdr.append(f"  - {a.name} (id={a.id}): NO detection rules configured "
                       "-> will report running=false with no probe")
            continue
        for rr in a_rules:
            try:
                will = re.search(rr.os_regex, det_os_str, re.IGNORECASE) is not None
            except re.error:
                will = False
            hdr.append(
                f"  - {a.name} (id={a.id}): service_regex={rr.service_regex!r} "
                f"(rule #{rr.id} os_regex={rr.os_regex!r} -> "
                f"{'WILL probe' if will else 'SKIP: os_regex no match'})"
            )
    header = "\n".join(hdr) + "\n\n===== raw process table =====\n"
    (log_dir / "process_enumeration.txt").write_text(
        header + (proc_dump or "<empty>"), encoding="utf-8", errors="replace",
    )

    not_running: list[str] = []
    summary_lines: list[str] = []
    for sa in agent_set.agents:
        agent = session.get(AgentORM, sa.agent_id)  # imported above for the header
        if agent is None:
            not_running.append(f"agent_id={sa.agent_id} (not found in DB)")
            continue
        try:
            presence = _with_recovery(
                f"agent={agent.name}",
                lambda ex: detect_agent(session, ex, server, agent),
            )
        except Exception as e:
            not_running.append(f"{agent.name} (probe error: {e})")
            (log_dir / f"agent_{agent.id}_{agent.name}.txt").write_text(
                f"PROBE ERROR (after recovery attempt): {e}\n",
                encoding="utf-8", errors="replace",
            )
            continue
        # Per-agent probe transcript — complete, self-explanatory: what we
        # matched the os_regex against, which detection rules matched, the
        # exact probe command(s) fired, and what each returned.
        (log_dir / f"agent_{agent.id}_{agent.name}.txt").write_text(
            f"agent={agent.name} (id={agent.id})\n"
            f"running={presence.running}\n"
            f"os_str (os_regex matched against)={presence.os_str_used!r}\n"
            f"matched_rule_ids={presence.matched_rule_ids}\n"
            f"running_rule_id={presence.rule_id}\n"
            f"evidence={presence.evidence}\n"
            f"probe_commands_fired={presence.probe_commands}\n"
            "\n===== detection trace (matched-against / rules / commands / output) =====\n"
            f"{presence.diagnostics}\n"
            "\n===== raw probe stdout (last probe) =====\n"
            f"{presence.raw_probe_output}\n",
            encoding="utf-8", errors="replace",
        )
        line = (
            f"  - {agent.name} (id={agent.id}): "
            f"{'RUNNING' if presence.running else 'NOT RUNNING'}"
            f" — {presence.evidence or '(no service matched)'}"
        )
        summary_lines.append(line)
        logger.info("verify_running %s", line.strip())
        if not presence.running:
            not_running.append(agent.name)

    (log_dir / "summary.txt").write_text(
        "\n".join(summary_lines) + "\n", encoding="utf-8", errors="replace",
    )

    if not_running:
        return (
            False,
            "post-install verification failed — agent(s) not running: "
            + ", ".join(not_running)
            + f". See {log_dir} for process_enumeration.txt + per-agent probes.",
        )
    return (True, None)


def _verify_stats_readiness(
    session, batch_id, server_id, agent_set_id,
    *, server, agent_set, executor_box,
) -> Tuple[bool, Optional[str]]:
    """Confirm each agent's stats-monitoring patterns match a live process.

    Mirrors how the report attributes per-process CPU/memory to an agent
    (services.agent_presence.check_stats_monitoring_ready). A zero-match means
    the snapshot would yield 0 stats for that agent forever, so we hard-fail
    here. Always writes the full readiness report (incl. raw process table)
    to disk for post-mortem.
    """
    from orchestrator.models.orm import AgentORM

    log_dir = (
        _LOG_ROOT / str(batch_id) / str(server_id) / str(agent_set_id)
        / "stats_readiness"
    )
    log_dir.mkdir(parents=True, exist_ok=True)

    agents = [
        a for a in (session.get(AgentORM, sa.agent_id) for sa in agent_set.agents)
        if a is not None
    ]
    try:
        result = check_stats_monitoring_ready(
            session, executor_box[0], server, agents,
        )
    except Exception as e:
        logger.warning("stats-readiness check raised: %s", e)
        (log_dir / "error.txt").write_text(
            f"stats-readiness check raised: {e}\n",
            encoding="utf-8", errors="replace",
        )
        return (False, f"stats-readiness check error: {e}")

    (log_dir / "stats_readiness.txt").write_text(
        result.report_text, encoding="utf-8", errors="replace",
    )
    for a in result.per_agent:
        logger.info(
            "stats_readiness %s (id=%d): %s — collection=%s (%d proc) "
            "attribution=%s (%d proc)",
            a.agent_name, a.agent_id, "OK" if a.ok else "NO CAPTURE",
            "OK" if a.collection_ok else "FAIL", len(a.collection_matched),
            "OK" if a.attribution_ok else "FAIL", len(a.attribution_matched),
        )

    if not result.ok:
        unmatched = [a.agent_name for a in result.per_agent if not a.ok]
        return (
            False,
            "stats-collection readiness failed — agent(s) with NO monitored "
            "process (would record 0 CPU/memory): " + ", ".join(unmatched)
            + f". See {log_dir}/stats_readiness.txt for the process table and "
            "the exact field to fix.",
        )
    return (True, None)


def _resolve_os_baseline(session, server_id: int, parent_test_id: int):
    """Per-server OS baseline = the snapshot the parent OS test used for
    this server (BaselineTestRunTargetORM.test_snapshot_id). Snapshot
    names differ per server, so a single shared name does not work."""
    from orchestrator.models.orm import BaselineTestRunTargetORM
    pt = (
        session.query(BaselineTestRunTargetORM)
        .filter(
            BaselineTestRunTargetORM.baseline_test_run_id == parent_test_id,
            BaselineTestRunTargetORM.target_id == server_id,
        )
        .first()
    )
    if pt is None or not pt.test_snapshot_id:
        return None
    snap = session.get(SnapshotORM, pt.test_snapshot_id)
    if snap is None or snap.server_id != server_id or snap.parent_id is not None:
        return None
    return snap


def _url_basename(url: str) -> str:
    return os.path.basename(urlparse(url).path) or "pkg"


def _log_dir(batch_id, server_id, agent_set_id, agent_id, step, attempt) -> Path:
    return (
        _LOG_ROOT / str(batch_id) / str(server_id) / str(agent_set_id)
        / str(agent_id) / step / f"attempt{attempt}"
    )


def _build_snapshot_name(batch_id: int, hostname: str, agent_set_name: str) -> str:
    name = f"batch{batch_id}-{hostname}-{agent_set_name}"
    return name[:_MAX_SNAPSHOT_NAME_LEN]


def _is_cancelled(session: Session, batch_id: int) -> bool:
    session.expire_all()
    b = session.get(TestBatchORM, batch_id)
    return b is not None and b.status == "cancelled"


def _mark_batch_failed(session: Session, batch_id: int, reason: str) -> None:
    b = session.get(TestBatchORM, batch_id)
    if b is None or b.status in {"completed", "failed", "cancelled"}:
        return
    b.status = "failed"
    b.failure_reason = reason
    b.completed_at = datetime.utcnow()
    session.commit()


def _row_fail(session: Session, row, reason: str) -> Tuple[bool, str]:
    row.status = "failed"
    row.failure_reason = reason
    row.completed_at = datetime.utcnow()
    session.commit()
    return (False, reason)


def _record_skipped(session: Session, ctx, step: str) -> None:
    batch_id, server_id, agent_set_id, agent_id, attempt = ctx
    now = datetime.utcnow()
    session.add(TestBatchAgentStepStatusORM(
        batch_id=batch_id, server_id=server_id, agent_set_id=agent_set_id,
        agent_id=agent_id, step=step, attempt=attempt, status="skipped",
        started_at=now, completed_at=now,
    ))
    session.commit()
