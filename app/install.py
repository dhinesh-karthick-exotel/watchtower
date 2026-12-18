"""One-command laptop setup. The app serves the install script and the runner's code itself, so a laptop always
gets the version that matches the app, and nothing depends on GitHub being reachable.

    curl -fsSL <APP>/install.sh | bash -s -- <PAIRING CODE>
"""
import hashlib
import io
import tarfile
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, Response

from app.ui import base_url

router = APIRouter()
ROOT = Path(__file__).resolve().parent.parent
RUNNER_PARTS = ["pyproject.toml", "runner", "shared"]  # never app/, tests or data
SKIP = {"__pycache__", ".DS_Store"}


VERSION_FILE = "shared/build_version.py"


def runner_files() -> list[tuple[str, Path]]:
    out = []
    for part in RUNNER_PARTS:
        path = ROOT / part
        files = [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.is_file())
        for f in files:
            rel = f.relative_to(ROOT)
            if SKIP & set(rel.parts) or f.suffix in (".pyc", ".db", ".json") or str(rel) == VERSION_FILE:
                continue
            out.append((str(rel), f))
    return out


@lru_cache(maxsize=1)
def runner_version() -> str:
    """A fingerprint of the runner code this app hands out. Changes whenever any runner file changes."""
    h = hashlib.sha256()
    for rel, f in runner_files():
        h.update(rel.encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()[:16]


@lru_cache(maxsize=1)
def runner_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel, f in runner_files():
            tar.add(f, arcname=rel)
        stamp = f'"""Written by the app when it hands out the runner."""\nVERSION = "{runner_version()}"\n'.encode()
        info = tarfile.TarInfo(VERSION_FILE)
        info.size = len(stamp)
        tar.addfile(info, io.BytesIO(stamp))
    return buf.getvalue()


@router.get("/download/runner.version", response_class=PlainTextResponse)
def download_runner_version():
    """Laptops compare this with their own copy and update themselves when it differs."""
    return PlainTextResponse(runner_version())


@router.get("/download/runner.tar.gz")
def download_runner():
    return Response(runner_tarball(), media_type="application/gzip",
                    headers={"Content-Disposition": "attachment; filename=runner.tar.gz"})


@router.get("/install.sh", response_class=PlainTextResponse)
def install_script(request: Request):
    script = (Path(__file__).parent / "install.sh").read_text()
    return PlainTextResponse(script.replace("__APP_URL__", base_url(request)), media_type="text/x-shellscript")
