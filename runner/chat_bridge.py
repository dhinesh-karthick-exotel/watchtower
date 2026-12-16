"""`python -m runner mcp`: lets Claude on this laptop (desktop app, terminal) use Watchtower.

Claude starts this as a local MCP server and talks to it over stdin/stdout, one JSON message per line.
Each message is forwarded to the app's /mcp endpoint with this laptop's Claude token (from pairing),
and the app's answer is written back. Nothing else is ever written to stdout (it would break the protocol);
problems go to stderr. The token is read from the runner's config file and never printed.
"""
import json
import sys

import httpx

from runner import config

TIMEOUT = 60


def _error(msg_id, text: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32000, "message": text}}


def forward(http: httpx.Client, line: str) -> dict | list | None:
    """Send one message to the app; return the reply to write back (None for notifications)."""
    try:
        msg = json.loads(line)
    except json.JSONDecodeError:
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
    msg_id = msg.get("id") if isinstance(msg, dict) else None
    try:
        r = http.post("/mcp", json=msg)
    except httpx.HTTPError as e:
        return None if msg_id is None else _error(msg_id, f"Watchtower app not reachable ({type(e).__name__}). "
                                                           "Are you on the office network?")
    if r.status_code == 401:
        return None if msg_id is None else _error(msg_id, "This laptop's Watchtower connection was revoked or "
                                                           "is not paired. Run the setup command again.")
    if r.status_code == 202 or not r.content:
        return None
    try:
        return r.json()
    except ValueError:
        return None if msg_id is None else _error(msg_id, f"Unexpected answer from the app ({r.status_code})")


def serve(stdin=sys.stdin, stdout=sys.stdout, transport: httpx.BaseTransport | None = None):
    cfg = config.load()
    if not cfg.chat_token:
        print("Watchtower: this laptop is not paired (no Claude token). Run the setup command.", file=sys.stderr)
    headers = {"Authorization": f"Bearer {cfg.chat_token}"} if cfg.chat_token else {}
    with httpx.Client(base_url=cfg.app_url, headers=headers, timeout=TIMEOUT, transport=transport) as http:
        for line in stdin:
            if not line.strip():
                continue
            reply = forward(http, line)
            if reply is not None:
                stdout.write(json.dumps(reply) + "\n")
                stdout.flush()
