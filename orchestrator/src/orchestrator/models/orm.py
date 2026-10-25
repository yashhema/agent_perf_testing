"""SQLAlchemy ORM models for all 15 orchestrator entities.

Matches ORCHESTRATOR_DATABASE_SCHEMA.md exactly.
Uses dialect-agnostic types (JSON instead of JSONB) to support both
PostgreSQL and SQL Server backends.
"""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from orchestrator.models.database import Base
from orchestrator.models.enums import (
    AgentType,
    BaselineTargetState,
    BaselineTestState,
    BaselineTestType,
    BaselineType,
    DBType,
    DiskType,
    ExecutionMode,
    ExecutionStatus,
    FunctionalTestPhase,
    HypervisorType,
    OSFamily,
    RuleSeverity,
    RunMode,
    ServerInfraType,
    ServerRole,
    TemplateType,
    TestPhaseType,
    TestRunState,
    Verdict,
)


# ---------------------------------------------------------------------------
# 3.1 LabORM
# ---------------------------------------------------------------------------
class LabORM(Base):
    __tablename__ = "labs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False, unique=True)
    description = Column(Text, nullable=True)
    jmeter_package_grpid = Column(Integer, ForeignKey("package_groups.id"), nullable=False)
    emulator_package_grp_id = Column(Integer, ForeignKey("package_groups.id"), nullable=True)
    loadgen_snapshot_id = Column(Integer, ForeignKey("baselines.id"), nullable=False)
    hypervisor_type = Column(Enum(HypervisorType), nullable=False)
    hypervisor_manager_url = Column(String(512), nullable=False)
    hypervisor_manager_port = Column(Integer, nullable=False)
    execution_mode = Column(
        Enum(ExecutionMode), nullable=False, default=ExecutionMode.live_compare,
    )
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    # Relationships
    servers = relationship("ServerORM", back_populates="lab")
    scenarios = relationship("ScenarioORM", back_populates="lab")
    test_runs = relationship("TestRunORM", back_populates="lab")
    jmeter_package_group = relationship("PackageGroupORM", foreign_keys=[jmeter_package_grpid])
    emulator_package_group = relationship("PackageGroupORM", foreign_keys=[emulator_package_grp_id])
    loadgen_snapshot = relationship("BaselineORM", foreign_keys=[loadgen_snapshot_id])


# ---------------------------------------------------------------------------
# 3.2 HardwareProfileORM
# ---------------------------------------------------------------------------
class HardwareProfileORM(Base):
    __tablename__ = "hardware_profiles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False, unique=True)
    cpu_count = Column(Integer, nullable=False)
    cpu_model = Column(String(255), nullable=True)
    memory_gb = Column(Float, nullable=False)
    disk_type = Column(Enum(DiskType), nullable=False)
    disk_size_gb = Column(Float, nullable=False)
    nic_speed_mbps = Column(Integer, nullable=True)
    vendor = Column(String(255), nullable=True)

    # Relationships
    servers = relationship("ServerORM", back_populates="hardware_profile")


