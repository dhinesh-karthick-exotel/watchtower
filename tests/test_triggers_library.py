"""Triggers (schedule, webhook, new email), notifications, live reply checks, the library and run feedback."""
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import library as L, notify as N, services as S, triggers as T
from app.db import utcnow
from app.models import Account, Notification, Run, Skill, Task, Trigger, User, Workflow, WorkflowRun
from runner.watch import MockReader, mock_email, newer
from shared import protocol as P
from tests.conftest import browser, claim_and_handle, engine, pair_runner, run, set_task_tools, user
from tests.test_e2e import ASHA

RAVI = "ravi@example.com"


def save(app, email=ASHA, **f) -> Trigger:
    with app.state.Session() as db:
        t, _ = T.save(db, user(app, email), None, f)
        return t


def runs_of(app, trigger_id):
    with app.state.Session() as db:
        return db.scalars(select(Run).where(Run.trigger_id == trigger_id)).all()


# ---------- schedules ----------

def test_next_time_weekdays_skips_the_weekend(monkeypatch):
    monkeypatch.setenv("APP_TIMEZONE", "Asia/Kolkata")
    friday_after = datetime(2026, 12, 18, 5, 0)  # Fri 10:30 IST, after 09:00
    nxt = T.next_time({"every": "weekdays", "time": "09:00"}, friday_after)
    assert nxt == datetime(2026, 12, 21, 3, 30)  # Mon 09:00 IST
    assert T.next_time({"every": "daily", "time": "09:00"}, friday_after) == datetime(2026, 12, 19, 3, 30)
    assert T.next_time({"every": "weekly", "weekday": 2, "time": "09:00"}, friday_after) == datetime(2026, 12, 23, 3, 30)
    assert T.next_time({"every": "hours", "hours": 4}, friday_after) == friday_after + timedelta(hours=4)


def test_due_schedule_fires_once_for_each_account(app):
    t = save(app, target="task:1", kind="schedule", every="daily", time="09:00", each_account="1",
             in_request="Daily check", in_colleague="Priya")
    with app.state.Session() as db:
        db.get(Trigger, t.id).next_at = utcnow() - timedelta(minutes=1)
        db.commit()
        assert T.tick(db) == 1
        assert T.tick(db) == 0  # next time moved on: never fires twice
    runs = runs_of(app, t.id)
    assert sorted(r.input["account"] for r in runs) == ["Acme Corp", "Globex"]
    assert all(r.input["request"] == "Daily check" for r in runs)


def test_trigger_rules(app):
    with pytest.raises(HTTPException, match="not in your account list"):
        save(app, target="task:1", kind="schedule", every="daily", time="09:00", in_account="Initech")
    with pytest.raises(HTTPException, match="Choose one of your"):
        save(app, RAVI, target="task:1", kind="schedule", every="daily", time="09:00", in_account="Initech")
    with pytest.raises(HTTPException, match="only works for email"):
        save(app, target="task:1", kind="webhook", in_account="Acme Corp", in_request="{{email.text}}")
    with pytest.raises(HTTPException, match="Time must be"):
        save(app, target="task:1", kind="schedule", every="daily", time="9am", in_account="Acme Corp")


def test_others_cannot_see_or_change_my_triggers(app):
    t = save(app, target="task:1", kind="schedule", every="daily", time="09:00", in_account="Acme Corp")
    ravi = browser(app, RAVI)
    assert ravi.post(f"/triggers/{t.id}/delete").status_code == 404
    assert ravi.post(f"/triggers/{t.id}/run-now").status_code == 404
    assert "Acme Corp" not in ravi.get("/triggers").text


# ---------- webhook ----------

def test_webhook_starts_a_run_with_body_fields(app):
    with app.state.Session() as db:
        t, secret = T.save(db, user(app, ASHA), None, {"target": "task:1", "kind": "webhook",
                                                       "in_account": "Acme Corp", "in_request": "{{webhook.text}}"})
    c = browser(app, ASHA)
    r = c.post(f"/hooks/{secret}", json={"text": "Ticket 42 escalated", "ignored-key!": "x"})
    assert r.status_code == 200 and r.json()["started"][0].startswith("/runs/")
    assert runs_of(app, t.id)[0].input["request"] == "Ticket 42 escalated"
    assert c.post("/hooks/wrong-secret", json={}).status_code == 404
    with app.state.Session() as db:
        db.get(Trigger, t.id).enabled = False
        db.commit()
    assert c.post(f"/hooks/{secret}", json={}).status_code == 404


