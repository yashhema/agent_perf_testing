#!/usr/bin/env python3
"""Convert RUNBOOK.md (or RUNBOOK_embedded.md) to a Word .docx.

Pure Python — no pandoc. Uses python-docx (`pip install python-docx`).

Handles the markdown actually used in the runbook:
- # / ## / ### / #### headings
- paragraphs with **bold**, *italic*, `inline code`
- bullet lists (`- ...`) and numbered lists (`1. ...`)
- pipe tables (with header separator row)
- images: `![alt](file.png)` or `![alt](data:image/png;base64,...)`
- horizontal rules (`---`)
- fenced code blocks (```...```)

Run from the repo root (agent_perf_testing/):

    pip install python-docx
    python setup/build_runbook_docx.py
    python setup/build_runbook_docx.py --no-email
    python setup/build_runbook_docx.py --input orchestrator/docs/RUNBOOK.md \\
        --images-dir ~/.runbook_screens/20260427T103000Z

If --input points at the non-embedded RUNBOOK.md, --images-dir tells
the script where to find the PNGs. If --input is RUNBOOK_embedded.md
(base64 already inline), --images-dir is unused.
"""
from __future__ import annotations

import argparse
import base64
import io
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

try:
    from docx import Document
    from docx.shared import Inches, Pt, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH
except ImportError:
    print("ERROR: python-docx not installed. Run:\n    pip install python-docx",
          file=sys.stderr)
    sys.exit(2)

REPO = Path(__file__).resolve().parents[1]
DEFAULT_IN = REPO / "orchestrator" / "docs" / "RUNBOOK.md"
DEFAULT_OUT = REPO / "orchestrator" / "docs" / "RUNBOOK.docx"
DEFAULT_SCREENS_ROOT = Path(os.path.expanduser("~")) / ".runbook_screens"

INLINE_RE = re.compile(r"(\*\*[^*]+\*\*|\*[^*]+\*|`[^`]+`)")
IMG_LINE_RE = re.compile(r"^!\[([^\]]*)\]\(([^)]+)\)\s*$")
DATA_URI_RE = re.compile(r"^data:image/(?P<mime>\w+);base64,(?P<b64>.+)$",
                         re.DOTALL)
