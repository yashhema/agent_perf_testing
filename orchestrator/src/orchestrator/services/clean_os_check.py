"""Clean-OS verification for baseline snapshots.

Purpose
-------
Before an OS baseline snapshot is taken, we want to be sure no agent is
present on the target. A dirty OS baseline propagates into every later
grouped test.

This module combines two independent signals for each known agent:

  1. Per-OS service detection rules (``agent_detection_rules`` table,
     keyed by ``agent_id``): runs the agent-specific ``service_regex``
     via the existing SSH/WinRM executor.

  2. The matching installer's ``status_command`` (from
     ``agent_installers``, unique per (``agent_id``, ``os_match_regex``)):
     an exit-code-0 response means the agent is live.

An agent is considered ``detected`` if EITHER signal fires -- false
positives are preferred over false negatives because this gates snapshot
creation.

Uninstall lookup reuses ``agent_installers.uninstall_command`` so no new
table is introduced. If no installer or no ``uninstall_command`` exists
for a detected agent, the UI reports "clean manually" rather than
offering an automated uninstall button.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from orchestrator.models.orm import (
    AgentDetectionRuleORM,
    AgentInstallerORM,
    AgentORM,
    ServerORM,
)

logger = logging.getLogger(__name__)


def _installer_os_str(server: ServerORM) -> str:
    """Format: '{vendor_family}/{major_ver}'. Must match the string used
    by test_batch_worker._pick_installer / test_batch_precheck so this
    service picks the same installer the Phase A worker would."""
    vendor = (server.os_vendor_family or "").strip()
    major = (server.os_major_ver or "").strip()
    return f"{vendor}/{major}"


def _detection_os_str(server: ServerORM) -> str:
    """Format: '{vendor_family} {os_family}', lower-cased. Must match
    the string used by api.baseline_test_runs._verify_agents_on_server
    so detection rules resolve identically."""
    os_family = server.os_family.value if server.os_family else ""
    os_vendor = server.os_vendor_family or ""
    return f"{os_vendor} {os_family}".strip().lower()


def _find_installer(
    session: Session, agent_id: int, server: ServerORM,
) -> Optional[AgentInstallerORM]:
    """Resolve matching agent_installers row. The server is passed in
    (not a pre-formatted string) so we always build the right OS string
    here instead of relying on callers to pick the correct format."""
    os_str = _installer_os_str(server)
    rows = (
        session.query(AgentInstallerORM)
        .filter(AgentInstallerORM.agent_id == agent_id)
        .all()
    )
    matches = []
    for inst in rows:
        try:
            if re.search(inst.os_match_regex, os_str):
                matches.append(inst)
        except re.error:
            continue
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        logger.warning(
            "multiple installers match agent_id=%s os=%s: %s",
            agent_id, os_str, [m.id for m in matches],
        )
    return None


def _build_executor(server: ServerORM):
    """Create an SSH/WinRM executor for the server using credentials
    from the global CredentialsStore. Late-imports keep this module
    importable from migration scripts."""
    from orchestrator import app as _app
    from orchestrator.infra.remote_executor import create_executor

    cred = _app.credentials.get_server_credential(
        server.id, server.os_family.value if server.os_family else "linux",
    )
    return create_executor(
        os_family=server.os_family.value if server.os_family else "linux",
        host=server.ip_address,
        username=cred.username,
        password=cred.password,
    )


def _check_service_regex(executor, rule: AgentDetectionRuleORM) -> bool:
    """Return True if the agent's service appears present."""
    if rule.cmd_type == "bash":
        cmd = (
            f"systemctl list-units --type=service --all --no-pager "
            f"2>/dev/null | grep -iE '{rule.service_regex}' || true"
        )
    else:
        cmd = (
            "Get-Service | Where-Object {{ $_.Name -match "
            f"'{rule.service_regex}' }} | Format-Table -AutoSize"
        )
    try:
        res = executor.execute(cmd, timeout_sec=30)
        return bool((res.stdout or "").strip())
    except Exception as e:
        logger.warning("service_regex check failed: %s", e)
        return False


def _check_status_command(executor, installer: AgentInstallerORM) -> bool:
    """Return True if installer.status_command exits 0 (agent present)."""
    try:
        res = executor.execute(installer.status_command, timeout_sec=60)
        return res.exit_code == 0
    except Exception as e:
        logger.warning("status_command check failed: %s", e)
        return False


