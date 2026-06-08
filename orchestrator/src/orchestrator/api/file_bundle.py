"""Download the emulator source-file bundle as a zip.

"Our file bundle" = the text files the emulator's `file` operations read from
(the normal/confidential pools). This endpoint zips that bundle and streams it,
so SingleTime / Live Action operator scripts can fetch it via the auto-injected
`file_archive_url` env var (see core/agent_installer_runner.FILE_ARCHIVE_URL_ENV).

Unauthenticated on purpose: target/operator scripts curl it directly (same way
they'd pull an agent package), and the content is synthetic test text, not
secrets.

Bundle directory resolution (first that contains files wins):
  1. $FILE_BUNDLE_DIR (explicit override)
  2. emulator_java/target/emulator-java-linux/data   (built emulator data: normal+confidential)
  3. emulator/data
  4. packages/test-files
"""
import io
import os
import zipfile
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

router = APIRouter(prefix="/api", tags=["file-bundle"])

# repo root: orchestrator/src/orchestrator/api/file_bundle.py -> parents[4]
REPO = Path(__file__).resolve().parents[4]

_CANDIDATES = [
    REPO / "emulator_java" / "target" / "emulator-java-linux" / "data",
    REPO / "emulator" / "data",
    REPO / "packages" / "test-files",
]


def _has_files(d: Path) -> bool:
    return d.is_dir() and any(f.is_file() for f in d.rglob("*"))


def resolve_bundle_dir() -> Optional[Path]:
    env = os.environ.get("FILE_BUNDLE_DIR")
    candidates = ([Path(env)] if env else []) + _CANDIDATES
    for d in candidates:
        if _has_files(d):
            return d
    return None


@router.get("/file-bundle.zip")
def download_file_bundle():
    """Zip the emulator source-file bundle and stream it."""
    bundle = resolve_bundle_dir()
    if bundle is None:
        raise HTTPException(
            status_code=404,
            detail="No file bundle found. Set FILE_BUNDLE_DIR to the dir holding "
                   "the emulator's normal/confidential source files.",
        )
    buf = io.BytesIO()
    count = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(bundle.rglob("*")):
            if f.is_file():
                zf.write(f, arcname=str(f.relative_to(bundle)))
                count += 1
    if count == 0:
        raise HTTPException(status_code=404,
                            detail=f"Bundle dir {bundle} contains no files.")
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="file-bundle.zip"'},
    )
