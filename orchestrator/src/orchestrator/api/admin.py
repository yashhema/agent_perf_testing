"""Admin CRUD API routers for all configuration entities.

All endpoints require admin role. Standard pattern:
  POST   /api/admin/{entity}       — create
  GET    /api/admin/{entity}       — list all
  GET    /api/admin/{entity}/{id}  — get by id
  PUT    /api/admin/{entity}/{id}  — update
  DELETE /api/admin/{entity}/{id}  — delete
"""

import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from orchestrator.api.schemas import (
    AgentCreate, AgentResponse, AgentUpdate,
    AnalysisRuleCreate, AnalysisRuleResponse, AnalysisRuleUpdate,
    ApplyPresetRequest,
    BaselineCreate, BaselineResponse, BaselineUpdate,
    CreateSnapshotRequest,
    DBSchemaConfigCreate, DBSchemaConfigResponse, DBSchemaConfigUpdate,
    HardwareProfileCreate, HardwareProfileResponse, HardwareProfileUpdate,
    LabCreate, LabResponse, LabUpdate,
    LoadProfileCreate, LoadProfileResponse, LoadProfileUpdate,
    PackageGroupCreate, PackageGroupMemberCreate,
    PackageGroupMemberResponse, PackageGroupMemberUpdate,
    PackageGroupResponse, PackageGroupUpdate,
    RulePresetResponse, RuleTemplateResponse,
    ScenarioCreate, ScenarioResponse, ScenarioUpdate,
    ServerCreate, ServerResponse, ServerUpdate,
    AgentDetectionRuleCreate, AgentDetectionRuleResponse, AgentDetectionRuleUpdate,
    SubgroupDefinitionCreate, SubgroupDefinitionResponse, SubgroupDefinitionUpdate,
    TestDraftCreate, TestDraftResponse, TestDraftUpdate,
    UserCreate, UserResponse, UserUpdate,
    AgentInstallerCreate, AgentInstallerUpdate, AgentInstallerResponse,
    AgentInstallerActivateVersion,
    AgentParametersWrite,
    TestBatchSubmitRequest, TestBatchResponse,
    TestBatchSnapshotStatusResponse, TestBatchChildRunResponse,
    TestBatchDetailResponse, TestBatchLogEntry,
    TestBatchAgentStepResponse,
)
from orchestrator.models.database import SessionLocal, get_session
from orchestrator.models.orm import (
    AgentORM, AnalysisRuleORM,
    BaselineORM, DBSchemaConfigORM, HardwareProfileORM, LabORM,
    LoadProfileORM, PackageGroupMemberORM, PackageGroupORM,
    AgentDetectionRuleORM,
    ScenarioAgentORM, ScenarioORM, ServerORM,
    SnapshotBaselineORM, SnapshotGroupORM, SnapshotORM,
    SubgroupAgentORM, SubgroupDefinitionORM, TestDraftORM, UserORM,
    AgentInstallerORM, TestBatchORM,
    TestBatchServerSnapshotStatusORM, TestBatchChildRunORM,
    TestBatchAgentStepStatusORM,
)
from orchestrator.models.enums import ServerRole
from orchestrator.services.test_batch_precheck import run_precheck
from orchestrator.services.test_batch_phase_b import run_phase_b
from orchestrator.core.test_batch_phase_c import run_phase_c
from orchestrator.core.test_batch_worker import run_phase_a

logger = logging.getLogger(__name__)

# In-memory status tracking for prepare-snapshot operations
_prepare_status: Dict[int, Dict[str, Any]] = {}
from orchestrator.services.auth import (
    hash_password,
    require_admin_or_user_scope,
)
from orchestrator.services.rule_engine import apply_preset
from orchestrator.services.rule_templates import RULE_PRESETS, RULE_TEMPLATES

# Admin-only by default; the non-admin "user" role is allowed a narrow slice
# (create/execute tests + update installer version) via the scoped dependency.
router = APIRouter(
    prefix="/api/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin_or_user_scope)],
)


# ---------------------------------------------------------------------------
# Helper: apply partial update from Pydantic model to ORM instance
# ---------------------------------------------------------------------------
def _apply_update(orm_obj, update_schema):
    """Set non-None fields from update_schema onto orm_obj."""
    for field_name, value in update_schema.model_dump(exclude_unset=True).items():
        setattr(orm_obj, field_name, value)


# ---------------------------------------------------------------------------
# Lab CRUD
# ---------------------------------------------------------------------------

@router.post("/labs", response_model=LabResponse, status_code=status.HTTP_201_CREATED)
def create_lab(data: LabCreate, session: Session = Depends(get_session)):
    lab = LabORM(**data.model_dump())
    session.add(lab)
    session.commit()
    session.refresh(lab)
    return lab


@router.get("/labs", response_model=List[LabResponse])
def list_labs(session: Session = Depends(get_session)):
    return session.query(LabORM).all()


@router.get("/labs/{lab_id}", response_model=LabResponse)
def get_lab(lab_id: int, session: Session = Depends(get_session)):
    lab = session.get(LabORM, lab_id)
    if not lab:
        raise HTTPException(status_code=404, detail="Lab not found")
    return lab


@router.put("/labs/{lab_id}", response_model=LabResponse)
def update_lab(lab_id: int, data: LabUpdate, session: Session = Depends(get_session)):
    lab = session.get(LabORM, lab_id)
    if not lab:
        raise HTTPException(status_code=404, detail="Lab not found")
    _apply_update(lab, data)
    session.commit()
    session.refresh(lab)
    return lab


@router.delete("/labs/{lab_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_lab(lab_id: int, session: Session = Depends(get_session)):
    lab = session.get(LabORM, lab_id)
    if not lab:
        raise HTTPException(status_code=404, detail="Lab not found")
    session.delete(lab)
    session.commit()


# ---------------------------------------------------------------------------
# HardwareProfile CRUD
# ---------------------------------------------------------------------------

@router.post("/hardware-profiles", response_model=HardwareProfileResponse, status_code=status.HTTP_201_CREATED)
def create_hardware_profile(data: HardwareProfileCreate, session: Session = Depends(get_session)):
    obj = HardwareProfileORM(**data.model_dump())
    session.add(obj)
    session.commit()
    session.refresh(obj)
    return obj


@router.get("/hardware-profiles", response_model=List[HardwareProfileResponse])
def list_hardware_profiles(session: Session = Depends(get_session)):
    return session.query(HardwareProfileORM).all()


@router.get("/hardware-profiles/{profile_id}", response_model=HardwareProfileResponse)
def get_hardware_profile(profile_id: int, session: Session = Depends(get_session)):
    obj = session.get(HardwareProfileORM, profile_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Hardware profile not found")
    return obj


@router.put("/hardware-profiles/{profile_id}", response_model=HardwareProfileResponse)
def update_hardware_profile(profile_id: int, data: HardwareProfileUpdate, session: Session = Depends(get_session)):
    obj = session.get(HardwareProfileORM, profile_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Hardware profile not found")
    _apply_update(obj, data)
    session.commit()
    session.refresh(obj)
    return obj


@router.delete("/hardware-profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_hardware_profile(profile_id: int, session: Session = Depends(get_session)):
    obj = session.get(HardwareProfileORM, profile_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Hardware profile not found")
    session.delete(obj)
    session.commit()


# ---------------------------------------------------------------------------
# Server CRUD
# ---------------------------------------------------------------------------

@router.post("/servers", response_model=ServerResponse, status_code=status.HTTP_201_CREATED)
def create_server(data: ServerCreate, session: Session = Depends(get_session)):
    obj = ServerORM(**data.model_dump())
    session.add(obj)
    session.commit()
    session.refresh(obj)
    return obj


@router.get("/servers", response_model=List[ServerResponse])
def list_servers(
    lab_id: int = None,
    role: Optional[ServerRole] = None,
    session: Session = Depends(get_session),
):
    q = session.query(ServerORM)
    if lab_id is not None:
        q = q.filter(ServerORM.lab_id == lab_id)
    if role is not None:
        q = q.filter(ServerORM.role == role)
    servers = q.all()
    return [_enrich_server_response(s, session) for s in servers]


@router.get("/servers/{server_id}", response_model=ServerResponse)
def get_server(server_id: int, session: Session = Depends(get_session)):
    obj = session.get(ServerORM, server_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Server not found")
    return _enrich_server_response(obj, session)


def _enrich_server_response(server: ServerORM, session: Session) -> ServerResponse:
    """Add computed fields (subgroup_count, is_ready) to server response."""
    # Count subgroups across all groups for this server
    sg_count = session.query(SnapshotGroupORM).join(
        SnapshotBaselineORM, SnapshotGroupORM.baseline_id == SnapshotBaselineORM.id,
    ).filter(
        SnapshotBaselineORM.server_id == server.id,
    ).count()

    resp = ServerResponse.model_validate(server)
    resp.subgroup_count = sg_count
    # Server is ready for testing when it has root snapshot + at least 1 subgroup
    resp.is_ready = bool(server.root_snapshot_id and sg_count > 0)
    return resp


@router.put("/servers/{server_id}", response_model=ServerResponse)
def update_server(server_id: int, data: ServerUpdate, session: Session = Depends(get_session)):
    obj = session.get(ServerORM, server_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Server not found")
    # Validate root_snapshot_id: only for target servers, snapshot must belong to this server
    if data.root_snapshot_id is not None:
        effective_role = data.role or obj.role
        if effective_role != ServerRole.target:
            raise HTTPException(status_code=400, detail="root_snapshot_id only applies to target servers")
        snap = session.get(SnapshotORM, data.root_snapshot_id)
        if not snap or snap.server_id != server_id:
            raise HTTPException(status_code=400, detail="Snapshot not found for this server")
    _apply_update(obj, data)
    session.commit()
    session.refresh(obj)
    return obj


@router.delete("/servers/{server_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_server(server_id: int, session: Session = Depends(get_session)):
    obj = session.get(ServerORM, server_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Server not found")
    session.delete(obj)
    session.commit()


# ---------------------------------------------------------------------------
# Server Infra Ref Lookup — populate server_infra_ref from hypervisor
# ---------------------------------------------------------------------------

class LookupInfraRefRequest(BaseModel):
    lab_id: int
    infra_type: str  # "vsphere_vm", "proxmox_vm", "vultr_instance"
    hostname: str


@router.post("/servers/lookup-infra-ref")
def lookup_infra_ref(data: LookupInfraRefRequest, session: Session = Depends(get_session)):
    """Look up a VM on the hypervisor by hostname and return its server_infra_ref.

    For vSphere, matches on vm.name / config.name / guest.hostName with exact
    or short-name tier (never substring — would be unsafe for an identity lookup).
    Returns 404 if no match, 409 if multiple match.
    """
    import os
    from orchestrator.config.credentials import CredentialsStore
    from orchestrator.infra.hypervisor import create_hypervisor_provider

    lab = session.get(LabORM, data.lab_id)
    if not lab:
        raise HTTPException(status_code=404, detail="Lab not found")

    config_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))))),
        "config", "orchestrator.yaml")
    cred_path = os.path.join(os.path.dirname(config_path), "credentials.json")
    credentials = CredentialsStore(cred_path)
    hyp_cred = credentials.get_hypervisor_credential(lab.hypervisor_type.value)
    provider = create_hypervisor_provider(
        hypervisor_type=lab.hypervisor_type.value,
        url=lab.hypervisor_manager_url,
        port=lab.hypervisor_manager_port,
        credential=hyp_cred,
    )

    if lab.hypervisor_type.value == "vsphere":
        from pyVmomi import vim
        content = provider._content
        container = content.viewManager.CreateContainerView(
            content.rootFolder, [vim.VirtualMachine], True
        )
        w = data.hostname.lower()
        w_short = w.split(".", 1)[0]
        hits = []
        try:
            for vm in container.view:
                candidates = [("name", vm.name or "")]
                if vm.config and vm.config.name:
                    candidates.append(("config.name", vm.config.name))
                if vm.guest and vm.guest.hostName:
                    candidates.append(("guest.hostName", vm.guest.hostName))
                for field, val in candidates:
                    v_lower = val.lower()
                    if not v_lower:
                        continue
                    v_short = v_lower.split(".", 1)[0]
                    if v_lower == w or v_short == w or v_short == w_short:
                        hits.append((vm, field))
                        break
        finally:
            container.Destroy()

        if not hits:
            raise HTTPException(
                status_code=404,
                detail=f"No VM found matching '{data.hostname}' in lab {lab.name}")
        if len(hits) > 1:
            detail = [{"vm_name": vm.name, "matched_via": field} for vm, field in hits]
            raise HTTPException(
                status_code=409,
                detail={"message": "Multiple VMs match — disambiguate",
                        "matches": detail})
        vm, matched_via = hits[0]
        return {
            "server_infra_ref": {"datacenter": "", "vm_name": vm.name},
            "matched_via": matched_via,
            "vm_power_state": str(vm.runtime.powerState),
        }

    # Proxmox / Vultr: basic name match via list_snapshots-like APIs is not
    # exposed; return 501 so UI can tell the user to fill manually for now.
    raise HTTPException(
        status_code=501,
        detail=f"Auto-populate not implemented for hypervisor '{lab.hypervisor_type.value}'. "
               f"Please enter server_infra_ref manually.")


# ---------------------------------------------------------------------------
# Server Prepare & Snapshot — full prep flow with optional cleanup
# ---------------------------------------------------------------------------

class PrepareSnapshotRequest(BaseModel):
    delete_all_snapshots: bool = False
    take_snapshot: bool = True


@router.post("/servers/{server_id}/prepare-snapshot")
def prepare_and_snapshot(
    server_id: int,
    data: PrepareSnapshotRequest,
    session: Session = Depends(get_session),
):
    """Start background prepare-and-snapshot flow for a server.

    Steps: (optionally delete snapshots) → detect OS → fix sudo → firewall →
    java 17 → /data disk → take snapshot → create group.
    """
    server = session.get(ServerORM, server_id)
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")

    # Check not already running
    current = _prepare_status.get(server_id, {})
    if current.get("state") == "preparing":
        raise HTTPException(status_code=409, detail="Prepare already in progress for this server")

    _prepare_status[server_id] = {
        "state": "preparing", "step": "0/8", "step_name": "Starting...", "error": None,
    }

    thread = threading.Thread(
        target=_prepare_snapshot_bg,
        args=(server_id, data.delete_all_snapshots, data.take_snapshot),
        daemon=True,
    )
    thread.start()

    return {"status": "started", "server_id": server_id}


def _revert_to_os_bg(server_id: int):
    """Background thread: revert this server to its OS root snapshot
    (parent_id IS NULL), wait for ready, then run the canonical
    post_revert_wait_for_ssh ladder so VM is verified reachable
    after the revert. Status is published via the same _prepare_status
    dict the prepare flow uses, so the UI polling code can be reused.
    """
    TOTAL = 5
    session = SessionLocal()
    try:
        from orchestrator.config.credentials import CredentialsStore
        from orchestrator.core.baseline_execution import post_revert_wait_for_ssh
        from orchestrator.infra.hypervisor import create_hypervisor_provider
        from orchestrator.infra.remote_executor import create_executor
        from orchestrator.services.agent_presence import detect_all_agents
        import os as _os

        server = session.get(ServerORM, server_id)
        if not server:
            raise RuntimeError(f"Server {server_id} not found")
        lab = session.get(LabORM, server.lab_id)

        # Resolve OS root snapshot (parent_id IS NULL, scoped to this server)
        _update_status(server_id, f"1/{TOTAL}", "Resolving OS baseline snapshot...")
        rows = (
            session.query(SnapshotORM)
            .filter(
                SnapshotORM.server_id == server.id,
                SnapshotORM.parent_id.is_(None),
            )
            .all()
        )
        if not rows:
            raise RuntimeError(
                f"No OS baseline snapshot (parent_id IS NULL) for server "
                f"'{server.hostname}'. Run Prepare with 'Take Snapshot' first."
            )
        if len(rows) > 1:
            raise RuntimeError(
                f"Server '{server.hostname}' has {len(rows)} root snapshots "
                f"(ids={[r.id for r in rows]}); expected exactly 1."
            )
        snap = rows[0]
        logger.info(
            "Revert-to-OS: server=%s snapshot=#%d name=%r",
            server.hostname, snap.id, snap.name,
        )

        config_path = _os.path.join(
            _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(
                _os.path.abspath(__file__))))),
            "config", "orchestrator.yaml",
        )
        cred_path = _os.path.join(_os.path.dirname(config_path), "credentials.json")
        credentials = CredentialsStore(cred_path)
        hyp_cred = credentials.get_hypervisor_credential(lab.hypervisor_type.value)
        provider = create_hypervisor_provider(
            hypervisor_type=lab.hypervisor_type.value,
            url=lab.hypervisor_manager_url,
            port=lab.hypervisor_manager_port,
            credential=hyp_cred,
        )

        # Step 2: hypervisor revert
        _update_status(server_id, f"2/{TOTAL}", f"Reverting to {snap.name!r}...")
        new_ip = provider.restore_snapshot(server.server_infra_ref, snap.provider_ref)

        # Step 3: wait for VM ready (with one auto hard_reset fallback)
        _update_status(server_id, f"3/{TOTAL}", "Waiting for VM running...")
        try:
            ready = provider.wait_for_vm_ready(server.server_infra_ref, timeout_sec=300)
        except Exception as e:
            ready = False
            logger.warning("wait_for_vm_ready raised: %s", e)
        if not ready:
            logger.warning("VM not running in 300s; issuing hard_reset")
            provider.hard_reset(server.server_infra_ref)
            ready = provider.wait_for_vm_ready(server.server_infra_ref, timeout_sec=300)
            if not ready:
                raise RuntimeError("VM did not reach running even after hard_reset")
        if new_ip and new_ip != server.ip_address:
            logger.info(
                "IP changed on revert: %s -> %s (committing)",
                server.ip_address, new_ip,
            )
            server.ip_address = new_ip
            session.commit()

        # Step 4: post_revert_wait_for_ssh — grace + escalation ladder
        _update_status(
            server_id, f"4/{TOTAL}",
            "Verifying SSH/WinRM reachable (with hard_reset fallback)...",
        )
        post_revert_wait_for_ssh(
            provider, server.server_infra_ref,
            server.ip_address, server.os_family.value, timeout_sec=120,
        )

        # Step 5: agent presence check — OS baseline is supposed to be
        # clean. If anything is detected, the snapshot itself is dirty
        # (or revert restored the wrong one). Fail with details so the
        # user can fix the baseline rather than silently building on top.
        _update_status(
            server_id, f"5/{TOTAL}",
            "Verifying OS baseline is clean (no agents running)...",
        )
        cred = credentials.get_server_credential(server.id, server.os_family.value)
        executor = create_executor(
            os_family=server.os_family.value,
            host=server.ip_address,
            username=cred.username,
            password=cred.password,
        )
        try:
            results = detect_all_agents(session, executor, server)
            running = [r for r in results if r.running]
        finally:
            try: executor.close()
            except Exception: pass

        if running:
            details = "; ".join(
                f"{r.agent_name} ({r.evidence})" for r in running
            )
            msg = (
                f"OS baseline is DIRTY — {len(running)} agent(s) detected "
                f"running after revert to '{snap.name}': {details}. "
                f"Fix the baseline snapshot before using it for tests."
            )
            logger.warning(msg)
            _update_status(
                server_id, f"{TOTAL}/{TOTAL}", msg,
                state="failed", error=msg,
            )
            return

        _update_status(
            server_id, f"{TOTAL}/{TOTAL}",
            f"Reverted to {snap.name!r}; VM reachable at {server.ip_address}; "
            f"OS baseline verified clean (no agents running)",
            state="completed",
        )
        logger.info(
            "Revert-to-OS complete: server=%s host=%s (baseline clean)",
            server.hostname, server.ip_address,
        )

    except Exception as e:
        logger.error("Revert-to-OS failed for server %d: %s", server_id, e, exc_info=True)
        _update_status(server_id, "", str(e), state="failed", error=str(e))
        try: session.rollback()
        except Exception: pass
    finally:
        try: session.close()
        except Exception: pass


