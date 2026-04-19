# VM Reset + Stage Retry — Design Handover

Status: **design / handover**
Author: drafted 2026-04-18
Owner: next implementer

Small, self-contained feature. Goal: make the test run robust to a
transient class of failures where a VM becomes SSH/WinRM-unreachable
after a snapshot revert (classic "VM booted weird" symptom) — **without**
violating the existing "no mid-run fixes" rule.

---

## 1. Intent

Today: if a target's SSH/WinRM check fails after a stage action (usually
a snapshot revert), the whole test run fails. That is too strict for a
real-world hypervisor that occasionally hangs a VM on revert.

New behavior: on that specific failure, the orchestrator does what a
human operator would do anyway — hard-reset the VM and retry the *whole
stage* from its entry snapshot. Bounded so it cannot loop and cannot
mask systemic problems.

This is **not** a mid-run fix: no state is reconstructed, no partial
recovery, no "continue from where we were." The stage is re-run from
its first state.

---

## 2. Scope

### 2.1 Applies to stages with VM ops

| Stage | Retry-eligible? | Rationale |
|---|---|---|
| `validating` | no | no VM ops |
| `deploying_loadgen` | yes | revert + deploy on loadgen |
| `deploying_calibration` | yes | revert + deploy on target |
| `calibrating` | yes | emulator running on target under load |
| `generating` | no | loadgen-local JMX generation |
| `deploying_testing` | yes | revert + deploy on target |
| `executing` | yes | emulator + JMeter under load |
| `comparing` | no | DB ops only |
| `storing` | no | DB ops only |

### 2.2 Trigger

A retry is attempted when, during a retry-eligible stage:

- the stage's SSH/WinRM connectivity check to a target fails, AND
- the target was expected to be reachable (i.e. the revert/deploy path
  has already been executed and the VM should be up)

Other failure modes (install script exit nonzero, JMeter nonzero, emulator
stats mismatch) are **not** retry triggers. Those are code/config bugs,
not hypervisor hangs — let them fail.

### 2.3 Retry scope and limit

- Scope key: `(server_id, stage_name, cycle_number)`.
- Limit: **1** retry per scope. A second connectivity failure in the
  same scope fails the test.
- `cycle_number` is 1 for single-cycle stages (deploying_loadgen) and
  the actual cycle index for per-cycle stages (deploying_testing,
  executing). This makes transient blips in different cycles
  independent events, consistent with how a human would think about
  them.

---

## 3. Retry action (per trigger)

1. Log the trigger with full context (server, stage, cycle, timeout used).
2. Call `provider.hard_reset(server.server_infra_ref)` — new method on
   `HypervisorProvider` that does a power-off followed by power-on at
   hypervisor level. Does **not** do a guest-OS-initiated reboot,
   because if SSH is dead the guest can't be asked.
3. Wait for connectivity: call `wait_for_ssh` (already exists; also
   handles WinRM when `os_family=windows`) with a timeout of
   `reset_retry_wait_sec` (config, default 180s).
4. On success: revert the target back to the **stage entry snapshot**
   (same snapshot the stage started from), then re-execute the stage
   from its first state.
5. On failure (still unreachable after timeout): mark the test run
   failed with reason
   `reset retry exhausted on {server} during {stage} cycle {n}`.

### 3.1 Stage entry snapshot

Every retry-eligible stage already has a well-defined entry snapshot
(see §2.1 — all of them are revert-first stages). Tracking: store
`stage_entry_snapshot_id` on the per-cycle state record when the stage
begins.

---

## 4. Schema

### 4.1 New table `test_run_stage_retries`

Tracks retry bookkeeping so the cap is enforceable across restarts
and visible for post-mortem.

| Column | Type | Notes |
|---|---|---|
| `id` | int PK | |
| `test_run_id` | int FK → baseline_test_runs.id | |
| `server_id` | int FK → servers.id | |
| `stage_name` | varchar(64) | state machine stage enum value |
| `cycle_number` | int | 1 for single-cycle stages |
| `attempted_at` | datetime | |
| `outcome` | enum(`reset_ok_retry_succeeded`, `reset_ok_retry_failed`, `reset_failed`) | |
| `trigger_reason` | text | e.g. "SSH timeout after revert" |
| `log_ref` | text | pointer to captured hard-reset + wait logs |

