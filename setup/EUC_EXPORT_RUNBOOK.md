# EUC Export Runbook — collecting and uploading laptop stats

**Audience:** the EUC operator running a Procyon loop on a laptop and shipping
the results to the common GCS storage area.

**What this job does.** For one clean-laptop or agent-installed laptop, it (1)
samples system + per-agent resource stats while you run **one Procyon loop**,
then (2) uploads those stats plus the Procyon CSV to the shared bucket, in the
same layout the server lab uses. The tool is `standalone_collector/collect_stats.py`;
it is self-contained (no orchestrator install) — copy the `standalone_collector/`
folder to the laptop.

> **Server lab note.** This runbook is for the **EUC laptop** side only. The
> server lab exports from the orchestrator's **Data Export** page and
> `setup/export_to_gcs.py` — a different tool. Do not use `collect_stats.py` on
> the servers or `export_to_gcs.py` on a laptop.

---

## 1. Prerequisites

| Need | Detail |
|---|---|
| Python | 3.8+ on the laptop |
| Packages | `pip install --user psutil google-cloud-storage` — **from the org Nexus mirror** per dependency policy. `psutil` is needed for `start`, `google-cloud-storage` only for `upload`. |
| Procyon | installed and able to run the test case (e.g. Office Productivity). The collector does **not** launch Procyon; you run it, the collector picks up its CSV. |
| GCS service account | a key JSON with `roles/storage.objectCreator` on the target bucket. Save it as `standalone_collector/gcp-sa.json`. |
| Privilege | **Windows: run from an elevated (Administrator) prompt.** Linux: run with `sudo`. This is required to read per-agent CPU/memory/IO. |

---

## 2. The three config files (all in `standalone_collector/`)

Copy the two examples, then create the credential file:

```
cp config.example.json  config.json
cp agents.example.json  agents.json
# place the service-account key as gcp-sa.json
```

All three (`config.json`, `agents.json`, `gcp-sa.json`) are git-ignored, so keys
never get committed.

### 2.1 `config.json`

```json
{
  "lab": "euc",
  "test_case": "OfficeProductivity",
  "base_dir": "C:/perf/collected",
  "processes": ["CSFalconService", "CSFalconContainer", "TaniumClient"],
  "agents_file": "agents.json",
  "interval_sec": 5,
  "procyon_dir": "C:/Users/Public/Documents/UL/Procyon/results",
  "procyon_grace_sec": 900,
  "base_id": null,
  "gcp": {
    "project_id": "your-project",
    "bucket": "your-bucket",
    "prefix": "agentperformancemanagement",
    "key_file": "gcp-sa.json"
  }
}
```

| Field | Meaning |
|---|---|
| `lab` | `euc` — the first path level in the bucket. |
| `test_case` | the Procyon test case; becomes the `<template>` path level. |
| `base_dir` | where runs are written locally. Keep it **short** (see MAX_PATH note in §6). |
| `processes` | regex list of agent process names to sample per-agent stats for. |
| `agents_file` | the version-command file, normally `agents.json`. |
| `interval_sec` | sample interval; use `5` to match the server lab. |
| `procyon_dir` | folder Procyon writes result CSVs to. (Or `procyon_paths` for an explicit list.) |
| `procyon_grace_sec` | how long after the run to still match a Procyon CSV (default 900 s). |
| `base_id` | **`null` for a baseline run**; for an agent run, set to the baseline's run-id (see §4). |
| `gcp.key_file` | service-account JSON; a relative path resolves next to `config.json`. |
| `gcp.bucket` / `prefix` / `project_id` | destination; `prefix` is `agentperformancemanagement`. |

### 2.2 `agents.json`

One entry per agent whose version you want recorded. **Exactly one** entry has
`"main": true` — that agent becomes the `<agent>/<version>` path in the bucket.

```json
{
  "agents": [
    {
      "name": "crowdstrike",
      "main": true,
      "shell": "cmd",
      "version_cmd": "\"C:\\Program Files\\CrowdStrike\\CSFalconService.exe\" -version",
      "version_regex": "([0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+)"
    }
  ]
}
```

- `shell`: `cmd` | `sh` | `powershell`.
- `version_regex`: optional; group 1 is used if present. Raw stdout is **always**
  stored, so a wrong regex loses nothing and can be re-applied later without
  re-running.
- A failing version command is recorded (`version=null` + stderr) and never
  aborts a run — but an **agent** run whose main version can't be resolved is
  refused at upload (it would collide under `unknown`). Fix the command and
  re-probe before uploading an agent run.

### 2.3 `gcp-sa.json`

The service-account key. No editing — just place it and point `gcp.key_file` at it.

---

## 3. Verify configuration before collecting

```
python collect_stats.py --config config.json versions
```

Confirms every `version_cmd` resolves. The `main` agent must show a real version
before an agent run.

---

## 4. Run the job — one collector run == one Procyon loop == one cycle

