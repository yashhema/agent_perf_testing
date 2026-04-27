# Performance Testing Orchestrator — Engineer Runbook

End-to-end operational guide for running agent performance tests with
the orchestrator. Screenshots in this document are placeholders that
the build script (`setup/build_runbook.py`) replaces with base64
data URIs when producing the shippable copy.

---

## 1. Introduction

The orchestrator measures the performance overhead an agent adds to a
server under load. A test compares the same server running with and
without the agent installed, on identical snapshots, with identical
synthetic load.

Three components:

- **Orchestrator** — this web app. Schedules tests, tracks state,
  runs comparisons, serves the UI.
- **Emulator** — a small process deployed onto each target server. Runs
  the actual workload sample and reports stats back.
- **Loadgen** — JMeter host that generates synthetic HTTP load against
  the targets.

Two execution modes (set per lab):

- **live-compare** — every test runs both base (no agent) and initial
  (with agent) snapshots side-by-side. Used in cloud labs (Vultr).
- **baseline-compare** — base data is captured once and stored;
  later tests run only the agent snapshot and compare against the
  stored baseline. Used in on-prem labs (Proxmox / vSphere).

Two test types you'll see in the UI:

- **new_baseline** — calibrate the load profile, run the OS-only
  snapshot, store everything. No comparison.
- **compare** — run an agent snapshot and compare it (raw deltas
  against stored base, or normalized ratios if recalibrated).

![Login screen](01_login.png)

---

## 2. Concepts

- **Server** — a VM in a lab, identified by hostname/IP and a
  hypervisor handle.
- **Lab** — a group of servers sharing a hypervisor and execution mode.
- **Snapshot tree** — mirrors the hypervisor's snapshot hierarchy.
  Every tested snapshot stores its own complete record (calibration,
  JMX, stats, JTL).
- **Agent** — the software being measured (e.g., Tanium, Falcon).
- **Detection Rule** — how the orchestrator recognizes an agent on a
  host: `os_regex` + `service_regex` + `monitored_directories`. The
  `service_regex` MUST match every child process the agent spawns
  (use alternation), or aggregation will under-count CPU.
- **Agent Installer** — per-OS install/uninstall commands. Matched
  against a server's `{vendor_family}/{major_ver}` (e.g., `rhel/9`).
- **AgentSet** — a named combination of agents tested together as a
  unit (a.k.a. SubgroupDefinition).
- **Test Batch (Grouped Test)** — runs an OS baseline plus one child
  test per agent set, in three phases: A (snapshot), B (child run
  creation), C (execute serially).
- **Comparison engine** — pools every cycle's stats per `(target, LP)`,
  computes Cohen's d, applies a rule preset (Standard / Strict /
  Lenient) to produce a verdict.

---

## 3. One-time setup

### 3.1 Servers

Add each server with hostname, hypervisor, OS family, and role.

![Servers admin](04_servers_list.png)

### 3.2 Agents and detection rules

Add an agent, then attach one or more detection rules.

![Agents list](02_agents_list.png)

Click an agent to manage its rules:

![Agent detection rules](02_agents_detection_rules.png)

The Add Detection Rule modal:

![Add Detection Rule modal](02_agents_detection_modal.png)

Field notes:

- **`os_regex`** — matches `{vendor_family}/{major_ver}`. Examples:
  `rhel/(8|9)`, `windows/2019`.
- **`service_regex`** — case-sensitive, matches every child process the
  agent spawns. For multi-process agents (Falcon, Tanium) use
  alternation: `falcon-sensor|csagent|csfalconservice`.
- **`monitored_directories`** — comma-separated paths watched for I/O
  hotspots during the run.

### 3.3 Agent installers

Per-OS install/uninstall commands. The top-level page lists agents:

![Installers admin](03_installers_list.png)

Click an agent (e.g., Falcon, id=1) to expand its per-OS installer
rows. Each row carries an `os_match_regex` and Edit / Delete actions,
plus a **+ Add Installer for this Agent** button.

![Installers for a single agent](03b_installers_for_agent.png)

