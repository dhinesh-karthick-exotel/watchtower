"""Workflows: steps in order, tools narrowed per step, earlier outputs used later, approvals, waits, safety."""
import json
from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import workflows as W
from app.db import utcnow
from app.models import Action, Run, Task, Workflow, WorkflowRun
from tests.conftest import browser, claim_and_handle, engine, pair_runner, run, set_task_tools, user
from tests.test_e2e import ASHA, EMAIL

RAVI = "ravi@example.com"
TASK_TOOLS = {"sf.get_account": "", "sf.list_contacts": "", "platform.get_usage_trend": "", "gmail.send_message": ""}


def make_wf(app, steps, fields="account, request", email=ASHA, name="Renewal check"):
    with app.state.Session() as db:
        wf = W.save(db, user(app, email), None, name, "", fields, steps)
        return wf.id


def start(app, wf_id, email=ASHA, **inputs):
    c = browser(app, email)
    r = c.post(f"/workflows/{wf_id}/start", data={f"in_{k}": v for k, v in inputs.items()}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return c, int(r.headers["location"].rsplit("/", 1)[1])


def wrun(app, wr_id) -> WorkflowRun:
    with app.state.Session() as db:
        return db.get(WorkflowRun, wr_id)


def step_run(app, wr_id, step_id) -> Run:
    with app.state.Session() as db:
        return db.scalar(select(Run).where(Run.workflow_run_id == wr_id, Run.step_id == step_id))


def task_step(sid, inputs, tools=(), nxt="next", name=None):
    return {"id": sid, "type": "task", "name": name or sid, "task_id": 1, "inputs": inputs, "tools": list(tools),
            "next": nxt}


@pytest.fixture
def asha_tools(app):
    set_task_tools(app, 1, TASK_TOOLS)


# ---------- a full workflow ----------

def test_task_condition_approval_task_passes_outputs_along(app, asha_tools):
    wf = make_wf(app, [
        task_step("s1", {"account": "{{input.account}}", "request": "{{input.request}}"},
                  tools=["sf.get_account", "platform.get_usage_trend"], name="Research"),
        {"id": "s2", "type": "condition", "left": "{{steps.s1.output}}", "op": "contains", "right": "risk",
         "then": "next", "otherwise": "end"},
        {"id": "s3", "type": "approval", "message": "Email {{input.account}} about: {{steps.s1.output}}"},
        task_step("s4", {"account": "{{input.account}}", "request": "Write to them. Findings: {{steps.s1.output}}"},
                  tools=["gmail.send_message"], name="Email"),
    ])
    client = pair_runner(app, ASHA)
    c, wr_id = start(app, wf, account="Acme Corp", request="Check renewal")
    assert wrun(app, wr_id).status == "waiting_step"

    eng1, fake1 = engine(client, [("tool", "sf.list_contacts", {"account": "Acme Corp"}),
                                  ("tool", "sf.get_account", {"account": "Acme Corp"}),
                                  ("final", "Usage down 36%: renewal risk")])
    run(claim_and_handle(client, eng1))
    # only the step's tools were offered; the task's other tools were denied
    assert sorted(fake1.offered[0]) == ["platform.get_usage_trend", "sf.get_account", "update_summary"]
    assert fake1.tool_results[0][1].startswith("DENIED")
    assert '"request": "Check renewal"' in fake1.inputs[0] or "Check renewal" in fake1.inputs[0]

    wr = wrun(app, wr_id)
    assert wr.status == "waiting_approval" and wr.results["s2"]["output"] == "yes"
    assert wr.results["s3"]["message"] == "Email Acme Corp about: Usage down 36%: renewal risk"
    assert step_run(app, wr_id, "s4") is None  # nothing runs before approval

    c.post(f"/workflow-runs/{wr_id}/decide", data={"decision": "approve", "comment": "go"})
    s4 = step_run(app, wr_id, "s4")
    assert s4.input["request"] == "Write to them. Findings: Usage down 36%: renewal risk"
    eng2, fake2 = engine(client, [("tool", "gmail.send_message", EMAIL), ("final", "sent")])
    run(claim_and_handle(client, eng2))
    assert sorted(fake2.offered[0]) == ["gmail.send_message", "update_summary"]
    # the customer email inside the workflow still needs its own approval
    assert step_run(app, wr_id, "s4").status == "waiting_approval"
    assert wrun(app, wr_id).status == "waiting_step"
    with app.state.Session() as db:
        a = db.scalar(select(Action).where(Action.run_id == s4.id))
    c.post(f"/actions/{a.id}/decide", data={"decision": "approve"})
    run(claim_and_handle(client, eng2))
    wr = wrun(app, wr_id)
    assert wr.status == "done" and wr.results["s4"]["status"] == "done" and wr.finished_at
    page = c.get(f"/workflow-runs/{wr_id}").text
    assert "Usage down 36%" in page and "approved by Asha" in page


def test_condition_no_ends_the_workflow(app, asha_tools):
    wf = make_wf(app, [task_step("s1", {"account": "{{input.account}}"}),
                       {"id": "s2", "type": "condition", "left": "{{steps.s1.output}}", "op": "contains",
                        "right": "risk", "then": "next", "otherwise": "end"},
                       task_step("s3", {"account": "{{input.account}}"})])
    client = pair_runner(app, ASHA)
    _, wr_id = start(app, wf, account="Acme Corp", request="x")
    run(claim_and_handle(client, engine(client, [("final", "All healthy")])[0]))
    wr = wrun(app, wr_id)
    assert wr.status == "done" and wr.results["s2"]["output"] == "no" and "s3" not in wr.results
    assert step_run(app, wr_id, "s3") is None


@pytest.mark.parametrize("left, op, right, expected", [
    ("Renewal RISK", "contains", "risk", True), ("abc", "not_contains", "x", True),
    ("Yes", "equals", "yes ", True), ("a", "not_equals", "a", False),
    ("1,200", "greater_than", "1000", True), ("12", "less_than", "5", False),
    ("not a number", "greater_than", "1", False), ("", "is_empty", "", True), (" x", "not_empty", "", True),
])
def test_compare(left, op, right, expected):
    assert W.compare(left, op, right) is expected


# ---------- tool steps ----------

def test_tool_step_offers_only_that_tool_with_the_rendered_input(app):
    wf = make_wf(app, [{"id": "s1", "type": "tool", "tool": "sf.get_account",
                        "input": json.dumps({"account": "{{input.account}}"})}])
    client = pair_runner(app, ASHA)
    _, wr_id = start(app, wf, account="Globex", request="")
    bundle = run(client.claim())
    assert bundle.task.model == W.TOOL_STEP_MODEL and bundle.task.mode == "simple"
    assert bundle.input == {"tool_input": {"account": "Globex"}} and list(bundle.tool_levels) == ["sf.get_account"]
    eng, fake = engine(client, [("tool", "sf.get_account", {"account": "Globex"}), ("final", "Globex: Growth plan")])
    run(eng.handle(bundle))
    assert fake.offered[0] == ["sf.get_account"]
    wr = wrun(app, wr_id)
    assert wr.status == "done" and wr.results["s1"]["output"] == {"text": "Globex: Growth plan"}
    page = browser(app, ASHA).get("/").text
    assert "Tool (sf.get_account)" in page  # the step name and its tool


def test_tool_step_write_still_needs_approval(app):
    wf = make_wf(app, [{"id": "s1", "type": "tool", "tool": "gmail.send_message", "input": EMAIL}])
    client = pair_runner(app, ASHA)
    _, wr_id = start(app, wf, account="Acme Corp", request="")
    run(claim_and_handle(client, engine(client, [("tool", "gmail.send_message", EMAIL), ("final", "x")])[0]))
    assert step_run(app, wr_id, "s1").status == "waiting_approval"


# ---------- stopping ----------

def test_reject_stops_the_workflow(app, asha_tools):
    wf = make_wf(app, [{"id": "s1", "type": "approval", "message": "Start for {{input.account}}?"},
                       task_step("s2", {"account": "{{input.account}}"})])
    c, wr_id = start(app, wf, account="Acme Corp", request="")
    assert wrun(app, wr_id).results["s1"]["message"] == "Start for Acme Corp?"
    c.post(f"/workflow-runs/{wr_id}/decide", data={"decision": "reject"})
    wr = wrun(app, wr_id)
    assert wr.status == "rejected" and step_run(app, wr_id, "s2") is None
    assert c.post(f"/workflow-runs/{wr_id}/decide", data={"decision": "approve"}).status_code == 409


def test_failed_step_fails_the_workflow(app, asha_tools):
    wf = make_wf(app, [task_step("s1", {"account": "{{input.account}}"}), task_step("s2", {})])
    client = pair_runner(app, ASHA)
    _, wr_id = start(app, wf, account="Acme Corp", request="")
    run(claim_and_handle(client, engine(client, [])[0]))  # script ends -> run failed
    wr = wrun(app, wr_id)
    assert wr.status == "failed" and "s1" in wr.error and step_run(app, wr_id, "s2") is None


def test_cancel_workflow_cancels_its_running_step(app, asha_tools):
    wf = make_wf(app, [task_step("s1", {"account": "{{input.account}}"}), task_step("s2", {})])
    c, wr_id = start(app, wf, account="Acme Corp", request="")
    c.post(f"/workflow-runs/{wr_id}/cancel")
    assert wrun(app, wr_id).status == "cancelled" and step_run(app, wr_id, "s1").status == "cancelled"
    assert step_run(app, wr_id, "s2") is None


def test_cancelling_the_step_run_ends_the_workflow(app, asha_tools):
    wf = make_wf(app, [task_step("s1", {"account": "{{input.account}}"}), task_step("s2", {})])
    c, wr_id = start(app, wf, account="Acme Corp", request="")
    c.post(f"/runs/{step_run(app, wr_id, 's1').id}/cancel")
    assert wrun(app, wr_id).status == "cancelled"


def test_wait_step_continues_after_the_time(app, asha_tools):
    wf = make_wf(app, [{"id": "s1", "type": "wait", "hours": 2}, task_step("s2", {"account": "{{input.account}}"})])
    _, wr_id = start(app, wf, account="Acme Corp", request="")
    with app.state.Session() as db:
        assert W.tick(db) == 0
        assert db.get(WorkflowRun, wr_id).status == "waiting_time"
        db.get(WorkflowRun, wr_id).resume_at = utcnow() - timedelta(seconds=1)
        db.commit()
        assert W.tick(db) == 1
    assert wrun(app, wr_id).status == "waiting_step" and step_run(app, wr_id, "s2").status == "queued"


def test_a_looping_condition_is_stopped(app):
    wf = make_wf(app, [{"id": "s1", "type": "condition", "left": "a", "op": "equals", "right": "a",
                        "then": "s1", "otherwise": "end"}])
    _, wr_id = start(app, wf, account="Acme Corp", request="")
    wr = wrun(app, wr_id)
    assert wr.status == "failed" and "looping" in wr.error


def test_running_workflow_keeps_its_steps_when_the_workflow_is_edited(app, asha_tools):
    wf = make_wf(app, [{"id": "s1", "type": "approval", "message": "old"}])
    c, wr_id = start(app, wf, account="Acme Corp", request="")
    with app.state.Session() as db:
        W.save(db, user(app, ASHA), db.get(Workflow, wf), "Renewal check", "", "account",
               [{"id": "s1", "type": "approval", "message": "new"}])
    assert wrun(app, wr_id).results["s1"]["message"] == "old"


# ---------- checks when saving and starting ----------

@pytest.mark.parametrize("steps, msg", [
    ([], "at least one step"),
    ([{"type": "nope"}], "unknown step type"),
    ([{"id": "S 1", "type": "approval", "message": "x"}], "lowercase"),
    ([{"id": "a", "type": "approval", "message": "x"}, {"id": "a", "type": "approval", "message": "y"}], "different"),
    ([{"type": "task", "task_id": 2}], "your tasks"),  # Ravi's task
    ([{"type": "task", "task_id": 1, "inputs": {"nope": "x"}}], "fields of the task"),
    ([{"type": "task", "task_id": 1, "tools": ["jira.add_comment"]}], "tools its task already has"),
    ([{"type": "tool", "tool": "wait_for_reply"}], "choose a tool"),
    ([{"type": "tool", "tool": "update_summary"}], "choose a tool"),
    ([{"type": "tool", "tool": "sf.get_account", "input": "{bad"}], "must be JSON"),
    ([{"type": "condition", "left": "x", "op": "matches"}], "comparison"),
    ([{"type": "condition", "left": "x", "op": "equals", "then": "s9"}], "not a step"),
    ([{"type": "approval", "message": " "}], "what you are approving"),
    ([{"type": "wait", "hours": 0}], "wait between"),
    ([{"type": "wait", "hours": 99999}], "wait between"),
    ([{"type": "approval", "message": "{{input.nope}}"}], "not a workflow input"),
    ([{"type": "approval", "message": "{{steps.s7.output}}"}], "is not a step"),
    ([{"type": "approval", "message": "x", "next": "s4"}], "not a step"),
])
def test_bad_workflows_are_refused(app, asha_tools, steps, msg):
    with app.state.Session() as db, pytest.raises(HTTPException) as e:
        W.save(db, user(app, ASHA), None, "W", "", "account, request", steps)
    assert msg in e.value.detail


def test_too_many_steps_refused(app):
    with app.state.Session() as db, pytest.raises(HTTPException):
        W.save(db, user(app, ASHA), None, "W", "", "", [{"type": "approval", "message": "x"}] * 31)


def test_start_checks_the_account_list(app, asha_tools):
    wf = make_wf(app, [task_step("s1", {"account": "{{input.account}}"})])
    c = browser(app, ASHA)
    assert c.post(f"/workflows/{wf}/start", data={"in_account": "Initech"}).status_code == 403
    # an account that only appears after rendering is checked too
    wf2 = make_wf(app, [task_step("s1", {"account": "Init{{input.request}}"})])
    _, wr_id = start(app, wf2, account="Acme Corp", request="ech")
    wr = wrun(app, wr_id)
    assert wr.status == "failed" and "not in your account list" in wr.error and step_run(app, wr_id, "s1") is None


def test_workflows_are_private(app, asha_tools):
    wf = make_wf(app, [{"id": "s1", "type": "approval", "message": "secret plan"}])
    _, wr_id = start(app, wf, account="Acme Corp", request="")
    r = browser(app, RAVI)
    assert r.get(f"/workflows/{wf}/edit").status_code == 404
    assert r.get(f"/workflow-runs/{wr_id}").status_code == 404
    assert r.post(f"/workflows/{wf}/start", data={}).status_code == 404
    assert r.post(f"/workflow-runs/{wr_id}/decide", data={"decision": "approve"}).status_code == 404
    assert r.post(f"/workflow-runs/{wr_id}/cancel").status_code == 404
    assert "Renewal check" not in r.get("/workflows").text
    assert wrun(app, wr_id).status == "waiting_approval"


def test_editor_saves_and_shows_errors(app, asha_tools):
    c = browser(app, ASHA)
    page = c.get("/workflows/new").text
    assert "Customer request (slice 1 demo)" in page and "sf.get_account" in page
    steps = [{"id": "s1", "type": "task", "task_id": "1", "inputs": {"account": "{{input.account}}"},
              "tools": ["sf.get_account"], "next": "next"},
             {"id": "s2", "type": "wait", "hours": "1.5"}]
    r = c.post("/workflows/save", data={"name": "Weekly", "input_fields": "account",
                                        "steps_json": json.dumps(steps)}, follow_redirects=False)
    assert r.status_code == 303
    with app.state.Session() as db:
        wf = db.scalar(select(Workflow).where(Workflow.name == "Weekly"))
        assert wf.steps[0]["task_id"] == 1 and wf.steps[1]["hours"] == 1.5
    bad = c.post("/workflows/save", data={"name": "", "steps_json": json.dumps(steps)})
    assert bad.status_code == 200 and "needs a name" in bad.text and "sf.get_account" in bad.text
    # task names are made safe inside the editor's script
    with app.state.Session() as db:
        db.get(Task, 1).name = "</script><b>x"
        db.commit()
    assert "</script><b>x" not in c.get("/workflows/new").text


# ---------- start step, event steps, situation and event checks ----------

def test_any_step_can_be_the_start(app):
    with app.state.Session() as db:
        wf = W.save(db, user(app, ASHA), None, "Start later", "", "account", [
            {"id": "s1", "type": "approval", "message": "never reached"},
            {"id": "s2", "type": "wait", "hours": 1}], start="s2")
        assert wf.start_step == "s2"
        wf_id = wf.id
    _, wr_id = start(app, wf_id, account="Acme Corp")
    assert wrun(app, wr_id).status == "waiting_time" and "s1" not in wrun(app, wr_id).results


def test_event_start_node_creates_its_trigger_and_starts_with_the_event(app):
    from app.models import Trigger
    from runner.watch import mock_event
    wf_id = make_wf(app, [
        {"id": "s1", "type": "event", "source": "jira.issue", "filter": "project = CS"},
        {"id": "s2", "type": "approval", "message": "Look at {{steps.s1.output}}"},
    ], fields="account")
    with app.state.Session() as db:
        t = db.scalar(select(Trigger).where(Trigger.target_id == wf_id, Trigger.target_type == "workflow"))
        assert t.kind == "event" and t.config["source"] == "jira.issue" and t.config["start_node"]
        assert t.inputs == {"account": "{{event.account}}"}
    client = pair_runner(app, ASHA)
    eng, _ = engine(client, [])
    mock_event("jira.issue", "CS-1 old issue", "already there")
    run(eng.check_events())  # first check only remembers what is there
    mock_event("jira.issue", "CS-2 Acme Corp IVR down", "Priority High", sender="priya@example.com")
    with app.state.Session() as db:
        db.get(Trigger, t.id).last_checked_at = None  # due again
        db.commit()
    run(eng.check_events())
    with app.state.Session() as db:
        wr = db.scalar(select(WorkflowRun).where(WorkflowRun.workflow_id == wf_id))
        assert wr.input["account"] == "Acme Corp"  # named in the issue
        assert wr.results["s1"]["output"]["title"] == "CS-2 Acme Corp IVR down"
        assert wr.status == "waiting_approval" and "CS-2" in wr.results["s2"]["message"]


def test_event_step_later_in_a_workflow_waits_for_it_or_times_out(app):
    from runner.watch import mock_event
    wf_id = make_wf(app, [
        {"id": "s1", "type": "approval", "message": "go"},
        {"id": "s2", "type": "event", "source": "sf.case", "filter": "", "timeout_hours": 24},
        {"id": "s3", "type": "wait", "hours": 1},
    ], fields="account")
    c, wr_id = start(app, wf_id, account="Acme Corp")
    c.post(f"/workflow-runs/{wr_id}/decide", data={"decision": "approve"})
    assert wrun(app, wr_id).status == "waiting_event"
    client = pair_runner(app, ASHA)
    eng, _ = engine(client, [])
    run(eng.check_events())  # baseline
    mock_event("sf.case", "Case 00009: SMS failing", "Priority P1", account="Acme Corp")
    with app.state.Session() as db:
        wr = db.get(WorkflowRun, wr_id)
        W._set(wr, "s2", checked_at=(utcnow() - timedelta(hours=1)).isoformat())
        db.commit()
    run(eng.check_events())
    wr = wrun(app, wr_id)
    assert wr.results["s2"]["output"]["account"] == "Acme Corp" and wr.status == "waiting_time"

    # A second run that never sees the event gives up after its timeout
    c, wr2 = start(app, wf_id, account="Acme Corp")
    c.post(f"/workflow-runs/{wr2}/decide", data={"decision": "approve"})
    with app.state.Session() as db:
        db.get(WorkflowRun, wr2).resume_at = utcnow() - timedelta(minutes=1)
        db.commit()
        W.tick(db)
    assert wrun(app, wr2).results["s2"]["output"] == "timed out"


@pytest.mark.parametrize("answer,branch", [("YES, the customer is angry.", "s2"), ("No. All calm.", "end")])
def test_situation_check_is_a_small_claude_run_that_answers_yes_or_no(app, answer, branch):
    wf_id = make_wf(app, [
        {"id": "s1", "type": "condition", "check": "situation", "question": "Is the customer unhappy?",
         "about": "{{input.request}}", "then": "s2", "otherwise": "end"},
        {"id": "s2", "type": "approval", "message": "Escalate"},
    ])
    client = pair_runner(app, ASHA)
    _, wr_id = start(app, wf_id, account="Acme Corp", request="We are leaving next month!")
    eng, fake = engine(client, [("final", answer)])
    bundle = run(claim_and_handle(client, eng))
    assert bundle.tool_levels == {} and "We are leaving" in fake.inputs[0]
    wr = wrun(app, wr_id)
    assert wr.results["s1"]["output"] == ("yes" if branch == "s2" else "no")
    assert wr.status == ("waiting_approval" if branch == "s2" else "done")


def test_event_check_may_only_read_that_platform(app):
    wf_id = make_wf(app, [{"id": "s1", "type": "condition", "check": "event", "platform": "Salesforce",
                           "question": "Is there an open P1 case for {{input.account}}?", "then": "end",
                           "otherwise": "end"}])
    client = pair_runner(app, ASHA)
    start(app, wf_id, account="Acme Corp", request="x")
    eng, fake = engine(client, [("final", "NO")])
    bundle = run(claim_and_handle(client, eng))
    assert set(bundle.tool_levels) and all(t.startswith("sf.") for t in bundle.tool_levels)
    assert "sf.update_case" not in bundle.tool_levels and "sf.query" in bundle.tool_levels


def test_bad_event_and_check_steps_are_refused(app):
    for steps, msg in [
        ([{"id": "s1", "type": "approval", "message": "x"}, {"id": "s2", "type": "event", "source": "schedule",
                                                              "every": "daily", "time": "09:00"}], "only start"),
        ([{"id": "s1", "type": "event", "source": "jira.issue", "filter": ""}], "JQL"),
        ([{"id": "s1", "type": "condition", "check": "event", "platform": "Nowhere", "question": "x?"}], "where to look"),
        ([{"id": "s1", "type": "condition", "check": "situation", "question": ""}], "question"),
    ]:
        with pytest.raises(HTTPException, match=msg), app.state.Session() as db:
            W.save(db, user(app, ASHA), None, "Bad", "", "account", steps)
