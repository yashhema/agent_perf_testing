# Agent Snapshot Batch — Design Handover

Status: **design / handover**
Author: drafted 2026-04-18
Owner: next implementer

This document captures the design for the fully-automated "agent snapshot
batch" workflow so the next session can implement it without re-litigating
the decisions.

---

## 1. Scope and the "no mixture" rule

Two distinct workflows exist from here forward. They never mix inside a single
test run:

| Workflow | Status | Who drives it |
|---|---|---|
| **Manual** — current admin UI: revert, install, snapshot, retake etc. as separate admin clicks | unchanged, stays as-is | admin does each step |
| **Automatic (new)** — Test Batch form: pick OS baseline + servers + agent sets, system does everything | new in this design | one form, system does the rest |

A single test run is either 100% manual or 100% automatic. No halfway states.
Do not add flows that let the user intervene mid-way in an automatic batch.

---

## 2. Conceptual model

- Start point for every agent-snapshot is the **OS-level baseline snapshot**.
  Snapshots are never stacked ("install CrowdStrike on top of the Tanium
  snapshot"); they always go revert-to-OS → install agents → snapshot.
- **Agent set** = a named collection of one or more agents. Users pick from
  pre-created sets — they never type ad-hoc combinations.
- **Batch** = one Test Batch = `N servers × M agent sets = N·M snapshots`
  and `M` child test runs. Each child test runs across all `N` servers against
  one agent set.
- Install within a set: run every agent's `install_command` in sequence
  (agent_id ascending), then every agent's `status_command`. All must exit 0.

---

## 3. Schema

### 3.1 Additions

**New column** on `package_group_members`:

| Column | Type | Nullable | Purpose |
|---|---|---|---|
| `source_url` | TEXT | yes | Nexus / vendor download URL for this OS's installer. Populated by the Test Batch form per (agent, OS). Orchestrator downloads from here into local `path` before deploy. |

**New table** `test_batches`:

| Column | Type | Notes |
|---|---|---|
| `id` | int PK | |
| `name` | varchar(255) | auto or user-provided; unique not required |
| `description` | text | nullable |
| `os_baseline_snapshot_id` | int FK → snapshots.id | the OS baseline every child test starts from |
| `lab_id` | int FK → labs.id | |
| `created_at` | datetime | |
| `status` | enum(`pending`, `generating_snapshots`, `running_tests`, `completed`, `failed`) | aggregate rollup |
| `failure_reason` | text | nullable; populated when status = failed |

**New table** `test_batch_runs` (junction: batch → child `baseline_test_runs`):

| Column | Type |
|---|---|
| `id` | int PK |
| `batch_id` | int FK → test_batches.id |
| `baseline_test_run_id` | int FK → baseline_test_runs.id |
| `agent_set_id` | int FK → subgroup_definitions.id |

### 3.2 Reuse (no new tables)

- **Agent** → existing `AgentORM`. The `package_group_id` FK (already on the
  table, previously unused in setup) is populated: points to a PackageGroup
  whose members are this agent's installer per OS.
- **Agent's installer** → `PackageGroupMemberORM`. One row per
  `(agent_package_group, os_match_regex)`. Field mapping:
  - `path` — local path under `artifacts/packages/` where the installer lands
    after download from `source_url`
  - `source_url` — new column, Nexus URL
  - `install_command` — multi-line script (shell / ps1 / python); must exit 0
    for success; includes download-config-install-start as a single unit
    (e.g. the CrowdStrike or Tanium examples)
  - `status_command` — post-install verification; must exit 0 for success
  - `os_match_regex` — e.g. `^rhel/9`, `^windows/2022`
  - `extraction_command` — usually null for rpm/msi; used only when the
    installer is a tarball/zip
- **Agent set** → existing `SubgroupDefinitionORM` + `SubgroupAgentORM`. No
  order column added — install order is `agent_id` ascending. Add an
  `order_index` column only if a real-world set needs explicit sequencing.

---

## 4. Test Batch creation flow

1. User opens the new **Test Batch** form. It asks:
   - Lab
   - OS baseline snapshot (must exist)
   - One or more servers from that OS baseline
   - One or more agent sets (multi-select)
   - Per (agent, OS present in any selected set) — Nexus download URL
     — these URLs populate `package_group_members.source_url` on submit
2. On submit, orchestrator performs a **precheck**: for every selected server,
   are there any non-OS-baseline snapshots still on the hypervisor (or in the
   DB)?
   - If yes → UI prompts: "Stale snapshots exist on these servers: … . Delete
     and proceed, or cancel?"
   - User must choose Delete (system deletes all non-OS snapshots, both DB
     and hypervisor) or Cancel (batch aborts).
   - No snapshot reuse across batches. Clean slate every time.
3. Orchestrator creates a `TestBatchORM` row in status `generating_snapshots`
   and begins snapshot generation.

### 4.1 Snapshot generation loop

For each `(server, agent_set)` pair:

1. Revert server to OS baseline snapshot.
2. For each `agent` in the set (agent_id ascending):
   a. Resolve the matching `PackageGroupMember` (os_match_regex).
   b. Download from `source_url` to `path` on the orchestrator (if not already
      there and up-to-date — see §5 on caching).
   c. Upload the installer to the target server.
   d. Run `install_command` on the target. Exit code 0 required.
   e. Run `status_command` on the target. Exit code 0 required.
   f. Capture stdout + stderr of each step; persist keyed to the batch.
3. Take snapshot of the server, name `{server_hostname}-{agent_set_name}`,
   store in `snapshots` table and on the hypervisor.

### 4.2 Test execution

Once all N·M snapshots exist:

1. Create `M` child `BaselineTestRunORM` rows, one per agent set. Each runs
   across all `N` servers, reading from the corresponding
   `{server}-{agent_set}` snapshot.
2. Link each child run into `test_batch_runs`.
3. Run the `M` tests **serially** (no parallel batch execution — keeps
   hypervisor load predictable).
4. Update batch status as children progress; final status = `completed` if
   all children passed, `failed` if any failed.

---

## 5. Failure handling

- **Any failure** during snapshot generation (installer download, install
  script exit code, status check exit code, snapshot creation) → **hard abort
  the whole batch**.
- Batch status becomes `failed`, `failure_reason` populated with the step
  that failed.
- **Already-completed snapshots are preserved**. They remain on the
  hypervisor and in the DB so a retry doesn't re-generate them. A retry
  starts from the first failed (server, agent_set) pair.
- **Logs** for every step (download stdout/stderr, install stdout/stderr,
  status stdout/stderr) are captured and stored against the batch — UI must
  show them for triage.
- **No automatic retry** — fails loudly, operator fixes and re-runs.

---

## 6. Non-goals

Explicitly out of scope for this feature:

- No mid-run edits to an in-flight batch.
- No snapshot stacking — always OS baseline as start, never "add agent X to
  existing agent Y snapshot."
- No automatic retry on install failure.
- No partial set installs ("install just Tanium from the CS+Tanium set
  because CS failed") — the set is atomic; either all agents install or the
  snapshot doesn't exist.
- No mixing manual and automatic flows within one test.

---

## 7. Open implementation decisions

These are intentionally deferred — the implementer chooses based on effort:

1. **UI layout** of the Test Batch form (tabs vs. wizard vs. single page).
2. **Log display** — tail view, downloadable file, or both.
3. **Download mechanism** — direct HTTPS GET from Nexus on the orchestrator
   host, or a separate `sync_installers.py` script run manually. Recommend
   direct GET with SHA-256 verification if Nexus provides checksums.
4. **Installer cache** — `source_url + sha256 → local path` mapping to avoid
   re-downloading the same rpm on every batch. Storage under
   `artifacts/packages/agents/`.
5. **Parallelism within a batch** — serial across agent sets (required), but
   N servers within one agent set could run in parallel. Start serial for
   simplicity; parallelize later if snapshot generation is a bottleneck.
6. **Batch name** — auto (`Batch-YYYYMMDD-HHMM`) or user-provided. Either
   works.

---

## 8. API / endpoint sketch (non-binding)

```
POST /api/admin/test-batches
  body: {
    name: str (optional),
    lab_id: int,
    os_baseline_snapshot_id: int,
    server_ids: [int],
    agent_set_ids: [int],
    installer_urls: [
      { agent_id: int, os_match_regex: str, source_url: str },
      ...
    ]
  }
  response: { batch_id: int }

GET /api/admin/test-batches/{id}
  -> batch metadata + child test_run states + snapshot generation progress

GET /api/admin/test-batches/{id}/logs
  -> captured stdout/stderr per step

DELETE /api/admin/test-batches/{id}
  -> cancel in-flight / delete completed
```

---

## 9. Migration checklist for the next session

- [ ] Add `source_url` column to `package_group_members` (Alembic migration;
      must work on SQL Server and PostgreSQL).
- [ ] Add `test_batches` and `test_batch_runs` tables.
- [ ] ORM models + Pydantic schemas for both.
- [ ] Admin API endpoints per §8.
- [ ] New "Test Batch" page/template in `orchestrator/templates/`.
- [ ] Snapshot generation worker (background thread, similar pattern to
      `_prepare_snapshot_bg`).
- [ ] Precheck endpoint: "are there non-OS snapshots on these servers?"
- [ ] Cleanup endpoint: delete all non-OS snapshots for a server set.
- [ ] Log capture + retrieval.
- [ ] Docs update in `docs/workfile.txt` per the project hard rule.

---

## 10. References

- Existing baseline-compare design:
  `orchestrator/docs/BASELINE_COMPARE_DESIGN.md`
- Existing state machine:
  `orchestrator/docs/STATE_MACHINE_REDESIGN.md`
- Existing schema: `orchestrator/src/orchestrator/models/orm.py`
  — relevant classes: `AgentORM`, `PackageGroupORM`,
  `PackageGroupMemberORM`, `SubgroupDefinitionORM`, `SubgroupAgentORM`,
  `BaselineTestRunORM`, `SnapshotORM`.
