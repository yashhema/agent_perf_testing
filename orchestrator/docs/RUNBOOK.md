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

### 1.1 Pre-flight: connect to the lab

Before opening the orchestrator UI:

1. **Connect to giolab** — VPN / corporate network required. Confirm
   you can resolve internal hostnames (e.g., `nslookup serverX`).
2. **Open the orchestrator URL** in a browser:
   `http://serverX:8000` *(replace `serverX` with the lab-specific
   hostname provided by Automation Engineering)*.
3. **Browser:** any modern Chromium-based browser (Chrome, Edge) or
   recent Firefox. The capture/automation tooling expects Chromium
   selectors.
4. **Credentials:** issued by Automation Engineering at the intake
   call (section 1.2). Default for fresh local installs is
   `admin` / `admin` — change immediately for shared environments.

Once the page loads you'll see the login screen:

![Login screen](01_login.png)

### 1.2 End-to-end operational workflow

The orchestrator is the *execution* phase of a longer process. Every
performance test goes through the same upstream sequence before any
UI work begins, and the same downstream sequence to share results.
Engineer-side handoffs:

| Stage | Actor | Input | Output | Runbook section |
|---|---|---|---|---|
| 1. Agent functional testing finishes | Product team | Agent build (RPM/MSI/etc.) | Validated package | — |
| 2. Upload to dev Nexus | Product team | Validated package | Nexus URL for the agent | — |
| 3. Fill Automation Engineering intake form | Requester | Nexus URL, target OS list, expected workload profile | Intake ticket | — |
| 4. 15-minute sync call | Requester + Automation Eng | Intake ticket | Lab assignment, test scope, agent set definition | — |
| 5. Define agent + installer + agent set | Automation Eng | Nexus URL → installer's `Package URL` | Agent + Detection Rule + Installer + Agent Set rows | §3.2, §3.3, §3.4 |
| 6. Prepare lab servers | Automation Eng | Lab assignment | Servers ready (OS root snapshot taken) | §4 |
| 7. Create OS-level baseline test | Automation Eng | Servers, load profiles | Completed `new_baseline` run | §5 |
| 8. Create grouped test from OS baseline | Automation Eng | OS baseline run + agent sets | Grouped Test (Phase A) | §6 |
| 9. Run grouped test | Automation Eng | Grouped Test ready | All Phase C child runs completed | §7 |
| 10. Review results (live) | Automation Eng | Completed runs | Per-(target, LP) verdict | §8 |
| 11. Export results | Automation Eng | Completed run id | Excel attachment via email — `setup/export_results.py <run_id>` | §9 |
| 12. Share results | Automation Eng + Requester | Excel + verdict | Decision: promote / iterate / fail | — |

Stages 5–11 are the engineer-facing work this runbook covers in
detail. Stages 1–4 and 12 are process steps owned by the requester
and project management.

**The Nexus URL from stage 2 is the single critical input** — it's
what gets pasted into the **Package URL** field of the Agent
Installer (section 3.3.1). Get that wrong and every downstream test
fails at the agent download step.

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

#### 3.1.1 Create / Edit Server modal — every field

| Field | Purpose | Example |
|---|---|---|
| **Hostname \*** | DNS name or label. Used for SSH/WinRM target and as the human identifier in the UI. | `lab-rhel9-01`, `vm-load-03` |
| **IP Address \*** | Primary IP the orchestrator and loadgen reach the host on. | `10.10.4.21` |
| **Role \*** | `Target` = a server under test (where agents get installed). `Load Generator` = a JMeter host. Affects which tables/tabs the row appears under. | `Target` |
| **OS Family \*** | `linux` or `windows`. Drives which command runner (bash/powershell), installer regex, and detection rule branch is used. | `linux` |
| **OS Vendor** | Lower-case vendor token. Combined with Major Ver to form `{vendor}/{major}` for installer + detection regex matching. | `rhel`, `rocky`, `windows_server` |
| **Major Ver** | Major OS version. Part of the `{vendor}/{major}` regex token. | `9` |
| **Minor Ver** | Minor version (informational only). Not used in regex matching. | `3` |
| **Lab \*** | Which lab the server belongs to. Lab determines execution mode (live-compare vs baseline-compare) and hypervisor connection. | `proxmox-lab-1` |
| **Hardware Profile \*** | Named CPU/RAM/disk profile. Drives the calibration target and snapshot sizing. | `4cpu-8gb-50gb` |
| **Infra Type \*** | Hypervisor flavor: `proxmox_vm`, `vsphere_vm`, or `vultr_instance`. Determines which provider client handles snapshot/revert calls. | `proxmox_vm` |
| **Infra Ref (JSON) \*** | Provider-specific handle (VMID, vSphere MoRef, Vultr instance id). Click **Populate from hypervisor** after entering Hostname+Lab+Infra Type to auto-fill. | `{"vmid": 1042, "node": "pve-01"}` |
| **DB Type** | Optional — only set if the test workload talks to a DB on this server. `mssql`, `postgresql`, or empty. | `mssql` |
| **DB Port / Name / User / Pass** | Connection details for the optional workload DB. Only required when DB Type is set. | `1433` / `appdb` / `loadtest` / `…` |