# ---------------------------------------------------------------------------
# 3.3 ServerORM
# ---------------------------------------------------------------------------
class ServerORM(Base):
    __tablename__ = "servers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    hostname = Column(String(255), nullable=False)
    ip_address = Column(String(45), nullable=False, unique=True)
    os_family = Column(Enum(OSFamily), nullable=False)
    os_vendor_family = Column(String(100), nullable=True)   # e.g., "ubuntu", "rhel", "windows"
    os_major_ver = Column(String(20), nullable=True)        # e.g., "22", "9", "2022"
    os_minor_ver = Column(String(20), nullable=True)        # e.g., "04", "3"
    lab_id = Column(Integer, ForeignKey("labs.id"), nullable=False)
    hardware_profile_id = Column(Integer, ForeignKey("hardware_profiles.id"), nullable=False)
    role = Column(Enum(ServerRole), nullable=False)
    server_infra_type = Column(Enum(ServerInfraType), nullable=False)
    server_infra_ref = Column(JSON, nullable=False)
    baseline_id = Column(Integer, ForeignKey("baselines.id"), nullable=True)
    db_type = Column(Enum(DBType), nullable=True)
    db_port = Column(Integer, nullable=True)
    db_name = Column(String(255), nullable=True)
    db_user = Column(String(255), nullable=True)
    db_password = Column(String(255), nullable=True)
    # Baseline-compare defaults (used when no per-test override)
    default_loadgen_id = Column(Integer, ForeignKey("servers.id"), nullable=True)
    default_partner_id = Column(Integer, ForeignKey("servers.id"), nullable=True)
    service_monitor_patterns = Column(JSON, nullable=True)
    # Override for the emulator's output_folders (where it creates files during
    # the test workload — CTE/PKWare and similar agents monitor these). If NULL,
    # orchestrator derives from agent_set AgentDetectionRuleORM.monitored_directories.
    # Request-level override on BaselineTestRunTargetORM.output_folders still wins.
    output_folders = Column(String(2000), nullable=True)  # comma-separated folder paths
    # Clean snapshot for reverting to known-good state (loadgens: pre-JMeter/emulator install)
    clean_snapshot_id = Column(Integer, ForeignKey("snapshots.id"), nullable=True)
    # Root/original OS snapshot for target servers (vSphere/Proxmox); groups originate from this
    root_snapshot_id = Column(Integer, ForeignKey("snapshots.id"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    # Relationships
    lab = relationship("LabORM", back_populates="servers")
    hardware_profile = relationship("HardwareProfileORM", back_populates="servers")
    baseline = relationship("BaselineORM", foreign_keys=[baseline_id])
    default_loadgen = relationship("ServerORM", foreign_keys=[default_loadgen_id], remote_side="ServerORM.id")
    default_partner = relationship("ServerORM", foreign_keys=[default_partner_id], remote_side="ServerORM.id")
    clean_snapshot = relationship("SnapshotORM", foreign_keys=[clean_snapshot_id])
    root_snapshot = relationship("SnapshotORM", foreign_keys=[root_snapshot_id])


# ---------------------------------------------------------------------------
# 3.4 BaselineORM
# ---------------------------------------------------------------------------
class BaselineORM(Base):
    __tablename__ = "baselines"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)
    os_family = Column(Enum(OSFamily), nullable=False)
    os_vendor_family = Column(String(100), nullable=False)
    os_major_ver = Column(String(20), nullable=False)
    os_minor_ver = Column(String(20), nullable=True)
    os_kernel_ver = Column(String(100), nullable=True)
    db_type = Column(Enum(DBType), nullable=True)
    baseline_type = Column(Enum(BaselineType), nullable=False)
    provider_ref = Column(JSON, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


# ---------------------------------------------------------------------------
# 3.5 PackageGroupORM
# ---------------------------------------------------------------------------
class PackageGroupORM(Base):
    __tablename__ = "package_groups"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False, unique=True)
    description = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    # Relationships
    members = relationship("PackageGroupMemberORM", back_populates="package_group")


# ---------------------------------------------------------------------------
# 3.6 PackageGroupMemberORM
# ---------------------------------------------------------------------------
class PackageGroupMemberORM(Base):
    __tablename__ = "package_group_members"

    id = Column(Integer, primary_key=True, autoincrement=True)
    package_group_id = Column(Integer, ForeignKey("package_groups.id"), nullable=False)
    os_match_regex = Column(String(255), nullable=False)
    path = Column(String(1024), nullable=False)
    root_install_path = Column(String(1024), nullable=False)
    output_path = Column(String(1024), nullable=True)
    extraction_command = Column(Text, nullable=True)
    install_command = Column(Text, nullable=True)
    run_command = Column(Text, nullable=True)
    status_command = Column(Text, nullable=True)
    uninstall_command = Column(Text, nullable=True)
    prereq_script = Column(String(1024), nullable=True)

    # Relationships
    package_group = relationship("PackageGroupORM", back_populates="members")


# ---------------------------------------------------------------------------
# 3.7 ScenarioORM
# ---------------------------------------------------------------------------
class ScenarioORM(Base):
    __tablename__ = "scenarios"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    lab_id = Column(Integer, ForeignKey("labs.id"), nullable=False)
    template_type = Column(Enum(TemplateType), nullable=False)
    has_base_phase = Column(Boolean, nullable=False, default=True)
    has_initial_phase = Column(Boolean, nullable=False, default=True)
    has_dbtest = Column(Boolean, nullable=False, default=False)
    load_generator_package_grp_id = Column(Integer, ForeignKey("package_groups.id"), nullable=False)
    initial_package_grp_id = Column(Integer, ForeignKey("package_groups.id"), nullable=True)
    other_package_grp_ids = Column(JSON, nullable=True)  # List[int] stored as JSON array
    functional_package_grp_id = Column(Integer, ForeignKey("package_groups.id"), nullable=True)
    functional_test_phase = Column(Enum(FunctionalTestPhase), nullable=True)
    stress_test_enabled = Column(Boolean, nullable=False, default=False)
    stress_test_duration_sec = Column(Integer, nullable=True, default=120)
    stress_test_thread_multiplier = Column(Float, nullable=True, default=4.0)
    network_degradation_enabled = Column(Boolean, nullable=False, default=False)
    network_degradation_pct = Column(Float, nullable=True, default=10.0)
    network_degradation_duration_sec = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    # Relationships
    lab = relationship("LabORM", back_populates="scenarios")
    load_generator_package_group = relationship("PackageGroupORM", foreign_keys=[load_generator_package_grp_id])
    initial_package_group = relationship("PackageGroupORM", foreign_keys=[initial_package_grp_id])
    functional_package_group = relationship("PackageGroupORM", foreign_keys=[functional_package_grp_id])
    agents = relationship("AgentORM", secondary="scenario_agents", back_populates="scenarios")


# ---------------------------------------------------------------------------
# 3.8 LoadProfileORM
# ---------------------------------------------------------------------------
class LoadProfileORM(Base):
    __tablename__ = "load_profiles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False, unique=True)
    target_cpu_range_min = Column(Float, nullable=False)
    target_cpu_range_max = Column(Float, nullable=False)
    duration_sec = Column(Integer, nullable=False)
    ramp_up_sec = Column(Integer, nullable=False)


# ---------------------------------------------------------------------------
# 3.9 TestRunORM
# ---------------------------------------------------------------------------
class TestRunORM(Base):
    __tablename__ = "test_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    scenario_id = Column(Integer, ForeignKey("scenarios.id"), nullable=False)
    lab_id = Column(Integer, ForeignKey("labs.id"), nullable=False)
    cycles_per_profile = Column(Integer, nullable=False, default=1)
    run_mode = Column(Enum(RunMode), nullable=False, default=RunMode.complete)
    state = Column(Enum(TestRunState), nullable=False, default=TestRunState.created)
    current_snapshot_num = Column(Integer, nullable=True)
    current_load_profile_id = Column(Integer, ForeignKey("load_profiles.id"), nullable=True)
    current_cycle_number = Column(Integer, nullable=True)
    error_message = Column(Text, nullable=True)
    overall_verdict = Column(Enum(Verdict), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)

    # Relationships
    scenario = relationship("ScenarioORM")
    lab = relationship("LabORM", back_populates="test_runs")
    current_load_profile = relationship("LoadProfileORM", foreign_keys=[current_load_profile_id])
    targets = relationship("TestRunTargetORM", back_populates="test_run")
    load_profiles = relationship("TestRunLoadProfileORM", back_populates="test_run")
    calibration_results = relationship("CalibrationResultORM", back_populates="test_run")
    phase_results = relationship("PhaseExecutionResultORM", back_populates="test_run")
    comparison_results = relationship("ComparisonResultORM", back_populates="test_run")


# ---------------------------------------------------------------------------
# 3.10 TestRunTargetORM
# ---------------------------------------------------------------------------
class TestRunTargetORM(Base):
    __tablename__ = "test_run_targets"
    __table_args__ = (
        UniqueConstraint("test_run_id", "target_id", name="uq_test_run_target"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    test_run_id = Column(Integer, ForeignKey("test_runs.id"), nullable=False)
    target_id = Column(Integer, ForeignKey("servers.id"), nullable=False)
    loadgenerator_id = Column(Integer, ForeignKey("servers.id"), nullable=False)
    partner_id = Column(Integer, ForeignKey("servers.id"), nullable=True)
    base_snapshot_id = Column(Integer, ForeignKey("baselines.id"), nullable=False)
    initial_snapshot_id = Column(Integer, ForeignKey("baselines.id"), nullable=False)
    db_ready_base_snapshot_id = Column(Integer, ForeignKey("baselines.id"), nullable=True)
    db_ready_initial_snapshot_id = Column(Integer, ForeignKey("baselines.id"), nullable=True)
    service_monitor_patterns = Column(JSON, nullable=True)
    output_folders = Column(String(2000), nullable=True)  # comma-separated folder paths for emulator file output

    # Discovered OS kind (shared — derived from the machine's distro family)
    os_kind = Column(String(100), nullable=True)

    # Base snapshot environment (discovered after base snapshot restore)
    base_os_major_ver = Column(String(20), nullable=True)
    base_os_minor_ver = Column(String(20), nullable=True)
    base_agent_versions = Column(JSON, nullable=True)

    # Initial snapshot environment (discovered after initial snapshot restore)
    initial_os_major_ver = Column(String(20), nullable=True)
    initial_os_minor_ver = Column(String(20), nullable=True)
    initial_agent_versions = Column(JSON, nullable=True)

    # Relationships
    test_run = relationship("TestRunORM", back_populates="targets")
    target = relationship("ServerORM", foreign_keys=[target_id])
    loadgenerator = relationship("ServerORM", foreign_keys=[loadgenerator_id])
    partner = relationship("ServerORM", foreign_keys=[partner_id])
    base_snapshot = relationship("BaselineORM", foreign_keys=[base_snapshot_id])
    initial_snapshot = relationship("BaselineORM", foreign_keys=[initial_snapshot_id])
    db_ready_base_snapshot = relationship("BaselineORM", foreign_keys=[db_ready_base_snapshot_id])
    db_ready_initial_snapshot = relationship("BaselineORM", foreign_keys=[db_ready_initial_snapshot_id])


# ---------------------------------------------------------------------------
# 3.11 TestRunLoadProfileORM
# ---------------------------------------------------------------------------
class TestRunLoadProfileORM(Base):
    __tablename__ = "test_run_load_profiles"
    __table_args__ = (
        UniqueConstraint("test_run_id", "load_profile_id", name="uq_test_run_load_profile"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    test_run_id = Column(Integer, ForeignKey("test_runs.id"), nullable=False)
    load_profile_id = Column(Integer, ForeignKey("load_profiles.id"), nullable=False)

    # Relationships
    test_run = relationship("TestRunORM", back_populates="load_profiles")
    load_profile = relationship("LoadProfileORM")


# ---------------------------------------------------------------------------
# 3.12 CalibrationResultORM
# ---------------------------------------------------------------------------
class CalibrationResultORM(Base):
    __tablename__ = "calibration_results"
    __table_args__ = (
        UniqueConstraint("test_run_id", "server_id", "load_profile_id", name="uq_calibration"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    test_run_id = Column(Integer, ForeignKey("test_runs.id"), nullable=True)
    baseline_test_run_id = Column(Integer, ForeignKey("baseline_test_runs.id"), nullable=True)
    server_id = Column(Integer, ForeignKey("servers.id"), nullable=False)
    os_type = Column(Enum(OSFamily), nullable=False)
    load_profile_id = Column(Integer, ForeignKey("load_profiles.id"), nullable=False)

    # Final result
    thread_count = Column(Integer, nullable=False, default=0)
    status = Column(String(20), nullable=False, default="in_progress")  # in_progress | completed | failed

    # Live progress fields (updated during calibration)
    phase = Column(String(30), nullable=True)  # binary_search | stability_check
    current_iteration = Column(Integer, nullable=True)
    current_thread_count = Column(Integer, nullable=True)
    last_observed_cpu = Column(Float, nullable=True)
    target_cpu_min = Column(Float, nullable=True)
    target_cpu_max = Column(Float, nullable=True)
    stability_check_num = Column(Integer, nullable=True)
    stability_checks_total = Column(Integer, nullable=True)
    stability_pct_in_range = Column(Float, nullable=True)
    stability_attempt = Column(Integer, nullable=True)  # which decrement attempt
    message = Column(String(500), nullable=True)  # human-readable progress message

    # Error details (for failed calibrations)
    error_message = Column(Text, nullable=True)

    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=True, onupdate=datetime.utcnow)

    # Relationships
    test_run = relationship("TestRunORM", back_populates="calibration_results",
                            foreign_keys=[test_run_id])
    baseline_test_run = relationship("BaselineTestRunORM",
                                     foreign_keys=[baseline_test_run_id])
    server = relationship("ServerORM")
    load_profile = relationship("LoadProfileORM")


# ---------------------------------------------------------------------------
# 3.13 PhaseExecutionResultORM
# ---------------------------------------------------------------------------
class PhaseExecutionResultORM(Base):
    __tablename__ = "phase_execution_results"
    __table_args__ = (
        UniqueConstraint(
            "test_run_id", "target_id", "snapshot_num",
            "load_profile_id", "cycle_number", "test_phase_type",
            name="uq_phase_execution",
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    test_run_id = Column(Integer, ForeignKey("test_runs.id"), nullable=False)
    target_id = Column(Integer, ForeignKey("servers.id"), nullable=False)
    snapshot_num = Column(Integer, nullable=False)
    load_profile_id = Column(Integer, ForeignKey("load_profiles.id"), nullable=False)
    cycle_number = Column(Integer, nullable=False)
    test_phase_type = Column(Enum(TestPhaseType), nullable=False, default=TestPhaseType.load)
    baseline_id = Column(Integer, ForeignKey("baselines.id"), nullable=False)
    thread_count = Column(Integer, nullable=False)
    status = Column(Enum(ExecutionStatus), nullable=False, default=ExecutionStatus.pending)
    network_degradation_pct = Column(Float, nullable=True)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    stats_file_path = Column(String(1024), nullable=True)
    jmeter_jtl_path = Column(String(1024), nullable=True)
    error_message = Column(Text, nullable=True)

    # Relationships
    test_run = relationship("TestRunORM", back_populates="phase_results")
    target = relationship("ServerORM")
    load_profile = relationship("LoadProfileORM")
    baseline = relationship("BaselineORM")


# ---------------------------------------------------------------------------
# 3.14 ComparisonResultORM
# ---------------------------------------------------------------------------
class ComparisonResultORM(Base):
    __tablename__ = "comparison_results"
    __table_args__ = (
        UniqueConstraint(
            "baseline_test_run_id", "target_id", "load_profile_id", "cycle", "comparison_type",
            name="uq_baseline_comparison_cycle_type",
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    test_run_id = Column(Integer, ForeignKey("test_runs.id"), nullable=True)
    baseline_test_run_id = Column(Integer, ForeignKey("baseline_test_runs.id"), nullable=True)
    target_id = Column(Integer, ForeignKey("servers.id"), nullable=True)
    load_profile_id = Column(Integer, ForeignKey("load_profiles.id"), nullable=False)
    cycle = Column(Integer, nullable=False, default=1)
    comparison_type = Column(String(50), nullable=False)
    result_file_path = Column(String(1024), nullable=True)
    result_data = Column(JSON, nullable=True)
    summary_text = Column(Text, nullable=True)
    verdict = Column(Enum(Verdict), nullable=True)
    violation_count = Column(Integer, default=0)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    # Relationships
    test_run = relationship("TestRunORM", back_populates="comparison_results")
    baseline_test_run = relationship("BaselineTestRunORM", back_populates="comparison_results")
    target = relationship("ServerORM")
    load_profile = relationship("LoadProfileORM")


# ---------------------------------------------------------------------------
# 3.15 DBSchemaConfigORM
# ---------------------------------------------------------------------------
class DBSchemaConfigORM(Base):
    __tablename__ = "db_schema_configs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    db_type = Column(Enum(DBType), nullable=False, unique=True)
    schema_path = Column(String(1024), nullable=False)
    seed_data_path = Column(String(1024), nullable=False)
    param_csv_path = Column(String(1024), nullable=True)


# ---------------------------------------------------------------------------
# UserORM (Authentication — Phase 1.3)
# ---------------------------------------------------------------------------
class UserORM(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(100), nullable=False, unique=True)
    password_hash = Column(String(255), nullable=False)
    email = Column(String(255), nullable=True)
    role = Column(String(20), nullable=False, default="user")  # "admin" or "user"
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


# ---------------------------------------------------------------------------
# AgentORM (Analysis & Rules)
# ---------------------------------------------------------------------------
class AgentORM(Base):
    __tablename__ = "agents"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False, unique=True)
    vendor = Column(String(255), nullable=True)
    agent_type = Column(Enum(AgentType), nullable=False, default=AgentType.edr)
    version = Column(String(100), nullable=True)
    description = Column(Text, nullable=True)
    package_group_id = Column(Integer, ForeignKey("package_groups.id"), nullable=True)
    process_patterns = Column(JSON, nullable=True)
    service_patterns = Column(JSON, nullable=True)
    discovery_key = Column(String(100), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=True, onupdate=datetime.utcnow)

    # Relationships
    package_group = relationship("PackageGroupORM", foreign_keys=[package_group_id])
    analysis_rules = relationship("AnalysisRuleORM", back_populates="agent", cascade="all, delete-orphan")
    scenarios = relationship("ScenarioORM", secondary="scenario_agents", back_populates="agents")
    detection_rules = relationship("AgentDetectionRuleORM", back_populates="agent", cascade="all, delete-orphan")


# ---------------------------------------------------------------------------
# AgentDetectionRuleORM — Per-OS detection rules for agents
# ---------------------------------------------------------------------------
class AgentDetectionRuleORM(Base):
    __tablename__ = "agent_detection_rules"

    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=False)
    os_regex = Column(String(255), nullable=False)      # e.g. "rhel|rocky|centos", "windows"
    cmd_type = Column(String(20), nullable=False)        # "bash" or "powershell"
    service_regex = Column(String(255), nullable=False)  # e.g. "falcon-sensor*", "CrowdStrike*"
    version_cmd = Column(Text, nullable=True)            # e.g. "sudo /opt/CrowdStrike/falconctl -g --version"
    # Directories the agent monitors on this OS — fed to the emulator as
    # output_folders so file-write workload hits these paths. File-watching
    # agents (CTE, PKWare) should populate this; syscall-hooking agents
    # (CrowdStrike, etc.) leave it NULL. Per-OS because paths differ between
    # Linux (/var/cte/data) and Windows (C:\CTE\data).
    monitored_directories = Column(JSON, nullable=True)  # list[str] of dir paths

    # Relationships
    agent = relationship("AgentORM", back_populates="detection_rules")


# ---------------------------------------------------------------------------
# ScenarioAgentORM (M2M join table)
# ---------------------------------------------------------------------------
class ScenarioAgentORM(Base):
    __tablename__ = "scenario_agents"
    __table_args__ = (
        UniqueConstraint("scenario_id", "agent_id", name="uq_scenario_agent"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    scenario_id = Column(Integer, ForeignKey("scenarios.id"), nullable=False)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=False)


# ---------------------------------------------------------------------------
# AnalysisRuleORM
# ---------------------------------------------------------------------------
class AnalysisRuleORM(Base):
    __tablename__ = "analysis_rules"

    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=False)
    rule_template_key = Column(String(100), nullable=False)
    threshold_value = Column(Float, nullable=False)
    threshold_upper = Column(Float, nullable=True)
    severity = Column(Enum(RuleSeverity), nullable=False, default=RuleSeverity.warning)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    # Relationships
    agent = relationship("AgentORM", back_populates="analysis_rules")


# ===========================================================================
# Baseline-Compare Mode Tables
# ===========================================================================

# ---------------------------------------------------------------------------
# SnapshotBaselineORM — First-level "Group": clean OS state per target VM
# UI label: "Group"
# ---------------------------------------------------------------------------
class SnapshotBaselineORM(Base):
    __tablename__ = "snapshot_baselines"
    __table_args__ = (
        UniqueConstraint("server_id", "snapshot_id", name="uq_sb_server_snapshot"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    server_id = Column(Integer, ForeignKey("servers.id"), nullable=False)
    snapshot_id = Column(Integer, ForeignKey("snapshots.id"), nullable=False)
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    # Relationships
    server = relationship("ServerORM", backref="snapshot_baselines")
    snapshot = relationship("SnapshotORM", foreign_keys=[snapshot_id])
    groups = relationship("SnapshotGroupORM", back_populates="baseline", cascade="all, delete-orphan")


# ---------------------------------------------------------------------------
# SnapshotGroupORM — Second-level "Subgroup": agent/team under a group
# UI label: "Subgroup"
# ---------------------------------------------------------------------------
class SnapshotGroupORM(Base):
    __tablename__ = "snapshot_groups"

    id = Column(Integer, primary_key=True, autoincrement=True)
    baseline_id = Column(Integer, ForeignKey("snapshot_baselines.id"), nullable=False)
    snapshot_id = Column(Integer, ForeignKey("snapshots.id"), nullable=True)
    subgroup_def_id = Column(Integer, ForeignKey("subgroup_definitions.id"), nullable=True)
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    # Relationships
    baseline = relationship("SnapshotBaselineORM", back_populates="groups")
    snapshot = relationship("SnapshotORM", foreign_keys=[snapshot_id])
    snapshots = relationship("SnapshotORM", back_populates="group", foreign_keys="SnapshotORM.group_id")
    subgroup_definition = relationship("SubgroupDefinitionORM")


# ---------------------------------------------------------------------------
# SnapshotORM — Hierarchical snapshot tree tied to a server
# ---------------------------------------------------------------------------
class SnapshotORM(Base):
    __tablename__ = "snapshots"
    __table_args__ = (
        UniqueConstraint("server_id", "provider_snapshot_id", name="uq_snapshot_server_provider_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    server_id = Column(Integer, ForeignKey("servers.id"), nullable=False)
    parent_id = Column(Integer, ForeignKey("snapshots.id"), nullable=True)
    group_id = Column(Integer, ForeignKey("snapshot_groups.id"), nullable=True)
    provider_snapshot_id = Column(String(100), nullable=False)
    provider_ref = Column(JSON, nullable=False)
    snapshot_tree = Column(JSON, nullable=True)
    agent_metadata = Column(JSON, nullable=True)  # [{agent_id, name, detected, service_status, version}]
    is_baseline = Column(Boolean, nullable=False, default=False)
    is_archived = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    # Relationships
    server = relationship("ServerORM", foreign_keys=[server_id], backref="snapshots")
    parent = relationship("SnapshotORM", remote_side=[id], backref="children")
    group = relationship("SnapshotGroupORM", foreign_keys=[group_id], back_populates="snapshots")
    profile_data = relationship(
        "SnapshotProfileDataORM",
        back_populates="snapshot",
        foreign_keys="SnapshotProfileDataORM.snapshot_id",
        cascade="all, delete-orphan",
    )


# ---------------------------------------------------------------------------
# SnapshotProfileDataORM — Per-snapshot, per-load-profile stored data
# ---------------------------------------------------------------------------
class SnapshotProfileDataORM(Base):
    __tablename__ = "snapshot_profile_data"
    __table_args__ = (
        UniqueConstraint("snapshot_id", "load_profile_id", "cycle", name="uq_snapshot_profile_cycle"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    snapshot_id = Column(Integer, ForeignKey("snapshots.id"), nullable=False)
    load_profile_id = Column(Integer, ForeignKey("load_profiles.id"), nullable=False)
    cycle = Column(Integer, nullable=False, default=1)
    thread_count = Column(Integer, nullable=False)
    jmx_test_case_data = Column(String(500), nullable=True)
    stats_data = Column(String(500), nullable=True)
    stats_summary = Column(JSON, nullable=True)
    jtl_data = Column(String(500), nullable=True)
    source_snapshot_id = Column(Integer, ForeignKey("snapshots.id"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    # Relationships
    snapshot = relationship(
        "SnapshotORM", foreign_keys=[snapshot_id], back_populates="profile_data",
    )
    load_profile = relationship("LoadProfileORM")
    source_snapshot = relationship("SnapshotORM", foreign_keys=[source_snapshot_id])


# ---------------------------------------------------------------------------
# BaselineTestRunORM — A test run in baseline-compare mode
# ---------------------------------------------------------------------------
class BaselineTestRunORM(Base):
    __tablename__ = "baseline_test_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)
    lab_id = Column(Integer, ForeignKey("labs.id"), nullable=False)
    scenario_id = Column(Integer, ForeignKey("scenarios.id"), nullable=False)
    test_type = Column(Enum(BaselineTestType), nullable=False)
    # The "agent of interest" this test is run for — the join key for
    # cross-test / cross-version comparison. Nullable in the DB for backward
    # compatibility with existing runs (backfilled by
    # setup/backfill_main_agent_id.py); the create API will require it for
    # new runs once the comparison feature lands.
    main_agent_id = Column(Integer, ForeignKey("agents.id"), nullable=True)
    parent_run_id = Column(Integer, ForeignKey("baseline_test_runs.id"), nullable=True)
    state = Column(
        Enum(BaselineTestState), nullable=False, default=BaselineTestState.created,
    )
    current_load_profile_id = Column(Integer, ForeignKey("load_profiles.id"), nullable=True)
    current_cycle = Column(Integer, nullable=False, default=1)
    cycle_count = Column(Integer, nullable=False, default=1)
    failed_at_state = Column(String(50), nullable=True)
    error_message = Column(Text, nullable=True)
    verdict = Column(Enum(Verdict), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    # GCP Data page: baselines the team still follows up (new_baseline runs
    # only; unfollowed ones and their tests are hidden by default).
    gcp_followed = Column(Boolean, nullable=False, default=True)

    # Relationships
    lab = relationship("LabORM")
    scenario = relationship("ScenarioORM")
    main_agent = relationship("AgentORM", foreign_keys=[main_agent_id])
    parent_run = relationship("BaselineTestRunORM", remote_side=[id], backref="child_runs")
    current_load_profile = relationship("LoadProfileORM", foreign_keys=[current_load_profile_id])
    comparison_results = relationship("ComparisonResultORM", back_populates="baseline_test_run")
    load_profiles = relationship(
        "BaselineTestRunLoadProfileORM", back_populates="baseline_test_run",
        cascade="all, delete-orphan",
    )
    targets = relationship(
        "BaselineTestRunTargetORM", back_populates="baseline_test_run",
        cascade="all, delete-orphan",
    )
    execution_results = relationship(
        "BaselineExecutionResultORM", back_populates="baseline_test_run",
        cascade="all, delete-orphan",
    )


# ---------------------------------------------------------------------------
# BaselineTestRunTargetORM — Per-target config for baseline test runs
# ---------------------------------------------------------------------------
class BaselineTestRunTargetORM(Base):
    __tablename__ = "baseline_test_run_targets"
    __table_args__ = (
        UniqueConstraint("baseline_test_run_id", "target_id", name="uq_baseline_run_target"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    baseline_test_run_id = Column(Integer, ForeignKey("baseline_test_runs.id"), nullable=False)
    target_id = Column(Integer, ForeignKey("servers.id"), nullable=False)
    loadgenerator_id = Column(Integer, ForeignKey("servers.id"), nullable=False)
    partner_id = Column(Integer, ForeignKey("servers.id"), nullable=True)
    test_snapshot_id = Column(Integer, ForeignKey("snapshots.id"), nullable=False)
    compare_snapshot_id = Column(Integer, ForeignKey("snapshots.id"), nullable=True)
    prev_run_snapshot_id = Column(Integer, ForeignKey("snapshots.id"), nullable=True)  # for delta comparison vs previous agent run
    tested_agent_id = Column(Integer, ForeignKey("agents.id"), nullable=True)  # which agent was updated (multi-agent subgroups)
    service_monitor_patterns = Column(JSON, nullable=True)
    output_folders = Column(String(2000), nullable=True)  # comma-separated folder paths for emulator file output

    # Per-target state tracking
    state = Column(
        Enum(BaselineTargetState), nullable=False, default=BaselineTargetState.pending,
    )
    error_message = Column(Text, nullable=True)
    current_load_profile_id = Column(Integer, ForeignKey("load_profiles.id"), nullable=True)

    # Discovery results (written during deploying_calibration, first LP)
    os_kind = Column(String(100), nullable=True)
    os_major_ver = Column(String(20), nullable=True)
    os_minor_ver = Column(String(20), nullable=True)
    agent_versions = Column(JSON, nullable=True)

    # Relationships
    baseline_test_run = relationship("BaselineTestRunORM", back_populates="targets")
    target = relationship("ServerORM", foreign_keys=[target_id])
    loadgenerator = relationship("ServerORM", foreign_keys=[loadgenerator_id])
    partner = relationship("ServerORM", foreign_keys=[partner_id])
    test_snapshot = relationship("SnapshotORM", foreign_keys=[test_snapshot_id])
    compare_snapshot = relationship("SnapshotORM", foreign_keys=[compare_snapshot_id])
    prev_run_snapshot = relationship("SnapshotORM", foreign_keys=[prev_run_snapshot_id])
    tested_agent = relationship("AgentORM", foreign_keys=[tested_agent_id])
    current_load_profile = relationship("LoadProfileORM", foreign_keys=[current_load_profile_id])


# ---------------------------------------------------------------------------
# BaselineTestRunLoadProfileORM — M2M: baseline test run <-> load profiles
# ---------------------------------------------------------------------------
class BaselineTestRunLoadProfileORM(Base):
    __tablename__ = "baseline_test_run_load_profiles"
    __table_args__ = (
        UniqueConstraint(
            "baseline_test_run_id", "load_profile_id",
            name="uq_baseline_test_run_lp",
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    baseline_test_run_id = Column(Integer, ForeignKey("baseline_test_runs.id"), nullable=False)
    load_profile_id = Column(Integer, ForeignKey("load_profiles.id"), nullable=False)
    duration_sec = Column(Integer, nullable=True)   # NULL = use LP default
    ramp_up_sec = Column(Integer, nullable=True)    # NULL = use LP default

    # Relationships
    baseline_test_run = relationship("BaselineTestRunORM", back_populates="load_profiles")
    load_profile = relationship("LoadProfileORM")


# ---------------------------------------------------------------------------
# BaselineExecutionResultORM — Per-LP per-cycle execution results
# ---------------------------------------------------------------------------
class BaselineExecutionResultORM(Base):
    __tablename__ = "baseline_execution_results"
    __table_args__ = (
        UniqueConstraint(
            "baseline_test_run_id", "server_id", "load_profile_id", "cycle",
            name="uq_baseline_exec_result",
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    baseline_test_run_id = Column(Integer, ForeignKey("baseline_test_runs.id"), nullable=False)
    server_id = Column(Integer, ForeignKey("servers.id"), nullable=False)
    load_profile_id = Column(Integer, ForeignKey("load_profiles.id"), nullable=False)
    cycle = Column(Integer, nullable=False)
    status = Column(String(20), nullable=False, default="in_progress")
    thread_count = Column(Integer, nullable=True)

    # CPU stats from emulator
    cpu_avg = Column(Float, nullable=True)
    cpu_p50 = Column(Float, nullable=True)
    cpu_p95 = Column(Float, nullable=True)
    cpu_min = Column(Float, nullable=True)
    cpu_max = Column(Float, nullable=True)
    mem_avg = Column(Float, nullable=True)

    # JTL results
    jtl_total_requests = Column(Integer, nullable=True)
    jtl_total_errors = Column(Integer, nullable=True)
    jtl_success_rate_pct = Column(Float, nullable=True)

    # File references
    stats_path = Column(String(500), nullable=True)
    jtl_path = Column(String(500), nullable=True)

    # Post-Test Report JSON captured by the installer's post_run_step, keyed by
    # agent id -> {agent_name, report, error}. Rendered as a key/value table.
    post_run_report = Column(JSON, nullable=True)

    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)

    # Relationships
    baseline_test_run = relationship("BaselineTestRunORM", back_populates="execution_results")
    server = relationship("ServerORM")
    load_profile = relationship("LoadProfileORM")


# ---------------------------------------------------------------------------
# SubgroupDefinitionORM — Named agent combinations (admin-managed master table)
# ---------------------------------------------------------------------------
class SubgroupDefinitionORM(Base):
    __tablename__ = "subgroup_definitions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False, unique=True)
    description = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    # Relationships
    agents = relationship("SubgroupAgentORM", back_populates="subgroup_definition", cascade="all, delete-orphan")


# ---------------------------------------------------------------------------
# SubgroupAgentORM — Junction: which agents belong to a subgroup definition
# ---------------------------------------------------------------------------
class SubgroupAgentORM(Base):
    __tablename__ = "subgroup_agents"
    __table_args__ = (
        UniqueConstraint("subgroup_def_id", "agent_id", name="uq_subgroup_agent"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    subgroup_def_id = Column(Integer, ForeignKey("subgroup_definitions.id"), nullable=False)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=False)

    # Relationships
    subgroup_definition = relationship("SubgroupDefinitionORM", back_populates="agents")
    agent = relationship("AgentORM")


# ---------------------------------------------------------------------------
# TestDraftORM — Wizard auto-save (resume across browser sessions)
# ---------------------------------------------------------------------------
class TestDraftORM(Base):
    __tablename__ = "test_drafts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=True)
    lab_id = Column(Integer, ForeignKey("labs.id"), nullable=True)
    current_step = Column(Integer, nullable=False, default=1)  # 1-5
    draft_data = Column(JSON, nullable=False, default=dict)    # full wizard state
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    lab = relationship("LabORM")


# ---------------------------------------------------------------------------
# TestRunStageRetryORM — VM-reset retries per (run, server, stage, cycle)
# ---------------------------------------------------------------------------
class TestRunStageRetryORM(Base):
    __tablename__ = "test_run_stage_retries"

    id = Column(Integer, primary_key=True, autoincrement=True)
    test_run_id = Column(Integer, ForeignKey("baseline_test_runs.id"), nullable=False)
    server_id = Column(Integer, ForeignKey("servers.id"), nullable=False)
    stage_name = Column(String(64), nullable=False)
    cycle_number = Column(Integer, nullable=False, default=1)
    attempted_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    # outcome values: reset_ok_retry_succeeded | reset_ok_retry_failed | reset_failed
    outcome = Column(String(40), nullable=False)
    trigger_reason = Column(Text, nullable=True)
    log_ref = Column(Text, nullable=True)

    test_run = relationship("BaselineTestRunORM")
    server = relationship("ServerORM")


# ---------------------------------------------------------------------------
# Grouped Test feature (GROUPED_TEST_DESIGN.md)
# ---------------------------------------------------------------------------
class AgentInstallerORM(Base):
    """Non-managed installer definition for an agent on a specific OS."""
    __tablename__ = "agent_installers"
    __table_args__ = (
        UniqueConstraint("agent_id", "os_match_regex", name="uq_agent_installers_agent_os"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_id = Column(Integer, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    os_match_regex = Column(String(255), nullable=False)
    agent_package_url = Column(String(2048), nullable=False)
    agent_package_download_command = Column(Text, nullable=False)
    agent_package_extraction_path = Column(String(1024), nullable=False)
    agent_package_extraction_command = Column(Text, nullable=True)
    script_package_url = Column(String(2048), nullable=True)
    script_package_download_command = Column(Text, nullable=True)
    script_package_extraction_path = Column(String(1024), nullable=True)
    script_package_extraction_command = Column(Text, nullable=True)
    install_command = Column(JSON, nullable=False)       # list of command objects
    uninstall_command = Column(JSON, nullable=True)      # list of command objects
    status_command = Column(Text, nullable=False)         # single command string
    command_timeout_sec = Column(Integer, nullable=True)
    # SingleTime Setup (runs once between install and the load test) and Live
    # Action (runs concurrently with the load test). Both are
    # {"steps": [<step>...]} where a step is a command one-liner or a pasted
    # script; live_action adds number_of_cycles / wait_time_sec. See
    # AGENT_SETUP_AND_LIVE_ACTION_DESIGN.md.
    singletime_setup = Column(JSON, nullable=True)
    live_action = Column(JSON, nullable=True)
    # Agent Startup (runs on the target AFTER EACH snapshot revert, before every
    # load-test cycle, to start/enable the agent service). The test snapshot is
    # disk-only (memory=False) so a service that isn't set to auto-start comes
    # back dead after revert; these steps bring it up before capture. Same
    # {"steps": [<step>...]} shape as singletime_setup.
    agent_startup = Column(JSON, nullable=True)
    # Post-Test Report: one optional step (command or pasted script) that runs
    # ON THE ORCHESTRATOR after the load test, prints a JSON object on stdout.
    # Single <step> dict, where forced to 'orchestrator'. The captured JSON is
    # stored on BaselineExecutionResultORM.post_run_report and shown as a table.
    post_run_step = Column(JSON, nullable=True)
    # --- Package version history (agent version keeps changing) -------------
    # The top-level agent_package_* columns above are the ACTIVE version. Each
    # time the package changes, the whole group is captured as one entry in
    # package_version_history so an old build can be re-selected and re-tested
    # without losing its download/extraction details. package_version is the
    # active entry's label; package_version_moved_at is its (auto) date_of_move.
    # Each history entry:
    #   {version, agent_package_url, agent_package_download_command,
    #    agent_package_extraction_path, agent_package_extraction_command,
    #    date_of_move}
    package_version = Column(String(100), nullable=True)
    package_version_moved_at = Column(DateTime, nullable=True)
    package_version_history = Column(JSON, nullable=True)  # list of entries
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    agent = relationship("AgentORM")


class TestBatchORM(Base):
    """Operational entity driving a grouped test end-to-end (Phase A/B/C)."""
    __tablename__ = "test_batches"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)
    lab_id = Column(Integer, ForeignKey("labs.id"), nullable=False)
    os_parent_test_id = Column(Integer, ForeignKey("baseline_test_runs.id"), nullable=False)
    os_baseline_snapshot_name = Column(String(255), nullable=False)
    server_ids = Column(JSON, nullable=False)         # list of int
    agent_set_ids = Column(JSON, nullable=False)      # list of int
    # OPTIONAL subset of the parent OS baseline's load profiles to run in this
    # grouped test (list of load_profile ids). NULL/empty = all of the parent's
    # load profiles (back-compat). Phase B filters the copied LP links to this
    # set. See migrations/add_load_profile_ids_to_test_batches.sql.
    load_profile_ids = Column(JSON, nullable=True)    # list of int, or NULL = all
    # The PRIMARY agent this grouped test is run FOR — the "agent of interest"
    # join key for version-to-version / cross-test comparison. Propagated to
    # every child BaselineTestRunORM.main_agent_id in Phase B. Nullable for
    # back-compat with batches created before this column existed (backfilled
    # to any agent in the batch's agent sets by
    # setup/backfill_grouped_test_main_agent.py).
    main_agent_id = Column(Integer, ForeignKey("agents.id"), nullable=True)
    # status values enforced by DB CHECK (ck_test_batches_status): pending,
    # generating_snapshots, creating_tests, ready, running, completed, failed,
    # cancelled.
    status = Column(String(32), nullable=False, default="pending")
    failure_reason = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)

    lab = relationship("LabORM")
    main_agent = relationship("AgentORM", foreign_keys=[main_agent_id])
    os_parent_test = relationship("BaselineTestRunORM", foreign_keys=[os_parent_test_id])
    snapshot_statuses = relationship(
        "TestBatchServerSnapshotStatusORM", back_populates="batch",
        cascade="all, delete-orphan",
    )
    child_runs = relationship(
        "TestBatchChildRunORM", back_populates="batch", cascade="all, delete-orphan",
    )


class TestBatchServerSnapshotStatusORM(Base):
    """Per-(batch, server, agent_set) snapshot generation state (Phase A)."""
    __tablename__ = "test_batch_server_snapshot_status"
    __table_args__ = (
        UniqueConstraint("batch_id", "server_id", "agent_set_id", name="uq_tbsss_batch_server_set"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(Integer, ForeignKey("test_batches.id", ondelete="CASCADE"), nullable=False)
    server_id = Column(Integer, ForeignKey("servers.id"), nullable=False)
    agent_set_id = Column(Integer, ForeignKey("subgroup_definitions.id"), nullable=False)
    # status values enforced by DB CHECK (ck_tbsss_status): pending, reverting,
    # installing, verifying, snapshotting, completed, failed.
    # ('verifying' added by add_verifying_status_to_tbsss*.sql)
    status = Column(String(32), nullable=False, default="pending")
    snapshot_id = Column(Integer, ForeignKey("snapshots.id"), nullable=True)
    current_agent_id = Column(Integer, ForeignKey("agents.id"), nullable=True)
    # Which agent package version each agent was installed from, stamped at
    # install time (Phase A). {str(agent_id): {"version": ..., "url": ...}}.
    # Survives to results via snapshot_id so a test traces back to the exact
    # build even after the installer's active version is later switched.
    installed_package_versions = Column(JSON, nullable=True)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    failure_reason = Column(Text, nullable=True)

    batch = relationship("TestBatchORM", back_populates="snapshot_statuses")
    server = relationship("ServerORM")
    agent_set = relationship("SubgroupDefinitionORM")
    snapshot = relationship("SnapshotORM", foreign_keys=[snapshot_id])
    current_agent = relationship("AgentORM", foreign_keys=[current_agent_id])


class TestBatchChildRunORM(Base):
    """Junction: batch → child baseline test run, with denormalized agent_set_name."""
    __tablename__ = "test_batch_child_runs"
    __table_args__ = (
        UniqueConstraint("batch_id", "agent_set_id", name="uq_tbcr_batch_agent_set"),
        UniqueConstraint("batch_id", "baseline_test_run_id", name="uq_tbcr_batch_run"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(Integer, ForeignKey("test_batches.id", ondelete="CASCADE"), nullable=False)
    agent_set_id = Column(Integer, ForeignKey("subgroup_definitions.id"), nullable=False)
    agent_set_name = Column(String(255), nullable=False)
    baseline_test_run_id = Column(Integer, ForeignKey("baseline_test_runs.id"), nullable=False)
    execution_order = Column(Integer, nullable=False)

    batch = relationship("TestBatchORM", back_populates="child_runs")
    agent_set = relationship("SubgroupDefinitionORM")
    baseline_test_run = relationship("BaselineTestRunORM")


class TestBatchAgentStepStatusORM(Base):
    """Per-(batch, server, agent_set, agent, step, attempt) drill-down status.

    Populated by the Phase A worker for UI diagnostics. Log files live on
    disk under artifacts/batch_logs/ (not stored here). error_message is a
    short summary; the full stdout/stderr/downloaded-log lives in a path
    predictable from the tuple: batch_logs/{batch_id}/{server_id}/
    {agent_set_id}/{agent_id}/{step}/attempt{N}/.
    """
    __tablename__ = "test_batch_agent_step_status"
    __table_args__ = (
        UniqueConstraint(
            "batch_id", "server_id", "agent_set_id", "agent_id", "step", "attempt",
            name="uq_tbass_row",
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(Integer, ForeignKey("test_batches.id", ondelete="CASCADE"), nullable=False)
    server_id = Column(Integer, ForeignKey("servers.id"), nullable=False)
    agent_set_id = Column(Integer, ForeignKey("subgroup_definitions.id"), nullable=False)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=False)
    # step: download_agent, extract_agent, download_script, extract_script,
    #       install, status_check, singletime_setup (live_action reserved).
    #       Mirrored by DB CHECK constraint ck_tbass_step — keep in sync; see
    #       migrations/add_singletime_step_to_tbass.sql.
    step = Column(String(32), nullable=False)
    attempt = Column(Integer, nullable=False, default=1)
    # status: pending, running, succeeded, failed, skipped
    status = Column(String(16), nullable=False, default="pending")
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    error_message = Column(Text, nullable=True)

    batch = relationship("TestBatchORM")
    server = relationship("ServerORM")
    agent_set = relationship("SubgroupDefinitionORM")
    agent = relationship("AgentORM")


# ---------------------------------------------------------------------------
# GcsExportEventORM — append-only log of every GCS export attempt
# ---------------------------------------------------------------------------
class GcsExportEventORM(Base):
    """One row per export attempt to the common GCS storage area.

    Append-only audit + error log for the Data Export page. Both success and
    failure are recorded, so `error_message`/`error_detail` preserve what went
    wrong instead of losing it to stderr. Each run/batch node's current status
    on the page = its most recent event (ORDER BY completed_at DESC).

    A batch export writes one 'baseline' event (the shared parent), one
    'individual' event per child, and one summarising 'batch' event.
    """
    __tablename__ = "gcs_export_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # target_kind: baseline | individual | batch  (DB CHECK ck_gcs_export_kind)
    target_kind = Column(String(16), nullable=False)
    # A run-level event (baseline/individual) sets baseline_test_run_id; a
    # batch event sets batch_id. Both may be set on a batch's per-run events.
    baseline_test_run_id = Column(
        Integer, ForeignKey("baseline_test_runs.id"), nullable=True)
    batch_id = Column(Integer, ForeignKey("test_batches.id"), nullable=True)
    # status: success | partial | failed | dry_run | running | interrupted
    # (CHECK ck_gcs_export_status). 'running' rows are written at the start of
    # a background export; startup flips leftovers to 'interrupted'.
    status = Column(String(16), nullable=False)
    bucket = Column(String(255), nullable=True)
    prefix = Column(String(255), nullable=True)
    object_roots = Column(JSON, nullable=True)          # list[str] bucket paths
    files_uploaded = Column(Integer, nullable=False, default=0)
    bytes = Column(Integer, nullable=False, default=0)
    dry_run = Column(Boolean, nullable=False, default=False)
    forced = Column(Boolean, nullable=False, default=False)
    error_message = Column(Text, nullable=True)         # short human summary
    error_detail = Column(JSON, nullable=True)          # [{run_id,host,stage,message}]
    covered_run_ids = Column(JSON, nullable=True)       # batch: child run ids
    triggered_by = Column(String(100), nullable=True)   # username from session
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    # Live progress of a background export (add_gcs_export_progress.sql).
    # Objects uploaded so far / planned; detail = current host + file.
    progress_done = Column(Integer, nullable=True)
    progress_total = Column(Integer, nullable=True)
    progress_detail = Column(String(512), nullable=True)
    heartbeat_at = Column(DateTime, nullable=True)      # last progress write

    baseline_test_run = relationship("BaselineTestRunORM")
    batch = relationship("TestBatchORM")
