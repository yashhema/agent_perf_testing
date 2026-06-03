"""Derive emulator config from a test's agent_sets.

Centralised walk: TestBatch.agent_set_ids -> SubgroupAgent -> Agent ->
AgentDetectionRule (filtered by server OS). Returns the pair of
emulator config values that travel together:

  - service_monitor_patterns: list[str] of regex patterns the emulator
    uses to filter psutil processes for CPU/mem stats.
  - monitored_directories:    list[str] of directory paths the emulator
    passes as output_folders (file-write workload lands here).

Both come from the SAME AgentDetectionRule rows so they can never drift.
"""

from __future__ import annotations

import logging
import re
from typing import List, Optional, Tuple

from sqlalchemy.orm import Session

from orchestrator.models.orm import (
    AgentDetectionRuleORM, ServerORM, SubgroupAgentORM,
)

logger = logging.getLogger(__name__)


def _server_os_string(server: ServerORM) -> str:
    """Match shape of AgentDetectionRuleORM.os_regex. Same format as
    api.baseline_test_runs._verify_agents_on_server and
    verify_monitor_patterns.py."""
    fam = server.os_family.value if server.os_family else ""
    vendor = server.os_vendor_family or ""
    return f"{vendor} {fam}".strip().lower()


def _dedupe_preserve_order(seq: List[str]) -> List[str]:
    return list(dict.fromkeys(x for x in seq if x))


def derive_from_agent_sets(
    session: Session,
    server: ServerORM,
    agent_set_ids: List[int],
) -> Tuple[List[str], List[str]]:
    """Walk agent_sets -> agents -> matching detection rules. Return
    (patterns, directories). Empty lists if no match or no agent_sets."""
    if not agent_set_ids:
        return [], []

    os_str = _server_os_string(server)
    logger.debug(
        "derive_from_agent_sets: matching os_regex against %r "
        "(agent_set_ids=%s)", os_str, agent_set_ids,
    )

    agent_id_rows = (
        session.query(SubgroupAgentORM.agent_id)
        .filter(SubgroupAgentORM.subgroup_def_id.in_(agent_set_ids))
        .distinct()
        .all()
    )
    agent_ids = [row[0] for row in agent_id_rows]
    if not agent_ids:
        return [], []

    rules = (
        session.query(AgentDetectionRuleORM)
        .filter(AgentDetectionRuleORM.agent_id.in_(agent_ids))
        .all()
    )

    patterns: List[str] = []
    directories: List[str] = []
    for rule in rules:
        try:
            if not re.search(rule.os_regex, os_str, re.IGNORECASE):
                continue
        except re.error as e:
            logger.warning(
                "agent_set derivation: rule #%d has invalid os_regex %r: %s",
                rule.id, rule.os_regex, e,
            )
            continue
        if rule.service_regex:
            patterns.append(rule.service_regex)
        if rule.monitored_directories:
            directories.extend(rule.monitored_directories)

    return _dedupe_preserve_order(patterns), _dedupe_preserve_order(directories)


def derive_directories_for_agent(
    session: Session,
    server: ServerORM,
    agent_id: Optional[int],
) -> List[str]:
    """Monitored directories for a SINGLE agent, OS-matched against `server`.

    Same walk as derive_from_agent_sets but keyed on one agent_id instead of
    agent_sets — used by the SingleTime/Live Action step injection so a setup
    or live-action script knows which directories the agent watches (the same
    paths the emulator writes its file workload into). Returns [] when the
    agent has no OS-matching rule or no monitored_directories (non-file agent).
    """
    if not agent_id:
        return []
    os_str = _server_os_string(server)
    rules = (
        session.query(AgentDetectionRuleORM)
        .filter(AgentDetectionRuleORM.agent_id == agent_id)
        .all()
    )
    directories: List[str] = []
    for rule in rules:
        try:
            if not re.search(rule.os_regex, os_str, re.IGNORECASE):
                continue
        except re.error as e:
            logger.warning(
                "derive_directories_for_agent: rule #%d invalid os_regex %r: %s",
                rule.id, rule.os_regex, e,
            )
            continue
        if rule.monitored_directories:
            directories.extend(rule.monitored_directories)
    return _dedupe_preserve_order(directories)


def _parse_csv(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [p.strip() for p in value.split(",") if p.strip()]


def resolve_target_config(
    session: Session,
    server: ServerORM,
    agent_set_ids: Optional[List[int]],
    *,
    request_patterns: Optional[List[str]] = None,
    request_folders: Optional[object] = None,
) -> Tuple[List[str], Optional[str]]:
    """Final (patterns, output_folders_csv) for a target.

    Hierarchy (top wins; falls through if None):
      1. request_* — explicit per-entry override from test create payload
         or Phase B inheritance. Used as-is. request_folders accepts list
         or comma-separated string.
      2. UNION of:
            - derived from agent_sets (via AgentDetectionRule.*)
            - server-level columns (ServerORM.service_monitor_patterns,
              ServerORM.output_folders)  [legacy / admin additions]

    Returns:
        patterns: list[str] (may be empty)
        output_folders: str or None. Comma-separated (matches ORM String
          column format). None if no directories.
    """
    # --- Explicit request override wins outright ---
    if request_patterns is not None:
        final_patterns = list(request_patterns)
    else:
        derived_p, _ = derive_from_agent_sets(session, server, agent_set_ids or [])
        server_p = list(server.service_monitor_patterns or [])
        final_patterns = _dedupe_preserve_order([*derived_p, *server_p])

    if request_folders is not None:
        if isinstance(request_folders, list):
            final_dirs = [str(x).strip() for x in request_folders if str(x).strip()]
        else:
            final_dirs = _parse_csv(str(request_folders))
    else:
        _, derived_d = derive_from_agent_sets(session, server, agent_set_ids or [])
        server_d = _parse_csv(server.output_folders)
        final_dirs = _dedupe_preserve_order([*derived_d, *server_d])

    output_folders_csv = ",".join(final_dirs) if final_dirs else None
    return final_patterns, output_folders_csv
