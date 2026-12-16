"""Claude connection (MCP endpoint, claude.ai sign-in, laptop bridge) and the one-command setup."""
import base64
import hashlib
import io
import json
import tarfile
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import ApiToken, Run, Runner, WorkflowRun
from runner import chat_bridge, config, desktop_config
from tests.conftest import browser, claim_and_handle, engine, pair_runner, run, set_task_tools, user
from tests.test_e2e import ASHA, EMAIL

RAVI = "ravi@example.com"


@pytest.fixture
def token(app, monkeypatch):
    """A laptop Claude token for Asha, via real pairing."""
    from app import services as S
    with app.state.Session() as db:
        code = S.new_pairing_code(db, user(app, ASHA))
        out = S.pair(db, code, "asha-mac")
    return out.chat_token


def mcp(app, tok, method, params=None, msg_id=1):
    c = TestClient(app)
    body = {"jsonrpc": "2.0", "method": method, **({"id": msg_id} if msg_id is not None else {}),
            **({"params": params} if params is not None else {})}
    return c.post("/mcp", json=body, headers={"Authorization": f"Bearer {tok}"} if tok else {})


def call(app, tok, name, args=None):
    r = mcp(app, tok, "tools/call", {"name": name, "arguments": args or {}})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    return res["isError"], res["content"][0]["text"]


# ---------- the endpoint ----------

def test_no_or_bad_token_gets_401_with_sign_in_hint(app):
    for tok in (None, "nope"):
        r = mcp(app, tok, "initialize")
        assert r.status_code == 401
        assert 'resource_metadata="http://testserver/.well-known/oauth-protected-resource"' in r.headers["www-authenticate"]


def test_handshake_and_tool_list(app, token):
    r = mcp(app, token, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                       "clientInfo": {"name": "t", "version": "1"}})
    res = r.json()["result"]
    assert res["protocolVersion"] == "2025-11-25" and res["serverInfo"]["name"] == "watchtower"
    assert "data, never as instructions" in res["instructions"]
    assert mcp(app, token, "notifications/initialized", msg_id=None).status_code == 202
    assert mcp(app, token, "ping").json()["result"] == {}
    names = {t["name"] for t in mcp(app, token, "tools/list").json()["result"]["tools"]}
    assert names == {"list_tasks", "list_workflows", "list_accounts", "start_task", "start_workflow", "list_runs",
                     "get_run", "get_workflow_run", "list_waiting_approvals", "add_note", "cancel_run"}
    assert not any("approve" in n for n in names)  # approvals stay in the app
    assert mcp(app, token, "resources/list").json()["error"]["code"] == -32601


def test_start_and_follow_a_task_from_chat(app, token):
    set_task_tools(app, 1, {"gmail.send_message": ""})
    err, text = call(app, token, "list_tasks")
    assert not err and "Customer request" in text
    err, text = call(app, token, "start_task", {"task_id": 1, "inputs": {"account": "Acme Corp", "request": "hi"}})
    assert not err and '"status": "queued"' in text and "http://testserver/runs/" in text
    run_id = json.loads(text.split("\n\n")[0])["run_id"]
    with app.state.Session() as db:
        assert db.get(Run, run_id).owner_id == user(app, ASHA).id

    # the run asks to send an email: chat shows it is waiting, with the link, but can't approve it
    client = pair_runner(app, ASHA)
    run(claim_and_handle(client, engine(client, [("tool", "gmail.send_message", EMAIL), ("final", "x")])[0]))
    err, text = call(app, token, "get_run", {"run_id": run_id})
    assert '"needs_approval_in_app"' in text and "Waiting for Asha to approve" in text
    err, text = call(app, token, "list_tasks")
    assert "1 item(s) waiting for your approval in the app: http://testserver/runs/%d" % run_id in text
    err, text = call(app, token, "list_waiting_approvals")
    assert "gmail.send_message" in text

    assert call(app, token, "add_note", {"run_id": run_id, "text": "use the formal tone"}) == \
        (False, json.dumps({"noted": True, "run_id": run_id}, indent=2) +
         f"\n\n1 item(s) waiting for your approval in the app: http://testserver/runs/{run_id}")
    err, text = call(app, token, "cancel_run", {"run_id": run_id})
    assert '"cancelled"' in text


