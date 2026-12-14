#!/usr/bin/env python3
"""Hung Windows target (no RDP / WinRM / emulator /health): pull vSphere-side
evidence, optionally hard-reset the VM, then collect the on-disk evidence
(emulator logs, event logs) once it is back.

Run on the orchestrator (py311env) from the repo root:

    # 1. vSphere evidence only (read-only, no reset)
    python setup/vm_reset_and_collect.py --run-id 107

    # 2. evidence + HARD RESET + post-boot log collection
    python setup/vm_reset_and_collect.py --run-id 107 --reset

    python setup/vm_reset_and_collect.py --host 10.200.157.166 --reset --yes

Phase 1 (read-only, always): per VM ->
  * config: memory MB, vCPUs, power state, VMware Tools status, guest heartbeat
  * quickStats now: guest/host memory, ballooned, swapped, compressed, CPU MHz
  * perf history CSV (default last 6h): cpu.usage, mem.usage/active/consumed,
    mem.vmmemctl (balloon), mem.swapped, disk/net usage; 20s realtime for the
    last hour + 5-minute rollup for the window
  * last 50 vCenter events for the VM
Phase 2 (--reset only): ResetVM_Task (= pressing the reset button; the guest
  is hung so a graceful reboot can't work). Refuses if any baseline run that is
  NOT completed/failed/cancelled still uses the server (override: --force).
  Reset does NOT touch snapshots or the DB.
Phase 3 (after reset): waits for WinRM to come back, then runs
  diagnose_emulator_hang.ps1 via run_emulator_hang_diag.run_one. After a reboot
  the emulator is NOT running, so that verdict's "java died" line is expected -
  what matters is emulator.log / emulator_err.log (OOM?), the -Xmx line and the
  pre-reset event-log entries (low-memory events, 6008 unexpected shutdown).

Output: ./vm_reset_diag/<timestamp>/<hostname>/
"""
from __future__ import annotations

import argparse
import csv
import json
import socket
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import run_emulator_hang_diag as diag                                 # noqa: E402

from sqlalchemy import create_engine                                  # noqa: E402
from sqlalchemy.orm import Session                                    # noqa: E402

from orchestrator.config.credentials import CredentialsStore          # noqa: E402
from orchestrator.config.settings import load_config                  # noqa: E402
from orchestrator.infra.hypervisor import create_hypervisor_provider  # noqa: E402
from orchestrator.models.enums import BaselineTestState               # noqa: E402
from orchestrator.models.orm import (                                 # noqa: E402
    BaselineTestRunORM, BaselineTestRunTargetORM, LabORM,
)

REPO = diag.REPO
TERMINAL = {BaselineTestState.completed, BaselineTestState.failed, BaselineTestState.cancelled}
PERF_COUNTERS = [
    "cpu.usage.average", "cpu.ready.summation",
    "mem.usage.average", "mem.active.average", "mem.consumed.average",
    "mem.vmmemctl.average", "mem.swapped.average", "mem.swapinRate.average",
    "disk.usage.average", "net.usage.average",
]


def fault_str(e) -> str:
    """vSphere faults carry the missing privilege in .privilegeId."""
    priv = getattr(e, "privilegeId", None)
    msg = getattr(e, "msg", None) or str(e)
    return f"{type(e).__name__}: {msg}" + (f" [missing privilege: {priv}]" if priv else "")


def active_runs_using(session: Session, server_id: int):
    rows = (session.query(BaselineTestRunORM)
            .join(BaselineTestRunTargetORM,
                  BaselineTestRunTargetORM.baseline_test_run_id == BaselineTestRunORM.id)
            .filter(BaselineTestRunTargetORM.target_id == server_id).all())
    return [r for r in rows if r.state not in TERMINAL]


# ---------------------------------------------------------------- vSphere ---
def _safe(fn):
    """Read one vSphere property; a denied/missing one becomes a marker
    instead of aborting the whole summary (e.g. the account may read the VM
    but not its ESXi host -> NoPermission on vm.runtime.host.name)."""
    try:
        return fn()
    except Exception as e:
        priv = getattr(e, "privilegeId", None)
        return f"<denied{': ' + priv if priv else ''}: {type(e).__name__}>"