@router.post("/servers/{server_id}/revert-to-os-snapshot")
def revert_to_os_snapshot(
    server_id: int,
    session: Session = Depends(get_session),
):
    """Start background revert-to-OS-snapshot flow.

    Verification: post_revert_wait_for_ssh (grace + hard_reset ladder)
    matches every other revert path in the orchestrator. Status
    polled via the same /prepare-status endpoint the UI already uses.
    """
    server = session.get(ServerORM, server_id)
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")

    current = _prepare_status.get(server_id, {})
    if current.get("state") == "preparing":
        raise HTTPException(
            status_code=409,
            detail="A prepare or revert is already in progress for this server",
        )

    _prepare_status[server_id] = {
        "state": "preparing", "step": "0/4", "step_name": "Starting...", "error": None,
    }
    thread = threading.Thread(
        target=_revert_to_os_bg, args=(server_id,), daemon=True,
    )
    thread.start()
    return {"status": "started", "server_id": server_id}


@router.post("/servers/{server_id}/prepare-only")
def prepare_only(
    server_id: int,
    session: Session = Depends(get_session),
):
    """Prepare server only (detect OS, sudo, firewall, Java, /data disk). No cleanup or snapshot."""
    server = session.get(ServerORM, server_id)
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")

    current = _prepare_status.get(server_id, {})
    if current.get("state") == "preparing":
        raise HTTPException(status_code=409, detail="Prepare already in progress for this server")

    _prepare_status[server_id] = {
        "state": "preparing", "step": "0/5", "step_name": "Starting prepare...", "error": None,
    }

    thread = threading.Thread(
        target=_prepare_only_bg,
        args=(server_id,),
        daemon=True,
    )
    thread.start()
    return {"status": "started", "server_id": server_id}


@router.post("/servers/{server_id}/cleanup-only")
def cleanup_only(
    server_id: int,
    session: Session = Depends(get_session),
):
    """Cleanup server only (kill processes, clean emulator/jmeter dirs)."""
    server = session.get(ServerORM, server_id)
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")

    current = _prepare_status.get(server_id, {})
    if current.get("state") == "preparing":
        raise HTTPException(status_code=409, detail="Operation already in progress for this server")

    _prepare_status[server_id] = {
        "state": "preparing", "step": "0/2", "step_name": "Starting cleanup...", "error": None,
    }

    thread = threading.Thread(
        target=_cleanup_only_bg,
        args=(server_id,),
        daemon=True,
    )
    thread.start()
    return {"status": "started", "server_id": server_id}


@router.post("/servers/{server_id}/probe-hardware")
def probe_server_hardware(
    server_id: int,
    session: Session = Depends(get_session),
):
    """Connect to the server and read its actual hardware (CPU cores,
    memory). Returns the observed values plus the linked Hardware Profile
    values plus a list of mismatches. Read-only — does not update anything.
    """
    server = session.get(ServerORM, server_id)
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")

    os_family = server.os_family.value if server.os_family else "linux"

    from orchestrator.config.credentials import CredentialsStore
    from orchestrator.infra.remote_executor import create_executor
    import os

    config_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))), "config", "orchestrator.yaml")
    cred_path = os.path.join(os.path.dirname(config_path), "credentials.json")
    credentials = CredentialsStore(cred_path)
    cred = credentials.get_server_credential(server.id, os_family)
    if not cred:
        raise HTTPException(status_code=500,
            detail=f"No credentials for server {server.hostname}")

    executor = create_executor(
        os_family=os_family,
        host=server.ip_address,
        username=cred.username,
        password=cred.password,
    )

    observed_logical: int = 0
    observed_physical: int = 0
    observed_memory_gb: float = 0.0
    raw_outputs: dict = {}

    try:
        if os_family == "linux":
            # Logical cores
            r = executor.execute("nproc --all", timeout_sec=15)
            raw_outputs["nproc"] = (r.stdout or "").strip()
            try:
                observed_logical = int(raw_outputs["nproc"])
            except ValueError:
                pass
            # Physical cores (sum of "cpu cores" across sockets)
            r = executor.execute(
                "awk -F: '/^cpu cores/ {s+=$2} END {print s}' /proc/cpuinfo",
                timeout_sec=15,
            )
            raw_outputs["cpu_cores"] = (r.stdout or "").strip()
            try:
                observed_physical = int(raw_outputs["cpu_cores"])
            except ValueError:
                pass
            # Memory: MemTotal in kB
            r = executor.execute(
                "awk '/MemTotal/ {print $2}' /proc/meminfo",
                timeout_sec=15,
            )
            raw_outputs["meminfo"] = (r.stdout or "").strip()
            try:
                observed_memory_gb = round(int(raw_outputs["meminfo"]) / 1024 / 1024, 2)
            except ValueError:
                pass
        else:  # windows
            r = executor.execute(
                "wmic cpu get NumberOfLogicalProcessors,NumberOfCores /format:csv",
                timeout_sec=30,
            )
            raw_outputs["wmic_cpu"] = (r.stdout or "").strip()
            # CSV: Node,NumberOfCores,NumberOfLogicalProcessors
            for line in (r.stdout or "").splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 3 and parts[1].isdigit() and parts[2].isdigit():
                    observed_physical += int(parts[1])
                    observed_logical += int(parts[2])
            r = executor.execute(
                "wmic ComputerSystem get TotalPhysicalMemory /format:csv",
                timeout_sec=30,
            )
            raw_outputs["wmic_mem"] = (r.stdout or "").strip()
            for line in (r.stdout or "").splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 2 and parts[1].isdigit():
                    observed_memory_gb = round(int(parts[1]) / (1024 ** 3), 2)
                    break
    except Exception as e:
        raise HTTPException(status_code=502,
            detail=f"Probe failed for {server.hostname}: {e}")

    profile = server.hardware_profile
    profile_cpu = profile.cpu_count if profile else None
    profile_mem = profile.memory_gb if profile else None

    mismatches: List[str] = []
    if profile and observed_logical and profile_cpu and profile_cpu != observed_logical:
        mismatches.append(
            f"cpu_count: profile={profile_cpu} actual={observed_logical}"
        )
    if profile and observed_memory_gb and profile_mem \
            and abs(observed_memory_gb - profile_mem) > 0.5:
        mismatches.append(
            f"memory_gb: profile={profile_mem} actual={observed_memory_gb}"
        )

    return {
        "server_id": server.id,
        "hostname": server.hostname,
        "os_family": os_family,
        "observed": {
            "cpu_count_logical": observed_logical or None,
            "cpu_count_physical": observed_physical or None,
            "memory_gb": observed_memory_gb or None,
        },
        "profile": {
            "id": profile.id if profile else None,
            "name": profile.name if profile else None,
            "cpu_count": profile_cpu,
            "memory_gb": profile_mem,
        },
        "mismatches": mismatches,
        "raw_outputs": raw_outputs,
    }


@router.get("/servers/{server_id}/verify")
def verify_server(
    server_id: int,
    auto_fix: bool = False,
    session: Session = Depends(get_session),
):
    """Connect to server and verify: connectivity, (Linux) sudo, firewall 8080,
    Java 17, data disk. Read-only unless auto_fix=true, in which case safe
    idempotent fixes (firewall rule, Windows data dirs) are applied before
    re-checking."""
    server = session.get(ServerORM, server_id)
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")

    os_family = server.os_family.value if server.os_family else "linux"
    conn_label = "WinRM" if os_family == "windows" else "SSH"

    from orchestrator.config.credentials import CredentialsStore
    from orchestrator.infra.remote_executor import create_executor
    from orchestrator.core.baseline_execution import wait_for_ssh
    import os, re

    config_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))), "config", "orchestrator.yaml")
    cred_path = os.path.join(os.path.dirname(config_path), "credentials.json")
    credentials = CredentialsStore(cred_path)
    cred = credentials.get_server_credential(server.id, os_family)
    if not cred:
        raise HTTPException(status_code=500, detail=f"No credentials for server {server.hostname}")

    checks = []
    fixes_applied = []

    # Connectivity
    try:
        wait_for_ssh(server.ip_address, os_family=os_family, timeout_sec=30)
        checks.append({"name": f"Connectivity ({conn_label})", "ok": True, "detail": "Reachable"})
    except Exception as e:
        checks.append({"name": f"Connectivity ({conn_label})", "ok": False, "detail": str(e)})
        return {"server_id": server_id, "hostname": server.hostname, "checks": checks,
                "fixes_applied": fixes_applied}

    try:
        executor = create_executor(os_family=os_family, host=server.ip_address,
                                   username=cred.username, password=cred.password)
    except Exception as e:
        checks.append({"name": f"Login ({conn_label})", "ok": False, "detail": str(e)})
        return {"server_id": server_id, "hostname": server.hostname, "checks": checks,
                "fixes_applied": fixes_applied}

    def _check_firewall_8080():
        if os_family == "linux":
            r = executor.execute(
                "sudo firewall-cmd --list-ports 2>/dev/null || "
                "sudo iptables -L INPUT -n 2>/dev/null | grep 8080"
            )
            return "8080" in (r.stdout or ""), (r.stdout or "").strip()[:120]
        # Windows: pass if firewall is disabled OR a matching rule exists.
        # Disabled firewall = port is reachable regardless of rules, so no fix needed.
        r = executor.execute(
            'powershell -Command "'
            "$enabled = @(Get-NetFirewallProfile -ErrorAction SilentlyContinue "
            "| Where-Object { $_.Enabled -eq $true }); "
            "if (-not $enabled) { 'YES firewall-off'; exit }; "
            "$primary = Get-NetFirewallRule -DisplayName 'Emulator 8080' -ErrorAction SilentlyContinue "
            "| Where-Object { $_.Enabled -eq 'True' -and $_.Direction -eq 'Inbound' -and $_.Action -eq 'Allow' }; "
            "if ($primary) { 'YES primary'; exit }; "
            "$pfs = @(Get-NetFirewallPortFilter -ErrorAction SilentlyContinue "
            "| Where-Object { $_.LocalPort -contains '8080' -or $_.LocalPort -eq '8080' }); "
            "foreach ($pf in $pfs) { "
            "  $rr = Get-NetFirewallRule -AssociatedNetFirewallPortFilter $pf -ErrorAction SilentlyContinue "
            "    | Where-Object { $_.Enabled -eq 'True' -and $_.Direction -eq 'Inbound' -and $_.Action -eq 'Allow' }; "
            "  if ($rr) { 'YES scan'; exit } "
            "}; "
            "'NO'\""
        )
        out = (r.stdout or "").strip()
        return "YES" in out, out[:120]

    try:
        # Sudo (Linux only)
        if os_family == "linux":
            result = executor.execute("sudo -n whoami 2>&1")
            sudo_ok = "root" in result.stdout
            checks.append({"name": "Passwordless Sudo", "ok": sudo_ok,
                            "detail": "Working" if sudo_ok else result.stdout.strip()[:100]})

        # Firewall 8080
        fw_ok, fw_detail = _check_firewall_8080()
        if not fw_ok and auto_fix:
            _open_firewall_inline(executor, os_family, port=8080)
            fixes_applied.append("firewall_8080")
            fw_ok, fw_detail = _check_firewall_8080()
        suffix = ""
        if "firewall_8080" in fixes_applied:
            suffix = " (auto-fixed)" if fw_ok else " (auto-fix attempted, still not detected)"
        if fw_ok:
            if "firewall-off" in fw_detail:
                detail_text = "Firewall disabled (port reachable, no rule needed)" + suffix
            else:
                detail_text = "Open" + suffix
        else:
            detail_text = f"Not detected [{fw_detail}]" + suffix
        checks.append({"name": "Firewall 8080", "ok": fw_ok, "detail": detail_text})

        # Java 17 — use --version (Java 9+, stdout) on Windows; -version on Linux for head -1
        if os_family == "windows":
            result = executor.execute(
                'powershell -Command "try { java --version 2>&1 | Out-String } catch { \'NOTFOUND\' }"'
            )
            out = (result.stdout or "") + (result.stderr or "")
        else:
            result = executor.execute("java -version 2>&1 | head -1")
            out = result.stdout or ""
        java_ver = out.strip().splitlines()[0] if out.strip() else "Not found"
        m = re.search(r'(?:openjdk|java)\s+(?:version\s+")?(\d+)', out)
        java_ok = bool(m and int(m.group(1)) >= 17)
        checks.append({"name": "Java 17+", "ok": java_ok, "detail": java_ver[:80]})

        # Data disk
        if os_family == "linux":
            result = executor.execute("mountpoint -q /data 2>/dev/null && echo MOUNTED || echo NOTMOUNTED")
            data_ok = "MOUNTED" in result.stdout
            checks.append({"name": "/data Mounted", "ok": data_ok,
                            "detail": "Mounted" if data_ok else "Not mounted"})
        else:
            from orchestrator.app import app_config
            wc = app_config.windows

            def _test_path(p):
                r = executor.execute(
                    f'powershell -Command "if (Test-Path \'{p}\') {{\'YES\'}} else {{\'NO\'}}"'
                )
                return "YES" in (r.stdout or ""), (r.stdout or "").strip()[:60]

            # data_root itself is NOT auto-created (needs real disk provisioning).
            root_ok, root_raw = _test_path(wc.data_root)
            checks.append({"name": f"{wc.data_root} exists", "ok": root_ok,
                           "detail": "Present" if root_ok else
                                     f"Missing [raw='{root_raw}'] (provision disk)"})

            # Sub-dirs under data_root CAN be auto-created if root is present.
            subdirs = [
                wc.emulator_dir, wc.emulator_output_dir,
                wc.emulator_stats_dir, wc.emulator_pkg_dir,
            ]
            for path in subdirs:
                ok, raw = _test_path(path)
                fix_msg = ""
                if not ok and auto_fix and root_ok:
                    mk = executor.execute(
                        f'powershell -Command "New-Item -ItemType Directory -Force -Path \'{path}\' '
                        f'-ErrorAction Stop | Select-Object -ExpandProperty FullName"'
                    )
                    mk_out = (mk.stdout or "").strip()
                    mk_err = (mk.stderr or "").strip()
                    fixes_applied.append(f"mkdir:{path}")
                    ok, raw = _test_path(path)
                    if not ok:
                        fix_msg = f" (fix tried: out='{mk_out[:60]}' err='{mk_err[:60]}')"
                    elif ok:
                        fix_msg = " (auto-fixed)"
                elif not ok and auto_fix and not root_ok:
                    fix_msg = " (skipped — data_root missing)"
                detail = ("Present" if ok else f"Missing [raw='{raw}']") + fix_msg
                checks.append({"name": path, "ok": ok, "detail": detail})

        # Agents present on the live VM — read-only detection always,
        # uninstall attempted in auto_fix mode. Reuses the same helpers
        # _prepare_snapshot_bg uses at Step 10, so behavior is consistent.
        try:
            detected = _detect_running_agents(
                executor, os_family, server.os_vendor_family, session,
            )
        except Exception as e:
            checks.append({"name": "Agent presence", "ok": False,
                           "detail": f"detection raised: {e}"})
            detected = []

        if not detected:
            checks.append({
                "name": "Agent presence", "ok": True,
                "detail": "No agents running (clean)",
            })
        else:
            agent_summary = ", ".join(
                f"{e['agent'].name!r}" for e in detected
            )
            if auto_fix:
                try:
                    executor = _attempt_uninstall_agents(
                        executor, os_family, server.os_vendor_family,
                        detected, session,
                    )
                    fixes_applied.append(f"uninstall_agents:{len(detected)}")
                    still = _detect_running_agents(
                        executor, os_family, server.os_vendor_family, session,
                    )
                except Exception as e:
                    still = detected  # uninstall raised — assume nothing changed
                    checks.append({
                        "name": "Agent uninstall", "ok": False,
                        "detail": f"uninstall raised: {e}",
                    })
                if not still:
                    checks.append({
                        "name": "Agent presence", "ok": True,
                        "detail": (
                            f"Found {len(detected)} agent(s) ({agent_summary}); "
                            f"auto-uninstalled successfully (re-check clean)."
                        ),
                    })
                else:
                    still_summary = "; ".join(
                        f"{e['agent'].name!r} (rule#{e['rule'].id} "
                        f"service_regex={e['rule'].service_regex!r}): {e['evidence']}"
                        for e in still
                    )
                    checks.append({
                        "name": "Agent presence", "ok": False,
                        "detail": (
                            f"Found {len(detected)} agent(s); auto-uninstall "
                            f"left {len(still)} still running. {still_summary}"
                        ),
                    })
            else:
                summary = "; ".join(
                    f"{e['agent'].name!r} (rule#{e['rule'].id} "
                    f"service_regex={e['rule'].service_regex!r}): {e['evidence']}"
                    for e in detected
                )
                checks.append({
                    "name": "Agent presence", "ok": False,
                    "detail": (
                        f"Found {len(detected)} agent(s) running: {summary}. "
                        f"Run with auto_fix=true to attempt uninstall."
                    ),
                })

    except Exception as e:
        checks.append({"name": "Error", "ok": False, "detail": str(e)})
    finally:
        executor.close()

    return {"server_id": server_id, "hostname": server.hostname, "checks": checks,
            "fixes_applied": fixes_applied}


