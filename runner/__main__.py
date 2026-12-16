"""Runner command line.

    python -m runner pair <CODE>           pair this laptop with the app (once)
    python -m runner run                   start the runner (polls every 3 seconds)
    python -m runner check                 check Claude, sf, Jira, Google and app connections
    python -m runner mock-reply <thread> <text> [--from NAME]   reply in a mock Chat thread (demo)
"""
import argparse
import asyncio
import platform
import sys

from runner import config, local_state
from runner.check_setup import check_all
from runner.client import AppClient
from runner.engine import Engine
from runner.tools import mock_post

POLL_SECONDS = 3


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


async def pair(code: str):
    cfg = config.load()
    client = AppClient(cfg.app_url)
    out = await client.pair(code, platform.node())
    cfg.token, cfg.runner_name = out.token, platform.node()
    config.save(cfg)
    print(f"Paired with {cfg.app_url} as {out.user_name}'s runner.")


async def heartbeat_loop(client: AppClient, engine: Engine, tool_status: dict):
    while True:
        try:
            await client.heartbeat(engine.current_run_id, tool_status)
        except Exception as e:
            print(f"heartbeat failed: {type(e).__name__}", file=sys.stderr)
        await asyncio.sleep(POLL_SECONDS)


async def run():
    cfg = config.load()
    if not cfg.token:
        sys.exit("Not paired yet. Create a code in the app (Settings) and run: python -m runner pair <CODE>")
    config.check_auth_mode(cfg.auth_mode)  # stops here if AUTH_MODE and the environment disagree
    connectors = await connectors_for(cfg)
    providers = build_providers(cfg, connectors)
    client = AppClient(cfg.app_url, cfg.token)
    connected = {n for n, s in connectors.items() if s.get("status") == "connected"}
    engine = Engine(client, providers, mock=cfg.mock_tools, connected=connected)
    await client.catalog(engine.catalog())  # tells the app which tools this laptop can run

    stuck = local_state.get_executing()
    if stuck:  # we died while executing an approved action: never retry it
        await client.finish_action(stuck, False, "Runner stopped during execution. Check manually.")
        local_state.clear_executing()

    status = {"mode": "mock" if cfg.mock_tools else "live", "auth": cfg.auth_mode,
              "connectors": sorted(n.removeprefix("claude.ai ") for n in connected)}
    asyncio.create_task(heartbeat_loop(client, engine, status))
    print(f"Runner started ({status}). Polling {cfg.app_url} every {POLL_SECONDS}s. Ctrl+C to stop.")
    while True:
        try:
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
    sub.add_parser("pair").add_argument("code")
    sub.add_parser("run")
    sub.add_parser("check")
    mr = sub.add_parser("mock-reply")
    mr.add_argument("thread")
    mr.add_argument("text")
    mr.add_argument("--from", dest="sender", default="Colleague")
    a = p.parse_args()
    if a.cmd == "pair":
        asyncio.run(pair(a.code))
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


if __name__ == "__main__":
    main()
