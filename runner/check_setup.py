"""`python -m runner check`: tests each connection and prints what is missing. Never prints secrets."""
import asyncio
import json
import shutil

import httpx

from runner.config import Config, ConfigError, check_auth_mode


async def _cmd(*args, timeout=30) -> tuple[bool, str]:
    try:
        p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(p.communicate(), timeout)
        return p.returncode == 0, (out or err).decode(errors="ignore").strip().splitlines()[0:1]
    except (FileNotFoundError, asyncio.TimeoutError) as e:
        return False, [type(e).__name__]


def claude_cli() -> str:
    """Claude Code on PATH, or the copy that comes with the Claude Agent SDK."""
    found = shutil.which("claude")
    if found:
        return found
    import claude_agent_sdk
    from pathlib import Path
    return str(Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude")


async def claude_signed_in() -> tuple[bool, str]:
    try:
        p = await asyncio.create_subprocess_exec(claude_cli(), "auth", "status", stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.PIPE)
        out, _ = await asyncio.wait_for(p.communicate(), 30)
        status = json.loads(out or b"{}")
    except (FileNotFoundError, asyncio.TimeoutError, ValueError) as e:
        return False, f"could not run Claude Code ({type(e).__name__})"
    if status.get("loggedIn"):
        return True, f"signed in ({status.get('authMethod', 'claude login')})"  # never print the email
    return False, f"not signed in: run {claude_cli()} auth login"


async def check_all(cfg: Config) -> bool:
    results = []

    try:
        check_auth_mode(cfg.auth_mode)
        if cfg.auth_mode == "api_key":
            ok, detail = True, "AUTH_MODE=api_key"
        else:
            ok, detail = await claude_signed_in()
        results.append(("Claude", ok, detail))
    except ConfigError as e:
        results.append(("Claude", False, str(e)))

    if shutil.which("sf"):
        ok, line = await _cmd("sf", "org", "display", "--json")
        results.append(("Salesforce (sf)", ok, "default org connected" if ok else
                        "no default org: sf org login web, or sf config set target-org <alias>"))
    else:
        results.append(("Salesforce (sf)", False, "sf CLI not installed"))

    # Gmail, Chat, Calendar, Drive, Sheets, Meetings and Jira come from the user's claude.ai connectors.
    if results[0][1]:
        try:
            from runner.providers.claude_connectors import discover
            servers = await discover(force=True)
            for label, match in (("Gmail", "Gmail"), ("Google Chat", "Google Chat"), ("Google Calendar", "Calendar"),
                                 ("Google Drive", "Drive"), ("Jira", "Atlassian")):
                found = [n for n, s in servers.items() if match.lower() in n.lower()]
                ok = any(servers[n]["status"] == "connected" for n in found)
                results.append((label, ok, "claude.ai connector connected" if ok else
                                f"connect {label} at claude.ai > Settings > Connectors (optional)"))
        except Exception as e:
            results.append(("Connectors", False, f"could not list claude.ai connectors ({type(e).__name__})"))

    try:
        async with httpx.AsyncClient(base_url=cfg.app_url, timeout=10,
                                     headers={"Authorization": f"Bearer {cfg.token}"}) as c:
            r = await c.post("/runner/v1/heartbeat", json={"tool_status": {}})
        app_ok = r.status_code == 200
        msg = "paired and reachable" if app_ok else ("not paired: python -m runner pair <CODE>"
                                                    if r.status_code == 401 else f"HTTP {r.status_code}")
    except httpx.HTTPError as e:
        app_ok, msg = False, f"cannot reach {cfg.app_url} ({type(e).__name__})"
    results.append(("App", app_ok, msg))

    results.append(("Tools", True, "MOCK mode (demo data)" if cfg.mock_tools else "LIVE mode"))
    for name, ok, msg in results:
        print(f"{'OK  ' if ok else 'FAIL'}  {name:18} {msg}")
    required = {"Claude", "App"}
    return all(ok for name, ok, _ in results if name in required)
