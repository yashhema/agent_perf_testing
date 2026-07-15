#!/usr/bin/env python3
"""Collect ALL install + execution logs for a baseline run from the results
folder and EMAIL them as a single zip. Runs on the orchestrator box (where the
logs are collected). Read-only.

Gathers, for the run:
  - Install & Setup logs: artifacts/batch_logs/<batch>/... for every batch the
    run descends from (all installers / servers / steps / attempts: download,
    install, status_check, singletime_setup, agent_startup, verify_running).
  - Execution logs: results/<run>/... (jmeter logs, emulator stats, preflight).
Builds a MANIFEST.txt (categorized index + a scan for likely errors) and zips
everything, then mails it via local mailx (`mail -s .. -a <zip> <to>`).

By default it SKIPS raw data (*.jtl, *.jmx, ops *.csv) and any file over
--max-mb, so the email stays deliverable; pass --include-data to keep them.
Skipped files are still listed in the MANIFEST.

    python setup/email_run_logs.py 46 --email-to you@fiserv.com
    python setup/email_run_logs.py 46 --email-to a@x,b@y --include-data --max-mb 20
    python setup/email_run_logs.py 46 --no-email --output /tmp/run46_logs.zip
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine                                   # noqa: E402
from sqlalchemy.orm import Session                                     # noqa: E402

from orchestrator.config.settings import load_config                   # noqa: E402
from orchestrator.models.orm import (                                  # noqa: E402
    BaselineTestRunORM, TestBatchChildRunORM, BaselineTestRunTargetORM, ServerORM,
)

_ERROR_MARKERS = ("FAILED", "Traceback", "Errno", "Permission denied",
                  "exit=1", "not recognized", "cannot find", "No such file",
                  "OutOfMemory", "error:", "Error:")


def _find_dir(cands):
    for c in cands:
        if c and Path(c).is_dir():
            return Path(c)
    return None


def _resolve_roots(cfg, base_dir):
    bases = [base_dir, str(REPO / "orchestrator"), str(REPO), "."]
    art = _find_dir([str(Path(b) / "artifacts" / "batch_logs") for b in bases if b])
    rd = cfg.results_dir
    if Path(rd).is_absolute():
        res = Path(rd) if Path(rd).is_dir() else None
    else:
        res = _find_dir([str(Path(b) / rd) for b in bases if b])
    return art, res


def _exec_included(name: str, size: int, max_bytes: int, include_data: bool):
    low = name.lower()
    if not include_data and (low.endswith(".jtl") or low.endswith(".jmx")
                             or (low.endswith(".csv") and "ops_sequence" in low)):
        return False, "raw data (use --include-data)"
    if size > max_bytes:
        return False, f">{max_bytes // (1024 * 1024)}MB (use --max-mb)"
    return True, ""


def _scan_errors(path: Path):
    """Return the error markers found in a (small text) file, or []"""
    try:
        if path.stat().st_size > 512 * 1024:
            return []
        txt = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    return sorted({m for m in _ERROR_MARKERS if m in txt})


def gather(session, run_id, art_root, res_root, max_bytes, include_data):
    """Return (items, skipped). item = (arcname, abspath, category)."""
    items, skipped = [], []
    # Install logs — every batch the run descends from
    batch_ids = sorted({l.batch_id for l in session.query(TestBatchChildRunORM)
                        .filter(TestBatchChildRunORM.baseline_test_run_id == run_id).all()})
    if art_root:
        for bid in batch_ids:
            bdir = art_root / str(bid)
            if not bdir.is_dir():
                continue
            for p in bdir.rglob("*"):
                if not p.is_file():
                    continue
                if p.stat().st_size > max_bytes:
                    skipped.append((f"install/batch_{bid}/{p.relative_to(bdir)}",
                                    f">{max_bytes // (1024 * 1024)}MB"))
                    continue
                items.append((f"install/batch_{bid}/{p.relative_to(bdir)}", p, "Install & Setup"))
    # Execution logs — results/<run>/
    if res_root:
        rdir = res_root / str(run_id)
        if rdir.is_dir():
            for p in rdir.rglob("*"):
                if not p.is_file():
                    continue
                ok, why = _exec_included(p.name, p.stat().st_size, max_bytes, include_data)
                arc = f"execution/{p.relative_to(rdir)}"
                if ok:
                    items.append((arc, p, "Execution"))
                else:
                    skipped.append((arc, why))
    return items, skipped


def build_manifest(run_id, srv_names, items, skipped) -> str:
    lines = [f"Run {run_id} — collected logs",
             f"generated: {datetime.utcnow().isoformat()}Z",
             f"servers: {', '.join(srv_names) or '(none)'}",
             f"included files: {len(items)}   skipped: {len(skipped)}", ""]
    # error scan
    errs = []
    for arc, p, _cat in items:
        found = _scan_errors(p)
        if found:
            errs.append(f"  {arc}   [{', '.join(found)}]")
    lines.append("===== POSSIBLE ERRORS (files containing failure markers) =====")
    lines += errs or ["  (none found by marker scan)"]
    lines.append("")
    lines.append("===== INCLUDED FILES =====")
    for arc, p, cat in sorted(items):
        lines.append(f"  [{cat[:7]:7}] {arc}   ({p.stat().st_size} B)")
    if skipped:
        lines.append("")
        lines.append("===== SKIPPED (not attached) =====")
        for arc, why in sorted(skipped):
            lines.append(f"  {arc}   -- {why}")
    return "\n".join(lines)


def mail_file(path: Path, recipients: str, subject: str, body: str) -> int:
    if not shutil.which("mail"):
        print("  [error] 'mail' not installed. sudo dnf install mailx", file=sys.stderr)
        return 1
    cmd = ["mail", "-s", subject, "-a", str(path)] + [r.strip() for r in recipients.split(",") if r.strip()]
    print(f"# mailing -> {recipients}\n  cmd: {' '.join(cmd)}")
    proc = subprocess.run(cmd, input=body, text=True, capture_output=True, timeout=600)
    if proc.returncode != 0:
        print(f"  [error] mail rc={proc.returncode}: {proc.stderr.strip()}", file=sys.stderr)
        return 1
    print("  mail sent.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_id", type=int)
    ap.add_argument("--email-to", default=None, help="recipient(s), comma-separated")
    ap.add_argument("--no-email", action="store_true", help="build the zip but don't send")
    ap.add_argument("--output", type=Path, default=None, help="write the zip here (kept)")
    ap.add_argument("--include-data", action="store_true", help="also include *.jtl/*.jmx/ops csv")
    ap.add_argument("--max-mb", type=int, default=5, help="skip files larger than this (default 5)")
    ap.add_argument("--base-dir", default=None, help="dir containing artifacts/ and results/")
    ap.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    ap.add_argument("--db-url", default=None)
    a = ap.parse_args()

    if not a.no_email and not a.email_to:
        print("Provide --email-to <addr> (or --no-email to just build the zip).")
        return 2

    cfg = load_config(a.config)
    db_url = a.db_url or cfg.database.url
    art_root, res_root = _resolve_roots(cfg, a.base_dir)
    max_bytes = a.max_mb * 1024 * 1024
    print(f"# run={a.run_id}  db={db_url}")
    print(f"# artifacts/batch_logs: {art_root or 'NOT FOUND'}")
    print(f"# results root:         {res_root or 'NOT FOUND'} (cfg.results_dir={cfg.results_dir})")

    with Session(create_engine(db_url)) as session:
        run = session.get(BaselineTestRunORM, a.run_id)
        if not run:
            print(f"Run {a.run_id} not found.")
            return 1
        srv_names = []
        for t in (session.query(BaselineTestRunTargetORM)
                  .filter(BaselineTestRunTargetORM.baseline_test_run_id == a.run_id).all()):
            s = session.get(ServerORM, t.target_id)
            if s:
                srv_names.append(s.hostname)
        items, skipped = gather(session, a.run_id, art_root, res_root, max_bytes, a.include_data)

    if not items:
        print("No log files found for this run. Check --base-dir (dir containing "
              "artifacts/ and results/).")
        return 1

    manifest = build_manifest(a.run_id, srv_names, items, skipped)
    out_zip = a.output or (Path(cfg.results_dir if Path(cfg.results_dir).is_absolute()
                                else ".") / f"run_{a.run_id}_logs.zip")
    out_zip = Path(out_zip)
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("MANIFEST.txt", manifest)
        for arc, p, _cat in items:
            try:
                z.write(p, arc)
            except Exception as e:
                print(f"  [warn] could not add {arc}: {e}")
    size_mb = out_zip.stat().st_size / (1024 * 1024)
    print(f"# built {out_zip} ({size_mb:.1f} MB, {len(items)} files, {len(skipped)} skipped)")
    print("\n" + manifest)

    if a.no_email:
        return 0
    body = (f"All install + execution logs for baseline run {a.run_id}.\n"
            f"Servers: {', '.join(srv_names)}\n"
            f"{len(items)} files attached (zip), {len(skipped)} skipped.\n\n"
            "See MANIFEST.txt in the zip for the full index + error scan.\n")
    rc = mail_file(out_zip, a.email_to, f"Run {a.run_id} logs", body)
    if a.output is None and not a.no_email:
        try:
            out_zip.unlink()  # temp zip; keep only if --output was given
        except Exception:
            pass
    return rc


if __name__ == "__main__":
    sys.exit(main())
