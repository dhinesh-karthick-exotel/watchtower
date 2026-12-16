"""A tiny file on the laptop that remembers an approved action while it is executing.
If the runner dies in the middle, the next start reports it as 'check manually' and never retries it."""
import json

from runner.config import data_dir


def _path():
    return data_dir() / "executing.json"


def set_executing(action_id: int):
    _path().write_text(json.dumps({"action_id": action_id}))


def clear_executing():
    _path().unlink(missing_ok=True)


def get_executing() -> int | None:
    p = _path()
    return json.loads(p.read_text())["action_id"] if p.exists() else None
