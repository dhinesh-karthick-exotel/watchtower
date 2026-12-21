"""Runner command line.

    python -m runner pair <CODE> [--app URL]   pair this laptop with the app (once)
    python -m runner run                   start the runner (polls every 3 seconds)
    python -m runner check                 check Claude, sf, Jira, Google and app connections
    python -m runner status                is this laptop paired? (exit code 0 = yes)
    python -m runner mode live|mock        live systems, or mock tools with sample data
    python -m runner mcp                   used by Claude (desktop app, terminal) to reach Watchtower
    python -m runner desktop-config add|remove   add/remove Watchtower in the Claude desktop app
    python -m runner mock-reply <thread> <text> [--from NAME]   reply in a mock Chat thread (demo)
    python -m runner mock-email <from> <subject> <text>          put an email in the mock inbox (demo)
"""
import argparse
import asyncio
import platform
import os
import sys
import time

from runner import config, local_state
from runner.check_setup import check_all
from runner.client import AppClient
from runner.engine import Engine
from runner.tools import mock_post

POLL_SECONDS = 3
SIDE_CHECK_SECONDS = 15  # email triggers and notifications (the app decides when a Gmail check is due)


async def connectors_for(cfg: config.Config) -> dict:
    """Live mode only: which claude.ai connectors (Gmail, Chat, Jira...) this Claude login can use."""
    if cfg.mock_tools:
        return {}
    from runner.providers.claude_connectors import discover
    try:
        return await discover()
    except Exception as e:
        print(f"Could not list claude.ai connectors ({type(e).__name__}); connector tools are off.", file=sys.stderr)
        return {}


def build_providers(cfg: config.Config, connectors: dict) -> dict:
    from runner.providers.claude_agent import ClaudeAgentRunner
    return {"claude": ClaudeAgentRunner(cfg.auth_mode, connectors)}


async def pair(code: str, app_url: str = ""):
    cfg = config.load()
    if app_url:
        cfg.app_url = app_url.rstrip("/")
    client = AppClient(cfg.app_url)
    out = await client.pair(code, platform.node())
    cfg.token, cfg.chat_token, cfg.runner_name = out.token, out.chat_token, platform.node()
    config.save(cfg)
    print(f"Paired with {cfg.app_url} as {out.user_name}'s runner.")


async def heartbeat_loop(client: AppClient, engine: Engine, tool_status: dict):
    while True:
        try:
            await client.heartbeat(engine.current_run_id, tool_status)
        except Exception as e:
            print(f"heartbeat failed: {type(e).__name__}", file=sys.stderr)
        await asyncio.sleep(POLL_SECONDS)


def _version() -> str:
    from shared.build_version import VERSION
    return VERSION


async def run():
    cfg = config.load()
    if not cfg.token:
        sys.exit("Not paired yet. Create a code in the app (Settings) and run: python -m runner pair <CODE>")
    config.check_auth_mode(cfg.auth_mode)  # stops here if AUTH_MODE and the environment disagree
    connectors = await connectors_for(cfg)
    providers = build_providers(cfg, connectors)
    client = AppClient(cfg.app_url, cfg.token)
    connected = {n for n, s in connectors.items() if s.get("status") == "connected"}
    if cfg.mock_tools:
        reader = None
    else:
        from runner.watch import ClaudeReader
        reader = ClaudeReader(connectors)
    engine = Engine(client, providers, mock=cfg.mock_tools, connected=connected, reader=reader)
    await client.catalog(engine.catalog())  # tells the app which tools this laptop can run

    stuck = local_state.get_executing()
    if stuck:  # we died while executing an approved action: never retry it
        await client.finish_action(stuck, False, "Runner stopped during execution. Check manually.")
        local_state.clear_executing()

    status = {"mode": "mock" if cfg.mock_tools else "live", "auth": cfg.auth_mode,
              "connectors": sorted(n.removeprefix("claude.ai ") for n in connected), "version": _version()}
    asyncio.create_task(heartbeat_loop(client, engine, status))
    print(f"Runner started ({status}). Polling {cfg.app_url} every {POLL_SECONDS}s. Ctrl+C to stop.")
    last_side = last_update = 0.0
    from runner import update
    while True:
        try:
            if time.monotonic() - last_update > update.CHECK_SECONDS:
                last_update = time.monotonic()
                busy = engine.current_run_id is not None or local_state.get_executing() is not None
                if await update.update_if_needed(cfg.app_url, busy):
                    os._exit(0)  # the background service starts the new code right away
            if time.monotonic() - last_side > SIDE_CHECK_SECONDS:
                last_side = time.monotonic()
                await engine.deliver_notifications()
                await engine.check_email_triggers()
                await engine.check_events()
            await engine.check_waits()
            bundle = await client.claim()
            if bundle:
                print(f"Run #{bundle.run_id}: {bundle.task.name} ({bundle.resume.kind})")
                await engine.handle(bundle)
                continue
        except Exception as e:
            print(f"poll failed: {type(e).__name__}: {e}", file=sys.stderr)
        await asyncio.sleep(POLL_SECONDS)


def main():
    p = argparse.ArgumentParser(prog="python -m runner")
    sub = p.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("pair")
    pp.add_argument("code")
    pp.add_argument("--app", default="", help="the app's address, e.g. http://10.0.0.5:8000")
    sub.add_parser("run")
    sub.add_parser("check")
    sub.add_parser("status")
    sub.add_parser("mode").add_argument("mode", choices=["live", "mock"])
    sub.add_parser("mcp")
    sub.add_parser("desktop-config").add_argument("action", choices=["add", "remove"])
    mr = sub.add_parser("mock-reply")
    mr.add_argument("thread")
    mr.add_argument("text")
    mr.add_argument("--from", dest="sender", default="Colleague")
    me = sub.add_parser("mock-email")
    me.add_argument("sender")
    me.add_argument("subject")
    me.add_argument("text")
    a = p.parse_args()
    if a.cmd == "pair":
        asyncio.run(pair(a.code, a.app))
    elif a.cmd == "status":
        cfg = config.load()
        print(f"Paired with {cfg.app_url}" if cfg.token else "Not paired")
        sys.exit(0 if cfg.token else 1)
    elif a.cmd == "mode":
        cfg = config.load()
        cfg.mock_tools = a.mode == "mock"
        config.save(cfg)
        print(f"Tools: {a.mode}")
    elif a.cmd == "mcp":
        from runner.chat_bridge import serve
        serve()
    elif a.cmd == "desktop-config":
        from runner import desktop_config
        desktop_config.add(sys.executable) if a.action == "add" else desktop_config.remove()
    elif a.cmd == "run":
        try:
            asyncio.run(run())
        except config.ConfigError as e:
            sys.exit(str(e))
    elif a.cmd == "check":
        ok = asyncio.run(check_all(config.load()))
        sys.exit(0 if ok else 1)
    elif a.cmd == "mock-reply":
        mock_post(a.thread, a.sender, a.text)
        print(f"Posted to {a.thread}. The runner will pick it up within {POLL_SECONDS}s.")
    elif a.cmd == "mock-email":
        from runner.watch import mock_email
        print(f"Email {mock_email(a.sender, a.subject, a.text)} is in the mock inbox. "
              "Email triggers pick it up at their next check.")


if __name__ == "__main__":
    main()
