"""Tool picking per task, claude.ai connector tools (approved call runs exactly once), skills and knowledge."""
import httpx
import pytest
from sqlalchemy import select

from app import knowledge as K
from app.models import Action, KnowledgeSource, Skill, Task
from tests.conftest import add_user, browser, claim_and_handle, engine, pair_runner, run, set_level, set_task_tools
from tests.test_e2e import ASHA, EMAIL, get_run, start_run

GMAIL = {"claude.ai Gmail"}  # a connected claude.ai connector, as the runner discovers it


def action_of(app, run_id) -> Action:
    with app.state.Session() as db:
        return db.scalars(select(Action).where(Action.run_id == run_id).order_by(Action.id)).all()[-1]


# ---------- only the task's chosen tools ----------

def test_only_chosen_tools_are_offered_and_others_denied(app):
    set_task_tools(app, 1, {"sf.get_account": ""})
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "sf.update_opportunity", {"account": "Acme Corp", "opportunity_id": "x"}),
                                ("tool", "gmail.send_message", EMAIL),
                                ("tool", "sf.get_account", {"account": "Acme Corp"}),
                                ("final", "ok")])
    _, run_id = start_run(app)
    run(claim_and_handle(client, eng))
    assert sorted(fake.offered[0]) == ["sf.get_account", "update_summary"]
    outs = [o for _, o in fake.tool_results]
    assert outs[0].startswith("DENIED") and outs[1].startswith("DENIED") and "Acme Corp" in outs[2]
    assert get_run(app, run_id).status == "done"
    with app.state.Session() as db:
        assert db.scalar(select(Action).where(Action.run_id == run_id)) is None


def test_task_cannot_loosen_a_level(app):
    # The user's default for sending email is "approval"; a task asking for "auto" still needs approval.
    set_task_tools(app, 1, {"gmail.send_message": "auto"})
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "gmail.send_message", EMAIL), ("final", "ok")])
    _, run_id = start_run(app)
    run(claim_and_handle(client, eng))
    assert get_run(app, run_id).status == "waiting_approval"


def test_simple_mode_gets_no_wait_tool(app):
    set_task_tools(app, 1, {"sf.get_account": "", "wait_for_reply": ""}, mode="simple")
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("final", "ok")])
    start_run(app)
    run(claim_and_handle(client, eng))
    assert fake.offered[0] == ["sf.get_account"]


def test_tool_not_available_on_this_laptop_is_not_offered(app):
    # Live mode, Gmail not connected in claude.ai: the email tool is not offered even though the task chose it.
    set_task_tools(app, 1, {"gmail.send_message": "", "chat.send_message": ""})
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "gmail.send_message", EMAIL), ("final", "ok")], mock=False, connected=set())
    start_run(app)
    run(claim_and_handle(client, eng))
    assert fake.offered[0] == ["update_summary"]
    assert fake.tool_results[0][1].startswith("DENIED")


# ---------- claude.ai connector writes ----------

def test_approved_connector_call_runs_exactly_once_with_the_edited_input(app):
    set_task_tools(app, 1, {"gmail.send_message": ""})
    client = pair_runner(app, ASHA)
    edited = {**EMAIL, "subject": "Edited subject"}
    eng, fake = engine(client, [
        ("tool", "gmail.send_message", EMAIL),     # asks for approval
        ("tool", "gmail.send_message", EMAIL),     # after approval: not the approved (edited) input -> denied
        ("tool", "gmail.send_message", edited),    # exactly the approved input -> runs
        ("tool", "gmail.send_message", edited),    # trying again -> needs a new approval, does not run
        ("final", "done"),
    ], mock=False, connected=GMAIL)
    c, run_id = start_run(app)

    run(claim_and_handle(client, eng))
    a = action_of(app, run_id)
    assert a.status == "pending" and fake.connector_calls == []

    import json
    c.post(f"/actions/{a.id}/decide", data={"decision": "approve", "payload": json.dumps(edited)})
    run(claim_and_handle(client, eng))
    assert "exactly once" in fake.inputs[-1] and "Edited subject" in fake.inputs[-1]
    assert fake.connector_calls == [("gmail.send_message", edited)]
    with app.state.Session() as db:
        actions = db.scalars(select(Action).where(Action.run_id == run_id).order_by(Action.id)).all()
        assert [x.status for x in actions] == ["done", "pending"]  # the retry became a new approval request
    assert get_run(app, run_id).status == "waiting_approval"
    assert "must be exactly the approved input" in fake.tool_results[1][1]


