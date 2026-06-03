"""Post-Test Report step (AGENT_SETUP_AND_LIVE_ACTION_DESIGN.md).

After the load test completes, each agent that defines a `post_run_step` on its
installer gets ONE orchestrator-side step run (command or pasted script). The
step is expected to print a JSON object on stdout — typically by querying the
agent's management API for what happened during the test (files scanned,
blocked, version, …). The captured JSON is stored on the per-cycle execution
result and rendered as a key/value table on the dashboard.

Design choice (matches live_action.py): this never raises into the core test
flow — resolution / step / JSON-parse failures are captured per agent in the
returned summary, so a broken report can't fail an otherwise-good run.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from orchestrator.config.agent_parameters import (
    AgentParameterStore, build_injection, default_store_path,
)
from orchestrator.core.agent_installer_runner import (
    run_step_list, validate_post_run_step, CommandValidationError,
)
from orchestrator.models.orm import AgentInstallerORM, AgentORM
from orchestrator.services.agent_set_config import derive_directories_for_agent

logger = logging.getLogger(__name__)


def _os_family(server) -> str:
    fam = server.os_family
    return fam.value if hasattr(fam, "value") else fam


def _os_candidates(server) -> List[str]:
    """Strings an installer's os_match_regex is matched against (mirrors
    live_action._os_candidates)."""
    fam = _os_family(server)
    vendor = (getattr(server, "os_vendor_family", None) or "").lower()
    major = str(getattr(server, "os_major_ver", "") or "")
    cands = [fam, vendor, f"{vendor}/{major}", f"{vendor} {fam}".strip()]
    return [c for c in cands if c]


def resolve_post_run_step(session, server, agent_id: Optional[int]) -> Optional[dict]:
    """Return the validated post_run_step (single step dict) for (agent, server
    OS), or None. Bad shapes are logged and treated as 'no step'."""
    if not agent_id:
        return None
    installers = (session.query(AgentInstallerORM)
                  .filter(AgentInstallerORM.agent_id == agent_id).all())
    cands = _os_candidates(server)
    for inst in installers:
        for s in cands:
            try:
                if re.search(inst.os_match_regex, s, re.IGNORECASE):
                    try:
                        return validate_post_run_step(inst.post_run_step)
                    except CommandValidationError as e:
                        logger.warning(
                            "installer #%d post_run_step invalid, skipping: %s",
                            inst.id, e)
                        return None
            except re.error:
                continue
    return None


def default_param_store() -> AgentParameterStore:
    """File-backed per-agent parameter store (sibling of credentials)."""
    import os
    config_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))))),
        "config", "orchestrator.yaml")
    cred_path = os.path.join(os.path.dirname(config_path), "credentials.json")
    return AgentParameterStore(default_store_path(cred_path))


def _run_one(session, server, agent_id: int, step: dict, *, credentials,
             store: AgentParameterStore, log_dir: Optional[Path],
             timeout_sec: int) -> Dict[str, Any]:
    """Run one post-run report step and return a result dict."""
    agent = session.get(AgentORM, agent_id)
    agent_name = agent.name if agent else f"agent#{agent_id}"
    out: Dict[str, Any] = {
        "server_id": server.id, "agent_id": agent_id, "agent_name": agent_name,
        "ok": False, "report": None, "error": None,
    }
    os_fam = _os_family(server)
    cred = credentials.get_server_credential(server.id, os_fam)
    if not cred:
        out["error"] = f"no credentials for server {server.hostname}"
        return out
    env, ptypes, redact = build_injection(store, agent_id)
    monitored_dirs = derive_directories_for_agent(session, server, agent_id)
    try:
        # where is forced to 'orchestrator' so executor is unused; target creds
        # + host + MONITORED_DIRS_JSON are injected so the script can reach the
        # box / find the watched dirs.
        result = run_step_list(
            [step], executor=None, os_family=os_fam,
            env=env, param_types=ptypes, redact_values=redact,
            log_dir=log_dir, timeout_sec=timeout_sec,
            target_credential=(cred.username, cred.password),
            target_host=server.ip_address,
            monitored_directories=monitored_dirs,
        )
    except Exception as e:  # noqa: BLE001 — never crash the test
        out["error"] = f"step run error: {e}"
        return out

    if not result.executions:
        out["error"] = "post_run_step produced no execution"
        return out
    ex = result.executions[-1]
    if not result.success:
        out["error"] = result.failure_reason or "step failed"
        return out
    raw = (ex.stdout or "").strip()
    if not raw:
        out["error"] = "post_run_step printed no stdout (expected a JSON object)"
        return out
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError) as e:
        out["error"] = f"stdout is not valid JSON: {e}"
        return out
    out["ok"] = True
    out["report"] = parsed
    return out


def run_post_run_reports(
    session, targets: List[Dict[str, Any]], *,
    credentials, store: Optional[AgentParameterStore] = None,
    timeout_sec: int = 600,
) -> List[Dict[str, Any]]:
    """Run the post-run report step for every (target server x agent) that has
    a post_run_step installer. `targets` = [{"server", "agent_id",
    "log_dir"(Path, optional)}]. Returns one result dict per step actually run
    (agents without a step are skipped). Never raises."""
    store = store or default_param_store()
    results: List[Dict[str, Any]] = []
    for t in targets:
        try:
            server = t["server"]
            agent_id = t.get("agent_id")
            step = resolve_post_run_step(session, server, agent_id)
            if not step:
                continue
            log_dir = t.get("log_dir")
            res = _run_one(session, server, agent_id, step,
                           credentials=credentials, store=store,
                           log_dir=log_dir, timeout_sec=timeout_sec)
            results.append(res)
            logger.info("post-run report for %s agent=%s: %s",
                        server.hostname, res["agent_name"],
                        "ok" if res["ok"] else f"ERROR {res['error']}")
        except Exception as e:  # noqa: BLE001
            logger.warning("post-run report failed to run: %s", e)
    return results
