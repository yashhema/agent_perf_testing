# Agent Step Parameters — what gets injected and how to read it

This is the reference for anyone **authoring a step** in an Agent Installer's
**SingleTime Setup**, **Live Action**, or **Post-Test Report** section.

Every step (a one-line `cmd` or a pasted `script`) runs with a set of values
injected as **environment variables**. Script steps additionally get a
generated **preamble** that turns most of those env vars into native, typed
variables so you can use them directly. Nothing is passed on the command line
(secrets must never appear in a process list / shell history).

---

## 1. What gets injected

| Variable | Target steps (`where=target`) | Orchestrator steps (`where=orchestrator`) | Format |
|---|:---:|:---:|---|
| `<datakey>` — one per agent parameter | ✅ | ✅ | string (see typing below) |
| `AGENT_PARAMS_JSON` — all params, typed | ✅ | ✅ | JSON object |
| `MONITORED_DIRS_JSON` — agent's watched dirs | ✅ | ✅ | JSON array of strings (**absent if none**) |
| `target_host` — target IP / hostname | ❌ | ✅ | string |
| `winrmuser` / `winrmpassword` (Windows target) | ❌ | ✅ | string |
| `linuxuser` / `linuxpassword` (Linux target) | ❌ | ✅ | string |

Notes:
- **Target connection vars** (`target_host`, `winrmuser`/`winrmpassword` or
  `linuxuser`/`linuxpassword`) are injected **only into orchestrator steps** —
  a target step already runs *on* the target, so it doesn't need them. Whether
  you get the `winrm*` pair or the `linux*` pair depends on the **target's** OS.
- The **Post-Test Report** step is always `where=orchestrator`, so it always
  receives the target connection vars.
- `MONITORED_DIRS_JSON` is injected into **both** step types, but is **omitted
  entirely** when the agent has no monitored directories for that OS — always
  default it to `"[]"` when reading.

---

## 2. Value typing

Each agent parameter has a `datatype`: `string` | `int` | `float` | `bool`.

- **Per-key env var** (`<datakey>`): always a **string**. Booleans are the
  literal text `"true"` / `"false"`; numbers are their string form; an unset
  value is `""`.
- **`AGENT_PARAMS_JSON`**: the same params but **typed** — ints are JSON
  numbers, bools are JSON booleans, etc.
- **Script-step preamble** (see below): native typed variables — `int`/`float`
  parse to numbers (or `None` if blank), `bool` parses truthy strings
  (`true/1/yes/on`) to `True`.

---

## 3. Reading in a **Python script step** (recommended)

For a `script` step with `language = python`, a preamble is auto-prepended that
creates a **native variable for each agent parameter** (by its `datakey`), and —
on orchestrator steps — for the target connection keys too. So you can use them
directly. Everything is *also* in `os.environ`.

```python
# ---- (auto-generated preamble runs above your script) ----
# It has already created native, typed vars for:
#   * every agent parameter, by its datakey   (e.g. API_TOKEN, POLL_SECONDS, ENABLED)
#   * target_host, winrmuser, winrmpassword    (orchestrator steps only)
# ---- operator script below ----
import os, json

# --- Agent parameters ---
# Option A: use the preamble-generated native vars directly:
#   API_TOKEN      -> str
#   POLL_SECONDS   -> int  (or None if unset)
#   ENABLED        -> bool
# Option B: read the whole typed dict at once:
params = json.loads(os.environ.get("AGENT_PARAMS_JSON", "{}"))
token  = params.get("API_TOKEN")

# --- Target connection (orchestrator steps only) ---
host = os.environ.get("target_host")
# Windows target:
win_user = os.environ.get("winrmuser")
win_pass = os.environ.get("winrmpassword")
# Linux target:
lin_user = os.environ.get("linuxuser")
lin_pass = os.environ.get("linuxpassword")

# --- Monitored directories (both step types; absent if the agent watches none) ---
monitored_dirs = json.loads(os.environ.get("MONITORED_DIRS_JSON", "[]"))
for d in monitored_dirs:
    ...  # e.g. enumerate / verify files the agent acted on

# ... do the work (e.g. WinRM/SSH into target_host, or call the agent's API) ...
```

### Reaching the target from an orchestrator step (typical pattern)

```python
import os, json
host = os.environ["target_host"]
user = os.environ.get("winrmuser")          # Windows target
pw   = os.environ.get("winrmpassword")

import winrm                                  # pip: pywinrm
s = winrm.Session(f"http://{host}:5985/wsman", auth=(user, pw), transport="ntlm")
r = s.run_ps("Get-ChildItem C:\\agent\\reports | Measure-Object | % Count")
print(r.std_out.decode())
```

(For a Linux target use `linuxuser`/`linuxpassword` with paramiko/SSH.)