def test_approved_connector_ticket_cannot_be_used_twice(app):
    """Even if the run is resumed twice for the same approval, the connector call happens once."""
    set_task_tools(app, 1, {"gmail.send_message": ""})
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "gmail.send_message", EMAIL), ("tool", "gmail.send_message", EMAIL),
                                ("final", "done")], mock=False, connected=GMAIL)
    c, run_id = start_run(app)
    run(claim_and_handle(client, eng))
    a = action_of(app, run_id)
    c.post(f"/actions/{a.id}/decide", data={"decision": "approve"})
    bundle = run(client.claim())
    run(eng.handle(bundle))
    assert len(fake.connector_calls) == 1
    # Replaying the same resume (e.g. a duplicate delivery) finds the action already done.
    fake.positions.clear()
    run(eng.handle(bundle))
    assert "already handled" in fake.inputs[-1]
    assert len(fake.connector_calls) == 1


def test_runner_reports_catalog_and_editor_shows_it(app):
    client = pair_runner(app, ASHA)
    eng, _ = engine(client, [], mock=False, connected=GMAIL)
    run(client.catalog(eng.catalog()))
    page = browser(app, ASHA).get("/tasks/new").text
    assert 'value="gmail.send_message"' in page and "✓ ready" in page
    assert "connect Google Chat in claude.ai" in page


def test_simple_picker_read_switch_gives_all_read_tools_and_ticked_actions(app):
    from app.models import Task
    from shared.catalog import TOOLS
    c = browser(app, ASHA)
    page = c.get("/tasks/1/edit").text
    assert 'name="read" value="Gmail"' in page and 'name="level_' not in page  # no per-tool dropdowns
    r = c.post("/tasks/save", data={"task_id": "1", "name": "Picker", "read": ["Salesforce", "Jira"],
                                    "tools": ["gmail.send_message", "wait_for_reply"]}, follow_redirects=False)
    assert r.status_code == 303
    with app.state.Session() as db:
        chosen = set(db.get(Task, 1).tool_levels)
    reads = {t.id for t in TOOLS if t.kind == "READ" and t.group in ("Salesforce", "Jira")}
    assert chosen == reads | {"gmail.send_message", "wait_for_reply"}
    assert "sf.query" in chosen and "sf.update_case" not in chosen and "gmail.search_threads" not in chosen


# ---------- task editor ----------

