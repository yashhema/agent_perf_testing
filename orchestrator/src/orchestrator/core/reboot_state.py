r"""Post-revert boot-stability check: detect a snapshot that has a *pending
reboot* baked into it.

Motivating failure: a Windows target snapshot booted, WinRM bound, then the OS
rebooted itself ~15s later (pending Windows Update / pending computer-rename),
so every agent-install attempt lost connectivity mid-call and the run thrashed
through retries forever. This module turns that into one fast, actionable
failure: "the snapshot is not boot-stable, re-prep it".

Design (confirmed 2026-06-04):
- FAIL FAST on detection (raise RuntimeError) -- same contract as
  baseline_orchestrator._check_dirty_snapshot. Consistent with the strict
  "snapshots must be clean" model; no mid-run fixes.
- HIGH-CONFIDENCE signals only block. The signals that actually cause an
  automatic reboot:
    Windows: WindowsUpdate\Auto Update\RebootRequired, pending computer
             rename (ComputerName != ActiveComputerName), pending domain join.
    Linux:   /var/run/reboot-required, `needs-restarting -r` (dnf/yum).
  Noisy signals (CBS RebootPending, PendingFileRenameOperations on Windows)
  are LOGGED for diagnostics but never block -- PendingFileRenameOperations in
  particular is extremely common and would cause false failures.
- A probe that CANNOT RUN (the box is briefly unreachable right after a
  revert/reboot) is NOT a failure -- it returns reachable=False and the caller
  proceeds. Transient reboots are absorbed upstream by
  baseline_execution.wait_for_stable_transport + the install reboot handler;
  only a *persistent* signal on a reachable box blocks. (Revised 2026-06-05 --
  the earlier "treat unprobeable as blocking" was too aggressive and hard-failed
  healthy boxes doing one settle/step reboot.)

Pure runtime check -- no DB, no migration. Shared by test_batch_worker (grouped
test Phase A), BaselineOrchestrator (sanity-check + emulator-target prep), and
the standalone setup/check_pending_reboot.py probe.
"""
from __future__ import annotations

import logging
from typing import Tuple

logger = logging.getLogger(__name__)

# Single-line PowerShell: emits two lines, "BLOCK=<csv>" and "INFO=<csv>".
# Registry paths with spaces are single-quoted inside the double-quoted -Command.
_WIN_PROBE = (
    'powershell -NoProfile -Command "'
    "$b=@(); $i=@();"
    "if (Test-Path 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\WindowsUpdate\\Auto Update\\RebootRequired') { $b += 'WindowsUpdate-RebootRequired' };"
    "try { $cn=(Get-ItemProperty 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\ComputerName\\ComputerName' -Name ComputerName -ErrorAction Stop).ComputerName;"
    " $acn=(Get-ItemProperty 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\ComputerName\\ActiveComputerName' -Name ComputerName -ErrorAction Stop).ComputerName;"
    " if ($cn -ne $acn) { $b += 'PendingComputerRename' } } catch {};"
    "if (Get-ItemProperty 'HKLM:\\SYSTEM\\CurrentControlSet\\Services\\Netlogon' -Name JoinDomain -ErrorAction SilentlyContinue) { $b += 'PendingDomainJoin' };"
    "if (Test-Path 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Component Based Servicing\\RebootPending') { $i += 'CBS-RebootPending' };"
    "if ((Get-ItemProperty 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\Session Manager' -Name PendingFileRenameOperations -ErrorAction SilentlyContinue).PendingFileRenameOperations) { $i += 'PendingFileRenameOperations' };"
    "Write-Output ('BLOCK=' + ($b -join ','));"
    "Write-Output ('INFO=' + ($i -join ','))"
    '"'
)

# Linux: /var/run/reboot-required (Debian/Ubuntu) + needs-restarting -r (RHEL).
# needs-restarting -r exits 1 when a reboot is required, 0 otherwise.
_LINUX_PROBE = (
    'b=""; i="";'
    ' [ -f /var/run/reboot-required ] && b="reboot-required-file";'
    ' if command -v needs-restarting >/dev/null 2>&1; then'
    '   needs-restarting -r >/dev/null 2>&1 || b="${b:+$b,}needs-restarting";'
    ' fi;'
    ' echo "BLOCK=$b"; echo "INFO=$i"'
)


def probe_pending_reboot(executor, os_family: str) -> Tuple[bool, list, list]:
    """Run the probe on the target. Returns (reachable, blocking, info).

    reachable=False means the probe command could NOT run (the box was briefly
    unreachable, e.g. mid settle/step reboot right after a revert). Callers
    treat that as 'unknown -> proceed', NOT a failure -- transient reboots are
    absorbed by wait_for_stable_transport + the install reboot handler. Only a
    positive `blocking` signal on a reachable box is a genuine persistent
    pending reboot.
    """
    cmd = _WIN_PROBE if str(os_family).lower() == "windows" else _LINUX_PROBE
    try:
        result = executor.execute(cmd)
    except Exception as e:  # briefly unreachable -- not a verdict, just unknown
        logger.warning(
            "pending-reboot probe could not run (target briefly unreachable): %s", e,
        )
        return False, [], []

    blocking: list = []
    info: list = []
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("BLOCK="):
            blocking = [s for s in line[len("BLOCK="):].split(",") if s]
        elif line.startswith("INFO="):
            info = [s for s in line[len("INFO="):].split(",") if s]
    return True, blocking, info


def check_pending_reboot(executor, os_family: str, hostname: str,
                         snapshot_name: str) -> None:
    """Pending-reboot gate. Proceeds if the box is briefly unprobeable or only
    has noisy signals; raises RuntimeError ONLY on a high-confidence
    (persistent) pending-reboot signal on a reachable box."""
    reachable, blocking, info = probe_pending_reboot(executor, os_family)
    if not reachable:
        logger.warning(
            "Pending-reboot check %s: probe could not run after revert to '%s' "
            "-- proceeding (transient reboots are absorbed by the stability "
            "wait + install reboot handling).", hostname, snapshot_name,
        )
        return
    if info:
        logger.info(
            "Pending-reboot check %s: non-blocking signals present (%s) "
            "after revert to '%s' -- logged, not failing.",
            hostname, ", ".join(info), snapshot_name,
        )
    if blocking:
        raise RuntimeError(
            f"Pending reboot detected on {hostname} after revert to "
            f"'{snapshot_name}' (signal(s): {', '.join(blocking)}). The snapshot "
            f"is not boot-stable -- the OS will reboot itself on startup. "
            f"Re-prep the target until it boots clean and re-snapshot in place "
            f"(replace_snapshot_inplace.py) before running."
        )