> **Detect the target OS from which creds are present — don't hardcode host
> lists.** For a Windows target only `winrmuser`/`winrmpassword` are injected;
> for Linux only `linuxuser`/`linuxpassword`. `target_host` is the target's **IP
> address**, so comparing it against a list of hostnames will never match and
> silently send every host down one branch. Branch on the injected creds instead:
>
> ```python
> import os
> if os.environ.get("winrmuser"):           # Windows target
>     os_kind, port = "windows", 5985
>     user = os.environ["winrmuser"]; pw = os.environ["winrmpassword"]
> else:                                       # Linux target
>     os_kind, port = "linux", 22
>     user = os.environ["linuxuser"]; pw = os.environ["linuxpassword"]
> host = os.environ["target_host"]
> ```

---

## 4. Reading in a **command step** or **bash / powershell script**

Command steps get **no preamble** — only the environment variables. Read them
the normal way for the shell/language:

**Bash** (`language = bash`, or a target/orchestrator `cmd`):
```bash
echo "params: $AGENT_PARAMS_JSON"
echo "dirs:   $MONITORED_DIRS_JSON"
echo "host:   $target_host"          # orchestrator steps only
token="$API_TOKEN"                    # a per-key param
```

**PowerShell** (`language = powershell`):
```powershell
$params = $env:AGENT_PARAMS_JSON | ConvertFrom-Json
$dirs   = $env:MONITORED_DIRS_JSON | ConvertFrom-Json
$host_  = $env:target_host           # orchestrator steps only
$token  = $env:API_TOKEN
```
> The PowerShell preamble (script steps) also pre-declares typed `$<datakey>`
> variables, so `$API_TOKEN` etc. exist without reading `$env:` yourself.

**Windows `cmd` one-liner** (target command step on Windows):
```bat
echo %AGENT_PARAMS_JSON%  &  echo %MONITORED_DIRS_JSON%
```

---

## 5. The Post-Test Report step — emit the table

The Post-Test Report runs **one** step on the **orchestrator** after the load
test and must **print exactly one JSON object on stdout**. That object is stored
and rendered as a flat **key → value table** on the run dashboard (nested
objects/arrays are flattened with dotted / `[i]` keys).

```python
import os, json
host = os.environ["target_host"]
token = json.loads(os.environ.get("AGENT_PARAMS_JSON", "{}")).get("API_TOKEN")

# ... query the agent's management API / the target for what happened ...

report = {
    "files_scanned": 1240,
    "blocked": 17,
    "agent_version": "3.2.1",
    "policy": {"name": "PII", "mode": "enforce"},   # -> rows policy.name, policy.mode
}
print(json.dumps(report))   # <-- this is the ONLY thing that becomes the table
```

Rules of thumb:
- Print **only** the JSON object on stdout (log diagnostics to stderr).
- If stdout isn't valid JSON, the run still succeeds but the dashboard shows the
  parse error instead of a table.

---

## 6. Redaction & reserved names

- **Secrets are redacted in captured output.** Any agent parameter marked
  `issecret`, and the **target password** (`winrmpassword`/`linuxpassword`), are
  replaced with `<redacted>` in the step's saved stdout/stderr/logs. Your script
  still receives the **real** value in the environment — just don't expect to see
  it echoed back in the transcript.
- **Reserved datakeys.** You cannot create an agent parameter named any of:
  `target_host`, `winrmuser`, `winrmpassword`, `linuxuser`, `linuxpassword`,
  `MONITORED_DIRS_JSON` — these are auto-injected and would otherwise be shadowed.

---

## 7. Testing your step before a real run (the verifier)

Use **`setup/verify_agent_installer.py`** to dry-run an installer — *including
your step sections* — against a real target, so a broken step is caught **before**
it's used in a Grouped Test. No database is written at any point.

**What it does**
- Interactive CLI: you pick a **mode**, a **target server**, and an **agent**; it
  auto-resolves the one matching installer and the OS baseline snapshot.
- Three modes:
  1. **Full round-trip** — revert to OS snapshot → install → verify detected →
     run the step sections → uninstall → verify clean.
  2. **Install-only** — same up to the step sections, then leaves the agent
     installed.
  3. **Uninstall-only** — no revert; just verifies the uninstall path.
- Before reverting, it prints the **resolved credentials + connection target**
  so you can sanity-check them against the box first.
- In **modes 1 and 2**, after install + detection it runs your step sections with
  the **exact same injection prod uses** (agent params + `AGENT_PARAMS_JSON`, the
  target connection keys for orchestrator steps, and `MONITORED_DIRS_JSON`):

  | Stage | Section | What it verifies |
  |---|---|---|
  | **08** | SingleTime Setup | each step runs; `success_regex` matches; `on_failure` honored |
  | **09** | Live Action | the step list runs for every cycle (back-to-back, no load test) |
  | **10** | Post-Test Report | runs the single orchestrator step, then **`json.loads` + pretty-prints** the report exactly as the dashboard would table it. **Fails** if the step errors, prints nothing, or emits non-JSON. |

