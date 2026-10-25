"""GCP Data API -- browse, chart and export datasets stored in the GCS bucket.

Backs the /gcp-data page. Reads the bucket (services/gcs_catalog), computes
with the results page's own maths (services/gcs_report), and reports which
completed runs are NOT in GCP (gcs_export.coverage_rows, cross-checked
against the bucket listing).
"""
from __future__ import annotations

import io
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from orchestrator.api.export import _GCP_CONFIG_PATH, _gcp_and_bucket
from orchestrator.models.database import get_session
from orchestrator.services import gcs_catalog, gcs_export, gcs_report
from orchestrator.services.auth import get_current_user

router = APIRouter(
    prefix="/api/gcs-data",
    tags=["gcs-data"],
    dependencies=[Depends(get_current_user)],
)


def _cfg() -> Dict[str, Any]:
    cfg = _gcp_and_bucket()
    if not cfg["bucket"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"No GCS bucket configured. Set 'bucket' in "
                                   f"{_GCP_CONFIG_PATH.name}.")
    return cfg


def _client(cfg):
    try:
        return gcs_export.gcs_client(cfg["gcp"], _GCP_CONFIG_PATH)
    except Exception as exc:                                         # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"cannot create GCS client: {type(exc).__name__}: {exc}")


def _catalog(cfg, refresh: bool = False) -> Dict[str, Any]:
    try:
        return gcs_catalog.get_catalog(lambda: _client(cfg), cfg["bucket"],
                                       cfg["prefix"], refresh=refresh)
    except HTTPException:
        raise
    except Exception as exc:                                         # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"cannot list bucket: {type(exc).__name__}: {exc}")


def _dataset(cat: Dict[str, Any], root: str) -> Dict[str, Any]:
    ds = gcs_catalog.find_dataset(cat, root)
    if ds is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"dataset not in bucket (refresh?): {root}")
    return ds


def _enriched(session, cat: Dict[str, Any]) -> Dict[str, Any]:
    """Shallow copy of the cached catalog with DB facts overlaid (agent set,
    current verdict) -- never mutates the shared cache."""
    rows = [dict(d) for d in cat["datasets"]]
    gcs_report.enrich(session, rows)
    return {**cat, "datasets": rows}


def _public(ds: Dict[str, Any]) -> Dict[str, Any]:
    """Dataset row for the list (file lists summarised, not shipped)."""
    out = {k: v for k, v in ds.items() if k not in ("stats_files", "jtl_files")}
    out["stats_count"] = len(ds["stats_files"])
    out["jtl_count"] = len(ds["jtl_files"])
    out["label"] = gcs_report.ds_label(ds)
    return out


@router.get("/catalog")
def catalog(refresh: bool = False, session: Session = Depends(get_session)):
    """Every dataset in the bucket (host level), with search facets."""
    cfg = _cfg()
    cat = _enriched(session, _catalog(cfg, refresh))
    rows = cat["datasets"]
    return {"bucket": cfg["bucket"], "prefix": cfg["prefix"],
            "built_at": cat["built_at"], "object_count": cat["object_count"],
            "errors": cat["errors"], "datasets": [_public(d) for d in rows]}


@router.get("/coverage")
def coverage(session: Session = Depends(get_session)):
    """Completed runs and whether they are in GCP. `in_gcp` = a successful
    export is recorded; `in_bucket` = the bucket listing really holds a
    dataset for that run id (None when the bucket cannot be read). A run with
    in_gcp but not in_bucket was overwritten or deleted after export."""
    rows = gcs_export.coverage_rows(session)
    in_bucket: Optional[set] = None
    bucket_error = None
    try:
        cfg = _gcp_and_bucket()
        if cfg["bucket"]:
            cat = _catalog(cfg)
            in_bucket = {d["run_id"] for d in cat["datasets"]
                         if d.get("source") == "server" and d.get("complete")}
        else:
            bucket_error = "no bucket configured"
    except HTTPException as exc:
        bucket_error = str(exc.detail)
    for r in rows:
        r["in_bucket"] = (r["run_id"] in in_bucket) if in_bucket is not None else None
    return {"runs": rows, "bucket_error": bucket_error}


