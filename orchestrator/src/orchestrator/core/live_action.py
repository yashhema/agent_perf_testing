"""Live Action concurrent workers (AGENT_SETUP_AND_LIVE_ACTION_DESIGN.md §7).

Live Action runs *concurrently with the load test*. For each target that has
a resolvable installer with a `live_action` config, a background thread loops
the action's steps (`number_of_cycles` with `wait_time_sec` between cycles)
on a dedicated executor. The caller starts the workers when the load test
starts and `join()`s them before the test finishes — so the effective window
is max(load-test duration, live-action total) and all cycles always run.

Design choice: workers are RESILIENT — any failure inside a worker (connect,
step error, etc.) is captured in the per-target summary and never propagates
to crash the core test execution. Auto-failing the run on an `abort` step is
left to the caller via the returned summary (`any_abort_failure`).
"""
from __future__ import annotations

import logging
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from orchestrator.config.agent_parameters import (
    AgentParameterStore, build_injection, default_store_path,
)
from orchestrator.core.agent_installer_runner import (
    run_live_action, make_file_archive_url,
)
from orchestrator.infra.remote_executor import create_executor
from orchestrator.services.agent_set_config import derive_directories_for_agent
from orchestrator.models.orm import (
    AgentInstallerORM, SubgroupAgentORM, TestBatchChildRunORM,
)

logger = logging.getLogger(__name__)


def resolve_run_agent_ids(session, run_id: int, targets) -> List[int]:
    """Agents associated with a baseline run.

    A standalone baseline run has NO agents — agents only exist for
    grouped-test CHILD runs, via the child run's agent SET
    (TestBatchChildRunORM -> SubgroupAgentORM). We also fold in any
    per-target tested_agent_id. Mirrors default_charts._scoped_agent_ids.
    Returns [] for a plain baseline (so no Live Action runs there).
    """
    agent_ids: set = set()
    child_runs = (session.query(TestBatchChildRunORM)
                  .filter(TestBatchChildRunORM.baseline_test_run_id == run_id).all())
    if child_runs:
        set_ids = [c.agent_set_id for c in child_runs]
        links = (session.query(SubgroupAgentORM)
                 .filter(SubgroupAgentORM.subgroup_def_id.in_(set_ids)).all())
        agent_ids.update(link.agent_id for link in links)
    for t in targets or []:
        aid = getattr(t, "tested_agent_id", None)
        if aid:
            agent_ids.add(aid)
    return sorted(agent_ids)


def default_param_store() -> AgentParameterStore:
    """The file-backed per-agent parameter store (sibling of credentials)."""
    config_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))))),
        "config", "orchestrator.yaml")
    cred_path = os.path.join(os.path.dirname(config_path), "credentials.json")
    return AgentParameterStore(default_store_path(cred_path))


def _os_family(server) -> str:
    fam = server.os_family
    return fam.value if hasattr(fam, "value") else fam


def _os_candidates(server) -> List[str]:
    """Strings an installer's os_match_regex is matched against."""
    fam = _os_family(server)
    vendor = (getattr(server, "os_vendor_family", None) or "").lower()
    major = str(getattr(server, "os_major_ver", "") or "")
    cands = [fam, vendor, f"{vendor}/{major}", f"{vendor} {fam}".strip()]
    return [c for c in cands if c]


def resolve_live_action(session, server, agent_id: Optional[int]) -> Optional[dict]:
    """Return the live_action config for (agent, server OS), or None."""
    if not agent_id:
        return None
    installers = (session.query(AgentInstallerORM)
                  .filter(AgentInstallerORM.agent_id == agent_id).all())
    cands = _os_candidates(server)
    for inst in installers:
        for s in cands:
            try:
                if re.search(inst.os_match_regex, s, re.IGNORECASE):
                    la = inst.live_action
                    return la if isinstance(la, dict) and la.get("steps") else None
            except re.error:
                continue
    return None


@dataclass
class _Worker:
    hostname: str
    thread: threading.Thread
    holder: Dict[str, Any]