# ---------- new email ----------

def test_email_trigger_baseline_dedupe_and_account_by_domain(app):
    with app.state.Session() as db:
        acme = db.scalar(select(Account).where(Account.name == "Acme Corp"))
        acme.email_domains = "acme.example"
        db.commit()
    t = save(app, target="task:1", kind="email", **{"from": "acme.example"}, subject="",
             in_account="{{email.account}}", in_request="{{email.text}}", in_colleague="Priya")
    client = pair_runner(app, ASHA)
    eng, _ = engine(client, [])
    mock_email("dana@acme.example", "Old", "Already in the inbox")
    run(eng.check_email_triggers())  # first check: baseline only
    assert runs_of(app, t.id) == []
    assert run(client.email_triggers()) == []  # not due again for EMAIL_CHECK_MINUTES

    with app.state.Session() as db:
        db.get(Trigger, t.id).last_checked_at = None
        db.commit()
    mock_email("dana@acme.example", "Please add 20 seats", "Can you add 20 seats from next month?")
    mock_email("someone@other.example", "Unrelated", "x")
    run(eng.check_email_triggers())
    runs = runs_of(app, t.id)
    assert len(runs) == 1
    assert runs[0].input == {"account": "Acme Corp", "request": "Can you add 20 seats from next month?",
                             "colleague": "Priya"}

    with app.state.Session() as db:  # the same email never starts a second run
        db.get(Trigger, t.id).last_checked_at = None
        db.commit()
    run(eng.check_email_triggers())
    assert len(runs_of(app, t.id)) == 1


def test_email_from_unknown_domain_is_reported_not_run(app):
    t = save(app, target="task:1", kind="email", subject="seats", **{"from": ""},
             in_account="{{email.account}}", in_request="{{email.text}}")
    with app.state.Session() as db:
        T.emails_found(db, db.get(Trigger, t.id), [])  # baseline
        T.emails_found(db, db.get(Trigger, t.id), [{"id": "x1", "from": "a@nowhere.example", "subject": "seats"}])
        assert "No account matches" in db.get(Trigger, t.id).last_error
        assert db.scalar(select(Notification).where(Notification.kind == "failed"))
    assert runs_of(app, t.id) == []


# ---------- notifications ----------

def _approval_run(app):
    set_task_tools(app, 1, {"gmail.send_message": ""})
    c = browser(app, ASHA)
    c.post("/tasks/1/run", data={"in_account": "Acme Corp", "in_request": "x", "in_colleague": "P"})
    client = pair_runner(app, ASHA)
    eng, _ = engine(client, [("tool", "gmail.send_message", {"to": "d@acme.example", "subject": "Hi", "body": "Hello"})])
    run(claim_and_handle(client, eng))
    return client, eng


def test_approval_notifies_mac_once_and_chat_when_set(app):
    client, eng = _approval_run(app)
    shown = []

    async def fake_notifier(title, body):
        shown.append(title)
    eng.notifier = fake_notifier
    run(eng.deliver_notifications())
    run(eng.deliver_notifications())
    assert len(shown) == 1 and shown[0].startswith("Approval needed")
    with app.state.Session() as db:
        u = db.get(type(user(app, ASHA)), user(app, ASHA).id)
        u.notify_chat_space = "spaces/AAA"
        db.commit()
    with app.state.Session() as db:
        N.notify(db, u.id, "failed", "Run failed: test", "boom", "/runs/1")
    run(eng.deliver_notifications())
    from runner.tools import _store
    alerts = _store("mock_outbox.json")["alerts"]
    assert alerts[-1]["space"] == "spaces/AAA" and "Run failed: test" in alerts[-1]["text"]
    assert "/runs/1" in alerts[-1]["text"]


def test_bell_page_and_badge(app):
    _approval_run(app)
    c = browser(app, ASHA)
    home = c.get("/").text
    assert 'class="count">1<' in home  # approvals badge
    assert "Approval needed" in c.get("/notifications").text
    with app.state.Session() as db:
        assert N.unread_count(db, user(app, ASHA).id) == 0
    assert "Approval needed" not in browser(app, RAVI).get("/notifications").text


