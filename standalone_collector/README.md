# Standalone Stats Collector (EUC / laptop)

Produces the **same `stats.json`** as the server lab's emulator, so both worlds
land in one storage area with one structure and one report.

| | server lab | EUC lab (this tool) |
|---|---|---|
| load driver | JMeter | Procyon (run manually) |
| transaction timing | `*.jtl` | Procyon CSV |
| transaction summary | computed from JTL | Procyon's own score row |
| **stats** | emulator psutil collector | **this tool** — identical output |

The collector never generates the Procyon CSV; it picks it up and ships it
alongside the stats.

## Install

```
pip install --user psutil                    # for `start`
pip install --user google-cloud-storage      # for `upload` only
```
Python 3.8+. No `orchestrator.*` imports — copy this folder to any laptop.

## Setup

```
cp config.example.json  config.json
cp agents.example.json  agents.json
```

| Field | Meaning |
|---|---|
| `lab` | `euc` or `server` — the first path level in the bucket |
| `test_case` | Procyon test case (EUC) / template type (server) |
| `base_dir` | **where stats are written locally** |
| `procyon_dir` | **where Procyon CSVs are read from** (or `procyon_paths` for an explicit list) |
| `processes` | regex list of process names to monitor |
| `agents_file` | the version-command file |
| `interval_sec` | sample interval, 5 to match the server lab |
| `base_id` | the baseline's run id. **Required for agent runs** |
| `gcp.key_file` | **service-account JSON**; relative paths resolve next to `config.json` |
| `gcp.bucket` / `prefix` / `project_id` | destination |

`agents.json` — one entry per agent, `main: true` on the one that becomes the
`<agent>/<version>` path. A failing command is recorded and never aborts a run;
raw stdout is always kept so a wrong `version_regex` can be re-applied later
without re-running anything.

Check it before collecting:
```
python collect_stats.py --config config.json versions
```

## Use — one collector run == one Procyon loop == one cycle

**1. Clean laptop first (the baseline).** `--run-id` is its identifier, like a
test-case number:
```
python collect_stats.py --config config.json start --cycle 1 --base --run-id 1
   ... run ONE Procyon loop ...  Ctrl-C ...
python collect_stats.py --config config.json upload --run <run_dir> --execute
```

**2. Install the agent, put that number into `config.json` as `base_id`:**
```
python collect_stats.py --config config.json start --cycle 1
   ... run ONE Procyon loop ...  Ctrl-C ...
python collect_stats.py --config config.json upload --run <run_dir>            # dry run
python collect_stats.py --config config.json upload --run <run_dir> --execute
```

`upload` is a **dry run by default** and prints every object path before
anything leaves the machine.

## Layout

Local, under `base_dir/<run_id>/`:
```
_run_manifest.json           identity, probed versions (+ raw stdout), cadence, Procyon info
samples.jsonl                one sample per line, flushed+fsynced as taken
<host>/stats/stats.json      metadata + samples + summary  (emulator-identical)
<host>/transactions/*.csv    the Procyon CSV(s), copied in at upload time
```
`<host>` sits above `stats/` to match how the orchestrator already writes
results on disk (`results/<run>/server_<id>/{stats,jtl}/`).

In the bucket — **identical five levels in both labs**:
```
<bucket>/agentperformancemanagement/
├── euc/OfficeProductivity/
│   ├── baseline/1/RajHP/{stats,transactions}/
│   └── crowdstrike/7.20.19507/RajHP/{stats,transactions}/
└── server/server_steady/
    ├── baseline/41/prox-tgt-09/{stats,transactions}/
    └── crowdstrike/7.20.19507/prox-tgt-09/{stats,transactions}/
```
`{euc|server}/<template>/<baseline/runid | agent/version>/<host>/{stats,transactions}/`

EUC puts one file in `stats/`; the server lab puts one per LP×cycle. Same
folders either way, so anything that reads one reads the other.

## How the numbers are captured — same as the server lab, per platform

This tool does exactly what the emulator does on our Windows and Linux
servers — the same psutil calls, the same guards, the same 0.0-on-denial
behaviour. What differs per platform is what the OS lets psutil see.

**The mechanism (all platforms):**
- System CPU — `/proc/stat` on Linux (busy = 1 − (idle+iowait)/total over the
  delta); `psutil.cpu_percent()` fallback on Windows/macOS.
- System memory / disk / network — `virtual_memory()`, `disk_io_counters()`,
  `net_io_counters()`; rates computed in Python as Δbytes/Δtime. Network is
  **system-wide only** — no platform gives per-process network bytes through
  psutil (that would need eBPF on Linux / ETW on Windows; deliberately not
  done, matching the server lab).