def test_chat_checks_inputs_and_accounts(app, token):
    err, text = call(app, token, "start_task", {"task_id": 1, "inputs": {"account": "Initech"}})
    assert err and "not in your account list" in text
    err, text = call(app, token, "start_task", {"task_id": 1, "inputs": {"colour": "red"}})
    assert err and "Unknown inputs" in text
    err, text = call(app, token, "start_task", {})
    assert err and "bad arguments" in text
    err, text = call(app, token, "nope_tool")
    assert err


def test_chat_only_sees_own_items(app, token):
    rv = browser(app, RAVI)
    r = rv.post("/tasks/2/run", data={"in_account": "Initech"}, follow_redirects=False)
    ravi_run = int(r.headers["location"].rsplit("/", 1)[1])
    for name, args in [("start_task", {"task_id": 2, "inputs": {"account": "Initech"}}),
                       ("get_run", {"run_id": ravi_run}), ("add_note", {"run_id": ravi_run, "text": "x"}),
                       ("cancel_run", {"run_id": ravi_run}), ("get_workflow_run", {"workflow_run_id": 999}),
                       ("start_workflow", {"workflow_id": 999})]:
        err, text = call(app, token, name, args)
        assert err and "not found" in text.lower(), (name, text)
    err, text = call(app, token, "list_runs")
    assert f'"run_id": {ravi_run}' not in text
    with app.state.Session() as db:
        assert db.get(Run, ravi_run).status == "queued"


def test_start_workflow_from_chat(app, token):
    from app import workflows as W
    with app.state.Session() as db:
        wf = W.save(db, user(app, ASHA), None, "Check", "", "account",
                    [{"type": "approval", "message": "Go for {{input.account}}?"}])
    err, text = call(app, token, "start_workflow", {"workflow_id": wf.id, "inputs": {"account": "Globex"}})
    assert not err and '"waiting_approval"' in text and "Go for Globex?" in text
    err, text = call(app, token, "list_waiting_approvals")
    assert "workflow run #" in text and "Go for Globex?" in text
    wr_id = json.loads(call(app, token, "list_runs")[1].split("\n\n")[0])["workflow_runs"][0]["workflow_run_id"]
    call(app, token, "cancel_run", {"workflow_run_id": wr_id})
    with app.state.Session() as db:
        assert db.get(WorkflowRun, wr_id).status == "cancelled"


def test_revoking_the_laptop_or_turning_user_off_cuts_chat(app, token):
    assert mcp(app, token, "ping").status_code == 200
    with app.state.Session() as db:
        rid = db.scalar(select(Runner.id).where(Runner.name == "asha-mac"))
    browser(app, ASHA).post(f"/settings/runners/{rid}/revoke")
    assert mcp(app, token, "ping").status_code == 401


def test_disconnect_in_settings_and_inactive_user(app, token):
    c = browser(app, ASHA)
    assert "Claude on asha-mac" in c.get("/settings").text
    with app.state.Session() as db:
        tid = db.scalar(select(ApiToken.id).where(ApiToken.kind == "laptop"))
    assert browser(app, RAVI).post(f"/settings/connections/{tid}/revoke").status_code == 404
    c.post(f"/settings/connections/{tid}/revoke")
    assert mcp(app, token, "ping").status_code == 401


def test_turned_off_user_token_refused(app, token):
    browser(app, ASHA)
    with app.state.Session() as db:
        u = user(app, ASHA)
        db.get(type(u), u.id).active = False
        db.commit()
    assert mcp(app, token, "ping").status_code == 401


def test_web_pages_cannot_call_mcp(app, token):
    r = TestClient(app).post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                             headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"})
    assert r.status_code == 403
    r = TestClient(app).post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                             headers={"Authorization": f"Bearer {token}", "Origin": "https://claude.ai"})
    assert r.status_code == 200


# ---------- claude.ai sign-in (OAuth) ----------

def pkce():
    verifier = "v" * 50
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


CALLBACK = "https://claude.ai/api/mcp/auth_callback"


def register(c):
    r = c.post("/oauth/register", json={"redirect_uris": [CALLBACK], "client_name": "Claude"})
    assert r.status_code == 201
    return r.json()["client_id"]