def make_skill(app, email, name):
    c = browser(app, email)
    r = c.post("/skills/save", data={"name": name, "when_to_use": "Customer asks about usage",
                                     "steps": "1. Check usage\n2. Explain"}, follow_redirects=False)
    assert r.status_code == 303
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_task_editor_saves_tools_skills_and_knowledge_owned_by_the_user(app):
    add_user(app, "zoe@example.com", "Zoe", ["Zeta"])
    mine, theirs = make_skill(app, ASHA, "Usage explainer"), make_skill(app, "zoe@example.com", "Zoe's secret")
    c = browser(app, ASHA)
    col = int(c.post("/knowledge", data={"name": "Product docs"}, follow_redirects=False)
              .headers["location"].rsplit("/", 1)[1])
    r = c.post("/tasks/save", data={
        "name": "Usage question", "mode": "agent", "goal": "Answer usage questions", "instructions": "Be brief",
        "input_fields": "account, question", "tools": ["sf.get_account", "knowledge.search", "gmail.send_message"],
        "level_gmail.send_message": "draft", "skills": [str(mine), str(theirs)], "knowledge": [str(col)],
        "max_turns": "15", "max_budget_usd": "0.5"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    with app.state.Session() as db:
        t = db.scalar(select(Task).where(Task.name == "Usage question"))
        assert t.tool_levels == {"sf.get_account": "", "knowledge.search": "", "gmail.send_message": "draft"}
        assert t.skill_ids == [mine]  # Zoe's skill was dropped
        assert t.knowledge_ids == [col] and t.input_fields == ["account", "question"]
        task_id = t.id

    r = c.post(f"/tasks/{task_id}/run", data={"in_account": "Acme Corp", "in_question": "why?"}, follow_redirects=False)
    bundle = run(pair_runner(app, ASHA).claim())
    # Read tools run without asking at any level except "off"; the email is limited to drafts by the task.
    assert bundle.tool_levels == {"sf.get_account": "approval", "knowledge.search": "approval",
                                  "gmail.send_message": "draft"}
    assert bundle.has_knowledge and len(bundle.task.skills) == 1
    assert "# Usage explainer" in bundle.task.skills[0] and "Zoe" not in bundle.task.skills[0]


def test_task_editor_rejects_bad_input_and_other_users_tasks(app):
    c = browser(app, ASHA)
    r = c.post("/tasks/save", data={"name": "x", "tools": ["shell.run"]})
    assert r.status_code == 200 and "Unknown tool shell.run" in r.text
    r = c.post("/tasks/save", data={"name": "x", "max_turns": "9999"})
    assert "Max turns" in r.text
    # Task 2 belongs to Ravi.
    assert c.get("/tasks/2/edit").status_code == 404
    assert c.post("/tasks/save", data={"task_id": "2", "name": "hijack"}).status_code == 404


def test_skills_are_private(app):
    sid = make_skill(app, ASHA, "Renewal prep")
    assert "Renewal prep" in browser(app, ASHA).get(f"/skills/{sid}").text
    ravi = browser(app, "ravi@example.com")
    assert ravi.get(f"/skills/{sid}").status_code == 404
    assert ravi.post("/skills/save", data={"skill_id": str(sid), "name": "x"}).status_code == 400
    assert "Renewal prep" not in ravi.get("/skills").text


# ---------- knowledge ----------

PAGE = """<html><head><title>Exotel API limits</title><script>var x=1;</script></head>
<body><nav>menu</nav><h1>Limits</h1><p>The v2 voice API allows 200 calls per second per account.</p>
<p>Older v1 keys are limited to 20 calls per second.</p></body></html>"""


@pytest.fixture
def web(app, monkeypatch):
    """A fake internet: docs.example.com is public, intranet.example.com resolves to a private address."""
    state = {"page": PAGE, "hits": 0}

    def handler(request: httpx.Request):
        state["hits"] += 1
        if request.url.path == "/moved":
            return httpx.Response(302, headers={"location": "http://intranet.example.com/secret"})
        return httpx.Response(200, text=state["page"], headers={"content-type": "text/html"})

    ips = {"docs.example.com": ["93.184.216.34"], "intranet.example.com": ["10.0.0.5"], "localhost": ["127.0.0.1"]}
    monkeypatch.setattr(K, "resolve_ips", lambda host: ips[host])
    app.state.fetch_transport = httpx.MockTransport(handler)
    return state


def new_collection(c, name="Docs") -> int:
    return int(c.post("/knowledge", data={"name": name}, follow_redirects=False).headers["location"].rsplit("/", 1)[1])


def test_upload_and_search_with_source(app):
    c = browser(app, ASHA)
    col = new_collection(c)
    r = c.post(f"/knowledge/{col}/upload", files={"file": ("pricing.md", b"# Pricing\n\nOveruse is billed at 0.5 INR "
                                                  b"per minute.\n\nRefunds take 7 days.", "text/markdown")},
               follow_redirects=False)
    assert r.status_code == 303
    page = c.get(f"/knowledge/{col}?q=overuse billed").text
    assert "pricing.md" in page and "0.5 INR" in page
    assert "No matches" in c.get(f"/knowledge/{col}?q=kubernetes").text
    r = c.post(f"/knowledge/{col}/upload", files={"file": ("deck.pptx", b"x", "application/octet-stream")})
    assert "read deck.pptx yet" in r.text


def test_add_url_refresh_and_private_addresses_blocked(app, web):
    c = browser(app, ASHA)
    col = new_collection(c)
    assert c.post(f"/knowledge/{col}/url", data={"url": "https://docs.example.com/limits"},
                  follow_redirects=False).status_code == 303
    with app.state.Session() as db:
        src = db.scalar(select(KnowledgeSource))
        assert src.title == "Exotel API limits"
        hits = K.search(db, src.collection_id and 1, [col], "calls per second v2")
        assert hits and "200 calls" in hits[0]["text"] and "var x" not in hits[0]["text"] and "menu" not in hits[0]["text"]

    for bad in ("http://intranet.example.com/x", "http://localhost:8000/admin", "file:///etc/passwd",
                "https://docs.example.com/moved"):
        assert "Could not add the link" in c.post(f"/knowledge/{col}/url", data={"url": bad}).text, bad

    web["page"] = PAGE.replace("200 calls", "500 calls")
    assert c.post(f"/knowledge/sources/{src.id}/refresh", follow_redirects=False).status_code == 303
    with app.state.Session() as db:
        assert "500 calls" in K.search(db, 1, [col], "calls per second v2")[0]["text"]
        assert db.scalar(select(KnowledgeSource).where(KnowledgeSource.id == src.id)).fetched_at > src.fetched_at


def test_knowledge_is_private_and_runner_search_is_scoped_to_the_task(app):
    asha = browser(app, ASHA)
    col = new_collection(asha, "Asha notes")
    other = new_collection(asha, "Not for this task")
    asha.post(f"/knowledge/{col}/upload", files={"file": ("acme.txt", b"Acme renewal is in March.", "text/plain")})
    asha.post(f"/knowledge/{other}/upload", files={"file": ("x.txt", b"Acme secret discount is 40%.", "text/plain")})
    ravi = browser(app, "ravi@example.com")
    assert ravi.get(f"/knowledge/{col}").status_code == 404
    assert ravi.post(f"/knowledge/{col}/upload", files={"file": ("a.txt", b"x", "text/plain")}).status_code == 404

    set_task_tools(app, 1, {"knowledge.search": ""}, knowledge_ids=[col])
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "knowledge.search", {"query": "Acme renewal discount"}), ("final", "ok")])
    start_run(app)
    run(claim_and_handle(client, eng))
    out = fake.tool_results[0][1]
    assert "Source: acme.txt" in out and "March" in out and "40%" not in out


