"""EUC Lab FastAPI router. Mount under /euc."""

from __future__ import annotations

import json
from pathlib import Path
from typing import List

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from orchestrator.models.database import get_session

from .config import upload_dir
from .models import EucCycleORM, EucUploadORM
from .storage import (
    delete_upload_folder,
    existing_upload_info,
    save_and_parse_cycle,
    upload_exists,
    write_summary,
)

router = APIRouter(prefix="/euc", tags=["euc"])

_EUC_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
_BASE_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=[str(_EUC_TEMPLATE_DIR), str(_BASE_TEMPLATE_DIR)])


# --- Page 1: metadata ---

@router.get("/upload", response_class=HTMLResponse)
async def upload_page1(request: Request):
    return templates.TemplateResponse("upload_page1.html", {"request": request})


@router.post("/upload/files", response_class=HTMLResponse)
async def upload_page2(
    request: Request,
    test_case_id: str = Form(...),
    agent_name: str = Form(...),
    agent_version: str = Form(...),
    host_name: str = Form(...),
    cycle_count: int = Form(...),
):
    if cycle_count < 1 or cycle_count > 50:
        raise HTTPException(400, "cycle_count must be between 1 and 50")
    ctx = {
        "request": request,
        "test_case_id": test_case_id,
        "agent_name": agent_name,
        "agent_version": agent_version,
        "host_name": host_name,
        "cycle_count": cycle_count,
        "cycle_range": list(range(1, cycle_count + 1)),
    }
    return templates.TemplateResponse("upload_page2.html", ctx)


# --- Submit ---

@router.post("/upload/submit", response_class=HTMLResponse)
async def upload_submit(
    request: Request,
    test_case_id: str = Form(...),
    agent_name: str = Form(...),
    agent_version: str = Form(...),
    host_name: str = Form(...),
    cycle_count: int = Form(...),
    overwrite: str = Form("no"),
    procyon_files: List[UploadFile] = File(...),
    perfmon_files: List[UploadFile] = File(...),
    session: Session = Depends(get_session),
):
    if len(procyon_files) != cycle_count or len(perfmon_files) != cycle_count:
        raise HTTPException(400, f"Expected {cycle_count} procyon and {cycle_count} perfmon files")

    if upload_exists(test_case_id, agent_name, agent_version) and overwrite != "yes":
        info = existing_upload_info(test_case_id, agent_name, agent_version) or {}
        ctx = {
            "request": request,
            "existing": info,
            "test_case_id": test_case_id,
            "agent_name": agent_name,
            "agent_version": agent_version,
            "host_name": host_name,
            "cycle_count": cycle_count,
        }
        # Re-read file bytes so the confirm page can resubmit
        procyon_bytes = [await f.read() for f in procyon_files]
        perfmon_bytes = [await f.read() for f in perfmon_files]
        # Store in app-state cache keyed by triple — keep it simple: write to a temp staging dir.
        from .config import EUC_DATA_ROOT
        stage = EUC_DATA_ROOT / "_staging" / f"{test_case_id}__{agent_name}__{agent_version}"
        if stage.exists():
            import shutil; shutil.rmtree(stage)
        stage.mkdir(parents=True, exist_ok=True)
        for i, (pb, pn) in enumerate(zip(procyon_bytes, procyon_files), start=1):
            (stage / f"procyon_{i}.csv").write_bytes(pb)
            (stage / f"procyon_{i}.name").write_text(pn.filename or f"procyon_{i}.csv", encoding="utf-8")
        for i, (pb, pn) in enumerate(zip(perfmon_bytes, perfmon_files), start=1):
            (stage / f"perfmon_{i}.csv").write_bytes(pb)
            (stage / f"perfmon_{i}.name").write_text(pn.filename or f"perfmon_{i}.csv", encoding="utf-8")
        ctx["staged"] = True
        return templates.TemplateResponse("confirm_overwrite.html", ctx)

    # Either overwrite confirmed, or no existing data — proceed.
    if overwrite == "yes" and upload_exists(test_case_id, agent_name, agent_version):
        # Clean DB row first to satisfy unique constraint
        existing_row = (
            session.query(EucUploadORM)
            .filter_by(test_case_id=test_case_id, agent_name=agent_name, agent_version=agent_version)
            .first()
        )
        if existing_row:
            session.delete(existing_row)
            session.commit()
        delete_upload_folder(test_case_id, agent_name, agent_version)

    parsed_cycles = []
    for i in range(cycle_count):
        pc = await procyon_files[i].read()
        sm = await perfmon_files[i].read()
        parsed = save_and_parse_cycle(
            test_case_id, agent_name, agent_version,
            cycle_number=i + 1,
            procyon_bytes=pc, procyon_filename=procyon_files[i].filename or "",
            perfmon_bytes=sm, perfmon_filename=perfmon_files[i].filename or "",
        )
        parsed_cycles.append(parsed)

    summary = write_summary(test_case_id, agent_name, agent_version, host_name, cycle_count, parsed_cycles)

    folder = upload_dir(test_case_id, agent_name, agent_version)
    upload_row = EucUploadORM(
        test_case_id=test_case_id,
        agent_name=agent_name,
        agent_version=agent_version,
        host_name=host_name,
        cycle_count=cycle_count,
        folder_path=str(folder),
        status="ok",
    )
    session.add(upload_row)
    session.flush()
    for c in parsed_cycles:
        ov = c["parsed"] if "parsed" in c else None  # not used
        cycle_row = EucCycleORM(
            upload_id=upload_row.id,
            cycle_number=c["cycle_number"],
            procyon_run_id=c["procyon"].get("benchmark_run_id"),
            procyon_overall_score=c["procyon"]["overall"].get("overall_score"),
            procyon_word_score=c["procyon"]["overall"].get("word_score"),
            procyon_excel_score=c["procyon"]["overall"].get("excel_score"),
            procyon_ppt_score=c["procyon"]["overall"].get("ppt_score"),
            procyon_outlook_score=c["procyon"]["overall"].get("outlook_score"),
            procyon_per_task_json=json.dumps(c["procyon"]["per_task"]),
            stats_aggregated_json=json.dumps(c["perfmon_aggregated"], default=str),
            sample_count=c["perfmon_aggregated"].get("sample_count"),
            duration_seconds=c["perfmon_aggregated"].get("duration_seconds"),
        )
        session.add(cycle_row)
    session.commit()

    return RedirectResponse(url=f"/euc/run/{upload_row.id}", status_code=303)


