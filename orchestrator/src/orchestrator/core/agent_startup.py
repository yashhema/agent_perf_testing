"""Agent Startup — run an installer's Agent Startup steps on a target after a
snapshot revert, to start/enable the agent before the load test.

The test snapshot is disk-only (memory=False), so an agent whose service is not
set to auto-start comes back DEAD after revert, silently yielding 0 stats. The
installer's "Agent Startup" section (agent_startup = {"steps": [...]}) is run
here, on the target, before stats capture. Mirrors the SingleTime Setup
execution in test_batch_worker (_install_agent_once), reusing the same
per-agent parameter injection and step runner.
"""
import logging
import os
import re
from typing import Optional, Tuple

from orchestrator.core.agent_installer_runner import run_step_list, make_file_archive_url
from orchestrator.models.orm import AgentInstallerORM

logger = logging.getLogger(__name__)


def _pick_installer(session, agent_id: int, server):
    """Resolve the installer for an agent on a target by os_match_regex.
    Same logic as test_batch_worker._pick_installer."""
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


def _param_store():
    """File-backed per-agent parameter store (sibling of credentials JSON).
    Same path derivation as test_batch_worker._agent_param_store."""
    from orchestrator.config.agent_parameters import (
        AgentParameterStore, default_store_path,
    )
    config_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))))),
        "config", "orchestrator.yaml")
    cred_path = os.path.join(os.path.dirname(config_path), "credentials.json")
    return AgentParameterStore(default_store_path(cred_path))


def run_agent_startup(session, executor, server, agent_id: int, cred,
                      log_dir=None) -> Tuple[bool, Optional[str]]:
    """Run the agent's Agent Startup steps on the target. Returns (ok, reason).

    ok=True with no work done when the agent has no installer for this OS or no
    agent_startup steps defined (the caller's presence gate still verifies the
    agent is actually running). ok=False carries the failing step's reason.
    """
    installer = _pick_installer(session, agent_id, server)
    if installer is None:
        logger.info("Agent Startup: no installer matches %s for agent %s; skipping steps",
                    server.hostname, agent_id)
        return (True, None)
    cfg = installer.agent_startup or {}
    steps = cfg.get("steps") if isinstance(cfg, dict) else None
    if not steps:
        return (True, None)

    from orchestrator.config.agent_parameters import build_injection
    from orchestrator.services.agent_set_config import derive_directories_for_agent

    os_family = (server.os_family.value
                 if hasattr(server.os_family, "value") else server.os_family)
    env, param_types, redact = build_injection(_param_store(), agent_id)
    dirs = derive_directories_for_agent(session, server, agent_id)

    logger.info("Agent Startup: running %d step(s) on %s for agent %s",
                len(steps), server.hostname, agent_id)
    result = run_step_list(
        steps,
        executor=executor, os_family=os_family,
        env=env, param_types=param_types, redact_values=redact,
        log_dir=log_dir, timeout_sec=installer.command_timeout_sec or 120,
        target_credential=(cred.username, cred.password),
        target_host=server.ip_address,
        monitored_directories=dirs,
        file_archive_url=make_file_archive_url(),
    )
    if not result.success:
        return (False, result.failure_reason)
    return (True, None)