@dataclass
class LiveActionHandle:
    workers: List[_Worker] = field(default_factory=list)

    def join(self, timeout: Optional[float] = None) -> None:
        for w in self.workers:
            w.thread.join(timeout=timeout)

    @property
    def any_abort_failure(self) -> bool:
        return any(h.get("abort_failure") for h in (w.holder for w in self.workers))

    def summary_lines(self) -> List[str]:
        out: List[str] = []
        for w in self.workers:
            h = w.holder
            if h.get("error"):
                out.append(f"{w.hostname}: ERROR {h['error']}")
            else:
                cycles = h.get("cycles", 0)
                ok = h.get("ok")
                out.append(f"{w.hostname}: {cycles} cycle(s), "
                           f"{'ok' if ok else 'had failures'}")
        return out


def _run_worker(server, os_fam: str, cred, orchestrator_url: Optional[str],
                la_cfg: dict, env, param_types, redact, log_dir: Optional[Path],
                holder: Dict[str, Any],
                monitored_directories: Optional[List[str]] = None) -> None:
    executor = None
    try:
        executor = create_executor(
            os_family=os_fam, host=server.ip_address,
            username=cred.username, password=cred.password,
            orchestrator_url=orchestrator_url,
        )
        results = run_live_action(
            la_cfg, executor=executor, os_family=os_fam,
            env=env, param_types=param_types, redact_values=redact,
            log_dir=log_dir,
            target_credential=(cred.username, cred.password),
            target_host=server.ip_address,
            monitored_directories=monitored_directories,
            file_archive_url=make_file_archive_url(orchestrator_url),
        )
        holder["cycles"] = len(results)
        holder["ok"] = all(r.success for r in results)
        holder["abort_failure"] = any(
            (not r.success and any(e.on_failure == "abort" and not e.success
                                   for e in r.executions))
            for r in results
        )
    except Exception as e:  # noqa: BLE001 — never crash the test
        logger.warning("live action worker failed on %s: %s", server.hostname, e)
        holder["error"] = str(e)
        holder["ok"] = False
    finally:
        if executor is not None:
            try:
                executor.close()
            except Exception:  # noqa: BLE001
                pass


def start_live_action_workers(
    session, targets: List[Dict[str, Any]], *,
    credentials, orchestrator_url: Optional[str] = None,
    store: Optional[AgentParameterStore] = None,
) -> LiveActionHandle:
    """Start a Live Action worker thread per target that has a live_action
    config. `targets` = [{"server", "agent_id", "results_dir"(Path)}].

    Never raises — resolution/start failures are logged and skipped.
    """
    handle = LiveActionHandle()
    store = store or default_param_store()
    for t in targets:
        try:
            server = t["server"]
            agent_id = t.get("agent_id")
            la_cfg = resolve_live_action(session, server, agent_id)
            if not la_cfg:
                continue
            os_fam = _os_family(server)
            cred = credentials.get_server_credential(server.id, os_fam)
            env, ptypes, redact = build_injection(store, agent_id)
            # The agent's watched directories (OS-matched) — injected into every
            # Live Action step as MONITORED_DIRS_JSON (same dirs the emulator
            # writes file workload into).
            monitored_dirs = derive_directories_for_agent(session, server, agent_id)
            results_dir = t.get("results_dir")
            log_dir = ((Path(results_dir) / "live_action" / f"agent_{agent_id}")
                       if results_dir else None)
            holder: Dict[str, Any] = {}
            thread = threading.Thread(
                target=_run_worker,
                args=(server, os_fam, cred, orchestrator_url, la_cfg,
                      env, ptypes, redact, log_dir, holder, monitored_dirs),
                daemon=True,
                name=f"live-action-{server.hostname}",
            )
            handle.workers.append(_Worker(server.hostname, thread, holder))
            thread.start()
            logger.info("started live action worker for %s (%d cycle(s))",
                        server.hostname, int(la_cfg.get("number_of_cycles", 1)))
        except Exception as e:  # noqa: BLE001
            logger.warning("could not start live action worker: %s", e)
    return handle