Once saved, click **Prepare** on the row (or **Take Root Snapshot**) to
turn it into a ready-to-test server (section 4).

### 3.2 Agents and detection rules

Add an agent, then attach one or more detection rules.

![Agents list](02_agents_list.png)

Click an agent to manage its rules:

![Agent detection rules](02_agents_detection_rules.png)

#### 3.2.1 Create / Edit Agent modal — every field

| Field | Purpose | Example |
|---|---|---|
| **Name \*** | Human label for the agent. Shown everywhere in the UI. | `Falcon`, `Tanium`, `Defender` |
| **Vendor** | Vendor name (informational, used in reports). | `CrowdStrike`, `Microsoft` |
| **Type** | Category for grouping/filtering: `edr`, `av`, `dlp`, `monitoring`, `backup`, `other`. | `edr` |
| **Version** | Default version label shown when no detection rule has captured a live version yet. | `7.10` |
| **Package Group ID** | Optional FK to a package group (corporate Nexus binding). Leave empty unless you maintain package groups. | `12` |
| **Description** | Free-text notes shown on the agent detail panel. | `CrowdStrike Falcon EDR sensor` |
| **Process Patterns (JSON array)** | Glob patterns matching expected process names. Used as a fallback hint for agent presence checks. | `["falcon*","cs*"]` |
| **Service Patterns (JSON array)** | Glob patterns matching expected service names. Used as a fallback hint when no detection rule matches. | `["CSFalcon*"]` |
| **Discovery Key** | Lower-case key resolving to a discovery script file: `discovery/{os_kind}/{key}.sh` (Linux) or `.ps1` (Windows). Run during agent presence verification. | `crowdstrike` |

The Add Detection Rule modal:

![Add Detection Rule modal](02_agents_detection_modal.png)

#### 3.2.2 Add / Edit Detection Rule modal — every field

A detection rule is **per-OS** — one agent typically has multiple
rules, one per OS family it supports.

| Field | Purpose | Example |
|---|---|---|
| **OS Regex \*** | Python regex matched against the server's OS vendor token (`rhel`, `rocky`, `windows`, etc.). Use `\|` alternation for multiple. **Different from the installer's `{vendor}/{major}` shape — this matches vendor only.** | `rhel\|rocky\|centos`, `windows` |
| **Command Type \*** | Which shell runs the version command and process checks: `bash` (Linux) or `powershell` (Windows). Pick the one that matches the OS Regex. | `bash` |
| **Service Regex \*** | Pattern matching every running service/process the agent spawns. **Critical for accurate CPU attribution** — if it misses a child, that CPU is counted as base load and the verdict will be wrong-but-green. Case-sensitive. Match what `Get-Service` (Windows) / `systemctl list-units` (Linux) returns. | `^(falcon-sensor\|falconctl\|falcon-doctor)`, `^(TaniumClient\|TaniumCX\|TaniumSensor)` |
| **Version Command** | Optional. SSH/WinRM command run to capture the installed agent version. Output stored on the snapshot record. | `sudo /opt/CrowdStrike/falconctl -g --version`, `Get-Service falcon-sensor \| Select Status` |
| **Monitored Directories** | One path per line. For **file-watching agents** (CTE, PKWare, etc.), the emulator writes file-workload output into these paths so the agent has work to do during the test. **Leave empty for syscall-hooking agents** (CrowdStrike, etc.) where file activity isn't the bottleneck. | `/var/cte/data`<br>`/var/cte/archive` |

##### 3.2.2.1 Service Regex — getting it right

