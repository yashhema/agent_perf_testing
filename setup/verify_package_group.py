#!/usr/bin/env python3
"""Interactive PackageGroupMember validator.

Flow:
  1. Choose role:     1 = loadgen, 2 = target
  2. Choose server:   from servers with that role
  3. Choose package:  from package groups relevant to the role AND with
                      at least one member whose os_match_regex matches
                      the server's OS. Exactly-one match is enforced.
  4. Choose revert:   1 = revert to clean snapshot, 2 = skip revert
  5. Run checks sequentially. Fails on the first broken thing and
     prints an actionable diagnostic.

No DB is modified. Package install artifacts are left behind unless the
member defines uninstall_command.

Usage:
    python verify_package_group.py
"""

import os
import sys
import time
import traceback
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
ORCH_SRC = os.path.join(REPO_ROOT, "orchestrator", "src")
if ORCH_SRC not in sys.path:
    sys.path.insert(0, ORCH_SRC)


# ---------------------------------------------------------------------------
# Pretty printing
# ---------------------------------------------------------------------------
def _section(title):
    print()
    print("=" * 70)
    print(title)
    print("=" * 70)


def _ok(msg):
    print(f"  [OK]   {msg}")


def _info(msg):
    print(f"  [INFO] {msg}")


def _fail(msg, detail=None, hint=None):
    print(f"  [FAIL] {msg}")
    if detail:
        for line in str(detail).rstrip().splitlines():
            print(f"         {line}")
    if hint:
        print(f"  >>>    fix: {hint}")


def _ask_int(prompt, low, high):
    while True:
        raw = input(prompt).strip()
        try:
            n = int(raw)
        except ValueError:
            print(f"  invalid input — enter a number between {low} and {high}")
            continue
        if n < low or n > high:
            print(f"  out of range — enter {low}..{high}")
            continue
        return n


# ---------------------------------------------------------------------------
# Exceptions used to stop on first failure
# ---------------------------------------------------------------------------
class CheckFailed(Exception):
    """Raised to stop the script on first problem."""


# ---------------------------------------------------------------------------
# OS-string helpers
# ---------------------------------------------------------------------------
def build_os_string(server):
    """Mirror PackageResolver._build_os_string."""
    if not server.os_vendor_family or not server.os_major_ver:
        raise CheckFailed(
            f"Server '{server.hostname}' has no discovered OS info "
            f"(os_vendor_family='{server.os_vendor_family}', "
            f"os_major_ver='{server.os_major_ver}'). Run discovery first."
        )
    parts = [server.os_vendor_family, server.os_major_ver]
    if server.os_minor_ver:
        parts.append(server.os_minor_ver)
    return "/".join(parts)


def resolve_member(session, package_group_id, os_string):
    """Return the single matching PackageGroupMember for this OS, or raise."""
    import re
    from orchestrator.models.orm import PackageGroupMemberORM, PackageGroupORM

    group = session.get(PackageGroupORM, package_group_id)
    if not group:
        raise CheckFailed(f"Package group id={package_group_id} not found in DB")

    members = session.query(PackageGroupMemberORM).filter(
        PackageGroupMemberORM.package_group_id == package_group_id,
    ).all()

    matches = [m for m in members if re.match(m.os_match_regex, os_string)]
    if not matches:
        raise CheckFailed(
            f"No member of group '{group.name}' matches OS '{os_string}'. "
            f"Candidate regexes: {[m.os_match_regex for m in members]}. "
            f"Fix by adding a matching member or correcting os_match_regex."
        )
    if len(matches) > 1:
        raise CheckFailed(
            f"Multiple members of group '{group.name}' match OS '{os_string}': "
            f"ids={[m.id for m in matches]}. Exactly one must match — "
            f"tighten os_match_regex on all but one."
        )
    return group, matches[0]


# ---------------------------------------------------------------------------
# Menu steps
# ---------------------------------------------------------------------------
def choose_role():
    _section("Step 1 — Choose role")
    print("  1. loadgen")
    print("  2. target")
    n = _ask_int("  Select (1-2): ", 1, 2)
    from orchestrator.models.enums import ServerRole
    return ServerRole.loadgen if n == 1 else ServerRole.target