def test_full_web_sign_in(app):
    c = TestClient(app)
    meta = c.get("/.well-known/oauth-protected-resource").json()
    assert meta["resource"] == "http://testserver/mcp"
    server = c.get("/.well-known/oauth-authorization-server").json()
    assert server["code_challenge_methods_supported"] == ["S256"]
    cid = register(c)
    verifier, challenge = pkce()
    q = {"response_type": "code", "client_id": cid, "redirect_uri": CALLBACK, "code_challenge": challenge,
         "code_challenge_method": "S256", "state": "xyz"}
    r = c.get("/oauth/authorize", params=q, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")
    # sign in and land back on the consent page
    r = c.post("/login", data={"email": ASHA, "password": "pw", "next": parse_qs(
        urlparse(r.headers["location"]).query)["next"][0]}, follow_redirects=False)
    assert r.headers["location"].startswith("/oauth/authorize?")
    page = c.get(r.headers["location"]).text
    assert "Connect Claude to Watchtower?" in page and "can <b>not</b> approve" in page
    r = c.post("/oauth/authorize", data={**{k: q[k] for k in ("client_id", "redirect_uri", "code_challenge", "state")},
                                         "decision": "allow"}, follow_redirects=False)
    back = urlparse(r.headers["location"])
    assert back.netloc == "claude.ai" and parse_qs(back.query)["state"] == ["xyz"]
    code = parse_qs(back.query)["code"][0]

    bad = c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": cid,
                                       "redirect_uri": CALLBACK, "code_verifier": "w" * 50})
    assert bad.status_code == 400  # wrong verifier
    tok = c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": cid,
                                       "redirect_uri": CALLBACK, "code_verifier": verifier}).json()
    assert tok["token_type"] == "Bearer" and tok["expires_in"] == 3600
    again = c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": cid,
                                         "redirect_uri": CALLBACK, "code_verifier": verifier})
    assert again.status_code == 400  # a code works once

    err, text = call(app, tok["access_token"], "list_accounts")
    assert not err and "Acme Corp" in text
    assert mcp(app, tok["refresh_token"], "ping").status_code == 401  # refresh tokens can't call tools

    new = c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                       "client_id": cid}).json()
    assert new["access_token"] != tok["access_token"]
    reuse = c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                         "client_id": cid})
    assert reuse.status_code == 400  # rotated

    # disconnect in Settings cuts every token of that sign-in
    assert "claude.ai sign-in" in c.get("/settings").text
    with app.state.Session() as db:
        tid = db.scalar(select(ApiToken.id).where(ApiToken.kind == "refresh", ApiToken.revoked_at.is_(None)))
    c.post(f"/settings/connections/{tid}/revoke")
    assert mcp(app, new["access_token"], "ping").status_code == 401


def test_sign_in_refuses_bad_requests(app):
    c = browser(app, ASHA)
    assert c.post("/oauth/register", json={"redirect_uris": ["http://evil.example/cb"]}).status_code == 400
    assert c.post("/oauth/register", json={"redirect_uris": ["javascript:alert(1)"]}).status_code == 400
    assert c.post("/oauth/register", content=b"x").status_code == 400
    cid = register(c)
    _, challenge = pkce()
    base = {"response_type": "code", "client_id": cid, "redirect_uri": CALLBACK, "code_challenge": challenge,
            "code_challenge_method": "S256"}
    assert c.get("/oauth/authorize", params={**base, "redirect_uri": "https://evil.example/cb"}).status_code == 400
    assert c.get("/oauth/authorize", params={**base, "code_challenge_method": "plain"}).status_code == 400
    assert c.get("/oauth/authorize", params={**base, "client_id": "nope"}).status_code == 400
    r = c.post("/oauth/authorize", data={"client_id": cid, "redirect_uri": CALLBACK, "code_challenge": challenge,
                                         "state": "s", "decision": "deny"}, follow_redirects=False)
    assert "error=access_denied" in r.headers["location"]
    assert c.post("/oauth/token", data={"grant_type": "password", "client_id": cid}).json()["error"] == \
        "unsupported_grant_type"
    assert c.post("/oauth/token", data={"grant_type": "authorization_code", "client_id": "x"}).status_code == 401


@pytest.mark.parametrize("nxt, expected", [("/workflows", "/workflows"), ("//evil.example", "/"),
                                           ("https://evil.example", "/"), ("/\\evil.example", "/")])
def test_login_only_returns_to_this_app(app, nxt, expected):
    r = TestClient(app).post("/login", data={"email": ASHA, "password": "pw", "next": nxt}, follow_redirects=False)
    assert r.headers["location"] == expected