### Step 1 — the baseline (clean laptop, no agent)

`base_id` stays `null`. `--run-id` is the baseline's identifier (like a test-case
number); agent runs will reference it.

```
python collect_stats.py --config config.json start --cycle 1 --base --run-id 1
    ... run ONE Procyon loop ...
    ... Ctrl-C the collector when the loop finishes ...
python collect_stats.py --config config.json upload --run <run_dir> --execute
```

### Step 2 — the agent run

Install the agent, then set `base_id` in `config.json` to the baseline's
`--run-id` from step 1 (e.g. `1`):

```
python collect_stats.py --config config.json start --cycle 1
    ... run ONE Procyon loop ...
    ... Ctrl-C ...
python collect_stats.py --config config.json upload --run <run_dir>            # DRY RUN
python collect_stats.py --config config.json upload --run <run_dir> --execute
```

**`<run_dir>`** is printed by `start` and lives under `base_dir`; it is named
`<host>_<testcase>_c<cycle>_<UTC-timestamp>` (e.g.
`C:/perf/collected/RajHP_OfficeProductivity_c1_20260723T140501Z`).

Command reference:

| Command | Key options |
|---|---|
| `versions` | probe agent versions and exit |
| `start` | `--cycle N` (required) · `--base` (this is the baseline) · `--run-id N` (baseline id, default 1) · `--test-case` (override) · `--note "…"` |
| `upload` | `--run <run_dir>` (required) · `--execute` (actually upload; default is dry run) · `--force` (replace an existing baseline) · `--bucket` / `--prefix` (override config) |

---

## 5. What success looks like

- **`upload` is dry-run by default** and prints every object path before anything
  leaves the laptop. Read that list; then re-run with `--execute`.
- After `--execute`, the run lands in the bucket as:

  ```
  <bucket>/agentperformancemanagement/euc/<test_case>/
    ├── baseline/<run-id>/<host>/{stats,transactions}/     (baseline run)
    └── <agent>/<version>/<host>/{stats,transactions}/     (agent run)
  ```

  `stats/stats.json` = the resource samples; `transactions/*.csv` = the Procyon
  CSV. A `_run_manifest.json` and a `_EXPORT_COMPLETE` timestamp marker sit at
  the run root.

### Overwrite rules

- An **agent version is one dataset** — re-testing the same version overwrites it
  (no date level in the path).
- A **baseline is never overwritten silently** — uploading a baseline run-id that
  already exists is refused; pass `--force` only when you deliberately mean to
  replace it (agent runs may already compare against it).

---

## 6. Platform notes

- **Windows: run elevated.** PPL-protected EDR processes may still deny psutil,
  showing `0.0` per-agent CPU/IO — **validate on one real laptop with the real
  agent before trusting per-agent numbers.** If they come back zero, the tool
  needs a Windows path shelling out to `typeperf`/`logman` (not built yet).
- **Long Windows paths.** `base_dir` + run dir + a Procyon filename can cross
  MAX_PATH (260). The tool uses the extended-length prefix so it works, but a
  **short `base_dir`** (e.g. `C:/perf`) is kinder.
- **Linux: run with `sudo`** — per-agent disk IO reads `0.0` without it.
- **Observed interval > configured.** Enumerating processes costs ~1.5 s, so a
  configured 5 s yields ~6.5 s. This is intentional; the real figure is recorded
  as `observed_interval_sec`.
- **Hard kills are survivable.** Every sample is flushed as taken; after a
  `kill -9`/reboot, `upload` rebuilds `stats.json` from `samples.jsonl`.

---

## 7. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `versions` shows the main agent as FAILED | wrong `version_cmd`/path or shell. Fix `agents.json`, re-run `versions`. Raw stdout is kept, so a wrong `version_regex` can be re-applied. |
| `upload` refuses: "AGENT run but config has no base_id" | set `base_id` in `config.json` to the baseline's run-id, or re-collect this as the baseline with `--base`. |
| `upload` refuses: main version is 'unknown' | the main agent's version probe failed. Fix `version_cmd`, re-run `versions`, re-collect. |
| `upload` refuses: baseline run-id already exists | intentional guard. Use a different `--run-id`, or `--force` to replace it deliberately. |
| "no Procyon CSV found for this window" | check `procyon_dir`, and that the loop's CSV timestamp falls within `procyon_grace_sec`. Stats still upload without it (a warning is printed). |
| Per-agent CPU/mem/IO are `0.0` | not elevated (Windows) / not `sudo` (Linux), **or** a PPL-protected EDR process — see §6. |
| `WinError 3` / path errors | almost always MAX_PATH — shorten `base_dir`. |

---

## 8. Reference

- `standalone_collector/README.md` — the tool's own reference (behaviour, known gaps).
- `orchestrator/docs/COMMON_STORAGE_DECISIONS.md` — why the layout/retention/config are as they are.