def test_approvals_inbox_edits_fields(app):
    _approval_run(app)
    c = browser(app, ASHA)
    page = c.get("/approvals").text
    assert "Customer email" in page and 'name="f__subject"' in page
    with app.state.Session() as db:
        from app.models import Action
        a = db.scalar(select(Action))
    r = c.post(f"/actions/{a.id}/decide", data={"decision": "approve", "next": "/approvals", "f__to": "d@acme.example",
                                                "f__subject": "Hi Dana", "f__body": "Hello"}, follow_redirects=False)
    assert r.headers["location"] == "/approvals"
    with app.state.Session() as db:
        from app.models import Action
        assert db.get(Action, a.id).approved_payload["subject"] == "Hi Dana"
    bad = c.post(f"/actions/{a.id}/decide", data={"decision": "approve", "f__extra": "x"})
    assert bad.status_code in (400, 409)


# ---------- live replies ----------

def test_live_wait_is_checked_every_few_minutes_and_ignores_my_own_messages(app):
    c = browser(app, ASHA)
    set_task_tools(app, 1, {"wait_for_reply": ""})
    c.post("/tasks/1/run", data={"in_account": "Acme Corp", "in_request": "x", "in_colleague": "P"})
    client = pair_runner(app, ASHA)
    eng, _ = engine(client, [("tool", "wait_for_reply", {"thread": "spaces/S/threads/T", "asked": "Priya",
                                                         "deadline_hours": 24, "on_timeout": "continue"})], mock=False)

    reads = []

    class Reader(MockReader):
        async def read_thread(self, channel, thread, since_iso):
            reads.append((channel, thread))
            return [{"from": "Asha <asha@example.com>", "text": "my own", "at": "2999-01-01T00:00:00Z"}]
    eng.reader = Reader()
    run(claim_and_handle(client, eng))
    run(eng.check_waits())
    run(eng.check_waits())  # not due yet: no second read
    assert reads == [("chat", "spaces/S/threads/T")]
    with app.state.Session() as db:
        r = db.scalar(select(Run))
        assert r.status == "waiting_reply"  # my own message is not a reply

        class Reader2(MockReader):
            async def read_thread(self, channel, thread, since_iso):
                return [{"from": "Priya", "text": "It was a holiday", "at": "2999-01-01T00:00:00+00:00"}]
        r.wait = {**r.wait, "checked_iso": (utcnow() - timedelta(minutes=6)).isoformat()}
        db.commit()
    eng.reader = Reader2()
    run(eng.check_waits())
    with app.state.Session() as db:
        r = db.scalar(select(Run))
        assert r.status == "queued" and r.resume["reply_text"] == "Priya: It was a holiday"


def test_newer_handles_time_formats():
    assert newer("2026-12-17T10:00:00Z", "2026-12-17T09:00:00")
    assert newer("2026-12-17T15:00:00+05:30", "2026-12-17T09:00:00")
    assert not newer("2026-12-17T14:00:00+05:30", "2026-12-17T09:00:00")
    assert newer("yesterday", "2026-12-17T09:00:00")


# ---------- library ----------

def test_publish_copy_rate_and_stats(app):
    with app.state.Session() as db:
        asha = user(app, ASHA)
        sk = Skill(owner_id=asha.id, name="Polite emails", when_to_use="always", steps="be kind", examples="")
        db.add(sk)
        db.flush()
        db.get(Task, 1).skill_ids = [sk.id]
        db.commit()
    a = browser(app, ASHA)
    r = a.post("/library/publish", data={"kind": "task", "source_id": 1}, follow_redirects=False)
    item_id = int(r.headers["location"].rsplit("/", 1)[1])
    r = a.post("/library/publish", data={"kind": "task", "source_id": 1}, follow_redirects=False)
    assert r.headers["location"] == f"/library/{item_id}"

    ravi = browser(app, RAVI)
    assert ravi.post("/library/publish", data={"kind": "task", "source_id": 1}).status_code == 404
    assert "Customer request" in ravi.get("/library?q=customer").text
    r = ravi.post(f"/library/{item_id}/copy", follow_redirects=False)
    new_id = int(r.headers["location"].split("/")[2])
    with app.state.Session() as db:
        t = db.get(Task, new_id)
        assert t.owner_id == user(app, RAVI).id and t.copied_from == item_id and t.knowledge_ids == []
        assert db.get(Skill, t.skill_ids[0]).owner_id == user(app, RAVI).id
    ravi.post(f"/library/{item_id}/rate", data={"stars": 4})
    ravi.post(f"/library/{item_id}/comment", data={"text": "Works well"})
    page = ravi.get(f"/library/{item_id}").text
    assert "Works well" in page and "★ 4.0" in page and "v2" in page
    assert ravi.post(f"/library/{item_id}/remove").status_code == 403