This field is the single biggest source of wrong-but-green test
results. Multi-process agents fork helper processes that don't share
the parent's name. Verification workflow:

1. Install the agent on a target manually (or run a single `compare`
   test cycle).
2. While the workload runs, ssh in and list every process tree:
   `ps -eo pid,ppid,comm | grep -i <agent>` (Linux) or
   `Get-Process | Where-Object Name -match <agent>` (Windows).
3. Confirm your `Service Regex` covers **every** entry — usually 3-7
   processes for EDR agents.
4. As a shortcut, use `setup/snapshot_tester.py` revert mode — it
   prints live monitored process names so you can validate the regex
   without running a full test.

### 3.3 Agent installers

Per-OS install/uninstall recipe. **This is the most detail-heavy
configuration in the system** — get it wrong and the agent never
deploys cleanly. Read this section carefully.

The top-level page lists agents:

![Installers admin](03_installers_list.png)

Click an agent (e.g., Falcon, id=1) to expand its per-OS installer
rows. Each row carries an `os_match_regex` and Edit / Delete actions,
plus a **+ Add Installer for this Agent** button.

![Installers for a single agent](03b_installers_for_agent.png)

`os_match_regex` follows the same `{vendor_family}/{major_ver}` shape
used by detection rules. The orchestrator picks the **first matching**
installer for the server's OS at deploy time, so order/specificity
matters when multiple regexes overlap.

#### 3.3.1 Create / Edit Installer modal — every field

Click an existing row's pencil icon (or **+ Add Installer for this
Agent**) to open the modal:

![Edit Installer modal](03e_installer_edit_modal.png)

The modal is divided into six sections. Required fields are marked
with an asterisk in the UI.

**Section 1 — Identity**

| Field | Purpose | Example |
|---|---|---|
| **Agent** | Read-only badge showing which agent this installer belongs to. Set by the row you clicked. | `Falcon` |
| **OS Match Regex \*** | Python regex matched against the server's `{vendor_family}/{major_ver}` (e.g., `rhel/9`). First match wins. | `rhel/(8\|9)`, `windows/2019\|2022`, `rocky/9` |
| **Command Timeout (sec)** | Per-step timeout for every command in this installer. Default `1800`. Bump for large packages or slow endpoints. | `1800` |

**Section 2 — Agent Package** (the actual agent binary/package)

| Field | Purpose | Example |
|---|---|---|
| **Package URL \*** | HTTPS URL where the agent installer file lives. Must be reachable from the target VM (not just the orchestrator). | `https://artifacts.internal/falcon/falcon-sensor-7.10.rpm` |
| **Download Command \*** | Shell command run **on the target** to fetch the package. Use `{agent_package_url}` placeholder so the URL is substituted. | `curl -fsSL {agent_package_url} -o /tmp/agent.rpm` |
| **Extraction Path \*** | Directory on the target where the package is extracted (or downloaded to, for direct-install packages). Available later as `{agent_extract_dir}`. | `/opt/agent`, `/tmp/falcon` |
| **Extraction Command** | Shell command to extract a tar/zip. **Leave blank** for RPM/DEB/MSI packages — the install steps will install them directly. | `tar -xzf /tmp/agent.tar.gz -C /opt/agent` |

**Section 3 — Script Package (optional)**

A second package containing helper scripts (config, post-install hooks)
that ride alongside the agent package. Toggle the switch in the card
header to enable.

| Field | Purpose | Example |
|---|---|---|
| **Script Package URL** | URL for the helper-script tarball. | `https://artifacts.internal/falcon/post-install.tar.gz` |
| **Download Command** | Same shape as agent download, with `{script_package_url}` placeholder. | `curl -fsSL {script_package_url} -o /tmp/scripts.tar.gz` |
| **Extraction Path** | Available later as `{script_extract_dir}`. | `/opt/agent/scripts` |
| **Extraction Command** | Same shape as agent extraction. | `tar -xzf /tmp/scripts.tar.gz -C /opt/agent/scripts` |

**Section 4 — Install Steps \***

Ordered list of shell commands run on the target. **At least one
required.** Each step has:

- **Name** — human label shown in run logs (e.g., `install-rpm`,
  `start-service`, `validate-config`).
- **Command** — the shell line. Substitutions available:
  - `{agent_package}` — local path to downloaded agent package
  - `{agent_extract_dir}` — Section 2 extraction path
  - `{script_package}` — local path to downloaded script package
  - `{script_extract_dir}` — Section 3 extraction path