# NOTE: the old POST /servers/{server_id}/delete-all endpoint was removed — it
# referenced a deleted _delete_all_bg background fn (dangling since the Prepare
# UI redesign, commit 1be6517) and had no frontend caller. Its "delete all
# snapshots + tests" behaviour now lives in the unified prepare endpoint via the
# delete_all_snapshots toggle (-> _prepare_snapshot_bg(delete_all=True)).


@router.get("/servers/{server_id}/prepare-status")
def get_prepare_status(server_id: int):
    """Poll prepare-snapshot progress."""
    return _prepare_status.get(server_id, {"state": "idle", "step": None, "step_name": None, "error": None})


def _update_status(server_id: int, step: str, step_name: str, state: str = "preparing", error: str = None):
    _prepare_status[server_id] = {"state": state, "step": step, "step_name": step_name, "error": error}


def _prepare_snapshot_bg(server_id: int, delete_all: bool, take_snapshot: bool = True):
    """Background thread: Revert → [Delete All] → Clean → Prepare → [Snapshot]."""
    TOTAL = 11
    session = SessionLocal()

    try:
        from orchestrator.config.credentials import CredentialsStore
        from orchestrator.infra.hypervisor import create_hypervisor_provider
        from orchestrator.infra.remote_executor import create_executor
        import os, time

        server = session.get(ServerORM, server_id)
        lab = session.get(LabORM, server.lab_id)
        os_family = server.os_family.value

        # Load config and credentials
        config_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))), "config", "orchestrator.yaml")
        cred_path = os.path.join(os.path.dirname(config_path), "credentials.json")
        credentials = CredentialsStore(cred_path)

        # Get sudo user from credentials
        cred = credentials.get_server_credential(server.id, os_family)
        if not cred:
            raise RuntimeError(f"No credentials found for server {server.hostname} (id={server.id})")
        sudo_user = cred.username

        hyp_cred = credentials.get_hypervisor_credential(lab.hypervisor_type.value)
        provider = create_hypervisor_provider(
            hypervisor_type=lab.hypervisor_type.value,
            url=lab.hypervisor_manager_url,
            port=lab.hypervisor_manager_port,
            credential=hyp_cred,
        )

        # --- Step 1: Delete all snapshots (optional) ---
        _update_status(server_id, f"1/{TOTAL}", "Cleaning snapshots..." if delete_all else "Skipping snapshot cleanup")
        if delete_all:
            # Revert to root if exists
            if server.root_snapshot_id:
                root_snap = session.get(SnapshotORM, server.root_snapshot_id)
                if root_snap and not root_snap.is_archived:
                    try:
                        provider.restore_snapshot(server.server_infra_ref, root_snap.provider_ref)
                        provider.wait_for_vm_ready(server.server_infra_ref)
                    except Exception as e:
                        logger.warning("Revert to root failed: %s — continuing", e)

            # Delete all snapshots from hypervisor (leaf-first)
            all_snaps = provider.list_snapshots(server.server_infra_ref)
            # Build leaf-first order
            remaining = {s.id for s in all_snaps}
            snap_by_id = {s.id: s for s in all_snaps}
            children_of = {}
            for s in all_snaps:
                children_of.setdefault(s.parent, []).append(s)

            ordered = []
            for _ in range(len(all_snaps) + 1):
                if not remaining:
                    break
                leaves = [sid for sid in remaining
                          if not any(c.id in remaining for c in children_of.get(sid, []))]
                if not leaves:
                    ordered.extend(remaining)
                    break
                ordered.extend(leaves)
                remaining -= set(leaves)

            for snap_id in ordered:
                snap = snap_by_id.get(snap_id)
                if snap:
                    try:
                        infra_type = server.server_infra_type.value
                        if infra_type == "vsphere_vm":
                            ref = {"snapshot_name": snap.name, "snapshot_moref_id": snap.id}
                        elif infra_type == "proxmox_vm":
                            ref = {"snapshot_name": snap.id}
                        else:
                            ref = {"snapshot_id": snap.id, "snapshot_name": snap.name}
                        provider.delete_snapshot(server.server_infra_ref, ref)
                        time.sleep(1)
                    except Exception as e:
                        logger.warning("Failed to delete snapshot %s: %s", snap.name, e)

            # Clean DB records — delete everything including test runs referencing this server
            from orchestrator.models.orm import (
                BaselineExecutionResultORM, BaselineTestRunLoadProfileORM,
                BaselineTestRunORM, BaselineTestRunTargetORM,
                CalibrationResultORM, ComparisonResultORM,
                SnapshotProfileDataORM, TestRunStageRetryORM,
            )

            # Find all test runs that reference this server (as target)
            target_links = session.query(BaselineTestRunTargetORM).filter(
                BaselineTestRunTargetORM.target_id == server_id,
            ).all()
            test_run_ids = list({tl.baseline_test_run_id for tl in target_links})

            # TestRunStageRetryORM has FKs to both baseline_test_runs.id
            # AND servers.id. Wipe rows for THIS server up front (covers
            # both the test_run path below AND any straggler rows whose
            # test_run no longer exists but server FK still pins them).
            session.query(TestRunStageRetryORM).filter(
                TestRunStageRetryORM.server_id == server_id,
            ).delete(synchronize_session='fetch')

            if test_run_ids:
                logger.info("Deleting %d test runs referencing server %d", len(test_run_ids), server_id)
                for run_id in test_run_ids:
                    # Stage retries reference test_run_id too — clear
                    # before deleting the test_run.
                    session.query(TestRunStageRetryORM).filter(
                        TestRunStageRetryORM.test_run_id == run_id,
                    ).delete(synchronize_session='fetch')
                    session.query(CalibrationResultORM).filter(
                        CalibrationResultORM.baseline_test_run_id == run_id,
                    ).delete(synchronize_session='fetch')
                    session.query(ComparisonResultORM).filter(
                        ComparisonResultORM.baseline_test_run_id == run_id,
                    ).delete(synchronize_session='fetch')
                    session.query(BaselineExecutionResultORM).filter(
                        BaselineExecutionResultORM.baseline_test_run_id == run_id,
                    ).delete(synchronize_session='fetch')
                    session.query(BaselineTestRunTargetORM).filter(
                        BaselineTestRunTargetORM.baseline_test_run_id == run_id,
                    ).delete(synchronize_session='fetch')
                    session.query(BaselineTestRunLoadProfileORM).filter(
                        BaselineTestRunLoadProfileORM.baseline_test_run_id == run_id,
                    ).delete(synchronize_session='fetch')
                    session.query(BaselineTestRunORM).filter(
                        BaselineTestRunORM.id == run_id,
                    ).delete(synchronize_session='fetch')
                session.flush()

            # Clear FKs on server that reference snapshots
            server.root_snapshot_id = None
            server.clean_snapshot_id = None
            session.flush()

            # Delete groups (cascade deletes subgroups via ORM relationship)
            groups = session.query(SnapshotBaselineORM).filter(
                SnapshotBaselineORM.server_id == server_id,
            ).all()
            for g in groups:
                session.delete(g)
            session.flush()

            # Delete snapshot profile data + all snapshot records
            session.query(SnapshotProfileDataORM).filter(
                SnapshotProfileDataORM.snapshot_id.in_(
                    session.query(SnapshotORM.id).filter(SnapshotORM.server_id == server_id)
                )
            ).delete(synchronize_session='fetch')
            session.query(SnapshotORM).filter(
                SnapshotORM.server_id == server_id,
            ).delete(synchronize_session='fetch')
            session.commit()
            logger.info("Cleaned all DB records for server %d (including %d test runs)", server_id, len(test_run_ids))

            # Verify hypervisor is clean
            remaining = provider.list_snapshots(server.server_infra_ref)
            if remaining:
                logger.warning("Hypervisor still has %d snapshots after cleanup for server %d",
                               len(remaining), server_id)

        # --- Step 2: Wait for SSH/WinRM (with post-revert recovery ladder) ---
        _update_status(server_id, f"2/{TOTAL}", "Waiting for SSH/WinRM (with hard_reset fallback)...")
        from orchestrator.core.baseline_execution import post_revert_wait_for_ssh
        post_revert_wait_for_ssh(
            provider, server.server_infra_ref,
            server.ip_address, os_family, timeout_sec=120,
        )

        # Create executor
        cred = credentials.get_server_credential(server.id, os_family)
        executor = create_executor(
            os_family=os_family,
            host=server.ip_address,
            username=cred.username,
            password=cred.password,
        )

        try:
            # --- Step 3: Detect OS info ---
            _update_status(server_id, f"3/{TOTAL}", "Detecting OS info...")
            if os_family == "linux":
                result = executor.execute("cat /etc/os-release 2>/dev/null | grep -E '^(ID|VERSION_ID)='")
                os_info = {}
                for line in result.stdout.strip().splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        os_info[k.strip()] = v.strip().strip('"')
                vendor = os_info.get("ID", "").lower()  # rhel, rocky, ubuntu
                version_id = os_info.get("VERSION_ID", "")
                parts = version_id.split(".")
                major = parts[0] if parts else ""
                minor = parts[1] if len(parts) > 1 else ""
            else:
                result = executor.execute(
                    'powershell -Command "'
                    "$os = Get-CimInstance Win32_OperatingSystem; "
                    'Write-Host $os.Caption; Write-Host $os.Version"'
                )
                lines = result.stdout.strip().splitlines()
                caption = lines[0] if lines else ""
                ver = lines[1] if len(lines) > 1 else ""
                # Extract vendor from caption
                vendor = "windows_server"
                if "2022" in caption:
                    major = "2022"
                elif "2019" in caption:
                    major = "2019"
                elif "2016" in caption:
                    major = "2016"
                else:
                    major = ver.split(".")[0] if ver else ""
                minor = ""

            # Update server OS fields
            if vendor:
                server.os_vendor_family = vendor
            if major:
                server.os_major_ver = major
            if minor:
                server.os_minor_ver = minor
            session.commit()
            logger.info("OS detected: vendor=%s major=%s minor=%s", vendor, major, minor)

            # --- Step 4: Fix sudo ---
            _update_status(server_id, f"4/{TOTAL}", "Fixing passwordless sudo...")
            _fix_sudo_inline(executor, cred.password, sudo_user, os_family)

            # --- Step 5: Open firewall ---
            _update_status(server_id, f"5/{TOTAL}", "Opening firewall port 8080...")
            _open_firewall_inline(executor, os_family)

            # --- Step 6: Install prerequisites ---
            _update_status(server_id, f"6/{TOTAL}", "Installing Java 17...")
            _install_prereqs_inline(executor, os_family)

            # --- Step 7: Setup data disk ---
            _update_status(server_id, f"7/{TOTAL}", "Setting up /data disk...")
            _setup_data_disk_inline(executor, os_family, cred.username)

            # --- Step 8: Ensure WinRM autostart (Windows only; no-op on Linux) ---
            _update_status(server_id, f"8/{TOTAL}", "Ensuring WinRM autostart (Windows)...")
            _ensure_winrm_autostart_inline(executor, os_family)

            # --- Step 9: Cleanup (kill processes, clean emulator/jmeter dirs) ---
            _update_status(server_id, f"9/{TOTAL}", "Cleaning up processes and directories...")
            _cleanup_server_inline(executor, os_family, server.role.value)

            # --- Step 10: Pre-snapshot agent check (refuse to bake a dirty baseline) ---
            if take_snapshot:
                _update_status(
                    server_id, f"10/{TOTAL}",
                    "Checking for pre-existing agents (baseline must be clean)...",
                )
                _check_no_agents_running_inline(
                    executor, os_family, server.os_vendor_family, session,
                )

        finally:
            executor.close()

        # --- Step 11: Take snapshot (optional) ---
        if take_snapshot:
            _update_status(server_id, f"11/{TOTAL}", "Taking root snapshot...")
            os_label = f"{vendor}{major}" if vendor else os_family
            snap_name = f"root-{server.hostname}-{os_label}-{datetime.utcnow().strftime('%Y%m%d')}"
            description = f"Root snapshot — prepared {datetime.utcnow().strftime('%Y-%m-%d')}"

            result = provider.create_snapshot(
                server.server_infra_ref,
                snapshot_name=snap_name,
                description=description,
            )
            new_provider_id = (
                result.get("snapshot_moref_id")
                or result.get("snapshot_id")
                or result.get("snapshot_name")
            )

            # Create DB records
            snapshot_tree = [s.to_dict() for s in provider.list_snapshots(server.server_infra_ref)]
            snap_orm = SnapshotORM(
                name=snap_name,
                description=description,
                server_id=server.id,
                parent_id=None,
                group_id=None,
                provider_snapshot_id=str(new_provider_id),
                provider_ref=result,
                snapshot_tree=snapshot_tree,
                is_baseline=True,
                is_archived=False,
            )
            session.add(snap_orm)
            session.flush()

            server.root_snapshot_id = snap_orm.id
            server.clean_snapshot_id = snap_orm.id

            # Create group + default subgroup
            group_name = f"Clean OS {server.hostname}"
            group_orm = SnapshotBaselineORM(
                server_id=server.id,
                snapshot_id=snap_orm.id,
                name=group_name,
                description=description,
            )
            session.add(group_orm)
            session.flush()

            default_sg = SnapshotGroupORM(
                baseline_id=group_orm.id,
                snapshot_id=snap_orm.id,
                name="Default",
                description="Auto-created default subgroup",
            )
            session.add(default_sg)
            session.flush()
            snap_orm.group_id = default_sg.id

            session.commit()
            logger.info("Server %s prepared. Snapshot: %s (ID=%d), Group: %s (ID=%d)",
                         server.hostname, snap_name, snap_orm.id, group_name, group_orm.id)
        else:
            session.commit()
            logger.info("Server %s prepared (no snapshot taken).", server.hostname)

        _update_status(server_id, f"{TOTAL}/{TOTAL}", "Complete", state="completed")

    except Exception as e:
        logger.error("Prepare-snapshot failed for server %d: %s", server_id, e, exc_info=True)
        _update_status(server_id, "", str(e), state="failed", error=str(e))
        try:
            session.rollback()
        except Exception:
            pass
    finally:
        session.close()


