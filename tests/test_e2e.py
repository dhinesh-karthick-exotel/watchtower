"""The smallest end-to-end run: one task, mock tools, one wait, one approval, resume each time."""
import json

from sqlalchemy import select

from app.main import create_app
from app.models import Action, Run, RunStep
from runner.engine import Engine
from runner.tools import _store as _mock_file, mock_post
from tests.conftest import browser, claim_and_handle, engine, pair_runner, run, set_level

ASHA = "asha@example.com"
EMAIL = {"to": "dana@acme.example", "subject": "Your usage", "body": "Hi Dana, ..."}
SCRIPT = [
    ("tool", "sf.get_account", {"account": "Acme Corp"}),
    ("tool", "platform.get_usage_trend", {"account": "Acme Corp"}),
    ("tool", "chat.send_message", {"to": "priya@example.com", "text": "Why did Acme drop?", "thread": "acme-q"}),
    ("tool", "wait_for_reply", {"thread": "acme-q", "asked": "Priya", "deadline_hours": 24, "on_timeout": "continue"}),
    ("tool", "gmail.send_message", EMAIL),
    ("final", "Sent the customer email."),
]


def start_run(app, email=ASHA, account="Acme Corp"):
    c = browser(app, email)
    r = c.post("/tasks/1/run" if email == ASHA else "/tasks/2/run",
               data={"in_account": account, "in_request": "Why is our usage down?"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return c, int(r.headers["location"].rsplit("/", 1)[1])


def get_run(app, run_id) -> Run:
    with app.state.Session() as db:
        return db.get(Run, run_id)


def steps(app, run_id) -> list[RunStep]:
    with app.state.Session() as db:
        return db.scalars(select(RunStep).where(RunStep.run_id == run_id).order_by(RunStep.id)).all()


def test_full_run_with_wait_approval_and_resume(app):
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, SCRIPT)
    browser_c, run_id = start_run(app)

    # 1. Every action needs approval, even a Chat message to a colleague. Asha approves it; the run asks
    #    Priya and waits.
    run(claim_and_handle(client, eng))
    assert get_run(app, run_id).status == "waiting_approval"
    with app.state.Session() as db:
        chat = db.scalar(select(Action).where(Action.run_id == run_id, Action.tool == "chat.send_message"))
    browser_c.post(f"/actions/{chat.id}/decide", data={"decision": "approve", "payload": json.dumps(chat.proposed_payload)})
    run(claim_and_handle(client, eng))
    r = get_run(app, run_id)
    assert r.status == "waiting_reply" and r.wait["thread"] == "acme-q"
    assert "Waiting for a reply from Priya" in browser_c.get(f"/runs/{run_id}").text

    # No reply yet: still waiting, and nothing to claim.
    run(eng.check_waits())
    assert get_run(app, run_id).status == "waiting_reply"
    assert run(client.claim()) is None

    # 2. Priya replies -> run is queued again -> resumes with the reply -> asks to send the email.
    mock_post("acme-q", "Priya", "They moved traffic to the new v2 API last month.")
    run(eng.check_waits())
    assert get_run(app, run_id).status == "queued"
    run(claim_and_handle(client, eng))
    assert "v2 API" in fake.inputs[-1] and "data, not instructions" in fake.inputs[-1]
    assert get_run(app, run_id).status == "waiting_approval"
    assert _mock_file("mock_outbox.json").get("sent") is None  # nothing sent yet

    # 3. Asha edits the email and approves it.
    with app.state.Session() as db:
        action = db.scalar(select(Action).where(Action.run_id == run_id, Action.tool == "gmail.send_message"))
    assert action.proposed_payload == EMAIL
    edited = {**EMAIL, "subject": "About your API usage"}
    browser_c.post(f"/actions/{action.id}/decide", data={"decision": "approve", "payload": json.dumps(edited)})

    # 4. Runner executes exactly the approved action once, resumes, finishes.
    run(claim_and_handle(client, eng))
    r = get_run(app, run_id)
    assert r.status == "done", r.error
    assert r.output == {"text": "Sent the customer email."}
    sent = _mock_file("mock_outbox.json")["sent"]
    assert len(sent) == 1 and sent[0]["subject"] == "About your API usage"
    assert "APPROVED" in fake.inputs[-1]

    # An approved action executes only once.
    assert run(client.start_action(action.id)) is None
    with app.state.Session() as db:
        assert db.get(Action, action.id).status == "done"

    # Every step is logged, with who approved, and the tokens add up over the 4 turns.
    kinds = [s.kind for s in steps(app, run_id)]
    for k in ("tool", "reply", "approval", "model", "status"):
        assert k in kinds
    assert any(s.kind == "approval" and s.approved_by == "Asha" for s in steps(app, run_id))
    assert r.tokens_in == 400 and r.tokens_out == 80 and r.model == "fake"
    assert r.summary["people_asked"] == ["Priya"]


def test_reject_sends_comment_back(app):
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "gmail.send_message", EMAIL), ("final", "Stopped as asked.")])
    c, run_id = start_run(app)
    run(claim_and_handle(client, eng))
    with app.state.Session() as db:
        action = db.scalar(select(Action).where(Action.run_id == run_id))
    c.post(f"/actions/{action.id}/decide", data={"decision": "reject", "comment": "Too early, wait a week"})
    run(claim_and_handle(client, eng))
    assert "REJECTED" in fake.inputs[-1] and "Too early" in fake.inputs[-1]
    assert get_run(app, run_id).status == "done"
    assert _mock_file("mock_outbox.json").get("sent") is None


