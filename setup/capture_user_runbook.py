#!/usr/bin/env python3
"""Capture screenshots for the Application-User runbook against a LIVE
orchestrator, driving the real UI with Playwright as the `user` role.

Prereqs: orchestrator running on --base-url, a completed OS baseline
(--parent-id), an agent set containing the primary agent, and an installer
that matches the baseline servers' OS. A `user`-role account (--username).

For 12_logs_tab.png to be useful, --results-run-id must be a run whose log
files are STILL ON DISK (the logs list is read from disk, not the DB) —
otherwise the shot is an empty "No logs found" panel and the script warns.

    python setup/capture_user_runbook.py \
        --base-url http://127.0.0.1:8000 \
        --username appuser --password appuser123 \
        --admin-user admin --admin-pass admin \
        --parent-id 17 --agent-set-id 1 --primary-agent-id 1 \
        --batch-id 1 --results-run-id 20

Outputs PNGs into docs/runbook_user_screenshots/.
"""
from __future__ import annotations
import argparse
import sys
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

OUT = Path(__file__).resolve().parents[1] / "docs" / "runbook_user_screenshots"


def token_for(base, user, pw):
    r = requests.post(f"{base}/api/auth/login", data={"username": user, "password": pw})
    r.raise_for_status()
    return r.json()["access_token"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--username", default="appuser")
    ap.add_argument("--password", default="appuser123")
    ap.add_argument("--parent-id", type=int, required=True)
    ap.add_argument("--agent-set-id", type=int, required=True)
    ap.add_argument("--primary-agent-id", type=int, required=True)
    ap.add_argument("--batch-id", type=int, default=None)
    ap.add_argument("--results-run-id", type=int, required=True)
    a = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    base = a.base_url.rstrip("/")
    utok = token_for(base, a.username, a.password)
    print("user token acquired")

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1440, "height": 900},
                                   device_scale_factor=2)
        page = ctx.new_page()

        def set_token(tok):
            page.goto(f"{base}/login")
            page.evaluate("t => localStorage.setItem('auth_token', t)", tok)

        def shot(name, full=True):
            page.wait_for_timeout(700)
            page.screenshot(path=str(OUT / name), full_page=full)
            print("  wrote", name)

        # 1) Login page (logged out)
        page.goto(f"{base}/login")
        page.wait_for_selector("#login-form")
        shot("01_login.png", full=False)

        # Authenticate as the user role for the rest.
        set_token(utok)

        # 2) Dashboard (trimmed nav)
        page.goto(f"{base}/admin/dashboard")
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(1200)
        shot("02_dashboard.png")

        # 3) Tests list
        page.goto(f"{base}/os-level-tests")
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(1200)
        shot("03_tests_list.png")

        # 4) Grouped test form + drive to the version editor
        page.goto(f"{base}/admin/test-batches/new?parent_id={a.parent_id}")
        page.wait_for_load_state("networkidle")
        page.wait_for_selector(".server-cb", timeout=15000)
        page.wait_for_selector(".aset-cb", timeout=15000)
        # select all servers + the target agent set
        for cb in page.query_selector_all(".server-cb"):
            cb.check()
        page.check(f"#aset-{a.agent_set_id}")
        page.wait_for_timeout(600)
        # pick the primary agent -> triggers the version editor
        page.select_option("#inp-main-agent", str(a.primary_agent_id))
        page.evaluate("renderPrimaryAgentVersions()")
        page.wait_for_selector("#primary-version-card select", timeout=15000)
        page.wait_for_timeout(600)
        page.evaluate("window.scrollTo(0,0)")
        shot("04_grouped_test_form.png")

        # 5) Version editor — existing version selected
        card = page.query_selector("#primary-version-card")
        card.scroll_into_view_if_needed()
        page.wait_for_timeout(400)
        card.screenshot(path=str(OUT / "05_version_card.png"))
        print("  wrote 05_version_card.png")

        # 6) Version editor — Add new version, filled in
        page.get_by_role("button", name="Add new version").first.click()
        page.wait_for_timeout(400)
        inputs = page.query_selector_all("#primary-version-card #pv-fields-4 input, "
                                         "#primary-version-card [id^='pv-fields-'] input")
        if len(inputs) >= 2:
            inputs[0].fill("7.18.0")
            inputs[1].fill("https://nexus.giolab.local/repo/falcon/agent-7.18.0.rpm")
        page.wait_for_timeout(300)
        card = page.query_selector("#primary-version-card")
        card.scroll_into_view_if_needed()
        card.screenshot(path=str(OUT / "06_version_addnew.png"))
        print("  wrote 06_version_addnew.png")

        # 7) Grouped test detail
        if a.batch_id:
            page.goto(f"{base}/admin/test-batches/{a.batch_id}")
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(1500)
            shot("07_grouped_test_detail.png")

        # 8) Run dashboard
        page.goto(f"{base}/baseline-tests/{a.results_run_id}/dashboard")
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(1500)
        shot("08_run_dashboard.png")

        # 9) Results page (summary)
        page.goto(f"{base}/baseline-tests/{a.results_run_id}/results")
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(1800)
        shot("09_results.png")

        # 10) Comparison detail modal
        try:
            page.get_by_role("button", name="Detail").first.click()
            page.wait_for_timeout(1000)
            shot("10_results_detail_modal.png", full=False)
            # close modal
            page.keyboard.press("Escape")
            page.wait_for_timeout(400)
        except Exception as e:
            print("  detail modal skipped:", e)

        # 11) Default Charts tab (download/email buttons)
        try:
            page.click("#tab-defaults-btn")
            page.wait_for_timeout(1500)
            shot("11_default_charts.png")
        except Exception as e:
            print("  default charts skipped:", e)

        # 12) Logs tab (per-file download buttons; no SSH needed)
        try:
            page.click("#tab-logs-btn")
            # loadLogsTab() fetches /logs on click; wait for the table (or the
            # "no logs" notice) to replace the placeholder before shooting.
            page.wait_for_function(
                "!document.querySelector('#logs-content')"
                ".textContent.includes('Click the Logs tab')",
                timeout=15000,
            )
            page.wait_for_timeout(1200)
            shot("12_logs_tab.png")
            if "No logs" in (page.query_selector("#logs-content").inner_text() or ""):
                print("  WARNING: 12_logs_tab.png shows an EMPTY logs list — pick a"
                      " --results-run-id whose logs are still on disk.")
        except Exception as e:
            print("  logs tab skipped:", e)

        # 13) Data Export page (Baseline -> Batch -> Individual tree + chips).
        #     Expand the first baseline so a batch and its individuals show.
        try:
            page.goto(f"{base}/data-export")
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(1200)
            first = page.query_selector("#tree [id^='chev-b-']")
            if first:
                first.click()
                page.wait_for_timeout(500)
                bt = page.query_selector("#tree [id^='chev-bt-']")
                if bt:
                    bt.click()
                    page.wait_for_timeout(500)
            shot("13_data_export.png")
        except Exception as e:
            print("  data export skipped:", e)

        browser.close()
    print("DONE ->", OUT)


if __name__ == "__main__":
    sys.exit(main())