def _prepare_only_bg(server_id: int):
    """Background thread: prepare only (detect OS, sudo, firewall, Java, /data). No cleanup or snapshot."""
    TOTAL = 6
    session = SessionLocal()
    try:
        from orchestrator.config.credentials import CredentialsStore
        from orchestrator.core.baseline_execution import wait_for_ssh
        from orchestrator.infra.remote_executor import create_executor
        import os

        server = session.get(ServerORM, server_id)
        os_family = server.os_family.value

        config_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))), "config", "orchestrator.yaml")
        cred_path = os.path.join(os.path.dirname(config_path), "credentials.json")
        credentials = CredentialsStore(cred_path)
        cred = credentials.get_server_credential(server.id, os_family)
        if not cred:
            raise RuntimeError(f"No credentials for server {server.hostname}")

        _update_status(server_id, f"1/{TOTAL}", "Waiting for SSH...")
        wait_for_ssh(server.ip_address, os_family=os_family, timeout_sec=120)

        executor = create_executor(os_family=os_family, host=server.ip_address,
                                   username=cred.username, password=cred.password)
        try:
            _update_status(server_id, f"2/{TOTAL}", "Detecting OS info...")
            if os_family == "linux":
                result = executor.execute("cat /etc/os-release 2>/dev/null | grep -E '^(ID|VERSION_ID)='")
                os_info = {}
                for line in result.stdout.strip().splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        os_info[k.strip()] = v.strip().strip('"')
                vendor = os_info.get("ID", "").lower()
                version_id = os_info.get("VERSION_ID", "")
                parts = version_id.split(".")
                major = parts[0] if parts else ""
                minor = parts[1] if len(parts) > 1 else ""
            else:
                result = executor.execute(
                    'powershell -Command "$os = Get-CimInstance Win32_OperatingSystem; '
                    'Write-Host $os.Caption; Write-Host $os.Version"')
                lines = result.stdout.strip().splitlines()
                vendor = "windows_server"
                caption = lines[0] if lines else ""
                if "2022" in caption: major = "2022"
                elif "2019" in caption: major = "2019"
                else: major = ""
                minor = ""
            if vendor: server.os_vendor_family = vendor
            if major: server.os_major_ver = major
            if minor: server.os_minor_ver = minor
            session.commit()

            _update_status(server_id, f"3/{TOTAL}", "Fixing passwordless sudo...")
            _fix_sudo_inline(executor, cred.password, cred.username, os_family)

            _update_status(server_id, f"4/{TOTAL}", "Opening firewall port 8080...")
            _open_firewall_inline(executor, os_family)

            _update_status(server_id, f"5/{TOTAL}", "Installing Java 17 + setting up /data...")
            _install_prereqs_inline(executor, os_family)
            _setup_data_disk_inline(executor, os_family, cred.username)

            _update_status(server_id, f"6/{TOTAL}", "Ensuring WinRM autostart (Windows)...")
            _ensure_winrm_autostart_inline(executor, os_family)
        finally:
            executor.close()

        _update_status(server_id, f"{TOTAL}/{TOTAL}", "Prepare complete", state="completed")

    except Exception as e:
        logger.error("Prepare-only failed for server %d: %s", server_id, e, exc_info=True)
        _update_status(server_id, "", str(e), state="failed", error=str(e))
        try: session.rollback()
        except: pass
    finally:
        session.close()


def _cleanup_only_bg(server_id: int):
    """Background thread: cleanup only (kill processes, clean dirs)."""
    TOTAL = 2
    session = SessionLocal()
    try:
        from orchestrator.config.credentials import CredentialsStore
        from orchestrator.core.baseline_execution import wait_for_ssh
        from orchestrator.infra.remote_executor import create_executor
        import os

        server = session.get(ServerORM, server_id)
        os_family = server.os_family.value

        config_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))), "config", "orchestrator.yaml")
        cred_path = os.path.join(os.path.dirname(config_path), "credentials.json")
        credentials = CredentialsStore(cred_path)
        cred = credentials.get_server_credential(server.id, os_family)
        if not cred:
            raise RuntimeError(f"No credentials for server {server.hostname}")

        _update_status(server_id, f"1/{TOTAL}", "Connecting via SSH...")
        wait_for_ssh(server.ip_address, os_family=os_family, timeout_sec=60)

        executor = create_executor(os_family=os_family, host=server.ip_address,
                                   username=cred.username, password=cred.password)
        try:
            _update_status(server_id, f"2/{TOTAL}", "Cleaning up processes and directories...")
            _cleanup_server_inline(executor, os_family, server.role.value)
        finally:
            executor.close()

        _update_status(server_id, f"{TOTAL}/{TOTAL}", "Cleanup complete", state="completed")

    except Exception as e:
        logger.error("Cleanup-only failed for server %d: %s", server_id, e, exc_info=True)
        _update_status(server_id, "", str(e), state="failed", error=str(e))
        try: session.rollback()
        except: pass
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Inline helper functions for prepare flow (reuse retake_snapshots logic)
# ---------------------------------------------------------------------------

def _fix_sudo_inline(executor, password, sudo_user, os_family):
    if os_family == "windows":
        return
    sudoers_file = sudo_user.replace("\\", "_").replace("@", "_")
    SUDO_S = f"echo '{password}' | sudo -S"
    executor.execute(f"{SUDO_S} bash -c \"echo '{sudo_user} ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/{sudoers_file}\" 2>&1")
    executor.execute(f"{SUDO_S} chmod 440 /etc/sudoers.d/{sudoers_file} 2>&1")
    executor.execute(f"{SUDO_S} visudo -cf /etc/sudoers.d/{sudoers_file} 2>&1")
    result = executor.execute("sudo -n whoami 2>&1")
    if "root" not in result.stdout:
        raise RuntimeError(f"Passwordless sudo not working after fix: {result.stdout}")


def _open_firewall_inline(executor, os_family, port=8080):
    if os_family == "windows":
        # Skip rule creation if firewall is disabled on every profile — port is
        # already reachable, rule would be dead weight (and might fail without
        # admin rights, hiding the real state).
        check = executor.execute(
            'powershell -Command "'
            "$enabled = @(Get-NetFirewallProfile -ErrorAction SilentlyContinue "
            "| Where-Object { $_.Enabled -eq $true }); "
            "if ($enabled) { 'ON' } else { 'OFF' }\""
        )
        if "OFF" in (check.stdout or ""):
            logger.info("Windows firewall disabled on all profiles — skipping rule creation")
            return
        executor.execute(
            f'powershell -Command "New-NetFirewallRule -DisplayName \'Emulator {port}\' '
            f'-Direction Inbound -Port {port} -Protocol TCP -Action Allow -ErrorAction SilentlyContinue"'
        )
    else:
        executor.execute(
            f"sudo firewall-cmd --permanent --add-port={port}/tcp 2>/dev/null && "
            f"sudo firewall-cmd --reload 2>/dev/null || "
            f"sudo iptables -C INPUT -p tcp --dport {port} -j ACCEPT 2>/dev/null || "
            f"sudo iptables -I INPUT -p tcp --dport {port} -j ACCEPT"
        )


def _detect_running_agents(executor, os_family, os_vendor_family, session):
    """Walk every AgentORM and probe its os_regex-matching detection
    rules on the live target. Returns list of dicts:
        {agent, rule, evidence}
    One entry per running agent. Empty list = clean.

    Delegates to services.agent_presence; resolves the rule_id back to
    an ORM row to preserve the legacy return shape used by callers.
    """
    from orchestrator.models.orm import (
        AgentORM, AgentDetectionRuleORM, ServerORM,
    )
    from orchestrator.services.agent_presence import detect_all_agents

    server = session.query(ServerORM).filter(
        ServerORM.os_vendor_family == os_vendor_family,
        ServerORM.os_family == os_family,
    ).first()
    if server is None:
        # Fallback: synthesize a minimal stand-in so detect_all_agents has
        # the OS strings it needs. (Same behavior as old code which built
        # os_str directly from the args.)
        class _Stub:
            pass
        server = _Stub()
        server.os_vendor_family = (os_vendor_family or "").strip()
        server.os_family = os_family

    logger.info(
        "Pre-snapshot agent check: vendor=%r family=%r",
        os_vendor_family, os_family,
    )
    found = []
    for presence in detect_all_agents(session, executor, server):
        if not presence.running:
            continue
        rule = (
            session.get(AgentDetectionRuleORM, presence.rule_id)
            if presence.rule_id else None
        )
        agent = session.get(AgentORM, presence.agent_id)
        found.append({
            "agent": agent, "rule": rule, "evidence": presence.evidence,
        })
    return found


def _attempt_uninstall_agents(executor, os_family, os_vendor_family, detected, session):
    """For each detected agent, find its AgentInstallerORM matching the
    server's installer-style OS string ('{vendor}/{major}'), and if it
    has an uninstall_command, run it. Best-effort — failures are
    logged but don't raise. Re-check afterwards decides truth.

    Returns the live executor (may differ from the input if an uninstall
    step triggered a reboot — the reboot handler rebuilds it). Callers
    MUST rebind their executor reference to the return value before
    running follow-up commands."""
    import re as _re
    from orchestrator.core.agent_installer_runner import (
        DEFAULT_TIMEOUT_SEC, run_command_list,
    )
    from orchestrator.models.orm import AgentInstallerORM, ServerORM
    from urllib.parse import urlparse
    import os as _os
    import tempfile

    # Need a server row to derive os_match_regex string. Caller has it
    # via session/context but we use vendor+os_family as proxy here.
    # The installer-style format is '{vendor}/{major}' but server-prep
    # may not have major version yet. Try a few permutations.
    server = session.query(ServerORM).filter(
        ServerORM.os_vendor_family == os_vendor_family,
        ServerORM.os_family == os_family,
    ).first()
    target_os_strings = []
    if server:
        if server.os_major_ver:
            target_os_strings.append(f"{server.os_vendor_family}/{server.os_major_ver}")
        target_os_strings.append(server.os_vendor_family or "")
    target_os_strings.append(f"{os_vendor_family or ''}/{os_family}")
    target_os_strings.append(os_vendor_family or "")
    target_os_strings = [s for s in target_os_strings if s]

    def _url_basename(url):
        return _os.path.basename(urlparse(url or "").path) or "pkg"

    # Hoisted so a reboot triggered inside any one agent's uninstall
    # rebuilds the executor and subsequent agents in this loop (and the
    # caller's post-loop re-detect) keep using the live session.
    executor_box = [executor]

    for entry in detected:
        agent = entry["agent"]
        candidates = (
            session.query(AgentInstallerORM)
            .filter(AgentInstallerORM.agent_id == agent.id)
            .all()
        )
        installer = None
        for inst in candidates:
            for s in target_os_strings:
                try:
                    if _re.search(inst.os_match_regex, s):
                        installer = inst
                        break
                except _re.error:
                    continue
            if installer:
                break
        if installer is None:
            logger.warning(
                "Uninstall: agent %r has no installer matching server OS — "
                "cannot auto-uninstall, skipping. Admin must uninstall manually.",
                agent.name,
            )
            continue
        if not installer.uninstall_command:
            logger.warning(
                "Uninstall: installer #%d for agent %r has no uninstall_command "
                "defined — cannot auto-uninstall, skipping.",
                installer.id, agent.name,
            )
            continue

        agent_pkg_path = (
            (installer.agent_package_extraction_path or "").rstrip("/")
            + "/" + _url_basename(installer.agent_package_url)
        )
        placeholders = {
            "agent_package_url": installer.agent_package_url,
            "agent_package": agent_pkg_path,
            "agent_extract_dir": installer.agent_package_extraction_path,
        }
        if installer.script_package_url:
            script_pkg_path = (
                (installer.script_package_extraction_path or "").rstrip("/")
                + "/" + _url_basename(installer.script_package_url)
            )
            placeholders.update({
                "script_package_url": installer.script_package_url,
                "script_package": script_pkg_path,
                "script_extract_dir": installer.script_package_extraction_path,
            })
        timeout = installer.command_timeout_sec or DEFAULT_TIMEOUT_SEC

        log_dir = Path(tempfile.gettempdir()) / "server_prep_uninstall" / agent.name
        log_dir.mkdir(parents=True, exist_ok=True)
        logger.info(
            "Uninstall: running uninstall_command for agent %r (installer #%d, %d step(s))",
            agent.name, installer.id, len(installer.uninstall_command),
        )
        def _reboot_handler(wait_sec, _server=server):
            """Uninstall-path reboot handler. Closes the dead session, sleeps
            the canonical grace, waits for SSH/WinRM (port 22 or 5985) back,
            rebuilds the executor with the same credentials, and returns it
            so subsequent uninstall steps continue on the fresh session."""
            from orchestrator.core.baseline_execution import (
                POST_POWER_GRACE_SEC, wait_for_ssh,
            )
            from orchestrator import app as _app
            from orchestrator.infra.remote_executor import create_executor
            import time as _time
            try:
                executor_box[0].close()
            except Exception:
                pass
            os_fam = (
                _server.os_family.value
                if hasattr(_server.os_family, "value") else _server.os_family
            )
            _time.sleep(POST_POWER_GRACE_SEC)
            wait_for_ssh(_server.ip_address, os_family=os_fam, timeout_sec=wait_sec)
            cred = _app.credentials.get_server_credential(_server.id, os_fam)
            executor_box[0] = create_executor(
                os_family=os_fam, host=_server.ip_address,
                username=cred.username, password=cred.password,
            )
            return executor_box[0]

        try:
            result = run_command_list(
                installer.uninstall_command,
                executor=executor_box[0], placeholders=placeholders,
                log_dir=log_dir, timeout_sec=timeout,
                reboot_handler=_reboot_handler,
            )
            if result.success:
                logger.info("Uninstall: agent %r uninstall_command succeeded", agent.name)
            else:
                logger.warning(
                    "Uninstall: agent %r uninstall_command failed at step %d: %s",
                    agent.name, result.failed_index, result.failure_reason,
                )
        except Exception as e:
            logger.warning("Uninstall: agent %r uninstall raised: %s", agent.name, e)

    return executor_box[0]


