#!/usr/bin/env python3
"""GCS export console: browse baselines/batches, export, explain, validate.

READ-ONLY except the `export` actions (which reuse the orchestrator's own
`services/gcs_export.py`, so events are recorded in `gcs_export_events`
exactly like the Data Export page).  Credentials resolve the SAME way as the
orchestrator: orchestrator/config/gcs_export.json -> key_file relative to it.

Why this exists: the exporter never logs expected failures -- refusals and
per-host upload errors go into `gcs_export_events.error_detail` (JSON) and the
orchestrator log stays silent.  'partial' = some hosts uploaded, some did not;
the reason is in that column.  This tool prints it decoded, with hints.

Interactive mode (default when run with no arguments on a terminal)
-------------------------------------------------------------------
    Main menu: Baselines / Batches
      Baseline -> export | show child batches | list exports | validate transfer
        (all three act on the BASELINE run itself)
      Batch    -> export | list exports | validate transfer
        (batch export is REFUSED until the parent baseline has a successful
         export -- export the baseline first)
    Every listing shows the latest export status inline.

Non-interactive (scriptable) usage
----------------------------------
    python setup/diagnose_gcs_export.py --recent            # last 10 events
    python setup/diagnose_gcs_export.py --run 41            # events + bucket diff
    python setup/diagnose_gcs_export.py --batch 6
    python setup/diagnose_gcs_export.py --run 41 --no-bucket
    # overrides, same names as setup/export_to_gcs.py:
    --config <orchestrator.yaml>  --db-url <url>  --results-dir <dir>
    --gcp-config orchestrator/config/gcs_export.json
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

HINTS = [
    ("baseline already exists", "expected refusal: the baseline is already in the "
     "bucket. Re-export with force ONLY if you mean to replace it."),
    ("version .*unresolved|unresolved", "main-agent version could not be resolved "
     "(installed_package_versions missing for this batch/server/agent-set). "
     "Check setup/diagnose_base_data.py / GROUPED_TEST_ORM_MAP section 6.3."),
    ("403|Forbidden", "service account lacks storage permissions on the bucket "
     "(needs roles/storage.objectAdmin or equivalent)."),
    ("401|credential|Unauthorized", "credential problem -- check key_file in "
     "orchestrator/config/gcs_export.json and the gcp-sa.json it points to."),
    ("no stats/jtl|no directory", "nothing to upload for that server: results dir "
     "missing/empty on THIS box (wrong results_dir? run executed elsewhere?)."),
    ("No module named", "GCS client library missing in this venv: "
     "source py311env/bin/activate && pip install google-cloud-storage"),
]


def hint_for(message: str) -> Optional[str]:
    for pattern, hint in HINTS:
        if re.search(pattern, message, re.IGNORECASE):
            return hint
    return None


# ---------------------------------------------------------------------------
# event printing (the "why was it partial" part)
# ---------------------------------------------------------------------------
def print_detail(detail: Any) -> None:
    if not detail:
        print("  error_detail: (empty)")
        return
    for item in detail:
        if isinstance(item, dict):
            where = f"run {item.get('run_id')}" if item.get("run_id") else ""
            host = item.get("host") or "-"
            stage = item.get("stage") or "?"
            msg = str(item.get("message") or "")
            print(f"  [{stage:>6}] {where} host={host}: {msg}")
            hint = hint_for(msg)
            if hint:
                print(f"           hint: {hint}")
        else:
            print(f"  {item}")


def print_event(ev, verbose: bool = True) -> None:
    ids = []
    if ev.baseline_test_run_id is not None:
        ids.append(f"run={ev.baseline_test_run_id}")
    if ev.batch_id is not None:
        ids.append(f"batch={ev.batch_id}")
    flags = "".join([" DRY" if ev.dry_run else "", " FORCED" if ev.forced else ""])
    print(f"\nevent {ev.id}  {ev.completed_at}  {ev.target_kind:<10} "
          f"{' '.join(ids):<18} status={ev.status.upper()}{flags}  "
          f"({ev.files_uploaded} objects, {ev.bytes:,} B, by={ev.triggered_by or '?'})")
    if ev.error_message:
        print(f"  error_message: {ev.error_message}")
    if verbose and ev.status != "success":
        print_detail(ev.error_detail)
    if verbose and is_benign_partial(ev):
        print("  => effectively COMPLETE: every failure above is an 'already "
              "exists' refusal -- the data was already in the bucket.")
    if verbose and ev.object_roots:
        for root in ev.object_roots:
            print(f"  uploaded root: {root}")


def events_query(session, run_id: Optional[int] = None,
                 batch_id: Optional[int] = None, limit: int = 10,
                 kinds: Optional[List[str]] = None) -> List[Any]:
    from orchestrator.models.orm import GcsExportEventORM
    q = session.query(GcsExportEventORM)
    if run_id is not None:
        q = q.filter(GcsExportEventORM.baseline_test_run_id == run_id)
    if batch_id is not None:
        q = q.filter(GcsExportEventORM.batch_id == batch_id)
    if kinds:
        q = q.filter(GcsExportEventORM.target_kind.in_(kinds))
    return q.order_by(GcsExportEventORM.completed_at.desc()).limit(limit).all()


def baseline_exported(session, run_id: int) -> bool:
    """True once the baseline RUN has a successful real (non-dry) export."""
    from orchestrator.models.orm import GcsExportEventORM
    return (session.query(GcsExportEventORM)
            .filter(GcsExportEventORM.baseline_test_run_id == run_id,
                    GcsExportEventORM.status == "success",
                    GcsExportEventORM.dry_run.is_(False))
            .first()) is not None


def is_benign_partial(ev) -> bool:
    """A 'partial' whose only failures are 'already exists' refusals: the
    baseline was in the bucket from an earlier export, so nothing is missing."""
    if ev is None or ev.status != "partial":
        return False
    details = [d for d in (ev.error_detail or []) if isinstance(d, dict)]
    return bool(details) and all(
        d.get("stage") == "refuse" and "already exists" in str(d.get("message") or "")
        for d in details)


# ---------------------------------------------------------------------------
# bucket verification (the "did it actually land" part)
# ---------------------------------------------------------------------------
def bucket_listing(client, bucket_name: str, root: str) -> Dict[str, int]:
    return {b.name: b.size or 0
            for b in client.list_blobs(bucket_name, prefix=root + "/")}


def verify_run_in_bucket(session, client, run_id: int, bucket_name: str,
                         results_dir: Path, prefix: str) -> bool:
    """Recompute the plan locally and diff it against the bucket. True if OK."""
    from orchestrator.services.gcs_export import plan_run
    plan = plan_run(session, run_id, results_dir, prefix)
    for w in plan.warnings:
        print(f"  [plan warn] {w}")
    for e in plan.errors:
        print(f"  [plan ERROR] {e}")
        hint = hint_for(e)
        if hint:
            print(f"       hint: {hint}")
    if not plan.hosts:
        print("  plan yields no hosts on this box -- cannot diff local vs bucket "
              "(run on the box that holds results/, or pass --results-dir).")
        return False

    all_ok = True
    for host, hplan in plan.hosts.items():
        root = hplan["run_root"]
        expected = {remote for _, remote in hplan["files"]}
        present = bucket_listing(client, bucket_name, root)
        missing = sorted(expected - set(present))
        markers = {f"{root}/_run_manifest.json": "manifest",
                   f"{root}/_EXPORT_COMPLETE": "complete-marker"}
        print(f"\n  host {host}  ({root})")
        print(f"    bucket objects : {len(present)}  ({sum(present.values()):,} B)")
        print(f"    expected files : {len(expected)}  missing: {len(missing)}")
        for name in missing[:10]:
            print(f"      MISSING {name}")
        if len(missing) > 10:
            print(f"      ... and {len(missing) - 10} more")
        for marker, label in markers.items():
            ok = marker in present
            print(f"    {label:<15}: {'ok' if ok else 'MISSING'}")
            all_ok = all_ok and ok
        if missing:
            all_ok = False
    return all_ok


# ---------------------------------------------------------------------------
# interactive console
# ---------------------------------------------------------------------------
def _fmt_export(ev: Optional[Dict[str, Any]]) -> str:
    if not ev:
        return "never exported"
    flag = " DRY" if ev.get("dry_run") else ""
    return f"{ev['status']}{flag} @ {ev.get('exported_at') or '?'}"


def _pick(n: int, prompt: str = "choose") -> Any:
    """1..n, 'b' back, 'q' quit."""
    while True:
        raw = input(f"{prompt} [1-{n}, b=back, q=quit]: ").strip().lower()
        if raw == "q":
            raise SystemExit(0)
        if raw in ("b", ""):
            return None
        if raw.isdigit() and 1 <= int(raw) <= n:
            return int(raw)
        print("  ?")


def _yes(prompt: str) -> bool:
    return input(f"{prompt} [y/N]: ").strip().lower() in ("y", "yes")


class Ctx:
    def __init__(self, session, gcp, gcp_config_path, bucket, prefix, results_dir):
        from orchestrator.services import gcs_export
        self.session = session
        self.gx = gcs_export
        self.gcp = gcp
        self.gcp_config_path = gcp_config_path
        self.bucket = bucket
        self.prefix = prefix
        self.results_dir = results_dir
        self._client = None
        self._benign = None

    def benign_suffix(self, run_id: Optional[int] = None,
                      batch_id: Optional[int] = None) -> str:
        """' (benign: already in bucket)' when the LATEST event for this
        run/batch is a partial made only of 'already exists' refusals."""
        if self._benign is None:
            from orchestrator.models.orm import GcsExportEventORM
            runs: Dict[int, bool] = {}
            batches: Dict[int, bool] = {}
            for ev in (self.session.query(GcsExportEventORM)
                       .order_by(GcsExportEventORM.completed_at.desc()).all()):
                if ev.target_kind == "batch":
                    if ev.batch_id is not None and ev.batch_id not in batches:
                        batches[ev.batch_id] = is_benign_partial(ev)
                elif (ev.baseline_test_run_id is not None
                      and ev.baseline_test_run_id not in runs):
                    runs[ev.baseline_test_run_id] = is_benign_partial(ev)
            self._benign = (runs, batches)
        runs, batches = self._benign
        benign = (batches.get(batch_id) if batch_id is not None
                  else runs.get(run_id))
        return " (benign: already in bucket)" if benign else ""

    def invalidate(self) -> None:
        self._benign = None

    def client(self):
        if self._client is None:
            self._client = self.gx.gcs_client(self.gcp, self.gcp_config_path)
        return self._client

    def tree(self) -> List[Dict[str, Any]]:
        return self.gx.build_overview_tree(self.session)


def _do_export_run(ctx: Ctx, run_id: int, kind: str) -> None:
    if not ctx.bucket:
        print("no bucket configured in gcs_export.json -- cannot export.")
        return
    preview = ctx.gx.export_run(
        ctx.session, run_id, kind=kind, gcp=ctx.gcp, bucket=ctx.bucket,
        prefix=ctx.prefix, results_dir=ctx.results_dir,
        gcp_config_path=ctx.gcp_config_path, execute=False, force=False)
    print(f"\nDRY-RUN preview for run {run_id}:")
    for w in preview.get("warnings", []):
        print(f"  [warn] {w}")
    for e in preview.get("errors", []):
        print(f"  [ERROR] {e}")
    for host, h in (preview.get("hosts") or {}).items():
        print(f"  host {host}: {len(h['files'])} files -> {h['run_root']}")
    if not preview.get("planned"):
        print("nothing exportable -- fix the plan errors above first.")
        return
    if not _yes(f"execute upload of run {run_id} now?"):
        print("not executed.")
        return
    force = _yes("force-replace if the baseline already exists in the bucket?")
    res = ctx.gx.export_run(
        ctx.session, run_id, kind=kind, gcp=ctx.gcp, bucket=ctx.bucket,
        prefix=ctx.prefix, results_dir=ctx.results_dir,
        gcp_config_path=ctx.gcp_config_path, execute=True, force=force,
        triggered_by="diagnose_cli")
    ctx.session.commit()
    ctx.invalidate()
    print(f"\nstatus: {res['status'].upper()}  "
          f"({res['files_uploaded']} objects, {res['bytes']:,} B)")
    for he in res.get("host_errors", []):
        print(f"  [ERROR] {he.get('host')}: {he['message']}")
        hint = hint_for(he["message"])
        if hint:
            print(f"       hint: {hint}")


def _do_export_batch(ctx: Ctx, node: Dict[str, Any], parent_run_id: int) -> None:
    if not ctx.bucket:
        print("no bucket configured in gcs_export.json -- cannot export.")
        return
    if not baseline_exported(ctx.session, parent_run_id):
        print(f"\nREFUSED: baseline run {parent_run_id} has no successful export "
              "yet. Export the baseline first (Baselines menu -> export).")
        return
    if not _yes(f"export batch {node['batch_id']} "
                f"(baseline {parent_run_id} + {node['child_count']} children)?"):
        print("not executed.")
        return
    force = _yes("force-replace the baseline if it already exists in the bucket?")
    res = ctx.gx.export_batch(
        ctx.session, node["batch_id"], gcp=ctx.gcp, bucket=ctx.bucket,
        prefix=ctx.prefix, results_dir=ctx.results_dir,
        gcp_config_path=ctx.gcp_config_path, execute=True, force=force,
        triggered_by="diagnose_cli")
    ctx.session.commit()
    ctx.invalidate()
    print(f"\nbatch status: {res['status'].upper()}  "
          f"({res['files_uploaded']} objects, {res['bytes']:,} B)")
    for sub in res.get("sub", []):
        print(f"  run {sub['run_id']}: {sub.get('status', '?')}")
        for he in sub.get("host_errors", []):
            print(f"    [ERROR] {he.get('host')}: {he['message']}")


def _do_listexport(ctx: Ctx, run_id: Optional[int] = None,
                   batch_id: Optional[int] = None) -> None:
    events = events_query(ctx.session, run_id=run_id, batch_id=batch_id, limit=15)
    if not events:
        print("no export events recorded yet.")
        return
    for ev in events:
        print_event(ev)


def _do_validate(ctx: Ctx, run_ids: List[int]) -> None:
    if not ctx.bucket:
        print("no bucket configured in gcs_export.json -- cannot validate.")
        return
    try:
        client = ctx.client()
    except Exception as exc:                                        # noqa: BLE001
        print(f"cannot create GCS client: {type(exc).__name__}: {exc}")
        hint = hint_for(str(exc))
        if hint:
            print(f"hint: {hint}")
        return
    ok = True
    for rid in run_ids:
        print(f"\n--- validating run {rid} against the bucket ---")
        ok = verify_run_in_bucket(ctx.session, client, rid, ctx.bucket,
                                  ctx.results_dir, ctx.prefix) and ok
    print(f"\nVALIDATION: {'OK -- everything accounted for' if ok else 'PROBLEMS FOUND'}")


def _batch_menu(ctx: Ctx, node: Dict[str, Any], parent_run_id: int) -> None:
    while True:
        print(f"\n=== batch {node['batch_id']}: {node.get('name') or '(unnamed)'} "
              f"(parent baseline run {parent_run_id}) ===")
        print(f"  batch export : {_fmt_export(node.get('export'))}"
              f"{ctx.benign_suffix(batch_id=node['batch_id'])}")
        for c in node.get("children", []):
            print(f"  child run {c['run_id']:>4}  {c.get('agent_set_name') or '-':<20} "
                  f"state={c.get('state') or '?':<12} export={_fmt_export(c.get('export'))}"
                  f"{ctx.benign_suffix(run_id=c['run_id'])}")
        print("\n  1) export batch (baseline + all children)")
        print("  2) list exports (this batch)")
        print("  3) validate transfer (baseline + all children vs bucket)")
        sel = _pick(3)
        if sel is None:
            return
        if sel == 1:
            _do_export_batch(ctx, node, parent_run_id)
        elif sel == 2:
            _do_listexport(ctx, batch_id=node["batch_id"])
        elif sel == 3:
            run_ids = [parent_run_id] + [c["run_id"] for c in node.get("children", [])]
            _do_validate(ctx, run_ids)
        node = _refresh_batch(ctx, node["batch_id"]) or node


def _refresh_batch(ctx: Ctx, batch_id: int) -> Optional[Dict[str, Any]]:
    for b in ctx.tree():
        for batch in b.get("batches", []):
            if batch["batch_id"] == batch_id:
                return batch
    return None


def _baseline_menu(ctx: Ctx, run_id: int) -> None:
    while True:
        node = next((b for b in ctx.tree() if b["run_id"] == run_id), None)
        if node is None:
            print(f"baseline run {run_id} no longer found.")
            return
        print(f"\n=== baseline run {node['run_id']}: {node.get('name') or '(unnamed)'} "
              f"[{node.get('template') or '?'}] state={node.get('state') or '?'} ===")
        print(f"  export status: {_fmt_export(node.get('export'))}"
              f"{ctx.benign_suffix(run_id=run_id)}   "
              f"child batches: {node['batch_count']}")
        print("\n  1) export            (this baseline run)")
        print("  2) show child batches")
        print("  3) list exports      (this baseline run)")
        print("  4) validate transfer (this baseline run)")
        sel = _pick(4)
        if sel is None:
            return
        if sel == 1:
            _do_export_run(ctx, run_id, kind="baseline")
        elif sel == 2:
            batches = node.get("batches", [])
            if not batches:
                print("no batches under this baseline.")
                continue
            print()
            for i, batch in enumerate(batches, 1):
                print(f"  {i:>2}) batch {batch['batch_id']:>4}  "
                      f"{batch.get('name') or '(unnamed)':<28} "
                      f"children={batch['child_count']}  "
                      f"export={_fmt_export(batch.get('export'))}"
                      f"{ctx.benign_suffix(batch_id=batch['batch_id'])}")
            bsel = _pick(len(batches))
            if bsel is not None:
                _batch_menu(ctx, batches[bsel - 1], run_id)
        elif sel == 3:
            _do_listexport(ctx, run_id=run_id)
        elif sel == 4:
            _do_validate(ctx, [run_id])


def interactive(ctx: Ctx) -> int:
    while True:
        print("\n===== GCS export console =====")
        print("  1) Baselines")
        print("  2) Batches")
        sel = _pick(2, "choose")
        if sel is None:
            return 0
        tree = ctx.tree()
        if sel == 1:
            if not tree:
                print("no baselines found.")
                continue
            print()
            for i, b in enumerate(tree, 1):
                print(f"  {i:>2}) run {b['run_id']:>4}  {b.get('name') or '(unnamed)':<28} "
                      f"[{b.get('template') or '?':<14}] batches={b['batch_count']}  "
                      f"export={_fmt_export(b.get('export'))}"
                      f"{ctx.benign_suffix(run_id=b['run_id'])}")
            bsel = _pick(len(tree))
            if bsel is not None:
                _baseline_menu(ctx, tree[bsel - 1]["run_id"])
        else:
            flat = [(b, batch) for b in tree for batch in b.get("batches", [])]
            if not flat:
                print("no batches found.")
                continue
            print()
            for i, (b, batch) in enumerate(flat, 1):
                print(f"  {i:>2}) batch {batch['batch_id']:>4}  "
                      f"{batch.get('name') or '(unnamed)':<28} "
                      f"baseline=run {b['run_id']}  children={batch['child_count']}  "
                      f"export={_fmt_export(batch.get('export'))}"
                      f"{ctx.benign_suffix(batch_id=batch['batch_id'])}")
            bsel = _pick(len(flat))
            if bsel is not None:
                parent, batch = flat[bsel - 1]
                _batch_menu(ctx, batch, parent["run_id"])


# ---------------------------------------------------------------------------
# non-interactive path (previous behaviour, kept for scripting)
# ---------------------------------------------------------------------------
def noninteractive(ctx: Ctx, args) -> int:
    events = events_query(ctx.session, args.run, args.batch, args.events)
    if not events:
        scope = (f"run {args.run}" if args.run else
                 f"batch {args.batch}" if args.batch else "any run/batch")
        print(f"\nNo gcs_export_events rows for {scope}. Either no --execute "
              "attempt was made against this DB, or the migration "
              "add_gcs_export_events is not applied here.")
        return 1
    print(f"\n===== {len(events)} most recent event(s) =====")
    for ev in events:
        print_event(ev)
    exit_code = 0 if events[0].status in ("success", "dry_run") else 1

    if args.no_bucket or not ctx.bucket:
        return exit_code
    run_ids: List[int] = []
    if args.run is not None:
        run_ids = [args.run]
    elif args.batch is not None and events[0].covered_run_ids:
        run_ids = list(events[0].covered_run_ids)
    if not run_ids:
        print("\n(pass --run/--batch to also verify bucket contents)")
        return exit_code
    print("\n===== bucket verification (same creds as orchestrator) =====")
    _do_validate(ctx, run_ids)
    return exit_code


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Interactive GCS export console + partial/failed explainer.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", type=int, help="baseline test run id (non-interactive)")
    parser.add_argument("--batch", type=int, help="test batch id (non-interactive)")
    parser.add_argument("--recent", action="store_true",
                        help="just print recent events and exit")
    parser.add_argument("--events", type=int, default=10,
                        help="how many recent events to show (default 10)")
    parser.add_argument("--no-bucket", action="store_true",
                        help="DB only, skip GCS listing")
    parser.add_argument("--config",
                        default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    parser.add_argument("--db-url", default=None)
    parser.add_argument("--results-dir", default=None)
    parser.add_argument("--gcp-config",
                        default=str(REPO / "orchestrator" / "config" / "gcs_export.json"))
    args = parser.parse_args(argv)

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from orchestrator.config.settings import load_config
    from orchestrator.services import gcs_export

    cfg = None
    if args.db_url:
        url = args.db_url
    else:
        cfg = load_config(args.config)
        url = cfg.database.url

    raw_results = args.results_dir or (cfg.results_dir if cfg else "results")
    results_dir = Path(raw_results)
    if not results_dir.is_absolute():
        for base in (REPO / "orchestrator", Path.cwd()):
            if (base / raw_results).is_dir():
                results_dir = base / raw_results
                break

    gcp_config_path = Path(args.gcp_config)
    gcp = gcs_export.load_gcp_config(gcp_config_path)
    bucket = gcp.get("bucket")
    prefix = gcp.get("prefix") or "agentperformancemanagement"

    print(f"# DB          = {url.split('@')[-1] if '@' in url else url}")
    print(f"# results_dir = {results_dir}")
    print(f"# gcp config  = {gcp_config_path} (bucket={bucket or 'NOT SET'})")

    engine = create_engine(url)
    with Session(engine) as session:
        ctx = Ctx(session, gcp, gcp_config_path, bucket, prefix, results_dir)
        wants_cli = (args.run is not None or args.batch is not None
                     or args.recent or not sys.stdin.isatty())
        if wants_cli:
            return noninteractive(ctx, args)
        return interactive(ctx)


if __name__ == "__main__":
    sys.exit(main())