Typical pattern for an RPM agent:
```
1. install-rpm     sudo dnf install -y {agent_package}
2. configure       /opt/agent/scripts/setup.sh
3. start           sudo systemctl enable --now agentd
```

**Section 5 — Uninstall Steps (optional)**

Same shape as install steps, run in order during snapshot teardown.
Stored as null if empty. Skip only if the test always reverts to a
clean snapshot (no need to uninstall) — most labs do, so this is
often left blank.

**Section 6 — Status Command \***

Single shell line run after install to confirm the agent is healthy.
Non-zero exit fails the deployment.

| Common pattern | Example |
|---|---|
| systemd-managed agent | `systemctl is-active falcon-sensor` |
| Process check | `pgrep -x agentd > /dev/null` |
| HTTP healthcheck | `curl -fsS http://localhost:8089/health` |
| Windows service | `sc query AgentSvc \| findstr RUNNING` |

#### 3.3.2 Multi-reboot installers

Some agents (Tanium, kernel-module agents like CTE/Sentinel, certain
Windows MSIs) reboot the target one or more times during install. The
orchestrator handles this with two optional fields on each install
step:

| Field | Type | Default | Purpose |
|---|---|---|---|
| **`expected_reboots`** | int ≥ 0 | 0 | Number of reboots this command will trigger. After the command finishes, the runner waits for SSH/WinRM to come back this many times in a row, recreating the executor each time. |
| **`post_reboot_wait_sec`** | int > 0 | 300 | Per-reboot timeout for waiting for the listener to return. Bump for slow Windows boots (kernel updates, AV scans on first boot). |

##### How it works

1. Step's `cmd` runs as usual on the target.
2. Either it returns success (typical: `shutdown /r /t 0` exits cleanly,
   reboot kicks in seconds later) **or** the connection drops mid-call
   (e.g., `Restart-Computer -Force` on Windows). Both cases are
   absorbed.
3. Runner loops `expected_reboots` times. Each iteration:
   - Closes the dead executor.
   - Calls `_wait_for_transport_back()` — the same post-revert ladder
     used after VM reverts (port probe → fast SSH/WinRM probe → real
     login probe). Waits up to `post_reboot_wait_sec`.
   - Recreates the executor with fresh credentials.
4. Subsequent commands in the install list use the new executor.
   Status Command runs after the install list completes, also on a
   fresh connection.

##### Examples

**Tanium client install (2 reboots):**

```json
[
  {
    "name": "extract-msi",
    "cmd": "{agent_package} /quiet /qn"
  },
  {
    "name": "install-driver",
    "cmd": "C:\\Tanium\\TaniumClient\\TaniumClient.exe /install /reboot",
    "expected_reboots": 1,
    "post_reboot_wait_sec": 600
  },
  {
    "name": "register-with-server",
    "cmd": "C:\\Tanium\\TaniumClient\\TaniumClient.exe /register",
    "expected_reboots": 1,
    "post_reboot_wait_sec": 600
  },
  {
    "name": "start",
    "cmd": "Start-Service TaniumClient"
  }
]
```

**Windows installer that triggers multiple reboots in one shot:**

```json
[
  {
    "name": "install-with-multi-reboot",
    "cmd": "sudo /opt/agent/big-installer.sh",
    "expected_reboots": 3,
    "post_reboot_wait_sec": 900
  },
  {
    "name": "validate",
    "cmd": "/opt/agent/postcheck.sh"
  }
]
```

##### When NOT to use `expected_reboots`

- **You want each reboot to be a separate trackable step in the UI.**
  The Phase A status panel shows one row per step, so a single step
  with `expected_reboots: 3` collapses three reboots into one row.
  Splitting them into three steps gives finer-grained progress.
- **The reboot count is unpredictable.** If the agent does
  "0–2 reboots based on Windows Update state", you can't set an exact
  number. Fall back to splitting into multiple steps and letting the
  per-step retry-once recovery absorb each disconnect individually.
- **One-step single-reboot installer.** If the install is exactly one
  reboot at the end, just rely on the per-step retry-once recovery —
  no need to set `expected_reboots`.

##### Boundaries and edge cases

- `expected_reboots` is only valid for `where: "target"` commands —
  rejected on `orchestrator` commands (no transport to lose).
