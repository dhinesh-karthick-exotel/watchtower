"""Runner settings. Stored in ~/.csm-runner/config.json, overridable by environment variables.

AUTH_MODE=claude_login  use the user's own Claude login (now)
AUTH_MODE=api_key       use ANTHROPIC_API_KEY (later, or when the runner runs in the cloud)
MOCK_TOOLS=1            use mock versions of every tool (demo without live systems)
"""
import json
import os
from dataclasses import dataclass
from pathlib import Path

API_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


class ConfigError(Exception):
    pass


def data_dir() -> Path:
    d = Path(os.environ.get("CSM_RUNNER_HOME", "~/.csm-runner")).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


@dataclass
class Config:
    app_url: str = "http://localhost:8000"
    token: str = ""
    chat_token: str = ""  # lets Claude on this laptop use the app as this user (runner/chat_bridge.py)
    runner_name: str = ""
    auth_mode: str = "claude_login"
    mock_tools: bool = True


def load() -> Config:
    path = data_dir() / "config.json"
    saved = json.loads(path.read_text()) if path.exists() else {}
    cfg = Config(**{k: v for k, v in saved.items() if k in Config.__dataclass_fields__})
    cfg.app_url = os.environ.get("APP_URL", cfg.app_url).rstrip("/")
    cfg.auth_mode = os.environ.get("AUTH_MODE", cfg.auth_mode)
    if "MOCK_TOOLS" in os.environ:
        cfg.mock_tools = os.environ["MOCK_TOOLS"] not in ("0", "false", "no")
    return cfg


def save(cfg: Config):
    path = data_dir() / "config.json"
    path.write_text(json.dumps(cfg.__dict__, indent=2))
    path.chmod(0o600)  # the runner and Claude tokens live here; never log them


def check_auth_mode(auth_mode: str, env=os.environ):
    """Changing AUTH_MODE needs no code change. In claude_login mode, stop if an API key is set,
    so it is not used (and billed) by accident."""
    if auth_mode == "claude_login":
        found = [v for v in API_KEY_VARS if env.get(v)]
        if found:
            raise ConfigError(f"AUTH_MODE=claude_login but {', '.join(found)} is set. "
                              "Unset it, or set AUTH_MODE=api_key.")
    elif auth_mode == "api_key":
        if not env.get("ANTHROPIC_API_KEY"):
            raise ConfigError("AUTH_MODE=api_key but ANTHROPIC_API_KEY is not set.")
    else:
        raise ConfigError(f"Unknown AUTH_MODE '{auth_mode}'. Use claude_login or api_key.")