Cap enforcement: before attempting a retry for `(test_run, server,
stage, cycle)`, count rows in this table with that key. If ≥ 1, do not
retry; fail the test.

### 4.2 Optional column on per-cycle state record

`stage_entry_snapshot_id int NULL` — the snapshot the current stage
entered from, so retry can revert back to it. If the state machine
already persists enough to reconstruct this (e.g. the previous stage's
output snapshot is stored), skip this and compute it.

---

## 5. Config

New keys in `orchestrator.yaml` under a new section:

```yaml
reset_retry:
  enabled: true                 # global kill switch
  wait_sec: 180                 # wait for SSH/WinRM after reset
  max_per_stage_scope: 1        # hardcoded to 1 per design; exposed as a knob for ops
```

Default `enabled: true` — this is meant to be the normal behavior, not
an opt-in. Kill switch exists so an operator can turn it off during a
debugging session when they want the raw failure.

---

## 6. Hypervisor provider changes

Add abstract method to `HypervisorProvider`:

```python
@abc.abstractmethod
def hard_reset(self, server_ref: dict) -> None:
    """Hypervisor-level power cycle. Does not involve the guest OS."""
```

### 6.1 VSphereProvider

```python
def hard_reset(self, server_ref: dict) -> None:
    vm = self._find_vm(server_ref)
    if vm.runtime.powerState != vim.VirtualMachinePowerState.poweredOff:
        task = vm.PowerOffVM_Task()
        self._wait_for_task(task)
    task = vm.PowerOnVM_Task()
    self._wait_for_task(task)
```

### 6.2 ProxmoxProvider / VultrProvider

Implement analogously using each provider's native power-cycle API.

### 6.3 MockProvider

Log only.

---

## 7. Non-goals

- No mid-stage recovery — retries are always from stage entry.
- No retry on non-connectivity failures.
- No retry chain — max 1, full stop.
- Not a replacement for manual operator diagnostics — if retries are
  firing frequently, the hypervisor/target is unhealthy and the
  operator should investigate.
- Not enabled for the existing manual workflow (admin UI
  revert/install/snapshot clicks); this is test-run-internal only.

---

## 8. Observability

- Every retry attempt writes one row in `test_run_stage_retries`.
- Test run detail UI should surface these rows prominently if any
  exist — "reset was needed" is useful signal even on a passing test.
- Metric to add later: count of retries per day, per lab, per stage.
  If a lab starts seeing frequent retries, its hypervisor or network
  probably needs attention.

---

## 9. Migration checklist for the next session

- [ ] Alembic migration for `test_run_stage_retries` (works on SQL
      Server + PostgreSQL).
- [ ] `HypervisorProvider.hard_reset` abstract + three concrete
      implementations + mock.
- [ ] Config plumbing for `reset_retry.*` in `config/settings.py`.
- [ ] Retry logic at each retry-eligible stage's SSH/WinRM check site.
      Look for existing `wait_for_ssh` callers in `core/baseline_*`.
- [ ] Unit test: retry fires on simulated SSH timeout, succeeds on
      second try.
- [ ] Unit test: second consecutive timeout fails the test (cap
      enforced).
- [ ] UI surface for retry history on the test run detail page.
- [ ] `docs/workfile.txt` entry per project hard rule.

---

## 10. References

- State machine: `orchestrator/docs/STATE_MACHINE_REDESIGN.md` —
  retry-eligible stages listed in §2.1 are drawn from there.
- Existing connectivity wait: `core/baseline_execution.py::wait_for_ssh`.
- Hypervisor abstraction: `orchestrator/src/orchestrator/infra/hypervisor.py`
  — `HypervisorProvider`, `VSphereProvider`, `ProxmoxProvider`,
  `VultrProvider`, `MockProvider`.
