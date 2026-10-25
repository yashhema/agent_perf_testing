"""Read side of the common GCS storage area -- backs the GCP Data page.

The bucket is the source of truth here, NOT the local results/ tree: a dataset
is a host-level root that holds `_run_manifest.json`, written by both the
server exporter (services/gcs_export.py) and the EUC laptop collector
(standalone_collector/collect_stats.py). Layout:

    <prefix>/<lab>/<template>/baseline/<base id>/<host>/{stats,transactions}/...
    <prefix>/<lab>/<template>/<agent>/<version>/<agent set>/<host>/...   (server, schema 1.1+)
    <prefix>/<lab>/<template>/<agent>/<version>/<host>/...               (EUC; server before 1.1)

Because the stats.json / JTL files are byte-identical to the ones the results
page reads, the numbers are computed with the SAME helpers
(api/timeseries series functions, services/transaction_stats) -- a chart here
and on the results page cannot disagree.

Downloads go to a size-capped disk cache keyed by object generation, so a
re-export (new generation) is picked up and old copies age out.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CATALOG_TTL_SEC = 300
DEFAULT_CACHE_MB = 2048
_LP_CYCLE = re.compile(r"lp(\d+)_cycle(\d+)", re.IGNORECASE)
_MARKERS = ("_EXPORT_COMPLETE", "_UPLOAD_COMPLETE")

_lock = threading.Lock()
_catalog: Dict[Tuple[str, str], Dict[str, Any]] = {}
_manifest_cache: Dict[Tuple[str, Any], Dict[str, Any]] = {}
_json_cache: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_JSON_CACHE_MAX = 12


# ---------------------------------------------------------------------------
# catalog (bucket listing + manifests)
# ---------------------------------------------------------------------------
def _split_root(root: str, prefix: str) -> Dict[str, Optional[str]]:
    """Identity from the object path alone (used when a manifest is missing
    or unreadable, and to cross-check the manifest)."""
    rel = root[len(prefix.strip("/")) + 1:] if root.startswith(prefix.strip("/") + "/") else root
    parts = rel.split("/")
    out: Dict[str, Optional[str]] = {"lab": None, "template": None, "kind": None,
                                     "baseline_id": None, "agent": None,
                                     "version": None, "agent_set": None, "host": None}
    if len(parts) >= 5:
        out["lab"], out["template"] = parts[0], parts[1]
        out["host"] = parts[-1]
        if parts[2] == "baseline":
            out["kind"], out["baseline_id"] = "baseline", parts[3]
        else:
            out["kind"], out["agent"], out["version"] = "agent", parts[2], parts[3]
            if len(parts) >= 6 and parts[4] != "_no_set":   # <agent>/<version>/<set>/<host>
                out["agent_set"] = parts[4]
            out["has_set_dir"] = len(parts) >= 6
    return out


def _normalize(root: str, prefix: str, manifest: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """One dataset dict from a server or EUC manifest (+ path fallback)."""
    ident = _split_root(root, prefix)
    m = manifest or {}
    ds: Dict[str, Any] = {
        "root": root, "lab": ident["lab"], "template": ident["template"],
        "kind": ident["kind"], "host": ident["host"],
        "agent": ident["agent"], "version": ident["version"],
        "agent_set": ident["agent_set"],
        "baseline_id": ident["baseline_id"], "manifest_ok": manifest is not None,
        "run_id": None, "run_name": None, "verdict": None, "state": None,
        "test_type": None, "server_id": None, "main_agent_id": None,
        "cycle_count": None, "completed_at": None, "source": None,
        "process_patterns": [],
    }
    if "run" in m:                                   # server exporter manifest
        run = m.get("run") or {}
        agent = m.get("main_agent") or {}
        server = m.get("server") or {}
        ds.update({
            "source": "server", "run_id": run.get("id"), "run_name": run.get("name"),
            "verdict": run.get("verdict"), "state": run.get("state"),
            "test_type": run.get("test_type"), "cycle_count": run.get("cycle_count"),
            "completed_at": run.get("completed_at"),
            "server_id": server.get("id"), "host_name": server.get("hostname"),
            "main_agent_id": agent.get("id"),
        })
        if isinstance(m.get("agent_set"), dict) and m["agent_set"].get("name"):
            ds["agent_set"] = m["agent_set"]["name"]
        if ds["kind"] == "agent":
            ds["agent"] = agent.get("name") or ds["agent"]
            ds["version"] = agent.get("version") or ds["version"]
            ds["baseline_id"] = str(run.get("parent_run_id")) if run.get("parent_run_id") else None
    elif m:                                          # EUC standalone collector manifest
        ds.update({
            "source": "euc", "run_id": m.get("run_id"), "run_name": m.get("test_case"),
            "completed_at": m.get("ended_at") or m.get("started_at"),
            "cycle_count": 1, "euc_cycle": m.get("cycle"),
            "process_patterns": list(m.get("processes") or []),
        })
        if ds["kind"] == "agent":
            ds["agent"] = m.get("main_agent_name") or ds["agent"]
            ds["version"] = m.get("main_agent_version") or ds["version"]
            ds["baseline_id"] = str(m.get("base_id")) if m.get("base_id") else None
    # Server agent data written before schema 1.1 has no <agent set> level
    # and may have been overwritten by another set -- re-export to move it.
    ds["layout"] = ("old" if ds["source"] == "server" and ds["kind"] == "agent"
                    and not ident.get("has_set_dir") else "current")
    if ds["lab"] and ds["template"] and ds["baseline_id"] and ds["host"]:
        ds["baseline_root"] = (f"{prefix.strip('/')}/{ds['lab']}/{ds['template']}/"
                               f"baseline/{ds['baseline_id']}/{ds['host']}")
    else:
        ds["baseline_root"] = None
    return ds


def _file_entry(blob, ds: Dict[str, Any]) -> Dict[str, Any]:
    name = blob.name.rsplit("/", 1)[-1]
    mt = _LP_CYCLE.search(name)
    lp = int(mt.group(1)) if mt else None
    cycle = int(mt.group(2)) if mt else (ds.get("euc_cycle") or 1)
    return {"name": name, "object": blob.name, "lp": lp, "cycle": cycle,
            "size": blob.size or 0, "generation": getattr(blob, "generation", None),
            "updated": _iso(getattr(blob, "updated", None))}


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt is not None and hasattr(dt, "isoformat") else None


def build_catalog(client, bucket: str, prefix: str) -> Dict[str, Any]:
    """List the bucket once, read every dataset manifest (parallel, cached by
    generation), return {"datasets": [...], "errors": [...], "built_at": ...}."""
    pfx = prefix.strip("/") + "/"
    blobs = list(client.list_blobs(bucket, prefix=pfx))
    roots: Dict[str, Dict[str, Any]] = {}

    def root_of(name: str) -> Optional[str]:
        for leaf in ("/stats/", "/transactions/"):
            if leaf in name:
                return name.split(leaf, 1)[0]
        base = name.rsplit("/", 1)
        if len(base) == 2 and (base[1] == "_run_manifest.json" or base[1] in _MARKERS):
            return base[0]
        return None

    for b in blobs:
        r = root_of(b.name)
        if r is None:
            continue
        node = roots.setdefault(r, {"manifest": None, "marker": None,
                                    "stats": [], "jtl": [], "other": []})
        leaf = b.name.rsplit("/", 1)[-1]
        if leaf == "_run_manifest.json":
            node["manifest"] = b
        elif leaf in _MARKERS:
            node["marker"] = b
        elif "/stats/" in b.name:
            node["stats"].append(b)
        elif "/transactions/" in b.name:
            node["jtl"].append(b)

    errors: List[str] = []

    def load_manifest(r: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        mb = roots[r]["manifest"]
        if mb is None:
            return r, None
        key = (mb.name, getattr(mb, "generation", None))
        with _lock:
            hit = _manifest_cache.get(key)
        if hit is not None:
            return r, hit
        try:
            data = json.loads(client.bucket(bucket).blob(mb.name).download_as_bytes())
        except Exception as exc:                                     # noqa: BLE001
            errors.append(f"{mb.name}: {type(exc).__name__}: {exc}")
            return r, None
        with _lock:
            _manifest_cache[key] = data
        return r, data

    with ThreadPoolExecutor(max_workers=8) as pool:
        manifests = dict(pool.map(load_manifest, list(roots)))

    datasets: List[Dict[str, Any]] = []
    for r, node in roots.items():
        ds = _normalize(r, prefix, manifests.get(r))
        ds["stats_files"] = sorted((_file_entry(b, ds) for b in node["stats"]),
                                   key=lambda f: (f["lp"] or 0, f["cycle"] or 0, f["name"]))
        ds["jtl_files"] = sorted((_file_entry(b, ds) for b in node["jtl"]),
                                 key=lambda f: (f["lp"] or 0, f["cycle"] or 0, f["name"]))
        ds["complete"] = node["marker"] is not None and node["manifest"] is not None
        ds["exported_at"] = _iso(getattr(node["marker"], "updated", None)) if node["marker"] else None
        ds["bytes"] = sum((b.size or 0) for b in node["stats"] + node["jtl"])
        ds["load_profiles"] = sorted({f["lp"] for f in ds["stats_files"] + ds["jtl_files"]
                                      if f["lp"] is not None})
        datasets.append(ds)

    # baseline names for agent rows (search "by baseline")
    base_names = {d["root"].rsplit("/", 1)[0]: d.get("run_name")
                  for d in datasets if d["kind"] == "baseline"}
    for d in datasets:
        if d["baseline_root"]:
            d["baseline_name"] = base_names.get(d["baseline_root"].rsplit("/", 1)[0])
            d["baseline_available"] = any(x["root"] == d["baseline_root"] for x in datasets)
        else:
            d["baseline_name"], d["baseline_available"] = None, False
    datasets.sort(key=lambda d: (d["lab"] or "", d["template"] or "",
                                 d["kind"] != "baseline", d["agent"] or "",
                                 d["version"] or "", d["host"] or ""))
    return {"datasets": datasets, "errors": errors,
            "built_at": time.time(), "object_count": len(blobs)}


def get_catalog(client_factory, bucket: str, prefix: str,
                refresh: bool = False) -> Dict[str, Any]:
    """Cached catalog (CATALOG_TTL_SEC). client_factory is only called on a miss."""
    key = (bucket, prefix)
    with _lock:
        hit = _catalog.get(key)
    if hit and not refresh and time.time() - hit["built_at"] < CATALOG_TTL_SEC:
        return hit
    cat = build_catalog(client_factory(), bucket, prefix)
    with _lock:
        _catalog[key] = cat
    return cat


def invalidate() -> None:
    """Drop the cached listing so the next read sees the bucket as it is now
    (called when an export finishes -- otherwise new data stays hidden for up
    to CATALOG_TTL_SEC)."""
    with _lock:
        _catalog.clear()


def find_dataset(catalog: Dict[str, Any], root: str) -> Optional[Dict[str, Any]]:
    return next((d for d in catalog["datasets"] if d["root"] == root), None)


# ---------------------------------------------------------------------------
# download cache
# ---------------------------------------------------------------------------
def cache_dir(gcp: Dict[str, Any]) -> Path:
    d = gcp.get("report_cache_dir") or os.path.join(tempfile.gettempdir(),
                                                    "orch_gcs_report_cache")
    p = Path(d)
    p.mkdir(parents=True, exist_ok=True)
    return p


def fetch(client, bucket: str, entry: Dict[str, Any], gcp: Dict[str, Any]) -> Path:
    """Local path of an object, downloading on a cache miss. Keyed by
    (object, generation) so a re-uploaded object is fetched fresh."""
    cdir = cache_dir(gcp)
    key = hashlib.sha1(f"{bucket}/{entry['object']}#{entry.get('generation')}"
                       .encode("utf-8")).hexdigest()
    suffix = Path(entry["name"]).suffix
    path = cdir / key[:2] / f"{key}{suffix}"
    if path.exists():
        os.utime(path, None)              # LRU touch
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    client.bucket(bucket).blob(entry["object"]).download_to_filename(str(tmp))
    os.replace(tmp, path)
    _prune(cdir, int(gcp.get("report_cache_max_mb") or DEFAULT_CACHE_MB) * 1024 * 1024)
    return path


def _prune(cdir: Path, max_bytes: int) -> None:
    files = [p for p in cdir.rglob("*") if p.is_file() and not p.name.endswith(".part")]
    total = sum(p.stat().st_size for p in files)
    if total <= max_bytes:
        return
    for p in sorted(files, key=lambda p: p.stat().st_mtime):
        if total <= max_bytes:
            break
        try:
            total -= p.stat().st_size
            p.unlink()
        except OSError:
            pass


def load_json(path: Path) -> Optional[Dict[str, Any]]:
    """Parsed stats.json with a small in-memory LRU (files are 0.1-10 MB)."""
    k = str(path)
    with _lock:
        if k in _json_cache:
            _json_cache.move_to_end(k)
            return _json_cache[k]
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    with _lock:
        _json_cache[k] = data
        while len(_json_cache) > _JSON_CACHE_MAX:
            _json_cache.popitem(last=False)
    return data


# ---------------------------------------------------------------------------
# baseline pairing
# ---------------------------------------------------------------------------
def pick_file(files: List[Dict[str, Any]], lp: Optional[int],
              cycle: Optional[int]) -> Optional[Dict[str, Any]]:
    """Exact (lp, cycle) if present, else the lowest cycle of that lp -- the
    same fallback services/base_stats uses (base data is often captured once)."""
    same_lp = [f for f in files if f["lp"] == lp]
    if not same_lp:
        return None
    exact = next((f for f in same_lp if f["cycle"] == cycle), None)
    return exact or min(same_lp, key=lambda f: f["cycle"] or 0)


# ---------------------------------------------------------------------------
# numbers
# ---------------------------------------------------------------------------
def summarize(values: List[Any]) -> Dict[str, Optional[float]]:
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return {"avg": None, "p95": None, "max": None, "n": 0}
    k = max(0, min(len(vals) - 1, math.ceil(0.95 * len(vals)) - 1))   # nearest rank
    return {"avg": round(sum(vals) / len(vals), 3), "p95": round(vals[k], 3),
            "max": round(vals[-1], 3), "n": len(vals)}


def delta_pct(base: Optional[float], test: Optional[float]) -> Optional[float]:
    if base is None or test is None or not base:
        return None
    return round((test - base) / base * 100.0, 2)


def process_names(stats: Dict[str, Any], top: int = 40) -> List[Dict[str, Any]]:
    """Processes seen in a stats file, ranked by summed CPU (for the picker)."""
    agg: Dict[str, float] = {}
    for s in stats.get("samples") or []:
        for ps in s.get("process_stats") or []:
            n = ps.get("name") or ""
            agg[n] = agg.get(n, 0.0) + float(ps.get("cpu_percent") or 0.0)
    ranked = sorted(agg.items(), key=lambda kv: kv[1], reverse=True)[:top]
    return [{"name": n, "cpu_sum": round(v, 1)} for n, v in ranked]