def choose_server(session, role):
    from orchestrator.models.orm import ServerORM
    servers = session.query(ServerORM).filter(
        ServerORM.role == role,
    ).order_by(ServerORM.hostname).all()
    if not servers:
        raise CheckFailed(f"No servers with role={role.value} in DB")

    _section(f"Step 2 — Choose {role.value} server")
    for i, s in enumerate(servers, start=1):
        os_tag = f"{s.os_vendor_family}/{s.os_major_ver}" if s.os_vendor_family else "<os undiscovered>"
        snap = " [no clean_snapshot]" if not s.clean_snapshot_id else ""
        print(f"  {i}. {s.hostname}  ({s.ip_address}, {s.os_family.value}, {os_tag}){snap}")
    n = _ask_int(f"  Select (1-{len(servers)}): ", 1, len(servers))
    return servers[n - 1]


def _candidate_group_ids_for_role(session, server, role):
    """Group ids that are 'relevant' to this server's role in its lab.

    - loadgen: lab.jmeter_package_grpid (+ lab.emulator_package_grp_id if
      the lab also puts emulator on the loadgen host)
    - target:  lab.emulator_package_grp_id + any package groups referenced
      by scenarios in the same lab (load_generator / initial / other /
      functional). Scenario load-generator groups apply to targets in the
      live-compare flow.
    """
    from orchestrator.models.enums import ServerRole
    from orchestrator.models.orm import LabORM, ScenarioORM

    lab = session.get(LabORM, server.lab_id)
    if not lab:
        raise CheckFailed(f"Lab id={server.lab_id} not found for server {server.hostname}")

    ids = set()
    if role == ServerRole.loadgen:
        if lab.jmeter_package_grpid:
            ids.add(lab.jmeter_package_grpid)
        if lab.emulator_package_grp_id:
            ids.add(lab.emulator_package_grp_id)
    else:  # target
        if lab.emulator_package_grp_id:
            ids.add(lab.emulator_package_grp_id)
        scenarios = session.query(ScenarioORM).filter(
            ScenarioORM.lab_id == lab.id,
        ).all()
        for sc in scenarios:
            if sc.load_generator_package_grp_id:
                ids.add(sc.load_generator_package_grp_id)
            if sc.initial_package_grp_id:
                ids.add(sc.initial_package_grp_id)
            if sc.functional_package_grp_id:
                ids.add(sc.functional_package_grp_id)
            if sc.other_package_grp_ids:
                for gid in sc.other_package_grp_ids:
                    ids.add(gid)
    return ids


def choose_package_group(session, server, role):
    import re
    from orchestrator.models.orm import PackageGroupMemberORM, PackageGroupORM

    os_string = build_os_string(server)
    _info(f"Server OS string: '{os_string}'")

    candidate_ids = _candidate_group_ids_for_role(session, server, role)
    if not candidate_ids:
        raise CheckFailed(
            f"No package groups are wired to lab {server.lab_id} for role "
            f"{role.value}. Check lab.jmeter_package_grpid / "
            f"lab.emulator_package_grp_id and scenarios in this lab."
        )

    # Keep only groups that have ≥1 member matching this server's OS
    usable = []
    for gid in sorted(candidate_ids):
        group = session.get(PackageGroupORM, gid)
        if not group:
            continue
        members = session.query(PackageGroupMemberORM).filter(
            PackageGroupMemberORM.package_group_id == gid,
        ).all()
        if any(re.match(m.os_match_regex, os_string) for m in members):
            usable.append(group)
        else:
            _info(
                f"Skipping group '{group.name}' (id={gid}) — no member "
                f"regex matches OS '{os_string}'"
            )

    if not usable:
        raise CheckFailed(
            f"None of the {len(candidate_ids)} candidate group(s) has a "
            f"member matching OS '{os_string}'. Add a member row whose "
            f"os_match_regex matches, or fix the server's os_* fields."
        )

    _section("Step 3 — Choose package group")
    for i, g in enumerate(usable, start=1):
        print(f"  {i}. {g.name}  (id={g.id})")
    n = _ask_int(f"  Select (1-{len(usable)}): ", 1, len(usable))
    return usable[n - 1]


def choose_revert():
    _section("Step 4 — Revert to clean snapshot?")
    print("  1. revert (recommended — clean baseline)")
    print("  2. skip revert")
    return _ask_int("  Select (1-2): ", 1, 2) == 1


