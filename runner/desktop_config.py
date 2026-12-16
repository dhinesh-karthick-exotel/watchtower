"""Add or remove Watchtower in the Claude desktop app's settings file (its local MCP servers).
A backup of the file is kept next to it before any change. Other settings are left as they are."""
import json
import shutil
import sys
from pathlib import Path

NAME = "watchtower"


def config_path() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Claude/claude_desktop_config.json"
    if sys.platform.startswith("win"):
        import os
        return Path(os.environ.get("APPDATA", "")) / "Claude/claude_desktop_config.json"
    return Path.home() / ".config/Claude/claude_desktop_config.json"


def _load(path: Path) -> dict:
    if not path.exists() or not path.read_text().strip():
        return {}
    data = json.loads(path.read_text())  # a broken file is left alone: raise instead of overwriting it
    if not isinstance(data, dict):
        raise ValueError("Claude desktop settings file is not a JSON object")
    return data


def _save(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".watchtower-backup"))
    path.write_text(json.dumps(data, indent=2) + "\n")


def add(python: str, path: Path | None = None):
    path = path or config_path()
    data = _load(path)
    data.setdefault("mcpServers", {})[NAME] = {"command": python, "args": ["-m", "runner", "mcp"]}
    _save(path, data)


def remove(path: Path | None = None):
    path = path or config_path()
    data = _load(path)
    if NAME in data.get("mcpServers", {}):
        del data["mcpServers"][NAME]
        _save(path, data)
