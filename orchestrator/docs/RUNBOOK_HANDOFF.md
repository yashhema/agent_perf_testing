# Runbook Handoff — 2026-04-26

Goal: ship an **engineer-facing runbook** (separate from the design docs)
that walks an operator through every action they need to perform an
end-to-end test, using real screenshots from the live UI.

This is the handoff for the NEXT session. The screen-capture tool is
already in place; the runbook itself still needs to be assembled.

---

## What's done

`setup/capture_runbook_screens.py` — headless Playwright script that
logs into the orchestrator, walks every page in the runbook flow, and
saves PNG screenshots to `~/.runbook_screens/<ts>/` with a manifest.

```
pip install playwright
python -m playwright install chromium

python setup/capture_runbook_screens.py \
    --base-url http://localhost:8000 \
    --username admin --password '...' \
    --os-baseline-id 17 \
    --grouped-batch-id 7 \
    --child-run-id 20 \
    --server-id 7
```

Pass real ids so screens reflect the operator's lab, not empty-state
forms. The script captures: login, agents (+ detection-rule modal),
installers, servers (+ Revert-to-OS), baseline tests list (hierarchical),
new baseline wizard, new grouped-test form, grouped-test detail,
child-run view, dashboard, results page (+ comparison detail modal).

If pages or selectors have shifted between sessions, individual section
functions (`capture_agents`, `capture_grouped_test_form`, …) are
isolated and easy to tweak.

---

## What's still TO DO

### 1. Run the capture script in the lab (5 min)

Pick real ids that exist in the orchestrator's DB. Without them the
script silently skips the corresponding screenshots — no failure, just
a smaller set.

### 2. Author `orchestrator/docs/RUNBOOK.md`

Structure (recommended):

```markdown
# Performance Testing Orchestrator — Engineer Runbook

## 1. Introduction
   - What this system does (one paragraph)
   - The three components: orchestrator, emulator (on targets), loadgen (JMeter)
   - Two execution modes: live-compare vs baseline-compare
   - Two test types you'll see: new_baseline (OS-only), compare (with agents)

## 2. Concepts (no UI yet)
   - Server, Lab, Snapshot tree
   - Agent, AgentSet (= SubgroupDefinition), AgentInstaller
   - Detection Rule: os_regex + service_regex + monitored_directories
   - Test Batch (Grouped Test) and its three Phases (A snapshot, B child create, C run)
   - Comparison engine: pooled cycles → Cohen's d → verdict via rule presets

## 3. One-time setup
   - 3.1 Add a Server (screenshot 04_servers_list.png)
   - 3.2 Add Agents + their Detection Rules
         (screenshots 02_agents_list.png, 02_agents_detection_modal.png)
       Important: service_regex MUST match every child process the agent
       spawns (alternation). Names are case-sensitive.
   - 3.3 Add Agent Installers (screenshot 03_installers_list.png)
       os_match_regex format: '{vendor_family}/{major_ver}' e.g. 'rhel/9'
   - 3.4 Define Agent Sets (combinations of agents to test together)

## 4. Prepare a server
   - Click Prepare to revert/clean/install prereqs/take root snapshot
   - Per-server actions: Take Root Snapshot, Revert-to-OS Snapshot,
     Verify (screenshot 11_server_revert_progress.png — 5 steps incl.
     baseline cleanliness check)

## 5. Create an OS-level baseline test
   - From /baseline-tests/create
     (screenshot 05_baseline_create_step1.png)
   - test_type=new_baseline, pick servers, pick load profiles, cycles=2
   - Run it. Wait for completed.

## 6. Create a Grouped Test from the OS baseline
   - From completed OS-level test, click "New Grouped Test"
   - On the form (screenshot 06_grouped_test_form.png):
       - Per-server snapshot summary auto-populates from parent test
       - Pick agent_sets to test
       - Tick "Clean up existing non-OS snapshots" if rerunning
   - Submit.

## 7. Run the Grouped Test
   - Detail page (screenshot 07_grouped_test_detail.png)
   - Phase A: snapshots auto-create per (server, agent_set). One row
     per slot. status='completed' = good.
   - When status='creating_tests' (yellow badge, banner says "click
     Create Child Tests"), click that button.
   - Phase B: child runs created (one per agent_set). status='ready'.
   - Click Run. Phase C executes serially.
   - Recovery buttons: Retry Snapshots (failed Phase A only), Resume
     (failed Phase C), Delete Child Tests, Delete All Snapshots.

## 8. View child test results
   - Open a child run. View page shows the simplified target row
     (screenshot 08_child_run_view.png) with Parent OS Group + Test
     Snapshot only.
   - Dashboard (screenshot 09_test_run_dashboard.png) shows live
     state machine + calibration progress.
   - Results (screenshot 10_results_top.png):
       - Verdict banner at top (passed/warning/failed)
       - **System CPU% — base vs initial** card: avg/p50/p90/p95/p99/max
         each cell shows base / initial / Δ% (color-coded)
       - Comparison Results table (one row per pooled comparison)
       - Click "Detail" on a row → modal with per-rule evaluation
         (screenshot 10_results_detail_modal.png)

## 9. Diagnostics
   - setup/snapshot_tester.py — manually create/delete/revert test_*
     snapshots; revert mode shows live monitored processes
   - setup/dump_test_stats.py <run_id> — pooled CPU summary, Cohen's d,
     per-process breakdown
   - setup/reprocess_pooled_comparison.py <ids…> — recompute pooled
     comparison rows from existing stats files (no re-execution)
   - setup/verify_winrm_soak.py — hammer WinRM on a host to find
     intermittent dropouts
   - setup/verify_agent_installer.py — round-trip install/uninstall
     verification

## 10. Tuning verdicts
    - Rule presets in services/rule_templates.py: Standard, Strict, Lenient
    - Standard CPU avg threshold = 10% (critical). Often too tight for
      EDR agents under load — switch to Lenient on agents page.
    - For multi-process agents (Falcon, Tanium): regex MUST cover every
      child or aggregation will under-count.

## Appendix
   - URL → screenshot mapping
   - Common errors and fixes
```