`os_match_regex` follows the same `{vendor_family}/{major_ver}` shape
used by detection rules. The orchestrator picks the first matching
installer for the server's OS at deploy time.

### 3.4 Agent sets

Defined under `/admin/subgroup-definitions`. Each row is a named
combination of agents tested together as a unit — one child run per
agent set inside a Grouped Test.

![Agent Sets list](03c_agent_sets_list.png)

Edit opens a modal showing the member agents:

![Edit Agent Set modal](03d_agent_sets_edit.png)

---

## 4. Prepare a server

From the Servers list, click **Prepare** on a row to:

1. Revert to the OS root snapshot (or take one if missing).
2. Clean up any stray agent state.
3. Install prerequisites (emulator, monitoring helpers).
4. Take the verified OS root snapshot.
5. Run a baseline cleanliness check.

![Server revert/prepare panel](11_server_revert_progress.png)

If the cleanliness check fails, the panel shows what's still on disk
or in the process list. Resolve manually, then rerun.

Per-server quick actions on the same row: **Take Root Snapshot**,
**Revert-to-OS Snapshot**, **Verify**.

---

## 5. Create an OS-level baseline test

Open `/baseline-tests/create`.

![Baseline test create wizard](05_baseline_create_step1.png)

Fields:

- **Name** — descriptive, e.g. `rhel9-baseline-2026Q2`.
- **Lab** — selects execution mode (live-compare / baseline-compare).
- **Template Type** — picks the load profile (LP) family.
- **Test Type** — choose `new_baseline` for an OS-only baseline.
- **Cycles** — at least 2 (consistency validation). 3 is typical.
- **Servers** — pick the targets you prepared in section 4.
- **Load Profiles** — one or more LPs to exercise.

Submit and wait for `completed`. Re-running needs the targets reverted
to a clean OS snapshot.

The list view shows a hierarchical tree of OS-level tests, their
grouped children, and individual runs:

![Baseline tests list](05_baseline_tests_list.png)

---

## 6. Create a Grouped Test from the OS baseline

From a completed OS-level test, click **New Grouped Test**.

![Grouped test form](06_grouped_test_form.png)

The form auto-populates the per-server snapshot summary from the
parent OS test. Then:

- **Pick agent sets** to test against this OS baseline.
- **Tick "Clean up existing non-OS snapshots"** if rerunning over a
  previous attempt — leaves the OS root intact, removes the agent
  snapshots underneath.
- **Installer coverage** is shown per (server, agent_set) — red rows
  mean a missing installer; fix in 3.3 before submitting.

Submit. Phase A snapshot creation kicks off automatically.

---

## 7. Run the Grouped Test

Open the Grouped Test detail page.

![Grouped test detail](07_grouped_test_detail.png)

Phase A: snapshots are created per `(server, agent_set)` slot.
- One row per slot. `status='completed'` = good.
- On failure, **Retry Snapshots** retries failed slots only.

Phase B: when `status='creating_tests'` (yellow badge, banner says
"click Create Child Tests"), click that button. The orchestrator
creates one child run per agent_set with `test_type=compare` and
`compare_snapshot_id` set to the parent OS root.

Phase C: child runs become `status='ready'`. Click **Run** — the
batch executes children serially.

Recovery actions:

- **Retry Snapshots** — Phase A failures only.
- **Resume** — restart a failed Phase C from the last known state.
- **Cancel** — stop the batch.
- **Delete Child Tests** — drop Phase B/C state, keep snapshots.
- **Delete All Snapshots** — wipe Phase A; rerun from scratch.

---

## 8. View child test results

Open a child run.

![Child run view](08_child_run_view.png)

The view page shows the simplified target row: **Parent OS Group**
and **Test Snapshot** are derived; no per-target editing here.

While the run executes, the dashboard shows live state:

![Run dashboard](09_test_run_dashboard.png)

State machine ticks through `deploying_loadgen` →
`deploying_calibration` → `deploying_testing` per cycle. Calibration
progress and per-cycle outcomes appear inline.

