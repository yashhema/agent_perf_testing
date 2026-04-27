#!/usr/bin/env python3
"""Headless screen capture for the orchestrator runbook.

Walks every page an engineer needs to learn, takes screenshots,
saves them to ~/.runbook_screens/<ts>/ with predictable filenames
that match section anchors in the runbook markdown.

Pass real ids (--os-baseline-id, --grouped-batch-id, --child-run-id,
--server-id) so the screens reflect the operator's lab, not generic
"empty state" forms.

Usage:
  pip install playwright && python -m playwright install chromium

  python setup/capture_runbook_screens.py \\
      --base-url http://localhost:8000 \\
      --username admin --password 'secret' \\
      --os-baseline-id 17 \\
      --grouped-batch-id 7 \\
      --child-run-id 20 \\
      --server-id 7

  # Skip auth (use existing token in localStorage):
  python setup/capture_runbook_screens.py \\
      --base-url http://localhost:8000 \\
      --token 'eyJhbGc...'

Output:
  ~/.runbook_screens/<ts>/
      01_login.png
      02_agents_list.png
      02_agents_detection_modal.png
      03_installers_list.png
      04_servers_list.png
      05_baseline_tests_list.png
      05_baseline_tests_create_step1.png
      ...
      MANIFEST.txt   — one line per screenshot with description
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import zipfile
from datetime import datetime
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright, Page, TimeoutError as PlaywrightTimeout
except ImportError:
    print(
        "ERROR: playwright not installed. Run:\n"
        "    pip install playwright\n"
        "    python -m playwright install chromium",
        file=sys.stderr,
    )
    sys.exit(2)


class Capture:
    def __init__(self, page: Page, out_dir: Path, base_url: str):
        self.page = page
        self.out = out_dir
        self.base = base_url.rstrip("/")
        self.manifest: list[tuple[str, str]] = []  # (filename, description)
        out_dir.mkdir(parents=True, exist_ok=True)

    def goto(self, path: str, *, wait_for: str | None = None, sleep: float = 0.6):
        url = self.base + path if path.startswith("/") else path
        self.page.goto(url, wait_until="domcontentloaded")
        if wait_for:
            try:
                self.page.wait_for_selector(wait_for, timeout=10_000)
            except PlaywrightTimeout:
                print(f"  [warn] selector {wait_for!r} not found on {path}; capturing anyway")
        time.sleep(sleep)

    def shot(self, filename: str, description: str, *, full_page: bool = True):
        path = self.out / filename
        self.page.screenshot(path=str(path), full_page=full_page)
        size_kb = path.stat().st_size // 1024
        print(f"  + {filename}  ({size_kb} KB)  — {description}")
        self.manifest.append((filename, description))

    def click_safe(self, selector: str, timeout_ms: int = 4000) -> bool:
        try:
            self.page.click(selector, timeout=timeout_ms)
            return True
        except PlaywrightTimeout:
            print(f"  [warn] could not click {selector!r}")
            return False


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------
def login_via_form(page: Page, base_url: str, username: str, password: str) -> str:
    """Drive the on-page login form (same path as the SPA: URLSearchParams
    body to /api/auth/login). After submit, JWT is in localStorage."""
    page.goto(base_url + "/login", wait_until="domcontentloaded")
    page.fill("#username", username)
    page.fill("#password", password)
    page.click("#btn-login")
    # Wait for redirect to /admin/dashboard or for token to land in storage
    for _ in range(40):  # ~8s
        token = page.evaluate("localStorage.getItem('auth_token')")
        if token:
            return token
        time.sleep(0.2)
    err = page.evaluate(
        "document.getElementById('login-error')?.textContent || ''"
    )
    raise RuntimeError(f"login failed: {err.strip() or 'no token after submit'}")


def install_token(page: Page, base_url: str, token: str):
    page.goto(base_url + "/login", wait_until="domcontentloaded")
    page.evaluate(f"localStorage.setItem('auth_token', '{token}')")


# ---------------------------------------------------------------------------
# Section captures
# ---------------------------------------------------------------------------
def capture_login_screen(c: Capture):
    c.goto("/login", wait_for="form, input[type=password]")
    c.shot("01_login.png", "Login screen")


def capture_agents(c: Capture):
    c.goto("/admin/agents", wait_for="table, .table")
    c.shot("02_agents_list.png", "Agents admin: full list with detection-rule counts")
    # Click first agent to expand its detection rules
    if c.click_safe("table tbody tr:first-child a, table tbody tr:first-child button"):
        time.sleep(0.5)
        c.shot("02_agents_detection_rules.png", "Agent detail: detection rules list (Edit + Delete)")
    # Open the Add Detection Rule modal
    if c.click_safe("button:has-text('Add Detection Rule'), button[onclick*='showAddDetectionRule']"):
        time.sleep(0.5)
        c.shot("02_agents_detection_modal.png",
               "Add Detection Rule modal: OS regex, service_regex (alternation hint), monitored_directories")
        # Close modal so it doesn't stack
        c.click_safe("button.btn-close, button[data-bs-dismiss='modal']")


def capture_installers(c: Capture):
    c.goto("/admin/agent-installers", wait_for="#agents-body")
    # Wait for the agents table to actually render rows (it loads via fetch)
    try:
        c.page.wait_for_function(
            "document.querySelectorAll('#agents-body tr').length > 0 && "
            "!document.querySelector('#agents-body tr td.text-muted')",
            timeout=10_000,
        )
    except PlaywrightTimeout:
        print("  [warn] agents-body did not populate; capturing anyway")
    time.sleep(0.4)
    c.shot("03_installers_list.png",
           "Agent Installers admin: per-agent rows (Falcon, Tanium, ...). "
           "Click an agent to see its installers.")
    # Page exposes selectAgent(id) — call it directly for the first agent (id=1)
    try:
        c.page.evaluate("selectAgent(1)")
        c.page.wait_for_selector("#installers-panel:not([style*='display:none'])",
                                 timeout=8_000)
        # Wait for installers list to populate
        c.page.wait_for_function(
            "document.querySelectorAll('#installers-body tr').length > 0 && "
            "!document.querySelector('#installers-body tr td.text-muted')",
            timeout=8_000,
        )
        time.sleep(0.6)
        c.shot("03b_installers_for_agent.png",
               "Installers for a single agent: per-OS regex rows "
               "(Edit / Delete / + Add Installer for this Agent)")
    except (PlaywrightTimeout, Exception) as e:
        print(f"  [warn] selectAgent(1) failed: {e}")

    # Edit modal — populated with real values from installer id=4
    try:
        c.page.evaluate("showEditInstaller(4)")
        c.page.wait_for_selector("#installer-modal.show", timeout=8_000)
        time.sleep(0.8)
        c.shot("03e_installer_edit_modal.png",
               "Edit Installer modal: all fields populated — OS regex, "
               "timeout, Agent Package (URL/download/extract), optional "
               "Script Package, install/uninstall steps, status command")
        c.page.evaluate(
            "bootstrap.Modal.getInstance(document.getElementById('installer-modal'))?.hide()"
        )
        time.sleep(0.4)
    except (PlaywrightTimeout, Exception) as e:
        print(f"  [warn] showEditInstaller(4) failed: {e}")


def capture_agent_sets(c: Capture):
    c.goto("/admin/subgroup-definitions", wait_for="#sg-body")
    try:
        c.page.wait_for_function(
            "document.querySelectorAll('#sg-body tr').length > 0 && "
            "!document.querySelector('#sg-body tr td.text-muted')",
            timeout=10_000,
        )
    except PlaywrightTimeout:
        print("  [warn] sg-body did not populate; capturing anyway")
    time.sleep(0.4)
    c.shot("03c_agent_sets_list.png",
           "Agent Sets (subgroup-definitions) list: each row is a named "
           "combination of agents tested together as one child run")
    # Page exposes showEdit(id) — open edit modal for first agent set (id=1)
    try:
        c.page.evaluate("showEdit(1)")
        c.page.wait_for_selector("#sg-modal.show", timeout=8_000)
        time.sleep(0.6)
        c.shot("03d_agent_sets_edit.png",
               "Edit Agent Set modal: name + description + member agents picker")
        c.page.evaluate(
            "bootstrap.Modal.getInstance(document.getElementById('sg-modal'))?.hide()"
        )
    except (PlaywrightTimeout, Exception) as e:
        print(f"  [warn] showEdit(1) failed: {e}")


def capture_servers(c: Capture):
    c.goto("/admin/servers", wait_for="table, .table")
    c.shot("04_servers_list.png",
           "Servers admin: hostname, OS, role, snapshot id, action icons "
           "(Prepare, Snapshot, Revert-to-OS, Verify)")


def capture_baseline_tests_list(c: Capture):
    c.goto("/baseline-tests", wait_for="table, .table")
    c.shot("05_baseline_tests_list.png",
           "Baseline Tests list: hierarchy (OS-level → Grouped Test → Individual run)")


def capture_baseline_test_create(c: Capture):
    c.goto("/baseline-tests/create", wait_for="#inp-name, #sel-template")
    c.shot("05_baseline_create_step1.png",
           "New Baseline Test wizard: Name, Lab, Template Type, Test Type, cycles")


def capture_grouped_test_form(c: Capture, parent_id: int | None):
    if not parent_id:
        return
    c.goto(f"/admin/test-batches/new?parent_id={parent_id}",
           wait_for="#inp-name, #servers-body")
    c.shot("06_grouped_test_form.png",
           "New Grouped Test form: parent OS test, per-server snapshot summary, "
           "agent-set picker, installer coverage, cleanup checkbox")


def capture_grouped_test_detail(c: Capture, batch_id: int | None):
    if not batch_id:
        return
    c.goto(f"/admin/test-batches/{batch_id}",
           wait_for="#header-body, #action-buttons")
    c.shot("07_grouped_test_detail.png",
           "Grouped Test detail: phase A status, action buttons "
           "(Create Child Tests, Run, Retry Snapshots, Resume, Cancel, "
           "Delete Child Tests, Delete All Snapshots), OS layer drilldown")


def capture_child_run_view(c: Capture, child_run_id: int | None):
    if not child_run_id:
        return
    c.goto(f"/baseline-tests/{child_run_id}/view",
           wait_for="#inp-name, #targets-container")
    c.shot("08_child_run_view.png",
           "Grouped-test child view: simplified target row "
           "(Parent OS Group + Test Snapshot only), agent-set banner")


def capture_dashboard(c: Capture, run_id: int | None):
    if not run_id:
        return
    c.goto(f"/baseline-tests/{run_id}/dashboard", wait_for="body")
    c.shot("09_test_run_dashboard.png",
           "Test Run dashboard: live state machine, calibration progress, per-cycle outcomes")


def capture_results(c: Capture, run_id: int | None):
    if not run_id:
        return
    c.goto(f"/baseline-tests/{run_id}/results", wait_for="body")
    c.shot("10_results_top.png",
           "Results page: verdict banner, System CPU% base-vs-initial table, "
           "summary section")
    # If there's a comparison detail button, open it
    if c.click_safe("button:has-text('Detail'):not([disabled])"):
        time.sleep(0.6)
        c.shot("10_results_detail_modal.png",
               "Comparison detail modal: per-rule evaluations, percentile breakdowns, Cohen's d")
        c.click_safe("button.btn-close, button[data-bs-dismiss='modal']")


def capture_server_detail(c: Capture, server_id: int | None):
    if not server_id:
        return
    # Some deployments have /admin/servers/{id} or modal from list; just stay on list
    c.goto("/admin/servers", wait_for="table")
    if c.click_safe(f"button[onclick*='revertToOsSnapshot({server_id})']", timeout_ms=2000):
        time.sleep(1.0)
        c.shot("11_server_revert_progress.png",
               "Server admin: per-row Revert-to-OS-Snapshot panel "
               "(5 steps, baseline cleanliness check at end)")
        c.click_safe("button.btn-close")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--base-url", default="http://localhost:8000",
                   help="default http://localhost:8000")
    p.add_argument("--username", default="admin",
                   help="for form login (default admin)")
    p.add_argument("--password", default="admin",
                   help="default admin")
    p.add_argument("--token", help="pre-existing JWT (overrides username/password)")
    p.add_argument("--os-baseline-id", type=int, default=17,
                   help="completed new_baseline test_run id (default 17)")
    p.add_argument("--grouped-batch-id", type=int, default=1,
                   help="TestBatch id for the grouped-test detail page (default 1)")
    p.add_argument("--child-run-id", type=int, default=20,
                   help="grouped-test child BaselineTestRun id (default 20)")
    p.add_argument("--server-id", type=int, default=7,
                   help="ServerORM id for the per-row Revert-to-OS demo (default 7)")
    p.add_argument("--viewport", default="1600x1000",
                   help="WxH (default 1600x1000)")
    p.add_argument("--email-to", default="rajesh.bhardwaj@fiserv.com",
                   help="send zipped output to this address (set empty to disable)")
    p.add_argument("--no-email", action="store_true",
                   help="skip emailing the zip")
    args = p.parse_args()

    width, height = (int(x) for x in args.viewport.lower().split("x"))
    ts = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    out_dir = Path(os.path.expanduser("~")) / ".runbook_screens" / ts

    print(f"# capture_runbook_screens.py  run={ts}")
    print(f"# base_url = {args.base_url}")
    print(f"# out_dir  = {out_dir}")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()

        try:
            if args.token:
                install_token(page, args.base_url, args.token)
            else:
                token = login_via_form(page, args.base_url, args.username, args.password)
                print(f"# logged in (token len={len(token)})")
        except Exception as e:
            print(f"FATAL: auth failed: {e}", file=sys.stderr)
            browser.close()
            return 1

        c = Capture(page, out_dir, args.base_url)
        try:
            capture_login_screen(c)
            capture_agents(c)
            capture_installers(c)
            capture_agent_sets(c)
            capture_servers(c)
            capture_baseline_tests_list(c)
            capture_baseline_test_create(c)
            capture_grouped_test_form(c, args.os_baseline_id)
            capture_grouped_test_detail(c, args.grouped_batch_id)
            capture_child_run_view(c, args.child_run_id)
            capture_dashboard(c, args.child_run_id)
            capture_results(c, args.child_run_id)
            capture_server_detail(c, args.server_id)
        finally:
            browser.close()

        # Manifest
        manifest = out_dir / "MANIFEST.txt"
        with manifest.open("w", encoding="utf-8") as fh:
            for filename, desc in c.manifest:
                fh.write(f"{filename}\t{desc}\n")
        print(f"\nDone. {len(c.manifest)} screenshot(s) in {out_dir}")
        print(f"      manifest: {manifest}")

    # Zip the output folder
    zip_path = out_dir.with_suffix(".zip")
    print(f"\n# zipping -> {zip_path}")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(out_dir.iterdir()):
            zf.write(f, arcname=f"runbook_screens_{ts}/{f.name}")
    print(f"  zip size: {zip_path.stat().st_size // 1024} KB")

    # Email via local mail command
    if args.no_email or not args.email_to:
        print("# email skipped")
        return 0

    subject = f"Runbook screenshots {ts}"
    body = (
        f"Runbook screenshot capture complete.\n\n"
        f"Run id : {ts}\n"
        f"Folder : {out_dir}\n"
        f"Screens: {len(c.manifest)}\n"
    )
    cmd = ["mail", "-s", subject, "-a", str(zip_path), args.email_to]
    print(f"# mailing -> {args.email_to}")
    print(f"  cmd: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, input=body, text=True,
                              capture_output=True, timeout=120)
        if proc.returncode != 0:
            print(f"  [error] mail rc={proc.returncode}: {proc.stderr.strip()}",
                  file=sys.stderr)
            return 1
        print("  mail sent.")
    except FileNotFoundError:
        print("  [error] 'mail' command not found. Install mailx: "
              "sudo dnf install mailx", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