# --- Confirmation re-post (uses staged files) ---

@router.post("/upload/confirm", response_class=HTMLResponse)
async def upload_confirm(
    request: Request,
    test_case_id: str = Form(...),
    agent_name: str = Form(...),
    agent_version: str = Form(...),
    host_name: str = Form(...),
    cycle_count: int = Form(...),
    session: Session = Depends(get_session),
):
    from .config import EUC_DATA_ROOT
    stage = EUC_DATA_ROOT / "_staging" / f"{test_case_id}__{agent_name}__{agent_version}"
    if not stage.exists():
        raise HTTPException(400, "Staged upload not found — please re-upload from page 2")

    # Delete existing
    existing_row = (
        session.query(EucUploadORM)
        .filter_by(test_case_id=test_case_id, agent_name=agent_name, agent_version=agent_version)
        .first()
    )
    if existing_row:
        session.delete(existing_row)
        session.commit()
    delete_upload_folder(test_case_id, agent_name, agent_version)

    parsed_cycles = []
    for i in range(1, cycle_count + 1):
        pc = (stage / f"procyon_{i}.csv").read_bytes()
        sm = (stage / f"perfmon_{i}.csv").read_bytes()
        pname = (stage / f"procyon_{i}.name").read_text(encoding="utf-8") if (stage / f"procyon_{i}.name").exists() else ""
        sname = (stage / f"perfmon_{i}.name").read_text(encoding="utf-8") if (stage / f"perfmon_{i}.name").exists() else ""
        parsed = save_and_parse_cycle(
            test_case_id, agent_name, agent_version,
            cycle_number=i,
            procyon_bytes=pc, procyon_filename=pname,
            perfmon_bytes=sm, perfmon_filename=sname,
        )
        parsed_cycles.append(parsed)

    write_summary(test_case_id, agent_name, agent_version, host_name, cycle_count, parsed_cycles)

    folder = upload_dir(test_case_id, agent_name, agent_version)
    upload_row = EucUploadORM(
        test_case_id=test_case_id, agent_name=agent_name, agent_version=agent_version,
        host_name=host_name, cycle_count=cycle_count, folder_path=str(folder), status="ok",
    )
    session.add(upload_row)
    session.flush()
    for c in parsed_cycles:
        session.add(EucCycleORM(
            upload_id=upload_row.id,
            cycle_number=c["cycle_number"],
            procyon_run_id=c["procyon"].get("benchmark_run_id"),
            procyon_overall_score=c["procyon"]["overall"].get("overall_score"),
            procyon_word_score=c["procyon"]["overall"].get("word_score"),
            procyon_excel_score=c["procyon"]["overall"].get("excel_score"),
            procyon_ppt_score=c["procyon"]["overall"].get("ppt_score"),
            procyon_outlook_score=c["procyon"]["overall"].get("outlook_score"),
            procyon_per_task_json=json.dumps(c["procyon"]["per_task"]),
            stats_aggregated_json=json.dumps(c["perfmon_aggregated"], default=str),
            sample_count=c["perfmon_aggregated"].get("sample_count"),
            duration_seconds=c["perfmon_aggregated"].get("duration_seconds"),
        ))
    session.commit()

    # Cleanup staging
    import shutil
    shutil.rmtree(stage, ignore_errors=True)

    return RedirectResponse(url=f"/euc/run/{upload_row.id}", status_code=303)