def check_os_clean(
    session: Session,
    server: ServerORM,
    *,
    close_executor: bool = True,
    _executor: Any = None,
) -> Dict[str, Any]:
    """Run both detection signals for every known agent. Return a dict
    matching ``CleanOsResult`` in api.schemas.

    ``_executor`` is an internal parameter used by run_agent_uninstall
    to avoid paying the executor-create cost twice.
    """
    det_str = _detection_os_str(server)   # for agent_detection_rules.os_regex
    detected: List[Dict[str, Any]] = []

    agents = session.query(AgentORM).all()
    if not agents:
        return {
            "clean": True,
            "checked_at": datetime.utcnow(),
            "detected": [],
        }

    executor = _executor if _executor is not None else _build_executor(server)
    try:
        for agent in agents:
            via: List[str] = []
            evidence_parts: List[str] = []

            rules = (
                session.query(AgentDetectionRuleORM)
                .filter(AgentDetectionRuleORM.agent_id == agent.id)
                .all()
            )
            matched_rules = []
            for rule in rules:
                try:
                    if re.search(rule.os_regex, det_str, re.IGNORECASE):
                        matched_rules.append(rule)
                except re.error:
                    continue
            for rule in matched_rules:
                if _check_service_regex(executor, rule):
                    via.append("service_regex")
                    evidence_parts.append(
                        f"service_regex={rule.service_regex!r} matched"
                    )
                    break

            installer = _find_installer(session, agent.id, server)
            if installer is not None:
                if _check_status_command(executor, installer):
                    via.append("status_command")
                    evidence_parts.append(
                        f"installer #{installer.id} status_command exited 0"
                    )

            if via:
                detected.append({
                    "agent_id": agent.id,
                    "name": agent.name,
                    "via": via,
                    "evidence": "; ".join(evidence_parts) or None,
                    "installer_id": installer.id if installer else None,
                    "has_uninstaller": bool(
                        installer and installer.uninstall_command
                    ),
                })
    finally:
        if close_executor and _executor is None:
            try:
                executor.close()
            except Exception:
                pass

    return {
        "clean": not detected,
        "checked_at": datetime.utcnow(),
        "detected": detected,
    }


def run_agent_uninstall(
    session: Session, server: ServerORM, agent_id: int,
) -> Dict[str, Any]:
    """Run the matching installer's uninstall_command then re-check.

    Returns a dict matching ``AgentCleanupResult``:
        {
          agent_id,
          uninstall_success: bool,
          message: str,
          recheck: <check_os_clean() result>,
        }
    """
    from orchestrator.core.agent_installer_runner import (
        DEFAULT_TIMEOUT_SEC, run_command_list,
    )

    agent = session.get(AgentORM, agent_id)
    if agent is None:
        raise ValueError(f"agent_id={agent_id} not found")

    installer = _find_installer(session, agent_id, server)
    if installer is None:
        return {
            "agent_id": agent_id,
            "uninstall_success": False,
            "message": (
                f"No agent_installers row matches (agent='{agent.name}', "
                f"OS='{_installer_os_str(server)}'). Clean manually and "
                f"retake the snapshot."
            ),
            "recheck": check_os_clean(session, server),
        }
    if not installer.uninstall_command:
        return {
            "agent_id": agent_id,
            "uninstall_success": False,
            "message": (
                f"Installer #{installer.id} has no uninstall_command. "
                f"Clean manually and retake the snapshot."
            ),
            "recheck": check_os_clean(session, server),
        }

    executor = _build_executor(server)
    executor_box = [executor]

    def _reboot_handler(wait_sec):
        """Uninstall-path reboot handler — same pattern as admin._attempt_uninstall_agents.
        Sleeps grace, waits for SSH (port 22) or WinRM (port 5985) back,
        rebuilds executor, returns it for subsequent steps."""
        from orchestrator.core.baseline_execution import (
            POST_POWER_GRACE_SEC, wait_for_ssh,
        )
        import time as _time
        try:
            executor_box[0].close()
        except Exception:
            pass
        os_fam = server.os_family.value if server.os_family else "linux"
        _time.sleep(POST_POWER_GRACE_SEC)
        wait_for_ssh(server.ip_address, os_family=os_fam, timeout_sec=wait_sec)
        executor_box[0] = _build_executor(server)
        return executor_box[0]

    try:
        timeout = installer.command_timeout_sec or DEFAULT_TIMEOUT_SEC
        result = run_command_list(
            installer.uninstall_command,
            executor=executor_box[0],
            placeholders={},
            log_dir=None,
            timeout_sec=timeout,
            reboot_handler=_reboot_handler,
        )
        message = (
            f"Uninstall succeeded ({len(result.executions)} step(s))"
            if result.success else
            f"Uninstall FAILED at step {result.failed_index}: "
            f"{result.failure_reason}"
        )
        recheck = check_os_clean(
            session, server, close_executor=False, _executor=executor_box[0],
        )
        return {
            "agent_id": agent_id,
            "uninstall_success": result.success,
            "message": message,
            "recheck": recheck,
        }
    finally:
        try:
            executor_box[0].close()
        except Exception:
            pass
