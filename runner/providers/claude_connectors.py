"""Find which claude.ai connectors (Gmail, Chat, Jira...) this user's Claude login can reach.

Connectors connect in the background a few seconds after Claude starts, so discovery sends one
tiny message (cheapest model) and then reads the MCP status. Results are cached on the laptop.
"""
import asyncio
import json
import re
import time

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

from runner.config import data_dir
from shared.catalog import ToolInfo

CACHE_SECONDS = 6 * 3600


def full_name(server: str, tool: str) -> str:
    """How Claude names a connector tool, e.g. ('claude.ai Gmail', 'send_message') -> mcp__claude_ai_Gmail__send_message."""
    return f"mcp__{re.sub(r'[^A-Za-z0-9_-]', '_', server)}__{tool}"


def resolve(info: ToolInfo, servers: dict[str, dict]) -> str | None:
    """The full tool name for a catalog connector tool, if a connected server offers it."""
    if not info.connector:
        return None
    match, tool = info.connector
    for name, s in servers.items():
        if s["status"] == "connected" and match.lower() in name.lower() and tool in s["tools"]:
            return full_name(name, tool)
    return None


def all_tool_names(servers: dict[str, dict]) -> list[str]:
    return [full_name(n, t) for n, s in servers.items() for t in s["tools"]]


async def discover(force: bool = False) -> dict[str, dict]:
    cache = data_dir() / "connectors.json"
    if not force and cache.exists():
        saved = json.loads(cache.read_text())
        if time.time() - saved["at"] < CACHE_SECONDS:
            return saved["servers"]
    workdir = data_dir() / "claude-work"
    workdir.mkdir(exist_ok=True)
    opts = ClaudeAgentOptions(tools=[], setting_sources=[], max_turns=1, model="claude-haiku-5-5",
                              system_prompt="Reply with the word OK.", cwd=str(workdir))
    servers: list[dict] = []
    async with ClaudeSDKClient(opts) as client:
        await client.query("Say OK")
        async for _ in client.receive_response():
            pass
        for _ in range(20):
            servers = (await client.get_mcp_status()).get("mcpServers", [])
            if servers and not any(s.get("status") == "pending" for s in servers):
                break
            await asyncio.sleep(2)
    out = {s["name"]: {"status": s.get("status"),
                       "tools": [t.get("name") for t in (s.get("tools") or []) if isinstance(t, dict)]}
           for s in servers}
    cache.write_text(json.dumps({"at": time.time(), "servers": out}))
    return out