def vm_summary(vm) -> dict:
    qs = _safe(lambda: vm.summary.quickStats)
    q = (lambda attr: _safe(lambda: getattr(qs, attr))) if not isinstance(qs, str) else (lambda attr: qs)
    return {
        "vm_name": _safe(lambda: vm.name),
        "esxi_host": _safe(lambda: vm.runtime.host.name if vm.runtime.host else None),
        "power_state": _safe(lambda: str(vm.runtime.powerState)),
        "boot_time": _safe(lambda: str(vm.runtime.bootTime)),
        "memory_mb": _safe(lambda: vm.config.hardware.memoryMB),
        "num_cpu": _safe(lambda: vm.config.hardware.numCPU),
        "tools_running_status": _safe(lambda: vm.guest.toolsRunningStatus),
        "guest_heartbeat": _safe(lambda: str(vm.guestHeartbeatStatus)),
        "overall_status": _safe(lambda: str(vm.overallStatus)),
        "quick": {
            "overall_cpu_usage_mhz": q("overallCpuUsage"),
            "guest_memory_usage_mb": q("guestMemoryUsage"),
            "host_memory_usage_mb": q("hostMemoryUsage"),
            "ballooned_mb": q("balloonedMemory"),
            "swapped_mb": q("swappedMemory"),
            "compressed_kb": q("compressedMemory"),
            "consumed_overhead_mb": q("consumedOverheadMemory"),
            "uptime_sec": q("uptimeSeconds"),
        },
    }


def self_print_summary(summ: dict, host_dir: Path) -> None:
    (host_dir / "vsphere_vm_summary.json").write_text(json.dumps(summ, indent=2, default=str))
    q = summ["quick"]
    print(f"  VM '{summ['vm_name']}' on {summ['esxi_host']}: {summ['memory_mb']} MB RAM, "
          f"{summ['num_cpu']} vCPU, power={summ['power_state']}")
    print(f"  Tools={summ['tools_running_status']}  heartbeat={summ['guest_heartbeat']}  "
          f"boot={summ['boot_time']}")
    print(f"  now: CPU {q['overall_cpu_usage_mhz']} MHz, guest mem active {q['guest_memory_usage_mb']} MB, "
          f"host mem {q['host_memory_usage_mb']} MB, ballooned {q['ballooned_mb']} MB, "
          f"swapped {q['swapped_mb']} MB")