- Every command/step's stdout, stderr, exit code, regex verdict, and downloaded
  logs are printed **and** saved under
  `~/.verify_agent_installer_runs/<timestamp>/` (per-stage subdirs incl.
  `08_singletime_setup/`, `09_live_action/`, `10_post_run_step/`).
- For every **script** step, a byte-identical copy of the **exact script that
  ran** — the auto-generated preamble *plus* your body — is saved next to its
  logs as `<index>.script.<ext>` (e.g. `08_singletime_setup/0.script.py`). This
  is the file interpreter line numbers refer to (see *Reading a script-step
  failure* below). The same artifact is now written in **real prod runs** too,
  under each step's log dir.

**How to run**
```bash
cd <repo root: agent_perf_testing/>
python setup/verify_agent_installer.py
# answer the prompts: mode -> server -> agent
```
Mode 1 reverts the snapshot, so run it against a target you're happy to revert.

**What to check as a step author**
- The `MONITORED_DIRS_JSON injected into steps: [...]` line prints before the
  step stages (or a "non-file agent" note if the agent watches nothing) — confirm
  your dirs are there.
- SingleTime / Live Action: exit `0`, `success_regex` matched, `on_failure`
  behaved as intended.
- **Post-Test Report**: the pretty-printed JSON block is **exactly** what prod
  will store and render as a table. If you instead see *"stdout is not valid
  JSON"*, your script wrote extra text to stdout — send diagnostics to **stderr**
  and keep stdout to the single JSON object.
- **Redaction applies here too**: secret params and the target password show as
  `<redacted>` in the transcript, but your script still received the real values.

### Reading a script-step failure (line numbers)

When a **script** step fails, the verifier helps you jump straight to the line
in *your* script — not the generated preamble:

```
  --- singletime_setup [step 0] ---
    [STEP]    <python script>  (kind=script, where=orchestrator, on_failure=abort)
    [EXIT]    1
    [SCRIPT]  executed copy: /root/.verify_agent_installer_runs/<ts>/08_singletime_setup/0.script.py
    [SCRIPT]  your code starts at file line 9 (file line L -> your line L-8)
    --- stderr ---
      Traceback (most recent call last):
        File "/tmp/tmpXXXX.py", line 41, in <module>
          token = params["API_TOKEN"]
      KeyError: 'API_TOKEN'
    [ERROR]   script step 0 line 33: KeyError: 'API_TOKEN'
    [FAIL]    exit=41
```

Reading it:
- **`[ERROR] … line 33`** is the line **in your pasted script** (the verifier has
  already subtracted the preamble: file line 41 − 8 preamble lines = your line 33).
- **`[SCRIPT] executed copy:`** is the on-disk file you can open to see exactly
  what ran (preamble + your body); the interpreter's `File "…", line 41` refers
  to that combined file, and the saved copy is byte-identical, so line 41 in it
  is the failing line.
- **`your code starts at file line N`** is the offset, in case you want to map
  any other line number by hand.

Two caveats:
- The mapping is best-effort for **Python** tracebacks (it finds the deepest
  frame in your script file). For **bash/powershell** steps the raw stderr is
  still shown and a `[ERROR]` summary is printed when an error line is detectable,
  but there's no preamble-offset math (those preambles are short or empty).
- A **clean `exit 1` is not a traceback.** If your script catches its own error
  and `sys.exit(1)` (or just prints a message and exits non-zero), there's no
  file/line to map — you'll see `[ERROR]` echo the last stderr line and the
  `[SCRIPT] executed copy:` path to open. The fix lives in your script's logic,
  not in a stack frame.

> Related: **`setup/verify_monitor_patterns.py`** is a companion that checks the
> agent's `service_regex` patterns *and* that each monitored directory exists and
> is writable on the target — useful when validating the dirs themselves rather
> than a step script.

---

## 8. Quick reference

| You want… | Read this |
|---|---|
| One specific parameter, typed | preamble var `<datakey>` (script) or parse `AGENT_PARAMS_JSON` |
| One specific parameter, as text | env var `<datakey>` |
| All parameters, typed | `json.loads(AGENT_PARAMS_JSON)` |
| Target IP/hostname | `target_host` *(orchestrator steps)* |
| Target login | `winrmuser`/`winrmpassword` (Win) or `linuxuser`/`linuxpassword` (Linux) *(orchestrator steps)* |
| Dirs the agent watches | `json.loads(MONITORED_DIRS_JSON or "[]")` |
| Return a report table | `print(json.dumps({...}))` *(Post-Test Report only)* |