def test_knowledge_tool_hidden_when_task_has_no_collections(app):
    set_task_tools(app, 1, {"knowledge.search": ""}, knowledge_ids=[])
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("final", "ok")])
    start_run(app)
    run(claim_and_handle(client, eng))
    assert "knowledge.search" not in fake.offered[0]


def test_chunking_keeps_paragraphs_and_limits_size():
    text = "\n\n".join(f"Paragraph {i} " + "word " * 50 for i in range(40))
    pieces = K.chunk(text)
    assert all(len(p) <= 1200 + 300 for p in pieces) and len(pieces) > 5
    assert "Paragraph 0" in pieces[0] and "Paragraph 39" in pieces[-1]


# ---------- prompt caching ----------

def test_prompt_prefix_is_identical_across_runs_and_resumes(app):
    """Prompt caching only works if the system prompt and tool list never change for a task.
    Anything that changes per run (input, notes, replies, summary) must go in messages, not the prefix."""
    from runner.engine import ToolHost
    set_task_tools(app, 1, {"sf.get_account": "", "chat.send_message": "", "wait_for_reply": ""})
    client = pair_runner(app, ASHA)
    eng, _ = engine(client, [])
    start_run(app)
    start_run(app, account="Globex")
    a, b = run(client.claim()), run(client.claim())
    b.summary = {"facts": ["something learned"], "people_asked": ["Priya"], "replies": [], "open": []}
    b.notes = ["be brief"]
    ha, hb = ToolHost(eng, a), ToolHost(eng, b)
    assert ha.system_prompt == hb.system_prompt
    assert [t.id for t in ha.tools] == [t.id for t in hb.tools]
    assert "Acme" not in ha.system_prompt and "Globex" not in hb.system_prompt