def _check_no_agents_running_inline(executor, os_family, os_vendor_family, session):
    """Pre-snapshot guard. Detect, attempt uninstall on hits, re-check.
    Raises RuntimeError ONLY if agents are still detected after uninstall
    (or after detection if no uninstall could be attempted)."""
    detected = _detect_running_agents(executor, os_family, os_vendor_family, session)
    if not detected:
        logger.info("Pre-snapshot agent check passed — no agents running on target")
        return

    summary = ", ".join(
        f"{e['agent'].name!r} (rule#{e['rule'].id} {e['rule'].service_regex!r})"
        for e in detected
    )
    logger.warning(
        "Pre-snapshot: found %d running agent(s): %s. Attempting uninstall.",
        len(detected), summary,
    )
    executor = _attempt_uninstall_agents(
        executor, os_family, os_vendor_family, detected, session,
    )

    still_running = _detect_running_agents(executor, os_family, os_vendor_family, session)
    if still_running:
        chain = " | ".join(
            f"{e['agent'].name!r} (rule#{e['rule'].id} service_regex="
            f"{e['rule'].service_regex!r}): {e['evidence']}"
            for e in still_running
        )
        raise RuntimeError(
            "Pre-snapshot check: agents still running AFTER uninstall attempt. "
            "Uninstall command(s) may be missing or broken. The OS baseline "
            "must be clean — uninstall manually and retry. Still running: "
            + chain
        )
    logger.info(
        "Pre-snapshot: %d agent(s) successfully uninstalled and re-check passed",
        len(detected),
    )


def _install_prereqs_inline(executor, os_family):
    import re
    # Regex matches both legacy (`java -version` -> 'openjdk version "17.0.18"')
    # and modern (`java --version` -> 'openjdk 17.0.18 ...') output forms.
    ver_re = re.compile(r'(?:openjdk|java)\s+(?:version\s+")?(\d+)')

    if os_family == "windows":
        # `java --version` writes to stdout and is supported on Java 9+ (incl.
        # Microsoft OpenJDK 17). `-version` writes to stderr and gets mangled
        # by PowerShell's native-command error stream handling.
        result = executor.execute(
            'powershell -Command "try { java --version 2>&1 | Out-String } catch { \'NOTFOUND\' }"'
        )
        out = (result.stdout or "") + (result.stderr or "")
        if "NOTFOUND" not in out:
            m = ver_re.search(out)
            if m and int(m.group(1)) >= 17:
                logger.info("Java %s+ detected on Windows target (prepare: skipping install)",
                            m.group(1))
                return  # check-only on Windows; install is manual
        logger.warning("Java 17 not detected on Windows target — run "
                       "setup/install_jdk_windows.ps1 manually. Output: %s",
                       out.strip()[:200])
        return
    # Linux: install Java 17
    result = executor.execute("java -version 2>&1 | head -1")
    if result.stdout:
        m = re.search(r'"(\d+)', result.stdout)
        if m and int(m.group(1)) >= 17:
            return  # Already have Java 17+
    executor.execute("sudo dnf install -y java-17-openjdk-headless 2>&1 || sudo yum install -y java-17-openjdk-headless 2>&1")
    executor.execute(
        "sudo alternatives --set java $(find /usr/lib/jvm/java-17-openjdk-*/bin/java -maxdepth 0 2>/dev/null | head -1) 2>&1"
    )
    # Python3
    executor.execute("python3 --version 2>&1 || sudo dnf install -y python3 python3-pip 2>&1")


def _ensure_winrm_autostart_inline(executor, os_family):
    """Windows-only: enforce WinRM service is Running with StartType=Automatic.

    Snapshots taken while WinRM happened to be running but was set to Manual
    start come back after revert with 5985 closed, and every test cycle that
    reverts will time out until someone interactively logs in. Baking a
    Running + Automatic WinRM into the snapshot prevents that entire class
    of failure. Idempotent. No-op on Linux.
    """
    if os_family != "windows":
        return
    result = executor.execute(
        'powershell -Command "'
        "Set-Service -Name WinRM -StartupType Automatic -ErrorAction Stop; "
        "if ((Get-Service WinRM).Status -ne 'Running') { Start-Service WinRM }; "
        "$s = Get-Service WinRM; "
        "Write-Host \"WinRM Status=$($s.Status) StartType=$($s.StartType)\""
        '"'
    )
    out = (result.stdout or "").strip()
    if result.success:
        logger.info("WinRM service config: %s", out)
    else:
        logger.warning("WinRM autostart config may have failed: stdout=%s stderr=%s",
                       out, (result.stderr or "").strip())


def _cleanup_server_inline(executor, os_family, role):
    """Kill processes and clean emulator/jmeter directories."""
    if os_family == "windows":
        from orchestrator.app import app_config
        wc = app_config.windows
        executor.execute('powershell -Command "Stop-Process -Name *emulator* -Force -ErrorAction SilentlyContinue"')
        executor.execute('powershell -Command "Stop-Process -Name *jmeter* -Force -ErrorAction SilentlyContinue"')
        executor.execute(f'powershell -Command "Remove-Item -Recurse -Force -ErrorAction SilentlyContinue \'{wc.emulator_output_dir}\\*\'"')
        executor.execute(f'powershell -Command "Remove-Item -Recurse -Force -ErrorAction SilentlyContinue \'{wc.emulator_stats_dir}\\*\'"')
        return

    # Linux: kill processes
    executor.execute("pgrep -f '[e]mulator' | xargs -r kill -9 2>/dev/null; echo done")
    executor.execute("pgrep -f '[j]meter' | xargs -r kill -9 2>/dev/null; echo done")

    # Disable emulator service if exists
    executor.execute("sudo systemctl stop emulator 2>/dev/null; sudo systemctl disable emulator 2>/dev/null; echo done")

    # Clean directories
    executor.execute("sudo rm -rf /data/emulator/output/* /data/emulator/stats/* 2>/dev/null; echo done")
    executor.execute("sudo rm -rf /data/jmeter /data/jmeter-pkg 2>/dev/null; echo done")
    executor.execute("sudo rm -rf /data/emulator /data/emulator-pkg 2>/dev/null; echo done")
    executor.execute("sudo rm -rf /tmp/jmeter* /tmp/emulator* 2>/dev/null; echo done")

    import time
    time.sleep(2)

    # Verify clean
    result = executor.execute("ls /data/emulator/output/ 2>/dev/null | head -5; ls /data/emulator/stats/ 2>/dev/null | head -5")
    if result.stdout.strip():
        logger.warning("Cleanup may be incomplete: %s", result.stdout.strip()[:200])


def _setup_data_disk_inline(executor, os_family, ssh_user, disk="/dev/sdc", mount="/data"):
    if os_family == "windows":
        from orchestrator.app import app_config
        wc = app_config.windows
        # Verify data root (e.g. D:\) exists — do NOT format, assume pre-provisioned.
        result = executor.execute(
            f'powershell -Command "if (Test-Path \'{wc.data_root}\') {{\'YES\'}} else {{\'NO\'}}"'
        )
        if "YES" not in (result.stdout or ""):
            raise RuntimeError(f"Windows data_root '{wc.data_root}' not found on target")
        # Create required subdirs under data_root
        for d in [wc.emulator_dir, wc.emulator_output_dir, wc.emulator_stats_dir,
                  wc.jmeter_dir, wc.jmeter_pkg_dir, wc.emulator_pkg_dir]:
            executor.execute(
                f'powershell -Command "New-Item -ItemType Directory -Force -Path \'{d}\' | Out-Null"'
            )
        return
    # Check disk exists
    result = executor.execute(f"lsblk {disk} 2>&1 | head -2")
    if not result.success:
        raise RuntimeError(f"{disk} not found — cannot setup data disk")
    # Check if already mounted
    result = executor.execute(f"mountpoint -q {mount} 2>/dev/null && echo MOUNTED || echo NOTMOUNTED")
    if "NOTMOUNTED" in result.stdout:
        # Check filesystem
        result = executor.execute(f"sudo file -s {disk} 2>&1")
        if ": data" in result.stdout:
            executor.execute(f"sudo mkfs.ext4 -F {disk} 2>&1")
        executor.execute(f"sudo mkdir -p {mount}")
        executor.execute(f"sudo mount {disk} {mount} 2>&1")
        executor.execute(f"grep -q '{disk}' /etc/fstab || echo '{disk} {mount} ext4 defaults 0 2' | sudo tee -a /etc/fstab")
    # Create output folders + chown
    for folder in [f"{mount}/output1", f"{mount}/output2", f"{mount}/output3"]:
        executor.execute(f"sudo mkdir -p {folder}")
    executor.execute(f"sudo chown -R {ssh_user} {mount}")
    executor.execute(f"sudo chmod -R 755 {mount}")


# ---------------------------------------------------------------------------
# Server Snapshot — create a hypervisor snapshot and store as a Baseline
# ---------------------------------------------------------------------------

@router.post("/servers/{server_id}/snapshots", response_model=BaselineResponse, status_code=status.HTTP_201_CREATED)
def create_server_snapshot(server_id: int, data: CreateSnapshotRequest, session: Session = Depends(get_session)):
    """Create a snapshot of a running server and store it as a BaselineORM record.

    Uses the server's lab hypervisor provider to create the snapshot,
    then stores the provider-returned snapshot_ref in baseline.provider_ref.
    """
    import logging
    logger = logging.getLogger(__name__)

    server = session.get(ServerORM, server_id)
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")

    lab = session.get(LabORM, server.lab_id)
    if not lab:
        raise HTTPException(status_code=404, detail=f"Lab {server.lab_id} not found")

    # Build hypervisor provider from lab config
    from orchestrator.app import credentials as cred_store
    from orchestrator.infra.hypervisor import create_hypervisor_provider

    try:
        hyp_cred = cred_store.get_hypervisor_credential(lab.hypervisor_type.value)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Cannot load hypervisor credentials: {e}")

    provider = create_hypervisor_provider(
        hypervisor_type=lab.hypervisor_type.value,
        url=lab.hypervisor_manager_url,
        port=lab.hypervisor_manager_port,
        credential=hyp_cred,
    )

    # Create the snapshot via the provider
    try:
        snapshot_ref = provider.create_snapshot(
            server.server_infra_ref,
            data.baseline_name,
            description=data.description or f"Snapshot of {server.hostname}",
        )
    except Exception as e:
        logger.exception("Snapshot creation failed for server %s", server.hostname)
        raise HTTPException(status_code=500, detail=f"Snapshot creation failed: {e}")

    # Determine OS info from server's existing baseline or sensible defaults
    source_baseline = session.get(BaselineORM, server.baseline_id) if server.baseline_id else None

    baseline = BaselineORM(
        name=data.baseline_name,
        os_family=server.os_family,
        os_vendor_family=source_baseline.os_vendor_family if source_baseline else ("ubuntu" if server.os_family.value == "linux" else "windows_server"),
        os_major_ver=source_baseline.os_major_ver if source_baseline else "0",
        os_minor_ver=source_baseline.os_minor_ver if source_baseline else None,
        os_kernel_ver=source_baseline.os_kernel_ver if source_baseline else None,
        baseline_type=lab.hypervisor_type,
        provider_ref=snapshot_ref,
    )
    session.add(baseline)
    session.commit()
    session.refresh(baseline)

    logger.info("Created baseline %d (%s) from server %s snapshot, provider_ref=%s",
                baseline.id, baseline.name, server.hostname, snapshot_ref)
    return baseline


# ---------------------------------------------------------------------------
# Baseline CRUD
# ---------------------------------------------------------------------------

@router.post("/baselines", response_model=BaselineResponse, status_code=status.HTTP_201_CREATED)
def create_baseline(data: BaselineCreate, session: Session = Depends(get_session)):
    obj = BaselineORM(**data.model_dump())
    session.add(obj)
    session.commit()
    session.refresh(obj)
    return obj


@router.get("/baselines", response_model=List[BaselineResponse])
def list_baselines(session: Session = Depends(get_session)):
    return session.query(BaselineORM).all()


