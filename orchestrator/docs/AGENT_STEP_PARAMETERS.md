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

## 7. Quick reference

| You want… | Read this |
|---|---|
| One specific parameter, typed | preamble var `<datakey>` (script) or parse `AGENT_PARAMS_JSON` |
| One specific parameter, as text | env var `<datakey>` |
| All parameters, typed | `json.loads(AGENT_PARAMS_JSON)` |
| Target IP/hostname | `target_host` *(orchestrator steps)* |
| Target login | `winrmuser`/`winrmpassword` (Win) or `linuxuser`/`linuxpassword` (Linux) *(orchestrator steps)* |
| Dirs the agent watches | `json.loads(MONITORED_DIRS_JSON or "[]")` |
| Return a report table | `print(json.dumps({...}))` *(Post-Test Report only)* |