# --- Listing + run view ---

@router.get("/runs", response_class=HTMLResponse)
async def runs_list(request: Request, session: Session = Depends(get_session)):
    rows = session.query(EucUploadORM).order_by(EucUploadORM.uploaded_at.desc()).all()
    return templates.TemplateResponse("runs_list.html", {"request": request, "runs": rows})


@router.get("/run/{upload_id}", response_class=HTMLResponse)
async def run_view(upload_id: int, request: Request, session: Session = Depends(get_session)):
    upload = session.get(EucUploadORM, upload_id)
    if not upload:
        raise HTTPException(404, "Upload not found")

    cycles_data = []
    for c in upload.cycles:
        cycles_data.append({
            "cycle_number": c.cycle_number,
            "procyon_run_id": c.procyon_run_id,
            "overall": {
                "overall_score": c.procyon_overall_score,
                "word_score": c.procyon_word_score,
                "excel_score": c.procyon_excel_score,
                "ppt_score": c.procyon_ppt_score,
                "outlook_score": c.procyon_outlook_score,
            },
            "per_task": json.loads(c.procyon_per_task_json or "{}"),
            "stats": json.loads(c.stats_aggregated_json or "{}"),
            "sample_count": c.sample_count,
            "duration_seconds": c.duration_seconds,
        })

    # Build timeseries payload: read parsed/stats_cycle_{N}.csv for each cycle
    from .config import parsed_dir
    pdir = parsed_dir(upload.test_case_id, upload.agent_name, upload.agent_version)
    timeseries = {}
    import csv as _csv
    for c in upload.cycles:
        f = pdir / f"stats_cycle_{c.cycle_number}.csv"
        if not f.exists():
            continue
        with f.open("r", newline="", encoding="utf-8") as fh:
            rdr = _csv.reader(fh)
            rows = list(rdr)
        if not rows:
            continue
        headers = rows[0]
        cols = {h: [] for h in headers}
        for row in rows[1:]:
            for h, v in zip(headers, row):
                cols[h].append(v)
        timeseries[c.cycle_number] = cols

    ctx = {
        "request": request,
        "upload": upload,
        "cycles": cycles_data,
        "cycles_json": json.dumps(cycles_data, default=str),
        "timeseries_json": json.dumps(timeseries, default=str),
    }
    return templates.TemplateResponse("run_view.html", ctx)
