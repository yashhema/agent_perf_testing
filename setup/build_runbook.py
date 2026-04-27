#!/usr/bin/env python3
"""Embed screenshots into RUNBOOK.md as base64 data URIs and email it.

Reads orchestrator/docs/RUNBOOK.md, replaces every `![alt](file.png)`
with `![alt](data:image/png;base64,...)` using PNGs from the latest
~/.runbook_screens/<ts>/ folder (or one passed via --images-dir),
writes orchestrator/docs/RUNBOOK_embedded.md, and mails it via the
local `mail` command (same path as capture_runbook_screens.py).

Run from the repo root (agent_perf_testing/):

    python setup/build_runbook.py
    python setup/build_runbook.py --no-email
    python setup/build_runbook.py --images-dir ~/.runbook_screens/20260427T103000Z
"""
from __future__ import annotations

import argparse
import base64
import mimetypes
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULT_MD = REPO / "orchestrator" / "docs" / "RUNBOOK.md"
DEFAULT_OUT = REPO / "orchestrator" / "docs" / "RUNBOOK_embedded.md"
DEFAULT_SCREENS_ROOT = Path(os.path.expanduser("~")) / ".runbook_screens"

IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")


def latest_screens_dir(root: Path) -> Path:
    if not root.is_dir():
        raise SystemExit(f"no screenshots root: {root}")
    candidates = [d for d in root.iterdir() if d.is_dir()]
    if not candidates:
        raise SystemExit(f"no timestamped subfolders under {root}")
    return max(candidates, key=lambda d: d.stat().st_mtime)


def to_data_uri(path: Path) -> str:
    mime, _ = mimetypes.guess_type(path.name)
    mime = mime or "image/png"
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def embed(md_text: str, images_dir: Path) -> tuple[str, list[str], list[str]]:
    embedded: list[str] = []
    missing: list[str] = []

    def repl(match: re.Match) -> str:
        alt, src = match.group(1), match.group(2).strip()
        if src.startswith(("http://", "https://", "data:")):
            return match.group(0)
        candidate = images_dir / src
        if not candidate.is_file():
            missing.append(src)
            return match.group(0)
        embedded.append(src)
        return f"![{alt}]({to_data_uri(candidate)})"

    return IMG_RE.sub(repl, md_text), embedded, missing


def mail_file(path: Path, subject: str, body: str, recipient: str) -> int:
    cmd = ["mail", "-s", subject, "-a", str(path), recipient]
    print(f"# mailing -> {recipient}")
    print(f"  cmd: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, input=body, text=True,
                              capture_output=True, timeout=180)
    except FileNotFoundError:
        print("  [error] 'mail' command not found. Install mailx: "
              "sudo dnf install mailx", file=sys.stderr)
        return 1
    if proc.returncode != 0:
        print(f"  [error] mail rc={proc.returncode}: {proc.stderr.strip()}",
              file=sys.stderr)
        return 1
    print("  mail sent.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--md", type=Path, default=DEFAULT_MD,
                   help=f"source markdown (default {DEFAULT_MD})")
    p.add_argument("--images-dir", type=Path, default=None,
                   help="folder containing PNGs (default: latest "
                        f"{DEFAULT_SCREENS_ROOT}/<ts>)")
    p.add_argument("--output", type=Path, default=DEFAULT_OUT,
                   help=f"output embedded markdown (default {DEFAULT_OUT})")
    p.add_argument("--email-to", default="rajesh.bhardwaj@fiserv.com",
                   help="recipient (default rajesh.bhardwaj@fiserv.com)")
    p.add_argument("--no-email", action="store_true",
                   help="skip emailing the output")
    args = p.parse_args()

    if not args.md.is_file():
        print(f"FATAL: source markdown not found: {args.md}", file=sys.stderr)
        return 1

    images_dir = args.images_dir or latest_screens_dir(DEFAULT_SCREENS_ROOT)
    images_dir = images_dir.expanduser().resolve()
    if not images_dir.is_dir():
        print(f"FATAL: images dir not found: {images_dir}", file=sys.stderr)
        return 1

    print(f"# md         = {args.md}")
    print(f"# images_dir = {images_dir}")
    print(f"# output     = {args.output}")

    md_text = args.md.read_text(encoding="utf-8")
    embedded_text, embedded, missing = embed(md_text, images_dir)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(embedded_text, encoding="utf-8")
    size_kb = args.output.stat().st_size // 1024
    print(f"# embedded {len(embedded)} image(s); output size {size_kb} KB")
    if missing:
        print(f"# WARNING missing in {images_dir} (left as-is in output):")
        for m in missing:
            print(f"    - {m}")

    if args.no_email or not args.email_to:
        print("# email skipped")
        return 0

    body = (
        f"Runbook with {len(embedded)} embedded screenshot(s).\n\n"
        f"Source : {args.md}\n"
        f"Images : {images_dir}\n"
        f"Output : {args.output} ({size_kb} KB)\n"
        + (f"Missing: {', '.join(missing)}\n" if missing else "")
    )
    return mail_file(args.output,
                     subject=f"Runbook (embedded) — {images_dir.name}",
                     body=body, recipient=args.email_to)


if __name__ == "__main__":
    sys.exit(main())