- The N waits are sequential, not parallel — total time budget is
  `N × post_reboot_wait_sec`. For `expected_reboots: 3` and
  `post_reboot_wait_sec: 900`, allow up to 45 min for the step.
- The runner sleeps briefly between waits to give the next reboot
  time to kick in (otherwise `_wait_for_transport_back` returns
  immediately on the still-up listener).
- If a reboot fails (timeout exceeded for the listener), the slot
  fails with a clear `reboot N/M after command[X] failed` message —
  much easier to debug than the generic "transport error" you get
  without this field.

#### 3.3.3 Common pitfalls

- **`os_match_regex` too broad** — `rhel` (no version) matches every
  RHEL major. Fine if the same package works across versions, dangerous
  otherwise. Prefer `rhel/9` or `rhel/(8\|9)`.
- **URL not reachable from target** — orchestrator can resolve it but
  target can't (corporate proxy, firewall). Test with `curl` from the
  target VM during snapshot prep.
- **Forgetting `sudo`** — install steps run as the SSH user, which is
  rarely root. Most install commands need `sudo`.
- **Stale `Command Timeout`** — long downloads or compilations exceed
  1800s default. Symptom: cycle fails at a specific step every time.
- **Missing `Status Command` exit semantics** — a status check that
  always returns 0 (e.g., `systemctl status …` without `is-active`)
  hides a broken install. Use commands that actually exit non-zero on
  failure.
- **Step ordering** — extraction must happen before steps that
  reference `{agent_extract_dir}`. The modal doesn't enforce this.

### 3.4 Agent sets

Defined under `/admin/subgroup-definitions`. Each row is a named
combination of agents tested together as a unit — one child run per
agent set inside a Grouped Test. Sets are **reusable** — define once,
attach to many servers.

![Agent Sets list](03c_agent_sets_list.png)

Edit opens a modal showing the member agents:

![Edit Agent Set modal](03d_agent_sets_edit.png)

#### 3.4.1 Create / Edit Agent Set modal — every field

| Field | Purpose | Example |
|---|---|---|
| **Name \*** | Human label. Best practice: name it after the agents in the set so it's recognizable in test results without drilling in. | `CrowdStrike Only`, `CS + Tanium`, `Falcon + Defender + Tanium` |
| **Description** | Free-text notes shown on the agent-set list (rationale, ticket links, etc.). | `Production EDR stack as of Q2-2026 — includes CS sensor + Tanium client` |
| **Agents in this subgroup \*** | Checkbox list of all defined agents (from section 3.2). Tick the ones that make up this set. **Each ticked agent gets installed in order** when the test deploys this set onto a target. | `[x] Falcon`, `[x] Tanium`, `[ ] Defender` |

A test always tests **one set per child run**, so the comparison is
always "OS only" vs "OS + this whole set". To isolate an individual
agent's overhead, define a single-agent set; to measure interactions,
define multi-agent sets.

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
- `export_results.py <run_id>` — exports a completed run as a
  multi-sheet `.xlsx` (Summary, Comparison Rows, Rule Evaluations,
  Execution Stats, Run Configuration) and emails it. Stage 11 of the
  workflow in section 1.2 — engineers run this after a test
  finishes to share results without scheduling a meeting:
    ```
    python setup/export_results.py 20
    python setup/export_results.py 20 --no-email
    python setup/export_results.py 20 --email-to teammate@x.com
    ```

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

## 11. Rules and verdicts (comprehensive)

This section is the engineer's reference for the comparison engine —
which rules exist, how they combine into a verdict, and exactly what
each preset tightens or loosens.

### 11.1 How a verdict is produced

For each child run, the engine evaluates **every rule in the active
preset** against the pooled per-cycle stats for each `(target,
load_profile)` slot. Each rule emits one of three outcomes:

- **passed** — observed value is within threshold.
- **warning** — observed value crosses a `warning`-severity rule's
  threshold but no `critical` rule has failed.
- **failed** — at least one `critical`-severity rule's threshold is
  crossed.

The slot's verdict is the **worst** of all rule outcomes for that
slot. The run's overall verdict is the worst across all slots. A
`failed` always overrides a `warning`; a `warning` overrides a
`passed`.

The verdict banner at the top of the results page shows the
run-level verdict, color-coded:

| Verdict | Banner | Meaning |
|---|---|---|
| **passed** | green | All critical rules within threshold. Agent overhead is acceptable. |
| **warning** | yellow | All criticals OK but at least one warning-severity rule was crossed. Worth noting in the report. |
| **failed** | red | At least one critical rule's threshold was crossed. Agent has unacceptable overhead — do not promote. |