def test_copy_workflow_copies_its_tasks(app):
    from app import workflows as W
    with app.state.Session() as db:
        wf = W.save(db, user(app, ASHA), None, "Flow", "", "account, request", [
            {"id": "s1", "type": "task", "name": "Do", "task_id": 1, "inputs": {"account": "{{input.account}}"},
             "tools": [], "next": "next"}])
        item = L.publish(db, user(app, ASHA), "workflow", wf.id)
        link = L.copy(db, user(app, RAVI), item)
        copy = db.get(Workflow, int(link.split("/")[2]))
        new_task = db.get(Task, copy.steps[0]["task_id"])
        assert new_task.owner_id == user(app, RAVI).id and new_task.id != 1


def test_feedback_counts_in_library_stats(app):
    with app.state.Session() as db:
        item = L.publish(db, user(app, ASHA), "task", 1)
        r = S.create_run(db, user(app, ASHA), 1, {"account": "Acme Corp", "request": "x", "colleague": "P"})
        r.status = "done"
        db.commit()
        rid = r.id
    c = browser(app, ASHA)
    c.post(f"/runs/{rid}/feedback", data={"result": "partly", "edits": "small", "minutes_saved": "15"})
    c.post(f"/runs/{rid}/feedback", data={"result": "yes", "edits": "none", "minutes_saved": "20"})  # updates
    with app.state.Session() as db:
        st = L.stats(db, db.get(type(item), item.id))
    assert st["success"] == 1.0 and st["minutes_saved"] == 20 and st["runs"] == 1


# ---------- pages ----------

def test_all_pages_render(app):
    save(app, target="task:1", kind="schedule", every="weekly", weekday="2", time="10:00", in_account="Acme Corp")
    c = browser(app, ASHA)
    for url in ["/", "/approvals", "/approvals?show=proposals", "/approvals?show=decided", "/runs", "/runs?status=done",
                "/tasks", "/workflows", "/triggers", "/triggers?edit=1", "/library", "/notifications", "/settings",
                "/skills", "/knowledge", "/admin", "/admin/users/1"]:
        r = c.get(url)
        assert r.status_code == 200, (url, r.text[:300])
    assert c.post("/settings/notifications", data={"notify_chat_space": "not a space"},
                  follow_redirects=False).headers["location"].startswith("/settings?error")
    r = c.post("/settings/notifications", data={"notify_mac": "1", "notify_chat_space": "spaces/ABC"})
    assert "✓ Saved" in r.text and 'value="spaces/ABC"' in r.text


# ---------- examples ----------

def test_examples_install_once_and_run(app):
    from app.examples import install
    from app.models import LibraryItem
    with app.state.Session() as db:
        added = install(db)
        assert "workflow: Customer request" in added and len(added) == 4 + 4 + 3
        assert install(db) == []
        assert db.scalar(select(LibraryItem).where(LibraryItem.name == "Deal risk summary"))
        assert len(db.scalars(select(LibraryItem)).all()) == 5 + 3
        wf = db.scalar(select(Workflow).where(Workflow.name == "Daily account health"))
    # Globex is low risk: the workflow ends after the condition.
    c = browser(app, ASHA)
    r = c.post(f"/workflows/{wf.id}/start", data={"in_account": "Globex"}, follow_redirects=False)
    wr_id = int(r.headers["location"].rsplit("/", 1)[1])
    client = pair_runner(app, ASHA)
    eng, _ = engine(client, [])
    from runner.engine import Engine  # noqa: F401
    bundle = run(client.claim())
    run(eng.handle(bundle))  # the risk-score tool step (a one-tool run on the fake provider)
    with app.state.Session() as db:
        wr = db.get(WorkflowRun, wr_id)
        assert wr.results["risk"]["status"] in ("done", "running", "failed")