# ---------------------------------------------------------------------------
# Revert
# ---------------------------------------------------------------------------
def revert_server(session, credentials, server):
    from orchestrator.infra.hypervisor import create_hypervisor_provider
    from orchestrator.core.baseline_execution import wait_for_ssh
    from orchestrator.models.orm import LabORM, SnapshotORM

    if not server.clean_snapshot_id:
        raise CheckFailed(
            f"Server '{server.hostname}' has no clean_snapshot_id — "
            f"cannot revert. Set one, or re-run and pick 'skip revert'."
        )
    snap = session.get(SnapshotORM, server.clean_snapshot_id)
    if not snap:
        raise CheckFailed(
            f"clean_snapshot_id={server.clean_snapshot_id} references a "
            f"snapshot row that does not exist."
        )

    lab = session.get(LabORM, server.lab_id)
    hyp_cred = credentials.get_hypervisor_credential(lab.hypervisor_type.value)
    provider = create_hypervisor_provider(
        hypervisor_type=lab.hypervisor_type.value,
        url=lab.hypervisor_manager_url,
        port=lab.hypervisor_manager_port,
        credential=hyp_cred,
    )

    _info(f"Reverting '{server.hostname}' to clean snapshot '{snap.name}'")
    _info(f"DB provider_ref for target snapshot: {snap.provider_ref!r}")

    # Dump full hypervisor snapshot tree so we can see what's actually there
    try:
        live = provider.list_snapshots(server.server_infra_ref)
        _info(f"Hypervisor reports {len(live)} snapshot(s) on this VM:")
        for s in live:
            parent_tag = f", parent={s.parent}" if s.parent else ""
            moid = getattr(s, "moid", None)
            moid_tag = f", moid={moid!r}" if moid else ""
            print(f"         - id={s.id!r}  name={s.name!r}{moid_tag}{parent_tag}")
    except Exception as e:
        _info(f"Could not list hypervisor snapshots (non-fatal): {e}")
        live = []

    # Capture pre-revert current snapshot so we can verify it actually changed
    try:
        pre_current = provider.get_current_snapshot_id(server.server_infra_ref)
    except Exception as e:
        pre_current = None
        _info(f"Could not read pre-revert current snapshot (non-fatal): {e}")
    _info(f"Pre-revert current snapshot id: {pre_current!r}")

    try:
        new_ip = provider.restore_snapshot(server.server_infra_ref, snap.provider_ref)
        provider.wait_for_vm_ready(server.server_infra_ref)
    except Exception as e:
        raise CheckFailed(f"Snapshot revert failed: {e}")
    if new_ip and new_ip != server.ip_address:
        _info(f"IP changed on revert: {server.ip_address} -> {new_ip}")
        server.ip_address = new_ip
        session.commit()
    try:
        wait_for_ssh(
            server.ip_address,
            os_family=server.os_family.value,
            timeout_sec=180,
        )
    except Exception as e:
        raise CheckFailed(
            f"Server unreachable after revert: {e}. Check hypervisor "
            f"console — VM may have hung on boot."
        )

    # Verify revert actually happened: current snapshot id should now equal
    # the target snapshot's provider-specific id (not the pre-revert one).
    try:
        post_current = provider.get_current_snapshot_id(server.server_infra_ref)
    except Exception as e:
        post_current = None
        _info(f"Could not read post-revert current snapshot (skipping strict check): {e}")

    expected_id = (
        snap.provider_ref.get("snapshot_moref_id")
        or snap.provider_ref.get("snapshot_id")
        or snap.provider_ref.get("snapshot_name")
    )
    expected_moid = snap.provider_ref.get("snapshot_moid")
    _info(
        f"Post-revert current snapshot id: {post_current!r} "
        f"(expected id ~ {expected_id!r}, expected moid ~ {expected_moid!r})"
    )

    def _normalize_snap_id(x):
        """Reduce vSphere's id forms ('16' and 'snapshot-16') to the same
        integer string for cross-API comparison."""
        s = str(x)
        if s.startswith("snapshot-"):
            s = s[len("snapshot-"):]
        return s

    if post_current is not None and (expected_id is not None or expected_moid is not None):
        pc = _normalize_snap_id(post_current)
        if expected_id is not None and pc == _normalize_snap_id(expected_id):
            _ok(f"Revert verified (id match) — current snapshot = {post_current}")
        elif expected_moid is not None and pc == _normalize_snap_id(expected_moid):
            _ok(f"Revert verified (moid match) — current snapshot = {post_current}")
        else:
            # id-format fallback: look up the snapshot the hypervisor currently
            # reports and compare its NAME to snap.name. Providers can store
            # the id in a different string form than what the current-snapshot
            # getter returns (vSphere: .id vs ._moId). A name match means the
            # revert actually worked; only a name mismatch is a real failure.
            def _match_live(s):
                cand_ids = [s.id]
                moid = getattr(s, "moid", None)
                if moid:
                    cand_ids.append(moid)
                return any(_normalize_snap_id(cid) == pc for cid in cand_ids)
            hit = next((s for s in live if _match_live(s)), None)
            if hit and hit.name == snap.name:
                _ok(
                    f"Revert verified by name — hypervisor current id={post_current!r} "
                    f"maps to name {hit.name!r} which matches the target snapshot. "
                    f"(id-format differs from DB's stored {expected_id!r} — "
                    f"benign provider inconsistency.)"
                )
            else:
                hit_desc = (
                    f"(id={hit.id!r} name={hit.name!r})" if hit
                    else "(no snapshot in list_snapshots() had that id)"
                )
                raise CheckFailed(
                    f"Revert did NOT take effect. Hypervisor reports current "
                    f"snapshot id={post_current!r} {hit_desc}, but we wanted "
                    f"name={snap.name!r} / expected_id={expected_id!r}. "
                    f"Likely causes: (a) hypervisor silently ignored the "
                    f"revert call, (b) provider_ref in DB is stale, "
                    f"(c) snapshot got renamed/recreated on the hypervisor. "
                    f"Investigate on the hypervisor UI before re-running."
                )
    elif pre_current is not None and post_current is not None and str(pre_current) == str(post_current):
        raise CheckFailed(
            f"Revert did NOT take effect — current snapshot is still "
            f"{post_current!r} (same as before revert)."
        )
    else:
        _info(
            "Could not strictly verify the revert against snapshot id "
            "(provider did not return one). Proceeding — SSH/WinRM is up."
        )
    _ok(f"Reverted and reachable at {server.ip_address}")


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------
def _is_windows_path(p):
    return "\\" in (p or "")


