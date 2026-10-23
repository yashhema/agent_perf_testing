#!/usr/bin/env python3
"""Prune old agent-version datasets in the common GCS storage area.

Retention rule (COMMON_STORAGE_DECISIONS 4): keep the last N versions per
`(lab, template, agent)`, ranked by newest object update time; **baselines are
exempt**; the deletion unit is the whole `<agent>/<version>/` subtree. Ranking
is done from prefix listings only -- no database, no manifest reads.

Why a script and not an Object Lifecycle rule: GCS lifecycle can only express
age, not "keep the last N", and the layout makes this a handful of prefix
listings rather than a full-bucket scan.

Bucket layout it walks (see export_to_gcs.py / the collector):
    <prefix>/<lab>/<template>/baseline/<runid>/...      <- NEVER touched
    <prefix>/<lab>/<template>/<agent>/<version>/<host>/{stats,transactions}/

For each (lab, template, agent) it lists the `<version>` subtrees, dates each by
the most recent object update time under it, keeps the N newest, and deletes the
rest. Dry run by default; `--execute` performs the deletes. Everything dropped
is logged -- no silent truncation.

Usage (run from the repo root)
------------------------------
    python setup/gcs_retention.py                       # dry run, keep=default
    python setup/gcs_retention.py --keep 5
    python setup/gcs_retention.py --keep 5 --execute
    python setup/gcs_retention.py --lab server --template server-steady   # narrow

    # connection / location (same as export_to_gcs.py)
    --gcp-config orchestrator/config/gcs_export.json
    --bucket --prefix --key-file

`retention_keep` in the gcp-config file sets the default N; `--keep` overrides.

Scope note: N is applied per `(lab, template, agent)` prefix, which equals the
intended per-(agent, baseline) scope while a single baseline exists per
template+agent (the normal case). Distinguishing two baselines that share one
template+agent would require manifest reads and is out of scope by decision
(COMMON_STORAGE_DECISIONS 4).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[1]

DEFAULT_KEEP = 5
BASELINE_DIR = "baseline"


# ---------------------------------------------------------------------------
# pure ranking logic (no GCS) -- unit-testable offline
# ---------------------------------------------------------------------------
def _version_of(rel_parts: List[str]) -> Optional[Tuple[str, str, str, str]]:
    """Map an object's path parts (relative to <prefix>/) to its version key.

    Returns (lab, template, agent, version) for an agent-version object, or
    None for anything that is not one (baselines, markers above the version,
    malformed paths). Layout: <lab>/<template>/<agent>/<version>/<host>/...
    (server exports since schema 1.1 add an agent-set level below the version:
    <agent>/<version>/<agent set>/<host>/ -- only the first four parts are
    used, so a dropped version removes every agent set under it).
    """
    if len(rel_parts) < 5:
        return None
    lab, template, agent, version = rel_parts[0], rel_parts[1], rel_parts[2], rel_parts[3]
    if agent == BASELINE_DIR:          # baselines are exempt -- never a version
        return None
    return (lab, template, agent, version)


def plan_retention(objects: List[Tuple[str, Any]], prefix: str, keep: int
                   ) -> Dict[str, Any]:
    """Decide which `<agent>/<version>` subtrees to keep vs delete.

    objects : list of (object_name, updated) for every blob under <prefix>/.
              `updated` is any sortable value (datetime or ISO string); the
              newest object under a version dates that version.
    prefix  : the bucket prefix the names are under (stripped before parsing).
    keep    : how many newest versions to retain per (lab, template, agent).

    Returns {"groups": [...], "delete_prefixes": [...], "kept": int,
             "deleted": int}. delete_prefixes are `<prefix>/<lab>/<template>/
             <agent>/<version>/` strings -- delete every blob under each.
    """
    pfx = prefix.strip("/")
    # (lab, template, agent) -> {version -> newest updated}
    groups: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for name, updated in objects:
        rel = name[len(pfx):].strip("/") if name.startswith(pfx) else name.strip("/")
        parts = rel.split("/")
        key = _version_of(parts)
        if key is None:
            continue
        lab, template, agent, version = key
        gkey = (lab, template, agent)
        vmap = groups.setdefault(gkey, {})
        if version not in vmap or updated > vmap[version]:
            vmap[version] = updated

    out_groups: List[Dict[str, Any]] = []
    delete_prefixes: List[str] = []
    kept = deleted = 0
    for (lab, template, agent), vmap in sorted(groups.items()):
        # newest first
        ranked = sorted(vmap.items(), key=lambda kv: kv[1], reverse=True)
        keep_versions = ranked[:keep]
        drop_versions = ranked[keep:]
        kept += len(keep_versions)
        deleted += len(drop_versions)
        for version, _ in drop_versions:
            delete_prefixes.append(f"{pfx}/{lab}/{template}/{agent}/{version}/")
        out_groups.append({
            "lab": lab, "template": template, "agent": agent,
            "keep": [{"version": v, "updated": str(u)} for v, u in keep_versions],
            "delete": [{"version": v, "updated": str(u)} for v, u in drop_versions],
        })
    return {"groups": out_groups, "delete_prefixes": delete_prefixes,
            "kept": kept, "deleted": deleted}


# ---------------------------------------------------------------------------
# GCS layer
# ---------------------------------------------------------------------------
def load_gcp(args) -> Tuple[Dict[str, Any], Path]:
    gcp_config_path = Path(args.gcp_config)
    gcp: Dict[str, Any] = {}
    if gcp_config_path.exists():
        gcp = json.loads(gcp_config_path.read_text(encoding="utf-8"))
    if args.key_file:
        gcp["key_file"] = args.key_file
    return gcp, gcp_config_path


def gcs_client(gcp: Dict[str, Any], gcp_config_path: Path):
    try:
        from google.cloud import storage                     # type: ignore
        from google.oauth2 import service_account            # type: ignore
    except ImportError:
        raise SystemExit("google-cloud-storage is not installed.\n"
                         "  pip install --user google-cloud-storage")
    key_file = gcp.get("key_file")
    if key_file:
        key_path = Path(key_file)
        if not key_path.is_absolute():
            key_path = gcp_config_path.parent / key_path
        if not key_path.exists():
            raise SystemExit(f"key_file not found: {key_path}")
        creds = service_account.Credentials.from_service_account_file(str(key_path))
        return storage.Client(project=gcp.get("project_id"), credentials=creds)
    return storage.Client(project=gcp.get("project_id"))     # ADC


def list_objects(client, bucket_name: str, prefix: str) -> List[Tuple[str, Any]]:
    """Every blob under prefix, as (name, updated)."""
    return [(b.name, b.updated) for b in client.list_blobs(bucket_name, prefix=prefix)]


# ---------------------------------------------------------------------------
def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Prune old agent-version datasets (keep last N per agent; "
                    "baselines exempt). Dry run by default.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--gcp-config",
                        default=str(REPO / "orchestrator" / "config" / "gcs_export.json"))
    parser.add_argument("--bucket", help="override gcp-config bucket")
    parser.add_argument("--prefix", help="override gcp-config prefix")
    parser.add_argument("--key-file", help="override gcp-config key_file")
    parser.add_argument("--keep", type=int, default=None,
                        help=f"versions to retain per agent (default: config "
                             f"retention_keep or {DEFAULT_KEEP})")
    parser.add_argument("--lab", help="narrow to one lab (server|euc)")
    parser.add_argument("--template", help="narrow to one template")
    parser.add_argument("--execute", action="store_true",
                        help="actually delete (default: dry run)")
    args = parser.parse_args(argv)

    gcp, gcp_config_path = load_gcp(args)
    bucket_name = args.bucket or gcp.get("bucket")
    if not bucket_name:
        raise SystemExit(f"no bucket configured -- set it in {gcp_config_path} "
                         f"or pass --bucket")
    base_prefix = (args.prefix or gcp.get("prefix") or "agentperformancemanagement").strip("/")
    keep = args.keep if args.keep is not None else int(gcp.get("retention_keep", DEFAULT_KEEP))
    if keep < 1:
        raise SystemExit("--keep must be >= 1 (0 would delete every version)")

    # Narrow the listing prefix when a lab/template is given (fewer objects).
    walk_prefix = base_prefix
    if args.lab:
        walk_prefix = f"{walk_prefix}/{args.lab}"
        if args.template:
            walk_prefix = f"{walk_prefix}/{args.template}"
    walk_prefix += "/"

    print(f"# bucket = gs://{bucket_name}")
    print(f"# prefix = {walk_prefix}")
    print(f"# keep   = {keep} newest versions per (lab, template, agent); "
          f"baselines exempt\n")

    client = gcs_client(gcp, gcp_config_path)
    objects = list_objects(client, bucket_name, walk_prefix)
    plan = plan_retention(objects, base_prefix, keep)

    if not plan["groups"]:
        print("nothing found under this prefix.")
        return 0

    for g in plan["groups"]:
        tag = f"{g['lab']}/{g['template']}/{g['agent']}"
        print(f"{tag}  (keep {len(g['keep'])}, delete {len(g['delete'])})")
        for v in g["keep"]:
            print(f"    keep    {v['version']:<20} {v['updated']}")
        for v in g["delete"]:
            print(f"    DELETE  {v['version']:<20} {v['updated']}")

    print(f"\nversions kept: {plan['kept']}   to delete: {plan['deleted']}")
    if not plan["delete_prefixes"]:
        print("nothing to prune.")
        return 0
    if not args.execute:
        print("\nDRY RUN -- nothing deleted.  Re-run with --execute.")
        return 0

    bucket = client.bucket(bucket_name)
    removed = 0
    for dp in plan["delete_prefixes"]:
        blobs = list(client.list_blobs(bucket_name, prefix=dp))
        for blob in blobs:
            bucket.blob(blob.name).delete()
            removed += 1
        print(f"  deleted {len(blobs):>4} objects under {dp}")
    print(f"\ndone. {removed} objects removed across "
          f"{len(plan['delete_prefixes'])} version subtrees.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