Once complete, the results page shows the verdict and CPU comparison:

![Results page](10_results_top.png)

The **System CPU% — base vs initial** card shows avg / p50 / p90 /
p95 / p99 / max, with each cell rendering `base / initial / Δ%`
(green/red color-coded). Beneath it, the Comparison Results table
has one pooled row per `(target, load_profile)`.

Click **Detail** on any comparison row to see per-rule evaluations:

![Comparison detail modal](10_results_detail_modal.png)

Each rule evaluation shows the metric, threshold, observed value,
Cohen's d, and the pass/warn/fail verdict.

---

## 9. Diagnostics

All under `setup/`:

- `snapshot_tester.py` — manually create / delete / revert `test_*`
  snapshots. In revert mode, prints live monitored process names —
  use this to validate `service_regex` coverage before a real run.
- `dump_test_stats.py <run_id>` — pooled CPU summary, Cohen's d,
  per-process breakdown for any completed run.
- `reprocess_pooled_comparison.py <run_ids…>` — recompute pooled
  comparison rows from existing stats files. No re-execution; useful
  after rule preset changes.
- `verify_winrm_soak.py` — hammer WinRM on a Windows host to find
  intermittent dropouts (common cause of mid-run failures).
- `verify_agent_installer.py` — round-trip install/uninstall for a
  given installer + server.
- `capture_runbook_screens.py` — produced the screenshots in this
  document.

---

## 10. Tuning verdicts

Rule presets live in `services/rule_templates.py`:

| Preset | When to use | Key thresholds |
|---|---|---|
| **Standard** | Lightweight agents | `agent_cpu_avg < 10%`, `jtl_throughput_delta_pct > -5%` |
| **Strict** | Regression gates | tighter on every metric |
| **Lenient** | EDR agents under load (Tanium, Falcon) | wider CPU + throughput tolerances |

Standard's CPU-avg threshold of 10% trips easily for EDR agents at
high load. Switch the lab default to **Lenient** on the agents page,
or tune per-agent.

For multi-process agents, double-check the regex covers every child
or aggregation will under-count and the verdict will be wrong-but-
green.

---

## Appendix A — URL → screenshot map

| URL | Screenshot |
|---|---|
| `/login` | `01_login.png` |
| `/admin/agents` | `02_agents_list.png`, `02_agents_detection_rules.png`, `02_agents_detection_modal.png` |
| `/admin/agent-installers` | `03_installers_list.png`, `03b_installers_for_agent.png` |
| `/admin/subgroup-definitions` | `03c_agent_sets_list.png`, `03d_agent_sets_edit.png` |
| `/admin/servers` | `04_servers_list.png`, `11_server_revert_progress.png` |
| `/baseline-tests` | `05_baseline_tests_list.png` |
| `/baseline-tests/create` | `05_baseline_create_step1.png` |
| `/admin/test-batches/new?parent_id=…` | `06_grouped_test_form.png` |
| `/admin/test-batches/{id}` | `07_grouped_test_detail.png` |
| `/baseline-tests/{id}/view` | `08_child_run_view.png` |
| `/baseline-tests/{id}/dashboard` | `09_test_run_dashboard.png` |
| `/baseline-tests/{id}/results` | `10_results_top.png`, `10_results_detail_modal.png` |

---

## Appendix B — Common errors

- **422 field required (login)** — the OAuth2 endpoint expects form-
  encoded `username`/`password`. Use the on-page form, not raw JSON.
- **Phase A "dirty snapshot detected"** — a previous run left
  artifacts. Use **Retry Snapshots** or **Delete All Snapshots**.
- **WinRM intermittent failure mid-cycle** — run `verify_winrm_soak.py`
  to confirm; if confirmed, the universal post-revert SSH/WinRM wait
  may need a longer timeout.
- **Verdict green but obviously wrong** — `service_regex` is missing a
  child process. Check live process list via `snapshot_tester.py`
  revert mode.
- **Missing installer (red row in grouped-test form)** — add the
  installer in section 3.3 with the correct `os_match_regex`.
