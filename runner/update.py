"""Self-update: when the app hands out newer runner code, an idle laptop installs it and restarts.

Only for the copy that setup installed in ~/.watchtower (the background service restarts it after we exit).
A git checkout (VERSION "dev") never updates itself. We only ever download from the app this laptop is
paired with, never while a run or an approved action is in progress, and at most once an hour per version."""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import httpx

from shared.build_version import VERSION

HOME = Path(os.environ.get("WATCHTOWER_HOME", "~/.watchtower")).expanduser()
CHECK_SECONDS = 60
RETRY_SECONDS = 3600
STATE = HOME / "update.json"


def installed_copy() -> bool:
    """True for the copy setup installed (its Python is ~/.watchtower/venv), not a developer checkout."""
    if os.environ.get("XPC_SERVICE_NAME") != "com.watchtower.runner":  # only when the Mac service runs us
        return False
    try:
        return VERSION != "dev" and Path(sys.prefix).resolve() == (HOME / "venv").resolve()
    except OSError:
        return False


def _recent_try(version: str) -> bool:
    try:
        s = json.loads(STATE.read_text())
    except (OSError, ValueError):
        return False
    return s.get("version") == version and time.time() - s.get("at", 0) < RETRY_SECONDS


def _remember(version: str, ok: bool, note: str = ""):
    try:
        STATE.write_text(json.dumps({"version": version, "at": time.time(), "ok": ok, "note": note[:300]}))
    except OSError:
        pass


def _uv() -> str | None:
    return shutil.which("uv") or shutil.which("uv", path=str(Path("~/.local/bin").expanduser()))


def safe_extract(data: bytes, dest: Path):
    """Unpack the runner code; refuse anything that would land outside dest."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for m in tar.getmembers():
            target = (dest / m.name).resolve()
            if not (m.isfile() or m.isdir()) or not str(target).startswith(str(dest.resolve()) + os.sep):
                raise ValueError(f"unexpected entry in runner download: {m.name}")
        tar.extractall(dest)


async def latest_version(app_url: str) -> str | None:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"{app_url}/download/runner.version")
    v = r.text.strip()
    return v if r.status_code == 200 and v.isalnum() and len(v) <= 64 else None


async def update_if_needed(app_url: str, busy: bool) -> bool:
    """Install newer runner code if the app has it. Returns True when the caller should exit to restart."""
    if busy or not installed_copy():
        return False
    target = await latest_version(app_url)
    if not target or target == VERSION or _recent_try(target):
        return False
    uv = _uv()
    if not uv:
        _remember(target, False, "uv not found; run the setup command again")
        print("Update available, but uv was not found. Run the setup command from Settings again.", file=sys.stderr)
        return False
    print(f"Updating the runner {VERSION} -> {target} ...", flush=True)
    try:
        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.get(f"{app_url}/download/runner.tar.gz")
        r.raise_for_status()
        new, src = HOME / "src.new", HOME / "src"
        shutil.rmtree(new, ignore_errors=True)
        new.mkdir(parents=True)
        safe_extract(r.content, new)
        p = subprocess.run([uv, "pip", "install", "--quiet", "--reinstall-package", "csm-engine",
                            "--python", sys.executable, str(new)], capture_output=True, text=True, timeout=600)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or "uv failed").strip()[-300:])
        shutil.rmtree(src, ignore_errors=True)
        new.rename(src)
    except Exception as e:  # keep running the old code; try again in an hour
        _remember(target, False, f"{type(e).__name__}: {e}")
        print(f"Update failed ({type(e).__name__}: {e}); still running {VERSION}.", file=sys.stderr)
        return False
    _remember(target, True)
    print(f"Updated to {target}. Restarting.", flush=True)
    return True
