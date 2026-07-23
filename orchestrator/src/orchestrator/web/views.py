"""Web view routes serving Jinja2 HTML templates.

All pages are HTML shells — data loading is done client-side via JavaScript
calling the existing REST API endpoints with JWT auth.
"""

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))

router = APIRouter(tags=["web"])


# ---- Login ----

@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse("login.html", {"request": request})


# ---- Admin Dashboard ----

@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse("admin/dashboard.html", {"request": request})


@router.get("/admin/dashboard", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    return templates.TemplateResponse("admin/dashboard.html", {"request": request})


# ---- Admin CRUD pages ----
# Each passes a config dict to the generic crud.html template

_ENUM_OPTIONS = {
    "hypervisor_type": ["proxmox", "vsphere", "vultr", "mock"],
    "os_family": ["linux", "windows"],
    "server_infra_type": ["proxmox_vm", "vsphere_vm", "vultr_instance", "mock_vm"],
    "server_role": ["target", "loadgen"],
    "baseline_type": ["proxmox", "vsphere", "vultr"],
    "db_type": ["mssql", "postgresql"],
    "disk_type": ["ssd", "hdd"],
    "template_type": ["server-steady", "server-normal", "server-file-heavy", "db-load"],
    "functional_test_phase": ["base", "initial"],
    "run_mode": ["complete", "step_by_step"],
    "execution_mode": ["live_compare", "baseline_compare"],
}


@router.get("/admin/labs", response_class=HTMLResponse)
async def admin_labs(request: Request):
    return templates.TemplateResponse("admin/crud.html", {
        "request": request,
        "page_title": "Labs",
        "entity_name": "Lab",
        "api_path": "/api/admin/labs",
        "columns": [
            {"key": "id", "label": "ID"},
            {"key": "name", "label": "Name"},
            {"key": "hypervisor_type", "label": "Hypervisor"},
            {"key": "execution_mode", "label": "Mode"},
            {"key": "hypervisor_manager_url", "label": "Manager URL"},
            {"key": "hypervisor_manager_port", "label": "Port"},
            {"key": "created_at", "label": "Created", "type": "date"},
        ],
        "fields": [
            {"key": "name", "label": "Name", "type": "text", "required": True},
            {"key": "description", "label": "Description", "type": "textarea"},
            {"key": "hypervisor_type", "label": "Hypervisor Type", "type": "select",
             "options": _ENUM_OPTIONS["hypervisor_type"], "required": True},
            {"key": "execution_mode", "label": "Execution Mode", "type": "select",
             "options": _ENUM_OPTIONS["execution_mode"], "required": True},
            {"key": "hypervisor_manager_url", "label": "Manager URL", "type": "text", "required": True},
            {"key": "hypervisor_manager_port", "label": "Manager Port", "type": "number", "required": True},
            {"key": "jmeter_package_grpid", "label": "JMeter Package Group ID", "type": "number", "required": True},
            {"key": "loadgen_snapshot_id", "label": "Load Gen Snapshot ID", "type": "number", "required": True},
        ],
    })


@router.get("/admin/hardware-profiles", response_class=HTMLResponse)
async def admin_hardware_profiles(request: Request):
    return templates.TemplateResponse("admin/crud.html", {
        "request": request,
        "page_title": "Hardware Profiles",
        "entity_name": "Hardware Profile",
        "api_path": "/api/admin/hardware-profiles",
        "columns": [
            {"key": "id", "label": "ID"},
            {"key": "name", "label": "Name"},
            {"key": "vendor", "label": "Vendor"},
            {"key": "cpu_count", "label": "CPUs"},
            {"key": "memory_gb", "label": "Memory (GB)"},
            {"key": "disk_type", "label": "Disk Type"},
            {"key": "disk_size_gb", "label": "Disk (GB)"},
        ],
        "fields": [
            {"key": "name", "label": "Name", "type": "text", "required": True},
            {"key": "vendor", "label": "Vendor", "type": "text"},
            {"key": "cpu_count", "label": "CPU Count", "type": "number", "required": True},
            {"key": "cpu_model", "label": "CPU Model", "type": "text"},
            {"key": "memory_gb", "label": "Memory (GB)", "type": "number", "step": "0.1", "required": True},
            {"key": "disk_type", "label": "Disk Type", "type": "select",
             "options": _ENUM_OPTIONS["disk_type"], "required": True},
            {"key": "disk_size_gb", "label": "Disk Size (GB)", "type": "number", "step": "0.1", "required": True},
            {"key": "nic_speed_mbps", "label": "NIC Speed (Mbps)", "type": "number"},
        ],
    })


@router.get("/admin/servers", response_class=HTMLResponse)
async def admin_servers(request: Request):
    return templates.TemplateResponse("admin/servers.html", {"request": request})


@router.get("/admin/subgroup-definitions", response_class=HTMLResponse)
async def admin_subgroup_definitions(request: Request):
    return templates.TemplateResponse("admin/subgroup_definitions.html", {"request": request})


@router.get("/admin/baselines", response_class=HTMLResponse)
async def admin_baselines(request: Request):
    return templates.TemplateResponse("admin/crud.html", {
        "request": request,
        "page_title": "Baselines / Snapshots",
        "entity_name": "Baseline",
        "api_path": "/api/admin/baselines",
        "columns": [
            {"key": "id", "label": "ID"},
            {"key": "name", "label": "Name"},
            {"key": "os_family", "label": "OS"},
            {"key": "os_vendor_family", "label": "Vendor"},
            {"key": "os_major_ver", "label": "Major Ver"},
            {"key": "baseline_type", "label": "Type"},
            {"key": "created_at", "label": "Created", "type": "date"},
        ],
        "fields": [
            {"key": "name", "label": "Name", "type": "text", "required": True},
            {"key": "os_family", "label": "OS Family", "type": "select",
             "options": _ENUM_OPTIONS["os_family"], "required": True},
            {"key": "os_vendor_family", "label": "OS Vendor Family", "type": "text", "required": True},
            {"key": "os_major_ver", "label": "OS Major Version", "type": "text", "required": True},
            {"key": "os_minor_ver", "label": "OS Minor Version", "type": "text"},
            {"key": "os_kernel_ver", "label": "OS Kernel Version", "type": "text"},
            {"key": "db_type", "label": "DB Type", "type": "select",
             "options": _ENUM_OPTIONS["db_type"]},
            {"key": "baseline_type", "label": "Baseline Type", "type": "select",
             "options": _ENUM_OPTIONS["baseline_type"], "required": True},
            {"key": "provider_ref", "label": "Provider Ref (JSON)", "type": "json", "required": True},
        ],
    })


@router.get("/admin/packages", response_class=HTMLResponse)
async def admin_packages(request: Request):
    return templates.TemplateResponse("admin/packages.html", {"request": request})


@router.get("/admin/scenarios", response_class=HTMLResponse)
async def admin_scenarios(request: Request):
    return templates.TemplateResponse("admin/scenarios.html", {
        "request": request,
        "page_title": "Scenarios",
        "entity_name": "Scenario",
        "api_path": "/api/admin/scenarios",
        "labs_api_path": "/api/admin/labs",
        "packages_api_path": "/api/admin/package-groups",
        "columns": [
            {"key": "id", "label": "ID"},
            {"key": "name", "label": "Name"},
            {"key": "lab_id", "label": "Lab", "lookup": "labs"},
            {"key": "template_type", "label": "Template"},
            {"key": "has_dbtest", "label": "DB Test", "type": "bool"},
            {"key": "stress_test_enabled", "label": "Stress", "type": "bool"},
            {"key": "network_degradation_enabled", "label": "Net Degrade", "type": "bool"},
            {"key": "created_at", "label": "Created", "type": "date"},
        ],
        "fields": [
            {"key": "name", "label": "Name", "type": "text", "required": True},
            {"key": "description", "label": "Description", "type": "textarea"},
            {"key": "lab_id", "label": "Lab", "type": "select_dynamic",
             "source": "labs", "required": True},
            {"key": "template_type", "label": "Template Type", "type": "select",
             "options": _ENUM_OPTIONS["template_type"], "required": True},
            {"key": "has_dbtest", "label": "Has DB Test", "type": "checkbox"},
            {"key": "load_generator_package_grp_id", "label": "Load Gen Package Group", "type": "select_dynamic",
             "source": "packages", "required": True},
            {"key": "stress_test_enabled", "label": "Stress Test Enabled", "type": "checkbox"},
            {"key": "stress_test_duration_sec", "label": "Stress Duration (s)", "type": "number",
             "depends_on": "stress_test_enabled"},
            {"key": "stress_test_thread_multiplier", "label": "Stress Thread Multiplier", "type": "number",
             "step": "0.1", "depends_on": "stress_test_enabled"},
            {"key": "network_degradation_enabled", "label": "Network Degradation", "type": "checkbox"},
            {"key": "network_degradation_pct", "label": "Degradation %", "type": "number",
             "step": "0.1", "depends_on": "network_degradation_enabled"},
            {"key": "network_degradation_duration_sec", "label": "Degradation Duration (s)", "type": "number",
             "depends_on": "network_degradation_enabled"},
        ],
    })


@router.get("/admin/agents", response_class=HTMLResponse)
async def admin_agents(request: Request):
    return templates.TemplateResponse("admin/agents.html", {"request": request})


@router.get("/admin/agent-installers", response_class=HTMLResponse)
async def admin_agent_installers(request: Request):
    return templates.TemplateResponse("admin/agent_installers.html", {"request": request})


@router.get("/admin/rules-reference", response_class=HTMLResponse)
async def admin_rules_reference(request: Request):
    """Read-only catalog of every analysis rule template the engine knows
    about, with default thresholds for each preset (standard/strict/lenient).
    """
    return templates.TemplateResponse("admin/rules_reference.html",
                                      {"request": request})


@router.get("/admin/test-batches/new", response_class=HTMLResponse)
async def admin_test_batch_new(request: Request, parent_id: int):
    """Grouped Test submit form page (pre-bound to an OS-parent test)."""
    return templates.TemplateResponse("admin/test_batch_form.html", {
        "request": request, "parent_id": parent_id,
    })


@router.get("/admin/test-batches/{batch_id}", response_class=HTMLResponse)
async def admin_test_batch_detail(request: Request, batch_id: int):
    """Complete-status page for one Grouped Test (OS -> AgentSet -> Agent)."""
    return templates.TemplateResponse("admin/test_batch_detail.html", {
        "request": request, "batch_id": batch_id,
    })


@router.get("/admin/load-profiles", response_class=HTMLResponse)
async def admin_load_profiles(request: Request):
    return templates.TemplateResponse("admin/crud.html", {
        "request": request,
        "page_title": "Load Profiles",
        "entity_name": "Load Profile",
        "api_path": "/api/admin/load-profiles",
        "columns": [
            {"key": "id", "label": "ID"},
            {"key": "name", "label": "Name"},
            {"key": "target_cpu_range_min", "label": "CPU Min %"},
            {"key": "target_cpu_range_max", "label": "CPU Max %"},
            {"key": "duration_sec", "label": "Duration (s)"},
            {"key": "ramp_up_sec", "label": "Ramp-up (s)"},
        ],
        "fields": [
            {"key": "name", "label": "Name", "type": "text", "required": True},
            {"key": "target_cpu_range_min", "label": "Target CPU Min %", "type": "number",
             "step": "0.1", "required": True},
            {"key": "target_cpu_range_max", "label": "Target CPU Max %", "type": "number",
             "step": "0.1", "required": True},
            {"key": "duration_sec", "label": "Duration (seconds)", "type": "number", "required": True},
            {"key": "ramp_up_sec", "label": "Ramp-up (seconds)", "type": "number", "required": True},
        ],
    })


@router.get("/admin/db-schema-config", response_class=HTMLResponse)
async def admin_db_schema_config(request: Request):
    return templates.TemplateResponse("admin/crud.html", {
        "request": request,
        "page_title": "DB Schema Config",
        "entity_name": "DB Schema Config",
        "api_path": "/api/admin/db-schema-configs",
        "columns": [
            {"key": "id", "label": "ID"},
            {"key": "db_type", "label": "DB Type"},
            {"key": "schema_path", "label": "Schema Path"},
            {"key": "seed_data_path", "label": "Seed Data Path"},
            {"key": "param_csv_path", "label": "Param CSV Path"},
        ],
        "fields": [
            {"key": "db_type", "label": "DB Type", "type": "select",
             "options": _ENUM_OPTIONS["db_type"], "required": True},
            {"key": "schema_path", "label": "Schema Path", "type": "text", "required": True},
            {"key": "seed_data_path", "label": "Seed Data Path", "type": "text", "required": True},
            {"key": "param_csv_path", "label": "Param CSV Path", "type": "text"},
        ],
    })


@router.get("/admin/users", response_class=HTMLResponse)
async def admin_users(request: Request):
    return templates.TemplateResponse("admin/crud.html", {
        "request": request,
        "page_title": "Users",
        "entity_name": "User",
        "api_path": "/api/admin/users",
        "columns": [
            {"key": "id", "label": "ID"},
            {"key": "username", "label": "Username"},
            {"key": "email", "label": "Email"},
            {"key": "role", "label": "Role"},
            {"key": "is_active", "label": "Active", "type": "bool"},
            {"key": "created_at", "label": "Created", "type": "date"},
        ],
        "fields": [
            {"key": "username", "label": "Username", "type": "text", "required": True},
            {"key": "password", "label": "Password", "type": "password", "required": True},
            {"key": "email", "label": "Email", "type": "text"},
            {"key": "role", "label": "Role", "type": "select", "options": ["user", "admin"], "required": True},
            {"key": "is_active", "label": "Active", "type": "checkbox", "default": True},
        ],
    })


# ---- Test Run Pages ----

@router.get("/test-runs", response_class=HTMLResponse)
async def test_run_list(request: Request):
    return templates.TemplateResponse("test_runs/list.html", {"request": request})


@router.get("/test-runs/create", response_class=HTMLResponse)
async def test_run_create(request: Request):
    return templates.TemplateResponse("test_runs/create.html", {"request": request})


@router.get("/test-runs/{run_id}/dashboard", response_class=HTMLResponse)
async def test_run_dashboard(request: Request, run_id: int):
    return templates.TemplateResponse("test_runs/dashboard.html", {
        "request": request, "run_id": run_id,
    })


@router.get("/test-runs/{run_id}/results", response_class=HTMLResponse)
async def test_run_results(request: Request, run_id: int):
    return templates.TemplateResponse("test_runs/results.html", {
        "request": request, "run_id": run_id,
    })


@router.get("/test-runs/{run_id}/calibration", response_class=HTMLResponse)
async def test_run_calibration(request: Request, run_id: int):
    return templates.TemplateResponse("test_runs/calibration.html", {
        "request": request, "run_id": run_id,
    })


# ---- Baseline Test Pages ----

@router.get("/baseline-tests", response_class=HTMLResponse)
async def baseline_test_list(request: Request):
    return templates.TemplateResponse("baseline_tests/list.html", {"request": request})


@router.get("/os-level-tests", response_class=HTMLResponse)
async def os_level_tests(request: Request):
    return templates.TemplateResponse("baseline_tests/os_level_tests.html", {"request": request})


@router.get("/agent-set-tests", response_class=HTMLResponse)
async def agent_set_tests(request: Request):
    return templates.TemplateResponse("baseline_tests/agent_set_tests.html", {"request": request})


@router.get("/data-export", response_class=HTMLResponse)
async def data_export(request: Request):
    """Data Export page — Baseline → Batch → Individual GCS export + status."""
    return templates.TemplateResponse("baseline_tests/data_export.html", {"request": request})


@router.get("/baseline-tests/create", response_class=HTMLResponse)
async def baseline_test_create(request: Request):
    return templates.TemplateResponse("baseline_tests/create.html", {"request": request})


@router.get("/baseline-tests/{run_id}/edit", response_class=HTMLResponse)
async def baseline_test_edit(request: Request, run_id: int):
    """Renders the create page in edit mode (pre-fills from existing run)."""
    return templates.TemplateResponse("baseline_tests/create.html", {
        "request": request, "edit_run_id": run_id,
    })


@router.get("/baseline-tests/{run_id}/view", response_class=HTMLResponse)
async def baseline_test_view(request: Request, run_id: int):
    """Renders the create page in read-only view mode."""
    return templates.TemplateResponse("baseline_tests/create.html", {
        "request": request, "view_run_id": run_id,
    })


@router.get("/baseline-tests/{run_id}/dashboard", response_class=HTMLResponse)
async def baseline_test_dashboard(request: Request, run_id: int):
    return templates.TemplateResponse("baseline_tests/dashboard.html", {
        "request": request, "run_id": run_id,
    })


@router.get("/baseline-tests/{run_id}/results", response_class=HTMLResponse)
async def baseline_test_results(request: Request, run_id: int):
    return templates.TemplateResponse("baseline_tests/results.html", {
        "request": request, "run_id": run_id,
    })


# ---- Snapshot Manager ----

@router.get("/snapshots", response_class=HTMLResponse)
async def snapshot_manager(request: Request):
    return templates.TemplateResponse("snapshots/manager.html", {"request": request})


# ---- Analytics ----

@router.get("/trending", response_class=HTMLResponse)
async def trending_page(request: Request):
    return templates.TemplateResponse("trending/index.html", {"request": request})


# ---- Server Health Dashboard ----

@router.get("/server-health", response_class=HTMLResponse)
async def server_health_dashboard(request: Request):
    return templates.TemplateResponse("server_health/dashboard.html", {"request": request})