@router.get("/dataset")
def dataset(root: str, session: Session = Depends(get_session)):
    """One dataset: files, load profiles (named), agents + their patterns."""
    cfg = _cfg()
    cat = _catalog(cfg)
    ds = dict(_dataset(cat, root))
    gcs_report.enrich(session, [ds])
    lpn = gcs_report.lp_names(session, ds["load_profiles"])
    out = _public(ds)
    out["stats_files"] = ds["stats_files"]
    out["jtl_files"] = ds["jtl_files"]
    out["load_profile_names"] = {str(k): v for k, v in lpn.items()}
    out["agents"] = gcs_report.agents_for(session, ds)
    return out


class FollowRequest(BaseModel):
    followed: bool


@router.put("/baselines/{run_id}/follow")
def set_followed(run_id: int, body: FollowRequest,
                 session: Session = Depends(get_session)):
    """Mark a baseline as followed (shown by default) or not (old baseline,
    hidden unless "All baselines"). Shared for every user of the page."""
    from orchestrator.models.enums import BaselineTestType
    from orchestrator.models.orm import BaselineTestRunORM
    run = session.get(BaselineTestRunORM, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"run {run_id} not found")
    if run.test_type != BaselineTestType.new_baseline:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"run {run_id} is not a baseline")
    run.gcp_followed = body.followed
    session.commit()
    return {"run_id": run_id, "followed": run.gcp_followed}


@router.get("/processes")
def processes(root: str, lp: Optional[int] = None, cycle: Optional[int] = None):
    """Process names seen in one stats file, ranked by CPU (process picker)."""
    cfg = _cfg()
    cat = _catalog(cfg)
    ds = _dataset(cat, root)
    f = gcs_catalog.pick_file(ds["stats_files"], lp, cycle)
    if f is None:
        return {"processes": []}
    stats = gcs_catalog.load_json(gcs_catalog.fetch(_client(cfg), cfg["bucket"], f, cfg["gcp"]))
    return {"processes": gcs_catalog.process_names(stats or {}), "file": f["name"]}


@router.get("/series")
def series(roots: List[str] = Query(...), lp: Optional[int] = None,
           cycle: Optional[int] = None, metric: str = "cpu_percent",
           kind: str = "system",
           agent: Optional[str] = None, process: Optional[str] = None,
           include_baseline: bool = True,
           max_points: int = Query(1500, ge=10, le=10000),
           session: Session = Depends(get_session)):
    """One chart worth of series across the selected datasets (+ baselines)."""
    cfg = _cfg()
    cat = _enriched(session, _catalog(cfg))
    if kind not in ("system", "agent", "process"):
        raise HTTPException(status_code=400, detail="kind must be system|agent|process")
    if kind == "process" and not process:
        raise HTTPException(status_code=400, detail="kind=process requires process")
    try:
        return gcs_report.series(session, _client(cfg), cfg["bucket"], cfg["gcp"], cat,
                                 roots, lp=lp, cycle=cycle, metric=metric, kind=kind,
                                 agent=agent, process=process,
                                 include_baseline=include_baseline, max_points=max_points)
    except HTTPException:
        raise
    except Exception as exc:                                         # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"{type(exc).__name__}: {exc}")


@router.get("/transactions")
def transactions(root: str, lp: Optional[int] = None):
    """Per-operation latency (pooled cycles) for one dataset + LP vs its baseline."""
    cfg = _cfg()
    cat = _catalog(cfg)
    ds = _dataset(cat, root)
    try:
        return gcs_report.transactions(_client(cfg), cfg["bucket"], cfg["gcp"], cat, ds, lp)
    except Exception as exc:                                         # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"{type(exc).__name__}: {exc}")


@router.get("/export.xlsx")
def export_xlsx(roots: List[str] = Query(...), session: Session = Depends(get_session)):
    """Excel built from the bucket copies of the selected datasets."""
    cfg = _cfg()
    cat = _catalog(cfg)
    for r in roots:
        _dataset(cat, r)
    enriched = _enriched(session, cat)
    try:
        data = gcs_report.build_xlsx(session, _client(cfg), cfg["bucket"], cfg["gcp"],
                                     enriched, roots)
    except Exception as exc:                                         # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"{type(exc).__name__}: {exc}")
    first = gcs_catalog.find_dataset(cat, roots[0])
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", gcs_report.ds_name(first) if first else "gcp")
    fname = f"gcp-data-{stem}{'-and-more' if len(roots) > 1 else ''}.xlsx"
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
