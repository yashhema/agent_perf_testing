"""Download the emulator source-file bundle as a zip.

"Our file bundle" = the text files the emulator's `file` operations read from
(the normal/confidential pools). This endpoint zips that bundle and streams it,
so SingleTime / Live Action operator scripts can fetch it via the auto-injected
`file_archive_url` env var (see core/agent_installer_runner.FILE_ARCHIVE_URL_ENV).

Unauthenticated on purpose: target/operator scripts curl it directly (same way
they'd pull an agent package), and the content is synthetic test text, not
secrets.

A bundle dir is valid if it has a `normal/` and/or `confidential/` subdir with
files; only those subdirs are zipped (generator scripts etc. are excluded).

Resolution order (first VALID wins) — the committed source is preferred so dev
and prod behave the same (emulator_java/target/ is gitignored = build-only):
  1. $FILE_BUNDLE_DIR (explicit override)
  2. packages/test-files        (checked in: normal/ RFCs; confidential/ if generated)
  3. emulator/data
  4. emulator_java/target/emulator-java-linux/data   (local build only)
"""
import io
import os
import zipfile
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

router = APIRouter(prefix="/api", tags=["file-bundle"])

# repo root: orchestrator/src/orchestrator/api/file_bundle.py -> parents[4]
REPO = Path(__file__).resolve().parents[4]

_SUBDIRS = ("normal", "confidential")
_CANDIDATES = [
    REPO / "packages" / "test-files",
    REPO / "emulator" / "data",
    REPO / "emulator_java" / "target" / "emulator-java-linux" / "data",
]


def _subdirs_with_files(d: Path) -> List[str]:
    """The normal/confidential subdirs of `d` that actually contain files."""
    out = []
    for s in _SUBDIRS:
        sub = d / s
        if sub.is_dir() and any(f.is_file() for f in sub.rglob("*")):
            out.append(s)
    return out


def resolve_bundle_dir() -> Optional[Path]:
    env = os.environ.get("FILE_BUNDLE_DIR")
    for d in ([Path(env)] if env else []) + _CANDIDATES:
        if d.is_dir() and _subdirs_with_files(d):
            return d
    return None


@router.get("/file-bundle.zip")
def download_file_bundle():
    """Zip the emulator source-file bundle (normal/ + confidential/) and stream it."""
    bundle = resolve_bundle_dir()
    if bundle is None:
        raise HTTPException(
            status_code=404,
            detail="No file bundle found. Set FILE_BUNDLE_DIR to a dir holding "
                   "the emulator's 'normal' and/or 'confidential' source files.",
        )
    subs = _subdirs_with_files(bundle)
    buf = io.BytesIO()
    count = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for s in subs:
            base = bundle / s
            for f in sorted(base.rglob("*")):
                if f.is_file():
                    zf.write(f, arcname=str(Path(s) / f.relative_to(base)))
                    count += 1
    if count == 0:
        raise HTTPException(status_code=404,
                            detail=f"Bundle dir {bundle} has no files in {subs}.")
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="file-bundle.zip"'},
    )