def test_risk_score_is_deterministic():
    from runner.tools import risk_score
    a = run(risk_score({"account": "Initech"}))
    assert a == run(risk_score({"account": "Initech"}))
    assert a["level"] == "high" and sum(r["points"] for r in a["reasons"]) == a["score"]
    assert run(risk_score({"account": "Globex"}))["level"] == "low"


def test_live_timeout_with_remind_asks_the_agent_for_one_reminder(app):
    c = browser(app, ASHA)
    set_task_tools(app, 1, {"wait_for_reply": "", "chat.send_message": "auto"})
    c.post("/tasks/1/run", data={"in_account": "Acme Corp", "in_request": "x", "in_colleague": "P"})
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [
        ("tool", "wait_for_reply", {"thread": "spaces/S/threads/T", "asked": "Priya", "deadline_hours": 1,
                                    "on_timeout": "remind"}),
        ("final", "Reminded and moved on.")], mock=False, connected={"claude.ai Exotel Google Chat MCP"})

    class Silent(MockReader):
        async def read_thread(self, channel, thread, since_iso):
            return []
    eng.reader = Silent()
    run(claim_and_handle(client, eng))
    with app.state.Session() as db:
        r = db.scalar(select(Run))
        r.wait = {**r.wait, "deadline_iso": (utcnow() - timedelta(minutes=1)).isoformat()}
        db.commit()
    run(eng.check_waits())
    with app.state.Session() as db:
        r = db.scalar(select(Run))
        assert r.status == "queued" and r.resume["timed_out"] and r.resume["remind"]
        assert db.scalar(select(Notification).where(Notification.kind == "no_reply"))
    run(claim_and_handle(client, eng))
    assert "Send ONE short, polite reminder" in fake.inputs[-1]


def test_browser_gets_a_readable_error_page_and_programs_get_json(app):
    c = browser(app, ASHA)
    r = c.post("/tasks/1/run", data={"in_account": "Initech", "in_request": "x"}, headers={"accept": "text/html"})
    assert r.status_code == 403 and "not in your account list" in r.text and "Go back" in r.text
    assert c.get("/library/999", headers={"accept": "text/html"}).status_code == 404
    r = c.post("/tasks/1/run", data={"in_account": "Initech", "in_request": "x"})
    assert r.json()["detail"].endswith("not in your account list")
    out = TestClient(app).get("/", headers={"accept": "text/html"}, follow_redirects=False)
    assert out.status_code == 303 and out.headers["location"] == "/login"  # not signed in: still a redirect


def test_a_task_with_an_account_field_needs_an_account(app):
    from tests.conftest import add_user
    add_user(app, "new@example.com", "New", [])
    with app.state.Session() as db:
        db.add(Task(owner_id=user(app, "new@example.com").id, name="T", mode="agent", input_fields=["account", "x"],
                    tool_levels={}, skill_ids=[], knowledge_ids=[]))
        db.commit()
        tid = db.scalar(select(Task.id).where(Task.name == "T"))
    c = browser(app, "new@example.com")
    page = c.get("/tasks").text
    assert "No accounts yet" in page and "<select name=\"in_account\">" not in page
    assert "isn't set up yet" in page
    r = c.post(f"/tasks/{tid}/run", data={"in_x": "1"})
    assert r.status_code == 400 and "no accounts yet" in r.json()["detail"]
    a = browser(app, ASHA)
    r = a.post("/tasks/1/run", data={"in_account": "", "in_request": "x"})
    assert r.status_code == 400 and r.json()["detail"] == "Choose an account"