def perf_history(content, vm, hours: float, out_csv: Path) -> str:
    from pyVmomi import vim
    pm = content.perfManager
    by_name = {f"{c.groupInfo.key}.{c.nameInfo.key}.{c.rollupType}": c.key for c in pm.perfCounter}
    wanted = {n: by_name[n] for n in PERF_COUNTERS if n in by_name}
    id_to_name = {v: k for k, v in wanted.items()}
    rows, notes = [], []
    now = datetime.now(timezone.utc)
    for interval, start in ((20, now - timedelta(hours=1)), (300, now - timedelta(hours=hours))):
        metric_ids = [vim.PerformanceManager.MetricId(counterId=k, instance="") for k in wanted.values()]
        spec = vim.PerformanceManager.QuerySpec(entity=vm, metricId=metric_ids, intervalId=interval,
                                                startTime=start, endTime=now)
        try:
            res = pm.QueryPerf(querySpec=[spec])
        except Exception as e:
            notes.append(f"interval {interval}s: query failed: {e}")
            continue
        if not res:
            notes.append(f"interval {interval}s: no data (stats level too low?)")
            continue
        stamps = [s.timestamp for s in res[0].sampleInfo]
        series = {id_to_name.get(v.id.counterId, str(v.id.counterId)): v.value for v in res[0].value}
        for i, ts in enumerate(stamps):
            row = {"interval_s": interval, "timestamp_utc": ts.isoformat()}
            for name, vals in series.items():
                row[name] = vals[i] if i < len(vals) else ""
            rows.append(row)
        notes.append(f"interval {interval}s: {len(stamps)} samples, counters={sorted(series)}")
    if rows:
        cols = ["interval_s", "timestamp_utc"] + [n for n in PERF_COUNTERS if any(n in r for r in rows)]
        with open(out_csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        # quick peaks for the console (units: cpu/mem usage = 1/100 %, mem KB)
        def peak(n):
            vals = [r[n] for r in rows if isinstance(r.get(n), int) and r[n] >= 0]
            return max(vals) if vals else None
        p = {n: peak(n) for n in ("cpu.usage.average", "mem.usage.average", "mem.active.average",
                                  "mem.vmmemctl.average", "mem.swapped.average")}
        notes.append(
            "PEAKS: cpu {0}%, mem usage {1}%, mem active {2} MB, balloon {3} MB, swapped {4} MB".format(
                None if p["cpu.usage.average"] is None else p["cpu.usage.average"] / 100,
                None if p["mem.usage.average"] is None else p["mem.usage.average"] / 100,
                None if p["mem.active.average"] is None else p["mem.active.average"] // 1024,
                None if p["mem.vmmemctl.average"] is None else p["mem.vmmemctl.average"] // 1024,
                None if p["mem.swapped.average"] is None else p["mem.swapped.average"] // 1024,
            ))
    return "\n".join(notes)


def vm_events(content, vm, hours: float, max_events: int = 50) -> list:
    from pyVmomi import vim
    spec = vim.event.EventFilterSpec(
        entity=vim.event.EventFilterSpec.ByEntity(entity=vm, recursion="self"),
        time=vim.event.EventFilterSpec.ByTime(
            beginTime=datetime.now(timezone.utc) - timedelta(hours=hours)),
    )
    try:
        evs = content.eventManager.QueryEvents(spec) or []
    except Exception as e:
        return [f"QueryEvents failed: {e}"]
    evs = sorted(evs, key=lambda e: e.createdTime)[-max_events:]
    return [f"{e.createdTime.isoformat()}  {type(e).__name__}  {e.fullFormattedMessage}" for e in evs]


def wait_task(task, timeout=600):
    from pyVmomi import vim
    t0 = time.time()
    while task.info.state not in (vim.TaskInfo.State.success, vim.TaskInfo.State.error):
        if time.time() - t0 > timeout:
            raise TimeoutError("vSphere task timed out")
        time.sleep(2)
    if task.info.state == vim.TaskInfo.State.error:
        raise RuntimeError(f"vSphere task failed: {task.info.error}")


def wait_tcp(host: str, port: int, timeout: int) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            socket.create_connection((host, port), timeout=5).close()
            return True
        except OSError:
            time.sleep(10)
    return False


# ------------------------------------------------------------------- main ---
def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run-id", type=int)
    p.add_argument("--servers")
    p.add_argument("--host")
    p.add_argument("--hours", type=float, default=6, help="perf/event history window (default 6)")
    p.add_argument("--reset", action="store_true", help="HARD RESET the VM(s) after collecting vSphere stats")
    p.add_argument("--collect-only", action="store_true",
                   help="VM already reset by someone else: skip vSphere/reset, just collect logs via WinRM")
    p.add_argument("--yes", action="store_true", help="don't prompt before reset")
    p.add_argument("--force", action="store_true", help="reset even if a non-terminal run uses the server")
    p.add_argument("--boot-timeout", type=int, default=900, help="seconds to wait for WinRM after reset")
    p.add_argument("--settle", type=int, default=90, help="extra seconds after WinRM port opens")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--max-zip-mb", type=int, default=50)
    p.add_argument("--out", default="vm_reset_diag")
    p.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--credentials", default=str(REPO / "orchestrator" / "config" / "credentials.json"))
    args = p.parse_args()

    cfg = load_config(args.config)
    credentials = CredentialsStore(args.credentials)
    engine = create_engine(args.db_url or cfg.database.url)
    out_root = Path(args.out) / datetime.now().strftime("%Y%m%d_%H%M%S")
    providers = {}
    reset_done = []

    with Session(engine) as session:
        servers = diag.resolve_servers(session, args)
        if not servers:
            return 1

        if args.collect_only:
            reset_done = list(servers)
            servers_phase1 = []
        else:
            servers_phase1 = servers
        # ---------------- phase 1: vSphere evidence ----------------
        for s in servers_phase1:
            host_dir = out_root / s.hostname
            host_dir.mkdir(parents=True, exist_ok=True)
            print(f"\n######## {s.hostname} (id={s.id}, {s.ip_address}) ########")
            print(f"  emulator /health from orchestrator: {diag.probe_health(s.ip_address, args.port)}")
            lab = session.get(LabORM, s.lab_id)
            if lab.hypervisor_type.value != "vsphere":
                print(f"  SKIP: lab hypervisor is {lab.hypervisor_type.value}, not vsphere")
                continue
            if lab.id not in providers:
                try:
                    providers[lab.id] = create_hypervisor_provider(
                        "vsphere", lab.hypervisor_manager_url, lab.hypervisor_manager_port,
                        credentials.get_hypervisor_credential("vsphere"))
                except Exception as e:
                    print(f"  FAIL: vSphere connect: {fault_str(e)}")
                    continue
            prov = providers[lab.id]
            try:
                vm = prov._find_vm(s.server_infra_ref)
            except Exception as e:
                print(f"  FAIL: VM lookup ({s.server_infra_ref}): {fault_str(e)}")
                continue
            try:
                summ = vm_summary(vm)
            except Exception as e:
                print(f"  vm summary FAILED: {fault_str(e)}")
                summ = None
            if summ is not None:
                self_print_summary(summ, host_dir)
            try:
                notes = perf_history(prov._content, vm, args.hours, host_dir / "vsphere_perf.csv")
            except Exception as e:
                notes = f"perf history FAILED: {fault_str(e)}"
            print("  " + notes.replace("\n", "\n  "))
            try:
                events = vm_events(prov._content, vm, args.hours)
            except Exception as e:
                events = [f"events FAILED: {fault_str(e)}"]
            (host_dir / "vsphere_events.txt").write_text("\n".join(events) + "\n", encoding="utf-8")
            print(f"  {len(events)} vCenter event line(s) saved; last 5:")
            for e in events[-5:]:
                print(f"    {e}")

            # ---------------- phase 2: reset ----------------
            if not args.reset:
                continue
            busy = active_runs_using(session, s.id)
            if busy and not args.force:
                print(f"  REFUSING RESET: non-terminal run(s) use this server: "
                      f"{[(r.id, r.state.value) for r in busy]} (use --force to override)")
                continue
            if not args.yes:
                ans = input(f"  HARD RESET VM '{vm.name}' now? type 'yes': ").strip().lower()
                if ans != "yes":
                    print("  reset skipped")
                    continue
            print(f"  resetting '{vm.name}' (ResetVM_Task)...")
            try:
                wait_task(vm.ResetVM_Task())
                print("  reset issued OK")
                reset_done.append(s)
            except Exception as e:
                print(f"  ResetVM_Task FAILED: {fault_str(e)}")
                # Same path the orchestrator itself uses (provider.hard_reset):
                # PowerOff + PowerOn, i.e. Interact.PowerOff/PowerOn privileges.
                print("  falling back to power-off + power-on (orchestrator's hard_reset path)...")
                try:
                    prov.hard_reset(s.server_infra_ref)
                    print("  power-cycle OK")
                    reset_done.append(s)
                except Exception as e2:
                    print(f"  power-cycle FAILED: {fault_str(e2)}")
                    print("  -> ask the vSphere admin to reset the VM, then run with --collect-only")

        # ---------------- phase 3: post-boot log collection ----------------
        if reset_done:
            print("\n==== waiting for reset VMs to boot, then collecting on-disk logs ====")
            ns = argparse.Namespace(port=args.port, timeout=args.timeout, no_thread_dump=True,
                                    dry_run=False, max_zip_mb=args.max_zip_mb)
            for s in reset_done:
                print(f"\n  {s.hostname}: waiting up to {args.boot_timeout}s for WinRM {s.ip_address}:5985 ...")
                if not wait_tcp(s.ip_address, 5985, args.boot_timeout):
                    print(f"  {s.hostname}: WinRM never came back - check the VM console in vSphere")
                    continue
                print(f"  WinRM port open; settling {args.settle}s")
                time.sleep(args.settle)
                diag.run_one(s, credentials, ns, out_root / s.hostname / "post_reset")
            print("\n  NOTE: after a reboot the emulator is not running, so 'java died / nothing on 8080'"
                  "\n  in the verdict is expected. Look at emulator_err.log / emulator.log (OOM?), the -Xmx"
                  "\n  line, and pre-reset event-log entries (low-memory, 6008 unexpected shutdown).")

    print(f"\nResults under {out_root.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
