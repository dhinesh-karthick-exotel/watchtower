"""Laptops update themselves from the app, safely."""
import asyncio
import io
import json
import sys
import tarfile

import pytest
from fastapi.testclient import TestClient

from app import install as I
from runner import update as U


def test_app_publishes_a_version_and_stamps_it_into_the_download(app):
    c = TestClient(app)
    v = c.get("/download/runner.version").text
    assert len(v) == 16 and v.isalnum()
    tar = tarfile.open(fileobj=io.BytesIO(c.get("/download/runner.tar.gz").content))
    names = tar.getnames()
    assert f'VERSION = "{v}"' in tar.extractfile("shared/build_version.py").read().decode()
    assert names.count("shared/build_version.py") == 1 and not any(n.startswith("app/") for n in names)


def test_version_changes_when_runner_code_changes(tmp_path, monkeypatch):
    (tmp_path / "runner").mkdir()
    (tmp_path / "shared").mkdir()
    (tmp_path / "pyproject.toml").write_text("x")
    f = tmp_path / "runner" / "a.py"
    f.write_text("one")
    monkeypatch.setattr(I, "ROOT", tmp_path)
    I.runner_version.cache_clear()
    v1 = I.runner_version()
    f.write_text("two")
    I.runner_version.cache_clear()
    assert I.runner_version() != v1
    I.runner_version.cache_clear()


def service(monkeypatch, tmp_path, version="v1"):
    monkeypatch.setattr(U, "VERSION", version)
    monkeypatch.setattr(U, "HOME", tmp_path)
    monkeypatch.setattr(U, "STATE", tmp_path / "update.json")
    monkeypatch.setenv("XPC_SERVICE_NAME", "com.watchtower.runner")
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
    (tmp_path / "venv").mkdir(exist_ok=True)


def test_only_the_installed_service_updates_itself(monkeypatch, tmp_path):
    service(monkeypatch, tmp_path)
    assert U.installed_copy()
    monkeypatch.setenv("XPC_SERVICE_NAME", "something-else")
    assert not U.installed_copy()
    service(monkeypatch, tmp_path, version="dev")
    assert not U.installed_copy()


def test_never_updates_while_busy_or_when_up_to_date(monkeypatch, tmp_path):
    service(monkeypatch, tmp_path)
    calls = []

    async def latest(url):
        calls.append(url)
        return "v1"
    monkeypatch.setattr(U, "latest_version", latest)
    assert asyncio.run(U.update_if_needed("http://app", busy=True)) is False and calls == []
    assert asyncio.run(U.update_if_needed("http://app", busy=False)) is False and calls == ["http://app"]


def test_failed_update_keeps_old_code_and_waits_an_hour(monkeypatch, tmp_path):
    service(monkeypatch, tmp_path)

    async def latest(url):
        return "v2"
    monkeypatch.setattr(U, "latest_version", latest)
    monkeypatch.setattr(U, "_uv", lambda: None)
    assert asyncio.run(U.update_if_needed("http://app", busy=False)) is False
    assert json.loads((tmp_path / "update.json").read_text())["version"] == "v2"
    monkeypatch.setattr(U, "_uv", lambda: (_ for _ in ()).throw(AssertionError("retried too soon")))
    assert asyncio.run(U.update_if_needed("http://app", busy=False)) is False  # within the hour: no retry


def test_download_cannot_write_outside_its_folder(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("../evil.py")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(ValueError):
        U.safe_extract(buf.getvalue(), tmp_path / "dest")
    assert not (tmp_path / "evil.py").exists()