### 3. Trim screenshots if needed

Full-page screenshots can be tall (1600x4000px). For a runbook, often a
viewport-only crop is enough. Adjust `full_page=False` in `c.shot(...)`
calls if the runbook needs tighter visuals.

### 4. Decide on output format

Two reasonable choices:
- **Markdown + screenshots committed under `docs/runbook/`** — easy to
  view on GitHub, easy to update.
- **Single PDF** — produced via `pandoc docs/RUNBOOK.md -o runbook.pdf`
  with screenshots inlined.

User will decide. The screenshots themselves are produced by the script
either way.

---

## Open items that are NOT runbook-related but should be tracked

These came up during the session leading to this handoff and are
unfinished:

1. **Verify the user's reprocess_pooled_comparison.py recovers data.**
   The relative-path resolver was extended to also try
   `<ancestor>/orchestrator/<path>` (commit 924e6b5). User confirmed
   their stats files live at `orchestrator/results/...`. Last unverified
   step: re-running `python setup/reprocess_pooled_comparison.py 20 21`
   from `setup/` should now find the files and produce one good
   pooled `vs_baseline` row per (target, LP).

2. **Verify the new pooled-cycles comparison logic on a fresh run.**
   `core/baseline_orchestrator._do_comparison` was rewritten (commit
   9950b45) to pool every cycle's stats into one comparison call.
   Existing tests all ran under the per-cycle code; the next end-to-end
   test will be the first to exercise the new path natively.

3. **Verdict thresholds may still be too strict for EDR agents.**
   Standard preset's `agent_cpu_avg < 10%` and `jtl_throughput_delta_pct
   > -5%` trip easily for Tanium/Falcon under load. After the runbook
   ships, consider switching the lab default to Lenient or tuning
   per-agent on the agents page.

4. **Edit-mode "Group" dropdown** for grouped-test child target rows
   is now hidden in view mode (commit 9d96ed2 simplified UI), but
   edit-mode still shows the original 4-dropdown layout. Worth a follow-
   up if anyone tries to edit a grouped-test child.

5. **Migrations still pending on prod**:
   - `add_monitored_directories_and_server_output_folders.sql`
   - `add_verifying_status_to_tbsss_postgres.sql`
   - `add_grouped_tests_postgres.sql` (if not yet applied)

---

## Files of note for the next session

- `setup/capture_runbook_screens.py` — the screenshot tool
- `setup/snapshot_tester.py` — main diagnostic/manual tool, referenced
  in section 9 of the runbook
- `setup/dump_test_stats.py`, `setup/reprocess_pooled_comparison.py` —
  also section 9
- `services/rule_templates.py` — preset rule thresholds (section 10)
- `templates/baseline_tests/results.html` — the "System CPU% — base vs
  initial" card was added 2026-04-26 (commit 9950b45+); section 8 of
  the runbook should highlight it