def test_run_bar_picks_task_and_workflow_from_dropdowns(app):
    from app.examples import install
    from app.models import WorkflowRun
    with app.state.Session() as db:
        install(db)
    c = browser(app, ASHA)
    page = c.get("/tasks").text
    assert 'id="runbar"' in page and 'name="id"' in page and "Your tasks" in page and "Never run" in page
    r = c.post("/tasks/run", data={"id": "1", "in_account": "acme corp", "in_request": "x"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/runs/")
    with app.state.Session() as db:
        run = db.scalar(select(Run).order_by(Run.id.desc()))
        assert run.task_id == 1 and run.input["account"] == "Acme Corp"  # loose name, stored as in the list
    assert f'href="/runs/{run.id}"' in c.get("/tasks").text  # the row links to its last run
    assert c.post("/tasks/run", data={"in_account": "Acme Corp"}).status_code == 400
    wf_page = c.get("/workflows").text
    assert "Run a workflow" in wf_page and "Your workflows" in wf_page
    with app.state.Session() as db:
        from app.models import Workflow
        wf = db.scalar(select(Workflow).where(Workflow.name == "Customer request"))
    r = c.post("/workflows/run", data={"id": str(wf.id), "in_account": "Acme Corp", "in_request": "seats"},
               follow_redirects=False)
    assert r.headers["location"].startswith("/workflow-runs/")
    ravi = browser(app, "ravi@example.com")
    assert ravi.post("/workflows/run", data={"id": str(wf.id), "in_account": "Initech"}).status_code == 404
    assert ravi.post("/tasks/run", data={"id": "1", "in_account": "Initech"}).status_code == 404


def test_run_bar_all_my_accounts_starts_one_run_per_account(app):
    from app.models import Account, Workflow, WorkflowRun
    c = browser(app, "asha@example.com")
    with app.state.Session() as db:
        asha = db.scalar(select(User).where(User.email == "asha@example.com"))
        mine = sorted(a.name for a in db.scalars(select(Account).where(Account.user_id == asha.id)))
        before = db.scalar(select(func.count(Run.id)))
    assert len(mine) > 1
    assert f"All my accounts ({len(mine)})" in c.get("/tasks").text
    r = c.post("/tasks/run", data={"id": 1, "in_account": "__all__", "in_request": "health check"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/runs"
    with app.state.Session() as db:
        new = db.scalars(select(Run).where(Run.id > before).order_by(Run.id)).all()
        assert sorted(x.input["account"] for x in new) == mine
        assert all(x.owner_id == asha.id and x.input["request"] == "health check" for x in new)

    # Workflows too
    with app.state.Session() as db:
        wf = Workflow(owner_id=asha.id, name="Check", steps=[{"id": "s1", "type": "task", "name": "s1", "task_id": 1,
                                                                      "inputs": {"account": "{{account}}"}, "tools": [], "next": "next"}],
                      input_fields=["account"])
        db.add(wf)
        db.commit()
        wf_id = wf.id
    r = c.post("/workflows/run", data={"id": wf_id, "in_account": "__all__"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/workflows#recent"
    with app.state.Session() as db:
        assert sorted(w.input["account"] for w in db.scalars(select(WorkflowRun).where(
            WorkflowRun.workflow_id == wf_id))) == mine


def test_saved_auto_levels_become_approval(app):
    from app.main import drop_auto_level
    from app.models import ToolDefault
    with app.state.Session() as db:
        asha = db.scalar(select(User).where(User.email == "asha@example.com"))
        db.merge(ToolDefault(user_id=asha.id, tool="chat.send_message", level="auto"))
        t = db.get(Task, 1)
        t.tool_levels = {**t.tool_levels, "jira.add_comment": "auto"}
        db.commit()
    drop_auto_level(app.state.Session)
    with app.state.Session() as db:
        assert db.get(ToolDefault, (asha.id, "chat.send_message")).level == "approval"
        assert db.get(Task, 1).tool_levels["jira.add_comment"] == "approval"


def test_editors_save_the_automatic_switch_and_lists_warn(app):
    c = browser(app, "asha@example.com")
    with app.state.Session() as db:
        t = db.get(Task, 1)
        form = {"task_id": "1", "name": t.name, "goal": t.goal, "tools": list(t.tool_levels), "auto_actions": "on"}
    assert c.post("/tasks/save", data=form, follow_redirects=False).status_code == 303
    with app.state.Session() as db:
        assert db.get(Task, 1).auto_actions is True
    assert "⚠ Automatic" in c.get("/tasks").text and "Warning: with Automatic on" in c.get("/tasks/1/edit").text
    form.pop("auto_actions")
    c.post("/tasks/save", data=form)
    with app.state.Session() as db:
        assert db.get(Task, 1).auto_actions is False