- Per-agent (processes matching `processes`) — CPU%, mem%, RSS from
  `process_iter`; disk IO from a `Process.io_counters()` delta, guarded to
  `0.0` when the OS denies it.

**Linux** — run with `sudo`, mirroring the server lab where the emulator runs
as root under systemd. `/proc/<pid>/stat` and `/proc/<pid>/status` are
world-readable, so per-agent CPU/mem are real numbers even for anti-tamper
agents and even without root — but `/proc/<pid>/io` is root/owner-only, so
without `sudo` per-agent **disk IO** silently reads `0.0`. Hardened agents
using LSM hooks can deny `/proc/<pid>/io` even to root; that reads `0.0` too
(the server lab has the identical gap).

**Windows** — run from an elevated (Administrator) prompt, like the emulator on
Windows targets. Per-agent CPU/mem/IO work for normal services. PPL-protected
EDR processes deny these reads even elevated — see the Known-gap entry below;
validate on one real laptop before trusting per-agent numbers.

**macOS** — the collector starts, samples and uploads, but degraded: psutil has
no `Process.io_counters()` on macOS, so per-agent disk IO is **always** `0.0`
for every process; reading other users' processes (any EDR agent) needs `sudo`;
and Procyon has no macOS build, so there is no transactions side. Not a
supported lab platform today — treat any macOS dataset as system-level stats
only.

## Behaviour worth knowing

**An agent version is one dataset.** Re-testing a version **overwrites** it —
there is no per-object skip and no run-id under `<version>`. There is
deliberately **no date level** in the path either: a date would make a re-test
on a later day a sibling instead of a replacement. The date is in the manifest,
and retention can rank versions by object update time, which `list_blobs`
returns for free.

**A baseline is not overwritten silently.** Agent runs may already compare
against it, so `upload` refuses if that baseline run id already exists and
requires `--force` to replace it deliberately.

**Two hard refusals**, both because the alternative corrupts data quietly:
an agent run with no `base_id` (would be filed under a baseline that does not
exist), and an agent run whose version probe failed (would collide with every
other failed probe under `unknown`).

**Files are stored verbatim, not gzipped.** The corpus is small, and gzip costs
console preview / `gsutil cat` / any dumb reader while buying nothing for
BigQuery: gzip is not splittable, and `stats.json` is a single nested document
BigQuery cannot load either way. Querying it needs a curated Parquet zone, not
compression of the raw zone.

**Hard kills are survivable.** Every sample is flushed and fsynced as taken. A
clean Ctrl-C / SIGTERM / Ctrl-Break assembles `stats.json` on the spot; after a
`kill -9` or a reboot, `upload` rebuilds it from `samples.jsonl`, dropping a
truncated final line with a warning.

**Observed interval > configured interval.** The emulator sleeps the *full*
interval after each sample, so the real period is interval + collection cost.
Enumerating processes costs ~1.5 s on a normal laptop, so a configured 5 s
yields ~6.5 s. That is the emulator's behaviour, kept deliberately; the actual
figure is recorded as `observed_interval_sec` and printed at the end rather
than silently claiming the configured value.

**Long Windows paths.** `base_dir` + run dir + a Procyon filename crosses
MAX_PATH (260) easily — measured at 272 chars in testing, failing as a
misleading `WinError 3`. Every filesystem call uses the extended-length prefix,
so deep `base_dir` values work; a short one is still kinder.

**Known gap — protected processes.** psutil returns `AccessDenied` for
PPL-protected EDR processes, and running as admin does not help; their
per-process CPU/IO then reads `0.0`. The server lab has the same gap. PerfMon
(what EUC uses today) can read those counters via PDH where psutil cannot.
**Validate on one real laptop with the real agent before trusting per-agent
numbers.** If they come back zeros, this tool needs a Windows path that shells
out to `typeperf`/`logman` and normalises into the same JSON.

**Self-reported versions.** Versions come from the configured commands run on
the box, not stamped at install time like the server lab's
`installed_package_versions`. The manifest records this in
`main_agent_version_source`.

## Verified

Compiles, pyflakes-clean, exercised end to end on Windows: version probing
(success and failure), clean stop via signal, hard kill with recovery at
upload, Procyon pickup by time window, baseline and agent object paths in both
labs, and all three refusal guards. Output diffed field-by-field against a real
emulator `stats.json` — all keys match; per-sample `process_stats` additionally
carries `disk_read_rate_mbps` / `disk_write_rate_mbps`, which the current
emulator also emits (stored files predate those fields; readers default them).