ORCH_DIR = os.path.join(REPO_ROOT, "orchestrator")


# ---------------------------------------------------------------------------
# Embedded HTTP server for WinRM pulls > 4KB
# ---------------------------------------------------------------------------
def start_artifact_server():
    """Provide a URL WinRM targets can pull /packages/* and /prerequisites/* from.

    Resolution order (the main orchestrator's FastAPI already serves these
    mounts on port 8000; its firewall is typically open — an embedded
    random high port almost never is):

      1. $ORCHESTRATOR_ARTIFACT_URL env var (explicit override).
      2. Main orchestrator on http://<local-ip>:8000 if it's listening.
      3. Embedded ThreadingTCPServer on a random port (last resort).

    Returns (url, httpd_or_None). When the caller gets an httpd it must
    shut it down; when httpd is None we didn't start one.
    """
    import http.server
    import socket as _socket
    import socketserver
    import threading

    try:
        local_ip = _socket.gethostbyname(_socket.gethostname())
    except _socket.gaierror:
        local_ip = "127.0.0.1"

    # (1) Explicit override
    override = os.environ.get("ORCHESTRATOR_ARTIFACT_URL")
    if override:
        _info(f"Using orchestrator_url from ORCHESTRATOR_ARTIFACT_URL: {override}")
        return override.rstrip("/"), None

    # (2) Main orchestrator already serving on :8000?
    try:
        probe = _socket.create_connection((local_ip, 8000), timeout=2)
        probe.close()
        url = f"http://{local_ip}:8000"
        _info(
            f"Main orchestrator listening on {url} — using it for WinRM pulls. "
            f"Set ORCHESTRATOR_ARTIFACT_URL to override."
        )
        return url, None
    except (OSError, _socket.timeout):
        pass
    try:
        probe = _socket.create_connection(("127.0.0.1", 8000), timeout=1)
        probe.close()
        url = f"http://{local_ip}:8000"
        _info(
            f"Main orchestrator listening on :8000 (localhost) — using {url}. "
            f"If the Windows target can't reach that, set "
            f"ORCHESTRATOR_ARTIFACT_URL to a reachable URL."
        )
        return url, None
    except (OSError, _socket.timeout):
        pass

    # (3) Embedded fallback — random port, will only work if the target can
    #     reach the orchestrator on that port.

    packages_root = os.path.join(ORCH_DIR, "artifacts", "packages")
    prereq_root = os.path.join(ORCH_DIR, "prerequisites")

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass  # quiet

        def do_GET(self):
            path = self.path.split("?", 1)[0].lstrip("/")
            if path.startswith("packages/"):
                local = os.path.join(packages_root, path[len("packages/"):])
            elif path.startswith("prerequisites/"):
                local = os.path.join(prereq_root, path[len("prerequisites/"):])
            else:
                self.send_error(404, "only /packages/* and /prerequisites/* are served")
                return
            local = os.path.normpath(local)
            if not os.path.isfile(local):
                self.send_error(404, f"missing: {local}")
                return
            try:
                with open(local, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                self.send_error(500, str(e))

    try:
        httpd = socketserver.ThreadingTCPServer(("0.0.0.0", 0), _Handler)
    except Exception as e:
        _fail(f"Could not start artifact HTTP server: {e}")
        return None, None
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        ip = _socket.gethostbyname(_socket.gethostname())
    except _socket.gaierror:
        ip = "127.0.0.1"
    url = f"http://{ip}:{port}"
    _info(f"Artifact HTTP server listening at {url} (serves /packages/*, /prerequisites/*)")
    return url, httpd


def _resolve_local(path_str):
    """Resolve a PackageGroupMember.path. Relative paths resolve against
    orchestrator/ (same convention the main orchestrator uses at runtime).
    """
    if os.path.isabs(path_str):
        return path_str
    return os.path.normpath(os.path.join(ORCH_DIR, path_str))


def _validate_local_path(label, local_path):
    resolved = _resolve_local(local_path)
    if not os.path.isfile(resolved):
        # Also check raw (in case someone ran from a different dir)
        if not os.path.isfile(local_path):
            raise CheckFailed(
                f"{label} local file does not exist. "
                f"stored path: {local_path!r}  resolved: {resolved!r}. "
                f"Fix: build the artifact, or correct PackageGroupMember.path."
            )
        resolved = local_path
    _ok(f"{label} local file exists: {resolved} ({os.path.getsize(resolved)} bytes)")
    return resolved


def _run_remote(executor, label, cmd, timeout_sec=300):
    """Run a command; raise CheckFailed on nonzero exit."""
    _info(f"{label}: {cmd}")
    result = executor.execute(cmd, timeout_sec=timeout_sec)
    if result.stdout.strip():
        for line in result.stdout.strip().splitlines()[-20:]:
            print(f"         out| {line}")
    if result.stderr.strip():
        for line in result.stderr.strip().splitlines()[-20:]:
            print(f"         err| {line}")
    if not result.success:
        raise CheckFailed(
            f"{label} failed (exit={result.exit_code}). "
            f"Fix the command in the PackageGroupMember row for this OS."
        )
    _ok(f"{label}")
    return result


def _prereq_dir():
    return Path(REPO_ROOT) / "orchestrator" / "prerequisites"


def check_member(executor, server, member, group_name):
    """Run every populated field in order. First failure raises CheckFailed."""
    _section(f"Step 5 — Validate member id={member.id} of group '{group_name}'")
    _info(f"os_match_regex: {member.os_match_regex}")
    _info(f"path:           {member.path}")
    _info(f"root_install:   {member.root_install_path}")

    # (a) local artifact exists
    resolved_pkg_path = _validate_local_path("path", member.path)

    # (b) prereq_script exists locally; upload + run (if set)
    if member.prereq_script:
        prereq_local = _prereq_dir() / member.prereq_script
        if not prereq_local.exists():
            raise CheckFailed(
                f"prereq_script '{member.prereq_script}' not found under "
                f"{_prereq_dir()}. Fix: add the script, or blank the field."
            )
        _ok(f"prereq_script local file exists: {prereq_local}")
        is_win = server.os_family.value == "windows"
        if prereq_local.name.endswith(".ps1"):
            remote = f"C:\\Windows\\Temp\\prereq_{prereq_local.name}"
            run_cmd = f'powershell -ExecutionPolicy Bypass -File "{remote}"'
        else:
            remote = f"/tmp/prereq_{prereq_local.name}"
            run_cmd = f"bash {remote}"
        try:
            executor.upload(str(prereq_local), remote)
        except Exception as e:
            raise CheckFailed(f"prereq_script upload failed: {e}")
        _ok(f"prereq_script uploaded to {remote}")
        _run_remote(executor, "prereq_script run", run_cmd)

    # (c) upload package to root_install_path (or temp if extraction uses {file})
    rip = member.root_install_path
    has_file_placeholder = member.extraction_command and "{file}" in member.extraction_command
    if has_file_placeholder:
        if _is_windows_path(rip):
            upload_to = f"C:\\Windows\\Temp\\_pkg_{Path(resolved_pkg_path).name}"
        else:
            upload_to = f"/tmp/_pkg_{Path(resolved_pkg_path).name}"
    else:
        upload_to = rip
        # Ensure parent dir exists
        if rip.startswith("/"):
            parent = rip.rsplit("/", 1)[0]
            _run_remote(executor, "mkdir parent", f"sudo mkdir -p {parent} && sudo chmod 1777 {parent}")
        elif _is_windows_path(rip):
            parent = rip.rsplit("\\", 1)[0]
            _run_remote(
                executor, "mkdir parent (Windows)",
                f'powershell -Command "New-Item -ItemType Directory -Force -Path \'{parent}\'"',
            )
    try:
        executor.upload(resolved_pkg_path, upload_to)
    except Exception as e:
        raise CheckFailed(
            f"Upload to {upload_to} failed: {e}. Check permissions on "
            f"parent dir, or correct root_install_path."
        )
    _ok(f"Uploaded package to {upload_to}")

    # (d) extraction_command
    if member.extraction_command:
        raw = member.extraction_command.replace("{file}", upload_to)
        cmd = f"sudo bash -c {raw!r}" if rip.startswith("/") else raw
        _run_remote(executor, "extraction_command", cmd, timeout_sec=600)

    # (e) install_command
    if member.install_command:
        cmd = member.install_command
        if rip.startswith("/"):
            cmd = f"sudo bash -c {cmd!r}"
        _run_remote(executor, "install_command", cmd, timeout_sec=600)

    # status_command is used ONLY as a post-run liveness probe here. Running
    # it before run_command would fail for packages whose status_command is
    # a health-endpoint check (e.g. the emulator's /api/v1/health), because
    # nothing is running yet. Packages that wire status_command as an
    # "is-installed?" check still get implicitly validated when extraction
    # and install commands succeed above.

    # (g) run_command — start; poll status_command for liveness up to 30s
    if member.run_command:
        _info(f"run_command: {member.run_command}")
        if server.os_family.value == "windows":
            # On Windows the run_command is expected to be self-backgrounding
            # (typically powershell -Command "Start-Process -WindowStyle Hidden ...").
            # Wrapping it in another Start-Process/cmd nest mangles the quoting
            # and hides real errors — execute it directly instead.
            start = member.run_command
        else:
            start = f"nohup bash -lc {member.run_command!r} >/tmp/_vpg_run.log 2>&1 &"
        _info(f"run_command launch: {start}")
        launch = executor.execute(start, timeout_sec=30)
        if launch.stdout.strip():
            for line in launch.stdout.strip().splitlines()[-20:]:
                print(f"         out| {line}")
        if launch.stderr.strip():
            for line in launch.stderr.strip().splitlines()[-20:]:
                print(f"         err| {line}")
        if not launch.success:
            raise CheckFailed(
                f"run_command launch failed (exit={launch.exit_code}). "
                f"stderr={launch.stderr.strip()!r}. Fix run_command, or the "
                f"file/path it references (e.g. extraction placed files in a "
                f"nested subdir)."
            )
        _ok(f"run_command launched (exit={launch.exit_code})")

        # Post-launch visibility probe — dump recently-started processes so the
        # user can see whether their target binary actually came up, without
        # needing a hardcoded process-name field on PackageGroupMember.
        if server.os_family.value == "windows":
            probe = (
                'powershell -Command "Get-Process | Where-Object '
                "{$_.StartTime -gt (Get-Date).AddSeconds(-60)} | "
                'Sort-Object StartTime | Format-Table Name,Id,StartTime -AutoSize | Out-String"'
            )
        else:
            probe = "ps -eo pid,etime,cmd --sort=-start_time | head -15"
        proc_result = executor.execute(probe, timeout_sec=15)
        if proc_result.stdout.strip():
            _info("Recently-started processes on target:")
            for line in proc_result.stdout.strip().splitlines()[-20:]:
                print(f"         ps | {line}")

        if member.status_command:
            liveness_budget_sec = 180
            poll_every_sec = 3
            deadline = time.time() + liveness_budget_sec
            last_result = None
            attempts = 0
            _info(
                f"Polling status_command every {poll_every_sec}s for up to "
                f"{liveness_budget_sec}s: {member.status_command}"
            )
            while time.time() < deadline:
                attempts += 1
                last_result = executor.execute(member.status_command)
                if last_result.success:
                    _ok(
                        f"run_command is alive per status_command "
                        f"(after ~{attempts * poll_every_sec}s)"
                    )
                    break
                # Compact per-attempt line so a long silent poll stops being silent.
                err_snip = (last_result.stderr or "").strip().splitlines()
                err_tail = err_snip[-1] if err_snip else ""
                print(
                    f"         poll#{attempts} exit={last_result.exit_code} "
                    f"err={err_tail[:120]!r}"
                )
                time.sleep(poll_every_sec)
            else:
                stdout = (last_result.stdout if last_result else "").strip()
                stderr = (last_result.stderr if last_result else "").strip()
                raise CheckFailed(
                    f"run_command started but status_command never succeeded "
                    f"within {liveness_budget_sec}s "
                    f"(last exit={last_result.exit_code if last_result else '?'}). "
                    f"stdout={stdout!r} stderr={stderr!r}"
                )
        else:
            _info("No status_command — skipping liveness probe (5s settle)")
            time.sleep(5)

    # (h) output_path exists after run_command (if both set)
    if member.run_command and member.output_path:
        if _is_windows_path(member.output_path):
            probe = (
                f'powershell -Command "if (Test-Path \'{member.output_path}\') '
                f"{{ \'OK\' }} else {{ \'MISSING\' }}\""
            )
        else:
            probe = f"test -e {member.output_path} && echo OK || echo MISSING"
        result = executor.execute(probe)
        if "OK" not in (result.stdout or ""):
            raise CheckFailed(
                f"output_path '{member.output_path}' missing after run_command. "
                f"Fix the output_path field or the run_command."
            )
        _ok(f"output_path exists: {member.output_path}")

    # (i) uninstall_command — best effort cleanup (warn, don't fail)
    if member.uninstall_command:
        cmd = member.uninstall_command
        if rip.startswith("/"):
            cmd = f"sudo bash -c {cmd!r}"
        _info(f"uninstall_command: {cmd}")
        result = executor.execute(cmd, timeout_sec=300)
        if result.success:
            _ok("uninstall_command")
        else:
            print(f"  [WARN] uninstall_command nonzero exit={result.exit_code} — "
                  f"leaving package behind. Fix uninstall_command or clean manually.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    from orchestrator.config.credentials import CredentialsStore
    from orchestrator.config.settings import load_config
    from orchestrator.infra.remote_executor import create_executor
    from orchestrator.models.database import SessionLocal, init_db

    config_path = os.path.join(REPO_ROOT, "orchestrator", "config", "orchestrator.yaml")
    config = load_config(config_path)
    init_db(config.database.url)
    cred_path = os.path.join(REPO_ROOT, "orchestrator", "config", "credentials.json")
    credentials = CredentialsStore(cred_path)
    session = SessionLocal()

    try:
        role = choose_role()
        server = choose_server(session, role)
        group = choose_package_group(session, server, role)
        do_revert = choose_revert()

        if do_revert:
            revert_server(session, credentials, server)
        else:
            _info("Skipping revert — using server in its current state")

        os_string = build_os_string(server)
        _group, member = resolve_member(session, group.id, os_string)

        cred = credentials.get_server_credential(server.id, server.os_family.value)
        orchestrator_url, httpd = start_artifact_server()
        executor = create_executor(
            os_family=server.os_family.value,
            host=server.ip_address,
            username=cred.username,
            password=cred.password,
            orchestrator_url=orchestrator_url,
        )
        try:
            check_member(executor, server, member, group.name)
        finally:
            try:
                executor.close()
            except Exception:
                pass
            if httpd is not None:
                try:
                    httpd.shutdown()
                    httpd.server_close()
                except Exception:
                    pass

        _section("RESULT")
        _ok("All populated fields of the package member validated.")
        return 0

    except CheckFailed as e:
        _section("RESULT")
        _fail("Validation stopped on first failure", detail=str(e))
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 130
    except Exception as e:
        _section("RESULT")
        _fail("Unexpected error", detail=f"{e}\n{traceback.format_exc()}")
        return 2
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