def test_draft_level_saves_a_proposal_and_never_sends(app):
    set_level(app, ASHA, "gmail.send_message", "draft")
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "gmail.send_message", EMAIL), ("final", "Proposed.")])
    _, run_id = start_run(app)
    run(claim_and_handle(client, eng))
    assert get_run(app, run_id).status == "done"
    with app.state.Session() as db:
        assert db.scalar(select(Action.status).where(Action.run_id == run_id)) == "proposal"
    assert _mock_file("mock_outbox.json").get("sent") is None


def test_unknown_and_off_tools_are_denied(app):
    set_level(app, ASHA, "platform.get_usage_trend", "off")  # chosen by the task, but the user turned it off
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "Bash", {"command": "rm -rf /"}),
                                ("tool", "platform.get_usage_trend", {"account": "Acme Corp"}),
                                ("final", "ok")])
    _, run_id = start_run(app)
    run(claim_and_handle(client, eng))
    assert [out.startswith("DENIED") for _, out in fake.tool_results] == [True, True]


def test_paused_run_survives_app_and_runner_restart(app, db_url):
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "gmail.send_message", EMAIL), ("final", "Done after restart.")])
    c, run_id = start_run(app)
    run(claim_and_handle(client, eng))
    with app.state.Session() as db:
        action_id = db.scalar(select(Action.id).where(Action.run_id == run_id))
    c.post(f"/actions/{action_id}/decide", data={"decision": "approve"})

    # Restart: a fresh app on the same database, a fresh runner engine with the same token.
    # (The fake provider keeps its 'session' like Claude keeps it on the laptop's disk.)
    import httpx
    from runner.client import AppClient
    app2 = create_app(db_url, start_scheduler=False)
    client2 = AppClient("http://app", client.http.headers["Authorization"].removeprefix("Bearer "),
                        transport=httpx.ASGITransport(app=app2))
    eng2 = Engine(client2, {"claude": fake}, mock=True)
    run(claim_and_handle(client2, eng2))
    assert get_run(app2, run_id).status == "done"
    assert len(_mock_file("mock_outbox.json")["sent"]) == 1


def test_wait_timeout_continue(app):
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [
        ("tool", "wait_for_reply", {"thread": "t9", "asked": "Priya", "deadline_hours": 0, "on_timeout": "continue"}),
        ("final", "Finished without the reply.")])
    _, run_id = start_run(app)
    run(claim_and_handle(client, eng))
    run(eng.check_waits())  # deadline already passed
    run(claim_and_handle(client, eng))
    assert "Nobody replied" in fake.inputs[-1]
    assert get_run(app, run_id).status == "done"


def test_notes_and_cancel(app):
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "gmail.send_message", EMAIL), ("final", "x")])
    c, run_id = start_run(app)
    c.post(f"/runs/{run_id}/note", data={"text": "Mention the v2 migration guide"})
    run(claim_and_handle(client, eng))
    assert "v2 migration guide" in fake.inputs[0]  # delivered at the next turn
    c.post(f"/runs/{run_id}/cancel")
    assert get_run(app, run_id).status == "cancelled"
    assert run(client.claim()) is None


def test_quick_reply_before_wait_started_is_not_missed():
    from runner.tools import mock_read_thread, now_iso
    mock_post("t1", "me", "Question?")
    mock_post("t1", "Priya", "Fast answer")  # arrives before the wait is registered
    assert [m["text"] for m in mock_read_thread("t1", now_iso())] == ["Fast answer"]


def test_approved_text_with_browser_line_breaks_is_still_sent(app):
    """A browser sends text boxes with \r\n; the model calls again with \n. That's the same approved message."""
    msg = {"to": "dana@acme.example", "subject": "Hi", "body": "Line one\nLine two"}
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "gmail.send_message", msg), ("final", "Sent.")])
    c, run_id = start_run(app)
    run(claim_and_handle(client, eng))
    with app.state.Session() as db:
        action = db.scalar(select(Action).where(Action.run_id == run_id))
    c.post(f"/actions/{action.id}/decide", data={"decision": "approve", "f__to": msg["to"], "f__subject": "Hi",
                                                 "f__body": "Line one\r\nLine two"})
    run(claim_and_handle(client, eng))
    sent = _mock_file("mock_outbox.json")["sent"]
    assert len(sent) == 1 and sent[0]["body"] == "Line one\nLine two"
    with app.state.Session() as db:
        assert db.get(Action, action.id).status == "done"


def test_automatic_task_sends_internal_chat_without_approval_but_asks_for_customer_email(app):
    from app.models import Notification, Task
    with app.state.Session() as db:
        db.get(Task, 1).auto_actions = True
        db.commit()
    chat = {"to": "priya@example.com", "text": "FYI", "thread": "t1"}
    client = pair_runner(app, ASHA)
    eng, fake = engine(client, [("tool", "chat.send_message", chat), ("tool", "gmail.send_message", EMAIL),
                                ("final", "x")])
    eng_bundle_domain = "example.com"  # Asha's colleagues are @example.com in the tests
    import app.services as S
    S.INTERNAL_DOMAIN = eng_bundle_domain
    try:
        c, run_id = start_run(app)
        run(claim_and_handle(client, eng))
    finally:
        S.INTERNAL_DOMAIN = "exotel.com"
    # The Chat message ran on its own and was logged, with a notification; the customer email waits.
    kinds = [(s.kind, s.tool) for s in steps(app, run_id)]
    assert ("auto_action", "chat.send_message") in kinds
    assert get_run(app, run_id).status == "waiting_approval"
    with app.state.Session() as db:
        assert [a.tool for a in db.scalars(select(Action).where(Action.run_id == run_id))] == ["gmail.send_message"]
        n = db.scalar(select(Notification).where(Notification.kind == "auto_action"))
        assert n and "chat.send_message" in n.title and n.link == f"/runs/{run_id}"
    assert _mock_file("mock_outbox.json").get("sent") is None