@router.get("/baselines/{baseline_id}", response_model=BaselineResponse)
def get_baseline(baseline_id: int, session: Session = Depends(get_session)):
    obj = session.get(BaselineORM, baseline_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Baseline not found")
    return obj


@router.put("/baselines/{baseline_id}", response_model=BaselineResponse)
def update_baseline(baseline_id: int, data: BaselineUpdate, session: Session = Depends(get_session)):
    obj = session.get(BaselineORM, baseline_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Baseline not found")
    _apply_update(obj, data)
    session.commit()
    session.refresh(obj)
    return obj


@router.delete("/baselines/{baseline_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_baseline(baseline_id: int, session: Session = Depends(get_session)):
    obj = session.get(BaselineORM, baseline_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Baseline not found")
    session.delete(obj)
    session.commit()


# ---------------------------------------------------------------------------
# PackageGroup CRUD
# ---------------------------------------------------------------------------

@router.post("/package-groups", response_model=PackageGroupResponse, status_code=status.HTTP_201_CREATED)
def create_package_group(data: PackageGroupCreate, session: Session = Depends(get_session)):
    obj = PackageGroupORM(**data.model_dump())
    session.add(obj)
    session.commit()
    session.refresh(obj)
    return obj


@router.get("/package-groups", response_model=List[PackageGroupResponse])
def list_package_groups(session: Session = Depends(get_session)):
    return session.query(PackageGroupORM).all()


@router.get("/package-groups/{group_id}", response_model=PackageGroupResponse)
def get_package_group(group_id: int, session: Session = Depends(get_session)):
    obj = session.get(PackageGroupORM, group_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Package group not found")
    return obj


@router.put("/package-groups/{group_id}", response_model=PackageGroupResponse)
def update_package_group(group_id: int, data: PackageGroupUpdate, session: Session = Depends(get_session)):
    obj = session.get(PackageGroupORM, group_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Package group not found")
    _apply_update(obj, data)
    session.commit()
    session.refresh(obj)
    return obj


@router.delete("/package-groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_package_group(group_id: int, session: Session = Depends(get_session)):
    obj = session.get(PackageGroupORM, group_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Package group not found")
    session.delete(obj)
    session.commit()


# ---------------------------------------------------------------------------
# PackageGroupMember CRUD (nested under package group)
# ---------------------------------------------------------------------------

@router.post("/package-groups/{group_id}/members", response_model=PackageGroupMemberResponse, status_code=status.HTTP_201_CREATED)
def create_package_group_member(group_id: int, data: PackageGroupMemberCreate, session: Session = Depends(get_session)):
    if not session.get(PackageGroupORM, group_id):
        raise HTTPException(status_code=404, detail="Package group not found")
    obj = PackageGroupMemberORM(**data.model_dump())
    obj.package_group_id = group_id
    session.add(obj)
    session.commit()
    session.refresh(obj)
    return obj


@router.get("/package-groups/{group_id}/members", response_model=List[PackageGroupMemberResponse])
def list_package_group_members(group_id: int, session: Session = Depends(get_session)):
    return session.query(PackageGroupMemberORM).filter(
        PackageGroupMemberORM.package_group_id == group_id
    ).all()


@router.get("/package-group-members/{member_id}", response_model=PackageGroupMemberResponse)
def get_package_group_member(member_id: int, session: Session = Depends(get_session)):
    obj = session.get(PackageGroupMemberORM, member_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Package group member not found")
    return obj


@router.put("/package-group-members/{member_id}", response_model=PackageGroupMemberResponse)
def update_package_group_member(member_id: int, data: PackageGroupMemberUpdate, session: Session = Depends(get_session)):
    obj = session.get(PackageGroupMemberORM, member_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Package group member not found")
    _apply_update(obj, data)
    session.commit()
    session.refresh(obj)
    return obj


@router.delete("/package-group-members/{member_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_package_group_member(member_id: int, session: Session = Depends(get_session)):
    obj = session.get(PackageGroupMemberORM, member_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Package group member not found")
    session.delete(obj)
    session.commit()


# ---------------------------------------------------------------------------
# Scenario CRUD
# ---------------------------------------------------------------------------

@router.post("/scenarios", response_model=ScenarioResponse, status_code=status.HTTP_201_CREATED)
def create_scenario(data: ScenarioCreate, session: Session = Depends(get_session)):
    obj = ScenarioORM(**data.model_dump())
    session.add(obj)
    session.commit()
    session.refresh(obj)
    return obj


@router.get("/scenarios", response_model=List[ScenarioResponse])
def list_scenarios(lab_id: int = None, session: Session = Depends(get_session)):
    q = session.query(ScenarioORM)
    if lab_id is not None:
        q = q.filter(ScenarioORM.lab_id == lab_id)
    return q.all()


@router.get("/scenarios/{scenario_id}", response_model=ScenarioResponse)
def get_scenario(scenario_id: int, session: Session = Depends(get_session)):
    obj = session.get(ScenarioORM, scenario_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Scenario not found")
    return obj


@router.put("/scenarios/{scenario_id}", response_model=ScenarioResponse)
def update_scenario(scenario_id: int, data: ScenarioUpdate, session: Session = Depends(get_session)):
    obj = session.get(ScenarioORM, scenario_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Scenario not found")
    _apply_update(obj, data)
    session.commit()
    session.refresh(obj)
    return obj


@router.delete("/scenarios/{scenario_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_scenario(scenario_id: int, session: Session = Depends(get_session)):
    obj = session.get(ScenarioORM, scenario_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Scenario not found")
    session.delete(obj)
    session.commit()


# ---------------------------------------------------------------------------
# LoadProfile CRUD
# ---------------------------------------------------------------------------

@router.post("/load-profiles", response_model=LoadProfileResponse, status_code=status.HTTP_201_CREATED)
def create_load_profile(data: LoadProfileCreate, session: Session = Depends(get_session)):
    obj = LoadProfileORM(**data.model_dump())
    session.add(obj)
    session.commit()
    session.refresh(obj)
    return obj


@router.get("/load-profiles", response_model=List[LoadProfileResponse])
def list_load_profiles(session: Session = Depends(get_session)):
    return session.query(LoadProfileORM).all()


@router.get("/load-profiles/{profile_id}", response_model=LoadProfileResponse)
def get_load_profile(profile_id: int, session: Session = Depends(get_session)):
    obj = session.get(LoadProfileORM, profile_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Load profile not found")
    return obj


@router.put("/load-profiles/{profile_id}", response_model=LoadProfileResponse)
def update_load_profile(profile_id: int, data: LoadProfileUpdate, session: Session = Depends(get_session)):
    obj = session.get(LoadProfileORM, profile_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Load profile not found")
    _apply_update(obj, data)
    session.commit()
    session.refresh(obj)
    return obj


@router.delete("/load-profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_load_profile(profile_id: int, session: Session = Depends(get_session)):
    obj = session.get(LoadProfileORM, profile_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Load profile not found")
    session.delete(obj)
    session.commit()


# ---------------------------------------------------------------------------
# DBSchemaConfig CRUD
# ---------------------------------------------------------------------------

@router.post("/db-schema-configs", response_model=DBSchemaConfigResponse, status_code=status.HTTP_201_CREATED)
def create_db_schema_config(data: DBSchemaConfigCreate, session: Session = Depends(get_session)):
    obj = DBSchemaConfigORM(**data.model_dump())
    session.add(obj)
    session.commit()
    session.refresh(obj)
    return obj


@router.get("/db-schema-configs", response_model=List[DBSchemaConfigResponse])
def list_db_schema_configs(session: Session = Depends(get_session)):
    return session.query(DBSchemaConfigORM).all()


@router.get("/db-schema-configs/{config_id}", response_model=DBSchemaConfigResponse)
def get_db_schema_config(config_id: int, session: Session = Depends(get_session)):
    obj = session.get(DBSchemaConfigORM, config_id)
    if not obj:
        raise HTTPException(status_code=404, detail="DB schema config not found")
    return obj


@router.put("/db-schema-configs/{config_id}", response_model=DBSchemaConfigResponse)
def update_db_schema_config(config_id: int, data: DBSchemaConfigUpdate, session: Session = Depends(get_session)):
    obj = session.get(DBSchemaConfigORM, config_id)
    if not obj:
        raise HTTPException(status_code=404, detail="DB schema config not found")
    _apply_update(obj, data)
    session.commit()
    session.refresh(obj)
    return obj


@router.delete("/db-schema-configs/{config_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_db_schema_config(config_id: int, session: Session = Depends(get_session)):
    obj = session.get(DBSchemaConfigORM, config_id)
    if not obj:
        raise HTTPException(status_code=404, detail="DB schema config not found")
    session.delete(obj)
    session.commit()


# ---------------------------------------------------------------------------
# User Management CRUD (admin manages users)
# ---------------------------------------------------------------------------

@router.post("/users", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def create_user(data: UserCreate, session: Session = Depends(get_session)):
    obj = UserORM(
        username=data.username,
        password_hash=hash_password(data.password),
        email=data.email,
        role=data.role,
    )
    session.add(obj)
    session.commit()
    session.refresh(obj)
    return obj


@router.get("/users", response_model=List[UserResponse])
def list_users(session: Session = Depends(get_session)):
    return session.query(UserORM).all()


@router.get("/users/{user_id}", response_model=UserResponse)
def get_user(user_id: int, session: Session = Depends(get_session)):
    obj = session.get(UserORM, user_id)
    if not obj:
        raise HTTPException(status_code=404, detail="User not found")
    return obj


@router.put("/users/{user_id}", response_model=UserResponse)
def update_user(user_id: int, data: UserUpdate, session: Session = Depends(get_session)):
    obj = session.get(UserORM, user_id)
    if not obj:
        raise HTTPException(status_code=404, detail="User not found")
    update_data = data.model_dump(exclude_unset=True)
    if "password" in update_data:
        obj.password_hash = hash_password(update_data.pop("password"))
    for field_name, value in update_data.items():
        setattr(obj, field_name, value)
    session.commit()
    session.refresh(obj)
    return obj


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user(user_id: int, session: Session = Depends(get_session)):
    obj = session.get(UserORM, user_id)
    if not obj:
        raise HTTPException(status_code=404, detail="User not found")
    session.delete(obj)
    session.commit()


# ---------------------------------------------------------------------------
# Agent CRUD
# ---------------------------------------------------------------------------

@router.post("/agents", response_model=AgentResponse, status_code=status.HTTP_201_CREATED)
def create_agent(data: AgentCreate, session: Session = Depends(get_session)):
    obj = AgentORM(**data.model_dump())
    session.add(obj)
    session.commit()
    session.refresh(obj)
    # A new agent with ZERO analysis rules would make every comparison pass
    # vacuously and leave the report's Policy section empty. Give it a sensible
    # default preset up front so "select the agent" already carries limits;
    # operators can tune or swap the preset afterwards. Best-effort — a preset
    # failure must never block agent creation.
    try:
        n = apply_preset(session, obj.id, "standard")
        logger.info("auto-applied 'standard' rule preset (%s rules) to new agent %s", n, obj.id)
    except Exception as e:  # noqa: BLE001 — creation must not fail on rules
        logger.warning("could not auto-apply default rule preset to new agent %s: %s", obj.id, e)
        session.rollback()
    session.refresh(obj)
    return obj


@router.get("/agents", response_model=List[AgentResponse])
def list_agents(session: Session = Depends(get_session)):
    return session.query(AgentORM).all()


@router.get("/agents/{agent_id}", response_model=AgentResponse)
def get_agent(agent_id: int, session: Session = Depends(get_session)):
    obj = session.get(AgentORM, agent_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Agent not found")
    return obj


@router.put("/agents/{agent_id}", response_model=AgentResponse)
def update_agent(agent_id: int, data: AgentUpdate, session: Session = Depends(get_session)):
    obj = session.get(AgentORM, agent_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Agent not found")
    _apply_update(obj, data)
    session.commit()
    session.refresh(obj)
    return obj


@router.delete("/agents/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_agent(agent_id: int, session: Session = Depends(get_session)):
    obj = session.get(AgentORM, agent_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Agent not found")
    session.delete(obj)
    session.commit()


# ---------------------------------------------------------------------------
# Analysis Rules (nested under agent)
# ---------------------------------------------------------------------------

@router.get("/agents/{agent_id}/rules", response_model=List[AnalysisRuleResponse])
def list_agent_rules(agent_id: int, session: Session = Depends(get_session)):
    if not session.get(AgentORM, agent_id):
        raise HTTPException(status_code=404, detail="Agent not found")
    return session.query(AnalysisRuleORM).filter(
        AnalysisRuleORM.agent_id == agent_id
    ).all()


@router.post("/agents/{agent_id}/rules", response_model=AnalysisRuleResponse, status_code=status.HTTP_201_CREATED)
def create_agent_rule(agent_id: int, data: AnalysisRuleCreate, session: Session = Depends(get_session)):
    if not session.get(AgentORM, agent_id):
        raise HTTPException(status_code=404, detail="Agent not found")
    if data.rule_template_key not in RULE_TEMPLATES:
        raise HTTPException(status_code=400, detail=f"Unknown rule template: {data.rule_template_key}")
    obj = AnalysisRuleORM(agent_id=agent_id, **data.model_dump())
    session.add(obj)
    session.commit()
    session.refresh(obj)
    return obj


@router.put("/agent-rules/{rule_id}", response_model=AnalysisRuleResponse)
def update_agent_rule(rule_id: int, data: AnalysisRuleUpdate, session: Session = Depends(get_session)):
    obj = session.get(AnalysisRuleORM, rule_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Analysis rule not found")
    _apply_update(obj, data)
    session.commit()
    session.refresh(obj)
    return obj


@router.delete("/agent-rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_agent_rule(rule_id: int, session: Session = Depends(get_session)):
    obj = session.get(AnalysisRuleORM, rule_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Analysis rule not found")
    session.delete(obj)
    session.commit()


# ---------------------------------------------------------------------------
# Agent Detection Rules
# ---------------------------------------------------------------------------

@router.get("/agents/{agent_id}/detection-rules", response_model=List[AgentDetectionRuleResponse])
def list_detection_rules(agent_id: int, session: Session = Depends(get_session)):
    agent = session.get(AgentORM, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    return session.query(AgentDetectionRuleORM).filter(
        AgentDetectionRuleORM.agent_id == agent_id,
    ).all()


@router.post("/agents/{agent_id}/detection-rules", response_model=AgentDetectionRuleResponse, status_code=status.HTTP_201_CREATED)
def create_detection_rule(agent_id: int, data: AgentDetectionRuleCreate, session: Session = Depends(get_session)):
    agent = session.get(AgentORM, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if data.cmd_type not in ("bash", "powershell"):
        raise HTTPException(status_code=400, detail="cmd_type must be 'bash' or 'powershell'")
    rule = AgentDetectionRuleORM(
        agent_id=agent_id,
        os_regex=data.os_regex,
        cmd_type=data.cmd_type,
        service_regex=data.service_regex,
        version_cmd=data.version_cmd,
        monitored_directories=data.monitored_directories,
    )
    session.add(rule)
    session.commit()
    session.refresh(rule)
    return rule


@router.put("/agent-detection-rules/{rule_id}", response_model=AgentDetectionRuleResponse)
def update_detection_rule(rule_id: int, data: AgentDetectionRuleUpdate, session: Session = Depends(get_session)):
    rule = session.get(AgentDetectionRuleORM, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Detection rule not found")
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(rule, field, value)
    if rule.cmd_type not in ("bash", "powershell"):
        raise HTTPException(status_code=400, detail="cmd_type must be 'bash' or 'powershell'")
    session.commit()
    session.refresh(rule)
    return rule


@router.delete("/agent-detection-rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_detection_rule(rule_id: int, session: Session = Depends(get_session)):
    rule = session.get(AgentDetectionRuleORM, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Detection rule not found")
    session.delete(rule)
    session.commit()


# ---------------------------------------------------------------------------
# Preset Application
# ---------------------------------------------------------------------------

@router.post("/agents/{agent_id}/apply-preset", response_model=dict)
def apply_agent_preset(agent_id: int, data: ApplyPresetRequest, session: Session = Depends(get_session)):
    if not session.get(AgentORM, agent_id):
        raise HTTPException(status_code=404, detail="Agent not found")
    count = apply_preset(session, agent_id, data.preset_key)
    return {"message": f"Applied {data.preset_key} preset: {count} rules created"}


# ---------------------------------------------------------------------------
# Rule Templates & Presets (read-only catalog)
# ---------------------------------------------------------------------------

@router.get("/rule-templates", response_model=List[RuleTemplateResponse])
def list_rule_templates():
    return [
        RuleTemplateResponse(
            key=t.key, name=t.name, category=t.category,
            description=t.description, data_source=t.data_source,
            metric=t.metric, statistic=t.statistic,
            comparison_mode=t.comparison_mode, operator=t.operator,
            unit=t.unit, default_threshold=t.default_threshold,
        )
        for t in RULE_TEMPLATES.values()
    ]


@router.get("/rule-presets", response_model=List[RulePresetResponse])
def list_rule_presets():
    return [
        RulePresetResponse(
            key=p.key, name=p.name, description=p.description,
            rules=[{"template_key": r.template_key, "threshold": r.threshold, "severity": r.severity}
                   for r in p.rules],
        )
        for p in RULE_PRESETS.values()
    ]


# ---------------------------------------------------------------------------
# Scenario-Agent Linkage
# ---------------------------------------------------------------------------

@router.get("/scenarios/{scenario_id}/agents", response_model=List[AgentResponse])
def list_scenario_agents(scenario_id: int, session: Session = Depends(get_session)):
    scenario = session.get(ScenarioORM, scenario_id)
    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")
    links = session.query(ScenarioAgentORM).filter(
        ScenarioAgentORM.scenario_id == scenario_id
    ).all()
    agent_ids = [link.agent_id for link in links]
    if not agent_ids:
        return []
    return session.query(AgentORM).filter(AgentORM.id.in_(agent_ids)).all()


@router.post("/scenarios/{scenario_id}/agents/{agent_id}", status_code=status.HTTP_201_CREATED)
def link_scenario_agent(scenario_id: int, agent_id: int, session: Session = Depends(get_session)):
    if not session.get(ScenarioORM, scenario_id):
        raise HTTPException(status_code=404, detail="Scenario not found")
    if not session.get(AgentORM, agent_id):
        raise HTTPException(status_code=404, detail="Agent not found")
    existing = session.query(ScenarioAgentORM).filter(
        ScenarioAgentORM.scenario_id == scenario_id,
        ScenarioAgentORM.agent_id == agent_id,
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="Agent already linked to scenario")
    session.add(ScenarioAgentORM(scenario_id=scenario_id, agent_id=agent_id))
    session.commit()
    return {"message": "Agent linked to scenario"}


@router.delete("/scenarios/{scenario_id}/agents/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
def unlink_scenario_agent(scenario_id: int, agent_id: int, session: Session = Depends(get_session)):
    link = session.query(ScenarioAgentORM).filter(
        ScenarioAgentORM.scenario_id == scenario_id,
        ScenarioAgentORM.agent_id == agent_id,
    ).first()
    if not link:
        raise HTTPException(status_code=404, detail="Agent-scenario link not found")
    session.delete(link)
    session.commit()


# ---------------------------------------------------------------------------
# Subgroup Definition CRUD
# ---------------------------------------------------------------------------

def _build_subgroup_response(sg_def, session):
    """Build SubgroupDefinitionResponse with agent names."""
    agents = []
    for sa in sg_def.agents:
        agent = session.get(AgentORM, sa.agent_id)
        agents.append({
            "id": sa.id,
            "agent_id": sa.agent_id,
            "agent_name": agent.name if agent else None,
        })
    return {
        "id": sg_def.id,
        "name": sg_def.name,
        "description": sg_def.description,
        "agents": agents,
        "created_at": sg_def.created_at,
    }


@router.post("/subgroup-definitions", response_model=SubgroupDefinitionResponse, status_code=status.HTTP_201_CREATED)
def create_subgroup_definition(data: SubgroupDefinitionCreate, session: Session = Depends(get_session)):
    sg_def = SubgroupDefinitionORM(name=data.name, description=data.description)
    session.add(sg_def)
    session.flush()
    for aid in data.agent_ids:
        agent = session.get(AgentORM, aid)
        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent {aid} not found")
        session.add(SubgroupAgentORM(subgroup_def_id=sg_def.id, agent_id=aid))
    session.commit()
    session.refresh(sg_def)
    return _build_subgroup_response(sg_def, session)


@router.get("/subgroup-definitions", response_model=List[SubgroupDefinitionResponse])
def list_subgroup_definitions(session: Session = Depends(get_session)):
    defs = session.query(SubgroupDefinitionORM).order_by(SubgroupDefinitionORM.name).all()
    return [_build_subgroup_response(d, session) for d in defs]


@router.get("/subgroup-definitions/{sg_id}", response_model=SubgroupDefinitionResponse)
def get_subgroup_definition(sg_id: int, session: Session = Depends(get_session)):
    sg_def = session.get(SubgroupDefinitionORM, sg_id)
    if not sg_def:
        raise HTTPException(status_code=404, detail="Subgroup definition not found")
    return _build_subgroup_response(sg_def, session)


@router.put("/subgroup-definitions/{sg_id}", response_model=SubgroupDefinitionResponse)
def update_subgroup_definition(sg_id: int, data: SubgroupDefinitionUpdate, session: Session = Depends(get_session)):
    sg_def = session.get(SubgroupDefinitionORM, sg_id)
    if not sg_def:
        raise HTTPException(status_code=404, detail="Subgroup definition not found")
    if data.name is not None:
        sg_def.name = data.name
    if data.description is not None:
        sg_def.description = data.description
    if data.agent_ids is not None:
        # Replace all agent links
        session.query(SubgroupAgentORM).filter(
            SubgroupAgentORM.subgroup_def_id == sg_id,
        ).delete()
        for aid in data.agent_ids:
            agent = session.get(AgentORM, aid)
            if not agent:
                raise HTTPException(status_code=404, detail=f"Agent {aid} not found")
            session.add(SubgroupAgentORM(subgroup_def_id=sg_id, agent_id=aid))
    session.commit()
    session.refresh(sg_def)
    return _build_subgroup_response(sg_def, session)


@router.delete("/subgroup-definitions/{sg_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_subgroup_definition(sg_id: int, session: Session = Depends(get_session)):
    sg_def = session.get(SubgroupDefinitionORM, sg_id)
    if not sg_def:
        raise HTTPException(status_code=404, detail="Subgroup definition not found")
    session.delete(sg_def)
    session.commit()


# ===========================================================================
# Test Drafts (wizard auto-save / resume)
# ===========================================================================

@router.post("/test-drafts", response_model=TestDraftResponse, status_code=status.HTTP_201_CREATED)
def create_test_draft(data: TestDraftCreate, session: Session = Depends(get_session)):
    draft = TestDraftORM(
        name=data.name,
        lab_id=data.lab_id,
        current_step=data.current_step,
        draft_data=data.draft_data,
    )
    session.add(draft)
    session.commit()
    session.refresh(draft)
    return draft


@router.get("/test-drafts", response_model=List[TestDraftResponse])
def list_test_drafts(session: Session = Depends(get_session)):
    return session.query(TestDraftORM).order_by(TestDraftORM.updated_at.desc()).all()


@router.get("/test-drafts/{draft_id}", response_model=TestDraftResponse)
def get_test_draft(draft_id: int, session: Session = Depends(get_session)):
    draft = session.get(TestDraftORM, draft_id)
    if not draft:
        raise HTTPException(status_code=404, detail="Test draft not found")
    return draft


@router.put("/test-drafts/{draft_id}", response_model=TestDraftResponse)
def update_test_draft(draft_id: int, data: TestDraftUpdate, session: Session = Depends(get_session)):
    draft = session.get(TestDraftORM, draft_id)
    if not draft:
        raise HTTPException(status_code=404, detail="Test draft not found")
    if data.name is not None:
        draft.name = data.name
    if data.lab_id is not None:
        draft.lab_id = data.lab_id
    if data.current_step is not None:
        draft.current_step = data.current_step
    if data.draft_data is not None:
        draft.draft_data = data.draft_data
    session.commit()
    session.refresh(draft)
    return draft


@router.delete("/test-drafts/{draft_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_test_draft(draft_id: int, session: Session = Depends(get_session)):
    draft = session.get(TestDraftORM, draft_id)
    if not draft:
        raise HTTPException(status_code=404, detail="Test draft not found")
    session.delete(draft)
    session.commit()


# ---------------------------------------------------------------------------
# Agent Installers CRUD (GROUPED_TEST_DESIGN.md section 2.1)
# ---------------------------------------------------------------------------

def _validate_installer_sections(singletime_setup, live_action, post_run_step=None,
                                 install_command=None, uninstall_command=None,
                                 agent_startup=None) -> None:
    """Validate install/uninstall command lists + SingleTime Setup / Agent Startup
    / Live Action / Post-Test Report configs; 400 on bad shape.
    install_command/uninstall_command are validated only when supplied
    (None = leave existing unchanged on update)."""
    from orchestrator.core.agent_installer_runner import (
        CommandValidationError, validate_live_action, validate_singletime_setup,
        validate_post_run_step, validate_command_list, validate_agent_startup,
    )
    try:
        if install_command is not None:
            validate_command_list(install_command)
        validate_command_list(uninstall_command)
        validate_singletime_setup(singletime_setup)
        validate_agent_startup(agent_startup)
        validate_live_action(live_action)
        validate_post_run_step(post_run_step)
    except CommandValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _agent_parameter_store():
    """Build the file-backed per-agent parameter store (sibling of creds)."""
    import os
    from orchestrator.config.agent_parameters import (
        AgentParameterStore, default_store_path,
    )
    config_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))))),
        "config", "orchestrator.yaml")
    cred_path = os.path.join(os.path.dirname(config_path), "credentials.json")
    return AgentParameterStore(default_store_path(cred_path))


@router.get("/agents/{agent_id}/parameters")
def get_agent_parameters(agent_id: int, session: Session = Depends(get_session)):
    """Per-agent parameter dictionary, masked: secret values are never
    returned (datavalue=null + has_value flag)."""
    from orchestrator.models.orm import AgentORM
    if not session.get(AgentORM, agent_id):
        raise HTTPException(status_code=404, detail="Agent not found")
    return {"agent_id": agent_id, "parameters": _agent_parameter_store().read_masked(agent_id)}


@router.put("/agents/{agent_id}/parameters")
def put_agent_parameters(
    agent_id: int,
    data: AgentParametersWrite,
    session: Session = Depends(get_session),
):
    """Replace an agent's parameter dictionary. Write-only secrets: a secret
    param with a blank datavalue keeps its stored value."""
    from orchestrator.config.agent_parameters import AgentParameterError
    from orchestrator.models.orm import AgentORM
    if not session.get(AgentORM, agent_id):
        raise HTTPException(status_code=404, detail="Agent not found")
    incoming = [p.model_dump() for p in data.parameters]
    try:
        masked = _agent_parameter_store().write(agent_id, incoming)
    except AgentParameterError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"agent_id": agent_id, "parameters": masked}


def _iso(dt) -> Optional[str]:
    """Normalize a date_of_move (datetime or ISO string) to an ISO string for
    JSON storage. None stays None."""
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return dt.isoformat()
    return str(dt)


def _parse_dt(val) -> Optional[datetime]:
    if val is None or isinstance(val, datetime):
        return val
    try:
        return datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    except ValueError:
        return None


def _set_active_from_entry(obj, entry: Dict[str, Any]) -> None:
    """Mirror a version-history entry's package fields into the installer's
    ACTIVE top-level columns (which the install flow reads)."""
    obj.package_version = entry.get("version")
    obj.agent_package_url = entry.get("agent_package_url")
    obj.agent_package_download_command = entry.get("agent_package_download_command")
    obj.agent_package_extraction_path = entry.get("agent_package_extraction_path")
    obj.agent_package_extraction_command = entry.get("agent_package_extraction_command")
    obj.package_version_moved_at = _parse_dt(entry.get("date_of_move"))


def _apply_version_history(obj, history, active_label) -> None:
    """Store the version history (auto-stamping date_of_move on new entries)
    and set the active columns from the entry whose version == active_label
    (falling back to the last entry). When no history is supplied, lazily seed
    a single entry from the installer's current package fields so nothing is
    lost for legacy installers."""
    now = datetime.utcnow()
    if history:
        norm: List[Dict[str, Any]] = []
        for raw in history:
            e = dict(raw)
            e["date_of_move"] = _iso(e.get("date_of_move")) or now.isoformat()
            norm.append(e)
        obj.package_version_history = norm
        active = None
        if active_label:
            active = next((e for e in norm if e.get("version") == active_label), None)
        if active is None:
            active = norm[-1]
        _set_active_from_entry(obj, active)
    else:
        label = active_label or obj.package_version or "v1"
        entry = {
            "version": label,
            "agent_package_url": obj.agent_package_url,
            "agent_package_download_command": obj.agent_package_download_command,
            "agent_package_extraction_path": obj.agent_package_extraction_path,
            "agent_package_extraction_command": obj.agent_package_extraction_command,
            "date_of_move": now.isoformat(),
        }
        obj.package_version_history = [entry]
        obj.package_version = label
        obj.package_version_moved_at = now


@router.post(
    "/agent-installers",
    response_model=AgentInstallerResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_agent_installer(
    data: AgentInstallerCreate, session: Session = Depends(get_session),
):
    _validate_installer_sections(data.singletime_setup, data.live_action, data.post_run_step,
                                 install_command=data.install_command,
                                 uninstall_command=data.uninstall_command,
                                 agent_startup=data.agent_startup)
    payload = data.model_dump()
    history = payload.pop("package_version_history", None)
    active_label = payload.pop("package_version", None)
    obj = AgentInstallerORM(**payload)
    _apply_version_history(obj, history, active_label)
    session.add(obj)
    session.commit()
    session.refresh(obj)
    return obj


@router.get("/agent-installers", response_model=List[AgentInstallerResponse])
def list_agent_installers(
    agent_id: Optional[int] = None,
    session: Session = Depends(get_session),
):
    q = session.query(AgentInstallerORM)
    if agent_id is not None:
        q = q.filter(AgentInstallerORM.agent_id == agent_id)
    return q.all()


@router.get("/agent-installers/{installer_id}", response_model=AgentInstallerResponse)
def get_agent_installer(installer_id: int, session: Session = Depends(get_session)):
    obj = session.get(AgentInstallerORM, installer_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Agent installer not found")
    return obj


@router.put("/agent-installers/{installer_id}", response_model=AgentInstallerResponse)
def update_agent_installer(
    installer_id: int,
    data: AgentInstallerUpdate,
    session: Session = Depends(get_session),
):
    obj = session.get(AgentInstallerORM, installer_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Agent installer not found")
    # Validate the merged (incoming-or-existing) section configs.
    st = data.singletime_setup if data.singletime_setup is not None else obj.singletime_setup
    la = data.live_action if data.live_action is not None else obj.live_action
    pr = data.post_run_step if data.post_run_step is not None else obj.post_run_step
    ic = data.install_command if data.install_command is not None else obj.install_command
    uc = data.uninstall_command if data.uninstall_command is not None else obj.uninstall_command
    su = data.agent_startup if data.agent_startup is not None else obj.agent_startup
    _validate_installer_sections(st, la, pr, install_command=ic, uninstall_command=uc,
                                 agent_startup=su)
    # Version fields are handled separately (date stamping + active sync + JSON
    # serialization), so keep them out of the generic field copy.
    data_dict = data.model_dump(exclude_unset=True)
    hist_provided = "package_version_history" in data_dict
    label_provided = "package_version" in data_dict
    history = data_dict.pop("package_version_history", None)
    active_label = data_dict.pop("package_version", None)
    for field_name, value in data_dict.items():
        setattr(obj, field_name, value)
    if hist_provided or label_provided:
        _apply_version_history(
            obj,
            history if hist_provided else obj.package_version_history,
            active_label if label_provided else obj.package_version,
        )
    session.commit()
    session.refresh(obj)
    return obj


@router.post(
    "/agent-installers/{installer_id}/activate-version",
    response_model=AgentInstallerResponse,
)
def activate_installer_version(
    installer_id: int,
    body: AgentInstallerActivateVersion,
    session: Session = Depends(get_session),
):
    """Switch the active package version to an existing history entry — the
    next test installs that build."""
    obj = session.get(AgentInstallerORM, installer_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Agent installer not found")
    hist = obj.package_version_history or []
    entry = next((e for e in hist if e.get("version") == body.version), None)
    if entry is None:
        raise HTTPException(
            status_code=404,
            detail=f"version {body.version!r} not in package_version_history",
        )
    _set_active_from_entry(obj, entry)
    session.commit()
    session.refresh(obj)
    return obj


@router.delete(
    "/agent-installers/{installer_id}", status_code=status.HTTP_204_NO_CONTENT,
)
def delete_agent_installer(installer_id: int, session: Session = Depends(get_session)):
    obj = session.get(AgentInstallerORM, installer_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Agent installer not found")
    session.delete(obj)
    session.commit()


# ---------------------------------------------------------------------------
# Test Batches (GROUPED_TEST_DESIGN.md sections 2.2-2.4, 9)
# ---------------------------------------------------------------------------

_BATCH_TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
_BATCH_LOG_ROOT = Path("artifacts") / "batch_logs"


def _agents_in_sets(session, agent_set_ids) -> List[int]:
    """Distinct agent ids across the given agent sets."""
    from orchestrator.models.orm import SubgroupAgentORM
    if not agent_set_ids:
        return []
    rows = (session.query(SubgroupAgentORM)
            .filter(SubgroupAgentORM.subgroup_def_id.in_(agent_set_ids)).all())
    return sorted({r.agent_id for r in rows})


def _resolve_batch_main_agent(session, agent_set_ids, requested) -> Optional[int]:
    """Pick the grouped test's primary agent. If the caller specified one, it
    must be an agent present in the chosen sets; otherwise default to any agent
    in those sets so the comparison join key is never NULL for new batches."""
    ids = _agents_in_sets(session, agent_set_ids)
    if requested is not None:
        if requested not in ids:
            raise HTTPException(
                status_code=400,
                detail=(f"main_agent_id {requested} is not an agent in the "
                        f"selected agent sets {ids}"),
            )
        return requested
    return ids[0] if ids else None


@router.post(
    "/test-batches",
    response_model=TestBatchResponse,
    status_code=status.HTTP_201_CREATED,
)
def submit_test_batch(
    data: TestBatchSubmitRequest, session: Session = Depends(get_session),
):
    errors = run_precheck(session, data)
    if errors:
        raise HTTPException(
            status_code=400,
            detail={"errors": [e.model_dump() for e in errors]},
        )

    main_agent_id = _resolve_batch_main_agent(
        session, data.agent_set_ids, data.main_agent_id,
    )

    # Optional load-profile subset: every id must be a load profile of the
    # parent OS baseline (children compare against stored base data, so only
    # profiles the base actually has are valid). None/empty => all (back-compat).
    load_profile_ids = data.load_profile_ids or None
    if load_profile_ids:
        from orchestrator.models.orm import BaselineTestRunLoadProfileORM
        parent_lp_ids = {
            row.load_profile_id
            for row in session.query(BaselineTestRunLoadProfileORM).filter(
                BaselineTestRunLoadProfileORM.baseline_test_run_id
                == data.os_parent_test_id,
            ).all()
        }
        bad = sorted(set(load_profile_ids) - parent_lp_ids)
        if bad:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"load_profile_ids {bad} are not load profiles of the "
                    f"parent OS baseline #{data.os_parent_test_id}"
                ),
            )

    batch = TestBatchORM(
        name=data.name,
        description=data.description,
        lab_id=data.lab_id,
        os_parent_test_id=data.os_parent_test_id,
        os_baseline_snapshot_name=data.os_baseline_snapshot_name,
        server_ids=data.server_ids,
        agent_set_ids=data.agent_set_ids,
        load_profile_ids=load_profile_ids,
        main_agent_id=main_agent_id,
        status="pending",
    )
    session.add(batch)
    session.flush()  # populate batch.id for FK below

    for server_id in data.server_ids:
        for agent_set_id in data.agent_set_ids:
            session.add(TestBatchServerSnapshotStatusORM(
                batch_id=batch.id,
                server_id=server_id,
                agent_set_id=agent_set_id,
                status="pending",
            ))

    session.commit()
    session.refresh(batch)
    threading.Thread(
        target=run_phase_a, args=(batch.id,), daemon=True,
        name=f"phase_a_batch_{batch.id}",
    ).start()
    return batch


@router.get("/test-batches", response_model=List[TestBatchResponse])
def list_test_batches(
    lab_id: Optional[int] = None,
    status_filter: Optional[str] = None,
    session: Session = Depends(get_session),
):
    q = session.query(TestBatchORM)
    if lab_id is not None:
        q = q.filter(TestBatchORM.lab_id == lab_id)
    if status_filter is not None:
        q = q.filter(TestBatchORM.status == status_filter)
    return q.order_by(TestBatchORM.created_at.desc()).all()


@router.get("/test-batches/{batch_id}", response_model=TestBatchDetailResponse)
def get_test_batch(batch_id: int, session: Session = Depends(get_session)):
    batch = session.get(TestBatchORM, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Test batch not found")
    statuses = (
        session.query(TestBatchServerSnapshotStatusORM)
        .filter(TestBatchServerSnapshotStatusORM.batch_id == batch_id)
        .all()
    )
    children = (
        session.query(TestBatchChildRunORM)
        .filter(TestBatchChildRunORM.batch_id == batch_id)
        .order_by(TestBatchChildRunORM.execution_order)
        .all()
    )
    return TestBatchDetailResponse(
        batch=TestBatchResponse.model_validate(batch),
        snapshot_statuses=[
            TestBatchSnapshotStatusResponse.model_validate(s) for s in statuses
        ],
        child_runs=[
            TestBatchChildRunResponse.model_validate(c) for c in children
        ],
    )


@router.post(
    "/test-batches/{batch_id}/create-tests",
    response_model=TestBatchDetailResponse,
)
def create_test_batch_children(
    batch_id: int, session: Session = Depends(get_session),
):
    """Phase B trigger. Creates child baseline test runs for a batch
    that finished Phase A. Idempotent when already 'ready' (returns
    current state). Transitions 'creating_tests' -> 'ready', or
    -> 'failed' on error.
    """
    batch = session.get(TestBatchORM, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Test batch not found")

    if batch.status == "ready":
        pass  # idempotent: fall through to return current detail
    elif batch.status != "creating_tests":
        raise HTTPException(
            status_code=400,
            detail=(
                f"Batch is in status '{batch.status}'; Phase B requires "
                f"'creating_tests'"
            ),
        )
    else:
        try:
            run_phase_b(session, batch_id)
        except Exception as e:
            session.rollback()
            batch = session.get(TestBatchORM, batch_id)
            batch.status = "failed"
            batch.failure_reason = f"phase B failed: {e}"
            batch.completed_at = datetime.utcnow()
            session.commit()
            raise HTTPException(
                status_code=500, detail=f"Phase B failed: {e}",
            )
        batch.status = "ready"
        session.commit()

    statuses = (
        session.query(TestBatchServerSnapshotStatusORM)
        .filter(TestBatchServerSnapshotStatusORM.batch_id == batch_id)
        .all()
    )
    children = (
        session.query(TestBatchChildRunORM)
        .filter(TestBatchChildRunORM.batch_id == batch_id)
        .order_by(TestBatchChildRunORM.execution_order)
        .all()
    )
    return TestBatchDetailResponse(
        batch=TestBatchResponse.model_validate(batch),
        snapshot_statuses=[
            TestBatchSnapshotStatusResponse.model_validate(s) for s in statuses
        ],
        child_runs=[
            TestBatchChildRunResponse.model_validate(c) for c in children
        ],
    )


@router.post(
    "/test-batches/{batch_id}/retry-snapshots",
    response_model=TestBatchResponse,
)
def retry_test_batch_snapshots(
    batch_id: int, session: Session = Depends(get_session),
):
    """Phase A retry for a batch that failed during snapshot creation.

    Strict preconditions (differentiates from Phase C /resume flow):
      * batch.status == 'failed'
      * zero child runs exist (Phase B has not created any)
      * at least one server_snapshot_status row is not 'completed'
    Actions:
      * Reset non-completed snapshot rows to 'pending' (clear timings,
        failure_reason, snapshot_id, current_agent_id).
      * Delete agent_step_status rows for those non-completed slots so
        the UI drill-down does not carry stale state.
      * batch.status = 'pending', clear failure_reason + completed_at.
      * Re-spawn run_phase_a worker thread.
    Already-completed slots are preserved; the worker skips them.
    """
    batch = session.get(TestBatchORM, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Test batch not found")
    if batch.status != "failed":
        raise HTTPException(
            status_code=400,
            detail=(
                f"Batch is in status '{batch.status}'; /retry-snapshots "
                "requires 'failed'"
            ),
        )
    child_count = (
        session.query(TestBatchChildRunORM)
        .filter(TestBatchChildRunORM.batch_id == batch_id)
        .count()
    )
    if child_count > 0:
        raise HTTPException(
            status_code=400,
            detail=(
                "Batch has child test runs - Phase A already succeeded. "
                "Use /baseline-test-runs/{id}/retry + /test-batches/{id}/"
                "resume for Phase C recovery."
            ),
        )
    pending_slots = (
        session.query(TestBatchServerSnapshotStatusORM)
        .filter(
            TestBatchServerSnapshotStatusORM.batch_id == batch_id,
            TestBatchServerSnapshotStatusORM.status != "completed",
        )
        .all()
    )
    if not pending_slots:
        raise HTTPException(
            status_code=400,
            detail="No non-completed snapshot slots to retry",
        )

    now = datetime.utcnow()
    for row in pending_slots:
        session.query(TestBatchAgentStepStatusORM).filter(
            TestBatchAgentStepStatusORM.batch_id == batch_id,
            TestBatchAgentStepStatusORM.server_id == row.server_id,
            TestBatchAgentStepStatusORM.agent_set_id == row.agent_set_id,
        ).delete(synchronize_session=False)
        row.status = "pending"
        row.started_at = None
        row.completed_at = None
        row.failure_reason = None
        row.snapshot_id = None
        row.current_agent_id = None

    batch.status = "pending"
    batch.failure_reason = None
    batch.completed_at = None
    session.commit()
    session.refresh(batch)

    threading.Thread(
        target=run_phase_a, args=(batch.id,), daemon=True,
        name=f"phase_a_retry_batch_{batch.id}",
    ).start()
    logger.info(
        "batch %s phase A retry spawned (reset %d slot(s), retried at %s)",
        batch.id, len(pending_slots), now.isoformat(),
    )
    return batch


@router.post(
    "/test-batches/{batch_id}/run",
    response_model=TestBatchResponse,
)
def run_test_batch(
    batch_id: int, session: Session = Depends(get_session),
):
    """Phase C trigger. Executes child baseline test runs serially.
    Requires batch.status == 'ready'. Stop-on-first-failure.
    """
    batch = session.get(TestBatchORM, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Test batch not found")
    if batch.status != "ready":
        raise HTTPException(
            status_code=400,
            detail=f"Batch is in status '{batch.status}'; /run requires 'ready'",
        )

    batch.status = "running"
    batch.started_at = batch.started_at or datetime.utcnow()
    session.commit()
    session.refresh(batch)

    threading.Thread(
        target=run_phase_c, args=(batch.id, 1), daemon=True,
        name=f"phase_c_batch_{batch.id}",
    ).start()
    return batch


@router.post(
    "/test-batches/{batch_id}/resume",
    response_model=TestBatchResponse,
)
def resume_test_batch(
    batch_id: int, session: Session = Depends(get_session),
):
    """Resume a failed batch. Requires the first non-completed child
    to be in state 'completed' (admin already retried it out-of-band).
    Picks up Phase C from the next child.
    """
    from orchestrator.models.orm import BaselineTestRunORM
    from orchestrator.models.enums import BaselineTestState

    batch = session.get(TestBatchORM, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Test batch not found")
    if batch.status != "failed":
        raise HTTPException(
            status_code=400,
            detail=(
                f"Batch is in status '{batch.status}'; /resume requires 'failed'"
            ),
        )

    children = (
        session.query(TestBatchChildRunORM)
        .filter(TestBatchChildRunORM.batch_id == batch_id)
        .order_by(TestBatchChildRunORM.execution_order)
        .all()
    )
    if not children:
        raise HTTPException(
            status_code=400, detail="Batch has no child runs to resume",
        )

    next_order = None
    for child in children:
        run = session.get(BaselineTestRunORM, child.baseline_test_run_id)
        if run.state == BaselineTestState.completed:
            continue
        # First non-completed child.
        if run.state == BaselineTestState.created:
            next_order = child.execution_order
            break
        raise HTTPException(
            status_code=400,
            detail=(
                f"Child {run.id} ({child.agent_set_name}) is in state "
                f"'{run.state.value}' - retry it via "
                f"POST /baseline-test-runs/{run.id}/retry first, then resume"
            ),
        )

    if next_order is None:
        # Every child already completed -> flip batch to completed.
        batch.status = "completed"
        batch.failure_reason = None
        batch.completed_at = datetime.utcnow()
        session.commit()
        session.refresh(batch)
        return batch

    batch.status = "running"
    batch.failure_reason = None
    batch.completed_at = None
    session.commit()
    session.refresh(batch)

    threading.Thread(
        target=run_phase_c, args=(batch.id, next_order), daemon=True,
        name=f"phase_c_batch_{batch.id}_resume",
    ).start()
    return batch


@router.get("/test-batches/{batch_id}/logs", response_model=List[TestBatchLogEntry])
def list_test_batch_logs(batch_id: int, session: Session = Depends(get_session)):
    batch = session.get(TestBatchORM, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Test batch not found")
    batch_dir = _BATCH_LOG_ROOT / str(batch_id)
    if not batch_dir.exists():
        return []
    entries: List[TestBatchLogEntry] = []
    for path in batch_dir.rglob("*"):
        if path.is_file():
            entries.append(TestBatchLogEntry(
                path=str(path.relative_to(_BATCH_LOG_ROOT.parent)),
                size_bytes=path.stat().st_size,
            ))
    return entries


@router.get(
    "/test-batches/{batch_id}/agent-steps",
    response_model=List[TestBatchAgentStepResponse],
)
def list_test_batch_agent_steps(
    batch_id: int, session: Session = Depends(get_session),
):
    """Per-(server, agent_set, agent, step, attempt) drill-down for Phase 7 UI."""
    batch = session.get(TestBatchORM, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Test batch not found")
    rows = (
        session.query(TestBatchAgentStepStatusORM)
        .filter(TestBatchAgentStepStatusORM.batch_id == batch_id)
        .order_by(
            TestBatchAgentStepStatusORM.server_id,
            TestBatchAgentStepStatusORM.agent_set_id,
            TestBatchAgentStepStatusORM.agent_id,
            TestBatchAgentStepStatusORM.step,
            TestBatchAgentStepStatusORM.attempt,
        )
        .all()
    )
    return rows


@router.post("/test-batches/{batch_id}/delete-children")
def delete_test_batch_children(
    batch_id: int, session: Session = Depends(get_session),
):
    """Delete every child BaselineTestRunORM created by Phase B for this
    batch. Only deletes children still in state='created' — refuses if
    any child has started executing. Also drops the TestBatchChildRunORM
    junction rows. Safe to re-run Phase B afterwards (batch goes back
    to 'creating_tests' if it was 'ready')."""
    from orchestrator.models.orm import BaselineTestRunORM
    from orchestrator.models.enums import BaselineTestState

    batch = session.get(TestBatchORM, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Test batch not found")
    if batch.status == "running":
        raise HTTPException(
            status_code=409,
            detail="Refusing to delete children while batch is 'running'. Cancel first.",
        )

    links = (
        session.query(TestBatchChildRunORM)
        .filter(TestBatchChildRunORM.batch_id == batch_id)
        .all()
    )
    if not links:
        return {"batch_id": batch_id, "deleted": 0, "message": "No child runs to delete."}

    blocked = []
    for link in links:
        child = session.get(BaselineTestRunORM, link.baseline_test_run_id)
        if child and child.state != BaselineTestState.created:
            blocked.append({
                "child_id": child.id, "name": child.name,
                "state": child.state.value if hasattr(child.state, "value") else str(child.state),
            })
    if blocked:
        raise HTTPException(
            status_code=409,
            detail={
                "message": (
                    f"{len(blocked)} child run(s) have moved past 'created'. "
                    f"Cancel them individually first."
                ),
                "blocked": blocked,
            },
        )

    deleted = 0
    for link in links:
        child = session.get(BaselineTestRunORM, link.baseline_test_run_id)
        session.delete(link)
        if child is not None:
            session.delete(child)
            deleted += 1

    if batch.status == "ready":
        batch.status = "creating_tests"
        batch.completed_at = None
    session.commit()
    return {"batch_id": batch_id, "deleted": deleted}


@router.post("/test-batches/{batch_id}/delete-snapshots")
def delete_test_batch_snapshots(
    batch_id: int, session: Session = Depends(get_session),
):
    """Delete every per-(server, agent_set) snapshot taken by Phase A
    for this batch. Refuses if any child runs reference these snapshots.
    Resets each TBSSS row back to 'pending' so the batch can be re-run
    or cleanly cancelled."""
    from orchestrator.services.snapshot_manager import SnapshotManager
    from orchestrator import app as _app

    batch = session.get(TestBatchORM, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Test batch not found")
    if batch.status in ("generating_snapshots", "creating_tests", "running"):
        raise HTTPException(
            status_code=409,
            detail=f"Refusing to delete snapshots while batch is '{batch.status}'. Cancel first.",
        )

    children = (
        session.query(TestBatchChildRunORM)
        .filter(TestBatchChildRunORM.batch_id == batch_id)
        .all()
    )
    if children:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot delete snapshots: {len(children)} child test run(s) "
                f"already reference them. Delete child runs first."
            ),
        )

    rows = (
        session.query(TestBatchServerSnapshotStatusORM)
        .filter(TestBatchServerSnapshotStatusORM.batch_id == batch_id)
        .all()
    )

    lab = session.get(LabORM, batch.lab_id)
    snap_mgr = SnapshotManager(_app.credentials)

    deleted, skipped, failures = 0, 0, []
    for row in rows:
        if not row.snapshot_id:
            skipped += 1
            row.status = "pending"
            continue
        snap = session.get(SnapshotORM, row.snapshot_id)
        server = session.get(ServerORM, row.server_id)
        if snap is None or server is None:
            failures.append({
                "row_id": row.id,
                "reason": "snapshot or server row missing",
            })
            continue
        try:
            snap_mgr.delete_snapshot(session, server, lab, snap)
            row.snapshot_id = None
            row.status = "pending"
            row.completed_at = None
            row.failure_reason = None
            deleted += 1
        except Exception as e:
            failures.append({
                "row_id": row.id, "snapshot_id": snap.id,
                "snapshot_name": snap.name, "reason": str(e),
            })

    session.commit()
    return {
        "batch_id": batch_id,
        "deleted": deleted,
        "skipped_no_snapshot": skipped,
        "failed": failures,
    }


@router.delete("/test-batches/{batch_id}", status_code=status.HTTP_204_NO_CONTENT)
def cancel_test_batch(batch_id: int, session: Session = Depends(get_session)):
    batch = session.get(TestBatchORM, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Test batch not found")
    if batch.status in _BATCH_TERMINAL_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Batch already in terminal state '{batch.status}'",
        )
    batch.status = "cancelled"
    batch.completed_at = datetime.utcnow()
    session.commit()