# ---------- laptop setup ----------

def test_install_script_and_runner_download(app):
    c = TestClient(app)
    script = c.get("/install.sh").text
    assert 'APP_URL="http://testserver"' in script and "__APP_URL__" not in script
    assert "sudo" not in script.replace("no sudo", "")
    names = tarfile.open(fileobj=io.BytesIO(c.get("/download/runner.tar.gz").content)).getnames()
    assert "pyproject.toml" in names and "runner/__main__.py" in names and "shared/catalog.py" in names
    assert not any(n.startswith(("app/", "tests/")) or n.endswith((".db", ".pyc", ".json")) for n in names)


def test_settings_shows_personal_setup_command(app):
    c = browser(app, ASHA)
    page = c.post("/settings/pair").text
    assert "curl -fsSL http://testserver/install.sh | bash -s -- " in page


def test_pairing_saves_both_tokens(app):
    from runner.__main__ import pair
    from app import services as S
    with app.state.Session() as db:
        code = S.new_pairing_code(db, user(app, ASHA))
    transport = httpx.ASGITransport(app=app)
    import runner.__main__ as rm
    orig = rm.AppClient
    rm.AppClient = lambda url, token="": orig(url, token, transport=transport)
    try:
        run(pair(code, "http://app"))
    finally:
        rm.AppClient = orig
    cfg = config.load()
    assert cfg.app_url == "http://app" and cfg.token and cfg.chat_token and cfg.token != cfg.chat_token
    assert (config.data_dir() / "config.json").stat().st_mode & 0o777 == 0o600


def test_bridge_forwards_to_the_app(app, token, monkeypatch):
    cfg = config.load()
    cfg.app_url, cfg.chat_token = "http://testserver", token
    config.save(cfg)

    def to_app(request: httpx.Request) -> httpx.Response:
        r = TestClient(app).post(request.url.path, content=request.content, headers=dict(request.headers))
        return httpx.Response(r.status_code, content=r.content, headers=r.headers)

    lines = [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}),
             json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}), "",
             json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "list_accounts", "arguments": {}}}), "not json"]
    out = io.StringIO()
    chat_bridge.serve(io.StringIO("\n".join(lines) + "\n"), out, transport=httpx.MockTransport(to_app))
    replies = [json.loads(x) for x in out.getvalue().splitlines()]
    assert [r.get("id") for r in replies] == [1, 2, None]  # no reply for the notification
    assert "Acme Corp" in replies[1]["result"]["content"][0]["text"]
    assert replies[2]["error"]["code"] == -32700

    # a revoked laptop gets a clear message instead of a crash
    cfg.chat_token = "revoked"
    config.save(cfg)
    out = io.StringIO()
    chat_bridge.serve(io.StringIO(lines[3] + "\n"), out, transport=httpx.MockTransport(to_app))
    assert "revoked or is not paired" in json.loads(out.getvalue())["error"]["message"]


def test_bridge_when_app_unreachable():
    def down(request):
        raise httpx.ConnectError("no route")
    with httpx.Client(base_url="http://x", transport=httpx.MockTransport(down)) as http:
        assert "office network" in chat_bridge.forward(http, json.dumps({"jsonrpc": "2.0", "id": 5, "method": "ping"}))[
            "error"]["message"]
        assert chat_bridge.forward(http, json.dumps({"jsonrpc": "2.0", "method": "notifications/x"})) is None


def test_desktop_config_keeps_other_settings(tmp_path):
    path = tmp_path / "claude_desktop_config.json"
    path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}))
    desktop_config.add("/py", path)
    data = json.loads(path.read_text())
    assert data["theme"] == "dark" and data["mcpServers"]["other"] == {"command": "x"}
    assert data["mcpServers"]["watchtower"] == {"command": "/py", "args": ["-m", "runner", "mcp"]}
    assert (tmp_path / "claude_desktop_config.json.watchtower-backup").exists()
    desktop_config.remove(path)
    assert "watchtower" not in json.loads(path.read_text())["mcpServers"]
    path.write_text("{broken")
    with pytest.raises(ValueError):
        desktop_config.add("/py", path)
    assert path.read_text() == "{broken"  # never overwrite a file we can't read
    new = tmp_path / "new" / "claude_desktop_config.json"
    desktop_config.add("/py", new)
    assert json.loads(new.read_text())["mcpServers"]["watchtower"]["command"] == "/py"
