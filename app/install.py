"""One-command laptop setup. The app serves the install script and the runner's code itself, so a laptop always
gets the version that matches the app, and nothing depends on GitHub being reachable.

    curl -fsSL <APP>/install.sh | bash -s -- <PAIRING CODE>
"""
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


@lru_cache(maxsize=1)
def runner_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for part in RUNNER_PARTS:
            path = ROOT / part
            files = [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.is_file())
            for f in files:
                rel = f.relative_to(ROOT)
                if SKIP & set(rel.parts) or f.suffix in (".pyc", ".db", ".json"):
                    continue
                tar.add(f, arcname=str(rel))
    return buf.getvalue()


@router.get("/download/runner.tar.gz")
def download_runner():
    return Response(runner_tarball(), media_type="application/gzip",
                    headers={"Content-Disposition": "attachment; filename=runner.tar.gz"})


@router.get("/install.sh", response_class=PlainTextResponse)
def install_script(request: Request):
    script = (Path(__file__).parent / "install.sh").read_text()
    return PlainTextResponse(script.replace("__APP_URL__", base_url(request)), media_type="text/x-shellscript")