### 11.2 Rule categories

Five categories, 25 templates:

| Category | Count | Verdict-determining? | What it measures |
|---|---|---|---|
| **system_overhead** | 10 | informational | Whole-machine CPU/mem/disk/net deltas (base vs initial) |
| **agent_process** | 7 | yes | Absolute CPU/mem/IO of the agent's own processes during initial |
| **app_performance** | 5 | yes | JTL response time, throughput, error rate deltas |
| **stability** | 1 | yes | Cross-cycle CV — flags non-reproducible runs |
| **statistical** (system) | 7 | informational | Cliff's delta on system-wide metrics |
| **statistical_process** | 2 | **yes (drives verdict)** | Per-process Cliff's delta — fails if ANY monitored process shows significant + meaningful impact |
| **statistical_jtl** | 3 | yes | Two-gate statistical tests on JTL throughput/response/error |

The **per-process statistical rules** are the strongest signal: they
require both statistical significance (Mann-Whitney p < 0.05) **and**
a meaningful effect size (Cliff's delta above threshold). This avoids
false positives from noisy data while still catching real regressions.

### 11.3 The Standard preset (default)

The Standard preset has 12 rules. Use it for most agents.

| Rule | Severity | Threshold | What it catches |
|---|---|---|---|
| `stat_process_cpu_impact` | critical | 0.20 | Any monitored process with significant + meaningful CPU effect |
| `stat_process_mem_impact` | critical | 0.25 | Any monitored process with significant + meaningful memory effect |
| `agent_cpu_avg` | critical | 10.0% | Agent processes averaging more than 10% CPU |
| `agent_cpu_p95` | warning | 15.0% | Agent CPU p95 above 15% |
| `agent_mem_rss_avg` | warning | 512 MB | Agent average RSS above 512 MB |
| `agent_mem_rss_max` | critical | 1024 MB | Agent peak RSS above 1 GB |
| `jtl_resp_avg_delta_pct` | critical | 10.0% | Avg response time +10% vs base |
| `jtl_resp_p99_delta_pct` | warning | 25.0% | p99 response time +25% vs base |
| `jtl_throughput_delta_pct` | critical | -5.0% | Throughput drops more than 5% |
| `jtl_error_rate_delta_abs` | critical | 0.5 pp | Error rate up by 0.5 pp |
| `stat_jtl_throughput_impact` | critical | -0.20 | Statistical drop in throughput (Cliff's delta) |
| `stat_jtl_response_time_impact` | critical | 0.20 | Statistical increase in response time (Cliff's delta) |

### 11.4 The Strict preset

For production-critical servers where any degradation is
unacceptable. Same 12 rules, tighter thresholds, every rule is
`critical` (no warnings):

| Rule | Threshold (vs Standard) |
|---|---|
| `stat_process_cpu_impact` | 0.147 (was 0.20) |
| `stat_process_mem_impact` | 0.147 (was 0.25) |
| `agent_cpu_avg` | 5.0% (was 10.0%) |
| `agent_cpu_p95` | 10.0% (was 15.0%) |
| `agent_mem_rss_avg` | 256 MB (was 512) |
| `agent_mem_rss_max` | 512 MB (was 1024) |
| `jtl_resp_avg_delta_pct` | 5.0% (was 10.0%) |
| `jtl_resp_p99_delta_pct` | 15.0% (was 25.0%) |
| `jtl_throughput_delta_pct` | -3.0% (was -5.0%) |
| `jtl_error_rate_delta_abs` | 0.1 pp (was 0.5 pp) |
| `stat_jtl_throughput_impact` | -0.147 (was -0.20) |
| `stat_jtl_response_time_impact` | 0.147 (was 0.20) |

### 11.5 The Lenient preset

Use for EDR agents (Tanium, Falcon) under load, or non-critical
environments. Catches only severe impact:

| Rule | Threshold (vs Standard) |
|---|---|
| `stat_process_cpu_impact` | 0.33 (was 0.20) |
| `stat_process_mem_impact` | 0.33 (was 0.25) |
| `agent_cpu_avg` | 15.0% (was 10.0%) |
| `agent_cpu_p95` | 25.0% (warning, was 15.0%) |
| `agent_mem_rss_avg` | 1024 MB warning (was 512) |
| `agent_mem_rss_max` | 2048 MB warning (was 1024 critical) |
| `jtl_resp_avg_delta_pct` | 15.0% (was 10.0%) |
| `jtl_resp_p99_delta_pct` | 40.0% warning (was 25.0%) |
| `jtl_throughput_delta_pct` | -8.0% (was -5.0%) |
| `jtl_error_rate_delta_abs` | 1.0 pp (was 0.5 pp) |
| `stat_jtl_throughput_impact` | -0.33 (was -0.20) |
| `stat_jtl_response_time_impact` | 0.33 (was 0.20) |

### 11.6 Reading rule outcomes in the detail modal

Each comparison row's **Detail** modal shows every rule evaluated:

- **Rule** — template key + human name.
- **Threshold** — preset's configured limit.
- **Observed** — actual value computed from pooled cycles.
- **Cohen's d / Cliff's delta** — effect size (where applicable).
- **p-value** — Mann-Whitney significance (statistical rules only).
- **Verdict** — passed / warning / failed for that rule.

If a `failed` rule looks wrong, check three things first:

1. **Service regex coverage** — did the rule see all the agent
   processes? Per-process rules silently under-count missing children.
2. **Cycle-to-cycle variance** — high `stability_cpu_cv` means the
   underlying measurement is noisy; the verdict may be unstable
   between runs.
3. **Wrong preset** — Standard's tight CPU thresholds trip on EDR
   agents that legitimately consume more. Switch to Lenient if the
   agent is known to be heavy.

### 11.7 Interpreting "warning"

A warning verdict means: critical rules were OK, but at least one
warning-severity rule crossed. **Promote-with-caveat** is the typical
read — the agent works but may degrade marginal scenarios. Look at
which warning rule fired:

- `agent_cpu_p95` warning → agent has occasional CPU spikes; usually
  fine for non-realtime workloads.
- `agent_mem_rss_avg` warning → memory baseline is elevated; usually
  fine if you have headroom.
- `jtl_resp_p99_delta_pct` warning → p99 latency is up; matters for
  user-facing applications where tail latency is the metric.

---

## Appendix A — URL → screenshot map

| URL | Screenshot |
|---|---|
| `/login` | `01_login.png` |
| `/admin/agents` | `02_agents_list.png`, `02_agents_detection_rules.png`, `02_agents_detection_modal.png` |
| `/admin/agent-installers` | `03_installers_list.png`, `03b_installers_for_agent.png`, `03e_installer_edit_modal.png` |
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

---

## Appendix C — Images of an actual test

The screenshots above (sections 3–10) are from a freshly-seeded local
environment so every panel renders cleanly for documentation. The
screenshots below were captured from a **real production test** — the
data is genuine and the views may show partial failures, retries, and
state transitions you'd see in practice.

### C.1 Real grouped-test form

![Actual: New Grouped Test form](actual_06_grouped_test_form.png)

Note how the per-server snapshot summary in a real run reflects the
actual targets prepared, not seeded placeholders.

### C.2 Real grouped-test detail (Phase A/B/C in flight)

![Actual: Grouped Test detail](actual_07_grouped_test_detail.png)

Shows the live state machine across multiple agent sets. Pay attention
to the per-slot status badges — they tell you where retries happened
and which sets are blocking the batch.

### C.3 Real child-run view

![Actual: Child run view](actual_08_child_run_view.png)

The child run inherits the parent OS group's snapshot. The
agent-set banner identifies which combination this run is testing.

### C.4 Real test-run dashboard

![Actual: Test run dashboard](actual_09_test_run_dashboard.png)

Live execution dashboard from a real run. Compare the state-machine
progression with the seeded screenshot in section 8 — real runs
often show retries, longer stage timings, and intermediate states
the seed doesn't capture.

### C.5 Real results page

![Actual: Results page](actual_10_results_top.png)

The verdict banner, **System CPU% — base vs initial** card, and
Comparison Results table populated with real measurements. Use this
view as the canonical example of what a stakeholder report looks
like.

### C.6 Real comparison detail modal

![Actual: Comparison detail modal](actual_10_results_detail_modal.png)

Per-rule evaluation from a real comparison — every rule from the
active preset, observed value, threshold, statistical metrics
(Cohen's d, p-value), and the resulting per-rule verdict. Use this
to debug "why did this run fail" or "why is this only a warning".