TABLE_ROW_RE = re.compile(r"^\s*\|.*\|\s*$")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$")
ORDERED_RE = re.compile(r"^(\d+)\.\s+(.*)$")
BULLET_RE = re.compile(r"^[-*]\s+(.*)$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
FENCE_RE = re.compile(r"^```")


def latest_screens_dir(root: Path) -> Path | None:
    if not root.is_dir():
        return None
    candidates = [d for d in root.iterdir() if d.is_dir()]
    return max(candidates, key=lambda d: d.stat().st_mtime) if candidates else None


def add_inline(p, text: str):
    """Render a paragraph respecting **bold**, *italic*, and `code` markers."""
    parts = INLINE_RE.split(text)
    for part in parts:
        if not part:
            continue
        if part.startswith("**") and part.endswith("**"):
            r = p.add_run(part[2:-2])
            r.bold = True
        elif part.startswith("*") and part.endswith("*"):
            r = p.add_run(part[1:-1])
            r.italic = True
        elif part.startswith("`") and part.endswith("`"):
            r = p.add_run(part[1:-1])
            r.font.name = "Consolas"
            r.font.color.rgb = RGBColor(0xC7, 0x25, 0x4E)
        else:
            p.add_run(part)


def resolve_image(src: str, images_dir: Path | None) -> bytes | None:
    """Return raw image bytes for either a data URI or a file path."""
    m = DATA_URI_RE.match(src)
    if m:
        try:
            return base64.b64decode(m.group("b64"))
        except Exception as e:
            print(f"  [warn] bad data URI: {e}", file=sys.stderr)
            return None
    if images_dir is None:
        print(f"  [warn] image '{src}' but no --images-dir set", file=sys.stderr)
        return None
    candidate = images_dir / src
    if not candidate.is_file():
        print(f"  [warn] image not found: {candidate}", file=sys.stderr)
        return None
    return candidate.read_bytes()


def add_image(doc: Document, blob: bytes, alt: str):
    try:
        stream = io.BytesIO(blob)
        doc.add_picture(stream, width=Inches(6.0))
    except Exception as e:
        print(f"  [warn] failed to embed image '{alt}': {e}", file=sys.stderr)
        return
    cap = doc.add_paragraph()
    cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = cap.add_run(alt)
    r.italic = True
    r.font.size = Pt(9)


def add_table(doc: Document, rows: list[list[str]]):
    if not rows:
        return
    cols = max(len(r) for r in rows)
    table = doc.add_table(rows=len(rows), cols=cols)
    table.style = "Light Grid Accent 1"
    for i, row in enumerate(rows):
        for j in range(cols):
            cell = table.cell(i, j)
            cell.text = ""
            p = cell.paragraphs[0]
            text = row[j] if j < len(row) else ""
            if i == 0:
                r = p.add_run(text)
                r.bold = True
            else:
                add_inline(p, text)
    doc.add_paragraph()


def parse_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def convert(md_path: Path, out_path: Path, images_dir: Path | None,
            title: str) -> int:
    text = md_path.read_text(encoding="utf-8")
    lines = text.splitlines()

    doc = Document()
    # Default font
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(11)
    doc.add_heading(title, level=0)

    i = 0
    n = len(lines)
    pending_para: list[str] = []

    def flush_para():
        if not pending_para:
            return
        joined = " ".join(pending_para).strip()
        pending_para.clear()
        if joined:
            add_inline(doc.add_paragraph(), joined)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # blank → paragraph break
        if not stripped:
            flush_para()
            i += 1
            continue

        # fenced code block
        if FENCE_RE.match(stripped):
            flush_para()
            i += 1
            buf: list[str] = []
            while i < n and not FENCE_RE.match(lines[i].strip()):
                buf.append(lines[i])
                i += 1
            i += 1  # skip closing fence
            p = doc.add_paragraph()
            r = p.add_run("\n".join(buf))
            r.font.name = "Consolas"
            r.font.size = Pt(10)
            continue

        # horizontal rule
        if stripped in ("---", "***", "___"):
            flush_para()
            doc.add_paragraph().add_run().add_break()
            i += 1
            continue

        # heading
        m = HEADING_RE.match(stripped)
        if m:
            flush_para()
            level = min(len(m.group(1)), 4)
            doc.add_heading(m.group(2), level=level)
            i += 1
            continue

        # image on its own line
        m = IMG_LINE_RE.match(stripped)
        if m:
            flush_para()
            alt, src = m.group(1), m.group(2).strip()
            blob = resolve_image(src, images_dir)
            if blob:
                add_image(doc, blob, alt)
            i += 1
            continue

        # table (header line followed by separator)
        if (TABLE_ROW_RE.match(line) and i + 1 < n
                and TABLE_SEP_RE.match(lines[i + 1])):
            flush_para()
            rows = [parse_table_row(line)]
            i += 2  # skip header + separator
            while i < n and TABLE_ROW_RE.match(lines[i]):
                rows.append(parse_table_row(lines[i]))
                i += 1
            add_table(doc, rows)
            continue

        # bullet list
        m = BULLET_RE.match(stripped)
        if m:
            flush_para()
            p = doc.add_paragraph(style="List Bullet")
            add_inline(p, m.group(1))
            i += 1
            continue

        # numbered list
        m = ORDERED_RE.match(stripped)
        if m:
            flush_para()
            p = doc.add_paragraph(style="List Number")
            add_inline(p, m.group(2))
            i += 1
            continue

        # plain paragraph line (collect until blank)
        pending_para.append(stripped)
        i += 1

    flush_para()
    doc.save(str(out_path))
    return 0


def mail_file(path: Path, recipient: str) -> int:
    if not shutil.which("mail"):
        print("  [error] 'mail' not installed. Run: sudo dnf install mailx",
              file=sys.stderr)
        return 1
    subject = f"Runbook (docx) — {path.name}"
    body = (
        f"Performance Testing Orchestrator runbook attached.\n\n"
        f"File : {path}\n"
        f"Size : {path.stat().st_size // 1024} KB\n"
    )
    cmd = ["mail", "-s", subject, "-a", str(path), recipient]
    print(f"# mailing -> {recipient}")
    print(f"  cmd: {' '.join(cmd)}")
    proc = subprocess.run(cmd, input=body, text=True,
                          capture_output=True, timeout=180)
    if proc.returncode != 0:
        print(f"  [error] mail rc={proc.returncode}: {proc.stderr.strip()}",
              file=sys.stderr)
        return 1
    print("  mail sent.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--input", type=Path, default=DEFAULT_IN,
                   help=f"input markdown (default {DEFAULT_IN})")
    p.add_argument("--output", type=Path, default=DEFAULT_OUT,
                   help=f"output docx (default {DEFAULT_OUT})")
    p.add_argument("--images-dir", type=Path, default=None,
                   help="folder with PNGs (default: latest "
                        f"{DEFAULT_SCREENS_ROOT}/<ts>; ignored if input "
                        "already has base64 data URIs)")
    p.add_argument("--title", default="Performance Testing Orchestrator — Runbook",
                   help="document title (Heading 0)")
    p.add_argument("--email-to", default="rajesh.bhardwaj@fiserv.com",
                   help="recipient (default rajesh.bhardwaj@fiserv.com)")
    p.add_argument("--no-email", action="store_true",
                   help="skip emailing the docx")
    args = p.parse_args()

    if not args.input.is_file():
        print(f"FATAL: input not found: {args.input}", file=sys.stderr)
        return 1

    images_dir = args.images_dir
    if images_dir is None:
        images_dir = latest_screens_dir(DEFAULT_SCREENS_ROOT)
    if images_dir is not None:
        images_dir = images_dir.expanduser().resolve()
        if not images_dir.is_dir():
            print(f"  [warn] images dir does not exist: {images_dir}",
                  file=sys.stderr)
            images_dir = None

    print(f"# input      = {args.input}")
    print(f"# images_dir = {images_dir}")
    print(f"# output     = {args.output}")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    rc = convert(args.input, args.output, images_dir, args.title)
    if rc != 0:
        return rc

    size_kb = args.output.stat().st_size // 1024
    print(f"# wrote {args.output} ({size_kb} KB)")

    if args.no_email or not args.email_to:
        return 0
    return mail_file(args.output, args.email_to)


if __name__ == "__main__":
    sys.exit(main())
